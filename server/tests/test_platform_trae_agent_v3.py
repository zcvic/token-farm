# -*- coding: utf-8 -*-
"""Trae CN agent-v3 通道（`create_agent_task`）协议与 4011 兜底回归。"""
from __future__ import annotations

import asyncio
import datetime
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from server import config, db
from server.platforms.base import PlatformChat, PlatformError
from server.platforms.trae import agent_v3, custom_models, store
from server.platforms.trae.adapter import TraeAdapter


class _FakeResponse:
    def __init__(self, lines: list[str] | None = None) -> None:
        self._lines = list(lines or [])
        self.closed = False

    async def aiter_lines(self):
        for line in self._lines:
            yield line

    async def aclose(self) -> None:
        self.closed = True


def _collect(gen):
    async def run():
        return [item async for item in gen]

    return asyncio.run(run())


class AgentV3CryptoTest(unittest.TestCase):
    def test_nist_aes256_gcm_vector(self) -> None:
        out = agent_v3.gcm_encrypt(bytes(32), bytes(12), bytes(16))
        self.assertEqual(
            out.hex(),
            'cea7403d4d606b6e074ec5d3baf39d18'
            'd0d1c8a799996bf0265b98b5d48ab919')
        self.assertEqual(
            agent_v3.gcm_decrypt(bytes(32), bytes(12), out), bytes(16))

    def test_payload_roundtrip_and_tamper(self) -> None:
        enc = agent_v3.encrypt_payload(
            '{"hello":"世界"}', salt=bytes(8), nonce=bytes(12),
            requested_at=1700000000)
        self.assertEqual(len(enc['request_pin']), 16)
        self.assertEqual(enc['requested_at'], '1700000000')
        raw = agent_v3.decrypt_payload(
            enc['body'], enc['request_pin'], enc['requested_at'])
        self.assertEqual(json.loads(raw.decode('utf-8')),
                         {'hello': '世界'})
        with self.assertRaises(ValueError):
            agent_v3.gcm_decrypt(bytes(32), bytes(12), b'\0' * 32)


