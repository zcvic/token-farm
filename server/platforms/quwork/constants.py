"""QuWork（qurvis）协议常量。

协议事实来自两个社区实现（都是 MIT，2026-12 核对）：

  · `Practice019/magpie-quwork` —— 协议最全（登录 / 续期 / 签到 / 积分三桶 /
    邀请 / 模型目录），`docs/quwork/README.md` 是它自己的真源笔记；
  · `Haruka06317/dsh-connect-quwork` —— 本机凭据读取与**自动签到实测**。

本包只取协议事实，用 httpx + 标准库原生重写，不引入插件运行时、不复制源码。
核对范围与有意偏离见 `docs/reference/quwork-ref.txt`。

已确认的事实：

  · **两个 base 必须分开**（社区踩过的坑）：
      - 模型平面 `https://llm.quwork.cn/v1` —— OpenAI 兼容 chat / models，
        Bearer `llm_token`；
      - 平台 API `https://llm.rrzu.com` —— 登录、积分、签到、续期，
        Bearer 平台 `token`。早期把两者当同一个 host，结果 chat 打到了平台
        API 上。
  · **两套 token 用途分离**：`llm_token` 能调模型但读不到积分；平台 `token`
    能读积分 / 续期但不能调模型。续期（`GET /api/user/refresh`）只覆盖平台
    token，**绝不动 `llmToken`**。
  · 登录是手机号 + 短信验证码，**登录即注册**；发码端点读 form-urlencoded
    （JSON 会被拒），且**不能带** `X-QurWork-*` 客户端头（带上会触发阿里云
    滑块校验）。
  · 上游对话**只走流式**（客户端写死 `stream: true`），所以非流式请求由
    `client.chat` 现场聚合 SSE。
  · 思考开关：deepseek / glm / qwen 系用 `thinking: {type: "disabled"}` 关；
    `reasoning_effort: "off"` 会被上游 **HTTP 400** 拒掉。kimi / MiniMax /
    Doubao 不可调。
  · 签到 `GET /api/user/daily-reward/status` → `POST …/claim`；claim 只回
    `granted / points / consecutive_days`，**不回** `next_refresh_at`，所以
    成功与否要再读一次 status 确认。
"""
from __future__ import annotations

# ── 两个平面（不能混用）────────────────────────────────────
MODEL_BASE = 'https://llm.quwork.cn/v1'
MODEL_BASE_DEV = 'https://dev-llm.rrzuji.com/v1'
PLATFORM_BASE = 'https://llm.rrzu.com'
# 官方客户端按顺序重试的备用基址（dsh-connect-quwork 的 API_BASES）。
PLATFORM_BASES: tuple[str, ...] = ('https://llm.rrzu.com',
                                   'https://qurwork-llm.rrzu.com')

# ── 路径 ────────────────────────────────────────────────────
CHAT_PATH = '/chat/completions'
MODELS_PATH = '/models'

SELF_PATH = '/api/user/self'
REFRESH_PATH = '/api/user/refresh'
DAILY_STATUS_PATH = '/api/user/daily-reward/status'
DAILY_CLAIM_PATH = '/api/user/daily-reward/claim'

SEND_CODE_PATH = '/api/sendVerifyCode'
LOGIN_PATH = '/api/user/client/login'

# ── 客户端标识 ──────────────────────────────────────────────
# `X-QurWork-Version` 取自 1.7.x 客户端；服务端不强制，但带上更像客户端。
CLIENT_VERSION = '1.7.5'
CLIENT_ENV = 'prod'
PI_AI_VERSION = '1.5.0'
# pi-ai 的 `formatUserAgent()` 形状：`pi/1.5.0 (win32; node/vX; x64)`。
UA = f'pi/{PI_AI_VERSION} (win32; node/v22.19.0; x64)'
# 登录 / 发码只带这两个头；带客户端头会触发阿里云滑块。
LOGIN_PLATFORM = 'qurvis'

