"""LobsterAI（网易有道龙虾）上游协议层（OpenAI Chat Completions + 有道账号令牌）。

边界与其它平台一致：本模块只做「协议翻译」，不含选号、冷却、会话粘性；那些
策略在 `adapter.py`。

四条链路：

  · **对话**：`POST /api/proxy/v1/chat/completions`（OpenAI 形状，**只支持
    流式**——`stream:false` 上游返回 500，非流式请求由适配器强制 `stream:true`
    后在这里聚合）。上游会把错误塞在 **HTTP 200 流首**（`event:error` /
    `proxy_error` / `upstream_error`，例如 40301「模型不可见或无访问权限」），
    所以发请求后要先预读流头判错再交出去；
  · **思考档位阶梯**：请求体剥掉顶层 `thinking` / `reasoning_effort`，包进
    `lobsterai_options: {version:1, thinking:{level}}`（capability 头必须声明
    `thinking-level-control-v1`）。「始终思考」类模型（glm-5.3 / MiniMax-M3 等）
    不接受 `off`，按 default → high → 完全不带 `lobsterai_options` 升档重试，
    成功一次就记住形态（进程内 `_shape_cache`），下次直接命中；Kimi K3 走固定
    契约（上下文 / 输出 1,048,576、`reasoning_effort=max`、剥采样字段）；
  · **模型目录**：`GET /api/models/available`（Bearer，可带 `keyfrom`）；
  · **账号**：`POST /api/auth/exchange` 用登录回调的授权码换
    `accessToken + refreshToken`；`POST /api/auth/refresh` 续期（401 / 业务码
    40100 / 40101 为终止性失败）；`/api/user/quota` 与 `/api/user/profile-summary`
    查积分（含活动积分）；`/api/client-activities/*` 每日签到。

错误分类（Go 参考 `classify.go` 的口径）：

  · 402 或 body 命中余额不足关键词 → `PlatformError(402, credits_exhausted)`，
    网关给账号硬冷却（12 小时）；
  · 40100 / 40101 / token rejected → `401, login_expired`（会话失效换号）；
  · 40302 / 账号已被禁用 → `403, account_banned`（适配器禁用账号）；
  · 40301 / 模型不可见 / 无访问权限 → `403, no_permission`（换号，不冷却）；
  · 429 → 限流；404 → 模型名写错（短冷却不计数）；5xx → 上游故障换号；
    其它 4xx → 客户端错误直接上抛不换号。

流式透传时把额度 / 推广文案整行换成中立 error 事件（`upstream_quota`），并
保证 `data: [DONE]` 结尾；`usage` 取末尾 chunk。
"""
from __future__ import annotations

import json
import re
import secrets
import time
from typing import Any, AsyncIterator
from urllib.parse import quote

import httpx

from ... import config
from .. import openai_gateway as gw
from ..base import PlatformError
from ..creditcooling import quota_cooling_reason
from . import catalog, constants as C, store

__all__ = [
    'chat', 'open_chat', 'fetch_models', 'verify_access',
    'exchange_code', 'exchange_code_sync', 'refresh_tokens',
    'refresh_tokens_sync', 'quota', 'profile_summary', 'daily_checkin',
    'invitation_progress', 'build_body', 'normalize_messages', 'classify',
    'error_message_of', 'quota_notice',
]

# ── 上游错误词表（Go 参考 classify.go 原文）──────────────────
# 余额不足（含推广口吻）：命中 = 硬冷却。
_HARD_MARKERS = [
    'insufficient credit', 'no credit', 'credit exhausted', 'out of credit',
    'quota exceeded', 'quota exhaust', 'payment required', 'credit not enough',
    'not enough credit', 'freecreditsused', 'free credits used',
    '积分不足', '额度不足', '余额不足', '积分用完', '额度用尽', '没有积分',
    '积分耗尽', '免费额度', '额度已用完', '额度用完', '免费额度已用完',
    '请升级套餐', '升级套餐', 'free quota', 'quota used up',
    'quota exhausted', 'insufficient balance',
]
# 会话失效（refresh 被拒的终止性错误码）。
_SESSION_DEAD_MARKERS = ['40100', '40101', 'token rejected',
                         'refresh token was rejected']
# 账号被封禁（HTTP 403 + code 40302）。判定必须先于通用 4xx。
_BANNED_MARKERS = ['40302', '账号已被禁用', '账号已被封禁', '账号封禁',
                   '用户已被禁用']
# 「这个号没有这个模型的权限」（权限按账号算，40301 也可能是形态问题，
# 阶梯走完还回 40301 才按权限换号）。
_ACCESS_MARKERS = ['模型不可见或无访问权限', '40301', '没有访问权限', '无权限']
# 思考形态问题（阶梯重试判据）。
_THINK_MARKERS = [
    '不支持关闭思考', '始终思考', 'does not have a valid thinkingConfig',
    'thinkingConfig', 'thinking-level-control', 'not support thinking off',
    'unsupported thinking level', '模型不可见或无访问权限',
]
# 流中额度 / 推广文案（整行替换）。
_QUOTA_WORDS = [
    '免费额度', '额度已用完', '额度用完', '额度用尽', '额度不足', '余额不足',
    '积分不足', '积分用完', '请升级套餐', '升级套餐', 'quota exceeded',
    'insufficient balance', 'insufficient credit', 'insufficient quota',
    'out of credit', 'payment required', 'free quota',
]
QUOTA_NOTICE = '上游额度暂时不可用，网关已自动切换其它线路，请稍后重试'
_QUOTA_FRAME = ('data: {"error":{"message":"' + QUOTA_NOTICE +
                '","type":"api_error","code":"upstream_quota"}}\n\n')

# 模型 → 上次成功的思考形态（进程内记忆，重启失效无妨）。
_shape_cache: dict[str, str] = {}


def _pick(raw: dict, *keys: str) -> str:
    for key in keys:
        value = raw.get(key)
        if value not in (None, ''):
            return str(value).strip()
    return ''


def _access_of(auth: object) -> str:
    return str((auth or {}).get('key') or '').strip()


def _error_message(error: object, fallback: str = '上游返回错误') -> str:
    if isinstance(error, dict):
        for key in ('message', 'msg', 'detail', 'desc'):
            value = error.get(key)
            if value not in (None, ''):
                return str(value)
    if isinstance(error, str) and error.strip():
        return error
    return fallback


def error_status(error: object) -> int:
    """上游错误对象 → 客户端状态码：限流 429，4xx/5xx code 沿用，其余 502。"""
    if isinstance(error, dict):
        try:
            code = int(str(error.get('code') or ''))
        except (TypeError, ValueError):
            code = 0
        if 400 <= code <= 599:
            return code
    return 502


