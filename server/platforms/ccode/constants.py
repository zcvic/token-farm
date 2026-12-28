"""CCode（ccode.si）协议常量。

协议事实来自两个社区 Magpie 实现（MIT，2026-12 核对）：

  · `aqiu817/magpie-ccode` —— chat 门槛、目录 / 额度 / 用量映射、403
    `plan_required` 话术与单测 fixture（2026-11-28 free key 真机响应）；
  · `top728272-oss/magpie-ccode` —— 地址、限流默认值、静态兜底目录
    （含 `-free` 孪生条目，2026-12-03 快照）。

另参考 `dawn1115/opencode-ccode-auth` 与 `serein772/dsh-ccode` 交叉核对
API key 登录口径。本仓只取协议事实，在 `server/platforms/ccode/` 里用
httpx + 标准库原生重写，不引入插件运行时、不复制源码。

已确认的事实：

  · 全部端点同主机：`https://api.ccode.si/v1`
      POST /chat/completions   OpenAI 兼容对话（也支持 Anthropic /v1/messages，
                               本仓只接 OpenAI 形状）
      GET  /models             模型目录（free key 可能返回 `data: []`）
      GET  /limits             美元额度三池（5 小时 / 周 / 月）+ tiers
      GET  /key                API Key 信息、plan、付费余额、限流
      GET  /usage?days=30      按天 / 模型用量
  · 凭据只有 API key（`Authorization: Bearer`），在
    https://app.ccode.si/keys 创建；没有签到、网页登录或 Cookie 流程。
  · 官方 CLI 1.12.9 起 chat 有三门校验（缺一即 403 `plan_required`）：
      - `User-Agent: Bun/1.4.2`（值敏感）；
      - `x-ccode-client: ccode/1.12.9`；
      - `messages[0]` 必须是 system 且 `content` 字符串以 `SYSTEM_OPENING`
        开头（不是则补前缀 / unshift 一条，不能改调用方原对象）。
  · 只读端点（/models /limits /key /usage）继续带插件 UA + x-ccode-client，
    与参考实现 `fetchJSON` 一致。
  · 403 只有 JSON 体 `error.code === "plan_required"` 才改写成双语升级提示；
    其他 403（如 `model_not_allowed`）与非 JSON 403（WAF / Cloudflare 页）
    原样透传，401 也不动。
"""
from __future__ import annotations

# ── 上游网关 ────────────────────────────────────────────────
BASE_URL = 'https://api.ccode.si/v1'
CHAT_PATH = '/chat/completions'
MODELS_PATH = '/models'
LIMITS_PATH = '/limits'
KEY_PATH = '/key'
USAGE_PATH = '/usage'

# ── 官方入口 / 文档 ─────────────────────────────────────────
HOMEPAGE = 'https://ccode.si'
CONSOLE_URL = 'https://app.ccode.si'
KEYS_URL = 'https://app.ccode.si/keys'
PLANS_URL = 'https://app.ccode.si/plans'
DOCS_URL = 'https://ccode.si/docs/api'

# ── 请求头 ──────────────────────────────────────────────────
CLIENT_TAG = 'ccode/1.12.9'
UA = 'magpie-ccode/1.0.0'
# chat 主车道必须带运行时默认 UA（值敏感，实测 magpie-ccode/x 会 403）。
CHAT_USER_AGENT = 'Bun/1.4.2'

# ── chat 系统开头句 / 403 话术 ──────────────────────────────
SYSTEM_OPENING = (
    'You are CCode, an interactive agent that helps you with software '
    'engineering tasks. You work with the user toward their goal, using '
    'your own judgment along the way.'
)

PLAN_REQUIRED_TEXT = (
    "CCode's free plan works in the CCode app only; calling the API from "
    'other tools needs a Starter or Pro plan (app.ccode.si/plans). '
    'If you already have a paid plan, make sure you signed in with the API '
    'key created at app.ccode.si/keys. / '
    'CCode free plan 只能在官方应用内使用；从外部工具调用需要 Starter 或 '
    'Pro plan（app.ccode.si/plans）。'
    '若你已是付费 plan，请确认登录用的是 /keys 页创建的 API key。'
)

# ── 超时（秒）──────────────────────────────────────────────
CHAT_TIMEOUT = 600.0
CHAT_IDLE_TIMEOUT = 120.0
MODELS_TIMEOUT = 20.0
LIMITS_TIMEOUT = 20.0
KEY_TIMEOUT = 15.0
USAGE_TIMEOUT = 20.0

