"""豆包 `/chat/completion` 的请求体构造与 SSE → OpenAI 翻译。

两个方向都以**文本对话**为主，并兼容客户端 tools 的提示词模拟：

  · 请求：OpenAI `messages` → 豆包 `content_block[block_type=10000]`。豆包没有
    「多轮消息数组」这个概念，历史只能压成一段文本（参考实现的
    `flatten_history`）。图片本轮不支持；`tools` 不下发（豆包没有原生
    function calling），带 `tools` 时把工具清单写进提示词，约定模型输出
    `<doubao_tool_call>...</doubao_tool_call>`（兼容旧的 `tool_calls` JSON），
    流式拦截 / 收尾解析成 OpenAI `tool_calls`，由客户端执行。
  · 响应：豆包 SSE 事件 → OpenAI chunk / Chat Completion。正文同时取
    `CHUNK_DELTA.text` 与 `STREAM_CHUNK` 里 `block_type=10000` 的
    `text_block.text`（两种事件会在同一条流里交替出现，谁都不是完整的）；
    `block_type=10040` 是思考过程（标题级），
    `block_type=10019` 是文件 / 沙箱操作摘要（折叠成 reasoning）。

上游**不返回 usage**，参考实现按字符 ÷1.7 估算。这里沿用同一口径，并把这个
事实写进模块注释：统计页上的数字是估算值，不是上游账单。
"""
from __future__ import annotations

import hashlib
import json
import math
import random
import re
import socket
import time
import uuid
from typing import Any

from ..base import PlatformError
from . import constants as C

# 豆包客户端 block 类型
_BLOCK_TEXT = 10000
_BLOCK_THINKING = 10040
# 文件 / 沙箱操作块：纯文本 API 下本不该出现；一旦出现说明模型仍然尝试调用
# 豆包内置工具，这里把它折叠成 reasoning，至少让用户看见上游在做什么。
_BLOCK_FILE_OPERATION = 10019


# ── 小工具 ──────────────────────────────────────────────────
def _uuid() -> str:
    return str(uuid.uuid4())


def _random_digits(n: int = 16) -> str:
    return ''.join(str(random.SystemRandom().randrange(10)) for _ in range(n))


def _text_of(content: object) -> str:
    """OpenAI message.content → 纯文本（兼容字符串与 part 数组）。"""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ''
    parts: list[str] = []
    for part in content:
        if isinstance(part, str):
            parts.append(part)
        elif isinstance(part, dict):
            text = part.get('text')
            if isinstance(text, str):
                parts.append(text)
    return '\n'.join(p for p in parts if p)


def normalize_effort(raw: object, entry: object = None) -> str:
    """思考强度：只接受该模型支持的档位，其余用模型默认档。

    客户端传进来的有三种形状，都要认：

      · **数字**（`"6"`）：豆包的原生档位，合法就透传；
      · **中文显示名**（`"高"` / `"极高"`）：客户端菜单上的原文；
      · **OpenAI / Codex 的英文档位**（`low` / `medium` / `high` / `xhigh` /
        `max`）：按 `constants.EFFORT_ALIASES` 做语义近似，再受本模型档位校验。

    旧实现只认数字，其余一律回落到默认档——调用方传 `high` 等于没传，这与
    「上游确实有高低档」的事实不符。近似映射只决定**候选数字**，最终仍要过
    `reasoning_levels`：模型不支持就回落默认档，不会把非法档位发上去。

    档位**必须按模型校验**：GLM 只认 3 / 5 / 7，Qwen 4 只认 3 / 5 / 6，
    豆包 2.1 Lite 还多一个 8。传了不支持的档位时上游不会报参数错误，而是
    回一句正文「出了点问题，请稍后重试。」（实测 GLM 5.4 + effort=4），
    看起来像模型答错，其实请求根本没被执行。
    """
    text = str(raw or '').strip()
    info = entry if isinstance(entry, dict) else {}
    default = str(info.get('reasoning_effort')
                  or info.get('reasoning_default_effort')
                  or C.REASONING_EFFORT)
    levels = info.get('reasoning_levels')
    allowed = {str(level) for level in levels} if levels else None
    if text.isdigit():
        candidate = text
    else:
        mapped = C.EFFORT_ALIASES.get(text.lower())
        candidate = str(mapped) if mapped is not None else ''
    if not candidate:
        return default
    if allowed and candidate not in allowed:
        return default
    return candidate


def _clip_head_tail(text: str, max_chars: int) -> str:
    """超长单条历史只保留头尾，避免一条旧工具输出撑爆首轮请求体。"""
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    if max_chars < 80:
        return text[:max_chars] + '...'
    head = max_chars * 6 // 10
    tail = max_chars - head
    omitted = len(text) - head - tail
    if omitted <= 0:
        return text
    return (text[:head] + f'\n...[已省略 {omitted} 字符]...\n'
            + text[-tail:])


def _tool_calls_of(item: dict) -> list[dict]:
    """取出 OpenAI assistant 消息里的工具调用（兼容旧式 function_call）。"""
    calls: list[dict] = []
    raw_calls = item.get('tool_calls')
    for raw in raw_calls if isinstance(raw_calls, list) else []:
        if not isinstance(raw, dict):
            continue
        fn = raw.get('function') if isinstance(raw.get('function'), dict) else {}
        name = str(fn.get('name') or raw.get('name') or '').strip()
        if not name:
            continue
        arguments = fn.get('arguments', raw.get('arguments'))
        if not isinstance(arguments, str):
            try:
                arguments = json.dumps(
                    arguments if arguments is not None else {},
                    ensure_ascii=False)
            except (TypeError, ValueError):
                arguments = '{}'
        calls.append({
            'id': str(raw.get('id') or '').strip(),
            'type': 'function',
            'function': {'name': name, 'arguments': arguments},
        })
    legacy = item.get('function_call')
    if isinstance(legacy, dict) and not calls:
        name = str(legacy.get('name') or '').strip()
        if name:
            arguments = legacy.get('arguments')
            if not isinstance(arguments, str):
                try:
                    arguments = json.dumps(
                        arguments if arguments is not None else {},
                        ensure_ascii=False)
                except (TypeError, ValueError):
                    arguments = '{}'
            calls.append({
                'id': '',
                'type': 'function',
                'function': {'name': name, 'arguments': arguments},
            })
    return calls


def _format_tool_calls(calls: list[dict], max_chars: int) -> str:
    try:
        text = json.dumps({'tool_calls': calls}, ensure_ascii=False,
                          separators=(',', ':'))
    except (TypeError, ValueError):
        text = str(calls)
    return _clip_head_tail(text, max_chars)


def _history_line(item: dict, *, tool_cap: int, asst_cap: int,
                  user_cap: int) -> tuple[str, str]:
    """单条 OpenAI 消息 → (类型, 压平文本行)；类型为 system / turn / ''。"""
    role = str(item.get('role') or '').strip().lower()
    text = _text_of(item.get('content')).strip()
    calls = _tool_calls_of(item) if role == 'assistant' else []
    if role in ('tool', 'function'):
        name = str(item.get('name') or '').strip()
        call_id = str(item.get('tool_call_id') or '').strip()
        suffix = (f'({name})' if name else '') \
            + (f'[call_id={call_id}]' if call_id else '')
        prefix = '工具返回' + suffix + '：'
        return 'turn', prefix + _clip_head_tail(text, tool_cap) + '\n'
    if not text and not calls:
        return '', ''
    if role in ('system', 'developer'):
        return 'system', '系统指令：' + text + '\n'
    if role == 'assistant':
        parts: list[str] = []
        if text:
            parts.append(_clip_head_tail(text, asst_cap))
        if calls:
            parts.append('工具调用：'
                         + _format_tool_calls(calls, asst_cap))
        return 'turn', '助手：' + '\n'.join(parts) + '\n'
    label = '用户' if role in ('', 'user') else role
    return 'turn', label + '：' + _clip_head_tail(text, user_cap) + '\n'


def _history_caps(max_chars: int) -> tuple[int, int, int]:
    if max_chars <= 12000:
        return 1000, 1500, 2000
    return 2000, 3000, 4000


def _flatten_history(items: list[dict], last_index: int,
                     max_chars: int) -> str:
    """把最后一轮之前的历史压成一段文本，并按总预算折叠更早轮次。

    与参考实现 `flattenHistory` 同口径：system / developer 完整保留；单条
    user / assistant / tool 按角色做头尾摘要；总预算不足时优先保留最近轮次。
    assistant 的 `tool_calls` 也会压成协议 JSON，避免工具轮次在历史里丢上下文。
    """
    if last_index <= 0:
        return ''
    if max_chars <= 0:
        max_chars = C.MAX_HISTORY_CHARS
    tool_cap, asst_cap, user_cap = _history_caps(max_chars)

    sys_lines: list[str] = []
    turn_lines: list[str] = []
    sys_chars = 0
    for item in items[:last_index]:
        kind, line = _history_line(item, tool_cap=tool_cap,
                                   asst_cap=asst_cap, user_cap=user_cap)
        if kind == 'system':
            sys_lines.append(line)
            sys_chars += len(line)
        elif kind == 'turn':
            turn_lines.append(line)

    if not sys_lines and not turn_lines:
        return ''
    budget = max_chars - sys_chars
    if budget < 2000:
        budget = 2000

    kept: list[str] = []
    used = 0
    for line in reversed(turn_lines):
        size = len(line)
        if not kept:
            if size > budget:
                line = _clip_head_tail(line.rstrip('\n'), budget) + '\n'
                size = len(line)
            kept.append(line)
            used += size
            continue
        if used + size > budget:
            break
        kept.append(line)
        used += size

    dropped = len(turn_lines) - len(kept)
    parts = list(sys_lines)
    if dropped > 0:
        parts.append(f'[已省略更早的 {dropped} 条历史消息]\n')
    parts.extend(reversed(kept))
    return ''.join(parts)


def _message_items(messages: object) -> list[dict]:
    return [m for m in messages if isinstance(m, dict)] \
        if isinstance(messages, list) else []


def _last_user_index(items: list[dict]) -> int:
    for index in range(len(items) - 1, -1, -1):
        if str(items[index].get('role') or '').strip().lower() == 'user':
            return index
    return -1


