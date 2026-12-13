"""Tabbit 上游协议层（Cookie 会话 + 自定义 SSE 对话）。

边界与其它平台一致：本模块只做「协议翻译」，不含选号、冷却、会话粘性；那些
策略在 `adapter.py`。

Tabbit 的对话不是 OpenAI 兼容，而是三步：

  1. `POST /api/v3/chat/rooms`                 建会话，拿 `room_id`；
  2. `POST /api/v3/chat/rooms/<room>/runs`     把整段对话压成一个 `content` 排队；
  3. `POST /api/v3/chat/rooms/<room>/join`     打开自定义 SSE，读回答案。

`chat` / `open_chat` 把第 3 步的事件翻译成 OpenAI 的 `chat.completion(.chunk)`，
上层网关因此不需要知道 Tabbit 的协议。签到 / 用量走同一份 Cookie 的普通 JSON
接口。
"""
from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any, AsyncIterator
from urllib.parse import quote

import httpx

from ... import config
from .. import openai_gateway as gw
from ..base import PlatformError
from . import constants as C

__all__ = ['chat', 'open_chat', 'fetch_models', 'fetch_usage',
           'fetch_base_info', 'probe_login', 'signin_status', 'signin',
           'flatten']


# ── 凭据 / 站点 ─────────────────────────────────────────────
def _raw(auth: object) -> str:
    return str((auth or {}).get('key') or '').strip()


def _cookie_header(auth: object) -> str:
    raw = _raw(auth)
    if not raw:
        return ''
    uid = str((auth or {}).get('userId') or '').strip()
    header = raw
    if '=' not in raw:
        parts = [f'token={raw}']
        if uid:
            parts.extend([f'user_id={uid}', f'SAPISID={uid}'])
        header = '; '.join(parts)
    if uid and 'user_id=' not in header:
        header += f'; user_id={uid}'
    return header


def _uid_of(auth: object) -> str:
    header = _cookie_header(auth)
    match = re.search(r'(?:^|;\s*)user_id=([^;]+)', header)
    if match:
        return match.group(1).strip()
    match = re.search(r'(?:^|;\s*)token=([^;]+)', header)
    if not match:
        return ''
    from .store import uid_of_token
    return uid_of_token(match.group(1).strip())


def _site_of(auth: object) -> str:
    site = str((auth or {}).get('site') or '').strip()
    return site if site in C.SITES else ''


def _safe_json(text: str) -> object:
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None


def _refusal_code(payload: object) -> int | None:
    if not isinstance(payload, dict):
        return None
    detail = payload.get('detail') or payload.get('details') or payload
    if not isinstance(detail, dict):
        detail = payload
    inner = detail.get('details') if isinstance(detail.get('details'), dict) else {}
    for source in (inner, detail, payload):
        if isinstance(source, dict) and source.get('code') is not None:
            try:
                return int(source['code'])
            except (TypeError, ValueError):
                return None
    return None


def _detail_message(payload: object) -> str:
    if not isinstance(payload, dict):
        return ''
    detail = payload.get('detail') or payload.get('details')
    if isinstance(detail, dict):
        inner = detail.get('details')
        if isinstance(inner, dict) and inner.get('message'):
            return str(inner['message'])
        if detail.get('message'):
            return str(detail['message'])
    if payload.get('message'):
        return str(payload['message'])
    return ''


# ── 请求 ────────────────────────────────────────────────────
def _headers(site: str, cookie: str, body: bool) -> dict[str, str]:
    headers = {
        'cookie': cookie,
        'user-agent': C.UA,
        # `.ai` 的浏览器登录闸门要求每次调用带一个格式正确的 uuid；`.com` 忽略。
        'unique-uuid': str(uuid.uuid4()),
        'origin': site,
        'referer': f'{site}/newtab',
        'accept': 'application/json',
    }
    if body:
        headers['content-type'] = 'application/json'
    return headers


