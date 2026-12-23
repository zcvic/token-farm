"""OfficeAce 永久 AK/SK 直连：签名 oracle、用量、签到与适配器导入。"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from server import config
from server.platforms import registry
from server.platforms.base import PlatformError
from server.platforms.officeace import client, constants as C, signer, store

_AK = 'AKTEST'
_SK = 'SKTEST'
_DT = '20261101T000000Z'


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _hmac(key, data: str) -> str:
    if isinstance(key, str):
        key = key.encode('utf-8')
    return hmac.new(key, data.encode('utf-8'), hashlib.sha256).hexdigest()


def _oracle_sdk(host: str, path: str, method: str, body: str,
                extra: dict, dt: str) -> str:
    hv = {'host': host, 'x-sdk-date': dt, **extra}
    names = sorted(hv)
    ch = ''.join(f'{name}:{str(hv[name]).strip()}\n' for name in names)
    uri = path if path.endswith('/') else path + '/'
    cr = '\n'.join([method.upper(), uri, '', ch, ';'.join(names), _sha(body)])
    sts = '\n'.join(['SDK-HMAC-SHA256', dt, _sha(cr)])
    return (f'SDK-HMAC-SHA256 Access={_AK}, SignedHeaders={";".join(names)}, '
            f'Signature={_hmac(_SK, sts)}')


def _oracle_v11(host: str, path: str, method: str, body: str,
                content_type: str | None, dt: str) -> str:
    hv = {'host': host, 'x-sdk-date': dt}
    if content_type:
        hv['content-type'] = content_type
    names = sorted(hv)
    ch = ''.join(f'{name}:{str(hv[name]).strip()}\n' for name in names)
    uri = path if path.endswith('/') else path + '/'
    cr = '\n'.join([method.upper(), uri, '', ch, ';'.join(names), _sha(body)])
    scope = f'{dt[:8]}/cn-southwest-2/apic'
    sts = '\n'.join(['V11-HMAC-SHA256', dt, scope, _sha(cr)])
    step1 = hmac.new(_AK.encode(), _SK.encode(), hashlib.sha256).digest()
    seed = scope.encode() + b'\x01'
    signing_key = hmac.new(step1, seed, hashlib.sha256).digest()[:32].hex()
    sig = _hmac(signing_key, sts)
    return (f'V11-HMAC-SHA256 Credential={_AK}/{scope}, '
            f'SignedHeaders={";".join(names)}, Signature={sig}')


class AKSKSignerTest(unittest.TestCase):
    def test_sdk_sign_matches_oracle(self) -> None:
        url = ('https://agentarts.cn-southwest-2.myhuaweicloud.com'
               '/v1/claw/client-permission-validate')
        mine = signer.sdk_sign_aksk(
            'GET', url, b'', access_key=_AK, secret_key=_SK,
            headers={'x-subscription-type': 'v2'}, now=1793491200.0)
        # 2026-11-01T00:00:00Z
        self.assertEqual(mine['X-Sdk-Date'], _DT)
        oracle = _oracle_sdk(
            'agentarts.cn-southwest-2.myhuaweicloud.com',
            '/v1/claw/client-permission-validate', 'GET', '',
            {'x-subscription-type': 'v2'}, _DT)
        self.assertEqual(mine['Authorization'], oracle)
        self.assertIn('SignedHeaders=host;x-sdk-date;x-subscription-type',
                      mine['Authorization'])
        self.assertEqual(mine['x-subscription-type'], 'v2')

    def test_v11_get_and_post_match_oracle(self) -> None:
        host = 'modelgw-0004.officeace.cn-southwest-2.huaweicloud-agentarts.com'
        get_url = f'https://{host}/v1/subscription'
        get = signer.v11_sign_aksk(
            'GET', get_url, b'', access_key=_AK, secret_key=_SK,
            region='cn-southwest-2', service='apic', now=1793491200.0)
        self.assertEqual(
            get['Authorization'],
            _oracle_v11(host, '/v1/subscription', 'GET', '', None, _DT))
        self.assertNotIn('Content-Type', get)

        post_url = f'https://{host}/v1/subscription/bonus/claim'
        post = signer.v11_sign_aksk(
            'POST', post_url, b'', access_key=_AK, secret_key=_SK,
            region='cn-southwest-2', service='apic',
            content_type='application/json;charset=utf8',
            now=1793491200.0)
        self.assertEqual(
            post['Authorization'],
            _oracle_v11(host, '/v1/subscription/bonus/claim', 'POST', '',
                        'application/json;charset=utf8', _DT))
        self.assertEqual(post['Content-Type'],
                         'application/json;charset=utf8')
        other = signer.v11_sign_aksk(
            'POST', post_url, b'{}', access_key=_AK, secret_key=_SK,
            region='cn-southwest-2', service='apic',
            content_type='application/json;charset=utf8',
            now=1793491200.0)
        self.assertNotEqual(post['Authorization'], other['Authorization'])

    def test_v11_key_derivation_hex_string_quirk(self) -> None:
        url = 'https://gw.example/v1/subscription'
        mine = signer.v11_sign_aksk(
            'GET', url, b'', access_key=_AK, secret_key=_SK,
            region='cn-southwest-2', service='apic', now=1793491200.0)
        step1 = hmac.new(_AK.encode(), _SK.encode(), hashlib.sha256).digest()
        scope = '20261101/cn-southwest-2/apic'
        raw = hmac.new(step1, scope.encode() + b'\x01',
                       hashlib.sha256).digest()[:32]
        sts = '\n'.join([
            'V11-HMAC-SHA256', _DT, scope,
            _sha('\n'.join(['GET', '/v1/subscription/', '',
                            f'host:gw.example\nx-sdk-date:{_DT}\n',
                            'host;x-sdk-date', _sha('')]))])
        raw_sig = _hmac(raw, sts)
        self.assertNotIn(raw_sig, mine['Authorization'])


class AKSKUsageTest(unittest.TestCase):
    def test_usage_of_aggregate_and_expired(self) -> None:
        now = 1793491200000.0  # 2026-11-01T00:00:00Z
        sub = {
            'skus': [{
                'sku_name': '标准版', 'sku_code': 'officeace.standard',
                'expired_time': '2026-12-01T00:00:00Z',
                'quotas': [
                    {'sku_attr_code': 'officeace_points', 'sku_value': 10000,
                     'current_value': 2000,
                     'expired_time': '2026-12-01T00:00:00Z'},
                    {'sku_attr_code': 'officeace_points', 'sku_value': 500,
                     'current_value': 0,
                     'expired_time': '2026-10-01T00:00:00Z'},
                    {'sku_attr_code': 'other', 'sku_value': 999,
                     'current_value': 0},
                ],
            }],
            'bonus_skus': [{
                'activity_id': 'b1', 'points': 200, 'current_value': 50,
                'expired_time': '2026-11-02T00:00:00Z',
            }],
        }
        out = client.aksk_usage_of(sub, now)
        self.assertEqual(out['plan'], '标准版')
        gate = out['windows'][0]
        self.assertEqual(gate['name'], '积分总额')
        self.assertEqual(gate['limit'], 10200)
        self.assertEqual(gate['amount'], 2050)
        self.assertEqual(gate['runsOut'], 150)
        self.assertTrue(gate['runsOutAt'].startswith('2026-11-02T00:00:00'))
        details = out['windows'][1:]
        self.assertEqual(len(details), 3)
        self.assertTrue(all(d.get('aside') is True for d in details))
        self.assertEqual(details[0]['name'], '标准版 · 剩 8000')
        self.assertEqual(details[0]['used'], 20)
        self.assertEqual(details[0]['resetsAt'], '2026-12-01T00:00:00.000Z')
        self.assertEqual(details[1]['display'], '剩 0 / 500（已过期）')
        self.assertNotIn('amount', details[1])
        self.assertEqual(details[2]['name'], '活动奖励 · 剩 150')
        self.assertTrue(out['until'].startswith('2026-12-01'))

    def test_usage_of_trial_has_no_expiry(self) -> None:
        now = 1793491200000.0
        sub = {
            'skus': [{
                'sku_name': '体验版', 'sku_code': 'officeace.trial',
                'quotas': [{'sku_attr_code': 'officeace_points',
                            'sku_value': 500, 'current_value': 100}],
            }],
            'bonus_skus': [],
        }
        out = client.aksk_usage_of(sub, now)
        self.assertEqual(len(out['windows']), 2)
        self.assertEqual(out['windows'][0]['limit'], 500)
        self.assertNotIn('runsOutAt', out['windows'][0])
        self.assertNotIn('resetsAt', out['windows'][1])
        self.assertNotIn('until', out)

    def test_usage_of_daily_bonus_scheme(self) -> None:
        now = 1794132000000.0  # 2026-11-08T10:00:00Z
        daily = {
            'activity_id': 'bonus-daily-checkin-2026',
            'activity_name': '每日签到有礼',
            'cbc_resource_id': 'bonus:bonus-daily-checkin-2026:20261108000114:daily',
            'points': '100', 'current_value': '50',
            'expired_time': '2026-11-08T15:59:59.000Z',
        }
        newcomer = {
            'activity_id': 'bonus-new-user-2026',
            'activity_name': '新用户专属福利',
            'cbc_resource_id': 'bonus:bonus-new-user-2026:20261016111429:once',
            'points': '4000', 'current_value': '3800',
            'expired_time': '2026-11-16T03:14:29.530Z',
        }
        trial = {
            'sku_name': '个人体验版',
            'sku_code': 'officeace.personal.package.trial',
            'expired_time': '2026-11-16T11:14:37.044Z',
            'quotas': [{'sku_attr_code': 'officeace_points',
                        'sku_value': '500', 'current_value': '500',
                        'expired_time': '2026-11-16T11:14:37.044Z'}],
        }
        out = client.aksk_usage_of(
            {'skus': [trial], 'bonus_skus': [newcomer, daily]}, now)
        main = out['windows'][0]
        self.assertEqual(main['name'], '每日积分')
        self.assertEqual(main['limit'], 100)
        self.assertEqual(main['amount'], 0)
        self.assertEqual(main['display'], '剩 250（日限 100）')
        self.assertTrue(main['resetsAt'].startswith('2026-11-08T15:59:59'))
        self.assertEqual(len(out['windows']), 4)
        self.assertTrue(all(w.get('aside') is True
                            for w in out['windows'][1:]))

    def test_checkin_helpers(self) -> None:
        self.assertTrue(client.aksk_is_daily_bonus(
            {'activity_id': 'bonus-daily-checkin-2027'}))
        self.assertTrue(client.aksk_is_daily_bonus(
            {'cbc_resource_id': 'bonus:x:20261108:daily'}))
        self.assertFalse(client.aksk_is_daily_bonus(
            {'activity_id': 'bonus-new-user-2026'}))
        before = {'bonus_skus': [{'activity_id': 'a', 'points': 100,
                                  'current_value': 0}]}
        after = {'bonus_skus': [{'activity_id': 'a', 'points': 100,
                                 'current_value': 0},
                                {'activity_id': 'b', 'points': 60,
                                 'current_value': 0}]}
        self.assertEqual(client.aksk_gained_between(before, after), 60)
        self.assertEqual(client.aksk_vendor_error({'error_code': 'E1'}),
                         'E1')
        self.assertEqual(client.aksk_vendor_error({'code': '7', 'message': 'x'}),
                         '7: x')

    def test_aksk_checkin_outcomes(self) -> None:
        auth = {'ak': _AK, 'sk': _SK}
        ok_read = {'status': 200, 'ok': True, 'text': '{}',
                   'json': {'bonus_skus': [
                       {'activity_id': 'a', 'points': 100,
                        'current_value': 0}]}}
        after = {'status': 200, 'ok': True, 'text': '{}',
                 'json': {'bonus_skus': [
                     {'activity_id': 'a', 'points': 100,
                      'current_value': 0},
                     {'activity_id': 'b', 'points': 60,
                      'current_value': 0}]}}
        claim = {'status': 200, 'ok': True, 'text': '{}', 'json': {}}

        async def fake_sub(*a, **kw):
            return ok_read

        async def fake_after(*a, **kw):
            return after

        async def fake_claim(*a, **kw):
            return claim

        with mock.patch.object(client, 'aksk_subscription',
                               side_effect=[ok_read, after]), \
                mock.patch.object(client, 'aksk_bonus_claim',
                                  new=fake_claim):
            out = asyncio.run(client.aksk_checkin(auth))
        self.assertEqual(out['outcome'], 'claimed')
        self.assertEqual(out['credit'], 60)

        async def denied(*a, **kw):
            return {'status': 401, 'ok': False, 'text': '', 'json': None}

        with mock.patch.object(client, 'aksk_subscription', new=denied):
            out = asyncio.run(client.aksk_checkin(auth))
        self.assertEqual(out['outcome'], 'failed')
        self.assertIn('订阅被拒绝', out['message'])


class AKSKChatTest(unittest.TestCase):
    def test_fit_body(self) -> None:
        fit = client.aksk_fit_body({
            'model': 'deepseek-v4-pro', 'messages': [], 'max_tokens': 100,
            'temperature': 5, 'top_p': 2, 'stream': False})
        body = json.loads(fit['body'])
        self.assertTrue(body['stream'])
        self.assertEqual(body['stream_options'], {'include_usage': True})
        self.assertEqual(body['max_tokens'], 1124)
        self.assertEqual(body['temperature'], 2)
        self.assertEqual(body['top_p'], 1)
        self.assertFalse(fit['wanted'])
        glm = client.aksk_fit_body({
            'model': 'glm-5.3', 'messages': [], 'thinking': True,
            'reasoning_effort': 'high', 'max_tokens': 8})
        gb = json.loads(glm['body'])
        self.assertNotIn('thinking', gb)
        self.assertNotIn('reasoning_effort', gb)
        self.assertEqual(gb['max_tokens'], 8)

    def test_aggregate_sse(self) -> None:
        sse = '\n'.join([
            'data: {"id":"x","created":1,"model":"m","choices":[{"delta":{"content":"你好"}}]}',
            'data: {"id":"x","choices":[{"delta":{"reasoning_content":"思考"}}]}',
            'data: {"id":"x","choices":[{"delta":{"content":"世界"},"finish_reason":"stop"}],"usage":{"prompt_tokens":2,"completion_tokens":4,"total_tokens":6}}',
            'data: [DONE]',
        ])
        out = client._aksk_aggregate_sse(sse, 'fallback')
        self.assertEqual(out['object'], 'chat.completion')
        self.assertEqual(out['choices'][0]['message']['content'], '你好世界')
        self.assertEqual(out['choices'][0]['message']['reasoning_content'],
                         '思考')
        self.assertEqual(out['usage']['total_tokens'], 6)

    def test_exhausted_error_explained(self) -> None:
        err = client._aksk_http_error(
            400, '{"error":{"message":"insufficient points"}}')
        self.assertEqual(err.status, 402)
        self.assertEqual(err.code, 'credits_exhausted')
        self.assertIn(C.AKSK_EXHAUSTED_HINT, err.message)
        plain = client._aksk_http_error(
            400, '{"error":{"message":"bad request"}}')
        self.assertEqual(plain.status, 400)
        self.assertIn('bad request', plain.message)


class AKSKAdapterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(config, 'DATA_DIR',
                                       Path(self.tmp.name))
        self.patch.start()
        self.adapter = registry.get('officeace')

    def tearDown(self) -> None:
        self.patch.stop()
        self.tmp.cleanup()

    def test_import_aksk_uses_cpv_and_public_hides_secrets(self) -> None:
        info = {
            'accountId': 'acct-1',
            'appKey': 'app-key-123',
            'appSecret': 'app-secret-456',
            'baseUrl': 'https://gw.example/v2',
        }
        with mock.patch.object(client, 'fetch_permission_aksk_sync',
                               return_value=info) as cpv:
            out = self.adapter.import_account({'ak': _AK, 'sk': _SK})
        cpv.assert_called_once()
        self.assertEqual(out['has_aksk'], True)
        self.assertEqual(out['has_maas'], True)
        self.assertEqual(out['can_subscribe'], True)
        self.assertNotIn('sk', out)
        self.assertNotIn(_SK, json.dumps(out, ensure_ascii=False))
        raw = store.read_account(out['uid'])
        self.assertEqual(raw['ak'], _AK)
        self.assertEqual(raw['sk'], _SK)
        self.assertEqual(raw['modelAppKey'], 'app-key-123')
        self.assertEqual(raw['modelAppSecret'], 'app-secret-456')
        self.assertEqual(raw['maasBaseUrl'], 'https://gw.example/v2')
        self.assertEqual(raw['authMode'], 'aksk')

    def test_import_aksk_requires_both(self) -> None:
        with self.assertRaises(PlatformError) as ctx:
            self.adapter.import_account({'ak': _AK})
        self.assertEqual(ctx.exception.message, 'AK 和 SK 都不能为空')

    def test_import_aksk_rejects_missing_gateway(self) -> None:
        with mock.patch.object(client, 'fetch_permission_aksk_sync',
                               return_value={'appKey': '', 'baseUrl': ''}):
            with self.assertRaises(PlatformError) as ctx:
                self.adapter.import_account({'ak': _AK, 'sk': _SK})
        self.assertIn('没有可用的模型网关', ctx.exception.message)

    def test_find_existing_aksk_dedupes(self) -> None:
        info = {'accountId': '', 'appKey': 'k', 'appSecret': 's',
                'baseUrl': 'https://gw.example/v2'}
        with mock.patch.object(client, 'fetch_permission_aksk_sync',
                               return_value=info):
            first = self.adapter.import_account({'ak': _AK, 'sk': _SK})
        found = self.adapter.find_existing_account({'ak': _AK, 'sk': _SK})
        self.assertIsNotNone(found)
        self.assertEqual(found['uid'], first['uid'])

    def test_credits_uses_aksk_usage(self) -> None:
        info = {'accountId': '', 'appKey': 'k', 'appSecret': 's',
                'baseUrl': 'https://gw.example/v2'}
        with mock.patch.object(client, 'fetch_permission_aksk_sync',
                               return_value=info):
            account = self.adapter.import_account({'ak': _AK, 'sk': _SK})
        usage = {
            'plan': '标准版',
            'windows': [
                {'name': '积分总额', 'used': 20.0, 'amount': 2000.0,
                 'limit': 10000.0, 'unit': 'credits',
                 'runsOutAt': '2026-11-02T00:00:00.000Z',
                 'runsOut': 150.0},
                {'name': '标准版 · 剩 8000', 'unit': 'credits',
                 'aside': True, 'amount': 2000.0, 'limit': 10000.0,
                 'used': 20, 'resetsAt': '2026-12-01T00:00:00.000Z'},
            ],
            'signIn': 'kept',
        }

        async def fake_usage(*a, **kw):
            return usage

        with mock.patch.object(client, 'aksk_usage', new=fake_usage):
            out = asyncio.run(self.adapter.credits(account['uid']))
        self.assertEqual(out['remain'], 8000.0)
        self.assertEqual(out['limit'], 10000.0)
        self.assertEqual(out['used'], 2000.0)
        self.assertEqual(out['plan_name'], '标准版')
        self.assertTrue(out['expires'])

    def test_checkin_uses_aksk_outcome(self) -> None:
        info = {'accountId': '', 'appKey': 'k', 'appSecret': 's',
                'baseUrl': 'https://gw.example/v2'}
        with mock.patch.object(client, 'fetch_permission_aksk_sync',
                               return_value=info):
            account = self.adapter.import_account({'ak': _AK, 'sk': _SK})

        async def fake_checkin(*a, **kw):
            return {'outcome': 'claimed', 'credit': 12,
                    'message': '领取了 12 积分'}

        with mock.patch.object(client, 'aksk_checkin', new=fake_checkin):
            out = asyncio.run(self.adapter.checkin(account['uid']))
        self.assertTrue(out['ok'])
        self.assertTrue(out['checked_in'])
        self.assertEqual(out['earned_credit'], 12)


if __name__ == '__main__':
    unittest.main()