def _last_user_text(messages: object) -> tuple[list[dict], int, str]:
    """取「最后一条 user」及其下标；缺失或为空都按 400 处理。"""
    items = _message_items(messages)
    last_index = _last_user_index(items)
    if last_index < 0:
        raise PlatformError('messages 缺少 user 消息', status=400,
                            code='empty_messages')
    last_text = _text_of(items[last_index].get('content')).strip()
    if not last_text:
        raise PlatformError('最后一条 user 消息为空', status=400,
                            code='empty_messages')
    return items, last_index, last_text


def flatten_messages(messages: object, *,
                     max_chars: int | None = None) -> str:
    """把 OpenAI 消息数组压成一段文本，返回**最后一条 user 的内容**。

    历史消息按「用户：/ 助手：/ 系统指令：」前缀拼在最后一条 user 之前；上游
    没有多轮数组，这样做能保住上下文。最后一条 user 缺失或为空时抛 400：
    继续发一个空问题只会拿到上游的另一个错误。

    首轮或换号时历史总长度会被 `MAX_HISTORY_CHARS` 截断（24K 字符），超长
    输入会触发上游 OpenResty 502；预算不足时优先丢更早的轮次。
    """
    items, last_index, last_text = _last_user_text(messages)
    history = _flatten_history(
        items, last_index,
        C.MAX_HISTORY_CHARS if max_chars is None else max_chars)
    if not history:
        return last_text
    return history + '用户：' + last_text


def _turn_parts(items: list[dict], *, reply: str | None = None) -> list[str]:
    """历史指纹的素材：跳过 system / developer，只保留对话轮次。

    system 提示在首轮就被压进上游会话了，后续轮次即使客户端改了它也无法
    回溯修改上游历史；把它排除在指纹外，可以避免「系统提示里带时间戳」这类
    客户端每轮换文本、导致永远无法复用会话。
    """
    parts: list[str] = []
    for item in items:
        role = str(item.get('role') or '').strip().lower()
        if role in ('', 'system', 'developer'):
            continue
        text = _text_of(item.get('content')).strip()
        calls = _tool_calls_of(item) if role == 'assistant' else []
        is_tool = role in ('tool', 'function')
        if not text and not calls and not is_tool:
            continue
        part = role + '\x1f' + text
        if calls:
            try:
                part += '\x1f' + json.dumps(calls, ensure_ascii=False,
                                            separators=(',', ':'))
            except (TypeError, ValueError):
                part += '\x1f' + str(calls)
        if role in ('tool', 'function'):
            call_id = str(item.get('tool_call_id') or '').strip()
            name = str(item.get('name') or '').strip()
            if call_id:
                part += '\x1f' + call_id
            if name:
                part += '\x1f' + name
        parts.append(part)
    if reply is not None and str(reply).strip():
        parts.append('assistant\x1f' + str(reply).strip())
    return parts


def _digest(parts: list[str]) -> str:
    return hashlib.sha256('\x1e'.join(parts).encode('utf-8', 'ignore')).hexdigest()


def history_digest(messages: object) -> str:
    """请求里「最后一条 user 之前」那部分历史的指纹。

    续写上游会话前用它校验：客户端编辑 / 删除了旧消息，或者这是一段碰巧
    首条 user 相同的新对话时，指纹对不上，调用方应丢弃旧会话并重发完整历史。
    """
    items = _message_items(messages)
    last_index = _last_user_index(items)
    prefix = items[:last_index] if last_index >= 0 else items
    return _digest(_turn_parts(prefix))


def next_history_digest(messages: object, reply: str) -> str:
    """本轮成功后，下一轮请求「最后一条 user 之前」应有的历史指纹。

    即「本轮全部消息 + 本次助手回复」。下一轮客户端正常追加 user 时，历史
    前缀正好是它，校验通过才复用上游会话。
    """
    return _digest(_turn_parts(_message_items(messages), reply=reply))


# 纯文本 API 环境下必须显式禁止模型调用豆包内置沙箱 / 文件工具。上游工作模式
# 仍可能下发 `block_type=10019` file_operation_block；headless 环境没有本地设备
# 可连，模型会反复重试，用户侧表现为「一直转圈」或「空响应」。参考实现
# `2c2890a3` 对非 Agent Bridge 场景补了这两段约束。
_NO_BUILTIN_TOOL_GUARD = (
    '[API运行约束] 当前处于纯文本 API 对话环境，严禁调用豆包内置的本地/云端工具、'
    '技能文档（skill）、文件读写、终端命令或沙箱环境；请勿读取任何技能说明或创建'
    '外部文件，直接把完整回答与代码输出在当前回复正文中。\n\n'
)
_NO_BUILTIN_TOOL_TAIL = (
    '\n\n[重要执行约束] 严禁调用豆包内置沙箱、本地设备连接、技能文档或文件读写/'
    '交付工具，不要创建外部文件或后台等待，请直接把完整回答与代码输出在当前'
    '回复正文中。'
)

# 客户端声明了 tools 时：仍然禁止豆包内置沙箱 / 文件 / 技能工具，但允许按约定的
# `<doubao_tool_call>` 标签发起客户端工具调用（兼容旧的 tool_calls JSON；由客户端
# 执行，网关不代执行）。
_NO_BUILTIN_TOOL_GUARD_TOOLS = (
    '[API运行约束] 当前处于纯文本 API 对话环境，严禁调用豆包内置的本地/云端工具、'
    '技能文档（skill）、文件读写、终端命令或沙箱环境；请勿读取任何技能说明或创建'
    '外部文件。客户端声明的工具只能通过下方约定的 <doubao_tool_call> 标签（或兼容的 '
    'tool_calls JSON）发起，由客户端执行；不需要工具时直接把完整回答与代码输出在'
    '当前回复正文中。\n\n'
)
_NO_BUILTIN_TOOL_TAIL_TOOLS = (
    '\n\n[重要执行约束] 严禁调用豆包内置沙箱、本地设备连接、技能文档或文件读写/'
    '交付工具，不要创建外部文件或后台等待。需要客户端工具时只输出约定的 '
    '<doubao_tool_call> 标签（或兼容的 tool_calls JSON）；否则直接把完整回答与代码'
    '输出在当前回复正文中。'
)

# 豆包没有原生 function calling：带 tools 时把工具清单写进提示词，约定模型输出
# `<doubao_tool_call>` 标签；网关流式拦截 / 收尾解析成 OpenAI tool_calls 返回
# 客户端执行。旧的 `{"tool_calls":[...]}` JSON 形态继续兼容（参考实现同思路）。
TOOL_CALL_OPEN = '<doubao_tool_call>'
TOOL_CALL_CLOSE = '</doubao_tool_call>'
MALFORMED_TOOL_CALL_NOTICE = (
    '[工具调用解析失败：模型输出的工具调用参数格式异常，请重试]')
TOOL_INSTRUCTION = """[工具调用协议]
你可以使用客户端声明的以下工具（由客户端执行，不是豆包内置工具）：
{tools}

调用规则：
1. 需要调用工具时，只输出工具调用标签，不要输出 markdown 代码围栏或其它正文：
   <doubao_tool_call>{"name":"<工具名>","arguments":{"参数名":"参数值"}}</doubao_tool_call>
2. 一次可以输出多个 <doubao_tool_call> 标签并行调用；arguments 必须是合法 JSON
   对象，字符串里的反斜杠（如 \\\\s、\\\\d、\\\\n）请按 JSON 规则双写转义；工具名必须
   与上方清单完全一致。
3. 历史里的「工具调用：…」与「工具返回…」是之前轮次的调用和结果，可据此继续推理。
4. 不需要工具时直接正常回答纯文本，不要输出 <doubao_tool_call> 标签或 tool_calls
   JSON。
"""

TOOL_BRIEF_MAX_CHARS = 6000
_CODE_FENCE = re.compile(r'```(?:json)?\s*([\s\S]*?)```', re.I)


def tool_names(tools: object) -> list[str]:
    """从 OpenAI `tools` / 旧式 `functions` 取出声明的工具名（去重、保序）。

    同时兼容 Responses 的平铺 `{name, description, parameters}` 与 Anthropic 的
    `{name, description, input_schema}`：没有 `function` 包裹时直接读顶层字段。
    """
    names: list[str] = []
    for tool in tools if isinstance(tools, (list, tuple)) else []:
        if not isinstance(tool, dict):
            continue
        fn = tool.get('function') if isinstance(tool.get('function'), dict) else tool
        name = str(fn.get('name') or '').strip()
        if name and name not in names:
            names.append(name)
    return names


def parse_tool_choice(raw: object) -> str:
    """规范化 OpenAI / Anthropic 的 tool_choice。

    返回 `auto` / `none` / `required` / `tool:<name>`。
    """
    if raw is None:
        return 'auto'
    if isinstance(raw, str):
        text = raw.strip()
        key = text.lower()
        if not key or key == 'auto':
            return 'auto'
        if key == 'none':
            return 'none'
        if key in ('required', 'any'):
            return 'required'
        if key.startswith('tool:'):
            target = text[len('tool:'):].strip()
            return ('tool:' + target) if target else 'auto'
        return 'tool:' + text
    if isinstance(raw, dict):
        kind = str(raw.get('type') or '').strip().lower()
        if kind == 'none':
            return 'none'
        if kind in ('required', 'any'):
            return 'required'
        if kind in ('auto', ''):
            return 'auto'
        if kind in ('tool', 'function'):
            fn = raw.get('function') if isinstance(raw.get('function'), dict) else {}
            name = str(raw.get('name') or fn.get('name') or '').strip()
            return ('tool:' + name) if name else 'required'
    return 'auto'


def _tool_choice_note(choice: str) -> str:
    if choice == 'required':
        return ('\n5. 【强制要求】本轮必须至少调用一个上方清单中的工具，'
                '不得只做纯文本回答。\n')
    if choice.startswith('tool:'):
        target = choice[len('tool:'):].strip()
        return (f'\n5. 【强制要求】本轮必须调用工具 "{target}"，'
                '不得调用其它工具或只做纯文本回答。\n')
    return ''


