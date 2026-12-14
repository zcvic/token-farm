"""OpenAI 兼容网关的通用协议层。

BAILU / MoBook / Meoo / Tabbit / AStudio 的对话端点形状基本一致（`POST
<base>/chat/completions`，Bearer 或 Cookie 鉴权，SSE 透传），差异只在「凭什么
鉴权」和「要补哪些头」。这里提供：

  · `send_json` / `send_stream`：一次请求的公共收尾（状态码映射、非 SSE 兜底）；
  · `response_error`：HTTP 状态 → `PlatformError`（401 / 402 / 429 / 5xx）；
  · `error_text`：从各种错误信封里取一句人话。

平台自己的 `client.py` 只拼请求头与地址。
"""
from __future__ import annotations

import json
import re
from typing import Any

import httpx

from .. import config
from .base import PlatformError


# 上游错误体经常被原样拼进账号卡片 / magpie 日志，可能把请求自己的令牌回显出来。
# 这里统一遮住令牌形状的串（JWT、Bearer、token=…、sk-…），只保留诊断字段
# （plugins#2342 / #2423）。显式传入的 secrets 由 `mask_secrets` 逐值替换。
_SECRET_RE = re.compile(
    r'(eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9._-]{10,}[A-Za-z0-9._-]*'
    r'|Bearer\s+[A-Za-z0-9._~+/-]{12,}'
    r'|(?:uaa[-_]?token|refresh[-_]?token|access[-_]?token|id[-_]?token)'
    r'\s*[=:]\s*[A-Za-z0-9._~+/-]{12,}'
    r'|sk-[A-Za-z0-9-]{8,})',
    re.IGNORECASE,
)

_HTML_SCRIPT_RE = re.compile(r'<(script|style)[^>]*>.*?</\1>', re.IGNORECASE | re.DOTALL)
_HTML_TAG_RE = re.compile(r'<[^>]*>')


def mask_secrets(text: object, *secrets: object) -> str:
    """遮住应答里的凭据：显式 secrets（整串 / Cookie 每个值）+ 令牌形状串。"""
    out = str(text or '')
    for secret in secrets:
        for part in str(secret or '').split(';'):
            value = part.split('=', 1)[1].strip() if '=' in part else part.strip()
            if len(value) >= 8:
                out = out.replace(value, '***')
    return _SECRET_RE.sub('***', out)


def body_said(text: object, *, secrets: tuple[object, ...] = (),
              max_len: int = 200) -> str:
    """失败应答正文的一句话：HTML 去标签、空白折叠、遮凭据、按字数封顶。

    空 body 返回空串——调用方据此保留原来的固定文案。非 JSON 的错误页（nginx /
    Cloudflare）以前会整段 HTML 塞进错误消息，现在只留前几句话。
    """
    raw = str(text or '').strip()
    if not raw:
        return ''
    # 错误信封优先取它自己的 message / msg / desc；没有才退回正文开头。
    if raw[:1] in '{[':
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        said = error_text(parsed, '') if parsed is not None else ''
        if said:
            raw = said
    head = raw[:16384]
    if head.lstrip().startswith('<'):
        head = _HTML_SCRIPT_RE.sub(' ', head)
        head = _HTML_TAG_RE.sub(' ', head)
    said = re.sub(r'\s+', ' ', mask_secrets(head, *secrets)).strip()
    if len(said) > max_len:
        said = said[:max_len].rstrip() + '…'
    return said


def field_said(value: object, *, secrets: tuple[object, ...] = (),
               max_len: int = 200) -> str:
    """JSON 信封里的一句 message/msg/desc：折叠空白、遮凭据、封顶。"""
    if not isinstance(value, str):
        return ''
    said = re.sub(r'\s+', ' ', mask_secrets(value, *secrets)).strip()
    if len(said) > max_len:
        said = said[:max_len].rstrip() + '…'
    return said


def selected_proxy(proxy: str | None) -> str:
    """`None` = 全局代理，`''` = 强制直连。"""
    if proxy is None:
        return config.effective_http_proxy()
    return str(proxy).strip()


def json_or_none(response: httpx.Response) -> object:
    text = response.text
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def error_text(payload: object, fallback: str) -> str:
    if isinstance(payload, dict):
        error = payload.get('error')
        if isinstance(error, dict):
            for key in ('message', 'msg', 'detail', 'desc'):
                if error.get(key):
                    return str(error[key])
        if isinstance(error, str) and error.strip():
            return error
        detail = payload.get('detail')
        if isinstance(detail, dict):
            for key in ('message', 'msg'):
                if detail.get(key):
                    return str(detail[key])
        elif isinstance(detail, str) and detail.strip():
            return detail
        for key in ('message', 'msg', 'desc', 'error_description'):
            if payload.get(key):
                return str(payload[key])
    if isinstance(payload, list) and payload:
        return error_text(payload[0], fallback)
    return fallback


