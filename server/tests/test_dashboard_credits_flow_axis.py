"""积分收支折线图必须共用一根 Y 轴（上游 issue #500）。

收入与支出是同一个单位（积分）。双 Y 轴各自缩放时，几十倍的量级差在图上会被
抹平成「两条线差不多高」：实际收入 642、支出 21636 的两条线，读者会得出相反的
结论。这个错误不会让页面报错，只有真人看一遍才会发现，所以用源码级断言钉住：

- 折线图（`LineChart data={flowPoints}`）里有且只有一根 `<YAxis>`；
- 两条 `<Line>` 都不带 `yAxisId`。

柱状图（`ComposedChart`）本来就是单轴（`flowTop` 取统一上限），不在这里约束。
"""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

_DASHBOARD = (
    Path(__file__).resolve().parents[2]
    / 'web' / 'app' / '(main)' / 'dashboard' / 'page.tsx'
)


def _strip_comments(src: str) -> str:
    src = re.sub(r'/\*.*?\*/', '', src, flags=re.S)
    return re.sub(r'//[^\n]*', '', src)


def _line_chart_block(src: str) -> str:
    """取出折线图那一段（从 <LineChart data={flowPoints} 到 </LineChart>）。"""
    code = _strip_comments(src)
    start = code.find('<LineChart data={flowPoints}')
    if start < 0:
        raise AssertionError('没在 dashboard/page.tsx 里找到折线图（LineChart data={flowPoints}）')
    end = code.find('</LineChart>', start)
    if end < 0:
        raise AssertionError('折线图没有闭合标签 </LineChart>')
    return code[start:end]


def _axis_errors(block: str) -> list[str]:
    errors: list[str] = []
    axes = len(re.findall(r'<YAxis\b', block))
    if axes != 1:
        errors.append(f'折线图有 {axes} 根 Y 轴，应共用一根（收入/支出同单位）')
    if 'yAxisId' in block:
        errors.append('折线图仍有 yAxisId：曲线会落到不同刻度的轴上')
    return errors


class CreditsFlowLineAxisTest(unittest.TestCase):
    def setUp(self) -> None:
        self.block = _line_chart_block(_DASHBOARD.read_text(encoding='utf-8'))

    def test_single_y_axis(self) -> None:
        self.assertEqual(_axis_errors(self.block), [])

    def test_both_series_are_present(self) -> None:
        self.assertIn('dataKey="income"', self.block)
        self.assertIn('dataKey="expense"', self.block)

    def test_guard_detects_dual_axis(self) -> None:
        """反向验证：把旧的左右双轴写法喂进来，守卫必须报错。"""
        broken = (
            '<YAxis yAxisId="inc" />'
            '<YAxis yAxisId="exp" orientation="right" />'
            '<Line yAxisId="inc" dataKey="income" />'
            '<Line yAxisId="exp" dataKey="expense" />'
        )
        errors = _axis_errors(broken)
        self.assertEqual(len(errors), 2, errors)


if __name__ == '__main__':
    unittest.main()
