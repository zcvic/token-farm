"""华为云 果办 OfficeAce（OfficeClaw）平台：协议、签名、目录、额度、签到与适配器策略。

全部离线：上游请求都替换成假实现 / `httpx.MockTransport`，**不发出任何真实
网络请求**。

钉住的关键事实（协议来自三个 MIT 社区实现，见 docs/reference/officeace-ref.txt）：

  · 三个域不能混：CLAW 域管登录 / 权限，STS 域换临时凭据，**订阅面**在推理
    域（`officeace.cn-southwest-2…`），额度打 CLAW 域只会 404；
  · 模型网关鉴权是 `Authorization: Basic base64(appKey:appSecret)`，**不是**
    Bearer；对话是原生 OpenAI 协议，不需要形状转换；
  · 订阅面每个请求做 `V11-HMAC-SHA256` 签名：密钥要派生、必带
    `X-Security-Token` 与 `x-subscription-type: v2`；
  · `/v1/model-token-rates` 的 `model_name` 带尾部换行，必须 trim；
  · 目录 37 条里只有 7 条真能调，靠倍率表白名单过滤（拿不到就退回内置表）；
  · 签到幂等：2xx 且 `bonus_skus` 为空 = 今天已领（`claimed` + `credit:0`）；
  · refresh token 一次性轮换、与 DPoP 私钥绑定：新凭据必须**先落盘再使用**；
  · 两组凭据用途分离：只有模型凭据也能对话，但读不到额度 / 签不了到；
  · 对外公开结构绝不泄漏任何凭据明文。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import tempfile
import time
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from unittest import mock

import httpx

from server import config, db
from server.platforms import registry
from server.platforms.base import PlatformError
from server.platforms.officeace import (catalog, client, constants as C, desktop,
                                        login, signer, store)
from server.platforms.officeace.adapter import OfficeAceAdapter

_APP_KEY = 'a' * 32
_APP_SECRET = 'b' * 32
_ACCESS = 'AKACCESSKEY0001'
_SECRET = 'c' * 32
_STS_TOKEN = 'sts-token-xyz'
_REFRESH = 'refresh-token-abcdef'
# 每次测试动态生成 P-256 密钥与 DPoP 指纹，避免硬编码固定私钥
_JWK = client.dpop.generate_jwk()


# ── 参考实现：逐行照抄 `ref/magpie-officeace/src/crypto.mjs` ────
def _ref_v11(method: str, url: str, body: bytes, *, access: str, secret: str,
             token: str, project_id: str, region: str, service: str,
             now: float) -> dict[str, str]:
    """JS 参考实现的 Python 直译（独立于本包的实现，用来交叉验签）。"""
    xdate = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(now))
    u = urllib.parse.urlsplit(url)

    def enc(value: str) -> str:
        return urllib.parse.quote(str(value), safe="-_.~")

    canonical_uri0 = '/'.join(enc(urllib.parse.unquote(seg))
                              for seg in (u.path or '/').split('/'))
    canonical_uri = canonical_uri0 if canonical_uri0.endswith('/') \
        else canonical_uri0 + '/'
    pairs = urllib.parse.parse_qsl(u.query, keep_blank_values=True)
    pairs.sort(key=lambda pair: pair[0])
    canonical_query = '&'.join(f'{enc(k)}={enc(v)}' for k, v in pairs)

    original: dict[str, str] = {
        'x-subscription-type': 'v2',
        'X-Sdk-Date': xdate,
        'X-Security-Token': str(token or '').strip(),
        'Host': u.netloc,
    }
    if method == 'POST':
        original['Content-Type'] = 'application/json;charset=utf8'
    if project_id:
        original['X-Project-ID'] = project_id
    lower = {k.lower(): ' '.join(v.strip().split()) for k, v in original.items()}
    signed_headers = sorted(lower)
    canonical_headers = ''.join(f'{h}:{lower[h]}\n' for h in signed_headers)

    payload_hash = hashlib.sha256(body).hexdigest()
    canonical_request = '\n'.join([
        method, canonical_uri, canonical_query, canonical_headers,
        ';'.join(signed_headers), payload_hash])
    scope = f'{xdate[:8]}/{region}/{service}'
    string_to_sign = '\n'.join([
        'V11-HMAC-SHA256', xdate, scope,
        hashlib.sha256(canonical_request.encode('utf-8')).hexdigest()])

    u1 = hmac.new(access.encode('utf-8'), secret.encode('utf-8'),
                  hashlib.sha256).digest()
    derived = hmac.new(u1, scope.encode('utf-8') + b'\x01',
                       hashlib.sha256).digest()[:32].hex()
    signature = hmac.new(derived.encode('utf-8'),
                         string_to_sign.encode('utf-8'), hashlib.sha256).hexdigest()
    out = dict(original)
    out['Authorization'] = (f'V11-HMAC-SHA256 Credential={access}/{scope}, '
                            f'SignedHeaders={";".join(signed_headers)}, '
                            f'Signature={signature}')
    return out


def _async_run(coro):
    return asyncio.run(coro)


class _StoreCase(unittest.TestCase):
    """每个用例一个独立的 DATA_DIR，避免账号文件互相污染。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)


