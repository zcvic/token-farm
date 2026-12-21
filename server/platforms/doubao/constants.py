"""豆包（www.doubao.com）协议常量。

协议事实有两个来源，且**以本机客户端实测为准**（社区实现
`yyydsz/doubao2api` 只作交叉验证）：

  · 本机 DoubaoWork **2.41.19**（Chromium 147.0.7727.149）的真实出网请求与
    本地配置，2026-12-21 复核：`aid=1044603`、`pc_version=2.41.19`、
    `runtime_version=3.50.6`（见下方版本段注释）；
  · 参考实现的 `internal/doubao`、`internal/config`、
    `internal/server/{handler,checkin,quota}.go` 与 `config.example.json`。

稳定事实：

  · 凭证是**网页 Cookie**（`sessionid` / `sid_tt` / `ttwid` / `s_v_web_id` /
    `odin_tt` / `passport_csrf_token`），没有 OAuth、没有 refresh token；
  · 对话走 `POST https://www.doubao.com/chat/completion`，请求体是豆包自己的
    「客户端消息 + option」结构，响应固定为 SSE（没有 `stream` 开关）；
  · 上游不返回 usage，参考实现按输出字符 ÷1.7 估算 token；
  · 签到：`POST /alice/ug/campaign/landing/checkin`，body `{"scene": ...}`；
  · 额度：`POST /alice/commerce/sale/subscription/quota/summary/`，
    `window_limits[].{total_amount,used_amount,used_percent}`，
    `total_amount` 可能带千分位逗号；
  · **业务错误一律 HTTP 200**：登录态失效是
    `{"code": 710012001, "msg": "登录已过期，请重新登录"}`，不是 401。
    所以每个 alice 接口都必须自己看 `code`，不能只看 HTTP 状态。

这里只放地址、稳定参数与模型表；协议细节在 `client.py` / `chat.py`，账号存储
在 `store.py`。
"""
from __future__ import annotations

# ── 上游 ────────────────────────────────────────────────────
BASE_URL = 'https://www.doubao.com'
# 网页版登录入口：登录功能（`platforms/doubao/login.py`）让用户在这里登录，
# 再把整段 Cookie 交回来。
LOGIN_URL = 'https://www.doubao.com/chat/'
CHAT_PATH = '/chat/completion'
CHECKIN_PATH = '/alice/ug/campaign/landing/checkin'
# 只读的签到活动面板（`daily_signin` 任务、今日是否已签、连签天数、待领额度）。
# 写接口被拒（710010702）时用它回查真实状态，避免把「上游系统错误」误报成
# 「没有活动」。
CHECKIN_DETAIL_PATH = '/alice/ug/campaign/v3/detail/'
QUOTA_PATH = '/alice/commerce/sale/subscription/quota/summary/'

# 账号设置（只读）：`data.is_login` 直接回答「这个 Cookie 还认不认」。
# 2026-12-21 实测：真实桌面 Cookie → `is_login: true`；伪造 Cookie →
# `is_login: false`（两种都是 HTTP 200 + `code=0`）。探活用它，比借额度接口
# 更准：额度接口对过期 Cookie 回 `code=710012001`，但对「有登录态、只是没套餐」
# 的账号也可能没数据，两者容易混。
SETTING_PATH = '/samantha/user/setting/get'

# 启动信息（只读，POST `{}`）：`data.web_id` / `data.ttwid`。桌面端 Cookie 导入
# 时可用它回填 `webId`，比从 Cookie 里反解 `s_v_web_id` 可靠。
LAUNCH_PATH = '/alice/user/launch/core'

# Passport 账号资料（只读，GET）：昵称 / 头像 / 手机号 / **会话所属的 app_id**。
#
# 为什么值得多打这一个接口：
#   · `data.app_id` 是**会话自己的**应用 id，不由请求参数决定——2026-12-21 实测，
#     桌面 Cookie 无论 `aid` 传 497858 还是 1044603，都返回 `app_id=1044603`；
#   · 于是它能回答「这份 Cookie 是桌面会话还是网页会话」，这正是
#     `adapter.checkin_eligible` / `client._query` 需要的那一位（网页 Cookie
#     不能自动签到，也要换一套查询参数）；
#   · 顺带回填昵称，面板不用只显示 `db_<hash>`。
#
# 失效形状也是 HTTP 200：`{"data":{"error_code":13,"name":"account_info_error",
# "description":"会话过期，请重新登录"},"message":"error"}`，识别看 `error_code`。
ACCOUNT_INFO_URL = 'https://accounts.doubao.com/passport/account/info/v2/'
# 网页 SDK 的固定参数（客户端 `entry-cli-router/main.js` 里 `e8()` 的原样值）。
ACCOUNT_SDK_SOURCE = 'web'
ACCOUNT_SDK_VERSION = '2.2.11-doubao.0'

