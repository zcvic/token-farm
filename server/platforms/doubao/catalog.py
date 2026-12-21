"""豆包模型目录。

豆包**没有**公开的模型列表接口：可调用模型由客户端版本与账号权益决定，名字
是内部的 `model_item_key`（`person-deepseek-v4-1-flash-261017` 这类）。所以目录
只能是内置快照，没有「在线拉取 → 缓存 → 降级」那三级。

这也意味着 `platforms.doubao.catalog_*` 那几个设置项对本平台没有意义（保存了
也不会生效），能力表里刻意不给它们——见 `platforms/settings.py`。

`normalize()` 仍然保留：面板 / 测试会把它当作「任意来源的模型条目 → 内部结构」
的归一器，将来参考实现给出真实目录接口时接上即可。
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
        efforts = _efforts(raw)
        default_effort = str(
            _first_present(raw, 'reasoning_default_effort',
                           'reasoning_effort') or '')
        out.append({
            'id': model_id,
            'name': str(raw.get('name') or model_id),
            'context_length': int(raw.get('context_length') or 0),
            'max_tokens': int(raw.get('max_tokens') or 0),
            'modalities': [str(x) for x in modalities],
            'reasoning': bool(raw.get('reasoning')),
            'type': 'chat',
            # 上游真正的模型 id：对话请求体里 `model_item_key` 用的是它。
            'model_item_key': str(raw.get('model_item_key') or model_id),
            'memory_profile': str(raw.get('memory_profile') or C.MEMORY_PROFILE),
            'total_window_size': str(
                raw.get('total_window_size') or C.TOTAL_WINDOW_SIZE),
            # 积分消耗倍率：0 = 免费，None = 未知（不要混用）。
            'ratio': _ratio(_first_present(raw, 'ratio', 'credit_ratio')),
            # 思考档位：`reasoning_efforts` 是字符串数组（对外 `/v1/models`
            # 用），`reasoning_levels` 是内部校验用的整数元组。两者同源，
            # 缺一个时由另一个派生，别让目录与请求体校验各说一套。
            'reasoning_efforts': efforts,
            # 与 `constants.MODEL_REASONING` 的派生态一致：`normalize_effort`
            # 读的就是整数元组，缺了它会把任何数字档位都当成合法。
            'reasoning_levels': tuple(
                int(value) for value in efforts if value.isdigit()),
            # `normalize_effort` 读的是 `reasoning_effort`（与 constants 条目
            # 同名），两个键都写上，避免两条路径的默认档各说一套。
            'reasoning_effort': default_effort,
            'reasoning_default_effort': default_effort,
        })
    return out


def _efforts(raw: dict) -> list[str]:
    """条目的思考档位（字符串数组），按客户端顺序去重。"""
    values = raw.get('reasoning_efforts')
    if not isinstance(values, list) or not values:
        values = raw.get('reasoning_levels')
    out: list[str] = []
    for value in values if isinstance(values, (list, tuple)) else []:
        text = str(value).strip()
        if text and text not in out:
            out.append(text)
    return out


def _first_present(raw: dict, *keys: str) -> object:
    for key in keys:
        if key in raw and raw[key] is not None:
            return raw[key]
    return None


def _ratio(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def default_models() -> list[dict]:
    return normalize([dict(m) for m in C.DEFAULT_MODELS])
