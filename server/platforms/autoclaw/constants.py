"""AutoClaw（智谱 / Z.ai）协议的常量。

协议事实以 **官方桌面端 v2.6.0**（`AutoClaw2/resources/app/dist/main.cjs`）为准，
逐项来源见 `docs/reference/autoclaw-ref.txt`。这里只放**稳定值**：地址、路径、
客户端指纹与业务码；签名 / URL 拼接 / 模型目录归一 / 错误分级在 `protocol.py`、
`catalog.py`。

两个区域是两套互相独立的账号体系：

  · `cn`     —— +86 手机号 + 短信；账号面与推理面同为
                `autoglm-acceleration-api.zhipuai.cn`（官方 `httpOrigin`），
                `autoglm-api.zhipuai.cn` 作为回退；
  · `global` —— Google / z.ai OAuth；两件事都在 `autoglm-api.autoglm.ai`。

凭证不通用：国内 token 打国际域 401，反之亦然。

**国内账号面域名已实测收敛**：`agent-send-code` 在 acceleration 上返回
`code:0`，在 `autoglm-api` 上返回 `630101`（频控）。所以主地址是 acceleration，
`autoglm-api` 只作回退（老账号 / 旧链路仍可能落在那台）。

**登录路径不能带尾斜杠**：`/userapi/v1/agent-login/` 会被网关 307 重定向到
无尾斜杠版本，响应体为空——httpx 不跟随重定向时就表现为「上游返回不是 JSON
对象」。官方客户端用的正是无尾斜杠路径。

国内 chat 路径同样以官方为准：`/autoclaw-proxy/proxy/autoclaw/chat/completions`
（**不带** `/v1`）。带 `/v1` 的写法保留成回退，供旧版本账号使用。
"""
from __future__ import annotations

from typing import Any

# ── 区域 ────────────────────────────────────────────────────
REALMS = ('cn', 'global')
DEFAULT_REALM = 'cn'
REALM_LABELS = {'cn': '国内版', 'global': '国际版'}

# ── 客户端常量（账号面与对话共用）───────────────────────────
APP_ID = '100003'
APP_SECRET = '38d2391985e2369a5fb8227d8e6cd5e5'
PRODUCT = 'autoclaw'
CLIENT_TYPE = 'pc'
# 官方 2.6.0 对话网关的 `x_trace_id`（下划线写法，值是固定字面量
# `autoclaw-desktop`，不是 UUID；与 `X-Trace-Id` / `X-Request-Id` 无关）。
TRACE_ID = 'autoclaw-desktop'
DEFAULT_LANG = 'zh-CN'
# 官方 2.6.0 的渠道标识。旧版本用过 `AutoClaw26` / `AutoClaw4`，上游两者都收，
# 但新版本以 `official` 为准；要模拟旧客户端时由调用方显式覆盖。
DEFAULT_CHANNEL = 'official'
# 服务端默认伪装成 Windows 客户端：`X-Tm` 写 `linux` 在部分实现里会被 403
# （参见 hj01857655 的兼容表）。需要别的值由调用方显式覆盖。
DEFAULT_TM = 'win'

#: 站点。每个字段都可能被参考实现中的一个子集使用，名称只表达用途：
#: `account` = 登录 / 刷新 / 用户信息 / 钱包 / 任务 / 签到 / 邀请码；
#: `inference` = `/autoclaw-proxy/proxy/*` 下的模型目录与对话。
SITES: dict[str, dict[str, Any]] = {
    'cn': {
        'realm': 'cn',
        'label': '国内版',
        'account': 'https://autoglm-acceleration-api.zhipuai.cn',
        'account_fallbacks': ('https://autoglm-api.zhipuai.cn',),
        'inference': 'https://autoglm-acceleration-api.zhipuai.cn',
        'inference_fallbacks': ('https://autoglm-api.zhipuai.cn',),
        'version': '2.6.0',
        'channel': DEFAULT_CHANNEL,
        'contract': 'v2',
        'login': 'sms',
    },
    'global': {
        'realm': 'global',
        'label': '国际版',
        'account': 'https://autoglm-api.autoglm.ai',
        'account_fallbacks': (),
        'inference': 'https://autoglm-api.autoglm.ai',
        'inference_fallbacks': (),
        'version': '1.18.1',
        'channel': DEFAULT_CHANNEL,
        'contract': 'v1',
        'login': 'oauth',
    },
}

