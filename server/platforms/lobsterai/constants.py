"""LobsterAI（网易有道龙虾）协议常量。

协议事实来自 `zgumengyang/lobsterai2api`（Go，功能最全）、
`BowlongRise/magpie-lobsterai-auth`（Magpie 插件，2026-11-22 基准）交叉核对，
官方 `netease-youdao/LobsterAI` 桌面端 `docs/server-integration/` 作补充。
详见 `docs/reference/lobsterai-ref.txt`。这里只放地址、默认值与稳定常量；
协议细节在 `client.py` / `login.py`。

已确认的事实：

  · 上游 `https://lobsterai-server.youdao.com`，单区域（`realm_aware=False`）。
  · 对话是 OpenAI Chat Completions 形状，**只支持流式**（`stream:false` 返回
    500），非流式由适配器聚合。端点 `POST /api/proxy/v1/chat/completions`。
  · 凭证是 `accessToken`（JWT，Bearer）+ `refreshToken`（`/api/auth/refresh`
    续期，401 / 业务码 40100 / 40101 为终止性失败）。
  · 登录是 OAuth 授权码 + 本机回环回调：登录页地址从 Overmind 查询，
    回调带 `code` / `state`，`POST /api/auth/exchange` 换 token。
  · 思考档位控制：顶层 `thinking` / `reasoning_effort` 必须剥掉，包进
    `lobsterai_options: {version:1, thinking:{level}}`，且 capability 头必须
    声明 `thinking-level-control-v1`；「始终思考」类模型要走重试阶梯
    （default → high → 完全不带 lobsterai_options）。
  · Kimi K3（id 归一 `kimik3` / `kimik3youdaoinner`）固定契约：上下文 / 输出
    1,048,576；剥掉思考 / 采样 / stream_options 字段，`reasoning_effort=max`。
  · 上游会把错误塞在 **HTTP 200 流首**（`event:error` / `proxy_error` /
    `upstream_error`，例如 40301「模型不可见或无访问权限」），必须预读流头判错。
  · 流中额度 / 推广文案要整行替换成中立 error 事件并给账号硬冷却。
  · 每日签到（每日积分礼 100 分）：slot → context → check_in 三步，
    领取必须带 token，幂等。
"""
from __future__ import annotations

# ── 上游 ────────────────────────────────────────────────────
SERVER_BASE = 'https://lobsterai-server.youdao.com'
PROXY_BASE = f'{SERVER_BASE}/api/proxy/v1'
CHAT_PATH = '/api/proxy/v1/chat/completions'
MODELS_PATH = '/api/models/available'
QUOTA_PATH = '/api/user/quota'
PROFILE_PATH = '/api/user/profile-summary'
EXCHANGE_PATH = '/api/auth/exchange'
REFRESH_PATH = '/api/auth/refresh'
INVITATION_PATH = '/api/invitation/progress'

# ── 登录 ─────────────────────────────────────────────────────
# 登录页地址查询（响应 `data.value`；失败用 fallback）。
LOGIN_URL_LOOKUP = ('https://api-overmind.youdao.com/openapi/get/luna/hardware/'
                    'lobsterai/prod/login-url')
LOGIN_FALLBACK_URL = 'https://lobsterai.youdao.com/portal#/login'
PORTAL_URL = 'https://lobsterai.youdao.com/portal#/login'
# 本机回环回调。0 = 让内核分配空闲端口（Magpie 的 `listen(0)`）。
CALLBACK_HOST = '127.0.0.1'
CALLBACK_PATH = '/auth/callback'
CALLBACK_PORTS = (0,)

# ── 客户端身份（Magpie 2026.11.16 基准，上游按版本做兼容判断）────────
CLIENT_VERSION = '2026.11.16'
KEYFROM = 'tokenfarm'
CLIENT_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
             '(KHTML, like Gecko) LobsterAI/2026.11.16 '
             'Chrome/150.0.7871.250 Electron/43.5.0 Safari/537.36')
CLIENT_CAPABILITIES = ('virtual-models-v1,kimi-k3-agentic-v1,'
                       'thinking-level-control-v1,upstream-error-details-v1,'
                       'context-window-selection-v1')
# 企业账号请求头（enterpriseContext 里有 enterpriseId 时带）。
ENTERPRISE_MODE_HEADER = 'X-LobsterAI-Account-Mode'
ENTERPRISE_ID_HEADER = 'X-LobsterAI-Enterprise-Id'

# ── 令牌 ─────────────────────────────────────────────────────
# access token 过期前 2 分钟视为不可用，先续期再发。
ACCESS_LEAD = 2 * 60
# refresh 轮换后的旧 token 在窗口内仍算有效（并发请求共用）。
ROTATED_TTL = 60
MAX_SESSION_HEADER_LENGTH = 128

