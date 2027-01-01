"""Trae 适配器策略：模型目录缓存、刷新旁路、多账号选择。

协议层在 `test_platform_trae_client.py`，账号文件在 `test_platform_trae_store.py`；
这里只测「策略」——它决定了 `/v1/models` 会不会拖慢客户端、刷新时会不会
把客户端的登录态打掉。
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
from server.platforms.base import ChatContext, PlatformChat, PlatformError
from server.platforms.trae import catalog, client, deviceproof, store
from server.platforms.trae import chat as chatmod
from server.platforms.trae.adapter import TraeAdapter, _credit_expiries


class _Base(unittest.TestCase):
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

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db


class CreditExpiryTest(unittest.TestCase):
    """权益包明细：金额必须是**剩余**，用满 / 过期的包不能留在列表里。

    账号页的积分倒计时直接画这一份；如果这里把包的上限当成剩余，或者把
    已经作废的包也列出来，用户按明细算出来的总额就会大于余额。
    """

    NOW = 1_800_000_000

    @staticmethod
    def _pack(limit, used, expire, label=''):
        pack = {
            'display_desc': label,
            'entitlement_base_info': {
                'quota': {'credits_limit': limit},
                'end_time': expire,
            },
            'usage': {'credits_amount': used},
        }
        return pack

    def test_uses_remaining_not_limit(self) -> None:
        ent = {'user_entitlement_pack_list': [
            self._pack(4000, 1500, self.NOW + 86400, '新用户包'),
            self._pack(500, 0, self.NOW + 7 * 86400, '每月登录'),
        ]}
        got = _credit_expiries(ent, now=self.NOW)
        self.assertEqual([(e['amount'], e['expire_at']) for e in got], [
            (2500, self.NOW + 86400),
            (500, self.NOW + 7 * 86400),
        ])

    def test_drops_consumed_and_expired(self) -> None:
        ent = {'user_entitlement_pack_list': [
            self._pack(100, 100, self.NOW + 86400),   # 已用满
            self._pack(100, 0, self.NOW - 1),         # 已过期
            self._pack(100, 40, self.NOW + 60),       # 唯一可用
        ]}
        got = _credit_expiries(ent, now=self.NOW)
        self.assertEqual([e['amount'] for e in got], [60])

    def test_skips_pack_without_expiry(self) -> None:
        ent = {'user_entitlement_pack_list': [
            self._pack(100, 0, 0),                    # 不知道什么时候到期
        ]}
        self.assertEqual(_credit_expiries(ent, now=self.NOW), [])

    def test_sorted_by_expiry(self) -> None:
        ent = {'user_entitlement_pack_list': [
            self._pack(10, 0, self.NOW + 300),
            self._pack(10, 0, self.NOW + 100),
        ]}
        self.assertEqual([e['expire_at'] for e in _credit_expiries(ent, now=self.NOW)],
                         [self.NOW + 100, self.NOW + 300])


class RealmCapabilityTest(_Base):
    """前端靠这个标记决定是否显示版本切换、是否按版本过滤。"""

    def test_trae_is_realm_aware(self) -> None:
        self.assertTrue(self.adapter.realm_aware)

    def test_base_default_is_not_realm_aware(self) -> None:
        from server.platforms.base import PlatformAdapter

        self.assertFalse(PlatformAdapter.realm_aware)


class ImportAccountTest(_Base):
    """导入要保留设备身份：服务器上没有客户端时，只能靠账号里的这几项签名。"""

    def test_device_identity_survives_import(self) -> None:
        uid = '7703072224128320520'
        out = self.adapter.import_account({
            'uid': uid, 'token': 't', 'refreshToken': 'r', 'realm': 'intl',
            'deviceKeyPEM': 'PEM', 'deviceId': '7703084028531181063',
            'machineId': 'm' * 64, 'devicePublicKeyPEM': 'PUB',
        })
        # 接口不回传私钥 / 公钥明文，只标记「有」
        self.assertNotIn('deviceKeyPEM', out)
        self.assertTrue(out['has_device_key'])
        saved = store.read_account(uid)
        self.assertEqual(saved['realm'], 'intl')
        self.assertEqual(saved['deviceId'], '7703084028531181063')
        self.assertEqual(saved['machineId'], 'm' * 64)
        self.assertEqual(saved['devicePublicKeyPEM'], 'PUB')

    def test_reimport_without_device_fields_keeps_them(self) -> None:
        # 刷新 / 重新导出一份只有令牌的账号，不该把设备身份抹掉。
        uid = '7703072224128320521'
        self.adapter.import_account({
            'uid': uid, 'token': 't', 'refreshToken': 'r', 'realm': 'intl',
            'deviceKeyPEM': 'PEM', 'deviceId': 'holder', 'machineId': 'mid',
        })
        self.adapter.import_account({
            'uid': uid, 'token': 't2', 'refreshToken': 'r2', 'realm': 'intl'})
        saved = store.read_account(uid)
        self.assertEqual(saved['token'], 't2')
        self.assertEqual(saved['deviceKeyPEM'], 'PEM')
        self.assertEqual(saved['deviceId'], 'holder')
        self.assertEqual(saved['machineId'], 'mid')

    def test_import_only_private_key_derives_public_key(self) -> None:
        """只给私钥（无 publicKeyPEM）时不能丢设备身份，要能推导出公钥。"""
        uid = '7703072224128320522'
        keys = deviceproof.generate_keypair()
        self.adapter.import_account({
            'uid': uid, 'token': 't', 'refreshToken': 'r', 'realm': 'intl',
            'deviceKeyPEM': keys['privateKeyPEM'], 'deviceId': 'holder',
            'machineId': 'mid',
        })
        saved = store.read_account(uid)
        self.assertEqual(saved['devicePublicKeyPEM'].strip(),
                         keys['publicKeyPEM'].strip())

    def test_import_reads_public_key_from_device_info(self) -> None:
        """粘贴的导出里公钥可能在 deviceInfo.DevicePublicKey（issue #39）。"""
        uid = '7703072224128320523'
        keys = deviceproof.generate_keypair()
        self.adapter.import_account({
            'uid': uid, 'token': 't', 'refreshToken': 'r', 'realm': 'intl',
            'deviceKeyPEM': keys['privateKeyPEM'], 'deviceId': 'holder',
            'machineId': 'mid',
            'deviceInfo': {'DevicePublicKey': keys['publicKeyPEM']},
        })
        saved = store.read_account(uid)
        self.assertEqual(saved['devicePublicKeyPEM'].strip(),
                         keys['publicKeyPEM'].strip())


    def test_device_binding_fields_survive_reimport(self) -> None:
        uid = '7703072224128320524'
        self.adapter.import_account({
            'uid': uid, 'token': 't', 'refreshToken': 'r', 'realm': 'cn',
            'deviceId': '520526416612811', 'machineId': 'b' * 64,
            'deviceBound': True,
            'deviceProofClient': 'en1oxy7wnw8j9n',
            'deviceProofUsed': True,
            'refreshHost': 'https://api.trae.cn/trae/api/v3/oauth/ExchangeToken',
            'deviceInfo': {'DeviceID': '520526416612811'},
            'tokenExpireDuration': 86400,
            'userJwt': 'jwt-1',
        })
        self.adapter.import_account({
            'uid': uid, 'token': 't2', 'refreshToken': 'r2', 'realm': 'cn'})
        saved = store.read_account(uid)
        self.assertEqual(saved['token'], 't2')
        self.assertTrue(saved['deviceBound'])
        self.assertEqual(saved['deviceProofClient'], 'en1oxy7wnw8j9n')
        self.assertTrue(saved['deviceProofUsed'])
        self.assertEqual(saved['refreshHost'],
                         'https://api.trae.cn/trae/api/v3/oauth/ExchangeToken')
        self.assertEqual(saved['deviceInfo'],
                         {'DeviceID': '520526416612811'})
        self.assertEqual(saved['tokenExpireDuration'], 86400)
        self.assertEqual(saved['userJwt'], 'jwt-1')
        self.assertEqual(saved['deviceId'], '520526416612811')

    def test_device_bind_error_is_preserved(self) -> None:
        uid = '7703072224128320525'
        self.adapter.import_account({
            'uid': uid, 'token': 't', 'refreshToken': 'r', 'realm': 'cn',
            'deviceBindError': 'bound rejected: 20405',
        })
        self.adapter.import_account({
            'uid': uid, 'token': 't2', 'refreshToken': 'r2', 'realm': 'cn'})
        saved = store.read_account(uid)
        self.assertEqual(saved['deviceBindError'], 'bound rejected: 20405')


