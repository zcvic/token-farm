"""Loomy 协议常量。

来源：官方客户端 `resources/.env.prod` 与 `electron/xfyun/*`，以及参考实现
`loomy2api`（MIT）。这些都是**客户端常量**，不是服务端密钥；上游只要求请求头
里带上它们。
"""
from __future__ import annotations

# ── 上游 ────────────────────────────────────────────────────
#: 模型网关（OpenAI 兼容：/chat/completions、/models、/points/records…）
MODEL_BASE = 'https://loomyad.xunfei.cn/api/v1'
#: 讯飞账号服务（登录 / 用户信息）
ACCOUNT_BASE = 'https://account.xfinfr.com'
ACCOUNT_APPID = 'GM3LOOMY'

#: 客户端自带的账号服务签名 AK/SK（每个安装包里都有，属于客户端常量）。
ACCESS_KEY_ID = '2thryby66wxi53sk'
ACCESS_KEY_SECRET = 'zsak6eadrbawz683wf5r3m2snrwj868r'

#: `loomy-version` 只做「存在性」校验；0.9.39 是当前最新客户端。
LOOMY_VERSION = '0.9.39'

# ── 微信扫码登录 ────────────────────────────────────────────
#: 客户端唯一的「跳转授权」链路：微信开放平台「网站应用」扫码。
#: AppID 与回调域都是客户端 `resources/.env.prod` 里的常量；回调域被
#: 白名单锁死在 `loomy.xunfei.cn`，本机回环地址会被拒（见 docs/loomy.md）。
WECHAT_APP_ID = 'wx18d60be432287cf8'
WECHAT_REDIRECT_URI = 'https://loomy.xunfei.cn/oauth/wechat/callback'
WECHAT_AUTH_BASE = 'https://open.weixin.qq.com/connect/qrconnect'
WECHAT_SCOPE = 'snsapi_login'
WECHAT_THIRD_TYPE = 'wx'
#: 由 `uuid` 直接出的二维码图片（面板内嵌 `<img>` 用）
WECHAT_QRCODE_BASE = 'https://open.weixin.qq.com/connect/qrcode/'
#: 扫码状态长轮询；命中 405 时响应里带 `wx_code`
WECHAT_LONGPOLL_URL = 'https://long.open.weixin.qq.com/connect/l/qrconnect'

# ── 账号 ────────────────────────────────────────────────────
#: 客户端声称的会话时长。**仅用于展示**：登录响应里没有可靠过期字段，
#: 实测寿命更长，凭证死活的唯一权威是上游 401/403。
SESSION_EXPIRE_SECONDS = 14 * 24 * 3600
DEVICE_ID = 'web'
WEB_MODEL_ID = 'Web'
CLIENT_VERSION = '1.0.0'
CLIENT_UA = 'Loomy|Desktop|Electron|macOS'
CAMPUS_DEVICE_ID_PREFIX = 'loomy-campus-'

# ── 模型 ────────────────────────────────────────────────────
#: 对外模型 id → 上游线 id。上游有两处「名字对不上」：
#:
#:   · `DeepSeek-V4.1-Flash` 对外展示成官方小写 id `deepseek-v4.1-flash`；
#:   · 1017 快照 2026-12-03 起上游 API 直接用官方 id
#:     `deepseek-v4.1-flash-1017`；旧简写 `deepseek-v4-flash-1017` 已死
#:     （调它静默回落 spark-x2.6），仍把老客户端发来的简写翻回官方 id。
#:
#: 请求时必须翻回上游 id，否则上游会静默回落到默认模型（实测 spark-x2.6）。
MODEL_ALIASES = {
    'deepseek-v4.1-flash': 'DeepSeek-V4.1-Flash',
    'deepseek-v4-flash-1017': 'deepseek-v4.1-flash-1017',
}

#: 上游线 id → 对外模型 id。**不能由 MODEL_ALIASES 反推**：1017 的映射方向
#: 与上面相反（官方 id 直通，简写才需要翻译），自动反推会把上游的官方 id
#: 错翻成已死的简写。
OUTWARD_MODEL_ALIASES = {
    'DeepSeek-V4.1-Flash': 'deepseek-v4.1-flash',
}

DEFAULT_MODEL = 'deepseek-v4.1-flash-1017'

