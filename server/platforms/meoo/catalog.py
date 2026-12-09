"""Meoo 模型目录。

上游 `GET {GATEWAY}/models` 实测两种形状：

  · OpenAI 的 `{data: [{id, name}]}`；
  · Meoo 自己的 `{models: ["id", …], defaultModel}`。

`from_gateway` 两种都吃，`normalize` 同时接受上游原始行与已经归一的条目，因此
缓存回读是幂等的。
"""
from __future__ import annotations

from . import constants as C


def _clean(value: object) -> str:
    return str(value).strip() if isinstance(value, str) else ''


def _row(raw: object) -> dict | None:
    if not isinstance(raw, dict):
        return None
    # 已归一的条目（缓存回读）：带 id / name、没有上游标记。
    if raw.get('id') and raw.get('name') is not None and raw.get('type') == 'chat':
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
            'tool_call': bool(raw.get('tool_call', True)),
            'type': 'chat',
        }
    model_id = _clean(raw.get('id') or raw.get('key'))
    if not model_id:
        return None
    modalities = raw.get('modalities')
    if not isinstance(modalities, list) or not modalities:
        modalities = ['text']
    return {
        'id': model_id,
        'name': str(raw.get('name') or raw.get('display_name') or model_id),
        'context_length': int(raw.get('context_length')
                              or raw.get('context_window') or C.DEFAULT_CONTEXT),
        'max_tokens': int(raw.get('max_tokens')
                          or raw.get('max_output_tokens') or C.DEFAULT_OUTPUT),
        'modalities': [str(x) for x in modalities],
        'reasoning': bool(raw.get('reasoning')),
        # 上游实测工具调用全部支持（qwen3.8-flash 一手验证）。
        'tool_call': bool(raw.get('tool_call', True)),
        'type': 'chat',
    }


def normalize(models: object) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for raw in models if isinstance(models, list) else []:
        row = _row(raw)
        if row is None or row['id'].lower() in seen:
            continue
        seen.add(row['id'].lower())
        out.append(row)
    return out


def from_gateway(payload: object) -> list[dict]:
    """把网关响应（两种形状）摊平成模型行。"""
    if not isinstance(payload, dict):
        return []
    rows: list[dict] = []
    data = payload.get('data')
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                rows.append(item)
            elif isinstance(item, str) and item.strip():
                rows.append({'id': item.strip()})
    for item in payload.get('models') if isinstance(payload.get('models'), list) else []:
        if isinstance(item, str) and item.strip():
            rows.append({'id': item.strip()})
    return normalize(rows)


def default_models() -> list[dict]:
    return normalize([dict(m) for m in C.SEED_MODELS])