# ── 限流 / 默认值 ───────────────────────────────────────────
DEFAULT_MODEL = 'glm-5.4'
MAX_CONCURRENCY = 4
DEFAULT_RPM = 30
DEFAULT_CONCURRENCY = 4
USAGE_DEFAULT_DAYS = 30
FALLBACK_CONTEXT_TOKENS = 131072
FALLBACK_OUTPUT_TOKENS = 16384
FALLBACK_SNAPSHOT_DATE = '2026-12-03'

# free plan 美元额度池（月 / 周 / 5 小时）。
FREE_POOL_USD = 10
FREE_5H_USD = 2
FREE_WEEK_USD = 5

# ── 额度窗口 ────────────────────────────────────────────────
WINDOW_NAMES = {
    'five_hour': '5-hour / 5 小时池',
    'weekly': 'Weekly / 周池',
    'monthly': 'Monthly / 月池',
}
WINDOW_SPANS = {
    'five_hour': 5 * 3600,
    'weekly': 7 * 86400,
    'monthly': 30 * 86400,
}
EMPTY_LIMITS_ERROR = 'CCode quota response is empty / CCode 额度响应为空'

# ── 静态兜底目录 ────────────────────────────────────────────
# 2026-12-03 快照（top728272 FALLBACK_MODELS + aqiu817 FALLBACK_MODELS 规格 /
# 价格）。保留 `-free` 孪生条目并标 `free: true`（参考 aqiu817 会过滤掉，
# 本仓如实列出，让用户看得到上游目录里的全部模型）。
_SEED_SPECS: list[dict] = [
    {
        'id': 'glm-5.4',
        'name': 'GLM 5.4',
        'free': False,
        'context_window': FALLBACK_CONTEXT_TOKENS,
        'max_output_tokens': FALLBACK_OUTPUT_TOKENS,
    },
    {
        'id': 'glm-5.3',
        'name': 'GLM 5.3',
        'free': False,
        'context_window': 1048576,
        'max_output_tokens': 943718,
        'pricing': {'input': 1.4, 'output': 4.4, 'reasoning': 4.4,
                    'cache_read': 0.26, 'cache_write': None},
        'capabilities': {'reasoning': {
            'modes': ['none', 'effort'], 'efforts': ['low', 'max'],
            'default': None}},
    },
    {
        'id': 'glm-5.3-flash',
        'name': 'GLM 5.3 Flash',
        'free': False,
        'context_window': 1048576,
        'max_output_tokens': 943717,
        'pricing': {'input': 0.15, 'output': 0.5, 'cache_read': 0.03},
    },
    {
        'id': 'deepseek-v4.1-flash',
        'name': 'DeepSeek V4.1 Flash',
        'free': False,
        'context_window': 1048576,
        'max_output_tokens': 943718,
        'pricing': {'input': 0.15, 'output': 0.6, 'cache_read': 0.003},
    },
    {
        'id': 'kimi-k3.1-pro',
        'name': 'Kimi K3.1 Pro',
        'free': False,
        'context_window': 1048576,
        'max_output_tokens': 943718,
        'pricing': {'input': 2, 'output': 10, 'cache_read': 0.2},
        'capabilities': {'reasoning': {
            'modes': ['none', 'effort'],
            'efforts': ['low', 'medium', 'high'], 'default': None}},
    },
    {
        'id': 'qwen-4-max',
        'name': 'Qwen 4 Max',
        'free': False,
        'context_window': 1000000,
        'max_output_tokens': 943718,
        'reasoning': True,
        'pricing': {'input': 1.5, 'output': 4.5, 'cache_read': 0.075},
    },
    {
        'id': 'qwen-3.8-max',
        'name': 'Qwen 3.8 Max',
        'free': False,
        'context_window': 1000000,
        'max_output_tokens': 943718,
        'pricing': {'input': 2, 'output': 6, 'cache_read': 0.2},
    },
]


def _build_seed_models() -> list[dict]:
    out: list[dict] = []
    for spec in _SEED_SPECS:
        out.append(dict(spec))
        twin = {
            **spec,
            'id': f"{spec['id']}-free",
            'name': f"{spec['name']} Free",
            'free': True,
        }
        out.append(twin)
    return out


SEED_MODELS: list[dict] = _build_seed_models()
