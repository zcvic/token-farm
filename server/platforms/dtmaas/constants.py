"""蚂蚁数科 DTMaaS（Ant Digital MaaS）协议常量。

协议事实来自 `magpie-dtmaas-auth` 与 `dsh-antdigital-credits` 两个社区参考
实现（2026-12 核对，只取协议，不引入运行时）：

  · 对话 / 模型目录走 OpenAI 兼容网关 `https://maas-api.antdigital.com/v1`，
    API Key（`sk-…`，`Authorization: Bearer`）。
  · 控制台 `https://maas.antdigital.com` 的会话 Cookie 用于查询 Credits
    余额（`/api/v1/tenants/{tenantId}/credit/plan/overview`）。
  · 模型目录优先分页 `/v1/models`，失败时退回 `/compatible-mode/v1/models`；
    公开目录 `model-service/public/page-list` 用于标记「限时免费」、识别读图
    能力并过滤非对话模型。
"""
from __future__ import annotations

# ── 上游网关（对话 / 模型目录）──────────────────────────────
API_BASE = 'https://maas-api.antdigital.com/v1'
BASE_URL = API_BASE
CHAT_PATH = '/chat/completions'
MODELS_PATH = '/models'
OPENAI_MODELS_URL = 'https://maas-api.antdigital.com/compatible-mode/v1/models'

# ── 控制台（积分 / 租户信息）────────────────────────────────
CONSOLE_BASE = 'https://maas.antdigital.com'
KEYS_URL = f'{CONSOLE_BASE}/console/api-key'
PUBLIC_CATALOG_URL = f'{CONSOLE_BASE}/api/v1/model-service/public/page-list'
USER_INFO_PATH = '/onexapi/common/spi/userInfo'
CONSOLE_REFERER = f'{CONSOLE_BASE}/console/token-plan'
HOMEPAGE = CONSOLE_BASE

# ── 请求头 ──────────────────────────────────────────────────
UA = 'magpie-dtmaas-auth/0.1.1'

# ── 超时（秒）──────────────────────────────────────────────
CHAT_TIMEOUT = 600.0
CHAT_IDLE_TIMEOUT = 120.0
MODELS_TIMEOUT = 20.0
CONSOLE_TIMEOUT = 20.0

# ── 分页 / 缓存 ─────────────────────────────────────────────
MODELS_PAGE_LIMIT = 100
MAX_MODEL_PAGES = 20
CATALOG_PAGE_SIZE = 100
MAX_CATALOG_PAGES = 10
CREDITS_TTL = 60.0

# ── 模型目录规则 ────────────────────────────────────────────
NON_CHAT_NAME_RE = (
    r'(?:^|[-_])(?:asr|audio|tts|embedding|rerank|image|video|decision|'
    r'medguard)(?:[-_]|$)')
CHAT_SERIES_RE = (
    r'^(?:ling(?:dt|sante)?-\d|deepseek-(?:v\d|r\d|flash|chat|reasoner)|'
    r'glm-\d|kimi-k\d|minimax-m\d|qwen(?:\d|-coder)|step-\d)')
VISION_NAME_RE = (
    r'^(?:ling-3\.2-(?:air|flash)|ling-3\.0-flash-vl|lingsante-3\.1-air-vl|'
    r'qwen3-vl-plus|deepseek-v4\.1-flash)')
REASONING_NAME_RE = (
    r'^(?:ling-3\.|lingsante-3\.|deepseek-(?:v4|r\d)|glm-5|kimi-k[23]|'
    r'minimax-m[234]|qwen3\.|qwen4|step-3\.)')

FREE_TAG = '限时免费'

FEATURED_MODELS = [
    'deepseek-v4.1-flash-1214',
    'ling-3.2-air',
    'ling-3.2-flash',
    'qwen3-coder-flash',
    'glm-5.4',
]
DEFAULT_MODEL = 'deepseek-v4.1-flash-1214'

