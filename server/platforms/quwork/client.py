"""QuWork（qurvis）上游协议层。

边界与其它平台一致：本模块只做「协议翻译」，不含选号、冷却、会话粘性；那些
策略在 `adapter.py`。

三条链路：

  · **模型平面**（`https://llm.quwork.cn/v1`，Bearer `llmToken`）：
      GET  /models          模型目录
      POST /chat/completions  OpenAI 兼容对话
    **上游只支持流式**（客户端写死 `stream: true`），所以 `chat` 在这里把 SSE
    读完再拼成 `chat.completion`；请求体由 `shape_body` 补成客户端形态。
  · **平台 API**（`https://llm.rrzu.com`，Bearer 平台 `token`）：
      GET  /api/user/self                积分三桶（字符串数值）
      GET  /api/user/refresh             续平台 token（不动 llmToken）
      GET  /api/user/daily-reward/status 签到状态
      POST /api/user/daily-reward/claim  领取（只回 granted/points/…）
  · **登录**（同平台 API，**不带** `X-QurWork-*`）：
      POST /api/sendVerifyCode           form-urlencoded `phone=&type=login`
      POST /api/user/client/login        登录即注册 → token + llm_token + expire

登录响应与部分平台接口外面包了一层 `{data, message, success}`：判成功看
`success === true`，**不看 HTTP 状态**（200 也可能是业务失败）。
"""
from __future__ import annotations

import json
import math
import time
from datetime import datetime, timezone
from typing import Any, AsyncIterator

import httpx

from .. import openai_gateway as gw
from ..base import PlatformError
from . import constants as C

__all__ = ['shape_body', 'chat', 'open_chat', 'fetch_models', 'is_thinking_model',
           'fetch_self', 'entitlement_of', 'refresh_token', 'daily_status',
           'daily_claim', 'send_verify_code', 'login_with_code',
           'jwt_claims', 'jwt_server_time', 'expires_of', 'should_refresh',
           'platform_error_of']


# ── 请求体：补成 QuWork 客户端形态 ───────────────────────────
def _is_off(value: object) -> bool:
    return str(value if value is not None else '').strip().lower() in C.OFF_EFFORTS


def is_thinking_model(model: object) -> bool:
    """deepseek / glm / qwen 系的 `thinking` 开关有效（对照实验结论）。"""
    return str(model or '').strip().lower().startswith(C.THINKING_PREFIXES)


def shape_body(payload: dict, *, stream: bool | None = None) -> dict:
    """把请求体补成客户端形态（只补三样，其余一个字不动）。

      ① `stream` —— 默认保留调用方给的值；`stream=True` 时强制流式
         （上游只实现了流式，非流式请求由 `chat` 现场聚合）；
      ② `stream_options = {include_usage: true}` —— 只在流式下补；
      ③ 思考字段 —— **仅 deepseek 系**：客户端默认
         `{thinking:{type:"enabled"}, reasoning_effort:"high"}`；调用方显式关
         思考（`thinking:false` / `reasoning_effort:"off"` / `enable_thinking:false`）
         时归一成 `{thinking:{type:"disabled"}}`。`reasoning_effort:"off"` 会被
         上游 **HTTP 400** 拒掉，所以适配器从不把它发出去。

    非 deepseek 的 glm / qwen 不补 `reasoning_effort`（那是 deepseek 的口径），
    只在调用方显式关思考时发 `thinking: disabled`；`enable_thinking` 在 qwen 上
    同样有效，原样保留。
    """
    if not isinstance(payload, dict):
        return payload
    out = {**payload}
    model = str(out.get('model') or '')
    # ① 流式开关：调用方显式给了就以它为准（`client.chat` / `open_chat` 会传 true）。
    if stream is not None:
        out['stream'] = bool(stream)
    # ② usage 帧：只在流式下补
    if out.get('stream'):
        if out.get('stream_options') is None:
            out['stream_options'] = {'include_usage': True}
    else:
        out.pop('stream_options', None)
    # ③ 思考字段
    effort = out.pop('reasoning_effort', None)
    off = _is_off(effort) or out.get('enable_thinking') is False
    thinking = out.get('thinking')
    if thinking is False:
        off = True
        thinking = None
    if not is_thinking_model(model):
        # kimi / MiniMax / Doubao：网关后端不认任何思考开关，原样带过去可能被拒。
        out.pop('thinking', None)
        out.pop('enable_thinking', None)
        return out
    if off:
        out['thinking'] = {'type': 'disabled'}
        # `enable_thinking:false` 原样保留：它在 qwen 上有效，删掉反而多一次请求。
        return out
    if model.strip().lower().startswith(C.DEEPSEEK_PREFIXES):
        if thinking is None:
            out['thinking'] = {'type': 'enabled'}
        # 客户端对 deepseek 恒发 reasoning_effort；缺省 high。
        out['reasoning_effort'] = str(effort or 'high')
    elif effort is not None:
        # glm / qwen 不认 deepseek 的 effort 口径，但显式档位原样放过由上游判断。
        out['reasoning_effort'] = str(effort)
    return out


