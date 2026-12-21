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
from server.platforms.officeace import (catalog, client, constants as C, desktop,
                                        login, signer, store)
from server.platforms.officeace.adapter import OfficeAceAdapter

_APP_KEY = 'a' * 32
_APP_SECRET = 'b' * 32
_ACCESS = 'AKACCESSKEY0001'
_SECRET = 'c' * 32
_STS_TOKEN = 'sts-token-xyz'
_REFRESH = 'refresh-token-abcdef'
_JWK = {
    'kty': 'EC', 'crv': 'P-256',
    'x': 'iLDB6wl7xICOxF0d2ZQ1pnBTZV3sTXVXBCRzRnEJKX0',
    'y': 'Z1sT8QKkZWnYKcd0jMDCwL8xNhz2y3CwCrx6w1TY0Z0',
    'd': 'kPm3Ww7nHHkP8W2vN2v5n0Y6W1x3w6r9oP4y9d2s1a0',
}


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
            'glm-5.3-flash', 'deepseek-v4.1-flash', 'deepseek-v4-flash-0731',
            'glm-5.1', 'glm-5.2', 'glm-5.3', 'kimi-k3'])
        asked = C.DEFAULT_MODEL
        self.assertIn(asked, ids)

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


# ── 导入 / 适配器 ───────────────────────────────────────────
class AdapterImportTest(_AdapterCase):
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

        with mock.patch.object(client, 'refresh_sts', new=fake_refresh):
            auth = _async_run(self.adapter._platform_auth(
                store.read_account('oa_1')))
        self.assertEqual(auth['access'], 'AK-NEW')
        raw = store.read_account('oa_1')
        self.assertEqual(raw['refreshToken'], 'REFRESH-NEW')
        self.assertEqual(raw['securityToken'], 'STS-NEW')
        self.assertEqual(raw['stsExpiresAt'], 1893456000.0)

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

    def test_live_catalog_is_filtered_by_rate_table(self) -> None:
        self._seed()
        payload = {'object': 'list', 'data': [
            {'id': 'glm-5.3'}, {'id': 'glm-5.3-flash'},
            {'id': 'deepseek-v4.1-flash'}, {'id': 'wan2.1-video'},
            {'id': 'glm-4.6'}]}
        getter, rates = self._patch(payload, {
            'glm-5.3': 0.79, 'glm-5.3-flash': 0.08,
            'deepseek-v4.1-flash': 0.18})
        with getter, rates:
            rows = _async_run(client.fetch_models(self.adapter._auth(
                store.read_account('oa_1'))))
        self.assertEqual([r['id'] for r in rows],
                         ['glm-5.3', 'glm-5.3-flash', 'deepseek-v4.1-flash'])
        self.assertEqual(rows[0]['rate'], 0.79)
        self.assertEqual(rows[0]['name'], 'GLM-5.3 · x0.79')

    def test_missing_rate_table_falls_back_to_seed(self) -> None:
        self._seed()
        payload = {'data': [{'id': 'glm-5.3'}, {'id': 'wan2.1-video'}]}
        getter, rates = self._patch(
            payload, PlatformError('no sts', status=400, code='no_sts'))
        with getter, rates:
            rows = _async_run(client.fetch_models(self.adapter._auth(
                store.read_account('oa_1'))))
        self.assertEqual([r['id'] for r in rows], ['glm-5.3'])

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
        self.assertEqual(adapter.import_fields, ('key', 'token'))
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