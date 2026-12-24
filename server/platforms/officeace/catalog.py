"""OfficeAce（果办）模型目录。

上游 `GET /v2/models` 是标准 OpenAI 形状（`{object:"list", data:[{id,…}]}`），
但字段只有 `id` / `object` / `created` / `owned_by` / `status`：大多**没有
上下文长度、没有能力标记**，而且混着 chat / 图像 / 视频 / embedding / rerank、
router / test 占位（实测 28 条）。

所以这里做两件事：

  · **只列官方支持的**：官方桌面端 1.13.0 按内置白名单（`SEED_MODELS`）过滤，
    不依赖订阅面倍率表——倍率表里仍挂着已下线的 `glm-5.1` /
    `deepseek-v4-flash-0731`，实测分别回 404 `81009` / 401 `81003`，直接拿来
    当白名单会把调不通的模型列给用户。
  · 规格按 id 合并内置快照：上下文长度 / 输出上限 / 纯文本能力来自官方模型
    配置与 `/v2/models` 实测；倍率仍由订阅面 `/v1/model-token-rates` 回填。

`name` 上标倍率（`glm-5.3 · x0.79`）与 magpie 同口径：标的就是实际扣的，
x1 不标。归一化是**幂等**的，缓存回读不会把倍率叠两遍。
"""
from __future__ import annotations

import re

from . import constants as C

_RATE_SUFFIX = re.compile(r'\s*·\s*x[0-9]+(?:\.[0-9]+)?\s*$')
_REASONING_PREFIXES = ('deepseek-', 'deepseek/', 'glm-', 'pangu', 'qwen')


def _clean(value: object) -> str:
    return value.strip() if isinstance(value, str) else ''


def _seed_index() -> dict[str, dict]:
    return {str(m.get('id') or '').lower(): m for m in C.SEED_MODELS}


def _rate_of(raw: dict, known: dict) -> float | None:
    for key in ('rate', 'cost_coefficient', 'costCoefficient', 'credit_ratio'):
        value = raw.get(key)
        if isinstance(value, bool) or value is None:
            continue
        try:
            rate = float(value)
        except (TypeError, ValueError):
            continue
        if rate > 0:
            return rate
    rate = known.get('rate')
    try:
        return float(rate) if rate is not None else None
    except (TypeError, ValueError):
        return None


def _display_name(base: str, rate: float | None) -> str:
    text = _RATE_SUFFIX.sub('', _clean(base))
    if rate is None or abs(rate - 1.0) < 1e-9:
        return text
    pretty = f'{rate:g}'
    return f'{text} · x{pretty}'


def _row(raw: object, seed: dict[str, dict] | None = None) -> dict | None:
    if isinstance(raw, str):
        raw = {'id': raw}
    if not isinstance(raw, dict):
        return None
    model_id = _clean(raw.get('id') or raw.get('model_name')
                      or raw.get('model') or raw.get('name'))
    if not model_id:
        return None
    if str(raw.get('status') or '').strip().lower() == 'disabled':
        return None
    known = (seed or _seed_index()).get(model_id.lower(), {})
    rate = _rate_of(raw, known)
    base_name = (_clean(raw.get('name')) or _clean(known.get('name'))
                 or model_id)
    modalities = raw.get('modalities')
    if not isinstance(modalities, list) or not modalities:
        modalities = known.get('modalities') or ['text']
    lowered = model_id.lower()
    if isinstance(raw.get('reasoning'), bool):
        reasoning = bool(raw['reasoning'])
    elif isinstance(raw.get('supports_reasoning'), bool):
        reasoning = bool(raw['supports_reasoning'])
    else:
        reasoning = bool(known.get('reasoning')) or lowered.startswith(
            _REASONING_PREFIXES)
    context = raw.get('context_length') or raw.get('context_window') \
        or known.get('context_length') or 1_000_000
    max_tokens = raw.get('max_tokens') or raw.get('max_output_tokens') \
        or known.get('max_tokens') or 128_000
    return {
        'id': model_id,
        'name': _display_name(base_name, rate),
        'context_length': int(context or 0),
        'max_tokens': int(max_tokens or 0),
        'modalities': [str(x) for x in modalities],
        'reasoning': reasoning,
        'tool_call': bool(raw.get('tool_call', True)),
        'rate': rate,
        'type': 'chat',
    }


def normalize(models: object, *, allowed: set[str] | None = None) -> list[dict]:
    """统一成目录行（幂等）。

    `allowed` 非空时只保留其中的 id（大小写不敏感）——调用方用它实现「按可
    计费清单过滤」。
    """
    seed = _seed_index()
    want = {item.lower() for item in allowed} if allowed else None
    out: list[dict] = []
    seen: set[str] = set()
    for raw in models if isinstance(models, list) else []:
        row = _row(raw, seed)
        if row is None:
            continue
        key = row['id'].lower()
        if key in seen:
            continue
        if want is not None and key not in want:
            continue
        seen.add(key)
        out.append(row)
    return out


def from_gateway(payload: object, *, allowed: set[str] | None = None) -> list[dict]:
    """网关响应 → 目录行（`data` / `models` / 裸列表三种形状）。"""
    rows: list[object] = []
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        for key in ('data', 'models', 'items'):
            value = payload.get(key)
            if isinstance(value, list):
                rows.extend(value)
                break
    return normalize(rows, allowed=allowed)


def default_models() -> list[dict]:
    return normalize([dict(m) for m in C.SEED_MODELS])


def seed_ids() -> set[str]:
    return {str(m.get('id') or '').lower() for m in C.SEED_MODELS}