"""模型可用容量（`GET /v1/capacity?model=`，G-P1-1）。

两层口径：
  · `services.capacity`：按账号字段数「现在有几号能服务」——账号级不可用全部
    排除，WorkBuddy 再叠加该模型的 6004 限流台账；
  · 网关路由：鉴权 / 别名解析 / 平台分流 / 隐藏名单归零 / 组合成员求和。

全部离线：不连上游、不读真实数据库。
"""
from __future__ import annotations

import asyncio
import datetime
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server.routers import gateway  # noqa: E402
from server.services import capacity  # noqa: E402

NOW = 1_800_000_000.0


def _iso(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).isoformat()


class _Request:
    """最小 Request 形状：路由只读 query_params / headers。"""

    def __init__(self, model: str | None = None, ua: str = 'test') -> None:
        params: dict = {}
        if model is not None:
            params['model'] = model
        self.query_params = params
        self.headers = {'user-agent': ua} if ua else {}

    class url:  # noqa: N801
        path = '/v1/capacity'


class PlatformCountsTest(unittest.TestCase):
    def test_account_level_filters(self) -> None:
        accounts = [
            {'uid': 'ok'},
            {'uid': 'off', 'disabled': True},
            {'uid': 'checkin', 'checkin_only': True},
            {'uid': 'cooling', 'cooling': True},
            {'uid': 'cool_future', 'cooling_until': NOW + 60},
            {'uid': 'cool_past', 'cooling_until': NOW - 1},
            {'uid': 'risk', 'refresh_risk': {'until': NOW + 60}},
            {'uid': 'risk_review', 'refresh_risk': {'needs_review': True}},
            {'uid': 'full', 'in_flight': 2, 'in_flight_max': 2},
            {'uid': 'busy_ok', 'in_flight': 1, 'in_flight_max': 2},
        ]
        self.assertEqual(capacity.platform_counts(accounts, now=NOW), (3, 3))

    def test_realm_filter_normalizes_platform_aliases(self) -> None:
        accounts = [
            {'uid': 'cn', 'realm': 'cn'},
            {'uid': 'intl', 'realm': 'intl'},
            {'uid': 'unknown'},
        ]
        self.assertEqual(capacity.platform_counts(accounts, realm='global', now=NOW),
                         (2, 2))
        self.assertEqual(capacity.platform_counts(accounts, realm='cn', now=NOW),
                         (2, 2))
        self.assertEqual(capacity.platform_counts(accounts, now=NOW), (3, 3))

    def test_non_list_input_is_zero(self) -> None:
        self.assertEqual(capacity.platform_counts(None, now=NOW), (0, 0))
        self.assertEqual(capacity.platform_counts({'not': 'a list'}, now=NOW), (0, 0))

    def test_breaker_and_degrade_block_like_cooldown(self) -> None:
        """熔断 / 连败降权与冷却并列：任一未到期都不能算进容量。"""
        accounts = [
            {'uid': 'ok'},
            {'uid': 'breaker', 'breaker_until': _iso(NOW + 60)},
            {'uid': 'breaker_past', 'breaker_until': _iso(NOW - 1)},
            {'uid': 'degrade', 'degrade_until': _iso(NOW + 60)},
            {'uid': 'degrade_past', 'degrade_until': _iso(NOW - 1)},
        ]
        self.assertEqual(capacity.platform_counts(accounts, now=NOW), (3, 3))

    def test_fresh_quota_exhausted_blocks_until_ttl(self) -> None:
        """新鲜的无额度状态要算作不可用；过期的旧状态不挡（可能已充值）。"""
        accounts = [
            {'uid': 'ok'},
            {'uid': 'exhausted', 'quota': {'state': 'quota_exhausted', 'at': NOW}},
            {'uid': 'credit', 'quota': {'state': 'credits_exhausted', 'at': NOW - 60}},
            {'uid': 'stale', 'quota': {'state': 'quota_exhausted',
                                       'at': NOW - 3600}},
            {'uid': 'no_at', 'quota': {'state': 'quota_exhausted'}},
        ]
        self.assertEqual(capacity.platform_counts(accounts, now=NOW), (3, 3))


