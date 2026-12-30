"""账号积分耗尽冷却与签到解锁的回归测试。

钉住两条链路：

  · 积分耗尽（402 / 额度类错误码）写 `coolingReason` 时追加统一标记，
    签到确实到账后只清除这种冷却，手动冻结 / 风控 / 其它冷却绝不动；
  · 签到「是否真的到账」的判定：兼容 Discovery 首次领取只回 0 积分，排除
    今日已签到、处理中、`claimed_amount<=0`、任务面板本轮 0 积分等场景；
  · 路由层的手动签到 / 批量签到 / `run_task` 都接上了解锁，且 Dumate 的
    只读 `sync`（`action == 'sync'`）不会误解锁。
"""
from __future__ import annotations

import asyncio
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server.platforms import creditcooling  # noqa: E402
from server.platforms import platformbreaker  # noqa: E402
from server.platforms.base import PlatformError  # noqa: E402
from server.routers import platforms as platforms_router  # noqa: E402


class QuotaFailureClassifyTest(unittest.TestCase):
    def test_402_and_quota_codes_are_quota_failures(self) -> None:
        self.assertTrue(creditcooling.is_quota_failure(
            PlatformError('余额不足', status=402, code='payment_required')))
        for code in ('quota_exceeded', 'credits_exhausted',
                     'insufficient_credits', 'model_quota_exhausted'):
            with self.subTest(code=code):
                self.assertTrue(creditcooling.is_quota_failure(
                    PlatformError('x', status=429, code=code)))

    def test_non_quota_codes_are_excluded(self) -> None:
        for code in ('rate_limited', 'model_rate_limited',
                     'permission_denied', 'risk_control'):
            with self.subTest(code=code):
                self.assertFalse(creditcooling.is_quota_failure(
                    PlatformError('x', status=429, code=code)))

    def test_reason_keeps_original_text_and_is_idempotent(self) -> None:
        reason = creditcooling.quota_cooling_reason('chat 402')
        self.assertIn('402', reason)
        self.assertTrue(reason.endswith(creditcooling.QUOTA_COOLING_MARK))
        self.assertEqual(creditcooling.quota_cooling_reason(reason), reason)
        self.assertTrue(creditcooling.is_quota_cooling(reason))
        self.assertFalse(creditcooling.is_quota_cooling('chat 402'))
        self.assertFalse(creditcooling.is_quota_cooling('手动冻结'))


class CheckinCreditArrivedTest(unittest.TestCase):
    def test_discovery_first_claim_with_zero_amount_counts(self) -> None:
        self.assertTrue(creditcooling.checkin_credit_arrived({
            'ok': True, 'checked_in': True, 'already': False,
            'earned_credit': 0, 'reward': 0,
            'message': '已领取本月免费墨点',
        }))

    def test_positive_amount_counts(self) -> None:
        self.assertTrue(creditcooling.checkin_credit_arrived({
            'ok': True, 'checked_in': True, 'already': False,
            'earned_credit': 100, 'message': '签到成功',
        }))

    def test_already_checked_in_does_not_count(self) -> None:
        self.assertFalse(creditcooling.checkin_credit_arrived({
            'ok': True, 'checked_in': True, 'already': True,
            'earned_credit': 100, 'message': '今日已签到',
        }))

    def test_autoclaw_processing_does_not_count(self) -> None:
        self.assertFalse(creditcooling.checkin_credit_arrived({
            'ok': True, 'checked_in': True, 'already': False,
            'earned_credit': 0, 'reward': 0,
            'message': '签到正在处理，稍后到账',
        }))

    def test_unconfirmed_result_does_not_count(self) -> None:
        self.assertFalse(creditcooling.checkin_credit_arrived({
            'ok': True, 'checked_in': False, 'already': False,
            'earned_credit': 0, 'message': '签到结果未确认',
        }))

    def test_zero_claimed_amount_does_not_count(self) -> None:
        self.assertFalse(creditcooling.checkin_credit_arrived({
            'ok': True, 'checked_in': True, 'already': False,
            'claimed_amount': 0, 'earned_credit': 0,
            'message': '签到成功',
        }))

    def test_nested_panel_uses_earned_this_run_not_history(self) -> None:
        self.assertFalse(creditcooling.checkin_credit_arrived({
            'ok': True, 'action': 'checkin',
            'checkin': {
                'ok': True, 'already': False, 'checked_in': True,
                'earned_credit': 500, 'earned_this_run': 0,
                'message': '签到成功',
            },
        }))
        self.assertTrue(creditcooling.checkin_credit_arrived({
            'ok': True, 'action': 'checkin',
            'checkin': {
                'ok': True, 'already': False,
                'earned_credit': 500, 'earned_this_run': 30,
                'message': '签到成功',
            },
        }))

    def test_nested_failed_outer_or_inner_does_not_count(self) -> None:
        self.assertFalse(creditcooling.checkin_credit_arrived({
            'ok': False,
            'checkin': {'ok': True, 'already': False, 'earned_credit': 50},
        }))
        self.assertFalse(creditcooling.checkin_credit_arrived({
            'ok': True,
            'checkin': {'ok': False, 'already': False, 'earned_credit': 50},
        }))


