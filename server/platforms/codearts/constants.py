"""华为云 CodeArts 码道（CodeArts Agent）协议常量。

协议事实来自官方客户端逆向与真机抓包（见 `docs/reference/codearts-ref.txt`）：

  · 登录是华为云 OAuth2（PKCE），token 端点 `sts.cn-north-4` 的
    `/v1/oauth2/tokens`，请求必须带 **DPoP** 证明；
  · 拿到的是 STS 临时凭证：`access_key_id` / `secret_access_key` /
    `security_token`（= 对话用的 `x-auth-token`），有效期约 1 小时；
  · 所有业务请求都要再做一次华为云 `SDK-HMAC-SHA256` 的 AK/SK 签名；
  · `refresh_token` 与 `client_id`、DPoP 私钥三者绑定，且**一次性轮换**；
  · 对话走 `/api/v2/chat/completions`（原生 OpenAI 形状），SSE 里的 `text`
    字段是**累计全文**，不是增量；
  · 模型来自三路：agent-center、`/v1/model/builtin`、限时福利网关；
  · 每日积分靠 `/v1/ops/delivery|claim|confirm` 三步领取。

这里只放地址、稳定常量与离线兜底；协议解析在 `client.py`，签名在
`signer.py`，DPoP 在 `dpop.py`，账号存储策略在 `store.py`。
"""
from __future__ import annotations

import os

# ── 上游 ────────────────────────────────────────────────────
# 商业版 cn-north-4：product.json 里 chatDomain = codeGenDomain = snapEngineDomain。
# 允许 `CODEARTS_SNAP_HOST` 覆盖（调试 / 本地测试）。
SNAP_HOST = (os.environ.get('CODEARTS_SNAP_HOST')
             or 'https://snap-access.cn-north-4.myhuaweicloud.com').rstrip('/')
SNAP_MANAGER = f'{SNAP_HOST}/snap-manager'
PORTAL_HOST = 'https://codearts.huaweicloud.com/portal'
BENEFIT_HOST = 'https://opengw.developer.huaweicloud.com'
STS_HOST = 'https://sts.cn-north-4.myhuaweicloud.com'

# 端点（都相对上面各自的主机）。
EP_CHAT_V2 = '/api/v2/chat/completions'
EP_AGENT_LIST = '/v1/agent-center/agents/useragents'
EP_AGENT_DETAIL = '/v1/agent-center/agents/detail'
EP_MODEL_BUILTIN = '/v1/model/builtin'
EP_LOGIN_TICKET = '/v1/login/ticket'
EP_OAUTH_TOKENS = '/v1/oauth2/tokens'
EP_CURRENT_USER = '/v1/current/user'
EP_CALLER_IDENTITY = '/v5/caller-identity'
EP_BENEFIT_CONFIG = '/api/v1/gateway/config'
EP_BENEFIT_CLAIM = '/api/v1/benefit/claim'
EP_CREDIT_DELIVERY = '/v1/ops/delivery'
EP_CREDIT_CLAIM = '/v1/ops/claim'
EP_CREDIT_CONFIRM = '/v1/ops/confirm'
# 积分套餐余额（桌面端右上角那个数）。挂在 `/snap-manager` 下，与
# `/v1/current/user` 同一套 AK/SK 签名 + `x-auth-token`，不是 `/v1/ops/*`。
EP_CREDIT_STATISTICS = '/v1/statistics/plugin'

TOKEN_URL = STS_HOST + EP_OAUTH_TOKENS

# 官方 CodeArts Agent 插件的 uri_scheme。refresh_token 与它绑定：换一个
# client_id 刷新会被 STS 拒（`invalid client id`）。
# 26.11 安装版：插件 package.json 的 name = codearts-snap（旧版 codearts-agent）。
CLIENT_ID = 'codearts-snap'
# 授权页要求这两个头 / 参数，且 `code_challenge_method` 只认 "SHA-256"
# （不是标准写法 `S256`）。
# 商业版 Ff() 返回 "snap" → plugin-name = snap_vscode（旧版 snap_AIIDE）。
PLUGIN_NAME = 'snap_vscode'
PLUGIN_VERSION = '26.11.300'
REDIRECT_PATH = '/oauth/callback'
CODE_CHALLENGE_METHOD = 'SHA-256'

