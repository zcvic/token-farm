"""魔搭 ModelScope 上游协议层。

边界与其它平台一致：本模块只做「协议翻译」，不含选号、冷却、会话粘性；
那些策略在 `adapter.py`。

两套鉴权、同一个令牌：

  · **推理链路**（`api-inference.modelscope.{cn,ai}/v1`，`Authorization: Bearer`）：
    `POST /chat/completions` 与 `GET /models`；
  · **网页链路**（站点根，`Cookie: m_session_id=<ms-token>`）：
    `/api/v1/users/login/info`（调用即触发当日签到，幂等）、
    `/openapi/v1/magicubes/balance`、`/openapi/v1/magicubes/transactions`、
    `/api/v1/inference/rate-limit`；`/openapi/v1/users/me` 用 Bearer。

## 错误口径（与 `openai_gateway.response_error` 不同，不能直接套用）

  · 401 有两种含义：**未绑定阿里云**（`Please bind your Alibaba Cloud
    account before use`，账号没死，也不是令牌过期）与令牌无效 / 站点不匹配；
  · 403 是风控，不等于登录失效——不能因为 403 把一池健康账号冻掉；
  · 404 绝大多数是模型 ID 无效（大小写 / 命名空间写错）；
  · 429 带 `Retry-After`。

网页信封（`Code` / `Success` / `Data` / `Message`，国际站小写）也在这里统一拆。
"""
from __future__ import annotations

import json
import re
import time
from typing import AsyncIterator

import httpx

from ... import config
from .. import openai_gateway as gw
from ..base import PlatformError
from . import constants as C
from .store import (epoch_from_time, is_access_token, normalize_cookie,
                    normalize_key, normalize_realm, normalize_token)

__all__ = ['chat', 'open_chat', 'iter_chunks', 'fetch_models', 'login_info',
           'user_info', 'session_info', 'balance', 'transactions',
           'daily_earnings', 'rate_limit', 'tokens', 'create_token',
           'discover_key', 'discover_key_sync', 'realm_of']

_LANE = 'modelscope'


# ── 站点 / 凭据 ─────────────────────────────────────────────
def realm_of(auth: object) -> str:
    return normalize_realm((auth or {}).get('realm'))


def _token_of(auth: object) -> str:
    return normalize_token((auth or {}).get('key'))


def _site(realm: str) -> str:
    return C.SITES[realm]['site']


def _api(realm: str) -> str:
    return C.SITES[realm]['api']


def _bearer_headers(token: str, *, accept: str = 'application/json') -> dict:
    return {
        'Authorization': f'Bearer {token}',
        'Accept': accept,
        'Content-Type': 'application/json',
        'User-Agent': C.UA,
    }


# 网页 Cookie 里的 CSRF 值（页面请求头会回填 `X-XSRF-TOKEN`）。整段 Cookie
# 里通常带 `xsrf=` / `csrf_token=`；只有 `m_session_id` 时不带这个头。
_XSRF = re.compile(r'(?:xsrf|csrf_token)\s*=\s*([^;,\s]+)', re.I)


def _cookie_headers(credential: str) -> dict:
    """网页接口请求头。

    `credential` 可能是整段 Cookie（导入时粘贴的网页登录态），也可能是一段
    `ms-...` 访问令牌（它同样能当 `m_session_id` 用）。整段 Cookie 原样回放，
    其余值补上 `m_session_id=`。
    """
    text = str(credential or '').strip()
    cookie = text if ('=' in text or ';' in text) else f'm_session_id={text}'
    headers = {
        'Cookie': cookie,
        'Accept': 'application/json',
        'Content-Type': 'application/json',
        'User-Agent': C.WEB_UA,
    }
    match = _XSRF.search(cookie)
    if match:
        headers['X-XSRF-TOKEN'] = match.group(1)
    return headers


# ── 信封 ────────────────────────────────────────────────────
def _envelope_data(payload: object) -> dict:
    if not isinstance(payload, dict):
        return {}
    value = payload.get('Data')
    if not isinstance(value, dict):
        value = payload.get('data')
    return value if isinstance(value, dict) else {}