class _AdapterCase(_StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self._orig_db = config.DB_PATH
        config.DB_PATH = Path(self.tmp.name) / 'a.db'
        db._conn = None
        db.connect()
        self.adapter = OfficeAceAdapter()

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db

    def _seed(self, **overrides) -> dict:
        data = {
            'uid': str(overrides.pop('uid', 'oa_1')),
            'modelAppKey': overrides.pop('modelAppKey', _APP_KEY),
            'modelAppSecret': overrides.pop('modelAppSecret', _APP_SECRET),
            'maasBaseUrl': overrides.pop('maasBaseUrl', ''),
            'access': overrides.pop('access', _ACCESS),
            'secret': overrides.pop('secret', _SECRET),
            'securityToken': overrides.pop('securityToken', _STS_TOKEN),
            'projectId': overrides.pop('projectId', ''),
            'refreshToken': overrides.pop('refreshToken', _REFRESH),
            'dpopJwk': overrides.pop('dpopJwk', dict(_JWK)),
            'stsExpiresAt': overrides.pop('stsExpiresAt',
                                          time.time() + 3600),
            'stsIssuedAt': overrides.pop('stsIssuedAt', time.time()),
        }
        data.update(overrides)
        store.save_account(data)
        return data


# ── 签名 ────────────────────────────────────────────────────
class V11SignerTest(unittest.TestCase):
    def test_matches_reference_js_implementation(self) -> None:
        now = 1766102400.0            # 2025-12-19T00:00:00Z
        url = C.SUBSCRIPTION_BASE + C.SUBSCRIPTION_PATH
        mine = signer.v11_sign(
            'GET', url, b'', access_key=_ACCESS, secret_key=_SECRET,
            security_token=_STS_TOKEN, project_id='proj-1',
            region=C.REGION, service=C.SERVICE, now=now)
        ref = _ref_v11('GET', url, b'', access=_ACCESS, secret=_SECRET,
                       token=_STS_TOKEN, project_id='proj-1',
                       region=C.REGION, service=C.SERVICE, now=now)
        self.assertEqual(mine['Authorization'], ref['Authorization'])
        self.assertEqual(mine['X-Sdk-Date'], ref['X-Sdk-Date'])

    def test_post_body_participates_in_signature(self) -> None:
        now = 1766102400.0
        url = C.SUBSCRIPTION_BASE + C.BONUS_CLAIM_PATH
        empty = signer.v11_sign(
            'POST', url, b'', access_key=_ACCESS, secret_key=_SECRET,
            security_token=_STS_TOKEN, region=C.REGION, service=C.SERVICE,
            now=now)
        body = b'{"a":1}'
        filled = signer.v11_sign(
            'POST', url, body, access_key=_ACCESS, secret_key=_SECRET,
            security_token=_STS_TOKEN, region=C.REGION, service=C.SERVICE,
            now=now)
        self.assertNotEqual(empty['Authorization'], filled['Authorization'])
        self.assertEqual(filled['Content-Type'],
                         'application/json;charset=utf8')
        ref = _ref_v11('POST', url, body, access=_ACCESS, secret=_SECRET,
                       token=_STS_TOKEN, project_id='', region=C.REGION,
                       service=C.SERVICE, now=now)
        self.assertEqual(filled['Authorization'], ref['Authorization'])
        self.assertIn('content-type;', ref['Authorization'])

    def test_get_does_not_sign_content_type(self) -> None:
        out = signer.v11_sign(
            'GET', C.SUBSCRIPTION_BASE + C.SUBSCRIPTION_PATH, b'',
            access_key=_ACCESS, secret_key=_SECRET, security_token=_STS_TOKEN,
            region=C.REGION, service=C.SERVICE)
        self.assertNotIn('content-type', out['Authorization'])
        self.assertNotIn('Content-Type', out)

    def test_mandatory_headers_present(self) -> None:
        out = signer.v11_sign(
            'GET', C.SUBSCRIPTION_BASE + C.SUBSCRIPTION_PATH, b'',
            access_key=_ACCESS, secret_key=_SECRET, security_token=_STS_TOKEN,
            region=C.REGION, service=C.SERVICE)
        self.assertEqual(out['x-subscription-type'], 'v2')
        self.assertEqual(out['X-Security-Token'], _STS_TOKEN)
        self.assertTrue(out['Authorization'].startswith(
            f'V11-HMAC-SHA256 Credential={_ACCESS}/'))
        self.assertIn(f'/{C.REGION}/{C.SERVICE},', out['Authorization'])

    def test_derived_key_differs_from_raw_secret(self) -> None:
        # 用裸 secret 当 HMAC key 会得到另一个签名；两者相同就说明忘了派生。
        now = 1766102400.0
        url = C.SUBSCRIPTION_BASE + C.SUBSCRIPTION_PATH
        out = signer.v11_sign(
            'GET', url, b'', access_key=_ACCESS, secret_key=_SECRET,
            security_token=_STS_TOKEN, region=C.REGION, service=C.SERVICE,
            now=now)
        scope = time.strftime('%Y%m%d', time.gmtime(now)) + f'/{C.REGION}/{C.SERVICE}'
        u1 = hmac.new(_ACCESS.encode(), _SECRET.encode(), hashlib.sha256).digest()
        derived = hmac.new(u1, scope.encode() + b'\x01',
                           hashlib.sha256).digest()[:32].hex()
        self.assertEqual(len(derived), 64)
        self.assertNotEqual(derived, _SECRET)
        self.assertIn(scope, out['Authorization'])

    def test_sdk_sign_is_reused(self) -> None:
        headers = {'content-type': 'application/json'}
        out = signer.sdk_sign('POST', C.CLAW_BASE + C.CLIENT_SUBSCRIPTION_PATH,
                              headers, b'{}', access_key=_ACCESS,
                              secret_key=_SECRET)
        self.assertTrue(out['Authorization'].startswith('SDK-HMAC-SHA256 '))
        self.assertIn('Access=', out['Authorization'])


# ── 目录 ────────────────────────────────────────────────────
class CatalogTest(unittest.TestCase):
    def test_seed_models_are_the_seven_callable_ones(self) -> None:
        ids = [m['id'] for m in C.SEED_MODELS]
        self.assertEqual(ids, [
            'glm-5.3', 'glm-5.2', 'glm-5.3-flash', 'kimi-k3',
            'kimi-k3.1-pro-highspeed', 'deepseek-v4.1-flash-1017',
            'openpangu-2.1-pro'])
        asked = C.DEFAULT_MODEL
        self.assertIn(asked, ids)
        self.assertEqual(asked, 'deepseek-v4.1-flash-1017')

    def test_names_carry_rate_and_are_idempotent(self) -> None:
        rows = catalog.normalize([{'id': 'glm-5.3', 'name': 'GLM-5.3'}])
        self.assertEqual(rows[0]['name'], 'GLM-5.3 · x0.79')
        again = catalog.normalize(rows)
        self.assertEqual(again[0]['name'], 'GLM-5.3 · x0.79')

    def test_rate_one_is_not_displayed(self) -> None:
        rows = catalog.normalize([{'id': 'x', 'rate': 1.0, 'name': 'X'}])
        self.assertEqual(rows[0]['name'], 'X')

    def test_allowed_whitelist_filters_placeholders(self) -> None:
        payload = {'object': 'list', 'data': [
            {'id': 'glm-5.3'}, {'id': 'wan2.1-video'}, {'id': 'bge-rerank'}]}
        rows = catalog.from_gateway(payload, allowed={'glm-5.3'})
        self.assertEqual([r['id'] for r in rows], ['glm-5.3'])

    def test_unknown_model_still_gets_sane_specs(self) -> None:
        rows = catalog.normalize([{'id': 'kimi-k3'}])
        self.assertEqual(rows[0]['context_length'], 1_000_000)
        self.assertEqual(rows[0]['max_tokens'], 128_000)
        self.assertEqual(rows[0]['modalities'], ['text'])
        self.assertEqual(rows[0]['rate'], 2.38)

    def test_default_models_matches_seed(self) -> None:
        self.assertEqual(len(catalog.default_models()), len(C.SEED_MODELS))
        self.assertEqual(catalog.seed_ids(), {m['id'] for m in C.SEED_MODELS})


# ── 协议层 ──────────────────────────────────────────────────
class ClientShapeTest(unittest.TestCase):
    def test_maas_base_variants(self) -> None:
        bare = 'modelgw-0006.officeace.cn-southwest-2.huaweicloud-agentarts.com'
        self.assertEqual(client.maas_base({'maasBaseUrl': bare}),
                         f'https://{bare}')
        self.assertEqual(client.maas_base({'maasBaseUrl': bare + '/v2'}),
                         f'https://{bare}')
        self.assertEqual(client.maas_base({'maasBaseUrl': ''}),
                         C.OFFICIAL_MAAS_BASE)
        self.assertEqual(client.maas_base({'maasBaseUrl': f'https://{bare}/v1/'}),
                         f'https://{bare}')

    def test_model_gateway_uses_v2_paths(self) -> None:
        # MaaS 标准 API V1 已停止演进：/v1/chat/completions 会落到
        # /inference/v1/chat/completions，对 deepseek-v4.1-flash 等模型回
        # 404 ModelArts.81016。桌面端 / magpie 都走 /v2。
        self.assertEqual(C.CHAT_PATH, '/v2/chat/completions')
        self.assertEqual(C.MODELS_PATH, '/v2/models')
        seen: dict = {}

        async def fake_open_stream(url, *, headers, body, **kwargs):
            seen['url'] = url
            return object()

        auth = {
            'modelAppKey': _APP_KEY, 'modelAppSecret': _APP_SECRET,
            'maasBaseUrl': 'https://gw.example/v2',
        }
        with mock.patch.object(client.gw, 'open_stream', new=fake_open_stream):
            _async_run(client.open_chat(auth, {
                'model': 'deepseek-v4.1-flash', 'stream': True}))
        self.assertEqual(seen['url'],
                         'https://gw.example/v2/chat/completions')

    def test_split_key_secret(self) -> None:
        self.assertEqual(client.split_key_secret('k:s'), ('k', 's'))
        self.assertEqual(client.split_key_secret('k:s:extra'), ('k', 's:extra'))
        self.assertEqual(client.split_key_secret('only'), ('only', ''))

    def test_decode_basic(self) -> None:
        raw = base64.b64encode(b'key:secret').decode('ascii')
        self.assertEqual(client.decode_basic(f'Basic {raw}'), ('key', 'secret'))
        self.assertEqual(client.decode_basic('Bearer x'), ('', ''))
        self.assertEqual(client.decode_basic('Basic not-base64'), ('', ''))

    def test_shape_body_adds_usage_only_for_stream(self) -> None:
        stream = client.shape_body({'model': 'glm-5.3', 'stream': True})
        self.assertEqual(stream['stream_options'], {'include_usage': True})
        plain = client.shape_body({'model': 'glm-5.3', 'stream_options': {}})
        self.assertNotIn('stream_options', plain)
        # 原生 OpenAI 协议：不做任何形状转换。
        self.assertEqual(plain['model'], 'glm-5.3')

    def test_shape_body_aliases_retired_deepseek_ids(self) -> None:
        # 官方客户端 1.13.0 的 alias 表：旧 id 统一换到当前快照。
        for old in ('deepseek-v4.1-flash', 'deepseek-v4-flash-0731',
                    'deepseek-v4-flash'):
            self.assertEqual(
                client.shape_body({'model': old})['model'],
                'deepseek-v4.1-flash-1017')

    def test_usage_headers_match_official_billing_attribution(self) -> None:
        headers = client._model_headers({
            'modelAppKey': _APP_KEY, 'modelAppSecret': _APP_SECRET,
        }, {'model': 'deepseek-v4.1-flash-1017', 'messages': [
            {'role': 'user', 'content': '你好|世界'}]})
        self.assertEqual(headers['x-officeace-client'], 'pc')
        parts = headers['x-officeace-message-meta'].split('|')
        self.assertEqual(len(parts), 4)
        self.assertEqual(parts[0], 'chat')
        self.assertTrue(parts[1] and parts[2])
        self.assertNotIn('|', parts[3])
        self.assertIn('%7C', parts[3])
        self.assertEqual(len(headers['x-span-id']), 32)

    def test_model_error_codes_are_not_login_expired(self) -> None:
        no_access = client.explain_error(PlatformError(
            'The model does not exist or you do not have access to it.',
            status=401, code='login_expired',
            payload='ModelArts.81003'))
        self.assertEqual(no_access.status, 400)
        self.assertEqual(no_access.code, 'model_unavailable')
        self.assertIn('没有调用权限', no_access.message)
        missing = client.explain_error(PlatformError(
            'model not found', status=404, code='bad_request',
            payload='ModelArts.81009'))
        self.assertEqual(missing.status, 404)
        self.assertEqual(missing.code, 'model_not_found')
        # 普通 401 仍是登录失效。
        plain = client.explain_error(PlatformError(
            'unauthorized', status=401, code='login_expired'))
        self.assertEqual(plain.code, 'login_expired')

    def test_shape_body_mends_magpie_quirks(self) -> None:
        # glm-5.3 族剥思考参数；流式仍补默认 stream_options。
        glm = client.shape_body({
            'model': 'glm-5.3', 'stream': True,
            'thinking': {'type': 'enabled'}, 'enable_thinking': True,
            'reasoning_effort': 'high', 'stream_options': {'x': 1}})
        for key in ('thinking', 'enable_thinking', 'reasoning_effort'):
            self.assertNotIn(key, glm)
        self.assertEqual(glm['stream_options'], {'include_usage': True})
        # 其他模型保留思考参数。
        other = client.shape_body({
            'model': 'deepseek-v4.1-flash', 'stream': True,
            'thinking': {'type': 'enabled'}})
        self.assertEqual(other['thinking'], {'type': 'enabled'})
        # 始终思考的模型：关闭类取值去掉，其余保留。
        flash = client.shape_body({
            'model': 'glm-5.3-flash', 'enable_thinking': False,
            'thinking': {'type': 'disabled'}, 'reasoning_effort': 'none',
            'stream': True})
        for key in ('enable_thinking', 'thinking', 'reasoning_effort'):
            self.assertNotIn(key, flash)
        kept = client.shape_body({
            'model': 'glm-5.3-flash', 'thinking': {'type': 'enabled'},
            'reasoning_effort': 'low'})
        self.assertEqual(kept['thinking'], {'type': 'enabled'})
        self.assertEqual(kept['reasoning_effort'], 'low')

    def test_shape_body_bumps_and_clamps_budget(self) -> None:
        self.assertEqual(
            client.shape_body({'model': 'x', 'max_tokens': 64})['max_tokens'],
            64 + client.THINKING_ALLOWANCE)
        self.assertEqual(
            client.shape_body({'model': 'x', 'max_tokens': 1})['max_tokens'],
            1)
        self.assertEqual(
            client.shape_body({'model': 'x', 'max_tokens': 131072})[
                'max_tokens'],
            client.OA_MAX_OUTPUT_TOKENS)
        self.assertNotIn('max_tokens',
                         client.shape_body({'model': 'x'}))
        clamped = client.shape_body({
            'model': 'x', 'temperature': 9, 'top_p': -1})
        self.assertEqual(clamped['temperature'], 2)
        self.assertEqual(clamped['top_p'], 0)
        self.assertEqual(
            client.shape_body({'model': 'x', 'temperature': -3})[
                'temperature'], 0)

    def test_retry_after_81001_adapts_budget_or_thinking(self) -> None:
        err = PlatformError(
            'ModelArts.81001 max_tokens参数非法：限制数值范围[1,8192]',
            status=400, code='bad_request')
        out = client.retry_after_81001({'max_tokens': 32000}, err)
        self.assertEqual(out['max_tokens'], 8192)
        # 已在限内 / 不是 81001 / 非 400 都不重发。
        self.assertIsNone(client.retry_after_81001({'max_tokens': 4096}, err))
        self.assertIsNone(client.retry_after_81001(
            {'max_tokens': 32000},
            PlatformError('other', status=400, code='bad_request')))
        self.assertIsNone(client.retry_after_81001(
            {'max_tokens': 32000},
            PlatformError('ModelArts.81001', status=403, code='login_expired')))
        always = PlatformError(
            'ModelArts.81001 该模型始终思考，不支持关闭思考',
            status=400, code='bad_request')
        stripped = client.retry_after_81001(
            {'thinking': {'type': 'disabled'}, 'enable_thinking': False,
             'reasoning_effort': 'none', 'model': 'glm-5.3-flash'}, always)
        self.assertEqual(stripped, {'model': 'glm-5.3-flash'})
        self.assertIsNone(client.retry_after_81001(
            {'model': 'glm-5.3-flash'}, always))

    def test_explain_error_maps_exhausted_credits_to_402(self) -> None:
        err = client.explain_error(PlatformError(
            'Insufficient points', status=401, code='login_expired'))
        self.assertEqual(err.status, 402)
        self.assertEqual(err.code, 'credits_exhausted')
        self.assertIn('积分不足', err.message)
        # 普通 403 保持原样，不误判成积分耗尽。
        plain = client.explain_error(PlatformError(
            'forbidden', status=401, code='login_expired'))
        self.assertEqual(plain.code, 'login_expired')

    def test_open_chat_retries_once_on_81001(self) -> None:
        bodies: list[dict] = []

        async def fake_open_stream(url, *, headers, body, **kwargs):
            bodies.append(body)
            if len(bodies) == 1:
                raise PlatformError(
                    'ModelArts.81001 max_tokens invalid [1,4096]',
                    status=400, code='bad_request')
            return object()

        auth = {'modelAppKey': _APP_KEY, 'modelAppSecret': _APP_SECRET}
        with mock.patch.object(client.gw, 'open_stream',
                               new=fake_open_stream):
            out = _async_run(client.open_chat(
                auth, {'model': 'glm-5.3', 'max_tokens': 8000,
                       'stream': True}))
        self.assertIsNotNone(out)
        self.assertEqual(len(bodies), 2)
        self.assertEqual(bodies[0]['max_tokens'], 8000 + 1024)
        self.assertEqual(bodies[1]['max_tokens'], 4096)

    def test_should_refresh_uses_half_life(self) -> None:
        now = 1000.0
        self.assertFalse(client.should_refresh(now + 400, now - 100, now=now))
        self.assertTrue(client.should_refresh(now + 90, now - 100, now=now))
        self.assertTrue(client.should_refresh(0, 0, now=now))

    def test_sts_expiry_accepts_iso_and_epoch(self) -> None:
        self.assertEqual(client.sts_expiry('2026-01-01T00:00:00Z'), 1767225600.0)
        self.assertEqual(client.sts_expiry('1767225600'), 1767225600.0)
        self.assertEqual(client.sts_expiry('1767225600000'), 1767225600.0)
        self.assertEqual(client.sts_expiry(''), 0.0)

    def test_jwt_claims_reads_iat_exp(self) -> None:
        body = base64.urlsafe_b64encode(
            json.dumps({'iat': 100, 'exp': 200}).encode()).decode().rstrip('=')
        self.assertEqual(client.jwt_claims(f'h.{body}.s'), (100, 200))
        self.assertEqual(client.jwt_claims('garbage'), (0, 0))


class SubscriptionWindowsTest(unittest.TestCase):
    def _payload(self) -> dict:
        return {
            'skus': [{
                'sku_code': 'officeace.personal.package',
                'sku_name': '个人版',
                'quotas': [{
                    'sku_attr_code': C.POINTS_ATTR_CODE,
                    'sku_value': 4000, 'current_value': 1500,
                    'expired_time': '2030-01-01T00:00:00Z'}],
            }],
            'bonus_skus': [{
                'activity_name': '新用户福利', 'points': 500,
                'current_value': 100,
                'expired_time': '2030-01-01T00:00:00Z'}],
        }

    def test_buckets_split_plan_and_bonus(self) -> None:
        out = client.subscription_windows(self._payload())
        self.assertEqual(out['plan'], '个人版')
        self.assertEqual(out['total'], 4500)
        self.assertEqual(out['used'], 1600)
        self.assertEqual(out['remaining'], 2900)
        kinds = {b['kind']: b for b in out['buckets']}
        self.assertEqual(kinds['plan']['remaining'], 2500)
        self.assertEqual(kinds['bonus']['remaining'], 400)

    def test_trial_bucket_has_no_expiry(self) -> None:
        payload = {'skus': [{
            'sku_code': 'officeace.personal.package.trial',
            'sku_name': '体验版',
            'quotas': [{'sku_attr_code': C.POINTS_ATTR_CODE,
                        'sku_value': 500, 'current_value': 0}]}]}
        out = client.subscription_windows(payload)
        self.assertTrue(out['buckets'][0]['trial'])
        self.assertEqual(out['buckets'][0]['expires_at'], 0)
        self.assertFalse(out['buckets'][0]['expired'])

    def test_expired_bucket_is_still_listed_but_not_counted(self) -> None:
        payload = {'bonus_skus': [
            {'activity_name': '过期券', 'points': 900, 'current_value': 0,
             'expired_time': '2000-01-01T00:00:00Z'},
            {'activity_name': '有效券', 'points': 100, 'current_value': 0,
             'expired_time': '2030-01-01T00:00:00Z'}]}
        out = client.subscription_windows(payload)
        self.assertEqual(len(out['buckets']), 2)
        self.assertEqual(out['remaining'], 100)
        self.assertTrue(out['buckets'][0]['expired'])
        self.assertFalse(out['buckets'][1]['expired'])

    def test_other_quota_attrs_are_ignored(self) -> None:
        payload = {'skus': [{
            'sku_code': 'x', 'quotas': [
                {'sku_attr_code': 'storage_gb', 'sku_value': 10,
                 'current_value': 0}]}]}
        self.assertEqual(client.subscription_windows(payload)['buckets'], [])


class CheckinOutcomeTest(unittest.TestCase):
    def test_empty_bonus_skus_means_already_claimed(self) -> None:
        out = client.checkin_outcome({
            'status': 200, 'text': '{"bonus_skus": []}', 'payload': {
                'bonus_skus': []}})
        self.assertEqual(out['outcome'], 'claimed')
        self.assertEqual(out['credit'], 0)

    def test_new_bonus_skus_give_credit(self) -> None:
        out = client.checkin_outcome({
            'status': 200, 'text': '{}', 'payload': {'bonus_skus': [
                {'activity_name': '每日签到', 'points': '100'}]}})
        self.assertEqual(out['outcome'], 'claimed')
        self.assertEqual(out['credit'], 100)
        self.assertIn('每日签到', out['message'])

    def test_http_error_is_failed(self) -> None:
        out = client.checkin_outcome({'status': 403, 'text': 'denied',
                                      'payload': None})
        self.assertEqual(out['outcome'], 'failed')
        self.assertIn('403', out['message'])


class TokenRatesTest(unittest.TestCase):
    def setUp(self) -> None:
        client._rates.update({'at': 0.0, 'map': {}})

    def tearDown(self) -> None:
        client._rates.update({'at': 0.0, 'map': {}})

    def _transport(self, status: int, body: str):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status, text=body)
        return handler

    def test_model_name_trailing_newline_is_trimmed(self) -> None:
        payload = json.dumps({'models': [
            {'model_name': 'kimi-k3\n', 'cost_coefficient': 2.38}]})
        handler = self._transport(200, payload)

        def factory(timeout, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(handler))

        with mock.patch.object(config, 'http_client', new=factory):
            rates = _async_run(client.fetch_token_rates(self._auth()))
        self.assertEqual(rates, {'kimi-k3': 2.38})

    def test_failure_keeps_previous_map(self) -> None:
        client._rates.update({'at': 0.0, 'map': {'glm-5.3': 0.79}})
        handler = self._transport(500, 'boom')

        def factory(timeout, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(handler))

        with mock.patch.object(config, 'http_client', new=factory):
            rates = _async_run(client.fetch_token_rates(self._auth()))
        self.assertEqual(rates, {'glm-5.3': 0.79})

    def test_empty_table_does_not_wipe_cache(self) -> None:
        client._rates.update({'at': 0.0, 'map': {'glm-5.3': 0.79}})
        handler = self._transport(200, '{"models": []}')

        def factory(timeout, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(handler))

        with mock.patch.object(config, 'http_client', new=factory):
            rates = _async_run(client.fetch_token_rates(self._auth()))
        self.assertEqual(rates, {'glm-5.3': 0.79})

    def _auth(self) -> dict:
        return {'access': _ACCESS, 'secret': _SECRET,
                'securityToken': _STS_TOKEN, 'projectId': ''}


