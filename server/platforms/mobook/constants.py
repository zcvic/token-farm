"""MoBook（墨宝）协议常量。

协议事实来自社区插件 `magpie-community/plugins` 的 `packages/mobook`
（MIT，2026-12 核对）的 `api.mjs` / `models.mjs` 与 `index.mjs`。这里只放地址、
签名密钥与稳定常量；协议细节在 `client.py`，账号存储策略在 `store.py`。

已确认的事实：

  · 对话有两条链路，按凭据自动选：
      - **模型网关** `https://model-gateway.shuwenda.com/v1`
        （`/chat/completions`、`/models`），凭证是账号级 API Key（`dcg-…`）；
      - **网页智能体会话** `https://api-gateway.shuwenda.com`
        （`/chat/new_session` → `/chat/chat_service` → 轮询
        `/chat/message_list_by_session_id`），凭证是 Cookie 里的 `_tk`。
        没有 API Key 的账号走这条：一问一答，没有工具调用与多模态。
  · 墨滴积分 / 签到 / 模型目录走网页接口，身份同样是 `_tk`，每个请求带
    `appKey/sign/timestamp/version`。
  · 签名：`MD5(按 key 排序后的 key+value 拼接串 + secret).toUpperCase()`，
    `timestamp/path/version` 与请求体一起进签名表。
  · Cookie 必须整段（`_tk=…; _uid=…`）：`_uid` 是签名里的 `_userId`；
    桌面端 0.5.14 起还会带 `_oid`（机构 id，写进 `_orgId`，生产默认 1000）。

桌面客户端 0.5.14（`D:\\Program Files\\mobook`）实测补充：

  · 登录态除 Cookie 外还落在 `%USERPROFILE%\\.mobook-harness\\mobook.json`：
    `account.{userId,botToken,appId,domainId,wsUrl}`、`hardware.fingerprint`、
    `environment`、`servers.apiGatewayBaseUrl`、`appVersion`。`botToken` 可通过
    网页签名接口 `/organization/queryUserTokenByBotTokenV2` 换取与 `_tk` 同权
    的 user token，Cookie 库被客户端独占时也能导入。
  · 客户端 `account.appId`：100 → 网页接口 `_appId=40`；110 → 桌面接口
    Windows `_appId=200` / macOS `_appId=210`。
  · `getApiKeyConfigDetail` / `getBotListV3` 带 `deviceId`（硬件指纹）与
    `botName`（机器名）时，`deviceId` 必须与该账号已登记设备一致，否则返回
    code 2022（拿不到 Key）；探测时先在网页作用域 40 取，再在桌面作用域取。
  · 测试环境（`environment=test`）网页网关是 `https://api-gateway.mobook.vip`，
    模型网关是 `https://model-gateway.shuwenda.icu/v1`。
"""
from __future__ import annotations

# ── 上游 ────────────────────────────────────────────────────
GATEWAY = 'https://api-gateway.shuwenda.com'
MODEL_GATEWAY = 'https://model-gateway.shuwenda.com/v1'
# 测试环境（mobook.json#environment=test）的两条网关。
TEST_GATEWAY = 'https://api-gateway.mobook.vip'
TEST_MODEL_GATEWAY = 'https://model-gateway.shuwenda.icu/v1'
CHAT_PATH = '/chat/completions'
MODELS_PATH = '/models'

# 签名与身份常量（取自网页前端）。
APP_KEY = '2A1C74D315CB4A01BF3DA8983695AFE2'
APP_SECRET = '34E9023008EA445AAE6CC075CC954F46'
VERSION = '1.0.0'
APP_ID = 40
ORG_ID = 1000
DOMAIN_ID = 1000
# 桌面客户端作用域：网页作用域（40）常取不到 API Key，桌面端下才有。
# 客户端 account.appId 110 映射到桌面接口作用域：Windows 200 / macOS 210。
# 两个作用域都要试（client.fetch_api_key），都拿不到就回落网页会话。
DESKTOP_APP_ID = 200
WIN_DESKTOP_APP_ID = 200
MAC_DESKTOP_APP_ID = 210
# 桌面客户端 mobook.json#account.appId 里的客户端 appId（映射成上面的 200/210）。
DESKTOP_CLIENT_APP_ID = 110
WEB_CLIENT_APP_ID = 100
# 用桌面客户端 botToken 换 user token（14 天，与网页 _tk 同权）。
USER_TOKEN_PATH = '/organization/queryUserTokenByBotTokenV2'
DEVICE_BOT_PATH = '/organization/getBotListV3'
# 设备指纹不匹配时服务端返回的业务码（getApiKeyConfigDetail）。
DEVICE_MISMATCH_CODE = '2022'

