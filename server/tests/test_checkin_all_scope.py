"""批量签到（`POST /api/accounts/checkin-all`）的统计口径。

## 钉住的问题

`total` / `succeeded` 只统计**本次真正发起并需要结果**的账号；跳过与已签到要
单独报出来，让界面能说清「另有 N 个账号不适用 / 今日已签到」。

2026-12-16 起国际版（workbuddy.ai）也有每日签到（官方桌面端抓包确认），
所以 global 与 cn 一样参与；不再按 realm 跳过。企业账号（没有个人成长体系）
与禁用 / 登录态失效的账号仍然跳过，不占分母、也不发无效请求。
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server import config  # noqa: E402

CN_UID = 'aaaa1111-0000-0000-0000-000000000001'
CN2_UID = 'aaaa1111-0000-0000-0000-000000000002'
GL_UID = 'bbbb2222-0000-0000-0000-000000000001'


def _acc(file: str, uid: str, nickname: str) -> dict:
    return {'file': file, 'uid': uid, 'nickname': nickname}


def _raw(uid: str, realm: str) -> dict:
    return {
        'auth': {
            'accessToken': 'AT',
            'domain': 'www.workbuddy.ai' if realm == 'global' else 'www.codebuddy.cn',
            'realm': realm,
        },
        'account': {'uid': uid, 'enterpriseId': ''},
        'device_token': 'dt',
    }


class CheckinAllScopeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig = (config.AUTH_DIR, config.DB_PATH, config.USERS_FILE)
        self._orig_checkin_delay = (config.CHECKIN_DELAY_MIN_SECONDS,
                                    config.CHECKIN_DELAY_MAX_SECONDS)
        config.CHECKIN_DELAY_MIN_SECONDS = config.CHECKIN_DELAY_MAX_SECONDS = 0
        root = Path(self._tmp.name)
        config.AUTH_DIR = root / 'auths'
        config.DB_PATH = root / 'm.db'
        config.USERS_FILE = root / 'users.json'

        from server import db
        db._conn = None
        db.connect()
        self._db = db

        from server import security
        security.save_users({'secret': 'S', 'users': [
            {'username': 'admin', 'role': 'admin', 'pwd_hash': security.make_hash('p')}],
            'api_keys': []})

        from fastapi.testclient import TestClient
        from server.main import app
        self.c = TestClient(app)
        self.assertEqual(
            self.c.post('/api/login',
                        json={'username': 'admin', 'password': 'p'}).status_code, 200)

    def tearDown(self) -> None:
        if self._db._conn is not None:
            self._db._conn.close()
        self._db._conn = None
        config.AUTH_DIR, config.DB_PATH, config.USERS_FILE = self._orig
        config.CHECKIN_DELAY_MIN_SECONDS, config.CHECKIN_DELAY_MAX_SECONDS = \
            self._orig_checkin_delay
        self._tmp.cleanup()

    def _run(self, accounts: list, realm_by_uid: dict,
             checkin_result: tuple = (0, 'ok')) -> dict:
        """跑一次批量签到，出站请求全部换成本地桩。"""
        from server.routers import accounts as accounts_router
        from server.services import realm, tencent, wb2api

        uid_by_file = {a['file']: a['uid'] for a in accounts}

        def _read(f: str, auth_dir=None) -> dict:
            uid = uid_by_file[f]
            return _raw(uid, realm_by_uid[uid])

        checkin = mock.AsyncMock(return_value=checkin_result)
        status = {'connected': False, 'accounts': []}
        # 逃生门（global.enabled）的默认值取决于运行环境的 config.json，
        # 显式打开才能确定性地走到「国际版」分支
        with mock.patch.object(realm, '_read_global_config',
                               return_value={'enabled': True, 'chat_base': '',
                                             'billing_base': ''}), \
             mock.patch.object(realm, 'invalidate'), \
             mock.patch.object(wb2api, 'list_auth_accounts', return_value=accounts), \
             mock.patch.object(wb2api, 'get_status',
                               mock.AsyncMock(return_value=status)), \
             mock.patch.object(wb2api, 'read_account_file', side_effect=_read), \
             mock.patch.object(tencent, 'checkin', checkin), \
             mock.patch.object(accounts_router, '_CHECKIN_RETRY_DELAYS', ()):
            r = self.c.post('/api/accounts/checkin-all')
        self.assertEqual(r.status_code, 200, r.text)
        out = r.json()
        out['__checkin_calls'] = checkin.call_count
        return out

    def test_global_account_included_from_denominator(self) -> None:
        """2 个国内 + 1 个国际 → 3/3 成功（国际版 2026-12-16 起也有签到）。"""
        accounts = [_acc('workbuddy-a.json', CN_UID, '甲'),
                    _acc('workbuddy-b.json', CN2_UID, '乙'),
                    _acc('workbuddy-g.json', GL_UID, '国际号')]
        out = self._run(accounts, {CN_UID: 'cn', CN2_UID: 'cn', GL_UID: 'global'})

        self.assertEqual(out['total'], 3, '分母应包含国际版账号')
        self.assertEqual(out['succeeded'], 3)
        self.assertEqual(out['skipped'], 0)
        self.assertEqual(out['__checkin_calls'], 3, '国际版也应发起签到请求')

    def test_global_result_has_no_skipped_flag(self) -> None:
        """逐条结果里国际版不再标 skipped，前端按正常账号展示。"""
        accounts = [_acc('workbuddy-a.json', CN_UID, '甲'),
                    _acc('workbuddy-g.json', GL_UID, '国际号')]
        out = self._run(accounts, {CN_UID: 'cn', GL_UID: 'global'})

        by_nick = {r['nickname']: r for r in out['results']}
        self.assertTrue(by_nick['甲']['ok'])
        self.assertTrue(by_nick['国际号']['ok'])
        self.assertFalse(by_nick['国际号'].get('skipped'))

    def test_all_global_reports_all_targets(self) -> None:
        """整池都是国际版 → 全部正常签到。"""
        accounts = [_acc('workbuddy-g.json', GL_UID, '国际号')]
        out = self._run(accounts, {GL_UID: 'global'})

        self.assertEqual(out['total'], 1)
        self.assertEqual(out['succeeded'], 1)
        self.assertEqual(out['skipped'], 0)

    def test_disabled_and_invalid_accounts_are_not_contacted(self) -> None:
        """已禁用 / 登录态失效 / 令牌过期的账号不应再被拿去打上游。"""
        accounts = [
            _acc('workbuddy-ok.json', GL_UID, '正常号'),
            dict(_acc('workbuddy-ban.json', CN_UID, '被限制号'),
                 disabled=True, invalid_reason='账号存在异常行为'),
            dict(_acc('workbuddy-dead.json', CN2_UID, '失效号'),
                 needs_relogin=True, invalid_reason='登录态失效（被上游作废），需重登'),
            dict(_acc('workbuddy-manual.json', CN_UID + '-x', '手停号'),
                 manual_disabled=True),
            dict(_acc('workbuddy-x.json.disabled', CN2_UID + '-y', '面板停用号'),
                 disabled_by_panel=True),
        ]
        realm_by = {GL_UID: 'global', CN_UID: 'cn', CN2_UID: 'cn',
                    CN_UID + '-x': 'cn', CN2_UID + '-y': 'cn'}
        out = self._run(accounts, realm_by)
        self.assertEqual(out['total'], 1)
        self.assertEqual(out['succeeded'], 1)
        self.assertEqual(out['inactive'], 4)
        self.assertEqual(out['skipped'], 0)
        self.assertEqual(out['__checkin_calls'], 1, '只有正常号可以发签到请求')
        rows = {r['nickname']: r for r in out['results']}
        for name in ('被限制号', '失效号', '手停号', '面板停用号'):
            self.assertTrue(rows[name]['inactive'])
            self.assertTrue(rows[name]['skipped'])
            self.assertEqual(rows[name]['code'], -2)

    def test_manual_batch_is_serial_with_random_gaps(self) -> None:
        """手动全部签到也必须有随机间隔，不能再并发秒签多个号。"""
        from server.services import taskpacing
        accounts = [_acc('workbuddy-a.json', CN_UID, '甲'),
                    _acc('workbuddy-b.json', CN2_UID, '乙'),
                    _acc('workbuddy-g.json', GL_UID, '丙')]
        config.CHECKIN_DELAY_MIN_SECONDS, config.CHECKIN_DELAY_MAX_SECONDS = 4, 9
        slept: list[float] = []

        async def fake_sleep(delay):
            slept.append(delay)

        with mock.patch.object(taskpacing.asyncio, 'sleep', side_effect=fake_sleep), \
             mock.patch.object(taskpacing.random, 'randint', return_value=7) as draw:
            out = self._run(accounts, {CN_UID: 'cn', CN2_UID: 'cn', GL_UID: 'global'})
        self.assertEqual(out['succeeded'], 3)
        self.assertEqual(slept, [7, 7], '3 个真实请求之间应有 2 个随机间隔')
        self.assertEqual([c.args for c in draw.call_args_list], [(4, 9), (4, 9)])

    def test_soft_reject_is_not_retried_automatically(self) -> None:
        """歧义的 10001 软拒绝只上报一次，不能再按 5s/15s 自动追打。"""
        from server.routers import accounts as accounts_router
        call = mock.AsyncMock(return_value=(-3, '签到失败，请稍后重试'))
        with mock.patch.object(accounts_router.tencent, 'checkin', call):
            code, msg = asyncio.run(accounts_router._checkin_with_retry({}, 'global'))
        self.assertEqual(code, -3)
        self.assertIn('稍后重试', msg)
        self.assertEqual(call.await_count, 1)

    def test_cn_only_unchanged(self) -> None:
        """全是国内版时口径不变（回归保护）。"""
        accounts = [_acc('workbuddy-a.json', CN_UID, '甲'),
                    _acc('workbuddy-b.json', CN2_UID, '乙')]
        out = self._run(accounts, {CN_UID: 'cn', CN2_UID: 'cn'})

        self.assertEqual(out['total'], 2)
        self.assertEqual(out['succeeded'], 2)
        self.assertEqual(out['skipped'], 0)

    def test_upstream_already_not_counted_as_new_checkin(self) -> None:
        """上游对重复签到回 10001 幂等拒绝：归 already，不能算进「本次成功」。"""
        accounts = [_acc('workbuddy-a.json', CN_UID, '甲')]
        out = self._run(accounts, {CN_UID: 'cn'}, checkin_result=(10001, '今日已签到'))

        self.assertEqual(out['total'], 0, '幂等拒绝不是本次新签，不该占分母')
        self.assertEqual(out['succeeded'], 0, '幂等拒绝被算成了新签到（面板会报 +积分）')
        self.assertEqual(out['already'], 1)
        self.assertTrue(out['results'][0]['already'])
        self.assertFalse(out['results'][0].get('pending') or False)

    def test_pending_flagged_but_not_succeeded(self) -> None:
        """上游瞬时拒绝（-3）：进 total 但不算成功，并单独标 pending 供重试/文案。"""
        accounts = [_acc('workbuddy-a.json', CN_UID, '甲')]
        out = self._run(accounts, {CN_UID: 'cn'},
                        checkin_result=(-3, '签到失败，请稍后重试'))

        self.assertEqual(out['total'], 1)
        self.assertEqual(out['succeeded'], 0)
        self.assertEqual(out['already'], 0)
        self.assertTrue(out['results'][0]['pending'],
                        '瞬时拒绝没有 pending 标记，界面只能把它报成失败')


if __name__ == '__main__':
    unittest.main()
