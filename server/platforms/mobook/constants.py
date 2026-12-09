"""MoBook（墨宝）协议常量。

协议事实来自社区插件 `magpie-community/plugins` 的 `packages/mobook`
（MIT，2026-12 核对）的 `api.mjs` 与 `index.mjs`。这里只放地址、签名密钥与
稳定常量；协议细节在 `client.py`，账号存储策略在 `store.py`。

已确认的事实：

  · 对话走桌面客户端的 OpenAI 兼容网关 `https://model-gateway.shuwenda.com/v1`
    （`/chat/completions`、`/models`），凭证是账号级 API Key（`dcg-…`）。
  · 墨滴积分 / 签到走网页接口 `https://api-gateway.shuwenda.com`，身份是
    Cookie 里的 `_tk`，每个请求带 `appKey/sign/timestamp/version`。
  · 签名：`MD5(按 key 排序后的 key+value 拼接串 + secret).toUpperCase()`，
    `timestamp/path/version` 与请求体一起进签名表。
  · Cookie 必须整段（`_tk=…; _uid=…`）：`_uid` 是签名里的 `_userId`。
"""
from __future__ import annotations

# ── 上游 ────────────────────────────────────────────────────
GATEWAY = 'https://api-gateway.shuwenda.com'
MODEL_GATEWAY = 'https://model-gateway.shuwenda.com/v1'
CHAT_PATH = '/chat/completions'
MODELS_PATH = '/models'

# 签名与身份常量（取自网页前端）。
APP_KEY = '2A1C74D315CB4A01BF3DA8983695AFE2'
APP_SECRET = '34E9023008EA445AAE6CC075CC954F46'
VERSION = '1.0.0'
APP_ID = 40
ORG_ID = 1000
DOMAIN_ID = 1000
# 桌面客户端作用域：新账号在网页作用域 40 下取不到 API Key，桌面端 200 下才有。
DESKTOP_APP_ID = 200

# 墨宝（AI_CLAW）智能体固定 id（网页对话默认）。
DEFAULT_AGENT_ID = 13

# ── 网页接口路径 ────────────────────────────────────────────
POINT_PATH = '/point/getUserPointAccount'
CHECKIN_ACTIVITY_PATH = '/activity/getUserCheckinActivity'
CHECKIN_CLAIM_PATH = '/activity/dailyCheckin'
USER_PATH = '/user/getUserById'
API_KEY_CONFIG_PATH = '/organization/getApiKeyConfigDetail'
MODEL_SHOW_PATH = '/modelgw/v1/model-show'

# ── 请求头 ──────────────────────────────────────────────────
LOGIN_PAGE = 'https://mobook.me/login'
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36')

# ── 超时（秒）──────────────────────────────────────────────
CHAT_TIMEOUT = 600.0
CHAT_IDLE_TIMEOUT = 120.0
MODELS_TIMEOUT = 20.0
WEB_TIMEOUT = 20.0

# ── 默认模型（上游目录拉不到时兜底；尽量少猜）────────────────
DEFAULT_MODEL = 'deepseek-v3'
SEED_MODELS: list[dict] = [
    {'id': 'deepseek-v3', 'name': 'DeepSeek V3', 'context_length': 64000},
    {'id': 'deepseek-r1', 'name': 'DeepSeek R1', 'context_length': 64000,
     'reasoning': True},
]
