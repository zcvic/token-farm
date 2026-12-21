"""会话亲和（prompt cache 亲和）：把同一段对话钉到同一个上游目标。

## 为什么需要

上游的 prompt cache 按**账号 / 平台**隔离：同一段对话换一个上游目标，前缀缓存
就全部作废。三处选路都有这个问题：

  · 组合（`combo/<name>`）按权重在多个成员平台间轮换，等权两成员时几乎每轮
    换一次；
  · Trae 在同一平台的多个账号间轮换，多账号时同样会打散缓存；
  · Qoder 的真实选号在内置网关里，客户端只给 `prompt_cache_key` 时厂商认不出
    （它只认自家的会话 id / 消息前缀），需要把键显式透传过去。

所以「选一次、后面复用」：第一个请求按原策略（SWRR）选出目标，用会话键把绑定
记下来，后续同一会话直接复用，不再推进轮询游标（否则一个长会话会把全局比例
带偏）。新会话仍然参与加权选路，长期分摊比例不受影响。

## 会话键从哪来

优先级：`prompt_cache_key` → body 里的会话 id → `metadata` 里的会话 id →
入站 `X-Conversation-ID` 头 → 首条 user 消息的哈希。**不用 `user`**：它通常是
终端用户而不是会话维度，单用户部署里恒定，拿它当键会让所有会话永久粘在第一个
目标上。

原生会话头放在正文键之后：客户端既给了 `prompt_cache_key` / `conversation_id`
就用它自己的那个（它比头更明确知道复用边界）；只带头的客户端（WorkBuddy
官方客户端就是）也不用改请求体。上下文由 `requestctx` 的纯 ASGI 中间件写入，
所以组合与平台适配器不必各自解析头。

`content_key()` 是另一条独立的兜底：不看任何显式键，只哈希
「instructions / system + 首条 user」。显式键未命中时用它兜底，避免客户端
每轮换 `prompt_cache_key` 时同一段对话退化成纯轮询。用内容键命中时不写入
新的显式键，否则「每请求一个随机键」的客户端会把绑定表撑爆。

键长度受客户端控制，所以超长键会转成定长哈希再入表；绑定表本身有 TTL 与容量
上限，过期 / 超限按最早到期淘汰。
"""
from __future__ import annotations

import hashlib
import threading
import time

from . import requestctx

# 30 分钟没有新请求的会话视为结束，下一次重新按权重选。
AFFINITY_TTL = 30 * 60
# 高基数会话的容量上限，防止进程内存被撑大。组合会为同一会话同时记
# 「显式键 + 内容兜底键」两条，容量按会话数的一半估算仍够用。
AFFINITY_MAX = 4096
# 超长会话键改成定长哈希（仍然稳定），短键原样保留便于排查。
AFFINITY_KEY_MAX = 96


def _key_text(value: object) -> str:
    """把会话标识归一成非空、**定长上限**的字符串；认不出的类型当作没给。"""
    if isinstance(value, str):
        text = value.strip()
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        text = str(value)
    else:
        return ''
    if len(text) > AFFINITY_KEY_MAX:
        digest = hashlib.sha256(text.encode('utf-8', 'ignore')).hexdigest()
        return f'sha256:{digest[:32]}'
    return text


def _content_text(content: object) -> str:
    """从消息 content 里取纯文本（兼容字符串与 part 数组两种写法）。"""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ''
    parts: list[str] = []
    for part in content:
        if isinstance(part, str):
            parts.append(part)
        elif isinstance(part, dict):
            text = part.get('text')
            if isinstance(text, str):
                parts.append(text)
    return '\n'.join(parts)


def affinity_key(body: object) -> str:
    """从请求体里取一个**跨请求稳定**的会话标识。

    返回空串表示这条请求没有可用的会话维度，调用方按普通选路处理。
    """
    if not isinstance(body, dict):
        return ''

    for name in ('prompt_cache_key', 'conversation_id', 'conversationId'):
        key = _key_text(body.get(name))
        if key:
            return f'{name}:{key}'

    conversation = body.get('conversation')
    if isinstance(conversation, dict):
        key = _key_text(conversation.get('id'))
    else:
        key = _key_text(conversation)
    if key:
        return f'conversation:{key}'

    metadata = body.get('metadata')
    if isinstance(metadata, dict):
        for name in ('conversation_id', 'session_id', 'thread_id'):
            key = _key_text(metadata.get(name))
            if key:
                return f'metadata.{name}:{key}'

    # 原生会话头（X-Conversation-ID）：正文没给任何会话键时才用。客户端本来
    # 每轮都带同一个值，不需要它改请求体。
    header_name, header_value = requestctx.native_session()
    if header_name:
        key = _key_text(header_value)
        if key:
            return f'header.{header_name}:{key}'

    messages = body.get('messages')
    if isinstance(messages, list):
        for message in messages:
            if not isinstance(message, dict) or message.get('role') != 'user':
                continue
            text = _content_text(message.get('content')).strip()
            if text:
                digest = hashlib.sha256(text.encode('utf-8', 'ignore')).hexdigest()
                return f'messages:{digest[:32]}'
    return ''


