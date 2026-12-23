"""登录态失效标记（issue #490）。

判定要克制：只认**明确的 401**、连续两次才置位、非 401 的临时失败不动标记、
查询成功或重登成功立即清除。列表侧把它变成布尔字段 `needs_relogin` 并把积分
快照置空 —— 旧快照会让用户以为账号还能用。

## 现场

账号登录态被上游作废后 billing 返回 401，面板拿不到实时积分，只能回退展示
`/status` 里的旧快照。前端原先只在「未加载」分支用 `invalid_reason`，于是池内
账号显示成「在线 + 积分空白」，tooltip 还写「上游不可达」——把「该重登」说成
了「上游坏了」。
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
from server.routers import accounts  # noqa: E402
from server.services import credits, wb2api  # noqa: E402


class _IsolatedDb(unittest.TestCase):
    """独立临时库：标记存在 settings 表里，不能碰真的 manager.db。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = config.DB_PATH
        self._orig_users = config.USERS_FILE
        config.DB_PATH = Path(self._tmp.name) / 's.db'
        config.USERS_FILE = Path(self._tmp.name) / 'users.json'
        db._conn = None
        db.connect()
        credits._cache.clear()
        wb2api.invalidate_session_dead_cache()

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db
        config.USERS_FILE = self._orig_users
        credits._cache.clear()
        wb2api.invalidate_session_dead_cache()
        try:
            self._tmp.cleanup()
        except PermissionError:
            pass


class SessionDeadTest(_IsolatedDb):

    def test_single_401_does_not_mark(self) -> None:
        """一次 401 不置位：上游纯 401 可能是网关抖动或 token 轮换竞态。"""
        credits.note_session_failure('u1')
        self.assertEqual(set(), credits.session_dead_uids())

    def test_two_consecutive_401_marks(self) -> None:
        credits.note_session_failure('u1')
        credits.note_session_failure('u1')
        self.assertIn('u1', credits.session_dead_uids())

    def test_success_clears(self) -> None:
        credits.note_session_failure('u1')
        credits.note_session_failure('u1')
        credits.clear_session_dead('u1')
        self.assertNotIn('u1', credits.session_dead_uids())

    def test_ttl_expires(self) -> None:
        """超过 7 天的标记自动失效，不再提示重登。"""
        marks = {'u1': {'n': 2, 'at': time.time() - credits._SESSION_DEAD_TTL - 10}}
        credits._save_session_dead(marks)
        self.assertNotIn('u1', credits.session_dead_uids())

    # ── 本地过期令牌不算「被上游作废」（issue #546）──────────
    def _fetch_401(self, auth: dict) -> tuple:
        async def fake_fetch(_auth: dict):
            return False, None, '查询失败 code=401', []

        with mock.patch.object(credits.tencent, 'fetch_credits', fake_fetch):
            return asyncio.run(credits.get_credits(auth, record=False))

    def test_expired_local_token_401_not_marked(self) -> None:
        """令牌已过期时的 401 是预期结果（还没续期），不能说成被上游作废。"""
        auth = {'uid': 'u-exp', 'access_token': 'at',
                'expires_at': int(time.time()) - 60}
        self._fetch_401(auth)
        self._fetch_401(auth)
        self.assertEqual(set(), credits.session_dead_uids())

    def test_unexpired_token_401_still_marks(self) -> None:
        auth = {'uid': 'u-live', 'access_token': 'at',
                'expires_at': int(time.time()) + 3600}
        self._fetch_401(auth)
        self._fetch_401(auth)
        self.assertEqual({'u-live'}, credits.session_dead_uids())

    def test_missing_expiry_keeps_old_rule(self) -> None:
        """解不出到期时间就不臆测过期：仍按连续 401 计数。"""
        auth = {'uid': 'u-noexp', 'access_token': 'at'}
        self._fetch_401(auth)
        self._fetch_401(auth)
        self.assertEqual({'u-noexp'}, credits.session_dead_uids())

    def test_refreshed_token_counts_again(self) -> None:
        """过期期间不计数；换成未过期的新令牌后 401 仍能正常置位。"""
        auth = {'uid': 'u-ref', 'access_token': 'old',
                'expires_at': int(time.time()) - 60}
        self._fetch_401(auth)
        self._fetch_401(auth)
        self.assertEqual(set(), credits.session_dead_uids())
        auth.update(access_token='new', expires_at=int(time.time()) + 3600)
        self._fetch_401(auth)
        self._fetch_401(auth)
        self.assertEqual({'u-ref'}, credits.session_dead_uids())

    def test_successful_query_clears_mark(self) -> None:
        credits.note_session_failure('u-ok')
        credits.note_session_failure('u-ok')
        self.assertEqual({'u-ok'}, credits.session_dead_uids())

        async def fake_ok(_auth: dict):
            return True, 100, '查询成功', []

        with mock.patch.object(credits.tencent, 'fetch_credits', fake_ok):
            asyncio.run(credits.get_credits({'uid': 'u-ok'}, record=False))
        self.assertEqual(set(), credits.session_dead_uids())

    def test_mark_changes_invalidate_list_cache(self) -> None:
        """标记置位/清除后，列表侧 30 秒缓存必须立刻失效。"""
        wb2api._SESSION_DEAD_CACHE = {'at': time.time(), 'set': set()}
        credits.note_session_failure('u-cache')
        credits.note_session_failure('u-cache')
        self.assertIn('u-cache', wb2api._session_dead_cached(),
                      '置位后列表仍拿旧缓存')
        credits.clear_session_dead('u-cache')
        self.assertNotIn('u-cache', wb2api._session_dead_cached(),
                         '清除后列表仍显示需重登（缓存未失效）')

    def test_legacy_timestamp_shape_is_honoured(self) -> None:
        """兼容旧的「uid -> 时间戳」形态：当作已置位。"""
        credits._save_session_dead({'u1': time.time()})
        self.assertIn('u1', credits.session_dead_uids())

    def test_only_explicit_401_counts(self) -> None:
        """口径：只认 `查询失败 code=401`；`查询异常` 与代理类文案不算。"""
        self.assertTrue(credits._is_upstream_401('查询失败 code=401'))
        self.assertFalse(credits._is_upstream_401('查询失败 code=4010'))
        self.assertFalse(credits._is_upstream_401('查询异常: proxy auth failed'))
        self.assertFalse(credits._is_upstream_401('查询失败 code=401 · 代理不可用'))
        self.assertFalse(credits._is_upstream_401(''))
        self.assertFalse(credits._is_upstream_401('查询失败 code=500'))

    def test_merge_pool_status_exposes_flag_and_blanks_credits(self) -> None:
        credits.note_session_failure('u1')
        credits.note_session_failure('u1')
        wb2api._SESSION_DEAD_CACHE['at'] = 0.0
        accounts = [{'uid': 'u1', 'file': 'a.json'}, {'uid': 'u2', 'file': 'b.json'}]
        status = {'accounts': [{'uid': 'u1', 'credits': 999},
                               {'uid': 'u2', 'credits': 42}]}
        merged = wb2api.merge_pool_status(accounts, status)
        by_uid = {a['uid']: a for a in merged}
        self.assertTrue(by_uid['u1']['needs_relogin'])
        self.assertIsNone(by_uid['u1']['credits'],
                          '登录态失效时上游那份 credits 是旧快照，必须置空')
        self.assertIn('需重登', by_uid['u1']['invalid_reason'])
        self.assertFalse(by_uid['u2']['needs_relogin'])
        self.assertEqual(42, by_uid['u2']['credits'])

    def test_forget_clears_flag(self) -> None:
        credits.note_session_failure('u1')
        credits.note_session_failure('u1')
        credits.forget('u1')
        self.assertNotIn('u1', credits.session_dead_uids())


