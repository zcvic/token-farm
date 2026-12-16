"""AStudio 上游协议层（Responses 对话 + 网页 Cookie 积分 / 签到）。

边界与其它平台一致：本模块只做「协议翻译」，不含选号、冷却、会话粘性；那些
策略在 `adapter.py`。

两条链路：

  · **模型网关**（`.../model-gateway/v1/responses`，Bearer）：OpenAI Responses
    协议。本仓库的网关只认 Chat 形状，所以这里把 Chat 请求翻成 Responses、
    再把 Responses 的 SSE 翻回 OpenAI chunk。正文里漏出的工具调用文本
    （DeepSeek DSML）由跨平台共享层 `server/tools/text_tools.py` 还原成
    `tool_calls`。
  · **账号面**（`agent.xfyun.cn/xingchen-studio/`，Cookie）：积分余额、会员、
    每日登录积分（签到）。信封 `flag:true && code:0` 取 `data`。
"""
from __future__ import annotations

import base64
import json
import re
import time
import uuid
from typing import Any, AsyncIterator
from urllib.parse import urlencode

import httpx

from ... import config
from .. import openai_gateway as gw
from ..base import PlatformError
# 正文里的工具调用还原层是**跨平台共享层**（`server/tools/`），不属于 Trae：
# AStudio 的 Responses 正文同样会漏出 DSML 令牌（`xdeepseek-flash-in` 实测），
# 协议事实与判据完全一致，两边必须共用同一份实现。
from ...tools import text_tools
from . import catalog, constants as C

__all__ = ['chat', 'open_chat', 'fetch_models', 'fetch_balance',
           'fetch_membership', 'fetch_plan_config', 'read_daily_grant',
           'read_popups', 'complete_popup', 'migrate_billing',
           'exchange_model_token', 'exchange_model_token_sync',
           'uid_from_model_token']


# ── 模型网关（Responses）───────────────────────────────────
def _model_key(auth: object) -> str:
    return str((auth or {}).get('key') or '').strip()


def _model_headers(token: str) -> dict[str, str]:
    """模型网关出站头：Bearer + 桌面端内置连接的两个身份头。

    官方插件只发 Bearer 时，网关对体验号回的那句话与桌面端不同
    （plugins#2535）；桌面端内置连接（model-gateway coordinator）每个
    /responses 请求都带 `clientType` / `studioVersion`（参考仓 astudio 0.2.11）。
    """
    return {
        'Authorization': f'Bearer {token}',
        'Accept': 'text/event-stream',
        'Content-Type': 'application/json',
        'User-Agent': C.UA,
        'clientType': C.CLIENT_TYPE,
        'studioVersion': C.STUDIO_VERSION,
    }


def _model_uid(auth: object) -> str:
    """`/responses` 体里 `user` 的取值：凭据 JWT 的 uid，其次 auth 手带的 uid。

    与迁移链同口径（`uid_from_model_token`）：**不能用手填值**，桌面端
    `projectedBody` 用 `builtinUid` 盖过调用方的 `user`。
    """
    key = _model_key(auth)
    return uid_from_model_token(key) or str((auth or {}).get('uid') or '').strip()


_NO_ORDER = re.compile(C.NO_ORDER_RE, re.I)


def _no_order(said: object) -> bool:
    """错误文案是不是「该账号没有此模型的有效订单 / 额度」。"""
    return bool(_NO_ORDER.search(str(said or '')))


def _no_order_error(said: str) -> PlatformError:
    """把 no-order 拒绝归成桌面端同口径的 429（配额用尽），附上语义提示。"""
    text = str(said or '').strip() or 'no valid authorization'
    return PlatformError(f'{text} —— {C.NO_ORDER_HINT}', status=429,
                         code='quota_exceeded')


