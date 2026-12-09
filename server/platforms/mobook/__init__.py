"""MoBook（墨宝）平台实现。导入即注册。

协议参考社区插件 `magpie-community/plugins` 的 `packages/mobook`（MIT）：
凭证是墨宝的 OpenAI 兼容 API Key（对话 / 目录）与网页 Cookie（`_tk` + `_uid`，
墨滴积分 / 签到）。本包不引入第三方依赖。
"""
from __future__ import annotations

from .adapter import MoBookAdapter, adapter

__all__ = ['MoBookAdapter', 'adapter']
