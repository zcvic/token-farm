"""魔搭 ModelScope 平台：存储、协议、目录、签到 / 余额与适配器策略。

全部离线：上游请求都替换成假实现，**不发出任何真实网络请求**。

钉住的关键事实（2026-12 核对官方接口与社区实现）：

  · 国内站 (`modelscopecn/`) 与国际站 (`modelscopeai/`) 凭据不通用，按 region
    分池、目录按区缓存；旧式 `modelscope/` 与 `modelscopecom/` 继续兼容；
  · 模型 ID 带命名空间且大小写敏感，`/v1/models` 只有 ID，元数据来自实测
    快照，未知 ID 不猜；图片生成模型与失效模型不进对话目录；
  · 登录接口调用即触发签到，但必须账单 `EARN` 流水核对到账，不能拿 200
    当成功；
  · 401 可能是「未绑定阿里云」（不标过期）或令牌失效；403 是风控（不冻号）；
    404 是模型 ID 写错（不换号重试）；429 带 `Retry-After` 冷却。
"""
from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from server import config, db
from server.platforms import registry
from server.platforms.base import ChatContext, PlatformError
from server.platforms.modelscope import adapter as ms_singleton
from server.platforms.modelscope import catalog, client, constants as C, store
from server.platforms.modelscope.adapter import ModelscopeAdapter

_TOKEN = 'ms-0123456789abcdef'
_TOKEN_B = 'ms-abcdef0123456789'


def _seed(adapter: ModelscopeAdapter, token: str = _TOKEN, *,
          realm: str = 'cn', uid: str | None = None, **extra) -> str:
    resolved = uid or store.derive_uid(realm, token)
    data = {'uid': resolved, 'realm': realm, 'apiKey': token,
            'loginState': '正常'}
    data.update(extra)
    store.save_account(data)
    return resolved


class _FakeLines:
    def __init__(self, lines: list[str]) -> None:
        self._lines = lines
        self.closed = False

    async def aiter_lines(self):
        for line in self._lines:
            yield line

    async def aclose(self) -> None:
        self.closed = True


class _FakeStream:
    def __init__(self, lines: list[str]) -> None:
        self.lines = _FakeLines(lines)
        self.closed = False

    def aiter_lines(self):
        return self.lines.aiter_lines()

    async def aclose(self) -> None:
        self.closed = True


class ModelscopeStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)

    def test_normalize_token_variants(self) -> None:
        for raw in (
            _TOKEN,
            f'  {_TOKEN}  ',
            f'Bearer {_TOKEN}',
            f'authorization: Bearer {_TOKEN}',
            f'Cookie: m_session_id={_TOKEN}; other=1',
            f'm_session_id={_TOKEN}',
            f'{_TOKEN}; path=/',
            f'"{_TOKEN}"',
        ):
            with self.subTest(raw=raw):
                self.assertEqual(store.normalize_token(raw), _TOKEN)

    def test_split_key_and_web_cookie(self) -> None:
        session = 'eyJhbGciOiJIUzI1NiJ9.eyJ1aWQiOjF9.sig'
        # 网页登录态不是访问令牌：当 Cookie 存，不能拿去当 Bearer。
        self.assertEqual(store.normalize_key(f'm_session_id={session}; xsrf=x'),
                         '')
        self.assertEqual(store.normalize_cookie(f'm_session_id={session}; xsrf=x'),
                         f'm_session_id={session}; xsrf=x')
        self.assertEqual(store.normalize_cookie(session),
                         f'm_session_id={session}')
        # 裸会话值尾部带 base64url 填充 `=` 仍要补回 Cookie 名。
        padded = 'eyJhbGciOiJIUzI1NiJ9.eyJ1aWQiOjF9.sig='
        self.assertEqual(store.normalize_cookie(padded),
                         f'm_session_id={padded}')
        # 不带 m_session_id 的整段 Cookie 原样保留。
        self.assertEqual(store.normalize_cookie('session=abc; other=1'),
                         'session=abc; other=1')
        # `m_session_id` 里本来就是 `ms-...` 令牌：归访问令牌。
        self.assertEqual(store.normalize_key(f'Cookie: m_session_id={_TOKEN}; q=1'),
                         _TOKEN)
        self.assertEqual(store.normalize_cookie(f'm_session_id={_TOKEN}; q=1'),
                         '')
        self.assertEqual(store.split_credential(f'm_session_id={_TOKEN}; q=1'),
                         (_TOKEN, ''))
        # 同值在不同区域必须派生不同 uid。
        self.assertNotEqual(store.derive_uid('cn', f'm_session_id={session}'),
                            store.derive_uid('global', f'm_session_id={session}'))

    def test_normalize_realm_aliases(self) -> None:
        for value in ('cn', 'china', 'modelscope.cn', '国内版', ''):
            self.assertEqual(store.normalize_realm(value), 'cn')
        for value in ('global', 'intl', 'international', 'ai', 'com',
                      'modelscope.ai', '海外'):
            self.assertEqual(store.normalize_realm(value), 'global')

    def test_derive_uid_isolated_by_realm(self) -> None:
        cn = store.derive_uid('cn', _TOKEN)
        ai = store.derive_uid('global', _TOKEN)
        self.assertTrue(cn.startswith('ms_'))
        self.assertTrue(ai.startswith('ms_'))
        self.assertNotEqual(cn, ai)
        self.assertEqual(cn, store.derive_uid('cn', f'Bearer {_TOKEN}'))
        self.assertEqual(ai, store.derive_uid('intl', f'm_session_id={_TOKEN}'))

    def test_public_account_exposes_realm_and_hides_token(self) -> None:
        saved = store.save_account({
            'uid': 'ms_1', 'realm': 'global', 'apiKey': _TOKEN})
        public = store.public_account(saved)
        dumped = json.dumps(public, ensure_ascii=False)
        self.assertNotIn(_TOKEN, dumped)
        self.assertEqual(public['realm'], 'global')
        self.assertEqual(public['realm_label'], '国际站')
        self.assertTrue(public['has_api_key'])