def error_message_of(text: str, fallback: str) -> str:
    """从上游错误正文里摘 message；非 JSON 时给原文摘要。"""
    raw = str(text or '').strip()
    if raw[:1] in '{[':
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            return _error_message(parsed.get('error') or parsed, fallback)
        if isinstance(parsed, list) and parsed:
            return _error_message(parsed[0], fallback)
    return gw.body_said(raw) or fallback


def classify(status: int, body: str) -> tuple[int, str]:
    """上游 HTTP 状态 + 正文 → `(PlatformError.status, code)`。"""
    text = str(body or '')
    low = text.lower()
    if status == 402:
        return 402, 'credits_exhausted'
    for marker in _HARD_MARKERS:
        if marker in low or marker in text:
            return 402, 'credits_exhausted'
    for marker in _SESSION_DEAD_MARKERS:
        if marker in text:
            return 401, 'login_expired'
    for marker in _BANNED_MARKERS:
        if marker in text:
            return 403, 'account_banned'
    for marker in _ACCESS_MARKERS:
        if marker in text:
            return 403, 'no_permission'
    if status == 429:
        return 429, 'rate_limited'
    if status == 404:
        return 404, 'model_not_found'
    if status >= 500:
        return 502, 'upstream_error'
    if status >= 400:
        # 其它 4xx 是客户端错误（请求形状 / 参数写错）：按原状态上抛，
        # 不换号也不冷却（403 的权限类已由上面的词表先映射）。
        return status, 'bad_request'
    return 0, ''


def _needs_thinking_retry(text: str) -> bool:
    return any(marker in str(text or '') for marker in _THINK_MARKERS)


def _is_quota_text(text: str) -> bool:
    low = str(text or '').lower()
    return any(marker in low or marker in str(text or '')
               for marker in _QUOTA_WORDS)


def _raise_http(status: int, text: str, fallback: str) -> PlatformError:
    mapped, code = classify(status, text)
    message = error_message_of(text, fallback) if status >= 400 else fallback
    return PlatformError(message, status=mapped, code=code, payload=text[:2000])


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


def _apply_kimi_k3(body: dict) -> None:
    """Kimi K3 固定契约（Magpie `applyKimiK3Contract`）。"""
    for key in ('thinking', 'reasoningEffort', 'lobsterai_options',
                'temperature', 'top_p', 'n', 'presence_penalty',
                'frequency_penalty', 'stream_options'):
        body.pop(key, None)
    if body.get('max_completion_tokens') is not None \
            and body.get('max_tokens') is None:
        body['max_tokens'] = body['max_completion_tokens']
    body.pop('max_completion_tokens', None)
    body['reasoning_effort'] = 'max'
    for message in body.get('messages') or []:
        if isinstance(message, dict) and message.get('role') == 'assistant' \
                and isinstance(message.get('tool_calls'), list) \
                and message['tool_calls'] \
                and 'reasoning_content' not in message:
            message['reasoning_content'] = ''


def build_body(payload: dict, info: dict | None = None, *,
               step: str = 'default') -> dict:
    """OpenAI 请求体 → 上游请求体（deep copy，不污染调用方对象）。

    `step`：`default`（按请求 / 模型默认档）、`high`（强制 high）、
    `none`（完全不带 lobsterai_options）。
    """
    body = json.loads(json.dumps(payload)) if isinstance(payload, dict) else {}
    body['stream'] = True
    model_id = str(body.get('model') or '').strip() or C.DEFAULT_MODEL
    info = info if isinstance(info, dict) else {}
    vision = bool(info.get('supports_image') or info.get('supports_video'))
    body['messages'] = normalize_messages(body.get('messages'), vision=vision)

    if catalog.is_kimi_k3(model_id):
        _apply_kimi_k3(body)
        return body

    # 思考档位：顶层 thinking / reasoning_effort 一律剥掉，包进
    # lobsterai_options（capability 头见 `_chat_headers`）。
    # 先读调用方要的档位，再剥；否则读到的永远是空。
    requested = _pick(body, 'reasoning_effort', 'reasoningEffort')
    if not requested:
        thinking_req = body.get('thinking')
        if isinstance(thinking_req, dict):
            requested = _pick(thinking_req, 'level', 'effort')
        elif isinstance(thinking_req, str):
            requested = thinking_req.strip()
    if not requested:
        reasoning = body.get('reasoning')
        if isinstance(reasoning, dict):
            requested = _pick(reasoning, 'effort', 'level')
    if not requested:
        options = body.get('lobsterai_options')
        if isinstance(options, dict) and isinstance(
                options.get('thinking'), dict):
            requested = _pick(options['thinking'], 'level')
    body.pop('thinking', None)
    body.pop('reasoning_effort', None)
    body.pop('reasoningEffort', None)
    thinking = info.get('thinking')
    caps = info.get('request_capabilities') or []
    supports_options = not caps or 'thinking-level-control-v1' in caps
    if step == 'none':
        body.pop('lobsterai_options', None)
    elif isinstance(thinking, dict) and supports_options:
        level = 'high' if step == 'high' \
            else catalog.resolve_thinking_level(thinking, requested)
        if level:
            body['lobsterai_options'] = {'version': 1,
                                         'thinking': {'level': level}}
        else:
            body.pop('lobsterai_options', None)

    # 标准化 tool_choice：空串 / "none" 删除（Go 参考行为）。
    tool_choice = body.get('tool_choice')
    if tool_choice in (None, '', 'none'):
        body.pop('tool_choice', None)
    return body


# ── 请求头 ──────────────────────────────────────────────────
def _session_header(value: object) -> str:
    raw = str(value or '').strip()
    if not raw:
        return ''
    return re.sub(r'[^a-zA-Z0-9_.:-]', '_', raw)[:C.MAX_SESSION_HEADER_LENGTH]


def _last_user_message(payload: dict) -> str:
    for message in reversed(payload.get('messages') or []):
        if not isinstance(message, dict) or message.get('role') != 'user':
            continue
        content = message.get('content')
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text = ''.join(str(part.get('text') or '')
                           for part in content
                           if isinstance(part, dict)
                           and isinstance(part.get('text'), str))
        else:
            text = ''
        if text.strip():
            return text.strip()
    return ''


