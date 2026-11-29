"""「限时免费」判定的行为测试（前端逻辑，借 Node 执行）。

为什么值得有：`web/lib/model-free.ts` 的判据错起来**界面不报错**——筛选「只看
限时免费」命中 0 条，用户会以为筛选坏了（issue #446 的现场）。`hy4flash-free`
这种只在 id 里带 `-free`、目录 tags 里没有「免费」的模型正是漏判点。

跑的是 `web/lib/model-free.test.mjs`，它直接 import `.ts` 源码（Node ≥ 22.6 的
type stripping），因此测的是**真实实现**，不是复制一份逻辑。没有 Node（或版本
太旧）时跳过而不是失败——后端开发者不该因为机器上没装 Node 就跑不了整个套件。
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / 'web' / 'lib' / 'model-free.test.mjs'
_NODE = shutil.which('node')

# 只跑 .mjs，不碰 .ts —— Node 的 type stripping 从 22.6 起才有
_MIN_MAJOR = 22


def _node_major() -> int | None:
    if not _NODE:
        return None
    try:
        out = subprocess.run([_NODE, '--version'], capture_output=True,
                             text=True, encoding='utf-8', errors='replace',
                             timeout=15).stdout.strip()
        return int(out.lstrip('v').split('.')[0])
    except Exception:  # noqa: BLE001
        return None


_MAJOR = _node_major()


class ModelFreeTest(unittest.TestCase):
    @unittest.skipUnless(_NODE, '未安装 node，跳过前端逻辑测试')
    @unittest.skipUnless(_MAJOR is not None and _MAJOR >= _MIN_MAJOR,
                         f'需要 node ≥ {_MIN_MAJOR}（type stripping），当前 {_MAJOR}')
    def test_is_free_model(self) -> None:
        self.assertTrue(_SCRIPT.is_file(), f'缺少测试脚本: {_SCRIPT}')
        proc = subprocess.run(
            [_NODE, '--experimental-strip-types', str(_SCRIPT)],
            capture_output=True, text=True, encoding='utf-8', errors='replace',
            timeout=120, cwd=str(_ROOT),
        )
        out = (proc.stdout or '') + (proc.stderr or '')
        self.assertEqual(proc.returncode, 0, f'「限时免费」判定不符合预期：\n{out}')
        self.assertIn('all passed', out, f'脚本没有跑到通过：\n{out}')


if __name__ == '__main__':
    unittest.main()
