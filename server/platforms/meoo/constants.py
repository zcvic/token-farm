"""Meoo（秒悟）协议常量。

协议事实来自社区插件 `magpie-community/plugins` 的 `packages/meoo`（MIT，
2026-12 核对）的 `src/meoo.mjs` 与 `index.mjs`。这里只放地址、默认值与稳定常量；
协议细节在 `client.py`。

已确认的事实：

  · 两条链路：`https://meoo.com` 的 CLI 兼容通道（个人 AK `meoo_ak_…`）管身份
    与积分；`https://api.meoo.host/meoo-ai/compatible-mode/v1` 的 OpenAI 兼容
    网关（**项目 AK**）管对话与模型目录。
  · 设备授权**不返回网页 Cookie**：签到（每日登录积分）需要额外粘贴网页 Cookie，
    没有就明确说签到不可用，绝不假装成功。
  · 每日登录积分：`GET /api/mc/entitlement/init`（Cookie）→ `dailyLoginGranted` /
    `dailyLoginGrantAmount` / `dailyLoginSkipReason`（`ALREADY_GRANTED_TODAY` =
    今天已领）。
  · 网关对单个请求体有 1 MiB 硬上限，超了会 413，客户端要先按字节预算裁剪。
"""
from __future__ import annotations

# ── 站点 / 网关 ─────────────────────────────────────────────
ORIGIN = 'https://meoo.com'
GATEWAY = 'https://api.meoo.host/meoo-ai/compatible-mode/v1'

# ── 路径 ────────────────────────────────────────────────────
CHAT_PATH = '/chat/completions'
MODELS_PATH = '/models'

# CLI 兼容通道（个人 AK）
CLI = '/open/v1/cli-compat'
IDENTITY_PATH = f'{CLI}/account/identity'
POINTS_PATH = f'{CLI}/account/points'
PROJECTS_PATH = f'{CLI}/projects'
PROJECT_CLOUD_PATH = f'{CLI}/projects/{{project}}/cloud'
PROJECT_ENV_PATH = f'{CLI}/projects/{{project}}/cloud/environment'

# 网页侧（Cookie）
WEB_ME_PATH = '/api/v1/user/me'
ENTITLEMENT_INIT_PATH = '/api/mc/entitlement/init'
ENTITLEMENT_GET_PATH = '/api/mc/entitlement/get'

# 今天已领的跳过原因。
SKIP_ALREADY = 'ALREADY_GRANTED_TODAY'

# ── 请求头 ──────────────────────────────────────────────────
UA = ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36')
CLIENT_HEADERS = {'X-Meoo-Client': 'cli'}

# ── 超时（秒）──────────────────────────────────────────────
REQUEST_TIMEOUT = 20.0
MODELS_TIMEOUT = 20.0
CHAT_TIMEOUT = 300.0
CHAT_IDLE_TIMEOUT = 300.0

# ── 请求体字节预算（网关 1 MiB 硬上限，留余量）───────────────
MAX_BODY_BYTES = 900 * 1024

# ── 模型默认 ────────────────────────────────────────────────
DEFAULT_MODEL = 'qwen3.8-flash'
DEFAULT_CONTEXT = 1_000_000
DEFAULT_OUTPUT = 65_536

# 上游目录拉不到时的兜底（取自参考实现的静态模型表）。
SEED_MODELS: list[dict] = [
    {'id': 'qwen3.8-flash', 'name': 'Qwen3.8 Flash',
     'context_length': 1_000_000, 'max_tokens': 65_536,
     'modalities': ['text', 'image'], 'reasoning': True},
    {'id': 'qwen3.8-max', 'name': 'Qwen3.8 Max',
     'context_length': 1_000_000, 'max_tokens': 65_536,
     'modalities': ['text', 'image'], 'reasoning': False},
    {'id': 'qwen3.7-max', 'name': 'Qwen3.7 Max',
     'context_length': 262_144, 'max_tokens': 65_536,
     'modalities': ['text'], 'reasoning': True},
    {'id': 'qwen3.7-plus', 'name': 'Qwen3.7 Plus',
     'context_length': 262_144, 'max_tokens': 65_536,
     'modalities': ['text', 'image'], 'reasoning': False},
    {'id': 'deepseek-v4.1-flash-1017', 'name': 'DeepSeek V4.1 Flash',
     'context_length': 1_000_000, 'max_tokens': 65_536,
     'modalities': ['text', 'image'], 'reasoning': False},
    {'id': 'deepseek-v4-pro-0813', 'name': 'DeepSeek V4 Pro',
     'context_length': 1_000_000, 'max_tokens': 384_000,
     'modalities': ['text'], 'reasoning': True},
    {'id': 'deepseek-v4-flash-0731', 'name': 'DeepSeek V4 Flash',
     'context_length': 1_000_000, 'max_tokens': 384_000,
     'modalities': ['text'], 'reasoning': True},
    {'id': 'glm-5.2', 'name': 'GLM-5.2',
     'context_length': 1_000_000, 'max_tokens': 65_536,
     'modalities': ['text'], 'reasoning': False},
    {'id': 'glm-5.2-fast-preview', 'name': 'GLM-5.2 Fast Preview',
     'context_length': 1_000_000, 'max_tokens': 65_536,
     'modalities': ['text'], 'reasoning': True},
]
