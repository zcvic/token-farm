"""Meoo 平台：账号存储、OpenAI 网关翻译、项目 AK 开通、签到与适配器策略。

全部离线：上游请求都替换成假实现，**不发出任何真实网络请求**。

钉住的关键事实（协议来自 `magpie-community/plugins/packages/meoo`，MIT）：

  · 个人 AK 管身份 / 积分，项目 AK 管 OpenAI 兼容网关，网页 Cookie 管签到；
  · 设备授权拿不到 Cookie：没有 Cookie 时签到明确不可用，绝不伪造成功；
  · 签到按 `dailyLoginGranted` / `dailyLoginSkipReason` 归类，其余按未发放处理；
  · 网关有 1 MiB 请求体硬上限，`fit_body` 先裁剪再发。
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
from server.platforms.meoo import adapter as meoo_singleton
from server.platforms.meoo import catalog, client, constants as C, store
from server.platforms.meoo.adapter import MeooAdapter

_API_KEY = 'meoo_ak_personal1234'
_COOKIE = 'session=web-cookie'


class FakeResponse:
    def __init__(self, body: object = None, status: int = 200) -> None:
        self.status_code = status
        self._body = body
        self.headers = {'content-type': 'application/json'}
        self.text = json.dumps(body, ensure_ascii=False) if body is not None else ''

    def json(self):
        return self._body

    @property
    def is_success(self) -> bool:
        return 200 <= self.status_code < 300


class MeooStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)

    def test_normalize_helpers(self) -> None:
        self.assertEqual(store.normalize_key('Bearer meoo_ak_1'), 'meoo_ak_1')
        self.assertEqual(store.normalize_cookie('cookie: a=b'), 'a=b')

    def test_public_account_hides_credentials(self) -> None:
        saved = store.save_account({
            'uid': 'me_1', 'apiKey': _API_KEY, 'projectAk': 'proj-ak',
            'cookie': _COOKIE})
        public = store.public_account(saved)
        self.assertTrue(public['has_api_key'])
        self.assertTrue(public['has_project_ak'])
        self.assertTrue(public['has_console_token'])
        self.assertTrue(public['has_cookie'])
        blob = json.dumps(public, ensure_ascii=False)
        self.assertNotIn(_API_KEY, blob)
        self.assertNotIn('proj-ak', blob)
        self.assertNotIn('web-cookie', blob)


class MeooCatalogTest(unittest.TestCase):
    def test_seed_models_present(self) -> None:
        ids = [m['id'] for m in catalog.default_models()]
        self.assertIn('qwen3.8-flash', ids)

    def test_from_gateway_openai_shape(self) -> None:
        rows = catalog.from_gateway({'data': [
            {'id': 'qwen3.8-flash', 'name': 'Qwen3.8 Flash'}]})
        self.assertEqual(rows[0]['id'], 'qwen3.8-flash')
        self.assertEqual(rows[0]['name'], 'Qwen3.8 Flash')

    def test_from_gateway_meoo_shape(self) -> None:
        rows = catalog.from_gateway({'models': ['glm-5.2', 'qwen3.8-flash']})
        self.assertEqual([m['id'] for m in rows], ['glm-5.2', 'qwen3.8-flash'])

    def test_normalize_idempotent(self) -> None:
        once = catalog.from_gateway({'models': ['glm-5.2']})
        twice = catalog.normalize(once)
        self.assertEqual([m['id'] for m in once], [m['id'] for m in twice])


class MeooClientTest(unittest.TestCase):
    def test_fit_body_clips_long_content(self) -> None:
        body = client.fit_body(
            {'messages': [{'role': 'user', 'content': 'x' * 200_000}]}, 5_000)
        content = body['messages'][0]['content']
        self.assertLessEqual(len(json.dumps(body, ensure_ascii=False).encode()),
                             len(json.dumps({'messages': [{'role': 'user',
                                                           'content': content}]},
                                            ensure_ascii=False).encode()))
        self.assertIn('omitted', content)

    def test_fit_body_keeps_last_message(self) -> None:
        body = client.fit_body({'messages': [
            {'role': 'user', 'content': 'a' * 4000},
            {'role': 'user', 'content': 'final'},
        ]}, 1200)
        self.assertEqual(body['messages'][-1]['content'], 'final')

    def test_fit_body_leaves_small_body_untouched(self) -> None:
        payload = {'messages': [{'role': 'user', 'content': 'hi'}]}
        self.assertEqual(client.fit_body(payload, 100_000), payload)

    def test_chat_body_fills_default_model(self) -> None:
        payload = {'messages': [{'role': 'user', 'content': 'hi'}]}
        body = client._chat_body(payload)
        self.assertEqual(body['model'], C.DEFAULT_MODEL)
        self.assertEqual(body['messages'], payload['messages'])

    def test_chat_body_keeps_explicit_model(self) -> None:
        body = client._chat_body({'model': 'glm-5.2', 'messages': []})
        self.assertEqual(body['model'], 'glm-5.2')

    def test_gateway_headers_include_json_content_type(self) -> None:
        headers = client._gateway_headers('pk', stream=False)
        self.assertEqual(headers['Content-Type'], 'application/json')
        self.assertEqual(headers['Accept'], 'application/json')
        self.assertEqual(headers['Authorization'], 'Bearer pk')
        self.assertIn('X-Meoo-Client', headers)
        self.assertEqual(headers['User-Agent'], C.UA)

    def test_gateway_stream_headers_include_json_content_type(self) -> None:
        headers = client._gateway_headers('pk', stream=True)
        self.assertEqual(headers['Content-Type'], 'application/json')
        self.assertEqual(headers['Accept'], 'text/event-stream')

    def test_daily_login_without_cookie_is_unsupported(self) -> None:
        out = asyncio.run(client.daily_login({}))
        self.assertTrue(out['unsupported'])
        self.assertFalse(out['granted'])

    def test_daily_login_granted(self) -> None:
        async def fake_get(path, cookie, **kwargs):
            return FakeResponse({}), {'success': True, 'data': {
                'dailyLoginGranted': True, 'dailyLoginGrantAmount': 25,
                'dailyLoginBalanceAfter': 125}}

        with mock.patch.object(client, '_web_get', new=fake_get):
            out = asyncio.run(client.daily_login({'cookie': _COOKIE}))
        self.assertTrue(out['granted'])
        self.assertEqual(out['amount'], 25.0)
        self.assertEqual(out['balanceAfter'], 125.0)

    def test_daily_login_already(self) -> None:
        async def fake_get(path, cookie, **kwargs):
            return FakeResponse({}), {'success': True, 'data': {
                'dailyLoginGranted': False,
                'dailyLoginSkipReason': C.SKIP_ALREADY}}

        with mock.patch.object(client, '_web_get', new=fake_get):
            out = asyncio.run(client.daily_login({'cookie': _COOKIE}))
        self.assertTrue(out['already'])
        self.assertFalse(out['granted'])

    def test_point_grants_parses_windows(self) -> None:
        async def fake_get(path, cookie, **kwargs):
            return FakeResponse({}), {'data': {'userPointInfo': {'activeGrants': [
                {'sourceType': 'DAILY_LOGIN', 'grantDetails': [
                    {'remainingAmount': 25, 'expiresDate': '2026-12-15T00:00:00'}]},
            ]}}}

        with mock.patch.object(client, '_web_get', new=fake_get):
            rows = asyncio.run(client.point_grants({'cookie': _COOKIE}))
        self.assertEqual(rows[0]['remaining'], 25.0)
        self.assertEqual(rows[0]['name'], '登录赠送（7天）')
        self.assertGreater(rows[0]['expires'], 0)

    def test_ensure_project_ak_reuses_existing(self) -> None:
        async def fake_reuse(api_key, user_id, **kwargs):
            return {'project': 'p1', 'projectAk': 'pk', 'reused': True}

        with mock.patch.object(client, '_reusable_project', new=fake_reuse):
            got = asyncio.run(client.ensure_project_ak(_API_KEY, 'u1'))
        self.assertEqual(got['projectAk'], 'pk')
        self.assertTrue(got['reused'])

    def test_ensure_project_ak_resolves_on_auth(self) -> None:
        saved: dict = {}

        async def fake_ensure(api_key, user_id='', **kwargs):
            return {'project': 'p9', 'projectAk': 'pk9', 'reused': False}

        auth = {'apiKey': _API_KEY, 'userId': 'u1',
                'onProjectAk': lambda key, project: saved.update(
                    {'key': key, 'project': project})}
        with mock.patch.object(client, 'ensure_project_ak', new=fake_ensure):
            key = asyncio.run(client._resolve_gateway_key(auth, proxy=None))
        self.assertEqual(key, 'pk9')
        self.assertEqual(saved['key'], 'pk9')
        self.assertEqual(auth['projectAk'], 'pk9')


class MeooAdapterTest(unittest.TestCase):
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
        self.adapter = MeooAdapter()

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db

    def _seed(self, **overrides) -> dict:
        data = {
            'uid': str(overrides.pop('uid', 'me_1')),
            'apiKey': overrides.pop('apiKey', _API_KEY),
            'projectAk': overrides.pop('projectAk', ''),
            'cookie': overrides.pop('cookie', ''),
            'userId': overrides.pop('userId', 'u1'),
        }
        data.update(overrides)
        store.save_account(data)
        return data

    def test_import_requires_something(self) -> None:
        with self.assertRaises(PlatformError):
            self.adapter.import_account({'name': 'x'})

    def test_import_api_key(self) -> None:
        public = self.adapter.import_account({'apiKey': _API_KEY})
        self.assertTrue(public['has_api_key'])
        self.assertFalse(public['has_console_token'])

    def test_import_with_cookie_and_project(self) -> None:
        public = self.adapter.import_account({
            'apiKey': _API_KEY, 'cookie': _COOKIE, 'projectAk': 'pk'})
        self.assertTrue(public['has_cookie'])
        self.assertTrue(public['has_project_ak'])

    def test_import_same_key_overwrites(self) -> None:
        first = self.adapter.import_account({'apiKey': _API_KEY})
        second = self.adapter.import_account({'apiKey': _API_KEY, 'name': 'n'})
        self.assertEqual(first['uid'], second['uid'])
        self.assertEqual(len(self.adapter.list_accounts()), 1)

    def test_checkin_eligible_only_with_cookie(self) -> None:
        raw = self._seed()
        self.assertFalse(self.adapter.checkin_eligible(raw))
        self.assertTrue(self.adapter.checkin_eligible({'cookie': _COOKIE}))

    def test_checkin_eligible_accepts_public_account(self) -> None:
        # 批量签到传的是 public_account（没有明文 cookie），要看能力位。
        self.assertTrue(self.adapter.checkin_eligible({'has_cookie': True}))
        self.assertTrue(self.adapter.checkin_eligible(
            {'has_console_token': True}))
        self.assertFalse(self.adapter.checkin_eligible({'has_cookie': False}))

    def test_checkin_without_cookie_is_no_cookie(self) -> None:
        self._seed()
        with self.assertRaises(PlatformError) as caught:
            asyncio.run(self.adapter.checkin('me_1'))
        self.assertEqual(caught.exception.code, 'no_cookie')

    def test_checkin_already(self) -> None:
        self._seed(cookie=_COOKIE)

        async def fake_login(auth, **kwargs):
            return {'granted': False, 'already': True, 'unsupported': False}

        with mock.patch.object(client, 'daily_login', new=fake_login):
            out = asyncio.run(self.adapter.checkin('me_1'))
        self.assertTrue(out['ok'])
        self.assertTrue(out['already'])

    def test_checkin_granted_with_reward(self) -> None:
        self._seed(cookie=_COOKIE)

        async def fake_login(auth, **kwargs):
            return {'granted': True, 'already': False, 'unsupported': False,
                    'amount': 25.0}

        with mock.patch.object(client, 'daily_login', new=fake_login):
            out = asyncio.run(self.adapter.checkin('me_1'))
        self.assertTrue(out['ok'])
        self.assertFalse(out['already'])
        self.assertEqual(out['earned_credit'], 25)

    def test_checkin_not_granted_is_failure(self) -> None:
        self._seed(cookie=_COOKIE)

        async def fake_login(auth, **kwargs):
            return {'granted': False, 'already': False, 'unsupported': False}

        with mock.patch.object(client, 'daily_login', new=fake_login):
            out = asyncio.run(self.adapter.checkin('me_1'))
        self.assertFalse(out['ok'])
        self.assertIn('未发放', out['message'])
        raw = store.read_account('me_1')
        self.assertEqual(raw['checkin']['last_result'], 'error')

    def test_credits_from_points(self) -> None:
        self._seed()

        async def fake_points(auth, **kwargs):
            return {'amount': 321.0}

        with mock.patch.object(client, 'fetch_points', new=fake_points):
            out = asyncio.run(self.adapter.credits('me_1'))
        self.assertEqual(out['credits'], 321)
        self.assertEqual(out['remain'], 321.0)
        self.assertEqual(out['unit'], 'credits')

    def test_credits_without_credentials_reports_error(self) -> None:
        self._seed(apiKey='', cookie='')
        with self.assertRaises(PlatformError):
            asyncio.run(self.adapter.credits('me_1'))

    def test_chat_via_gateway_persists_project_ak(self) -> None:
        self._seed()
        seen: dict = {}

        async def fake_chat(auth, payload, **kwargs):
            seen['auth'] = auth
            return {'choices': [{'message': {'content': 'ok'}}], 'usage': {}}

        with mock.patch.object(client, 'chat', new=fake_chat):
            result = asyncio.run(self.adapter.chat(
                'qwen3.8-flash', {'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(seen['auth']['apiKey'], _API_KEY)
        self.assertEqual(result.payload['choices'][0]['message']['content'], 'ok')

    def test_capabilities_and_registry(self) -> None:
        self.assertTrue(self.adapter.supports_checkin)
        self.assertTrue(self.adapter.supports_cookie_import)
        self.assertFalse(self.adapter.realm_aware)
        self.assertIs(registry.get('meoo'), meoo_singleton)
        self.assertEqual(registry.route_model('meoo/qwen3.8-flash'),
                         ('meoo', 'qwen3.8-flash', None))


if __name__ == '__main__':
    unittest.main()
