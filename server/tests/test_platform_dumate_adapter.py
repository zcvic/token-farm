"""DuMate（百度搭子）平台：账号存储、模型目录、适配器策略。

全部离线：token / 对话 / 签到 / 积分 / 成长任务 / 抽奖 / 邀请码都替换成假客户端，
测的是「上游字段 → token-farm 形状」的翻译、选号 / 续期策略与任务编排。
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx

from server import config, db
from server.platforms.base import PlatformChat, PlatformError
from server.platforms import settings as runtime_settings
from server.platforms.dumate import (bodyfix, catalog, client, constants as C,
                                     desktop, login, store)
from server.platforms.dumate.adapter import DumateAdapter, _scan_sse

_COOKIE = 'BDUSS=abc123efg; BAIDUID=deadbeef; STOKEN=xyz'


class DumateStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)

    def test_derive_uid_is_stable_and_requires_bduss(self) -> None:
        first = store.derive_uid(_COOKIE)
        self.assertTrue(first.startswith('dm_'))
        self.assertEqual(first, store.derive_uid(_COOKIE))
        self.assertNotEqual(first, store.derive_uid('BDUSS=other; BAIDUID=x'))
        with self.assertRaises(ValueError):
            store.derive_uid('BAIDUID=x')

    def test_normalize_cookie_strips_prefix_and_newlines(self) -> None:
        raw = 'Cookie: BDUSS=a;\r\n BAIDUID=b\n;; STOKEN=c;'
        self.assertEqual(store.normalize_cookie(raw), 'BDUSS=a; BAIDUID=b; STOKEN=c')

    def test_cookie_quote_aware_parse_and_normalize(self) -> None:
        raw = ('BDUSS=abc; bce-user-info="x;y=z"; empty=; '
               "nick=O'Brien; raw=say \"hi\"")
        self.assertEqual(store.parse_cookie(raw), {
            'BDUSS': 'abc', 'bce-user-info': 'x;y=z', 'empty': '',
            'nick': "O'Brien", 'raw': 'say "hi"',
        })
        # 值中间的引号不算开引号：非值首引号不吞后面的分号。
        self.assertEqual(store.parse_cookie('a=say "hi;there"; b=2'),
                         {'a': 'say "hi', 'b': '2'})
        # 同名首份胜出。
        self.assertEqual(store.parse_cookie('BDUSS=first; BDUSS=second')['BDUSS'],
                         'first')
        # 归一化保留引号内分号，幂等，且不重排既有值的引号（BDUSS 原样）。
        normalized = store.normalize_cookie(
            'Cookie: BDUSS=abc==;\n bce-user-info="x;y" ; ; c=2; ')
        self.assertEqual(normalized,
                         'BDUSS=abc==; bce-user-info="x;y"; c=2')
        self.assertEqual(store.normalize_cookie(normalized), normalized)

    def test_public_account_hides_cookie(self) -> None:
        saved = store.save_account({
            'uid': 'dm_1', 'cookie': _COOKIE, 'nickname': '小明',
        })
        public = store.public_account(saved)
        dumped = json.dumps(public, ensure_ascii=False)
        self.assertNotIn('abc123efg', dumped)
        self.assertNotIn('deadbeef', dumped)
        self.assertTrue(public['has_token'])
        self.assertFalse(public['has_refresh_token'])
        self.assertEqual(public['cookie_summary']['has_bduss'], True)
        self.assertEqual(public['realm'], 'cn')

    def test_safe_id_rejects_traversal(self) -> None:
        for bad in ('../x', 'a/b', 'a\\b', '', 'x' * 200):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    store.safe_id(bad)

    def test_weight_and_cooling_mutations(self) -> None:
        store.save_account({'uid': 'dm_1', 'cookie': _COOKIE})
        store.set_weight('dm_1', 2.5)
        self.assertEqual(store.read_account('dm_1')['weight'], 2.5)
        store.set_cooling('dm_1', time.time() + 60, 'test')
        self.assertTrue(store.is_cooling(store.read_account('dm_1')))
        store.clear_cooling('dm_1')
        self.assertFalse(store.is_cooling(store.read_account('dm_1')))


class DumateCatalogTest(unittest.TestCase):
    def test_import_models_filters_and_keeps_metadata(self) -> None:
        config_json = {'provider': {'QianfanPersonalQuota': {'models': {
            'model-text': {'id': 'model-text',
                           'limit': {'context': 1000000, 'output': 384000},
                           'tool_call': True,
                           'thinking': {'mode': 'never'},
                           'modalities': {'input': ['text', 'image']}},
            'glm-5-old': {'id': 'model-text',
                          'limit': {'context': 1, 'output': 1}},
            'dm-auto-model/text.L0': {'id': 'dm-auto-model/text.L0',
                                      'limit': {'input': 1048576, 'output': 393216},
                                      'thinking': {'mode': 'switchable'}},
            'minimax-m4': {'id': 'minimax-m4',
                           'limit': {'context': 1000000, 'output': 128000},
                           'thinking': {'mode': 'always'}},
            'some-embedding': {'id': 'some-embedding',
                               'limit': {'context': 10, 'output': 10}},
            'model-ocr': {'id': 'model-ocr',
                          'limit': {'context': 10, 'output': 10}},
            'no-limit': {'id': 'no-limit'},
        }}}}
        models = catalog.import_models(config_json)
        ids = [m['id'] for m in models]
        # 别名指向真实条目 → 丢掉；embedding / model-ocr / 缺上限 → 丢掉
        self.assertEqual(ids, ['model-text', 'dm-auto-model/text.L0', 'minimax-m4'])
        first = models[0]
        self.assertEqual(first['context_length'], 1000000)
        self.assertEqual(first['max_tokens'], 384000)
        self.assertTrue(first['attachment'])
        self.assertFalse(first['reasoning'], 'thinking.mode=never 不算思考模型')
        self.assertEqual(models[1]['context_length'], 1048576)
        self.assertTrue(models[1]['reasoning'],
                        'thinking.mode=switchable 应标 reasoning')
        self.assertTrue(models[2]['reasoning'],
                        'thinking.mode=always 应标 reasoning')

    def test_import_models_rejects_wrong_shape(self) -> None:
        self.assertEqual(catalog.import_models({}), [])
        self.assertEqual(catalog.import_models({'provider': {}}), [])
        # 本机可能装了桌面端，`read_desktop_models()` 会真的读到文件；
        # 口径测试只关心「找不到配置时返回空」，所以显式屏蔽路径。
        with mock.patch.object(catalog, 'source_path', return_value=None):
            self.assertEqual(catalog.read_desktop_models(), [])

    def test_default_catalog_has_model_text(self) -> None:
        models = catalog.default_models()
        ids = {m['id'] for m in models}
        self.assertIn('model-text', ids)
        self.assertIn('qwen4-max', ids)
        self.assertTrue(all(m['type'] == 'chat' for m in models))

    def test_default_catalog_tracks_installed_app_models(self) -> None:
        """内置快照按 2026-12-28 客户端目录刷新（1.0.105.704，43 条 → 18 个对话模型）。"""
        ids = {m['id'] for m in catalog.default_models()}
        for model_id in ('dm-auto-model/mm.L0', 'dm-auto-model/text.L0',
                         'ernie-v55-flash-preview', 'kimi-k31', 'qwen4-max'):
            with self.subTest(model=model_id):
                self.assertIn(model_id, ids)
        # 旧目录的 gpt-* / BG-* / minimax-m4 / glm-53 / glm-54 已下线：
        # 留着只会让兜底列表多几个 404 的模型。
        for stale in ('gpt-5-6-sol', 'gpt-6-sol', 'gpt-6-astra', 'BG-5.6-S',
                      'BG-6-A', 'minimax-m4', 'glm-53', 'glm-54',
                      'deepseek-v4-pro'):
            with self.subTest(model=stale):
                self.assertNotIn(stale, ids)
        self.assertNotIn('glm-5', ids)
        self.assertNotIn('tmp1-model-text', ids,
                         '临时重复条目不应进内置目录')
        self.assertEqual(C.CATALOG_AS_OF, '2026-12-28')

    def test_default_catalog_marks_thinking_models(self) -> None:
        """客户端 `thinking.mode != never` 的模型在快照里都要标 reasoning。"""
        models = {m['id']: m for m in catalog.default_models()}
        for model_id in ('dm-auto-model/text.L1', 'dm-auto-model/text.L2',
                         'ernie-v55-flash-preview', 'kimi-k31',
                         'qwen38-flash', 'qwen4-max'):
            with self.subTest(model=model_id):
                self.assertTrue(models[model_id]['reasoning'])
        for model_id in ('model-text', 'qwen3.8-max'):
            with self.subTest(model=model_id):
                self.assertFalse(models[model_id]['reasoning'])

    def test_source_path_uses_env_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'opencode.json'
            path.write_text(json.dumps({'provider': {
                'QianfanPersonalQuota': {'models': {
                    'model-text': {'id': 'model-text',
                                   'limit': {'context': 10, 'output': 10}}}}}}),
                encoding='utf-8')
            with mock.patch.dict(os.environ,
                                 {'DUMATE_OPENCODE_CONFIG': str(path)}):
                self.assertEqual(catalog.source_path(), path)
                self.assertEqual(len(catalog.read_desktop_models()), 1)


class DumateWebFallbackTest(unittest.TestCase):
    """网页接口：生产主域网关层裸 403 → dumate.baidu.com 重试一次。"""

    def _run(self, handler, seen, *, method: str = 'GET',
             path: str = C.TASKS_PATH, body: dict | None = None):
        def record(request):
            seen.append(request)
            return handler(request)

        def factory(timeout, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(record))

        with mock.patch.object(config, 'http_client', new=factory):
            return asyncio.run(client._web_json(
                method, path, _COOKIE, body=body))

    def test_web_headers_carry_desktop_client_fingerprint(self) -> None:
        """网页接口同样带官方桌面客户端的 XHR / 版本 / 渠道 / 来源头。"""
        headers = client._web_headers(_COOKIE)
        self.assertEqual(headers['X-Requested-With'], 'XMLHttpRequest')
        self.assertEqual(headers['dumate-version'], C.APP_VERSION)
        self.assertEqual(headers['X-Dumate-Channel'], C.CLIENT_CHANNEL)
        self.assertEqual(headers['X-Dumate-Client-Type'], 'desktop')
        self.assertEqual(C.CLIENT_TYPE, 'desktop')

    def test_web_headers_add_csrf_token_and_device_id(self) -> None:
        cookie = _COOKIE + '; bce-user-info=csrf-123'
        headers = client._web_headers(cookie, device_id='1|windows.' + 'a' * 64)
        self.assertEqual(headers['csrftoken'], 'csrf-123')
        self.assertEqual(headers['X-Dumate-Device-Id'], '1|windows.' + 'a' * 64)
        self.assertNotIn('csrftoken', client._web_headers(_COOKIE),
                         '没有 bce-user-info 时不伪造 csrftoken')
        console = client._web_headers(cookie, C.CONSOLE_BASE)
        self.assertEqual(console['Referer'],
                         'https://console.bce.baidu.com/')
        self.assertEqual(console['Content-Type'], 'application/json')
        self.assertIn('DuMate/1.0.105', console['User-Agent'])

    def test_quota_and_tasks_follow_installed_10_0_105(self) -> None:
        self.assertEqual(C.APP_VERSION, '1.0.105')
        self.assertEqual(C.APP_BUILD, '704')
        self.assertIn('ignoreLoginBonus=true', C.QUOTA_QUERY)
        self.assertEqual(C.TASKS_QUERY, '?device=pc')
        seen: list[dict] = []

        async def fake_web(method, path, cookie, **kwargs):
            seen.append({'method': method, 'path': path, **kwargs})
            return {'code': 0, 'result': {'groups': [], 'tasks': []}}

        with mock.patch.object(client, '_web_json', new=fake_web):
            asyncio.run(client.tasks(_COOKIE))
        self.assertEqual(seen[0]['method'], 'POST')
        self.assertEqual(seen[0]['path'], C.TASKS_PATH)
        self.assertEqual(seen[0]['body']['device'], 'pc')
        self.assertEqual(seen[0]['body']['version'], C.APP_VERSION)
        self.assertEqual(seen[0]['body']['riskContext']['ver'], C.APP_VERSION)
        self.assertEqual(seen[0]['body']['riskContext']['app'], 'universe')
        self.assertEqual(seen[0]['body']['riskContext']['baiduid'], 'deadbeef')

    def test_redeem_invitation_uses_desktop_body(self) -> None:
        seen: dict = {}

        async def fake_web(method, path, cookie, **kwargs):
            seen.update({'method': method, 'path': path, **kwargs})
            return {'code': 0, 'result': {}}

        with mock.patch.object(client, '_web_json', new=fake_web):
            asyncio.run(client.redeem_invitation_code('cookie', 'CODE'))
        self.assertEqual(seen['body']['source'], 'pc')
        self.assertEqual(seen['body']['redeemActivity'], 'invite_bonus')
        self.assertEqual(seen['body']['timezone'], C.INVITATION_TIMEZONE)
        self.assertEqual(seen['body']['riskContext']['ver'], C.APP_VERSION)

    def test_console_auth_failure_is_login_expired(self) -> None:
        payload = {'success': False, 'message': {
            'global': '登录凭证已过期，请重新登录'}}
        self.assertTrue(client._expired(payload, 200))
        self.assertIn('登录凭证已过期', client._error_text(payload, 'x'))

    def test_official_cookie_prefers_console_host(self) -> None:
        """有 console 会话（bce-user-info）时优先走官方桌面端同款域名。"""
        seen: list[httpx.Request] = []
        cookie = _COOKIE + '; bce-user-info=csrf-123; bce-sessionid=sess-1'

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            self.assertEqual(request.headers['csrftoken'], 'csrf-123')
            return httpx.Response(200, json={'code': 0, 'result': {
                'remaining_draws': 1, 'prizes': [], 'my_prizes': [],
                'winning_records': []}})

        def factory(timeout, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(handler))

        with mock.patch.object(config, 'http_client', new=factory):
            out = asyncio.run(client.draw_status(cookie))
        self.assertEqual(out['remaining_draws'], 1)
        self.assertEqual([r.url.host for r in seen],
                         ['console.bce.baidu.com'])
        self.assertEqual(seen[0].headers['origin'],
                         'https://console.bce.baidu.com')

    def test_claim_login_bonus_sends_desktop_identity(self) -> None:
        """签到必须按桌面端身份发：web 来源会被 410105 拒掉。"""
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            if request.url.host == 'www.dumate.cn':
                return httpx.Response(403, json={'error': 'forbidden'})
            self.assertEqual(request.method, 'POST')
            self.assertEqual(request.url.path, C.LOGIN_BONUS_PATH)
            self.assertEqual(request.headers['X-Dumate-Client-Type'], 'desktop')
            self.assertEqual(request.headers['dumate-version'], C.APP_VERSION)
            body = json.loads(request.content)
            self.assertEqual(body['riskContext']['ver'], C.APP_VERSION)
            self.assertEqual(body['riskContext']['app'], 'universe')
            return httpx.Response(200, json={'code': 0, 'result': True})

        def factory(timeout, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(handler))

        with mock.patch.object(config, 'http_client', new=factory):
            payload = asyncio.run(client.claim_login_bonus(_COOKIE))
        self.assertTrue(payload['result'])
        self.assertEqual([r.url.host for r in seen],
                         ['www.dumate.cn', 'dumate.baidu.com'])

    def test_user_info_exposes_bce_identity(self) -> None:
        """`/user/info` 的 `bceAccountId` 要暴露给导入 / 探活层落盘。"""

        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.path, C.USER_INFO_PATH)
            return httpx.Response(200, json={
                'code': 0,
                'result': {
                    'bceAccountId': 'bce-real',
                    'userId': 'user-real',
                    'passportId': 'pass-real',
                    'displayName': '昵称',
                },
            })

        def factory(timeout, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(handler))

        with mock.patch.object(config, 'http_client', new=factory):
            info = asyncio.run(client.fetch_user_info(_COOKIE))
        self.assertEqual(info['bce_account_id'], 'bce-real')
        self.assertEqual(info['user_id'], 'user-real')
        self.assertEqual(info['passport_id'], 'pass-real')
        self.assertEqual(info['nickname'], '昵称')

    def test_bare_forbidden_retries_fallback_host(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == 'www.dumate.cn':
                return httpx.Response(403, json={'error': 'forbidden'})
            # 换域后 Referer / Origin 跟随实际候选域。
            self.assertEqual(request.headers['Referer'],
                             'https://dumate.baidu.com/app')
            self.assertEqual(request.headers['Origin'],
                             'https://dumate.baidu.com')
            return httpx.Response(200, json={'code': 0,
                                             'result': {'groups': []}})

        payload = self._run(handler, seen)
        self.assertEqual(payload['code'], 0)
        self.assertEqual([r.url.host for r in seen],
                         ['www.dumate.cn', 'dumate.baidu.com'])

    def test_business_403_is_not_retried(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(403, json={'code': 40301,
                                             'message': '没有权限'})

        with self.assertRaises(PlatformError) as caught:
            self._run(handler, seen)
        self.assertEqual(caught.exception.status, 403)
        self.assertEqual(len(seen), 1, '业务 403 不应换域重试')

    def test_post_body_survives_fallback(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == 'www.dumate.cn':
                return httpx.Response(403, json={'error': 'forbidden'})
            return httpx.Response(200, json={'code': 0, 'result': {}})

        body = {'task_id': 1, 'source': 'web'}
        payload = self._run(handler, seen, method='POST',
                            path=C.TASK_COMPLETE_PATH, body=body)
        self.assertEqual(payload['code'], 0)
        for request in seen:
            self.assertEqual(json.loads(request.content), body,
                             '换域后 POST body 必须保留')

    def test_empty_get_200_retries_fallback_host(self) -> None:
        """GET 200 + content-length:0 也算失败（issue #26），换域重试。"""
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == 'www.dumate.cn':
                return httpx.Response(200, content=b'')
            return httpx.Response(200, json={'code': 0,
                                             'result': {'totalPoints': 10}})

        payload = self._run(handler, seen, path=C.QUOTA_OVERVIEW_PATH)
        self.assertEqual(payload['result']['totalPoints'], 10)
        self.assertEqual([r.url.host for r in seen],
                         ['www.dumate.cn', 'dumate.baidu.com'])

    def test_empty_get_200_both_hosts_is_failure_not_zero(self) -> None:
        """两域都空 200 时报错，而不是静默返回 {} 让余额显示成 0。"""
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b'')

        with self.assertRaises(PlatformError) as caught:
            self._run(handler, seen, path=C.QUOTA_OVERVIEW_PATH)
        self.assertEqual(caught.exception.code, 'empty_upstream_response')
        self.assertEqual(len(seen), 2, '两个候选域都试过')

    def test_empty_post_200_is_not_retried(self) -> None:
        """POST 空 200 保持原语义：不换域重放副作用动作。"""
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b'')

        payload = self._run(handler, seen, method='POST',
                            path=C.TASK_COMPLETE_PATH, body={'task_id': 1})
        self.assertEqual(payload, {})
        self.assertEqual(len(seen), 1)


