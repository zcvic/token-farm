"""Coze（火山方舟 coze.cn 桌面端 Coze Claw）协议常量。

协议事实来自本机 Coze 桌面客户端 1.1.53 / 1.1.54（Electron；1.1.54 起界面
品牌显示为「TRAE轻量版」）：
  · `main/main.js` 的 `AUTH_COOKIE_NAMES` / Cookie 加密与回放；
  · `renderer/static/js/index.*.js` 里 `clawService` 的全部端点定义。

只放地址 / 默认值 / 稳定常量，请求与解析细节在 `client.py`。

已确认的事实：
  · 站点 `https://www.coze.cn`（1.1.55 起主站迁到 `https://lite.trae.cn`），
    单区域，凭证是整段 `.coze.cn` / `.trae.cn` 网页 Cookie
    （`sessionid` / `sessionid_ss` / `sid_tt` 等），不是开放平台 API Key；
  · 对话不是 OpenAI 兼容：三步 `select_model`（可选）→ `message/chat` 拿
    `message_id` → 轮询 `message/list` 取 reply，正文是二次 JSON 字符串；
  · `message/chat` **不能**带 `device_info`（本地设备不在线会报 1007005，
    `{"deviceType":"cloud"}` 报 1000001），也不依赖在线设备；
  · 额度和积分是两个概念：`GET /api/coze_claw/agent/quota` 只是「Agent 额度」
    （能跑几个 Agent）；桌面端卡片上的「剩余积分」来自
    `GET /api/marketplace/trade/credit/balance`（`total_remain*` / `items[]`），
    两者不能混用；
  · 每日登录积分走 marketplace incentive 的
    `POST /api/marketplace/incentive/activity/reward`（桌面端「查询 / 领取」
    是同一个端点）；响应里 `activity_grant_infos[].granted_today` /
    `granted_this_time` 才是到账判据。`/passport/token/beat/v2/` 只是保活。
"""
from __future__ import annotations

# 1.1.55 起桌面端主站迁到 lite.trae.cn（TRAE轻量版）；旧的 www.coze.cn 与
# lite.trae.cn 对 coze_claw / marketplace / passport 接口是同一套后端，实测
# 旧 .coze.cn Cookie 在 lite.trae.cn 同样可用；新登录写的 .trae.cn Cookie 则
# 只应打 lite.trae.cn。统一走 lite.trae.cn，两代登录态都能工作。
BASE = 'https://lite.trae.cn'
LEGACY_BASE = 'https://www.coze.cn'
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Coze/1.1.55 Chrome/130.0.0.0 Electron/33.0.0 '
      'Safari/537.36')

# ── 端点 ────────────────────────────────────────────────────
SELECT_MODEL_PATH = '/api/coze_claw/resource/select_model'
GET_MODEL_LIST_PATH = '/api/coze_claw/resource/get_model_list'
AGENT_LIST_PATH = '/api/coze_claw/agent/list'
GET_MAIN_SESSION_PATH = '/api/coze_claw/session/get_main'
CREATE_SESSION_PATH = '/api/coze_claw/session/create'
CHAT_PATH = '/api/coze_claw/message/chat'
MESSAGE_LIST_PATH = '/api/coze_claw/message/list'
QUOTA_PATH = '/api/coze_claw/agent/quota'
DEVICE_QUOTA_PATH = '/api/coze_claw/device/agent_computer/quota'
# 真正的「剩余积分」：网页 / 桌面端积分卡片走的是 marketplace 交易接口，
# 不是上面的 agent quota（那个是「Agent 额度」）。
CREDIT_BALANCE_PATH = '/api/marketplace/trade/credit/balance'
ACCOUNT_INFO_PATH = '/passport/account/info/v2/'
TOKEN_BEAT_PATH = '/passport/token/beat/v2/'
# 每日登录积分：桌面端 `PublicActivityReward` 的唯一端点，查询与领取共用
# （点击「立即领取」时前端也只调它）。请求体固定带活动类型与来源。
ACTIVITY_REWARD_PATH = '/api/marketplace/incentive/activity/reward'
ACTIVITY_SOURCE = 'web_new'
# `activity_type` 枚举（桌面端按它区分两类奖励）。
ACTIVITY_NEW_USER = 1          # 新用户首次登录奖励
ACTIVITY_DAILY_LOGIN = 2       # 每日登录积分

