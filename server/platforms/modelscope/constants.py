"""魔搭 ModelScope（ModelScope / 魔搭社区）协议常量。

协议事实来自 ModelScope 官方 API-Inference 文档，并与社区实现
`BangShou1st/magpie-modelscope-hub`（MIT，2026-12 核对）及
`L0NE-6/ModelScope-Daily` 交叉核对。这里只放地址、默认值与稳定常量；
协议细节在 `client.py`，账号存储策略在 `store.py`。

两套站点（`realm`）：

  · `cn`     —— 国内站 `modelscope.cn`，API `api-inference.modelscope.cn`；
  · `global` —— 国际站 `www.modelscope.ai`，API `api-inference.modelscope.ai`。

两边账号**不通用**：同一个 `ms-...` 令牌只对签发它的站点有效，发到另一站
只会得到 401。因此账号按站点分池，模型按站点加前缀。

鉴权有两种形态，但都来自同一段 `ms-...` 令牌：

  · 对话 / 模型目录：`Authorization: Bearer ms-...`；
  · 网页接口（签到 / 余额 / 账单 / 当日用量）：`Cookie: m_session_id=<ms-token>`。

计费按**魔粒 / 次**，不是按 token（约 0.5 / 1 / 2 魔粒一次）。`/v1/models`
只返回模型 ID，不返回上下文窗口、是否收图、是否思考、单价；这些字段来自
下方的内置目录（实测快照），未知 ID 不猜。模型 ID 带命名空间且大小写敏感
（`Qwen/Qwen3.5-27B`、`zai-org/GLM-5.2`）。
"""
from __future__ import annotations

# ── 站点 ────────────────────────────────────────────────────
SITES: dict[str, dict[str, str]] = {
    'cn': {
        'realm': 'cn',
        'label': '国内站',
        'site': 'https://modelscope.cn',
        'api': 'https://api-inference.modelscope.cn/v1',
        'homepage': 'https://modelscope.cn',
    },
    'global': {
        'realm': 'global',
        'label': '国际站',
        'site': 'https://www.modelscope.ai',
        'api': 'https://api-inference.modelscope.ai/v1',
        'homepage': 'https://www.modelscope.ai',
    },
}

REALMS = ('cn', 'global')
DEFAULT_REALM = 'cn'
REALM_LABELS = {realm: info['label'] for realm, info in SITES.items()}

# 模型前缀后缀：国内 `modelscopecn/`、国际 `modelscopeai/`（域名 `modelscope.ai`
# 比 `com` 更直观）；旧式 `modelscope/` 继续兼容，`modelscopecom/` 也认。
REALM_PREFIX_SUFFIX = {'cn': 'cn', 'global': 'ai'}
LEGACY_GLOBAL_PREFIX_SUFFIX = 'com'

# ── 路径 ────────────────────────────────────────────────────
CHAT_PATH = '/chat/completions'
MODELS_PATH = '/models'

# 网页接口（站根，不带 /v1；Cookie `m_session_id`）。
LOGIN_INFO_PATH = '/api/v1/users/login/info'
BALANCE_PATH = '/openapi/v1/magicubes/balance'
TRANSACTIONS_PATH = '/openapi/v1/magicubes/transactions'
RATE_LIMIT_PATH = '/api/v1/inference/rate-limit'
ME_PATH = '/openapi/v1/users/me'
# 网页登录态只读用户信息：不触发签到，用来验证整段 Cookie 是否仍然有效。
INFO_PATH = '/api/v1/users/info'
# 访问令牌管理（网页 Cookie 鉴权）：列表返回完整 `ms-...`（页面自己要展示
# / 复制它），创建用于「只贴了网页 Cookie」的账号自动补一把对话令牌。
TOKENS_PATH = '/api/v1/users/tokens'
TOKENS_LIST_PATH = '/api/v1/users/tokens/list'

# 自动创建访问令牌的默认值（与网页「新建令牌 → 长期使用」同口径）。
AUTO_TOKEN_NAME = 'workbuddy'
AUTO_TOKEN_MONTHS = 1200
AUTO_TOKEN_SCOPES = ('api-inference', 'write')

