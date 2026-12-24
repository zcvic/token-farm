"""Discovery（Intern TokenPlan）平台：账号存储、目录、错误映射与适配器策略。

全部离线：探针 / 对话都替换成假客户端。这里钉住三件容易回归的事：

  · 凭证是 API Key，没有 refresh token——`refresh_account` 只是探活；
  · `429 quota_exceeded` 必须按 **402** 上报（额度耗尽），否则适配器会按
    「限流几十秒」处理，等于每分钟重打一次已经耗尽的账号；
  · 空模型名补 `auto`，其余原样透传（不做参考实现的 `force-model` 静默改写）。
"""
from __future__ import annotations

import asyncio
import base64
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx

from server import config, db
from server.platforms import settings as runtime_settings
from server.platforms.base import PlatformError
from server.platforms.discovery import catalog, client, constants as C, store
from server.platforms.discovery.adapter import DiscoveryAdapter, _scan_sse

_KEY = 'dc-key-abcdefghijklmnop'


class DiscoveryStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)

    def test_derive_uid_is_stable(self) -> None:
        first = store.derive_uid(_KEY)
        self.assertTrue(first.startswith('dc_'))
        self.assertEqual(first, store.derive_uid(f'  Bearer {_KEY}  '))
        self.assertNotEqual(first, store.derive_uid('other-key'))

    def test_derive_uid_requires_key(self) -> None:
        with self.assertRaises(ValueError):
            store.derive_uid('   ')

    def test_public_account_hides_key(self) -> None:
        saved = store.save_account({'uid': 'dc_1', 'apiKey': _KEY})
        public = store.public_account(saved)
        dumped = json.dumps(public, ensure_ascii=False)
        self.assertNotIn(_KEY, dumped)
        self.assertTrue(public['has_token'])
        self.assertFalse(public['has_refresh_token'])
        self.assertEqual(public['realm'], 'cn')
        self.assertTrue(public['token_preview'].endswith(_KEY[-4:]))

    def test_safe_id_rejects_traversal(self) -> None:
        for bad in ('../x', 'a/b', 'a\\b', '', 'x' * 200):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    store.safe_id(bad)

    def test_weight_and_cooling_mutations(self) -> None:
        store.save_account({'uid': 'dc_1', 'apiKey': _KEY})
        store.set_weight('dc_1', 2.5)
        self.assertEqual(store.read_account('dc_1')['weight'], 2.5)
        store.set_cooling('dc_1', time.time() + 60, 'test')
        self.assertTrue(store.is_cooling(store.read_account('dc_1')))
        store.clear_cooling('dc_1')
        self.assertFalse(store.is_cooling(store.read_account('dc_1')))


class DiscoveryCatalogTest(unittest.TestCase):
    def test_normalize_keeps_order_and_dedupes(self) -> None:
        models = catalog.normalize([
            {'id': 'auto', 'name': 'Auto', 'reasoning': True},
            {'id': 'AUTO'},
            {'id': '', 'name': 'bad'},
            'not-a-dict',
            {'model': 'deepseek-v3', 'context_length': 64000},
        ])
        self.assertEqual([m['id'] for m in models], ['auto', 'deepseek-v3'])
        self.assertTrue(models[0]['reasoning'])
        self.assertEqual(models[1]['context_length'], 64000)

    def test_default_catalog_has_auto(self) -> None:
        ids = {m['id'] for m in catalog.default_models()}
        self.assertIn('auto', ids)
        self.assertTrue(all(m['type'] == 'chat' for m in catalog.default_models()))

    def test_default_catalog_matches_public_snapshot(self) -> None:
        """2026-12-16 的公开目录快照：在售对话模型都应在兜底里。"""
        models = {m['id']: m for m in catalog.default_models()}
        deepseek = models['deepseek-v4.1-flash-1017']
        self.assertEqual(deepseek['context_length'], 1_048_576)
        self.assertEqual(deepseek['modalities'], ['text', 'image'])
        self.assertTrue(deepseek['reasoning'])
        for model_id in ('Atria-Dawn', 'Sage-A1.5', 'glm-5.3',
                         'kimi-k3.1-pro', 'qwen3.8-27b'):
            self.assertIn(model_id, models)
        # 只支持 systemone 的决策模型不能混进对话目录。
        self.assertNotIn('intern-decision-4b', models)

    def test_merge_meta_enriches_without_changing_membership(self) -> None:
        primary = [{'id': 'deepseek-v4.1-flash-1017',
                    'name': 'deepseek-v4.1-flash-1017',
                    'context_length': 0, 'modalities': ['text'],
                    'reasoning': False, 'type': 'chat'}]
        extra = [{'id': 'DEEPSEEK-V4.1-FLASH-1017',
                  'name': 'DeepSeek-V4.1-Flash-1017',
                  'context_length': 1048576,
                  'modalities': ['text', 'image'], 'reasoning': True},
                 {'id': 'only-in-public', 'name': 'Only', 'context_length': 1}]
        merged = catalog.merge_meta(primary, extra)
        self.assertEqual([m['id'] for m in merged],
                         ['deepseek-v4.1-flash-1017'])
        self.assertEqual(merged[0]['name'], 'DeepSeek-V4.1-Flash-1017')
        self.assertEqual(merged[0]['context_length'], 1048576)
        self.assertEqual(merged[0]['modalities'], ['text', 'image'])
        self.assertTrue(merged[0]['reasoning'])
        self.assertEqual(catalog.merge_meta([], extra), [])


