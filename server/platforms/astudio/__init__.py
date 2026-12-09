"""AStudio（讯飞星辰 Astron Studio）平台实现。导入即注册。

协议参考社区插件 `magpie-community/plugins` 的 `packages/astudio`（MIT）：
模型凭据走 OpenAI Responses 网关，网页会话 Cookie 走账号面（积分 / 每日登录
积分）。本包不引入第三方依赖。
"""
from __future__ import annotations

from .adapter import AStudioAdapter, adapter

__all__ = ['AStudioAdapter', 'adapter']