# 对话 / 目录接口的客户端标识。
APP_ID = 'CodeAgent3.0'
LANGUAGE = 'zh-cn'
AGENT_TYPE_PROMPT_CENTER = 'PromptCenter'
AGENT_TYPE_AGENT_CENTER = 'AgentCenter'
# agent-center 列表的默认筛选（26.11 内核实测）。不带 agent_tag 时返回的是
# 另一套 OMO / 团队智能体，`gpts.models` 不是用户可见的内置模型。
AGENT_TAG = 'CodeArts Doer for coding'
HEADER_MAAS_TYPE = 'maas_type'
MAAS_BENEFIT = 'benefit'
# 积分活动只走 IDE 渠道。
CREDIT_CHANNEL = 'IDE'
# 只处理「每日签到」与「新用户注册」两类活动，按 type 识别（ID 会变）：
#   2026-11 实测：34 =「每日签到领50积分」(USER_LOGIN, MANUAL_CLAIM)，
#                  62 =「新用户注册送 300 积分」(NEW_USER_REGISTER, AUTO_GRANT)；
#   旧版是 1 / 4。学生认证（STUDENT_CERTIFIED）需要人工认证，绝不自动领。
CREDIT_CAMPAIGN_TYPES = ('USER_LOGIN', 'NEW_USER_REGISTER')
# type 缺失时的 ID 兜底（含旧版 1 / 4）。
CREDIT_CAMPAIGNS = (1, 4, 34, 62)

# ── 令牌寿命（上游不给到期时间时兜底）──────────────────────
# STS 临时凭证约 1 小时；refresh token 的寿命上游不回，按 30 天保守估算
# （只用于「按剩余寿命巡检」，不参与对话选路）。
ACCESS_TTL_SECONDS = 60 * 60
REFRESH_TTL_SECONDS = 30 * 24 * 60 * 60
# 提前 10 分钟换新：签名请求的往返 + 时钟偏差都在这个窗口内消化。
TOKEN_SKEW_SECONDS = 10 * 60
# 刷新失败（非鉴权类）后的冷却：一次性 refresh token 不能每个请求都打一次。
REFRESH_FAIL_COOLDOWN = 60

# ── 超时（秒）──────────────────────────────────────────────
TOKEN_TIMEOUT = 20.0
CATALOG_TIMEOUT = 20.0
CHAT_TIMEOUT = 600.0
CHAT_IDLE_TIMEOUT = 120.0
CREDITS_TIMEOUT = 20.0

# ── 模型目录 ───────────────────────────────────────────────
# 目录按账号发现、按账号隔离（福利是授予到账号的），单账号缓存 1 小时。
CATALOG_TTL_SECONDS = 3600
# 某一路来源连续失败后的退避窗口。
CATALOG_SOURCE_BACKOFF = 5 * 60

# ── 永久 AK/SK 直连（参考 magpie-officeace-aksk） ────────────
AKSK_CHAT_API_BASE = SNAP_HOST + '/api/v2'
AKSK_STATISTICS_URL = SNAP_HOST + '/snap-manager/v1/statistics/plugin'
AKSK_MODELS_URL = SNAP_HOST + '/v1/model/builtin'
AKSK_PACKAGE_CREDIT_PAGE_URL = SNAP_HOST + '/snap-manager/v1/package/credit/page'
AKSK_CREDIT_OVERVIEW_URL = SNAP_HOST + '/v1/ops/credit/overview'
AKSK_CREDIT_CAMPAIGN_URL = (SNAP_HOST
                            + '/v1/ops/credit/campaign/{campaign_id}'
                            + '?pageNum=1&pageSize=100')
AKSK_PACKAGE_CREDIT_QUERIES = (
    {'pageNum': 1, 'pageSize': 100, 'sortField': 'created_time',
     'sortOrder': 'desc', 'packageTypes': ['basic', 'ondemand']},
    {'pageNum': 1, 'pageSize': 100, 'packageTypes': ['bonus']},
)
# snap-access 路由用的非签名头（签进签名里反而被拒）。
AKSK_SNAP_HEADERS = {'Agent-Type': 'PromptCenter', 'X-Language': 'zh-cn'}
AKSK_SESSION_LIMIT_ERROR = 'TM.00001041'
AKSK_SESSION_RETRY_DELAYS_MS = (2000, 4000, 6000, 8000, 10000)
AKSK_SESSION_RETRY_BUDGET_MS = 150000
AKSK_MAX_OUTPUT_TOKENS = 65536
AKSK_SSE_PEEK_LIMIT = 16 * 1024
AKSK_ENABLE_THINKING = {'type': 'enabled'}
AKSK_CREDIT_METRIC_LABELS = {
    'usageTotalPackageCredit': '总积分',
    'usageBasicPackageCredit': '基础积分包',
    'usageOnDemandPackageCredit': '按需积分包',
    'usageBonusPackageCredit': '赠送积分包',
}
AKSK_TOTAL_CREDIT_METRIC = 'usageTotalPackageCredit'
AKSK_MONTHLY_CREDIT_METRICS = (
    'usageTotalPackageCredit', 'usageBasicPackageCredit')