def _chat_headers(access: str, auth: object, payload: dict) -> dict[str, str]:
    headers: dict[str, str] = {
        'Authorization': f'Bearer {access}',
        'Content-Type': 'application/json',
        'Accept': 'text/event-stream, application/json',
        'User-Agent': C.CLIENT_UA,
        'X-LobsterAI-Client-Version': C.CLIENT_VERSION,
        'X-LobsterAI-Client-Capabilities': C.CLIENT_CAPABILITIES,
    }
    enterprise_id = str((auth or {}).get('enterprise_id') or '')
    if enterprise_id and str((auth or {}).get('account_mode')
                             or '').lower() == 'enterprise':
        headers[C.ENTERPRISE_MODE_HEADER] = 'enterprise'
        headers[C.ENTERPRISE_ID_HEADER] = enterprise_id
    session = _session_header(
        payload.get('session_id') or payload.get('sessionId'))
    if session:
        headers['x-lobster-session-id'] = session
    # W3C trace context：trace id 同时是 turn id，用户消息 URL 编码随行。
    trace_id = secrets.token_hex(16)
    span_id = secrets.token_hex(8)
    headers['traceparent'] = f'00-{trace_id}-{span_id}-01'
    headers['x-lobster-turn-id'] = trace_id
    said = _last_user_message(payload)
    if said:
        headers['x-lobster-user-message'] = quote(
            said[:200], safe='')
    headers['accept-language'] = 'zh-CN'
    headers['sec-fetch-site'] = 'none'
    headers['sec-fetch-mode'] = 'no-cors'
    headers['sec-fetch-dest'] = 'empty'
    headers['priority'] = 'u=4, i'
    return headers


# ── 对话 ────────────────────────────────────────────────────
class _LobsterStream:
    """上游 SSE 透传流。

    与「原样透传」的差别只在三处：流中额度 / 推广文案整行换成中立 error 事件
    （`quota_hit=True`，供 aclose 给账号上硬冷却）、保证 `data: [DONE]` 结尾、
    `usage` 收集（供非流式聚合与统计）。
    """

    def __init__(self, response: httpx.Response, model: str, *,
                 uid: str = '') -> None:
        self._response = response
        self._model = model
        self._uid = uid
        self._iter = response.aiter_lines().__aiter__()
        self._pending: list[str] = []
        self._head = ''
        self._done = False
        self._closed = False
        self.quota_hit = False
        self.usage: dict = {}

    async def prime(self) -> None:
        """预读流头（最多 4 行 / 4KB，空行即停），供阶梯重试与判错。"""
        lines: list[str] = []
        size = 0
        async for line in self._iter:
            text = str(line or '').rstrip('\r')
            lines.append(text)
            self._pending.append(text)
            size += len(text) + 1
            if not text.strip() or size >= 4096 or len(lines) >= 4:
                break
        self._head = '\n'.join(lines)

    def head(self) -> str:
        return self._head

    def head_error(self) -> dict | None:
        """流头里的错误对象；不是错误返回 None。"""
        head = self._head
        if not head:
            return None
        if 'event:error' not in head and 'event: error' not in head \
                and 'proxy_error' not in head.lower() \
                and 'upstream_error' not in head.lower():
            return None
        for line in head.splitlines():
            if not line.startswith('data:'):
                continue
            payload = line[5:].strip()
            if not payload or payload == '[DONE]':
                continue
            try:
                obj = json.loads(payload)
            except ValueError:
                continue
            if isinstance(obj, dict):
                # 上游两种帧都见过：`{"error": {...}}` 与扁平的
                # `{"message": ..., "code": ...}`。统一把内层错误对象交出去，
                # 否则 `message` / `code` 取不到，判错会退化成 502。
                inner = obj.get('error')
                if isinstance(inner, dict):
                    return inner
                if isinstance(inner, str) and inner.strip():
                    return {'message': inner.strip()}
                return obj
        return {'message': head[:200]}

    @staticmethod
    def _sanitize_line(line: str) -> tuple[str, bool]:
        """额度 / 推广文案所在的 data 行 → 中立 error 帧。"""
        text = str(line or '').strip()
        if text.startswith('data:') and _is_quota_text(text):
            return _QUOTA_FRAME, True
        return str(line or ''), False

    async def _lines(self) -> AsyncIterator[str]:
        for line in self._pending:
            yield line
        self._pending.clear()
        async for line in self._iter:
            yield line

    async def aiter_bytes(self) -> AsyncIterator[bytes]:
        saw_done = False
        try:
            async for line in self._lines():
                text = str(line or '').rstrip('\r')
                if not text:
                    # SSE 的空行是帧分隔符，不能吞。
                    yield b'\n'
                    continue
                sanitized, hit = self._sanitize_line(text)
                if hit:
                    self.quota_hit = True
                if '[DONE]' in sanitized:
                    saw_done = True
                if not sanitized.endswith('\n'):
                    sanitized += '\n'
                yield sanitized.encode('utf-8') if isinstance(
                    sanitized, str) else sanitized
        except PlatformError:
            raise
        except Exception as exc:  # noqa: BLE001 —— 流已开始，只能以事件报错
            yield (f'data: {json.dumps({"error": {"message": str(exc) or "LobsterAI 流中断", "type": "api_error", "code": "upstream_stream_error"}}, ensure_ascii=False)}\n\n'
                   .encode('utf-8'))
        finally:
            if not saw_done:
                yield b'data: [DONE]\n\n'

    async def aggregate(self) -> dict:
        """非流式出口：把整条流聚合回单个 OpenAI chat.completion 响应。"""
        id_, model, created = '', self._model, 0
        content: list[str] = []
        reasoning: list[str] = []
        role = 'assistant'
        finish = 'stop'
        usage: dict = {}
        tool_calls: dict[int, dict] = {}
        tool_order: list[int] = []
        saw_any = False
        async for raw in self.aiter_bytes():
            for line in raw.decode('utf-8', 'replace').splitlines():
                text = line.strip()
                if not text.startswith('data:'):
                    continue
                payload = text[5:].strip()
                if not payload or payload == '[DONE]':
                    continue
                try:
                    chunk = json.loads(payload)
                except ValueError:
                    continue
                if not isinstance(chunk, dict):
                    continue
                saw_any = True
                error = chunk.get('error')
                if error:
                    code = str((error.get('code') if isinstance(error, dict)
                                else '') or '')
                    if code == 'upstream_quota' or _is_quota_text(
                            _error_message(error, '')):
                        raise PlatformError(QUOTA_NOTICE, status=402,
                                            code='credits_exhausted',
                                            payload=chunk)
                    raise PlatformError(
                        _error_message(error, 'LobsterAI 流内错误'),
                        status=error_status(error), code='upstream_error',
                        payload=chunk)
                id_ = id_ or str(chunk.get('id') or '')
                model = model or str(chunk.get('model') or '') or self._model
                created = created or int(chunk.get('created') or 0)
                if isinstance(chunk.get('usage'), dict):
                    usage.update(chunk['usage'])
                for choice in chunk.get('choices') if isinstance(
                        chunk.get('choices'), list) else []:
                    if not isinstance(choice, dict):
                        continue
                    if choice.get('finish_reason'):
                        finish = choice['finish_reason']
                    delta = choice.get('delta')
                    if not isinstance(delta, dict):
                        continue
                    if delta.get('role'):
                        role = delta['role']
                    if isinstance(delta.get('content'), str):
                        content.append(delta['content'])
                    if isinstance(delta.get('reasoning_content'), str):
                        reasoning.append(delta['reasoning_content'])
                    for call in delta.get('tool_calls') if isinstance(
                            delta.get('tool_calls'), list) else []:
                        if not isinstance(call, dict):
                            continue
                        index = int(call.get('index') or 0)
                        merged = tool_calls.get(index)
                        if merged is None:
                            merged = {'index': index}
                            tool_calls[index] = merged
                            tool_order.append(index)
                        _merge_tool_call(merged, call)
        if not saw_any:
            raise PlatformError('LobsterAI 流中没有数据', status=502,
                                code='bad_upstream')
        if not id_:
            id_ = f'chatcmpl-lobsterai-{int(time.time() * 1000):x}'
        message: dict[str, Any] = {'role': role, 'content': ''.join(content)}
        if reasoning:
            message['reasoning_content'] = ''.join(reasoning)
        if tool_order:
            tool_order.sort()
            message['tool_calls'] = [tool_calls[i] for i in tool_order]
        out: dict[str, Any] = {
            'id': id_,
            'object': 'chat.completion',
            'created': created or int(time.time()),
            'model': model,
            'choices': [{'index': 0, 'message': message,
                         'finish_reason': finish}],
        }
        if usage:
            out['usage'] = usage
            self.usage.update(usage)
        return out

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        # 流中途出现过额度文案：这个号已经没有可用积分，上硬冷却，
        # 下一单绝不能再选中它（Go 参考 2026-09-22 实测的结论）。
        if self.quota_hit and self._uid:
            try:
                store.set_cooling(
                    self._uid, time.time() + C.QUOTA_COOLDOWN_SECONDS,
                    quota_cooling_reason('流中额度用完'))
            except (ValueError, FileNotFoundError, OSError):
                pass
        try:
            await self._response.aclose()
        except Exception:  # noqa: BLE001
            pass


