"""DuMate 网关严格请求体修形（对齐参考实现 `src/dumate-body-fix.js`）。

上游网关（尤其千帆 / tp.sdns 兼容后端）比 OpenAI 官方严格，真机 400：

  · `kimi-k31` → `tools.function.parameters.type must be "object"`；
  · `deepseek-v41-flash` / `qwen4-max` → `invalid_argument`；
  · 消息历史里的 `name` 超过 128 字符 → `string_above_max_length`。

这里只做「让它合法」的等价改写，不改语义、不删用户内容：

  · `tools[].function.parameters` 必须是 `{type: "object", properties: {...}}`；
    type 数组收敛成单值，布尔 / null schema 退化成空 object，内联本地
    `$ref`（`#/$defs/...` / `#/definitions/...`，带环守卫），删掉上游不认的
    `$schema` / `$id` / `$defs` / `definitions` / `examples` /
    `exclusiveMinimum` / `exclusiveMaximum`；
  · 消息里的 `name` 截断到 128（sha256 后缀，幂等）并去不可见字符；
    故意**不改**工具声明名（改名会让模型按新名调用、客户端按原名匹配）；
  · `tool_calls[].function.arguments` 必须是字符串；空 → `"{}"`；
  · `parallel_tool_calls` 删除；无工具时的 `tool_choice` 清理。

`apply(body)` 就地修改传入的顶层 dict（嵌套结构只在变化时替换成新对象，
不污染调用方共享的 messages / tools 子对象），返回 `{changed, dropped}`。
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

NAME_MAX = 128
_INVISIBLE = re.compile(
    '[\u0000-\u001f\u007f\u200b-\u200f\u202a-\u202e\u2060\ufeff]')
_ALLOWED_KINDS = ('string', 'number', 'boolean', 'object', 'array')
_DROP_SCHEMA_KEYS = (
    '$schema', '$id', '$defs', 'definitions', 'examples',
    'exclusiveMinimum', 'exclusiveMaximum',
)


def _json_kind(value: Any) -> str:
    if value is None:
        return 'null'
    if isinstance(value, bool):
        return 'boolean'
    if isinstance(value, (int, float)):
        return 'number'
    if isinstance(value, str):
        return 'string'
    if isinstance(value, list):
        return 'array'
    if isinstance(value, dict):
        return 'object'
    return 'string'


def fix_json_schema(schema: Any, depth: int = 0) -> dict[str, Any]:
    """递归修 JSON Schema，返回新对象。"""
    if depth > 12:
        return {'type': 'object', 'properties': {}}
    if schema is None or isinstance(schema, (bool, str, int, float)) \
            or not isinstance(schema, dict):
        return {'type': 'object', 'properties': {}}
    out: dict[str, Any] = dict(schema)

    if isinstance(out.get('type'), list):
        first = next((t for t in out['type']
                      if isinstance(t, str) and t != 'null'), None)
        if isinstance(first, str):
            out['type'] = first
        elif 'null' in out['type']:
            out['type'] = 'null'
        else:
            out['type'] = 'object'
    if not isinstance(out.get('type'), str) or not out.get('type'):
        combo = next(
            (k for k in ('anyOf', 'oneOf', 'allOf')
             if isinstance(out.get(k), list) and out[k]), None)
        if out.get('properties') or out.get('required'):
            out['type'] = 'object'
        elif 'items' in out:
            out['type'] = 'array'
        elif combo:
            out.pop('type', None)
        elif 'enum' in out or 'const' in out:
            vals = out['enum'] if isinstance(out.get('enum'), list) \
                else [out.get('const')]
            kinds: list[str] = []
            for value in vals:
                kind = _json_kind(value)
                if kind in _ALLOWED_KINDS and kind not in kinds:
                    kinds.append(kind)
            if len(kinds) == 1:
                out['type'] = kinds[0]
            else:
                out.pop('type', None)
        else:
            out['type'] = 'string'

    props = out.get('properties')
    if isinstance(props, dict):
        out['properties'] = {
            key: fix_json_schema(value, depth + 1)
            for key, value in props.items()
        }
    elif out.get('type') == 'object':
        out['properties'] = {}
    else:
        out.pop('properties', None)

    if 'items' in out:
        items = out['items']
        if isinstance(items, list):
            out['items'] = [fix_json_schema(item, depth + 1)
                            for item in items]
        else:
            out['items'] = fix_json_schema(items, depth + 1)

    for key in ('anyOf', 'oneOf', 'allOf'):
        if key not in out:
            continue
        if isinstance(out[key], list):
            out[key] = [fix_json_schema(item, depth + 1)
                        for item in out[key]]
        else:
            out.pop(key, None)

    if 'required' in out:
        raw_required = out['required']
        req = ([item for item in raw_required if isinstance(item, str)]
               if isinstance(raw_required, list) else [])
        props = out.get('properties')
        if isinstance(props, dict):
            declared = list(props.keys())
            if out.get('additionalProperties') is False or not declared:
                req = [key for key in req if key in declared]
        if req:
            out['required'] = req
        else:
            out.pop('required', None)

    for key in _DROP_SCHEMA_KEYS:
        out.pop(key, None)
    return out


def inline_local_refs(schema: Any) -> Any:
    """内联本地 `$ref`（`#/$defs/...` / `#/definitions/...`），带环守卫。"""
    if not isinstance(schema, dict):
        return schema
    defs: dict[str, Any] = {}
    if isinstance(schema.get('$defs'), dict):
        defs.update(schema['$defs'])
    if isinstance(schema.get('definitions'), dict):
        defs.update(schema['definitions'])

    def resolve(ref: Any) -> Any:
        if not isinstance(ref, str):
            return None
        match = re.match(r'^#/(?:\$defs|definitions)/(.+)$', ref)
        if not match:
            return None
        segs = [seg.replace('~1', '/').replace('~0', '~')
                for seg in match.group(1).split('/')]
        cur: Any = defs
        for seg in segs:
            if not isinstance(cur, dict) or seg not in cur:
                return None
            cur = cur[seg]
        return cur

    def walk(node: Any, seen: set[str]) -> Any:
        if isinstance(node, list):
            return [walk(item, seen) for item in node]
        if not isinstance(node, dict):
            return node
        ref = node.get('$ref')
        if isinstance(ref, str):
            rest = {key: value for key, value in node.items() if key != '$ref'}
            walked_rest = walk(rest, seen)
            if ref in seen:
                return walked_rest
            target = resolve(ref)
            if isinstance(target, dict):
                resolved = walk(target, seen | {ref})
                if isinstance(resolved, dict) and isinstance(walked_rest, dict):
                    return {**resolved, **walked_rest}
            return walked_rest
        return {key: walk(value, seen) for key, value in node.items()}

    return walk(schema, set())


def _clean_tool_name(raw: Any) -> str:
    if not isinstance(raw, str):
        return ''
    return raw if raw.strip() else ''


def fix_tool(tool: Any) -> dict[str, Any] | None:
    """修单个 tool；返回 None 表示无法修（无名 / 非对象），调用方丢弃。"""
    if not isinstance(tool, dict):
        return None
    raw_fn = tool.get('function')
    if isinstance(raw_fn, dict):
        fn: dict[str, Any] = dict(raw_fn)
    elif isinstance(tool.get('name'), str):
        # 扁平形状 {type:"function", name, description, parameters} → 嵌套
        fn = {'name': tool['name']}
        for key in ('description', 'parameters', 'strict'):
            if key in tool:
                fn[key] = tool[key]
    else:
        return None
    name = _clean_tool_name(fn.get('name'))
    if not name:
        return None
    fn['name'] = name
    if 'description' in fn and not isinstance(fn['description'], str):
        fn['description'] = str(fn['description'])
    fixed = fix_json_schema(inline_local_refs(fn.get('parameters')))
    fixed['type'] = 'object'
    if not isinstance(fixed.get('properties'), dict):
        fixed['properties'] = {}
    if not fixed['properties']:
        for key in ('anyOf', 'oneOf', 'allOf'):
            branches = [
                branch for branch in (fixed.get(key)
                                      if isinstance(fixed.get(key), list) else [])
                if isinstance(branch, dict)
                and isinstance(branch.get('properties'), dict)
                and branch['properties']
            ]
            if not branches:
                continue
            merged: dict[str, Any] = {}
            for branch in branches:
                for prop_key, prop_value in branch['properties'].items():
                    merged[prop_key] = prop_value
            fixed['properties'] = merged
            if key == 'allOf' and not fixed.get('required'):
                req: list[str] = []
                for branch in branches:
                    raw_req = branch.get('required')
                    if not isinstance(raw_req, list):
                        continue
                    for item in raw_req:
                        if (isinstance(item, str) and item in merged
                                and item not in req):
                            req.append(item)
                if req:
                    fixed['required'] = req
            break
    fn['parameters'] = fixed
    if 'strict' in fn and not isinstance(fn['strict'], bool):
        fn.pop('strict', None)
    return {'type': 'function', 'function': fn}


def fix_tool_call(tc: Any) -> Any:
    """修 `tool_calls[].function.arguments`（必须是字符串；空 → "{}"）。"""
    if not isinstance(tc, dict):
        return tc
    fn = tc.get('function')
    if not isinstance(fn, dict):
        return tc
    args = fn.get('arguments')
    if isinstance(args, str):
        if not args.strip():
            return {**tc, 'function': {**fn, 'arguments': '{}'}}
        return tc
    if args is None:
        return {**tc, 'function': {**fn, 'arguments': '{}'}}
    try:
        text = json.dumps(args, ensure_ascii=False, separators=(',', ':'),
                          allow_nan=False)
    except (TypeError, ValueError):
        text = '{}'
    return {**tc, 'function': {**fn, 'arguments': text}}


def clamp_name(value: Any) -> str | None:
    """单个 name：去不可见字符；超 128 截断并带 sha256 8 位后缀（幂等）。"""
    if not isinstance(value, str):
        return None
    cleaned = _INVISIBLE.sub('', value)
    if not cleaned:
        return None
    if len(cleaned) <= NAME_MAX:
        return cleaned if cleaned != value else None
    digest = hashlib.sha256(cleaned.encode('utf-8')).hexdigest()[:8]
    keep = NAME_MAX - 8 - 1
    return f'{cleaned[:keep]}_{digest}'


def clamp_body_names(body: Any) -> dict[str, Any]:
    """归一请求体里所有消息侧 `name` 位置。返回 `{changed, clamped}`。

    故意不动 `tools[].function.name` / `tool_choice.function.name`——声明目录
    改名会让模型按新名调用、客户端按原名匹配 → 工具失灵。
    """
    if not isinstance(body, dict):
        return {'changed': False, 'clamped': 0}
    clamped = 0

    def apply_holder(holder: Any, key: str = 'name') -> Any:
        nonlocal clamped
        if not isinstance(holder, dict):
            return holder
        next_name = clamp_name(holder.get(key))
        if next_name is None:
            return holder
        copied = dict(holder)
        copied[key] = next_name
        clamped += 1
        return copied

    def walk_content(content: Any) -> Any:
        if not isinstance(content, list):
            return content
        changed = False
        out = []
        for part in content:
            if isinstance(part, dict):
                new_part = apply_holder(part)
                if new_part is not part:
                    changed = True
                out.append(new_part)
            else:
                out.append(part)
        return out if changed else content

    def walk_message(message: Any) -> Any:
        if not isinstance(message, dict):
            return message
        cur = apply_holder(message)
        tcs = cur.get('tool_calls')
        if isinstance(tcs, list):
            new_tcs = []
            tcs_changed = False
            for tc in tcs:
                if isinstance(tc, dict) and isinstance(tc.get('function'), dict):
                    fn = tc['function']
                    new_fn = apply_holder(fn)
                    if new_fn is not fn:
                        tcs_changed = True
                        new_tcs.append({**tc, 'function': new_fn})
                    else:
                        new_tcs.append(tc)
                else:
                    new_tcs.append(tc)
            if tcs_changed:
                cur = {**cur, 'tool_calls': new_tcs}
        new_content = walk_content(cur.get('content'))
        if new_content is not cur.get('content'):
            cur = {**cur, 'content': new_content}
        return cur

    if isinstance(body.get('messages'), list):
        new_messages = [walk_message(m) for m in body['messages']]
        if any(new is not old
               for new, old in zip(new_messages, body['messages'])):
            body['messages'] = new_messages
    if isinstance(body.get('input'), list):
        new_input = []
        input_changed = False
        for item in body['input']:
            if not isinstance(item, dict):
                new_input.append(item)
                continue
            cur = apply_holder(item)
            new_content = walk_content(cur.get('content'))
            if new_content is not cur.get('content'):
                cur = {**cur, 'content': new_content}
            if cur is not item:
                input_changed = True
            new_input.append(cur)
        if input_changed:
            body['input'] = new_input
    return {'changed': clamped > 0, 'clamped': clamped}


def _dropped_name(tool: Any) -> Any:
    if isinstance(tool, dict):
        fn = tool.get('function')
        if isinstance(fn, dict) and fn.get('name'):
            return fn.get('name')
        if tool.get('name'):
            return tool.get('name')
    return '<unnamed>'


def apply(body: Any) -> dict[str, Any]:
    """原地修一个 OpenAI 形状请求体。返回 `{changed, dropped}`。"""
    result: dict[str, Any] = {'changed': False, 'dropped': []}
    if not isinstance(body, dict):
        return result
    dropped: list[Any] = result['dropped']
    changed = False

    # ① tools：空数组 / 非数组删掉；逐工具修；重复名丢弃
    if 'tools' in body:
        tools = body.get('tools')
        if not isinstance(tools, list) or not tools:
            body.pop('tools', None)
            changed = True
        else:
            fixed_tools: list[dict[str, Any]] = []
            seen_names: set[str] = set()
            for tool in tools:
                fixed = fix_tool(tool)
                if fixed is None:
                    dropped.append(_dropped_name(tool))
                    continue
                name = fixed['function']['name']
                if name in seen_names:
                    dropped.append(name)
                    continue
                seen_names.add(name)
                fixed_tools.append(fixed)
            if not fixed_tools:
                body.pop('tools', None)
                changed = True
            elif fixed_tools != tools:
                body['tools'] = fixed_tools
                changed = True

    # ② tool_choice：无工具时删对象 / required；指向不存在工具时删
    if 'tool_choice' in body:
        tc = body.get('tool_choice')
        tools = body.get('tools')
        has_tools = isinstance(tools, list) and len(tools) > 0
        if isinstance(tc, str):
            if not has_tools and tc == 'required':
                body.pop('tool_choice', None)
                changed = True
        elif not isinstance(tc, dict) or not has_tools:
            body.pop('tool_choice', None)
            changed = True
        else:
            flat = not tc.get('function') and isinstance(tc.get('name'), str)
            if flat:
                target = tc.get('name')
            else:
                fn = tc.get('function')
                target = fn.get('name') if isinstance(fn, dict) else None
            exists = isinstance(target, str) and any(
                isinstance(tool, dict)
                and isinstance(tool.get('function'), dict)
                and tool['function'].get('name') == target
                for tool in tools)
            if not exists:
                body.pop('tool_choice', None)
                changed = True

    # ③ messages：tool_calls.arguments 转字符串；纯工具 assistant 轮 content:null
    if isinstance(body.get('messages'), list):
        messages = []
        messages_changed = False
        for message in body['messages']:
            if not isinstance(message, dict):
                messages.append(message)
                continue
            nxt = message
            # 搭子上游不认 OpenAI 的 developer 角色（400 unknown role developer），
            # 与 workbuddy / traework 通道一致，等价归一为 system。
            if nxt.get('role') == 'developer':
                nxt = {**nxt, 'role': 'system'}
            tcs = nxt.get('tool_calls')
            if isinstance(tcs, list) and tcs:
                fixed_tcs = [fix_tool_call(tc) for tc in tcs]
                if fixed_tcs != tcs:
                    nxt = {**nxt, 'tool_calls': fixed_tcs}
                content = nxt.get('content')
                if ('content' not in nxt or content is None
                        or content == ''):
                    if content is not None:
                        nxt = {**nxt, 'content': None}
            if nxt is not message:
                messages_changed = True
            messages.append(nxt)
        if messages_changed:
            body['messages'] = messages
            changed = True

    # ④ parallel_tool_calls 这些后端不认
    if 'parallel_tool_calls' in body:
        body.pop('parallel_tool_calls', None)
        changed = True

    # ⑤ 消息侧 name 128 上限
    if clamp_body_names(body)['changed']:
        changed = True

    result['changed'] = changed
    return result


__all__ = [
    'NAME_MAX', 'apply', 'fix_json_schema', 'inline_local_refs',
    'fix_tool', 'fix_tool_call', 'clamp_name', 'clamp_body_names',
]