class _CoolingAdapter:
    name = 'fake'
    label = 'Fake'
    supports_tasks = lambda self: True  # noqa: E731

    def __init__(self, accounts: list[dict], result: dict | None = None,
                 task_result: dict | None = None) -> None:
        self.accounts = [dict(a) for a in accounts]
        self.result = result or {}
        self.task_result = task_result or {}
        self.cleared: list[str] = []

    def list_accounts(self) -> list[dict]:
        return [dict(a) for a in self.accounts]

    def clear_account_cooling(self, account_id: str) -> dict:
        self.cleared.append(str(account_id))
        for account in self.accounts:
            if str(account.get('uid')) == str(account_id):
                for key in ('cooling', 'cooling_until', 'coolingUntil',
                            'cooling_reason', 'coolingReason'):
                    account.pop(key, None)
        return {'uid': str(account_id)}

    async def checkin(self, account_id: str) -> dict:
        return self.result

    async def run_task(self, account_id: str, action: str, **params) -> dict:
        return self.task_result


def _quota_account(uid: str = 'u1', reason: str = 'chat 402') -> dict:
    return {
        'uid': uid,
        'cooling': True,
        'cooling_until': 9_999_999_999,
        'cooling_reason': creditcooling.quota_cooling_reason(reason),
    }


_ARRIVED = {'ok': True, 'checked_in': True, 'already': False,
            'earned_credit': 100, 'message': '签到成功'}


class ClearCreditCoolingHelperTest(unittest.TestCase):
    def test_clears_only_quota_cooling(self) -> None:
        adapter = _CoolingAdapter([_quota_account()])
        self.assertTrue(creditcooling.clear_credit_cooling(adapter, 'u1'))
        self.assertEqual(adapter.cleared, ['u1'])
        self.assertFalse(adapter.list_accounts()[0].get('cooling'))

    def test_keeps_manual_or_risk_cooling(self) -> None:
        adapter = _CoolingAdapter([
            {'uid': 'u1', 'cooling': True,
             'cooling_until': 9_999_999_999,
             'cooling_reason': '手动冻结'},
            {'uid': 'u2', 'cooling': True,
             'cooling_until': 9_999_999_999,
             'cooling_reason': 'risk control 4015'},
        ])
        self.assertFalse(creditcooling.clear_credit_cooling(adapter, 'u1'))
        self.assertFalse(creditcooling.clear_credit_cooling(adapter, 'u2'))
        self.assertEqual(adapter.cleared, [])

    def test_unsupported_adapter_is_safe(self) -> None:
        class _NoCapability:
            def list_accounts(self) -> list[dict]:
                return [_quota_account()]

        self.assertFalse(creditcooling.clear_credit_cooling(
            _NoCapability(), 'u1'))

    def test_clear_failure_is_swallowed(self) -> None:
        class _Broken(_CoolingAdapter):
            def clear_account_cooling(self, account_id: str) -> dict:
                raise PlatformError('nope', status=500, code='boom')

        adapter = _Broken([_quota_account()])
        self.assertFalse(creditcooling.clear_credit_cooling(adapter, 'u1'))

    def test_maybe_clear_requires_arrived_result(self) -> None:
        adapter = _CoolingAdapter([_quota_account()])
        self.assertFalse(creditcooling.maybe_clear_credit_cooling(
            adapter, 'u1', {'ok': True, 'checked_in': True,
                            'already': True, 'earned_credit': 0}))
        self.assertEqual(adapter.cleared, [])
        self.assertTrue(creditcooling.maybe_clear_credit_cooling(
            adapter, 'u1', _ARRIVED))
        self.assertEqual(adapter.cleared, ['u1'])


class CheckinClearsPlatformBreakerTest(unittest.TestCase):
    """签到到账要同时解除平台熔断，而不只是账号级冷却。"""

    def setUp(self) -> None:
        platformbreaker.reset()

    def tearDown(self) -> None:
        platformbreaker.reset()

    def test_arrived_checkin_clears_platform_mark(self) -> None:
        adapter = _CoolingAdapter([_quota_account()])
        platformbreaker.mark('fake', '', time.time() + 600, reason='quota')
        self.assertIsNotNone(platformbreaker.blocked('fake'))
        self.assertTrue(creditcooling.maybe_clear_credit_cooling(
            adapter, 'u1', _ARRIVED))
        self.assertIsNone(platformbreaker.blocked('fake'),
                          '积分到账后平台熔断必须解除')

    def test_not_arrived_keeps_platform_mark(self) -> None:
        adapter = _CoolingAdapter([{'uid': 'u1'}])
        platformbreaker.mark('fake', '', time.time() + 600, reason='quota')
        self.assertFalse(creditcooling.maybe_clear_credit_cooling(
            adapter, 'u1', {'ok': True, 'already': True, 'earned_credit': 0}))
        self.assertIsNotNone(platformbreaker.blocked('fake'),
                             '今日已签到不等于到账，不能解熔断')


