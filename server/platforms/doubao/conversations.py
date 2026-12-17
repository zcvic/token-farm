"""豆包上游会话缓存：把同一段对话续写到同一个 `conversation_id`。

## 为什么要有这一层

豆包每轮都允许客户端新建一段会话（`conversation_id` 为空 +
`need_create_conversation=true`）。如果每轮都这么做，上游的上下文缓存、附件 /
历史消息都复用不上，网关侧还要把完整历史压成一段文本重发。

参考实现（`yyydsz/doubao2api`）在 `SSE_ACK.ack_client_meta` 里取
`conversation_id`，下一轮带回去继续同一段对话。这里做同一件事，但多了两道
保护：

  · **账号绑定**：上游会话属于创建它的账号，换号时不能带旧 id（会 401 / 空
    回复），必须新建会话并重发压平后的历史；
  · **历史指纹**：客户端可能编辑 / 删除消息后再发，或换了一段以同样首条 user
    开头的新对话。缓存里记下「本轮结束后下一轮应有的历史」的指纹，只有当前
    请求的历史与它一致时才复用；否则丢弃旧会话、按新会话重发完整历史。

## 并发语义

`take()` 会**取走**条目：同一时刻只允许一条请求续写同一段上游会话。请求失败
（限流、断流、上游 502）后条目不会自动恢复——下一轮按新会话 + 完整历史重建，
比把半截会话留给下一次请求安全。成功后再由适配器 `bind()` 回写。

缓存只在内存里，TTL 24 小时（参考实现同口径），容量上限防止高并发把进程
内存撑大。
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass

# 上游会话闲置超过一天基本不会再有客户端接着用；与参考实现 `convTTL` 一致。
CONVERSATION_TTL = 24 * 3600
# 会话数上限。超出时先清过期，再按最早到期淘汰。
CONVERSATION_MAX = 4096


@dataclass(frozen=True)
class ConversationState:
    """一次可复用的上游会话。"""

    conversation_id: str
    account: str
    # 本轮结束后，下一轮请求「最后一条 user 之前」应有的历史指纹。
    fingerprint: str
    expires: float


class ConversationCache:
    """`会话键 → (conversation_id, 账号, 历史指纹)` 的带 TTL 表。"""

    def __init__(self, ttl: float = CONVERSATION_TTL,
                 max_entries: int = CONVERSATION_MAX) -> None:
        self.ttl = max(0.0, float(ttl))
        self.max_entries = max(1, int(max_entries))
        self._entries: dict[str, ConversationState] = {}
        self._lock = threading.Lock()

    def take(self, key: str, account: str) -> ConversationState | None:
        """取出并删除一个可续写的会话。

        `account` 不匹配时返回 None 但**保留条目**：换号请求不能续写别的账号
        的会话，不过旧账号恢复后仍可以继续用。过期条目直接清掉。
        """
        if not key:
            return None
        now = time.monotonic()
        with self._lock:
            state = self._entries.get(key)
            if state is None:
                return None
            if state.expires <= now:
                self._entries.pop(key, None)
                return None
            if account and state.account != account:
                return None
            self._entries.pop(key, None)
            return state

    def peek(self, key: str, account: str = '') -> ConversationState | None:
        """只读查看，不删除、不续期（排查 / 测试用）。"""
        if not key:
            return None
        now = time.monotonic()
        with self._lock:
            state = self._entries.get(key)
            if state is None:
                return None
            if state.expires <= now:
                self._entries.pop(key, None)
                return None
            if account and state.account != account:
                return None
            return state

    def bind(self, key: str, conversation_id: str, account: str,
             fingerprint: str) -> None:
        """记录一轮成功对话产生的上游会话。"""
        if not key or not conversation_id or not account:
            return
        now = time.monotonic()
        with self._lock:
            self._entries[key] = ConversationState(
                conversation_id=str(conversation_id),
                account=str(account),
                fingerprint=str(fingerprint or ''),
                expires=now + self.ttl,
            )
            if len(self._entries) > self.max_entries:
                self._prune(now)

    def unbind(self, key: str, conversation_id: str = '') -> None:
        """丢弃会话；给了 `conversation_id` 时只删这一条（避免误删新会话）。"""
        if not key:
            return
        with self._lock:
            state = self._entries.get(key)
            if state is None:
                return
            if conversation_id and state.conversation_id != conversation_id:
                return
            self._entries.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def _prune(self, now: float) -> None:
        """超上限时先清过期，再按最早到期淘汰（调用方必须已持锁）。"""
        for key in [k for k, state in self._entries.items()
                    if state.expires <= now]:
            self._entries.pop(key, None)
        overflow = len(self._entries) - self.max_entries
        if overflow <= 0:
            return
        for key, _ in sorted(self._entries.items(),
                             key=lambda item: item[1].expires)[:overflow]:
            self._entries.pop(key, None)
