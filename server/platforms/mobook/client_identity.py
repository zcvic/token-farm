"""MoBook 对话客户端身份：对齐官方桌面端内置 DSH 的请求形状。

参考 magpie-community/plugins `packages/mobook/client-identity.mjs`（2026-12-24 实测）：
墨宝边缘会按 User-Agent 拦截第三方网关——UA 里带 `magpie/` 的 POST 一律 405。
官方桌面客户端发给模型供应商的对话请求只带 DSH attribution UA、最少的头和
pi-ai openai-completions 字段集；账号 API Key 配置里的 baseUrl（autoroute）也
只允许墨宝自己的 https 端点。
"""
from __future__ import annotations

import math
import os
from urllib.parse import urlsplit

DSH_PRODUCT = 'deepseek-harness'
DSH_URL = 'https://github.com/deepseek-ai/deepseek-harness'
DSH_VERSION = '0.3.0-rc.2'
DSH_PROFILE = 'mobook'

_ALLOWED_HOSTS = ('mobook.me', 'shuwenda.com')


def client_user_agent(version: object = None, profile: object = DSH_PROFILE) -> str:
    raw = version if version is not None else os.environ.get('MOBOOK_CLIENT_DSH_VERSION', DSH_VERSION)
    v = str(raw or '').strip() or DSH_VERSION
    base = f'{DSH_PRODUCT}/{v} (+{DSH_URL})'
    suffix = str(profile or '').strip()
    return f'{base} dsh-profile/{suffix}' if suffix else base


def chat_headers(api_key: str, *, stream: bool = False,
                 user_agent: str | None = None) -> dict[str, str]:
    """只带官方客户端会发的头；调用方带来的 magpie UA 等一律不转发。"""
    return {
        'authorization': f'Bearer {api_key}',
        'content-type': 'application/json',
        'accept': 'text/event-stream' if stream else 'application/json',
        'user-agent': user_agent or client_user_agent(),
    }


def _positive_number(value: object) -> int | float | None:
    if isinstance(value, bool) or value is None or value == '':
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return int(number) if number.is_integer() else number


def chat_body(payload: object) -> dict:
    """把请求体投影成官方客户端 openai-completions 的字段集（不原地改调用方）。"""
    src = payload if isinstance(payload, dict) else {}
    body: dict = {}
    if 'model' in src:
        body['model'] = src['model']
    if isinstance(src.get('messages'), list):
        body['messages'] = src['messages']
    body['stream'] = src.get('stream') is True
    if body['stream']:
        body['stream_options'] = {'include_usage': True}
    body['store'] = False
    max_tokens = src.get('max_completion_tokens')
    if max_tokens is None:
        max_tokens = src.get('max_tokens')
    number = _positive_number(max_tokens)
    if number is not None:
        body['max_completion_tokens'] = number
    if 'temperature' in src:
        body['temperature'] = src['temperature']
    if isinstance(src.get('tools'), list) and src['tools']:
        body['tools'] = src['tools']
    if 'tool_choice' in src:
        body['tool_choice'] = src['tool_choice']
    if 'stop' in src:
        body['stop'] = src['stop']
    effort = src.get('reasoning_effort')
    if isinstance(effort, str) and effort:
        body['reasoning_effort'] = effort
    return body


def normalize_base_url(value: object) -> str:
    """只接受墨宝自己的 https 端点（mobook.me / shuwenda.com 及子域）。"""
    text = str(value or '').strip()
    if not text:
        return ''
    try:
        url = urlsplit(text)
        port = url.port
    except ValueError:
        return ''
    if url.scheme != 'https' or url.username or url.password or url.query or url.fragment:
        return ''
    host = (url.hostname or '').lower()
    if not any(host == root or host.endswith('.' + root) for root in _ALLOWED_HOSTS):
        return ''
    netloc = host + (f':{port}' if port else '')
    return (f'https://{netloc}{url.path or ""}').rstrip('/')
