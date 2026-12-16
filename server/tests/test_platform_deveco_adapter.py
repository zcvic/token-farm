"""DevEco Code 平台：账号存储、协议翻译、思维链、登录与适配器策略。

全部离线：上游请求都替换成假实现，**不发出任何真实网络请求**。

钉住的关键事实（来自社区实现 `misakano7545/deveco2api-panel` 与官方客户端
抓包，详见 `docs/reference/deveco-ref.txt`）：

  · 对话是 OpenAI 形状，流式 / 非流式是两个路径；请求体有白名单；
  · 只有 Qwen3-VL 收图，其余模型把多模态压成 `[image: url]` 文本；
  · GLM-5.3 把思维链混在 `content` 里，以 `</think>` 为界；
  · 错误可能是 HTTP 4xx、200 + SSE error 帧，或 200 + 裸 JSON error；
  · 凭证是 `accessToken`（Bearer），`jwtToken` 约 30 天，用于换发；
  · 没有签到，也没有积分 / 余额接口。
"""
from __future__ import annotations

import asyncio
import base64
import http.client
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import config, db
from server.platforms import registry
from server.platforms.base import PlatformError
from server.platforms.deveco import (catalog, client, constants as C, desktop,
                                     login, relay, store)
from server.platforms.deveco.adapter import DevecoAdapter


def _b64(value: dict) -> str:
    raw = json.dumps(value, separators=(',', ':')).encode('utf-8')
    return base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')


def _jwt(*, days: int = 10, user_id: str = 'u-1') -> str:
    header = _b64({'alg': 'HS256', 'typ': 'JWT'})
    payload = _b64({'exp': int(time.time()) + days * 86400,
                    'userId': user_id})
    return f'{header}.{payload}.sig'


class DevecoStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)

    def test_jwt_exp_and_days_left(self) -> None:
        jwt = _jwt(days=10)
        exp = store.jwt_exp(jwt)
        self.assertGreater(exp, time.time() + 9 * 86400)
        self.assertGreaterEqual(store.jwt_days_left(jwt), 9)
        self.assertEqual(store.jwt_exp('not-a-jwt'), 0.0)
        self.assertIsNone(store.jwt_days_left('not-a-jwt'))

    def test_public_account_hides_tokens(self) -> None:
        jwt = _jwt()
        saved = store.save_account({
            'uid': 'dv_1', 'accessToken': 'access-token-123456',
            'jwtToken': jwt, 'refreshToken': 'refresh-token-xyz',
            'userId': 'u-1', 'userName': 'Alice',
        })
        public = store.public_account(saved)
        dumped = json.dumps(public, ensure_ascii=False)
        self.assertTrue(public['has_token'])
        self.assertTrue(public['has_jwt'])
        self.assertTrue(public['has_jwt_token'])
        self.assertEqual(public['user_id'], 'u-1')
        self.assertGreaterEqual(public['jwt_days_left'], 9)
        self.assertNotIn('access-token-123456', dumped)
        self.assertNotIn(jwt, dumped)
        self.assertNotIn('refresh-token-xyz', dumped)


class DevecoCatalogTest(unittest.TestCase):
    def test_from_catalog_groups_blacklist_and_flags(self) -> None:
        payload = {
            'success': True,
            'body': {
                'version': 3,
                'inner_models': [{
                    'group_name': 'GLM',
                    'task_default_model_map': {'blacklist': 'blocked-model'},
                    'model_configs': [
                        {'model_id': 'GLM-5.1', 'context_window': 200000,
                         'output': 64000, 'thinking_mode': 'off'},
                        {'model_id': 'GLM-5.3', 'thinking_mode': 'on',
                         'reasoning_effort': '{"level":["low","high"]}'},
                        {'model_id': 'blocked-model'},
                    ],
                }],
            },
        }
        models = catalog.from_catalog(payload)
        by_id = {m['id']: m for m in models}
        self.assertNotIn('blocked-model', by_id)
        self.assertEqual(by_id['GLM-5.1']['context_length'], 200000)
        self.assertEqual(by_id['GLM-5.1']['max_tokens'], 64000)
        self.assertFalse(by_id['GLM-5.1']['reasoning'])
        self.assertTrue(by_id['GLM-5.3']['reasoning'])
        self.assertEqual(by_id['GLM-5.1']['name'], 'GLM-5.1')

    def test_vision_model_gets_image_modality(self) -> None:
        models = catalog.normalize([
            {'id': 'Qwen3_VL_235B_A22B_Instruct'},
            {'id': 'GLM-5.1'},
        ])
        self.assertIn('image', models[0]['modalities'])
        self.assertNotIn('image', models[1]['modalities'])

    def test_seed_models_present(self) -> None:
        ids = [m['id'] for m in catalog.default_models()]
        self.assertIn('GLM-5.1', ids)
        self.assertIn('GLM-5.3', ids)
        self.assertIn('Qwen3_VL_235B_A22B_Instruct', ids)

    def test_reasoning_effort_variants(self) -> None:
        models = catalog.normalize([
            {'model_id': 'a', 'reasoning_effort': 'high'},
            {'model_id': 'b', 'reasoning_effort': 'null'},
            {'model_id': 'c',
             'reasoning_effort': '{"level":["low","high"],"default":"high"}'},
        ])
        by_id = {m['id']: m for m in models}
        self.assertTrue(by_id['a']['reasoning'])
        self.assertFalse(by_id['b']['reasoning'])
        self.assertTrue(by_id['c']['reasoning'])


