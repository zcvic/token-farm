"""豆包 `/chat/completion` 的请求体构造与 SSE → OpenAI 翻译。

两个方向都以**文本对话**为主，并兼容客户端 tools 的提示词模拟：

  · 请求：OpenAI `messages` → 豆包 `content_block[block_type=10000]`。豆包没有
    「多轮消息数组」这个概念，历史只能压成一段文本（参考实现的
    `flatten_history`）。图片本轮不支持；`tools` 不下发（豆包没有原生
    function calling），带 `tools` 时把工具清单写进提示词、约定模型输出 JSON，
    收尾解析成 OpenAI `tool_calls`，由客户端执行。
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
# JSON 发起客户端工具调用（由客户端执行，网关不代执行）。
_NO_BUILTIN_TOOL_GUARD_TOOLS = (
    '[API运行约束] 当前处于纯文本 API 对话环境，严禁调用豆包内置的本地/云端工具、'
    '技能文档（skill）、文件读写、终端命令或沙箱环境；请勿读取任何技能说明或创建'
    '外部文件。客户端声明的工具只能通过下方约定的 tool_calls JSON 发起，由客户端'
    '执行；不需要工具时直接把完整回答与代码输出在当前回复正文中。\n\n'
)
_NO_BUILTIN_TOOL_TAIL_TOOLS = (
    '\n\n[重要执行约束] 严禁调用豆包内置沙箱、本地设备连接、技能文档或文件读写/'
    '交付工具，不要创建外部文件或后台等待。需要客户端工具时只输出约定的 tool_calls '
    'JSON；否则直接把完整回答与代码输出在当前回复正文中。'
)

# 豆包没有原生 function calling：带 tools 时把工具清单写进提示词，约定模型只输出
# 一段 JSON；收尾解析成 OpenAI tool_calls 返回客户端（与 Runable / Coze 同一思路）。
TOOL_INSTRUCTION = """[工具调用协议]
你可以使用客户端声明的以下工具（由客户端执行，不是豆包内置工具）：
{tools}

调用规则：
1. 需要调用工具时，只输出一个 JSON 对象，不要输出 markdown 代码围栏或其它正文：
   {"tool_calls":[{"id":"call_<随机>","type":"function","function":{"name":"<工具名>","arguments":"<JSON 字符串形式的参数>"}}]}
