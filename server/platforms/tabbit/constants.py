"""Tabbit 协议常量。

协议事实来自社区插件 `magpie-community/plugins` 的 `packages/tabbit`
（MIT，2026-12 核对）的 `src/api.mjs`、`src/models.mjs`、`src/checkin.mjs` 与
`index.mjs`。这里只放地址、默认值与稳定常量；协议细节在 `client.py`。

已确认的事实：

  · 站点两个、API 相同、账号库独立：`https://web.tabbit.com`（国内）与
    `https://web.tabbit.ai`（国际）。一个站的 token 在另一个站会被 401 拒绝，
    所以账号要记住自己的站，未知时先试 `.com` 再试 `.ai`。
  · 凭证只有 `token` cookie（RS256 JWT，7 天），可带 `user_id`。
  · 对话不是 OpenAI 兼容：三步 `POST /api/v3/chat/rooms` →
    `POST /api/v3/chat/rooms/<room>/runs` → `POST .../join`（自定义 SSE），
    由 `client.py` 翻译成 OpenAI chunk。
  · 签到是桌面宠物活动 `desktop_pet`：`GET /api/commerce/activity/v1/sign-in/status`
    → `POST /api/commerce/activity/v1/sign-in`。
  · 用量 `GET /api/commerce/quota/v1/usage` 给的是**周期百分比**（不是绝对积分）。
"""
from __future__ import annotations

# ── 站点（国内优先；国际站同 API）────────────────────────────
SITES = ['https://web.tabbit.com', 'https://web.tabbit.ai']
BASE = SITES[0]

# ── 路径 ────────────────────────────────────────────────────
MODELS_PATH = '/proxy/v1/model_config/models?a=0&scene=chat'
ROOMS_PATH = '/api/v3/chat/rooms'
RUNS_PATH = '/api/v3/chat/rooms/{room}/runs'
JOIN_PATH = '/api/v3/chat/rooms/{room}/join'
STOP_PATH = '/proxy/v0/chat/stop/'
USAGE_PATH = '/api/commerce/quota/v1/usage'
BASE_INFO_PATH = '/proxy/v0/user/base-info'
SIGNIN_STATUS_PATH = '/api/commerce/activity/v1/sign-in/status?scene_codes=desktop_pet'
SIGNIN_PATH = '/api/commerce/activity/v1/sign-in'

# ── 网页登录 ────────────────────────────────────────────────
# 网页登录页（国内站）。登录后前端会种 `user_id` 与 `token` / NextAuth 会话
# cookie，账号就是那份 Cookie；没有设备码 / 回环回调 / 可用的服务端短信接口。
LOGIN_URL = 'https://web.tabbit.com/login'
# 登录页 JS 用到的接口，作为协议事实保留（纯服务端发码会撞美团滑块，见 login.py）。
LOGIN_PATH = '/proxy/v0/oauth/login'
SEND_CODE_PATH = '/proxy/v0/oauth/send-verification-code'
LOGOUT_PATH = '/proxy/v0/oauth/logout'

# 签到只认桌面宠物这一个场景；别的名字回 SIGN_IN_SCENE_UNSUPPORTED。
SIGN_IN_SCENES = ['desktop_pet']

# ── 请求头 ──────────────────────────────────────────────────
UA = ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/155.0.0.0 Safari/537.36')
# 客户端常量，不是账号的：两个不同会话回的是同一串 64 位十六进制。
DEVICE_HASH = ('3713eb6543ed2726194a44f52cc053818ff123110f55cad8062070649ac9a40c')

# ── 超时（秒）──────────────────────────────────────────────
REQUEST_TIMEOUT = 30.0
MODELS_TIMEOUT = 20.0
STREAM_TIMEOUT = 300.0

# ── 模型默认 ────────────────────────────────────────────────
DEFAULT_MODEL = 'Default'
DEFAULT_CONTEXT = 131072
DEFAULT_OUTPUT = 32768

# 上游目录拉不到时的兜底（取自参考实现的 BOOTSTRAP）。
SEED_MODELS: list[dict] = [
    {'display_name': 'Default', 'supports_images': False,
     'supports_tools': True, 'support_thinking': True,
     'model_access_type': 'free_unlimited', 'display_multiplier': 0},
    {'display_name': 'DeepSeek-V4.1-Flash', 'supports_images': True,
     'supports_tools': True, 'support_thinking': True,
     'model_access_type': 'free_metered', 'display_multiplier': 0.2},
    {'display_name': 'GLM-5.3-Flash', 'supports_images': True,
     'supports_tools': True, 'support_thinking': True,
     'model_access_type': 'free_metered', 'display_multiplier': 0.1},
    {'display_name': 'GLM-5.3', 'supports_images': False,
     'supports_tools': True, 'support_thinking': True,
     'model_access_type': 'free_metered', 'display_multiplier': 0.6},
    {'display_name': 'Qwen3.8-Max', 'supports_images': False,
     'supports_tools': True, 'support_thinking': True,
     'model_access_type': 'free_metered', 'display_multiplier': 0.9},
]

# 一个 turn 的 `content` 上限（Tabbit 按字符数算，20000 左右会 492）。
PROMPT_LIMIT = 18000

# 403 + code 492 = 付费墙（账号仍在登录），不是掉登录。
PAYWALL_CODE = 492
