"""Runable 上游协议层（网页会话 token + 自定义 SSE）。

边界与其它平台一致：本模块只做「协议翻译」，不含选号、冷却、会话粘性；
那些策略在 `adapter.py`。

只有一条链路：

  · `POST /api/chat/text` —— 自定义事件流。请求体是压平后的单条文本，
    响应是 `text-delta` / `reasoning-delta` / `finish` / `error` 事件。

代理口径与项目其余部分一致：`None` = 用全局代理，`''` = 强制直连
（`trust_env=False`，不读环境代理）。
"""
from __future__ import annotations

import json
from typing import Any, AsyncIterator

import httpx

from ... import config
from ..base import PlatformError
from . import constants as C

__all__ = ['open_chat', 'iter_events', 'parse_error', 'response_error']


# ── 通用 ────────────────────────────────────────────────────
def _selected_proxy(proxy: str | None) -> str:
    if proxy is None:
        return config.effective_http_proxy()
    return str(proxy).strip()


def _headers(token: str) -> dict[str, str]:
    return {
        'Authorization': f'Bearer {token}',
        'Content-Type': 'application/json',
        'Accept': 'text/event-stream',
        'Origin': C.ORIGIN,
        'Referer': C.REFERER,
        'User-Agent': C.UA,
        'x-runable-device': C.DEVICE,
    }


def _json(response: httpx.Response) -> object:
    text = response.text
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _error_text(payload: object, fallback: str) -> str:
    if isinstance(payload, dict):
        error = payload.get('error')
        if isinstance(error, dict):
            for key in ('message', 'msg', 'detail'):
                if error.get(key):
                    return str(error[key])
        for key in ('message', 'msg', 'detail', 'errorText'):
            if payload.get(key):
                return str(payload[key])
    return fallback


def parse_error(payload: object) -> str:
    """上游错误体里的稳定错误码（如果有）。"""
    if not isinstance(payload, dict):
        return ''
    error = payload.get('error')
    if isinstance(error, dict):
        return str(error.get('code') or error.get('type') or '').strip()
    return str(payload.get('code') or '').strip()


def _retry_after(response: httpx.Response) -> int | None:
    raw = response.headers.get('retry-after')
    if not raw:
        return None
    try:
        return max(0, int(float(raw)))
    except (TypeError, ValueError):
        return None


def response_error(response: httpx.Response, text: str,
                   payload: object = None) -> PlatformError:
    """把上游状态码映射成适配器认识的状态码。

    401 = 会话过期（冻 6 小时）；402 = 额度耗尽（冻 1 小时）；403 = 被拒
    （冻 10 分钟）；429 = 限流（冻 60 秒）。这四类都值得换号重试。
    400 是请求本身写错（模型 / 长度），不换号。
    """
    message = _error_text(payload, text[:200] or f'上游 HTTP {response.status_code}')
    status = response.status_code
    if status == 401:
        return PlatformError(message, status=401, code='login_expired',
                             payload=payload)
    if status == 402:
        return PlatformError(message, status=402, code='credits_exhausted',
                             payload=payload)
    if status == 403:
        return PlatformError(message, status=403, code='request_denied',
                             payload=payload)
    if status == 429:
        return PlatformError(message, status=429, code='rate_limited',
                             retry_after=_retry_after(response), payload=payload)
    if status >= 500:
        return PlatformError(message, status=502, code='upstream_error',
                             payload=payload)
    return PlatformError(message, status=status, code='bad_request',
                         payload=payload)


def _network_error(exc: Exception) -> PlatformError:
    return PlatformError(f'连接 Runable 失败：{exc}', status=502,
                         code='network_error')


# ── 对话 ────────────────────────────────────────────────────
async def open_chat(token: str, payload: dict, *, proxy: str | None = None,
                    idle_timeout: float = C.CHAT_IDLE_TIMEOUT,
                    connect_timeout: float = C.CONNECT_TIMEOUT) -> httpx.Response:
    """发起一次对话，返回**未读取**的上游响应（调用方负责关闭）。

    上游正常情况下回 `text/event-stream`；凭证 / 额度出问题时回 HTTP 4xx +
    JSON。非 SSE 的 200 也按上游异常处理——把一段 JSON 当事件流发给客户端，
    只会得到一条「成功但空白」的响应。
    """
    key = str(token or '').strip()
    if not key:
        raise PlatformError('Runable 账号缺少会话 token', status=401,
                            code='login_expired')
    try:
        async with config.http_client(
                httpx.Timeout(idle_timeout, connect=connect_timeout),
                proxy=_selected_proxy(proxy), lane='runable') as client:
            request = client.build_request(
                'POST', C.BASE_URL + C.CHAT_PATH, headers=_headers(key),
                content=json.dumps(payload, ensure_ascii=False).encode('utf-8'))
            response = await client.send(request, stream=True)
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc

    if response.status_code >= 400:
        text = (await response.aread()).decode('utf-8', errors='replace')
        await response.aclose()
        try:
            payload_obj: Any = json.loads(text) if text else None
        except ValueError:
            payload_obj = None
        raise response_error(response, text, payload_obj)

    ctype = str(response.headers.get('content-type') or '').lower()
    if 'text/event-stream' not in ctype:
        text = (await response.aread()).decode('utf-8', errors='replace')
        await response.aclose()
        try:
            payload_obj = json.loads(text) if text else None
        except ValueError:
            payload_obj = None
        # 200 + JSON 往往是上游用 JSON 报错（或网关换了协议）；尽量把原文带出来。
        raise PlatformError(
            _error_text(payload_obj, text[:200] or '对话接口未返回 SSE'),
            status=502, code='bad_upstream', payload=payload_obj)
    return response


def _parse_event(text: str) -> dict | None:
    raw = text.strip()
    if not raw or raw == '[DONE]':
        return None
    try:
        obj = json.loads(raw)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


async def iter_events(response: httpx.Response) -> AsyncIterator[dict]:
    """把上游事件流读成帧 dict。

    逐行解析 `data:`；单行就是完整 JSON 时立刻产出（不依赖空行分隔）。解析
    失败（JSON 被拆成多行）才累积到下一空行——与参考实现的逐行读取兼容，
    也容忍上游偶发把 JSON 分行。
    """
    buffer: list[str] = []
    async for line in response.aiter_lines():
        stripped = line.strip()
        if stripped == '':
            if not buffer:
                continue
            obj = _parse_event('\n'.join(buffer))
            buffer = []
            if obj is not None:
                yield obj
            continue
        if stripped.startswith((':', 'event:', 'id:', 'retry:')):
            continue
        if stripped.startswith('data:'):
            payload = stripped[5:].strip()
            if payload == '[DONE]':
                if buffer:
                    obj = _parse_event('\n'.join(buffer))
                    buffer = []
                    if obj is not None:
                        yield obj
                return
            obj = _parse_event(payload)
            if obj is not None:
                if buffer:
                    pending = _parse_event('\n'.join(buffer))
                    buffer = []
                    if pending is not None:
                        yield pending
                yield obj
            elif payload:
                buffer.append(payload)
    if buffer:
        obj = _parse_event('\n'.join(buffer))
        if obj is not None:
            yield obj