# ── 请求头 ──────────────────────────────────────────────────
def _model_headers(llm_token: str) -> dict[str, str]:
    return {
        'Authorization': f'Bearer {llm_token}',
        'Accept': 'application/json',
        'Content-Type': 'application/json',
        'User-Agent': C.UA,
        'X-QurWork-Env': C.CLIENT_ENV,
        'X-QurWork-Version': C.CLIENT_VERSION,
    }


def _platform_headers(token: str) -> dict[str, str]:
    """平台接口只带 Bearer + Accept。客户端头会走另一条风控路径。"""
    return {
        'Authorization': f'Bearer {token}',
        'Accept': 'application/json',
        'User-Agent': C.UA,
    }


def _llm_token(auth: object) -> str:
    text = str((auth or {}).get('llmToken') or '').strip()
    if not text:
        raise PlatformError('QuWork 账号缺少模型凭据（llmToken）', status=401,
                            code='login_expired')
    return text


def _platform_token(auth: object) -> str:
    text = str((auth or {}).get('token') or '').strip()
    if not text:
        raise PlatformError(
            '该账号没有平台 token（只能调模型），无法查询积分 / 签到 / 续期',
            status=400, code='no_platform_token')
    return text


# ── 模型平面 ────────────────────────────────────────────────
def _parse_models(payload: object) -> list[dict]:
    rows = payload.get('data') if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        rows = payload.get('models') if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for raw in rows:
        if isinstance(raw, str):
            entry = {'id': raw.strip()}
        elif isinstance(raw, dict):
            entry = dict(raw)
            entry['id'] = str(raw.get('id') or raw.get('name') or '').strip()
        else:
            continue
        model_id = str(entry.get('id') or '')
        if not model_id or model_id.lower() in seen:
            continue
        seen.add(model_id.lower())
        out.append(entry)
    return out


async def fetch_models(auth: object, *, proxy: str | None = None,
                       timeout: float = C.MODELS_TIMEOUT) -> list[dict]:
    token = _llm_token(auth)
    payload = await gw.get_json(C.MODEL_BASE + C.MODELS_PATH,
                                headers=_model_headers(token), proxy=proxy,
                                timeout=timeout, lane='quwork', label='QuWork')
    return _parse_models(payload)


async def open_chat(auth: object, payload: dict, *, proxy: str | None = None,
                    idle_timeout: float = C.CHAT_IDLE_TIMEOUT) -> httpx.Response:
    """流式对话：上游恒流式，`payload` 在这里补成客户端形态。"""
    token = _llm_token(auth)
    body = shape_body(dict(payload or {}), stream=True)
    headers = {**_model_headers(token), 'Accept': 'text/event-stream'}
    return await gw.open_stream(C.MODEL_BASE + C.CHAT_PATH, headers=headers,
                                body=body, proxy=proxy,
                                idle_timeout=idle_timeout, lane='quwork',
                                label='QuWork')