async def _send(site: str, method: str, path: str, cookie: str,
                body: dict | None, *, stream: bool, proxy: str | None,
                timeout: float) -> httpx.Response:
    url = site + path
    headers = _headers(site, cookie, body is not None)
    if stream:
        headers['accept'] = 'text/event-stream'
    async with config.http_client(
            httpx.Timeout(timeout, connect=10),
            proxy=gw.selected_proxy(proxy), lane='tabbit') as client:
        if method == 'GET':
            if stream:
                request = client.build_request('GET', url, headers=headers)
                return await client.send(request, stream=True)
            return await client.get(url, headers=headers)
        content = json.dumps(body or {}, ensure_ascii=False).encode('utf-8')
        if stream:
            request = client.build_request('POST', url, headers=headers,
                                           content=content)
            return await client.send(request, stream=True)
        return await client.post(url, headers=headers, content=content)


async def _request(auth: object, method: str, path: str, *,
                   body: dict | None = None, stream: bool = False,
                   proxy: str | None = None,
                   timeout: float = C.REQUEST_TIMEOUT
                   ) -> tuple[httpx.Response, str]:
    """发一次请求，返回 `(响应, 实际用的站点)`。

    token 没记站点时先试 `.com` 再试 `.ai`（两站账号库独立）；被付费墙（403 +
    492）或错误页拒绝时**不**换站——那说的不是 token 属于哪个站。
    """
    cookie = _cookie_header(auth)
    if not cookie:
        raise PlatformError('Tabbit 账号缺少 token', status=401,
                            code='login_expired')
    site = _site_of(auth)
    candidates = [site] if site else list(C.SITES)
    last_error: PlatformError | None = None
    for candidate in candidates:
        try:
            response = await _send(candidate, method, path, cookie, body,
                                   stream=stream, proxy=proxy, timeout=timeout)
        except httpx.HTTPError as exc:
            last_error = gw.network_error('Tabbit', exc)
            continue
        status = response.status_code
        if status in (401, 403):
            text = ((await response.aread()) if stream else response.content
                    ).decode('utf-8', errors='replace')
            if stream:
                await response.aclose()
            payload = _safe_json(text)
            code = _refusal_code(payload)
            if status == 403 and code == C.PAYWALL_CODE:
                raise PlatformError(
                    gw.body_said(_detail_message(payload), secrets=(cookie,))
                    or '该模型需要 Tabbit 付费套餐',
                    status=402, code='credits_exhausted', payload=payload)
            if status == 403 and payload is None and text.strip():
                # 挡在 Tabbit 前面的错误页：与 token 无关，别再换站。
                raise PlatformError('Tabbit 服务暂时不可用（错误页）',
                                    status=502, code='upstream_error')
            last_error = PlatformError(
                gw.body_said(_detail_message(payload), secrets=(cookie,))
                or f'Tabbit 拒绝了登录（HTTP {status}）',
                status=401, code='login_expired', payload=payload)
            continue
        if status >= 400:
            text = ((await response.aread()) if stream else response.content
                    ).decode('utf-8', errors='replace')
            if stream:
                await response.aclose()
            payload = _safe_json(text)
            raise gw.response_error(response, text, payload, secrets=(cookie,))
        return response, candidate
    raise last_error or PlatformError('Tabbit 账号不可用', status=401,
                                      code='login_expired')


# ── 模型目录 / 账号 / 用量 / 签到 ───────────────────────────
async def fetch_models(auth: object, *, proxy: str | None = None,
                       timeout: float = C.MODELS_TIMEOUT) -> list[dict]:
    response, _ = await _request(auth, 'GET', C.MODELS_PATH, proxy=proxy,
                                 timeout=timeout)
    payload = gw.json_or_none(response)
    models = payload.get('models') if isinstance(payload, dict) else None
    return [m for m in (models or []) if isinstance(m, dict)
            and str(m.get('display_name') or '').strip()]


async def fetch_base_info(auth: object, *, proxy: str | None = None,
                          timeout: float = C.REQUEST_TIMEOUT) -> dict:
    response, _ = await _request(auth, 'GET', C.BASE_INFO_PATH, proxy=proxy,
                                 timeout=timeout)
    payload = gw.json_or_none(response)
    return payload if isinstance(payload, dict) else {}


