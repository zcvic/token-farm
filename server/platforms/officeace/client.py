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
import re
import time
import urllib.parse
from typing import Any

import httpx

from ... import config
from .. import openai_gateway as gw
from ..base import PlatformError
from . import catalog, constants as C, dpop, signer

__all__ = [
    'maas_base', 'shape_body', 'chat', 'open_chat', 'fetch_models',
    'fetch_token_rates', 'fetch_subscription', 'bonus_claim',
    'refresh_sts', 'fetch_permission', 'subscribe_client_model_info',
    'start_login_sync', 'poll_login_sync', 'finish_login_sync',
    'decode_basic', 'split_key_secret', 'subscription_windows',
    'checkin_outcome', 'should_refresh', 'sts_expiry', 'jwt_claims',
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
def shape_body(payload: dict) -> dict:
    """补成上游客户端形态（只动 `stream_options`，其余原样）。

    上游是原生 OpenAI 兼容：`reasoning_content` / 工具调用帧 / usage 都走
    标准字段，不做协议转换。流式下补 `stream_options.include_usage`，末尾才有
    usage 帧（记账要用）。
    """
    if not isinstance(payload, dict):
        return payload
    out = {**payload}
    if out.get('stream'):
        if out.get('stream_options') is None:
            out['stream_options'] = {'include_usage': True}
    else:
        out.pop('stream_options', None)
    return out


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
    return await gw.open_stream(maas_base(auth) + C.CHAT_PATH, headers=headers,
                                body=body, proxy=proxy,
                                idle_timeout=idle_timeout, lane=_LANE,
                                label=_LABEL)


async def chat(auth: object, payload: dict, *, proxy: str | None = None,
               timeout: float = C.CHAT_TIMEOUT) -> dict:
    body = shape_body(dict(payload or {}))
    return await gw.chat_json(maas_base(auth) + C.CHAT_PATH,
                              headers=_model_headers(auth), body=body,
                              proxy=proxy, timeout=timeout, lane=_LANE,
                              label=_LABEL)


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


# ── 登录 / 续期（STS）────────────────────────────────────
def _token_body(**fields: str) -> bytes:
    return urllib.parse.urlencode(fields).encode('utf-8')


def _token_headers(jwk: object) -> dict[str, str]:
    proof = dpop.proof(jwk, C.TOKEN_URL, htm='POST')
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


def _sts_patch(token: dict, current: dict, *, issued_at: float) -> dict:
    cred = token.get('credentials') if isinstance(token, dict) else None
    if not isinstance(cred, dict) or not cred.get('access_key_id'):
        raise PlatformError('华为云 token 响应缺少凭据', status=502,
                            code='bad_upstream')
    expires_at = sts_expiry(cred.get('expiration'))
    return {
        'access': str(cred.get('access_key_id') or ''),
        'secret': str(cred.get('secret_access_key') or ''),
        'securityToken': str(cred.get('security_token') or ''),
        'projectId': str(cred.get('project_id') or current.get('projectId')
                         or ''),
        'expiresAt': (cred.get('expiration') or ''),
        'stsExpiresAt': expires_at,
        'stsIssuedAt': issued_at,
        'refreshToken': str(token.get('refresh_token')
                            or current.get('refreshToken') or ''),
    }


def _dead_refresh(text: str) -> bool:
    return bool(re.search(
        r'STS5\.1806|ExpiredRefreshToken|invalid refresh token|'
        r'refresh token has been used', str(text or ''), re.I))


def _sync_client(proxy: str | None, timeout: float) -> httpx.Client:
    return httpx.Client(timeout=httpx.Timeout(timeout, connect=10),
                        proxy=gw.selected_proxy(proxy))


def start_login_sync(*, timeout: float = C.REQUEST_TIMEOUT,
                     proxy: str | None = None) -> dict:
    """登记 state 并生成授权页地址（不联网等用户）。"""
    try:
        with _sync_client(proxy, timeout) as client:
            response = client.post(C.CLAW_BASE + C.STATE_PATH,
                                   headers={'Accept': 'application/json',
                                            'User-Agent': C.UA})
    except httpx.HTTPError as exc:
        raise gw.network_error(_LABEL, exc) from exc
    payload = gw.json_or_none(response)
    if response.status_code >= 400:
        raise gw.response_error(response, response.text, payload)
    state = ''
    if isinstance(payload, dict):
        state = str(payload.get('state')
                    or (payload.get('data') or {}).get('state') or '')
    if not state:
        raise PlatformError('OfficeAce state 登记响应缺少 state', status=502,
                            code='bad_upstream')

    verifier, challenge = dpop.pkce_pair()
    jwk = dpop.generate_jwk()
    params = urllib.parse.urlencode({
        'client_id': C.CLIENT_ID,
        'code_challenge': challenge,
        'code_challenge_method': 'SHA-256',
        'state': state,
        'scope': 'openid',
        'redirect_uri': C.REDIRECT_URI,
        'response_type': 'code',
    })
    service = urllib.parse.quote(
        f'{C.AUTH_ORIGIN}/authui/v1/oauth2/authorize?{params}', safe='')
    return {
        'state': state,
        'verifier': verifier,
        'jwk': jwk,
        'url': f'{C.AUTH_ORIGIN}/authui/login.html?service={service}',
    }


def poll_login_sync(state: str, *, timeout: float = C.REQUEST_TIMEOUT,
                    proxy: str | None = None) -> str:
    """轮询授权码；还没完成返回空串（404 / 空 code 都算「继续等」）。"""
    url = f'{C.CLAW_BASE}{C.CODE_PATH}?state={urllib.parse.quote(state)}'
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
                        timeout: float, proxy: str | None) -> dict:
    body = _token_body(grant_type='authorization_code', code=code,
                       code_verifier=verifier, client_id=C.CLIENT_ID,
                       redirect_uri=C.REDIRECT_URI)
    try:
        with _sync_client(proxy, timeout) as client:
            response = client.post(C.TOKEN_URL, headers=_token_headers(jwk),
                                   content=body)
    except httpx.HTTPError as exc:
        raise gw.network_error('华为云 STS', exc) from exc
    text = response.text
    if response.status_code >= 400:
        raise PlatformError(
            f'华为云 token 交换失败：HTTP {response.status_code}'
            f'{"：" + gw.body_said(text) if text.strip() else ""}',
            status=401, code='login_failed')
    try:
        token = json.loads(text)
    except ValueError as exc:
        raise PlatformError('华为云 token 响应不是 JSON', status=502,
                            code='bad_upstream') from exc
    patch = _sts_patch(token, {}, issued_at=time.time())
    return {**patch, 'codeVerifier': verifier, 'dpopJwk': jwk,
            'oauthClient': C.CLIENT_ID}


