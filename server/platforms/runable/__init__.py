"""Runable 平台实现。导入即注册。

协议参考社区插件 `ddfc1991/magpie-runable-auth`（MIT）：凭证是 runable.com 的
网页会话 token，对话走自定义 SSE 端点 `POST /api/chat/text`（多轮压平成一条
文本），只有三个免费 Claude 模型，没有额度查询接口。本包不引入第三方依赖。
"""
from __future__ import annotations

from .adapter import RunableAdapter, adapter

__all__ = ['RunableAdapter', 'adapter']
