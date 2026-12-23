"""OfficeAce（果办）上游协议层。

边界与其它平台一致：本模块只做「协议翻译」，不含选号、冷却、会话粘性；那些
策略在 `adapter.py`。

四条链路：

  · **登录**（CLAW 域 + 华为云 STS，PKCE + DPoP）
      POST /v1/claw/auth/state                 云端登记 state
      GET  /v1/claw/auth/code?state=…          轮询授权码
      POST sts.cn-north-4/v1/oauth2/tokens      code / refresh_token → STS
      GET  /v1/claw/client-permission-validate  → MaaS 的 appKey/appSecret
      POST /v1/claw/client-subscription         「接入模型」（缺 model_info 时）
  · **模型网关**（推理域，HTTP Basic `base64(appKey:appSecret)`）
      GET  /v1/models                          目录（混合了不可调模型）
      POST /v1/chat/completions                 原生 OpenAI，SSE
  · **订阅面**（推理域，`V11-HMAC-SHA256` + STS）
      GET  /v1/subscription                    额度分桶
      POST /v1/subscription/bonus/claim        每日签到（幂等）
      GET  /v1/model-token-rates               可计费清单 + 倍率
  · **本机凭据**（`desktop.py`）：果办桌面端 `models.json`。

⚠ 登录相关的函数是**同步**的（`*_sync`）：它们在登录会话的普通线程里跑，
不占事件循环；运行期读额度 / 签到用异步版本。
"""
from __future__ import annotations

import base64
import json
import math
import os
import re
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from ... import config
from .. import openai_gateway as gw
from ..base import PlatformError
from . import catalog, constants as C, dpop, signer

__all__ = [
    'maas_base', 'shape_body', 'retry_after_81001', 'chat', 'open_chat',
    'fetch_models',
    'fetch_token_rates', 'fetch_subscription', 'bonus_claim',
    'refresh_sts', 'fetch_permission', 'subscribe_client_model_info',
    'fetch_iam_v3', 'refresh_derived', 'has_complete_model_info',
    'start_login_sync', 'poll_login_sync', 'finish_login_sync',
    'decode_basic', 'split_key_secret', 'subscription_windows',
    'checkin_outcome', 'should_refresh', 'sts_expiry', 'jwt_claims',
    'unwrap_payload', 'extract_model_info', 'extract_permission_identity',
    'parse_user_name_from_principal_urn', 'parse_server_time_ms',
    'server_clock_skew_ms', 'significant_clock_offset',
    'is_clock_skew_error_text', 'format_clock_skew_message',
    'resolve_clock_skew_failure', 'normalize_cell_host',
    'parse_enterprise_model_infos', 'run_enterprise_login',
    'fetch_enterprise_subscription', 'resolve_project_id_sync',
    'classify_refresh_error',
]

_LANE = 'officeace'
_LABEL = 'OfficeAce'
_BARE_HOST = re.compile(r'^[a-z0-9.-]+(?::\d+)?$', re.I)


# ── 凭据工具 ────────────────────────────────────────────────
def split_key_secret(value: object) -> tuple[str, str]:
    """`key:secret` → 两段；没有冒号时整串当 key（与 OfficeAce-Daily 同口径）。"""
    text = str(value or '').strip()
    if ':' in text:
        key, secret = text.split(':', 1)
        return key.strip(), secret.strip()
    return text, ''


def decode_basic(value: object) -> tuple[str, str]:
    """`Basic base64(key:secret)` → 两段；解不出返回 `('', '')`。"""
    text = str(value or '').strip()
    if not text.lower().startswith('basic '):
        return '', ''
    try:
        raw = base64.b64decode(text.split(None, 1)[1].strip()).decode(
            'utf-8', 'replace')
    except (ValueError, IndexError):
        return '', ''
    if ':' not in raw:
        return '', ''
    key, secret = raw.split(':', 1)
    return key.strip(), secret.strip()


def maas_base(auth: object) -> str:
    """推理域基址。

    ⚠ 上游给的 `model_api_url_base` 可能是**不带协议的裸域名**，也可能带
    `/v1` 或 `/v2` 后缀（桌面端 `models.json` 的 `api_base` 是 `…/v2`），
    还可能是空串 —— 空串回退官方直连地址（实测当前凭据常为空）。
    """
    raw = str((auth or {}).get('maasBaseUrl') or '').strip()
    base = raw.rstrip('/')
    for suffix in ('/v1', '/v2'):
        if base.lower().endswith(suffix):
            base = base[:-len(suffix)]
            break
    if not base:
        return C.OFFICIAL_MAAS_BASE
    if not re.match(r'^https?://', base, re.I):
        base = f'https://{base}'
    return base


def _basic_header(auth: object) -> str:
    item = auth or {}
    key = str(item.get('modelAppKey') or '').strip()
    secret = str(item.get('modelAppSecret') or '').strip()
    if not key or not secret:
        raise PlatformError(
            '该账号缺少模型网关凭据（appKey / appSecret），无法对话。'
            '请在导入时补上，或重新走网页登录', status=401,
            code='login_expired')
    return 'Basic ' + base64.b64encode(f'{key}:{secret}'.encode('utf-8')).decode(
        'ascii')


def _sts(auth: object) -> dict:
    item = auth or {}
    access = str(item.get('access') or '').strip()
    secret = str(item.get('secret') or '').strip()
    token = str(item.get('securityToken') or '').strip()
    if not access or not secret or not token:
        raise PlatformError(
            '该账号没有订阅面凭据（STS 三元组），无法查询额度 / 签到。'
            '请重新走网页登录，或在导入时带上 refresh token', status=400,
            code='no_sts')
    return {'access': access, 'secret': secret, 'token': token,
            'projectId': str(item.get('projectId') or '').strip()}


def sts_expiry(value: object) -> float:
    """STS `expiration`（ISO 或秒 / 毫秒时间戳）→ epoch 秒；认不出返回 0。"""
    from ..keystore import epoch_from_iso, epoch_from_time
    text = str(value or '').strip()
    if not text:
        return 0.0
    if re.fullmatch(r'\d+(?:\.\d+)?', text):
        return epoch_from_time(text)
    return epoch_from_iso(text)


def jwt_claims(token: object) -> tuple[int, int]:
    """解 JWT 的 `(iat, exp)`（秒）。不校验签名——只用它算有效期比例。"""
    parts = str(token or '').strip().split('.')
    if len(parts) != 3:
        return 0, 0
    try:
        payload = json.loads(dpop.b64url_decode(parts[1]))
    except (ValueError, TypeError):
        return 0, 0
    if not isinstance(payload, dict):
        return 0, 0
    try:
        return int(payload.get('iat') or 0), int(payload.get('exp') or 0)
    except (TypeError, ValueError):
        return 0, 0


def should_refresh(expires_at: float, issued_at: float = 0.0,
                   now: float | None = None) -> bool:
    """剩余 ≤ 总有效期的 50% 才续；拿不到 total 时用 1 小时固定窗口。"""
    current = time.time() if now is None else now
    if expires_at <= 0:
        return True
    remaining = expires_at - current
    if remaining <= 0:
        return True
    total = expires_at - issued_at if issued_at > 0 else 0
    if total > 0:
        return remaining <= total * C.REFRESH_RATIO
    return remaining <= C.STS_TTL * C.REFRESH_RATIO


# ── 请求体 ──────────────────────────────────────────────────
# 实测（officeace2api / magpie）：glm-5.3 族拒绝思考参数，带了整条请求 400。
NO_THINKING_MODELS = frozenset(
    {'glm-5.3', 'glm-5.3-test', 'glm-5.3-zx', 'glm-5-test'})
STRIP_WHEN_NO_THINKING = ('thinking', 'enable_thinking', 'reasoning_effort',
                          'stream_options')
# 相反：始终思考的模型不支持关闭（ModelArts.81001），只能去掉关闭参数。
ALWAYS_THINKING_MODELS = frozenset({'glm-5.3-flash'})
# 网关把 max_tokens 同时算作思考与回答的预算：给推理留出余量，但极小值
# （agent 明确只要 1 个 token）保持原样。
TINY_MAX_TOKENS = 16
THINKING_ALLOWANCE = 1024
# 网关按模型限制输出上限（ModelArts.81001「限制数值范围[1,131072]」）。
OA_MAX_OUTPUT_TOKENS = 131072
# 额度 / 积分耗尽：上游可能包成 403/400，这里按响应正文识别。
EXHAUSTED_PATTERN = re.compile(
    r'insufficient (?:points?|quota|balance)|points? (?:exhausted|ran out)|'
    r'积分(?:不足|已用尽)', re.I)


def shape_body(payload: dict) -> dict:
    """修整成上游网关能稳定接受的形状。

    上游是原生 OpenAI 兼容协议，这里**不转换**任何字段，只做几处实测
    必须的修补（口径与 magpie / officeace2api 一致）：

      · glm-5.3 族剥掉思考参数（thinking / enable_thinking / reasoning_effort
        / stream_options），因为它们拒绝；
      · glm-5.3-flash 等始终思考的模型剥掉「关闭思考」的取值，让模型走默认；
      · max_tokens 给推理留 1024 余量并钳在 131072 内（tiny 值原样保留）；
      · temperature 钳到 [0, 2]，top_p 钳到 [0, 1]；
      · 流式补 `stream_options.include_usage`（记账用），非流式去掉它。
    """
    if not isinstance(payload, dict):
        return payload
    out = {**payload}
    model = str(out.get('model') or '').strip()
    if model in NO_THINKING_MODELS:
        for key in STRIP_WHEN_NO_THINKING:
            out.pop(key, None)
    if model.lower() in ALWAYS_THINKING_MODELS:
        if out.get('enable_thinking') is False:
            out.pop('enable_thinking', None)
        thinking = out.get('thinking')
        if isinstance(thinking, dict) and str(
                thinking.get('type') or '').strip().lower() == 'disabled':
            out.pop('thinking', None)
        if str(out.get('reasoning_effort') or '').strip().lower() == 'none':
            out.pop('reasoning_effort', None)
    given = out.get('max_tokens')
    if (isinstance(given, (int, float)) and not isinstance(given, bool)
            and given >= TINY_MAX_TOKENS):
        out['max_tokens'] = int(min(given + THINKING_ALLOWANCE,
                                    OA_MAX_OUTPUT_TOKENS))
    temperature = out.get('temperature')
    if isinstance(temperature, (int, float)) and not isinstance(
            temperature, bool):
        out['temperature'] = max(0, min(2, temperature))
    top_p = out.get('top_p')
    if isinstance(top_p, (int, float)) and not isinstance(top_p, bool):
        out['top_p'] = max(0, min(1, top_p))
    if out.get('stream'):
        if out.get('stream_options') is None:
            out['stream_options'] = {'include_usage': True}
    else:
        out.pop('stream_options', None)
    return out