class WorkbuddyCountsTest(unittest.TestCase):
    def test_model_cooldown_only_blocks_that_model(self) -> None:
        accounts = [
            {'uid': 'a', 'realm': 'cn'},
            {'uid': 'b', 'realm': 'cn', 'rate_limited_models': [
                {'model': 'glm-5.2', 'until': _iso(NOW + 60)}]},
            {'uid': 'c', 'realm': 'cn', 'rate_limited_models': [
                {'model': 'glm-5.2', 'until': _iso(NOW - 1)}]},
            {'uid': 'd', 'realm': 'global', 'rate_limited_models': [
                {'model': 'glm-5.2', 'reset_at': _iso(NOW + 60)}]},
        ]
        # 模型限流只挡「该模型」：b 进 pool_available 但不进 model_available。
        self.assertEqual(
            capacity.workbuddy_counts(accounts, model='glm-5.2', realm='cn', now=NOW),
            (2, 3))
        # 前缀与大小写不影响比对；其他模型不被这条限流误伤。
        self.assertEqual(
            capacity.workbuddy_counts(accounts, model='cn:GLM-5.2', realm='cn', now=NOW),
            (2, 3))
        self.assertEqual(
            capacity.workbuddy_counts(accounts, model='deepseek-v4', realm='cn', now=NOW),
            (3, 3))
        self.assertEqual(
            capacity.workbuddy_counts(accounts, model='global:glm-5.2', realm='global',
                                      now=NOW),
            (0, 1))

    def test_row_without_parseable_time_still_blocks(self) -> None:
        accounts = [{'uid': 'a', 'rate_limited_models': [{'model': 'm'}]}]
        self.assertEqual(capacity.workbuddy_counts(accounts, model='m', now=NOW),
                         (0, 1))

    def test_account_level_unavailable_excluded_from_both(self) -> None:
        accounts = [
            {'uid': 'cooling', 'cooling': True},
            {'uid': 'manual', 'manual_disabled': True},
            {'uid': 'disabled', 'disabled': True},
            {'uid': 'risk', 'refresh_risk': {'until': NOW + 60}},
            {'uid': 'full', 'in_flight': 1, 'in_flight_max': 1},
            {'uid': 'ok'},
        ]
        self.assertEqual(capacity.workbuddy_counts(accounts, model='m', now=NOW),
                         (1, 1))


