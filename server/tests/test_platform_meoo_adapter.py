"""Meoo 平台：账号存储、OpenAI 网关翻译、项目 AK 开通、签到与适配器策略。

全部离线：上游请求都替换成假实现，**不发出任何真实网络请求**。

钉住的关键事实（协议来自 `magpie-community/plugins/packages/meoo`，MIT）：

  · 个人 AK 管身份 / 积分，项目 AK 管 OpenAI 兼容网关，网页 Cookie 管签到；
  · 设备授权拿不到 Cookie：没有 Cookie 时签到明确不可用，绝不伪造成功；
  · 签到按 `dailyLoginGranted` / `dailyLoginSkipReason` 归类，其余按未发放处理；
  · 网关有 1 MiB 请求体硬上限，`fit_body` 先裁剪再发；
  · 开通云服务额度满时上游回 **HTTP 200** + `{success:false,errCode:"QUOTA_EXCEEDED"}`
    （meoo 0.1.7）：业务失败要当失败；失败后同账号 10 分钟内不再新建项目；
  · 冻结（免费体验到期）的项目不能复用、也不能靠新建绕过，报 403 让用户去解冻；
  · 模型网关的 401/403 是「项目 AK 被拒」，重读一次 AK 后重试，不标登录失效。
"""
from __future__ import annotations

import asyncio
import json
import os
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


def _row(url_id: str, name: str, *, owner: str = 'u1', enabled: bool = True,
         ak: str = 'active') -> dict:
    return {'url_id': url_id, 'name': name, 'creator_user_id': owner,
            'custom_conf': {'service_access': {'enabled': enabled,
                                               'ak_status': ak}}}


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