class SignedRequestTest(unittest.TestCase):
    def test_subscription_request_is_v11_signed(self) -> None:
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen['host'] = request.url.host
            seen['path'] = request.url.path
            seen['headers'] = {k.lower(): v for k, v in request.headers.items()}
            return httpx.Response(200, json={'skus': []})

        def factory(timeout, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(handler))

        auth = {'access': _ACCESS, 'secret': _SECRET,
                'securityToken': _STS_TOKEN, 'projectId': 'proj-9'}
        with mock.patch.object(config, 'http_client', new=factory):
            out = _async_run(client.fetch_subscription(auth))
        self.assertEqual(out, {'skus': []})
        self.assertEqual(seen['host'], 'officeace.cn-southwest-2.huaweicloud-agentarts.com')
        self.assertEqual(seen['path'], C.SUBSCRIPTION_PATH)
        headers = seen['headers']
        self.assertTrue(headers['authorization'].startswith('V11-HMAC-SHA256 '))
        self.assertEqual(headers['x-subscription-type'], 'v2')
        self.assertEqual(headers['x-security-token'], _STS_TOKEN)
        self.assertEqual(headers['x-project-id'], 'proj-9')
        self.assertEqual(headers['user-agent'], C.UA)

    def test_missing_sts_is_reported_not_faked(self) -> None:
        with self.assertRaises(PlatformError) as caught:
            _async_run(client.fetch_subscription({'access': '', 'secret': '',
                                                  'securityToken': ''}))
        self.assertEqual(caught.exception.code, 'no_sts')

    def test_401_maps_to_login_expired(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, text='APIG.0301 unauthorized')

        def factory(timeout, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(handler))

        auth = {'access': _ACCESS, 'secret': _SECRET,
                'securityToken': _STS_TOKEN}
        with mock.patch.object(config, 'http_client', new=factory):
            with self.assertRaises(PlatformError) as caught:
                _async_run(client.fetch_subscription(auth))
        self.assertEqual(caught.exception.status, 401)
        self.assertEqual(caught.exception.code, 'login_expired')


class LoginProtocolTest(unittest.TestCase):
    def test_start_login_builds_authorize_url_with_pkce(self) -> None:
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen['path'] = request.url.path
            return httpx.Response(200, json={'state': 'st-123'})

        def factory(timeout, proxy=None, lane=''):
            return httpx.Client(transport=httpx.MockTransport(handler))

        with mock.patch.object(client, '_sync_client', new=factory):
            out = client.start_login_sync()
        self.assertEqual(seen['path'], C.STATE_PATH)
        self.assertEqual(out['state'], 'st-123')
        self.assertTrue(out['verifier'])
        self.assertTrue(out['jwk'].get('d'))
        url = out['url']
        self.assertTrue(url.startswith(C.AUTH_ORIGIN))
        self.assertIn('state=st-123', urllib.parse.unquote(url))
        self.assertIn('code_challenge_method=SHA-256', urllib.parse.unquote(url))
        self.assertIn(C.CLIENT_ID, urllib.parse.unquote(url))

    def test_start_login_includes_background_clock_and_enterprise_context(self) -> None:
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen['headers'] = {k.lower(): v for k, v in request.headers.items()}
            return httpx.Response(200, json={'state': 'st-e'},
                                  headers={'Date': _date_header(120)})

        def factory(proxy, timeout):
            return httpx.Client(transport=httpx.MockTransport(handler))

        with mock.patch.object(client, '_sync_client', new=factory):
            out = client.start_login_sync(login_context='enterprise')
        self.assertEqual(seen['headers']['content-type'], 'application/json')
        decoded = urllib.parse.unquote(out['url'])
        self.assertIn(C.LOGIN_BG_IMAGE_URL, decoded)
        self.assertIn(C.LOGIN_PORTAL_IMAGE_URL, decoded)
        self.assertIn('background_img_url=', decoded)
        self.assertIn('portal_img_url=', decoded)
        self.assertEqual(out['loginContext'], 'enterprise')
        self.assertGreater(out['clockOffsetMs'], 60000)

    def test_endpoint_profile_enterprise_env_overrides(self) -> None:
        env = {
            'OAUTH_AUTH_BASE': 'https://auth-wrapper.example/',
            'OAUTH_IAM_BASE_URL': 'https://iam-wrapper.example/',
            'OAUTH_CLIENT_ID': 'personal-client',
            'OAUTH_REDIRECT_URI': 'https://wrapper.example/cb',
            'OAUTH_ENTERPRISE_IAM_BASE_URL': 'https://ent-iam.example/',
            'OAUTH_ENTERPRISE_CLIENT_ID': 'ent-client',
        }
        with mock.patch.dict('os.environ', env, clear=False):
            personal = client._endpoint_profile('personal')
            ent = client._endpoint_profile('enterprise')
        self.assertEqual(personal['context'], 'personal')
        self.assertEqual(personal['token_url'],
                         'https://iam-wrapper.example' + C.TOKEN_PATH)
        self.assertEqual(ent['context'], 'enterprise')
        self.assertEqual(ent['token_url'], 'https://ent-iam.example' + C.TOKEN_PATH)
        self.assertEqual(ent['client_id'], 'ent-client')
        self.assertEqual(ent['auth_base'], 'https://auth-wrapper.example')
        self.assertEqual(ent['redirect_uri'], 'https://wrapper.example/cb')
        self.assertEqual(client.normalize_login_context('qr'), 'personal')

    def test_poll_returns_empty_until_code_arrives(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, text='pending')

        def factory(timeout, proxy=None, lane=''):
            return httpx.Client(transport=httpx.MockTransport(handler))

        with mock.patch.object(client, '_sync_client', new=factory):
            self.assertEqual(client.poll_login_sync('st-1'), '')

    def test_poll_extracts_code(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={'code': 'the-code'})

        def factory(timeout, proxy=None, lane=''):
            return httpx.Client(transport=httpx.MockTransport(handler))

        with mock.patch.object(client, '_sync_client', new=factory):
            self.assertEqual(client.poll_login_sync('st-1'), 'the-code')


# ── 本机桌面端导入 ───────────────────────────────────────────
class DesktopImportTest(_StoreCase):
    def setUp(self) -> None:
        super().setUp()
        self.root = Path(self.tmp.name) / 'users'
        self.account_dir = self.root / 'acct-1'
        self.account_dir.mkdir(parents=True)
        patch = mock.patch.dict('os.environ', {'OFFICEACE_CLIENT_DIR': ''})
        patch.start()
        self.addCleanup(patch.stop)

    def _write(self, payload: object, name: str = 'models.json') -> Path:
        path = self.account_dir / name
        path.write_text(json.dumps(payload), encoding='utf-8')
        return path

    def _read(self) -> list[dict]:
        with mock.patch.dict('os.environ',
                             {'OFFICEACE_CLIENT_DIR': str(self.root)}):
            return desktop.read_accounts()

    def test_api_key_key_secret_form(self) -> None:
        self._write([{'id': 'glm-5.3', 'api_base': 'https://gw.example/v2',
                      'api_key': f'{_APP_KEY}:{_APP_SECRET}'}])
        rows = self._read()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['modelAppKey'], _APP_KEY)
        self.assertEqual(rows[0]['modelAppSecret'], _APP_SECRET)
        self.assertEqual(rows[0]['maasBaseUrl'], 'https://gw.example/v2')
        self.assertEqual(rows[0]['source'], 'desktop')

    def test_custom_headers_authorization_wins(self) -> None:
        other = base64.b64encode(b'hdr-key:hdr-secret').decode('ascii')
        self._write([{'api_base': 'gw.example',
                      'api_key': 'ignored:ignored',
                      'custom_headers': {'Authorization': f'Basic {other}'}}])
        rows = self._read()
        self.assertEqual(rows[0]['modelAppKey'], 'hdr-key')
        self.assertEqual(rows[0]['modelAppSecret'], 'hdr-secret')

    def test_nested_model_auth_info(self) -> None:
        self._write({'providers': {'x': {'model_auth_info': {
            'model_app_key': _APP_KEY, 'model_app_secret': _APP_SECRET,
            'model_api_url_base': 'gw2.example'}}}})
        rows = self._read()
        self.assertEqual(rows[0]['modelAppKey'], _APP_KEY)
        self.assertEqual(rows[0]['maasBaseUrl'], 'gw2.example')

    def test_entries_without_secret_are_skipped(self) -> None:
        self._write([{'id': 'no-creds'}, {'api_key': 'k:'}])
        self.assertEqual(self._read(), [])

    def test_duplicate_credentials_deduplicated(self) -> None:
        self._write([{'api_key': f'{_APP_KEY}:{_APP_SECRET}'},
                     {'api_key': f'{_APP_KEY}:{_APP_SECRET}'}])
        self.assertEqual(len(self._read()), 1)

    def test_missing_dir_is_not_an_error(self) -> None:
        with mock.patch.dict('os.environ',
                             {'OFFICEACE_CLIENT_DIR': str(Path(self.tmp.name)
                                                          / 'nope')}):
            self.assertEqual(desktop.read_accounts(), [])
            self.assertEqual(desktop.storage_paths(), [])


# ── 账号存储 ────────────────────────────────────────────────
class StoreTest(_StoreCase):
    def test_public_account_hides_every_secret(self) -> None:
        raw = store.save_account({
            'uid': 'oa_1', 'modelAppKey': _APP_KEY,
            'modelAppSecret': _APP_SECRET, 'access': _ACCESS,
            'secret': _SECRET, 'securityToken': _STS_TOKEN,
            'refreshToken': _REFRESH})
        public = store.public_account(raw)
        blob = json.dumps(public, ensure_ascii=False)
        for secret in (_APP_KEY, _APP_SECRET, _ACCESS, _SECRET, _STS_TOKEN,
                       _REFRESH):
            self.assertNotIn(secret, blob)
        self.assertTrue(public['has_maas'])
        self.assertTrue(public['has_sts'])
        self.assertTrue(public['can_subscribe'])
        self.assertTrue(public['has_token'])

    def test_public_account_without_sts(self) -> None:
        public = store.public_account({
            'uid': 'oa_2', 'modelAppKey': _APP_KEY,
            'modelAppSecret': _APP_SECRET})
        self.assertTrue(public['has_maas'])
        self.assertFalse(public['has_sts'])
        self.assertFalse(public['can_subscribe'])

    def test_uid_is_derived_and_prefixed(self) -> None:
        uid = store.derive_uid(_APP_KEY)
        self.assertTrue(uid.startswith('oa_'))
        self.assertEqual(uid, store.derive_uid(f'Bearer {_APP_KEY}'))

    def test_public_account_exposes_enterprise_flags_without_secrets(self) -> None:
        public = store.public_account({
            'uid': 'oa_3', 'modelAppKey': _APP_KEY,
            'modelAppSecret': _APP_SECRET, 'userName': 'alice',
            'loginContext': 'enterprise',
            'credentialV3': {'access': 'V3-ACCESS-SECRET',
                             'secret': 'V3-SECRET-KEY',
                             'securityToken': 'V3-STS-SECRET'},
            'enterpriseSession': {'credential': 'ENT-CREDENTIAL-SECRET'},
        })
        self.assertEqual(public['user_name'], 'alice')
        self.assertEqual(public['login_context'], 'enterprise')
        self.assertTrue(public['has_enterprise_session'])
        self.assertTrue(public['has_credential_v3'])
        blob = json.dumps(public, ensure_ascii=False)
        for secret in ('V3-ACCESS-SECRET', 'V3-SECRET-KEY', 'V3-STS-SECRET',
                       'ENT-CREDENTIAL-SECRET'):
            self.assertNotIn(secret, blob)


# ── 导入 / 适配器 ───────────────────────────────────────────
class AdapterImportTest(_AdapterCase):
    def test_import_enterprise_fields_and_clock_offset_clear(self) -> None:
        public = self.adapter.import_account({
            'accountId': 'acct-x',
            'modelAppKey': _APP_KEY, 'modelAppSecret': _APP_SECRET,
            'refreshToken': _REFRESH,
            'refreshExpiresAt': '2030-02-01T00:00:00Z',
            'expiresAt': '2030-01-01T00:00:00Z',
            'userName': 'alice', 'principalId': 'u-1',
            'principalUrn': 'iam::acct-x:user:alice',
            'loginContext': 'enterprise',
            'clockOffsetMs': -65000,
            'credentialV3': {'access': 'vision', 'secret': 'vsecret',
                             'securityToken': 'vtoken'},
            'enterpriseSession': {'credential': 'ent-secret'},
        })
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['userName'], 'alice')
        self.assertEqual(raw['principalId'], 'u-1')
        self.assertEqual(raw['loginContext'], 'enterprise')
        self.assertEqual(raw['clockOffsetMs'], -65000)
        self.assertEqual(raw['refreshExpiresAt'], '2030-02-01T00:00:00Z')
        self.assertEqual(raw['credentialV3']['access'], 'vision')
        self.assertEqual(raw['enterpriseSession']['credential'], 'ent-secret')
        self.assertEqual(public['login_context'], 'enterprise')
        self.assertEqual(public['user_name'], 'alice')
        self.assertTrue(public['has_enterprise_session'])
        self.assertTrue(public['has_credential_v3'])
        blob = json.dumps(public, ensure_ascii=False)
        for secret in ('vision', 'vsecret', 'vtoken', 'ent-secret'):
            self.assertNotIn(secret, blob)

        cleared = self.adapter.import_account({
            'accountId': 'acct-x', 'modelAppKey': _APP_KEY,
            'modelAppSecret': _APP_SECRET, 'clockOffsetMs': None})
        self.assertEqual(store.read_account(cleared['uid'])['clockOffsetMs'], 0)
    def test_import_requires_a_credential(self) -> None:
        with self.assertRaises(PlatformError) as caught:
            self.adapter.import_account({'name': 'x'})
        self.assertEqual(caught.exception.code, 'invalid_account')

    def test_import_dual_credentials(self) -> None:
        public = self.adapter.import_account({
            'modelAppKey': _APP_KEY, 'modelAppSecret': _APP_SECRET,
            'refreshToken': _REFRESH, 'phone': '13800138000',
            'maasBaseUrl': 'gw.example'})
        self.assertTrue(public['has_maas'])
        self.assertTrue(public['has_refresh_token'])
        self.assertTrue(public['can_subscribe'])
        self.assertEqual(public['phone'], '13800138000')
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['modelAppKey'], _APP_KEY)
        self.assertEqual(raw['refreshToken'], _REFRESH)
        blob = json.dumps(public, ensure_ascii=False)
        for secret in (_APP_KEY, _APP_SECRET, _REFRESH):
            self.assertNotIn(secret, blob)

    def test_import_key_secret_alias(self) -> None:
        public = self.adapter.import_account({'key': f'{_APP_KEY}:{_APP_SECRET}'})
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['modelAppKey'], _APP_KEY)
        self.assertEqual(raw['modelAppSecret'], _APP_SECRET)

    def test_import_basic_authorization_header(self) -> None:
        header = 'Basic ' + base64.b64encode(
            f'{_APP_KEY}:{_APP_SECRET}'.encode()).decode()
        public = self.adapter.import_account({'Authorization': header})
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['modelAppSecret'], _APP_SECRET)

    def test_import_model_only_cannot_checkin(self) -> None:
        public = self.adapter.import_account({'key': f'{_APP_KEY}:{_APP_SECRET}'})
        raw = store.read_account(public['uid'])
        self.assertFalse(self.adapter.checkin_eligible(raw))
        self.assertFalse(self.adapter.checkin_eligible(public))

    def test_import_same_app_key_reuses_uid(self) -> None:
        first = self.adapter.import_account({'key': f'{_APP_KEY}:x1'})
        second = self.adapter.import_account({
            'key': f'{_APP_KEY}:{_APP_SECRET}', 'refreshToken': _REFRESH})
        self.assertEqual(first['uid'], second['uid'])
        self.assertEqual(len(self.adapter.list_accounts()), 1)
        raw = store.read_account(first['uid'])
        self.assertEqual(raw['refreshToken'], _REFRESH)

    def test_reimport_keeps_existing_refresh_token(self) -> None:
        first = self.adapter.import_account({'refreshToken': _REFRESH,
                                             'accountId': 'oa_keep'})
        self.adapter.import_account({'key': f'{_APP_KEY}:{_APP_SECRET}',
                                     'accountId': 'oa_keep'})
        raw = store.read_account('oa_keep')
        self.assertEqual(raw['refreshToken'], _REFRESH)
        self.assertTrue(first['uid'])

    def test_long_token_alias_becomes_security_token(self) -> None:
        # STS 是长串；导入弹窗第二框给的若是 STS 就应当成 securityToken，
        # 而不是被存成「一次性 refresh token」。
        sts = 'sts-' + 'z' * 400
        public = self.adapter.import_account({
            'access': _ACCESS, 'secret': _SECRET, 'token': sts})
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['securityToken'], sts)
        self.assertEqual(raw['refreshToken'], '')
        self.assertTrue(self.adapter.checkin_eligible(raw))

    def test_secrets_never_leak_in_list(self) -> None:
        self.adapter.import_account({
            'modelAppKey': _APP_KEY, 'modelAppSecret': _APP_SECRET,
            'access': _ACCESS, 'secret': _SECRET,
            'securityToken': _STS_TOKEN, 'refreshToken': _REFRESH})
        blob = json.dumps(self.adapter.list_accounts(), ensure_ascii=False)
        for secret in (_APP_KEY, _APP_SECRET, _ACCESS, _SECRET, _STS_TOKEN,
                       _REFRESH):
            self.assertNotIn(secret, blob)


