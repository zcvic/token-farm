"""QuWork（qurvis）平台实现。导入即注册。

协议参考两个社区实现（都是 MIT）：`Practice019/magpie-quwork`（协议最全）与
`Haruka06317/dsh-connect-quwork`（本机凭据读取与签到实测）。本包只用 httpx +
标准库原生重写，不引入第三方依赖、不复制源码。

两段凭据、两个 base，这是 QuWork 最容易踩的两个坑：

  · `llmToken`（`sk-…`）调模型（`https://llm.quwork.cn/v1`）；
  · 平台 `token` 查积分 / 签到 / 续期（`https://llm.rrzu.com`）。

核对范围与有意偏离见 `docs/reference/quwork-ref.txt`。
"""
from __future__ import annotations

from .adapter import QuWorkAdapter, adapter

__all__ = ['QuWorkAdapter', 'adapter']
