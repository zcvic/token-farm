"""BAILU（白鹿）平台实现。导入即注册。

协议参考社区插件 `magpie-community/plugins` 的 `packages/bailucode`（MIT）：
凭证是 BAILU 的 OpenAI 兼容 API Key（对话 / 目录）与门户登录 Cookie（积分 /
签到）。本包不引入第三方依赖。
"""
from __future__ import annotations

from .adapter import BailuAdapter, adapter

__all__ = ['BailuAdapter', 'adapter']
