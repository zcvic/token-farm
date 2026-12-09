"""Runable 请求压平 / SSE 事件 → OpenAI chunk。

Runable 的对话端点只收**一条文本**，不是 `messages` 数组；返回的也是自定义
事件流。本模块负责三件事：

  1. **压平**：把多轮消息拼成 `[system]…[user]…[assistant]…`，并处理上游约
     7800 字符的硬上限（保留头部 400 字 + 最新尾部，中间插截断标记）；
  2. **工具模拟**：Runable 没有原生 function calling。带 `tools` 时把工具清单
     写进提示词，约定模型输出一段 JSON；收尾时解析成 OpenAI `tool_calls`；
  3. **翻译**：`text-delta` / `reasoning-delta` → `chat.completion.chunk`，
     流式与非流式共用同一套状态机。

## 工具调用的流式取舍

参考实现一边把正文 delta 原样发给客户端，一边在结尾解析工具调用——如果模型
真的输出了工具 JSON，客户端会先看到那段 JSON 正文、再收到 `tool_calls`。
本实现改成：**带 tools 时缓冲正文**，收尾解析；命中工具调用就只发
`tool_calls`，没命中再一次性发正文。代价是这类请求没有逐字流式，换来客户端
不会把工具 JSON 当正文执行一遍。
"""
from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any, Iterable

from ..base import PlatformError
from . import constants as C

# Runable 没有原生 function calling；靠这段提示词让模型按固定形状输出。
TOOL_INSTRUCTION = """[system]
You have tools available. If the user's request requires using a tool, respond with ONLY a single JSON object (no markdown fences, no extra text, no commentary) of the exact shape:
{"tool_calls":[{"id":"call_<random>","type":"function","function":{"name":"<tool>","arguments":"<JSON string of arguments>"}}]}
The arguments field MUST be a JSON-encoded string. Choose the right tool, fill in real argument values, and you may emit several calls at once. If no tool is needed, answer normally with plain text.
Available tools:
{tools}"""

_CODE_FENCE = re.compile(r'```(?:json)?\s*([\s\S]*?)```')


