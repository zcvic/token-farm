"""AutoClaw 上游协议层（登录 / 刷新 / 目录 / 对话 / 积分 / 任务）。

边界与其它平台一致：本模块只做「协议翻译」，不含选号、冷却、会话粘性；那些
策略在 `adapter.py`。

## 三件必须记住的事

1. **信封**：账号面几乎所有接口都回 `{code,msg,time,trace,data}`，`code=0`
   才是成功。HTTP 200 + 非零 `code` 是常态，不能只看状态码。
2. **refresh token 一次一换**：调用方必须先落盘再使用（`adapter._token_for`）。
   刷新失败时的分级也不一样——`400000` 只说明「这个域名不认」，要换下一个
   host 再试，**不能**直接判会话失效（见 `refresh()`）。
3. **区域决定域名与版本**：国内账号面 / 推理面是两个域名，国际只有一个。
   跨区发 token 只有 401，所以 host 回退**只在同一区域内**做。

## 有意不做

- 不改写用户给的 system / messages。国内 2.x 网关要求**首条 system 消息**以
  官方 agent 身份句开头，否则一律 406；我们只在最前面**追加**一条身份 system
  消息（用户自己的 system 原样排在后面），不删、不改用户内容；
- 不做 force-model / suggested_model 静默改写；
- 不内嵌阿里云滑块：国际 OAuth 只做「打开授权页 + 粘回调」。
"""
from __future__ import annotations

import json
import re
import sys
import time
import urllib.parse
import uuid
from typing import Any, AsyncIterator

import httpx

from ... import config
from ..base import PlatformError
from . import catalog, constants as C, protocol as P

__all__ = [
    'send_code', 'login', 'refresh', 'user_info',
    'fetch_catalog', 'prepare_chat_body', 'chat', 'open_chat', 'iter_chunks',
    'wallets', 'wallet_instances', 'ledgers', 'points_expiring', 'redeem_code',
    'task_list', 'task_complete', 'checkin_task',
    'fission_activities', 'bind_invite_code', 'invite_entry', 'client_config',
    'checkin_card', 'checkin_claim',
    'oauth_captcha_config', 'oauth_url', 'oauth_login',
    'failure_of', 'is_path_miss',
]

# ── 通用 ────────────────────────────────────────────────────
def _selected_proxy(proxy: str | None) -> str:
    if proxy is None:
        return config.effective_http_proxy()
    return str(proxy).strip()


def _timeout(timeout: float) -> httpx.Timeout:
    return httpx.Timeout(timeout, connect=min(10.0, max(3.0, timeout)))


def _json(response: httpx.Response) -> object:
    text = response.text
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _data(payload: object) -> dict:
    if isinstance(payload, dict):
        node = payload.get('data')
        if isinstance(node, dict):
            return node
    return {}


def _pick(raw: dict, *keys: str) -> str:
    for key in keys:
        value = raw.get(key)
        if value not in (None, ''):
            return str(value).strip()
    return ''