class TokenOnlyImportTest(_Base):
    """只带 token 的导入：uid 取 JWT 载荷里的真实账号 ID（上游 b9db6f2779）。"""

    @staticmethod
    def _jwt(payload: dict) -> str:
        import base64 as _b64
        import json as _json

        def part(obj: dict) -> str:
            raw = _json.dumps(obj, separators=(',', ':')).encode('utf-8')
            return _b64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')

        return part({'alg': 'HS256', 'typ': 'JWT'}) + '.' + part(payload) + '.sig'

    def test_uid_comes_from_the_access_token(self) -> None:
        token = self._jwt({'data': {'id': '2811869198562643'}})
        out = self.adapter.import_account({'token': token, 'realm': 'cn'})
        self.assertEqual(out['uid'], '2811869198562643')
        self.assertEqual(store.read_account('2811869198562643')['token'], token)

    def test_unreadable_token_keeps_a_synthetic_uid(self) -> None:
        out = self.adapter.import_account({'token': 'opaque-token', 'realm': 'cn'})
        self.assertTrue(out['uid'].startswith('tok-'))

    def test_no_token_and_no_uid_is_still_rejected(self) -> None:
        with self.assertRaises(PlatformError) as ctx:
            self.adapter.import_account({'realm': 'cn'})
        self.assertEqual(ctx.exception.code, 'invalid_account')