class DevecoProtocolTest(unittest.TestCase):
    def test_ids_follow_client_shape(self) -> None:
        self.assertRegex(client.session_id(), r'^ses_[0-9a-f]{12}[0-9A-Za-z]{14}$')
        self.assertRegex(client.message_id(), r'^msg_[0-9a-f]{12}[0-9A-Za-z]{14}$')
        self.assertRegex(client.chat_id(), r'^[0-9a-f]{32}$')

    def test_build_body_whitelists_fields(self) -> None:
        body = client.build_body({
            'model': 'GLM-5.1',
            'messages': [{'role': 'user', 'content': 'hi'}],
            'temperature': 0.2,
            'top_p': 0.9,
            'seed': 42,
            'unknown_field': 'dropped',
        })
        self.assertEqual(body['model'], 'GLM-5.1')
        self.assertEqual(body['max_tokens'], C.DEFAULT_MAX_TOKENS)
        self.assertFalse(body['stream'])
        self.assertNotIn('stream_options', body)
        self.assertEqual(body['temperature'], 0.2)
        self.assertEqual(body['top_p'], 0.9)
        self.assertEqual(body['seed'], 42)
        self.assertNotIn('unknown_field', body)

    def test_stream_body_requests_usage(self) -> None:
        body = client.build_body({
            'model': 'GLM-5.1', 'stream': True,
            'messages': [{'role': 'user', 'content': 'hi'}],
        })
        self.assertTrue(body['stream'])
        self.assertEqual(body['stream_options'], {'include_usage': True})

    def test_tool_choice_object_is_normalized(self) -> None:
        body = client.build_body({
            'model': 'GLM-5.1',
            'messages': [],
            'tools': [{'type': 'function', 'function': {'name': 'f'}}],
            'tool_choice': {'type': 'function', 'function': {'name': 'f'}},
        })
        self.assertEqual(body['tool_choice'], 'required')
        self.assertEqual(body['tools'][0]['function']['name'], 'f')

    def test_multimodal_flattened_for_text_models(self) -> None:
        messages = client.normalize_messages([{
            'role': 'user',
            'content': [
                {'type': 'text', 'text': 'look'},
                {'type': 'image_url',
                 'image_url': {'url': 'https://example.test/a.png'}},
            ],
        }], vision=False)
        self.assertEqual(messages[0]['content'],
                         'look\n[image: https://example.test/a.png]')

    def test_multimodal_kept_for_vision_model(self) -> None:
        content = [{'type': 'image_url',
                    'image_url': {'url': 'https://example.test/a.png'}}]
        messages = client.normalize_messages(
            [{'role': 'user', 'content': content}], vision=True)
        self.assertEqual(messages[0]['content'], content)

    def test_split_thinking_text(self) -> None:
        thinking, answer = client.split_thinking_text('think hard</think>answer')
        self.assertEqual(thinking, 'think hard')
        self.assertEqual(answer, 'answer')
        self.assertEqual(client.split_thinking_text('plain'), ('', 'plain'))

    def test_strip_thinking_nonstream(self) -> None:
        payload = {'choices': [{'message': {
            'role': 'assistant', 'content': 'think hard</think>answer'}}]}
        client.strip_thinking_nonstream(payload, strip=True)
        message = payload['choices'][0]['message']
        self.assertEqual(message['reasoning_content'], 'think hard')
        self.assertEqual(message['content'], 'answer')

    def test_error_status(self) -> None:
        self.assertEqual(client.error_status(
            {'type': 'UserSessionLimitExceeded'}), 429)
        self.assertEqual(client.error_status({'code': '401'}), 401)
        self.assertEqual(client.error_status({'code': 503}), 503)
        self.assertEqual(client.error_status({'code': 'oops'}), 502)

    def test_extract_http_error(self) -> None:
        error = client.extract_http_error(400, {'errorMsg': 'bad input'})
        self.assertEqual(error['message'], 'bad input')
        error = client.extract_http_error(500, None, 'upstream down')
        self.assertIn('upstream down', error['message'])

    def test_business_error_shapes(self) -> None:
        with self.assertRaises(PlatformError) as caught:
            client._check_business_error({'error': 'token expired'})
        self.assertEqual(caught.exception.status, 502)
        # 有 choices 时，旁挂的 error 不改变正常结果。
        client._check_business_error({
            'error': {'message': 'warning'},
            'choices': [{'message': {'content': 'ok'}}],
        })
        with self.assertRaises(PlatformError) as caught:
            client._check_business_error({'errorCode': 4016,
                                          'errorMsg': 'bad token'})
        self.assertEqual(caught.exception.status, 401)


class _FakeResponse:
    def __init__(self, lines: list[str]) -> None:
        self._lines = lines
        self.closed = False

    async def aiter_lines(self):
        for line in self._lines:
            yield line

    async def aclose(self) -> None:
        self.closed = True


class DevecoStreamTest(unittest.TestCase):
    def _collect(self, lines: list[str], *, model: str = 'GLM-5.3',
                 strip: bool = True) -> tuple[str, _FakeResponse]:
        response = _FakeResponse(lines)
        stream = client._DevecoStream(response, model, strip=strip)

        async def run() -> str:
            await stream.prime()
            out: list[bytes] = []
            async for chunk in stream.aiter_bytes():
                out.append(chunk)
            return b''.join(out).decode('utf-8')

        return asyncio.run(run()), response

    def test_thinking_split_in_stream(self) -> None:
        text, response = self._collect([
            'id: 1',
            'data: {"id":"x","object":"chat.completion.chunk",'
            '"choices":[{"index":0,"delta":{"content":"think"},'
            '"finish_reason":null}]}',
            'data: {"id":"x","object":"chat.completion.chunk",'
            '"choices":[{"index":0,"delta":{"content":"</think>answer"},'
            '"finish_reason":null}]}',
            'data: {"id":"x","object":"chat.completion.chunk",'
            '"choices":[{"index":0,"delta":{},"finish_reason":"stop"}],'
            '"usage":{"prompt_tokens":1,"completion_tokens":2,'
            '"total_tokens":3}}',
            'data: [DONE]',
        ])
        self.assertTrue(response.closed)
        self.assertNotIn('id: 1', text)
        frames = [json.loads(line[6:]) for line in text.splitlines()
                  if line.startswith('data: ') and line != 'data: [DONE]']
        reasoning = [f['choices'][0]['delta'].get('reasoning_content')
                     for f in frames if f.get('choices')]
        content = [f['choices'][0]['delta'].get('content')
                   for f in frames if f.get('choices')]
        self.assertIn('think', reasoning)
        self.assertIn('answer', content)
        self.assertNotIn('think', content)
        self.assertEqual(frames[-1]['usage']['total_tokens'], 3)

    def test_no_marker_keeps_content(self) -> None:
        text, _ = self._collect([
            'data: {"choices":[{"index":0,"delta":{"content":"plain"}}]}',
            'data: [DONE]',
        ])
        frames = [json.loads(line[6:]) for line in text.splitlines()
                  if line.startswith('data: ') and line != 'data: [DONE]']
        bodies = [f['choices'][0]['delta'].get('content')
                  for f in frames if f.get('choices')]
        self.assertIn('plain', bodies)

    def test_first_frame_error_raises_with_status(self) -> None:
        response = _FakeResponse([
            'data: {"error":{"type":"UserSessionLimitExceeded",'
            '"message":"too many sessions"}}',
        ])
        stream = client._DevecoStream(response, 'GLM-5.1', strip=False)
        with self.assertRaises(PlatformError) as caught:
            asyncio.run(stream.prime())
        self.assertEqual(caught.exception.status, 429)


class _FakeStream:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.closed = False

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


class DevecoAdapterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._orig_db = config.DB_PATH
        config.DB_PATH = Path(self.tmp.name) / 'deveco.db'
        db._conn = None
        db.connect()
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)
        self.adapter = DevecoAdapter()
        # 只贴 jwtToken 时导入阶段会同步换发；默认让它失败，保持离线。
        self._refresh_sync = mock.patch.object(
            client, 'refresh_access_sync',
            side_effect=PlatformError('离线测试：不换发', status=400,
                                      code='upstream_error'))
        self._refresh_sync.start()
        self.addCleanup(self._refresh_sync.stop)

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db

    def _seed(self, **overrides) -> dict:
        data = {
            'uid': str(overrides.pop('uid', 'dv_1')),
            'accessToken': overrides.pop('accessToken', 'at-1'),
            'jwtToken': overrides.pop('jwtToken', _jwt()),
            'refreshToken': overrides.pop('refreshToken', 'rt-1'),
            'userId': overrides.pop('userId', 'u-1'),
            'userName': overrides.pop('userName', 'Alice'),
            'loginState': '正常',
        }
        data.update(overrides)
        store.save_account(data)
        return data

    def test_import_access_token(self) -> None:
        self.assertEqual(self.adapter.import_fields, ('key', 'jwt_token'))
        public = self.adapter.import_account({
            'accessToken': 'at-access-123456', 'userId': 'u-1',
            'userName': 'Alice',
        })
        self.assertTrue(public['has_token'])
        self.assertFalse(public['has_jwt'])
        self.assertTrue(public['uid'].startswith('dv_'))
        self.assertEqual(public['user_id'], 'u-1')
        self.assertNotIn('at-access-123456',
                         json.dumps(public, ensure_ascii=False))
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['accessToken'], 'at-access-123456')
        self.assertEqual(raw['loginState'], '正常')

    def test_import_jwt_only_exchanges_access(self) -> None:
        jwt = _jwt(user_id='u-2')
        with mock.patch.object(client, 'refresh_access_sync',
                               return_value={
                                   'accessToken': 'at-exchanged',
                                   'refreshToken': 'rt-exchanged',
                                   'userId': 'u-2',
                                   'name': 'Bob',
                               }):
            public = self.adapter.import_account({'jwtToken': jwt})
        self.assertTrue(public['has_token'])
        self.assertTrue(public['has_jwt'])
        self.assertEqual(public['user_id'], 'u-2')
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['accessToken'], 'at-exchanged')
        self.assertEqual(raw['refreshToken'], 'rt-exchanged')
        self.assertEqual(raw['userName'], 'Bob')

    def test_import_merges_by_user_id(self) -> None:
        first = self.adapter.import_account({
            'accessToken': 'at-old', 'userId': 'u-1'})
        second = self.adapter.import_account({
            'accessToken': 'at-new', 'userId': 'u-1'})
        self.assertEqual(first['uid'], second['uid'])
        raw = store.read_account(first['uid'])
        self.assertEqual(raw['accessToken'], 'at-new')

    def test_import_requires_credential(self) -> None:
        with self.assertRaises(PlatformError):
            self.adapter.import_account({'name': 'x'})

    def test_refresh_with_jwt_rotates_access(self) -> None:
        self._seed()
        with mock.patch.object(client, 'refresh_access', return_value={
                'accessToken': 'at-new', 'refreshToken': 'rt-new',
                'userId': 'u-1', 'name': 'Alice'}):
            public = asyncio.run(self.adapter.refresh_account('dv_1'))
        self.assertEqual(public['login_state'], '正常')
        raw = store.read_account('dv_1')
        self.assertEqual(raw['accessToken'], 'at-new')
        self.assertEqual(raw['refreshToken'], 'rt-new')
        self.assertFalse(raw['lastRefreshError'])

    def test_refresh_probes_access_when_no_jwt(self) -> None:
        self._seed(jwtToken='')
        with mock.patch.object(client, 'fetch_models', return_value=[]):
            public = asyncio.run(self.adapter.refresh_account('dv_1'))
        self.assertEqual(public['login_state'], '正常')

    def test_refresh_marks_expired_on_401(self) -> None:
        self._seed(jwtToken='')
        with mock.patch.object(
                client, 'fetch_models',
                side_effect=PlatformError('expired', status=401,
                                          code='login_expired')):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(self.adapter.refresh_account('dv_1'))
        self.assertEqual(caught.exception.status, 401)
        raw = store.read_account('dv_1')
        self.assertEqual(raw['loginState'], '登录已失效')

    def test_nonstream_chat_uses_wrapper_model(self) -> None:
        self._seed()

        async def fake_chat(auth, payload, *, proxy=None, timeout=None):
            self.assertEqual(auth['key'], 'at-1')
            self.assertEqual(payload['model'], 'GLM-5.1')
            self.assertEqual(payload['messages'][0]['content'], 'hi')
            return {'id': 'x',
                    'choices': [{'index': 0, 'message': {
                        'role': 'assistant', 'content': 'ok'}}],
                    'usage': {'total_tokens': 5}}

        with mock.patch.object(client, 'chat', new=fake_chat):
            result = asyncio.run(self.adapter.chat(
                'GLM-5.1', {'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(result.model, 'deveco/GLM-5.1')
        self.assertEqual(result.payload['choices'][0]['message']['content'],
                         'ok')
        self.assertEqual(result.usage['total_tokens'], 5)
        self.assertEqual(result.account_hint, 'dv_1')

    def test_stream_chat_relays_and_tracks_usage(self) -> None:
        self._seed()

        async def fake_open(auth, payload, *, proxy=None, idle_timeout=None):
            self.assertEqual(auth['key'], 'at-1')
            self.assertTrue(payload['stream'])
            return _FakeStream([
                b'data: {"choices":[{"index":0,"delta":{"content":"hi"}}]}\n\n',
                b'data: {"choices":[{"index":0,"delta":{},'
                b'"finish_reason":"stop"}],"usage":{"total_tokens":7}}\n\n',
                b'data: [DONE]\n\n',
            ])

        with mock.patch.object(client, 'open_chat', new=fake_open):
            result = asyncio.run(self.adapter.chat(
                'GLM-5.1', {'stream': True,
                            'messages': [{'role': 'user', 'content': 'hi'}]}))

        async def collect():
            chunks: list[bytes] = []
            async for chunk in result.raw_stream:
                chunks.append(chunk)
            await result.aclose()
            return b''.join(chunks).decode('utf-8')

        text = asyncio.run(collect())
        self.assertIn('"content":"hi"', text)
        self.assertIn('data: [DONE]', text)
        self.assertEqual(result.usage['total_tokens'], 7)

    def test_stream_401_refreshes_and_retries(self) -> None:
        self._seed(jwtToken=_jwt(user_id='u-1'))
        calls: list[str] = []

        async def fake_chat(auth, payload, *, proxy=None, timeout=None):
            calls.append(auth['key'])
            if len(calls) == 1:
                raise PlatformError('expired', status=401,
                                    code='login_expired')
            return {'choices': [{'message': {'role': 'assistant',
                                             'content': 'ok'}}]}

        with mock.patch.object(client, 'chat', new=fake_chat), \
                mock.patch.object(client, 'refresh_access', return_value={
                    'accessToken': 'at-new'}):
            result = asyncio.run(self.adapter.chat(
                'GLM-5.1', {'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(calls, ['at-1', 'at-new'])
        self.assertEqual(result.payload['choices'][0]['message']['content'],
                         'ok')
        self.assertEqual(store.read_account('dv_1')['accessToken'], 'at-new')

    def test_list_models_prefixes_ids(self) -> None:
        self._seed()

        async def fake_models(auth, *, proxy=None, timeout=None):
            self.assertEqual(auth['key'], 'at-1')
            return [{'id': 'GLM-5.1', 'name': 'GLM-5.1',
                     'context_length': 200000, 'max_tokens': 32000,
                     'modalities': ['text'], 'reasoning': False,
                     'tool_call': True}]

        with mock.patch.object(client, 'fetch_models', new=fake_models):
            models = asyncio.run(self.adapter.list_models(refresh=True))
        self.assertEqual(models[0]['id'], 'deveco/GLM-5.1')
        self.assertEqual(models[0]['context_window'], 200000)
        self.assertEqual(models[0]['platform'], 'deveco')

    def test_checkin_and_credits_unsupported(self) -> None:
        self._seed()
        with self.assertRaises(PlatformError) as caught:
            asyncio.run(self.adapter.checkin('dv_1'))
        self.assertEqual(caught.exception.code, 'checkin_unsupported')
        with self.assertRaises(PlatformError) as caught:
            asyncio.run(self.adapter.credits('dv_1'))
        self.assertEqual(caught.exception.code, 'credits_unsupported')

    def test_usage_reports_masked_access(self) -> None:
        self._seed(accessToken='at-123456789')
        out = asyncio.run(self.adapter.usage('dv_1'))
        self.assertFalse(out['entitlement']['quota_known'])
        self.assertNotIn('at-123456789', json.dumps(out, ensure_ascii=False))

    def test_registry_and_capabilities(self) -> None:
        registered = registry.get('deveco')
        self.assertIsInstance(registered, DevecoAdapter)
        self.assertEqual(registered.name, 'deveco')
        from server.platforms import settings
        caps = settings.capabilities('deveco')
        self.assertTrue(caps['catalog_ttl'])
        self.assertTrue(caps['catalog_timeout'])
        self.assertFalse(caps['credits_ttl'])
        self.assertFalse(caps['credits_timeout'])


# 本机 CLI 凭据的固定样本：KEK = 0x11 * 32，DEK = 0x22 * 32，jwt 是个两点的假串。
# `token.dek` / `token.enc` 由 node 的 crypto 按 CLI 同一格式（AES-256-GCM +
# 固定 IV）生成后原样钉在这里，测试不需要加密实现，也不会联网。
_KEK_BYTES = base64.b64decode(
    'ERERERERERERERERERERERERERERERERERERERERERE=')
_DEK_FILE = base64.b64decode(
    'ewogICJ2ZXJzaW9uIjogMSwKICAiYWxnb3JpdGhtIjogImFlcy0yNTYtZ2NtIiwKICAiY2lw'
    'aGVydGV4dCI6ICJaSkdpL3F3aDd1NGpLb3Y4alpOVW43MWtBYUdVemRpQmVpT1ByZGI2dExj'
    'PSIsCiAgIml2IjogIkFRRUJBUUVCQVFFQkFRRUIiLAogICJhdXRoVGFnIjogIkVnaTYxVkRN'
    'aS92VFU3dnFzRkRUZVE9PSIsCiAgInRpbWVTdGFtcCI6IDE3OTcwMDAwMDAwMDAsCiAgImtl'
    'a0lkIjogImtlay12MSIKfQ==')
_TOKEN_FILE = base64.b64decode(
    'ewogICJ2ZXJzaW9uIjogMSwKICAiYWxnb3JpdGhtIjogImFlcy0yNTYtZ2NtIiwKICAiY2lw'
    'aGVydGV4dCI6ICJFNmUzZVFqYWpOL21KQUU4RTVLbGZnQ3pLdFJBSzBJR25rUS9ETU9QdWI3'
    'c0RTMlQxRnpBd1Vkc1hxTWVkQnRhMTMwekdkR254SXEyZThLSEc3Vll0VjZWRThaYUV5UWRx'
    'Rk5NazF4dks1YTNRenlIcXdqSFJVa0JCS0E9IiwKICAiaXYiOiAiQWdJQ0FnSUNBZ0lDQWdJ'
    'QyIsCiAgImF1dGhUYWciOiAianhmdW0yTndPS0FEa0IzZkdnZnUrZz09IiwKICAidGltZVN0'
    'YW1wIjogMTc5NzAwMDAwMDAwMAp9')
_CLI_JWT = ('eyJhbGciOiJub25lIn0.'
            'eyJleHAiOjQwMDAwMDAwMDAsInVzZXJJZCI6InUxMjMiLCJuYW1lIjoiVGVzdCBVc2VyIn0.')


def _write_cli_store(root: Path, *, kek: bytes | None = _KEK_BYTES,
                     dek: bytes | None = _DEK_FILE,
                     token: bytes | None = _TOKEN_FILE,
                     config: Path | None = None,
                     keys: Path | None = None) -> tuple[Path, Path]:
    """在临时家目录里摆一份 CLI 凭据；`keys` 可由调用方指定（deveco-code 布局）。"""
    config = config or root / '.config' / 'deveco-cli'
    keys = keys or root / '.local' / 'share' / 'deveco-cli' / 'keys'
    config.mkdir(parents=True, exist_ok=True)
    keys.mkdir(parents=True, exist_ok=True)
    if dek is not None:
        (config / 'token.dek').write_bytes(dek)
    if token is not None:
        (config / 'token.enc').write_bytes(token)
    if kek is not None:
        (keys / 'kek-v1.bin').write_bytes(kek)
    return config, keys


class DevecoDesktopTest(unittest.TestCase):
    """从本机 deveco-cli 导入：只读解开 AES-256-GCM 的 `token.enc`。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        env = mock.patch.dict(os.environ, {
            'HOME': str(self.root),
            'USERPROFILE': str(self.root),
            'DEVECO_CLI_DATA_DIR': '',
            'DEVECO_CODE_AUTH_DIR': '',
            'DEVECO_CLI_AUTH_SOURCE': '',
        })
        env.start()
        self.addCleanup(env.stop)
        data = mock.patch.object(config, 'DATA_DIR', self.root / 'data')
        data.start()
        self.addCleanup(data.stop)

    def test_reads_jwt_from_local_cli(self) -> None:
        _write_cli_store(self.root)
        out = desktop.read_accounts()
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]['jwtToken'], _CLI_JWT)
        self.assertEqual(out[0]['source'], 'cli')
        self.assertNotIn('error', out[0])
        self.assertEqual(len(desktop.storage_paths()), 1)

    def test_missing_store_is_silently_skipped(self) -> None:
        self.assertEqual(desktop.read_accounts(), [])
        self.assertEqual(desktop.storage_paths(), [])

    def test_config_dir_env_override_keeps_kek_at_home(self) -> None:
        custom = self.root / 'custom-cli'
        _write_cli_store(self.root, config=custom)
        os.environ['DEVECO_CLI_DATA_DIR'] = str(custom)
        out = desktop.read_accounts()
        self.assertEqual([item.get('jwtToken') for item in out], [_CLI_JWT])

    def test_deveco_code_source_reads_keys_beside_config(self) -> None:
        auth_dir = self.root / 'deveco-code-auth'
        _write_cli_store(self.root, config=auth_dir, keys=auth_dir / 'keys')
        os.environ['DEVECO_CLI_AUTH_SOURCE'] = 'deveco-code'
        os.environ['DEVECO_CODE_AUTH_DIR'] = str(auth_dir)
        out = desktop.read_accounts()
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]['jwtToken'], _CLI_JWT)
        self.assertEqual(out[0]['source'], 'deveco-code')

    def test_wrong_kek_reports_error(self) -> None:
        _write_cli_store(self.root, kek=b'\x33' * 32)
        out = desktop.read_accounts()
        self.assertEqual(len(out), 1)
        self.assertNotIn('jwtToken', out[0])
        self.assertIn('解密失败', out[0]['error'])

    def test_unknown_kek_id_reports_error(self) -> None:
        _write_cli_store(self.root, dek=_DEK_FILE.replace(b'kek-v1', b'kek-v9'))
        out = desktop.read_accounts()
        self.assertEqual(len(out), 1)
        self.assertIn('kekId', out[0]['error'])

    def test_adapter_imports_from_desktop(self) -> None:
        _write_cli_store(self.root)
        with mock.patch.object(client, 'refresh_access_sync', return_value={
                'accessToken': 'at-desk', 'userId': 'u-desk',
                'name': 'Desk User'}):
            out = DevecoAdapter().import_from_desktop()
        self.assertEqual(len(out['imported']), 1)
        self.assertEqual(out['failed'], [])
        self.assertEqual(len(out['sources']), 1)
        raw = store.read_account(out['imported'][0]['uid'])
        self.assertEqual(raw['accessToken'], 'at-desk')
        self.assertEqual(raw['source'], 'desktop')
        self.assertEqual(raw['jwtToken'], _CLI_JWT)

    def test_adapter_reports_unreadable_store(self) -> None:
        _write_cli_store(self.root, kek=b'\x33' * 32)
        out = DevecoAdapter().import_from_desktop()
        self.assertEqual(out['imported'], [])
        self.assertEqual(len(out['failed']), 1)
        self.assertIn('解密失败', out['failed'][0]['error'])

    # ── 登录器「从本机读文件」：客户端只读文件，服务端解信封 ──
    def _bundle(self, **kwargs) -> list[dict[str, str]]:
        config, keys = _write_cli_store(self.root, **kwargs)
        files: list[dict[str, str]] = []
        for path in (config / 'token.enc', config / 'token.dek',
                     keys / 'kek-v1.bin'):
            files.append({'name': path.name,
                          'data': base64.b64encode(
                              path.read_bytes()).decode()})
        return files

    def test_decode_bundle_unwraps_uploaded_files(self) -> None:
        files = self._bundle()
        self.assertEqual(desktop.decode_bundle(files), _CLI_JWT)

    def test_decode_bundle_tries_every_candidate(self) -> None:
        """同名文件可以有多份（CLI 与插件各存一份）：错的在前也能解开。"""
        files = self._bundle()
        wrong_kek = {'name': 'kek-v1.bin',
                     'data': base64.b64encode(b'\x33' * 32).decode()}
        self.assertEqual(desktop.decode_bundle([wrong_kek] + files), _CLI_JWT)

    def test_decode_bundle_reports_missing_pieces(self) -> None:
        files = self._bundle()
        only_token = [item for item in files if item['name'] == 'token.enc']
        with self.assertRaises(ValueError) as caught:
            desktop.decode_bundle(only_token)
        self.assertIn('token.dek', str(caught.exception))
        with self.assertRaises(ValueError):
            desktop.decode_bundle([])

    def test_adapter_imports_from_uploaded_bundle(self) -> None:
        files = self._bundle()
        with mock.patch.object(client, 'refresh_access_sync', return_value={
                'accessToken': 'at-up', 'userId': 'u-up', 'name': 'Up User'}):
            out = DevecoAdapter().import_local_bundle(files)
        self.assertTrue(out['has_token'])
        raw = store.read_account(out['uid'])
        self.assertEqual(raw['accessToken'], 'at-up')
        self.assertEqual(raw['jwtToken'], _CLI_JWT)
        self.assertEqual(raw['source'], 'desktop')

    def test_local_import_spec_points_at_real_cli_layout(self) -> None:
        """清单是**用户电脑**上的路径：客户端只按它读，不该有服务端路径。"""
        entries = DevecoAdapter.local_import_spec()
        names = {item['name'] for item in entries}
        self.assertIn('token.enc', names)
        self.assertIn('token.dek', names)
        self.assertIn('kek-v1.bin', names)
        for item in entries:
            self.assertTrue(item['path'] or item.get('env'), item)
            # 路径必须是 `~` 模板：绝对路径会指向服务端那台机器。
            self.assertFalse(item['path'].startswith('/'), item)
            self.assertNotIn(':\\\\', item['path'])


class DevecoLoginTest(unittest.TestCase):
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

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db

    def test_login_url_contains_callback_port_and_secret(self) -> None:
        url = client.login_url(10101, 'secret-code')
        self.assertIn('/console/DevEcoIDE/apply?', url)
        self.assertIn('port=10101', url)
        # 与官方 CLI（deveco-cli）一致；IDE 插件才用 1008。
        self.assertIn('appid=1009', url)
        self.assertIn('code=secret-code', url)
        self.assertIn('/console/DevEcoCLI/loginSuccess', login._SUCCESS_PAGE)
        self.assertIn('/console/DevEcoCLI/loginFailed', login._FAILURE_PAGE)

    def test_parse_callback_url(self) -> None:
        params = login.parse_callback_url(
            'http://127.0.0.1:10101/?code=abc&tempToken=t1&siteId=1')
        self.assertEqual(params['code'], 'abc')
        self.assertEqual(params['tempToken'], 't1')
        self.assertEqual(params['siteId'], '1')
        params = login.parse_callback_url(
            '127.0.0.1:10101/callback?code=abc&tempToken=t1&siteId=1')
        self.assertEqual(params['tempToken'], 't1')
        params = login.parse_callback_url('code=abc&tempToken=t1&siteId=1')
        self.assertEqual(params['code'], 'abc')
        with self.assertRaises(PlatformError):
            login.parse_callback_url('https://evil.example/?code=abc')

    def test_user_info_envelope_is_unwrapped(self) -> None:
        info = client._user_info({'status': True,
                                  'userInfo': {'accessToken': 'at-1'}})
        self.assertEqual(info['accessToken'], 'at-1')
        with self.assertRaises(PlatformError) as caught:
            client._user_info({'status': False})
        self.assertEqual(caught.exception.status, 401)

    def _session(self, *, secret: str = 'sec', callback=None) -> str:
        login_id = 'login-1'
        now = time.time()
        login._sessions[login_id] = {
            'id': login_id, 'secret': secret, 'port': 10101,
            'state': 'pending', 'error': '', 'account': None,
            'callback': callback, 'server': None,
            'relay_key': 'relay-key', 'relay_cookies': [],
            'created': now, 'updated': now,
        }
        return login_id

    def test_poll_completes_callback(self) -> None:
        login_id = self._session(callback={
            'code': 'sec', 'tempToken': 'temp-1', 'siteId': '1'})
        with mock.patch.object(client, 'exchange_temp_token',
                               return_value='a.b.c'), \
                mock.patch.object(client, 'check_jwt_sync', return_value={
                    'accessToken': 'at-web',
                    'refreshToken': 'rt-web',
                    'nationalCode': 'CN',
                    'realName': True,
                    'userId': 'u-web', 'name': 'Web User'}):
            out = login.poll(login_id)
        self.assertEqual(out['status'], 'success')
        self.assertTrue(out['account']['has_token'])
        raw = store.read_account(out['account']['uid'])
        self.assertEqual(raw['accessToken'], 'at-web')
        self.assertEqual(raw['name'], 'Web User')
        self.assertEqual(raw['source'], 'web')
        self.assertEqual(raw['loginState'], '正常')

    def test_poll_reports_cancelled(self) -> None:
        for quit_value in ('true', 'quit', 'access_denied'):
            with self.subTest(quit=quit_value):
                login._sessions.clear()
                login_id = self._session(callback={
                    'code': 'sec', 'quit': quit_value, 'siteId': '1'})
                out = login.poll(login_id)
                self.assertEqual(out['status'], 'error')
                self.assertIn('取消', out['message'])

    def test_poll_requires_site_id_one(self) -> None:
        for params in (
                {'code': 'sec', 'tempToken': 'temp-1'},
                {'code': 'sec', 'tempToken': 'temp-1', 'siteId': '2'}):
            with self.subTest(params=params):
                with self.assertRaises(PlatformError) as caught:
                    login._finish({'callback': params})
                self.assertEqual(caught.exception.code, 'login_region')

    def test_poll_retries_real_name_with_refresh(self) -> None:
        login_id = self._session(callback={
            'code': 'sec', 'tempToken': 'temp-1', 'siteId': '1'})
        stale = {'accessToken': 'at-old', 'nationalCode': 'CN',
                 'realName': False, 'userId': 'u-web', 'name': 'Web User'}
        fresh = {'accessToken': 'at-new', 'nationalCode': 'CN',
                 'realName': True}
        with mock.patch.object(client, 'exchange_temp_token',
                               return_value='a.b.c') as exchange, \
                mock.patch.object(client, 'check_jwt_sync',
                                  return_value=stale), \
                mock.patch.object(client, 'refresh_access_sync',
                                  return_value=fresh) as refresh:
            out = login.poll(login_id)
        self.assertEqual(out['status'], 'success')
        exchange.assert_called_once()
        refresh.assert_called_once()
        raw = store.read_account(out['account']['uid'])
        self.assertEqual(raw['accessToken'], 'at-new')
        # refresh 响应没带 name / userId，合并后仍保留第一次响应的资料。
        self.assertEqual(raw['name'], 'Web User')
        self.assertEqual(raw['userId'], 'u-web')

    def test_poll_rejects_unverified_real_name(self) -> None:
        login_id = self._session(callback={
            'code': 'sec', 'tempToken': 'temp-1', 'siteId': '1'})
        stale = {'accessToken': 'at-old', 'nationalCode': 'CN',
                 'realName': False}
        with mock.patch.object(client, 'exchange_temp_token',
                               return_value='a.b.c'), \
                mock.patch.object(client, 'check_jwt_sync',
                                  return_value=stale), \
                mock.patch.object(client, 'refresh_access_sync',
                                  return_value=stale):
            out = login.poll(login_id)
        self.assertEqual(out['status'], 'error')
        self.assertIn('实名', out['message'])

    def test_poll_rejects_non_cn_account(self) -> None:
        login_id = self._session(callback={
            'code': 'sec', 'tempToken': 'temp-1', 'siteId': '1'})
        info = {'accessToken': 'at', 'nationalCode': 'HK', 'realName': True}
        with mock.patch.object(client, 'exchange_temp_token',
                               return_value='a.b.c'), \
                mock.patch.object(client, 'check_jwt_sync',
                                  return_value=info), \
                mock.patch.object(client, 'refresh_access_sync') as refresh:
            out = login.poll(login_id)
        self.assertEqual(out['status'], 'error')
        self.assertIn('CN', out['message'])
        refresh.assert_not_called()

    def test_poll_concurrent_requests_exchange_once(self) -> None:
        login_id = self._session(callback={
            'code': 'sec', 'tempToken': 'temp-1', 'siteId': '1'})
        started = threading.Event()
        release = threading.Event()
        calls: list[str] = []

        def fake_exchange(token: str) -> str:
            calls.append(token)
            started.set()
            release.wait(3)
            return 'a.b.c'

        results: list[dict] = []
        info = {'accessToken': 'at-web', 'nationalCode': 'CN',
                'realName': True, 'userId': 'u-web', 'name': 'Web User'}
        with mock.patch.object(client, 'exchange_temp_token',
                               side_effect=fake_exchange), \
                mock.patch.object(client, 'check_jwt_sync',
                                  return_value=info):
            first = threading.Thread(target=lambda: results.append(
                login.poll(login_id)))
            first.start()
            self.assertTrue(started.wait(2))
            # 第二个并发轮询不能再次兑换，也不能把 exchanging 覆盖成 error。
            second = login.poll(login_id)
            self.assertEqual(second['status'], 'exchanging')
            release.set()
            first.join(3)
            self.assertFalse(first.is_alive())
            final = login.poll(login_id)
        self.assertEqual(len(calls), 1)
        self.assertEqual(results[0]['status'], 'success')
        self.assertEqual(final['status'], 'success')

    def test_submit_callback_rejects_wrong_code(self) -> None:
        login_id = self._session()
        with self.assertRaises(PlatformError) as caught:
            login.submit_callback(
                login_id,
                'http://127.0.0.1:10101/?code=wrong&tempToken=t&siteId=1')
        self.assertEqual(caught.exception.code, 'callback_invalid')

    def test_cancel_removes_session(self) -> None:
        login_id = self._session()
        self.assertTrue(login.cancel(login_id))
        with self.assertRaises(PlatformError) as caught:
            login.poll(login_id)
        self.assertEqual(caught.exception.code, 'login_not_found')

    def _loopback_request(self, port: int, method: str, path: str,
                          form: dict[str, str] | None = None,
                          host: str | None = None) -> tuple[int, dict[str, str], str]:
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        body = urllib.parse.urlencode(form) if form is not None else None
        headers = {'Host': host or f'127.0.0.1:{port}'}
        if body is not None:
            headers['Content-Type'] = 'application/x-www-form-urlencoded'
        try:
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            raw = response.read().decode('utf-8', errors='replace')
            return response.status, dict(response.getheaders()), raw
        finally:
            conn.close()

    def test_loopback_accepts_post_form_and_enforces_callback_path(self) -> None:
        with mock.patch.object(C, 'CALLBACK_PORTS', (0,)):
            started = login.start()
        login_id = started['login_id']
        self.addCleanup(login.cancel, login_id)
        session = login._sessions[login_id]
        port = int(session['port'])
        secret = str(session['secret'])
        self.assertIn('/login/relay/', started['url'])
        self.assertIn('/entry?k=', started['url'])
        self.assertIn('/console/DevEcoIDE/apply?', started['direct_url'])

        status, _, _ = self._loopback_request(port, 'GET', '/other')
        self.assertEqual(status, 404)

        status, _, _ = self._loopback_request(
            port, 'POST', '/callback',
            {'code': 'wrong', 'tempToken': 't1', 'siteId': '1'})
        self.assertEqual(status, 400)
        self.assertIsNone(session.get('callback'))

        status, headers, _ = self._loopback_request(
            port, 'POST', '/callback',
            {'code': secret, 'tempToken': 't1', 'siteId': '1'})
        self.assertEqual(status, 302)
        self.assertEqual(headers.get('Location'), login._SUCCESS_PAGE)
        self.assertEqual(session['callback']['tempToken'], 't1')

        with mock.patch.object(client, 'exchange_temp_token',
                               return_value='a.b.c'), \
                mock.patch.object(client, 'check_jwt_sync', return_value={
                    'accessToken': 'at-web', 'nationalCode': 'CN',
                    'realName': True, 'userId': 'u-web', 'name': 'Web User'}):
            out = login.poll(login_id)
        self.assertEqual(out['status'], 'success')

    def test_loopback_cancel_redirects_to_failed_page(self) -> None:
        with mock.patch.object(C, 'CALLBACK_PORTS', (0,)):
            started = login.start()
        login_id = started['login_id']
        self.addCleanup(login.cancel, login_id)
        session = login._sessions[login_id]
        port = int(session['port'])
        status, headers, _ = self._loopback_request(
            port, 'POST', '/callback',
            {'code': str(session['secret']), 'quit': 'quit'})
        self.assertEqual(status, 302)
        self.assertEqual(headers.get('Location'), login._FAILURE_PAGE)
        out = login.poll(login_id)
        self.assertEqual(out['status'], 'error')
        self.assertIn('取消', out['message'])

    # ── 客户端托管回调：端口由登录器选，服务端不绑任何端口 ──
    def test_client_hosted_start_does_not_bind_a_port(self) -> None:
        started = login.start(callback_port=24717)
        login_id = started['login_id']
        self.addCleanup(login.cancel, login_id)
        self.assertTrue(started['client_hosted'])
        self.assertIsNone(login._sessions[login_id]['server'])
        # 授权页直接指向**用户本机**的端口：浏览器登录完成后 POST 到那里，
        # 不需要经面板中继改写华为页面。
        self.assertIn('port=24717', started['url'])
        self.assertIn('/console/DevEcoIDE/apply?', started['url'])
        self.assertEqual(started['callback_url'],
                         'http://127.0.0.1:24717/callback')
        self.assertEqual(started['callback_method'], 'POST')
        # 中继入口仍然给出来：登录器占不到端口时它就是兜底。
        self.assertIn('/login/relay/', started['relay_url'])

    def test_client_hosted_rejects_privileged_ports(self) -> None:
        for port in (0, 80, 1023, 70000):
            with self.subTest(port=port):
                with self.assertRaises(PlatformError) as caught:
                    login.start(callback_port=port)
                self.assertEqual(caught.exception.code, 'callback_port_invalid')

    def test_client_hosted_relay_entry_is_refused(self) -> None:
        """客户端托管时服务端没有监听：中继入口必须明确拒绝，而不是转给死端口。"""
        started = login.start(callback_port=24718)
        login_id = started['login_id']
        self.addCleanup(login.cancel, login_id)
        session = login._sessions[login_id]
        with mock.patch.object(relay, 'authorize_login', return_value=session):
            response = relay.entry(login_id, 'relay-key',
                                   mock.Mock(headers={}, url=None))
        self.assertEqual(response.status_code, 409)
        self.assertIn('登录器', response.body.decode('utf-8'))

    def test_client_hosted_submit_callback_completes(self) -> None:
        """登录器把浏览器 POST 过来的表单交回：`url?body` 一条路径就能解析。"""
        started = login.start(callback_port=24719)
        login_id = started['login_id']
        self.addCleanup(login.cancel, login_id)
        secret = str(login._sessions[login_id]['secret'])
        callback = (f'http://127.0.0.1:24719/callback?'
                    f'code={secret}&tempToken=t1&siteId=1')
        with mock.patch.object(client, 'exchange_temp_token',
                               return_value='a.b.c'), \
                mock.patch.object(client, 'check_jwt_sync', return_value={
                    'accessToken': 'at-web', 'nationalCode': 'CN',
                    'realName': True, 'userId': 'u-web', 'name': 'Web User'}):
            out = login.submit_callback(login_id, callback)
        self.assertEqual(out['status'], 'success')
        self.assertTrue(out['account']['has_token'])


class DevecoRelayTest(unittest.TestCase):
    """登录中继离线测试：改写规则、Cookie Jar、入口与回调链路。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._orig_db = config.DB_PATH
        self._orig_base = config.BASE_PATH
        config.DB_PATH = Path(self.tmp.name) / 'relay.db'
        db._conn = None
        db.connect()
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)
        base_patch = mock.patch.object(config, 'BASE_PATH', '')
        base_patch.start()
        self.addCleanup(base_patch.stop)
        login._sessions.clear()
        self.addCleanup(login._sessions.clear)

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db
        config.BASE_PATH = self._orig_base

    def _session(self, *, login_id: str = 'login-1', secret: str = 'sec',
                 port: int = 10101, relay_key: str = 'relay-key') -> str:
        now = time.time()
        login._sessions[login_id] = {
            'id': login_id, 'secret': secret, 'port': port,
            'state': 'pending', 'error': '', 'account': None,
            'callback': None, 'server': None,
            'relay_key': relay_key, 'relay_cookies': [],
            'created': now, 'updated': now,
        }
        return login_id

    def _app_client(self) -> TestClient:
        from server.routers import platforms as platforms_router
        app = FastAPI()
        app.include_router(platforms_router.relay_router)
        return TestClient(app)

    def test_rewrite_url_and_html(self) -> None:
        self.assertEqual(
            relay.rewrite_url(
                'https://id1.cloud.huawei.com/CAS/portal/loginAuth.html?a=1'),
            '/CAS/portal/loginAuth.html?a=1')
        self.assertEqual(relay.rewrite_url('/already/relative'),
                         '/already/relative')
        self.assertEqual(
            relay.rewrite_url('https://cn.devecostudio.huawei.com/console/x',
                              '/token-farm'),
            '/token-farm/console/x')
        html = (
            '<a href="https://cn.devecostudio.huawei.com/console/x">x</a>'
            '<script src="/a.js" integrity="sha384-abc"></script>'
            '<meta http-equiv="Content-Security-Policy" content="default-src \'self\'">')
        out = relay.rewrite_html(html)
        self.assertNotIn('cn.devecostudio.huawei.com', out)
        self.assertNotIn('integrity', out)
        self.assertNotIn('Content-Security-Policy', out)
        self.assertIn('href="/console/x"', out)
        self.assertEqual(
            relay.rewrite_url(
                'https://cn.devecostudio.huawei.com/console/DevEcoCLI/loginSuccess'),
            '/console/DevEcoCLI/loginSuccess')

    def test_rewrite_js_and_localhost_callback(self) -> None:
        js = (r'location.replace("http://localhost:10101/callback?x=1"); '
              r'location.replace("https://127.0.0.1:10102/callback"); '
              r'fetch("https:\/\/id1.cloud.huawei.com\/CAS\/a")')
        out = relay.rewrite_text_body(js, 'https://relay.example')
        self.assertIn('https://relay.example/cb/10101/callback', out)
        self.assertIn('https://relay.example/cb/10102/callback', out)
        self.assertNotIn('localhost:10101', out)
        self.assertNotIn('127.0.0.1:10102', out)
        self.assertNotIn('id1.cloud.huawei.com', out)
        out = relay.rewrite_text_body(js, 'https://relay.example', '/tf')
        self.assertIn('https://relay.example/tf/cb/10101/callback', out)
        self.assertIn('https://relay.example/tf', out)

    def test_cookie_jar_domain_path_and_delete(self) -> None:
        session: dict = {'relay_cookies': []}
        relay.update_jar(session, 'id1.cloud.huawei.com', [
            'A=1; Domain=.huawei.com; Path=/; Secure; HttpOnly',
            'B=2; Path=/x',
            'C=3; Path=/; Max-Age=3600',
        ])
        cookies = session['relay_cookies']
        header = relay._jar_header(cookies, 'id1.cloud.huawei.com', '/a')
        self.assertIn('A=1', header)
        self.assertIn('C=3', header)
        self.assertNotIn('B=2', header)
        header_x = relay._jar_header(cookies, 'id1.cloud.huawei.com', '/x/y')
        self.assertIn('B=2', header_x)
        self.assertEqual(
            relay._jar_header(cookies, 'evil.example', '/'), '')
        relay.update_jar(session, 'id1.cloud.huawei.com', [
            'A=; Domain=.huawei.com; Path=/; Max-Age=0'])
        names = [c['name'] for c in session['relay_cookies']]
        self.assertNotIn('A', names)
        self.assertIn('B', names)

    def test_route_for_prefixes(self) -> None:
        self.assertEqual(relay.route_for('/console/x'),
                         'https://cn.devecostudio.huawei.com')
        self.assertEqual(relay.route_for('/oauth2/v3/loginCallback'),
                         'https://oauth-login1.cloud.huawei.com')
        self.assertEqual(relay.route_for('/oauth2/authorize'),
                         'https://oauth-login.cloud.huawei.com')
        self.assertEqual(relay.route_for('/CAS/login'), 'https://id1.cloud.huawei.com')
        self.assertEqual(relay.route_for('/static_html/authorize-frontend-js/js-index.html'),
                         'https://oauth-login.cloud.huawei.com')
        self.assertEqual(relay.route_for('/static_rss_js/js/app.js'),
                         'https://oauth-login.cloud.huawei.com')
        self.assertEqual(relay.route_for('/ui/reportData'),
                         'https://oauth-login.cloud.huawei.com')
        self.assertEqual(relay.route_for('/unknown'), '')

    def test_entry_redirect_sets_relay_cookie(self) -> None:
        login_id = self._session(secret='sec-1')
        client = self._app_client()
        bad = client.get(
            f'/api/platforms/deveco/login/relay/{login_id}/entry?k=wrong',
            follow_redirects=False)
        self.assertEqual(bad.status_code, 403)
        non_ascii = client.get(
            f'/api/platforms/deveco/login/relay/{login_id}/entry',
            params={'k': '口令'}, follow_redirects=False)
        self.assertEqual(non_ascii.status_code, 403)
        ok = client.get(
            f'/api/platforms/deveco/login/relay/{login_id}/entry?k=relay-key',
            follow_redirects=False)
        self.assertEqual(ok.status_code, 307)
        location = ok.headers['location']
        self.assertIn('/authrouter/forward?redirect_url=', location)
        self.assertIn(
            urllib.parse.quote(relay.apply_url(10101, 'sec-1'), safe=''),
            location)
        self.assertEqual(ok.cookies.get(relay.RELAY_COOKIE),
                         f'{login_id}:relay-key')

    def test_entry_and_finish_with_base_path(self) -> None:
        login_id = self._session(secret='sec-1')
        with mock.patch.object(config, 'BASE_PATH', '/tf'):
            client = self._app_client()
            ok = client.get(
                f'/api/platforms/deveco/login/relay/{login_id}/entry?k=relay-key',
                follow_redirects=False)
            finish = client.get(
                '/api/platforms/deveco/login/relay/not-a-session/finish',
                follow_redirects=False)
        self.assertEqual(ok.status_code, 307)
        self.assertTrue(ok.headers['location'].startswith(
            '/tf/authrouter/forward?redirect_url='))
        self.assertEqual(finish.status_code, 404)

    def test_finish_page_escapes_script_context(self) -> None:
        # login_id 会进入 JS 字符串；必须用 JSON 编码，避免引号闭合造成注入。
        login_id = 'evil";alert(1)//'
        page = relay._finish_page_html(login_id=login_id)
        self.assertIn(f'const loginId={json.dumps(login_id)};', page)
        self.assertNotIn('const loginId="evil";', page)

    def test_proxy_rewrites_source_headers_and_cookies(self) -> None:
        login_id = self._session()
        calls: list[tuple] = []

        class FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def request(self, method, url, headers=None, content=None):
                calls.append((method, url, dict(headers or {}), content))
                if len(calls) == 1:
                    return httpx.Response(
                        200,
                        headers=[
                            ('Content-Type', 'text/html; charset=utf-8'),
                            ('Set-Cookie', 'SID=abc; Domain=.huawei.com; Path=/'),
                            ('Content-Security-Policy', "default-src 'self'"),
                            ('X-Upstream', '1'),
                        ],
                        content=b'<script src="/a.js" integrity="x"></script>'
                                b'<script>location.href='
                                b'"http://localhost:10101/callback"</script>')
                return httpx.Response(
                    302, headers=[('Location', 'https://id1.cloud.huawei.com/CAS/x')],
                    content=b'')

        def fake_http_client(*args, **kwargs):
            return FakeClient()

        client = self._app_client()
        cookie = f'{relay.RELAY_COOKIE}={login_id}:relay-key'
        with mock.patch.object(relay.config, 'http_client', fake_http_client):
            first = client.get(
                '/authrouter/forward?redirect_url=https%3A%2F%2Fexample',
                headers={'Cookie': cookie,
                         'Referer': 'http://testserver/authrouter/forward?x=1',
                         'Origin': 'http://testserver'},
                follow_redirects=False)
            second = client.get(
                '/CAS/x',
                headers={'Cookie': cookie},
                follow_redirects=False)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(calls[0][0], 'GET')
        self.assertEqual(
            calls[0][1],
            'https://cn.devecostudio.huawei.com/authrouter/forward'
            '?redirect_url=https%3A%2F%2Fexample')
        self.assertEqual(calls[0][2]['Host'], 'cn.devecostudio.huawei.com')
        self.assertEqual(calls[0][2]['Referer'],
                         'https://cn.devecostudio.huawei.com/authrouter/forward?x=1')
        self.assertEqual(calls[0][2]['Origin'], 'https://cn.devecostudio.huawei.com')
        body = first.text
        self.assertIn('src="/a.js"', body)
        self.assertNotIn('integrity', body)
        self.assertIn('http://testserver/cb/10101/callback', body)
        self.assertIn('unsafe-eval', first.headers['content-security-policy'])
        self.assertIn('https:', first.headers['content-security-policy'])
        self.assertIn("frame-ancestors 'self'", first.headers['content-security-policy'])
        self.assertEqual(first.headers['x-frame-options'], 'SAMEORIGIN')
        self.assertNotIn('set-cookie', first.headers)
        self.assertEqual(first.headers['x-upstream'], '1')
        self.assertEqual(second.status_code, 302)
        self.assertEqual(second.headers['location'], '/CAS/x')
        self.assertEqual(calls[1][2]['Cookie'], 'SID=abc')

    def test_proxy_rejects_unauthenticated_request(self) -> None:
        client = self._app_client()
        response = client.get('/authrouter/forward', follow_redirects=False)
        self.assertEqual(response.status_code, 403)

    def test_relay_callback_forwards_to_loopback(self) -> None:
        with mock.patch.object(C, 'CALLBACK_PORTS', (0,)):
            started = login.start()
        login_id = started['login_id']
        self.addCleanup(login.cancel, login_id)
        session = login._sessions[login_id]
        port = int(session['port'])
        api = self._app_client()
        cookie = f'{relay.RELAY_COOKIE}={login_id}:{session["relay_key"]}'
        denied = api.post(
            f'/cb/{port}/callback',
            data={'code': session['secret'], 'tempToken': 't', 'siteId': '1'},
            follow_redirects=False)
        self.assertEqual(denied.status_code, 403)
        accepted = api.post(
            f'/cb/{port}/callback',
            data={'code': session['secret'], 'tempToken': 't1', 'siteId': '1'},
            headers={'Cookie': cookie},
            follow_redirects=False)
        self.assertEqual(accepted.status_code, 303)
        self.assertIn('/finish', accepted.headers['location'])
        self.assertEqual(session['callback']['tempToken'], 't1')
        finish = api.get(accepted.headers['location'])
        self.assertEqual(finish.status_code, 200)
        self.assertIn('DevEco Code', finish.text)
        self.assertIn(login_id, finish.text)
        with mock.patch.object(client, 'exchange_temp_token',
                               return_value='a.b.c'), \
                mock.patch.object(client, 'check_jwt_sync', return_value={
                    'accessToken': 'at-web', 'nationalCode': 'CN',
                    'realName': True, 'userId': 'u-web', 'name': 'Web User'}):
            out = login.poll(login_id)
        self.assertEqual(out['status'], 'success')

    def test_relay_callback_rejects_wrong_port(self) -> None:
        login_id = self._session(port=10101)
        client = self._app_client()
        cookie = f'{relay.RELAY_COOKIE}={login_id}:relay-key'
        response = client.post(
            '/cb/10102/callback',
            data={'code': 'sec', 'tempToken': 't', 'siteId': '1'},
            headers={'Cookie': cookie},
            follow_redirects=False)
        self.assertEqual(response.status_code, 404)