async def fetch_usage(auth: object, *, proxy: str | None = None,
                      timeout: float = C.REQUEST_TIMEOUT) -> tuple[dict, str]:
    uid = _uid_of(auth)
    path = C.USAGE_PATH + (f'?user_id={quote(uid)}' if uid else '')
    response, site = await _request(auth, 'GET', path, proxy=proxy,
                                    timeout=timeout)
    payload = gw.json_or_none(response)
    return (payload if isinstance(payload, dict) else {}), site


async def signin_status(auth: object, *, proxy: str | None = None,
                        timeout: float = C.REQUEST_TIMEOUT) -> dict:
    response, _ = await _request(auth, 'GET', C.SIGNIN_STATUS_PATH,
                                 proxy=proxy, timeout=timeout)
    payload = gw.json_or_none(response)
    return payload if isinstance(payload, dict) else {}


async def signin(auth: object, *, request_no: str | None = None,
                 proxy: str | None = None,
                 timeout: float = C.REQUEST_TIMEOUT) -> dict:
    body = {'request_no': request_no or str(uuid.uuid4()),
            'scene_codes': list(C.SIGN_IN_SCENES)}
    response, _ = await _request(auth, 'POST', C.SIGNIN_PATH, body=body,
                                 proxy=proxy, timeout=timeout)
    payload = gw.json_or_none(response)
    return payload if isinstance(payload, dict) else {}


async def probe_login(auth: object, *, proxy: str | None = None,
                      timeout: float = C.REQUEST_TIMEOUT) -> tuple[dict, str]:
    """用一份刚粘贴进来的 Cookie 探活，返回 `(base-info, 实际站点)`。

    与普通请求的差别：这里**站点未知时不把 `.ai` 的错误页当成上游故障**。登录
    校验只需要「某个站接受了这份 Cookie」；`.com` 401、`.ai` 403 错误页都是
    「这份 Cookie 在这个站不认」，最终统一报 401，让前端提示重新登录，而不是
    误报 502。
    """
    cookie = _cookie_header(auth)
    if not cookie:
        raise PlatformError('缺少 Cookie', status=401, code='login_expired')
    site = _site_of(auth)
    candidates = [site] if site else list(C.SITES)
    last_error: PlatformError | None = None
    for candidate in candidates:
        try:
            response = await _send(candidate, 'GET', C.BASE_INFO_PATH, cookie,
                                   None, stream=False, proxy=proxy,
                                   timeout=timeout)
        except httpx.HTTPError as exc:
            last_error = gw.network_error('Tabbit', exc)
            continue
        text = response.content.decode('utf-8', errors='replace')
        payload = _safe_json(text)
        if response.status_code == 200:
            return (payload if isinstance(payload, dict) else {}), candidate
        if response.status_code in (401, 403):
            last_error = PlatformError(
                gw.body_said(_detail_message(payload), secrets=(cookie,))
                or 'Tabbit 未接受这份 Cookie',
                status=401, code='login_expired', payload=payload)
            continue
        last_error = gw.response_error(response, text, payload,
                                       secrets=(cookie,))
    raise last_error or PlatformError('Tabbit 未接受这份 Cookie', status=401,
                                      code='login_expired')


# ── 对话：把 OpenAI messages 压成一段 prompt ─────────────────
def _content_of(content: object) -> str:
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


def _history_of(messages: object) -> list[dict]:
    out: list[dict] = []
    for message in messages if isinstance(messages, list) else []:
        if not isinstance(message, dict):
            continue
        role = ('assistant' if message.get('role') == 'assistant'
                else 'system' if message.get('role') == 'system' else 'user')
        content = _content_of(message.get('content'))
        if content:
            out.append({'role': role, 'content': content})
    return out


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 0:
        return ''
    note = f'\n[… {len(text)} characters omitted …]\n'
    room = limit - len(note)
    if room <= 0:
        return text[:limit]
    head = (room * 2 + 2) // 3
    tail = room - head
    return text[:head] + note + (text[-tail:] if tail else '')


