"""活跃账号周期轮换调度器（issue #612 的合理部分）。

覆盖：
  1. 配置默认关闭、非法值拒绝；
  2. 未启用或未开固定接单人数时不开工；
  3. 周期到达整批轮换：未参与过优先（按添加时间），其次按最后参与时间；
  4. 活跃账号系统禁用 / 未到期 6004 限流时不等周期直接替换；
  5. 候选不足时部分替换并记录补位重试时间；
  6. 候选实时积分判活门槛；
  7. 替换直接写上游固定名单，不修改 manual_disabled。
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server.services import activerotation as rot  # noqa: E402


class _Store:
    def __init__(self) -> None:
        self.store: dict = {}

    def get_setting(self, key: str, default=None):
        return self.store.get(key, default)

    def set_setting(self, key: str, value) -> None:
        self.store[key] = value


def _patch_db(store: _Store):
    return mock.patch.multiple(rot.db, get_setting=store.get_setting,
                               set_setting=store.set_setting)


def _account(uid: str, realm: str = 'cn'):
    return {'account': {'uid': uid}, 'auth': {'realm': realm, 'domain': 'www.codebuddy.cn' if realm == 'cn' else 'www.workbuddy.ai'}}


def _row(uid: str, realm: str = 'cn', **extra) -> dict:
    return {'uid': uid, 'realm': realm, **extra}


class PlanConfigTest(unittest.TestCase):
    def test_defaults_off(self) -> None:
        store = _Store()
        with _patch_db(store):
            plan = rot.get_plan()
        self.assertFalse(plan['enabled'])
        self.assertEqual(plan['interval_days'], 2)
        self.assertEqual(plan['threshold'], 100)
        self.assertEqual(plan['retry_minutes'], 15)

    def test_validation(self) -> None:
        store = _Store()
        with _patch_db(store):
            with self.assertRaises(ValueError):
                rot.save_plan({'enabled': 'yes'})
            with self.assertRaises(ValueError):
                rot.save_plan({'interval_days': 4})
            with self.assertRaises(ValueError):
                rot.save_plan({'threshold': -1})
            plan = rot.save_plan({'enabled': True, 'interval_days': 7,
                                  'threshold': 0, 'retry_minutes': 5})
        self.assertEqual(plan, {'enabled': True, 'interval_days': 7,
                                'threshold': 0, 'retry_minutes': 5})


class UpstreamConfigValidationTest(unittest.TestCase):
    def test_active_account_limit_and_single_account(self) -> None:
        from server.services import wb2api
        self.assertEqual(wb2api._sanitize_section('pool', {'active_account_limit': 0}),
                         {'active_account_limit': 0})
        self.assertEqual(wb2api._sanitize_section('pool', {'active_account_limit': 2}),
                         {'active_account_limit': 2})
        for bad in (-1, 101, True, 1.5, '2', None):
            with self.assertRaises(ValueError):
                wb2api._sanitize_section('pool', {'active_account_limit': bad})
        self.assertIs(wb2api._sanitize_section('pool', {'single_account': True})['single_account'], True)
        with self.assertRaises(ValueError):
            wb2api._sanitize_section('pool', {'single_account': 'true'})


class RotationTest(unittest.IsolatedAsyncioTestCase):
    def _setup(self, *, limit=2, rows=None, roster=None, files=None, plan=None,
               state=None, credits_ok=True, credits_value=500):
        self.store = _Store()
        self.store.store['active_rotation'] = plan or {
            'enabled': True, 'interval_days': 2, 'threshold': 100, 'retry_minutes': 15}
        if state:
            self.store.store['active_rotation_state'] = state
        self.group = {'id': 1, 'name': 'G', 'auth_dir': str(Path('/tmp/unused')), 'base_url': 'http://up'}
        self.rows = rows or [
            _row('a', manual_disabled=False), _row('b', manual_disabled=True),
            _row('c', manual_disabled=True), _row('d', manual_disabled=True),
        ]
        self.roster = roster if roster is not None else ['a', 'b']
        self.files = files or [
            ('a', 10), ('b', 20), ('c', 30), ('d', 40),
        ]
        self.set_calls = []
        self.manual_calls = []
        self.credits = {}

    async def _run(self, now: float, *, credits_ok=True, credits_value=500):
        async def fake_get_status(**kw):
            return {'connected': True, 'accounts': self.rows,
                    'active_accounts': {'limit': 2, 'cn': len(self.roster), 'global': 0}}

        async def fake_get_active(realm, **kw):
            if realm == 'global':
                return True, [], 'ok', {}
            return True, list(self.roster), 'ok', {}

        async def fake_set_active(realm, uids, **kw):
            self.set_calls.append(list(uids))
            self.roster = list(uids)
            return True, '', 'ok'

        async def fake_set_manual(uid, disabled, reason='', **kw):
            self.manual_calls.append((uid, disabled))
            return True, '', 'ok'

        async def fake_credits(acct, **kw):
            uid = acct['uid']
            val = self.credits.get(uid, (credits_ok, credits_value))
            if isinstance(val, tuple):
                return val[0], val[1], '', False, None, []
            return val, credits_value, '', False, None, []

        def fake_read(name, base_dir=None):
            return _account(name)

        def fake_files(base_dir):
            return [{'uid': uid, 'name': uid, 'added': added, 'realm': 'cn',
                     'dir': base_dir} for uid, added in self.files]

        with _patch_db(self.store), \
                mock.patch.object(rot.upstreamsvc, 'list_upstreams', return_value=[self.group]), \
                mock.patch.object(rot.upstreamsvc, 'forward_api_key', return_value='k'), \
                mock.patch.object(rot.wb2api, 'get_status', side_effect=fake_get_status), \
                mock.patch.object(rot.wb2api, 'get_active_members', side_effect=fake_get_active), \
                mock.patch.object(rot.wb2api, 'set_active_members', side_effect=fake_set_active), \
                mock.patch.object(rot.wb2api, 'set_manual_disabled', side_effect=fake_set_manual), \
                mock.patch.object(rot.wb2api, 'read_account_file', side_effect=fake_read), \
                mock.patch.object(rot.wb2api, 'account_auth_dict', side_effect=lambda raw, d=None: raw['account']), \
                mock.patch.object(rot.wb2api, 'realm_of', return_value='cn'), \
                mock.patch.object(rot.creditsvc, 'get_credits', side_effect=fake_credits), \
                mock.patch.object(rot, '_group_dir', return_value=Path('.')), \
                mock.patch.object(rot, '_account_files', side_effect=fake_files):
            with mock.patch.object(Path, 'is_dir', return_value=True):
                return await rot.run_once(now=now)

    async def test_disabled_does_nothing(self) -> None:
        self._setup(plan={'enabled': False, 'interval_days': 2, 'threshold': 100, 'retry_minutes': 15})
        out = await self._run(time.time())
        self.assertEqual(out['replaced'], 0)
        self.assertEqual(self.set_calls, [])

    async def test_cycle_rotation_prefers_never_used_oldest_added(self) -> None:
        self._setup(rows=[_row('a'), _row('b'), _row('c'), _row('d')])
        out = await self._run(now=100000.0)
        self.assertEqual(out['replaced'], 2)
        # 从未参与过：c(30) 早于 d(40)，按添加时间从早到晚；a/b 是当前名单不参与
        self.assertEqual(self.set_calls, [['c', 'd']])
        st = self.store.store['active_rotation_state']['1:cn']
        self.assertEqual(st['last_rotation'], 100000.0)
        self.assertIn('c', st['participated'])
        self.assertIn('d', st['participated'])
        self.assertEqual(self.manual_calls, [])

    async def test_cycle_rotation_uses_least_recent_participants(self) -> None:
        self._setup(rows=[_row('a'), _row('b'), _row('c'), _row('d')],
                    files=[('a', 1), ('b', 2), ('c', 3), ('d', 4)],
                    state={'1:cn': {'last_rotation': 1.0, 'participated': {'a': 10, 'b': 20, 'c': 5, 'd': 30}}})
        out = await self._run(now=200000.0)
        self.assertEqual(out['replaced'], 2)
        # 都参与过：先在非名单候选里按最后参与时间从旧到新 → c(5)、d(30)
        self.assertEqual(self.set_calls, [['c', 'd']])

    async def test_not_due_keeps_roster(self) -> None:
        self._setup(rows=[_row('a'), _row('b'), _row('c'), _row('d')],
                    state={'1:cn': {'last_rotation': 100000.0, 'participated': {'a': 1, 'b': 2}}})
        out = await self._run(now=100000.0 + 3600)
        self.assertEqual(out['replaced'], 0)
        self.assertEqual(self.set_calls, [])

    async def test_bad_active_replaced_before_cycle(self) -> None:
        self._setup(rows=[_row('a', disabled=True), _row('b'), _row('c'), _row('d')],
                    state={'1:cn': {'last_rotation': 100000.0, 'participated': {'a': 1, 'b': 2}}})
        out = await self._run(now=100000.0 + 3600)
        self.assertEqual(out['replaced'], 1)
        # 只替换坏的 a，保留好的 b；候选从没参与过的 c 开始
        self.assertEqual(self.set_calls, [['b', 'c']])

    async def test_active_6004_model_limit_replaced(self) -> None:
        future = time.time() + 3600
        self._setup(rows=[_row('a', rate_limited_models=[{'model': 'm', 'reason': '6004 model rate limit', 'until': future}]),
                          _row('b'), _row('c'), _row('d')],
                    state={'1:cn': {'last_rotation': time.time(), 'participated': {'a': 1, 'b': 2}}})
        out = await self._run(now=time.time() + 60)
        self.assertEqual(out['replaced'], 1)
        self.assertEqual(self.set_calls, [['b', 'c']])

    async def test_insufficient_candidates_partial_and_retry_later(self) -> None:
        # 只有 c 可换（d 手动停用），周期到点需要 2 个 → 先换 1 个并记录重试
        self._setup(rows=[_row('a'), _row('b'), _row('c'), _row('d', manual_disabled=True)])
        out = await self._run(now=100000.0)
        self.assertEqual(out['replaced'], 1)
        self.assertEqual(self.set_calls, [['b', 'c']])  # 保留 b + 新 c
        st = self.store.store['active_rotation_state']['1:cn']
        self.assertEqual(st.get('last_rotation', 0), 0)  # 未整批完成，不算完成周期
        self.assertEqual(st['pending_old'], ['b'])
        self.assertGreater(st['retry_at'], 100000.0)
        # 未到重试时间不动作
        self.set_calls.clear()
        out = await self._run(now=100000.0 + 60)
        self.assertEqual(out['replaced'], 0)
        # 再放开 d 并到重试时间补位
        self.rows[3]['manual_disabled'] = False
        out = await self._run(now=100000.0 + 901)
        self.assertEqual(out['replaced'], 1)
        self.assertEqual(self.set_calls, [['c', 'd']])
        st = self.store.store['active_rotation_state']['1:cn']
        self.assertGreater(st['last_rotation'], 0)
        self.assertEqual(st['pending_old'], [])

    async def test_candidate_must_pass_credit_threshold(self) -> None:
        # c 积分 50 不达 100 被跳过；d 查分失败也跳过 → 无候选，不替换。
        self._setup(rows=[_row('a'), _row('b'), _row('c'), _row('d')])
        self.credits = {'c': (True, 50), 'd': (False, None)}
        out = await self._run(now=100000.0)
        self.assertEqual(out['replaced'], 0)
        self.assertEqual(self.set_calls, [])
        st = self.store.store['active_rotation_state']['1:cn']
        self.assertGreater(st['retry_at'], 100000.0)
        # 把 c 积分补到 150 后重试补位成功。
        self.credits = {'c': (True, 150), 'd': (False, None)}
        out = await self._run(now=100000.0 + 901)
        self.assertEqual(out['replaced'], 1)
        self.assertEqual(self.set_calls, [['b', 'c']])

    async def test_skip_when_active_limit_off(self) -> None:
        self._setup(rows=[_row('a'), _row('b'), _row('c'), _row('d')])
        with _patch_db(self.store), \
                mock.patch.object(rot.upstreamsvc, 'list_upstreams', return_value=[self.group]), \
                mock.patch.object(rot.upstreamsvc, 'forward_api_key', return_value='k'), \
                mock.patch.object(rot.wb2api, 'get_status', new=mock.AsyncMock(
                    return_value={'connected': True, 'accounts': self.rows,
                                  'active_accounts': {'limit': 0, 'cn': 0, 'global': 0}})), \
                mock.patch.object(rot.wb2api, 'set_active_members', new=mock.AsyncMock()) as setter, \
                mock.patch.object(rot, '_group_dir', return_value=Path('.')):
            with mock.patch.object(Path, 'is_dir', return_value=True):
                out = await rot.run_once(now=100000.0)
        self.assertEqual(out['replaced'], 0)
        setter.assert_not_awaited()