class ModelscopeCatalogTest(unittest.TestCase):
    def test_normalize_preserves_case_namespace_and_filters(self) -> None:
        rows = catalog.normalize([
            {'id': 'Qwen/Qwen3.5-27B'},
            {'id': 'qwen/qwen3.5-27b'},
            {'id': 'Qwen/Qwen-Image-Edit'},
            {'id': 'stepfun-ai/Step-3.5-Flash'},
            {'id': 'custom/Unknown-Model', 'task': 'image-generation'},
            {'id': 'Owner/Unknown-Model'},
            '',
        ], realm='cn')
        by_lower = {m['id'].lower(): m for m in rows}
        self.assertEqual(set(by_lower), {
            'qwen/qwen3.5-27b', 'owner/unknown-model'})
        known = by_lower['qwen/qwen3.5-27b']
        self.assertEqual(known['id'], 'Qwen/Qwen3.5-27B')
        self.assertEqual(known['context_length'], 258048)
        self.assertEqual(known['rate'], 1)
        self.assertEqual(known['modalities'], ['text', 'image'])
        unknown = by_lower['owner/unknown-model']
        self.assertEqual(unknown['id'], 'Owner/Unknown-Model')
        self.assertEqual(unknown['context_length'], 0)
        self.assertIsNone(unknown['rate'])
        self.assertFalse(unknown['reasoning'])
        self.assertEqual(unknown['reasoning_efforts'], [])

    def test_rate_of_known_and_unknown_never_guesses(self) -> None:
        self.assertEqual(catalog.rate_of('Qwen/Qwen3.5-27B', 'cn'), 1)
        self.assertEqual(catalog.rate_of('qwen/qwen3.5-27b', 'cn'), 1)
        self.assertEqual(catalog.rate_of('ZhipuAI/GLM-4.7-Flash', 'cn'), None)
        self.assertEqual(
            catalog.rate_of('Qwen/Qwen3.5-397B-A17B', 'global'), None)
        self.assertEqual(catalog.rate_of('nobody/unknown', 'cn'), None)

    def test_default_models_per_realm(self) -> None:
        cn_ids = {m['id'] for m in catalog.default_models('cn')}
        global_ids = {m['id'] for m in catalog.default_models('global')}
        self.assertIn('Qwen/Qwen3.5-27B', cn_ids)
        self.assertIn('ZhipuAI/GLM-5.2', cn_ids)
        self.assertNotIn('ZhipuAI/GLM-5.2', global_ids)
        self.assertIn('zai-org/GLM-5.2', global_ids)
        self.assertNotIn('Qwen/Qwen-Image-Edit', cn_ids)
        self.assertNotIn('stepfun-ai/Step-3.5-Flash', global_ids)