# ── 路径 ────────────────────────────────────────────────────
# 国内短信登录。**不能带尾斜杠**：带斜杠会被网关 307 重定向、响应体为空。
SEND_CODE_PATH = '/userapi/v1/agent-send-code'
LOGIN_PATH = '/userapi/v1/agent-login'
# 短信滑块配置（上游要求人机校验时先读这里）。
SEND_CODE_CAPTCHA_PATH = '/userapi/v1/agent-send-code-captcha-config'
# 企业账号：先选企业，再进企业。
ENTERPRISE_LOGIN_PATH = '/userapi/v1/agent-enterprise-login'
ENTERPRISE_ENTER_PATH = '/userapi/v1/agent-enterprise-enter'
# 刷新 / 续期。业务码 400002 时回落到 agent-refresh。
REFRESH_PATH = '/userapi/v1/refresh'
AGENT_REFRESH_PATH = '/userapi/v1/agent-refresh'
USER_INFO_PATH = '/userapi/v1/user-info'
USER_PROFILE_PATH = '/userapi/v1/user-profile'
LOGOUT_PATH = '/userapi/v1/user/logout'

# 国际 OAuth（z.ai / Google）。回调端口是官方 client 白名单，不能随便换。
OAUTH_CAPTCHA_PATH = '/userapi/overseasv1/oauth-captcha-config'
OAUTH_URL_PATH = '/userapi/overseasv1/{vendor}-oauth-url'
OAUTH_LOGIN_PATH = '/userapi/overseasv1/{vendor}-oauth-login'
OAUTH_VENDORS = ('zai', 'google')
OAUTH_CALLBACK_PORTS = (18432, 19654, 19723, 53699)
OAUTH_CALLBACK_TEMPLATE = 'http://localhost:{port}/auth/callback-{vendor}'

# 模型目录 / 对话（推理面）。官方 2.6.0 用**不带 `/v1`** 的对话路径。
MODEL_CONFIG_PATH = '/autoclaw-proxy/proxy/autoclaw-model-config'
CHAT_PATH = '/autoclaw-proxy/proxy/autoclaw/v1/chat/completions'
CHAT_PATH_NO_V1 = '/autoclaw-proxy/proxy/autoclaw/chat/completions'
PROMOTION_CONFIG_PATH = '/autoclaw-proxy/proxy/autoclaw-promotion-config'

# 客户端通用配置（`conf-get`）。**邀请入口在这里**：
# `data.value`（JSON 字符串）→ `settings_page.value.credits.invite_fission.url`。
# 不需要 token（带签名头即可），实测 `code:0`。
# 注意：`autoclaw-promotion-config` 是另一个接口，需要真 token（无 token 401
# `Invalid token`），且**不含** `invite_fission`——别把它当邀请入口。
CONF_GET_PATH = '/agentdr/v1/assistant/conf-get'
CONF_GET_KEY = 'client_common_config'
CONF_GET_APP = 'zwork'

# 签到卡（账号面 `/asset-operation/...`，与积分面的 `/agent-assetmgr/` 不同域）。
CHECKIN_CARD_PATH = '/asset-operation/api/v1/checkin/card'
CHECKIN_CLAIM_PATH = '/asset-operation/api/v1/checkin/claim'

# 邀请码 / 裂变（账号面 `/agent-assetmgr/...`）。
FISSION_ACTIVITY_PATH = '/agent-assetmgr/api/v1/fission-v2/online-activity-info'
FISSION_BIND_PATH = '/agent-assetmgr/api/v1/fission-v2/bind'
FISSION_BUSINESS = 'autoclaw'
FISSION_ACTIVITY_ID = 'autoclaw_fission'
#: 邀请入口只投放这一个位置；`conf-get` 的 URL 模板里替换
#: `{{activity_id}}` 用的也是该 placement 的 activity_id。
FISSION_PLACEMENT = 'point_detail_page'
#: 官方 `renderUrlTemplate` 认的全部占位符（不认识的会原样保留）。
FISSION_URL_VARS = ('activity_id', 'name', 'channel', 'version', 'os',
                    'userId', 'token', 'tokenType', 'lang')

# 兑换码。
REDEEM_PATH = '/agent-assetmgr/api/v1/autoglm-codes/redeem'

