"""DuMate（百度搭子）协议常量。

协议事实来自 `wearetheone777/dumate2api`（MIT）的 `src/web-pool.js` 与
`src/dumate-web.js` 的真机实测记录（2026-09 ~ 2026-11）：

  · 网页 cookie（必须含 `BDUSS`）→ `GET /api/dumate/app/token/get`
    → `{result: {token, expired_at}}`，token 约 1 小时；
  · 对话走 `POST https://dumate-svc.baidu.com/gateway/apis/v1/chat/completions`，
    `Authorization: Bearer <token>`，标准 OpenAI 形状（流式 / 非流式都支持）；
  · 签到、积分、用户信息在 `https://www.dumate.cn/api/dumate/*`，同样是网页
    cookie 鉴权。

这里只放地址与稳定常量；协议细节在 `client.py`，账号存储策略在 `store.py`。
"""
from __future__ import annotations

import json
from pathlib import Path

# ── 网页端（cookie 鉴权）────────────────────────────────────
WEB_BASE = 'https://www.dumate.cn'
# 签 token 的候选域。三个域是同一签发服务的三条入口，token 与域无关：
# 主域被墙 / 换域名时切另一条，不改变凭证语义。
WEB_HOSTS = (
    'https://www.dumate.cn',
    'https://dumate.baidu.com',
    'https://console.bce.baidu.com',
)
# 网页接口的生产主域。growth-plan 的 tasks / draw/status 在 www.dumate.cn 上会回
# 裸 403 `{"error":"forbidden"}`（网关层，无 code/message），同一 Cookie 换
# dumate.baidu.com 全部 200；主域遇到这种裸 403 时换域重试一次（见 client._web_json）。
WEB_BASE_FALLBACK = 'https://dumate.baidu.com'

TOKEN_PATH = '/api/dumate/app/token/get'
USER_INFO_PATH = '/api/dumate/user/info'
LOGIN_BONUS_PATH = '/api/dumate/points/loginBonus'
LOGIN_BONUS_INFO_PATH = '/api/dumate/points/loginBonusInfo'
QUOTA_OVERVIEW_PATH = '/api/dumate/points/quota_overview'
# 积分消耗记录（对话扣费明细）。实测必须带 startAt/endAt，否则报「参数错误:StartAt」。
USAGE_RECORDS_PATH = '/api/dumate/points/records/usage'
# 登录奖励在额度包里以这个 source 出现（服务端每天 00:00 自动发放）。
LOGIN_BONUS_SOURCE = 'login_bonus'
DRAW_STATUS_PATH = '/api/dumate/activity/growth-plan/draw/status'
DRAW_PATH = '/api/dumate/activity/growth-plan/draw'
TASKS_PATH = '/api/dumate/activity/growth-plan/tasks'
TASK_COMPLETE_PATH = '/api/dumate/activity/growth-plan/task/complete'
PRIZE_CLAIM_PATH = '/api/dumate/activity/growth-plan/prize/claim'
ACTIVITY_MODULES_PATH = '/api/dumate/activity/growth-plan/modules'
ACTIVITY_PAGE_STATUS_PATH = '/api/dumate/activity/growth-plan/page/status'
ACTIVITY_STATUS_PATH = '/api/dumate/activity/status'
RATE_LIMIT_CHECK_PATH = '/api/dumate/user/rate_limit/check'
# 一次性积分福利活动（1.0.105 首页弹窗）：新人 5000 / 老客 5000，长期有效。
# 状态是 POST `{activityIds: [...], activity_version: 2}`，按 available 条目选
# old / new 任一活动，再 POST grant `{activityId}`；已领取时状态里的 granted=true。
POINTS_ACTIVITY_STATUS_PATH = '/api/dumate/points/activity/status'
POINTS_ACTIVITY_GRANT_PATH = '/api/dumate/points/activity/grant'
POINTS_ACTIVITY_OLD_ID = 'old_n4k7p2'
POINTS_ACTIVITY_NEW_ID = 'new_r8m3x9'
POINTS_ACTIVITY_IDS = (POINTS_ACTIVITY_OLD_ID, POINTS_ACTIVITY_NEW_ID)
POINTS_ACTIVITY_VERSION = 2
POINTS_ACTIVITY_BONUS_POINTS = 5000