class ModelscopeClientTest(unittest.TestCase):
    def test_error_classification(self) -> None:
        with self.assertRaises(PlatformError) as caught:
            raise client._error(
                401, '{"Message":"Please bind your Alibaba Cloud account before use"}',
                {'Message': 'Please bind your Alibaba Cloud account before use'},
                what='魔搭对话', secret=_TOKEN, realm='cn')
        self.assertEqual(caught.exception.code, 'aliyun_unbound')
        self.assertEqual(caught.exception.status, 401)

        with self.assertRaises(PlatformError) as caught:
            raise client._error(401, '{"message":"invalid token"}',
                                {'message': 'invalid token'},
                                what='魔搭对话', secret=_TOKEN, realm='cn')
        self.assertEqual(caught.exception.code, 'login_expired')
        self.assertIn('国内站', caught.exception.message)

        with self.assertRaises(PlatformError) as caught:
            raise client._error(403, '{"message":"risk"}', {'message': 'risk'},
                                what='魔搭对话', secret=_TOKEN, realm='cn')
        self.assertEqual(caught.exception.code, 'risk_control')
        self.assertEqual(caught.exception.status, 403)

        with self.assertRaises(PlatformError) as caught:
            raise client._error(404, '{"message":"model not found"}',
                                {'message': 'model not found'},
                                what='魔搭对话', secret=_TOKEN, realm='cn')
        self.assertEqual(caught.exception.code, 'model_not_found')

        with self.assertRaises(PlatformError) as caught:
            raise client._error(429, '{"message":"slow down"}',
                                {'message': 'slow down'},
                                what='魔搭对话', secret=_TOKEN, realm='cn',
                                retry_after=37)
        self.assertEqual(caught.exception.code, 'rate_limited')
        self.assertEqual(caught.exception.retry_after, 37)

        with self.assertRaises(PlatformError) as caught:
            raise client._error(402, '{"message":"no credits"}',
                                {'message': 'no credits'},
                                what='魔搭对话', secret=_TOKEN, realm='cn')
        self.assertEqual(caught.exception.code, 'credits_exhausted')

        with self.assertRaises(PlatformError) as caught:
            raise client._error(503, 'upstream exploded', None,
                                what='魔搭对话', secret=_TOKEN, realm='cn')
        self.assertEqual(caught.exception.code, 'upstream_error')
        self.assertEqual(caught.exception.status, 502)

    def test_error_message_masks_secret(self) -> None:
        with self.assertRaises(PlatformError) as caught:
            raise client._error(
                401, f'{{"message":"bad token {_TOKEN}"}}',
                {'message': f'bad token {_TOKEN}'},
                what='魔搭对话', secret=_TOKEN, realm='cn')
        self.assertNotIn(_TOKEN, caught.exception.message)

    def test_envelope_ok_shapes(self) -> None:
        self.assertTrue(client._envelope_ok({'Success': True, 'Code': 200}))
        self.assertTrue(client._envelope_ok({'success': True, 'code': 200}))
        self.assertFalse(client._envelope_ok({'Success': False, 'Code': 403}))
        self.assertFalse(client._envelope_ok({'code': 500}))
        self.assertTrue(client._envelope_ok({'Data': {'x': 1}}))

    def test_parse_models_keeps_case(self) -> None:
        rows = client._parse_models({'data': [
            {'id': 'Qwen/Qwen3.5-27B'}, {'id': 'qwen/qwen3.5-27b'},
            {'id': 'zai-org/GLM-5.2'}]})
        self.assertEqual([r['id'] for r in rows],
                         ['Qwen/Qwen3.5-27B', 'zai-org/GLM-5.2'])

    def test_iter_chunks_parses_sse_and_skips_keepalive(self) -> None:
        response = _FakeLines([
            ': keepalive',
            '',
            'data: {"id":"1","choices":[{"delta":{"role":"assistant"}}]}',
            '',
            'data: [DONE]',
            '',
        ])

        async def collect():
            return [chunk async for chunk in client.iter_chunks(response)]

        chunks = asyncio.run(collect())
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0]['id'], '1')

    def test_balance_falls_back_from_bearer_to_cookie(self) -> None:
        calls: list[tuple[str, str]] = []

        async def fake_web_get(realm, path, token, what, *, auth='cookie',
                               **kwargs):
            calls.append((realm, auth))
            if auth == 'bearer':
                raise PlatformError('bearer rejected', status=401)
            return {'Code': 200, 'Success': True, 'Data': {
                'available_balance': 12.5, 'total_balance': 20,
                'frozen_amount': 1.5}}

        with mock.patch.object(client, '_web_get', new=fake_web_get):
            data = asyncio.run(client.balance('cn', _TOKEN))
        self.assertEqual(calls, [('cn', 'bearer'), ('cn', 'cookie')])
        self.assertEqual(data, {'available': 12.5, 'total': 20, 'frozen': 1.5})

    def test_daily_earnings_filters_rule_and_beijing_day(self) -> None:
        day = '2026-12-14'
        rows = [
            {'type': 'EARN', 'rule_key': 'daily_active',
             'gmt_created': f'{day} 08:00:00', 'total_amount': 200,
             'title': '每日活跃'},
            {'type': 'EARN', 'rule_key': 'aliyun_bindlogin',
             'gmt_created': f'{day} 09:00:00', 'total_amount': 50,
             'title': '绑定阿里云'},
            {'type': 'EARN', 'rule_key': 'invite',
             'gmt_created': f'{day} 09:00:00', 'total_amount': 999},
            {'type': 'SPEND', 'rule_key': 'daily_active',
             'gmt_created': f'{day} 09:00:00', 'total_amount': -10},
            {'type': 'EARN', 'rule_key': 'daily_active',
             'gmt_created': '2026-12-13 23:00:00', 'total_amount': 200},
        ]

        async def fake_transactions(realm, token, *, page=1, page_size=50,
                                    **kwargs):
            return rows if page == 1 else []

        with mock.patch.object(client, 'transactions',
                               new=fake_transactions):
            out = asyncio.run(client.daily_earnings('cn', _TOKEN, day))
        self.assertTrue(out['found'])
        self.assertEqual(out['credit'], 250)
        self.assertEqual(out['rules'], ['daily_active', 'aliyun_bindlogin'])
        self.assertEqual(out['titles'], ['每日活跃', '绑定阿里云'])

    def test_web_get_rejects_failed_envelope(self) -> None:
        async def fake_request(*args, **kwargs):
            return {'Code': 403, 'Success': False, 'Message': 'forbidden'}

        with mock.patch.object(client, '_request', new=fake_request):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(client.login_info('cn', _TOKEN))
        self.assertEqual(caught.exception.code, 'bad_upstream')

    def test_cookie_headers_forwards_whole_cookie_and_xsrf(self) -> None:
        full = 'm_session_id=session-value; xsrf=shake-value; other=1'
        headers = client._cookie_headers(full)
        self.assertEqual(headers['Cookie'], full)
        self.assertEqual(headers['X-XSRF-TOKEN'], 'shake-value')
        # `ms-...` 令牌仍按 `m_session_id` 发送，不凭空多出 XSRF 头。
        headers = client._cookie_headers(_TOKEN)
        self.assertEqual(headers['Cookie'], f'm_session_id={_TOKEN}')
        self.assertNotIn('X-XSRF-TOKEN', headers)

    def test_discover_key_sync_prefers_api_inference_and_skips_expired(self) \
            -> None:
        rows = [
            {'SdkTokenName': 'write', 'SdkToken': _TOKEN, 'Scope': 'write'},
            {'SdkTokenName': 'infer', 'SdkToken': _TOKEN_B,
             'Scope': 'api-inference'},
            {'SdkTokenName': 'dead', 'SdkToken': 'ms-deadbeef00',
             'Scope': 'api-inference',
             'ExpiresAt': '2001-01-01T00:00:00Z'},
        ]
        calls: list[tuple[str, str]] = []

        def fake_tokens(realm, credential, *, proxy, timeout):
            calls.append((realm, credential))
            return rows

        def fake_create(*args, **kwargs):
            raise AssertionError('已有可用令牌，不应再新建')

        with mock.patch.object(client, '_sync_tokens', new=fake_tokens), \
                mock.patch.object(client, '_sync_create_token',
                                  new=fake_create):
            key = client.discover_key_sync('cn', 'm_session_id=sess; xsrf=x')
        self.assertEqual(key, _TOKEN_B)
        self.assertEqual(calls, [('cn', 'm_session_id=sess; xsrf=x')])

    def test_discover_key_sync_creates_token_when_none_exists(self) -> None:
        seen = {'created': False, 'name': '', 'scope': ''}

        def fake_tokens(realm, credential, *, proxy, timeout):
            if not seen['created']:
                return []
            return [{'SdkTokenName': seen['name'], 'SdkToken': _TOKEN,
                     'Scope': seen['scope']}]

        def fake_create(realm, credential, *, name, scope, proxy, timeout):
            seen.update({'created': True, 'name': name, 'scope': scope})
            return ''

        with mock.patch.object(client, '_sync_tokens', new=fake_tokens), \
                mock.patch.object(client, '_sync_create_token',
                                  new=fake_create):
            key = client.discover_key_sync('global', 'm_session_id=sess')
        self.assertEqual(key, _TOKEN)
        self.assertEqual(seen['scope'], C.AUTO_TOKEN_SCOPES[0])
        self.assertTrue(seen['name'].startswith(C.AUTO_TOKEN_NAME))