# 上游不认 OpenAI 的 `model`，只认豆包内部的 `model_item_key`。空模型名补
# 这个（参考实现的 `default_model`）。
DEFAULT_MODEL = 'deepseek-v4-flash'

# 客户端版本：活动 / 模型按版本放行。2026-12-21 按本机 DoubaoWork **2.41.19**
# 的真实出网请求对齐（`pc_version=2.41.19` / `runtime_version=3.50.6`，UA 带
# `SamanthaDoubao/2.41.19`）。同日复核前端日志里的全部 `(aid, pc_version,
# runtime_version)` 组合只有两种：2.41.9 / 3.50.1（旧构建）与 2.41.19 / 3.50.6
# （当前构建），`aid` 两者都是 1044603。
#
# 参考仓 README 记的 2.32.6 / 3.42.0、`config.example.json` 里的 2.30.1 /
# 3.37.4 都是旧值；本文件此前的 2.41.9 / 3.50.1 也是上一版客户端的值。
PC_VERSION = '2.41.19'
RUNTIME_VERSION = '3.50.6'

UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36 SamanthaDoubao/2.41.19')

# 桌面客户端的 `aid`。取值来源：`entry-main/main.js` 的 `mn=()=>1044603`、
# `entry-moa/main.js` 的 `kW: 1044603`，以及前端日志里 86 条真实请求的
# `aid` / `real_aid`（全部是 1044603）。
#
# ⚠️ 上游**不校验**这个值：2026-12-21 用真实桌面 Cookie 对
# `/quota/summary/` 实测 `aid=582478`、`1044603`、`497858` 三者都返回
# `code=0` + 完整数据。所以它只影响「这次请求看起来像哪个客户端」，
# 不是鉴权开关；对齐真实客户端是为了少一次风险判定。
DESKTOP_AID = '1044603'

# `/chat/completion` 与两个 alice 接口共用的查询参数。参考实现从
# `upstream.query` 原样带过来；缺少这些参数时上游会按「网页匿名会话」处理。
QUERY: dict[str, str] = {
    'aid': DESKTOP_AID,
    'real_aid': DESKTOP_AID,
    'channel': 'win',
    'client_platform': 'pc_client',
    'device_platform': 'web',
    'doubao_device_platform': 'desktop',
    # 桌面端每条请求都带；缺了不影响正文，但与客户端形态一致能少一次风险判定。
    'os': 'windows',
    'doubao_pc_version': PC_VERSION,
    'pc_version': PC_VERSION,
    'pkg_type': 'release_version',
    'language': 'zh',
    'region': 'CN',
    'sys_region': 'CN',
    'runtime': 'web',
    'runtime_version': RUNTIME_VERSION,
    'samantha_web': '1',
    'use-olympus-account': '1',
    'version_code': '20800',
    'web_platform': 'desktop',
    'chromium_version': '147.0.7727.149',
}

# 工作模式（桌面端「Agent」）。这些值决定上游是否把这些模型当作可用的
# 客户端会话：`agent_mode=1` / `conversation_mode=2` / `mode_id="3"`。
# 纯文本转发不需要 sandbox 字段，见下方 `AGENT_TOOLS_ENABLED`。
WORK_MODE_ENABLED = True
# 本地 Agent 桥接（在网关里真实执行豆包下发的 cmd_call / 工具调用）。本仓是纯
# 文本转发，没有可信的工作目录与权限模型，因此**始终关闭**：关闭时请求体不带
# `agent_task_param` / `general_task_param` / sandbox `client_option`，否则上游
# 会尝试调用内置沙箱，headless 环境没有本地设备可连，表现为一直转圈或空响应。
# 参考实现对 `AgentTools=false` 的分支正是这样处理（2c2890a3）。
AGENT_TOOLS_ENABLED = False
BOT_ID = '7338286299411103781'
MODE_ID = '3'
REASONING_EFFORT = '4'
MEMORY_PROFILE = '300k_230'
TOTAL_WINDOW_SIZE = '300000'
ENABLE_SANDBOX = False
# 首轮 task_input_json.pwsh_version：真实桌面客户端抓包值。缺省不影响纯文本，
# 但 agent 循环要求它存在（参考仓 cdfce2f44d）。
PWSH_VERSION = '7.6.4'