def _envelope_message(payload: object) -> str:
    if not isinstance(payload, dict):
        return ''
    for key in ('Message', 'message', 'msg', 'Msg'):
        value = payload.get(key)
        if value not in (None, ''):
            return str(value).strip()
    return ''


def _envelope_ok(payload: object) -> bool:
    """网页信封是否成功。

    没有 `Code` / `Success` 的裸 JSON 视为成功（部分接口直接回 `Data` 形状）；
    有标记就必须明确是 200 / true——把失败信封当成成功会让「签到没到账」
    悄悄变成「已签到」。
    """
    if not isinstance(payload, dict):
        return False
    for key in ('Success', 'success'):
        if isinstance(payload.get(key), bool):
            return bool(payload[key])
    code = payload.get('Code', payload.get('code'))
    if code is None:
        return True
    try:
        return int(code) == 200
    except (TypeError, ValueError):
        return False


# ── 错误分类 ────────────────────────────────────────────────
def _aliyun_unbound(message: str) -> bool:
    text = str(message or '').lower()
    return ('alibaba cloud' in text or 'aliyun' in text
            or '阿里云' in text) and ('bind' in text or 'bound' in text
                                      or '绑定' in text)


def _json_text(text: str) -> object:
    """响应正文 → JSON；不是 JSON 返回 None。"""
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _retry_header(response: httpx.Response) -> int | None:
    raw = response.headers.get('retry-after')
    if not raw:
        return None
    try:
        return max(0, int(float(raw)))
    except (TypeError, ValueError):
        return None


def _error(status: int, text: str, payload: object, *, what: str,
           secret: str, realm: str,
           retry_after: int | None = None) -> PlatformError:
    """HTTP 状态 → `PlatformError`（ModelScope 自己的分类）。"""
    fallback = gw.body_said(text, secrets=(secret,)) or f'{what} HTTP {status}'
    message = (_envelope_message(payload)
               or gw.error_text(payload, fallback))
    message = gw.body_said(message, secrets=(secret,)) or fallback
    detail = f'：{message}' if message else ''
    if status == 401:
        if _aliyun_unbound(message):
            return PlatformError(
                '魔搭账号未绑定阿里云账号，推理接口暂时不可用——请先在'
                f' modelscope 网页完成绑定后重试（{message}）',
                status=401, code='aliyun_unbound', payload=payload)
        label = C.SITES.get(realm, C.SITES[C.DEFAULT_REALM])['label']
        return PlatformError(
            f'{what}：令牌无效，或不属于{label}{detail}',
            status=401, code='login_expired', payload=payload)
    if status == 403:
        return PlatformError(
            f'{what}：被魔搭风控拒绝（HTTP 403），并非登录失效{detail}',
            status=403, code='risk_control', payload=payload)
    if status == 404:
        return PlatformError(f'{what}：{message or "上游返回 404"}',
                             status=404, code='model_not_found',
                             payload=payload)
    if status == 402:
        return PlatformError(f'{what}：魔粒不足{detail}', status=402,
                             code='credits_exhausted', payload=payload)
    if status == 429:
        return PlatformError(f'{what}：请求过于频繁{detail}', status=429,
                             code='rate_limited',
                             retry_after=retry_after or _retry_after(
                                 payload, text),
                             payload=payload)
    if status >= 500:
        return PlatformError(f'{what}：上游故障{detail}', status=502,
                             code='upstream_error', payload=payload)
    return PlatformError(f'{what}：{message or f"HTTP {status}"}',
                         status=400, code='bad_request', payload=payload)


def _retry_after(payload: object, text: str) -> int | None:
    """429 的重试提示：先看信封字段，再看正文里的 `retry_after`。"""
    if isinstance(payload, dict):
        for key in ('retry_after', 'RetryAfter', 'retryAfter'):
            value = payload.get(key)
            if value not in (None, ''):
                try:
                    return max(0, int(float(value)))
                except (TypeError, ValueError):
                    pass
    return None


