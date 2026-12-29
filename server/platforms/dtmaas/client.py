"""蚂蚁数科 DTMaaS 上游协议层（OpenAI 兼容网关 + 控制台 Credits）。

边界与其它平台一致：本模块只做协议翻译与解析，选号 / 冷却 / 缓存策略在
`adapter.py`。

两条链路：

  · **网关链路**（`maas-api.antdigital.com/v1`，API Key）：对话（流式修复
    Ling 缺少 `[DONE]` 的 SSE）与模型目录（分页 + 公开目录富化）；
  · **控制台链路**（`maas.antdigital.com`，会话 Cookie）：`userInfo` 解析
    `tenantId`，`credit/plan/overview` 读 Credits 余额与套餐到期。
"""
from __future__ import annotations

import asyncio
import json
import math
import re
import time
from datetime import datetime, timezone
from urllib.parse import quote, urlencode

import httpx

from ... import config
from .. import openai_gateway as gw
from ..base import PlatformError
from . import catalog
from . import constants as C

__all__ = [
    'chat', 'open_chat', 'fetch_models', 'fetch_public_catalog',
    'unwrap_console', 'find_tenant_id', 'looks_like_console_session_expired',
    'session_invalid', 'probe_user_info', 'fetch_credit_overview',
    'credits_from_overview',
]


# ── 小工具 ──────────────────────────────────────────────────
def _auth_key(auth: object) -> str:
    return str((auth or {}).get('key') or '').strip()


def _headers(api_key: str) -> dict[str, str]:
    return {
        'Authorization': f'Bearer {api_key}',
        'Accept': 'application/json',
        'Content-Type': 'application/json',
        'User-Agent': C.UA,
    }


def _console_headers(cookie: str = '', *,
                     referer: str | None = None) -> dict[str, str]:
    headers = {
        'Accept': 'application/json',
        'User-Agent': C.UA,
    }
    if cookie:
        headers['Cookie'] = cookie
    if referer:
        headers['Referer'] = referer
    return headers


