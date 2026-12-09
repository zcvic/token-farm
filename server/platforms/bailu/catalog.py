"""BAILU 模型目录。

上游 `GET /openapi/v1/models` 拉不到时用内置快照（`constants.SEED_MODELS`）。
vision 判定沿用参考实现的正则：`/vision|vl\\b|omni|2\\.(?:8|9)/i`。
"""
from __future__ import annotations

import re

from . import constants as C

_VISION = re.compile(r'vision|vl\b|omni|2\.(?:8|9)', re.I)


def _norm_row(raw: object) -> dict | None:
    if not isinstance(raw, dict):
        return None
    model_id = str(raw.get('id') or raw.get('name') or '').strip()
    name = str(raw.get('name') or model_id)
    context = int(raw.get('context_length')
                  or raw.get('context_window') or 0)
    max_tokens = int(raw.get('max_tokens') or 0)
    reasoning = bool(raw.get('reasoning')
                     or raw.get('supports_reasoning'))
    if not model_id:
        return None
    modalities = ['text']
    if _VISION.search(model_id):
        modalities.append('image')
    return {
        'id': model_id,
        'name': name,
        'context_length': context,
        'max_tokens': max_tokens,
        'modalities': modalities,
        'reasoning': reasoning,
        'type': 'chat',
    }


def normalize(models: object) -> list[dict]:
    """把任意来源的模型条目归一成内部结构（坏条目丢掉、去重）。"""
    out: list[dict] = []
    seen: set[str] = set()
    for raw in models if isinstance(models, list) else []:
        row = _norm_row(raw)
        if row is None or row['id'].lower() in seen:
            continue
        seen.add(row['id'].lower())
        out.append(row)
    return out


def default_models() -> list[dict]:
    return normalize([dict(m) for m in C.SEED_MODELS])