AKSK_PACKAGE_TYPE_METRICS = {
    'basic': 'usageBasicPackageCredit',
    'ondemand': 'usageOnDemandPackageCredit',
    'bonus': 'usageBonusPackageCredit',
}
AKSK_CREDIT_BATCHES_TTL_SECONDS = 10 * 60
AKSK_TOOL_NAME_LIMIT = 64
AKSK_TOOL_NAME_KEEP = 55
AKSK_CATALOG = (
    ('GLM-5.2', 'GLM-5.2'),
    ('GLM-5.1', 'GLM-5.1'),
    ('glm-5.3-flash', 'GLM-5.3 Flash'),
    ('openpangu-2.0-flash', 'openPangu 2.0 Flash'),
    ('openpangu-2.0-pro', 'openPangu 2.0 Pro'),
    ('deepseek-v4-flash-0731', 'DeepSeek V4 Flash'),
    ('deepseek-v4-pro-0813', 'DeepSeek V4 Pro'),
    ('deepseek-v4.1-flash', 'DeepSeek V4.1 Flash'),
)
AKSK_CONTEXT_WINDOWS = {
    'GLM-5.2': 202752,
    'glm-5.3-flash': 1048576,
    'deepseek-v4-flash': 1048576,
    'deepseek-v4-pro': 1048576,
    'deepseek-v4.1-flash': 1000000,
}

# 冷启动种子：首次发现前也要能给出模型列表。名单取自 26.11.302 安装版
# `/v1/model/builtin` 的实测结果（9 个 admin 模型，channel_source=codearts）。
# 26.10 起「限时体验」模型（glm-5.3 / glm-5.3-flash / deepseek-v4.1-flash-1017 /
# kimi-k3 / kimi-k3.1-pro）已注册进内置模型表，客户端不再给它们带
# `maas_type: benefit`；福利网关仍单独存在，发现到才标福利。
SEED_MODELS: tuple[str, ...] = (
    'GLM-5.2',
    'glm-5.3',
    'glm-5.3-flash',
    'glm-5.2-sft-harmony',
    'deepseek-v4.1-flash-1017',
    'kimi-k3',
    'kimi-k3.1-pro',
    'openpangu-2.1-pro',
    'speed',
)
SEED_BENEFIT_MODELS: tuple[str, ...] = ()
# 旧版小写别名 → 上游注册名。上游按注册名**精确匹配（区分大小写）**，
# 而客户端习惯写小写。只保留 26.11 仍可用的模型；旧模型（GLM-5.1 / GLM-4.7 /
# Qwen3-VL 等）不再映射到已下线 ID，交给上游报 `not registered`。
STATIC_ALIASES: dict[str, str] = {
    'snap-chat': 'GLM-5.2',
    'glm-5.2': 'GLM-5.2',
    'glm-5.3': 'glm-5.3',
    'glm-5.3-flash': 'glm-5.3-flash',
    'glm-5.2-sft-harmony': 'glm-5.2-sft-harmony',
    'glm-5.2-arkts-spark': 'glm-5.2-sft-harmony',
    'deepseek-v4.1-flash-1017': 'deepseek-v4.1-flash-1017',
    'deepseek-v4.1-flash': 'deepseek-v4.1-flash-1017',
    'kimi-k3': 'kimi-k3',
    'kimi-k3.1-pro': 'kimi-k3.1-pro',
    'openpangu-2.1-pro': 'openpangu-2.1-pro',
    'speed': 'speed',
}
# 目录里没有模型时的兜底默认（与种子第一项一致）。
DEFAULT_MODEL = 'GLM-5.2'
DEFAULT_CONTEXT_WINDOW = 202_752
DEFAULT_MAX_TOKENS = 65_536