def uid_from_model_token(token: object) -> str:
    """模型凭据（HS256 JWT）载荷里的 uid；不是 JWT / 没有该声明返回空串。

    迁移请求要的就是这个 uid。**不能用手填的 uid**：粘贴登录时用户可能把
    手机号之类当成 uid 填进来，而桌面端从 JWT 里取。
    """
    text = str(token or '').strip()
    if not text:
        return ''
    parts = text.split('.')
    if len(parts) < 2:
        return ''
    body = parts[1]
    try:
        raw = base64.urlsafe_b64decode(body + '=' * (-len(body) % 4))
        claims = json.loads(raw.decode('utf-8'))
    except (ValueError, TypeError, UnicodeDecodeError):
        return ''
    if not isinstance(claims, dict):
        return ''
    for key in ('uid', 'user_id', 'sub'):
        value = claims.get(key)
        if value not in (None, ''):
            return str(value)
    return ''


async def migrate_billing(key: str, uid: str, *, proxy: str | None = None,
                          timeout: float = C.MIGRATION_TIMEOUT) -> bool:
    """把一个模型凭据迁到 AStudio 的新计费（每个凭据每进程一次）。

    桌面端 3.6.0 改了计费，3.5.5 时代签发的凭据不迁移时积分页有余额、模型
    网关却对通用积分模型回 429。这是**尽力而为**：最多 5 次 / 5 秒，只重试
    408/425/429/5xx 与网络错误，任何失败都只是返回 False，绝不挡请求。
    """
    key = str(key or '').strip()
    uid = str(uid or '').strip()
    if not key or not uid:
        return False
    headers = {
        'Accept': 'application/json',
        'Content-Type': 'application/json',
        'Authorization': f'Bearer {key}',
        'Idempotency-Key': str(uuid.uuid4()),
        'User-Agent': C.UA,
    }
    body = json.dumps({'user_id': uid}, ensure_ascii=False).encode('utf-8')
    deadline = time.monotonic() + max(0.0, timeout)
    for _ in range(C.MIGRATION_ATTEMPTS):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        try:
            async with config.http_client(
                    httpx.Timeout(remaining, connect=min(10.0, remaining)),
                    proxy=gw.selected_proxy(proxy), lane='astudio') as client:
                response = await client.post(C.BILLING_MIGRATION_URL,
                                             headers=headers, content=body)
        except Exception:  # noqa: BLE001 —— 迁移失败不挡请求
            continue
        if 200 <= response.status_code < 300:
            return True
        if (response.status_code not in C.MIGRATION_RETRY_STATUS
                and response.status_code < 500):
            return False
    return False


def _text_of(content: object) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ''
    parts: list[str] = []
    for part in content:
        if isinstance(part, str):
            parts.append(part)
        elif isinstance(part, dict):
            if part.get('type') == 'text' or isinstance(part.get('text'), str):
                parts.append(str(part.get('text') or ''))
            elif part.get('type') in ('image_url', 'image'):
                parts.append('[image]')
    return '\n'.join(parts)


def declared_tool_names(tools: object) -> list[str]:
    """本轮客户端声明的工具名（正文还原的标签白名单）。"""
    names: list[str] = []
    for item in tools if isinstance(tools, (list, tuple)) else []:
        if not isinstance(item, dict):
            continue
        fn = item.get('function') if isinstance(item.get('function'), dict) else item
        name = str(fn.get('name') or '').strip()
        if name:
            names.append(name)
    return names


def _tool_call_delta(calls: list[dict], start: int) -> list[dict]:
    """正文还原出的调用 → OpenAI `delta.tool_calls` 片段。"""
    return [{
        'index': start + offset,
        'id': f'call_rescue_{start + offset}',
        'type': 'function',
        'function': {'name': call['name'], 'arguments': call['arguments']},
    } for offset, call in enumerate(calls)]