# ── 积分账号类型 ────────────────────────────────────────────
# 桌面端 `AccountType` 枚举：Unknown=0 / Organization=1 / Personal=2。
# `credit/balance` 的 `account_type` 参数用它；个人号固定 PERSONAL。
ACCOUNT_TYPE_UNKNOWN = 0
ACCOUNT_TYPE_ORGANIZATION = 1
ACCOUNT_TYPE_PERSONAL = 2

# ── 默认 claw（agent）与会话 ────────────────────────────────
# 桌面端左侧「Coze Claw」主 agent；账号没有显式给 claw_id 时从
# /agent/list 的 is_main 条目动态取，取不到再回退到这个已知值。
DEFAULT_CLAW_ID = '7717157250720284955'

# ── Cookie 名 ───────────────────────────────────────────────
# 桌面端 `AUTH_COOKIE_NAMES` 全集。手工粘贴整段 Cookie 时全部原样回放，
# 必要时只按这些名字过滤；至少要有 sessionid 类会话 Cookie 才算有效。
AUTH_COOKIE_NAMES = (
    'is_staff_user', 'n_mh', 'sessionid', 'sessionid_ss', 'session_tlb_tag',
    'sid_guard', 'sid_tt', 'sid_ucp_v1', 'uid_tt', 'uid_tt_ss', 'ssid_ucp_v1',
    'passport_csrf_token', 'passport_csrf_token_default',
    'passport_auth_status', 'passport_auth_status_ss', 'ttwid', 'odin_tt',
    'has_biz_token',
)
SESSION_COOKIE_NAMES = ('sessionid', 'sessionid_ss', 'sid_tt')

# ── 超时 / 轮询 ─────────────────────────────────────────────
REQUEST_TIMEOUT = 60.0
CATALOG_TIMEOUT = 30.0
CHAT_TIMEOUT = 120.0
REPLY_TIMEOUT = 180.0          # 轮询 reply 的最长等待（秒）
REPLY_POLL_INTERVAL = 1.0      # 轮询间隔（秒），实测回复约 4 秒
# `message/list` 一页取多少条。桌面端取最新消息用 `asc_mode=false`（倒序），
# 这里同样倒序并多取一些，长会话里也能稳定命中「本次 chat 的 reply」。
MESSAGE_LIST_PAGE_SIZE = 50
CREDITS_TIMEOUT = 30.0
USER_INFO_TIMEOUT = 20.0
DEFAULT_CONTEXT = 128000
DEFAULT_OUTPUT = 8192
DEFAULT_MODEL = 'deepseek-v4.1-flash'

# 内置种子模型：目录接口临时不可用时的兜底。`name` 必须是 select_model /
# chat 认的线上名（实测可用），不是展示名。
SEED_MODELS = [
    {'id': 'deepseek-v4.1-flash', 'name': 'DeepSeek V4.1 Flash'},
    {'id': 'deepseek-v4-pro-0813', 'name': 'DeepSeek V4 Pro'},
    {'id': 'deepseek-v4-flash-0731', 'name': 'DeepSeek V4 Flash'},
    {'id': 'glm-5.3-flash', 'name': 'GLM 5.3 Flash'},
    {'id': 'glm-5.1', 'name': 'GLM 5.1'},
    {'id': 'kimi-k2.7-code', 'name': 'Kimi K2.7 Code'},
    {'id': 'seed-2.1-pro', 'name': 'Seed 2.1 Pro'},
    {'id': 'seed-2.1-turbo', 'name': 'Seed 2.1 Turbo'},
    {'id': 'qwen3.7-plus', 'name': 'Qwen 3.7 Plus'},
    {'id': 'minimax-m3', 'name': 'MiniMax M3'},
]
