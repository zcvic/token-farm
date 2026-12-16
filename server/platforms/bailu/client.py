"""BAILU 上游协议层（API Key 对话 + 门户 Cookie 积分 / 签到）。

边界与其它平台一致：本模块只做「协议翻译」，不含选号、冷却、会话粘性；那些
策略在 `adapter.py`。

两条链路：

  · **网关链路**（`bailucode.com/openapi/v1`，API Key）：OpenAI 兼容对话 +
    模型目录；
  · **门户链路**（`bailucode.com`，Cookie）：页面 `var S = {...}` 读积分，
    `POST /api/auth` / `/api/api_keys` 领取签到与促销。
"""
from __future__ import annotations

import json
import re
from typing import Any

import httpx

from ... import config
from .. import openai_gateway as gw
from ..base import PlatformError
from . import constants as C

__all__ = ['chat', 'open_chat', 'fetch_models', 'portal_state', 'claim',
           'credits_from_state']


# ── 网关链路（OpenAI 兼容）─────────────────────────────────
def _auth_key(auth: object) -> str:
    return str((auth or {}).get('key') or '').strip()


def _headers(api_key: str) -> dict[str, str]:
    return {
        'Authorization': f'Bearer {api_key}',
        'Accept': 'application/json',
        'Content-Type': 'application/json',
        'User-Agent': C.UA,
    }


def _parse_models(payload: object) -> list[dict]:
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
            model_id = str(raw.get('id') or raw.get('name') or '').strip()
            entry = dict(raw)
            entry['id'] = model_id
        else:
            continue
        if not model_id or model_id.lower() in seen:
            continue
        seen.add(model_id.lower())
        out.append(entry)
    return out


async def chat(auth: object, payload: dict, *, proxy: str | None = None,
               timeout: float = C.CHAT_TIMEOUT) -> dict:
    key = _auth_key(auth)
    if not key:
        raise PlatformError('BAILU 账号缺少 API Key', status=401,
                            code='login_expired')
    return await gw.chat_json(C.BASE_URL + C.CHAT_PATH, headers=_headers(key),
                              body=payload, proxy=proxy, timeout=timeout,
                              lane='bailu', label='BAILU')


async def open_chat(auth: object, payload: dict, *, proxy: str | None = None,
                    idle_timeout: float = C.CHAT_IDLE_TIMEOUT) -> httpx.Response:
    key = _auth_key(auth)
    if not key:
        raise PlatformError('BAILU 账号缺少 API Key', status=401,
                            code='login_expired')
    headers = {**_headers(key), 'Accept': 'text/event-stream'}
    return await gw.open_stream(C.BASE_URL + C.CHAT_PATH, headers=headers,
                                body=payload, proxy=proxy,
                                idle_timeout=idle_timeout, lane='bailu',
                                label='BAILU')


async def fetch_models(auth: object, *, proxy: str | None = None,
                       timeout: float = C.MODELS_TIMEOUT) -> list[dict]:
    key = _auth_key(auth)
    if not key:
        raise PlatformError('BAILU 账号缺少 API Key', status=401,
                            code='login_expired')
    payload = await gw.get_json(C.BASE_URL + C.MODELS_PATH,
                                headers=_headers(key), proxy=proxy,
                                timeout=timeout, lane='bailu', label='BAILU')
    return _parse_models(payload)


# ── 门户链路（积分 / 签到）──────────────────────────────────
def _portal_headers(cookie: str) -> dict[str, str]:
    return {
        'Cookie': cookie,
        'Accept': 'text/html,application/xhtml+xml,application/json',
        'User-Agent': C.PORTAL_UA,
    }


def _extract_var(html: str, name: str) -> object:
    """从页面里取 `var <name> = {...}` 的 JSON 对象（括号配平 + 跳过字符串）。"""
    match = re.search(r'var\s+' + re.escape(name) + r'\s*=\s*', html)
    if not match:
        return None
    i = match.end()
    if i >= len(html) or html[i] != '{':
        return None
    start = i
    depth = 0
    in_str = False
    esc = False
    quote = ''
    while i < len(html):
        ch = html[i]
        if in_str:
            if esc:
                esc = False
            elif ch == '\\':
                esc = True
            elif ch == quote:
                in_str = False
        else:
            if ch in ('"', "'"):
                in_str = True
                quote = ch
            elif ch == '{':
                depth += 1
            elif ch == '}':
                depth -= 1
                if depth == 0:
                    text = html[start:i + 1]
                    try:
                        return json.loads(text)
                    except ValueError:
                        return None
        i += 1
    return None