class AdapterCreditsTest(_AdapterCase):
    def test_credits_reports_buckets(self) -> None:
        self._seed()

        async def fake_sub(auth, *, proxy=None, timeout=None):
            return {
                'skus': [{'sku_code': 'officeace.personal.package',
                          'sku_name': '个人版',
                          'quotas': [{'sku_attr_code': C.POINTS_ATTR_CODE,
                                      'sku_value': 4000,
                                      'current_value': 1500,
                                      'expired_time': '2030-01-01T00:00:00Z'}]}],
                'bonus_skus': [{'activity_name': '签到奖励', 'points': 100,
                                'current_value': 0,
                                'expired_time': '2030-01-01T00:00:00Z'}],
            }

        with mock.patch.object(client, 'fetch_subscription', new=fake_sub):
            out = _async_run(self.adapter.credits('oa_1'))
        self.assertEqual(out['credits'], 2600)
        self.assertEqual(out['remain'], 2600)
        self.assertEqual(out['limit'], 4100)
        self.assertEqual(out['used'], 1500)
        self.assertEqual(len(out['expires']), 2)
        self.assertEqual(out['next_expire_at'], out['expires'][0]['expire_at'])
        self.assertEqual(out['plan_name'], '个人版')

    def test_credits_without_sts_is_explicit(self) -> None:
        self._seed(access='', secret='', securityToken='', refreshToken='')
        with self.assertRaises(PlatformError) as caught:
            _async_run(self.adapter.credits('oa_1'))
        self.assertEqual(caught.exception.code, 'no_sts')

    def test_usage_without_sts_marks_quota_unknown(self) -> None:
        self._seed(access='', secret='', securityToken='', refreshToken='')
        out = _async_run(self.adapter.usage('oa_1'))
        self.assertIsNone(out['session_usage'])
        self.assertFalse(out['entitlement']['quota_known'])
        self.assertTrue(out['notes'])


class AdapterCheckinTest(_AdapterCase):
    def test_checkin_reports_claimed_with_reward(self) -> None:
        self._seed()
        reads = {'n': 0}

        async def fake_sub(auth, *, proxy=None, timeout=None):
            reads['n'] += 1
            total = 4000 if reads['n'] == 1 else 4100
            return {'skus': [{'sku_code': 'officeace.personal.package',
                              'quotas': [{'sku_attr_code': C.POINTS_ATTR_CODE,
                                          'sku_value': total,
                                          'current_value': 0}]}]}

        async def fake_claim(auth, *, proxy=None, timeout=None):
            return {'status': 200, 'text': '{"bonus_skus":[]}',
                    'payload': {'bonus_skus': [
                        {'activity_name': '每日签到', 'points': 100}]}}

        with mock.patch.object(client, 'fetch_subscription', new=fake_sub), \
                mock.patch.object(client, 'bonus_claim', new=fake_claim):
            out = _async_run(self.adapter.checkin('oa_1'))
        self.assertTrue(out['ok'])
        self.assertTrue(out['checked_in'])
        self.assertEqual(out['earned_credit'], 100)
        self.assertIn('每日签到', out['message'])
        self.assertEqual(reads['n'], 2)

    def test_checkin_already_claimed_reports_zero(self) -> None:
        self._seed()
        payload = {'skus': [{'sku_code': 'officeace.personal.package',
                             'quotas': [{'sku_attr_code': C.POINTS_ATTR_CODE,
                                         'sku_value': 4000,
                                         'current_value': 0}]}]}

        async def fake_sub(auth, *, proxy=None, timeout=None):
            return payload

        async def fake_claim(auth, *, proxy=None, timeout=None):
            return {'status': 200, 'text': '{"bonus_skus":[]}',
                    'payload': {'bonus_skus': []}}

        with mock.patch.object(client, 'fetch_subscription', new=fake_sub), \
                mock.patch.object(client, 'bonus_claim', new=fake_claim):
            out = _async_run(self.adapter.checkin('oa_1'))
        self.assertTrue(out['checked_in'])
        self.assertEqual(out['earned_credit'], 0)
        self.assertTrue(out['already'])
        raw = store.read_account('oa_1')
        self.assertEqual(raw['checkin']['reward'], 0)
        self.assertEqual(raw['checkin']['checked_day'],
                         time.strftime('%Y-%m-%d'))

    def test_checkin_reward_from_total_growth(self) -> None:
        self._seed()
        reads = {'n': 0}

        async def fake_sub(auth, *, proxy=None, timeout=None):
            reads['n'] += 1
            total = 4000 if reads['n'] == 1 else 4000 + 50
            return {'skus': [{'sku_code': 'x',
                              'quotas': [{'sku_attr_code': C.POINTS_ATTR_CODE,
                                          'sku_value': total,
                                          'current_value': 0}]}]}

        async def fake_claim(auth, *, proxy=None, timeout=None):
            return {'status': 200, 'text': '{}', 'payload': {'bonus_skus': []}}

        with mock.patch.object(client, 'fetch_subscription', new=fake_sub), \
                mock.patch.object(client, 'bonus_claim', new=fake_claim):
            out = _async_run(self.adapter.checkin('oa_1'))
        self.assertEqual(out['earned_credit'], 50)
        self.assertIn('+50', out['message'])

    def test_checkin_rejected_reports_failure(self) -> None:
        self._seed()

        async def fake_claim(auth, *, proxy=None, timeout=None):
            raise PlatformError('风控拒绝', status=403, code='forbidden')

        with mock.patch.object(client, 'fetch_subscription',
                               new=_no_subscription), \
                mock.patch.object(client, 'bonus_claim', new=fake_claim):
            with self.assertRaises(PlatformError):
                _async_run(self.adapter.checkin('oa_1'))
        raw = store.read_account('oa_1')
        self.assertEqual(raw['checkin']['last_result'], 'error')

    def test_checkin_without_sts_is_explicit(self) -> None:
        self._seed(access='', secret='', securityToken='', refreshToken='')
        with self.assertRaises(PlatformError) as caught:
            _async_run(self.adapter.checkin('oa_1'))
        self.assertEqual(caught.exception.code, 'no_sts')

    def test_checkin_eligible_accepts_public_account(self) -> None:
        self.assertTrue(self.adapter.checkin_eligible({'can_subscribe': True}))
        self.assertFalse(self.adapter.checkin_eligible({'can_subscribe': False}))


async def _no_subscription(auth, *, proxy=None, timeout=None):
    raise PlatformError('no subscription', status=502, code='upstream_error')


class AdapterRefreshTest(_AdapterCase):
    def test_refresh_rotates_sts_and_persists_refresh_token(self) -> None:
        self._seed(stsExpiresAt=time.time() + 60,
                   stsIssuedAt=time.time() - 3540)

        async def fake_refresh(auth, *, proxy=None, timeout=None):
            return {'access': 'AK-NEW', 'secret': 'SEC-NEW',
                    'securityToken': 'STS-NEW', 'projectId': 'p-1',
                    'expiresAt': '2030-01-01T00:00:00Z',
                    'stsExpiresAt': 1893456000.0,
                    'stsIssuedAt': time.time(),
                    'refreshToken': 'REFRESH-NEW'}

        async def fake_derived(auth, *, proxy=None, timeout=None):
            return {}

        with mock.patch.object(client, 'refresh_sts', new=fake_refresh), \
                mock.patch.object(client, 'refresh_derived', new=fake_derived):
            auth = _async_run(self.adapter._platform_auth(
                store.read_account('oa_1')))
        self.assertEqual(auth['access'], 'AK-NEW')
        raw = store.read_account('oa_1')
        self.assertEqual(raw['refreshToken'], 'REFRESH-NEW')
        self.assertEqual(raw['securityToken'], 'STS-NEW')
        self.assertEqual(raw['stsExpiresAt'], 1893456000.0)

    def test_refresh_persists_clock_offset_and_best_effort_derived(self) -> None:
        self._seed(stsExpiresAt=time.time() + 60,
                   stsIssuedAt=time.time() - 3540)

        async def fake_refresh(auth, *, proxy=None, timeout=None):
            return {'access': 'AK-NEW', 'secret': 'SEC-NEW',
                    'securityToken': 'STS-NEW', 'projectId': '',
                    'expiresAt': '2030-01-01T00:00:00Z',
                    'stsExpiresAt': 1893456000.0,
                    'stsIssuedAt': time.time(),
                    'refreshToken': 'REFRESH-NEW',
                    'refreshExpiresAt': '2030-02-01T00:00:00Z',
                    'clockOffsetMs': -65000}

        async def fake_derived(auth, *, proxy=None, timeout=None):
            self.assertEqual(auth['access'], 'AK-NEW')
            self.assertEqual(auth['clockOffsetMs'], -65000)
            return {'modelAppKey': 'new-key', 'modelAppSecret': 'new-secret',
                    'maasBaseUrl': 'https://m.example',
                    'credentialV3': {'access': 'v3a', 'secret': 'v3s',
                                     'securityToken': 'v3t'},
                    'enterpriseSession': {'credential': 'ENT-NEW'}}

        with mock.patch.object(client, 'refresh_sts', new=fake_refresh), \
                mock.patch.object(client, 'refresh_derived', new=fake_derived):
            auth = _async_run(self.adapter._platform_auth(
                store.read_account('oa_1')))
        raw = store.read_account('oa_1')
        self.assertEqual(raw['clockOffsetMs'], -65000)
        self.assertEqual(raw['refreshExpiresAt'], '2030-02-01T00:00:00Z')
        self.assertEqual(raw['modelAppKey'], 'new-key')
        self.assertEqual(raw['credentialV3']['access'], 'v3a')
        self.assertEqual(raw['enterpriseSession']['credential'], 'ENT-NEW')
        self.assertEqual(auth['modelAppSecret'], 'new-secret')

    def test_derived_refresh_failure_keeps_rotated_sts(self) -> None:
        self._seed(stsExpiresAt=time.time() + 60,
                   stsIssuedAt=time.time() - 3540)

        async def fake_refresh(auth, *, proxy=None, timeout=None):
            return {'access': 'AK-NEW', 'secret': 'SEC-NEW',
                    'securityToken': 'STS-NEW', 'projectId': '',
                    'expiresAt': '', 'stsExpiresAt': time.time() + 3600,
                    'stsIssuedAt': time.time(), 'refreshToken': 'REFRESH-NEW'}

        async def boom(auth, *, proxy=None, timeout=None):
            raise RuntimeError('derived failed')

        with mock.patch.object(client, 'refresh_sts', new=fake_refresh), \
                mock.patch.object(client, 'refresh_derived', new=boom):
            auth = _async_run(self.adapter._platform_auth(
                store.read_account('oa_1')))
        self.assertEqual(auth['access'], 'AK-NEW')
        self.assertEqual(store.read_account('oa_1')['refreshToken'],
                         'REFRESH-NEW')

    def test_fresh_sts_is_not_refreshed(self) -> None:
        self._seed()

        async def boom(auth, *, proxy=None, timeout=None):
            raise AssertionError('不该续期')

        with mock.patch.object(client, 'refresh_sts', new=boom):
            auth = _async_run(self.adapter._platform_auth(
                store.read_account('oa_1')))
        self.assertEqual(auth['access'], _ACCESS)

    def test_persist_failure_aborts_before_using_new_credentials(self) -> None:
        self._seed(stsExpiresAt=time.time() + 1,
                   stsIssuedAt=time.time() - 3599)

        async def fake_refresh(auth, *, proxy=None, timeout=None):
            return {'access': 'AK-NEW', 'secret': 'SEC-NEW',
                    'securityToken': 'STS-NEW', 'projectId': '',
                    'expiresAt': '', 'stsExpiresAt': time.time() + 3600,
                    'stsIssuedAt': time.time(), 'refreshToken': 'REFRESH-NEW'}

        def boom(uid, patch):
            raise OSError('磁盘满')

        with mock.patch.object(client, 'refresh_sts', new=fake_refresh), \
                mock.patch.object(store, 'patch_account', new=boom):
            with self.assertRaises(PlatformError) as caught:
                _async_run(self.adapter._platform_auth(
                    store.read_account('oa_1')))
        self.assertEqual(caught.exception.code, 'persist_failed')

    def test_refresh_account_reads_both_surfaces(self) -> None:
        self._seed()
        calls: list[str] = []

        async def fake_models(auth, *, proxy=None, timeout=None):
            calls.append('models')
            return [{'id': 'glm-5.3'}]

        async def fake_sub(auth, *, proxy=None, timeout=None):
            calls.append('subscription')
            return {'skus': [{'sku_code': 'x',
                              'quotas': [{'sku_attr_code': C.POINTS_ATTR_CODE,
                                          'sku_value': 4000,
                                          'current_value': 1000}]}]}

        with mock.patch.object(client, 'fetch_models', new=fake_models), \
                mock.patch.object(client, 'fetch_subscription', new=fake_sub):
            public = _async_run(self.adapter.refresh_account('oa_1'))
        self.assertEqual(sorted(calls), ['models', 'subscription'])
        self.assertEqual(public['login_state'], '正常')
        raw = store.read_account('oa_1')
        self.assertEqual(raw['points'], 3000)
        self.assertEqual(raw['platformState'], 'ok')

    def test_refresh_account_400_on_models_does_not_freeze(self) -> None:
        self._seed()

        async def fake_models(auth, *, proxy=None, timeout=None):
            raise PlatformError('bad request', status=400, code='upstream_error')

        async def fake_sub(auth, *, proxy=None, timeout=None):
            return {'skus': []}

        with mock.patch.object(client, 'fetch_models', new=fake_models), \
                mock.patch.object(client, 'fetch_subscription', new=fake_sub):
            public = _async_run(self.adapter.refresh_account('oa_1'))
        self.assertEqual(public['login_state'], '正常')


