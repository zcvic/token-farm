"""BAILU（白鹿）平台：账号存储、目录、门户积分 / 签到与适配器策略。

全部离线：上游请求都替换成假实现，**不发出任何真实网络请求**。

钉住的关键事实（协议来自 `magpie-community/plugins/packages/bailucode`，MIT）：

  · 对话 / 目录走 OpenAI 兼容网关（API Key）；积分 / 签到走门户 Cookie；
  · 门户页面内嵌钱包数据（2026-12-14 起为 `<script id="wl-boot-data">` 的
    `state` + `tokensPerCredit`；旧页面为 `var S`），
    `credits = planRemain + addonTokens/tokensPerCredit`（旧页面固定 1000）；
  · 无 ticket 签到被拒时如实报「需人机验证」，绝不伪造成功；
  · 只有门户 Cookie、没有 API Key 的账号不参与推理选号，但仍可签到。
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
from server.platforms.bailu import adapter as bailu_singleton
from server.platforms.bailu import catalog, client, constants as C, store
from server.platforms.bailu.adapter import BailuAdapter
from server.platforms.base import PlatformError

_KEY = 'sk-bailu-abcdefghijklmnop'
_COOKIE = 'sid=abc; token=xyz'


def _state(plan_remain=10, addon_tokens=5000, claims=None):
    return {
        'code': {'planRemain': plan_remain, 'planQuota': 100,
                 'addonTokens': addon_tokens},
        'api': {'usedEff': 3, 'quotaEff': 100, 'ok': True},
        'packs': [{'q': 5, 'u': 5}],
        'claims': claims if claims is not None else [],
        'pw': {'email': 'a@b.c'},
    }


class BailuStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)

    def test_derive_uid_stable_and_prefixed(self) -> None:
        first = store.derive_uid(_KEY)
        self.assertTrue(first.startswith('bl_'))
        self.assertEqual(first, store.derive_uid(f'Bearer {_KEY}'))

    def test_public_account_flags_both_credentials(self) -> None:
        saved = store.save_account({'uid': 'bl_1', 'apiKey': _KEY,
                                    'cookie': _COOKIE})
        public = store.public_account(saved)
        dumped = json.dumps(public, ensure_ascii=False)
        self.assertNotIn(_KEY, dumped)
        self.assertNotIn(_COOKIE, dumped)
        self.assertTrue(public['has_api_key'])
        self.assertTrue(public['has_console_token'])
        self.assertEqual(public['realm'], 'cn')

    def test_normalize_cookie_strips_prefix(self) -> None:
        self.assertEqual(store.normalize_cookie('cookie: ' + _COOKIE), _COOKIE)
        self.assertEqual(store.normalize_cookie('"' + _COOKIE + '"'), _COOKIE)

    def test_safe_id_rejects_traversal(self) -> None:
        for bad in ('../x', 'a/b', '', 'x' * 200):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    store.safe_id(bad)


class BailuCatalogTest(unittest.TestCase):
    def test_seed_models_present(self) -> None:
        ids = [m['id'] for m in catalog.default_models()]
        self.assertIn('bailu-2.9-preview', ids)
        self.assertIn('yuyu-air', ids)

    def test_vision_flag_and_dedupe(self) -> None:
        rows = catalog.normalize([
            {'id': 'bailu-2.9-preview'},
            {'id': 'BAILU-2.9-preview'},
            {'id': 'yuyu-air'},
            '',
            'not-a-dict',
        ])
        by_id = {m['id'].lower(): m for m in rows}
        self.assertIn('image', by_id['bailu-2.9-preview']['modalities'])
        self.assertNotIn('image', by_id['yuyu-air']['modalities'])
        self.assertEqual(len(rows), 2)


class BailuClientTest(unittest.TestCase):
    def test_extract_var_balances_braces(self) -> None:
        html = 'x var S = {"a": {"b": "}"}, "c": [1,2]}; y'
        self.assertEqual(client._extract_var(html, 'S'),
                         {'a': {'b': '}'}, 'c': [1, 2]})

    def test_credits_from_state(self) -> None:
        data = client.credits_from_state(_state(plan_remain=10,
                                                addon_tokens=5000))
        self.assertEqual(data['credits'], 15)          # 10 + 5000/1000
        self.assertEqual(data['addon_credits'], 5.0)
        self.assertEqual(data['used'], 3.0)

    def test_extract_boot_reads_wl_boot_data(self) -> None:
        """2026-12-14 起页面用 <script id="wl-boot-data"> 下发钱包 + 换算率。"""
        html = (
            '<html><body>'
            '<script id="wl-boot-data" type="application/json">'
            '{"version":"202612140002","tokensPerCredit":500,'
            '"state":{"code":{"planRemain":10,"addonTokens":5000}}}</script>'
            '</body></html>')
        state, rate = client._extract_boot(html)
        self.assertEqual(rate, 500.0)
        self.assertEqual(state['code']['planRemain'], 10)
        # `_extract_boot` 只解析：换算率由 `portal_state` 注入 `_tokensPerCredit`
        # 后才生效（注入前回落旧口径 1000）。
        self.assertEqual(client.credits_from_state(state)['credits'], 15)
        state[client._BOOT_RATE_KEY] = rate
        data = client.credits_from_state(state)
        self.assertEqual(data['credits'], 20)          # 10 + 5000/500
        self.assertEqual(data['addon_credits'], 10.0)

    def test_extract_boot_falls_back_to_legacy_var_s(self) -> None:
        html = 'x var S = {"code":{"planRemain":1,"addonTokens":1000}}; y'
        state, rate = client._extract_boot(html)
        self.assertEqual(rate, C.ADDON_TOKENS_PER_CREDIT)
        self.assertEqual(client.credits_from_state(state)['credits'], 2)

    def test_extract_boot_rejects_garbage(self) -> None:
        self.assertIsNone(client._extract_boot('<html>nothing</html>'))
        bad = ('<script id="wl-boot-data" type="application/json">'
               '{"tokensPerCredit":500}</script>')       # 缺 state
        self.assertIsNone(client._extract_boot(bad))

    def test_credits_state_rate_overrides_legacy_divisor(self) -> None:
        """`_tokensPerCredit` 优先于固定 1000，且非法值回落。"""
        state = _state(plan_remain=0, addon_tokens=3000)
        state[client._BOOT_RATE_KEY] = 500
        self.assertEqual(client.credits_from_state(state)['credits'], 6)
        state[client._BOOT_RATE_KEY] = 0
        state['tokensPerCredit'] = -1
        self.assertEqual(client.credits_from_state(state)['credits'], 3)

    def test_credits_quota_falls_back_to_max_plus_addon(self) -> None:
        state = _state(plan_remain=5, addon_tokens=0)
        state['api'] = {'usedEff': 30, 'quota': 25, 'addonRem': 4}
        data = client.credits_from_state(state)
        self.assertEqual(data['quota'], 34.0)          # max(25,30)+4
        state['api']['quotaEff'] = 40
        self.assertEqual(client.credits_from_state(state)['quota'], 40.0)

    def test_parse_models_handles_shapes(self) -> None:
        self.assertEqual(
            [m['id'] for m in client._parse_models(
                {'data': [{'id': 'a'}, 'b']})], ['a', 'b'])
        self.assertEqual(
            [m['id'] for m in client._parse_models({'models': ['x']})], ['x'])
        self.assertEqual(client._parse_models({'bad': 1}), [])


class BailuAdapterTest(unittest.TestCase):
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
        self.adapter = BailuAdapter()

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db

    def _seed(self, **overrides) -> dict:
        uid = str(overrides.pop('uid', 'bl_1'))
        data = {'uid': uid,
                'apiKey': overrides.pop('apiKey', _KEY),
                'cookie': overrides.pop('cookie', _COOKIE)}
        data.update(overrides)
        store.save_account(data)
        return data

    # ── 导入 ──────────────────────────────────────────────
    def test_import_dual_credentials(self) -> None:
        public = self.adapter.import_account({'api_key': _KEY,
                                              'cookie': _COOKIE})
        self.assertTrue(public['has_api_key'])
        self.assertTrue(public['has_console_token'])
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['apiKey'], _KEY)
        self.assertEqual(raw['cookie'], _COOKIE)

    def test_import_requires_a_credential(self) -> None:
        with self.assertRaises(PlatformError):
            self.adapter.import_account({'nickname': 'x'})

    def test_import_same_key_overwrites(self) -> None:
        first = self.adapter.import_account({'apiKey': _KEY})
        second = self.adapter.import_account({'apiKey': _KEY, 'name': 'n'})
        self.assertEqual(first['uid'], second['uid'])
        self.assertEqual(len(self.adapter.list_accounts()), 1)

    def test_checkin_eligible_only_with_cookie(self) -> None:
        self.assertTrue(self.adapter.checkin_eligible({'cookie': _COOKIE}))
        self.assertTrue(self.adapter.checkin_eligible(
            {'has_console_token': True}))
        self.assertFalse(self.adapter.checkin_eligible({'apiKey': _KEY}))

    # ── 选号：只有 API Key 的账号才可对话 ────────────────────
    def test_candidates_exclude_cookie_only(self) -> None:
        self._seed(uid='bl_1', apiKey=_KEY, cookie=_COOKIE)
        self._seed(uid='bl_2', apiKey='', cookie='only-cookie')
        ids = [a['uid'] for a in self.adapter._candidates()]
        self.assertEqual(ids, ['bl_1'])

    # ── 签到 ──────────────────────────────────────────────
    def test_checkin_no_cookie_is_rejected(self) -> None:
        self._seed(uid='bl_1', cookie='')
        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(self.adapter.checkin('bl_1'))
        self.assertEqual(ctx.exception.code, 'no_cookie')

    def test_checkin_already_claimed(self) -> None:
        self._seed()
        state = _state(claims=[{'id': 'checkin', 'claimed': True}])

        async def fake_state(cookie, **kwargs):
            return state

        with mock.patch.object(client, 'portal_state', new=fake_state):
            out = asyncio.run(self.adapter.checkin('bl_1'))
        self.assertTrue(out['ok'])
        self.assertTrue(out['already'])

    def test_checkin_empty_claims_is_done_not_failed(self) -> None:
        self._seed()
        state = _state(claims=[])

        async def fake_state(cookie, **kwargs):
            return state

        with mock.patch.object(client, 'portal_state', new=fake_state):
            out = asyncio.run(self.adapter.checkin('bl_1'))
        self.assertTrue(out['ok'])
        self.assertTrue(out['already'])
        self.assertIn('没有可领取', out['message'])
        raw = store.read_account('bl_1')
        self.assertEqual(raw['checkin']['last_result'], 'ok')

    def test_checkin_missing_claims_field_fails(self) -> None:
        self._seed()
        state = _state()
        state.pop('claims')

        async def fake_state(cookie, **kwargs):
            return state

        with mock.patch.object(client, 'portal_state', new=fake_state):
            out = asyncio.run(self.adapter.checkin('bl_1'))
        self.assertFalse(out['ok'])
        self.assertIn('没有给出今日可领项', out['message'])
        raw = store.read_account('bl_1')
        self.assertEqual(raw['checkin']['last_result'], 'error')

    def test_checkin_success_records_earned(self) -> None:
        self._seed()
        before = _state(plan_remain=10, addon_tokens=0,
                        claims=[{'id': 'checkin', 'claimed': False}])
        after = _state(plan_remain=15, addon_tokens=0,
                       claims=[{'id': 'checkin', 'claimed': True}])
        calls = {'n': 0}

        async def fake_state(cookie, **kwargs):
            calls['n'] += 1
            return before if calls['n'] == 1 else after

        async def fake_claim(cookie, kind, **kwargs):
            self.assertEqual(kind, 'checkin')
            return {'ok': True, 'already': False, 'message': '已领取', 'raw': {}}

        with mock.patch.object(client, 'portal_state', new=fake_state), \
                mock.patch.object(client, 'claim', new=fake_claim):
            out = asyncio.run(self.adapter.checkin('bl_1'))
        self.assertTrue(out['ok'])
        self.assertTrue(out['checked_in'])
        self.assertEqual(out['earned_credit'], 5)

    def test_checkin_rejected_reports_captcha_not_success(self) -> None:
        self._seed()
        state = _state(claims=[{'id': 'checkin', 'claimed': False}])

        async def fake_state(cookie, **kwargs):
            return state

        async def fake_claim(cookie, kind, **kwargs):
            return {'ok': False, 'already': False,
                    'message': '需要人机验证', 'raw': {}}

        with mock.patch.object(client, 'portal_state', new=fake_state), \
                mock.patch.object(client, 'claim', new=fake_claim):
            out = asyncio.run(self.adapter.checkin('bl_1'))
        self.assertFalse(out['ok'])
        self.assertIn('人机验证', out['message'])
        raw = store.read_account('bl_1')
        self.assertEqual(raw['checkin']['last_result'], 'error')

    # ── 积分 / 额度 ───────────────────────────────────────
    def test_credits_reads_portal_state(self) -> None:
        self._seed()
        state = _state(plan_remain=20, addon_tokens=10000,
                       claims=[{'id': 'checkin', 'claimed': True}])

        async def fake_state(cookie, **kwargs):
            return state

        with mock.patch.object(client, 'portal_state', new=fake_state):
            out = asyncio.run(self.adapter.credits('bl_1'))
        self.assertEqual(out['credits'], 30)   # 20 + 10000/1000
        self.assertEqual(out['unit'], 'credits')

    def test_usage_without_cookie_reports_unknown(self) -> None:
        self._seed(uid='bl_1', cookie='')
        out = asyncio.run(self.adapter.usage('bl_1'))
        self.assertFalse(out['entitlement']['quota_known'])
        self.assertNotIn(_KEY, json.dumps(out, ensure_ascii=False))

    # ── 对话（网关骨架，mock 客户端）──────────────────────
    def test_chat_nonstream_uses_api_key(self) -> None:
        self._seed()
        seen: dict = {}

        async def fake_chat(auth, payload, **kwargs):
            seen['auth'] = auth
            seen['payload'] = payload
            return {'choices': [{'message': {'content': 'hi'}}],
                    'usage': {'total_tokens': 3}}

        with mock.patch.object(client, 'chat', new=fake_chat):
            result = asyncio.run(self.adapter.chat(
                'bailu-2.9-preview',
                {'messages': [{'role': 'user', 'content': 'hello'}]}))
        self.assertEqual(seen['auth'], {'key': _KEY})
        self.assertEqual(seen['payload']['model'], 'bailu-2.9-preview')
        self.assertEqual(result.payload['choices'][0]['message']['content'],
                         'hi')

    # ── 能力 / 注册 ───────────────────────────────────────
    def test_capabilities(self) -> None:
        self.assertTrue(self.adapter.supports_checkin)
        self.assertFalse(self.adapter.supports_web_login)
        self.assertFalse(self.adapter.realm_aware)

    def test_registered_and_routable(self) -> None:
        self.assertIs(registry.get('bailu'), bailu_singleton)
        self.assertEqual(registry.route_model('bailu/bailu-2.8'),
                         ('bailu', 'bailu-2.8', None))


class BailuReplySaidTest(unittest.TestCase):
    """签到 / 门户失败的回复要带出正文，并遮住 Cookie（plugins#2342 / #2387）。"""

    def _run(self, handler, coro):
        import httpx

        def factory(timeout, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(handler))

        with mock.patch.object(config, 'http_client', new=factory):
            return asyncio.run(coro())

    def test_claim_5xx_says_what_body_said(self) -> None:
        import httpx

        def handler(request):
            return httpx.Response(503, text='{"message":"upstream down"}')

        with self.assertRaises(PlatformError) as caught:
            self._run(handler, lambda: client.claim(_COOKIE, 'checkin'))
        self.assertIn('upstream down', caught.exception.message)
        self.assertIn('503', caught.exception.message)

    def test_claim_html_page_is_stripped_and_cookie_masked(self) -> None:
        import httpx

        secret = 'abcdefgh12345678'
        cookie = f'sid={secret}'

        def handler(request):
            return httpx.Response(
                502, text='<html><title>502 Bad Gateway</title></html>'
                          f' sid={secret}')

        with self.assertRaises(PlatformError) as caught:
            self._run(handler, lambda: client.claim(cookie, 'checkin'))
        self.assertIn('502 Bad Gateway', caught.exception.message)
        self.assertNotIn('<', caught.exception.message)
        self.assertNotIn(secret, caught.exception.message)

    def test_portal_5xx_says_what_body_said(self) -> None:
        import httpx

        def handler(request):
            return httpx.Response(500, text='portal exploded')

        with self.assertRaises(PlatformError) as caught:
            self._run(handler, lambda: client.portal_state(_COOKIE))
        self.assertIn('portal exploded', caught.exception.message)


if __name__ == '__main__':
    unittest.main()
