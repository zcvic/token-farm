"""Trae 双区协议常量。

事实来源：`shuishuipingan/trae2api-hub`（MIT）的 `trae_client.py`，并在
`docs/multi-platform.md` 第 7 节做了摘要。改这里的值等于改上游契约：
主机、路径、UA、版本号任意一项都可能触发风控或 404，改动前先核对。

**不要为了让「看起来更整齐」而修改**：
  · 国内版核心数据面的域名是 `trae-api-cn.mchost.guru` 而不是 `api.trae.com.cn`
    —— 后者只承接 CloudIDE / OAuth / 支付，`/api/ide/v1/*` 打过去是 404；
  · 签到接口只在 `api.trae.cn` 注册（`api.trae.com.cn` 同样是 404）；
  · 国际版的 `model_list` 是 403（no schema found），模型清单只能走本地目录。
"""
from __future__ import annotations

APP_ID = '6eefa01c-1036-4c7e-9ca5-d891f63bfcd8'
PLUGIN_CHANNEL = 'icube-ai'
IDE_VERSION_CODE = '20260212'
CLIENT_ID = 'ono9krqynydwx5'
CLIENT_SECRET = '-'

PATH_CHAT = '/api/ide/v1/llm_raw_chat'
# SOLO / Agent 通道：`llm_raw_chat` 只认 `model_list` 里那批老模型，客户端目录
# 里的新模型（DeepSeek-V4、GLM-5.x、Qwen3.8…）在 raw_chat 上一律 4023；
# 2026-12-31 实测 Trae CN 3.4.46 的 `llm_utils_chat` 整条通路被准入拒绝
# （403 + `{"code":4011,"message":"access_rejected [U002]"}`），官方客户端自身
# 已改走 `create_agent_task`（见 `agent_v3.py`），网关也对 CN 默认首选该通道。
PATH_AGENT_CHAT = '/api/agent/v3/llm_utils_chat'
SOLO_FUNCTION = 'solo_work_lite'
# 上游 `llm_utils_chat` 按 function 分组，两组的模型集合**不通用**：
#   · solo_work_remote  20 个；
#   · solo_agent_remote 25 个（多出 doubao-seed-2.2-turbo / Doubao-Seed-Code /
#     Kuka-T / deepseek-v4.1-flash-1214 / qwen3.8-flash）。
# 把只在 agent 组的模型发给 solo_work_lite，上游不会回 4023「模型不存在」，
# 而是回 4001「the param is invalid」，很容易被误判成 max_tokens / messages
# 的问题。清单实测 2026-12-31（Trae CN 3.4.48 客户端快照）：Seed-Code 在
# solo_agent_lite / solo_agent_remote 都能跑，qwen3.8-flash 只有
# solo_agent_remote 能跑，所以统一用 remote。
SOLO_AGENT_FUNCTION = 'solo_agent_remote'
SOLO_AGENT_ONLY = frozenset({'Doubao-Seed-Code', 'qwen3.8-flash',
                             'deepseek-v4.1-flash-1214',
                             'doubao-seed-2.2-turbo', 'Kuka-T'})
# 上游对 deepseek-v4.1-flash-1214 的 SOLO 接口**不吃 `config_name`**：带上它反而
# 回 4001「the param is invalid」。该模型只在 solo_agent / solo_agent_remote 组下发，
# 不带 config_name 时实测 200 且 SSE 正常（参考仓 68396681f2，issue #35）。
SOLO_NO_CONFIG_NAME = frozenset({'deepseek-v4.1-flash-1214'})
# 客户端 `model_list_map` 里除 `solo_agent` 之外的聊天分组（见
# `desktop.EXTRA_MODEL_GROUPS`）。这些模型只存在于各自分组，之前只取 `solo_agent`
# 时网关完全看不到它们：
#   · `solo_coder` —— 代码模型（GLM-5 / GLM-5.1 / DeepSeek-V4-Flash / Kimi-K2.x /
#     Qwen3.5 / Qwen3.6 / MiniMax-M2.7 / Doubao-Seed-2.0-Code …）；
#   · `agent`      —— IDE 内联 Agent 场景的少量模型（Seed-2.1-Pro / Qwen3.7-Plus）。
# 它们同样走 Agent 通道（`llm_utils_chat`），`function` 用分组名本身（与客户端一致）。
SOLO_EXTRA_FUNCTIONS = frozenset({'solo_coder', 'agent'})
PATH_MODEL_LIST = '/api/ide/v1/model_list'
PATH_SESSION_USAGE = '/api/v1/commercial/get_session_usage'
# 「用量明细」：按会话分组的逐条扣费记录（客户端 UI 的「用量明细」就是它）。
PATH_USAGE_GROUP = '/trae/api/v1/pay/query_user_usage_group_by_session'
# 明细的 `usage_type` 枚举：1 autocomplete / 2 advanced model request / 3 fast /
# 4 slow / 5、6 dollar / **7 积分计费（v2）**。7 是实测出来的分水岭——只传
# 1..6 时接口对 v2 账号恒返回 total=0，看起来像「没有明细」。
USAGE_TYPE_CREDITS = 7
PATH_ENT_USAGE_V1 = '/trae/api/v1/pay/ide_user_ent_usage'
PATH_ENT_USAGE_V2 = '/trae/api/v2/pay/ide_user_ent_usage'
# 国际版网页「Usage」页的口径：美元额度 + 已用金额。与国内版的积分池
# （`ide_user_ent_usage`）不是一个接口，字段也不同（见 `_dollar_usage`）。
PATH_INTL_ENTITLEMENT = '/trae/api/v1/pay/user_current_entitlement_list'
PATH_PAY_STATUS = '/trae/api/v1/pay/ide_user_pay_status'
# CN 新版客户端的付费状态端点走 v2（body 带 trae_client / device_id）。
PATH_PAY_STATUS_V2 = '/trae/api/v2/pay/ide_user_pay_status'
PATH_CHECKIN_STATUS = '/trae/api/v2/ug/checkin_credits/status'
PATH_CHECKIN_CLAIM = '/trae/api/v2/ug/checkin_credits/claim'
PATH_EXCHANGE_TOKEN = '/cloudide/api/v3/trae/oauth/ExchangeToken'
# 国际版客户端（3.6.x）走的是新路径，且请求体带 DeviceInfo / DeviceProof；
# 与国内版的历史路径 `/cloudide/api/v3/trae/oauth/ExchangeToken` 不是同一个
# handler——实测只有新路径接受设备证明。
PATH_INTL_EXCHANGE_TOKEN = '/trae/api/v3/oauth/ExchangeToken'
PATH_GET_USER_INFO = '/cloudide/api/v3/trae/GetUserInfo'