def tool_brief(tools: object) -> str:
    """把 OpenAI `tools` 清单压成一段紧凑文本（喂给提示词）。"""
    rows: list[str] = []
    for tool in tools if isinstance(tools, (list, tuple)) else []:
        if not isinstance(tool, dict):
            continue
        fn = tool.get('function') if isinstance(tool.get('function'), dict) else tool
        name = str(fn.get('name') or '').strip()
        if not name:
            continue
        desc = str(fn.get('description') or '').strip().replace('\n', ' ')
        params = fn.get('parameters')
        if params is None:
            params = fn.get('input_schema')
        try:
            params_text = json.dumps(params or {}, ensure_ascii=False,
                                     separators=(',', ':'))
        except (TypeError, ValueError):
            params_text = '{}'
        row = f'- {name}'
        if desc:
            row += f': {desc}'
        row += f'  params: {params_text}'
        rows.append(row)
    text = '\n'.join(rows) if rows else '(none)'
    if len(text) > TOOL_BRIEF_MAX_CHARS:
        text = text[:TOOL_BRIEF_MAX_CHARS] + '\n…（工具清单已截断）'
    return text


def _norm_tool_key(name: str) -> str:
    text = str(name or '').strip().lower()
    for ch in ('_', '-'):
        text = text.replace(ch, ' ')
    return ' '.join(text.split())


def _match_tool_name(name: str, allowed: tuple[str, ...]) -> str:
    """按声明清单校验工具名；容忍大小写 / 下划线 / 连字符差异。"""
    candidate = str(name or '').strip()
    if not candidate:
        return ''
    if not allowed:
        return candidate
    if candidate in allowed:
        return candidate
    want = _norm_tool_key(candidate)
    matched = [item for item in allowed if _norm_tool_key(item) == want]
    return matched[0] if len(matched) == 1 else ''


def _repair_tool_json(text: str) -> str:
    """修复模型输出 JSON 的常见轻微语法错误。

    - 字符串内非法转义（`\\s` / `\\d` / `\\.` / `\\'` / `\\$` 等）补成双反斜杠；
    - 字符串内未转义的真实换行 / 回车 / 制表符 / 控制字符转义；
    - 对象 / 数组末尾多余尾随逗号剔除。
    """
    out: list[str] = []
    in_str = False
    i = 0
    size = len(text)
    while i < size:
        ch = text[i]
        if not in_str:
            if ch == '"':
                in_str = True
                out.append(ch)
                i += 1
                continue
            if ch == ',':
                j = i + 1
                while j < size and text[j] in ' \t\r\n':
                    j += 1
                if j < size and text[j] in '}]':
                    i += 1
                    continue
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            in_str = False
            out.append(ch)
            i += 1
            continue
        if ch == '\\':
            if i + 1 >= size:
                out.append('\\\\')
                i += 1
                continue
            nxt = text[i + 1]
            if nxt in '"\\/bfnrt':
                out.append('\\' + nxt)
                i += 2
                continue
            if nxt == 'u':
                if i + 5 < size and all(
                        c in '0123456789abcdefABCDEF'
                        for c in text[i + 2:i + 6]):
                    out.append(text[i:i + 6])
                    i += 6
                    continue
                out.append('\\\\u')
                i += 2
                continue
            # 非法单反斜杠补成双反斜杠，不吞掉下一个字符。
            out.append('\\\\')
            i += 1
            continue
        if ch == '\n':
            out.append('\\n')
        elif ch == '\r':
            out.append('\\r')
        elif ch == '\t':
            out.append('\\t')
        elif ord(ch) < 0x20:
            out.append(f'\\u{ord(ch):04x}')
        else:
            out.append(ch)
        i += 1
    return ''.join(out)


def _strip_code_fence(text: str) -> str:
    base = str(text or '').strip()
    if not base.startswith('```'):
        return base
    nl = base.find('\n')
    if nl >= 0:
        base = base[nl + 1:]
    else:
        base = base[3:]
    base = base.strip()
    if base.endswith('```'):
        base = base[:-3].strip()
    return base


def _extract_json_envelope(text: str) -> str:
    starts = [i for i in (text.find('{'), text.find('[')) if i >= 0]
    if not starts:
        return ''
    start = min(starts)
    ends = [i for i in (text.rfind('}'), text.rfind(']')) if i >= 0]
    if not ends:
        return ''
    end = max(ends)
    if end <= start:
        return ''
    return text[start:end + 1].strip()


def _next_non_ws(text: str, index: int) -> int:
    while index < len(text) and text[index] in ' \t\r\n':
        index += 1
    return index


def _scan_json_string(text: str, start: int) -> tuple[int, bool]:
    """扫描开引号到闭合引号，返回闭合后的索引与是否闭合成功。"""
    if start >= len(text) or text[start] != '"':
        return start, False
    escaped = False
    for index in range(start + 1, len(text)):
        ch = text[index]
        if escaped:
            escaped = False
            continue
        if ch == '\\':
            escaped = True
            continue
        if ch == '"':
            return index + 1, True
    return len(text), False


def _escape_inner_quotes(text: str) -> str:
    """按 JSON 容器栈上下文，把字符串值内未转义的双引号转义为 \\"。

    只处理模型漏转义英文引号的情况（如 ``echo "hi"``）；合法 JSON 与
    已转义的历史不受影响。数组元素判定与 Go 参考实现一致。
    """
    out: list[str] = []
    stack: list[str] = []
    in_str = False
    escaped = False
    expect_key = False
    cur_is_key = False
    changed = False
    i = 0
    size = len(text)
    while i < size:
        ch = text[i]
        if not in_str:
            out.append(ch)
            if ch == '{':
                stack.append('{')
                expect_key = True
            elif ch == '[':
                stack.append('[')
                expect_key = False
            elif ch in '}]':
                if stack:
                    stack.pop()
                expect_key = False
            elif ch == ':':
                expect_key = False
            elif ch == ',':
                expect_key = bool(stack and stack[-1] == '{')
            elif ch == '"':
                in_str = True
                escaped = False
                cur_is_key = expect_key
            i += 1
            continue
        if escaped:
            out.append(ch)
            escaped = False
            i += 1
            continue
        if ch == '\\':
            out.append(ch)
            escaped = True
            i += 1
            continue
        if ch != '"':
            out.append(ch)
            i += 1
            continue
        top = stack[-1] if stack else ''
        is_close = False
        j = _next_non_ws(text, i + 1)
        if j >= size:
            is_close = True
        else:
            nxt = text[j]
            if nxt == ':':
                is_close = cur_is_key or not top
            elif nxt == ',':
                k = _next_non_ws(text, j + 1)
                if top == '{':
                    if k >= size or text[k] == '}':
                        is_close = True
                    elif text[k] == '"':
                        end, closed = _scan_json_string(text, k)
                        if not closed:
                            is_close = True
                        else:
                            m = _next_non_ws(text, end)
                            if m < size and text[m] in ':}':
                                is_close = True
                elif top == '[':
                    if k >= size:
                        is_close = True
                    else:
                        c = text[k]
                        if (c in '"{[-' or c.isdigit()
                                or c in 'tfn]'):
                            is_close = True
                else:
                    is_close = True
            elif nxt == '}':
                if top in ('{', ''):
                    k = _next_non_ws(text, j + 1)
                    if k >= size or text[k] in ',}]':
                        is_close = True
            elif nxt == ']':
                if top in ('[', ''):
                    k = _next_non_ws(text, j + 1)
                    if k >= size or text[k] in ',}]':
                        is_close = True
        if is_close:
            out.append('"')
            in_str = False
            cur_is_key = False
        else:
            out.append('\\"')
            changed = True
        i += 1
    return ''.join(out) if changed else text


def _strip_dangling_keys(text: str) -> str:
    """移除对象中无值的悬空键（``,"能力"}`` / ``{"能力"}`` / ``,"x":}``），
    不修改字符串内部与数组元素。"""
    out: list[str] = []
    stack: list[dict] = []
    changed = False
    i = 0
    size = len(text)
    while i < size:
        ch = text[i]
        if not stack or stack[-1].get('kind') != '{':
            if ch == '"':
                end, _ = _scan_json_string(text, i)
                out.append(text[i:end])
                i = max(end, i + 1)
                continue
            out.append(ch)
            if ch == '{':
                stack.append({'kind': '{', 'expect_key': True,
                              'wrote_entry': False, 'saw_comma': False})
            elif ch == '[':
                stack.append({'kind': '[', 'expect_key': False,
                              'wrote_entry': False, 'saw_comma': False})
            elif ch in '}]':
                if stack:
                    stack.pop()
            i += 1
            continue
        top = stack[-1]
        if top.get('expect_key'):
            if ch in ' \t\r\n':
                out.append(ch)
                i += 1
                continue
            if ch == ',':
                changed = True
                top['saw_comma'] = top['wrote_entry']
                i += 1
                continue
            if ch == '}':
                if top['saw_comma']:
                    changed = True
                    top['saw_comma'] = False
                out.append('}')
                stack.pop()
                i += 1
                continue
            if ch == '"':
                end, closed = _scan_json_string(text, i)
                if not closed:
                    if top['saw_comma']:
                        out.append(',')
                        top['saw_comma'] = False
                    out.append(text[i:end])
                    i = max(end, i + 1)
                    continue
                j = _next_non_ws(text, end)
                if j < size and text[j] == ':':
                    k = _next_non_ws(text, j + 1)
                    if k >= size or text[k] in '},':
                        changed = True
                        if k < size and text[k] == ',':
                            top['saw_comma'] = top['wrote_entry']
                            i = k + 1
                        else:
                            i = max(k, i + 1)
                        continue
                    if top['saw_comma']:
                        out.append(',')
                        top['saw_comma'] = False
                    out.append(text[i:j + 1])
                    top['wrote_entry'] = True
                    top['expect_key'] = False
                    i = j + 1
                    continue
                if j >= size or text[j] in ',}':
                    changed = True
                    if j < size and text[j] == ',':
                        top['saw_comma'] = top['wrote_entry']
                        i = j + 1
                    else:
                        i = max(j, i + 1)
                    continue
                if top['saw_comma']:
                    out.append(',')
                    top['saw_comma'] = False
                out.append(text[i:end])
                top['wrote_entry'] = True
                top['expect_key'] = False
                i = max(end, i + 1)
                continue
            if top['saw_comma']:
                out.append(',')
                top['saw_comma'] = False
            out.append(ch)
            top['expect_key'] = False
            i += 1
            continue
        if ch == '"':
            end, _ = _scan_json_string(text, i)
            out.append(text[i:end])
            i = max(end, i + 1)
            continue
        if ch == '{':
            out.append('{')
            stack.append({'kind': '{', 'expect_key': True,
                          'wrote_entry': False, 'saw_comma': False})
        elif ch == '[':
            out.append('[')
            stack.append({'kind': '[', 'expect_key': False,
                          'wrote_entry': False, 'saw_comma': False})
        elif ch == ',':
            top['saw_comma'] = top['wrote_entry']
            top['expect_key'] = True
        elif ch == '}':
            if top['saw_comma']:
                changed = True
                top['saw_comma'] = False
            out.append('}')
            stack.pop()
        else:
            out.append(ch)
        i += 1
    return ''.join(out) if changed else text


