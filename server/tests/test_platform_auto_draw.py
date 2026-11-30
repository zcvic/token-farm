"""平台每日自动抽奖巡检器（`services/platformdraw.py`）。

需求：每天在可配置的整点检查所有平台账号的抽奖次数，有次数的自动用完。

这里钉住的是**调度**，不重复测抽奖协议（那在
`test_platform_dumate_adapter.py`）：

  · 只有实现了 `auto_draw_all()` 的适配器参与；
  · 开关关闭 / 整点不对 / 这一小时已跑过 → 不跑；
  · 先记「已跑」再执行，失败也不会在同一小时重试；
  · 单个平台异常不影响其它平台。
"""
from __future__ import annotations

import asyncio
import datetime
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server import config, db  # noqa: E402
from server.platforms import settings as runtime_settings  # noqa: E402
from server.services import platformdraw  # noqa: E402


def _ts(y: int = 2026, m: int = 1, d: int = 1, h: int = 10,
        minute: int = 5) -> int:
    return int(datetime.datetime(y, m, d, h, minute).timestamp())


class _FakeAdapter:
    def __init__(self, name: str, *, result: dict | None = None,
                 error: Exception | None = None) -> None:
        self.name = name
        self.label = name
        self.calls = 0
        self._result = result or {'ok': True, 'message': 'ok'}
        self._error = error

    async def auto_draw_all(self) -> dict:
        self.calls += 1
        if self._error:
            raise self._error
        return dict(self._result)


class PlatformAutoDrawTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._orig = config.DB_PATH
        config.DB_PATH = Path(self.tmp.name) / 'draw.db'
        db._conn = None
        db.connect()

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig

    def _run(self, adapters: list, now: int) -> list[dict]:
        with mock.patch('server.platforms.all_adapters',
                        return_value=adapters):
            return asyncio.run(platformdraw.run_due(now))

    def test_runs_once_at_the_configured_hour(self) -> None:
        runtime_settings.save('dumate', {'auto_draw': True,
                                         'auto_draw_hour': 10})
        adapter = _FakeAdapter(
            'dumate', result={'ok': True, 'drawn': 3, 'message': '抽了 3 次'})

        first = self._run([adapter], _ts(h=10, minute=5))
        second = self._run([adapter], _ts(h=10, minute=6))

        self.assertEqual(adapter.calls, 1)
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]['platform'], 'dumate')
        self.assertEqual(first[0]['drawn'], 3)
        self.assertEqual(second, [], '同一小时不能重复触发')
        self.assertEqual(platformdraw.last_runs()['dumate'],
                         '2026-01-01-10')

    def test_disabled_or_wrong_hour_does_not_run(self) -> None:
        runtime_settings.save('dumate', {'auto_draw': False,
                                         'auto_draw_hour': 10})
        adapter = _FakeAdapter('dumate')
        self.assertEqual(self._run([adapter], _ts(h=10)), [])
        self.assertEqual(adapter.calls, 0)

        runtime_settings.save('dumate', {'auto_draw': True,
                                         'auto_draw_hour': 11})
        self.assertEqual(self._run([adapter], _ts(h=10)), [])
        self.assertEqual(adapter.calls, 0)

    def test_adapter_without_auto_draw_is_ignored(self) -> None:
        class _NoDraw:
            name = 'other'
            label = 'Other'

        runtime_settings.save('dumate', {'auto_draw': True,
                                         'auto_draw_hour': 10})
        self.assertEqual(self._run([_NoDraw()], _ts(h=10)), [])

    def test_failure_is_marked_and_does_not_block_other_platforms(self) -> None:
        bad = _FakeAdapter('dumate', error=RuntimeError('上游挂了'))
        good = _FakeAdapter('other', result={'ok': True, 'drawn': 1})

        out = self._run([bad, good], _ts(h=10))

        self.assertEqual(len(out), 2)
        self.assertFalse(out[0]['ok'])
        self.assertIn('上游挂了', out[0]['message'])
        self.assertTrue(out[1]['ok'])
        self.assertEqual(good.calls, 1, '一个平台失败不能拖垮其它平台')
        runs = platformdraw.last_runs()
        self.assertEqual(runs['dumate'], '2026-01-01-10')
        self.assertEqual(runs['other'], '2026-01-01-10')

        # 失败也记「已跑」：同一小时不再反复打上游。
        self.assertEqual(self._run([bad, good], _ts(h=10, minute=30)),
                         [])
        self.assertEqual(bad.calls, 1)
        self.assertEqual(good.calls, 1)


if __name__ == '__main__':
    unittest.main()