class ListModelsTest(_Base):
    def test_cache_miss_after_failed_attempt_uses_catalog_without_network(self) -> None:
        # 先记一次尝试时间：10 分钟内的隐式拉取会被跳过
        self.adapter._note_implicit_attempt()
        with mock.patch.object(self.adapter, '_live_models',
                               side_effect=AssertionError('不该发网络请求')):
            models = asyncio.run(self.adapter.list_models())
        ids = {m['model_name'] for m in models}
        self.assertIn('glm-5.3', ids)
        # 对外展示的是区域化 ID（`traecn/` / `traecom/`）
        self.assertTrue(all(m['id'].startswith(('traecn/', 'traecom/'))
                            for m in models))

    def test_implicit_attempt_throttled_after_failure(self) -> None:
        self.assertTrue(self.adapter._implicit_live_allowed())
        with mock.patch.object(self.adapter, '_live_models',
                               new=mock.AsyncMock(return_value=[])):
            asyncio.run(self.adapter.list_models())
        self.assertFalse(self.adapter._implicit_live_allowed(),
                         '隐式拉取失败后应冷却，不能让每次 /v1/models 都等超时')

    def test_first_call_uses_live_models(self) -> None:
        live = [{'id': 'deepseek-V3', 'name': 'DeepSeek-V3', 'realm': 'cn',
                 'context_window': 0, 'max_tokens': 0,
                 'multimodal': False, 'thinking': False}]
        with mock.patch.object(self.adapter, '_live_models',
                               new=mock.AsyncMock(return_value=live)):
            models = asyncio.run(self.adapter.list_models())
        self.assertEqual([m['model_name'] for m in models], ['deepseek-V3'])

    def test_refresh_uses_live_and_caches(self) -> None:
        live = [{'id': 'deepseek-V3', 'name': 'DeepSeek-V3', 'realm': 'cn',
                 'context_window': 0, 'max_tokens': 0,
                 'multimodal': False, 'thinking': False}]
        with mock.patch.object(self.adapter, '_live_models',
                               new=mock.AsyncMock(return_value=live)):
            models = asyncio.run(self.adapter.list_models(refresh=True))
        self.assertEqual([m['model_name'] for m in models], ['deepseek-V3'])
        # 刷新结果进缓存：下一次不带 refresh 也拿得到，且不再发请求
        with mock.patch.object(self.adapter, '_live_models',
                               side_effect=AssertionError('不该发网络请求')):
            again = asyncio.run(self.adapter.list_models())
        self.assertEqual([m['model_name'] for m in again], ['deepseek-V3'])

    def test_refresh_falls_back_to_catalog_when_live_empty(self) -> None:
        with mock.patch.object(self.adapter, '_live_models',
                               new=mock.AsyncMock(return_value=[])):
            models = asyncio.run(self.adapter.list_models(refresh=True))
        self.assertIn('glm-5.3', {m['model_name'] for m in models})

    def test_from_live_enriches_metadata_from_catalog(self) -> None:
        raw = {'name': 'glm-5.3', 'display_name': 'GLM-5.3'}
        model = self.adapter._from_live(raw)
        known = catalog.find('glm-5.3')
        self.assertEqual(model['id'], 'glm-5.3')
        self.assertEqual(model['context_window'], known['context_window'])
        self.assertEqual(model['max_tokens'], known['max_tokens'])

    def test_from_live_skips_non_chat_models(self) -> None:
        self.assertIsNone(self.adapter._from_live({'name': 'x', 'chat': False}))
        self.assertIsNone(self.adapter._from_live({}))

    def test_public_model_id_uses_region_prefix(self) -> None:
        cn = self.adapter._public_model({'id': 'glm-5.2', 'realm': 'cn'})
        intl = self.adapter._public_model({'id': 'glm-5.2', 'realm': 'intl'})
        self.assertEqual(cn['id'], 'traecn/glm-5.2')
        self.assertEqual(intl['id'], 'traecom/glm-5.2')
        self.assertEqual(cn['model_name'], 'glm-5.2')
        self.assertEqual(cn['realm'], 'cn')


class CreditRatioTest(_Base):
    def test_public_model_exposes_ratio(self) -> None:
        model = self.adapter._public_model({'id': 'x', 'credit_ratio': 0.06})
        self.assertAlmostEqual(model['credit_ratio'], 0.06)
        # 未知就是 None，不能是 0（0 会被读成「免费」）
        self.assertIsNone(self.adapter._public_model({'id': 'y'})['credit_ratio'])

    def test_cached_models_get_ratio_from_client_snapshot(self) -> None:
        cached = [{'id': 'glm-5.2', 'name': 'GLM-5.2', 'realm': 'cn'}]
        with mock.patch.object(self.adapter, '_cached_models', return_value=cached), \
             mock.patch.object(self.adapter, '_local_ratios',
                               return_value={'glm-5.2': 0.5}):
            models = asyncio.run(self.adapter.list_models())
        self.assertAlmostEqual(models[0]['credit_ratio'], 0.5)

    def test_from_live_leaves_ratio_for_merge(self) -> None:
        self.assertIsNone(self.adapter._from_live({'name': 'seed_m8'})['credit_ratio'])