def _unescape_layer(text: str) -> str:
    """剥掉一层文本转义包裹（\\"→"、\\\\→\\、\\n/\\r/\\t→空白）。"""
    if '\\' not in text:
        return text
    out: list[str] = []
    i = 0
    size = len(text)
    while i < size:
        ch = text[i]
        if ch == '\\' and i + 1 < size:
            nxt = text[i + 1]
            if nxt in '"\\':
                out.append(nxt)
                i += 2
                continue
            if nxt == 'n':
                out.append('\n')
                i += 2
                continue
            if nxt == 'r':
                out.append('\r')
                i += 2
                continue
            if nxt == 't':
                out.append('\t')
                i += 2
                continue
        out.append(ch)
        i += 1
    return ''.join(out)


def _complete_truncated_json(text: str) -> str:
    """补全流式截断导致的未闭合字符串、数组、对象与尾逗号/悬空键。"""
    text = str(text or '').strip()
    starts = [i for i in (text.find('{'), text.find('[')) if i >= 0]
    if not starts:
        return ''
    text = text[min(starts):]
    in_str = False
    escaped = False
    stack: list[str] = []
    for ch in text:
        if in_str:
            if escaped:
                escaped = False
            elif ch == '\\':
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == '{':
            stack.append('}')
        elif ch == '[':
            stack.append(']')
        elif ch in '}]':
            if stack and stack[-1] == ch:
                stack.pop()
    if not in_str and not stack:
        return text
    if len(stack) > 16:
        return text
    if in_str:
        if escaped and text:
            text = text[:-1]
        repaired = text + '"'
    else:
        repaired = text.rstrip(' \t\r\n')
        while repaired.endswith(','):
            repaired = repaired[:-1].rstrip(' \t\r\n')
    repaired += ''.join(reversed(stack))
    return _repair_tool_json(_strip_dangling_keys(repaired))


def _balance_trailing_closers(text: str) -> str:
    """补全末尾缺失的 `}` / `]`（只处理模型截断常见的 1~3 层）。"""
    stack: list[str] = []
    in_str = False
    escaped = False
    for ch in text:
        if in_str:
            if escaped:
                escaped = False
            elif ch == '\\':
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in '{[':
            stack.append(ch)
        elif ch == '}' and stack and stack[-1] == '{':
            stack.pop()
        elif ch == ']' and stack and stack[-1] == '[':
            stack.pop()
    if not in_str and 0 < len(stack) <= 3:
        return text + ''.join('}' if item == '{' else ']'
                             for item in reversed(stack))
    return text


def _decode_json_sequence(text: str) -> list[object]:
    """解析连续拼接的多个 JSON 对象：`{...}\\n{...}`。"""
    decoder = json.JSONDecoder()
    source = str(text or '').lstrip()
    if not source:
        return []
    out: list[object] = []
    index = 0
    while index < len(source):
        while index < len(source) and source[index] in ' \t\r\n,;':
            index += 1
        if index >= len(source):
            break
        try:
            obj, end = decoder.raw_decode(source, index)
        except (TypeError, ValueError):
            break
        out.append(obj)
        index = end
    return out


def _json_obj_candidates(text: str) -> list[object]:
    """把一段可能的 JSON 文本按「原样 / 修复 / 截取 / 补括号」逐个尝试。

    顺序对齐参考实现：常规修复链（含去悬空键 / 补括号）→ 转义字符串内漏转义
    的双引号 → 错误信封剥壳 → 最后才剥一层双重转义包装（避免误改正常的
    ``\\s`` / ``\\t`` 路径）。
    """
    base = _strip_code_fence(text)
    if not base:
        return []
    variants: list[str] = []
    seen: set[str] = set()

    def add(value: str) -> None:
        value = str(value or '').strip()
        if value and value not in seen:
            seen.add(value)
            variants.append(value)

    def add_single(value: str) -> None:
        if not value:
            return
        add(value)
        repaired = _repair_tool_json(value)
        add(repaired)
        stripped = _strip_dangling_keys(repaired)
        add(stripped)
        env = _extract_json_envelope(stripped)
        if env and env != stripped:
            add(env)
            env2 = _strip_dangling_keys(env)
            if env2 != env:
                add(env2)
                env = env2
            balanced = _balance_trailing_closers(env)
            if balanced != env:
                add(balanced)
                bal2 = _strip_dangling_keys(balanced)
                if bal2 != balanced:
                    add(bal2)
        balanced = _balance_trailing_closers(stripped)
        if balanced != stripped:
            add(balanced)
            bal2 = _strip_dangling_keys(balanced)
            if bal2 != balanced:
                add(bal2)

    def add_candidate(value: str) -> None:
        if not value:
            return
        add_single(value)
        escaped = _escape_inner_quotes(value)
        if escaped != value:
            add_single(escaped)
        env = _extract_json_envelope(value)
        if env and env != value:
            env_escaped = _escape_inner_quotes(env)
            if env_escaped != env:
                add_single(env_escaped)

    add_candidate(base)
    # 最后兜底：双重转义包裹（{\"name\":...} 或外包双引号），只在常规链后尝试。
    raw_inner = base
    if len(raw_inner) >= 2 and raw_inner[0] == '"' and raw_inner[-1] == '"':
        raw_inner = raw_inner[1:-1]
    unescaped = _unescape_layer(raw_inner)
    if unescaped != base:
        add_candidate(unescaped)

    out: list[object] = []
    for value in variants:
        try:
            out.append(json.loads(value))
            continue
        except (TypeError, ValueError):
            pass
        sequence = _decode_json_sequence(value)
        if sequence:
            out.append(sequence if len(sequence) > 1 else sequence[0])
    return out


def _argument_candidates(text: str) -> list[str]:
    escaped = _escape_inner_quotes(text)
    repaired = _repair_tool_json(text)
    return [
        text,
        repaired,
        _strip_dangling_keys(repaired),
        _strip_dangling_keys(_repair_tool_json(escaped)),
    ]


def _normalize_arguments(raw: object) -> str:
    """把 arguments 统一成合法 JSON 字符串。"""
    if raw is None:
        return '{}'
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return '{}'
        for candidate in _argument_candidates(text):
            if not candidate:
                continue
            try:
                parsed = json.loads(candidate)
            except (TypeError, ValueError):
                continue
            if isinstance(parsed, str):
                # 兼容 arguments 被模型写成转义字符串： "{\"city\":\"北京\"}"
                inner = parsed.strip()
                if not inner:
                    return '{}'
                for inner_cand in _argument_candidates(inner):
                    if not inner_cand:
                        continue
                    try:
                        inner_obj = json.loads(inner_cand)
                    except (TypeError, ValueError):
                        continue
                    if isinstance(inner_obj, (dict, list)) or inner_obj is None:
                        return json.dumps(
                            inner_obj if inner_obj is not None else {},
                            ensure_ascii=False, separators=(',', ':'))
                return '{}'
            if isinstance(parsed, (dict, list)):
                return json.dumps(parsed, ensure_ascii=False,
                                  separators=(',', ':'))
        return '{}'
    if isinstance(raw, (dict, list)):
        try:
            return json.dumps(raw, ensure_ascii=False,
                              separators=(',', ':'))
        except (TypeError, ValueError):
            return '{}'
    return '{}'


def _normalize_call(raw: object, allowed: tuple[str, ...] = (),
                    id_factory=None) -> dict | None:
    if not isinstance(raw, dict):
        return None
    fn = raw.get('function') if isinstance(raw.get('function'), dict) else raw
    name = str(fn.get('name') or raw.get('name') or '').strip()
    if not name:
        return None
    matched = _match_tool_name(name, allowed)
    if not matched:
        return None
    args_raw = fn.get('arguments', None)
    if args_raw is None:
        args_raw = fn.get('parameters', None)
    if args_raw is None:
        args_raw = raw.get('arguments', None)
    if args_raw is None:
        args_raw = raw.get('input', None)
    if args_raw is None:
        args_raw = raw.get('parameters', None)
    arguments = _normalize_arguments(args_raw)
    call_id = str(raw.get('id') or '').strip()
    if not call_id:
        call_id = id_factory() if callable(id_factory) else (
            'call_' + uuid.uuid4().hex[:12])
    return {'id': call_id, 'type': 'function',
            'function': {'name': matched, 'arguments': arguments}}


def _calls_from_json(obj: object, allowed: tuple[str, ...] = (),
                     id_factory=None) -> list[dict]:
    """从任意 JSON 值里提取工具调用（支持嵌套 / 连续多个对象）。"""
    if isinstance(obj, list):
        calls: list[dict] = []
        for item in obj:
            calls.extend(_calls_from_json(item, allowed, id_factory))
        return calls
    if not isinstance(obj, dict):
        return []
    if isinstance(obj.get('tool_calls'), list):
        return _calls_from_json(obj['tool_calls'], allowed, id_factory)
    if isinstance(obj.get('tool_call'), dict):
        return _calls_from_json([obj['tool_call']], allowed, id_factory)
    if 'name' in obj or isinstance(obj.get('function'), dict):
        call = _normalize_call(obj, allowed, id_factory)
        return [call] if call is not None else []
    return []