def _permission_sync(auth: dict, *, timeout: float, proxy: str | None) -> dict:
    headers = {'content-type': 'application/json',
               'x-security-token': str(auth.get('securityToken') or '')}
    if auth.get('projectId'):
        headers['x-project-id'] = str(auth['projectId'])
    url = C.CLAW_BASE + C.PERMISSION_PATH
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
        raise PlatformError(
            f'华为云权限校验失败：HTTP {response.status_code}'
            f'{"：" + gw.body_said(response.text) if response.text.strip() else ""}',
            status=401 if response.status_code in (401, 403) else 502,
            code='login_expired' if response.status_code in (401, 403)
            else 'upstream_error')
    payload = gw.json_or_none(response)
    return _permission_fields(payload)


def _permission_fields(payload: object) -> dict:
    info = None
    if isinstance(payload, dict):
        sub = payload.get('subscription')
        if isinstance(sub, dict):
            info = sub.get('model_info')
        if not isinstance(info, dict):
            info = payload.get('model_info')
    auth = info.get('model_auth_info') if isinstance(info, dict) else None
    base = info.get('model_api_url_base') if isinstance(info, dict) else ''
    out = {
        'modelAppKey': str((auth or {}).get('model_app_key') or ''),
        'modelAppSecret': str((auth or {}).get('model_app_secret') or ''),
        'maasBaseUrl': str(base or ''),
        'accountId': str((payload or {}).get('account_id') or '')
        if isinstance(payload, dict) else '',
    }
    return out


