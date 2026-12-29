"""CCode 上游协议层（OpenAI 兼容对话 + 只读额度 / 用量端点）。

边界与其它平台一致：本模块只做「协议翻译」，不含选号、冷却、会话粘性；那些
策略在 `adapter.py`。

关键协议事实（详见 `constants.py` 顶注）：

  · chat 走 `POST https://api.ccode.si/v1/chat/completions`，必须带
    `User-Agent: Bun/1.4.2` + `x-ccode-client: ccode/1.12.9`，且
    `messages[0]` 是带 `SYSTEM_OPENING` 前缀的 system 消息；
  · 只读端点 `/models` `/limits` `/key` `/usage` 带插件 UA
    `magpie-ccode/1.0.0` + `x-ccode-client`；
  · 403 只把 JSON 体 `error.code == "plan_required"` 改写成双语提示，其余
    （含非 JSON 的 WAF / Cloudflare 页、401）原样透传。
"""
from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any

import httpx

from .. import openai_gateway as gw
from ..base import PlatformError
from . import constants as C

__all__ = [
    'with_system_opening', 'inject_opening', 'chat', 'open_chat',
    'fetch_models', 'fetch_limits', 'fetch_key', 'fetch_usage',
    'fmt_usd', 'limits_to_magpie', 'key_to_magpie', 'usage_to_snapshot',
    'parse_epoch', 'parse_epoch_ms', 'parse_models',
]


# ── 请求头 ──────────────────────────────────────────────────
def _auth_key(auth: object) -> str:
    if not isinstance(auth, dict):
        return ''
    return str(auth.get('key') or '').strip()


def _read_headers(api_key: str) -> dict[str, str]:
    return {
        'Authorization': f'Bearer {api_key}',
        'Accept': 'application/json',
        'User-Agent': C.UA,
        'x-ccode-client': C.CLIENT_TAG,
    }


def _chat_headers(api_key: str, *, stream: bool = False) -> dict[str, str]:
    return {
        'Authorization': f'Bearer {api_key}',
        'Accept': 'text/event-stream' if stream else 'application/json',
        'Content-Type': 'application/json',
        # 1.12.9 三门校验：chat 主车道的 UA 必须就是 Bun/1.4.2（值敏感）。
        'User-Agent': C.CHAT_USER_AGENT,
        'x-ccode-client': C.CLIENT_TAG,
    }


# ── chat 门槛：把 SYSTEM_OPENING 放进 messages[0] ───────────
def with_system_opening(messages: object) -> list:
    """返回带开头句的新消息列表；不修改入参（及其元素）。

    与参考实现 `withSystemOpening` 同语义：

      · 首条是 system 且 content 是字符串：已以开头句打头则原样（返回副本），
        否则在 content 前补 `SYSTEM_OPENING + "\\n\\n"`；
      · 首条是 system 但 content 不是字符串（例如多模态列表）：不改写，
        原样返回列表副本；
      · 首条不是 system / 列表为空 / 非列表：在最前面 unshift 一条 system。
    """
    items: list = list(messages) if isinstance(messages, list) else []
    if items and isinstance(items[0], dict) and items[0].get('role') == 'system':
        first = items[0]
        content = first.get('content')
        if not isinstance(content, str):
            return items
        if content.startswith(C.SYSTEM_OPENING):
            return items
        return [
            {**first, 'content': f'{C.SYSTEM_OPENING}\n\n{content}'},
            *items[1:],
        ]
    return [{'role': 'system', 'content': C.SYSTEM_OPENING}, *items]


def inject_opening(payload: dict) -> dict:
    """复制请求体并注入系统开头句（绝不原地改调用方 payload / messages）。"""
    if not isinstance(payload, dict):
        return payload
    out = dict(payload)
    out['messages'] = with_system_opening(payload.get('messages'))
    return out


# ── 403 plan_required 改写 ──────────────────────────────────
def _plan_required_error(exc: PlatformError) -> PlatformError | None:
    """只认 JSON 体 `error.code == "plan_required"` 的 403。

    `gw.response_error` 把 403 统一映成 `status=401, code='login_expired'`，
    所以这里只看 `payload` 里的精确 code，不看转换后的 status；非 JSON 的 403
    （payload 为 None）与其他 code（如 `model_not_allowed`）一律不动。
    """
    payload = exc.payload
    if not isinstance(payload, dict):
        return None
    error = payload.get('error')
    if not isinstance(error, dict) or error.get('code') != 'plan_required':
        return None
    return PlatformError(C.PLAN_REQUIRED_TEXT, status=403,
                         code='plan_required', payload=payload)


def _rewrite_or_reraise(exc: PlatformError) -> None:
    rewritten = _plan_required_error(exc)
    if rewritten is not None:
        raise rewritten from exc
    raise exc