def _calls_from_text(raw: str, allowed: tuple[str, ...] = (),
                     id_factory=None) -> list[dict]:
    if TOOL_CALL_OPEN in raw:
        parts = raw.split(TOOL_CALL_OPEN)
        combined: list[dict] = []
        for part in parts:
            seg = part.replace(TOOL_CALL_CLOSE, '').strip()
            if not seg:
                continue
            calls = _calls_from_text(seg, allowed, id_factory)
            if calls:
                combined.extend(calls)
        if combined:
            return combined
    for obj in _json_obj_candidates(raw):
        calls = _calls_from_json(obj, allowed, id_factory)
        if calls:
            return calls
    return []


def _calls_from_truncated_text(raw: str, allowed: tuple[str, ...] = (),
                               id_factory=None) -> list[dict]:
    """流式截断（标签未闭合）时补全 JSON 再解析。"""
    base = _strip_code_fence(raw)
    if not base:
        return []
    variants = [base, _repair_tool_json(base), _escape_inner_quotes(base)]
    if '\\' in base:
        raw_inner = base
        if len(raw_inner) >= 2 and raw_inner[0] == '"':
            raw_inner = raw_inner[1:]
            if raw_inner.endswith('"'):
                raw_inner = raw_inner[:-1]
        stripped = _unescape_layer(raw_inner)
        if stripped != base:
            variants.append(stripped)
    seen: set[str] = set()
    for value in variants:
        if not value or value in seen:
            continue
        seen.add(value)
        completed = _complete_truncated_json(value)
        if not completed:
            continue
        calls = _calls_from_text(completed, allowed, id_factory)
        if calls:
            return calls
    return []


def parse_tool_calls(text: str, tool_names_declared: object = ()) -> list[dict]:
    """把模型正文解析成 OpenAI `tool_calls`；不是调用时返回空列表。

    优先解析 `<doubao_tool_call>...</doubao_tool_call>` 标签（支持多个 / 未闭合
    收尾）；其次兼容旧的 `{"tool_calls":[...]}` JSON（含代码围栏与前后说明文字）；
    模型改写成 `[tool_call] name(args)` / DSML 等文本形态时，兜底交给
    `server.tools.text_tools.parse_calls`（与 Trae / AStudio 共用同一还原层）。
    """
    raw = str(text or '').strip()
    if not raw:
        return []
    declared = [str(name).strip() for name in tool_names_declared
                if str(name).strip()] \
        if isinstance(tool_names_declared, (list, tuple, set)) else []
    allowed = tuple(declared)
    # 1) 主协议：XML 标签（含未闭合的最后一个标签，尽力修复解析）
    tag_bodies: list[tuple[str, bool]] = []
    cursor = 0
    while True:
        start = raw.find(TOOL_CALL_OPEN, cursor)
        if start < 0:
            break
        body_start = start + len(TOOL_CALL_OPEN)
        end = raw.find(TOOL_CALL_CLOSE, body_start)
        if end < 0:
            tag_bodies.append((raw[body_start:], False))
            break
        tag_bodies.append((raw[body_start:end], True))
        cursor = end + len(TOOL_CALL_CLOSE)
    tag_calls: list[dict] = []
    for body, closed in tag_bodies:
        calls = _calls_from_text(body, allowed)
        if not calls and not closed:
            calls = _calls_from_truncated_text(body, allowed)
        tag_calls.extend(calls)
    if tag_calls:
        return tag_calls

    # 2) 旧协议：JSON（含代码围栏 / 前后说明 / 嵌套在正文里）
    candidates: list[str] = []
    for match in _CODE_FENCE.finditer(raw):
        candidates.append(match.group(1).strip())
    candidates.append(raw)
    seen_candidates: set[str] = set()
    for candidate in candidates:
        if not candidate or candidate in seen_candidates:
            continue
        seen_candidates.add(candidate)
        calls = _calls_from_text(candidate, allowed)
        if calls:
            return calls

    # 3) 文本形态兜底
    try:
        from ...tools import text_tools
        calls, _rest = text_tools.parse_calls(raw, tool_names_declared)
    except Exception:  # noqa: BLE001 —— 兜底解析失败就当纯文本
        calls = []
    out: list[dict] = []
    for item in calls if isinstance(calls, list) else []:
        if not isinstance(item, dict):
            continue
        call = _normalize_call(item, allowed)
        if call is not None:
            out.append(call)
    return out


# 旧协议 `{"tool_calls":[...]}` 的流式嗅探前缀与缓冲上限：只在回复开头
# （或围栏代码块）出现这些前缀时才缓冲，普通正文仍尽早透传。
_LEGACY_JSON_MARKERS = (
    '{"tool_calls"', '{"tool_call"', '{"name"', '{"function"', '[{"',
)
_LEGACY_JSON_LIMIT = 65536


class ToolStreamFilter:
    """流式拦截 `<doubao_tool_call>...</doubao_tool_call>` 与旧 JSON 工具调用。

    普通正文零延迟透传，仅在疑似标签边界、标签内部或回复开头的旧 JSON 形态
    缓冲；支持标签跨 chunk、单块多个调用、JSON 修复与工具名白名单校验
    （对齐参考实现 ToolStreamFilter，并保留旧 `{"tool_calls":[...]}` 兜底）。
    """

    def __init__(self, tools: object = (), *, id_prefix: str = 'call_') -> None:
        source = tools if isinstance(tools, (list, tuple, set)) else ()
        self.allowed = tuple(
            name for name in (str(item).strip() for item in source) if name)
        self.id_prefix = id_prefix or 'call_'
        self.pending = ''
        self.in_tag = False
        self.calls: list[dict] = []
        self.dropped: list[str] = []
        self.seq = 0
        self._at_start = True
        self._legacy = False

    def _next_id(self) -> str:
        self.seq += 1
        return f'{self.id_prefix}{uuid.uuid4().hex[:12]}_{self.seq}'

    def _parse_payload(self, raw: str) -> list[dict]:
        return _calls_from_text(raw, self.allowed, self._next_id)

    def _parse_truncated_payload(self, raw: str) -> list[dict]:
        return _calls_from_truncated_text(raw, self.allowed, self._next_id)

    def _partial_prefix_len(self, text: str) -> int:
        maximum = min(len(text), len(TOOL_CALL_OPEN) - 1)
        for size in range(maximum, 0, -1):
            if text.endswith(TOOL_CALL_OPEN[:size]):
                return size
        return 0

    @staticmethod
    def _legacy_prefix_kind(text: str) -> str:
        if not text:
            return 'wait'
        # 容忍 `{ "tool_calls"` / `{\n  "name"` 这类带空白的美化 JSON；
        # 去掉空白后再比对前缀，普通正文仍会在前几个字符就判定为非调用。
        compact = re.sub(r'\s+', '', text)
        if not compact:
            return 'wait'
        for marker in _LEGACY_JSON_MARKERS:
            if compact.startswith(marker):
                return 'legacy'
        if any(marker.startswith(compact) for marker in _LEGACY_JSON_MARKERS):
            return 'wait'
        return 'no'

    def _legacy_candidate(self) -> str:
        s = self.pending.lstrip()
        if not s:
            return 'wait'
        if s.startswith('```'):
            nl = s.find('\n')
            if nl < 0:
                return 'wait' if len(s) < 32 else 'no'
            lang = s[3:nl].strip().lower()
            if lang not in ('', 'json'):
                return 'no'
            body = s[nl + 1:].lstrip()
            if not body:
                return 'wait'
            return self._legacy_prefix_kind(body)
        if '```'.startswith(s):
            return 'wait'
        return self._legacy_prefix_kind(s)

    def _resolve_legacy(self, *, flush: bool = False):
        """尝试解析开头的旧 JSON；返回 (kind, consumed, '', calls) 或 None。"""
        lead = len(self.pending) - len(self.pending.lstrip())
        s = self.pending[lead:]
        if not s:
            return ('text', len(self.pending), '', []) if flush else None
        fenced = s.startswith('```')
        close = -1
        if fenced:
            nl = s.find('\n')
            if nl < 0:
                if not flush and len(self.pending) < _LEGACY_JSON_LIMIT:
                    return None
                return ('text', len(self.pending), '', [])
            lang = s[3:nl].strip().lower()
            if lang not in ('', 'json'):
                return ('text', len(self.pending), '', [])
            rest = s[nl + 1:]
            close = rest.find('```')
            if close >= 0:
                raw = rest[:close]
                consumed = lead + nl + 1 + close + 3
            elif flush:
                raw = rest
                consumed = len(self.pending)
            else:
                return None
        else:
            raw = s
            consumed = len(self.pending)

        if flush:
            calls = _calls_from_text(raw, self.allowed, self._next_id)
            if calls:
                return ('call', len(self.pending), '', calls)
            return ('text', len(self.pending), '', [])

        source = raw.lstrip()
        try:
            obj, end = json.JSONDecoder().raw_decode(source, 0)
        except (TypeError, ValueError):
            if fenced and close >= 0:
                calls = _calls_from_text(raw, self.allowed, self._next_id)
                if calls:
                    return ('call', consumed, '', calls)
                return ('text', consumed, '', [])
            if len(self.pending) >= _LEGACY_JSON_LIMIT:
                calls = _calls_from_text(raw, self.allowed, self._next_id)
                if calls:
                    return ('call', len(self.pending), '', calls)
                return ('text', len(self.pending), '', [])
            return None
        if not fenced:
            consumed = lead + (len(raw) - len(source)) + end
        calls = _calls_from_json(obj, self.allowed, self._next_id)
        if calls:
            return ('call', consumed, '', calls)
        return ('text', consumed, '', [])

    def feed(self, chunk: str) -> str:
        if not chunk:
            return ''
        self.pending += chunk
        out: list[str] = []
        while True:
            if self.in_tag:
                end = self.pending.find(TOOL_CALL_CLOSE)
                if end < 0:
                    break
                raw_body = self.pending[:end]
                self.pending = self.pending[end + len(TOOL_CALL_CLOSE):]
                self.in_tag = False
                parsed = self._parse_payload(raw_body)
                if parsed:
                    self.calls.extend(parsed)
                else:
                    # 解析仍失败时不再把原始标签泄漏进正文，记录供上层提示处理。
                    trimmed = raw_body.strip()
                    if trimmed:
                        self.dropped.append(trimmed)
                continue
            if self._legacy:
                result = self._resolve_legacy()
                if result is None:
                    break
                kind, consumed, _, calls = result
                if kind == 'call':
                    self.calls.extend(calls)
                    self.pending = self.pending[consumed:]
                    self._legacy = False
                    self._at_start = False
                    continue
                if consumed <= 0:
                    consumed = len(self.pending)
                out.append(self.pending[:consumed])
                self.pending = self.pending[consumed:]
                self._legacy = False
                self._at_start = False
                continue
            if self._at_start:
                kind = self._legacy_candidate()
                if kind == 'wait':
                    break
                if kind == 'legacy':
                    self._legacy = True
                    continue
                self._at_start = False
            index = self.pending.find(TOOL_CALL_OPEN)
            if index >= 0:
                if index > 0:
                    out.append(self.pending[:index])
                self.pending = self.pending[index + len(TOOL_CALL_OPEN):]
                self.in_tag = True
                self._at_start = False
                continue
            keep = self._partial_prefix_len(self.pending)
            emit_len = len(self.pending) - keep
            if emit_len > 0:
                piece = self.pending[:emit_len]
                out.append(piece)
                self.pending = self.pending[emit_len:]
                if piece.strip():
                    self._at_start = False
            break
        return ''.join(out)

    def flush(self) -> str:
        if self.in_tag:
            parsed = self._parse_payload(self.pending) \
                or self._parse_truncated_payload(self.pending)
            if parsed:
                self.calls.extend(parsed)
                remaining = ''
            else:
                trimmed = self.pending.strip()
                if trimmed:
                    self.dropped.append(trimmed)
                remaining = ''
        elif self._legacy:
            result = self._resolve_legacy(flush=True)
            if result is not None and result[0] == 'call':
                self.calls.extend(result[3])
                remaining = ''
            else:
                remaining = self.pending
        else:
            remaining = self.pending
        self.pending = ''
        self.in_tag = False
        self._legacy = False
        self._at_start = False
        return remaining