def _num(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    text = str(value).replace(',', '').strip()
    if not text:
        return None
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def _int(value: object) -> int:
    number = _num(value)
    return int(number) if number is not None else 0


# ── 错误 ────────────────────────────────────────────────────
def _with_failure(exc: PlatformError,
                  failure: P.Failure) -> PlatformError:
    """把分级结果挂在异常上，供适配器判断「模型级冷却」等。"""
    exc.failure = failure          # type: ignore[attr-defined]
    return exc


def failure_of(exc: PlatformError) -> P.Failure | None:
    failure = getattr(exc, 'failure', None)
    return failure if isinstance(failure, P.Failure) else None


def _error(status: int, payload: object, what: str,
           retry_after: object = None) -> PlatformError | None:
    failure = P.classify_error(status, body=payload, retry_after=retry_after)
    if failure is None:
        return None
    message = failure.message
    # 上游只回业务码、不带 `msg` 时（登录失败常见），用业务码字典补一句人话。
    hint = C.BIZ_MESSAGES.get(failure.biz_code or '') if failure.biz_code else ''
    if hint and (not message or message.startswith('上游 HTTP')):
        message = hint
        failure = P.Failure(failure.kind, failure.status, failure.code, message,
                            retry_after=failure.retry_after,
                            model_scoped=failure.model_scoped,
                            disable_account=failure.disable_account,
                            biz_code=failure.biz_code)
    exc = PlatformError(f'{what}：{message}' if what else message,
                        status=failure.status, code=failure.code,
                        retry_after=failure.retry_after, payload=payload)
    return _with_failure(exc, failure)


def _check_envelope(payload: object, what: str) -> dict:
    """校验业务码并返回信封根（调用方再按需取 `data`）。

    `code` 非零时先交给 `protocol.classify_error` 分级（会话失效 / 单模型额度 /
    风控），认不出的再按 400 客户端错误上抛——**不能**把 `{code: 100001}` 当成
    成功响应继续解析，那只会得到「缺少字段」这种指不到上游的报错。
    """
    if not isinstance(payload, dict):
        # 空 body / 非 JSON：最常见的原因是网关重定向或 WAF 拦截。把「上游到底
        # 回了什么」说清楚，别只留一句「不是 JSON 对象」让用户无从下手。
        raise PlatformError(
            f'{what}：上游返回的不是 JSON（响应体为空或被网关拦截，'
            '通常是登录路径 / 版本号与上游不匹配）',
            status=502, code='bad_response', payload=payload)
    code = P.biz_code_of(payload)
    if code and code != '0':
        exc = _error(200, payload, what)
        if exc is not None:
            raise exc
        message = (P.message_of(payload)
                   or C.BIZ_MESSAGES.get(code, '')
                   or f'业务码 {code}')
        failure = P.Failure(P.KIND_CLIENT, 400, 'biz_error', message,
                            biz_code=code)
        raise _with_failure(
            PlatformError(f'{what}：{message}', status=400, code='biz_error',
                          payload=payload), failure)
    return payload


def _response_error(response: httpx.Response, payload: object,
                    what: str) -> PlatformError:
    retry_after = response.headers.get('retry-after')
    exc = _error(response.status_code, payload, what, retry_after=retry_after)
    if exc is not None:
        return exc
    return PlatformError(f'{what}：上游返回 HTTP {response.status_code}',
                         status=502, code='upstream_error', payload=payload)


def _network_error(exc: Exception) -> PlatformError:
    return PlatformError(f'连接 AutoClaw 失败：{exc}', status=502,
                         code='network_error')


def is_path_miss(exc: PlatformError) -> bool:
    """路径 / 版本不对（而不是账号或额度问题）：可以换下一个候选地址再试。"""
    if exc.status in (404, 405):
        return True
    text = str(exc.message or '').lower()
    return 'not found' in text or 'no route' in text


# ── HTTP ────────────────────────────────────────────────────
def _headers(realm: object, *, access: str = '', extra: dict | None = None,
             accept: str = 'application/json') -> dict[str, str]:
    """签名头 + 鉴权头 + 业务头。

    鉴权头两个都发（`Authorization` 与 `X-Authorization`）：国内 2.x 有「只认
    `X-Authorization`」的说法，国际 1.x 两个都收；多带一个标准头不会让国际版
    报错，少带则可能直接 401。最终收敛成哪种由联调结论决定，见
    `docs/reference/autoclaw-ref.txt`。
    """
    out = P.signed_headers(realm=realm)
    out['Accept'] = accept
    out['Content-Type'] = 'application/json'
    if access:
        out.update(P.bearer_headers(access))
    if extra:
        out.update({str(k): str(v) for k, v in extra.items() if v is not None})
    return out


async def _request(method: str, url: str, *, realm: object, access: str = '',
                   body: object = None, extra: dict | None = None,
                   accept: str = 'application/json',
                   proxy: str | None = None, timeout: float,
                   stream: bool = False) -> httpx.Response:
    headers = _headers(realm, access=access, extra=extra, accept=accept)
    content = (json.dumps(body, ensure_ascii=False).encode('utf-8')
               if body is not None else None)
    try:
        client_ctx = config.http_client(_timeout(timeout),
                                        proxy=_selected_proxy(proxy),
                                        lane='autoclaw')
        async with client_ctx as client:
            request = client.build_request(method, url, headers=headers,
                                           content=content)
            # **必须跟随重定向**：上游网关会把某些路径（历史上是
            # `/userapi/v1/agent-login/`）307 到无尾斜杠版本，且重定向响应体
            # 为空。不跟随就只能读到空 body，表现为「上游返回不是 JSON 对象」，
            # 用户完全看不出真正原因。
            return await client.send(request, stream=stream,
                                     follow_redirects=True)
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc


async def _read_error(response: httpx.Response) -> tuple[str, object]:
    try:
        text = (await response.aread()).decode('utf-8', errors='replace')
    finally:
        try:
            await response.aclose()
        except Exception:  # noqa: BLE001
            pass
    payload: object = None
    if text:
        try:
            payload = json.loads(text)
        except ValueError:
            payload = None
    return text, payload


# ── 国内短信登录 ────────────────────────────────────────────
def _account_url(realm: object, path: str, host: str | None = None) -> str:
    base = host or P.account_hosts(realm)[0]
    return P.join(base, path)


def _token_payload(payload: object) -> dict:
    """登录 / 刷新响应 → 统一 token 结构（含到期时刻）。"""
    data = _data(payload)
    raw = data or (payload if isinstance(payload, dict) else {})
    access = _pick(raw, 'access_token', 'accessToken', 'token')
    if not access:
        raise PlatformError('AutoClaw 响应里没有 access_token', status=502,
                            code='oauth_bad_response', payload=payload)
    refresh = _pick(raw, 'refresh_token', 'refreshToken')
    expires_in = _int(raw.get('expires_in') or raw.get('expiresIn'))
    access_exp = P.token_expiry(access)
    if not access_exp:
        access_exp = time.time() + (expires_in
                                    if expires_in > 0
                                    else C.TOKEN_FALLBACK_SECONDS)
    refresh_expires_in = _int(raw.get('refresh_expires_in')
                              or raw.get('refreshExpiresIn'))
    refresh_exp = P.token_expiry(refresh) if refresh else 0
    if not refresh_exp and refresh_expires_in > 0:
        refresh_exp = time.time() + refresh_expires_in
    return {
        'access_token': access,
        'refresh_token': refresh,
        'expires_at': float(access_exp),
        'refresh_expires_at': float(refresh_exp),
        'expires_in': expires_in,
        'refresh_expires_in': refresh_expires_in,
        'device_id': _pick(raw, 'device_id', 'deviceId'),
        'raw': raw,
    }


async def send_code(realm: object, phone: object, *, device_id: object = '',
                    proxy: str | None = None,
                    timeout: float = C.ACCOUNT_TIMEOUT) -> dict:
    """国内短信发码。返回 `{device_id, message}`；设备号必须与下一步复用。

    `device_id` 为空时上游回 `400001 请求数据有问题`（不是「手机号不对」），
    所以这里没给就现造一个 32 位 hex；登录那一步要用同一个值。
    """
    region = P.normalize_realm(realm)
    if region != 'cn':
        raise PlatformError('AutoClaw 国际版用 OAuth 登录，没有短信验证码',
                            status=400, code='sms_unsupported')
    device = str(device_id or '').strip() or uuid.uuid4().hex
    last: PlatformError | None = None
    for host in P.account_hosts(region):
        try:
            response = await _request(
                'POST', _account_url(region, C.SEND_CODE_PATH, host),
                realm=region, body={
                    'phone': str(phone or '').strip(),
                    'source_id': 'autoclaw',
                    'device_id': device,
                }, proxy=proxy, timeout=timeout)
        except PlatformError as exc:
            last = exc
            continue
        payload = _json(response)
        if response.status_code >= 400:
            exc = _response_error(response, payload, '发送验证码失败')
            if is_path_miss(exc):
                last = exc
                continue
            raise exc
        root = _check_envelope(payload, '发送验证码失败')
        data = _data(root)
        return {
            'device_id': _pick(data, 'device_id', 'deviceId') or device,
            'message': P.message_of(root, '验证码已发送'),
        }
    raise last or PlatformError('发送验证码失败', status=502,
                                code='upstream_error')


async def login(realm: object, phone: object, code: object, *,
                device_id: object = '', proxy: str | None = None,
                timeout: float = C.ACCOUNT_TIMEOUT) -> dict:
    """国内短信登录 → token 结构。

    两个易错点：`agent-login` 的**末尾不能带斜杠**（带斜杠会被网关 307 重定向，
    响应体为空）；`code` 必须以 **JSON 数字**提交（字符串会被判参数错误）。
    第三个：`device_id` **不能为空**（空值同样回 `400001 请求数据有问题`），
    正常路径由 `send_code` 的返回值带进来。

    请求体与官方 2.6.0 一致：`{phone, code, source_id, device_id}`。旧实现多带
    的 `platform: 'web'` 上游并不认，已去掉。
    """
    region = P.normalize_realm(realm)
    if region != 'cn':
        raise PlatformError('AutoClaw 国际版用 OAuth 登录，没有短信验证码',
                            status=400, code='sms_unsupported')
    text = str(code or '').strip()
    if not (len(text) == 6 and text.isdigit()):
        raise PlatformError('验证码必须是 6 位数字', status=400,
                            code='invalid_code')
    # 上游对空 `device_id` 直接回 `400001 请求数据有问题`（与验证码对错无关），
    # 所以这里必须给一个非空值；正常路径由 `send_code` 的返回值带进来。
    device = str(device_id or '').strip() or uuid.uuid4().hex
    last: PlatformError | None = None
    for host in P.account_hosts(region):
        try:
            response = await _request(
                'POST', _account_url(region, C.LOGIN_PATH, host),
                realm=region, body={
                    'phone': str(phone or '').strip(),
                    'code': int(text),
                    'source_id': 'autoclaw',
                    'device_id': device,
                }, proxy=proxy, timeout=timeout)
        except PlatformError as exc:
            last = exc
            continue
        payload = _json(response)
        if response.status_code >= 400:
            exc = _response_error(response, payload, '登录失败')
            if is_path_miss(exc):
                last = exc
                continue
            raise exc
        root = _check_envelope(payload, '登录失败')
        out = _token_payload(root)
        out['device_id'] = (out.get('device_id') or device)
        return out
    raise last or PlatformError('登录失败', status=502, code='upstream_error')


# ── 刷新 ────────────────────────────────────────────────────
async def _refresh_once(region: str, host: str, path: str, refresh_token: str,
                        device_id: str, *, proxy: str | None,
                        timeout: float) -> dict:
    response = await _request(
        'POST', _account_url(region, path, host), realm=region, body={
            'source_id': 'autoclaw',
            'device_id': device_id,
            'refresh_token': refresh_token,
        }, proxy=proxy, timeout=timeout)
    payload = _json(response)
    if response.status_code >= 400:
        raise _response_error(response, payload, '刷新 AutoClaw token 失败')
    root = _check_envelope(payload, '刷新 AutoClaw token 失败')
    out = _token_payload(root)
    if not out.get('refresh_token'):
        out['refresh_token'] = refresh_token
    out['device_id'] = out.get('device_id') or device_id
    return out


async def refresh(realm: object, refresh_token: str, *,
                  device_id: object = '', proxy: str | None = None,
                  timeout: float = C.TOKEN_TIMEOUT) -> dict:
    """用 refresh token 换新 token（旧的会被上游作废）。

    两条与对话不同的分级规则：

      · 业务码 `400002` 表示「这个接口不认，去试 agent-refresh」，不是错误；
      · `400000` 在刷新流程里可能只是「这个域名不认这份 refresh token」，参考
        实现的做法是换下一个 host 再试，全部 host 都 `400000` 才判失效。

    所以这里不套用对话的「400000 = 会话死」分级——那会让一次域名切换把整号
    标成需重登。
    """
    region = P.normalize_realm(realm)
    key = str(refresh_token or '').strip()
    if not key:
        raise PlatformError('缺少 refresh token', status=401,
                            code='login_expired')
    device = str(device_id or '').strip()
    last: PlatformError | None = None
    for host in P.account_hosts(region):
        try:
            return await _refresh_once(region, host, C.REFRESH_PATH, key,
                                       device, proxy=proxy, timeout=timeout)
        except PlatformError as exc:
            failure = failure_of(exc)
            biz = failure.biz_code if failure is not None else ''
            if biz == C.BIZ_REFRESH_FALLBACK:
                try:
                    return await _refresh_once(
                        region, host, C.AGENT_REFRESH_PATH, key, device,
                        proxy=proxy, timeout=timeout)
                except PlatformError as inner:
                    last = inner
                    inner_failure = failure_of(inner)
                    if (inner_failure is not None
                            and inner_failure.biz_code == C.BIZ_AUTH_EXPIRED):
                        continue
                    raise
            if biz == C.BIZ_AUTH_EXPIRED:
                # 这个域名不认，换下一个 host；全部都不认才算失效。
                last = exc
                continue
            if is_path_miss(exc):
                last = exc
                continue
            raise
    raise last or PlatformError('AutoClaw 登录已失效，请重新登录', status=401,
                                code='login_expired')


# ── 账号信息 ────────────────────────────────────────────────
async def user_info(realm: object, access: str, *, device_id: object = '',
                    proxy: str | None = None,
                    timeout: float = C.ACCOUNT_TIMEOUT) -> dict:
    """读一次 `user-info`：客户端启动那次调用还会触发登录奖励入账。"""
    region = P.normalize_realm(realm)
    last: PlatformError | None = None
    for host in P.account_hosts(region):
        try:
            response = await _request(
                'POST', _account_url(region, C.USER_INFO_PATH, host),
                realm=region, access=access, body={
                    'source_id': 'autoclaw',
                    'device_id': str(device_id or '').strip(),
                }, proxy=proxy, timeout=timeout)
        except PlatformError as exc:
            last = exc
            continue
        payload = _json(response)
        if response.status_code >= 400:
            exc = _response_error(response, payload, '读取账号信息失败')
            if is_path_miss(exc):
                last = exc
                continue
            raise exc
        root = _check_envelope(payload, '读取账号信息失败')
        data = _data(root) or root
        return {
            'user_id': _pick(data, 'user_id', 'userId', 'uid', 'id'),
            'name': _pick(data, 'name', 'nickname', 'user_name', 'userName'),
            'email': _pick(data, 'email', 'user_email', 'userEmail'),
            'phone': _pick(data, 'phone', 'mobile', 'phone_number'),
            'raw': data,
        }
    raise last or PlatformError('读取账号信息失败', status=502,
                                code='upstream_error')


# ── 模型目录 ────────────────────────────────────────────────
async def fetch_catalog(realm: object, access: str = '', *,
                        device_id: object = '', proxy: str | None = None,
                        timeout: float = C.MODELS_TIMEOUT) -> list[dict]:
    """读实时模型目录；按「推理面 → 账号面」的候选基址逐个试。

    目录是实时事实源，没有离线快照：全部候选都失败时抛错，由适配器决定退回
    上一份真实目录（连历史都没有就返回空表）。
    """
    region = P.normalize_realm(realm)
    last: PlatformError | None = None
    for host in P.catalog_hosts(region):
        try:
            response = await _request(
                'GET', P.model_config_url(host), realm=region, access=access,
                extra={'X-Request-Model': ''}, proxy=proxy, timeout=timeout)
        except PlatformError as exc:
            last = exc
            continue
        payload = _json(response)
        if response.status_code >= 400:
            exc = _response_error(response, payload, '拉取模型目录失败')
            if is_path_miss(exc):
                last = exc
                continue
            raise exc
        root = _check_envelope(payload, '拉取模型目录失败')
        models = catalog.parse(root, realm=region)
        if models:
            return models
        last = PlatformError('AutoClaw 返回的模型目录为空', status=502,
                             code='empty_catalog', payload=payload)
    raise last or PlatformError('拉取模型目录失败', status=502,
                                code='upstream_error')


# ── 对话 ────────────────────────────────────────────────────
#: 国内 2.x 的「输出预算」字段。上游对 16..8192 的小正整数回 406（不传或
#: >=10000 放行，官方自动评审就发 10000）；国际 1.x 可以带，所以按区域剥。
_MAX_TOKEN_FIELDS = ('max_tokens', 'max_completion_tokens', 'max_output_tokens')

#: 国内 2.x 推理网关的入口指纹（实测于 2026-12）：**第一条 system 消息**的
#: 内容必须以这 56 个字符开头，否则不论模型 / 头 / 体都对 406（响应体为空）。
#: 少一个字符就失败，多出来的尾巴、后面再跟用户自己的 system 都不影响。
_HARNESS_IDENTITY_STEM = (
    'You are AutoClaw. Answer the user directly and concisely')
_HARNESS_IDENTITY = f'{_HARNESS_IDENTITY_STEM}.'


def _ensure_harness_identity(payload: dict) -> None:
    """给国内 2.x 补上网关要求的身份 system 消息。

    只在最前面追加，用户给的 system 不动；已经符合时保持原样（不重复追加）。
    """
    messages = payload.get('messages')
    if not isinstance(messages, list) or not messages:
        return
    for message in messages:
        if not isinstance(message, dict):
            continue
        if str(message.get('role') or '').lower() != 'system':
            continue
        if str(message.get('content') or '').startswith(_HARNESS_IDENTITY_STEM):
            return
        break
    payload['messages'] = [{'role': 'system', 'content': _HARNESS_IDENTITY},
                           *messages]



def prepare_chat_body(realm: object, body: dict) -> dict:
    """按区域契约整理请求体。

    · 国内 2.x 在最前面补一条官方 agent 身份 system 消息：上游要求「第一条
      system 必须以 `You are AutoClaw. Answer the user directly and
      concisely` 开头」，否则一律 406。只追加，不改用户给的 system / messages。
    · 国内 2.x 剥掉 `max_tokens` 族：上游对这些字段的小值（16..8192）回
      406，带上会让整次请求失败；本适配器不猜阈值、也不把用户的小值悄悄
      抬到 10000，输出预算交给上游默认值。
    · 流式补 `stream_options.include_usage=true`，否则拿不到 usage。
    · `reasoning_effort` 原样保留：两代契约对它的说法互相矛盾，剥掉会静默
      改变客户端语义，交给上游判定并原样暴露错误。
    """
    payload = dict(body or {})
    region = P.normalize_realm(realm)
    if P.site(region).get('contract') == 'v2':
        for field in _MAX_TOKEN_FIELDS:
            payload.pop(field, None)
        _ensure_harness_identity(payload)
    if payload.get('stream'):
        options = payload.get('stream_options')
        options = dict(options) if isinstance(options, dict) else {}
        options.setdefault('include_usage', True)
        payload['stream_options'] = options
    return payload


def chat_headers(realm: object, access: str, model: str, *,
                 device_id: object = '', session_id: str = '',
                 agent_id: str = '', stream: bool = False) -> dict[str, str]:
    """对话头。

    `X-Request-Model` 是模型名的权威位置（部分版本也读 `body.model`，所以两处
    都写）。`X-Harness-Type` 在对话里**禁发**（406），本函数从不发它。
    国内 2.x 的头集合见 `_chat_extra`。
    """
    region = P.normalize_realm(realm)
    return _headers(
        region, access=access,
        extra=_chat_extra(region, model, device_id, session_id, agent_id),
        accept='text/event-stream' if stream else 'application/json')


async def chat(realm: object, access: str, body: dict, *, model: str,
               device_id: object = '', session_id: str = '',
               agent_id: str = '', proxy: str | None = None,
               timeout: float = 300) -> dict:
    """非流式对话：按「推理面基址 × 区域首选路径」逐个试，404 才换下一个。"""
    region = P.normalize_realm(realm)
    payload = {**prepare_chat_body(region, body), 'stream': False}
    payload['model'] = str(model or payload.get('model') or '')
    last: PlatformError | None = None
    for host in P.inference_hosts(region):
        for path in P.chat_paths(region):
            try:
                response = await _request(
                    'POST', P.join(host, path), realm=region, access=access,
                    body=payload,
                    extra=_chat_extra(region, model, device_id, session_id,
                                      agent_id),
                    proxy=proxy, timeout=timeout)
            except PlatformError as exc:
                last = exc
                continue
            raw = _json(response)
            if response.status_code >= 400:
                exc = _response_error(response, raw, 'AutoClaw 对话失败')
                if is_path_miss(exc):
                    last = exc
                    continue
                raise exc
            root = _check_envelope(raw, 'AutoClaw 对话失败')
            choices = root.get('choices')
            if not isinstance(choices, list) or not choices:
                raise PlatformError('AutoClaw 对话响应缺少 choices', status=502,
                                    code='bad_upstream', payload=root)
            return root
    raise last or PlatformError('AutoClaw 对话失败', status=502,
                                code='upstream_error')


def _chat_extra(realm: str, model: str, device_id: object,
                session_id: str, agent_id: str) -> dict[str, str]:
    """对话业务头（除签名 / 鉴权 / Accept 之外的部分）。

    国内 2.x 对齐官方 2.6.0 的 `managed_model_gateway` 请求头：官方只带
    `X-Request-Model`、`X-Client-Type: pc`、`x_trace_id: autoclaw-desktop`、
    `X-Trace-Id` + `X-Request-Id`（同一个 UUID）与 `X-Session-Id`，另外还有
    `X-Agent-Id: main`（实测官方会发，但不是 406 的必要条件，这里不发）。
    早期实现多带的 `X-Device-Id` 不在官方对话头里，会扩大与官方请求的形态
    差异，因此 2.x 不再发送。

    国际 1.x 维持原样（只有 `X-Request-Model`；给了设备 id 才带
    `X-Device-Id`），不做未经实测的头集合改动。
    """
    extra: dict[str, str] = {'X-Request-Model': str(model or '')}
    if P.site(realm).get('contract') != 'v2':
        device = str(device_id or '').strip()
        if device:
            extra['X-Device-Id'] = device
        return extra

    request_id = str(uuid.uuid4())
    extra['X-Client-Type'] = C.CLIENT_TYPE
    extra['x_trace_id'] = C.TRACE_ID
    # 官方把同一个 physicalRequestId 同时写进这两个头。
    extra['X-Trace-Id'] = request_id
    extra['X-Request-Id'] = request_id
    if session_id:
        extra['X-Session-Id'] = session_id
    return extra


async def open_chat(realm: object, access: str, body: dict, *, model: str,
                    device_id: object = '', session_id: str = '',
                    agent_id: str = '', proxy: str | None = None,
                    idle_timeout: float = 120,
                    connect_timeout: float = 10) -> httpx.Response:
    """流式对话：返回**未读取**的上游响应（调用方负责关闭）。

    上游有时把错误 / 风控伪装成 HTTP 200 + JSON（不是 SSE）。这里先看
    `content-type`：不是事件流就一次性读完、按信封分级，绝不把 JSON 当 SSE
    发给客户端。
    """
    region = P.normalize_realm(realm)
    payload = {**prepare_chat_body(region, body), 'stream': True}
    payload['model'] = str(model or payload.get('model') or '')
    last: PlatformError | None = None
    for host in P.inference_hosts(region):
        for path in P.chat_paths(region):
            url = P.join(host, path)
            try:
                response = await _request(
                    'POST', url, realm=region, access=access, body=payload,
                    extra=_chat_extra(region, model, device_id, session_id,
                                      agent_id),
                    accept='text/event-stream', proxy=proxy,
                    timeout=idle_timeout, stream=True)
            except PlatformError as exc:
                last = exc
                continue
            if response.status_code >= 400:
                _, raw = await _read_error(response)
                exc = _response_error(response, raw, 'AutoClaw 对话失败')
                if is_path_miss(exc):
                    last = exc
                    continue
                raise exc
            ctype = str(response.headers.get('content-type') or '').lower()
            if 'text/event-stream' not in ctype:
                text, raw = await _read_error(response)
                if isinstance(raw, dict):
                    _check_envelope(raw, 'AutoClaw 对话失败')
                    if isinstance(raw.get('choices'), list):
                        raise PlatformError(
                            'AutoClaw 忽略了 stream，返回了完整响应', status=502,
                            code='not_sse', payload=raw)
                raise PlatformError(
                    text[:200] or 'AutoClaw 对话接口未返回 SSE', status=502,
                    code='bad_upstream', payload=raw)
            return response
    raise last or PlatformError('AutoClaw 对话失败', status=502,
                                code='upstream_error')


async def iter_chunks(response: httpx.Response) -> AsyncIterator[dict]:
    """把上游 SSE 读成 OpenAI chunk dict；跳过保活 / `[DONE]`。"""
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
        elif line.startswith(':') or line.startswith('event:') \
                or line.startswith('id:') or line.startswith('retry:'):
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


# ── 积分 / 账单 ────────────────────────────────────────────
async def _account_get(realm: object, path: str, access: str, *,
                       device_id: object, proxy: str | None,
                       timeout: float, what: str) -> dict:
    return await _account_request('GET', realm, path, access,
                                  device_id=device_id, proxy=proxy,
                                  timeout=timeout, what=what)


async def _account_request(method: str, realm: object, path: str, access: str,
                           *, device_id: object, proxy: str | None,
                           timeout: float, what: str,
                           body: object = None,
                           extra: dict | None = None) -> dict:
    """账号面 GET / POST 的公共骨架（按 host 回退，`404/405` 才换域名）。"""
    region = P.normalize_realm(realm)
    last: PlatformError | None = None
    headers: dict = {}
    device = str(device_id or '').strip()
    if device:
        headers['X-Device-Id'] = device
    if extra:
        headers.update(extra)
    for host in P.account_hosts(region):
        try:
            response = await _request(
                method, P.join(host, path), realm=region, access=access,
                body=body, extra=headers or None, proxy=proxy,
                timeout=timeout)
        except PlatformError as exc:
            last = exc
            continue
        payload = _json(response)
        if response.status_code >= 400:
            exc = _response_error(response, payload, what)
            if is_path_miss(exc):
                last = exc
                continue
            raise exc
        return _check_envelope(payload, what)
    raise last or PlatformError(f'{what}：没有可用地址', status=502,
                                code='upstream_error')


async def wallets(realm: object, access: str, *, device_id: object = '',
                  proxy: str | None = None,
                  timeout: float = C.ACCOUNT_TIMEOUT) -> dict:
    """总积分：`data.total_balance`（兼容 `wallets[]` 分钱包求和）。"""
    root = await _account_get(realm, C.WALLETS_PATH, access,
                              device_id=device_id, proxy=proxy,
                              timeout=timeout, what='查询积分失败')
    data = _data(root)
    total = _num(data.get('total_balance'))
    if total is None:
        total = _num(data.get('totalBalance'))
    wallets_list = data.get('wallets')
    if not isinstance(wallets_list, list):
        wallets_list = root.get('wallets')
    items = [item for item in wallets_list if isinstance(item, dict)] \
        if isinstance(wallets_list, list) else []
    if total is None and items:
        total = sum(_num(item.get('balance')) or 0.0 for item in items)
    return {
        'total': total if total is not None else 0.0,
        'wallets': items,
        'raw': data or root,
    }


async def wallet_instances(realm: object, access: str, *,
                           device_id: object = '', proxy: str | None = None,
                           timeout: float = C.ACCOUNT_TIMEOUT) -> list[dict]:
    """按用途分类的余额（daily / reward / subscription …）。"""
    root = await _account_get(realm, C.WALLET_INSTANCES_PATH, access,
                              device_id=device_id, proxy=proxy,
                              timeout=timeout, what='查询钱包明细失败')
    data = _data(root)
    items = data.get('wallet_instances') or data.get('instances') \
        or root.get('wallet_instances')
    return [item for item in items if isinstance(item, dict)] \
        if isinstance(items, list) else []


async def ledgers(realm: object, access: str, *, device_id: object = '',
                  query: dict | None = None, proxy: str | None = None,
                  timeout: float = C.ACCOUNT_TIMEOUT) -> list[dict]:
    """逐条账单；筛选参数按上游原样透传（调用方负责拼 `model` / 时间窗）。"""
    path = C.LEDGERS_PATH
    params = {str(k): str(v) for k, v in (query or {}).items()
              if v not in (None, '')}
    if params:
        path = f'{path}?{urllib.parse.urlencode(params)}'
    root = await _account_get(realm, path, access, device_id=device_id,
                              proxy=proxy, timeout=timeout, what='查询积分账单失败')
    data = _data(root)
    items = data.get('items') or data.get('ledgers') or root.get('items')
    return [item for item in items if isinstance(item, dict)] \
        if isinstance(items, list) else []


async def points_expiring(realm: object, access: str, *,
                          device_id: object = '', proxy: str | None = None,
                          timeout: float = C.ACCOUNT_TIMEOUT) -> list[dict]:
    """临期积分列表（展示用）。"""
    root = await _account_get(realm, C.POINTS_EXPIRING_PATH, access,
                              device_id=device_id, proxy=proxy,
                              timeout=timeout, what='查询临期积分失败')
    data = _data(root)
    items = data.get('items') or data.get('points') or root.get('items')
    return [item for item in items if isinstance(item, dict)] \
        if isinstance(items, list) else []


async def redeem_code(realm: object, access: str, code: object, *,
                      device_id: object = '', proxy: str | None = None,
                      timeout: float = C.ACCOUNT_TIMEOUT) -> dict:
    """兑换码：`POST /agent-assetmgr/api/v1/autoglm-codes/redeem`。"""
    value = str(code or '').strip()
    if not value:
        raise PlatformError('请填写兑换码', status=400,
                            code='missing_redeem_code')
    root = await _account_request(
        'POST', realm, C.REDEEM_PATH, access, device_id=device_id,
        proxy=proxy, timeout=timeout, what='兑换失败',
        # 官方 2.6.0 的 body 只有 `biz_app_id` + `code`（不带 `source_id`）。
        body={'biz_app_id': C.FISSION_BUSINESS, 'code': value})
    data = _data(root)
    return {
        'ok': True,
        'amount': _num(data.get('amount') or data.get('points')),
        'message': P.message_of(root, '兑换成功'),
        'raw': data or root,
    }


# ── 邀请码 / 裂变 ──────────────────────────────────────────
def _activity_view(raw: object) -> dict:
    """活动条目归一：秒级时间戳保留，另给 `active` 布尔值方便前端判断。"""
    item = raw if isinstance(raw, dict) else {}
    starts = _int(item.get('starts_at') or item.get('startsAt'))
    ends = _int(item.get('ends_at') or item.get('endsAt'))
    now = int(time.time())
    enabled = item.get('enabled')
    active = (enabled is not False and starts > 0 and ends > 0
              and starts <= now <= ends)
    placements = item.get('placements')
    return {
        'activity_id': _pick(item, 'activity_id', 'activityId'),
        'business': _pick(item, 'business'),
        'invite_business': _pick(item, 'invite_business', 'inviteBusiness'),
        'enabled': enabled is not False,
        'starts_at': starts,
        'ends_at': ends,
        'status': _pick(item, 'status'),
        'active': active,
        'placements': [str(x) for x in placements
                       if isinstance(placements, list)] if isinstance(
                           placements, list) else [],
        'inviter_reward': _num(item.get('bind_inviter_reward_amount')),
        'invitee_reward': _num(item.get('bind_invitee_reward_amount')),
        'inviter_limit': _int(item.get('bind_inviter_reward_limit')),
    }


async def fission_activities(realm: object, *, proxy: str | None = None,
                             timeout: float = C.ACCOUNT_TIMEOUT) -> list[dict]:
    """邀请码活动列表：`GET /agent-assetmgr/api/v1/fission-v2/online-activity-info`。

    **不需要登录**（未带 token 也返回 `code:0`），所以任务面板可以在读不到
    账号状态时仍然展示「活动是否在跑」。`code` 为 `400000/410000` 表示被拒。
    """
    path = (f'{C.FISSION_ACTIVITY_PATH}'
            f'?business={urllib.parse.quote(C.FISSION_BUSINESS)}')
    root = await _account_get(realm, path, '', device_id='', proxy=proxy,
                              timeout=timeout, what='读取邀请活动失败')
    data = _data(root)
    items = data.get('activities') or root.get('activities')
    return [_activity_view(item) for item in items
            if isinstance(item, dict)] if isinstance(items, list) else []


async def bind_invite_code(realm: object, access: str, invite_code: object, *,
                           device_id: object = '', proxy: str | None = None,
                           timeout: float = C.ACCOUNT_TIMEOUT) -> dict:
    """绑定邀请码：`POST /agent-assetmgr/api/v1/fission-v2/bind`。

    `activity_id` 固定为 `autoclaw_fission`；`code === 0` 才算成功，其余业务码
    都是拒绝（邀请码无效 / 已绑定 / 活动结束），不能当网络错误重试。
    """
    value = str(invite_code or '').strip()
    if not value:
        raise PlatformError('请填写邀请码', status=400,
                            code='missing_invite_code')
    root = await _account_request(
        'POST', realm, C.FISSION_BIND_PATH, access, device_id=device_id,
        proxy=proxy, timeout=timeout, what='绑定邀请码失败',
        body={
            'activity_id': C.FISSION_ACTIVITY_ID,
            'business': C.FISSION_BUSINESS,
            'invite_code': value,
            'source_id': 'autoclaw',
            'device_id': str(device_id or '').strip(),
        })
    return {
        'bound': True,
        'invite_code': value,
        'message': P.message_of(root, '邀请关系已绑定'),
        'raw': _data(root) or root,
    }


def _conf_value(node: object, key: str) -> object:
    """`conf-get` 的配置项形如 `{desc, value}`；`value` 不存在时返回节点本身。"""
    if not isinstance(node, dict):
        return None
    inner = node.get(key)
    if isinstance(inner, dict) and 'value' in inner:
        return inner.get('value')
    return inner


async def client_config(realm: object, *, device_id: object = '',
                        proxy: str | None = None,
                        timeout: float = C.ACCOUNT_TIMEOUT) -> dict:
    """读客户端通用配置：`POST /agentdr/v1/assistant/conf-get`。

    **不需要登录**（带签名头即可，实测 `code:0`），所以任务面板在账号还没刷新
    token 时也能读到邀请入口。响应 `data.value` 是一段 **JSON 字符串**，解析后
    才是真正的配置树。
    """
    root = await _account_request(
        'POST', realm, C.CONF_GET_PATH, '', device_id=device_id,
        proxy=proxy, timeout=timeout, what='读取客户端配置失败',
        body={'source_id': 'autoclaw',
              'device_id': str(device_id or '').strip(),
              'key': C.CONF_GET_KEY, 'app': C.CONF_GET_APP})
    data = _data(root)
    value = data.get('value') if isinstance(data, dict) else None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = None
    return value if isinstance(value, dict) else {}


async def invite_entry(realm: object, access: str = '', *,
                       device_id: object = '', proxy: str | None = None,
                       timeout: float = C.ACCOUNT_TIMEOUT,
                       activities: list[dict] | None = None,
                       uid: object = '') -> dict:
    """邀请入口：`conf-get` 的 `settings_page.credits.invite_fission`。

    返回 `{activity_id, url_template, url, text}`。`url` 是把模板里**所有**
    官方占位符都填好的链接（取不到活动或账号信息时为空串）。

    官方 2.6.0 的 `renderUrlTemplate` 会替换 `{{name}}` / `{{channel}}` /
    `{{version}}` / `{{os}}` / `{{userId}}` / `{{token}}` / `{{tokenType}}` /
    `{{lang}}`，再用 `window.open` 打开——也就是说这条链接是「打开我的邀请页」
    的入口，**不是**可直接转发给别人的分享链接（`{{token}}` 是本人凭证）。
    这里照官方语义渲染；前端只展示、不冒充分享链接。

    `activities` 可由调用方传入已读到的活动列表，避免同一轮面板刷新把
    `fission-v2/online-activity-info` 打两次。
    """
    config = await client_config(realm, device_id=device_id, proxy=proxy,
                                 timeout=timeout)
    node: object = config
    for key in ('settings_page', 'credits', 'invite_fission'):
        node = _conf_value(node, key)
    if not isinstance(node, dict):
        return {}
    template = _pick(node, 'url', 'url_template', 'urlTemplate')
    text = _pick(node, 'text')
    activity_id = ''
    try:
        items = activities if activities is not None else \
            await fission_activities(realm, proxy=proxy, timeout=timeout)
        for item in items:
            if C.FISSION_PLACEMENT in (item.get('placements') or []):
                activity_id = str(item.get('activity_id') or '')
                break
    except PlatformError:
        activity_id = ''
    url = ''
    if template and activity_id:
        url = _render_template(template, {
            'activity_id': activity_id,
            'name': C.PRODUCT,
            'channel': str(P.site(realm).get('channel')
                           or C.DEFAULT_CHANNEL).strip(),
            'version': str(P.site(realm).get('version') or '').strip(),
            'os': 'win' if sys.platform.startswith('win') else (
                'mac' if sys.platform == 'darwin' else 'linux'),
            'userId': str(uid or '').strip(),
            'token': str(access or '').strip(),
            'tokenType': 'autoglm',
            'lang': C.DEFAULT_LANG,
        }, known=C.FISSION_URL_VARS)
    return {
        'activity_id': activity_id,
        'url_template': template,
        'url': url or '',
        'text': text,
    }


_TEMPLATE_VAR = re.compile(r'\{\{(\w+)\}\}')


def _render_template(template: str, values: dict,
                     known: tuple[str, ...] = ()) -> str:
    """替换官方那套 `{{var}}` 占位符；任一**已知**占位符取不到值就整体放弃。

    与官方 `hpf()` 一致：**不认识的**占位符原样保留，**认识的**但值为空
    则返回空串（官方返回 `null`，前端按「链接不可用」处理）。
    """
    failed = False
    names = set(known) | set(values)

    def sub(match: 're.Match[str]') -> str:
        nonlocal failed
        key = match.group(1)
        if key not in names:
            return match.group(0)
        value = str(values.get(key) or '').strip()
        if not value:
            failed = True
            return match.group(0)
        # 对齐官方 `encodeURIComponent`：保留 `-_.!~*'()`。
        return urllib.parse.quote(value, safe="-_.!~*'()")

    rendered = _TEMPLATE_VAR.sub(sub, template)
    if failed:
        return ''
    # 官方同样只放行 http(s) 且不带账号密码的链接，长度上限 2048。
    if len(rendered) > 2048:
        return ''
    try:
        parts = urllib.parse.urlsplit(rendered)
    except ValueError:
        return ''
    if parts.scheme not in ('http', 'https') or parts.username \
            or parts.password:
        return ''
    return rendered


# ── 签到卡（官方 2.6.0）────────────────────────────────────
def _checkin_card_view(data: object) -> dict:
    """`/checkin/card` 的 `data` → 面板可用的签到卡结构。

    上游字段：`biz_date` / `card_visible` / `claim_status` /
    `total_claimable_amount` / `claimed_amount` / `daily.{title,amount,streak}` /
    `events[]` / `claimed_items[]`。这里只取展示必需的字段，原始结构放 `raw`。
    """
    node = data if isinstance(data, dict) else {}
    daily = node.get('daily') if isinstance(node.get('daily'), dict) else {}
    streak = daily.get('streak') if isinstance(
        daily.get('streak'), dict) else {}
    status = _pick(node, 'claim_status')
    claimed = status == 'claimed'
    processing = status == 'processing'
    events = node.get('events')
    # 官方口径：连签天数优先取 `projected_current_streak_days`（含今天），
    # 目标天数取连续奖励的最后一个档位（tiers[].target_days），
    # 上限取 `projected_max_streak_days`。
    tiers = streak.get('tiers')
    targets = sorted(_int(item.get('target_days'))
                     for item in (tiers if isinstance(tiers, list) else [])
                     if isinstance(item, dict) and _int(item.get('target_days')))
    # 官方 `lYi()` 把连签天数夹在 0~7（一周一循环），越界值一律截断。
    def streak_days(*keys: str) -> int:
        for key in keys:
            value = _int(streak.get(key))
            if value:
                return max(0, min(7, value))
        return 0

    return {
        'known': True,
        'visible': node.get('card_visible') is True,
        'biz_date': _pick(node, 'biz_date'),
        'claim_status': status,
        'checked_in': claimed or processing,
        'already': claimed,
        'claimable_amount': _num(node.get('total_claimable_amount')),
        'claimed_amount': _num(node.get('claimed_amount')),
        'title': _pick(daily, 'title'),
        'amount': _num(daily.get('amount')),
        'continuous_days': streak_days('projected_current_streak_days',
                                      'current_streak_days'),
        'max_days': streak_days('projected_max_streak_days',
                                'max_streak_days'),
        'target_days': targets[-1] if targets else 7,
        'events': [item for item in events if isinstance(item, dict)]
        if isinstance(events, list) else [],
        'raw': node,
    }


async def checkin_card(realm: object, access: str, *,
                       device_id: object = '', proxy: str | None = None,
                       timeout: float = C.ACCOUNT_TIMEOUT) -> dict:
    """读今日签到卡：`GET /asset-operation/api/v1/checkin/card`。

    官方客户端每次都会带 `X-Request-ID`（UUID）；上游用它做链路追踪，缺失时
    部分环境会直接拒。返回 `{known: False}` 表示卡片不可用（`card_visible`
    为假或结构不认识），**不是**错误。
    """
    root = await _account_request(
        'GET', realm, C.CHECKIN_CARD_PATH, access, device_id=device_id,
        proxy=proxy, timeout=timeout, what='读取签到状态失败',
        extra={'X-Request-ID': str(uuid.uuid4())})
    data = _data(root)
    if not data:
        return {'known': False, 'visible': False, 'checked_in': None}
    return _checkin_card_view(data)


async def checkin_claim(realm: object, access: str, *,
                        client_request_id: str = '',
                        device_id: object = '', proxy: str | None = None,
                        timeout: float = C.ACCOUNT_TIMEOUT) -> dict:
    """领取今日签到：`POST /asset-operation/api/v1/checkin/claim`。

    `client_request_id` 是幂等键：重复提交同一个 id 上游会回放上次结果而不是
    重复发放。业务码 `650304`（已领过）与 `650302`（处理中）都按成功语义返回。

    幂等键用**带连字符的 UUID**：官方 schema 是 `f.string().uuid()`，
    `uuid4().hex` 那种 32 位裸 hex 不是合法 UUID，部分环境会拒。
    """
    request_id = str(client_request_id or '').strip() or str(uuid.uuid4())
    try:
        root = await _account_request(
            'POST', realm, C.CHECKIN_CLAIM_PATH, access,
            device_id=device_id, proxy=proxy, timeout=timeout,
            what='签到失败',
            body={'client_request_id': request_id},
            extra={'X-Request-ID': str(uuid.uuid4())})
    except PlatformError as exc:
        failure = failure_of(exc)
        biz = failure.biz_code if failure is not None else ''
        if biz == C.BIZ_ALREADY_CLAIMED:
            return {'ok': True, 'already': True, 'claimed': True,
                    'message': '今日已签到', 'claimed_amount': 0,
                    'request_id': request_id, 'raw': {}}
        if biz == C.BIZ_CHECKIN_PROCESSING:
            return {'ok': True, 'already': False, 'claimed': True,
                    'message': '签到正在处理，稍后到账', 'claimed_amount': 0,
                    'request_id': request_id, 'raw': {}}
        if biz == C.BIZ_NOT_ELIGIBLE:
            return {'ok': True, 'already': False, 'claimed': False,
                    'message': '当前没有可领取的签到奖励', 'claimed_amount': 0,
                    'request_id': request_id, 'raw': {}}
        if biz == C.BIZ_IDENTITY_UNAVAILABLE:
            # 企业号 / 身份不可用：不是「签到坏了」，别让批量签到记失败。
            return {'ok': True, 'already': False, 'claimed': False,
                    'message': '当前账号不支持签到', 'claimed_amount': 0,
                    'request_id': request_id, 'raw': {}}
        raise
    data = _data(root)
    items = data.get('items')
    replayed = bool(items) and all(
        isinstance(item, dict) and item.get('replayed') is True
        for item in items)
    outcome = _pick(data, 'result')
    # 官方 `_mn()` 只认 `success` / `partial_success`；空或未知 outcome 是
    # 「响应格式不认识」，不能当成功（否则会把没到账的签到记成已签）。
    succeeded = outcome in ('success', 'partial_success')
    return {
        'ok': succeeded,
        'already': replayed,
        'claimed': succeeded,
        'outcome': outcome,
        'claimed_amount': _num(data.get('claimed_amount')) or 0.0,
        'biz_date': _pick(data, 'biz_date'),
        'retryable': data.get('retryable') is True,
        'request_id': request_id,
        'message': '今日已签到' if replayed else (
            '签到成功' if succeeded else '签到结果未确认，请稍后刷新'),
        'raw': data or root,
    }


# ── 任务 / 签到 ────────────────────────────────────────────
async def task_list(realm: object, access: str, *, device_id: object = '',
                    proxy: str | None = None,
                    timeout: float = C.ACCOUNT_TIMEOUT) -> list[dict]:
    """任务列表（用来判断今日是否已签）。"""
    root = await _account_get(realm, C.TASK_LIST_PATH, access,
                              device_id=device_id, proxy=proxy,
                              timeout=timeout, what='查询任务列表失败')
    data = _data(root)
    items = data.get('tasks') or data.get('items') or root.get('tasks')
    return [item for item in items if isinstance(item, dict)] \
        if isinstance(items, list) else []


async def task_complete(realm: object, access: str, task_id: object, *,
                        device_id: object = '', proxy: str | None = None,
                        timeout: float = C.ACCOUNT_TIMEOUT) -> dict:
    """完成一个任务（签到用 `daily_signin`）。服务端幂等。"""
    region = P.normalize_realm(realm)
    last: PlatformError | None = None
    extra = {'X-Device-Id': str(device_id or '').strip()} \
        if str(device_id or '').strip() else {}
    for host in P.inference_hosts(region):
        try:
            response = await _request(
                'POST', P.join(host, C.TASK_COMPLETE_PATH), realm=region,
                access=access, body={'task_id': str(task_id or ''),
                                     'source_id': 'autoclaw'},
                extra=extra, proxy=proxy, timeout=timeout)
        except PlatformError as exc:
            last = exc
            continue
        payload = _json(response)
        if response.status_code >= 400:
            exc = _response_error(response, payload, '完成任务失败')
            if is_path_miss(exc):
                last = exc
                continue
            raise exc
        root = _check_envelope(payload, '完成任务失败')
        data = _data(root)
        already = data.get('already_completed')
        if already is None:
            already = data.get('alreadyCompleted')
        return {
            'ok': True,
            'already': bool(already),
            'reward': _num(data.get('reward') or data.get('points')),
            'message': P.message_of(root, '任务已完成'),
            'raw': data or root,
        }
    raise last or PlatformError('完成任务失败', status=502,
                                code='upstream_error')


async def checkin_task(realm: object, access: str, *, device_id: object = '',
                       task_id: str = C.TASK_DAILY_SIGNIN,
                       proxy: str | None = None,
                       timeout: float = C.ACCOUNT_TIMEOUT) -> dict:
    return await task_complete(realm, access, task_id, device_id=device_id,
                               proxy=proxy, timeout=timeout)


# ── 国际 OAuth（只做「打开授权页 + 粘回调」）────────────────
async def oauth_captcha_config(realm: object, *, proxy: str | None = None,
                               timeout: float = C.ACCOUNT_TIMEOUT) -> dict:
    """读滑块配置。第一版不内嵌滑块，只用于判断「上游是否要求人机校验」。"""
    region = P.normalize_realm(realm)
    host = P.account_hosts(region)[0]
    response = await _request('POST', P.join(host, C.OAUTH_CAPTCHA_PATH),
                              realm=region, body={'source_id': 'autoclaw'},
                              proxy=proxy, timeout=timeout)
    payload = _json(response)
    if response.status_code >= 400:
        raise _response_error(response, payload, '读取 OAuth 校验配置失败')
    root = _check_envelope(payload, '读取 OAuth 校验配置失败')
    return _data(root) or root


async def oauth_url(realm: object, vendor: object, *, device_id: object = '',
                    navigate_uri: str = '', captcha_param: object = None,
                    proxy: str | None = None,
                    timeout: float = C.ACCOUNT_TIMEOUT) -> str:
    """申请授权页地址；`vendor` 只能是 `zai` / `google`。"""
    region = P.normalize_realm(realm)
    name = str(vendor or '').strip().lower()
    if name not in C.OAUTH_VENDORS:
        raise PlatformError(f'未知的 OAuth 提供方：{vendor!r}', status=400,
                            code='invalid_vendor')
    body: dict[str, Any] = {
        'source_id': 'autoclaw',
        'device_id': str(device_id or '').strip(),
        'navigate_uri': str(navigate_uri or ''),
    }
    if captcha_param not in (None, '', {}):
        body['ali_captcha_verify_param'] = captcha_param
    host = P.account_hosts(region)[0]
    response = await _request(
        'POST', P.join(host, C.OAUTH_URL_PATH.format(vendor=name)),
        realm=region, body=body, proxy=proxy, timeout=timeout)
    payload = _json(response)
    if response.status_code >= 400:
        raise _response_error(response, payload, '申请 OAuth 授权页失败')
    root = _check_envelope(payload, '申请 OAuth 授权页失败')
    data = _data(root) or root
    url = _pick(data, 'oauth_url', 'url', 'login_url', 'auth_url', 'verify_url')
    if not url:
        raise PlatformError('AutoClaw 没有返回 OAuth 授权页地址', status=502,
                            code='oauth_bad_response', payload=payload)
    return url


async def oauth_login(realm: object, vendor: object, code: object, *,
                      device_id: object = '', state: object = '',
                      navigate_uri: str = '', proxy: str | None = None,
                      timeout: float = C.ACCOUNT_TIMEOUT) -> dict:
    """粘回来的 `code` / `state` → token 结构。"""
    region = P.normalize_realm(realm)
    name = str(vendor or '').strip().lower()
    if name not in C.OAUTH_VENDORS:
        raise PlatformError(f'未知的 OAuth 提供方：{vendor!r}', status=400,
                            code='invalid_vendor')
    text = str(code or '').strip()
    if not text:
        raise PlatformError('回调地址里没有 code', status=400,
                            code='missing_code')
    host = P.account_hosts(region)[0]
    response = await _request(
        'POST', P.join(host, C.OAUTH_LOGIN_PATH.format(vendor=name)),
        realm=region, body={
            'source_id': 'autoclaw',
            'device_id': str(device_id or '').strip(),
            'code': text,
            'state': str(state or '').strip(),
            'navigate_uri': str(navigate_uri or ''),
        }, proxy=proxy, timeout=timeout)
    payload = _json(response)
    if response.status_code >= 400:
        raise _response_error(response, payload, 'OAuth 登录失败')
    root = _check_envelope(payload, 'OAuth 登录失败')
    out = _token_payload(root)
    out['device_id'] = out.get('device_id') or str(device_id or '').strip()
    return out
