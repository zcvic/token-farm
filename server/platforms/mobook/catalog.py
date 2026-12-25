"""MoBook 模型目录。

两路来源，按优先级：

  · **网页在售清单** `GET /modelgw/v1/model-show`（Cookie，`_tk`）：每个模型
    的展示名与计费倍率（`multiplier` = 每个 Token 扣多少墨滴）。这是平台真正
    公布的目录；
  · **模型网关** `GET /models`（API Key）：62 个 id，混着历史别名与已下架
    模型（`-l3` / `-unsafe` / 旧版本号），**不能**直接当目录下发。

内置快照 `constants.SEED_MODELS` 只在两路都拿不到时兜底。实时清单里出现、
快照里没有的新模型也会收进来（按默认窗口，倍率取实时的）。
"""
from __future__ import annotations

from . import constants as C

# 快照里没有的新模型用它兜底（桌面客户端生产配置的常见值）。
DEFAULT_CONTEXT = 262144
DEFAULT_MAX_TOKENS = 131072

# 目录外 id 的窗口校正（参考仓 mobook 0.9.3 的 CONTEXT_OVERRIDES）：这两个
# 从实时清单「show-all」带进来时网关不给数字 —— minimax-m4 实测
# prompt_tokens=1004010 且针尖召回正确 → 1000000；glm-5.4 实测 1007824 →
# 1048576（GLM 家族 1M 口径）。快照里也有同 id，这里覆盖的是「快照没命中」分支。
CONTEXT_OVERRIDES = {'minimax-m4': 1000000, 'glm-5.4': 1048576}


def _int(value: object, default: int = 0) -> int:
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def _rate(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _provider_map(provider_models: object) -> dict[str, dict]:
    """`openClawProviders.models` → id 小写索引的窗口 / 模态 / 思考元数据。"""
    rows = provider_models
    if isinstance(rows, dict):
        rows = rows.get('models')
    if not isinstance(rows, list):
        return {}
    out: dict[str, dict] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        model_id = str(row.get('id') or row.get('model') or '').strip()
        if not model_id:
            continue
        raw_input = row.get('input')
        if not isinstance(raw_input, list) or not raw_input:
            raw_input = row.get('modalities')
        out[model_id.lower()] = {
            'context_length': _int(row.get('contextWindow')
                                   or row.get('context_length')),
            'max_tokens': _int(row.get('maxTokens') or row.get('max_tokens')),
            'modalities': ([str(x) for x in raw_input]
                           if isinstance(raw_input, list) and raw_input
                           else []),
            'reasoning': bool(row.get('reasoning')
                              or row.get('supports_reasoning')),
        }
    return out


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
            'description': str(entry.get('description') or ''),
            'context_length': _int(entry.get('context_length')
                                   or entry.get('context_window')),
            'max_tokens': _int(entry.get('max_tokens')),
            'modalities': [str(x) for x in modalities],
            'reasoning': bool(entry.get('reasoning')
                              or entry.get('supports_reasoning')),
            'tool_call': entry.get('tool_call') is True,
            'multiplier': _rate(entry.get('multiplier')),
            'default': bool(entry.get('default') or entry.get('isDefault')),
            'type': 'chat',
        })
    return out


def default_models() -> list[dict]:
    return normalize([dict(m) for m in C.SEED_MODELS])


def curated(show: object,
            provider_models: object = None) -> list[dict]:
    """把网页在售清单叠到内置快照上。

    **在售清单非空时以它为准**（快照只提供上下文窗口 / 最大输出 / 模态）：

      · 清单里的模型才下发，快照里还留着、上游已经下架的（`deepseek-v3` /
        `deepseek-r1`）直接剔除 —— 它们只会在客户端选到时变成一句
        「当前选择的模型暂时无法使用」；
      · 清单里有、快照里没有的新模型按默认窗口追加，倍率取实时的；若账号的
        `openClawProviders.models` 带了这个 id 的窗口 / 模态 / 思考标记，
        优先用它（客户端 0.5.14 的 `/organization/getApiKeyConfigDetail` 下发）；
      · 清单为空（账号没 Cookie / 接口失败）时退回整张快照。

    顺序沿用快照，保证模型选择器的排列稳定；新模型追加在末尾。
    """
    live: dict[str, dict] = {}
    for row in show if isinstance(show, list) else []:
        if not isinstance(row, dict):
            continue
        model_id = str(row.get('id') or '').strip()
        if model_id:
            live[model_id.lower()] = row
    if not live:
        return default_models()
    provider = _provider_map(provider_models)

    merged: list[dict] = []
    seen: set[str] = set()
    for seed in C.SEED_MODELS:
        model_id = str(seed.get('id') or '').strip()
        if not model_id:
            continue
        seen.add(model_id.lower())
        meta = live.get(model_id.lower())
        if meta is None:
            continue
        entry = dict(seed)
        if meta.get('name'):
            entry['name'] = str(meta['name'])
        if meta.get('multiplier') is not None:
            entry['multiplier'] = meta['multiplier']
        if meta.get('description'):
            entry['description'] = str(meta['description'])
        if meta.get('default'):
            entry['default'] = True
        merged.append(entry)
    for model_id, meta in live.items():
        if model_id in seen:
            continue
        extra = provider.get(model_id, {})
        modalities = extra.get('modalities') or []
        merged.append({
            'id': str(meta.get('id') or '').strip(),
            'name': str(meta.get('name') or meta.get('id') or ''),
            'description': str(meta.get('description') or ''),
            'context_length': (CONTEXT_OVERRIDES.get(model_id)
                               or extra.get('context_length')
                               or DEFAULT_CONTEXT),
            'max_tokens': (extra.get('max_tokens')
                           or DEFAULT_MAX_TOKENS),
            'modalities': modalities or ['text'],
            'reasoning': bool(extra.get('reasoning')),
            'multiplier': meta.get('multiplier'),
            'default': bool(meta.get('default')),
        })
    return normalize(merged)
