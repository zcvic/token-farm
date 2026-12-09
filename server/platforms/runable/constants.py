"""Runable 协议常量。

协议事实来自社区插件 `ddfc1991/magpie-runable-auth`（MIT，2026-11 核对）的
`index.mjs` 与 `README.md`：

  · Runable **不是 OpenAI 兼容接口**，只有一个自定义 SSE 端点：
    `POST https://api.runable.com/api/chat/text`；
  · 请求体是「一条压平后的文本」——多轮消息在适配器里拼成
    `[system]…[user]…[assistant]…`，没有 `messages` 数组；
  · 响应是自定义事件流：`text-delta` / `reasoning-delta` / `finish` /
    `abort` / `error`，适配器内部翻译成 OpenAI chunk；
  · 只有三个免费 Claude 模型（Opus / Fable 付费，**故意不收录**）；
  · 没有公开的额度查询接口（`/api/credits`、`/api/usage` 等均 404，SSE 也不带
    积分），真实剩余积分只能看 runable.com 网页；
  · 约 7800～8000 字符的硬上限，超出会被上游直接 400。

这里只放地址与稳定常量；协议细节在 `client.py` / `chat.py`，账号存储策略在
`store.py`。
"""
from __future__ import annotations

# ── 上游 ────────────────────────────────────────────────────
BASE_URL = 'https://api.runable.com'
CHAT_PATH = '/api/chat/text'

# ── 免费模型（只用免费档）──────────────────────────────────
# 顺序即界面顺序；`id` 是上游 `modelId`，本身含斜杠（`anthropic/…`），因此对外
# 模型名是 `runable/anthropic/claude-sonnet-5.5`——网关只剥一层前缀，内层斜杠
# 原样保留。
FREE_MODELS: tuple[dict, ...] = (
    {'id': 'anthropic/claude-sonnet-5.5', 'name': 'Claude Sonnet 5.5'},
    {'id': 'anthropic/claude-sonnet-5.0', 'name': 'Claude Sonnet 5.0'},
    {'id': 'anthropic/claude-haiku-5.5', 'name': 'Claude Haiku 5.5'},
)
FREE_MODEL_IDS = frozenset(model['id'] for model in FREE_MODELS)
DEFAULT_MODEL = 'anthropic/claude-sonnet-5.5'

# 参考实现对三个免费模型统一标注的上下文 / 输出上限。
CONTEXT_WINDOW = 200_000
MAX_OUTPUT_TOKENS = 32_000

# 短名别名：允许客户端写 `runable/claude-sonnet-5.5`，由适配器补成
# `anthropic/claude-sonnet-5.5`。只收录上面这三个，避免把未知名字猜成付费模型。
MODEL_ALIASES = {
    'claude-sonnet-5.5': 'anthropic/claude-sonnet-5.5',
    'claude-sonnet-5.0': 'anthropic/claude-sonnet-5.0',
    'claude-haiku-5.5': 'anthropic/claude-haiku-5.5',
}

# ── 请求头 ──────────────────────────────────────────────────
# 与参考实现逐字一致：上游校验会话 token，同时对 Origin / Referer / 设备标记
# 有要求；UA 仍用参考实现里实测可用的那一串，不擅自改成桌面 Chrome。
UA = 'Mozilla/5.0 (Linux; Android 14) MagpieRunable/1.1.0'
ORIGIN = 'https://runable.com'
REFERER = 'https://runable.com/'
DEVICE = 'dweb/a69d4f72ddd711c660237adaf5c76287ac5473f5'

# ── 超时（秒）──────────────────────────────────────────────
CHAT_TIMEOUT = 600.0
CHAT_IDLE_TIMEOUT = 120.0
CONNECT_TIMEOUT = 10.0

# ── 冷却（秒）──────────────────────────────────────────────
# 与参考实现的 `BENCH_MS` 同一口径。401 是会话过期，不是几十秒能自愈的；
# 402 是额度用尽（按日恢复），冻 1 小时；403 被拒 10 分钟；429 限流 60 秒。
SESSION_COOLDOWN_SECONDS = 6 * 3600
QUOTA_COOLDOWN_SECONDS = 3600
DENIED_COOLDOWN_SECONDS = 600
RATE_COOLDOWN_SECONDS = 60

# ── 压平 / 截断 ─────────────────────────────────────────────
# 上游约 8000 字符硬上限；参考实现实测 7799 安全，这里取 7800。
MAX_PROMPT_CHARS = 7800
# 工具说明最多占 40%，超了先截工具清单，避免把用户正文挤没。
INSTRUCTION_CAP_RATIO = 0.4
# 截断时保留的头部长度；其余预算留给最新尾部。
TRUNCATE_HEAD_CHARS = 400

# ── usage 估算 ─────────────────────────────────────────────
# 上游不返回 usage。沿用豆包的口径「字符 ÷ 1.7」，并在文档里注明是估算值。
CHARS_PER_TOKEN = 1.7


def canonical_model(model: object) -> str:
    """把客户端模型名归一成上游 `modelId`；空名补默认模型。

    只做**无歧义**的变换：剥掉可选的 `@版本` 后缀、`runable/` 前缀，以及三个
    已知短名；其余原样返回（是否免费由调用方判断）。不在这里静默改写未知模型。
    """
    text = str(model or '').strip()
    text = text.split('@', 1)[0].strip()
    if text.lower().startswith('runable/'):
        text = text[len('runable/'):].strip()
    if not text:
        return DEFAULT_MODEL
    return MODEL_ALIASES.get(text, text)