def flatten(history: list[dict], limit: int = C.PROMPT_LIMIT) -> str:
    """把一段对话写成一段 prompt（Tabbit 的一个 turn 只收一个 `content`）。"""
    systems = [m['content'] for m in history if m['role'] == 'system']
    turns = [m for m in history if m['role'] != 'system']
    last_user = None
    last_index = -1
    for index in range(len(turns) - 1, -1, -1):
        if turns[index]['role'] == 'user':
            last_user = turns[index]
            last_index = index
            break
    before = turns[:last_index] if last_user else turns
    header = ('Below is the conversation so far. Answer the final user '
              'message, continuing it.\n\n')
    omitted = '[earlier conversation omitted]'
    sep = '\n\n'
    if not systems and not before:
        return 'user: ' + _clip(last_user['content'] if last_user else '',
                                limit - 6)
    note = len(omitted) + len(sep) if before else 0
    left = limit - len(header) - len(sep) - 6
    last = 'user: ' + _clip(last_user['content'] if last_user else '',
                            max(0, ((left - note) * 2) // 3))
    left -= len(last) - 6 + note
    system = ''
    if systems:
        tag = '[system]\n'
        share = (left * 6) // 10 if before else left
        body = _clip(sep.join(systems), max(0, share - len(tag) - len(sep)))
        if body:
            system = tag + body
            left -= len(system) + len(sep)
    kept: list[str] = []
    dropped = False
    for index in range(len(before) - 1, -1, -1):
        message = before[index]
        label = 'assistant: ' if message['role'] == 'assistant' else 'user: '
        need = len(label) + len(message['content']) + len(sep)
        if need <= left:
            kept.insert(0, label + message['content'])
            left -= need
            continue
        space = left - len(label) - len(sep)
        if space >= 500:
            kept.insert(0, label + _clip(message['content'], space))
            left -= len(label) + space + len(sep)
        dropped = True
        break

    def render() -> str:
        lines: list[str] = []
        if system:
            lines.append(system)
        if dropped:
            lines.append(omitted)
        lines.extend(kept)
        return header + sep.join(lines) + (sep if lines else '') + last

    out = render()
    while len(out) > limit and kept:
        kept.pop(0)
        dropped = True
        out = render()
    return out


def _escape_html(text: str) -> str:
    return (str(text).replace('&', '&amp;').replace('<', '&lt;')
            .replace('>', '&gt;'))


# ── 对话：三步 ──────────────────────────────────────────────
async def _create_room(auth: object, *, proxy: str | None,
                       timeout: float) -> str:
    response, _ = await _request(auth, 'POST', C.ROOMS_PATH, body={},
                                 proxy=proxy, timeout=timeout)
    payload = gw.json_or_none(response)
    room = payload.get('room_id') if isinstance(payload, dict) else None
    if not room:
        raise PlatformError('Tabbit 未创建会话', status=502,
                            code='bad_upstream', payload=payload)
    return str(room)


async def _run_turn(auth: object, room: str, payload: dict, *,
                    proxy: str | None, timeout: float) -> None:
    model = str(payload.get('model') or '').strip()
    if not model:
        raise PlatformError('缺少模型名', status=400, code='bad_request')
    content = flatten(_history_of(payload.get('messages')))
    rid = f'tab_{uuid.uuid4()}'
    body = {
        'client_run_id': rid,
        'client_message_id': rid,
        # 网页端普通对话就是这组值：打开 plan_mode、关闭 agent_mode。
        'agent_plan_mode_enabled': True,
        'input_payload': {
            'task_name': 'chat',
            'content': content,
            'parent_message_id': None,
            'selected_model': [model],
            'references': [],
            'metadatas': {'html_content': f'<p>{_escape_html(content)}</p>'},
            'page_info_list': [],
            'is_mobile': False,
            'agent_mode': False,
        },
    }
    path = C.RUNS_PATH.format(room=quote(room, safe=''))
    await _request(auth, 'POST', path, body=body, proxy=proxy, timeout=timeout)


async def _join(auth: object, room: str, *, proxy: str | None,
                timeout: float) -> httpx.Response:
    body = {
        'page_instance_id': str(uuid.uuid4()),
        'device_id_hash': C.DEVICE_HASH,
        'surface': 'session',
        'last_event_id': None,
    }
    path = C.JOIN_PATH.format(room=quote(room, safe=''))
    response, _ = await _request(auth, 'POST', path, body=body, stream=True,
                                 proxy=proxy, timeout=timeout)
    return response


async def _stop(auth: object, room: str, *, proxy: str | None) -> None:
    try:
        await _request(auth, 'POST', C.STOP_PATH, body={'room_id': room},
                       proxy=proxy, timeout=5.0)
    except PlatformError:
        pass


async def _iter_sse(response: httpx.Response
                    ) -> AsyncIterator[tuple[str, str]]:
    buffer = ''
    event = ''
    data_lines: list[str] = []
    async for chunk in response.aiter_bytes():
        buffer += chunk.decode('utf-8', 'replace')
        while '\n' in buffer:
            line, buffer = buffer.split('\n', 1)
            line = line.rstrip('\r')
            if line == '':
                if event or data_lines:
                    yield event or 'message', '\n'.join(data_lines)
                event = ''
                data_lines = []
                continue
            if line.startswith(':'):
                continue
            field, _, value = line.partition(':')
            value = value[1:] if value.startswith(' ') else value
            if field == 'event':
                event = value
            elif field == 'data':
                data_lines.append(value)
    if event or data_lines:
        yield event or 'message', '\n'.join(data_lines)


async def _turn_deltas(response: httpx.Response
                       ) -> AsyncIterator[tuple[str, Any]]:
    """一个 turn 的增量：`('thinking', 文本)` / `('text', 文本)` / `('end', 状态)`。"""
    history: list[dict] = []
    state: dict[str, Any] = {'text': '', 'reasoning': '', 'completed': False,
                             'failed': None, 'model': None, 'truncated': False}
    async for event, data in _iter_sse(response):
        payload = _safe_json(data)
        inner = payload.get('payload') if isinstance(payload, dict) else {}
        inner = inner if isinstance(inner, dict) else {}
        if event == 'message_history':
            messages = inner.get('messages')
            history = messages if isinstance(messages, list) else []
        elif event == 'active_runs_snapshot':
            runs = inner.get('runs')
            run = runs[0] if isinstance(runs, list) and runs else {}
            run = run if isinstance(run, dict) else {}
            message_id = run.get('assistant_message_id')
            mine = next((m for m in history if isinstance(m, dict)
                         and m.get('message_id') == message_id), None)
            if mine and mine.get('content'):
                state['text'] = str(mine['content'])
                yield 'text', str(mine['content'])
            if mine and mine.get('reasoning_content'):
                state['reasoning'] = str(mine['reasoning_content'])
        elif event == 'assistant_message_started':
            state['run_id'] = inner.get('run_id')
        elif event == 'event_message_chunk':
            if inner.get('chunk_type') == 'thinking':
                chunk = inner.get('chunk_payload')
                value = str((chunk or {}).get('reasoning_content') or '')
                if value:
                    state['reasoning'] += value
                    yield 'thinking', value
        elif event == 'assistant_message_delta':
            chunk = inner.get('chunk_payload')
            value = str((chunk or {}).get('content') or '')
            if value:
                state['text'] += value
                yield 'text', value
        elif event == 'assistant_message_finished':
            if inner.get('model_name'):
                state['model'] = str(inner['model_name'])
        elif event == 'run_completed':
            state['completed'] = True
        elif event == 'run_failed':
            state['failed'] = inner or {'status': 'FAILED'}
    if not state['completed'] and not state['failed']:
        state['truncated'] = True
    yield 'end', state


# ── OpenAI 形状的帧 ─────────────────────────────────────────
def _chunk_id() -> str:
    return f'chatcmpl-tabbit-{int(time.time() * 1000):x}'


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
    return (f'data: {json.dumps({"error": {"message": message, "type": "tabbit_error"}}, ensure_ascii=False)}\n\n'
            ).encode('utf-8')


class _TabbitStream:
    """把 Tabbit 的自定义 SSE 翻译成 OpenAI chunk 字节流。"""

    def __init__(self, auth: object, room: str, response: httpx.Response,
                 model: str, proxy: str | None) -> None:
        self._auth = auth
        self._room = room
        self._response = response
        self._model = model
        self._proxy = proxy
        self._closed = False

    async def aiter_bytes(self) -> AsyncIterator[bytes]:
        text = ''
        try:
            yield _chunk(self._model, {'role': 'assistant', 'content': ''})
            async for kind, value in _turn_deltas(self._response):
                if kind == 'thinking':
                    yield _chunk(self._model, {'reasoning_content': value})
                elif kind == 'text':
                    text += value
                    yield _chunk(self._model, {'content': value})
                elif kind == 'end':
                    if value.get('failed'):
                        yield _error_frame(
                            'Tabbit 的回复失败：'
                            + json.dumps(value['failed'], ensure_ascii=False)[:300])
                        yield b'data: [DONE]\n\n'
                        return
                    if value.get('truncated'):
                        yield _error_frame('Tabbit 的回复未正常结束')
                        yield b'data: [DONE]\n\n'
                        return
                    yield _chunk(self._model, {}, finish='stop')
                    yield b'data: [DONE]\n\n'
        except PlatformError as exc:
            yield _error_frame(exc.message)
            yield b'data: [DONE]\n\n'
        except Exception as exc:  # noqa: BLE001 —— 流已开始，只能以事件报错
            yield _error_frame(str(exc) or 'Tabbit 流中断')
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
        # 早退时让 Tabbit 停掉这个 turn，别再消耗账号额度。
        await _stop(self._auth, self._room, proxy=self._proxy)


async def open_chat(auth: object, payload: dict, *, proxy: str | None = None,
                    idle_timeout: float = C.STREAM_TIMEOUT
                    ) -> _TabbitStream:
    room = await _create_room(auth, proxy=proxy, timeout=C.REQUEST_TIMEOUT)
    await _run_turn(auth, room, payload, proxy=proxy,
                    timeout=C.REQUEST_TIMEOUT)
    response = await _join(auth, room, proxy=proxy, timeout=idle_timeout)
    model = str(payload.get('model') or '')
    return _TabbitStream(auth, room, response, model, proxy)


async def chat(auth: object, payload: dict, *, proxy: str | None = None,
               timeout: float = C.STREAM_TIMEOUT) -> dict:
    room = await _create_room(auth, proxy=proxy, timeout=C.REQUEST_TIMEOUT)
    await _run_turn(auth, room, payload, proxy=proxy,
                    timeout=C.REQUEST_TIMEOUT)
    response = await _join(auth, room, proxy=proxy,
                           timeout=max(timeout, C.STREAM_TIMEOUT))
    text = ''
    reasoning = ''
    failed: Any = None
    truncated = False
    try:
        async for kind, value in _turn_deltas(response):
            if kind == 'text':
                text += value
            elif kind == 'thinking':
                reasoning += value
            elif kind == 'end':
                failed = value.get('failed')
                truncated = value.get('truncated')
    finally:
        try:
            await response.aclose()
        except Exception:  # noqa: BLE001
            pass
    if failed:
        raise PlatformError(
            'Tabbit 的回复失败：'
            + json.dumps(failed, ensure_ascii=False)[:300],
            status=502, code='upstream_error')
    if truncated:
        raise PlatformError('Tabbit 的回复未正常结束', status=502,
                            code='upstream_error')
    return {
        'id': _chunk_id(),
        'object': 'chat.completion',
        'created': int(time.time()),
        'model': str(payload.get('model') or ''),
        'choices': [{
            'index': 0,
            'message': {'role': 'assistant', 'content': text,
                        **({'reasoning_content': reasoning} if reasoning else {})},
            'finish_reason': 'stop',
        }],
        'usage': {},
    }
