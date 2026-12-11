"""商汤小浣熊（Raccoon / xiaohuanxiong.com）协议常量。

协议事实来自社区实现与真机抓包（见 `docs/reference/raccoon-ref.txt`）：

  · 网页 / 桌面客户端共用同一套后端：`https://xiaohuanxiong.com`；
  · 鉴权是 JWT：`access_token` 约 3 小时、`refresh_token` 约 30 天，
    刷新接口**同时轮换**两者，且 refresh 是**单次使用**的；
  · LLM 网关 `GET /api/web/llm/v2/model_catalog` 与
    `POST /api/web/llm/v2/chat/completions`，OpenAI Chat Completions 形状；
  · 积分接口 `GET /api/web/points/v1/balance`，账单 `GET .../bills`
    （`type=income` 只看发放；发放条目带 `expire_at`，每日 300 分 7 天有效）；
  · 每日积分有两套入口：
      ① 登录发放：`POST /api/web/desktop/v1/login/points/grant`，桌面端登录后
         调用；读 `GET /api/web/office/v3/setting_info` 也可能触发懒发放
         （`data.point_grant_popups`）。1.2.x 的签到走这条；
      ② 显式领取（1.3.0 新增）：`setting_info` 回 `data.daily_point_claim`，
         `enabled && status=claimable` 时调
         `POST /api/web/points/v2/daily-claim/prepare` 拿 `claim_token`，再调
         `POST /api/web/points/v2/daily-claim`（body 带 `captcha_param`）。
         验证码是阿里云验证码 2.0 的 **popup 滑块**，无头环境无法自动完成，
         因此本项目只在账号上显式带了 `captchaParam` 时才尝试。

这里只放地址、稳定常量与离线兜底；协议解析在 `client.py`，账号存储策略在
`store.py`，选号 / 冷却在 `adapter.py`。
"""
from __future__ import annotations

import platform

# ── 上游 ────────────────────────────────────────────────────
ORIGIN = 'https://xiaohuanxiong.com'
LLM_V2 = f'{ORIGIN}/api/web/llm/v2'
LLM_V1 = f'{ORIGIN}/api/web/llm/v1'
AUTH_BASE = f'{ORIGIN}/api/web/auth/v1'
POINTS_BASE = f'{ORIGIN}/api/web/points/v1'
POINTS_V2_BASE = f'{ORIGIN}/api/web/points/v2'
OFFICE_BASE = f'{ORIGIN}/api/web/office/v3'
DESKTOP_BASE = f'{ORIGIN}/api/web/desktop/v1'

CATALOG_PATH = '/model_catalog'
CHAT_PATH = '/chat/completions'
REFRESH_PATH = '/refresh'
ENTITLEMENT_PATH = '/entitlement_info'
BALANCE_PATH = '/balance'
BILLS_PATH = '/bills'
SETTING_INFO_PATH = '/setting_info'
#: 网页会话状态（只读）：会话是否还被上游信任，只有这里能读到。
USER_INFO_PATH = '/user_info'
#: 桌面端登录时领取每日积分（1.2.x 客户端的真实入口）。
GRANT_PATH = '/login/points/grant'
#: 1.3.0 的显式领取：先 prepare 拿 `claim_token`，再带验证码 claim。
DAILY_CLAIM_PREPARE_PATH = '/daily-claim/prepare'
DAILY_CLAIM_PATH = '/daily-claim'

#: 显式领取用的阿里云验证码 2.0 参数（客户端渲染器里写死，`popup` 滑块）。
#: 仅作记录：`captcha_param` 必须由前端完成验证后产出，服务端无法伪造。
DAILY_CLAIM_CAPTCHA_SCENE = '1pkmy0x3'
DAILY_CLAIM_CAPTCHA_PREFIX = 'hk1r5l'
#: `daily-claim` 的业务错误码（客户端 `account.dailyClaim.errors` 同一套）。
#: 值是我们内部用的稳定错误码，`already_claimed` 由适配器当成「今天已领」。
DAILY_CLAIM_CODES: dict[int, str] = {
    1000201: 'captcha_invalid',
    1000202: 'captcha_unavailable',
    1000203: 'claim_expired',
    1000204: 'already_claimed',
    1000205: 'claim_processing',
    1000206: 'claim_failed',
    1000207: 'claim_expired',
    1000208: 'claim_busy',
}

# 浏览器的 UA 是上游风控的判据之一：非浏览器 / 非官方客户端更容易被
# 200108 拦。这里用 Windows Chrome 的常见值，与参考实现一致。
USER_AGENT = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
              'AppleWebKit/537.36 (KHTML, like Gecko) '
              'Chrome/131.0.0.0 Safari/537.36')