# 网页登录 / GetUserInfo 里上报的客户端版本（与本机 Trae CN 安装包一致：
# product.json appVersion 3.4.48 / tronBuildVersion 2.3.128238）。
IDE_VERSION = '3.4.48'
LOGIN_PLUGIN_VERSION = '2.3.128238'
# 国际版客户端版本（取自真实客户端授权 URL / storage.json）。
INTL_IDE_VERSION = '3.6.4'
INTL_LOGIN_PLUGIN_VERSION = '2.3.93439'

# 国际版对话必须带这一组「当前客户端版本」头，否则 4015。
INTL_CHAT_HEADERS = {
    'x-ide-version-code': '20260924',
    'x-ide-version': '3.6.2',
    'x-app-version': '3.6.2',
    'x-app-version-code': '20260924',
    'store-country-code': 'us',
}
INTL_CHAT_UA = 'TraeClient/TTNet'

REALMS: dict[str, dict] = {
    'cn': {
        'key': 'cn',
        'label': '国内版',
        'core': 'https://trae-api-cn.mchost.guru',
        'core_fallbacks': (),
        'account': 'https://api.trae.com.cn',
        'account_fallbacks': (),
        'pay': 'https://api.trae.com.cn',
        'pay_fallbacks': (),
        # 签到 / 活动只在 api.trae.cn 注册
        'ug': 'https://api.trae.cn',
        'ug_fallbacks': (),
        'ua': 'Trae CN/3.4.48',
        'version_code': IDE_VERSION_CODE,
        'region': 'CN',
        'model_list_supported': True,
        'supports_checkin': True,
    },
    'intl': {
        'key': 'intl',
        'label': '国际版',
        'core': 'https://core-normal.traeapi.us',
        'core_fallbacks': ('https://core-normal.trae.ai', 'https://coresg-normal.trae.ai'),
        'account': 'https://grow-normal.trae.ai',
        'account_fallbacks': ('https://grow-normal.traeapi.us',),
        'pay': 'https://grow-normal.traeapi.us',
        'pay_fallbacks': ('https://grow-normal.trae.ai',),
        # 国际版「Usage」页（美元额度）。实测 2026-11-01：网页端打的是
        # `ug-normal.trae.ai`，不是 magpie 里记的支付主机；后两个按账号区
        # 兜底（US 走 api-us-east，其余 api-sg-central）。
        'entitlement': 'https://ug-normal.trae.ai',
        'entitlement_sg': 'https://api-sg-central.trae.ai',
        'entitlement_us': 'https://api-us-east.trae.ai',
        # GetUserInfo / 签到类接口：实测 SG 账号只在 `grow-normal.trae.ai`
        # 返回用户资料；`grow-normal.traeapi.us` 会回 20315 User Not Found。
        'ug': 'https://grow-normal.trae.ai',
        'ug_fallbacks': (),
        'ua': 'Trae/3.6.2',
        'version_code': IDE_VERSION_CODE,
        'region': 'US',
        'model_list_supported': False,
        'supports_checkin': False,
    },
}

DEFAULT_REALM = 'cn'


def normalize_realm(value: object) -> str:
    """归一化版本归属；认不出的值一律回到默认（国内版）。"""
    v = str(value or '').strip().lower()
    return v if v in REALMS else DEFAULT_REALM


def realm_hosts(realm: str, base: str = 'core') -> tuple[str, ...]:
    """某区域某类接口的主机列表（主 + 备选），按顺序尝试。"""
    conf = REALMS[normalize_realm(realm)]
    primary = str(conf.get(base) or conf['core'])
    fallbacks = tuple(conf.get(f'{base}_fallbacks') or ())
    return (primary, *fallbacks)