class CreditMeterTest(_Base):
    """增量模式：前后夹一次账户累计（`credits_amount`），并发时不归属。"""

    account = {'uid': 'u1', 'realm': 'cn'}

    def test_disabled_returns_none(self) -> None:
        with mock.patch.object(config, 'TRAE_CREDIT_METER', False):
            self.assertIsNone(asyncio.run(self.adapter._meter_start(self.account)))

    def test_concurrent_request_is_not_attributed(self) -> None:
        with mock.patch.object(config, 'TRAE_CREDIT_METER', True), \
             mock.patch.object(client, 'fetch_consumed',
                               new=mock.AsyncMock(return_value=1.0)):
            first = asyncio.run(self.adapter._meter_start(self.account))
            self.assertIsNotNone(first)
            self.assertIsNone(asyncio.run(self.adapter._meter_start(self.account)),
                              '同账号并发在途时分不清增量归属，应该跳过')
            usage: dict = {}
            asyncio.run(self.adapter._meter_finish(self.account, first, usage))
            self.assertNotIn('credit', usage)
            self.assertNotIn('u1', self.adapter._metering)

    def test_finish_writes_credit_delta(self) -> None:
        usage = {'prompt_tokens': 10}
        with mock.patch.object(config, 'TRAE_CREDIT_METER', True), \
             mock.patch.object(client, 'fetch_consumed',
                               new=mock.AsyncMock(side_effect=[1.0, 1.06])):
            meter = asyncio.run(self.adapter._meter_start(self.account))
            asyncio.run(self.adapter._meter_finish(self.account, meter, usage))
        self.assertAlmostEqual(usage['credit'], 0.06)
        self.assertNotIn('u1', self.adapter._metering)

    def test_fetch_failure_releases_lock(self) -> None:
        with mock.patch.object(config, 'TRAE_CREDIT_METER', True), \
             mock.patch.object(client, 'fetch_consumed',
                               new=mock.AsyncMock(side_effect=PlatformError('x'))):
            self.assertIsNone(asyncio.run(self.adapter._meter_start(self.account)))
        self.assertNotIn('u1', self.adapter._metering, '读不到基线也要放开锁')

    def test_stale_token_does_not_release_new_lock(self) -> None:
        with mock.patch.object(config, 'TRAE_CREDIT_METER', True), \
             mock.patch.object(client, 'fetch_consumed',
                               new=mock.AsyncMock(return_value=1.0)):
            old = asyncio.run(self.adapter._meter_start(self.account))
            asyncio.run(self.adapter._meter_finish(self.account, old, {}))
            new = asyncio.run(self.adapter._meter_start(self.account))
            self.adapter._meter_abort(self.account, old)  # 上一个请求迟到的收尾
            self.assertIs(self.adapter._metering.get('u1'), new[0])
            asyncio.run(self.adapter._meter_finish(self.account, new, {}))


class CreditDetailMeterTest(_Base):
    """明细模式：按 `session_id` 取这一条记录的实扣积分（并发安全、零基线开销）。"""

    account = {'uid': 'u2', 'realm': 'cn'}

    def test_detail_meter_skips_baseline_and_lock(self) -> None:
        """请求前不打上游、不占锁：明细模式的全部开销都在收尾那一次查询。"""
        baseline = mock.AsyncMock(return_value=1.0)
        with mock.patch.object(config, 'TRAE_CREDIT_METER', 'detail'), \
             mock.patch.object(client, 'fetch_consumed', new=baseline):
            meter = asyncio.run(self.adapter._meter_start(self.account))
        baseline.assert_not_awaited()
        self.assertIsNotNone(meter)
        self.assertEqual(len(meter.session_id or ''), 24)
        self.assertIsNone(meter.before)
        self.assertIsNone(meter.token)
        self.assertNotIn('u2', self.adapter._metering, '明细模式不需要账号级锁')

    def test_detail_finish_writes_row_amount(self) -> None:
        row = {'session_id': 'abc', 'amount_float': 0.028, 'credits_float': 0.028}
        usage: dict = {}
        with mock.patch.object(config, 'TRAE_CREDIT_METER', 'detail'), \
             mock.patch.object(client, 'fetch_request_credit',
                               new=mock.AsyncMock(return_value=row)) as credit:
            meter = asyncio.run(self.adapter._meter_start(self.account))
            asyncio.run(self.adapter._meter_finish(self.account, meter, usage))
        self.assertAlmostEqual(usage['credit'], 0.028)
        self.assertEqual(credit.await_count, 1, '收尾只查一次，重试在函数内部')
        self.assertNotIn('u2', self.adapter._metering)

    def test_detail_leaves_credit_empty_when_row_missing(self) -> None:
        """没有基线就没有兜底：查不到宁可不写，也不能写个错数。"""
        usage: dict = {}
        baseline = mock.AsyncMock(return_value=1.0)
        with mock.patch.object(config, 'TRAE_CREDIT_METER', 'detail'), \
             mock.patch.object(client, 'fetch_consumed', new=baseline), \
             mock.patch.object(client, 'fetch_request_credit',
                               new=mock.AsyncMock(return_value=None)):
            meter = asyncio.run(self.adapter._meter_start(self.account))
            asyncio.run(self.adapter._meter_finish(self.account, meter, usage))
        self.assertNotIn('credit', usage)
        baseline.assert_not_awaited()

    def test_detail_concurrent_requests_still_metered(self) -> None:
        """账户增量分不清归属，但会话明细分得清：并发下每条都要记上。"""
        amounts = [0.01, 0.02]

        async def fake_credit(account, session_id, started):
            return {'amount_float': amounts.pop(0)}

        with mock.patch.object(config, 'TRAE_CREDIT_METER', 'detail'), \
             mock.patch.object(client, 'fetch_request_credit', new=fake_credit):
            first = asyncio.run(self.adapter._meter_start(self.account))
            second = asyncio.run(self.adapter._meter_start(self.account))
            self.assertIsNone(second.token, '明细模式不用锁')
            self.assertNotEqual(first.session_id, second.session_id)
            usage_first: dict = {}
            usage_second: dict = {}
            asyncio.run(self.adapter._meter_finish(self.account, first, usage_first))
            asyncio.run(self.adapter._meter_finish(self.account, second, usage_second))
        self.assertAlmostEqual(usage_first['credit'], 0.01)
        self.assertAlmostEqual(usage_second['credit'], 0.02)