def _apply_no_builtin_guard(text: str, *, first_turn: bool = True,
                            tool_instruction: str = '') -> str:
    """工作模式 + 无本地 Agent 桥接时，给文本加上「禁用内置工具」约束。

    首轮把约束放在正文前面（和客户端首条消息一起进上游历史）；续写已有会话
    时只追加尾部约束——头部约束已经在首轮历史里，重复发送会让上下文无谓变长。
    带客户端 tools 时改用放行客户端工具的约束版本，并把工具协议插在正文前。
    """
    has_tools = bool(tool_instruction)
    if not C.WORK_MODE_ENABLED or C.AGENT_TOOLS_ENABLED:
        if has_tools:
            return (tool_instruction + '\n\n' + text) if text else tool_instruction
        return text
    if has_tools:
        prefix = ''
        if first_turn:
            prefix = _NO_BUILTIN_TOOL_GUARD_TOOLS
        prefix += tool_instruction + '\n\n'
        return prefix + text + _NO_BUILTIN_TOOL_TAIL_TOOLS
    if first_turn:
        return _NO_BUILTIN_TOOL_GUARD + text + _NO_BUILTIN_TOOL_TAIL
    return text + _NO_BUILTIN_TOOL_TAIL


def _option_defaults() -> dict:
    """真实客户端首轮会带、但纯文本不依赖的 option 缺省字段。

    缺了不影响正文；补齐是为了与客户端形态一致，减少上游按「非标准客户端」
    处理的机会（参考实现 `optionDefaults`）。
    """
    return {
        'click_clear_context': False,
        'collect_id': '',
        'connector_info_list': [],
        'disable_sse_cache': False,
        'edit_query_id': [],
        'from_suggest': False,
        'is_ai_playground': False,
        'is_audio': False,
        'is_from_click_option': False,
        'is_from_click_softlink': False,
        'is_regen': False,
        'is_replace': False,
        'is_select_text': False,
        'message_from': 0,
        'no_replace_for_regen': False,
        'queue_client_state': {
            'queue_enabled': True,
            'queue_is_empty': True,
            'queue_submit_mode': 2,
        },
        'recovery_option': {
            'is_recovery': False,
            'append_sse_event_scene': 0,
        },
        'regen_instruction': '',
        'regen_query_id': [],
        'related_deleted_message_ids': {},
        'resend_for_regen': False,
        'scene_type': 0,
        'select_text_action': '',
        'send_message_scene': '',
        'shared_app_id': '',
        'shared_app_name': '',
        'tts_switch': False,
    }


def _agent_task_param(account: dict) -> dict:
    app_id = str(account.get('localAppId') or '').strip() \
        or C.DEFAULT_LOCAL_APP_ID
    device_id = str(account.get('deviceId') or '').strip()
    return {
        'runtime_type': 2,
        'sandbox_auth_type': 1,
        'device_name': str(account.get('deviceName') or '').strip()
        or (socket.gethostname() or 'token-farm'),
        'folder_name': '',
        'local_app_id': app_id,
        'local_device_id': device_id,
        'workspace': '',
    }


def build_body(messages: object, model_key: str, entry: dict, *,
               account: dict, effort: object = None,
               max_history_chars: int | None = None,
               conversation_id: str = '',
               tools: object = None,
               tool_choice: object = None) -> dict:
    """OpenAI 请求体 → 豆包 `/chat/completion` 请求体。

    与参考实现逐字段对齐（`internal/doubao/doubao.go:BuildBody`）。三个地方
    必须同时带同一个 `model_item_key`：`conversation_init_ext` /
    `model_config` / `aggregate_params`——只改其中一处，上游会按默认模型回答，
    或者直接报参数错误。

    `conversation_id` 非空表示**续写已有上游会话**：此时不再压平历史，只发
    最后一条 user 的文本（上游已有前几轮上下文），`need_create_conversation`
    置 False。这是解决「客户端重发全文 + 上游已有历史导致上下文翻倍」的关键。

    `tools` 非空时豆包没有原生 function calling，把工具清单压成提示词协议写进
    正文，由 `StreamTranslator` 流式拦截 / 收尾解析成 OpenAI `tool_calls`。
    `tool_choice=none` 时不注入工具协议（模型按普通对话回答）。
    """
    tool_list = [tool for tool in tools if isinstance(tool, dict)] \
        if isinstance(tools, (list, tuple)) else []
    choice = parse_tool_choice(tool_choice)
    instruction = ''
    if tool_list and tool_names(tool_list) and choice != 'none':
        instruction = TOOL_INSTRUCTION.replace('{tools}',
                                               tool_brief(tool_list))
        instruction += _tool_choice_note(choice)
    reuse = bool(str(conversation_id or '').strip())
    if reuse:
        _, _, last_text = _last_user_text(messages)
        text = _apply_no_builtin_guard(
            last_text, first_turn=False, tool_instruction=instruction)
    else:
        budget = (C.MAX_HISTORY_CHARS if max_history_chars is None
                  else max_history_chars)
        if instruction:
            budget = max(2000, budget - len(instruction))
        text = _apply_no_builtin_guard(
            flatten_messages(messages, max_chars=budget), first_turn=True,
            tool_instruction=instruction)
    message_id = str(uuid.uuid4())
    local_conversation = 'local_' + _random_digits(16)
    now_ms = int(time.time() * 1000)
    effort_text = normalize_effort(effort, entry)
    memory = str(entry.get('memory_profile') or C.MEMORY_PROFILE)
    window = str(entry.get('total_window_size') or C.TOTAL_WINDOW_SIZE)

    block = {
        'block_type': _BLOCK_TEXT,
        'content': {
            'text_block': {'text': text, 'icon_url': '',
                           'icon_url_dark': '', 'summary': ''},
            'pc_event_block': '',
        },
        'block_id': _uuid(),
        'parent_id': '',
        'meta_info': [],
        'append_fields': [],
    }

    body: dict[str, Any] = {
        'client_meta': {
            'local_conversation_id': local_conversation,
            'conversation_id': str(conversation_id or '').strip() if reuse else '',
            'bot_id': C.BOT_ID,
            'last_section_id': '',
            'last_message_index': None,
            'local_permissions': [
                {'permission_name': 'ACCESS_COARSE_LOCATION', 'status': 1},
                {'permission_name': 'ACCESS_FINE_LOCATION', 'status': 1},
                {'permission_name': 'ACCESS_BACKGROUND_LOCATION', 'status': 1},
            ],
        },
        'messages': [{
            'local_message_id': message_id,
            'content_block': [block],
            'message_status': 0,
        }],
    }

    task_param = _agent_task_param(account)
    init_ext = {
        'model_item_key': model_key,
        'reasoning_effort': effort_text,
        'mode_id': C.MODE_ID,
    }
    # 只有显式开启本地 Agent 桥接时才下发 runtime_type=2 的本地桌面任务参数。
    # 纯文本 API 模式带它会让上游尝试连接不存在的本地设备，见 constants 注释。
    if C.AGENT_TOOLS_ENABLED:
        init_ext['agent_task_param'] = json.dumps(task_param, ensure_ascii=False)
    option: dict[str, Any] = {
        'create_time_ms': now_ms,
        'answer_with_suggest': False,
        'agent_mode': 1 if C.WORK_MODE_ENABLED else 0,
        'need_deep_think': 10001,
        'unique_key': _uuid(),
        'start_seq': 0,
        'need_create_conversation': not reuse,
        'conversation_init_option': {'need_ack_conversation': True},
        'sse_recv_event_options': {'support_chunk_delta': True},
        'support_lazy_fetch_stream': True,
        'is_old_user': True,
        'message_storage_type': 0,
        'conversation_mode': 2 if C.WORK_MODE_ENABLED else 0,
        'conversation_init_ext': init_ext,
        'model_config': {
            'model_item_key': model_key,
            'model_extra_params': {
                'memory_profile': memory,
                'total_window_size': window,
            },
            'reasoning_effort': int(effort_text),
        },
        'aggregate_params': {
            'mention_skill_list': '[]',
            'mention_plugin_list': '[]',
            'mention_ext': '[{}]',
            'conversation_mode': '2' if C.WORK_MODE_ENABLED else '0',
            'mode_id': C.MODE_ID,
            'model_item_key': model_key,
            'agent_mode': '1' if C.WORK_MODE_ENABLED else '0',
            'reasoning_effort': effort_text,
            'provider_id': '',
        },
    }

    if C.WORK_MODE_ENABLED:
        # 工作模式的 ext 两处都带：option.ext 与顶层 body.ext。ext 内的值必须是
        # 字符串（bool/int 会被上游判 710020202 common invalid param）；首轮还多
        # conversation_init_option.project_id 与 sub_conv_firstmet_type。
        option['ext'] = {
            'use_deep_think': '10001',
            'agent_mode': '1',
            'is_finish': '1',
            'conversation_init_option': '{"need_ack_conversation":true}',
            'commerce_credit_config_enable': '0',
        }
        body['ext'] = {
            'use_deep_think': '10001',
            'agent_mode': '1',
            'collection_id': '',
            'is_finish': '1',
            'commerce_credit_config_enable': '0',
            'conversation_init_option':
                '{"project_id":"","need_ack_conversation":true}',
            'sub_conv_firstmet_type': '1',
        }
        # 本地 Agent 桥接关闭时，纯文本请求**不带** general_task_param /
        # client_option / sandbox_id：那些字段会让上游尝试连接本机 sandbox，
        # headless 环境连不上就反复重试（10019），表现为卡死或空响应。
        if C.AGENT_TOOLS_ENABLED:
            client_option = {
                'enable_sandbox': C.ENABLE_SANDBOX,
                'os': 'Windows',
                'shared_folder_path': [],
                'agent_workspace': {
                    'agent_workspace': '',
                    'local_skill_paths': [],
                },
                'client_env_id': _uuid(),
                # 真实客户端在「客户端自己起沙箱」之外用 deferred-sandbox- 前缀；
                # 写成 sandbox- 会被上游当成另一套沙箱形态（见参考仓 90a7bf6556）。
                'sandbox_id': 'deferred-sandbox-' + _uuid(),
                'workspace': '',
                'sandbox_auth_type': 1,
                'sandbox_env_id': _uuid(),
            }
            general_task = {
                'action': 0,
                'thread_local_message_id': [message_id],
                'client_option': client_option,
                'runtime_type': 2,
                'agent_task_param': task_param,
                'agent_task_param_change': {
                    'runtime_changed': False,
                    'device_changed': False,
                    'sandbox_auth_type_changed': False,
                },
                'need_modify_conversation': False,
                'task_input_json': json.dumps({
                    'agents_md': {'files': [], 'state': 2},
                    'schema_version': 1,
                    'home_dir': '',
                    'project_context': {},
                    'localConnectors': [],
                }, ensure_ascii=False),
            }
            option['general_task_param'] = general_task
            option['ext']['general_task_param'] = json.dumps(
                general_task, ensure_ascii=False)
            # 顶层 ext 是**叠加**而不是替换 option.ext：真实客户端两处都带。
            # 依据参考仓 90a7bf6556 / cdfce2f44d 的抓包对照。
            top_task = {
                'action': 0,
                'thread_local_message_id': [message_id],
                'client_option': client_option,
                'runtime_type': 2,
                'agent_task_param': task_param,
                'server_do_compare': True,
                'task_input_json': json.dumps({
                    'agents_md': {'files': [], 'state': 2},
                    'schema_version': 1,
                    'home_dir': '',
                    'project_context': {},
                    'pwsh_version': C.PWSH_VERSION,
                    'localConnectors': [],
                }, ensure_ascii=False),
            }
            body['ext']['general_task_param'] = json.dumps(
                top_task, ensure_ascii=False)

    for key, value in _option_defaults().items():
        option.setdefault(key, value)

    body['option'] = option
    body['user_context'] = []
    if 'ext' not in option:
        body['ext'] = {'use_deep_think': '10001', 'is_finish': '1'}
    return body


