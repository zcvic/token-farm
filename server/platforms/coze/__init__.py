"""Coze（火山引擎 coze.cn 桌面客户端 Coze Claw）平台实现。

凭证是整段 `.coze.cn` 网页 Cookie；对话走 select_model → message/chat →
轮询 message/list 三步链路；额度读 `/agent/quota`。本包不引入新的第三方依赖
（桌面端一键导入只在 Windows 上用标准库 + 可选的 cryptography）。
"""
from __future__ import annotations

from .adapter import CozeAdapter, adapter

__all__ = ['CozeAdapter', 'adapter']
