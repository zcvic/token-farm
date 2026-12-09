"""Runable 模型目录。

上游没有模型列表接口（`GET /api/models` 404），所以这里**只有内置快照**：
`/free` 档的三个 Claude 模型。参考实现也是硬编码这三个，Opus / Fable 付费，
收录进来只会让请求白跑 credits。
"""
from __future__ import annotations

from . import constants as C


def normalize(models: object) -> list[dict]:
    """把任意来源的模型条目归一成内部结构（坏条目丢掉）。"""
    out: list[dict] = []
    seen: set[str] = set()
    for raw in models if isinstance(models, list) else []:
        if not isinstance(raw, dict):
            continue
        model_id = str(raw.get('id') or raw.get('model') or '').strip()
        if not model_id or model_id.lower() in seen:
            continue
        seen.add(model_id.lower())
        modalities = raw.get('modalities')
        if not isinstance(modalities, list) or not modalities:
            modalities = ['text']
        out.append({
            'id': model_id,
            'name': str(raw.get('name') or model_id),
            'context_length': int(raw.get('context_length') or 0),
            'max_tokens': int(raw.get('max_tokens') or 0),
            'modalities': [str(x) for x in modalities],
            'reasoning': bool(raw.get('reasoning', True)),
            'type': 'chat',
        })
    return out


def default_models() -> list[dict]:
    return normalize([dict(m) for m in C.FREE_MODELS])
