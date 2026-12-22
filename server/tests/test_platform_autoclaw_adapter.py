"""AutoClaw 协议层：区域、地址、签名、目录归一、错误分级与 JWT。

全部离线。当前只钉 `docs/autoclaw.md` 阶段 2 的纯函数；账号存储 / 登录 /
对话的适配器测试等阶段 3+ 落地后追加到本文件。

重点不是「抄参考实现的常量」，而是钉住三条容易回归的边界：

  · 国内账号面与推理面是两个域名，且两边都保留回退——不能按「一个区域
    只有一个域名」写死；
  · 国内 2.x 的 chat 路径官方**不带 `/v1`**，但两种写法都要保留；
  · `810000` 是**单模型额度耗尽**，只能冷却「账号 + 模型」，不能冻整号；
    `403` 是风控 / 指纹错误，也不能当会话失效。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from server import config, db
from server.platforms.base import PlatformError
from server.platforms.autoclaw import (
    catalog, client, constants as C, login, protocol as P, store)
from server.platforms.autoclaw.adapter import AutoclawAdapter, _stable_uuid
from server.platforms import settings as runtime_settings


def _jwt(claims: dict) -> str:
    header = base64.urlsafe_b64encode(
        json.dumps({'alg': 'none'}).encode()).rstrip(b'=').decode()
    body = base64.urlsafe_b64encode(
        json.dumps(claims).encode()).rstrip(b'=').decode()
    return f'{header}.{body}.sig'


def _exp(seconds: int = 3600) -> int:
    return int(time.time()) + seconds


class AutoclawRealmTest(unittest.TestCase):
    def test_normalize_realm_aliases(self) -> None:
        for value in ('cn', 'CN', 'china', 'domestic', '国内'):
            self.assertEqual(P.normalize_realm(value), 'cn', value)
        for value in ('global', 'intl', 'international', 'com', '海外', '国际'):
            self.assertEqual(P.normalize_realm(value), 'global', value)
        self.assertEqual(P.normalize_realm(''), C.DEFAULT_REALM)
        self.assertEqual(P.normalize_realm('nope'), C.DEFAULT_REALM)

    def test_cn_has_two_domains_with_fallbacks(self) -> None:
        # 主地址是 acceleration（实测 `agent-send-code` 只在这里成功）；
        # `autoglm-api` 保留成回退。
        self.assertEqual(P.account_hosts('cn')[0],
                         'https://autoglm-acceleration-api.zhipuai.cn')
        self.assertEqual(P.inference_hosts('cn')[0],
                         'https://autoglm-acceleration-api.zhipuai.cn')
        self.assertIn('https://autoglm-api.zhipuai.cn',
                      P.account_hosts('cn'))
        self.assertIn('https://autoglm-api.zhipuai.cn',
                      P.inference_hosts('cn'))

    def test_global_uses_one_domain(self) -> None:
        self.assertEqual(P.account_hosts('global'),
                         ('https://autoglm-api.autoglm.ai',))
        self.assertEqual(P.inference_hosts('global'),
                         ('https://autoglm-api.autoglm.ai',))
        self.assertEqual(P.catalog_hosts('global'),
                         ('https://autoglm-api.autoglm.ai',))

    def test_catalog_hosts_tries_inference_before_account(self) -> None:
        hosts = P.catalog_hosts('cn')
        self.assertEqual(hosts[0], 'https://autoglm-acceleration-api.zhipuai.cn')
        self.assertEqual(len(hosts), 2)

    def test_site_has_version_matrix(self) -> None:
        self.assertEqual(C.SITES['cn']['contract'], 'v2')
        self.assertEqual(C.SITES['global']['contract'], 'v1')
        # 官方 2.6.0 统一用 `official` 渠道标识（旧值 AutoClaw26 / AutoClaw4）。
        self.assertEqual(C.SITES['cn']['channel'], 'official')
        self.assertEqual(C.SITES['global']['channel'], 'official')
        self.assertEqual(C.SITES['cn']['version'], '2.6.0')

    def test_login_path_has_no_trailing_slash(self) -> None:
        # 带尾斜杠会被网关 307 重定向，响应体为空 → 「上游返回不是 JSON」。
        self.assertFalse(C.LOGIN_PATH.endswith('/'))
        self.assertEqual(C.LOGIN_PATH, '/userapi/v1/agent-login')
        self.assertEqual(C.SEND_CODE_PATH, '/userapi/v1/agent-send-code')


class AutoclawLoginRequestTest(unittest.TestCase):
    """登录 / 发码的请求体细节：实测这几项错一个就回 `400001`。"""

    def _capture(self, response_body: dict, *, call):
        seen: list[dict] = []

        async def fake_request(method, url, **kwargs):
            seen.append({'method': method, 'url': url, **kwargs})
            return _FakeResponse(200, response_body)

        with mock.patch.object(client, '_request', new=fake_request):
            out = asyncio.run(call())
        return seen, out

    def test_send_code_sends_non_empty_device_id(self) -> None:
        """`device_id` 为空时上游回 400001（不是「手机号有问题」）。"""
        seen, out = self._capture(
            {'code': 0, 'data': {'result': True, 'code': 'trace-1'}},
            call=lambda: client.send_code('cn', '13800000000', timeout=5))
        body = seen[0]['body']
        self.assertTrue(body['device_id'])
        self.assertEqual(body['phone'], '13800000000')
        self.assertEqual(body['source_id'], 'autoclaw')
        self.assertTrue(out['device_id'])

    def test_send_code_keeps_caller_device_id(self) -> None:
        seen, _ = self._capture(
            {'code': 0, 'data': {'result': True}},
            call=lambda: client.send_code('cn', '13800000000',
                                          device_id='dev-keep', timeout=5))
        self.assertEqual(seen[0]['body']['device_id'], 'dev-keep')

    def test_login_sends_code_as_number(self) -> None:
        """`code` 必须是 JSON 数字：传字符串上游回 400001。"""
        seen, _ = self._capture(
            {'code': 0, 'data': {'user_id': 'u1', 'access_token': 'a',
                                 'refresh_token': 'r'}},
            call=lambda: client.login('cn', '13800000000', '123456',
                                      device_id='dev-1', timeout=5))
        body = seen[0]['body']
        self.assertIsInstance(body['code'], int)
        self.assertEqual(body['code'], 123456)
        self.assertNotIn('platform', body)

    def test_login_fills_device_id_when_missing(self) -> None:
        """没带设备号时也要发一个非空值，否则上游 400001。"""
        seen, out = self._capture(
            {'code': 0, 'data': {'user_id': 'u1', 'access_token': 'a',
                                 'refresh_token': 'r'}},
            call=lambda: client.login('cn', '13800000000', '123456', timeout=5))
        self.assertTrue(seen[0]['body']['device_id'])
        self.assertTrue(out['device_id'])

    def test_login_rejects_bad_code_shape_before_request(self) -> None:
        seen: list[dict] = []

        async def fake_request(*args, **kwargs):
            seen.append(kwargs)
            return _FakeResponse(200, {})

        with mock.patch.object(client, '_request', new=fake_request):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(client.login('cn', '13800000000', '12345',
                                         timeout=5))
        self.assertEqual(ctx.exception.code, 'invalid_code')
        self.assertEqual(seen, [])


class _FakeResponse:
    """只实现 `client._json` 需要的两个属性。"""

    def __init__(self, status_code: int, payload: object) -> None:
        self.status_code = status_code
        self.headers: dict[str, str] = {}
        self._payload = payload

    @property
    def text(self) -> str:
        return json.dumps(self._payload)


class AutoclawUrlTest(unittest.TestCase):
    def test_join_normalizes_slashes(self) -> None:
        self.assertEqual(P.join('https://a/', '/x'), 'https://a/x')
        self.assertEqual(P.join('https://a', 'x'), 'https://a/x')
        self.assertEqual(P.join('https://a///', '///x'), 'https://a/x')
        self.assertEqual(P.join('', '/x'), '')
        self.assertEqual(P.join('https://a', ''), 'https://a')

    def test_chat_paths_keep_both_cn_forms(self) -> None:
        cn = P.chat_paths('cn')
        self.assertEqual(cn[0], C.CHAT_PATH_NO_V1)
        self.assertIn(C.CHAT_PATH, cn)
        self.assertEqual(P.chat_paths('global'), (C.CHAT_PATH,))

    def test_chat_url_uses_region_preference(self) -> None:
        self.assertTrue(P.chat_url('https://cn.example', 'cn')
                        .endswith(C.CHAT_PATH_NO_V1))
        self.assertTrue(P.chat_url('https://global.example', 'global')
                        .endswith(C.CHAT_PATH))

    def test_model_config_url(self) -> None:
        self.assertEqual(
            P.model_config_url('https://a/'),
            'https://a/autoclaw-proxy/proxy/autoclaw-model-config')

    def test_oauth_callback_rejects_unknown_vendor(self) -> None:
        self.assertEqual(
            P.oauth_callback_url(18432, 'zai'),
            'http://localhost:18432/auth/callback-zai')
        with self.assertRaises(ValueError):
            P.oauth_callback_url(18432, 'github')


class AutoclawSignatureTest(unittest.TestCase):
    TS = 1700000000

    def test_sign_is_md5_of_appid_ts_secret(self) -> None:
        expected = hashlib.md5(
            f'{C.APP_ID}&{self.TS}&{C.APP_SECRET}'.encode()).hexdigest()
        self.assertEqual(P.sign(self.TS), expected)

    def test_headers_are_region_aware(self) -> None:
        headers = P.signed_headers(realm='cn', timestamp=self.TS)
        self.assertEqual(headers['X-Auth-Appid'], C.APP_ID)
        self.assertEqual(headers['X-Auth-TimeStamp'], str(self.TS))
        self.assertEqual(headers['X-Auth-Sign'], P.sign(self.TS))
        self.assertEqual(headers['X-Version'], '2.6.0')
        self.assertEqual(headers['X-Channel'], 'official')
        self.assertEqual(headers['X-Product'], 'autoclaw')
        self.assertEqual(headers['X-Tm'], 'win')
        self.assertEqual(headers['User-Agent'], 'AutoClaw/2.6.0')
        # 官方身份网关不发这两个头。
        self.assertNotIn('X-Client-Type', headers)
        self.assertNotIn('X-Trace-Id', headers)

        global_headers = P.signed_headers(realm='global', timestamp=self.TS)
        self.assertEqual(global_headers['X-Version'], '1.18.1')
        self.assertEqual(global_headers['X-Channel'], 'official')

    def test_headers_allow_overrides(self) -> None:
        headers = P.signed_headers(
            realm='cn', timestamp=self.TS, version='1.18.5',
            channel='AutoClaw26', platform='linux-x64', lang='en-US',
            client_type='pc', trace_id='abc')
        self.assertEqual(headers['X-Version'], '1.18.5')
        self.assertEqual(headers['X-Channel'], 'AutoClaw26')
        self.assertEqual(headers['X-Tm'], 'linux')
        self.assertEqual(headers['X-Lang'], 'en-US')
        self.assertEqual(headers['User-Agent'], 'AutoClaw/1.18.5')
        # 显式传入才发。
        self.assertEqual(headers['X-Client-Type'], 'pc')
        self.assertEqual(headers['X-Trace-Id'], 'abc')

    def test_client_tm_aliases(self) -> None:
        self.assertEqual(P.client_tm('darwin'), 'mac')
        self.assertEqual(P.client_tm('macOS'), 'mac')
        self.assertEqual(P.client_tm('win32'), 'win')
        self.assertEqual(P.client_tm('linux-x64'), 'linux')
        self.assertEqual(P.client_tm('freebsd'), C.DEFAULT_TM)

    def test_bearer_headers_can_send_one_or_both(self) -> None:
        both = P.bearer_headers(' Bearer abc ')
        self.assertEqual(both['Authorization'], 'Bearer abc')
        self.assertEqual(both['X-Authorization'], 'Bearer abc')
        only_x = P.bearer_headers('abc', standard=False)
        self.assertNotIn('Authorization', only_x)
        self.assertEqual(only_x['X-Authorization'], 'Bearer abc')
        self.assertEqual(P.bearer_headers(''), {})


class AutoclawChatHeadersTest(unittest.TestCase):
    """国内 2.x 对话头对齐官方 2.6.0 的 `managed_model_gateway`。"""

    def test_cn_chat_headers_match_official_shape(self) -> None:
        headers = client.chat_headers(
            'cn', 'tok', 'zai_glm-5.3-flash',
            device_id='dev-1', session_id='11111111-2222-4333-8444-555555555555',
            agent_id='agent-1')
        self.assertEqual(headers['X-Client-Type'], C.CLIENT_TYPE)
        self.assertEqual(headers['x_trace_id'], C.TRACE_ID)
        self.assertEqual(headers['X-Request-Model'], 'zai_glm-5.3-flash')
        self.assertEqual(headers['X-Session-Id'],
                         '11111111-2222-4333-8444-555555555555')
        # 官方把同一个 physicalRequestId 写进这两个头。
        self.assertEqual(headers['X-Trace-Id'], headers['X-Request-Id'])
        self.assertEqual(str(uuid.UUID(headers['X-Request-Id'])),
                         headers['X-Request-Id'])
        # 官方对话头里没有这两个；带上只会扩大与官方的形态差异。
        self.assertNotIn('X-Device-Id', headers)
        self.assertNotIn('X-Agent-Id', headers)
        self.assertNotIn('X-Harness-Type', headers)
        self.assertEqual(headers['X-Authorization'], 'Bearer tok')

    def test_cn_request_id_is_fresh_per_call(self) -> None:
        first = client.chat_headers('cn', 'tok', 'zai_auto')
        second = client.chat_headers('cn', 'tok', 'zai_auto')
        self.assertNotEqual(first['X-Request-Id'], second['X-Request-Id'])

    def test_global_chat_headers_stay_on_v1_contract(self) -> None:
        headers = client.chat_headers(
            'global', 'tok', 'glm-4.6', device_id='dev-1',
            session_id='ignored', agent_id='ignored')
        self.assertEqual(headers['X-Request-Model'], 'glm-4.6')
        self.assertEqual(headers['X-Device-Id'], 'dev-1')
        self.assertNotIn('X-Client-Type', headers)
        self.assertNotIn('X-Trace-Id', headers)
        self.assertNotIn('X-Session-Id', headers)

    def test_stable_session_id_is_a_hyphenated_uuid(self) -> None:
        value = _stable_uuid('realm|account|conversation')
        self.assertEqual(str(uuid.UUID(value)), value)
        self.assertEqual(value, _stable_uuid('realm|account|conversation'))
        self.assertNotEqual(value, _stable_uuid('realm|account|other'))


class AutoclawChatBodyTest(unittest.TestCase):
    """国内 2.x 的 system 身份指纹 + max_tokens 剥离。"""

    def test_cn_prepends_harness_identity_before_user_messages(self) -> None:
        body = {'messages': [
            {'role': 'system', 'content': 'Reply in French only.'},
            {'role': 'user', 'content': 'hi'},
        ]}
        payload = client.prepare_chat_body('cn', body)
        self.assertEqual(payload['messages'][0]['role'], 'system')
        self.assertTrue(payload['messages'][0]['content'].startswith(
            'You are AutoClaw. Answer the user directly and concisely'))
        # 用户自己的消息原样保留在后面，内容不变。
        self.assertEqual(payload['messages'][1:], body['messages'])
        # 入参不被改写。
        self.assertEqual(len(body['messages']), 2)

    def test_cn_does_not_duplicate_identity(self) -> None:
        body = {'messages': [
            {'role': 'system', 'content': 'You are AutoClaw. Answer the user '
                                         'directly and concisely.'},
            {'role': 'user', 'content': 'hi'},
        ]}
        payload = client.prepare_chat_body('cn', body)
        self.assertEqual(payload['messages'], body['messages'])

    def test_cn_strips_max_tokens_family(self) -> None:
        payload = client.prepare_chat_body('cn', {
            'messages': [{'role': 'user', 'content': 'hi'}],
            'max_tokens': 128,
            'max_completion_tokens': 256,
            'max_output_tokens': 512,
        })
        for field in ('max_tokens', 'max_completion_tokens', 'max_output_tokens'):
            self.assertNotIn(field, payload)

    def test_global_keeps_body_and_max_tokens(self) -> None:
        body = {'messages': [{'role': 'user', 'content': 'hi'}],
                'max_tokens': 128}
        payload = client.prepare_chat_body('global', body)
        self.assertEqual(payload['messages'], body['messages'])
        self.assertEqual(payload['max_tokens'], 128)


class AutoclawJwtTest(unittest.TestCase):
    def test_claims_expiry_and_realm_hint(self) -> None:
        token = _jwt({'exp': 1700003600, 'source_id': 'agent-cn-1',
                      'device_id': 'dev-1'})
        self.assertEqual(P.jwt_claims(token)['device_id'], 'dev-1')
        self.assertEqual(P.token_expiry(token), 1700003600)
        self.assertEqual(P.realm_hint(token), 'cn')

    def test_bearer_prefix_is_accepted(self) -> None:
        token = _jwt({'exp': 1, 'source_id': 'agent'})
        self.assertEqual(P.token_expiry(f'Bearer {token}'), 1)

    def test_unknown_realm_is_none(self) -> None:
        self.assertIsNone(P.realm_hint(_jwt({'source_id': 'web'})))
        self.assertIsNone(P.realm_hint('not-a-jwt'))

    def test_malformed_tokens_return_empty(self) -> None:
        for token in ('', 'a.b.c', 'a.!!!.c', 'a.e30.c', 'only-one-part'):
            self.assertEqual(P.jwt_claims(token), {}, token)
            self.assertEqual(P.token_expiry(token), 0, token)
            self.assertIsNone(P.realm_hint(token), token)

    def test_non_numeric_exp_is_zero(self) -> None:
        self.assertEqual(P.token_expiry(_jwt({'exp': 'later'})), 0)
        self.assertEqual(P.token_expiry(_jwt({'exp': True})), 0)


class AutoclawCatalogTest(unittest.TestCase):
    def test_parse_top_level_models(self) -> None:
        payload = {'models': [{
            'id': 'zai_auto',
            'name': 'Auto',
            'tooltip': '自动选择',
            'contextWindow': 200000,
            'maxTokens': 32000,
            'reasoning': True,
            'input': ['text', 'image'],
            'creditConsumptionLevel': 2,
        }]}
        models = catalog.parse(payload, realm='cn')
        self.assertEqual(len(models), 1)
        item = models[0]
        self.assertEqual(item['id'], 'zai_auto')
        self.assertEqual(item['name'], 'Auto')
        self.assertEqual(item['tooltip'], '自动选择')
        self.assertEqual(item['context_length'], 200000)
        self.assertEqual(item['max_tokens'], 32000)
        self.assertEqual(item['modalities'], ['text', 'image'])
        self.assertTrue(item['reasoning'])
        self.assertTrue(item['attachment'])
        self.assertEqual(item['credit_level'], 2)
        self.assertEqual(item['realm'], 'cn')

    def test_parse_nested_data_models(self) -> None:
        payload = {'data': {'models': [{'id': 'glm-5.3'}]}}
        self.assertEqual([m['id'] for m in catalog.parse(payload)],
                         ['glm-5.3'])

    def test_parse_data_as_list(self) -> None:
        payload = {'data': [{'id': 'a'}, {'id': 'b'}]}
        self.assertEqual([m['id'] for m in catalog.parse(payload)],
                         ['a', 'b'])

    def test_parse_wrong_shape_returns_empty(self) -> None:
        for payload in ({}, {'data': 'x'}, {'models': 'x'}, None, 1):
            self.assertEqual(catalog.parse(payload), [], payload)

    def test_bad_entries_and_duplicates_are_dropped(self) -> None:
        models = catalog.normalize([
            {'id': 'a'},
            {'id': ''},
            'not-a-dict',
            {'id': 'A'},
            {'id': 'b'},
        ])
        self.assertEqual([m['id'] for m in models], ['a', 'b'])

    def test_snake_case_and_alternate_fields(self) -> None:
        models = catalog.normalize([{
            'id': 'x',
            'context_window': '128000',
            'max_output_tokens': 8192,
            'thinking': {'supported': True},
            'modalities': {'input': ['text', 'vision']},
            'tool_call': False,
            'attachment': False,
            'reasoning_efforts': ['low', 'high'],
        }])
        item = models[0]
        self.assertEqual(item['context_length'], 128000)
        self.assertEqual(item['max_tokens'], 8192)
        self.assertTrue(item['reasoning'])
        self.assertEqual(item['modalities'], ['text', 'image'])
        self.assertFalse(item['tool_call'])
        self.assertTrue(item['attachment'])
        self.assertEqual(item['efforts'], ['low', 'high'])

    def test_reasoning_defaults_to_false(self) -> None:
        self.assertFalse(catalog.normalize([{'id': 'x'}])[0]['reasoning'])

    def test_no_offline_snapshot(self) -> None:
        self.assertEqual(catalog.default_models(), [])


class AutoclawErrorTest(unittest.TestCase):
    def test_business_session_codes_disable_account(self) -> None:
        for code in (C.BIZ_NOT_LOGGED_IN, C.BIZ_AUTH_EXPIRED):
            failure = P.classify_error(200, body={'code': int(code)})
            self.assertIsNotNone(failure)
            self.assertEqual(failure.kind, P.KIND_SESSION)
            self.assertEqual(failure.status, 401)
            self.assertEqual(failure.code, 'login_expired')
            self.assertTrue(failure.disable_account)
            self.assertEqual(failure.biz_code, code)

    def test_model_quota_is_model_scoped_not_account_wide(self) -> None:
        failure = P.classify_error(403, biz_code=C.BIZ_MODEL_QUOTA)
        self.assertEqual(failure.kind, P.KIND_CREDIT)
        self.assertEqual(failure.status, 402)
        self.assertEqual(failure.code, 'model_quota_exhausted')
        self.assertTrue(failure.model_scoped)
        self.assertFalse(failure.disable_account)

    def test_http_401_is_session_dead(self) -> None:
        failure = P.classify_error(401, message='expired')
        self.assertEqual(failure.kind, P.KIND_SESSION)
        self.assertTrue(failure.disable_account)

    def test_http_402_is_credits(self) -> None:
        failure = P.classify_error(402, message='no money')
        self.assertEqual(failure.kind, P.KIND_CREDIT)
        self.assertEqual(failure.code, 'insufficient_credits')

    def test_429_carries_retry_after(self) -> None:
        failure = P.classify_error(429, message='slow down',
                                   retry_after='7.9')
        self.assertEqual(failure.kind, P.KIND_SOFT_RATE)
        self.assertEqual(failure.retry_after, 7)
        self.assertIsNone(P.classify_error(429).retry_after)

    def test_5xx_is_transient_and_mapped_to_502(self) -> None:
        failure = P.classify_error(503, message='upstream down')
        self.assertEqual(failure.kind, P.KIND_TRANSIENT)
        self.assertEqual(failure.status, 502)
        self.assertFalse(failure.disable_account)

    def test_403_is_blocked_not_session_dead(self) -> None:
        failure = P.classify_error(403, message='forbidden')
        self.assertEqual(failure.kind, P.KIND_BLOCKED)
        self.assertEqual(failure.code, 'forbidden')
        self.assertFalse(failure.disable_account)

    def test_other_4xx_is_client_error(self) -> None:
        failure = P.classify_error(
            422, body={'error': {'message': 'bad schema'}})
        self.assertEqual(failure.kind, P.KIND_CLIENT)
        self.assertEqual(failure.status, 422)
        self.assertEqual(failure.code, 'bad_request')
        self.assertEqual(failure.message, 'bad schema')

    def test_406_explains_shape_not_model_id(self) -> None:
        # 上游 406 的响应体通常为空；至少要告诉用户这多半不是模型 id 的问题。
        failure = P.classify_error(406)
        self.assertEqual(failure.kind, P.KIND_CLIENT)
        self.assertEqual(failure.status, 406)
        self.assertEqual(failure.code, 'bad_request')
        self.assertIn('406', failure.message)
        self.assertIn('不是', failure.message)
        self.assertIn('max_tokens', failure.message)
        # 上游给了文案时保留原文，不要吞掉。
        with_text = P.classify_error(406, message='forbidden')
        self.assertIn('forbidden', with_text.message)

    def test_dangerous_activity_is_blocked_even_on_http_200(self) -> None:
        failure = P.classify_error(
            200, body={'choices': [{'message': {
                'content': 'DANGEROUS_ACTIVITY_BLOCKED'}}]})
        self.assertEqual(failure.kind, P.KIND_BLOCKED)
        self.assertEqual(failure.status, 403)
        self.assertEqual(failure.code, 'content_blocked')

    def test_clean_2xx_is_not_an_error(self) -> None:
        self.assertIsNone(P.classify_error(200, body={'choices': []}))
        self.assertIsNone(P.classify_error(201))

    def test_biz_code_lookup_is_tolerant(self) -> None:
        self.assertEqual(P.biz_code_of({'data': {'code': '810000'}}), '810000')
        self.assertEqual(P.biz_code_of({'error': {'bizCode': 400000}}), '400000')
        self.assertEqual(P.biz_code_of({'result': {'code': 410000}}), '410000')
        # OpenAI 风格的字符串 code 不是业务码。
        self.assertEqual(P.biz_code_of({'error': {'code': 'invalid_key'}}), '')
        self.assertEqual(P.biz_code_of('not-a-dict'), '')

    def test_message_extraction(self) -> None:
        self.assertEqual(
            P.message_of({'error': {'message': 'boom'}}), 'boom')
        self.assertEqual(P.message_of({'message': 'boom'}), 'boom')
        self.assertEqual(P.message_of({'data': {'msg': 'boom'}}), 'boom')
        self.assertEqual(P.message_of('boom'), 'boom')
        self.assertEqual(P.message_of({}, fallback='fallback'), 'fallback')

    def test_dangerous_activity_marker_is_case_insensitive(self) -> None:
        self.assertTrue(P.is_dangerous_activity(
            {'message': 'dangerous_activity_blocked'}))
        self.assertFalse(P.is_dangerous_activity({'message': 'ok'}))

    def test_login_biz_code_gets_human_message(self) -> None:
        """上游登录失败只回 `{code:630202}`（没有 `msg`），不能只显示数字。"""
        with self.assertRaises(PlatformError) as ctx:
            client._check_envelope({'code': 630202}, '登录失败')
        self.assertIn('验证码不正确', ctx.exception.message)
        self.assertEqual(ctx.exception.status, 400)

        with self.assertRaises(PlatformError) as ctx:
            client._check_envelope({'code': 630201}, '登录失败')
        self.assertIn('验证码已过期', ctx.exception.message)

    def test_unknown_biz_code_still_shows_the_number(self) -> None:
        with self.assertRaises(PlatformError) as ctx:
            client._check_envelope({'code': 699999}, '登录失败')
        self.assertIn('699999', ctx.exception.message)

    def test_upstream_msg_wins_over_local_hint(self) -> None:
        with self.assertRaises(PlatformError) as ctx:
            client._check_envelope({'code': 630202, 'msg': '自定义文案'},
                                   '登录失败')
        self.assertIn('自定义文案', ctx.exception.message)


class AutoclawAdapterTest(unittest.TestCase):
    """适配器层：导入 / token 轮换 / 双区选号 / 冷却 / 签到 / 目录。

    全部离线：上游 HTTP 一律替换成假实现。钉住四件事：

      · refresh token 一次一换，刷新结果必须**先落盘再使用**；
      · 区域来自账号记录，`autoclawcn/` 只挑国内号、`autoclawcom/` 只挑国际号；
      · `810000` 只冷却「账号 + 模型」，同一账号的其它模型仍可选；
      · 国内站没有 `daily_signin` 时如实返回「没有可签到的任务」，不算失败。
    """

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._orig_db = config.DB_PATH
        config.DB_PATH = Path(self.tmp.name) / 'autoclaw.db'
        db._conn = None
        db.connect()
        for target, value in (('DATA_DIR', Path(self.tmp.name)),):
            patch = mock.patch.object(config, target, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.adapter = AutoclawAdapter()

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db

    def _seed(self, **overrides) -> dict:
        realm = str(overrides.pop('realm', 'cn'))
        uid = str(overrides.pop('uid', f'ac_{realm}_1'))
        access = overrides.pop(
            'accessToken', _jwt({'user_id': uid, 'exp': _exp()}))
        data = {
            'uid': uid,
            'realm': realm,
            'accessToken': access,
            'refreshToken': overrides.pop(
                'refreshToken', _jwt({'user_id': uid, 'exp': _exp(86400)})),
            'expiredAt': store.iso_from_epoch(time.time() + 3600),
        }
        data.update(overrides)
        store.save_account(data)
        return data

    # ── 导入 ──────────────────────────────────────────────
    def test_import_derives_stable_uid_from_identity(self) -> None:
        public = self.adapter.import_account({
            'realm': 'cn',
            'phone': '13800000000',
            'access_token': _jwt({'user_id': 'u-1', 'exp': _exp()}),
            'refresh_token': _jwt({'user_id': 'u-1', 'exp': _exp(86400)}),
        })
        self.assertTrue(public['uid'].startswith('ac_'))
        self.assertEqual(public['realm'], 'cn')
        # 换一枚 refresh 重新导入，仍是同一条账号（uid 不绑 refresh 哈希）。
        again = self.adapter.import_account({
            'realm': 'cn',
            'phone': '13800000000',
            'access_token': _jwt({'user_id': 'u-1', 'exp': _exp()}),
            'refresh_token': _jwt({'user_id': 'u-1', 'exp': _exp(86400),
                                   'jti': 'rotated'}),
        })
        self.assertEqual(public['uid'], again['uid'])

    def test_import_same_user_in_two_realms_is_two_accounts(self) -> None:
        cn = self.adapter.import_account({
            'realm': 'cn', 'phone': '13800000000',
            'access_token': _jwt({'user_id': 'u-1', 'exp': _exp()}),
        })
        gl = self.adapter.import_account({
            'realm': 'global', 'phone': '13800000000',
            'access_token': _jwt({'user_id': 'u-1', 'exp': _exp()}),
        })
        self.assertNotEqual(cn['uid'], gl['uid'])
        self.assertEqual(gl['realm'], 'global')

    def test_import_defaults_to_cn_and_rejects_empty(self) -> None:
        public = self.adapter.import_account({
            'access_token': _jwt({'user_id': 'u-2', 'exp': _exp()})})
        self.assertEqual(public['realm'], 'cn')
        with self.assertRaises(PlatformError):
            self.adapter.import_account({'name': 'nothing'})

    def test_import_keeps_device_id(self) -> None:
        public = self.adapter.import_account({
            'realm': 'cn', 'device_id': 'dev-keep-me',
            'access_token': _jwt({'user_id': 'u-3', 'exp': _exp()})})
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['deviceId'], 'dev-keep-me')
        self.assertEqual(public['fingerprint']['device_id'], 'dev-keep-me')

    def test_device_id_falls_back_to_derived_value(self) -> None:
        public = self.adapter.import_account({
            'realm': 'cn',
            'access_token': _jwt({'user_id': 'u-4', 'exp': _exp()})})
        raw = store.read_account(public['uid'])
        self.assertTrue(str(raw['deviceId']).startswith('ac-'))
        # 派生值是稳定的：重复读取不会每次换一个设备号。
        self.assertEqual(store.device_id_for(raw), raw['deviceId'])

    # ── token 轮换 ────────────────────────────────────────
    def test_refresh_rotates_and_persists_before_use(self) -> None:
        self._seed(accessToken='', expiredAt='',
                   refreshToken=_jwt({'user_id': 'u-1', 'exp': _exp(86400),
                                      'jti': 'old'}))
        new_access = _jwt({'user_id': 'u-1', 'exp': _exp()})

        async def fake_refresh(realm, refresh, **kwargs):
            self.assertEqual(realm, 'cn')
            self.assertEqual(kwargs.get('device_id'),
                             store.device_id_for(store.read_account('ac_cn_1')))
            return {'access_token': new_access,
                    'refresh_token': _jwt({'user_id': 'u-1',
                                           'exp': _exp(86400),
                                           'jti': 'new'}),
                    'expires_at': time.time() + 3600,
                    'refresh_expires_at': time.time() + 86400}

        with mock.patch.object(client, 'refresh', new=fake_refresh):
            token = asyncio.run(self.adapter._token_for(
                store.read_account('ac_cn_1'), proxy=None))
        self.assertEqual(token, new_access)
        raw = store.read_account('ac_cn_1')
        self.assertEqual(raw['accessToken'], new_access)
        # 新的 refresh 也落盘了（一次性 token：不落盘就等于丢链）。
        self.assertNotEqual(raw['refreshToken'], '')
        self.assertTrue(store.jwt_exp(raw['refreshToken']) > time.time())

    def test_refresh_without_refresh_lifetime_clears_stale_value(self) -> None:
        self._seed(accessToken='', expiredAt='',
                   refreshExpiredAt=store.iso_from_epoch(time.time() + 86400))

        async def fake_refresh(*args, **kwargs):
            return {'access_token': _jwt({'user_id': 'u-1', 'exp': _exp()}),
                    'refresh_token': _jwt({'user_id': 'u-1',
                                           'exp': _exp(86400)}),
                    'expires_at': time.time() + 3600,
                    'refresh_expires_at': 0}

        with mock.patch.object(client, 'refresh', new=fake_refresh):
            asyncio.run(self.adapter._token_for(
                store.read_account('ac_cn_1'), proxy=None))
        # 旧的 refreshExpiredAt 描述的是已经作废的那一枚，必须清掉。
        self.assertEqual(store.read_account('ac_cn_1')['refreshExpiredAt'], '')

    def test_refresh_401_marks_login_expired(self) -> None:
        self._seed(accessToken='', expiredAt='',
                   refreshToken=_jwt({'user_id': 'u-1', 'exp': _exp(86400)}))

        async def fake_refresh(*args, **kwargs):
            raise PlatformError('登录已失效', status=401, code='login_expired')

        with mock.patch.object(client, 'refresh', new=fake_refresh):
            with self.assertRaises(PlatformError):
                asyncio.run(self.adapter._token_for(
                    store.read_account('ac_cn_1'), proxy=None))
        self.assertEqual(store.read_account('ac_cn_1')['loginState'], '登录已失效')

    def test_missing_refresh_token_reports_relogin(self) -> None:
        self._seed(accessToken='', refreshToken='', expiredAt='')
        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(self.adapter._token_for(
                store.read_account('ac_cn_1'), proxy=None))
        self.assertEqual(ctx.exception.status, 401)

    def test_valid_access_token_is_reused_without_refresh(self) -> None:
        self._seed()

        async def boom(*args, **kwargs):
            raise AssertionError('不该刷新还有效的 access token')

        with mock.patch.object(client, 'refresh', new=boom):
            token = asyncio.run(self.adapter._token_for(
                store.read_account('ac_cn_1'), proxy=None))
        self.assertEqual(token, store.read_account('ac_cn_1')['accessToken'])

    # ── 选号 ──────────────────────────────────────────────
    def test_candidates_are_partitioned_by_realm(self) -> None:
        self._seed(uid='ac_cn_1', realm='cn')
        self._seed(uid='ac_gl_1', realm='global')
        cn = self.adapter._candidates('cn')
        gl = self.adapter._candidates('global')
        self.assertEqual([a['uid'] for a in cn], ['ac_cn_1'])
        self.assertEqual([a['uid'] for a in gl], ['ac_gl_1'])
        # 不带区域时两区都在池里。
        both = {a['uid'] for a in self.adapter._candidates(None)}
        self.assertEqual(both, {'ac_cn_1', 'ac_gl_1'})

    def test_disabled_and_checkin_only_accounts_are_skipped(self) -> None:
        self._seed(uid='ac_cn_1', realm='cn')
        self._seed(uid='ac_cn_2', realm='cn')
        self._seed(uid='ac_cn_3', realm='cn')
        store.set_disabled('ac_cn_2', True, '手动停用')
        store.set_checkin_only('ac_cn_3', True)
        names = [a['uid'] for a in self.adapter._candidates('cn')]
        self.assertEqual(names, ['ac_cn_1'])

    def test_no_account_error_names_the_realm(self) -> None:
        self._seed(uid='ac_cn_1', realm='cn')

        async def run():
            return await self.adapter.chat('glm-4.6', {
                'messages': [{'role': 'user', 'content': 'hi'}]},
                type('Ctx', (), {'realm': 'global'})())

        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(run())
        self.assertEqual(ctx.exception.code, 'no_account')
        self.assertIn('国际版', ctx.exception.message)

    # ── 冷却 ──────────────────────────────────────────────
    def test_model_quota_only_cools_one_model(self) -> None:
        self._seed(uid='ac_cn_1', realm='cn')
        exc = PlatformError('额度耗尽', status=402, code='model_quota_exhausted')
        failure = P.classify_error(200, biz_code=C.BIZ_MODEL_QUOTA)
        exc.failure = failure  # type: ignore[attr-defined]
        self.assertTrue(self.adapter._cool_down('ac_cn_1', exc, 'glm-4.6'))
        # 账号本身没被冻：其它模型仍然可选。
        self.assertEqual(
            [a['uid'] for a in self.adapter._candidates('cn', model='glm-4.6')],
            [])
        self.assertEqual(
            [a['uid'] for a in self.adapter._candidates('cn',
                                                        model='glm-4.5')],
            ['ac_cn_1'])
        self.assertFalse(store.is_cooling(store.read_account('ac_cn_1')))

    def test_403_switches_account_without_freezing(self) -> None:
        self._seed(uid='ac_cn_1', realm='cn')
        exc = PlatformError('风控', status=403, code='forbidden')
        self.assertTrue(self.adapter._cool_down('ac_cn_1', exc, 'glm-4.6'))
        self.assertFalse(store.is_cooling(store.read_account('ac_cn_1')))

    def test_402_cools_account(self) -> None:
        self._seed(uid='ac_cn_1', realm='cn')
        exc = PlatformError('余额不足', status=402, code='insufficient_credits')
        self.assertTrue(self.adapter._cool_down('ac_cn_1', exc, 'glm-4.6'))
        self.assertTrue(store.is_cooling(store.read_account('ac_cn_1')))

    def test_client_error_does_not_switch_account(self) -> None:
        self._seed(uid='ac_cn_1', realm='cn')
        exc = PlatformError('参数错误', status=400, code='bad_request')
        self.assertFalse(self.adapter._cool_down('ac_cn_1', exc, 'glm-4.6'))

    # ── 签到 ──────────────────────────────────────────────
    def test_checkin_without_daily_task_is_not_a_failure(self) -> None:
        self._seed(uid='ac_cn_1', realm='cn')

        async def no_card(*args, **kwargs):
            return {'known': False, 'visible': False}

        async def fake_tasks(*args, **kwargs):
            return [{'task_id': 'daily_inspiration_center', 'completed': False}]

        with mock.patch.object(client, 'checkin_card', new=no_card), \
                mock.patch.object(client, 'task_list', new=fake_tasks):
            out = asyncio.run(self.adapter.checkin('ac_cn_1'))
        self.assertTrue(out['ok'])
        self.assertFalse(out['checked_in'])
        self.assertIn('没有每日签到', out['message'])

    def test_checkin_uses_card_when_available(self) -> None:
        self._seed(uid='ac_cn_1', realm='cn')

        async def fake_card(*args, **kwargs):
            return {'known': True, 'visible': True, 'already': False,
                    'checked_in': False, 'claim_status': 'unclaimed',
                    'continuous_days': 3}

        async def fake_claim(*args, **kwargs):
            return {'ok': True, 'already': False, 'claimed': True,
                    'claimed_amount': 50.0, 'message': '签到成功'}

        async def fake_wallets(*args, **kwargs):
            return {'total': 500.0}

        with mock.patch.object(client, 'checkin_card', new=fake_card), \
                mock.patch.object(client, 'checkin_claim', new=fake_claim), \
                mock.patch.object(client, 'wallets', new=fake_wallets):
            out = asyncio.run(self.adapter.checkin('ac_cn_1'))
        self.assertTrue(out['checked_in'])
        self.assertEqual(out['earned_credit'], 50.0)
        self.assertEqual(out['credits'], 500.0)
        self.assertEqual(out['continuous_days'], 3)
        raw = store.read_account('ac_cn_1')
        self.assertEqual(raw['checkin']['last_result'], 'ok')
        self.assertEqual(raw['checkin']['continuous_days'], 3)

    def test_checkin_card_processing_skips_claim(self) -> None:
        """官方在 `claim_status=processing` 时不再提交领取，避免重复入账。"""
        self._seed(uid='ac_cn_1', realm='cn')

        async def fake_card(*args, **kwargs):
            return {'known': True, 'visible': True, 'already': False,
                    'checked_in': True, 'claim_status': 'processing',
                    'continuous_days': 4}

        async def boom(*args, **kwargs):
            raise AssertionError('处理中不该再打领取接口')

        async def fake_wallets(*args, **kwargs):
            return {'total': 10.0}

        with mock.patch.object(client, 'checkin_card', new=fake_card), \
                mock.patch.object(client, 'checkin_claim', new=boom), \
                mock.patch.object(client, 'wallets', new=fake_wallets):
            out = asyncio.run(self.adapter.checkin('ac_cn_1'))
        self.assertTrue(out['ok'])
        self.assertFalse(out['already'])
        self.assertIn('处理', out['message'])

    def test_checkin_unconfirmed_claim_is_not_recorded(self) -> None:
        """`result` 认不出时既不记成功也不记失败，避免把没到账记成已签。"""
        self._seed(uid='ac_cn_1', realm='cn')

        async def fake_card(*args, **kwargs):
            return {'known': True, 'visible': True, 'already': False,
                    'checked_in': False, 'claim_status': 'unclaimed',
                    'continuous_days': 1}

        async def fake_claim(*args, **kwargs):
            return {'ok': False, 'already': False, 'claimed': False,
                    'claimed_amount': 0.0, 'message': '签到结果未确认'}

        with mock.patch.object(client, 'checkin_card', new=fake_card), \
                mock.patch.object(client, 'checkin_claim', new=fake_claim):
            out = asyncio.run(self.adapter.checkin('ac_cn_1'))
        self.assertTrue(out['ok'])
        self.assertFalse(out['checked_in'])
        self.assertEqual(out['earned_credit'], 0)
        raw = store.read_account('ac_cn_1')
        self.assertNotEqual((raw.get('checkin') or {}).get('last_result'), 'ok')

    def test_checkin_card_already_claimed_skips_claim(self) -> None:
        self._seed(uid='ac_cn_1', realm='cn')

        async def fake_card(*args, **kwargs):
            return {'known': True, 'visible': True, 'already': True,
                    'checked_in': True, 'claim_status': 'claimed'}

        async def boom(*args, **kwargs):
            raise AssertionError('已领过不该再打领取接口')

        async def fake_wallets(*args, **kwargs):
            return {'total': 100.0}

        with mock.patch.object(client, 'checkin_card', new=fake_card), \
                mock.patch.object(client, 'checkin_claim', new=boom), \
                mock.patch.object(client, 'wallets', new=fake_wallets):
            out = asyncio.run(self.adapter.checkin('ac_cn_1'))
        self.assertTrue(out['already'])
        self.assertEqual(out['earned_credit'], 0)

    def test_checkin_completes_daily_task(self) -> None:
        self._seed(uid='ac_gl_1', realm='global')

        async def no_card(*args, **kwargs):
            return {'known': False, 'visible': False}

        async def fake_tasks(*args, **kwargs):
            return [{'task_id': 'daily_signin', 'completed': False}]

        async def fake_complete(*args, **kwargs):
            return {'ok': True, 'already': False, 'reward': 5.0,
                    'message': '签到成功'}

        async def fake_wallets(*args, **kwargs):
            return {'total': 120.0}

        with mock.patch.object(client, 'checkin_card', new=no_card), \
                mock.patch.object(client, 'task_list', new=fake_tasks), \
                mock.patch.object(client, 'checkin_task', new=fake_complete), \
                mock.patch.object(client, 'wallets', new=fake_wallets):
            out = asyncio.run(self.adapter.checkin('ac_gl_1'))
        self.assertTrue(out['checked_in'])
        self.assertEqual(out['earned_credit'], 5.0)
        self.assertEqual(out['credits'], 120.0)
        raw = store.read_account('ac_gl_1')
        self.assertEqual(raw['checkin']['last_result'], 'ok')

    def test_checkin_twice_is_idempotent(self) -> None:
        self._seed(uid='ac_gl_1', realm='global')

        async def no_card(*args, **kwargs):
            return {'known': False, 'visible': False}

        async def fake_tasks(*args, **kwargs):
            return [{'task_id': 'daily_signin', 'completed': True}]

        async def boom(*args, **kwargs):
            raise AssertionError('已完成时不该再打领取接口')

        async def fake_wallets(*args, **kwargs):
            return {'total': 100.0}

        with mock.patch.object(client, 'checkin_card', new=no_card), \
                mock.patch.object(client, 'task_list', new=fake_tasks), \
                mock.patch.object(client, 'checkin_task', new=boom), \
                mock.patch.object(client, 'wallets', new=fake_wallets):
            out = asyncio.run(self.adapter.checkin('ac_gl_1'))
        self.assertTrue(out['already'])
        self.assertEqual(out['earned_credit'], 0)

    # ── 目录 ──────────────────────────────────────────────
    def test_models_are_cached_per_realm(self) -> None:
        self._seed(uid='ac_cn_1', realm='cn')
        self._seed(uid='ac_gl_1', realm='global')

        async def fake_catalog(realm, access, **kwargs):
            return [{'id': f'{realm}-model', 'name': realm}]

        with mock.patch.object(client, 'fetch_catalog', new=fake_catalog):
            models = asyncio.run(self.adapter.list_models(refresh=True))
        ids = {m['id'] for m in models}
        self.assertIn('autoclawcn/cn-model', ids)
        self.assertIn('autoclawcom/global-model', ids)
        # 缓存按区域分开存：国内号拉不到时不会借国际的名单。
        self.assertIsNotNone(self.adapter._stored_models('cn'))
        self.assertIsNotNone(self.adapter._stored_models('global'))

    def test_missing_realm_catalog_stays_empty(self) -> None:
        self._seed(uid='ac_cn_1', realm='cn')

        async def fake_catalog(realm, access, **kwargs):
            if realm == 'global':
                raise PlatformError('无账号', status=401, code='login_expired')
            return [{'id': 'glm-4.6'}]

        with mock.patch.object(client, 'fetch_catalog', new=fake_catalog):
            models = asyncio.run(self.adapter.list_models(refresh=True))
        ids = {m['id'] for m in models}
        self.assertIn('autoclawcn/glm-4.6', ids)
        self.assertFalse(any(i.startswith('autoclawcom/') for i in ids))

    def test_unknown_model_is_rejected_when_catalog_cached(self) -> None:
        self._seed(uid='ac_cn_1', realm='cn')
        self.adapter._save_models('cn', catalog.normalize(
            [{'id': 'glm-4.6'}], realm='cn'))
        with self.assertRaises(PlatformError) as ctx:
            self.adapter._assert_known_model('glm-9.9', 'cn')
        self.assertEqual(ctx.exception.code, 'model_not_found')
        # 没缓存目录时不做本地判定（不能把好名字判错）。
        self.adapter._assert_known_model('glm-9.9', 'global')

    def test_upstream_model_has_no_alias(self) -> None:
        self.assertEqual(self.adapter.upstream_model(' glm-4.6 '), 'glm-4.6')
        self.assertEqual(self.adapter.upstream_model('default'), '')
        self.assertEqual(self.adapter.upstream_model(''), '')

    # ── 对话 ──────────────────────────────────────────────
    def test_non_stream_chat_returns_payload(self) -> None:
        self._seed(uid='ac_cn_1', realm='cn')

        async def fake_chat(realm, access, body, **kwargs):
            self.assertEqual(realm, 'cn')
            self.assertEqual(body['model'], 'glm-4.6')
            return {'id': 'x', 'choices': [{'message': {
                'role': 'assistant', 'content': 'hi'}}],
                'usage': {'prompt_tokens': 1, 'completion_tokens': 1}}

        with mock.patch.object(client, 'chat', new=fake_chat):
            out = asyncio.run(self.adapter.chat('glm-4.6', {
                'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(out.payload['choices'][0]['message']['content'], 'hi')
        self.assertEqual(out.realm, 'cn')
        self.assertEqual(out.model, 'autoclawcn/glm-4.6')

    def test_stream_relay_collects_usage(self) -> None:
        self._seed(uid='ac_cn_1', realm='cn')

        class FakeResponse:
            closed = False

            async def aclose(self) -> None:
                FakeResponse.closed = True

        async def fake_open(*args, **kwargs):
            return FakeResponse()

        async def fake_chunks(_response):
            yield {'choices': [{'delta': {'role': 'assistant'}}]}
            yield {'choices': [{'delta': {'content': 'he'}}]}
            yield {'choices': [{'delta': {'content': 'llo'}}],
                   'usage': {'prompt_tokens': 3, 'completion_tokens': 2}}

        async def run():
            with mock.patch.object(client, 'open_chat', new=fake_open), \
                    mock.patch.object(client, 'iter_chunks', new=fake_chunks):
                chat = await self.adapter.chat('glm-4.6', {
                    'messages': [{'role': 'user', 'content': 'hi'}],
                    'stream': True})
                chunks = [c async for c in chat.stream]
                await chat.aclose()
                return chunks, chat

        chunks, chat = asyncio.run(run())
        text = ''.join((c['choices'][0]['delta'].get('content') or '')
                       for c in chunks)
        self.assertEqual(text, 'hello')
        self.assertEqual(chat.usage['completion_tokens'], 2)
        self.assertTrue(FakeResponse.closed)

    def test_empty_stream_is_reported_as_error(self) -> None:
        self._seed(uid='ac_cn_1', realm='cn')

        class FakeResponse:
            async def aclose(self) -> None:
                return None

        async def fake_open(*args, **kwargs):
            return FakeResponse()

        async def fake_chunks(_response):
            yield {'choices': [{'delta': {'role': 'assistant'}}]}

        async def run():
            with mock.patch.object(client, 'open_chat', new=fake_open), \
                    mock.patch.object(client, 'iter_chunks', new=fake_chunks):
                chat = await self.adapter.chat('glm-4.6', {
                    'messages': [{'role': 'user', 'content': 'hi'}],
                    'stream': True})
                return [c async for c in chat.stream]

        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(run())
        self.assertEqual(ctx.exception.code, 'empty_response')

    # ── 积分 ──────────────────────────────────────────────
    def test_credits_reads_wallet_total_and_caches(self) -> None:
        self._seed(uid='ac_cn_1', realm='cn')
        calls = {'n': 0}

        async def fake_wallets(*args, **kwargs):
            calls['n'] += 1
            return {'total': 88.0}

        with mock.patch.object(client, 'wallets', new=fake_wallets):
            first = asyncio.run(self.adapter.credits('ac_cn_1'))
            second = asyncio.run(self.adapter.credits('ac_cn_1'))
        self.assertEqual(first['credits'], 88.0)
        self.assertEqual(second['credits'], 88.0)
        self.assertEqual(calls['n'], 1)

    def test_capabilities_are_declared(self) -> None:
        adapter = self.adapter
        self.assertTrue(adapter.realm_aware)
        self.assertTrue(adapter.supports_web_login)
        self.assertTrue(adapter.supports_checkin)
        self.assertTrue(adapter.supports_tasks())
        self.assertFalse(adapter.supports_cookie_import)
        # 本机客户端导入（Electron safeStorage 信封）：已实现，登录器据此显示
        # 「从本机导入」按钮。
        self.assertTrue(callable(getattr(adapter, 'import_from_desktop', None)))
        self.assertTrue(callable(getattr(adapter, 'import_local_bundle', None)))
        self.assertTrue(callable(getattr(adapter, 'local_import_spec', None)))
        # 路由按 `hasattr` 判断两条登录路径：短信 + 粘回调都必须有。
        for name in ('login_start', 'login_poll', 'login_cancel',
                     'login_send_code', 'login_submit_code',
                     'login_submit_callback'):
            self.assertTrue(callable(getattr(adapter, name, None)), name)
        caps = runtime_settings.capabilities('autoclaw')
        self.assertTrue(caps['max_accounts_try'])
        self.assertFalse(caps['min_credits'])

    # ── 任务面板：邀请码 / 兑换码 ─────────────────────────
    def test_task_status_reads_card_activity_and_entry(self) -> None:
        self._seed(uid='ac_cn_1', realm='cn')

        async def fake_card(*args, **kwargs):
            return {'known': True, 'visible': True, 'already': False,
                    'checked_in': False, 'claim_status': 'unclaimed',
                    'claimable_amount': 30, 'daily_amount': 10,
                    'continuous_days': 2, 'biz_date': '2026-11-30'}

        async def fake_activities(*args, **kwargs):
            return [{'activity_id': 'autoclaw_fission', 'active': True,
                     'placements': ['point_detail_page']}]

        async def fake_entry(*args, **kwargs):
            return {'activity_id': 'autoclaw_fission',
                    'url_template': 'https://x/invite?act={{activity_id}}',
                    'url': 'https://x/invite?act=autoclaw_fission',
                    'text': '邀请好友'}

        with mock.patch.object(client, 'checkin_card', new=fake_card), \
                mock.patch.object(client, 'fission_activities',
                                  new=fake_activities), \
                mock.patch.object(client, 'invite_entry', new=fake_entry):
            out = asyncio.run(self.adapter.task_status('ac_cn_1'))
        self.assertEqual(out['uid'], 'ac_cn_1')
        self.assertTrue(out['activation']['has_activity'])
        self.assertEqual(out['activation']['activity']['activity_id'],
                         'autoclaw_fission')
        self.assertEqual(out['invite_entry']['activity_id'],
                         'autoclaw_fission')
        self.assertFalse(out['checkin']['already'])
        self.assertEqual(out['checkin']['continuous_days'], 2)
        self.assertEqual(out['errors'], [])

    def test_task_status_tolerates_endpoint_failures(self) -> None:
        self._seed(uid='ac_cn_1', realm='cn')

        async def broken(*args, **kwargs):
            raise PlatformError('读不到', status=502, code='upstream_error')

        async def fake_activities(*args, **kwargs):
            return [{'activity_id': 'autoclaw_fission', 'active': False}]

        with mock.patch.object(client, 'checkin_card', new=broken), \
                mock.patch.object(client, 'fission_activities',
                                  new=fake_activities), \
                mock.patch.object(client, 'invite_entry', new=broken):
            out = asyncio.run(self.adapter.task_status('ac_cn_1'))
        endpoints = {e['endpoint'] for e in out['errors']}
        self.assertIn('checkin/card', endpoints)
        self.assertIn('invite/entry', endpoints)
        # 活动本身读到了，仍然展示。
        self.assertFalse(out['activation']['has_activity'])

    def test_task_status_feeds_uid_and_activities_to_entry(self) -> None:
        """邀请入口要拿活动 id 和 userId 填模板，且不能把活动接口打两次。"""
        self._seed(uid='ac_cn_1', realm='cn', userId='u-777')
        seen: dict = {}
        activity_calls = []

        async def fake_card(*args, **kwargs):
            return {'known': False, 'visible': False}

        async def fake_activities(*args, **kwargs):
            activity_calls.append(1)
            return [{'activity_id': 'autoclaw_fission', 'active': True,
                     'placements': ['point_detail_page']}]

        async def fake_entry(realm, access='', **kwargs):
            seen.update(kwargs)
            return {}

        with mock.patch.object(client, 'checkin_card', new=fake_card), \
                mock.patch.object(client, 'fission_activities',
                                  new=fake_activities), \
                mock.patch.object(client, 'invite_entry', new=fake_entry):
            asyncio.run(self.adapter.task_status('ac_cn_1'))
        self.assertEqual(seen.get('uid'), 'u-777')
        self.assertEqual([a['activity_id'] for a in seen.get('activities') or []],
                         ['autoclaw_fission'])
        self.assertEqual(len(activity_calls), 1)

    def test_bind_invite_posts_fixed_activity(self) -> None:
        self._seed(uid='ac_cn_1', realm='cn')
        calls: list[dict] = []

        async def fake_bind(realm, access, code, **kwargs):
            calls.append({'realm': realm, 'code': code, **kwargs})
            return {'bound': True, 'invite_code': code,
                    'message': '邀请关系已绑定'}

        async def fake_card(*args, **kwargs):
            return {'known': False, 'visible': False}

        async def fake_activities(*args, **kwargs):
            return []

        async def fake_entry(*args, **kwargs):
            return {}

        with mock.patch.object(client, 'bind_invite_code', new=fake_bind), \
                mock.patch.object(client, 'checkin_card', new=fake_card), \
                mock.patch.object(client, 'fission_activities',
                                  new=fake_activities), \
                mock.patch.object(client, 'invite_entry', new=fake_entry):
            out = asyncio.run(self.adapter.run_task(
                'ac_cn_1', 'bind_invite', invite_code='  ABC123 '))
        self.assertTrue(out['ok'])
        self.assertEqual(out['action'], 'bind_invite')
        self.assertEqual(out['invite_code'], 'ABC123')
        self.assertEqual(calls[0]['code'], 'ABC123')
        self.assertTrue(calls[0]['device_id'])

    def test_bind_invite_rejection_is_a_client_error(self) -> None:
        self._seed(uid='ac_cn_1', realm='cn')

        async def fake_bind(*args, **kwargs):
            exc = PlatformError('邀请码无效', status=400, code='biz_error')
            exc.failure = P.Failure(P.KIND_CLIENT, 400, 'biz_error',
                                    '邀请码无效', biz_code='630301')
            raise exc

        with mock.patch.object(client, 'bind_invite_code', new=fake_bind):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter.run_task(
                    'ac_cn_1', 'bind_invite', invite_code='BAD'))
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(ctx.exception.code, 'invite_rejected')

    def test_bind_invite_requires_code(self) -> None:
        self._seed(uid='ac_cn_1', realm='cn')
        with self.assertRaises(PlatformError):
            asyncio.run(self.adapter.run_task('ac_cn_1', 'bind_invite'))

    def test_run_task_rejects_unknown_action(self) -> None:
        self._seed(uid='ac_cn_1', realm='cn')
        with self.assertRaises(PlatformError):
            asyncio.run(self.adapter.run_task('ac_cn_1', 'nope'))

    def test_redeem_calls_upstream_and_refreshes(self) -> None:
        self._seed(uid='ac_cn_1', realm='cn')

        async def fake_redeem(realm, access, code, **kwargs):
            return {'ok': True, 'amount': 100, 'message': '兑换成功'}

        async def fake_card(*args, **kwargs):
            return {'known': False, 'visible': False}

        async def fake_activities(*args, **kwargs):
            return []

        async def fake_entry(*args, **kwargs):
            return {}

        with mock.patch.object(client, 'redeem_code', new=fake_redeem), \
                mock.patch.object(client, 'checkin_card', new=fake_card), \
                mock.patch.object(client, 'fission_activities',
                                  new=fake_activities), \
                mock.patch.object(client, 'invite_entry', new=fake_entry):
            out = asyncio.run(self.adapter.run_task(
                'ac_cn_1', 'redeem', code='GIFT-1'))
        self.assertTrue(out['ok'])
        self.assertEqual(out['action'], 'redeem')
        self.assertTrue(out['desc'])


class AutoclawClientConfigTest(unittest.TestCase):
    """`conf-get` 是邀请入口的唯一来源，`promotion-config` 不是。

    上游 `data.value` 是一段 **JSON 字符串**，解析后才拿得到
    `settings_page.value.credits.invite_fission.url`。这两点都容易写错，
    所以单独钉住。
    """

    def _conf_payload(self, url: str = '') -> dict:
        value = {
            'settings_page': {
                'desc': '设置页相关配置',
                'value': {'credits': {
                    'source_desc': {'paid': '会员'},
                    'invite_fission': {'url': url},
                }},
            },
        }
        return {'code': 0, 'msg': 'SUCCESS',
                'data': {'key': C.CONF_GET_KEY,
                         'value': json.dumps(value, ensure_ascii=False)}}

    def test_client_config_parses_json_string_value(self) -> None:
        seen: list[dict] = []

        async def fake_request(method, realm, path, access, **kwargs):
            seen.append({'method': method, 'path': path, 'access': access,
                         **kwargs})
            return self._conf_payload('https://x/i?a={{activity_id}}')

        with mock.patch.object(client, '_account_request', new=fake_request):
            config = asyncio.run(client.client_config(
                'cn', device_id='dev-1', timeout=5))
        self.assertEqual(seen[0]['path'], C.CONF_GET_PATH)
        self.assertEqual(seen[0]['access'], '')
        self.assertEqual(seen[0]['body']['key'], C.CONF_GET_KEY)
        self.assertEqual(seen[0]['body']['app'], C.CONF_GET_APP)
        self.assertIn('settings_page', config)

    def test_invite_entry_renders_all_official_placeholders(self) -> None:
        template = ('https://autoglm.zhipuai.cn/misc/autoclaw-invite'
                    '?activity_id={{activity_id}}&channel=fission'
                    '&target_app={{name}}&target_app_version={{version}}'
                    '&os={{os}}&autoglm_user_id={{userId}}'
                    '&autoglm_token={{token}}&unknown={{unknown}}')

        async def fake_request(method, realm, path, access, **kwargs):
            return self._conf_payload(template)

        async def fake_activities(*args, **kwargs):
            return [{'activity_id': 'autoclaw_fission',
                     'placements': ['point_detail_page']}]

        with mock.patch.object(client, '_account_request', new=fake_request), \
                mock.patch.object(client, 'fission_activities',
                                  new=fake_activities):
            entry = asyncio.run(client.invite_entry(
                'cn', 'tok-1', device_id='dev-1', timeout=5,
                uid='u-42'))
        self.assertEqual(entry['activity_id'], 'autoclaw_fission')
        url = entry['url']
        self.assertIn('activity_id=autoclaw_fission', url)
        # 官方 renderUrlTemplate 会把已知占位符全部渲染（含本人 token）。
        self.assertIn('target_app=autoclaw', url)
        self.assertIn('target_app_version=2.6.0', url)
        self.assertIn('autoglm_user_id=u-42', url)
        self.assertIn('autoglm_token=tok-1', url)
        # 不认识的占位符原样保留（官方同样不认）。
        self.assertIn('unknown={{unknown}}', url)
        self.assertEqual(entry['url_template'], template)

    def test_invite_entry_without_activity_leaves_url_empty(self) -> None:
        async def fake_request(method, realm, path, access, **kwargs):
            return self._conf_payload('https://x/i?a={{activity_id}}')

        async def fake_activities(*args, **kwargs):
            return [{'activity_id': 'other', 'placements': ['elsewhere']}]

        with mock.patch.object(client, '_account_request', new=fake_request), \
                mock.patch.object(client, 'fission_activities',
                                  new=fake_activities):
            entry = asyncio.run(client.invite_entry('cn', timeout=5))
        self.assertEqual(entry['activity_id'], '')
        self.assertEqual(entry['url'], '')
        self.assertEqual(entry['url_template'],
                         'https://x/i?a={{activity_id}}')

    def test_invite_entry_tolerates_missing_config(self) -> None:
        async def fake_request(*args, **kwargs):
            return {'code': 0, 'data': {}}

        with mock.patch.object(client, '_account_request', new=fake_request):
            entry = asyncio.run(client.invite_entry('cn', timeout=5))
        self.assertEqual(entry, {})

    def test_invite_entry_requires_user_id(self) -> None:
        """`{{userId}}` 是已知占位符，取不到就整条链接不可用（官方同语义）。"""

        async def fake_request(method, realm, path, access, **kwargs):
            return self._conf_payload(
                'https://x/i?a={{activity_id}}&u={{userId}}')

        async def fake_activities(*args, **kwargs):
            return [{'activity_id': 'autoclaw_fission',
                     'placements': ['point_detail_page']}]

        with mock.patch.object(client, '_account_request', new=fake_request), \
                mock.patch.object(client, 'fission_activities',
                                  new=fake_activities):
            entry = asyncio.run(client.invite_entry(
                'cn', 'tok-1', timeout=5, uid=''))
        self.assertEqual(entry['url'], '')
        self.assertTrue(entry['url_template'])

    def test_checkin_card_reads_streak_tiers(self) -> None:
        async def fake_request(method, realm, path, access, **kwargs):
            return {'code': 0, 'data': {
                'biz_date': '2026-11-30', 'card_visible': True,
                'claim_status': 'unclaimed',
                'total_claimable_amount': 30, 'claimed_amount': 10,
                'daily': {'title': '每日签到', 'amount': 10,
                          'streak': {
                              'current_streak_days': 2,
                              'projected_current_streak_days': 3,
                              'projected_max_streak_days': 7,
                              'tiers': [{'target_days': 3, 'amount': 50},
                                        {'target_days': 7, 'amount': 200}]}},
            }}

        with mock.patch.object(client, '_account_request', new=fake_request):
            card = asyncio.run(client.checkin_card(
                'cn', 'token', device_id='dev-1', timeout=5))
        self.assertTrue(card['visible'])
        self.assertFalse(card['already'])
        self.assertEqual(card['continuous_days'], 3)
        self.assertEqual(card['max_days'], 7)
        self.assertEqual(card['target_days'], 7)

    def test_checkin_card_clamps_streak_to_one_week(self) -> None:
        """官方 `lYi()` 把连签天数夹在 0~7，越界值不能原样展示。"""

        async def fake_request(method, realm, path, access, **kwargs):
            return {'code': 0, 'data': {
                'biz_date': '2026-11-30', 'card_visible': True,
                'claim_status': 'unclaimed',
                'daily': {'streak': {
                    'projected_current_streak_days': 12,
                    'projected_max_streak_days': 30}},
            }}

        with mock.patch.object(client, '_account_request', new=fake_request):
            card = asyncio.run(client.checkin_card(
                'cn', 'token', device_id='dev-1', timeout=5))
        self.assertEqual(card['continuous_days'], 7)
        self.assertEqual(card['max_days'], 7)

    def test_checkin_claim_uses_hyphenated_uuid(self) -> None:
        """幂等键必须是标准 UUID（官方 `f.string().uuid()`），不是裸 hex。"""
        seen: list[dict] = []

        async def fake_request(method, realm, path, access, **kwargs):
            seen.append({'path': path, **kwargs})
            return {'code': 0, 'data': {'result': 'success',
                                        'claimed_amount': 10}}

        with mock.patch.object(client, '_account_request', new=fake_request):
            out = asyncio.run(client.checkin_claim(
                'cn', 'token', device_id='dev-1', timeout=5))
        self.assertTrue(out['ok'])
        request_id = seen[0]['body']['client_request_id']
        parsed = uuid.UUID(request_id)
        self.assertEqual(str(parsed), request_id)
        self.assertEqual(len(request_id), 36)
        # 头里的 X-Request-ID 同样是标准 UUID。
        header = seen[0]['extra']['X-Request-ID']
        self.assertEqual(str(uuid.UUID(header)), header)


class AutoclawOauthStartTest(unittest.TestCase):
    """国际版申请授权页失败时，消息必须告诉用户「还能怎么用」。

    2026-12 实测：上游对**所有**桌面端版本（1.18.x / 1.19 / 2.5 / 2.6）的
    `{vendor}-oauth-url` 都回 631002「当前版本已停止服务」。把这句话原样丢给
    用户，他只会反复点「开始登录」；所以要补上替代路径（国内短信 / 手工导入）。
    """

    def test_stopped_service_error_carries_fallback_hint(self) -> None:
        async def fail(*args, **kwargs):
            raise PlatformError(
                '申请 OAuth 授权页失败：当前版本已停止服务，请前往官网下载最新版',
                status=400, code='biz_error')

        with mock.patch.object(login.client, 'oauth_url', new=fail):
            view = login.start('global')
        try:
            self.assertEqual(view['status'], 'error')
            self.assertIn('停止服务', view['message'])
            self.assertIn('国内短信登录', view['message'])
            self.assertIn('手工导入', view['message'])
        finally:
            login.cancel(view['login_id'])

    def test_unknown_failure_keeps_upstream_wording(self) -> None:
        async def fail(*args, **kwargs):
            raise PlatformError('申请 OAuth 授权页失败：上游返回 HTTP 502',
                                status=502, code='upstream_error')

        with mock.patch.object(login.client, 'oauth_url', new=fail):
            view = login.start('global')
        try:
            self.assertEqual(view['status'], 'error')
            self.assertIn('HTTP 502', view['message'])
            self.assertNotIn('国内短信登录', view['message'])
        finally:
            login.cancel(view['login_id'])


if __name__ == '__main__':
    unittest.main()