def _frames(text: str) -> list[dict]:
    """SSE 文本 → 数据帧列表（忽略保活注释与坏行）。"""
    out: list[dict] = []
    for line in str(text or '').splitlines():
        line = line.strip()
        if not line.startswith('data:'):
            continue
        body = line[5:].strip()
        if not body or body == '[DONE]':
            continue
        try:
            obj = json.loads(body)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _join_tool_calls(slots: dict[int, dict]) -> list[dict]:
    """把按 index 累积的 `tool_calls` 增量拼成完整数组。"""
    calls: list[dict] = []
    for index in sorted(slots):
        slot = slots[index]
        function = slot.get('function') if isinstance(slot.get('function'), dict) else {}
        # 只有 index 分片的空壳（既无 id 也无函数名）丢掉
        if not slot.get('id') and not function.get('name'):
            continue
        if slot.get('id'):
            slot.setdefault('type', 'function')
        calls.append(slot)
    return calls


def aggregate(frames: list[dict], model: str) -> dict:
    """SSE 数据帧 → `chat.completion`（非流式请求用）。

    上游只发流式；非流式出口必须在本地把 `delta` 拼成 `message`。工具调用按
    `index` 累积 `arguments`（分片是逐段字符串）。
    """
    content: list[str] = []
    reasoning: list[str] = []
    slots: dict[int, dict] = {}
    usage: dict = {}
    finish = ''
    created = 0
    completion_id = ''
    error = ''
    for frame in frames:
        if frame.get('error'):
            error = gw.error_text(frame, 'QuWork 流式返回错误')
            continue
        completion_id = completion_id or str(frame.get('id') or '')
        created = created or int(frame.get('created') or 0)
        if isinstance(frame.get('usage'), dict):
            usage = frame['usage']
        choices = frame.get('choices')
        if not isinstance(choices, list) or not choices:
            continue
        choice = choices[0] if isinstance(choices[0], dict) else {}
        delta = choice.get('delta') if isinstance(choice.get('delta'), dict) else {}
        if isinstance(delta.get('content'), str):
            content.append(delta['content'])
        if isinstance(delta.get('reasoning_content'), str):
            reasoning.append(delta['reasoning_content'])
        calls = delta.get('tool_calls')
        if isinstance(calls, list):
            for call in calls:
                if not isinstance(call, dict):
                    continue
                try:
                    index = int(call.get('index') or 0)
                except (TypeError, ValueError):
                    index = 0
                slot = slots.setdefault(index, {
                    'id': '', 'type': 'function',
                    'function': {'name': '', 'arguments': ''}})
                if call.get('id'):
                    slot['id'] = str(call['id'])
                if call.get('type'):
                    slot['type'] = str(call['type'])
                func = call.get('function') if isinstance(call.get('function'), dict) else {}
                if func.get('name'):
                    slot['function']['name'] = str(func['name'])
                if isinstance(func.get('arguments'), str):
                    slot['function']['arguments'] += func['arguments']
        if choice.get('finish_reason'):
            finish = str(choice['finish_reason'])
    if error and not content and not slots:
        raise PlatformError(error, status=502, code='bad_upstream')
    message: dict[str, Any] = {'role': 'assistant',
                               'content': ''.join(content) or None}
    if reasoning:
        message['reasoning_content'] = ''.join(reasoning)
    tool_calls = _join_tool_calls(slots)
    if tool_calls:
        message['tool_calls'] = tool_calls
        if not message['content']:
            message['content'] = None
        if finish in ('', 'stop'):
            finish = 'tool_calls'
    if not usage:
        usage = {'prompt_tokens': 0, 'completion_tokens': 0, 'total_tokens': 0}
    return {
        'id': completion_id or f'quwork-{int(time.time())}',
        'object': 'chat.completion',
        'created': created or int(time.time()),
        'model': model,
        'choices': [{'index': 0, 'message': message,
                     'finish_reason': finish or 'stop'}],
        'usage': usage,
    }


