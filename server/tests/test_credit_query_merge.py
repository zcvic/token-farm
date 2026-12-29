"""同一账号并发查账只打一次上游（参考仓 #610「余额反复查询」）。

要点：
  1. 多个页面同时刷新同一账号时，后到的请求等第一笔的结果，不再各自查一遍
     账单——查账本身就是一次真实的上游请求。
  2. 合并只在**同一份凭证**上成立：重登 / 续期换了 AT 之后必须重新查，
     旧会话的结果不能喂给新会话（这里用不同 token 断言）。
  3. force=True（手动刷新）既不搭车也不登记；发起方不留痕（record=False）
     而本次要求留痕时各查各的，避免漏记一笔收入。
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server import config, db  # noqa: E402
from server.services import credits, tencent  # noqa: E402

AUTH = {'uid': '89374120', 'access_token': 'tok'}


class CreditQueryMerge(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = config.DB_PATH
        config.DB_PATH = Path(self._tmp.name) / 'c.db'
        db._conn = None
        db.connect()
        credits.invalidate()
        db.set_setting(credits._SNAP_KEY, '{}')

        self.calls = 0
        self.values: list[int] = []
        self._orig_fetch = tencent.fetch_credits
        self.release = asyncio.Event()

        async def fake_fetch(auth: dict):
            self.calls += 1
            # 第一笔卡在这里，保证第二个调用进来时它还在途。
            if self.calls == 1:
                await self.release.wait()
            return True, 1000, 'ok', []

        tencent.fetch_credits = fake_fetch  # type: ignore[assignment]

    def tearDown(self) -> None:
        tencent.fetch_credits = self._orig_fetch  # type: ignore[assignment]
        credits.invalidate()
        try:
            if db._conn is not None:
                db._conn.close()
        except Exception:  # noqa: BLE001
            pass
        db._conn = None
        config.DB_PATH = self._orig_db
        self._tmp.cleanup()

    async def _pair(self, **kw):
        first = asyncio.ensure_future(credits.get_credits(AUTH, **kw))
        await asyncio.sleep(0)
        second = asyncio.ensure_future(credits.get_credits(AUTH, **kw))
        await asyncio.sleep(0)
        self.release.set()
        return await first, await second

    async def test_concurrent_queries_share_one_request(self) -> None:
        a, b = await self._pair()
        self.assertEqual(self.calls, 1, '同一凭证的并发查账应只发一次上游请求')
        self.assertEqual(a[1], 1000)
        self.assertEqual(b[1], 1000)
        self.assertFalse(b[3], '等到的是一次真实查询，不是缓存命中')

    async def test_different_credentials_do_not_merge(self) -> None:
        other = {'uid': AUTH['uid'], 'access_token': 'rotated'}
        first = asyncio.ensure_future(credits.get_credits(AUTH))
        await asyncio.sleep(0)
        second = asyncio.ensure_future(credits.get_credits(other))
        await asyncio.sleep(0)
        self.release.set()
        await asyncio.gather(first, second)
        self.assertEqual(self.calls, 2, '换了 AT 就必须重新查，不能复用旧会话的结果')

    async def test_force_never_joins(self) -> None:
        first = asyncio.ensure_future(credits.get_credits(AUTH))
        await asyncio.sleep(0)
        second = asyncio.ensure_future(credits.get_credits(AUTH, force=True))
        await asyncio.sleep(0)
        self.release.set()
        await asyncio.gather(first, second)
        self.assertEqual(self.calls, 2, '手动刷新就是要打一次上游')

    async def test_record_false_joins_record_true(self) -> None:
        first = asyncio.ensure_future(credits.get_credits(AUTH))
        await asyncio.sleep(0)
        second = asyncio.ensure_future(credits.get_credits(AUTH, record=False))
        await asyncio.sleep(0)
        self.release.set()
        await asyncio.gather(first, second)
        self.assertEqual(self.calls, 1, '只想读数的调用方可以搭留痕查询的车')

    async def test_record_true_does_not_join_record_false(self) -> None:
        first = asyncio.ensure_future(credits.get_credits(AUTH, record=False))
        await asyncio.sleep(0)
        second = asyncio.ensure_future(credits.get_credits(AUTH))
        await asyncio.sleep(0)
        self.release.set()
        await asyncio.gather(first, second)
        self.assertEqual(self.calls, 2, '要求留痕的调用方不能被不带留痕的查询吞掉收入')


if __name__ == '__main__':
    unittest.main()