# 网页前端公共常量（appKey / appSecret）硬编码在 JS 里，不是账号的私有凭据。
# 一旦被误存进账号的 apiKey 字段，拿去模型网关只会得到「401-API Key 不存在」。
# 判据集中在这里，client / adapter 共用。
_PUBLIC_SECRETS = frozenset((APP_KEY.upper(), APP_SECRET.upper()))


def is_account_key(raw: object) -> bool:
    """是否是账号级 API Key（排除网页 appKey / appSecret 公共常量）。"""
    key = str(raw or '').strip().strip('"').strip("'")
    return bool(key) and key.upper() not in _PUBLIC_SECRETS


# 墨宝（AI_CLAW）智能体固定 id（网页对话默认）。
DEFAULT_AGENT_ID = 13

# ── 网页接口路径 ────────────────────────────────────────────
POINT_PATH = '/point/getUserPointAccount'
CHECKIN_ACTIVITY_PATH = '/activity/getUserCheckinActivity'
CHECKIN_CLAIM_PATH = '/activity/dailyCheckin'
CHECKIN_POPUP_PATH = '/activity/getUserCheckinPopup'
USER_PATH = '/user/getUserById'
API_KEY_CONFIG_PATH = '/organization/getApiKeyConfigDetail'
# 成长计划任务：查清单 → 领取任务（add）→ 完成后领取墨滴（earn）。
QUERY_TASK_LIST_PATH = '/activity/queryUserTaskList'
ADD_USER_TASK_PATH = '/activity/addUserTask'
EARN_USER_TASK_POINT_PATH = '/activity/earnUserTaskPoint'
# 活跃（签到）统计 / 档位奖励兑换 / 补签（补登）。
ACTIVE_STAT_PATH = '/activity/queryUserActiveStat'
ACTIVE_YEAR_STAT_PATH = '/activity/queryUserYearActiveStat'
ACTIVE_LIST_PATH = '/activity/queryUserActiveList'
ACTIVE_REWARD_LIST_PATH = '/activity/queryUserActiveRewardList'
REDEEM_ACTIVE_REWARD_PATH = '/activity/redeemUserActiveReward'
MAKEUP_ACTIVE_RECORD_PATH = '/activity/makeupUserActiveRecord'

# 网页 bundle（桌面客户端 0.5.14 内嵌 12252240-release-0ec9e89）实测补充：
#   · 成长任务 `queryUserTaskList`：Web / 桌面只带 userId（+ 可选 appVersion）；
#     小程序 webview 的 `platform=ios|android` 才附带 appId/_appId（70 / 60）。
TASK_PLATFORM_APP_IDS = {'ios': 70, 'android': 60}
#   · 活跃奖励档位：type 1/2/3 → 名称与解锁所需连续活跃天数（7 / 14 / 28）。
ACTIVE_REWARD_TIERS = {
    1: ('入门档', 7),
    2: ('进阶档', 14),
    3: ('巅峰档', 28),
}
ACTIVE_MONTH_DAYS = 28
#   · 成长任务 ruleType（网页常量 UseExpert…FollowServiceAccount）。
TASK_RULE_TYPES = {
    12: 'use_expert',
    13: 'use_skill',
    14: 'use_schedule_task',
    15: 'desktop_chat',
    16: 'mini_program_chat',
    17: 'use_expert_times',
    18: 'use_multiple_expert',
    19: 'use_multiple_skill',
    20: 'review_annotation',
    22: 'knowledge',
    23: 'knowledge_secondary',
    26: 'follow_official_account',
    27: 'follow_service_account',
}
TASK_RULE_LABELS = {
    12: '使用专家',
    13: '使用技能',
    14: '设置定时任务',
    15: '桌面端对话',
    16: '小程序对话',
    17: '使用专家',
    18: '使用多个专家',
    19: '使用多个技能',
    20: '审校批注',
    22: '个人知识库',
    23: '知识库',
    26: '关注公众号',
    27: '关注服务号',
}
# 兼容按「任务 / 奖励」命名的常量别名。
TASK_LIST_PATH = QUERY_TASK_LIST_PATH
ADD_TASK_PATH = ADD_USER_TASK_PATH
EARN_TASK_POINT_PATH = EARN_USER_TASK_POINT_PATH
ACTIVE_REWARD_LIST_PATH = ACTIVE_REWARD_LIST_PATH
REDEEM_REWARD_PATH = REDEEM_ACTIVE_REWARD_PATH
MAKEUP_RECORD_PATH = MAKEUP_ACTIVE_RECORD_PATH
# 返回 {openClawProviders}：有值时是 {apiKey, baseUrl, api, models,
# timeoutSeconds, defaultModel}（与桌面端 v0.5.11 主进程 llmConfig 校验同一
# 形状），apiKey 即账号级 dcg- Key；null 表示该账号还没被桌面端「激活」——
# 用书灵墨宝桌面客户端登录一次后服务端才下发 Key，之后同一份网页 _tk 再查
# 就有值（实测）。没有 Key 时回落网页会话。
MODEL_SHOW_PATH = '/modelgw/v1/model-show'