class DiscoveryClientErrorTest(unittest.TestCase):
    """错误映射：额度耗尽与限流不能混成同一个状态码。"""

    @staticmethod
    def _error(status: int, payload: object, headers: dict | None = None):
        response = httpx.Response(status, json=payload, headers=headers or {})
        return client._response_error(response, json.dumps(payload), payload)

    def test_quota_exceeded_is_402(self) -> None:
        exc = self._error(429, {'error': {'code': C.CODE_QUOTA,
                                          'message': 'quota used up'}})
        self.assertEqual(exc.status, 402)
        self.assertEqual(exc.code, 'quota_exceeded')

    def test_plain_rate_limit_stays_429(self) -> None:
        exc = self._error(429, {'error': {'code': C.CODE_RATE,
                                          'message': 'slow down'}},
                          {'retry-after': '7'})
        self.assertEqual(exc.status, 429)
        self.assertEqual(exc.retry_after, 7)

    def test_invalid_key_is_401(self) -> None:
        exc = self._error(401, {'error': {'code': C.CODE_INVALID_KEY,
                                          'message': 'bad key'}})
        self.assertEqual(exc.status, 401)
        self.assertEqual(exc.code, 'login_expired')

    def test_cluster_tpm_429_is_not_a_per_key_rate_limit(self) -> None:
        # 上游的账户级上限：换 Key 逃不掉，适配器要靠这个码区分。
        exc = self._error(429, {'error': {
                              'code': 'upstream_request_rejected',
                              'message': 'Cluster TPM rate limit exceeded.'}},
                          {'retry-after': '5'})
        self.assertEqual(exc.status, 429)
        self.assertEqual(exc.code, 'cluster_rate_limited')
        self.assertEqual(exc.retry_after, 5)

    def test_model_disabled_surfaces_suggested_model(self) -> None:
        exc = self._error(404, {'error': {
                              'code': 'model_disabled',
                              'message': "Model 'old' was disabled",
                              'suggested_model': 'new'}})
        self.assertEqual(exc.status, 404)
        self.assertEqual(exc.code, 'model_disabled')
        self.assertIn("Model 'old' was disabled", exc.message)
        self.assertIn('new', exc.message)

    def test_parse_models_rejects_wrong_shape(self) -> None:
        self.assertEqual(client.parse_models({}), [])
        self.assertEqual(client.parse_models({'data': 'x'}), [])

    def test_parse_public_models_maps_meta_and_drops_non_chat(self) -> None:
        payload = {'code': 0, 'data': {'page': 1, 'page_size': 30, 'total': 2,
                   'models': [
                       {'id': 'deepseek-v4.1-flash-1017',
                        'display_name': 'DeepSeek-V4.1-Flash-1017',
                        'input_types': ['text', 'image'],
                        'context_length': 1048576,
                        'capabilities_en': ['Tool calling', 'Reasoning'],
                        'supported_protocols': ['openai_chat',
                                                'anthropic_messages']},
                       {'id': 'intern-decision-4b',
                        'display_name': '决策-4B', 'input_types': ['text'],
                        'context_length': 8192,
                        'capabilities_en': ['结构化输出'],
                        'supported_protocols': ['systemone']},
                   ]}}
        models = client.parse_public_models(payload)
        self.assertEqual([m['id'] for m in models],
                         ['deepseek-v4.1-flash-1017'])
        self.assertEqual(models[0]['name'], 'DeepSeek-V4.1-Flash-1017')
        self.assertEqual(models[0]['context_length'], 1048576)
        self.assertEqual(models[0]['modalities'], ['text', 'image'])
        self.assertTrue(models[0]['reasoning'])
        # 直接传 `data`（适配器从信封里取出后）也应能解析。
        self.assertEqual(len(client.parse_public_models(payload['data'])), 1)

    def test_parse_public_models_scientific_reasoning_is_not_reasoning(self):
        payload = {'models': [{'id': 'Atria-Dawn', 'input_types': ['text'],
                               'context_length': 524288,
                               'capabilities_en': ['Scientific reasoning'],
                               'supported_protocols': ['openai_chat']}]}
        model = client.parse_public_models(payload)[0]
        self.assertFalse(model['reasoning'])
        self.assertEqual(model['modalities'], ['text'])

    def test_error_body_html_is_stripped(self) -> None:
        """错误页 HTML 不再整段塞进错误消息（plugins#2342 / #2423）。"""
        response = httpx.Response(
            502, text='<html><head><title>502 Bad Gateway</title></head>'
                      '<body><h1>502 Bad Gateway</h1><p>nginx</p></body></html>')
        exc = client._response_error(response, response.text, None)
        self.assertIn('502 Bad Gateway', exc.message)
        self.assertNotIn('<', exc.message)
        self.assertNotIn('title', exc.message)

    def test_error_body_masks_token_shapes(self) -> None:
        jwt = 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJl'
        exc = self._error(500, {'message': f'rejected token {jwt}',
                                'error': {'code': 'internal'}})
        self.assertNotIn(jwt, exc.message)
        self.assertIn('***', exc.message)

    def test_error_body_masks_explicit_secret(self) -> None:
        response = httpx.Response(
            500, json={'message': 'bad session abcdef0123456789'})
        exc = client._response_error(
            response, response.text, {'message': 'bad session abcdef0123456789'},
            secrets=('abcdef0123456789',))
        self.assertNotIn('abcdef0123456789', exc.message)
        self.assertIn('***', exc.message)

    def test_jwt_exp_and_token_fresh(self) -> None:
        def _jwt(payload: dict) -> str:
            body = base64.urlsafe_b64encode(
                json.dumps(payload).encode('utf-8')).decode('ascii').rstrip('=')
            return f'eyJhbGciOiJIUzI1NiJ9.{body}.sig'

        expired = _jwt({'exp': 1_700_000_000})
        future = _jwt({'exp': 4_000_000_000})
        self.assertEqual(client.jwt_exp(expired), 1_700_000_000.0)
        self.assertFalse(client.token_fresh(expired, now=1_700_000_000))
        self.assertTrue(client.token_fresh(future, now=1_700_000_000))
        # 非 JWT / 形状异常 / 无 exp 都按「未知 → 可用」交给上游 401。
        for token in ('uaa-opaque', 'a.b', 'a.!!!.c',
                      _jwt({'sub': 'x'}), _jwt({'exp': True})):
            self.assertTrue(client.token_fresh(token, now=1_700_000_000),
                            token)


