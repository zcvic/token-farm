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

  · 模型网关是**原生 OpenAI 兼容**（`/v2/models` + `/v2/chat/completions`
    实测 200；SSE 里有 `reasoning_content`、工具调用帧、usage）。`/v1`
    路径会落到 `/inference/v1/chat/completions` 并对 deepseek-v4.1-flash
    等模型回 404 `ModelArts.81016`，不要再用；
  · 目录返回 20+ 条，但混着 router / test / 图像 / 视频 / embedding 占位，
    且订阅面倍率表也包含已下线的旧 id（实测 401 `81003` / 404 `81009`）；
    官方客户端 1.13.0 用内置白名单过滤，**当前可见可调的是 7 条**
    （见 `SEED_MODELS`），并会把 `deepseek-v4.1-flash` 等旧别名归一到
    `deepseek-v4.1-flash-1017`（见 `MODEL_ALIASES`）；
  · 模型调用还需带计费归因头 `x-officeace-client` /
    `x-officeace-message-meta` / `x-span-id`（官方桌面端实测请求头），
    缺了不一定立刻报错，但会影响积分明细归因；
  · 对话凭据（appKey/appSecret）**不过期**；订阅面要 STS 三元组（约 1 小时），
    由 `refresh_token`（**一次性轮换**、与 DPoP 私钥绑定）续；
  · 签到 `POST /v1/subscription/bonus/claim` 是**幂等**的：2xx 且
    `bonus_skus` 为空 = 今天已经领过，必须报「已签到 + 本次 0」。
