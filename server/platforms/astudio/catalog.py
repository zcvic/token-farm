"""AStudio 模型目录。

上游 `GET /api/v1/model-manager/models` 返回 `{data: {models: [...]}}`，条目带
`slug` / `display_name` / `context_window` / `max_output_tokens` /
`input_modalities` / `supported_reasoning_levels` / `visibility` /
`supported_in_api`。目录滞后时用 `EXTRA_CATALOG` 补位（已被目录明确隐藏的不补）。
"""
from __future__ import annotations

from . import constants as C


def _row(raw: object) -> dict | None:
    if not isinstance(raw, dict):
        return None
    if raw.get('visibility') == 'hidden' or raw.get('supported_in_api') is False:
        return None
    # 已归一的条目（缓存回读）：带 id/name、没有 slug。
    if raw.get('id') and raw.get('name') is not None and not raw.get('slug'):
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
            'tool_call': bool(raw.get('tool_call', False)),
            'type': 'chat',
        }
    model_id = str(raw.get('slug') or raw.get('id') or '').strip()
    if not model_id:
        return None
    modalities = raw.get('input_modalities')
    if not isinstance(modalities, list) or not modalities:
        modalities = ['text']
    efforts = raw.get('supported_reasoning_levels')
    reasoning = isinstance(efforts, list) and any(
        isinstance(level, dict) and level.get('effort') not in (None, '', 'none')
        for level in efforts)
    return {
        'id': model_id,
        'name': str(raw.get('display_name') or raw.get('name') or model_id),
        'context_length': int(raw.get('context_window')
                              or raw.get('context_length') or C.DEFAULT_CONTEXT),
        'max_tokens': int(raw.get('max_output_tokens')
                          or raw.get('max_tokens') or C.DEFAULT_OUTPUT),
        'modalities': [str(x) for x in modalities],
        'reasoning': reasoning,
        # 本仓库的 chat 层不做工具翻译，别声称支持客户端工具。
        'tool_call': False,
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


def from_catalog(payload: object) -> list[dict]:
    """从 `{data: {models: [...]}}` 取条目，并补上 EXTRA_CATALOG 里缺位的模型。"""
    data = payload.get('data') if isinstance(payload, dict) else None
    models = data.get('models') if isinstance(data, dict) else None
    models = models if isinstance(models, list) else []
    slugs = {str(m.get('slug') or '').lower() for m in models
             if isinstance(m, dict)}
    merged = list(models)
    for extra in C.EXTRA_CATALOG:
        if str(extra.get('slug') or '').lower() not in slugs:
            merged.append(dict(extra))
    return normalize(merged)


def default_models() -> list[dict]:
    return normalize([dict(m) for m in C.SEED_MODELS])
