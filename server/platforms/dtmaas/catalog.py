"""DTMaaS 模型目录：字段归一、非对话过滤与限时免费标记。

规则与 `magpie-dtmaas-auth` 的 `normalizeModel` / `isChatModel` 对齐：
  · 上下文 / 输出上限按「网关行优先，公开目录兜底」；
  · `VISUAL_UNDERSTANDING` 类型或模型名命中 `VISION_NAME_RE` → 支持读图；
  · 推理标记按 `REASONING_NAME_RE` 推断；
  · 公开目录里 `free=true` 的模型标 `free` / `tag='限时免费'`；
  · 过滤音视频 / 决策 / 向量等非对话模型，兼容公开目录的协议声明。
"""
from __future__ import annotations

import math
import re
from datetime import datetime, timezone

from . import constants as C

_VISION_RE = re.compile(C.VISION_NAME_RE, re.I)
_REASONING_RE = re.compile(C.REASONING_NAME_RE, re.I)
_NON_CHAT_RE = re.compile(C.NON_CHAT_NAME_RE, re.I)
_CHAT_SERIES_RE = re.compile(C.CHAT_SERIES_RE, re.I)
_MODEL_ID_RE = re.compile(r'^[a-z0-9][a-z0-9._-]*$', re.I)


def _num(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number = float(text)
        except (TypeError, ValueError, OverflowError):
            return None
    else:
        return None
    return number if math.isfinite(number) else None


def _pick_num(obj: object, keys: tuple[str, ...]) -> float | None:
    if not isinstance(obj, dict):
        return None
    for key in keys:
        if key in obj and obj.get(key) is not None:
            return _num(obj.get(key))
    return None


def _first_text(*values: object) -> str:
    for value in values:
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return ''


def _release_date(row: dict) -> str:
    raw = row.get('created_at')
    if isinstance(raw, str):
        text = raw.strip()
        if re.match(r'^\d{4}-\d{2}-\d{2}', text):
            return text[:10]
    created = _num(row.get('created'))
    if created is not None and created > 0:
        try:
            return datetime.fromtimestamp(created, tz=timezone.utc).strftime(
                '%Y-%m-%d')
        except (OverflowError, OSError, ValueError):
            pass
    raw_date = row.get('release_date')
    if isinstance(raw_date, str) and re.match(r'^\d{4}-\d{2}-\d{2}',
                                               raw_date.strip()):
        return raw_date.strip()[:10]
    return ''


def is_chat_model(model_id: object, catalog_entry: object = None) -> bool:
    """该模型 id 是否可走 OpenAI 对话接口（端口自参考实现 `isChatModel`）。"""
    if not isinstance(model_id, str) or not _MODEL_ID_RE.match(model_id):
        return False
    if _NON_CHAT_RE.search(model_id):
        return False
    if isinstance(catalog_entry, dict):
        compat = catalog_entry.get('modelProtocolCompatibility')
        if isinstance(compat, dict):
            if compat.get('openai_chat_completions') is True:
                return True
            if (compat.get('openai_chat_completions') is False
                    and compat.get('System One') is True):
                return False
            any_protocol_enabled = any(v is True for v in compat.values())
            if (compat.get('openai_chat_completions') is False
                    and any_protocol_enabled):
                return False
        kind = str(catalog_entry.get('type') or '').upper()
        if kind in ('VIDEO_GENERATE', 'IMAGE_GENERATE', 'AUDIO_GENERATE'):
            return False
        if kind in ('TEXT_GENERATE', 'CODE_GENERATE',
                    'VISUAL_UNDERSTANDING'):
            return True
    return bool(_CHAT_SERIES_RE.search(model_id))


def normalize_model(row: object, catalog_entry: object = None, *,
                    is_free: bool = False) -> dict | None:
    """把一条上游模型行（可带公开目录条目）归一成内部结构。"""
    if not isinstance(row, dict) or row.get('id') is None:
        return None
    model_id = str(row.get('id')).strip()
    if not model_id:
        return None
    entry = catalog_entry if isinstance(catalog_entry, dict) else None

    ctx = _pick_num(row, ('max_input_tokens', 'context_length',
                          'context_window'))
    if ctx is None and entry is not None:
        ctx = _pick_num(entry, ('contextLength',))
    out_max = _pick_num(row, ('max_tokens', 'max_output_tokens',
                              'max_output'))
    if out_max is None and entry is not None:
        out_max = _pick_num(entry, ('maxCompletionTokens', 'maxTokens'))

    types: list[str] = []
    if entry is not None:
        raw_types = entry.get('typeList')
        if isinstance(raw_types, list):
            types = [str(item).upper() for item in raw_types
                     if item is not None]
        else:
            raw_type = entry.get('type')
            if raw_type is not None:
                types = [part.upper() for part in str(raw_type).split()]
                types = [part for part in types if part]
    declared = row.get('modalities')
    declared_image = (isinstance(declared, list)
                      and any(str(item).lower() == 'image'
                              for item in declared))
    supports_image = (
        declared_image
        or 'VISUAL_UNDERSTANDING' in types
        or bool(_VISION_RE.search(model_id))
        or bool(row.get('vision'))
    )
    supports_reasoning = (
        bool(row.get('reasoning'))
        or bool(row.get('supports_reasoning'))
        or bool(_REASONING_RE.search(model_id))
    )

    display_name = _first_text(
        row.get('display_name'),
        entry.get('displayName') if entry is not None else None,
        row.get('name'),
        model_id,
    )
    modalities = ['text'] + (['image'] if supports_image else [])
    tool_call = (True if row.get('tool_call') is None
                 else bool(row.get('tool_call')))

    free = bool(is_free or row.get('free'))
    raw_tag = str(row.get('tag') or '').strip()
    tag = C.FREE_TAG if free else (
        raw_tag if raw_tag and raw_tag != C.FREE_TAG else '')

    out: dict = {
        'id': model_id,
        'name': display_name,
        'context_length': int(ctx) if ctx is not None and ctx > 0 else 0,
        'max_tokens': int(out_max) if out_max is not None and out_max > 0
        else 0,
        'modalities': modalities,
        'reasoning': supports_reasoning,
        'tool_call': tool_call,
        'type': 'chat',
        'free': free,
    }
    if tag:
        out['tag'] = tag
    release_date = _release_date(row)
    if release_date:
        out['release_date'] = release_date
    return out


def normalize(models: object) -> list[dict]:
    """把任意来源的模型条目归一成内部结构（坏条目丢掉、去重）。"""
    rows: object = models
    if isinstance(models, dict):
        rows = models.get('data')
        if not isinstance(rows, list):
            rows = models.get('models')
    out: list[dict] = []
    seen: set[str] = set()
    for raw in rows if isinstance(rows, list) else []:
        row = normalize_model(raw)
        if row is None or row['id'].lower() in seen:
            continue
        seen.add(row['id'].lower())
        out.append(row)
    return out


def default_models() -> list[dict]:
    return normalize([dict(m) for m in C.SEED_MODELS])


__all__ = ['normalize', 'normalize_model', 'default_models',
           'is_chat_model']
