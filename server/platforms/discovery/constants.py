"""Discovery（Intern TokenPlan / 书生·端砚）协议常量。

协议事实有两个来源：

  · 对话 / 模型目录 / 额度探针 —— 社区实现 `ZFXing-lite/discovery2api`（MIT）
    的 `internal/keypool`、`internal/credits`、`internal/config` 与 `server.go`
    的实测记录（2026-11）；
  · 墨点余额与免费墨点签到 —— `magpie-community/plugins` 的 `packages/inkstone`
    （MIT，`@magpie-community/opencode-inkstone-auth` 0.1.13 源码）里的
    `lib/protocol.mjs`、`lib/quota.mjs` 与 `index.mjs`（2026-12）。

已确认的协议事实：

  · 凭证有两种，互相独立：
      - **API Key**（约 6 个月有效）：`Authorization: Bearer <key>` 打
        `discovery-api.intern-ai.org.cn/v1`，管对话与模型目录；
      - **控制台 Token**（网页登录态 `uaa-token` cookie 的值）：控制台接口
        `/api/tokenplan/v1/*` 认的是 `Authorization: Bearer <token>`，管墨点
        余额与免费墨点领取。两种凭据都**没有 refresh token**。
  · 对话 / 模型列表都在同一个 base 下（`/v1/chat/completions`、`/v1/models`），
    OpenAI 兼容，流式 / 非流式都支持；
  · **按账户限流**：同一账户下的多把 Key 共享余额与配额，多 Key 不叠加；
  · 控制台接口的请求必须带浏览器形状的头（origin / referer / sec-fetch-* /
    sec-ch-ua），WAF 会拒绝裸请求；
  · 免费墨点领取是**幂等**的（`POST /users/free-grant`，`data.has_received`
    为 true = 已领到），未绑定手机号回 `code -15900`。

这里只放地址与稳定常量；协议细节在 `client.py`，账号存储策略在 `store.py`。
"""
from __future__ import annotations

# ── 上游（对话 / 模型目录）──────────────────────────────────
BASE_URL = 'https://discovery-api.intern-ai.org.cn'
CHAT_PATH = '/v1/chat/completions'
MODELS_PATH = '/v1/models'

# ── 控制台（墨点余额 / 免费墨点签到 / API Key 管理）──────────
CONSOLE_URL = 'https://discovery.intern-ai.org.cn'
CONSOLE_LOGIN_URL = f'{CONSOLE_URL}/token-plan/home'
CONSOLE_API = '/api/tokenplan/v1'
CREDITS_BALANCE_PATH = f'{CONSOLE_API}/credits/balance'
CREDITS_PACKAGES_PATH = f'{CONSOLE_API}/credits/packages'
FREE_GRANT_PATH = f'{CONSOLE_API}/users/free-grant'
USERS_VALIDATE_PATH = f'{CONSOLE_API}/users/validate'
# 免登录的公开模型目录：给上下文长度、输入类型、能力与墨点单价，也列出
# `supported_protocols`（`openai_chat` / `anthropic_messages` /
# `openai_responses`）。控制台前端用的就是它，不需要任何 Cookie / Key。
PUBLIC_MODELS_PATH = f'{CONSOLE_API}/public/models'
PUBLIC_MODELS_PAGE_SIZE = 50
# Key 管理只认会话 Cookie（`Cookie: uaa-token=…`），额度接口则只认
# `Authorization: Bearer`——两套头不能混用。
CONSOLE_KEYS_PATH = f'{CONSOLE_API}/keys'
CONSOLE_KEY_LIMIT = 10
# 控制台会话 Cookie 的域与名字：浏览器登录自动抓取时按它筛选。
CONSOLE_COOKIE_DOMAIN = 'intern-ai.org.cn'
CONSOLE_COOKIE_NAME = 'uaa-token'

# 控制台前端的来源标记：缺了 origin / referer / sec-fetch-* 会被 WAF 拒。
CONSOLE_REFERER = f'{CONSOLE_URL}/token-plan/home'
CONSOLE_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36')
CONSOLE_TIMEOUT = 20.0

# 控制台业务码：HTTP 200 + 非 0 code 也是错误。
CODE_PHONE_REQUIRED = -15900
CODE_NOT_AUTH = -10002
# Key 管理（2026-11 实测 + 参考实现 inkstone keys.mjs）：
#   -15100 创建 Key 被软风控（稍后重试即可）；
#   -15108 创建成功但响应没带明文（只能让用户去控制台复制）；
#   -15109 Key 名已被占用（换一个名字重试）。
CODE_KEY_RATE_LIMITED = -15100
CODE_KEY_NO_PLAINTEXT = -15108
CODE_KEY_NAME_CONFLICT = -15109

# 参考实现的 `default-model`：上游只暴露一个聚合模型时，这个值永远可用。
DEFAULT_MODEL = 'auto'

# 与网页控制台一致的来源标记。上游对 UA 不敏感，但空 UA 会被网关当脚本流量。
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/120.0 Safari/537.36')

# ── 超时（秒）──────────────────────────────────────────────
MODELS_TIMEOUT = 15.0
CHAT_TIMEOUT = 600.0
CHAT_IDLE_TIMEOUT = 120.0

# ── 错误码 ──────────────────────────────────────────────────
# 上游错误体是 `{error: {code, message}, trace_id, request_id}`。
CODE_INVALID_KEY = 'invalid_api_key'
CODE_QUOTA = 'quota_exceeded'
CODE_RATE = 'rate_limit_exceeded'

# ── 模型目录（离线兜底）────────────────────────────────────
# 2026-12-16 按免登录的 `GET /api/tokenplan/v1/public/models` 抄录（快照）。
# 只收 `supported_protocols` 含 `openai_chat` 的条目；`intern-decision-4b`
# 只支持 `systemone`，调不了对话，不写进来。`auto` 仍是空模型名的兜底值。
# `max_tokens` 留 0：上游没给逐模型输出上限，填一个猜的值会让适配器把
# 客户端合法的 `max_tokens` 误钳掉。
DEFAULT_MODELS: list[dict] = [
    {'id': 'auto', 'name': 'Auto', 'context_length': 256000,
     'modalities': ['text'], 'reasoning': True},
    {'id': 'Atria-Dawn', 'name': 'Atria-Dawn', 'context_length': 524288,
     'modalities': ['text']},
    {'id': 'Sage-A1.5', 'name': 'Sage-A1.5', 'context_length': 524288,
     'modalities': ['text', 'image']},
    {'id': 'Sage-A1.5-Taiyi', 'name': 'Sage-A1.5-Taiyi',
     'context_length': 524288, 'modalities': ['text']},
    {'id': 'Sage-S2.1-Flash', 'name': 'Sage-S2.1-Flash',
     'context_length': 524288, 'modalities': ['text', 'image']},
    {'id': 'deepseek-v4.1-flash-1017', 'name': 'DeepSeek-V4.1-Flash-1017',
     'context_length': 1048576, 'modalities': ['text', 'image'],
     'reasoning': True},
    {'id': 'glm-5.3', 'name': 'GLM-5.3', 'context_length': 1048576,
     'modalities': ['text'], 'reasoning': True},
    {'id': 'kimi-k3.1-pro', 'name': 'Kimi-K3.1-Pro', 'context_length': 1048576,
     'modalities': ['text', 'image'], 'reasoning': True},
    {'id': 'qwen3.8-27b', 'name': 'Qwen3.8-27B', 'context_length': 262144,
     'modalities': ['text', 'image'], 'reasoning': True},
]
