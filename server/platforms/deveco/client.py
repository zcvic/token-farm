"""DevEco Code 上游协议层（OpenAI Chat Completions + 华为账号令牌）。

边界与其它平台一致：本模块只做「协议翻译」，不含选号、冷却、会话粘性；那些
策略在 `adapter.py`。

三条链路：

  · **对话**：`POST /sse/codeGenie/maas/v2/chat/completions`（流式）与
    `/no-stream/chat/completions`（非流式）。上游是 OpenAI 形状，但有三处差异：
      - SSE 每帧都带 `usage`，且帧前有 `id: N` 行；
      - GLM-5.3 把思维链写在 `content` 里，以 `</think>` 为界；
      - 错误可能是 HTTP 4xx、200 + SSE error 帧，或 200 + 裸 JSON error。
  · **模型目录**：`GET /codeGenie/modelConfig`（Bearer accessToken）。
  · **账号**：`jwToken/check` 换发 accessToken；`temptoken/check` 用登录回调的
    tempToken 换 jwtToken。
"""
from __future__ import annotations

import base64
import json
import secrets
import time
from typing import Any, AsyncIterator
from urllib.parse import urlencode

import httpx

from ... import config
from .. import openai_gateway as gw
from ..base import PlatformError
from . import catalog, constants as C

__all__ = [
    'chat', 'open_chat', 'fetch_models', 'verify_access',
    'refresh_access', 'refresh_access_sync', 'check_jwt', 'check_jwt_sync',
    'exchange_temp_token', 'exchange_temp_token_sync', 'login_url',
    'build_body', 'normalize_messages', 'strip_thinking_nonstream',
    'split_thinking_text', 'error_status', 'session_id', 'message_id',
    'chat_id',
]

THINK_OPEN = ' thinking'
THINK_CLOSE = '</think>'
_B62 = '0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz'


# ── ID（复刻官方客户端，上游按 ID 形态归组会话与请求）────────
def _base62(size: int) -> str:
    raw = secrets.token_bytes(size)
    return ''.join(_B62[b % 62] for b in raw)


def _create_id(prefix: str, *, descending: bool) -> str:
    now = (int(time.time() * 1000) << 12) & ((1 << 48) - 1)
    if descending:
        now = (~now) & ((1 << 48) - 1)
    raw = now.to_bytes(6, 'big')
    return f'{prefix}_{raw.hex()}{_base62(14)}'


def session_id() -> str:
    """会话 ID：`ses_` + 48 位降序时间戳 + 14 位 base62。"""
    return _create_id('ses', descending=True)


def message_id() -> str:
    """消息 ID：`msg_` + 48 位升序时间戳 + 14 位 base62。"""
    return _create_id('msg', descending=False)


def chat_id() -> str:
    """请求 ID：16 字节随机数的 32 位小写 hex。"""
    return secrets.token_bytes(16).hex()


# ── 请求头 / 错误 ───────────────────────────────────────────
def _chat_headers(access: str, session: str, message: str,
                  chat: str) -> dict[str, str]:
    return {
        'Authorization': f'Bearer {access}',
        'Content-Type': 'application/json',
        'Chat-Id': chat,
        'Session-Id': session,
        'x-deveco-client': C.CLIENT,
        'x-deveco-project': C.PROJECT,
        'x-deveco-request': message,
        'x-deveco-session': session,
        'User-Agent': C.UA,
        'lang': C.LANG,
        'Accept': '*/*',
    }


def _model_headers(access: str) -> dict[str, str]:
    return {
        'Authorization': f'Bearer {access}',
        'Content-Type': 'application/json',
        'User-Agent': C.UA,
        'Accept': '*/*',
    }


def _access_of(auth: object) -> str:
    return str((auth or {}).get('key') or '').strip()


def _error_message(error: object, fallback: str = '上游返回错误') -> str:
    if isinstance(error, dict):
        for key in ('message', 'msg', 'detail', 'desc'):
            if error.get(key):
                return str(error[key])
    if isinstance(error, str) and error.strip():
        return error
    return fallback