def _error_text(error: PlatformError) -> str:
    parts = [str(getattr(error, 'message', '') or '')]
    payload = getattr(error, 'payload', None)
    if payload is not None:
        try:
            parts.append(payload if isinstance(payload, str)
                         else json.dumps(payload, ensure_ascii=False))
        except (TypeError, ValueError):
            pass
    return ' '.join(parts)


def retry_after_81001(body: dict, error: PlatformError) -> dict | None:
    """`ModelArts.81001` 的自适应重试体；没有可修的就返回 None。

      · 报文点名 max_tokens 超限且给了 `[1,N]`：按 N 再发一次；
      · 否则是始终思考的模型拒绝关闭思考：去掉思考参数按模型默认重发一次。
    """
    if getattr(error, 'status', 0) != 400:
        return None
    text = _error_text(error)
    if 'modelarts.81001' not in text.lower():
        return None
    if 'max_tokens' in text.lower():
        match = re.search(r'\[1,(\d+)\]', text)
        cap = int(match.group(1)) if match else 0
        given = body.get('max_tokens')
        if (cap > 0 and isinstance(given, (int, float))
                and not isinstance(given, bool) and given > cap):
            return {**body, 'max_tokens': cap}
        return None
    stripped = {key: value for key, value in body.items()
                if key not in ('thinking', 'enable_thinking',
                               'reasoning_effort')}
    return stripped if len(stripped) != len(body) else None


def explain_error(error: PlatformError) -> PlatformError:
    """积分耗尽的上游拒绝统一成 402 / `credits_exhausted`，避免被当成登录失效。"""
    if getattr(error, 'code', '') == 'credits_exhausted':
        return error
    if getattr(error, 'status', 0) == 402:
        return PlatformError(
            f'{error.message}：该账号积分不足或已用尽，请查看套餐余额或切换账号',
            status=402, code='credits_exhausted', payload=error.payload)
    if EXHAUSTED_PATTERN.search(_error_text(error)):
        return PlatformError(
            f'{error.message}：该账号积分不足或已用尽，请查看套餐余额或切换账号',
            status=402, code='credits_exhausted', payload=error.payload)
    return error


def _model_headers(auth: object) -> dict[str, str]:
    return {
        'Authorization': _basic_header(auth),
        'Accept': 'application/json',
        'Content-Type': 'application/json',
        'User-Agent': C.UA,
    }


# ── 模型网关 ────────────────────────────────────────────────
async def fetch_models(auth: object, *, proxy: str | None = None,
                       timeout: float = C.MODELS_TIMEOUT) -> list[dict]:
    """拉可调模型清单。

    目录（`/v1/models`）不保证该账号有权限，所以用订阅面的倍率表当白名单；
    倍率拿不到（没有 STS / 上游故障）就退回内置的 7 条实测表 —— 把 37 条里
    选不了的模型列出来比少给更糟。
    """
    payload = await gw.get_json(maas_base(auth) + C.MODELS_PATH,
                                headers=_model_headers(auth), proxy=proxy,
                                timeout=timeout, lane=_LANE, label=_LABEL)
    rows = catalog.from_gateway(payload)
    rates: dict[str, float] = {}
    try:
        rates = await fetch_token_rates(auth, proxy=proxy, timeout=timeout)
    except PlatformError:
        rates = {}
    allowed = set(rates) if rates else catalog.seed_ids()
    merged = [{
        **row,
        'rate': rates.get(row['id'], row.get('rate')),
    } for row in rows]
    models = catalog.normalize(merged, allowed=allowed)
    return models or catalog.default_models()


async def open_chat(auth: object, payload: dict, *, proxy: str | None = None,
                    idle_timeout: float = C.CHAT_IDLE_TIMEOUT) -> httpx.Response:
    body = shape_body(dict(payload or {}))
    headers = {**_model_headers(auth), 'Accept': 'text/event-stream'}
    url = maas_base(auth) + C.CHAT_PATH

    async def send(send_body: dict) -> httpx.Response:
        return await gw.open_stream(url, headers=headers, body=send_body,
                                    proxy=proxy, idle_timeout=idle_timeout,
                                    lane=_LANE, label=_LABEL)

    try:
        return await send(body)
    except PlatformError as first:
        retry = retry_after_81001(body, first)
        if retry is None:
            raise explain_error(first) from first
        try:
            return await send(retry)
        except PlatformError as second:
            raise explain_error(second) from second


async def chat(auth: object, payload: dict, *, proxy: str | None = None,
               timeout: float = C.CHAT_TIMEOUT) -> dict:
    body = shape_body(dict(payload or {}))
    headers = _model_headers(auth)
    url = maas_base(auth) + C.CHAT_PATH

    async def send(send_body: dict) -> dict:
        return await gw.chat_json(url, headers=headers, body=send_body,
                                  proxy=proxy, timeout=timeout, lane=_LANE,
                                  label=_LABEL)

    try:
        return await send(body)
    except PlatformError as first:
        retry = retry_after_81001(body, first)
        if retry is None:
            raise explain_error(first) from first
        try:
            return await send(retry)
        except PlatformError as second:
            raise explain_error(second) from second


# ── 订阅面（V11 签名）──────────────────────────────────────
async def _signed_request(method: str, url: str, auth: object, *,
                          body: bytes = b'',
                          proxy: str | None = None,
                          timeout: float = C.SUBSCRIPTION_TIMEOUT,
                          extra_headers: dict[str, str] | None = None,
                          ) -> tuple[int, str]:
    cred = _sts(auth)
    headers = signer.v11_sign(
        method, url, body, access_key=cred['access'],
        secret_key=cred['secret'], security_token=cred['token'],
        project_id=cred['projectId'], region=C.REGION, service=C.SERVICE,
        extra_headers=extra_headers)
    headers['User-Agent'] = C.UA
    headers['Accept'] = 'application/json'
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=gw.selected_proxy(proxy), lane=_LANE) as client:
            response = await client.request(
                str(method or 'GET').upper(), url, headers=headers,
                content=body or None)
    except httpx.HTTPError as exc:
        raise gw.network_error(_LABEL, exc) from exc
    return response.status_code, response.text


_RATES_TTL = 20 * 60
_rates: dict[str, Any] = {'at': 0.0, 'map': {}}


async def fetch_token_rates(auth: object, *, proxy: str | None = None,
                            timeout: float = C.SUBSCRIPTION_TIMEOUT,
                            ) -> dict[str, float]:
    """`GET /v1/model-token-rates` → `{model_name: cost_coefficient}`。

    失败时**保留上一份成功缓存**（而不是返回空表）：空表会让下游把「拿不到
    权威清单」误读成「没有任何模型有倍率」，于是把目录里 37 条占位模型全吐
    给用户；同时重置计时，20 分钟内不重复打失败的上游。
    """
    now = time.time()
    cached = _rates.get('map') or {}
    if now - float(_rates.get('at') or 0) < _RATES_TTL and cached:
        return dict(cached)

    def keep_stale() -> dict[str, float]:
        _rates['at'] = now
        return dict(_rates.get('map') or {})

    try:
        status, text = await _signed_request(
            'GET', C.SUBSCRIPTION_BASE + C.TOKEN_RATES_PATH, auth,
            proxy=proxy, timeout=timeout)
    except PlatformError:
        return keep_stale()
    if status < 200 or status >= 300:
        return keep_stale()
    try:
        payload = json.loads(text) if text else None
    except ValueError:
        return keep_stale()
    rows = None
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        for key in ('models', 'data', 'rates'):
            if isinstance(payload.get(key), list):
                rows = payload[key]
                break
    out: dict[str, float] = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        raw = (row.get('model_name') or row.get('modelName')
               or row.get('model') or row.get('name'))
        # ⚠ 实测上游的 model_name 带尾部换行（"kimi-k3\n"），必须 trim。
        name = raw.strip() if isinstance(raw, str) else ''
        value = row.get('cost_coefficient', row.get('costCoefficient',
                                                   row.get('rate')))
        if isinstance(value, bool) or value is None:
            continue
        try:
            rate = float(value)
        except (TypeError, ValueError):
            continue
        if name and rate > 0:
            out[name] = rate
    if not out:
        return keep_stale()
    _rates.update({'at': now, 'map': out})
    return dict(out)


async def fetch_subscription(auth: object, *, proxy: str | None = None,
                             timeout: float = C.SUBSCRIPTION_TIMEOUT) -> dict:
    status, text = await _signed_request(
        'GET', C.SUBSCRIPTION_BASE + C.SUBSCRIPTION_PATH, auth,
        proxy=proxy, timeout=timeout)
    if status < 200 or status >= 300:
        detail = gw.body_said(text)
        raise PlatformError(
            f'订阅查询失败：HTTP {status}' + (f'：{detail}' if detail else ''),
            status=401 if status in (401, 403) else 502,
            code='login_expired' if status in (401, 403) else 'upstream_error')
    try:
        payload = json.loads(text) if text else {}
    except ValueError as exc:
        raise PlatformError('订阅查询失败：响应不是 JSON', status=502,
                            code='bad_upstream') from exc
    return payload if isinstance(payload, dict) else {}


async def bonus_claim(auth: object, *, proxy: str | None = None,
                      timeout: float = C.SUBSCRIPTION_TIMEOUT) -> dict:
    """`POST /v1/subscription/bonus/claim`（**写操作**，幂等）。"""
    status, text = await _signed_request(
        'POST', C.SUBSCRIPTION_BASE + C.BONUS_CLAIM_PATH, auth,
        proxy=proxy, timeout=timeout)
    payload: object = None
    if text:
        try:
            payload = json.loads(text)
        except ValueError:
            payload = None
    return {'status': status, 'text': text, 'payload': payload}


