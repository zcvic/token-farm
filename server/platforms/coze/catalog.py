"""Coze 模型目录。

上游 `POST /api/coze_claw/resource/get_model_list`（`{claw_id}`）返回
`data.models[]`，条目带 `name` / `display_name` / `selected` /
`consumption_multiplier`。`name` 就是 `select_model` 与对话认的线上名，不能自造。
`normalize` 同时接受原始条目与已归一条目（缓存回读幂等）。
"""
from __future__ import annotations

from . import constants as C


def _row(raw: object) -> dict | None:
    if not isinstance(raw, dict):
        return None
    # 已归一的条目（缓存回读）：带 id / name，没有上游原始字段。
    if raw.get('id') and raw.get('name') is not None and 'display_name' not in raw:
        model_id = str(raw.get('id') or '').strip()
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
        }
    model_id = str(raw.get('name') or raw.get('id') or '').strip()
    if not model_id:
        return None
    return {
        'id': model_id,
        'name': str(raw.get('display_name') or raw.get('name') or model_id),
        'context_length': int(raw.get('context_length')
                              or raw.get('context_window') or C.DEFAULT_CONTEXT),
        'max_tokens': int(raw.get('max_tokens')
                          or raw.get('max_output_tokens') or C.DEFAULT_OUTPUT),
        'modalities': ['text'],
        'reasoning': bool(raw.get('reasoning') or raw.get('support_thinking')),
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


def from_model_list(payload: object) -> list[dict]:
    data = payload.get('data') if isinstance(payload, dict) else None
    models = data.get('models') if isinstance(data, dict) else None
    return normalize(models if isinstance(models, list) else [])


def default_models() -> list[dict]:
    return normalize([dict(m) for m in C.SEED_MODELS])
