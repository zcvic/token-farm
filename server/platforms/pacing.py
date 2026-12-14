"""对话请求节流：按账号排「下一个可发起时刻」。

官方桌面客户端在一条会话里**一次只发一个请求**；本仓的单账号并发默认 1、可放宽到
2 及以上（见 `limiter.py`）。一旦放宽，短时间内的突发请求正是把账号推进
上游「用户级限流」(`user_rate_limit_exceeded`) 的典型形态——上游按用户维度记
滑动窗口，连发几轮就整窗口被拒几分钟。

因此对话请求除了并发闸门，还要叠一层**最小间隔**：

  · 与 `checkinpacing.StartPacer` 同一思路（占完名额再等间隔，避免排队请求在
    间隔结束时同时开跑），但这里按 **uid** 分别排，间隔是固定毫秒——对话请求
    没有「随机抖动」的必要，固定间隔更好预期；
  · 用单调时钟排「下一个可发起时刻」：单次对话比间隔还慢时不再额外等待，间隔
    只是下限。

`0` 表示不间隔（旧行为）；取值来自 `settings.request_interval`。
"""
from __future__ import annotations

import asyncio
import time


class RequestPacer:
    """按账号排「下一个可发起时刻」，让相邻对话请求至少相隔一段间隔。"""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._next: dict[str, float] = {}

    async def wait(self, uid: str, interval_ms: int) -> None:
        if interval_ms <= 0 or not uid:
            return
        gap = interval_ms / 1000.0
        async with self._lock:
            now = time.monotonic()
            start = max(now, self._next.get(uid, 0.0))
            self._next[uid] = start + gap
        remaining = start - time.monotonic()
        if remaining > 0:
            await asyncio.sleep(remaining)

    def forget(self, uid: str) -> None:
        """账号从池里消失（删号 / 停用）时丢掉它的排期，避免字典无限增长。"""
        self._next.pop(str(uid or ''), None)