# ── 错误码 ─────────────────────────────────────────────────
# 账号级并发 / 限流。
RATE_LIMIT_MARKERS = ('tm.00001041', 'tpm', '并发会话', '429')
# 「该账号用不了这个模型」：客户端问题，不是账号故障。
MODEL_ERROR_MARKERS = (
    'inferhub.002002009', 'not registered', '4004.200', 'benefit not found',
    'tm.000010051', '无权调用该模型',
)
# 请求参数无效（客户端问题）。
BAD_REQUEST_MARKERS = (
    'inferhub.001001005', 'request param is invalid',
    'inferhub.001001014', 'tool type is invalid',
    'inferhub.001001028', 'top_p cannot be zero',
    'inferhub.001001017', 'length over limit',
)
# 上游该账号排队已满（TPM / 并发会话 / 429）：换一个号即可，不冷却账号。
QUEUE_LIMIT_MARKERS = (
    'tm.00001041', '并发会话', 'inferhub.modelarts.81111.429', 'tpm limit',
)
# 华为平台侧抖动（与账号无关）：不能冷却账号，也不能把模型标记为不可用。
GATEWAY_TRANSIENT_MARKERS = (
    'inferhub.apig.0101.404',
    'the api does not exist or has not been published',
)
# 华为 CloudWAF 显式拦截页：本次请求的终点，换号只会再被拦一次。
WAF_BLOCK_CODE = 'inferhub.maas.003002002.502'
WAF_BLOCK_MARKERS = ('cloudwaf', '访问被拦截')
# 内容安全拒答（raccoon/coding2api `c006bd1e5b9f`）：CodeArts 的
# `InferHub.ModelArts.81011.403` 是**请求内容**触发的拒答，与账号状态无关。
# 命中后不得换号 / 冷却 / 禁用账号：按客户端问题回 400、归因发起者。
# 判据用完整错误码 + 拒答文案，**不做裸数字子串匹配**——错误体里的
# requestId / traceid 常带数字串，裸匹配 "81011" 会把正常失败误判成内容拒答。
CONTENT_REJECTION_CODE = 'inferhub.modelarts.81011.403'
CONTENT_REJECTION_MARKERS = (
    'content safety', '内容安全', '内容审核', '违规内容', '拒绝生成',
    '敏感内容', '不合规',
)
# refresh token 终态失效：继续重试没有意义，必须重新登录。
REFRESH_EXPIRED_MARKERS = (
    'invalid_grant', 'expiredrefreshtoken', 'invaliddpopheader',
    'invalid client id', 'has been used',
)


def is_model_error(text: object) -> bool:
    """是否是「模型 ID / 权限」类错误（可换一种拼写重试一次）。"""
    low = str(text or '').lower()
    return any(marker in low for marker in MODEL_ERROR_MARKERS)


def is_rate_limited(text: object) -> bool:
    low = str(text or '').lower()
    return any(marker in low for marker in RATE_LIMIT_MARKERS)


def is_bad_request(text: object) -> bool:
    low = str(text or '').lower()
    return any(marker in low for marker in BAD_REQUEST_MARKERS)


def is_queue_limit(text: object) -> bool:
    """账号级排队已满：换号可解，不冷却账号。"""
    low = str(text or '').lower()
    return any(marker in low for marker in QUEUE_LIMIT_MARKERS)


def is_gateway_transient(text: object) -> bool:
    """华为 APIG / WAF 平台侧抖动：与账号状态无关。"""
    low = str(text or '').lower()
    if any(marker in low for marker in GATEWAY_TRANSIENT_MARKERS):
        return True
    return is_waf_block(text)


def is_waf_block(text: object) -> bool:
    """显式 CloudWAF 拦截：只认线上实测到的错误码 + 页面签名。"""
    low = str(text or '').lower()
    return WAF_BLOCK_CODE in low and any(
        marker in low for marker in WAF_BLOCK_MARKERS)


def is_content_rejection(text: object) -> bool:
    """内容安全拒答：请求内容触发、与账号无关，不得换号 / 冷却 / 禁用。

    只认完整错误码（`InferHub.ModelArts.81011.403`）或明确拒答文案；
    **不做裸数字子串匹配**（请求 id 里的数字串会误命中）。
    """
    low = str(text or '').lower()
    return CONTENT_REJECTION_CODE in low or any(
        marker in low for marker in CONTENT_REJECTION_MARKERS)


def is_refresh_expired(text: object) -> bool:
    low = str(text or '').lower()
    return any(marker in low for marker in REFRESH_EXPIRED_MARKERS)
