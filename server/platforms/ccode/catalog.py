"""CCode 模型目录归一化与离线兜底。

上游 `GET /v1/models` 条目形状（2026-11-28 free key 实测）：

    {
      "id": "glm-5.3", "display_name": "GLM 5.3",
      "context_window": 1048576, "max_output_tokens": 943718,
      "pricing": {"input": 1.4, "output": 4.4, "reasoning": 4.4,
                  "cache_read": 0.26, "cache_write": null},
      "capabilities": {
        "reasoning": {"modes": ["none", "effort"],
                      "efforts": ["low", "max"], "default": null}
      }
    }

free key 实测可能返回 `data: []` → `client.fetch_models` 返回空列表，
`GatewayAdapter` 自动退回 `constants.SEED_MODELS`（2026-12-03 快照，含
`-free` 孪生条目并标 `free: true`）。

归一化结果同时是内部缓存格式，因此必须**幂等**：`context_window` /
`contextWindow` / `limit.context` 与已归一化的 `context_length` 都认，
`capabilities.reasoning` 与已归一化的 `reasoning` + `thinking.levels` 也认。
"""
from __future__ import annotations

import copy
import math
import re

from . import constants as C

_FAMILY_RE = re.compile(r'^claude', re.I)
_OFF_EFFORTS = frozenset({'off', 'none', 'disabled'})