def _merge_tool_call(merged: dict, delta: dict) -> None:
    if delta.get('id'):
        merged['id'] = delta['id']
    if delta.get('type'):
        merged['type'] = delta['type']
    function = delta.get('function')
    if not isinstance(function, dict):
        return
    target = merged.get('function')
    if not isinstance(target, dict):
        target = {}
        merged['function'] = target
    if function.get('name'):
        target['name'] = function['name']
    if isinstance(function.get('arguments'), str):
        target['arguments'] = str(target.get('arguments') or '') \
            + function['arguments']


def _shape_of(model_id: str) -> str:
    if not model_id:
        return ''
    return _shape_cache.get(model_id, '')


def _remember_shape(model_id: str, step: str) -> None:
    if model_id:
        _shape_cache[model_id] = step


async def _send_once(client: httpx.AsyncClient, url: str, headers: dict,
                     body_bytes: bytes) -> httpx.Response:
    request = client.build_request('POST', url, headers=headers,
                                   content=body_bytes)
    return await client.send(request, stream=True)


async def _read_error_body(response: httpx.Response) -> str:
    try:
        raw = await response.aread()
        return raw.decode('utf-8', 'replace')[:1 << 20]
    finally:
        await response.aclose()


async def open_chat(auth: object, payload: dict, *, proxy: str | None = None,
                    idle_timeout: float = C.STREAM_TIMEOUT) -> _LobsterStream:
    """发 chat 请求，处理思考档位阶梯与流头判错，返回已就绪的流。

    阶梯走完仍失败时抛 `PlatformError`；HTTP 200 + 流头错误按
    `classify` 映射（40301 → 403 换号、额度 → 402 硬冷却、会话失效 → 401）。
    """
    access = _access_of(auth)
    if not access:
        raise PlatformError('LobsterAI 账号缺少 accessToken', status=401,
                            code='login_expired')
    model_id = str(payload.get('model') or '').strip() or C.DEFAULT_MODEL
    info = catalog.model_info(model_id)
    url = C.SERVER_BASE + C.CHAT_PATH

    # 请求形态阶梯：已知形态命中优先，其余按 default → high → none 补位。
    known = _shape_of(model_id)
    if catalog.is_kimi_k3(model_id):
        steps = [('default', build_body(payload, info, step='default'))]
    else:
        ordered = [known] if known in C.THINK_STEPS else []
        ordered += [s for s in C.THINK_STEPS if s not in ordered]
        steps = [(s, build_body(payload, info, step=s)) for s in ordered]

    last_error: PlatformError | None = None
    last_status = 0
    last_text = ''
    try:
        async with config.http_client(
                httpx.Timeout(idle_timeout, connect=10),
                proxy=gw.selected_proxy(proxy), lane='lobsterai') as client:
            for step, body in steps:
                headers = _chat_headers(access, auth, body)
                response = await _send_once(
                    client, url, headers,
                    json.dumps(body, ensure_ascii=False).encode('utf-8'))
                if response.status_code >= 400:
                    text = await _read_error_body(response)
                    if _needs_thinking_retry(text):
                        last_status, last_text = response.status_code, text
                        last_error = _raise_http(
                            response.status_code, text,
                            f'LobsterAI 上游 HTTP {response.status_code}')
                        continue
                    raise _raise_http(response.status_code, text,
                                      f'LobsterAI 上游 HTTP {response.status_code}')

                stream = _LobsterStream(response, model_id,
                                        uid=str((auth or {}).get('uid') or ''))
                await stream.prime()
                head = stream.head()
                head_error = stream.head_error()
                if head_error is not None:
                    await stream.aclose()
                    if _needs_thinking_retry(head):
                        last_status, last_text = 200, head
                        last_error = PlatformError(
                            _error_message(head_error, '思考档位不被接受'),
                            status=502, code='upstream_error',
                            payload=head_error)
                        continue
                    # 流头错误：不是形态问题（例如 40301 无权限 / 额度）→ 判错交出去
                    message = _error_message(
                        head_error, 'LobsterAI 流首报错')
                    if _is_quota_text(message):
                        raise PlatformError(message, status=402,
                                            code='credits_exhausted',
                                            payload=head_error)
                    code = str(head_error.get('code') or '') if isinstance(
                        head_error, dict) else ''
                    if code in ('40100', '40101') or _needs_retry_marker(
                            head, _SESSION_DEAD_MARKERS):
                        raise PlatformError(message, status=401,
                                            code='login_expired',
                                            payload=head_error)
                    if _needs_retry_marker(head, _BANNED_MARKERS):
                        raise PlatformError(message, status=403,
                                            code='account_banned',
                                            payload=head_error)
                    if _needs_retry_marker(head, _ACCESS_MARKERS):
                        raise PlatformError(message, status=403,
                                            code='no_permission',
                                            payload=head_error)
                    status = error_status(head_error)
                    raise PlatformError(
                        message,
                        status=status if status >= 400 else 502,
                        code='upstream_error', payload=head_error)

                if step != 'default':
                    _remember_shape(model_id, step)
                return stream
    except httpx.HTTPError as exc:
        raise gw.network_error('LobsterAI 对话', exc) from exc

    if last_error is not None:
        # 阶梯走完仍失败：40301 / 无权限类按权限错换号（403），不当成 502
        # 让整次调用失败；其它形态问题保留最后一次错误。
        if last_text and _needs_retry_marker(last_text, _ACCESS_MARKERS) \
                and not _is_quota_text(last_text):
            raise PlatformError(last_error.message, status=403,
                                code='no_permission',
                                payload=last_text[:2000])
        raise last_error
    raise PlatformError('LobsterAI 对话失败', status=502,
                        code='upstream_error')