# ── 请求骨架 ────────────────────────────────────────────────
async def _request(method: str, url: str, *, headers: dict[str, str],
                   body: dict | None, proxy: str | None, timeout: float,
                   what: str, secret: str, realm: str) -> object:
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=gw.selected_proxy(proxy), lane=_LANE) as client:
            if body is None:
                response = await client.request(method, url, headers=headers)
            else:
                response = await client.request(
                    method, url, headers=headers,
                    content=json.dumps(body, ensure_ascii=False).encode('utf-8'))
    except httpx.HTTPError as exc:
        raise gw.network_error(f'魔搭 {what}', exc) from exc
    text = response.text
    payload = gw.json_or_none(response)
    if response.status_code >= 400:
        raise _error(response.status_code, text, payload, what=what,
                     secret=secret, realm=realm,
                     retry_after=_retry_header(response))
    if payload is None and text.strip():
        raise PlatformError(f'{what}响应不是 JSON', status=502,
                            code='bad_upstream')
    return payload


async def _web_call(method: str, realm: str, path: str, credential: str,
                    what: str, *, auth: str = 'cookie',
                    proxy: str | None = None, timeout: float = C.WEB_TIMEOUT,
                    query: str = '', body: dict | None = None) -> dict:
    headers = (_cookie_headers(credential) if auth == 'cookie'
               else _bearer_headers(credential))
    payload = await _request(method, _site(realm) + path + query,
                             headers=headers, body=body, proxy=proxy,
                             timeout=timeout, what=what, secret=credential,
                             realm=realm)
    if not isinstance(payload, dict):
        raise PlatformError(f'{what}响应形状异常', status=502,
                            code='bad_upstream', payload=payload)
    if not _envelope_ok(payload):
        said = _envelope_message(payload) or '上游返回失败'
        raise PlatformError(f'{what}失败：{gw.body_said(said, secrets=(credential,))}',
                            status=502, code='bad_upstream', payload=payload)
    return payload


async def _web_get(realm: str, path: str, token: str, what: str, *,
                   auth: str = 'cookie', proxy: str | None = None,
                   timeout: float = C.WEB_TIMEOUT, query: str = '') -> dict:
    return await _web_call('GET', realm, path, token, what, auth=auth,
                           proxy=proxy, timeout=timeout, query=query)


# ── 推理链路 ────────────────────────────────────────────────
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
        # 模型 ID 大小写敏感（`Qwen/...`、`zai-org/...`），只按小写去重，
        # 但写回原样。
        if not model_id or model_id.lower() in seen:
            continue
        seen.add(model_id.lower())
        out.append(entry)
    return out


async def chat(auth: object, payload: dict, *, proxy: str | None = None,
               timeout: float = C.CHAT_TIMEOUT) -> dict:
    realm, token = realm_of(auth), _token_of(auth)
    if not token:
        raise PlatformError('魔搭账号缺少 ms- 令牌', status=401,
                            code='login_expired')
    data = await _request(
        'POST', _api(realm) + C.CHAT_PATH,
        headers=_bearer_headers(token), body=payload, proxy=proxy,
        timeout=timeout, what='魔搭对话', secret=token, realm=realm)
    if not isinstance(data, dict):
        raise PlatformError('魔搭对话响应形状异常', status=502,
                            code='bad_upstream', payload=data)
    return data


async def open_chat(auth: object, payload: dict, *, proxy: str | None = None,
                    idle_timeout: float = C.CHAT_IDLE_TIMEOUT) -> httpx.Response:
    realm, token = realm_of(auth), _token_of(auth)
    if not token:
        raise PlatformError('魔搭账号缺少 ms- 令牌', status=401,
                            code='login_expired')
    headers = _bearer_headers(token, accept='text/event-stream')
    try:
        async with config.http_client(
                httpx.Timeout(idle_timeout, connect=10),
                proxy=gw.selected_proxy(proxy), lane=_LANE) as client:
            request = client.build_request(
                'POST', _api(realm) + C.CHAT_PATH, headers=headers,
                content=json.dumps(payload, ensure_ascii=False).encode('utf-8'))
            response = await client.send(request, stream=True)
    except httpx.HTTPError as exc:
        raise gw.network_error('魔搭对话', exc) from exc
    if response.status_code >= 400:
        text = (await response.aread()).decode('utf-8', errors='replace')
        await response.aclose()
        raise _error(response.status_code, text, _json_text(text),
                     what='魔搭对话', secret=token, realm=realm,
                     retry_after=_retry_header(response))
    ctype = str(response.headers.get('content-type') or '').lower()
    if 'text/event-stream' not in ctype and 'stream' not in ctype:
        text = (await response.aread()).decode('utf-8', errors='replace')
        await response.aclose()
        payload_err = _json_text(text)
        raise PlatformError(
            gw.error_text(payload_err, text[:200] or '魔搭对话未返回 SSE'),
            status=502, code='bad_upstream', payload=payload_err)
    return response


