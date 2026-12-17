"""豆包（www.doubao.com）协议常量。

协议事实来自社区实现 `yyydsz/doubao2api`（MIT）的 `internal/doubao`、
`internal/config`、`internal/server/{handler,checkin,quota}.go` 与
`config.example.json`（2026-11 实抓）：

  · 凭证是**网页 Cookie**（`sessionid` / `sid_tt` / `ttwid` / `s_v_web_id` /
    `odin_tt` / `passport_csrf_token`），没有 OAuth、没有 refresh token；
  · 对话走 `POST https://www.doubao.com/chat/completion`，请求体是豆包自己的
    「客户端消息 + option」结构，响应固定为 SSE（没有 `stream` 开关）；
  · 上游不返回 usage，参考实现按输出字符 ÷1.7 估算 token；
  · 签到：`POST /alice/ug/campaign/landing/checkin`，body `{"scene": ...}`；
  · 额度：`POST /alice/commerce/sale/subscription/quota/summary/`，
    `window_limits[].{total_amount,used_amount,used_percent}`，
    `total_amount` 可能带千分位逗号。

这里只放地址、稳定参数与模型表；协议细节在 `client.py` / `chat.py`，账号存储
在 `store.py`。
"""
from __future__ import annotations

# ── 上游 ────────────────────────────────────────────────────
BASE_URL = 'https://www.doubao.com'
CHAT_PATH = '/chat/completion'
CHECKIN_PATH = '/alice/ug/campaign/landing/checkin'
# 只读的签到活动面板（`daily_signin` 任务、今日是否已签、连签天数、待领额度）。
# 写接口被拒（710010702）时用它回查真实状态，避免把「上游系统错误」误报成
# 「没有活动」。
CHECKIN_DETAIL_PATH = '/alice/ug/campaign/v3/detail/'
QUOTA_PATH = '/alice/commerce/sale/subscription/quota/summary/'

# 上游不认 OpenAI 的 `model`，只认豆包内部的 `model_item_key`。空模型名补
# 这个（参考实现的 `default_model`）。
DEFAULT_MODEL = 'deepseek-v4-flash'

# 客户端版本：活动 / 模型按版本放行。2026-12-17 按本机 DoubaoWork 2.41.9
# 的真实出网请求对齐（`pc_version=2.41.9` / `runtime_version=3.50.1`，UA 带
# `SamanthaDoubao/2.41.9`）。参考仓 README 记的 2.32.6 / 3.42.0 与
# config.example.json 里的 2.30.1 / 3.37.4 都是旧值。
PC_VERSION = '2.41.9'
RUNTIME_VERSION = '3.50.1'

UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36 SamanthaDoubao/2.41.9')

# `/chat/completion` 与两个 alice 接口共用的查询参数。参考实现从
# `upstream.query` 原样带过来；缺少这些参数时上游会按「网页匿名会话」处理。
QUERY: dict[str, str] = {
    'aid': '582478',
    'real_aid': '582478',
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

# Cookie 里必须至少有一个登录态字段，否则请求必然 401。
COOKIE_FIELDS = ('sessionid', 'sid_tt', 'session_tt', 'ttwid', 's_v_web_id',
                 'odin_tt', 'passport_csrf_token', 'passport_csrf_token_default')

# 默认本地应用 id（与桌面端一致）。
DEFAULT_LOCAL_APP_ID = '582478'
# 网页版的 aid。`localAppId` 是这个值的账号，对话参数要按网页端下发，且**不**
# 自动签到：参考实现实测网页 Cookie 调签到会返回 710010702，甚至吞掉当天额度。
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
# 这张表对齐的是**桌面客户端 DoubaoWork 2.41.9 的模型菜单**（2026-12-17 从
# 客户端本地配置 `support_models` + `item_list` 抄下来的 20 条），而不是参考仓
# 的旧快照。`model_item_key` 写错时上游**不会报错**，而是静默用默认模型回答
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
# `reasoning_effort_config` 抄下）。档位不是全局统一的：GLM 只有 3/5/7，
# Qwen 4 是 3/5/6，豆包 2.1 Lite / 自动多一个 8。传了模型不支持的档位时
# 上游**不会**报参数错误，而是回正文「出了点问题，请稍后重试。」，看起来
# 像模型答错。`chat.normalize_effort` 依据这张表校验 / 回落。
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

for _entry in DEFAULT_MODELS:
    _default_effort, _levels = MODEL_REASONING[_entry['id']]
    _entry['reasoning_effort'] = _default_effort
    _entry['reasoning_levels'] = _levels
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