# 「成长计划」当前活动 id / 版本（前端 bundle 与参考实现同口径）。
ACTIVITY_ID = 'growth_plan_2026'
ACTIVITY_VERSION = 2
ACTIVITY_STATUS_QUERY = (
    f'?activity_id={ACTIVITY_ID}&activity_version={ACTIVITY_VERSION}')
# 任务列表的终端口径：官方桌面端按 `device=pc` 取，才会带 PC 侧任务
# （PC_PUSH / DUAL_LOGIN 等）；旧实现的 `device=web` 会被裁掉这些任务。
TASKS_DEVICE = 'pc'
TASKS_QUERY = f'?device={TASKS_DEVICE}'
# 邀请有礼兑换的活动标记（桌面端请求体固定带）。
INVITE_REDEEM_ACTIVITY = 'invite_bonus'
# 抽奖 / 领取接口的来源标记（与网页客户端一致）。
ACTIVITY_SOURCE = 'web'
# 任务完成 / 抽奖写接口的来源标记。2026-12-17 社区实锤：这两个写接口要发
# `source: "pc"` 才按桌面端口径记账。官方桌面端（console-client.js）的
# `/api/dumate/*` 全部打 console.bce.baidu.com；带 bce-user-info 的会话由
# client._web_bases 优先走该域，并把它作为 csrftoken 请求头。
ACTIVITY_SOURCE_PC = 'pc'

# 邀请码（「邀请有礼」）：网页端 5090 bundle 的 `/api/dumate/invitation_code/*`。
#   · GET  /get?activityId=        → {invitationCode, type, createdAt, inviteMessage}
#   · GET  /invited/count?activityId= → {invitedCount, totalPoints}
#   · POST /redeem                → body {invitationCode, timezone, source?, activityId?}
# 邀请码区分大小写；新用户 7 天内可填一次，不能填自己的码。
INVITATION_CODE_BASE = '/api/dumate/invitation_code'
INVITATION_CODE_GET_PATH = INVITATION_CODE_BASE + '/get'
INVITATION_CODE_REDEEM_PATH = INVITATION_CODE_BASE + '/redeem'
INVITATION_CODE_INVITED_COUNT_PATH = INVITATION_CODE_BASE + '/invited/count'
INVITATION_TIMEZONE = 'Asia/Shanghai'
# 完成任务时上游用这个业务码表示「该任务次数已发放」（不是失败）。
TASK_ALREADY_GRANTED_CODE = 410121
# 客户端里能自动完成的任务类型（见参考实现 task-runner.js）。
AUTO_TASK_TYPES = ('QUERY_INPUT', 'USE_SKILL')
# 不能自动完成的任务按原因归类；这里的文案只用于后端结果里的一句话说明，
# 界面会用同一套机器可读 reason 渲染本地化提示。
TASK_MANUAL_HINTS = {
    'invite': '需邀请好友注册',
    'subscription': '需开通 / 续费会员',
    'client': '需在客户端完成',
}
# 自动抽奖：单账号最多抽多少次（防止上游返回异常大的 remaining_draws
# 把一次巡检拖死），以及抽奖 / 账号之间的礼貌间隔。每天只跑一次，间隔不必
# 太密；频控严格时上游会回 429，`_draw` 本身不做重试，留给下一轮巡检。
AUTO_DRAW_MAX_PER_ACCOUNT = 20
AUTO_DRAW_INTERVAL_SECONDS = 0.8
AUTO_DRAW_ACCOUNT_INTERVAL_SECONDS = 1.2

