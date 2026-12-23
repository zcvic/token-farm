"""CodeArts 上游协议层（登录 / 刷新 / 目录 / 对话 / 积分）。

边界与其它平台一致：本模块只做「协议翻译」，不含选号、冷却、会话粘性；
那些策略在 `adapter.py`。

关键事实（见 `docs/reference/codearts-ref.txt`）：

  · token 端点要求 `DPoP` 证明，且 refresh_token 与 **client_id + DPoP 公钥**
    三者绑定；refresh_token 一次性轮换；
  · 拿到的是 STS 临时凭证，所有业务请求还要再做 `SDK-HMAC-SHA256` 签名；
  · 对话走 `/api/v2/chat/completions`，SSE 里的 `text` 是**累计全文**
    （替换语义），不是增量；直接透传会把全文重复 N 遍；
  · 未知模型 / 未领福利的模型在上游是 `InferHub.002002009.404`，必须按账号
    目录判定是否带 `maas_type: benefit`；
  · HTTP 200 里也可能内嵌业务错误，必须在首帧之前识别出来。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Iterable

import httpx

from ... import config
from ..base import PlatformError
from ..toolschema import sanitize_tools
from . import constants as C
from . import dpop, signer, store

# 调试抓包（可选）：设置 `WB_CODEARTS_DUMP_DIR` 后，把上游**原始数据**落到
# 该目录（含对话请求体，里面有提示词与消息），便于和桌面端对照积分口径 /
# 工具调用分片。默认关闭；不写任何请求头或鉴权信息（AK/SK / x-auth-token
# 不会进文件）。
DUMP_MAX_BYTES = 8 * 1024 * 1024

#: CodeArts 上游请求体上限约 10 MB；图片 base64 总量超过该值只回不可行动的
#: 413（raccoon/coding2api `c006bd1e5b9f`），本地在出站前按此上限 400。
IMAGE_BODY_LIMIT_BYTES = int(9.5 * 1024 * 1024)


def _dump_dir() -> str:
    root = str(os.environ.get('WB_CODEARTS_DUMP_DIR') or '').strip()
    if not root:
        return ''
    try:
        os.makedirs(root, exist_ok=True)
    except OSError:
        return ''
    return root


def _dump_name(kind: str, suffix: str) -> str:
    root = _dump_dir()
    if not root:
        return ''
    stamp = time.strftime('%Y%m%dT%H%M%S')
    return os.path.join(root, f'{kind}-{stamp}-{uuid.uuid4().hex[:6]}.{suffix}')


def _dump_json(kind: str, payload: object) -> None:
    path = _dump_name(kind, 'json')
    if not path:
        return
    try:
        with open(path, 'w', encoding='utf-8', newline='\n') as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
    except (OSError, TypeError, ValueError):
        pass


class _StreamDump:
    """按行写上游 SSE；超过上限只留一个截断标记，避免日志无限增长。"""

    def __init__(self, kind: str) -> None:
        self.path = _dump_name(kind, 'sse')
        self._fh = None
        self._size = 0
        self._truncated = False
        if self.path:
            try:
                self._fh = open(self.path, 'w', encoding='utf-8',
                                newline='\n')
            except OSError:
                self._fh = None
                self.path = ''

    def write(self, line: str) -> None:
        if self._fh is None:
            return
        data = line if line.endswith('\n') else line + '\n'
        size = len(data.encode('utf-8'))
        if self._size + size > DUMP_MAX_BYTES:
            if not self._truncated:
                try:
                    self._fh.write('# ... truncated ...\n')
                except OSError:
                    self.close()
                self._truncated = True
            return
        try:
            self._fh.write(data)
        except OSError:
            self.close()
            return
        self._size += size

    def close(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            finally:
                self._fh = None

__all__ = [
    'Credential', 'ChatStream', 'StreamTranslator',
    'refresh', 'exchange_code', 'poll_ticket', 'normalize_token_response',
    'current_user', 'caller_identity', 'probe',
    'fetch_agent_models', 'fetch_builtin_models', 'fetch_benefit_models',
    'claim_benefit', 'fetch_catalog', 'benefit_balance', 'claimed_credits',
    'checkin_state',
    'fetch_credit_package', 'parse_credit_package',
    'build_chat_body', 'merge_consecutive_turns', 'sanitize_params',
    'open_chat', 'iter_events', 'aggregate', 'checkin',
    'canonical_model', 'session_id_for', 'new_chat_id', 'chat_id_for',
]

# ── 通用 ────────────────────────────────────────────────────
def _selected_proxy(proxy: str | None) -> str:
    if proxy is None:
        return config.effective_http_proxy()
    return str(proxy).strip()


def _json(response: httpx.Response) -> object:
    text = response.text
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _message_of(payload: object, fallback: str = '') -> str:
    if not isinstance(payload, dict):
        return fallback
    for key in ('error_msg', 'message', 'msg', 'error_description',
                'errorMessage'):
        value = payload.get(key)
        if value:
            return str(value)
    error = payload.get('error')
    if isinstance(error, dict):
        for key in ('message', 'msg', 'detail'):
            if error.get(key):
                return str(error[key])
    if isinstance(error, str) and error.strip():
        return error
    return fallback


def _code_of(payload: object) -> str:
    if not isinstance(payload, dict):
        return ''
    for key in ('error_code', 'code', 'errorCode'):
        value = payload.get(key)
        if value not in (None, ''):
            return str(value).strip()
    return ''


def _is_success_code(code: str) -> bool:
    return code in ('', '0', '0000')


def _status_for(text: str) -> int:
    """业务错误文本 → 该回给客户端的状态码。"""
    if C.is_rate_limited(text):
        return 429
    if C.is_model_error(text) or C.is_bad_request(text):
        return 400
    return 502


def classify(status: int, payload: object,
             fallback: str = 'CodeArts 上游返回错误') -> PlatformError | None:
    """上游失败 → 带 HTTP 语义的 `PlatformError`；成功返回 None。

    只有明确的鉴权失败才报 401（否则账号会被误标失效并从池里摘掉）；
    限流报 429；模型级 / 参数级错误报 400（是客户端问题，不是账号故障）。
    """
    if status == 401:
        return PlatformError(_message_of(payload, fallback), status=401,
                             code='auth_expired', payload=payload)
    # 内容安全拒答（`InferHub.ModelArts.81011.403`，raccoon/coding2api
    # `c006bd1e5b9f`）：请求内容触发、与账号无关。改判 400（客户端问题）——
    # 轮转循环对 400 直接 raise，不会换号 / 冷却 / 禁用账号，也不会解绑亲和。
    if status == 403 and C.is_content_rejection(
            f'{_message_of(payload)} {_code_of(payload)}'):
        return PlatformError(
            _message_of(payload, '内容安全拒答'), status=400,
            code='content_rejected', payload=payload)
    if status == 403:
        return PlatformError(_message_of(payload, fallback), status=403,
                             code='forbidden', payload=payload)
    if status == 429:
        return PlatformError(_message_of(payload, fallback), status=429,
                             code='rate_limited', payload=payload)
    code = _code_of(payload)
    text = ' '.join(filter(None, (_message_of(payload), code)))
    if not _is_success_code(code):
        return PlatformError(text.strip() or fallback,
                             status=_status_for(text), code='upstream_error',
                             payload=payload)
    if status >= 500:
        return PlatformError(_message_of(payload, fallback), status=502,
                             code='upstream_error', payload=payload)
    if status >= 400:
        return PlatformError(_message_of(payload, fallback), status=400,
                             code='bad_request', payload=payload)
    return None


def _network_error(exc: Exception) -> PlatformError:
    return PlatformError(f'连接 CodeArts 失败：{exc}', status=502,
                         code='network_error')


async def _request(method: str, url: str, *, headers: dict[str, str] | None = None,
                   body: bytes | None = None, proxy: str | None = None,
                   timeout: float, stream: bool = False) -> httpx.Response:
    client_timeout = httpx.Timeout(timeout, connect=15)
    if stream:
        async with config.http_client(
                client_timeout, proxy=_selected_proxy(proxy),
                lane='codearts') as client:
            request = client.build_request(method, url, headers=headers,
                                           content=body)
            return await client.send(request, stream=True)
    async with config.http_client(
            client_timeout, proxy=_selected_proxy(proxy),
            lane='codearts') as client:
        return await client.request(method, url, headers=headers, content=body)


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


# ── 凭据 ────────────────────────────────────────────────────
class Credential:
    """一次请求要用的凭据：STS 临时凭证（AK/SK + security_token），或永久 AK/SK。"""

    __slots__ = ('access_key', 'secret_key', 'security_token', 'permanent')

    def __init__(self, access_key: str = '', secret_key: str = '',
                 security_token: str = '', permanent: bool = False) -> None:
        self.access_key = str(access_key or '').strip()
        self.secret_key = str(secret_key or '').strip()
        self.security_token = str(security_token or '').strip()
        self.permanent = bool(permanent)

    @classmethod
    def of(cls, account: dict) -> 'Credential':
        permanent = store.is_aksk_account(account)
        return cls(account.get('ak') or account.get('accessKeyId'),
                   account.get('sk') or account.get('secretAccessKey'),
                   '' if permanent else account.get('securityToken'),
                   permanent=permanent)

    def __bool__(self) -> bool:
        return bool(self.access_key and self.secret_key)


def _signed(cred: Credential, method: str, url: str,
            headers: dict[str, str], body: bytes = b'') -> dict[str, str]:
    if not cred:
        raise PlatformError('CodeArts 账号缺少 AK/SK', status=401,
                            code='auth_expired')
    return signer.sign(method, url, headers, body,
                       access_key=cred.access_key,
                       secret_key=cred.secret_key,
                       security_token=cred.security_token)


# ── 登录 / 刷新 ─────────────────────────────────────────────
def normalize_token_response(payload: object) -> dict:
    """把 token 响应归一成账号字段。

    新版走 `credentials`（`access_key_id` / `secret_access_key` /
    `security_token` / `expiration`）；旧 ticket 通道给的是
    `credential:{access,secret,securitytoken,expires_at}`，字段名完全不同。
    """
    body = payload if isinstance(payload, dict) else {}
    creds = body.get('credentials') if isinstance(body.get('credentials'),
                                                  dict) else {}
    legacy = body.get('credential') if isinstance(body.get('credential'),
                                                  dict) else {}
    access_key = str(creds.get('access_key_id') or legacy.get('access') or '')
    secret = str(creds.get('secret_access_key') or legacy.get('secret') or '')
    token = str(creds.get('security_token')
                or legacy.get('securitytoken') or '')
    expiration = str(creds.get('expiration') or legacy.get('expires_at') or '')
    if not token:
        raise PlatformError(
            f'CodeArts 登录响应里没有 security_token：{_message_of(body, "")}',
            status=502, code='oauth_bad_response', payload=payload)
    return {
        'user_id': str(body.get('user_id') or '').strip(),
        'user_name': str(body.get('user_name') or '').strip(),
        'domain_id': str(body.get('domain_id') or '').strip(),
        'refresh_token': str(body.get('refresh_token') or '').strip(),
        'access_key_id': access_key.strip(),
        'secret_access_key': secret.strip(),
        'security_token': token.strip(),
        'expiration': expiration.strip(),
        'expires_at': store.epoch_from_iso(expiration),
    }


async def _token_request(form: dict[str, str], jwk: dict, *,
                         proxy: str | None,
                         timeout: float = C.TOKEN_TIMEOUT) -> dict:
    """`POST {STS}/v1/oauth2/tokens`：form-urlencoded + DPoP 头。"""
    payload = '&'.join(
        f'{_form_escape(key)}={_form_escape(value)}'
        for key, value in form.items())
    headers = {
        'Content-Type': 'application/x-www-form-urlencoded',
        'Accept': 'application/json',
        'DPoP': dpop.proof(jwk, C.TOKEN_URL),
    }
    try:
        response = await _request('POST', C.TOKEN_URL, headers=headers,
                                  body=payload.encode('utf-8'), proxy=proxy,
                                  timeout=timeout)
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc
    data = _json(response)
    if response.status_code >= 400:
        message = _message_of(data, '')
        code = _code_of(data)
        combined = ' '.join(filter(None, (message, code)))
        if form.get('grant_type') == 'refresh_token' \
                and C.is_refresh_expired(combined):
            raise PlatformError(
                f'CodeArts refresh_token 已失效，请重新登录：{combined}',
                status=401, code='login_expired', payload=data)
        error = classify(response.status_code, data, 'CodeArts 换取令牌失败')
        if error is not None:
            raise error
        raise PlatformError(f'CodeArts 换取令牌失败：{combined}'.strip(),
                            status=502, code='oauth_failed', payload=data)
    return normalize_token_response(data)


def _form_escape(value: object) -> str:
    import urllib.parse
    return urllib.parse.quote_plus(str(value or ''), safe='')


async def exchange_code(code: str, code_verifier: str, jwk: dict, port: int, *,
                        client_id: str = C.CLIENT_ID,
                        proxy: str | None = None,
                        timeout: float = C.TOKEN_TIMEOUT) -> dict:
    """用授权码换 STS 凭证（`grant_type=authorization_code`）。"""
    if not str(code or '').strip():
        raise PlatformError('缺少授权码', status=400, code='invalid_callback')
    return await _token_request({
        'client_id': client_id or C.CLIENT_ID,
        'code': str(code).strip(),
        'code_verifier': str(code_verifier or ''),
        'grant_type': 'authorization_code',
        'redirect_uri': f'http://127.0.0.1:{int(port)}{C.REDIRECT_PATH}',
    }, jwk, proxy=proxy, timeout=timeout)


async def refresh(refresh_token: str, code_verifier: str, jwk: dict, *,
                  client_id: str = C.CLIENT_ID, proxy: str | None = None,
                  timeout: float = C.TOKEN_TIMEOUT) -> dict:
    """`grant_type=refresh_token`。

    必须传签发该 refresh_token 时用的 DPoP 私钥与 client_id，否则 STS 会回
    `InvalidDPoPHeader` / `invalid client id`。成功后上游会**轮换**
    refresh_token（响应里的新值必须落盘）。
    """
    key = str(refresh_token or '').strip()
    if not key:
        raise PlatformError('缺少 refresh_token', status=401,
                            code='login_expired')
    return await _token_request({
        'client_id': client_id or C.CLIENT_ID,
        'code_verifier': str(code_verifier or ''),
        'grant_type': 'refresh_token',
        'refresh_token': key,
    }, jwk, proxy=proxy, timeout=timeout)


async def poll_ticket(ticket_id: str, secret: str, *, proxy: str | None = None,
                      timeout: float = C.TOKEN_TIMEOUT) -> dict:
    """ticket 通道（兜底）：`GET {snap-manager}/v1/login/ticket`。

    只用于「回环回调收不到」的场景；返回的可能是旧式 `credential` 字段。
    """
    url = (f'{C.SNAP_MANAGER}{C.EP_LOGIN_TICKET}'
           f'?ticket_id={_form_escape(ticket_id)}&secret={_form_escape(secret)}')
    headers = {'Accept': 'application/json',
               'plugin-name': C.PLUGIN_NAME,
               'plugin-version': C.PLUGIN_VERSION}
    try:
        response = await _request('GET', url, headers=headers, proxy=proxy,
                                  timeout=timeout)
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc
    data = _json(response)
    error = classify(response.status_code, data, 'CodeArts 轮询登录结果失败')
    if error is not None:
        raise error
    return normalize_token_response(data)


# ── 身份 ────────────────────────────────────────────────────
async def current_user(cred: Credential, *, proxy: str | None = None,
                       timeout: float = C.CATALOG_TIMEOUT) -> dict:
    """`GET {snap-manager}/v1/current/user`。

    注意必须带 `/snap-manager` 前缀，漏掉会回 `APIG.0101 The API does not
    exist`。
    """
    url = C.SNAP_MANAGER + C.EP_CURRENT_USER
    headers = _signed(cred, 'GET', url,
                      {'Content-Type': 'application/json',
                       'X-Language': C.LANGUAGE})
    try:
        response = await _request('GET', url, headers=headers, proxy=proxy,
                                  timeout=timeout)
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc
    data = _json(response)
    error = classify(response.status_code, data, '查询 CodeArts 账号信息失败')
    if error is not None:
        raise error
    body = data if isinstance(data, dict) else {}
    return {'user_id': str(body.get('user_id') or '').strip(),
            'user_name': str(body.get('user_name') or '').strip(),
            'domain_id': str(body.get('domain_id') or '').strip()}


async def caller_identity(cred: Credential, *, proxy: str | None = None,
                          timeout: float = C.CATALOG_TIMEOUT) -> dict:
    """`GET {sts}/v5/caller-identity`（只在 `sts.cn-north-4` 域可用）。"""
    url = C.STS_HOST + C.EP_CALLER_IDENTITY
    headers = _signed(cred, 'GET', url,
                      {'Content-Type': 'application/json',
                       'X-Language': C.LANGUAGE})
    try:
        response = await _request('GET', url, headers=headers, proxy=proxy,
                                  timeout=timeout)
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc
    data = _json(response)
    error = classify(response.status_code, data, '查询 CodeArts 身份失败')
    if error is not None:
        raise error
    body = data if isinstance(data, dict) else {}
    urn = str(body.get('principal_urn') or '')
    name = urn.split(':user:')[-1] if ':user:' in urn else ''
    return {'account_id': str(body.get('account_id') or '').strip(),
            'principal_id': str(body.get('principal_id') or '').strip(),
            'user_name': name.strip()}


async def probe(cred: Credential, *, proxy: str | None = None,
                timeout: float = C.CATALOG_TIMEOUT) -> dict:
    """用身份接口探活：返回 `{state, message, identity}`。"""
    try:
        identity = await current_user(cred, proxy=proxy, timeout=timeout)
    except PlatformError as exc:
        return {'state': 'invalid' if exc.status == 401 else 'unknown',
                'message': exc.message, 'identity': {}}
    return {'state': 'ok', 'message': '', 'identity': identity}


# ── 模型目录 ────────────────────────────────────────────────
def _signed_get(url: str, cred: Credential, headers: dict[str, str]) -> dict:
    return _signed(cred, 'GET', url, headers)


async def _get_json(url: str, cred: Credential, headers: dict[str, str], *,
                    proxy: str | None, timeout: float,
                    fallback: str) -> object:
    signed = _signed(cred, 'GET', url, headers)
    try:
        response = await _request('GET', url, headers=signed, proxy=proxy,
                                  timeout=timeout)
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc
    data = _json(response)
    error = classify(response.status_code, data, fallback)
    if error is not None:
        raise error
    return data


def _model_entry(model_id: str, *, name: str = '', desc: str = '',
                 context: object = 0, max_tokens: object = 0,
                 benefit: bool = False) -> dict:
    return {
        'id': str(model_id or '').strip(),
        'name': str(name or model_id or '').strip(),
        'description': str(desc or '').strip(),
        'context_length': int(_num(context) or 0),
        'max_tokens': int(_num(max_tokens) or 0),
        'benefit': bool(benefit),
    }


def _num(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _first(*values: object) -> str:
    for value in values:
        text = str(value or '').strip()
        if text:
            return text
    return ''


async def fetch_agent_models(cred: Credential, *, proxy: str | None = None,
                             timeout: float = C.CATALOG_TIMEOUT) -> list[dict]:
    """agent-center：`useragents` → `detail.gpts.models`。

    默认 agent 的挑选口径与官方客户端一致：`agent_name=="CodeAgent"` 且
    `alias.alias_zh_cn=="智能体"` 且 `show_in_ide`；退化 `is_primary_agent`，
    再退化首个。
    """
    list_url = (f'{C.SNAP_HOST}{C.EP_AGENT_LIST}'
                '?offset=0&limit=100&status=1&is_primary_agent=true'
                '&is_system=0'
                f'&agent_tag={_form_escape(C.AGENT_TAG)}'
                '&is_codearts=true')
    headers = {'Content-Type': 'application/json',
               'X-Language': C.LANGUAGE,
               'plugin-version': C.PLUGIN_VERSION,
               'Agent-Type': C.AGENT_TYPE_AGENT_CENTER}
    data = await _get_json(list_url, cred, headers, proxy=proxy,
                           timeout=timeout, fallback='拉取 CodeArts agent 列表失败')
    agents = data.get('agents') if isinstance(data, dict) else None
    if not isinstance(agents, list):
        raise PlatformError('CodeArts agent 列表为空', status=502,
                            code='empty_catalog', payload=data)
    chosen = ''
    for agent in agents:
        if not isinstance(agent, dict):
            continue
        alias = agent.get('alias') if isinstance(agent.get('alias'),
                                                 dict) else {}
        if str(agent.get('agent_name') or '') == 'CodeAgent' \
                and str(alias.get('alias_zh_cn') or '') == '智能体' \
                and bool(agent.get('show_in_ide')):
            chosen = str(agent.get('agent_id') or '')
            break
    if not chosen:
        for agent in agents:
            if isinstance(agent, dict) and agent.get('is_primary_agent'):
                chosen = str(agent.get('agent_id') or '')
                break
    if not chosen and agents and isinstance(agents[0], dict):
        chosen = str(agents[0].get('agent_id') or '')
    if not chosen:
        raise PlatformError('CodeArts 没有可用的默认 agent', status=502,
                            code='empty_catalog')

    detail_url = (f'{C.SNAP_HOST}{C.EP_AGENT_DETAIL}'
                  f'?agent_id={_form_escape(chosen)}')
    detail = await _get_json(detail_url, cred, headers, proxy=proxy,
                             timeout=timeout,
                             fallback='拉取 CodeArts agent 详情失败')
    gpts = detail.get('gpts') if isinstance(detail, dict) else None
    models = gpts.get('models') if isinstance(gpts, dict) else None
    if not isinstance(models, list):
        return []
    out: list[dict] = []
    for raw in models:
        if not isinstance(raw, dict):
            continue
        params = raw.get('model_parameters') \
            if isinstance(raw.get('model_parameters'), dict) else {}
        model_id = _first(raw.get('model_name'), raw.get('model_id'),
                          raw.get('model_alias'), params.get('model_id'))
        if not model_id:
            continue
        out.append(_model_entry(
            model_id,
            name=_first(raw.get('model_name'), model_id),
            desc=_first(params.get('model_desc')),
            context=params.get('context_window'),
            max_tokens=params.get('max_tokens')))
    return out


async def fetch_builtin_models(cred: Credential, *, proxy: str | None = None,
                               timeout: float = C.CATALOG_TIMEOUT) -> list[dict]:
    """`GET {snap}/v1/model/builtin`（`Agent-Type: PromptCenter`）。"""
    if cred.permanent:
        result = await fetch_ca_builtin_models(
            cred.access_key, cred.secret_key, proxy=proxy, timeout=timeout)
        if result.get('ok'):
            payload = result.get('json')
            models = payload.get('builtinModels') if isinstance(payload, dict) \
                else None
            parsed = ca_parse_builtin(models)
            if parsed:
                return parsed
        return ca_static_models()
    url = C.SNAP_HOST + C.EP_MODEL_BUILTIN
    headers = {'Content-Type': 'application/json',
               'X-Language': C.LANGUAGE,
               'Agent-Type': C.AGENT_TYPE_PROMPT_CENTER}
    data = await _get_json(url, cred, headers, proxy=proxy, timeout=timeout,
                           fallback='拉取 CodeArts 内置模型失败')
    models = data.get('builtinModels') if isinstance(data, dict) else None
    if not isinstance(models, list):
        return []
    out: list[dict] = []
    for raw in models:
        if not isinstance(raw, dict):
            continue
        model_id = _first(raw.get('model_id'), raw.get('model_name'))
        if not model_id:
            continue
        out.append(_model_entry(
            model_id,
            name=_first(raw.get('model_name'), model_id),
            desc=_first(raw.get('model_desc')),
            context=raw.get('context_window'),
            max_tokens=raw.get('max_tokens')))
    return out


async def fetch_benefit_models(cred: Credential, *, proxy: str | None = None,
                               timeout: float = C.CATALOG_TIMEOUT) -> list[dict]:
    """限时福利（免费套餐）网关：`GET /api/v1/gateway/config`。

    返回的模型全部标记 `benefit=True`：对话时必须带 `maas_type: benefit`，
    否则上游按未注册模型 404。
    """
    url = C.BENEFIT_HOST + C.EP_BENEFIT_CONFIG
    headers = {'Content-Type': 'application/json', 'X-Language': C.LANGUAGE}
    data = await _get_json(url, cred, headers, proxy=proxy, timeout=timeout,
                           fallback='拉取 CodeArts 限时福利模型失败')
    body = data if isinstance(data, dict) else {}
    if _code_of(body) not in ('', '0000', '0'):
        raise PlatformError(
            f'CodeArts 福利网关返回错误：{_message_of(body)}',
            status=502, code='upstream_error', payload=body)
    result = body.get('result') if isinstance(body.get('result'), dict) else {}
    models = result.get('models')
    if not isinstance(models, list):
        return []
    out: list[dict] = []
    for raw in models:
        if not isinstance(raw, dict):
            continue
        model_id = _first(raw.get('model_id'), raw.get('model_name'))
        if not model_id:
            continue
        out.append(_model_entry(
            model_id,
            name=_first(raw.get('model_name'), model_id),
            desc=_first(raw.get('model_desc')),
            context=raw.get('context_window'),
            max_tokens=raw.get('max_tokens'),
            benefit=True))
    return out


async def claim_benefit(cred: Credential, *, proxy: str | None = None,
                        timeout: float = C.CATALOG_TIMEOUT) -> bool:
    """领取限时福利（幂等：已领取返回成功）。

    这是对账号的**写操作**，只在显式任务里调用（见 `adapter.checkin`），
    不在模型目录刷新时自动执行。
    """
    url = C.BENEFIT_HOST + C.EP_BENEFIT_CLAIM
    body = b'{}'
    headers = _signed(cred, 'POST', url,
                      {'Content-Type': 'application/json',
                       'X-Language': C.LANGUAGE}, body)
    try:
        response = await _request('POST', url, headers=headers, body=body,
                                  proxy=proxy, timeout=timeout)
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc
    data = _json(response)
    error = classify(response.status_code, data, '领取 CodeArts 限时福利失败')
    if error is not None:
        raise error
    code = _code_of(data)
    if code not in ('', '0000', '0'):
        raise PlatformError(f'领取 CodeArts 限时福利失败：{_message_of(data)}',
                            status=502, code='benefit_claim_failed',
                            payload=data)
    return True


def merge_models(*sets: Iterable[dict]) -> list[dict]:
    """合并多路模型：按小写 ID 去重，福利标记取或，参数更全者优先。

    结果按小写 ID 排序，保证 `/v1/models` 输出稳定（刷新前后顺序一致）。
    """
    merged: dict[str, dict] = {}
    for group in sets:
        for raw in group or ():
            if not isinstance(raw, dict):
                continue
            model_id = str(raw.get('id') or '').strip()
            if not model_id:
                continue
            key = model_id.lower()
            current = merged.get(key)
            if current is None:
                merged[key] = dict(raw)
                continue
            merged[key] = _richer(current, raw)
    return sorted(merged.values(), key=lambda m: str(m.get('id') or '').lower())


def _richer(current: dict, other: dict) -> dict:
    """福利标记取或（漏标即漏头）；其余取更全的一条。"""
    benefit = bool(current.get('benefit')) or bool(other.get('benefit'))
    keep, drop = current, other
    if _better(other, current):
        keep, drop = other, current
    out = dict(keep)
    out['benefit'] = benefit
    for field in ('name', 'description'):
        if not out.get(field):
            out[field] = drop.get(field) or ''
    for field in ('context_length', 'max_tokens'):
        if not out.get(field):
            out[field] = int(drop.get(field) or 0)
    return out


def _better(left: dict, right: dict) -> bool:
    left_ctx = int(left.get('context_length') or 0) > 0
    right_ctx = int(right.get('context_length') or 0) > 0
    if left_ctx != right_ctx:
        return left_ctx
    left_id = str(left.get('id') or '')
    right_id = str(right.get('id') or '')
    return left_id != left_id.lower() and right_id == right_id.lower()


async def fetch_catalog(cred: Credential, *, proxy: str | None = None,
                        timeout: float = C.CATALOG_TIMEOUT) -> list[dict]:
    """三路合并拉一次目录；任一路失败只丢那一路。"""
    groups: list[list[dict]] = []
    for fetcher in (fetch_agent_models, fetch_builtin_models,
                    fetch_benefit_models):
        try:
            groups.append(await fetcher(cred, proxy=proxy, timeout=timeout))
        except PlatformError:
            continue
    return merge_models(*groups)


async def benefit_balance(cred: Credential, *, proxy: str | None = None,
                          timeout: float = C.CREDITS_TIMEOUT) -> dict:
    """福利网关的 token 余额（上游没在文档里给形状，这里按常见字段兜底）。

    拿不到就让调用方退回「签到领取量」——绝不编一个 0 出来。
    """
    url = f'{C.BENEFIT_HOST}/api/v1/user/tokens/balance'
    headers = {'Content-Type': 'application/json', 'X-Language': C.LANGUAGE}
    data = await _get_json(url, cred, headers, proxy=proxy, timeout=timeout,
                           fallback='查询 CodeArts 积分余额失败')
    body = data if isinstance(data, dict) else {}
    result = body.get('result') if isinstance(body.get('result'), dict) else {}
    pool = result or (body.get('data') if isinstance(body.get('data'), dict)
                      else body)
    for key in ('balance', 'total', 'available', 'tokens', 'remain',
                'remaining'):
        value = _num(pool.get(key))
        if value is not None:
            return {'credits': value, 'raw': body}
    raise PlatformError('CodeArts 余额响应里没有可识别的余额字段', status=502,
                        code='credits_bad_response', payload=body)


# ── 对话 ────────────────────────────────────────────────────
def canonical_model(model: str, known: dict[str, str] | None = None) -> str:
    """客户端写的模型名 → 上游注册名（大小写不敏感 + 静态别名）。

    `known` 是「小写 → 精确拼写」的索引（来自目录发现），优先于静态别名。
    """
    text = str(model or '').strip()
    if not text:
        return C.DEFAULT_MODEL
    if known:
        exact = known.get(text.lower())
        if exact:
            return exact
    alias = C.STATIC_ALIASES.get(text.lower())
    return alias or text


def new_chat_id() -> str:
    """`chat_id` 必须是 32 位十六进制（UUID 去连字符），否则上游报参数错误。"""
    return uuid.uuid4().hex


def chat_id_for(key: object) -> str:
    """由**跨请求稳定**的会话键派生 `chat_id`（32 位 hex）。

    上游按账号限 3 个并发会话槽，槽位释放有延迟（参考实现实测 >15s）。如果
    每个请求都 `new_chat_id()`，同一段对话的每一轮都会新开一个会话，几轮就
    占满槽位并开始返回 `TM.00001041`。因此同一会话必须复用同一个 `chat_id`。

    没有会话键（例如单轮请求、body 里没有可用的会话标识）时才退回随机 ID：
    这种请求本来就不需要跨轮复用，也不会在短时间内反复打同一个账号。
    """
    text = str(key or '').strip()
    if not text:
        return new_chat_id()
    import hashlib
    return hashlib.sha256(text.encode('utf-8', 'ignore')).hexdigest()[:32]


def session_id_for(chat_id: str) -> str:
    """由 chat_id 派生稳定的会话标识（prompt cache 亲和）。"""
    import hashlib
    return hashlib.sha256(
        f'codearts-session:{chat_id}'.encode('utf-8')).hexdigest()[:32]


def _image_body_bytes(messages: list[dict]) -> int:
    """统计请求体里 data URL 图片的 **base64 字节总量**（不含前缀）。

    CodeArts 上游请求体上限约 10 MB，图片 base64 超过 ~9.5 MiB 只回不可行动的
    413（raccoon/coding2api `c006bd1e5b9f`），客户端看不出是图片的问题。
    兼容 `image_url`（dict / 裸串）与 `input_image` 两种 part 形态，
    非 data URL（远程 http(s)）不计入——它不在请求体里。
    """
    total = 0
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get('content')
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict):
                continue
            url = part.get('image_url')
            if isinstance(url, dict):
                url = url.get('url')
            elif url is None and part.get('type') == 'input_image':
                url = part.get('image_url') or part.get('url')
            if not isinstance(url, str) or not url.startswith('data:image'):
                continue
            # base64 载荷在第一个逗号之后（可能带参数如 `;base64,`）。
            payload = url.split(',', 1)[1] if ',' in url else ''
            total += len(payload)
    return total


# 实测（magpie 2026-11-15/17，同网关）：CodeArts 拒绝不严格的轮次交替与
# 部分参数，且拒绝理由都是泛化的 `InferHub.001001005.400`。
_THINKING_ON = {'type': 'enabled'}
_THINKING_OFF = {'type': 'disabled'}
_NO_THINKING_MODELS = re.compile(r'^glm-5\.3', re.I)
_DEEPSEEK_TOOLS_OFF = re.compile(r'^deepseek-v4\.1-flash$', re.I)
_SEED_ALLOWED = (0, 1)


def _has_tool_calls(message: dict) -> bool:
    calls = message.get('tool_calls')
    if calls is None:
        calls = message.get('function_call')
    if isinstance(calls, list):
        return len(calls) > 0
    return calls is not None


def _joinable_content(content: object) -> bool:
    if isinstance(content, str):
        return True
    return isinstance(content, list) and all(
        isinstance(part, dict) for part in content)


def _content_parts(content: object) -> list:
    if isinstance(content, list):
        return list(content)
    if isinstance(content, str):
        return [{'type': 'text', 'text': content}]
    return []


def _join_content(left: object, right: object) -> object:
    if isinstance(left, str) and isinstance(right, str):
        return f'{left}\n\n{right}'
    return _content_parts(left) + _content_parts(right)


def merge_consecutive_turns(messages: list) -> list | None:
    """把相邻同 role 的消息并成一条（`tool` 与带 tool_calls 的不并）。

    `/api/v1`（同一网关）拒绝不严格的 user/assistant 交替：连续两条 user
    直接回泛化 400。合并不丢内容——字符串用空行连接，content parts 拼接。
    没有可合并的返回 None，调用方保留原列表。不修改入参消息对象。
    """
    if not isinstance(messages, list) or len(messages) < 2:
        return None
    merged: list = []
    touched = False
    for message in messages:
        last = merged[-1] if merged else None
        if (isinstance(last, dict) and isinstance(message, dict)
                and last.get('role') == message.get('role')
                and last.get('role') != 'tool'
                and not _has_tool_calls(last)
                and not _has_tool_calls(message)
                and _joinable_content(last.get('content'))
                and _joinable_content(message.get('content'))):
            merged[-1] = {**last, 'content': _join_content(
                last.get('content'), message.get('content'))}
            touched = True
        else:
            merged.append(message)
    return merged if touched else None


def _thinking_for(model: str, opts: dict) -> dict:
    """决定下发的 `thinking` 取值（magpie `prepareChatBody` 同口径）。"""
    explicit = opts.get('thinking')
    if isinstance(explicit, dict) and explicit:
        return dict(explicit)
    if explicit is False or opts.get('enable_thinking') is False:
        return dict(_THINKING_OFF)
    effort = str(opts.get('reasoning_effort') or '').strip().lower()
    if effort in ('none', 'off', 'disabled'):
        return dict(_THINKING_OFF)
    if _NO_THINKING_MODELS.match(str(model or '')):
        # GLM-5.3 带 thinking 会把预算全花在思考上，content 为空。
        return dict(_THINKING_OFF)
    tools = opts.get('tools')
    if (_DEEPSEEK_TOOLS_OFF.match(str(model or ''))
            and isinstance(tools, list) and tools
            and opts.get('tool_choice') != 'none'):
        return dict(_THINKING_OFF)
    # 默认显式开启：不写时网关把思考混进 content，客户端会当成正文。
    return dict(_THINKING_ON)


def sanitize_params(body: dict) -> None:
    """去掉网关不认的 `seed` / `stop` 形状（原地修改）。

    seed 只认 0/1；stop 只认单个字符串（单元素数组等价转换，空/多项丢弃）。
    """
    if 'seed' in body:
        seed = body.get('seed')
        if isinstance(seed, bool) or seed not in _SEED_ALLOWED:
            body.pop('seed', None)
    stop = body.get('stop')
    if isinstance(stop, list):
        if len(stop) == 1 and isinstance(stop[0], str):
            body['stop'] = stop[0]
        else:
            body.pop('stop', None)
    elif stop is not None and not isinstance(stop, str):
        body.pop('stop', None)


def build_chat_body(messages: list[dict], model: str, chat_id: str,
                    options: dict | None = None) -> dict:
    """原生 OpenAI 请求体 + CodeArts 需要的亲和与形状修补。"""
    # 图片 base64 总量超限时**出站前**本地 400：上游只回不可行动的 413，
    # 且错误信息看不出是图片问题（见 _image_body_bytes）。
    if _image_body_bytes(messages) > IMAGE_BODY_LIMIT_BYTES:
        raise PlatformError(
            '图片过大：单请求 base64 总量超过 '
            f'{IMAGE_BODY_LIMIT_BYTES // (1024 * 1024)} MiB，'
            '请压缩或减少图片后重试', status=400, code='image_too_large')
    opts = options if isinstance(options, dict) else {}
    turns = merge_consecutive_turns(messages)
    body: dict[str, Any] = {
        'model': model,
        'stream': True,
        'messages': turns if turns is not None else messages,
        'prompt_cache_key': chat_id,
        'tool_stream': True,
        'chat_id': chat_id,
    }
    for key in ('reasoning_effort', 'max_tokens', 'max_completion_tokens',
                'temperature', 'top_p', 'tools', 'tool_choice', 'seed',
                'stop'):
        if opts.get(key) not in (None, '', [], {}):
            body[key] = opts[key]
    if body.get('tools') and body.get('tool_choice') in (None, ''):
        body.pop('tool_choice', None)
    sanitize_params(body)
    body['thinking'] = _thinking_for(model, opts)
    # 一条坏 pattern 会让上游把整个 tools 数组判成 11133/11129（请求级失败），
    # 出站前把 NUL / RE2 编不过的 pattern 摘掉，见 platforms/toolschema.py。
    sanitize_tools(body)
    return body


def _chat_headers(cred: Credential, body: bytes, *, chat_id: str = '',
                  session_id: str = '', benefit: bool = False) -> dict[str, str]:
    """聊天请求头：`maas_type` 必须在签名**之前**加上（计入 SignedHeaders）。"""
    url = C.SNAP_HOST + C.EP_CHAT_V2
    headers = {
        'Content-Type': 'application/json',
        'Accept': 'text/event-stream',
        'x-auth-token': cred.security_token,
        'x-snap-traceid': uuid.uuid4().hex,
        'X-Language': C.LANGUAGE,
        'app-id': C.APP_ID,
        'is_confidential': 'false',
    }
    if benefit:
        headers[C.HEADER_MAAS_TYPE] = C.MAAS_BENEFIT
    signed = _signed(cred, 'POST', url, headers, body)
    # Chat-Id / Session-Id 在签名之后设置（官方客户端也是这个顺序）。
    if chat_id:
        signed['Chat-Id'] = chat_id
    if session_id:
        signed['Session-Id'] = session_id
    return signed


class ChatStream:
    """已通过首帧校验的上游 SSE 流。

    `prefetched` 是校验阶段已经读掉的原始行，`iter_events` 会先重放它们，
    再接着读 `response`。
    """

    def __init__(self, response: httpx.Response, lines: AsyncIterator[str],
                 prefetched: list[str]) -> None:
        self.response = response
        self._lines = lines
        self.prefetched = prefetched

    async def aclose(self) -> None:
        try:
            await self.response.aclose()
        except Exception:  # noqa: BLE001
            pass


def _role_only(payload: object) -> bool:
    """只有 `role` 的首帧：上游可能在它之后才吐业务错误。"""
    if not isinstance(payload, dict):
        return False
    choices = payload.get('choices')
    if not isinstance(choices, list) or len(choices) != 1:
        return False
    choice = choices[0] if isinstance(choices[0], dict) else {}
    delta = choice.get('delta')
    if not isinstance(delta, dict):
        return False
    if delta.get('role') != 'assistant' or choice.get('finish_reason'):
        return False
    return not any(key != 'role' and value not in (None, '')
                   for key, value in delta.items())


def embedded_error(payload: object) -> PlatformError | None:
    """识别 HTTP 200 里内嵌的业务错误。"""
    if not isinstance(payload, dict):
        return None
    code = _code_of(payload)
    if _is_success_code(code):
        return None
    text = ' '.join(filter(None, (_message_of(payload), code))).strip()
    return PlatformError(text or 'CodeArts 上游返回错误',
                         status=_status_for(text), code='upstream_error',
                         payload=payload)


async def open_chat(cred: Credential, payload: dict, *, chat_id: str = '',
                    session_id: str = '', benefit: bool = False,
                    proxy: str | None = None,
                    idle_timeout: float = C.CHAT_IDLE_TIMEOUT,
                    inject_thinking: bool = True) -> ChatStream:
    """发起流式对话，并在返回前完成首帧业务错误校验。"""
    if cred.permanent:
        return await _open_chat_permanent(
            cred, payload, proxy=proxy, idle_timeout=idle_timeout,
            inject_thinking=inject_thinking)
    body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    # 只在 WB_CODEARTS_DUMP_DIR 打开时落盘，且不含请求头。
    _dump_json('chat-request', payload)
    headers = _chat_headers(cred, body, chat_id=chat_id,
                            session_id=session_id, benefit=benefit)
    url = C.SNAP_HOST + C.EP_CHAT_V2
    try:
        response = await _request('POST', url, headers=headers, body=body,
                                  proxy=proxy, timeout=idle_timeout,
                                  stream=True)
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc
    if response.status_code >= 400:
        _, data = await _read_error(response)
        error = classify(response.status_code, data, 'CodeArts 对话失败')
        if error is not None:
            raise error
        raise PlatformError('CodeArts 对话失败', status=502,
                            code='upstream_error', payload=data)

    lines = response.aiter_lines()
    prefetched: list[str] = []
    pending_event = ''
    saw_role = False
    try:
        while len(prefetched) < 4096:
            try:
                line = await lines.__anext__()
            except StopAsyncIteration:
                break
            except httpx.HTTPError as exc:
                raise _network_error(exc) from exc
            prefetched.append(line)
            event, data = _scan_line(line, pending_event)
            if event is not None:
                pending_event = event
                continue
            if data is None:
                continue
            pending_event = ''
            if data.strip() == '[DONE]':
                break
            try:
                obj = json.loads(data)
            except ValueError:
                continue
            error = embedded_error(obj)
            if error is not None and (not saw_role or C.is_model_error(
                    error.message + ' ' + _code_of(obj))):
                await _close_quietly(response)
                raise error
            if not saw_role and _role_only(obj):
                saw_role = True
                continue
            break
    except BaseException:
        await _close_quietly(response)
        raise
    return ChatStream(response, lines, prefetched)


async def _close_quietly(response: httpx.Response) -> None:
    try:
        await response.aclose()
    except Exception:  # noqa: BLE001
        pass


def _scan_line(line: str, pending_event: str) \
        -> tuple[str | None, str | None]:
    """解析一行 SSE。

    返回 `(event, None)` = 这一行是 `event:`；`(None, data)` = 数据行；
    `(None, None)` = 其他（注释 / 空行 / 保活）。
    """
    text = str(line or '').rstrip('\r')
    if text.startswith('event:'):
        return text[6:].strip(), None
    if text.startswith('data:'):
        data = text[5:].strip()
        if not data:
            return None, None
        return None, data
    if text.startswith(':') or not text.strip():
        return None, None
    # 少数版本直接吐裸 JSON 行（没有 data: 前缀）。
    stripped = text.strip()
    if stripped.startswith('{'):
        return None, stripped
    return None, None


async def iter_events(stream: ChatStream) -> AsyncIterator[tuple[str, object]]:
    """把 SSE 读成 `(event, payload)`；`[DONE]` 结束。

    `WB_CODEARTS_DUMP_DIR` 打开时，顺带把上游原始行落盘（`chat-stream-*.sse`），
    用于核对工具调用分片与 `finish_reason`；默认不写。
    """
    dump = _StreamDump('chat-stream')
    try:
        pending_event = ''
        for line in stream.prefetched:
            dump.write(line)
            event, data = _scan_line(line, pending_event)
            if event is not None:
                pending_event = event
                continue
            if data is None:
                continue
            if data.strip() == '[DONE]':
                return
            try:
                payload = json.loads(data)
            except ValueError:
                pending_event = ''
                continue
            yield pending_event.lower(), payload
            pending_event = ''
        async for line in stream._lines:
            dump.write(line)
            event, data = _scan_line(line, pending_event)
            if event is not None:
                pending_event = event
                continue
            if data is None:
                continue
            if data.strip() == '[DONE]':
                return
            try:
                payload = json.loads(data)
            except ValueError:
                pending_event = ''
                continue
            yield pending_event.lower(), payload
            pending_event = ''
    finally:
        dump.close()


# ── SSE 语义 → OpenAI chunk ─────────────────────────────────
_QA_BLOCKERS = ('import ', 'def ', 'class ', 'func ', 'package ', 'module ',
                'struct ', 'interface ')


def is_structured_qa(payload: object) -> bool:
    """是否是「相关追问」式的结构化问答对象（不是正文）。"""
    if not isinstance(payload, dict):
        return False
    question, answer = payload.get('question'), payload.get('answer')
    if not isinstance(question, str) or not isinstance(answer, str):
        return False
    if not question or len(question) > 500:
        return False
    if not answer or len(answer) > 100:
        return False
    low = answer.lower()
    if any(marker in low for marker in _QA_BLOCKERS):
        return False
    options = payload.get('options')
    if options is not None:
        if not isinstance(options, list) or not 2 <= len(options) <= 10:
            return False
    return True


def unwrap_qa(text: str) -> str:
    """剥掉 ```markdown / ```json 包装；内容本身是 QA JSON 时取 `answer`。"""
    raw = str(text or '')
    trimmed = raw.strip()
    parsed = _parse_qa_json(trimmed)
    if parsed is not None:
        return str(parsed.get('answer') or '')
    if raw.startswith('```'):
        lines = trimmed.split('\n')
        if len(lines) >= 3 and lines[-1].strip() == '```':
            first = lines[0].strip().lower()
            if first.startswith('```'):
                content = '\n'.join(lines[1:-1])
                parsed = _parse_qa_json(content.strip())
                if parsed is not None:
                    return str(parsed.get('answer') or '')
                return content
    return raw


def _parse_qa_json(text: str) -> dict | None:
    if not text.startswith('{'):
        return None
    try:
        obj = json.loads(text)
    except ValueError:
        return None
    return obj if is_structured_qa(obj) else None


class StreamTranslator:
    """把 CodeArts 的事件序列翻译成 OpenAI chunk。

    `text` 是**累计全文**，所以这里记「已发出去的字符数」，每次只发新增部分；
    增量事件（`delta.content`）则直接追加。两类事件混用也不会重复。
    """

    def __init__(self, model: str) -> None:
        self.model = model
        self.id = f'chatcmpl-{uuid.uuid4().hex[:24]}'
        self.created = int(time.time())
        self.content = ''
        self.reasoning = ''
        self.finish = ''
        self.usage: dict = {}
        self.tool_calls: dict[int, dict] = {}
        self._sent_content = 0
        self._sent_reasoning = 0
        self._sent_call_args: dict[int, int] = {}
        self._sent_call_name: dict[int, str] = {}
        self._role_sent = False

    # ── 对外 ──
    def feed(self, event: str, payload: object) -> list[dict]:
        """应用一个事件，返回本次新增的 chunk。"""
        if not isinstance(payload, dict):
            return []
        if event in ('reasoning', 'thinking', 'onreasoning', 'onthinking'):
            self._apply_reasoning(payload)
            return self._drain()
        if event in ('done', 'end', 'finish'):
            self._raise_if_error(payload)
            finish = _first(payload.get('finish_reason'), payload.get('finish'),
                            payload.get('reason'))
            self.finish = finish or 'stop'
            self._apply_usage(payload)
            return self._drain()
        if event not in ('', 'data', 'onanswer', 'answer', 'delta', 'message',
                         'content'):
            return []
        self._raise_if_error(payload)
        self._apply_usage(payload)
        delta = _delta_of(payload)
        if delta is not None:
            self._apply_delta(delta)
            finish = _finish_of(payload)
            if finish:
                self.finish = finish
            return self._drain()
        text = _first(payload.get('text'), payload.get('content'))
        if isinstance(payload.get('delta'), str):
            text = str(payload['delta'])
        if text:
            if text in ('[DONE]', 'done') or text.strip() == '[DONE]':
                self.finish = self.finish or 'stop'
                return self._drain()
            # 累计全文：替换而不是追加。
            self.content = text
            return self._drain()
        if 'usage' in payload and not payload.get('choices'):
            # 纯 usage 帧：正文为空。**必须**放在 text 之后——上游常把 usage
            # 挂在最后一个带 text 的帧上，先判 usage 会把那段正文整段丢掉。
            self.finish = self.finish or 'stop'
            return self._drain()
        output = payload.get('output')
        if isinstance(output, list) and output:
            joined = ''.join(
                str(item.get('text') or '') for item in output
                if isinstance(item, dict) and item.get('type') == 'output_text')
            if joined:
                self.content = joined
                return self._drain()
        if not self.content and is_structured_qa(payload):
            self.content = str(payload.get('answer') or '')
            return self._drain()
        return []

    def finish_chunks(self) -> list[dict]:
        """收尾：补 finish_reason 与 usage。"""
        if not self._role_sent:
            self._role_sent = True
            head = [self._chunk({'role': 'assistant'}, None)]
        else:
            head = []
        tail = self._drain()
        tail += self._drain_tool_calls(force=True)
        finish = self.finish or 'stop'
        # 有的上游在带 tool_calls 的帧里仍报 `stop`；客户端按 OpenAI 语义
        # 等 `tool_calls` 才会继续执行工具，这里统一成 `tool_calls`。
        if self.tool_calls and finish in ('stop', ''):
            finish = 'tool_calls'
        return head + tail + [self._chunk({}, finish)]

    # ── 内部 ──
    def _raise_if_error(self, payload: dict) -> None:
        error = embedded_error(payload)
        if error is not None:
            raise error

    def _apply_usage(self, payload: dict) -> None:
        usage = payload.get('usage')
        if isinstance(usage, dict):
            self.usage.update(usage)
        prompt = _num(payload.get('prompt_tokens'))
        completion = _num(payload.get('completion_tokens'))
        if prompt is not None or completion is not None:
            self.usage.setdefault('prompt_tokens', int(prompt or 0))
            self.usage.setdefault('completion_tokens', int(completion or 0))
        # 上游的 usage 常常只有 prompt / completion 两项；补一个 total 供网关
        # 记账，别让下游各自去猜（有的客户端只读 total_tokens）。
        if 'total_tokens' not in self.usage and (
                'prompt_tokens' in self.usage
                or 'completion_tokens' in self.usage):
            self.usage['total_tokens'] = int(
                _num(self.usage.get('prompt_tokens')) or 0) + int(
                _num(self.usage.get('completion_tokens')) or 0)

    def _apply_reasoning(self, payload: dict) -> None:
        text = _first(payload.get('text'), payload.get('reasoning'),
                      payload.get('content'), payload.get('thinking'))
        if text:
            self.reasoning += text

    def _apply_delta(self, delta: dict) -> None:
        content = delta.get('content')
        if isinstance(content, str) and content:
            self.content += content
        think = delta.get('reasoning_content') or delta.get('reasoning')
        if isinstance(think, str) and think:
            self.reasoning += think
        calls = delta.get('tool_calls')
        if isinstance(calls, list):
            self._accumulate_tool_calls(calls)
        finish = delta.get('finish_reason')
        if finish:
            self.finish = str(finish)

    def _accumulate_tool_calls(self, calls: list) -> None:
        for position, raw in enumerate(calls):
            if not isinstance(raw, dict):
                continue
            try:
                index = int(raw.get('index', position))
            except (TypeError, ValueError):
                index = position
            call = self.tool_calls.setdefault(
                index, {'index': index, 'id': '', 'type': 'function',
                        'function': {'name': '', 'arguments': ''}})
            if raw.get('id') and not call['id']:
                call['id'] = str(raw['id'])
            if raw.get('type') and call['type'] == 'function':
                call['type'] = str(raw['type'])
            function = raw.get('function')
            if isinstance(function, dict):
                name = function.get('name')
                # 与桌面端一致：名字 / id 只认第一片，后续帧只累加参数。
                # 上游有些版本每帧都把完整名字带上，累加会得到
                # `write_filewrite_file`。
                if isinstance(name, str) and name and not call['function']['name']:
                    call['function']['name'] = name
                arguments = function.get('arguments')
                if isinstance(arguments, dict):
                    arguments = json.dumps(arguments, ensure_ascii=False)
                if isinstance(arguments, str) and arguments:
                    call['function']['arguments'] += arguments

    def _drain(self) -> list[dict]:
        out: list[dict] = []
        if not self._role_sent:
            self._role_sent = True
            out.append(self._chunk({'role': 'assistant'}, None))
        if len(self.content) > self._sent_content:
            out.append(self._chunk(
                {'content': self.content[self._sent_content:]}, None))
            self._sent_content = len(self.content)
        if len(self.reasoning) > self._sent_reasoning:
            out.append(self._chunk(
                {'reasoning_content': self.reasoning[self._sent_reasoning:]},
                None))
            self._sent_reasoning = len(self.reasoning)
        out.extend(self._drain_tool_calls())
        return out

    def _drain_tool_calls(self, force: bool = False) -> list[dict]:
        """把累计的 tool_calls 按 OpenAI 增量发出去。

        `_accumulate_tool_calls` 收的是完整字符串（上游按 index 分片累加），
        这里只发**新增部分**；第一次见到某个 index 时把 id / type / name 一起
        带上。以前只在非流式 `aggregate()` 里读 `tool_calls`，流式请求会丢掉
        工具调用——客户端看到正文结束、没有工具、`finish_reason=stop`，就表现
        成「回答突然中断」。
        """
        out: list[dict] = []
        for index in sorted(self.tool_calls):
            call = self.tool_calls[index]
            function = call.get('function') or {}
            name = str(function.get('name') or '')
            arguments = str(function.get('arguments') or '')
            sent_args = self._sent_call_args.get(index)
            if sent_args is None:
                # 只带 index 的空片先不发：等 id / name / 参数到了再发第一帧，
                # 否则会先用合成 id 占位，客户端的工具结果就对不上真实 id。
                if not force and not (call.get('id') or name or arguments):
                    continue
                delta = {
                    'index': index,
                    'id': str(call.get('id') or f'call_{index}'),
                    'type': str(call.get('type') or 'function'),
                    'function': {'name': name, 'arguments': arguments},
                }
                self._sent_call_args[index] = len(arguments)
                self._sent_call_name[index] = name
                out.append(self._chunk({'tool_calls': [delta]}, None))
                continue
            sent_name = self._sent_call_name.get(index, '')
            update: dict[str, str] = {}
            if name and name != sent_name:
                # 名称理论上一次到齐；分了片就只补剩余部分，避免客户端把名字
                # 拼成 `write_filewrite_file`。
                update['name'] = name[len(sent_name):] \
                    if name.startswith(sent_name) else name
                self._sent_call_name[index] = name
            if len(arguments) > sent_args:
                update['arguments'] = arguments[sent_args:]
                self._sent_call_args[index] = len(arguments)
            if update:
                out.append(self._chunk({'tool_calls': [{
                    'index': index, 'function': update}]}, None))
        return out

    def _chunk(self, delta: dict, finish: str | None) -> dict:
        chunk: dict[str, Any] = {
            'id': self.id,
            'object': 'chat.completion.chunk',
            'created': self.created,
            'model': self.model,
            'choices': [{'index': 0, 'delta': delta,
                         'finish_reason': finish}],
        }
        if finish is not None and self.usage:
            chunk['usage'] = self.usage
        return chunk


def _delta_of(payload: dict) -> dict | None:
    if isinstance(payload.get('delta'), dict):
        return payload['delta']
    choices = payload.get('choices')
    if not isinstance(choices, list) or not choices:
        return None
    choice = choices[0] if isinstance(choices[0], dict) else {}
    delta = choice.get('delta')
    return delta if isinstance(delta, dict) else None


def _finish_of(payload: dict) -> str:
    """`finish_reason` 的位置：顶层或 `choices[0]` 的兄弟字段。

    上游（CodeArts v2）把 `finish_reason` 放在 choice 里，而 `_delta_of` 只
    取 `delta`；不单独读一次就会把 `tool_calls` / `length` 都当成 `stop`。
    """
    text = str(payload.get('finish_reason') or '').strip()
    if text:
        return text
    choices = payload.get('choices')
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        return str(choices[0].get('finish_reason') or '').strip()
    return ''


def aggregate(events: list[tuple[str, object]], model: str) -> dict:
    """把一串事件聚合成 `chat.completion`（非流式请求用）。"""
    translator = StreamTranslator(model)
    for event, payload in events:
        translator.feed(event, payload)
    content = unwrap_qa(translator.content)
    message: dict[str, Any] = {'role': 'assistant', 'content': content}
    if translator.reasoning:
        message['reasoning_content'] = translator.reasoning
    if translator.tool_calls:
        message['tool_calls'] = [translator.tool_calls[index]
                                 for index in sorted(translator.tool_calls)]
        if not content:
            message['content'] = None
    usage = translator.usage or {'prompt_tokens': 0, 'completion_tokens': 0,
                                 'total_tokens': 0}
    finish = translator.finish or 'stop'
    # 与 finish_chunks 同口径：带工具调用时上游常仍报 `stop`，客户端按
    # `tool_calls` 才会去执行工具。
    if translator.tool_calls and finish in ('stop', ''):
        finish = 'tool_calls'
    return {
        'id': translator.id,
        'object': 'chat.completion',
        'created': translator.created,
        'model': model,
        'choices': [{'index': 0, 'message': message,
                     'finish_reason': finish}],
        'usage': usage,
    }


# ── 积分余额 / 签到 ─────────────────────────────────────────
def _metric_of(metrics: list, name: str) -> dict | None:
    for item in metrics:
        if isinstance(item, dict) and item.get('name') == name:
            return item
    return None


def _metric_category(metrics: list, name: str) -> dict | None:
    """分类用量（基础 / 按需 / 赠送），口径与桌面端一致。"""
    metric = _metric_of(metrics, name)
    if not isinstance(metric, dict):
        return None
    if metric.get('package_credit_amount') is None \
            or metric.get('package_credit_used') is None:
        return None
    return {
        'total': _num(metric.get('package_credit_amount')) or 0.0,
        'used': _num(metric.get('package_credit_used')) or 0.0,
        'expiring': _num(metric.get('package_credit_expiring_amount')) or 0.0,
    }


# 上游套餐状态 → 面板口径。
PACKAGE_STATUS = {'normal': 'active', 'closed': 'expired', 'freeze': 'frozen'}


def parse_credit_package(payload: object) -> dict | None:
    """解析 `/snap-manager/v1/statistics/plugin` 的积分套餐。

    响应形状（桌面端 `CreditPackageService.extractFromResponse` 同款）：

        {metrics: [{name: "usageTotalPackageCredit",
                    package_credit_amount, package_credit_used,
                    package_credit_remain, package_credit_expiring_amount,
                    value}], package: {...}, end_date, ...}

    `usageTotalPackageCredit` 是主池；`basic / ondemand / bonus` 是分类用量。
    没有主池指标时返回 None——面板据此回退到「签到累计领取量」，而不是把
    0 当成「积分用完了」。
    """
    body = payload if isinstance(payload, dict) else {}
    inner = body.get('data')
    if isinstance(inner, dict) and ('metrics' in inner or 'package' in inner):
        # 少数网关把业务实体包在 `data` 里；两种形状都认。
        body = inner
    metrics = body.get('metrics')
    if not isinstance(metrics, list):
        return None
    total = _metric_of(metrics, 'usageTotalPackageCredit')
    if not isinstance(total, dict):
        return None
    amount = _num(total.get('package_credit_amount')) or 0.0
    used = _num(total.get('package_credit_used')) or 0.0
    remain = _num(total.get('package_credit_remain'))
    if remain is None:
        remain = max(amount - used, 0.0)
    percentage = _num(total.get('value'))
    if percentage is None:
        percentage = (used / amount * 100.0) if amount > 0 else 0.0
    package = body.get('package') if isinstance(body.get('package'), dict) else {}
    status = str(package.get('status') or '').strip().lower()
    return {
        'total': amount,
        'used': used,
        'remaining': remain,
        'expiring': _num(total.get('package_credit_expiring_amount')) or 0.0,
        'percentage': percentage,
        'reset_at': _parse_time(body.get('end_date')),
        'start_at': _parse_time(body.get('start_date')),
        'status': PACKAGE_STATUS.get(status, status),
        'package_name': _first(package.get('package_name_cn'),
                               package.get('package_name_en')),
        'spec_code': str(package.get('spec_code') or ''),
        'is_credit_package': bool(package.get('is_credit_package')),
        'is_token_package': bool(package.get('is_token_package')),
        'basic': _metric_category(metrics, 'usageBasicPackageCredit'),
        'ondemand': _metric_category(metrics, 'usageOnDemandPackageCredit'),
        'bonus': _metric_category(metrics, 'usageBonusPackageCredit'),
    }


async def fetch_credit_package(cred: Credential, *, proxy: str | None = None,
                               timeout: float = C.CREDITS_TIMEOUT) -> dict | None:
    """查询套餐积分余额（桌面端右上角「剩余 / 已用」的口径）。

    与 `/v1/current/user` 同主机、同 `SDK-HMAC-SHA256` 签名；`x-auth-token`
    也要在签名之前加入，桌面客户端会把它和其他头一起计入 SignedHeaders。
    """
    url = C.SNAP_MANAGER + C.EP_CREDIT_STATISTICS
    headers = _signed(cred, 'GET', url, {
        'Content-Type': 'application/json',
        'Accept': 'application/json',
        'X-Language': C.LANGUAGE,
        'x-auth-token': cred.security_token,
        'plugin-name': C.PLUGIN_NAME,
        'plugin-version': C.PLUGIN_VERSION,
    })
    try:
        response = await _request('GET', url, headers=headers, proxy=proxy,
                                  timeout=timeout)
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc
    data = _json(response)
    _dump_json('credit', data if data is not None
               else {'raw': response.text[:20000]})
    error = classify(response.status_code, data, '查询 CodeArts 积分余额失败')
    if error is not None:
        raise error
    return parse_credit_package(data)


# ── 签到 ────────────────────────────────────────────────────
async def _credit_request(method: str, path: str, payload: object,
                          cred: Credential, *, proxy: str | None,
                          timeout: float) -> object:
    """积分活动接口：snap 根路径（**不带** `/snap-manager`）+ PromptCenter。"""
    url = C.SNAP_HOST + path
    body = (json.dumps(payload, ensure_ascii=False).encode('utf-8')
            if payload is not None else b'')
    # 26.11 客户端给 /v1/ops/* 也带上 plugin-name / plugin-version 与
    # `x-snap-traceid`（32 位 hex），与对话请求保持一套客户端标识。
    headers = _signed(cred, method, url,
                      {'Content-Type': 'application/json',
                       'X-Language': C.LANGUAGE,
                       'x-snap-traceid': uuid.uuid4().hex,
                       'plugin-name': C.PLUGIN_NAME,
                       'plugin-version': C.PLUGIN_VERSION,
                       'Agent-Type': C.AGENT_TYPE_PROMPT_CENTER}, body)
    try:
        response = await _request(method, url, headers=headers, body=body,
                                  proxy=proxy, timeout=timeout)
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc
    data = _json(response)
    error = classify(response.status_code, data, 'CodeArts 积分活动接口失败')
    if error is not None:
        raise error
    body_obj = data if isinstance(data, dict) else {}
    if not _is_success_code(_code_of(body_obj)):
        raise PlatformError(
            f'CodeArts 积分活动接口返回错误：{_message_of(body_obj)}',
            status=400, code='credit_failed', payload=body_obj)
    return body_obj.get('data')


async def fetch_campaigns(cred: Credential, *, proxy: str | None = None,
                          timeout: float = C.CREDITS_TIMEOUT) -> list[dict]:
    data = await _credit_request(
        'GET', f'{C.EP_CREDIT_DELIVERY}?channel={C.CREDIT_CHANNEL}', None,
        cred, proxy=proxy, timeout=timeout)
    items = data.get('items') if isinstance(data, dict) else None
    if items is None:
        raise PlatformError('CodeArts 积分活动响应缺少 data.items',
                            status=502, code='credits_bad_response',
                            payload=data)
    return [item for item in items if isinstance(item, dict)] \
        if isinstance(items, list) else []


async def _claim(cred: Credential, campaign_id: int, *, proxy: str | None,
                 timeout: float, benefit_id: str = '') -> None:
    # 幂等键格式与客户端一致：claim_<campaignId>_<benefitId|all>_<毫秒>。
    payload = {
        'campaignId': campaign_id,
        'channel': C.CREDIT_CHANNEL,
        'idempotentKey': (f'claim_{campaign_id}_{benefit_id or "all"}_'
                          f'{int(time.time() * 1000)}'),
    }
    if benefit_id:
        payload['benefitId'] = benefit_id
    await _credit_request('POST', C.EP_CREDIT_CLAIM, payload, cred,
                          proxy=proxy, timeout=timeout)


async def _confirm(cred: Credential, campaign_id: int, *, proxy: str | None,
                   timeout: float) -> None:
    await _credit_request('POST', C.EP_CREDIT_CONFIRM,
                          {'campaignId': campaign_id}, cred, proxy=proxy,
                          timeout=timeout)


def _parse_time(value: object) -> float:
    text = str(value or '').strip()
    if not text:
        return 0.0
    return store.epoch_from_iso(text)


def _campaign_kind(campaign: dict) -> str:
    return str(campaign.get('type') or '').strip().upper()


def _campaign_selected(campaign: dict, campaign_id: int) -> bool:
    """只领每日签到 / 新用户。

    活动 ID 会变（2026-11 是 34 / 62，旧版是 1 / 4），所以优先按 `type`
    判定；响应里缺 `type` 时才退回 ID 白名单。学生认证（STUDENT_CERTIFIED）
    要人工认证，绝不自动领。
    """
    kind = _campaign_kind(campaign)
    if kind:
        return kind in C.CREDIT_CAMPAIGN_TYPES
    return campaign_id in C.CREDIT_CAMPAIGNS


# 已经入账的状态：CLAIMED 是 claim 成功待 confirm，CONFIRMED / CONSUMED 是
# 上游确认到账。AUTO_GRANT（新用户注册）由上游直接发放，也落在 CLAIMED。
_CREDITED_STATUS = ('CLAIMED', 'CONFIRMED', 'CONSUMED')


def claimed_credits(campaigns: Iterable[dict]) -> float:
    """活动列表里**已经领取 / 到账**的积分合计。

    为什么需要它：插件协议没有余额接口，而「第一天就没领到」（比如导入前已经
    在官方 IDE 领过签到、新用户 300 是 AUTO_GRANT 直接入账）会让本地的
    `creditsAwarded` 一直是 0。这里按当前活动列表补一个可核对的数字：
    只统计每日签到 / 新用户两类，只统计已到账状态，同一活动只算一次。

    它不是账户余额（活动列表只保留当前周期），调用方必须如实标注
    `source`，不能拿它冒充余额。
    """
    total = 0.0
    seen: set[int] = set()
    for campaign in campaigns:
        if not isinstance(campaign, dict):
            continue
        try:
            campaign_id = int(campaign.get('campaignId'))
        except (TypeError, ValueError):
            continue
        if campaign_id in seen or not _campaign_selected(campaign,
                                                         campaign_id):
            continue
        unit = str(campaign.get('benefitUnit') or '')
        if unit and unit != 'CREDIT':
            continue
        status = str(campaign.get('status') or '').strip().upper()
        if status not in _CREDITED_STATUS:
            continue
        amount = _num(campaign.get('pendingTotalAmount'))
        if not amount:
            amount = _num(campaign.get('benefitAmount'))
        if not amount or amount <= 0:
            continue
        total += float(amount)
        seen.add(campaign_id)
    return total


def checkin_state(campaigns: Iterable[dict]) -> dict:
    """从活动列表里读「今日签到」状态（只读，不发请求）。

    桌面端把每日签到的 `CLAIMED` / `CONFIRMED` / `CONSUMED` 都显示成「今日已
    领」（按钮文案见活动 `displayConfig.claimButtonText`）。这里用同一判据，
    并且要求当前**不可再领**（`claimable` 为假）才算今天领过——上游若把状态
    留在旧值、却又允许再领，不能被误判成「已签到」。

    返回 `known=False` 表示列表里没有每日签到活动：调用方应保留本地记录，
    不要把它当成「今天没签」。
    """
    for campaign in campaigns:
        if not isinstance(campaign, dict):
            continue
        try:
            campaign_id = int(campaign.get('campaignId'))
        except (TypeError, ValueError):
            continue
        kind = _campaign_kind(campaign)
        if kind:
            if kind != 'USER_LOGIN':
                continue
        elif campaign_id not in C.CREDIT_CAMPAIGNS:
            continue
        status = str(campaign.get('status') or '').strip().upper()
        amount = _num(campaign.get('pendingTotalAmount'))
        if not amount:
            amount = _num(campaign.get('benefitAmount'))
        checked = status in _CREDITED_STATUS and not campaign.get('claimable')
        return {
            'known': True,
            'checked_in': checked,
            # 已签到时上游的 `pendingTotalAmount` 是 0，当天金额要看 benefitAmount。
            'credits': float(amount) if checked and amount else None,
            'campaign_id': campaign_id,
            'status': status,
        }
    return {'known': False, 'checked_in': False, 'credits': None,
            'campaign_id': None, 'status': ''}


async def checkin(cred: Credential, *, proxy: str | None = None,
                  timeout: float = C.CREDITS_TIMEOUT) -> dict:
    """领取每日签到（`USER_LOGIN`）与新用户（`NEW_USER_REGISTER`）积分。

    2026-11 实测：每日签到是 campaignId 34「每日签到领50积分」（`ELIGIBLE`
    且 `claimable` 才 claim，`pendingTotalAmount` 就是当天 50）；新用户是 62
    「新用户注册送 300 积分」，`triggerMode=AUTO_GRANT`，上游自动入账，不需要
    claim/confirm。学生认证等要人工认证的活动一律跳过。

    `CLAIMED` 只补 confirm（崩溃恢复，不再记一次积分）。同一账号的领取必须
    由调用方串行化。
    """
    campaigns = await fetch_campaigns(cred, proxy=proxy, timeout=timeout)
    now = time.time()
    results: list[dict] = []
    total = 0.0
    ok = True
    for campaign in campaigns:
        try:
            campaign_id = int(campaign.get('campaignId'))
        except (TypeError, ValueError):
            continue
        if not _campaign_selected(campaign, campaign_id):
            continue
        unit = str(campaign.get('benefitUnit') or '')
        if unit and unit != 'CREDIT':
            continue
        extra = campaign.get('extra') if isinstance(campaign.get('extra'),
                                                    dict) else {}
        title = str(campaign.get('title') or f'积分活动 {campaign_id}')
        status = str(campaign.get('status') or '').strip().upper()
        trigger_mode = str(extra.get('triggerMode') or '').strip().upper()
        benefit_id = str(campaign.get('benefitId')
                         or campaign.get('benefit_id') or '').strip()
        result = {'campaign_id': campaign_id, 'title': title, 'ok': True,
                  'status': status, 'credits': 0.0, 'message': ''}
        end = _parse_time(extra.get('endTime'))
        start = _parse_time(extra.get('startTime'))
        if end and now >= end:
            result['message'] = '活动已结束'
            results.append(result)
            continue
        if start and now < start:
            result['message'] = '活动尚未开始'
            results.append(result)
            continue
        if status in ('CONFIRMED', 'CONSUMED'):
            result['message'] = '已领取'
            results.append(result)
            continue
        if trigger_mode == 'AUTO_GRANT':
            # 新用户注册等自动发放活动：上游直接入账，没有 claim/confirm。
            amount = _num(campaign.get('pendingTotalAmount'))
            if not amount:
                amount = _num(campaign.get('benefitAmount'))
            result['credits'] = float(amount or 0)
            result['message'] = {
                'CLAIMED': '已自动发放',
                'CONFIRMED': '已到账',
                'CONSUMED': '已到账',
            }.get(status, '自动发放，无需领取')
            results.append(result)
            continue
        if status == 'ELIGIBLE':
            if not campaign.get('claimable'):
                result['ok'] = False
                result['message'] = '暂不可领取，稍后重试'
                ok = False
                results.append(result)
                continue
            try:
                await _claim(cred, campaign_id, benefit_id=benefit_id,
                             proxy=proxy, timeout=timeout)
            except PlatformError as exc:
                result['ok'] = False
                result['message'] = exc.message
                ok = False
                results.append(result)
                continue
            result['status'] = 'CLAIMED'
            amount = _num(campaign.get('pendingTotalAmount'))
            if not amount:
                amount = _num(campaign.get('benefitAmount'))
            result['credits'] = float(amount or 0)
        elif status != 'CLAIMED':
            result['message'] = ('未获得活动资格' if not status
                                 else f'未知活动状态 {status}')
            result['ok'] = False
            ok = False
            results.append(result)
            continue
        try:
            await _confirm(cred, campaign_id, proxy=proxy, timeout=timeout)
        except PlatformError as exc:
            result['ok'] = False
            result['message'] = f'已领取，确认失败：{exc.message}'
            ok = False
            results.append(result)
            continue
        result['status'] = 'CONFIRMED'
        if result['credits'] > 0:
            result['message'] = f'领取成功 +{result["credits"]:g} 积分'
        else:
            result['message'] = '已补确认'
        total += float(result['credits'] or 0)
        results.append(result)

    if not results:
        message = '无可领取的签到或新手活动'
    else:
        message = '; '.join(f'{item["title"]}: {item["message"]}'
                            for item in results)
    return {'ok': ok, 'credits': total, 'message': message,
            'campaigns': results,
            # 活动列表里已经到账的合计（含本轮的 claim）。本地从来没有记录过
            # 领取量时，适配器用它在不伪造余额的前提下给出一个可核对的数字。
            'claimed_total': claimed_credits(campaigns)}


# ── 永久 AK/SK 直连（参考 magpie-officeace-aksk） ──────────────
_CA_UNSET = object()
_CA_BATCHES_STATE: dict[str, tuple[float, list | None]] = {}
_ca_sleep = asyncio.sleep


def ca_redacted(ak: object, sk: object, text: object) -> str:
    out = str(text if text is not None else '')
    for secret in (ak, sk):
        value = str(secret or '')
        if value:
            out = out.replace(value, '[redacted]')
    return out[:197] + '...' if len(out) > 200 else out


def _ca_norm_num(value: float | int) -> float | int:
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    return value


def ca_num(value: object) -> float | int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        number = float(value)
        return _ca_norm_num(number) if math.isfinite(number) else 0
    if isinstance(value, str) and value.strip():
        try:
            number = float(value.strip())
        except ValueError:
            return 0
        return _ca_norm_num(number) if math.isfinite(number) else 0
    return 0


def ca_clamp(value: float | int) -> float | int:
    return min(100, max(0, value))


def ca_first_of(*values: object) -> str:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ''


def ca_safe_json(text: object) -> dict | list | None:
    if not isinstance(text, str) or not text:
        return None
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, (dict, list)) else None


def ca_format(value: object) -> str:
    number = float(value) if isinstance(value, (int, float)) and not isinstance(
        value, bool) else 0.0
    v = max(0.0, number if math.isfinite(number) else 0.0)
    if v >= 1e8:
        return f'{v / 1e8:.1f}亿'
    if v >= 1e4:
        return f'{v / 1e4:.1f}万'
    return str(int(math.floor(v + 0.5)))


def ca_vendor_date(value: object) -> int | float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if math.isfinite(number) and number > 0:
            return _ca_norm_num(number * 1000 if number < 1e11 else number)
        return 0
    if not isinstance(value, str) or not value.strip():
        return 0
    text = value.strip()
    if re.fullmatch(r'\d+', text):
        return ca_vendor_date(int(text))
    local = re.fullmatch(
        r'(\d{4}-\d{2}-\d{2})(?:[ T](\d{2}:\d{2}(?::\d{2})?))?', text)
    if local:
        parsed_text = f"{local.group(1)}T{local.group(2) or '00:00:00'}+08:00"
    else:
        parsed_text = text.replace('Z', '+00:00')
    try:
        parsed = datetime.fromisoformat(parsed_text)
    except ValueError:
        return 0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    ms = parsed.timestamp() * 1000.0
    return _ca_norm_num(round(ms))


def _ca_iso(ms: float | int) -> str:
    stamp = datetime.fromtimestamp(float(ms) / 1000.0, tz=timezone.utc)
    return (stamp.strftime('%Y-%m-%dT%H:%M:%S.')
            + f'{int(round(float(ms))) % 1000:03d}Z')


ca_iso = _ca_iso


def ca_normalize_model_id(model_id: object) -> object:
    if isinstance(model_id, str) and len(model_id) > 5:
        suffix = model_id[-5:]
        if suffix.startswith('-') and re.fullmatch(r'\d{4}', suffix[1:]):
            return model_id[:-5]
    return model_id


def ca_prettify(model_id: object) -> str:
    words = [word for word in re.split(r'[-_]', str(model_id or '')) if word]
    return ' '.join(word[:1].upper() + word[1:] for word in words)


def ca_session_id_of(auth: object) -> str:
    if isinstance(auth, dict):
        ak = str(auth.get('key') or auth.get('ak') or '')
    else:
        ak = str(auth or '')
    return hashlib.sha256(f'ca-session:{ak}'.encode('utf-8')).hexdigest()[:32]


def ca_tool_name_slots(body: dict) -> list[tuple[object, str]]:
    slots: list[tuple[object, str]] = []

    def slot(obj: object, key: str) -> None:
        if isinstance(obj, dict) and isinstance(obj.get(key), str):
            slots.append((obj, key))

    for tool in (body.get('tools') if isinstance(body.get('tools'), list)
                 else []):
        slot(tool.get('function') if isinstance(tool, dict) else None, 'name')
    for fn in (body.get('functions') if isinstance(body.get('functions'), list)
               else []):
        slot(fn, 'name')
    choice = body.get('tool_choice')
    if isinstance(choice, dict):
        slot(choice.get('function'), 'name')
    if isinstance(body.get('function_call'), dict):
        slot(body.get('function_call'), 'name')
    for message in (body.get('messages')
                    if isinstance(body.get('messages'), list) else []):
        if not isinstance(message, dict):
            continue
        for call in (message.get('tool_calls')
                     if isinstance(message.get('tool_calls'), list) else []):
            slot(call.get('function') if isinstance(call, dict) else None,
                 'name')
        slot(message.get('function_call'), 'name')
        if message.get('role') in ('tool', 'function'):
            slot(message, 'name')
    return slots


def ca_cut_tool_name(name: str, salt: int = 0) -> str:
    head = str(name)[:C.AKSK_TOOL_NAME_KEEP]
    if head and '\ud800' <= head[-1] <= '\udbff':
        head = head[:-1]
    seed = f'{name}\u0000{salt}' if salt else str(name)
    hex_digest = hashlib.sha256(seed.encode('utf-8')).hexdigest()
    return f'{head}_{hex_digest[:8]}'


def ca_shorten_tool_names(body: dict) -> dict[str, str] | None:
    slots = ca_tool_name_slots(body)
    if not any(len(obj[key]) > C.AKSK_TOOL_NAME_LIMIT
               for obj, key in slots):
        return None
    taken = {obj[key] for obj, key in slots
             if len(obj[key]) <= C.AKSK_TOOL_NAME_LIMIT}
    names: dict[str, str] = {}
    long_names = sorted({obj[key] for obj, key in slots
                         if len(obj[key]) > C.AKSK_TOOL_NAME_LIMIT})
    for name in long_names:
        cut = ca_cut_tool_name(name, 0)
        salt = 1
        while cut in taken or cut in names:
            cut = ca_cut_tool_name(name, salt)
            salt += 1
        names[cut] = name
    short = {name: cut for cut, name in names.items()}
    for obj, key in slots:
        cut = short.get(obj[key])
        if cut:
            obj[key] = cut
    return names


def ca_restore_tool_names(completion: dict, names: dict[str, str] | None) -> dict:
    if not names or not isinstance(completion, dict):
        return completion
    for choice in (completion.get('choices')
                   if isinstance(completion.get('choices'), list) else []):
        message = choice.get('message') if isinstance(choice, dict) else None
        if not isinstance(message, dict):
            continue
        for call in (message.get('tool_calls')
                     if isinstance(message.get('tool_calls'), list) else []):
            function = call.get('function') if isinstance(call, dict) else None
            if isinstance(function, dict) and function.get('name') in names:
                function['name'] = names[function['name']]
        fc = message.get('function_call')
        if isinstance(fc, dict) and fc.get('name') in names:
            fc['name'] = names[fc['name']]
    return completion


def ca_model_entry(model_id: str, name: str, *, context: object = 0) -> dict:
    context_value = int(ca_num(context) or 0) or 128000
    return _model_entry(model_id, name=name or model_id,
                        context=context_value,
                        max_tokens=C.AKSK_MAX_OUTPUT_TOKENS)


def ca_static_models() -> list[dict]:
    out: list[dict] = []
    for model_id, name in C.AKSK_CATALOG:
        context = C.AKSK_CONTEXT_WINDOWS.get(ca_normalize_model_id(model_id))
        out.append(ca_model_entry(model_id, name, context=context or 0))
    return out


def ca_parse_builtin(raw_list: object) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    items = raw_list if isinstance(raw_list, list) else []
    for item in items:
        if not isinstance(item, dict):
            continue
        model_id = item.get('model_id') if isinstance(item.get('model_id'),
                                                        str) else ''
        if not model_id or model_id in seen or item.get('enable') is False:
            continue
        base = ca_normalize_model_id(model_id)
        if re.search(r'-vl(-|$)', str(base), re.I):
            continue
        seen.add(model_id)
        raw_name = (ca_normalize_model_id(item.get('model_name'))
                    if isinstance(item.get('model_name'), str)
                    and item.get('model_name') else '')
        context = (ca_num(item.get('context_window'))
                   or C.AKSK_CONTEXT_WINDOWS.get(str(base)))
        out.append(ca_model_entry(
            model_id, str(raw_name or ca_prettify(base)), context=context))
    return out


def ca_error_code_of(text: object) -> str:
    match = re.search(
        r'"(?:error_code|code)"\s*:\s*"((?:[A-Za-z]+\.)*[A-Za-z]*[0-9][0-9A-Za-z.]*)"',
        str(text or ''))
    return match.group(1) if match else ''


def ca_error_message_of(text: object) -> str:
    match = re.search(r'"(?:error_msg|message)"\s*:\s*"((?:[^"\\]|\\.)*)"',
                      str(text or ''))
    if not match:
        return ''
    try:
        value = json.loads(f'"{match.group(1)}"')
    except ValueError:
        return match.group(1)
    return value if isinstance(value, str) else match.group(1)


def ca_embedded_error_status(code: object) -> int:
    text = str(code or '')
    if re.search(r'4291|8111\d|(^|\.)429(\.|$)', text):
        return 429
    if re.search(r'(^|\.)40[0-4](\.|$)|InferHub\.400[0-9]\.', text):
        return 400
    if re.search(r'InferHub\.001001020\.406|not multimodal', text, re.I):
        return 400
    return 502


def ca_sse_has_content(text: object) -> bool:
    for match in re.finditer(r'^data:\s*(.+)$', str(text or ''),
                             re.MULTILINE):
        payload = match.group(1).strip()
        if not payload or payload == '[DONE]':
            continue
        event = ca_safe_json(payload)
        if not isinstance(event, dict):
            continue
        choices = event.get('choices')
        first = (choices[0] if isinstance(choices, list) and choices
                 and isinstance(choices[0], dict) else None)
        if not first:
            continue
        delta = first.get('delta')
        if not isinstance(delta, dict):
            delta = first.get('message')
        if isinstance(delta, dict) and (
                delta.get('role') or delta.get('content')
                or delta.get('reasoning_content')
                or (isinstance(delta.get('tool_calls'), list)
                    and delta.get('tool_calls'))):
            return True
    return False


def ca_classify_head(text: object, done: bool) -> str | None:
    raw = str(text or '')
    if ca_sse_has_content(raw):
        return 'answer'
    if done:
        parsed = ca_safe_json(raw)
        if isinstance(parsed, dict) and isinstance(parsed.get('choices'),
                                                   list):
            return 'answer'
    code = ca_error_code_of(raw)
    if code:
        if done:
            return code
        tail = raw[raw.find(code):] if code in raw else ''
        return code if '\n' in tail else None
    if done or re.search(r'^data:\s*\[DONE\]\s*$', raw, re.MULTILINE):
        return 'answer'
    return None


def ca_fit_body(parsed: object, *, shorten: bool = True,
                inject_thinking: bool = True) -> dict | None:
    if (not isinstance(parsed, dict)
            or not isinstance(parsed.get('model'), str)
            or not isinstance(parsed.get('messages'), list)):
        return None
    body = dict(parsed)
    names = ca_shorten_tool_names(body) if shorten else None
    injected = inject_thinking and 'thinking' not in body
    if injected:
        body['thinking'] = dict(C.AKSK_ENABLE_THINKING)
    for key in ('max_tokens', 'max_completion_tokens'):
        value = body.get(key)
        if (isinstance(value, (int, float)) and not isinstance(value, bool)
                and value > C.AKSK_MAX_OUTPUT_TOKENS):
            body[key] = C.AKSK_MAX_OUTPUT_TOKENS
    fold = body.get('stream') is not True
    body['stream'] = True
    return {
        'body': json.dumps(body, ensure_ascii=False, separators=(',', ':')),
        'fold': fold,
        'injected': injected,
        'names': names,
    }


def ca_usage_of(raw: object, batches: object = None,
                now: float | None = None) -> dict:
    now_ms = (time.time() * 1000.0 if now is None else float(now))
    data = raw
    if isinstance(raw, dict) and isinstance(raw.get('code'), (int, float)) \
            and not isinstance(raw.get('code'), bool):
        code = raw.get('code')
        if code != 0:
            message = ca_first_of(raw.get('message'), raw.get('msg'))
            code_text = _ca_norm_num(code)
            return {'error': f'CodeArts code {code_text}'
                             + (f': {message}' if message else ''),
                    'windows': [], 'signIn': 'kept'}
        data = raw.get('data')
    if not isinstance(data, dict):
        return {'error': '订阅查询没有内容', 'windows': [], 'signIn': 'kept'}
    package = data.get('package') if isinstance(data.get('package'),
                                                dict) else {}
    plan = ca_first_of(package.get('package_name_cn'),
                       package.get('package_name_en'),
                       package.get('spec_code'))
    metrics = data.get('metrics') if isinstance(data.get('metrics'), list) \
        else []
    known = batches if isinstance(batches, list) else []
    windows: list[dict] = []
    credit_metrics = [
        item for item in metrics
        if isinstance(item, dict)
        and C.AKSK_CREDIT_METRIC_LABELS.get(str(item.get('name') or ''))]
    if credit_metrics or package.get('is_credit_package'):
        plan_ends = [ca_vendor_date(b.get('expiresAt')) for b in known
                     if isinstance(b, dict)
                     and b.get('metric') == C.AKSK_PACKAGE_TYPE_METRICS['basic']
                     and ca_vendor_date(b.get('expiresAt')) > now_ms]
        reset = min(plan_ends) if plan_ends else ca_vendor_date(
            data.get('end_date'))
        metric_of: list[tuple[dict, str]] = []
        total_label = C.AKSK_CREDIT_METRIC_LABELS[C.AKSK_TOTAL_CREDIT_METRIC]
        for item in credit_metrics:
            name = C.AKSK_CREDIT_METRIC_LABELS.get(str(item.get('name') or ''))
            if not name:
                continue
            limit = float(ca_num(item.get('package_credit_amount')))
            remain = float(ca_num(item.get('package_credit_remain')))
            if limit <= 0 and remain <= 0:
                continue
            used = float(max(0, limit - remain))
            expiring = float(ca_num(item.get('package_credit_expiring_amount')))
            window: dict[str, Any] = {
                'name': name,
                'used': ca_clamp((used / limit) * 100 if limit > 0 else 0),
                'display': f'{ca_format(used)} / {ca_format(limit)}'
                           + (f' · {ca_format(expiring)} 即将过期'
                              if expiring > 0 else ''),
                'amount': _ca_norm_num(used),
                'limit': _ca_norm_num(limit),
                'unit': 'credits',
            }
            if item.get('name') in C.AKSK_MONTHLY_CREDIT_METRICS and reset:
                window['resetsAt'] = _ca_iso(reset)
            if name != total_label:
                window['aside'] = True
            metric_of.append((window, str(item.get('name') or '')))
            windows.append(window)
        basic_metric = C.AKSK_PACKAGE_TYPE_METRICS['basic']
        for window, metric in metric_of:
            if metric == basic_metric:
                continue
            own = [
                b for b in known if isinstance(b, dict)
                and (b.get('metric') != basic_metric
                     if metric == C.AKSK_TOTAL_CREDIT_METRIC
                     else b.get('metric') == metric)]
            live = [b for b in own
                    if float(ca_num(b.get('left'))) > 0
                    and ca_vendor_date(b.get('expiresAt')) > now_ms]
            left = max(0.0, float(window['limit']) - float(window['amount']))
            if live and left > 0:
                at = min(ca_vendor_date(b.get('expiresAt')) for b in live)
                window['runsOutAt'] = _ca_iso(at)
                same = [float(ca_num(b.get('left'))) for b in live
                        if ca_vendor_date(b.get('expiresAt')) == at]
                window['runsOut'] = _ca_norm_num(min(max(same), left))
        windows.sort(key=lambda w: 0 if w.get('name') == total_label else 1)
    else:
        ends_at = ca_vendor_date(data.get('end_date'))
        for metric in metrics:
            if not isinstance(metric, dict):
                continue
            if metric.get('name') != 'usageTokenChatMessages':
                continue
            if metric.get('show') is False:
                continue
            used = float(ca_num(metric.get('usage_token_num')))
            limit = float(ca_num(metric.get('package_token_amount')))
            if limit <= 0 and used <= 0:
                continue
            window = {
                'name': 'Token 用量（软限）',
                'used': ca_clamp((used / limit) * 100 if limit > 0 else 0),
                'display': f'{ca_format(used)} / {ca_format(limit)} tokens'
                           ' · 超过后降低排队优先级，无硬上限',
                'amount': _ca_norm_num(used),
                'limit': _ca_norm_num(limit),
                'unit': 'tokens',
                'aside': True,
            }
            if ends_at:
                window['resetsAt'] = _ca_iso(ends_at)
            windows.append(window)
    out: dict[str, Any] = {'windows': windows, 'signIn': 'kept'}
    if plan:
        out['plan'] = plan
    return out


def _ca_sync_client(proxy: str | None, timeout: float) -> httpx.Client:
    selected = _selected_proxy(proxy)
    kwargs: dict[str, Any] = {
        'timeout': httpx.Timeout(timeout, connect=10),
        'trust_env': False,
    }
    if selected:
        kwargs['proxy'] = selected
    return httpx.Client(**kwargs)


def _ca_sync_snap_request(method: str, url: str, ak: str, sk: str,
                          payload: object = _CA_UNSET, *,
                          proxy: str | None = None,
                          timeout: float = C.CREDITS_TIMEOUT) -> dict:
    has_body = payload is not _CA_UNSET
    body_text = (json.dumps(payload, ensure_ascii=False,
                            separators=(',', ':')) if has_body else '')
    headers = signer.ca_sign(method, url, ak, sk, body_text)
    headers.update(C.AKSK_SNAP_HEADERS)
    try:
        with _ca_sync_client(proxy, timeout) as client:
            response = client.request(
                str(method or 'GET').upper(), url, headers=headers,
                content=body_text.encode('utf-8') if has_body else None)
    except httpx.HTTPError as exc:
        return {'status': 0, 'ok': False, 'json': None, 'text': str(exc)}
    text = response.text
    return {'status': response.status_code,
            'ok': 200 <= response.status_code < 300,
            'json': ca_safe_json(text), 'text': text}


async def ca_snap_request(method: str, url: str, ak: str, sk: str,
                          payload: object = _CA_UNSET, *,
                          proxy: str | None = None,
                          timeout: float = C.CREDITS_TIMEOUT) -> dict:
    has_body = payload is not _CA_UNSET
    body_text = (json.dumps(payload, ensure_ascii=False,
                            separators=(',', ':')) if has_body else '')
    headers = signer.ca_sign(method, url, ak, sk, body_text)
    headers.update(C.AKSK_SNAP_HEADERS)
    try:
        response = await _request(
            str(method or 'GET').upper(), url, headers=headers,
            body=body_text.encode('utf-8') if has_body else None,
            proxy=proxy, timeout=timeout)
    except httpx.HTTPError as exc:
        return {'status': 0, 'ok': False, 'json': None, 'text': str(exc)}
    text = response.text
    return {'status': response.status_code,
            'ok': 200 <= response.status_code < 300,
            'json': ca_safe_json(text), 'text': text}


async def fetch_ca_statistics(ak: str, sk: str, *, proxy: str | None = None,
                              timeout: float = C.CREDITS_TIMEOUT) -> dict:
    return await ca_snap_request('GET', C.AKSK_STATISTICS_URL, ak, sk,
                                 proxy=proxy, timeout=timeout)


async def fetch_ca_builtin_models(ak: str, sk: str, *,
                                  proxy: str | None = None,
                                  timeout: float = C.CATALOG_TIMEOUT) -> dict:
    return await ca_snap_request('GET', C.AKSK_MODELS_URL, ak, sk,
                                 proxy=proxy, timeout=timeout)


def _check_ca_aksk_response(result: dict, ak: str, sk: str) -> None:
    status = int(result.get('status') or 0)
    text = str(result.get('text') or '')
    if status in (401, 403):
        raise PlatformError(f'AK/SK 校验失败：HTTP {status}', status=401,
                            code='login_expired')
    if status == 404:
        raise PlatformError(
            '码道接口不存在；请确认该账号所在区域已开通 CodeArts（码道）',
            status=400, code='invalid_account')
    if not (200 <= status < 300):
        suffix = f'：{text[:120]}' if text else ''
        raise PlatformError(
            ca_redacted(ak, sk, f'AK/SK 校验失败：HTTP {status}{suffix}'),
            status=502, code='upstream_error')
    sub = result.get('json')
    if isinstance(sub, dict) and isinstance(sub.get('code'), (int, float)) \
            and not isinstance(sub.get('code'), bool) and sub['code'] != 0:
        message = ca_first_of(sub.get('message'), sub.get('msg')) \
            or f"code {_ca_norm_num(sub['code'])}"
        raise PlatformError(
            ca_redacted(ak, sk, f'AK/SK 校验失败：{message}'),
            status=401, code='login_expired')


async def verify_ca_aksk(ak: str, sk: str, *, proxy: str | None = None,
                         timeout: float = C.CREDITS_TIMEOUT) -> None:
    result = await fetch_ca_statistics(ak, sk, proxy=proxy, timeout=timeout)
    _check_ca_aksk_response(result, ak, sk)


def verify_ca_aksk_sync(ak: str, sk: str, *, proxy: str | None = None,
                        timeout: float = C.CREDITS_TIMEOUT) -> None:
    result = _ca_sync_snap_request('GET', C.AKSK_STATISTICS_URL, ak, sk,
                                   proxy=proxy, timeout=timeout)
    _check_ca_aksk_response(result, ak, sk)


async def fetch_ca_credit_batches(ak: str, sk: str, *,
                                  proxy: str | None = None,
                                  timeout: float = C.CREDITS_TIMEOUT) -> list | None:
    batches: list[dict] = []
    reached = False
    for query in C.AKSK_PACKAGE_CREDIT_QUERIES:
        result = await ca_snap_request(
            'POST', C.AKSK_PACKAGE_CREDIT_PAGE_URL, ak, sk, query,
            proxy=proxy, timeout=timeout)
        payload = result.get('json')
        data = payload.get('data') if isinstance(payload, dict) else None
        items = data.get('list') if isinstance(data, dict) else None
        if not result.get('ok') or not isinstance(items, list):
            continue
        reached = True
        for item in items:
            if not isinstance(item, dict):
                continue
            metric = C.AKSK_PACKAGE_TYPE_METRICS.get(
                str(item.get('packageType') or ''))
            if not metric:
                continue
            amount = ca_num(item.get('creditAmount'))
            left = max(0, float(amount) - float(ca_num(item.get('creditUsed'))))
            batches.append({
                'metric': metric,
                'amount': amount,
                'left': _ca_norm_num(left),
                'expiresAt': ca_vendor_date(item.get('expiredTime')),
            })
    overview = await ca_snap_request(
        'GET', C.AKSK_CREDIT_OVERVIEW_URL, ak, sk, proxy=proxy,
        timeout=timeout)
    ov_payload = overview.get('json')
    ov_data = ov_payload.get('data') if isinstance(ov_payload, dict) else None
    campaigns = ov_data.get('items') if isinstance(ov_data, dict) else None
    if overview.get('ok') and isinstance(campaigns, list):
        reached = True
        for campaign in campaigns:
            if not isinstance(campaign, dict):
                continue
            left = (float(ca_num(campaign.get('totalClaimed')))
                    - float(ca_num(campaign.get('totalConsumed')))
                    - float(ca_num(campaign.get('totalExpired'))))
            cid = campaign.get('campaignId')
            if left <= 0 or cid is None:
                continue
            url = C.AKSK_CREDIT_CAMPAIGN_URL.format(
                campaign_id=urllib.parse.quote(str(cid), safe=''))
            page = await ca_snap_request('GET', url, ak, sk, proxy=proxy,
                                         timeout=timeout)
            page_payload = page.get('json')
            page_data = (page_payload.get('data')
                         if isinstance(page_payload, dict) else None)
            benefits = (page_data.get('benefits')
                        if isinstance(page_data, dict) else None)
            for benefit in (benefits if isinstance(benefits, list) else []):
                if not isinstance(benefit, dict):
                    continue
                amount = ca_num(benefit.get('claimedAmount'))
                left_b = max(
                    0.0,
                    float(amount)
                    - float(ca_num(benefit.get('consumedAmount')))
                    - float(ca_num(benefit.get('expiredAmount'))))
                batches.append({
                    'metric': C.AKSK_PACKAGE_TYPE_METRICS['bonus'],
                    'amount': amount,
                    'left': _ca_norm_num(left_b),
                    'expiresAt': ca_vendor_date(benefit.get('expireAt')),
                })
    return batches if reached else None


def reset_ca_batches_cache() -> None:
    """测试用：清掉积分批次缓存。"""
    _CA_BATCHES_STATE.clear()


async def ca_batches_of(ak: str, sk: str, *, proxy: str | None = None,
                        timeout: float = C.CREDITS_TIMEOUT) -> list | None:
    state = _CA_BATCHES_STATE.get(ak) or (0.0, None)
    if (not state[0]
            or (time.time() * 1000.0 - state[0])
            > C.AKSK_CREDIT_BATCHES_TTL_SECONDS * 1000.0):
        try:
            batches = await fetch_ca_credit_batches(
                ak, sk, proxy=proxy, timeout=timeout)
        except Exception:  # noqa: BLE001
            batches = None
        _CA_BATCHES_STATE[ak] = (
            time.time() * 1000.0,
            batches if batches is not None else state[1])
        return batches if batches is not None else state[1]
    return state[1]


async def ca_usage(ak: str, sk: str, *, proxy: str | None = None,
                   timeout: float = C.CREDITS_TIMEOUT) -> dict:
    """永久 AK/SK 的套餐与用量（参考实现 usage hook 同口径）。"""
    try:
        result = await fetch_ca_statistics(ak, sk, proxy=proxy,
                                           timeout=timeout)
        status = int(result.get('status') or 0)
        if status in (401, 403):
            return {'error': f'订阅被拒绝：HTTP {status}（AK/SK 可能已失效）',
                    'windows': [], 'signIn': 'kept'}
        if not result.get('ok'):
            return {'error': f'订阅查询失败：HTTP {status}', 'windows': [],
                    'signIn': 'kept'}
        sub = result.get('json')
        if not isinstance(sub, dict):
            return {'error': '订阅查询没有内容', 'windows': [],
                    'signIn': 'kept'}
        package = sub.get('package') if isinstance(sub.get('package'),
                                                    dict) else {}
        metrics = sub.get('metrics') if isinstance(sub.get('metrics'),
                                                    list) else []
        need_batches = bool(package.get('is_credit_package')) or any(
            isinstance(m, dict)
            and C.AKSK_CREDIT_METRIC_LABELS.get(str(m.get('name') or ''))
            for m in metrics)
        batches = (await ca_batches_of(ak, sk, proxy=proxy, timeout=timeout)
                   if need_batches else None)
        return ca_usage_of(sub, batches)
    except Exception as exc:  # noqa: BLE001
        return {'error': ca_redacted(ak, sk, str(exc)), 'windows': [],
                'signIn': 'kept'}


def ca_mask_auth(auth: object, text: object) -> str:
    if isinstance(auth, dict):
        ak = auth.get('key') or auth.get('ak') or ''
        meta = auth.get('metadata') if isinstance(auth.get('metadata'),
                                                 dict) else {}
        sk = meta.get('sk') or auth.get('sk') or ''
        return ca_redacted(ak, sk, text)
    return ca_redacted('', '', text)


def _ca_session_headers(session_id: str) -> dict[str, str]:
    return {
        'Chat-Id': session_id,
        'Session-Id': session_id,
        'x-ot-session-id': session_id,
        'user-session-id': session_id,
        'x-ot-parent-session-id': '',
        'x-ot-trace-id': uuid.uuid4().hex,
        'x-ot-span-id': uuid.uuid4().hex[:16],
        'x-snap-traceid': uuid.uuid4().hex,
        'lang': 'en',
    }


def _ca_chat_headers(ak: str, sk: str, body_text: str) -> dict[str, str]:
    url = C.AKSK_CHAT_API_BASE + '/chat/completions'
    headers = signer.ca_sign('POST', url, ak, sk, body_text)
    headers = {str(k): str(v) for k, v in headers.items()}
    headers['Accept'] = 'text/event-stream'
    headers.update(_ca_session_headers(ca_session_id_of(ak)))
    return headers


def _ca_chat_error(status: int, text: str, data: object,
                   model: str) -> PlatformError:
    code = ca_error_code_of(text)
    if status == 401:
        msg = ca_first_of(ca_error_message_of(text), _message_of(data),
                          text.strip()) or 'CodeArts AK/SK 无效'
        return PlatformError(msg, status=401, code='auth_expired',
                             payload=data if data is not None
                             else text[:400])
    if status == 403:
        message_text = _message_of(data) or text
        match = re.search(r'可选择如下模型[:：]\s*(\[[^\]]*\])',
                          message_text) or re.search(
                              r'可选择如下模型[:：]\s*(\[[^\]]*\])', text)
        available = match.group(1) if match else ''
        message = (f'模型未开通：{model or "该模型"} 不在此账号的可用模型清单'
                   + (f'（可用：{available}）' if available else ''))
        return PlatformError(message, status=403, code=code or 'forbidden',
                             payload=text[:400])
    message = ca_first_of(ca_error_message_of(text), _message_of(data),
                          text.strip()) or f'CodeArts 对话失败（HTTP {status}）'
    mapped = 502 if status >= 500 else (status if status >= 400 else 502)
    return PlatformError(message, status=mapped, code='upstream_error',
                         payload=data if data is not None else text[:400])


def _ca_embedded_error(status_text: str, payload: object) -> PlatformError:
    data = status_text
    code = ca_error_code_of(data)
    message = ca_first_of(ca_error_message_of(data),
                          _message_of(payload)) or '上游返回了错误'
    status = ca_embedded_error_status(code)
    return PlatformError(message, status=status, code=code,
                         payload=payload if isinstance(payload, (dict, list))
                         else data[:400])


async def _open_chat_permanent(cred: Credential, payload: dict, *,
                               proxy: str | None,
                               idle_timeout: float,
                               inject_thinking: bool = True) -> ChatStream:
    parsed = payload if isinstance(payload, dict) else {}
    fallback_model = str(parsed.get('model') or '')
    chat = ca_fit_body(parsed, shorten=False,
                       inject_thinking=inject_thinking)
    body_text = (str(chat['body']) if chat else json.dumps(
        payload, ensure_ascii=False, separators=(',', ':')))
    url = C.AKSK_CHAT_API_BASE + '/chat/completions'
    started = time.monotonic() * 1000.0
    attempt = 0
    while True:
        headers = _ca_chat_headers(cred.access_key, cred.secret_key, body_text)
        try:
            response = await _request(
                'POST', url, headers=headers, body=body_text.encode('utf-8'),
                proxy=proxy, timeout=idle_timeout, stream=True)
        except httpx.HTTPError as exc:
            raise PlatformError(f'CodeArts 网络错误：{exc}', status=502,
                                code='network_error') from exc
        status = response.status_code
        if status == 429:
            text, data = await _read_error(response)
            msg = ca_first_of(ca_error_message_of(text), _message_of(data),
                              text.strip()) or 'CodeArts 请求被限流'
            raise PlatformError(msg, status=429, code='rate_limited',
                                payload=data if data is not None
                                else text[:400])
        if status >= 400:
            text, data = await _read_error(response)
            code = ca_error_code_of(text)
            if not code and isinstance(data, dict):
                code = str(data.get('error_code') or data.get('code') or '')
            if status == 403:
                probe = _message_of(data) or text
                match = re.search(r'可选择如下模型[:：]\s*(\[[^\]]*\])',
                                  probe) or re.search(
                                      r'可选择如下模型[:：]\s*(\[[^\]]*\])',
                                      text)
                available = match.group(1) if match else ''
                message = (f'模型未开通：{fallback_model or "该模型"}'
                           ' 不在此账号的可用模型清单'
                           + (f'（可用：{available}）' if available else ''))
                raise PlatformError(message, status=403,
                                    code=code or 'forbidden',
                                    payload=text[:400])
            if status == 400 and chat and chat.get('injected') \
                    and 'thinking' in text.lower():
                chat['injected'] = False
                try:
                    without = json.loads(chat['body']) \
                        if isinstance(chat['body'], str) else {}
                except ValueError:
                    without = {}
                if isinstance(without, dict):
                    without.pop('thinking', None)
                body_text = json.dumps(without, ensure_ascii=False,
                                       separators=(',', ':'))
                continue
            if code == C.AKSK_SESSION_LIMIT_ERROR \
                    or C.AKSK_SESSION_LIMIT_ERROR in text:
                delays = C.AKSK_SESSION_RETRY_DELAYS_MS
                wait = delays[min(attempt, len(delays) - 1)]
                if (time.monotonic() * 1000.0 - started + wait
                        <= C.AKSK_SESSION_RETRY_BUDGET_MS):
                    attempt += 1
                    await _ca_sleep(wait / 1000.0)
                    continue
                msg = ca_first_of(ca_error_message_of(text),
                                  '并发会话数已达上限，请稍后再试')
                raise PlatformError(msg, status=429,
                                    code=C.AKSK_SESSION_LIMIT_ERROR,
                                    payload=text[:400])
            raise _ca_chat_error(status, text, data, fallback_model)

        lines = response.aiter_lines()
        prefetched: list[str] = []
        pending_event = ''
        saw_role = False
        retry = False
        try:
            while len(prefetched) < 4096:
                try:
                    line = await lines.__anext__()
                except StopAsyncIteration:
                    break
                except httpx.HTTPError as exc:
                    raise _network_error(exc) from exc
                prefetched.append(line)
                event, data = _scan_line(line, pending_event)
                if event is not None:
                    pending_event = event
                    continue
                if data is None:
                    continue
                pending_event = ''
                if data.strip() == '[DONE]':
                    break
                try:
                    obj = json.loads(data)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    err_code = _code_of(obj)
                    if err_code and not _is_success_code(err_code):
                        if err_code == C.AKSK_SESSION_LIMIT_ERROR \
                                or C.AKSK_SESSION_LIMIT_ERROR in data:
                            delays = C.AKSK_SESSION_RETRY_DELAYS_MS
                            wait = delays[min(attempt, len(delays) - 1)]
                            if (time.monotonic() * 1000.0 - started + wait
                                    <= C.AKSK_SESSION_RETRY_BUDGET_MS):
                                attempt += 1
                                await _close_quietly(response)
                                await _ca_sleep(wait / 1000.0)
                                retry = True
                                break
                            msg = ca_first_of(
                                ca_error_message_of(data),
                                _message_of(obj),
                                '并发会话数已达上限，请稍后再试')
                            raise PlatformError(
                                msg, status=429,
                                code=C.AKSK_SESSION_LIMIT_ERROR, payload=obj)
                        raise _ca_embedded_error(data, obj)
                if not saw_role and _role_only(obj):
                    saw_role = True
                    continue
                break
        except BaseException:
            await _close_quietly(response)
            raise
        if retry:
            continue
        return ChatStream(response, lines, prefetched)
