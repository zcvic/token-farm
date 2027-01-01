"""小浣熊上游协议层（JWT 刷新 / 目录 / 对话 / 积分）。

边界与其它平台一致：本模块只做「协议翻译」，不含选号、冷却、会话粘性；
那些策略在 `adapter.py`。

关键事实（见 `docs/reference/raccoon-ref.txt`）：

  · refresh token **单次使用**：刷新会同时换发 access 与 refresh，调用方必须
    先落盘再使用；
  · 未知模型上游会**静默回落默认模型**并返回 200，因此模型校验必须本地做；
  · 对话是标准 OpenAI Chat Completions：流式真增量 SSE、末尾 `data: [DONE]`，
    思考在 `choices[].delta.reasoning_content`；
  · `reasoning_effort` 只做半套校验（垃圾值也可能 200），默认不往下传；
  · 积分是「每请求扣 1 分」而不是按 token 计费；
  · 每日积分：1.2.x 走登录发放 / setting_info 懒发放，1.3.0 另有
    `points/v2/daily-claim` 显式领取（需要前端阿里云滑块验证码）；
  · 1.3.6 新增 IAM 登录态：`iam/confirm`（200901 自动确认后重试一次）、
    IAM access 不可 refresh；桌面端另有 `sessions/{id}/points-consumed` 与
    `runtime/hb` 心跳（均见 `docs/reference/raccoon-ref.txt`）。
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import os
import platform
import re
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, AsyncIterator
from urllib.parse import quote, urlencode

import httpx

from ... import config
from ..base import PlatformError
from ..toolschema import sanitize_tools
from . import constants as C

__all__ = [
    'refresh', 'probe', 'parse_catalog', 'fetch_catalog',
    'chat_body', 'chat', 'open_chat', 'iter_chunks', 'synthesize_stream',
    'sse_to_completion', 'balance', 'entitlement', 'parse_bills',
    'bills_page', 'bills',
    'claim_daily_grant', 'setting_info', 'daily_claim_state',
    'daily_claim_prepare', 'daily_claim',
    'daily_reward', 'daily_grants', 'daily_grant_on',
    'reward_day', 'streak_days', 'expire_packs', 'bill_is_today',
    'bill_grant_time', 'bill_biz_type', 'bill_created_at',
    'session_info', 'session_needs_relogin', 'session_points',
    'iam_confirm', 'runtime_id', 'runtime_heartbeat', 'classify',
    'beijing_date', 'is_risk_control', 'is_stream_unavailable',
    'is_model_rate_limited',
]

_BEIJING = timezone(timedelta(hours=8))

# 调试抓包（可选）：设置 `WB_RACCOON_DUMP_DIR` 后，把上游**请求 / 响应**落到
# 该目录，便于和桌面客户端对照签到与积分口径。默认关闭。
#
# 请求落盘分两份：`request-*.json` 只写「方法、URL、请求体」；另有
# `headers-*.json` 写**脱敏后的请求头**（Authorization 抹掉），用于和官方
# 抓包逐头 diff 指纹。`codearts/client.py` 同款开关。任何凭据都不落盘。
DUMP_MAX_BYTES = 4 * 1024 * 1024
# 与 dev/raccoon_capture.py 对齐：这些头值属于凭据，脱敏后再落盘。
DUMP_SECRET_HEADERS = frozenset({'authorization', 'cookie', 'set-cookie'})


def _dump_dir() -> str:
    root = str(os.environ.get('WB_RACCOON_DUMP_DIR') or '').strip()
    if not root:
        return ''
    try:
        os.makedirs(root, exist_ok=True)
    except OSError:
        return ''
    return root


def _dump_path(kind: str, suffix: str) -> str:
    root = _dump_dir()
    if not root:
        return ''
    stamp = time.strftime('%Y%m%dT%H%M%S')
    return os.path.join(root, f'{kind}-{stamp}-{uuid.uuid4().hex[:6]}.{suffix}')


def _dump_json(kind: str, payload: object) -> None:
    path = _dump_path(kind, 'json')
    if not path:
        return
    try:
        with open(path, 'w', encoding='utf-8', newline='\n') as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
    except (OSError, TypeError, ValueError):
        pass


def _dump_text(kind: str, text: str, suffix: str = 'txt') -> None:
    path = _dump_path(kind, suffix)
    if not path:
        return
    try:
        with open(path, 'w', encoding='utf-8', newline='\n') as fh:
            fh.write(text[:DUMP_MAX_BYTES])
    except OSError:
        pass


def _dump_request(method: str, url: str, body: object,
                  headers: dict[str, str] | None = None) -> None:
    _dump_json('request', {'method': method, 'url': url, 'body': body})
    if headers:
        safe = {
            str(k): ('<redacted>' if str(k).lower() in DUMP_SECRET_HEADERS
                     else str(v))
            for k, v in headers.items()
        }
        _dump_json('headers', {'method': method, 'url': url, 'headers': safe})


def _dump_response(status: int, text: str) -> None:
    try:
        payload = json.loads(text) if text else None
    except ValueError:
        payload = None
    if payload is not None:
        _dump_json('response', {'status': status, 'body': payload})
    else:
        _dump_json('response', {'status': status, 'body': text[:DUMP_MAX_BYTES]})


# ── 通用 ────────────────────────────────────────────────────
def _selected_proxy(proxy: str | None) -> str:
    if proxy is None:
        return config.effective_http_proxy()
    return str(proxy).strip()


def _org_code(account: object) -> str:
    """账号的企业组织码；个人版 / 空值统一成空串（不发送 X-Org-Code）。"""
    if not isinstance(account, dict):
        return ''
    raw = str(account.get('orgCode') or account.get('org_code')
              or account.get('X-Org-Code') or '').strip()
    return '' if raw == 'personal' else raw


def _account_headers(token: str = '') -> dict[str, str]:
    """1.3.6 主进程 `accountRequests` 的最小账户请求头。

    `user_info` / `refresh` / `iam/confirm` 等由 Electron 主进程发，只有
    `Content-Type: application/json` 与可选的 `Authorization`，**没有** UA /
    Accept / X-Org-Code / X-Raccoon-Language（那是渲染器 `fetchWithAuth` 头族）。
    """
    out = {'Content-Type': 'application/json'}
    auth = str(token or '').strip()
    if auth:
        out['Authorization'] = f'Bearer {auth}'
    return out


def _headers(account: dict, token: str, *, desktop: bool = False,
             accept: str = 'application/json') -> dict[str, str]:
    """**渲染器接口**共用的头（目录 / 积分 / 签到 / user_info），不是对话头。

    1.3.6 渲染器 `fetchWithAuth` 的 `createHeaders` 形状：`Content-Type`、
    `Authorization`、浏览器 UA、`X-Client-Platform`、`X-Client-Version`、
    `X-Client-Device-ID` 与 `X-Raccoon-Language`（`headerAdapter` 加的）；
    `X-Org-Code` 只在组织码非空（非个人版）时附带。注意 `createHeaders`
    **没有**主进程诊断头 `X-Client-Name` / `X-Client-Page`。

    `desktop=True` 是渲染器桌面端头（多 `Accept-Language`），桌面端接口
    （每日积分领取 / setting_info / 目录）走它，设备号优先用客户端自己的
    `clientDeviceId`。

    设备号必须与绑定 / 心跳一致，否则上游当「另一台设备」，绑定失效即风控。
    """
    out = {
        'Authorization': f'Bearer {token}',
        'Content-Type': 'application/json',
        'Accept': accept,
        'User-Agent': C.USER_AGENT,
        'X-Raccoon-Language': C.RACCOON_LANGUAGE,
    }
    org = _org_code(account)
    if org:
        out['X-Org-Code'] = org
    if desktop:
        from . import store  # noqa: PLC0415 —— 只读设备号派生
        out.update({
            'Accept-Language': 'zh-CN,zh;q=0.9',
            'X-Client-Platform': C.CLIENT_PLATFORM,
            'X-Client-Version': C.CLIENT_VERSION,
            'X-Client-Device-ID': store.device_id_for(account),
        })
    return out


def _json(response: httpx.Response) -> object:
    text = response.text
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _code_of(payload: object) -> int | None:
    """取业务码：顶层 `code`，其次是 `error.code`。

    上游真实的账号级风控响应把码嵌在 `error` 里，顶层的 `code` 是字符串
    `"soft_rate"`（如 `{"error":{"code":200108,...},"code":"soft_rate"}`）。
    只读顶层会把它当成普通 429，按几十秒冷却反复重试，反而加深封禁。
    """
    if not isinstance(payload, dict):
        return None
    candidates = [payload.get('code')]
    error = payload.get('error')
    if isinstance(error, dict):
        candidates.append(error.get('code'))
    for raw in candidates:
        if raw in (None, ''):
            continue
        try:
            return int(raw)
        except (TypeError, ValueError):
            continue
    return None


def _message_of(payload: object) -> str:
    if not isinstance(payload, dict):
        return ''
    error = payload.get('error')
    if isinstance(error, dict):
        for key in ('message', 'msg', 'detail'):
            if error.get(key):
                return str(error[key])
    if isinstance(error, str) and error.strip():
        return error
    for key in ('message', 'msg', 'details', 'detail'):
        if payload.get(key):
            return str(payload[key])
    return ''


def _retry_after(response: httpx.Response) -> int | None:
    raw = response.headers.get('retry-after')
    if not raw:
        return None
    try:
        return max(0, int(float(raw)))
    except (TypeError, ValueError):
        return None


def _apply_retry_after(error: PlatformError,
                       response: httpx.Response) -> None:
    """上游显式给的 `Retry-After` 优先于本地默认冷却。

    唯一例外是账号级风控（200108 / 200109）：它的 12h/3h 是实测下界，
    不能被一个几十秒的头缩短。
    """
    if error.status != 429:
        return
    seconds = _retry_after(response)
    if not seconds:
        return
    if is_risk_control(error):
        if error.retry_after and error.retry_after >= seconds:
            return
    error.retry_after = seconds


def _rate_limit_kind(payload: object) -> str:
    """响应是否点名「模型级限流」（`user_model_rate_limited`）。

    业务码可能出现在 `code` / `type` / `message` 里，而且可能**是字符串**
    （`_code_of` 只认整数，读不到字符串码）。这里对三者做子串匹配，命中返回
    命中的那个标记，否则空串。**不含** `soft_rate`：那是账号级风控的顶层码
    （见 `_code_of`），宽匹配会把 200108 误判成模型限流。
    """
    if not isinstance(payload, dict):
        return ''
    parts: list[str] = []
    for holder in (payload, payload.get('error')):
        if not isinstance(holder, dict):
            continue
        for key in ('code', 'type', 'message', 'msg', 'detail'):
            value = holder.get(key)
            if isinstance(value, str) and value.strip():
                parts.append(value)
    text = ' '.join(parts).lower()
    for hint in C.MODEL_RATE_LIMIT_HINTS:
        if hint in text:
            return hint
    return ''


def _is_identity_failure(text: str, status: int | None = None) -> bool:
    """身份/凭证失效判定（COD-312）。

    英文强标记语义明确，直接命中；中文文案（登录态已失效 / 凭证已失效 /
    请重新登录）过宽，只有叠加鉴权失败上下文（HTTP 401/403）才算 DEAD。
    流内信封（HTTP 200 / status=None）无法证明来自鉴权路径，中文文案一律
    不判 DEAD，交给常规失败统计与冷却。
    """
    if any(marker.lower() in text for marker in C.IDENTITY_MARKERS):
        return True
    return status in (401, 403) and any(p in text for p in C.IDENTITY_PHRASES)


def classify(status: int, payload: object,
             fallback: str = '小浣熊上游返回错误') -> PlatformError | None:
    """上游失败 → 带 HTTP 语义的 `PlatformError`；成功返回 None。

    只有明确的鉴权失败才报 401（否则账号会被误标失效并从池里摘掉）；
    账号级风控 200108 / 200109 映射成 429 并按实测时长给足冷却（换模型、
    重试都没用）；模型级限流 `user_model_rate_limited` 同样按 429 处理，但
    冷却取账号×模型频率窗口的中位数（25 分钟），而不是普通 429 的几十秒——
    按几十秒冻会解冻即再撞窗口，表现就是账号「频繁进入冷却」；200114
    保留 403 语义但给独立错误码 `model_access_denied`（账号没有模型服务
    权限，换号可能解决、重登/冷却无效）；其余 4xx 按参数错误。
    """
    code = _code_of(payload)
    message = _message_of(payload) or fallback
    try:
        text = json.dumps(payload, ensure_ascii=False).lower()
    except (TypeError, ValueError):
        text = str(payload).lower()
    if code in C.SESSION_DEAD_CODES:
        return PlatformError(message, status=401, code='login_expired',
                             payload=payload)
    if code in C.AUTH_CODES or status == 401:
        return PlatformError(message, status=401, code='auth_expired',
                             payload=payload)
    if code in C.LOGIN_EXPIRED_CODES:
        return PlatformError(message, status=401, code='login_expired',
                             payload=payload)
    # 模型服务无权限（1.3.9 真机实测：HTTP 403 + `error.code=200114`「当前请求
    # 无权访问模型服务」）：账号没有小浣熊模型服务权限，不是登录失效（同 token
    # 读余额 / 用户信息仍然 200），也不是 200108/200109 账号风控（无 Retry-After、
    # 文案不涉异常调用），更不是限流。保留 403 语义 + 独立错误码，交给适配器换号；
    # 不要落到 401（会把账号误摘出号池），也不要当 429 去冷却。
    if code in C.MODEL_ACCESS_DENIED_CODES:
        return PlatformError(
            f'{message}（该账号没有小浣熊模型服务权限，'
            '请换一个已开通模型服务的账号）',
            status=403, code='model_access_denied', payload=payload)
    # 1.3.6 IAM 业务错误（200901~200905）：主进程 accountRequests 归为
    # `service` 业务错误，渲染器 200901 会走 IAM confirm；**不是**登录失效，
    # 不能标 401（否则账号会被误标失效摘出号池）。保留 payload 给调用方判断。
    if code in C.IAM_BUSINESS_CODES:
        return PlatformError(message, status=502, code='service_error',
                             payload=payload)
    if code in C.RISK_CONTROL_CODES:
        seconds = (C.RISK_CONTROL_COOLDOWN_UNOFFICIAL
                   if code == 200109 else C.RISK_CONTROL_COOLDOWN)
        return PlatformError(message, status=429, code='rate_limited',
                             retry_after=seconds, payload=payload)
    error_envelope = status < 400 and _choices_of(payload) is None
    if (status in (401, 403) or error_envelope) \
            and _is_identity_failure(text, status):
        return PlatformError(message, status=401, code='login_expired',
                             payload=payload)
    # 额度/积分耗尽的业务码：与 402 同归积分不足（等次日恢复，不硬禁用）。
    if status == 402 or code in C.CREDIT_CODES:
        return PlatformError(message, status=402, code='insufficient_credits',
                             payload=payload)
    # 模型级限流：必须在「普通 429」之前判定，否则只会拿到几十秒冷却。
    # `is_risk_control` 不认它（风控是账号封禁语义），两条分支互不影响。
    if status == 429 and _rate_limit_kind(payload):
        return PlatformError(message, status=429, code='model_rate_limited',
                             retry_after=C.MODEL_RATE_LIMIT_COOLDOWN,
                             payload=payload)
    if status == 429:
        return PlatformError(message, status=429, code='rate_limited',
                             payload=payload)
    if status == 403:
        return PlatformError(message, status=403, code='forbidden',
                             payload=payload)
    if status >= 500:
        return PlatformError(message, status=502, code='upstream_error',
                             payload=payload)
    if status >= 400 or code not in (None, 0):
        return PlatformError(message, status=400, code='bad_request',
                             payload=payload)
    # HTTP 200 也可能是 LiteLLM 风格错误信封（没有顶层 code，只有 error）：
    # 不当成成功继续找 choices，否则只会报一句指不到上游原因的「缺少 choices」。
    # 带非空 choices 的响应优先当成功，避免正常回复里的错误字段被误判。
    if isinstance(payload, dict) and _choices_of(payload) is None \
            and payload.get('error') not in (None, '', {}, []):
        return PlatformError(message, status=502, code='upstream_error',
                             payload=payload)
    return None


def _network_error(exc: Exception) -> PlatformError:
    return PlatformError(f'连接小浣熊失败：{exc}', status=502,
                         code='network_error')


async def _request(method: str, url: str, *, token: str = '',
                   body: object = None, headers: dict[str, str] | None = None,
                   proxy: str | None = None, timeout: float,
                   stream: bool = False) -> httpx.Response:
    dump = bool(_dump_dir())
    if dump:
        _dump_request(method, url, body, headers)
    if stream:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=_selected_proxy(proxy), lane='raccoon') as client:
            request = client.build_request(method, url, headers=headers,
                                           content=(json.dumps(
                                               body, ensure_ascii=False
                                           ).encode('utf-8') if body is not None
                                               else None))
            return await client.send(request, stream=True)
    async with config.http_client(
            httpx.Timeout(timeout, connect=10),
            proxy=_selected_proxy(proxy), lane='raccoon') as client:
        response = await client.request(method, url, headers=headers,
                                        content=(json.dumps(
                                            body, ensure_ascii=False
                                        ).encode('utf-8') if body is not None
                                            else None))
    if dump:
        _dump_response(response.status_code, response.text)
    return response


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


# ── 鉴权 ────────────────────────────────────────────────────
async def refresh(refresh_token: str, *, access_token: str = '',
                  proxy: str | None = None,
                  timeout: float = C.REFRESH_TIMEOUT) -> dict:
    """`POST /api/web/auth/v1/refresh` → 一对新 token。

    1.3.6 的渲染器 `refreshTokenRequest` 与主进程 `accountRequests.refresh`
    都在请求头带 `Authorization: Bearer <当前 access>`（定时任务
    `scheduleAuth` 不带）。请求体只有 `{"refresh_token": ...}`，参数名写错会
    回 100002。IAM access（`iss` 以 `/iam` 结尾）**不可刷新**：直接按
    登录失效返回，不打上游。成功时上游可能不返回新的 refresh（此时沿用旧值）。
    """
    key = str(refresh_token or '').strip()
    if not key:
        raise PlatformError('缺少 refresh token', status=401,
                            code='login_expired')
    from . import store  # noqa: PLC0415 —— 复用 JWT 解析 / IAM 识别
    access = str(access_token or '').strip()
    if access and store.is_iam_token(access):
        raise PlatformError('小浣熊 IAM 登录态不支持刷新，请重新登录',
                            status=401, code='login_expired')
    headers = {
        'Content-Type': 'application/json',
        'Accept': 'application/json',
        'User-Agent': C.USER_AGENT,
    }
    if access:
        headers['Authorization'] = f'Bearer {access}'
    try:
        response = await _request(
            'POST', C.AUTH_BASE + C.REFRESH_PATH,
            body={'refresh_token': key},
            headers=headers, proxy=proxy, timeout=timeout)
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc
    payload = _json(response)
    error = classify(response.status_code, payload, '刷新小浣熊 token 失败')
    if error is not None:
        raise error
    body = payload if isinstance(payload, dict) else {}
    data = body.get('data') if isinstance(body.get('data'), dict) else body
    access_new = str(data.get('access_token') or data.get('accessToken')
                     or '').strip()
    new_refresh = str(data.get('refresh_token') or data.get('refreshToken')
                      or '').strip()
    if not access_new:
        raise PlatformError('小浣熊刷新响应里没有 access_token', status=502,
                            code='oauth_bad_response', payload=payload)
    access_exp = store.jwt_exp(access_new) or (
        time.time() + C.ACCESS_TTL_SECONDS)
    refresh_exp = (store.jwt_exp(new_refresh) if new_refresh else 0) \
        or (time.time() + C.REFRESH_TTL_SECONDS)
    return {
        'access_token': access_new,
        'refresh_token': new_refresh,
        'expires_at': access_exp,
        'refresh_expires_at': refresh_exp,
    }


async def probe(token: str, *, proxy: str | None = None,
                timeout: float = C.CATALOG_TIMEOUT) -> dict:
    """用目录接口探活：返回 `{state, models, message}`。"""
    try:
        models = await fetch_catalog(token, proxy=proxy, timeout=timeout)
    except PlatformError as exc:
        return {'state': 'invalid' if exc.status == 401 else 'unknown',
                'models': 0, 'message': exc.message}
    return {'state': 'ok', 'models': len(models), 'message': ''}


async def iam_confirm(token: str, body: dict | None = None, *,
                      account: dict | None = None,
                      proxy: str | None = None,
                      timeout: float = C.IAM_CONFIRM_TIMEOUT) -> dict:
    """`POST /api/web/auth/v1/iam/confirm`（1.3.6 IAM 会话确认）。

    主进程 `accountRequests.confirmIam` 只在 IAM access 有效、且业务码为
    200901 时调用，body 为 `{}`；渲染器 `confirmRequired` 传本地归因 JSON，
    并额外带 `X-Client-Platform` / `X-Client-Version` / `X-Client-Device-ID`。
    成功要求 HTTP ok 且 `code === 0`。
    """
    auth = str(token or '').strip()
    if not auth:
        raise PlatformError('缺少 access token', status=401,
                            code='login_expired')
    payload_body = dict(body) if isinstance(body, dict) else {}
    headers = _account_headers(auth)
    if account is not None:
        from . import store  # noqa: PLC0415 —— 只读设备号派生
        headers.update({
            'X-Client-Platform': C.CLIENT_PLATFORM,
            'X-Client-Version': C.CLIENT_VERSION,
            'X-Client-Device-ID': store.device_id_for(account),
        })
    try:
        response = await _request(
            'POST', C.AUTH_BASE + C.IAM_CONFIRM_PATH,
            token=auth, body=payload_body, headers=headers,
            proxy=proxy, timeout=timeout)
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc
    payload = _json(response)
    error = classify(response.status_code, payload, '确认小浣熊 IAM 会话失败')
    if error is not None:
        raise error
    code = payload.get('code') if isinstance(payload, dict) else None
    if not (200 <= response.status_code < 300) \
            or isinstance(code, bool) or code != 0:
        raise PlatformError(
            _message_of(payload) or '确认小浣熊 IAM 会话失败',
            status=502, code='iam_confirm_failed', payload=payload)
    data = payload.get('data') if isinstance(payload, dict) else None
    return data if isinstance(data, dict) else {}


async def session_info(token: str, *, proxy: str | None = None,
                       timeout: float = C.BALANCE_TIMEOUT,
                       account: dict | None = None) -> dict:
    """`GET /api/web/auth/v1/user_info` → 会话状态（只读、幂等）。

    每日积分只在**当天第一次网页登录**时补发，所以「今天没到账」有两种截然
    不同的原因：① 上游还没发（等一等就好）；② 这个会话已经不被上游信任，
    再点多少次签到都不会发——用户必须去网页重新登录。

    只有这个接口会说会话是否可信（`data.trusted_device`），别的接口都读不到。
    读不到就当「不知道」，不据此下结论。

    1.3.6：主进程 `accountRequests` 用最小账户头发 `user_info`；若业务码
    `200901` 且当前是有效 IAM token，自动 `iam/confirm`（body `{}`）后重试
    一次（要求 token 未变化）。
    """
    auth = str(token or '').strip()

    async def once() -> tuple[httpx.Response, object]:
        try:
            response = await _request(
                'GET', C.AUTH_BASE + C.USER_INFO_PATH, token=auth,
                headers=_account_headers(auth), proxy=proxy, timeout=timeout)
        except httpx.HTTPError as exc:
            raise _network_error(exc) from exc
        return response, _json(response)

    response, payload = await once()
    if _code_of(payload) == C.IAM_CONFIRM_REQUIRED_CODE and auth:
        from . import store  # noqa: PLC0415 —— 复用 IAM 识别
        if store.is_iam_token(auth):
            if not store.iam_token_is_valid(auth):
                raise PlatformError('小浣熊 IAM 登录态无效，请重新登录',
                                    status=401, code='login_expired',
                                    payload=payload)
            await iam_confirm(auth, {}, account=account, proxy=proxy,
                              timeout=min(timeout, C.IAM_CONFIRM_TIMEOUT))
            response, payload = await once()
    reason = str(response.headers.get(C.SESSION_REASON_HEADER)
                 or '').strip().lower()
    error = classify(response.status_code, payload, '查询小浣熊会话状态失败')
    if error is not None:
        if response.status_code == 401 and reason in C.SESSION_END_REASONS:
            # 1.3.8 `accountRequests`：401 的 user_info 用响应头给出会话结束原因
            # （replaced=被其它设备顶掉；expired=会话过期），比正文更好定位。
            hint = '会话已在其它设备登录' if reason == 'replaced' else '登录会话已过期'
            raise PlatformError(
                f'{hint}，请在网页端重新登录后重新导入凭据（{reason}）',
                status=401, code='login_expired', payload=payload)
        raise error
    body = payload if isinstance(payload, dict) else {}
    data = body.get('data') if isinstance(body.get('data'), dict) else body
    return data if isinstance(data, dict) else {}


async def session_points(session_id: object, token: str, *,
                         runtime_environment: str = '',
                         enterprise_local: bool = False,
                         account: dict | None = None,
                         org_code: str = '',
                         proxy: str | None = None,
                         timeout: float = C.BALANCE_TIMEOUT) -> int | float | None:
    """`GET /api/web/desktop/v1/sessions/{id}/points-consumed`（1.3.6）。

    对齐 `hostedModels.sessionPoints`：
      · 企业本地版直接返回 `None`（不发请求）；
      · 只有 `runtime_environment == 'cloud'` 时追加
        `?runtime_environment=cloud`；
      · 请求头只有 `Authorization` 与条件 `X-Org-Code`；
      · 非 2xx 或业务 `code !== 0` 都按「会话积分暂不可用」抛错；
      · `data.total_points_consumed` 必须是有限非负数字，否则返回 `None`。
    """
    if enterprise_local:
        return None
    sid = quote(str(session_id if session_id is not None else ''), safe='')
    url = f'{C.DESKTOP_BASE}{C.SESSION_POINTS_PATH}/{sid}/points-consumed'
    if runtime_environment == 'cloud':
        url += '?runtime_environment=cloud'
    headers = {'Authorization': f'Bearer {token}'}
    org = _org_code(account) if account is not None else ''
    if not org:
        raw_org = str(org_code or '').strip()
        org = '' if raw_org == 'personal' else raw_org
    if org:
        headers['X-Org-Code'] = org
    try:
        response = await _request(
            'GET', url, token=token, headers=headers,
            proxy=proxy, timeout=timeout)
    except httpx.HTTPError as exc:
        raise PlatformError('会话积分暂不可用', status=502,
                            code='network_error') from exc
    payload = _json(response)
    code = payload.get('code') if isinstance(payload, dict) else None
    if not (200 <= response.status_code < 300):
        raise PlatformError('会话积分暂不可用', status=502,
                            code='session_points_unavailable',
                            payload=payload)
    if isinstance(payload, dict) and 'code' in payload and not (
            isinstance(code, (int, float)) and not isinstance(code, bool)
            and code == 0):
        raise PlatformError('会话积分暂不可用', status=502,
                            code='session_points_unavailable',
                            payload=payload)
    data = payload.get('data') if isinstance(payload, dict) else None
    total = data.get('total_points_consumed') \
        if isinstance(data, dict) else None
    number = _nonneg_num(total)
    if number is None:
        return None
    return int(number) if float(number).is_integer() else number


def runtime_id(value: object, now_ms: int | float | None = None) -> str:
    """1.3.6 `runtimeHeartbeat.runtimeId(uuid, nowMs)`。

    HMAC-SHA256(key = `uuid.toLowerCase()`, message = `floor(nowMs/300000)`),
    取 digest 前 16 字节，按 v4 形状改写第 6 / 8 字节，输出小写 8-4-4-4-12。
    """
    ms = time.time() * 1000 if now_ms is None else now_ms
    window = math.floor(float(ms) / C.RUNTIME_ID_WINDOW_MS)
    key = str(value if value is not None else '').lower().encode('utf-8')
    digest = hmac.new(key, str(window).encode('utf-8'),
                      hashlib.sha256).digest()[:16]
    raw = bytearray(digest)
    raw[6] = (raw[6] & 0x0F) | 0x80
    raw[8] = (raw[8] & 0x3F) | 0x80
    text = bytes(raw).hex()
    return (f'{text[0:8]}-{text[8:12]}-{text[12:16]}-'
            f'{text[16:20]}-{text[20:32]}')


async def runtime_heartbeat(account: dict, token: str, *,
                            uuid_value: str = '',
                            device_id: str = '',
                            os_version: str = '',
                            proxy: str | None = None,
                            timeout: float = C.RUNTIME_HEARTBEAT_TIMEOUT) -> bool:
    """1.3.6 `runtimeHeartbeat.js` 的 `GET /api/web/desktop/v1/runtime/hb`。

    best-effort：不刷新凭证、不重试；期望 HTTP 204，其它响应仅算失败。
    头族来自主进程 `getClientRequestInfo()`：`X-Client-Name=raccoon-work`、
    `X-Client-Version=1.3.6`（原始无 `v`）、`X-Client-Platform=desktop-windows`、
    `X-Client-Channel=official`；`X-Org-Code` 仅在 org 非空且非 `personal` 时
    附带；有设备身份才带 `X-Client-Device-Id` / `X-Client-OS-Version`；有
    runtime uuid 才带 `X-Raccoon-Runtime-Id`。

    只跑手动 / 测试用途，不在适配器里注册周期性调度器。
    """
    auth = str(token or '').strip()
    if not auth:
        return False
    headers: dict[str, str] = {
        'Authorization': f'Bearer {auth}',
        'X-Client-Name': C.CLIENT_DIAGNOSTIC_NAME,
        'X-Client-Version': C.CLIENT_VERSION_RAW,
        'X-Client-Platform': C.CLIENT_PLATFORM,
        'X-Client-Channel': C.CLIENT_CHANNEL,
    }
    org = _org_code(account)
    if org:
        headers['X-Org-Code'] = org
    device = str(device_id or '').strip()
    if device:
        headers['X-Client-Device-Id'] = device
        version_os = str(os_version or '').strip()
        if version_os:
            headers['X-Client-OS-Version'] = version_os
    runtime_uuid = str(uuid_value or '').strip()
    if runtime_uuid:
        headers['X-Raccoon-Runtime-Id'] = runtime_id(runtime_uuid)
    try:
        response = await _request(
            'GET', C.DESKTOP_BASE + C.RUNTIME_HEARTBEAT_PATH,
            headers=headers, proxy=proxy, timeout=timeout)
    except (httpx.HTTPError, OSError, ValueError):
        return False
    return response.status_code == 204


def session_needs_relogin(info: object) -> str:
    """会话是否需要重新登录 → 可操作的原因（不需要时返回空串）。

    上游把两种「设备对不上」分得很清楚，不能合并判定：

    * `device_bind_state=suspicious` / `needs_relogin=true` —— 会话绑在**另一台**
      设备上，本地再点多少次都不会发分，只能去网页重新登录后重新导入；
    * `device_bind_state=unbound` / `needs_bind=true` —— 只差一次绑定，绑定后
      就会恢复，不该让用户重登。

    字段缺失时不猜：读不到就返回空串，让签到按「上游还没发」处理。
    """
    if not isinstance(info, dict):
        return ''
    device = info.get('trusted_device')
    if not isinstance(device, dict):
        return ''
    state = str(device.get('device_bind_state') or '').strip()
    needs = False
    if device.get('needs_relogin') is True or state == 'suspicious':
        needs = True
    elif state == 'unbound' or device.get('needs_bind') is True:
        needs = False
    else:
        needs = device.get('trusted') is False
    if not needs:
        return ''
    detail = '、'.join(str(part) for part in (state, device.get('reason'))
                       if part)
    suffix = f'（上游 {detail}）' if detail else ''
    return '会话已不被上游信任，需在网页端重新登录后重新导入凭据' + suffix


# ── 模型目录 ────────────────────────────────────────────────
def _num(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def _finite(value: object) -> float | None:
    """上游 `Number.isFinite`：只认有限数字（不认字符串 / 布尔 / NaN / Inf）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if number != number or number in (float('inf'), float('-inf')):
        return None
    return number