class AgentV3BodyTest(unittest.TestCase):
    ACCOUNT = {'uid': '1839902393428953', 'token': 'tok', 'realm': 'cn'}

    def test_headers_use_chat_device_and_pin_time(self) -> None:
        headers = agent_v3.build_headers(self.ACCOUNT, 'ab' * 8, '1700000000')
        self.assertTrue(headers['X-Device-Id'].isdigit())
        self.assertEqual(len(headers['X-Device-Id']), 15)
        self.assertEqual(len(headers['X-Machine-Id']), 64)
        self.assertEqual(headers['X-Request-Pin'], 'ab' * 8)
        self.assertEqual(headers['X-Requested-At'], '1700000000')
        self.assertIn('X-Requested-At-Ms', headers)
        self.assertEqual(headers['Authorization'], 'Cloud-IDE-JWT tok')
        # Trae CN 2026-12-26 起对 create_agent_task 校验这两个头，缺一即 4011
        self.assertTrue(headers.get('X-Helios'))
        self.assertTrue(headers.get('X-Medusa'))

    def test_body_flattens_conversation_tools_and_rules(self) -> None:
        payload = {
            'messages': [
                {'role': 'system', 'content': '你是助手'},
                {'role': 'user', 'content': '第一轮'},
            ],
            'tools': [{
                'type': 'function',
                'function': {
                    'name': 'bash', 'description': '执行命令',
                    'parameters': {'type': 'object',
                                   'properties': {'command': {'type': 'string'}},
                                   'required': ['command']},
                },
            }],
        }
        body = asyncio.run(agent_v3.build_task_body(
            self.ACCOUNT, payload, 'glm-5.3', session_scope='key-1'))
        self.assertEqual(body['agent_type'], 'solo_agent')
        self.assertEqual(body['function'], 'solo_agent')
        self.assertEqual(body['config_name'], 'glm-5.3')
        self.assertEqual(body['mcp_tool_name'], {'client': ['bash']})
        # Trae CN 2026-12-26 起要求 available_tool_list >= 10 项；网关补 16 个占位槽
        self.assertEqual(len(body['available_tool_list']), 16)
        self.assertTrue(all(str(x).startswith('__trae_client_tool_slot_')
                            for x in body['available_tool_list']))
        server = body['mcp_tool_list'][0]
        self.assertEqual(server['server_name'], 'client')
        tool = server['tools'][0]
        self.assertEqual(tool['full_label'], 'client_bash')
        self.assertIsInstance(tool['input_schema'], str)
        self.assertEqual(body['raw_rules'][0]['content'], '你是助手')
        self.assertIn('User: 第一轮', body['query'])
        variables = json.loads(body['render_context']['variables'])
        self.assertEqual(variables['custom_agent_prompt'], '你是助手')
        # 星期几跟随当天日期，不能硬编码（写死 Thursday 只在周四通过）。
        weekday = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday',
                   'Saturday', 'Sunday'][
            datetime.datetime.now(
                datetime.timezone(datetime.timedelta(hours=8))).weekday()]
        self.assertTrue(variables['current_time']
                        .endswith('00:00:00, ' + weekday))

    def test_current_turn_image_uploaded_history_placeholder(self) -> None:
        png = ('data:image/png;base64,'
               'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8'
               '/x8AAwMCAO+ip1sAAAAASUVORK5CYII=')
        uploaded = []

        async def fake_uploader(account, data, mime):
            uploaded.append((account.get('uid'), len(data), mime))
            return 'img-1'

        payload = {'messages': [
            {'role': 'user', 'content': [
                {'type': 'text', 'text': '旧图'},
                {'type': 'image_url', 'image_url': {'url': png}},
            ]},
            {'role': 'assistant', 'content': '看到了'},
            {'role': 'user', 'content': [
                {'type': 'text', 'text': '新图'},
                {'type': 'image_url', 'image_url': {'url': png}},
            ]},
        ]}
        body = asyncio.run(agent_v3.build_task_body(
            self.ACCOUNT, payload, 'glm-5.3', uploader=fake_uploader))
        self.assertEqual(len(uploaded), 1, '只上传当前轮图片')
        self.assertEqual(uploaded[0][0], self.ACCOUNT['uid'])
        self.assertEqual(uploaded[0][2], 'image/png')
        user_input = body['user_input']['messages']
        self.assertEqual(user_input[1], {'type': 'image', 'image_id': 'img-1'})
        text = user_input[0]['text_content']
        self.assertIn(agent_v3.HISTORICAL_IMAGE_PLACEHOLDER, text)
        self.assertIn('[Image #1]', text)

    def test_model_key_strips_only_unknown_max_suffix(self) -> None:
        # 目录里没有的 `-max` 名（旧客户端传的别名形态）才剥后缀；
        # qwen4-max 本身已是目录里的独立模型，必须原样发送。
        self.assertEqual(agent_v3.resolve_model_key('ghost-max'), 'ghost')
        self.assertEqual(agent_v3.resolve_model_key('qwen4-max'), 'qwen4-max')
        self.assertEqual(agent_v3.resolve_model_key('qwen3.8-max'),
                         'qwen3.8-max')
        self.assertEqual(agent_v3.resolve_model_key('DeepSeek-V4.1-Flash-1214'),
                         'deepseek-v4.1-flash-1214')

    def test_remote_image_rejected(self) -> None:
        with self.assertRaises(agent_v3.AgentV3ImageError):
            agent_v3.parse_inline_image('https://example.invalid/a.png')

    def test_custom_provider_marks_body(self) -> None:
        # 新模型（glm-5.3 等）没被上游登记成预置配置：改走自定义模型形态，
        # 请求体要带 is_custom_model=true + provider。
        body = asyncio.run(agent_v3.build_task_body(
            self.ACCOUNT, {'messages': [{'role': 'user', 'content': 'hi'}]},
            'glm-5.3', provider='zai-plan'))
        self.assertTrue(body['is_custom_model'])
        self.assertEqual(body['provider'], 'zai-plan')
        self.assertEqual(body['config_name'], 'glm-5.3')
        # 不传 provider 时保持原样（预置配置路径）。
        plain = asyncio.run(agent_v3.build_task_body(
            self.ACCOUNT, {'messages': [{'role': 'user', 'content': 'hi'}]},
            'glm-5.2'))
        self.assertFalse(plain['is_custom_model'])
        self.assertEqual(plain['provider'], '')