def _num(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _positive_int(value: object) -> int:
    number = _num(value)
    if number is None or number <= 0:
        return 0
    return int(number)


def _str_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        if isinstance(item, (str, int, float)) and not isinstance(item, bool):
            text = str(item).strip()
            if text:
                out.append(text)
    return out


def _first_num(*values: object) -> float:
    for value in values:
        number = _num(value)
        if number is not None:
            return number
    return 0.0


def _pricing(raw: dict) -> dict:
    node = raw.get('pricing') if isinstance(raw.get('pricing'), dict) else None
    cost = raw.get('cost') if isinstance(raw.get('cost'), dict) else None
    if node is None:
        node = cost if cost is not None else raw
    return {
        'input': _first_num(node.get('input'), node.get('prompt'),
                            node.get('input_per_million')),
        'output': _first_num(node.get('output'), node.get('completion'),
                             node.get('output_per_million')),
        'reasoning': _first_num(node.get('reasoning'),
                                node.get('reasoning_per_million')),
        'cache_read': _first_num(node.get('cache_read'), node.get('cacheRead')),
        'cache_write': _first_num(node.get('cache_write'),
                                  node.get('cacheWrite')),
    }


def _reasoning(raw: dict) -> tuple[bool, list[str], list[str], str]:
    caps = raw.get('capabilities') if isinstance(raw.get('capabilities'), dict) else {}
    node: object = None
    if 'reasoning' in caps:
        node = caps.get('reasoning')
    elif 'reasoning' in raw:
        node = raw.get('reasoning')
    elif 'supports_reasoning' in raw:
        node = raw.get('supports_reasoning')

    modes: list[str] = []
    efforts: list[str] = []
    default = ''
    if isinstance(node, dict):
        supports = bool(node.get('supported', True))
        modes = _str_list(node.get('modes'))
        efforts = _str_list(node.get('efforts'))
        default = str(node.get('default') or '').strip()
    elif node is not None:
        supports = bool(node)
    else:
        supports = False

    # 已归一化条目的 `thinking.levels` 也要能还原出档位，保证二次归一幂等。
    thinking = raw.get('thinking')
    if supports and not efforts and not modes and isinstance(thinking, dict):
        levels = _str_list(thinking.get('levels'))
        if levels:
            efforts = [x for x in levels if x.strip().lower() not in _OFF_EFFORTS]
            if any(x.strip().lower() in _OFF_EFFORTS for x in levels):
                modes = ['none', 'effort']
    return supports, modes, efforts, default


def _modalities(raw: dict) -> list[str]:
    mod = raw.get('modalities')
    if isinstance(mod, list) and mod:
        out = _str_list(mod)
        if out:
            return out
    if isinstance(mod, dict):
        for key in ('input', 'output'):
            node = mod.get(key)
            if isinstance(node, list) and node:
                out = _str_list(node)
                if out:
                    return out
            if isinstance(node, dict):
                out = [k for k, v in node.items() if v is True]
                if out:
                    return out
    caps = raw.get('capabilities') if isinstance(raw.get('capabilities'), dict) else {}
    node = caps.get('input')
    if isinstance(node, list) and node:
        out = _str_list(node)
        if out:
            return out
    if isinstance(node, dict):
        out = [k for k, v in node.items() if v is True]
        if out:
            return out
    vision = caps.get('vision')
    if not isinstance(vision, bool):
        vision = raw.get('vision')
    if not isinstance(vision, bool):
        vision = raw.get('attachment')
    return ['text', 'image'] if vision is True else ['text']


def _normalize_row(raw: object) -> dict | None:
    if not isinstance(raw, dict):
        return None
    model_id = str(raw.get('id') or raw.get('model')
                   or raw.get('name') or '').strip()
    if not model_id:
        return None
    name = str(raw.get('display_name') or raw.get('displayName')
               or raw.get('name') or model_id).strip() or model_id

    limit = raw.get('limit') if isinstance(raw.get('limit'), dict) else {}
    context = (_positive_int(raw.get('context_window'))
               or _positive_int(raw.get('contextWindow'))
               or _positive_int(raw.get('context_length'))
               or _positive_int(limit.get('context'))
               or C.FALLBACK_CONTEXT_TOKENS)
    output = (_positive_int(raw.get('max_output_tokens'))
              or _positive_int(raw.get('maxTokens'))
              or _positive_int(raw.get('max_tokens'))
              or _positive_int(limit.get('output'))
              or C.FALLBACK_OUTPUT_TOKENS)

    supports, modes, efforts, default = _reasoning(raw)
    thinking: dict | None = None
    existing = raw.get('thinking')
    if isinstance(existing, dict) and existing:
        thinking = dict(existing)
        levels = _str_list(existing.get('levels'))
        if levels:
            thinking['levels'] = levels
    elif supports and (efforts or modes):
        levels: list[str] = []
        lower_all = {x.lower() for x in (*modes, *efforts)}
        if lower_all & _OFF_EFFORTS:
            levels.append('none')
        for effort in efforts:
            if effort.lower() in _OFF_EFFORTS:
                continue
            if effort not in levels:
                levels.append(effort)
        if levels:
            thinking = {'levels': levels}

    tool_call = raw.get('tool_call')
    if not isinstance(tool_call, bool):
        tool_call = True
    pricing = _pricing(raw)
    free = bool(raw.get('free')) or model_id.lower().endswith('-free')
    out = {
        'id': model_id,
        'name': name,
        'context_length': context,
        'max_tokens': output,
        'modalities': _modalities(raw),
        'reasoning': supports,
        'tool_call': tool_call,
        'cost': pricing,
        'free': free,
        'family': 'anthropic' if _FAMILY_RE.search(model_id) else 'openai',
    }
    if thinking:
        out['thinking'] = thinking
    # `default` 保留给需要读默认档位的调用方（当前目录展示不直接用它）。
    if supports and default:
        out['reasoning_default'] = default
    return out


def normalize(models: object) -> list[dict]:
    """把任意来源的列表条目归一成内部结构（坏条目丢掉、按 id 去重）。"""
    out: list[dict] = []
    seen: set[str] = set()
    for raw in models if isinstance(models, list) else []:
        row = _normalize_row(raw)
        if row is None:
            continue
        key = row['id'].lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out


def default_models() -> list[dict]:
    return normalize([copy.deepcopy(m) for m in C.SEED_MODELS])
