"""Tabbit 平台实现。导入即注册。

协议参考社区插件 `magpie-community/plugins` 的 `packages/tabbit`（MIT）：凭证是
Tabbit 网页登录的 `token` cookie，对话是三步自定义 SSE（由 `client.py` 翻译成
OpenAI chunk）。本包不引入第三方依赖。
"""
from __future__ import annotations

from .adapter import TabbitAdapter, adapter

__all__ = ['TabbitAdapter', 'adapter']