# 桌面端「渲染器」接口（每日积分触发 / 显式领取等）会校验客户端头。安装版
# 1.3.0 的领取接口按 UA 归一出 `desktop-windows`，版本号直接透传 `v1.3.0`；
# `X-Client-Device-ID` 优先用客户端自己的 `clientDeviceId`
# （见 desktop.read_device_id）。版本号只是声明，上游不按它做严格校验。
CLIENT_PLATFORM = 'desktop-windows'
CLIENT_VERSION = 'v1.3.0'
# 日志 / host_client_info 里的完整平台标识，仅作记录。
CLIENT_HOST_PLATFORM = 'desktop-windows-x64'
RACCOON_LANGUAGE = 'zh'

# ── 对话请求头族（官方 box-agent 运行时，≠ 渲染器接口头族）────────
# 官方**对话**不是渲染器直接发，而是本地 Python 运行时 `box-agent-acp.exe`
# 走 OpenAI SDK 发出，头由 `ClientInfo.headers_for_url` 生成（反编译自安装版
# `box-agent-runtime` 的 PYZ + 渲染器 `build/electron/main/agent/boxAgentManager.js`）：
#   · x-client-name       = host_client_info.name = package.json 的 `name`
#   · x-client-platform   = normalizeDesktopPlatform(win32,x64) = desktop-windows-x64
#   · x-client-version    = 归一化版本（`v` 前缀，正则校验 major.minor.patch）
#   · x-client-os-version = os.release() / platform.version()
#   · x-client-channel    = 固定 `official`
# 关键差异：对话头**不带** x-client-device-id（host_client_info 里根本没有
# device_id 字段），也不带 X-Raccoon-Language（那是网页/渲染器头）。把签到接口
# 的 X-Client-* 连同 `rc-<hex>` 设备号套到对话上，正是 200109「非官方客户端」
# 的指纹差。详见 docs/reference/raccoon-ref.txt。
CLIENT_NAME = '@raccoon/office-desktop'
CLIENT_RUNTIME_PLATFORM = 'desktop-windows-x64'
CLIENT_CHANNEL = 'official'

# 官方运行时用 OpenAI Python SDK 2.8.0 发对话（PYZ 里 `openai._version` 实测），
# 它会自动带一组 User-Agent + X-Stainless-* 指纹。本机 host_client_info 实测
# `os_version=10.0.19045`（= platform.version() / os.release()）。
OPENAI_SDK_VERSION = '2.8.0'
# 官方 box-agent 运行时是 CPython 3.12（CArchive 里 python312.dll），但补丁号
# 被 PyInstaller 压缩、静态取不到；X-Stainless-Runtime-Version 是跟随运行时的
# 可变值，用本机 Python 版本即可（同 3.x 系列形状）。
RUNTIME_PYTHON_VERSION = platform.python_version()
# 动态取值见 client._stainless_os / _stainless_arch；这两个是 Windows x64 的常用映射。
STAINLESS_OS_BY_PLATFORM = {
    'win32': 'Windows', 'darwin': 'MacOS', 'linux': 'Linux',
}
STAINLESS_ARCH_BY_MACHINE = {
    'AMD64': 'x64', 'x86_64': 'x64', 'arm64': 'arm64', 'aarch64': 'arm64',
    'x86': 'x86', 'i386': 'x86', 'i686': 'x86',
}

# ── 令牌寿命（上游不给到期时间时兜底）──────────────────────
ACCESS_TTL_SECONDS = 3 * 60 * 60
REFRESH_TTL_SECONDS = 30 * 24 * 60 * 60
# 提前 5 分钟换新：避免请求刚好卡在 JWT 过期边界。
TOKEN_SKEW_SECONDS = 5 * 60
# 刷新失败（非鉴权类）后的冷却：一次性 refresh token 不能每个请求都打。
REFRESH_FAIL_COOLDOWN = 60

# ── 超时（秒）──────────────────────────────────────────────
CATALOG_TIMEOUT = 20.0
REFRESH_TIMEOUT = 20.0
CHAT_TIMEOUT = 600.0
CHAT_IDLE_TIMEOUT = 120.0
BALANCE_TIMEOUT = 20.0
BILLS_TIMEOUT = 20.0

# ── 对话默认值 ─────────────────────────────────────────────
# 参考实现实测：给上游预留过大的输出预算更容易触发风控，默认 16k 是折中；
# 客户端显式传 `max_tokens` 时仍以客户端为准。
DEFAULT_MAX_TOKENS = 16_384
DEFAULT_CONTEXT_WINDOW = 128_000
# 上游没有目录时（新部署、目录接口失败）的兜底模型。
DEFAULT_MODEL = 'sn-sensenova-6-8-flash-lite'