# ── SSE → OpenAI ────────────────────────────────────────────
class StreamError(Exception):
    def __init__(self, message: str, *, code: str = 'upstream_error') -> None:
        super().__init__(message)
        self.message = str(message)
        self.code = str(code)


def _estimate_tokens(chars: int) -> int:
    if chars <= 0:
        return 0
    # 与参考实现一致：截断而不是四舍五入。
    return int(chars / C.CHARS_PER_TOKEN)


# 流内错误事件。`STREAM_ERROR` 是豆包自己的形状：`{"error_code": 710022004,
# "error_msg": "rate limited", ...}`，名字不在 `SSE_ERROR` 家族里，旧实现会把它
# 当未知事件跳过——用户侧表现就是「空响应」，日志里还是 200。
_ERROR_EVENTS = frozenset({
    'SSE_ERROR', 'ERROR', 'SSE_FAIL', 'FAIL', 'STREAM_ERROR', 'STREAM_FAIL',
})
# 上游用它表达「请求太频繁」；映射成 429 让适配器走冷却 / 换号。
_RATE_LIMIT_CODES = frozenset({'710022004'})


def _decision_of(payload: dict) -> dict:
    """`STREAM_ERROR.extra.decision` 是一段**字符串化的 JSON**。"""
    extra = payload.get('extra')
    raw = extra.get('decision') if isinstance(extra, dict) else None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            return {}
    return raw if isinstance(raw, dict) else {}


def _rate_limit_message(payload: dict, message: str) -> str:
    """限流文案：`type=verify` 是风控人机验证，等冷却也不会自己好。"""
    decision = _decision_of(payload)
    if str(decision.get('type') or '').strip() == 'verify':
        scene = str(decision.get('verify_scene') or '').strip()
        hint = '豆包触发风控验证，请先在豆包网页或客户端完成一次验证再重试'
        return hint + (f'（{scene}）' if scene else '')
    return '豆包限流：' + message


def _max_chars_for_tokens(max_tokens: int) -> int:
    """按估算口径（字符 ÷ CHARS_PER_TOKEN）换算输出预算字符数。"""
    if max_tokens <= 0:
        return 0
    return max(1, int(math.floor(max_tokens * C.CHARS_PER_TOKEN)))


def _tool_call_chars(call: dict) -> int:
    fn = call.get('function') if isinstance(call, dict) else {}
    fn = fn if isinstance(fn, dict) else {}
    return len(str(fn.get('name') or '')) + len(str(fn.get('arguments') or ''))


def _filter_tool_calls_by_budget(calls: list[dict], max_chars: int,
                                 used_chars: int) -> tuple[list[dict], int, bool]:
    """按剩余字符预算保留**完整**工具调用，超限即停止并标记截断。"""
    if max_chars <= 0 or not calls:
        total = used_chars + sum(_tool_call_chars(call) for call in calls)
        return list(calls), total, False
    kept: list[dict] = []
    used = used_chars
    for call in calls:
        cost = _tool_call_chars(call)
        if used + cost > max_chars:
            return kept, used, True
        used += cost
        kept.append(call)
    return kept, used, False