def _needs_retry_marker(text: str, markers: list[str]) -> bool:
    return any(marker in str(text or '') for marker in markers)


async def chat(auth: object, payload: dict, *, proxy: str | None = None,
               timeout: float = C.STREAM_TIMEOUT) -> dict:
    """非流式出口：强制 stream=true 后把整条流聚合回 OpenAI 响应。"""
    stream = await open_chat(auth, payload, proxy=proxy, idle_timeout=timeout)
    try:
        return await stream.aggregate()
    finally:
        await stream.aclose()


# ── 模型目录 ────────────────────────────────────────────────
async def fetch_models(auth: object, *, proxy: str | None = None,
                       timeout: float = C.MODELS_TIMEOUT) -> list[dict]:
    access = _access_of(auth)
    if not access:
        raise PlatformError('LobsterAI 账号缺少 accessToken', status=401,
                            code='login_expired')
    url = f'{C.SERVER_BASE}{C.MODELS_PATH}?keyfrom={quote(C.KEYFROM, safe="")}'
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=gw.selected_proxy(proxy), lane='lobsterai') as client:
            response = await client.get(url, headers=_bearer_headers(access))
    except httpx.HTTPError as exc:
        raise gw.network_error('LobsterAI 模型目录', exc) from exc
    text = response.text
    payload = gw.json_or_none(response)
    if response.status_code >= 400:
        raise _raise_http(response.status_code, text,
                          f'LobsterAI 目录 HTTP {response.status_code}')
    rows = catalog.from_catalog(payload)
    if rows:
        catalog.remember_models(rows)
    return rows


def _bearer_headers(access: str) -> dict[str, str]:
    return {
        'Authorization': f'Bearer {access}',
        'Accept': 'application/json',
        'User-Agent': C.CLIENT_UA,
    }


async def verify_access(access: str, *, proxy: str | None = None,
                        timeout: float = C.MODELS_TIMEOUT) -> bool:
    try:
        await fetch_models({'key': access}, proxy=proxy, timeout=timeout)
    except PlatformError:
        return False
    return True


# ── 令牌 ────────────────────────────────────────────────────
def _auth_body(extra: dict) -> dict:
    return {
        **extra,
        'keyfrom': C.KEYFROM,
        'firstKeyfrom': C.KEYFROM,
        'latestKeyfrom': C.KEYFROM,
        'version': C.CLIENT_VERSION,
    }


def _find_enterprise(payload: object, depth: int = 0) -> dict | None:
    """递归找企业上下文（enterpriseContext / accountContext / ...）。"""
    if not isinstance(payload, dict) or depth > 4:
        return None
    enterprise_id = _pick(payload, 'enterpriseId', 'enterprise_id',
                          'tenantId', 'tenant_id')
    mode = str(payload.get('accountMode') or '').lower()
    if enterprise_id and (mode == 'enterprise'
                          or isinstance(payload.get('enterpriseName'), str)
                          or isinstance(payload.get('role'), str)):
        return {
            'enterprise_id': enterprise_id,
            'account_mode': 'enterprise',
            'enterprise_name': _pick(payload, 'enterpriseName'),
        }
    for key in ('enterpriseContext', 'accountContext',
                'organizationContext', 'context', 'user', 'data'):
        found = _find_enterprise(payload.get(key), depth + 1)
        if found:
            return found
    return None


def _user_claims(access: str) -> dict:
    parts = str(access or '').split('.')
    if len(parts) != 3:
        return {}
    try:
        raw = parts[1]
        import base64
        decoded = base64.urlsafe_b64decode(
            raw + '=' * (-len(raw) % 4))
        claims = json.loads(decoded.decode('utf-8'))
    except (ValueError, TypeError, UnicodeDecodeError):
        return {}
    return claims if isinstance(claims, dict) else {}


async def _post_json(url: str, body: dict, *, proxy: str | None,
                     timeout: float, label: str) -> dict:
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=gw.selected_proxy(proxy), lane='lobsterai') as client:
            response = await client.post(
                url, headers=_auth_headers(), content=json.dumps(
                    body, ensure_ascii=False).encode('utf-8'))
    except httpx.HTTPError as exc:
        raise gw.network_error(label, exc) from exc
    text = response.text
    payload = gw.json_or_none(response)
    if response.status_code >= 400:
        raise _raise_http(response.status_code, text, f'{label} HTTP '
                          f'{response.status_code}')
    if not isinstance(payload, dict):
        raise PlatformError(f'{label} 响应形状异常', status=502,
                            code='bad_upstream', payload=payload)
    code = payload.get('code')
    if code not in (0, '0'):
        message = _pick(payload, 'message', 'msg') or f'{label}业务错误 {code}'
        if str(code) in ('40100', '40101') or response.status_code == 401:
            raise PlatformError(message, status=401, code='login_expired',
                                payload=payload)
        raise PlatformError(message, status=502, code='upstream_error',
                            payload=payload)
    data = payload.get('data')
    if not isinstance(data, dict):
        raise PlatformError(f'{label} 响应缺少 data', status=502,
                            code='bad_upstream', payload=payload)
    return data


def _auth_headers() -> dict[str, str]:
    return {
        'Content-Type': 'application/json',
        'Accept': 'application/json',
        'User-Agent': C.CLIENT_UA,
    }