2. arguments 必须是 JSON 编码后的字符串；一次可以调用多个工具，放进 tool_calls 数组。
3. 历史里的「工具调用：…」与「工具返回…」是之前轮次的调用和结果，可据此继续推理。
4. 不需要工具时直接正常回答纯文本，不要输出 tool_calls JSON。
"""

TOOL_BRIEF_MAX_CHARS = 6000
_CODE_FENCE = re.compile(r'```(?:json)?\s*([\s\S]*?)```', re.I)


def tool_names(tools: object) -> list[str]:
    """从 OpenAI `tools` / 旧式 `functions` 取出声明的工具名（去重、保序）。"""
    names: list[str] = []
    for tool in tools if isinstance(tools, (list, tuple)) else []:
        if not isinstance(tool, dict):
            continue
        fn = tool.get('function') if isinstance(tool.get('function'), dict) else tool
        name = str(fn.get('name') or '').strip()
        if name and name not in names:
            names.append(name)
    return names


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


def _normalize_call(raw: object) -> dict | None:
    if not isinstance(raw, dict):
        return None
    fn = raw.get('function') if isinstance(raw.get('function'), dict) else raw
    name = str(fn.get('name') or raw.get('name') or '').strip()
    if not name:
        return None
    arguments = fn.get('arguments', fn.get('parameters', raw.get('arguments')))
    if arguments is None:
        arguments = fn.get('input', {})
    if not isinstance(arguments, str):
        try:
            arguments = json.dumps(arguments, ensure_ascii=False)
        except (TypeError, ValueError):
            arguments = '{}'
    call_id = str(raw.get('id') or '').strip()
    if not call_id:
        call_id = 'call_' + uuid.uuid4().hex[:12]
    return {'id': call_id, 'type': 'function',
            'function': {'name': name, 'arguments': arguments}}


def _calls_from_json(obj: object, allowed: set[str] | None = None) -> list[dict]:
    raw_list: list = []
    if isinstance(obj, list):
        raw_list = obj
    elif isinstance(obj, dict):
        if isinstance(obj.get('tool_calls'), list):
            raw_list = obj['tool_calls']
        elif isinstance(obj.get('tool_call'), dict):
            raw_list = [obj['tool_call']]
        elif ('name' in obj and any(k in obj for k in (
                'arguments', 'parameters', 'input'))):
            raw_list = [obj]
    calls = [call for call in (_normalize_call(item) for item in raw_list)
             if call is not None]
    if allowed:
        calls = [call for call in calls
                 if call['function']['name'] in allowed]
    return calls


def parse_tool_calls(text: str, tool_names_declared: object = ()) -> list[dict]:
    """把模型正文解析成 OpenAI `tool_calls`；不是调用时返回空列表。

    优先认约定的 `{"tool_calls":[...]}` JSON（兼容 ```json 围栏与前后说明文字）；
    模型不按约定、改写成 `[tool_call] name(args)` / DSML 等文本形态时，兜底交给
    `server.tools.text_tools.parse_calls`（与 Trae / AStudio 共用同一还原层）。
    """
    raw = str(text or '').strip()
    if not raw:
        return []
    allowed = {str(name).strip() for name in tool_names_declared
               if str(name).strip()} \
        if isinstance(tool_names_declared, (list, tuple, set)) else set()
    candidates: list[str] = []
    for match in _CODE_FENCE.finditer(raw):
        candidates.append(match.group(1).strip())
    candidates.append(raw)
    for candidate in list(candidates):
        for opener, closer in (('{', '}'), ('[', ']')):
            start, end = candidate.find(opener), candidate.rfind(closer)
            if 0 <= start < end:
                candidates.append(candidate[start:end + 1])
    for candidate in candidates:
        if not candidate:
            continue
        try:
            obj = json.loads(candidate)
        except (TypeError, ValueError):
            continue
        calls = _calls_from_json(obj, allowed)
        if calls:
            return calls
    try:
        from ...tools import text_tools
        calls, _rest = text_tools.parse_calls(raw, tool_names_declared)
    except Exception:  # noqa: BLE001 —— 兜底解析失败就当纯文本
        calls = []
    return [call for call in (
        _normalize_call({'name': item.get('name'),
                         'arguments': item.get('arguments')})
        for item in calls if isinstance(item, dict)) if call is not None]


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
               tools: object = None) -> dict:
    """OpenAI 请求体 → 豆包 `/chat/completion` 请求体。

    与参考实现逐字段对齐（`internal/doubao/doubao.go:BuildBody`）。三个地方
    必须同时带同一个 `model_item_key`：`conversation_init_ext` /
    `model_config` / `aggregate_params`——只改其中一处，上游会按默认模型回答，
    或者直接报参数错误。

    `conversation_id` 非空表示**续写已有上游会话**：此时不再压平历史，只发
    最后一条 user 的文本（上游已有前几轮上下文），`need_create_conversation`
    置 False。这是解决「客户端重发全文 + 上游已有历史导致上下文翻倍」的关键。

    `tools` 非空时豆包没有原生 function calling，把工具清单压成提示词协议写进
    正文，收尾由 `StreamTranslator` 解析成 OpenAI `tool_calls`。
    """
    tool_list = [tool for tool in tools if isinstance(tool, dict)] \
        if isinstance(tools, (list, tuple)) else []
    instruction = ''
    if tool_list and tool_names(tool_list):
        instruction = TOOL_INSTRUCTION.replace('{tools}',
                                               tool_brief(tool_list))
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


class StreamTranslator:
    """豆包 SSE 事件 → OpenAI chunk / Chat Completion。

    用法：
      · 流式：`start()` 先发 role 帧，之后每个事件交给 `feed()`，流结束调
        `finish()`；
      · 非流式：照常 `feed()`，最后用 `completion()` 取聚合结果。
    """

    def __init__(self, model: str, usage: dict | None = None,
                 prompt_chars: int = 0, *,
                 tool_names: object = (),
                 buffer_tools: bool = False) -> None:
        self.model = model
        self.usage = usage if isinstance(usage, dict) else {}
        self.prompt_chars = max(0, int(prompt_chars or 0))
        self.id = f'chatcmpl-{uuid.uuid4().hex[:24]}'
        self.created = int(time.time())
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
        # 客户端声明了 tools：正文先缓冲，收尾再判定是不是约定的工具 JSON。
        self.tool_names = [str(name).strip() for name in (tool_names or ())
                           if str(name).strip()]
        self.buffer_tools = bool(buffer_tools)
        self._tool_calls: list[dict] = []
        self._finalized = False
        self._buffered_emitted = False

    # ── 状态 ────────────────────────────────────────────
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
        """收尾解析工具调用；可重复调用（流式与聚合路径共用）。"""
        if self._finalized:
            return
        self._finalized = True
        if self.buffer_tools:
            calls = parse_tool_calls(self.text, self.tool_names)
            if calls:
                self._tool_calls = calls
                self.finish_reason = 'tool_calls'
            elif not self.finish_reason:
                self.finish_reason = 'stop'
        elif not self.finish_reason:
            self.finish_reason = 'stop'

    def _append_snapshot(self, value: str) -> str:
        """`STREAM_CHUNK` 的正文去重：同一段文本的增量与累计快照都要兼容。

        上游会在同一条流里混用两种形状：`CHUNK_DELTA` 给增量片段，
        `STREAM_CHUNK` 的 `text_block.text` **也可能**是增量（实测多数模型），
        偶尔是「到目前为止的完整正文」。这里拿它和**已累计的正文**比对：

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
        current = self.text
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
        self._text.append(delta)
        return delta

    def _reasoning_delta(self, title: str) -> str:
        """思考标题去重；相邻标题之间补换行（参考实现 `emitReason`）。"""
        title = title.strip()
        if not title or title == self._last_title:
            return ''
        delta = ('\n' if self._last_title else '') + title
        self._last_title = title
        self._reasoning.append(delta)
        return delta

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
        completion = _estimate_tokens(len(self.text))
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
                self._text.append(text)
                if self.buffer_tools:
                    return []
                return [self._chunk({'content': text})]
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
                            if delta and not self.buffer_tools:
                                chunks.append(self._chunk({'content': delta}))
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
            # 只有没拿到正文时才用 brief 兜底：它是上游的**截断预览**
            # （约 100 字），不是完整答案；正常路径上正文已经发过，再发一遍
            # 会重复。因此有正文时绝不把它拼进来。
            if not self._text and self._brief:
                self._text.append(self._brief)
                if self.buffer_tools:
                    return []
                return [self._chunk({'content': self._brief})]
            # end_type=3 = 上游异常结束（限流 / 风控最常见）。此时既没有正文
            # 也没有 brief，继续当正常流结束会让客户端拿到一条空回复。
            if not self._text and end_type == 3:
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
        if self.buffer_tools and not self._buffered_emitted:
            self._buffered_emitted = True
            if self._tool_calls:
                out.append(self._chunk({'tool_calls': [
                    {'index': index, **call}
                    for index, call in enumerate(self._tool_calls)]}))
            elif self.text:
                out.append(self._chunk({'content': self.text}))
        out.append(self._chunk({}, self.finish_reason or 'stop'))
        out.append(self._chunk({}, usage=self.usage_dict()))
        return out

    def completion(self) -> dict:
        """非流式聚合结果（OpenAI Chat Completion）。"""
        self.finalize()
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
                'finish_reason': self.finish_reason or 'stop',
            }],
            'usage': self.usage_dict(),
        }
