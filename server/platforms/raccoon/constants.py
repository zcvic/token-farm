"""商汤小浣熊（Raccoon / xiaohuanxiong.com）协议常量。

协议事实来自社区实现与真机抓包（见 `docs/reference/raccoon-ref.txt`）：

  · 网页 / 桌面客户端共用同一套后端：`https://xiaohuanxiong.com`；
  · 鉴权是 JWT：`access_token` 约 3 小时、`refresh_token` 约 30 天，
    刷新接口**同时轮换**两者，且 refresh 是**单次使用**的；1.3.6 起
    `refresh` 请求带 `Authorization: Bearer <当前 access>`，且 IAM access
    （JWT `iss` 以 `/iam` 结尾）**不可刷新**、只能到期后重新登录；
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
IAM_AUTH_BASE = f'{ORIGIN}/api/iam/v1/auth'
#: IAM issuer 的**权威写法**：上游 `iamToken.js` 的每个调用方都用
#: `${new URL(ORIGIN).host}/iam`——只有 host，**不带协议**；生产 token 的
#: `iss` 实测就是 `xiaohuanxiong.com/iam`。这里必须按上游原样保存，不要补
#: `https://`：`iamTokenIsValid` 是严格相等比较，多一个协议就永远不匹配，
#: 会让每一条 IAM 账号都被误判成「已过期或无效」。
IAM_ISSUER = 'xiaohuanxiong.com/iam'
#: 带协议的等价写法（旧文档 / 手工导入可能按 URL 写）。比较时由
#: `store.normalize_issuer` 归一，两种写法都认。
IAM_ISSUER_URL = f'{ORIGIN}/iam'
POINTS_BASE = f'{ORIGIN}/api/web/points/v1'
POINTS_V2_BASE = f'{ORIGIN}/api/web/points/v2'
OFFICE_BASE = f'{ORIGIN}/api/web/office/v3'
DESKTOP_BASE = f'{ORIGIN}/api/web/desktop/v1'

CATALOG_PATH = '/model_catalog'
# 1.3.7 `hostedModels.js`：目录请求固定追加 `include_upgrade_model_previews=true`，
# 响应 chat 分类额外带 `upgrade_model_previews[]`，模型条目也带 `upgrade_pricing`
# / `free_pricing`（按会员档位拆的倍率）。本仓只把模型条目的档位定价保留进
# 模型元数据，升级预览列表不进可调用目录，也不用它们改调用或选号。
CATALOG_QUERY = '?include_upgrade_model_previews=true'
CHAT_PATH = '/chat/completions'
REFRESH_PATH = '/refresh'
ENTITLEMENT_PATH = '/entitlement_info'
BALANCE_PATH = '/balance'
BILLS_PATH = '/bills'
SETTING_INFO_PATH = '/setting_info'
#: 网页会话状态（只读）：会话是否还被上游信任，只有这里能读到。
USER_INFO_PATH = '/user_info'
#: IAM 会话确认（1.3.6）：`/api/web/auth/v1/iam/confirm`；渲染器在 200901 时
#: 调它（body 为攻击归因 JSON），主进程账户请求发 `{}`。IAM access 不可刷新。
IAM_CONFIRM_PATH = '/iam/confirm'
#: IAM 登出 / 授权码不在 `/api/web/auth/v1` 下，而是 `/api/iam/v1/auth/*`。
IAM_LOGOUT_PATH = '/logout'
IAM_AUTHORIZATION_CODE_PATH = '/authorization_code'
#: 会话已耗积分（1.3.6 `hostedModels.sessionPoints`）：
#: `GET /api/web/desktop/v1/sessions/{encodeURIComponent(id)}/points-consumed`
#: （`runtime_environment=cloud` 时追加同名查询参数）。
SESSION_POINTS_PATH = '/sessions'
#: 1.3.8 `accountRequests` 的 IAM 授权码换取令牌入口（`/api/iam/v1/auth/login/authorization_code`）；
#: 旧版 `login_with_authorization_code` 只在允许旧凭证的配置下使用。
IAM_LOGIN_AUTHORIZATION_CODE_PATH = '/login/authorization_code'
#: 1.3.8 `user_info` 401 响应头：会话结束原因（`replaced` / `expired`）。
SESSION_REASON_HEADER = 'X-Raccoon-Session-Reason'
SESSION_END_REASONS = ('replaced', 'expired')
#: 运行时心跳（1.3.6 `runtimeHeartbeat.js`）：
#: `GET /api/web/desktop/v1/runtime/hb`，期望 HTTP 204，best-effort。
RUNTIME_HEARTBEAT_PATH = '/runtime/hb'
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
#: 1.3.6 的 asar 仍然只有 1000201~1000207 七个码（无 1000208），其中
#: `1000206 claim_failed` 是「验证码过了、但业务侧领取失败」，**不是**验证码
#: 问题，不能提示用户重试验证码。1000208 不在客户端错误表里，但历史上见过
#: 并发领取回 busy；保留映射成 503，最坏情况也只是被当成可重试，不会误判成
#: 参数错误。值是我们内部用的稳定错误码，`already_claimed` 由适配器当成
#: 「今天已领」。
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
# 1.3.9（2026-12-30 发布，内置 box-agent-runtime 1.0.10）的
# `runtimeAdapter.getClientInfo()` 按 UA 归一出 `desktop-windows`，版本号声明
# `v1.3.9`；`X-Client-Device-ID` 优先用客户端
# 自己的 `clientDeviceId`（见 desktop.read_device_id）。版本号只是声明，上游
# 不按它做严格校验。1.3.6 另外在主进程 `clientRequestHeaders` / 诊断接口里
# 给 API 请求附 `X-Client-Name=package.json clientName（raccoon-work）` /
# `X-Client-Platform` / `X-Client-Version`（原始 `1.3.6`，无 `v`）/
# `X-Client-Page`，但渲染器 `fetchWithAuth` 的 `createHeaders` 没有这一族
# （见 docs/reference/raccoon-ref.txt）。
CLIENT_PLATFORM = 'desktop-windows'
CLIENT_VERSION = 'v1.3.9'
# 主进程诊断头 / `runtime/hb` 用的原始版本串与产品名（不含 `v` 前缀）。
CLIENT_VERSION_RAW = '1.3.9'
CLIENT_DIAGNOSTIC_NAME = 'raccoon-work'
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
# 关键差异：对话头**不带** x-client-device-id（`x-client-device-id` 字段虽
# 存在，但 `host_client_info` 的 device_id 取值为空、被过滤不落头），也不带
# X-Raccoon-Language（那是网页/渲染器头）。把签到接口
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
# 官方 1.3.6 的 `hostedModels.js` 模型目录请求超时 10 秒（客户端常量 10_000ms），
# 且**仅目录读取**在超时后等 `TIMEOUT_RETRY_DELAY_MS=500` 重试一次。
CATALOG_TIMEOUT = 10.0
CATALOG_RETRY_DELAY = 0.5
REFRESH_TIMEOUT = 20.0
CHAT_TIMEOUT = 600.0
CHAT_IDLE_TIMEOUT = 120.0
BALANCE_TIMEOUT = 20.0
BILLS_TIMEOUT = 20.0
# 显式领取的请求超时：客户端 `claimDailyPoints` 写死 `timeout:15e3`。领取
# `claim_token` 寿命很短，等太久没有意义，也只会让签到串行锁多占一会儿。
DAILY_CLAIM_TIMEOUT = 15.0
# 1.3.6 IAM confirm 渲染器写死 10s；运行时心跳写死 5s（best-effort）。
IAM_CONFIRM_TIMEOUT = 10.0
RUNTIME_HEARTBEAT_TIMEOUT = 5.0
# `runtime/heartbeat` 的 `X-Raccoon-Runtime-Id` 时间窗（毫秒）。
RUNTIME_ID_WINDOW_MS = 300_000

# ── 对话默认值 ─────────────────────────────────────────────
# 参考实现实测：给上游预留过大的输出预算更容易触发风控，默认 16k 是折中；
# 客户端显式传 `max_tokens` 时仍以客户端为准。
DEFAULT_MAX_TOKENS = 16_384
DEFAULT_CONTEXT_WINDOW = 128_000
# 上游没有目录时（新部署、目录接口失败）的兜底模型。
# 安装版 1.3.2 / 1.3.3 / 1.3.6 的 `config.yaml` 写
# `sn-deepseek-v4-1-flash-1017`，但兜底仍用限免的 flash-lite：改默认模型会改变
# 「请求不带模型名」的计费与效果，属运行策略，未拍板前不跟客户端配置。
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

# 模型服务权限（2026-12-31 复核安装版 1.3.9 时真机实测）：
#   · HTTP 403 + `error.code=200114`「当前请求无权访问模型服务」；
#   · 本机个人账号（`pro_code_enabled=false` / `pro_office_enabled=false`）拉
#     `GET /api/web/llm/v2/model_catalog` 恒回这个码，渲染器 / 对话两套头族结果
#     一致；同一个 token 读 `user_info` / `balance` / `setting_info` / `tasks`
#     全是 200 —— 说明是**账号没有模型服务权限**，不是登录态失效，也不是
#     200108 / 200109 的账号风控（没有 Retry-After，上游文案也没提异常调用）。
#   · 只换号可能换到有权限的账号；重登 / 等一会儿 / 重试都没用。因此保留 403
#     语义、给专门错误码，**不能**标成 401（会把账号误摘出号池），也**不能**
#     当归一化 429 去冷却。
MODEL_ACCESS_DENIED_CODE = 200114
MODEL_ACCESS_DENIED_CODES = {MODEL_ACCESS_DENIED_CODE}

AUTH_CODES = {200003}
LOGIN_EXPIRED_CODES = {200035, 200822}
# 登录态/凭证失效的业务码：`200009` 需重新登录（只认 JSON 业务码，不搜裸数字，
# 避免用户回显里出现这六个数字就把普通限流判成凭证失效）。1.3.6 主进程
# `accountRequests.js` 把 `200003` / `200009` 同归 unauthorized。
SESSION_DEAD_CODES = {200009}
# 1.3.6 IAM 业务码：`200901`（需要 IAM confirm，主进程 `user_info` 会自动
# confirm 后重试一次；渲染器走 `fetchWithAuth` 的 200901 分支）~ `200905`
# 都是 IAM 侧的业务/服务错误，**不是**登录失效，不能把账号标成 401。
IAM_CONFIRM_REQUIRED_CODE = 200901
IAM_BUSINESS_CODES = {200901, 200902, 200903, 200904, 200905}
# 身份校验失败文案：英文强标记语义明确，直接判 DEAD；中文文案（登录态已失效 /
# 凭证已失效 / 请重新登录）过宽，仅在 HTTP 401/403 鉴权上下文才判 DEAD，
# 其余一律降级为临时错误（不硬禁用健康凭证，见 COD-312）。
IDENTITY_MARKERS = (
    'identity could not be verified', 'invalid token',
    'unauthorized', 'token authentication failed',
)
IDENTITY_PHRASES = ('登录态已失效', '凭证已失效', '请重新登录')
# 额度/积分耗尽的业务码：`1000007` 归 402 积分不足（等次日积分恢复，不硬禁用）。
CREDIT_CODES = {1000007}
# Kimi-K3 采样约束：仅当请求体显式带该键且数值不等于期望值时才改写；
# 未提供不新增，bool / 非数值不处理。模型名按规范化分段匹配（COD-313）。
KIMI_K3_SAMPLING_CONSTRAINTS = {
    'top_p': 0.95,
    'presence_penalty': 0,
    'frequency_penalty': 0,
}

# 1.3.8 `shared/client/reasoning.js` / `localAgentModelRoutingCore.js`：
# 托管目录模型可声明 `reasoning_efforts`，客户端用
# `normalizeReasoningEfforts(model.reasoning_efforts, reasoningEfforts)` 归一成
# 有序去重的子集。`customModelReasoningEfforts` 是 self 定义的六档
# fast/low/medium/high/xhigh/max，但托管模型默认的 `reasoningEfforts` 去掉了
# `low`：只认下面这五个，按此顺序过滤；显式声明但一个都匹配不上时回落
# `['fast']`，非数组 / 字段缺失则不输出该能力。
REASONING_EFFORTS = ('fast', 'medium', 'high', 'xhigh', 'max')
REASONING_EFFORTS_FALLBACK = ('fast',)

# ── 模型目录（离线兜底）────────────────────────────────────
# 逐条抄自 **2026-12-14 安装版 1.3.2 的真机目录**（11 条，全部位于
# `categories[].type=='chat'` 的那一条；客户端 1.3.6 的权威解析只取这一条）；
# 新部署在第一次成功拉目录后会被线上目录覆盖。1.3.6 未重新抓真机目录，兜底
# 维持这份快照。1.3.6 的 `normalizeRaccoonThinking` 要求每档带非空 `label`，
# 但快照里的档位只有 `value`——内部结构继续输出 `levels`，不因缺 label 丢掉档位。
#
# 字段口径与上游一致：`id` = 上游 `model_name`，`context_window` / `max_tokens`、
# `tags`、`visible`、`billing_*`、`params.raccoon_thinking` 全部照抄。唯一的
# 偏离是展示名：真机 `display_description` 是整句中文卖点（"适合复杂办公任务…"），
# 兜底目录改用品牌短名（`Raccoon-Work` / `GLM-5.3`）当 `name`，把长句放
# `description`——表格里读得出来，也不影响按 id 调用。
#
# `visible=false` 只是客户端列表里不展示，**仍可调用**（`raccoon-*` 三条都是）。
DEFAULT_MODELS: list[dict] = [
    {'id': 'raccoon-090dd3', 'name': 'Raccoon-Work',
     'description': '适合复杂办公任务、代码开发、调试和图像识别等任务',
     'context_window': 1000000, 'max_tokens': 100000,
     'tags': ['general', 'office', 'code', 'vision', 'debug', 'analysis',
              'html', 'reasoning', 'auto'],
     'visible': False, 'reasoning': True, 'free': False,
     'billing_multiplier': 1, 'billing_effective_multiplier': 1,
     'billing_status': 'normal',
     'params': {'raccoon_thinking': {
         'managed': True, 'supported': True, 'can_disable': False,
         'display_levels': [{'value': 'level_1'}, {'value': 'level_2'},
                            {'value': 'level_3'}, {'value': 'level_4'},
                            {'value': 'level_5'}],
         'default_level': 'level_1'}}},
    {'id': 'raccoon-19b265', 'name': 'Raccoon-Work-260817-A',
     'description': '适合复杂办公任务、代码开发和综合分析等任务',
     'context_window': 1000000, 'max_tokens': 100000,
     'tags': ['general', 'office', 'code', 'analysis'],
     'visible': False, 'reasoning': True, 'free': False,
     'billing_multiplier': 1, 'billing_effective_multiplier': 1,
     'billing_status': 'normal',
     'params': {'raccoon_thinking': {
         'managed': True, 'supported': True, 'can_disable': False,
         'display_levels': [{'value': 'level_1'}, {'value': 'level_2'},
                            {'value': 'level_3'}, {'value': 'level_4'},
                            {'value': 'level_5'}],
         'default_level': 'level_1'}}},
    {'id': 'raccoon-405a1c', 'name': 'Raccoon-Work-260817-B',
     'description': '适合通用对话、轻量代码和内容处理等任务',
     'context_window': 1000000, 'max_tokens': 100000,
     'tags': ['general', 'chat', 'rewrite', 'summary', 'fast'],
     'visible': False, 'reasoning': True, 'free': False,
     'billing_multiplier': 1, 'billing_effective_multiplier': 1,
     'billing_status': 'normal',
     'params': {'raccoon_thinking': {
         'managed': True, 'supported': True, 'can_disable': False,
         'display_levels': [{'value': 'level_1'}, {'value': 'level_2'},
                            {'value': 'level_3'}, {'value': 'level_4'},
                            {'value': 'level_5'}],
         'default_level': 'level_1'}}},
    {'id': 'sn-sensenova-6-9-flash', 'name': 'SenseNova-6.9-Flash',
     'description': '适合简单问答、内容改写和摘要等轻量任务，响应速度更快',
     'context_window': 1000000, 'max_tokens': 100000,
     'tags': ['general', 'chat', 'rewrite', 'summary', 'fast', 'vision'],
     'visible': True, 'reasoning': True, 'free': True,
     'billing_multiplier': 0.5, 'billing_effective_multiplier': 0,
     'billing_status': 'limited_free',
     'params': {'raccoon_thinking': {
         'managed': True, 'supported': True, 'can_disable': True,
         'display_levels': [{'value': 'level_1'}, {'value': 'level_3'},
                            {'value': 'level_5'}],
         'default_level': 'off'}}},
    {'id': 'sn-sensenova-6-8-flash-lite', 'name': 'SenseNova-6.8-Flash-Lite',
     'description': '适合简单问答、内容改写和摘要等轻量任务，响应速度更快',
     'context_window': 262144, 'max_tokens': 65536,
     'tags': ['general', 'chat', 'rewrite', 'summary', 'fast', 'vision'],
     'visible': True, 'reasoning': True, 'free': True,
     'billing_multiplier': 0.5, 'billing_effective_multiplier': 0,
     'billing_status': 'limited_free',
     'params': {'raccoon_thinking': {
         'managed': True, 'supported': True, 'can_disable': True,
         'display_levels': [{'value': 'level_1'}, {'value': 'level_2'},
                            {'value': 'level_4'}, {'value': 'level_5'}],
         'default_level': 'off'}}},
    {'id': 'sn-qwen4-max', 'name': 'Qwen4-Max',
     'description': '适合复杂办公、代码开发、分析和推理任务',
     'context_window': 1000000, 'max_tokens': 100000,
     'tags': ['general', 'office', 'code', 'analysis', 'html', 'reasoning',
              'vision'],
     'visible': True, 'reasoning': True, 'free': False,
     'billing_multiplier': 0.75, 'billing_effective_multiplier': 0.75,
     'billing_status': 'normal',
     'params': {'raccoon_thinking': {
         'managed': True, 'supported': True, 'can_disable': True,
         'display_levels': [{'value': 'level_1'}, {'value': 'level_3'},
                            {'value': 'level_5'}],
         'default_level': 'off'}}},
    {'id': 'sn-minimax-m4', 'name': 'MiniMax-M4',
     'description': '适合复杂办公、代码开发、分析和推理任务',
     'context_window': 1000000, 'max_tokens': 262144,
     'tags': ['general', 'office', 'code', 'analysis', 'html', 'reasoning',
              'vision'],
     'visible': True, 'reasoning': True, 'free': False,
     'billing_multiplier': 1, 'billing_effective_multiplier': 0.8,
     'billing_status': 'discount',
     'params': {'raccoon_thinking': {
         'managed': True, 'supported': True, 'can_disable': False,
         'display_levels': [{'value': 'level_1'}, {'value': 'level_2'},
                            {'value': 'level_3'}, {'value': 'level_4'},
                            {'value': 'level_5'}],
         'default_level': 'level_1'}}},
    {'id': 'sn-glm-5-3', 'name': 'GLM-5.3',
     'description': '适合复杂办公任务、代码开发和调试等任务',
     'context_window': 1000000, 'max_tokens': 100000,
     'tags': ['general', 'office', 'code', 'debug', 'analysis', 'html',
              'reasoning'],
     'visible': True, 'reasoning': True, 'free': False,
     'billing_multiplier': 0.75, 'billing_effective_multiplier': 0.75,
     'billing_status': 'normal',
     'params': {'raccoon_thinking': {
         'managed': True, 'supported': True, 'can_disable': False,
         'display_levels': [{'value': 'level_1'}, {'value': 'level_3'},
                            {'value': 'level_5'}],
         'default_level': 'level_1'}}},
    {'id': 'sn-kimi-k3-1-pro', 'name': 'Kimi-K3.1-Pro',
     'description': '适合复杂办公任务、代码开发、调试和图像识别等任务',
     'context_window': 1000000, 'max_tokens': 100000,
     'tags': ['general', 'office', 'code', 'vision', 'debug', 'analysis',
              'html', 'reasoning'],
     'visible': True, 'reasoning': True, 'free': False,
     'billing_multiplier': 1, 'billing_effective_multiplier': 1,
     'billing_status': 'normal',
     'params': {'raccoon_thinking': {
         'managed': True, 'supported': True, 'can_disable': False,
         'display_levels': [{'value': 'level_1'}, {'value': 'level_3'},
                            {'value': 'level_5'}],
         'default_level': 'level_1'}}},
    {'id': 'sn-glm-5-3-flash', 'name': 'GLM-5.3-Flash',
     'description': '适合通用对话、轻量代码和内容处理等任务',
     'context_window': 1000000, 'max_tokens': 100000,
     'tags': ['general', 'chat', 'rewrite', 'summary', 'fast', 'vision',
              'auto'],
     'visible': True, 'reasoning': True, 'free': False,
     'billing_multiplier': 0.2, 'billing_effective_multiplier': 0.2,
     'billing_status': 'normal',
     'params': {'raccoon_thinking': {
         'managed': True, 'supported': True, 'can_disable': False,
         'display_levels': [{'value': 'level_1'}, {'value': 'level_3'},
                            {'value': 'level_5'}],
         'default_level': 'level_1'}}},
    {'id': 'sn-deepseek-v4-1-flash-1017', 'name': 'DeepSeek-V4.1-Flash-1017',
     'description': '适合通用对话、代码开发、复杂分析和推理任务',
     'context_window': 1000000, 'max_tokens': 100000,
     'tags': ['general', 'code', 'html', 'analysis', 'reasoning', 'auto',
              'vision'],
     'visible': True, 'reasoning': True, 'free': False,
     'billing_multiplier': 0.25, 'billing_effective_multiplier': 0.25,
     'billing_status': 'normal',
     'params': {'raccoon_thinking': {
         'managed': True, 'supported': True, 'can_disable': True,
         'display_levels': [{'value': 'level_1'}, {'value': 'level_3'},
                            {'value': 'level_5'}],
         'default_level': 'off'}}},
]

# 识图能力**不能只看目录里的 `vision` 标签**：上游实测两个方向都错过。表里的
# 结论来自真机实测（2026-09 ~ 2026-12），未测过的模型回退到目录标签。
#   · `sn-glm-5-3` 标签写 vision，实测丢图 → 必须按 False 拦；
#   · `sn-glm-5-3-flash` 当时没有标签却能识图 → True（现在标签也补上了）；
#   · `sn-kimi-k3` / `sn-deepseek-v4-1-flash` 的旧 id 保留给过期缓存，改名后的
#     `sn-kimi-k3-1-pro` / `sn-deepseek-v4-1-flash-1017` 沿用同一结论（标签一致）。
#   · 1.3.2 的目录标签已经和实测对齐（`sn-glm-5-3` 不再标 vision，其他视觉
#     模型都带 vision），但旧缓存 / 上游回滚仍可能给出错标签，表继续保留。
MEASURED_VISION: dict[str, bool] = {
    'sn-sensenova-6-8-flash-lite': True,
    'sn-glm-5-3': False,
    'sn-glm-5-3-flash': True,
    'sn-kimi-k3': True,
    'sn-kimi-k3-1-pro': True,
    'sn-deepseek-v4-1-flash': True,
    'sn-deepseek-v4-1-flash-1017': True,
}