def retry_after(response: httpx.Response) -> int | None:
    raw = response.headers.get('retry-after')
    if not raw:
        return None
    try:
        return max(0, int(float(raw)))
    except (TypeError, ValueError):
        return None


def response_error(response: httpx.Response, text: str,
                   payload: object = None, *,
                   secrets: tuple[object, ...] = ()) -> PlatformError:
    """HTTP 状态 → `PlatformError`。

    401 / 403 = 凭据失效（换号不冷却）；
    402 = 额度 / 余额不足；
    429 = 限流（带 `retry_after`）；
    5xx = 上游故障。

    `secrets` 是请求自己带的凭据（token / Cookie / API Key）：上游错误页若回显，
    错误消息里会遮掉（plugins#2342 / #2423）。正文里的 HTML 也会被去掉。
    """
    fallback = body_said(text, secrets=secrets) \
        or f'上游 HTTP {response.status_code}'
    message = error_text(payload, fallback)
    message = body_said(message, secrets=secrets) or fallback
    status = response.status_code
    if status in (401, 403):
        return PlatformError(message, status=401, code='login_expired',
                             payload=payload)
    if status == 402:
        return PlatformError(message, status=402, code='credits_exhausted',
                             payload=payload)
    if status == 429:
        return PlatformError(message, status=429, code='rate_limited',
                             retry_after=retry_after(response), payload=payload)
    if status >= 500:
        return PlatformError(message, status=502, code='upstream_error',
                             payload=payload)
    return PlatformError(message, status=status, code='bad_request',
                         payload=payload)


def network_error(label: str, exc: Exception) -> PlatformError:
    return PlatformError(f'连接 {label} 失败：{exc}', status=502,
                         code='network_error')


async def post_json(url: str, *, headers: dict[str, str], body: dict,
                    proxy: str | None, timeout: float, lane: str,
                    label: str) -> tuple[httpx.Response, object]:
    """POST 一份 JSON，返回 `(响应, 解析后的 body)`；4xx/5xx 抛 `PlatformError`。"""
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=selected_proxy(proxy), lane=lane) as client:
            response = await client.post(
                url, headers=headers,
                content=json.dumps(body, ensure_ascii=False).encode('utf-8'))
    except httpx.HTTPError as exc:
        raise network_error(label, exc) from exc
    payload = json_or_none(response)
    if response.status_code >= 400:
        raise response_error(response, response.text, payload)
    return response, payload


async def get_json(url: str, *, headers: dict[str, str], proxy: str | None,
                   timeout: float, lane: str, label: str) -> object:
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=selected_proxy(proxy), lane=lane) as client:
            response = await client.get(url, headers=headers)
    except httpx.HTTPError as exc:
        raise network_error(label, exc) from exc
    payload = json_or_none(response)
    if response.status_code >= 400:
        raise response_error(response, response.text, payload)
    return payload


async def open_stream(url: str, *, headers: dict[str, str], body: dict,
                      proxy: str | None, idle_timeout: float, lane: str,
                      label: str, connect_timeout: float = 10) -> httpx.Response:
    """流式 POST：返回**未读取**的上游响应，调用方负责关闭。

    上游正常回 `text/event-stream`；凭证 / 额度出问题时可能回 200 + JSON。
    照原样透传会把 JSON 当 SSE 发出去，所以非 SSE 在这里一次性读完并按错误归类。
    """
    try:
        async with config.http_client(
                httpx.Timeout(idle_timeout, connect=connect_timeout),
                proxy=selected_proxy(proxy), lane=lane) as client:
            request = client.build_request(
                'POST', url, headers=headers,
                content=json.dumps(body, ensure_ascii=False).encode('utf-8'))
            response = await client.send(request, stream=True)
    except httpx.HTTPError as exc:
        raise network_error(label, exc) from exc
    if response.status_code >= 400:
        text = (await response.aread()).decode('utf-8', errors='replace')
        await response.aclose()
        payload: Any = None
        try:
            payload = json.loads(text) if text else None
        except ValueError:
            payload = None
        raise response_error(response, text, payload)
    ctype = str(response.headers.get('content-type') or '').lower()
    if 'text/event-stream' not in ctype and 'stream' not in ctype:
        text = (await response.aread()).decode('utf-8', errors='replace')
        await response.aclose()
        payload = None
        try:
            payload = json.loads(text) if text else None
        except ValueError:
            payload = None
        raise PlatformError(
            error_text(payload, text[:200] or '对话接口未返回 SSE'),
            status=502, code='bad_upstream', payload=payload)
    return response


async def chat_json(url: str, *, headers: dict[str, str], body: dict,
                    proxy: str | None, timeout: float, lane: str,
                    label: str) -> dict:
    """非流式对话，返回上游 JSON 对象。"""
    _, payload = await post_json(url, headers=headers, body=body,
                                 proxy=proxy, timeout=timeout, lane=lane,
                                 label=label)
    if not isinstance(payload, dict):
        raise PlatformError(f'{label} 对话响应形状异常', status=502,
                            code='bad_upstream', payload=payload)
    return payload