_BOOT_RE = re.compile(r'<script\b[^>]*\bid=(["\'])wl-boot-data\1[^>]*>(.*?)</script>',
                      re.I | re.S)
# `_tokensPerCredit` 是**我们注入**的私有键（页面下发值），不是页面字段。
_BOOT_RATE_KEY = '_tokensPerCredit'


def _extract_boot(html: str) -> tuple[dict, float] | None:
    """门户页 → (钱包状态, tokensPerCredit)；认不出返回 None。

    2026-12-14（页面 v=202612140002）起 `/auth/` 把启动数据放进
    `<script id="wl-boot-data" type="application/json">{version, tokensPerCredit,
    state}</script>`：**每积分对应的 token 数随页面下发**（旧页面固定 1000）。
    旧形态 `var S = {...}` 仍然认（参考仓 bailucode 0.6.8，MIT）。
    """
    match = _BOOT_RE.search(html or '')
    if match:
        try:
            boot = json.loads(match.group(2).strip())
        except ValueError:
            boot = None
        if isinstance(boot, dict) and isinstance(boot.get('state'), dict):
            rate = _num(boot.get('tokensPerCredit'))
            return boot['state'], (rate if rate and rate > 0
                                   else C.ADDON_TOKENS_PER_CREDIT)
    legacy = _extract_var(html, 'S')
    if isinstance(legacy, dict):
        return legacy, C.ADDON_TOKENS_PER_CREDIT
    return None


async def portal_state(cookie: str, *, proxy: str | None = None,
                       timeout: float = C.PORTAL_TIMEOUT) -> dict:
    """读门户页面内嵌 `wl-boot-data` / `var S`；302 = 会话过期、403 = Cloudflare。

    返回值是钱包状态（`code` / `api` / `claims` / `packs` …），另带一个
    私有键 `_tokensPerCredit`（页面下发的积分换算率，旧页面为 1000）。
    """
    if not str(cookie or '').strip():
        raise PlatformError('该账号没有绑定门户 Cookie', status=400,
                            code='no_cookie')
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=gw.selected_proxy(proxy), lane='bailu') as client:
            response = await client.get(C.PORTAL_BASE + C.AUTH_PAGE_PATH,
                                        headers=_portal_headers(cookie),
                                        follow_redirects=False)
    except httpx.HTTPError as exc:
        raise gw.network_error('BAILU 门户', exc) from exc
    if response.status_code in (301, 302, 303, 307, 308):
        raise PlatformError('门户会话已过期，请重新登录后粘贴 Cookie',
                            status=401, code='login_expired')
    if response.status_code == 403:
        raise PlatformError('门户要求人机验证（Cloudflare），请在浏览器完成验证后'
                            '重新粘贴 Cookie', status=403, code='captcha')
    if response.status_code >= 400:
        said = gw.body_said(response.text, secrets=(cookie,))
        raise PlatformError(
            f'BAILU 门户返回 HTTP {response.status_code}'
            + (f'：{said}' if said else ''),
            status=502, code='upstream_error')
    state = _extract_boot(response.text)
    if not state:
        raise PlatformError('门户页面结构异常：未找到 wl-boot-data / var S 数据',
                            status=502, code='bad_upstream')
    wallet, rate = state
    wallet[_BOOT_RATE_KEY] = rate
    return wallet