def subscription_windows(raw: dict) -> dict[str, Any]:
    """订阅响应 → 额度分桶（`credits()` 与「签到前后核对」共用）。

    两类桶：
      · `skus[].quotas[]` 套餐桶，只认 `sku_attr_code == officeace_points`；
      · `bonus_skus[]` 活动桶（新用户福利 / 每日签到…）。
    `.trial` 后缀的套餐**不带到期时间**（试用不过期语义），照实留空不猜。
    """
    now = time.time()
    buckets: list[dict] = []
    plan = ''
    for sku in raw.get('skus') if isinstance(raw.get('skus'), list) else []:
        if not isinstance(sku, dict):
            continue
        for quota in (sku.get('quotas')
                      if isinstance(sku.get('quotas'), list) else []):
            if not isinstance(quota, dict):
                continue
            if quota.get('sku_attr_code') != C.POINTS_ATTR_CODE:
                continue
            try:
                total = float(quota.get('sku_value') or 0)
                used = float(quota.get('current_value') or 0)
            except (TypeError, ValueError):
                continue
            if total <= 0:
                continue
            is_trial = str(sku.get('sku_code') or '').endswith('.trial')
            expires_at = sts_expiry(quota.get('expired_time'))
            if not plan:
                plan = str(sku.get('sku_name') or '')
            buckets.append({
                'name': str(sku.get('sku_name') or '套餐'),
                'kind': 'plan',
                'total': total,
                'used': min(total, max(0.0, used)),
                'remaining': max(0.0, total - used),
                'trial': is_trial,
                'expires_at': 0 if is_trial else expires_at,
                'expired': bool(expires_at and expires_at <= now),
            })
    for bonus in (raw.get('bonus_skus')
                  if isinstance(raw.get('bonus_skus'), list) else []):
        if not isinstance(bonus, dict):
            continue
        try:
            total = float(bonus.get('points') or 0)
            used = float(bonus.get('current_value') or 0)
        except (TypeError, ValueError):
            continue
        if total <= 0:
            continue
        expires_at = sts_expiry(bonus.get('expired_time'))
        buckets.append({
            'name': str(bonus.get('activity_name') or '活动奖励'),
            'kind': 'bonus',
            'total': total,
            'used': min(total, max(0.0, used)),
            'remaining': max(0.0, total - used),
            'trial': False,
            'expires_at': expires_at,
            'expired': bool(expires_at and expires_at <= now),
        })
    active = [b for b in buckets if not b['expired']]
    pool = active or buckets
    return {
        'plan': plan,
        'buckets': buckets,
        'active': active,
        'remaining': sum(b['remaining'] for b in pool),
        'total': sum(b['total'] for b in pool),
        'used': sum(b['used'] for b in pool),
    }


def checkin_outcome(result: dict) -> dict:
    """签到结果 → `{outcome, credit, message}`。

    重复领取是**幂等**的：服务端 2xx 且 `bonus_skus` 为空时，今天的领取已经
    成立，必须报 `claimed` + `credit: 0`（不是失败，也不是「今天没得领」）。
    """
    status = int(result.get('status') or 0)
    text = str(result.get('text') or '')
    if status < 200 or status >= 300:
        detail = gw.body_said(text)
        return {'outcome': 'failed', 'credit': 0,
                'message': f'HTTP {status}' + (f'：{detail}' if detail else '')}
    payload = result.get('payload')
    if not isinstance(payload, dict):
        return {'outcome': 'claimed', 'credit': 0,
                'message': '已领取（响应为空或无法解析）'}
    rows = payload.get('bonus_skus')
    skus: list[dict] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        try:
            points = int(float(row.get('points') or 0))
        except (TypeError, ValueError):
            points = 0
        if points > 0:
            skus.append({'name': str(row.get('activity_name') or '活动奖励'),
                         'points': points})
    credit = sum(item['points'] for item in skus)
    if not skus:
        return {'outcome': 'claimed', 'credit': 0, 'message': '今日已签到'}
    detail = '；'.join(f"{i['name']} +{i['points']}" for i in skus)
    return {'outcome': 'claimed', 'credit': credit,
            'message': f'签到成功：{detail}'}


# ── 时钟偏差（响应 Date 头）────────────────────────────────
def parse_server_time_ms(response: object) -> float | None:
    """从响应的 `Date` 头取服务器时间（毫秒）；认不出返回 None。"""
    headers = getattr(response, 'headers', None)
    raw = ''
    if headers is not None:
        try:
            raw = str(headers.get('date') or headers.get('Date') or '')
        except Exception:  # noqa: BLE001
            raw = ''
    if not raw.strip():
        return None
    try:
        parsed = parsedate_to_datetime(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp() * 1000.0


def server_clock_skew_ms(response: object, *,
                         now_ms: float | None = None) -> float | None:
    """服务器时间 - 本机时间（毫秒）。负值表示本机比服务器快。"""
    server = parse_server_time_ms(response)
    if server is None:
        return None
    local = time.time() * 1000.0 if now_ms is None else float(now_ms)
    return server - local


def significant_clock_offset(skew_ms: object) -> int | None:
    """达到 1 秒才当作有效偏差；Date 头是秒级截断，微小噪声忽略。"""
    try:
        value = float(skew_ms)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value):
        return None
    if abs(value) < C.CLOCK_OFFSET_THRESHOLD_MS:
        return None
    return int(round(value))


def is_clock_skew_error_text(text: object) -> bool:
    return bool(re.search(
        r'客户端时钟|clock\s*skew|clock\s*is\s*(ahead|behind)|'
        r'iat.*(future|expired)', str(text or ''), re.I))


def format_clock_skew_message(clock_skew_ms: float) -> str:
    base = '本机系统时间与北京时间不一致，请将电脑时间同步为北京时间后重新登录'
    ahead = clock_skew_ms < 0
    # 与客户端 Math.round 同口径（四舍五入，非银行家舍入）。
    minutes = max(1, int(math.floor(abs(clock_skew_ms) / 60000 + 0.5)))
    return f'{base}（当前电脑时间偏{"快" if ahead else "慢"}约 {minutes} 分钟）'


def resolve_clock_skew_failure(clock_skew_ms: object,
                               response_text: object = '') -> dict | None:
    numeric: float | None = None
    try:
        value = float(clock_skew_ms)  # type: ignore[arg-type]
        if math.isfinite(value):
            numeric = value
    except (TypeError, ValueError):
        numeric = None
    from_header = numeric is not None and abs(numeric) > C.CLOCK_SKEW_THRESHOLD_MS
    from_body = is_clock_skew_error_text(response_text)
    if not from_header and not from_body:
        return None
    message = (format_clock_skew_message(numeric)
               if numeric is not None else
               '本机系统时间与北京时间不一致，请将电脑时间同步为北京时间后重新登录')
    return {'message': message, 'code': 'oauth_clock_skew'}


# ── 登录 / 续期（STS）────────────────────────────────────
def _env_text(name: str) -> str:
    value = os.environ.get(name)
    return value.strip() if isinstance(value, str) else ''


def _strip_slash(value: object) -> str:
    return str(value or '').strip().rstrip('/')


def _claw_base() -> str:
    return _strip_slash(_env_text('HUAWEI_CLAW_URL')) or C.CLAW_BASE


def normalize_login_context(value: object) -> str:
    text = str(value or '').strip().lower()
    return 'enterprise' if text in ('enterprise', '企业版') else 'personal'


_normalize_login_context = normalize_login_context


def _endpoint_profile(login_context: object = 'personal') -> dict[str, str]:
    """一套登录端点；企业版入口可按 `OAUTH_ENTERPRISE_*` 覆盖。"""
    context = normalize_login_context(login_context)
    env_iam = _strip_slash(_env_text('OAUTH_IAM_BASE_URL'))
    personal = {
        'context': 'personal',
        'auth_base': _strip_slash(_env_text('OAUTH_AUTH_BASE')) or C.AUTH_ORIGIN,
        'token_url': (f'{env_iam}{C.TOKEN_PATH}' if env_iam else C.TOKEN_URL),
        'client_id': _env_text('OAUTH_CLIENT_ID') or C.CLIENT_ID,
        'redirect_uri': _env_text('OAUTH_REDIRECT_URI') or C.REDIRECT_URI,
    }
    if context != 'enterprise':
        return personal
    enterprise_iam = _strip_slash(_env_text('OAUTH_ENTERPRISE_IAM_BASE_URL'))
    if enterprise_iam:
        token_url = f'{enterprise_iam}{C.TOKEN_PATH}'
    elif env_iam:
        token_url = f'{env_iam}{C.TOKEN_PATH}'
    else:
        token_url = C.TOKEN_URL
    return {
        'context': 'enterprise',
        'auth_base': (_strip_slash(_env_text('OAUTH_ENTERPRISE_AUTH_BASE'))
                      or personal['auth_base']),
        'token_url': token_url,
        'client_id': (_env_text('OAUTH_ENTERPRISE_CLIENT_ID')
                      or personal['client_id']),
        'redirect_uri': (_env_text('OAUTH_ENTERPRISE_REDIRECT_URI')
                         or personal['redirect_uri']),
    }


def _token_body(**fields: str) -> bytes:
    return urllib.parse.urlencode(fields).encode('utf-8')


def _token_headers(jwk: object, *, token_url: str | None = None,
                   clock_offset_ms: object = None) -> dict[str, str]:
    offset = 0.0
    try:
        raw = float(clock_offset_ms)  # type: ignore[arg-type]
        if math.isfinite(raw):
            offset = raw
    except (TypeError, ValueError):
        offset = 0.0
    proof = dpop.proof(jwk, token_url or C.TOKEN_URL, htm='POST',
                       now=time.time() + offset / 1000.0)
    return {
        'Content-Type': 'application/x-www-form-urlencoded',
        'DPoP': proof,
        'Accept': 'application/json',
        'User-Agent': C.UA,
    }


def _oauth_client(auth: object) -> str:
    """续期必须沿用签发时的 client（合并版 CodeArts 凭据会写成 `codearts-agent`）。"""
    item = auth or {}
    value = str(item.get('oauthClient') or item.get('oauth_client') or '').strip()
    return value or C.CLIENT_ID


