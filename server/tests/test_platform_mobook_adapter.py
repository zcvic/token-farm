"""MoBook（墨宝）平台：账号存储、签名、墨滴 / 签到、目录与两条对话链路。

全部离线：上游请求都替换成假实现，**不发出任何真实网络请求**。

钉住的关键事实（协议来自 `magpie-community/plugins/packages/mobook`，MIT）：

  · 对话两条链路：有 API Key 走模型网关；只有网页 Cookie 走网页智能体会话
    （`/chat/new_session` → `/chat/chat_service` → 轮询 → `/chat/delete`）；
  · 墨滴 / 签到走签名网页接口，签名 = `MD5(排序 key+value + secret)`；
  · Cookie 必须整段（`_tk` + `_uid`），只给 `_tk` 报错；
  · 目录以网页在售清单（`/modelgw/v1/model-show`）为准，倍率来自
    `multiplier`；内置快照里不能留下已下架的 `deepseek-v3` / `deepseek-r1`。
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

    def test_prompt_from_messages(self) -> None:
        prompt = client.prompt_from_messages([
            {'role': 'system', 'content': 'be brief'},
            {'role': 'user', 'content': [{'type': 'text', 'text': 'hi'}]},
            {'role': 'tool', 'content': 'ignored'},
            {'role': 'assistant', 'content': 'hello'},
        ])
        self.assertEqual(prompt, '（系统设定）be brief\n\nhi\n\n（助手先说过的）hello')

    def test_assistant_text_takes_last_non_empty_and_final(self) -> None:
        rows = [
            {'message_id': 3, 'message_type': 2, 'state': 'final',
             'message_content': '{"text": ""}'},
            {'message_id': 2, 'message_type': 2, 'state': 'chunk',
             'message_content': '{"text": "完整回答"}'},
            {'message_id': 1, 'message_type': 1, 'state': 'chunk',
             'message_content': '{"text": "用户问题"}'},
        ]
        self.assertEqual(client.assistant_text(rows), ('完整回答', True))

    def test_unavailable_model_detected(self) -> None:
        rows = [{'message_id': 1, 'message_type': 2, 'state': 'final',
                 'message_content': json.dumps(
                     {'text': '当前选择的模型暂时无法使用，请更换可用模型后重新发送。'},
                     ensure_ascii=False)}]
        text, final = client.assistant_text(rows)
        self.assertTrue(final)
        self.assertTrue(client._unavailable(text))


class MoBookCatalogTest(unittest.TestCase):
    def test_seed_models_are_live(self) -> None:
        models = catalog.default_models()
        ids = [m['id'] for m in models]
        # 已下架的旧模型不能再出现在目录里（选了就必报错）。
        self.assertNotIn('deepseek-v3', ids)
        self.assertNotIn('deepseek-r1', ids)
        self.assertIn(C.DEFAULT_MODEL, ids)
        self.assertIn('booksgpt', ids)
        # 倍率随目录下发。
        books = next(m for m in models if m['id'] == 'booksgpt')
        self.assertEqual(books['multiplier'], 0.32)

    def test_curated_overrides_name_and_rate(self) -> None:
        rows = catalog.curated([
            {'id': 'booksgpt', 'name': '均衡（新）', 'multiplier': 0.5},
            {'id': 'brand-new', 'name': '新模型', 'multiplier': 0.9},
        ])
        books = next(m for m in rows if m['id'] == 'booksgpt')
        self.assertEqual(books['name'], '均衡（新）')
        self.assertEqual(books['multiplier'], 0.5)
        # 快照里没有的新模型也收进来，按默认窗口。
        fresh = next(m for m in rows if m['id'] == 'brand-new')
        self.assertEqual(fresh['multiplier'], 0.9)
        self.assertGreater(fresh['context_length'], 0)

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
        client._BOT_CACHE.clear()
        self.adapter = MoBookAdapter()

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db
        client._BOT_CACHE.clear()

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

    def test_candidates_include_cookie_only(self) -> None:
        """只有 Cookie 的账号也能对话（走网页智能体会话）。"""
        self._seed(uid='mb_1', apiKey=_KEY)
        self._seed(uid='mb_2', apiKey='', cookie='_tk=x; _uid=1')
        self.assertEqual(sorted(a['uid'] for a in self.adapter._candidates()),
                         ['mb_1', 'mb_2'])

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
                'booksgpt',
                {'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(seen['auth'], {'key': _KEY,
                                        'tk': 'tk-abcdefgh', 'uid': '12345'})
        self.assertEqual(result.payload['choices'][0]['message']['content'],
                         'ok')

    def test_chat_cookie_only_uses_agent_session(self) -> None:
        """没有 API Key 时，适配器仍能对话：走网页智能体会话。"""
        self._seed(uid='mb_2', apiKey='', cookie='_tk=tk-x; _uid=99')
        calls: list[tuple[str, dict]] = []

        async def fake_call(path, *, tk, uid, data=None, method='POST',
                            proxy=None, timeout=0):
            calls.append((path, data or {}))
            if path == client.C.BOT_LIST_PATH:
                return [{'id': 7, 'token': 'btk-1', 'name': 'bot'}]
            if path == client.C.SESSION_NEW_PATH:
                return {'session_id': 4242}
            if path == client.C.SESSION_MESSAGES_PATH:
                return [{'message_id': 1, 'message_type': 2, 'state': 'final',
                         'message_content': '{"text": "你好"}'}]
            return None

        with mock.patch.object(client, '_web_call', new=fake_call), \
                mock.patch.object(client, 'C', client.C), \
                mock.patch.object(client.C, 'AGENT_POLL_INTERVAL', 0):
            result = asyncio.run(self.adapter.chat(
                'booksgpt', {'messages': [{'role': 'user', 'content': 'hi'}]}))

        paths = [p for p, _ in calls]
        self.assertIn(client.C.SESSION_NEW_PATH, paths)
        self.assertIn(client.C.SESSION_SEND_PATH, paths)
        self.assertIn(client.C.SESSION_DELETE_PATH, paths)
        send = next(d for p, d in calls if p == client.C.SESSION_SEND_PATH)
        self.assertEqual(send['model'], 'booksgpt')
        self.assertEqual(send['bot_id'], 7)
        self.assertEqual(send['bot_token'], 'btk-1')
        self.assertEqual(result.payload['choices'][0]['message']['content'],
                         '你好')

    def test_agent_stream_emits_openai_chunks(self) -> None:
        self._seed(uid='mb_3', apiKey='', cookie='_tk=tk-y; _uid=77')
        polls = iter([('你', 'chunk'), ('你好', 'final')])

        async def fake_call(path, *, tk, uid, data=None, method='POST',
                            proxy=None, timeout=0):
            if path == client.C.BOT_LIST_PATH:
                return []
            if path == client.C.SESSION_NEW_PATH:
                return {'session_id': 5}
            if path == client.C.SESSION_MESSAGES_PATH:
                try:
                    piece, state = next(polls)
                except StopIteration:
                    piece, state = '你好', 'final'
                return [{'message_id': 1, 'message_type': 2,
                         'state': state,
                         'message_content': json.dumps({'text': piece},
                                                       ensure_ascii=False)}]
            return None

        async def collect() -> list[bytes]:
            out: list[bytes] = []
            with mock.patch.object(client, '_web_call', new=fake_call), \
                    mock.patch.object(client.C, 'AGENT_POLL_INTERVAL', 0):
                stream = await client.open_chat(
                    {'key': '', 'tk': 'tk-y', 'uid': '77'},
                    {'model': 'booksgpt',
                     'messages': [{'role': 'user', 'content': 'hi'}]})
                async for chunk in stream.aiter_bytes():
                    out.append(chunk)
            return out

        chunks = asyncio.run(collect())
        frames = [json.loads(c.decode('utf-8')[len('data: '):])
                  for c in chunks if c.startswith(b'data: ') and b'[DONE]' not in c]
        content = ''.join(
            frame['choices'][0]['delta'].get('content') or ''
            for frame in frames)
        self.assertEqual(content, '你好')
        self.assertEqual(frames[-1]['choices'][0]['finish_reason'], 'stop')

    def test_models_come_from_model_show(self) -> None:
        self._seed(uid='mb_4', apiKey='', cookie='_tk=tk-z; _uid=55')
        seen: dict = {}

        async def fake_show(tk, uid, **kwargs):
            seen['uid'] = uid
            return [{'id': 'booksgpt', 'name': '均衡', 'multiplier': 0.32},
                    {'id': 'eco', 'name': '快速', 'multiplier': 0.11}]

        with mock.patch.object(client, 'fetch_model_show', new=fake_show):
            models = asyncio.run(self.adapter.list_models(refresh=True))
        self.assertEqual(seen['uid'], '55')
        by_id = {m['model_name']: m for m in models}
        self.assertEqual(by_id['booksgpt']['credit_ratio'], 0.32)
        self.assertFalse(by_id['booksgpt']['tool_call'])

    def test_capabilities_and_registry(self) -> None:
        self.assertTrue(self.adapter.supports_checkin)
        self.assertIs(registry.get('mobook'), mobook_singleton)
        self.assertEqual(registry.route_model('mobook/booksgpt'),
                         ('mobook', 'booksgpt', None))


if __name__ == '__main__':
    unittest.main()