# 任务 / 福利。**旧版社区实现**的路径，官方 2.6.0 客户端里没有这两个接口
# （签到已改为 `/asset-operation/api/v1/checkin/*`）。保留常量只为兼容老账号，
# 适配器优先走签到卡，读不到时才回退到这里。
TASK_COMPLETE_PATH = '/autoclaw-proxy/proxy/autoclaw-task-complete'
TASK_LIST_PATH = '/autoclaw-proxy/proxy/autoclaw-task-list'
TASK_DAILY_SIGNIN = 'daily_signin'
TASK_INSPIRATION = 'daily_inspiration_center'

# 积分 / 账单（账号面）。
WALLETS_PATH = '/agent-assetmgr/api/v2/wallets?biz_app_id=autoclaw'
WALLET_INSTANCES_PATH = ('/agent-assetmgr/api/v1/wallet-instances'
                         '?wallet_type=all&wallet_scope=all')
LEDGERS_PATH = '/agent-assetmgr/api/v1/ledgers_std'
POINTS_EXPIRING_PATH = '/agent-assetmgr/api/v1/points/expiring'
POINTS_EXPIRING_INSTANCES_PATH = '/agent-assetmgr/api/v1/points/expiring-instances'

# ── 业务码 ──────────────────────────────────────────────────
# 有业务码的响应仍可能是 HTTP 200；分级逻辑在 `protocol.classify_error()`。
BIZ_NOT_LOGGED_IN = '410000'
BIZ_AUTH_EXPIRED = '400000'
BIZ_REFRESH_FALLBACK = '400002'
BIZ_MODEL_QUOTA = '810000'
# 邀请码 / 签到卡的「拒绝」码：不是会话失效，也不能换号重试。
BIZ_ACCESS_REJECTED = '400000'
BIZ_NOT_ELIGIBLE = '650301'
BIZ_CHECKIN_PROCESSING = '650302'
BIZ_IDENTITY_UNAVAILABLE = '650303'
BIZ_ALREADY_CLAIMED = '650304'
SESSION_BIZ_CODES = frozenset({BIZ_NOT_LOGGED_IN, BIZ_AUTH_EXPIRED})
#: 登录 / 发码的业务码 → 用户可读文案。
#: 上游经常只回 `{"code":630202}` 而不带 `msg`（登录失败时就是这样），直接透传
#: 只会显示「业务码 630202」，用户完全看不出是验证码错了还是手机号不对。
#: 文案口径取自官方 2.6.0 `k6e()` 的分级表。
BIZ_MESSAGES: dict[str, str] = {
    '630006': '手机号格式不正确',
    '630101': '获取验证码过于频繁，请稍后再试',
    '630201': '验证码已过期，请重新获取',
    '630202': '验证码不正确',
    '630203': '操作过于频繁，请稍后再试',
    '630014': '需要先完成人机校验',
    '630012': '该账号近期已注销',
    '400001': '登录请求参数不合法',
    '530001': '服务暂时不可用，请稍后再试',
    '500009': '服务暂时不可用，请稍后再试',
    '631010': '不是该企业成员',
    '631011': '企业已停用',
    '631012': '企业服务暂时不可用',
    '631013': '该企业不支持此操作',
    '631014': '该地区不支持企业登录',
    '631015': '需要先选择企业',
    '631016': '企业登录凭证已过期',
    '631017': '企业邀请码无效',
    '631018': '企业加入过于频繁',
}
#: 签到卡的「已领过」与「正在处理」：对用户是成功语义，不该记成失败。
CHECKIN_SOFT_CODES = frozenset({BIZ_ALREADY_CLAIMED, BIZ_CHECKIN_PROCESSING})

# ── 超时 / 寿命 ─────────────────────────────────────────────
TOKEN_TIMEOUT = 30
ACCOUNT_TIMEOUT = 15
MODELS_TIMEOUT = 15
# token 提前这么久视为过期（与其它平台一致的两分钟）。
TOKEN_SKEW_SECONDS = 120
# 响应既没有 JWT `exp` 也没有 `expires_in` 时的兜底寿命。
# 参考实现（hubo）用 5 小时；宁可早刷新，不要把过期 token 当成可用。
TOKEN_FALLBACK_SECONDS = 5 * 3600