def _jwt_payload(token: object) -> dict:
    parts = str(token or '').strip().split('.')
    if len(parts) < 2:
        return {}
    try:
        payload = json.loads(dpop.b64url_decode(parts[1]))
    except (ValueError, TypeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _iso_after(seconds: float) -> str:
    stamp = datetime.fromtimestamp(time.time() + seconds, timezone.utc)
    return stamp.strftime('%Y-%m-%dT%H:%M:%SZ')


def _sts_patch(token: dict, current: dict, *, issued_at: float,
               clock_offset_ms: object = None) -> dict:
    cred = token.get('credentials') if isinstance(token, dict) else None
    current = current if isinstance(current, dict) else {}
    if not isinstance(cred, dict) or not cred.get('access_key_id'):
        raise PlatformError('华为云 token 响应缺少凭据', status=502,
                            code='bad_upstream')
    expires_at = sts_expiry(cred.get('expiration'))
    refresh_token = str(token.get('refresh_token')
                        or current.get('refreshToken') or '')
    refresh_expires_at = str(token.get('refresh_expires_at') or '').strip()
    if not refresh_expires_at:
        if refresh_token:
            refresh_expires_at = _iso_after(C.REFRESH_TOKEN_TTL)
        else:
            refresh_expires_at = str(current.get('refreshExpiresAt') or '')
    out: dict[str, Any] = {
        'access': str(cred.get('access_key_id') or ''),
        'secret': str(cred.get('secret_access_key') or ''),
        'securityToken': str(cred.get('security_token') or ''),
        'projectId': str(cred.get('project_id') or current.get('projectId')
                         or ''),
        'expiresAt': (cred.get('expiration') or ''),
        'stsExpiresAt': expires_at,
        'stsIssuedAt': issued_at,
        'refreshToken': refresh_token,
        'refreshExpiresAt': refresh_expires_at,
    }
    id_token = token.get('id_token') if isinstance(token, dict) else None
    if id_token:
        claims = _jwt_payload(id_token)
        user_name = str(claims.get('preferred_username')
                        or claims.get('name') or '').strip()
        subject = str(claims.get('sub') or '').strip()
        if user_name:
            out['userName'] = user_name
            out['idTokenUserName'] = user_name
        if subject:
            out['accountId'] = str(current.get('accountId') or subject)
    offset = significant_clock_offset(clock_offset_ms)
    if offset is not None:
        out['clockOffsetMs'] = offset
    return out


def _record_from_text(text: object) -> dict:
    try:
        payload = json.loads(str(text or '')) if text else None
    except (TypeError, ValueError):
        payload = None
    return payload if isinstance(payload, dict) else {}


def _error_code_from_text(text: object) -> str:
    record = _record_from_text(text)
    code = str(record.get('error_code') or record.get('errorCode')
               or '').strip()
    if code:
        return code
    match = re.search(r'\bSTS5\.\d+\b', str(text or ''))
    return match.group(0) if match else ''


def classify_refresh_error(error_code: object, message: object = '') -> str:
    """华为 STS 刷新错误分类：fatal / concurrent-consumed / transient。"""
    raw_code = str(error_code or '').strip()
    text = str(message or '')
    code = raw_code
    if not code.startswith('STS5.') and code != 'OAUTH_PROFILE_PERSIST_FAILED':
        parsed = _error_code_from_text(code)
        if parsed:
            code = parsed
    if not code:
        code = _error_code_from_text(text)
    if code == 'OAUTH_PROFILE_PERSIST_FAILED':
        return 'fatal'
    if not code.startswith('STS5.'):
        return 'transient'
    if code == 'STS5.1804':
        return 'transient'
    if 'has been used' in text.lower():
        return 'concurrent-consumed'
    return 'fatal'


def _dead_refresh(text: str) -> bool:
    raw = str(text or '')
    code = _error_code_from_text(raw)
    if code == 'STS5.1804':
        return False
    if code.startswith('STS5.'):
        return True
    if re.search(r'STS5\.1804', raw, re.I):
        return False
    # 兼容旧报文（没有结构化 error_code 时按字面量判断）。
    return bool(re.search(
        r'STS5\.1806|ExpiredRefreshToken|invalid refresh token|'
        r'refresh token has been used', raw, re.I))


def _refresh_failure_error(text: str, status: int) -> PlatformError:
    record = _record_from_text(text)
    code = str(record.get('error_code') or record.get('errorCode')
               or _error_code_from_text(text) or '').strip()
    message = (str(record.get('error_msg') or record.get('error_message')
                   or '').strip()
               or gw.body_said(text)
               or f'HTTP {status}')
    kind = classify_refresh_error(code, message)
    if kind in ('fatal', 'concurrent-consumed'):
        return PlatformError(
            'OfficeAce 订阅凭据续期失败：' + message,
            status=401, code='login_expired', payload=text[:400])
    return PlatformError(
        'OfficeAce 订阅凭据续期失败：' + message,
        status=502, code='upstream_error', payload=text[:400])


def _sync_client(proxy: str | None, timeout: float) -> httpx.Client:
    """同步 httpx 客户端：只有确实选了代理才传 `proxy`（空串 = 直连），并禁用环境代理。"""
    selected = str(gw.selected_proxy(proxy) or '').strip()
    kwargs: dict[str, Any] = {
        'timeout': httpx.Timeout(timeout, connect=10),
        'trust_env': False,
    }
    if selected:
        kwargs['proxy'] = selected
    return httpx.Client(**kwargs)


def start_login_sync(*, timeout: float = C.REQUEST_TIMEOUT,
                     proxy: str | None = None,
                     login_context: object = 'personal') -> dict:
    """登记 state 并生成授权页地址（不联网等用户）。"""
    profile = _endpoint_profile(login_context)
    url = _claw_base() + C.STATE_PATH
    try:
        with _sync_client(proxy, timeout) as client:
            response = client.post(
                url, headers={'Content-Type': 'application/json',
                              'Accept': 'application/json',
                              'User-Agent': C.UA})
    except httpx.HTTPError as exc:
        raise gw.network_error(_LABEL, exc) from exc
    payload = gw.json_or_none(response)
    if response.status_code >= 400:
        raise gw.response_error(response, response.text, payload)
    body = unwrap_payload(payload) or {}
    state = str((payload.get('state') if isinstance(payload, dict) else '')
                or body.get('state') or '').strip()
    if not state:
        raise PlatformError('OfficeAce state 登记响应缺少 state', status=502,
                            code='bad_upstream')
    clock_offset_ms = server_clock_skew_ms(response)

    verifier, challenge = dpop.pkce_pair()
    jwk = dpop.generate_jwk()
    params = urllib.parse.urlencode({
        'client_id': profile['client_id'],
        'code_challenge': challenge,
        'code_challenge_method': 'SHA-256',
        'state': state,
        'scope': 'openid',
        'redirect_uri': profile['redirect_uri'],
        'response_type': 'code',
    })
    service = urllib.parse.quote(
        f"{profile['auth_base']}/authui/v1/oauth2/authorize?{params}",
        safe='')
    background = urllib.parse.quote(C.LOGIN_BG_IMAGE_URL, safe='')
    portal = urllib.parse.quote(C.LOGIN_PORTAL_IMAGE_URL, safe='')
    return {
        'state': state,
        'verifier': verifier,
        'jwk': jwk,
        'url': (f"{profile['auth_base']}/authui/login.html?service={service}"
                f'&background_img_url={background}'
                f'&portal_img_url={portal}'),
        'clockOffsetMs': clock_offset_ms,
        'loginContext': profile['context'],
    }


def poll_login_sync(state: str, *, timeout: float = C.REQUEST_TIMEOUT,
                    proxy: str | None = None) -> str:
    """轮询授权码；还没完成返回空串（404 / 空 code 都算「继续等」）。"""
    url = f'{_claw_base()}{C.CODE_PATH}?state={urllib.parse.quote(state)}'
    try:
        with _sync_client(proxy, timeout) as client:
            response = client.get(url, headers={'Accept': 'application/json',
                                                'User-Agent': C.UA})
    except httpx.HTTPError as exc:
        raise gw.network_error(_LABEL, exc) from exc
    if response.status_code >= 400:
        return ''
    payload = gw.json_or_none(response)
    if not isinstance(payload, dict):
        return ''
    code = payload.get('code') or (payload.get('data') or {}).get('code')
    return str(code or '').strip()


def _exchange_code_sync(code: str, verifier: str, jwk: dict, *,
                        timeout: float, proxy: str | None,
                        clock_offset_ms: object = None,
                        login_context: object = 'personal') -> dict:
    profile = _endpoint_profile(login_context)
    token_url = profile['token_url']
    body = _token_body(grant_type='authorization_code', code=code,
                       code_verifier=verifier,
                       client_id=profile['client_id'],
                       redirect_uri=profile['redirect_uri'])

    def send(offset: object) -> httpx.Response:
        headers = _token_headers(jwk, token_url=token_url,
                                 clock_offset_ms=offset)
        try:
            with _sync_client(proxy, timeout) as client:
                return client.post(token_url, headers=headers, content=body)
        except httpx.HTTPError as exc:
            raise gw.network_error('华为云 STS', exc) from exc

    offset = clock_offset_ms
    response = send(offset)
    text = response.text
    skew = server_clock_skew_ms(response)
    if response.status_code >= 400:
        failure = resolve_clock_skew_failure(skew, text)
        if failure and skew is not None and skew != offset:
            offset = skew
            response = send(offset)
            text = response.text
            skew = server_clock_skew_ms(response)
    if response.status_code >= 400:
        failure = resolve_clock_skew_failure(skew, text)
        if failure:
            raise PlatformError(failure['message'], status=400,
                                code=str(failure['code']))
        # 原始响应体只进 payload 供日志/排错，不拼进用户可见文案（与安装版一致）。
        raise PlatformError('授权码交换失败，请重新登录', status=401,
                            code='oauth_token_exchange_failed',
                            payload=str(text or '')[:400])
    try:
        token = json.loads(text)
    except ValueError as exc:
        raise PlatformError('华为云 token 响应不是 JSON', status=502,
                            code='bad_upstream') from exc
    patch = _sts_patch(token, {}, issued_at=time.time(),
                       clock_offset_ms=offset)
    # 显式携带（可为 None）：登录重写账号时覆盖/清除旧观测值。
    patch['clockOffsetMs'] = significant_clock_offset(offset)
    return {**patch, 'codeVerifier': verifier, 'dpopJwk': jwk,
            'oauthClient': profile['client_id'],
            'loginContext': profile['context']}


# ── 权限响应解析 ────────────────────────────────────────────
def unwrap_payload(value: object) -> dict | None:
    if not isinstance(value, dict):
        return None
    if isinstance(value.get('data'), dict):
        return value['data']
    if isinstance(value.get('result'), dict):
        return value['result']
    return value


def _pick_text(record: object, *keys: str) -> str:
    if not isinstance(record, dict):
        return ''
    for key in keys:
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ''


def extract_model_info(payload: object) -> dict | None:
    body = unwrap_payload(payload)
    if not isinstance(body, dict):
        return None
    info = body.get('model_info')
    if isinstance(info, dict):
        return info
    sub = unwrap_payload(body.get('subscription'))
    if isinstance(sub, dict) and isinstance(sub.get('model_info'), dict):
        return sub['model_info']
    return None


def _model_info_fields(info: object) -> dict[str, str]:
    if not isinstance(info, dict):
        return {'modelAppKey': '', 'modelAppSecret': '', 'maasBaseUrl': ''}
    base = _pick_text(info, 'model_api_url_base', 'modelApiUrlBase',
                      'model_api_url', 'modelApiUrl')
    auth = info.get('model_auth_info')
    if not isinstance(auth, dict):
        auth = info.get('modelAuthInfo')
    if not isinstance(auth, dict):
        auth = {}
    key = _pick_text(auth, 'model_app_key', 'modelAppKey',
                     'app_key', 'appKey')
    secret = _pick_text(auth, 'model_app_secret', 'modelAppSecret',
                        'app_secret', 'appSecret')
    return {'modelAppKey': key, 'modelAppSecret': secret,
            'maasBaseUrl': base}


def has_complete_model_info(info: object) -> bool:
    if not isinstance(info, dict):
        return False
    raw = _model_info_fields(info)
    base = raw['maasBaseUrl'] or _pick_text(
        info, 'maasBaseUrl', 'maas_base_url')
    key = raw['modelAppKey'] or _pick_text(
        info, 'modelAppKey', 'model_app_key')
    secret = raw['modelAppSecret'] or _pick_text(
        info, 'modelAppSecret', 'model_app_secret')
    return bool(base and key and secret)


def parse_user_name_from_principal_urn(principal_urn: object) -> str:
    urn = str(principal_urn or '').strip()
    for pattern in (
            r'^iam::[^:]+:user:(.+)$',
            r'^sts::[^:]+:assumed-agency:[^/]+\/(.+)$',
            r'^sts::[^:]+:external-user:[^/]+\/(.+)$'):
        match = re.match(pattern, urn, re.I)
        if match and match.group(1).strip():
            return match.group(1).strip()
    return ''


def extract_permission_identity(value: object) -> dict | None:
    payload = unwrap_payload(value)
    if not payload:
        return None
    account_id = _pick_text(payload, 'account_id', 'accountId')
    principal_id = _pick_text(payload, 'principal_id', 'principalId')
    principal_urn = _pick_text(payload, 'principal_urn', 'principalUrn')
    user_name = parse_user_name_from_principal_urn(principal_urn)
    if not account_id or not principal_id or not principal_urn or not user_name:
        return None
    return {
        'accountId': account_id,
        'principalId': principal_id,
        'principalUrn': principal_urn,
        'userName': user_name,
    }


def _permission_headers(auth: object) -> dict[str, str]:
    item = auth or {}
    headers = {'x-subscription-type': 'v2'}
    token = str(item.get('securityToken') or '').strip()
    if token:
        headers['X-Security-Token'] = token
    project = str(item.get('projectId') or '').strip()
    if project:
        headers['X-Project-ID'] = project
    return headers


def _permission_http_error(label: str, status: int,
                          text: str) -> PlatformError:
    record = _record_from_text(text)
    code = str(record.get('error_code') or record.get('errorCode')
               or '').strip()
    if code == 'AgentArts.11000006':
        message = (_pick_text(record, 'error_msg', 'error_message',
                              'error_reason', 'message')
                   or '账号已被封禁')
        return PlatformError(message, status=403, code='oauth_user_banned',
                             payload=text[:400])
    detail = gw.body_said(text)
    return PlatformError(
        f'{label}：HTTP {status}' + (f'：{detail}' if detail else ''),
        status=401 if status in (401, 403) else 502,
        code='login_expired' if status in (401, 403) else 'upstream_error',
        payload=text[:400])


def _permission_sync(auth: dict, *, timeout: float,
                     proxy: str | None) -> dict:
    headers = _permission_headers(auth)
    url = _claw_base() + C.PERMISSION_PATH
    signed = signer.sdk_sign('GET', url, headers, b'',
                             access_key=str(auth.get('access') or ''),
                             secret_key=str(auth.get('secret') or ''))
    signed['User-Agent'] = C.UA
    try:
        with _sync_client(proxy, timeout) as client:
            response = client.get(url, headers=signed)
    except httpx.HTTPError as exc:
        raise gw.network_error('OfficeAce 权限校验', exc) from exc
    if response.status_code >= 400:
        raise _permission_http_error('华为云权限校验失败',
                                     response.status_code, response.text)
    payload = gw.json_or_none(response)
    return _permission_fields(payload)


def _permission_fields(payload: object) -> dict:
    identity = extract_permission_identity(payload)
    fields = _model_info_fields(extract_model_info(payload))
    return {
        'modelAppKey': fields['modelAppKey'],
        'modelAppSecret': fields['modelAppSecret'],
        'maasBaseUrl': fields['maasBaseUrl'],
        # 与客户端一致：身份三要素齐全才算身份，半截字段不覆盖 token 里的兜底值。
        'accountId': identity['accountId'] if identity else '',
        'principalId': identity['principalId'] if identity else '',
        'principalUrn': identity['principalUrn'] if identity else '',
        'userName': identity['userName'] if identity else '',
    }


def _subscribe_body(promotion_code: object = None) -> bytes:
    code = str(promotion_code or '').strip()
    payload = {'promotion_code': code} if code else {}
    return json.dumps(payload, separators=(',', ':')).encode('utf-8')


def _subscribe_http_error(status: int, text: str) -> PlatformError:
    record = _record_from_text(text)
    code = str(record.get('error_code') or record.get('errorCode')
               or '').strip()
    if code in C.PROMOTION_CODE_ERROR_CODES:
        message = (C.PROMOTION_CODE_ERROR_MESSAGES.get(code)
                   or '邀请码无效，请重新输入')
        return PlatformError(message, status=400,
                             code='need_promotion_code', payload=text[:400])
    detail = gw.body_said(text)
    return PlatformError(
        f'接入模型失败：HTTP {status}' + (f'：{detail}' if detail else ''),
        status=502, code='upstream_error', payload=text[:400])


def _subscribe_sync(auth: dict, *, timeout: float, proxy: str | None,
                    promotion_code: object = None) -> dict:
    """「接入模型」：让云端给这账号补发 model_info（**写操作**，幂等）。"""
    url = _claw_base() + C.CLIENT_SUBSCRIPTION_PATH
    body = _subscribe_body(promotion_code)
    headers = {'content-type': 'application/json;charset=utf8',
               'x-subscription-type': 'v2',
               'x-security-token': str(auth.get('securityToken') or '')}
    if auth.get('projectId'):
        headers['x-project-id'] = str(auth['projectId'])
    signed = signer.sdk_sign('POST', url, headers, body,
                             access_key=str(auth.get('access') or ''),
                             secret_key=str(auth.get('secret') or ''))
    signed['User-Agent'] = C.UA
    try:
        with _sync_client(proxy, timeout) as client:
            response = client.post(url, headers=signed, content=body)
    except httpx.HTTPError as exc:
        raise gw.network_error('OfficeAce 接入模型', exc) from exc
    if response.status_code >= 400:
        raise _subscribe_http_error(response.status_code, response.text)
    return _permission_fields(gw.json_or_none(response))


# ── IAMv3 凭据 / project_id 解析 ───────────────────────────
def _iam_v3_parts(auth: object) -> tuple[str, bytes, dict[str, str]]:
    item = auth or {}
    url = (_env_text('OFFICE_CLAW_IAM_SECURITY_TOKEN_URL')
           or _env_text('OFFICE_CLAW_CAS_IAM_SECURITY_TOKEN_URL')
           or C.IAM_SECURITY_TOKEN_URL)
    body = json.dumps({
        'auth': {
            'identity': {
                'methods': ['token'],
                'token': {
                    'duration_seconds': C.IAM_V3_CREDENTIAL_DURATION_SECONDS,
                },
            },
        },
    }, separators=(',', ':')).encode('utf-8')
    headers = {
        'Content-Type': 'application/json;charset=utf8',
        'X-Security-Token': str(item.get('securityToken') or ''),
    }
    signed = signer.sdk_sign(
        'POST', url, headers, body,
        access_key=str(item.get('access') or ''),
        secret_key=str(item.get('secret') or ''))
    return url, body, signed


def _parse_iam_v3_payload(payload: object, auth: object) -> dict | None:
    body = unwrap_payload(payload)
    credential = body.get('credential') if isinstance(body, dict) else None
    if not isinstance(credential, dict):
        return None
    access = _pick_text(credential, 'access')
    secret = _pick_text(credential, 'secret')
    security_token = _pick_text(credential, 'securitytoken',
                                'security_token', 'securityToken')
    expires_at = _pick_text(credential, 'expires_at', 'expiresAt')
    if not access or not secret or not security_token:
        return None
    item = auth or {}
    expires_at = expires_at or str(item.get('expiresAt') or '')
    out: dict[str, Any] = {
        'access': access,
        'secret': secret,
        'securityToken': security_token,
        'expiresAt': expires_at,
        'projectId': str(item.get('projectId') or ''),
    }
    expiry = sts_expiry(expires_at)
    if expiry:
        out['stsExpiresAt'] = expiry
    return out


def fetch_iam_v3_sync(auth: object, *,
                      timeout: float = C.SUBSCRIPTION_TIMEOUT,
                      proxy: str | None = None) -> dict | None:
    """best-effort：用 IAMv5 临时凭据换一份 IAMv3 临时凭据。"""
    item = auth or {}
    if not (str(item.get('access') or '').strip()
            and str(item.get('secret') or '').strip()
            and str(item.get('securityToken') or '').strip()):
        return None
    try:
        url, body, headers = _iam_v3_parts(item)
        with _sync_client(proxy, timeout) as client:
            response = client.post(url, headers=headers, content=body)
        if response.status_code < 200 or response.status_code >= 300:
            return None
        return _parse_iam_v3_payload(gw.json_or_none(response), item)
    except Exception:  # noqa: BLE001 —— best-effort，不阻断登录 / 续期
        return None


async def fetch_iam_v3(auth: object, *, proxy: str | None = None,
                       timeout: float = C.SUBSCRIPTION_TIMEOUT
                       ) -> dict | None:
    """`fetch_iam_v3_sync` 的异步版本；失败同样返回 None。"""
    item = auth or {}
    if not (str(item.get('access') or '').strip()
            and str(item.get('secret') or '').strip()
            and str(item.get('securityToken') or '').strip()):
        return None
    try:
        url, body, headers = _iam_v3_parts(item)
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=gw.selected_proxy(proxy), lane=_LANE) as client:
            response = await client.post(url, headers=headers, content=body)
        if response.status_code < 200 or response.status_code >= 300:
            return None
        payload = json.loads(response.text) if response.text else None
        return _parse_iam_v3_payload(payload, item)
    except Exception:  # noqa: BLE001
        return None


