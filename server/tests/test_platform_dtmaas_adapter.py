"""蚂蚁数科 DTMaaS 平台：存储、目录、协议层与适配器策略。

全部离线：所有上游请求都替换成假实现 / `httpx.MockTransport`，**不发出任何真实
网络请求**。

钉住的关键事实（协议来自 `magpie-dtmaas-auth` 与 `dsh-antdigital-credits`）：

  · 对话 / 模型目录走 OpenAI 兼容网关（API Key，Bearer）；
  · Credits 余额走控制台（会话 Cookie + tenantId），会话失效不能把仍持有
    API Key 的账号判成登录失效；
  · 模型目录分页拉取并并行查公开目录：标「限时免费」、识别读图、过滤非对话
    模型，热门模型排前；
  · Ling 流式响应干净结束但没有 `[DONE]` 时补一帧，已有终止 / 错误 / 未结束
    choice 或有残留时不补；
  · 没有签到、没有网页登录。
"""
from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx

from server import config, db
from server.platforms import PlatformAdapter, registry
from server.platforms.base import PlatformError
from server.platforms.dtmaas import adapter as dtmaas_singleton
from server.platforms.dtmaas import catalog, client, constants as C, store
from server.platforms.dtmaas.adapter import DtmaasAdapter

_KEY = 'sk-dtmaas-abcdefghijklmnop'
_COOKIE = 'sessionid=abc123; sidebar=1'
_TENANT = 'tenant-1'


def _overview(**overrides) -> dict:
    data = {
        'totalCredit': 100,
        'totalRemainingCredit': 75,
        'totalConsumedCredit': 25,
        'monthlyConsumedCredit': 10,
        'activePackages': [
            {
                'packageDisplayName': '套餐 A',
                'totalCredit': 60,
                'remainingCredit': 50,
                'usedCredit': 10,
                'expireTime': '2026-12-31T12:00:00Z',
            },
            {
                'packageCode': 'pkg-b',
                'totalCredit': 40,
                'remainingCredit': 25,
                'expireDays': 5,
            },
        ],
    }
    data.update(overrides)
    return data


class _FakeStreamResponse:
    """只实现 `aiter_bytes` / `aclose` 的假上游流。"""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.closed = False

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


class DtmaasStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)

    def test_derive_uid_stable_and_prefixed(self) -> None:
        first = store.derive_uid(_KEY)
        self.assertTrue(first.startswith('dt_'))
        self.assertEqual(first, store.derive_uid(f'Bearer {_KEY}'))

    def test_public_account_flags_both_credentials(self) -> None:
        saved = store.save_account({'uid': 'dt_1', 'apiKey': _KEY,
                                    'cookie': _COOKIE, 'tenantId': _TENANT})
        public = store.public_account(saved)
        dumped = json.dumps(public, ensure_ascii=False)
        self.assertNotIn(_KEY, dumped)
        self.assertNotIn(_COOKIE, dumped)
        self.assertTrue(public['has_api_key'])
        self.assertTrue(public['has_cookie'])
        self.assertTrue(public['has_tenant_id'])
        self.assertTrue(public['has_console_token'])
        self.assertEqual(public['tenant_id'], _TENANT)
        self.assertEqual(public['realm'], 'cn')

    def test_normalize_cookie_variants(self) -> None:
        self.assertEqual(store.normalize_cookie('cookie: ' + _COOKIE), _COOKIE)
        self.assertEqual(
            store.normalize_cookie(
                "curl x -H 'cookie: a=1; b=2' -d '{}'"),
            'a=1; b=2')
        self.assertEqual(store.normalize_cookie('-b "a=1; b=2"'), 'a=1; b=2')
        self.assertEqual(
            store.normalize_cookie('{"cookie"="a=1; b=2"}'), 'a=1; b=2')
        self.assertEqual(
            store.normalize_cookie('@{ cookie = "a=1; b=2" }'), 'a=1; b=2')
        self.assertEqual(
            store.normalize_cookie('Cookie: a=1   b=2\nother'), 'a=1 b=2')
        self.assertEqual(store.normalize_cookie(_COOKIE), _COOKIE)
        self.assertEqual(store.normalize_cookie(None), '')

    def test_normalize_tenant_id_strips_quotes(self) -> None:
        self.assertEqual(store.normalize_tenant_id(' "t-1" '), 't-1')
        self.assertEqual(store.normalize_tenant_id(None), '')

    def test_safe_id_rejects_traversal(self) -> None:
        for bad in ('../x', 'a/b', '', 'x' * 200):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    store.safe_id(bad)