def _account_of(exchange: dict) -> dict:
    """exchange 响应 → 账号字段（uid / 名字 / 企业上下文 / 有效期）。"""
    user = exchange.get('user') if isinstance(exchange.get('user'), dict) else {}
    access = str(exchange.get('access') or '')
    claims = _user_claims(access)
    uid = _pick(user, 'yid', 'userId', 'id') \
        or _pick(claims, 'yid', 'user_id', 'sub', 'id')
    enterprise = exchange.get('enterprise')
    if not isinstance(enterprise, dict):
        enterprise = _find_enterprise(exchange)
    return {
        'uid': uid,
        'user_id': uid,
        'email': _pick(user, 'email') or _pick(claims, 'email'),
        'nickname': _pick(user, 'nickname', 'name') or _pick(
            claims, 'nickname', 'name'),
        'name': _pick(user, 'nickname', 'name') or _pick(
            claims, 'nickname', 'name'),
        'enterprise_id': str((enterprise or {}).get('enterprise_id') or ''),
        'account_mode': str((enterprise or {}).get('account_mode') or ''),
        'enterprise_name': str((enterprise or {}).get('enterprise_name') or ''),
        'expires_at': store.jwt_exp(access),
    }


async def exchange_code(code: str, *, proxy: str | None = None,
                        timeout: float = C.LOGIN_TIMEOUT) -> dict:
    """登录回调的授权码 → accessToken / refreshToken / user。"""
    code = str(code or '').strip()
    if not code:
        raise PlatformError('登录回调缺少授权码', status=400,
                            code='callback_invalid')
    data = await _post_json(C.SERVER_BASE + C.EXCHANGE_PATH,
                            _auth_body({'authCode': code}),
                            proxy=proxy, timeout=timeout,
                            label='LobsterAI 登录兑换')
    access = _pick(data, 'accessToken', 'access_token')
    refresh = _pick(data, 'refreshToken', 'refresh_token')
    if not access or not refresh:
        raise PlatformError('LobsterAI 登录响应缺少 accessToken / refreshToken',
                            status=502, code='bad_upstream', payload=data)
    return {
        'access': access,
        'refresh': refresh,
        'user': data.get('user') if isinstance(data.get('user'), dict) else {},
        'quota': data.get('quota') if isinstance(data.get('quota'), dict) else {},
        'enterprise': _find_enterprise(data),
    }


async def refresh_tokens(refresh: str, *, proxy: str | None = None,
                         timeout: float = C.LOGIN_TIMEOUT) -> dict:
    """refreshToken → 新的 accessToken / refreshToken（refresh 缺省沿用旧值）。"""
    refresh = str(refresh or '').strip()
    if not refresh:
        raise PlatformError('LobsterAI 账号没有 refresh token，请重新登录',
                            status=401, code='login_expired')
    data = await _post_json(C.SERVER_BASE + C.REFRESH_PATH,
                            _auth_body({'refreshToken': refresh}),
                            proxy=proxy, timeout=timeout,
                            label='LobsterAI Token 续期')
    access = _pick(data, 'accessToken', 'access_token')
    if not access:
        raise PlatformError('LobsterAI 续期响应缺少 accessToken', status=502,
                            code='bad_upstream', payload=data)
    next_refresh = _pick(data, 'refreshToken', 'refresh_token') or refresh
    return {'access': access, 'refresh': next_refresh}


def _sync_post(url: str, body: dict, *, proxy: str | None,
               timeout: float, label: str) -> dict:
    selected = gw.selected_proxy(proxy)
    kwargs: dict[str, Any] = {'timeout': timeout, 'trust_env': False}
    if selected:
        kwargs['proxy'] = selected
    try:
        with httpx.Client(**kwargs) as client:
            response = client.post(
                url, headers=_auth_headers(),
                content=json.dumps(body, ensure_ascii=False).encode('utf-8'))
    except httpx.HTTPError as exc:
        raise gw.network_error(label, exc) from exc
    text = response.text
    payload = gw.json_or_none(response)
    if response.status_code >= 400:
        raise _raise_http(response.status_code, text,
                          f'{label} HTTP {response.status_code}')
    if not isinstance(payload, dict):
        raise PlatformError(f'{label} 响应形状异常', status=502,
                            code='bad_upstream', payload=payload)
    code = payload.get('code')
    if code not in (0, '0'):
        message = _pick(payload, 'message', 'msg') or f'{label}业务错误 {code}'
        if str(code) in ('40100', '40101') or response.status_code == 401:
            raise PlatformError(message, status=401, code='login_expired',
                                payload=payload)
        raise PlatformError(message, status=502, code='upstream_error',
                            payload=payload)
    data = payload.get('data')
    if not isinstance(data, dict):
        raise PlatformError(f'{label} 响应缺少 data', status=502,
                            code='bad_upstream', payload=payload)
    return data


def exchange_code_sync(code: str, *, proxy: str | None = None,
                       timeout: float = C.LOGIN_TIMEOUT) -> dict:
    code = str(code or '').strip()
    if not code:
        raise PlatformError('登录回调缺少授权码', status=400,
                            code='callback_invalid')
    data = _sync_post(C.SERVER_BASE + C.EXCHANGE_PATH,
                      _auth_body({'authCode': code}),
                      proxy=proxy, timeout=timeout, label='LobsterAI 登录兑换')
    access = _pick(data, 'accessToken', 'access_token')
    refresh = _pick(data, 'refreshToken', 'refresh_token')
    if not access or not refresh:
        raise PlatformError('LobsterAI 登录响应缺少 accessToken / refreshToken',
                            status=502, code='bad_upstream', payload=data)
    return {
        'access': access,
        'refresh': refresh,
        'user': data.get('user') if isinstance(data.get('user'), dict) else {},
        'quota': data.get('quota') if isinstance(data.get('quota'), dict) else {},
        'enterprise': _find_enterprise(data),
    }


def refresh_tokens_sync(refresh: str, *, proxy: str | None = None,
                        timeout: float = C.LOGIN_TIMEOUT) -> dict:
    refresh = str(refresh or '').strip()
    if not refresh:
        raise PlatformError('LobsterAI 账号没有 refresh token，请重新登录',
                            status=401, code='login_expired')
    data = _sync_post(C.SERVER_BASE + C.REFRESH_PATH,
                      _auth_body({'refreshToken': refresh}),
                      proxy=proxy, timeout=timeout, label='LobsterAI Token 续期')
    access = _pick(data, 'accessToken', 'access_token')
    if not access:
        raise PlatformError('LobsterAI 续期响应缺少 accessToken', status=502,
                            code='bad_upstream', payload=data)
    next_refresh = _pick(data, 'refreshToken', 'refresh_token') or refresh
    return {'access': access, 'refresh': next_refresh}


