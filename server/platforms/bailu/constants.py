"""BAILU（白鹿）协议常量。

协议事实来自社区插件 `magpie-community/plugins` 的 `packages/bailucode`
（MIT，2026-12 核对）的 `index.mjs` 与 `README.md`。这里只放地址、默认值与
稳定常量；协议细节在 `client.py`，账号存储策略在 `store.py`。

已确认的事实：

  · 对话 / 模型目录走 OpenAI 兼容网关 `https://bailucode.com/openapi/v1`，
    `Authorization: Bearer sk-…`；`GET /models` 返回目录。
  · 积分 / 签到走**门户页面** `https://bailucode.com/auth/`：页面内嵌钱包数据
    （`code.planRemain` / `code.addonTokens`、`api.usedEff`、`claims`、`packs` 等），
    签到 `POST /api/auth {action:"claim_daily_checkin"}`。
    2026-12-14（页面 v=202612140002）起钱包数据搬进
    `<script id="wl-boot-data" type="application/json">{version, tokensPerCredit,
    state}</script>`，且**每积分的 token 数随页面下发**（旧页面固定 1000）；
    两种形态都认，见 `client._extract_boot`。
    `creditsLeft = planRemain + addonTokens / tokensPerCredit`。
  · 门户会话 Cookie 才是签到凭据；`302` = 会话过期，`403` = Cloudflare 挑战。
    签到带 Cap 人机验证 ticket（`captcha_ticket`），无 ticket 被拒时如实报
    「需人机验证」，不伪造成功。
"""
from __future__ import annotations

# ── 上游网关（对话 / 模型目录）──────────────────────────────
BASE_URL = 'https://bailucode.com/openapi/v1'
CHAT_PATH = '/chat/completions'
MODELS_PATH = '/models'

# ── 门户（积分 / 签到）──────────────────────────────────────
PORTAL_BASE = 'https://bailucode.com'
AUTH_PAGE_PATH = '/auth/'
AUTH_CLAIM_PATH = '/api/auth'        # claim_daily_checkin
API_KEYS_CLAIM_PATH = '/api/api_keys'  # claim_anthropic_promo / claim_openclaw_promo

# 门户里可领取的项：claims[].id → (POST 路径, action)。
CLAIM_ACTIONS = {
    'checkin': (AUTH_CLAIM_PATH, 'claim_daily_checkin'),
    'anthropic': (API_KEYS_CLAIM_PATH, 'claim_anthropic_promo'),
    'openclaw': (API_KEYS_CLAIM_PATH, 'claim_openclaw_promo'),
}

# ── 请求头 ──────────────────────────────────────────────────
UA = 'magpie-bailucode/1.0.0'
PORTAL_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
             '(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36')

# ── 超时（秒）──────────────────────────────────────────────
CHAT_TIMEOUT = 600.0
CHAT_IDLE_TIMEOUT = 120.0
MODELS_TIMEOUT = 20.0
PORTAL_TIMEOUT = 20.0

# ── 默认模型 ────────────────────────────────────────────────
DEFAULT_MODEL = 'bailu-2.9-preview'

# 参考实现的内置目录（上游 `/models` 拉不到时兜底）。
SEED_MODELS: list[dict] = [
    {'id': 'bailu-2.9-preview', 'name': 'BAILU 2.9 Preview',
     'context_length': 262144, 'max_tokens': 65536},
    {'id': 'bailu-2.8', 'name': 'BAILU 2.8',
     'context_length': 262144, 'max_tokens': 65536},
    {'id': 'bailu-2.7', 'name': 'BAILU 2.7',
     'context_length': 262144, 'max_tokens': 65536},
    {'id': 'bailu-apex-2.7', 'name': 'BAILU Apex 2.7',
     'context_length': 262144, 'max_tokens': 65536},
    {'id': 'yuyu-air', 'name': 'Yuyu Air',
     'context_length': 131072, 'max_tokens': 32768},
]

# `addonTokens` 到积分的换算**旧口径**：1000 tokens = 1 积分。
# 2026-12-14 起页面下发 `tokensPerCredit`（随账号浮动），只有旧页面 / 取不到
# 下发值时才用这个 1000 兜底（见 `client._extract_boot` / `credits_from_state`）。
ADDON_TOKENS_PER_CREDIT = 1000.0