class CustomModelRouteTest(unittest.TestCase):
    def test_registry_provider_wins(self) -> None:
        reg = {'glm-5.3': ['bigmodel-plan', 'zai-plan']}
        self.assertEqual(custom_models.provider_for('glm-5.3', reg),
                         'bigmodel-plan')
        # 注册表里没有的版本走内置兜底表。
        self.assertEqual(custom_models.provider_for('glm-5.4', reg),
                         'zai-plan')

    def test_family_fallback(self) -> None:
        self.assertEqual(custom_models.provider_for('kimi-k3.2-flash'),
                         'Kimi-CN')
        self.assertEqual(custom_models.provider_for('qwen4-max'), 'aliyuncs')
        self.assertEqual(custom_models.provider_for('minimax-m4'),
                         'MiniMax-cn')
        self.assertEqual(custom_models.provider_for('mimo-v2.6-pro'),
                         'xiaomi-mimo')
        self.assertEqual(custom_models.provider_for('unknown-xyz'), '')

    def test_route_shape(self) -> None:
        self.assertEqual(custom_models.route('glm-5.3'),
                         ('glm-5.3', 'zai-plan'))
        self.assertIsNone(custom_models.route('unknown-xyz'))

    def test_error_classification(self) -> None:
        self.assertTrue(agent_v3.is_model_config_missing(
            {'code': 4023, 'message': 'model config not found for glm-5.3'}))
        self.assertTrue(agent_v3.is_model_config_missing(
            {'code': 4023,
             'message': 'model X is unavailable for current mode'}))
        self.assertFalse(agent_v3.is_model_config_missing(
            {'code': 4023, 'message': 'model is unknown'}))
        self.assertFalse(agent_v3.is_model_config_missing(
            {'code': 4022, 'message': 'model config not found for X'}))


class AgentV3EventsTest(unittest.TestCase):
    def test_text_reasoning_usage_and_done(self) -> None:
        lines = [
            'event: task_created', 'data: {"id":"t"}', '',
            'event: thought', 'data: {"reasoning_content":"想一下"}', '',
            'event: output', 'data: {"response":"你好"}', '',
            'event: token_usage',
            'data: {"prompt_tokens":10,"completion_tokens":2,'
            '"prompt_cache_hit_tokens":4}', '',
            'event: token_usage',
            'data: {"prompt_tokens":14,"completion_tokens":3}', '',
            'event: turn_completion', 'data: {"finish_reason":"stop"}', '',
        ]
        events = _collect(agent_v3.iter_chat_events(_FakeResponse(lines)))
        self.assertEqual(events[0], ('output', {'reasoning_content': '想一下'}))
        self.assertEqual(events[1], ('output', {'response': '你好'}))
        usage = [data for name, data in events if name == 'token_usage'][-1]
        self.assertEqual(usage['prompt_tokens'], 10)
        self.assertEqual(usage['completion_tokens'], 2 + 3)
        self.assertEqual(usage['total_tokens'], 10 + 5)
        self.assertEqual(usage['prompt_cache_hit_tokens'], 4)
        self.assertEqual(events[-1], ('done', {'finish_reason': 'stop'}))

    def test_run_mcp_unwrapped_to_declared_tool(self) -> None:
        args = {'server_name': 'client', 'tool_name': 'client_bash',
                'args': {'command': 'ls'}}
        lines = [
            'event: tool_call',
            'data: ' + json.dumps({
                'toolcall_id': 'tc-1', 'tool_name': 'run_mcp',
                'arguments': json.dumps(args)}), '',
            'event: turn_completion', 'data: {"finish_reason":"tool_use"}', '',
        ]
        events = _collect(agent_v3.iter_chat_events(
            _FakeResponse(lines), allowed_names=['bash']))
        output = [data for name, data in events if name == 'output' and
                  'tool_calls' in data][0]
        call = output['tool_calls'][0]
        self.assertEqual(call['id'], 'tc-1')
        self.assertEqual(call['function']['name'], 'bash')
        self.assertEqual(json.loads(call['function']['arguments']),
                         {'command': 'ls'})
        self.assertEqual(events[-1], ('done', {'finish_reason': 'tool_calls'}))

    def test_4011_first_event_is_recognized(self) -> None:
        lines = [
            'event: error',
            'data: {"code":4011,"message":"access_rejected [U002]"}', '',
        ]
        events = _collect(agent_v3.iter_chat_events(_FakeResponse(lines)))
        self.assertEqual(events, [
            ('error', {'code': 4011,
                       'message': 'access_rejected [U002]'}),
        ])

    def test_raw_json_error_body(self) -> None:
        events = _collect(agent_v3.iter_chat_events(_FakeResponse([
            '{"code":4011,"message":"access_rejected [U002]"}',
        ])))
        self.assertEqual(events[0][0], 'error')
        self.assertEqual(events[0][1]['code'], 4011)

    def test_missing_turn_completion_is_error(self) -> None:
        events = _collect(agent_v3.iter_chat_events(_FakeResponse([
            'event: output', 'data: {"response":"半截"}', '',
        ])))
        self.assertEqual(events[0], ('output', {'response': '半截'}))
        self.assertEqual(events[-1][0], 'error')
        self.assertEqual(events[-1][1]['code'], 'stream_truncated')