# ── 模型目录 ────────────────────────────────────────────────
# 虚拟模型：目录里会出现，但不能直接请求。
VIRTUAL_MODELS = frozenset({'yd-fast', 'yd-ultra'})
# Kimi K3 固定契约。
KIMI_K3_CONTEXT = 1_048_576
KIMI_K3_OUTPUT = 1_048_576
# 思考档位重试阶梯：default(off) → high → 完全不带 lobsterai_options。
THINK_STEPS = ('default', 'high', 'none')

# ── 默认值 ───────────────────────────────────────────────────
DEFAULT_MODEL = 'deepseek-flash'
DEFAULT_CONTEXT = 400_000
DEFAULT_OUTPUT = 32_768

# ── 超时（秒）────────────────────────────────────────────────
REQUEST_TIMEOUT = 120.0
STREAM_TIMEOUT = 300.0
MODELS_TIMEOUT = 20.0
LOGIN_TIMEOUT = 30.0

# ── 冷却 ─────────────────────────────────────────────────────
# 硬冷却：账号被上游权威判定「没积分 / 额度用完」时冻结 12 小时
# （Go 参考实现的 `ErrNoCredits` 与流中额度文案的处理时长）。
QUOTA_COOLDOWN_SECONDS = 12 * 3600

# ── 目录拉不到时的兜底 ──────────────────────────────────────
# 只放参考实现里明确出现过的名字；目录一旦拉通就以在线结果为准。
# `thinking` 的 options/defaultLevel 形状与 Magpie `STATIC_MODELS` 一致；
# `rate` 是积分倍率（limitedFreeActive 模型不显示）。
_OFF_HIGH_MAX = {'options': [{'level': 'off', 'openclawLevel': 'off'},
                             {'level': 'high', 'openclawLevel': 'high'},
                             {'level': 'max', 'openclawLevel': 'xhigh'}],
                 'defaultLevel': 'high'}
_OFF_HIGH_MAX_DEFAULT_MAX = {'options': [{'level': 'off', 'openclawLevel': 'off'},
                                         {'level': 'high', 'openclawLevel': 'high'},
                                         {'level': 'max', 'openclawLevel': 'xhigh'}],
                             'defaultLevel': 'max'}
_KIMI_K3_THINKING = {'options': [{'level': 'off', 'openclawLevel': 'off'},
                                 {'level': 'minimal', 'openclawLevel': 'max'},
                                 {'level': 'low', 'openclawLevel': 'max'},
                                 {'level': 'medium', 'openclawLevel': 'max'},
                                 {'level': 'high', 'openclawLevel': 'max'},
                                 {'level': 'xhigh', 'openclawLevel': 'max'},
                                 {'level': 'max', 'openclawLevel': 'max'}],
                     'defaultLevel': 'high'}

