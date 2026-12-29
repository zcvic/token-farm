"""续期巡检要尊重「风控等待窗口」（同步上游 #610「共享续期等待」的本地落点）。

现场：上游对续期接口明确要求等 N 秒（网关记 `refresh_risk.until`，面板还会
再记一份 `account_risk_events`）。旧行为里**后台巡检不读这个窗口**，下一个
巡检周期照样拿着同一枚 RT 再刷一次：既换不到新凭证，还把一次临时限流累积成
`session_dead`，用户看到的就是「刚续期又提示登录失效」。

钉住三条：
  1. 窗口内（until 未到 / needs_review）后台巡检直接跳过，不读文件、不发刷新；
  2. 窗口过期后照常尝试（不能永久停摆）；
  3. 跳过记 skipped，不记 failed —— 它是「等」不是「失败」。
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

from server import config  # noqa: E402
from server.services import renew  # noqa: E402

BASE = {'file': 'workbuddy-u1.json', 'uid': 'u1', 'nickname': 'u1',
        'expires_at': int(time.time()) + 50 * 86400}


class RenewRespectsRiskWait(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig = config.AUTH_DIR
        config.AUTH_DIR = Path(self._tmp.name)

    def tearDown(self) -> None:
        config.AUTH_DIR = self._orig
        self._tmp.cleanup()

    def _run(self, acct: dict, *, force: bool = True) -> dict:
        with mock.patch.object(renew, '_iter_accounts', lambda: [(None, acct)]), \
             mock.patch.object(renew.wb2api, 'read_account_file',
                               side_effect=FileNotFoundError) as read, \
             mock.patch.object(renew, 'refresh_and_save',
                               mock.AsyncMock(return_value=(True, 'ok', {}))) as refresh, \
             mock.patch.object(renew, '_record'):
            stats = asyncio.run(renew.refresh_all(force=force))
        self.read = read
        self.refresh = refresh
        return stats

    def test_waiting_account_is_skipped_without_touching_files(self) -> None:
        stats = self._run(dict(BASE, refresh_risk={'until': int(time.time()) + 300,
                                                   'retry_after_sec': 300}))
        self.assertEqual(stats['skipped'], 1)
        self.assertEqual(stats['failed'], 0)
        self.assertEqual(stats['checked'], 0)
        self.refresh.assert_not_awaited()
        self.read.assert_not_called()

    def test_waiting_account_skipped_even_in_force_mode(self) -> None:
        """计划任务「立即执行」也是自动巡检：等窗口内不能反复打续期接口。"""
        stats = self._run(dict(BASE, refresh_risk={'needs_review': True}))
        self.assertEqual(stats['skipped'], 1)
        self.refresh.assert_not_awaited()

    def test_expired_wait_still_retries(self) -> None:
        self._run(dict(BASE, refresh_risk={'until': int(time.time()) - 1}))
        self.read.assert_called_once()

    def test_no_risk_record_proceeds(self) -> None:
        self._run(BASE)
        self.read.assert_called_once()


if __name__ == '__main__':
    unittest.main()