async def chat(auth: object, payload: dict, *, proxy: str | None = None,
               timeout: float = C.CHAT_TIMEOUT) -> dict:
    """非流式对话：上游只发 SSE，这里读完再聚合。"""
    body = dict(payload or {})
    response = await open_chat(auth, body, proxy=proxy, idle_timeout=timeout)
    try:
        raw = await response.aread()
    finally:
        await response.aclose()
    text = raw.decode('utf-8', 'replace')
    return aggregate(_frames(text), str(body.get('model') or ''))


# ── 平台 API ────────────────────────────────────────────────
def platform_error_of(payload: object, status: int = 0, *,
                      fallback: str = '') -> PlatformError:
    """`{data, message, success}` 包装 → `PlatformError`（判 `success === true`）。"""
    message = gw.error_text(payload, fallback or f'QuWork HTTP {status}') \
        if isinstance(payload, dict) else (fallback or f'QuWork HTTP {status}')
    if isinstance(payload, dict) and payload.get('success') is False:
        said = str(payload.get('message') or payload.get('msg') or '').strip()
        message = said or message
    if status in (401, 403):
        return PlatformError(message, status=401, code='login_expired',
                             payload=payload)
    if status == 429:
        return PlatformError(message, status=429, code='rate_limited',
                             payload=payload)
    if status >= 500:
        return PlatformError(message, status=502, code='upstream_error',
                             payload=payload)
    return PlatformError(message, status=status or 400, code='bad_request',
                         payload=payload)


def _unwrap(payload: object, status: int, *, what: str) -> dict:
    if not isinstance(payload, dict):
        raise PlatformError(f'{what}响应形状异常', status=502,
                            code='bad_upstream', payload=payload)
    if payload.get('success') is False:
        raise platform_error_of(payload, status or 400, fallback=f'{what}失败')
    data = payload.get('data')
    return data if isinstance(data, dict) else {}


async def _platform_call(auth: object, path: str, *, method: str = 'GET',
                         body: dict | None = None, proxy: str | None = None,
                         timeout: float = C.PLATFORM_TIMEOUT,
                         what: str = 'QuWork') -> dict:
    """打平台 API：备用基址依次重试（5xx / 网络失败才换），业务失败直接抛。"""
    token = _platform_token(auth)
    headers = _platform_headers(token)
    last: PlatformError | None = None
    for base in C.PLATFORM_BASES:
        url = base + path
        try:
            if method == 'POST':
                _, payload = await gw.post_json(
                    url, headers=headers, body=body or {}, proxy=proxy,
                    timeout=timeout, lane='quwork', label='QuWork')
            else:
                payload = await gw.get_json(
                    url, headers=headers, proxy=proxy, timeout=timeout,
                    lane='quwork', label='QuWork')
        except PlatformError as exc:
            last = exc
            # 4xx / 业务失败：换 host 没用，直接抛。
            if exc.status != 502 or exc.code != 'upstream_error':
                raise
            continue
        return _unwrap(payload, 200, what=what)
    raise last or PlatformError(f'{what}平台接口不可用', status=502,
                                code='network_error')


async def fetch_self(auth: object, *, proxy: str | None = None,
                     timeout: float = C.PLATFORM_TIMEOUT) -> dict:
    """`GET /api/user/self` → `data`（含 `points_entitlement`）。"""
    return await _platform_call(auth, C.SELF_PATH, proxy=proxy,
                                timeout=timeout, what='QuWork 积分')


def _num(value: object) -> float | None:
    if value in (None, ''):
        return None
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def entitlement_of(body: object) -> dict:
    """`/api/user/self` 的响应 → 积分结构。

    真机实测（dsh-connect-quwork）：

        {"data":{"amount":0,"quota":0,"used_quota":0,
                 "points_entitlement":{"total_points":"1099.60",
                                       "permanent_points":"1099.60",
                                       "limited_points":"0.00",
                                       "active_subscription":null}}}

    **真实可用积分在 `points_entitlement.total_points`**；`amount` / `quota`
    在这套里恒为 0（早期直接读它们，卡片永远是「0 积分」）。三个 points 都是
    字符串。
    """
    data = body if isinstance(body, dict) else {}
    if isinstance(data.get('data'), dict):
        data = data['data']
    point = data.get('points_entitlement') \
        if isinstance(data.get('points_entitlement'), dict) else {}
    total = _num(point.get('total_points'))
    if total is None:
        if data.get('points') is not None:
            total = _num(data.get('points'))
        else:
            # `amount` 在这套接口里恒为 0：0 不能当成「真实余额为 0」，
            # 只认正数；拿不到 points_entitlement 时宁可说未知。
            amount = _num(data.get('amount'))
            total = amount if amount and amount > 0 else None
    return {
        'total': total,
        'permanent': _num(point.get('permanent_points')),
        'limited': _num(point.get('limited_points')),
        'used': _num(data.get('used_quota')),
        'subscription': point.get('active_subscription'),
    }


