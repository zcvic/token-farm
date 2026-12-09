"""MoBook 模型目录。

优先用 OpenAI 网关 `GET /models`（API Key）；拉不到时退回内置快照。
"""
from __future__ import annotations

from . import constants as C


def normalize(models: object) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for raw in models if isinstance(models, list) else []:
        if isinstance(raw, str):
            model_id = raw.strip()
            entry: dict = {'id': model_id}
        elif isinstance(raw, dict):
            model_id = str(raw.get('id') or raw.get('model') or '').strip()
            entry = dict(raw)
            entry['id'] = model_id
        else:
            continue
        if not model_id or model_id.lower() in seen:
            continue
        seen.add(model_id.lower())
        modalities = entry.get('modalities')
        if not isinstance(modalities, list) or not modalities:
            modalities = ['text']
        out.append({
            'id': model_id,
            'name': str(entry.get('name') or model_id),
            'context_length': int(entry.get('context_length')
                                  or entry.get('context_window') or 0),
            'max_tokens': int(entry.get('max_tokens') or 0),
            'modalities': [str(x) for x in modalities],
            'reasoning': bool(entry.get('reasoning')
                              or entry.get('supports_reasoning')),
            'type': 'chat',
        })
    return out


def default_models() -> list[dict]:
    return normalize([dict(m) for m in C.SEED_MODELS])
