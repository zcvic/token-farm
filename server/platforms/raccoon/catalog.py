"""小浣熊模型目录的归一化与离线兜底。

在线目录由 `client.parse_catalog` 解析成内部结构后落库（`platforms.raccoon.models`）；
本模块负责：

  · 把缓存读回来的条目重新归一（旧版本缓存 / 手工改过的值都能容忍）；
  · 在线目录拿不到时退回 `constants.DEFAULT_MODELS`（新部署、目录接口失败）。
"""
from __future__ import annotations

from . import client
from . import constants as C


def _num(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _int(value: object) -> int:
    number = _num(value)
    return int(number) if number is not None else 0


def normalize(models: object) -> list[dict]:
    """把任意来源的条目归一成内部结构（坏条目丢掉、按 id 去重）。"""
    out: list[dict] = []
    seen: set[str] = set()
    for raw in models if isinstance(models, list) else []:
        if not isinstance(raw, dict):
            continue
        model_id = str(raw.get('id') or raw.get('name')
                       or raw.get('model_name') or '').strip()
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        tags = raw.get('tags')
        tags = client._tags_of({'tags': tags}) \
            if isinstance(tags, list) else []
        modalities = raw.get('modalities')
        if not isinstance(modalities, list) or not modalities:
            modalities = client._modalities_of(model_id, tags)
        visible = raw.get('visible')
        thinking = raw.get('thinking')
        if not isinstance(thinking, dict) or not thinking:
            # 兜底目录与上游结构一样把档位放在 `params.raccoon_thinking`；
            # 缓存里的内部结构则直接带 `thinking`。
            thinking = client._thinking_of(raw)
        status_raw = raw.get('billing_status')
        billing_status = status_raw if status_raw in (
            'normal', 'discount', 'limited_free') else ''
        ability = client._positive_int(raw.get('ability_level'))
        if ability is None:
            ability = 1
        effective = client._nonneg_num(raw.get('billing_effective_multiplier'))
        out.append({
            'id': model_id,
            'name': str(raw.get('name') or model_id),
            'description': str(raw.get('description') or ''),
            'context_length': _int(raw.get('context_length')
                                   or raw.get('context_window')),
            'max_tokens': _int(raw.get('max_tokens')),
            'ability_level': ability,
            'tags': tags,
            'visible': True if visible is None else bool(visible),
            'reasoning': bool(raw.get('reasoning')),
            'modalities': [str(item) for item in modalities],
            'tool_call': bool(raw.get('tool_call', True)),
            'billing_multiplier': client._nonneg_num(
                raw.get('billing_multiplier')),
            'billing_effective_multiplier': client._nonneg_num(
                raw.get('billing_effective_multiplier')),
            'billing_status': billing_status,
            'billing_status_note': client._text(
                raw.get('billing_status_note')),
            'billing_discounts': client._discounts_of(raw),
            'points_multiplier': client._nonneg_num(
                raw.get('points_multiplier')),
            'upgrade_pricing': client._tier_pricing_of(
                raw, 'upgrade_pricing', 'pro'),
            'free_pricing': client._tier_pricing_of(
                raw, 'free_pricing', 'free'),
            'reasoning_efforts': client._reasoning_efforts_of(raw),
            'brand_key': client._text(raw.get('brand_key')),
            'free': (effective == 0) if effective is not None
            else bool(raw.get('free')),
            'thinking': thinking,
        })
    return out


def default_models() -> list[dict]:
    """内置兜底目录（在线目录可用后会被覆盖）。

    `DEFAULT_MODELS` 已经是内部结构（`id` + 展示名 `name` + 长描述
    `description`），过一遍 `normalize` 只为统一补 `modalities` / 默认值，
    不再经 `parse_catalog` 翻译——旧翻译路径会把 `context_length` 丢掉。
    """
    return normalize([dict(model) for model in C.DEFAULT_MODELS])
