"""LobsterAI（网易有道龙虾）：存储、目录、请求体、流、签到、积分与登录。

全部离线：上游 HTTP 一律用 `httpx.MockTransport` 或函数打桩，**不发出任何真实
网络请求**。这里钉住几件容易回归、且一旦错了会静默出错的事：

  · accessToken 是 JWT（`exp` 秒），对外只回尾部；`refreshToken` 续期会轮换；
  · 目录里 `yd-fast` / `yd-ultra` 与 `accessible === false` 必须过滤——虚拟模型
    的 id 归一后是 `ydfast`，拿原字符串比较会永远不相等（静默漏进目录）；
  · 请求体强制 `stream:true`，顶层 `thinking` / `reasoning_effort` 必须剥掉并
    包进 `lobsterai_options`；Kimi K3 走固定契约；
  · 思考档位阶梯 default → high → none，成功形态按模型记忆；
  · 流首（HTTP 200）与流中的错误都要判出来；额度文案整行替换 + 硬冷却 12 小时；
  · 签到是 slot → context → check_in 三步，51104 = 已领、51106 = 版本过期重读；
  · 积分以 `profile-summary.totalCreditsRemaining` 为权威，`quota` 只补套餐字段；
  · 登录是 OAuth 授权码 + 本机回环 `/auth/callback`（只认 GET），state 常量时间
    比较，粘贴兜底走同一套解析与单飞兑换。
"""
from __future__ import annotations

import asyncio
import base64
import http.client
import json
import tempfile
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

import httpx

from server import config, db
from server.platforms import registry
from server.platforms.base import PlatformError
from server.platforms.lobsterai import (catalog, client, constants as C, login,
                                        store)
from server.platforms.lobsterai.adapter import LobsteraiAdapter

_ACCESS = 'eyJhbGciOiJIUzI1NiJ9.access.sig'


def _b64(value: dict) -> str:
    raw = json.dumps(value, separators=(',', ':')).encode('utf-8')
    return base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')


def _jwt(*, days: int = 10, **claims) -> str:
    payload = {'exp': int(time.time()) + days * 86400, **claims}
    return f'{_b64({"alg": "HS256", "typ": "JWT"})}.{_b64(payload)}.sig'


def _sse(*frames: dict, done: bool = True) -> bytes:
    body = ''.join(f'data: {json.dumps(frame, ensure_ascii=False)}\n\n'
                   for frame in frames)
    if done:
        body += 'data: [DONE]\n\n'
    return body.encode('utf-8')


def _mock_http(handler):
    """把 `config.http_client` 换成 MockTransport 客户端（借用语义照旧）。"""
    def factory(*_args, **_kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return mock.patch.object(config, 'http_client', factory)


class _FakeUpstream:
    """最小上游响应：`_LobsterStream` 只需要 `aiter_lines` / `aclose`。"""

    def __init__(self, text: str, *, status: int = 200,
                 headers: dict | None = None) -> None:
        self.text = text
        self.status_code = status
        self.headers = headers or {}
        self.closed = False

    def aiter_lines(self):
        async def gen():
            for line in self.text.split('\n'):
                yield line.rstrip('\r')
        return gen()

    async def aread(self) -> bytes:
        return self.text.encode('utf-8')

    async def aclose(self) -> None:
        self.closed = True


class _FakeStream:
    """适配器层用的假流：只提供 `aiter_bytes` / `aclose`。"""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.closed = False

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


# ── 账号存储 ────────────────────────────────────────────────
class LobsteraiStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)

    def test_normalize_key_strips_prefixes_and_quotes(self) -> None:
        for raw in (_ACCESS, f'  {_ACCESS} ', f'Bearer {_ACCESS}',
                    f'authorization: Bearer {_ACCESS}', f'"{_ACCESS}"'):
            with self.subTest(raw=raw):
                self.assertEqual(store.normalize_key(raw), _ACCESS)

    def test_jwt_exp_and_days_left(self) -> None:
        jwt = _jwt(days=10)
        self.assertGreater(store.jwt_exp(jwt), time.time() + 9 * 86400)
        self.assertGreaterEqual(store.access_days_left({'accessToken': jwt}), 9)
        self.assertEqual(store.jwt_exp('not-a-jwt'), 0.0)
        self.assertEqual(store.jwt_exp(''), 0.0)
        self.assertIsNone(store.access_days_left({'accessToken': 'not-a-jwt'}))

    def test_today_is_beijing_calendar_day(self) -> None:
        # 北京 = UTC+8，固定无夏令时：UTC 16:30 已经是次日。
        day = store.today()
        expected = time.strftime('%Y-%m-%d',
                                 time.gmtime(time.time() + 8 * 3600))
        self.assertEqual(day, expected)

    def test_public_account_hides_tokens(self) -> None:
        jwt = _jwt(user_id='u-1')
        saved = store.save_account({
            'uid': 'lb_1', 'accessToken': jwt, 'refreshToken': 'refresh-xyz',
            'userId': 'u-1', 'email': 'a@b.c', 'nickname': '龙虾用户',
        })
        public = store.public_account(saved)
        dumped = json.dumps(public, ensure_ascii=False)
        self.assertTrue(public['has_token'])
        self.assertTrue(public['has_refresh_token'])
        self.assertTrue(public['has_refresh'])
        self.assertEqual(public['user_id'], 'u-1')
        self.assertEqual(public['email'], 'a@b.c')
        self.assertGreaterEqual(public['access_days_left'], 9)
        self.assertTrue(public['access_expires_at'].endswith('Z'))
        self.assertTrue(public['token_preview'].startswith('…'))
        self.assertNotIn(jwt, dumped)
        self.assertNotIn('refresh-xyz', dumped)

    def test_derive_uid_is_stable_and_prefixed(self) -> None:
        first = store.derive_uid(_ACCESS)
        self.assertEqual(first, store.derive_uid(f'Bearer {_ACCESS}'))
        self.assertTrue(first.startswith('lb_'))
        with self.assertRaises(ValueError):
            store.derive_uid('')


# ── 模型目录 ────────────────────────────────────────────────
class LobsteraiCatalogTest(unittest.TestCase):
    def test_from_catalog_filters_virtual_and_inaccessible(self) -> None:
        payload = {'code': 0, 'data': [
            {'modelId': 'yd-fast', 'modelName': 'YD Fast'},
            {'modelId': 'yd-ultra', 'modelName': 'YD Ultra'},
            {'modelId': 'hidden', 'accessible': False},
            {'modelId': 'deepseek-flash', 'modelName': 'DeepSeek',
             'contextWindow': 400000,
             'contextWindowOptions': [131072, 400000],
             'maxTokens': 32768, 'costMultiplier': 0.05,
             'supportsImage': True, 'supportsThinking': True,
             'supportsToolCalling': True,
             'requestCapabilities': ['thinking-level-control-v1'],
             'thinkingConfig': {
                 'options': [{'level': 'off', 'openclawLevel': 'off'},
                             {'level': 'high', 'openclawLevel': 'high'}],
                 'defaultLevel': 'high'}},
            {'modelId': 'free-one', 'modelName': 'Free',
             'contextWindow': 100000, 'maxTokens': 8192,
             'costMultiplier': 3.5, 'limitedFreeActive': True},
        ]}
        rows = catalog.from_catalog(payload)
        ids = [row['id'] for row in rows]
        self.assertEqual(ids, ['deepseek-flash', 'free-one'])
        flash = rows[0]
        self.assertEqual(flash['context_length'], 400000)
        self.assertEqual(flash['max_tokens'], 32768)
        self.assertEqual(flash['rate'], 0.05)
        self.assertEqual(flash['thinking']['defaultLevel'], 'high')
        self.assertTrue(flash['supports_image'])
        self.assertIn('image', flash['modalities'])
        free = rows[1]
        self.assertIsNone(free['rate'], '免费模型不显示倍率')
        self.assertTrue(free['free'])

    def test_from_catalog_rejects_business_error(self) -> None:
        self.assertEqual(catalog.from_catalog({'code': 500, 'data': []}), [])
        self.assertEqual(catalog.from_catalog(None), [])

    def test_kimi_k3_has_fixed_context_and_output(self) -> None:
        rows = catalog.normalize([
            {'modelId': 'kimi-k3', 'modelName': 'Kimi-K3',
             'contextWindow': 128000, 'maxTokens': 4096},
            {'modelId': 'KimiK3YoudaoInner', 'modelName': 'K3 Inner'},
        ])
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(row['context_length'], C.KIMI_K3_CONTEXT)
            self.assertEqual(row['max_tokens'], C.KIMI_K3_OUTPUT)
            self.assertTrue(row['reasoning'])

    def test_kimi_k3_detection_is_normalized(self) -> None:
        for name in ('kimi-k3', 'KimiK3', 'kimik3', 'Kimi-K3-Youdao-Inner'):
            with self.subTest(name=name):
                self.assertTrue(catalog.is_kimi_k3(name))
        for name in ('kimi-k3.1-pro', 'kimi-k2.8-preview', 'deepseek-flash'):
            with self.subTest(name=name):
                self.assertFalse(catalog.is_kimi_k3(name))

    def test_resolve_thinking_level(self) -> None:
        thinking = {'options': [{'level': 'off', 'openclawLevel': 'off'},
                                {'level': 'high', 'openclawLevel': 'high'},
                                {'level': 'max', 'openclawLevel': 'xhigh'}],
                    'defaultLevel': 'high'}
        self.assertEqual(catalog.resolve_thinking_level(thinking, 'none'), 'off')
        self.assertEqual(catalog.resolve_thinking_level(thinking, 'off'), 'off')
        self.assertEqual(catalog.resolve_thinking_level(thinking, 'high'), 'high')
        self.assertEqual(catalog.resolve_thinking_level(thinking, 'xhigh'), 'max')
        self.assertEqual(catalog.resolve_thinking_level(thinking, ''), 'high')
        self.assertEqual(catalog.resolve_thinking_level(thinking, 'unknown'),
                         'high')
        self.assertIsNone(catalog.resolve_thinking_level(None, 'high'))

    def test_default_models_covers_seed_snapshot(self) -> None:
        rows = catalog.default_models()
        ids = {row['id'] for row in rows}
        self.assertEqual(len(ids), len(C.SEED_MODELS))
        self.assertIn('deepseek-flash', ids)
        self.assertIn('kimi-k3', ids)
        self.assertNotIn('yd-fast', ids)