# ── token 生命周期 ──────────────────────────────────────────
# 平台 token 没有独立 refresh token（`token` 自己打自己）。
# 上游 `expire` 缺失时客户端按 2 小时算（`DEFAULT_ACCESS_TOKEN_TTL_MS`）。
TOKEN_TTL = 2 * 60 * 60
# 只剩 1 小时就续（`ACCESS_TOKEN_REFRESH_WINDOW_MS`），有签发时间时按剩余
# ≤ 总有效期的 50% 判断（T-41 口径）。
REFRESH_WINDOW = 60 * 60
# 60 秒内最多续一次：并发请求不该各续一次，否则可能互相把 token 换废。
REFRESH_THROTTLE = 60

# 余额 / 额度耗尽后的冷却（与 EXHAUSTED_REST_MS 同口径）。
EXHAUSTED_REST = 30 * 60

# ── 超时（秒）──────────────────────────────────────────────
CHAT_TIMEOUT = 600.0
CHAT_IDLE_TIMEOUT = 120.0
MODELS_TIMEOUT = 20.0
PLATFORM_TIMEOUT = 20.0

# ── 默认模型 ────────────────────────────────────────────────
# 客户端缓存 `qurwork-model-config-cache.json` 里的 defaultModel。
DEFAULT_MODEL = 'deepseek-flash'

# 支持 `thinking` 开关的家族（对照实验证明有效）；kimi / MiniMax / Doubao
# 在网关后端分别落在 Claude / 其它实现上，任何开关都不理会。
THINKING_PREFIXES: tuple[str, ...] = ('deepseek-', 'deepseek/', 'glm-', 'qwen')
DEEPSEEK_PREFIXES: tuple[str, ...] = ('deepseek-', 'deepseek/')

# 「关思考」在客户端里的三种写法（统一成 `thinking.type = disabled`）。
OFF_EFFORTS = frozenset({'off', 'none', 'disabled', 'no', 'false'})

# 内置目录（上游 `/models` 拉不到时兜底）。上下文 / 输出上限取客户端缓存。
SEED_MODELS: list[dict] = [
    {'id': 'deepseek-flash', 'name': 'DeepSeek-V4.1-Flash',
     'context_length': 1000000, 'max_tokens': 384000,
     'modalities': ['text', 'image'], 'reasoning': True},
    {'id': 'deepseek-v4-pro', 'name': 'DeepSeek-V4-Pro',
     'context_length': 1000000, 'max_tokens': 384000,
     'modalities': ['text'], 'reasoning': True},
    {'id': 'deepseek-v4-flash', 'name': 'DeepSeek-V4-Flash',
     'context_length': 1000000, 'max_tokens': 128000,
     'modalities': ['text'], 'reasoning': True},
    {'id': 'glm-5.3-flash', 'name': 'GLM-5.3-Flash',
     'context_length': 1000000, 'max_tokens': 128000,
     'modalities': ['text', 'image'], 'reasoning': True},
    {'id': 'glm-5.2', 'name': 'GLM-5.2',
     'context_length': 1000000, 'max_tokens': 128000,
     'modalities': ['text'], 'reasoning': True},
    {'id': 'kimi-k2.7-code', 'name': 'Kimi-K2.7-Code',
     'context_length': 1000000, 'max_tokens': 128000,
     'modalities': ['text'], 'reasoning': False},
    {'id': 'kimi-k3', 'name': 'Kimi-K3',
     'context_length': 1000000, 'max_tokens': 128000,
     'modalities': ['text'], 'reasoning': False},
    {'id': 'qwen3.8-max', 'name': 'Qwen3.8-Max',
     'context_length': 1000000, 'max_tokens': 128000,
     'modalities': ['text'], 'reasoning': True},
    {'id': 'qwen3.8-flash', 'name': 'Qwen3.8-Flash',
     'context_length': 1000000, 'max_tokens': 128000,
     'modalities': ['text', 'image'], 'reasoning': True},
    {'id': 'qwen3.7-plus', 'name': 'Qwen3.7-Plus',
     'context_length': 1000000, 'max_tokens': 128000,
     'modalities': ['text', 'image'], 'reasoning': True},
    {'id': 'MiniMax-M2.5', 'name': 'MiniMax-M2.5',
     'context_length': 1000000, 'max_tokens': 32768,
     'modalities': ['text'], 'reasoning': False},
    {'id': 'Doubao-Seed-2.0-Code', 'name': 'Doubao-Seed-2.0-Code',
     'context_length': 1000000, 'max_tokens': 128000,
     'modalities': ['text'], 'reasoning': False},
]