_REGION_RE = re.compile(r'(?:^|\.)([a-z]{2}-[a-z0-9]+-\d+)(?:\.|$)', re.I)


def _extract_region(url: object) -> str:
    raw = str(url or '').strip()
    if not raw:
        return ''
    parsed = urllib.parse.urlsplit(raw)
    host = parsed.netloc or parsed.path or raw
    match = _REGION_RE.search(host)
    return match.group(1) if match else ''


def resolve_target_region() -> str:
    env_region = _env_text('AOM_REGION')
    if env_region:
        return env_region
    base = _env_text('HUAWEI_CLAW_URL') or C.CLAW_BASE
    return _extract_region(base) or C.REGION


def resolve_enterprise_region_id() -> str:
    explicit = _env_text('OFFICE_CLAW_ENTERPRISE_REGION_ID')
    if explicit:
        return explicit
    env_region = _env_text('AOM_REGION')
    if env_region:
        return env_region
    center = (_env_text('OFFICE_CLAW_ENTERPRISE_CENTER_URL')
              or C.ENTERPRISE_CENTER_BASE)
    return _extract_region(center) or 'cn-southwest-2'


def _keystone_base() -> str:
    return _strip_slash(_env_text('IAM_URL')) or C.IAM_KEYSTONE_BASE