# ── 网页智能体会话（没有 API Key 时的对话通道）──────────────
BOT_LIST_PATH = '/organization/getBotListV3'
SESSION_NEW_PATH = '/chat/new_session'
SESSION_SEND_PATH = '/chat/chat_service'
SESSION_MESSAGES_PATH = '/chat/message_list_by_session_id'
SESSION_DELETE_PATH = '/chat/delete'

# ── 请求头 ──────────────────────────────────────────────────
LOGIN_PAGE = 'https://mobook.me/login'
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36')

# ── 超时（秒）──────────────────────────────────────────────
CHAT_TIMEOUT = 600.0
CHAT_IDLE_TIMEOUT = 120.0
MODELS_TIMEOUT = 20.0
WEB_TIMEOUT = 20.0

# 智能体会话是「发一条 → 轮询回复」：轮询间隔与单次回答的整体预算。
AGENT_POLL_INTERVAL = 0.7
AGENT_TIMEOUT = 180.0
# final 行先到、正文还没落库时再等一会儿，避免把空回答当成结果。
AGENT_FINAL_GRACE = 20.0
# 智能体反问用户（ask_user_question）：问题已经成型、在等用户点选项，这时不会
# 再有正文与 final。见到反问后再观察这么久，确认不是「正文紧跟其后」，就把
# 问题当成本轮回答下发并结束，而不是一直挂到整体超时。
AGENT_ASK_GRACE = 3.0
# 平台在模型下架时把这句话当成助手回复返回，不是真的回答。
UNAVAILABLE_MARKERS = ('当前选择的模型暂时无法使用', '模型暂时无法使用')