class CapacityRouteTest(unittest.TestCase):
    def _ok_patches(self, *, key=None, upstream=None, status=None):
        """鉴权 / 上游 / 状态 / 记账的公共 mock；返回上下文管理器列表。"""
        key = key if key is not None else {'name': 'k'}
        upstream = upstream if upstream is not None else {
            'base_url': 'http://up', 'api_key': 'x', 'is_default': True}
        status = status if status is not None else {'connected': True, 'accounts': []}
        return [
            mock.patch.object(gateway, '_map_model', side_effect=lambda m: m),
            mock.patch.object(gateway, '_authorize',
                              return_value=(key, '1.2.3.4', None)),
            mock.patch.object(gateway, '_upstream_for',
                              return_value=(upstream, None)),
            mock.patch.object(gateway.wb2api, 'get_status',
                              new=mock.AsyncMock(return_value=status)),
            mock.patch.object(gateway, '_record'),
            mock.patch.object(gateway.modelpolicy, 'is_hidden', return_value=False),
        ]

    def _run(self, request, patches):
        for p in patches:
            p.start()
        try:
            return asyncio.run(gateway.model_capacity(request))
        finally:
            for p in reversed(patches):
                p.stop()

    def test_missing_model_is_400(self) -> None:
        resp = asyncio.run(gateway.model_capacity(_Request(None)))
        self.assertEqual(resp.status_code, 400)

    def test_workbuddy_counts_and_records(self) -> None:
        status = {'connected': True, 'accounts': [
            {'uid': 'a', 'realm': 'cn'},
            {'uid': 'b', 'realm': 'cn', 'rate_limited_models': [
                {'model': 'glm-5.2', 'until': '2099-01-01T00:00:00Z'}]},
            {'uid': 'c', 'realm': 'global'},
        ]}
        patches = self._ok_patches(status=status)
        with patches[0], patches[1], patches[2], patches[3] as get_status, \
                patches[4] as record, patches[5]:
            body = asyncio.run(gateway.model_capacity(_Request('cn:glm-5.2')))
        self.assertEqual(body, {
            'model': 'cn:glm-5.2',
            'model_available_accounts': 1,
            'available_accounts': 2,
        })
        get_status.assert_awaited_once_with(base_url='http://up', api_key='x')
        record.assert_called_once()
        # 管理端点口径：记一条 0-token 日志，但不写模型名（否则组合日志会
        # 把一次探活当成真实请求）。
        logged = record.call_args.args
        self.assertEqual(logged[2], '')
        self.assertEqual(logged[3], '')
        self.assertEqual(logged[5:8], (0, 0, 0))

    def test_platform_counts_respect_realm_hint(self) -> None:
        class FakeTrae:
            name = 'trae'
            realm_aware = True

            def realm_of_model(self, model: str) -> str:
                return 'cn'

            def list_accounts(self) -> list[dict]:
                return [
                    {'uid': 'cn1', 'realm': 'cn'},
                    {'uid': 'intl1', 'realm': 'intl', 'cooling': True},
                    {'uid': 'intl2', 'realm': 'intl'},
                    {'uid': 'off', 'realm': 'cn', 'disabled': True},
                ]

        patches = self._ok_patches()
        with patches[0], patches[1], patches[2], patches[3], patches[4], \
                patches[5], \
                mock.patch.object(gateway.platforms, 'get', return_value=FakeTrae()):
            body = asyncio.run(gateway.model_capacity(_Request('traecn/glm-5.2')))
        self.assertEqual(body, {
            'model': 'traecn/glm-5.2',
            'model_available_accounts': 1,
            'available_accounts': 1,
        })

    def test_hidden_model_zeroes_model_available_only(self) -> None:
        status = {'connected': True, 'accounts': [{'uid': 'a', 'realm': 'cn'}]}
        patches = self._ok_patches(status=status)
        with patches[0], patches[1], patches[2], patches[3], patches[4], \
                mock.patch.object(gateway.modelpolicy, 'is_hidden',
                                  side_effect=lambda m: m == 'glm-5.2'):
            body = asyncio.run(gateway.model_capacity(_Request('glm-5.2')))
        self.assertEqual(body['model_available_accounts'], 0)
        self.assertEqual(body['available_accounts'], 1)

    def test_global_allowed_disallowed_zeroes_model_available(self) -> None:
        """全局 allowed 是实例级上限：不在名单里就不报容量（与隐藏同口径）。"""
        status = {'connected': True, 'accounts': [{'uid': 'a', 'realm': 'cn'}]}
        patches = self._ok_patches(status=status)
        with patches[0], patches[1], patches[2], patches[3], patches[4], \
                patches[5], \
                mock.patch.object(gateway.modelpolicy, 'is_allowed',
                                  side_effect=lambda m: m != 'glm-5.2'):
            body = asyncio.run(gateway.model_capacity(_Request('glm-5.2')))
        self.assertEqual(body['model_available_accounts'], 0)
        self.assertEqual(body['available_accounts'], 1)

    def test_alias_resolves_before_counting(self) -> None:
        status = {'connected': True, 'accounts': [
            {'uid': 'cn', 'realm': 'cn'},
            {'uid': 'global', 'realm': 'global'},
        ]}
        patches = self._ok_patches(status=status)
        with mock.patch.object(gateway, '_map_model',
                               side_effect=lambda m: 'global:glm-5.2'), \
                patches[1], patches[2], patches[3], patches[4], patches[5]:
            body = asyncio.run(gateway.model_capacity(_Request('fast')))
        self.assertEqual(body['model'], 'global:glm-5.2')
        self.assertEqual(body['available_accounts'], 1)
        self.assertEqual(body['model_available_accounts'], 1)

    def test_status_failure_is_503(self) -> None:
        patches = self._ok_patches(status={'connected': False, 'error': 'boom'})
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            resp = asyncio.run(gateway.model_capacity(_Request('glm-5.2')))
        self.assertEqual(resp.status_code, 503)

    def test_upstream_resolution_error_propagates(self) -> None:
        from fastapi.responses import JSONResponse

        err = JSONResponse({'error': {'code': 'upstream_unavailable'}},
                           status_code=503)
        with mock.patch.object(gateway, '_map_model', side_effect=lambda m: m), \
                mock.patch.object(gateway, '_authorize',
                                  return_value=({'name': 'k'}, '1.2.3.4', None)), \
                mock.patch.object(gateway, '_upstream_for',
                                  return_value=(None, err)):
            resp = asyncio.run(gateway.model_capacity(_Request('glm-5.2')))
        self.assertIs(resp, err)

    def test_combo_sums_enabled_members(self) -> None:
        class FakeCombo:
            name = 'combo'
            routable = True

        class FakeTrae:
            name = 'trae'
            realm_aware = True

            def realm_of_model(self, model: str) -> str:
                return 'cn'

            def list_accounts(self) -> list[dict]:
                return [
                    {'uid': 't1', 'realm': 'cn'},
                    {'uid': 't2', 'realm': 'cn', 'disabled': True},
                ]

        class FakeWorkbuddy:
            name = 'workbuddy'
            routable = False

        adapters = {'combo': FakeCombo(), 'trae': FakeTrae(),
                    'workbuddy': FakeWorkbuddy()}
        combo = {'name': 'fast', 'enabled': True, 'members': [
            {'platform': 'trae', 'model': 'glm-5.2', 'realm': 'cn',
             'enabled': True, 'weight': 1.0},
            {'platform': 'workbuddy', 'model': 'cn:glm-5.2', 'realm': '',
             'enabled': True, 'weight': 1.0},
            {'platform': 'trae', 'model': 'off', 'realm': 'cn',
             'enabled': False, 'weight': 1.0},
        ]}
        status = {'connected': True, 'accounts': [{'uid': 'w1', 'realm': 'cn'}]}
        patches = self._ok_patches(status=status)
        with patches[0], patches[1], patches[2], patches[3], patches[4], \
                patches[5], \
                mock.patch.object(gateway.platforms, 'get',
                                  side_effect=lambda name: adapters.get(name)), \
                mock.patch.object(gateway.combo_service, 'cached',
                                  return_value=combo), \
                mock.patch.object(gateway.combo_service, 'enabled_members',
                                  return_value=[m for m in combo['members']
                                                if m['enabled']]):
            body = asyncio.run(gateway.model_capacity(_Request('combo/fast')))
        self.assertEqual(body['model_available_accounts'], 2)
        self.assertEqual(body['available_accounts'], 2)

    def test_key_whitelist_disallowed_zeroes_model_available(self) -> None:
        status = {'connected': True, 'accounts': [{'uid': 'a', 'realm': 'cn'}]}
        patches = self._ok_patches(key={'name': 'k', 'models': ['other']},
                                   status=status)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            body = asyncio.run(gateway.model_capacity(_Request('glm-5.2')))
        self.assertEqual(body['model_available_accounts'], 0)
        self.assertEqual(body['available_accounts'], 1)


if __name__ == '__main__':
    unittest.main()