"""
from __future__ import annotations

# ── 三个域 ──────────────────────────────────────────────────
CLAW_BASE = 'https://agentarts.cn-southwest-2.myhuaweicloud.com'
SUBSCRIPTION_BASE = 'https://officeace.cn-southwest-2.huaweicloud-agentarts.com'
IAM_BASE = 'https://sts.cn-north-4.myhuaweicloud.com'
TOKEN_PATH = '/v1/oauth2/tokens'
TOKEN_URL = f'{IAM_BASE}{TOKEN_PATH}'
# 华为云 IAM keystone（补查 project_id）与 IAMv3 临时凭据交换。
IAM_KEYSTONE_BASE = 'https://iam.myhuaweicloud.com'
IAM_PROJECTS_PATH = '/v3/projects'
IAM_SECURITY_TOKEN_URL = (
    'https://iam.myhuaweicloud.com/v3.0/OS-CREDENTIAL/securitytokens')
IAM_V3_CREDENTIAL_DURATION_SECONDS = 24 * 60 * 60
VPC_PORTS_PATH = '/v1/ports'

# 凭据里没给推理域名时的兜底（实测当前凭据常为空串）。
OFFICIAL_MAAS_BASE = 'https://api.modelarts-maas.com'

# ── OAuth（PKCE public client，无 secret）────────────────────
CLIENT_ID = 'pdp5_for_agentarts'
REDIRECT_URI = f'{CLAW_BASE}/v1/claw/auth/callback'
AUTH_ORIGIN = 'https://auth.huaweicloud.com'
# 华为云登录页附带的两张 CDN 背景图（与果办客户端同口径，纯展示参数）。
LOGIN_BG_IMAGE_URL = (
    'https://res.hc-cdn.com/AgentArts-Console/26.4.7/hws/assets/login/bg2.png')
LOGIN_PORTAL_IMAGE_URL = (
    'https://res.hc-cdn.com/AgentArts-Console/26.4.7/hws/assets/login/ad2.png')

# ── 企业版（OfficeAce 企业中心两步鉴权）──────────────────────
ENTERPRISE_CENTER_BASE = 'https://officeace.chat.huaweicloud-agentarts.com'
ENTERPRISE_AUTH_PATH = '/v1/appapi/auth/enterprise/validate-iam-user'
ENTERPRISE_TOKEN_PATH = '/v1/appapi/session/token'
ENTERPRISE_SUBSCRIPTION_PATH = '/v1/appapi/control/subscription'
ENTERPRISE_SESSION_REFRESH_THRESHOLD_MS = 24 * 60 * 60 * 1000
# 企业版 OfficeAceToken 有效期以天计：剩余不足 24h 才重跑两步鉴权。
ENTERPRISE_SESSION_REFRESH_THRESHOLD = ENTERPRISE_SESSION_REFRESH_THRESHOLD_MS // 1000

# ── 路径 ────────────────────────────────────────────────────
STATE_PATH = '/v1/claw/auth/state'
CODE_PATH = '/v1/claw/auth/code'
PERMISSION_PATH = '/v1/claw/client-permission-validate'
CLIENT_SUBSCRIPTION_PATH = '/v1/claw/client-subscription'

# 推理域（模型网关）。上游现在只保证 `/v2/...` 可用：`/v1/chat/completions`
# 会落到 ModelArts 的 `/inference/v1/chat/completions`，对 deepseek-v4.1-flash
# 等模型直接回 404 `ModelArts.81016`（MaaS 标准 API V1 已停止演进，新模型只
# 开 V2）。桌面端 `models.json` 的 `api_base` 也是 `…/v2`；社区实现全部走
# `/v2/models` + `/v2/chat/completions`。
MODELS_PATH = '/v2/models'
CHAT_PATH = '/v2/chat/completions'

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
# 登录/刷新后补拉模型凭据的独立超时（避免权限服务拖慢刷新锁的释放）。
MODEL_INFO_REFRESH_TIMEOUT_MS = 1500
MODEL_INFO_REFRESH_TIMEOUT = MODEL_INFO_REFRESH_TIMEOUT_MS / 1000
PERSONAL_MODEL_INFO_REFRESH_TIMEOUT_MS = MODEL_INFO_REFRESH_TIMEOUT_MS
ENTERPRISE_TIMEOUT = 15.0

# 邀请码 / 开通接口的错误码（与客户端同一套文案）。
PROMOTION_CODE_ERROR_CODES = (
    'AgentArts.00000104',
    'AgentArts.11000008',
    'AgentArts.11000009',
    'common.01010003',
    'common.01010004',
)
PROMOTION_CODE_ERROR_MESSAGES = {
    'AgentArts.00000104': '您的权限不足，请配置对应的权限',
    'AgentArts.11000008': '邀请码无效，请重新输入',
    'AgentArts.11000009': '邀请码不存在或者今日邀请码配额已用完',
    'common.01010003': '当前用户缺少admin权限，如需进行此操作，请联系主账号添加权限，或由主账号直接完成相关操作',
    'common.01010004': (
        '请确认账号状态，是否已<a href="https://support.huaweicloud.com/'
        'usermanual-account/account_auth_00001.html" target="_blank" '
        'rel="noreferrer">实名认证</a>或<a href="https://support.huaweicloud.com/'
        'billing_faq/billing_faq_1000000.html" target="_blank" rel="noreferrer">'
        '非欠费</a>状态。'),
}

# STS 有效期约 1 小时；`expiration` 缺失时按这个兜底。
STS_TTL = 60 * 60
# 华为 IAM 通常不返回 refresh_expires_at，按 30 天估算。
REFRESH_TOKEN_TTL = 30 * 24 * 60 * 60
# 响应 Date 头与本机时钟偏差达到 1 秒才持久化（Date 头秒级截断，噪声无意义）。
CLOCK_OFFSET_THRESHOLD_MS = 1000
# 偏差超过 1 分钟视为本机系统时间与服务器明显不一致。
CLOCK_SKEW_THRESHOLD_MS = 60 * 1000
# 剩余 ≤ 总有效期的 50% 才续（T-41 口径，与 magpie / QuWork 一致）。
REFRESH_RATIO = 0.5
# 订阅面查询失败后的冷却：60 秒内不重复打同一个失败的上游。
REFRESH_THROTTLE = 60

# 积分耗尽（402）后的冷却：签到 / 额度恢复节奏按 30 分钟。
EXHAUSTED_REST = 30 * 60

# ── 默认模型 ────────────────────────────────────────────────
# 官方桌面端（1.13.0）默认模型是 deepseek-v4.1-flash-1017；旧别名
# `deepseek-v4.1-flash` / `deepseek-v4-flash-0731` 在客户端里也统一映射到它。
DEFAULT_MODEL = 'deepseek-v4.1-flash-1017'

# 官方客户端会把已下线的旧 id 静默改成新快照（与 1.13.0 的 model alias
# 表同口径），避免老客户端 / 老缓存里保存的模型名直接 404 / 401。
MODEL_ALIASES: dict[str, str] = {
    'deepseek-v4-flash': 'deepseek-v4.1-flash-1017',
    'deepseek-v4-flash-0731': 'deepseek-v4.1-flash-1017',
    'deepseek-v4.1-flash': 'deepseek-v4.1-flash-1017',
}

# ── 内置目录（`/v2/models` 拉不到时兜底 / 官方支持白名单）─────
# 按官方客户端 1.13.0 的可见模型白名单（`qt`）与 `/v2/models` 实际条目交集
# 只留这 7 条：`/v2/models` 还会返回 20+ 条 router / test / 图像等占位，而
# 订阅面的倍率表也包含已下线的 glm-5.1 / deepseek-v4-flash-0731（实测分别
# 404 / 401 81003），都不能直接当可调清单。`rate` 是订阅面实测倍率。
SEED_MODELS: list[dict] = [
    {'id': 'glm-5.3', 'name': 'GLM-5.3',
     'context_length': 1_000_000, 'max_tokens': 128_000, 'rate': 0.79,
     'modalities': ['text'], 'reasoning': True},
    {'id': 'glm-5.2', 'name': 'GLM-5.2',
     'context_length': 196_608, 'max_tokens': 128_000, 'rate': 0.70,
     'modalities': ['text'], 'reasoning': True},
    {'id': 'glm-5.3-flash', 'name': 'GLM-5.3-Flash',
     'context_length': 1_000_000, 'max_tokens': 128_000, 'rate': 0.08,
     'modalities': ['text'], 'reasoning': True},
    {'id': 'kimi-k3', 'name': 'Kimi-K3',
     'context_length': 1_000_000, 'max_tokens': 128_000, 'rate': 2.38,
     'modalities': ['text'], 'reasoning': False},
    {'id': 'kimi-k3.1-pro-highspeed', 'name': 'Kimi-K3.1-Pro-Highspeed',
     'context_length': 1_000_000, 'max_tokens': 128_000, 'rate': 3.25,
     'modalities': ['text'], 'reasoning': False},
    {'id': 'deepseek-v4.1-flash-1017', 'name': 'DeepSeek-V4.1-Flash-1017',
     'context_length': 1_000_000, 'max_tokens': 393_216, 'rate': 0.18,
     'modalities': ['text'], 'reasoning': True},
    {'id': 'openpangu-2.1-pro', 'name': 'openPangu-2.1-Pro',
     'context_length': 524_288, 'max_tokens': 131_072, 'rate': 0.07,
     'modalities': ['text'], 'reasoning': True},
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

# ── 永久 AK/SK（华为云 IAM）直连 ────────────────────────────
# 参考实现 magpie-officeace-aksk 的协议事实：
#   · 控制面 agentarts.<region>（可用 OFFICEACE_CLOUD_BASE 覆盖）做 CPV，
#     SDK-HMAC-SHA256 签 host / x-sdk-date / x-subscription-type: v2；
#   · 推理 / 订阅面走账号网关 host（baseUrl 去掉 /v2），V11-HMAC-SHA256
#     用永久 AK/SK，不带 security-token；GET /v1/subscription 与
#     POST /v1/subscription/bonus/claim（body 空串）；
#   · 推理域 `baseUrl`（默认 DEFAULT_GATEWAY + `/v2`）+ `/models`、
#     `/chat/completions`，Basic base64(appKey:appSecret)，UA = OfficeAce/1.0。
DEFAULT_GATEWAY = (
    'https://modelgw-0004.officeace.cn-southwest-2.huaweicloud-agentarts.com')
AKSK_UA = 'OfficeAce/1.0'
# [id, name, context, efforts]
AKSK_MODELS: list[tuple[str, str, int, tuple[str, ...]]] = [
    ('deepseek-v4.1-flash', 'DeepSeek-V4.1-Flash', 1_000_000, ('high',)),
    ('deepseek-v4-flash', 'DeepSeek-V4-Flash', 1_000_000, ()),
    ('deepseek-v4-pro', 'DeepSeek-V4-Pro', 1_000_000, ('high',)),
    ('deepseek-v4-flash-0731', 'DeepSeek-V4-Flash-0731', 1_000_000, ()),
    ('deepseek-v3.2', 'DeepSeek-V3.2', 128_000, ('high',)),
    ('deepseek-r1-250528', 'DeepSeek-R1-250528', 128_000, ('high',)),
    ('glm-5.3', 'GLM-5.3', 198_000, ()),
    ('glm-5.2', 'GLM-5.2', 198_000, ('high',)),
    ('glm-5.1', 'GLM-5.1', 198_000, ('high',)),
    ('kimi-k2.6', 'Kimi-K2.6', 256_000, ()),
    ('qwen3-32b', 'Qwen3-32B', 128_000, ()),
    ('qwen3-30b-a3b', 'Qwen3-30B-A3B', 128_000, ()),
    ('openpangu-2.0-pro', 'openPangu-2.0-Pro', 128_000, ()),
    ('openpangu-2.0-flash', 'openPangu-2.0-Flash', 128_000, ()),
]
AKSK_MODELS_PATH = '/models'
AKSK_CHAT_PATH = '/chat/completions'
AKSK_MAX_OUTPUT_TOKENS = 131072
AKSK_THINKING_ALLOWANCE = 1024
AKSK_TINY_MAX_TOKENS = 16
AKSK_EXHAUSTED_HINT = (
    "this OfficeAce account's credits are spent; check the account's packages")


def aksk_cloud_base() -> str:
    """控制面基址：`OFFICEACE_CLOUD_BASE` 优先，动态读取便于测试注入。"""
    import os
    raw = os.environ.get('OFFICEACE_CLOUD_BASE')
    text = raw.strip() if isinstance(raw, str) else ''
    return (text or CLAW_BASE).rstrip('/')