def _fetch_projects_sync(region: str, access: str, secret: str,
                         security_token: str, *, timeout: float,
                         proxy: str | None) -> list[dict]:
    url = _keystone_base() + C.IAM_PROJECTS_PATH
    headers: dict[str, str] = {}
    if security_token:
        headers['X-Security-Token'] = security_token
    signed = signer.sdk_sign('GET', url, headers, b'',
                             access_key=access, secret_key=secret)
    try:
        with _sync_client(proxy, timeout) as client:
            response = client.get(url, headers=signed)
    except Exception:  # noqa: BLE001
        return []
    if response.status_code < 200 or response.status_code >= 300:
        return []
    payload = gw.json_or_none(response)
    rows = payload.get('projects') if isinstance(payload, dict) else None
    out: list[dict] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        ident = _pick_text(row, 'id')
        name = _pick_text(row, 'name')
        enabled = row.get('enabled')
        if ident and name:
            out.append({'id': ident, 'name': name,
                        'enabled': enabled if isinstance(enabled, bool)
                        else None})
    return out


def _match_project(projects: list[dict], region: str) -> str:
    for project in projects:
        if (project.get('name') == region and project.get('id')
                and project.get('enabled') is not False):
            return str(project['id'])
    return ''


def _probe_vpc_auto_create_project_sync(region: str, access: str,
                                        secret: str, security_token: str,
                                        *, timeout: float,
                                        proxy: str | None) -> None:
    url = f'https://vpc.{region}.myhuaweicloud.com{C.VPC_PORTS_PATH}'
    headers: dict[str, str] = {
        'Content-Type': 'application/json;charset=utf8'}
    if security_token:
        headers['X-Security-Token'] = security_token
    body = json.dumps({
        'port': {'network_id': '00000000-0000-0000-0000-000000000000'},
    }, separators=(',', ':')).encode('utf-8')
    signed = signer.sdk_sign('POST', url, headers, body,
                             access_key=access, secret_key=secret)
    try:
        with _sync_client(proxy, timeout) as client:
            client.post(url, headers=signed, content=body)
    except Exception:  # noqa: BLE001 —— 规避手段，失败不影响主流程
        return


def resolve_project_id_sync(auth: object, v3_credential: object = None, *,
                            timeout: float = C.REQUEST_TIMEOUT,
                            proxy: str | None = None) -> str:
    """凭据里缺 `project_id` 时，从 IAM keystone 补查（必要时用 VPC 触发创建）。"""
    item = auth or {}
    access = str(item.get('access') or '').strip()
    secret = str(item.get('secret') or '').strip()
    security_token = str(item.get('securityToken') or '').strip()
    if not access or not secret or not security_token:
        return ''
    region = resolve_target_region()
    first = _match_project(
        _fetch_projects_sync(region, access, secret, security_token,
                             timeout=timeout, proxy=proxy),
        region)
    if first:
        return first
    v3 = v3_credential if isinstance(v3_credential, dict) else {}
    probe_access = str(v3.get('access') or access)
    probe_secret = str(v3.get('secret') or secret)
    probe_token = str(v3.get('securityToken') or security_token)
    _probe_vpc_auto_create_project_sync(
        region, probe_access, probe_secret, probe_token,
        timeout=timeout, proxy=proxy)
    return _match_project(
        _fetch_projects_sync(region, access, secret, security_token,
                             timeout=timeout, proxy=proxy),
        region)


# ── 企业版两步鉴权 / 订阅 ──────────────────────────────────
class _EnterpriseLoginFailure(Exception):
    def __init__(self, message: str, error_code: str = '',
                 status: int | None = None, error_msg: str = '') -> None:
        super().__init__(message)
        self.message = str(message)
        self.error_code = str(error_code or '')
        self.status = status
        self.error_msg = str(error_msg or '')


def _enterprise_center_base() -> str:
    return (_strip_slash(_env_text('OFFICE_CLAW_ENTERPRISE_CENTER_URL'))
            or C.ENTERPRISE_CENTER_BASE)


def _enterprise_auth_path() -> str:
    return _env_text('OFFICE_CLAW_ENTERPRISE_AUTH_PATH') or C.ENTERPRISE_AUTH_PATH


def _enterprise_token_path() -> str:
    return (_env_text('OFFICE_CLAW_ENTERPRISE_TOKEN_PATH')
            or C.ENTERPRISE_TOKEN_PATH)