class CheckinRoutesUnlockTest(unittest.TestCase):
    def _manual(self, adapter: _CoolingAdapter, account_id: str = 'u1') -> dict:
        with mock.patch.object(platforms_router, '_adapter',
                               return_value=adapter), \
                mock.patch.object(platforms_router, '_log_platform_checkin'):
            return asyncio.run(platforms_router.checkin(
                adapter.name, account_id, user={'role': 'admin'}))

    def _all(self, adapter: _CoolingAdapter) -> dict:
        pace = {'checkin_concurrency': 2, 'checkin_delay_min': 0,
                'checkin_delay_max': 0}
        with mock.patch.object(platforms_router, '_adapter',
                               return_value=adapter), \
                mock.patch.object(platforms_router, '_log_platform_checkin'), \
                mock.patch.object(platforms_router.checkinpacing, 'load',
                                  return_value=pace):
            return asyncio.run(platforms_router.checkin_all(
                adapter.name, user={'role': 'admin'}))

    def _task(self, adapter: _CoolingAdapter, action: str) -> dict:
        with mock.patch.object(platforms_router, '_adapter',
                               return_value=adapter), \
                mock.patch.object(platforms_router.security, 'audit'):
            return asyncio.run(platforms_router.run_task(
                adapter.name, 'u1', action, body={},
                user={'role': 'admin'}))

    def test_manual_checkin_unlocks_quota_cooling(self) -> None:
        adapter = _CoolingAdapter([_quota_account()], result=_ARRIVED)
        self._manual(adapter)
        self.assertEqual(adapter.cleared, ['u1'])
        self.assertFalse(adapter.list_accounts()[0].get('cooling'))

    def test_manual_checkin_already_does_not_unlock(self) -> None:
        adapter = _CoolingAdapter(
            [_quota_account()],
            result={'ok': True, 'checked_in': True, 'already': True,
                    'earned_credit': 0, 'message': '今日已签到'})
        self._manual(adapter)
        self.assertEqual(adapter.cleared, [])
        self.assertTrue(adapter.list_accounts()[0].get('cooling'))

    def test_manual_checkin_keeps_non_quota_cooling(self) -> None:
        adapter = _CoolingAdapter(
            [{'uid': 'u1', 'cooling': True,
              'cooling_until': 9_999_999_999,
              'cooling_reason': 'risk control 4015'}],
            result=_ARRIVED)
        self._manual(adapter)
        self.assertEqual(adapter.cleared, [])

    def test_checkin_all_unlocks_only_quota_cooling(self) -> None:
        adapter = _CoolingAdapter([
            _quota_account('u1'),
            {'uid': 'u2', 'cooling': True,
             'cooling_until': 9_999_999_999,
             'cooling_reason': '手动冻结'},
        ], result=_ARRIVED)
        out = self._all(adapter)
        self.assertEqual(out['ok'], 2)
        self.assertEqual(adapter.cleared, ['u1'])
        accounts = {a['uid']: a for a in adapter.list_accounts()}
        self.assertFalse(accounts['u1'].get('cooling'))
        self.assertTrue(accounts['u2'].get('cooling'))

    def test_run_task_checkin_unlocks(self) -> None:
        adapter = _CoolingAdapter(
            [_quota_account()],
            task_result={'ok': True, 'action': 'checkin',
                         'checkin': {'ok': True, 'already': False,
                                     'earned_credit': 50,
                                     'earned_this_run': 50,
                                     'message': '签到成功'}})
        self._task(adapter, 'checkin')
        self.assertEqual(adapter.cleared, ['u1'])

    def test_run_task_checkin_zero_earned_this_run_does_not_unlock(self) -> None:
        adapter = _CoolingAdapter(
            [_quota_account()],
            task_result={'ok': True, 'action': 'checkin',
                         'checkin': {'ok': True, 'already': False,
                                     'checked_in': True,
                                     'earned_credit': 500,
                                     'earned_this_run': 0,
                                     'message': '签到成功'}})
        self._task(adapter, 'checkin')
        self.assertEqual(adapter.cleared, [])

    def test_run_task_sync_dumate_readonly_does_not_unlock(self) -> None:
        adapter = _CoolingAdapter(
            [_quota_account()],
            task_result={'ok': True, 'action': 'sync',
                         'checkin': {'ok': True, 'already': False,
                                     'earned_credit': 500,
                                     'earned_this_run': 500,
                                     'message': '签到成功'}})
        self._task(adapter, 'sync')
        self.assertEqual(adapter.cleared, [])

    def test_run_task_sync_that_really_checkins_unlocks(self) -> None:
        adapter = _CoolingAdapter(
            [_quota_account()],
            task_result={'ok': True, 'action': 'checkin',
                         'checkin': {'ok': True, 'already': False,
                                     'earned_credit': 20,
                                     'earned_this_run': 20,
                                     'message': '签到成功'}})
        self._task(adapter, 'sync')
        self.assertEqual(adapter.cleared, ['u1'])


if __name__ == '__main__':
    unittest.main()