class DtmaasCatalogTest(unittest.TestCase):
    def test_seed_models_present(self) -> None:
        models = catalog.default_models()
        ids = [m['id'] for m in models]
        self.assertEqual(len(models), 43)
        self.assertIn('deepseek-v4.1-flash-1214', ids)
        self.assertIn('MiniMax-M2.5', ids)

    def test_vision_reasoning_and_dedupe(self) -> None:
        rows = catalog.normalize([
            {'id': 'ling-3.2-air'},
            {'id': 'LING-3.2-AIR'},
            {'id': 'MiniMax-M2.5'},
            {'id': 'glm-5.4'},
            '',
            'not-a-dict',
        ])
        by_id = {m['id'].lower(): m for m in rows}
        self.assertEqual(len(rows), 3)
        self.assertIn('image', by_id['ling-3.2-air']['modalities'])
        self.assertTrue(by_id['ling-3.2-air']['reasoning'])
        self.assertNotIn('image', by_id['minimax-m2.5']['modalities'])
        self.assertNotIn('image', by_id['glm-5.4']['modalities'])
        self.assertTrue(by_id['glm-5.4']['reasoning'])
        self.assertEqual(by_id['minimax-m2.5']['name'], 'MiniMax-M2.5')

    def test_normalize_model_with_catalog_entry(self) -> None:
        row = {'id': 'new-model-x', 'max_tokens': 4096,
               'created_at': '2026-12-01T08:00:00Z'}
        entry = {
            'name': 'new-model-x',
            'displayName': 'New Model X',
            'contextLength': 200000,
            'maxCompletionTokens': 8192,
            'typeList': ['VISUAL_UNDERSTANDING'],
        }
        model = catalog.normalize_model(row, entry, is_free=True)
        self.assertEqual(model['name'], 'New Model X')
        self.assertEqual(model['context_length'], 200000)
        self.assertEqual(model['max_tokens'], 4096)
        self.assertIn('image', model['modalities'])
        self.assertTrue(model['free'])
        self.assertEqual(model['tag'], '限时免费')
        self.assertEqual(model['release_date'], '2026-12-01')
        self.assertTrue(model['tool_call'])

    def test_is_chat_model_filters_non_chat(self) -> None:
        for bad in ('happywan', 'qwen-audio-3.1-tts-next',
                    'lingdt-decision-fast-1.0', 'foo-video-gen2',
                    'text-embedding-3', '../evil', ''):
            with self.subTest(bad=bad):
                self.assertFalse(catalog.is_chat_model(bad))
        for good in ('deepseek-v4.1-flash-1214', 'ling-3.2-air',
                     'glm-5.4', 'MiniMax-M2.5', 'qwen3-coder-flash'):
            with self.subTest(good=good):
                self.assertTrue(catalog.is_chat_model(good))

    def test_is_chat_model_catalog_compatibility(self) -> None:
        self.assertTrue(catalog.is_chat_model(
            'brand-new-1', {'modelProtocolCompatibility':
                            {'openai_chat_completions': True}}))
        self.assertFalse(catalog.is_chat_model(
            'glm-5.4', {'modelProtocolCompatibility':
                        {'openai_chat_completions': False,
                         'System One': True}}))
        self.assertFalse(catalog.is_chat_model(
            'glm-5.4', {'modelProtocolCompatibility':
                        {'openai_chat_completions': False,
                         'anthropic_messages': True}}))
        # 所有协议都是 false 时退回类型 / 系列判断。
        self.assertTrue(catalog.is_chat_model(
            'glm-5.4', {'modelProtocolCompatibility':
                        {'openai_chat_completions': False},
                        'type': 'TEXT_GENERATE'}))
        self.assertFalse(catalog.is_chat_model(
            'glm-5.4', {'type': 'VIDEO_GENERATE'}))
        self.assertFalse(catalog.is_chat_model(
            'glm-5.4', {'type': 'IMAGE_GENERATE'}))
        self.assertTrue(catalog.is_chat_model(
            'brand-new-2', {'type': 'VISUAL_UNDERSTANDING'}))


