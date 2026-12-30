"""平台级熔断标记（`platforms/platformbreaker.py`）的回归测试。

钉住四条性质：

  · 按 `(平台, 版本)` 归档：一个版本被标记不影响另一个版本，平台级标记覆盖全部；
  · 到期即失效（读取时判断，不依赖后台清理）；
  · `clear` / `clear_platform` 的粒度正确；
  · 重复写同一条不反复落库（账号池持续不可用时每请求都会算出相近的截止时刻）。
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server.platforms import platformbreaker  # noqa: E402


class PlatformBreakerTest(unittest.TestCase):
    def setUp(self) -> None:
        platformbreaker.reset()

    def tearDown(self) -> None:
        platformbreaker.reset()

    def test_mark_and_block(self) -> None:
        now = time.time()
        self.assertTrue(platformbreaker.mark('p1', '', now + 60, reason='quota'))
        entry = platformbreaker.blocked('p1', '')
        self.assertIsNotNone(entry)
        self.assertEqual(entry['reason'], 'quota')
        self.assertIn(platformbreaker.remaining('p1'), (59, 60))

    def test_realm_scoping(self) -> None:
        now = time.time()
        platformbreaker.mark('trae', 'cn', now + 60, reason='quota')
        self.assertIsNotNone(platformbreaker.blocked('trae', 'cn'))
        self.assertIsNone(platformbreaker.blocked('trae', 'global'),
                          '一个版本耗尽不该把另一个版本一起停掉')

    def test_platform_level_mark_covers_all_realms(self) -> None:
        now = time.time()
        platformbreaker.mark('trae', '', now + 60, reason='auth')
        self.assertIsNotNone(platformbreaker.blocked('trae', 'cn'))
        self.assertIsNotNone(platformbreaker.blocked('trae', 'global'))

    def test_expired_mark_is_ignored(self) -> None:
        now = time.time()
        platformbreaker.mark('p1', '', now + 10)
        self.assertIsNone(platformbreaker.blocked('p1', '', now + 20))
        self.assertEqual(platformbreaker.remaining('p1', '', now + 20), 0)

    def test_clear_is_realm_scoped(self) -> None:
        now = time.time()
        platformbreaker.mark('trae', 'cn', now + 60)
        platformbreaker.mark('trae', 'global', now + 60)
        self.assertTrue(platformbreaker.clear('trae', 'cn'))
        self.assertIsNone(platformbreaker.blocked('trae', 'cn'))
        self.assertIsNotNone(platformbreaker.blocked('trae', 'global'))

    def test_clear_platform_removes_every_realm(self) -> None:
        now = time.time()
        platformbreaker.mark('trae', 'cn', now + 60)
        platformbreaker.mark('trae', 'global', now + 60)
        self.assertTrue(platformbreaker.clear_platform('trae'))
        self.assertIsNone(platformbreaker.blocked('trae', 'cn'))
        self.assertIsNone(platformbreaker.blocked('trae', 'global'))

    def test_clear_missing_platform_is_noop(self) -> None:
        self.assertFalse(platformbreaker.clear_platform('nope'))
        self.assertFalse(platformbreaker.clear('nope', 'cn'))

    def test_repeated_mark_does_not_rewrite(self) -> None:
        now = time.time()
        self.assertTrue(platformbreaker.mark('p1', '', now + 600))
        # 同一个截止时刻附近再来一次：不该重写（避免每请求落库）。
        self.assertFalse(platformbreaker.mark('p1', '', now + 600))
        # 更晚的截止时刻仍然可以延长。
        self.assertTrue(platformbreaker.mark('p1', '', now + 1200))

    def test_bad_platform_name_is_ignored(self) -> None:
        self.assertFalse(platformbreaker.mark('', '', time.time() + 60))
        self.assertIsNone(platformbreaker.blocked(''))


if __name__ == '__main__':
    unittest.main()