# ── 请求体 ──────────────────────────────────────────────────
class LobsteraiBodyTest(unittest.TestCase):
    def setUp(self) -> None:
        catalog._known.update({row['id']: dict(row) for row in C.SEED_MODELS})

    def test_stream_is_forced_and_thinking_is_wrapped(self) -> None:
        info = catalog.model_info('glm-5.3')
        body = client.build_body({
            'model': 'glm-5.3', 'stream': False,
            'reasoning_effort': 'xhigh',
            'messages': [{'role': 'user', 'content': 'hi'}],
        }, info)
        self.assertTrue(body['stream'])
        self.assertNotIn('reasoning_effort', body)
        self.assertNotIn('reasoningEffort', body)
        self.assertEqual(body['lobsterai_options'],
                         {'version': 1, 'thinking': {'level': 'max'}})

    def test_top_level_thinking_object_and_string(self) -> None:
        info = catalog.model_info('deepseek-flash')
        body = client.build_body({
            'model': 'deepseek-flash',
            'thinking': {'type': 'enabled', 'level': 'high'},
            'messages': [{'role': 'user', 'content': 'hi'}],
        }, info)
        self.assertNotIn('thinking', body)
        self.assertEqual(body['lobsterai_options']['thinking']['level'], 'high')

        body = client.build_body({
            'model': 'deepseek-flash', 'thinking': 'off',
            'messages': [{'role': 'user', 'content': 'hi'}],
        }, info)
        self.assertEqual(body['lobsterai_options']['thinking']['level'], 'off')

    def test_no_options_without_thinking_info_or_on_none_step(self) -> None:
        payload = {'model': 'unknown-model',
                   'messages': [{'role': 'user', 'content': 'hi'}]}
        # 目录里没有这个模型的 thinking 信息：任何档位都不写 lobsterai_options。
        for step in C.THINK_STEPS:
            with self.subTest(step=step):
                body = client.build_body(payload, None, step=step)
                self.assertNotIn('lobsterai_options', body)
        info = catalog.model_info('deepseek-flash')
        # 有 thinking 信息时：high 强制 high，none 完全不写。
        body = client.build_body(payload, info, step='high')
        self.assertEqual(body['lobsterai_options']['thinking']['level'], 'high')
        self.assertNotIn('lobsterai_options',
                         client.build_body(payload, info, step='none'))

    def test_tool_choice_is_normalized(self) -> None:
        payload = {'model': 'deepseek-flash', 'tool_choice': 'none',
                   'messages': [{'role': 'user', 'content': 'hi'}]}
        self.assertNotIn('tool_choice', client.build_body(payload, None))
        payload['tool_choice'] = 'auto'
        self.assertEqual(client.build_body(payload, None)['tool_choice'], 'auto')

    def test_non_vision_flattens_multimodal_content(self) -> None:
        body = client.build_body({
            'model': 'deepseek-v4-flash',
            'messages': [{'role': 'user', 'content': [
                {'type': 'text', 'text': '看图'},
                {'type': 'image_url', 'image_url': {'url': 'http://x/y.png'}},
            ]}],
        }, catalog.model_info('deepseek-v4-flash'))
        self.assertEqual(body['messages'][0]['content'],
                         '看图\n[image: http://x/y.png]')

    def test_kimi_k3_contract(self) -> None:
        body = client.build_body({
            'model': 'kimi-k3', 'stream': False,
            'temperature': 0.7, 'top_p': 0.9, 'n': 2,
            'presence_penalty': 0.1, 'frequency_penalty': 0.2,
            'stream_options': {'include_usage': True},
            'thinking': {'level': 'high'},
            'lobsterai_options': {'version': 1, 'thinking': {'level': 'high'}},
            'max_completion_tokens': 4096,
            'messages': [
                {'role': 'user', 'content': 'hi'},
                {'role': 'assistant', 'content': '',
                 'tool_calls': [{'id': 'c1', 'type': 'function',
                                 'function': {'name': 'f', 'arguments': '{}'}}]},
            ],
        }, catalog.model_info('kimi-k3'))
        for key in ('temperature', 'top_p', 'n', 'presence_penalty',
                    'frequency_penalty', 'stream_options', 'thinking',
                    'lobsterai_options', 'max_completion_tokens'):
            self.assertNotIn(key, body)
        self.assertEqual(body['max_tokens'], 4096)
        self.assertEqual(body['reasoning_effort'], 'max')
        self.assertTrue(body['stream'])
        self.assertEqual(body['messages'][1]['reasoning_content'], '')

    def test_build_body_does_not_mutate_caller_payload(self) -> None:
        payload = {'model': 'deepseek-flash', 'stream': False,
                   'messages': [{'role': 'user', 'content': 'hi'}]}
        client.build_body(payload, catalog.model_info('deepseek-flash'))
        self.assertFalse(payload['stream'])
        self.assertEqual(payload['messages'], [{'role': 'user', 'content': 'hi'}])


# ── 错误分类 ────────────────────────────────────────────────
class LobsteraiClassifyTest(unittest.TestCase):
    def test_status_and_markers(self) -> None:
        self.assertEqual(client.classify(402, ''), (402, 'credits_exhausted'))
        self.assertEqual(client.classify(400, '额度不足，请充值'),
                         (402, 'credits_exhausted'))
        self.assertEqual(client.classify(400, 'quota exceeded'),
                         (402, 'credits_exhausted'))
        self.assertEqual(client.classify(400, 'error code 40100'),
                         (401, 'login_expired'))
        self.assertEqual(client.classify(403, 'token rejected'),
                         (401, 'login_expired'))
        self.assertEqual(client.classify(403, '40302 账号已被禁用'),
                         (403, 'account_banned'))
        self.assertEqual(client.classify(403, '40301 模型不可见或无访问权限'),
                         (403, 'no_permission'))
        self.assertEqual(client.classify(429, ''), (429, 'rate_limited'))
        self.assertEqual(client.classify(404, ''), (404, 'model_not_found'))
        self.assertEqual(client.classify(500, ''), (502, 'upstream_error'))
        self.assertEqual(client.classify(400, 'bad shape'),
                         (400, 'bad_request'))

    def test_error_message_of_reads_nested_error(self) -> None:
        self.assertEqual(
            client.error_message_of('{"error":{"message":"没权限"}}', 'x'),
            '没权限')
        self.assertEqual(client.error_message_of('{"msg":"额度不足"}', 'x'),
                         '额度不足')
        self.assertEqual(client.error_message_of('plain text', 'fallback'),
                         'plain text')
        self.assertEqual(client.error_message_of('', 'fallback'), 'fallback')

    def test_error_status_prefers_http_like_codes(self) -> None:
        self.assertEqual(client.error_status({'code': 429}), 429)
        self.assertEqual(client.error_status({'code': 40301}), 502)
        self.assertEqual(client.error_status('boom'), 502)


