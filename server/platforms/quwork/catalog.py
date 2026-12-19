"""QuWork 模型目录。

上游 `GET {MODEL_BASE}/models` 是标准 OpenAI 形状（`{data: [{id, …}]}`），
但字段很少：通常只有 `id` / `owned_by`。上下文、输出上限与是否支持图片
取自客户端缓存（内置快照 `constants.SEED_MODELS`），所以这里做的是
**按 id 合并**：上游决定「有哪些」，内置表补齐「每一项的规格」。

拉不到时整份回落内置表（与 BAILU / Meoo 同口径）。
"""
from __future__ import annotations

import re

from . import constants as C

# 内置表之外的模型：靠名字猜视觉能力（与 BAILU 同一套正则）。
_VISION = re.compile(r'vision|vl\b|omni|image|multimodal', re.I)


def _seed_index() -> dict[str, dict]:
    return {str(m.get('id') or '').lower(): m for m in C.SEED_MODELS}


def _clean(value: object) -> str:
    return value.strip() if isinstance(value, str) else ''


def _row(raw: object, seed: dict[str, dict] | None = None) -> dict | None:
    if not isinstance(raw, dict):
        return None
    model_id = _clean(raw.get('id') or raw.get('name'))
    if not model_id:
        return None
    known = (seed or _seed_index()).get(model_id.lower(), {})
    modalities = raw.get('modalities')
    if not isinstance(modalities, list) or not modalities:
        modalities = known.get('modalities')
    if not isinstance(modalities, list) or not modalities:
        modalities = ['text', 'image'] if _VISION.search(model_id) else ['text']
    context = raw.get('context_length') or raw.get('context_window') \
        or known.get('context_length') or 0
    max_tokens = raw.get('max_tokens') or raw.get('max_output_tokens') \
        or known.get('max_tokens') or 0
    if isinstance(raw.get('reasoning'), bool):
        reasoning = bool(raw['reasoning'])
    elif isinstance(raw.get('supports_reasoning'), bool):
        reasoning = bool(raw['supports_reasoning'])
    else:
        # 客户端只对 deepseek / glm / qwen 声明可调档位。
        lowered = model_id.lower()
        reasoning = (bool(known.get('reasoning'))
                     or lowered.startswith(C.THINKING_PREFIXES))
    return {
        'id': model_id,
        'name': str(raw.get('name') or known.get('name') or model_id),
        'context_length': int(context or 0),
        'max_tokens': int(max_tokens or 0),
        'modalities': [str(x) for x in modalities],
        'reasoning': reasoning,
        # 实测工具调用可用（dsh-connect-quwork 的 accept 用例）。
        'tool_call': bool(raw.get('tool_call', True)),
        'type': 'chat',
    }


def normalize(models: object) -> list[dict]:
    """把上游行 / 已归一条目 / 裸 id 统一成目录行（幂等，缓存回读安全）。"""
    seed = _seed_index()
    out: list[dict] = []
    seen: set[str] = set()
    for raw in models if isinstance(models, list) else []:
        row = _row(raw, seed)
        if row is None or row['id'].lower() in seen:
            continue
        seen.add(row['id'].lower())
        out.append(row)
    return out


def from_gateway(payload: object) -> list[dict]:
    """把网关响应（`{data:[…]}` / `{models:[…]}` 两种形状）摊平成模型行。"""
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
        elif isinstance(item, dict):
            rows.append(item)
    return normalize(rows)


def default_models() -> list[dict]:
    return normalize([dict(m) for m in C.SEED_MODELS])