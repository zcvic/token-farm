"""LobsterAI（网易有道龙虾）模型目录。

上游 `GET /api/models/available`（Bearer，可带 `keyfrom`）返回：

    {"code": 0, "data": [{"modelId": "deepseek-flash",
                          "modelName": "DeepSeek-V4.1-Flash",
                          "provider": ..., "apiFormat": "openai",
                          "accessible": true,
                          "contextWindow": 400000,
                          "contextWindowOptions": [131072, 400000],
                          "maxTokens": 32768,
                          "costMultiplier": 0.05,
                          "supportsImage": true, "supportsVideo": false,
                          "supportsThinking": true, "supportsToolCalling": true,
                          "requestCapabilities": ["thinking-level-control-v1", ...],
                          "thinkingConfig": {"options": [{"level": "off",
                                                          "openclawLevel": "off"}],
                                             "defaultLevel": "high"},
                          "limitedFreeActive": false,
                          "description": ...}]}

归一规则（与 Magpie `infoFromServerModel` 一致）：

  · `accessible === false` 与虚拟模型（`yd-fast` / `yd-ultra`）不进名单；
  · 上下文取 `contextWindowOptions` 最大值，否则 `contextWindow`，否则内置
    快照；Kimi K3（id 归一 `kimik3` / `kimik3youdaoinner`）固定 1,048,576；
  · 输出取 `maxTokens`（K3 固定 1,048,576）；
  · `rate` 是积分倍率（`costMultiplier`）；`limitedFreeActive=true` 标记免费
    且不显示倍率；
  · `thinking` 归一成 `{options, defaultLevel}`（无 thinkingConfig 时用快照）。

目录拉不到时用 `SEED_MODELS` 兜底。
"""
from __future__ import annotations

import re

from . import constants as C

__all__ = ['normalize', 'from_catalog', 'default_models', 'model_info',
           'remember_models', 'is_kimi_k3', 'resolve_thinking_level']

# 进程内记忆：模型 → 归一后的行（快照起步，目录拉到后覆盖）。
_known: dict[str, dict] = {m['id']: dict(m) for m in C.SEED_MODELS}


