"""DevEco Code（华为 DevEco Studio 内置 AI 编码后端）平台实现。导入即注册。

协议参考社区实现 `misakano7545/deveco2api-panel`（MIT）：凭证是华为账号的
`accessToken`（Bearer），由约 30 天有效的 `jwtToken` 换发；对话是 OpenAI
Chat Completions 形状，模型名以 `deveco/` 为前缀。本包不引入第三方依赖。
"""
from __future__ import annotations

from .adapter import DevecoAdapter, adapter

__all__ = ['DevecoAdapter', 'adapter']
