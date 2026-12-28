"""多平台适配层。

`import server.platforms` 即完成所有内置平台的注册——网关与管理端只通过
`registry` 找到它们，不直接 import 具体平台，避免新增平台时改到路由代码。

当前平台：

  · WorkBuddy —— 账号池由随包的 `workbuddy2api`（Go）持有，网关对它的转发保持
    原样（模型名不带平台前缀）。本包里的 `workbuddy` 适配器**只给组合用**：
    它不出现在平台下拉里，也不能被 `<name>/<model>` 前缀命中（`routable=False`）。
  · Trae —— 原生实现，模型名以 `traecn/` / `traecom/` 为区域前缀，旧式
    `trae/` 继续兼容。
  · Qoder —— 内置网关实现（vendor 自 `qoder2api-hub`），模型名以
    `qodercn/` / `qodercom/` 为区域前缀（旧式 `qoder/` 兼容），国内版 /
    国际版账号由内置网关持有。
  · Loomy —— 原生实现（讯飞星火 Loomy），单区域平台，模型名以 `loomy/`
    为前缀。账号服务 `account.xfinfr.com`，模型网关 OpenAI 兼容。
  · DuMate —— 原生实现（百度搭子），单区域平台，模型名以 `dumate/` 为前缀。
    凭证是网页 Cookie（`BDUSS`），登录支持百度 Passport 扫码或手工粘贴
    Cookie，模型网关 OpenAI 兼容。
  · MiniMax Code —— 原生实现（mcode），分国内 / 国际两站，模型名以
    `minimaxcn/` / `minimaxcom/` 为前缀。凭证是 OAuth refresh token，
    对话端点是 Anthropic Messages 兼容（适配器内部翻译成 OpenAI 形状）。
  · Discovery —— 原生实现（Intern TokenPlan），单区域平台，模型名以
    `discovery/` 为前缀。对话凭证是一把 API Key，`Bearer` 直连，OpenAI 兼容；
    上游没有余额接口，额度靠 `GET /v1/models` 探。控制台 `uaa-token` 用于墨点
    余额 / 签到；网页登录打开控制台登录页后自动读取本机浏览器 Cookie，并自动
    创建 / 复用一把 API Key（读不到时粘贴 Cookie 兜底）。
  · Kilo —— 原生实现（kilo.ai），单区域平台，模型名以 `kilo/` 为前缀。
    凭证是设备授权码换来的一年期 API token，对话走 `ai-gateway.kilo.ai`
    （OpenRouter schema 的 OpenAI 兼容层），余额是**美元**。
  · Cline —— 原生实现（cline.bot），单区域平台，模型名以 `cline/` 为前缀。
    凭证是 WorkOS 设备码换来的 refresh token（**一次性轮换**），对话要带
    Cline 客户端伪装头；免费档只认流式，适配器内部聚合。
  · 豆包（doubao）—— 原生实现（www.doubao.com），单区域平台，模型名以
    `doubao/` 为前缀。凭证是**网页 Cookie**（抓包导入，没有扫码登录）；
    对话端点固定返回 SSE，适配器内部翻译成 OpenAI chunk；上游不返回 usage，
    统计按「字符 ÷ 1.7」估算。
  · WPS 灵犀（lingxi）—— 原生实现（lingxi.wps.cn），单区域平台，模型名以
    `lingxi/` 为前缀。凭证是**网页 Cookie**（`wps_sid`，抓包导入，没有扫码
    登录）。一次对话是「建会话 → 领 run → SSE 对话」三步握手；正文在
    `choices[].text`、没有 `[DONE]`，适配器内部翻译成 OpenAI chunk。
  · 商汤小浣熊（raccoon）—— 原生实现（xiaohuanxiong.com），单区域平台，
    模型名以 `raccoon/` 为前缀。凭证是 JWT（网页版 access + **一次性
    refresh**；安装版客户端只有约 30 天的 access，按「仅 access」账号用），
    对话是 OpenAI Chat Completions；目录在线拉取，签到走桌面端领取接口
    `desktop/v1/login/points/grant` + `setting_info` 懒发放（1.3.0 还有需要
    客户端验证码的 `points/v2/daily-claim` 显式领取）后按积分账单核对，
    到期明细按发放账单 FIFO 折算。
  · 华为云 CodeArts 码道（codearts）—— 原生实现（snap-access.cn-north-4），
    单区域平台，模型名以 `codearts/` 为前缀。凭证是 STS 临时 AK/SK +
    `security_token`（每个请求做 `SDK-HMAC-SHA256` 签名），`refresh_token`
    **一次性轮换**且与 DPoP 私钥绑定；对话是 OpenAI 形状，但 SSE 里的 `text`
    是**累计全文**，适配器内部改成增量 chunk。模型目录按账号三路合并，限时
    福利模型要带 `maas_type: benefit`。
  · AutoClaw（autoclaw）—— 原生实现（智谱 / Z.ai），分国内 / 国际两站，
    模型名以 `autoclawcn/` / `autoclawcom/` 为前缀。国内是手机号 + 短信验证码
    登录，国际是 Google / z.ai OAuth（只做「打开授权页 + 粘回调」）；凭证是
    access + **一次性 refresh** JWT，`deviceId` 必须持久化。对话是 OpenAI
    形状，国内 2.x 禁发 `max_tokens` 族。
  · Accio（accio）—— 原生实现（阿里国际站 AI 电商工作台），分国内 / 国际
    两站，模型名以 `acciocn/` / `acciocom/` 为前缀。登录是 OAuth 2.0 + PKCE
    （打开授权页 + 本机回环 / 粘回调）；凭证是 access + refresh token，
    设备指纹 `utdid` 必须持久化。对话是 Gemini 风格 SSE，适配器内部翻译成
    OpenAI chunk。**没有签到**：每日积分由登录触发服务端发放。
  · Runable —— 原生实现（runable.com），单区域平台，模型名以 `runable/` 为
    前缀。凭证是网页会话 token（手工粘贴，没有 refresh、没有网页登录）；
    对话是自定义 SSE（`/api/chat/text`，多轮压平成一条文本），适配器内部翻译
    成 OpenAI chunk。只有三个免费 Claude 模型，没有额度查询接口。
  · BAILU（bailu）—— 原生实现（白鹿），单区域平台，模型名以 `bailu/` 为
    前缀。凭证是 OpenAI 兼容 API Key（对话 / 目录）与门户登录 Cookie（积分 /
    签到）；签到需 Cap 人机验证，无 ticket 被拒时如实上报，不伪造成功。
  · MoBook（mobook）—— 原生实现（墨宝），单区域平台，模型名以 `mobook/`
    为前缀。凭证是 OpenAI 兼容 API Key（对话 / 目录）与网页 Cookie（`_tk` +
    `_uid`，墨滴积分 / 签到）；网页接口按 `appKey + MD5 签名` 鉴权。
  · Tabbit（tabbit）—— 原生实现，单区域平台，模型名以 `tabbit/` 为前缀。
    凭证是网页登录的 `token` cookie；对话是三步自定义 SSE（建会话 → 排队 →
    join），由客户端翻译成 OpenAI chunk；签到是桌面宠物活动。
  · AStudio（astudio）—— 原生实现（讯飞星辰 Astron Studio），单区域平台，
    模型名以 `astudio/` 为前缀。两种凭据：模型凭据（JWT）走 OpenAI Responses
    网关，网页会话 Cookie 管积分与每日登录积分；签到以「每日登录赠送」流水
    为唯一判据，没有流水就不算成功。
  · Meoo（meoo）—— 原生实现（秒悟），单区域平台，模型名以 `meoo/` 为前缀。
    个人 AK 管身份 / 积分，项目 AK 管 OpenAI 兼容网关（缺则用个人 AK 现场开通），
    网页 Cookie（可选）管每日登录积分；设备授权拿不到 Cookie，没有就明确说
    签到不可用。
  · Coze（coze）—— 原生实现（火山引擎 coze.cn 桌面客户端 Coze Claw，1.1.54
    起界面品牌显示为「TRAE轻量版」），单区域平台，模型名以 `coze/` 为前缀。
    凭证是整段 `.coze.cn` 网页 Cookie（可手工粘贴，也可从本机客户端一键导入）；
    对话是 select_model → message/chat → 轮询 message/list 的三步链路；积分读
    `/api/marketplace/trade/credit/balance`（`/agent/quota` 只是 Agent 额度，
    不是积分）；签到走每日登录积分 `/api/marketplace/incentive/activity/reward`
    （查询与领取是同一个端点），以响应里的 `granted_today` / `granted_this_time`
    判到账，不把接口 200 当成已领。
  · DevEco Code（deveco）—— 原生实现（华为 DevEco Studio 内置 AI 编码后端），
    单区域平台，模型名以 `deveco/` 为前缀。凭证是华为账号的 `accessToken`
    （Bearer），由约 30 天有效的 `jwtToken` 换发；登录走华为账号 OAuth 回环
    回调 + tempToken 换 jwtToken。对话是 OpenAI Chat Completions 形状，但
    GLM-5.3 把思维链混在 `content` 里，适配器拆到 `reasoning_content`。
  · 魔搭 ModelScope（modelscope）—— 原生实现（魔搭社区），分国内 / 国际两站，
    模型名以 `modelscopecn/` / `modelscopeai/` 为前缀（旧式 `modelscope/` 与
    `modelscopecom/` 兼容）。凭证可以是 `ms-...` 访问令牌，或网页 Cookie：令牌
    用于对话 / 模型目录走 `Authorization: Bearer`，也当 `m_session_id` Cookie
    用于签到 / 余额 / 账单；只有网页 Cookie 时导入 / 刷新 / 对话前会自动列出
    网页令牌清单并换出（没有就新建）`ms-...` 令牌，`apiKey` 与 `cookie` 分开
    存储。
    按次扣魔粒（`/v1/models` 不带单价，快照里没有的模型不猜）；签到以账单
    `EARN` 流水核对实际到账，不把「登录接口 200」当成成功。
  · LobsterAI（lobsterai）—— 原生实现（网易有道龙虾），单区域平台，模型名以
    `lobsterai/` 为前缀。凭证是 accessToken（JWT）+ refreshToken（一次性
    轮换）；对话是 OpenAI Chat Completions 形状但**只接受流式**，思考档位
    包进 `lobsterai_options` 并走 default → high → none 阶梯，流首 / 流中的
    额度与权限错误由客户端判错换号。登录是 OAuth 授权码 + 本机回环回调，
    签到走活动三步（slot → context → check_in），积分读 `profile-summary`。
    **官方条款不允许第三方转接，账号可能因此受限**（见参考文档）。
  · QuWork（quwork）—— 原生实现（qurvis），单区域平台，模型名以 `quwork/`
    为前缀。两段凭据**用途分离**：`llmToken`（模型凭据）走
    `https://llm.quwork.cn/v1` 的 OpenAI 兼容网关；平台 `token` 走
    `https://llm.rrzu.com` 查积分 / 签到 / 续期（约 2 小时过期，按剩余 ≤ 总
    有效期 50% 自动续，绝不覆盖 `llmToken`）。上游对话只支持流式，非流式请求
    由适配器现场聚合；签到以「回读 status 的 `claimed`」为唯一判据。登录是手机号
    + 短信验证码（登录即注册）；也能从本机桌面端 / DSH 凭据只读导入。
  · 华为云 果办 OfficeAce（officeace）—— 原生实现（OfficeClaw / AgentArts），
    单区域平台，模型名以 `officeace/` 为前缀。两组凭据**用途分离**：模型网关
    `appKey` / `appSecret`（HTTP Basic，不过期）走 `/v1/chat/completions`
    与 `/v1/models`；订阅面 STS 三元组（每个请求 `V11-HMAC-SHA256` 签名，
    约 1 小时过期）走 `/v1/subscription` 查积分、`bonus/claim` 签到、
    `model-token-rates` 取倍率，由**一次性轮换**的 refresh token + DPoP 私钥
    续期。上游是原生 OpenAI 协议，SSE 直接透传；目录只列 `/v1/model-token-
    rates` 白名单里的 7 条可调模型（其余 30 条是占位）。签到幂等：2xx 且
    `bonus_skus` 为空即「今日已领」，并前后读订阅核对增量。登录是华为云账号
    OAuth 授权码（PKCE + DPoP，state 轮询，不需要本机回环回调）；也能从本机
    桌面端 `models.json` 只读导入（只有模型凭据，没有签到 / 额度）。
  · 蚂蚁数科 DTMaaS（dtmaas）—— 原生实现（Ant Digital MaaS），单区域平台，
    模型名以 `dtmaas/` 为前缀。凭证用途分离：API Key（`sk-…`，Bearer）走
    OpenAI 兼容网关 `maas-api.antdigital.com/v1` 对话与模型目录；控制台会话
    Cookie + `tenantId` 走 `maas.antdigital.com` 查 Credits 余额与套餐到期。
    只有 API Key 的账号能对话、读不到积分；控制台 Cookie 失效不把 API Key
    判成登录失效。模型目录分页拉取并并行查公开目录，标记「限时免费」、识别
    读图能力并过滤非对话模型；流式透传在 Ling 缺 `[DONE]` 且干净结束时补
    终止帧。**没有签到、没有网页登录**，支持粘贴整段 Cookie / API Key 导入。
  · CCode（ccode.si）—— 原生实现，单区域平台，模型名以 `ccode/` 为前缀。
    只有 API key（在 `app.ccode.si/keys` 创建）一种凭据，走
    `https://api.ccode.si/v1` 的 OpenAI 兼容对话与 `/models` / `/limits` /
    `/key` / `/usage` 只读端点；没有签到、网页登录或 Cookie 流程。官方 CLI
    1.12.9 起 chat 带三道门槛（`User-Agent: Bun/1.4.2`、
    `x-ccode-client: ccode/1.12.9`、`messages[0]` system 开头句），由客户端
    自动补齐；403 `plan_required` 改写成双语升级提示，其余 403 / 401 原样
    透传。额度按美元计（5 小时 / 周 / 月三池 + 付费余额）。
  · 组合（combo）—— **虚拟平台**：没有账号，只把 `combo/<name>` 按权重
    分发给上面这些真实平台。因此不在界面里露出（`ui_visible=False`）。
"""
from __future__ import annotations