def _int(value: object, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _num(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def normalize_model_id(raw: object) -> str:
    """id 归一：小写 + 去非字母数字（`kimi-k3` / `kimiK3` → `kimik3`）。"""
    return re.sub(r'[^a-z0-9]', '', str(raw or '').strip().lower())


# 虚拟模型在归一之后的名字（`yd-fast` → `ydfast`）。直接拿 `C.VIRTUAL_MODELS`
# 和归一后的 id 比较会永远不相等——那是个静默 bug：虚拟模型会漏进对话目录。
_VIRTUAL_IDS = frozenset(normalize_model_id(name) for name in C.VIRTUAL_MODELS)


def is_kimi_k3(model_id: str) -> bool:
    return normalize_model_id(model_id) in ('kimik3', 'kimik3youdaoinner')


def _normalize_thinking(raw: object) -> dict | None:
    """`thinkingConfig` → `{options, defaultLevel}`；不合法返回 None。"""
    if not isinstance(raw, dict):
        return None
    options: list[dict] = []
    for option in raw.get('options') if isinstance(raw.get('options'), list) else []:
        if not isinstance(option, dict):
            continue
        level = str(option.get('level') or '').strip()
        claw = str(option.get('openclawLevel') or '').strip()
        if level and claw:
            options.append({'level': level, 'openclawLevel': claw})
    if not options:
        return None
    default = str(raw.get('defaultLevel') or '').strip()
    if default and not any(o['level'] == default for o in options):
        default = ''
    if not default:
        default = next((o['level'] for o in options if o['level'] != 'off'),
                       options[0]['level'])
    return {'options': options, 'defaultLevel': default}


def resolve_thinking_level(thinking: dict | None, requested: object) -> str | None:
    """请求的思考档位 → 模型支持的 `level`（Magpie `resolveThinkingLevel`）。"""
    if not thinking:
        return None
    options = thinking.get('options') or []
    wanted = str(requested or '').strip().lower()
    if wanted in ('none', 'off'):
        return next((o['level'] for o in options if o['level'] == 'off'), 'off')
    if wanted:
        by_level = next((o['level'] for o in options
                         if o['level'].lower() == wanted), None)
        if by_level:
            return by_level
        by_claw = next((o['level'] for o in options
                        if str(o.get('openclawLevel') or '').lower() == wanted), None)
        if by_claw:
            return by_claw
    default = thinking.get('defaultLevel')
    if default:
        return default
    return next((o['level'] for o in options if o['level'] != 'off'),
                options[0]['level'] if options else None)


def _modalities(raw: dict, *, supports_image: bool, supports_video: bool) -> list[str]:
    out = ['text']
    if supports_image:
        out.append('image')
    if supports_video:
        out.append('video')
    return out


def _row(raw: object) -> dict | None:
    if not isinstance(raw, dict):
        return None
    # 已归一的条目（缓存回读 / SEED_MODELS）：带 id、没有 modelId。
    if raw.get('id') and not raw.get('modelId'):
        model_id = str(raw.get('id') or '').strip()
        if not model_id or normalize_model_id(model_id) in _VIRTUAL_IDS:
            return None
        thinking = raw.get('thinking')
        if not isinstance(thinking, dict):
            thinking = None
        rate = _num(raw.get('rate'))
        return {
            'id': model_id,
            'name': str(raw.get('name') or model_id),
            'context_length': _int(raw.get('context_length')
                                   or raw.get('context_window'), C.DEFAULT_CONTEXT),
            'max_tokens': _int(raw.get('max_tokens'), C.DEFAULT_OUTPUT),
            'modalities': [str(x) for x in (raw.get('modalities') or ['text'])],
            'reasoning': bool(raw.get('reasoning')),
            'tool_call': bool(raw.get('tool_call', True)),
            'type': 'chat',
            'rate': rate,
            'free': bool(raw.get('free')),
            'thinking': thinking,
            'request_capabilities': [str(x) for x in
                                     (raw.get('request_capabilities') or [])],
            'supports_image': 'image' in (raw.get('modalities') or ['text']),
        }
    model_id = str(raw.get('modelId') or raw.get('id') or '').strip()
    if not model_id or normalize_model_id(model_id) in _VIRTUAL_IDS:
        return None
    if raw.get('accessible') is False:
        return None
    prior = _known.get(model_id) or {}
    kimi_k3 = is_kimi_k3(model_id)
    if kimi_k3:
        context = C.KIMI_K3_CONTEXT
        output = C.KIMI_K3_OUTPUT
    else:
        options = [int(v) for v in (raw.get('contextWindowOptions') or [])
                   if isinstance(v, (int, float)) and not isinstance(v, bool)
                   and v > 0]
        context = max(options) if options else _int(
            raw.get('contextWindow') or prior.get('context_length'),
            C.DEFAULT_CONTEXT)
        output = _int(raw.get('maxTokens') or prior.get('max_tokens'),
                      C.DEFAULT_OUTPUT)
    rate = _num(raw.get('costMultiplier') if raw.get('costMultiplier') is not None
                else prior.get('rate'))
    supports_image = bool(raw.get('supportsImage')) if raw.get(
        'supportsImage') is not None else bool(prior.get('supports_image', False))
    supports_video = bool(raw.get('supportsVideo')) if raw.get(
        'supportsVideo') is not None else False
    supports_thinking = bool(raw.get('supportsThinking')) if raw.get(
        'supportsThinking') is not None else bool(prior.get('reasoning'))
    supports_tool = bool(raw.get('supportsToolCalling')) if raw.get(
        'supportsToolCalling') is not None else bool(prior.get('tool_call', True))
    thinking = _normalize_thinking(raw.get('thinkingConfig')) \
        or prior.get('thinking')
    free = bool(raw.get('limitedFreeActive')) or bool(prior.get('free'))
    caps = raw.get('requestCapabilities')
    request_capabilities = [str(x) for x in caps] if isinstance(caps, list) \
        else [str(x) for x in (prior.get('request_capabilities') or [])]
    return {
        'id': model_id,
        'name': str(raw.get('modelName') or raw.get('name')
                    or prior.get('name') or model_id),
        'context_length': context,
        'max_tokens': output,
        'modalities': _modalities(raw, supports_image=supports_image,
                                  supports_video=supports_video),
        'reasoning': kimi_k3 or supports_thinking,
        'tool_call': supports_tool,
        'type': 'chat',
        'rate': None if free else rate,
        'free': free,
        'thinking': thinking,
        'request_capabilities': request_capabilities,
        'supports_image': supports_image,
    }


def normalize(models: object) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for raw in models if isinstance(models, list) else []:
        row = _row(raw)
        if row is None:
            continue
        key = normalize_model_id(row['id'])
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out


def from_catalog(payload: object) -> list[dict]:
    """从 `{code, data:[...]}` 取模型（`code == 0` 才认）。"""
    if not isinstance(payload, dict):
        return []
    code = payload.get('code')
    if code not in (0, '0'):
        return []
    rows = normalize(payload.get('data'))
    return rows


def remember_models(rows: list[dict]) -> None:
    """把在线目录写进进程内记忆（供请求体构造查 thinking / capabilities）。"""
    for row in rows:
        _known[row['id']] = row


def model_info(model_id: str) -> dict | None:
    key = str(model_id or '').strip()
    if not key:
        return None
    return _known.get(key)


def default_models() -> list[dict]:
    return normalize([dict(m) for m in C.SEED_MODELS])
