"""LobsterAI（网易有道龙虾）平台实现。导入即注册。

协议参考社区实现 `zgumengyang/lobsterai2api`（Go）与
`BowlongRise/magpie-lobsterai-auth`（Magpie 插件，2026-11 基准）：
凭证是 accessToken（JWT）+ refreshToken（一次性轮换）；对话是 OpenAI Chat
Completions 形状且**只接受流式**；登录是 OAuth 授权码 + 本机回环回调。
本包不引入第三方依赖，也不 vendor 上游 Go / Node 源码。

**注意**：LobsterAI 官方条款不允许第三方插件转接，账号可能因此受限。
"""
from __future__ import annotations

from .adapter import LobsteraiAdapter, adapter

__all__ = ['LobsteraiAdapter', 'adapter']