# ── 积分 / 额度 ─────────────────────────────────────────────
async def _get_json(url: str, access: str, *, proxy: str | None,
                    timeout: float, label: str) -> object:
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=gw.selected_proxy(proxy), lane='lobsterai') as client:
            response = await client.get(url, headers=_bearer_headers(access))
    except httpx.HTTPError as exc:
        raise gw.network_error(label, exc) from exc
    text = response.text
    payload = gw.json_or_none(response)
    if response.status_code >= 400:
        raise _raise_http(response.status_code, text,
                          f'{label} HTTP {response.status_code}')
    return payload


async def quota(auth: object, *, proxy: str | None = None,
                timeout: float = C.MODELS_TIMEOUT) -> dict:
    """`/api/user/quota`：套餐额度（不含活动积分）。"""
    access = _access_of(auth)
    if not access:
        raise PlatformError('LobsterAI 账号缺少 accessToken', status=401,
                            code='login_expired')
    payload = await _get_json(C.SERVER_BASE + C.QUOTA_PATH, access,
                              proxy=proxy, timeout=timeout,
                              label='LobsterAI 额度')
    if not isinstance(payload, dict) or payload.get('code') not in (0, '0'):
        raise PlatformError('LobsterAI 额度响应异常', status=502,
                            code='bad_upstream', payload=payload)
    data = payload.get('data')
    return data if isinstance(data, dict) else {}


async def profile_summary(auth: object, *, proxy: str | None = None,
                          timeout: float = C.MODELS_TIMEOUT) -> dict:
    """`/api/user/profile-summary`：余额（含活动积分，权威判据）。"""
    access = _access_of(auth)
    if not access:
        raise PlatformError('LobsterAI 账号缺少 accessToken', status=401,
                            code='login_expired')
    payload = await _get_json(C.SERVER_BASE + C.PROFILE_PATH, access,
                              proxy=proxy, timeout=timeout,
                              label='LobsterAI 余额')
    if not isinstance(payload, dict) or payload.get('code') not in (0, '0'):
        raise PlatformError('LobsterAI 余额响应异常', status=502,
                            code='bad_upstream', payload=payload)
    data = payload.get('data')
    return data if isinstance(data, dict) else {}


async def invitation_progress(auth: object, *, proxy: str | None = None,
                              timeout: float = C.MODELS_TIMEOUT) -> dict:
    """`/api/invitation/progress`：邀请进度（面板账号池展示用）。"""
    access = _access_of(auth)
    if not access:
        raise PlatformError('LobsterAI 账号缺少 accessToken', status=401,
                            code='login_expired')
    payload = await _get_json(C.SERVER_BASE + C.INVITATION_PATH, access,
                              proxy=proxy, timeout=timeout,
                              label='LobsterAI 邀请进度')
    if not isinstance(payload, dict) or payload.get('code') not in (0, '0'):
        raise PlatformError('LobsterAI 邀请进度响应异常', status=502,
                            code='bad_upstream', payload=payload)
    data = payload.get('data')
    return data if isinstance(data, dict) else {}


# ── 每日签到 ────────────────────────────────────────────────
def _activity_url(path: str, params: dict[str, object]) -> str:
    parts = [f'keyfrom={quote(C.KEYFROM, safe="")}']
    for key, value in params.items():
        if value in (None, ''):
            continue
        parts.append(f'{quote(str(key), safe="")}={quote(str(value), safe="")}')
    return f'{C.SERVER_BASE}{path}?' + '&'.join(parts)


async def _activity_get(access: str, url: str, *, proxy: str | None,
                        timeout: float) -> dict:
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=gw.selected_proxy(proxy), lane='lobsterai') as client:
            response = await client.get(url, headers=_bearer_headers(access))
    except httpx.HTTPError as exc:
        raise gw.network_error('LobsterAI 签到', exc) from exc
    text = response.text
    payload = gw.json_or_none(response)
    kept = str(response.headers.get('x-magpie-sign-in') or '').strip().lower() \
        == 'kept'
    if not kept and response.status_code in (401, 403):
        raise PlatformError(
            error_message_of(text, 'LobsterAI 登录已过期，请重新登录'),
            status=401, code='login_expired', payload=payload)
    if kept and response.status_code in (401, 403):
        # `X-Magpie-Sign-In: kept` = 活动侧保留了签到会话，这个 401/403 不是
        # 登录失效。正文是业务体：code 0 时照常取 data，否则当作「今天没有
        # 可领取的活动」，不把用户踢下线。
        if isinstance(payload, dict) and payload.get('code') in (0, '0'):
            data = payload.get('data')
            return data if isinstance(data, dict) else {}
        return {}
    if response.status_code >= 400:
        raise _raise_http(response.status_code, text,
                          f'LobsterAI 签到 HTTP {response.status_code}')
    if not isinstance(payload, dict) or payload.get('code') not in (0, '0'):
        raise PlatformError('LobsterAI 签到响应异常', status=502,
                            code='bad_upstream', payload=payload)
    data = payload.get('data')
    return data if isinstance(data, dict) else {}


async def _activity_post(access: str, url: str, body: dict, *,
                         proxy: str | None, timeout: float) -> dict:
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=gw.selected_proxy(proxy), lane='lobsterai') as client:
            response = await client.post(
                url, headers={**_bearer_headers(access),
                              'Content-Type': 'application/json'},
                content=json.dumps(body, ensure_ascii=False).encode('utf-8'))
    except httpx.HTTPError as exc:
        raise gw.network_error('LobsterAI 签到', exc) from exc
    text = response.text
    payload = gw.json_or_none(response)
    kept = str(response.headers.get('x-magpie-sign-in') or '').strip().lower() \
        == 'kept'
    if not kept and response.status_code in (401, 403):
        raise PlatformError(
            error_message_of(text, 'LobsterAI 登录已过期，请重新登录'),
            status=401, code='login_expired', payload=payload)
    # `X-Magpie-Sign-In: kept` 时 401/403 不是登录失效：活动侧保留了签到会话，
    # 正文可能是业务码。按业务码往下分级，别把用户踢下线。
    if kept and response.status_code in (401, 403) \
            and not isinstance(payload, dict):
        return {'_code': 0, '_message': '', '_data': {}}
    # 业务错误（51101 / 51102 / 51104 / 51106 …）可能挂在 HTTP 200，也可能
    # 跟着 HTTP 400 一起回；先按业务码交给调用方分级，不把 51104 当成故障。
    code: int | None = None
    if isinstance(payload, dict) and payload.get('code') not in (None, 0, '0'):
        try:
            code = int(str(payload.get('code') or 0))
        except (TypeError, ValueError):
            code = None
        if code is not None:
            if code in (401, 40100, 40101):
                raise PlatformError(
                    _pick(payload, 'message', 'msg')
                    or 'LobsterAI 登录已过期，请重新登录',
                    status=401, code='login_expired', payload=payload)
            return {'_code': code,
                    '_message': _pick(payload, 'message', 'msg') or '签到失败',
                    '_data': payload.get('data') if isinstance(
                        payload.get('data'), dict) else {}}
    if response.status_code >= 400 and not kept:
        raise _raise_http(response.status_code, text,
                          f'LobsterAI 签到 HTTP {response.status_code}')
    if not isinstance(payload, dict):
        raise PlatformError('LobsterAI 签到响应异常', status=502,
                            code='bad_upstream', payload=payload)
    code = payload.get('code')
    if code not in (0, '0'):
        return {'_code': int(str(code) or 0),
                '_message': _pick(payload, 'message', 'msg') or '签到失败',
                '_data': payload.get('data') if isinstance(
                    payload.get('data'), dict) else {}}
    data = payload.get('data')
    return data if isinstance(data, dict) else {}