async def fetch_models(auth: object, *, proxy: str | None = None,
                       timeout: float = C.MODELS_TIMEOUT) -> list[dict]:
    realm, token = realm_of(auth), _token_of(auth)
    if not token:
        raise PlatformError('魔搭账号缺少 ms- 令牌', status=401,
                            code='login_expired')
    payload = await _request(
        'GET', _api(realm) + C.MODELS_PATH, headers=_bearer_headers(token),
        body=None, proxy=proxy, timeout=timeout, what='魔搭模型目录',
        secret=token, realm=realm)
    return _parse_models(payload)


async def iter_chunks(response: httpx.Response) -> AsyncIterator[dict]:
    """把上游 SSE 读成 OpenAI chunk dict；跳过保活注释与 `[DONE]`。"""
    buffer: list[str] = []
    async for line in response.aiter_lines():
        if line == '':
            if not buffer:
                continue
            text = '\n'.join(buffer).strip()
            buffer = []
            if not text or text == '[DONE]':
                continue
            try:
                obj = json.loads(text)
            except ValueError:
                continue
            if isinstance(obj, dict):
                yield obj
            continue
        if line.startswith('data:'):
            buffer.append(line[5:].strip())
        elif line.startswith((':', 'event:', 'id:', 'retry:')):
            continue
        elif line.strip():
            buffer.append(line.strip())
    if buffer:
        text = '\n'.join(buffer).strip()
        if text and text != '[DONE]':
            try:
                obj = json.loads(text)
            except ValueError:
                obj = None
            if isinstance(obj, dict):
                yield obj


# ── 网页链路（签到 / 余额 / 账单 / 用量 / 用户信息）──────────────
async def login_info(realm: str, token: str, *, proxy: str | None = None,
                     timeout: float = C.WEB_TIMEOUT) -> dict:
    """`GET /api/v1/users/login/info`：调用本身触发当日签到，重复调用幂等。"""
    payload = await _web_get(realm, C.LOGIN_INFO_PATH, token, '魔搭每日签到',
                             auth='cookie', proxy=proxy, timeout=timeout)
    return _envelope_data(payload)


async def user_info(realm: str, token: str, *, proxy: str | None = None,
                    timeout: float = C.WEB_TIMEOUT) -> dict:
    """`GET /openapi/v1/users/me`（Bearer）：只读账号信息，不触发签到。"""
    payload = await _web_get(realm, C.ME_PATH, token, '魔搭账号信息',
                             auth='bearer', proxy=proxy, timeout=timeout)
    return _envelope_data(payload)


async def session_info(realm: str, token: str, *, proxy: str | None = None,
                       timeout: float = C.WEB_TIMEOUT) -> dict:
    """`GET /api/v1/users/info`（Cookie）：只读账号信息，**不触发签到**。

    导入 / 刷新只拿到网页 Cookie 的账号时用它验证会话是否还有效——不能用
    `login/info`，那个接口会顺带签一次到。
    """
    payload = await _web_get(realm, C.INFO_PATH, token, '魔搭网页会话',
                             auth='cookie', proxy=proxy, timeout=timeout)
    return _envelope_data(payload)


def _token_rows(payload: object) -> list[dict]:
    data = _envelope_data(payload)
    rows = data.get('SdkTokens')
    if rows is None:
        rows = data.get('sdk_tokens')
    if rows is None:
        rows = data.get('tokens')
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def _token_value(row: dict) -> str:
    for key in ('SdkToken', 'sdk_token', 'Token', 'token', 'AccessToken',
                'access_token'):
        value = str(row.get(key) or '').strip()
        if is_access_token(value):
            return value
    return ''