class AliasRoutingTest(_Base):
    """显示名 / `-solo` 兼容名也要解析到正确通道与版本（上游 93d24a14）。

    客户端面板里看到的是显示名（`Seed-Code`），而上游只认目录 id
    （`Doubao-Seed-Code`）。只按 id 查的代价是：通道判错 → 先打一次 4023 再
    兜底换通道；版本判错 → 把国内版模型派给国际版账号。
    """

    def test_display_name_resolves_channel(self) -> None:
        self.assertEqual(self.adapter._channel('Seed-Code'), 'solo')
        self.assertEqual(self.adapter._channel('Doubao-Seed-Code'), 'solo')
        self.assertEqual(self.adapter._channel('Doubao-Seed-Code-solo'), 'solo')
        self.assertEqual(self.adapter._channel('GLM-5.3'), 'solo')

    def test_display_name_resolves_realm(self) -> None:
        self.assertEqual(self.adapter._model_realm('Seed-Code'), 'cn')
        self.assertEqual(self.adapter._model_realm('Claude-Sonnet-4.6'), 'intl')

    def test_unknown_model_falls_back_to_chat(self) -> None:
        """认不出的模型保持旧行为：默认 chat，由 4023 兜底换通道。"""
        self.assertEqual(self.adapter._channel('no-such-model'), 'chat')
        self.assertIsNone(self.adapter._model_realm('no-such-model'))


class CandidateTest(_Base):
    def test_candidates_prefer_matching_realm(self) -> None:
        store.save_account({'uid': 'cn-1', 'realm': 'cn', 'token': 't'})
        store.save_account({'uid': 'intl-1', 'realm': 'intl', 'token': 't'})
        cn_models = [a for a in self.adapter._candidates('glm-5.2')
                     if store.read_account(a['uid'])['realm'] == 'cn']
        self.assertTrue(cn_models, '国内版模型不该被派到国际版账号')

    def test_explicit_realm_hint_is_strict(self) -> None:
        store.save_account({'uid': 'cn-1', 'realm': 'cn', 'token': 't'})
        store.save_account({'uid': 'intl-1', 'realm': 'intl', 'token': 't'})
        self.assertEqual([a['uid'] for a in self.adapter._candidates(
            'glm-5.2', 'global')], ['intl-1'])
        self.assertEqual([a['uid'] for a in self.adapter._candidates(
            'glm-5.2', 'cn')], ['cn-1'])

    def test_explicit_realm_without_accounts_does_not_fall_back(self) -> None:
        store.save_account({'uid': 'cn-1', 'realm': 'cn', 'token': 't'})
        self.assertEqual(self.adapter._candidates('glm-5.2', 'global'), [])

    def test_candidates_skip_accounts_without_credentials(self) -> None:
        store.save_account({'uid': 'empty', 'realm': 'cn'})
        self.assertEqual(self.adapter._candidates('glm-5.2'), [])

    def test_candidates_skip_checkin_only_accounts(self) -> None:
        """仅签到账号只做任务，绝不能出现在推理候选里（不消耗积分）。"""
        store.save_account({'uid': 'checkin-only', 'realm': 'cn', 'token': 't',
                            'checkinOnly': True})
        store.save_account({'uid': 'usable', 'realm': 'cn', 'token': 't'})
        self.assertEqual([a['uid'] for a in self.adapter._candidates('glm-5.2')],
                         ['usable'])

    def test_candidates_skip_disabled_and_cooling_accounts(self) -> None:
        store.save_account({'uid': 'frozen', 'realm': 'cn', 'token': 't',
                            'disabled': True})
        store.save_account({'uid': 'cooling', 'realm': 'cn', 'token': 't',
                            'coolingUntil': time.time() + 600})
        store.save_account({'uid': 'usable', 'realm': 'cn', 'token': 't'})
        self.assertEqual([a['uid'] for a in self.adapter._candidates('glm-5.2')],
                         ['usable'])

    def test_candidates_include_account_whose_cooling_expired(self) -> None:
        store.save_account({'uid': 'warm', 'realm': 'cn', 'token': 't',
                            'coolingUntil': time.time() - 10})
        self.assertEqual([a['uid'] for a in self.adapter._candidates('glm-5.2')],
                         ['warm'])

    # ── 会话粘性（prompt cache 亲和）────────────────────────
    def _seed_pair(self) -> None:
        store.save_account({'uid': 'a', 'realm': 'cn', 'token': 't'})
        store.save_account({'uid': 'b', 'realm': 'cn', 'token': 't'})

    def test_session_affinity_keeps_same_account(self) -> None:
        self._seed_pair()
        first = self.adapter._candidates('glm-5.2', None, 'sess-1')[0]['uid']
        before = dict(self.adapter._swrr)
        for _ in range(3):
            self.assertEqual(
                self.adapter._candidates('glm-5.2', None, 'sess-1')[0]['uid'],
                first, '同一会话换账号会让上游 prompt cache 全部作废')
        self.assertEqual(self.adapter._swrr, before,
                         '粘性命中不该推进 SWRR 游标')
        second = self.adapter._candidates('glm-5.2', None, 'sess-2')[0]['uid']
        self.assertNotEqual(second, first, '新会话仍应按权重轮换')

    def test_disabled_bound_account_rebinds(self) -> None:
        self._seed_pair()
        first = self.adapter._candidates('glm-5.2', None, 'sess-1')[0]['uid']
        store.set_disabled(first, True, '测试')
        second = self.adapter._candidates('glm-5.2', None, 'sess-1')[0]['uid']
        self.assertNotEqual(second, first, '绑定账号被冻结后应重新选路')
        self.assertEqual(
            self.adapter._candidates('glm-5.2', None, 'sess-1')[0]['uid'],
            second, '重新选路后应改绑到新账号')