def _rescue_calls(text: str, names: list[str]) -> tuple[str, list[dict]]:
    """正文里写出来的调用 → `message.tool_calls`。

    `xdeepseek-flash-in` 等模型会把工具调用漏成 DSML 正文（
    `<｜｜DSML｜｜tool_calls>` + `invoke` / `parameter`）。与 Trae 共用同一套
    **跨平台还原层**（`server/tools/text_tools.py`）：解析成结构化调用，正文只留
    模型真正说过的话。没有声明工具时一律原样透传——那种请求里文本就是正文，
    不该被改写成客户端无法执行的调用。
    """
    if not names or not text:
        return text, []
    calls, rest = text_tools.parse_calls(text, names)
    if not calls:
        return rest, []
    return rest.strip(), [{
        'id': f'call_rescue_{index}',
        'type': 'function',
        'function': {'name': call['name'], 'arguments': call['arguments']},
    } for index, call in enumerate(calls)]


def responses_body(payload: dict, user: str = '') -> dict:
    """Chat 请求体 → Responses 请求体（只翻文本，工具不翻）。

    `user` 非空时写进体里：桌面端内置连接用 `user: <uid>` 声明调用者
    （`builtinUid` 盖过请求自带的），参考仓 astudio 0.2.11。
    """
    body: dict[str, Any] = {'model': str(payload.get('model') or '')}
    if user:
        body['user'] = user
    instructions: list[str] = []
    inputs: list[dict] = []
    for message in payload.get('messages') or []:
        if not isinstance(message, dict):
            continue
        role = message.get('role')
        text = _text_of(message.get('content'))
        if role in ('system', 'developer'):
            if text:
                instructions.append(text)
            continue
        inputs.append({
            'role': 'assistant' if role == 'assistant' else 'user',
            'content': [{'type': 'input_text', 'text': text}],
        })
    if instructions:
        body['instructions'] = '\n\n'.join(instructions)
    body['input'] = inputs
    if payload.get('temperature') is not None:
        body['temperature'] = payload['temperature']
    if payload.get('top_p') is not None:
        body['top_p'] = payload['top_p']
    if payload.get('max_tokens'):
        body['max_output_tokens'] = payload['max_tokens']
    # 上游始终走 SSE；非流式由调用方把事件收齐。
    body['stream'] = True
    return body


async def fetch_models(auth: object, *, proxy: str | None = None,
                       timeout: float = C.MODELS_TIMEOUT) -> list[dict]:
    key = _model_key(auth)
    if not key:
        raise PlatformError('AStudio 账号缺少模型凭据', status=401,
                            code='login_expired')
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=gw.selected_proxy(proxy), lane='astudio') as client:
            response = await client.get(
                C.MODEL_MANAGER_URL,
                headers={'authorization': f'Bearer {key}',
                         'accept': 'application/json',
                         'User-Agent': C.UA})
    except httpx.HTTPError as exc:
        raise gw.network_error('AStudio 模型目录', exc) from exc
    payload = gw.json_or_none(response)
    if response.status_code in (401, 403):
        raise PlatformError('AStudio 拒绝了这份模型凭据', status=401,
                            code='login_expired', payload=payload)
    if response.status_code >= 400:
        raise gw.response_error(response, response.text, payload)
    return catalog.from_catalog(payload)


async def _open_responses(auth: object, payload: dict, *, proxy: str | None,
                          idle_timeout: float) -> httpx.Response:
    key = _model_key(auth)
    if not key:
        raise PlatformError('AStudio 账号缺少模型凭据', status=401,
                            code='login_expired')
    try:
        return await gw.open_stream(
            C.MODEL_GATEWAY_BASE + C.RESPONSES_PATH,
            headers=_model_headers(key),
            body=responses_body(payload, _model_uid(auth)),
            proxy=proxy, idle_timeout=idle_timeout, lane='astudio',
            label='AStudio')
    except PlatformError as exc:
        # 非 SSE 的 JSON 错误体（凭据 / 额度问题可能回 4xx 或 200+JSON）：
        # 「无有效订单」按桌面端口径归 429，而不是 502 上游故障。
        if _no_order(exc.message):
            raise _no_order_error(exc.message) from exc
        raise