# 积分概览要带 clientType/timezone；安装版 1.0.105 另外带
# ignoreLoginBonus=true（桌面端按活跃积分显示，登录奖励包仍会出现在 packages）。
QUOTA_QUERY = (
    '?timezone=Asia%2FShanghai&clientType=desktop&ignoreLoginBonus=true')

# ── 模型网关（Bearer token 鉴权）────────────────────────────
GATEWAY_BASE = 'https://dumate-svc.baidu.com/gateway/apis/v1'
CHAT_PATH = '/chat/completions'
# 云端模型目录：同一个网关、同一份 Bearer token，`GET` 一次就拿到线上真实清单。
# 2026-12-13 实测 200，形状 `{object:"list", data:[{id, limit:{input,output},
# modalities:{input}, thinking:{mode}, tool_call}]}`。它比桌面端 `opencode.json`
# 更新（新模型先上线到这里），也不依赖本机装没装客户端。
MODELS_PATH = '/models'

# 客户端来源标记：统一按官方桌面客户端发 `desktop`（`console-client.js` 固定
# 写 `desktop`）。缺 `X-Dumate-Client-Type` 会被当成非浏览器来源，部分账号直接
# 被拒；签到接口还会同时校验来源与 `dumate-version`——发 `web` 会返回业务码
# 410105「您当前版本无法参加此活动，请更新成最新版本」（2026-12-21 实测），
# 发 `desktop` + 当前版本则正常领取。
CLIENT_TYPE = 'desktop'
# 官方桌面客户端在网页请求里还会带这三个「客户端指纹」头（见
# `build-ts-electron/component/session-proxy/console-client.js`）：
#   · `X-Requested-With: XMLHttpRequest` —— 网关据此区分 XHR 与直连脚本；
#   · `dumate-version` —— 客户端版本，网关按版本决定频控档位；
#   · `X-Dumate-Channel` —— 分发渠道，缺省 `default`（主包）。
# token-farm 之前只发 `Client-Type`，其余三项缺失时会被当成「未知版本客户端」，
# 部分新模型（BG-*）走更严的频控。这三项对旧接口无副作用，统一补齐。
#
# `APP_VERSION` 是应用版本（`DuMate.exe` 的 FileVersion），`APP_BUILD` 是构建号：
# 官方出网 UA 写成 `DumateApp/1.0.105.704`。两段取自安装包
# `resources/app.asar` 里的 `package.json`（`version` / `buildVersion`），并有
# `Main.log`（`currentVersion="1.0.105.704"`）佐证，不是推测值。
APP_VERSION = '1.0.105'
APP_BUILD = '704'
CLIENT_CHANNEL = 'default'
# `riskContext`（渲染器 1.0.105 `riskContext` 构造器）：网页写接口（签到 / 成长
# 任务 / 抽奖 / 活动领取）带上的客户端环境信息。`jt` / `z` / `oz` 来自百度 Banti
# 风控脚本，服务端拿不到时按渲染器的失败兜底发空串；`ver` / `ua` / `c` /
# `baiduid` 可以稳定从客户端版本、UA、设备号与 Cookie 里拼出来。
RISK_APP = 'universe'
RISK_JS_ENV = 'h5'
RISK_JS_TAG = '500d9b9f70'
# 对话网关的 User-Agent。官方桌面客户端转发到 `dumate-svc` 时整串是
# `<调用方 UA> DumateApp/<版本>.<构建>`（opencode 走 ai-sdk，出网日志里就是
# 下面这串）；`DumateApp/...` 后缀是网关识别「官方客户端」的标记，缺了会落到
# 更严的频控档位。网页接口用官方 Electron/Chromium 的 UA（见 `UA`）。
# 1.0.105 仍内置 `@ai-sdk/openai-compatible@1.0.32` 搭配
# `@ai-sdk/provider-utils@3.0.21`，Bun 仍为 1.4.5。
CHAT_UA = ('ai-sdk/openai-compatible/1.0.32 ai-sdk/provider-utils/3.0.21 '
           f'runtime/bun/1.4.5 DumateApp/{APP_VERSION}.{APP_BUILD}')
