"""平台任务页的数据口径（平台 / 版本隔离）。

平台任务页要同时展示两类记录，且**互不混排**：

  · WorkBuddy 的上游采集行（`platform=''`）；
  · 平台账号的令牌续期行（`platform='trae'` 等）。

还要求分版本：Trae 国内版的续期记录不能出现在国际版视图里。这几条一旦接错，
界面看起来只是「少了几条 / 多了几条」，很难从页面上发现，所以在这里钉住。
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server import config, db  # noqa: E402
from server import upstreamsvc  # noqa: E402
from server.routers import accounts as accounts_router  # noqa: E402
from server.routers import platforms as platforms_router  # noqa: E402
from server.services import renew  # noqa: E402


def _ts() -> int:
    return int(time.time())


class PlatformTaskLogScopeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig = config.DB_PATH, config.AUTH_DIR
        config.DB_PATH = Path(self._tmp.name) / 'manager.db'
        config.AUTH_DIR = Path(self._tmp.name) / 'auths'
        config.AUTH_DIR.mkdir()
        db._conn = None
        db.connect()

    def tearDown(self) -> None:
        try:
            if db._conn is not None:
                db._conn.close()
        except Exception:  # noqa: BLE001
            pass
        db._conn = None
        config.DB_PATH, config.AUTH_DIR = self._orig
        self._tmp.cleanup()

    def _add(self, *, platform: str, realm: str, uid: str, key: str,
             credits: int = 0) -> None:
        db.add_task_logs([{
            'ts': _ts(),
            'uid': uid,
            'kind': 'keepalive',
            'level': 'credit' if credits else 'warn',
            'credits': credits,
            'message': f'renew {platform or "workbuddy"}',
            'platform': platform,
            'realm': realm,
            'dedup_key': key,
        }])

    def test_schema_has_platform_and_realm_columns(self) -> None:
        cols = {row['name'] for row in db.query('PRAGMA table_info(task_logs)')}
        self.assertIn('platform', cols)
        self.assertIn('realm', cols)
        migrations = {(table, column) for table, column, _ in db._MIGRATIONS}
        self.assertIn(('task_logs', 'platform'), migrations)
        self.assertIn(('task_logs', 'realm'), migrations)

    def test_list_count_and_stats_filter_by_platform_and_realm(self) -> None:
        self._add(platform='', realm='', uid='wb1', key='wb1')
        self._add(platform='trae', realm='cn', uid='t-cn', key='t-cn', credits=1)
        self._add(platform='trae', realm='global', uid='t-gl', key='t-gl', credits=1)
        self._add(platform='qoder', realm='cn', uid='q1', key='q1')

        # WorkBuddy 口径：只看 platform=''
        self.assertEqual(db.count_task_logs(platform=''), 1)
        self.assertEqual(db.task_log_stats(platform='')['total'], 1)

        # Trae 国内版：不能混进国际版 / WorkBuddy / Qoder
        self.assertEqual(db.count_task_logs(platform='trae', realm='cn'), 1)
        rows = db.list_task_logs(platform='trae', realm='cn')
        self.assertEqual([r['uid'] for r in rows], ['t-cn'])
        self.assertEqual(rows[0]['platform'], 'trae')
        self.assertEqual(rows[0]['realm'], 'cn')

    def test_route_without_platform_excludes_platform_rows(self) -> None:
        """WorkBuddy 任务页不带 platform，必须只看到 platform='' 的行。"""
        self._add(platform='', realm='', uid='wb1', key='wb1')
        self._add(platform='trae', realm='cn', uid='t-cn', key='t-cn', credits=1)
        with mock.patch.object(upstreamsvc, 'list_upstreams', return_value=[]):
            res = accounts_router.task_logs(user={'role': 'admin'})
        self.assertEqual(res['total'], 1)
        self.assertEqual([row['uid'] for row in res['logs']], ['wb1'])
        self.assertEqual(res['stats']['total'], 1)

    def test_route_with_platform_filters_platform_and_realm(self) -> None:
        self._add(platform='trae', realm='cn', uid='t-cn', key='t-cn', credits=1)
        self._add(platform='trae', realm='global', uid='t-gl', key='t-gl', credits=2)
        self._add(platform='qoder', realm='cn', uid='q1', key='q1')
        # 平台路由不需要 WorkBuddy 的 uid 映射；不碰账号目录也要能取到。
        with mock.patch.object(upstreamsvc, 'list_upstreams', return_value=[]):
            res = accounts_router.task_logs(
                platform='trae', realm='cn', user={'role': 'admin'})
        self.assertEqual(res['total'], 1)
        self.assertEqual([row['uid'] for row in res['logs']], ['t-cn'])
        self.assertEqual(res['stats']['total'], 1)
        self.assertEqual(res['logs'][0]['platform'], 'trae')

    def _add_checkin(self, *, platform: str, realm: str, uid: str) -> None:
        db.add_checkin_log(uid, uid, 'platform-batch' if platform else 'manual',
                           True, 0, 'ok', platform=platform, realm=realm)

    def test_checkin_route_without_platform_excludes_platform_rows(self) -> None:
        """WorkBuddy 任务页不带 platform，只看 platform='' 的签到记录。"""
        self._add_checkin(platform='', realm='', uid='wb-checkin')
        self._add_checkin(platform='trae', realm='cn', uid='t-cn')
        with mock.patch.object(upstreamsvc, 'list_upstreams', return_value=[]):
            res = accounts_router.checkin_logs(user={'role': 'admin'})
        self.assertEqual(res['total'], 1)
        self.assertEqual([it['uid'] for it in res['items']], ['wb-checkin'])
        self.assertEqual(res['local_total'], 1)

    def test_checkin_route_with_platform_filters_platform_and_realm(self) -> None:
        self._add_checkin(platform='trae', realm='cn', uid='t-cn')
        self._add_checkin(platform='trae', realm='global', uid='t-gl')
        self._add_checkin(platform='qoder', realm='cn', uid='q-cn')
        with mock.patch.object(upstreamsvc, 'list_upstreams', return_value=[]):
            res = accounts_router.checkin_logs(
                platform='trae', realm='cn', user={'role': 'admin'})
        self.assertEqual(res['total'], 1)
        self.assertEqual([it['uid'] for it in res['items']], ['t-cn'])

    def test_platform_checkin_writes_auto_task_log_with_earnings(self) -> None:
        """平台签到要同时进 task_logs，平台页的「自动任务与积分记录」才有数据。"""
        platforms_router._log_platform_checkin(
            'trae',
            {'uid': 't-cn', 'nickname': 'T', 'realm': 'cn'},
            {'ok': True, 'message': '签到成功', 'earned_credit': 100},
            'platform-manual',
        )
        rows = db.list_task_logs(platform='trae')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['kind'], 'checkin')
        self.assertEqual(rows[0]['credits'], 100)
        self.assertEqual(rows[0]['realm'], 'cn')
        # 不能污染 WorkBuddy 的自动任务视图（platform=''）
        self.assertEqual(db.count_task_logs(platform=''), 0)
        with mock.patch.object(upstreamsvc, 'list_upstreams', return_value=[]):
            res = accounts_router.task_logs(
                platform='trae', realm='cn', user={'role': 'admin'})
        self.assertEqual(res['total'], 1)
        self.assertEqual(res['stats']['by_kind']['checkin']['credits'], 100)

    def test_platform_checkin_failure_keeps_zero_credit(self) -> None:
        platforms_router._log_platform_checkin(
            'trae',
            {'uid': 't-cn', 'nickname': 'T', 'realm': 'cn'},
            {'ok': False, 'message': '签到失败', 'earned_credit': 50},
            'platform-batch',
        )
        rows = db.list_task_logs(platform='trae')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['level'], 'error')
        self.assertEqual(rows[0]['credits'], 0)

    def test_clear_checkin_route_keeps_workbuddy_and_platform_scopes_separate(self) -> None:
        """`platform=` 空串只清 WorkBuddy；省略才是「清全部」。"""
        with mock.patch.object(accounts_router.db, 'clear_checkin_logs') as clear:
            accounts_router.clear_checkin_logs(platform='', user={'role': 'admin'})
            clear.assert_called_once_with('')
            clear.reset_mock()
            accounts_router.clear_checkin_logs(platform='trae', user={'role': 'admin'})
            clear.assert_called_once_with('trae')
            clear.reset_mock()
            accounts_router.clear_checkin_logs(user={'role': 'admin'})
            clear.assert_called_once_with(None)

    def test_clear_platform_only_deletes_that_platform(self) -> None:
        self._add(platform='', realm='', uid='wb1', key='wb1')
        self._add(platform='trae', realm='cn', uid='t-cn', key='t-cn')
        db.clear_task_logs('trae')
        self.assertEqual(db.count_task_logs(platform='trae'), 0)
        self.assertEqual(db.count_task_logs(platform=''), 1)

    def test_clear_route_keeps_workbuddy_and_platform_scopes_separate(self) -> None:
        """`platform=` 空串只清 WorkBuddy；省略才是「清全部」。"""
        with mock.patch.object(accounts_router.db, 'clear_task_logs') as clear:
            accounts_router.clear_task_logs(platform='', user={'role': 'admin'})
            clear.assert_called_once_with('')
            clear.reset_mock()
            accounts_router.clear_task_logs(user={'role': 'admin'})
            clear.assert_called_once_with(None)

    def test_renew_record_carries_platform_and_normalized_realm(self) -> None:
        renew._record({'uid': 't-intl', 'nickname': 'Intl', 'realm': 'intl'},
                      1, 'token 自动续期成功（Trae）', platform='trae')
        renew._record({'uid': 'wb1', 'nickname': 'WB'}, 1,
                      'token 自动续期成功')
        rows = db.list_task_logs(platform='trae')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['realm'], 'global')
        # WorkBuddy 的续期行仍归 platform=''，不会跑进平台页
        self.assertEqual(db.count_task_logs(platform=''), 1)

    def test_refresh_platform_rejects_platform_without_renewal(self) -> None:
        """没有续期能力的平台返回 None（路由层据此回 400），不伪装成「刷了 0 个」。"""
        self.assertFalse(renew.supports_platform('loomy'))
        self.assertIsNone(asyncio.run(renew.refresh_platform('loomy')))
        self.assertTrue(renew.supports_platform('trae'))
        self.assertTrue(renew.supports_platform('Trae'), '平台名应大小写无关')


class PlatformRefreshRouteTest(unittest.TestCase):
    """平台任务页的「立即刷新全部」：能力位 / 路由 / 只刷该平台。"""

    def test_capability_flag_marks_only_renewable_platforms(self) -> None:
        from server.routers import platforms as platforms_router

        items = {item['name']: item
                 for item in platforms_router.list_platforms({})['platforms']}
        self.assertTrue(items['trae']['supports_token_refresh'])
        self.assertTrue(items['qoder']['supports_token_refresh'])
        # 没有续期能力的平台如实为 false，前端据此不渲染续期卡片。
        self.assertFalse(items['loomy']['supports_token_refresh'])
        self.assertFalse(items['kilo']['supports_token_refresh'])

    def test_refresh_route_is_registered(self) -> None:
        from server.routers import platforms as platforms_router

        routes = {(getattr(route, 'path', ''),
                   tuple(sorted(getattr(route, 'methods', ()) or ())))
                  for route in platforms_router.router.routes}
        self.assertIn(('/api/platforms/{name}/accounts-refresh', ('POST',)), routes)

    def test_refresh_calls_only_that_platform(self) -> None:
        from server.routers import platforms as platforms_router

        calls: list[tuple] = []
        stats = {'checked': 2, 'renewed': 2, 'failed': 0, 'skipped': 0}

        async def fake(name: str, force: bool = True, now=None):
            calls.append((name, force))
            return dict(stats)

        with mock.patch.object(platforms_router.renew, 'refresh_platform', fake), \
             mock.patch.object(platforms_router.security, 'audit') as audit:
            out = asyncio.run(platforms_router.refresh_all_accounts(
                'trae', force=True, user={'role': 'admin'}))
        self.assertEqual(calls, [('trae', True)])
        self.assertEqual(out['platform'], 'trae')
        self.assertEqual(out['renewed'], 2)
        audit.assert_called_once()

    def test_refresh_route_400s_without_renewal_capability(self) -> None:
        from fastapi import HTTPException

        from server.routers import platforms as platforms_router

        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(platforms_router.refresh_all_accounts(
                'loomy', force=True, user={'role': 'admin'}))
        self.assertEqual(ctx.exception.status_code, 400)


if __name__ == '__main__':
    unittest.main()
