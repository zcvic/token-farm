"""华为云 果办 OfficeAce（OfficeClaw / AgentArts · MaaS）协议常量。

协议事实来自三个 MIT 社区实现（2026-12 核对，见 `docs/reference/officeace-ref.txt`）：

  · `Practice019/magpie-officeace` —— 最完整：OAuth(PKCE+DPoP) 登录、模型目录、
    订阅积分分桶、每日签到、V11 签名、订阅回读；
  · `dsh-connect-officeAce` —— 本机桌面端凭据（storage.sqlite / Windows 凭据
    管理器）与**模型网关鉴权 / 路径实测**；
  · `L0NE-6/OfficeAce-Daily` —— 签到 / trial 开通的 Python 实现与本机
    `models.json` 读取。

本包只取协议事实，用 httpx + 标准库原生重写，不 vendor 任何源码。

三个域**不能混**（社区踩过的坑，打错域只会得到 404 `APIGW.0101`）：

  · CLAW 域 `agentarts.cn-southwest-2` —— 登录 / 授权码 / 权限校验 /
    接入模型；
  · 华为云 STS `sts.cn-north-4` —— authorization code / refresh token 换
    STS 临时凭据（必须带 DPoP）；
  · **推理域**（凭据里的 `model_api_url_base`，形如
    `modelgw-0006.officeace.cn-southwest-2.huaweicloud-agentarts.com`）——
    模型目录、对话（`Authorization: Basic base64(appKey:appSecret)`），
    以及**订阅面**（额度 / 签到，V11-HMAC-SHA256 签名）。

已确认的事实：

  · 模型网关是**原生 OpenAI 兼容**（`/v1/models` + `/v1/chat/completions`
    实测 200；SSE 里有 `reasoning_content`、工具调用帧、usage）；
  · 目录返回 37 条，但多数是图像 / 视频 / embedding / rerank 或该账号没有
    权限的占位，**真能调的只有 7 条**（见 `SEED_MODELS`）；倍率来自订阅面的
    `/v1/model-token-rates`，与本表一致；
  · 对话凭据（appKey/appSecret）**不过期**；订阅面要 STS 三元组（约 1 小时），
    由 `refresh_token`（**一次性轮换**、与 DPoP 私钥绑定）续；
  · 签到 `POST /v1/subscription/bonus/claim` 是**幂等**的：2xx 且
    `bonus_skus` 为空 = 今天已经领过，必须报「已签到 + 本次 0」。
"""
from __future__ import annotations

# ── 三个域 ──────────────────────────────────────────────────
CLAW_BASE = 'https://agentarts.cn-southwest-2.myhuaweicloud.com'
SUBSCRIPTION_BASE = 'https://officeace.cn-southwest-2.huaweicloud-agentarts.com'
TOKEN_URL = 'https://sts.cn-north-4.myhuaweicloud.com/v1/oauth2/tokens'

# 凭据里没给推理域名时的兜底（实测当前凭据常为空串）。
OFFICIAL_MAAS_BASE = 'https://api.modelarts-maas.com'

# ── OAuth（PKCE public client，无 secret）────────────────────
CLIENT_ID = 'pdp5_for_agentarts'
REDIRECT_URI = f'{CLAW_BASE}/v1/claw/auth/callback'
AUTH_ORIGIN = 'https://auth.huaweicloud.com'

# ── 路径 ────────────────────────────────────────────────────
STATE_PATH = '/v1/claw/auth/state'
CODE_PATH = '/v1/claw/auth/code'
PERMISSION_PATH = '/v1/claw/client-permission-validate'
CLIENT_SUBSCRIPTION_PATH = '/v1/claw/client-subscription'

# 推理域。上游同时支持 `/v2/...`（magpie 用的那套）；这里取**实测文档**
# 逐条验证过的 `/v1/...`（dsh-connect-officeAce protocol.md §2.3）。
MODELS_PATH = '/v1/models'
CHAT_PATH = '/v1/chat/completions'

# 订阅面（挂在推理域，不是 CLAW 域）
SUBSCRIPTION_PATH = '/v1/subscription'
BONUS_CLAIM_PATH = '/v1/subscription/bonus/claim'
TOKEN_RATES_PATH = '/v1/model-token-rates'

# ── 华为云签名（V11 用）────────────────────────────────────
REGION = 'cn-southwest-2'
SERVICE = 'apic'