async def claim(cookie: str, kind: str, *, captcha_ticket: str = '',
                proxy: str | None = None,
                timeout: float = C.PORTAL_TIMEOUT) -> dict:
    """领取一项（checkin / anthropic / openclaw），带可选人机验证 ticket。

    返回 `{ok, already, message, raw}`。可重试的上游故障（5xx / 429 / 非 JSON）
    抛 `PlatformError`；被拒（需人机验证等）以 `ok=False` 原话上报。
    """
    spec = C.CLAIM_ACTIONS.get(kind)
    if not spec:
        raise PlatformError(f'未知签到项：{kind}', status=400,
                            code='bad_request')
    path, action = spec
    body: dict[str, Any] = {'action': action}
    if captcha_ticket:
        body['captcha_ticket'] = captcha_ticket
    headers = _portal_headers(cookie)
    headers['Content-Type'] = 'application/json'
    headers['Accept'] = 'application/json'
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=gw.selected_proxy(proxy), lane='bailu') as client:
            response = await client.post(
                C.PORTAL_BASE + path, headers=headers,
                content=json.dumps(body, ensure_ascii=False).encode('utf-8'))
    except httpx.HTTPError as exc:
        raise gw.network_error('BAILU 签到', exc) from exc
    if response.status_code in (301, 302, 303, 307, 308):
        raise PlatformError('门户会话已过期', status=401, code='login_expired')
    if response.status_code == 429 or response.status_code >= 500:
        # 参考实现口径：这几类「下次再试」，不当成被拒；正文里的话附在后面
        # （plugins#2342），否则只剩一个状态码，看不出是限流还是网关错误。
        said = gw.body_said(response.text, secrets=(cookie,))
        raise PlatformError(
            '签到服务暂时不可用，请稍后再试'
            + (f'（HTTP {response.status_code}：{said}）' if said else ''),
            status=502, code='upstream_error')
    data = gw.json_or_none(response)
    if data is None:
        said = gw.body_said(response.text, secrets=(cookie,))
        raise PlatformError(
            '签到响应不是 JSON' + (f'：{said}' if said else ''),
            status=502, code='upstream_error')
    if response.status_code >= 400:
        raise PlatformError(gw.error_text(data, f'HTTP {response.status_code}'),
                            status=400, code='bad_request', payload=data)
    success = bool(data.get('success') or data.get('already_claimed'))
    return {
        'ok': success,
        'already': bool(data.get('already_claimed')),
        'message': gw.error_text(data, '') or ('已领取' if success else ''),
        'raw': data,
    }


# ── 门户状态 → 积分快照 ─────────────────────────────────────
def _num(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def credits_from_state(state: dict) -> dict:
    """钱包状态 → 归一化积分：`planRemain` + `addonTokens ÷ tokensPerCredit`。

    换算率自 2026-12-14 起由页面下发（`_tokensPerCredit`；见 `_extract_boot`），
    旧页面 / 取不到时按固定 1000（`C.ADDON_TOKENS_PER_CREDIT`）。

    `quota` 兜底口径同参考仓 bailucode 0.6.8：没有 `api.quotaEff` 时按
    `max(api.quota, api.usedEff) + api.addonRem` 估算（页面只在部分账号下发
    `quotaEff`）。
    """
    code = state.get('code') if isinstance(state.get('code'), dict) else {}
    api = state.get('api') if isinstance(state.get('api'), dict) else {}
    plan_remain = _num(code.get('planRemain')) or 0.0
    plan_quota = _num(code.get('planQuota'))
    addon_tokens = _num(code.get('addonTokens')) or 0.0
    rate = _num(state.get(_BOOT_RATE_KEY))
    if rate is None:
        rate = _num(state.get('tokensPerCredit'))
    if not rate or rate <= 0:
        rate = C.ADDON_TOKENS_PER_CREDIT
    addon_credits = addon_tokens / rate
    total = plan_remain + addon_credits
    used = _num(api.get('usedEff'))
    quota = _num(api.get('quotaEff'))
    if quota is None and used is not None:
        raw_quota = _num(api.get('quota'))
        if raw_quota is not None:
            quota = max(raw_quota, used) + (_num(api.get('addonRem')) or 0.0)
    packs = []
    raw_packs = state.get('packs')
    for pack in raw_packs if isinstance(raw_packs, list) else []:
        if not isinstance(pack, dict):
            continue
        amount = _num(pack.get('u'))
        if amount is None:
            amount = _num(pack.get('q'))
        if amount is None:
            continue
        packs.append({'amount': amount})
    return {
        'credits': int(round(total)),
        'remain': total,
        'limit': plan_quota,
        'used': used,
        'quota': quota,
        'addon_credits': addon_credits,
        'plan_remain': plan_remain,
        'packs': packs,
    }
