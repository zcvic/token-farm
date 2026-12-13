"""Meoo（秒悟）上游协议层（个人 AK + 项目 AK + 网页 Cookie）。

边界与其它平台一致：本模块只做「协议翻译」，不含选号、冷却、会话粘性；那些
策略在 `adapter.py`。

三条链路：

  · **模型网关**（`api.meoo.host/meoo-ai/compatible-mode/v1`，**项目 AK**）：
    OpenAI 兼容对话 + 模型目录。单请求体有 1 MiB 硬上限，这里按字节预算裁剪
    并在 413 时再压一半重试一次。
  · **CLI 兼容通道**（`meoo.com/open/v1/cli-compat`，个人 AK）：身份、积分、
    项目开通（项目 AK 的来源）。
  · **网页侧**（`meoo.com`，Cookie）：每日登录积分（签到）。设备授权不返回
    Cookie，所以它只是可选补充凭证。
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncIterator
from urllib.parse import quote

import httpx

from ... import config
from .. import openai_gateway as gw
from ..base import PlatformError
from . import catalog, constants as C

__all__ = ['chat', 'open_chat', 'fetch_models', 'fetch_identity', 'fetch_points',
           'ensure_project_ak', 'daily_login', 'point_grants', 'fit_body']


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
def _text_of(content: object) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ''
    parts: list[str] = []
    for part in content:
        if isinstance(part, str):
            parts.append(part)
        elif isinstance(part, dict):
            if isinstance(part.get('text'), str):
                parts.append(part['text'])
    return '\n'.join(parts)


def _clip(text: str, budget: int) -> str:
    if budget <= 0:
        return ''
    if len(text) <= budget:
        return text
    note = f'\n[… {len(text)} characters omitted …]\n'
    room = budget - len(note)
    if room <= 0:
        return text[:budget]
    head = (room * 2 + 2) // 3
    tail = room - head
    return text[:head] + note + (text[-tail:] if tail else '')


def _size(payload: dict) -> int:
    return len(json.dumps(payload, ensure_ascii=False).encode('utf-8'))


def fit_body(payload: dict, limit: int = C.MAX_BODY_BYTES) -> dict:
    """把请求体压到字节预算内：优先裁剪最长的那条文本，最后才丢老消息。

    Meoo 网关对单个请求体有 1 MiB 硬上限（超了 413），长会话（历史图片 / 大段
    工具输出 / 大 schema）序列化后轻易超过。`tools` 与最后一条消息永远保留。
    """
    body = dict(payload)
    messages = [dict(m) for m in body.get('messages') or []
                if isinstance(m, dict)]
    body['messages'] = messages
    rounds = 0
    while _size(body) > limit and rounds < 60:
        rounds += 1
        index, longest = -1, 0
        for i, message in enumerate(messages):
            length = len(_text_of(message.get('content')))
            if length > longest:
                index, longest = i, length
        if index < 0:
            break
        message = dict(messages[index])
        target = longest // 2
        if target < 64:
            # 短到不值得再裁：整条删掉（但保留最后一条）。
            if index < len(messages) - 1:
                messages.pop(index)
            else:
                break
            continue
        message['content'] = _clip(_text_of(message.get('content')), target)
        messages[index] = message
    return body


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
    got = await ensure_project_ak(api_key,
                                  str((auth or {}).get('userId') or ''),
                                  proxy=proxy)
    key = str(got.get('projectAk') or '')
    if not key:
        raise PlatformError('Meoo 项目 AK 开通失败', status=502,
                            code='bad_upstream')
    auth_dict = auth if isinstance(auth, dict) else {}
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


async def fetch_models(auth: object, *, proxy: str | None = None,
                       timeout: float = C.MODELS_TIMEOUT) -> list[dict]:
    key = await _resolve_gateway_key(auth, proxy=proxy)
    payload = await gw.get_json(
        C.GATEWAY + C.MODELS_PATH,
        headers={'Authorization': f'Bearer {key}', 'Accept': 'application/json',
                 'User-Agent': C.UA},
        proxy=proxy, timeout=timeout, lane='meoo', label='Meoo')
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


async def fetch_points(auth: object, *, proxy: str | None = None,
                       timeout: float = C.REQUEST_TIMEOUT) -> dict:
    """个人 AK 读积分：`{data: {account: {availableBalance}}}`。"""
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
    return {'amount': amount}


# ── 项目 AK（调模型网关的凭证）──────────────────────────────
async def _reusable_project(api_key: str, user_id: str, *,
                            proxy: str | None,
                            timeout: float) -> dict | None:
    if not user_id:
        return None
    try:
        data = await _cli_call(f'{C.PROJECTS_PATH}?page=1&page_size=20', api_key,
                               proxy=proxy, timeout=timeout,
                               what='读取已有项目')
    except PlatformError:
        return None
    rows = data.get('list') if isinstance(data, dict) else None
    seen = 0
    for row in rows if isinstance(rows, list) else []:
        if seen >= 10:
            break
        if not isinstance(row, dict):
            continue
        project = str(row.get('url_id') or '')
        access = (row.get('custom_conf') or {}).get('service_access') or {}
        if not project or str(row.get('creator_user_id') or '') != user_id:
            continue
        if access.get('enabled') is not True or str(access.get('ak_status') or '') != 'active':
            continue
        seen += 1
        try:
            env = await _cli_call(
                C.PROJECT_ENV_PATH.format(project=quote(project, safe='')),
                api_key, proxy=proxy, timeout=timeout, what='读取项目凭证')
        except PlatformError:
            continue
        key = str((env or {}).get('meooProjectApiKey') or '')
        if key:
            return {'project': project, 'projectAk': key, 'reused': True}
    return None


async def ensure_project_ak(api_key: str, user_id: str = '', *,
                            proxy: str | None = None,
                            timeout: float = C.REQUEST_TIMEOUT,
                            retry_delay: float = 2.0,
                            tries: int = 5) -> dict:
    """确保有项目 AK：先复用已开通项目，没有再建项目 + 开通云服务。

    云额度满（`QUOTA_EXCEEDED`）时只读地复用本人已有项目，绝不删除或改动远端。
    """
    api_key = str(api_key or '').strip()
    if not api_key:
        raise _expired()
    reusable = await _reusable_project(api_key, user_id, proxy=proxy,
                                       timeout=timeout)
    if reusable:
        return reusable

    name = f'token-farm-meoo-{(user_id or "x")[-4:]}'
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
        fallback = await _reusable_project(api_key, user_id, proxy=proxy,
                                           timeout=timeout)
        if fallback:
            return fallback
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
    if cloud.status_code in (401, 403):
        raise _expired()
    # 409 = 已开通，也算成功。
    if cloud.status_code not in (200, 201, 409):
        raise PlatformError(f'Meoo 开通云服务失败：HTTP {cloud.status_code}',
                            status=502, code='upstream_error')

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
            return {'project': project, 'projectAk': key, 'reused': False}
        last_error = PlatformError('Meoo 项目凭证尚未生成（云服务初始化中）',
                                   status=502, code='bad_upstream')
    raise last_error or PlatformError('Meoo 读取项目凭证失败', status=502,
                                      code='bad_upstream')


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