def normalize_cell_host(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    trimmed = raw.strip().rstrip('/')
    if not trimmed or len(trimmed) > 253:
        return None
    if re.search(r'\s', trimmed):
        return None
    candidate = (trimmed if re.match(r'^[^:/?#]+://', trimmed)
                 else f'https://{trimmed}')
    try:
        parsed = urllib.parse.urlsplit(candidate)
        _ = parsed.port
    except ValueError:
        return None
    if parsed.scheme not in ('http', 'https'):
        return None
    if not parsed.hostname or parsed.username or parsed.password:
        return None
    if parsed.query or parsed.fragment:
        return None
    if parsed.path not in ('', '/'):
        return None
    return parsed.netloc.lower()


def _enterprise_failure(step: str, status: int, text: str
                        ) -> _EnterpriseLoginFailure:
    record = _record_from_text(text)
    code = _pick_text(record, 'error_code', 'errorCode')
    error_msg = _pick_text(record, 'error_msg', 'error_message',
                           'errorMsg', 'message')
    suffix = f' {code}' if code else ''
    detail = f'：{error_msg}' if error_msg else ''
    return _EnterpriseLoginFailure(
        f'企业版鉴权第 {step} 步失败（HTTP {status}{suffix}{detail}）',
        code, status, error_msg)


def _friendly_enterprise_message(exc: _EnterpriseLoginFailure) -> str:
    if (exc.error_code == 'AgentArts.11000013' or exc.status == 404
            or (exc.status is not None and exc.status >= 500)):
        return '企业版账号未开通，请联系企业管理员开通'
    if exc.status == 0:
        return '网络连接失败，请检查网络后重试'
    if (exc.error_code == 'APIG.0602'
            or re.search(r'security token has expired|token (?:has )?expired',
                         exc.error_msg, re.I)):
        return '登录凭证已过期，请重新登录'
    if exc.status in (401, 403):
        return '登录凭证校验未通过，请重新登录'
    return '企业版登录失败，请重新登录'


def _enterprise_platform_error(exc: _EnterpriseLoginFailure) -> PlatformError:
    return PlatformError(_friendly_enterprise_message(exc), status=401,
                         code='oauth_enterprise_login_failed',
                         payload={'status': exc.status,
                                  'error_code': exc.error_code})


def _enterprise_auth_credential(auth: object) -> dict[str, str] | None:
    item = auth or {}
    cred = {
        'access': str(item.get('access') or '').strip(),
        'secret': str(item.get('secret') or '').strip(),
        'securityToken': str(item.get('securityToken') or '').strip(),
    }
    if not all(cred.values()):
        return None
    return cred


def _enterprise_required(payload: dict, key: str, message: str) -> str:
    value = _pick_text(payload, key)
    if not value:
        raise _EnterpriseLoginFailure(message)
    return value


def _enterprise_parse_session(payload: object, step1: dict,
                              cell_override: str | None) -> dict:
    if not isinstance(payload, dict):
        raise _EnterpriseLoginFailure('企业版鉴权第 2 步响应不是对象')
    expires = payload.get('expires_in')
    if isinstance(expires, bool) or not isinstance(expires, (int, float)):
        raise _EnterpriseLoginFailure('企业版鉴权响应缺少或非法的 expires_in')
    expires_in = float(expires)
    if not math.isfinite(expires_in) or expires_in <= 0:
        raise _EnterpriseLoginFailure('企业版鉴权响应缺少或非法的 expires_in')
    credential = _enterprise_required(
        payload, 'credential', '企业版鉴权响应缺少 credential')
    user_id = _enterprise_required(
        payload, 'user_id', '企业版鉴权响应缺少 user_id')
    application_id = _enterprise_required(
        payload, 'application_id', '企业版鉴权响应缺少 application_id')
    domain_id = _enterprise_required(
        payload, 'domain_id', '企业版鉴权响应缺少 domain_id')
    user_name = _enterprise_required(
        payload, 'user_name', '企业版鉴权响应缺少 user_name')
    cell_host = (cell_override
                 or normalize_cell_host(_pick_text(payload, 'cell_host'))
                 or normalize_cell_host(step1.get('cell_host'))
                 or str(step1.get('cell_host') or ''))
    return {
        'credential': credential,
        'expiresAt': _iso_after(expires_in),
        'cellHost': cell_host,
        'applicationId': application_id,
        'domainId': domain_id,
        'iamUserId': user_id,
        'userName': user_name,
    }


def _enterprise_cell_override() -> str | None:
    raw = _env_text('OFFICE_CLAW_ENTERPRISE_CELL_HOST')
    if not raw:
        return None
    normalized = normalize_cell_host(raw)
    if not normalized:
        raise _EnterpriseLoginFailure(
            '环境变量 OFFICE_CLAW_ENTERPRISE_CELL_HOST 非法（只接受 host 或 host:port）')
    return normalized


def _enterprise_timeout(timeout: float) -> float:
    try:
        value = float(timeout)
    except (TypeError, ValueError):
        return C.ENTERPRISE_TIMEOUT
    if not math.isfinite(value) or value <= 0:
        return C.ENTERPRISE_TIMEOUT
    return min(value, C.ENTERPRISE_TIMEOUT)


def _enterprise_login_sync(auth: object, *, timeout: float,
                           proxy: str | None) -> dict:
    credential = _enterprise_auth_credential(auth)
    if not credential:
        raise PlatformError('企业版登录缺少 IAM 凭证，请重新登录', status=401,
                            code='oauth_enterprise_login_failed')
    # 配错覆盖值必须在发请求前报错（属于配置问题，不是服务端返回非法）。
    override = _enterprise_cell_override()
    company_base = _enterprise_center_base()
    url = company_base + _enterprise_auth_path()
    region = resolve_enterprise_region_id()
    body = b'{}'

    def send(cred: dict[str, str]) -> tuple[httpx.Response, str]:
        headers = signer.v11_sign(
            'POST', url, body, access_key=cred['access'],
            secret_key=cred['secret'], security_token=cred['securityToken'],
            region=region, service=C.SERVICE, subscription_type=False)
        try:
            with _sync_client(proxy, timeout) as client:
                response = client.post(url, headers=headers, content=body)
        except Exception as exc:  # noqa: BLE001 —— 网络/超时统一归类
            raise _EnterpriseLoginFailure(
                f'企业版鉴权第 1 步请求失败（网络/超时）：{exc}', '', 0
            ) from exc
        return response, response.text

    response, text = send(credential)
    if response.status_code in (401, 403):
        v3 = fetch_iam_v3_sync(auth, timeout=timeout, proxy=proxy)
        if v3:
            response, text = send({
                'access': str(v3.get('access') or ''),
                'secret': str(v3.get('secret') or ''),
                'securityToken': str(v3.get('securityToken') or ''),
            })
    if response.status_code < 200 or response.status_code >= 300:
        raise _enterprise_failure('1', response.status_code, text)
    try:
        payload = json.loads(text) if text else None
    except ValueError as exc:
        raise _EnterpriseLoginFailure('企业版鉴权第 1 步响应不是合法 JSON') from exc
    if not isinstance(payload, dict):
        raise _EnterpriseLoginFailure('企业版鉴权第 1 步响应不是对象')
    cell_host = _enterprise_required(
        payload, 'cell_host', '企业版鉴权响应缺少 cell_host')
    auth_code = _enterprise_required(
        payload, 'center_cell_auth_code',
        '企业版鉴权响应缺少 center_cell_auth_code')
    session_id = _enterprise_required(
        payload, 'center_cell_session_id',
        '企业版鉴权响应缺少 center_cell_session_id')
    step1 = {
        'cell_host': cell_host,
        'center_cell_auth_code': auth_code,
        'center_cell_session_id': session_id,
    }
    final_cell = override or normalize_cell_host(cell_host)
    if not final_cell:
        raise _EnterpriseLoginFailure('企业版鉴权返回的 cell_host 非法')
    token_url = f'https://{final_cell}{_enterprise_token_path()}'
    step2_body = json.dumps({
        'center_cell_auth_code': auth_code,
        'center_cell_session_id': session_id,
    }, separators=(',', ':')).encode('utf-8')
    try:
        with _sync_client(proxy, timeout) as client:
            step2_response = client.post(
                token_url, headers={'Content-Type': 'application/json'},
                content=step2_body)
    except Exception as exc:  # noqa: BLE001 —— 网络/超时统一归类
        raise _EnterpriseLoginFailure(
            f'企业版鉴权第 2 步请求失败（网络/超时）：{exc}', '', 0
        ) from exc
    step2_text = step2_response.text
    if step2_response.status_code < 200 or step2_response.status_code >= 300:
        raise _enterprise_failure('2', step2_response.status_code, step2_text)
    try:
        step2_payload = json.loads(step2_text) if step2_text else None
    except ValueError as exc:
        raise _EnterpriseLoginFailure('企业版鉴权第 2 步响应不是合法 JSON') from exc
    return _enterprise_parse_session(step2_payload, step1, override)


def _enterprise_subscription_url(session: dict) -> str:
    base = _strip_slash(_env_text('OFFICE_CLAW_RESOURCE_API_BASE_URL'))
    path = (_env_text('OFFICE_CLAW_ENTERPRISE_SUBSCRIPTION_PATH')
            or C.ENTERPRISE_SUBSCRIPTION_PATH)
    if base:
        return base + path
    return f"https://{session.get('cellHost')}{path}"


def _enterprise_subscription_headers(session: dict) -> dict[str, str]:
    return {
        'Authorization': f"OfficeAceToken {session.get('credential') or ''}",
        'X-Application-Id': str(session.get('applicationId') or ''),
        'X-User-Id': str(session.get('iamUserId') or ''),
        'Accept': 'application/json',
    }


def parse_enterprise_model_infos(payload: object) -> dict:
    body = payload
    if isinstance(payload, dict) and isinstance(payload.get('data'), dict):
        body = payload['data']
    rows = body.get('model_infos') if isinstance(body, dict) else None
    if not isinstance(rows, list) or not rows:
        return {}
    entry = rows[0]
    if not isinstance(entry, dict):
        return {}
    info = _model_info_fields(entry)
    if not has_complete_model_info(entry):
        return {}
    return info


def _fetch_enterprise_subscription_sync(session: dict, *, timeout: float,
                                        proxy: str | None) -> dict:
    try:
        url = _enterprise_subscription_url(session)
        with _sync_client(proxy, timeout) as client:
            response = client.get(url,
                                  headers=_enterprise_subscription_headers(session))
        if response.status_code < 200 or response.status_code >= 300:
            return {}
        payload = unwrap_payload(gw.json_or_none(response))
        return parse_enterprise_model_infos(payload)
    except Exception:  # noqa: BLE001 —— 拉不到不能挡登录
        return {}


async def run_enterprise_login(auth: object, *, proxy: str | None = None,
                               timeout: float = C.ENTERPRISE_TIMEOUT) -> dict:
    """异步两步鉴权（续期用）；失败抛带友好文案的 PlatformError。"""
    credential = _enterprise_auth_credential(auth)
    if not credential:
        raise PlatformError('企业版登录缺少 IAM 凭证，请重新登录', status=401,
                            code='oauth_enterprise_login_failed')
    url = _enterprise_center_base() + _enterprise_auth_path()
    region = resolve_enterprise_region_id()
    body = b'{}'

    async def send(cred: dict[str, str]) -> tuple[httpx.Response, str]:
        headers = signer.v11_sign(
            'POST', url, body, access_key=cred['access'],
            secret_key=cred['secret'], security_token=cred['securityToken'],
            region=region, service=C.SERVICE, subscription_type=False)
        try:
            async with config.http_client(
                    httpx.Timeout(timeout, connect=10),
                    proxy=gw.selected_proxy(proxy), lane=_LANE) as client:
                response = await client.post(url, headers=headers, content=body)
        except Exception as exc:  # noqa: BLE001 —— 网络/超时统一归类
            raise _EnterpriseLoginFailure(
                f'企业版鉴权第 1 步请求失败（网络/超时）：{exc}', '', 0
            ) from exc
        return response, response.text

    try:
        override = _enterprise_cell_override()
        response, text = await send(credential)
        if response.status_code in (401, 403):
            v3 = await fetch_iam_v3(auth, proxy=proxy, timeout=timeout)
            if v3:
                response, text = await send({
                    'access': str(v3.get('access') or ''),
                    'secret': str(v3.get('secret') or ''),
                    'securityToken': str(v3.get('securityToken') or ''),
                })
        if response.status_code < 200 or response.status_code >= 300:
            raise _enterprise_failure('1', response.status_code, text)
        try:
            payload = json.loads(text) if text else None
        except ValueError as exc:
            raise _EnterpriseLoginFailure(
                '企业版鉴权第 1 步响应不是合法 JSON') from exc
        if not isinstance(payload, dict):
            raise _EnterpriseLoginFailure('企业版鉴权第 1 步响应不是对象')
        cell_host = _enterprise_required(
            payload, 'cell_host', '企业版鉴权响应缺少 cell_host')
        auth_code = _enterprise_required(
            payload, 'center_cell_auth_code',
            '企业版鉴权响应缺少 center_cell_auth_code')
        session_id = _enterprise_required(
            payload, 'center_cell_session_id',
            '企业版鉴权响应缺少 center_cell_session_id')
        step1 = {'cell_host': cell_host}
        final_cell = override or normalize_cell_host(cell_host)
        if not final_cell:
            raise _EnterpriseLoginFailure('企业版鉴权返回的 cell_host 非法')
        token_url = f'https://{final_cell}{_enterprise_token_path()}'
        step2_body = json.dumps({
            'center_cell_auth_code': auth_code,
            'center_cell_session_id': session_id,
        }, separators=(',', ':')).encode('utf-8')
        try:
            async with config.http_client(
                    httpx.Timeout(timeout, connect=10),
                    proxy=gw.selected_proxy(proxy), lane=_LANE) as client:
                step2_response = await client.post(
                    token_url, headers={'Content-Type': 'application/json'},
                    content=step2_body)
        except Exception as exc:  # noqa: BLE001 —— 网络/超时统一归类
            raise _EnterpriseLoginFailure(
                f'企业版鉴权第 2 步请求失败（网络/超时）：{exc}', '', 0
            ) from exc
        step2_text = step2_response.text
        if (step2_response.status_code < 200
                or step2_response.status_code >= 300):
            raise _enterprise_failure('2', step2_response.status_code,
                                      step2_text)
        try:
            payload2 = json.loads(step2_text) if step2_text else None
        except ValueError as exc:
            raise _EnterpriseLoginFailure(
                '企业版鉴权第 2 步响应不是合法 JSON') from exc
        return _enterprise_parse_session(payload2, step1, override)
    except _EnterpriseLoginFailure as exc:
        raise _enterprise_platform_error(exc) from exc


async def fetch_enterprise_subscription(session: object, *, proxy: str | None = None,
                                        timeout: float = C.ENTERPRISE_TIMEOUT
                                        ) -> dict:
    item = session if isinstance(session, dict) else {}
    try:
        url = _enterprise_subscription_url(item)
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=gw.selected_proxy(proxy), lane=_LANE) as client:
            response = await client.get(
                url, headers=_enterprise_subscription_headers(item))
        if response.status_code < 200 or response.status_code >= 300:
            return {}
        payload = unwrap_payload(json.loads(response.text) if response.text
                                 else None)
        return parse_enterprise_model_infos(payload)
    except Exception:  # noqa: BLE001
        return {}