def error_status(error: object) -> int:
    """上游错误对象 → 客户端状态码：限流 429，4xx/5xx code 沿用，其余 502。"""
    if isinstance(error, dict):
        if str(error.get('type') or '') == 'UserSessionLimitExceeded':
            return 429
        try:
            code = int(str(error.get('code') or ''))
        except (TypeError, ValueError):
            code = 0
        if 400 <= code <= 599:
            return code
    return 502


def extract_http_error(status: int, payload: object,
                       text: str = '') -> dict:
    """从非 200 响应体里摘出错对象；摘不到就生成一条带原文摘要的。"""
    if isinstance(payload, dict):
        error = payload.get('error')
        if isinstance(error, dict):
            return error
        for key in ('errorMsg', 'message', 'detail'):
            value = payload.get(key)
            if value:
                return {'message': str(value), 'code': str(status)}
    return {'message': f'Upstream HTTP {status}: {(text or "")[:300]}',
            'code': str(status)}


def _raise_http_error(status: int, payload: object, text: str = '') -> None:
    error = extract_http_error(status, payload, text)
    raise PlatformError(_error_message(error, f'上游 HTTP {status}'),
                        status=error_status(error), code='upstream_error',
                        payload=payload)


def _check_business_error(payload: object) -> None:
    """200 响应里的业务错误（坏 token 常见 `errorCode` / `success:false`）。

    非流式响应的 `error` 字段只有在**没有 choices** 时才算错误：参考实现允许
    上游把告警挂在正常结果旁边，此时以 choices 为准。
    """
    if not isinstance(payload, dict):
        return
    has_choices = bool(payload.get('choices'))
    error = payload.get('error')
    if isinstance(error, dict):
        if not has_choices:
            raise PlatformError(_error_message(error), status=error_status(error),
                                code='upstream_error', payload=payload)
    elif error not in (None, '') and not has_choices:
        raise PlatformError(str(error), status=502, code='upstream_error',
                            payload=payload)
    error_code = payload.get('errorCode')
    if error_code not in (None, '', 0, '0') and not has_choices:
        code = str(error_code)
        status = 401 if code in ('401', '4016', '403') else 502
        message = _error_message(payload.get('errorMsg') or payload)
        raise PlatformError(message or f'上游业务错误 {code}', status=status,
                            code='upstream_error', payload=payload)


# ── 请求体 ──────────────────────────────────────────────────
def _flatten_content(content: object) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ''
    parts: list[str] = []
    for part in content:
        if isinstance(part, str):
            parts.append(part)
            continue
        if not isinstance(part, dict):
            continue
        kind = str(part.get('type') or '')
        if kind == 'text' or isinstance(part.get('text'), str):
            parts.append(str(part.get('text') or ''))
        elif kind in ('image_url', 'image'):
            image = part.get('image_url')
            if isinstance(image, dict):
                image = image.get('url')
            parts.append(f'[image: {image or ""}]')
    return '\n'.join(parts)


def normalize_messages(messages: object, *, vision: bool) -> list[dict]:
    """归一消息列表：非视觉模型把多模态 content 压成纯文本。"""
    out: list[dict] = []
    for message in messages if isinstance(messages, list) else []:
        if not isinstance(message, dict):
            continue
        role = str(message.get('role') or '').strip() or 'user'
        content = message.get('content')
        if isinstance(content, list) and not vision:
            content = _flatten_content(content)
        if content is None:
            content = ''
        item: dict[str, Any] = {'role': role, 'content': content}
        for key in ('name', 'tool_calls', 'tool_call_id', 'function_call'):
            if key in message:
                item[key] = message[key]
        out.append(item)
    return out


def _tool_choice(value: object) -> str:
    if isinstance(value, str):
        return value if value in ('none', 'auto', 'required') else 'auto'
    if isinstance(value, dict):
        return 'required' if str(value.get('type') or '') == 'function' else 'auto'
    return 'auto'


def build_body(payload: dict) -> dict:
    """OpenAI 请求体 → 上游白名单请求体。"""
    model = str(payload.get('model') or '').strip() or C.DEFAULT_MODEL
    stream = bool(payload.get('stream'))
    body: dict[str, Any] = {
        'model': model,
        'messages': normalize_messages(
            payload.get('messages'), vision=model in C.VISION_MODELS),
        'max_tokens': payload.get('max_tokens', C.DEFAULT_MAX_TOKENS),
        'stream': stream,
    }
    if stream:
        body['stream_options'] = {'include_usage': True}
    if 'tools' in payload:
        body['tools'] = payload['tools']
    if 'tool_choice' in payload:
        body['tool_choice'] = _tool_choice(payload['tool_choice'])
    for key in ('temperature', 'top_p', 'frequency_penalty',
                'presence_penalty', 'stop', 'seed'):
        if key in payload:
            body[key] = payload[key]
    return body