async def chat(auth: object, payload: dict, *, proxy: str | None = None,
               timeout: float = C.CHAT_TIMEOUT) -> dict:
    key = _auth_key(auth)
    if not key:
        raise PlatformError('CCode 账号缺少 API Key', status=401,
                            code='login_expired')
    body = inject_opening(payload)
    try:
        return await gw.chat_json(
            C.BASE_URL + C.CHAT_PATH, headers=_chat_headers(key), body=body,
            proxy=proxy, timeout=timeout, lane='ccode', label='CCode')
    except PlatformError as exc:
        _rewrite_or_reraise(exc)


async def open_chat(auth: object, payload: dict, *, proxy: str | None = None,
                    idle_timeout: float = C.CHAT_IDLE_TIMEOUT) -> httpx.Response:
    key = _auth_key(auth)
    if not key:
        raise PlatformError('CCode 账号缺少 API Key', status=401,
                            code='login_expired')
    body = inject_opening(payload)
    try:
        return await gw.open_stream(
            C.BASE_URL + C.CHAT_PATH,
            headers=_chat_headers(key, stream=True), body=body, proxy=proxy,
            idle_timeout=idle_timeout, lane='ccode', label='CCode')
    except PlatformError as exc:
        _rewrite_or_reraise(exc)


# ── 只读端点 ────────────────────────────────────────────────
def parse_models(payload: object) -> list[dict]:
    """`/models` 响应 → 原始条目列表（`data` / `models` / 裸列表都认）。"""
    rows: object = payload
    if isinstance(payload, dict):
        rows = payload.get('data')
        if not isinstance(rows, list):
            rows = payload.get('models')
    if not isinstance(rows, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for raw in rows:
        if isinstance(raw, str):
            model_id = raw.strip()
            entry = {'id': model_id}
        elif isinstance(raw, dict):
            model_id = str(raw.get('id') or raw.get('model')
                           or raw.get('name') or '').strip()
            entry = {**raw, 'id': model_id}
        else:
            continue
        if not model_id or model_id.lower() in seen:
            continue
        seen.add(model_id.lower())
        out.append(entry)
    return out


async def fetch_models(auth: object, *, proxy: str | None = None,
                       timeout: float = C.MODELS_TIMEOUT) -> list[dict]:
    key = _auth_key(auth)
    if not key:
        raise PlatformError('CCode 账号缺少 API Key', status=401,
                            code='login_expired')
    payload = await gw.get_json(
        C.BASE_URL + C.MODELS_PATH, headers=_read_headers(key), proxy=proxy,
        timeout=timeout, lane='ccode', label='CCode')
    return parse_models(payload)


async def fetch_limits(auth: object, *, proxy: str | None = None,
                       timeout: float = C.LIMITS_TIMEOUT) -> dict:
    key = _auth_key(auth)
    if not key:
        raise PlatformError('CCode 账号缺少 API Key', status=401,
                            code='login_expired')
    payload = await gw.get_json(
        C.BASE_URL + C.LIMITS_PATH, headers=_read_headers(key), proxy=proxy,
        timeout=timeout, lane='ccode', label='CCode')
    return payload if isinstance(payload, dict) else {}


async def fetch_key(auth: object, *, proxy: str | None = None,
                    timeout: float = C.KEY_TIMEOUT) -> dict:
    key = _auth_key(auth)
    if not key:
        raise PlatformError('CCode 账号缺少 API Key', status=401,
                            code='login_expired')
    payload = await gw.get_json(
        C.BASE_URL + C.KEY_PATH, headers=_read_headers(key), proxy=proxy,
        timeout=timeout, lane='ccode', label='CCode')
    return payload if isinstance(payload, dict) else {}


async def fetch_usage(auth: object, *, days: int = C.USAGE_DEFAULT_DAYS,
                      proxy: str | None = None,
                      timeout: float = C.USAGE_TIMEOUT) -> dict:
    key = _auth_key(auth)
    if not key:
        raise PlatformError('CCode 账号缺少 API Key', status=401,
                            code='login_expired')
    try:
        window = int(days)
    except (TypeError, ValueError):
        window = C.USAGE_DEFAULT_DAYS
    if window <= 0:
        window = C.USAGE_DEFAULT_DAYS
    url = f'{C.BASE_URL}{C.USAGE_PATH}?days={window}'
    payload = await gw.get_json(
        url, headers=_read_headers(key), proxy=proxy, timeout=timeout,
        lane='ccode', label='CCode')
    return payload if isinstance(payload, dict) else {}


# ── 数值 / 金额格式化（对齐参考实现 fmtUsd）─────────────────
def _num(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _js_round(value: float) -> int:
    """JS `Math.round`：.5 向正无穷取整（Python round 是银行家舍入）。"""
    return int(math.floor(value + 0.5))


def _trim_fixed(value: float, decimals: int) -> str:
    text = f'{value:.{decimals}f}'
    if '.' in text:
        text = text.rstrip('0').rstrip('.')
    if text in ('-0', ''):
        return '0'
    return text


def fmt_usd(v: object) -> str:
    """美元金额 → JS 风格数字串（0.000615 → "0.00062"）。"""
    n = _num(v)
    if n is None:
        n = 0.0
    a = abs(n)
    if a >= 100:
        return str(_js_round(n))
    if a >= 1:
        return _trim_fixed(_js_round(n * 100) / 100, 2)
    if a >= 0.01:
        return _trim_fixed(_js_round(n * 1000) / 1000, 3)
    return _trim_fixed(_js_round(n * 100000) / 100000, 5)


def parse_epoch_ms(value: object) -> int | None:
    """ISO 8601 → epoch 毫秒（对齐 JS `Date.parse(...)`）；解析失败返回 None。"""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(('Z', 'z')):
        text = text[:-1] + '+00:00'
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    try:
        return int(round(parsed.timestamp() * 1000))
    except (OverflowError, OSError, ValueError):
        return None


def parse_epoch(value: object) -> int | None:
    """ISO 8601 → epoch 秒（`Date.parse(...) / 1000` 取整）；解析失败返回 None。"""
    ms = parse_epoch_ms(value)
    return ms // 1000 if ms is not None else None


def _percent(used: float, limit: float) -> float:
    return _js_round((used / limit) * 1000) / 10


# ── 额度 / 余额映射 ─────────────────────────────────────────
def limits_to_magpie(data: object) -> dict:
    """`GET /v1/limits` → `{plan, windows[]}`（美元三池，参考实现同口径）。"""
    if not isinstance(data, dict) or not isinstance(data.get('windows'), dict) \
            or not data.get('windows'):
        return {'error': C.EMPTY_LIMITS_ERROR, 'windows': []}
    windows: list[dict] = []
    for key, label in C.WINDOW_NAMES.items():
        w = data['windows'].get(key)
        if not isinstance(w, dict):
            continue
        limit = _num(w.get('limit'))
        if limit is None or limit <= 0:
            continue
        used = _num(w.get('used'))
        if used is None:
            used = 0.0
        item: dict[str, Any] = {
            'name': label,
            'used': _percent(used, limit),
            'span': C.WINDOW_SPANS[key],
            'display': f'${fmt_usd(used)} / ${fmt_usd(limit)}',
            'amount': used,
            'limit': limit,
            'unit': 'usd',
        }
        resets_at = w.get('resets_at')
        if resets_at:
            epoch_ms = parse_epoch_ms(resets_at)
            if epoch_ms is not None:
                item['resetsAt'] = epoch_ms
        windows.append(item)
    plan = data.get('plan')
    return {
        'plan': f"CCode {plan if plan is not None else 'unknown'}",
        'windows': windows,
    }


def key_to_magpie(data: object) -> dict | None:
    """`GET /v1/key` → 付费余额窗口；free plan（`credits.limit=0`）返回 None。

    语义对齐参考实现：`used` = 已用百分比、`amount` = 已用金额（不是剩余）。
    """
    if not isinstance(data, dict):
        return None
    credits = data.get('credits') if isinstance(data.get('credits'), dict) else {}
    limit = _num(credits.get('limit'))
    if limit is None or limit <= 0:
        return None
    used = _num(credits.get('used'))
    if used is None:
        used = 0.0
    remaining = _num(credits.get('remaining'))
    if remaining is None:
        remaining = max(limit - used, 0.0)
    return {
        'name': 'Balance / 余额',
        'used': _percent(used, limit),
        'span': 30 * 86400,
        'display': f'${fmt_usd(remaining)} left of ${fmt_usd(limit)}',
        'amount': used,
        'limit': limit,
        'unit': 'usd',
    }


def usage_to_snapshot(data: object) -> dict:
    """`GET /v1/usage?days=30` → 归一化汇总（totals + 按天/模型明细）。"""
    if not isinstance(data, dict):
        return {}

    def _count(value: object) -> int:
        number = _num(value)
        return int(number) if number is not None else 0

    def _money(value: object) -> float:
        number = _num(value)
        return float(number) if number is not None else 0.0

    def _row(raw: object) -> dict | None:
        if not isinstance(raw, dict):
            return None
        return {
            'date': str(raw.get('date') or ''),
            'model': str(raw.get('model') or ''),
            'requests': _count(raw.get('requests')),
            'input_tokens': _count(raw.get('input_tokens')),
            'output_tokens': _count(raw.get('output_tokens')),
            'reasoning_tokens': _count(raw.get('reasoning_tokens')),
            'cache_read_tokens': _count(raw.get('cache_read_tokens')),
            'cost': _money(raw.get('cost')),
        }

    totals_raw = data.get('totals') if isinstance(data.get('totals'), dict) else {}
    rows_raw = data.get('data') if isinstance(data.get('data'), list) else []
    days = [row for raw in rows_raw if (row := _row(raw)) is not None]
    return {
        'from': str(data.get('from') or ''),
        'to': str(data.get('to') or ''),
        'totals': {
            'requests': _count(totals_raw.get('requests')),
            'input_tokens': _count(totals_raw.get('input_tokens')),
            'output_tokens': _count(totals_raw.get('output_tokens')),
            'cost': _money(totals_raw.get('cost')),
        },
        'days': days,
    }