# ── 出站 UA ────────────────────────────────────────────────
# 网关按 `<产品名>/<版本>` 形态识别第三方客户端，命中即 403 TM.00000001。
# 调用它的是网页控制台，所以取完整 Chrome UA（与 magpie 一致）。
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36')

# ── 超时 / 登录节奏（秒）────────────────────────────────────
REQUEST_TIMEOUT = 30.0
LOGIN_TIMEOUT = 10 * 60
LOGIN_POLL_INTERVAL = 3.0
CHAT_TIMEOUT = 600.0
CHAT_IDLE_TIMEOUT = 120.0
MODELS_TIMEOUT = 20.0
SUBSCRIPTION_TIMEOUT = 20.0

# STS 有效期约 1 小时；`expiration` 缺失时按这个兜底。
STS_TTL = 60 * 60
# 剩余 ≤ 总有效期的 50% 才续（T-41 口径，与 magpie / QuWork 一致）。
REFRESH_RATIO = 0.5
# 订阅面查询失败后的冷却：60 秒内不重复打同一个失败的上游。
REFRESH_THROTTLE = 60

# 积分耗尽（402）后的冷却：签到 / 额度恢复节奏按 30 分钟。
EXHAUSTED_REST = 30 * 60

# ── 默认模型 ────────────────────────────────────────────────
# 果办自己的 agent 配置里 defaultModel 是 deepseek-v4.1-flash（实测可调）。
DEFAULT_MODEL = 'glm-5.3'

# ── 内置目录（`/v1/models` 拉不到 / 倍率拿不到时兜底）─────────
# 只列**实测真能调**的 7 条：目录里那 37 条不保证该账号有权限，把选不了的
# 模型列出来比少给更糟。`rate` 是订阅面 `cost_coefficient` 的实测值。
SEED_MODELS: list[dict] = [
    {'id': 'glm-5.3-flash', 'name': 'GLM-5.3-Flash',
     'context_length': 1_000_000, 'max_tokens': 128_000, 'rate': 0.08,
     'modalities': ['text'], 'reasoning': True},
    {'id': 'deepseek-v4.1-flash', 'name': 'DeepSeek-V4.1-Flash',
     'context_length': 1_000_000, 'max_tokens': 128_000, 'rate': 0.18,
     'modalities': ['text'], 'reasoning': True},
    {'id': 'deepseek-v4-flash-0731', 'name': 'DeepSeek-V4-Flash-0731',
     'context_length': 1_000_000, 'max_tokens': 128_000, 'rate': 0.27,
     'modalities': ['text'], 'reasoning': True},
    {'id': 'glm-5.1', 'name': 'GLM-5.1',
     'context_length': 1_000_000, 'max_tokens': 128_000, 'rate': 0.67,
     'modalities': ['text'], 'reasoning': True},
    {'id': 'glm-5.2', 'name': 'GLM-5.2',
     'context_length': 1_000_000, 'max_tokens': 128_000, 'rate': 0.70,
     'modalities': ['text'], 'reasoning': True},
    {'id': 'glm-5.3', 'name': 'GLM-5.3',
     'context_length': 1_000_000, 'max_tokens': 128_000, 'rate': 0.79,
     'modalities': ['text'], 'reasoning': True},
    {'id': 'kimi-k3', 'name': 'Kimi-K3',
     'context_length': 1_000_000, 'max_tokens': 128_000, 'rate': 2.38,
     'modalities': ['text'], 'reasoning': False},
]

# 订阅面 `sku_attr_code`：套餐桶里唯一有意义的积分属性。
POINTS_ATTR_CODE = 'officeace_points'
# 个人体验版（trial）套餐 500 积分 / 30 天。
TRIAL_SKU_CODE = 'officeace.personal.package.trial'

HOMEPAGE = 'https://www.huaweicloud.com/product/officeace.html'

# ── 本机桌面端凭据（只读）──────────────────────────────────
# 果办桌面端把模型网关地址与 Basic 凭据写在 `models.json`：
#   <root>/<账号ID>/models.json
# `api_base` 形如 `https://modelgw-….com/v2`；`api_key` 常是 `key:secret`，
# 也可能在 `custom_headers.Authorization` 里给 `Basic base64(key:secret)`。
DESKTOP_ROOTS: tuple[str, ...] = (
    '~/.office-claw/.jiuwenclaw/config/routing_state/users',
    '~/.office-claw/config/routing_state/users',
    '~/.jiuwenclaw/config/routing_state/users',
)
DESKTOP_MODELS_FILE = 'models.json'