"""逐行解码 SSE `data:` 事件；单行完整即交付，多行只拼同一事件内未闭合的 JSON。

为什么需要单独一层：上游错误常常跨块到达（`data: {"error":{"code":6004` +
`,"message":"..."}}`），只按行 `json.loads` 会把半个错误当解析失败跳过，
于是半条流被当成成功。这里按 SSE 规则把同一事件的多行 `data:` 拼起来，
同时对单事件长度设上限，避免异常上游把内存撑爆。
"""
from __future__ import annotations

import json


class SSEEvents:
    """逐行解码 data 对象。单行完整即交付，多行仅拼同一事件内未闭合的 JSON。"""

    def __init__(self, limit: int = 1 << 20):
        self.limit = limit
        self.parts: list[str] = []
        self.size = self.depth = 0
        self.overflow = self.done = False

    def clear(self) -> None:
        self.parts.clear()
        self.size = self.depth = 0

    def line(self, line: str) -> tuple[dict, str] | None:
        line = line.strip()
        if not line:
            self.clear()
            return None
        if self.done or self.overflow or not line.startswith('data:'):
            return None
        value = line[5:].strip()
        if value == '[DONE]':
            self.clear()
            self.done = True
            return None
        if not value or not self.parts and not value.startswith('{'):
            return None
        size = len(value) if value.isascii() else len(value.encode('utf-8'))
        if self.size + size > self.limit:
            self.clear()
            self.overflow = True
            return None
        if not self.parts:
            try:
                return json.loads(value), value
            except json.JSONDecodeError as exc:
                # 只有在末尾仍期待下一个 JSON 元素时，换行才可能组成合法文档。
                if exc.pos != len(value):
                    return None
            except (ValueError, RecursionError):
                return None
        # 多行按 SSE 的规则插入换行。字符串里的花括号不影响对象闭合；
        # 每行只扫描一次，避免对长工具参数反复拼接、解析整个前缀。
        quoted = escaped = False
        for ch in value:
            if escaped:
                escaped = False
            elif quoted and ch == '\\':
                escaped = True
            elif ch == '"':
                quoted = not quoted
            elif not quoted and ch in '{}':
                self.depth += 1 if ch == '{' else -1
        if quoted or self.depth < 0:
            self.clear()
            return None
        self.parts.append(value)
        self.size += size + 1
        if self.depth:
            return None
        raw = '\n'.join(self.parts)
        self.clear()
        try:
            return json.loads(raw), raw
        except (ValueError, RecursionError):
            return None