class ProbeClearsMarkTest(_IsolatedDb):
    """测活成功说明令牌可用 → 清掉「需重登」标记（issue #546）。"""

    def _run_test(self, ok: bool) -> dict:
        credits.note_session_failure('uid-probe')
        credits.note_session_failure('uid-probe')
        self.assertEqual({'uid-probe'}, credits.session_dead_uids())
        raw = {'account': {'uid': 'uid-probe'}, 'auth': {'accessToken': 'at'}}

        async def fake_probe(_auth: dict) -> tuple[bool, str]:
            return ok, 'ok' if ok else 'code=401'

        with mock.patch.object(accounts, '_group', return_value={'id': None, 'name': '默认'}), \
             mock.patch.object(accounts, '_require_dir', return_value=Path('.')), \
             mock.patch.object(accounts, '_load', return_value=raw), \
             mock.patch.object(accounts.tencent, 'probe_account', fake_probe), \
             mock.patch.object(accounts, '_invalidate_account_cache'):
            return asyncio.run(accounts.account_test('workbuddy-probe.json'))

    def test_probe_success_clears_mark(self) -> None:
        out = self._run_test(True)
        self.assertTrue(out['ok'])
        self.assertEqual(set(), credits.session_dead_uids(),
                         '测活通过后账号仍挂着「需重登」')

    def test_probe_failure_keeps_mark(self) -> None:
        out = self._run_test(False)
        self.assertFalse(out['ok'])
        self.assertEqual({'uid-probe'}, credits.session_dead_uids())


if __name__ == '__main__':
    unittest.main()
