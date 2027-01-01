# -*- coding: utf-8 -*-
"""Trae 国内版「自定义模型」路由：把目录里的新模型映射到上游能解析的组合。

为什么需要这一层
----------------

Trae CN 的 agent 任务通道（`create_agent_task`）按**配置名**找模型：
上游只认自己 `batch_get_detail_param` 里那批「预置配置」——实测 2026-12-31
该账号可见 73 个配置名（`glm-5.2` / `Doubao-Seed-Code` / `minimax-m3` …），
而客户端目录里的新模型（`glm-5.3` / `glm-5.4` / `kimi-k3` / `qwen4-max` /
`minimax-m4` / `mimo-v2.6-pro` …）**不在其中**。这类请求上游一律回

    code 4023, "model config not found for glm-5.3"

改配置名（加 `<group>__<model>` 前缀、后缀 `__max` / `__dev`）、换
`agent_type` / `function` / `mode_type` / `agent_version`、加
`X-Helios` / `X-Medusa` 都无效——上游是按名字查表，查不到就是查不到。

而同一批模型在**自定义模型**形态下（`is_custom_model: true` + `provider`）
可以正常出字：上游这时走「provider + 模型名」的解析表（37 个 provider、
140 个模型），`glm-5.3` → `智谱AI（Z.ai）的 GLM`、`kimi-k3.2-flash` →
`月之暗面的 Kimi`、`qwen4-max` → `阿里巴巴的千问`、`minimax-m4` →
`MiniMax`、`mimo-v2.6-flash` → `小米的 MiMo`、`step-5-preview` →
`阶跃星辰的 Step`——都是逐个问过模型自报身份确认的，不是猜的。

关键细节：**provider 决定实际由谁提供服务**。给不托管该模型的 provider，
上游会换一个模型顶上来（实测 `deepseek-v4.1-flash` + `tokenpony` 之外
的 provider 会答「我是 Anthropic 开发的 Claude」），所以每个模型都要配
**确实托管它**的 provider。

两处数据来源
------------

1. **上游 provider 注册表**（权威）：`batch_get_detail_param` 里每个配置的
   `custom_models` 字段是 `["<provider>//<model>", ...]`，140 个模型 ×
   37 个 provider 的映射。本模块把它读成 `{模型 → [provider…]}` 并缓存
   （默认 6 小时，见 `TF_TRAE_CUSTOM_REGISTRY_TTL`）。
2. **内置兜底表**（`FAMILY_PROVIDERS`）：注册表里没有的新模型（上游自己也
   还没登记的版本号）按模型家族给一个 provider —— 例如 `glm-5.4` /
   `kimi-k3.2-flash` / `qwen4-max` 这些客户端目录里有、上游注册表还没有
   的名字。实测这些模型在自定义形态下照样能出字，而且家族 provider 给的
   就是正确厂商。

不能用的模型
------------

`Doubao-Seed-2.1-Pro` / `Doubao-Seed-2.1-Turbo` / `Kuka-T` /
`qwen-3.6-plus` 在自定义形态下也是 4023（"We're sorry, something went
wrong"）——它们既不在预置配置里，上游 provider 表里也没有对应条目。这
些模型本账号暂不可用，别在目录里假装能用。
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any

logger = logging.getLogger('workbuddy.platforms.trae.custom_models')

#: 家族 → provider。按模型 id 前缀匹配，第一个命中的生效。
#: 取值来自上游 provider 注册表（`custom_models` 里的 `provider//model`），
#: 每一条都用「问模型自报身份」验证过（2026-12-31，Trae CN 3.4.48）。
FAMILY_PROVIDERS: tuple[tuple[str, str], ...] = (
    ('glm-5', 'zai-plan'),
    ('glm-', 'zai-plan'),
    ('kimi-', 'Kimi-CN'),
    ('qwen3', 'aliyuncs'),
    ('qwen4', 'aliyuncs'),
    ('qwen-', 'aliyuncs'),
    ('minimax-m4', 'MiniMax-cn'),
    ('minimax-', 'MiniMax-cn'),
    ('mimo-', 'xiaomi-mimo'),
    ('doubao-seed', 'volcengine-plan'),
    ('Doubao-Seed', 'volcengine-plan'),
    ('step-', 'tokenpony'),
    ('deepseek-v4.1', 'tokenpony'),
    ('deepseek-', 'tokenpony'),
)

#: 注册表里**没有**、但客户端目录里有的模型 → provider（上游注册表滞后，
#: 但模型本身可解析）。同样逐一验证过自报身份。
EXTRA_PROVIDERS: dict[str, str] = {
    'glm-5.4': 'zai-plan',
    'glm-5.3-flash': 'zai-plan',
    'glm-5.3-flashx': 'zai-plan',
    'glm-5v-turbo': 'zai-plan',
    'kimi-k3': 'Kimi-CN',
    'kimi-k3.1-pro': 'Kimi-CN',
    'kimi-k3.1-pro-highspeed': 'Kimi-CN',
    'kimi-k3.2-flash': 'Kimi-CN',
    'kimi-k2.5': 'Kimi-CN',
    'kimi-k2.6': 'Kimi-CN',
    'qwen4-max': 'aliyuncs',
    'qwen3.8-max': 'aliyuncs',
    'qwen3.8-flash': 'aliyuncs',
    'minimax-m4': 'MiniMax-cn',
    'minimax-m4-highspeed': 'MiniMax-cn',
    'minimax-m3.1-flash': 'MiniMax-cn',
    'minimax-m2.7': 'MiniMax-cn',
    'mimo-v2.6-pro': 'xiaomi-mimo',
    'mimo-v2.6-flash': 'xiaomi-mimo',
    'doubao-seed-2.2-turbo': 'volcengine-plan',
    'step-5-preview': 'tokenpony',
    'deepseek-v4.1-flash': 'tokenpony',
    'deepseek-v4.1-flash-1214': 'tokenpony',
}

#: 实测上游**两种形态都拒绝**的模型（既不是预置配置，provider 表里也没有
#: 能解析它的条目）：给出 provider 只会让上游换一个模型顶上来（答非所问），
#: 不如直接报上游原因。`route()` 对它们返回 None。
UNAVAILABLE: frozenset[str] = frozenset({
    'doubao-seed-2.1-pro',
    'doubao-seed-2.1-turbo',
    'kuka-t',
    'qwen-3.6-plus',
})

#: 注册表抓取用的 function 分组。覆盖客户端 `model_list_map` 的全部分组，
#: 少一个分组就少一批模型（`custom_models` 挂在各分组的配置上）。
REGISTRY_FUNCTIONS: tuple[str, ...] = (
    'chat_v3', 'solo_agent', 'solo_agent_lite', 'solo_agent_remote',
    'solo_work_lite', 'solo_work_remote', 'solo_coder', 'agent',
    'builder_v3', 'builder', 'solo_builder', 'assistant',
    'personal_assistant', 'code_reviewer', 'refactor', 'solo_design_lite',
    'solo_design_remote',
)

#: 注册表缓存：`(uid, realm)` → `(过期时间, {模型 → [provider…]})`。
_CACHE: dict[tuple[str, str], tuple[float, dict[str, list[str]]]] = {}
DEFAULT_REGISTRY_TTL = 6 * 60 * 60


def registry_ttl() -> float:
    """注册表缓存有效期（秒）；环境变量可覆盖。"""
    raw = os.environ.get('TF_TRAE_CUSTOM_REGISTRY_TTL')
    try:
        value = float(raw) if raw else float(DEFAULT_REGISTRY_TTL)
    except ValueError:
        value = float(DEFAULT_REGISTRY_TTL)
    return max(0.0, value)


def _cache_key(account: dict, realm: str) -> tuple[str, str]:
    uid = str(account.get('uid') or account.get('userId') or '')
    return uid, realm


def cached_registry(account: dict, realm: str = 'cn'
                    ) -> dict[str, list[str]] | None:
    """已缓存的注册表（未过期才返回）。"""
    entry = _CACHE.get(_cache_key(account, realm))
    if not entry:
        return None
    expires, data = entry
    if expires < time.time():
        return None
    return data


def store_registry(account: dict, data: dict[str, list[str]],
                   realm: str = 'cn') -> None:
    _CACHE[_cache_key(account, realm)] = (time.time() + registry_ttl(),
                                           dict(data))


async def fetch_registry(account: dict, *, realm: str = 'cn',
                         timeout: float = 45) -> dict[str, list[str]]:
    """读上游 provider 注册表：`{模型名(小写) → [provider…]}`。

    走 `batch_get_detail_param`：每个配置的 `custom_models` 是
    `["<provider>//<model>", ...]`，把 provider 与模型拆开即可。
    """
    from . import client
    try:
        data = await client.request_json(
            account, '/api/ide/v1/batch_get_detail_param',
            {'functions': list(REGISTRY_FUNCTIONS), 'mode_type': 1,
             'show_custom_model': True},
            realm=realm, base='core', timeout=timeout)
    except Exception as exc:  # noqa: BLE001 —— 注册表拿不到就退回内置表
        logger.warning('读取 Trae provider 注册表失败：%s', exc)
        return {}
    out: dict[str, list[str]] = {}
    if not isinstance(data, dict):
        return out
    for fc in (data.get('function_configs') or []):
        if not isinstance(fc, dict):
            continue
        for ci in (fc.get('config_info_list') or []):
            if not isinstance(ci, dict):
                continue
            for item in (ci.get('custom_models') or []):
                text = str(item or '').strip()
                if '//' not in text:
                    continue
                provider, model = text.split('//', 1)
                provider = provider.strip()
                model = model.strip()
                if not provider or not model:
                    continue
                bucket = out.setdefault(model.lower(), [])
                if provider not in bucket:
                    bucket.append(provider)
    return out


async def registry(account: dict, *, realm: str = 'cn',
                   timeout: float = 45,
                   refresh: bool = False) -> dict[str, list[str]]:
    """注册表（带缓存）。"""
    if not refresh:
        hit = cached_registry(account, realm)
        if hit is not None:
            return hit
    data = await fetch_registry(account, realm=realm, timeout=timeout)
    if data:
        store_registry(account, data, realm)
    return data


def provider_for(model: str, registry_data: dict[str, list[str]] | None = None
                 ) -> str:
    """某个模型该用哪个 provider（返回空串表示不知道）。

    优先级：上游注册表里**确实托管**它的 provider → 内置兜底表 →
    家族默认表。注册表优先是因为它是上游自己的映射，最准。
    """
    key = str(model or '').strip()
    if not key:
        return ''
    low = key.lower()
    if low in UNAVAILABLE:
        return ''
    if registry_data:
        providers = registry_data.get(low)
        if providers:
            return providers[0]
    extra = EXTRA_PROVIDERS.get(low)
    if extra:
        return extra
    for prefix, provider in FAMILY_PROVIDERS:
        if low.startswith(prefix.lower()):
            return provider
    return ''


def route(model: str, registry_data: dict[str, list[str]] | None = None
          ) -> tuple[str, str] | None:
    """模型 → `(上游模型名, provider)`；没有可用路由返回 None。

    上游模型名优先用注册表里的**原样拼写**（上游按它解析，大小写敏感），
    找不到就沿用客户端目录里的 id。
    """
    key = str(model or '').strip()
    if not key:
        return None
    provider = provider_for(key, registry_data)
    if not provider:
        return None
    upstream_name = key
    if registry_data:
        # 注册表按小写索引；上游认原样拼写，这里只做存在性判断。
        if key.lower() in registry_data:
            upstream_name = key
    return upstream_name, provider


def describe(model: str, registry_data: dict[str, list[str]] | None = None
             ) -> dict[str, Any]:
    """面板/日志用的可读描述。"""
    route_info = route(model, registry_data)
    if route_info is None:
        return {'model': model, 'upstream_model': None, 'provider': None,
                'available': False}
    upstream_name, provider = route_info
    return {'model': model, 'upstream_model': upstream_name,
            'provider': provider, 'available': True}