# ── 消息压平 ────────────────────────────────────────────────
def text_content(content: object) -> str:
    """OpenAI 的 `content` → 纯文本（非文本 part 直接丢弃）。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if (isinstance(item, dict) and item.get('type') == 'text'
                    and isinstance(item.get('text'), str)):
                parts.append(item['text'])
        return '\n'.join(parts)
    return ''


def _tool_name(tool: object) -> str:
    if not isinstance(tool, dict):
        return ''
    fn = tool.get('function')
    if isinstance(fn, dict):
        return str(fn.get('name') or '').strip()
    return str(tool.get('name') or '').strip()


def tool_brief(tools: object) -> str:
    """把 OpenAI `tools` 清单压成一段紧凑文本（喂给提示词）。"""
    rows: list[str] = []
    for tool in tools if isinstance(tools, list) else []:
        if not isinstance(tool, dict):
            continue
        fn = tool.get('function') if isinstance(tool.get('function'), dict) \
            else tool
        name = str(fn.get('name') or '').strip()
        if not name:
            continue
        desc = str(fn.get('description') or '').strip()
        params = fn.get('parameters')
        try:
            params_text = json.dumps(params or {}, ensure_ascii=False)
        except (TypeError, ValueError):
            params_text = '{}'
        rows.append(f'- {name}: {desc}  params: {params_text}')
    return '\n'.join(rows) if rows else '(none)'


def flatten_messages(messages: object) -> str:
    """把 `messages` 拼成 Runable 认识的一段文本。

    单条 user 消息走快路径（与参考实现一致，不额外加 `[user]` 前缀）。
    """
    if not isinstance(messages, list) or not messages:
        raise ValueError('messages 必须是非空数组')
    if len(messages) == 1 and isinstance(messages[0], dict) \
            and messages[0].get('role') == 'user':
        text = text_content(messages[0].get('content'))
        if text.strip():
            return text

    rows: list[str] = []
    for message in messages:
        if not isinstance(message, dict):
            raise ValueError('message 必须是对象')
        role = str(message.get('role') or 'user')
        text = text_content(message.get('content'))
        if role == 'tool':
            call_id = str(message.get('tool_call_id') or '?')
            rows.append(f'[tool result for call {call_id}]\n{text}')
        elif role == 'assistant' and message.get('tool_calls'):
            calls: list[str] = []
            for call in message.get('tool_calls') or []:
                if not isinstance(call, dict):
                    continue
                fn = call.get('function') if isinstance(call.get('function'), dict) \
                    else {}
                calls.append(f"{fn.get('name') or ''}({fn.get('arguments') or ''})")
            body = f'{text} ' if text else ''
            rows.append(f'[assistant]\n{body}[model called tools: {"; ".join(calls)}]')
        else:
            if text.strip():
                rows.append(f'[{role}]\n{text}')
    if not rows:
        raise ValueError('没有可发送的文本内容')
    return '\n\n'.join(rows)


def build_prompt(messages: object, tools: object = None) -> str:
    """压平 + 工具说明 + 截断，返回最终发给 Runable 的文本。"""
    content = flatten_messages(messages)
    instruction = ''
    if tools:
        instruction = TOOL_INSTRUCTION.replace('{tools}', tool_brief(tools)) + '\n\n'
        cap = int(C.MAX_PROMPT_CHARS * C.INSTRUCTION_CAP_RATIO)
        if len(instruction) > cap:
            instruction = (instruction[:cap]
                           + '\n…[tools truncated to fit Runable limit]\n\n')
    budget = max(200, C.MAX_PROMPT_CHARS - len(instruction))
    if len(content) > budget:
        marker = ('\n...[truncated 999999 chars from the middle to fit '
                  'Runable limit]...\n')
        usable = max(120, budget - len(marker))
        head = min(C.TRUNCATE_HEAD_CHARS, usable // 3)
        tail = max(60, usable - head)
        dropped = max(0, len(content) - head - tail)
        marker = (f'\n...[truncated {dropped} chars from the middle to fit '
                  f'Runable limit]...\n')
        content = content[:head] + marker + content[-tail:]
        if len(content) > budget:
            content = content[:budget]
    content = instruction + content
    if len(content) > C.MAX_PROMPT_CHARS:
        content = content[:C.MAX_PROMPT_CHARS]
    return content


def build_request(model: str, prompt: str) -> dict:
    """Runable 请求体。`prompt` 是已经压平 / 截断后的文本。"""
    return {
        'id': str(uuid.uuid4()),
        'trigger': 'submit-message',
        'modelId': model,
        'message': {
            'id': str(uuid.uuid4()),
            'role': 'user',
            'parts': [{'type': 'text', 'text': prompt}],
        },
    }


# ── 工具调用解析 ────────────────────────────────────────────
def parse_tool_calls(text: object) -> list[dict] | None:
    """从模型输出里解析模拟工具调用；不是工具 JSON 时返回 None。"""
    raw = str(text or '').strip()
    if not raw:
        return None
    fence = _CODE_FENCE.search(raw)
    if fence:
        raw = fence.group(1).strip()
    data: object = None
    try:
        data = json.loads(raw)
    except ValueError:
        start = raw.find('{')
        if start >= 0:
            try:
                data = json.loads(raw[start:])
            except ValueError:
                data = None
    if not isinstance(data, dict):
        return None
    calls = data.get('tool_calls')
    if not isinstance(calls, list) or not calls:
        return None
    out: list[dict] = []
    for call in calls:
        if not isinstance(call, dict):
            continue
        fn = call.get('function') if isinstance(call.get('function'), dict) \
            else {}
        name = str(fn.get('name') or '').strip()
        if not name:
            continue
        args = fn.get('arguments')
        if not isinstance(args, str):
            try:
                args = json.dumps(args if args is not None else {},
                                  ensure_ascii=False)
            except (TypeError, ValueError):
                args = '{}'
        call_id = str(call.get('id') or '').strip() \
            or f'call_{uuid.uuid4().hex[:8]}'
        out.append({'id': call_id, 'type': 'function',
                    'function': {'name': name, 'arguments': args}})
    return out or None


# ── 翻译器 ──────────────────────────────────────────────────
def _estimate_tokens(chars: int) -> int:
    if chars <= 0:
        return 0
    # 与豆包同一口径：截断而不是四舍五入。
    return int(chars / C.CHARS_PER_TOKEN)


def _event_error(event: dict) -> PlatformError:
    message = str(event.get('errorText') or event.get('error') or
                  event.get('message') or 'Runable 流内错误').strip()
    return PlatformError(f'Runable 对话失败：{message[:300]}', status=502,
                         code='upstream_error')


class StreamTranslator:
    """Runable 事件 → OpenAI chunk / Chat Completion。"""

    def __init__(self, model: str, *, prompt_chars: int = 0,
                 buffer_tools: bool = False) -> None:
        self.model = model
        self.id = f'chatcmpl-{uuid.uuid4().hex[:24]}'
        self.created = int(time.time())
        self.prompt_chars = max(0, int(prompt_chars or 0))
        self.buffer_tools = bool(buffer_tools)
        self._text: list[str] = []
        self._reasoning: list[str] = []
        self._role_sent = False
        self._finished = False
        self._tool_calls: list[dict] | None = None

    @property
    def text(self) -> str:
        return ''.join(self._text)

    @property
    def reasoning(self) -> str:
        return ''.join(self._reasoning)

    @property
    def has_content(self) -> bool:
        return bool(self._text or self._reasoning or self._tool_calls)

    def _chunk(self, delta: dict, finish: str | None = None,
               *, usage: dict | None = None) -> dict:
        out: dict[str, Any] = {
            'id': self.id,
            'object': 'chat.completion.chunk',
            'created': self.created,
            'model': self.model,
            'choices': [] if usage is not None else [{
                'index': 0,
                'delta': delta,
                'finish_reason': finish,
            }],
        }
        if usage is not None:
            out['usage'] = usage
        return out

    def start(self) -> list[dict]:
        if self._role_sent:
            return []
        self._role_sent = True
        return [self._chunk({'role': 'assistant', 'content': ''})]

    def feed(self, event: object) -> list[dict]:
        if not isinstance(event, dict):
            return []
        kind = str(event.get('type') or '').strip()
        if kind == 'error':
            raise _event_error(event)
        if kind in ('finish', 'abort'):
            self._finished = True
            return []
        if kind == 'reasoning-delta':
            delta = event.get('delta') or ''
            if not isinstance(delta, str) or not delta:
                return []
            self._reasoning.append(delta)
            return [self._chunk({'reasoning_content': delta})]
        if kind in ('text-delta', 'text_delta'):
            delta = event.get('delta')
            if not isinstance(delta, str) or not delta:
                delta = event.get('textDelta')
            if not isinstance(delta, str) or not delta:
                return []
            self._text.append(delta)
            if self.buffer_tools:
                return []
            return [self._chunk({'content': delta})]
        return []

    def usage_dict(self) -> dict:
        prompt = _estimate_tokens(self.prompt_chars)
        completion = _estimate_tokens(len(self.text) + len(self.reasoning))
        return {
            'prompt_tokens': prompt,
            'completion_tokens': completion,
            'total_tokens': prompt + completion,
        }

    def _finish_reason(self) -> str:
        return 'tool_calls' if self._tool_calls else 'stop'

    def finish(self) -> list[dict]:
        chunks: list[dict] = []
        if not self._role_sent:
            chunks.extend(self.start())
        if self.buffer_tools:
            calls = parse_tool_calls(self.text)
            if calls:
                self._tool_calls = calls
                chunks.append(self._chunk({
                    'tool_calls': [{'index': index, **call}
                                   for index, call in enumerate(calls)]}))
            elif self.text:
                chunks.append(self._chunk({'content': self.text}))
        if not self.has_content:
            raise PlatformError('Runable 没有返回内容', status=502,
                                code='empty_response')
        chunks.append(self._chunk({}, self._finish_reason()))
        chunks.append(self._chunk({}, usage=self.usage_dict()))
        return chunks

    def completion(self) -> dict:
        if self.buffer_tools:
            self._tool_calls = parse_tool_calls(self.text)
        if not self.has_content:
            raise PlatformError('Runable 没有返回内容', status=502,
                                code='empty_response')
        message: dict[str, Any] = {
            'role': 'assistant',
            'content': '' if self._tool_calls else self.text,
        }
        if self.reasoning:
            message['reasoning_content'] = self.reasoning
        if self._tool_calls:
            message['tool_calls'] = self._tool_calls
        return {
            'id': self.id,
            'object': 'chat.completion',
            'created': self.created,
            'model': self.model,
            'choices': [{
                'index': 0,
                'message': message,
                'finish_reason': self._finish_reason(),
            }],
            'usage': self.usage_dict(),
        }


def aggregate(events: Iterable[dict], model: str, *, prompt_chars: int = 0,
              buffer_tools: bool = False) -> dict:
    """非流式：把整条事件列表聚合成一份 Chat Completion。"""
    translator = StreamTranslator(model, prompt_chars=prompt_chars,
                                  buffer_tools=buffer_tools)
    for event in events:
        translator.feed(event)
    return translator.completion()