def _num(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number = float(text)
        except (TypeError, ValueError, OverflowError):
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def _json_or_none(text: str) -> object:
    if not text or not text.strip():
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _invalid_key_error() -> PlatformError:
    return PlatformError('DTMaaS 拒绝了 API Key，请重新登录（HTTP 401）',
                         status=401, code='login_expired')


def _console_expired_error() -> PlatformError:
    return PlatformError(C.CONSOLE_EXPIRED_MSG, status=401,
                         code='login_expired')


# ── 网关链路（OpenAI 兼容）──────────────────────────────────
async def chat(auth: object, payload: dict, *, proxy: str | None = None,
               timeout: float = C.CHAT_TIMEOUT) -> dict:
    key = _auth_key(auth)
    if not key:
        raise PlatformError('DTMaaS 账号缺少 API Key', status=401,
                            code='login_expired')
    return await gw.chat_json(C.API_BASE + C.CHAT_PATH, headers=_headers(key),
                              body=payload, proxy=proxy, timeout=timeout,
                              lane='dtmaas', label='DTMaaS')


class _CompletingResponse:
    """SSE 透传包装：Ling 流干净结束但没有 `[DONE]` 时补一帧终止帧。

    逐字节透传上游内容，只在检测到「已出现 finish_reason、没有流内错误、
    没有未结束的 choice、结尾也没有残留文本」时追加 `\\ndata: [DONE]\\n\\n`。
    """

    def __init__(self, response: httpx.Response) -> None:
        self._response = response

    def __getattr__(self, name: str):
        return getattr(self._response, name)

    async def aclose(self) -> None:
        await self._response.aclose()

    async def aiter_bytes(self):
        active: set[object] = set()
        pending = b''
        finished = False
        terminal = False

        def inspect(line: str) -> None:
            nonlocal finished, terminal
            if terminal or not line.startswith('data:'):
                return
            data = line[5:].strip()
            if data == '[DONE]':
                terminal = True
                return
            if not data:
                return
            try:
                event = json.loads(data)
            except ValueError:
                terminal = True
                return
            if not isinstance(event, dict):
                return
            if event.get('error'):
                terminal = True
            choices = event.get('choices')
            if not isinstance(choices, list):
                return
            for choice in choices:
                if not isinstance(choice, dict):
                    continue
                index = choice.get('index', 0)
                if index is None:
                    index = 0
                if not isinstance(index, (int, float, str, bool)):
                    try:
                        index = json.dumps(index, sort_keys=True,
                                           default=str)
                    except (TypeError, ValueError):
                        index = str(index)
                finish = choice.get('finish_reason')
                if finish:
                    if finish == 'error':
                        terminal = True
                    finished = True
                    active.discard(index)
                else:
                    active.add(index)

        async for chunk in self._response.aiter_bytes():
            if not chunk:
                continue
            yield chunk
            pending += chunk
            while b'\n' in pending:
                line_b, pending = pending.split(b'\n', 1)
                inspect(line_b.decode('utf-8', 'replace'))
        rest = pending.decode('utf-8', 'replace')
        if rest.strip():
            for line in rest.split('\n'):
                inspect(line)
        if finished and not terminal and not active and not rest.strip():
            yield b'\ndata: [DONE]\n\n'


async def open_chat(auth: object, payload: dict, *, proxy: str | None = None,
                    idle_timeout: float = C.CHAT_IDLE_TIMEOUT) -> httpx.Response:
    key = _auth_key(auth)
    if not key:
        raise PlatformError('DTMaaS 账号缺少 API Key', status=401,
                            code='login_expired')
    headers = {**_headers(key), 'Accept': 'text/event-stream'}
    response = await gw.open_stream(
        C.API_BASE + C.CHAT_PATH, headers=headers, body=payload,
        proxy=proxy, idle_timeout=idle_timeout, lane='dtmaas',
        label='DTMaaS')
    return _CompletingResponse(response)  # type: ignore[return-value]


# ── 模型目录 ────────────────────────────────────────────────
async def _fetch_primary_models(api_key: str, proxy: str | None,
                                timeout: float) -> list[dict]:
    out: list[dict] = []
    cursors: set[str] = set()
    after_id = ''
    for _ in range(C.MAX_MODEL_PAGES):
        params: dict[str, str] = {'limit': str(C.MODELS_PAGE_LIMIT)}
        if after_id:
            params['after_id'] = after_id
        url = f'{C.API_BASE}{C.MODELS_PATH}?{urlencode(params)}'
        try:
            payload = await gw.get_json(
                url, headers=_headers(api_key), proxy=proxy, timeout=timeout,
                lane='dtmaas', label='DTMaaS')
        except PlatformError as exc:
            if exc.status == 401:
                raise _invalid_key_error() from exc
            raise
        if not isinstance(payload, dict):
            raise PlatformError('/v1/models 返回格式异常', status=502,
                                code='bad_upstream')
        items = payload.get('data')
        if not isinstance(items, list):
            raise PlatformError('/v1/models 返回格式异常', status=502,
                                code='bad_upstream')
        out.extend(items)
        if not payload.get('has_more'):
            break
        next_cursor = str(payload.get('last_id') or '').strip()
        if not next_cursor or next_cursor in cursors:
            break
        cursors.add(next_cursor)
        after_id = next_cursor
    return out


async def _fetch_compatible_models(api_key: str, proxy: str | None,
                                   timeout: float) -> list[dict]:
    try:
        payload = await gw.get_json(
            C.OPENAI_MODELS_URL, headers=_headers(api_key), proxy=proxy,
            timeout=timeout, lane='dtmaas', label='DTMaaS')
    except PlatformError as exc:
        if exc.status == 401:
            raise _invalid_key_error() from exc
        raise
    if not isinstance(payload, dict):
        raise PlatformError('/compatible-mode/v1/models 返回格式异常',
                            status=502, code='bad_upstream')
    items = payload.get('data')
    if not isinstance(items, list):
        raise PlatformError('/compatible-mode/v1/models 返回格式异常',
                            status=502, code='bad_upstream')
    return items


async def _upstream_models(api_key: str, proxy: str | None,
                           timeout: float) -> list[dict]:
    primary_error: PlatformError | None = None
    rows: list[dict] | None = None
    try:
        primary = await _fetch_primary_models(api_key, proxy, timeout)
        if primary:
            rows = primary
    except PlatformError as exc:
        if exc.status == 401:
            raise
        primary_error = exc
    if rows is None:
        try:
            fallback = await _fetch_compatible_models(api_key, proxy, timeout)
        except PlatformError as exc:
            if exc.status == 401:
                raise
            if primary_error is not None:
                raise PlatformError(
                    f'模型列表均失败（v1: {primary_error.message}；'
                    f'compatible-mode: {exc.message}）',
                    status=502, code='upstream_error') from exc
            raise
        if fallback:
            rows = fallback
        elif primary_error is not None:
            raise primary_error
        else:
            rows = []
    return rows


def unwrap_console(payload: object) -> object:
    """解控制台信封：`{success:false, ...}` 抛错，有 `data` 时取 `data`。"""
    if payload is None or not isinstance(payload, (dict, list)):
        return None
    if isinstance(payload, dict):
        if payload.get('success') is False:
            message = (payload.get('errorMsg')
                       or payload.get('errorDetail')
                       or 'DTMaaS console error')
            raise PlatformError(str(message), status=502,
                                code='upstream_error', payload=payload)
        if 'data' in payload:
            return payload.get('data')
    return payload


async def fetch_public_catalog(*, proxy: str | None = None,
                               timeout: float = C.MODELS_TIMEOUT,
                               free_only: bool = False) -> dict[str, dict]:
    """读取公开模型目录（按小写 name 建索引）。失败由调用方决定是否吞掉。"""
    out: dict[str, dict] = {}
    for page in range(1, C.MAX_CATALOG_PAGES + 1):
        params: dict[str, str] = {}
        if free_only:
            params['free'] = 'true'
        params['page'] = str(page)
        params['pageSize'] = str(C.CATALOG_PAGE_SIZE)
        url = f'{C.PUBLIC_CATALOG_URL}?{urlencode(params)}'
        payload = await gw.get_json(
            url, headers=_console_headers(), proxy=proxy, timeout=timeout,
            lane='dtmaas', label='DTMaaS 公开目录')
        data = unwrap_console(payload)
        items = (data.get('items') if isinstance(data, dict)
                 and isinstance(data.get('items'), list) else [])
        for item in items:
            if not isinstance(item, dict):
                continue
            name = str(item.get('name') or '').strip().lower()
            if not name:
                continue
            out[name] = item
        total = _num(data.get('total')) if isinstance(data, dict) else None
        if not items:
            break
        if total is not None and page * C.CATALOG_PAGE_SIZE >= total:
            break
    return out


async def fetch_models(auth: object, *, proxy: str | None = None,
                       timeout: float = C.MODELS_TIMEOUT) -> list[dict]:
    key = _auth_key(auth)
    if not key:
        raise PlatformError('DTMaaS 账号缺少 API Key', status=401,
                            code='login_expired')

    async def _safe_catalog(free_only: bool) -> dict[str, dict] | None:
        try:
            return await fetch_public_catalog(
                proxy=proxy, timeout=timeout, free_only=free_only)
        except Exception:  # noqa: BLE001 —— 公开目录只是富化，失败不影响目录
            return None

    results = await asyncio.gather(
        _upstream_models(key, proxy, timeout),
        _safe_catalog(False),
        _safe_catalog(True),
        return_exceptions=True,
    )
    if isinstance(results[0], BaseException):
        raise results[0]
    upstream = results[0] if isinstance(results[0], list) else []
    full = results[1] if isinstance(results[1], dict) else None
    free = results[2] if isinstance(results[2], dict) else None

    models_map: dict[str, dict] = {}
    for row in upstream:
        if not isinstance(row, dict) or row.get('id') is None:
            continue
        model_id = str(row.get('id')).strip()
        if not model_id:
            continue
        lower = model_id.lower()
        entry = full.get(lower) if full is not None else None
        if not catalog.is_chat_model(model_id, entry):
            continue
        is_free = (lower in free) if free is not None else False
        obj = catalog.normalize_model(row, entry, is_free=is_free)
        if obj is not None:
            models_map[model_id] = obj

    ordered: list[dict] = []
    seen: set[str] = set()
    for featured in C.FEATURED_MODELS:
        if featured in models_map and featured not in seen:
            ordered.append(models_map[featured])
            seen.add(featured)
    for model_id, obj in models_map.items():
        if model_id not in seen:
            ordered.append(obj)
            seen.add(model_id)
    return ordered


# ── 控制台链路（Cookie → tenant / Credits）──────────────────
def _number_equals(value: object, target: float) -> bool:
    if isinstance(value, bool) or value is None:
        return False
    try:
        return float(value) == target
    except (TypeError, ValueError):
        return False


def session_invalid(status: int, body: object) -> bool:
    """控制台会话失效判定（端口自 `dsh-antdigital-credits`）。"""
    if status in (401, 403):
        return True
    if isinstance(body, dict) and body.get('success') is False:
        if _number_equals(body.get('errorCode'), 10002):
            return True
        message = body.get('errorMsg')
        if isinstance(message, str) and re.fullmatch(
                r'forbidden', message.strip(), re.I):
            return True
        detail = body.get('errorDetail')
        if isinstance(detail, str) and re.search(
                r'verifyUserSession failed', detail, re.I):
            return True
    return False


_CONSOLE_EXPIRED_RE = re.compile(
    r'HTTP 40[13]|Forbidden|Unauthorized|verifyUserSession|'
    r'errorCode"?:\s*10002|<!doctype html|<html',
    re.I)


def looks_like_console_session_expired(err: object = '',
                                       raw_text: object = '') -> bool:
    text = f'{err or ""} {raw_text or ""}'
    return bool(_CONSOLE_EXPIRED_RE.search(text))


def find_tenant_id(payload: object) -> str:
    """递归找 `tenantId`（大小写不敏感，支持字符串 / 数字，防环）。"""
    seen: set[int] = set()

    def walk(node: object, depth: int) -> str:
        if depth > 8 or node is None or not isinstance(node, (dict, list)):
            return ''
        oid = id(node)
        if oid in seen:
            return ''
        seen.add(oid)
        if isinstance(node, list):
            for item in node:
                found = walk(item, depth + 1)
                if found:
                    return found
            return ''
        for key, entry in node.items():
            if isinstance(key, str) and re.fullmatch(r'tenantid', key, re.I):
                if isinstance(entry, (str, int, float)) \
                        and not isinstance(entry, bool):
                    if isinstance(entry, float) and entry.is_integer():
                        text = str(int(entry))
                    else:
                        text = str(entry)
                    if text.strip():
                        return text.strip()
        for entry in node.values():
            found = walk(entry, depth + 1)
            if found:
                return found
        return ''

    return walk(payload, 0)


def _error_message(payload: object, text: str) -> str:
    if isinstance(payload, dict):
        for key in ('errorMsg', 'errorDetail', 'message', 'msg'):
            value = payload.get(key)
            if value:
                return str(value)
    return gw.body_said(text)[:180]


async def fetch_credit_overview(tenant_id: str, cookie: str, *,
                                proxy: str | None = None,
                                timeout: float = C.CONSOLE_TIMEOUT) -> dict:
    """读控制台 Credits 概览；会话失效统一抛 `login_expired`（401）。"""
    tenant = str(tenant_id or '').strip()
    cookie = str(cookie or '').strip()
    if not cookie:
        raise PlatformError('该账号没有绑定控制台 Cookie', status=400,
                            code='no_cookie')
    if not tenant:
        raise PlatformError('该账号缺少租户 ID（tenantId），无法查询积分',
                            status=400, code='no_tenant_id')
    url = (f'{C.CONSOLE_BASE}/api/v1/tenants/'
           f'{quote(tenant, safe="")}/credit/plan/overview')
    headers = _console_headers(cookie, referer=C.CONSOLE_REFERER)
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=gw.selected_proxy(proxy), lane='dtmaas') as client:
            response = await client.get(url, headers=headers,
                                        follow_redirects=False)
    except httpx.HTTPError as exc:
        raise gw.network_error('DTMaaS 控制台', exc) from exc

    status = response.status_code
    text = response.text
    payload = _json_or_none(text)
    if 300 <= status < 400:
        raise _console_expired_error()
    if session_invalid(status, payload):
        raise _console_expired_error()
    if status >= 400:
        message = _error_message(payload, text)
        if looks_like_console_session_expired(f'HTTP {status}',
                                              f'{message} {text}'):
            raise _console_expired_error()
        raise PlatformError(
            f'控制台额度接口返回 HTTP {status}'
            + (f'：{message}' if message else ''),
            status=502, code='upstream_error', payload=payload)
    if payload is None:
        if looks_like_console_session_expired('', text):
            raise _console_expired_error()
        raise PlatformError('控制台额度接口返回的不是 JSON', status=502,
                            code='bad_upstream')
    if isinstance(payload, dict) and payload.get('success') is False:
        message = str(payload.get('errorMsg')
                      or payload.get('errorDetail')
                      or 'DTMaaS console error')
        if looks_like_console_session_expired(message, text):
            raise _console_expired_error()
        raise PlatformError(f'控制台额度接口返回错误：{message}', status=502,
                            code='upstream_error', payload=payload)
    data = (payload.get('data') if isinstance(payload, dict)
            and 'data' in payload else payload)
    if not isinstance(data, dict):
        raise PlatformError('credit plan overview 返回格式异常', status=502,
                            code='bad_upstream')
    return data