# 账号级风控：HTTP 429 + `"type":"rate_limit_error"`，但**不是模型限流**。
# 换号、换模型、重试都无效，只能等上游自行解除；继续重试只会加深封禁。
#   · 200108「系统检测到当前账号存在异常调用，模型调用功能已暂时受限」
#   · 200109「检测到异常调用或非官方客户端访问，账号已临时限制使用」
# 时长依据（Coding2API `dbb3b728e7`，2026-11-30，n=36）：200108 一簇 ≤60min、
# 主体 4~12h、中位 388min、最长 870min，无一超过 24h → 12h 起步；
# 200109 上游只说「几小时后自动解除」，下界由 4h 收紧到 3h（Coding2API
# `13745aa8f4`，2026-12-07 同出口实测：一账号命中后 2h33m 仍回同一码、冷却重计，
# 另一账号 3h21m 已恢复；2.5h 不够，取 3h）。
# zhlcba/dsh-raccoon-connect 0.2.6 独立得出同一结论：200108 必须归为不可重试
# 的账号级错误，不能按状态码 429 当模型限流。
RISK_CONTROL_CODES = {200108, 200109}
RISK_CONTROL_COOLDOWN = 12 * 60 * 60
RISK_CONTROL_COOLDOWN_UNOFFICIAL = 3 * 60 * 60
# 兼容旧名字：此前只有 200108 一个码。
RATE_LIMIT_CODES = RISK_CONTROL_CODES

# 模型级限流（账号 × 模型频率窗口），**不是**账号级风控：
#   · 上游单账号并发约 5，第 6 个回 `429 user_model_rate_limited`；
#   · 账号×模型频率窗口恢复**中位约 25 分钟**（pi-provider-xhx 实测）。
# 换模型仍可用，所以它不是封号；但按普通 429 只冻 60 秒，解冻后会立刻再撞
# 同一个窗口，表现就是「账号频繁进入冷却」。默认按窗口中位数冻满；上游给了
# `Retry-After` 时以响应头为准（client._retry_after）。
MODEL_RATE_LIMIT_COOLDOWN = 25 * 60
# 响应正文里点名限流类型的字符串。业务码在 `error.code` 时可能是**字符串**
# （`_code_of` 只认整数，读不到它），所以对 code/type/message 做子串匹配。
MODEL_RATE_LIMIT_HINTS = ('user_model_rate_limited',)

AUTH_CODES = {200003}
LOGIN_EXPIRED_CODES = {200035, 200822}

# ── 模型目录（离线兜底）────────────────────────────────────
# 2026-09 真机可见模型；新部署在第一次成功拉目录后会被线上目录覆盖。
DEFAULT_MODELS: list[dict] = [
    # 安装版客户端 `config.yaml` 里的默认模型（Raccoon-Work）。目录接口不可用时
    # 至少要能按客户端默认名调用，不能一上来就判「没有模型」。
    {'id': 'raccoon-090dd3', 'name': 'Raccoon-Work',
     'context_length': 1000000, 'max_tokens': 100000,
     'tags': ['general', 'office', 'code', 'vision', 'debug', 'analysis',
              'html', 'reasoning', 'auto'],
     'visible': True, 'reasoning': True, 'free': False},
    {'id': 'sn-sensenova-6-8-flash-lite',
     'name': 'SenseNova-6.8-Flash-Lite', 'context_length': 256000,
     'max_tokens': 63999, 'tags': ['general', 'chat', 'vision'],
     'visible': True, 'reasoning': False, 'free': True},
    {'id': 'sn-glm-5-3', 'name': 'GLM-5-3', 'context_length': 1000000,
     'max_tokens': 100000, 'tags': ['code', 'reasoning'], 'visible': True,
     'reasoning': True, 'free': False},
    {'id': 'sn-kimi-k3', 'name': 'Kimi-K3', 'context_length': 1000000,
     'max_tokens': 100000, 'tags': ['general', 'vision', 'reasoning'],
     'visible': True, 'reasoning': True, 'free': False},
    {'id': 'sn-glm-5-3-flash', 'name': 'GLM-5-3-Flash',
     'context_length': 1000000, 'max_tokens': 100000,
     'tags': ['chat', 'fast'], 'visible': True, 'reasoning': True,
     'free': False},
    {'id': 'sn-deepseek-v4-pro', 'name': 'DeepSeek-V4-Pro',
     'context_length': 1000000, 'max_tokens': 100000,
     'tags': ['code', 'reasoning'], 'visible': True, 'reasoning': True,
     'free': False},
    {'id': 'sn-deepseek-v4-1-flash', 'name': 'DeepSeek-V4.1-Flash',
     'context_length': 1000000, 'max_tokens': 100000,
     'tags': ['general', 'fast'], 'visible': True, 'reasoning': True,
     'free': False},
]

# 识图能力**不能只看目录里的 `vision` 标签**：上游实测两个方向都错过。这份
# 表是 2026-09 的真机结论，未测过的模型回退到目录标签。
MEASURED_VISION: dict[str, bool] = {
    'sn-sensenova-6-8-flash-lite': True,
    'sn-glm-5-3': False,
    'sn-kimi-k3': True,
    'sn-glm-5-3-flash': True,
    'sn-deepseek-v4-1-flash': True,
}