async def _events(response: httpx.Response) -> AsyncIterator[dict]:
    buffer = ''
    async for chunk in response.aiter_bytes():
        buffer += chunk.decode('utf-8', 'replace')
        while '\n' in buffer:
            line, buffer = buffer.split('\n', 1)
            line = line.rstrip('\r')
            if not line.startswith('data:'):
                continue
            data = line[5:].strip()
            if not data or data == '[DONE]':
                continue
            try:
                obj = json.loads(data)
            except ValueError:
                continue
            if isinstance(obj, dict):
                yield obj


def _chat_usage(usage: object) -> dict:
    if not isinstance(usage, dict):
        return {}
    prompt = int(usage.get('input_tokens') or 0)
    completion = int(usage.get('output_tokens') or 0)
    return {'prompt_tokens': prompt, 'completion_tokens': completion,
            'total_tokens': prompt + completion}


def _error_text(obj: dict) -> str:
    error = obj.get('error')
    if isinstance(error, dict):
        return str(error.get('message') or error.get('code') or '')
    if isinstance(error, str):
        return error
    if obj.get('type') == 'response.failed':
        resp = obj.get('response') if isinstance(obj.get('response'), dict) else {}
        err = resp.get('error') if isinstance(resp.get('error'), dict) else {}
        return str(err.get('message') or '')
    return str(obj.get('message') or '')


async def _replay(pending: list[dict],
                  rest: AsyncIterator[dict]) -> AsyncIterator[dict]:
    """把 peek 读到的开头事件原样吐回，再接着读剩下的。"""
    for obj in pending:
        yield obj
    async for obj in rest:
        yield obj


async def _peek_stream(response: httpx.Response) -> AsyncIterator[dict]:
    """看流开头到第一个正文事件：no-order 拒绝 → 429，其余原样接回。

    桌面端口径（参考仓 astudio 0.2.11）：`response.created` /
    `response.in_progress` 之后继续看；先遇到的 `error` / `response.failed`
    若说「no valid authorization」就是账号没有该模型的有效订单 / 额度，
    归成 429 `insufficient_quota`。第一个正文事件之后一律放行（与上游
    「其余流原样透传」一致）。只看事件的 `type` 字段：Responses 事件的
    SSE `event:` 名与 `type` 同值，`_events` 已经按 data 解析。
    """
    gen = _events(response)
    pending: list[dict] = []
    while True:
        try:
            obj = await gen.__anext__()
        except StopAsyncIteration:
            break
        pending.append(obj)
        kind = str(obj.get('type') or '')
        if kind in ('response.created', 'response.in_progress'):
            continue
        if kind in ('error', 'response.failed'):
            said = _error_text(obj)
            if _no_order(said):
                await gen.aclose()
                raise _no_order_error(said)
        break
    return _replay(pending, gen)


async def _collect(events: AsyncIterator[dict]) -> tuple[str, str, dict, str, str]:
    text = ''
    reasoning = ''
    usage: dict = {}
    finish = 'stop'
    error = ''
    async for obj in events:
        kind = str(obj.get('type') or '')
        if kind == 'response.output_text.delta':
            text += str(obj.get('delta') or '')
        elif kind in ('response.reasoning_summary_text.delta',
                      'response.reasoning_text.delta'):
            reasoning += str(obj.get('delta') or '')
        elif kind in ('response.completed', 'response.incomplete'):
            resp = obj.get('response') if isinstance(obj.get('response'), dict) else {}
            usage = _chat_usage(resp.get('usage'))
            finish = 'length' if kind == 'response.incomplete' else 'stop'
        elif kind in ('response.failed', 'error'):
            error = _error_text(obj) or 'AStudio 回复失败'
    return text, reasoning, usage, finish, error


def _chunk_id() -> str:
    return f'chatcmpl-astudio-{int(time.time() * 1000):x}'


def _chunk(model: str, delta: dict, *, finish: str | None = None,
           usage: dict | None = None) -> bytes:
    chunk: dict[str, Any] = {
        'id': _chunk_id(),
        'object': 'chat.completion.chunk',
        'created': int(time.time()),
        'model': model,
        'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}],
    }
    if usage:
        chunk['usage'] = usage
    return f'data: {json.dumps(chunk, ensure_ascii=False)}\n\n'.encode('utf-8')