class StreamTranslator:
    """豆包 SSE 事件 → OpenAI chunk / Chat Completion。

    用法：
      · 流式：`start()` 先发 role 帧，之后每个事件交给 `feed()`，流结束调
        `finish()`；
      · 非流式：照常 `feed()`，最后用 `completion()` 取聚合结果。

    带 tools 时通过 `ToolStreamFilter` 流式拦截 `<doubao_tool_call>` / 旧
    `{"tool_calls":[...]}` 协议，普通正文照常透传；`max_tokens` 按字符估算
    截断输出并丢弃不完整的工具调用。
    """

    def __init__(self, model: str, usage: dict | None = None,
                 prompt_chars: int = 0, *,
                 tool_names: object = (),
                 buffer_tools: bool = False,
                 max_tokens: int = 0) -> None:
        self.model = model
        self.usage = usage if isinstance(usage, dict) else {}
        self.prompt_chars = max(0, int(prompt_chars or 0))
        self.id = f'chatcmpl-{uuid.uuid4().hex[:24]}'
        self.created = int(time.time())
        self._raw_text: list[str] = []
        self._text: list[str] = []
        self._reasoning: list[str] = []
        self._brief = ''
        self._role_sent = False
        self._last_snapshot = ''
        self._last_title = ''
        self.finish_reason: str | None = None
        # 上游会话 id（`SSE_ACK.ack_client_meta.conversation_id`），供适配器缓存复用。
        self.conversation_id = ''
        self.section_id = ''
        # 客户端声明了 tools：流式过滤工具调用协议，普通正文照常透传。
        self.tool_names = [str(name).strip() for name in (tool_names or ())
                           if str(name).strip()]
        self.buffer_tools = bool(buffer_tools)
        self.tools_enabled = bool(self.tool_names) or self.buffer_tools
        self._tool_filter = ToolStreamFilter(self.tool_names) \
            if self.tools_enabled else None
        self._tool_calls: list[dict] = []
        self._dropped_tools: list[str] = []
        self._finalized = False
        self._pending_final_text = ''
        self.max_tokens = max(0, int(max_tokens or 0))
        self._max_chars = _max_chars_for_tokens(self.max_tokens)
        self._used_chars = 0
        self._hit_max_tokens = False

    # ── 状态 ────────────────────────────────────────────
    @property
    def raw_text(self) -> str:
        return ''.join(self._raw_text)

    @property
    def text(self) -> str:
        return ''.join(self._text)

    @property
    def reasoning(self) -> str:
        return ''.join(self._reasoning)

    @property
    def tool_calls(self) -> list[dict]:
        return self._tool_calls

    @property
    def has_content(self) -> bool:
        return bool(self.text.strip() or self.reasoning or self._tool_calls)

    def finalize(self) -> None:
        """收尾刷新过滤缓冲并确定 finish_reason；可重复调用。"""
        if self._finalized:
            return
        self._finalized = True
        if self._tool_filter is not None:
            remaining = self._tool_filter.flush()
            raw_calls = list(self._tool_filter.calls)
            self._dropped_tools = list(self._tool_filter.dropped)
            if remaining:
                part = self._consume_budget(remaining, self._text)
                if part:
                    self._pending_final_text += part
            if self._hit_max_tokens:
                self._tool_calls = []
            else:
                kept, used, cut = _filter_tool_calls_by_budget(
                    raw_calls, self._max_chars, self._used_chars)
                self._used_chars = used
                self._tool_calls = kept
                if cut:
                    self._hit_max_tokens = True
            if (self._dropped_tools and not self._tool_calls
                    and not self.text and not self._hit_max_tokens):
                part = self._consume_budget(
                    MALFORMED_TOOL_CALL_NOTICE, self._text)
                if part:
                    self._pending_final_text += part
        if self._hit_max_tokens:
            self.finish_reason = 'length'
        elif self._tool_calls:
            self.finish_reason = 'tool_calls'
        elif not self.finish_reason:
            self.finish_reason = 'stop'

    def _consume_budget(self, text: str, sink: list[str]) -> str:
        """按输出预算截取一段文本并追加到 sink，返回实际保留部分。"""
        if not text:
            return ''
        if self._hit_max_tokens:
            return ''
        if self._max_chars <= 0:
            self._used_chars += len(text)
            sink.append(text)
            return text
        remaining = self._max_chars - self._used_chars
        if remaining <= 0:
            self._hit_max_tokens = True
            return ''
        if len(text) <= remaining:
            self._used_chars += len(text)
            sink.append(text)
            return text
        part = text[:remaining]
        self._used_chars += len(part)
        if part:
            sink.append(part)
        self._hit_max_tokens = True
        return part

    def _ingest_filtered(self, delta: str, chunks: list[dict]) -> None:
        if not delta:
            return
        visible = self._tool_filter.feed(delta) \
            if self._tool_filter is not None else delta
        if not visible:
            return
        part = self._consume_budget(visible, self._text)
        if part:
            chunks.append(self._chunk({'content': part}))

    def _ingest_raw(self, delta: str, chunks: list[dict]) -> None:
        if not delta:
            return
        self._raw_text.append(delta)
        self._ingest_filtered(delta, chunks)

    def _append_snapshot(self, value: str) -> str:
        """`STREAM_CHUNK` 的正文去重：同一段文本的增量与累计快照都要兼容。

        上游会在同一条流里混用两种形状：`CHUNK_DELTA` 给增量片段，
        `STREAM_CHUNK` 的 `text_block.text` **也可能**是增量（实测多数模型），
        偶尔是「到目前为止的完整正文」。这里拿它和**已累计的原始正文**比对：

          · 以已累计正文开头 → 只取多出来的尾巴（累计快照）；
          · 与已累计正文相同、或与上一帧相同 → 丢弃（重复帧）；
          · 其余 → 当作增量原样收下。

        旧实现只在还没出现 `CHUNK_DELTA` 时读 `STREAM_CHUNK`，一旦两种事件
        交替出现，夹在中间的 `STREAM_CHUNK` 片段会被整段丢掉——表现为回复
        中间少一句（如 Kimi / MiMo），但首尾完好、也不报错。
        """
        if not value:
            return ''
        if value == self._last_snapshot:
            return ''
        self._last_snapshot = value
        current = self.raw_text
        if not current:
            delta = value
        elif value == current:
            return ''
        elif value.startswith(current):
            delta = value[len(current):]
        else:
            delta = value
        if not delta:
            return ''
        self._raw_text.append(delta)
        return delta

    def _reasoning_delta(self, title: str) -> str:
        """思考标题去重；相邻标题之间补换行（参考实现 `emitReason`）。"""
        title = title.strip()
        if not title or title == self._last_title:
            return ''
        delta = ('\n' if self._last_title else '') + title
        self._last_title = title
        return self._consume_budget(delta, self._reasoning)

    # ── chunk ───────────────────────────────────────────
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

    def text_chunk(self, text: str) -> dict:
        """额外补一段正文（只用于「上游一个字都没给」时的兜底提示）。"""
        return self._chunk({'content': text})

    def usage_dict(self) -> dict:
        prompt = _estimate_tokens(self.prompt_chars)
        payload_chars = (len(self.text) + len(self.reasoning)
                         + sum(_tool_call_chars(call)
                               for call in self._tool_calls))
        completion = _estimate_tokens(payload_chars)
        if self._hit_max_tokens and self.max_tokens > 0:
            completion = min(completion, self.max_tokens)
        data = {
            'prompt_tokens': prompt,
            'completion_tokens': completion,
            'total_tokens': prompt + completion,
        }
        self.usage.update(data)
        return data

    # ── 事件 ────────────────────────────────────────────
    def feed(self, event: str, payload: object) -> list[dict]:
        event = str(event or '').strip()
        if not isinstance(payload, dict):
            return []
        error = payload.get('error')
        if error:
            if isinstance(error, dict):
                message = str(error.get('message') or error.get('msg')
                              or error.get('code') or '上游返回错误')
                code = str(error.get('code') or error.get('type')
                           or 'upstream_error')
            else:
                message, code = str(error), 'upstream_error'
            raise StreamError(message, code=code)
        if event.upper() in _ERROR_EVENTS:
            message = str(payload.get('error_msg') or payload.get('message')
                          or payload.get('msg') or '上游返回错误')
            code = str(payload.get('error_code') or payload.get('code') or '')
            if code in _RATE_LIMIT_CODES or 'rate limit' in message.lower():
                raise StreamError(_rate_limit_message(payload, message),
                                  code='rate_limited')
            raise StreamError(message, code=code or 'upstream_error')

        if event == 'CHUNK_DELTA':
            text = payload.get('text')
            if isinstance(text, str) and text:
                chunks: list[dict] = []
                self._ingest_raw(text, chunks)
                return chunks
            return []

        if event == 'STREAM_CHUNK':
            chunks: list[dict] = []
            for op in payload.get('patch_op') or []:
                if not isinstance(op, dict):
                    continue
                patch = op.get('patch_value')
                if not isinstance(patch, dict):
                    continue
                for block in patch.get('content_block') or []:
                    if not isinstance(block, dict):
                        continue
                    kind = block.get('block_type')
                    content = block.get('content')
                    content = content if isinstance(content, dict) else {}
                    if kind == _BLOCK_TEXT:
                        text_block = content.get('text_block')
                        if isinstance(text_block, dict):
                            delta = self._append_snapshot(
                                str(text_block.get('text') or ''))
                            if delta:
                                self._ingest_filtered(delta, chunks)
                    elif kind == _BLOCK_THINKING:
                        thinking = content.get('thinking_block')
                        if isinstance(thinking, dict):
                            title = str(thinking.get('streaming_title')
                                        or thinking.get('finish_title') or '')
                            delta = self._reasoning_delta(title)
                            if delta:
                                chunks.append(self._chunk(
                                    {'reasoning_content': delta}))
                    elif kind == _BLOCK_FILE_OPERATION:
                        # 模型仍在尝试读写文件 / 连本地沙箱：把文件操作摘要
                        # 折叠成 reasoning，正文不混入工具调用痕迹。
                        operation = content.get('file_operation_block')
                        header = operation.get('header') \
                            if isinstance(operation, dict) else None
                        summary = str(header.get('summary') or '') \
                            if isinstance(header, dict) else ''
                        if summary:
                            delta = self._reasoning_delta(
                                '[' + summary + ']')
                            if delta:
                                chunks.append(self._chunk(
                                    {'reasoning_content': delta}))
            return chunks

        if event == 'SSE_REPLY_END':
            try:
                end_type = int(payload.get('end_type') or 0)
            except (TypeError, ValueError):
                end_type = 0
            attr = payload.get('msg_finish_attr')
            attr = attr if isinstance(attr, dict) else {}
            self._brief = str(attr.get('brief') or '')
            self.finish_reason = 'stop'
            # 只有上游一个字都没给时才用 brief 兜底：它是截断预览，不是完整
            # 答案；工具调用轮虽然过滤后正文为空，但原始正文非空，绝不能用
            # brief 泄漏出半截调用 JSON。
            if not self._raw_text and not self._text and self._brief:
                chunks = []
                self._ingest_raw(self._brief, chunks)
                return chunks
            # end_type=3 = 上游异常结束（限流 / 风控最常见）。此时既没有正文
            # 也没有 brief，继续当正常流结束会让客户端拿到一条空回复。
            if not self._raw_text and not self._text and end_type == 3:
                raise StreamError('豆包没有返回内容（上游异常结束）',
                                  code='empty_response')
            return []

        if event == 'SSE_ACK':
            meta = payload.get('ack_client_meta')
            if isinstance(meta, dict):
                cid = str(meta.get('conversation_id') or '').strip()
                if cid:
                    self.conversation_id = cid
                sid = str(meta.get('section_id') or '').strip()
                if sid:
                    self.section_id = sid
            return []

        return []

    def finish(self) -> list[dict]:
        out: list[dict] = []
        if not self._role_sent:
            out.extend(self.start())
        self.finalize()
        if self._pending_final_text:
            out.append(self._chunk({'content': self._pending_final_text}))
            self._pending_final_text = ''
        if self._tool_calls:
            out.append(self._chunk({'tool_calls': [
                {'index': index, **call}
                for index, call in enumerate(self._tool_calls)]}))
        out.append(self._chunk({}, self.finish_reason or 'stop'))
        out.append(self._chunk({}, usage=self.usage_dict()))
        return out

    def completion(self) -> dict:
        """非流式聚合结果（OpenAI Chat Completion）。"""
        self.finalize()
        # 非流式没有「已发出的正文」包袱：模型把旧 JSON 写在说明文字或代码围栏里
        # 时，仍允许用 parse_tool_calls 兜底提取（流式路径只嗅探回复开头，避免
        # 普通正文被整段缓冲）。
        if (self.tools_enabled and not self._tool_calls
                and not self._hit_max_tokens and self.raw_text):
            calls = parse_tool_calls(self.raw_text, self.tool_names)
            if calls:
                kept, used, cut = _filter_tool_calls_by_budget(
                    calls, self._max_chars, self._used_chars)
                self._used_chars = used
                self._tool_calls = kept
                if cut:
                    self._hit_max_tokens = True
                    self.finish_reason = 'length'
                elif kept:
                    self.finish_reason = 'tool_calls'
        content = '' if self._tool_calls else self.text
        if (not self._tool_calls and not content
                and self._dropped_tools and not self._hit_max_tokens):
            content = MALFORMED_TOOL_CALL_NOTICE
        message: dict[str, Any] = {
            'role': 'assistant',
            'content': content,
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
                'finish_reason': self.finish_reason or 'stop',
            }],
            'usage': self.usage_dict(),
        }