# 签到活动场景（实测：桌面端「每日签到」）。
CHECKIN_SCENE = 'pc_incentive_task_mvp_v3'

# 会话级字段：有其中一个才算「已登录」，一个都没有则请求必然 401。
#
# 为什么**不**把 `ttwid` / `s_v_web_id` / `odin_tt` 算进来：它们是设备指纹，
# 未登录的访客也会被写入（打开过一次客户端或网页就有值），拿它当登录态会
# 导入一条永远 401 的账号；`passport_csrf_token` 只是 CSRF 令牌，同理。
# 手工粘贴、网页登录（`login.py`）与本机导入（`desktop.py`）三条路共用这一份
# 判断，避免出现「导入成功但第一次对话就失败」。
SESSION_FIELDS = ('sessionid', 'sid_tt', 'session_tt')

# 默认本地应用 id：与桌面端的 `aid` 一致。真实客户端的
# `agent_task_param.local_app_id` 就是 `String(getParam("aid"))`
# （`ai-views` 的 `34618.js` / `80095.js` / `async-skill-message-lifecycle.js`），
# 而 `aid` 是 1044603，所以这里不能是别的值。
DEFAULT_LOCAL_APP_ID = DESKTOP_AID
# 网页版的 aid。`localAppId` 是这个值的账号，对话参数要按网页端下发，且**不**
# 自动签到：参考实现实测网页 Cookie 调签到会返回 710010702，甚至吞掉当天额度。
# 客户端里 497858 只用于 Passport 账号信息（`/passport/account/info/v2/`）与
# 网页 SDK，不是桌面会话的 aid。
WEB_LOCAL_APP_ID = '497858'

# ── 超时（秒）──────────────────────────────────────────────
CHAT_TIMEOUT = 600.0
CHAT_IDLE_TIMEOUT = 120.0
CHECKIN_TIMEOUT = 20.0
QUOTA_TIMEOUT = 20.0