class AdapterModelsTest(_AdapterCase):
    def _patch(self, payload: object, rates: dict | Exception):
        async def fake_get(url, **kwargs):
            return payload

        async def fake_rates(auth, *, proxy=None, timeout=None):
            if isinstance(rates, Exception):
                raise rates
            return rates

        return mock.patch.object(client.gw, 'get_json', new=fake_get), \
            mock.patch.object(client, 'fetch_token_rates', new=fake_rates)

    def test_live_catalog_is_filtered_by_official_whitelist(self) -> None:
        self._seed()
        payload = {'object': 'list', 'data': [
            {'id': 'glm-5.3'}, {'id': 'glm-5.3-flash'},
            {'id': 'deepseek-v4.1-flash-1017'},
            # 已下线 / 占位：倍率表里可能仍有，不能进目录。
            {'id': 'deepseek-v4.1-flash'}, {'id': 'glm-5.1'},
            {'id': 'deepseek-v4-flash-0731'}, {'id': 'wan2.1-video'},
            {'id': 'glm-4.6'},
            {'id': 'glm-5.4'},
        ]}
        getter, rates = self._patch(payload, {
            'glm-5.3': 0.79, 'glm-5.3-flash': 0.08,
            'deepseek-v4.1-flash-1017': 0.18,
            'deepseek-v4.1-flash': 0.18})
        with getter, rates:
            rows = _async_run(client.fetch_models(self.adapter._auth(
                store.read_account('oa_1'))))
        self.assertEqual([r['id'] for r in rows],
                         ['glm-5.3', 'glm-5.3-flash',
                          'deepseek-v4.1-flash-1017'])
        self.assertEqual(rows[0]['rate'], 0.79)
        self.assertEqual(rows[0]['name'], 'GLM-5.3 · x0.79')
        self.assertEqual(rows[2]['rate'], 0.18)

    def test_missing_rate_table_still_lists_whitelisted_models(self) -> None:
        self._seed()
        payload = {'data': [
            {'id': 'glm-5.3'},
            {'id': 'deepseek-v4.1-flash-1017', 'context_length': 1_000_000},
            {'id': 'wan2.1-video'}]}
        getter, rates = self._patch(
            payload, PlatformError('no sts', status=400, code='no_sts'))
        with getter, rates:
            rows = _async_run(client.fetch_models(self.adapter._auth(
                store.read_account('oa_1'))))
        self.assertEqual([r['id'] for r in rows],
                         ['glm-5.3', 'deepseek-v4.1-flash-1017'])
        # 倍率拿不到时退回内置快照的倍率，不影响目录展示。
        self.assertEqual(rows[1]['rate'], 0.18)

    def test_missing_rate_table_falls_back_to_seed(self) -> None:
        self._seed()
        payload = {'data': [{'id': 'wan2.1-video'}]}
        getter, rates = self._patch(
            payload, PlatformError('no sts', status=400, code='no_sts'))
        with getter, rates:
            rows = _async_run(client.fetch_models(self.adapter._auth(
                store.read_account('oa_1'))))
        self.assertEqual(len(rows), len(C.SEED_MODELS))

    def test_catalog_request_uses_basic_auth(self) -> None:
        self._seed()
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen['auth'] = request.headers.get('authorization')
            seen['ua'] = request.headers.get('user-agent')
            return httpx.Response(200, json={'data': [{'id': 'glm-5.3'}]})

        def factory(timeout, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(handler))

        async def fake_rates(auth, *, proxy=None, timeout=None):
            return {'glm-5.3': 0.79}

        with mock.patch.object(config, 'http_client', new=factory), \
                mock.patch.object(client, 'fetch_token_rates', new=fake_rates):
            _async_run(client.fetch_models(self.adapter._auth(
                store.read_account('oa_1'))))
        self.assertTrue(seen['auth'].startswith('Basic '))
        self.assertEqual(seen['ua'], C.UA)

    def test_public_models_carry_platform_prefix(self) -> None:
        self._seed()

        async def fake_models(auth, *, proxy=None, timeout=None):
            return [{'id': 'glm-5.3', 'name': 'GLM-5.3 · x0.79'}]

        with mock.patch.object(client, 'fetch_models', new=fake_models):
            rows = _async_run(self.adapter.list_models(refresh=True))
        self.assertEqual([r['id'] for r in rows], ['officeace/glm-5.3'])
        self.assertEqual(rows[0]['model_name'], 'glm-5.3')
        self.assertEqual(rows[0]['context_window'], 1_000_000)


class AdapterChatTest(_AdapterCase):
    def test_non_stream_passthrough_keeps_openai_shape(self) -> None:
        self._seed()
        seen: dict = {}

        async def fake_chat(auth, payload, *, proxy=None, timeout=None):
            seen['payload'] = payload
            seen['base'] = client.maas_base(auth)
            return {'id': 'x', 'object': 'chat.completion',
                    'choices': [{'message': {'content': 'hi'}}],
                    'usage': {'total_tokens': 3}}

        with mock.patch.object(client, 'chat', new=fake_chat):
            chat = _async_run(self.adapter.chat('glm-5.3', {
                'model': 'officeace/glm-5.3', 'messages': []}))
        self.assertEqual(seen['payload']['model'], 'glm-5.3')
        self.assertEqual(seen['base'], C.OFFICIAL_MAAS_BASE)
        self.assertEqual(chat.payload['usage']['total_tokens'], 3)
        self.assertEqual(chat.model, 'officeace/glm-5.3')

    def test_stream_passes_raw_bytes_through(self) -> None:
        self._seed()
        chunks = [b'data: {"choices":[{"delta":{"content":"he"}}]}\n\n',
                  b'data: {"choices":[{"delta":{"content":"llo"}}],'
                  b'"usage":{"total_tokens":4}}\n\n',
                  b'data: [DONE]\n\n']

        class _Stream:
            def __init__(self) -> None:
                self.closed = False

            async def aiter_bytes(self):
                for chunk in chunks:
                    yield chunk

            async def aclose(self) -> None:
                self.closed = True

        stream = _Stream()

        async def fake_open(auth, payload, *, proxy=None, idle_timeout=None):
            return stream

        async def collect(chat):
            out = b''
            async for chunk in chat.raw_stream:
                out += chunk
            return out

        with mock.patch.object(client, 'open_chat', new=fake_open):
            chat = _async_run(self.adapter.chat('glm-5.3', {
                'model': 'glm-5.3', 'messages': [], 'stream': True}))
            self.assertIsNotNone(chat.raw_stream)
            body = _async_run(collect(chat))
        self.assertEqual(body, b''.join(chunks))
        self.assertEqual(chat.usage.get('total_tokens'), 4)
        self.assertTrue(stream.closed)

    def test_basic_header_not_bearer(self) -> None:
        headers = client._model_headers(
            {'modelAppKey': _APP_KEY, 'modelAppSecret': _APP_SECRET})
        expected = 'Basic ' + base64.b64encode(
            f'{_APP_KEY}:{_APP_SECRET}'.encode()).decode()
        self.assertEqual(headers['Authorization'], expected)
        self.assertEqual(headers['User-Agent'], C.UA)

    def test_missing_model_credentials_is_login_expired(self) -> None:
        with self.assertRaises(PlatformError) as caught:
            client._model_headers({'modelAppKey': '', 'modelAppSecret': ''})
        self.assertEqual(caught.exception.code, 'login_expired')

    def test_dump_tool_writes_request_and_response_without_credentials(
            self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ,
                                 {'WB_OFFICEACE_DUMP_DIR': tmp}):
                stem = client._dump_request(
                    'POST', 'https://gw.example/v2/chat/completions',
                    {'Authorization': 'Basic secret-basic',
                     'x-span-id': 'abc'},
                    {'model': 'glm-5.3', 'stream': True})
                client._dump_response(stem, 200, {'Set-Cookie': 'sid=1'},
                                      {'ok': True})
            files = sorted(Path(tmp).glob('*.json'))
            self.assertEqual(len(files), 2)
            blob = ''.join(p.read_text(encoding='utf-8') for p in files)
            self.assertNotIn('secret-basic', blob)
            self.assertNotIn('sid=1', blob)
            self.assertIn('Basic <redacted', blob)
            self.assertIn('glm-5.3', blob)

    def test_dump_tool_is_off_by_default(self) -> None:
        with mock.patch.dict(os.environ, clear=False):
            os.environ.pop('WB_OFFICEACE_DUMP_DIR', None)
            self.assertEqual(client._dump_dir(), '')
            self.assertEqual(client._dump_request(
                'POST', 'https://gw.example/x', {}, {}), '')


class AdapterLoginTest(_AdapterCase):
    def test_login_start_exposes_url_and_poll_succeeds(self) -> None:
        begin = {'state': 'st-9', 'verifier': 'v-9',
                 'jwk': dict(_JWK), 'url': 'https://auth.example/x'}

        def fake_start(**kwargs):
            return begin

        credential = {
            'access': _ACCESS, 'secret': _SECRET,
            'securityToken': _STS_TOKEN, 'projectId': '',
            'expiresAt': '', 'stsExpiresAt': time.time() + 3600,
            'stsIssuedAt': time.time(), 'refreshToken': _REFRESH,
            'codeVerifier': 'v-9', 'dpopJwk': dict(_JWK),
            'oauthClient': C.CLIENT_ID,
            'modelAppKey': _APP_KEY, 'modelAppSecret': _APP_SECRET,
            'maasBaseUrl': '', 'accountId': ''}

        with mock.patch.object(client, 'start_login_sync', new=fake_start), \
                mock.patch.object(client, 'poll_login_sync',
                                  new=lambda state, **kw: 'code-1'), \
                mock.patch.object(client, 'finish_login_sync',
                                  new=lambda code, v, jwk, **kw: credential):
            started = self.adapter.login_start()
            self.assertTrue(started['login_id'])
            self.assertEqual(started['url'], 'https://auth.example/x')
            login._run(started['login_id'], begin)
            final = self.adapter.login_poll(started['login_id'])
        self.assertEqual(final['status'], 'success')
        self.assertTrue(final['account']['has_maas'])
        self.assertEqual(len(self.adapter.list_accounts()), 1)

    def test_skip_existing_second_platform_keeps_old_credentials(self) -> None:
        # 双平台登录第二个平台（skip_existing=True）：已有同身份账号时
        # 成功结束并告知未覆盖，旧 refresh token 不被新登录覆盖。
        seeded = self.adapter.import_account({
            'accountId': 'acct-same', 'modelAppKey': _APP_KEY,
            'modelAppSecret': _APP_SECRET, 'refreshToken': 'old-refresh',
            'stsExpiresAt': time.time() + 3600})
        begin = {'state': 'st-e', 'verifier': 'v-e',
                 'jwk': dict(_JWK), 'url': 'https://auth.example/e'}
        credential = {
            'access': _ACCESS, 'secret': _SECRET,
            'securityToken': _STS_TOKEN, 'projectId': '',
            'expiresAt': '', 'stsExpiresAt': time.time() + 3600,
            'stsIssuedAt': time.time(), 'refreshToken': 'new-refresh',
            'codeVerifier': 'v-e', 'dpopJwk': dict(_JWK),
            'oauthClient': C.CLIENT_ID,
            'modelAppKey': _APP_KEY, 'modelAppSecret': _APP_SECRET,
            'maasBaseUrl': '', 'accountId': 'acct-same'}
        with mock.patch.object(client, 'start_login_sync',
                               new=lambda **kw: begin), \
                mock.patch.object(client, 'poll_login_sync',
                                  new=lambda state, **kw: 'code-e'), \
                mock.patch.object(client, 'finish_login_sync',
                                  new=lambda code, v, jwk, **kw: credential):
            started = self.adapter.login_start(skip_existing=True)
            login._run(started['login_id'], begin)
            final = self.adapter.login_poll(started['login_id'])
        self.assertEqual(final['status'], 'success')
        self.assertTrue(final['existing'])
        self.assertIn('未覆盖已存在账号', final['message'])
        self.assertEqual(final['account']['uid'], seeded['uid'])
        raw = store.read_account(seeded['uid'])
        self.assertEqual(raw['refreshToken'], 'old-refresh')
        self.assertEqual(len(self.adapter.list_accounts()), 1)

        # 单平台重新登录（skip_existing=False）仍按原行为更新凭据。
        with mock.patch.object(client, 'start_login_sync',
                               new=lambda **kw: begin), \
                mock.patch.object(client, 'poll_login_sync',
                                  new=lambda state, **kw: 'code-e'), \
                mock.patch.object(client, 'finish_login_sync',
                                  new=lambda code, v, jwk, **kw: credential):
            started = self.adapter.login_start()
            login._run(started['login_id'], begin)
            final = self.adapter.login_poll(started['login_id'])
        self.assertEqual(final['status'], 'success')
        self.assertFalse(final['existing'])
        raw = store.read_account(seeded['uid'])
        self.assertEqual(raw['refreshToken'], 'new-refresh')

    def test_poll_unknown_session(self) -> None:
        with self.assertRaises(PlatformError) as caught:
            self.adapter.login_poll('nope')
        self.assertEqual(caught.exception.code, 'login_not_found')