class DiscoveryAdapterTest(unittest.TestCase):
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
        # 目录测试绝不出网：公开目录默认返回空表，需要时逐条覆盖。
        public = mock.patch.object(client, 'fetch_public_models',
                                   new=self._no_public_models)
        public.start()
        self.addCleanup(public.stop)
        self.adapter = DiscoveryAdapter()

    @staticmethod
    async def _no_public_models(**kwargs):
        return []

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db

    def _seed(self, **overrides) -> dict:
        uid = str(overrides.pop('uid', 'dc_1'))
        data = {'uid': uid, 'apiKey': overrides.pop('apiKey', _KEY)}
        data.update(overrides)
        store.save_account(data)
        return data

    # ── 导入 ──────────────────────────────────────────────
    def test_import_account_derives_uid_and_hides_key(self) -> None:
        public = self.adapter.import_account({'api_key': f'Bearer {_KEY}'})
        self.assertTrue(public['uid'].startswith('dc_'))
        self.assertTrue(public['has_token'])
        self.assertEqual(store.read_account(public['uid'])['apiKey'], _KEY)

    def test_import_requires_key(self) -> None:
        with self.assertRaises(PlatformError):
            self.adapter.import_account({'nickname': 'x'})

    # ── 探活 ──────────────────────────────────────────────
    def test_refresh_account_records_probe_state(self) -> None:
        self._seed()

        async def fake_probe(api_key, **kwargs):
            return {'state': 'ok', 'message': '', 'models': [{'id': 'auto'}]}

        with mock.patch.object(client, 'probe', new=fake_probe):
            public = asyncio.run(self.adapter.refresh_account('dc_1'))
        self.assertEqual(public['quota']['state'], 'ok')
        self.assertEqual(public['login_state'], '正常')

    def test_refresh_account_raises_401_when_key_invalid(self) -> None:
        self._seed()

        async def fake_probe(api_key, **kwargs):
            return {'state': 'invalid', 'message': 'Key 无效', 'models': []}

        with mock.patch.object(client, 'probe', new=fake_probe):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter.refresh_account('dc_1'))
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(store.read_account('dc_1')['loginState'], '登录已失效')

    # ── 模型目录 ──────────────────────────────────────────
    def test_list_models_adds_prefix_and_falls_back(self) -> None:
        models = asyncio.run(self.adapter.list_models())
        ids = {m['id'] for m in models}
        self.assertIn('discovery/auto', ids)
        self.assertTrue(all(m['realm'] == 'cn' for m in models))
        self.assertIn('discovery/auto', self.adapter.cached_model_ids())

    def test_live_catalog_uses_any_key(self) -> None:
        self._seed()

        async def fake_models(api_key, **kwargs):
            return [{'id': 'glm-4', 'name': 'GLM-4'}]

        with mock.patch.object(client, 'fetch_models', new=fake_models):
            models = asyncio.run(self.adapter.list_models(refresh=True))
        self.assertEqual([m['model_name'] for m in models], ['glm-4'])

    def test_live_catalog_enriches_with_public_meta(self) -> None:
        self._seed()

        async def fake_models(api_key, **kwargs):
            return [{'id': 'deepseek-v4.1-flash-1017'}]

        async def fake_public(**kwargs):
            return [{'id': 'deepseek-v4.1-flash-1017',
                     'name': 'DeepSeek-V4.1-Flash-1017',
                     'context_length': 1048576,
                     'modalities': ['text', 'image'],
                     'reasoning': True, 'type': 'chat'}]

        with mock.patch.object(client, 'fetch_models', new=fake_models), \
                mock.patch.object(client, 'fetch_public_models',
                                  new=fake_public):
            models = asyncio.run(self.adapter.list_models(refresh=True))
        self.assertEqual(len(models), 1)
        model = models[0]
        self.assertEqual(model['id'], 'discovery/deepseek-v4.1-flash-1017')
        self.assertEqual(model['name'], 'DeepSeek-V4.1-Flash-1017')
        self.assertEqual(model['context_window'], 1048576)
        self.assertTrue(model['attachment'])
        self.assertTrue(model['supports_reasoning'])

    def test_public_catalog_is_used_without_any_key(self) -> None:
        async def fake_public(**kwargs):
            return [{'id': 'glm-5.3', 'name': 'GLM-5.3',
                     'context_length': 1048576, 'modalities': ['text'],
                     'reasoning': True, 'type': 'chat'}]

        with mock.patch.object(client, 'fetch_public_models',
                               new=fake_public):
            models = asyncio.run(self.adapter.list_models(refresh=True))
        self.assertEqual([m['id'] for m in models], ['discovery/glm-5.3'])
        self.assertEqual(models[0]['context_window'], 1048576)

    # ── 选号 ──────────────────────────────────────────────
    def test_candidates_skip_disabled_and_cooling(self) -> None:
        self._seed(uid='dc_1')
        self._seed(uid='dc_2', disabled=True)
        self._seed(uid='dc_3', coolingUntil=time.time() + 600)
        ids = [a['uid'] for a in self.adapter._candidates()]
        self.assertEqual(ids, ['dc_1'])

    def test_weights_rotate_first_choice(self) -> None:
        self._seed(uid='dc_1', weight=1)
        self._seed(uid='dc_2', weight=1)
        firsts = [self.adapter._candidates()[0]['uid'] for _ in range(4)]
        self.assertEqual(sorted(firsts), ['dc_1', 'dc_1', 'dc_2', 'dc_2'])

    # ── 对话 ──────────────────────────────────────────────
    def test_chat_nonstream_passes_body_through(self) -> None:
        self._seed()
        seen: dict = {}

        async def fake_chat(api_key, body, **kwargs):
            seen.update({'key': api_key, 'body': body})
            return {'choices': [{'message': {'content': 'ok'}}],
                    'usage': {'prompt_tokens': 1, 'completion_tokens': 2}}

        with mock.patch.object(client, 'chat', new=fake_chat):
            result = asyncio.run(self.adapter.chat('glm-4', {
                'messages': [{'role': 'user', 'content': 'hi'}],
                'max_tokens': 4096,
            }))
        self.assertEqual(seen['key'], _KEY)
        self.assertEqual(seen['body']['model'], 'glm-4')
        # 不做 force-model：客户端写的 max_tokens 与模型名都原样保留。
        self.assertEqual(seen['body']['max_tokens'], 4096)
        self.assertEqual(result.model, 'discovery/glm-4')
        self.assertEqual(result.realm, 'cn')

    def test_empty_model_falls_back_to_auto(self) -> None:
        self._seed()
        seen: dict = {}

        async def fake_chat(api_key, body, **kwargs):
            seen.update(body)
            return {'choices': []}

        with mock.patch.object(client, 'chat', new=fake_chat):
            asyncio.run(self.adapter.chat('', {'messages': []}))
        self.assertEqual(seen['model'], C.DEFAULT_MODEL)

    def test_quota_error_cools_the_account(self) -> None:
        self._seed()

        async def fake_chat(api_key, body, **kwargs):
            raise PlatformError('额度耗尽', status=402, code='quota_exceeded')

        with mock.patch.object(client, 'chat', new=fake_chat):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter.chat('glm-4', {'messages': []}))
        self.assertEqual(ctx.exception.status, 402)
        raw = store.read_account('dc_1')
        self.assertGreater(raw.get('coolingUntil') or 0, time.time())
        self.assertIn('402', raw.get('coolingReason') or '')

    def test_transport_error_is_not_charged_to_the_key(self) -> None:
        self._seed()
        # 即使运维把 5xx 冷却打开，链路失败也不该冻号。
        with mock.patch.object(runtime_settings, 'cooldown_5xx',
                               return_value=60):
            exc = PlatformError('连接 Discovery 失败：timeout', status=502,
                                code='network_error')
            self.assertFalse(self.adapter._cool_down('dc_1', exc))
        self.assertIsNone(store.read_account('dc_1').get('coolingUntil'))

    def test_cluster_rate_limit_is_not_charged_to_the_key(self) -> None:
        self._seed()
        with mock.patch.object(runtime_settings, 'cooldown_429',
                               return_value=60):
            exc = PlatformError('Cluster TPM rate limit exceeded.',
                                status=429, code='cluster_rate_limited',
                                retry_after=5)
            self.assertFalse(self.adapter._cool_down('dc_1', exc))
        self.assertIsNone(store.read_account('dc_1').get('coolingUntil'))

    def test_transport_error_rotates_to_next_account(self) -> None:
        self._seed(uid='dc_1', apiKey='key-one', weight=10)
        self._seed(uid='dc_2', apiKey='key-two', weight=1)
        calls: list[str] = []

        async def fake_chat(api_key, body, **kwargs):
            calls.append(api_key)
            if api_key == 'key-one':
                raise PlatformError('连接 Discovery 失败：timeout', status=502,
                                    code='network_error')
            return {'choices': [{'message': {'content': 'ok'}}]}

        with mock.patch.object(client, 'chat', new=fake_chat):
            result = asyncio.run(self.adapter.chat('glm-4', {'messages': []}))
        self.assertEqual(calls, ['key-one', 'key-two'])
        self.assertEqual(result.payload['choices'][0]['message']['content'],
                         'ok')
        self.assertIsNone(store.read_account('dc_1').get('coolingUntil'))

    def test_cluster_tpm_waits_out_the_window_then_retries_same_account(
            self) -> None:
        self._seed(uid='dc_1', apiKey='key-one', weight=10)
        self._seed(uid='dc_2', apiKey='key-two', weight=1)
        calls: list[str] = []

        async def fake_chat(api_key, body, **kwargs):
            calls.append(api_key)
            if len(calls) == 1:
                raise PlatformError('Cluster TPM rate limit exceeded.',
                                    status=429, code='cluster_rate_limited',
                                    retry_after=7)
            return {'choices': [{'message': {'content': 'ok'}}]}

        slept: list[float] = []

        async def fake_sleep(seconds):
            slept.append(seconds)

        with mock.patch.object(client, 'chat', new=fake_chat), \
                mock.patch.object(asyncio, 'sleep', new=fake_sleep):
            result = asyncio.run(self.adapter.chat('glm-4', {'messages': []}))
        # 同一个 Key 再来一次：账户级上限换号也逃不掉。
        self.assertEqual(calls, ['key-one', 'key-one'])
        self.assertEqual(slept, [7.0])
        self.assertEqual(result.payload['choices'][0]['message']['content'],
                         'ok')
        self.assertIsNone(store.read_account('dc_1').get('coolingUntil'))

    def test_stream_relays_bytes_and_fills_usage(self) -> None:
        self._seed()

        class FakeResponse:
            def __init__(self) -> None:
                self.closed = False

            async def aiter_bytes(self):
                yield (b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
                       b'data: {"choices":[],"usage":{"prompt_tokens":2,'
                       b'"completion_tokens":3}}\n\n'
                       b'data: [DONE]\n\n')

            async def aclose(self):
                self.closed = True

        response = FakeResponse()

        async def fake_open(*args, **kwargs):
            return response

        async def collect():
            result = await self.adapter.chat('glm-4', {
                'stream': True, 'messages': [{'role': 'user', 'content': 'hi'}]})
            data = b''
            async for chunk in result.raw_stream:
                data += chunk
            return result, data

        with mock.patch.object(client, 'open_chat', new=fake_open):
            result, data = asyncio.run(collect())
        self.assertIn(b'"content":"hi"', data)
        self.assertEqual(result.usage['completion_tokens'], 3)
        self.assertIsNotNone(result.first_token_ms)
        self.assertTrue(response.closed)

    def test_scan_sse_extracts_usage_and_content(self) -> None:
        usage: dict = {}
        pending, saw, error = _scan_sse(
            b'data: {"choices":[{"delta":{"content":"hi"}}]}\n'
            b'data: {"choices":[],"usage":{"prompt_tokens":3}}\n', usage)
        self.assertTrue(saw)
        self.assertEqual(error, '')
        self.assertEqual(pending, b'')
        self.assertEqual(usage['prompt_tokens'], 3)

    def test_scan_sse_keeps_partial_line(self) -> None:
        usage: dict = {}
        pending, saw, _ = _scan_sse(b'data: {"choices":[{"delta":{"con', usage)
        self.assertEqual(pending, b'data: {"choices":[{"delta":{"con')
        self.assertFalse(saw)

    # ── 请求方言归一（上游 f06bb548）───────────────────────
    def test_normalize_body_maps_roles_and_moves_max_tokens(self) -> None:
        body = {
            'model': 'x', 'reasoning_effort': 'high', 'store': True,
            'max_completion_tokens': 100,
            'messages': [{'role': 'developer', 'content': 'sys'},
                         {'role': 'user', 'content': 'hi'}],
        }
        out, notes = client.normalize_body(body)
        self.assertNotIn('reasoning_effort', out)
        self.assertNotIn('store', out)
        self.assertNotIn('max_completion_tokens', out)
        self.assertEqual(out['max_tokens'], 100)
        self.assertEqual(out['messages'][0]['role'], 'system')
        self.assertEqual(out['messages'][1]['role'], 'user')
        self.assertTrue(any(n.startswith('role:developer') for n in notes))
        # 原 body 不能被子改动污染（组合会复用同一份）。
        self.assertEqual(body['messages'][0]['role'], 'developer')
        self.assertIn('reasoning_effort', body)

    def test_normalize_body_keeps_existing_max_tokens(self) -> None:
        out, _ = client.normalize_body(
            {'max_tokens': 10, 'max_completion_tokens': 99, 'messages': []})
        self.assertEqual(out['max_tokens'], 10)
        self.assertNotIn('max_completion_tokens', out)

    def test_normalize_body_is_idempotent_and_passes_standard_bodies(self) -> None:
        standard = {'model': 'deepseek-v3', 'max_tokens': 50, 'temperature': 0.7,
                    'messages': [{'role': 'system', 'content': 's'},
                                 {'role': 'user', 'content': 'hi'}]}
        out, notes = client.normalize_body(standard)
        self.assertEqual(notes, [])
        self.assertIs(out, standard, '标准体必须原样返回同一个对象')
        once, _ = client.normalize_body(
            {'max_completion_tokens': 9,
             'messages': [{'role': 'developer', 'content': 'x'}]})
        twice, notes2 = client.normalize_body(once)
        self.assertEqual(notes2, [])
        self.assertIs(twice, once)

    # ── 慢速 400 跨键重试（上游 35a8d552）──────────────────
    def test_transient_rejection_needs_slow_elapsed_and_code(self) -> None:
        rejected = PlatformError('upstream_request_rejected', status=400,
                                 code='bad_request',
                                 payload={'error': {'code': 'upstream_request_rejected'}})
        self.assertTrue(client.is_transient_rejection(rejected, 12.0))
        self.assertFalse(client.is_transient_rejection(rejected, 0.4),
                         '快 400 是 schema 错误，必须快速失败')
        other = PlatformError('bad schema', status=400, code='bad_request',
                              payload={'error': {'code': 'invalid_value'}})
        self.assertFalse(client.is_transient_rejection(other, 20.0))
        self.assertFalse(client.is_transient_rejection(
            PlatformError('x', status=502, code='upstream_error'), 20.0))

    def test_slow_400_rotates_to_another_key_once(self) -> None:
        self._seed(uid='dc_1')
        self._seed(uid='dc_2', apiKey='dc-key-2')
        seen: list[str] = []

        async def fake_chat(api_key, body, **kwargs):
            seen.append(api_key)
            if len(seen) == 1:
                raise PlatformError(
                    'upstream_request_rejected', status=400, code='bad_request',
                    payload={'error': {'code': 'upstream_request_rejected'}})
            return {'choices': [], 'usage': {}}

        clock = {'t': 0.0}

        def fake_monotonic() -> float:
            clock['t'] += 20.0
            return clock['t']

        with mock.patch.object(client, 'chat', new=fake_chat), \
                mock.patch('server.platforms.discovery.adapter.time.monotonic',
                           new=fake_monotonic):
            result = asyncio.run(self.adapter.chat('glm-4', {'messages': []}))
        self.assertEqual(len(seen), 2, '慢速 400 应换一把 Key 重试')
        self.assertNotEqual(seen[0], seen[1])
        self.assertEqual(result.model, 'discovery/glm-4')

    def test_fast_400_does_not_rotate(self) -> None:
        self._seed(uid='dc_1')
        self._seed(uid='dc_2', apiKey='dc-key-2')
        calls: list[str] = []

        async def fake_chat(api_key, body, **kwargs):
            calls.append(api_key)
            raise PlatformError('bad schema', status=400, code='bad_request')

        with mock.patch.object(client, 'chat', new=fake_chat):
            with self.assertRaises(PlatformError):
                asyncio.run(self.adapter.chat('glm-4', {'messages': []}))
        self.assertEqual(len(calls), 1, '快 400 不该换号')

    # ── 目录陈旧兜底 ──────────────────────────────────────
    def test_stale_catalog_survives_refresh_failure(self) -> None:
        self._seed()
        good = [{'id': 'glm-4', 'name': 'GLM-4'}]
        self.adapter._save_models(catalog.normalize(good))
        # 把缓存时间推到很久以前，模拟 TTL 过期。
        db.set_setting('platforms.discovery.models',
                       {'fetched_at': 0, 'models': catalog.normalize(good)})

        async def failing(api_key, **kwargs):
            raise PlatformError('上游挂了', status=502, code='upstream_error')

        with mock.patch.object(client, 'fetch_models', new=failing), \
                mock.patch.object(client, 'probe',
                                  new=mock.AsyncMock(return_value={
                                      'state': 'unknown', 'message': '', 'models': []})):
            models = asyncio.run(self.adapter.list_models(refresh=True))
        self.assertEqual([m['model_name'] for m in models], ['glm-4'],
                         '拉不到新目录时要继续用上一份真实目录，而不是内置快照')

    # ── 额度 / 能力 ───────────────────────────────────────
    def test_credits_requires_console_token(self) -> None:
        self._seed()
        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(self.adapter.credits('dc_1'))
        self.assertEqual(ctx.exception.code, 'no_console_token')

    def test_usage_reports_probe_state_without_raising(self) -> None:
        self._seed()

        async def fake_probe(api_key, **kwargs):
            return {'state': 'quota_exhausted', 'message': '额度用尽',
                    'models': []}

        with mock.patch.object(client, 'probe', new=fake_probe):
            out = asyncio.run(self.adapter.usage('dc_1'))
        self.assertEqual(out['session_usage']['state'], 'quota_exhausted')
        self.assertTrue(out['entitlement']['exhausted'])
        self.assertEqual(out['uid'], 'dc_1')

    def test_checkin_requires_console_token(self) -> None:
        self._seed()
        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(self.adapter.checkin('dc_1'))
        self.assertEqual(ctx.exception.code, 'no_console_token')

    def test_checkin_eligible_needs_console_token(self) -> None:
        self.assertFalse(self.adapter.checkin_eligible({'apiKey': _KEY}))
        self.assertTrue(self.adapter.checkin_eligible({'uaaToken': 'uaa-x'}))
        # 批量签到拿的是脱敏后的 public_account：没有明文，只有能力位。
        self.assertTrue(self.adapter.checkin_eligible({'has_console_token': True}))
        self.assertFalse(self.adapter.checkin_eligible({'has_console_token': False}))

    def test_web_login_capability(self) -> None:
        self.assertTrue(self.adapter.supports_web_login)
        for name in ('login_start', 'login_poll', 'login_cancel',
                     'login_submit_callback'):
            self.assertTrue(hasattr(self.adapter, name))
        self.assertTrue(self.adapter.supports_checkin)
        self.assertFalse(self.adapter.realm_aware)

    # ── 控制台：墨点余额 / 免费墨点签到 ───────────────────
    @staticmethod
    def _ok(data: object) -> httpx.Response:
        return httpx.Response(200, json={'code': 0, 'data': data})

    def _console_http(self, routes: dict, seen: list | None = None):
        """把控制台三件套打桩到 `httpx.MockTransport`（离线）。"""
        def reply(request: httpx.Request) -> httpx.Response:
            if seen is not None:
                seen.append((request.method, request.url.path,
                             dict(request.headers)))
            handler = routes.get(request.url.path)
            if handler is None:
                return httpx.Response(404, json={'code': 404, 'msg': 'no route'})
            return handler(request)
        return mock.patch.object(
            config, 'http_client',
            lambda *a, **k: httpx.AsyncClient(
                transport=httpx.MockTransport(reply)))

    def test_import_binds_console_token_and_merges(self) -> None:
        first = self.adapter.import_account(
            {'api_key': f'Bearer {_KEY}', 'uaa_token': 'uaa-token-1'})
        uid = first['uid']
        self.assertTrue(first['has_api_key'])
        self.assertTrue(first['has_console_token'])
        self.assertTrue(first['has_token'])
        # 同一把 API Key 再导入、只换控制台 Token：命中同一条账号。
        second = self.adapter.import_account(
            {'api_key': _KEY, 'uaa_token': 'uaa-token-2'})
        self.assertEqual(second['uid'], uid)
        self.assertEqual(store.read_account(uid)['uaaToken'], 'uaa-token-2')

        # 只给控制台 Token 也能建号：能签到 / 看墨点，但不参与对话。
        console_only = self.adapter.import_account({'uaa_token': 'uaa-only'})
        self.assertNotEqual(console_only['uid'], uid)
        self.assertFalse(console_only['has_api_key'])
        self.assertTrue(console_only['has_console_token'])
        self.assertFalse(console_only['has_token'])
        self.assertFalse(console_only['token_preview'].startswith('uaa-only'))

    def test_import_accepts_cookie_shaped_console_token(self) -> None:
        public = self.adapter.import_account(
            {'cookie': 'uaa-token=uaa-from-cookie; other=1'})
        self.assertTrue(public['has_console_token'])
        self.assertEqual(store.read_account(public['uid'])['uaaToken'],
                         'uaa-from-cookie')

    def test_reimport_console_token_keeps_api_key_expiry(self) -> None:
        first = self.adapter.import_account(
            {'api_key': _KEY, 'uaa_token': 'uaa-keep', 'valid_days': 30})
        uid = first['uid']
        before = store.read_account(uid)['expiredAt']
        self.assertTrue(before)
        # 只重贴控制台 Token（不带 Key）也要落到同一个号，且不抹掉 Key 的有效期。
        again = self.adapter.import_account({'uaa_token': 'uaa-keep'})
        self.assertEqual(again['uid'], uid)
        saved = store.read_account(uid)
        self.assertEqual(saved['expiredAt'], before)
        self.assertEqual(saved['apiKey'], _KEY)

    def test_credits_reads_console_balance_and_packages(self) -> None:
        self._seed(uaaToken='uaa-token-1')
        end_iso = '2099-02-01T00:00:00Z'
        end_ts = 4102444800
        routes = {
            C.CREDITS_BALANCE_PATH: lambda r: self._ok({
                'available_credits': '1500.5',
                'active_package_count': 2,
                'rpm_limit': 60,
                'tpm_limit': 120000,
                'usage_windows': {
                    '5h': {'enabled': True, 'limit_credits': 100,
                           'remaining_credits': 40, 'used_credits': '60',
                           'next_recover_at': end_iso},
                    '7d': {'enabled': False, 'limit_credits': 999},
                    '30d': {'enabled': True, 'limit_credits': 999},
                },
            }),
            C.CREDITS_PACKAGES_PATH: lambda r: self._ok({'packages': [
                {'remaining_credits': '200.25', 'total_credits': 500,
                 'status': 'available', 'remark': '新用户福利',
                 'current_cycle': {'end_at': end_iso}},
                {'remaining_credits': 50, 'total_credits': 50,
                 'status': 'unused', 'remark_en': 'Monthly',
                 'current_cycle': {'end_at': end_ts}},
                {'remaining_credits': 0, 'status': 'available'},
                {'remaining_credits': 10, 'status': 'expired'},
            ]}),
            C.USERS_VALIDATE_PATH: lambda r: self._ok(
                {'name': '张三', 'phone': '13800000000'}),
        }
        seen: list = []
        with self._console_http(routes, seen):
            out = asyncio.run(self.adapter.credits('dc_1'))

        self.assertEqual(out['credits'], 1500)
        self.assertEqual(out['remain'], 1500.5)
        self.assertEqual(out['unit'], 'credits')
        self.assertEqual([e['label'] for e in out['expires']],
                         ['新用户福利', 'Monthly'])
        self.assertEqual(out['expires'][0]['expire_at'],
                         int(store.epoch_from_time(end_iso)))
        self.assertEqual(out['expires'][1]['expire_at'], float(end_ts))
        self.assertEqual(out['next_expire_at'], out['expires'][0]['expire_at'])
        self.assertFalse(out['checked_in'])

        # 请求形状：控制台认 Bearer + 浏览器头，不认 Cookie。
        auth = [h for method, path, h in seen
                if path == C.CREDITS_BALANCE_PATH][0]
        self.assertEqual(auth['authorization'], 'Bearer uaa-token-1')
        self.assertEqual(auth['origin'], C.CONSOLE_URL)
        self.assertIn('sec-ch-ua', auth)

        # 第二次命中内存缓存，不再打上游。
        again_seen: list = []
        with self._console_http(routes, again_seen):
            cached = asyncio.run(self.adapter.credits('dc_1'))
        self.assertEqual(again_seen, [])
        self.assertEqual(cached['credits'], 1500)

    def test_parse_balance_skips_incomplete_windows(self) -> None:
        parsed = client.parse_balance({'usage_windows': {
            '5h': {'enabled': True, 'limit_credits': 100,
                   'remaining_credits': 30},
            '7d': {'enabled': True, 'limit_credits': 1000},
        }})
        self.assertEqual(parsed['windows']['5h']['used'], 70.0)
        self.assertNotIn('7d', parsed['windows'])

    def test_checkin_claims_once_and_caches_today(self) -> None:
        self._seed(uaaToken='uaa-token-2')
        seen: list = []
        routes = {
            C.FREE_GRANT_PATH: lambda r: self._ok({'has_received': True}),
        }
        with self._console_http(routes, seen):
            out = asyncio.run(self.adapter.checkin('dc_1'))
        self.assertTrue(out['ok'])
        self.assertTrue(out['checked_in'])
        self.assertEqual(out['earned_credit'], 0)
        self.assertEqual(len(seen), 1)
        saved = store.read_account('dc_1')
        self.assertEqual(saved['checkin']['checked_day'],
                         time.strftime('%Y-%m-%d'))

        again_seen: list = []
        with self._console_http(routes, again_seen):
            again = asyncio.run(self.adapter.checkin('dc_1'))
        self.assertTrue(again['already'])
        self.assertEqual(again_seen, [], '今日已签到不该再打上游')

    def test_checkin_reports_ineligible_once_a_day_with_reason(self) -> None:
        """平台这次没发放：报 ineligible + grant_check.reason，当天不再重复问（inkstone 0.1.27）。"""
        self._seed(uaaToken='uaa-token-3')
        routes = {
            C.FREE_GRANT_PATH: lambda r: self._ok({
                'has_received': False,
                'grant_check': {'reason': '该账号不在本期发放名单'}}),
        }
        seen: list = []
        with self._console_http(routes, seen):
            out = asyncio.run(self.adapter.checkin('dc_1'))
        self.assertFalse(out['ok'])
        self.assertFalse(out['checked_in'])
        self.assertTrue(out['ineligible'])
        self.assertIn('该账号不在本期发放名单', out['message'])
        self.assertEqual(out['earned_credit'], 0)
        saved = store.read_account('dc_1')
        self.assertEqual(saved['checkin']['last_result'], 'ineligible')
        self.assertEqual(saved['checkin']['checked_day'],
                         time.strftime('%Y-%m-%d'))
        self.assertEqual(len(seen), 1)

        again_seen: list = []
        with self._console_http(routes, again_seen):
            again = asyncio.run(self.adapter.checkin('dc_1'))
        self.assertTrue(again['ineligible'])
        self.assertIn('该账号不在本期发放名单', again['message'])
        self.assertEqual(again_seen, [], '同一账号当天不应每半小时重复请求 free-grant')

    def test_checkin_ineligible_without_reason_says_so(self) -> None:
        self._seed(uaaToken='uaa-token-3b')
        routes = {
            C.FREE_GRANT_PATH: lambda r: self._ok({'has_received': False}),
        }
        with self._console_http(routes):
            out = asyncio.run(self.adapter.checkin('dc_1'))
        self.assertTrue(out['ineligible'])
        self.assertIn('未说明原因', out['message'])

    def test_checkin_maps_phone_required_as_ineligible(self) -> None:
        self._seed(uaaToken='uaa-token-4')
        routes = {
            C.FREE_GRANT_PATH: lambda r: httpx.Response(
                200, json={'code': C.CODE_PHONE_REQUIRED,
                           'msg': '请先绑定手机号'}),
        }
        with self._console_http(routes):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter.checkin('dc_1'))
        self.assertEqual(ctx.exception.code, 'ineligible')

    def test_checkin_skips_expired_console_token(self) -> None:
        """会话已过期的控制台 Token 不 POST free-grant（inkstone 0.1.18）。"""
        def _jwt(exp: int) -> str:
            body = base64.urlsafe_b64encode(
                json.dumps({'exp': exp}).encode('utf-8')).decode('ascii').rstrip('=')
            return f'eyJhbGciOiJIUzI1NiJ9.{body}.sig'

        self._seed(uaaToken=_jwt(int(time.time()) - 60))
        routes = {
            C.FREE_GRANT_PATH: lambda r: self._ok({'has_received': True}),
        }
        seen: list = []
        with self._console_http(routes, seen):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter.checkin('dc_1'))
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(ctx.exception.code, 'login_expired')
        self.assertIn('重新登录', ctx.exception.message)
        self.assertEqual(seen, [], '过期 Token 不该再打上游')
        saved = store.read_account('dc_1')
        self.assertEqual(saved['consoleState'], 'expired')
        self.assertEqual(saved['loginState'], '登录已失效')
        self.assertEqual(saved['checkin']['last_result'], 'error')

    def test_checkin_allows_unexpired_jwt_token(self) -> None:
        def _jwt(exp: int) -> str:
            body = base64.urlsafe_b64encode(
                json.dumps({'exp': exp}).encode('utf-8')).decode('ascii').rstrip('=')
            return f'eyJhbGciOiJIUzI1NiJ9.{body}.sig'

        self._seed(uaaToken=_jwt(int(time.time()) + 3600))
        routes = {
            C.FREE_GRANT_PATH: lambda r: self._ok({'has_received': True}),
        }
        with self._console_http(routes):
            out = asyncio.run(self.adapter.checkin('dc_1'))
        self.assertTrue(out['ok'])
        self.assertEqual(store.read_account('dc_1')['consoleState'], 'ok')

    def test_console_rejects_expired_token_as_401(self) -> None:
        self._seed(uaaToken='uaa-expired')
        routes = {
            C.CREDITS_BALANCE_PATH: lambda r: httpx.Response(
                200, json={'code': C.CODE_NOT_AUTH,
                           'msg': 'request is not authenticated'}),
        }
        with self._console_http(routes):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter.credits('dc_1'))
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(ctx.exception.code, 'login_expired')


