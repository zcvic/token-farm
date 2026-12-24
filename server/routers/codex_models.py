"""Codex 原生模型目录投影：`GET /codex/models` 的 `ModelInfo` 形状。

Codex 桌面端的 `model_catalog_url` 期望 Codex 自己的 ModelsResponse
（`{"models": [ModelInfo...]}`），不是 `/v1/models` 的
`{"object": "list", "data": [...]}`。字段口径按 codex-rs
`protocol/src/openai_models.rs`（rust-v0.140.0 ~ rust-v0.162.1 + main）：
所有版本必填的字段一律写出；旧版（<0.150）还必填
`base_instructions` / `supports_reasoning_summaries` /
`supports_parallel_tool_calls`，新版忽略未知字段故一并带上。

0.138.0 起未知 effort 值可作为自定义档位通过，更早的客户端整份目录会被拒：
按 `client_version` 过滤到通用档位集合 `{none, minimal, low, medium, high,
xhigh}`。不编造：`context_window` 只在条目有 `context_length` 时写；图片输入
只看 `supports_images`；服务端工具一律不声明。

数据来源是 `/v1/models` 的条目（隐藏/白名单/版本过滤已在那条链路做过），
本模块只做条目 → Codex ModelInfo 的纯投影。
"""
from __future__ import annotations

_CODEX_BASE_INSTRUCTIONS = 'Help the user with their coding tasks.'
_CODEX_TRUNCATION_LIMIT = 10000
# Codex 各版本都认识的档位（0.138.0 之前的白名单）。
_CODEX_UNIVERSAL_EFFORTS = frozenset(
    {'none', 'minimal', 'low', 'medium', 'high', 'xhigh'})


def _codex_effort(value: object) -> str:
    """上游档位 → Codex effort：`off` / `disabled` 折成 `none`。"""
    if not isinstance(value, str):
        return ''
    effort = value.strip().lower()
    if effort in {'off', 'none', 'disabled'}:
        return 'none'
    return effort


def _version_at_least(version: str, major: int, minor: int, patch: int) -> bool:
    """`client_version` 是否 >= 目标版本；缺省 / 脏值按最老版本（False）。

    预发布后缀（`-alpha.1` / `+build`）先剥掉，可选的前导 `v` / `V` 剥一个，
    再按整数逐段比较（四段版本如 `0.138.0.1` 也参与比较），缺失段补 0。
    """
    core = str(version or '').strip().split('-', 1)[0].split('+', 1)[0]
    if core[:1] in {'v', 'V'}:
        core = core[1:]
    parts = core.split('.')
    nums: list[int] = []
    for part in parts:
        if not (part.isascii() and part.isdigit()):
            return False
        nums.append(int(part))
    target = [major, minor, patch]
    width = max(len(nums), len(target))
    nums += [0] * (width - len(nums))
    target += [0] * (width - len(target))
    return nums >= target


def _reasoning(entry: dict, allow_custom: bool) -> tuple[list[dict[str, str]], str]:
    """条目的思考档位 → `(supported_reasoning_levels, default_reasoning_level)`。

    原始档位优先取 `reasoning_supported_efforts`；没有时兼容
    `supported_reasoning_levels`（平台模型常用形状）与 `reasoning_efforts`；
    都没有时把默认档当候选，保证至少能声明上游默认档。归一后去重保序，老版本
    客户端过滤掉非通用档位。默认档只取实际列出的档，否则省略（Codex 读作 none）。
    """
    raw = entry.get('reasoning_supported_efforts')
    candidates = list(raw) if isinstance(raw, list) else []
    if not candidates:
        levels_raw = entry.get('supported_reasoning_levels')
        if isinstance(levels_raw, list):
            candidates = [item.get('effort') for item in levels_raw
                          if isinstance(item, dict)]
    if not candidates:
        raw = entry.get('reasoning_efforts')
        candidates = list(raw) if isinstance(raw, list) else []
    if not candidates:
        default = entry.get('reasoning_default_effort',
                            entry.get('default_effort'))
        if isinstance(default, str):
            candidates = [default]
    levels: list[dict[str, str]] = []
    seen: set[str] = set()
    for value in candidates:
        effort = _codex_effort(value)
        if not effort or effort in seen:
            continue
        if not allow_custom and effort not in _CODEX_UNIVERSAL_EFFORTS:
            continue
        seen.add(effort)
        levels.append({
            'effort': effort,
            'description': f'Sends reasoning_effort={effort} upstream',
        })
    default_raw = entry.get('reasoning_default_effort')
    if not isinstance(default_raw, str) or not default_raw:
        default_raw = entry.get('default_effort')
    default_effort = _codex_effort(default_raw)
    if default_effort and default_effort in seen:
        default_level = default_effort
    elif not levels:
        default_level = ''
    elif 'none' in seen:
        default_level = 'none'
    elif 'medium' in seen:
        default_level = 'medium'
    else:
        default_level = levels[0]['effort']
    return levels, default_level


def codex_catalog(entries: list, client_version: str = '') -> list[dict]:
    """把 `/v1/models` 条目投影成 Codex 的 ModelInfo 列表。

    只列对话模型：`type == "embedding"` 或出图/视频条目跳过；slug 为空跳过。
    """
    allow_custom = _version_at_least(client_version, 0, 138, 0)
    out: list[dict] = []
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        if entry.get('type') == 'embedding':
            continue
        if entry.get('image_generation') is True or entry.get('video_generation') is True:
            continue
        slug = entry.get('id')
        if not isinstance(slug, str) or not slug:
            continue
        name = entry.get('name')
        display_name = name if isinstance(name, str) and name else slug
        levels, default_level = _reasoning(entry, allow_custom)
        images = entry.get('supports_images') is True
        item: dict = {
            'slug': slug,
            'display_name': display_name,
            'supported_reasoning_levels': levels,
            'shell_type': 'shell_command',
            'visibility': 'list',
            'supported_in_api': True,
            'priority': len(out),
            'support_verbosity': False,
            'truncation_policy': {'mode': 'tokens', 'limit': _CODEX_TRUNCATION_LIMIT},
            'experimental_supported_tools': [],
            'input_modalities': ['text', 'image'] if images else ['text'],
            'base_instructions': _CODEX_BASE_INSTRUCTIONS,
            'supports_reasoning_summaries': False,
            'supports_parallel_tool_calls': False,
        }
        description = entry.get('description')
        if isinstance(description, str) and description:
            item['description'] = description
        if 'context_length' in entry and entry.get('context_length') is not None:
            item['context_window'] = entry['context_length']
        if default_level:
            item['default_reasoning_level'] = default_level
        out.append(item)
    return out
