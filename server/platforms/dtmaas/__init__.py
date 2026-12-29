"""蚂蚁数科 DTMaaS（Ant Digital MaaS）平台包。

对外暴露单例 `adapter`；协议细节在 `client.py`，账号存储在 `store.py`，
模型目录归一在 `catalog.py`，常量在 `constants.py`。
"""
from __future__ import annotations

from .adapter import DtmaasAdapter, adapter

__all__ = ['DtmaasAdapter', 'adapter']