class ChatAffinityTest(_Base):
    """对话路径：会话键来自请求体，账号/上游错误要释放绑定。"""

    def test_chat_passes_api_key_scope_to_solo_session(self) -> None:
        """SOLO 稳定 session_id 按 API key 隔离：ctx.key['id'] 要透传到 _chat_once。"""
        store.save_account({'uid': 'cn-1', 'realm': 'cn', 'token': 't'})
        seen: list[dict] = []

        async def chat_once(account, model, body, wrapper_model, **kwargs):  # noqa: ANN001
            seen.append(kwargs)
            return PlatformChat(payload={'ok': True})

        with mock.patch.object(
                self.adapter, '_ensure_token',
                mock.AsyncMock(side_effect=lambda account: account)), \
             mock.patch.object(
                self.adapter, '_chat_once', mock.AsyncMock(side_effect=chat_once)):
            asyncio.run(self.adapter.chat(
                'glm-5.2', {'messages': [{'role': 'user', 'content': 'hi'}]},
                ChatContext(key={'id': 'key-42'}, realm='cn')))
            asyncio.run(self.adapter.chat(
                'glm-5.2', {'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(seen[0].get('session_scope'), 'key-42')
        self.assertEqual(seen[1].get('session_scope'), '')

    def test_upstream_error_releases_affinity(self) -> None:
        store.save_account({'uid': 'cn-1', 'realm': 'cn', 'token': 't'})
        body = {'prompt_cache_key': 'sess-429'}
        with mock.patch.object(
                self.adapter, '_ensure_token',
                mock.AsyncMock(side_effect=lambda account: account)), \
             mock.patch.object(
                self.adapter, '_chat_once',
                mock.AsyncMock(side_effect=PlatformError(
                    '上游失败', status=429, code='platform_error'))):
            with self.assertRaises(PlatformError):
                asyncio.run(self.adapter._chat_accounts('glm-5.2', body))
        self.assertIsNone(self.adapter._affinity.get('prompt_cache_key:sess-429'),
                          '限流后不解绑会让同一会话每轮都撞同一个号')


class ChatRotationStopTest(_Base):
    """风控 / 额度用尽必须停止整池轮换（上游 1.7.1 的 TerminalProviderError 语义）。

    两者的共同点是「换号得不到不同答案」：

      · 4015 / 4019 是设备 / 出口维度风控，换个号还是同一出口；
      · 4008 是账号额度用尽，额度会随套餐重置，账号本身没坏。

    继续轮转的代价不对称：风控会把整池逐个推进冷却（上游 4019 → 1800s），
    一次请求就能让池子半小时不可用；4008 则会让客户端误以为「网关坏了」，
    把一次可预期的限流放大成整池 429。
    """

    def setUp(self) -> None:
        super().setUp()
        store.save_account({'uid': 'cn-1', 'realm': 'cn', 'token': 't'})
        store.save_account({'uid': 'cn-2', 'realm': 'cn', 'token': 't'})

    def _chat(self, error: PlatformError) -> tuple[PlatformError, list[str]]:
        tried: list[str] = []

        async def chat_once(account, model, body, wrapper_model, **kwargs):  # noqa: ANN001
            tried.append(str(account.get('uid')))
            raise error

        with mock.patch.object(
                self.adapter, '_ensure_token',
                mock.AsyncMock(side_effect=lambda account: account)), \
             mock.patch.object(self.adapter, '_chat_once', mock.AsyncMock(
                side_effect=chat_once)):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter._chat_accounts(
                    'glm-5.2', {'prompt_cache_key': 'sess-stop'}))
        return ctx.exception, tried

    def test_risk_control_stops_rotation_and_cools_hit_account(self) -> None:
        err, tried = self._chat(PlatformError(
            'Trae 风控（4015/4019）：账号或出口被限制，请稍后重试',
            status=403, code='risk_control'))
        self.assertEqual(err.status, 403)
        self.assertEqual(len(tried), 1, f'风控不该换号，实际打了 {tried}')
        account = store.read_account(tried[0])
        self.assertIsNotNone(account)
        self.assertTrue(store.is_cooling(account), '命中的账号应被冻结')
        self.assertIn('risk control', account.get('coolingReason') or '')
        # 冻结时长固定 30 分钟，避免一次风控把号锁半天。
        remaining = store.cooling_until(account) - time.time()
        self.assertGreater(remaining, 29 * 60)
        self.assertLessEqual(remaining, 30 * 60)

    def test_quota_exhausted_stops_rotation_and_cools_account(self) -> None:
        err, tried = self._chat(PlatformError(
            'Trae 免费额度用尽（4008 quota exceeded），请稍后重试',
            status=429, code='quota_exceeded',
            retry_after=chatmod.QUOTA_RETRY_AFTER))
        self.assertEqual(err.status, 429)
        self.assertEqual(err.retry_after, chatmod.QUOTA_RETRY_AFTER)
        self.assertEqual(len(tried), 1, f'额度用尽不该换号，实际打了 {tried}')
        account = store.read_account(tried[0])
        self.assertIsNotNone(account)
        self.assertTrue(store.is_cooling(account), '额度耗尽应标记账号积分冷却')
        reason = account.get('coolingReason') or ''
        self.assertIn('429', reason)
        self.assertIn('[credit_exhausted]', reason)
        remaining = store.cooling_until(account) - time.time()
        self.assertGreater(remaining, 59 * 60)
        self.assertLessEqual(remaining, 3600 + 5)

    def test_endpoint_rate_limit_stops_rotation_without_cooling(self) -> None:
        """4011 是整条通路限流：换号 / 换模型都无效，也不能罚号。"""
        err, tried = self._chat(PlatformError(
            'Trae 端点级限流（4011），请稍后重试',
            status=503, code='endpoint_rate_limited'))
        self.assertEqual(err.status, 503)
        self.assertEqual(err.code, 'endpoint_rate_limited')
        self.assertEqual(set(tried), {tried[0]},
                         f'端点级拒绝不该换号，实际打了 {tried}')
        self.assertEqual(tried[0], 'cn-1')
        account = store.read_account(tried[0])
        self.assertFalse(store.is_cooling(account),
                         '端点级限流不是账号问题，不该冻结账号')

    def test_access_rejected_stops_rotation_without_cooling(self) -> None:
        """4011 access_rejected [U002] 无法兜底时：不换号、不冷却。"""
        with mock.patch.object(
                self.adapter, '_agent_v3_eligible', return_value=False):
            err, tried = self._chat(PlatformError(
                'Trae 4011 access_rejected [U002]',
                status=403, code='access_rejected'))
        self.assertEqual(err.status, 403)
        self.assertEqual(err.code, 'access_rejected')
        self.assertEqual(len(tried), 1, f'显式拒绝不该换号，实际打了 {tried}')
        account = store.read_account(tried[0])
        self.assertFalse(store.is_cooling(account),
                         '显式准入拒绝不是账号问题，不该冻结账号')

    def test_solo_access_rejected_falls_back_to_agent_v3(self) -> None:
        """solo 的 access_rejected [U002] 仍可用 agent-v3 兜底成功。"""
        tried: list[str] = []

        async def chat_once(account, model, body, wrapper_model, **kwargs):
            channel = kwargs.get('channel')
            tried.append(channel)
            if channel == 'solo':
                raise PlatformError(
                    'Trae 4011 access_rejected [U002]',
                    status=403, code='access_rejected')
            return PlatformChat(payload={'ok': True, 'channel': channel})

        with mock.patch.object(
                self.adapter, '_ensure_token',
                mock.AsyncMock(side_effect=lambda account: account)), \
             mock.patch.object(
                self.adapter, '_chat_once', mock.AsyncMock(side_effect=chat_once)), \
             mock.patch.object(
                self.adapter, '_agent_v3_preferred', return_value=False):
            result = asyncio.run(self.adapter._chat_accounts(
                'glm-5.3', {'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(tried, ['solo', 'agent_v3'])
        self.assertEqual(result.payload, {'ok': True, 'channel': 'agent_v3'})
        self.assertIn('cn-1', self.adapter._v3_hold)

    def test_credential_error_still_rotates(self) -> None:
        """对照组：401 才该换号——把「停止轮转」限制在风控 / 额度两类。"""
        err, tried = self._chat(PlatformError(
            '令牌失效', status=401, code='unauthorized'))
        self.assertEqual(err.status, 401)
        self.assertEqual(len(set(tried)), 2, f'401 应换到下一个号，实际 {tried}')

    def test_cn_defaults_to_agent_v3_without_hitting_4011_first(self) -> None:
        """CN 3.4.46+（本机 3.4.48）的 llm_utils_chat 准入拒绝，首选 agent-v3。"""
        tried: list[str] = []

        async def chat_once(account, model, body, wrapper_model, **kwargs):
            tried.append(kwargs.get('channel'))
            return PlatformChat(payload={'ok': True, 'channel': kwargs.get('channel')})

        with mock.patch.object(
                self.adapter, '_ensure_token',
                mock.AsyncMock(side_effect=lambda account: account)), \
             mock.patch.object(
                self.adapter, '_chat_once', mock.AsyncMock(side_effect=chat_once)):
            result = asyncio.run(self.adapter._chat_accounts(
                'glm-5.3-flash', {'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(tried, ['agent_v3'])
        self.assertEqual(result.payload, {'ok': True, 'channel': 'agent_v3'})
        self.assertIn('cn-1', self.adapter._v3_hold)

    def test_agent_v3_failure_falls_back_to_solo_and_backoffs(self) -> None:
        """agent-v3 不可用时退回普通通道，并在 5 分钟内不再每请求撞两次。"""
        tried: list[str] = []

        async def chat_once(account, model, body, wrapper_model, **kwargs):
            channel = kwargs.get('channel')
            tried.append(channel)
            if channel == 'agent_v3':
                raise PlatformError('agent task 不可用', status=502,
                                    code='agent_v3_failed')
            return PlatformChat(payload={'ok': True, 'channel': channel})

        with mock.patch.object(
                self.adapter, '_ensure_token',
                mock.AsyncMock(side_effect=lambda account: account)), \
             mock.patch.object(
                self.adapter, '_chat_once', mock.AsyncMock(side_effect=chat_once)):
            asyncio.run(self.adapter._chat_accounts(
                'glm-5.3-flash', {'messages': [{'role': 'user', 'content': 'hi'}]}))
            self.assertEqual(tried, ['agent_v3', 'solo'])
            tried.clear()
            asyncio.run(self.adapter._chat_accounts(
                'glm-5.3-flash', {'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(tried, ['solo'])


class CookieSharedAccountTest(_Base):
    """Coze 共享 Cookie 账号：导入、选号、刷新与鉴权不走 refreshToken。"""

    COOKIE = ('sessionid=abc123; sessionid_ss=abc123; uid_tt=deadbeef; '
              'odin_tt=cafe')

    def test_import_cookie_with_uid(self) -> None:
        pub = self.adapter.import_account({
            'uid': '1607956949108364', 'realm': 'cn',
            'cookie': self.COOKIE, 'nickname': '共享号'})
        self.assertEqual(pub['uid'], '1607956949108364')
        self.assertEqual(pub['realm'], 'cn')
        self.assertTrue(pub['has_cookie'])
        self.assertEqual(pub['auth_mode'], 'cookie')
        self.assertEqual(pub['shared_uid'], '1607956949108364')
        self.assertEqual(pub['source'], 'coze')
        self.assertNotIn('abc123', json.dumps(pub, ensure_ascii=False))
        raw = store.read_account('1607956949108364')
        self.assertIn('sessionid=abc123', raw['cookie'])
        self.assertEqual(raw['token'], '')

    def test_import_cookie_without_uid_probes_user_info(self) -> None:
        fake = {'Result': {
            'UserID': '1607956949108364',
            'UIDFusionInfo': {'OldUID': '362158766174009',
                              'NewUID': '1607956949108364'},
            'ScreenName': '阿黎',
        }}
        with mock.patch.object(client, 'fetch_user_info_from_cookie',
                               mock.AsyncMock(return_value=fake)) as probe:
            pub = self.adapter.import_account({'realm': 'cn',
                                               'cookie': self.COOKIE})
        probe.assert_awaited_once()
        self.assertEqual(pub['uid'], '1607956949108364')
        self.assertEqual(pub['business_uid'], '1607956949108364')
        self.assertEqual(pub['old_uid'], '362158766174009')
        self.assertEqual(pub['nickname'], '阿黎')

    def test_import_cookie_requires_session_and_cn_realm(self) -> None:
        with self.assertRaises(PlatformError):
            self.adapter.import_account({'realm': 'cn', 'cookie': 'foo=bar'})
        with self.assertRaises(PlatformError):
            self.adapter.import_account({'realm': 'intl', 'uid': 'u1',
                                         'cookie': self.COOKIE})

    def test_cookie_account_is_candidate(self) -> None:
        self.adapter.import_account({'uid': '1607956949108364', 'realm': 'cn',
                                     'cookie': self.COOKIE})
        picked = self.adapter._candidates('glm-5.2', 'cn')
        self.assertEqual([a['uid'] for a in picked], ['1607956949108364'])

    def test_ensure_token_never_exchanges_cookie_account(self) -> None:
        self.adapter.import_account({'uid': '1607956949108364', 'realm': 'cn',
                                     'cookie': self.COOKIE})
        account = store.read_account('1607956949108364')
        with mock.patch.object(client, 'exchange_token',
                               mock.AsyncMock(side_effect=AssertionError('不应刷新'))):
            out = asyncio.run(self.adapter._ensure_token(account, force=True))
        self.assertEqual(out['uid'], '1607956949108364')

    def test_refresh_cookie_account_probes_and_updates(self) -> None:
        self.adapter.import_account({'uid': '1607956949108364', 'realm': 'cn',
                                     'cookie': self.COOKIE})
        fake = {'Result': {'UserID': '1607956949108364', 'ScreenName': '阿黎',
                           'NonPlainTextEmail': 'a***@example.com'}}
        with mock.patch.object(client, 'fetch_user_info_from_cookie',
                               mock.AsyncMock(return_value=fake)), \
             mock.patch.object(client, 'exchange_token',
                               mock.AsyncMock(side_effect=AssertionError('不应刷新'))):
            pub = asyncio.run(self.adapter.refresh_account(
                '1607956949108364', force=True))
        self.assertEqual(pub['nickname'], '阿黎')
        self.assertEqual(pub['email'], 'a***@example.com')
        self.assertEqual(pub['lastRefreshError'], '')

    def test_refresh_cookie_account_marks_error(self) -> None:
        self.adapter.import_account({'uid': '1607956949108364', 'realm': 'cn',
                                     'cookie': self.COOKIE})
        with mock.patch.object(client, 'fetch_user_info_from_cookie',
                               mock.AsyncMock(side_effect=PlatformError(
                                   'not logged in', status=401,
                                   code='unauthorized'))):
            with self.assertRaises(PlatformError):
                asyncio.run(self.adapter.refresh_account(
                    '1607956949108364', force=True))
        raw = store.read_account('1607956949108364')
        self.assertEqual(raw['lastRefreshError'], 'not logged in')


if __name__ == '__main__':
    unittest.main()