class DtmaasClientTest(unittest.TestCase):
    # ── SSE 终止帧补齐 ────────────────────────────────────
    def _stream(self, chunks: list[bytes]) -> bytes:
        async def run() -> bytes:
            fake = _FakeStreamResponse(chunks)

            async def fake_open_stream(*args, **kwargs):
                return fake

            with mock.patch.object(client.gw, 'open_stream',
                                   new=fake_open_stream):
                response = await client.open_chat(
                    {'key': _KEY}, {'model': 'ling-3.2-air', 'stream': True})
                out = b''
                async for chunk in response.aiter_bytes():
                    out += chunk
                await response.aclose()
            self.assertTrue(fake.closed)
            return out

        return asyncio.run(run())

    def test_sse_appends_done_when_cleanly_finished(self) -> None:
        chunk = (b'data: {"choices":[{"index":0,"delta":{"content":"hi"},'
                 b'"finish_reason":null}]}\n\n'
                 b'data: {"choices":[{"index":0,"delta":{},'
                 b'"finish_reason":"stop"}]}\n\n')
        out = self._stream([chunk[:30], chunk[30:]])
        self.assertEqual(out, chunk + b'\ndata: [DONE]\n\n')

    def test_sse_does_not_duplicate_done(self) -> None:
        chunk = (b'data: {"choices":[{"index":0,"delta":{"content":"hi"},'
                 b'"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')
        self.assertEqual(self._stream([chunk]), chunk)

    def test_sse_does_not_append_on_error_or_unfinished(self) -> None:
        finished = (b'data: {"choices":[{"index":0,"delta":{},'
                    b'"finish_reason":"stop"}]}\n\n')
        # 流内 error 帧 / finish_reason=error / 非法 JSON 都算 terminal。
        for tail in (
            b'data: {"error":{"message":"boom"}}\n\n',
            b'data: {"choices":[{"index":0,"delta":{},'
            b'"finish_reason":"error"}]}\n\n',
            b'data: not-json\n\n',
        ):
            with self.subTest(tail=tail):
                out = self._stream([finished, tail])
                self.assertEqual(out, finished + tail)
                self.assertFalse(out.endswith(b'[DONE]\n\n'))
        # 还有未 finish 的 choice。
        open_choice = (b'data: {"choices":[{"index":1,"delta":{"content":"x"},'
                       b'"finish_reason":null}]}\n\n')
        out = self._stream([finished, open_choice])
        self.assertEqual(out, finished + open_choice)
        # 结尾有残留文本（没有换行）。
        rest = (b'data: {"choices":[{"index":0,"delta":{},'
                b'"finish_reason":"stop"}]}')
        out = self._stream([finished, rest])
        self.assertEqual(out, finished + rest)
        self.assertFalse(out.endswith(b'[DONE]\n\n'))

    def test_sse_splits_multibyte_lines_safely(self) -> None:
        line = ('data: {"choices":[{"index":0,"delta":{"content":"你好"},'
                '"finish_reason":null}]}\n\n'
                'data: {"choices":[{"index":0,"delta":{},'
                '"finish_reason":"stop"}]}\n\n').encode('utf-8')
        # 在多字节字符中间切开；原始字节应完整透传。
        cut = line.index('你'.encode('utf-8')) + 1
        out = self._stream([line[:cut], line[cut:]])
        self.assertEqual(out, line + b'\ndata: [DONE]\n\n')

    # ── 控制台会话判定 ────────────────────────────────────
    def test_session_invalid(self) -> None:
        self.assertTrue(client.session_invalid(401, None))
        self.assertTrue(client.session_invalid(403, None))
        self.assertTrue(client.session_invalid(
            200, {'success': False, 'errorCode': 10002}))
        self.assertTrue(client.session_invalid(
            200, {'success': False, 'errorMsg': ' Forbidden '}))
        self.assertTrue(client.session_invalid(
            200, {'success': False, 'errorDetail': 'verifyUserSession failed'}))
        self.assertFalse(client.session_invalid(
            200, {'success': False, 'errorCode': 500, 'errorMsg': 'boom'}))
        self.assertFalse(client.session_invalid(500, None))

    def test_find_tenant_id(self) -> None:
        self.assertEqual(client.find_tenant_id(
            {'data': {'nested': [{'TENANTID': '321'}]}}), '321')
        self.assertEqual(client.find_tenant_id({'tenantId': 42}), '42')
        self.assertEqual(client.find_tenant_id({'tenantId': True}), '')
        self.assertEqual(client.find_tenant_id({'no': 'tenant'}), '')
        deep: dict = {}
        node = deep
        for _ in range(10):
            child: dict = {}
            node['x'] = child
            node = child
        node['tenantId'] = 'too-deep'
        self.assertEqual(client.find_tenant_id(deep), '')
        cyclic: dict = {}
        cyclic['self'] = cyclic
        self.assertEqual(client.find_tenant_id(cyclic), '')

    def test_credits_from_overview(self) -> None:
        now = time.time()
        data = client.credits_from_overview(_overview(), now=now)
        self.assertEqual(data['credits'], 75)
        self.assertEqual(data['remain'], 75.0)
        self.assertEqual(data['limit'], 100.0)
        self.assertEqual(data['used'], 25.0)
        self.assertEqual(data['monthly_used'], 10.0)
        self.assertEqual(data['unit'], 'credits')
        self.assertEqual(len(data['packages']), 2)
        self.assertEqual(data['packages'][0]['name'], '套餐 A')
        self.assertEqual(data['packages'][1]['name'], 'pkg-b')
        self.assertEqual(len(data['expires']), 2)
        self.assertEqual(data['next_expire_at'], 1798718400)  # 2026-12-31T12:00:00Z
        self.assertEqual(data['expires'][0]['amount'], 50.0)

    def test_credits_from_overview_aliases_and_nearest_days(self) -> None:
        now = time.mktime((2026, 12, 20, 10, 0, 0, 0, 0, -1))
        data = client.credits_from_overview({
            'totalCredit': 50,
            'totalRemainCredit': 30,
            'nearestExpireDays': 3,
        }, now=now)
        self.assertEqual(data['remain'], 30.0)
        self.assertEqual(data['used'], 20.0)
        self.assertEqual(data['packages'], [])
        expected = time.mktime((2026, 12, 23, 23, 59, 59, 0, 0, -1))
        self.assertEqual(data['next_expire_at'], int(expected))
        with self.assertRaises(PlatformError):
            client.credits_from_overview({'activePackages': []})

    # ── 控制台 HTTP ───────────────────────────────────────
    def _run_http(self, handler, coro):
        def factory(timeout, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(handler))

        with mock.patch.object(config, 'http_client', new=factory):
            return asyncio.run(coro())

    def test_fetch_credit_overview_success_and_headers(self) -> None:
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen['url'] = str(request.url)
            seen['headers'] = dict(request.headers)
            return httpx.Response(200, json={
                'success': True, 'data': _overview()})

        out = self._run_http(
            handler,
            lambda: client.fetch_credit_overview('t/1', _COOKIE))
        self.assertEqual(out['totalCredit'], 100)
        self.assertIn('/api/v1/tenants/t%2F1/credit/plan/overview',
                      seen['url'])
        self.assertEqual(seen['headers'].get('cookie'), _COOKIE)
        self.assertIn('console/token-plan', seen['headers'].get('referer', ''))

    def test_fetch_credit_overview_session_expired_cases(self) -> None:
        cases = [
            (302, {}, None),
            (401, {'error': 'Unauthorized'}, None),
            (200, {'success': False, 'errorCode': 10002,
                   'errorMsg': 'Forbidden'}, None),
            (200, {'success': False, 'errorDetail': 'verifyUserSession failed'},
             None),
        ]
        for status, body, _ in cases:
            with self.subTest(status=status, body=body):
                def handler(request, status=status, body=body):
                    return httpx.Response(
                        status, json=body,
                        headers={'location': '/login'} if status == 302 else None)

                with self.assertRaises(PlatformError) as caught:
                    self._run_http(
                        handler,
                        lambda: client.fetch_credit_overview(_TENANT, _COOKIE))
                self.assertEqual(caught.exception.status, 401)
                self.assertEqual(caught.exception.code, 'login_expired')

    def test_fetch_credit_overview_html_and_other_errors(self) -> None:
        def html_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text='<!doctype html><html>login</html>')

        with self.assertRaises(PlatformError) as caught:
            self._run_http(
                html_handler,
                lambda: client.fetch_credit_overview(_TENANT, _COOKIE))
        self.assertEqual(caught.exception.code, 'login_expired')

        def err_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, json={'success': False, 'errorMsg': 'boom'})

        with self.assertRaises(PlatformError) as caught:
            self._run_http(
                err_handler,
                lambda: client.fetch_credit_overview(_TENANT, _COOKIE))
        self.assertEqual(caught.exception.status, 502)
        self.assertEqual(caught.exception.code, 'upstream_error')

        def down_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500, text='upstream exploded')

        with self.assertRaises(PlatformError) as caught:
            self._run_http(
                down_handler,
                lambda: client.fetch_credit_overview(_TENANT, _COOKIE))
        self.assertEqual(caught.exception.status, 502)
        self.assertIn('upstream exploded', caught.exception.message)

    def test_fetch_credit_overview_requires_cookie_and_tenant(self) -> None:
        with self.assertRaises(PlatformError) as caught:
            asyncio.run(client.fetch_credit_overview(_TENANT, ''))
        self.assertEqual(caught.exception.code, 'no_cookie')
        with self.assertRaises(PlatformError) as caught:
            asyncio.run(client.fetch_credit_overview('', _COOKIE))
        self.assertEqual(caught.exception.code, 'no_tenant_id')
        with self.assertRaises(PlatformError) as caught:
            asyncio.run(client.fetch_credit_overview('', ''))
        self.assertEqual(caught.exception.code, 'no_cookie')

    def test_probe_user_info_resolves_tenant(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.assertIn('/onexapi/common/spi/userInfo', str(request.url))
            return httpx.Response(200, json={
                'success': True,
                'data': {'user': {'tenantId': 'tenant-9'}},
            })

        tenant = self._run_http(
            handler, lambda: client.probe_user_info(_COOKIE))
        self.assertEqual(tenant, 'tenant-9')

    def test_probe_user_info_expired_and_missing_tenant(self) -> None:
        def expired(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={
                'success': False, 'errorCode': 10002,
                'errorMsg': 'Forbidden'})

        with self.assertRaises(PlatformError) as caught:
            self._run_http(expired, lambda: client.probe_user_info(_COOKIE))
        self.assertEqual(caught.exception.code, 'login_expired')

        def no_tenant(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={'success': True, 'data': {}})

        with self.assertRaises(PlatformError) as caught:
            self._run_http(no_tenant, lambda: client.probe_user_info(_COOKIE))
        self.assertEqual(caught.exception.code, 'no_tenant_id')

    # ── 模型目录 ──────────────────────────────────────────
    def test_fetch_models_pagination_loop_guard(self) -> None:
        calls: list[str] = []

        async def fake_get_json(url, **kwargs):
            calls.append(url)
            if '/model-service/public/page-list' in url:
                return {'success': True, 'data': {'items': [], 'total': 0}}
            self.assertIn('Authorization', kwargs['headers'])
            self.assertEqual(kwargs['headers']['Authorization'],
                             f'Bearer {_KEY}')
            if 'after_id=cur-1' in url:
                return {'data': [{'id': 'glm-5.4'}], 'has_more': True,
                        'last_id': 'cur-1'}
            return {'data': [{'id': 'deepseek-v4.1-flash-1214'}],
                    'has_more': True, 'last_id': 'cur-1'}

        with mock.patch.object(client.gw, 'get_json', new=fake_get_json):
            # 公开目录也走 gw.get_json，由上面的 URL 分流；`_safe_catalog`
            # 不会吃掉模型列表请求。
            out = asyncio.run(client.fetch_models({'key': _KEY}))
        ids = [m['id'] for m in out]
        self.assertEqual(ids, ['deepseek-v4.1-flash-1214', 'glm-5.4'])
        primary_calls = [u for u in calls if '/v1/models?' in u]
        # 第 2 页 last_id 回到已见过的 cur-1，停止而不是死循环。
        self.assertEqual(len(primary_calls), 2)

    def test_fetch_models_401_raises_login_expired(self) -> None:
        async def fake_get_json(url, **kwargs):
            if '/model-service/public/page-list' in url:
                return {'success': True, 'data': {'items': [], 'total': 0}}
            raise PlatformError('nope', status=401, code='login_expired')

        with mock.patch.object(client.gw, 'get_json', new=fake_get_json):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(client.fetch_models({'key': _KEY}))
        self.assertEqual(caught.exception.status, 401)
        self.assertEqual(caught.exception.code, 'login_expired')

    def test_fetch_models_fallback_to_compatible_mode(self) -> None:
        calls: list[str] = []

        async def fake_get_json(url, **kwargs):
            calls.append(url)
            if '/model-service/public/page-list' in url:
                return {'success': True, 'data': {'items': [], 'total': 0}}
            if '/compatible-mode/v1/models' in url:
                return {'data': [{'id': 'deepseek-v4.1-flash-1214'}]}
            raise PlatformError('down', status=502, code='upstream_error')

        with mock.patch.object(client.gw, 'get_json', new=fake_get_json):
            out = asyncio.run(client.fetch_models({'key': _KEY}))
        self.assertEqual([m['id'] for m in out],
                         ['deepseek-v4.1-flash-1214'])
        self.assertTrue(any('/compatible-mode/v1/models' in u for u in calls))

    def test_fetch_models_both_fail_and_catalog_best_effort(self) -> None:
        async def fake_get_json(url, **kwargs):
            if '/model-service/public/page-list' in url:
                raise PlatformError('catalog down', status=502,
                                    code='upstream_error')
            raise PlatformError('down', status=502, code='upstream_error')

        with mock.patch.object(client.gw, 'get_json', new=fake_get_json):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(client.fetch_models({'key': _KEY}))
        self.assertEqual(caught.exception.status, 502)
        self.assertIn('v1', caught.exception.message)
        self.assertIn('compatible-mode', caught.exception.message)

    def test_fetch_models_enriches_free_vision_and_filters_non_chat(self) -> None:
        upstream_rows = [
            {'id': 'happywan'},
            {'id': 'qwen-audio-3.1-tts-next'},
            {'id': 'lingdt-decision-fast-1.0'},
            {'id': 'glm-5.4'},
            {'id': 'ling-3.2-air', 'max_input_tokens': 1024000},
            {'id': 'deepseek-v4.1-flash-1214', 'max_input_tokens': 1000000,
             'max_tokens': 384000},
            {'id': 'deepseek-v4.1-flash-1017'},
        ]

        async def fake_get_json(url, **kwargs):
            if '/model-service/public/page-list' in url:
                if 'free=true' in url:
                    return {'success': True, 'data': {
                        'items': [{'name': 'ling-3.2-air'}], 'total': 1}}
                return {'success': True, 'data': {
                    'items': [
                        {'name': 'Ling-3.2-air', 'displayName': 'Ling 3.2 Air',
                         'contextLength': 1024000,
                         'maxCompletionTokens': 256000,
                         'typeList': ['TEXT_GENERATE',
                                      'VISUAL_UNDERSTANDING']},
                        {'name': 'glm-5.4', 'displayName': 'GLM 5.4',
                         'typeList': ['TEXT_GENERATE']},
                        {'name': 'happywan', 'typeList': ['IMAGE_GENERATE'],
                         'modelProtocolCompatibility': {
                             'openai_chat_completions': False}},
                    ],
                    'total': 3}}
            if '/compatible-mode/v1/models' in url:
                return {'data': upstream_rows}
            return {'data': upstream_rows, 'has_more': False}

        with mock.patch.object(client.gw, 'get_json', new=fake_get_json):
            out = asyncio.run(client.fetch_models({'key': _KEY}))
        ids = [m['id'] for m in out]
        # 热门模型排前；非对话模型全部过滤掉。
        self.assertEqual(ids[:4], [
            'deepseek-v4.1-flash-1214', 'ling-3.2-air',
            'glm-5.4', 'deepseek-v4.1-flash-1017',
        ])
        self.assertIn('deepseek-v4.1-flash-1214', ids)
        self.assertIn('ling-3.2-air', ids)
        self.assertIn('glm-5.4', ids)
        self.assertNotIn('happywan', ids)
        self.assertNotIn('qwen-audio-3.1-tts-next', ids)
        self.assertNotIn('lingdt-decision-fast-1.0', ids)
        by_id = {m['id']: m for m in out}
        ling = by_id['ling-3.2-air']
        self.assertTrue(ling['free'])
        self.assertEqual(ling['tag'], '限时免费')
        self.assertIn('image', ling['modalities'])
        self.assertEqual(ling['name'], 'Ling 3.2 Air')
        self.assertEqual(ling['max_tokens'], 256000)
        self.assertEqual(ling['context_length'], 1024000)
        self.assertTrue(ling['reasoning'])
        self.assertIn('image', by_id['deepseek-v4.1-flash-1214']['modalities'])
        self.assertNotIn('tag', by_id['glm-5.4'])
        self.assertEqual(ids[0], 'deepseek-v4.1-flash-1214')


class DtmaasAdapterTest(unittest.TestCase):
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
        self.adapter = DtmaasAdapter()

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db

    def _seed(self, **overrides) -> dict:
        uid = str(overrides.pop('uid', 'dt_1'))
        data = {
            'uid': uid,
            'apiKey': overrides.pop('apiKey', _KEY),
            'cookie': overrides.pop('cookie', _COOKIE),
            'tenantId': overrides.pop('tenantId', _TENANT),
        }
        data.update(overrides)
        store.save_account(data)
        return data

    # ── 导入 ──────────────────────────────────────────────
    def test_import_all_credentials(self) -> None:
        public = self.adapter.import_account({
            'account': {'api_key': _KEY, 'console_cookie': _COOKIE,
                        'tenant_id': _TENANT}})
        self.assertTrue(public['has_api_key'])
        self.assertTrue(public['has_cookie'])
        self.assertTrue(public['has_tenant_id'])
        self.assertEqual(public['tenant_id'], _TENANT)
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['apiKey'], _KEY)
        self.assertEqual(raw['cookie'], _COOKIE)
        self.assertEqual(raw['tenantId'], _TENANT)
        dumped = json.dumps(public, ensure_ascii=False)
        self.assertNotIn(_KEY, dumped)
        self.assertNotIn(_COOKIE, dumped)

    def test_import_requires_a_credential(self) -> None:
        with self.assertRaises(PlatformError) as caught:
            self.adapter.import_account({'nickname': 'x'})
        self.assertEqual(caught.exception.code, 'invalid_account')
        with self.assertRaises(PlatformError) as caught:
            self.adapter.import_account('not-json')  # type: ignore[arg-type]
        self.assertEqual(caught.exception.code, 'invalid_account')

    def test_import_same_key_merges_and_preserves(self) -> None:
        first = self.adapter.import_account({
            'apiKey': _KEY, 'cookie': _COOKIE, 'tenantId': _TENANT})
        second = self.adapter.import_account({'apiKey': _KEY, 'name': 'n'})
        self.assertEqual(first['uid'], second['uid'])
        self.assertEqual(len(self.adapter.list_accounts()), 1)
        raw = store.read_account(first['uid'])
        self.assertEqual(raw['cookie'], _COOKIE)
        self.assertEqual(raw['tenantId'], _TENANT)
        self.assertEqual(raw['name'], 'n')

    def test_import_same_cookie_matches_existing_uid(self) -> None:
        first = self.adapter.import_account({'apiKey': _KEY, 'cookie': _COOKIE})
        second = self.adapter.import_account({'cookie': _COOKIE,
                                              'tenantId': _TENANT})
        self.assertEqual(first['uid'], second['uid'])
        raw = store.read_account(first['uid'])
        self.assertEqual(raw['apiKey'], _KEY)
        self.assertEqual(raw['tenantId'], _TENANT)
        self.assertEqual(len(self.adapter.list_accounts()), 1)

    def test_import_cookie_only_is_allowed_but_not_selectable(self) -> None:
        public = self.adapter.import_account({'cookie': _COOKIE})
        self.assertTrue(public['has_cookie'])
        self.assertFalse(public['has_api_key'])
        self.assertEqual(self.adapter._candidates(), [])
        self._seed(uid='dt_2', apiKey=_KEY, cookie=_COOKIE)
        ids = [a['uid'] for a in self.adapter._candidates()]
        self.assertEqual(ids, ['dt_2'])

    def test_capabilities(self) -> None:
        self.assertFalse(self.adapter.supports_checkin)
        self.assertFalse(self.adapter.supports_web_login)
        self.assertTrue(self.adapter.supports_cookie_import)
        self.assertTrue(self.adapter.supports_key_import)
        self.assertEqual(self.adapter.import_fields,
                         ('key', 'cookie', 'tenantId'))
        self.assertFalse(self.adapter.realm_aware)
        self.assertEqual(self.adapter.homepage, 'https://maas.antdigital.com')
        self.assertIs(PlatformAdapter.supports_checkin, False)

    # ── 刷新 / 探活 ───────────────────────────────────────
    def test_refresh_key_valid_cookie_valid(self) -> None:
        self._seed()
        seen: dict = {}

        async def fake_models(auth, **kwargs):
            seen['key'] = auth
            return []

        async def fake_overview(tenant, cookie, **kwargs):
            seen['tenant'] = tenant
            seen['cookie'] = cookie
            return _overview()

        with mock.patch.object(client, 'fetch_models', new=fake_models), \
                mock.patch.object(client, 'fetch_credit_overview',
                                  new=fake_overview):
            public = asyncio.run(self.adapter.refresh_account('dt_1'))
        self.assertEqual(seen['key'], {'key': _KEY})
        self.assertEqual(seen['tenant'], _TENANT)
        self.assertEqual(seen['cookie'], _COOKIE)
        self.assertEqual(public['login_state'], '正常')
        raw = store.read_account('dt_1')
        self.assertEqual(raw['consoleState'], 'ok')
        self.assertEqual(raw['consoleError'], '')

    def test_refresh_key_valid_cookie_expired_keeps_login(self) -> None:
        self._seed()

        async def fake_models(auth, **kwargs):
            return []

        async def fake_overview(tenant, cookie, **kwargs):
            raise PlatformError(C.CONSOLE_EXPIRED_MSG, status=401,
                                code='login_expired')

        with mock.patch.object(client, 'fetch_models', new=fake_models), \
                mock.patch.object(client, 'fetch_credit_overview',
                                  new=fake_overview):
            public = asyncio.run(self.adapter.refresh_account('dt_1'))
        self.assertEqual(public['login_state'], '正常')
        self.assertEqual(public['has_api_key'], True)
        raw = store.read_account('dt_1')
        self.assertEqual(raw['consoleState'], 'expired')
        self.assertIn('Cookie', raw['consoleError'])

    def test_refresh_key_invalid_raises_401(self) -> None:
        self._seed()

        async def fake_models(auth, **kwargs):
            raise PlatformError('key dead', status=401, code='login_expired')

        async def fake_overview(tenant, cookie, **kwargs):
            return _overview()

        with mock.patch.object(client, 'fetch_models', new=fake_models), \
                mock.patch.object(client, 'fetch_credit_overview',
                                  new=fake_overview):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(self.adapter.refresh_account('dt_1'))
        self.assertEqual(caught.exception.status, 401)
        self.assertEqual(caught.exception.code, 'login_expired')
        raw = store.read_account('dt_1')
        self.assertEqual(raw['loginState'], '登录已失效')
        self.assertIn('key dead', raw['lastRefreshError'])
        self.assertEqual(raw['consoleState'], 'ok')

    def test_refresh_cookie_only_expired_raises_401(self) -> None:
        self._seed(apiKey='')

        async def fake_overview(tenant, cookie, **kwargs):
            raise PlatformError('cookie dead', status=401,
                                code='login_expired')

        with mock.patch.object(client, 'fetch_credit_overview',
                               new=fake_overview):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(self.adapter.refresh_account('dt_1'))
        self.assertEqual(caught.exception.status, 401)
        raw = store.read_account('dt_1')
        self.assertEqual(raw['loginState'], '登录已失效')
        self.assertEqual(raw['consoleState'], 'expired')

    def test_refresh_resolves_missing_tenant_via_user_info(self) -> None:
        self._seed(tenantId='')
        seen: dict = {}

        async def fake_models(auth, **kwargs):
            return []

        async def fake_user_info(cookie, **kwargs):
            seen['cookie'] = cookie
            return 'tenant-from-info'

        async def fake_overview(tenant, cookie, **kwargs):
            seen['tenant'] = tenant
            return _overview()

        with mock.patch.object(client, 'fetch_models', new=fake_models), \
                mock.patch.object(client, 'probe_user_info',
                                  new=fake_user_info), \
                mock.patch.object(client, 'fetch_credit_overview',
                                  new=fake_overview):
            public = asyncio.run(self.adapter.refresh_account('dt_1'))
        self.assertEqual(seen['cookie'], _COOKIE)
        self.assertEqual(seen['tenant'], 'tenant-from-info')
        self.assertEqual(public['tenant_id'], 'tenant-from-info')
        raw = store.read_account('dt_1')
        self.assertEqual(raw['tenantId'], 'tenant-from-info')
        self.assertEqual(raw['consoleState'], 'ok')

    # ── 积分 / 额度 ───────────────────────────────────────
    def test_credits_requires_cookie(self) -> None:
        self._seed(cookie='')
        with self.assertRaises(PlatformError) as caught:
            asyncio.run(self.adapter.credits('dt_1'))
        self.assertEqual(caught.exception.code, 'no_cookie')
        self.assertEqual(caught.exception.status, 400)

    def test_credits_resolves_missing_tenant_and_persists(self) -> None:
        self._seed(tenantId='')

        async def fake_user_info(cookie, **kwargs):
            return 'tenant-auto'

        async def fake_overview(tenant, cookie, **kwargs):
            self.assertEqual(tenant, 'tenant-auto')
            return _overview()

        with mock.patch.object(client, 'probe_user_info',
                               new=fake_user_info), \
                mock.patch.object(client, 'fetch_credit_overview',
                                  new=fake_overview):
            out = asyncio.run(self.adapter.credits('dt_1'))
        self.assertEqual(out['credits'], 75)
        raw = store.read_account('dt_1')
        self.assertEqual(raw['tenantId'], 'tenant-auto')

    def test_credits_missing_tenant_unresolvable(self) -> None:
        self._seed(tenantId='')

        async def fake_user_info(cookie, **kwargs):
            return ''

        with mock.patch.object(client, 'probe_user_info',
                               new=fake_user_info):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(self.adapter.credits('dt_1'))
        self.assertEqual(caught.exception.code, 'no_tenant_id')
        self.assertEqual(caught.exception.status, 400)

    def test_credits_success_shape_and_cache(self) -> None:
        self._seed()
        calls = {'n': 0}

        async def fake_overview(tenant, cookie, **kwargs):
            calls['n'] += 1
            return _overview()

        with mock.patch.object(client, 'fetch_credit_overview',
                               new=fake_overview):
            first = asyncio.run(self.adapter.credits('dt_1'))
            second = asyncio.run(self.adapter.credits('dt_1'))
        self.assertEqual(calls['n'], 1)
        self.assertIs(first, second)
        self.assertEqual(first['uid'], 'dt_1')
        self.assertEqual(first['source'], 'dtmaas/console')
        self.assertEqual(first['unit'], 'credits')
        self.assertEqual(first['credits'], 75)
        self.assertEqual(first['remain'], 75.0)
        self.assertEqual(first['limit'], 100.0)
        self.assertEqual(first['used'], 25.0)
        self.assertEqual(first['monthly_used'], 10.0)
        self.assertEqual(first['next_expire_at'], 1798718400)
        self.assertEqual(len(first['expires']), 2)
        self.assertEqual(len(first['packages']), 2)
        self.assertFalse(first['checked_in'])
        self.assertTrue(first['checkin_included'])
        self.assertIsNone(first['checkin_credits'])

    def test_credits_stale_fallback_marks_error(self) -> None:
        self._seed()
        mode = {'fail': False}

        async def fake_overview(tenant, cookie, **kwargs):
            if mode['fail']:
                raise PlatformError('upstream down', status=502,
                                    code='upstream_error')
            return _overview()

        with mock.patch.object(client, 'fetch_credit_overview',
                               new=fake_overview):
            first = asyncio.run(self.adapter.credits('dt_1'))
            # 让 TTL 过期，触发重新请求。
            self.adapter._credits['dt_1'] = (0.0, first)
            mode['fail'] = True
            stale = asyncio.run(self.adapter.credits('dt_1'))
        self.assertTrue(stale['stale'])
        self.assertTrue(stale['error'].endswith(C.STALE_SUFFIX))
        self.assertIn('upstream down', stale['error'])
        self.assertEqual(stale['credits'], 75)
        self.assertEqual(first['uid'], stale['uid'])

    def test_credits_cookie_expired_marks_console_not_login(self) -> None:
        self._seed()

        async def fake_overview(tenant, cookie, **kwargs):
            raise PlatformError('cookie expired', status=401,
                                code='login_expired')

        with mock.patch.object(client, 'fetch_credit_overview',
                               new=fake_overview):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(self.adapter.credits('dt_1'))
        self.assertEqual(caught.exception.code, 'login_expired')
        raw = store.read_account('dt_1')
        self.assertNotEqual(raw.get('loginState'), '登录已失效')
        self.assertEqual(raw['consoleState'], 'expired')

    def test_credits_error_without_cache_propagates(self) -> None:
        self._seed()

        async def fake_overview(tenant, cookie, **kwargs):
            raise PlatformError('boom', status=502, code='upstream_error')

        with mock.patch.object(client, 'fetch_credit_overview',
                               new=fake_overview):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(self.adapter.credits('dt_1'))
        self.assertEqual(caught.exception.message, 'boom')

    def test_usage_with_cookie_and_without(self) -> None:
        self._seed()
        self._seed(uid='dt_key_only', cookie='', tenantId='')

        async def fake_overview(tenant, cookie, **kwargs):
            return _overview()

        with mock.patch.object(client, 'fetch_credit_overview',
                               new=fake_overview):
            with_cookie = asyncio.run(self.adapter.usage('dt_1'))
        self.assertEqual(with_cookie['session_usage']['available'], 75.0)
        self.assertTrue(with_cookie['entitlement']['quota_known'])
        self.assertEqual(with_cookie['entitlement']['limit'], 100.0)

        out = asyncio.run(self.adapter.usage('dt_key_only'))
        self.assertIsNone(out['session_usage'])
        self.assertFalse(out['entitlement']['quota_known'])
        self.assertNotIn(_KEY, json.dumps(out, ensure_ascii=False))
        self.assertTrue(out.get('notes'))

    def test_usage_records_error(self) -> None:
        self._seed()

        async def fake_overview(tenant, cookie, **kwargs):
            raise PlatformError('down', status=502, code='upstream_error')

        with mock.patch.object(client, 'fetch_credit_overview',
                               new=fake_overview):
            out = asyncio.run(self.adapter.usage('dt_1'))
        self.assertEqual(out['errors'][0]['endpoint'], 'console')
        self.assertEqual(out['errors'][0]['code'], 'upstream_error')

    # ── 签到：明确不支持 ──────────────────────────────────
    def test_checkin_unsupported(self) -> None:
        self._seed()
        with self.assertRaises(PlatformError) as caught:
            asyncio.run(self.adapter.checkin('dt_1'))
        self.assertEqual(caught.exception.code, 'checkin_unsupported')
        self.assertEqual(caught.exception.status, 400)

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
                'deepseek-v4.1-flash-1214',
                {'messages': [{'role': 'user', 'content': 'hello'}]}))
        self.assertEqual(seen['auth'], {'key': _KEY})
        self.assertEqual(seen['payload']['model'],
                         'deepseek-v4.1-flash-1214')
        self.assertEqual(result.payload['choices'][0]['message']['content'],
                         'hi')

    def test_chat_stream_relays_and_closes(self) -> None:
        self._seed()
        chunks = [
            b'data: {"choices":[{"index":0,"delta":{"content":"hi"},'
            b'"finish_reason":"stop"}]}\n\n',
        ]
        fake = _FakeStreamResponse(chunks)

        async def fake_open_chat(auth, payload, **kwargs):
            fake.positional = {'auth': auth, 'payload': payload,
                               'kwargs': kwargs}
            return client._CompletingResponse(fake)  # type: ignore[arg-type]

        async def run():
            with mock.patch.object(client, 'open_chat',
                                   new=fake_open_chat):
                result = await self.adapter.chat(
                    'deepseek-v4.1-flash-1214',
                    {'stream': True,
                     'messages': [{'role': 'user', 'content': 'hello'}]})
                out = b''
                async for piece in result.raw_stream:  # type: ignore[union-attr]
                    out += piece
                await result.aclose()
            return result, out

        result, out = asyncio.run(run())
        self.assertEqual(out, chunks[0] + b'\ndata: [DONE]\n\n')
        self.assertTrue(fake.closed)
        self.assertEqual(result.model, 'dtmaas/deepseek-v4.1-flash-1214')

    # ── 注册 / 清单 ───────────────────────────────────────
    def test_registered_and_routable(self) -> None:
        self.assertIs(registry.get('dtmaas'), dtmaas_singleton)
        self.assertEqual(
            registry.route_model('dtmaas/deepseek-v4.1-flash-1214'),
            ('dtmaas', 'deepseek-v4.1-flash-1214', None))

    def test_platform_manifest(self) -> None:
        from server.routers import platforms as platforms_router

        with mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name)):
            items = {item['name']: item for item in
                     platforms_router.list_platforms({})['platforms']}
        item = items['dtmaas']
        self.assertEqual(item['label'], '蚂蚁数科 DTMaaS')
        self.assertEqual(item['model_prefix'], 'dtmaas/')
        self.assertTrue(item['supports_credits'])
        self.assertFalse(item['supports_checkin'])
        self.assertTrue(item['supports_cookie_import'])
        self.assertTrue(item['supports_key_import'])
        self.assertEqual(item['import_fields'], ['key', 'cookie', 'tenantId'])
        self.assertEqual(item['homepage'], 'https://maas.antdigital.com')
        self.assertEqual(item['homepage_intl'], '')
        self.assertFalse(item['supports_realm'])


if __name__ == '__main__':  # pragma: no cover
    unittest.main()