# 对话体的 `extra_parameters.request_source`：官方客户端固定写 `qianfan-desk`
# （`dumate-main-server` 的 `handler.injectExtraParameters` 注入）。
REQUEST_SOURCE = 'qianfan-desk'
# `X-Dumate-Session-Title` 的长度上限：官方客户端放的是会话标题（首条用户
# 消息），过长的正文既不像标题，也会把请求头撑大。
SESSION_TITLE_MAX = 60
# 没有账号身份时退回的占位值；桌面导入的账号会改用 auth.json 里的
# `bceAccountId`（见 adapter `_gateway_identity`）。
ACCOUNT_ID = 'global'
# 个人额度来源。BG-* 这一批新模型只认 `personal`：缺这个头（或只带它、
# 不带设备号）会回 400 `required headers invalid: bad request`。旧模型
# 带不带都能跑，统一发这一个值，与桌面客户端一致。
PRD_SOURCE = 'personal'

# 安装版 1.0.105 的 Electron 43 / Chromium 150 默认 UA（`Gateway.log` 样本）。
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      f'(KHTML, like Gecko) DuMate/{APP_VERSION} Chrome/150.0.7871.114 '
      'Electron/43.1.1 Safari/537.36')

# token 提前刷新的余量：留 5 分钟，避免请求刚好压在过期点上。
TOKEN_SKEW_SECONDS = 5 * 60
# 上游正常返回 expired_at；解析失败时按 50 分钟兜底（宁可早刷不要晚刷）。
TOKEN_FALLBACK_SECONDS = 50 * 60

# 默认超时（秒）。对话本身可能很长，`idle_timeout` 才是流式的读超时。
TOKEN_TIMEOUT = 15.0
API_TIMEOUT = 20.0
CHAT_TIMEOUT = 600.0
CHAT_IDLE_TIMEOUT = 120.0

# 账号里没有 BDUSS 时调任何接口都会 401，导入阶段就拒绝。
REQUIRED_COOKIE = 'BDUSS'

# ── 扫码登录（百度 Passport）─────────────────────────────────
# DuMate 的网页登录就是百度账号登录；官方页走 passport 的二维码协议
# （`qrloginfrom=pc` 会给同一套「百度 App / 百度智能云 App」二维码）。
# 扫码确认后 `channel/unicast` 回一次性 bduss，再在 `qrbdusslogin` 换正式
# BDUSS / STOKEN。所有请求都带同一份 cookie（BAIDUID 等由 passport 种下）。
PASSPORT_BASE = 'https://passport.baidu.com'
QRCODE_PATH = '/v2/api/getqrcode'
QRCODE_QUERY = '?lp=pc&qrloginfrom=pc'
QR_POLL_PATH = '/channel/unicast'
QR_LOGIN_PATH = '/v3/login/main/qrbdusslogin'

# 扫码确认后要落到 console 域才会种下 `bce-long-term-sessionid`：
# `/api/dumate/*` 的鉴权依赖它，只拿 passport 的 BDUSS 会一直 401。
# 与参考实现 `login-browser.js` 的 SETTLE_URLS 同口径。
CONSOLE_BASE = 'https://console.bce.baidu.com'
CONSOLE_SETTLE_URLS = (
    'https://console.bce.baidu.com/',
    'https://console.bce.baidu.com/ai/',
    'https://dumate.baidu.com/app',
)
# 只带着 passport 的 BDUSS 直接打 console 不一定能拿到会话；官方登录页
# 在拿到 passport 登录态后会走 `/postlogin/passport/wap` 做一次 SSO，
# 由服务端种下 `.bce.baidu.com` 域下的 `bce-long-term-sessionid`。
# 这两步都是普通 GET，用 httpx 就能复现（参考页面 bundle 的 ev()）。
BCE_LOGIN_BASE = 'https://login.bce.baidu.com'
BCE_LOGIN_REDIRECT = 'http://console.bce.baidu.com/'
BCE_POSTLOGIN_PATH = '/postlogin/passport/wap'
BCE_POSTLOGIN_QUERY = {
    'activate': 'true',
    'passportShared': 'true',
    'redirect': BCE_LOGIN_REDIRECT,
    'from': 'dumate',
}
# 落盘时只保留这些域下的 cookie（passport 自己的 PASSID / UBI 没有用）。
COOKIE_DOMAINS = ('baidu.com', 'dumate.cn')