async def refresh_token(auth: object, *, proxy: str | None = None,
                        timeout: float = C.PLATFORM_TIMEOUT) -> dict:
    """`GET /api/user/refresh` → `{token, expire}`。

    没有独立 refresh token（`token` 自己打自己），**不会动 llmToken**。
    """
    data = await _platform_call(auth, C.REFRESH_PATH, proxy=proxy,
                                timeout=timeout, what='QuWork 续期')
    token = str(data.get('token') or '').strip()
    if not token:
        raise PlatformError('QuWork 续期响应里没有新 token', status=502,
                            code='bad_upstream', payload=data)
    return {'token': token, 'expire': _num(data.get('expire')) or 0}


async def daily_status(auth: object, *, proxy: str | None = None,
                       timeout: float = C.PLATFORM_TIMEOUT) -> dict:
    """`GET /api/user/daily-reward/status` → `{claimed, can_claim, points,
    consecutive_days, next_refresh_at, …}`。"""
    return await _platform_call(auth, C.DAILY_STATUS_PATH, proxy=proxy,
                                timeout=timeout, what='QuWork 签到状态')


async def daily_claim(auth: object, *, proxy: str | None = None,
                      timeout: float = C.PLATFORM_TIMEOUT) -> dict:
    """`POST /api/user/daily-reward/claim` → `{granted, points, consecutive_days}`。

    **不回 `next_refresh_at`**：下一次刷新点沿用 status 给的值。
    """
    return await _platform_call(auth, C.DAILY_CLAIM_PATH, method='POST',
                                proxy=proxy, timeout=timeout,
                                what='QuWork 签到')


# ── token 生命周期 ─────────────────────────────────────────
def jwt_claims(token: object) -> dict:
    """解 JWT 的 payload（**不校验签名**）。只用来算有效期比例。"""
    import base64  # noqa: PLC0415 —— 只在这里用一次

    raw = str(token or '').strip()
    parts = raw.split('.')
    if len(parts) < 2:
        return {}
    payload = parts[1] + '=' * (-len(parts[1]) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(payload.encode('utf-8')))
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def jwt_server_time(token: object) -> float:
    """JWT 的 `iat`（签发时间，秒）；解不出返回 0。

    `expire` 缺失时用它推出发放时间——用来判断「总有效期的 50%」。
    """
    try:
        value = float(jwt_claims(token).get('iat') or 0)
    except (TypeError, ValueError):
        return 0.0
    return value if value > 0 else 0.0


def expires_of(expire: object, issued_at: float) -> float:
    """平台 token 的过期时间（秒级时间戳）。

    `expire` 缺失（0 / null / 非法）→ `issuedAt + 2h`；这是**客户端口径**，
    不是我们编的（`DEFAULT_ACCESS_TOKEN_TTL_MS`）。值小于 1e12 当秒、否则当毫秒。
    """
    value = _num(expire) or 0.0
    if value > 0:
        return value / 1000 if value >= 1e12 else value
    base = issued_at if issued_at > 0 else time.time()
    return base + C.TOKEN_TTL


def should_refresh(expires_at: float, issued_at: float, *,
                   now: float | None = None) -> bool:
    """该不该续：剩余 ≤ 总有效期 50%（T-41 口径），拿不到签发时间退回 1 小时窗。"""
    current = time.time() if now is None else now
    if expires_at <= 0:
        return False
    if expires_at <= current:
        return True
    total = expires_at - issued_at
    if issued_at > 0 and total > 0:
        return expires_at - current <= total * 0.5
    return expires_at - current <= C.REFRESH_WINDOW


