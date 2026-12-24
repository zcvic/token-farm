"""Discovery 上游协议层（API Key + 控制台 Token）。

边界与其它平台一致：本模块只做「协议翻译」，不含选号、冷却、会话粘性；
那些策略在 `adapter.py`。

两条链路：

  · **API 链路**（`discovery-api.intern-ai.org.cn`，API Key）：
      - `GET /v1/models` —— 模型目录，同时是**额度探针**（200 = 还有额度，
        429 `quota_exceeded` = 耗尽，429 `rate_limit_exceeded` = 仅限流）；
      - `POST /v1/chat/completions` —— OpenAI 兼容对话，流式原样透传。
  · **控制台链路**（`discovery.intern-ai.org.cn/api/tokenplan/v1`，uaa-token）：
      - `GET /credits/balance` —— 墨点余额、5h/7d 窗口、限速；
      - `GET /credits/packages` —— 墨点包与到期时间；
      - `POST /users/free-grant` —— 领取当月免费墨点（幂等）；
      - `GET /users/validate` —— 控制台会话是否还有效。

控制台接口认 `Authorization: Bearer <uaa-token>`，但要求浏览器形状的
`origin` / `referer` / `sec-fetch-*` / `sec-ch-ua` 头，缺了会被 WAF 拒。

代理口径与项目其余部分一致：`None` = 用全局代理，`''` = 强制直连
（`trust_env=False`，不读环境代理）。
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import time
from typing import Any
from urllib.parse import quote

import httpx

from ... import config
from .. import openai_gateway as gw
from ..base import PlatformError
from . import constants as C

__all__ = ['probe', 'fetch_models', 'fetch_public_models', 'chat',
           'open_chat', 'parse_error', 'parse_models', 'parse_public_models',
           'normalize_body', 'is_transient_rejection',
           'fetch_credits', 'claim_free_grant', 'validate_console_token',
           'list_keys', 'create_key', 'delete_key',
           'parse_balance', 'parse_packages',
           'jwt_exp', 'token_fresh']


# ── 请求方言归一 ────────────────────────────────────────────
# 上游只认「较早的 OpenAI 兼容面」：o-series / Responses API 那一套字段它不
# 认识，收到就整条 400（参考实现的生产事故：同一请求形状 30 次成功里夹着
# 16 次 400）。这里只改写**上游明确会拒**的部分，其余字段一字不动；标准体
# 进去出来完全不变，重复调用也不会有第二次改动（幂等）。
_ROLE_MAP = {'developer': 'system', 'developer_v2': 'system'}
_STRIP_FIELDS = ('reasoning_effort', 'reasoning', 'verbosity', 'store',
                 'previous_response_id', 'truncation', 'instructions', 'text')


def normalize_body(body: dict) -> tuple[dict, list[str]]:
    """把请求体改写成上游认识的方言，返回 `(新体, 改动清单)`。

    改动清单只用于日志：它是排障时「为什么这次请求和客户端发的不一样」的
    唯一线索，不给客户端看。没有可改的地方时返回**原对象**，调用方据此
    判断要不要替换。
    """
    if not isinstance(body, dict):
        return body, []
    notes: list[str] = []
    out = dict(body)
    for field in _STRIP_FIELDS:
        if field in out:
            out.pop(field, None)
            notes.append(f'stripped:{field}')
    if 'max_completion_tokens' in out:
        value = out.pop('max_completion_tokens')
        if 'max_tokens' in out:
            notes.append('dropped:max_completion_tokens(max_tokens already set)')
        else:
            out['max_tokens'] = value
            notes.append('moved:max_completion_tokens->max_tokens')
    messages = out.get('messages')
    if isinstance(messages, list):
        rewritten: list = []
        changed = False
        for item in messages:
            if not isinstance(item, dict):
                rewritten.append(item)
                continue
            role = item.get('role')
            mapped = _ROLE_MAP.get(role.strip().lower()) \
                if isinstance(role, str) else None
            if mapped and role != mapped:
                # 复制一份再改：`body` 由网关持有，组合会把同一份交给多个成员。
                item = {**item, 'role': mapped}
                notes.append(f'role:{role}->{mapped}')
                changed = True
            rewritten.append(item)
        if changed:
            out['messages'] = rewritten
    if not notes:
        return body, []
    return out, notes


# 慢速 400 的判据（参考实现 35a8d552）：上游把请求收下、处理了十几秒才回
# 「upstream_request_rejected」，那是上游后端抖动，不是客户端写错。这类
# 400 换一把 Key 重试一次往往就过了；schema 级的 400 都在 1 秒内回来，
# 所以「耗时」就是最干净的判别信号。
TRANSIENT_400_CODE = 'upstream_request_rejected'
TRANSIENT_400_MIN_ELAPSED = 10.0


def is_transient_rejection(exc: PlatformError, elapsed: float) -> bool:
    """这次 400 是不是「上游后端拒绝」，值得换 Key 再试一次。"""
    if getattr(exc, 'status', None) != 400:
        return False
    if elapsed < TRANSIENT_400_MIN_ELAPSED:
        return False
    code = str(getattr(exc, 'code', '') or '')
    if code == TRANSIENT_400_CODE:
        return True
    payload = getattr(exc, 'payload', None)
    return parse_error(payload) == TRANSIENT_400_CODE


# ── 通用 ────────────────────────────────────────────────────
def _selected_proxy(proxy: str | None) -> str:
    if proxy is None:
        return config.effective_http_proxy()
    return str(proxy).strip()


def _headers(api_key: str) -> dict[str, str]:
    return {
        'Authorization': f'Bearer {api_key}',
        'Accept': 'application/json',
        'Content-Type': 'application/json',
        'User-Agent': C.UA,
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
        for key in ('message', 'msg', 'detail'):
            if payload.get(key):
                return str(payload[key])
    return fallback


def jwt_exp(token: str) -> float:
    """JWT 的 `exp`（Unix 秒）；不是 JWT / 读不出返回 0。

    控制台 Token（uaa-token）是 JWT 时可以在本地判断是否已过期，不必先打
    上游再吃 401；读不出 exp 的令牌按「未知 → 未过期」处理，最终仍由上游
    401 判定。
    """
    parts = str(token or '').strip().split('.')
    if len(parts) != 3:
        return 0.0
    payload = parts[1]
    try:
        payload += '=' * (-len(payload) % 4)
        data = json.loads(
            base64.urlsafe_b64decode(payload.encode('ascii')).decode('utf-8'))
    except (ValueError, TypeError, UnicodeError, binascii.Error):
        return 0.0
    if not isinstance(data, dict):
        return 0.0
    exp = data.get('exp')
    if isinstance(exp, bool):
        return 0.0
    try:
        value = float(exp)
    except (TypeError, ValueError):
        return 0.0
    return value if value > 0 else 0.0


def token_fresh(token: str, *, now: float | None = None) -> bool:
    """控制台 Token 是否还没过期（没有可解析 exp 时视为可用）。"""
    exp = jwt_exp(token)
    if not exp:
        return True
    current = time.time() if now is None else now
    return exp > current


def parse_error(payload: object) -> str:
    """上游错误体里的稳定错误码（`quota_exceeded` / `rate_limit_exceeded`）。"""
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


def _response_error(response: httpx.Response, text: str,
                    payload: object = None, *,
                    secrets: tuple[object, ...] = ()) -> PlatformError:
    """把上游错误映射成带「该不该换号 / 冻多久」语义的状态码。

    401 = Key 失效（凭证问题，冻了也不会自己好）；
    429 `quota_exceeded` = **额度耗尽**，按 402 上报（适配器据此冻 1 小时，
    而不是按限流的几十秒——额度不会在几十秒内回来）；
    429 其它 = 限流；
    5xx = 上游故障。
    """
    message = gw.body_said(
        _error_text(payload, ''), secrets=secrets) \
        or gw.body_said(text, secrets=secrets) \
        or f'上游 HTTP {response.status_code}'
    status = response.status_code
    code = parse_error(payload)
    if status in (401, 403) or code == C.CODE_INVALID_KEY:
        return PlatformError(message, status=401, code='login_expired',
                             payload=payload)
    if code == 'model_disabled':
        # 上游下线模型时返回 404 + error.suggested_model。原样透传 404，但把
        # 替代模型写进文案：客户端至少知道该改什么，网关不静默改写请求模型。
        suggested = ''
        if isinstance(payload, dict) and isinstance(payload.get('error'), dict):
            suggested = str(payload['error'].get('suggested_model') or '').strip()
        if suggested:
            message = f'{message}（上游建议改用 {suggested}；不会自动改写请求）'
        return PlatformError(message, status=404, code='model_disabled',
                             payload=payload)
    if code == C.CODE_QUOTA:
        return PlatformError(message, status=402, code='quota_exceeded',
                             payload=payload)
    if status == 429 or code == C.CODE_RATE:
        lowered = message.casefold()
        if status == 429 and ('cluster tpm' in lowered
                              or 'cluster rate limit' in lowered):
            # 账户级（Cluster TPM）限流：所有 Key 共享同一个上限，换号逃不掉，
            # 冷却单个账号只会把整池轮着冻一遍。标记出来让适配器等窗口。
            return PlatformError(message, status=429, code='cluster_rate_limited',
                                 retry_after=_retry_after(response), payload=payload)
        return PlatformError(message, status=429, code='rate_limited',
                             retry_after=_retry_after(response), payload=payload)
    if status >= 500:
        return PlatformError(message, status=502, code='upstream_error',
                             payload=payload)
    return PlatformError(message, status=status, code='bad_request',
                         payload=payload)


def _network_error(exc: Exception) -> PlatformError:
    return PlatformError(f'连接 Discovery 失败：{exc}', status=502,
                         code='network_error')


# ── 模型目录 / 额度探针 ─────────────────────────────────────
def parse_models(payload: object) -> list[dict]:
    """解析 `/v1/models`；形状不对返回空表（调用方降级到内置目录）。"""
    if not isinstance(payload, dict):
        return []
    data = payload.get('data')
    if not isinstance(data, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for raw in data:
        if not isinstance(raw, dict):
            continue
        model_id = str(raw.get('id') or '').strip()
        if not model_id or model_id.lower() in seen:
            continue
        seen.add(model_id.lower())
        context = raw.get('context_length') or raw.get('context_window') or 0
        try:
            context = int(context or 0)
        except (TypeError, ValueError):
            context = 0
        out.append({
            'id': model_id,
            'name': str(raw.get('name') or model_id),
            'context_length': context,
            'max_tokens': 0,
            'modalities': ['text'],
            'reasoning': bool(raw.get('reasoning')
                              or raw.get('supports_reasoning')),
            'type': 'chat',
        })
    return out


async def probe(api_key: str, *, proxy: str | None = None,
                timeout: float = C.MODELS_TIMEOUT) -> dict:
    """额度探针 + 模型目录（一次请求）。

    返回 `{state, message, models}`，`state` ∈
    `ok` / `quota_exhausted` / `rate_limited` / `invalid` / `unknown`。

    **不抛异常**：探针是「看一眼还有没有额度」，调用方（账号页 / 批量探活）
    要的是状态，而不是让一条上游抖动把整页打挂。真正要报错的路径是 `chat`。
    """
    key = str(api_key or '').strip()
    if not key:
        return {'state': 'invalid', 'message': '缺少 API Key', 'models': []}
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=_selected_proxy(proxy), lane='discovery') as client:
            response = await client.get(C.BASE_URL + C.MODELS_PATH,
                                        headers=_headers(key))
    except httpx.HTTPError as exc:
        return {'state': 'unknown', 'message': f'连接失败：{exc}', 'models': []}

    payload = _json(response)
    if response.status_code == 200:
        return {'state': 'ok', 'message': '',
                'models': parse_models(payload)}
    code = parse_error(payload)
    message = gw.body_said(_error_text(payload, ''), secrets=(key,)) \
        or gw.body_said(response.text, secrets=(key,)) \
        or f'HTTP {response.status_code}'
    if response.status_code in (401, 403) or code == C.CODE_INVALID_KEY:
        return {'state': 'invalid', 'message': message, 'models': []}
    if code == C.CODE_QUOTA:
        return {'state': 'quota_exhausted', 'message': message, 'models': []}
    if response.status_code == 429:
        return {'state': 'rate_limited', 'message': message, 'models': []}
    return {'state': 'unknown', 'message': message, 'models': []}


def parse_public_models(payload: object) -> list[dict]:
    """解析免登录公开目录 `public/models` 的 `data`（或整个信封）。

    与 `/v1/models` 不同，这里给的是**控制台在售模型**，带上下文长度、输入
    类型与 `supported_protocols`。只要 `supported_protocols` 不含
    `openai_chat` 就丢弃（例如只支持 `systemone` 的 `intern-decision-4b`），
    否则模型页会推出一个对话接口根本调不了的名字。

    `capabilities_en` 里的 `Reasoning` 才算思考模型；`Scientific reasoning`
    是营销能力位，不是开关，不能当 `reasoning`。
    """
    if not isinstance(payload, dict):
        return []
    data = payload.get('data')
    rows = data.get('models') if isinstance(data, dict) \
        else payload.get('models')
    if not isinstance(rows, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for raw in rows:
        if not isinstance(raw, dict):
            continue
        model_id = str(raw.get('id') or raw.get('model') or '').strip()
        if not model_id or model_id.lower() in seen:
            continue
        protocols = raw.get('supported_protocols')
        if isinstance(protocols, list) and protocols:
            names = {str(x).strip().lower() for x in protocols}
            if 'openai_chat' not in names:
                continue
        seen.add(model_id.lower())
        inputs = raw.get('input_types')
        modalities = [str(x).strip().lower() for x in inputs] \
            if isinstance(inputs, list) else []
        modalities = [x for x in modalities if x] or ['text']
        capabilities = raw.get('capabilities_en')
        if not isinstance(capabilities, list):
            capabilities = raw.get('capabilities')
        capabilities = capabilities if isinstance(capabilities, list) else []
        reasoning = any(str(x).strip().lower() == 'reasoning'
                        for x in capabilities)
        context = raw.get('context_length') or raw.get('context_window') or 0
        try:
            context = int(context or 0)
        except (TypeError, ValueError):
            context = 0
        out.append({
            'id': model_id,
            'name': str(raw.get('display_name') or raw.get('display_name_en')
                        or raw.get('name') or model_id),
            'context_length': context,
            'max_tokens': 0,
            'modalities': modalities,
            'reasoning': reasoning,
            'type': 'chat',
        })
    return out


async def fetch_public_models(*, proxy: str | None = None,
                              timeout: float = C.MODELS_TIMEOUT) -> list[dict]:
    """免登录的公开模型目录（控制台 `public/models`）。

    不需要 API Key，也不需要控制台 Token；但请求头仍要浏览器形状
    （`origin` / `referer` / `sec-fetch-*`），否则 WAF 会拒。拿不到时抛
    `PlatformError`，由适配器决定降级：它只是目录的**补充来源**，不该让
    一次失败打挂模型页。
    """
    out: list[dict] = []
    seen: set[str] = set()
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=_selected_proxy(proxy), lane='discovery') as client:
            # 当前在售模型不到一页；仍按 `total` 翻页，免得以后上架多了被截断。
            for page in range(1, 11):
                response = await client.get(
                    C.CONSOLE_URL + C.PUBLIC_MODELS_PATH,
                    headers=_browser_headers(),
                    params={'page': page,
                            'page_size': C.PUBLIC_MODELS_PAGE_SIZE})
                payload = _json(response)
                if response.status_code >= 400:
                    message = gw.body_said(_error_text(payload, '')) \
                        or f'公开模型目录 HTTP {response.status_code}'
                    raise PlatformError(message, status=502,
                                        code='upstream_error', payload=payload)
                data = _console_data(payload, '公开模型目录')
                rows = data.get('models')
                rows = rows if isinstance(rows, list) else []
                for model in parse_public_models(data):
                    key = str(model.get('id') or '').lower()
                    if not key or key in seen:
                        continue
                    seen.add(key)
                    out.append(model)
                try:
                    total = int(data.get('total') or 0)
                except (TypeError, ValueError):
                    total = 0
                if len(rows) < C.PUBLIC_MODELS_PAGE_SIZE \
                        or (total and page * C.PUBLIC_MODELS_PAGE_SIZE >= total):
                    break
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc
    return out


async def fetch_models(api_key: str, *, proxy: str | None = None,
                       timeout: float = C.MODELS_TIMEOUT) -> list[dict]:
    """只取模型目录；拿不到时抛 `PlatformError`（`list_models` 需要知道失败）。"""
    key = str(api_key or '').strip()
    if not key:
        raise PlatformError('缺少 API Key', status=401, code='login_expired')
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=_selected_proxy(proxy), lane='discovery') as client:
            response = await client.get(C.BASE_URL + C.MODELS_PATH,
                                        headers=_headers(key))
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc
    payload = _json(response)
    if response.status_code >= 400:
        raise _response_error(response, response.text, payload, secrets=(key,))
    return parse_models(payload)


# ── 控制台（墨点 / 签到 / Key 管理）────────────────────────
def _browser_headers() -> dict[str, str]:
    """不带凭据的控制台浏览器形状请求头（WAF 只认这一套）。"""
    return {
        'Accept': 'application/json',
        'Accept-Language': 'zh-CN',
        'Origin': C.CONSOLE_URL,
        'Referer': C.CONSOLE_REFERER,
        'Sec-Fetch-Site': 'same-origin',
        'Sec-Fetch-Mode': 'cors',
        'Sec-Fetch-Dest': 'empty',
        'Sec-CH-UA': '"Chromium";v="152", "Not;A=Brand";v="24", '
                     '"Google Chrome";v="152"',
        'Sec-CH-UA-Mobile': '?0',
        'Sec-CH-UA-Platform': '"Windows"',
        'User-Agent': C.CONSOLE_UA,
    }


def _console_headers(token: str, *, auth: str = 'bearer') -> dict[str, str]:
    """控制台请求头。

    额度接口只认 `Authorization: Bearer <uaa-token>`，`/keys` 管理接口
    2026-11 实测只认会话 Cookie（同一枚 token 作 Cookie 才 200），所以两种
    认证方式分开构造，绝不把整串 Cookie 塞进 Bearer。
    """
    headers = _browser_headers()
    if auth == 'cookie':
        headers['Cookie'] = f'uaa-token={token}'
    else:
        headers['Authorization'] = f'Bearer {token}'
    return headers


def _console_code_error(code: object, message: str,
                        payload: object) -> PlatformError:
    """把控制台业务码映射成 `PlatformError`。

    `/keys` 与额度接口共用一套信封，但只有 Key 管理会回 -151xx 那组码；
    在同一个地方映射，避免两条错误路径（HTTP >= 400 与 HTTP 200 + code≠0）
    对同一个码给出不同状态。
    """
    text = message or f'控制台返回 code {code}'
    if code == C.CODE_NOT_AUTH:
        return PlatformError(text, status=401, code='login_expired',
                             payload=payload)
    if code == C.CODE_PHONE_REQUIRED:
        return PlatformError(text or '控制台账号未绑定手机号', status=400,
                             code='ineligible', payload=payload)
    if code == C.CODE_KEY_RATE_LIMITED:
        return PlatformError(text, status=429, code='key_rate_limited',
                             payload=payload)
    if code == C.CODE_KEY_NO_PLAINTEXT:
        return PlatformError(text, status=502, code='key_no_plaintext',
                             payload=payload)
    if code == C.CODE_KEY_NAME_CONFLICT:
        return PlatformError(text, status=409, code='key_name_conflict',
                             payload=payload)
    return PlatformError(text, status=400, code='console_error',
                         payload=payload)


def _console_error(response: httpx.Response, payload: object,
                   text: str, *,
                   secrets: tuple[object, ...] = ()) -> PlatformError:
    message = gw.body_said(_error_text(payload, ''), secrets=secrets) \
        or gw.body_said(text, secrets=secrets) \
        or f'HTTP {response.status_code}'
    code = payload.get('code') if isinstance(payload, dict) else None
    if response.status_code in (401, 403):
        return PlatformError(message, status=401, code='login_expired',
                             payload=payload)
    if code is None:
        return PlatformError(message, status=400, code='console_error',
                             payload=payload)
    return _console_code_error(code, message, payload)


def _console_data(payload: object, what: str) -> dict:
    """控制台统一信封 `{code, msg, data}`；非 0 code 当错误。"""
    if not isinstance(payload, dict):
        raise PlatformError(f'{what} 响应不是 JSON 对象', status=502,
                            code='bad_upstream', payload=payload)
    code = payload.get('code')
    if isinstance(code, (int, float)) and code != 0:
        message = str(payload.get('msg') or f'{what} 返回 code {code}')
        raise _console_code_error(code, message, payload)
    data = payload.get('data')
    return data if isinstance(data, dict) else {}


async def _console_call(method: str, path: str, token: str, *,
                        proxy: str | None,
                        timeout: float = C.CONSOLE_TIMEOUT,
                        body: dict | None = None,
                        headers: dict[str, str] | None = None,
                        auth: str = 'bearer',
                        what: str = '') -> dict:
    key = str(token or '').strip()
    if not key:
        raise PlatformError('缺少控制台 Token（uaa-token）', status=401,
                            code='login_expired')
    label = what or path
    request_headers = _console_headers(key, auth=auth)
    if body is not None:
        request_headers['Content-Type'] = 'application/json'
    if headers:
        request_headers.update(headers)
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=_selected_proxy(proxy), lane='discovery') as client:
            response = await client.request(
                method, C.CONSOLE_URL + path,
                headers=request_headers,
                content=None if body is None else json.dumps(
                    body, ensure_ascii=False).encode('utf-8'))
    except httpx.HTTPError as exc:
        raise PlatformError(f'连接 Discovery 控制台失败：{exc}', status=502,
                            code='network_error') from exc
    text = response.text
    payload = _json(response)
    if response.status_code >= 400:
        raise _console_error(response, payload, text, secrets=(key,))
    return _console_data(payload, label)


def parse_balance(raw: object) -> dict:
    """`credits/balance` 的 `data` → 归一化后的余额 / 窗口 / 限速。"""
    data = raw if isinstance(raw, dict) else {}
    windows: dict[str, dict] = {}
    usage = data.get('usage_windows')
    if isinstance(usage, dict):
        for key in ('5h', '7d'):
            row = usage.get(key)
            if not isinstance(row, dict) or row.get('enabled') is False:
                continue
            limit = _num_or_none(row.get('limit_credits'))
            remaining = _num_or_none(row.get('remaining_credits'))
            used = _num_or_none(row.get('used_credits'))
            if used is None and limit is not None and remaining is not None:
                used = max(0.0, limit - remaining)
            if limit is None or used is None:
                continue
            windows[key] = {
                'limit': limit,
                'remaining': remaining,
                'used': used,
                'next_recover_at': str(row.get('next_recover_at') or ''),
            }
    return {
        'available': _num_or_none(data.get('available_credits')),
        'active_packages': int(_num_or_none(data.get('active_package_count')) or 0),
        'rpm_limit': _num_or_none(data.get('rpm_limit')),
        'tpm_limit': _num_or_none(data.get('tpm_limit')),
        'windows': windows,
    }


def parse_packages(raw: object) -> list[dict]:
    """`credits/packages` 的 `data` → 还能用的墨点包（按到期时间升序）。"""
    data = raw if isinstance(raw, dict) else {}
    rows = data.get('packages')
    if not isinstance(rows, list):
        rows = data.get('items') if isinstance(data.get('items'), list) else []
    out: list[dict] = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        status = str(row.get('status') or '').strip().lower()
        if status and status not in ('available', 'unused'):
            continue
        remaining = _num_or_none(row.get('remaining_credits'))
        if remaining is None or remaining <= 0:
            continue
        total = _num_or_none(row.get('total_credits'))
        cycle = row.get('current_cycle')
        end_at = ''
        if isinstance(cycle, dict):
            end_at = str(cycle.get('end_at') or '')
        out.append({
            'label': str(row.get('remark') or row.get('remark_en')
                         or f'墨点包{index + 1}'),
            'remaining': remaining,
            'total': total,
            'end_at': end_at,
        })
    out.sort(key=lambda pack: pack.get('end_at') or '9999')
    return out


def _num_or_none(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


async def fetch_credits(token: str, *, proxy: str | None = None,
                        timeout: float = C.CONSOLE_TIMEOUT) -> dict:
    """墨点余额 + 墨点包 + 会话信息（三个接口并行，单点失败不拖垮整次）。"""
    results = await asyncio.gather(
        _console_call('GET', C.CREDITS_BALANCE_PATH, token,
                      proxy=proxy, timeout=timeout, what='墨点余额'),
        _console_call('GET', C.CREDITS_PACKAGES_PATH, token,
                      proxy=proxy, timeout=timeout, what='墨点包'),
        _console_call('GET', C.USERS_VALIDATE_PATH, token,
                      proxy=proxy, timeout=timeout, what='会话校验'),
        return_exceptions=True,
    )
    balance_res, packages_res, user_res = results
    if isinstance(balance_res, BaseException):
        raise balance_res
    errors: list[dict] = []
    packages: list[dict] = []
    user: dict = {}
    if isinstance(packages_res, BaseException):
        errors.append({'endpoint': 'credits/packages',
                       'code': getattr(packages_res, 'code', 'unknown'),
                       'message': str(getattr(packages_res, 'message',
                                              packages_res))})
    else:
        packages = parse_packages(packages_res)
    if isinstance(user_res, BaseException):
        errors.append({'endpoint': 'users/validate',
                       'code': getattr(user_res, 'code', 'unknown'),
                       'message': str(getattr(user_res, 'message', user_res))})
    elif isinstance(user_res, dict):
        user = user_res
    return {'balance': parse_balance(balance_res),
            'packages': packages, 'user': user, 'errors': errors}


async def claim_free_grant(token: str, *, proxy: str | None = None,
                           timeout: float = C.CONSOLE_TIMEOUT) -> dict:
    """领取当月免费墨点（幂等）；返回 `{has_received, grant_check}`。"""
    data = await _console_call('POST', C.FREE_GRANT_PATH, token,
                               proxy=proxy, timeout=timeout,
                               what='免费墨点')
    grant_check = data.get('grant_check')
    return {'has_received': data.get('has_received'),
            'grant_check': grant_check if isinstance(grant_check, dict) else {}}


async def validate_console_token(token: str, *, proxy: str | None = None,
                                 timeout: float = C.CONSOLE_TIMEOUT) -> dict:
    """控制台会话校验；返回用户信息（`name` / `phone` / `email`…）。"""
    return await _console_call('GET', C.USERS_VALIDATE_PATH, token,
                               proxy=proxy, timeout=timeout,
                               what='会话校验')


# ── 控制台 API Key 管理（只认 Cookie 会话）──────────────────
async def list_keys(token: str, *, proxy: str | None = None,
                    timeout: float = C.CONSOLE_TIMEOUT) -> dict:
    """列出账号上的 API Key。

    返回 `{items: [...], total: n}`。列表只给 `masked_key`，明文只在创建时
    返回一次，所以「复用现有 Key」必须由用户粘贴，不能从列表里读出来。
    """
    data = await _console_call('GET', C.CONSOLE_KEYS_PATH, token,
                               proxy=proxy, timeout=timeout, auth='cookie',
                               what='API Key 列表')
    items = data.get('items')
    items = items if isinstance(items, list) else []
    total = data.get('total', data.get('total_count'))
    try:
        count = int(total)
    except (TypeError, ValueError):
        count = len(items)
    return {'items': items, 'total': max(count, len(items))}


async def create_key(token: str, name: str, *,
                     idempotency_key: str = '',
                     proxy: str | None = None,
                     timeout: float = C.CONSOLE_TIMEOUT) -> str:
    """在控制台新建一把 API Key，返回**明文**（只此一次）。

    控制台的 Key 名上限 20 字符；调用方负责生成短名。`Idempotency-Key`
    防止网络抖动时重复创建。
    """
    headers = {'Idempotency-Key': idempotency_key} if idempotency_key else None
    data = await _console_call('POST', C.CONSOLE_KEYS_PATH, token,
                               proxy=proxy, timeout=timeout, auth='cookie',
                               headers=headers, body={'name': name},
                               what='创建 API Key')
    key = str(data.get('key') or '').strip()
    if not key:
        raise PlatformError(
            '控制台创建了 API Key，但没有返回明文；请到控制台 Key 页面复制一把',
            status=502, code='key_no_plaintext')
    return key


async def delete_key(token: str, key_id: str, *, proxy: str | None = None,
                     timeout: float = C.CONSOLE_TIMEOUT) -> dict:
    """删除一把控制台 API Key（仅在创建失败需要清理孤儿时使用）。"""
    return await _console_call(
        'DELETE', f'{C.CONSOLE_KEYS_PATH}/{quote(str(key_id), safe="")}',
        token, proxy=proxy, timeout=timeout, auth='cookie',
        what='删除 API Key')


# ── 对话 ────────────────────────────────────────────────────
async def chat(api_key: str, body: dict, *, proxy: str | None = None,
               timeout: float = C.CHAT_TIMEOUT) -> dict:
    """非流式对话，返回上游 JSON。"""
    async with config.http_client(
            httpx.Timeout(timeout, connect=10),
            proxy=_selected_proxy(proxy), lane='discovery') as client:
        response = await client.post(
            C.BASE_URL + C.CHAT_PATH, headers=_headers(api_key),
            content=json.dumps(body, ensure_ascii=False).encode('utf-8'))
    text = response.text
    if response.status_code >= 400:
        raise _response_error(response, text, _json(response),
                              secrets=(api_key,))
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise PlatformError('Discovery 对话响应不是 JSON', status=502,
                            code='bad_upstream', payload=text[:300]) from exc
    if not isinstance(payload, dict):
        raise PlatformError('Discovery 对话响应形状异常', status=502,
                            code='bad_upstream', payload=payload)
    return payload


async def open_chat(api_key: str, body: dict, *, proxy: str | None = None,
                    idle_timeout: float = C.CHAT_IDLE_TIMEOUT,
                    connect_timeout: float = 10) -> httpx.Response:
    """流式对话：返回**未读取**的上游响应（调用方负责关闭）。

    上游正常情况下回 `text/event-stream`；凭证 / 额度出问题时可能回 HTTP 200
    + JSON。照原样透传会把一段 JSON 当成 SSE 发给客户端，所以非 SSE 的响应
    在这里一次性读完并按错误归类。
    """
    async with config.http_client(
            httpx.Timeout(idle_timeout, connect=connect_timeout),
            proxy=_selected_proxy(proxy), lane='discovery') as client:
        request = client.build_request(
            'POST', C.BASE_URL + C.CHAT_PATH,
            headers={**_headers(api_key), 'Accept': 'text/event-stream'},
            content=json.dumps(body, ensure_ascii=False).encode('utf-8'))
        response = await client.send(request, stream=True)
        if response.status_code >= 400:
            text = (await response.aread()).decode('utf-8', errors='replace')
            await response.aclose()
            payload: Any = None
            try:
                payload = json.loads(text) if text else None
            except ValueError:
                payload = None
            raise _response_error(response, text, payload, secrets=(api_key,))
        ctype = str(response.headers.get('content-type') or '').lower()
        if 'text/event-stream' not in ctype:
            text = (await response.aread()).decode('utf-8', errors='replace')
            await response.aclose()
            payload = None
            try:
                payload = json.loads(text) if text else None
            except ValueError:
                payload = None
            raise PlatformError(
                _error_text(payload, text[:200] or '对话接口未返回 SSE'),
                status=502, code='bad_upstream', payload=payload)
        return response