# ── 思维链 ──────────────────────────────────────────────────
def split_thinking_text(text: str) -> tuple[str, str]:
    """把 `</think>` 之前的思维链与之后的正文切开；没有标记原样返回正文。"""
    if not isinstance(text, str):
        return '', ''
    idx = text.find(THINK_CLOSE)
    if idx < 0:
        return '', text
    thinking = text[:idx]
    answer = text[idx + len(THINK_CLOSE):].lstrip()
    return thinking, answer


def strip_thinking_nonstream(payload: dict, *, strip: bool) -> None:
    """非流式响应：把 content 里的思维链挪到 `reasoning_content`。"""
    if not strip:
        return
    choices = payload.get('choices')
    for choice in choices if isinstance(choices, list) else []:
        if not isinstance(choice, dict):
            continue
        message = choice.get('message')
        if not isinstance(message, dict):
            continue
        content = message.get('content')
        if not isinstance(content, str) or THINK_CLOSE not in content:
            continue
        thinking, answer = split_thinking_text(content)
        message['content'] = answer
        if thinking.strip():
            message['reasoning_content'] = thinking


def _chunk_id() -> str:
    return f'chatcmpl-deveco-{int(time.time() * 1000):x}'


def _frame(model: str, delta: dict, *, finish: str | None = None,
           usage: dict | None = None, template: dict | None = None) -> bytes:
    chunk: dict[str, Any] = {}
    if isinstance(template, dict):
        for key in ('id', 'object', 'created', 'model'):
            if key in template:
                chunk[key] = template[key]
    chunk.setdefault('id', _chunk_id())
    chunk.setdefault('object', 'chat.completion.chunk')
    chunk.setdefault('created', int(time.time()))
    chunk.setdefault('model', model)
    chunk['choices'] = [{'index': 0, 'delta': delta,
                         'finish_reason': finish}]
    if usage:
        chunk['usage'] = usage
    return f'data: {json.dumps(chunk, ensure_ascii=False)}\n\n'.encode('utf-8')


def _error_frame(message: str) -> bytes:
    return (f'data: {json.dumps({"error": {"message": message, "type": "deveco_error"}}, ensure_ascii=False)}\n\n'
            ).encode('utf-8')