class DiscoveryBrowserLoginTest(unittest.TestCase):
    """网页登录：本机 Cookie 读取 + 会话校验 + 自动建 Key（全程离线）。"""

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
        self.adapter = DiscoveryAdapter()
        from server.platforms.discovery import login as loginmod
        self.loginmod = loginmod
        loginmod._sessions.clear()
        self.addCleanup(loginmod._sessions.clear)

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db

    def _patch_console(self, *, user=None, items=0, created=_KEY,
                       probe_state='ok', create_side_effect=None):
        async def fake_validate(token, **kwargs):
            return dict(user or {'name': '张三', 'phone': '13800000000'})

        async def fake_list(token, **kwargs):
            return {'items': [], 'total': items}

        async def fake_create(token, name, **kwargs):
            if create_side_effect is not None:
                raise create_side_effect
            self.assertEqual(len(name) <= 20, True)
            return created

        async def fake_probe(key, **kwargs):
            return {'state': probe_state, 'message': '', 'models': []}

        patches = [
            mock.patch.object(client, 'validate_console_token',
                              new=fake_validate),
            mock.patch.object(client, 'list_keys', new=fake_list),
            mock.patch.object(client, 'create_key', new=fake_create),
            mock.patch.object(client, 'probe', new=fake_probe),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def test_start_returns_console_login_page(self) -> None:
        out = self.loginmod.start(auto=False)
        self.assertEqual(out['status'], 'pending')
        self.assertEqual(out['url'], C.CONSOLE_LOGIN_URL)
        self.assertEqual(out['qr'], '')
        self.assertIsNone(out['account'])

    def test_submit_cookie_creates_key_and_saves_account(self) -> None:
        out = self.loginmod.start(auto=False)
        self._patch_console()
        done = self.loginmod.submit_callback(
            out['login_id'], 'uaa-token=uaa-abc; other=1')
        self.assertEqual(done['status'], 'success')
        self.assertIn('API Key', done['message'])
        uid = done['account']['uid']
        self.assertTrue(done['account']['has_api_key'])
        self.assertTrue(done['account']['has_console_token'])
        saved = store.read_account(uid)
        self.assertEqual(saved['apiKey'], _KEY)
        self.assertEqual(saved['uaaToken'], 'uaa-abc')
        self.assertEqual(saved['consolePhone'], '13800000000')
        self.assertEqual(saved['source'], 'manual')

    def test_relogin_reuses_existing_key_and_same_account(self) -> None:
        seed = self.adapter.import_account({
            'api_key': _KEY,
            'uaa_token': 'uaa-old',
            'console_phone': '13800000000',
            'console_name': '张三',
        })
        out = self.loginmod.start(auto=False)
        self._patch_console()
        with mock.patch.object(
                client, 'create_key',
                new=mock.AsyncMock(side_effect=AssertionError('不应新建 Key'))):
            done = self.loginmod.submit_callback(
                out['login_id'], 'uaa_token=uaa-new')
        self.assertEqual(done['status'], 'success')
        self.assertEqual(done['account']['uid'], seed['uid'])
        saved = store.read_account(seed['uid'])
        self.assertEqual(saved['apiKey'], _KEY)
        self.assertEqual(saved['uaaToken'], 'uaa-new')

    def test_key_limit_saves_console_only_account(self) -> None:
        cap = PlatformError('该账号已有 10 把 API Key', status=400,
                            code='key_limit')
        out = self.loginmod.start(auto=False)
        self._patch_console(items=10, create_side_effect=cap)
        done = self.loginmod.submit_callback(
            out['login_id'], 'uaa-token=uaa-cap')
        self.assertEqual(done['status'], 'success')
        self.assertIn('10', done['message'])
        self.assertFalse(done['account']['has_api_key'])
        self.assertTrue(done['account']['has_console_token'])

    def test_auto_capture_imports_browser_token(self) -> None:
        out = self.loginmod.start(auto=False)
        self._patch_console()
        with mock.patch.object(
                self.loginmod, '_READER',
                new=lambda: [{'token': 'uaa-browser', 'browser': 'Chrome'}]):
            self.loginmod._watch(out['login_id'])
        done = self.loginmod.poll(out['login_id'])
        self.assertEqual(done['status'], 'success')
        saved = store.read_account(done['account']['uid'])
        self.assertEqual(saved['uaaToken'], 'uaa-browser')
        self.assertEqual(saved['source'], 'web')

    def test_stale_token_keeps_session_pending(self) -> None:
        out = self.loginmod.start(auto=False)

        async def expired(token, **kwargs):
            raise PlatformError('request is not authenticated', status=401,
                                code='login_expired')

        with mock.patch.object(client, 'validate_console_token', new=expired):
            with self.assertRaises(PlatformError):
                self.loginmod.submit_callback(out['login_id'], 'uaa-stale')
        self.assertEqual(self.loginmod.poll(out['login_id'])['status'],
                         'pending')

    def test_auto_capture_uses_browser_cookie_store(self) -> None:
        from server.platforms.discovery import browser
        base = Path(self.tmp.name) / 'User Data'
        profile = base / 'Default'
        (profile / 'Network').mkdir(parents=True)
        con = sqlite3.connect(str(profile / 'Network' / 'Cookies'))
        con.execute('create table cookies (host_key text, name text, '
                    'encrypted_value blob, value text, creation_utc integer)')
        con.executemany(
            'insert into cookies values (?,?,?,?,?)',
            [('discovery.intern-ai.org.cn', 'uaa-token', b'', 'tok-old', 1),
             ('.intern-ai.org.cn', 'uaa-token', b'', 'tok-new', 2),
             ('evilintern-ai.org.cn', 'uaa-token', b'', 'tok-evil', 3),
             ('discovery.intern-ai.org.cn', 'other', b'', 'x', 4)])
        con.commit()
        con.close()
        with mock.patch.dict('os.environ',
                             {'DISCOVERY_BROWSER_DATA_DIR': str(base)}):
            tokens = browser.read_tokens()
        self.assertEqual([t['token'] for t in tokens], ['tok-new', 'tok-old'])

    def test_console_keys_use_cookie_auth(self) -> None:
        seen: list[httpx.Request] = []

        def reply(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            if request.method == 'GET':
                return httpx.Response(200, json={'code': 0,
                                                 'data': {'items': [],
                                                          'total': 1}})
            return httpx.Response(200, json={'code': 0,
                                             'data': {'key': 'sk-new'}})

        patch = mock.patch.object(
            config, 'http_client',
            lambda *a, **k: httpx.AsyncClient(
                transport=httpx.MockTransport(reply)))
        with patch:
            keys = asyncio.run(client.list_keys('uaa-token-x'))
            key = asyncio.run(client.create_key(
                'uaa-token-x', 'tf-abcd', idempotency_key='idem'))
        self.assertEqual(keys['total'], 1)
        self.assertEqual(key, 'sk-new')
        for request in seen:
            self.assertEqual(request.headers.get('cookie'),
                             'uaa-token=uaa-token-x')
            self.assertNotIn('authorization', request.headers)
        self.assertEqual(seen[-1].headers.get('idempotency-key'), 'idem')

    def test_create_key_retries_on_name_conflict(self) -> None:
        calls: list[str] = []

        async def fake_list(token, **kwargs):
            return {'items': [], 'total': 0}

        async def fake_create(token, name, **kwargs):
            calls.append(name)
            if len(calls) == 1:
                raise PlatformError('name taken', status=409,
                                    code='key_name_conflict')
            return _KEY

        with mock.patch.object(client, 'list_keys', new=fake_list), \
                mock.patch.object(client, 'create_key', new=fake_create):
            key = self.loginmod._create_key('uaa-x', '张三')
        self.assertEqual(key, _KEY)
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(calls[0], calls[1])

    def test_stale_key_at_limit_reports_clear_error(self) -> None:
        seed = self.adapter.import_account({
            'api_key': _KEY,
            'uaa_token': 'uaa-old',
            'console_phone': '13800000000',
        })
        out = self.loginmod.start(auto=False)
        self._patch_console(items=C.CONSOLE_KEY_LIMIT, probe_state='invalid')
        with self.assertRaises(PlatformError) as ctx:
            self.loginmod.submit_callback(out['login_id'], 'uaa-new')
        self.assertEqual(ctx.exception.code, 'key_limit')
        self.assertIn('已失效', ctx.exception.message)
        saved = store.read_account(seed['uid'])
        self.assertEqual(saved['uaaToken'], 'uaa-old')

    def test_console_key_errors_map_to_specific_codes(self) -> None:
        cases = {
            C.CODE_KEY_RATE_LIMITED: (429, 'key_rate_limited'),
            C.CODE_KEY_NO_PLAINTEXT: (502, 'key_no_plaintext'),
            C.CODE_KEY_NAME_CONFLICT: (409, 'key_name_conflict'),
        }
        for code, (status, name) in cases.items():
            with self.subTest(code=code):
                patch = mock.patch.object(
                    config, 'http_client',
                    lambda *a, **k: httpx.AsyncClient(
                        transport=httpx.MockTransport(
                            lambda r, code=code: httpx.Response(
                                200, json={'code': code, 'msg': 'x'}))))
                with patch:
                    with self.assertRaises(PlatformError) as ctx:
                        asyncio.run(client.create_key('uaa-x', 'tf-1'))
                self.assertEqual(ctx.exception.status, status)
                self.assertEqual(ctx.exception.code, name)


if __name__ == '__main__':
    unittest.main()