# ── SSE 流 ──────────────────────────────────────────────────
class LobsteraiStreamTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)
        self.uid = 'lb_stream'
        store.save_account({'uid': self.uid, 'accessToken': _ACCESS,
                            'refreshToken': 'r-1'})

    def test_prime_reads_head_and_detects_error(self) -> None:
        response = _FakeUpstream(
            'event:error\n'
            'data: {"error":{"code":40301,"message":"模型不可见或无访问权限"}}\n\n'
            'data: [DONE]\n\n')
        stream = client._LobsterStream(response, 'm', uid=self.uid)

        async def run():
            await stream.prime()
            return stream.head_error()

        error = asyncio.run(run())
        self.assertIsInstance(error, dict)
        self.assertEqual(error['code'], 40301)
        self.assertIn('无访问权限', stream.head())
        asyncio.run(stream.aclose())
        self.assertTrue(response.closed)

    def test_prime_returns_none_for_normal_frames(self) -> None:
        response = _FakeUpstream(
            'data: {"id":"c1","choices":[{"delta":{"content":"你"}}]}\n\n'
            'data: [DONE]\n\n')
        stream = client._LobsterStream(response, 'm')
        asyncio.run(stream.prime())
        self.assertIsNone(stream.head_error())

    def test_quota_line_is_replaced_and_hard_cools_account(self) -> None:
        response = _FakeUpstream(
            'data: {"id":"c1","choices":[{"delta":{"content":"免费额度已用完，'
            '请升级套餐"}}]}\n\n'
            'data: [DONE]\n\n')
        stream = client._LobsterStream(response, 'm', uid=self.uid)

        async def run():
            chunks = []
            async for chunk in stream.aiter_bytes():
                chunks.append(chunk)
            await stream.aclose()
            return b''.join(chunks)

        body = asyncio.run(run())
        text = body.decode('utf-8')
        self.assertTrue(stream.quota_hit)
        self.assertNotIn('免费额度', text)
        self.assertIn('upstream_quota', text)
        self.assertIn('data: [DONE]', text)
        raw = store.read_account(self.uid) or {}
        self.assertGreater(float(raw.get('coolingUntil') or 0),
                           time.time() + C.QUOTA_COOLDOWN_SECONDS - 60)
        self.assertIn('额度', str(raw.get('coolingReason') or ''))

    def test_done_is_appended_when_upstream_omits_it(self) -> None:
        response = _FakeUpstream(
            'data: {"id":"c1","choices":[{"delta":{"content":"hi"}}]}\n\n')
        stream = client._LobsterStream(response, 'm')

        async def run():
            chunks = []
            async for chunk in stream.aiter_bytes():
                chunks.append(chunk)
            return b''.join(chunks)

        text = asyncio.run(run()).decode('utf-8')
        self.assertIn('data: [DONE]', text)

    def test_aggregate_builds_single_completion(self) -> None:
        response = _FakeUpstream(
            'data: {"id":"c1","model":"deepseek-flash","created":1700000000,'
            '"choices":[{"delta":{"role":"assistant"}}]}\n\n'
            'data: {"id":"c1","choices":[{"delta":{"reasoning_content":"想"}}]}\n\n'
            'data: {"id":"c1","choices":[{"delta":{"content":"你"}}]}\n\n'
            'data: {"id":"c1","choices":[{"delta":{"content":"好"}}]}\n\n'
            'data: {"id":"c1","choices":[{"delta":{"tool_calls":[{"index":0,'
            '"id":"t1","type":"function","function":{"name":"f",'
            '"arguments":"{\\"a\\":"}}]}}]}\n\n'
            'data: {"id":"c1","choices":[{"delta":{"tool_calls":[{"index":0,'
            '"function":{"arguments":"1}"}}]}}]}\n\n'
            'data: {"id":"c1","choices":[{"delta":{},"finish_reason":"tool_calls"}],'
            '"usage":{"prompt_tokens":3,"completion_tokens":2}}\n\n'
            'data: [DONE]\n\n')
        stream = client._LobsterStream(response, 'deepseek-flash')

        async def run():
            payload = await stream.aggregate()
            await stream.aclose()
            return payload

        payload = asyncio.run(run())
        self.assertEqual(payload['object'], 'chat.completion')
        self.assertEqual(payload['model'], 'deepseek-flash')
        message = payload['choices'][0]['message']
        self.assertEqual(message['content'], '你好')
        self.assertEqual(message['reasoning_content'], '想')
        self.assertEqual(message['tool_calls'][0]['function']['arguments'],
                         '{"a":1}')
        self.assertEqual(payload['choices'][0]['finish_reason'], 'tool_calls')
        self.assertEqual(payload['usage']['completion_tokens'], 2)

    def test_aggregate_raises_on_quota_frame(self) -> None:
        response = _FakeUpstream(
            'data: {"choices":[{"delta":{"content":"额度不足"}}]}\n\n'
            'data: [DONE]\n\n')
        stream = client._LobsterStream(response, 'm', uid=self.uid)

        async def run():
            try:
                await stream.aggregate()
            finally:
                await stream.aclose()

        with self.assertRaises(PlatformError) as caught:
            asyncio.run(run())
        self.assertEqual(caught.exception.status, 402)

    def test_aggregate_raises_on_empty_stream(self) -> None:
        stream = client._LobsterStream(_FakeUpstream(''), 'm')
        with self.assertRaises(PlatformError) as caught:
            asyncio.run(stream.aggregate())
        self.assertEqual(caught.exception.code, 'bad_upstream')


