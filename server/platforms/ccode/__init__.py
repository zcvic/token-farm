"""CCode（ccode.si）平台实现。导入即注册。

协议参考两个社区 Magpie 实现（`aqiu817/magpie-ccode`、
`top728272-oss/magpie-ccode`，均 MIT）：API key 管对话（OpenAI 兼容）与
模型目录，美元额度 / 用量端点只读查询。本包不引入第三方依赖。
"""
from __future__ import annotations

from .adapter import CcodeAdapter, adapter

__all__ = ['CcodeAdapter', 'adapter']