def _error_frame(message: str) -> bytes:
    return (f'data: {json.dumps({"error": {"message": message, "type": "astudio_error"}}, ensure_ascii=False)}\n\n'
            ).encode('utf-8')


_DEGENERATE_MESSAGE = ('模型只给出了工具调用标签/半截调用，没有可执行的调用或正文；'
                       '本轮已中止，请重试')


class _AStudioStream:
    def __init__(self, response: httpx.Response, model: str, *,
                 tool_names: object = (),
                 events: AsyncIterator[dict] | None = None) -> None:
        self._response = response
        self._model = model
        self._closed = False
        self._events = events if events is not None else _events(response)
        # 只有客户端真的声明了 tools，正文里的调用才可能是「模型想调工具」；
        # 没声明工具的请求按纯文本处理，一个字都不改写。
        self._names = list(tool_names or ())
        self._rescue = bool(self._names)
        self._sniffer = text_tools.Sniffer(enabled=self._rescue,
                                           tool_names=self._names)
        self._next_tool = 0
        self._saw_tools = False

    def _frame(self, kind: str, payload: Any) -> bytes:
        if kind == 'tool_calls':
            self._saw_tools = True
            delta = {'tool_calls': _tool_call_delta(payload, self._next_tool)}
            self._next_tool += len(payload)
            return _chunk(self._model, delta)
        return _chunk(self._model, {'content': payload})

    def _degenerate(self, raw: str) -> bool:
        """整轮只剩调用脚手架（空标签 / 半截调用）时不能下发空正文 + stop。"""
        return bool(self._rescue and not self._saw_tools
                    and (self._sniffer.degenerate
                         or text_tools.is_degenerate_call(raw, self._names)))

    async def aiter_bytes(self) -> AsyncIterator[bytes]:
        parts: list[str] = []
        try:
            yield _chunk(self._model, {'role': 'assistant', 'content': ''})
            async for obj in self._events:
                kind = str(obj.get('type') or '')
                if kind == 'response.output_text.delta':
                    value = str(obj.get('delta') or '')
                    if not value:
                        continue
                    parts.append(value)
                    for item in self._sniffer.feed(value):
                        yield self._frame(*item)
                elif kind in ('response.reasoning_summary_text.delta',
                              'response.reasoning_text.delta'):
                    value = str(obj.get('delta') or '')
                    if value:
                        yield _chunk(self._model, {'reasoning_content': value})
                elif kind in ('response.completed', 'response.incomplete'):
                    resp = obj.get('response') if isinstance(obj.get('response'), dict) else {}
                    usage = _chat_usage(resp.get('usage'))
                    finish = 'length' if kind == 'response.incomplete' else 'stop'
                    # 收尾：扣在嗅探器里的残句原样放出，凑齐的调用补成 tool_calls。
                    for item in self._sniffer.flush():
                        yield self._frame(*item)
                    if self._degenerate(''.join(parts)):
                        yield _error_frame(_DEGENERATE_MESSAGE)
                        yield b'data: [DONE]\n\n'
                        return
                    if self._saw_tools and finish not in ('length', 'error'):
                        finish = 'tool_calls'
                    yield _chunk(self._model, {}, finish=finish, usage=usage or None)
                    yield b'data: [DONE]\n\n'
                    return
                elif kind in ('response.failed', 'error'):
                    yield _error_frame(_error_text(obj) or 'AStudio 回复失败')
                    yield b'data: [DONE]\n\n'
                    return
        except Exception as exc:  # noqa: BLE001 —— 流已开始，只能以事件报错
            yield _error_frame(str(exc) or 'AStudio 流中断')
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


async def open_chat(auth: object, payload: dict, *, proxy: str | None = None,
                    idle_timeout: float = C.STREAM_TIMEOUT) -> _AStudioStream:
    response = await _open_responses(auth, payload, proxy=proxy,
                                     idle_timeout=idle_timeout)
    try:
        events = await _peek_stream(response)
    except Exception:
        # peek 期间就判定失败的（no-order → 429）也要关掉上游连接。
        try:
            await response.aclose()
        except Exception:  # noqa: BLE001
            pass
        raise
    return _AStudioStream(response, str(payload.get('model') or ''),
                          tool_names=declared_tool_names(payload.get('tools')),
                          events=events)


