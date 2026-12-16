"""Discovery（Intern TokenPlan）平台实现。导入即注册。

协议参考社区实现 `ZFXing-lite/discovery2api`（MIT）：凭证是一把 Intern
TokenPlan API Key，`Bearer` 直连 `discovery-api.intern-ai.org.cn`，OpenAI
兼容；上游没有余额接口，额度只能靠 `GET /v1/models` 探；免登录的
`public/models` 给模型上下文 / 输入类型补元信息，也在没有 Key 时兜底。控制台一侧
（`uaa-token`）补了墨点余额 / 签到，以及「打开登录页 + 读本机浏览器 Cookie
+ 自动建 Key」的网页登录。本包不引入第三方依赖。
"""
from __future__ import annotations

from .adapter import DiscoveryAdapter, adapter

__all__ = ['DiscoveryAdapter', 'adapter']