class _DevecoStream:
    """把上游 SSE 逐帧改写成 OpenAI chunk。

    与「原样透传」的区别只在两处：剥掉 `id: N` 行（标准 OpenAI 客户端不需要），
    以及把 GLM-5.3 写在 `content` 里的思维链挪到 `reasoning_content`。工具调用、
    finish_reason、usage 都原样保留。
    """

    def __init__(self, response: httpx.Response, model: str, *,
                 strip: bool) -> None:
        self._response = response
        self._model = model
        self._strip = strip
        self._iter = response.aiter_lines().__aiter__()
        self._pending: list[bytes] = []
        self._holding = strip
        self._buf = ''
        self._template: dict | None = None
        self._event = ''
        self._done = False
        self._closed = False

    async def prime(self) -> None:
        """读到第一帧再返回：200 + SSE error 帧要能按状态码重试。"""
        async for line in self._iter:
            frames = self._process_line(line)
            if frames:
                self._pending.extend(frames)
                return

    def _process_line(self, line: str) -> list[bytes]:
        text = str(line or '').rstrip('\r')
        if text.startswith('event:'):
            self._event = text[6:].strip()
            return []
        if not text.startswith('data:'):
            return []
        payload = text[5:].strip()
        if not payload:
            return []
        if payload == '[DONE]':
            out: list[bytes] = []
            if self._holding and self._buf:
                out.append(_frame(self._model, {'content': self._buf},
                                  template=self._template))
            out.append(b'data: [DONE]\n\n')
            self._holding = False
            self._buf = ''
            self._done = True
            return out
        if self._event == 'error':
            self._event = ''
            try:
                obj = json.loads(payload)
            except ValueError:
                obj = {'error': {'message': payload}}
            error = obj.get('error') if isinstance(obj, dict) else None
            if not isinstance(error, dict):
                error = {'message': payload}
            raise PlatformError(_error_message(error), status=error_status(error),
                                code='upstream_error', payload=obj)
        try:
            obj = json.loads(payload)
        except ValueError:
            return []
        if not isinstance(obj, dict):
            return []
        error = obj.get('error')
        if error:
            if not isinstance(error, dict):
                error = {'message': str(error)}
            raise PlatformError(_error_message(error), status=error_status(error),
                                code='upstream_error', payload=obj)
        self._template = obj
        out: list[bytes] = []
        choices = obj.get('choices')
        for choice in choices if isinstance(choices, list) else []:
            if not isinstance(choice, dict):
                continue
            delta = choice.get('delta')
            if not isinstance(delta, dict):
                continue
            delta.setdefault('role', 'assistant')
            if not self._holding:
                continue
            content = delta.get('content')
            if isinstance(content, str) and content:
                self._buf += content
                idx = self._buf.find(THINK_CLOSE)
                if idx >= 0:
                    thinking = self._buf[:idx]
                    rest = self._buf[idx + len(THINK_CLOSE):].lstrip()
                    self._holding = False
                    self._buf = ''
                    if thinking.strip():
                        out.append(_frame(
                            self._model,
                            {'role': 'assistant', 'reasoning_content': thinking},
                            template=self._template))
                    delta['content'] = rest
                else:
                    delta['content'] = ''
            if (self._holding and self._buf
                    and choice.get('finish_reason') is not None):
                out.append(_frame(self._model, {'content': self._buf},
                                  template=self._template))
                self._holding = False
                self._buf = ''
        out.append(f'data: {json.dumps(obj, ensure_ascii=False)}\n\n'
                   .encode('utf-8'))
        return out

    async def aiter_bytes(self) -> AsyncIterator[bytes]:
        try:
            for frame in self._pending:
                yield frame
            self._pending.clear()
            async for line in self._iter:
                for frame in self._process_line(line):
                    yield frame
            if not self._done:
                if self._holding and self._buf:
                    yield _frame(self._model, {'content': self._buf},
                                 template=self._template)
                yield b'data: [DONE]\n\n'
        except PlatformError as exc:
            yield _error_frame(exc.message)
            yield b'data: [DONE]\n\n'
        except Exception as exc:  # noqa: BLE001 —— 流已开始，只能以事件报错
            yield _error_frame(str(exc) or 'DevEco 流中断')
            yield b'data: [DONE]\n\n'
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            await self._response.aclose()
        except Exception:  # noqa: BLE001
            pass


# ── 对话 ────────────────────────────────────────────────────
def _chat_url(stream: bool) -> str:
    return C.BASE_URL + (C.CHAT_PATH if stream else C.NO_STREAM_PATH)


async def open_chat(auth: object, payload: dict, *, proxy: str | None = None,
                    idle_timeout: float = C.STREAM_TIMEOUT) -> _DevecoStream:
    access = _access_of(auth)
    if not access:
        raise PlatformError('DevEco 账号缺少 accessToken', status=401,
                            code='login_expired')
    body = build_body(payload)
    model = str(body.get('model') or '')
    session = str(payload.get('session_id') or '').strip() or session_id()
    headers = _chat_headers(access, session, message_id(), chat_id())
    try:
        response = await gw.open_stream(
            _chat_url(True), headers=headers, body=body, proxy=proxy,
            idle_timeout=idle_timeout, lane='deveco', label='DevEco')
    except PlatformError as exc:
        # 坏 token 可能回 200 + JSON error（open_stream 按「非 SSE」报 502）；
        # 这里按上游 error 对象重新映射状态码，401 才能触发换号 / 刷新。
        if isinstance(exc.payload, dict):
            _check_business_error(exc.payload)
        raise
    stream = _DevecoStream(response, model,
                           strip=model in C.THINKING_MODELS)
    try:
        await stream.prime()
    except BaseException:
        await stream.aclose()
        raise
    return stream


