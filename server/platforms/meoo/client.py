"""Meoo（秒悟）上游协议层（个人 AK + 项目 AK + 网页 Cookie）。

边界与其它平台一致：本模块只做「协议翻译」，不含选号、冷却、会话粘性；那些
策略在 `adapter.py`。

三条链路：

  · **模型网关**（`api.meoo.host/meoo-ai/compatible-mode/v1`，**项目 AK**）：
    OpenAI 兼容对话 + 模型目录。单请求体有 1 MiB 硬上限，这里按字节预算分级
    裁剪（先删历史图片，再掐长单条，最后才丢最旧消息），并在 413 时再压一半
    重试一次。
  · **CLI 兼容通道**（`meoo.com/open/v1/cli-compat`，个人 AK）：身份、积分、
    项目开通（项目 AK 的来源）。
  · **网页侧**（`meoo.com`，Cookie）：每日登录积分（签到）。设备授权不返回
    Cookie，所以它只是可选补充凭证。
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import re
import time
from typing import Any, AsyncIterator
from urllib.parse import quote

import httpx

from ... import config
from .. import openai_gateway as gw
from ..base import PlatformError
from . import catalog, constants as C

__all__ = ['chat', 'open_chat', 'fetch_models', 'fetch_identity', 'fetch_points',
           'ensure_project_ak', 'daily_login', 'point_grants', 'fit_body',
           'select_project_candidates', 'usable_projects',
           'half_made_projects', 'frozen_projects', 'default_project_of']


# ── 通用请求 ────────────────────────────────────────────────
def _bearer(api_key: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    return {'Authorization': f'Bearer {api_key}', **C.CLIENT_HEADERS,
            **(extra or {})}


def _web_headers(cookie: str) -> dict[str, str]:
    return {'Cookie': cookie, 'Accept': 'application/json',
            'Referer': f'{C.ORIGIN}/', 'User-Agent': C.UA}


def _expired(message: str = 'Meoo 登录已失效，请重新授权') -> PlatformError:
    return PlatformError(message, status=401, code='login_expired')


async def _web_get(path: str, cookie: str, *, proxy: str | None,
                   timeout: float) -> tuple[httpx.Response, object]:
    """网页 Cookie GET；401 / 403 / 3xx 一律当掉登录（重定向到登录页）。"""
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=gw.selected_proxy(proxy), lane='meoo') as client:
            response = await client.get(C.ORIGIN + path,
                                        headers=_web_headers(cookie))
    except httpx.HTTPError as exc:
        raise gw.network_error('Meoo 网页接口', exc) from exc
    if response.status_code in (401, 403):
        raise _expired('Meoo 网页 Cookie 已失效，请补充新 Cookie')
    if 300 <= response.status_code < 400:
        raise _expired('Meoo 网页 Cookie 已失效（被重定向到登录页），请补充新 Cookie')
    payload = gw.json_or_none(response)
    if response.status_code >= 400:
        raise gw.response_error(response, response.text, payload,
                                secrets=(cookie,))
    return response, payload


# ── 模型网关（项目 AK）─────────────────────────────────────
#: 单条消息的软上限：超过就掐头去尾。整条丢老消息之前先做这一步，避免一条
#: 大段工具输出把整段历史都挤掉（参考仓 meoo 0.1.3 的 body-shrink）。
MAX_MESSAGE_BYTES = 48 * 1024
TRUNC_NOTE = '\n…[本条消息过长，已截断（Meoo 网关单请求上限）]…\n'
IMAGE_OMIT_NOTE = '[图片已省略：Meoo 网关请求体上限]'
HISTORY_NOTE = '[更早的对话因 Meoo 网关请求体上限被省略]'


def _byte_len(text: object) -> int:
    return len(str(text if text is not None else '').encode('utf-8'))


def _slice_bytes(text: str, max_bytes: int, *, from_end: bool = False) -> str:
    """按 UTF-8 字节切前缀/后缀，不切开码点（中文 3 字节、emoji 4 字节）。

    切点落在码点中间时，`decode(errors='ignore')` 会丢掉那几个残字节——正好
    是我们想要的「宁可少一个字，也不发半个码点」。
    """
    if max_bytes <= 0 or not text:
        return ''
    raw = text.encode('utf-8')
    if len(raw) <= max_bytes:
        return text
    chunk = raw[-max_bytes:] if from_end else raw[:max_bytes]
    return chunk.decode('utf-8', 'ignore')


def _head_tail_bytes(text: str, limit: int) -> str:
    """掐头去尾：保 60% 头 + 40% 尾，中间放省略标记，结果不超过 limit 字节。"""
    if _byte_len(text) <= limit:
        return text
    room = max(0, limit - _byte_len(TRUNC_NOTE))
    if room <= 0:
        return _slice_bytes(text, limit)
    head = int(room * 0.6)
    tail = room - head
    return (_slice_bytes(text, head) + TRUNC_NOTE
            + (_slice_bytes(text, tail, from_end=True) if tail > 0 else ''))


def _image_part(part: object) -> bool:
    return (isinstance(part, dict)
            and part.get('type') in ('image_url', 'image'))


def _strip_images(content: object) -> object:
    if not isinstance(content, list):
        return content
    parts = [part for part in content if not _image_part(part)]
    if len(parts) == len(content):
        return content
    return parts or [{'type': 'text', 'text': IMAGE_OMIT_NOTE}]


def _elide_content(content: object, limit: int) -> object:
    if isinstance(content, str):
        return _head_tail_bytes(content, limit)
    if isinstance(content, list):
        return [{**part, 'text': _head_tail_bytes(part['text'], limit)}
                if isinstance(part, dict) and isinstance(part.get('text'), str)
                else part for part in content]
    return content


def _elide_message(message: dict) -> dict:
    """单条消息超过 `MAX_MESSAGE_BYTES` 就掐头去尾，短消息原样返回。"""
    content = message.get('content')
    if isinstance(content, str):
        if _byte_len(content) > MAX_MESSAGE_BYTES:
            return {**message,
                    'content': _head_tail_bytes(content, MAX_MESSAGE_BYTES)}
        return message
    if isinstance(content, list):
        changed = False
        parts = []
        for part in content:
            if (isinstance(part, dict) and isinstance(part.get('text'), str)
                    and _byte_len(part['text']) > MAX_MESSAGE_BYTES):
                changed = True
                parts.append({**part, 'text': _head_tail_bytes(
                    part['text'], MAX_MESSAGE_BYTES)})
            else:
                parts.append(part)
        if changed:
            return {**message, 'content': parts}
    return message


def _blank_content(content: object) -> object:
    if isinstance(content, str):
        return ''
    if isinstance(content, list):
        return [{**part, 'text': ''}
                if isinstance(part, dict) and isinstance(part.get('text'), str)
                else part for part in content]
    return content


def _size(payload: dict) -> int:
    return len(json.dumps(payload, ensure_ascii=False).encode('utf-8'))


def fit_body(payload: dict, limit: int = C.MAX_BODY_BYTES) -> dict:
    """把请求体压到字节预算内（逐级加重，每步达标就停）。

    Meoo 网关对单个请求体有 1 MiB 硬上限（超了 413），长会话（历史图片 / 大段
    工具输出 / 大 schema）序列化后轻易超过。只动 `messages`，`tools` 等字段
    永远保留——工具定义丢了 function calling 就废了。

      1. 去掉除最后一条以外消息里的图片（历史 base64 图最占地方）；
      2. 单条超过 48 KiB 的消息掐头去尾；
      3. 从最旧一端整条丢，保留开头 system 与最后一条；带 `tool_calls` 的
         assistant 连同它配对的 `tool` 结果一起丢，不留孤立的 tool 消息。
         若这些结果一直延伸到末尾，说明本轮就是「刚执行完工具」，此时停手；
      4. 连最后一条的图片也去掉（保留文字）；
      5. 兜底：按剩余字节预算精确截断所有文本，保证落进 limit。

    分级策略与省略文案来自参考仓 `magpie-community/plugins` 的
    `packages/meoo/src/body-shrink.mjs`（MIT，2026-12 核对）。
    """
    if not isinstance(payload, dict):
        return payload
    original = payload.get('messages')
    if not isinstance(original, list) or not original:
        return payload
    if _size(payload) <= limit:
        return payload
    head = original[0]
    head_count = 1 if isinstance(head, dict) and head.get('role') == 'system' else 0
    messages = [dict(m) if isinstance(m, dict) else m for m in original]

    def size_of(items: list) -> int:
        return _size({**payload, 'messages': items})

    # 1) 历史图片只留文字（最后一条不动：本轮用户可能刚发图）。
    messages = [{**m, 'content': _strip_images(m.get('content'))}
                if isinstance(m, dict) and i < len(messages) - 1 else m
                for i, m in enumerate(messages)]
    if size_of(messages) <= limit:
        return {**payload, 'messages': messages}

    # 2) 单条超长消息掐头去尾。
    messages = [_elide_message(m) if isinstance(m, dict) else m
                for m in messages]
    if size_of(messages) <= limit:
        return {**payload, 'messages': messages}

    # 3) 从最旧一端整条丢。
    while len(messages) > head_count + 1 and size_of(messages) > limit:
        drop = head_count
        dropped = messages[drop]
        calls = (dropped.get('tool_calls')
                 if isinstance(dropped, dict)
                 and dropped.get('role') == 'assistant' else None)
        ids = ({str(t.get('id')) for t in calls
                if isinstance(t, dict) and t.get('id')}
               if isinstance(calls, list) else set())
        if ids:
            nxt = drop + 1
            while (nxt < len(messages) and isinstance(messages[nxt], dict)
                   and messages[nxt].get('role') == 'tool'
                   and str(messages[nxt].get('tool_call_id') or '') in ids):
                nxt += 1
            if nxt >= len(messages):
                break
            messages = messages[:drop] + messages[nxt:]
        else:
            messages = messages[:drop] + messages[drop + 1:]

    if len(messages) < len(original):
        first = messages[0] if messages else None
        already = (head_count == 0 and isinstance(first, dict)
                   and first.get('role') == 'system'
                   and first.get('content') == HISTORY_NOTE)
        if not already:
            messages = [{'role': 'system', 'content': HISTORY_NOTE}, *messages]
    if size_of(messages) <= limit:
        return {**payload, 'messages': messages}

    # 4) 最后一条的图片也去掉。
    messages = [{**m, 'content': _strip_images(m.get('content'))}
                if isinstance(m, dict) and i == len(messages) - 1 else m
                for i, m in enumerate(messages)]
    if size_of(messages) <= limit:
        return {**payload, 'messages': messages}

    # 5) 兜底：按剩余预算精确截断所有文本。
    empty = {**payload, 'messages': [
        {**m, 'content': _blank_content(m.get('content'))}
        if isinstance(m, dict) else m for m in messages]}
    text_budget = max(0, limit - _size(empty))
    n_parts = 0
    for m in messages:
        content = m.get('content') if isinstance(m, dict) else None
        n_parts += max(1, len(content)) if isinstance(content, list) else 1
    per_part = max(1, text_budget // max(n_parts, 1))
    messages = [{**m, 'content': _elide_content(m.get('content'), per_part)}
                if isinstance(m, dict) else m for m in messages]
    return {**payload, 'messages': messages}


def _gateway_key(auth: object) -> str:
    return str((auth or {}).get('projectAk') or '').strip()


async def _resolve_gateway_key(auth: object, *, proxy: str | None) -> str:
    """取项目 AK：没有就现场开通（个人 AK → 项目 AK），并回调持久化。"""
    key = _gateway_key(auth)
    if key:
        return key
    api_key = str((auth or {}).get('apiKey') or '').strip()
    if not api_key:
        raise PlatformError('Meoo 账号还没有项目 AK，也没有个人 AK 可开通项目',
                            status=401, code='login_expired')
    auth_dict = auth if isinstance(auth, dict) else {}
    got = await ensure_project_ak(
        api_key, str(auth_dict.get('userId') or ''), proxy=proxy,
        last_project=str(auth_dict.get('project') or ''),
        default_project=str(auth_dict.get('defaultProject') or ''))
    key = str(got.get('projectAk') or '')
    if not key:
        raise PlatformError('Meoo 项目 AK 开通失败', status=502,
                            code='bad_upstream')
    auth_dict['projectAk'] = key
    callback = auth_dict.get('onProjectAk')
    if callable(callback):
        try:
            callback(key, str(got.get('project') or ''))
        except Exception:  # noqa: BLE001 —— 持久化失败不该让本次对话失败
            pass
    return key


def _chat_body(payload: dict) -> dict:
    """网关请求体：补默认 model 再按预算裁剪。

    Meoo 上游对空 `model` 会回 400「model 不能为空」；正常调用由
    `GatewayAdapter.chat_body` 注入，这里再兜一层，覆盖直接调用本模块的路径。
    """
    body = dict(payload or {})
    model = str(body.get('model') or '').strip()
    if not model:
        body['model'] = C.DEFAULT_MODEL
    return fit_body(body)


def _gateway_headers(key: str, *, stream: bool) -> dict[str, str]:
    """网关 JSON 请求头：显式声明 JSON 并带 UA。

    `post_json` / `open_stream` 用 `content=` 发送字节，httpx 不会自动补
    `Content-Type`；Meoo 网关据此解析 body，缺失时可能读不到 `model` 而回
    400「model 不能为空」。与 BAILU / MoBook / AStudio 对齐。
    """
    return {**_bearer(key), 'Accept': 'text/event-stream' if stream
            else 'application/json', 'Content-Type': 'application/json',
            'User-Agent': C.UA}


async def chat(auth: object, payload: dict, *, proxy: str | None = None,
               timeout: float = C.CHAT_TIMEOUT) -> dict:
    key = await _resolve_gateway_key(auth, proxy=proxy)
    body = _chat_body(payload)
    headers = _gateway_headers(key, stream=False)
    try:
        return await gw.chat_json(C.GATEWAY + C.CHAT_PATH,
                                  headers=headers, body=body,
                                  proxy=proxy, timeout=timeout, lane='meoo',
                                  label='Meoo')
    except PlatformError as exc:
        if exc.status != 413:
            raise
        return await gw.chat_json(C.GATEWAY + C.CHAT_PATH,
                                  headers=headers,
                                  body=fit_body(body, C.MAX_BODY_BYTES // 2),
                                  proxy=proxy, timeout=timeout, lane='meoo',
                                  label='Meoo')


async def open_chat(auth: object, payload: dict, *, proxy: str | None = None,
                    idle_timeout: float = C.CHAT_IDLE_TIMEOUT) -> httpx.Response:
    key = await _resolve_gateway_key(auth, proxy=proxy)
    body = _chat_body(payload)
    headers = _gateway_headers(key, stream=True)
    try:
        return await gw.open_stream(C.GATEWAY + C.CHAT_PATH, headers=headers,
                                    body=body, proxy=proxy,
                                    idle_timeout=idle_timeout, lane='meoo',
                                    label='Meoo')
    except PlatformError as exc:
        if exc.status != 413:
            raise
        return await gw.open_stream(
            C.GATEWAY + C.CHAT_PATH, headers=headers,
            body=fit_body(body, C.MAX_BODY_BYTES // 2), proxy=proxy,
            idle_timeout=idle_timeout, lane='meoo', label='Meoo')


def _persist_project_ak(auth: object, key: str, project: str = '') -> None:
    """把换到的项目 AK 写回账号（内存 + `onProjectAk` 回调）。"""
    auth_dict = auth if isinstance(auth, dict) else {}
    auth_dict['projectAk'] = key
    if project:
        auth_dict['project'] = project
    callback = auth_dict.get('onProjectAk')
    if callable(callback):
        try:
            callback(key, project or str(auth_dict.get('project') or ''))
        except Exception:  # noqa: BLE001 —— 持久化失败不该让本次请求失败
            pass


async def _renew_project_ak(auth: object, *, proxy: str | None,
                            timeout: float) -> str:
    """模型网关回 401/403 时重读一次项目 AK（meoo 0.1.7）。

    网关上的 401/403 只可能是「项目 AK 不被接受」（项目被删 / 冻结、AK 已轮换），
    不是个人登录失效——重新读云环境凭证就能拿到轮换后的 AK。读不到就返回空串，
    由调用方给出「项目 AK 被拒」的报错，而不是把账号标成需要重新登录。
    """
    auth_dict = auth if isinstance(auth, dict) else {}
    api_key = str(auth_dict.get('apiKey') or '').strip()
    if not api_key:
        return ''
    project = str(auth_dict.get('project') or '').strip()
    if project:
        try:
            env = await _cli_call(
                C.PROJECT_ENV_PATH.format(project=quote(project, safe='')),
                api_key, proxy=proxy, timeout=timeout, what='重读项目凭证')
        except PlatformError:
            return ''
        key = str((env or {}).get('meooProjectApiKey') or '').strip()
        if key:
            _persist_project_ak(auth, key, project)
        return key
    try:
        got = await ensure_project_ak(
            api_key, str(auth_dict.get('userId') or ''), proxy=proxy,
            last_project='', default_project=str(auth_dict.get('defaultProject')
                                                 or ''))
    except PlatformError:
        return ''
    key = str(got.get('projectAk') or '').strip()
    if key:
        _persist_project_ak(auth, key, str(got.get('project') or ''))
    return key


async def _models_payload(key: str, *, proxy: str | None,
                          timeout: float) -> object:
    return await gw.get_json(
        C.GATEWAY + C.MODELS_PATH,
        headers={'Authorization': f'Bearer {key}', 'Accept': 'application/json',
                 'User-Agent': C.UA},
        proxy=proxy, timeout=timeout, lane='meoo', label='Meoo')


async def fetch_models(auth: object, *, proxy: str | None = None,
                       timeout: float = C.MODELS_TIMEOUT) -> list[dict]:
    key = await _resolve_gateway_key(auth, proxy=proxy)
    try:
        payload = await _models_payload(key, proxy=proxy, timeout=timeout)
    except PlatformError as exc:
        if exc.code != 'login_expired':
            raise
        renewed = await _renew_project_ak(auth, proxy=proxy, timeout=timeout)
        if not renewed or renewed == key:
            raise PlatformError(
                'Meoo 项目 AK 被拒：项目可能被删除 / 冻结，或 AK 已轮换。'
                '这不是登录失效——先在 Meoo 控制台确认项目状态，再重新读取项目凭证',
                status=403, code='project_ak_rejected') from exc
        try:
            payload = await _models_payload(renewed, proxy=proxy,
                                            timeout=timeout)
        except PlatformError as second:
            if second.code != 'login_expired':
                raise
            raise PlatformError(
                'Meoo 项目 AK 被拒：翻新后仍被网关拒绝，项目可能已被删除 / 冻结。'
                '这不是登录失效——先在 Meoo 控制台确认项目状态',
                status=403, code='project_ak_rejected') from second
    return catalog.from_gateway(payload)


# ── CLI 兼容通道（个人 AK）──────────────────────────────────
async def _cli_call(path: str, api_key: str, *, method: str = 'GET',
                    body: dict | None = None, proxy: str | None = None,
                    timeout: float = C.REQUEST_TIMEOUT,
                    what: str = 'Meoo 接口') -> object:
    url = C.ORIGIN + path
    headers = _bearer(api_key)
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=gw.selected_proxy(proxy), lane='meoo') as client:
            if method == 'GET':
                response = await client.get(url, headers=headers)
            else:
                response = await client.post(
                    url, headers={**headers, 'Content-Type': 'application/json'},
                    content=json.dumps(body or {}, ensure_ascii=False).encode('utf-8'))
    except httpx.HTTPError as exc:
        raise gw.network_error(what, exc) from exc
    if response.status_code in (401, 403):
        raise _expired()
    payload = gw.json_or_none(response)
    envelope = payload if isinstance(payload, dict) else {}
    if not response.is_success:
        raise gw.response_error(response, response.text, payload,
                                secrets=(api_key,))
    if envelope.get('success') is False:
        raise PlatformError(gw.body_said(gw.error_text(payload, ''),
                                         secrets=(api_key,))
                            or f'{what}失败',
                            status=400, code='bad_request', payload=payload)
    return envelope.get('data')


async def fetch_identity(auth: object, *, proxy: str | None = None,
                         timeout: float = C.REQUEST_TIMEOUT) -> dict:
    api_key = str((auth or {}).get('apiKey') or '').strip()
    if not api_key:
        raise _expired()
    cookie = str((auth or {}).get('cookie') or '').strip()
    url = C.ORIGIN + C.IDENTITY_PATH
    headers = _bearer(api_key, {'Cookie': cookie} if cookie else None)
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=gw.selected_proxy(proxy), lane='meoo') as client:
            response = await client.get(url, headers=headers)
    except httpx.HTTPError as exc:
        raise gw.network_error('Meoo 身份接口', exc) from exc
    if response.status_code in (401, 403):
        raise _expired()
    if not response.is_success:
        raise gw.response_error(response, response.text,
                                gw.json_or_none(response),
                                secrets=(api_key,))
    payload = gw.json_or_none(response)
    if isinstance(payload, dict):
        data = payload.get('data')
        if isinstance(data, dict):
            return data
        return payload
    return {}


def _points_number(value: object) -> float | None:
    if isinstance(value, bool) or value in (None, ''):
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


async def fetch_points(auth: object, *, proxy: str | None = None,
                       timeout: float = C.REQUEST_TIMEOUT) -> dict:
    """个人 AK 读积分：`{data: {account: {availableBalance, totalGranted, totalConsumed, frozenBalance}}}`。"""
    api_key = str((auth or {}).get('apiKey') or '').strip()
    if not api_key:
        raise _expired()
    data = await _cli_call(C.POINTS_PATH, api_key, proxy=proxy,
                           timeout=timeout, what='Meoo 积分查询')
    account = data.get('account') if isinstance(data, dict) else None
    account = account if isinstance(account, dict) else {}
    raw = account.get('availableBalance')
    try:
        amount = float(raw)
    except (TypeError, ValueError):
        raise PlatformError('Meoo 没有返回积分余额', status=502,
                            code='bad_upstream')
    return {
        'amount': amount,
        'total_granted': _points_number(account.get('totalGranted')),
        'total_consumed': _points_number(account.get('totalConsumed')),
        'frozen': _points_number(account.get('frozenBalance')),
    }


# ── 项目 AK（调模型网关的凭证）──────────────────────────────
#: 上游 0.1.3 起项目选择链是显式的：`MEOO_PROJECT_ID` > 上次选中的项目 >
#: 账号默认项目 > 名字像 AI 项目的 > 第一个可用项目。显式指定却没匹配到
#: 可用项目时**必须报错**，不能静默换一个项目——用户以为自己锁定了项目。
PREFERRED_PROJECT_NAME = re.compile(r'AI|模型|model|claude|会话', re.I)
PROJECT_NAME_PREFIX = 'token-farm-meoo-'
PROJECT_LIST_LIMIT = 10
#: 项目列表每页条数。2026-12 实测（meoo 0.1.7）：CLI `/projects` **忽略 `page`**
#: 参数（page=1/2/3 回同一页），只有 `page_size` 生效且上限 100。所以只取一页、
#: 把每页拉满；超出一页的账号要靠网页列表按 cursor 翻页才能找回老项目。
PROJECT_PAGE_SIZE = 100
#: 不能复用的项目状态（meoo 0.1.7）：冻结（免费体验到期）/ 删除 / 移除 / 禁用 /
#: 封禁。冻结项目仍占着云实例额度，调模型会被回 403「应用已被冻结」。
UNUSABLE_PROJECT_STATUS = re.compile(
    r'^(frozen|deleted|removed|disabled|banned)$', re.I)
#: 开通云服务失败后的冷却窗口（秒）：失败一次后同账号 10 分钟内不再新建项目，
#: 否则每次刷新都会再建一个（meoo 0.1.7）。
ENABLE_FAILED_COOLDOWN = 600.0
#: 进程内失败记录：`uid -> (失败时刻, 异常)`。重启后重新评估即可。
_enable_failed: dict[str, tuple[float, PlatformError]] = {}


def _project_rows(data: object) -> list[dict]:
    rows = data.get('list') if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def usable_projects(rows: list[dict], user_id: str) -> list[dict]:
    """本人创建、云服务已开通（`service_access.enabled`）、项目 AK 为 active、
    且项目状态没被冻结 / 删除 / 禁用。

    2026-12 实测（meoo 0.1.7）：`custom_conf.service_access` 仍可能是
    `enabled=true` / `ak_status=active`，但项目本身进了 `status=frozen`
    （免费体验到期）——这种项目读环境凭证会回 403「应用已被冻结」，不能复用。
    """
    owner = str(user_id or '')
    if not owner:
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for row in rows if isinstance(rows, list) else []:
        if len(out) >= PROJECT_LIST_LIMIT:
            break
        if not isinstance(row, dict):
            continue
        url_id = str(row.get('url_id') or '')
        conf = row.get('custom_conf')
        access = (conf.get('service_access') if isinstance(conf, dict) else None)
        access = access if isinstance(access, dict) else {}
        if not url_id or url_id in seen:
            continue
        if str(row.get('creator_user_id') or '') != owner:
            continue
        if UNUSABLE_PROJECT_STATUS.match(str(row.get('status') or '').strip()):
            continue
        if (access.get('enabled') is not True
                or str(access.get('ak_status') or '') != 'active'):
            continue
        seen.add(url_id)
        out.append({'urlId': url_id, 'id': str(row.get('id') or ''),
                    'name': str(row.get('name') or '')})
    return out


def frozen_projects(rows: list[dict], user_id: str) -> list[dict]:
    """本人名下云服务开通过、但项目已冻结的（免费体验到期留下的）。

    这类项目不能复用，也不能靠「再建一个」绕过——冻结实例还占着额度。
    单独拎出来只为给出可操作的报错（先去控制台解冻 / 升级套餐）。
    """
    owner = str(user_id or '')
    if not owner:
        return []
    out: list[dict] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        url_id = str(row.get('url_id') or '')
        if not url_id or str(row.get('creator_user_id') or '') != owner:
            continue
        if str(row.get('status') or '').strip().lower() != 'frozen':
            continue
        conf = row.get('custom_conf')
        access = (conf.get('service_access') if isinstance(conf, dict) else None)
        access = access if isinstance(access, dict) else {}
        if access.get('enabled') is True or access.get('ak_status'):
            out.append({'urlId': url_id, 'id': str(row.get('id') or ''),
                        'name': str(row.get('name') or '')})
    return out


def frozen_error(frozen: list[dict]) -> PlatformError:
    """冻结项目的可操作报错：说清哪个项目、去哪解冻、别反复重试。"""
    refs = '、'.join(f'{p["name"] or "项目"}（{p["urlId"]}）'
                     for p in frozen[:3])
    more = f' 等 {len(frozen)} 个' if len(frozen) > 3 else ''
    return PlatformError(
        f'Meoo 云服务已冻结：{refs}{more} 的免费体验已到期，冻结期间读不到项目 AK。'
        '请先在 Meoo 控制台解冻（需要有效套餐）后重试；反复重试不会解冻',
        status=403, code='project_frozen')


def half_made_projects(rows: list[dict], user_id: str) -> list[dict]:
    """上一次建到一半的项目：本人创建、名字是 `token-farm-meoo-*`、还没开通好。

    建项目成功但开通云服务失败时，旧实现每次拉模型列表都会再建一个，直到
    上游回 `QUOTA_EXCEEDED`（magpie plugins#2480）。这里把它们找出来复用。
    """
    owner = str(user_id or '')
    if not owner:
        return []
    usable = {p['urlId'] for p in usable_projects(rows, owner)}
    mine = f'{PROJECT_NAME_PREFIX}{owner[-4:] or "x"}'
    out: list[dict] = []
    seen: set[str] = set()
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        url_id = str(row.get('url_id') or '')
        name = str(row.get('name') or '')
        if not url_id or url_id in seen or url_id in usable:
            continue
        if str(row.get('creator_user_id') or '') != owner:
            continue
        if UNUSABLE_PROJECT_STATUS.match(str(row.get('status') or '').strip()):
            continue
        if not name.startswith(PROJECT_NAME_PREFIX):
            continue
        seen.add(url_id)
        out.append({'urlId': url_id, 'id': str(row.get('id') or ''), 'name': name})
    return ([p for p in out if p['name'] == mine]
            + [p for p in out if p['name'] != mine])


def select_project_candidates(rows: list[dict], *, user_id: str,
                              env_project_id: str = '', last_project: str = '',
                              default_project: str = '') -> list[dict]:
    """按优先级给出候选项目；显式 `MEOO_PROJECT_ID` 落空时抛错（不静默换）。"""
    usable = usable_projects(rows, user_id)

    def match(ref: object) -> dict | None:
        value = str(ref if ref is not None else '').strip()
        if not value:
            return None
        for key in ('urlId', 'id', 'name'):
            for project in usable:
                if project[key] == value:
                    return project
        return None

    explicit = str(env_project_id or '').strip()
    if explicit and match(explicit) is None:
        raise PlatformError(
            f'MEOO_PROJECT_ID={explicit} 没有匹配到可用的 Meoo 项目'
            '（需本人创建、云服务已开通且 ak_status=active）',
            status=400, code='project_not_found')

    ordered: list[dict] = []

    def push(project: dict | None) -> None:
        if project and project not in ordered:
            ordered.append(project)

    push(match(explicit))
    push(match(last_project))
    push(match(default_project))
    for project in usable:
        if PREFERRED_PROJECT_NAME.search(project['name']):
            push(project)
    for project in usable:
        push(project)
    return ordered


def default_project_of(who: object) -> str:
    """identity 返回值里的「账号默认项目」；没有就返回空串，不臆造字段。"""
    if not isinstance(who, dict):
        return ''
    project = who.get('defaultProject')
    project = project if isinstance(project, dict) else {}
    snake = who.get('default_project')
    snake = snake if isinstance(snake, dict) else {}
    refs = (who.get('defaultProjectId'), who.get('default_project_id'),
            who.get('project_id'), who.get('projectId'),
            project.get('url_id'), snake.get('url_id'),
            project.get('id'), snake.get('id'))
    for ref in refs:
        value = ref.strip() if isinstance(ref, str) else ''
        if value:
            return value
    return ''


async def _project_rows_or_empty(api_key: str, *, proxy: str | None,
                                 timeout: float) -> list[dict]:
    """项目列表读不出不算失败：交给正常开通流程（建项目时会再报错）。

    只取一页（`page_size=100`）：CLI `/projects` 的 `page` 参数被上游忽略
    （page=1/2/3 回同一页，meoo 0.1.7 实测），翻页没有意义。
    """
    try:
        data = await _cli_call(
            f'{C.PROJECTS_PATH}?page=1&page_size={PROJECT_PAGE_SIZE}', api_key,
            proxy=proxy, timeout=timeout, what='读取已有项目')
    except PlatformError:
        return []
    return _project_rows(data)


async def _reusable_project(api_key: str, user_id: str, *,
                            proxy: str | None,
                            timeout: float,
                            rows: list[dict] | None = None,
                            last_project: str = '',
                            default_project: str = '') -> dict | None:
    if rows is None:
        rows = await _project_rows_or_empty(api_key, proxy=proxy, timeout=timeout)
    explicit = _explicit_project_id()
    if not user_id and not explicit:
        # 没有账号 uid 就没有「本人项目」可言，也没有显式指令：直接交给新建。
        # （有显式指令时要让选择链照常抛错，不能悄悄忽略用户指定。）
        return None
    candidates = select_project_candidates(
        rows, user_id=user_id, env_project_id=explicit,
        last_project=last_project, default_project=default_project)
    # 显式指定时只认这一个项目：读不到凭证就报错，绝不回退到列表里的下一个。
    if explicit:
        candidates = candidates[:1]
    for project in candidates:
        try:
            env = await _cli_call(
                C.PROJECT_ENV_PATH.format(project=quote(project['urlId'], safe='')),
                api_key, proxy=proxy, timeout=timeout, what='读取项目凭证')
        except PlatformError:
            continue
        key = str((env or {}).get('meooProjectApiKey') or '')
        if key:
            return {'project': project['urlId'], 'projectAk': key,
                    'reused': True}
    if explicit and candidates:
        raise PlatformError(
            f'MEOO_PROJECT_ID={explicit} 指向的项目（{candidates[0]["urlId"]}）'
            '读不到 meooProjectApiKey；显式指定时不会回退到其它项目，'
            '请确认该项目云服务已开通，或取消该环境变量',
            status=400, code='project_not_found')
    return None


def _explicit_project_id() -> str:
    """用户的显式指令（`MEOO_PROJECT_ID`）；未设置时保持旧的静默兜底行为。"""
    return str(os.environ.get('MEOO_PROJECT_ID') or '').strip()


def _biz_error(payload: object) -> dict:
    """上游业务错误：既可能在 `errCode`，也可能在 `error.code` / `code`。

    2026-12 实测（meoo 0.1.7）：开通云服务额度满时上游回 **HTTP 200 +
    `{success:false, errCode:"QUOTA_EXCEEDED"}`**——只判 HTTP 状态会把失败当成功，
    接着轮询凭证、再到下一次刷新继续新建项目。
    """
    body = payload if isinstance(payload, dict) else {}
    error = body.get('error') if isinstance(body.get('error'), dict) else {}
    code = str(body.get('errCode') or error.get('code') or body.get('code')
               or '').strip()
    message = str(body.get('errMessage') or body.get('message')
                  or body.get('detail') or error.get('message')
                  or body.get('title') or '').strip()
    return {'code': code, 'message': message,
            'failed': body.get('success') is False or bool(code)}


def _cloud_error(project: str, biz: dict) -> PlatformError:
    """开通云服务的业务失败 → 可操作报错（额度满 / 冻结 / 其它）。"""
    text = f'{biz.get("code") or ""} {biz.get("message") or ""}'
    said = biz.get('message') or biz.get('code') or '上游未说明原因'
    if re.search(r'QUOTA_EXCEEDED|额度|上限|配额', text, re.I):
        return PlatformError(
            f'Meoo 云服务额度已满，无法为项目 {project} 开通云服务（{said}）。'
            '免费套餐的云实例被冻结时会占住额度：请先在 Meoo 控制台解冻或'
            '升级套餐；不要在额度满时反复重试（每次都会多建一个项目）',
            status=429, code='credits_exhausted')
    if re.search(r'frozen|冻结', text, re.I):
        return PlatformError(
            f'Meoo 项目 {project} 的云服务已冻结（{said}），冻结期间读不到项目 AK。'
            '请先在 Meoo 控制台解冻或升级套餐后重试',
            status=403, code='project_frozen')
    return PlatformError(f'开通云服务失败（项目 {project}）：{said}', status=502,
                         code='bad_upstream')


def _quota_like(exc: PlatformError) -> bool:
    return (exc.code == 'credits_exhausted'
            or bool(re.search(r'额度|上限|配额|QUOTA|冻结|frozen',
                              str(exc.message or ''), re.I)))


async def _cloud_project_ak(api_key: str, project: str, name: str, *,
                            proxy: str | None, timeout: float,
                            retry_delay: float, tries: int) -> dict:
    """开通项目云服务并读出项目 AK：新建的项目与建了一半的项目都走这里。"""
    headers = {**_bearer(api_key), 'Content-Type': 'application/json'}
    cloud_url = C.ORIGIN + C.PROJECT_CLOUD_PATH.format(
        project=quote(project, safe=''))
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=gw.selected_proxy(proxy), lane='meoo') as client:
            cloud = await client.post(
                cloud_url, headers=headers,
                content=json.dumps({'description': f'{name} cloud'},
                                   ensure_ascii=False).encode('utf-8'))
    except httpx.HTTPError as exc:
        raise gw.network_error('Meoo 开通云服务', exc) from exc
    biz = _biz_error(gw.json_or_none(cloud))
    if cloud.status_code == 401:
        raise _expired()
    if cloud.status_code == 403:
        # 403 是项目级权限（冻结 / 无权），不等于账号登录失效：不要把账号
        # 标成需要重新登录（meoo 0.1.7）。冻结的报错要能指导用户去解冻。
        if re.search(r'frozen|冻结', f'{biz.get("code")} {biz.get("message")}',
                     re.I):
            raise _cloud_error(project, biz)
        raise PlatformError(
            f'开通云服务被拒（项目 {project}）：'
            f'{biz.get("message") or biz.get("code") or "HTTP 403"}',
            status=403, code='cloud_forbidden')
    # 409 = 已开通，也算成功。
    if cloud.status_code not in (200, 201, 409):
        raise _cloud_error(project, {
            'code': f'HTTP {cloud.status_code}',
            'message': biz.get('message') or ''})
    if biz['failed']:
        raise _cloud_error(project, biz)

    last_error: PlatformError | None = None
    for attempt in range(tries + 1):
        if attempt > 0 and retry_delay > 0:
            await asyncio.sleep(retry_delay)
        try:
            env = await _cli_call(
                C.PROJECT_ENV_PATH.format(project=quote(project, safe='')),
                api_key, proxy=proxy, timeout=timeout, what='读取项目凭证')
        except PlatformError as exc:
            last_error = exc
            continue
        key = str((env or {}).get('meooProjectApiKey') or '')
        if key:
            return {'project': project, 'projectAk': key}
        last_error = PlatformError('Meoo 项目凭证尚未生成（云服务初始化中）',
                                   status=502, code='bad_upstream')
    raise last_error or PlatformError('Meoo 读取项目凭证失败', status=502,
                                      code='bad_upstream')


async def ensure_project_ak(api_key: str, user_id: str = '', *,
                            proxy: str | None = None,
                            timeout: float = C.REQUEST_TIMEOUT,
                            retry_delay: float = 2.0,
                            tries: int = 5,
                            last_project: str = '',
                            default_project: str = '') -> dict:
    """确保有项目 AK：先复用已开通项目，再复用建了一半的项目，最后才新建。

    云额度满（`QUOTA_EXCEEDED`）时只读地复用本人已有项目，绝不删除或改动远端。
    建了一半的项目（云服务没开通 / AK 不是 active）会被**复用重试**，不再每次
    都新建一个（magpie plugins#2480）。开通失败后在进程内冷却 10 分钟，期间
    同账号不再新建；账号只剩**冻结**项目时直接报可操作的 403（去控制台解冻），
    不靠新建绕过（meoo 0.1.7）。
    """
    api_key = str(api_key or '').strip()
    if not api_key:
        raise _expired()
    rows = await _project_rows_or_empty(api_key, proxy=proxy, timeout=timeout)
    reusable = await _reusable_project(api_key, user_id, proxy=proxy,
                                       timeout=timeout, rows=rows,
                                       last_project=last_project,
                                       default_project=default_project)
    if reusable:
        return reusable

    frozen = frozen_projects(rows, user_id)
    frozen_ids = {p['urlId'] for p in frozen}
    explicit = _explicit_project_id()

    # 建到一半的项目：在它上面重新开通云服务、读凭证。失败就报错并进冷却，
    # 下次还用它，不再新建（magpie plugins#2480 / meoo 0.1.7）。冻结的项目
    # 不能拿来重开——它的实例额度还占着，重试只会一直失败。
    half_made = [p for p in half_made_projects(rows, user_id)
                 if p['urlId'] not in frozen_ids]
    if half_made and not explicit:
        try:
            got = await _cloud_project_ak(
                api_key, half_made[0]['urlId'],
                half_made[0]['name'] or PROJECT_NAME_PREFIX,
                proxy=proxy, timeout=timeout, retry_delay=retry_delay,
                tries=tries)
        except PlatformError as exc:
            if user_id:
                _enable_failed[user_id] = (time.monotonic(), exc)
            # 额度类失败 + 账号里有冻结项目：冻结实例就是占额度的那个。
            if frozen and _quota_like(exc):
                raise frozen_error(frozen) from exc
            raise
        if user_id:
            _enable_failed.pop(user_id, None)
        return {**got, 'reused': True}

    # 没有可补开通的项目，但账号里有冻结项目：实例额度多半被它占着，这时
    # 新建只会多留一个孤儿项目，直接把原因报出来（显式指定项目时不挡）。
    if frozen and not explicit:
        raise frozen_error(frozen)

    # 冷却闸放在新建之前而不是函数开头：用户刚解冻 / 升级套餐时仍能先走复用路径。
    if user_id:
        blocked = _enable_failed.get(user_id)
        if (blocked and ENABLE_FAILED_COOLDOWN > 0
                and time.monotonic() - blocked[0] < ENABLE_FAILED_COOLDOWN):
            raise blocked[1]

    name = f'{PROJECT_NAME_PREFIX}{(user_id or "x")[-4:]}'
    url = C.ORIGIN + C.PROJECTS_PATH
    headers = {**_bearer(api_key), 'Content-Type': 'application/json'}
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=gw.selected_proxy(proxy), lane='meoo') as client:
            response = await client.post(
                url, headers=headers,
                content=json.dumps({'name': name, 'type': 'create-desktop'},
                                   ensure_ascii=False).encode('utf-8'))
    except httpx.HTTPError as exc:
        raise gw.network_error('Meoo 建项目', exc) from exc
    if response.status_code in (401, 403):
        raise _expired()
    created = gw.json_or_none(response)
    code = ''
    if isinstance(created, dict):
        error = created.get('error')
        code = str((error or {}).get('code') if isinstance(error, dict)
                   else created.get('code') or '')
    if code == 'QUOTA_EXCEEDED':
        # 云额度满：重新读一次列表（上一次可能失败过），只读地复用，不动远端。
        fallback_rows = await _project_rows_or_empty(api_key, proxy=proxy,
                                                    timeout=timeout)
        fallback = await _reusable_project(api_key, user_id, proxy=proxy,
                                           timeout=timeout, rows=fallback_rows,
                                           last_project=last_project,
                                           default_project=default_project)
        if fallback:
            return fallback
        if frozen:
            raise frozen_error(frozen)
        raise PlatformError('Meoo 云服务额度已满，且没有可复用的已开通项目',
                            status=402, code='credits_exhausted')
    if not response.is_success:
        raise gw.response_error(response, response.text, created,
                                secrets=(api_key,))
    data = created.get('data') if isinstance(created, dict) else None
    project = str((data or {}).get('url_id') or '')
    if not project:
        raise PlatformError('Meoo 建项目响应缺少 url_id', status=502,
                            code='bad_upstream')

    try:
        got = await _cloud_project_ak(api_key, project, name, proxy=proxy,
                                      timeout=timeout, retry_delay=retry_delay,
                                      tries=tries)
    except PlatformError as exc:
        # 开通失败必须记下来：否则下一次刷新（模型列表 / 对话）会再建一个项目。
        if user_id:
            _enable_failed[user_id] = (time.monotonic(), exc)
        if frozen and _quota_like(exc):
            raise frozen_error(frozen) from exc
        raise
    if user_id:
        _enable_failed.pop(user_id, None)
    return {**got, 'reused': False}


# ── 网页侧（Cookie）：每日登录积分 / 积分批次 ────────────────
def _cn_epoch(value: object) -> int:
    """上游给的是**北京时间无时区**字符串（`2026-12-15T00:00:00`）。

    必须显式按 +08:00 解析，否则 UTC 机器上会差 8 小时——而「哪天过期」直接
    决定哪笔先到期。
    """
    from ..keystore import epoch_from_iso
    text = str(value or '').strip()
    if not text:
        return 0
    has_zone = (text.endswith('Z') or '+' in text[10:] or '-' in text[10:])
    return int(epoch_from_iso(text if has_zone else text + '+08:00'))


async def daily_login(auth: object, *, proxy: str | None = None,
                      timeout: float = C.REQUEST_TIMEOUT) -> dict:
    """每日登录积分（网页 Cookie）。

    返回 `{granted, already, unsupported, amount?, balanceAfter?}`；Cookie 为空
    直接 `unsupported`，绝不请求。
    """
    cookie = str((auth or {}).get('cookie') or '').strip()
    if not cookie:
        return {'granted': False, 'already': False, 'unsupported': True}
    _, payload = await _web_get(C.ENTITLEMENT_INIT_PATH, cookie, proxy=proxy,
                                timeout=timeout)
    envelope = payload if isinstance(payload, dict) else {}
    if envelope.get('success') is False:
        raise PlatformError(
            '每日积分领取失败：'
            + (gw.body_said(gw.error_text(payload, ''), secrets=(cookie,))
               or gw.body_said(payload.get('message'), secrets=(cookie,))
               or '上游拒绝'),
            status=400, code='bad_request', payload=payload)
    data = envelope.get('data') if isinstance(envelope.get('data'), dict) else {}
    out: dict[str, Any] = {
        'granted': data.get('dailyLoginGranted') is True,
        'already': data.get('dailyLoginSkipReason') == C.SKIP_ALREADY,
        'unsupported': False,
    }
    try:
        out['amount'] = float(data.get('dailyLoginGrantAmount'))
    except (TypeError, ValueError):
        pass
    try:
        out['balanceAfter'] = float(data.get('dailyLoginBalanceAfter'))
    except (TypeError, ValueError):
        pass
    skip = str(data.get('dailyLoginSkipReason') or '')
    if skip:
        out['skipReason'] = skip
    return out


async def point_grants(auth: object, *, proxy: str | None = None,
                       timeout: float = C.REQUEST_TIMEOUT) -> list[dict]:
    """积分批次（网页 Cookie）：按来源拆剩余量与过期日。"""
    cookie = str((auth or {}).get('cookie') or '').strip()
    if not cookie:
        return []
    _, payload = await _web_get(C.ENTITLEMENT_GET_PATH, cookie, proxy=proxy,
                                timeout=timeout)
    envelope = payload if isinstance(payload, dict) else {}
    data = envelope.get('data') if isinstance(envelope.get('data'), dict) else {}
    info = data.get('userPointInfo') if isinstance(data.get('userPointInfo'),
                                                    dict) else {}
    grants = info.get('activeGrants')
    names = {'DAILY_LOGIN': '登录赠送（7天）',
             'SUBSCRIPTION': '订阅赠送（本周期）'}
    out: list[dict] = []
    for group in grants if isinstance(grants, list) else []:
        if not isinstance(group, dict):
            continue
        source = str(group.get('sourceType') or 'OTHER')
        name = names.get(source.upper(), str(group.get('sourceTypeName') or source))
        for detail in group.get('grantDetails') if isinstance(
                group.get('grantDetails'), list) else []:
            if not isinstance(detail, dict):
                continue
            try:
                remaining = float(detail.get('remainingAmount'))
            except (TypeError, ValueError):
                continue
            if remaining <= 0:
                continue
            row = {'source': source, 'name': name, 'remaining': remaining}
            expires = _cn_epoch(detail.get('expiresDate'))
            if expires:
                row['expires'] = expires
            out.append(row)
    return out