# ── 对话请求（HTTP 打桩）──────────────────────────────────
class LobsteraiChatTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)
        client._shape_cache.clear()
        self.addCleanup(client._shape_cache.clear)
        catalog._known.update({row['id']: dict(row) for row in C.SEED_MODELS})
        self.auth = {'key': _ACCESS, 'uid': 'lb_chat'}

    def test_open_chat_returns_stream_on_success(self) -> None:
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen['url'] = str(request.url)
            seen['headers'] = dict(request.headers)
            seen['body'] = json.loads(request.content)
            return httpx.Response(200, content=_sse(
                {'choices': [{'delta': {'content': 'hi'}}]}))

        with _mock_http(handler):
            stream = asyncio.run(client.open_chat(
                self.auth, {'model': 'deepseek-flash',
                            'messages': [{'role': 'user', 'content': '你好'}]}))
            asyncio.run(stream.aclose())
        self.assertEqual(seen['url'], C.SERVER_BASE + C.CHAT_PATH)
        self.assertEqual(seen['headers']['x-lobsterai-client-version'],
                         C.CLIENT_VERSION)
        self.assertEqual(seen['headers']['authorization'], f'Bearer {_ACCESS}')
        self.assertEqual(seen['headers']['accept-language'], 'zh-CN')
        self.assertTrue(seen['headers']['traceparent'].startswith('00-'))
        self.assertEqual(seen['body']['stream'], True)
        # 默认档：deepseek-flash 的 defaultLevel 是 high。
        self.assertEqual(seen['body']['lobsterai_options']['thinking']['level'],
                         'high')

    def test_enterprise_headers(self) -> None:
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen['headers'] = dict(request.headers)
            return httpx.Response(200, content=_sse(
                {'choices': [{'delta': {'content': 'hi'}}]}))

        auth = {**self.auth, 'enterprise_id': 'ent-1',
                'account_mode': 'enterprise'}
        with _mock_http(handler):
            stream = asyncio.run(client.open_chat(
                auth, {'model': 'deepseek-flash',
                       'messages': [{'role': 'user', 'content': 'hi'}]}))
            asyncio.run(stream.aclose())
        self.assertEqual(seen['headers']['x-lobsterai-account-mode'],
                         'enterprise')
        self.assertEqual(seen['headers']['x-lobsterai-enterprise-id'], 'ent-1')

    def test_http_402_is_quota_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(402, json={'error': {'message': '没有积分'}})

        with _mock_http(handler), self.assertRaises(PlatformError) as caught:
            asyncio.run(client.open_chat(
                self.auth, {'model': 'deepseek-flash',
                            'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(caught.exception.status, 402)
        self.assertEqual(caught.exception.code, 'credits_exhausted')

    def test_thinking_ladder_climbs_to_high_and_remembers_shape(self) -> None:
        calls: list[dict] = []
        state = {'reject': True}

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            calls.append(body)
            if state['reject']:
                state['reject'] = False
                return httpx.Response(400, json={'error': {
                    'message': '该模型始终思考，不支持关闭思考'}})
            return httpx.Response(200, content=_sse(
                {'choices': [{'delta': {'content': 'ok'}}]}))

        with _mock_http(handler):
            stream = asyncio.run(client.open_chat(
                self.auth, {'model': 'deepseek-flash',
                            'messages': [{'role': 'user', 'content': 'hi'}]}))
            asyncio.run(stream.aclose())
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]['lobsterai_options']['thinking']['level'],
                         'high')
        self.assertEqual(calls[1]['lobsterai_options']['thinking']['level'],
                         'high')
        self.assertEqual(client._shape_of('deepseek-flash'), 'high')

        # 形态记住了：下一次直接从 high 开始，只发一次。
        calls.clear()
        with _mock_http(handler):
            stream = asyncio.run(client.open_chat(
                self.auth, {'model': 'deepseek-flash',
                            'messages': [{'role': 'user', 'content': 'hi'}]}))
            asyncio.run(stream.aclose())
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['lobsterai_options']['thinking']['level'],
                         'high')

    def test_ladder_exhausts_and_40301_becomes_permission_error(self) -> None:
        calls: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(json.loads(request.content))
            return httpx.Response(200, content=(
                'event:error\n'
                'data: {"error":{"code":40301,'
                '"message":"模型不可见或无访问权限"}}\n\n'))

        with _mock_http(handler), self.assertRaises(PlatformError) as caught:
            asyncio.run(client.open_chat(
                self.auth, {'model': 'glm-5.3',
                            'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(caught.exception.status, 403)
        self.assertEqual(caught.exception.code, 'no_permission')
        self.assertEqual(len(calls), len(C.THINK_STEPS))

    def test_stream_head_error_is_classified(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=(
                'event:error\n'
                'data: {"error":{"code":40100,"message":"token rejected"}}\n\n'))

        with _mock_http(handler), self.assertRaises(PlatformError) as caught:
            asyncio.run(client.open_chat(
                self.auth, {'model': 'qwen3.8-max',
                            'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(caught.exception.status, 401)
        self.assertEqual(caught.exception.code, 'login_expired')

    def test_chat_aggregates_stream(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=_sse(
                {'id': 'c1', 'model': 'deepseek-flash',
                 'choices': [{'delta': {'content': '你好'}}]},
                {'id': 'c1', 'choices': [{'delta': {}, 'finish_reason': 'stop'}],
                 'usage': {'prompt_tokens': 2, 'completion_tokens': 2}}))

        with _mock_http(handler):
            payload = asyncio.run(client.chat(
                self.auth, {'model': 'deepseek-flash',
                            'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(payload['choices'][0]['message']['content'], '你好')
        self.assertEqual(payload['usage']['prompt_tokens'], 2)

    def test_fetch_models_and_verify_access(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.path, C.MODELS_PATH)
            return httpx.Response(200, json={'code': 0, 'data': [
                {'modelId': 'deepseek-flash', 'modelName': 'DeepSeek',
                 'contextWindow': 400000, 'maxTokens': 32768}]})

        with _mock_http(handler):
            rows = asyncio.run(client.fetch_models(self.auth))
            self.assertTrue(asyncio.run(client.verify_access(_ACCESS)))
        self.assertEqual(rows[0]['id'], 'deepseek-flash')
        self.assertIsNotNone(catalog.model_info('deepseek-flash'))

        def denied(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={'error': {'message': 'token rejected'}})

        with _mock_http(denied):
            self.assertFalse(asyncio.run(client.verify_access('bad')))

    def test_missing_access_is_login_expired(self) -> None:
        with self.assertRaises(PlatformError) as caught:
            asyncio.run(client.open_chat({}, {'model': 'm', 'messages': []}))
        self.assertEqual(caught.exception.status, 401)


# ── 令牌 / 登录兑换 ─────────────────────────────────────────
class LobsteraiTokenTest(unittest.TestCase):
    def test_refresh_tokens_rotates(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            self.assertEqual(body['refreshToken'], 'r-old')
            self.assertEqual(body['keyfrom'], C.KEYFROM)
            self.assertEqual(body['version'], C.CLIENT_VERSION)
            return httpx.Response(200, json={'code': 0, 'data': {
                'accessToken': 'a-new', 'refreshToken': 'r-new'}})

        with _mock_http(handler):
            out = asyncio.run(client.refresh_tokens('r-old'))
        self.assertEqual(out, {'access': 'a-new', 'refresh': 'r-new'})

    def test_refresh_keeps_old_token_when_absent(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={'code': 0,
                                             'data': {'accessToken': 'a-new'}})

        with _mock_http(handler):
            out = asyncio.run(client.refresh_tokens('r-old'))
        self.assertEqual(out['refresh'], 'r-old')

    def test_refresh_rejected_is_login_expired(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={'code': 40100, 'msg': 'refresh rejected'})

        with _mock_http(handler), self.assertRaises(PlatformError) as caught:
            asyncio.run(client.refresh_tokens('r-old'))
        self.assertEqual(caught.exception.status, 401)
        self.assertEqual(caught.exception.code, 'login_expired')

    def test_refresh_without_token(self) -> None:
        with self.assertRaises(PlatformError) as caught:
            asyncio.run(client.refresh_tokens(''))
        self.assertEqual(caught.exception.status, 401)

    def test_exchange_code_returns_tokens_and_user(self) -> None:
        jwt = _jwt(yid='yid-9')

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            self.assertEqual(body['authCode'], 'code-1')
            return httpx.Response(200, json={'code': 0, 'data': {
                'accessToken': jwt, 'refreshToken': 'r-1',
                'user': {'yid': 'yid-9', 'nickname': '龙虾'},
                'quota': {'creditsRemaining': 120},
            }})

        with _mock_http(handler):
            info = asyncio.run(client.exchange_code('code-1'))
        self.assertEqual(info['access'], jwt)
        self.assertEqual(info['refresh'], 'r-1')
        self.assertEqual(info['user']['nickname'], '龙虾')
        meta = client._account_of(info)
        self.assertEqual(meta['uid'], 'yid-9')
        self.assertEqual(meta['nickname'], '龙虾')
        self.assertGreater(meta['expires_at'], time.time())

    def test_exchange_requires_code_and_tokens(self) -> None:
        with self.assertRaises(PlatformError) as caught:
            asyncio.run(client.exchange_code(''))
        self.assertEqual(caught.exception.status, 400)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={'code': 0,
                                             'data': {'accessToken': 'only'}})

        with _mock_http(handler), self.assertRaises(PlatformError) as caught:
            asyncio.run(client.exchange_code('code-1'))
        self.assertEqual(caught.exception.code, 'bad_upstream')

    def test_sync_variants_use_sync_post(self) -> None:
        with mock.patch.object(client, '_sync_post', return_value={
                'accessToken': 'a-1', 'refreshToken': 'r-1'}) as post:
            out = client.exchange_code_sync('code-1')
        self.assertEqual(out['access'], 'a-1')
        post.assert_called_once()

        with mock.patch.object(client, '_sync_post', return_value={
                'accessToken': 'a-2'}):
            out = client.refresh_tokens_sync('r-old')
        self.assertEqual(out['refresh'], 'r-old')

    def test_find_enterprise_walks_nested_context(self) -> None:
        found = client._find_enterprise({
            'user': {'context': {'enterpriseContext': {
                'enterpriseId': 'ent-1', 'accountMode': 'enterprise',
                'enterpriseName': '某公司'}}}})
        self.assertEqual(found, {'enterprise_id': 'ent-1',
                                 'account_mode': 'enterprise',
                                 'enterprise_name': '某公司'})
        self.assertIsNone(client._find_enterprise({'user': {}}))

    def test_user_claims_parses_jwt_payload(self) -> None:
        claims = client._user_claims(_jwt(user_id='u-7', email='a@b.c'))
        self.assertEqual(claims['user_id'], 'u-7')
        self.assertEqual(client._user_claims('not-a-jwt'), {})


# ── 签到 / 积分接口 ─────────────────────────────────────────
class LobsteraiCheckinClientTest(unittest.TestCase):
    def setUp(self) -> None:
        self.auth = {'key': _ACCESS}
        self.slot = {'slotState': 'available', 'activity': {
            'activityCode': 'act-1', 'activityType': 'daily_check_in',
            'configRevision': 7}}
        self.context = {'configRevision': 7, 'lifecycleState': 'active',
                        'state': {'claimedToday': False, 'claimedCredits': 0}}

    def _run(self, *, slot=None, context=None, result=None, second=None):
        """把三步接口打桩成顺序调用。"""
        slots = slot if slot is not None else self.slot
        contexts = context if context is not None else self.context
        results = result if result is not None else {
            'result': {'creditsGranted': 100, 'claimedDays': 2}}
        state = {'posts': 0, 'contexts': 0}

        async def fake_get(_access, url, **_kwargs):
            if '/context' in url:
                state['contexts'] += 1
                if isinstance(contexts, list):
                    return contexts[min(state['contexts'] - 1,
                                        len(contexts) - 1)]
                return contexts
            return slots

        async def fake_post(_access, url, body, **_kwargs):
            state['posts'] += 1
            self.assertIn('idempotencyKey', body)
            self.assertIn('configRevision', body)
            if second is not None and state['posts'] > 1:
                return second
            return results

        with mock.patch.object(client, '_activity_get', new=fake_get), \
                mock.patch.object(client, '_activity_post', new=fake_post):
            out = asyncio.run(client.daily_checkin(self.auth))
        return out, state

    def test_claims_reward(self) -> None:
        out, state = self._run()
        self.assertTrue(out['ok'])
        self.assertFalse(out['already'])
        self.assertEqual(out['credits'], 100)
        self.assertEqual(out['activity_code'], 'act-1')
        self.assertTrue(out['until'].endswith('Z'))
        self.assertEqual(state['posts'], 1)

    def test_already_claimed_today(self) -> None:
        out, state = self._run(context={
            'configRevision': 7,
            'state': {'claimedToday': True, 'claimedCredits': 100}})
        self.assertTrue(out['ok'])
        self.assertTrue(out['already'])
        self.assertEqual(out['credits'], 100)
        self.assertEqual(state['posts'], 0, '已领过就不该再提交领取')

    def test_slot_not_available(self) -> None:
        out, state = self._run(slot={'slotState': 'coming_soon'})
        self.assertFalse(out['ok'])
        self.assertIn('没有可领取', out['message'])
        self.assertEqual(state['posts'], 0)

    def test_already_claimed_error_code(self) -> None:
        out, _state = self._run(result={'_code': 51104, '_message': '已领取',
                                        '_data': {}})
        self.assertTrue(out['ok'])
        self.assertTrue(out['already'])

    def test_revision_mismatch_reloads_context_and_retries(self) -> None:
        fresh = {'configRevision': 9,
                 'state': {'claimedToday': False, 'claimedCredits': 0}}
        out, state = self._run(
            context=[self.context, fresh],
            result={'_code': 51106, '_message': '版本过期', '_data': {}},
            second={'result': {'creditsGranted': 100}})
        self.assertTrue(out['ok'])
        self.assertEqual(out['credits'], 100)
        self.assertEqual(state['posts'], 2)
        self.assertEqual(state['contexts'], 2)

    def test_login_required_code(self) -> None:
        with self.assertRaises(PlatformError) as caught:
            self._run(result={'_code': 51102, '_message': '需要登录',
                              '_data': {}})
        self.assertEqual(caught.exception.status, 401)

    def test_activity_unavailable_code(self) -> None:
        out, _state = self._run(result={'_code': 51101,
                                        '_message': '活动不可用',
                                        '_data': {}})
        self.assertFalse(out['ok'])
        self.assertIn('不可用', out['message'])

    def test_context_requires_login(self) -> None:
        with self.assertRaises(PlatformError) as caught:
            self._run(context={'loginRequired': True, 'authenticated': False,
                               'state': {}})
        self.assertEqual(caught.exception.status, 401)

    def test_activity_401_is_login_expired_unless_kept(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={'code': 40100,
                                             'msg': 'token rejected'})

        with _mock_http(handler), self.assertRaises(PlatformError) as caught:
            asyncio.run(client._activity_get(_ACCESS, C.SERVER_BASE + '/x',
                                             proxy=None, timeout=5))
        self.assertEqual(caught.exception.status, 401)

        def kept(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, headers={'x-magpie-sign-in': 'kept'},
                                  json={'code': 0, 'data': {'ok': True}})

        with _mock_http(kept):
            data = asyncio.run(client._activity_get(_ACCESS, C.SERVER_BASE + '/x',
                                                    proxy=None, timeout=5))
        self.assertEqual(data, {'ok': True})

    def test_next_midnight_is_beijing_midnight(self) -> None:
        # 2026-12-17T10:00:00Z（北京时间 18:00）→ 北京时间次日 0 点 = 16:00Z。
        import calendar
        now = float(calendar.timegm((2026, 12, 17, 10, 0, 0)))
        self.assertEqual(client._next_midnight_iso(now),
                         '2026-12-17T16:00:00Z')
        # 北京时间已过 0 点（UTC 17:00 = 北京 18 日 01:00）→ 下一个午夜是
        # 北京 19 日 0 点 = 18 日 16:00Z。
        now = float(calendar.timegm((2026, 12, 17, 17, 0, 0)))
        self.assertEqual(client._next_midnight_iso(now),
                         '2026-12-18T16:00:00Z')

    def test_quota_and_profile_payloads(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == C.PROFILE_PATH:
                return httpx.Response(200, json={'code': 0, 'data': {
                    'totalCreditsRemaining': 88,
                    'creditItems': [{'label': '每日', 'creditsRemaining': 88,
                                     'expiresAt': '2027-01-01T00:00:00Z'}]}})
            return httpx.Response(200, json={'code': 0, 'data': {
                'limit': 1000, 'used': 912, 'planName': 'Pro'}})

        with _mock_http(handler):
            summary = asyncio.run(client.profile_summary(self.auth))
            quota = asyncio.run(client.quota(self.auth))
        self.assertEqual(summary['totalCreditsRemaining'], 88)
        self.assertEqual(quota['planName'], 'Pro')

    def test_profile_business_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={'code': 500, 'msg': 'bad'})

        with _mock_http(handler), self.assertRaises(PlatformError) as caught:
            asyncio.run(client.profile_summary(self.auth))
        self.assertEqual(caught.exception.code, 'bad_upstream')


# ── 适配器 ──────────────────────────────────────────────────
class LobsteraiAdapterTest(unittest.TestCase):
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
        self.adapter = LobsteraiAdapter()

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db

    def _seed(self, *, access: str = _ACCESS, refresh: str = 'r-1',
              uid: str = 'lb_1', **extra) -> str:
        store.save_account({'uid': uid, 'accessToken': access,
                            'refreshToken': refresh, 'userId': 'u-1',
                            'loginState': '正常', **extra})
        return uid

    # ── 导入 ──────────────────────────────────────────────
    def test_import_bare_access_token(self) -> None:
        public = self.adapter.import_account({'key': f'Bearer {_ACCESS}'})
        self.assertTrue(public['uid'].startswith('lb_'))
        self.assertTrue(public['has_token'])
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['accessToken'], _ACCESS)
        self.assertEqual(raw['source'], 'manual')
        self.assertEqual(raw['loginState'], '正常')

    def test_import_with_refresh_and_profile(self) -> None:
        jwt = _jwt(user_id='u-9')
        public = self.adapter.import_account({
            'access_token': jwt, 'refresh_token': 'r-9',
            'userId': 'u-9', 'email': 'a@b.c', 'nickname': '龙虾',
            'enterpriseId': 'ent-1', 'accountMode': 'enterprise'})
        self.assertEqual(public['user_id'], 'u-9')
        self.assertEqual(public['email'], 'a@b.c')
        self.assertTrue(public['has_refresh_token'])
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['enterpriseId'], 'ent-1')
        self.assertTrue(raw['expires_at'].endswith('Z'))

    def test_import_code_exchanges_tokens(self) -> None:
        jwt = _jwt(yid='yid-1')
        info = {'access': jwt, 'refresh': 'r-code', 'user': {'yid': 'yid-1'},
                'quota': {'creditsRemaining': 10},
                'enterprise': {'enterprise_id': 'ent-2',
                               'account_mode': 'enterprise',
                               'enterprise_name': '公司'}}
        with mock.patch.object(client, 'exchange_code_sync',
                               return_value=info) as exchange:
            public = self.adapter.import_account({'code': 'auth-code'})
        exchange.assert_called_once()
        self.assertTrue(public['has_refresh_token'])
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['refreshToken'], 'r-code')
        self.assertEqual(raw['userId'], 'yid-1')
        self.assertEqual(raw['enterpriseId'], 'ent-2')

    def test_import_merges_same_user(self) -> None:
        first = self.adapter.import_account({'key': _ACCESS, 'userId': 'u-1'})
        second = self.adapter.import_account({
            'key': 'another-access', 'userId': 'u-1', 'nickname': '新名字'})
        self.assertEqual(first['uid'], second['uid'])
        self.assertEqual(len(self.adapter.list_accounts()), 1)
        raw = store.read_account(second['uid'])
        self.assertEqual(raw['accessToken'], 'another-access')
        self.assertEqual(raw['nickname'], '新名字')

    def test_import_rejects_missing_and_bad_uid(self) -> None:
        with self.assertRaises(PlatformError) as caught:
            self.adapter.import_account({'nickname': 'x'})
        self.assertEqual(caught.exception.code, 'invalid_account')
        with self.assertRaises(PlatformError):
            self.adapter.import_account({'key': _ACCESS, 'uid': '../evil'})

    def test_auth_carries_enterprise_context(self) -> None:
        uid = self._seed(enterpriseId='ent-1', accountMode='enterprise')
        account = store.read_account(uid)
        auth = self.adapter._auth(account)
        self.assertEqual(auth['key'], _ACCESS)
        self.assertEqual(auth['uid'], uid)
        self.assertEqual(auth['enterprise_id'], 'ent-1')
        self.assertEqual(auth['account_mode'], 'enterprise')

    # ── 续期 ──────────────────────────────────────────────
    def test_refresh_account_rotates_tokens(self) -> None:
        uid = self._seed()
        jwt = _jwt(days=1)

        async def fake_refresh(refresh, **_kwargs):
            self.assertEqual(refresh, 'r-1')
            return {'access': jwt, 'refresh': 'r-2'}

        with mock.patch.object(client, 'refresh_tokens', new=fake_refresh):
            public = asyncio.run(self.adapter.refresh_account(uid))
        raw = store.read_account(uid)
        self.assertEqual(raw['accessToken'], jwt)
        self.assertEqual(raw['refreshToken'], 'r-2')
        self.assertEqual(raw['loginState'], '正常')
        self.assertTrue(public['has_refresh_token'])

    def test_refresh_account_marks_invalid_on_401(self) -> None:
        uid = self._seed()

        async def fake_refresh(refresh, **_kwargs):
            raise PlatformError('refresh rejected', status=401,
                                code='login_expired')

        with mock.patch.object(client, 'refresh_tokens', new=fake_refresh), \
                self.assertRaises(PlatformError) as caught:
            asyncio.run(self.adapter.refresh_account(uid))
        self.assertEqual(caught.exception.status, 401)
        raw = store.read_account(uid)
        self.assertEqual(raw['loginState'], '登录已失效')
        self.assertIn('refresh', str(raw.get('lastRefreshError') or ''))

    def test_refresh_account_probes_access_when_no_refresh(self) -> None:
        uid = self._seed(refresh='')

        async def fake_fetch(auth, **_kwargs):
            return [{'id': 'deepseek-flash'}]

        with mock.patch.object(client, 'fetch_models', new=fake_fetch):
            asyncio.run(self.adapter.refresh_account(uid))
        self.assertEqual(store.read_account(uid)['loginState'], '正常')

        async def denied(auth, **_kwargs):
            raise PlatformError('token rejected', status=401,
                                code='login_expired')

        with mock.patch.object(client, 'fetch_models', new=denied), \
                self.assertRaises(PlatformError):
            asyncio.run(self.adapter.refresh_account(uid))
        self.assertEqual(store.read_account(uid)['loginState'], '登录已失效')

    def test_refresh_account_without_any_credential(self) -> None:
        uid = self._seed(access='', refresh='')
        with self.assertRaises(PlatformError) as caught:
            asyncio.run(self.adapter.refresh_account(uid))
        self.assertEqual(caught.exception.code, 'login_expired')

    # ── 签到 ──────────────────────────────────────────────
    def test_checkin_writes_record_and_returns_balance(self) -> None:
        uid = self._seed()

        async def fake_checkin(auth, **_kwargs):
            return {'ok': True, 'already': False, 'credits': 100,
                    'until': '2026-12-18T16:00:00Z', 'message': '已签到 +100'}

        async def fake_summary(auth, **_kwargs):
            return {'totalCreditsRemaining': 350, 'creditItems': []}

        with mock.patch.object(client, 'daily_checkin', new=fake_checkin), \
                mock.patch.object(client, 'profile_summary', new=fake_summary):
            out = asyncio.run(self.adapter.checkin(uid))
        self.assertTrue(out['ok'])
        self.assertEqual(out['earned_credit'], 100)
        self.assertEqual(out['credits'], 350)
        self.assertEqual(out['until'], '2026-12-18T16:00:00Z')
        raw = store.read_account(uid)
        self.assertEqual(raw['checkin']['last_result'], 'ok')
        self.assertEqual(raw['checkin']['reward'], 100)
        self.assertEqual(raw['checkin']['checked_day'], store.today())

    def test_checkin_already_does_not_count_reward(self) -> None:
        uid = self._seed()

        async def fake_checkin(auth, **_kwargs):
            return {'ok': True, 'already': True, 'credits': 100,
                    'message': '今天已经签到过了'}

        with mock.patch.object(client, 'daily_checkin', new=fake_checkin), \
                mock.patch.object(client, 'profile_summary',
                                  new=mock.AsyncMock(return_value={})):
            out = asyncio.run(self.adapter.checkin(uid))
        self.assertTrue(out['already'])
        self.assertEqual(out['earned_credit'], 0)
        self.assertEqual(store.read_account(uid)['checkin']['reward'], 0)

    def test_checkin_401_marks_expired(self) -> None:
        uid = self._seed()

        async def fake_checkin(auth, **_kwargs):
            raise PlatformError('登录已过期', status=401, code='login_expired')

        with mock.patch.object(client, 'daily_checkin', new=fake_checkin), \
                self.assertRaises(PlatformError):
            asyncio.run(self.adapter.checkin(uid))
        self.assertEqual(store.read_account(uid)['loginState'], '登录已失效')

    # ── 积分 ──────────────────────────────────────────────
    def test_credits_prefers_profile_summary(self) -> None:
        uid = self._seed()
        summary = {'totalCreditsRemaining': 88, 'creditItems': [
            {'label': '活动积分', 'type': 'activity', 'creditsRemaining': 88,
             'expiresAt': '2027-01-01T00:00:00Z'}]}
        quota = {'limit': 1000, 'used': 912, 'creditsRemaining': 5,
                 'planName': 'Pro', 'subscriptionStatus': 'active',
                 'periodEndExclusive': '2027-01-01T00:00:00Z'}

        with mock.patch.object(client, 'profile_summary',
                               new=mock.AsyncMock(return_value=summary)), \
                mock.patch.object(client, 'quota',
                                  new=mock.AsyncMock(return_value=quota)):
            out = asyncio.run(self.adapter.credits(uid))
        self.assertEqual(out['credits'], 88, '以 profile-summary 为权威')
        self.assertEqual(out['plan'], 'Pro')
        self.assertEqual(out['limit'], 1000)
        self.assertEqual(out['used'], 912)
        self.assertEqual(out['period_end'], '2027-01-01T00:00:00Z')
        self.assertEqual(out['next_expire_at'], '2027-01-01T00:00:00Z')
        self.assertEqual(out['items'][0]['label'], '活动积分')
        self.assertFalse(out['checked_in'])
        self.assertEqual(out['source'], 'lobsterai/api/user/profile-summary')
        raw = store.read_account(uid)
        self.assertEqual(raw['balance']['state'], 'ok')
        self.assertEqual(raw['balance']['remaining'], 88)

    def test_credits_falls_back_to_quota_fields(self) -> None:
        uid = self._seed()
        quota = {'limit': 1000, 'used': 100, 'planName': 'Free'}
        with mock.patch.object(client, 'profile_summary',
                               new=mock.AsyncMock(
                                   side_effect=PlatformError('down', status=502))), \
                mock.patch.object(client, 'quota',
                                  new=mock.AsyncMock(return_value=quota)):
            out = asyncio.run(self.adapter.credits(uid))
        self.assertEqual(out['credits'], 900)
        self.assertEqual(out['plan'], 'Free')

    def test_credits_raises_when_both_endpoints_fail(self) -> None:
        uid = self._seed()
        with mock.patch.object(client, 'profile_summary',
                               new=mock.AsyncMock(
                                   side_effect=PlatformError('down', status=502))), \
                mock.patch.object(client, 'quota',
                                  new=mock.AsyncMock(
                                      side_effect=PlatformError('down',
                                                                status=502))):
            with self.assertRaises(PlatformError):
                asyncio.run(self.adapter.credits(uid))

    def test_credits_are_cached(self) -> None:
        uid = self._seed()
        calls = {'n': 0}

        async def fake_summary(auth, **_kwargs):
            calls['n'] += 1
            return {'totalCreditsRemaining': 10, 'creditItems': []}

        with mock.patch.object(client, 'profile_summary', new=fake_summary), \
                mock.patch.object(client, 'quota',
                                  new=mock.AsyncMock(return_value={})):
            asyncio.run(self.adapter.credits(uid))
            asyncio.run(self.adapter.credits(uid))
        self.assertEqual(calls['n'], 1)

    def test_usage_reports_snapshot_and_errors(self) -> None:
        uid = self._seed()
        with mock.patch.object(client, 'profile_summary',
                               new=mock.AsyncMock(return_value={
                                   'totalCreditsRemaining': 42})), \
                mock.patch.object(client, 'quota',
                                  new=mock.AsyncMock(return_value={
                                      'limit': 100, 'used': 58,
                                      'planName': 'Pro'})):
            out = asyncio.run(self.adapter.usage(uid))
        self.assertEqual(out['session_usage']['available'], 42)
        self.assertEqual(out['session_usage']['total'], 100)
        self.assertEqual(out['entitlement']['quota_known'], True)
        self.assertEqual(out['errors'], [])

        self.adapter._credits.clear()
        with mock.patch.object(client, 'profile_summary',
                               new=mock.AsyncMock(
                                   side_effect=PlatformError('down', status=502))), \
                mock.patch.object(client, 'quota',
                                  new=mock.AsyncMock(
                                      side_effect=PlatformError('down',
                                                                status=502))):
            out = asyncio.run(self.adapter.usage(uid))
        self.assertIsNone(out['session_usage'])
        self.assertEqual(len(out['errors']), 1)

    # ── 对话 ──────────────────────────────────────────────
    def test_chat_non_stream_uses_prefix_and_returns_payload(self) -> None:
        uid = self._seed()
        seen: dict = {}

        async def fake_chat(auth, payload, **_kwargs):
            seen['auth'] = auth
            seen['payload'] = payload
            return {'choices': [{'message': {'content': 'hi'}}],
                    'usage': {'prompt_tokens': 3, 'completion_tokens': 1}}

        with mock.patch.object(client, 'chat', new=fake_chat):
            result = asyncio.run(self.adapter.chat(
                'deepseek-flash',
                {'messages': [{'role': 'user', 'content': 'hello'}]}))
        self.assertEqual(seen['auth']['key'], _ACCESS)
        self.assertEqual(seen['payload']['model'], 'deepseek-flash')
        self.assertEqual(result.model, 'lobsterai/deepseek-flash')
        self.assertEqual(result.account_hint, uid)
        self.assertEqual(result.usage['completion_tokens'], 1)

    def test_chat_stream_relays_raw_bytes(self) -> None:
        uid = self._seed()
        stream = _FakeStream([b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n',
                              b'data: [DONE]\n\n'])

        async def fake_open(auth, payload, **_kwargs):
            self.assertTrue(payload['stream'])
            return stream

        async def collect():
            result = await self.adapter.chat(
                'deepseek-flash',
                {'stream': True,
                 'messages': [{'role': 'user', 'content': 'hello'}]})
            chunks = []
            async for chunk in result.raw_stream:
                chunks.append(chunk)
            await result.aclose()
            return result, b''.join(chunks)

        with mock.patch.object(client, 'open_chat', new=fake_open):
            result, body = asyncio.run(collect())
        self.assertEqual(result.account_hint, uid)
        self.assertIn(b'hi', body)
        self.assertTrue(stream.closed)

    def test_chat_401_refreshes_and_retries_same_account(self) -> None:
        uid = self._seed()
        calls = {'n': 0}
        jwt = _jwt(days=1)

        async def fake_chat(auth, payload, **_kwargs):
            calls['n'] += 1
            if calls['n'] == 1:
                raise PlatformError('token rejected', status=401,
                                    code='login_expired')
            return {'choices': [{'message': {'content': 'ok'}}]}

        async def fake_refresh(refresh, **_kwargs):
            self.assertEqual(refresh, 'r-1')
            return {'access': jwt, 'refresh': 'r-2'}

        with mock.patch.object(client, 'chat', new=fake_chat), \
                mock.patch.object(client, 'refresh_tokens', new=fake_refresh):
            result = asyncio.run(self.adapter.chat(
                'deepseek-flash',
                {'messages': [{'role': 'user', 'content': 'hello'}]}))
        self.assertEqual(calls['n'], 2)
        self.assertEqual(result.account_hint, uid)
        raw = store.read_account(uid)
        self.assertEqual(raw['accessToken'], jwt)
        self.assertEqual(raw['refreshToken'], 'r-2')
        self.assertEqual(raw['loginState'], '正常')

    def test_chat_401_without_refresh_marks_expired(self) -> None:
        uid = self._seed(refresh='')

        async def fake_chat(auth, payload, **_kwargs):
            raise PlatformError('token rejected', status=401,
                                code='login_expired')

        with mock.patch.object(client, 'chat', new=fake_chat), \
                self.assertRaises(PlatformError) as caught:
            asyncio.run(self.adapter.chat(
                'deepseek-flash',
                {'messages': [{'role': 'user', 'content': 'hello'}]}))
        self.assertEqual(caught.exception.status, 401)
        self.assertEqual(store.read_account(uid)['loginState'], '登录已失效')

    def test_402_sets_twelve_hour_cooldown(self) -> None:
        uid = self._seed()
        self.assertTrue(self.adapter._cool_down(
            uid, PlatformError('no credits', status=402,
                               code='credits_exhausted')))
        raw = store.read_account(uid)
        remaining = float(raw['coolingUntil']) - time.time()
        self.assertGreater(remaining, C.QUOTA_COOLDOWN_SECONDS - 120)
        self.assertLessEqual(remaining, C.QUOTA_COOLDOWN_SECONDS + 5)

    def test_402_moves_to_next_account(self) -> None:
        first = self._seed(access='access-a', uid='lb_a')
        second = self._seed(access='access-b', uid='lb_b', userId='u-2')
        used: list[str] = []

        async def fake_chat(auth, payload, **_kwargs):
            used.append(auth['key'])
            if auth['key'] == 'access-a':
                raise PlatformError('no credits', status=402,
                                    code='credits_exhausted')
            return {'choices': [{'message': {'content': 'ok'}}]}

        with mock.patch.object(client, 'chat', new=fake_chat):
            result = asyncio.run(self.adapter.chat(
                'deepseek-flash',
                {'messages': [{'role': 'user', 'content': 'hello'}]}))
        self.assertEqual(len(used), 2)
        self.assertEqual(result.account_hint, second)
        self.assertTrue(store.read_account(first)['coolingUntil'] > 0)

    # ── 目录 / 注册 ───────────────────────────────────────
    def test_list_models_prefixes_and_falls_back_to_seed(self) -> None:
        self._seed()

        async def fake_fetch(auth, **_kwargs):
            return catalog.normalize([{'modelId': 'deepseek-flash',
                                       'modelName': 'DeepSeek',
                                       'contextWindow': 400000}])

        with mock.patch.object(client, 'fetch_models', new=fake_fetch):
            models = asyncio.run(self.adapter.list_models(refresh=True))
        ids = {m['id'] for m in models}
        self.assertIn('lobsterai/deepseek-flash', ids)
        row = next(m for m in models if m['id'] == 'lobsterai/deepseek-flash')
        self.assertEqual(row['platform'], 'lobsterai')
        self.assertEqual(row['model_name'], 'deepseek-flash')

        # 目录拉不到时先用**过期缓存**（比内置快照更接近上游现状）……
        async def empty(auth, **_kwargs):
            return []

        with mock.patch.object(client, 'fetch_models', new=empty):
            models = asyncio.run(self.adapter.list_models(refresh=True))
        self.assertEqual({m['id'] for m in models},
                         {'lobsterai/deepseek-flash'})

        # ……没有缓存时才回落到内置快照。
        db.set_setting('platforms.lobsterai.models', None)
        with mock.patch.object(client, 'fetch_models', new=empty):
            models = asyncio.run(self.adapter.list_models(refresh=True))
        ids = {m['id'] for m in models}
        self.assertIn('lobsterai/kimi-k3', ids)
        # G-P1-17：目录里的 thinking（含 off 档位）要原样透出，供 /v1/models
        # 派生 can_disable_thinking 与 supported_reasoning_levels。
        k3 = next(m for m in models if m['id'] == 'lobsterai/kimi-k3')
        self.assertIsInstance(k3.get('thinking'), dict)
        self.assertTrue(any(
            option.get('level') == 'off'
            for option in k3['thinking'].get('options') or []))

    def test_registry_and_capabilities(self) -> None:
        self.assertIs(registry.get('lobsterai'), registry.get('lobsterai'))
        registered = registry.get('lobsterai')
        self.assertIsInstance(registered, LobsteraiAdapter)
        self.assertEqual(registered.name, 'lobsterai')
        self.assertEqual(registered.model_prefix, 'lobsterai/')
        self.assertFalse(registered.realm_aware)
        self.assertTrue(registered.supports_checkin)
        self.assertTrue(registered.supports_web_login)
        self.assertTrue(registered.supports_key_import)
        self.assertFalse(registered.supports_cookie_import)
        self.assertEqual(registered.import_fields, ('key', 'refresh_token'))
        self.assertEqual(registered.unit, 'credits')
        self.assertEqual(registered.quota_cooldown, 12 * 3600)
        from server.platforms import route_model
        self.assertEqual(route_model('lobsterai/deepseek-flash'),
                         ('lobsterai', 'deepseek-flash', None))

    def test_settings_capabilities(self) -> None:
        from server.platforms import settings as runtime_settings
        caps = runtime_settings.capabilities('lobsterai')
        for field in ('request_timeout', 'idle_timeout', 'max_accounts_try',
                      'session_affinity', 'catalog_ttl', 'credits_ttl',
                      'credits_timeout', 'cooldown_429', 'cooldown_5xx'):
            self.assertTrue(caps[field], field)
        # 402 的 12 小时硬冷却是适配器的固定口径，不放出可配置开关。
        self.assertFalse(caps['cooldown_model_rate'])

    def test_login_client_manifest_flow(self) -> None:
        from server import loginclient
        flows = {item['name']: item for item in loginclient.manifest()['platforms']}
        self.assertEqual(flows['lobsterai']['flows'],
                         {'default': 'client_loopback'})
        callback = flows['lobsterai']['callback']
        self.assertEqual(callback['mode'], 'server_assigns')
        self.assertEqual(callback['path'], '/auth/callback')
        self.assertTrue(callback['dynamic'])


# ── 网页登录 ────────────────────────────────────────────────
class LobsteraiLoginTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._orig_db = config.DB_PATH
        config.DB_PATH = Path(self.tmp.name) / 'login.db'
        db._conn = None
        db.connect()
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)
        login._sessions.clear()
        self.addCleanup(login._sessions.clear)
        # 登录页地址查询是真实网络请求：一律回落内置地址。
        base = mock.patch.object(login, 'fetch_login_base_url',
                                 return_value=C.LOGIN_FALLBACK_URL)
        base.start()
        self.addCleanup(base.stop)

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db

    def test_append_login_params_hash_and_query(self) -> None:
        url = login.append_login_params(
            'https://lobsterai.youdao.com/portal#/login',
            {'source': 'electron'})
        self.assertEqual(url,
                         'https://lobsterai.youdao.com/portal#/login?source=electron')
        # 同名参数覆盖、保留其它参数。
        url = login.append_login_params(
            'https://lobsterai.youdao.com/portal#/login?source=web&a=1',
            {'source': 'electron'})
        parsed = urllib.parse.parse_qs(url.split('#', 1)[1].split('?', 1)[1])
        self.assertEqual(parsed['source'], ['electron'])
        self.assertEqual(parsed['a'], ['1'])
        # 无 hash：写普通 query。
        url = login.append_login_params('https://x.test/cb?code=1',
                                        {'state': 's'})
        self.assertEqual(url, 'https://x.test/cb?code=1&state=s')

    def test_build_login_url_nests_return_to(self) -> None:
        url = login.build_login_url(
            C.LOGIN_FALLBACK_URL, 'http://127.0.0.1:25000/auth/callback', 'st-1')
        fragment = url.split('#', 1)[1]
        params = dict(urllib.parse.parse_qsl(fragment.partition('?')[2]))
        self.assertEqual(params['source'], 'electron')
        self.assertEqual(params['state'], 'st-1')
        inner = urllib.parse.parse_qs(
            urllib.parse.urlsplit(params['redirect_uri']).query)
        self.assertEqual(inner['return_to'][0],
                         login.append_login_params(
                             C.LOGIN_FALLBACK_URL,
                             {'source': 'electron',
                              'electronLogin': 'success'}))
        self.assertIn('electronLogin=success', inner['return_to'][0])

    def test_parse_callback_input_variants(self) -> None:
        code = login.parse_callback_input(
            'http://127.0.0.1:25000/auth/callback?code=abc&state=st',
            'st')
        self.assertEqual(code, 'abc')
        self.assertEqual(login.parse_callback_input('"abc"'), 'abc')
        self.assertEqual(login.parse_callback_input('?code=abc&state=st', 'st'),
                         'abc')
        self.assertEqual(login.parse_callback_input('code=abc'), 'abc')
        self.assertEqual(login.parse_callback_input('bare-code'), 'bare-code')

        cases = [
            ('', 'callback_required'),
            ('https://lobsterai.youdao.com/portal?redirect_uri=x',
             'callback_login_page'),
            ('https://lobsterai.youdao.com/portal#/login',
             'callback_no_code'),
            ('http://127.0.0.1:1/auth/callback?code=abc&state=wrong',
             'callback_state_mismatch'),
            ('has space', 'callback_invalid'),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                with self.assertRaises(PlatformError) as caught:
                    login.parse_callback_input(raw, 'st')
                self.assertEqual(caught.exception.code, expected)

    def test_start_client_hosted(self) -> None:
        started = login.start(callback_port=25001)
        self.addCleanup(login.cancel, started['login_id'])
        self.assertTrue(started['client_hosted'])
        self.assertEqual(started['callback_url'],
                         'http://127.0.0.1:25001/auth/callback')
        self.assertEqual(started['callback_method'], 'GET')
        self.assertEqual(started['realm'], 'cn')
        session = login._sessions[started['login_id']]
        self.assertIsNone(session['server'])
        self.assertIn('redirect_uri=', started['url'])
        self.assertIn('state=', started['url'])

    def test_start_rejects_bad_ports(self) -> None:
        for port in (0, 80, 1023, 70000, 'x'):
            with self.subTest(port=port):
                with self.assertRaises(PlatformError) as caught:
                    login.start(callback_port=port)
                self.assertEqual(caught.exception.code, 'callback_port_invalid')

    def _request(self, port: int, method: str, path: str) -> tuple[int, str]:
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        try:
            conn.request(method, path, headers={'Host': f'127.0.0.1:{port}'})
            response = conn.getresponse()
            return response.status, response.read().decode('utf-8', 'replace')
        finally:
            conn.close()

    def test_loopback_callback_states(self) -> None:
        with mock.patch.object(C, 'CALLBACK_PORTS', (0,)):
            started = login.start()
        login_id = started['login_id']
        self.addCleanup(login.cancel, login_id)
        session = login._sessions[login_id]
        port = int(session['port'])
        state = str(session['state'])

        status, body = self._request(port, 'GET', '/other')
        self.assertEqual(status, 404)
        self.assertIn('Not found', body)

        # 缺 code 不算安全失败：会话保持 pending，用户重试一次就行。
        status, body = self._request(port, 'GET', '/auth/callback')
        self.assertEqual(status, 400)
        self.assertIn('缺少授权码', body)
        self.assertEqual(session['status'], 'pending')

        status, body = self._request(port, 'POST', '/auth/callback')
        self.assertEqual(status, 405)

        status, body = self._request(
            port, 'GET', f'/auth/callback?code=x&state={state}')
        self.assertEqual(status, 200)
        self.assertIn('登录已完成', body)
        self.assertEqual(session['code'], 'x')

    def test_loopback_state_mismatch_ends_session(self) -> None:
        with mock.patch.object(C, 'CALLBACK_PORTS', (0,)):
            started = login.start()
        login_id = started['login_id']
        self.addCleanup(login.cancel, login_id)
        session = login._sessions[login_id]
        port = int(session['port'])

        status, body = self._request(
            port, 'GET', '/auth/callback?code=x&state=wrong')
        self.assertEqual(status, 400)
        self.assertIn('登录状态校验失败', body)
        self.assertEqual(session['status'], 'error')
        self.assertFalse(session.get('code'), 'state 不匹配时不能记下授权码')

        # 会话已作废：再打一次是 409，必须回面板重新发起。
        status, body = self._request(
            port, 'GET', f'/auth/callback?code=x&state={session["state"]}')
        self.assertEqual(status, 409)

    def _finish_info(self) -> dict:
        jwt = _jwt(yid='yid-web')
        return {'access': jwt, 'refresh': 'r-web',
                'user': {'yid': 'yid-web', 'nickname': '网页用户'},
                'quota': {'creditsRemaining': 5},
                'enterprise': None}

    def test_poll_exchanges_once_and_saves_account(self) -> None:
        started = login.start(callback_port=25002)
        login_id = started['login_id']
        self.addCleanup(login.cancel, login_id)
        session = login._sessions[login_id]
        session['code'] = 'code-1'
        with mock.patch.object(client, 'exchange_code_sync',
                               return_value=self._finish_info()) as exchange:
            out = login.poll(login_id)
        exchange.assert_called_once_with('code-1', timeout=C.LOGIN_TIMEOUT)
        self.assertEqual(out['status'], 'success')
        self.assertTrue(out['account']['has_token'])
        raw = store.read_account(out['account']['uid'])
        self.assertEqual(raw['accessToken'], self._finish_info()['access'])
        self.assertEqual(raw['refreshToken'], 'r-web')
        self.assertEqual(raw['source'], 'web')
        self.assertEqual(raw['userId'], 'yid-web')
        # 兑换只发生一次：再轮询直接返回 success。
        with mock.patch.object(client, 'exchange_code_sync') as again:
            second = login.poll(login_id)
        again.assert_not_called()
        self.assertEqual(second['status'], 'success')

    def test_poll_reports_exchange_failure(self) -> None:
        started = login.start(callback_port=25003)
        login_id = started['login_id']
        self.addCleanup(login.cancel, login_id)
        login._sessions[login_id]['code'] = 'code-1'
        with mock.patch.object(client, 'exchange_code_sync',
                               side_effect=PlatformError(
                                   '授权码无效', status=400,
                                   code='callback_invalid')):
            out = login.poll(login_id)
        self.assertEqual(out['status'], 'error')
        self.assertIn('授权码无效', out['message'])

    def test_submit_callback_validates_state(self) -> None:
        started = login.start(callback_port=25004)
        login_id = started['login_id']
        self.addCleanup(login.cancel, login_id)
        state = str(login._sessions[login_id]['state'])
        with self.assertRaises(PlatformError) as caught:
            login.submit_callback(
                login_id,
                f'http://127.0.0.1:25004/auth/callback?code=x&state=wrong')
        self.assertEqual(caught.exception.code, 'callback_state_mismatch')

        with mock.patch.object(client, 'exchange_code_sync',
                               return_value=self._finish_info()):
            out = login.submit_callback(
                login_id,
                f'http://127.0.0.1:25004/auth/callback?code=x&state={state}')
        self.assertEqual(out['status'], 'success')

    def test_submit_callback_unknown_session(self) -> None:
        with self.assertRaises(PlatformError) as caught:
            login.submit_callback('nope', 'code=1')
        self.assertEqual(caught.exception.code, 'login_not_found')

    def test_cancel_removes_session(self) -> None:
        started = login.start(callback_port=25005)
        login_id = started['login_id']
        self.assertTrue(login.cancel(login_id))
        with self.assertRaises(PlatformError) as caught:
            login.poll(login_id)
        self.assertEqual(caught.exception.code, 'login_not_found')
        self.assertFalse(login.cancel(login_id))


if __name__ == '__main__':
    unittest.main()