# ── 模型表 ─────────────────────────────────────────────────
# `model_item_key` 是上游真正的模型 id；`memory_profile` / `total_window_size`
# 随模型不同（写错窗口上游会报错）。`context_length` 只用于 `/v1/models`
# 展示与面板提示。
#
# `ratio` 是**积分消耗倍率**（同一 prompt 在该模型上的扣费倍数）。约定：
#   · 0.0 = 明确免费（如 `auto`），不是「未知」；
#   · `None` 才是未知（面板显示 `—`，不能当成 0）；
#   · 「限时优惠 0.01x」这类活动价会变，`0.01` 只是快照值。
# `item_id`（auto=9 / doubao-2.1-pro=5 / 其余 10001）参考仓只用于面板展示，
# 不参与 `/chat/completion` 请求体，因此不落目录。
#
# 这张表对齐的是**桌面客户端 DoubaoWork 2.41.19 的模型菜单**（2026-12-17 从
# 客户端本地配置 `support_models` + `item_list` 抄下来的 20 条，2026-12-21 按
# 2.41.19 的 `Preferences` → `samantha.local_storage_for_web.frontend-request-cache`
# 逐条复核，`model_item_key` / `memory_profile` / `total_window_size` / `ratio`
# 全部一致），而不是参考仓的旧快照。`model_item_key` 写错时上游**不会报错**，而是静默用默认模型回答
# （实测：随便编一个 key 也能返回正文），所以没列进目录的模型只能靠猜 key，
# 表现为「选了 GLM / Qwen 却回豆包」。新增模型时按客户端里的
# `model_item_key` / `model_extra_params` 原样抄。
DEFAULT_MODELS: list[dict] = [
    {'id': 'auto', 'name': '自动（豆包）',
     'model_item_key': '9',
     'memory_profile': '256k', 'total_window_size': '256000',
     'context_length': 256000, 'reasoning': True, 'ratio': 0.0},
    {'id': 'doubao-2.2-turbo', 'name': '豆包 2.2 Turbo',
     'model_item_key': 'seed-2-2-preview',
     'memory_profile': '256k', 'total_window_size': '256000',
     'context_length': 256000, 'reasoning': True, 'ratio': 0.05},
    {'id': 'doubao-2.1-lite', 'name': '豆包 2.1 Lite',
     'model_item_key': 'seed-lite-7b',
     'memory_profile': '256k', 'total_window_size': '256000',
     'context_length': 256000, 'reasoning': True, 'ratio': 0.01},
    {'id': 'doubao-2.1-pro', 'name': '豆包 2.1 Pro',
     'model_item_key': '5',
     'memory_profile': '256k', 'total_window_size': '256000',
     'context_length': 256000, 'reasoning': True, 'ratio': 0.65},
    {'id': 'deepseek-v4-flash', 'name': 'DeepSeek V4.1 Flash',
     'model_item_key': 'person-deepseek-v4-1-flash-261017',
     'memory_profile': '300k_230', 'total_window_size': '300000',
     'context_length': 300000, 'reasoning': True, 'ratio': 0.01},
    {'id': 'deepseek-v4-pro', 'name': 'DeepSeek V4 Pro',
     'model_item_key': 'person-deepseek-v4-pro-ga-260813',
     'memory_profile': '300k_230', 'total_window_size': '300000',
     'context_length': 300000, 'reasoning': True, 'ratio': 0.46},
    {'id': 'glm-5.4', 'name': 'GLM 5.4',
     'model_item_key': 'person-glm-5-4',
     'memory_profile': '300k_230', 'total_window_size': '300000',
     'context_length': 300000, 'reasoning': True, 'ratio': 0.80},
    {'id': 'glm-5.3', 'name': 'GLM 5.3',
     'model_item_key': 'person-glm-5-3-261111',
     'memory_profile': '300k_230', 'total_window_size': '300000',
     'context_length': 300000, 'reasoning': True, 'ratio': 0.80},
    {'id': 'glm-5.3-flash', 'name': 'GLM 5.3 Flash',
     'model_item_key': 'person-glm-5-3-flash-261111',
     'memory_profile': '300k_230', 'total_window_size': '300000',
     'context_length': 300000, 'reasoning': True, 'ratio': 0.08},
    {'id': 'kimi-k3', 'name': 'Kimi K3',
     'model_item_key': 'person-kimi-k3-261111',
     'memory_profile': '300k_230', 'total_window_size': '300000',
     'context_length': 300000, 'reasoning': True, 'ratio': 1.48},
    {'id': 'kimi-k3.1-pro', 'name': 'Kimi K3.1 Pro',
     'model_item_key': 'person-kimi-k3-1-pro-261111',
     'memory_profile': '300k_230', 'total_window_size': '300000',
     'context_length': 300000, 'reasoning': True, 'ratio': 0.95},
    {'id': 'kimi-k3.1-pro-fast', 'name': 'Kimi K3.1 Pro 高速',
     'model_item_key': 'person-kimi-k3-1-pro-highspeed-261111',
     'memory_profile': '300k_230', 'total_window_size': '300000',
     'context_length': 300000, 'reasoning': True, 'ratio': 1.44},
    {'id': 'minimax-m4', 'name': 'MiniMax M4',
     'model_item_key': 'person-minimax-m4',
     'memory_profile': '300k_230', 'total_window_size': '300000',
     'context_length': 300000, 'reasoning': True, 'ratio': 0.38},
    {'id': 'minimax-m4-fast', 'name': 'MiniMax M4 高速',
     'model_item_key': 'person-minimax-m4-highspeed',
     'memory_profile': '300k_230', 'total_window_size': '300000',
     'context_length': 300000, 'reasoning': True, 'ratio': 0.76},
    {'id': 'mimo-v2.6-pro', 'name': 'MiMo V2.6 Pro',
     'model_item_key': 'person-mimo-v2-6-pro',
     'memory_profile': '300k_230', 'total_window_size': '300000',
     'context_length': 300000, 'reasoning': True, 'ratio': 0.07},
    {'id': 'mimo-v2.6-flash', 'name': 'MiMo V2.6 Flash',
     'model_item_key': 'person-mimo-v2-6-flash',
     'memory_profile': '300k_230', 'total_window_size': '300000',
     'context_length': 300000, 'reasoning': True, 'ratio': 0.03},
    {'id': 'qwen4-max', 'name': 'Qwen 4 Max',
     'model_item_key': 'person-qwen4-max',
     'memory_profile': '300k_230', 'total_window_size': '300000',
     'context_length': 300000, 'reasoning': True, 'ratio': 0.47},
    {'id': 'qwen3.8-max', 'name': 'Qwen 3.8 Max',
     'model_item_key': 'person-qwen3-8-max',
     'memory_profile': '300k_230', 'total_window_size': '300000',
     'context_length': 300000, 'reasoning': True, 'ratio': 0.74},
    {'id': 'qwen3.8-flash', 'name': 'Qwen 3.8 Flash',
     'model_item_key': 'person-qwen3-8-flash',
     'memory_profile': '300k_230', 'total_window_size': '300000',
     'context_length': 300000, 'reasoning': True, 'ratio': 0.05},
    {'id': 'step-5', 'name': 'Step 5',
     'model_item_key': 'person-step-5',
     'memory_profile': '300k_230', 'total_window_size': '300000',
     'context_length': 300000, 'reasoning': True, 'ratio': 0.38},
]