from . import registry
from .base import (ChatContext, PlatformAdapter, PlatformChat, PlatformError,
                   normalize_db_realm, realm_prefix_suffix)
from .registry import all_adapters, get, names, register, route_model
from .sse import openai_sse
from .workbuddy import adapter as workbuddy_adapter
from .trae import adapter as trae_adapter
from .qoder import adapter as qoder_adapter
from .loomy import adapter as loomy_adapter
from .dumate import adapter as dumate_adapter
from .minimax import adapter as minimax_adapter
from .discovery import adapter as discovery_adapter
from .kilo import adapter as kilo_adapter
from .cline import adapter as cline_adapter
from .doubao import adapter as doubao_adapter
from .lingxi import adapter as lingxi_adapter
from .raccoon import adapter as raccoon_adapter
from .codearts import adapter as codearts_adapter
from .autoclaw import adapter as autoclaw_adapter
from .accio import adapter as accio_adapter
from .runable import adapter as runable_adapter
from .bailu import adapter as bailu_adapter
from .mobook import adapter as mobook_adapter
from .tabbit import adapter as tabbit_adapter
from .astudio import adapter as astudio_adapter
from .meoo import adapter as meoo_adapter
from .coze import adapter as coze_adapter
from .deveco import adapter as deveco_adapter
from .modelscope import adapter as modelscope_adapter
from .lobsterai import adapter as lobsterai_adapter
from .quwork import adapter as quwork_adapter
from .officeace import adapter as officeace_adapter
from .dtmaas import adapter as dtmaas_adapter
from .ccode import adapter as ccode_adapter
from .combo import adapter as combo_adapter