class DumateGatewayDumpTest(unittest.TestCase):
    """`WB_DUMATE_DUMP_DIR`：网关请求 / 响应落盘，且敏感头必须脱敏。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        patch = mock.patch.dict(
            os.environ, {'WB_DUMATE_DUMP_DIR': str(self.dir)})
        patch.start()
        self.addCleanup(patch.stop)

    def _factory(self, handler):
        def factory(timeout, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(handler))
        return factory

    def test_chat_dumps_request_and_response_with_redaction(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.headers['X-Dumate-Channel'],
                             C.CLIENT_CHANNEL)
            return httpx.Response(200, json={'choices': [], 'usage': {}})

        with mock.patch.object(config, 'http_client',
                               new=self._factory(handler)):
            asyncio.run(client.chat(
                'secret-token', {'model': 'model-text'}, timeout=5,
                account_id='bce-1', device_id='1|windows.x',
                session_id='ses_1'))

        files = sorted(p.name for p in self.dir.iterdir())
        self.assertEqual(len(files), 2, files)
        request = json.loads(next(self.dir.glob('request-*.json'))
                             .read_text(encoding='utf-8'))
        self.assertEqual(request['method'], 'POST')
        self.assertEqual(request['url'], C.GATEWAY_BASE + C.CHAT_PATH)
        self.assertEqual(request['body']['model'], 'model-text')
        self.assertEqual(request['headers']['X-Dumate-Session-Id'], 'ses_1')
        # 凭据不得明文落盘。
        self.assertNotIn('secret-token',
                         json.dumps(request, ensure_ascii=False))
        self.assertTrue(request['headers']['Authorization'].startswith(
            '<redacted'))
        response = json.loads(next(self.dir.glob('response-*.json'))
                              .read_text(encoding='utf-8'))
        self.assertEqual(response['status'], 200)

    def test_chat_sends_utf8_session_title(self) -> None:
        """中文标题必须原样按 UTF-8 发出去（httpx 的 str 头只能 ASCII）。"""
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={'choices': [], 'usage': {}})

        with mock.patch.object(config, 'http_client',
                               new=self._factory(handler)):
            asyncio.run(client.chat(
                'tok', {'model': 'model-text', 'messages': []}, timeout=5,
                account_id='bce-1', device_id='1|windows.x',
                session_id='ses_1', title='你好'))

        raw = dict(seen[0].headers.raw)
        self.assertEqual(raw[b'X-Dumate-Session-Title'],
                         '你好'.encode('utf-8'))
        dumped = json.loads(next(self.dir.glob('request-*.json'))
                            .read_text(encoding='utf-8'))
        self.assertEqual(dumped['headers']['X-Dumate-Session-Title'], '你好')

    def test_dump_disabled_writes_nothing(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('WB_DUMATE_DUMP_DIR', None)
            self.assertFalse(client._dump_dir())

    def test_dump_response_keeps_non_json_text(self) -> None:
        client._dump_response(502, 'upstream exploded')
        payload = json.loads(next(self.dir.glob('response-*.json'))
                             .read_text(encoding='utf-8'))
        self.assertEqual(payload, {'status': 502, 'body': 'upstream exploded'})


class DumateRetryAfterTest(unittest.TestCase):
    """429 的等待时间：标准头优先，其次网关 guard 的毫秒提示。"""

    @staticmethod
    def _error(headers: dict | None = None, payload: object = None):
        body = json.dumps(payload) if payload is not None else '{}'
        response = httpx.Response(429, headers=headers or {}, content=body)
        return client._chat_error(response, body)

    def test_reads_standard_retry_after_seconds(self) -> None:
        error = self._error({'Retry-After': '233'})
        self.assertEqual(error.status, 429)
        self.assertEqual(error.retry_after, 233)

    def test_reads_guard_retry_after_milliseconds(self) -> None:
        error = self._error({'guard-retry-after-ms': '3600000'},
                            {'error': {'code': 'user_rate_limit_exceeded'}})
        self.assertEqual(error.retry_after, 3600,
                         '1 小时的模型级限流不能按「无等待时间」丢掉')

    def test_reads_retry_after_ms_from_body(self) -> None:
        error = self._error(payload={'error': {'retry_after_ms': 300000}})
        self.assertEqual(error.retry_after, 300)

    def test_standard_header_wins_over_guard_hint(self) -> None:
        error = self._error({'Retry-After': '60',
                             'guard-retry-after-ms': '3600000'})
        self.assertEqual(error.retry_after, 60)

    def test_other_429_without_hint_keeps_none(self) -> None:
        error = self._error(payload={'error': {'code': 'rate_limited'}})
        self.assertIsNone(error.retry_after)


class DumateDesktopTest(unittest.TestCase):
    """本机客户端导入：解密、Cookie 选择与凭据落盘，全部离线。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.key = bytes(range(32))
        (self.base / '.cookie-key').write_bytes(self.key)
        device = self.base / 'qianfan_desk_xdg' / 'data' / 'sts' / 'device_id.json'
        device.parent.mkdir(parents=True)
        device.write_text(json.dumps({'device_id': '1|windows.test'}),
                          encoding='utf-8')
        self.env = mock.patch.dict(
            os.environ, {'DUMATE_USER_DATA_DIR': str(self.base)})
        self.env.start()
        self.addCleanup(self.env.stop)

    def _blob(self, cookies: list[dict], nonce: int = 1) -> str:
        plain = json.dumps(cookies, ensure_ascii=False).encode('utf-8')
        raw_nonce = bytes([nonce]) * 12
        cipher, tag = desktop.encrypt_gcm(self.key, raw_nonce, plain)
        return base64.b64encode(raw_nonce + tag + cipher).decode('ascii')

    def test_encrypt_decrypt_roundtrip_and_tag_check(self) -> None:
        nonce = b'0123456789ab'
        cipher, tag = desktop.encrypt_gcm(self.key, nonce, b'hello')
        self.assertEqual(
            desktop.decrypt_gcm(self.key, nonce, cipher, tag), b'hello')
        with self.assertRaises(ValueError):
            desktop.decrypt_gcm(self.key, nonce, cipher, b'\x00' * 16)

    def test_aes_gcm_matches_nist_vectors(self) -> None:
        """用 NIST 向量固定 AES-256-GCM：自写实现自洽不等于与客户端兼容。

        只做 encrypt/decrypt 往返的话，AES 轮函数或 GHASH 写错也能互相抵消。
        这里直接比对标准密文与认证标签。
        """
        # Test Case 14：全零 key / nonce，单块明文。
        key = bytes(32)
        nonce = bytes(12)
        cipher, tag = desktop.encrypt_gcm(key, nonce, bytes(16))
        self.assertEqual(cipher.hex(),
                         'cea7403d4d606b6e074ec5d3baf39d18')
        self.assertEqual(tag.hex(), 'd0d1c8a799996bf0265b98b5d48ab919')
        self.assertEqual(
            desktop.decrypt_gcm(key, nonce, cipher, tag), bytes(16))

        # Test Case 15：64 字节明文，覆盖多块 CTR 与 GHASH 长度域。
        key = bytes.fromhex(
            'feffe9928665731c6d6a8f9467308308'
            'feffe9928665731c6d6a8f9467308308')
        nonce = bytes.fromhex('cafebabefacedbaddecaf888')
        plain = bytes.fromhex(
            'd9313225f88406e5a55909c5aff5269a'
            '86a7a9531534f7da2e4c303d8a318a72'
            '1c3c0c95956809532fcf0e2449a6b525'
            'b16aedf5aa0de657ba637b391aafd255')
        cipher, tag = desktop.encrypt_gcm(key, nonce, plain)
        self.assertEqual(cipher.hex(),
                         '522dc1f099567d07f47f37a32a84427d'
                         '643a8cdcbfe5c0c97598a2bd2555d1aa'
                         '8cb08e48590dbb3da7b08b1056828838'
                         'c5f61e6393ba7a0abcc9f662898015ad')
        self.assertEqual(tag.hex(), 'b094dac5d93471bdec1a502270e3cc6c')
        self.assertEqual(desktop.decrypt_gcm(key, nonce, cipher, tag), plain)

    def test_cookie_header_prefers_specific_domain_and_filters(self) -> None:
        header = desktop.cookie_header([
            {'name': 'BDUSS', 'value': 'broad', 'domain': '.baidu.com'},
            {'name': 'BDUSS', 'value': 'specific',
             'domain': '.console.bce.baidu.com'},
            {'name': 'EVIL', 'value': 'x', 'domain': '.evil.com'},
            {'name': 'empty', 'value': '', 'domain': '.baidu.com'},
        ])
        self.assertIn('BDUSS=specific', header)
        self.assertNotIn('BDUSS=broad', header)
        self.assertNotIn('EVIL', header)
        self.assertNotIn('empty', header)

    def test_read_accounts_decrypts_active_and_history(self) -> None:
        active = self._blob([
            {'name': 'BDUSS', 'value': 'current', 'domain': '.baidu.com'},
            {'name': 'STOKEN', 'value': 'st', 'domain': '.baidu.com'},
        ], nonce=1)
        history = self._blob([
            {'name': 'BDUSS', 'value': 'old', 'domain': '.baidu.com'},
        ], nonce=2)
        (self.base / 'auth.json').write_text(json.dumps({
            'activeProfileId': 'p1',
            'cookies': active,
            'accountProfiles': [
                {'profileId': 'p1', 'displayName': '主号',
                 'bceAccountId': 'acct-1', 'encryptedCookies': active},
                {'profileId': 'p2', 'displayName': '旧号',
                 'bceAccountId': 'acct-2', 'encryptedCookies': history},
            ],
        }, ensure_ascii=False), encoding='utf-8')

        accounts = desktop.read_accounts()
        self.assertEqual(len(accounts), 2)
        self.assertEqual(accounts[0]['cookie'], 'BDUSS=current; STOKEN=st')
        self.assertEqual(accounts[0]['nickname'], '主号')
        self.assertEqual(accounts[0]['bceAccountId'], 'acct-1')
        self.assertEqual(accounts[0]['deviceId'], '1|windows.test')
        self.assertTrue(accounts[0]['desktopPath'].endswith('auth.json'))
        self.assertEqual(accounts[0]['uid'], store.derive_uid(
            accounts[0]['cookie']))
        self.assertIn('BDUSS=old', accounts[1]['cookie'])

    def test_import_from_desktop_persists_provenance(self) -> None:
        blob = self._blob([
            {'name': 'BDUSS', 'value': 'desktop-bduss', 'domain': '.baidu.com'},
        ])
        (self.base / 'auth.json').write_text(json.dumps({
            'cookies': blob,
            'accountProfiles': [{
                'profileId': 'p1', 'displayName': '桌面号',
                'bceAccountId': 'acct-desktop', 'encryptedCookies': blob,
            }],
            'activeProfileId': 'p1',
        }), encoding='utf-8')

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patch = mock.patch.object(config, 'DATA_DIR', Path(tmp.name))
        patch.start()
        self.addCleanup(patch.stop)
        adapter = DumateAdapter()

        out = adapter.import_from_desktop()

        self.assertEqual(out['platform'], 'dumate')
        self.assertEqual(len(out['imported']), 1, out)
        uid = out['imported'][0]['uid']
        saved = store.read_account(uid)
        self.assertEqual(saved['cookie'], 'BDUSS=desktop-bduss')
        self.assertEqual(saved['source'], 'desktop')
        self.assertEqual(saved['bceAccountId'], 'acct-desktop')
        self.assertEqual(saved['deviceId'], '1|windows.test')
        self.assertEqual(out['failed'], [])

    def _file(self, name: str, raw: bytes) -> dict:
        return {'name': name, 'data': base64.b64encode(raw).decode('ascii')}

    def _upload_files(self, blob: str, keys: list[bytes]) -> list[dict]:
        auth = json.dumps({
            'activeProfileId': 'p1',
            'cookies': blob,
            'accountProfiles': [{
                'profileId': 'p1', 'displayName': '上传号',
                'bceAccountId': 'acct-up', 'encryptedCookies': blob,
            }],
        }, ensure_ascii=False).encode('utf-8')
        files = [self._file('auth.json', auth)]
        files.extend(self._file('.cookie-key', key) for key in keys)
        files.append(self._file('device_id.json',
                                json.dumps({'device_id': '1|upload'}).encode()))
        return files

    def test_read_bundle_decrypts_uploaded_files(self) -> None:
        """客户端只发 auth.json / .cookie-key / device_id.json 的 base64。"""
        blob = self._blob([
            {'name': 'BDUSS', 'value': 'uploaded', 'domain': '.baidu.com'},
        ])
        accounts = desktop.read_bundle(self._upload_files(blob, [self.key]))
        self.assertEqual(len(accounts), 1)
        self.assertEqual(accounts[0]['cookie'], 'BDUSS=uploaded')
        self.assertEqual(accounts[0]['nickname'], '上传号')
        self.assertEqual(accounts[0]['deviceId'], '1|upload')
        # 路径属于用户电脑：不回到服务端，也不参与回写
        self.assertNotIn('desktopPath', accounts[0])

    def test_read_bundle_tries_every_uploaded_key(self) -> None:
        blob = self._blob([
            {'name': 'BDUSS', 'value': 'second-key', 'domain': '.baidu.com'},
        ])
        wrong = bytes([9]) * 32
        accounts = desktop.read_bundle(self._upload_files(blob, [wrong, self.key]))
        self.assertEqual(len(accounts), 1)
        self.assertEqual(accounts[0]['cookie'], 'BDUSS=second-key')

    def test_read_bundle_requires_the_cookie_key(self) -> None:
        blob = self._blob([
            {'name': 'BDUSS', 'value': 'x', 'domain': '.baidu.com'}])
        files = [item for item in self._upload_files(blob, [self.key])
                 if item['name'] != '.cookie-key']
        with self.assertRaises(ValueError):
            desktop.read_bundle(files)

    def test_local_import_spec_points_at_client_data_dir(self) -> None:
        entries = DumateAdapter.local_import_spec()
        names = {item['name'] for item in entries}
        self.assertEqual(names, {'auth.json', '.cookie-key', 'device_id.json'})
        for item in entries:
            self.assertEqual(item.get('env'), 'DUMATE_USER_DATA_DIR', item)
            self.assertTrue(item['path'].startswith('~/')
                            or item.get('subdir'), item)