# 签到 / 每日发放的账单规则键（`transactions` 里的 `rule_key`）。
DAILY_RULES = ('daily_active', 'aliyun_bindlogin')
CHECKIN_VERIFY_DELAY = 1.0

# ── 请求头 / 超时 ───────────────────────────────────────────
UA = 'magpie-modelscope/1.0.0'
WEB_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
          '(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36')

CHAT_TIMEOUT = 600.0
CHAT_IDLE_TIMEOUT = 120.0
MODELS_TIMEOUT = 20.0
WEB_TIMEOUT = 20.0

# ── 默认模型 ────────────────────────────────────────────────
DEFAULT_MODEL = 'Qwen/Qwen3.5-27B'

# ── 模型目录快照 ────────────────────────────────────────────
# 元组：id / 展示名 / 上下文窗口 / 模态 / 是否思考 / 魔粒每次 / 思考档位。
# 只收录实测 `ok` 或 `limited` 的对话模型；`unsupported` / `gone` 进
# `HIDDEN_MODELS`，图片生成模型直接不进对话目录。
_SEED_ROWS: dict[str, list[tuple]] = {
    'cn': [
        ('deepseek-ai/DeepSeek-V4-Pro-0813', 'DeepSeek V4 Pro 0813',
         1000000, 'text', True, 2,
         ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max']),
        ('deepseek-ai/DeepSeek-V4.1-Flash-1017', 'DeepSeek V4.1 Flash 1017',
         1048576, 'vision', True, 2,
         ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max']),
        ('MiniMax/MiniMax-M1-80k', 'MiniMax M1 80k',
         81920, 'text', False, 1, []),
        ('mistralai/Mistral-Large-Instruct-2407',
         'Mistral Large Instruct 2407', 131072, 'text', False, 1, []),
        ('opencompass/CompassJudger-1-32B-Instruct',
         'CompassJudger 1 32B Instruct', 32768, 'text', False, 1, []),
        ('Qwen/Qwen3.5-122B-A10B', 'Qwen3.5 122B A10B',
         258048, 'vision', True, 1,
         ['none', 'minimal', 'low', 'medium', 'high', 'xhigh']),
        ('Qwen/Qwen3.5-27B', 'Qwen3.5 27B',
         258048, 'vision', True, 1,
         ['none', 'minimal', 'low', 'medium', 'high', 'xhigh']),
        ('Qwen/Qwen3.5-35B-A3B', 'Qwen3.5 35B A3B',
         258048, 'vision', True, 1,
         ['none', 'minimal', 'low', 'medium', 'high', 'xhigh']),
        ('Qwen/Qwen3.5-397B-A17B', 'Qwen3.5 397B A17B',
         258048, 'vision', True, 2,
         ['none', 'minimal', 'low', 'medium', 'high', 'xhigh']),
        ('Qwen/Qwen3.8-27B', 'Qwen3.8 27B',
         983616, 'vision', True, 1,
         ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max']),
        ('Qwen/Qwen3.8-Flash-Next', 'Qwen3.8 Flash Next',
         983616, 'vision', True, 1,
         ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max']),
        ('Qwen/Qwen4-35B-A3B', 'Qwen4 35B A3B',
         983616, 'vision', True, 1,
         ['off', 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max']),
        ('Shanghai_AI_Laboratory/Intern-S2-Preview', 'Intern S2 Preview',
         262144, 'vision', False, 1, []),
        ('XGenerationLab/XiYanSQL-QwenCoder-32B-2412',
         'XiYanSQL QwenCoder 32B 2412', 32768, 'text', False, 1, []),
        ('XGenerationLab/XiYanSQL-QwenCoder-32B-2504',
         'XiYanSQL QwenCoder 32B 2504', 32768, 'text', False, 1, []),
        ('XingChen-AGI/Xing4.1-Preview', 'Xing4.1 Preview',
         1048576, 'text', True, 1,
         ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max']),
        ('ZhipuAI/GLM-4.7-Flash', 'GLM 4.7 Flash',
         202752, 'text', False, None, []),
        ('ZhipuAI/GLM-5.2', 'GLM 5.2',
         1048576, 'text', True, 2,
         ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max']),
    ],
    'global': [
        ('deepseek-ai/DeepSeek-V4-Pro-0813', 'DeepSeek V4 Pro 0813',
         1000000, 'text', True, 2,
         ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max']),
        ('deepseek-ai/DeepSeek-V4.1-Flash-1017', 'DeepSeek V4.1 Flash 1017',
         1048576, 'vision', True, 2,
         ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max']),
        ('opencompass/CompassJudger-1-32B-Instruct',
         'CompassJudger 1 32B Instruct', 32768, 'text', False, 1, []),
        ('Qwen/Qwen3.5-122B-A10B', 'Qwen3.5 122B A10B',
         258048, 'vision', True, 1,
         ['none', 'minimal', 'low', 'medium', 'high', 'xhigh']),
        ('Qwen/Qwen3.5-27B', 'Qwen3.5 27B',
         258048, 'vision', True, 1,
         ['none', 'minimal', 'low', 'medium', 'high', 'xhigh']),
        ('Qwen/Qwen3.5-35B-A3B', 'Qwen3.5 35B A3B',
         258048, 'vision', True, 1,
         ['none', 'minimal', 'low', 'medium', 'high', 'xhigh']),
        ('Qwen/Qwen3.5-397B-A17B', 'Qwen3.5 397B A17B',
         258048, 'vision', True, None,
         ['none', 'minimal', 'low', 'medium', 'high', 'xhigh']),
        ('Qwen/Qwen3.8-27B', 'Qwen3.8 27B',
         983616, 'vision', True, 1,
         ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max']),
        ('Qwen/Qwen4-35B-A3B', 'Qwen4 35B A3B',
         983616, 'vision', True, None,
         ['off', 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max']),
        ('zai-org/GLM-4.7-Flash', 'GLM 4.7 Flash',
         202752, 'text', False, None, []),
        ('zai-org/GLM-5.2', 'GLM 5.2',
         1048576, 'text', True, 2,
         ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max']),
    ],
}

# 上游目录里存在、但实测不可用（`gone` / `unsupported`）的 ID。列在模型页
# 只会让用户点进去吃一个说不清的 404，直接滤掉。
HIDDEN_MODELS: dict[str, frozenset[str]] = {
    'cn': frozenset({
        'deepseek-ai/DeepSeek-V4-Flash-0731',
        'deepseek-ai/DeepSeek-V4-Pro',
        'deepseek-ai/DeepSeek-V4.1-Flash',
        'meituan-longcat/LongCat-Flash-Lite',
        'MiniMax/MiniMax-M3',
        'moonshotai/Kimi-K3.1-Pro',
        'nex-agi/Nex-N2.5-mini',
        'nex-agi/Nex-N2.5-Pro',
        'stepfun-ai/Step-3.5-Flash',
        'stepfun-ai/Step-3.7-Flash',
        'stepfun-ai/Step-5-Preview',
    }),
    'global': frozenset({
        'deepseek-ai/DeepSeek-V4-Pro',
        'deepseek-ai/DeepSeek-V4.1-Flash',
        'iic/Tongyi-DeepResearch-30B-A3B',
        'Menlo/Jan-nano',
        'MiniMax/MiniMax-M3',
        'moonshotai/Kimi-K3.1-Pro',
        'nex-agi/Nex-N2.5-mini',
        'nex-agi/Nex-N2.5-Pro',
        'stepfun-ai/Step-3.5-Flash',
        'stepfun-ai/Step-5-Preview',
    }),
}

# 图片生成 / 编辑模型：对话接口用不了，不进对话目录。
IMAGE_MODELS = frozenset({
    'Qwen/Qwen-Image-Edit',
    'MusePublic/Qwen-Image-Edit',
})


def _seed_model(row: tuple) -> dict:
    model_id, name, context, modality, reasoning, rate, efforts = row
    modalities = ['text'] if modality != 'vision' else ['text', 'image']
    return {
        'id': model_id,
        'name': name,
        'context_length': int(context or 0),
        'max_tokens': 0,
        'modalities': modalities,
        'reasoning': bool(reasoning),
        'reasoning_efforts': list(efforts),
        'rate': rate,
        'type': 'chat',
    }


SEED_MODELS: dict[str, list[dict]] = {
    realm: [_seed_model(row) for row in rows]
    for realm, rows in _SEED_ROWS.items()
}