async def probe_user_info(cookie: str, *, proxy: str | None = None,
                          timeout: float = C.CONSOLE_TIMEOUT) -> str:
    """用控制台 Cookie 调 `userInfo`，解析并返回 `tenantId`。"""
    cookie = str(cookie or '').strip()
    if not cookie:
        raise PlatformError('该账号没有绑定控制台 Cookie', status=400,
                            code='no_cookie')
    url = C.CONSOLE_BASE + C.USER_INFO_PATH
    headers = _console_headers(cookie, referer=C.CONSOLE_BASE + '/')
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=gw.selected_proxy(proxy), lane='dtmaas') as client:
            response = await client.get(url, headers=headers,
                                        follow_redirects=False)
    except httpx.HTTPError as exc:
        raise gw.network_error('DTMaaS 控制台', exc) from exc

    status = response.status_code
    text = response.text
    payload = _json_or_none(text)
    if 300 <= status < 400:
        raise _console_expired_error()
    if session_invalid(status, payload):
        raise _console_expired_error()
    if status >= 400:
        message = _error_message(payload, text)
        if looks_like_console_session_expired(f'HTTP {status}',
                                              f'{message} {text}'):
            raise _console_expired_error()
        raise PlatformError(
            f'控制台账号信息返回 HTTP {status}'
            + (f'：{message}' if message else ''),
            status=502, code='upstream_error', payload=payload)
    if payload is None:
        if looks_like_console_session_expired('', text):
            raise _console_expired_error()
        raise PlatformError('控制台账号信息返回的不是 JSON', status=502,
                            code='bad_upstream')
    if isinstance(payload, dict) and payload.get('success') is False:
        message = str(payload.get('errorMsg')
                      or payload.get('errorDetail')
                      or 'DTMaaS console error')
        if looks_like_console_session_expired(message, text):
            raise _console_expired_error()
        raise PlatformError(f'控制台账号信息返回错误：{message}', status=502,
                            code='upstream_error', payload=payload)
    tenant = find_tenant_id(payload)
    if not tenant:
        raise PlatformError('控制台账号信息中没有 tenantId', status=502,
                            code='no_tenant_id')
    return tenant