async def chat(auth: object, payload: dict, *, proxy: str | None = None,
               timeout: float = C.STREAM_TIMEOUT) -> dict:
    response = await _open_responses(auth, payload, proxy=proxy,
                                     idle_timeout=max(timeout,
                                                      C.STREAM_TIMEOUT))
    try:
        events = await _peek_stream(response)
        text, reasoning, usage, finish, error = await _collect(events)
    finally:
        try:
            await response.aclose()
        except Exception:  # noqa: BLE001
            pass
    if error:
        raise PlatformError(error, status=502, code='upstream_error')
    names = declared_tool_names(payload.get('tools'))
    raw = text
    calls: list[dict] = []
    if names:
        text, calls = _rescue_calls(raw, names)
        if not calls and text_tools.is_degenerate_call(raw, names):
            raise PlatformError(_DEGENERATE_MESSAGE, status=502,
                                code='degenerate_tool_call')
        if calls:
            finish = 'tool_calls'
    message: dict[str, Any] = {
        'role': 'assistant',
        'content': text if (text or not calls) else None,
    }
    if reasoning:
        message['reasoning_content'] = reasoning
    if calls:
        message['tool_calls'] = calls
    return {
        'id': _chunk_id(),
        'object': 'chat.completion',
        'created': int(time.time()),
        'model': str(payload.get('model') or ''),
        'choices': [{
            'index': 0,
            'message': message,
            'finish_reason': finish,
        }],
        'usage': usage,
    }


# ── 账号面（积分 / 签到）────────────────────────────────────
def _cookie(session: dict) -> str:
    parts: list[str] = []
    sso = str(session.get('ssoSessionId') or '').strip()
    if sso:
        parts.extend([f'ssoSessionId={sso}', f'sso_sessionid={sso}'])
    account = str(session.get('accountId') or '').strip()
    if account:
        parts.append(f'account_id={account}')
    token = str(session.get('token') or '').strip()
    if token:
        parts.append(f'token={token}')
    return '; '.join(parts)


def _session_secrets(session: dict) -> tuple[object, ...]:
    """失败消息要遮住的会话凭据（plugins#2342）。"""
    return (session.get('token'), session.get('ssoSessionId'),
            session.get('accountId'))


async def _studio_json(path: str, session: dict, *, method: str = 'GET',
                       body: dict | None = None, proxy: str | None = None,
                       timeout: float = C.REQUEST_TIMEOUT) -> object:
    cookie = _cookie(session)
    if not cookie:
        raise PlatformError('AStudio 账号缺少网页会话', status=400,
                            code='no_cookie')
    headers = {
        'accept': 'application/json',
        'clientType': C.CLIENT_TYPE,
        'studioVersion': C.STUDIO_VERSION,
        'cookie': cookie,
        'User-Agent': C.UA,
    }
    if body is not None:
        headers['content-type'] = 'application/json'
    url = C.STUDIO_API_BASE + path
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=gw.selected_proxy(proxy), lane='astudio') as client:
            if method == 'GET':
                response = await client.get(url, headers=headers)
            else:
                response = await client.post(
                    url, headers=headers,
                    content=json.dumps(body or {}, ensure_ascii=False).encode('utf-8'))
    except httpx.HTTPError as exc:
        raise gw.network_error('AStudio 账号面', exc) from exc
    if response.status_code in (401, 403):
        raise PlatformError('AStudio 会话已失效，请重新登录', status=401,
                            code='login_expired')
    payload = gw.json_or_none(response)
    envelope = payload if isinstance(payload, dict) else {}
    code = envelope.get('code')
    if (response.status_code >= 400 or envelope.get('flag') is False
            or (code is not None and code != 0)):
        if code == 80000 or '重新登录' in str(envelope.get('desc') or ''):
            raise PlatformError('AStudio 会话已失效，请重新登录', status=401,
                                code='login_expired')
        # desc 优先、照旧原样；没有时才补 message / msg——以前这两个字段被丢掉，
        # 失败的签到在卡片 / magpie 日志里只剩一个状态码（plugins#2342）。
        # 非 JSON 回复（nginx / Cloudflare 错误页）给正文开头几句话，去标签。
        secrets = _session_secrets(session)
        said = str(envelope.get('desc') or '')
        said = (gw.mask_secrets(said, *secrets) if said else '') \
            or gw.field_said(envelope.get('message') or envelope.get('msg'),
                             secrets=secrets)
        if not said and payload is None:
            said = gw.body_said(response.text, secrets=secrets)
        raise PlatformError(
            f'AStudio {path} 失败（HTTP {response.status_code}'
            + (f'：{said}' if said else '') + '）',
            status=502 if response.status_code >= 500 else 400,
            code='upstream_error', payload=payload)
    return envelope.get('data')


