"""Qoder 内置网关（`_vendor/`）的本地约定。

`server/platforms/qoder/_vendor/` 是 qoder2api-hub 的源码副本，升级时整目录
覆盖（`tools/vendor_qoder.py`）。覆盖会冲掉两处本地补丁 —— **账号权重**与
**明文导出**，所以这里用离线断言把它们钉住：

  · `Account` 读出 / 写回 `weight`，非法值一律归 0（= 未设置）；
  · `AccountPool.set_weight` 的 0 / 区间 / 非数值语义与 Trae 一致；
  · 没有账号设置权重时选号仍是纯轮转，设置后按权重分摊；
  · `qoder_proxy` 里保留 `POST /accounts/weight` 路由；
  · `/accounts/export?secrets=1` 只对持有网关 API Key 的调用方放开。

测试不联网、不启动回环网关：只用临时账号目录与纯函数。
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import unittest
from unittest import mock

from server.platforms.qoder._vendor import qoder_accounts
from server.platforms.qoder._vendor import qoder_identity_guard


def _write_account(directory: str, uid: str, **extra) -> None:
    data = {
        'uid': uid,
        'realm': 'cn',
        'accessToken': 'token-' + uid,
        'refreshToken': 'refresh-' + uid,
        'expiresAt': 4102444800,       # 2100-01-01，别让它进刷新窗口
    }
    data.update(extra)
    with open(os.path.join(directory, uid + '.json'), 'w',
              encoding='utf-8') as fh:
        json.dump(data, fh)


class AccountWeightFieldTest(unittest.TestCase):

    def test_missing_weight_is_zero(self) -> None:
        account = qoder_accounts.Account({'uid': 'u-1'})
        self.assertEqual(account.weight, 0.0)
        self.assertEqual(account.public()['weight'], 0.0)
        self.assertEqual(account.to_dict()['weight'], 0.0)

    def test_invalid_weights_normalize_to_zero(self) -> None:
        for raw in (None, '', 'abc', -1, 0, float('nan'), float('inf')):
            with self.subTest(raw=raw):
                account = qoder_accounts.Account({'uid': 'u-1', 'weight': raw})
                self.assertEqual(account.weight, 0.0)

    def test_valid_weight_survives_save_and_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _write_account(tmp, 'u-1', weight=2.5)
            pool = qoder_accounts.AccountPool(tmp)
            pool.load()
            account = pool.get('u-1')
            self.assertIsNotNone(account)
            self.assertEqual(account.weight, 2.5)
            account.save(tmp)
            with open(os.path.join(tmp, 'u-1.json'), encoding='utf-8') as fh:
                self.assertEqual(json.load(fh)['weight'], 2.5)


class SetWeightTest(unittest.TestCase):

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name
        _write_account(self.dir, 'u-1')
        self.pool = qoder_accounts.AccountPool(self.dir)
        self.pool.load()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_zero_restores_default(self) -> None:
        updated = self.pool.set_weight('u-1', 3)
        self.assertEqual(updated['weight'], 3)
        updated = self.pool.set_weight('u-1', 0)
        self.assertEqual(updated['weight'], 0)

    def test_unknown_uid_returns_none(self) -> None:
        self.assertIsNone(self.pool.set_weight('missing', 1))

    def test_out_of_range_and_non_numeric_are_rejected(self) -> None:
        for raw in ('abc', None, 0.05, 100.5, float('nan'), float('inf')):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    self.pool.set_weight('u-1', raw)

    def test_weight_does_not_touch_credentials(self) -> None:
        before = self.pool.get('u-1')
        self.pool.set_weight('u-1', 2)
        after = self.pool.get('u-1')
        self.assertEqual(after.access_token, before.access_token)
        self.assertEqual(after.refresh_token, before.refresh_token)
        self.assertEqual(after.expires_at, before.expires_at)


class WeightedSelectionTest(unittest.TestCase):

    def _pool(self, weights: dict[str, float]) -> qoder_accounts.AccountPool:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for uid, weight in weights.items():
            _write_account(tmp.name, uid, weight=weight)
        pool = qoder_accounts.AccountPool(tmp.name)
        pool.load()
        return pool

    def test_no_weight_keeps_plain_round_robin(self) -> None:
        pool = self._pool({'a': 0, 'b': 0})
        picks = [pool.pick(realm='cn').uid for _ in range(4)]
        self.assertEqual(picks, ['a', 'b', 'a', 'b'])

    def test_weight_scales_the_share(self) -> None:
        """权重 3:1 → 40 次选号应当是 30:10（平滑加权轮转，不是随机）。"""
        pool = self._pool({'a': 3, 'b': 1})
        counts = {'a': 0, 'b': 0}
        for _ in range(40):
            counts[pool.pick(realm='cn').uid] += 1
        self.assertEqual(counts, {'a': 30, 'b': 10})

    def test_expiry_weight_still_multiplies(self) -> None:
        """账号权重不能覆盖「临期优先」：只与临期权重相乘（补丁落点守卫）。"""
        pool = self._pool({'a': 2, 'b': 2})
        account = pool.get('a')
        self.assertEqual(pool._expiry_weight(account), 1)
        self.assertEqual(
            qoder_accounts.selection_weight(account), 2.0)
        path = os.path.join(os.path.dirname(qoder_accounts.__file__),
                            'qoder_accounts.py')
        with open(path, encoding='utf-8') as fh:
            source = fh.read()
        self.assertIn(
            'weights = [self._expiry_weight(a) * selection_weight(a)',
            source)


class ImportSourceTest(unittest.TestCase):
    """「从本机客户端导入」要如实标成 `desktop-app`（登录器上传依赖它）。"""

    def test_import_row_keeps_desktop_source_and_rejects_forgery(self) -> None:
        row = qoder_accounts.normalise_import_row({
            'uid': 'u-src', 'accessToken': 'dt-x', 'realm': 'cn',
            'source': 'desktop-app'})
        self.assertEqual(row['source'], 'desktop-app')
        forged = qoder_accounts.normalise_import_row({
            'uid': 'u-src', 'accessToken': 'dt-x', 'realm': 'cn',
            'source': 'oauth'})
        self.assertEqual(forged['source'], 'import')
        default = qoder_accounts.normalise_import_row({
            'uid': 'u-src', 'accessToken': 'dt-x', 'realm': 'cn'})
        self.assertEqual(default['source'], 'import')


class WeightRouteTest(unittest.TestCase):

    def test_proxy_handler_keeps_the_weight_route(self) -> None:
        path = os.path.join(os.path.dirname(qoder_accounts.__file__),
                            'qoder_proxy.py')
        with open(path, encoding='utf-8') as fh:
            source = fh.read()
        self.assertIn('"/accounts/weight"', source)
        self.assertIn('POOL.set_weight(uid, payload.get("weight"))', source)


class IdentityGuardTest(unittest.TestCase):
    """1.10.2/1.10.3 的出站身份句守卫：只中和第三方品牌，自家品牌豁免。"""

    def test_default_off_without_env(self) -> None:
        env = os.environ.pop('QD_IDENTITY_GUARD', None)
        try:
            self.assertFalse(qoder_identity_guard.guard_enabled())
        finally:
            if env is not None:
                os.environ['QD_IDENTITY_GUARD'] = env

    def test_third_party_identity_is_neutralized(self) -> None:
        text, hits = qoder_identity_guard.neutralize_text(
            'You are Claude Code, an interactive CLI tool.')
        self.assertEqual(hits, 1)
        self.assertEqual(text, 'You are Claude Code , an interactive CLI tool.')

    def test_own_brand_is_exempt(self) -> None:
        text, hits = qoder_identity_guard.neutralize_text('You are Qoder, a tool.')
        self.assertEqual(hits, 0)
        self.assertEqual(text, 'You are Qoder, a tool.')

    def test_powered_by_sentence_is_neutralized(self) -> None:
        text, hits = qoder_identity_guard.neutralize_text(
            'This service is powered by DeepSeek Harness.')
        self.assertEqual(hits, 1)
        self.assertIn('DeepSeek Harness .', text)

    def test_neutralization_is_idempotent(self) -> None:
        once, _ = qoder_identity_guard.neutralize_text('You are Codex, ok.')
        twice, hits = qoder_identity_guard.neutralize_text(once)
        self.assertEqual(hits, 0)
        self.assertEqual(twice, once)


class CampaignEligibilityTest(unittest.TestCase):
    """活动资格只按上游明确证据推断（1.10.6 起，issue #179）。

    上游 `achievementCompleted` 缺失时，旧代码 `bool(...)` 会把它当成 False，
    等于把「上游没给证据」误报成「新人任务未完成」；活动没出现在列表里也被
    写成「无资格(不在定向)」。本组用例钉住两条口径：
      · 缺字段 / 非 bool → None，不推断门槛；
      · 未展示（查询成功但没列出）与查询失败分开陈述，都不说「无资格」。
    """

    def test_missing_achievement_field_is_not_a_prerequisite(self) -> None:
        # 上游没给 achievementCompleted：不能推断「需先完成任务」
        self.assertFalse(qoder_accounts.campaign_needs_achievement({
            'claim_status': 'NOT_ELIGIBLE',
            'required_achievement_key': 'sites_first_use',
            'achievement_completed': None,
            'unavailable_reason': '',
        }))

    def test_explicit_achievement_reason_is_a_prerequisite(self) -> None:
        self.assertTrue(qoder_accounts.campaign_needs_achievement({
            'claim_status': 'NOT_ELIGIBLE',
            'achievement_completed': None,
            'unavailable_reason': 'ACHIEVEMENT_NOT_COMPLETED',
        }))
        self.assertTrue(qoder_accounts.campaign_needs_achievement({
            'claim_status': 'ACHIEVEMENT_NOT_COMPLETED',
        }))
        self.assertTrue(qoder_accounts.campaign_needs_achievement({
            'claim_status': 'NOT_ELIGIBLE',
            'required_achievement_key': 'sites_first_use',
            'achievement_completed': False,
        }))

    def test_claimable_or_claimed_never_needs_achievement(self) -> None:
        for status in ('CLAIMABLE', 'CLAIMED'):
            with self.subTest(status=status):
                self.assertFalse(qoder_accounts.campaign_needs_achievement({
                    'claim_status': status,
                    'achievement_completed': False,
                    'unavailable_reason': 'ACHIEVEMENT_NOT_COMPLETED',
                }))

    def test_other_reason_wins_over_missing_evidence(self) -> None:
        # 有明确原因但不是成就门槛 → 不是任务未完成
        self.assertFalse(qoder_accounts.campaign_needs_achievement({
            'claim_status': 'NOT_ELIGIBLE',
            'achievement_completed': None,
            'unavailable_reason': 'RISK_BLOCKED',
        }))


class CampaignAggregateTest(unittest.TestCase):
    """聚合行：未展示 / 查询失败分开标注，不推断资格。"""

    class _FakeAccount(object):
        def __init__(self, uid, status, nickname=''):
            self.uid = uid
            self.nickname = nickname
            self.realm = 'cn'
            self.campaign_codes = {}
            self.campaign_status = None
            self._status = status

        def campaigns(self, force=False):
            return self._status

    def test_not_listed_and_query_failed_are_separate(self) -> None:
        from server.platforms.qoder._vendor import qoder_tasks

        campaign = {
            'campaign_id': 'act-1', 'campaign_key': 'act-1',
            'action_type': 'CLAIM_BENEFIT',
            'claim_status': 'CLAIMABLE',
            'benefit': {'kind': 'CREDITS', 'amount': 100},
            'achievement_completed': None,
            'unavailable_reason': '',
        }
        accounts = [
            self._FakeAccount('u-listed', {'ok': True, 'campaigns': [campaign]},
                              'listed'),
            self._FakeAccount('u-empty', {'ok': True, 'campaigns': []}, 'empty'),
            self._FakeAccount('u-failed', {'ok': False}, 'failed'),
        ]
        diagnostics = {}
        rows, _codes = qoder_tasks.aggregate_campaign_rows(
            accounts, diagnostics=diagnostics)

        self.assertEqual(diagnostics.get('queries_ok'), 2)
        self.assertEqual(len(rows), 1)
        desc = rows[0]['description']
        self.assertIn('上游未展示 1/3：empty', desc)
        self.assertIn('查询失败 1/3：failed', desc)
        self.assertNotIn('无资格', desc)


class RealmOpenapiHostTest(unittest.TestCase):
    """业务端点按凭证 realm 选 openapi 主机（COD-84 / COD-85 的口径）。

    本仓 vendor 的 `openapi_candidates` 比参考实现更严（env → cfg → 区域兜底 →
    openapi.<domain> → website，VPC 直接短路），但此前没有任何用例钉住「intl
    凭证不会打到国内主机」。这里 patch `http_json` 记录实际请求主机，离线断言。
    """

    def setUp(self) -> None:
        self._env = {k: os.environ.get(k) for k in
                     ('QD_NATIVE_IDENTITY', 'QD_MACHINE_IDENTITY_CACHE',
                      'QD_MACHINE_IDENTITY_VOTE')}
        os.environ['QD_NATIVE_IDENTITY'] = '0'
        os.environ['QD_MACHINE_IDENTITY_CACHE'] = 'off'
        os.environ['QD_MACHINE_IDENTITY_VOTE'] = '0'
        self._missing = dict(qoder_accounts._OPENAPI_404)
        qoder_accounts._OPENAPI_404.clear()
        self._patchers = []

    def tearDown(self) -> None:
        for patcher in self._patchers:
            patcher.stop()
        qoder_accounts._OPENAPI_404.clear()
        qoder_accounts._OPENAPI_404.update(self._missing)
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _account(self, realm: str, domain: str = '') -> object:
        return qoder_accounts.Account({
            'uid': 'u-1', 'realm': realm, 'domain': domain,
            'accessToken': 'token', 'refreshToken': 'refresh',
            'expiresAt': 4102444800,
        })

    def _patch_http(self, payload):
        import unittest.mock as mock
        seen = []

        def fake(url, *args, **kwargs):
            seen.append(url)
            return payload

        patcher = mock.patch.object(qoder_accounts, 'http_json', fake)
        patcher.start()
        self._patchers.append(patcher)
        return seen

    def test_cn_account_hits_cn_openapi(self) -> None:
        seen = self._patch_http({'campaigns': [], 'showCampaign': True})
        self._account('cn').campaigns(force=True)
        self.assertTrue(seen)
        self.assertTrue(all('openapi.qoder.com.cn' in u for u in seen), seen)

    def test_intl_account_hits_intl_openapi(self) -> None:
        seen = self._patch_http({'campaigns': [], 'showCampaign': True})
        self._account('intl', 'qoder.com').campaigns(force=True)
        self.assertTrue(seen)
        # 2026-12-25 对齐 Qoder 桌面端 0.6.12：国际版 openapi 首选 api.qoder.sh，
        # 旧的 openapi.qoder.sh 退为回退。
        self.assertTrue(all('api.qoder.sh' in u for u in seen), seen)
        self.assertTrue(all('openapi.qoder.sh' not in u for u in seen), seen)

    def test_realm_inferred_from_domain(self) -> None:
        # 老凭证没有 realm 字段时按 domain 反推，不能默认落到国内
        account = qoder_accounts.Account({
            'uid': 'u-2', 'domain': 'qoder.sh',
            'accessToken': 'token', 'refreshToken': 'refresh',
            'expiresAt': 4102444800,
        })
        self.assertEqual(account.realm, 'intl')

    def test_unknown_realm_falls_back_to_cn(self) -> None:
        account = qoder_accounts.Account({
            'uid': 'u-3', 'realm': 'unknown',
            'accessToken': 'token', 'refreshToken': 'refresh',
            'expiresAt': 4102444800,
        })
        self.assertEqual(account.realm, 'cn')
        seen = self._patch_http({'campaigns': [], 'showCampaign': True})
        account.campaigns(force=True)
        self.assertTrue(all('openapi.qoder.com.cn' in u for u in seen), seen)

    def test_intl_legacy_checkin_404_is_reported_not_raised(self) -> None:
        import unittest.mock as mock
        import urllib.error

        def fake(url, *args, **kwargs):
            raise urllib.error.HTTPError(url, 404, 'Not Found', {}, None)

        patcher = mock.patch.object(qoder_accounts, 'http_json', fake)
        patcher.start()
        self._patchers.append(patcher)
        ok, status = self._account('intl', 'qoder.com').checkin_status()
        self.assertFalse(ok)
        self.assertTrue(status.get('unavailable'))
        self.assertEqual(status.get('http'), 404)


class ExportPatchTest(unittest.TestCase):
    """上游 1.10.2 起 HTTP 导出默认拒发明文；本地只给 API Key 调用方放开。"""

    def test_export_branch_keeps_local_api_key_gate(self) -> None:
        path = os.path.join(os.path.dirname(qoder_accounts.__file__),
                            'qoder_proxy.py')
        with open(path, encoding='utf-8') as fh:
            source = fh.read()
        self.assertIn('identify_key(supplied)', source)
        self.assertIn('include_secrets=include_secrets', source)


class Desktop0612ProtocolTest(unittest.TestCase):
    """Qoder 桌面端 0.6.12（worker 1.2.2-hotfix.2）协议常量与默认档案。"""

    def test_default_cosy_version_and_app_profile(self) -> None:
        from server.platforms.qoder._vendor import qoder_sign
        self.assertEqual(qoder_sign.COSY_VERSION, '1.2.2-hotfix.2')
        self.assertEqual(qoder_sign.COSY_PROFILE, 'app')
        self.assertEqual(qoder_sign.COSY_CLIENT_TYPE, '10')

    def test_intl_and_cn_openapi_fallbacks(self) -> None:
        intl = qoder_accounts.get_realm_config('intl')
        self.assertEqual(intl['openapi'], 'https://api.qoder.sh')
        self.assertIn('https://openapi.qoder.sh',
                      intl.get('openapi_fallbacks') or ())
        cn = qoder_accounts.get_realm_config('cn')
        self.assertIn('https://gateway.qoder.com.cn',
                      cn.get('openapi_fallbacks') or ())


class VendorManifestTest(unittest.TestCase):
    """`tools/vendor_qoder.py` 的模块清单必须覆盖副本里的每一条包内导入。

    1.9.12 起 `qoder_proxy.py` 在**顶层**就 `from . import qoder_web_response`，
    清单漏一个文件不是「少个可选能力」，而是内置网关直接 ImportError、整个
    Qoder 平台起不来。所以这里正向校验：副本里出现的每个 `qoder_*` 模块都
    必须被清单收录、且文件真的在。
    """

    def _manifest(self) -> list[str]:
        import importlib.util
        path = os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(qoder_accounts.__file__))), 'tools', 'vendor_qoder.py')
        spec = importlib.util.spec_from_file_location('_vendor_qoder_manifest', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return list(module.MODULES)

    def test_every_vendored_import_is_listed(self) -> None:
        manifest = self._manifest()
        listed = {name[:-3] if name.endswith('.py') else name for name in manifest}
        vendor_dir = os.path.dirname(os.path.abspath(qoder_accounts.__file__))
        referenced: set[str] = set()
        pattern = re.compile(r'^\s*(?:from \. import (qoder_\w+)|from \.qoder_(\w+) import)',
                             re.M)
        for name in os.listdir(vendor_dir):
            if not name.endswith('.py'):
                continue
            with open(os.path.join(vendor_dir, name), encoding='utf-8') as fh:
                for match in pattern.finditer(fh.read()):
                    referenced.add(match.group(1) or ('qoder_' + match.group(2)))
        missing = sorted(referenced - listed)
        self.assertEqual(missing, [], 'vendor_qoder.py 的 MODULES 漏了：%s' % missing)
        for name in manifest:
            self.assertTrue(os.path.isfile(os.path.join(vendor_dir, name)),
                            '清单里的 %s 不在 _vendor/ 里' % name)

    def test_web_tool_modules_are_shipped(self) -> None:
        """1.9.12 的三种联网后端各自一个模块，缺一个就少一种后端。"""
        manifest = self._manifest()
        for name in ('qoder_webtools.py', 'qoder_web_response.py',
                     'qoder_official_web.py', 'qoder_external_web.py',
                     'qoder_identity_guard.py'):
            self.assertIn(name, manifest)


class EmptyTurnGuardTest(unittest.TestCase):
    """1.10.7（issue #181）：空轮次判定不再要求声明工具。

    上游只回 reasoning、或什么都不回，以前在「请求没声明 tools」时会被当成
    成功 stop 交给客户端，表现是「没有文本、没有工具调用、没有 usage」。
    """

    def _frames(self, delta: dict, finish: str = 'stop') -> list[bytes]:
        import json as _json
        payload = {'choices': [{'delta': delta, 'finish_reason': finish}]}
        return [('data: ' + _json.dumps(payload) + '\n\n').encode('utf-8')]

    def test_reasoning_only_turn_fails_without_declared_tools(self) -> None:
        from server.platforms.qoder._vendor import qoder_proxy
        with self.assertRaises(qoder_proxy.EmptyToolEcho):
            list(qoder_proxy._sse_guard_empty_tool_turn(
                self._frames({'reasoning_content': 'thinking...'})))

    def test_visible_content_still_passes(self) -> None:
        from server.platforms.qoder._vendor import qoder_proxy
        frames = self._frames({'content': 'hello'})
        self.assertEqual(list(qoder_proxy._sse_guard_empty_tool_turn(frames)), frames)

    def test_length_finish_is_not_treated_as_empty(self) -> None:
        from server.platforms.qoder._vendor import qoder_proxy
        frames = self._frames({}, finish='length')
        self.assertEqual(list(qoder_proxy._sse_guard_empty_tool_turn(frames)), frames)


class PrestreamGraceTest(unittest.TestCase):
    """1.10.7（issue #181）：首字节前的心跳不再提交响应头。

    排队 / 额度 / 模型拒绝都在几秒内到达，只有 HTTP 状态码是所有客户端都能显示的；
    流内错误块 AI SDK 类客户端不渲染。超过 grace 才视为「上游只是慢」并提交保活。
    """

    def test_grace_defaults_to_25_seconds(self) -> None:
        from server.platforms.qoder._vendor import qoder_proxy
        self.assertEqual(qoder_proxy.PRESTREAM_GRACE_SECS, 25.0)

    def test_visible_queue_helpers_are_gone(self) -> None:
        from server.platforms.qoder._vendor import qoder_proxy
        for name in ('visible_queue_acquire', '_queue_notice',
                     '_queue_error_frame', 'QUEUE_MSG_WAIT_ZH'):
            self.assertFalse(hasattr(qoder_proxy, name), name)


class MiniMaxStructuredHistoryTest(unittest.TestCase):
    """1.10.8（issue #183）：MiniMax 的显示名与上游 key 都进结构化白名单。

    MiniMax-M4 在国际区 auto 模式下此前走文本化历史，模型会照抄伪协议并频繁
    回吐截断的工具调用（实测 58 轮里 12 轮 fail-closed）。白名单要同时覆盖
    `minimax`（显示名）和 `mmodel`（上游 key）。
    """

    def test_display_name_and_upstream_key_are_structured(self) -> None:
        from server.platforms.qoder._vendor import qoder_proxy
        with mock.patch.dict(os.environ, {
                'QD_STRUCTURED_TOOL_HISTORY': 'auto',
                'QD_STRUCTURED_TOOL_HISTORY_REALMS': 'cn,intl'}):
            self.assertTrue(qoder_proxy.structured_tool_history_enabled(
                model='MiniMax-M4', model_key='', realm='intl'))
            self.assertTrue(qoder_proxy.structured_tool_history_enabled(
                model='', model_key='mmodel', realm='cn'))
            # 未验证过的模型仍保持文本化（auto 不放大范围）。
            self.assertFalse(qoder_proxy.structured_tool_history_enabled(
                model='some-unverified-model', model_key='', realm='cn'))


class ReasoningEffortAuditTest(unittest.TestCase):
    """1.10.8（issue #182）：响应头与 usage 行能区分「没请求」和「请求了」。

    官方目录标 `is_reasoning=false` 的模型，官方客户端根本不下发档位；网关仍
    转发客户端请求的档位，但要把「请求档位 / 实际下发 / 目录默认 / 支持档位」
    写出来，避免只能事后从 token 数猜。
    """

    def test_header_reports_request_and_catalog_facts(self) -> None:
        from server.platforms.qoder._vendor import qoder_proxy
        meta = {'is_reasoning': True, 'thinking_config': {'enabled': {
            'efforts': {'low': {}, 'high': {'is_default': True}}}}}
        line = qoder_proxy.effort_audit_header('high', 'high', meta)
        self.assertIn('requested=high', line)
        self.assertIn('sent=high', line)
        self.assertIn('default=high', line)
        self.assertIn('supported=low,high', line)
        self.assertIn('catalog_is_reasoning=true', line)
        self.assertEqual(
            qoder_proxy.effort_header_value({
                'effort_requested': 'high', 'effort': 'high',
                '_effort_meta': meta}), line)

    def test_missing_levels_are_marked_absent_not_guessed(self) -> None:
        from server.platforms.qoder._vendor import qoder_proxy
        self.assertEqual(
            qoder_proxy.effort_header_value({}),
            'requested=absent; sent=absent; default=none; '
            'supported=none; catalog_is_reasoning=false')


if __name__ == '__main__':
    unittest.main()
