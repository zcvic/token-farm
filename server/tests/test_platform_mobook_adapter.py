"""MoBook（墨宝）平台：账号存储、签名、墨滴 / 签到与适配器策略。

全部离线：上游请求都替换成假实现，**不发出任何真实网络请求**。

钉住的关键事实（协议来自 `magpie-community/plugins/packages/mobook`，MIT）：

  · 对话 / 目录走 OpenAI 兼容模型网关（API Key）；墨滴 / 签到走签名网页接口；
  · 签名 = `MD5(排序 key+value + secret).toUpperCase()`；
  · Cookie 必须整段（`_tk` + `_uid`），只给 `_tk` 报错；
  · 只有 Cookie、没有 API Key 的账号不参与推理选号，但仍可签到。
"""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from server import config, db
from server.platforms import registry
from server.platforms.base import PlatformError
from server.platforms.mobook import adapter as mobook_singleton
from server.platforms.mobook import catalog, client, constants as C, store
from server.platforms.mobook.adapter import MoBookAdapter

_KEY = 'dcg-abcdefghijklmnop'
_COOKIE = '_tk=tk-abcdefgh; _uid=12345'


class MoBookStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)

    def test_derive_uid_prefixed(self) -> None:
        uid = store.derive_uid(_KEY)
        self.assertTrue(uid.startswith('mb_'))

    def test_parse_session_cookie_and_json(self) -> None:
        self.assertEqual(store.parse_session(_COOKIE), ('tk-abcdefgh', '12345'))
        self.assertEqual(store.parse_session('{"_tk": "x", "_uid": "9"}'),
                         ('x', '9'))
        self.assertEqual(store.parse_session('bare-tk'), ('bare-tk', ''))

    def test_public_account_flags_both(self) -> None:
        saved = store.save_account({'uid': 'mb_1', 'apiKey': _KEY,
                                    'cookie': _COOKIE})
        public = store.public_account(saved)
        dumped = json.dumps(public, ensure_ascii=False)
        self.assertNotIn(_KEY, dumped)
        self.assertTrue(public['has_api_key'])
        self.assertTrue(public['has_console_token'])


class MoBookClientTest(unittest.TestCase):
    def test_sign_is_stable_and_upper(self) -> None:
        data = {'b': 2, 'a': 1}
        sig = client.sign_of(data, 1700000000000, '/x')
        self.assertEqual(sig, sig.upper())
        self.assertEqual(len(sig), 32)
        # 同样的输入稳定，改变请求体就变。
        self.assertEqual(sig, client.sign_of(data, 1700000000000, '/x'))
        self.assertNotEqual(sig, client.sign_of({'a': 1}, 1700000000000, '/x'))

    def test_sign_orders_keys(self) -> None:
        # 排序后 'a' 在 'b' 前：{"a":1,"b":2} 与 {"b":2,"a":1} 同签名。
        one = client.sign_of({'a': 1, 'b': 2}, 1, '/p')
        two = client.sign_of({'b': 2, 'a': 1}, 1, '/p')
        self.assertEqual(one, two)

    def test_parse_models_list(self) -> None:
        self.assertEqual(
            [m['id'] for m in client._parse_models(
                {'data': [{'id': 'a'}, {'id': 'b'}]})], ['a', 'b'])


class MoBookCatalogTest(unittest.TestCase):
    def test_seed_models(self) -> None:
        ids = [m['id'] for m in catalog.default_models()]
        self.assertIn('deepseek-v3', ids)

    def test_normalize_dedupes(self) -> None:
        rows = catalog.normalize([{'id': 'a'}, {'id': 'A'}, '', 'x'])
        self.assertEqual([m['id'] for m in rows], ['a', 'x'])


class MoBookAdapterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._orig_db = config.DB_PATH
        config.DB_PATH = Path(self.tmp.name) / 'a.db'
        db._conn = None
        db.connect()
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)
        self.adapter = MoBookAdapter()

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db

    def _seed(self, **overrides) -> dict:
        uid = str(overrides.pop('uid', 'mb_1'))
        data = {'uid': uid,
                'apiKey': overrides.pop('apiKey', _KEY),
                'cookie': overrides.pop('cookie', _COOKIE)}
        data.update(overrides)
        store.save_account(data)
        return data

    def test_import_dual_credentials(self) -> None:
        public = self.adapter.import_account({'api_key': _KEY,
                                              'cookie': _COOKIE})
        self.assertTrue(public['has_api_key'])
        self.assertTrue(public['has_console_token'])
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['cookie'], _COOKIE)

    def test_import_cookie_without_uid_rejected(self) -> None:
        with self.assertRaises(PlatformError) as ctx:
            self.adapter.import_account({'cookie': '_tk=only-tk'})
        self.assertEqual(ctx.exception.status, 400)

    def test_import_same_key_overwrites(self) -> None:
        first = self.adapter.import_account({'apiKey': _KEY})
        second = self.adapter.import_account({'apiKey': _KEY, 'name': 'n'})
        self.assertEqual(first['uid'], second['uid'])
        self.assertEqual(len(self.adapter.list_accounts()), 1)

    def test_candidates_exclude_cookie_only(self) -> None:
        self._seed(uid='mb_1', apiKey=_KEY)
        self._seed(uid='mb_2', apiKey='', cookie='_tk=x; _uid=1')
        self.assertEqual([a['uid'] for a in self.adapter._candidates()],
                         ['mb_1'])

    def test_checkin_no_cookie_rejected(self) -> None:
        self._seed(cookie='')
        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(self.adapter.checkin('mb_1'))
        self.assertEqual(ctx.exception.code, 'no_cookie')

    def test_checkin_already_claimed(self) -> None:
        self._seed()

        async def fake_activity(tk, uid, **kwargs):
            return {'activityId': 7, 'claimedToday': True,
                    'dailyAmount': 5, 'claimedDays': 3, 'totalClaimed': 15}

        with mock.patch.object(client, 'checkin_activity', new=fake_activity):
            out = asyncio.run(self.adapter.checkin('mb_1'))
        self.assertTrue(out['ok'])
        self.assertTrue(out['already'])

    def test_checkin_success_reports_reward(self) -> None:
        self._seed()
        claimed: dict = {}

        async def fake_activity(tk, uid, **kwargs):
            return {'activityId': 7, 'claimedToday': False,
                    'dailyAmount': 5, 'claimedDays': 3, 'totalClaimed': 15}

        async def fake_claim(tk, uid, activity_id, **kwargs):
            claimed['id'] = activity_id

        with mock.patch.object(client, 'checkin_activity', new=fake_activity), \
                mock.patch.object(client, 'claim_checkin', new=fake_claim):
            out = asyncio.run(self.adapter.checkin('mb_1'))
        self.assertTrue(out['ok'])
        self.assertFalse(out['already'])
        self.assertEqual(out['earned_credit'], 5)
        self.assertEqual(claimed['id'], 7)

    def test_checkin_no_activity(self) -> None:
        self._seed()

        async def fake_activity(tk, uid, **kwargs):
            return None

        with mock.patch.object(client, 'checkin_activity', new=fake_activity):
            out = asyncio.run(self.adapter.checkin('mb_1'))
        self.assertFalse(out['ok'])
        self.assertIn('签到活动', out['message'])

    def test_credits_reads_balance(self) -> None:
        self._seed()

        async def fake_balance(tk, uid, **kwargs):
            return {'amount': 1234, 'accountId': 9}

        with mock.patch.object(client, 'fetch_balance', new=fake_balance):
            out = asyncio.run(self.adapter.credits('mb_1'))
        self.assertEqual(out['credits'], 1234)

    def test_usage_without_cookie_reports_unknown(self) -> None:
        self._seed(uid='mb_1', cookie='')
        out = asyncio.run(self.adapter.usage('mb_1'))
        self.assertFalse(out['entitlement']['quota_known'])
        self.assertNotIn(_KEY, json.dumps(out, ensure_ascii=False))

    def test_chat_nonstream_uses_api_key(self) -> None:
        self._seed()
        seen: dict = {}

        async def fake_chat(auth, payload, **kwargs):
            seen['auth'] = auth
            return {'choices': [{'message': {'content': 'ok'}}], 'usage': {}}

        with mock.patch.object(client, 'chat', new=fake_chat):
            result = asyncio.run(self.adapter.chat(
                'deepseek-v3',
                {'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(seen['auth'], {'key': _KEY})
        self.assertEqual(result.payload['choices'][0]['message']['content'],
                         'ok')

    def test_capabilities_and_registry(self) -> None:
        self.assertTrue(self.adapter.supports_checkin)
        self.assertIs(registry.get('mobook'), mobook_singleton)
        self.assertEqual(registry.route_model('mobook/deepseek-v3'),
                         ('mobook', 'deepseek-v3', None))


if __name__ == '__main__':
    unittest.main()
