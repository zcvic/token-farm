"""Meoo（秒悟）平台实现。导入即注册。

协议参考社区插件 `magpie-community/plugins` 的 `packages/meoo`（MIT）：个人 AK
管身份 / 积分，项目 AK 管 OpenAI 兼容模型网关，网页 Cookie（可选）管每日登录
积分。本包不引入第三方依赖。
"""
from __future__ import annotations

from .adapter import MeooAdapter, adapter

__all__ = ['MeooAdapter', 'adapter']