class ModelscopeAdapterTest(unittest.TestCase):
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
        self.adapter = ModelscopeAdapter()

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db

    # ── 导入 / 区域 ───────────────────────────────────────
    def test_import_accepts_wrapper_and_realm_aliases(self) -> None:
        public = self.adapter.import_account({
            'account': {'key': f'Bearer {_TOKEN}', 'nickname': '魔搭用户'},
            'realm': 'intl',
        })
        self.assertEqual(public['realm'], 'global')
        self.assertEqual(public['realm_label'], '国际站')
        self.assertEqual(public['nickname'], '魔搭用户')
        self.assertTrue(public['has_api_key'])
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['apiKey'], _TOKEN)

    def test_import_same_token_two_realms_creates_two_accounts(self) -> None:
        cn = self.adapter.import_account({'key': _TOKEN})
        ai = self.adapter.import_account({'key': _TOKEN, 'realm': 'global'})
        self.assertNotEqual(cn['uid'], ai['uid'])
        self.assertEqual(len(self.adapter.list_accounts()), 2)
        self.assertEqual(cn['realm'], 'cn')
        self.assertEqual(ai['realm'], 'global')

    def test_import_cookie_form_and_duplicate_updates(self) -> None:
        first = self.adapter.import_account({
            'cookie': f'Cookie: m_session_id={_TOKEN}; other=1'})
        second = self.adapter.import_account({
            'apiKey': _TOKEN, 'name': '新名字'})
        self.assertEqual(first['uid'], second['uid'])
        self.assertEqual(second['name'], '新名字')
        self.assertEqual(len(self.adapter.list_accounts()), 1)

    def test_import_rejects_missing_token_and_bad_uid(self) -> None:
        with self.assertRaises(PlatformError) as caught:
            self.adapter.import_account({'nickname': 'x'})
        self.assertEqual(caught.exception.code, 'invalid_account')
        with self.assertRaises(PlatformError):
            self.adapter.import_account({'key': _TOKEN, 'uid': '../evil'})

    def test_import_rejects_realm_mismatch_on_explicit_uid(self) -> None:
        uid = self.adapter.import_account(
            {'key': _TOKEN, 'uid': 'ms_fixed', 'realm': 'cn'})['uid']
        with self.assertRaises(PlatformError) as caught:
            self.adapter.import_account(
                {'key': _TOKEN_B, 'uid': uid, 'realm': 'global'})
        self.assertEqual(caught.exception.code, 'realm_mismatch')

    def test_import_web_cookie_discovers_key_and_keeps_cookie(self) -> None:
        session = 'eyJhbGciOiJIUzI1NiJ9.eyJ1aWQiOjF9.sig'
        full = f'm_session_id={session}; xsrf=xsrfvalue'
        seen: dict = {}

        def fake_discover(realm, credential, **kwargs):
            seen['realm'] = realm
            seen['cookie'] = credential
            return _TOKEN

        with mock.patch.object(client, 'discover_key_sync',
                               new=fake_discover):
            public = self.adapter.import_account(
                {'cookie': full, 'realm': 'cn'})
        self.assertEqual(seen['realm'], 'cn')
        self.assertEqual(seen['cookie'], full)
        self.assertTrue(public['has_api_key'])
        self.assertTrue(public['has_cookie'])
        self.assertFalse(public['key_auto'])
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['apiKey'], _TOKEN)
        self.assertEqual(raw['cookie'], full)

        # 同一段 Cookie 再次导入（这次换号失败）仍是同一条记录，旧令牌不丢。
        with mock.patch.object(client, 'discover_key_sync',
                               new=lambda *a, **k: ''):
            again = self.adapter.import_account({'cookie': full})
        self.assertEqual(again['uid'], public['uid'])
        self.assertEqual(store.read_account(public['uid'])['apiKey'], _TOKEN)

    def test_import_web_cookie_keeps_account_when_discovery_fails(self) -> None:
        session = 'eyJhbGciOiJIUzI1NiJ9.eyJ1aWQiOjF9.sig'
        cookie = f'm_session_id={session}'
        with mock.patch.object(client, 'discover_key_sync',
                               new=lambda *a, **k: ''):
            public = self.adapter.import_account({'cookie': cookie})
        self.assertFalse(public['has_api_key'])
        self.assertTrue(public['has_cookie'])
        self.assertTrue(public['key_auto'])
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['apiKey'], '')
        self.assertEqual(raw['cookie'], cookie)

    # ── 前缀 / 注册 ───────────────────────────────────────
    def test_prefix_and_legacy_routes(self) -> None:
        self.assertEqual(self.adapter.model_prefix_for('cn'), 'modelscopecn/')
        self.assertEqual(self.adapter.model_prefix_for('global'),
                         'modelscopeai/')
        self.assertEqual(self.adapter.model_prefix_for(None), 'modelscope/')
        self.assertEqual(self.adapter.realm_of_prefix('modelscopecn'), 'cn')
        self.assertEqual(self.adapter.realm_of_prefix('modelscopeai'),
                         'global')
        self.assertEqual(self.adapter.realm_of_prefix('modelscopecom'),
                         'global')
        self.assertIsNone(self.adapter.realm_of_prefix('modelscope'))
        self.assertEqual(registry.route_model('modelscopecn/Qwen/Qwen3.5-27B'),
                         ('modelscope', 'Qwen/Qwen3.5-27B', 'cn'))
        self.assertEqual(registry.route_model('modelscopeai/Qwen/Qwen3.5-27B'),
                         ('modelscope', 'Qwen/Qwen3.5-27B', 'global'))
        self.assertEqual(registry.route_model('modelscopecom/Qwen/Qwen3.5-27B'),
                         ('modelscope', 'Qwen/Qwen3.5-27B', 'global'))
        self.assertEqual(registry.route_model('modelscope/Qwen/Qwen3.5-27B'),
                         ('modelscope', 'Qwen/Qwen3.5-27B', None))
        self.assertIs(registry.get('modelscope'), ms_singleton)

    def test_capabilities(self) -> None:
        self.assertTrue(self.adapter.supports_checkin)
        self.assertTrue(self.adapter.realm_aware)
        self.assertTrue(self.adapter.supports_key_import)
        self.assertTrue(self.adapter.supports_cookie_import)
        self.assertFalse(self.adapter.supports_web_login)
        self.assertEqual(self.adapter.import_fields, ('key', 'cookie'))
        self.assertEqual(self.adapter.homepage, 'https://modelscope.cn')
        self.assertEqual(self.adapter.homepage_intl,
                         'https://www.modelscope.ai')

    # ── 模型目录 ──────────────────────────────────────────
    def test_list_models_per_realm_filters_and_fills_metadata(self) -> None:
        _seed(self.adapter, _TOKEN, realm='cn')
        _seed(self.adapter, _TOKEN_B, realm='global')
        calls: list[str] = []

        async def fake_fetch(auth, **kwargs):
            realm = auth['realm']
            calls.append(realm)
            rows = [
                {'id': 'Qwen/Qwen3.5-27B'},
                {'id': 'Qwen/Qwen-Image-Edit'},
                {'id': 'stepfun-ai/Step-3.5-Flash'},
                {'id': 'Owner/Unknown-Model'},
            ]
            if realm == 'global':
                rows.append({'id': 'zai-org/GLM-5.2'})
            return rows

        with mock.patch.object(client, 'fetch_models', new=fake_fetch):
            models = asyncio.run(self.adapter.list_models(refresh=True))
        self.assertEqual(sorted(calls), ['cn', 'global'])
        by_id = {m['id']: m for m in models}
        self.assertIn('modelscopecn/Qwen/Qwen3.5-27B', by_id)
        self.assertIn('modelscopeai/Qwen/Qwen3.5-27B', by_id)
        self.assertIn('modelscopeai/zai-org/GLM-5.2', by_id)
        self.assertNotIn('modelscopecn/zai-org/GLM-5.2', by_id)
        self.assertFalse(any('Image-Edit' in m['id'] for m in models))
        self.assertFalse(any('Step-3.5' in m['id'] for m in models))
        known = by_id['modelscopecn/Qwen/Qwen3.5-27B']
        self.assertEqual(known['context_window'], 258048)
        self.assertEqual(known['credit_per_call'], 1)
        self.assertEqual(known['model_name'], 'Qwen/Qwen3.5-27B')
        self.assertTrue(known['attachment'])
        self.assertTrue(known['supports_reasoning'])
        unknown = by_id['modelscopecn/Owner/Unknown-Model']
        self.assertEqual(unknown['context_window'], 0)
        self.assertIsNone(unknown['credit_per_call'])
        self.assertFalse(unknown['supports_reasoning'])

    def test_list_models_falls_back_to_seed_snapshot(self) -> None:
        async def fake_fetch(auth, **kwargs):
            return []

        with mock.patch.object(client, 'fetch_models', new=fake_fetch):
            models = asyncio.run(self.adapter.list_models(refresh=True))
        ids = {m['id'] for m in models}
        self.assertIn('modelscopecn/Qwen/Qwen3.5-27B', ids)
        self.assertIn('modelscopeai/Qwen/Qwen3.5-27B', ids)
        self.assertIn('modelscopecn/ZhipuAI/GLM-5.2', ids)
        self.assertIn('modelscopeai/zai-org/GLM-5.2', ids)

    def test_list_models_prefers_stale_cache_over_seed(self) -> None:
        _seed(self.adapter, _TOKEN, realm='cn')
        db.set_setting(
            self.adapter._models_key('cn'),
            {'fetched_at': 1, 'models': [{'id': 'Cached/Model'}]})

        async def fake_fetch(auth, **kwargs):
            raise PlatformError('down', status=502, code='upstream_error')

        with mock.patch.object(client, 'fetch_models', new=fake_fetch):
            models = asyncio.run(self.adapter.list_models(refresh=True))
        ids = {m['id'] for m in models}
        self.assertIn('modelscopecn/Cached/Model', ids)
        self.assertNotIn('modelscopecn/Qwen/Qwen3.5-27B', ids)
        self.assertIn('modelscopeai/Qwen/Qwen3.5-27B', ids)

    def test_cached_model_ids_include_regional_multi_slash_ids(self) -> None:
        ids = self.adapter.cached_model_ids()
        self.assertIsNotNone(ids)
        assert ids is not None
        self.assertIn('modelscopecn/Qwen/Qwen3.5-27B', ids)
        self.assertIn('modelscopeai/Qwen/Qwen3.5-27B', ids)
        self.assertFalse(any('Image-Edit' in m for m in ids))

    # ── 对话 ──────────────────────────────────────────────
    def test_chat_nonstream_only_uses_requested_realm_and_injects_credit(self) -> None:
        cn_uid = _seed(self.adapter, _TOKEN, realm='cn')
        _seed(self.adapter, _TOKEN_B, realm='global')
        seen: dict = {}

        async def fake_chat(auth, payload, **kwargs):
            seen['auth'] = auth
            seen['payload'] = payload
            return {'choices': [{'message': {'content': 'hi'}}],
                    'usage': {'prompt_tokens': 3, 'completion_tokens': 2}}

        with mock.patch.object(client, 'chat', new=fake_chat):
            result = asyncio.run(self.adapter.chat(
                'Qwen/Qwen3.5-27B',
                {'messages': [{'role': 'user', 'content': 'hello'}]},
                ChatContext(realm='cn')))
        self.assertEqual(seen['auth'], {'key': _TOKEN, 'realm': 'cn'})
        self.assertEqual(seen['payload']['model'], 'Qwen/Qwen3.5-27B')
        self.assertEqual(result.payload['usage']['credit'], 1)
        self.assertEqual(result.usage['credit'], 1)
        self.assertEqual(result.account_hint, cn_uid)
        self.assertEqual(result.realm, 'cn')
        self.assertEqual(result.model, 'modelscopecn/Qwen/Qwen3.5-27B')

    def test_chat_unknown_price_does_not_inject_credit(self) -> None:
        _seed(self.adapter, _TOKEN, realm='global')

        async def fake_chat(auth, payload, **kwargs):
            return {'choices': [{'message': {'content': 'hi'}}],
                    'usage': {'total_tokens': 3}}

        with mock.patch.object(client, 'chat', new=fake_chat):
            result = asyncio.run(self.adapter.chat(
                'Qwen/Qwen3.5-397B-A17B',
                {'messages': [{'role': 'user', 'content': 'hello'}]},
                ChatContext(realm='global')))
        self.assertNotIn('credit', result.usage)
        self.assertNotIn('credit', result.payload['usage'])

    def test_chat_stream_parses_chunks_and_injects_credit(self) -> None:
        _seed(self.adapter, _TOKEN, realm='cn')
        stream = _FakeStream([
            'data: {"id":"c1","choices":[{"delta":{"role":"assistant"}}]}',
            '',
            'data: {"id":"c1","choices":[{"delta":{"content":"你好"}}]}',
            '',
            'data: {"id":"c1","choices":[],"usage":{"prompt_tokens":4,'
            '"completion_tokens":2,"total_tokens":6}}',
            '',
            'data: [DONE]',
            '',
        ])

        async def fake_open(auth, payload, **kwargs):
            self.assertEqual(auth, {'key': _TOKEN, 'realm': 'cn'})
            self.assertTrue(payload['stream'])
            return stream

        async def collect(chat):
            chunks = [chunk async for chunk in chat.stream]
            await chat.aclose()
            return chunks

        with mock.patch.object(client, 'open_chat', new=fake_open):
            result = asyncio.run(self.adapter.chat(
                'Qwen/Qwen3.5-27B',
                {'messages': [{'role': 'user', 'content': 'hello'}],
                 'stream': True},
                ChatContext(realm='cn')))
            chunks = asyncio.run(collect(result))
        self.assertEqual(len(chunks), 3)
        self.assertEqual(chunks[2]['usage']['credit'], 1)
        self.assertEqual(result.usage['credit'], 1)
        self.assertTrue(stream.closed)

    def test_chat_stream_without_usage_chunk_still_reports_credit(self) -> None:
        _seed(self.adapter, _TOKEN, realm='cn')
        stream = _FakeStream([
            'data: {"id":"c2","model":"Qwen/Qwen3.5-27B",'
            '"choices":[{"delta":{"content":"hi"}}]}',
            '',
            'data: [DONE]',
            '',
        ])

        async def fake_open(auth, payload, **kwargs):
            return stream

        async def collect(chat):
            chunks = [chunk async for chunk in chat.stream]
            await chat.aclose()
            return chunks

        with mock.patch.object(client, 'open_chat', new=fake_open):
            result = asyncio.run(self.adapter.chat(
                'Qwen/Qwen3.5-27B',
                {'messages': [{'role': 'user', 'content': 'hello'}],
                 'stream': True},
                ChatContext(realm='cn')))
            chunks = asyncio.run(collect(result))
        self.assertEqual(len(chunks), 2)
        self.assertEqual(chunks[0]['choices'][0]['delta']['content'], 'hi')
        self.assertEqual(chunks[1]['choices'], [])
        self.assertEqual(chunks[1]['usage']['credit'], 1)
        self.assertEqual(result.usage['credit'], 1)

    def test_chat_aliyun_unbound_switches_account_without_expiring(self) -> None:
        first = _seed(self.adapter, _TOKEN, realm='cn', uid='ms_a')
        second = _seed(self.adapter, _TOKEN_B, realm='cn', uid='ms_b')
        calls: list[str] = []

        async def fake_chat(auth, payload, **kwargs):
            calls.append(auth['key'])
            if auth['key'] == _TOKEN:
                raise PlatformError(
                    'bound required', status=401, code='aliyun_unbound')
            return {'choices': [{'message': {'content': 'ok'}}],
                    'usage': {'total_tokens': 1}}

        with mock.patch.object(client, 'chat', new=fake_chat):
            result = asyncio.run(self.adapter.chat(
                'Qwen/Qwen3.5-27B',
                {'messages': [{'role': 'user', 'content': 'hello'}]},
                ChatContext(realm='cn')))
        self.assertEqual(calls, [_TOKEN, _TOKEN_B])
        self.assertEqual(result.account_hint, second)
        for uid in (first, second):
            raw = store.read_account(uid)
            self.assertEqual(raw['loginState'], '正常')
            self.assertFalse(store.is_disabled(raw))

    def test_chat_risk_control_does_not_freeze_or_expire(self) -> None:
        uid = _seed(self.adapter, _TOKEN, realm='cn')

        async def fake_chat(auth, payload, **kwargs):
            raise PlatformError('risk', status=403, code='risk_control')

        with mock.patch.object(client, 'chat', new=fake_chat):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(self.adapter.chat(
                    'Qwen/Qwen3.5-27B',
                    {'messages': [{'role': 'user', 'content': 'hello'}]}))
        self.assertEqual(caught.exception.code, 'risk_control')
        raw = store.read_account(uid)
        self.assertEqual(raw['loginState'], '正常')
        self.assertFalse(store.is_disabled(raw))
        self.assertFalse(store.is_cooling(raw))

    def test_chat_404_does_not_try_other_accounts(self) -> None:
        _seed(self.adapter, _TOKEN, realm='cn', uid='ms_a')
        _seed(self.adapter, _TOKEN_B, realm='cn', uid='ms_b')
        calls = {'n': 0}

        async def fake_chat(auth, payload, **kwargs):
            calls['n'] += 1
            raise PlatformError('model not found', status=404,
                                code='model_not_found')

        with mock.patch.object(client, 'chat', new=fake_chat):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(self.adapter.chat(
                    'Qwen/Missing',
                    {'messages': [{'role': 'user', 'content': 'hello'}]}))
        self.assertEqual(caught.exception.code, 'model_not_found')
        self.assertEqual(calls['n'], 1)

    def test_chat_429_cools_down_with_retry_after(self) -> None:
        uid = _seed(self.adapter, _TOKEN, realm='cn')

        async def fake_chat(auth, payload, **kwargs):
            raise PlatformError('slow down', status=429, code='rate_limited',
                                retry_after=77)

        before = time.time()
        with mock.patch.object(client, 'chat', new=fake_chat):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(self.adapter.chat(
                    'Qwen/Qwen3.5-27B',
                    {'messages': [{'role': 'user', 'content': 'hello'}]}))
        self.assertEqual(caught.exception.code, 'rate_limited')
        raw = store.read_account(uid)
        self.assertTrue(store.is_cooling(raw))
        self.assertGreaterEqual(float(raw['coolingUntil']) - before, 76)

    def test_chat_401_invalid_token_marks_expired(self) -> None:
        uid = _seed(self.adapter, _TOKEN, realm='cn')

        async def fake_chat(auth, payload, **kwargs):
            raise PlatformError('bad token', status=401,
                                code='login_expired')

        with mock.patch.object(client, 'chat', new=fake_chat):
            with self.assertRaises(PlatformError):
                asyncio.run(self.adapter.chat(
                    'Qwen/Qwen3.5-27B',
                    {'messages': [{'role': 'user', 'content': 'hello'}]}))
        self.assertEqual(store.read_account(uid)['loginState'], '登录已失效')

    # ── 签到 ──────────────────────────────────────────────
    def test_checkin_already_verified_by_ledger(self) -> None:
        uid = _seed(self.adapter, _TOKEN, realm='cn')
        day = store.today()

        async def fake_earnings(realm, token, target_day, **kwargs):
            self.assertEqual(target_day, day)
            return {'found': True, 'credit': 250, 'rules': ['daily_active'],
                    'titles': ['每日活跃'], 'records': []}

        async def fake_login(*args, **kwargs):
            raise AssertionError('已签到不应再调登录接口')

        async def fake_balance(*args, **kwargs):
            return {'available': 300.0, 'total': 300.0, 'frozen': 0.0}

        with mock.patch.object(client, 'daily_earnings', new=fake_earnings), \
                mock.patch.object(client, 'login_info', new=fake_login), \
                mock.patch.object(client, 'balance', new=fake_balance):
            out = asyncio.run(self.adapter.checkin(uid))
        self.assertTrue(out['ok'])
        self.assertTrue(out['already'])
        self.assertEqual(out['earned_credit'], 0)
        self.assertEqual(out['credits'], 300)
        raw = store.read_account(uid)
        self.assertEqual(raw['checkin']['last_result'], 'ok')
        self.assertEqual(raw['checkin']['checked_day'], day)

    def test_checkin_trigger_then_verify_reward(self) -> None:
        uid = _seed(self.adapter, _TOKEN, realm='cn')
        calls = {'earnings': 0, 'login': 0, 'sleep': 0}

        async def fake_earnings(realm, token, day, **kwargs):
            calls['earnings'] += 1
            if calls['earnings'] == 1:
                return {'found': False, 'credit': 0, 'rules': [],
                        'titles': [], 'records': []}
            return {'found': True, 'credit': 250,
                    'rules': ['daily_active', 'aliyun_bindlogin'],
                    'titles': ['每日活跃', '绑定阿里云'], 'records': []}

        async def fake_login(realm, token, **kwargs):
            calls['login'] += 1
            return {'NickName': '魔搭用户', 'Email': 'a@b.c'}

        async def fake_sleep(seconds):
            calls['sleep'] += 1

        async def fake_balance(*args, **kwargs):
            return {'available': 250.0, 'total': 250.0, 'frozen': 0.0}

        with mock.patch.object(client, 'daily_earnings', new=fake_earnings), \
                mock.patch.object(client, 'login_info', new=fake_login), \
                mock.patch.object(client, 'balance', new=fake_balance), \
                mock.patch.object(asyncio, 'sleep', new=fake_sleep):
            out = asyncio.run(self.adapter.checkin(uid))
        self.assertTrue(out['ok'])
        self.assertFalse(out['already'])
        self.assertEqual(out['earned_credit'], 250)
        self.assertEqual(calls['login'], 1)
        self.assertEqual(calls['sleep'], 0)
        raw = store.read_account(uid)
        self.assertEqual(raw['nickname'], '魔搭用户')
        self.assertEqual(raw['checkin']['reward'], 250)
        self.assertEqual(raw['checkin']['checked_day'], store.today())

    def test_checkin_without_ledger_evidence_is_not_success(self) -> None:
        uid = _seed(self.adapter, _TOKEN, realm='cn')

        async def fake_earnings(realm, token, day, **kwargs):
            return {'found': False, 'credit': 0, 'rules': [],
                    'titles': [], 'records': []}

        async def fake_login(realm, token, **kwargs):
            return {}

        async def fake_balance(*args, **kwargs):
            return None

        with mock.patch.object(client, 'daily_earnings', new=fake_earnings), \
                mock.patch.object(client, 'login_info', new=fake_login), \
                mock.patch.object(client, 'balance', new=fake_balance), \
                mock.patch.object(C, 'CHECKIN_VERIFY_DELAY', 0):
            out = asyncio.run(self.adapter.checkin(uid))
        self.assertFalse(out['ok'])
        self.assertFalse(out['checked_in'])
        self.assertEqual(out['earned_credit'], 0)
        self.assertIn('没有查到', out['message'])
        raw = store.read_account(uid)
        self.assertEqual(raw['checkin']['last_result'], 'error')
        self.assertEqual(raw['checkin']['checked_day'], '')

    def test_checkin_login_401_marks_expired(self) -> None:
        uid = _seed(self.adapter, _TOKEN, realm='cn')

        async def fake_earnings(realm, token, day, **kwargs):
            return None

        async def fake_login(realm, token, **kwargs):
            raise PlatformError('bad token', status=401,
                                code='login_expired')

        with mock.patch.object(client, 'daily_earnings', new=fake_earnings), \
                mock.patch.object(client, 'login_info', new=fake_login):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(self.adapter.checkin(uid))
        self.assertEqual(caught.exception.status, 401)
        self.assertEqual(store.read_account(uid)['loginState'], '登录已失效')

    # ── 积分 / 额度 / 刷新 ────────────────────────────────
    def test_credits_and_usage_read_balance_and_daily_usage(self) -> None:
        uid = _seed(self.adapter, _TOKEN, realm='cn', checkin={
            'last_result': 'ok', 'checked_day': store.today()})

        async def fake_balance(realm, token, **kwargs):
            self.assertEqual(realm, 'cn')
            return {'available': 42.0, 'total': 50.0, 'frozen': 1.5}

        async def fake_rate_limit(realm, token, **kwargs):
            return {'currentUsagePerDay': 7}

        with mock.patch.object(client, 'balance', new=fake_balance), \
                mock.patch.object(client, 'rate_limit',
                                  new=fake_rate_limit):
            snap = asyncio.run(self.adapter.credits(uid))
            usage = asyncio.run(self.adapter.usage(uid))
        self.assertEqual(snap['credits'], 42)
        self.assertEqual(snap['remain'], 42.0)
        self.assertEqual(snap['limit'], 50.0)
        self.assertEqual(snap['frozen'], 1.5)
        self.assertEqual(snap['usage_today'], 7)
        self.assertEqual(snap['unit'], 'credits')
        self.assertTrue(snap['checked_in'])
        self.assertEqual(usage['session_usage']['used_today'], 7)
        self.assertNotIn(_TOKEN, json.dumps(snap, ensure_ascii=False))

    def test_refresh_validates_token_and_updates_profile(self) -> None:
        uid = _seed(self.adapter, _TOKEN, realm='cn')

        async def fake_fetch(auth, **kwargs):
            self.assertEqual(auth, {'key': _TOKEN, 'realm': 'cn'})
            return [{'id': 'Qwen/Qwen3.5-27B'}]

        async def fake_user_info(realm, token, **kwargs):
            return {'NickName': '新昵称', 'Email': 'new@example.com'}

        with mock.patch.object(client, 'fetch_models', new=fake_fetch), \
                mock.patch.object(client, 'user_info', new=fake_user_info):
            public = asyncio.run(self.adapter.refresh_account(uid))
        self.assertEqual(public['nickname'], '新昵称')
        self.assertEqual(public['email'], 'new@example.com')
        self.assertEqual(public['login_state'], '正常')

    def test_refresh_aliyun_unbound_does_not_expire(self) -> None:
        uid = _seed(self.adapter, _TOKEN, realm='cn')

        async def fake_fetch(auth, **kwargs):
            raise PlatformError('bind aliyun', status=401,
                                code='aliyun_unbound')

        with mock.patch.object(client, 'fetch_models', new=fake_fetch):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(self.adapter.refresh_account(uid))
        self.assertEqual(caught.exception.code, 'aliyun_unbound')
        raw = store.read_account(uid)
        self.assertEqual(raw['loginState'], '正常')
        self.assertIn('bind aliyun', raw['lastRefreshError'])

    def test_chat_web_cookie_discovers_key_lazily_and_persists(self) -> None:
        session = 'eyJhbGciOiJIUzI1NiJ9.eyJ1aWQiOjF9.sig'
        cookie = f'm_session_id={session}'
        uid = _seed(self.adapter, '', realm='cn', uid='ms_cookie',
                    cookie=cookie)
        seen: dict = {}

        async def fake_discover(realm, credential, **kwargs):
            self.assertEqual(realm, 'cn')
            self.assertEqual(credential, cookie)
            return _TOKEN

        async def fake_chat(auth, payload, **kwargs):
            seen['auth'] = auth
            return {'choices': [{'message': {'content': 'ok'}}],
                    'usage': {'total_tokens': 1}}

        with mock.patch.object(client, 'discover_key', new=fake_discover), \
                mock.patch.object(client, 'chat', new=fake_chat):
            asyncio.run(self.adapter.chat(
                'Qwen/Qwen3.5-27B',
                {'messages': [{'role': 'user', 'content': 'hello'}]},
                ChatContext(realm='cn')))
        self.assertEqual(seen['auth'], {'key': _TOKEN, 'realm': 'cn'})
        raw = store.read_account(uid)
        self.assertEqual(raw['apiKey'], _TOKEN)
        self.assertEqual(raw['cookie'], cookie)

    def test_chat_web_cookie_discovery_failure_does_not_expire(self) -> None:
        cookie = 'm_session_id=eyJhbGciOiJ.eyJ1aWQiOjF9.sig'
        uid = _seed(self.adapter, '', realm='cn', uid='ms_cookie',
                    cookie=cookie)

        async def fake_discover(*args, **kwargs):
            return ''

        with mock.patch.object(client, 'discover_key', new=fake_discover):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(self.adapter.chat(
                    'Qwen/Qwen3.5-27B',
                    {'messages': [{'role': 'user', 'content': 'hello'}]}))
        self.assertEqual(caught.exception.code, 'no_api_key')
        raw = store.read_account(uid)
        self.assertEqual(raw['loginState'], '正常')
        self.assertFalse(store.is_disabled(raw))

    def test_refresh_web_cookie_discovers_key_and_validates(self) -> None:
        session = 'eyJhbGciOiJIUzI1NiJ9.eyJ1aWQiOjF9.sig'
        cookie = f'm_session_id={session}; xsrf=x'
        uid = _seed(self.adapter, '', realm='cn', uid='ms_cookie',
                    cookie=cookie)

        async def fake_discover(realm, credential, **kwargs):
            self.assertEqual(credential, cookie)
            return _TOKEN

        async def fake_fetch(auth, **kwargs):
            self.assertEqual(auth, {'key': _TOKEN, 'realm': 'cn'})
            return [{'id': 'Qwen/Qwen3.5-27B'}]

        async def fake_session(realm, credential, **kwargs):
            self.assertEqual(credential, cookie)
            return {'NickName': '网页用户'}

        async def fake_user_info(realm, token, **kwargs):
            return {'Email': 'web@example.com'}

        with mock.patch.object(client, 'discover_key', new=fake_discover), \
                mock.patch.object(client, 'fetch_models', new=fake_fetch), \
                mock.patch.object(client, 'session_info',
                                  new=fake_session), \
                mock.patch.object(client, 'user_info', new=fake_user_info):
            public = asyncio.run(self.adapter.refresh_account(uid))
        self.assertTrue(public['has_api_key'])
        self.assertTrue(public['has_cookie'])
        self.assertEqual(public['nickname'], '网页用户')
        self.assertEqual(public['email'], 'web@example.com')
        self.assertEqual(public['login_state'], '正常')
        self.assertEqual(store.read_account(uid)['apiKey'], _TOKEN)


if __name__ == '__main__':
    unittest.main()