# ── 默认模型（上游目录拉不到时兜底；尽量少猜）────────────────
# 网页在售目录的默认项是「均衡」（booksgpt）；旧版内置的 deepseek-v3 /
# deepseek-r1 已经下架，选它们会直接回「当前选择的模型暂时无法使用」。
DEFAULT_MODEL = 'booksgpt'
# 网页在售的 25 个模型（倍率 / 上下文 / 最大输出 / 是否收图）。倍率会随登录
# 用 `/modelgw/v1/model-show` 实时覆盖；这张表是未登录 / 接口失败时的启动值。
# 上游随时会上新（2026-12 实测已多出 `minimax-m4` / `glm-5.4`），新模型由
# `catalog.curated` 从实时清单收进来，不必改这里。
#
# 上下文窗口按参考仓 mobook 0.9.3（静态目录 + 网关实测 + 官方文档三路取证）校正：
#   · Kimi K3 系列 / K2.8-Preview / GLM-5.2/5.3/5.3-Flash → 1048576（1M 口径）
#   · hy4 / hy4-flash → 960000（网关报错的上限，直接采用）
#   · minimax-m3 → 1000000（官网「up to 1M」）；minimax-m4 同样 1000000
#     （网关实测 prompt_tokens=1004010 且针尖召回正确）
SEED_MODELS: list[dict] = [
    {'id': 'eco', 'name': '快速', 'multiplier': 0.11,
     'context_length': 983616, 'max_tokens': 131072,
     'modalities': ['text', 'image']},
    {'id': 'booksgpt', 'name': '均衡', 'multiplier': 0.32,
     'context_length': 1048576, 'max_tokens': 393216,
     'modalities': ['text', 'image']},
    {'id': 'ultra', 'name': '极致', 'multiplier': 0.56,
     'context_length': 983616, 'max_tokens': 131072,
     'modalities': ['text', 'image']},
    {'id': 'deepseek-v4-flash', 'name': 'DeepSeek-Flash', 'multiplier': 0.03,
     'context_length': 1048576, 'max_tokens': 393216,
     'modalities': ['text', 'image']},
    {'id': 'deepseek-v4-pro', 'name': 'DeepSeek-V4-Pro', 'multiplier': 0.42,
     'context_length': 1048576, 'max_tokens': 393216, 'reasoning': True},
    {'id': 'minimax-m4', 'name': 'MiniMax-M4', 'multiplier': 0.26,
     'context_length': 1000000, 'max_tokens': 131072,
     'modalities': ['text', 'image']},
    {'id': 'doubao-seed-2-1-pro-260628', 'name': 'Doubao-Seed-2.1-Pro',
     'multiplier': 0.36, 'context_length': 262144, 'max_tokens': 131072,
     'modalities': ['text', 'image']},
    {'id': 'doubao-seed-2-1-turbo-260628', 'name': 'Doubao-Seed-2.1-Turbo',
     'multiplier': 0.18, 'context_length': 262144, 'max_tokens': 262144,
     'modalities': ['text', 'image']},
    {'id': 'doubao-seed-2-0-pro-260215', 'name': 'Doubao-Seed-2.0-Pro',
     'multiplier': 0.29, 'context_length': 262144, 'max_tokens': 131072,
     'modalities': ['text', 'image']},
    {'id': 'qwen4-max', 'name': 'Qwen4-Max', 'multiplier': 0.46,
     'context_length': 983616, 'max_tokens': 131072,
     'modalities': ['text', 'image']},
    {'id': 'qwen3.8-max', 'name': 'Qwen3.8-Max', 'multiplier': 0.56,
     'context_length': 983616, 'max_tokens': 131072,
     'modalities': ['text', 'image']},
    {'id': 'qwen3.8-flash', 'name': 'Qwen3.8-Flash', 'multiplier': 0.04,
     'context_length': 983616, 'max_tokens': 131072,
     'modalities': ['text', 'image']},
    {'id': 'qwen3.7-plus', 'name': 'Qwen3.7-Plus', 'multiplier': 0.06,
     'context_length': 983616, 'max_tokens': 131072,
     'modalities': ['text', 'image']},
    {'id': 'kimi-k3.1-pro-highspeed', 'name': 'Kimi-K3.1-Pro-HighSpeed',
     'multiplier': 1.56, 'context_length': 1048576, 'max_tokens': 131072,
     'modalities': ['text', 'image']},
    {'id': 'kimi-k3.1-pro', 'name': 'Kimi-K3.1-Pro', 'multiplier': 0.78,
     'context_length': 1048576, 'max_tokens': 131072,
     'modalities': ['text', 'image']},
    {'id': 'kimi-k3', 'name': 'Kimi-K3', 'multiplier': 1.18,
     'context_length': 1048576, 'max_tokens': 131072,
     'modalities': ['text', 'image']},
    {'id': 'kimi-k2.8-preview', 'name': 'Kimi-K2.8-Preview', 'multiplier': 0.36,
     'context_length': 1048576, 'max_tokens': 131072,
     'modalities': ['text', 'image']},
    {'id': 'kimi-k2.7-code', 'name': 'Kimi-K2.7-Code', 'multiplier': 0.36,
     'context_length': 262144, 'max_tokens': 131072,
     'modalities': ['text', 'image']},
    {'id': 'hy4', 'name': 'Tencent-Hy4', 'multiplier': 0.28,
     'context_length': 960000, 'max_tokens': 65536,
     'modalities': ['text', 'image']},
    {'id': 'hy4-flash', 'name': 'Tencent-Hy4.1-Flash', 'multiplier': 0.03,
     'context_length': 960000, 'max_tokens': 65536,
     'modalities': ['text', 'image']},
    {'id': 'glm-5.3', 'name': 'GLM-5.3', 'multiplier': 0.41,
     'context_length': 1048576, 'max_tokens': 131072},
    {'id': 'glm-5.4', 'name': 'GLM-5.4', 'multiplier': 0.41,
     'context_length': 1048576, 'max_tokens': 131072},
    {'id': 'glm-5.3-flash', 'name': 'GLM-5.3-Flash', 'multiplier': 0.04,
     'context_length': 1048576, 'max_tokens': 131072,
     'modalities': ['text', 'image']},
    {'id': 'glm-5.2', 'name': 'GLM-5.2', 'multiplier': 0.41,
     'context_length': 1048576, 'max_tokens': 131072},
    {'id': 'minimax-m3', 'name': 'MiniMax-M3', 'multiplier': 0.11,
     'context_length': 1000000, 'max_tokens': 131072,
     'modalities': ['text', 'image']},
]
