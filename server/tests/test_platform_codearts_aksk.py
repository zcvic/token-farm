"""CodeArts 永久 AK/SK 直连：签名 oracle、用量、模型、导入与适配器分支。"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx

from server import config
from server.platforms.base import PlatformError
from server.platforms.codearts.adapter import CodeArtsAdapter
from server.platforms.codearts import catalog, client, constants as C, signer, store

_AK = 'AKTEST'
_SK = 'SKTEST'
_DT = '20261103T000000Z'


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _hmac(key: str, data: str) -> str:
    return hmac.new(key.encode('utf-8'), data.encode('utf-8'),
                    hashlib.sha256).hexdigest()


def _oracle_ca_sign(host: str, path: str, method: str, body: str,
                    extra: dict, dt: str) -> tuple[str, list[str]]:
    hv = {'host': host, 'x-sdk-date': dt, **extra}
    names = sorted(hv)
    lines = [f'{name}:{str(hv[name]).strip()}' for name in names]
    uri = path if path.endswith('/') else path + '/'
    payload = _sha(body)
    cr = '\n'.join([method.upper(), uri, '', '\n'.join(lines), '',
                    ';'.join(names), payload])
    sts = f'SDK-HMAC-SHA256\n{dt}\n{_sha(cr)}'
    auth = (f'SDK-HMAC-SHA256 Access={_AK}, SignedHeaders={";".join(names)}, '
            f'Signature={_hmac(_SK, sts)}')
    return auth, names


class CASignerTest(unittest.TestCase):
    def test_get_signs_host_date_content_hash_without_content_type(self) -> None:
        url = ('https://snap-access.cn-north-4.myhuaweicloud.com'
               '/snap-manager/v1/statistics/plugin')
        headers = signer.ca_sign('GET', url, _AK, _SK, now=1793664000.0)
        # 2026-11-03T00:00:00Z
        self.assertEqual(headers['X-Sdk-Date'], _DT)
        self.assertEqual(headers['x-sdk-content-sha256'], _sha(''))
        self.assertNotIn('content-type', headers)
        auth, _ = _oracle_ca_sign(
            'snap-access.cn-north-4.myhuaweicloud.com',
            '/snap-manager/v1/statistics/plugin', 'GET', '',
            {'x-sdk-content-sha256': _sha('')}, _DT)
        self.assertEqual(headers['Authorization'], auth)

    def test_post_adds_content_type_and_body_hash(self) -> None:
        url = ('https://snap-access.cn-north-4.myhuaweicloud.com'
               '/api/v2/chat/completions')
        body = json.dumps({'model': 'm', 'messages': []},
                          separators=(',', ':'))
        headers = signer.ca_sign('POST', url, _AK, _SK, body,
                                 now=1793664000.0)
        self.assertEqual(headers['content-type'], 'application/json')
        self.assertEqual(headers['x-sdk-content-sha256'], _sha(body))
        auth, names = _oracle_ca_sign(
            'snap-access.cn-north-4.myhuaweicloud.com',
            '/api/v2/chat/completions', 'POST', body,
            {'x-sdk-content-sha256': _sha(body),
             'content-type': 'application/json'}, _DT)
        self.assertEqual(headers['Authorization'], auth)
        self.assertEqual(names, ['content-type', 'host', 'x-sdk-content-sha256',
                                 'x-sdk-date'])

    def test_legacy_sign_is_unchanged(self) -> None:
        headers = signer.sign('GET', 'https://example.com/x',
                              {'X-Language': 'zh-cn'}, b'',
                              access_key='AK', secret_key='SK',
                              security_token='ST', now=1793664000.0)
        self.assertEqual(headers['X-Security-Token'], 'ST')
        self.assertIn('authorization', {k.lower() for k in headers})
        self.assertIn('X-Sdk-Content-Sha256', headers)


class CAUsageTest(unittest.TestCase):
    def test_token_package_is_display_only(self) -> None:
        sub = {
            'metrics': [
                {'name': 'usageDataChatMessages', 'value': -1,
                 'usage_token_num': 0, 'package_token_amount': 0,
                 'show': False},
                {'name': 'usageTokenChatMessages', 'value': 0,
                 'usage_token_num': 230069618,
                 'package_token_amount': 5000000, 'show': True},
            ],
            'start_date': '2026-10-09', 'end_date': '2026-11-10',
            'package': {'spec_code': 'codearts.agent.trial',
                        'package_name_cn': '体验版',
                        'is_token_package': True,
                        'is_credit_package': False},
        }
        out = client.ca_usage_of(
            sub, None, now=client.ca_vendor_date('2026-11-01'))
        self.assertEqual(out['plan'], '体验版')
        self.assertEqual(out['signIn'], 'kept')
        self.assertNotIn('error', out)
        self.assertEqual(len(out['windows']), 1)
        window = out['windows'][0]
        self.assertIs(window['aside'], True)
        self.assertEqual(window['name'], 'Token 用量（软限）')
        self.assertEqual(window['amount'], 230069618)
        self.assertEqual(window['limit'], 5000000)
        self.assertEqual(window['used'], 100)
        self.assertIn('2.3亿 / 500.0万 tokens', window['display'])
        self.assertEqual(window['resetsAt'], '2026-11-09T16:00:00.000Z')

    def test_credit_package_total_gate_and_batches(self) -> None:
        sub = {
            'metrics': [
                {'name': 'usageTotalPackageCredit',
                 'package_credit_amount': 30000,
                 'package_credit_remain': 20000,
                 'package_credit_expiring_amount': 0},
                {'name': 'usageBasicPackageCredit',
                 'package_credit_amount': 500,
                 'package_credit_remain': 0,
                 'package_credit_expiring_amount': 0},
            ],
            'end_date': '2026-11-30',
            'package': {'spec_code': 'codearts.agent.pro',
                        'package_name_cn': '专业版',
                        'is_credit_package': True,
                        'is_token_package': False},
        }
        now = client.ca_vendor_date('2026-11-01')
        batches = [
            {'metric': 'usageBasicPackageCredit', 'amount': 500, 'left': 0,
             'expiresAt': client.ca_vendor_date('2026-11-30T00:00:00Z')},
            {'metric': 'usageOnDemandPackageCredit', 'amount': 1000,
             'left': 1000,
             'expiresAt': client.ca_vendor_date('2026-11-15T00:00:00Z')},
        ]
        out = client.ca_usage_of(sub, batches, now=now)
        self.assertEqual(out['plan'], '专业版')
        total = next(w for w in out['windows'] if w['name'] == '总积分')
        self.assertNotIn('aside', total)
        self.assertEqual(total['limit'], 30000)
        self.assertEqual(total['amount'], 10000)
        self.assertAlmostEqual(total['used'], 10000 / 300, places=8)
        self.assertEqual(total['resetsAt'], '2026-11-30T00:00:00.000Z')
        self.assertEqual(total['runsOut'], 1000)
        self.assertEqual(total['runsOutAt'], '2026-11-15T00:00:00.000Z')
        basic = next(w for w in out['windows']
                     if w['name'] == '基础积分包')
        self.assertIs(basic['aside'], True)
        self.assertEqual(basic['used'], 100)
        self.assertEqual(out['windows'][0]['name'], '总积分')

    def test_no_metrics_reports_plan_only(self) -> None:
        out = client.ca_usage_of(
            {'package': {'package_name_cn': '体验版'}, 'metrics': []}, None)
        self.assertEqual(out['plan'], '体验版')
        self.assertNotIn('error', out)
        self.assertEqual(out['windows'], [])
        self.assertEqual(out['signIn'], 'kept')

    def test_code_error_and_empty(self) -> None:
        out = client.ca_usage_of({'code': 7, 'message': 'bad'})
        self.assertEqual(out['error'], 'CodeArts code 7: bad')
        self.assertEqual(client.ca_usage_of({'code': 0, 'data': {}})
                         ['windows'], [])

    def test_vendor_date_and_format(self) -> None:
        self.assertEqual(client.ca_format(9999), '9999')
        self.assertEqual(client.ca_format(10000), '1.0万')
        self.assertEqual(client.ca_format(123456789), '1.2亿')
        self.assertEqual(client.ca_format(float('nan')), '0')
        self.assertEqual(
            client.ca_iso(client.ca_vendor_date('2026-11-10')),
            '2026-11-09T16:00:00.000Z')


class CAModelAndToolTest(unittest.TestCase):
    def test_parse_builtin_filters_and_context(self) -> None:
        raw = [
            {'model_id': 'GLM-5.2', 'model_name': 'GLM-5.2', 'enable': True},
            {'model_id': 'kimi-k2.6-vl', 'model_name': 'Kimi-K2.6-VL',
             'enable': True},
            {'model_id': 'qwen3-max', 'model_name': 'Qwen3 Max',
             'enable': False},
            {'model_id': 'deepseek-v4-flash-0731',
             'model_name': 'DeepSeek V4 Flash 0731', 'enable': True},
        ]
        out = {m['id']: m for m in client.ca_parse_builtin(raw)}
        self.assertIn('GLM-5.2', out)
        self.assertEqual(out['GLM-5.2']['context_length'], 202752)
        self.assertNotIn('kimi-k2.6-vl', out)
        self.assertNotIn('qwen3-max', out)
        self.assertEqual(out['deepseek-v4-flash-0731']['name'],
                         'DeepSeek V4 Flash 0731')
        self.assertEqual(out['deepseek-v4-flash-0731']['context_length'],
                         1048576)
        static = {m['id']: m for m in client.ca_static_models()}
        self.assertIn('glm-5.3-flash', static)
        self.assertEqual(static['GLM-5.2']['context_length'], 202752)

    def test_fit_body_thinking_clamp_and_fold(self) -> None:
        parsed = {'model': 'GLM-5.2', 'messages': [],
                  'max_tokens': 70000, 'stream': False}
        fit = client.ca_fit_body(parsed)
        body = json.loads(fit['body'])
        self.assertEqual(body['thinking'], {'type': 'enabled'})
        self.assertEqual(body['max_tokens'], 65536)
        self.assertIs(body['stream'], True)
        self.assertIs(fit['fold'], True)
        self.assertIs(fit['injected'], True)
        keep = client.ca_fit_body({
            'model': 'm', 'messages': [], 'thinking': {'type': 'disabled'},
            'stream': True})
        self.assertIs(keep['injected'], False)
        self.assertIs(keep['fold'], False)
        self.assertEqual(
            json.loads(keep['body'])['thinking'], {'type': 'disabled'})
        self.assertIsNone(client.ca_fit_body({'model': 'm'}))

    def test_tool_name_shorten_and_restore(self) -> None:
        long_name = ('mcp__plugin_android-emulator_android-emulator__'
                     'android_discover_project')
        body = {'model': 'm', 'messages': [],
                'tools': [{'type': 'function',
                           'function': {'name': long_name, 'parameters': {}}}]}
        names = client.ca_shorten_tool_names(body)
        self.assertIsNotNone(names)
        cut = body['tools'][0]['function']['name']
        self.assertEqual(len(cut), 64)
        self.assertEqual(cut[:55], long_name[:55])
        self.assertEqual(names[cut], long_name)
        completion = {'choices': [{'message': {
            'tool_calls': [{'function': {'name': cut}}]}}]}
        client.ca_restore_tool_names(completion, names)
        self.assertEqual(
            completion['choices'][0]['message']['tool_calls'][0]['function']
            ['name'], long_name)
        body2 = {'model': 'm', 'messages': [],
                 'tools': [{'type': 'function',
                            'function': {'name': long_name}}]}
        client.ca_shorten_tool_names(body2)
        self.assertEqual(body2['tools'][0]['function']['name'], cut)

    def test_error_helpers(self) -> None:
        self.assertEqual(
            client.ca_error_code_of('{"error_code":"InferHub.X.429"}'),
            'InferHub.X.429')
        self.assertEqual(
            client.ca_error_message_of('{"error_msg":"rate \\"limited\\""}'),
            'rate "limited"')
        self.assertEqual(
            client.ca_embedded_error_status('InferHub.ModelArts.81111.429'),
            429)
        self.assertEqual(
            client.ca_embedded_error_status('InferHub.002002009.404'), 400)
        self.assertEqual(
            client.ca_embedded_error_status('InferHub.001001020.406'), 400)
        self.assertEqual(client.ca_embedded_error_status('X.500'), 502)
        self.assertTrue(client.ca_sse_has_content(
            'data: {"choices":[{"delta":{"content":"x"}}]}\n'))
        self.assertFalse(client.ca_sse_has_content(
            'data: {"choices":[{"delta":{}}]}\n'))
        self.assertEqual(client.ca_session_id_of(_AK),
                         hashlib.sha256(f'ca-session:{_AK}'.encode())
                         .hexdigest()[:32])


class _StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(config, 'DATA_DIR',
                                       Path(self.tmp.name))
        self.patch.start()
        catalog.reset_source_backoff()
        client.reset_ca_batches_cache()
        self.adapter = CodeArtsAdapter()

    def tearDown(self) -> None:
        self.patch.stop()
        self.tmp.cleanup()


class CAAdapterAKSKTest(_StoreCase):
    def test_import_aksk_and_dedupe_and_public(self) -> None:
        with mock.patch.object(client, 'verify_ca_aksk_sync',
                               return_value=None) as verify:
            out = self.adapter.import_account({'ak': _AK, 'sk': _SK})
        verify.assert_called_once()
        self.assertTrue(out['has_aksk'])
        self.assertTrue(out['has_token'])
        self.assertFalse(out['has_refresh_token'])
        self.assertEqual(out['auth_mode'], 'aksk')
        dumped = json.dumps(out, ensure_ascii=False)
        self.assertNotIn(_AK, dumped)
        self.assertNotIn(_SK, dumped)
        raw = store.read_account(out['uid'])
        self.assertEqual(raw['ak'], _AK)
        self.assertEqual(raw['sk'], _SK)
        self.assertEqual(raw['authMode'], 'aksk')
        self.assertEqual(raw['securityToken'], '')
        self.assertTrue(store.has_credentials(raw))
        found = self.adapter.find_existing_account({'ak': _AK, 'sk': _SK})
        self.assertIsNotNone(found)
        self.assertEqual(found['uid'], out['uid'])

    def test_import_aksk_requires_both_and_reports_failure(self) -> None:
        with self.assertRaises(PlatformError) as ctx:
            self.adapter.import_account({'ak': _AK})
        self.assertEqual(ctx.exception.message, 'AK 和 SK 都不能为空')
        with mock.patch.object(
                client, 'verify_ca_aksk_sync',
                side_effect=PlatformError('AK/SK 校验失败：HTTP 401',
                                          status=401, code='login_expired')):
            with self.assertRaises(PlatformError) as failed:
                self.adapter.import_account({'ak': _AK, 'sk': _SK})
        self.assertEqual(failed.exception.status, 401)
        self.assertEqual(store.list_accounts(), [])

    def test_import_reference_auth_shape(self) -> None:
        with mock.patch.object(client, 'verify_ca_aksk_sync',
                               return_value=None):
            out = self.adapter.import_account(
                {'key': _AK, 'metadata': {'sk': _SK}})
        self.assertTrue(out['has_aksk'])
        raw = store.read_account(out['uid'])
        self.assertEqual(raw['ak'], _AK)
        self.assertEqual(raw['sk'], _SK)

    def test_token_for_permanent_never_refreshes(self) -> None:
        with mock.patch.object(client, 'verify_ca_aksk_sync',
                               return_value=None):
            public = self.adapter.import_account({'ak': _AK, 'sk': _SK})
        account = store.read_account(public['uid'])
        cred = asyncio.run(self.adapter._token_for(account, proxy=None))
        self.assertTrue(cred.permanent)
        self.assertEqual(cred.access_key, _AK)
        self.assertEqual(cred.secret_key, _SK)
        self.assertEqual(cred.security_token, '')
        self.assertTrue(cred)

    def test_credits_uses_ca_usage(self) -> None:
        with mock.patch.object(client, 'verify_ca_aksk_sync',
                               return_value=None):
            public = self.adapter.import_account({'ak': _AK, 'sk': _SK})
        usage = {
            'plan': '专业版',
            'windows': [
                {'name': '总积分', 'used': 33.3, 'display': '10000 / 30000',
                 'amount': 10000, 'limit': 30000, 'unit': 'credits',
                 'resetsAt': '2026-11-30T00:00:00.000Z',
                 'runsOut': 1000,
                 'runsOutAt': '2026-11-15T00:00:00.000Z'},
                {'name': '基础积分包', 'used': 100, 'amount': 500,
                 'limit': 500, 'unit': 'credits', 'aside': True},
            ],
            'signIn': 'kept',
        }

        async def fake_usage(*args, **kwargs):
            return usage

        with mock.patch.object(client, 'ca_usage', new=fake_usage):
            out = asyncio.run(self.adapter.credits(public['uid']))
        self.assertEqual(out['remain'], 20000)
        self.assertEqual(out['limit'], 30000)
        self.assertEqual(out['used'], 10000)
        self.assertEqual(out['plan_name'], '专业版')
        self.assertTrue(out['expires'])
        self.assertEqual(out['expires'][0]['expire_at'],
                         int(client.ca_vendor_date('2026-11-15T00:00:00Z')
                             / 1000))

    def test_credits_surfaces_usage_error(self) -> None:
        with mock.patch.object(client, 'verify_ca_aksk_sync',
                               return_value=None):
            public = self.adapter.import_account({'ak': _AK, 'sk': _SK})

        async def fake_usage(*args, **kwargs):
            return {'error': '订阅被拒绝：HTTP 401（AK/SK 可能已失效）',
                    'windows': [], 'signIn': 'kept'}

        with mock.patch.object(client, 'ca_usage', new=fake_usage):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter.credits(public['uid']))
        self.assertEqual(ctx.exception.status, 401)
        self.assertIn('订阅被拒绝', ctx.exception.message)

    def test_usage_and_refresh_permanent(self) -> None:
        with mock.patch.object(client, 'verify_ca_aksk_sync',
                               return_value=None):
            public = self.adapter.import_account({'ak': _AK, 'sk': _SK})
        usage = {
            'plan': '体验版',
            'windows': [{'name': 'Token 用量（软限）', 'used': 20,
                         'amount': 1000, 'limit': 5000000,
                         'unit': 'tokens', 'aside': True}],
            'signIn': 'kept',
        }

        async def fake_usage(*args, **kwargs):
            return usage

        async def fake_verify(*args, **kwargs):
            return None

        with mock.patch.object(client, 'ca_usage', new=fake_usage), \
                mock.patch.object(client, 'verify_ca_aksk', new=fake_verify):
            snap = asyncio.run(self.adapter.usage(public['uid']))
            refreshed = asyncio.run(
                self.adapter.refresh_account(public['uid']))
        self.assertEqual(snap['session_usage']['total'], 5000000)
        self.assertEqual(snap['entitlement']['package_name'], '体验版')
        self.assertEqual(refreshed['auth_mode'], 'aksk')
        self.assertEqual(store.read_account(public['uid'])['loginState'],
                         '正常')

    def test_chat_thinking_rejection_retries_without_reinjecting(self) -> None:
        with mock.patch.object(client, 'verify_ca_aksk_sync',
                               return_value=None):
            public = self.adapter.import_account({'ak': _AK, 'sk': _SK})
        bodies: list[dict] = []

        async def fake_request(method, url, *, headers=None, body=None,
                               proxy=None, timeout=None, stream=False):
            payload = json.loads(body)
            bodies.append(payload)
            if len(bodies) == 1:
                return httpx.Response(
                    400, headers={'content-type': 'application/json'},
                    content=json.dumps({
                        'error_code': 'InferHub.001001017.400',
                        'error_msg': 'thinking parameter is not supported',
                    }).encode('utf-8'))
            sse = ('data: {"choices":[{"index":0,"delta":{"role":"assistant",'
                   '"content":"ok"}}]}\n'
                   'data: [DONE]\n')
            return httpx.Response(
                200, headers={'content-type': 'text/event-stream'},
                content=sse.encode('utf-8'))

        async def run():
            with mock.patch.object(client, '_request', new=fake_request), \
                    mock.patch.object(self.adapter._limiter, 'limit',
                                      return_value=0):
                chat = await self.adapter.chat(
                    'glm-5.3',
                    {'messages': [{'role': 'user', 'content': 'hi'}],
                     'stream': True})
                chunks = [chunk async for chunk in chat.stream]
                await chat.aclose()
                return chunks

        chunks = asyncio.run(run())
        self.assertEqual(len(bodies), 2)
        self.assertEqual(bodies[0].get('thinking', {}).get('type'),
                         'disabled')
        self.assertNotIn('thinking', bodies[1])
        text = ''.join(c['choices'][0]['delta'].get('content') or ''
                       for c in chunks)
        self.assertEqual(text, 'ok')

    def test_chat_401_and_403_do_not_expire_or_cool_account(self) -> None:
        with mock.patch.object(client, 'verify_ca_aksk_sync',
                               return_value=None):
            public = self.adapter.import_account({'ak': _AK, 'sk': _SK})
        uid = public['uid']

        async def denied(*args, **kwargs):
            raise PlatformError('AK/SK 无效', status=401,
                                code='auth_expired')

        with mock.patch.object(client, 'open_chat', new=denied), \
                mock.patch.object(self.adapter._limiter, 'limit',
                                  return_value=0):
            with self.assertRaises(PlatformError):
                asyncio.run(self.adapter.chat(
                    'GLM-5.2', {'messages': [
                        {'role': 'user', 'content': 'hi'}]}))
        account = store.read_account(uid)
        self.assertEqual(account.get('loginState'), '正常')
        self.assertFalse(store.is_cooling(account))

        async def refused(*args, **kwargs):
            raise PlatformError(
                '模型未开通：glm-5.3 不在此账号的可用模型清单',
                status=403, code='TM.000010051')

        with mock.patch.object(client, 'open_chat', new=refused), \
                mock.patch.object(self.adapter._limiter, 'limit',
                                  return_value=0):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter.chat(
                    'glm-5.3', {'messages': [
                        {'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(ctx.exception.status, 403)
        self.assertFalse(store.is_cooling(store.read_account(uid)))


class CAChatDirectTest(unittest.TestCase):
    def test_open_chat_permanent_signs_and_restores_session_headers(self) -> None:
        seen: dict = {}
        sse = '\n'.join([
            'data: {"choices":[{"index":0,"delta":{"role":"assistant",'
            '"content":"好"}}]}',
            'data: {"choices":[{"index":0,"delta":{"content":"!"},'
            '"finish_reason":"stop"}],"usage":{"prompt_tokens":1,'
            '"completion_tokens":1,"total_tokens":2}}',
            'data: [DONE]',
        ]) + '\n'

        async def fake_request(method, url, *, headers=None, body=None,
                               proxy=None, timeout=None, stream=False):
            seen['method'] = method
            seen['url'] = url
            seen['headers'] = headers
            seen['body'] = body
            return httpx.Response(
                200, headers={'content-type': 'text/event-stream'},
                content=sse.encode('utf-8'))

        cred = client.Credential(_AK, _SK, '', permanent=True)
        payload = {'model': 'GLM-5.2', 'stream': True,
                   'messages': [{'role': 'user', 'content': 'hi'}]}

        async def run():
            with mock.patch.object(client, '_request', new=fake_request):
                stream = await client.open_chat(cred, payload)
                return [event async for event in client.iter_events(stream)]

        events = asyncio.run(run())
        self.assertEqual(seen['url'], C.AKSK_CHAT_API_BASE
                         + '/chat/completions')
        headers = seen['headers']
        self.assertTrue(headers['Authorization'].startswith(
            'SDK-HMAC-SHA256 Access=AKTEST,'))
        self.assertEqual(headers['x-sdk-content-sha256'],
                         hashlib.sha256(seen['body']).hexdigest())
        session = hashlib.sha256(f'ca-session:{_AK}'.encode()).hexdigest()[:32]
        self.assertEqual(headers['x-ot-session-id'], session)
        self.assertEqual(headers['Chat-Id'], session)
        self.assertEqual(headers['x-ot-parent-session-id'], '')
        self.assertEqual(headers['lang'], 'en')
        body = json.loads(seen['body'])
        self.assertEqual(body['thinking'], {'type': 'enabled'})
        self.assertIs(body['stream'], True)
        data = client.aggregate(events, 'GLM-5.2')
        self.assertEqual(data['choices'][0]['message']['content'], '好!')
        self.assertEqual(data['usage']['total_tokens'], 2)

    def test_open_chat_permanent_403_and_embedded_error_mapping(self) -> None:
        cred = client.Credential(_AK, _SK, '', permanent=True)
        payload = {'model': 'glm-5.3', 'stream': True,
                   'messages': [{'role': 'user', 'content': 'hi'}]}

        async def fake_403(*args, **kwargs):
            return httpx.Response(
                403, headers={'content-type': 'application/json'},
                content=json.dumps({
                    'error_code': 'TM.000010051',
                    'error_msg': ('多模态功能或当前所选模型的使用权益已耗尽，'
                                  '可选择如下模型: [GLM-5.2, openpangu-2.0-pro]。'
                                  ' 可免费升级到积分套餐获取更多权益。'),
                }, ensure_ascii=False).encode('utf-8'))

        with mock.patch.object(client, '_request', new=fake_403):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(client.open_chat(cred, payload))
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(ctx.exception.code, 'TM.000010051')
        self.assertIn('模型未开通：glm-5.3', ctx.exception.message)
        self.assertIn('GLM-5.2', ctx.exception.message)
        for word in ('套餐', '余额', '额度', '用量', '上限'):
            self.assertNotIn(word, ctx.exception.message)

        async def fake_401(*args, **kwargs):
            return httpx.Response(401, content=b'{"error_code":"APIG.0301"}')

        with mock.patch.object(client, '_request', new=fake_401):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(client.open_chat(cred, payload))
        self.assertEqual(ctx.exception.status, 401)

        async def fake_embedded(*args, **kwargs):
            text = ('data: {"error_code":"InferHub.002002009.404",'
                    '"error_msg":"model is not registered"}\n\n')
            return httpx.Response(
                200, headers={'content-type': 'text/event-stream'},
                content=text.encode('utf-8'))

        with mock.patch.object(client, '_request', new=fake_embedded):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(client.open_chat(cred, payload))
        self.assertEqual(ctx.exception.status, 400)
        self.assertIn('model is not registered', ctx.exception.message)

    def test_snap_request_merges_unsigned_headers(self) -> None:
        seen: dict = {}

        async def fake_request(method, url, *, headers=None, body=None,
                               proxy=None, timeout=None, stream=False):
            seen['headers'] = headers
            seen['body'] = body
            return httpx.Response(
                200, headers={'content-type': 'application/json'},
                content=b'{"metrics": [], "package": {}}')

        with mock.patch.object(client, '_request', new=fake_request):
            result = asyncio.run(client.fetch_ca_statistics(_AK, _SK))
        self.assertTrue(result['ok'])
        headers = seen['headers']
        self.assertEqual(headers['Agent-Type'], 'PromptCenter')
        self.assertEqual(headers['X-Language'], 'zh-cn')
        self.assertIn('Authorization', headers)
        self.assertNotIn('content-type', headers)
        self.assertEqual(headers['x-sdk-content-sha256'],
                         hashlib.sha256(b'').hexdigest())

    def test_credit_batches_fetch_and_cache(self) -> None:
        calls: list[tuple[str, str, object]] = []

        async def fake_snap(method, url, ak, sk, payload=client._CA_UNSET,
                            **kwargs):
            calls.append((method, url, payload))
            if 'package/credit/page' in url:
                package_type = ('basic' if payload.get('packageTypes')
                                == ['basic', 'ondemand'] else 'bonus')
                if package_type == 'basic':
                    return {'status': 200, 'ok': True, 'json': {
                        'data': {'list': [
                            {'packageType': 'basic', 'creditAmount': 500,
                             'creditUsed': 100,
                             'expiredTime': '2026-11-30 15:59:59'}]}},
                        'text': ''}
                return {'status': 200, 'ok': True, 'json': {
                    'data': {'list': [
                        {'packageType': 'bonus', 'creditAmount': 1000,
                         'creditUsed': 0,
                         'expiredTime': '2026-12-01'}]}}, 'text': ''}
            if 'credit/overview' in url:
                return {'status': 200, 'ok': True, 'json': {
                    'data': {'items': [
                        {'campaignId': 9, 'totalClaimed': 300,
                         'totalConsumed': 0, 'totalExpired': 0}]}},
                    'text': ''}
            if 'credit/campaign/9' in url:
                return {'status': 200, 'ok': True, 'json': {
                    'data': {'benefits': [
                        {'claimedAmount': 300, 'consumedAmount': 50,
                         'expiredAmount': 0,
                         'expireAt': '2026-12-15T00:00:00Z'}]}},
                    'text': ''}
            return {'status': 404, 'ok': False, 'json': None, 'text': ''}

        async def run():
            with mock.patch.object(client, 'ca_snap_request',
                                   new=fake_snap):
                first = await client.ca_batches_of(_AK, _SK)
                count = len(calls)
                second = await client.ca_batches_of(_AK, _SK)
                return first, second, count, len(calls)

        first, second, count, after = asyncio.run(run())
        self.assertEqual(len(first), 3)
        self.assertEqual(first[0]['metric'], 'usageBasicPackageCredit')
        self.assertEqual(first[0]['left'], 400)
        self.assertEqual(first[2]['metric'], 'usageBonusPackageCredit')
        self.assertEqual(first[2]['left'], 250)
        self.assertEqual(after, count, '批次缓存 10 分钟内不再请求')
        self.assertEqual(second, first)


if __name__ == '__main__':
    unittest.main()