# 参考实现实测可用的 43 个模型（上下文 / 输出上限来自平台口径，0 = 平台未给）。
# 在线目录拉不到时作为兜底快照。
SEED_MODELS: list[dict] = [
    {'id': 'deepseek-v4.1-flash-1214', 'name': 'DeepSeek-V4.1-Flash-1214',
     'context_length': 1000000, 'max_tokens': 384000},
    {'id': 'minimax-m4', 'name': 'MiniMax-M4',
     'context_length': 1000000, 'max_tokens': 512000},
    {'id': 'ling-3.2-air', 'name': 'Ling-3.2-air',
     'context_length': 1024000, 'max_tokens': 256000},
    {'id': 'glm-5.4', 'name': 'GLM 5.4',
     'context_length': 1000000, 'max_tokens': 128000},
    {'id': 'ling-3.1-flash', 'name': 'Ling-3.1-Flash',
     'context_length': 1000000, 'max_tokens': 256000},
    {'id': 'qwen4-max', 'name': 'Qwen4-Max',
     'context_length': 1000000, 'max_tokens': 128000},
    {'id': 'lingsante-3.1-air-vl', 'name': 'LingSante-3.1-air-VL',
     'context_length': 256000, 'max_tokens': 32000},
    {'id': 'lingsante-3.1-flash', 'name': 'LingSante-3.1-flash',
     'context_length': 1024000, 'max_tokens': 0},
    {'id': 'ling-3.2-flash', 'name': 'Ling-3.2-flash',
     'context_length': 1000000, 'max_tokens': 256000},
    {'id': 'deepseek-v4.1-flash-1017', 'name': 'DeepSeek-V4.1-Flash-1017',
     'context_length': 1000000, 'max_tokens': 384000},
    {'id': 'kimi-k3.1-pro', 'name': 'Kimi K3.1 Pro',
     'context_length': 1000000, 'max_tokens': 1000000},
    {'id': 'minimax-m3.1-flash', 'name': 'MiniMax M3.1 Flash',
     'context_length': 1000000, 'max_tokens': 528000},
    {'id': 'ling-3.0-flash-sante', 'name': 'Ling-3.0-flash-Sante',
     'context_length': 262000, 'max_tokens': 0},
    {'id': 'ling-3.0-flash-vl', 'name': 'Ling-3.0-flash-VL',
     'context_length': 0, 'max_tokens': 0},
    {'id': 'deepseek-flash', 'name': 'DeepSeek-V4.1-Flash',
     'context_length': 1000000, 'max_tokens': 384000},
    {'id': 'kimi-k3', 'name': 'Kimi K3',
     'context_length': 1000000, 'max_tokens': 1000000},
    {'id': 'qwen3.8-flash', 'name': 'Qwen3.8-Flash',
     'context_length': 1000000, 'max_tokens': 128000},
    {'id': 'glm-5.3-flash', 'name': 'GLM-5.3-Flash',
     'context_length': 1000000, 'max_tokens': 0},
    {'id': 'deepseek-v4-pro-0813', 'name': 'DeepSeek-V4-Pro-0813',
     'context_length': 1000000, 'max_tokens': 384000},
    {'id': 'ling-3.0-flash-fin', 'name': 'Ling-3.0-flash-Fin',
     'context_length': 256000, 'max_tokens': 256000},
    {'id': 'deepseek-v4-flash-0731', 'name': 'DeepSeek-V4-Flash-0731',
     'context_length': 1000000, 'max_tokens': 384000},
    {'id': 'qwen3.8-max', 'name': 'Qwen3.8-Max',
     'context_length': 1000000, 'max_tokens': 128000},
    {'id': 'glm-5.3', 'name': 'GLM-5.3',
     'context_length': 1000000, 'max_tokens': 128000},
    {'id': 'lingdt-3.0-flash', 'name': 'LingDT-3.0-flash',
     'context_length': 256000, 'max_tokens': 32000},
    {'id': 'glm-5.2', 'name': 'GLM 5.2',
     'context_length': 1000000, 'max_tokens': 128000},
    {'id': 'minimax-m3', 'name': 'MiniMax M3',
     'context_length': 512000, 'max_tokens': 512000},
    {'id': 'kimi-k2.7-code', 'name': 'Kimi K2.7 Code',
     'context_length': 256000, 'max_tokens': 16000},
    {'id': 'deepseek-v4-pro', 'name': 'DeepSeek-V4-Pro',
     'context_length': 1000000, 'max_tokens': 384000},
    {'id': 'step-3.7-flash', 'name': 'Step 3.7 Flash',
     'context_length': 256000, 'max_tokens': 256000},
    {'id': 'qwen3.7-plus', 'name': 'Qwen3.7-Plus',
     'context_length': 1000000, 'max_tokens': 64000},
    {'id': 'minimax-m2.7', 'name': 'MiniMax M2.7',
     'context_length': 200000, 'max_tokens': 131100},
    {'id': 'qwen3.7-max', 'name': 'Qwen3.7-Max',
     'context_length': 1000000, 'max_tokens': 64000},
    {'id': 'glm-5.1', 'name': 'GLM 5.1',
     'context_length': 128000, 'max_tokens': 200000},
    {'id': 'kimi-k2.6', 'name': 'Kimi K2.6',
     'context_length': 262000, 'max_tokens': 262000},
    {'id': 'qwen3.6-plus', 'name': 'Qwen3.6-Plus',
     'context_length': 1000000, 'max_tokens': 64000},
    {'id': 'qwen-coder-turbo', 'name': 'Qwen-Coder-Turbo',
     'context_length': 128000, 'max_tokens': 8000},
    {'id': 'qwen3.5-27b', 'name': 'qwen3.5-27b',
     'context_length': 256000, 'max_tokens': 64000},
    {'id': 'qwen3.6-flash', 'name': 'qwen3.6-flash',
     'context_length': 1000000, 'max_tokens': 65500},
    {'id': 'qwen3-coder-flash', 'name': 'Qwen3-Coder-Flash',
     'context_length': 1000000, 'max_tokens': 0},
    {'id': 'qwen3.5-plus', 'name': 'Qwen3.5-Plus',
     'context_length': 1000000, 'max_tokens': 64000},
    {'id': 'MiniMax-M2.5', 'name': 'MiniMax-M2.5',
     'context_length': 200000, 'max_tokens': 131000},
    {'id': 'qwen3-vl-plus', 'name': 'Qwen3-VL-Plus',
     'context_length': 128000, 'max_tokens': 32000},
    {'id': 'qwen3.7-flash', 'name': 'Qwen3.7-Flash',
     'context_length': 1000000, 'max_tokens': 128000},
]

# ── 固定文案 ────────────────────────────────────────────────
CONSOLE_EXPIRED_MSG = (
    '控制台 Cookie 已失效（对话 API Key 仍有效），请重新绑定控制台会话')
STALE_SUFFIX = '（显示的是上次数据）'