class AdapterDesktopTest(_AdapterCase):
    def test_import_from_desktop_only_gives_model_credentials(self) -> None:
        rows = [{'id': 'glm-5.3', 'maasBaseUrl': 'gw.example',
                 'modelAppKey': _APP_KEY, 'modelAppSecret': _APP_SECRET,
                 'source': 'desktop'}]
        with mock.patch.object(desktop, 'read_accounts', new=lambda: rows), \
                mock.patch.object(desktop, 'storage_paths',
                                  new=lambda: [{'path': Path('/x/models.json'),
                                                'user': 'u'}]):
            out = self.adapter.import_from_desktop()
        self.assertEqual(len(out['imported']), 1)
        self.assertTrue(out['imported'][0]['has_maas'])
        self.assertFalse(out['imported'][0]['can_subscribe'])
        self.assertEqual(out['sources'], [str(Path('/x/models.json'))])
        self.assertEqual(out['failed'], [])

    def test_bad_desktop_row_is_reported_not_fatal(self) -> None:
        rows = [{'id': 'broken'}, {'maasBaseUrl': 'gw',
                                   'modelAppKey': _APP_KEY,
                                   'modelAppSecret': _APP_SECRET}]
        with mock.patch.object(desktop, 'read_accounts', new=lambda: rows), \
                mock.patch.object(desktop, 'storage_paths', new=lambda: []):
            out = self.adapter.import_from_desktop()
        self.assertEqual(len(out['imported']), 1)
        self.assertEqual(len(out['failed']), 1)


class SyncClientTest(unittest.TestCase):
    def test_empty_proxy_is_omitted_and_env_proxy_disabled(self) -> None:
        seen: dict = {}

        class FakeClient:
            def __init__(self, **kwargs):
                seen.update(kwargs)
                self.closed = False

        with mock.patch.object(client.gw, 'selected_proxy', return_value=''), \
                mock.patch.object(client.httpx, 'Client', new=FakeClient):
            client._sync_client(None, 5)
        self.assertNotIn('proxy', seen)
        self.assertIs(seen.get('trust_env'), False)
        self.assertEqual(seen['timeout'].connect, 10)

    def test_selected_proxy_is_passed_when_non_empty(self) -> None:
        seen: dict = {}

        class FakeClient:
            def __init__(self, **kwargs):
                seen.update(kwargs)

        with mock.patch.object(client.gw, 'selected_proxy',
                               return_value='http://127.0.0.1:7890'), \
                mock.patch.object(client.httpx, 'Client', new=FakeClient):
            client._sync_client(None, 5)
        self.assertEqual(seen.get('proxy'), 'http://127.0.0.1:7890')
        self.assertIs(seen.get('trust_env'), False)


def _jwt(payload: dict) -> str:
    raw = base64.urlsafe_b64encode(
        json.dumps(payload).encode('utf-8')).decode('ascii').rstrip('=')
    return f'x.{raw}.y'


def _date_header(offset_seconds: float = 0.0) -> str:
    stamp = datetime.now(timezone.utc) + timedelta(seconds=offset_seconds)
    return format_datetime(stamp, usegmt=True)


def _token_payload(**overrides) -> dict:
    data = {
        'credentials': {
            'access_key_id': 'AK-NEW',
            'secret_access_key': 'SEC-NEW',
            'security_token': 'STS-NEW',
            'project_id': 'proj-x',
            'expiration': '2030-01-01T00:00:00Z',
        },
        'refresh_token': 'REFRESH-NEW',
    }
    data.update(overrides)
    return data


