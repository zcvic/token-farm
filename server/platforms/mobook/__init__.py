"""MoBook（墨宝）平台实现。导入即注册。

协议参考社区插件 `magpie-community/plugins` 的 `packages/mobook`（MIT）：
凭据是墨宝的 OpenAI 兼容 API Key 与网页 Cookie（`_tk` + `_uid`）。有 Key 走
模型网关对话；只有 Cookie 时走网页智能体会话，同一份 Cookie 也管墨滴积分与
签到。本包不引入第三方依赖。
"""
from __future__ import annotations

from .adapter import MoBookAdapter, adapter

__all__ = ['MoBookAdapter', 'adapter']