# 扫码状态：unicast 是长轮询，但服务端也可能立刻回 `{errno:1}`；
# 两次查询之间留一点间隔，避免空转打满上游。
QR_WAIT_DELAY = 1.5
QR_POLL_TIMEOUT = 40.0
QR_CODE_TIMEOUT = 20.0
QR_LOGIN_TIMEOUT = 30.0
# 二维码有效期（百度页面约 5 分钟），登录会话按同一时长收尾。
QR_TTL = 300

# 业务码：登录态失效（网页接口 HTTP 200 也可能带这个码）。
EXPIRED_CODES = {10001, 10006}

# ── 模型目录 ────────────────────────────────────────────────
# 按模型的 `max_tokens` 真值（上游 400 错误体实测）。目录里的 `limit.output`
# 是客户端展示值，可能与上游不同（model-text：展示 384000 / 真值 393216）。
# 客户端给的上限超过这里时钳到真值，避免整轮 400。
OUTPUT_CAPS = {
    'dm-auto-model/text.L0': 393216,
    'model-text': 393216,
    'dm-auto-model/mm.L0': 393216,
    'dm-auto-model/mm.L2': 393216,
    'dm-auto-model/text.L1': 2000000,
    'dm-auto-model/text.L2': 131072,
    'glm-5': 131072,
}

# 出网模型名别名（对外名字不变，只改发往上游的 `model`）。
#
# 2026-12-15 真机实测（个人账号，`guard-retry-after-ms` / `retry_after_ms`）：
#   · `deepseek-v41-flash` 有独立的小时级额度：同一账号连续两次请求，第一发
#     200、第二发立刻 429 `user_rate_limit_exceeded. 用户级限流`，响应只给
#     `guard-retry-after-ms≈3600000`（没有标准 `Retry-After`）；空闲一段时间
#     后再发又能 200，随后立刻再发仍是 429 —— 是「窗口内只放行很少次数」，
#     不是请求形态导致的匿名限流；
#   · `model-text` / `dm-auto-model/text.L0` 与它**同一后端**
#     （`X-Dumate-Gw-Realmodel: deepseek-v4.1-flash-low-latency-1017`），
#     上下文 / 图像 / 工具 / 思考档位与价格一致（dumate2api 的 `BACKEND_OF`
#     也把这三个名字合并成一行），但没有这个小时级限制；
#   · 官方桌面端自己的对话用的就是 `model-text` / `dm-auto-model/text.L0`
#     （`Gateway.log` 的 `To remote-llm`），从不发 `deepseek-v41-flash`。
#
# 所以出网时把被限流的名字换成同后端别名，对外仍暴露 `dumate/deepseek-v41-flash`
# （客户端配置、密钥白名单和记账名都不变）。
MODEL_ALIASES = {'deepseek-v41-flash': 'model-text'}

_CATALOG_FILE = Path(__file__).with_name('catalog.json')


def _load_catalog() -> list[dict]:
    """内置模型目录；文件损坏时退回空表（账号页仍可用，只是列不出模型）。"""
    try:
        data = json.loads(_CATALOG_FILE.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    models = data.get('models') if isinstance(data, dict) else None
    if not isinstance(models, list):
        return []
    return [m for m in models if isinstance(m, dict) and str(m.get('id') or '')]


CATALOG = _load_catalog()
CATALOG_AS_OF = '2026-12-28'