def _nonneg_num(value: object) -> float | None:
    """上游目录展示字段的 `number()`：有限数字且 >= 0。"""
    number = _finite(value)
    if number is None or number < 0:
        return None
    return number


def _positive_int(value: object) -> int | None:
    """上游 `asPositiveInteger`：正整数（安全整数范围）才认，字符串不算。"""
    number = _finite(value)
    if number is None or number <= 0 or number > 9007199254740991:
        return None
    if int(number) != number:
        return None
    return int(number)


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ''


def _int(value: object) -> int:
    number = _num(value)
    return int(number) if number is not None else 0


def _truncate(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[:limit]


_TAGS_CONTROL = re.compile('[\u0000-\u001f\u007f]')


def _tags_of(raw: dict) -> list[str]:
    """对齐 1.3.3 `normalizeModelTags`：只收字符串、trim + 小写、去重、
    `image` / `image-understanding` 归一成 `vision`，丢弃空 / 超 64 / 控制符，
    上限 32 个。"""
    tags = raw.get('tags')
    if not isinstance(tags, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in tags:
        if not isinstance(item, str):
            continue
        tag = item.strip().lower()
        if not tag or len(tag) > 64 or _TAGS_CONTROL.search(tag):
            continue
        if tag in ('image', 'image-understanding'):
            tag = 'vision'
        if tag in seen:
            continue
        seen.add(tag)
        out.append(tag)
        if len(out) >= 32:
            break
    return out


def _discounts_of(raw: dict) -> list[dict]:
    """`billing_discounts[]`（1.3.3 `hostedModelPresentation` 同口径）。

    每项要有非空 `name` 与非负有限数字 `multiplier`，否则丢弃；
    `active` 只认严格 `true`，时间字段只认字符串并 trim。
    """
    discounts = raw.get('billing_discounts')
    if not isinstance(discounts, list):
        return []
    out: list[dict] = []
    for item in discounts:
        if not isinstance(item, dict):
            continue
        name = _text(item.get('name'))
        multiplier = _nonneg_num(item.get('multiplier'))
        if not name or multiplier is None:
            continue
        out.append({
            'name': name,
            'multiplier': multiplier,
            'active': item.get('active') is True,
            'daily_start': _text(item.get('daily_start')),
            'daily_end': _text(item.get('daily_end')),
            'start_at': _text(item.get('start_at')),
            'end_at': _text(item.get('end_at')),
        })
    return out


def _thinking_of(raw: dict) -> dict:
    """归一 `params.raccoon_thinking`（1.3.6 `normalizeRaccoonThinking` 口径）。

    1.3.6 权威输出含 `managed / supported / can_disable / display_levels
    [{value,label}]`（仅 managed 时带 `default_level`），且要求每档带非空
    `label`、档位严格递增、首档 `level_1`、多档末档 `level_5`。本仓离线兜底
    快照（1.3.2 真机目录）的档位只有 `value`，所以这里保留宽容兜底：
    `label` 缺失时回退成 `value`，同时继续输出 `levels: [value]` 供现有
    内部调用方（`reasoning_efforts`）使用。其余校验（managed 类型、档位集合、
    严格递增、首末档、default_level 精确匹配、!managed / !supported 分支）
    与 1.3.6 一致，不合法整段丢弃。
    """
    params = raw.get('params') if isinstance(raw.get('params'), dict) else {}
    config_value = params.get('raccoon_thinking') \
        if isinstance(params.get('raccoon_thinking'), dict) else \
        raw.get('raccoon_thinking')
    if not isinstance(config_value, dict):
        return {}
    managed = config_value['managed'] if 'managed' in config_value else True
    supported = config_value.get('supported')
    can_disable = config_value.get('can_disable')
    if not isinstance(managed, bool) or not isinstance(supported, bool) \
            or not isinstance(can_disable, bool):
        return {}
    levels_raw = config_value.get('display_levels')
    if not isinstance(levels_raw, list):
        return {}
    if not managed:
        if supported or can_disable or levels_raw \
                or 'default_level' in config_value:
            return {}
        return {
            'managed': False,
            'supported': False,
            'can_disable': False,
            'display_levels': [],
            'levels': [],
        }
    if not supported:
        if not can_disable or levels_raw \
                or config_value.get('default_level') != 'off':
            return {}
        return {
            'managed': True,
            'supported': False,
            'can_disable': True,
            'display_levels': [],
            'levels': [],
            'default_level': 'off',
        }
    order = ('off', 'level_1', 'level_2', 'level_3', 'level_4', 'level_5')
    display: list[dict] = []
    values: list[str] = []
    previous = 0
    for item in levels_raw:
        if isinstance(item, dict):
            value = item.get('value')
            if not isinstance(value, str) or value not in order \
                    or value == 'off':
                return {}
            if 'label' not in item:
                # 1.3.2 兼容：旧目录 / 兜底快照的档位只有 `value`。
                label = value
            else:
                label = item.get('label')
                if not isinstance(label, str) or not label.strip():
                    return {}
                label = label.strip()
        elif isinstance(item, str) and item.strip():
            # 1.3.2 兼容：旧缓存里数组项可能直接是字符串。
            value = item.strip()
            if value not in order or value == 'off':
                return {}
            label = value
        else:
            return {}
        index = order.index(value)
        if index <= previous:
            return {}
        previous = index
        display.append({'value': value, 'label': label})
        values.append(value)
    if not values or values[0] != 'level_1' \
            or (len(values) > 1 and values[-1] != 'level_5'):
        return {}
    expected_default = 'off' if can_disable else 'level_1'
    if config_value.get('default_level') != expected_default:
        return {}
    return {
        'managed': True,
        'supported': True,
        'can_disable': can_disable,
        'display_levels': display,
        # 兼容内部老字段：只保留 value 列表。
        'levels': values,
        'default_level': expected_default,
    }


def _reasoning_efforts_of(raw: dict) -> list[str] | None:
    """1.3.8 `normalizeReasoningEfforts(model.reasoning_efforts, reasoningEfforts)`。

    只认 `model.reasoning_efforts` 是数组；按托管模型词表
    `C.REASONING_EFFORTS`（fast / medium / high / xhigh / max，不含 `low`）
    的顺序过滤、天然去重；显式声明但一个都没匹配上时回落 `['fast']`
    （与上游「显式但不可用的声明不能放开全部档位」同口径）。字段缺失或
    不是数组返回 None（内部不输出该能力）。
    """
    if not isinstance(raw, dict) or 'reasoning_efforts' not in raw:
        return None
    value = raw.get('reasoning_efforts')
    if not isinstance(value, list):
        return None
    supported = [effort for effort in C.REASONING_EFFORTS
                 if effort in value]
    return supported or list(C.REASONING_EFFORTS_FALLBACK)


def _tier_pricing_of(raw: dict, key: str, tier: str) -> dict | None:
    """1.3.7 `hostedModelPresentation.pricing`：按会员档位拆的倍率块。

    仅当 `membership_tier === tier` 时输出；数字只认非负有限值，状态只认
    `normal / discount / limited_free`，说明文本 trim。缺字段返回 None
    （不输出空壳，和官方 `...(raw?.upgrade_pricing ? {...} : {})` 同口径）。
    """
    value = raw.get(key)
    if not isinstance(value, dict) or value.get('membership_tier') != tier:
        return None
    status_raw = value.get('billing_status')
    return {
        'membership_tier': tier,
        'billing_multiplier': _nonneg_num(value.get('billing_multiplier')),
        'billing_effective_multiplier': _nonneg_num(
            value.get('billing_effective_multiplier')),
        'billing_status': status_raw if status_raw in (
            'normal', 'discount', 'limited_free') else '',
        'billing_status_note': _text(value.get('billing_status_note')),
    }


def _modalities_of(model_id: str, tags: list[str]) -> list[str]:
    """文本之外是否是图片输入。

    目录的 `vision` 标签**不可靠**（两个方向都实测错过）；已实测的模型以
    `MEASURED_VISION` 为准，未测过的才回退标签。这里只影响展示与上传入口，
    不影响对话（图片会被上游原样接收）。
    """
    lowered = {tag.lower() for tag in tags}
    if model_id in C.MEASURED_VISION:
        vision = C.MEASURED_VISION[model_id]
    else:
        vision = bool(lowered & {'vision', 'image', 'image-understanding'})
    return ['text', 'image'] if vision else ['text']


def parse_catalog(payload: object) -> list[dict]:
    """把上游目录归一成内部模型列表（坏条目丢弃）。

    权威口径是安装版 1.3.3 `normalizeLocalAgentRoutingCatalog`：
      · 必须是 `code == 0` 的业务信封，`data.categories[]` 里取**第一条**
        `type == 'chat'` 的分类；没有 chat 分类 / 该分类没有模型时返回空表
        （`fetch_catalog` 会按 502 空目录报错）。其它分类的模型不解析。
      · 模型 id：`model_name` 是字符串则原样用，否则用 `name.trim()`；
        同名首次出现者胜；`raccoon-work` 是应用内建 agent 路由位，跳过。
        `visible=false` 只是客户端列表不展示，**不丢**（`raccoon-*` 仍可调用）。
      · `context_window` 取 `params.context_window ?? context_window`（前者非
        null 就用它），`max_tokens` **只取 `params.max_tokens`**；两者都只认
        正整数。`ability_level` 正整数，缺省 1。
      · 标签按 `normalizeModelTags` 归一；展示名取短名 `description`（截 64），
        `display_description`（整句卖点）存进 `description`；`visible` 缺省
        true（只有严格 false 才隐藏）。
      · `billing_multiplier` / `billing_effective_multiplier` 只认非负有限数字，
        `billing_status` 只认 normal / discount / limited_free；另保留
        `billing_status_note`、`billing_discounts[]`、`points_multiplier`。
      · 1.3.7 起保留按会员档位拆的 `upgrade_pricing`（pro）与 `free_pricing`
        （free），口径见 `_tier_pricing_of`；chat 分类的
        `upgrade_model_previews[]` 只服务客户端升级预览，不进可调用目录。
      · 1.3.8 起保留模型级 `reasoning_efforts`（按 `normalizeReasoningEfforts`
        归一成有序子集，不合法回落 `['fast']`；字段缺失为 None）与展示字段
        `brand_key`（trim 后的字符串）。
    """
    if not isinstance(payload, dict):
        return []
    code = payload.get('code')
    if isinstance(code, bool) or code != 0:
        return []
    data = payload.get('data') if isinstance(payload.get('data'), dict) else {}
    categories = data.get('categories')
    if not isinstance(categories, list):
        return []
    chat: dict | None = None
    for category in categories:
        if isinstance(category, dict) and category.get('type') == 'chat':
            chat = category
            break
    if chat is None:
        return []
    models_raw = chat.get('models')
    if not isinstance(models_raw, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for raw in models_raw:
        if not isinstance(raw, dict):
            continue
        if isinstance(raw.get('model_name'), str):
            model_id = raw.get('model_name')
        elif isinstance(raw.get('name'), str):
            model_id = raw.get('name').strip()
        else:
            model_id = ''
        if not model_id or model_id in seen:
            continue
        # `raccoon-work` 是应用内建 agent 的路由位，不是可调用模型。
        if model_id == 'raccoon-work':
            continue
        seen.add(model_id)
        params = raw.get('params') \
            if isinstance(raw.get('params'), dict) else {}
        description = _text(raw.get('description'))
        display_description = _text(raw.get('display_description'))
        # 真机目录里 `description` 是短名（`Raccoon-Work` / `GLM-5.3`），
        # `display_description` 是整句中文卖点；客户端 UI 前者作标题、
        # 后者作副标题，本仓按同一口径取展示名（旧的「优先长句」会把
        # 表格里的名字挤成一句话）。
        display = _truncate(description or display_description or model_id, 64)
        context = params.get('context_window') \
            if params.get('context_window') is not None \
            else raw.get('context_window')
        context_window = _positive_int(context) or 0
        max_tokens = _positive_int(params.get('max_tokens')) or 0
        tag_list = _tags_of(raw)
        lowered = {tag.lower() for tag in tag_list}
        effective = _nonneg_num(raw.get('billing_effective_multiplier'))
        billing = _nonneg_num(raw.get('billing_multiplier'))
        status_raw = raw.get('billing_status')
        billing_status = status_raw \
            if status_raw in ('normal', 'discount', 'limited_free') else ''
        ability = _positive_int(raw.get('ability_level'))
        if ability is None:
            ability = 1
        thinking = _thinking_of(raw)
        out.append({
            'id': model_id,
            'name': display,
            'description': display_description,
            'context_length': context_window,
            'max_tokens': max_tokens,
            'ability_level': ability,
            'tags': tag_list,
            'visible': raw.get('visible') is not False,
            'reasoning': ('reasoning' in lowered)
            or bool(thinking.get('supported')),
            'modalities': _modalities_of(model_id, tag_list),
            'tool_call': True,
            'billing_multiplier': billing,
            'billing_effective_multiplier': effective,
            'billing_status': billing_status,
            'billing_status_note': _text(raw.get('billing_status_note')),
            'billing_discounts': _discounts_of(raw),
            'points_multiplier': _nonneg_num(raw.get('points_multiplier')),
            # 1.3.7 按会员档位拆分的倍率：付费档 `upgrade_pricing`（pro）与
            # 免费档 `free_pricing`（free），保留给模型列表展示 / 计费参考。
            'upgrade_pricing': _tier_pricing_of(raw, 'upgrade_pricing', 'pro'),
            'free_pricing': _tier_pricing_of(raw, 'free_pricing', 'free'),
            # 1.3.8 模型级能力声明与品牌标识：原样保留供调用方 / 模型列表使用。
            'reasoning_efforts': _reasoning_efforts_of(raw),
            'brand_key': _text(raw.get('brand_key')),
            'free': (effective == 0) if effective is not None
            else bool(raw.get('free')),
            'thinking': thinking,
        })
    return out


async def _request_catalog(token: str, *, proxy: str | None,
                           timeout: float) -> httpx.Response:
    """目录拉取：超时重试一次（等 500ms）；其它网络错误直接报。

    对齐 1.3.7 / 1.3.8 `hostedModels.js`：只有模型目录请求在超时后重试一次
    （整次请求共享一次超时重试），其它接口不重试；目录 URL 固定追加
    `CATALOG_QUERY`（`include_upgrade_model_previews=true`）。
    """
    try:
        return await _request(
            'GET', C.LLM_V2 + C.CATALOG_PATH + C.CATALOG_QUERY,
            token=token, headers=_headers({}, token),
            proxy=proxy, timeout=timeout)
    except httpx.TimeoutException:
        pass
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc
    await asyncio.sleep(C.CATALOG_RETRY_DELAY)
    try:
        return await _request(
            'GET', C.LLM_V2 + C.CATALOG_PATH + C.CATALOG_QUERY,
            token=token, headers=_headers({}, token),
            proxy=proxy, timeout=timeout)
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc


async def fetch_catalog(token: str, *, proxy: str | None = None,
                        timeout: float = C.CATALOG_TIMEOUT) -> list[dict]:
    response = await _request_catalog(
        token, proxy=proxy, timeout=timeout)
    payload = _json(response)
    error = classify(response.status_code, payload, '拉取小浣熊模型目录失败')
    if error is not None:
        raise error
    models = parse_catalog(payload)
    if not models:
        raise PlatformError('小浣熊返回的模型目录为空', status=502,
                            code='empty_catalog', payload=payload)
    return models


# ── 对话 ────────────────────────────────────────────────────
def _choices_of(payload: object) -> list | None:
    """取非空 choices 列表；缺字段、空列表与其它类型都算没有。"""
    if not isinstance(payload, dict):
        return None
    choices = payload.get('choices')
    if isinstance(choices, list) and choices:
        return choices
    return None


def completion_of(payload: object) -> dict | None:
    """从响应信封里取出真正带 choices 的完成对象。

    正常回复就在根上。有的账号 / 网关会再包一层 `data`（偶尔是 JSON
    字符串），直接读根就会误报「缺少 choices」。这里只认非空 choices，避免
    把 `{code:0}` 这类业务信封当成完成响应。命中内层时把外层的 id / model
    等元信息补回去，保持和正常响应同形。
    """
    if isinstance(payload, dict) and _choices_of(payload) is not None:
        return payload
    if not isinstance(payload, dict):
        return None
    for key in ('data', 'result'):
        inner = payload.get(key)
        if isinstance(inner, str):
            text = inner.strip()
            if not text:
                continue
            try:
                inner = json.loads(text)
            except ValueError:
                continue
        if _choices_of(inner) is None or not isinstance(inner, dict):
            continue
        merged = dict(inner)
        for meta in ('id', 'object', 'created', 'model', 'system_fingerprint'):
            if meta not in merged and payload.get(meta) is not None:
                merged[meta] = payload[meta]
        return merged
    return None


def _payload_snippet(payload: object, limit: int = 200) -> str:
    """把响应压成一行短摘要，放进错误信息里方便定位。"""
    if isinstance(payload, str):
        text = payload
    else:
        try:
            text = json.dumps(payload, ensure_ascii=False)
        except (TypeError, ValueError):
            text = str(payload)
    return ' '.join(text.split())[:limit]


#: 模型名分段归一分隔符：下划线 / 点 / 空白统一成连字符（小写在前）。
_MODEL_SEP = re.compile(r'[_.\s]+')


def _is_kimi_k3(model: str) -> bool:
    """`model` 是否 Kimi-K3：按规范化后的独立分段判定（COD-313）。

    先规范化模型名：小写、去掉渠道/厂商前缀（路径 `vendor/model` 与冒号
    `vendor:model` 取末段，小浣熊的 `sn-` 厂商前缀），再把 `_` / `.` / 空白
    统一成连字符。只有规范化后等于 `kimi-k3` 或以 `kimi-k3-` 开头（版本 /
    变体后缀）才算命中——`kimi-k30`、`not-kimi-k3`、`my-kimi-k3-old` 等只含
    子串的名字不会被误判改写采样参数。
    """
    name = str(model or '').strip().lower()
    name = name.rsplit('/', 1)[-1].rsplit(':', 1)[-1]
    if name.startswith('sn-'):
        name = name[len('sn-'):]
    name = _MODEL_SEP.sub('-', name)
    return name == 'kimi-k3' or name.startswith('kimi-k3-')


def _apply_sampling_constraints(payload: dict, model: str) -> None:
    """按模型名改写已知采样参数约束（Kimi-K3 只认 `top_p=0.95`、惩罚项 0）。

    仅当请求体**显式包含**该键且数值不等于期望值时才改写；未提供不新增，
    bool / 非数值不处理，其他模型不动。
    """
    if not _is_kimi_k3(model):
        return
    for key, want in C.KIMI_K3_SAMPLING_CONSTRAINTS.items():
        if key not in payload:
            continue
        value = payload[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if float(value) != float(want):
            payload[key] = want


def chat_body(body: dict) -> dict:
    """整理发往上游的请求体。

    · 剥掉 `reasoning_effort`：上游只做半套校验，垃圾值也可能 200，透传没有
      可预期语义；要控制思考请用 `raccoon_thinking`；
    · `max_tokens` 缺省时补 16k：留太小会得到「只有思考没有正文」；
      客户端只发 OpenAI 新字段 `max_completion_tokens` 时沿用它的预算；
    · Kimi-K3 采样参数约束：显式给出时改写 `top_p=0.95` / 惩罚项 0；
    · `verbose: true` 是官方客户端会带的字段，上游用它回 usage；
    · `tools` / `functions` 的 pattern 先过共用出站清洗：上游会因一条 NUL /
      RE2 编不过的 pattern 把整个 tools 数组拒掉（见 platforms/toolschema.py）。
    """
    payload = dict(body or {})
    payload.pop('reasoning_effort', None)
    if not str(payload.get('model') or '').strip():
        payload['model'] = C.DEFAULT_MODEL
    _apply_sampling_constraints(payload, str(payload.get('model') or ''))
    if not payload.get('max_tokens'):
        payload['max_tokens'] = payload.get('max_completion_tokens') \
            or C.DEFAULT_MAX_TOKENS
    payload.setdefault('verbose', True)
    payload.setdefault('stream', False)
    sanitize_tools(payload)
    return payload


def _host_os_version() -> str:
    """官方 `buildBoxAgentClientInfo` 的 os_version：Electron `getSystemVersion()`，
    无该 API 时退 `os.release()`；Python 侧等价 `platform.version()`。"""
    try:
        return str(platform.version() or '').strip()[:256]
    except Exception:  # noqa: BLE001 —— 极简环境不该因取系统版本失败而断对话
        return ''


def _stainless_os() -> str:
    """OpenAI SDK 的 `X-Stainless-OS`（`get_platform()` 的映射）。"""
    raw = platform.system().lower()
    return C.STAINLESS_OS_BY_PLATFORM.get(raw, 'UnknownPlatform')


def _stainless_arch() -> str:
    """OpenAI SDK 的 `X-Stainless-Arch`（`get_architecture()` 的映射）。"""
    return C.STAINLESS_ARCH_BY_MACHINE.get(platform.machine(), 'unknown')


def _chat_headers(account: dict, token: str, stream: bool) -> dict[str, str]:
    """**对话专用**头族：对齐官方 `box-agent-acp.exe` 的 OpenAI SDK 请求。

    官方对话不是渲染器直接发，而是本地 Python 运行时调 OpenAI SDK 2.8.0，
    头由两部分拼成：

      · SDK 默认头：`Accept: application/json`、`Content-Type: application/json`、
        `User-Agent: AsyncOpenAI/Python 2.8.0`、`X-Stainless-*`、`Authorization`；
      · `ClientInfo.headers_for_url(api_base)`（仅在 xiaohuanxiong.com 上附加）：
        `x-client-name=@raccoon/office-desktop`、`x-client-platform=desktop-windows-x64`、
        `x-client-version={C.CLIENT_VERSION}`、`x-client-os-version=10.0.19045`、
        `x-client-channel=official`。

    **不要**把渲染器签到接口的 `X-Client-Device-ID` / `Accept-Language` /
    `X-Raccoon-Language` 混进来：官方 `host_client_info` 的 device_id 取值为空
    （`x-client-device-id` 字段存在但被 `_clean_header_value` 过滤不落头），
    这套多余头 + 非 UUID 的 `rc-<hex>` 设备号正是 200109「非官方客户端」的
    强指纹差。这里只做官方真实存在的头。

    `stream` 不参与头生成：官方 SDK 流式与否由 body 的 `stream` 字段决定，
    `Accept` 始终是 `application/json`（不是 `text/event-stream`）。
    """
    # X-Org-Code 是 box-agent `request_auth_headers` 在 hosted 模式下补的，
    # 官方聊天只在组织码非空且非 personal 时附带（个人版 HostedAuthSnapshot
    # 映射成空串，不发送该头）。
    out: dict[str, str] = {
        'Accept': 'application/json',
        'Content-Type': 'application/json',
        'User-Agent': f'AsyncOpenAI/Python {C.OPENAI_SDK_VERSION}',
        'X-Stainless-Lang': 'python',
        'X-Stainless-Package-Version': C.OPENAI_SDK_VERSION,
        'X-Stainless-OS': _stainless_os(),
        'X-Stainless-Arch': _stainless_arch(),
        'X-Stainless-Runtime': 'CPython',
        'X-Stainless-Runtime-Version': C.RUNTIME_PYTHON_VERSION,
        'x-client-name': C.CLIENT_NAME,
        'x-client-platform': C.CLIENT_RUNTIME_PLATFORM,
        'x-client-version': C.CLIENT_VERSION,
        'x-client-channel': C.CLIENT_CHANNEL,
    }
    org = _org_code(account)
    if org:
        out['X-Org-Code'] = org
    os_version = _host_os_version()
    if os_version:
        out['x-client-os-version'] = os_version
    auth = str(token or '').strip()
    if auth:
        out['Authorization'] = f'Bearer {auth}'
    return out


async def chat(account: dict, token: str, body: dict, *, base: str = C.LLM_V2,
               proxy: str | None = None,
               timeout: float = C.CHAT_TIMEOUT) -> dict:
    """非流式对话，返回上游 JSON。"""
    try:
        response = await _request(
            'POST', base + C.CHAT_PATH, token=token, body=body,
            headers=_chat_headers(account, token, False),
            proxy=proxy, timeout=timeout)
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc
    text = response.text
    payload: object = None
    if text:
        try:
            payload = json.loads(text)
        except ValueError:
            payload = None
    error = classify(response.status_code, payload, '小浣熊对话失败')
    if error is not None:
        _apply_retry_after(error, response)
        raise error
    if not isinstance(payload, dict):
        raise PlatformError('小浣熊对话响应不是 JSON 对象', status=502,
                            code='bad_upstream', payload=text[:300])
    root = completion_of(payload)
    if root is None:
        message = _message_of(payload)
        detail = f'：{message}' if message else ''
        raise PlatformError(
            f'小浣熊对话响应缺少 choices{detail}'
            f'（上游返回 {_payload_snippet(payload)}）',
            status=502, code='bad_upstream', payload=payload)
    return root


async def open_chat(account: dict, token: str, body: dict,
                    *, base: str = C.LLM_V2, proxy: str | None = None,
                    idle_timeout: float = C.CHAT_IDLE_TIMEOUT,
                    connect_timeout: float = 10) -> httpx.Response:
    """流式对话：返回**未读取**的上游响应（调用方负责关闭）。

    正常情况下上游回 `text/event-stream`。如果回的是 JSON（有些错误 /
    风控伪装成 200），在这里一次性读完并归类，绝不把 JSON 当 SSE 发出去。
    """
    try:
        response = await _request(
            'POST', base + C.CHAT_PATH, token=token, body=body,
            headers=_chat_headers(account, token, True),
            proxy=proxy, timeout=idle_timeout, stream=True)
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc
    if response.status_code >= 400:
        _, payload = await _read_error(response)
        error = classify(response.status_code, payload, '小浣熊对话失败')
        if error is not None:
            # 响应体已经被读掉，但 headers 仍可读。
            _apply_retry_after(error, response)
            raise error
        raise PlatformError('小浣熊对话失败', status=502,
                            code='upstream_error', payload=payload)
    ctype = str(response.headers.get('content-type') or '').lower()
    if 'text/event-stream' not in ctype:
        text, payload = await _read_error(response)
        error = classify(200, payload, '小浣熊对话响应异常')
        if error is not None:
            raise error
        if completion_of(payload) is not None:
            # 上游忽略了 stream（或中途降级）：交给适配器聚合成非流式响应。
            raise PlatformError('小浣熊忽略 stream，返回了完整响应', status=502,
                                code='not_sse', payload=payload)
        raise PlatformError(text[:200] or '小浣熊对话接口未返回 SSE',
                            status=502, code='bad_upstream', payload=payload)
    return response


async def iter_chunks(response: httpx.Response) -> AsyncIterator[dict]:
    """把上游 SSE 读成 OpenAI chunk dict；跳过保活 / `[DONE]`。

    `WB_RACCOON_DUMP_DIR` 打开时，顺带把上游原始 SSE 行落盘（`chat-stream-*.sse`），
    便于对照增量分片与结束帧。原始行不含请求头，但**包含对话内容**，用完请自行
    清理。
    """
    buffer: list[str] = []
    raw: list[str] = []
    raw_bytes = 0
    dump = bool(_dump_dir())
    try:
        async for line in response.aiter_lines():
            if dump:
                raw.append(line)
                raw_bytes += len(line) + 1
                if raw_bytes > DUMP_MAX_BYTES:
                    dump = False
                    raw = []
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
    finally:
        if dump and raw:
            _dump_text('chat-stream', '\n'.join(raw), 'sse')


def _stream_text(delta: dict) -> bool:
    return bool(delta.get('content') or delta.get('reasoning_content')
                or delta.get('reasoning') or delta.get('tool_calls'))


async def synthesize_stream(payload: dict, model: str) -> AsyncIterator[dict]:
    """把一份完整 `chat.completion` 拆成 OpenAI chunk 流。

    用于 v2 流式不可用、v1 非流式兜底的场景：客户端仍然拿到 SSE，只是正文
    一次性到达，而不是逐 token。
    """
    choice = (payload.get('choices') or [{}])[0]
    if not isinstance(choice, dict):
        choice = {}
    message = choice.get('message') if isinstance(choice.get('message'), dict) else {}
    ident = str(payload.get('id') or f'chatcmpl-{uuid.uuid4().hex[:24]}')
    created = int(payload.get('created') or time.time())

    def chunk(delta: dict, finish: str | None = None,
              usage: dict | None = None) -> dict:
        out: dict[str, Any] = {
            'id': ident,
            'object': 'chat.completion.chunk',
            'created': created,
            'model': model,
            # logprobs 恒为 null：不透传上游，但形状要满足 OpenAI schema——
            # 严格反序列化的客户端缺这个字段会直接报错（COD-223）。
            'choices': [{'index': 0, 'delta': delta, 'logprobs': None,
                         'finish_reason': finish}],
        }
        if usage is not None:
            out['usage'] = usage
        return out

    yield chunk({'role': 'assistant'})
    reasoning = message.get('reasoning_content') or message.get('reasoning')
    if isinstance(reasoning, str) and reasoning:
        yield chunk({'reasoning_content': reasoning})
    content = message.get('content')
    if isinstance(content, str) and content:
        yield chunk({'content': content})
    calls = message.get('tool_calls')
    if isinstance(calls, list) and calls:
        yield chunk({'tool_calls': calls})
    usage = payload.get('usage') if isinstance(payload.get('usage'), dict) else None
    yield chunk({}, str(choice.get('finish_reason') or 'stop'), usage)


def sse_to_completion(chunks: list[object], model: str) -> dict:
    """把一串 SSE 事件聚合成 `chat.completion`（测试 / 非流式兜底）。"""
    content: list[str] = []
    reasoning: list[str] = []
    tool_calls: list[dict] = []
    finish_reason = ''
    usage: dict = {}
    ident = ''
    for raw in chunks:
        if not isinstance(raw, dict):
            continue
        if raw.get('id'):
            ident = str(raw['id'])
        if isinstance(raw.get('usage'), dict):
            usage.update(raw['usage'])
        for choice in raw.get('choices') or []:
            if not isinstance(choice, dict):
                continue
            delta = choice.get('delta')
            if not isinstance(delta, dict):
                delta = choice.get('message') if isinstance(
                    choice.get('message'), dict) else {}
            text = delta.get('content')
            if isinstance(text, str):
                content.append(text)
            think = delta.get('reasoning_content') or delta.get('reasoning')
            if isinstance(think, str):
                reasoning.append(think)
            for call in delta.get('tool_calls') or []:
                if isinstance(call, dict):
                    tool_calls.append(call)
            if choice.get('finish_reason'):
                finish_reason = str(choice['finish_reason'])
    body = ''.join(content)
    think = ''.join(reasoning)
    message: dict[str, Any] = {'role': 'assistant', 'content': body}
    if think and not body:
        message['content'] = think
        message['reasoning'] = think
    elif think:
        message['reasoning'] = think
    if tool_calls:
        message['tool_calls'] = tool_calls
    return {
        'id': ident or f'chatcmpl-{uuid.uuid4().hex[:24]}',
        'object': 'chat.completion',
        'created': int(time.time()),
        'model': model or C.DEFAULT_MODEL,
        'choices': [{'index': 0, 'message': message,
                     'logprobs': None,
                     'finish_reason': finish_reason or 'stop'}],
        'usage': usage or {'prompt_tokens': 0, 'completion_tokens': 0,
                           'total_tokens': 0},
    }


def is_risk_control(exc: PlatformError) -> bool:
    """是否是账号级风控（200108 / 200109）。

    码走 `_code_of`（顶层或 `error.code`），文案只认上游那两句原文——不做
    「异常调用」这类宽匹配，用户回显里出现同样的词时会把普通错误误判成封号。
    """
    if exc.status != 429:
        return False
    payload = exc.payload
    if isinstance(payload, dict) and _code_of(payload) in C.RISK_CONTROL_CODES:
        return True
    text = str(exc.message or '')
    return '存在异常调用' in text or '非官方客户端' in text


def is_model_rate_limited(exc: PlatformError) -> bool:
    """是否是模型级限流（账号×模型频率窗口，不是账号封禁）。

    与 `is_risk_control` 分开：前者只影响一个模型的频率窗口，换模型仍可用；
    后者是账号级封禁（12h/3h）。两者都按 429 处理，但冷却时长与语义不同。
    """
    return exc.status == 429 and exc.code == 'model_rate_limited'


def is_stream_unavailable(exc: PlatformError) -> bool:
    """流式端点不可用（能否降级到 v1 非流式由适配器决定）。"""
    text = str(exc.message or '').lower()
    return exc.code in ('not_sse', 'bad_upstream') \
        or 'invalid upstream stream response' in text


# ── 积分 ────────────────────────────────────────────────────
def _point(value: object) -> int:
    number = _num(value)
    return int(number) if number is not None else 0


async def balance(token: str, *, proxy: str | None = None,
                  timeout: float = C.BALANCE_TIMEOUT) -> dict:
    try:
        response = await _request(
            'GET', C.POINTS_BASE + C.BALANCE_PATH, token=token,
            headers=_headers({}, token), proxy=proxy, timeout=timeout)
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc
    payload = _json(response)
    error = classify(response.status_code, payload, '查询小浣熊积分失败')
    if error is not None:
        raise error
    body = payload if isinstance(payload, dict) else {}
    data = body.get('data') if isinstance(body.get('data'), dict) else body
    available = data.get('available_points')
    if available in (None, ''):
        available = data.get('total')
    if available in (None, ''):
        available = data.get('points')
    return {
        'available_points': _point(available),
        'daily_points': _point(data.get('daily_points')),
        'monthly_points': _point(data.get('monthly_points')),
        'reward_points': _point(data.get('reward_points')),
        'topup_points': _point(data.get('topup_points')),
        # 1.3.9 真机（2026-12-31）新增字段：`total_chargeable_points` 是可计费
        # 总额（个人账号等于 available_points），`enterprise_topup_points` 是企业
        # 共享充值分，`topup_frozen` 表示充值池冻结，`owner_type` / `owner_id`
        # 标明余额归属（个人是 `users` + 数字 id）。都原样透传，不影响主余额
        # `available_points`。
        'total_chargeable_points': _point(data.get('total_chargeable_points')),
        'enterprise_topup_points': _point(data.get('enterprise_topup_points')),
        'enterprise_reserved': bool(data.get('enterprise_reserved')),
        'topup_frozen': bool(data.get('topup_frozen')),
        'owner_type': str(data.get('owner_type') or ''),
        'owner_id': data.get('owner_id'),
        'raw': data,
    }


async def entitlement(token: str, *, proxy: str | None = None,
                      timeout: float = C.BALANCE_TIMEOUT) -> object:
    try:
        response = await _request(
            'GET', C.AUTH_BASE + C.ENTITLEMENT_PATH, token=token,
            headers=_headers({}, token), proxy=proxy, timeout=timeout)
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc
    payload = _json(response)
    error = classify(response.status_code, payload, '查询小浣熊订阅失败')
    if error is not None:
        raise error
    if isinstance(payload, dict):
        return payload.get('data')
    return None


async def claim_daily_grant(account: dict, token: str, *,
                            proxy: str | None = None,
                            timeout: float = C.BALANCE_TIMEOUT) -> dict:
    """触发 / 核对每日积分（桌面端登录发放）。

    两个入口**都要试**，它们不是「新旧版本」的替代关系：

      · `POST /api/web/desktop/v1/login/points/grant` —— 官方客户端在登录后
        调用，只在当天**第一次**真的发分时回 `granted=true`；
      · `GET /api/web/office/v3/setting_info` —— 读一次设置就会触发服务端
        **懒发放**，刚发的那笔在响应 `data.point_grant_popups` 里，同时回
        `data.daily_point_claim`（1.3.0 的显式领取状态）。

    真机（2026-12-07，个人版 1.2.7）：单独调 grant 恒为
    `{"granted":false,"popup":null}`，紧接着读 setting_info 立刻入账 300 分并
    回 `point_grant_popups=[{"source":"daily","points":300}]`。旧实现只在 grant
    报错时才退回 setting_info，正常路径永远碰不到真正的发放入口，签到因此长期
    报「今日每日积分尚未发放（需当天登录小浣熊客户端）」。

    真机（2026-12-10，个人版 1.3.0）：账号已领过时 grant 仍回 `granted=false`，
    setting_info 的 `point_grant_popups` 为空数组、`daily_point_claim` 为
    `{"enabled":true,"status":"claimed","points":300}`。**`enabled=false` 不等于
    已发放**，`status` 才说明今天领没领，所以统一在 `daily_claim` 里带出去，
    由适配器判断。

    返回统一形状 `{ok, granted, popups, toast, source, daily_claim,
    available_points}`：`granted` 表示**本次调用**真的发了分（已发过是 false），
    `popups` 只作界面提示，`daily_claim` 是显式领取状态（没有该字段时为空）。
    """
    grant = await _grant_via_desktop(
        account, token, proxy=proxy, timeout=timeout)
    if grant is None:
        # 接口不存在 / 参数不认（老版本差异）：只剩 setting_info 一条路。
        return await _grant_via_setting_info(
            account, token, proxy=proxy, timeout=timeout)
    if grant['granted'] or grant['popups']:
        return grant
    # grant 没发分是个人版的常态，**不能**据此判定「今天已经领过」：
    # setting_info 才是懒发放入口，必须再读一次。
    try:
        fallback = await _grant_via_setting_info(
            account, token, proxy=proxy, timeout=timeout)
    except PlatformError as exc:
        # 鉴权 / 限流 / 上游故障说明账号本身有问题，如实上报；
        # 其它错误不影响「grant 说没发分」这个结论，交给账单判定。
        if exc.status >= 500 or exc.status in (401, 402, 403, 429):
            raise
        return grant
    if fallback['granted']:
        return fallback
    # grant 说没发分、setting_info 也没发：保留 grant 的结论，但补上显式领取
    # 状态（`claimable` 时调用方要报「需要客户端验证领取」）。
    return {
        **grant,
        'daily_claim': fallback['daily_claim'],
        'available_points': fallback['available_points'],
    }


async def _grant_via_desktop(account: dict, token: str, *,
                             proxy: str | None = None,
                             timeout: float = C.BALANCE_TIMEOUT) -> dict | None:
    """`POST /api/web/desktop/v1/login/points/grant`。

    返回统一形状；接口不存在 / 参数不认时返回 `None`（交给 setting_info），
    鉴权 / 限流 / 上游故障直接抛。
    """
    try:
        response = await _request(
            'POST', C.DESKTOP_BASE + C.GRANT_PATH, token=token,
            headers=_headers(account, token, desktop=True),
            proxy=proxy, timeout=timeout)
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc
    payload = _json(response)
    error = classify(response.status_code, payload, '领取小浣熊每日积分失败')
    if error is not None:
        # 鉴权 / 限流 / 上游故障必须如实上报；只有「接口不存在 / 参数不认」
        # 这类老版本差异才值得交给 setting_info。
        if error.status >= 500 or error.status in (401, 402, 403, 429):
            raise error
        return None
    body = payload if isinstance(payload, dict) else {}
    data = body.get('data') if isinstance(body.get('data'), dict) else {}
    popup = data.get('popup')
    if isinstance(popup, dict):
        popups = [popup] if popup else []
    elif isinstance(popup, list):
        popups = [item for item in popup if isinstance(item, dict)]
    else:
        popups = []
    return {
        'ok': True,
        'granted': bool(data.get('granted')),
        'popups': popups,
        'toast': data.get('point_grant_toast') or (
            popup.get('toast') if isinstance(popup, dict) else None),
        'source': 'desktop/grant',
        # 登录发放入口不返回显式领取状态；只有 setting_info 有。
        'daily_claim': {},
        'available_points': None,
    }


def _ms_date(value: object) -> str:
    """毫秒 / 秒时间戳 → 北京时间 `YYYY-MM-DD`（认不出返回空串）。"""
    stamp = parse_bill_time(value)
    if stamp <= 0:
        return ''
    return datetime.fromtimestamp(stamp, tz=_BEIJING).strftime('%Y-%m-%d')


def daily_claim_state(data: object) -> dict:
    """把 `setting_info.data.daily_point_claim` 归一成稳定形状。

    客户端只在 `enabled === true && status === "claimable"` 时显示「领取」按钮：
    `claimed` 表示当天已领（无论是登录发放还是显式领取），`enabled=false` 表示
    这个账号 / 版本没有显式领取入口，**不能**当成「今天没发」。

    `business_date` 是这份状态**属于哪一天**（客户端拿它做 localStorage 的
    每日去重键 `office:daily-claim:<owner>:<business_date_timestamp>`）。它是
    「今天的 claimable」还是「昨天遗留的 claimable」的权威判据：凌晨宽限窗口
    里账单可能只到账昨天那笔，只看 `status` 会把昨天的待领取当成今天的。
    """
    raw = data.get('daily_point_claim') if isinstance(data, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    return {
        'enabled': raw.get('enabled') is True,
        'status': str(raw.get('status') or '').strip(),
        'points': _point(raw.get('points')),
        'business_date': _ms_date(raw.get('business_date_timestamp')),
        'raw': raw,
    }


async def setting_info(account: dict, token: str, *,
                       proxy: str | None = None,
                       timeout: float = C.BALANCE_TIMEOUT) -> dict:
    """读一次 `setting_info`：触发懒发放，并带回显式领取状态。

    这是**个人版真正的发放入口**（不是老版本兜底）：刚发的分出现在
    `data.point_grant_popups`，已发过则是空数组——实测连续读三次结果稳定，
    不会重复发放，可以放心每次签到都读一次。
    """
    try:
        response = await _request(
            'GET', C.OFFICE_BASE + C.SETTING_INFO_PATH, token=token,
            headers=_headers(account, token, desktop=True),
            proxy=proxy, timeout=timeout)
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc
    payload = _json(response)
    error = classify(response.status_code, payload, '触发小浣熊每日积分失败')
    if error is not None:
        raise error
    body = payload if isinstance(payload, dict) else {}
    data = body.get('data') if isinstance(body.get('data'), dict) else {}
    popups = data.get('point_grant_popups')
    popups = [item for item in popups if isinstance(item, dict)] \
        if isinstance(popups, list) else []
    toast = data.get('point_grant_toast')
    # 弹窗来源不只有每日积分：`monthly` / `newUser` / `oldUser` 等也会出现在
    # 这里（官方客户端的 `pointGrant.sources` 就是这一组）。只把 `daily`
    # 当成「本次发的是每日积分」，否则月会员奖励到账时会被误记成签到。
    daily = [item for item in popups
             if str(item.get('source') or '').strip() == 'daily']
    # 老版本 / 部分账号的弹窗不带 `source`：没有来源字段时按每日积分算，
    # 保持旧口径（这些版本本来也只有每日积分会走这个入口）。
    if not daily and popups and not any(item.get('source') for item in popups):
        daily = popups
    available = data.get('available_points')
    return {
        'ok': True,
        'granted': bool(daily or toast),
        'popups': daily,
        'toast': toast,
        'source': 'office/setting_info',
        'daily_claim': daily_claim_state(data),
        'available_points': None if available in (None, '')
        else _point(available),
    }


async def _grant_via_setting_info(account: dict, token: str, *,
                                  proxy: str | None = None,
                                  timeout: float = C.BALANCE_TIMEOUT) -> dict:
    """兼容旧调用方的别名：读 `setting_info` 触发懒发放。"""
    return await setting_info(account, token, proxy=proxy, timeout=timeout)


async def daily_claim_prepare(account: dict, token: str, *,
                              proxy: str | None = None,
                              timeout: float = C.DAILY_CLAIM_TIMEOUT) -> dict:
    """`POST /api/web/points/v2/daily-claim/prepare`（1.3.0 显式领取第一步）。

    返回 `{claim_token, points, business_date, registered_at}`。`claim_token`
    有效期很短，拿到后要立刻 `daily_claim`。
    """
    try:
        response = await _request(
            'POST', C.POINTS_V2_BASE + C.DAILY_CLAIM_PREPARE_PATH,
            token=token, body={},
            headers=_headers(account, token, desktop=True),
            proxy=proxy, timeout=timeout)
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc
    payload = _json(response)
    error = _daily_claim_error(payload, '准备小浣熊每日领取失败')
    if error is None:
        error = classify(response.status_code, payload,
                         '准备小浣熊每日领取失败')
    if error is not None:
        raise error
    body = payload if isinstance(payload, dict) else {}
    data = body.get('data') if isinstance(body.get('data'), dict) else {}
    claim_token = str(data.get('claim_token') or '').strip()
    # 官方 1.3.3 `prepareDailyClaim` 同口径：`claim_token` 必须为真且
    # `points` 必须是有限数字（Number.isFinite），否则按「准备结果无效」失败。
    points = _finite(data.get('points'))
    if not claim_token or points is None:
        raise PlatformError('小浣熊每日领取准备结果无效（缺少 claim_token 或 points）',
                            status=502, code='bad_upstream', payload=payload)
    return {
        'claim_token': claim_token,
        'points': _point(points),
        'business_date': str(data.get('business_date') or ''),
        'registered_at': str(data.get('registered_at') or ''),
        'raw': data,
    }


async def daily_claim(account: dict, token: str, claim_token: str,
                      captcha_param: str, *,
                      proxy: str | None = None,
                      timeout: float = C.DAILY_CLAIM_TIMEOUT) -> dict:
    """`POST /api/web/points/v2/daily-claim`：带验证码真正领取。

    `captcha_param` 是阿里云验证码 2.0（popup 滑块）验证通过后的 token，
    只能由前端产出——无头环境拿不到，所以调用方必须有明确的来源才该调用。
    成功回 `{status:"claimed", granted_points, available_points, expire_at}`；
    `already_claimed`（1000204）由适配器当成「今天已领」，不当失败。
    """
    claim_token = str(claim_token or '').strip()
    captcha_param = str(captcha_param or '').strip()
    if not claim_token or not captcha_param:
        raise PlatformError('小浣熊每日领取缺少 claim_token / 验证码',
                            status=400, code='daily_claim_captcha_required')
    try:
        response = await _request(
            'POST', C.POINTS_V2_BASE + C.DAILY_CLAIM_PATH, token=token,
            body={'claim_token': claim_token,
                  'captcha_param': captcha_param},
            headers=_headers(account, token, desktop=True),
            proxy=proxy, timeout=timeout)
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc
    payload = _json(response)
    error = _daily_claim_error(payload, '领取小浣熊每日积分失败')
    if error is None:
        error = classify(response.status_code, payload,
                         '领取小浣熊每日积分失败')
    if error is not None:
        raise error
    body = payload if isinstance(payload, dict) else {}
    data = body.get('data') if isinstance(body.get('data'), dict) else {}
    status = str(data.get('status') or '').strip()
    # 官方 1.3.3 `claimDailyPoints` 只在 status==='claimed' 且
    # granted_points / available_points 都是有限数字时认账（Number.isFinite，
    # 字符串不算）；否则按「结果未确认」失败，宁可报错也不要记账。
    granted = _finite(data.get('granted_points'))
    available = _finite(data.get('available_points'))
    if status != 'claimed' or granted is None or available is None:
        raise PlatformError(
            f'小浣熊每日领取结果未确认（status={status or "empty"}）',
            status=502, code='bad_upstream', payload=payload)
    return {
        'ok': True,
        'status': status,
        'granted_points': _point(granted),
        'available_points': _point(available),
        'expire_at': str(data.get('expire_at') or ''),
        'raw': data,
    }


def _daily_claim_error(payload: object, fallback: str) -> PlatformError | None:
    """把 `daily-claim` 的业务错误码翻成稳定的内部错误码。

    `classify` 只能看到 HTTP 400，分不清「验证码错」「今天已领」「系统繁忙」；
    这三者对签到结论完全不同（重试 / 成功 / 稍后重试），必须先按业务码分开。
    """
    code = _code_of(payload)
    if code not in C.DAILY_CLAIM_CODES:
        return None
    name = C.DAILY_CLAIM_CODES[code]
    if name in ('already_claimed', 'claim_expired'):
        status = 409
    elif name in ('claim_busy', 'claim_processing'):
        status = 503
    else:
        status = 400
    return PlatformError(_message_of(payload) or fallback, status=status,
                         code=f'daily_claim_{name}', payload=payload)


def parse_bills(payload: object) -> dict:
    """解析 `points/v2/bills`（及字段相同的 v1）响应。

    对齐安装版 1.3.3 的 `getBills`：返回 `{items, cursor, has_more}`。
      · `items` 取 `data.items[]`（兼容根上的 `items`），只保留对象条目；
      · `cursor` 依次取 `data.next_cursor ?? data.cursor ??
        data.paging.next_cursor ?? data.paging.cursor`（`??` 只看缺失，空串
        不会继续回落）；
      · `has_more` 取 `data.has_more ?? data.paging.has_more ?? !!cursor`，
        最终再与 `!!cursor` 取与——没有游标就不能翻页。
    """
    body = payload if isinstance(payload, dict) else {}
    data = body.get('data') if isinstance(body.get('data'), dict) else {}
    paging = data.get('paging') if isinstance(data.get('paging'), dict) else {}
    items = data.get('items')
    if not isinstance(items, list):
        items = body.get('items')
    rows = [item for item in items if isinstance(item, dict)] \
        if isinstance(items, list) else []
    raw_cursor = data.get('next_cursor')
    if raw_cursor is None:
        raw_cursor = data.get('cursor')
    if raw_cursor is None:
        raw_cursor = paging.get('next_cursor')
    if raw_cursor is None:
        raw_cursor = paging.get('cursor')
    cursor = '' if raw_cursor is None else str(raw_cursor)
    has_cursor = bool(raw_cursor)
    raw_more = data.get('has_more')
    if raw_more is None:
        raw_more = paging.get('has_more')
    if raw_more is None:
        raw_more = has_cursor
    return {
        'items': rows,
        'cursor': cursor,
        'has_more': bool(raw_more) and has_cursor,
    }


async def bills_page(token: str, *, limit: int = 20, kind: str = 'all',
                     cursor: str = '', proxy: str | None = None,
                     timeout: float = C.BILLS_TIMEOUT) -> dict:
    """积分账单分页（`{items, cursor, has_more}`）。

    官方客户端（1.3.2 起，1.3.3 同）走的是 **v2 + cursor**：

        GET /api/web/points/v2/bills?paging.limit=<n>&type=<t>[&cursor=<c>]

    响应里的游标与是否还有下一页按 1.3.3 `getBills` 的口径解析
    （`data.next_cursor` / `data.cursor` / `data.paging.*`）。旧实现用
    `points/v1/bills?paging.offset=0`——v1 仍然可用且字段相同，但 offset
    分页在发放条目变多后会漏页（签到只看第一页的 `daily_grant`）。这里改走
    v2：拉不到（老账号 / 灰度）时再退回 v1，保证签到核对不因接口版本差异中断。

    `kind` 对应上游 `type`：`all` / `income`（只看发放） / `expense`。签到与
    到期明细只看发放，用 `income` 可以避免大量消耗记录把发放条目挤出第一页。
    """
    limit = max(1, min(100, int(limit or 20)))
    kind = str(kind or 'all').strip()
    if kind not in ('all', 'income', 'expense'):
        kind = 'all'
    query = {'paging.limit': str(limit), 'type': kind}
    if cursor:
        query['cursor'] = cursor
    url = f'{C.POINTS_V2_BASE}{C.BILLS_PATH}?{urlencode(query)}'
    try:
        response = await _request(
            'GET', url, token=token, headers=_headers({}, token),
            proxy=proxy, timeout=timeout)
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc
    payload = _json(response)
    error = classify(response.status_code, payload, '查询小浣熊积分账单失败')
    if error is not None:
        # v2 不存在 / 未对账号开放时才退回 v1：鉴权、风控与 5xx 必须如实上报，
        # 否则会拿一个空账单把签到判成「今天没发」。
        if response.status_code in (404, 405) and not cursor:
            return await _bills_v1(
                token, limit=limit, kind=kind, proxy=proxy, timeout=timeout)
        raise error
    return parse_bills(payload)


async def bills(token: str, *, limit: int = 20, kind: str = 'all',
                cursor: str = '', proxy: str | None = None,
                timeout: float = C.BILLS_TIMEOUT) -> list[dict]:
    """积分账单列表（`data.items[]`）；需要游标 / has_more 时用 `bills_page`。"""
    page = await bills_page(token, limit=limit, kind=kind, cursor=cursor,
                            proxy=proxy, timeout=timeout)
    return page['items']


async def _bills_v1(token: str, *, limit: int, kind: str,
                    proxy: str | None, timeout: float) -> dict:
    """老接口兜底：`points/v1/bills?paging.offset=0`（字段与 v2 相同）。"""
    url = (f'{C.POINTS_BASE}{C.BILLS_PATH}'
           f'?paging.limit={limit}&paging.offset=0&type={kind}')
    try:
        response = await _request(
            'GET', url, token=token, headers=_headers({}, token),
            proxy=proxy, timeout=timeout)
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc
    payload = _json(response)
    error = classify(response.status_code, payload, '查询小浣熊积分账单失败')
    if error is not None:
        raise error
    return parse_bills(payload)


# ── 时间 / 签到判定 ─────────────────────────────────────────
def beijing_now(now: float | None = None) -> datetime:
    return datetime.fromtimestamp(time.time() if now is None else now, tz=_BEIJING)


def beijing_date(now: float | None = None) -> str:
    return beijing_now(now).strftime('%Y-%m-%d')


def parse_bill_time(value: object) -> float:
    """账单 `created_at` → epoch 秒。兼容 ISO / 空格分隔 / epoch。"""
    text = str(value or '').strip()
    if not text:
        return 0.0
    try:
        number = float(text)
    except ValueError:
        number = 0.0
    if number > 0:
        return number / 1000.0 if number > 1e11 else number
    candidate = text.replace('Z', '+00:00')
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S'):
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        else:
            return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_BEIJING)
    return parsed.timestamp()


def bill_is_today(bill: dict, now: float | None = None,
                  grace_minutes: int = 90) -> bool:
    """账单是否属于「今天」（北京时间；凌晨宽限窗口内也接受前一天）。

    积分发放发生在 00:00 后不久。旧实现把 01:30 前的目标日期**整体**改成
    前一天，于是「今天 00:00 刚发的分」被漏掉，凌晨签到误报「今天还没有积分
    到账」（真机：2026-12-01 的 daily_grant 就是 `created_at=00:00:00`）。
    现在今天与前一天都算：今天优先，前一天的条目只在宽限窗口内兜底。
    """
    stamp = parse_bill_time(bill.get('created_at') or bill.get('createdAt'))
    if stamp <= 0:
        return False
    current = beijing_now(now)
    day = datetime.fromtimestamp(stamp, tz=_BEIJING).date()
    if day == current.date():
        return True
    if (current.hour * 60 + current.minute) < grace_minutes:
        return day == (current - timedelta(days=1)).date()
    return False


DAILY_BIZ_TYPE = 'daily_grant'

#: 判定「本次触发的发放」的时间窗（秒）。流水 `created_at` 落在
#: [本次调用开始 - 该窗, 现在] 内即视为「这一笔是本次拿到的」。
#: 参考实现用 90 秒；这里放宽到 120 秒，容得下「领取 + 查账单」的往返。
CLAIMED_WINDOW_SECONDS = 120


def bill_biz_type(bill: dict) -> str:
    """账单的业务类型（`biz_type`，兼容驼峰）。"""
    return str(bill.get('biz_type') or bill.get('bizType') or '').strip()


def bill_grant_time(bill: dict) -> float:
    """账单的「发放时刻」：优先 `grant_at`，没有再退回 `created_at`。

    每日积分固定挂在 `grant_at=当天 00:00` 上；`created_at` 是真正入账时刻，
    懒触发时可能是下午 17:21（真机 2026-12-02）。判定「哪一天的发放」用
    `grant_at` 更稳，缺字段的老账单才退回 `created_at`。
    """
    return (parse_bill_time(bill.get('grant_at') or bill.get('grantAt'))
            or parse_bill_time(bill.get('created_at') or bill.get('createdAt')))


def bill_day(bill: dict) -> date | None:
    stamp = bill_grant_time(bill)
    if stamp <= 0:
        return None
    return datetime.fromtimestamp(stamp, tz=_BEIJING).date()


def bill_created_at(bill: dict) -> float:
    """账单的入账时刻（`created_at`）。"""
    return parse_bill_time(bill.get('created_at') or bill.get('createdAt'))


def daily_grant_on(items: list[dict], day: date,
                   now: float | None = None) -> dict | None:
    """某一天的每日发放账单：取点数最大的一条（同日可能既有正常发放又有补发）。"""
    best: dict | None = None
    for item in daily_grants(items, now):
        if bill_day(item) != day:
            continue
        if best is None or _point(item.get('points')) > _point(best.get('points')):
            best = item
    return best


def _has_biz_type(items: list[dict]) -> bool:
    return any(bill_biz_type(item) for item in items if isinstance(item, dict))


def daily_grants(items: list[dict], now: float | None = None, *,
                 include_expired: bool = False) -> list[dict]:
    """挑出「每日签到发放」的正向账单。

    只认 `biz_type=daily_grant`：登录奖励 / 新人礼包（`reward_grant`）不是签到，
    补签（`daily_makeup:*`）不是当天发放，都不能算进来。个别老接口 / 旧测试数据
    完全没有 `biz_type` 时，退回「所有正向条目」，保持旧口径。

    `include_expired=False` 会丢掉已经过期的发放（当天到账的不会过期）；统计
    连签时传 True，否则 7 天前的记录一到期，连签会被误判从 7 天开始。
    """
    current = time.time() if now is None else float(now)
    strict = _has_biz_type(items)
    out: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if _point(item.get('points')) <= 0:
            continue
        if strict and bill_biz_type(item) != DAILY_BIZ_TYPE:
            continue
        if not include_expired:
            expire_at = parse_bill_time(
                item.get('expire_at') or item.get('expireAt'))
            if 0 < expire_at <= current:
                continue
        out.append(item)
    return out


def reward_day(items: list[dict], now: float | None = None) -> date | None:
    """`daily_reward` 实际统计到的是哪一天：今天优先，宽限窗口内退回昨天。

    用来区分「今天真的到账」和「凌晨宽限里看到的昨天发放」——后者不能写成
    今天的已签状态，否则当天后续的签到会被误跳过。
    """
    current = beijing_now(now)
    today = current.date()
    prev = today - timedelta(days=1)
    grace = (current.hour * 60 + current.minute) < 90
    seen_today = False
    seen_prev = False
    for item in daily_grants(items, now):
        day = bill_day(item)
        if day == today:
            seen_today = True
        elif grace and day == prev:
            seen_prev = True
    if seen_today:
        return today
    if seen_prev:
        return prev
    return None


def daily_reward(items: list[dict], now: float | None = None) -> int:
    """当天「每日签到」发放的积分之和。

    只算 `biz_type=daily_grant` 的正向条目；今天已有到账时只算今天，今天为 0
    且在凌晨宽限窗口内时退回前一天的发放。两者不叠加，避免把跨日的两笔都算成
    「今天」。
    """
    current = beijing_now(now)
    today = current.date()
    grace = (current.hour * 60 + current.minute) < 90
    today_sum = 0
    grace_sum = 0
    for item in daily_grants(items, now):
        day = bill_day(item)
        if day is None:
            continue
        if day == today:
            today_sum += _point(item.get('points'))
        elif grace and day == (current - timedelta(days=1)).date():
            grace_sum += _point(item.get('points'))
    return today_sum or grace_sum


def streak_days(items: list[dict], now: float | None = None,
                grace_minutes: int = 90) -> int:
    """连续签到天数（从今天或宽限窗口内的前一天往回数）。

    用 `daily_grant` 的 `grant_at` 归档，同一天多笔只算一天。今天还没有到账
    但在 01:30 宽限窗口内时从昨天算起；没有可识别的发放记录返回 0。
    """
    current = beijing_now(now)
    today = current.date()
    days: set[date] = set()
    for item in daily_grants(items, now, include_expired=True):
        day = bill_day(item)
        if day is not None:
            days.add(day)
    if not days:
        return 0
    anchor = today
    if anchor not in days:
        prev = today - timedelta(days=1)
        if (current.hour * 60 + current.minute) < grace_minutes and prev in days:
            anchor = prev
        else:
            return 0
    count = 0
    day = anchor
    while day in days:
        count += 1
        day -= timedelta(days=1)
    return count


def expire_packs(items: list[dict], *, remaining: object = None,
                 now: float | None = None) -> list[dict]:
    """把发放账单折算成「还能花、且有到期日」的积分包（FIFO 消耗）。

    上游口径（真机核对）：每日 `daily_grant` 300 分，`expire_at` 为发放后第
    7 天 23:59:59（北京时间）；登录奖励 / 新人礼包等 `reward_grant` 没有
    `expire_at`，不过期。余额接口的 `daily_points` 才是「会过期那一池」的
    剩余数，账单里的 `points` 是发放总额，两者之差就是已经消耗掉的部分。

    消费按最早到期先扣（FIFO）：把差值从最旧的包开始减掉，剩下的才是每个
    到期时刻真正还能花的金额。`remaining` 缺省（拿不到余额）时不做扣减，
    原样返回发放条目——宁可少扣，也不要把不存在的包编出来。

    返回 `[{amount, expire_at, label}]`，按 `expire_at` 升序；已到期 / 零额
    的包直接丢弃（前端也只画未到期且有余额的包）。
    """
    current = time.time() if now is None else float(now)
    packs: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        amount = _point(item.get('points'))
        if amount <= 0:
            continue
        expire_at = parse_bill_time(item.get('expire_at'))
        if expire_at <= current:
            continue
        packs.append({
            'amount': amount,
            'expire_at': int(expire_at),
            'label': str(item.get('event_name') or item.get('biz_type')
                         or '积分')[:120],
        })
    packs.sort(key=lambda pack: pack['expire_at'])

    try:
        pool = (None if remaining in (None, '')
                else int(float(remaining)))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        pool = None
    if pool is not None and pool <= 0:
        return []
    total = sum(pack['amount'] for pack in packs)
    if pool is None or total <= pool:
        return packs

    consume = total - pool
    out: list[dict] = []
    for pack in packs:
        if consume <= 0:
            out.append(pack)
        elif consume >= pack['amount']:
            consume -= pack['amount']
        else:
            out.append({**pack, 'amount': pack['amount'] - consume})
            consume = 0
    return out