async def chat(auth: object, payload: dict, *, proxy: str | None = None,
               timeout: float = C.STREAM_TIMEOUT) -> dict:
    access = _access_of(auth)
    if not access:
        raise PlatformError('DevEco 账号缺少 accessToken', status=401,
                            code='login_expired')
    body = build_body(payload)
    model = str(body.get('model') or '')
    session = str(payload.get('session_id') or '').strip() or session_id()
    headers = _chat_headers(access, session, message_id(), chat_id())
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=gw.selected_proxy(proxy), lane='deveco') as client:
            response = await client.post(
                _chat_url(False), headers=headers,
                content=json.dumps(body, ensure_ascii=False).encode('utf-8'))
    except httpx.HTTPError as exc:
        raise gw.network_error('DevEco 对话', exc) from exc
    text = response.text
    try:
        data = json.loads(text) if text else None
    except ValueError:
        data = None
    if response.status_code >= 400:
        _raise_http_error(response.status_code, data, text)
    _check_business_error(data)
    if not isinstance(data, dict):
        raise PlatformError('DevEco 对话响应形状异常', status=502,
                            code='bad_upstream', payload=data)
    strip_thinking_nonstream(data, strip=model in C.THINKING_MODELS)
    return data


# ── 模型目录 ────────────────────────────────────────────────
async def fetch_models(auth: object, *, proxy: str | None = None,
                       timeout: float = C.MODELS_TIMEOUT) -> list[dict]:
    access = _access_of(auth)
    if not access:
        raise PlatformError('DevEco 账号缺少 accessToken', status=401,
                            code='login_expired')
    url = f'{C.BASE_URL}{C.MODEL_CONFIG_PATH}?{C.MODEL_CONFIG_QUERY}'
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=gw.selected_proxy(proxy), lane='deveco') as client:
            response = await client.get(url, headers=_model_headers(access))
    except httpx.HTTPError as exc:
        raise gw.network_error('DevEco 模型目录', exc) from exc
    text = response.text
    try:
        payload = json.loads(text) if text else None
    except ValueError:
        payload = None
    if response.status_code >= 400:
        _raise_http_error(response.status_code, payload, text)
    _check_business_error(payload)
    if isinstance(payload, dict) and payload.get('success') is False:
        _raise_http_error(502, payload, text)
    return catalog.from_catalog(payload)


async def verify_access(access: str, *, proxy: str | None = None,
                        timeout: float = C.MODELS_TIMEOUT) -> bool:
    try:
        await fetch_models({'key': access}, proxy=proxy, timeout=timeout)
    except PlatformError:
        return False
    return True


# ── 账号令牌 ────────────────────────────────────────────────
def _user_info(data: object) -> dict:
    if not isinstance(data, dict) or data.get('status') is not True:
        raise PlatformError('DevEco jwtToken 校验未通过', status=401,
                            code='login_expired', payload=data)
    info = data.get('userInfo')
    if not isinstance(info, dict):
        raise PlatformError('DevEco jwtToken 响应缺少 userInfo', status=401,
                            code='login_expired', payload=data)
    return info


def _browser_headers(jwt: str, *, refresh: bool) -> dict[str, str]:
    return {
        'refresh': 'true' if refresh else 'false',
        'jwtToken': jwt,
        'User-Agent': C.BROWSER_UA,
        'Accept-Language': 'zh-CN',
    }


async def _jwt_check(jwt: str, *, refresh: bool, proxy: str | None,
                     timeout: float) -> dict:
    text = str(jwt or '').strip()
    if not text:
        raise PlatformError('DevEco 账号缺少 jwtToken', status=401,
                            code='login_expired')
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=gw.selected_proxy(proxy), lane='deveco') as client:
            response = await client.get(
                C.BASE_URL + C.JWT_CHECK_PATH,
                headers=_browser_headers(text, refresh=refresh))
    except httpx.HTTPError as exc:
        raise gw.network_error('DevEco jwtToken 校验', exc) from exc
    if response.status_code >= 400:
        _raise_http_error(response.status_code, None, response.text)
    try:
        data = response.json()
    except ValueError as exc:
        raise PlatformError('DevEco jwtToken 校验返回非 JSON', status=502,
                            code='bad_upstream') from exc
    return _user_info(data)


