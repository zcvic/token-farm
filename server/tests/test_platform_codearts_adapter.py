"""华为云 CodeArts 码道（codearts）：签名 / DPoP / 令牌轮换 / 目录 / 对话 / 登录。

全部离线。这里钉住几件最容易接错的协议事实：

  · AK/SK 签名把**请求里的全部头**都算进 SignedHeaders，`maas_type` 必须在
    签名前加、`Chat-Id` / `Session-Id` 必须在签名后加；
  · `refresh_token` 一次性轮换且与 client_id + DPoP 私钥绑定，刷新成功必须
    **先落盘再使用**；
  · SSE 里的 `text` 是**累计全文**（替换语义），不能当增量透传；
  · 模型目录按账号，福利模型必须带 `maas_type: benefit`，漏带就是 404；
  · 登录第二次回调**只带 code**，按 secret → ticket_id → 活跃会话倒序逐个试。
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

from server import config, db
from server.platforms.base import PlatformError
from server.platforms.codearts import (
    catalog, client, constants as C, dpop, login, signer, store)
from server.platforms.codearts.adapter import CodeArtsAdapter
from server.platforms import settings as runtime_settings


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')


def _sse(*lines: str) -> str:
    return '\n'.join(lines)


class _DbCase(unittest.TestCase):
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

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db


# ── 签名 ────────────────────────────────────────────────────
class SignerTest(unittest.TestCase):
    def test_signed_headers_include_every_header(self) -> None:
        headers = signer.sign(
            'POST', f'{C.SNAP_HOST}{C.EP_CHAT_V2}',
            {'Content-Type': 'application/json', 'maas_type': 'benefit'},
            b'{"model":"GLM-5.2"}',
            access_key='AK', secret_key='SK', security_token='TOK',
            now=1700000000)
        auth = headers['Authorization']
        self.assertTrue(auth.startswith('SDK-HMAC-SHA256 Access=AK, '))
        # 签名前加的头必须在 SignedHeaders 里：漏了上游按「未签名头」处理。
        self.assertIn('maas_type', auth)
        self.assertIn('content-type', auth)
        self.assertIn('host', auth)
        self.assertIn('x-sdk-content-sha256', auth)
        self.assertIn('x-sdk-date', auth)
        self.assertIn('x-security-token', auth)
        # SignedHeaders 必须按字母序，否则签名与上游重算的不一致。
        signed = auth.split('SignedHeaders=')[1].split(',')[0].split(';')
        self.assertEqual(signed, sorted(signed))
        self.assertEqual(headers['X-Sdk-Date'], '20231114T221320Z')
        self.assertEqual(headers['Host'],
                         'snap-access.cn-north-4.myhuaweicloud.com')

    def test_signature_is_stable_for_same_input(self) -> None:
        args = dict(access_key='AK', secret_key='SK', now=1700000000)
        first = signer.sign('GET', 'https://x.example/v1/a?b=2&a=1',
                            {'X-Language': 'zh-cn'}, b'', **args)
        second = signer.sign('GET', 'https://x.example/v1/a?b=2&a=1',
                             {'X-Language': 'zh-cn'}, b'', **args)
        self.assertEqual(first['Authorization'], second['Authorization'])

    def test_content_length_is_not_signed(self) -> None:
        args = dict(access_key='AK', secret_key='SK', now=1700000000)
        base = signer.sign('POST', 'https://x.example/v1/a', {'A': '1'},
                           b'x', **args)
        with_len = signer.sign('POST', 'https://x.example/v1/a',
                               {'A': '1', 'Content-Length': '1'}, b'x', **args)
        # 客户端发送时才补 Content-Length；把它算进去签名就对不上了。
        self.assertNotEqual(base['Authorization'], with_len['Authorization'])
        self.assertNotIn('content-length', base['Authorization'])

    def test_empty_body_hash_matches_sha256_of_empty(self) -> None:
        headers = signer.sign('GET', 'https://x.example/v1/a', {},
                              b'', access_key='AK', secret_key='SK',
                              now=1700000000)
        self.assertEqual(
            headers['X-Sdk-Content-Sha256'],
            'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855')

    def test_canonical_uri_appends_trailing_slash(self) -> None:
        self.assertEqual(signer.canonical_uri('/v1/ops/delivery'),
                         '/v1/ops/delivery/')
        self.assertEqual(signer.canonical_uri('/'), '/')

    def test_canonical_query_sorts_keys_and_values(self) -> None:
        self.assertEqual(signer.canonical_query('b=2&a=1&a=0'),
                         'a=0&a=1&b=2')


# ── DPoP ────────────────────────────────────────────────────
class DpopTest(unittest.TestCase):
    def test_proof_round_trips(self) -> None:
        jwk = dpop.generate_jwk()
        token = dpop.proof(jwk, C.TOKEN_URL, now=1700000000)
        out = dpop.verify_proof(token, expected_htu=C.TOKEN_URL)
        self.assertEqual(out['header']['alg'], 'ES256')
        self.assertEqual(out['header']['typ'], 'dpop+jwt')
        self.assertEqual(out['payload']['htm'], 'POST')
        self.assertEqual(out['payload']['iat'], 1700000000)
        # 公钥只带 x / y，私钥 d 绝不能出现在 JWT header 里。
        self.assertNotIn('d', out['header']['jwk'])

    def test_signature_is_raw_rs_not_der(self) -> None:
        token = dpop.proof(dpop.generate_jwk(), C.TOKEN_URL)
        raw = dpop.b64url_decode(token.split('.')[2])
        self.assertEqual(len(raw), 64)

    def test_normalize_rejects_mismatched_key(self) -> None:
        left = dpop.generate_jwk()
        right = dpop.generate_jwk()
        broken = {**left, 'x': right['x'], 'y': right['y']}
        with self.assertRaises(ValueError):
            dpop.normalize_jwk(broken)
        with self.assertRaises(ValueError):
            dpop.normalize_jwk({'kty': 'RSA'})

    def test_pkce_pair_shape(self) -> None:
        verifier, challenge = dpop.pkce_pair()
        self.assertEqual(len(verifier), 128)
        self.assertTrue(all(ch in '0123456789abcdef' for ch in verifier))
        self.assertEqual(len(challenge), 43)
        import hashlib
        self.assertEqual(
            challenge,
            _b64(hashlib.sha256(verifier.encode('ascii')).digest()))


# ── 存储 ────────────────────────────────────────────────────
class StoreTest(_DbCase):
    def test_safe_id_rejects_traversal(self) -> None:
        for bad in ('../x', 'a/b', 'a\\b', '', 'x' * 200):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    store.safe_id(bad)

    def test_derive_uid_prefers_user_id(self) -> None:
        first = store.derive_uid('u-1', 'alice')
        second = store.derive_uid('u-1', 'alice-renamed')
        self.assertTrue(first.startswith('ca_'))
        self.assertEqual(first, second, 'uid 不该随用户名变化')

    def test_public_account_hides_credentials(self) -> None:
        saved = store.save_account({
            'uid': 'ca_1', 'accessKeyId': 'AKIDEXAMPLE',
            'secretAccessKey': 'SECRET-VALUE', 'securityToken': 'STS-TOKEN',
            'refreshToken': 'REFRESH-VALUE', 'dpopJwk': dpop.generate_jwk(),
            'expiredAt': store.iso_from_epoch(time.time() + 3600)})
        public = store.public_account(saved)
        dumped = json.dumps(public, ensure_ascii=False)
        for secret in ('AKIDEXAMPLE', 'SECRET-VALUE', 'STS-TOKEN',
                       'REFRESH-VALUE'):
            self.assertNotIn(secret, dumped)
        self.assertTrue(public['has_token'])
        self.assertTrue(public['has_refresh_token'])
        # 账号列表的 `credits` 与积分接口同口径：只存过累计领取量时也要能读出来，
        # 否则同一个人在两处会显示两个数（列表 0 / 快照 350）。
        self.assertIsNone(public['credits'])
        self.assertEqual(
            store.public_account({**saved, 'creditsAwarded': 350})['credits'],
            350)
        self.assertTrue(public['token_auto_refresh'])
        self.assertEqual(public['realm'], 'cn')

    def test_normalize_credentials_accepts_reference_shape(self) -> None:
        out = store.normalize_credentials({
            'account': {
                'user_id': 'u-9',
                'refresh_token': 'RT',
                'credentials': {'access_key_id': 'AK', 'secret_access_key': 'SK',
                                'security_token': 'ST',
                                'expiration': '2026-01-01T00:00:00Z'},
                'dpop_private_key': dpop.generate_jwk(),
            }})
        self.assertEqual(out['uid'], 'u-9')
        self.assertEqual(out['accessKeyId'], 'AK')
        self.assertEqual(out['securityToken'], 'ST')
        self.assertEqual(out['refreshToken'], 'RT')
        self.assertTrue(out['dpopJwk'])

    def test_normalize_credentials_accepts_legacy_ticket_shape(self) -> None:
        out = store.normalize_credentials({
            'cloud_dragon_token': 'ST', 'access_key_id': 'AK',
            'secret_access_key': 'SK'})
        self.assertEqual(out['securityToken'], 'ST')
        self.assertEqual(out['accessKeyId'], 'AK')


# ── 目录 ────────────────────────────────────────────────────
class CatalogTest(_DbCase):
    def setUp(self) -> None:
        super().setUp()
        catalog.reset_source_backoff()

    def test_merge_marks_benefit_and_keeps_richer_params(self) -> None:
        merged = client.merge_models(
            [{'id': 'GLM-5.2', 'context_length': 128000}],
            [{'id': 'glm-5.2', 'max_tokens': 4096, 'benefit': True}])
        self.assertEqual(len(merged), 1)
        entry = merged[0]
        self.assertTrue(entry['benefit'], '福利标记必须取或')
        self.assertEqual(entry['context_length'], 128000)
        self.assertEqual(entry['max_tokens'], 4096)

    def test_merge_is_sorted_by_lower_id(self) -> None:
        merged = client.merge_models(
            [{'id': 'qwen'}, {'id': 'GLM-5.2'}, {'id': 'deepseek'}])
        self.assertEqual([m['id'] for m in merged],
                         ['deepseek', 'GLM-5.2', 'qwen'])

    def test_canonical_model_normalizes_case_and_alias(self) -> None:
        known = {'glm-5.2': 'GLM-5.2', 'qwen3-vl-235b': 'Qwen3-VL-235B'}
        self.assertEqual(client.canonical_model('glm-5.2', known), 'GLM-5.2')
        self.assertEqual(client.canonical_model('GLM-5.2', known), 'GLM-5.2')
        self.assertEqual(client.canonical_model('snap-chat', {}), 'GLM-5.2')
        # 目录里没有、也不是别名：原样返回，交给上游判。
        self.assertEqual(client.canonical_model('X-Custom', {}), 'X-Custom')

    def test_benefit_is_false_before_first_discovery(self) -> None:
        # 26.10 起「限时体验」模型已进内置模型表，客户端冷启动也不再猜 benefit。
        self.assertFalse(catalog.is_benefit('ca_1', 'glm-5.3-flash'))
        self.assertFalse(catalog.is_benefit('ca_1', 'GLM-5.2'))

    def test_benefit_prefers_account_catalog(self) -> None:
        catalog.cache_put('ca_1', [
            {'id': 'GLM-5.2', 'benefit': True},
            {'id': 'glm-5.3-flash', 'benefit': False}])
        self.assertTrue(catalog.is_benefit('ca_1', 'glm-5.2'))
        # 目录里明确标了「不是福利」：不能回退种子，否则会多带一次头。
        self.assertFalse(catalog.is_benefit('ca_1', 'glm-5.3-flash'))
        # 别的账号没有目录：福利种子已清空，冷启动不猜。
        self.assertFalse(catalog.is_benefit('ca_2', 'glm-5.3-flash'))

    def test_source_backoff_blocks_until_reset(self) -> None:
        self.assertFalse(catalog.src_blocked('ca_1', 'benefit'))
        catalog.note_src_fail('ca_1', 'benefit')
        self.assertTrue(catalog.src_blocked('ca_1', 'benefit'))
        self.assertFalse(catalog.src_blocked('ca_2', 'benefit'))
        catalog.clear_src_fail('ca_1', 'benefit')
        self.assertFalse(catalog.src_blocked('ca_1', 'benefit'))

    def test_discover_keeps_previous_benefit_when_benefit_source_fails(self) -> None:
        catalog.cache_put('ca_1', [
            {'id': 'glm-5.3-flash', 'benefit': True}])

        async def agent(cred, **kwargs):
            return [{'id': 'GLM-5.2', 'context_length': 128000}]

        async def builtin(cred, **kwargs):
            return [{'id': 'GLM-5.1'}]

        async def benefit(cred, **kwargs):
            raise PlatformError('福利网关挂了', status=502, code='upstream_error')

        with mock.patch.object(client, 'fetch_agent_models', new=agent), \
                mock.patch.object(client, 'fetch_builtin_models', new=builtin), \
                mock.patch.object(client, 'fetch_benefit_models', new=benefit):
            models = asyncio.run(catalog.discover('cred', 'ca_1'))
        by_id = {m['id'].lower(): m for m in models}
        self.assertIn('glm-5.2', by_id)
        # 福利来源本轮失败：上一轮标过福利的继续按福利路由（漏标 = 漏头 = 404）。
        self.assertTrue(by_id['glm-5.3-flash']['benefit'])

    def test_discover_raises_only_when_every_source_fails(self) -> None:
        async def fail(cred, **kwargs):
            raise PlatformError('挂了', status=502, code='upstream_error')

        with mock.patch.object(client, 'fetch_agent_models', new=fail), \
                mock.patch.object(client, 'fetch_builtin_models', new=fail), \
                mock.patch.object(client, 'fetch_benefit_models', new=fail):
            with self.assertRaises(PlatformError):
                asyncio.run(catalog.discover('cred', 'ca_1'))

    def test_seed_models_are_listed_before_first_discovery(self) -> None:
        models = catalog.seed_models()
        ids = {m['id'] for m in models}
        self.assertIn('GLM-5.2', ids)
        self.assertIn('deepseek-v4.1-flash-1017', ids)
        self.assertIn('kimi-k3.1-pro', ids)
        self.assertNotIn('deepseek-v4-flash-0731', ids)
        self.assertFalse(catalog.has_live_catalog())

    def test_agent_list_uses_2611_filters(self) -> None:
        seen: list[tuple[str, dict]] = []

        async def fake_get(url, cred, headers, **kwargs):
            seen.append((url, headers))
            if 'useragents' in url:
                return {'agents': [{'agent_id': 'a1',
                                    'is_primary_agent': True}]}
            return {'gpts': {'models': []}}

        with mock.patch.object(client, '_get_json', new=fake_get):
            asyncio.run(client.fetch_agent_models(
                client.Credential('AK', 'SK', 'ST')))
        list_url, headers = seen[0]
        self.assertIn('status=1', list_url)
        self.assertIn('is_system=0', list_url)
        self.assertIn('agent_tag=CodeArts+Doer+for+coding', list_url)
        self.assertIn('is_codearts=true', list_url)
        self.assertEqual(headers['plugin-version'], C.PLUGIN_VERSION)


# ── 签到 / 积分 ─────────────────────────────────────────────
class CheckinTest(unittest.TestCase):
    @staticmethod
    def _campaign(campaign_id: int, kind: str, status: str, *,
                  amount: float = 0, pending: float = 0,
                  claimable: bool = False,
                  trigger_mode: str = 'MANUAL_CLAIM') -> dict:
        return {
            'campaignId': campaign_id, 'type': kind, 'status': status,
            'benefitAmount': amount, 'pendingTotalAmount': pending,
            'benefitUnit': 'CREDIT', 'claimable': claimable,
            'extra': {'triggerMode': trigger_mode,
                      'startTime': '2026-10-26T16:00:00Z',
                      'endTime': '2099-12-31T15:59:59Z'},
        }

    def test_claims_daily_50_and_skips_student_and_auto_grant(self) -> None:
        campaigns = [
            # 新用户 300：AUTO_GRANT，上游自动入账，不该 claim/confirm。
            self._campaign(62, 'NEW_USER_REGISTER', 'CLAIMED', amount=300,
                           trigger_mode='AUTO_GRANT'),
            # 学生认证：要人工认证，绝不自动领。
            self._campaign(39, 'STUDENT_CERTIFIED', None, amount=5000),
            # 每日签到：2026-11 是活动 34，一天 50。
            self._campaign(34, 'USER_LOGIN', 'ELIGIBLE', amount=50,
                           pending=50, claimable=True),
        ]
        claimed: list[tuple[int, str]] = []
        confirmed: list[int] = []

        async def fake_campaigns(cred, **kwargs):
            return campaigns

        async def fake_claim(cred, campaign_id, **kwargs):
            claimed.append((campaign_id, kwargs.get('benefit_id', '')))

        async def fake_confirm(cred, campaign_id, **kwargs):
            confirmed.append(campaign_id)

        with mock.patch.object(client, 'fetch_campaigns', new=fake_campaigns), \
                mock.patch.object(client, '_claim', new=fake_claim), \
                mock.patch.object(client, '_confirm', new=fake_confirm):
            out = asyncio.run(
                client.checkin(client.Credential('AK', 'SK', 'ST')))
        self.assertTrue(out['ok'])
        self.assertEqual(out['credits'], 50.0)
        self.assertEqual(claimed, [(34, '')])
        self.assertEqual(confirmed, [34])
        by_id = {c['campaign_id']: c for c in out['campaigns']}
        self.assertNotIn(39, by_id, '学生认证活动不得自动领取')
        self.assertEqual(by_id[62]['message'], '已自动发放')
        self.assertEqual(by_id[62]['credits'], 300.0)
        self.assertIn('领取成功 +50 积分', out['message'])
        # 活动列表里已到账的只有新用户 300（每日签到此刻还是 ELIGIBLE）。
        self.assertEqual(out['claimed_total'], 300.0)

    def test_campaign_is_matched_by_type_when_id_changes(self) -> None:
        campaigns = [self._campaign(999, 'USER_LOGIN', 'ELIGIBLE',
                                    amount=50, pending=50, claimable=True)]
        claimed: list[int] = []

        async def fake_claim(cred, campaign_id, **kwargs):
            claimed.append(campaign_id)

        async def fake_confirm(cred, campaign_id, **kwargs):
            pass

        with mock.patch.object(client, 'fetch_campaigns',
                               new=mock.AsyncMock(return_value=campaigns)), \
                mock.patch.object(client, '_claim', new=fake_claim), \
                mock.patch.object(client, '_confirm', new=fake_confirm):
            out = asyncio.run(
                client.checkin(client.Credential('AK', 'SK', 'ST')))
        self.assertEqual(claimed, [999])
        self.assertEqual(out['credits'], 50.0)

    def test_already_confirmed_daily_is_not_claimed_again(self) -> None:
        campaigns = [self._campaign(34, 'USER_LOGIN', 'CONFIRMED', amount=50)]

        async def fail(*args, **kwargs):
            raise AssertionError('已领取的签到不应再 claim/confirm')

        with mock.patch.object(client, 'fetch_campaigns',
                               new=mock.AsyncMock(return_value=campaigns)), \
                mock.patch.object(client, '_claim', new=fail), \
                mock.patch.object(client, '_confirm', new=fail):
            out = asyncio.run(
                client.checkin(client.Credential('AK', 'SK', 'ST')))
        self.assertTrue(out['ok'])
        self.assertEqual(out['credits'], 0.0)
        self.assertEqual(out['campaigns'][0]['message'], '已领取')
        # 今天已经领过：列表里这条是已到账，累计值要能补上 50。
        self.assertEqual(out['claimed_total'], 50.0)

    def test_claimed_credits_only_counts_credited_selected_campaigns(self) -> None:
        campaigns = [
            # 已到账的每日签到：算 50。
            self._campaign(34, 'USER_LOGIN', 'CONFIRMED', amount=50),
            # 同一活动重复出现在列表里：只算一次。
            self._campaign(34, 'USER_LOGIN', 'CONFIRMED', amount=50),
            # AUTO_GRANT 的新用户积分已直接入账：算 300。
            self._campaign(62, 'NEW_USER_REGISTER', 'CLAIMED', amount=300,
                           trigger_mode='AUTO_GRANT'),
            # ELIGIBLE / 未领取：不算。
            self._campaign(35, 'USER_LOGIN', 'ELIGIBLE', amount=50,
                           pending=50, claimable=True),
            # 学生认证 / 非积分单位：不算。
            self._campaign(39, 'STUDENT_CERTIFIED', 'CONFIRMED', amount=5000),
            {**self._campaign(63, 'USER_LOGIN', 'CONFIRMED', amount=50),
             'benefitUnit': 'TOKEN'},
        ]
        self.assertEqual(client.claimed_credits(campaigns), 350.0)

    def test_checkin_state_reads_daily_campaign_status(self) -> None:
        # 真实响应（2026-12）：今天在桌面端领过，34 是 CONFIRMED 且不可再领。
        state = client.checkin_state([
            self._campaign(62, 'NEW_USER_REGISTER', 'CLAIMED', amount=300,
                           trigger_mode='AUTO_GRANT'),
            self._campaign(34, 'USER_LOGIN', 'CONFIRMED', amount=50),
        ])
        self.assertTrue(state['known'])
        self.assertTrue(state['checked_in'])
        self.assertEqual(state['credits'], 50.0)
        self.assertEqual(state['campaign_id'], 34)

    def test_checkin_state_claimable_daily_is_not_checked_in(self) -> None:
        # 状态还留在旧值、但上游允许再领：不能当成「今天已签到」。
        state = client.checkin_state([
            self._campaign(34, 'USER_LOGIN', 'CONFIRMED', amount=50,
                           pending=50, claimable=True),
        ])
        self.assertTrue(state['known'])
        self.assertFalse(state['checked_in'])
        self.assertIsNone(state['credits'])

    def test_checkin_state_is_unknown_without_daily_campaign(self) -> None:
        state = client.checkin_state([
            self._campaign(62, 'NEW_USER_REGISTER', 'CLAIMED', amount=300),
            self._campaign(39, 'STUDENT_CERTIFIED', 'CONFIRMED', amount=5000),
        ])
        self.assertFalse(state['known'])
        self.assertFalse(state['checked_in'])

    def test_credit_package_parse_matches_desktop_metrics(self) -> None:
        out = client.parse_credit_package({
            'metrics': [
                {'name': 'usageTotalPackageCredit',
                 'package_credit_amount': 1000,
                 'package_credit_used': 250,
                 'package_credit_remain': 750,
                 'package_credit_expiring_amount': 100,
                 'value': 25},
                {'name': 'usageBasicPackageCredit',
                 'package_credit_amount': 800,
                 'package_credit_used': 200,
                 'package_credit_expiring_amount': 0},
            ],
            'package': {'status': 'normal', 'package_name_cn': '专业版',
                        'spec_code': 'pro', 'is_credit_package': True},
            'end_date': '2026-12-31T00:00:00Z',
        })
        self.assertIsNotNone(out)
        self.assertEqual(out['remaining'], 750.0)
        self.assertEqual(out['total'], 1000.0)
        self.assertEqual(out['used'], 250.0)
        self.assertEqual(out['percentage'], 25.0)
        self.assertEqual(out['basic']['used'], 200.0)
        self.assertEqual(out['status'], 'active')
        self.assertEqual(out['package_name'], '专业版')
        self.assertGreater(out['reset_at'], 0)

    def test_credit_package_parse_without_total_metric_is_none(self) -> None:
        # 没有主池指标时交给适配器回退累计领取量，不能把 0 当余额。
        self.assertIsNone(client.parse_credit_package({'metrics': []}))
        self.assertIsNone(client.parse_credit_package({'data': {'metrics': []}}))

    def test_credit_package_request_is_signed_with_auth_token(self) -> None:
        seen: dict = {}

        class FakeResponse:
            status_code = 200
            text = json.dumps({
                'metrics': [{'name': 'usageTotalPackageCredit',
                             'package_credit_amount': 10,
                             'package_credit_used': 2,
                             'package_credit_remain': 8}],
                'package': {'status': 'normal'},
            })

        async def fake_request(method, url, **kwargs):
            seen['url'] = url
            seen['headers'] = kwargs['headers']
            return FakeResponse()

        with mock.patch.object(client, '_request', new=fake_request):
            out = asyncio.run(client.fetch_credit_package(
                client.Credential('AK', 'SK', 'ST')))
        self.assertEqual(out['remaining'], 8.0)
        self.assertTrue(seen['url'].endswith(
            '/snap-manager/v1/statistics/plugin'))
        self.assertEqual(seen['headers']['x-auth-token'], 'ST')
        self.assertEqual(seen['headers']['X-Security-Token'], 'ST')
        # x-auth-token 必须计入 SignedHeaders，而不是签名后再挂上去。
        self.assertIn('x-auth-token', seen['headers']['Authorization'].lower())

    def test_credit_dump_writes_raw_response_when_enabled(self) -> None:
        class FakeResponse:
            status_code = 200
            text = json.dumps({
                'metrics': [{'name': 'usageTotalPackageCredit',
                             'package_credit_amount': 10,
                             'package_credit_used': 1,
                             'package_credit_remain': 9}],
                'package': {'status': 'normal'},
                'end_date': '2026-12-31T00:00:00Z',
            })

        async def fake_request(method, url, **kwargs):
            return FakeResponse()

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
                os.environ, {'WB_CODEARTS_DUMP_DIR': tmp}), \
                mock.patch.object(client, '_request', new=fake_request):
            out = asyncio.run(client.fetch_credit_package(
                client.Credential('AK', 'SK', 'ST')))
            files = list(Path(tmp).glob('credit-*.json'))
            self.assertEqual(len(files), 1)
            dumped = json.loads(files[0].read_text(encoding='utf-8'))
        self.assertEqual(out['remaining'], 9.0)
        self.assertEqual(dumped['metrics'][0]['package_credit_remain'], 9)

    def test_credit_requests_carry_plugin_headers(self) -> None:
        seen: dict[str, dict] = {}

        class FakeResponse:
            status_code = 200
            text = '{"code": 0, "data": {"items": []}}'

        async def fake_request(method, url, **kwargs):
            seen['headers'] = kwargs['headers']
            return FakeResponse()

        with mock.patch.object(client, '_request', new=fake_request):
            campaigns = asyncio.run(client.fetch_campaigns(
                client.Credential('AK', 'SK', 'ST')))
        self.assertEqual(campaigns, [])
        self.assertEqual(seen['headers']['plugin-name'], C.PLUGIN_NAME)
        self.assertEqual(seen['headers']['plugin-version'], C.PLUGIN_VERSION)
        self.assertEqual(len(seen['headers']['x-snap-traceid']), 32)


# ── 对话协议 ────────────────────────────────────────────────
class ChatProtocolTest(unittest.TestCase):
    def test_build_chat_body_is_always_streaming(self) -> None:
        body = client.build_chat_body(
            [{'role': 'user', 'content': 'hi'}], 'GLM-5.2', 'a' * 32,
            options={'stream': False, 'max_tokens': 10})
        self.assertTrue(body['stream'])
        self.assertEqual(body['model'], 'GLM-5.2')
        self.assertEqual(body['chat_id'], 'a' * 32)
        self.assertEqual(body['prompt_cache_key'], 'a' * 32)
        self.assertTrue(body['tool_stream'])
        self.assertEqual(body['max_tokens'], 10)

    def test_build_chat_body_merges_consecutive_turns(self) -> None:
        messages = [
            {'role': 'user', 'content': 'hi'},
            {'role': 'user', 'content': 'hello'},
            {'role': 'assistant', 'content': 'ok'},
            {'role': 'tool', 'tool_call_id': 't1', 'content': 'r'},
            {'role': 'user', 'content': [
                {'type': 'text', 'text': 'a'}, {'type': 'text', 'text': 'b'}]},
            {'role': 'user', 'content': 'c'},
        ]
        body = client.build_chat_body(messages, 'GLM-5.2', 'a' * 32)
        merged = body['messages']
        self.assertEqual(merged[0]['content'], 'hi\n\nhello')
        self.assertEqual(merged[1]['role'], 'assistant')
        self.assertEqual(merged[2]['role'], 'tool')
        self.assertEqual(merged[3]['content'], [
            {'type': 'text', 'text': 'a'},
            {'type': 'text', 'text': 'b'},
            {'type': 'text', 'text': 'c'}])
        # 入参不被修改。
        self.assertEqual(messages[0]['content'], 'hi')
        # 带 tool_calls 的 assistant 不参与合并。
        with_calls = [
            {'role': 'assistant', 'content': None,
             'tool_calls': [{'id': 'c1', 'type': 'function',
                             'function': {'name': 'f', 'arguments': '{}'}}]},
            {'role': 'assistant', 'content': 'x'},
        ]
        out = client.build_chat_body(with_calls, 'GLM-5.2', 'a' * 32)
        self.assertEqual(len(out['messages']), 2)

    def test_build_chat_body_sanitizes_seed_and_stop(self) -> None:
        messages = [{'role': 'user', 'content': 'hi'}]
        bad = client.build_chat_body(
            messages, 'GLM-5.2', 'a' * 32,
            options={'seed': 42, 'stop': ['a', 'b']})
        self.assertNotIn('seed', bad)
        self.assertNotIn('stop', bad)
        good = client.build_chat_body(
            messages, 'GLM-5.2', 'a' * 32,
            options={'seed': 1, 'stop': ['END']})
        self.assertEqual(good['seed'], 1)
        self.assertEqual(good['stop'], 'END')
        # max_completion_tokens 透传（本地校验也认这个字段）。
        long = client.build_chat_body(
            messages, 'GLM-5.2', 'a' * 32,
            options={'max_completion_tokens': 1024})
        self.assertEqual(long['max_completion_tokens'], 1024)

    def test_build_chat_body_thinking_defaults(self) -> None:
        messages = [{'role': 'user', 'content': 'hi'}]
        plain = client.build_chat_body(messages, 'GLM-5.2', 'a' * 32)
        self.assertEqual(plain['thinking'], {'type': 'enabled'})
        glm = client.build_chat_body(messages, 'glm-5.3', 'a' * 32)
        self.assertEqual(glm['thinking'], {'type': 'disabled'})
        tools = [{'type': 'function',
                  'function': {'name': 'f', 'parameters': {}}}]
        deepseek = client.build_chat_body(
            messages, 'deepseek-v4.1-flash', 'a' * 32,
            options={'tools': tools})
        self.assertEqual(deepseek['thinking'], {'type': 'disabled'})
        off = client.build_chat_body(
            messages, 'GLM-5.2', 'a' * 32,
            options={'reasoning_effort': 'none'})
        self.assertEqual(off['thinking'], {'type': 'disabled'})
        explicit = client.build_chat_body(
            messages, 'GLM-5.2', 'a' * 32,
            options={'thinking': {'type': 'disabled'}})
        self.assertEqual(explicit['thinking'], {'type': 'disabled'})

    def test_chat_id_is_32_hex(self) -> None:
        chat_id = client.new_chat_id()
        self.assertEqual(len(chat_id), 32)
        int(chat_id, 16)

    def test_chat_id_for_is_stable_per_conversation(self) -> None:
        first = client.chat_id_for('messages:abc')
        self.assertEqual(first, client.chat_id_for('messages:abc'))
        self.assertEqual(len(first), 32)
        int(first, 16)
        self.assertNotEqual(first, client.chat_id_for('messages:def'))
        # 没有会话键时才退回随机：两次调用必须不同。
        self.assertNotEqual(client.chat_id_for(''), client.chat_id_for(''))

    def test_session_id_is_derived_from_chat_id(self) -> None:
        chat_id = 'b' * 32
        self.assertEqual(client.session_id_for(chat_id),
                         client.session_id_for(chat_id))
        self.assertEqual(len(client.session_id_for(chat_id)), 32)

    def test_chat_headers_put_benefit_before_signing(self) -> None:
        cred = client.Credential('AK', 'SK', 'TOK')
        headers = client._chat_headers(cred, b'{}', chat_id='c' * 32,
                                       session_id='d' * 32, benefit=True)
        auth = headers['Authorization']
        self.assertIn('maas_type', auth, 'maas_type 必须在签名前加上')
        # Chat-Id / Session-Id 在签名之后设置，不计入 SignedHeaders。
        self.assertNotIn('chat-id', auth.lower())
        self.assertNotIn('session-id', auth.lower())
        self.assertEqual(headers['Chat-Id'], 'c' * 32)
        self.assertEqual(headers['Session-Id'], 'd' * 32)

    def test_stream_translator_treats_text_as_cumulative(self) -> None:
        translator = client.StreamTranslator('codearts/GLM-5.2')
        out: list[dict] = []
        out += translator.feed('', {'text': '你'})
        out += translator.feed('', {'text': '你好'})
        out += translator.feed('', {'text': '你好，世界'})
        text = ''.join(chunk['choices'][0]['delta'].get('content') or ''
                       for chunk in out)
        # 累计全文是替换语义：拼回去必须正好一份，不能是「你你你好…」。
        self.assertEqual(text, '你好，世界')
        tail = translator.finish_chunks()
        self.assertEqual(tail[-1]['choices'][0]['finish_reason'], 'stop')

    def test_stream_translator_handles_delta_and_reasoning(self) -> None:
        translator = client.StreamTranslator('codearts/x')
        out: list[dict] = []
        out += translator.feed('reasoning', {'text': '想一下'})
        out += translator.feed('', {'delta': {'content': '答'}})
        out += translator.feed('', {'delta': {'content': '案'}})
        content = ''.join(c['choices'][0]['delta'].get('content') or ''
                          for c in out)
        reasoning = ''.join(c['choices'][0]['delta'].get('reasoning_content') or ''
                            for c in out)
        self.assertEqual(content, '答案')
        self.assertEqual(reasoning, '想一下')

    def test_stream_translator_emits_tool_call_deltas(self) -> None:
        translator = client.StreamTranslator('codearts/x')
        out: list[dict] = []
        out += translator.feed('', {'delta': {'tool_calls': [{
            'index': 0, 'id': 'call_1', 'type': 'function',
            'function': {'name': 'read_file', 'arguments': '{"pa'}}]}})
        out += translator.feed('', {'delta': {'tool_calls': [{
            'index': 0, 'function': {'arguments': 'th":"a.txt"}'}}]}})
        calls = [chunk['choices'][0]['delta']['tool_calls'][0]
                 for chunk in out if chunk['choices'][0]['delta'].get('tool_calls')]
        self.assertEqual(calls[0]['id'], 'call_1')
        self.assertEqual(calls[0]['function']['name'], 'read_file')
        # 名字只发一次，参数按增量拼回去正好一份完整 JSON。
        self.assertEqual(sum(1 for call in calls
                             if call['function'].get('name')), 1)
        self.assertEqual(''.join(call['function'].get('arguments') or ''
                                 for call in calls), '{"path":"a.txt"}')
        tail = translator.finish_chunks()
        self.assertEqual(tail[-1]['choices'][0]['finish_reason'], 'tool_calls')

    def test_stream_translator_skips_empty_tool_call_frame(self) -> None:
        translator = client.StreamTranslator('codearts/x')
        # 只带 index 的空片不能先用合成 id 占位，否则后续工具结果对不上。
        empty = translator.feed('', {'delta': {'tool_calls': [{'index': 0}]}})
        self.assertFalse(any(c['choices'][0]['delta'].get('tool_calls')
                             for c in empty))
        out = translator.feed('', {'delta': {'tool_calls': [{
            'index': 0, 'id': 'call_9', 'type': 'function',
            'function': {'name': 'write_file', 'arguments': '{}'}}]}})
        calls = [c['choices'][0]['delta']['tool_calls'][0]
                 for c in out if c['choices'][0]['delta'].get('tool_calls')]
        self.assertEqual(calls[0]['id'], 'call_9')
        self.assertEqual(calls[0]['function']['name'], 'write_file')

    def test_stream_translator_reads_choice_finish_reason(self) -> None:
        # 上游把 finish_reason 放在 choices[0] 的兄弟字段：`length` 不能被
        # 悄悄改成 `stop`，否则客户端会以为「正常答完」而不是「被截断」。
        translator = client.StreamTranslator('codearts/x')
        translator.feed('', {'choices': [{
            'index': 0, 'delta': {'content': 'hi'},
            'finish_reason': None}]})
        tail = translator.finish_chunks()
        self.assertEqual(tail[-1]['choices'][0]['finish_reason'], 'stop')
        translator = client.StreamTranslator('codearts/x')
        translator.feed('', {'choices': [{
            'index': 0, 'delta': {'content': 'hi'},
            'finish_reason': 'length'}]})
        self.assertEqual(
            translator.finish_chunks()[-1]['choices'][0]['finish_reason'],
            'length')

    def test_aggregate_marks_tool_calls_finish_reason(self) -> None:
        data = client.aggregate(
            [('', {'delta': {'tool_calls': [{
                'index': 0, 'id': 'call_1', 'type': 'function',
                'function': {'name': 'read_file',
                             'arguments': '{"path":"a.txt"}'}}]}}),
             ('', {'text': '[DONE]'})],
            'codearts/x')
        message = data['choices'][0]['message']
        self.assertEqual(message['tool_calls'][0]['id'], 'call_1')
        self.assertIsNone(message['content'])
        self.assertEqual(data['choices'][0]['finish_reason'], 'tool_calls')

    def test_iter_events_dumps_raw_sse_when_enabled(self) -> None:
        class FakeLines:
            def __init__(self, lines: list[str]) -> None:
                self._it = iter(lines)

            def __aiter__(self) -> 'FakeLines':
                return self

            async def __anext__(self) -> str:
                try:
                    return next(self._it)
                except StopIteration:
                    raise StopAsyncIteration

        class FakeStream:
            def __init__(self, prefetched: list[str],
                         lines: list[str]) -> None:
                self.prefetched = prefetched
                self._lines = FakeLines(lines)

        payload = {'delta': {'tool_calls': [{
            'index': 0, 'id': 'call_1', 'type': 'function',
            'function': {'name': 'read_file', 'arguments': '{}'}}]}}
        stream = FakeStream(['data: ' + json.dumps(payload)],
                            ['data: [DONE]'])

        async def run() -> list[tuple[str, object]]:
            return [event async for event in client.iter_events(stream)]

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
                os.environ, {'WB_CODEARTS_DUMP_DIR': tmp}):
            events = asyncio.run(run())
            files = list(Path(tmp).glob('chat-stream-*.sse'))
            self.assertEqual(len(files), 1)
            raw = files[0].read_text(encoding='utf-8')
        self.assertIn('"tool_calls"', raw)
        self.assertIn('[DONE]', raw)
        self.assertEqual(events[0][1], payload)

    def test_done_marker_closes_stream(self) -> None:
        translator = client.StreamTranslator('codearts/x')
        translator.feed('', {'text': 'hi'})
        translator.feed('', {'text': '[DONE]'})
        self.assertEqual(translator.finish, 'stop')

    def test_embedded_error_raises(self) -> None:
        translator = client.StreamTranslator('codearts/x')
        with self.assertRaises(PlatformError):
            translator.feed('', {'error_code': 'tm.00001041',
                                 'error_msg': '并发会话超限'})

    def test_aggregate_returns_chat_completion(self) -> None:
        data = client.aggregate(
            [('', {'text': '你好'}),
             ('', {'text': '你好世界', 'usage': {'prompt_tokens': 3,
                                                'completion_tokens': 4}})],
            'codearts/GLM-5.2')
        self.assertEqual(data['object'], 'chat.completion')
        self.assertEqual(data['choices'][0]['message']['content'], '你好世界')
        self.assertEqual(data['usage']['total_tokens'], 7)

    def test_classify_maps_rate_limit_and_model_errors(self) -> None:
        rate = client.classify(200, {'error_code': 'tm.00001041',
                                     'error_msg': '并发会话超限'})
        self.assertIsNotNone(rate)
        self.assertEqual(rate.status, 429)
        model = client.classify(200, {'error_code': 'InferHub.002002009.404',
                                      'error_msg': 'model is not registered'})
        self.assertIsNotNone(model)
        self.assertEqual(model.status, 400)
        self.assertIsNone(client.classify(200, {'text': 'ok'}))

    def test_classify_maps_new_param_error_codes_to_400(self) -> None:
        """001001014 工具类型 / 001001028 top_p=0 也是请求问题，不是账号故障。

        参考仓 bc261fc330：这两类业务码以 406 结尾，旧口径会落到 502 并被当成
        上游故障轮转、冷却账号。
        """
        for payload in (
            {'error_code': 'InferHub.001001014.406',
             'error_msg': 'Tool type is invalid'},
            {'error_code': 'InferHub.001001028.406',
             'error_msg': 'top_p cannot be zero'},
            {'error_code': 'InferHub.001001005.400',
             'error_msg': 'The request param is invalid'},
            {'error_code': 'InferHub.001001017.400',
             'error_msg': 'length over limit'},
        ):
            with self.subTest(code=payload['error_code']):
                err = client.classify(200, payload)
                self.assertIsNotNone(err)
                self.assertEqual(err.status, 400)
                self.assertTrue(C.is_bad_request(payload['error_code']))
                self.assertFalse(C.is_model_error(payload['error_msg']))

    def test_gateway_transient_and_waf_classification(self) -> None:
        apig = 'InferHub.APIG.0101.404 The API does not exist or has not been published'
        self.assertTrue(C.is_gateway_transient(apig))
        self.assertFalse(C.is_waf_block(apig))
        waf = 'InferHub.MaaS.003002002.502 CloudWAF 访问被拦截！'
        self.assertTrue(C.is_gateway_transient(waf))
        self.assertTrue(C.is_waf_block(waf))
        # 401 的文本分类不改变鉴权优先级（由 adapter 先判 401）。
        self.assertFalse(C.is_gateway_transient('plain upstream error'))
        self.assertTrue(C.is_queue_limit('tm.00001041 并发会话超限'))
        self.assertTrue(C.is_queue_limit('inferhub.modelarts.81111.429'))

    def test_content_rejection_is_terminal_client_error(self) -> None:
        """`InferHub.ModelArts.81011.403` = 内容安全拒答，不是账号故障。

        轮转循环对 400 直接 raise：不换号、不冷却、不禁用账号、不解绑亲和
        （raccoon/coding2api `c006bd1e5b9f`）。
        """
        err = client.classify(403, {'error_code': 'InferHub.ModelArts.81011.403',
                                    'error_msg': 'content safety'})
        self.assertIsNotNone(err)
        self.assertEqual(err.status, 400)
        self.assertEqual(err.code, 'content_rejected')
        # 普通 403 仍按「该账号不能做这件事」走原轮转语义。
        plain = client.classify(403, {'error_code': 'InferHub.MaaS.003002002.403',
                                      'error_msg': 'no permission'})
        self.assertEqual(plain.status, 403)
        self.assertEqual(plain.code, 'forbidden')

    def test_content_rejection_marker_matching_is_not_bare_numeric(self) -> None:
        """裸数字串不误命中：错误体里 requestId / traceid 常带 81011 之类的串。"""
        self.assertFalse(C.is_content_rejection(
            'requestId=abc81011def traceid=810119999'))
        self.assertFalse(C.is_content_rejection('inferhub.modelarts.81011.429'))
        self.assertTrue(C.is_content_rejection(
            'InferHub.ModelArts.81011.403'))
        self.assertTrue(C.is_content_rejection('内容安全审核未通过'))

    def test_oversized_image_body_rejected_locally(self) -> None:
        """图片 base64 总量超限在出站前本地 400，不发给上游等 413。"""
        big = 'A' * (client.IMAGE_BODY_LIMIT_BYTES + 1)
        messages = [{'role': 'user', 'content': [
            {'type': 'image_url',
             'image_url': {'url': f'data:image/png;base64,{big}'}}]}]
        with self.assertRaises(PlatformError) as cm:
            client.build_chat_body(messages, 'GLM-5.2', 'a' * 32)
        self.assertEqual(cm.exception.status, 400)
        self.assertEqual(cm.exception.code, 'image_too_large')

    def test_image_body_counting_ignores_remote_urls_and_under_limit(self) -> None:
        """远程 http(s) 图片不在请求体里，不计入；阈值内正常出站。"""
        small = 'A' * (client.IMAGE_BODY_LIMIT_BYTES - 10)
        messages = [{'role': 'user', 'content': [
            {'type': 'image_url',
             'image_url': {'url': f'data:image/png;base64,{small}'}},
            {'type': 'image_url', 'image_url': {'url': 'https://x/y.png'}},
            {'type': 'input_image',
             'image_url': {'url': 'data:image/jpeg;base64,QUJD'}},
        ]}]
        body = client.build_chat_body(messages, 'GLM-5.2', 'a' * 32)
        self.assertEqual(body['model'], 'GLM-5.2')
        # 总量只算 data URL 的 base64 载荷（远程不计；input_image 的 QUJD = 4 字节）。
        self.assertEqual(
            client._image_body_bytes(messages),
            client.IMAGE_BODY_LIMIT_BYTES - 10 + 4)

    def test_normalize_token_response_reads_credentials(self) -> None:
        out = client.normalize_token_response({
            'user_id': 'u-1', 'user_name': 'alice', 'domain_id': 'd-1',
            'refresh_token': 'RT',
            'credentials': {'access_key_id': 'AK', 'secret_access_key': 'SK',
                            'security_token': 'ST',
                            'expiration': '2030-01-01T00:00:00Z'}})
        self.assertEqual(out['security_token'], 'ST')
        self.assertEqual(out['refresh_token'], 'RT')
        self.assertGreater(out['expires_at'], 0)

    def test_normalize_token_response_reads_legacy_ticket(self) -> None:
        out = client.normalize_token_response({
            'credential': {'access': 'AK', 'secret': 'SK',
                           'securitytoken': 'ST',
                           'expires_at': '2030-01-01T00:00:00Z'}})
        self.assertEqual(out['access_key_id'], 'AK')
        self.assertEqual(out['security_token'], 'ST')

    def test_normalize_token_response_requires_security_token(self) -> None:
        with self.assertRaises(PlatformError):
            client.normalize_token_response({'user_id': 'u-1'})


# ── 适配器 ──────────────────────────────────────────────────
class CodeArtsAdapterTest(_DbCase):
    def setUp(self) -> None:
        super().setUp()
        catalog.reset_source_backoff()
        self.adapter = CodeArtsAdapter()

    def _seed(self, uid: str = 'ca_1', **overrides) -> dict:
        jwk = overrides.pop('dpopJwk', None) or dpop.generate_jwk()
        data = {
            'uid': uid,
            'userName': overrides.pop('userName', 'alice'),
            'accessKeyId': 'AK-' + uid,
            'secretAccessKey': 'SK-' + uid,
            'securityToken': 'ST-' + uid,
            'expiredAt': store.iso_from_epoch(time.time() + 3600),
            'refreshToken': 'RT-' + uid,
            'codeVerifier': 'verifier-' + uid,
            'clientId': C.CLIENT_ID,
            'dpopJwk': jwk,
            'loginState': '正常',
        }
        data.update(overrides)
        store.save_account(data)
        return data

    # ── 导入 / 导出 ───────────────────────────────────────
    def test_import_account_keeps_dpop_key_and_derives_uid(self) -> None:
        jwk = dpop.generate_jwk()
        public = self.adapter.import_account({
            'user_id': 'u-77', 'user_name': 'bob',
            'refresh_token': 'RT-77', 'code_verifier': 'v-77',
            'credentials': {'access_key_id': 'AK', 'secret_access_key': 'SK',
                            'security_token': 'ST',
                            'expiration': '2030-01-01T00:00:00Z'},
            'dpop_private_key': jwk})
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['refreshToken'], 'RT-77')
        self.assertEqual(raw['codeVerifier'], 'v-77')
        self.assertEqual(raw['clientId'], C.CLIENT_ID)
        self.assertEqual(dpop.normalize_jwk(raw['dpopJwk']), dpop.normalize_jwk(jwk))
        self.assertEqual(raw['loginState'], '正常')

    def test_import_account_requires_some_credential(self) -> None:
        with self.assertRaises(PlatformError):
            self.adapter.import_account({'name': 'nothing'})

    def test_import_account_rejects_broken_dpop_key(self) -> None:
        with self.assertRaises(PlatformError) as ctx:
            self.adapter.import_account({
                'user_id': 'u-1', 'refresh_token': 'RT',
                'dpop_private_key': {'kty': 'EC', 'crv': 'P-256',
                                     'x': 'AA', 'y': 'AA', 'd': 'AA'}})
        self.assertEqual(ctx.exception.status, 400)

    def test_export_accounts_includes_secrets(self) -> None:
        self._seed()
        exported = self.adapter.export_accounts()
        self.assertEqual(exported[0]['secretAccessKey'], 'SK-ca_1')

    # ── 令牌轮换 ──────────────────────────────────────────
    def test_refresh_persists_new_tokens_before_use(self) -> None:
        self._seed(expiredAt=store.iso_from_epoch(time.time() - 10))
        seen: dict = {}

        async def fake_refresh(refresh_token, verifier, jwk, **kwargs):
            # 一次性 refresh token：请求发出前旧值必须还在文件里（还没轮换），
            # 但**返回值**必须已经落盘后才能被使用。
            seen['refresh'] = refresh_token
            seen['verifier'] = verifier
            return {'access_key_id': 'AK-NEW', 'secret_access_key': 'SK-NEW',
                    'security_token': 'ST-NEW',
                    'refresh_token': 'RT-NEW',
                    'expires_at': time.time() + 3600,
                    'expiration': store.iso_from_epoch(time.time() + 3600),
                    'user_id': 'u-1', 'user_name': 'alice', 'domain_id': 'd-1'}

        with mock.patch.object(client, 'refresh', new=fake_refresh):
            cred = asyncio.run(self.adapter._token_for(
                store.read_account('ca_1'), proxy=None))

        self.assertEqual(cred.security_token, 'ST-NEW')
        self.assertEqual(seen['refresh'], 'RT-ca_1')
        self.assertEqual(seen['verifier'], 'verifier-ca_1')
        raw = store.read_account('ca_1')
        # 刷新成功必须**先落盘再使用**：文件里已经是新的一组。
        self.assertEqual(raw['refreshToken'], 'RT-NEW')
        self.assertEqual(raw['securityToken'], 'ST-NEW')
        self.assertEqual(raw['accessKeyId'], 'AK-NEW')

    def test_refresh_failure_marks_login_expired(self) -> None:
        self._seed(expiredAt=store.iso_from_epoch(time.time() - 10))

        async def fake_refresh(*args, **kwargs):
            raise PlatformError('invalid_grant', status=401,
                                code='login_expired')

        with mock.patch.object(client, 'refresh', new=fake_refresh):
            with self.assertRaises(PlatformError):
                asyncio.run(self.adapter._token_for(
                    store.read_account('ca_1'), proxy=None))
        self.assertEqual(store.read_account('ca_1')['loginState'], '登录已失效')

    def test_missing_dpop_key_fails_without_spending_refresh_token(self) -> None:
        self._seed(expiredAt=store.iso_from_epoch(time.time() - 10),
                   dpopJwk={'kty': 'EC', 'crv': 'P-256', 'x': 'AA',
                            'y': 'AA', 'd': 'AA'})
        called = []

        async def fake_refresh(*args, **kwargs):
            called.append(1)
            return {}

        with mock.patch.object(client, 'refresh', new=fake_refresh):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter._token_for(
                    store.read_account('ca_1'), proxy=None))
        self.assertEqual(ctx.exception.status, 401)
        self.assertFalse(called, '私钥不可用时不能拿 refresh token 去试')

    def test_credential_without_refresh_token_requires_relogin(self) -> None:
        self._seed(refreshToken='', expiredAt=store.iso_from_epoch(
            time.time() - 10))
        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(self.adapter._token_for(
                store.read_account('ca_1'), proxy=None))
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(ctx.exception.code, 'login_expired')

    # ── 模型目录 ──────────────────────────────────────────
    def test_list_models_falls_back_to_seed(self) -> None:
        models = asyncio.run(self.adapter.list_models())
        ids = {m['id'] for m in models}
        self.assertIn('codearts/GLM-5.2', ids)
        self.assertIn('codearts/glm-5.3-flash', ids)
        self.assertTrue(all(m['realm'] == 'cn' for m in models))
        # 26.10 起限时体验模型已进内置表，冷启动不再猜 benefit。
        free = [m for m in models if m['id'] == 'codearts/glm-5.3-flash'][0]
        self.assertFalse(free['free'])
        self.assertEqual(free['badge'], '')

    def test_list_models_saves_per_account_catalog(self) -> None:
        self._seed()
        live = [{'id': 'GLM-5.2', 'name': 'GLM 5.2', 'context_length': 128000,
                 'max_tokens': 4096, 'benefit': False}]

        async def fake_discover(cred, uid, **kwargs):
            return live

        with mock.patch.object(catalog, 'discover', new=fake_discover), \
                mock.patch.object(self.adapter, '_token_for',
                                  new=mock.AsyncMock(
                                      return_value=client.Credential('AK', 'SK',
                                                                     'ST'))):
            models = asyncio.run(self.adapter.list_models(refresh=True))
        self.assertEqual(models[0]['id'], 'codearts/GLM-5.2')
        self.assertEqual(models[0]['context_window'], 128000)
        self.assertEqual(store.list_accounts()[0]['uid'], 'ca_1')
        self.assertTrue(catalog.cache_get('ca_1'))

    def test_unknown_model_is_rejected_only_with_live_catalog(self) -> None:
        self._seed()
        # 冷启动只有种子：这时不能拿种子去判「未知」，否则会误拒合法模型。
        self.adapter._assert_known_model('some-new-model')
        catalog.cache_put('ca_1', [{'id': 'GLM-5.2'}])
        with self.assertRaises(PlatformError) as ctx:
            self.adapter._assert_known_model('some-new-model')
        self.assertEqual(ctx.exception.code, 'model_not_found')
        self.adapter._assert_known_model('glm-5.2')

    def test_request_params_validated_before_upstream(self) -> None:
        """max_tokens 超模型上限 / top_p=0 在本地就返回 400（参考仓 bc261fc330）。"""
        self._seed()
        catalog.cache_put('ca_1', [
            {'id': 'GLM-5.2', 'max_tokens': 65536}])
        # 上限之内：放行。
        self.adapter._assert_request_params('GLM-5.2', {'max_tokens': 65536})
        self.adapter._assert_request_params('glm-5.2', {'max_completion_tokens': 1024})
        for body in ({'max_tokens': 65537}, {'max_completion_tokens': 70000}):
            with self.subTest(body=body), self.assertRaises(PlatformError) as ctx:
                self.adapter._assert_request_params('GLM-5.2', body)
            self.assertEqual(ctx.exception.status, 400)
            self.assertEqual(ctx.exception.code, 'invalid_request')
            self.assertIn('65536', ctx.exception.message)
        # 目录里没有该模型 / 没有 max_tokens：保持透传，不拿猜测值拦客户端。
        self.adapter._assert_request_params('some-unlisted-model',
                                            {'max_tokens': 100000})
        catalog.cache_put('ca_1', [{'id': 'GLM-5.2'}])
        self.adapter._assert_request_params('GLM-5.2', {'max_tokens': 100000})
        # top_p 必须是 (0, 1] 数值；bool 在 Python 里是 int 子类，必须显式排除。
        for value in (0, -0.1, 1.1, True, False, '0.5'):
            with self.subTest(top_p=value), self.assertRaises(PlatformError) as ctx:
                self.adapter._assert_request_params('GLM-5.2', {'top_p': value})
            self.assertEqual(ctx.exception.status, 400)
            self.assertEqual(ctx.exception.code, 'invalid_request')
        self.adapter._assert_request_params('GLM-5.2', {'top_p': 1})
        self.adapter._assert_request_params('GLM-5.2', {'top_p': 0.5})
        self.adapter._assert_request_params('GLM-5.2', {'top_p': None})

    def test_upstream_model_normalizes_case_and_alias(self) -> None:
        self.assertEqual(self.adapter.upstream_model('default'), C.DEFAULT_MODEL)
        self.assertEqual(self.adapter.upstream_model(''), C.DEFAULT_MODEL)
        self.assertEqual(self.adapter.upstream_model('glm-5.2'), 'GLM-5.2')
        self.assertEqual(self.adapter.upstream_model('snap-chat'), 'GLM-5.2')

    # ── 对话 ──────────────────────────────────────────────
    def _fake_stream(self, lines: list[str]):
        class FakeResponse:
            def __init__(self) -> None:
                self.closed = False

            async def aclose(self) -> None:
                self.closed = True

        response = FakeResponse()

        async def opener():
            async def gen():
                for line in lines:
                    yield line
            return client.ChatStream(response, gen(), [])

        return response, opener

    def test_stream_relay_rewrites_cumulative_text(self) -> None:
        self._seed()
        response, opener = self._fake_stream([
            'data: {"text": "你"}',
            'data: {"text": "你好"}',
            'data: {"text": "[DONE]"}',
        ])
        seen: dict = {}

        async def fake_open(cred, payload, **kwargs):
            seen['payload'] = payload
            seen['benefit'] = kwargs.get('benefit')
            return await opener()

        async def collect() -> list[dict]:
            with mock.patch.object(client, 'open_chat', new=fake_open), \
                    mock.patch.object(self.adapter, '_token_for',
                                      new=mock.AsyncMock(
                                          return_value=client.Credential(
                                              'AK', 'SK', 'ST'))):
                chat = await self.adapter.chat(
                    'glm-5.2', {'messages': [{'role': 'user', 'content': 'hi'}],
                                'stream': True})
                out = [chunk async for chunk in chat.stream]
                await chat.aclose()
                return out

        chunks = asyncio.run(collect())
        text = ''.join(c['choices'][0]['delta'].get('content') or ''
                       for c in chunks)
        self.assertEqual(text, '你好')
        self.assertEqual(chunks[-1]['choices'][0]['finish_reason'], 'stop')
        self.assertEqual(seen['payload']['model'], 'GLM-5.2')
        self.assertFalse(seen['benefit'])
        self.assertTrue(response.closed)

    def test_same_conversation_reuses_upstream_chat_id(self) -> None:
        self._seed()
        seen: list[str] = []
        _, opener = self._fake_stream(['data: {"text": "ok"}',
                                       'data: {"text": "[DONE]"}'])

        async def fake_open(cred, payload, **kwargs):
            seen.append(kwargs['chat_id'])
            return await opener()

        async def fake_token(account, *, proxy=None, force=False):
            return client.Credential('AK', 'SK', 'ST')

        async def call(text: str) -> None:
            with mock.patch.object(client, 'open_chat', new=fake_open), \
                    mock.patch.object(self.adapter, '_token_for',
                                      new=fake_token):
                chat = await self.adapter.chat(
                    'glm-5.2',
                    {'messages': [{'role': 'user', 'content': text}],
                     'stream': True})
                [chunk async for chunk in chat.stream]
                await chat.aclose()

        async def run() -> None:
            await call('same conversation')
            await call('same conversation')
            await call('another conversation')

        asyncio.run(run())
        # 同一段对话的两轮必须复用同一个 chat_id（= 同一个上游会话槽）；
        # 换了对话才允许新开一个。
        self.assertEqual(len(seen), 3)
        self.assertEqual(seen[0], seen[1])
        self.assertNotEqual(seen[0], seen[2])

    def test_queue_limit_waits_and_retries_before_failing(self) -> None:
        self._seed()
        attempts: list[int] = []
        _, opener = self._fake_stream(['data: {"text": "ok"}',
                                       'data: {"text": "[DONE]"}'])

        async def fake_open(cred, payload, **kwargs):
            attempts.append(1)
            if len(attempts) == 1:
                raise PlatformError(
                    'TM.00001041 并发会话数已达上限(3个)，请关闭部分会话后重试。',
                    status=429, code='upstream_error')
            return await opener()

        async def fake_token(account, *, proxy=None, force=False):
            return client.Credential('AK', 'SK', 'ST')

        async def run() -> None:
            with mock.patch.object(client, 'open_chat', new=fake_open), \
                    mock.patch.object(self.adapter, '_token_for',
                                      new=fake_token), \
                    mock.patch('server.platforms.codearts.adapter.'
                               'QUEUE_RETRY_DELAY', 0):
                chat = await self.adapter.chat(
                    'glm-5.2',
                    {'messages': [{'role': 'user', 'content': 'hi'}],
                     'stream': True})
                [chunk async for chunk in chat.stream]
                await chat.aclose()

        asyncio.run(run())
        # 单账号排队已满时，先等一轮再重扫，而不是立刻回 429。
        self.assertEqual(len(attempts), 2)
        self.assertFalse(store.is_cooling(store.read_account('ca_1')))

    def test_benefit_model_sends_maas_type(self) -> None:
        self._seed()
        # 只有目录里明确标了 benefit 的模型才带 maas_type（种子不再猜福利）。
        catalog.cache_put('ca_1', [{'id': 'glm-5.3-flash', 'benefit': True}])
        _, opener = self._fake_stream(['data: {"text": "ok"}',
                                       'data: {"text": "[DONE]"}'])
        seen: dict = {}

        async def fake_open(cred, payload, **kwargs):
            seen['benefit'] = kwargs.get('benefit')
            return await opener()

        async def run() -> None:
            with mock.patch.object(client, 'open_chat', new=fake_open), \
                    mock.patch.object(self.adapter, '_token_for',
                                      new=mock.AsyncMock(
                                          return_value=client.Credential(
                                              'AK', 'SK', 'ST'))):
                chat = await self.adapter.chat(
                    'glm-5.3-flash',
                    {'messages': [{'role': 'user', 'content': 'hi'}],
                     'stream': True})
                [chunk async for chunk in chat.stream]
                await chat.aclose()

        asyncio.run(run())
        self.assertTrue(seen['benefit'])

    def test_non_stream_request_is_aggregated_locally(self) -> None:
        self._seed()
        _, opener = self._fake_stream([
            'data: {"text": "你"}',
            'data: {"text": "你好", "usage": {"prompt_tokens": 2,'
            ' "completion_tokens": 3}}',
            'data: {"text": "[DONE]"}',
        ])
        seen: dict = {}

        async def fake_open(cred, payload, **kwargs):
            seen['payload'] = payload
            return await opener()

        async def run():
            with mock.patch.object(client, 'open_chat', new=fake_open), \
                    mock.patch.object(self.adapter, '_token_for',
                                      new=mock.AsyncMock(
                                          return_value=client.Credential(
                                              'AK', 'SK', 'ST'))):
                return await self.adapter.chat(
                    'GLM-5.2', {'messages': [{'role': 'user', 'content': 'hi'}],
                                'stream': False})

        chat = asyncio.run(run())
        # 上游永远走 SSE；非流式在本地聚合，且不能把 stream=False 发给上游。
        self.assertTrue(seen['payload']['stream'])
        self.assertIsNotNone(chat.payload)
        self.assertEqual(chat.payload['choices'][0]['message']['content'],
                         '你好')
        self.assertEqual(chat.payload['usage']['total_tokens'], 5)

    def test_model_spelling_error_retries_once_and_is_remembered(self) -> None:
        self._seed()
        attempts: list[str] = []
        _, opener = self._fake_stream(['data: {"text": "ok"}',
                                       'data: {"text": "[DONE]"}'])

        async def fake_open(cred, payload, **kwargs):
            attempts.append(payload['model'])
            if len(attempts) == 1:
                raise PlatformError('tm.000010051 无权调用该模型', status=400,
                                    code='upstream_error')
            return await opener()

        async def run() -> None:
            with mock.patch.object(client, 'open_chat', new=fake_open), \
                    mock.patch.object(self.adapter, '_token_for',
                                      new=mock.AsyncMock(
                                          return_value=client.Credential(
                                              'AK', 'SK', 'ST'))):
                chat = await self.adapter.chat(
                    'glm-5.2',
                    {'messages': [{'role': 'user', 'content': 'hi'}],
                     'stream': True})
                [chunk async for chunk in chat.stream]
                await chat.aclose()

        asyncio.run(run())
        self.assertEqual(len(attempts), 2)
        self.assertNotEqual(attempts[0], attempts[1])
        # 成功的拼写被记住：下一次直接用它。
        self.assertEqual(
            self.adapter._model_ids[('glm-5.2', False)], attempts[1])

    def test_thinking_rejection_strips_param_and_retries_once(self) -> None:
        self._seed()
        seen: list[dict] = []
        _, opener = self._fake_stream(['data: {"text": "ok"}',
                                       'data: {"text": "[DONE]"}'])

        async def fake_open(cred, payload, **kwargs):
            seen.append(dict(payload))
            if len(seen) == 1:
                raise PlatformError('InferHub.001001005 thinking not supported',
                                    status=400, code='upstream_error')
            return await opener()

        async def run() -> None:
            with mock.patch.object(client, 'open_chat', new=fake_open), \
                    mock.patch.object(self.adapter, '_token_for',
                                      new=mock.AsyncMock(
                                          return_value=client.Credential(
                                              'AK', 'SK', 'ST'))):
                chat = await self.adapter.chat(
                    'glm-5.2',
                    {'messages': [{'role': 'user', 'content': 'hi'}],
                     'stream': True})
                [chunk async for chunk in chat.stream]
                await chat.aclose()

        asyncio.run(run())
        self.assertEqual(len(seen), 2)
        self.assertIn('thinking', seen[0])
        self.assertNotIn('thinking', seen[1])

    def test_gateway_transient_rotates_without_cooling_accounts(self) -> None:
        self._seed('ca_1')
        self._seed('ca_2')
        _, opener = self._fake_stream([
            'data: {"text": "ok"}', 'data: {"text": "[DONE]"}'])
        attempts: list[str] = []

        async def fake_open(cred, payload, **kwargs):
            attempts.append(cred.security_token)
            if len(attempts) == 1:
                raise PlatformError(
                    'InferHub.APIG.0101.404 The API does not exist or has '
                    'not been published', status=502, code='upstream_error')
            return await opener()

        async def fake_token(account, *, proxy=None, force=False):
            return client.Credential(account['accessKeyId'],
                                     account['secretAccessKey'],
                                     account['securityToken'])

        async def run() -> None:
            with mock.patch.object(client, 'open_chat', new=fake_open), \
                    mock.patch.object(self.adapter, '_token_for',
                                      new=fake_token):
                chat = await self.adapter.chat(
                    'glm-5.2',
                    {'messages': [{'role': 'user', 'content': 'hi'}],
                     'stream': True})
                [chunk async for chunk in chat.stream]
                await chat.aclose()

        asyncio.run(run())
        self.assertEqual(len(attempts), 2)
        self.assertFalse(store.is_cooling(store.read_account('ca_1')))
        self.assertFalse(store.is_cooling(store.read_account('ca_2')))

    def test_waf_block_terminates_without_rotation_or_cooling(self) -> None:
        self._seed('ca_1')
        self._seed('ca_2')
        attempts: list[str] = []

        async def fake_open(cred, payload, **kwargs):
            attempts.append(cred.security_token)
            raise PlatformError(
                'InferHub.MaaS.003002002.502 CloudWAF 访问被拦截！',
                status=502, code='upstream_error')

        async def fake_token(account, *, proxy=None, force=False):
            return client.Credential(account['accessKeyId'],
                                     account['secretAccessKey'],
                                     account['securityToken'])

        async def run() -> None:
            with mock.patch.object(client, 'open_chat', new=fake_open), \
                    mock.patch.object(self.adapter, '_token_for',
                                      new=fake_token):
                await self.adapter.chat(
                    'glm-5.2',
                    {'messages': [{'role': 'user', 'content': 'hi'}],
                     'stream': True})

        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(run())
        self.assertEqual(ctx.exception.status, 502)
        self.assertEqual(len(attempts), 1)
        self.assertFalse(store.is_cooling(store.read_account('ca_1')))
        self.assertFalse(store.is_cooling(store.read_account('ca_2')))

    def test_model_forbidden_400_does_not_cool_or_rotate(self) -> None:
        """TM.000010051 是模型级错误（code 子串含 1005），不能当额度耗尽冻账号。

        Coding2API `de712f4f8d`（2026-12-02）用 `"1005" in text` 判额度耗尽，
        把三条满额度凭证各冻了 12h。这里锁住：同一账号只换拼写重试，不轮换、
        不冷却。
        """
        self._seed('ca_1')
        self._seed('ca_2')
        attempts: list[str] = []

        async def fake_open(cred, payload, **kwargs):
            attempts.append(cred.security_token)
            raise PlatformError('TM.000010051 您当前无权调用该模型',
                                status=400, code='upstream_error')

        async def fake_token(account, *, proxy=None, force=False):
            return client.Credential(account['accessKeyId'],
                                     account['secretAccessKey'],
                                     account['securityToken'])

        async def run() -> None:
            with mock.patch.object(client, 'open_chat', new=fake_open), \
                    mock.patch.object(self.adapter, '_token_for',
                                      new=fake_token):
                await self.adapter.chat(
                    'glm-5.2',
                    {'messages': [{'role': 'user', 'content': 'hi'}],
                     'stream': True})

        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(run())
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(set(attempts), {'ST-ca_1'})
        self.assertFalse(store.is_cooling(store.read_account('ca_1')))
        self.assertFalse(store.is_cooling(store.read_account('ca_2')))

    def test_no_account_raises_no_account(self) -> None:
        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(self.adapter.chat(
                'GLM-5.2', {'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(ctx.exception.status, 503)
        self.assertEqual(ctx.exception.code, 'no_account')

    def test_expired_account_is_retried_once_with_fresh_token(self) -> None:
        self._seed()
        tokens: list[bool] = []
        _, opener = self._fake_stream(['data: {"text": "ok"}',
                                       'data: {"text": "[DONE]"}'])

        async def fake_token(account, *, proxy=None, force=False):
            tokens.append(force)
            if not force:
                raise PlatformError('ExpiredToken', status=401,
                                    code='auth_expired')
            return client.Credential('AK', 'SK', 'ST')

        async def fake_open(cred, payload, **kwargs):
            return await opener()

        async def run() -> None:
            with mock.patch.object(client, 'open_chat', new=fake_open), \
                    mock.patch.object(self.adapter, '_token_for',
                                      new=fake_token):
                chat = await self.adapter.chat(
                    'GLM-5.2',
                    {'messages': [{'role': 'user', 'content': 'hi'}],
                     'stream': True})
                [chunk async for chunk in chat.stream]
                await chat.aclose()

        asyncio.run(run())
        self.assertEqual(tokens, [False, True])

    def test_checkin_serializes_and_records_reward(self) -> None:
        self._seed()

        async def fake_checkin(cred, **kwargs):
            return {'ok': True, 'credits': 30.0, 'message': '领取成功 +30 积分',
                    'campaigns': [{'campaign_id': 1, 'ok': True,
                                   'credits': 30.0}]}

        with mock.patch.object(client, 'checkin', new=fake_checkin), \
                mock.patch.object(self.adapter, '_token_for',
                                  new=mock.AsyncMock(
                                      return_value=client.Credential(
                                          'AK', 'SK', 'ST'))):
            out = asyncio.run(self.adapter.checkin('ca_1'))
        self.assertTrue(out['ok'])
        self.assertEqual(out['earned_credit'], 30.0)
        self.assertEqual(store.read_account('ca_1')['creditsAwarded'], 30.0)

    def test_checkin_keeps_observed_total_when_nothing_new_was_claimed(self) -> None:
        self._seed()

        async def fake_checkin(cred, **kwargs):
            # 导入前已经在官方 IDE 领过签到：本地累计是 0，活动列表已到账 350。
            return {'ok': True, 'credits': 0.0, 'message': '已领取',
                    'claimed_total': 350.0,
                    'campaigns': [{'campaign_id': 34, 'ok': True,
                                   'credits': 0.0}]}

        with mock.patch.object(client, 'checkin', new=fake_checkin), \
                mock.patch.object(self.adapter, '_token_for',
                                  new=mock.AsyncMock(
                                      return_value=client.Credential(
                                          'AK', 'SK', 'ST'))):
            out = asyncio.run(self.adapter.checkin('ca_1'))
        self.assertEqual(out['earned_credit'], 0.0)
        self.assertEqual(out['credits'], 350.0)
        raw = store.read_account('ca_1')
        self.assertEqual(raw['creditsAwarded'], 350.0)
        self.assertEqual(raw['credits'], 350.0)

    def test_usage_reports_package_balance_and_campaigns(self) -> None:
        self._seed()
        balance = {
            'remaining': 750.0, 'total': 1000.0, 'used': 250.0,
            'status': 'active', 'package_name': '专业版',
            'reset_at': time.time() + 86400,
        }
        campaigns = [{'campaignId': 34, 'type': 'USER_LOGIN',
                      'status': 'ELIGIBLE', 'benefitAmount': 50,
                      'benefitUnit': 'CREDIT'}]
        with mock.patch.object(
                client, 'fetch_credit_package',
                new=mock.AsyncMock(return_value=balance)), \
                mock.patch.object(client, 'fetch_campaigns',
                                  new=mock.AsyncMock(return_value=campaigns)), \
                mock.patch.object(self.adapter, '_token_for',
                                  new=mock.AsyncMock(
                                      return_value=client.Credential(
                                          'AK', 'SK', 'ST'))):
            out = asyncio.run(self.adapter.usage('ca_1'))
        self.assertEqual(out['session_usage']['total'], 1000)
        self.assertEqual(out['session_usage']['used'], 250)
        self.assertEqual(out['session_usage']['remaining'], 750)
        self.assertTrue(out['entitlement']['quota_known'])
        self.assertEqual(out['entitlement']['package_name'], '专业版')
        self.assertEqual(len(out['campaigns']), 1)
        self.assertEqual(out['errors'], [])
        # 34 还是 ELIGIBLE：今天没签，别把待领金额当成已签到。
        self.assertFalse(out['checked_in'])
        self.assertIsNone(out['checkin_credits'])

    def test_usage_reports_checkin_state_from_campaign_status(self) -> None:
        self._seed()
        campaigns = [
            {'campaignId': 62, 'type': 'NEW_USER_REGISTER',
             'status': 'CLAIMED', 'benefitAmount': 300,
             'benefitUnit': 'CREDIT', 'extra': {'triggerMode': 'AUTO_GRANT'}},
            # 今天在桌面端领过：本地没有 checkin 记录，也得显示已签到。
            {'campaignId': 34, 'type': 'USER_LOGIN', 'status': 'CONFIRMED',
             'benefitAmount': 50, 'benefitUnit': 'CREDIT',
             'pendingTotalAmount': 0.0, 'claimable': False},
        ]
        with mock.patch.object(
                client, 'fetch_credit_package',
                new=mock.AsyncMock(return_value=None)), \
                mock.patch.object(client, 'fetch_campaigns',
                                  new=mock.AsyncMock(return_value=campaigns)), \
                mock.patch.object(self.adapter, '_token_for',
                                  new=mock.AsyncMock(
                                      return_value=client.Credential(
                                          'AK', 'SK', 'ST'))):
            out = asyncio.run(self.adapter.usage('ca_1'))
        self.assertTrue(out['checked_in'])
        self.assertEqual(out['checkin_credits'], 50)

    def test_usage_falls_back_to_claimed_total_when_no_metric(self) -> None:
        self._seed()
        campaigns = [
            {'campaignId': 62, 'type': 'NEW_USER_REGISTER',
             'status': 'CLAIMED', 'benefitAmount': 300,
             'benefitUnit': 'CREDIT', 'extra': {'triggerMode': 'AUTO_GRANT'}},
            {'campaignId': 34, 'type': 'USER_LOGIN', 'status': 'CONFIRMED',
             'benefitAmount': 50, 'benefitUnit': 'CREDIT'},
        ]
        with mock.patch.object(
                client, 'fetch_credit_package',
                new=mock.AsyncMock(return_value=None)), \
                mock.patch.object(client, 'fetch_campaigns',
                                  new=mock.AsyncMock(return_value=campaigns)), \
                mock.patch.object(self.adapter, '_token_for',
                                  new=mock.AsyncMock(
                                      return_value=client.Credential(
                                          'AK', 'SK', 'ST'))):
            out = asyncio.run(self.adapter.usage('ca_1'))
        # 没有套餐指标时才退回累计领取量，且明确余额未知。
        self.assertEqual(out['session_usage']['total'], 350)
        self.assertIsNone(out['session_usage']['remaining'])
        self.assertFalse(out['entitlement']['quota_known'])
        # 34 是 CONFIRMED 且不可再领：今天已经签过。
        self.assertTrue(out['checked_in'])
        self.assertEqual(out['checkin_credits'], 50)

    def test_credits_reports_package_balance(self) -> None:
        self._seed()
        balance = {
            'remaining': 750.0, 'total': 1000.0, 'used': 250.0,
            'expiring': 100.0, 'percentage': 25.0,
            'status': 'active', 'package_name': '专业版',
            'reset_at': time.time() + 86400,
        }
        with mock.patch.object(
                client, 'fetch_credit_package',
                new=mock.AsyncMock(return_value=balance)), \
                mock.patch.object(client, 'fetch_campaigns',
                                  new=mock.AsyncMock(return_value=[])), \
                mock.patch.object(self.adapter, '_token_for',
                                  new=mock.AsyncMock(
                                      return_value=client.Credential(
                                          'AK', 'SK', 'ST'))):
            out = asyncio.run(self.adapter.credits('ca_1'))
        self.assertEqual(out['credits'], 750)
        self.assertEqual(out['remain'], 750)
        self.assertEqual(out['limit'], 1000)
        self.assertEqual(out['used'], 250)
        self.assertEqual(out['source'], 'entitlement')
        self.assertEqual(out['package_status'], 'active')
        # 签到所得并入套餐池，界面据此把「签到奖池」换成「今日签到」。
        self.assertTrue(out['checkin_included'])
        self.assertFalse(out['checked_in'])

    def test_credits_reads_checkin_state_from_campaigns(self) -> None:
        self._seed()
        balance = {
            'remaining': 350.0, 'total': 350.0, 'used': 0.0,
            'status': 'active', 'package_name': '体验版',
        }
        campaigns = [
            {'campaignId': 34, 'type': 'USER_LOGIN', 'status': 'CONFIRMED',
             'benefitAmount': 50, 'benefitUnit': 'CREDIT',
             'pendingTotalAmount': 0.0, 'claimable': False},
        ]
        with mock.patch.object(
                client, 'fetch_credit_package',
                new=mock.AsyncMock(return_value=balance)), \
                mock.patch.object(client, 'fetch_campaigns',
                                  new=mock.AsyncMock(return_value=campaigns)), \
                mock.patch.object(self.adapter, '_token_for',
                                  new=mock.AsyncMock(
                                      return_value=client.Credential(
                                          'AK', 'SK', 'ST'))):
            out = asyncio.run(self.adapter.credits('ca_1'))
        self.assertEqual(out['credits'], 350)
        self.assertTrue(out['checked_in'])
        self.assertEqual(out['checkin_credits'], 50)
        self.assertEqual(out['source'], 'entitlement+checkin')

    def test_credits_skips_campaign_list_when_already_checked_in(self) -> None:
        self._seed(checkin={'last_result': 'ok',
                            'last_at': int(time.time()), 'reward': 50})
        balance = {'remaining': 400.0, 'total': 350.0, 'used': 0.0,
                   'status': 'active', 'package_name': '体验版'}
        fetch_campaigns = mock.AsyncMock(return_value=[])
        with mock.patch.object(
                client, 'fetch_credit_package',
                new=mock.AsyncMock(return_value=balance)), \
                mock.patch.object(client, 'fetch_campaigns',
                                  new=fetch_campaigns), \
                mock.patch.object(self.adapter, '_token_for',
                                  new=mock.AsyncMock(
                                      return_value=client.Credential(
                                          'AK', 'SK', 'ST'))):
            out = asyncio.run(self.adapter.credits('ca_1'))
        # 本地已记录今天签过，不必再打一次活动列表。
        fetch_campaigns.assert_not_awaited()
        self.assertTrue(out['checked_in'])
        self.assertEqual(out['checkin_credits'], 50)

    def test_credits_tolerates_campaign_failure(self) -> None:
        self._seed()
        balance = {'remaining': 350.0, 'total': 350.0, 'used': 0.0,
                   'status': 'active', 'package_name': '体验版'}
        with mock.patch.object(
                client, 'fetch_credit_package',
                new=mock.AsyncMock(return_value=balance)), \
                mock.patch.object(client, 'fetch_campaigns',
                                  new=mock.AsyncMock(side_effect=PlatformError(
                                      'ops down', status=502,
                                      code='network_error'))), \
                mock.patch.object(self.adapter, '_token_for',
                                  new=mock.AsyncMock(
                                      return_value=client.Credential(
                                          'AK', 'SK', 'ST'))):
            out = asyncio.run(self.adapter.credits('ca_1'))
        # 活动列表只是用来补「是否已签到」，失败不该让余额整条查不出来。
        self.assertEqual(out['credits'], 350)
        self.assertFalse(out['checked_in'])

    def test_credits_does_not_overwrite_snapshot_on_balance_failure(self) -> None:
        self._seed(creditsAwarded=120.0)
        with mock.patch.object(
                client, 'fetch_credit_package',
                new=mock.AsyncMock(side_effect=PlatformError(
                    'network down', status=502, code='network_error'))), \
                mock.patch.object(client, 'fetch_campaigns',
                                  new=mock.AsyncMock(return_value=[])), \
                mock.patch.object(self.adapter, '_token_for',
                                  new=mock.AsyncMock(
                                      return_value=client.Credential(
                                          'AK', 'SK', 'ST'))):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter.credits('ca_1'))
        # 余额接口失败时不能用累计签到量冒充「最新余额」，否则会覆盖快照；
        # 路由会改为回退上次登记值并标成旧数据。
        self.assertEqual(ctx.exception.code, 'network_error')

    def test_credits_derives_from_already_claimed_campaigns(self) -> None:
        self._seed()
        campaigns = [
            {'campaignId': 62, 'type': 'NEW_USER_REGISTER',
             'status': 'CLAIMED', 'benefitAmount': 300,
             'benefitUnit': 'CREDIT', 'extra': {'triggerMode': 'AUTO_GRANT'}},
            {'campaignId': 34, 'type': 'USER_LOGIN', 'status': 'CONFIRMED',
             'benefitAmount': 50, 'benefitUnit': 'CREDIT'},
            {'campaignId': 39, 'type': 'STUDENT_CERTIFIED', 'status': 'CLAIMED',
             'benefitAmount': 5000, 'benefitUnit': 'CREDIT'},
        ]
        with mock.patch.object(
                client, 'fetch_credit_package',
                new=mock.AsyncMock(return_value=None)), \
                mock.patch.object(client, 'fetch_campaigns',
                                  new=mock.AsyncMock(return_value=campaigns)), \
                mock.patch.object(self.adapter, '_token_for',
                                  new=mock.AsyncMock(
                                      return_value=client.Credential(
                                          'AK', 'SK', 'ST'))):
            out = asyncio.run(self.adapter.credits('ca_1'))
        # 学生认证不该被算进来；每日签到 + 新用户 300 = 350。
        self.assertEqual(out['credits'], 350)
        self.assertEqual(out['source'], 'campaign')
        self.assertEqual(store.read_account('ca_1')['creditsAwarded'], 350.0)

    def test_credits_without_checkin_is_an_honest_error(self) -> None:
        self._seed()
        with mock.patch.object(
                client, 'fetch_credit_package',
                new=mock.AsyncMock(return_value=None)), \
                mock.patch.object(client, 'fetch_campaigns',
                                  new=mock.AsyncMock(return_value=[])), \
                mock.patch.object(self.adapter, '_token_for',
                                  new=mock.AsyncMock(
                                      return_value=client.Credential(
                                          'AK', 'SK', 'ST'))):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter.credits('ca_1'))
        self.assertEqual(ctx.exception.code, 'credits_unsupported')

    def test_candidates_skip_disabled_checkin_only_and_cooling(self) -> None:
        self._seed('ca_1')
        self._seed('ca_2', disabled=True)
        self._seed('ca_3', checkinOnly=True)
        self._seed('ca_4', coolingUntil=time.time() + 600)
        uids = [a['uid'] for a in self.adapter._candidates()]
        self.assertEqual(uids, ['ca_1'])


# ── 登录 ────────────────────────────────────────────────────
class LoginTest(_DbCase):
    def tearDown(self) -> None:
        for login_id in list(login._sessions):
            login.cancel(login_id)
        super().tearDown()

    def test_authorize_url_uses_sha256_method_name(self) -> None:
        url = login.build_authorize_url('tid', 'chal', 12345)
        self.assertIn('code_challenge_method=SHA-256', url)
        self.assertIn('client_id=codearts-snap', url)
        self.assertIn('uri_scheme=codearts-snap', url)
        self.assertIn('plugin-name=snap_vscode', url)
        self.assertIn('plugin-version=26.11.300', url)
        self.assertIn(
            'auth_callback_url=http%3A%2F%2F127.0.0.1%3A12345%2Foauth%2Fcallback',
            url)
        self.assertIn('port=12345', url)
        self.assertIn('ticket_id=tid', url)

    def test_parse_callback_rejects_foreign_host(self) -> None:
        with self.assertRaises(PlatformError) as ctx:
            login.parse_callback_url('https://evil.example/oauth/callback?code=x')
        self.assertEqual(ctx.exception.code, 'callback_host_invalid')
        params = login.parse_callback_url(
            'http://127.0.0.1:5000/oauth/callback?code=abc&secret=s1')
        self.assertEqual(params['code'], 'abc')
        self.assertEqual(params['secret'], 's1')
        # 纯 query 串也认（用户可能只复制了 `?code=...`）。
        self.assertEqual(login.parse_callback_url('code=abc')['code'], 'abc')

    def test_parse_callback_requires_code_or_params(self) -> None:
        for bad in ('', 'https://127.0.0.1:1/oauth/callback'):
            with self.subTest(bad=bad):
                with self.assertRaises(PlatformError):
                    login.parse_callback_url(bad)

    def test_candidates_prefer_secret_then_ticket_then_newest(self) -> None:
        now = time.time()
        with login._lock:
            login._sessions.clear()
            login._sessions['old'] = {
                'id': 'old', 'ticketId': 't-old', 'secret': 's-old',
                'state': 'pending', 'created': now - 10, 'updated': now - 10}
            login._sessions['new'] = {
                'id': 'new', 'ticketId': 't-new', 'secret': 's-new',
                'state': 'pending', 'created': now, 'updated': now}

        self.assertEqual([s['id'] for s in login.candidates(secret='s-old')],
                         ['old'])
        self.assertEqual([s['id'] for s in login.candidates(ticket_id='t-old')],
                         ['old'])
        # 只带 code（实测第二次回调就是这样）：按创建时间倒序，新的先试。
        self.assertEqual([s['id'] for s in login.candidates()], ['new', 'old'])
        # 带了 secret 却不命中：会话已失效，**不再**往下猜。
        self.assertEqual(login.candidates(secret='nope'), [])

    def test_accept_code_tries_candidates_until_one_matches(self) -> None:
        now = time.time()
        with login._lock:
            login._sessions.clear()
            for name in ('a', 'b'):
                login._sessions[name] = {
                    'id': name, 'ticketId': 't-' + name,
                    'secret': 's-' + name, 'state': 'pending',
                    'created': now, 'updated': now, 'verifier': 'v-' + name,
                    'dpopJwk': dpop.generate_jwk(), 'port': 1,
                    'server': None}
        tried: list[str] = []

        def fake_exchange(session, code):
            tried.append(session['id'])
            if session['id'] == 'b':
                return {'uid': 'ca_b'}
            raise PlatformError('STS5.1805 verifier 不匹配', status=400,
                                code='bad_request')

        with mock.patch.object(login, '_exchange_code', new=fake_exchange):
            out = login._accept_code('the-code')
        self.assertEqual(out['status'], 'success')
        self.assertEqual(out['account']['uid'], 'ca_b')
        # 授权码与 verifier 一对一：用错只是不匹配，可以继续试下一个。
        self.assertEqual(tried, ['a', 'b'])

    def test_accept_code_without_session_raises(self) -> None:
        with login._lock:
            login._sessions.clear()
        with self.assertRaises(PlatformError) as ctx:
            login._accept_code('code', secret='gone')
        self.assertEqual(ctx.exception.code, 'login_not_found')

    def test_start_returns_loopback_url(self) -> None:
        out = login.start()
        self.addCleanup(login.cancel, out['login_id'])
        # 授权页本身在 codearts.huaweicloud.com；本机回环地址只出现在
        # `port` 参数与 `redirect_uri` 里（用户浏览器回调到它）。
        session = login._sessions[out['login_id']]
        self.assertGreater(int(session['port']), 0)
        self.assertIn(f"port={session['port']}", out['url'])
        self.assertEqual(out['expires_in'], login.LOGIN_TTL)
        self.assertIn('code_challenge_method=SHA-256', out['url'])
        status = login.poll(out['login_id'])
        self.assertEqual(status['status'], 'pending')
        self.assertEqual(status['realm'], 'cn')

    def test_skip_existing_second_platform_keeps_old_credentials(self) -> None:
        from server.platforms import registry
        adapter = CodeArtsAdapter()
        seeded = adapter.import_account({
            'userName': 'alice', 'refreshToken': 'old-refresh',
            'userId': 'u-1', 'securityToken': 'ST-old',
            'accessKeyId': 'AK-old', 'secretAccessKey': 'SK-old'})
        out = login.start(skip_existing=True)
        self.addCleanup(login.cancel, out['login_id'])

        async def fake_exchange(code, verifier, jwk, port):
            return {
                'user_id': 'u-1', 'user_name': 'alice',
                'domain_id': 'dom-1',
                'access_key_id': 'AK-new',
                'secret_access_key': 'SK-new',
                'security_token': 'ST-new',
                'expires_at': time.time() + 3600,
                'refresh_token': 'new-refresh',
                'expiration': '2030-01-01T00:00:00Z',
            }

        secret = login._sessions[out['login_id']]['secret']
        with mock.patch.object(client, 'exchange_code', new=fake_exchange), \
                mock.patch.object(registry, 'get', return_value=adapter):
            result = login._accept_code('the-code', secret=secret)
        self.assertEqual(result['status'], 'success')
        self.assertTrue(result['existing'])
        self.assertIn('未覆盖已存在账号', result['message'])
        self.assertEqual(result['account']['uid'], seeded['uid'])
        raw = store.read_account(seeded['uid'])
        self.assertEqual(raw['refreshToken'], 'old-refresh')
        self.assertEqual(len(store.list_accounts()), 1)
        final = login.poll(out['login_id'])
        self.assertTrue(final['existing'])

    def test_submit_callback_without_code_explains_first_hop(self) -> None:
        out = login.start()
        self.addCleanup(login.cancel, out['login_id'])
        with self.assertRaises(PlatformError) as ctx:
            login.submit_callback(
                out['login_id'],
                'http://127.0.0.1:1/oauth/callback?secret=abc&redirect=x')
        self.assertEqual(ctx.exception.code, 'login_no_credential')


class CapabilityTest(unittest.TestCase):
    def test_runtime_settings_group(self) -> None:
        caps = runtime_settings.capabilities('codearts')
        self.assertTrue(caps['max_accounts_try'])
        self.assertTrue(caps['session_affinity'])
        self.assertTrue(caps['catalog_timeout'])
        self.assertTrue(caps['credits_ttl'])
        self.assertTrue(caps['cooldown_429'])
        self.assertFalse(caps['min_credits'])
        self.assertFalse(caps['credit_meter'])
        self.assertFalse(caps['desktop_sync'])
        self.assertFalse(caps['usage_ledger'])

    def test_adapter_declares_capabilities(self) -> None:
        adapter = CodeArtsAdapter()
        self.assertTrue(adapter.supports_checkin)
        self.assertTrue(adapter.supports_web_login)
        self.assertFalse(adapter.supports_cookie_import)
        self.assertFalse(adapter.realm_aware)
        self.assertEqual(adapter.model_prefix, 'codearts/')
        self.assertTrue(hasattr(adapter, 'login_submit_callback'))


if __name__ == '__main__':
    unittest.main()
