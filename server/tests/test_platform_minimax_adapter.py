"""MiniMax Code 平台：账号存储、目录、翻译、适配器策略。

全部离线：OAuth / 对话 / 签到 / 积分都替换成假客户端，测的是
「上游字段 → token-farm 形状」的翻译与选号 / 轮换 / 降级策略。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx

from server import config, db
from server.platforms.base import PlatformError
from server.platforms.minimax import catalog, client, constants as C, store
from server.platforms.minimax import translate
from server.platforms.minimax.adapter import MinimaxAdapter, _amount

_ACCESS = 'access-token-abcdefghijklmnop'
_REFRESH = 'refresh-token-abcdefghijklmnop'


class MinimaxStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)

    def test_derive_uid_is_stable_and_realm_scoped(self) -> None:
        first = store.derive_uid('cn', _REFRESH)
        self.assertTrue(first.startswith('mm_'))
        self.assertEqual(first, store.derive_uid('cn', _REFRESH))
        self.assertNotEqual(first, store.derive_uid('global', _REFRESH))
        with self.assertRaises(ValueError):
            store.derive_uid('cn', '')

    def test_public_account_hides_tokens(self) -> None:
        saved = store.save_account({
            'uid': 'mm_1', 'realm': 'cn', 'token': _ACCESS,
            'refreshToken': _REFRESH, 'realUserID': 'u-1', 'email': 'a@b.c',
            'expiredAt': store.iso_from_epoch(time.time() + 3600),
        })
        public = store.public_account(saved)
        dumped = json.dumps(public, ensure_ascii=False)
        self.assertNotIn('abcdefghijklmnop', dumped)
        self.assertTrue(public['has_token'])
        self.assertTrue(public['has_refresh_token'])
        self.assertEqual(public['realm'], 'cn')
        self.assertEqual(public['realm_label'], '国内版')
        self.assertEqual(public['email'], 'a@b.c')
        # access token 只有约 1 小时且由适配器按需刷新：界面不能拿它判过期，
        # 否则闲置一小时的号全被标红。这个标记告诉前端改看 refreshExpiredAt。
        self.assertTrue(public['token_auto_refresh'])

    def test_safe_id_rejects_traversal(self) -> None:
        for bad in ('../x', 'a/b', 'a\\b', '', 'x' * 200):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    store.safe_id(bad)

    def test_weight_and_cooling_mutations(self) -> None:
        store.save_account({'uid': 'mm_1', 'realm': 'cn', 'refreshToken': _REFRESH})
        store.set_weight('mm_1', 2.5)
        self.assertEqual(store.read_account('mm_1')['weight'], 2.5)
        store.set_cooling('mm_1', time.time() + 60, 'test')
        self.assertTrue(store.is_cooling(store.read_account('mm_1')))
        store.clear_cooling('mm_1')
        self.assertFalse(store.is_cooling(store.read_account('mm_1')))

    def test_realm_aliases(self) -> None:
        self.assertEqual(store.normalize_realm('intl'), 'global')
        self.assertEqual(store.normalize_realm('com'), 'global')
        self.assertEqual(store.normalize_realm(''), 'cn')


class MinimaxCatalogTest(unittest.TestCase):
    def test_parse_live_models_keeps_order_and_metadata(self) -> None:
        payload = {'providers': [{
            'providerId': 'minimax',
            'config': {
                'model_order': ['MiniMax-M3', 'MiniMax-M2.7'],
                'models': {
                    'MiniMax-M3': {
                        'name': 'M3',
                        'limit': {'context': 512000, 'output': 128000},
                        'modalities': {'input': ['text', 'image']},
                        'thinking_config': {'mode': 'switchable'},
                        'thinking': {'effortOptions': ['low', 'high']},
                    },
                    'MiniMax-M2.7': {
                        'name': 'M2.7',
                        'limit': {'context': 200000, 'output': 128000},
                        'modalities': {'input': ['text']},
                        'thinking_config': {'mode': 'forced_off'},
                    },
                },
            },
        }]}
        models = catalog.parse_models(payload)
        self.assertEqual([m['id'] for m in models], ['MiniMax-M3', 'MiniMax-M2.7'])
        first = models[0]
        # 实测上限覆盖客户端的保守声明
        self.assertEqual(first['context_length'], 1048576)
        self.assertEqual(first['max_tokens'], 524288)
        self.assertEqual(first['modalities'], ['text', 'image'])
        self.assertEqual(first['efforts'], ['low', 'high'])
        self.assertTrue(first['reasoning'])
        self.assertFalse(models[1]['reasoning'])

    def test_parse_models_rejects_wrong_shape(self) -> None:
        self.assertEqual(catalog.parse_models({}), [])
        self.assertEqual(catalog.parse_models({'providers': []}), [])
        self.assertEqual(catalog.parse_models({'providers': [{'providerId': 'x'}]}), [])

    def test_parse_live_models_keeps_default_effort(self) -> None:
        """客户端把 `default` 也作为一个 effort；不要把它过滤掉。"""
        payload = {'providers': [{
            'providerId': 'minimax',
            'config': {
                'models': {
                    'MiniMax-M3.1-Flash': {
                        'thinking': {'effortOptions': ['default', 'low'],
                                     'defaultEffort': 'default'},
                        'thinking_config': {'mode': 'forced_on'},
                    },
                },
            },
        }]}
        models = catalog.parse_models(payload)
        self.assertEqual(models[0]['efforts'], ['default', 'low'])

    def test_parse_live_top_level_effort_options(self) -> None:
        """3.1.26 在线目录把档位放在顶层 `effort_options`（实测形状）。"""
        payload = {'providers': [{'providerId': 'minimax', 'config': {
            'model_order': ['MiniMax-M4'],
            'models': {'MiniMax-M4': {
                'name': 'M4',
                'reasoning': True,
                'limit': {'context': 400000, 'output': 128000},
                'effort_options': ['low', 'medium', 'high', 'xhigh',
                                   'max', 'default'],
                'thinking_config': {'mode': 'forced_on'},
            }},
        }}]}
        m4 = catalog.parse_models(payload)[0]
        self.assertEqual(m4['efforts'],
                         ['low', 'medium', 'high', 'xhigh', 'max', 'default'])
        self.assertEqual(m4['thinking_mode'], 'forced_on')

    def test_default_catalog_has_m3(self) -> None:
        models = catalog.default_models()
        ids = {m['id'] for m in models}
        self.assertIn('MiniMax-M3', ids)
        self.assertIn('MiniMax-M3.1-Flash', ids)
        # 3.1.26 客户端新增 M4（上下文可选 1M、输出 128K、档位同 M3.1-Flash）。
        self.assertIn('MiniMax-M4', ids)
        self.assertTrue(all(m['type'] == 'chat' for m in models))

    def test_parse_live_m4_keeps_limits_and_thinking_mode(self) -> None:
        payload = {'providers': [{
            'providerId': 'minimax',
            'config': {'models': {
                'MiniMax-M4': {
                    'name': 'M4',
                    'attachment': True,
                    'reasoning': True,
                    'modalities': {'input': ['text', 'image', 'video'],
                                   'output': ['text']},
                    'limit': {'context': 400000, 'output': 128000},
                    'contextWindowOptions': [400000, 1000000],
                    'thinking': {'effortOptions': ['default', 'low', 'high'],
                                 'defaultEffort': 'default'},
                    'thinking_config': {'mode': 'forced_on'},
                },
                'MiniMax-M3': {
                    'name': 'MiniMax-M3',
                    'limit': {'context': 512000, 'output': 128000},
                    'thinking_config': {'mode': 'switchable',
                                        'default_value': 'true'},
                },
            }},
        }]}
        by_id = {m['id']: m for m in catalog.parse_models(payload)}
        m4 = by_id['MiniMax-M4']
        # 上下文按客户端可选项取 1M；输出保留声明的 128K（没有实测更大值）。
        self.assertEqual(m4['context_length'], 1_000_000)
        self.assertEqual(m4['max_tokens'], 128_000)
        self.assertEqual(m4['thinking_mode'], 'forced_on')
        self.assertEqual(m4['efforts'], ['default', 'low', 'high'])
        self.assertEqual(m4['default_effort'], 'default')
        self.assertTrue(m4['reasoning'])
        self.assertEqual(by_id['MiniMax-M3']['thinking_mode'], 'switchable')
        self.assertEqual(by_id['MiniMax-M3']['efforts'], [])


class MinimaxTranslateTest(unittest.TestCase):
    def test_openai_request_to_anthropic(self) -> None:
        body = {
            'messages': [
                {'role': 'system', 'content': 'sys'},
                {'role': 'user', 'content': 'hi'},
                {'role': 'assistant', 'content': None, 'tool_calls': [{
                    'id': 'c1', 'type': 'function',
                    'function': {'name': 'f', 'arguments': '{"a": 1}'}},
                ]},
                {'role': 'tool', 'tool_call_id': 'c1', 'content': 'ok'},
                {'role': 'user', 'content': [
                    {'type': 'text', 'text': 'go'},
                    {'type': 'image_url', 'image_url': {
                        'url': 'data:image/png;base64,AAA'}},
                ]},
            ],
            'max_tokens': 10,
            'temperature': 0.2,
            'stop': ['x'],
            'tools': [{'type': 'function', 'function': {
                'name': 'f', 'parameters': {'type': 'object'}}}],
            'tool_choice': {'type': 'function', 'function': {'name': 'f'}},
        }
        out = translate.to_anthropic(body)
        self.assertEqual(out['system'], 'sys')
        self.assertEqual(out['max_tokens'], 10)
        self.assertEqual(out['stop_sequences'], ['x'])
        self.assertEqual(out['temperature'], 0.2)
        self.assertEqual(out['tools'][0]['name'], 'f')
        self.assertEqual(out['tool_choice'], {'type': 'tool', 'name': 'f'})
        roles = [m['role'] for m in out['messages']]
        self.assertEqual(roles, ['user', 'assistant', 'user'])
        assistant = out['messages'][1]['content'][0]
        self.assertEqual(assistant['type'], 'tool_use')
        self.assertEqual(assistant['input'], {'a': 1})
        user = out['messages'][2]['content']
        self.assertEqual(user[0]['type'], 'tool_result')
        self.assertEqual(user[1]['text'], 'go')
        self.assertEqual(user[2]['source']['type'], 'base64')

    def test_openai_request_clamps_max_tokens(self) -> None:
        out = translate.to_anthropic(
            {'messages': [{'role': 'user', 'content': 'hi'}],
             'max_tokens': 1_000_000}, output_cap=524288)
        self.assertEqual(out['max_tokens'], 524288)

    def test_reasoning_effort_maps_to_output_config(self) -> None:
        """OpenAI 的 `reasoning_effort` → 上游 `thinking` + `output_config.effort`。"""
        body = {'messages': [{'role': 'user', 'content': 'hi'}],
                'reasoning_effort': 'xhigh'}
        efforts = ['default', 'low', 'medium', 'high', 'xhigh', 'max']
        out = translate.to_anthropic(body, thinking_mode='forced_on',
                                     efforts=efforts)
        self.assertEqual(out['thinking'], {'type': 'adaptive'})
        self.assertEqual(out['output_config'], {'effort': 'xhigh'})
        self.assertNotIn('reasoning_effort', out)

    def test_minimal_effort_falls_back_to_low(self) -> None:
        out = translate.to_anthropic(
            {'messages': [{'role': 'user', 'content': 'hi'}],
             'reasoning': {'effort': 'minimal'}},
            thinking_mode='forced_on', efforts=['low', 'high'])
        self.assertEqual(out['output_config'], {'effort': 'low'})

    def test_none_effort_disables_thinking(self) -> None:
        out = translate.to_anthropic(
            {'messages': [{'role': 'user', 'content': 'hi'}],
             'reasoning_effort': 'none'},
            thinking_mode='switchable', efforts=[])
        self.assertEqual(out['thinking'], {'type': 'disabled'})
        self.assertNotIn('output_config', out)

    def test_unsupported_effort_is_not_forwarded(self) -> None:
        out = translate.to_anthropic(
            {'messages': [{'role': 'user', 'content': 'hi'}],
             'reasoning_effort': 'max'},
            thinking_mode='forced_on', efforts=['low', 'high'])
        self.assertNotIn('output_config', out)
        self.assertEqual(out['thinking'], {'type': 'adaptive'})

    def test_switchable_model_ignores_effort_without_options(self) -> None:
        """M3 只有开关、没有档位：档位不往下发，避免无意义的 output_config。"""
        out = translate.to_anthropic(
            {'messages': [{'role': 'user', 'content': 'hi'}],
             'reasoning_effort': 'high'},
            thinking_mode='switchable', efforts=[])
        self.assertEqual(out['thinking'], {'type': 'adaptive'})
        self.assertNotIn('output_config', out)

    def test_unknown_thinking_mode_keeps_payload_untouched(self) -> None:
        out = translate.to_anthropic(
            {'messages': [{'role': 'user', 'content': 'hi'}],
             'reasoning_effort': 'high'}, thinking_mode='')
        self.assertNotIn('thinking', out)
        self.assertNotIn('output_config', out)

    def test_anthropic_response_to_openai(self) -> None:
        response = {
            'id': 'msg_1',
            'content': [
                {'type': 'thinking', 'thinking': 'think'},
                {'type': 'text', 'text': 'hello'},
                {'type': 'tool_use', 'id': 't1', 'name': 'f', 'input': {'a': 1}},
            ],
            'stop_reason': 'tool_use',
            'usage': {'input_tokens': 3, 'output_tokens': 4,
                      'cache_read_input_tokens': 2},
        }
        out = translate.from_anthropic(response, 'minimaxcn/MiniMax-M3')
        message = out['choices'][0]['message']
        self.assertEqual(message['content'], 'hello')
        self.assertEqual(message['reasoning_content'], 'think')
        self.assertEqual(message['tool_calls'][0]['function']['name'], 'f')
        self.assertEqual(out['choices'][0]['finish_reason'], 'tool_calls')
        self.assertEqual(out['usage']['prompt_tokens'], 5)
        self.assertEqual(out['usage']['prompt_tokens_details']['cached_tokens'], 2)

    def test_stream_translator(self) -> None:
        usage: dict = {}
        translator = translate.StreamTranslator('minimaxcn/MiniMax-M3', usage)
        events = [
            {'type': 'message_start',
             'message': {'id': 'msg_1', 'usage': {'input_tokens': 5}}},
            {'type': 'content_block_start', 'index': 0,
             'content_block': {'type': 'text'}},
            {'type': 'content_block_delta', 'index': 0,
             'delta': {'type': 'text_delta', 'text': 'hi'}},
            {'type': 'content_block_start', 'index': 1,
             'content_block': {'type': 'tool_use', 'id': 't1', 'name': 'f'}},
            {'type': 'content_block_delta', 'index': 1,
             'delta': {'type': 'input_json_delta', 'partial_json': '{"a"'}},
            {'type': 'message_delta', 'delta': {'stop_reason': 'tool_use'},
             'usage': {'output_tokens': 7}},
        ]
        chunks = [chunk for event in events for chunk in translator.feed(event)]
        chunks += translator.finish()
        text = b''.join(translate.sse(c) for c in chunks).decode('utf-8')
        self.assertIn('"content": "hi"', text)
        self.assertIn('"name": "f"', text)
        self.assertIn('"finish_reason": "tool_calls"', text)
        self.assertEqual(usage['completion_tokens'], 7)
        self.assertEqual(usage['prompt_tokens'], 5)

    def test_stream_error_event(self) -> None:
        translator = translate.StreamTranslator('m', {})
        with self.assertRaises(translate._StreamError):
            translator.feed({'type': 'error', 'error': {'message': 'boom'}})


class MinimaxClientSigningTest(unittest.TestCase):
    def test_signed_request_is_deterministic(self) -> None:
        info = client.site('cn')
        url, headers, body = client.signed_request(
            info, C.IDENTITY_PATH, access='a', user_id='u1', now_ms=1700000000000)
        self.assertIsNone(body)
        self.assertIn('user_id=u1', url)
        self.assertIn('unix=1700000000000', url)
        self.assertEqual(len(headers['yy']), 32)
        self.assertEqual(len(headers['x-signature']), 32)
        self.assertEqual(headers['Authorization'], 'Bearer a')
        again = client.signed_request(
            info, C.IDENTITY_PATH, access='a', user_id='u1', now_ms=1700000000000)
        self.assertEqual(url, again[0])
        self.assertEqual(headers['yy'], again[1]['yy'])
        self.assertEqual(headers['x-signature'], again[1]['x-signature'])

    def test_matrix_request_uses_web_desktop_profile(self) -> None:
        """矩阵接口（工作区 / 会员）是桌面 Runtime 口径，与身份接口不同。"""
        url, _, body = client.matrix_request(
            client.site('cn'), C.WORKSPACE_PATH, access='a', user_id='u1',
            body={}, now_ms=1700000000000)
        self.assertIn('/matrix/api/v1/user/get_user_extra_info?', url)
        self.assertIn('device_platform=web', url)
        self.assertIn('client=desktop', url)
        self.assertIn('region=cn', url)
        self.assertIn('is_desktop=1', url)
        self.assertIn('user_id=u1', url)
        # 桌面 Runtime 的矩阵请求不带 os_name / browser_name。
        self.assertNotIn('os_name=', url)
        self.assertNotIn('browser_name=', url)
        self.assertEqual(body, '{}')

    def test_web_request_matches_renderer_params(self) -> None:
        """签到 / 积分明细走渲染进程口径：web + desktop + 真实 desktop_version。"""
        url, _, body = client.web_request(
            client.site('cn'), C.CHECKIN_STATUS_PATH, access='a', user_id='u1',
            query=dict(C.CHECKIN_QUERY), now_ms=1700000000000)
        self.assertIsNone(body)
        self.assertIn('device_platform=web', url)
        self.assertIn('client=desktop', url)
        self.assertIn('desktop_version=3.1.26', url)
        self.assertIn('os_name=', url)
        self.assertIn('browser_name=Chrome', url)
        self.assertIn('user_id=u1', url)
        # 渲染进程的稳定身份：uuid 与 8 位随机 device_id（不再是 '0'）。
        self.assertIn('uuid=', url)
        self.assertNotIn('device_id=0', url)
        match = re.search(r'device_id=(\d+)', url)
        self.assertIsNotNone(match)
        self.assertEqual(len(match.group(1)), 8)
        self.assertIn('browser_language=', url)
        self.assertIn('screen_width=1920', url)
        # 渲染进程的 web 口径不带 region（由域名决定）。
        self.assertNotIn('region=', url)
        again = client.web_request(
            client.site('cn'), C.CHECKIN_STATUS_PATH, access='a', user_id='u1',
            query=dict(C.CHECKIN_QUERY), now_ms=1700000000000)
        self.assertIn('uuid=', again[0])

    def test_plan_quota_fallback_sends_required_query(self) -> None:
        """coding_plan/remains 必须带 business=Agent&device_platform=desktop。"""
        urls: list[str] = []

        class FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, headers=None):
                urls.append(url)
                if C.PLAN_QUOTA_PATH in url:
                    return httpx.Response(404, text='not found')
                return httpx.Response(200, json={'model_remains': []})

        with mock.patch.object(config, 'http_client',
                               lambda *args, **kwargs: FakeClient()):
            asyncio.run(client.plan_quota('cn', 'a', 'g-1'))
        self.assertTrue(urls)
        self.assertIn(f'{C.PLAN_QUOTA_FALLBACK}?business=Agent'
                      '&device_platform=desktop', urls[-1])

    def test_parse_plan(self) -> None:
        windows = client.parse_plan({'model_remains': [{
            'model_name': 'general',
            'current_interval_status': 1,
            'current_interval_used_percent': 30,
            'current_interval_remaining_percent': 70,
            'end_time': 1765000000000,
            'current_weekly_status': 3,
        }]})
        self.assertEqual(len(windows), 2)
        self.assertEqual(windows[0]['name'], 'general')
        self.assertEqual(windows[0]['used_percent'], 30)
        self.assertEqual(windows[0]['resets_at'], 1765000000000)
        self.assertTrue(windows[1]['unlimited'])

    def test_parse_plan_from_counts_in_fallback_payload(self) -> None:
        """`coding_plan/remains` 的计数口径：`usage_count` 是剩余、`remains_time` 是时长。"""
        windows = client.parse_plan({'model_remains': [{
            'model_name': 'general',
            'current_interval_status': 1,
            'current_interval_total_count': 200,
            'current_interval_usage_count': 50,     # 剩余 50（不是已用）
            'remains_time': 3_600_000,
            'current_weekly_status': 1,
            'current_weekly_total_count': 1000,
            'current_weekly_usage_count': 1000,
        }]})
        self.assertEqual(len(windows), 2)
        interval = windows[0]
        self.assertEqual(interval['used_count'], 150)
        self.assertEqual(interval['total_count'], 200)
        self.assertEqual(interval['used_percent'], 75.0)
        self.assertEqual(interval['remaining_percent'], 25.0)
        self.assertGreater(interval['resets_at'], time.time() * 1000)
        self.assertEqual(windows[1]['used_percent'], 0.0)

    def test_amount_parsing(self) -> None:
        self.assertEqual(_amount('1,200.5'), 1200.5)
        self.assertEqual(_amount('-3', clamp=True), 0.0)
        self.assertIsNone(_amount('nope'))


class MinimaxAdapterTest(unittest.TestCase):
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
        self.adapter = MinimaxAdapter()
        # 本类不联网：`list_models()` 首次调用会尝试探测在线目录，CI 上真的
        # 能连通 MiniMax 时，线上目录会顶掉快照 —— 断言随上游增删模型而红
        # （v1.4.0 的 CI：线上已去掉 MiniMax-M3，多出 DeepSeek-Flash）。
        # 这里固定走离线快照，目录测试只验证「快照 → 公开模型」的映射。
        offline = mock.patch.object(self.adapter, '_implicit_live_allowed',
                                    return_value=False)
        offline.start()
        self.addCleanup(offline.stop)

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db

    def _seed(self, **overrides) -> dict:
        uid = str(overrides.pop('uid', 'mm_1'))
        data = {
            'uid': uid, 'realm': overrides.pop('realm', 'cn'),
            'token': overrides.pop('token', _ACCESS),
            'refreshToken': overrides.pop('refreshToken', _REFRESH),
            'realUserID': overrides.pop('realUserID', 'u-1'),
            'expiredAt': store.iso_from_epoch(time.time() + 3600),
        }
        data.update(overrides)
        store.save_account(data)
        return data

    # ── 导入 / 目录 ───────────────────────────────────────
    def test_import_derives_uid_and_hides_tokens(self) -> None:
        public = self.adapter.import_account({
            'realm': 'global', 'refresh_token': _REFRESH,
            'access_token': _ACCESS, 'expires_in': 3600,
        })
        self.assertTrue(public['uid'].startswith('mm_'))
        self.assertEqual(public['realm'], 'global')
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['refreshToken'], _REFRESH)
        self.assertNotIn(_REFRESH,
                         json.dumps(public, ensure_ascii=False))

    def test_import_requires_a_token(self) -> None:
        with self.assertRaises(PlatformError):
            self.adapter.import_account({'nickname': 'x'})

    def test_identity_keeps_uid_stable_across_token_rotation(self) -> None:
        first = self.adapter.import_account({
            'realm': 'cn', 'refresh_token': 'r-old', 'realUserID': 'u-9'})
        second = self.adapter.import_account({
            'realm': 'cn', 'refresh_token': 'r-new', 'realUserID': 'u-9'})
        self.assertEqual(first['uid'], second['uid'])
        self.assertEqual(store.read_account(first['uid'])['refreshToken'], 'r-new')

    def test_list_models_emits_both_realms(self) -> None:
        models = asyncio.run(self.adapter.list_models())
        ids = {m['id'] for m in models}
        self.assertIn('minimaxcn/MiniMax-M3', ids)
        self.assertIn('minimaxcom/MiniMax-M3', ids)
        self.assertTrue(all(m['platform'] == 'minimax' for m in models))
        self.assertIn('minimaxcn/MiniMax-M3', self.adapter.cached_model_ids())

    def test_list_models_exposes_efforts(self) -> None:
        """前端 `PlatformModel.efforts` 决定思考档位选择器；缺了等于没档位。"""
        models = asyncio.run(self.adapter.list_models())
        flash = next(m for m in models
                     if m['id'] == 'minimaxcn/MiniMax-M3.1-Flash')
        self.assertEqual(flash['efforts'],
                         ['default', 'low', 'medium', 'high', 'xhigh', 'max'])
        m4 = next(m for m in models if m['id'] == 'minimaxcn/MiniMax-M4')
        self.assertEqual(m4['context_window'], 1_000_000)
        self.assertEqual(m4['max_tokens'], 128_000)
        m3 = next(m for m in models if m['id'] == 'minimaxcn/MiniMax-M3')
        self.assertEqual(m3['efforts'], [])
        # G-P1-17：thinking_mode 透出给 /v1/models 的 can_disable_thinking 判定。
        self.assertEqual(flash['thinking_mode'], 'forced_on')
        self.assertEqual(m3['thinking_mode'], 'switchable')

    def test_list_models_prefers_live_catalog(self) -> None:
        live = [{'id': 'only-live', 'name': 'only', 'context_length': 10,
                 'max_tokens': 10, 'modalities': ['text']}]
        with mock.patch.object(self.adapter, '_live_models',
                               new=mock.AsyncMock(return_value=live)):
            models = asyncio.run(self.adapter.list_models(refresh=True))
        self.assertEqual({m['model_name'] for m in models}, {'only-live'})

    # ── 选号 ──────────────────────────────────────────────
    def test_candidates_filter_realm_and_skip_disabled(self) -> None:
        self._seed(uid='mm_1', realm='cn')
        self._seed(uid='mm_2', realm='global')
        self._seed(uid='mm_3', realm='cn', disabled=True)
        ids = [a['uid'] for a in self.adapter._candidates('cn')]
        self.assertEqual(ids, ['mm_1'])
        self.assertEqual([a['uid'] for a in self.adapter._candidates('global')],
                         ['mm_2'])

    def test_candidates_skip_checkin_only(self) -> None:
        self._seed(uid='mm_1', realm='cn')
        self._seed(uid='mm_2', realm='cn', checkinOnly=True)
        self.assertEqual([a['uid'] for a in self.adapter._candidates('cn')],
                         ['mm_1'])

    def test_checkin_only_state_roundtrip(self) -> None:
        """仅签到与完全停用互斥：开一个必须清掉另一个。"""
        self._seed(uid='mm_1', realm='cn')
        only = store.set_checkin_only('mm_1', True)
        self.assertTrue(only['checkin_only'])
        self.assertFalse(only['disabled'])

        frozen = store.set_disabled('mm_1', True, '完全停用')
        self.assertTrue(frozen['disabled'])
        self.assertFalse(frozen['checkin_only'])

        only_again = store.set_checkin_only('mm_1', True)
        self.assertTrue(only_again['checkin_only'])
        self.assertFalse(only_again['disabled'])

        off = store.set_checkin_only('mm_1', False)
        self.assertFalse(off['checkin_only'])

    def test_weights_rotate_first_choice(self) -> None:
        self._seed(uid='mm_1')
        self._seed(uid='mm_2')
        firsts = [self.adapter._candidates('cn')[0]['uid'] for _ in range(4)]
        self.assertEqual(sorted(firsts), ['mm_1', 'mm_1', 'mm_2', 'mm_2'])

    # ── token 轮换 ────────────────────────────────────────
    def test_refresh_rotates_and_persists_before_use(self) -> None:
        self._seed(token='', expiredAt='')
        calls: list[str] = []

        async def fake_refresh(realm, refresh, **kwargs):
            calls.append(refresh)
            return {'access_token': 'new-access', 'refresh_token': 'new-refresh',
                    'expires_in': 3600}

        with mock.patch.object(client, 'refresh_token', new=fake_refresh):
            token = asyncio.run(self.adapter._token_for(
                store.read_account('mm_1'), proxy=None))
        self.assertEqual(token, 'new-access')
        self.assertEqual(calls, [_REFRESH])
        raw = store.read_account('mm_1')
        self.assertEqual(raw['refreshToken'], 'new-refresh')
        self.assertEqual(raw['token'], 'new-access')
        # 换发后旧的 refresh 到期时间已作废：必须清掉，否则「按剩余寿命续期」
        # 会每小时都判成快过期，白白多轮换一轮一次性 token。
        self.assertEqual(raw['refreshExpiredAt'], '')

    def test_store_failure_keeps_rotated_token_in_memory(self) -> None:
        """落盘失败不能把刚换到的 token 丢掉：旧 refresh 已被上游作废。

        参考 @magpie-community/opencode-minimax-auth 0.2.10 / 0.2.11：
        保存失败时把新 token 留在内存继续用，而不是让下一次刷新再拿磁盘上
        那个已作废的 refresh token 去打上游（那会 invalid_grant 直接登出）。
        """
        self._seed(token='', expiredAt='')
        calls: list[str] = []
        real_patch = store.patch_account
        failed = {'n': 0}

        async def fake_refresh(realm, refresh, **kwargs):
            calls.append(refresh)
            return {'access_token': 'new-access', 'refresh_token': 'new-refresh',
                    'expires_in': 3600}

        def flaky_patch(uid, patch):
            if patch.get('token') and not failed['n']:
                failed['n'] += 1
                raise OSError('file is locked')
            return real_patch(uid, patch)

        with mock.patch.object(client, 'refresh_token', new=fake_refresh), \
                mock.patch.object(store, 'patch_account', new=flaky_patch):
            token = asyncio.run(self.adapter._token_for(
                store.read_account('mm_1'), proxy=None))
            self.assertEqual(token, 'new-access')
            # 磁盘仍是旧值；内存里必须还留着新 token，后续请求直接可用，
            # 不会再用旧的 refresh token 去换发。
            self.adapter._tokens.clear()
            again = asyncio.run(self.adapter._token_for(
                store.read_account('mm_1'), proxy=None))
        self.assertEqual(again, 'new-access')
        self.assertEqual(calls, [_REFRESH])

    def test_rotation_clears_stale_refresh_expiry(self) -> None:
        """旧 refresh token 的到期时间不能跟着新 token 一起留下。"""
        self._seed(token='', expiredAt='')
        store.patch_account('mm_1', {
            'refreshExpiredAt': store.iso_from_epoch(time.time() - 60)})

        async def fake_refresh(realm, refresh, **kwargs):
            return {'access_token': 'new-access', 'refresh_token': 'new-refresh',
                    'expires_in': 3600}

        with mock.patch.object(client, 'refresh_token', new=fake_refresh):
            asyncio.run(self.adapter._token_for(
                store.read_account('mm_1'), proxy=None))
        self.assertEqual(store.read_account('mm_1')['refreshExpiredAt'], '')

    def test_rotation_keeps_refresh_expiry_when_upstream_gives_it(self) -> None:
        """上游哪天回了 `refresh_expires_in`，就按它记，而不是一律清空。"""
        self._seed(token='', expiredAt='')

        async def fake_refresh(realm, refresh, **kwargs):
            return {'access_token': 'new-access', 'refresh_token': 'new-refresh',
                    'expires_in': 3600, 'refresh_expires_in': 30 * 86400}

        with mock.patch.object(client, 'refresh_token', new=fake_refresh):
            asyncio.run(self.adapter._token_for(
                store.read_account('mm_1'), proxy=None))
        expiry = store.epoch_from_iso(store.read_account('mm_1')['refreshExpiredAt'])
        self.assertGreater(expiry, time.time() + 29 * 86400)

    def test_valid_access_token_is_reused(self) -> None:
        self._seed()
        called = False

        async def fake_refresh(*args, **kwargs):
            nonlocal called
            called = True
            raise AssertionError('should not refresh')

        with mock.patch.object(client, 'refresh_token', new=fake_refresh):
            token = asyncio.run(self.adapter._token_for(
                store.read_account('mm_1'), proxy=None))
        self.assertEqual(token, _ACCESS)
        self.assertFalse(called)

    # ── 对话 ──────────────────────────────────────────────
    def test_chat_translates_and_clamps_max_tokens(self) -> None:
        self._seed()
        captured: dict = {}

        async def fake_chat(realm, token, body, **kwargs):
            captured['realm'] = realm
            captured['token'] = token
            captured.update(body)
            return {'id': 'msg_1', 'content': [{'type': 'text', 'text': 'ok'}],
                    'stop_reason': 'end_turn',
                    'usage': {'input_tokens': 1, 'output_tokens': 2}}

        with mock.patch.object(client, 'chat', new=fake_chat):
            result = asyncio.run(self.adapter.chat('MiniMax-M3', {
                'messages': [{'role': 'user', 'content': 'hi'}],
                'max_tokens': 1_000_000,
            }))
        self.assertEqual(captured['realm'], 'cn')
        self.assertEqual(captured['max_tokens'], C.OUTPUT_CAPS['MiniMax-M3'])
        self.assertEqual(result.model, 'minimaxcn/MiniMax-M3')
        self.assertEqual(result.realm, 'cn')
        self.assertEqual(result.payload['choices'][0]['message']['content'], 'ok')
        self.assertEqual(result.usage['completion_tokens'], 2)

    def test_chat_forwards_reasoning_effort(self) -> None:
        """对话必须把档位翻译成上游的 thinking / output_config。"""
        self._seed()
        captured: dict = {}

        async def fake_chat(realm, token, body, **kwargs):
            captured.update(body)
            return {'id': 'msg_1', 'content': [{'type': 'text', 'text': 'ok'}],
                    'stop_reason': 'end_turn',
                    'usage': {'input_tokens': 1, 'output_tokens': 1}}

        with mock.patch.object(client, 'chat', new=fake_chat):
            asyncio.run(self.adapter.chat('MiniMax-M4', {
                'messages': [{'role': 'user', 'content': 'hi'}],
                'reasoning_effort': 'high',
            }))
        self.assertEqual(captured['thinking'], {'type': 'adaptive'})
        self.assertEqual(captured['output_config'], {'effort': 'high'})
        self.assertNotIn('reasoning_effort', captured)

    def test_chat_retries_once_after_401_with_rotated_token(self) -> None:
        self._seed()
        tokens: list[str] = []

        async def fake_refresh(realm, refresh, **kwargs):
            return {'access_token': 't-new', 'refresh_token': 'r-new',
                    'expires_in': 3600}

        async def fake_chat(realm, token, body, **kwargs):
            tokens.append(token)
            if token == _ACCESS:
                raise PlatformError('token 失效', status=401,
                                    code='login_expired')
            return {'id': 'msg_1', 'content': [{'type': 'text', 'text': 'ok'}],
                    'stop_reason': 'end_turn'}

        with mock.patch.object(client, 'refresh_token', new=fake_refresh), \
                mock.patch.object(client, 'chat', new=fake_chat):
            result = asyncio.run(self.adapter.chat(
                'MiniMax-M3', {'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(tokens, [_ACCESS, 't-new'])
        self.assertEqual(result.payload['choices'][0]['message']['content'], 'ok')

    def test_streaming_relay_translates_sse(self) -> None:
        self._seed()

        class FakeResponse:
            def __init__(self) -> None:
                self.closed = False

            async def aiter_lines(self):
                for line in (
                    'event: message_start',
                    'data: {"type":"message_start","message":{"id":"msg_1",'
                    '"usage":{"input_tokens":2}}}',
                    '',
                    'data: {"type":"content_block_start","index":0,'
                    '"content_block":{"type":"text"}}',
                    '',
                    'data: {"type":"content_block_delta","index":0,'
                    '"delta":{"type":"text_delta","text":"hello"}}',
                    '',
                    'data: {"type":"message_delta",'
                    '"delta":{"stop_reason":"end_turn"},'
                    '"usage":{"output_tokens":3}}',
                    '',
                    'data: {"type":"message_stop"}',
                    '',
                ):
                    yield line

            async def aclose(self):
                self.closed = True

        response = FakeResponse()

        async def fake_open(*args, **kwargs):
            return response

        async def collect():
            result = await self.adapter.chat('MiniMax-M3', {
                'stream': True,
                'messages': [{'role': 'user', 'content': 'hi'}],
            })
            data = b''
            async for chunk in result.raw_stream:
                data += chunk
            return result, data

        with mock.patch.object(client, 'open_chat', new=fake_open):
            result, data = asyncio.run(collect())
        text = data.decode('utf-8')
        self.assertIn('"content": "hello"', text)
        self.assertIn('data: [DONE]', text)
        self.assertEqual(result.usage['completion_tokens'], 3)
        self.assertEqual(result.usage['prompt_tokens'], 2)
        self.assertIsNotNone(result.first_token_ms)
        self.assertTrue(response.closed)

    # ── 签到 / 积分 / 额度 ───────────────────────────────
    def test_checkin_claims_today_and_records_streak(self) -> None:
        self._seed()
        claimed: list[int] = []

        async def fake_status(realm, token, user_id, **kwargs):
            days = [{'day_no': i, 'status': 3 if i == 1 else (2 if i == 2 else 1),
                     'is_today': i == 2} for i in range(1, 8)]
            return {'days': days}

        async def fake_claim(realm, token, user_id, **kwargs):
            claimed.append(1)
            return {'claim_result': 1, 'points': 5}

        async def fake_ledger(realm, token, user_id, **kwargs):
            return [{'credit_type': 2, 'granted_amount': '100',
                     'remaining_amount': '80',
                     'expire_at_ms': (time.time() + 86400) * 1000}]

        with mock.patch.object(client, 'checkin_status', new=fake_status), \
                mock.patch.object(client, 'claim_checkin', new=fake_claim), \
                mock.patch.object(client, 'credit_details', new=fake_ledger):
            result = asyncio.run(self.adapter.checkin('mm_1'))
        self.assertTrue(result['ok'])
        self.assertTrue(result['checked_in'])
        self.assertFalse(result['already'])
        self.assertEqual(result['earned_credit'], 5)
        self.assertEqual(result['credits'], 80)
        self.assertEqual(result['streak'], 1)
        self.assertEqual(claimed, [1])
        self.assertEqual(store.read_account('mm_1')['checkin']['streak'], 1)

    def test_checkin_does_not_claim_when_already_done(self) -> None:
        self._seed()

        async def fake_status(realm, token, user_id, **kwargs):
            return {'days': [{'day_no': i, 'status': 3 if i == 1 else 1,
                              'is_today': i == 1} for i in range(1, 8)]}

        async def fail_claim(*args, **kwargs):
            raise AssertionError('already done should not claim')

        with mock.patch.object(client, 'checkin_status', new=fake_status), \
                mock.patch.object(client, 'claim_checkin', new=fail_claim), \
                mock.patch.object(client, 'credit_details', new=mock.AsyncMock(
                    return_value=[{'credit_type': 2, 'granted_amount': '10',
                                   'remaining_amount': '10',
                                   'expire_at_ms': (time.time() + 60) * 1000}])):
            result = asyncio.run(self.adapter.checkin('mm_1'))
        self.assertTrue(result['already'])
        self.assertEqual(result['earned_credit'], 0)

    def test_credits_sums_live_batches(self) -> None:
        self._seed()

        async def fake_ledger(realm, token, user_id, **kwargs):
            now_ms = time.time() * 1000
            return [
                {'credit_type': 2, 'granted_amount': '100',
                 'remaining_amount': '60', 'expire_at_ms': now_ms + 86_400_000},
                {'credit_type': 1, 'granted_amount': '1,200.5',
                 'remaining_amount': '-5', 'expire_at_ms': now_ms + 172_800_000},
                {'credit_type': 2, 'granted_amount': '9',
                 'remaining_amount': '9', 'expire_at_ms': now_ms - 1000},
            ]

        with mock.patch.object(client, 'credit_details', new=fake_ledger):
            out = asyncio.run(self.adapter.credits('mm_1'))
        self.assertEqual(out['credits'], 60)
        self.assertEqual(out['limit'], 1300.5)
        self.assertEqual(out['used'], 1240.5)
        self.assertEqual(out['unit'], 'credits')
        self.assertEqual(len(out['expires']), 1)
        # 到期明细的字段名 / 单位必须与前端 `PlatformCreditsExpiry` 一致：
        # `amount` = 该包剩余，`expire_at` = epoch 秒。写成 credits / 毫秒
        # 时界面「积分有效期」整列为空。
        pack = out['expires'][0]
        self.assertEqual(pack['amount'], 60)
        # epoch 秒（上游是毫秒）：与「一天后」相差不超过几秒，差 1000 倍会立刻暴露。
        self.assertAlmostEqual(pack['expire_at'], time.time() + 86400, delta=5)
        self.assertEqual(out['next_expire_at'], pack['expire_at'])

    def test_usage_collects_errors_without_raising(self) -> None:
        self._seed()

        async def fail(*args, **kwargs):
            raise PlatformError('登录态已失效', status=401,
                                code='login_expired')

        with mock.patch.object(client, 'credit_details', new=fail), \
                mock.patch.object(client, 'fetch_membership', new=fail):
            out = asyncio.run(self.adapter.usage('mm_1'))
        self.assertIsNone(out['session_usage'])
        codes = {item['code'] for item in out['errors']}
        self.assertIn('login_expired', codes)

    def test_usage_leaves_plan_unknown_when_membership_is_missing(self) -> None:
        """国际站会员接口 404：套餐留空，不能当成 Free 显示。"""
        self._seed(realm='global')

        async def empty_ledger(*args, **kwargs):
            return []

        async def no_membership(*args, **kwargs):
            return {}

        with mock.patch.object(client, 'credit_details', new=empty_ledger), \
                mock.patch.object(client, 'fetch_membership', new=no_membership):
            out = asyncio.run(self.adapter.usage('mm_1'))
        self.assertIsNone(out['entitlement'])
        self.assertNotIn('membership', {e['endpoint'] for e in out['errors']})


class MinimaxInternationalTest(unittest.TestCase):
    """国际站的两个已知上游差异：跨站 307 与会员接口 404。"""

    def test_cross_site_redirect_is_named_not_auth_failure(self) -> None:
        response = httpx.Response(
            307, headers={'location': 'https://agent.minimaxi.com/v1/api/user/info'})
        with self.assertRaises(PlatformError) as caught:
            client._guard_redirect(
                response, 'https://agent.minimax.io/v1/api/user/info',
                C.SITES['global'], '账号信息')
        error = caught.exception
        self.assertEqual(error.code, 'cross_site_redirect')
        self.assertEqual(error.status, 502)
        self.assertIn('agent.minimaxi.com', error.message)
        self.assertIn('代理', error.message)

    def test_same_host_redirect_is_left_alone(self) -> None:
        response = httpx.Response(
            307, headers={'location': '/v1/api/user/info'})
        client._guard_redirect(
            response, 'https://agent.minimax.io/v1/api/user/info',
            C.SITES['global'])

    def test_membership_404_on_both_matrix_endpoints_is_unknown(self) -> None:
        not_found = PlatformError('404 page not found', status=404,
                                  code='not_found')
        with mock.patch.object(client, 'account_call',
                               new=mock.AsyncMock(side_effect=[not_found, not_found])):
            result = asyncio.run(client.fetch_membership(
                'global', _ACCESS, 'u-1'))
        self.assertEqual(result, {})

    def test_membership_falls_back_to_direct_call_on_global(self) -> None:
        not_found = PlatformError('404 page not found', status=404,
                                  code='not_found')
        payload = {'has_token_plan': True, 'token_plan_tier': 'Max'}
        with mock.patch.object(client, 'account_call',
                               new=mock.AsyncMock(side_effect=[not_found, payload])):
            result = asyncio.run(client.fetch_membership(
                'global', _ACCESS, 'u-1'))
        self.assertTrue(result['subscribed'])
        self.assertEqual(result['tier'], 'Max')


if __name__ == '__main__':
    unittest.main()
