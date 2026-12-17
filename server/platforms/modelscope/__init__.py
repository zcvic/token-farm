"""魔搭 ModelScope 平台实现。导入即注册。

`realm_aware=True`：国内站（`modelscopecn/`）与国际站（`modelscopeai/`）是
两套互相独立的账号体系，旧式 `modelscope/` 与 `modelscopecom/` 仍可调用。

  · `constants.py` —— 站点、路径、超时与实测模型快照；
  · `store.py`      —— 账号文件（访问令牌 / 网页 Cookie，按区域分池）；
  · `catalog.py`    —— 目录归一（保留大小写 / 命名空间，过滤图片与失效模型）；
  · `client.py`     —— 上游 HTTP（对话 / 目录 / 签到 / 余额 / 账单 / 用量 / 网页令牌自动获取）；
  · `adapter.py`    —— 选号、冷却、目录缓存、签到核对与对话出口。

协议核对来源：ModelScope 官方 API-Inference 文档、
`BangShou1st/magpie-modelscope-hub`（MIT）与 `L0NE-6/ModelScope-Daily`（MIT）。
"""
from __future__ import annotations

from .adapter import ModelscopeAdapter, adapter

__all__ = ['ModelscopeAdapter', 'adapter']