# 每个模型支持的**思考档位**与默认档（2026-12-17 从 DoubaoWork 2.41.9 的
# `reasoning_effort_config` 抄下，2026-12-21 按 2.41.19 复核仍逐项一致）。
# 档位不是全局统一的：GLM 只有 3/5/7，Qwen 4 是 3/5/6，豆包 2.1 Lite / 自动
# 多一个 8。传了模型不支持的档位时上游**不会**报参数错误，而是回正文
# 「出了点问题，请稍后重试。」，看起来像模型答错。`chat.normalize_effort`
# 依据这张表校验 / 回落。
MODEL_REASONING: dict[str, tuple[str, tuple[int, ...]]] = {
    'auto': ('8', (8, 3, 4, 5)),
    'doubao-2.2-turbo': ('5', (3, 4, 5)),
    'doubao-2.1-lite': ('8', (8, 3, 4, 5)),
    'doubao-2.1-pro': ('5', (3, 4, 5)),
    'deepseek-v4-flash': ('5', (3, 4, 5, 6, 7)),
    'deepseek-v4-pro': ('5', (3, 4, 5, 6, 7)),
    'glm-5.4': ('5', (3, 5, 7)),
    'glm-5.3': ('5', (3, 5, 7)),
    'glm-5.3-flash': ('5', (3, 5, 7)),
    'kimi-k3': ('5', (3, 4, 5, 6, 7)),
    'kimi-k3.1-pro': ('5', (3, 4, 5, 6, 7)),
    'kimi-k3.1-pro-fast': ('5', (3, 4, 5, 6, 7)),
    'minimax-m4': ('5', (3, 4, 5, 6, 7)),
    'minimax-m4-fast': ('5', (3, 4, 5, 6, 7)),
    'mimo-v2.6-pro': ('5', (3, 4, 5)),
    'mimo-v2.6-flash': ('5', (3, 4, 5)),
    'qwen4-max': ('5', (3, 5, 6)),
    'qwen3.8-max': ('5', (3, 5, 6)),
    'qwen3.8-flash': ('5', (3, 5, 6)),
    'step-5': ('5', (3, 4, 5, 6, 7)),
}

# 档位数字 → 客户端里的显示名。2026-12-21 从 DoubaoWork 2.41.19 的
# `reasoning_effort_config.option_list[].{level,name}` 汇总：20 个模型的
# option 里只有这 6 个数字档，且每个数字在所有模型上的名字都一致（无冲突）。
#
# 它的用途只有一个：客户端（OpenAI / Anthropic / Codex 的调用方）习惯传
# `low` / `medium` / `high` 这类**文字档位**，而豆包只认数字。旧实现遇到文字
# 一律回落到该模型默认档，等于「传 high 也没用」；有了这张表就能把文字档位
# 翻成真实数字（且仍受每个模型自己的 `reasoning_levels` 校验）。
EFFORT_LABELS: dict[int, str] = {
    3: '低',
    4: '中',
    5: '高',
    6: '极高',
    7: '最高',
    8: '自动',
}