def _token_expired(row: dict) -> bool:
    """令牌是否已过期；读不出到期时间时不猜（当作仍可用）。"""
    raw = (row.get('ExpiresAt') or row.get('expires_at')
           or row.get('ExpireAt') or row.get('expire_at'))
    seconds = epoch_from_time(raw)
    return bool(seconds) and seconds < time.time()


def _pick_token(rows: list[dict], prefer_name: str = '') -> str:
    """从网页令牌清单里挑一把能对话的 `ms-...`。

    优先 `api-inference`（细粒度、正对推理），其次 `write` / `admin`，
    未知范围次之，`read` 最后；已过期的跳过。同名（刚创建的）优先。
    """
    best = ''
    best_rank = 99
    for row in rows:
        token = _token_value(row)
        if not token or _token_expired(row):
            continue
        scope = str(row.get('Scope') or row.get('scope') or '').strip().lower()
        if 'api-inference' in scope:
            rank = 0
        elif scope in ('write', 'admin') or 'write' in scope or 'admin' in scope:
            rank = 1
        elif not scope:
            rank = 2
        else:
            rank = 3
        name = str(row.get('SdkTokenName') or row.get('sdk_token_name')
                   or row.get('TokenName') or row.get('name') or '').strip()
        if prefer_name and name == prefer_name:
            rank -= 0.5
        if rank < best_rank:
            best = token
            best_rank = rank
    return best


def _token_from_create(payload: object) -> str:
    """创建接口可能在 `Data.SdkToken` / `Data.Token` 里直接回新令牌。"""
    data = _envelope_data(payload)
    for key in ('SdkToken', 'sdk_token', 'Token', 'token', 'AccessToken',
                'access_token'):
        value = str(data.get(key) or '').strip()
        if is_access_token(value):
            return value
    return ''


async def tokens(realm: str, credential: str, *, proxy: str | None = None,
                 timeout: float = C.WEB_TIMEOUT) -> list[dict]:
    """网页访问令牌清单（Cookie）：`Data.SdkTokens`，含完整 `ms-...`。"""
    payload = await _web_get(realm, C.TOKENS_LIST_PATH, credential,
                             '魔搭访问令牌查询', auth='cookie', proxy=proxy,
                             timeout=timeout)
    return _token_rows(payload)


async def create_token(realm: str, credential: str, *, name: str,
                       scope: str = 'api-inference', months: int | None = None,
                       proxy: str | None = None,
                       timeout: float = C.WEB_TIMEOUT) -> str:
    """用网页 Cookie 新建一把访问令牌（网页「新建令牌」同款接口）。

    返回新令牌；接口不直接回明文时退回空串，由调用方再查一次清单。
    """
    body = {
        'TokenName': str(name or C.AUTO_TOKEN_NAME),
        'ExpireMonths': int(months if months is not None
                            else C.AUTO_TOKEN_MONTHS),
        'Scope': str(scope or 'api-inference'),
    }
    payload = await _web_call('POST', realm, C.TOKENS_PATH, credential,
                              '魔搭访问令牌创建', auth='cookie', proxy=proxy,
                              timeout=timeout, body=body)
    return _token_from_create(payload)


async def discover_key(realm: str, credential: str, *, proxy: str | None = None,
                       timeout: float = C.WEB_TIMEOUT) -> str:
    """网页 Cookie → `ms-...`：先找已有令牌，没有就新建一把。

    已经是访问令牌就直接返回（幂等）。任何一步失败都返回空串，由调用方
    决定「保留 Cookie、稍后刷新再试」还是当作登录失效。
    """
    key = normalize_key(credential)
    if key:
        return key
    cookie = normalize_cookie(credential)
    if not cookie:
        return ''
    try:
        picked = _pick_token(await tokens(realm, cookie, proxy=proxy,
                                          timeout=timeout))
    except PlatformError as exc:
        if exc.code == 'proxy_invalid':
            raise
        return ''
    if picked:
        return picked
    name = f'{C.AUTO_TOKEN_NAME}-{int(time.time())}'
    for scope in C.AUTO_TOKEN_SCOPES:
        try:
            created = await create_token(realm, cookie, name=name, scope=scope,
                                         proxy=proxy, timeout=timeout)
        except PlatformError as exc:
            if exc.code == 'proxy_invalid':
                raise
            continue
        if created:
            return created
        try:
            picked = _pick_token(await tokens(realm, cookie, proxy=proxy,
                                              timeout=timeout),
                                 prefer_name=name)
        except PlatformError as exc:
            if exc.code == 'proxy_invalid':
                raise
            picked = ''
        if picked:
            return picked
    return ''


