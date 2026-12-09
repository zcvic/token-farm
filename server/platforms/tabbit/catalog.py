"""Tabbit 模型目录。

上游 `GET /proxy/v1/model_config/models` 的 `display_name` 就是模型 id（一次对话
的 `selected_model` 原样用它，不能自造）。`normalize` 同时接受上游原始条目与
已经归一过的条目，因此缓存回读是幂等的。
"""
from __future__ import annotations

from . import constants as C


def _clean(value: object) -> str:
    return str(value).strip() if isinstance(value, str) else ''


def _row(raw: object) -> dict | None:
    if not isinstance(raw, dict):
        return None
    # 已归一的条目（缓存回读）：直接带 id / name。
    if raw.get('id') and raw.get('name') is not None:
        model_id = _clean(raw.get('id'))
        if not model_id:
            return None
        modalities = raw.get('modalities')
        if not isinstance(modalities, list) or not modalities:
            modalities = ['text']
        return {
            'id': model_id,
            'name': str(raw.get('name') or model_id),
            'context_length': int(raw.get('context_length') or 0),
            'max_tokens': int(raw.get('max_tokens') or 0),
            'modalities': [str(x) for x in modalities],
            'reasoning': bool(raw.get('reasoning')),
            'tool_call': bool(raw.get('tool_call', False)),
            'type': 'chat',
        }
    # 上游原始条目：模型 id 是 display_name。
    model_id = _clean(raw.get('display_name'))
    if not model_id:
        return None
    image = bool(raw.get('supports_images'))
    return {
        'id': model_id,
        'name': model_id,
        'context_length': int(raw.get('context_length') or C.DEFAULT_CONTEXT),
        'max_tokens': int(raw.get('max_tokens') or C.DEFAULT_OUTPUT),
        'modalities': ['text', 'image'] if image else ['text'],
        'reasoning': bool(raw.get('support_thinking')),
        # Tabbit 的 tools 是服务端工具（浏览器 / 搜索），客户端工具用不了。
        'tool_call': False,
        'type': 'chat',
    }


def normalize(models: object) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for raw in models if isinstance(models, list) else []:
        if isinstance(raw, dict) and raw.get('hidden'):
            continue
        row = _row(raw)
        if row is None or row['id'].lower() in seen:
            continue
        seen.add(row['id'].lower())
        out.append(row)
    return out


def default_models() -> list[dict]:
    return normalize([dict(m) for m in C.SEED_MODELS])
