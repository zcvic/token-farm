"""魔搭 ModelScope 模型目录。

上游 `GET /v1/models` 只回模型 ID（带命名空间、大小写敏感），不提供上下文
窗口、是否收图、思考档位与单价。这里把实测快照（`constants.SEED_MODELS`，
2026-12-04）当作**元数据来源**：上游目录里出现的 ID 用快照补字段；快照里没
有的 ID 一律不猜——上下文填 0、思考档位为空、单价为 `None`。

`/v1/models` 里的图片生成 / 编辑模型（`Qwen-Image-Edit` 等）对话接口用不了，
直接不进对话目录；实测 `gone` / `unsupported` 的 ID 记在 `HIDDEN_MODELS`。
"""
from __future__ import annotations

from . import constants as C
from .store import normalize_realm

_IMAGE_TASKS = frozenset({
    'text-to-image', 'image-to-image', 'image-generation', 'image-edit',
})


def _num(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _int(value: object) -> int:
    number = _num(value)
    return int(number) if number and number > 0 else 0


def _modalities_of(raw: object) -> list[str]:
    value = raw.get('modalities') if isinstance(raw, dict) else None
    if isinstance(value, dict):
        value = value.get('input')
    if isinstance(value, str):
        value = [value]
    if isinstance(value, list):
        out = [str(item).strip() for item in value if str(item).strip()]
        if out:
            return out
    return []


def _id_of(raw: object) -> str:
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, dict):
        return str(raw.get('id') or raw.get('name') or '').strip()
    return ''


def _seed_index(realm: str) -> dict[str, dict]:
    return {str(row.get('id') or '').lower(): row
            for row in C.SEED_MODELS.get(realm, []) if row.get('id')}


def _hidden(realm: str) -> set[str]:
    return {str(model).lower() for model in C.HIDDEN_MODELS.get(realm, ())}


def _image_ids() -> set[str]:
    return {str(model).lower() for model in C.IMAGE_MODELS}


def _is_image(raw: object) -> bool:
    model_id = _id_of(raw).lower()
    if model_id in _image_ids():
        return True
    if not isinstance(raw, dict):
        return False
    task = str(raw.get('task') or raw.get('type') or '').strip().lower()
    return task in _IMAGE_TASKS


def _norm_row(raw: object, realm: str, seed: dict[str, dict]) -> dict | None:
    model_id = _id_of(raw)
    if not model_id:
        return None
    base = seed.get(model_id.lower())
    if base:
        row = dict(base)
        row['reasoning_efforts'] = list(base.get('reasoning_efforts') or [])
        row['modalities'] = list(base.get('modalities') or ['text'])
    else:
        # 快照里没有的 ID：只写确定的事实，其它字段留空，绝不猜。
        row = {
            'id': model_id,
            'name': model_id,
            'context_length': 0,
            'max_tokens': 0,
            'modalities': ['text'],
            'reasoning': False,
            'reasoning_efforts': [],
            'rate': None,
            'type': 'chat',
        }
    row['id'] = model_id
    data = raw if isinstance(raw, dict) else {}
    name = str(data.get('name') or '').strip()
    if name:
        row['name'] = name
    context = _int(data.get('context_length') or data.get('context_window'))
    if context:
        row['context_length'] = context
    max_tokens = _int(data.get('max_tokens'))
    if max_tokens:
        row['max_tokens'] = max_tokens
    modalities = _modalities_of(data)
    if modalities:
        row['modalities'] = modalities
    if isinstance(data.get('reasoning'), bool):
        row['reasoning'] = data['reasoning']
    elif isinstance(data.get('supports_reasoning'), bool):
        row['reasoning'] = data['supports_reasoning']
    efforts = data.get('reasoning_efforts')
    if efforts is None:
        efforts = data.get('efforts')
    if isinstance(efforts, list):
        row['reasoning_efforts'] = [str(item) for item in efforts
                                    if str(item or '').strip()]
    rate = data.get('rate')
    if rate is None:
        rate = data.get('credit_per_call')
    if rate is not None:
        row['rate'] = _num(rate)
    return row


def normalize(models: object, *, realm: object = C.DEFAULT_REALM) -> list[dict]:
    """任意来源的模型条目 → 内部结构（过滤图片 / 隐藏模型，去重）。"""
    region = normalize_realm(realm)
    seed = _seed_index(region)
    hidden = _hidden(region) | _image_ids()
    out: list[dict] = []
    seen: set[str] = set()
    for raw in models if isinstance(models, list) else []:
        model_id = _id_of(raw)
        if not model_id or model_id.lower() in hidden:
            continue
        if _is_image(raw):
            continue
        key = model_id.lower()
        if key in seen:
            continue
        seen.add(key)
        row = _norm_row(raw, region, seed)
        if row is not None:
            out.append(row)
    return out


def default_models(realm: object = C.DEFAULT_REALM) -> list[dict]:
    """内置快照（上游拉不到时的兜底）。"""
    region = normalize_realm(realm)
    return normalize([dict(row) for row in C.SEED_MODELS.get(region, [])],
                     realm=region)


def rate_of(model: object, realm: object = C.DEFAULT_REALM) -> float | None:
    """该模型每次对话扣多少魔粒；快照里没有就是 `None`（不猜）。"""
    model_id = str(model or '').strip()
    if not model_id:
        return None
    row = _seed_index(normalize_realm(realm)).get(model_id.lower())
    return _num(row.get('rate')) if row else None


def is_known(model: object, realm: object = C.DEFAULT_REALM) -> bool:
    model_id = str(model or '').strip().lower()
    return bool(model_id) and model_id in _seed_index(normalize_realm(realm))