def _sync_call(method: str, realm: str, path: str, credential: str, what: str,
               *, proxy: str | None = None, timeout: float = C.WEB_TIMEOUT,
               body: dict | None = None) -> dict:
    """`_web_call` 的同步版：导入流程在**线程**里跑（`to_thread`），而共享的
    `config.http_client` 连接池绑在事件循环上，不能跨线程用。
    """
    headers = _cookie_headers(credential)
    selected = gw.selected_proxy(proxy)
    kwargs: dict = {'timeout': timeout, 'trust_env': False}
    if selected:
        kwargs['proxy'] = selected
    url = _site(realm) + path
    try:
        with httpx.Client(**kwargs) as client:
            response = client.request(
                method, url, headers=headers,
                content=(json.dumps(body, ensure_ascii=False).encode('utf-8')
                         if body is not None else None))
    except httpx.HTTPError as exc:
        raise gw.network_error(f'魔搭 {what}', exc) from exc
    text = response.text
    payload = _json_text(text)
    if response.status_code >= 400:
        raise _error(response.status_code, text, payload, what=what,
                     secret=credential, realm=realm,
                     retry_after=_retry_header(response))
    if not isinstance(payload, dict):
        raise PlatformError(f'{what}响应形状异常', status=502,
                            code='bad_upstream', payload=payload)
    if not _envelope_ok(payload):
        said = _envelope_message(payload) or '上游返回失败'
        raise PlatformError(
            f'{what}失败：{gw.body_said(said, secrets=(credential,))}',
            status=502, code='bad_upstream', payload=payload)
    return payload


def _sync_tokens(realm: str, credential: str, *, proxy: str | None,
                 timeout: float) -> list[dict]:
    return _token_rows(_sync_call('GET', realm, C.TOKENS_LIST_PATH, credential,
                                  '魔搭访问令牌查询', proxy=proxy,
                                  timeout=timeout))


def _sync_create_token(realm: str, credential: str, *, name: str, scope: str,
                       proxy: str | None, timeout: float) -> str:
    payload = _sync_call(
        'POST', realm, C.TOKENS_PATH, credential, '魔搭访问令牌创建',
        proxy=proxy, timeout=timeout,
        body={'TokenName': str(name or C.AUTO_TOKEN_NAME),
              'ExpireMonths': int(C.AUTO_TOKEN_MONTHS),
              'Scope': str(scope or 'api-inference')})
    return _token_from_create(payload)


def discover_key_sync(realm: str, credential: str, *,
                      proxy: str | None = None,
                      timeout: float = C.WEB_TIMEOUT) -> str:
    """`discover_key` 的同步版（导入线程用）。"""
    key = normalize_key(credential)
    if key:
        return key
    cookie = normalize_cookie(credential)
    if not cookie:
        return ''
    try:
        picked = _pick_token(_sync_tokens(realm, cookie, proxy=proxy,
                                          timeout=timeout))
    except PlatformError as exc:
        if exc.code == 'proxy_invalid':
            raise
        return ''
    if picked:
        return picked
    name = f'{C.AUTO_TOKEN_NAME}-{int(time.time())}'
    for scope in C.AUTO_TOKEN_SCOPES:
        try:
            created = _sync_create_token(realm, cookie, name=name, scope=scope,
                                         proxy=proxy, timeout=timeout)
        except PlatformError as exc:
            if exc.code == 'proxy_invalid':
                raise
            continue
        if created:
            return created
        try:
            picked = _pick_token(_sync_tokens(realm, cookie, proxy=proxy,
                                             timeout=timeout),
                                 prefer_name=name)
        except PlatformError as exc:
            if exc.code == 'proxy_invalid':
                raise
            picked = ''
        if picked:
            return picked
    return ''


