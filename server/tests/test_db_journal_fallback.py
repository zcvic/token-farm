"""issue #538：文件系统不支持 WAL 时降级 DELETE，而不是启动失败。"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server import config, db  # noqa: E402


class _FakeConn:
    def __init__(self, fail_wal: bool = False, fail_delete: bool = False) -> None:
        self.fail_wal = fail_wal
        self.fail_delete = fail_delete
        self.calls: list[str] = []

    def execute(self, sql: str) -> None:
        self.calls.append(sql)
        if 'journal_mode=WAL' in sql and self.fail_wal:
            raise sqlite3.OperationalError('disk I/O error')
        if 'journal_mode=DELETE' in sql and self.fail_delete:
            raise sqlite3.OperationalError('disk I/O error')


class JournalFallbackTest(unittest.TestCase):
    def test_wal_ok(self) -> None:
        c = _FakeConn()
        self.assertEqual(db._set_journal_mode(c), 'wal')
        self.assertEqual(c.calls, ['PRAGMA journal_mode=WAL'])

    def test_wal_disk_io_error_falls_back_to_delete(self) -> None:
        c = _FakeConn(fail_wal=True)
        self.assertEqual(db._set_journal_mode(c), 'delete')
        self.assertEqual(c.calls, ['PRAGMA journal_mode=WAL',
                                   'PRAGMA journal_mode=DELETE'])

    def test_delete_failure_reraises_wal_error(self) -> None:
        c = _FakeConn(fail_wal=True, fail_delete=True)
        with self.assertRaises(sqlite3.OperationalError) as cm:
            db._set_journal_mode(c)
        self.assertIn('disk I/O error', str(cm.exception))


class BusyTimeoutTest(unittest.TestCase):
    """等锁上限 30s（issue #305）：主连接要显式设置，不能用 sqlite3 默认的 5s。

    5s 在高并发收尾（用量 / 日志 / 后台任务同抢一把写锁）时不够，撞上就丢一行；
    放宽到 30s 只是降低概率，但代价几乎为零。
    """

    def test_main_connection_sets_busy_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            original = config.DB_PATH
            config.DB_PATH = Path(tmp) / 'busy.db'
            try:
                conn = db.connect()
                self.assertEqual(
                    conn.execute('PRAGMA busy_timeout').fetchone()[0],
                    db.BUSY_TIMEOUT_MS)
                self.assertEqual(db.BUSY_TIMEOUT_MS, 30000)
            finally:
                db._close_connection_locked()
                config.DB_PATH = original


if __name__ == '__main__':
    unittest.main()