def _subscribe_sync(auth: dict, *, timeout: float, proxy: str | None) -> dict:
    """「接入模型」：让云端给这账号补发 model_info（**写操作**，幂等）。"""
    url = C.CLAW_BASE + C.CLIENT_SUBSCRIPTION_PATH
    body = b'{}'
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
        raise PlatformError(
            f'接入模型失败：HTTP {response.status_code}'
            f'{"：" + gw.body_said(response.text) if response.text.strip() else ""}',
            status=502, code='upstream_error')
    return _permission_fields(gw.json_or_none(response))


def finish_login_sync(code: str, verifier: str, jwk: dict, *,
                      timeout: float = C.REQUEST_TIMEOUT,
                      proxy: str | None = None) -> dict:
    """授权码 → STS → 模型网关凭据（MaaS 权限读不到不阻断登录）。"""
    cred = _exchange_code_sync(code, verifier, jwk, timeout=timeout,
                               proxy=proxy)
    info: dict = {}
    try:
        info = _permission_sync(cred, timeout=timeout, proxy=proxy)
    except PlatformError:
        info = {}
    if not info.get('modelAppKey'):
        # 权限接口没给 model_info ⇒ 自动「接入模型」一次（与果办客户端登录后
        # 点「接入华为云 MaaS 模型」是同一个端点）。
        try:
            info = {**info, **_subscribe_sync(cred, timeout=timeout,
                                              proxy=proxy)}
        except PlatformError:
            info = info or {}
    return {**cred, **{k: v for k, v in info.items() if v}}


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
    headers = _token_headers(jwk)
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=gw.selected_proxy(proxy), lane=_LANE) as client:
            response = await client.post(C.TOKEN_URL, headers=headers,
                                         content=body)
    except httpx.HTTPError as exc:
        raise gw.network_error('华为云 STS', exc) from exc
    text = response.text
    if response.status_code >= 400:
        detail = gw.body_said(text)
        raise PlatformError(
            'OfficeAce 订阅凭据续期失败：' + (detail or f'HTTP {response.status_code}'),
            status=401 if _dead_refresh(text) else 502,
            code='login_expired' if _dead_refresh(text) else 'upstream_error',
            payload=text[:400])
    try:
        token = json.loads(text)
    except ValueError as exc:
        raise PlatformError('华为云 token 响应不是 JSON', status=502,
                            code='bad_upstream') from exc
    return _sts_patch(token, item, issued_at=time.time())


async def fetch_permission(auth: object, *, proxy: str | None = None,
                           timeout: float = C.SUBSCRIPTION_TIMEOUT) -> dict:
    """读一次权限接口 → MaaS 的 appKey/appSecret（只读）。"""
    cred = _sts(auth)
    headers = {'content-type': 'application/json',
               'x-security-token': cred['token']}
    if cred['projectId']:
        headers['x-project-id'] = cred['projectId']
    url = C.CLAW_BASE + C.PERMISSION_PATH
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
        raise PlatformError(
            f'权限校验失败：HTTP {response.status_code}'
            f'{"：" + gw.body_said(response.text) if response.text.strip() else ""}',
            status=401 if response.status_code in (401, 403) else 502,
            code='login_expired' if response.status_code in (401, 403)
            else 'upstream_error')
    return _permission_fields(gw.json_or_none(response))


async def subscribe_client_model_info(auth: object, *, proxy: str | None = None,
                                      timeout: float = C.SUBSCRIPTION_TIMEOUT
                                      ) -> dict:
    """「接入模型」的异步版本（**写操作**，只在确实缺 model_info 时调用）。"""
    cred = _sts(auth)
    url = C.CLAW_BASE + C.CLIENT_SUBSCRIPTION_PATH
    body = b'{}'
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
        raise PlatformError(
            f'接入模型失败：HTTP {response.status_code}'
            f'{"：" + gw.body_said(response.text) if response.text.strip() else ""}',
            status=502, code='upstream_error')
    return _permission_fields(gw.json_or_none(response))