SEED_MODELS: list[dict] = [
    {'id': 'deepseek-flash', 'name': 'DeepSeek-V4.1-Flash',
     'context_length': 400_000, 'max_tokens': 32_768, 'modalities': ['text', 'image'],
     'reasoning': True, 'tool_call': True, 'rate': 0.05, 'thinking': _OFF_HIGH_MAX},
    {'id': 'deepseek-v4-pro', 'name': 'DeepSeek-V4-Pro',
     'context_length': 1_000_000, 'max_tokens': 32_768, 'modalities': ['text'],
     'reasoning': True, 'tool_call': True, 'rate': 0.26, 'thinking': _OFF_HIGH_MAX},
    {'id': 'qwen4-max', 'name': 'Qwen4-Max',
     'context_length': 0, 'max_tokens': 32_768, 'modalities': ['text', 'image'],
     'reasoning': True, 'tool_call': True, 'rate': 0.71, 'thinking': _OFF_HIGH_MAX},
    {'id': 'qwen3.8-max', 'name': 'Qwen3.8-Max',
     'context_length': 1_000_000, 'max_tokens': 32_768, 'modalities': ['text', 'image'],
     'reasoning': False, 'tool_call': True, 'rate': 0.91, 'thinking': None},
    {'id': 'qwen3.8-flash', 'name': 'Qwen3.8-Flash',
     'context_length': 1_000_000, 'max_tokens': 32_768, 'modalities': ['text', 'image'],
     'reasoning': False, 'tool_call': True, 'rate': 0.06, 'thinking': None},
    {'id': 'glm-5.3-flashx', 'name': 'GLM-5.3-FlashX',
     'context_length': 1_000_000, 'max_tokens': 32_768, 'modalities': ['text', 'image'],
     'reasoning': True, 'tool_call': True, 'rate': 0.15, 'thinking': _OFF_HIGH_MAX_DEFAULT_MAX},
    {'id': 'glm-5.3-flash', 'name': 'GLM-5.3-Flash',
     'context_length': 1_000_000, 'max_tokens': 32_768, 'modalities': ['text', 'image'],
     'reasoning': True, 'tool_call': True, 'rate': 0.06, 'thinking': _OFF_HIGH_MAX_DEFAULT_MAX},
    {'id': 'glm-5.3', 'name': 'GLM-5.3',
     'context_length': 1_000_000, 'max_tokens': 32_768, 'modalities': ['text'],
     'reasoning': True, 'tool_call': True, 'rate': 1.08, 'thinking': _OFF_HIGH_MAX_DEFAULT_MAX},
    {'id': 'kimi-k3.1-pro', 'name': 'Kimi-K3.1-Pro',
     'context_length': 1_048_576, 'max_tokens': 32_768, 'modalities': ['text', 'image'],
     'reasoning': True, 'tool_call': True, 'rate': 0.88, 'thinking': None},
    {'id': 'kimi-k3.1-pro-highspeed', 'name': 'Kimi-K3.1-Pro-Highspeed',
     'context_length': 1_048_576, 'max_tokens': 32_768, 'modalities': ['text', 'image'],
     'reasoning': True, 'tool_call': True, 'rate': 1.16, 'thinking': None},
    {'id': 'kimi-k2.8-preview', 'name': 'Kimi-K2.8-Preview',
     'context_length': 262_144, 'max_tokens': 32_768, 'modalities': ['text', 'image'],
     'reasoning': True, 'tool_call': True, 'rate': 0.73, 'thinking': None},
    {'id': 'MiniMax-M3.1-Flash', 'name': 'MiniMax-M3.1-Flash',
     'context_length': 1_000_000, 'max_tokens': 32_768, 'modalities': ['text', 'image'],
     'reasoning': False, 'tool_call': True, 'rate': 0.11, 'thinking': None},
    {'id': 'MiniMax-M3', 'name': 'MiniMax-M3',
     'context_length': 1_000_000, 'max_tokens': 32_768, 'modalities': ['text', 'image'],
     'reasoning': False, 'tool_call': True, 'rate': 0.24, 'thinking': None},
    {'id': 'doubao-seed-2-1-pro-260915', 'name': 'Doubao-Seed-2.1-Pro',
     'context_length': 256_000, 'max_tokens': 32_768, 'modalities': ['text', 'image'],
     'reasoning': False, 'tool_call': True, 'rate': 0.68, 'thinking': None},
    {'id': 'qwen3.8-omni-flash', 'name': 'Qwen3.8-Omni-Flash',
     'context_length': 1_000_000, 'max_tokens': 32_768, 'modalities': ['text', 'image'],
     'reasoning': False, 'tool_call': True, 'rate': 0.06, 'thinking': None},
    {'id': 'deepseek-v4-flash-vision-exp', 'name': 'DeepSeek-V4-Flash-Vision-Exp',
     'context_length': 400_000, 'max_tokens': 32_768, 'modalities': ['text', 'image'],
     'reasoning': True, 'tool_call': True, 'rate': 0.05, 'thinking': _OFF_HIGH_MAX},
    {'id': 'deepseek-v4-flash', 'name': 'DeepSeek-V4-Flash',
     'context_length': 400_000, 'max_tokens': 32_768, 'modalities': ['text'],
     'reasoning': True, 'tool_call': True, 'rate': 0.05, 'thinking': _OFF_HIGH_MAX},
    {'id': 'qwen3.7-max', 'name': 'Qwen3.7-Max',
     'context_length': 1_000_000, 'max_tokens': 32_768, 'modalities': ['text'],
     'reasoning': False, 'tool_call': True, 'rate': 1.33, 'thinking': None},
    {'id': 'qwen3.7-plus', 'name': 'Qwen3.7-Plus',
     'context_length': 1_000_000, 'max_tokens': 32_768, 'modalities': ['text', 'image'],
     'reasoning': False, 'tool_call': True, 'rate': 0.53, 'thinking': None},
    {'id': 'kimi-k3', 'name': 'Kimi-K3',
     'context_length': 1_048_576, 'max_tokens': 1_048_576, 'modalities': ['text', 'image'],
     'reasoning': True, 'tool_call': True, 'rate': 1.35, 'thinking': _KIMI_K3_THINKING},
    {'id': 'glm-5.2', 'name': 'GLM-5.2',
     'context_length': 1_000_000, 'max_tokens': 32_768, 'modalities': ['text'],
     'reasoning': True, 'tool_call': True, 'rate': 1.08, 'thinking': _OFF_HIGH_MAX_DEFAULT_MAX},
]
