"""请求级上下文：`X-Request-Id` 的生成、透传与读取。

## 为什么需要它

一次调用出问题时，用户能给的往往只有「刚才那次失败」和一张截图。没有请求 ID
时，排查要在网关日志、请求日志、上游账号日志之间靠**时间 + 模型名**去猜；
并发一高就基本对不上。有了 ID，用户把响应头里的值发过来，就能直接定位到
`request_logs` 的那一行。

## 为什么用纯 ASGI 中间件而不是 `@app.middleware('http')`

函数式中间件（`BaseHTTPMiddleware`）在 `call_next` 返回时就把上下文收掉了，
而流式响应的生成器是在**那之后**才逐帧执行的。网关记账写在流式生成器的
`finally` 里 —— 用函数式中间件会读到空的上下文，流式请求的 `request_id`
全部丢失。纯 ASGI 包装器在整个响应（含流式 body）发送完毕后才退出，因此
上下文覆盖完整生命周期，同步路由（线程池）也能通过 contextvar 副本读到。

## 安全

只接受**看起来像 ID** 的入站值（8-128 位 `[A-Za-z0-9._-]`）。把任意字符串
原样回显到响应头有两个风险：头注入（换行）与日志污染（超长 / 伪造格式）。
不合规时**静默重新生成**，不报错 —— 客户端自定义 ID 只是便利，不是契约。
"""
from __future__ import annotations

import re
import uuid
from contextvars import ContextVar

HEADER = 'X-Request-Id'

# 反向代理 / 客户端常带这些头；按优先级取第一个合法的。
_INBOUND_HEADERS = (
    'x-request-id',
    'x-correlation-id',
    'x-trace-id',
)

_VALID = re.compile(r'^[A-Za-z0-9._-]{8,128}$')

_current: ContextVar[str] = ContextVar('request_id', default='')


def new_id() -> str:
    """生成一个新的请求 ID。用随机串而不是自增/时间：跨进程也不会撞。"""
    return uuid.uuid4().hex


def sanitize(value: object) -> str:
    """入站 ID 合法则沿用，否则返回空串（由调用方决定是否重新生成）。"""
    text = str(value or '').strip()
    return text if _VALID.match(text) else ''


def sanitize_or_new(value: object) -> str:
    return sanitize(value) or new_id()


def current() -> str:
    """当前请求的 ID；不在请求上下文中（定时任务、脚本）时为空串。"""
    return _current.get()


# ── 密钥的「优先账号」────────────────────────────────────
#
# 一次请求里可能需要往**好几个**上游发子请求（组合成员、网关的多次尝试），
# 而它们的转发头都由 `wbforward.upstream_headers` 构造。把「优先账号」放进
# contextvar，就不必把 key 一路透传到每个调用点——漏传一处就会出现「主路径
# 生效、组合路径不生效」这种只有用户能发现的漂移。
#
# 这个值来自已通过鉴权的密钥（不是客户端请求头），且只在本请求的上下文中
# 存在；渲染成出站头之前再按 HTTP 头的可接受字符集过滤一遍，避免把坏数据
# 变成 httpx 的编码异常（那会被报成「上游不可用」，误导排查方向）。
PREFERRED_ACCOUNT_HEADER = 'X-Preferred-Account'
_PREFERRED_ACCOUNT_MAX = 128

_preferred_account: ContextVar[str] = ContextVar('preferred_account', default='')


def set_preferred_account(uid: object) -> None:
    """记录本请求应该优先消耗哪个上游账号的积分（空 / 非法 = 不指定）。"""
    text = str(uid or '').strip()
    if len(text) > _PREFERRED_ACCOUNT_MAX:
        text = ''
    elif text and not all(0x21 <= ord(ch) <= 0x7e for ch in text):
        text = ''
    _preferred_account.set(text)


def preferred_account() -> str:
    """本请求的优先账号 uid；没有指定时为空串。"""
    return _preferred_account.get()


# ── 原生会话头（X-Conversation-ID）──────────────────────────
#
# WorkBuddy / CodeBuddy 官方客户端的多轮请求用 `X-Conversation-ID` 标记会话
# （每轮另带 `X-Conversation-Request-ID`，不能拿来当会话）。这个头比请求体里的
# `prompt_cache_key` 更贴近真实会话，且客户端本来就会发。会话亲和的调用点散落在
# 组合与十几个平台适配器里，逐处透传既容易漏也会漂移，所以放在请求上下文里
# 统一取：`session_affinity.affinity_key` 在正文的显式键都没有时读它。
#
# 只认这一个头（本期需求）：其余 `x-session-id` 之类在客户端之间语义不一，
# 有的是每请求随机值，贸然采用会让「同一段对话」退化成每轮重新选路。
NATIVE_SESSION_HEADER = 'x-conversation-id'
_SESSION_MAX = 4096

# (头名, 值)；空元组 = 本请求没有原生会话头。头名保留下来只为了在选择理由 /
# 日志里说清「这个键是哪来的」。
_native_session: ContextVar[tuple[str, str]] = ContextVar(
    'native_session', default=('', ''))


def native_session_from(headers: dict[str, str]) -> tuple[str, str]:
    """从入站头里取 `(头名, 值)`；空 / 含控制字符（日志注入）/ 过长一律当没给。"""
    value = headers.get(NATIVE_SESSION_HEADER)
    text = value.strip() if isinstance(value, str) else ''
    if not text or len(text) > _SESSION_MAX:
        return '', ''
    if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in text):
        return '', ''
    return NATIVE_SESSION_HEADER, text


def set_native_session(name: str, value: str) -> object:
    """写入本请求的原生会话键，返回可用于恢复的 token。"""
    return _native_session.set((name, value) if name and value else ('', ''))


def native_session() -> tuple[str, str]:
    """本请求的原生会话 `(头名, 值)`；没有时为空元组。"""
    return _native_session.get()


class RequestIdMiddleware:
    """纯 ASGI 中间件：生成/透传 ID、写入响应头、供给 contextvar。"""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get('type') != 'http':
            await self.app(scope, receive, send)
            return

        headers = {
            key.decode('latin-1').lower(): value.decode('latin-1')
            for key, value in (scope.get('headers') or [])
        }
        # 会话头与请求 ID 同一层：流式生成器收尾记账 / 选路时上下文仍然有效。
        session_token = set_native_session(*native_session_from(headers))
        rid = ''
        for name in _INBOUND_HEADERS:
            rid = sanitize(headers.get(name))
            if rid:
                break
        rid = rid or new_id()

        # 让路由 / 依赖也能直接拿到（例如未来在审计里附带 ID），但记账不依赖它：
        # 记账统一走 contextvar，流式收尾时仍然有效。
        scope.setdefault('state', {})['request_id'] = rid
        token = _current.set(rid)

        async def send_with_header(message):
            if message.get('type') == 'http.response.start':
                raw = message.setdefault('headers', [])
                # 覆盖而不是追加：某些代理链路会带一个空的同名头，重复会让
                # 客户端 / 网关取到错的那个。
                raw[:] = [(k, v) for k, v in raw
                          if k.lower() != HEADER.lower().encode('latin-1')]
                raw.append((HEADER.encode('latin-1'), rid.encode('latin-1')))
            await send(message)

        try:
            await self.app(scope, receive, send_with_header)
        finally:
            _current.reset(token)
            _native_session.reset(session_token)