async def balance(realm: str, token: str, *, proxy: str | None = None,
                  timeout: float = C.WEB_TIMEOUT) -> dict:
    """魔粒余额：`available_balance` / `total_balance` / `frozen_amount`。

    官方 Bearer 与网页 Cookie 同一套路径都认；Bearer 被拒时退回 Cookie，
    两者都被拒才是真的令牌失效。整段网页 Cookie **不能**当 Bearer（会得到
    假的 401），这时直接走 Cookie。
    """
    if is_access_token(normalize_key(token)):
        try:
            payload = await _web_get(realm, C.BALANCE_PATH, token,
                                     '魔粒余额查询', auth='bearer',
                                     proxy=proxy, timeout=timeout)
        except PlatformError as exc:
            if exc.status not in (401, 403):
                raise
            payload = await _web_get(realm, C.BALANCE_PATH, token,
                                     '魔粒余额查询', auth='cookie',
                                     proxy=proxy, timeout=timeout)
    else:
        payload = await _web_get(realm, C.BALANCE_PATH, token,
                                 '魔粒余额查询', auth='cookie',
                                 proxy=proxy, timeout=timeout)
    data = _envelope_data(payload)
    available = _num(data.get('available_balance'))
    if available is None:
        raise PlatformError('魔粒余额查询失败：响应缺少 available_balance',
                            status=502, code='bad_upstream', payload=payload)
    return {
        'available': available,
        'total': _num(data.get('total_balance')),
        'frozen': _num(data.get('frozen_amount')),
    }


async def transactions(realm: str, token: str, *, page: int = 1,
                       page_size: int = 50, proxy: str | None = None,
                       timeout: float = C.WEB_TIMEOUT) -> list[dict]:
    """魔粒账单（Cookie）。`records` 里 `EARN` 行的 `rule_key` 是签到凭据。"""
    query = f'?page={int(page)}&page_size={int(page_size)}'
    payload = await _web_get(realm, C.TRANSACTIONS_PATH, token, '魔粒账单查询',
                             auth='cookie', proxy=proxy, timeout=timeout,
                             query=query)
    data = _envelope_data(payload)
    records = data.get('records')
    if records is None:
        return []
    if not isinstance(records, list):
        raise PlatformError('魔粒账单格式异常：records 不是列表', status=502,
                            code='bad_upstream', payload=payload)
    return [row for row in records if isinstance(row, dict)]


async def daily_earnings(realm: str, token: str, day: str, *,
                         proxy: str | None = None,
                         timeout: float = C.WEB_TIMEOUT) -> dict:
    """按账单核对某天（北京时间）签到的实际到账。

    只看 `type=EARN` 且 `rule_key ∈ DAILY_RULES` 的行；这是「签到到底有没有
    到账」的唯一证据，不按「登录接口返回 200」直接推断成功。
    """
    rows: list[dict] = []
    for page in range(1, 4):
        records = await transactions(realm, token, page=page, page_size=50,
                                     proxy=proxy, timeout=timeout)
        rows.extend(records)
        if len(records) < 50:
            break
        last = str(records[-1].get('gmt_created') or '')
        if last and last[:10] < day:
            break
    matched: list[dict] = []
    credit = 0.0
    for row in rows:
        if str(row.get('type') or '').upper() != 'EARN':
            continue
        if str(row.get('gmt_created') or '')[:10] != day:
            continue
        rule = str(row.get('rule_key') or '').lower()
        if rule not in C.DAILY_RULES:
            continue
        matched.append(row)
        credit += _num(row.get('total_amount')) or 0.0
    titles = [str(row.get('title') or row.get('rule_key') or '').strip()
              for row in matched]
    return {
        'found': bool(matched),
        'credit': round(credit, 2),
        'rules': [str(row.get('rule_key') or '') for row in matched],
        'titles': [title for title in titles if title],
        'records': matched,
    }


async def rate_limit(realm: str, token: str, *, proxy: str | None = None,
                     timeout: float = C.WEB_TIMEOUT) -> dict:
    """当日推理用量：`Data.currentUsagePerDay`（次数）。读不到不影响余额。"""
    payload = await _web_get(realm, C.RATE_LIMIT_PATH, token, '今日用量查询',
                             auth='cookie', proxy=proxy, timeout=timeout)
    return _envelope_data(payload)


def _num(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