class ClockTest(unittest.TestCase):
    def test_server_time_and_offset_threshold(self) -> None:
        response = httpx.Response(200, headers={'Date': _date_header()})
        skew = client.server_clock_skew_ms(response)
        self.assertIsNotNone(skew)
        self.assertLess(abs(skew), 2000)
        self.assertIsNone(client.significant_clock_offset(999))
        self.assertIsNone(client.significant_clock_offset(-999))
        self.assertEqual(client.significant_clock_offset(1000), 1000)
        self.assertEqual(client.significant_clock_offset(-1500), -1500)
        self.assertIsNone(client.significant_clock_offset(float('nan')))
        self.assertIsNone(client.parse_server_time_ms(
            httpx.Response(200, headers={'Date': 'not-a-date'})))

    def test_clock_skew_message_direction_and_rounding(self) -> None:
        slow = client.format_clock_skew_message(150000)  # 本机比服务器慢 2.5 分钟
        fast = client.format_clock_skew_message(-150000)
        self.assertIn('偏慢约 3 分钟', slow)
        self.assertIn('偏快约 3 分钟', fast)
        self.assertIn('同步为北京时间', slow)
        self.assertIsNone(client.resolve_clock_skew_failure(1000, 'ok'))
        body = client.resolve_clock_skew_failure(None, 'client clock is ahead')
        self.assertEqual(body['code'], 'oauth_clock_skew')
        header = client.resolve_clock_skew_failure(120000, '')
        self.assertIn('偏慢', header['message'])

    def test_exchange_code_retries_once_with_server_clock(self) -> None:
        seen: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            proof = request.headers.get('dpop') or ''
            payload = json.loads(
                base64.urlsafe_b64decode(proof.split('.')[1] + '=='))
            seen.append(payload)
            if len(seen) == 1:
                return httpx.Response(
                    400, json={'error_code': 'STS5.1804',
                               'error_msg': 'DPoP proof issued in the future'},
                    headers={'Date': _date_header(120)})
            return httpx.Response(200, json=_token_payload(),
                                  headers={'Date': _date_header(120)})

        def factory(proxy, timeout):
            return httpx.Client(transport=httpx.MockTransport(handler))

        with mock.patch.object(client, '_sync_client', new=factory):
            out = client._exchange_code_sync(
                'code-1', 'ver', dict(_JWK), timeout=5, proxy=None,
                clock_offset_ms=0)
        self.assertEqual(len(seen), 2)
        self.assertGreaterEqual(seen[1]['iat'] - seen[0]['iat'], 118)
        self.assertEqual(out['access'], 'AK-NEW')
        self.assertEqual(out['loginContext'], 'personal')
        self.assertGreater(out['clockOffsetMs'], 60000)

    def test_exchange_code_non_clock_failure_hides_upstream_body(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={
                'error_code': 'STS5.1806',
                'error_msg': 'raw refresh token has been used SECRET-MARK'})

        def factory(proxy, timeout):
            return httpx.Client(transport=httpx.MockTransport(handler))

        with mock.patch.object(client, '_sync_client', new=factory):
            with self.assertRaises(PlatformError) as caught:
                client._exchange_code_sync(
                    'code-1', 'ver', dict(_JWK), timeout=5, proxy=None)
        self.assertEqual(caught.exception.code,
                         'oauth_token_exchange_failed')
        self.assertEqual(caught.exception.message,
                         '授权码交换失败，请重新登录')
        self.assertNotIn('SECRET-MARK', caught.exception.message)

    def test_exchange_code_reports_clock_skew_after_failed_retry(self) -> None:
        calls = {'n': 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls['n'] += 1
            return httpx.Response(
                400, json={'error_code': 'STS5.1804'},
                headers={'Date': _date_header(180)})

        def factory(proxy, timeout):
            return httpx.Client(transport=httpx.MockTransport(handler))

        with mock.patch.object(client, '_sync_client', new=factory):
            with self.assertRaises(PlatformError) as caught:
                client._exchange_code_sync(
                    'code-1', 'ver', dict(_JWK), timeout=5, proxy=None)
        self.assertEqual(calls['n'], 2)
        self.assertEqual(caught.exception.code, 'oauth_clock_skew')
        self.assertIn('偏慢', caught.exception.message)


class RefreshErrorTest(unittest.TestCase):
    def test_refresh_error_classification(self) -> None:
        self.assertEqual(client.classify_refresh_error(
            'STS5.1804', 'future'), 'transient')
        self.assertEqual(client.classify_refresh_error(
            'STS5.1806', 'refresh token has been used'), 'concurrent-consumed')
        self.assertEqual(client.classify_refresh_error(
            'STS5.1806', 'ExpiredRefreshToken'), 'fatal')
        self.assertEqual(client.classify_refresh_error(
            'APIG.0000', 'network'), 'transient')
        self.assertEqual(client.classify_refresh_error(
            'OAUTH_PROFILE_PERSIST_FAILED'), 'fatal')

    def test_dead_refresh_keeps_old_patterns_but_not_1804(self) -> None:
        self.assertFalse(client._dead_refresh(
            '{"error_code":"STS5.1804"}'))
        self.assertTrue(client._dead_refresh(
            '{"error_code":"STS5.1806","error_msg":"has been used"}'))
        self.assertTrue(client._dead_refresh('refresh token has been used'))
        self.assertTrue(client._dead_refresh('ExpiredRefreshToken'))

    def test_refresh_failure_error_maps_fatal_and_transient(self) -> None:
        fatal = client._refresh_failure_error(
            json.dumps({'error_code': 'STS5.1806',
                        'error_msg': 'refresh token has been used'}), 400)
        self.assertEqual(fatal.status, 401)
        self.assertEqual(fatal.code, 'login_expired')
        transient = client._refresh_failure_error(
            json.dumps({'error_code': 'STS5.1804'}), 400)
        self.assertEqual(transient.status, 502)
        self.assertEqual(transient.code, 'upstream_error')

    def test_sts_patch_reads_id_token_and_thresholds_offset(self) -> None:
        token = _token_payload(
            id_token=_jwt({'sub': 'sub-1',
                           'preferred_username': 'alice'}),
            refresh_expires_at='2031-01-01T00:00:00Z')
        out = client._sts_patch(token, {'projectId': 'keep'},
                                issued_at=100.0, clock_offset_ms=999)
        self.assertEqual(out['accountId'], 'sub-1')
        self.assertEqual(out['userName'], 'alice')
        self.assertEqual(out['refreshExpiresAt'], '2031-01-01T00:00:00Z')
        self.assertNotIn('clockOffsetMs', out)
        big = client._sts_patch(token, {}, issued_at=100.0,
                                clock_offset_ms=1500)
        self.assertEqual(big['clockOffsetMs'], 1500)


class AsyncRefreshClockTest(unittest.TestCase):
    def _run(self, handler, auth):
        def factory(timeout, *, proxy=None, lane=''):
            return httpx.AsyncClient(transport=httpx.MockTransport(handler))

        with mock.patch.object(config, 'http_client', new=factory):
            return _async_run(client.refresh_sts(auth, timeout=5))

    def test_refresh_retries_1804_with_date_clock_and_persists_offset(self) -> None:
        seen: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            proof = request.headers.get('dpop') or ''
            seen.append(json.loads(
                base64.urlsafe_b64decode(proof.split('.')[1] + '==')))
            if len(seen) == 1:
                return httpx.Response(
                    400, json={'error_code': 'STS5.1804'},
                    headers={'Date': _date_header(120)})
            return httpx.Response(200, json=_token_payload(),
                                  headers={'Date': _date_header(120)})

        auth = {'refreshToken': _REFRESH, 'dpopJwk': dict(_JWK),
                'clockOffsetMs': 0, 'projectId': 'old-proj'}
        out = self._run(handler, auth)
        self.assertEqual(len(seen), 2)
        self.assertGreaterEqual(seen[1]['iat'] - seen[0]['iat'], 118)
        self.assertEqual(out['projectId'], 'proj-x')
        self.assertGreater(out['clockOffsetMs'], 60000)

    def test_refresh_success_small_observed_skew_clears_old_offset(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=_token_payload(),
                                  headers={'Date': _date_header()})

        out = self._run(handler, {'refreshToken': _REFRESH,
                                  'dpopJwk': dict(_JWK),
                                  'clockOffsetMs': 5000})
        self.assertIn('clockOffsetMs', out)
        self.assertIsNone(out['clockOffsetMs'])


class PermissionParsingTest(unittest.TestCase):
    def test_identity_requires_all_fields_and_parses_urn(self) -> None:
        parsed = {'data': {
            'account_id': 'acct-1',
            'principal_id': 'pid-1',
            'principal_urn': 'iam::acct-1:user:alice',
        }}
        ident = client.extract_permission_identity(parsed)
        self.assertEqual(ident['userName'], 'alice')
        self.assertEqual(ident['accountId'], 'acct-1')
        self.assertIsNone(client.extract_permission_identity({
            'account_id': 'acct-1', 'principal_id': 'pid-1'}))
        self.assertEqual(client.parse_user_name_from_principal_urn(
            'sts::x:assumed-agency:agency/bob'), 'bob')
        self.assertEqual(client.parse_user_name_from_principal_urn(
            'sts::x:external-user:ext/carol'), 'carol')
        self.assertEqual(client.parse_user_name_from_principal_urn('bad'), '')

    def test_model_info_extraction_and_camel_case(self) -> None:
        payload = {'result': {'subscription': {'model_info': {
            'modelApiUrlBase': 'https://m.example',
            'modelAuthInfo': {'modelAppKey': 'k', 'modelAppSecret': 's'},
        }}}}
        info = client.extract_model_info(payload)
        self.assertTrue(client.has_complete_model_info(info))
        self.assertEqual(client._model_info_fields(info), {
            'modelAppKey': 'k', 'modelAppSecret': 's',
            'maasBaseUrl': 'https://m.example'})
        self.assertFalse(client.has_complete_model_info({
            'model_api_url_base': 'https://m.example',
            'model_auth_info': {'model_app_key': 'k'}}))

    def test_permission_headers_include_only_non_empty_values(self) -> None:
        headers = client._permission_headers({
            'securityToken': 'sts', 'projectId': 'p-1'})
        self.assertEqual(headers['x-subscription-type'], 'v2')
        self.assertEqual(headers['X-Security-Token'], 'sts')
        self.assertEqual(headers['X-Project-ID'], 'p-1')
        empty = client._permission_headers({'securityToken': '',
                                            'projectId': ''})
        self.assertNotIn('X-Security-Token', empty)
        self.assertNotIn('X-Project-ID', empty)

    def test_permission_fields_partial_identity_is_ignored(self) -> None:
        fields = client._permission_fields({'data': {
            'account_id': 'acct-1', 'principal_id': 'pid-1',
            'principal_urn': 'bad-urn',
            'model_info': {
                'model_api_url_base': 'https://m.example',
                'model_auth_info': {'model_app_key': 'k',
                                    'model_app_secret': 's'}},
        }})
        self.assertEqual(fields['accountId'], '')
        self.assertEqual(fields['principalId'], '')
        self.assertEqual(fields['principalUrn'], '')
        self.assertEqual(fields['userName'], '')
        self.assertEqual(fields['modelAppKey'], 'k')

    def test_permission_request_is_signed_get_with_identity_and_model(self) -> None:
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen['method'] = request.method
            seen['headers'] = {k.lower(): v for k, v in request.headers.items()}
            seen['path'] = request.url.path
            return httpx.Response(200, json={'data': {
                'account_id': 'acct-1',
                'principal_id': 'pid-1',
                'principal_urn': 'iam::acct-1:user:alice',
                'model_info': {
                    'model_api_url_base': 'https://m.example',
                    'model_auth_info': {'model_app_key': 'k',
                                        'model_app_secret': 's'},
                },
            }})

        def factory(proxy, timeout):
            return httpx.Client(transport=httpx.MockTransport(handler))

        auth = {'access': _ACCESS, 'secret': _SECRET,
                'securityToken': _STS_TOKEN, 'projectId': 'p-1'}
        with mock.patch.object(client, '_sync_client', new=factory):
            out = client._permission_sync(auth, timeout=5, proxy=None)
        self.assertEqual(seen['method'], 'GET')
        self.assertEqual(seen['path'], C.PERMISSION_PATH)
        headers = seen['headers']
        self.assertEqual(headers['x-subscription-type'], 'v2')
        self.assertEqual(headers['x-security-token'], _STS_TOKEN)
        self.assertEqual(headers['x-project-id'], 'p-1')
        self.assertTrue(headers['authorization'].startswith('SDK-HMAC-SHA256'))
        self.assertEqual(out['accountId'], 'acct-1')
        self.assertEqual(out['principalId'], 'pid-1')
        self.assertEqual(out['userName'], 'alice')
        self.assertEqual(out['modelAppKey'], 'k')

    def test_banned_and_promotion_error_messages(self) -> None:
        banned = client._permission_http_error(
            'x', 403, json.dumps({'error_code': 'AgentArts.11000006',
                                  'error_msg': '账号已被封禁'}))
        self.assertEqual(banned.code, 'oauth_user_banned')
        self.assertEqual(banned.status, 403)
        promo = client._subscribe_http_error(
            400, json.dumps({'error_code': 'AgentArts.11000008'}))
        self.assertEqual(promo.code, 'need_promotion_code')
        self.assertEqual(promo.message, '邀请码无效，请重新输入')
        other = client._subscribe_http_error(500, 'boom')
        self.assertEqual(other.code, 'upstream_error')


class IamV3Test(unittest.TestCase):
    def test_parse_iam_v3_payload_inherits_project_and_expiry(self) -> None:
        payload = {'data': {'credential': {
            'access': 'v3a', 'secret': 'v3s',
            'securitytoken': 'v3t',
            'expires_at': '2030-01-01T00:00:00Z'}}}
        out = client._parse_iam_v3_payload(
            payload, {'projectId': 'p-old', 'expiresAt': '2029-01-01T00:00:00Z'})
        self.assertEqual(out['access'], 'v3a')
        self.assertEqual(out['securityToken'], 'v3t')
        self.assertEqual(out['projectId'], 'p-old')
        self.assertEqual(out['expiresAt'], '2030-01-01T00:00:00Z')
        missing = client._parse_iam_v3_payload(
            {'credential': {'access': 'a', 'secret': 's'}}, {})
        self.assertIsNone(missing)

    def test_iam_v3_request_body_and_headers(self) -> None:
        url, body, signed = client._iam_v3_parts({
            'access': _ACCESS, 'secret': _SECRET,
            'securityToken': _STS_TOKEN})
        self.assertEqual(url, C.IAM_SECURITY_TOKEN_URL)
        parsed = json.loads(body)
        self.assertEqual(
            parsed['auth']['identity']['methods'], ['token'])
        self.assertEqual(
            parsed['auth']['identity']['token']['duration_seconds'],
            C.IAM_V3_CREDENTIAL_DURATION_SECONDS)
        headers = {k.lower(): v for k, v in signed.items()}
        self.assertEqual(headers['x-security-token'], _STS_TOKEN)
        self.assertIn('application/json;charset=utf8',
                      headers['content-type'])
        self.assertTrue(headers['authorization'].startswith('SDK-HMAC-SHA256'))

    def test_fetch_iam_v3_sync_returns_none_on_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(403, json={'error_code': 'APIG.0301'})

        def factory(proxy, timeout):
            return httpx.Client(transport=httpx.MockTransport(handler))

        auth = {'access': _ACCESS, 'secret': _SECRET,
                'securityToken': _STS_TOKEN}
        with mock.patch.object(client, '_sync_client', new=factory):
            self.assertIsNone(client.fetch_iam_v3_sync(auth))

    def test_resolve_project_id_uses_v3_for_vpc_probe_then_requeries(self) -> None:
        calls: list[dict] = []
        projects = [[], [{'id': 'proj-new', 'name': C.REGION,
                          'enabled': True}]]

        def fake_projects(region, access, secret, token, *, timeout, proxy):
            calls.append({'kind': 'projects', 'access': access})
            return projects.pop(0)

        def fake_probe(region, access, secret, token, *, timeout, proxy):
            calls.append({'kind': 'vpc', 'region': region, 'access': access,
                          'token': token})

        auth = {'access': 'v5a', 'secret': 'v5s',
                'securityToken': 'v5t'}
        v3 = {'access': 'v3a', 'secret': 'v3s',
              'securityToken': 'v3t'}
        with mock.patch.object(client, '_fetch_projects_sync',
                               new=fake_projects), \
                mock.patch.object(client, '_probe_vpc_auto_create_project_sync',
                                  new=fake_probe), \
                mock.patch.object(client, 'resolve_target_region',
                                  return_value='cn-southwest-2'):
            out = client.resolve_project_id_sync(auth, v3, timeout=5)
        self.assertEqual(out, 'proj-new')
        self.assertEqual([c['kind'] for c in calls],
                         ['projects', 'vpc', 'projects'])
        self.assertEqual(calls[1]['access'], 'v3a')
        self.assertEqual(calls[1]['token'], 'v3t')
        self.assertEqual(calls[2]['access'], 'v5a')


class EnterpriseLoginTest(unittest.TestCase):
    def test_normalize_cell_host(self) -> None:
        self.assertEqual(client.normalize_cell_host('Cell.Example'),
                         'cell.example')
        self.assertEqual(client.normalize_cell_host(
            'https://cell.example:8443/'), 'cell.example:8443')
        self.assertEqual(client.normalize_cell_host('http://h:80'),
                         'h:80')
        for bad in ('', 'a/b', 'user@host', 'host/path', 'host?x=1',
                    'host#frag', 'ftp://host', 'h' * 254, 'host:bad',
                    None, 123):
            self.assertIsNone(client.normalize_cell_host(bad), bad)

    def test_parse_enterprise_model_infos_requires_complete_first_entry(self) -> None:
        payload = {'data': {'model_infos': [{
            'model_api_url_base': 'https://m.example',
            'model_auth_info': {'model_app_key': 'k',
                                'model_app_secret': 's'},
        }]}}
        self.assertEqual(client.parse_enterprise_model_infos(payload), {
            'modelAppKey': 'k', 'modelAppSecret': 's',
            'maasBaseUrl': 'https://m.example'})
        self.assertEqual(client.parse_enterprise_model_infos(
            payload['data']), {
            'modelAppKey': 'k', 'modelAppSecret': 's',
            'maasBaseUrl': 'https://m.example'})
        self.assertEqual(client.parse_enterprise_model_infos({
            'result': payload['data']}), {})
        self.assertEqual(client.parse_enterprise_model_infos({'data': {
            'model_infos': [{'model_api_url_base': 'https://m.example',
                             'model_auth_info': {'model_app_key': 'k'}}]},
        }), {})

    def test_enterprise_two_step_uses_v11_without_subscription_type(self) -> None:
        seen: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            headers = {k.lower(): v for k, v in request.headers.items()}
            seen.append({'url': str(request.url), 'headers': headers,
                         'body': request.content.decode('utf-8')})
            if 'session/token' not in request.url.path:
                return httpx.Response(200, json={
                    'cell_host': 'cell.example:8443',
                    'center_cell_auth_code': 'code-1',
                    'center_cell_session_id': 'sess-1'})
            return httpx.Response(200, json={
                'credential': 'ENT-TOKEN', 'expires_in': 86400,
                'user_id': 'u-1', 'application_id': 'app-1',
                'domain_id': 'dom-1', 'user_name': 'alice',
                'cell_host': 'other.example:9443'})

        def factory(proxy, timeout):
            return httpx.Client(transport=httpx.MockTransport(handler))

        auth = {'access': _ACCESS, 'secret': _SECRET,
                'securityToken': _STS_TOKEN}
        with mock.patch.object(client, '_sync_client', new=factory):
            session = client._enterprise_login_sync(auth, timeout=5, proxy=None)
        self.assertEqual(len(seen), 2)
        step1, step2 = seen
        self.assertIn('/v1/appapi/auth/enterprise/validate-iam-user',
                      step1['url'])
        self.assertNotIn('x-subscription-type', step1['headers'])
        self.assertTrue(step1['headers']['authorization'].startswith(
            'V11-HMAC-SHA256'))
        self.assertEqual(step1['body'], '{}')
        self.assertTrue(step2['url'].startswith(
            'https://cell.example:8443/v1/appapi/session/token'))
        self.assertNotIn('authorization', step2['headers'])
        self.assertNotIn('x-security-token', step2['headers'])
        self.assertEqual(json.loads(step2['body']), {
            'center_cell_auth_code': 'code-1',
            'center_cell_session_id': 'sess-1'})
        self.assertEqual(session['credential'], 'ENT-TOKEN')
        self.assertEqual(session['cellHost'], 'other.example:9443')
        self.assertEqual(session['domainId'], 'dom-1')
        self.assertEqual(session['iamUserId'], 'u-1')
        self.assertEqual(session['userName'], 'alice')

    def test_enterprise_cell_override_must_be_valid_before_network(self) -> None:
        called = {'n': 0}

        def factory(proxy, timeout):
            called['n'] += 1
            raise AssertionError('不该发请求')

        auth = {'access': _ACCESS, 'secret': _SECRET,
                'securityToken': _STS_TOKEN}
        with mock.patch.dict('os.environ',
                             {'OFFICE_CLAW_ENTERPRISE_CELL_HOST': 'bad/path'}), \
                mock.patch.object(client, '_sync_client', new=factory):
            with self.assertRaises(client._EnterpriseLoginFailure):
                client._enterprise_login_sync(auth, timeout=5, proxy=None)
        self.assertEqual(called['n'], 0)

    def test_enterprise_step1_retries_with_iam_v3_on_401(self) -> None:
        auths: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if 'session/token' in request.url.path:
                return httpx.Response(200, json={
                    'credential': 'ENT', 'expires_in': 60,
                    'user_id': 'u', 'application_id': 'a',
                    'domain_id': 'd', 'user_name': 'n'})
            auths.append(request.headers.get('authorization', ''))
            if len(auths) == 1:
                return httpx.Response(401, json={'error_code': 'APIG.0301'})
            return httpx.Response(200, json={
                'cell_host': 'cell.example',
                'center_cell_auth_code': 'c',
                'center_cell_session_id': 's'})

        def factory(proxy, timeout):
            return httpx.Client(transport=httpx.MockTransport(handler))

        def fake_v3(auth, *, timeout=0, proxy=None):
            return {'access': 'V3AK', 'secret': 'V3SK',
                    'securityToken': 'V3ST'}

        auth = {'access': _ACCESS, 'secret': _SECRET,
                'securityToken': _STS_TOKEN}
        with mock.patch.object(client, '_sync_client', new=factory), \
                mock.patch.object(client, 'fetch_iam_v3_sync', new=fake_v3):
            session = client._enterprise_login_sync(auth, timeout=5, proxy=None)
        self.assertEqual(len(auths), 2)
        self.assertIn('Credential=V3AK/', auths[1])
        self.assertEqual(session['credential'], 'ENT')

    def test_friendly_enterprise_messages(self) -> None:
        cases = [
            (client._EnterpriseLoginFailure('x', 'AgentArts.11000013', 400),
             '企业版账号未开通，请联系企业管理员开通'),
            (client._EnterpriseLoginFailure('x', '', 404),
             '企业版账号未开通，请联系企业管理员开通'),
            (client._EnterpriseLoginFailure('x', '', 502),
             '企业版账号未开通，请联系企业管理员开通'),
            (client._EnterpriseLoginFailure('x', '', 0),
             '网络连接失败，请检查网络后重试'),
            (client._EnterpriseLoginFailure('x', 'APIG.0602', 401),
             '登录凭证已过期，请重新登录'),
            (client._EnterpriseLoginFailure('x', '', 401,
                                            'security token has expired'),
             '登录凭证已过期，请重新登录'),
            (client._EnterpriseLoginFailure('x', '', 403),
             '登录凭证校验未通过，请重新登录'),
            (client._EnterpriseLoginFailure('x', '', 400),
             '企业版登录失败，请重新登录'),
        ]
        for exc, expected in cases:
            self.assertEqual(client._friendly_enterprise_message(exc), expected)

    def test_enterprise_missing_iam_credential_message(self) -> None:
        with self.assertRaises(PlatformError) as caught:
            client._enterprise_login_sync({}, timeout=5, proxy=None)
        self.assertEqual(caught.exception.code,
                         'oauth_enterprise_login_failed')
        self.assertEqual(caught.exception.message,
                         '企业版登录缺少 IAM 凭证，请重新登录')

    def test_async_run_enterprise_login_success_and_network_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if 'session/token' in request.url.path:
                return httpx.Response(200, json={
                    'credential': 'ENT', 'expires_in': 3600,
                    'user_id': 'u', 'application_id': 'a',
                    'domain_id': 'd', 'user_name': 'n'})
            return httpx.Response(200, json={
                'cell_host': 'cell.example',
                'center_cell_auth_code': 'c',
                'center_cell_session_id': 's'})

        def factory(timeout, *, proxy=None, lane=''):
            return httpx.AsyncClient(transport=httpx.MockTransport(handler))

        auth = {'access': _ACCESS, 'secret': _SECRET,
                'securityToken': _STS_TOKEN}
        with mock.patch.object(config, 'http_client', new=factory):
            session = _async_run(client.run_enterprise_login(auth))
        self.assertEqual(session['credential'], 'ENT')
        self.assertEqual(session['cellHost'], 'cell.example')

        def raise_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError('offline')

        def fail_factory(timeout, *, proxy=None, lane=''):
            return httpx.AsyncClient(
                transport=httpx.MockTransport(raise_handler))

        with mock.patch.object(config, 'http_client', new=fail_factory):
            with self.assertRaises(PlatformError) as caught:
                _async_run(client.run_enterprise_login(auth))
        self.assertEqual(caught.exception.message,
                         '网络连接失败，请检查网络后重试')

    def test_enterprise_subscription_headers_url_and_parse(self) -> None:
        session = {'credential': 'ENT', 'applicationId': 'app-1',
                   'iamUserId': 'u-1', 'cellHost': 'cell.example:8443'}
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen['url'] = str(request.url)
            seen['headers'] = {k.lower(): v for k, v in request.headers.items()}
            return httpx.Response(200, json={'result': {'model_infos': [{
                'model_api_url_base': 'https://m.example',
                'model_auth_info': {'model_app_key': 'k',
                                    'model_app_secret': 's'}}]}})

        def factory(proxy, timeout):
            return httpx.Client(transport=httpx.MockTransport(handler))

        with mock.patch.object(client, '_sync_client', new=factory):
            out = client._fetch_enterprise_subscription_sync(
                session, timeout=5, proxy=None)
        self.assertTrue(seen['url'].startswith(
            'https://cell.example:8443/v1/appapi/control/subscription'))
        self.assertEqual(seen['headers']['authorization'],
                         'OfficeAceToken ENT')
        self.assertEqual(seen['headers']['x-application-id'], 'app-1')
        self.assertEqual(seen['headers']['x-user-id'], 'u-1')
        self.assertEqual(out['modelAppKey'], 'k')

        with mock.patch.dict('os.environ',
                             {'OFFICE_CLAW_RESOURCE_API_BASE_URL':
                              'https://resource.example/'}):
            self.assertEqual(
                client._enterprise_subscription_url(session),
                'https://resource.example/v1/appapi/control/subscription')


class RefreshDerivedTest(unittest.TestCase):
    def test_personal_refresh_derived_uses_bounded_permission_timeout(self) -> None:
        seen: dict = {}

        async def fake_v3(auth, *, proxy=None, timeout=None):
            seen['v3_timeout'] = timeout
            return {'access': 'v3a', 'secret': 'v3s', 'securityToken': 'v3t'}

        async def fake_permission(auth, *, proxy=None, timeout=None):
            seen['permission_timeout'] = timeout
            return {'modelAppKey': 'k', 'modelAppSecret': 's',
                    'maasBaseUrl': 'https://m.example', 'userName': 'alice'}

        auth = {'access': _ACCESS, 'secret': _SECRET,
                'securityToken': _STS_TOKEN, 'refreshToken': _REFRESH}
        with mock.patch.object(client, 'fetch_iam_v3', new=fake_v3), \
                mock.patch.object(client, 'fetch_permission',
                                  new=fake_permission):
            patch = _async_run(client.refresh_derived(auth, timeout=30))
        self.assertEqual(seen['permission_timeout'],
                         C.MODEL_INFO_REFRESH_TIMEOUT)
        self.assertEqual(patch['credentialV3']['access'], 'v3a')
        self.assertEqual(patch['modelAppKey'], 'k')
        self.assertNotIn('userName', patch)

    def test_personal_refresh_derived_keeps_old_model_on_incomplete_info(self) -> None:
        async def fake_v3(auth, *, proxy=None, timeout=None):
            return None

        async def fake_permission(auth, *, proxy=None, timeout=None):
            return {'modelAppKey': 'k', 'modelAppSecret': '',
                    'maasBaseUrl': 'https://m.example'}

        auth = {'access': _ACCESS, 'secret': _SECRET,
                'securityToken': _STS_TOKEN}
        with mock.patch.object(client, 'fetch_iam_v3', new=fake_v3), \
                mock.patch.object(client, 'fetch_permission',
                                  new=fake_permission):
            patch = _async_run(client.refresh_derived(auth))
        self.assertEqual(patch, {})

    def test_enterprise_refresh_derived_skips_session_when_not_near_expiry(self) -> None:
        future = datetime.now(timezone.utc) + timedelta(days=10)
        session = {'credential': 'OLD', 'expiresAt':
                   future.strftime('%Y-%m-%dT%H:%M:%SZ'),
                   'cellHost': 'cell.example', 'domainId': 'dom-old',
                   'iamUserId': 'u-old', 'userName': 'old'}

        async def fake_v3(auth, *, proxy=None, timeout=None):
            return {'access': 'v3a', 'secret': 'v3s', 'securityToken': 'v3t'}

        async def boom(*args, **kwargs):
            raise AssertionError('会话未到期不该重新登录')

        auth = {'access': _ACCESS, 'secret': _SECRET,
                'securityToken': _STS_TOKEN, 'enterpriseSession': session}
        with mock.patch.object(client, 'fetch_iam_v3', new=fake_v3), \
                mock.patch.object(client, 'run_enterprise_login', new=boom), \
                mock.patch.object(client, 'fetch_enterprise_subscription',
                                  new=boom), \
                mock.patch.object(client, 'fetch_permission', new=boom):
            patch = _async_run(client.refresh_derived(auth))
        self.assertEqual(patch, {'credentialV3': {
            'access': 'v3a', 'secret': 'v3s', 'securityToken': 'v3t'}})

    def test_enterprise_refresh_derived_refreshes_near_expiry_session(self) -> None:
        soon = datetime.now(timezone.utc) + timedelta(hours=1)
        session = {'credential': 'OLD', 'expiresAt':
                   soon.strftime('%Y-%m-%dT%H:%M:%SZ'),
                   'cellHost': 'cell.example', 'domainId': 'dom-old'}
        refreshed = {'credential': 'NEW', 'expiresAt':
                     '2030-01-01T00:00:00Z', 'cellHost': 'cell2.example',
                     'domainId': 'dom-new', 'iamUserId': 'u-new',
                     'userName': 'alice'}

        async def fake_v3(auth, *, proxy=None, timeout=None):
            return None

        async def fake_enterprise(auth, *, proxy=None, timeout=None):
            return refreshed

        async def fake_subscription(session, *, proxy=None, timeout=None):
            return {'modelAppKey': 'k', 'modelAppSecret': 's',
                    'maasBaseUrl': 'https://m.example'}

        auth = {'access': _ACCESS, 'secret': _SECRET,
                'securityToken': _STS_TOKEN, 'enterpriseSession': session}
        with mock.patch.object(client, 'fetch_iam_v3', new=fake_v3), \
                mock.patch.object(client, 'run_enterprise_login',
                                  new=fake_enterprise), \
                mock.patch.object(client, 'fetch_enterprise_subscription',
                                  new=fake_subscription):
            patch = _async_run(client.refresh_derived(auth))
        self.assertNotIn('credentialV3', patch)
        self.assertEqual(patch['enterpriseSession']['credential'], 'NEW')
        self.assertEqual(patch['accountId'], 'dom-new')
        self.assertEqual(patch['principalId'], 'u-new')
        self.assertEqual(patch['userName'], 'alice')
        self.assertEqual(patch['modelAppKey'], 'k')

    def test_enterprise_refresh_derived_keeps_old_session_on_failure(self) -> None:
        session = {'credential': 'OLD', 'expiresAt': '',
                   'cellHost': 'cell.example'}

        async def fake_v3(auth, *, proxy=None, timeout=None):
            return None

        async def fail_enterprise(auth, *, proxy=None, timeout=None):
            raise PlatformError('nope', status=401,
                                code='oauth_enterprise_login_failed')

        async def boom(*args, **kwargs):
            raise AssertionError('企业登录失败后不该拉订阅')

        auth = {'access': _ACCESS, 'secret': _SECRET,
                'securityToken': _STS_TOKEN, 'enterpriseSession': session}
        with mock.patch.object(client, 'fetch_iam_v3', new=fake_v3), \
                mock.patch.object(client, 'run_enterprise_login',
                                  new=fail_enterprise), \
                mock.patch.object(client, 'fetch_enterprise_subscription',
                                  new=boom):
            patch = _async_run(client.refresh_derived(auth))
        self.assertEqual(patch, {})


class FinishLoginTest(unittest.TestCase):
    def test_personal_login_subscribes_when_model_info_incomplete(self) -> None:
        calls: list[str] = []

        def fake_exchange(*args, **kwargs):
            return {'access': 'a', 'secret': 's', 'securityToken': 't',
                    'refreshToken': 'r', 'loginContext': 'personal',
                    'clockOffsetMs': None}

        def fake_permission(auth, *, timeout, proxy):
            calls.append('permission')
            return {'modelAppKey': '', 'modelAppSecret': '',
                    'maasBaseUrl': '',
                    'accountId': 'acct-1', 'principalId': 'pid-1',
                    'principalUrn': 'iam::acct-1:user:alice',
                    'userName': 'alice'}

        def fake_subscribe(auth, *, timeout, proxy):
            calls.append('subscribe')
            return {'modelAppKey': 'k', 'modelAppSecret': 's',
                    'maasBaseUrl': 'https://m.example'}

        def fake_v3(auth, *, timeout, proxy):
            calls.append('v3')
            return {'access': 'v3a', 'secret': 'v3s',
                    'securityToken': 'v3t'}

        def fake_project(auth, v3, *, timeout, proxy):
            calls.append('project')
            return 'proj-1'

        with mock.patch.object(client, '_exchange_code_sync',
                               new=fake_exchange), \
                mock.patch.object(client, '_permission_sync',
                                  new=fake_permission), \
                mock.patch.object(client, '_subscribe_sync',
                                  new=fake_subscribe), \
                mock.patch.object(client, 'fetch_iam_v3_sync',
                                  new=fake_v3), \
                mock.patch.object(client, 'resolve_project_id_sync',
                                  new=fake_project):
            out = client.finish_login_sync('code', 'v', dict(_JWK))
        self.assertEqual(calls, ['permission', 'subscribe', 'v3', 'project'])
        self.assertEqual(out['accountId'], 'acct-1')
        self.assertEqual(out['userName'], 'alice')
        self.assertEqual(out['modelAppKey'], 'k')
        self.assertEqual(out['projectId'], 'proj-1')
        self.assertEqual(out['credentialV3']['access'], 'v3a')
        self.assertEqual(out['loginContext'], 'personal')

    def test_enterprise_login_skips_personal_permission(self) -> None:
        session = {'credential': 'ENT', 'domainId': 'dom-1',
                   'iamUserId': 'u-1', 'userName': 'alice',
                   'expiresAt': '2030-01-01T00:00:00Z',
                   'cellHost': 'cell.example'}

        with mock.patch.object(client, '_exchange_code_sync',
                               new=lambda *a, **k: {
                                   'access': 'a', 'secret': 's',
                                   'securityToken': 't',
                                   'loginContext': 'enterprise',
                                   'clockOffsetMs': None}), \
                mock.patch.object(client, '_enterprise_login_sync',
                                  new=lambda auth, **k: session), \
                mock.patch.object(client, '_fetch_enterprise_subscription_sync',
                                  new=lambda s, **k: {
                                      'modelAppKey': 'k',
                                      'modelAppSecret': 's',
                                      'maasBaseUrl': 'https://m.example'}), \
                mock.patch.object(client, '_permission_sync',
                                  new=lambda *a, **k: (_ for _ in ()).throw(
                                      AssertionError('不该走个人权限'))), \
                mock.patch.object(client, 'fetch_iam_v3_sync',
                                  new=lambda *a, **k: None), \
                mock.patch.object(client, 'resolve_project_id_sync',
                                  new=lambda *a, **k: ''):
            out = client.finish_login_sync(
                'code', 'v', dict(_JWK), login_context='enterprise')
        self.assertEqual(out['loginContext'], 'enterprise')
        self.assertEqual(out['enterpriseSession']['credential'], 'ENT')
        self.assertEqual(out['accountId'], 'dom-1')
        self.assertEqual(out['principalId'], 'u-1')
        self.assertEqual(out['userName'], 'alice')
        self.assertEqual(out['modelAppKey'], 'k')


class LoginModeTest(unittest.TestCase):
    def setUp(self) -> None:
        login._sessions.clear()
        self.addCleanup(login._sessions.clear)

    def test_start_enterprise_passes_login_context_and_keeps_for_run(self) -> None:
        captured: dict = {}
        started: list[tuple] = []

        def fake_start(**kwargs):
            captured.update(kwargs)
            return {'state': 'st-e', 'verifier': 'v-e',
                    'jwk': dict(_JWK), 'url': 'https://auth.example/e',
                    'clockOffsetMs': 65000, 'loginContext': 'enterprise'}

        class FakeThread:
            def __init__(self, target=None, args=(), **kwargs):
                started.append(args)

            def start(self):
                return None

        with mock.patch.object(client, 'start_login_sync', new=fake_start), \
                mock.patch.object(login.threading, 'Thread', new=FakeThread):
            out = login.start(mode='enterprise')
        self.assertEqual(captured.get('login_context'), 'enterprise')
        self.assertEqual(out['status'], 'pending')
        self.assertEqual(out['url'], 'https://auth.example/e')
        self.assertEqual(len(started), 1)
        session_id, begin = started[0]
        seen: dict = {}

        def fake_poll(state, **kw):
            return 'code-1'

        def fake_finish(code, verifier, jwk, **kwargs):
            seen.update(kwargs)
            return {'access': 'a', 'secret': 's',
                    'securityToken': 't', 'refreshToken': 'r'}

        with mock.patch.object(client, 'poll_login_sync', new=fake_poll), \
                mock.patch.object(client, 'finish_login_sync',
                                  new=fake_finish), \
                mock.patch.object(login, '_finish', new=lambda *a: None):
            login._run(session_id, begin)
        self.assertEqual(seen.get('login_context'), 'enterprise')
        self.assertEqual(seen.get('clock_offset_ms'), 65000)


class RegistrationTest(unittest.TestCase):
    def test_adapter_is_registered_with_expected_capabilities(self) -> None:
        adapter = registry.get('officeace')
        self.assertIsNotNone(adapter)
        self.assertEqual(adapter.name, 'officeace')
        self.assertEqual(adapter.label, 'OfficeAce')
        self.assertEqual(adapter.model_prefix, 'officeace/')
        self.assertTrue(adapter.supports_checkin)
        self.assertTrue(adapter.supports_web_login)
        self.assertTrue(adapter.supports_key_import)
        self.assertEqual(adapter.import_fields, ('key', 'token', 'ak', 'sk'))
        self.assertFalse(adapter.realm_aware)
        self.assertFalse(adapter.supports_cookie_import)
        self.assertEqual(adapter.homepage, C.HOMEPAGE)
        # 桌面端导入存在；网页登录没有回环回调，所以不声明 login_submit_callback。
        self.assertTrue(hasattr(adapter, 'import_from_desktop'))
        self.assertFalse(hasattr(adapter, 'login_submit_callback'))

    def test_route_model_resolves_prefix(self) -> None:
        self.assertEqual(registry.route_model('officeace/glm-5.3'),
                         ('officeace', 'glm-5.3', None))


if __name__ == '__main__':
    unittest.main()