async def check_jwt(jwt: str, *, proxy: str | None = None,
                    timeout: float = C.LOGIN_TIMEOUT) -> dict:
    return await _jwt_check(jwt, refresh=False, proxy=proxy, timeout=timeout)


async def refresh_access(jwt: str, *, proxy: str | None = None,
                         timeout: float = C.LOGIN_TIMEOUT) -> dict:
    return await _jwt_check(jwt, refresh=True, proxy=proxy, timeout=timeout)


def _sync_get(url: str, headers: dict[str, str], *, proxy: str | None,
              timeout: float) -> httpx.Response:
    selected = gw.selected_proxy(proxy)
    kwargs: dict[str, Any] = {'timeout': timeout, 'trust_env': False}
    if selected:
        kwargs['proxy'] = selected
    try:
        with httpx.Client(**kwargs) as client:
            return client.get(url, headers=headers)
    except httpx.HTTPError as exc:
        raise gw.network_error('DevEco 登录', exc) from exc


def _sync_jwt_check(jwt: str, *, refresh: bool, proxy: str | None,
                    timeout: float) -> dict:
    text = str(jwt or '').strip()
    if not text:
        raise PlatformError('DevEco 账号缺少 jwtToken', status=401,
                            code='login_expired')
    response = _sync_get(C.BASE_URL + C.JWT_CHECK_PATH,
                         _browser_headers(text, refresh=refresh),
                         proxy=proxy, timeout=timeout)
    if response.status_code >= 400:
        _raise_http_error(response.status_code, None, response.text)
    try:
        data = response.json()
    except ValueError as exc:
        raise PlatformError('DevEco jwtToken 校验返回非 JSON', status=502,
                            code='bad_upstream') from exc
    return _user_info(data)


def check_jwt_sync(jwt: str, *, proxy: str | None = None,
                   timeout: float = C.LOGIN_TIMEOUT) -> dict:
    return _sync_jwt_check(jwt, refresh=False, proxy=proxy, timeout=timeout)


def refresh_access_sync(jwt: str, *, proxy: str | None = None,
                        timeout: float = C.LOGIN_TIMEOUT) -> dict:
    return _sync_jwt_check(jwt, refresh=True, proxy=proxy, timeout=timeout)


def exchange_temp_token(temp_token: str, *, proxy: str | None = None,
                        timeout: float = C.LOGIN_TIMEOUT) -> str:
    """登录回调的 tempToken → jwtToken（接口直接返回裸 JWT 文本）。"""
    token = str(temp_token or '').strip().split('&', 1)[0]
    if not token:
        raise PlatformError('登录回调缺少 tempToken', status=400,
                            code='callback_invalid')
    query = urlencode({'tempToken': token, 'site': C.SITE,
                       'version': C.AUTH_VERSION, 'appid': C.APP_ID})
    response = _sync_get(f'{C.BASE_URL}{C.TEMP_TOKEN_PATH}?{query}',
                         {'User-Agent': C.BROWSER_UA,
                          'Accept-Language': 'zh-CN'},
                         proxy=proxy, timeout=timeout)
    if response.status_code >= 400:
        _raise_http_error(response.status_code, None, response.text)
    jwt = response.text.strip()
    if jwt.count('.') != 2:
        raise PlatformError('DevEco 返回的 jwtToken 格式不正确', status=502,
                            code='bad_upstream', payload=jwt[:200])
    return jwt


def exchange_temp_token_sync(temp_token: str, *, proxy: str | None = None,
                             timeout: float = C.LOGIN_TIMEOUT) -> str:
    return exchange_temp_token(temp_token, proxy=proxy, timeout=timeout)


def login_url(port: int, secret: str) -> str:
    query = urlencode({'port': int(port), 'appid': C.APP_ID,
                       'code': str(secret)})
    return f'{C.BASE_URL}{C.AUTH_APPLY_PATH}?{query}'


def jwt_claims(jwt: object) -> dict:
    text = str(jwt or '').strip()
    parts = text.split('.')
    if len(parts) != 3:
        return {}
    try:
        raw = base64.urlsafe_b64decode(
            parts[1] + '=' * (-len(parts[1]) % 4))
        claims = json.loads(raw.decode('utf-8'))
    except (ValueError, TypeError, UnicodeDecodeError):
        return {}
    return claims if isinstance(claims, dict) else {}