def _bearer_from_response(response: httpx.Response, *, label: str,
                          secrets: tuple[object, ...] = ()) -> str:
    """换发接口的响应 → `modelBearerToken`；失败按账号面同一口径抛错。"""
    if response.status_code in (401, 403):
        raise PlatformError('AStudio 会话已失效，请重新登录', status=401,
                            code='login_expired')
    payload = gw.json_or_none(response)
    envelope = payload if isinstance(payload, dict) else {}
    code = envelope.get('code')
    if (response.status_code >= 400 or envelope.get('flag') is False
            or (code is not None and code != 0)):
        if code == 80000 or '重新登录' in str(envelope.get('desc') or ''):
            raise PlatformError('AStudio 会话已失效，请重新登录', status=401,
                                code='login_expired')
        said = str(envelope.get('desc') or '')
        said = (gw.mask_secrets(said, *secrets) if said else '') \
            or gw.field_said(envelope.get('message') or envelope.get('msg'),
                             secrets=secrets)
        if not said and payload is None:
            said = gw.body_said(response.text, secrets=secrets)
        raise PlatformError(
            f'AStudio {label}失败（HTTP {response.status_code}'
            + (f'：{said}' if said else '') + '）',
            status=502 if response.status_code >= 500 else 400,
            code='upstream_error', payload=payload)
    data = envelope.get('data')
    token = str((data or {}).get('modelBearerToken') or '').strip() \
        if isinstance(data, dict) else ''
    if not token:
        raise PlatformError(f'AStudio {label}失败：响应里没有 modelBearerToken',
                            status=502, code='upstream_error', payload=payload)
    return token


async def exchange_model_token(session: dict, *, proxy: str | None = None,
                               timeout: float = C.REQUEST_TIMEOUT) -> str:
    """用网页会话 Cookie 换发模型凭据（桌面端启动时的同款 `auth/bearer-token`）。

    返回 `modelBearerToken`（JWT）。只拿到 Cookie 的账号靠它补出对话凭据；
    换发不会作废旧 token，所以反复调用是安全的（桌面端每次启动都调一次）。
    """
    data = await _studio_json(C.BEARER_TOKEN_PATH, session, method='POST',
                              proxy=proxy, timeout=timeout)
    token = str((data or {}).get('modelBearerToken') or '').strip() \
        if isinstance(data, dict) else ''
    if not token:
        raise PlatformError('AStudio 换发模型凭据失败：响应里没有 modelBearerToken',
                            status=502, code='upstream_error', payload=data)
    return token