class _FakeHttp:
    """假 httpx 客户端：按 URL 分派响应（`async with` + `post`）。"""

    def __init__(self, by_suffix: dict[str, FakeResponse]) -> None:
        self.by_suffix = by_suffix
        self.posts: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    async def post(self, url: str, **kwargs):
        self.posts.append(url)
        for suffix, response in self.by_suffix.items():
            if url.endswith(suffix):
                return response
        raise AssertionError(f'意料之外的 POST {url}')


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
        self.assertIn('已截断', content)
        self.assertLessEqual(len(content.encode('utf-8')), 5_000)

    def test_fit_body_keeps_last_message(self) -> None:
        body = client.fit_body({'messages': [
            {'role': 'user', 'content': 'a' * 4000},
            {'role': 'user', 'content': 'final'},
        ]}, 1200)
        self.assertEqual(body['messages'][-1]['content'], 'final')

    def test_fit_body_leaves_small_body_untouched(self) -> None:
        payload = {'messages': [{'role': 'user', 'content': 'hi'}]}
        self.assertEqual(client.fit_body(payload, 100_000), payload)

    def test_fit_body_never_splits_a_multibyte_character(self) -> None:
        """裁剪按字节做，但不能切出半个码点（中文 3 字节、emoji 4 字节）。"""
        body = client.fit_body(
            {'messages': [{'role': 'user', 'content': '中文😀' * 20_000}]}, 4_001)
        content = body['messages'][0]['content']
        self.assertLessEqual(len(content.encode('utf-8')), 4_001)
        self.assertNotIn('\ufffd', content)          # 没有替换字符
        self.assertIn('已截断', content)

    def test_fit_body_keeps_tools_even_when_body_is_trimmed(self) -> None:
        tools = [{'type': 'function',
                  'function': {'name': 'f', 'parameters': {'type': 'object'}}}]
        body = client.fit_body({'messages': [
            {'role': 'user', 'content': 'a' * 50_000},
            {'role': 'user', 'content': 'final'},
        ], 'tools': tools}, 2_000)
        self.assertEqual(body['tools'], tools)
        self.assertEqual(body['messages'][-1]['content'], 'final')

    def test_fit_body_drops_history_images_before_whole_messages(self) -> None:
        """历史 base64 图最占地方：先去掉图，别把整段对话都丢了。"""
        image = 'data:image/png;base64,' + 'A' * 200_000
        body = client.fit_body({'messages': [
            {'role': 'user', 'content': [
                {'type': 'text', 'text': '看图'},
                {'type': 'image_url', 'image_url': {'url': image}},
            ]},
            {'role': 'assistant', 'content': '看到了'},
        ]}, 8_000)
        self.assertEqual(len(body['messages']), 2)
        self.assertEqual(body['messages'][0]['content'],
                         [{'type': 'text', 'text': '看图'}])

    def test_fit_body_drops_tool_pair_together(self) -> None:
        """带 tool_calls 的 assistant 和它的 tool 结果一起丢，不留孤立 tool。"""
        body = client.fit_body({'messages': [
            {'role': 'system', 'content': 's'},
            {'role': 'user', 'content': 'q'},
            {'role': 'assistant', 'content': '', 'tool_calls': [
                {'id': 'c1', 'type': 'function',
                 'function': {'name': 'f', 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': 'c1', 'content': 'r' * 5000},
            {'role': 'assistant', 'content': 'a'},
            {'role': 'user', 'content': 'final'},
        ]}, 900)
        roles = [(m['role'], m.get('tool_call_id')) for m in body['messages']]
        self.assertNotIn(('tool', 'c1'), roles)
        self.assertFalse(any(m.get('tool_calls') for m in body['messages']))
        self.assertEqual(body['messages'][-1]['content'], 'final')
        self.assertEqual(body['messages'][0]['content'], client.HISTORY_NOTE)

    def test_fit_body_keeps_tool_turn_intact_when_it_reaches_the_end(self) -> None:
        """本轮刚执行完工具：结果一直延伸到末尾，不能把这一轮拆坏。"""
        body = client.fit_body({'messages': [
            {'role': 'system', 'content': 's'},
            {'role': 'assistant', 'content': '', 'tool_calls': [
                {'id': 'c1', 'type': 'function',
                 'function': {'name': 'f', 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': 'c1', 'content': 'r' * 300},
        ]}, 400)
        self.assertEqual([m['role'] for m in body['messages']],
                         ['system', 'assistant', 'tool'])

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
        async def fake_rows(api_key, **kwargs):
            return [{'url_id': 'p1', 'name': 'AI 项目', 'creator_user_id': 'u1',
                     'custom_conf': {'service_access': {
                         'enabled': True, 'ak_status': 'active'}}}]

        async def fake_reuse(api_key, user_id, **kwargs):
            return {'project': 'p1', 'projectAk': 'pk', 'reused': True}

        with mock.patch.object(client, '_project_rows_or_empty', new=fake_rows), \
                mock.patch.object(client, '_reusable_project', new=fake_reuse):
            got = asyncio.run(client.ensure_project_ak(_API_KEY, 'u1'))
        self.assertEqual(got['projectAk'], 'pk')
        self.assertTrue(got['reused'])

    def test_half_made_project_is_reused_instead_of_recreated(self) -> None:
        """建到一半的项目（云服务没开通）下次直接复用，不再新建。

        旧实现每次拉模型列表都建一个，直到上游回 `QUOTA_EXCEEDED`
        （magpie plugins#2480）。
        """
        rows = [_row('p-half', 'token-farm-meoo-1234', enabled=False,
                     ak='pending')]
        calls: list[tuple[str, str]] = []

        async def fake_rows(api_key, **kwargs):
            return rows

        async def fake_reuse(api_key, user_id, **kwargs):
            return None

        async def fake_cloud(api_key, project, name, **kwargs):
            calls.append((project, name))
            return {'project': project, 'projectAk': 'pk-half'}

        async def no_create(*args, **kwargs):
            raise AssertionError('不该新建项目')

        with mock.patch.dict(os.environ, {'MEOO_PROJECT_ID': ''}), \
                mock.patch.object(client, '_project_rows_or_empty', new=fake_rows), \
                mock.patch.object(client, '_reusable_project', new=fake_reuse), \
                mock.patch.object(client, '_cloud_project_ak', new=fake_cloud), \
                mock.patch.object(config, 'http_client', new=no_create):
            got = asyncio.run(client.ensure_project_ak(_API_KEY, 'u1'))
        self.assertEqual(got['projectAk'], 'pk-half')
        self.assertTrue(got['reused'])
        self.assertEqual(calls, [('p-half', 'token-farm-meoo-1234')])

    def test_cloud_enable_quota_in_200_body_is_a_failure(self) -> None:
        """开通云服务额度满时上游回 200 + {success:false,errCode:QUOTA_EXCEEDED}。

        只判 HTTP 状态会把它当成功，接着轮询凭证、下次刷新继续新建项目
        （meoo 0.1.7）。这里必须当失败，且不再去读环境凭证。
        """
        fake = _FakeHttp({'/cloud': FakeResponse(
            {'success': False, 'errCode': 'QUOTA_EXCEEDED',
             'errMessage': 'quota exceeded'}, 200)})

        async def no_cli(*args, **kwargs):
            raise AssertionError('业务失败后不该继续轮询凭证')

        with mock.patch.object(config, 'http_client', new=lambda *a, **k: fake), \
                mock.patch.object(client, '_cli_call', new=no_cli):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(client._cloud_project_ak(
                    _API_KEY, 'p1', 'n', proxy=None, timeout=1,
                    retry_delay=0, tries=2))
        self.assertEqual(ctx.exception.status, 429)
        self.assertEqual(ctx.exception.code, 'credits_exhausted')
        self.assertIn('反复重试', ctx.exception.message)

    def test_frozen_project_is_not_reused_and_reports_unfreeze(self) -> None:
        rows = [dict(_row('p-frozen', 'AI 项目'), status='frozen')]
        self.assertEqual(client.usable_projects(rows, 'u1'), [])
        self.assertEqual(client.half_made_projects(rows, 'u1'), [])
        self.assertEqual([p['urlId'] for p in client.frozen_projects(rows, 'u1')],
                         ['p-frozen'])

        async def fake_rows(api_key, **kwargs):
            return rows

        async def fake_reuse(api_key, user_id, **kwargs):
            return None

        async def no_create(*args, **kwargs):
            raise AssertionError('只剩冻结项目时不该新建项目')

        with mock.patch.dict(os.environ, {'MEOO_PROJECT_ID': ''}), \
                mock.patch.object(client, '_project_rows_or_empty', new=fake_rows), \
                mock.patch.object(client, '_reusable_project', new=fake_reuse), \
                mock.patch.object(config, 'http_client', new=no_create):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(client.ensure_project_ak(_API_KEY, 'u1'))
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(ctx.exception.code, 'project_frozen')
        self.assertIn('解冻', ctx.exception.message)

    def test_failed_enable_cools_down_before_creating_again(self) -> None:
        """开通失败后同账号 10 分钟内不再新建项目（否则每次刷新多一个）。"""
        client._enable_failed.clear()
        self.addCleanup(client._enable_failed.clear)
        fake = _FakeHttp({
            '/projects': FakeResponse({'data': {'url_id': 'p-new'}}, 201),
            '/cloud': FakeResponse(
                {'success': False, 'errCode': 'QUOTA_EXCEEDED'}, 200),
        })

        async def fake_rows(api_key, **kwargs):
            return []

        async def fake_reuse(api_key, user_id, **kwargs):
            return None

        with mock.patch.dict(os.environ, {'MEOO_PROJECT_ID': ''}), \
                mock.patch.object(client, '_project_rows_or_empty', new=fake_rows), \
                mock.patch.object(client, '_reusable_project', new=fake_reuse), \
                mock.patch.object(config, 'http_client',
                                  new=lambda *a, **k: fake):
            with self.assertRaises(PlatformError) as first:
                asyncio.run(client.ensure_project_ak(_API_KEY, 'u1'))
            self.assertEqual(first.exception.status, 429)
            created = len(fake.posts)
            with self.assertRaises(PlatformError) as second:
                asyncio.run(client.ensure_project_ak(_API_KEY, 'u1'))
        self.assertEqual(second.exception.status, 429)
        self.assertEqual(len(fake.posts), created,
                         '冷却窗口内不该再建项目 / 重开云服务')

    def test_models_401_means_rejected_project_ak_not_expired_signin(self) -> None:
        """网关 401/403 = 项目 AK 不被接受；重读一次 AK 并保存后重试。"""
        saved: dict = {}

        async def fake_models(key, **kwargs):
            if key == 'old':
                raise PlatformError('unauthorized', status=401,
                                    code='login_expired')
            return {'data': [{'id': 'qwen3.8-flash'}]}

        async def fake_cli(path, api_key, **kwargs):
            return {'meooProjectApiKey': 'new'}

        auth = {'apiKey': _API_KEY, 'userId': 'u1', 'projectAk': 'old',
                'project': 'p1',
                'onProjectAk': lambda key, project: saved.update(
                    {'key': key, 'project': project})}
        with mock.patch.object(client, '_models_payload', new=fake_models), \
                mock.patch.object(client, '_cli_call', new=fake_cli):
            rows = asyncio.run(client.fetch_models(auth))
        self.assertEqual([m['id'] for m in rows], ['qwen3.8-flash'])
        self.assertEqual(auth['projectAk'], 'new')
        self.assertEqual(saved['key'], 'new')

    def test_models_401_without_renewal_is_not_login_expired(self) -> None:
        async def fake_models(key, **kwargs):
            raise PlatformError('unauthorized', status=401, code='login_expired')

        auth = {'projectAk': 'old'}          # 没有个人 AK 可重读
        with mock.patch.object(client, '_models_payload', new=fake_models):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(client.fetch_models(auth))
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(ctx.exception.code, 'project_ak_rejected')
        self.assertIn('不是登录失效', ctx.exception.message)

    def test_project_selection_order(self) -> None:
        rows = [_row('p1', '随手建的项目'), _row('p2', 'AI 助手'),
                _row('p3', '别的项目')]
        got = client.select_project_candidates(
            rows, user_id='u1', last_project='p3')
        self.assertEqual([p['urlId'] for p in got], ['p3', 'p2', 'p1'])
        got = client.select_project_candidates(
            rows, user_id='u1', env_project_id='p1', last_project='p3')
        self.assertEqual(got[0]['urlId'], 'p1')
        got = client.select_project_candidates(
            rows, user_id='u1', default_project='p3')
        self.assertEqual(got[0]['urlId'], 'p3')

    def test_explicit_project_that_is_unusable_raises(self) -> None:
        """显式指定却没匹配到可用项目时报错，绝不静默换一个项目。"""
        rows = [_row('p1', 'AI 助手'), _row('p2', '我的', enabled=False)]
        with self.assertRaises(PlatformError) as ctx:
            client.select_project_candidates(rows, user_id='u1',
                                             env_project_id='p2')
        self.assertEqual(ctx.exception.code, 'project_not_found')

    def test_explicit_project_without_credentials_raises(self) -> None:
        """显式项目在列表里但读不到 AK：报错，不回退到列表里的下一个项目。"""
        rows = [_row('p1', 'AI 助手'), _row('p2', '我的项目')]
        read: list[str] = []

        async def fake_rows(api_key, **kwargs):
            return rows

        async def fake_cli(path, api_key, **kwargs):
            read.append(path)
            if '/p1/' in path:
                return {'meooProjectApiKey': 'pk1'}
            raise PlatformError('no key', status=502, code='bad_upstream')

        with mock.patch.dict(os.environ, {'MEOO_PROJECT_ID': 'p2'}), \
                mock.patch.object(client, '_project_rows_or_empty', new=fake_rows), \
                mock.patch.object(client, '_cli_call', new=fake_cli):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(client.ensure_project_ak(_API_KEY, 'u1'))
        self.assertEqual(ctx.exception.code, 'project_not_found')
        self.assertEqual(len(read), 1)

    def test_default_project_from_identity_is_used(self) -> None:
        self.assertEqual(client.default_project_of(
            {'defaultProject': {'url_id': 'p7'}}), 'p7')
        self.assertEqual(client.default_project_of({'projectId': 'p8'}), 'p8')
        self.assertEqual(client.default_project_of({}), '')
        self.assertEqual(client.default_project_of(None), '')
        rows = [_row('p1', '随手建'), _row('p7', '别的')]
        got = client.select_project_candidates(rows, user_id='u1',
                                               default_project='p7')
        self.assertEqual(got[0]['urlId'], 'p7')

    def test_project_rows_are_scoped_to_the_owner(self) -> None:
        rows = [_row('p1', 'AI', owner='u2'), _row('p2', 'AI', owner='u1')]
        self.assertEqual([p['urlId'] for p in client.usable_projects(rows, 'u1')],
                         ['p2'])
        self.assertEqual(client.usable_projects(rows, ''), [])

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

    def test_gateway_key_resolution_passes_last_project(self) -> None:
        """现场开通项目 AK 时带上账号上次选中的项目（参考仓 0.1.3 的选择链）。"""
        seen: dict = {}

        async def fake_ensure(api_key, user_id='', **kwargs):
            seen.update(kwargs)
            return {'project': 'p2', 'projectAk': 'pk2', 'reused': True}

        auth = {'apiKey': _API_KEY, 'userId': 'u1', 'project': 'p2'}
        with mock.patch.object(client, 'ensure_project_ak', new=fake_ensure):
            asyncio.run(client._resolve_gateway_key(auth, proxy=None))
        self.assertEqual(seen.get('last_project'), 'p2')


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

    def test_credits_uses_account_ledger_totals(self) -> None:
        """官方账本 totalGranted / totalConsumed 用于 limit / used（可超额）。"""
        self._seed()

        async def fake_points(auth, **kwargs):
            return {'amount': -95.0, 'total_granted': 7500.0,
                    'total_consumed': 7595.0, 'frozen': 0.0}

        with mock.patch.object(client, 'fetch_points', new=fake_points):
            out = asyncio.run(self.adapter.credits('me_1'))
        self.assertEqual(out['remain'], -95.0)
        self.assertEqual(out['limit'], 7500.0)
        self.assertEqual(out['used'], 7595.0)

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

    def test_auth_passes_last_and_default_project(self) -> None:
        """对话现场开通项目 AK 时要把上次的项目与账号默认项目一起带下去。"""
        auth = self.adapter._auth({'uid': 'me_1', 'apiKey': _API_KEY,
                                   'project': 'p1', 'defaultProject': 'p2'})
        self.assertEqual(auth['project'], 'p1')
        self.assertEqual(auth['defaultProject'], 'p2')

    def test_refresh_persists_default_project_from_identity(self) -> None:
        self._seed()

        async def fake_identity(auth, **kwargs):
            return {'userId': 'u1', 'username': 'n',
                    'defaultProject': {'url_id': 'p9'}}

        async def fake_ensure(*args, **kwargs):
            return {'project': 'p9', 'projectAk': 'pk9'}

        with mock.patch.object(client, 'fetch_identity', new=fake_identity), \
                mock.patch.object(client, 'ensure_project_ak', new=fake_ensure):
            asyncio.run(self.adapter.refresh_account('me_1'))
        raw = store.read_account('me_1')
        self.assertEqual(raw['defaultProject'], 'p9')
        self.assertEqual(raw['projectAk'], 'pk9')
        self.assertEqual(raw['project'], 'p9')

    def test_capabilities_and_registry(self) -> None:
        self.assertTrue(self.adapter.supports_checkin)
        self.assertTrue(self.adapter.supports_cookie_import)
        self.assertFalse(self.adapter.realm_aware)
        self.assertIs(registry.get('meoo'), meoo_singleton)
        self.assertEqual(registry.route_model('meoo/qwen3.8-flash'),
                         ('meoo', 'qwen3.8-flash', None))


if __name__ == '__main__':
    unittest.main()
