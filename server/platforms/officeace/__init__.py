"""华为云 果办 OfficeAce（OfficeClaw · AgentArts / MaaS）平台包。

协议事实来自 MIT 社区实现的只读核对，原生重写（见 `docs/reference/officeace-ref.txt`）：

  · `constants.py` 三个域 / 路径 / 内置 7 条可调模型；
  · `signer.py`    `SDK-HMAC-SHA256`（CLAW 域）与 `V11-HMAC-SHA256`（订阅面）；
  · `dpop.py`      DPoP 证明 + PKCE（复用 CodeArts 的 RFC 9449 实现）；
  · `client.py`    登录 / 续期 / 目录 / 对话 / 额度 / 签到；
  · `catalog.py`   模型目录归一化（按可计费清单过滤）；
  · `store.py`     账号文件（模型网关 Basic + 订阅面 STS 三元组）；
  · `login.py`     华为云账号 OAuth 授权码轮询；
  · `desktop.py`   本机桌面端 `models.json` 只读导入；
  · `adapter.py`   策略层（选号由 `GatewayAdapter` 提供）。

⚠ 这里只从 `adapter` 取入口（与 QuWork / CodeArts 同构）：`client.py` 要
`from .. import config` / `..openai_gateway`，在 `platforms/__init__` 注册
中途导入整包会撞上「父包尚未初始化完」的循环导入。
"""
from __future__ import annotations

from .adapter import OfficeAceAdapter, adapter

__all__ = ['OfficeAceAdapter', 'adapter']