def _new_uuid() -> str:
    import uuid  # noqa: PLC0415 —— 只在签到用一次
    return str(uuid.uuid4())


def _next_midnight_iso(now: float | None = None) -> str:
    """活动时区（Asia/Shanghai）次日 0 点，RFC 3339（UTC `Z` 形式）。"""
    current = time.time() if now is None else float(now)
    # Asia/Shanghai 固定 UTC+8、无夏令时：先转到当地 epoch，取下一个
    # 自然日 0 点，再换回 UTC 格式化。
    local = current + 8 * 3600
    next_local = (int(local // 86400) + 1) * 86400
    utc = next_local - 8 * 3600
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(utc))


async def daily_checkin(auth: object, *, proxy: str | None = None,
                        timeout: float = C.MODELS_TIMEOUT) -> dict:
    """领今天的每日积分礼（幂等）。返回：
    `{ok, already, credits, activity_code, until, message}`。
    """
    access = _access_of(auth)
    if not access:
        raise PlatformError('LobsterAI 账号缺少 accessToken', status=401,
                            code='login_expired')
    out: dict[str, Any] = {'ok': False, 'already': False, 'credits': 0,
                           'activity_code': '', 'until': '', 'message': ''}

    # ① 活动位（slot/context 可匿名访问，领取必须带 token）。
    slot = await _activity_get(access, _activity_url(
        '/api/client-activities/slot',
        {'placement': 'desktop_sidebar',
         'clientVersion': C.CLIENT_VERSION,
         'containerApiVersion': 2,
         'platform': 'win32'}), proxy=proxy, timeout=timeout)
    activity = slot.get('activity') if isinstance(slot.get('activity'), dict) \
        else None
    if str(slot.get('slotState') or '') != 'available' or not activity:
        out['message'] = '今天没有可领取的签到活动'
        return out
    activity_code = _pick(activity, 'activityCode')
    if not activity_code:
        out['message'] = '签到活动缺少 activityCode'
        return out
    if activity.get('activityType') not in (None, '', 'daily_check_in'):
        out['message'] = '当前活动不是每日签到'
        return out
    revision = int(activity.get('configRevision') or 0)
    out['activity_code'] = activity_code

    # ② 上下文：今天领没领。
    context = await _activity_get(access, _activity_url(
        f'/api/client-activities/{quote(activity_code, safe="")}/context',
        {'configRevision': revision}), proxy=proxy, timeout=timeout)
    state = context.get('state') if isinstance(context.get('state'), dict) else {}
    context_revision = int(context.get('configRevision') or revision)
    out['until'] = _next_midnight_iso()
    if str(context.get('lifecycleState') or '') not in ('', 'active') \
            and context.get('lifecycleState') is not None:
        out['message'] = '签到活动不在进行中'
        return out
    if context.get('loginRequired') is True \
            and context.get('authenticated') is False:
        raise PlatformError('LobsterAI 登录已过期，请重新登录', status=401,
                            code='login_expired')
    if state.get('claimedToday') is True or state.get('completed') is True:
        out['already'] = True
        out['ok'] = True
        out['credits'] = int(state.get('claimedCredits')
                             or state.get('rewardCredits') or 0)
        out['message'] = '今天已经签到过了'
        return out

    # ③ 领取。
    result = await _activity_post(access, _activity_url(
        f'/api/client-activities/{quote(activity_code, safe="")}/actions/check_in',
        {}), {'configRevision': context_revision,
              'idempotencyKey': _new_uuid(),
              'payload': {}}, proxy=proxy, timeout=timeout)
    code = int(result.get('_code') or 0)
    if code:
        if code == 51101:
            out['message'] = '签到活动当前不可用'
            return out
        if code == 51102:
            raise PlatformError('LobsterAI 登录已过期，请重新登录', status=401,
                                code='login_expired')
        if code == 51104:
            out['already'] = True
            out['ok'] = True
            out['credits'] = int(state.get('claimedCredits')
                                 or state.get('rewardCredits') or 0)
            out['message'] = '今天已经签到过了'
            return out
        if code == 51106:
            # 配置版本过期：重读 context 再提交一次。
            context = await _activity_get(access, _activity_url(
                f'/api/client-activities/{quote(activity_code, safe="")}/context',
                {'configRevision': revision}), proxy=proxy, timeout=timeout)
            state = context.get('state') if isinstance(
                context.get('state'), dict) else {}
            if state.get('claimedToday') is True \
                    or state.get('completed') is True:
                out['already'] = True
                out['ok'] = True
                out['message'] = '今天已经签到过了'
                return out
            new_rev = int((context.get('configRevision') or revision) or 0)
            result = await _activity_post(access, _activity_url(
                f'/api/client-activities/{quote(activity_code, safe="")}/actions/check_in',
                {}), {'configRevision': new_rev,
                      'idempotencyKey': _new_uuid(),
                      'payload': {}}, proxy=proxy, timeout=timeout)
            code = int(result.get('_code') or 0)
            if code == 51104:
                out['already'] = True
                out['ok'] = True
                out['credits'] = int(state.get('claimedCredits')
                                     or state.get('rewardCredits') or 0)
                out['message'] = '今天已经签到过了'
                return out
            if code == 51102:
                raise PlatformError('LobsterAI 登录已过期，请重新登录',
                                    status=401, code='login_expired')
            if code:
                out['message'] = result.get('_message') or '签到失败'
                return out
        else:
            out['message'] = result.get('_message') or '签到失败'
            return out

    granted = int(result.get('result', {}).get('creditsGranted')
                  or 0) if isinstance(result.get('result'), dict) else 0
    out['ok'] = True
    out['credits'] = granted
    out['message'] = f'已签到 +{granted}' if granted else '已签到'
    return out
