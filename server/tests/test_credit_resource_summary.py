"""WorkBuddy 5.14.2 积分资源汇总（summary + paid/free packages）。

5.14.2 客户端 `main/account.js` 已不再调用旧 `/billing/meter/get-user-resource`：
余额改读 `/billing/meter/get-user-resource-summary`（无 /v2 前缀，body {}），
到期批次改读 paid / free 明细。本文件锁住：

  · 汇总路径 / 请求体 / Accept-Language（CN zh、GL en）；
  · 字符串小数与 *Precise 字段解析，资源点包跳过；
  · 明细只补到期批次、不参与余额合计；明细合计对不上或失败时只丢到期桶；
  · 新路径仍回旧 Accounts 信封时按旧口径兼容；
  · SlicePeriodUsageDetails 单周期合并与到期时间多形态回落。
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server import config  # noqa: E402
from server.services import tencent  # noqa: E402

_CN = timezone(timedelta(hours=8))
PAID = 'TCACA_code_038_OhvqZtiPKr'
FREE = 'TCACA_code_007_nzdH5h4Nl0'


class _Resp:
    def __init__(self, payload, status=200):
        self.status_code = status
        self._payload = payload
        self.headers = {}
        try:
            self.content = json.dumps(payload).encode('utf-8')
        except Exception:  # noqa: BLE001
            self.content = b''

    def json(self):
        return self._payload


class _Client:
    def __init__(self, routes, calls):
        self.routes = routes
        self.calls = calls

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, json=None, headers=None, **kw):
        self.calls.append({'url': url, 'json': json, 'headers': headers or {}})
        for needle, response in self.routes.items():
            if needle in url:
                if callable(response):
                    return response(url, json, headers)
                return response
        return _Resp({'code': 404, 'msg': 'not found'}, status=404)


def _run(routes: dict, auth: dict | None = None):
    calls: list[dict] = []
    auth = auth or {'access_token': 'TOK', 'realm': 'cn', 'uid': 'u1'}
    with mock.patch.object(config, 'http_client',
                           lambda *a, **kw: _Client(routes, calls)):
        result = asyncio.run(tencent.fetch_credits(auth))
    return result, calls


class ResourceSummaryTest(unittest.TestCase):
    def test_summary_balance_and_headers(self) -> None:
        payload = {'code': 0, 'data': {'Packages': [
            {'PackageCode': 'plan-x', 'CycleTotalCapacity': '100',
             'CycleUsedCapacity': '20.12345678',
             'CycleRemainCapacity': '79.87654322', 'CapacityUnit': 'credits'},
            {'PackageCode': 'other', 'CycleTotalCapacity': '5',
             'CycleUsedCapacity': '2.87654322',
             'CycleRemainCapacity': '2.12345678', 'CapacityUnit': 'credit'},
            {'PackageCode': 'slice-points',
             'SlicePeriodUsageDetails': [
                 {'CapacityUnit': 'point', 'CycleRemainCapacity': 8000}]},
            {'PackageCode': 'points', 'CycleRemainCapacity': 8000,
             'CapacityUnit': 'point'},
        ]}}
        (ok, credits, msg, expiries), calls = _run(
            {'/billing/meter/get-user-resource-summary': _Resp(payload)})
        self.assertTrue(ok, msg)
        self.assertEqual(credits, 82)
        self.assertEqual(expiries, [])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['url'],
                         'https://www.codebuddy.cn/billing/meter/get-user-resource-summary')
        self.assertEqual(calls[0]['json'], {})
        self.assertEqual(calls[0]['headers'].get('Accept-Language'), 'zh')
        self.assertNotIn('/v2/', calls[0]['url'])

    def test_global_uses_en_and_global_base(self) -> None:
        payload = {'code': 0, 'data': {'Packages': [
            {'PackageCode': PAID, 'CycleRemainCapacity': 10}]}}
        (ok, credits, _, _), calls = _run(
            {'/billing/meter/get-user-resource-summary': _Resp(payload)},
            {'access_token': 'TOK', 'realm': 'global',
             'domain': 'www.workbuddy.ai', 'uid': 'u1'})
        self.assertTrue(ok)
        self.assertEqual(credits, 10)
        self.assertEqual(calls[0]['url'],
                         'https://www.workbuddy.ai/billing/meter/get-user-resource-summary')
        self.assertEqual(calls[0]['headers'].get('Accept-Language'), 'en')

    def test_detail_batches_only_use_matching_totals(self) -> None:
        now = int(time.time())
        summary = {'code': 0, 'data': {'Packages': [
            {'PackageCode': PAID, 'CycleRemainCapacity': 80},
            {'PackageCode': FREE, 'CycleRemainCapacity': 25},
            {'PackageCode': 'future-product', 'CycleRemainCapacity': 5,
             'CycleEndTime': (now + 3600) * 1000},
        ]}}
        paid = {'code': 0, 'data': {'Response': {'Data': {'Accounts': [
            {'PackageCode': PAID, 'CycleCapacityRemainPrecise': '30',
             'DeductionEndTime': (now + 2 * 3600) * 1000},
            {'PackageCode': PAID, 'CycleCapacityRemainPrecise': '50',
             'ExpiredTime': now + 48 * 3600},
            {'PackageCode': 'unrelated', 'CapacityRemain': 500},
        ]}}}}
        free = {'code': 0, 'data': {'data': {'accounts': [
            {'packageCode': FREE,
             'SlicePeriodUsageDetails': [
                 {'SlicePeriodCapacityRemainPrecise': '25'}],
             'expiredTime': now + 3600},
        ]}}}
        (ok, credits, msg, expiries), calls = _run({
            '/billing/meter/get-user-resource-summary': _Resp(summary),
            '/billing/meter/get-user-resource-paid-packages': _Resp(paid),
            '/billing/meter/get-user-resource-free-packages': _Resp(free),
        })
        self.assertTrue(ok, msg)
        self.assertEqual(credits, 110, '明细批次不能重复加进余额')
        self.assertEqual([e['amount'] for e in expiries], [5, 25, 30, 50])
        self.assertTrue(all(c['headers'].get('Accept-Language') == 'zh'
                            for c in calls))
        paid_body = next(c['json'] for c in calls
                         if 'paid-packages' in c['url'])
        self.assertTrue(paid_body['NeedRenewInfo'])
        self.assertEqual(paid_body['PackageCodes'], [PAID])
        self.assertEqual(paid_body['PageSize'], 200)
        free_body = next(c['json'] for c in calls
                         if 'free-packages' in c['url'])
        self.assertTrue(free_body['SlicePeriodStartTime'].endswith(' 00:00:00'))
        self.assertTrue(free_body['SlicePeriodEndTime'].endswith(' 23:59:59'))
        self.assertEqual(free_body['PackageCodes'], [FREE])

    def test_detail_mismatch_or_failure_keeps_summary_balance(self) -> None:
        now = int(time.time())
        summary = {'code': 0, 'data': {'Packages': [
            {'PackageCode': PAID, 'CycleRemainCapacity': 80},
            {'PackageCode': FREE, 'CycleRemainCapacity': 25},
        ]}}
        paid = {'code': 0, 'data': {'Response': {'Data': {'Accounts': [
            {'PackageCode': PAID, 'CycleCapacityRemainPrecise': '81',
             'DeductionEndTime': now + 3600},
        ]}}}}
        free = _Resp({'code': 500, 'msg': 'boom'}, status=500)
        (ok, credits, msg, expiries), _ = _run({
            '/billing/meter/get-user-resource-summary': _Resp(summary),
            '/billing/meter/get-user-resource-paid-packages': _Resp(paid),
            '/billing/meter/get-user-resource-free-packages': free,
        })
        self.assertTrue(ok, msg)
        self.assertEqual(credits, 105)
        self.assertEqual(expiries, [])

    def test_legacy_accounts_envelope_on_summary_path(self) -> None:
        now = int(time.time())
        stamp = datetime.fromtimestamp(now + 86400, _CN).strftime('%Y-%m-%d %H:%M:%S')
        payload = {'code': 0, 'data': {'Response': {'Data': {'Accounts': [
            {'CycleCapacitySize': 100, 'CycleCapacityRemain': 40,
             'CycleEndTime': stamp, 'CapacityUnit': 'credits'},
            {'CycleCapacitySize': 15000, 'CycleCapacityRemain': 15000,
             'CapacityUnit': 'point'},
        ]}}}}
        (ok, credits, msg, expiries), calls = _run(
            {'/billing/meter/get-user-resource-summary': _Resp(payload)})
        self.assertTrue(ok, msg)
        self.assertEqual(credits, 40)
        self.assertEqual(len(expiries), 1)
        self.assertEqual(expiries[0]['amount'], 40)
        self.assertEqual(len(calls), 1)

    def test_unrecognised_summary_shape_fails(self) -> None:
        (ok, credits, msg, expiries), _ = _run(
            {'/billing/meter/get-user-resource-summary': _Resp(
                {'code': 0, 'data': {}})})
        self.assertFalse(ok)
        self.assertIsNone(credits)
        self.assertEqual(expiries, [])

    def test_conflicting_units_fail(self) -> None:
        payload = {'code': 0, 'data': {'Packages': [
            {'PackageCode': PAID, 'CycleRemainCapacity': 40,
             'CapacityUnit': 'credit', 'OriginUnit': 'point'}]}}
        (ok, _, _, _), _ = _run(
            {'/billing/meter/get-user-resource-summary': _Resp(payload)})
        self.assertFalse(ok)

    def test_frozen_capacity_is_deducted(self) -> None:
        """冻结额度还没算进已用时，可用余额要减掉它（上游 availableCycleCredits）。"""
        payload = {'code': 0, 'data': {'Packages': [
            {'PackageCode': PAID, 'CycleTotalCapacity': '100',
             'CycleUsedCapacity': '20', 'CycleRemainCapacity': '80',
             'CycleFrozenCapacity': '5', 'CapacityUnit': 'credits'}]}}
        (ok, credits, msg, _), _ = _run(
            {'/billing/meter/get-user-resource-summary': _Resp(payload)})
        self.assertTrue(ok, msg)
        self.assertEqual(credits, 75)

    def test_inconsistent_capacity_fails(self) -> None:
        """剩余大于「总量 - 已用」→ 余额对不上，如实失败而不是猜一个数。"""
        payload = {'code': 0, 'data': {'Packages': [
            {'PackageCode': PAID, 'CycleTotalCapacity': '100',
             'CycleUsedCapacity': '20', 'CycleRemainCapacity': '90',
             'CapacityUnit': 'credits'}]}}
        (ok, _, _, _), _ = _run(
            {'/billing/meter/get-user-resource-summary': _Resp(payload)})
        self.assertFalse(ok)

    def test_foreign_package_owner_fails(self) -> None:
        """账单回显的归属不是本账号 → 拒绝用它算余额（防串号）。"""
        payload = {'code': 0, 'data': {'Packages': [
            {'PackageCode': PAID, 'CycleRemainCapacity': 40,
             'UserId': 'somebody-else', 'CapacityUnit': 'credits'}]}}
        (ok, _, _, _), _ = _run(
            {'/billing/meter/get-user-resource-summary': _Resp(payload)})
        self.assertFalse(ok)

    def test_own_package_owner_is_accepted(self) -> None:
        """归属字段与本账号一致时正常计入。"""
        payload = {'code': 0, 'data': {'Packages': [
            {'PackageCode': PAID, 'CycleRemainCapacity': 40,
             'UserId': 'u1', 'CapacityUnit': 'credits'}]}}
        (ok, credits, msg, _), _ = _run(
            {'/billing/meter/get-user-resource-summary': _Resp(payload)})
        self.assertTrue(ok, msg)
        self.assertEqual(credits, 40)

    def test_duplicate_package_code_fails(self) -> None:
        """同一个商品编号出现两次 → 结构不可信，如实失败。"""
        payload = {'code': 0, 'data': {'Packages': [
            {'PackageCode': PAID, 'CycleRemainCapacity': 40},
            {'PackageCode': PAID.lower(), 'CycleRemainCapacity': 40}]}}
        (ok, _, _, _), _ = _run(
            {'/billing/meter/get-user-resource-summary': _Resp(payload)})
        self.assertFalse(ok)

    def test_string_decimals_are_accepted(self) -> None:
        """*Precise 字段是字符串小数，要能直接解析。"""
        payload = {'code': 0, 'data': {'Packages': [
            {'PackageCode': PAID, 'CycleCapacitySizePrecise': '100',
             'CycleCapacityUsedPrecise': '20.5',
             'CycleCapacityRemainPrecise': '79.5',
             'CapacityUnit': 'credits'}]}}
        (ok, credits, msg, _), _ = _run(
            {'/billing/meter/get-user-resource-summary': _Resp(payload)})
        self.assertTrue(ok, msg)
        self.assertEqual(credits, 79.5)


class ResourceExpiryParseTest(unittest.TestCase):
    def test_accepts_seconds_millis_iso_and_wallclock(self) -> None:
        at = int(datetime(2026, 12, 31, 23, 59, 59, tzinfo=_CN).timestamp())
        for raw in (at, str(at), at * 1000, str(at * 1000),
                    '2026-12-31T23:59:59+08:00',
                    '2026-12-31 23:59:59'):
            with self.subTest(raw=raw):
                self.assertEqual(tencent._resource_expiry_value(raw), at)
        self.assertEqual(
            tencent._resource_expiry_value('2026-12-31'),
            int(datetime(2026, 12, 31, tzinfo=_CN).timestamp()))

    def test_invalid_values_are_none(self) -> None:
        for raw in (None, '', 'abc', 0, -1, True, '0000-00-00 00:00:00'):
            with self.subTest(raw=raw):
                self.assertIsNone(tencent._resource_expiry_value(raw))


if __name__ == '__main__':
    unittest.main()