# 文字档位 → 数字。三套词表都认，按「同一含义」对齐：
#   · 中文显示名（客户端菜单原文）；
#   · OpenAI / Codex 的 `low` / `medium` / `high` / `xhigh` / `max`；
#   · 各模型 `reasoning_levels` 的自然序（`minimal` 视为最低档）。
#
# 注意这是**语义近似**而不是上游事实：豆包没有公开 `low→3` 的映射。取值依据
# 是「顺序一致 + 该模型支持的最接近档」——例如 GLM 只有 3/5/7，`medium` 落到
# 5（而不是 4，4 会被上游静默换成错误文案）。翻出来的数字仍要过
# `reasoning_levels` 校验，不支持就回落默认档，不会发出非法档位。
EFFORT_ALIASES: dict[str, int] = {
    '低': 3, 'low': 3, 'minimal': 3,
    '中': 4, 'medium': 4, 'normal': 4,
    '高': 5, 'high': 5,
    '极高': 6, 'xhigh': 6, 'veryhigh': 6,
    '最高': 7, 'max': 7,
    '自动': 8, 'auto': 8,
}

for _entry in DEFAULT_MODELS:
    _default_effort, _levels = MODEL_REASONING[_entry['id']]
    _entry['reasoning_effort'] = _default_effort
    _entry['reasoning_levels'] = _levels
    _entry['reasoning_efforts'] = [str(level) for level in _levels]
    _entry['reasoning_default_effort'] = _default_effort
    _entry['reasoning_labels'] = {
        str(level): EFFORT_LABELS.get(level, str(level)) for level in _levels}
del _entry, _default_effort, _levels

# 兼容别名（参考实现的 `model_aliases`）：客户端写 `doubao` / `deepseek`
# 时都落到默认的 DeepSeek Flash。
MODEL_ALIASES: dict[str, str] = {
    'doubao': 'person-deepseek-v4-1-flash-261017',
    'deepseek': 'person-deepseek-v4-1-flash-261017',
}

# 上游没有 usage，参考实现按「字符 ÷ 1.7」估算。这里沿用同一口径，并在
# 文档 / 代码注释里标明是估算值，而不是让统计页把 0 当成真实用量。
CHARS_PER_TOKEN = 1.7

# 压平历史时的字符预算：豆包首轮输入过长会被上游 OpenResty 直接 502。
# 参考实现 `DefaultMaxHistoryRunes` / `CompactRetryHistoryRunes`（2c2890a3）。
MAX_HISTORY_CHARS = 24000
COMPACT_RETRY_HISTORY_CHARS = 10000


def model_entry(name: object) -> dict:
    """模型名 → 目录条目；未知名字按默认窗口兜底。

    既认目录里的短名（`glm-5.4`），也认上游的 `model_item_key`
    （`person-glm-5-4`）：用户直接透传 key 时也能拿到正确的窗口与思考档位。
    """
    text = str(name or '').strip().lower()
    for entry in DEFAULT_MODELS:
        if entry['id'].lower() == text:
            return entry
    for entry in DEFAULT_MODELS:
        if str(entry.get('model_item_key') or '').lower() == text:
            return entry
    if text in MODEL_ALIASES:
        key = MODEL_ALIASES[text]
        for entry in DEFAULT_MODELS:
            if entry['model_item_key'] == key:
                return entry
    default = next(e for e in DEFAULT_MODELS if e['id'] == DEFAULT_MODEL)
    return default


def upstream_model_key(name: object) -> str:
    """成员名 → 上游 `model_item_key`。

    空名补默认模型；目录里的名字查表；兼容别名查别名表；其余原样透传
    （支持用户在参考仓更新模型后不改代码直接试新 key）。
    """
    text = str(name or '').strip()
    if not text:
        text = DEFAULT_MODEL
    lowered = text.lower()
    for entry in DEFAULT_MODELS:
        if entry['id'].lower() == lowered:
            return str(entry['model_item_key'])
    alias = MODEL_ALIASES.get(lowered)
    if alias:
        return alias
    return text