# ── 控制台概览 → 积分快照 ───────────────────────────────────
def _parse_time(value: object) -> float | None:
    """上游时间 → epoch 秒；兼容秒 / 毫秒时间戳与 ISO 字符串。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = _num(value)
        if number is None or number <= 0:
            return None
        seconds = number / 1000.0 if number >= 1e11 else number
        return seconds
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if re.fullmatch(r'\d+(?:\.\d+)?', text):
            return _parse_time(float(text))
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}', text):
            try:
                parsed = datetime.strptime(text, '%Y-%m-%d').replace(
                    tzinfo=timezone.utc)
            except ValueError:
                return None
            return parsed.timestamp()
        iso = text.replace('Z', '+00:00').replace('z', '+00:00')
        try:
            parsed = datetime.fromisoformat(iso)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.astimezone()
        return parsed.timestamp()
    return None


def credits_from_overview(data: dict, *, now: float | None = None) -> dict:
    """控制台 overview → 归一化 Credits 快照（含套餐明细与最早到期）。"""
    if not isinstance(data, dict):
        raise PlatformError('credit plan overview 返回格式异常', status=502,
                            code='bad_upstream')
    current = time.time() if now is None else float(now)
    total = _num(data.get('totalCredit'))
    remaining = _num(data.get('totalRemainingCredit'))
    if remaining is None:
        remaining = _num(data.get('totalRemainCredit'))
    consumed = _num(data.get('totalConsumedCredit'))
    if consumed is None and total is not None and remaining is not None:
        consumed = max(0.0, total - remaining)
    if total is None and consumed is not None and remaining is not None:
        total = consumed + remaining
    monthly = _num(data.get('monthlyConsumedCredit'))
    if total is None and remaining is None and consumed is None:
        raise PlatformError('控制台额度接口缺少额度数值', status=502,
                            code='bad_upstream')
    remain_value = remaining
    if remain_value is None and total is not None and consumed is not None:
        remain_value = max(0.0, total - consumed)
    if remain_value is None:
        remain_value = 0.0

    active = data.get('activePackages') \
        if isinstance(data.get('activePackages'), list) else []
    packages: list[dict] = []
    expires: list[dict] = []
    for raw in active:
        if not isinstance(raw, dict):
            continue
        p_total = _num(raw.get('totalCredit'))
        p_remain = _num(raw.get('remainingCredit'))
        p_used = _num(raw.get('usedCredit'))
        if p_used is None and p_total is not None and p_remain is not None:
            p_used = max(0.0, p_total - p_remain)
        name = ''
        for key in ('packageDisplayName', 'packageName', 'packageCode'):
            value = raw.get(key)
            if value is not None and str(value).strip():
                name = str(value).strip()
                break
        if not name:
            name = 'Credits 套餐'
        expire_at = _parse_time(raw.get('expireTime'))
        expire_days = _num(raw.get('expireDays'))
        if expire_at is None and expire_days is not None and expire_days > 0:
            expire_at = current + expire_days * 86400.0
        packages.append({
            'name': name,
            'total': p_total,
            'remaining': p_remain,
            'used': p_used,
            'expire_at': int(expire_at) if expire_at and expire_at > 0
            else None,
            'expire_days': expire_days,
        })
        if p_remain is not None and p_remain > 0 \
                and expire_at is not None and expire_at > 0:
            expires.append({
                'amount': float(p_remain),
                'expire_at': int(expire_at),
                'label': name,
            })
    expires.sort(key=lambda item: item['expire_at'])

    next_expire_at: int | None = (expires[0]['expire_at'] if expires
                                  else None)
    if next_expire_at is None:
        nearest_days = _num(data.get('nearestExpireDays'))
        if nearest_days is not None and nearest_days > 0:
            # 控制台只给相对天数：按本地日终归一，避免伪装成精确到毫秒。
            local = datetime.fromtimestamp(
                current + nearest_days * 86400.0).replace(
                    hour=23, minute=59, second=59, microsecond=999000)
            next_expire_at = int(local.timestamp())

    return {
        'credits': int(round(remain_value)),
        'remain': remain_value,
        'limit': total,
        'used': consumed,
        'monthly_used': monthly,
        'unit': 'credits',
        'expires': expires,
        'next_expire_at': next_expire_at,
        'packages': packages,
    }