def content_key(body: object) -> str:
    """**不看显式会话 id**，只按会话内容派生一个稳定键。

    用在显式键未命中时的兜底：有些客户端每轮都换一个 `prompt_cache_key`
    （或把随机串塞进去），只按显式键选路会让同一段对话退化成纯轮询，每轮都
    换成员、前缀缓存全部作废。这里用「instructions / system + 首条 user」做
    内容指纹——后续轮次只在末尾追加消息，这个前缀不变，因此跨请求稳定。

    与 `affinity_key` 的 `messages:` 回落不同：它把 system / instructions
    也算进去，命中范围更窄，不容易把不同系统提示的会话混在一起。

    取不到内容时返回空串（调用方按普通选路处理）。
    """
    if not isinstance(body, dict):
        return ''
    parts: list[str] = []
    instructions = body.get('instructions')
    if isinstance(instructions, str) and instructions.strip():
        parts.append('instructions:' + instructions.strip())

    seen_user = False
    messages = body.get('messages')
    if isinstance(messages, list):
        for message in messages:
            if not isinstance(message, dict):
                continue
            role = message.get('role')
            text = _content_text(message.get('content')).strip()
            if not text:
                continue
            if role in ('system', 'developer'):
                parts.append(f'{role}:{text}')
            elif role == 'user':
                parts.append(f'user:{text}')
                seen_user = True
            if seen_user:
                break
    if not parts:
        return ''
    digest = hashlib.sha256('\n'.join(parts).encode('utf-8', 'ignore')).hexdigest()
    return f'content:{digest[:32]}'


def header_key(value: str) -> str:
    """把会话键转成能安全放进 HTTP 头（ASCII）的值。

    `affinity_key()` 的短键原样保留，因此可能是中文或带控制字符（客户端直接
    给了这样的 `prompt_cache_key`）。HTTP 头只接受 ASCII 可见字符，这类键改成
    定长哈希——稳定性不变，只是不再可读。空键返回空串。
    """
    if not value:
        return ''
    try:
        value.encode('ascii')
    except UnicodeEncodeError:
        safe = False
    else:
        safe = all(0x20 <= ord(ch) < 0x7f for ch in value)
    if safe:
        return value
    digest = hashlib.sha256(value.encode('utf-8', 'ignore')).hexdigest()
    return f'sha256:{digest[:32]}'


class SessionAffinity:
    """「会话键 → 目标」的绑定表，带滑动 TTL 与容量上限。

    目标是什么由调用方决定（组合成员键 / Trae 账号 uid）。`get()` 会顺带把
    活跃会话的到期时间往后推；目标被停用或失败切换成功时调用方 `bind()` 改绑，
    目标彻底不可用时 `unbind()`。只想判断「当前绑的是谁」、又不希望制造一次
    命中续期时用 `peek()`。

    加锁是为了兼容「同一进程里多个事件循环 / 线程」的部署形态：表操作只有
    dict 读写，锁的代价可以忽略。
    """

    def __init__(self, ttl: float = AFFINITY_TTL,
                 max_entries: int = AFFINITY_MAX) -> None:
        self.ttl = ttl
        self.max_entries = max_entries
        self._bindings: dict[str, tuple[str, float]] = {}
        self._lock = threading.Lock()

    def set_ttl(self, ttl: float) -> None:
        """改绑定的滑动 TTL（秒）。平台设置里可调，下一次请求就生效。

        只影响**之后**的续期 / 新绑定：已存在的绑定在下一次 `get()` 时按新
        TTL 续期，不会把内存里那条记录的绝对到期时间改掉——那需要遍历整张表，
        而「最多晚一个 TTL 才收紧」在实际使用中无害。
        """
        with self._lock:
            self.ttl = max(0.0, float(ttl))

    def get(self, key: str) -> str | None:
        """取绑定的目标；过期返回 None，命中则续期（滑动窗口）。"""
        if not key:
            return None
        now = time.monotonic()
        with self._lock:
            item = self._bindings.get(key)
            if item is None:
                return None
            target, expires = item
            if expires <= now:
                self._bindings.pop(key, None)
                return None
            self._bindings[key] = (target, now + self.ttl)
            return target

    def peek(self, key: str) -> str | None:
        """取绑定的目标但**不续期**：用于判断「当前绑的是谁」，不制造命中。"""
        if not key:
            return None
        now = time.monotonic()
        with self._lock:
            item = self._bindings.get(key)
            if item is None:
                return None
            target, expires = item
            if expires <= now:
                self._bindings.pop(key, None)
                return None
            return target

    def bind(self, key: str, target: str) -> None:
        if not key or not target:
            return
        now = time.monotonic()
        with self._lock:
            self._bindings[key] = (target, now + self.ttl)
            if len(self._bindings) > self.max_entries:
                self._prune(now)

    def unbind(self, key: str) -> None:
        if not key:
            return
        with self._lock:
            self._bindings.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._bindings.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._bindings)

    def _prune(self, now: float) -> None:
        """超上限时先清过期、再按最早到期淘汰（调用方必须已持锁）。"""
        for key in [k for k, (_, expires) in self._bindings.items()
                    if expires <= now]:
            self._bindings.pop(key, None)
        overflow = len(self._bindings) - self.max_entries
        if overflow <= 0:
            return
        for key, _ in sorted(self._bindings.items(),
                             key=lambda item: item[1][1])[:overflow]:
            self._bindings.pop(key, None)
