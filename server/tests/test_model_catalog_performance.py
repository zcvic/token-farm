"""跨平台模型目录（`/api/platforms/model-catalog`）的加载性能约束。

锁定两条行为：
  · 各平台的 `list_models` 并发执行，而不是逐个串行等待；
  · 单个平台卡住时按超时返回该平台的 `error`，不挡住其他平台。
"""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server.routers import platforms as platforms_router  # noqa: E402


class _FakePlatform:
    ui_visible = True
    combo_member = False
    realm_aware = False
    pool_weight = False

    def __init__(self, name: str) -> None:
        self.name = name
        self.label = name.title()

    async def list_models(self) -> list[dict]:
        return [{'id': f'{self.name}/m', 'model_name': 'm'}]


class ModelCatalogPerformanceTest(unittest.TestCase):
    def test_platforms_are_fetched_concurrently(self) -> None:
        started = 0
        both_started = asyncio.Event()

        class ConcurrentPlatform(_FakePlatform):
            async def list_models(self) -> list[dict]:
                nonlocal started
                started += 1
                if started == 2:
                    both_started.set()
                # 串行实现里第一个会在这里等到超时，于是带 error 返回。
                await asyncio.wait_for(both_started.wait(), timeout=1.0)
                return [{'id': f'{self.name}/m', 'model_name': 'm'}]

        adapters = [ConcurrentPlatform('p1'), ConcurrentPlatform('p2')]
        with mock.patch.object(platforms_router, 'all_adapters', lambda: adapters):
            out = asyncio.run(platforms_router.model_catalog({}))
        self.assertEqual([p['name'] for p in out['platforms']], ['p1', 'p2'])
        for entry in out['platforms']:
            self.assertNotIn('error', entry)
            self.assertEqual([m['model_name'] for m in entry['models']], ['m'])

    def test_slow_platform_times_out_without_blocking_others(self) -> None:
        class SlowPlatform(_FakePlatform):
            async def list_models(self) -> list[dict]:
                await asyncio.sleep(0.2)
                return [{'id': 'slow/m', 'model_name': 'm'}]

        adapters = [SlowPlatform('slow'), _FakePlatform('fast')]
        with mock.patch.object(platforms_router, 'all_adapters', lambda: adapters), \
                mock.patch.object(platforms_router, '_CATALOG_PLATFORM_TIMEOUT', 0.05):
            out = asyncio.run(platforms_router.model_catalog({}))
        slow, fast = out['platforms']
        self.assertIn('error', slow)
        self.assertIn('超时', slow['error'])
        self.assertEqual(slow['models'], [])
        self.assertNotIn('error', fast)
        self.assertEqual([m['model_name'] for m in fast['models']], ['m'])


if __name__ == '__main__':
    unittest.main()