class DumateAdapterTest(unittest.TestCase):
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
        self.adapter = DumateAdapter()

        # 账号缺 `bceAccountId` 时，对话 / 任务链路会先用网页 `/user/info`
        # 补一次身份。离线单测默认让它「拿不到身份」，避免真的访问 dumate.cn；
        # 需要验证补齐逻辑的用例再局部覆盖这个 mock。
        async def _no_identity(*_args, **_kwargs):
            return {'uid': '', 'nickname': '', 'bce_account_id': '',
                    'user_id': '', 'passport_id': '', 'raw': {}}

        self._user_info_patch = mock.patch.object(
            client, 'fetch_user_info', new=_no_identity)
        self._user_info_patch.start()
        self.addCleanup(self._user_info_patch.stop)

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db

    def _seed(self, **overrides) -> dict:
        uid = str(overrides.pop('uid', 'dm_1'))
        data = {'uid': uid, 'cookie': _COOKIE, 'nickname': 'n'}
        data.update(overrides)
        store.save_account(data)
        return data

    # ── 导入 ──────────────────────────────────────────────
    def test_import_account_derives_uid_and_hides_cookie(self) -> None:
        public = self.adapter.import_account({'cookie': _COOKIE})
        self.assertTrue(public['uid'].startswith('dm_'))
        self.assertTrue(public['has_token'])
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['cookie'], _COOKIE)
        self.assertEqual(public['cookie_summary']['has_bduss'], True)

    def test_import_account_accepts_nested_and_cookie_header(self) -> None:
        public = self.adapter.import_account(
            {'account': {'cookie': 'Cookie: BDUSS=abc123efg; BAIDUID=x'}})
        self.assertTrue(public['has_token'])
        self.assertEqual(store.read_account(public['uid'])['cookie'],
                         'BDUSS=abc123efg; BAIDUID=x')

    def test_import_requires_cookie(self) -> None:
        with self.assertRaises(PlatformError):
            self.adapter.import_account({'nickname': 'x'})

    def test_import_keeps_login_state_from_web_login(self) -> None:
        """扫码登录在探活失败时会带「待验证 + 原因」导入，不能被清掉。"""
        public = self.adapter.import_account({
            'cookie': 'BDUSS=abc123efg', 'source': 'web',
            'loginState': '待验证', 'lastRefreshError': '上游 502',
        })
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['source'], 'web')
        self.assertEqual(raw['loginState'], '待验证')
        self.assertEqual(raw['lastRefreshError'], '上游 502')
        self.assertEqual(public['login_state'], '待验证')

    def test_import_persists_gateway_identity_fields(self) -> None:
        """导入时带 `bceAccountId` / `userId` / `passportId` 就落盘（脱敏不回明文）。"""
        public = self.adapter.import_account({
            'cookie': _COOKIE,
            'bceAccountId': 'bce-1',
            'userId': 'user-1',
            'passportId': 'passport-1',
        })
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['bceAccountId'], 'bce-1')
        self.assertEqual(raw['userId'], 'user-1')
        self.assertEqual(raw['passportId'], 'passport-1')

    def test_refresh_account_persists_gateway_identity(self) -> None:
        """`/user/info` 探活要把真实 `bceAccountId` 补进账号文件。"""
        self._seed(uid='dm_refresh')

        async def fake_token(*_args, **_kwargs):
            return {'token': 't', 'expired_at': '2099-01-01T00:00:00Z'}

        async def fake_info(*_args, **_kwargs):
            return {'nickname': '新昵称', 'bce_account_id': 'bce-real',
                    'user_id': 'user-real', 'passport_id': 'pass-real',
                    'raw': {}}

        with mock.patch.object(client, 'fetch_token', new=fake_token), \
                mock.patch.object(client, 'fetch_user_info', new=fake_info):
            asyncio.run(self.adapter.refresh_account('dm_refresh'))

        raw = store.read_account('dm_refresh')
        self.assertEqual(raw['bceAccountId'], 'bce-real')
        self.assertEqual(raw['userId'], 'user-real')
        self.assertEqual(raw['passportId'], 'pass-real')
        self.assertEqual(raw['nickname'], '新昵称')

    def test_chat_backfills_missing_gateway_identity(self) -> None:
        """老账号没有 `bceAccountId`：出网前补一次，避免落到 `global` 匿名桶。"""
        self._seed(uid='dm_legacy')
        captured: dict = {}

        async def fake_token(*_args, **_kwargs):
            return {'token': 't', 'expired_at': '2099-01-01T00:00:00Z'}

        async def fake_info(*_args, **_kwargs):
            return {'bce_account_id': 'bce-real', 'user_id': 'user-real',
                    'raw': {'bceAccountId': 'bce-real'}}

        async def fake_chat(_token, _body, **kwargs):
            captured.update(kwargs)
            return {'choices': []}

        with mock.patch.object(client, 'fetch_token', new=fake_token), \
                mock.patch.object(client, 'fetch_user_info', new=fake_info), \
                mock.patch.object(client, 'chat', new=fake_chat):
            asyncio.run(self.adapter.chat('model-text', {
                'messages': [{'role': 'user', 'content': 'hi'}]}))

        self.assertEqual(captured['account_id'], 'bce-real')
        self.assertEqual(store.read_account('dm_legacy')['bceAccountId'],
                         'bce-real')

    # ── 模型目录 ──────────────────────────────────────────
    def test_list_models_adds_platform_prefix(self) -> None:
        models = asyncio.run(self.adapter.list_models())
        ids = {m['id'] for m in models}
        self.assertIn('dumate/model-text', ids)
        self.assertIn('dumate/qwen4-max', ids)
        self.assertTrue(all(m['realm'] == 'cn' for m in models))
        self.assertIn('dumate/model-text', self.adapter.cached_model_ids())

    def test_list_models_prefers_desktop_catalog(self) -> None:
        live = [{'id': 'only-desktop', 'name': 'only', 'context_length': 10,
                 'max_tokens': 10, 'modalities': ['text']}]
        with mock.patch.object(catalog, 'read_desktop_models', return_value=live):
            models = asyncio.run(self.adapter.list_models(refresh=True))
        self.assertEqual([m['model_name'] for m in models], ['only-desktop'])

    def test_refresh_prefers_cloud_catalog(self) -> None:
        """刷新时云端目录优先于桌面端（新模型先上线到网关）。"""
        self._seed(uid='dm_1')
        cloud = [{'id': 'cloud-only', 'limit': {'input': 1000, 'output': 500},
                  'modalities': {'input': ['text']}}]
        desktop = [{'id': 'only-desktop', 'name': 'only', 'context_length': 10,
                    'max_tokens': 10, 'modalities': ['text']}]

        async def fake_list_models(*_args, **_kwargs):
            return cloud

        async def fake_token(*_args, **_kwargs):
            return 'tok'

        with mock.patch.object(client, 'list_models', new=fake_list_models), \
                mock.patch.object(self.adapter, '_token_for', new=fake_token), \
                mock.patch.object(catalog, 'read_desktop_models',
                                  return_value=desktop):
            models = asyncio.run(self.adapter.list_models(refresh=True))

        self.assertEqual([m['model_name'] for m in models], ['cloud-only'])
        self.assertEqual(models[0]['context_window'], 1000)
        self.assertEqual(models[0]['max_tokens'], 500)
        # 写进缓存：下一次普通加载不必再打上游
        cached = self.adapter._cached_models()
        self.assertEqual([m['id'] for m in cached or []], ['cloud-only'])

    def test_cloud_failure_falls_back_to_desktop(self) -> None:
        """云端 5xx 不能让模型页报错，要安静降级到桌面端目录。"""
        self._seed(uid='dm_1')
        desktop = [{'id': 'only-desktop', 'name': 'only', 'context_length': 10,
                    'max_tokens': 10, 'modalities': ['text']}]

        async def boom(*_args, **_kwargs):
            raise PlatformError('HTTP 500', status=502, code='upstream_error')

        with mock.patch.object(client, 'list_models', new=boom), \
                mock.patch.object(catalog, 'read_desktop_models',
                                  return_value=desktop):
            models = asyncio.run(self.adapter.list_models(refresh=True))

        self.assertEqual([m['model_name'] for m in models], ['only-desktop'])

    def test_cloud_401_refreshes_token_once(self) -> None:
        """云端 401 = token 过期：强刷一次再拉，与对话同口径。"""
        self._seed(uid='dm_1')
        calls: list[str] = []

        async def fake_list_models(token, **_kwargs):
            calls.append(token)
            if token == 'old':
                raise PlatformError('expired', status=401, code='token_expired')
            return [{'id': 'cloud-only',
                     'limit': {'input': 1000, 'output': 500}}]

        async def fake_token(_account, **_kwargs):
            return 'old' if len(calls) == 0 else 'new'

        with mock.patch.object(client, 'list_models', new=fake_list_models), \
                mock.patch.object(self.adapter, '_token_for', new=fake_token):
            models = asyncio.run(self.adapter.list_models(refresh=True))

        self.assertEqual(calls, ['old', 'new'])
        self.assertEqual([m['model_name'] for m in models], ['cloud-only'])

    def test_cloud_import_shares_desktop_filter_rules(self) -> None:
        """云端条目走同一套过滤：非对话入口、缺上限、别名重复都要丢。"""
        items = [
            {'id': 'model-text', 'limit': {'input': 1000000, 'output': 384000},
             'modalities': {'input': ['text', 'image']},
             'thinking': {'mode': 'never'}},
            {'id': 'some-embedding', 'limit': {'input': 10, 'output': 10}},
            {'id': 'no-limit'},
            {'id': 'reasoner', 'limit': {'input': 128000, 'output': 64000},
             'thinking': {'mode': 'always'}},
        ]
        models = catalog.import_cloud_models(items)
        self.assertEqual([m['id'] for m in models], ['model-text', 'reasoner'])
        self.assertEqual(models[0]['context_length'], 1000000)
        self.assertEqual(models[0]['max_tokens'], 384000)
        self.assertTrue(models[0]['attachment'])
        self.assertFalse(models[0]['reasoning'])
        self.assertTrue(models[1]['reasoning'])
        # 形状不对不能炸：空表 / 非 list 一律空表
        self.assertEqual(catalog.import_cloud_models(None), [])
        self.assertEqual(catalog.import_cloud_models([{}, 'x']), [])

    def test_list_models_exposes_efforts_for_known_backend(self) -> None:
        models = {m['model_name']: m for m in asyncio.run(self.adapter.list_models())}
        self.assertEqual(models['model-text']['efforts'],
                         ['none', 'high', 'max'],
                         '`low` 归一成 `high`，对外不再单列')
        self.assertEqual(models['qwen4-max']['efforts'], [],
                         '非白名单后端不显示档位选择器')

    # ── 选号 ──────────────────────────────────────────────
    def test_candidates_skip_disabled_and_cooling(self) -> None:
        self._seed(uid='dm_1')
        self._seed(uid='dm_2', disabled=True)
        self._seed(uid='dm_3', coolingUntil=time.time() + 600)
        ids = [a['uid'] for a in self.adapter._candidates()]
        self.assertEqual(ids, ['dm_1'])

    def test_candidates_skip_checkin_only(self) -> None:
        self._seed(uid='dm_1')
        self._seed(uid='dm_2', checkinOnly=True)
        ids = [a['uid'] for a in self.adapter._candidates()]
        self.assertEqual(ids, ['dm_1'])

    def test_checkin_only_state_roundtrip(self) -> None:
        """仅签到与完全停用互斥：开一个必须清掉另一个。"""
        self._seed(uid='dm_1')
        only = store.set_checkin_only('dm_1', True)
        self.assertTrue(only['checkin_only'])
        self.assertFalse(only['disabled'])

        frozen = store.set_disabled('dm_1', True, '完全停用')
        self.assertTrue(frozen['disabled'])
        self.assertFalse(frozen['checkin_only'])

        only_again = store.set_checkin_only('dm_1', True)
        self.assertTrue(only_again['checkin_only'])
        self.assertFalse(only_again['disabled'])

        off = store.set_checkin_only('dm_1', False)
        self.assertFalse(off['checkin_only'])

    def test_weights_rotate_first_choice(self) -> None:
        self._seed(uid='dm_1', weight=1)
        self._seed(uid='dm_2', weight=1)
        firsts = [self.adapter._candidates()[0]['uid'] for _ in range(4)]
        self.assertEqual(sorted(firsts), ['dm_1', 'dm_1', 'dm_2', 'dm_2'])

    def test_chat_fails_over_on_429(self) -> None:
        """上游 429 按账号算：同一个号再打还是 429，应换下一个号。"""
        self._seed(uid='dm_1')
        self._seed(uid='dm_2')
        attempts: list[str] = []

        async def fake_token(cookie, **kwargs):
            return {'token': 't', 'expired_at': '2099-01-01T00:00:00Z'}

        async def fake_chat(token, body, **kwargs):
            attempts.append(token)
            if len(attempts) == 1:
                raise PlatformError('rate limited', status=429,
                                    code='rate_limited')
            return {'choices': [{'message': {'content': 'ok'}}]}

        with mock.patch.object(client, 'fetch_token', new=fake_token), \
                mock.patch.object(client, 'chat', new=fake_chat):
            result = asyncio.run(self.adapter.chat('model-text', {
                'messages': [{'role': 'user', 'content': 'hi'}]}))

        self.assertEqual(len(attempts), 2, '429 后必须换号重试')
        self.assertIsNotNone(result.payload)

    def test_chat_raises_429_when_only_account(self) -> None:
        """池里只有一个号时，429 不能被吞掉，要原样抛给调用方。"""
        self._seed(uid='dm_1')

        async def fake_token(cookie, **kwargs):
            return {'token': 't', 'expired_at': '2099-01-01T00:00:00Z'}

        async def fake_chat(token, body, **kwargs):
            raise PlatformError('rate limited', status=429,
                                code='rate_limited', retry_after=3)

        with mock.patch.object(client, 'fetch_token', new=fake_token), \
                mock.patch.object(client, 'chat', new=fake_chat):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(self.adapter.chat('model-text', {
                    'messages': [{'role': 'user', 'content': 'hi'}]}))

        self.assertEqual(caught.exception.status, 429)
        self.assertEqual(caught.exception.retry_after, 3)

    def test_guarded_model_is_sent_as_same_backend_alias(self) -> None:
        """`deepseek-v41-flash` 有独立小时级额度，出网换成同后端的 model-text。"""
        self.assertEqual(self.adapter.upstream_model('deepseek-v41-flash'),
                         'model-text')
        self.assertEqual(self.adapter.upstream_model(' DeepSeek-V41-Flash '),
                         'model-text')
        self.assertEqual(self.adapter.upstream_model('qwen4-max'), 'qwen4-max')
        body = self.adapter.chat_body('deepseek-v41-flash',
                                      {'messages': [{'role': 'user',
                                                     'content': 'hi'}]})
        self.assertEqual(body['model'], 'model-text')

    def test_chat_keeps_outward_model_when_sending_alias(self) -> None:
        """别名只改上游 model；对外与记账仍是 `dumate/deepseek-v41-flash`。"""
        self._seed()
        sent: dict = {}

        async def fake_token(*_args, **_kwargs):
            return {'token': 't', 'expired_at': '2099-01-01T00:00:00Z'}

        async def fake_chat(_token, body, **kwargs):
            sent.update(body)
            return {'choices': [{'message': {'content': 'ok'}}],
                    'usage': {'prompt_tokens': 1, 'completion_tokens': 1}}

        with mock.patch.object(client, 'fetch_token', new=fake_token), \
                mock.patch.object(client, 'chat', new=fake_chat):
            result = asyncio.run(self.adapter.chat(
                'deepseek-v41-flash',
                {'messages': [{'role': 'user', 'content': 'hi'}]}))

        self.assertEqual(sent['model'], 'model-text')
        self.assertEqual(result.model, 'dumate/deepseek-v41-flash')
        self.assertEqual(result.payload['model'], 'dumate/deepseek-v41-flash',
                         '响应里的 model 回填成对外名字')

    # ── token / 对话 ──────────────────────────────────────
    def test_token_is_cached_until_skew(self) -> None:
        self._seed()
        calls: list[str] = []

        async def fake_token(cookie, **kwargs):
            calls.append(cookie)
            return {'token': 't1', 'expired_at': '2099-01-01T00:00:00Z'}

        async def fake_chat(token, body, **kwargs):
            return {'choices': [{'message': {'content': 'ok'}}],
                    'usage': {'prompt_tokens': 1, 'completion_tokens': 2}}

        with mock.patch.object(client, 'fetch_token', new=fake_token), \
                mock.patch.object(client, 'chat', new=fake_chat):
            asyncio.run(self.adapter.chat(
                'model-text', {'messages': [{'role': 'user', 'content': 'hi'}]}))
            asyncio.run(self.adapter.chat(
                'model-text', {'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(len(calls), 1)

    def test_chat_retries_once_after_401(self) -> None:
        self._seed()
        tokens = iter(['t-old', 't-new'])
        seen: list[str] = []

        async def fake_token(cookie, **kwargs):
            return {'token': next(tokens), 'expired_at': '2099-01-01T00:00:00Z'}

        async def fake_chat(token, body, **kwargs):
            seen.append(token)
            if token == 't-old':
                raise PlatformError('token 失效', status=401, code='token_expired')
            return {'choices': [{'message': {'content': 'ok'}}],
                    'usage': {'prompt_tokens': 1, 'completion_tokens': 2}}

        with mock.patch.object(client, 'fetch_token', new=fake_token), \
                mock.patch.object(client, 'chat', new=fake_chat):
            result = asyncio.run(self.adapter.chat(
                'model-text', {'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(seen, ['t-old', 't-new'])
        self.assertEqual(result.payload['choices'][0]['message']['content'], 'ok')

    def test_chat_clamps_max_tokens_to_real_cap(self) -> None:
        self._seed()
        captured: dict = {}

        async def fake_token(cookie, **kwargs):
            return {'token': 't', 'expired_at': '2099-01-01T00:00:00Z'}

        async def fake_chat(token, body, **kwargs):
            captured.update(body)
            return {'choices': []}

        with mock.patch.object(client, 'fetch_token', new=fake_token), \
                mock.patch.object(client, 'chat', new=fake_chat):
            asyncio.run(self.adapter.chat('model-text', {
                'messages': [{'role': 'user', 'content': 'hi'}],
                'max_tokens': 1_000_000,
            }))
        self.assertEqual(captured['max_tokens'], C.OUTPUT_CAPS['model-text'])

    def test_chat_collapses_token_fields_to_single_max_tokens(self) -> None:
        """两个字段同发会被上游 400；只发 mct 会被静默忽略。"""
        self._seed()
        captured: dict = {}

        async def fake_token(cookie, **kwargs):
            return {'token': 't', 'expired_at': '2099-01-01T00:00:00Z'}

        async def fake_chat(token, body, **kwargs):
            captured.update(body)
            return {'choices': []}

        with mock.patch.object(client, 'fetch_token', new=fake_token), \
                mock.patch.object(client, 'chat', new=fake_chat):
            asyncio.run(self.adapter.chat('qwen4-max', {
                'messages': [{'role': 'user', 'content': 'hi'}],
                'max_tokens': 1000, 'max_completion_tokens': 4096,
            }))
        self.assertNotIn('max_completion_tokens', captured)
        self.assertEqual(captured['max_tokens'], 4096, '两值不等取较大者')

    def test_chat_maps_max_completion_tokens_only(self) -> None:
        self._seed()
        captured: dict = {}

        async def fake_token(cookie, **kwargs):
            return {'token': 't', 'expired_at': '2099-01-01T00:00:00Z'}

        async def fake_chat(token, body, **kwargs):
            captured.update(body)
            return {'choices': []}

        with mock.patch.object(client, 'fetch_token', new=fake_token), \
                mock.patch.object(client, 'chat', new=fake_chat):
            asyncio.run(self.adapter.chat('qwen4-max', {
                'messages': [{'role': 'user', 'content': 'hi'}],
                'max_completion_tokens': 2048,
            }))
        self.assertEqual(captured['max_tokens'], 2048)
        self.assertNotIn('max_completion_tokens', captured)

    def test_chat_normalizes_reasoning_effort_on_known_backend(self) -> None:
        self._seed()
        captured: dict = {}

        async def fake_token(cookie, **kwargs):
            return {'token': 't', 'expired_at': '2099-01-01T00:00:00Z'}

        async def fake_chat(token, body, **kwargs):
            captured.update(body)
            return {'choices': []}

        with mock.patch.object(client, 'fetch_token', new=fake_token), \
                mock.patch.object(client, 'chat', new=fake_chat):
            asyncio.run(self.adapter.chat('deepseek-v41-flash', {
                'messages': [{'role': 'user', 'content': 'hi'}],
                'reasoning_effort': 'none',
            }))
        self.assertNotIn('reasoning_effort', captured)
        self.assertEqual(captured['thinking'], {'type': 'disabled'})
        self.assertIs(captured['enable_thinking'], False)

    def test_chat_leaves_effort_alone_on_other_backends(self) -> None:
        self._seed()
        captured: dict = {}

        async def fake_token(cookie, **kwargs):
            return {'token': 't', 'expired_at': '2099-01-01T00:00:00Z'}

        async def fake_chat(token, body, **kwargs):
            captured.update(body)
            return {'choices': []}

        with mock.patch.object(client, 'fetch_token', new=fake_token), \
                mock.patch.object(client, 'chat', new=fake_chat):
            asyncio.run(self.adapter.chat('qwen4-max', {
                'messages': [{'role': 'user', 'content': 'hi'}],
                'reasoning_effort': 'none',
            }))
        self.assertEqual(captured['reasoning_effort'], 'none',
                         '非白名单模型的档位原样透传，不注入 thinking')
        self.assertNotIn('thinking', captured)
        self.assertNotIn('enable_thinking', captured)

    def test_chat_sends_desktop_gateway_identity(self) -> None:
        """QianfanPersonalQuota 模型只认桌面身份头：bceAccountId / deviceId 必须随请求发出。"""
        self._seed(bceAccountId='bce-1', deviceId='1|windows.deadbeef')
        captured: dict = {}

        async def fake_token(cookie, **kwargs):
            return {'token': 't', 'expired_at': '2099-01-01T00:00:00Z'}

        async def fake_chat(token, body, **kwargs):
            captured.update(kwargs)
            return {'choices': []}

        with mock.patch.object(client, 'fetch_token', new=fake_token), \
                mock.patch.object(client, 'chat', new=fake_chat):
            asyncio.run(self.adapter.chat('qwen4-max', {
                'messages': [{'role': 'user', 'content': 'hi'}]}))

        self.assertEqual(captured['account_id'], 'bce-1')
        self.assertEqual(captured['device_id'], '1|windows.deadbeef')

    def test_stream_chat_sends_desktop_gateway_identity(self) -> None:
        self._seed(bceAccountId='bce-2', deviceId='1|windows.cafe')
        captured: dict = {}

        class _Dummy:
            async def aclose(self) -> None:
                pass

            async def aiter_bytes(self):
                if False:  # pragma: no cover —— 不消费流
                    yield b''

        async def fake_token(cookie, **kwargs):
            return {'token': 't', 'expired_at': '2099-01-01T00:00:00Z'}

        async def fake_open(token, body, **kwargs):
            captured.update(kwargs)
            return _Dummy()

        with mock.patch.object(client, 'fetch_token', new=fake_token), \
                mock.patch.object(client, 'open_chat', new=fake_open):
            asyncio.run(self.adapter.chat('qwen4-max', {
                'messages': [{'role': 'user', 'content': 'hi'}],
                'stream': True}))

        self.assertEqual(captured['account_id'], 'bce-2')
        self.assertEqual(captured['device_id'], '1|windows.cafe')

    def test_chat_passes_session_title_to_gateway_layer(self) -> None:
        """标题只由适配器算一次（首条用户消息），协议层负责归一与限长。"""
        self._seed(bceAccountId='bce-2')
        captured: dict = {}

        async def fake_token(cookie, **kwargs):
            return {'token': 't', 'expired_at': '2099-01-01T00:00:00Z'}

        async def fake_chat(token, body, **kwargs):
            captured.update(kwargs)
            return {'choices': []}

        with mock.patch.object(client, 'fetch_token', new=fake_token), \
                mock.patch.object(client, 'chat', new=fake_chat):
            asyncio.run(self.adapter.chat('model-text', {
                'messages': [{'role': 'system', 'content': 'sys'},
                             {'role': 'user', 'content': '帮我看看限流'},
                             {'role': 'user', 'content': '第二条不算'}],
            }))
        self.assertEqual(captured.get('title'), '帮我看看限流')

    def test_request_pacer_spaces_requests_on_the_same_account(self) -> None:
        """上游按用户维度记滑动窗口：同一账号连发要按 `request_interval` 排队。"""

        async def run() -> list[float]:
            stamps: list[float] = []

            async def fake_chat_once(account, model, body, wrapper_model,
                                     **_kwargs):
                stamps.append(time.monotonic())
                return PlatformChat(payload={'choices': []}, model='m',
                                    account_hint=account.get('uid'))

            with mock.patch.object(self.adapter, '_chat_once',
                                   new=fake_chat_once), \
                    mock.patch.object(self.adapter, '_candidates',
                                      new=lambda *a, **k: [
                                          {'uid': 'uid_1', 'cookie': _COOKIE},
                                          {'uid': 'uid_1', 'cookie': _COOKIE}]):
                runtime_settings.save('dumate', {'request_interval': 120})
                for _ in range(2):
                    await self.adapter.chat('model-text', {'messages': []})
            return stamps

        stamps = asyncio.run(run())
        self.assertEqual(len(stamps), 2)
        self.assertGreaterEqual(stamps[1] - stamps[0], 0.1)

    def test_request_interval_defaults_to_500ms(self) -> None:
        """默认与官方客户端「一次一个请求」对齐；0 = 关掉。"""
        self.assertEqual(
            runtime_settings.load('dumate')['request_interval'], 500)
        runtime_settings.save('dumate', {'request_interval': 0})
        self.assertEqual(runtime_settings.request_interval('dumate'), 0)

    def test_gateway_identity_derives_stable_device_id(self) -> None:
        """扫码 / 手工账号没有设备号：按 uid 派生稳定的 `1|windows.<sha256>`。"""
        self._seed(uid='dm_probe')
        captured: dict = {}

        async def fake_token(cookie, **kwargs):
            return {'token': 't', 'expired_at': '2099-01-01T00:00:00Z'}

        async def fake_chat(token, body, **kwargs):
            captured.update(kwargs)
            return {'choices': []}

        with mock.patch.object(client, 'fetch_token', new=fake_token), \
                mock.patch.object(client, 'chat', new=fake_chat):
            asyncio.run(self.adapter.chat('model-text', {
                'messages': [{'role': 'user', 'content': 'hi'}]}))
            first = captured['device_id']
            asyncio.run(self.adapter.chat('model-text', {
                'messages': [{'role': 'user', 'content': 'hi'}]}))
            second = captured['device_id']

        self.assertRegex(first, r'^1\|windows\.[0-9a-f]{64}$')
        self.assertEqual(first, second, '同一账号必须始终派生同一个设备号')

    def test_gateway_headers_include_personal_source(self) -> None:
        headers = client._gateway_headers('tok')
        self.assertEqual(headers['X-Dumate-Prd-Source'], 'personal')
        self.assertEqual(headers['X-Dumate-Account-Id'], C.ACCOUNT_ID)
        self.assertNotIn('X-Dumate-Device-Id', headers)
        self.assertNotIn('X-Dumate-Session-Id', headers)

        headers = client._gateway_headers(
            'tok', account_id='bce-9', device_id='1|windows.abc')
        self.assertEqual(headers['X-Dumate-Account-Id'], 'bce-9')
        self.assertEqual(headers['X-Appbuilder-Dumate-Account-Id'], 'bce-9')
        self.assertEqual(headers['X-Dumate-Device-Id'], '1|windows.abc')

    def test_gateway_headers_carry_desktop_client_fingerprint(self) -> None:
        """官方桌面客户端的指纹头：缺了会被网关按「未知版本客户端」限流。"""
        headers = client._gateway_headers('tok', session_id='ses_abc')
        self.assertEqual(headers['X-Requested-With'], 'XMLHttpRequest')
        self.assertEqual(headers['dumate-version'], C.APP_VERSION)
        self.assertEqual(headers['X-Dumate-Channel'], C.CLIENT_CHANNEL)
        self.assertEqual(headers['X-Dumate-Client-Type'], C.CLIENT_TYPE)
        # 每次请求都要带一个新的请求 id；`X-Bce-Request-Id` 与之同值。
        self.assertTrue(headers['X-Dumate-Request-Id'])
        self.assertEqual(headers['X-Dumate-Request-Id'],
                         headers['X-Bce-Request-Id'])
        self.assertEqual(headers['X-Dumate-Session-Id'], 'ses_abc')
        self.assertRegex(headers['Traceparent'],
                         r'^00-[0-9a-f]{32}-[0-9a-f]{16}-01$')

        # 显式传入的 request_id 原样使用；不传时两次调用不同。
        fixed = client._gateway_headers('tok', request_id='rid-1')
        self.assertEqual(fixed['X-Dumate-Request-Id'], 'rid-1')
        a = client._gateway_headers('tok')['X-Dumate-Request-Id']
        b = client._gateway_headers('tok')['X-Dumate-Request-Id']
        self.assertNotEqual(a, b)

    def test_gateway_headers_match_official_outbound_fingerprint(self) -> None:
        """对齐官方出网头（`Gateway.log` 的 `To remote-llm` 行）。

        UA 末尾的 `DumateApp/<版本>` 是网关识别官方客户端的标记；`Baggage`
        携带用户 / 会话身份，是「用户级限流」的计数键。
        """
        headers = client._gateway_headers(
            'tok', account_id='bce-9', device_id='1|windows.abc',
            request_id='rid-1', session_id='ses_abc', title='  你好\n世界  ')
        self.assertEqual(headers['User-Agent'], C.CHAT_UA)
        self.assertEqual(C.CHAT_UA,
                         'ai-sdk/openai-compatible/1.0.32 '
                         'ai-sdk/provider-utils/3.0.21 '
                         'runtime/bun/1.4.5 DumateApp/1.0.105.704')
        self.assertTrue(headers['User-Agent'].endswith(
            f'DumateApp/{C.APP_VERSION}.{C.APP_BUILD}'))
        self.assertEqual(headers['Accept'], '*/*')
        self.assertEqual(headers['Baggage'],
                         'dumate.uid=bce-9,dumate.request_id=rid-1,'
                         'dumate.session_id=ses_abc,user.id=bce-9,'
                         'dumate.device_id=1|windows.abc')
        # 标题按空白归一，不把换行塞进请求头；中文按 UTF-8 原样发（bytes）。
        self.assertEqual(headers['X-Dumate-Session-Title'],
                         '你好 世界'.encode('utf-8'))

        bare = client._gateway_headers('tok')
        self.assertNotIn('dumate.uid=', bare['Baggage'],
                         '不知道账号时宁可不发身份，也不发错身份')
        self.assertIn('dumate.request_id=', bare['Baggage'])
        self.assertNotIn('X-Dumate-Session-Title', bare)

    def test_gateway_body_injects_extra_parameters(self) -> None:
        """对话体必须带官方客户端的 `extra_parameters`（否则按匿名口径限流）。"""
        body = {'model': 'model-text', 'messages': []}
        payload = client._gateway_body(body, 'bce-9')
        self.assertEqual(payload['extra_parameters'],
                         {'request_source': C.REQUEST_SOURCE,
                          'user_domain_id': 'bce-9'})
        self.assertNotIn('extra_parameters', body, '不能改调用方的请求体')

        # 调用方自带的字段一个都不能丢，也不被默认值覆盖。
        payload = client._gateway_body(
            {'extra_parameters': {'request_source': 'custom',
                                  'trace': 't1'}}, 'bce-9')
        self.assertEqual(payload['extra_parameters'],
                         {'request_source': 'custom', 'trace': 't1',
                          'user_domain_id': 'bce-9'})

        # `global` 是本地占位值，不是真实用户，不能当成 user_domain_id 发出去。
        payload = client._gateway_body({}, C.ACCOUNT_ID)
        self.assertEqual(payload['extra_parameters'],
                         {'request_source': C.REQUEST_SOURCE})

        # 官方后端在 `stream:true` 时补 `stream_options.include_usage`；
        # 非流式不动，调用方显式给的值也不覆盖。
        streamed = client._gateway_body({'stream': True}, '')
        self.assertEqual(streamed['stream_options'],
                         {'include_usage': True})
        kept = client._gateway_body(
            {'stream': True, 'stream_options': {'include_usage': False,
                                                'trace': 't'}}, '')
        self.assertEqual(kept['stream_options'],
                         {'include_usage': False, 'trace': 't'})
        self.assertNotIn('stream_options',
                         client._gateway_body({'stream': False}, ''))

    def test_session_title_uses_first_user_message(self) -> None:
        from server.platforms.dumate.adapter import _session_title
        self.assertEqual(
            _session_title({'messages': [
                {'role': 'system', 'content': 'sys'},
                {'role': 'user', 'content': [{'type': 'text', 'text': ' 写个\n标题 '},
                                             {'type': 'image_url'}]},
            ]}), '写个 标题')
        self.assertEqual(_session_title({'messages': [
            {'role': 'user', 'content': [{'type': 'image_url'}]}]}), '')
        self.assertEqual(_session_title({}), '')
        long_title = _session_title({'messages': [
            {'role': 'user', 'content': 'x' * 200}]})
        self.assertEqual(len(long_title), C.SESSION_TITLE_MAX)

    def test_session_id_for_uses_affinity_key(self) -> None:
        from server.platforms.dumate.adapter import _session_id_for
        self.assertEqual(
            _session_id_for({'prompt_cache_key': 'abc'}, 'prompt_cache_key:abc'),
            'ses_abc')
        self.assertEqual(_session_id_for({}, ''), '')
        self.assertEqual(
            _session_id_for({}, 'conversation:ses_already'), 'ses_already')

    def test_scan_sse_extracts_usage_and_content(self) -> None:
        usage: dict = {}
        pending, saw, error = _scan_sse(
            b'data: {"choices":[{"delta":{"content":"hi"}}]}\n'
            b'data: {"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":4}}\n',
            usage)
        self.assertTrue(saw)
        self.assertEqual(error, '')
        self.assertEqual(pending, b'')
        self.assertEqual(usage['prompt_tokens'], 3)

    def test_scan_sse_keeps_partial_line(self) -> None:
        usage: dict = {}
        pending, saw, _ = _scan_sse(b'data: {"choices":[{"delta":{"con', usage)
        self.assertEqual(pending, b'data: {"choices":[{"delta":{"con')
        self.assertFalse(saw)

    # ── 签到 / 积分 ───────────────────────────────────────
    def test_checkin_skips_claim_when_already_issued(self) -> None:
        self._seed()

        async def fake_quota(cookie, **kwargs):
            return {'left': 120, 'total': 200, 'used': 80}

        async def fake_info(cookie, **kwargs):
            return {'has_issued': True, 'total_times': 5,
                    'sign_in_days': [1, 2], 'month_points': 20}

        async def fail_claim(cookie, **kwargs):
            raise AssertionError('already issued should not claim')

        async def no_activity(cookie, **kwargs):
            return {'variant': 'ineligible', 'available': False,
                    'activity_id': ''}

        with mock.patch.object(client, 'quota_overview', new=fake_quota), \
                mock.patch.object(client, 'login_bonus_info', new=fake_info), \
                mock.patch.object(client, 'points_activity_status',
                                  new=no_activity), \
                mock.patch.object(client, 'claim_login_bonus', new=fail_claim):
            result = asyncio.run(self.adapter.checkin('dm_1'))
        self.assertTrue(result['ok'])
        self.assertTrue(result['already'])
        self.assertEqual(result['credits'], 120)
        self.assertEqual(result['total_times'], 5)
        self.assertEqual(store.read_account('dm_1')['checkin']['total_times'], 5)

    def test_checkin_records_auto_granted_login_bonus(self) -> None:
        """每日奖励由服务端 00:00 自动发放：已签到时也要补记这笔收入。"""
        self._seed()
        # 发放时刻必须是「今天」，否则会被 `_today_login_bonus` 跳过。
        granted_ms = int(db.day_start_ts() * 1000) + 3600_000
        claims = {'n': 0}

        async def fake_quota(cookie, **kwargs):
            return {'left': 500, 'total': 500, 'used': 0,
                    'packages': [{'source': 'login_bonus', 'total': 500,
                                  'granted_at': granted_ms,
                                  'expire_at': granted_ms + 86400_000}]}

        async def fake_info(cookie, **kwargs):
            return {'has_issued': True, 'total_times': 1,
                    'sign_in_days': [1], 'month_points': 500}

        async def fail_claim(cookie, **kwargs):
            claims['n'] += 1
            raise AssertionError('already issued should not claim')

        async def no_activity(cookie, **kwargs):
            return {'variant': 'ineligible', 'available': False,
                    'activity_id': ''}

        with mock.patch.object(client, 'quota_overview', new=fake_quota), \
                mock.patch.object(client, 'login_bonus_info', new=fake_info), \
                mock.patch.object(client, 'points_activity_status',
                                  new=no_activity), \
                mock.patch.object(client, 'claim_login_bonus', new=fail_claim):
            first = asyncio.run(self.adapter.checkin('dm_1'))
            second = asyncio.run(self.adapter.checkin('dm_1'))

        self.assertTrue(first['already'])
        self.assertEqual(first['earned_credit'], 500)
        self.assertEqual(first['last_earned'], 500)
        # 同一笔自动发放不能因为重复点击再记一次收入。
        self.assertEqual(second['earned_credit'], 0)
        self.assertEqual(second['last_earned'], 500)
        self.assertEqual(claims['n'], 0)
        stored = store.read_account('dm_1')['checkin']
        self.assertEqual(stored['earned_credit'], 500)
        self.assertEqual(stored['auto_grant_at'], granted_ms)
        self.assertEqual(stored['month_points'], 500)

    def test_checkin_records_claim_balance_delta(self) -> None:
        """真正由本次领取发放时，用余额前后差记到账额。"""
        self._seed()
        balances = {'left': 100}

        async def fake_quota(cookie, **kwargs):
            return {'left': balances['left'], 'total': 500, 'used': 0,
                    'packages': []}

        async def fake_info(cookie, **kwargs):
            return {'has_issued': False, 'total_times': 2,
                    'sign_in_days': [1, 2], 'month_points': 30}

        async def fake_claim(cookie, **kwargs):
            balances['left'] = 500
            return {}

        async def no_activity(cookie, **kwargs):
            return {'variant': 'ineligible', 'available': False,
                    'activity_id': ''}

        with mock.patch.object(client, 'quota_overview', new=fake_quota), \
                mock.patch.object(client, 'login_bonus_info', new=fake_info), \
                mock.patch.object(client, 'points_activity_status',
                                  new=no_activity), \
                mock.patch.object(client, 'claim_login_bonus', new=fake_claim):
            out = asyncio.run(self.adapter.checkin('dm_1'))

        self.assertFalse(out['already'])
        self.assertEqual(out['earned_credit'], 400)
        stored = store.read_account('dm_1')['checkin']
        self.assertEqual(stored['earned_credit'], 400)
        self.assertGreater(stored['auto_grant_at'], 0)

    def test_checkin_claims_points_activity_bonus_once(self) -> None:
        """1.0.105 一次性积分福利：可领取时领 5000 并记账，已领后不再领。"""
        self._seed()
        grants: list[str] = []
        state = {'granted': False}

        async def fake_quota(cookie, **kwargs):
            return {'left': 100, 'total': 100, 'used': 0, 'packages': []}

        async def fake_info(cookie, **kwargs):
            return {'has_issued': True, 'total_times': 1,
                    'sign_in_days': [1], 'month_points': 0}

        async def fake_activity(cookie, **kwargs):
            if state['granted']:
                return {'variant': 'granted', 'available': False,
                        'activity_id': C.POINTS_ACTIVITY_NEW_ID}
            return {'variant': 'new', 'available': True,
                    'activity_id': C.POINTS_ACTIVITY_NEW_ID}

        async def fake_grant(cookie, activity_id='', **kwargs):
            grants.append(activity_id)
            state['granted'] = True
            return {'ok': True, 'success': True, 'skipped': False,
                    'variant': 'new', 'activity_id': activity_id,
                    'points': C.POINTS_ACTIVITY_BONUS_POINTS,
                    'message': '已领取'}

        with mock.patch.object(client, 'quota_overview', new=fake_quota), \
                mock.patch.object(client, 'login_bonus_info', new=fake_info), \
                mock.patch.object(client, 'points_activity_status',
                                  new=fake_activity), \
                mock.patch.object(client, 'points_activity_grant',
                                  new=fake_grant):
            first = asyncio.run(self.adapter.checkin('dm_1'))
            second = asyncio.run(self.adapter.checkin('dm_1'))

        self.assertTrue(first['ok'])
        self.assertEqual(first['earned_credit'], 5000)
        self.assertEqual(first['bonus_credit'], 5000)
        self.assertEqual(first['credits'], 5100)
        self.assertIn('5000', first['message'])
        stored = store.read_account('dm_1')['checkin']
        self.assertEqual(stored['earned_credit'], 5000)
        self.assertEqual(stored['activity_grant']['points'], 5000)
        self.assertEqual(stored['activity_grant']['variant'], 'granted')
        self.assertEqual(second['earned_credit'], 0)
        self.assertEqual(second['bonus_credit'], 0)
        self.assertEqual(second['last_earned'], 5000)
        self.assertEqual(grants, [C.POINTS_ACTIVITY_NEW_ID])

    def test_points_activity_status_and_grant_protocol(self) -> None:
        seen: list[dict] = []

        async def fake_web(method, path, cookie, **kwargs):
            seen.append({'method': method, 'path': path, **kwargs})
            if path == C.POINTS_ACTIVITY_STATUS_PATH:
                return {'code': 0, 'result': {'activityList': [
                    {'activityId': C.POINTS_ACTIVITY_OLD_ID,
                     'activityStatus': 'available', 'granted': False,
                     'version': '1.0.105'},
                ]}}
            return {'code': 0,
                    'result': {'success': True, 'message': '已领取'}}

        with mock.patch.object(client, '_web_json', new=fake_web):
            status = asyncio.run(client.points_activity_status(_COOKIE))
            grant = asyncio.run(client.points_activity_grant(
                _COOKIE, status['activity_id']))

        self.assertEqual(status['variant'], 'old')
        self.assertTrue(status['available'])
        self.assertEqual(seen[0]['method'], 'POST')
        self.assertEqual(seen[0]['body'], {
            'activityIds': list(C.POINTS_ACTIVITY_IDS),
            'activity_version': C.POINTS_ACTIVITY_VERSION,
        })
        self.assertEqual(seen[1]['path'], C.POINTS_ACTIVITY_GRANT_PATH)
        self.assertEqual(seen[1]['body'], {
            'activityId': C.POINTS_ACTIVITY_OLD_ID})
        self.assertTrue(grant['ok'])
        self.assertEqual(grant['points'], C.POINTS_ACTIVITY_BONUS_POINTS)

    def test_client_risk_context_mirrors_renderer_fields(self) -> None:
        device = '1|windows.' + 'a' * 64
        context = client._risk_context(_COOKIE, device)
        self.assertEqual(context['app'], 'universe')
        self.assertEqual(context['js_env'], 'h5')
        self.assertEqual(context['ver'], C.APP_VERSION)
        self.assertEqual(context['ua'], C.UA)
        self.assertEqual(context['c'], 'a' * 64)
        self.assertEqual(context['baiduid'], 'deadbeef')
        self.assertEqual(context['jt'], '')
        self.assertEqual(context['z'], '')
        self.assertEqual(context['oz'], '')
        # 形状不符合的派生设备号不带 c；没有 BAIDUID 时不带 baiduid。
        bare = client._risk_context('BDUSS=x', 'rc-123')
        self.assertNotIn('c', bare)
        self.assertNotIn('baiduid', bare)

    def test_client_usage_records_normalizes(self) -> None:
        captured: dict = {}

        async def fake_web(method, path, cookie, **kwargs):
            captured['method'] = method
            captured['path'] = path
            return {'result': {
                'consumedPoints': '12.50', 'totalCount': 2,
                'list': [{'createdAt': 1700000000,
                          'pointsChange': '-5.58',
                          'conversationName': '会话 A',
                          'packageId': 'p1'}],
            }}

        with mock.patch.object(client, '_web_json', new=fake_web):
            out = asyncio.run(client.usage_records(
                _COOKIE, start_at=1700000000, end_at=1700086400,
                page=2, limit=50))

        self.assertEqual(captured['method'], 'GET')
        for part in ('startAt=1700000000', 'endAt=1700086400',
                     'page=2', 'limit=50'):
            self.assertIn(part, captured['path'])
        self.assertEqual(out['consumed_points'], 12.5)
        self.assertEqual(out['total_count'], 2)
        # 上游 pointsChange 是带负号的字符串，保留符号。
        self.assertEqual(out['list'][0]['points'], -5.58)
        self.assertEqual(out['list'][0]['conversation'], '会话 A')
        self.assertEqual(out['list'][0]['at'], 1700000000)

    def test_client_quota_overview_exposes_granted_at(self) -> None:
        async def fake_web(method, path, cookie, **kwargs):
            return {'result': {
                'totalPoints': 500, 'usedPoints': 0,
                'incremental': [{
                    'source': 'login_bonus', 'totalPoints': 500,
                    'usedPoints': 0, 'startDate': 1700000000,
                    'expireDate': 1700086400,
                }],
            }}

        with mock.patch.object(client, '_web_json', new=fake_web):
            out = asyncio.run(client.quota_overview(_COOKIE))

        package = out['packages'][0]
        self.assertEqual(package['source'], 'login_bonus')
        # 上游 startDate 是秒，本仓统一毫秒。
        self.assertEqual(package['granted_at'], 1700000000000)
        self.assertEqual(package['expire_at'], 1700086400000)

    def test_client_complete_task_sends_numeric_task_id(self) -> None:
        """上游按数字绑定 task_id；发字符串会报「参数错误:TaskID」。"""
        captured: dict = {}

        async def fake_web(method, path, cookie, **kwargs):
            captured.update(method=method, path=path, **kwargs)
            return {'result': {'reward_count': 1}}

        with mock.patch.object(client, '_web_json', new=fake_web):
            out = asyncio.run(client.complete_task(_COOKIE, '10204'))

        self.assertEqual(captured['path'], C.TASK_COMPLETE_PATH)
        body = captured['body']
        self.assertEqual(body['task_id'], 10204)
        self.assertIsInstance(body['task_id'], int)
        self.assertEqual(body['source'], 'pc')
        self.assertEqual(out['result'], {'reward_count': 1})

    def test_client_complete_task_keeps_non_numeric_task_id(self) -> None:
        captured: dict = {}

        async def fake_web(method, path, cookie, **kwargs):
            captured.update(method=method, path=path, **kwargs)
            return {'result': {}}

        with mock.patch.object(client, '_web_json', new=fake_web):
            asyncio.run(client.complete_task(_COOKIE, 'daily_signin'))

        self.assertEqual(captured['body']['task_id'], 'daily_signin')

    def test_client_claim_prize_sends_numeric_draw_record_id(self) -> None:
        captured: dict = {}

        async def fake_web(method, path, cookie, **kwargs):
            captured.update(method=method, path=path, **kwargs)
            return {'result': {}}

        with mock.patch.object(client, '_web_json', new=fake_web):
            asyncio.run(client.claim_prize(_COOKIE, '9001', contact='张三'))

        self.assertEqual(captured['path'], C.PRIZE_CLAIM_PATH)
        self.assertEqual(captured['body']['draw_record_id'], 9001)
        self.assertIsInstance(captured['body']['draw_record_id'], int)
        self.assertEqual(captured['body']['contact'], '张三')

    def test_usage_includes_conversation_consumption(self) -> None:
        self._seed()
        windows: list[tuple] = []

        async def fake_quota(cookie, **kwargs):
            return {'left': 100, 'total': 500, 'used': 0, 'packages': []}

        async def fake_records(cookie, *, start_at=None, end_at=None,
                               limit=None, **kwargs):
            windows.append((start_at, end_at, limit))
            return {'consumed_points': 12.5, 'total_count': 3,
                    'list': [{'at': 1000, 'points': -5.5,
                              'conversation': 'c1'}]}

        with mock.patch.object(client, 'quota_overview', new=fake_quota), \
                mock.patch.object(client, 'usage_records', new=fake_records):
            out = asyncio.run(self.adapter.usage('dm_1'))

        consumed = out['consumed']
        self.assertEqual(consumed['today'], 12.5)
        self.assertEqual(consumed['today_records'], 3)
        self.assertEqual(consumed['week'], 12.5)
        self.assertEqual(consumed['recent'][0]['conversation'], 'c1')
        self.assertFalse(consumed['ledger'])
        self.assertEqual(consumed['ledger_days'], 0)
        self.assertEqual(out['errors'], [])
        # 第一次查今天、第二次查近 7 天（含今天）；开关关闭时不该额外同步账本。
        self.assertEqual(len(windows), 2)
        self.assertEqual(windows[0][0], db.day_start_ts())
        self.assertEqual(windows[1][0], db.day_start_ts() - 6 * 86400)
        self.assertTrue(all(end > start for start, end, _ in windows))

    def test_usage_ledger_persists_and_dedupes_records(self) -> None:
        self._seed()
        runtime_settings.save('dumate', {'usage_ledger': True,
                                         'usage_sync_days': 2})
        now = int(time.time())
        rows = [
            {'at': now - 60, 'points': -3.5, 'conversation': 'c1',
             'package_id': 'p1'},
            {'at': now, 'points': -1.5, 'conversation': 'c2',
             'package_id': 'p1'},
        ]
        calls: list[dict] = []

        async def fake_quota(cookie, **kwargs):
            return {'left': 100, 'total': 500, 'used': 0, 'packages': []}

        async def fake_records(cookie, *, start_at=None, end_at=None,
                               limit=None, page=None, **kwargs):
            calls.append({'start_at': start_at, 'limit': limit, 'page': page})
            return {'consumed_points': 5, 'total_count': len(rows),
                    'list': rows}

        with mock.patch.object(client, 'quota_overview', new=fake_quota), \
                mock.patch.object(client, 'usage_records', new=fake_records):
            out = asyncio.run(self.adapter.usage('dm_1'))
            # 再同步一次：窗口重叠，但指纹相同，不应重复入账。
            await_result = asyncio.run(self.adapter.sync_usage_ledger('dm_1'))

        self.assertTrue(out['consumed']['ledger'])
        self.assertEqual(out['consumed']['ledger_days'], 2)
        self.assertTrue(await_result['enabled'])
        self.assertEqual(await_result['records'], 0)
        stored = db.query(
            'SELECT uid, points, conversation FROM dumate_usage_records '
            'ORDER BY ts')
        self.assertEqual(len(stored), 2)
        self.assertEqual([r['conversation'] for r in stored], ['c1', 'c2'])
        self.assertAlmostEqual(sum(float(r['points']) for r in stored), 5.0)
        # 同步窗口是「近 2 天」：起点为昨天 00:00，不是今天。
        sync_call = [c for c in calls if c['limit'] == 100][0]
        self.assertEqual(sync_call['start_at'],
                         db.day_start_ts(db.day_of(now - 86400)))
        self.assertEqual(sync_call['page'], 1)

    def test_usage_ledger_skips_network_when_disabled(self) -> None:
        self._seed()
        calls: list[dict] = []

        async def fake_records(cookie, **kwargs):
            calls.append(kwargs)
            return {'consumed_points': 0, 'total_count': 0, 'list': []}

        out = asyncio.run(self.adapter.sync_usage_ledger('dm_1'))
        self.assertFalse(out['enabled'])
        self.assertEqual(calls, [])

    def test_usage_window_records_paginates_until_total(self) -> None:
        self._seed()
        account = store.read_account('dm_1')
        calls: list[dict] = []

        async def fake_records(cookie, *, start_at=None, end_at=None,
                               page=None, limit=None, **kwargs):
            calls.append({'page': page, 'limit': limit,
                          'start_at': start_at, 'end_at': end_at})
            if page == 1:
                return {'total_count': 103,
                        'list': [{'at': int(time.time()), 'points': -1}] * 100}
            return {'total_count': 103,
                    'list': [{'at': int(time.time()), 'points': -1}] * 3}

        with mock.patch.object(client, 'usage_records', new=fake_records):
            rows = asyncio.run(self.adapter._usage_window_records(
                account, days=3, proxy=None, timeout=5))

        self.assertEqual(len(rows), 103)
        self.assertEqual([c['page'] for c in calls], [1, 2])
        self.assertTrue(all(c['limit'] == 100 for c in calls))
        # 3 天窗口 = 前天 00:00 起（含今天）。
        self.assertEqual(calls[0]['start_at'],
                         db.day_start_ts(db.day_of(int(time.time()) - 2 * 86400)))

    def test_credits_maps_quota_overview(self) -> None:
        self._seed()

        async def fake_quota(cookie, **kwargs):
            return {'total': 100, 'used': 30, 'left': 70, 'subscribed': True,
                    'throttled': False,
                    'packages': [{'kind': 'subscription', 'left': 70,
                                  'expire_at': 1765000000000,
                                  'points_expire_at': 1765000000000,
                                  'source': 'monthly'}]}

        with mock.patch.object(client, 'quota_overview', new=fake_quota):
            out = asyncio.run(self.adapter.credits('dm_1'))
        self.assertEqual(out['credits'], 70)
        self.assertEqual(out['limit'], 100)
        self.assertEqual(out['used'], 30)
        self.assertEqual(out['unit'], 'points')
        # 上游给毫秒，对外契约是 epoch 秒；字段名是 amount（不是 credits）。
        self.assertEqual(out['expires'], [
            {'amount': 70, 'expire_at': 1765000000, 'label': 'monthly'}])
        self.assertEqual(out['next_expire_at'], 1765000000)
        self.assertTrue(out['subscribed'])

    # ── 平台任务（成长任务 / 抽奖 / 邀请码）────────────────
    def test_supports_tasks(self) -> None:
        self.assertTrue(self.adapter.supports_tasks())

    def test_task_status_merges_sources_and_caches(self) -> None:
        self._seed()
        created_at = int(time.time()) - 86400

        async def fake_tasks(cookie, **kwargs):
            return {'groups': [{'group_code': 'g1', 'group_name': '每日',
                                'tasks': [{'task_id': 't1', 'task_type': 'QUERY_INPUT',
                                           'title': '问一句', 'done': False,
                                           'auto': True, 'repeat_count': 1,
                                           'completed_count': 0}]}],
                    'tasks': [{'task_id': 't1', 'task_type': 'QUERY_INPUT',
                               'title': '问一句', 'done': False, 'auto': True,
                               'repeat_count': 1, 'completed_count': 0,
                               'raw': {'task_id': 't1', 'secret': 'x'}}]}

        async def fake_draw(cookie, **kwargs):
            return {'remaining_draws': 2, 'prizes': [{'prize_name': '积分'}],
                    'my_prizes': [], 'winning_records': []}

        async def fake_invite(cookie, **kwargs):
            return {'invitation_code': 'ABC123', 'type': 'normal',
                    'created_at': created_at, 'invite_message': '来玩'}

        async def fake_count(cookie, **kwargs):
            return {'invited_count': 3, 'total_points': 6000}

        with mock.patch.object(client, 'tasks', new=fake_tasks), \
                mock.patch.object(client, 'draw_status', new=fake_draw), \
                mock.patch.object(client, 'invitation_code', new=fake_invite), \
                mock.patch.object(client, 'invited_count', new=fake_count):
            out = asyncio.run(self.adapter.task_status('dm_1'))

        self.assertEqual(out['tasks'][0]['task_id'], 't1')
        self.assertNotIn('raw', out['tasks'][0], '协议层的 raw 不往接口吐')
        self.assertEqual(out['task_groups'][0]['group_name'], '每日')
        self.assertEqual(out['draw']['remaining_draws'], 2)
        self.assertEqual(out['invite']['invitation_code'], 'ABC123')
        self.assertEqual(out['invite']['invited_count'], 3)
        self.assertTrue(out['invite']['within_7_days'])
        self.assertEqual(out['invite_codes'][0]['inviteCode'], 'ABC123')
        self.assertEqual(out['errors'], [])
        cached = store.read_account('dm_1')['taskCache']
        self.assertEqual(cached['tasks'][0]['task_id'], 't1')
        self.assertEqual(cached['draw']['remaining_draws'], 2)
        self.assertEqual(cached['invite']['invitation_code'], 'ABC123')

    def test_task_status_surfaces_checkin_from_account_page(self) -> None:
        """签到发生在账号页（批量签到）时，任务面板也要显示上次结果。"""
        self._seed(checkin={'last_at': 1700000000,
                            'last_result': '签到成功 +5',
                            'already': True,
                            'earned_credit': 500,
                            'earned_at': 1700000005,
                            'month_points': 1500,
                            'total_times': 3},
                   points={'left': 120, 'at': 1700000000})

        async def empty_tasks(cookie, **kwargs):
            return {'tasks': [], 'groups': []}

        async def empty_draw(cookie, **kwargs):
            return {'remaining_draws': 0, 'prizes': [], 'my_prizes': [],
                    'winning_records': []}

        async def empty_invite(cookie, **kwargs):
            return {'invitation_code': '', 'type': '', 'created_at': 0,
                    'invite_message': ''}

        async def empty_count(cookie, **kwargs):
            return {'invited_count': 0, 'total_points': 0}

        with mock.patch.object(client, 'tasks', new=empty_tasks), \
                mock.patch.object(client, 'draw_status', new=empty_draw), \
                mock.patch.object(client, 'invitation_code', new=empty_invite), \
                mock.patch.object(client, 'invited_count', new=empty_count):
            out = asyncio.run(self.adapter.task_status('dm_1'))

        self.assertTrue(out['checkin']['ok'])
        self.assertTrue(out['checkin']['already'])
        self.assertEqual(out['checkin']['balance'], 120)
        self.assertIn('签到成功', out['checkin']['message'])
        # 账号页签到留下的到账额 / 统计要原样带给任务面板。
        self.assertEqual(out['checkin']['earned_credit'], 500)
        self.assertEqual(out['checkin']['earned_at'], 1700000005)
        self.assertEqual(out['checkin']['month_points'], 1500)
        self.assertEqual(out['checkin']['total_times'], 3)

    def test_task_status_falls_back_to_cache_when_all_reads_fail(self) -> None:
        cache = {
            'tasks': [{'task_id': 'old', 'title': '缓存任务'}],
            'taskGroups': [], 'draw': {'remaining_draws': 1},
            'invite': {'invitation_code': 'OLD'}, 'syncedAt': 1700000000,
        }
        self._seed(taskCache=cache)

        async def boom(*args, **kwargs):
            raise PlatformError('登录态已失效', status=401, code='login_expired')

        with mock.patch.object(client, 'tasks', new=boom), \
                mock.patch.object(client, 'draw_status', new=boom), \
                mock.patch.object(client, 'invitation_code', new=boom), \
                mock.patch.object(client, 'invited_count', new=boom):
            out = asyncio.run(self.adapter.task_status('dm_1'))

        self.assertEqual(out['tasks'][0]['task_id'], 'old')
        self.assertEqual(out['draw']['remaining_draws'], 1)
        self.assertEqual(out['synced_at'], 1700000000)
        self.assertEqual(len(out['errors']), 4)

    def test_complete_tasks_auto_runs_and_treats_410121_as_done(self) -> None:
        self._seed()
        tasks_data = {
            'tasks': [
                {'task_id': 't1', 'task_type': 'QUERY_INPUT', 'title': '提问',
                 'auto': True, 'done': False, 'repeat_count': 1,
                 'completed_count': 0},
                {'task_id': 't2', 'task_type': 'QUERY_INPUT', 'title': '再问',
                 'auto': True, 'done': False, 'repeat_count': 1,
                 'completed_count': 0},
                {'task_id': 't3', 'task_type': 'PC_PUSH', 'title': '推送到桌面',
                 'auto': False, 'done': False, 'repeat_count': 1,
                 'completed_count': 0},
            ],
            'groups': [],
        }
        sent: list[str] = []

        async def fake_tasks(cookie, **kwargs):
            return tasks_data

        async def fake_complete(cookie, task_id, **kwargs):
            if task_id == 't2':
                raise PlatformError('该任务次数已发放', status=502,
                                    code='web_biz_failed',
                                    payload={'code': C.TASK_ALREADY_GRANTED_CODE})
            return {'result': {'reward_count': 1, 'reward_points': 100}}

        async def fake_query(account, task, **kwargs):
            sent.append(task['task_id'])

        with mock.patch.object(client, 'tasks', new=fake_tasks), \
                mock.patch.object(client, 'complete_task', new=fake_complete), \
                mock.patch.object(self.adapter, '_send_task_query', new=fake_query):
            out = asyncio.run(self.adapter.run_task('dm_1', 'complete_task'))

        self.assertEqual(sent, ['t1', 't2'], '两条自动任务各先发一条消息')
        self.assertEqual(out['done_count'], 2)
        self.assertEqual(out['already_count'], 1)
        self.assertEqual(out['fail_count'], 0, '一键完成只跑可自动任务，跳过的不算失败')
        by_id = {item['task_id']: item for item in out['results']}
        self.assertTrue(by_id['t1']['ok'])
        self.assertTrue(by_id['t2']['already'])
        self.assertNotIn('t3', by_id, '需要客户端的任务不发起完成请求')

    def test_complete_task_not_in_window_is_skipped_not_failed(self) -> None:
        """业务码 1000 + NotInCurrentWindow：跳过、不重试、不计失败。"""
        self._seed()

        async def fake_tasks(cookie, **kwargs):
            return {'tasks': [
                {'task_id': 't1', 'task_type': 'QUERY_INPUT', 'title': '提问',
                 'auto': True, 'done': False, 'repeat_count': 1,
                 'completed_count': 0},
            ], 'groups': []}

        attempts: list[int] = []

        async def fake_complete(cookie, task_id, **kwargs):
            attempts.append(1)
            raise PlatformError('GrowthPlanTask/NotInCurrentWindow', status=502,
                                code='web_biz_failed',
                                payload={'code': 1000,
                                         'message': 'GrowthPlanTask/NotInCurrentWindow'})

        async def fake_query(account, task, **kwargs):
            return None

        with mock.patch.object(client, 'tasks', new=fake_tasks), \
                mock.patch.object(client, 'complete_task', new=fake_complete), \
                mock.patch.object(self.adapter, '_send_task_query', new=fake_query):
            out = asyncio.run(self.adapter.run_task('dm_1', 'complete_task'))

        self.assertEqual(len(attempts), 1, '业务拒绝不重试')
        self.assertEqual(out['fail_count'], 0)
        self.assertEqual(out['skipped_count'], 1)
        self.assertEqual(out['done_count'], 0)
        item = out['results'][0]
        self.assertTrue(item['skipped'])
        self.assertTrue(item['not_in_window'])
        self.assertFalse(item['ok'])
        self.assertIn('时间窗', out['message'])
        self.assertNotIn('需手动', out['message'])

    def test_chat_applies_strict_body_fix_before_sending(self) -> None:
        """tools schema / tool_calls.arguments / 消息 name 的严格修形在出网前生效。"""
        self._seed()
        captured: dict = {}

        async def fake_token(cookie, **kwargs):
            return {'token': 't', 'expired_at': '2099-01-01T00:00:00Z'}

        async def fake_chat(token, body, **kwargs):
            captured.update(body)
            return {'choices': []}

        long_name = 'x' * 200
        with mock.patch.object(client, 'fetch_token', new=fake_token), \
                mock.patch.object(client, 'chat', new=fake_chat):
            asyncio.run(self.adapter.chat('kimi-k31', {
                'messages': [
                    {'role': 'user', 'name': long_name, 'content': 'hi'},
                    {'role': 'assistant', 'content': '',
                     'tool_calls': [{'id': 'c1', 'type': 'function',
                                     'function': {'name': 'f',
                                                  'arguments': {'a': 1}}}]},
                ],
                'tools': [{'type': 'function', 'function': {
                    'name': 'f', 'description': 'd',
                    'parameters': {'properties': {'q': {'type': 'string'}}},
                }}],
                'tool_choice': 'required',
                'parallel_tool_calls': True,
            }))

        self.assertEqual(captured['tools'][0]['function']['parameters']['type'],
                         'object')
        self.assertNotIn('parallel_tool_calls', captured)
        self.assertEqual(captured['tool_choice'], 'required')
        self.assertTrue(captured['messages'][0]['name'].startswith('x'))
        self.assertEqual(len(captured['messages'][0]['name']), 128)
        self.assertEqual(
            captured['messages'][1]['tool_calls'][0]['function']['arguments'],
            '{"a":1}')
        self.assertIsNone(captured['messages'][1]['content'])

    def test_sync_action_is_read_only(self) -> None:
        """「刷新」不能顺手签到：sync 只读面板，不产生写请求。"""
        self._seed()
        reads: list[str] = []

        async def fake_tasks(cookie, **kwargs):
            reads.append('tasks')
            return {'tasks': [], 'groups': []}

        async def fake_draw(cookie, **kwargs):
            reads.append('draw')
            return {'remaining_draws': None, 'prizes': [], 'my_prizes': [],
                    'winning_records': []}

        async def fake_invite(cookie, **kwargs):
            reads.append('invite')
            return {'invitation_code': '', 'type': '', 'created_at': 0,
                    'invite_message': ''}

        async def fake_count(cookie, **kwargs):
            reads.append('count')
            return {'invited_count': 0, 'total_points': 0}

        async def forbidden(*args, **kwargs):
            raise AssertionError('sync 不应触发签到')

        with mock.patch.object(client, 'tasks', new=fake_tasks), \
                mock.patch.object(client, 'draw_status', new=fake_draw), \
                mock.patch.object(client, 'invitation_code', new=fake_invite), \
                mock.patch.object(client, 'invited_count', new=fake_count), \
                mock.patch.object(self.adapter, 'checkin', new=forbidden):
            out = asyncio.run(self.adapter.run_task('dm_1', 'sync'))

        self.assertTrue(out['ok'])
        self.assertEqual(out['action'], 'sync')
        self.assertEqual(sorted(reads), ['count', 'draw', 'invite', 'tasks'])

    def test_complete_tasks_without_auto_returns_message(self) -> None:
        self._seed()

        async def fake_tasks(cookie, **kwargs):
            return {'tasks': [
                {'task_id': 'i1', 'task_type': 'INVITATION', 'title': '邀请好友',
                 'auto': False, 'done': False, 'repeat_count': 20,
                 'completed_count': 2, 'manual_reason': 'invite'},
            ], 'groups': []}

        with mock.patch.object(client, 'tasks', new=fake_tasks):
            out = asyncio.run(self.adapter.run_task('dm_1', 'complete_task'))

        self.assertEqual(out['results'], [])
        self.assertEqual(out['new_count'], 0)
        self.assertEqual(out['auto_pending'], 0)
        self.assertEqual(out['task_total'], 1)
        self.assertIn('没有可自动完成', out['message'])

    def test_complete_task_explicit_manual_reports_reason(self) -> None:
        self._seed()

        async def fake_tasks(cookie, **kwargs):
            return {'tasks': [
                {'task_id': 'i1', 'task_type': 'INVITATION', 'title': '邀请好友',
                 'auto': False, 'done': False, 'repeat_count': 20,
                 'completed_count': 2, 'manual_reason': 'invite'},
            ], 'groups': []}

        async def fail_complete(*args, **kwargs):
            raise AssertionError('手动任务不该上报完成')

        with mock.patch.object(client, 'tasks', new=fake_tasks), \
                mock.patch.object(client, 'complete_task', new=fail_complete):
            out = asyncio.run(self.adapter.run_task(
                'dm_1', 'complete_task', task_id='i1'))

        item = out['results'][0]
        self.assertTrue(item['skipped'])
        self.assertEqual(item['manual_reason'], 'invite')
        self.assertIn('邀请好友', item['error'])
        self.assertEqual(out['skipped_count'], 1)
        self.assertEqual(out['new_count'], 0)

    def test_complete_task_retries_rate_limit_once(self) -> None:
        """一键完成是连续写请求；单条 429 应重试该条，而不是整批中断。"""
        self._seed()
        attempts: list[int] = []

        async def fake_tasks(cookie, **kwargs):
            return {'tasks': [
                {'task_id': 't1', 'task_type': 'QUERY_INPUT', 'title': '提问',
                 'auto': True, 'done': False, 'repeat_count': 1,
                 'completed_count': 0},
            ], 'groups': []}

        async def fake_complete(cookie, task_id, **kwargs):
            attempts.append(1)
            if len(attempts) == 1:
                raise PlatformError('请求过于频繁', status=429,
                                    code='rate_limited', retry_after=0)
            return {'result': {'reward_count': 1, 'reward_points': 100}}

        async def fake_query(account, task, **kwargs):
            return None

        with mock.patch.object(client, 'tasks', new=fake_tasks), \
                mock.patch.object(client, 'complete_task', new=fake_complete), \
                mock.patch.object(self.adapter, '_send_task_query', new=fake_query), \
                mock.patch('server.platforms.dumate.adapter.asyncio.sleep',
                           new=mock.AsyncMock()):
            out = asyncio.run(self.adapter.run_task('dm_1', 'complete_task'))

        self.assertEqual(len(attempts), 2, '429 后只重试当前任务一次')
        self.assertEqual(out['new_count'], 1)
        self.assertEqual(out['results'][0]['reward_points'], 100)

    def test_complete_task_does_not_retry_business_rejection(self) -> None:
        """410121 是业务结果（次数已发），不能当成 5xx 再打一次。"""
        self._seed()
        attempts: list[int] = []

        async def fake_tasks(cookie, **kwargs):
            return {'tasks': [
                {'task_id': 't1', 'task_type': 'QUERY_INPUT', 'title': '提问',
                 'auto': True, 'done': False, 'repeat_count': 1,
                 'completed_count': 0},
            ], 'groups': []}

        async def fake_complete(cookie, task_id, **kwargs):
            attempts.append(1)
            raise PlatformError('该任务次数已发放', status=502,
                                code='web_biz_failed',
                                payload={'code': C.TASK_ALREADY_GRANTED_CODE})

        async def fake_query(account, task, **kwargs):
            return None

        with mock.patch.object(client, 'tasks', new=fake_tasks), \
                mock.patch.object(client, 'complete_task', new=fake_complete), \
                mock.patch.object(self.adapter, '_send_task_query', new=fake_query):
            out = asyncio.run(self.adapter.run_task('dm_1', 'complete_task'))

        self.assertEqual(len(attempts), 1)
        self.assertTrue(out['results'][0]['already'])
        self.assertEqual(out['already_count'], 1)
        self.assertEqual(out['new_count'], 0, 'already 不算本次新完成')

    def test_complete_tasks_rejects_unknown_task_id(self) -> None:
        self._seed()

        async def fake_tasks(cookie, **kwargs):
            return {'tasks': [], 'groups': []}

        with mock.patch.object(client, 'tasks', new=fake_tasks):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter.run_task(
                    'dm_1', 'complete_task', task_id='missing'))
        self.assertEqual(ctx.exception.code, 'task_not_found')

    def test_draw_uses_fresh_request_id_and_returns_prize(self) -> None:
        self._seed()
        keys: list[str] = []

        async def fake_status(cookie, **kwargs):
            return {'remaining_draws': 2, 'prizes': [], 'my_prizes': [],
                    'winning_records': []}

        async def fake_draw(cookie, request_id, **kwargs):
            keys.append(request_id)
            return {'draw_record_id': f'dr-{len(keys)}', 'remaining_draws': 1,
                    'prize_name': '会员 3 天', 'prize_type': 'VIRTUAL',
                    'prize': {'prize_name': '会员 3 天', 'prize_type': 'VIRTUAL'},
                    'raw': {}}

        with mock.patch.object(client, 'draw_status', new=fake_status), \
                mock.patch.object(client, 'draw', new=fake_draw):
            first = asyncio.run(self.adapter.run_task('dm_1', 'draw'))
            second = asyncio.run(self.adapter.run_task('dm_1', 'draw'))

        self.assertEqual(len(keys), 2)
        self.assertNotEqual(keys[0], keys[1], '幂等键必须每次新生成')
        self.assertEqual(first['prize_name'], '会员 3 天')
        self.assertFalse(first['needs_claim'])
        self.assertEqual(second['draw_record_id'], 'dr-2')

    def test_draw_rejects_empty_pool(self) -> None:
        self._seed()

        async def fake_status(cookie, **kwargs):
            return {'remaining_draws': 0, 'prizes': [], 'my_prizes': [],
                    'winning_records': []}

        async def fail_draw(*args, **kwargs):
            raise AssertionError('没有次数时不该请求上游')

        with mock.patch.object(client, 'draw_status', new=fake_status), \
                mock.patch.object(client, 'draw', new=fail_draw):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter.run_task('dm_1', 'draw'))
        self.assertEqual(ctx.exception.code, 'no_draws')

    def test_auto_draw_uses_all_draws_and_skips_empty_accounts(self) -> None:
        self._seed(uid='dm_1', cookie='BDUSS=one; BAIDUID=x')
        self._seed(uid='dm_2', cookie='BDUSS=two; BAIDUID=y')
        posts: list[str] = []

        async def fake_status(cookie, **kwargs):
            return {'remaining_draws': 2 if 'one' in cookie else 0,
                    'prizes': [], 'my_prizes': [], 'winning_records': []}

        async def fake_draw(cookie, request_id, **kwargs):
            posts.append(cookie)
            return {'draw_record_id': f'dr-{len(posts)}',
                    'remaining_draws': 1, 'prize_name': '积分',
                    'prize_type': 'VIRTUAL', 'prize': {}, 'raw': {}}

        with mock.patch.object(C, 'AUTO_DRAW_INTERVAL_SECONDS', 0), \
                mock.patch.object(C, 'AUTO_DRAW_ACCOUNT_INTERVAL_SECONDS', 0), \
                mock.patch.object(client, 'draw_status', new=fake_status), \
                mock.patch.object(client, 'draw', new=fake_draw):
            out = asyncio.run(self.adapter.auto_draw_all())

        self.assertTrue(out['ok'])
        self.assertEqual(out['accounts'], 2)
        self.assertEqual(out['drawn'], 2)
        self.assertEqual(out['skipped'], 1)
        self.assertEqual(out['failed'], 0)
        self.assertEqual(len(posts), 2)
        self.assertTrue(all('one' in cookie for cookie in posts),
                        '没有次数的账号不该请求抽奖接口')
        self.assertEqual(len(out['prizes']), 2)
        by_uid = {row['uid']: row for row in out['results']}
        self.assertEqual(by_uid['dm_1']['drawn'], 2)
        self.assertTrue(by_uid['dm_2']['skipped'])

    def test_auto_draw_isolates_account_failures(self) -> None:
        self._seed(uid='dm_1', cookie='BDUSS=bad; BAIDUID=x')
        self._seed(uid='dm_2', cookie='BDUSS=ok; BAIDUID=y')

        async def fake_status(cookie, **kwargs):
            if 'bad' in cookie:
                raise PlatformError('上游挂了', status=502, code='upstream')
            return {'remaining_draws': 1, 'prizes': [], 'my_prizes': [],
                    'winning_records': []}

        async def fake_draw(cookie, request_id, **kwargs):
            return {'draw_record_id': 'dr-1', 'remaining_draws': 0,
                    'prize_name': '积分', 'prize_type': 'VIRTUAL',
                    'prize': {}, 'raw': {}}

        with mock.patch.object(C, 'AUTO_DRAW_INTERVAL_SECONDS', 0), \
                mock.patch.object(C, 'AUTO_DRAW_ACCOUNT_INTERVAL_SECONDS', 0), \
                mock.patch.object(client, 'draw_status', new=fake_status), \
                mock.patch.object(client, 'draw', new=fake_draw):
            out = asyncio.run(self.adapter.auto_draw_all())

        self.assertFalse(out['ok'])
        self.assertEqual(out['failed'], 1)
        self.assertEqual(out['drawn'], 1, '一个号失败不能拖垮其它号')
        by_uid = {row['uid']: row for row in out['results']}
        self.assertFalse(by_uid['dm_1']['ok'])
        self.assertEqual(by_uid['dm_1']['code'], 'upstream')
        self.assertTrue(by_uid['dm_2']['ok'])

    def test_auto_draw_caps_runaway_remaining_count(self) -> None:
        self._seed()
        posts: list[str] = []

        async def fake_status(cookie, **kwargs):
            return {'remaining_draws': 99, 'prizes': [], 'my_prizes': [],
                    'winning_records': []}

        async def fake_draw(cookie, request_id, **kwargs):
            posts.append(request_id)
            return {'draw_record_id': f'dr-{len(posts)}',
                    'remaining_draws': 99, 'prize_name': '积分',
                    'prize_type': 'VIRTUAL', 'prize': {}, 'raw': {}}

        with mock.patch.object(C, 'AUTO_DRAW_MAX_PER_ACCOUNT', 5), \
                mock.patch.object(C, 'AUTO_DRAW_INTERVAL_SECONDS', 0), \
                mock.patch.object(client, 'draw_status', new=fake_status), \
                mock.patch.object(client, 'draw', new=fake_draw):
            out = asyncio.run(self.adapter.auto_draw_all())

        self.assertEqual(out['drawn'], 5)
        self.assertEqual(len(posts), 5, '上游返回异常大的次数时要按上限收住')

    def test_auto_draw_skips_disabled_and_cooling_accounts(self) -> None:
        self._seed(uid='dm_1', disabled=True)
        self._seed(uid='dm_2', coolingUntil=time.time() + 3600)

        async def fail_status(*args, **kwargs):
            raise AssertionError('停用 / 冷却账号不该被扫描')

        with mock.patch.object(client, 'draw_status', new=fail_status):
            out = asyncio.run(self.adapter.auto_draw_all())

        self.assertEqual(out['accounts'], 0)
        self.assertEqual(out['drawn'], 0)
        self.assertEqual(out['skipped'], 0)

    def test_draw_body_carries_uuid_in_both_keys(self) -> None:
        """网页 bundle 用 `x-bce-request-id`，参考实现用 `request_id`；两个都带。"""
        seen: dict = {}

        async def fake_web(method, path, cookie, *, proxy=None, timeout=20,
                           body=None, headers=None):
            seen.update({'method': method, 'path': path, 'body': body,
                         'headers': headers})
            return {'code': 0, 'result': {
                'draw_record_id': 'dr-1', 'remaining_draws': 2,
                'prize_name': '会员 3 天', 'prize_type': 'VIRTUAL'}}

        with mock.patch.object(client, '_web_json', new=fake_web):
            out = asyncio.run(client.draw('cookie', 'uuid-1'))

        self.assertEqual(seen['method'], 'POST')
        self.assertEqual(seen['path'], C.DRAW_PATH)
        self.assertEqual(seen['body']['x-bce-request-id'], 'uuid-1')
        self.assertEqual(seen['body']['request_id'], 'uuid-1')
        self.assertEqual(seen['body']['source'], 'pc')
        self.assertEqual(seen['headers'], {'X-Bce-Request-Id': 'uuid-1'},
                         '请求头也要带同一个幂等键（2026-12-17 实锤形状）')
        self.assertEqual(out['prize_name'], '会员 3 天')
        self.assertEqual(out['prize_type'], 'VIRTUAL')

    def test_draw_antibot_notice_is_not_missing_draw_record_id(self) -> None:
        """风控拦截的 200+notice 响应要报上游业务码，而不是「缺少 draw_record_id」。"""
        async def fake_web(method, path, cookie, **kwargs):
            return {'code': 0, 'message': '', 'success': True, 'result': {
                'notice': {
                    'type': 'toast',
                    'code': 'antibot_risk_blocked',
                    'message': '您的账号异常，奖励暂不发放，可点击申诉',
                }}}

        with mock.patch.object(client, '_web_json', new=fake_web):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(client.draw('cookie', 'uuid-1'))
        self.assertEqual(ctx.exception.code, 'antibot_risk_blocked')
        self.assertIn('账号异常', ctx.exception.message)

    def test_draw_accepts_record_id_alias(self) -> None:
        async def fake_web(method, path, cookie, **kwargs):
            return {'code': 0, 'result': {
                'record_id': 'dr-alias', 'remaining_draws': 1,
                'prize_name': '积分', 'prize_type': 'POINTS'}}

        with mock.patch.object(client, '_web_json', new=fake_web):
            out = asyncio.run(client.draw('cookie', 'uuid-1'))
        self.assertEqual(out['draw_record_id'], 'dr-alias')

    def test_normalize_task_uses_count_ratio_and_auto_types(self) -> None:
        done = client._normalize_task(
            {'task_id': 't1', 'task_type': 'QUERY_INPUT', 'title': '提问',
             'repeat_count': '2', 'completed_count': 2, 'reward_points': '100'},
            {'group_code': 'g1', 'group_name': '每日'})
        self.assertTrue(done['done'])
        self.assertTrue(done['auto'])
        self.assertEqual(done['repeat_count'], 2)
        self.assertEqual(done['reward_points'], 100)
        self.assertEqual(done['group_name'], '每日')

        pending = client._normalize_task(
            {'task_id': 't2', 'task_type': 'PC_PUSH', 'repeat_count': 0},
            {})
        self.assertEqual(pending['repeat_count'], 1, 'repeat_count 缺省按 1')
        self.assertFalse(pending['done'])
        self.assertFalse(pending['auto'], '需要客户端的任务不代跑')
        self.assertEqual(pending['manual_reason'], 'client')

        invite = client._normalize_task(
            {'task_id': 't3', 'task_type': 'INVITATION'}, {})
        self.assertEqual(invite['manual_reason'], 'invite',
                         '邀请类任务不能被提示成「去客户端完成」')
        renew = client._normalize_task(
            {'task_id': 't4', 'task_type': 'FIRST_PRO_AUTO_RENEW'}, {})
        self.assertEqual(renew['manual_reason'], 'subscription')
        self.assertEqual(done['manual_reason'], '', '可自动任务不需要手动原因')

    def test_draw_allows_when_remaining_is_unknown(self) -> None:
        """上游没回次数不等于 0 次：不能因此把抽奖按钮锁死。"""
        self._seed()

        async def fake_status(cookie, **kwargs):
            return {'remaining_draws': None, 'prizes': [], 'my_prizes': [],
                    'winning_records': []}

        async def fake_draw(cookie, request_id, **kwargs):
            return {'draw_record_id': 'dr-1', 'remaining_draws': 1,
                    'prize_name': '积分', 'prize_type': 'POINTS'}

        with mock.patch.object(client, 'draw_status', new=fake_status), \
                mock.patch.object(client, 'draw', new=fake_draw):
            out = asyncio.run(self.adapter.run_task('dm_1', 'draw'))
        self.assertEqual(out['draw_record_id'], 'dr-1')
        self.assertEqual(out['prize_name'], '积分')

    def test_draw_status_missing_count_stays_none(self) -> None:
        async def fake_web(method, path, cookie, *, proxy=None, timeout=20,
                           body=None):
            return {'code': 0, 'result': {'prizes': [], 'my_prizes': [],
                                          'winning_records': []}}

        with mock.patch.object(client, '_web_json', new=fake_web):
            out = asyncio.run(client.draw_status('cookie'))
        self.assertIsNone(out['remaining_draws'], '缺字段不能被读成 0 次')

    def test_bind_invite_rejects_own_code(self) -> None:
        self._seed()

        async def fake_invite(cookie, **kwargs):
            return {'invitation_code': 'MINE', 'type': '', 'created_at': 0,
                    'invite_message': ''}

        async def fail_redeem(*args, **kwargs):
            raise AssertionError('自己的邀请码不该发到上游')

        with mock.patch.object(client, 'invitation_code', new=fake_invite), \
                mock.patch.object(client, 'redeem_invitation_code',
                                  new=fail_redeem):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter.run_task(
                    'dm_1', 'bind_invite', invite_code='MINE'))
        self.assertEqual(ctx.exception.code, 'self_invite_code')

    def test_bind_invite_redeems_and_clears_credits(self) -> None:
        self._seed()
        self.adapter._credits['dm_1'] = (time.time() + 60, {'credits': 1})
        seen: dict = {}

        async def fake_invite(cookie, **kwargs):
            return {'invitation_code': 'MINE', 'type': '', 'created_at': 0,
                    'invite_message': ''}

        async def fake_redeem(cookie, code, **kwargs):
            seen['code'] = code
            return {'message': '领取成功，双方各得 2000 积分',
                    'notice': {'content': '领取成功'}, 'raw': {}}

        with mock.patch.object(client, 'invitation_code', new=fake_invite), \
                mock.patch.object(client, 'redeem_invitation_code',
                                  new=fake_redeem):
            out = asyncio.run(self.adapter.run_task(
                'dm_1', 'bind_invite', invite_code=' FRIEND '))

        self.assertEqual(seen['code'], 'FRIEND', '只 strip，不改大小写')
        self.assertEqual(out['invite_code'], 'FRIEND')
        self.assertIn('2000', out['desc'])
        self.assertNotIn('dm_1', self.adapter._credits)

    def test_claim_prize_requires_draw_record_id(self) -> None:
        self._seed()
        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(self.adapter.run_task('dm_1', 'claim_prize'))
        self.assertEqual(ctx.exception.code, 'missing_draw_record_id')

    def test_claim_prize_passes_contact_and_clears_credits(self) -> None:
        self._seed()
        self.adapter._credits['dm_1'] = (time.time() + 60, {'credits': 1})
        seen: dict = {}

        async def fake_claim(cookie, record, *, contact='', **kwargs):
            seen.update({'record': record, 'contact': contact})
            return {'result': {}, 'raw': {'code': 0}}

        with mock.patch.object(client, 'claim_prize', new=fake_claim):
            out = asyncio.run(self.adapter.run_task(
                'dm_1', 'claim_prize', draw_record_id='dr-9',
                contact=' 13800000000 '))

        self.assertEqual(seen, {'record': 'dr-9', 'contact': '13800000000'})
        self.assertTrue(out['ok'])
        self.assertEqual(out['action'], 'claim_prize')
        self.assertNotIn('dm_1', self.adapter._credits)

    def test_usage_collects_errors_without_raising(self) -> None:
        self._seed()

        async def fake_quota(cookie, **kwargs):
            raise PlatformError('登录态已失效', status=401,
                                code='login_expired')

        with mock.patch.object(client, 'quota_overview', new=fake_quota):
            out = asyncio.run(self.adapter.usage('dm_1'))
        self.assertIsNone(out['session_usage'])
        self.assertEqual(out['errors'][0]['code'], 'login_expired')

    # ── 网页登录 ──────────────────────────────────────────
    def test_web_login_is_enabled_and_wired(self) -> None:
        self.assertTrue(self.adapter.supports_web_login)
        with mock.patch.object(login, 'start',
                               return_value={'login_id': 'x',
                                             'status': 'pending'}) as starter:
            self.assertEqual(self.adapter.login_start()['login_id'], 'x')
        starter.assert_called_once_with()


class DumateLoginTest(unittest.TestCase):
    """扫码登录的纯离线部分：事件解析、兑换解析、会话状态机。"""

    def setUp(self) -> None:
        self._sessions = dict(login._sessions)
        login._sessions.clear()
        self.addCleanup(login._sessions.update, self._sessions)
        self.addCleanup(login._sessions.clear)

    def test_parse_exchange_reads_mixed_quote_body(self) -> None:
        body = ("{\"errInfo\":{\"no\":\"0\",\"msg\":\"\"},"
                "\"data\":{\"session\":{'bduss':'BDUSS-1','stoken':'ST-1',"
                "'ptoken':'PT-1'}}}")
        out = login.parse_exchange(body)
        self.assertEqual(out['bduss'], 'BDUSS-1')
        self.assertEqual(out['stoken'], 'ST-1')
        self.assertEqual(out['ptoken'], 'PT-1')

    def test_parse_exchange_reports_upstream_error(self) -> None:
        with self.assertRaises(PlatformError) as ctx:
            login.parse_exchange('{"errInfo":{"no":"12","msg":"验证信息已过期"}}')
        self.assertEqual(ctx.exception.code, 'qr_login_failed')
        self.assertIn('验证信息已过期', ctx.exception.message)

    def test_fetch_qrcode_inlines_png_for_csp(self) -> None:
        """二维码必须内联：面板的 CSP 只允许 self/data/blob 的图片。"""
        http = _QrHttp(json.dumps({'sign': 's1',
                                   'imgurl': '//passport.baidu.com/x.png'}),
                       b'\x89PNG\r\n\x1a\n')
        out = login.fetch_qrcode(http)
        self.assertEqual(out['sign'], 's1')
        self.assertTrue(out['qr'].startswith('data:image/png;base64,'))

    def test_fetch_qrcode_falls_back_to_url(self) -> None:
        http = _QrHttp(json.dumps({'sign': 's2',
                                   'imgurl': 'passport.baidu.com/x.png'}),
                       b'', fail=True)
        out = login.fetch_qrcode(http)
        self.assertEqual(out['qr'], 'https://passport.baidu.com/x.png')

    def test_exchange_falls_back_to_set_cookie(self) -> None:
        """兑换响应只下发 Set-Cookie（没有 BDUSS 字段）时也要接住。"""
        cookies = httpx.Cookies()
        cookies.set('BDUSS', 'jar-bduss', domain='.baidu.com', path='/')
        http = mock.Mock()
        http.get.return_value = _FakeResponse('{"errInfo":{"no":"12"}}')
        http.cookies = cookies
        out = login.exchange(http, 'temp')
        self.assertEqual(out['bduss'], 'jar-bduss')

    def test_poll_qrcode_accepts_object_channel(self) -> None:
        out = login.poll_qrcode(
            _FakeHttp('{"errno":0,"channel_v":{"status":0,"v":"t"}}'), 'sign')
        self.assertEqual(out, {'status': 'confirmed', 'token': 't'})

    def test_poll_qrcode_states(self) -> None:
        cases = [
            ('{"errno":1}', 'waiting', ''),
            ('{"errno":0,"channel_v":"{\\"status\\":1,\\"v\\":\\"t\\"}"}',
             'waiting', ''),
            ('{"errno":0,"channel_v":"{\\"status\\":0,\\"v\\":\\"temp-bduss\\"}"}',
             'confirmed', 'temp-bduss'),
            ('{"errno":0,"channel_v":"{\\"status\\":2}"}', 'expired', ''),
            ('this_is_callback({"errno":1})', 'waiting', ''),
        ]
        for text, status, token in cases:
            with self.subTest(text=text):
                out = login.poll_qrcode(_FakeHttp(text), 'sign')
                self.assertEqual(out['status'], status)
                self.assertEqual(out['token'], token)

    def test_cookie_header_prefers_more_specific_domain(self) -> None:
        cookies = httpx.Cookies()
        cookies.set('BDUSS', 'broad', domain='.baidu.com', path='/')
        cookies.set('BDUSS', 'specific', domain='.console.bce.baidu.com', path='/')
        cookies.set('bce-long-term-sessionid', 'session',
                    domain='.bce.baidu.com', path='/')
        header = login.cookie_header(cookies)
        self.assertIn('bce-long-term-sessionid=session', header)
        self.assertIn('BDUSS=specific', header)
        self.assertNotIn('BDUSS=broad', header)

    def test_session_lifecycle_without_network(self) -> None:
        with mock.patch.object(login, '_run'):
            view = login.start()
            login_id = view['login_id']
            self.assertEqual(view['status'], 'pending')
            self.assertEqual(view['realm'], 'cn')
            self.assertEqual(login.poll(login_id)['status'], 'pending')
            self.assertTrue(login.cancel(login_id))
        with self.assertRaises(PlatformError):
            login.poll(login_id)


class _FakeResponse:
    def __init__(self, text: str) -> None:
        self.text = text
        self.status_code = 200

    def json(self):
        return json.loads(self.text)


class _FakeHttp:
    def __init__(self, text: str) -> None:
        self._text = text

    def get(self, *args, **kwargs) -> _FakeResponse:
        return _FakeResponse(self._text)


class _QrImageResponse:
    def __init__(self, content: bytes) -> None:
        self.content = content
        self.status_code = 200
        self.headers = {'content-type': 'image/png'}


class _QrHttp:
    """第一次 GET 回二维码 JSON，第二次 GET 回图片（或抛错）。"""

    def __init__(self, payload: str, image: bytes, *, fail: bool = False) -> None:
        self._payload = payload
        self._image = image
        self._fail = fail

    def get(self, url, *args, **kwargs):
        if 'getqrcode' in str(url):
            return _FakeResponse(self._payload)
        if self._fail:
            raise httpx.ConnectError('no route')
        return _QrImageResponse(self._image)


class DumateBodyFixTest(unittest.TestCase):
    """严格请求体修形（对齐参考实现 dumate-body-fix.js 的规则与边界）。"""

    @staticmethod
    def _tool(name, parameters):
        return {'type': 'function', 'function': {
            'name': name, 'description': 'd', 'parameters': parameters}}

    def test_developer_role_normalized_to_system(self) -> None:
        body = {'messages': [
            {'role': 'developer', 'content': 'be strict'},
            {'role': 'user', 'content': 'hi'},
        ]}
        result = bodyfix.apply(body)
        self.assertTrue(result['changed'])
        self.assertEqual(body['messages'][0]['role'], 'system')
        self.assertEqual(body['messages'][0]['content'], 'be strict')
        self.assertEqual(body['messages'][1]['role'], 'user')

    def test_parameters_gets_object_type_and_bool_schema_degrades(self) -> None:
        body = {
            'tools': [
                self._tool('a', {'properties': {'q': {'type': 'string'}}}),
                self._tool('b', True),
                self._tool('c', None),
            ],
            'messages': [{'role': 'user', 'content': 'hi'}],
        }
        bodyfix.apply(body)
        for tool in body['tools']:
            self.assertEqual(tool['function']['parameters']['type'], 'object')
            self.assertIsInstance(tool['function']['parameters']['properties'],
                                  dict)
        self.assertEqual(
            body['tools'][0]['function']['parameters']['properties'],
            {'q': {'type': 'string'}})
        self.assertEqual(body['tools'][1]['function']['parameters'],
                         {'type': 'object', 'properties': {}})

    def test_nested_type_array_collapses_and_keeps_null_semantics(self) -> None:
        body = {'tools': [self._tool('a', {
            'type': 'object',
            'properties': {
                'x': {'type': ['string', 'null']},
                'y': {'type': ['null']},
                'z': {'anyOf': [{'type': 'string'}, {'type': 'null'}]},
            },
        })]}
        bodyfix.apply(body)
        props = body['tools'][0]['function']['parameters']['properties']
        self.assertEqual(props['x']['type'], 'string')
        self.assertEqual(props['y']['type'], 'null')
        self.assertNotIn('type', props['z'], '组合键不硬塞 type')
        self.assertEqual(len(props['z']['anyOf']), 2)

    def test_required_and_local_refs_inlined_before_defs_removed(self) -> None:
        body = {'tools': [self._tool('a', {
            'type': 'object',
            '$schema': 'http://json-schema.org/draft-07/schema#',
            'additionalProperties': False,
            '$defs': {
                'Box': {'type': 'object',
                        'properties': {'count': {'type': 'number'}}},
            },
            'properties': {
                'primary': {'$ref': '#/$defs/Box'},
                'sub': {'$ref': '#/$defs/Box/properties/count'},
                'keep': {'type': 'string'},
            },
            'required': ['keep', 'ghost', 123],
        })]}
        bodyfix.apply(body)
        params = body['tools'][0]['function']['parameters']
        self.assertNotIn('$defs', params)
        self.assertNotIn('$schema', params)
        self.assertEqual(params['properties']['primary']['properties'],
                         {'count': {'type': 'number'}})
        self.assertEqual(params['properties']['sub']['type'], 'number')
        self.assertEqual(params['required'], ['keep'])

    def test_empty_tools_and_dangling_tool_choice_are_removed(self) -> None:
        first = {'tools': [], 'tool_choice': 'required', 'messages': []}
        bodyfix.apply(first)
        self.assertNotIn('tools', first)
        self.assertNotIn('tool_choice', first)

        none = {'tools': [], 'tool_choice': 'none', 'messages': []}
        bodyfix.apply(none)
        self.assertEqual(none['tool_choice'], 'none')

        auto = {'tools': [], 'tool_choice': 'auto', 'messages': []}
        bodyfix.apply(auto)
        self.assertEqual(auto['tool_choice'], 'auto')

        dangling = {'tool_choice': {'type': 'function',
                                    'function': {'name': 'missing'}},
                    'messages': []}
        bodyfix.apply(dangling)
        self.assertNotIn('tool_choice', dangling)

        with_tools = {
            'tools': [self._tool('ok', {'type': 'object', 'properties': {}})],
            'tool_choice': {'type': 'function',
                            'function': {'name': 'missing'}},
            'messages': [],
        }
        bodyfix.apply(with_tools)
        self.assertNotIn('tool_choice', with_tools)

    def test_flat_tool_shape_normalized_and_unnamed_dropped(self) -> None:
        body = {'tools': [
            {'type': 'function', 'name': 'flat', 'description': 'x',
             'parameters': {'type': 'object',
                            'properties': {'a': {'type': 'string'}}}},
            {'type': 'function', 'function': {'description': 'no-name'}},
        ], 'messages': []}
        bodyfix.apply(body)
        self.assertEqual(len(body['tools']), 1)
        self.assertEqual(body['tools'][0]['function']['name'], 'flat')
        self.assertEqual(
            body['tools'][0]['function']['parameters']['properties'],
            {'a': {'type': 'string'}})

    def test_tool_call_arguments_become_strings_and_content_null(self) -> None:
        body = {'messages': [
            {'role': 'assistant', 'content': '',
             'tool_calls': [{'id': 'c1', 'type': 'function',
                             'function': {'name': 'f',
                                          'arguments': {'a': 1}}}]},
            {'role': 'assistant', 'content': '',
             'tool_calls': [{'id': 'c2', 'type': 'function',
                             'function': {'name': 'f', 'arguments': ''}}]},
            {'role': 'assistant', 'content': '你好',
             'tool_calls': [{'id': 'c3', 'type': 'function',
                             'function': {'name': 'f',
                                          'arguments': '{"x":1}'}}]},
        ]}
        bodyfix.apply(body)
        self.assertEqual(
            body['messages'][0]['tool_calls'][0]['function']['arguments'],
            '{"a":1}')
        self.assertIsNone(body['messages'][0]['content'])
        self.assertEqual(
            body['messages'][1]['tool_calls'][0]['function']['arguments'], '{}')
        self.assertEqual(body['messages'][2]['content'], '你好',
                         '有正文的 assistant 轮不动')

    def test_message_name_clamped_with_stable_hash_tool_name_untouched(self) -> None:
        long1 = 'x' * 200
        long2 = 'x' * 199 + 'y'
        body = {
            'tools': [self._tool('x' * 180,
                                 {'type': 'object', 'properties': {}})],
            'messages': [
                {'role': 'user', 'name': long1, 'content': 'hi'},
                {'role': 'assistant', 'content': None,
                 'tool_calls': [{'id': 'c', 'type': 'function',
                                 'function': {'name': long1,
                                              'arguments': '{}'}}]},
                {'role': 'user', 'name': long2, 'content': 'yo'},
            ],
        }
        bodyfix.apply(body)
        self.assertEqual(body['tools'][0]['function']['name'], 'x' * 180,
                         '工具声明名不截断（改名会让客户端不认）')
        first = body['messages'][0]['name']
        self.assertEqual(len(first), 128)
        self.assertRegex(first, r'^x+_[0-9a-f]{8}$')
        self.assertEqual(
            body['messages'][1]['tool_calls'][0]['function']['name'], first)
        self.assertNotEqual(body['messages'][2]['name'], first,
                            '尾字符不同 → 哈希后缀不同')
        self.assertIsNone(bodyfix.clamp_name(first), '幂等')

    def test_valid_body_unchanged_and_malformed_inputs_do_not_raise(self) -> None:
        valid = {
            'model': 'model-text',
            'messages': [{'role': 'user', 'content': 'hi'}],
            'tools': [self._tool('read_file', {
                'type': 'object',
                'properties': {'path': {'type': 'string'}},
                'required': ['path'],
            })],
        }
        snapshot = json.dumps(valid, ensure_ascii=False, sort_keys=True)
        result = bodyfix.apply(valid)
        self.assertFalse(result['changed'])
        self.assertEqual(json.dumps(valid, ensure_ascii=False, sort_keys=True),
                         snapshot)
        for bad in (None, 'x', []):
            self.assertEqual(bodyfix.apply(bad),
                             {'changed': False, 'dropped': []})

    def test_apply_does_not_mutate_shared_nested_objects(self) -> None:
        original_msg = {'role': 'user', 'name': 'y' * 200, 'content': 'hi'}
        original_params = {'properties': {'q': {'type': ['string', 'null']}}}
        original_tool = {'type': 'function', 'function': {
            'name': 'f', 'description': 'd', 'parameters': original_params}}
        body = {'messages': [original_msg], 'tools': [original_tool]}
        result = bodyfix.apply(body)
        self.assertTrue(result['changed'])
        self.assertEqual(original_msg['name'], 'y' * 200)
        self.assertEqual(original_params['properties']['q']['type'],
                         ['string', 'null'])
        self.assertEqual(len(body['messages'][0]['name']), 128)
        self.assertEqual(
            body['tools'][0]['function']['parameters']['properties']['q']['type'],
            'string')


if __name__ == '__main__':
    unittest.main()
