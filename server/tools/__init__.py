"""跨平台共享工具层。

这里的模块**不属于任何平台**，只做与上游协议无关的纯数据处理。放在
`server/platforms/` 之下会让某个平台目录变成「事实上的公共层」，别的平台去
import 它时就绑上了那个平台的生命周期（改它等于改那个平台）。

当前内容：

  · `text_tools`：把正文里的工具调用文本（`tool_call` 家族 / Trae 原生标记 /
    DeepSeek DSML / 标签形态）还原成结构化调用。Trae 与 AStudio 共用。
"""
from __future__ import annotations

__all__: list[str] = []