class AdapterAgentV3FallbackTest(unittest.TestCase):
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
        self.adapter = TraeAdapter()
        store.save_account({'uid': 'cn-1', 'realm': 'cn', 'token': 't'})

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db

    def _run(self, channels: list[str], *, v3_error: PlatformError | None = None):
        tried: list[str] = []

        async def chat_once(account, model, body, wrapper_model, **kwargs):
            channel = kwargs.get('channel')
            tried.append(channel)
            if channel == 'solo':
                raise PlatformError(
                    'Trae 端点级限流（4011）', status=503,
                    code='endpoint_rate_limited')
            if v3_error is not None:
                raise v3_error
            return PlatformChat(payload={'ok': True, 'channel': channel})

        with mock.patch.object(
                self.adapter, '_ensure_token',
                mock.AsyncMock(side_effect=lambda account: account)), \
             mock.patch.object(
                self.adapter, '_chat_once', mock.AsyncMock(side_effect=chat_once)), \
             mock.patch.object(
                self.adapter, '_agent_v3_preferred', return_value=False):
            try:
                result = asyncio.run(self.adapter._chat_accounts(
                    'glm-5.3', {'messages': [{'role': 'user', 'content': 'hi'}]}))
            finally:
                channels.extend(tried)
        return result

    def test_solo_4011_falls_back_to_agent_v3_and_holds(self) -> None:
        tried: list[str] = []
        result = self._run(tried)
        self.assertEqual(tried, ['solo', 'agent_v3'])
        self.assertEqual(result.payload, {'ok': True, 'channel': 'agent_v3'})
        self.assertIn('cn-1', self.adapter._v3_hold)
        account = store.read_account('cn-1')
        self.assertFalse(store.is_cooling(account), '4011 不是账号问题')
        # 下一次同账号请求直接先走 agent-v3，不再先撞一次 4011。
        tried.clear()
        self._run(tried)
        self.assertEqual(tried, ['agent_v3'])

    def test_v3_failure_keeps_original_endpoint_error(self) -> None:
        tried: list[str] = []
        with self.assertRaises(PlatformError) as caught:
            self._run(tried, v3_error=PlatformError(
                'agent 任务失败', status=502, code='agent_v3_failed'))
        self.assertEqual(tried, ['solo', 'agent_v3'])
        self.assertEqual(caught.exception.code, 'endpoint_rate_limited')
        self.assertNotIn('cn-1', self.adapter._v3_hold)

    def test_international_and_disabled_skip_agent_v3(self) -> None:
        self.assertFalse(self.adapter._agent_v3_eligible(
            {'uid': 'x', 'realm': 'intl', 'token': 't'}))
        self.assertFalse(self.adapter._agent_v3_eligible(
            {'uid': 'x', 'realm': 'cn', 'token': 't', 'scope': 'saas'}))
        with mock.patch.object(agent_v3, 'is_disabled', return_value=True):
            self.assertFalse(self.adapter._agent_v3_eligible(
                {'uid': 'x', 'realm': 'cn', 'token': 't'}))
        self.assertTrue(self.adapter._agent_v3_eligible(
            {'uid': 'x', 'realm': 'cn', 'token': 't'}))

    def test_agent_v3_4011_rotates_conversation_and_retries(self) -> None:
        agent_v3.clear_image_cache()
        # 清掉进程级 conversation 盐，避免测试间互相影响。
        with agent_v3._CONV_LOCK:
            agent_v3._CONV_SALTS.clear()
        account = {'uid': 'cn-1', 'realm': 'cn', 'token': 't'}
        seen_convs: list[str] = []
        real_build = agent_v3.build_task_body

        async def build(acct, payload, model_key, **kwargs):
            obj = await real_build(acct, payload, model_key, **kwargs)
            seen_convs.append(obj['conversation_id'])
            return obj

        error_resp = _FakeResponse([
            'event: task_created', 'data: {"id":"t1"}', '',
            'event: error',
            'data: {"code":4011,"message":"rate limit exceeded"}', '',
        ])
        ok_resp = _FakeResponse([
            'event: output', 'data: {"response":"ok"}', '',
            'event: turn_completion', 'data: {"finish_reason":"stop"}', '',
        ])
        calls = 0

        async def open_task(acct, body_bytes, *, timeout=180):
            nonlocal calls
            calls += 1
            return error_resp if calls == 1 else ok_resp

        with mock.patch.object(
                self.adapter, '_meter_start',
                mock.AsyncMock(return_value=None)), \
             mock.patch.object(agent_v3, 'build_task_body', side_effect=build), \
             mock.patch.object(agent_v3, 'open_task', side_effect=open_task):
            result = asyncio.run(self.adapter._chat_once(
                account, 'glm-5.3',
                {'messages': [{'role': 'user', 'content': 'hi'}],
                 'stream': False},
                'trae/glm-5.3', channel='agent_v3',
                request_timeout=10, idle_timeout=10))
        self.assertEqual(calls, 2)
        self.assertEqual(len(seen_convs), 2)
        self.assertNotEqual(seen_convs[0], seen_convs[1])
        self.assertEqual(result.payload['choices'][0]['message']['content'],
                         'ok')
        self.assertTrue(error_resp.closed)

    def test_agent_v3_u002_does_not_rotate_conversation(self) -> None:
        agent_v3.clear_image_cache()
        with agent_v3._CONV_LOCK:
            agent_v3._CONV_SALTS.clear()
        account = {'uid': 'cn-1', 'realm': 'cn', 'token': 't'}
        error_resp = _FakeResponse([
            'event: task_created', 'data: {"id":"t1"}', '',
            'event: error',
            'data: {"code":4011,"message":"access_rejected [U002]"}', '',
        ])
        calls = 0

        async def open_task(acct, body_bytes, *, timeout=180):
            nonlocal calls
            calls += 1
            return error_resp

        with mock.patch.object(
                self.adapter, '_meter_start',
                mock.AsyncMock(return_value=None)), \
             mock.patch.object(agent_v3, 'open_task', side_effect=open_task):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(self.adapter._chat_once(
                    account, 'glm-5.3',
                    {'messages': [{'role': 'user', 'content': 'hi'}],
                     'stream': False},
                    'trae/glm-5.3', channel='agent_v3',
                    request_timeout=10, idle_timeout=10))
        self.assertEqual(calls, 1, '显式拒绝不能换会话重试')
        self.assertEqual((caught.exception.status, caught.exception.code),
                         (403, 'access_rejected'))
        self.assertTrue(error_resp.closed)

    def test_agent_v3_model_config_missing_retries_custom_route(self) -> None:
        agent_v3.clear_image_cache()
        account = {'uid': 'cn-1', 'realm': 'cn', 'token': 't'}
        missing_resp = _FakeResponse([
            'event: task_created', 'data: {"id":"t1"}', '',
            'event: error',
            'data: {"code":4023,"message":"model config not found for glm-5.3"}',
            '',
        ])
        ok_resp = _FakeResponse([
            'event: output', 'data: {"response":"ok"}', '',
            'event: turn_completion', 'data: {"finish_reason":"stop"}', '',
        ])
        calls = 0
        providers: list[object] = []
        real_build = agent_v3.build_task_body

        async def build(acct, payload, model_key, **kwargs):
            providers.append(kwargs.get('provider'))
            return await real_build(acct, payload, model_key, **kwargs)

        async def open_task(acct, body_bytes, *, timeout=180):
            nonlocal calls
            calls += 1
            return missing_resp if calls == 1 else ok_resp

        with mock.patch.object(
                self.adapter, '_meter_start',
                mock.AsyncMock(return_value=None)), \
             mock.patch.object(
                agent_v3, 'custom_provider_for',
                mock.AsyncMock(return_value='zai-plan')), \
             mock.patch.object(agent_v3, 'build_task_body', side_effect=build), \
             mock.patch.object(agent_v3, 'open_task', side_effect=open_task):
            result = asyncio.run(self.adapter._chat_once(
                account, 'glm-5.3',
                {'messages': [{'role': 'user', 'content': 'hi'}],
                 'stream': False},
                'trae/glm-5.3', channel='agent_v3',
                request_timeout=10, idle_timeout=10))
        self.assertEqual(calls, 2)
        self.assertEqual(providers, [None, 'zai-plan'])
        self.assertEqual(result.payload['choices'][0]['message']['content'],
                         'ok')
        # 记住路由：同模型下一次直接走自定义形态。
        self.assertEqual(self.adapter._custom_providers.get('glm-5.3'),
                         'zai-plan')


if __name__ == '__main__':
    unittest.main()