# 注册内置平台。放在 import 之后而不是模块顶层逐个 register，是为了让
# 「有哪些平台」集中在一处可见。顺序 = 界面里的顺序（不可见的也按此排序）。
register(workbuddy_adapter)
register(trae_adapter)
register(qoder_adapter)
register(loomy_adapter)
register(dumate_adapter)
register(minimax_adapter)
register(discovery_adapter)
register(kilo_adapter)
register(cline_adapter)
register(doubao_adapter)
register(lingxi_adapter)
register(raccoon_adapter)
register(codearts_adapter)
register(autoclaw_adapter)
register(accio_adapter)
register(runable_adapter)
register(bailu_adapter)
register(mobook_adapter)
register(tabbit_adapter)
register(astudio_adapter)
register(meoo_adapter)
register(coze_adapter)
register(deveco_adapter)
register(modelscope_adapter)
register(lobsterai_adapter)
register(quwork_adapter)
register(officeace_adapter)
register(dtmaas_adapter)
register(ccode_adapter)
register(combo_adapter)

__all__ = [
    'ChatContext', 'PlatformAdapter', 'PlatformChat', 'PlatformError',
    'all_adapters', 'get', 'names', 'register', 'route_model', 'registry',
    'openai_sse', 'normalize_db_realm', 'realm_prefix_suffix',
]