def iso_from_epoch(value: object) -> str:
    number = _num(value) or 0.0
    if number <= 0:
        return ''
    return datetime.fromtimestamp(number, tz=timezone.utc).strftime(
        '%Y-%m-%dT%H:%M:%SZ')


# ── 登录（不带 X-QurWork-*）─────────────────────────────────
def _login_json(response: httpx.Response) -> object:
    try:
        return response.json()
    except ValueError:
        return None


async def send_verify_code(phone: str, *, proxy: str | None = None,
                           timeout: float = C.PLATFORM_TIMEOUT) -> None:
    """发短信验证码：**form-urlencoded**，不带 `aliyun_captcha`、不带客户端头。

    带客户端头时服务端会要求阿里云滑块（同一请求不带就是「验证码发送成功」）。
    「发送过于频繁」是业务回执，原样抛给用户，不吞。
    """
    headers = {'Accept': 'application/json',
               'Content-Type': 'application/x-www-form-urlencoded',
               'User-Agent': C.UA}
    body = f'phone={phone}&type=login'
    async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=10),
            proxy=gw.selected_proxy(proxy) or None) as client:
        try:
            response = await client.post(C.PLATFORM_BASE + C.SEND_CODE_PATH,
                                         headers=headers, content=body)
        except httpx.HTTPError as exc:
            raise gw.network_error('QuWork', exc) from exc
    payload = _login_json(response)
    if isinstance(payload, dict) and payload.get('success') is True:
        return
    raise platform_error_of(payload, response.status_code,
                            fallback=gw.body_said(response.text) or '发送验证码失败')


async def login_with_code(phone: str, code: str, device_identifier: str = '',
                          *, proxy: str | None = None,
                          timeout: float = C.PLATFORM_TIMEOUT) -> dict:
    """用验证码登录（登录即注册）→ `{token, llmToken, expire, user}`。"""
    headers = {'Accept': 'application/json',
               'Content-Type': 'application/json',
               'User-Agent': C.UA}
    body = {
        'phone': str(phone or ''),
        'verification_code': str(code or ''),
        'platform': C.LOGIN_PLATFORM,
        'device_identifier': str(device_identifier or ''),
        'device_uuid': '',
    }
    async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=10),
            proxy=gw.selected_proxy(proxy) or None) as client:
        try:
            response = await client.post(
                C.PLATFORM_BASE + C.LOGIN_PATH, headers=headers,
                content=json.dumps(body, ensure_ascii=False).encode('utf-8'))
        except httpx.HTTPError as exc:
            raise gw.network_error('QuWork', exc) from exc
    payload = _login_json(response)
    if not isinstance(payload, dict) or payload.get('success') is not True:
        raise platform_error_of(payload, response.status_code,
                                fallback=gw.body_said(response.text) or '登录失败')
    data = payload.get('data') if isinstance(payload.get('data'), dict) else {}
    llm_token = str(data.get('llm_token') or '').strip()
    if not llm_token:
        raise PlatformError('登录成功但响应里没有 llm_token', status=502,
                            code='bad_upstream', payload=payload)
    return {
        'token': str(data.get('token') or '').strip(),
        'llmToken': llm_token,
        'expire': _num(data.get('expire')) or 0,
        'user': data.get('user') if isinstance(data.get('user'), dict) else {},
    }


async def _stream_frames(response: httpx.Response) -> AsyncIterator[dict]:  # pragma: no cover
    """（备用）逐块产出 SSE 数据帧；当前适配器直接透传上游字节。"""
    pending = ''
    async for chunk in response.aiter_text():
        pending += chunk
        while '\n' in pending:
            line, pending = pending.split('\n', 1)
            line = line.strip()
            if line.startswith('data:'):
                body = line[5:].strip()
                if body and body != '[DONE]':
                    try:
                        obj = json.loads(body)
                    except ValueError:
                        continue
                    if isinstance(obj, dict):
                        yield obj