"""QuWork（qurvis）平台：协议层、账号存储、目录、签到 / 积分与适配器策略。

全部离线：上游请求都替换成假实现，**不发出任何真实网络请求**。

钉住的关键事实（协议来自两个 MIT 社区实现，见 docs/reference/quwork-ref.txt）：

  · 模型面 `https://llm.quwork.cn/v1`（Bearer `llmToken`）与平台面
    `https://llm.rrzu.com`（Bearer 平台 `token`）**必须分开**；
  · 两套 token 用途分离：`llmToken` 调模型但读不到积分，平台 `token` 查积分 /
    签到但不能调模型；
  · 续期 `GET /api/user/refresh` 只换平台 token，**绝不动 `llmToken`**；
  · 平台 token 过期只影响积分 / 签到，不冻结账号（对话继续可用）；
  · 上游只支持流式，非流式请求由 `client.chat` 现场聚合 SSE；
  · 签到 claim 只回 `granted/points/consecutive_days`、不回 `next_refresh_at`，
    成功必须以回读 status 的 `claimed === true` 为准；
  · 发码走 form-urlencoded，且登录 / 发码**不带** `X-QurWork-*` 头；
  · 对外公开结构绝不泄漏两段凭据明文。
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from server import config, db
from server.platforms import registry
from server.platforms.base import PlatformError
from server.platforms.quwork import adapter as quwork_singleton
from server.platforms.quwork import catalog, client, constants as C, desktop, login, store
from server.platforms.quwork.adapter import QuWorkAdapter

_LLM = 'sk-quwork-llm-abcdef123456'
_PLATFORM = 'eyJhbGciOiJIUzI1NiJ9.platform-token-abcdef123456.sig'


def _jwt(payload: dict) -> str:
    body = base64.urlsafe_b64encode(
        json.dumps(payload).encode('utf-8')).decode('ascii').rstrip('=')
    return f'eyJhbGciOiJIUzI1NiJ9.{body}.sig'


class _FakeLoginResponse:
    def __init__(self, body: object, status: int = 200) -> None:
        self._body = body
        self.status_code = status
        self.text = json.dumps(body, ensure_ascii=False) if body is not None else ''

    def json(self):
        return self._body


class _FakeLoginHttp:
    """假 httpx.AsyncClient：记录每次 POST 的 URL / 请求头 / 正文。"""

    def __init__(self, response: _FakeLoginResponse) -> None:
        self.response = response
        self.calls: list[tuple[str, dict]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    async def post(self, url: str, **kwargs):
        self.calls.append((url, kwargs))
        return self.response


class QuWorkStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)

    def test_normalize_key_strips_bearer(self) -> None:
        self.assertEqual(store.normalize_key('Bearer sk-abc'), 'sk-abc')
        self.assertEqual(store.normalize_key('authorization: Bearer sk-abc'),
                         'sk-abc')

    def test_public_account_hides_both_tokens(self) -> None:
        saved = store.save_account({
            'uid': 'qw_1', 'llmToken': _LLM, 'token': _PLATFORM,
            'phone': '13800138000', 'expireAt': 1766102400,
            'issuedAt': 1766095200})
        public = store.public_account(saved)
        self.assertTrue(public['has_token'])           # llmToken 是主凭据
        self.assertTrue(public['has_llm_token'])
        self.assertTrue(public['has_platform_token'])
        self.assertTrue(public['has_console_token'])
        self.assertEqual(public['phone'], '13800138000')
        self.assertEqual(public['platform_expires_at'], 1766102400)
        self.assertEqual(public['issued_at'], 1766095200)
        self.assertTrue(public['platform_token_preview'].startswith('…'))
        blob = json.dumps(public, ensure_ascii=False)
        self.assertNotIn(_LLM, blob)
        self.assertNotIn(_PLATFORM, blob)
        self.assertNotIn('abcdef123456', blob)

    def test_public_account_platform_token_only(self) -> None:
        saved = store.save_account({
            'uid': 'qw_2', 'llmToken': '', 'token': _PLATFORM})
        public = store.public_account(saved)
        self.assertFalse(public['has_token'])
        self.assertFalse(public['has_llm_token'])
        self.assertTrue(public['has_platform_token'])
        # 只配平台 token 的账号等同「仅签到」，前端据此不标成过期
        self.assertTrue(public['has_console_token'])
        # 只配平台 token 时主凭据预览兜底到平台 token 的尾部几位
        self.assertEqual(public['token_preview'], store.mask(_PLATFORM))


class QuWorkCatalogTest(unittest.TestCase):
    def test_default_models_include_deepseek_flash(self) -> None:
        rows = catalog.default_models()
        ids = [m['id'] for m in rows]
        self.assertIn('deepseek-flash', ids)
        flash = next(m for m in rows if m['id'] == 'deepseek-flash')
        self.assertEqual(flash['name'], 'DeepSeek-V4.1-Flash')
        self.assertEqual(flash['context_length'], 1000000)
        self.assertTrue(flash['reasoning'])

    def test_from_gateway_merges_seed_specs(self) -> None:
        rows = catalog.from_gateway({'data': [{'id': 'deepseek-flash'}]})
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['name'], 'DeepSeek-V4.1-Flash')
        self.assertEqual(rows[0]['context_length'], 1000000)
        self.assertEqual(rows[0]['max_tokens'], 384000)
        self.assertIn('image', rows[0]['modalities'])

    def test_from_gateway_unknown_vision_model_guessed(self) -> None:
        rows = catalog.from_gateway({'models': ['foo-vl-1']})
        self.assertEqual(rows[0]['modalities'], ['text', 'image'])
        self.assertFalse(rows[0]['reasoning'])

    def test_from_gateway_openai_and_models_shapes(self) -> None:
        rows = catalog.from_gateway({
            'data': [{'id': 'deepseek-v4-pro', 'name': 'Custom'}],
            'models': ['glm-5.2', {'id': 'deepseek-v4-pro'}]})
        ids = [m['id'] for m in rows]
        self.assertEqual(ids, ['deepseek-v4-pro', 'glm-5.2'])
        self.assertEqual(rows[0]['name'], 'Custom')

    def test_normalize_is_idempotent(self) -> None:
        once = catalog.from_gateway({'models': ['glm-5.2', 'glm-5.2']})
        twice = catalog.normalize(once)
        self.assertEqual([m['id'] for m in once], [m['id'] for m in twice])
        self.assertEqual(len(once), 1)

    def test_normalize_ignores_garbage(self) -> None:
        self.assertEqual(catalog.normalize([None, 3, {'id': ''}]), [])
        self.assertEqual(catalog.normalize('not-a-list'), [])


class QuWorkShapeBodyTest(unittest.TestCase):
    def test_deepseek_gets_thinking_and_high_effort_by_default(self) -> None:
        body = client.shape_body(
            {'model': 'deepseek-flash',
             'messages': [{'role': 'user', 'content': 'hi'}]},
            stream=True)
        self.assertTrue(body['stream'])
        self.assertEqual(body['stream_options'], {'include_usage': True})
        self.assertEqual(body['thinking'], {'type': 'enabled'})
        self.assertEqual(body['reasoning_effort'], 'high')

    def test_deepseek_explicit_off_never_sends_off_to_upstream(self) -> None:
        for payload in (
            {'model': 'deepseek-flash', 'reasoning_effort': 'off'},
            {'model': 'deepseek-flash', 'thinking': False},
            {'model': 'deepseek-flash', 'enable_thinking': False},
        ):
            body = client.shape_body(payload, stream=True)
            self.assertNotIn('reasoning_effort', body)
            self.assertEqual(body['thinking'], {'type': 'disabled'})

    def test_non_deepseek_does_not_get_deepseek_defaults(self) -> None:
        glm = client.shape_body({'model': 'glm-5.2'}, stream=True)
        self.assertNotIn('thinking', glm)
        self.assertNotIn('reasoning_effort', glm)
        qwen = client.shape_body({'model': 'qwen3.8-max'}, stream=True)
        self.assertNotIn('thinking', qwen)
        self.assertNotIn('reasoning_effort', qwen)

    def test_glm_and_qwen_explicit_off_sends_disabled(self) -> None:
        glm = client.shape_body(
            {'model': 'glm-5.2', 'reasoning_effort': 'none'}, stream=True)
        self.assertEqual(glm['thinking'], {'type': 'disabled'})
        self.assertNotIn('reasoning_effort', glm)
        qwen = client.shape_body(
            {'model': 'qwen3.8-max', 'enable_thinking': False}, stream=True)
        self.assertEqual(qwen['thinking'], {'type': 'disabled'})
        self.assertIs(qwen['enable_thinking'], False)

    def test_kimi_minimax_doubao_ignore_thinking(self) -> None:
        for model in ('kimi-k3', 'MiniMax-M2.5', 'Doubao-Seed-2.0-Code'):
            body = client.shape_body({'model': model, 'thinking': False},
                                     stream=True)
            self.assertNotIn('thinking', body)

    def test_non_stream_drops_stream_options(self) -> None:
        body = client.shape_body(
            {'model': 'deepseek-flash', 'stream_options': {'include_usage': True}},
            stream=False)
        self.assertFalse(body['stream'])
        self.assertNotIn('stream_options', body)

    def test_original_payload_not_mutated(self) -> None:
        payload = {'model': 'deepseek-flash', 'reasoning_effort': 'off'}
        client.shape_body(payload, stream=True)
        self.assertEqual(payload, {'model': 'deepseek-flash',
                                   'reasoning_effort': 'off'})


class QuWorkClientTest(unittest.TestCase):
    def test_model_headers_include_client_markers(self) -> None:
        headers = client._model_headers(_LLM)
        self.assertEqual(headers['Authorization'], f'Bearer {_LLM}')
        self.assertEqual(headers['X-QurWork-Env'], 'prod')
        self.assertEqual(headers['X-QurWork-Version'], '1.7.5')
        self.assertEqual(headers['User-Agent'], C.UA)
        self.assertEqual(headers['Accept'], 'application/json')

    def test_platform_headers_have_no_client_markers(self) -> None:
        headers = client._platform_headers('ptok')
        self.assertEqual(headers['Authorization'], 'Bearer ptok')
        self.assertEqual(headers['Accept'], 'application/json')
        self.assertEqual(headers['User-Agent'], C.UA)
        self.assertFalse(any(k.lower().startswith('x-qurwork')
                             for k in headers))

    def test_parse_models_handles_shapes(self) -> None:
        self.assertEqual(
            [m['id'] for m in client._parse_models(
                {'data': [{'id': 'a'}, 'b', {'id': 'A'}]})], ['a', 'b'])
        self.assertEqual(
            [m['id'] for m in client._parse_models({'models': ['x']})], ['x'])
        self.assertEqual(client._parse_models({'bad': 1}), [])
        self.assertEqual(client._parse_models(None), [])

    def test_aggregate_merges_content_reasoning_and_usage(self) -> None:
        frames = [
            {'id': 'cmpl-1', 'created': 1700000000,
             'choices': [{'delta': {'role': 'assistant',
                                    'reasoning_content': '想'}}]},
            {'choices': [{'delta': {'reasoning_content': '一下',
                                    'content': '你'}}]},
            {'choices': [{'delta': {'content': '好'},
                          'finish_reason': 'stop'}],
             'usage': {'prompt_tokens': 3, 'completion_tokens': 2,
                       'total_tokens': 5}},
        ]
        out = client.aggregate(frames, 'deepseek-flash')
        self.assertEqual(out['object'], 'chat.completion')
        self.assertEqual(out['id'], 'cmpl-1')
        self.assertEqual(out['model'], 'deepseek-flash')
        message = out['choices'][0]['message']
        self.assertEqual(message['content'], '你好')
        self.assertEqual(message['reasoning_content'], '想一下')
        self.assertEqual(out['usage']['total_tokens'], 5)
        self.assertEqual(out['choices'][0]['finish_reason'], 'stop')

    def test_aggregate_joins_tool_calls_by_index(self) -> None:
        frames = [
            {'choices': [{'delta': {'tool_calls': [
                {'index': 0, 'id': 'call_1', 'type': 'function',
                 'function': {'name': 'read_file', 'arguments': '{"pa'}}]}}]},
            {'choices': [{'delta': {'tool_calls': [
                {'index': 0, 'function': {'arguments': 'th":"a"}'}},
                {'index': 1, 'id': 'call_2', 'type': 'function',
                 'function': {'name': 'list', 'arguments': '{}'}}]}}]},
            {'choices': [{'delta': {}, 'finish_reason': 'stop'}]},
        ]
        out = client.aggregate(frames, 'deepseek-flash')
        choice = out['choices'][0]
        calls = choice['message']['tool_calls']
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]['function']['name'], 'read_file')
        self.assertEqual(calls[0]['function']['arguments'], '{"path":"a"}')
        self.assertEqual(calls[1]['id'], 'call_2')
        self.assertEqual(choice['finish_reason'], 'tool_calls')

    def test_aggregate_error_without_content_raises(self) -> None:
        with self.assertRaises(PlatformError) as caught:
            client.aggregate(
                [{'error': {'message': 'upstream exploded'}}],
                'deepseek-flash')
        self.assertEqual(caught.exception.status, 502)
        self.assertIn('upstream exploded', caught.exception.message)

    def test_frames_ignores_comments_and_bad_lines(self) -> None:
        text = (': keepalive\n'
                'data: {"choices":[]}\n'
                'data: not-json\n'
                'data: [DONE]\n')
        self.assertEqual(client._frames(text), [{'choices': []}])

    def test_open_chat_shapes_body_and_headers(self) -> None:
        seen: dict = {}

        async def fake_open(url, *, headers, body, **kwargs):
            seen.update({'url': url, 'headers': headers, 'body': body})
            return object()

        with mock.patch.object(client.gw, 'open_stream', new=fake_open):
            asyncio.run(client.open_chat(
                {'llmToken': _LLM},
                {'model': 'deepseek-flash',
                 'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(seen['url'], C.MODEL_BASE + C.CHAT_PATH)
        self.assertTrue(seen['body']['stream'])
        self.assertEqual(seen['body']['stream_options'],
                         {'include_usage': True})
        self.assertEqual(seen['body']['thinking'], {'type': 'enabled'})
        self.assertEqual(seen['headers']['Authorization'], f'Bearer {_LLM}')
        self.assertEqual(seen['headers']['Accept'], 'text/event-stream')
        self.assertEqual(seen['headers']['X-QurWork-Env'], 'prod')

    def test_chat_aggregates_sse_from_open_chat(self) -> None:
        sse = (
            'data: {"id":"c1","choices":[{"delta":{"content":"你"}}]}\n\n'
            'data: {"choices":[{"delta":{"content":"好"}}]}\n\n'
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}],'
            '"usage":{"prompt_tokens":1,"completion_tokens":2,'
            '"total_tokens":3}}\n\n'
            'data: [DONE]\n\n'
        ).encode('utf-8')

        class _Resp:
            def __init__(self) -> None:
                self.closed = False

            async def aread(self) -> bytes:
                return sse

            async def aclose(self) -> None:
                self.closed = True

        resp = _Resp()
        seen: dict = {}

        async def fake_open(auth, payload, **kwargs):
            seen['payload'] = payload
            return resp

        with mock.patch.object(client, 'open_chat', new=fake_open):
            out = asyncio.run(client.chat(
                {'llmToken': _LLM},
                {'model': 'deepseek-flash',
                 'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(out['choices'][0]['message']['content'], '你好')
        self.assertEqual(out['usage']['total_tokens'], 3)
        self.assertEqual(seen['payload']['model'], 'deepseek-flash')
        self.assertTrue(resp.closed)

    def test_fetch_models_uses_model_plane_and_llm_token(self) -> None:
        seen: dict = {}

        async def fake_get(url, *, headers, **kwargs):
            seen.update({'url': url, 'headers': headers})
            return {'data': [{'id': 'deepseek-flash'}]}

        with mock.patch.object(client.gw, 'get_json', new=fake_get):
            rows = asyncio.run(client.fetch_models({'llmToken': _LLM}))
        self.assertEqual([r['id'] for r in rows], ['deepseek-flash'])
        self.assertEqual(seen['url'], C.MODEL_BASE + C.MODELS_PATH)
        self.assertEqual(seen['headers']['Authorization'], f'Bearer {_LLM}')

    def test_fetch_models_without_llm_token_raises(self) -> None:
        with self.assertRaises(PlatformError) as caught:
            asyncio.run(client.fetch_models({'llmToken': ''}))
        self.assertEqual(caught.exception.status, 401)
        self.assertEqual(caught.exception.code, 'login_expired')

    def test_entitlement_reads_points_entitlement_strings(self) -> None:
        ent = client.entitlement_of({'data': {
            'amount': 0, 'quota': 0, 'used_quota': 0,
            'points_entitlement': {
                'total_points': '1099.60', 'permanent_points': '1099.60',
                'limited_points': '0.00', 'active_subscription': None}}})
        self.assertEqual(ent['total'], 1099.6)
        self.assertEqual(ent['permanent'], 1099.6)
        self.assertEqual(ent['limited'], 0.0)
        self.assertIsNone(ent['subscription'])

    def test_entitlement_falls_back_when_points_entitlement_missing(self) -> None:
        self.assertEqual(client.entitlement_of({'data': {'points': 42}})['total'],
                         42.0)
        self.assertEqual(client.entitlement_of({'data': {'amount': 7}})['total'],
                         7.0)
        self.assertIsNone(client.entitlement_of({'data': {'amount': 0}})['total'])

    def test_jwt_helpers_decode_iat(self) -> None:
        token = _jwt({'iat': 1766095200, 'exp': 1766102400})
        self.assertEqual(client.jwt_claims(token)['iat'], 1766095200)
        self.assertEqual(client.jwt_server_time(token), 1766095200)
        self.assertEqual(client.jwt_claims('not-a-jwt'), {})
        self.assertEqual(client.jwt_server_time('not-a-jwt'), 0.0)

    def test_expires_of_defaults_to_two_hours(self) -> None:
        self.assertEqual(client.expires_of(0, 1000), 1000 + C.TOKEN_TTL)
        self.assertEqual(client.expires_of(None, 1000), 1000 + C.TOKEN_TTL)
        self.assertEqual(client.expires_of('bad', 1000), 1000 + C.TOKEN_TTL)
        self.assertEqual(client.expires_of(2000, 1000), 2000.0)
        # 毫秒级时间戳（真实 `expiresAt`）折成秒
        self.assertEqual(client.expires_of(1766102400000, 1000), 1766102400.0)

    def test_should_refresh_uses_half_life_or_one_hour_window(self) -> None:
        issued = 1000.0
        expire = issued + C.TOKEN_TTL
        # 总有效期 2h：剩 1h 以上不续，剩 ≤ 1h（正好 50%）续
        self.assertFalse(client.should_refresh(expire, issued,
                                               now=issued + 3599))
        self.assertTrue(client.should_refresh(expire, issued,
                                              now=issued + 3600))
        # 没有签发时间：只剩 ≤ 1h 才续
        self.assertFalse(client.should_refresh(expire, 0, now=issued + 3000))
        self.assertTrue(client.should_refresh(expire, 0, now=issued + 3601))
        self.assertTrue(client.should_refresh(issued, issued, now=issued))
        self.assertFalse(client.should_refresh(0, issued, now=issued))

    def test_platform_call_falls_back_to_backup_base(self) -> None:
        import httpx

        hosts: list[str] = []
        headers_seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            hosts.append(request.url.host)
            headers_seen.update(dict(request.headers))
            if request.url.host == 'llm.rrzu.com':
                return httpx.Response(502, text='bad gateway')
            return httpx.Response(200, json={
                'success': True, 'data': {'points_entitlement': {
                    'total_points': '12.50'}}})

        def factory(timeout, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(handler))

        with mock.patch.object(config, 'http_client', new=factory):
            data = asyncio.run(client.fetch_self({'token': 'ptok'}))
        self.assertEqual(data['points_entitlement']['total_points'], '12.50')
        self.assertEqual(hosts, ['llm.rrzu.com', 'qurwork-llm.rrzu.com'])
        self.assertEqual(headers_seen.get('authorization'), 'Bearer ptok')
        self.assertFalse(any(k.startswith('x-qurwork')
                             for k in headers_seen))

    def test_platform_call_business_failure_does_not_retry(self) -> None:
        import httpx

        hosts: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            hosts.append(request.url.host)
            return httpx.Response(200, json={
                'success': False, 'message': '积分接口拒绝'})

        def factory(timeout, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(handler))

        with mock.patch.object(config, 'http_client', new=factory):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(client.fetch_self({'token': 'ptok'}))
        self.assertIn('积分接口拒绝', caught.exception.message)
        self.assertEqual(hosts, ['llm.rrzu.com'])

    def test_platform_error_status_mapping(self) -> None:
        self.assertEqual(client.platform_error_of({}, 401).code, 'login_expired')
        self.assertEqual(client.platform_error_of({}, 403).status, 401)
        self.assertEqual(client.platform_error_of({}, 429).status, 429)
        self.assertEqual(client.platform_error_of({}, 429).code, 'rate_limited')
        self.assertEqual(client.platform_error_of({}, 500).status, 502)
        self.assertEqual(client.platform_error_of({}, 500).code, 'upstream_error')
        err = client.platform_error_of(
            {'success': False, 'message': '验证码发送过于频繁'}, 200)
        self.assertIn('发送过于频繁', err.message)

    def test_refresh_token_returns_new_token_and_expire(self) -> None:
        seen: dict = {}

        async def fake_call(auth, path, **kwargs):
            seen['path'] = path
            seen['token'] = auth['token']
            return {'token': 'new-token', 'expire': 1766102400}

        with mock.patch.object(client, '_platform_call', new=fake_call):
            out = asyncio.run(client.refresh_token({'token': 'old-token'}))
        self.assertEqual(seen, {'path': C.REFRESH_PATH, 'token': 'old-token'})
        self.assertEqual(out, {'token': 'new-token', 'expire': 1766102400})

    def test_refresh_token_missing_token_is_bad_upstream(self) -> None:
        async def fake_call(auth, path, **kwargs):
            return {'expire': 123}

        with mock.patch.object(client, '_platform_call', new=fake_call):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(client.refresh_token({'token': 'old'}))
        self.assertEqual(caught.exception.status, 502)
        self.assertEqual(caught.exception.code, 'bad_upstream')

    def test_refresh_token_without_platform_token_rejected(self) -> None:
        with self.assertRaises(PlatformError) as caught:
            asyncio.run(client.refresh_token({'token': ''}))
        self.assertEqual(caught.exception.code, 'no_platform_token')

    def test_daily_status_and_claim_paths(self) -> None:
        seen: list[tuple[str, str]] = []

        async def fake_call(auth, path, *, method='GET', **kwargs):
            seen.append((method, path))
            if path == C.DAILY_STATUS_PATH:
                return {'claimed': True, 'can_claim': False}
            return {'granted': 5, 'points': 5, 'consecutive_days': 2}

        with mock.patch.object(client, '_platform_call', new=fake_call):
            status = asyncio.run(client.daily_status({'token': 't'}))
            claim = asyncio.run(client.daily_claim({'token': 't'}))
        self.assertTrue(status['claimed'])
        self.assertEqual(claim['granted'], 5)
        self.assertEqual(seen, [('GET', C.DAILY_STATUS_PATH),
                                ('POST', C.DAILY_CLAIM_PATH)])

    def test_send_verify_code_form_urlencoded_without_client_headers(self) -> None:
        fake = _FakeLoginHttp(_FakeLoginResponse(
            {'success': True, 'message': '验证码发送成功'}))
        with mock.patch.object(client.httpx, 'AsyncClient',
                               new=lambda *a, **k: fake):
            asyncio.run(client.send_verify_code('13800138000'))
        self.assertEqual(len(fake.calls), 1)
        url, kwargs = fake.calls[0]
        self.assertEqual(url, C.PLATFORM_BASE + C.SEND_CODE_PATH)
        self.assertEqual(kwargs['content'], 'phone=13800138000&type=login')
        headers = kwargs['headers']
        self.assertEqual(headers['Content-Type'],
                         'application/x-www-form-urlencoded')
        self.assertFalse(any(k.lower().startswith('x-qurwork')
                             for k in headers))
        self.assertEqual(headers['User-Agent'], C.UA)

    def test_send_verify_code_passes_business_message_through(self) -> None:
        fake = _FakeLoginHttp(_FakeLoginResponse(
            {'success': False, 'message': '验证码发送过于频繁'}))
        with mock.patch.object(client.httpx, 'AsyncClient',
                               new=lambda *a, **k: fake):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(client.send_verify_code('13800138000'))
        self.assertIn('过于频繁', caught.exception.message)

    def test_login_with_code_sends_json_and_parses_tokens(self) -> None:
        fake = _FakeLoginHttp(_FakeLoginResponse({
            'success': True,
            'data': {'token': 'ptok', 'llm_token': _LLM, 'expire': 1766102400,
                     'user': {'phone': '13800138000', 'nickname': 'tester'}},
        }))
        with mock.patch.object(client.httpx, 'AsyncClient',
                               new=lambda *a, **k: fake):
            out = asyncio.run(client.login_with_code(
                '13800138000', '123456', 'dev-id'))
        url, kwargs = fake.calls[0]
        self.assertEqual(url, C.PLATFORM_BASE + C.LOGIN_PATH)
        body = json.loads(kwargs['content'].decode('utf-8'))
        self.assertEqual(body, {
            'phone': '13800138000', 'verification_code': '123456',
            'platform': 'qurvis', 'device_identifier': 'dev-id',
            'device_uuid': ''})
        headers = kwargs['headers']
        self.assertFalse(any(k.lower().startswith('x-qurwork')
                             for k in headers))
        self.assertEqual(out['token'], 'ptok')
        self.assertEqual(out['llmToken'], _LLM)
        self.assertEqual(out['expire'], 1766102400)
        self.assertEqual(out['user']['phone'], '13800138000')

    def test_login_with_code_missing_llm_token_is_bad_upstream(self) -> None:
        fake = _FakeLoginHttp(_FakeLoginResponse({
            'success': True, 'data': {'token': 'ptok'}}))
        with mock.patch.object(client.httpx, 'AsyncClient',
                               new=lambda *a, **k: fake):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(client.login_with_code('13800138000', '123456'))
        self.assertEqual(caught.exception.code, 'bad_upstream')

    def test_login_with_code_business_failure(self) -> None:
        fake = _FakeLoginHttp(_FakeLoginResponse(
            {'success': False, 'message': '验证码错误'}, 200))
        with mock.patch.object(client.httpx, 'AsyncClient',
                               new=lambda *a, **k: fake):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(client.login_with_code('13800138000', '000000'))
        self.assertIn('验证码错误', caught.exception.message)


class QuWorkAdapterTest(unittest.TestCase):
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
        self.adapter = QuWorkAdapter()

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db

    def _seed(self, **overrides) -> dict:
        data = {
            'uid': str(overrides.pop('uid', 'qw_1')),
            'llmToken': overrides.pop('llmToken', _LLM),
            'token': overrides.pop('token', _PLATFORM),
            'issuedAt': overrides.pop('issuedAt', time.time()),
            'expireAt': overrides.pop('expireAt', time.time() + C.TOKEN_TTL),
        }
        data.update(overrides)
        store.save_account(data)
        return data

    # ── 导入 / uid 复用 ──────────────────────────────────
    def test_import_requires_a_credential(self) -> None:
        with self.assertRaises(PlatformError) as caught:
            self.adapter.import_account({'name': 'x'})
        self.assertEqual(caught.exception.code, 'invalid_account')

    def test_import_dual_credentials(self) -> None:
        public = self.adapter.import_account({
            'llmToken': _LLM, 'token': _PLATFORM,
            'phone': '13800138000'})
        self.assertTrue(public['has_token'])
        self.assertTrue(public['has_llm_token'])
        self.assertTrue(public['has_platform_token'])
        self.assertEqual(public['phone'], '13800138000')
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['llmToken'], _LLM)
        self.assertEqual(raw['token'], _PLATFORM)
        blob = json.dumps(public, ensure_ascii=False)
        self.assertNotIn(_LLM, blob)
        self.assertNotIn(_PLATFORM, blob)

    def test_import_llm_token_only(self) -> None:
        public = self.adapter.import_account({'key': _LLM})
        self.assertTrue(public['has_llm_token'])
        self.assertFalse(public['has_platform_token'])
        self.assertFalse(self.adapter.checkin_eligible({'has_platform_token': False}))
        raw = store.read_account(public['uid'])
        self.assertFalse(self.adapter.checkin_eligible(raw))

    def test_import_same_llm_token_reuses_uid(self) -> None:
        first = self.adapter.import_account({'llmToken': _LLM})
        second = self.adapter.import_account({
            'llmToken': _LLM, 'token': _PLATFORM, 'name': 'n'})
        self.assertEqual(first['uid'], second['uid'])
        self.assertEqual(len(self.adapter.list_accounts()), 1)
        raw = store.read_account(first['uid'])
        self.assertEqual(raw['token'], _PLATFORM)

    def test_import_same_platform_token_reuses_uid(self) -> None:
        first = self.adapter.import_account({'token': _PLATFORM})
        second = self.adapter.import_account({
            'llmToken': _LLM, 'token': _PLATFORM})
        self.assertEqual(first['uid'], second['uid'])
        self.assertEqual(len(self.adapter.list_accounts()), 1)
        raw = store.read_account(first['uid'])
        self.assertEqual(raw['llmToken'], _LLM)

    def test_import_long_access_token_classified_as_platform_token(self) -> None:
        long_token = 'platform-access-' + 'x' * 48
        public = self.adapter.import_account({'accessToken': long_token})
        self.assertFalse(public['has_llm_token'])
        self.assertTrue(public['has_platform_token'])
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['token'], long_token)
        self.assertEqual(raw['llmToken'], '')

    def test_import_access_token_with_sk_prefix_stays_llm_token(self) -> None:
        public = self.adapter.import_account({'accessToken': _LLM})
        self.assertTrue(public['has_llm_token'])
        self.assertFalse(public['has_platform_token'])

    def test_import_derives_expire_from_jwt_iat(self) -> None:
        issued = 1766095200
        token = _jwt({'iat': issued})
        public = self.adapter.import_account({'token': token})
        raw = store.read_account(public['uid'])
        self.assertEqual(int(raw['issuedAt']), issued)
        self.assertEqual(int(raw['expireAt']), issued + C.TOKEN_TTL)

    def test_import_preserves_existing_token_when_omitted(self) -> None:
        first = self.adapter.import_account({'llmToken': _LLM, 'token': _PLATFORM})
        second = self.adapter.import_account({'llmToken': _LLM, 'name': 'n2'})
        self.assertEqual(first['uid'], second['uid'])
        raw = store.read_account(first['uid'])
        self.assertEqual(raw['token'], _PLATFORM)
        self.assertEqual(raw['name'], 'n2')

    # ── 选号：只有模型凭据的账号才可对话 ──────────────────
    def test_candidates_only_include_llm_token_accounts(self) -> None:
        self._seed(uid='qw_1', llmToken=_LLM, token=_PLATFORM)
        self._seed(uid='qw_2', llmToken='', token='platform-only')
        ids = [a['uid'] for a in self.adapter._candidates()]
        self.assertEqual(ids, ['qw_1'])

    def test_checkin_eligible_accepts_public_account(self) -> None:
        self.assertTrue(self.adapter.checkin_eligible({'has_platform_token': True}))
        self.assertFalse(self.adapter.checkin_eligible({'has_platform_token': False}))

    # ── 平台 token 续期 ───────────────────────────────────
    def test_platform_auth_refreshes_token_without_touching_llm_token(self) -> None:
        now = time.time()
        self._seed(uid='qw_1', issuedAt=now - 5000,
                   expireAt=now + 100)          # 已进入续期窗口
        seen: dict = {}

        async def fake_refresh(auth, **kwargs):
            seen['auth'] = dict(auth)
            return {'token': 'new-platform-token', 'expire': now + 7200}

        with mock.patch.object(client, 'refresh_token', new=fake_refresh):
            auth = asyncio.run(self.adapter._platform_auth(
                store.read_account('qw_1')))
        self.assertEqual(seen['auth']['token'], _PLATFORM)
        self.assertEqual(seen['auth']['llmToken'], _LLM)
        self.assertEqual(auth['token'], 'new-platform-token')
        self.assertEqual(auth['llmToken'], _LLM)
        raw = store.read_account('qw_1')
        self.assertEqual(raw['token'], 'new-platform-token')
        self.assertEqual(raw['llmToken'], _LLM)       # 绝不动模型凭据
        self.assertEqual(int(raw['expireAt']), int(now + 7200))
        self.assertGreaterEqual(raw['tokenRefreshAt'], now)

    def test_platform_auth_skips_refresh_when_fresh(self) -> None:
        now = time.time()
        self._seed(uid='qw_1', issuedAt=now, expireAt=now + C.TOKEN_TTL)

        async def no_refresh(*args, **kwargs):
            raise AssertionError('未进入续期窗口不该续期')

        with mock.patch.object(client, 'refresh_token', new=no_refresh):
            auth = asyncio.run(self.adapter._platform_auth(
                store.read_account('qw_1')))
        self.assertEqual(auth['token'], _PLATFORM)

    def test_platform_auth_throttles_refresh_for_60_seconds(self) -> None:
        now = time.time()
        self._seed(uid='qw_1', issuedAt=now - 7000, expireAt=now + 200,
                   tokenRefreshAt=now - 10)

        async def no_refresh(*args, **kwargs):
            raise AssertionError('60 秒内不该重复续期')

        with mock.patch.object(client, 'refresh_token', new=no_refresh):
            auth = asyncio.run(self.adapter._platform_auth(
                store.read_account('qw_1')))
        self.assertEqual(auth['token'], _PLATFORM)

    def test_platform_auth_failure_only_records_timestamp(self) -> None:
        now = time.time()
        self._seed(uid='qw_1', issuedAt=now - 7000, expireAt=now + 200)

        async def failing_refresh(*args, **kwargs):
            raise PlatformError('续期接口挂了', status=502,
                                code='upstream_error')

        with mock.patch.object(client, 'refresh_token', new=failing_refresh):
            with self.assertRaises(PlatformError):
                asyncio.run(self.adapter._platform_auth(
                    store.read_account('qw_1')))
        raw = store.read_account('qw_1')
        self.assertEqual(raw['token'], _PLATFORM)
        self.assertEqual(raw['llmToken'], _LLM)
        self.assertEqual(int(raw['expireAt']), int(now + 200))
        self.assertGreaterEqual(raw['tokenRefreshAt'], now)

    def test_platform_call_401_forces_refresh_and_retries_once(self) -> None:
        now = time.time()
        self._seed(uid='qw_1', issuedAt=now, expireAt=now + C.TOKEN_TTL)
        calls: list[str] = []
        refreshed: list[str] = []

        async def fake_fetch_self(auth, **kwargs):
            calls.append(auth['token'])
            if auth['token'] == _PLATFORM:
                raise PlatformError('unauthorized', status=401,
                                    code='login_expired')
            return {'points_entitlement': {'total_points': '12.50'}}

        async def fake_refresh(auth, **kwargs):
            refreshed.append(auth['token'])
            return {'token': 'new-platform-token', 'expire': now + 7200}

        with mock.patch.object(client, 'fetch_self', new=fake_fetch_self), \
                mock.patch.object(client, 'refresh_token', new=fake_refresh):
            out = asyncio.run(self.adapter.credits('qw_1'))
        self.assertEqual(out['credits'], 12)   # int(round(12.50)) 银行家舍入
        self.assertEqual(calls, [_PLATFORM, 'new-platform-token'])
        self.assertEqual(refreshed, [_PLATFORM])
        raw = store.read_account('qw_1')
        self.assertEqual(raw['token'], 'new-platform-token')
        self.assertEqual(raw['llmToken'], _LLM)

    def test_platform_token_missing_is_rejected_for_platform_ops(self) -> None:
        self._seed(uid='qw_1', token='')
        for coro in (self.adapter.credits('qw_1'), self.adapter.checkin('qw_1')):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(coro)
            self.assertEqual(caught.exception.code, 'no_platform_token')
            self.assertIn('平台 token', caught.exception.message)

    # ── 刷新 / 探活 ───────────────────────────────────────
    def test_refresh_account_llm_401_marks_invalid_and_raises(self) -> None:
        self._seed(uid='qw_1')

        async def fake_models(auth, **kwargs):
            raise PlatformError('模型凭据失效', status=401,
                                code='login_expired')

        async def no_self(*args, **kwargs):
            raise AssertionError('模型凭据失效后不该再查平台接口')

        with mock.patch.object(client, 'fetch_models', new=fake_models), \
                mock.patch.object(client, 'fetch_self', new=no_self):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(self.adapter.refresh_account('qw_1'))
        self.assertEqual(caught.exception.status, 401)
        raw = store.read_account('qw_1')
        self.assertEqual(raw['loginState'], '登录已失效')
        self.assertIn('模型凭据失效', raw['lastRefreshError'])
        self.assertFalse(store.is_disabled(raw))

    def test_refresh_account_updates_points_and_profile(self) -> None:
        self._seed(uid='qw_1', phone='', nickname='')

        async def fake_models(auth, **kwargs):
            return [{'id': 'deepseek-flash'}]

        async def fake_self(auth, **kwargs):
            return {
                'user': {'phone': '13900139000', 'nickname': '小Q'},
                'points_entitlement': {
                    'total_points': '1099.60',
                    'permanent_points': '1099.60',
                    'limited_points': '0.00',
                },
            }

        with mock.patch.object(client, 'fetch_models', new=fake_models), \
                mock.patch.object(client, 'fetch_self', new=fake_self):
            public = asyncio.run(self.adapter.refresh_account('qw_1'))
        raw = store.read_account('qw_1')
        self.assertEqual(raw['loginState'], '正常')
        self.assertEqual(raw['platformState'], 'ok')
        self.assertEqual(raw['phone'], '13900139000')
        self.assertEqual(raw['nickname'], '小Q')
        self.assertEqual(raw['points'], 1099.6)
        self.assertIn('refreshedAt', raw)
        self.assertEqual(public['uid'], 'qw_1')

    def test_platform_token_401_does_not_freeze_chat_account(self) -> None:
        self._seed(uid='qw_1')

        async def fake_models(auth, **kwargs):
            return [{'id': 'deepseek-flash'}]

        async def fake_self(auth, **kwargs):
            raise PlatformError('平台 token 过期', status=401,
                                code='login_expired')

        with mock.patch.object(client, 'fetch_models', new=fake_models), \
                mock.patch.object(client, 'fetch_self', new=fake_self):
            public = asyncio.run(self.adapter.refresh_account('qw_1'))
        raw = store.read_account('qw_1')
        self.assertEqual(raw['loginState'], '正常')      # 对话不受影响
        self.assertEqual(raw['platformState'], 'expired')  # 只影响积分 / 签到
        self.assertIn('平台 token 过期', raw['platformError'])
        self.assertFalse(raw.get('disabled'))
        self.assertEqual([a['uid'] for a in self.adapter._candidates()], ['qw_1'])
        self.assertEqual(public['uid'], 'qw_1')

    # ── 签到 ──────────────────────────────────────────────
    def test_checkin_already_claimed(self) -> None:
        self._seed(uid='qw_1')
        calls = {'claim': 0}

        async def fake_status(auth, **kwargs):
            return {'claimed': True, 'can_claim': False, 'points': 5,
                    'consecutive_days': 3}

        async def fake_claim(auth, **kwargs):
            calls['claim'] += 1
            raise AssertionError('已签到不该再领')

        with mock.patch.object(client, 'daily_status', new=fake_status), \
                mock.patch.object(client, 'daily_claim', new=fake_claim):
            out = asyncio.run(self.adapter.checkin('qw_1'))
        self.assertTrue(out['ok'])
        self.assertTrue(out['checked_in'])
        self.assertTrue(out['already'])
        self.assertEqual(out['earned_credit'], 0)
        self.assertEqual(out['consecutive_days'], 3)
        self.assertEqual(calls['claim'], 0)
        raw = store.read_account('qw_1')
        self.assertEqual(raw['checkin']['last_result'], 'ok')

    def test_checkin_success_requires_status_reread(self) -> None:
        """claim 只回 granted/points/consecutive_days；成功以回读 claimed 为准。"""
        self._seed(uid='qw_1')
        next_refresh = 1766102400
        statuses = [
            {'claimed': False, 'can_claim': True, 'points': 5,
             'consecutive_days': 2, 'next_refresh_at': next_refresh},
            {'claimed': True, 'can_claim': False, 'points': 5,
             'consecutive_days': 3, 'next_refresh_at': next_refresh},
        ]
        status_calls = {'n': 0}
        claim_payloads: list[dict] = []

        async def fake_status(auth, **kwargs):
            idx = min(status_calls['n'], len(statuses) - 1)
            status_calls['n'] += 1
            return dict(statuses[idx])

        async def fake_claim(auth, **kwargs):
            # 上游真实响应只有这三项，没有 next_refresh_at
            data = {'granted': 5, 'points': 5, 'consecutive_days': 3}
            claim_payloads.append(data)
            return dict(data)

        with mock.patch.object(client, 'daily_status', new=fake_status), \
                mock.patch.object(client, 'daily_claim', new=fake_claim):
            out = asyncio.run(self.adapter.checkin('qw_1'))
        self.assertEqual(status_calls['n'], 2)
        self.assertEqual(len(claim_payloads), 1)
        self.assertTrue(out['ok'])
        self.assertTrue(out['checked_in'])
        self.assertFalse(out['already'])
        self.assertEqual(out['earned_credit'], 5)
        self.assertEqual(out['reward'], 5)
        self.assertEqual(out['consecutive_days'], 3)
        self.assertEqual(out['next_refresh_at'], next_refresh)
        raw = store.read_account('qw_1')
        self.assertEqual(raw['checkin']['last_result'], 'ok')
        self.assertEqual(raw['checkin']['reward'], 5)

    def test_checkin_claim_not_confirmed_by_reread_is_failure(self) -> None:
        self._seed(uid='qw_1')

        async def fake_status(auth, **kwargs):
            return {'claimed': False, 'can_claim': True, 'points': 5,
                    'consecutive_days': 2, 'next_refresh_at': 1766102400}

        async def fake_claim(auth, **kwargs):
            return {'granted': 5, 'points': 5, 'consecutive_days': 3}

        with mock.patch.object(client, 'daily_status', new=fake_status), \
                mock.patch.object(client, 'daily_claim', new=fake_claim):
            out = asyncio.run(self.adapter.checkin('qw_1'))
        self.assertFalse(out['ok'])
        self.assertFalse(out['checked_in'])
        self.assertEqual(out['earned_credit'], 0)
        self.assertIn('回读', out['message'])
        raw = store.read_account('qw_1')
        self.assertEqual(raw['checkin']['last_result'], 'error')

    def test_checkin_claim_rejected_is_reported_not_faked(self) -> None:
        self._seed(uid='qw_1')

        async def fake_status(auth, **kwargs):
            return {'claimed': False, 'can_claim': True, 'points': 5,
                    'consecutive_days': 2, 'next_refresh_at': 1766102400}

        async def fake_claim(auth, **kwargs):
            raise PlatformError('需要绑定微信后领取', status=403,
                                code='claim_rejected')

        with mock.patch.object(client, 'daily_status', new=fake_status), \
                mock.patch.object(client, 'daily_claim', new=fake_claim):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(self.adapter.checkin('qw_1'))
        self.assertIn('绑定微信', caught.exception.message)
        raw = store.read_account('qw_1')
        self.assertEqual(raw['checkin']['last_result'], 'error')
        self.assertIn('绑定微信', raw['checkin']['message'])

    # ── 积分 / 额度 ───────────────────────────────────────
    def test_credits_reads_points_entitlement(self) -> None:
        self._seed(uid='qw_1')

        async def fake_self(auth, **kwargs):
            return {'points_entitlement': {
                'total_points': '1099.60', 'permanent_points': '1000.60',
                'limited_points': '99.00', 'active_subscription': None}}

        with mock.patch.object(client, 'fetch_self', new=fake_self):
            out = asyncio.run(self.adapter.credits('qw_1'))
        self.assertEqual(out['uid'], 'qw_1')
        self.assertEqual(out['realm'], 'cn')
        self.assertEqual(out['credits'], 1100)
        self.assertEqual(out['remain'], 1099.6)
        self.assertIsNone(out['limit'])
        self.assertIsNone(out['used'])
        self.assertEqual(out['unit'], 'credits')
        self.assertEqual(out['source'], 'quwork/points')
        self.assertEqual(out['breakdown'], {'permanent': 1000.6,
                                            'limited': 99.0})
        blob = json.dumps(out, ensure_ascii=False)
        self.assertNotIn(_LLM, blob)
        self.assertNotIn(_PLATFORM, blob)

    def test_credits_uses_cache_within_ttl(self) -> None:
        self._seed(uid='qw_1')
        calls = {'n': 0}

        async def fake_self(auth, **kwargs):
            calls['n'] += 1
            return {'points_entitlement': {'total_points': '10'}}

        with mock.patch.object(client, 'fetch_self', new=fake_self):
            first = asyncio.run(self.adapter.credits('qw_1'))
            second = asyncio.run(self.adapter.credits('qw_1'))
        self.assertEqual(calls['n'], 1)
        self.assertEqual(first, second)

    def test_credits_checked_in_from_today_checkin_state(self) -> None:
        self._seed(uid='qw_1', checkin={
            'checked_day': time.strftime('%Y-%m-%d'), 'last_result': 'ok'})

        async def fake_self(auth, **kwargs):
            return {'points_entitlement': {'total_points': '10'}}

        with mock.patch.object(client, 'fetch_self', new=fake_self):
            out = asyncio.run(self.adapter.credits('qw_1'))
        self.assertTrue(out['checked_in'])

    def test_usage_with_platform_token(self) -> None:
        self._seed(uid='qw_1')

        async def fake_self(auth, **kwargs):
            return {'points_entitlement': {'total_points': '88.5'}}

        with mock.patch.object(client, 'fetch_self', new=fake_self):
            out = asyncio.run(self.adapter.usage('qw_1'))
        self.assertEqual(out['session_usage']['available'], 88.5)
        self.assertTrue(out['entitlement']['quota_known'])
        self.assertEqual(out['entitlement']['remaining'], 88.5)
        self.assertEqual(out['errors'], [])

    def test_usage_llm_only_reports_quota_unknown_without_leaking(self) -> None:
        self._seed(uid='qw_1', token='')
        out = asyncio.run(self.adapter.usage('qw_1'))
        self.assertIsNone(out['session_usage'])
        self.assertFalse(out['entitlement']['quota_known'])
        self.assertTrue(out['notes'])
        blob = json.dumps(out, ensure_ascii=False)
        self.assertNotIn(_LLM, blob)
        self.assertNotIn(_PLATFORM, blob)

    # ── 对话（网关骨架，mock 客户端）──────────────────────
    def test_chat_nonstream_uses_llm_token(self) -> None:
        self._seed(uid='qw_1')
        seen: dict = {}

        async def fake_chat(auth, payload, **kwargs):
            seen['auth'] = auth
            seen['payload'] = payload
            return {'choices': [{'message': {'content': 'hi'}}],
                    'usage': {'total_tokens': 3}}

        with mock.patch.object(client, 'chat', new=fake_chat):
            result = asyncio.run(self.adapter.chat(
                'deepseek-flash',
                {'messages': [{'role': 'user', 'content': 'hello'}]}))
        self.assertEqual(seen['auth']['llmToken'], _LLM)
        self.assertEqual(seen['auth']['token'], _PLATFORM)
        self.assertEqual(seen['payload']['model'], 'deepseek-flash')
        self.assertEqual(result.payload['choices'][0]['message']['content'],
                         'hi')
        self.assertEqual(result.model, 'quwork/deepseek-flash')
        self.assertEqual(result.account_hint, 'qw_1')
        self.assertEqual(result.usage['total_tokens'], 3)

    def test_chat_stream_passthrough_and_usage_scan(self) -> None:
        self._seed(uid='qw_1')

        class _StreamResp:
            def __init__(self) -> None:
                self.closed = False

            async def aiter_bytes(self):
                yield b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
                yield (b'data: {"choices":[],"usage":{"total_tokens":7}}\n\n'
                       b'data: [DONE]\n\n')

            async def aclose(self) -> None:
                self.closed = True

        resp = _StreamResp()

        async def fake_open(auth, payload, **kwargs):
            return resp

        async def consume():
            result = await self.adapter.chat(
                'deepseek-flash',
                {'stream': True,
                 'messages': [{'role': 'user', 'content': 'hello'}]})
            chunks = [chunk async for chunk in result.raw_stream]
            await result.aclose()
            return result, b''.join(chunks)

        with mock.patch.object(client, 'open_chat', new=fake_open):
            result, data = asyncio.run(consume())
        self.assertEqual(result.model, 'quwork/deepseek-flash')
        self.assertEqual(result.usage['total_tokens'], 7)
        self.assertIsNotNone(result.first_token_ms)
        self.assertIn(b'"content":"hi"', data)
        self.assertTrue(resp.closed)

    def test_chat_401_marks_account_expired_and_skips(self) -> None:
        self._seed(uid='qw_1')
        self._seed(uid='qw_2', llmToken='sk-quwork-llm-good-token')

        async def fake_chat(auth, payload, **kwargs):
            if auth['llmToken'] == _LLM:
                raise PlatformError('unauthorized', status=401,
                                    code='login_expired')
            return {'choices': [{'message': {'content': 'from qw_2'}}],
                    'usage': {'total_tokens': 1}}

        with mock.patch.object(client, 'chat', new=fake_chat):
            result = asyncio.run(self.adapter.chat(
                'deepseek-flash',
                {'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(result.account_hint, 'qw_2')
        self.assertEqual(
            result.payload['choices'][0]['message']['content'], 'from qw_2')
        raw = store.read_account('qw_1')
        self.assertEqual(raw['loginState'], '登录已失效')
        self.assertFalse(store.is_disabled(raw))

    def test_chat_429_cools_down_account(self) -> None:
        self._seed(uid='qw_1')

        async def fake_chat(auth, payload, **kwargs):
            raise PlatformError('rate limited', status=429, code='rate_limited')

        with mock.patch.object(client, 'chat', new=fake_chat):
            with self.assertRaises(PlatformError):
                asyncio.run(self.adapter.chat(
                    'deepseek-flash',
                    {'messages': [{'role': 'user', 'content': 'hi'}]}))
        raw = store.read_account('qw_1')
        self.assertTrue(store.is_cooling(raw))
        self.assertEqual(self.adapter._candidates(), [])

    def test_chat_402_cools_down_with_quota_cooldown(self) -> None:
        self._seed(uid='qw_1')
        started = time.time()

        async def fake_chat(auth, payload, **kwargs):
            raise PlatformError('余额不足', status=402, code='quota_exhausted')

        with mock.patch.object(client, 'chat', new=fake_chat):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(self.adapter.chat(
                    'deepseek-flash',
                    {'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(caught.exception.status, 402)
        raw = store.read_account('qw_1')
        self.assertGreaterEqual(raw['coolingUntil'],
                                started + self.adapter.quota_cooldown - 5)

    # ── 模型目录 ──────────────────────────────────────────
    def test_list_models_live_merges_seed_specs_with_prefix(self) -> None:
        self._seed(uid='qw_1')

        async def fake_models(auth, **kwargs):
            return [{'id': 'deepseek-flash'}, {'id': 'brand-new-model'}]

        with mock.patch.object(client, 'fetch_models', new=fake_models):
            models = asyncio.run(self.adapter.list_models())
        ids = [m['id'] for m in models]
        self.assertEqual(ids, ['quwork/deepseek-flash',
                               'quwork/brand-new-model'])
        flash = models[0]
        self.assertEqual(flash['model_name'], 'deepseek-flash')
        self.assertEqual(flash['name'], 'DeepSeek-V4.1-Flash')
        self.assertEqual(flash['context_window'], 1000000)
        self.assertEqual(flash['max_tokens'], 384000)
        self.assertTrue(flash['supports_reasoning'])
        self.assertTrue(flash['attachment'])

    def test_list_models_falls_back_to_seed_when_upstream_fails(self) -> None:
        self._seed(uid='qw_1')

        async def fake_models(auth, **kwargs):
            raise PlatformError('upstream down', status=502,
                                code='upstream_error')

        with mock.patch.object(client, 'fetch_models', new=fake_models):
            models = asyncio.run(self.adapter.list_models())
        ids = [m['id'] for m in models]
        self.assertIn('quwork/deepseek-flash', ids)
        self.assertEqual(len(ids), len(C.SEED_MODELS))

    def test_list_models_without_accounts_falls_back_to_seed(self) -> None:
        models = asyncio.run(self.adapter.list_models())
        self.assertIn('quwork/deepseek-flash', [m['id'] for m in models])

    # ── 能力 / 注册 ───────────────────────────────────────
    def test_capabilities(self) -> None:
        self.assertTrue(self.adapter.supports_checkin)
        self.assertTrue(self.adapter.supports_key_import)
        self.assertTrue(self.adapter.supports_web_login)
        self.assertFalse(self.adapter.realm_aware)
        self.assertEqual(self.adapter.import_fields, ('key', 'token'))
        self.assertEqual(self.adapter.label, 'QuWork')
        self.assertEqual(self.adapter.homepage, 'https://quwork.cn')

    def test_registered_and_routable(self) -> None:
        self.assertIs(registry.get('quwork'), quwork_singleton)
        self.assertEqual(registry.route_model('quwork/deepseek-flash'),
                         ('quwork', 'deepseek-flash', None))


class QuWorkLoginTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)
        login._sessions.clear()
        self.addCleanup(login._sessions.clear)
        self._orig_device = login._device
        login._device = ''
        self.addCleanup(self._set_device, self._orig_device)

    def _set_device(self, value: str) -> None:
        login._device = value

    @staticmethod
    def _fake_send(seen: list[str]):
        async def send(phone: str, **kwargs):
            seen.append(phone)
        return send

    @staticmethod
    def _fake_login(info: dict, seen: list[tuple]):
        async def login_with_code(phone, code, device='', **kwargs):
            seen.append((phone, code, device))
            return dict(info)
        return login_with_code

    def test_normalize_phone(self) -> None:
        self.assertEqual(login.normalize_phone('13800138000'), '13800138000')
        self.assertEqual(login.normalize_phone('+86 138-0013-8000'),
                         '13800138000')
        self.assertEqual(login.normalize_phone('008613800138000'),
                         '13800138000')
        with self.assertRaises(PlatformError) as caught:
            login.normalize_phone('12345')
        self.assertEqual(caught.exception.code, 'invalid_phone')
        with self.assertRaises(PlatformError) as caught:
            login.normalize_phone('')
        self.assertEqual(caught.exception.code, 'missing_phone')

    def test_start_returns_sms_session_without_qr(self) -> None:
        view = login.start()
        self.assertEqual(view['mode'], 'sms')
        self.assertEqual(view['status'], 'pending')
        self.assertFalse(view['code_sent'])
        self.assertEqual(view['qr'], '')
        self.assertEqual(view['url'], '')
        self.assertEqual(view['realm'], 'cn')
        self.assertEqual(view['expires_in'], login.CODE_TTL)
        self.assertTrue(view['login_id'])

    def test_send_code_and_cooldown(self) -> None:
        seen: list[str] = []
        view = login.start()
        with mock.patch.object(client, 'send_verify_code',
                               new=self._fake_send(seen)):
            sent = login.send_code(view['login_id'], '+86 13800138000')
        self.assertEqual(seen, ['13800138000'])
        self.assertTrue(sent['code_sent'])
        self.assertEqual(sent['phone'], '138****8000')
        self.assertGreater(sent['retry_after'], 0)
        self.assertLessEqual(sent['retry_after'], 60)
        with self.assertRaises(PlatformError) as caught:
            login.send_code(view['login_id'], '13800138000')
        self.assertEqual(caught.exception.status, 429)
        self.assertEqual(caught.exception.code, 'sms_cooldown')
        self.assertGreater(caught.exception.retry_after, 0)

    def test_send_code_invalid_phone(self) -> None:
        view = login.start()
        with mock.patch.object(client, 'send_verify_code',
                               new=self._fake_send([])):
            with self.assertRaises(PlatformError) as caught:
                login.send_code(view['login_id'], '123')
        self.assertEqual(caught.exception.code, 'invalid_phone')

    def test_send_code_upstream_failure_keeps_session_retryable(self) -> None:
        view = login.start()

        async def failing_send(phone, **kwargs):
            raise PlatformError('验证码发送过于频繁', status=429,
                                code='rate_limited')

        with mock.patch.object(client, 'send_verify_code', new=failing_send):
            with self.assertRaises(PlatformError) as caught:
                login.send_code(view['login_id'], '13800138000')
        self.assertIn('过于频繁', caught.exception.message)
        polled = login.poll(view['login_id'])
        self.assertFalse(polled['code_sent'])
        self.assertEqual(polled['status'], 'pending')
        # 失败没有占用冷却：可以立刻重试
        seen: list[str] = []
        with mock.patch.object(client, 'send_verify_code',
                               new=self._fake_send(seen)):
            sent = login.send_code(view['login_id'], '13800138000')
        self.assertTrue(sent['code_sent'])
        self.assertEqual(seen, ['13800138000'])

    def test_submit_code_before_send_is_rejected(self) -> None:
        view = login.start()
        with self.assertRaises(PlatformError) as caught:
            login.submit_code(view['login_id'], '123456')
        self.assertEqual(caught.exception.code, 'code_not_sent')

    def test_submit_code_success_saves_account(self) -> None:
        view = login.start()
        login_id = view['login_id']
        with mock.patch.object(client, 'send_verify_code',
                               new=self._fake_send([])):
            login.send_code(login_id, '13800138000')
        info = {
            'token': _PLATFORM,
            'llmToken': _LLM,
            'expire': int(time.time()) + C.TOKEN_TTL,
            'user': {'phone': '13800138000', 'nickname': 'tester'},
        }
        seen: list[tuple] = []
        with mock.patch.object(client, 'login_with_code',
                               new=self._fake_login(info, seen)):
            done = login.submit_code(login_id, '123456')
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][0], '13800138000')
        self.assertEqual(seen[0][1], '123456')
        self.assertEqual(len(seen[0][2]), 64)     # device_identifier sha256
        self.assertEqual(done['status'], 'success')
        account = done['account']
        self.assertTrue(account['has_token'])
        self.assertTrue(account['has_llm_token'])
        self.assertTrue(account['has_platform_token'])
        self.assertEqual(account['phone'], '13800138000')
        self.assertEqual(account['source'], 'web')
        raw = store.read_account(account['uid'])
        self.assertEqual(raw['llmToken'], _LLM)
        self.assertEqual(raw['token'], _PLATFORM)
        blob = json.dumps(account, ensure_ascii=False)
        self.assertNotIn(_LLM, blob)
        self.assertNotIn(_PLATFORM, blob)
        self.assertEqual(login.poll(login_id)['status'], 'success')

    def test_submit_wrong_code_counts_failures_and_invalidates(self) -> None:
        view = login.start()
        login_id = view['login_id']
        with mock.patch.object(client, 'send_verify_code',
                               new=self._fake_send([])):
            login.send_code(login_id, '13800138000')

        async def wrong_code(phone, code, device='', **kwargs):
            raise PlatformError('验证码不正确', status=400, code='bad_code')

        with mock.patch.object(client, 'login_with_code', new=wrong_code):
            for _ in range(5):
                with self.assertRaises(PlatformError):
                    login.submit_code(login_id, '000000')
            polled = login.poll(login_id)
            self.assertEqual(polled['status'], 'error')
            self.assertIn('错误次数过多', polled['message'])
            with self.assertRaises(PlatformError) as caught:
                login.submit_code(login_id, '000000')
        self.assertEqual(caught.exception.code, 'code_failures')

    def test_cancel_removes_session(self) -> None:
        view = login.start()
        self.assertTrue(login.cancel(view['login_id']))
        self.assertFalse(login.cancel(view['login_id']))
        with self.assertRaises(PlatformError) as caught:
            login.poll(view['login_id'])
        self.assertEqual(caught.exception.code, 'login_not_found')

    def test_device_identifier_is_stable_sha256(self) -> None:
        first = login.device_identifier()
        second = login.device_identifier()
        self.assertEqual(first, second)
        self.assertEqual(len(first), 64)
        int(first, 16)   # 合法十六进制


class QuWorkDesktopTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.user_data = self.root / 'userdata'
        self.dsh = self.root / 'dsh'
        self.user_data.mkdir()
        self.dsh.mkdir()
        env = mock.patch.dict(os.environ, {
            'QUWORK_USER_DATA_DIR': str(self.user_data),
            'QUWORK_DSH_HOME': str(self.dsh),
        })
        env.start()
        self.addCleanup(env.stop)

    def _write_db(self, session: dict) -> None:
        path = self.user_data / desktop.DB_NAME
        con = sqlite3.connect(str(path))
        try:
            con.execute('CREATE TABLE IF NOT EXISTS auth_session '
                        '(id INTEGER PRIMARY KEY, session_json TEXT)')
            con.execute('DELETE FROM auth_session')
            con.execute('INSERT INTO auth_session (id, session_json) '
                        'VALUES (1, ?)',
                        (json.dumps(session, ensure_ascii=False),))
            con.commit()
        finally:
            con.close()

    def _write_yaml(self, key: str) -> None:
        path = self.dsh / desktop.CREDENTIALS_REL
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'{desktop.LLM_KEY_NAME}: "{key}"\n',
                        encoding='utf-8')

    def test_missing_sources_yield_nothing(self) -> None:
        self.assertEqual(desktop.read_accounts(), [])
        self.assertEqual(desktop.storage_paths(), [])

    def test_reads_sqlite_session_and_dsh_key_as_two_accounts(self) -> None:
        expire_ms = 1766102400000
        self._write_db({
            'llmToken': _LLM,
            'accessToken': _PLATFORM,
            'expiresAt': expire_ms,
            'user': {'phone': '13800138000'},
        })
        self._write_yaml('sk-yaml-only-key')
        accounts = desktop.read_accounts()
        self.assertEqual(len(accounts), 2)
        primary = accounts[0]
        self.assertEqual(primary['llmToken'], _LLM)
        self.assertEqual(primary['token'], _PLATFORM)
        self.assertEqual(int(primary['expireAt']), 1766102400)
        self.assertEqual(primary['phone'], '13800138000')
        self.assertEqual(primary['source'], 'desktop')
        self.assertIn('8000', primary['name'])
        dsh = accounts[1]
        self.assertEqual(dsh['llmToken'], 'sk-yaml-only-key')
        self.assertEqual(dsh['token'], '')
        self.assertEqual(len(desktop.storage_paths()), 2)

    def test_same_key_in_db_and_yaml_merges_into_one(self) -> None:
        self._write_db({
            'llmToken': _LLM,
            'accessToken': _PLATFORM,
            'user': {'phone': '13800138000'},
        })
        self._write_yaml(_LLM)
        accounts = desktop.read_accounts()
        self.assertEqual(len(accounts), 1)
        self.assertEqual(accounts[0]['llmToken'], _LLM)
        self.assertEqual(accounts[0]['token'], _PLATFORM)

    def test_import_from_desktop_saves_both_accounts(self) -> None:
        self._write_db({
            'llmToken': _LLM,
            'accessToken': _PLATFORM,
            'user': {'phone': '13800138000'},
        })
        self._write_yaml('sk-yaml-only-key')
        patch = mock.patch.object(config, 'DATA_DIR', self.root / 'data')
        patch.start()
        self.addCleanup(patch.stop)
        adapter = QuWorkAdapter()
        result = adapter.import_from_desktop()
        self.assertEqual(result['platform'], 'quwork')
        self.assertEqual(result['failed'], [])
        self.assertEqual(len(result['imported']), 2)
        self.assertEqual(len(result['sources']), 2)
        saved = store.list_accounts()
        self.assertEqual(len(saved), 2)
        by_llm = {a['llmToken']: a for a in saved}
        self.assertEqual(by_llm[_LLM]['token'], _PLATFORM)
        self.assertEqual(by_llm[_LLM]['phone'], '13800138000')
        self.assertEqual(by_llm['sk-yaml-only-key']['token'], '')
        for item in result['imported']:
            blob = json.dumps(item, ensure_ascii=False)
            self.assertNotIn(_LLM, blob)
            self.assertNotIn(_PLATFORM, blob)
            self.assertNotIn('sk-yaml-only-key', blob)


if __name__ == '__main__':
    unittest.main()