def finish_login_sync(code: str, verifier: str, jwk: dict, *,
                      timeout: float = C.REQUEST_TIMEOUT,
                      proxy: str | None = None,
                      clock_offset_ms: object = None,
                      login_context: object = 'personal') -> dict:
    """授权码 → STS → 权限 / 企业订阅 → IAMv3 → project_id。"""
    context = normalize_login_context(login_context)
    cred = _exchange_code_sync(
        code, verifier, jwk, timeout=timeout, proxy=proxy,
        clock_offset_ms=clock_offset_ms, login_context=context)
    context = normalize_login_context(cred.get('loginContext') or context)
    merged: dict[str, Any] = dict(cred)
    enterprise_timeout = _enterprise_timeout(timeout)
    if context == 'enterprise':
        try:
            session = _enterprise_login_sync(merged, timeout=enterprise_timeout,
                                             proxy=proxy)
        except _EnterpriseLoginFailure as exc:
            raise _enterprise_platform_error(exc) from exc
        sub_fields = _fetch_enterprise_subscription_sync(
            session, timeout=enterprise_timeout, proxy=proxy)
        merged.update({
            'accountId': str(session.get('domainId')
                             or merged.get('accountId') or ''),
            'principalId': str(session.get('iamUserId') or ''),
            'userName': str(session.get('userName')
                            or merged.get('userName') or ''),
            'enterpriseSession': session,
            'loginContext': 'enterprise',
        })
        for key, value in sub_fields.items():
            if value:
                merged[key] = value
    else:
        info: dict = {}
        try:
            info = _permission_sync(merged, timeout=timeout, proxy=proxy)
        except PlatformError as exc:
            if exc.code == 'oauth_user_banned':
                raise
            info = {}
        for key, value in (info or {}).items():
            if value:
                merged[key] = value
        if not has_complete_model_info(merged):
            # 权限接口没给完整 model_info ⇒ 自动「接入模型」一次。
            try:
                sub = _subscribe_sync(merged, timeout=timeout, proxy=proxy)
            except PlatformError:
                sub = {}
            for key, value in (sub or {}).items():
                if value:
                    merged[key] = value

    v3 = fetch_iam_v3_sync(merged, timeout=enterprise_timeout, proxy=proxy)
    if v3:
        merged['credentialV3'] = v3
    if not str(merged.get('projectId') or '').strip():
        resolved = resolve_project_id_sync(merged, v3, timeout=timeout,
                                           proxy=proxy)
        if resolved:
            merged['projectId'] = resolved
    return merged


# ── 运行期续期（异步）──────────────────────────────────────
async def refresh_sts(auth: object, *, proxy: str | None = None,
                      timeout: float = C.SUBSCRIPTION_TIMEOUT) -> dict:
    """用 `refresh_token` 换一份新 STS；**一次性轮换**，调用方须先落盘再使用。"""
    item = auth or {}
    refresh = str(item.get('refreshToken') or '').strip()
    jwk = item.get('dpopJwk')
    if not refresh or not isinstance(jwk, dict):
        raise PlatformError('该账号不支持续期（缺少 refresh token / DPoP 私钥），'
                            '请重新走网页登录', status=401,
                            code='login_expired')
    profile = _endpoint_profile(item.get('loginContext'))
    token_url = profile['token_url']
    oauth_client = _oauth_client(item)
    fields = {'grant_type': 'refresh_token', 'refresh_token': refresh,
              'client_id': oauth_client}
    if oauth_client == 'codearts-agent':
        verifier = str(item.get('codeVerifier') or '').strip()
        if not verifier:
            raise PlatformError('该凭据缺少 PKCE verifier，请重新登录', status=401,
                                code='login_expired')
        fields['code_verifier'] = verifier
    body = _token_body(**fields)

    async def send(offset: object) -> httpx.Response:
        headers = _token_headers(jwk, token_url=token_url,
                                 clock_offset_ms=offset)
        try:
            async with config.http_client(
                    httpx.Timeout(timeout, connect=10),
                    proxy=gw.selected_proxy(proxy), lane=_LANE) as client:
                return await client.post(token_url, headers=headers,
                                         content=body)
        except httpx.HTTPError as exc:
            raise gw.network_error('华为云 STS', exc) from exc

    offset = item.get('clockOffsetMs')
    response = await send(offset)
    text = response.text
    skew = server_clock_skew_ms(response)
    if response.status_code >= 400:
        code = _error_code_from_text(text)
        if code == 'STS5.1804' and skew is not None and skew != offset:
            offset = skew
            response = await send(offset)
            text = response.text
            skew = server_clock_skew_ms(response)
    if response.status_code >= 400:
        raise _refresh_failure_error(text or f'HTTP {response.status_code}',
                                     response.status_code)
    try:
        token = json.loads(text)
    except ValueError as exc:
        raise PlatformError('华为云 token 响应不是 JSON', status=502,
                            code='bad_upstream') from exc
    observed = server_clock_skew_ms(response)
    if observed is not None:
        # 成功响应的 Date 头是最新观测：<1s 视为无偏差（用户可能已校准时钟），清除旧值。
        final_offset = significant_clock_offset(observed)
    else:
        final_offset = significant_clock_offset(offset)
    patch = _sts_patch(token, item, issued_at=time.time(),
                       clock_offset_ms=final_offset)
    # 显式携带（可为 None）：调用方据此覆盖 / 清除旧偏移。
    patch['clockOffsetMs'] = final_offset
    return patch


async def fetch_permission(auth: object, *, proxy: str | None = None,
                           timeout: float = C.SUBSCRIPTION_TIMEOUT) -> dict:
    """读一次权限接口 → MaaS 的 appKey/appSecret + 身份信息（只读）。"""
    cred = _sts(auth)
    headers = _permission_headers(cred)
    url = _claw_base() + C.PERMISSION_PATH
    signed = signer.sdk_sign('GET', url, headers, b'',
                             access_key=cred['access'],
                             secret_key=cred['secret'])
    signed['User-Agent'] = C.UA
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=gw.selected_proxy(proxy), lane=_LANE) as client:
            response = await client.get(url, headers=signed)
    except httpx.HTTPError as exc:
        raise gw.network_error('OfficeAce 权限校验', exc) from exc
    if response.status_code >= 400:
        raise _permission_http_error(
            '权限校验失败', response.status_code, response.text)
    return _permission_fields(gw.json_or_none(response))


async def subscribe_client_model_info(auth: object, *, proxy: str | None = None,
                                      timeout: float = C.SUBSCRIPTION_TIMEOUT,
                                      promotion_code: object = None
                                      ) -> dict:
    """「接入模型」的异步版本（**写操作**，只在确实缺 model_info 时调用）。"""
    cred = _sts(auth)
    url = _claw_base() + C.CLIENT_SUBSCRIPTION_PATH
    body = _subscribe_body(promotion_code)
    headers = {'content-type': 'application/json;charset=utf8',
               'x-subscription-type': 'v2',
               'x-security-token': cred['token']}
    if cred['projectId']:
        headers['x-project-id'] = cred['projectId']
    signed = signer.sdk_sign('POST', url, headers, body,
                             access_key=cred['access'],
                             secret_key=cred['secret'])
    signed['User-Agent'] = C.UA
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=gw.selected_proxy(proxy), lane=_LANE) as client:
            response = await client.post(url, headers=signed, content=body)
    except httpx.HTTPError as exc:
        raise gw.network_error('OfficeAce 接入模型', exc) from exc
    if response.status_code >= 400:
        raise _subscribe_http_error(response.status_code, response.text)
    return _permission_fields(gw.json_or_none(response))


async def refresh_derived(auth: object, *, proxy: str | None = None,
                          timeout: float = C.SUBSCRIPTION_TIMEOUT) -> dict:
    """STS 落盘后的 best-effort 派生刷新：IAMv3 / 模型凭据 / 企业会话。

    返回要补写的账号字段；任何一步失败都不抛，保留旧值。
    """
    item = auth if isinstance(auth, dict) else {}
    patch: dict[str, Any] = {}
    ent_timeout = _enterprise_timeout(timeout)
    v3 = await fetch_iam_v3(item, proxy=proxy, timeout=ent_timeout)
    if v3:
        patch['credentialV3'] = v3
    session = item.get('enterpriseSession')
    if isinstance(session, dict):
        expiry = sts_expiry(session.get('expiresAt'))
        due = (not expiry
               or expiry - time.time() <= C.ENTERPRISE_SESSION_REFRESH_THRESHOLD)
        if due:
            refreshed: dict | None = None
            try:
                refreshed = await run_enterprise_login(
                    item, proxy=proxy, timeout=ent_timeout)
            except Exception:  # noqa: BLE001 —— 失败保留旧会话
                refreshed = None
            if refreshed:
                patch['enterpriseSession'] = refreshed
                if refreshed.get('domainId'):
                    patch['accountId'] = str(refreshed['domainId'])
                if refreshed.get('iamUserId'):
                    patch['principalId'] = str(refreshed['iamUserId'])
                if refreshed.get('userName'):
                    patch['userName'] = str(refreshed['userName'])
                sub = await fetch_enterprise_subscription(
                    refreshed, proxy=proxy, timeout=ent_timeout)
                if sub:
                    patch.update(sub)
    else:
        try:
            personal_timeout = min(float(timeout),
                                   C.MODEL_INFO_REFRESH_TIMEOUT)
        except (TypeError, ValueError):
            personal_timeout = C.MODEL_INFO_REFRESH_TIMEOUT
        if not math.isfinite(personal_timeout) or personal_timeout <= 0:
            personal_timeout = C.MODEL_INFO_REFRESH_TIMEOUT
        try:
            info = await fetch_permission(
                item, proxy=proxy, timeout=personal_timeout)
        except Exception:  # noqa: BLE001 —— 保留旧模型信息
            info = {}
        if has_complete_model_info(info):
            for key in ('modelAppKey', 'modelAppSecret', 'maasBaseUrl'):
                if info.get(key):
                    patch[key] = info[key]
    return patch