#: 上游目录拉取失败时的兜底。`multiplier` 是客户端展示的积分倍率
#: （`None` = 未知，不要当成 0）；`type` 不是 `chat` 的模型不会出现在
#: token-farm 的模型清单里（本仓库只有 chat/completions 一条上游通路）。
FALLBACK_MODELS = (
    {'id': 'spark-x2.6', 'name': 'Spark X2.6',
     'type': 'chat', 'multiplier': 0.0, 'context_length': 1048576,
     'max_tokens': 131072, 'modalities': ['text']},
    {'id': 'deepseek-v4.1-flash', 'name': 'DeepSeek V4.1 Flash',
     'type': 'chat', 'multiplier': 2.0, 'context_length': 1048576,
     'max_tokens': 384000, 'modalities': ['text', 'image']},
    {'id': 'deepseek-v4.1-flash-1017', 'name': 'DeepSeek V4.1 Flash 1017',
     'type': 'chat', 'multiplier': 2.0, 'context_length': 1048576,
     'max_tokens': 384000, 'modalities': ['text', 'image']},
    {'id': 'Hy4-Flash', 'name': 'Hy4 Flash',
     'type': 'chat', 'multiplier': None, 'context_length': 1000000,
     'max_tokens': 64000, 'modalities': ['text', 'image']},
    {'id': 'GLM-5.3-Flash', 'name': 'GLM 5.3 Flash',
     'type': 'chat', 'multiplier': 0.8, 'context_length': 1048576,
     'max_tokens': 131072, 'modalities': ['text', 'image', 'video']},
    {'id': 'qwen3.8-flash', 'name': 'Qwen 3.8 Flash',
     'type': 'chat', 'multiplier': 0.8, 'context_length': 1000000,
     'max_tokens': 131072, 'modalities': ['text', 'image', 'video']},
    {'id': 'doubao-seedream-5.5', 'name': 'doubao-seedream-5.5',
     'type': 'image', 'multiplier': None, 'context_length': 0,
     'max_tokens': 0, 'modalities': ['text', 'image']},
    {'id': 'Hy-Image-3.5-preview', 'name': 'Hy image 3.5 preview',
     'type': 'image', 'multiplier': 0.0, 'context_length': 100000,
     'max_tokens': 0, 'modalities': ['text', 'image']},
    {'id': 'doubao-seedream-5-lite', 'name': 'Doubao seedream 5 lite',
     'type': 'image', 'multiplier': 0.0, 'context_length': 128000,
     'max_tokens': 131072, 'modalities': ['text', 'image']},
    {'id': 'seedance-2-0-fast', 'name': 'Seedance 2.0 Fast',
     'type': 'chat', 'multiplier': None, 'context_length': 0,
     'max_tokens': 0, 'modalities': ['text', 'image', 'video', 'audio']},
    {'id': 'seedance-2-0', 'name': 'Seedance 2.0',
     'type': 'chat', 'multiplier': None, 'context_length': 0,
     'max_tokens': 0, 'modalities': ['text', 'image', 'video', 'audio']},
    {'id': 'seedance-2-5', 'name': 'Seedance 2.5',
     'type': 'chat', 'multiplier': None, 'context_length': 0,
     'max_tokens': 0, 'modalities': ['text', 'image', 'video', 'audio']},
    {'id': 'auto', 'name': '自动',
     'type': 'chat', 'multiplier': None, 'context_length': 1048576,
     'max_tokens': 384000, 'modalities': ['text', 'image']},
)

#: 对实时 `/models` 目录的字段级修正（解析后钉死）。
#:
#: `spark-x2.6` 2026-12-03 起上游名字已是干净的 "Spark X2.6"（无倍率后缀），
#: 解析不到倍率；这里仍把倍率钉死 0.0（限时免费），双保险。
MODEL_FIELD_OVERRIDES = {
    'spark-x2.6': {'multiplier': 0.0},
}


def wire_model(model: object) -> str:
    """对外模型名 → 上游实际认的模型名。"""
    name = str(model or '').strip() or DEFAULT_MODEL
    return MODEL_ALIASES.get(name, name)


def outward_model(model: object) -> str:
    """上游模型名 → 对外模型名。"""
    name = str(model or '').strip()
    return OUTWARD_MODEL_ALIASES.get(name, name)
