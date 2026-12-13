"""DevEco Code 模型目录。

上游 `GET /codeGenie/modelConfig` 返回：

    {"success": true,
     "body": {"version": 3,
              "inner_models": [{"group_name": "GLM",
                                "model_configs": [
                                  {"model_id": "GLM-5.1",
                                   "context_window": 170000,
                                   "output": 32000,
                                   "thinking_mode": "off",
                                   "reasoning_effort": "{\"level\":[...]}"}]}]}}

`task_default_model_map.blacklist` 是逗号分隔的 `model_id` 列表，被拉黑的模型
仍可能出现在目录里，但不应下发给客户端。目录拉不到时用 `SEED_MODELS` 兜底。
"""
from __future__ import annotations

import json

from . import constants as C

__all__ = ['normalize', 'from_catalog', 'default_models']


def _int(value: object, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _modalities(raw: dict) -> list[str]:
    value = raw.get('modalities')
    if isinstance(value, list) and value:
        return [str(x) for x in value]
    # 目录里的模型没有显式模态字段；只有已知的视觉模型标 image。
    model_id = str(raw.get('id') or raw.get('model_id') or '')
    if model_id in C.VISION_MODELS:
        return ['text', 'image']
    return ['text']


def _reasoning(raw: dict) -> bool:
    if 'reasoning' in raw:
        value = raw.get('reasoning')
        if isinstance(value, str):
            return value.strip().lower() not in ('', '0', 'false', 'off', 'no')
        return bool(value)
    if str(raw.get('thinking_mode') or '').lower() == 'on':
        return True
    efforts = raw.get('reasoning_effort')
    if isinstance(efforts, str) and efforts.strip():
        try:
            parsed = json.loads(efforts)
        except ValueError:
            # 非 JSON 字符串（例如 `high`）本身就表示可选档位。
            return True
        if isinstance(parsed, (list, dict)):
            return bool(parsed)
        if isinstance(parsed, str):
            return bool(parsed.strip())
        return bool(parsed)
    if isinstance(efforts, (list, dict)):
        return bool(efforts)
    return False


def _row(raw: object) -> dict | None:
    if not isinstance(raw, dict):
        return None
    # 已归一的条目（缓存回读）：带 id/name、没有 model_id。
    if raw.get('id') and not raw.get('model_id'):
        model_id = str(raw.get('id') or '').strip()
        if not model_id:
            return None
        return {
            'id': model_id,
            'name': str(raw.get('name') or model_id),
            'context_length': _int(raw.get('context_length'),
                                   C.DEFAULT_CONTEXT),
            'max_tokens': _int(raw.get('max_tokens'), C.DEFAULT_OUTPUT),
            'modalities': _modalities(raw),
            'reasoning': bool(raw.get('reasoning')),
            'tool_call': bool(raw.get('tool_call', True)),
            'type': 'chat',
        }
    model_id = str(raw.get('model_id') or raw.get('id') or '').strip()
    if not model_id:
        return None
    return {
        'id': model_id,
        'name': str(raw.get('display_name') or raw.get('name') or model_id),
        'context_length': _int(raw.get('context_window')
                               or raw.get('context_length'), C.DEFAULT_CONTEXT),
        'max_tokens': _int(raw.get('output') or raw.get('max_tokens'),
                           C.DEFAULT_OUTPUT),
        'modalities': _modalities(raw),
        'reasoning': _reasoning(raw),
        # 上游支持 OpenAI 工具调用；本仓库不翻译工具，原样透传。
        'tool_call': True,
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


def _blacklist(body: dict) -> set[str]:
    blocked: set[str] = set()
    groups = body.get('inner_models')
    for group in groups if isinstance(groups, list) else []:
        if not isinstance(group, dict):
            continue
        task_map = group.get('task_default_model_map')
        if not isinstance(task_map, dict):
            continue
        raw = task_map.get('blacklist')
        if isinstance(raw, str) and raw:
            blocked.update(part.strip() for part in raw.split(',')
                           if part.strip())
    return blocked


def from_catalog(payload: object) -> list[dict]:
    """从 `{body:{inner_models:[...]}}` 取模型，剔除黑名单条目。"""
    body = payload.get('body') if isinstance(payload, dict) else None
    if not isinstance(body, dict):
        return []
    groups = body.get('inner_models')
    blocked = _blacklist(body)
    rows: list[dict] = []
    for group in groups if isinstance(groups, list) else []:
        if not isinstance(group, dict):
            continue
        configs = group.get('model_configs')
        for config in configs if isinstance(configs, list) else []:
            if not isinstance(config, dict):
                continue
            model_id = str(config.get('model_id') or '').strip()
            if not model_id or model_id in blocked:
                continue
            item = dict(config)
            if not item.get('display_name'):
                item['display_name'] = str(config.get('name') or model_id)
            rows.append(item)
    return normalize(rows)


def default_models() -> list[dict]:
    return normalize([dict(m) for m in C.SEED_MODELS])