def exchange_model_token_sync(session: dict, *, proxy: str | None = None,
                              timeout: float = C.REQUEST_TIMEOUT) -> str:
    """`exchange_model_token` 的同步版：导入流程在**线程**里跑（`to_thread`），
    而共享的 `config.http_client` 连接池绑在事件循环上，不能跨线程用。

    与 Kilo / Loomy 的登录线程同一口径：一次性 `httpx.Client`，
    `trust_env=False`，只有显式选中代理时才挂代理。
    """
    cookie = _cookie(session)
    if not cookie:
        raise PlatformError('AStudio 账号缺少网页会话', status=400,
                            code='no_cookie')
    headers = {
        'accept': 'application/json',
        'clientType': C.CLIENT_TYPE,
        'studioVersion': C.STUDIO_VERSION,
        'cookie': cookie,
        'User-Agent': C.UA,
    }
    selected = gw.selected_proxy(proxy)
    kwargs: dict[str, Any] = {'timeout': timeout, 'trust_env': False}
    if selected:
        kwargs['proxy'] = selected
    url = C.STUDIO_API_BASE + C.BEARER_TOKEN_PATH
    try:
        with httpx.Client(**kwargs) as client:
            response = client.post(url, headers=headers)
    except httpx.HTTPError as exc:
        raise gw.network_error('AStudio 换发模型凭据', exc) from exc
    return _bearer_from_response(response, label='换发模型凭据',
                                 secrets=(cookie,))


async def fetch_balance(session: dict, *, proxy: str | None = None,
                        timeout: float = C.REQUEST_TIMEOUT) -> dict:
    data = await _studio_json(C.POINTS_BALANCE_PATH, session, proxy=proxy,
                              timeout=timeout)
    return data if isinstance(data, dict) else {}


async def fetch_membership(session: dict, *, proxy: str | None = None,
                           timeout: float = C.REQUEST_TIMEOUT) -> dict:
    data = await _studio_json(C.MEMBERSHIP_ME_PATH, session, proxy=proxy,
                              timeout=timeout)
    return data if isinstance(data, dict) else {}


async def fetch_plan_config(session: dict, *, proxy: str | None = None,
                            timeout: float = C.REQUEST_TIMEOUT) -> dict:
    data = await _studio_json(C.PLAN_CONFIG_PATH, session, proxy=proxy,
                              timeout=timeout)
    return data if isinstance(data, dict) else {}


def cst_stamp(seconds: float) -> str:
    """北京时间墙上时间 `YYYY-MM-DD HH:mm:ss`（服务端按 +08:00 解释）。"""
    ms = seconds * 1000 + 8 * 3600 * 1000
    tm = time.gmtime(ms / 1000)
    return time.strftime('%Y-%m-%d %H:%M:%S', tm)


def _cst_day_start(seconds: float) -> float:
    return (int((seconds * 1000 + 8 * 3600 * 1000) // 86400000)
            * 86400000 / 1000 - 8 * 3600)


async def read_daily_grant(session: dict, *, proxy: str | None = None,
                           timeout: float = C.REQUEST_TIMEOUT) -> dict | None:
    now = time.time()
    query = urlencode({
        'pageNum': 1,
        'pageSize': 50,
        'direction': 'CREDIT',
        'startTime': cst_stamp(_cst_day_start(now)),
        'endTime': cst_stamp(now),
    })
    data = await _studio_json(f'{C.POINTS_DETAILS_PATH}?{query}', session,
                              proxy=proxy, timeout=timeout)
    items = data.get('items') if isinstance(data, dict) else None
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        if (item.get('direction') == 'CREDIT'
                and item.get('operation') == 'GRANT'
                and item.get('reason') == C.DAILY_GRANT_REASON):
            return item
    return None


async def read_popups(session: dict, *, proxy: str | None = None,
                      timeout: float = C.REQUEST_TIMEOUT) -> list:
    data = await _studio_json(C.POPUPS_PENDING_PATH, session, proxy=proxy,
                              timeout=timeout)
    return data if isinstance(data, list) else []


async def complete_popup(session: dict, popup: dict, *, proxy: str | None = None,
                         timeout: float = C.REQUEST_TIMEOUT) -> object:
    return await _studio_json(
        C.POPUPS_COMPLETE_PATH, session, method='POST',
        body={'popupId': popup.get('popupId'),
              'instanceKey': popup.get('instanceKey')},
        proxy=proxy, timeout=timeout)
