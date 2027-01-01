# 多平台接入（token farm）

本文说明把 `workbuddy-manager` 从「WorkBuddy 专用管理面板」扩展成
「多平台账号池 + 任务 + 反代网关」的架构、边界与落地路线。

第一个原生接入的平台是 **Trae**（国内版 / 国际版）。WorkBuddy 的既有链路
**完全不改**：仍然由随包的 `workbuddy2api`（Go）持有账号池，面板只做管理面与
前置反代。第三个平台是 **Qoder**（国内版 / 国际版），协议层以源码副本内置在
进程里（`platforms/qoder/_vendor/`），同样不需要额外部署。第四个平台是
**Loomy**（讯飞星火），原生实现、单区域（`loomy/` 前缀），账号服务与模型网关
都由进程内代码直接访问。随后又按同一契约原生实现了 **DuMate**（百度搭子，
单区域 `dumate/` 前缀，百度 Passport 扫码或网页 Cookie 凭证）与
**MiniMax Code**（双区域，`minimaxcn/` / `minimaxcom/` 前缀，OAuth 设备码 +
一次性 refresh token）。

最新一批是三个「OpenAI 兼容直连 + 账号池」平台，都不引入第三方运行时：

- **Discovery**（Intern TokenPlan / 书生·端砚，`discovery/` 前缀）：对话凭证
  是 API Key，没有 refresh；额度除了 `GET /v1/models` 探针，还能用网页登录态
  的 **控制台 Token**（`uaa-token`）查墨点余额、5h/7d 窗口与墨点包，并领取
  每月免费墨点。
- **Kilo**（`kilo/` 前缀）：官方设备授权码登录拿一年期 token，对话走
  `ai-gateway.kilo.ai/api/v1`（OpenRouter schema）。
- **Cline**（`cline/` 前缀）：WorkOS 设备授权码换一次性 refresh token；免费档
  只认流式，适配器强制走流式再聚合。

三者都是单区域（`realm_aware=False`），共用一套「权重 SWRR + LRU + 会话亲和」
选号策略。

再往后是 **豆包（Doubao）**（`doubao/` 前缀，详见 §14）：凭证是网页 Cookie
（抓包导入，没有扫码登录），对话端点固定返回 SSE，模型表是内置快照而不是
在线目录，上游不返回 usage（按字符 ÷ 1.7 估算）。

**商汤小浣熊（Raccoon）**（`raccoon/` 前缀，详见 §16）：JWT access + 一次性
refresh，模型目录在线拉取，对话是标准 OpenAI Chat Completions；签到没有独立
领取接口，靠读一次桌面端 `setting_info` 触发后核对积分账单。

最新接入的是 **华为云 CodeArts 码道（CodeArts Agent）**（`codearts/` 前缀，
详见 §17）：华为云 OAuth2 + PKCE 登录，凭证是约 1 小时的 STS 临时 AK/SK
（每个请求再做一次 AK/SK 签名），`refresh_token` 与 DPoP 私钥绑定且一次性轮换；
模型目录按账号分三路合并（agent-center / 内置模型 / 限时福利），签到走
`/v1/ops/delivery|claim|confirm` 三步。

**AutoClaw（智谱 / Z.ai）**（`autoclawcn/` / `autoclawcom/` 前缀，详见 §18）：
国内版与国际版是两套互相独立的账号体系——国内用 +86 手机号 + 短信验证码登录，
账号面与推理面分属两个域名；国际用 Google / z.ai 网页 OAuth，第一版只做
「打开授权页 + 粘回调」。账号是 access JWT + 一次性 refresh JWT，`810000`
只冷却「账号 + 模型」不冻整号。

**Accio（阿里国际站 AI 电商工作台）**（`acciocn/` / `acciocom/` 前缀，详见
§19）：两个区域只差登录页域名，网关与 token 通用，区域由服务端按账号下发，
所以登录前必须先选区域。登录是 OAuth 2.0 + PKCE（本机回环回调 + 粘回调），
对话是 Gemini 风格信封——`token` 放在请求体、工具参数分片到达需要跨帧合并。
它**没有签到端点**，积分只有每日 / 每月 / 推荐三个只读桶。

最新接入的是 **Runable**（`runable/` 前缀，详见 §20）：单区域平台，凭证是
runable.com 的**网页会话 token**（手工粘贴，没有 refresh、没有网页登录）。
对话是自定义 SSE，请求体只有一条**压平后的文本**（不是 `messages` 数组），
适配器内部翻译成 OpenAI chunk；只有三个免费 Claude 模型，上游没有额度查询
接口，usage 按字符 ÷ 1.7 估算。

再往后的六个平台都是「原生重写 + 共享骨架」：`server/platforms/keystore.py`
（账号文件存储）、`gateway.py`（选号 / 冷却 / 会话亲和）、`openai_gateway.py`
（OpenAI 兼容请求层）承担公共部分，每个平台的 `client.py` 只拼地址与请求头、
`adapter.py` 只声明差异。

- **白鹿 BAILU**（`bailu/` 前缀，详见 §21）：API Key（`sk-…`）走 `bailucode.com`
  OpenAI 兼容网关，门户 Cookie 查积分（`addonTokens ÷ 1000`）与每日签到；签到
  可能弹 Cap 人机验证，没有 ticket 时只尝试领取并如实报告，不伪造成功。
- **墨宝 MoBook**（`mobook/` 前缀，§22）：API Key 走墨宝模型网关；只有网页
  Cookie（`_tk` / `_uid` + 签名）时走网页智能体会话，同一份 Cookie 还查墨点与
  签到。
- **Tabbit**（`tabbit/` 前缀，§23）：`token` Cookie（RS256 JWT）走自定义三步
  SSE；积分只有周期用量百分比，签到场景固定 `desktop_pet`。
- **讯飞星辰 AStudio**（`astudio/` 前缀，§24）：模型凭据走 OpenAI Responses
  网关，网页 Cookie 查积分；签到以「每日登录赠送」流水为唯一判据。
- **秒悟 Meoo**（`meoo/` 前缀，§25）：个人 AK 管身份 / 积分，项目 AK 走 OpenAI
  兼容网关（可现场开通），网页 Cookie 管每日登录积分；网关单请求体 1 MiB 上限，
  客户端按字节预算裁剪。
- **Coze**（`coze/` 前缀，§26）：火山引擎 Coze Claw / TRAE轻量版，凭证是整段
  `.coze.cn` / `.trae.cn` 网页 Cookie（可手工粘贴，也可从本机客户端只读解密导入）；
  对话走 `select_model` → `message/chat` → 轮询 `message/list` 三步链路，积分走
  marketplace `credit/balance`（与 Trae 国内版同一账号 / 积分池互通），支持每日
  登录积分签到，流式由整段回复切成 chunk。
- **华为 DevEco Code**（`deveco/` 前缀，§27）：DevEco Studio 内置 AI 编码后端，
  凭证是 `accessToken`（Bearer）与 `jwtToken`（约 30 天，用于换发），也可从
  本机官方 CLI（`devecocli auth login`）只读导入；华为账号 OAuth 回环回调登录，
  对话是 OpenAI 兼容 SSE（GLM-5.3 思维链在 `content` 里，以 `</think>` 为界）；
  没有签到、没有积分 / 余额接口。
- **魔搭 ModelScope（魔搭社区）**（`modelscopecn/` / `modelscopeai/` 前缀，
  旧 `modelscope/` 与 `modelscopecom/` 兼容，§28）：国内站与国际站双区，凭据
  是 `ms-…` 访问令牌或网页 Cookie（Cookie 自动换出 / 新建令牌），两站不通用；
  对话 / 目录走 OpenAI 兼容推理网关，网页 Cookie 查魔粒余额与账单；按次注入
  `usage.credit`，签到以账单流水核对到账。
- **LobsterAI（网易有道龙虾）**（`lobsterai/` 前缀，§29）：单区域平台，凭据
  是 `accessToken`（JWT）+ `refreshToken`（一次性轮换）；对话是 OpenAI Chat
  Completions 形状但**只接受流式**，思考档位包进 `lobsterai_options` 并走
  default → high → none 阶梯，流首 / 流中额度与权限错误由客户端判错换号；
  OAuth 授权码 + 本机回环回调登录；签到走活动三步，积分读 `profile-summary`。
  **官方条款不允许第三方插件转接，账号可能受限**（见参考文档）。
- **QuWork（qurvis）**（`quwork/` 前缀，§30）：单区域平台，两段凭据用途分离：
  模型凭据 `llmToken`（`sk-…`）走 `llm.quwork.cn/v1` 的 OpenAI 兼容网关（对话 /
  模型目录），平台 `token`（约 2 小时）管积分 / 签到并可自动续期，两者不能互相
  替代；上游只实现流式，非流式由客户端聚合；登录只有手机号 + 短信验证码
  （登录即注册），也可从本机桌面端 / DSH 凭据只读导入。
- **华为云果办 OfficeAce（OfficeClaw · AgentArts）**（`officeace/` 前缀，§31）：
  单区域平台，**三个域不能混**（CLAW 管登录 / 权限、STS 换临时凭据、推理域管
  模型与订阅面）；模型网关是原生 OpenAI 兼容但鉴权是 `Basic
  base64(appKey:appSecret)`（不是 Bearer），凭据不过期；额度 / 签到挂在推理域
  的订阅面，每个请求做 `V11-HMAC-SHA256`（密钥要派生）并带 `X-Security-Token`；
  登录是华为云 OAuth2 PKCE + DPoP 的**云端 state 轮询**（不需要本机回调），
  `refresh_token` 一次性轮换且与 DPoP 私钥绑定，必须**先落盘再使用**；签到
  幂等（2xx 且 `bonus_skus` 空 = 今天已领）；本机导入只取桌面端 `models.json`
  的模型网关凭据（能对话，不能签到）。
- **蚂蚁数科 DTMaaS（Ant Digital MaaS）**（`dtmaas/` 前缀，§32）：单区域平台，
  两组凭据用途分离：API Key（`sk-…`，Bearer）走 OpenAI 兼容网关对话与模型
  目录；控制台会话 Cookie + `tenantId` 查 Credits 余额与套餐到期。只有 API Key
  也能对话（读不到积分）；控制台 Cookie 失效不把 API Key 判成登录失效。模型
  目录分页拉取并并行查公开目录，标「限时免费」、识别读图并过滤非对话模型；
  Ling 流式干净结束但没有 `[DONE]` 时补终止帧。**没有签到、没有网页登录**，
  支持粘贴整段 Cookie / API Key 导入。
- **CCode（ccode.si）**（`ccode/` 前缀，§33）：单区域平台，只有 API Key
  （`Authorization: Bearer`）一种凭据，在 `app.ccode.si/keys` 创建；对话走
  `api.ccode.si/v1` 的 OpenAI 兼容接口（需官方 CLI 的 `Bun/1.4.2` UA、
  `x-ccode-client` 请求头与 `messages[0]` 的 CCode 系统开头句），额度按美元
  分 5 小时 / 周 / 月三池并合并付费 Key 余额；**没有签到、网页登录或
  Cookie 流程**，免费档目录为空时退回内置 14 条快照（含 `-free` 孪生）。

---

## 1. 目标与非目标

### 目标

1. 一个进程、一套密钥体系、一张请求日志表，同时服务多个上游平台。
2. 每个平台提供两类能力：
   - **任务**：登录态保活 / 每日签到 / 额度查询；
   - **反代**：把平台的私有协议翻译成 OpenAI 兼容 API。
3. 新平台接入只需要新增一个 `PlatformAdapter` 实现，不改网关主流程。
4. WorkBuddy 的既有行为、接口、日志口径保持逐字不变（存量部署升级后无感）。

### 非目标

- 不做跨平台账号迁移（WorkBuddy 的 `auths/*.json` 不搬到 Trae 目录）。
- 不做统一计费（各平台额度单位不同，日志里分平台记录即可）。
- 不接管 `workbuddy2api` 的账号池：它仍是 WorkBuddy 的唯一事实来源。

---

## 2. 现状与目标架构

### 现状（仅 WorkBuddy）

```
client ──/v1/chat/completions──> token-farm (FastAPI)
                                    │ 鉴权/IP/限流/日志
                                    └──> workbuddy2api (Go, 127.0.0.1:7863)
                                            └── 腾讯账号池
```

### 目标（多平台）

```
client ──/v1/chat/completions──> token-farm
                                    │ 鉴权/IP/限流/日志  （共用，唯一入口）
                                    ├── model 无平台前缀 ──> workbuddy2api（旧行为）
                                    ├── model = "traecn/xxx" / "traecom/xxx" ─> TraeAdapter
                                    │                           ├── 账号池（本地文件）
                                    │                           ├── token 轮换刷新
                                    │                           └── llm_raw_chat（SSE）
                                    ├── model = "qodercn/xxx" / "qodercom/xxx" ─> QoderAdapter
                                    │                                           └── 内置网关（回环随机端口）
                                    │                                                 ├── 双区账号池
                                    │                                                 └── COSY 签名 / 设备授权 / 签到
                                    ├── model = "loomy/xxx" ─> LoomyAdapter
                                    │                           ├── 账号池（本地文件）
                                    │                           ├── 手机号密码登录 / 会话重登
                                    │                           └── OpenAI 兼容网关（SSE 原样透传）
                                    ├── model = "dumate/xxx" ─> DuMateAdapter
                                    │                           ├── 账号池（网页 Cookie）
                                    │                           └── 百度搭子网关（OpenAI 兼容 SSE）
                                    ├── model = "minimaxcn/xxx" / "minimaxcom/xxx" ─> MinimaxAdapter
                                    │                                           ├── 双区账号池（OAuth refresh token）
                                    │                                           ├── Anthropic Messages 端点（内部翻译）
                                    │                                           └── 签到 / 积分 / M Plan 窗口
                                    ├── model = "discovery/xxx" ─> DiscoveryAdapter
                                    │                           ├── 账号池（API Key）
                                    │                           └── /v1/models 额度探针（429 quota_exceeded → 402）
                                    ├── model = "kilo/xxx" ─> KiloAdapter
                                    │                           ├── 账号池（设备码换来的 token）
                                    │                           └── ai-gateway.kilo.ai（OpenAI 兼容 SSE）
                                    ├── model = "cline/xxx" ─> ClineAdapter
                                    │                           ├── 账号池（一次性 refresh token）
                                    │                           └── api.cline.bot（免费档强制流式 + 聚合）
                                    └── model = "doubao/xxx" ─> DoubaoAdapter
                                                                ├── 账号池（网页 Cookie）
                                                                └── www.doubao.com（固定 SSE + 签到 / 额度）
```

平台路由**只由模型名决定**，不由密钥决定。原因：一把密钥可能既想调
WorkBuddy 又想调 Trae；按密钥绑平台会让用户为每个平台各建一把密钥，而额度、
IP 白名单、日志口径又得重复配置一遍。

---

## 3. 目录结构

```
server/platforms/
  __init__.py            # 对外只暴露 registry + openai_sse
  base.py                # PlatformAdapter 契约 / ChatContext / PlatformError / PlatformChat
  registry.py            # 注册表 + 模型前缀解析（跳过 routable=False）
  sse.py                 # OpenAI chunk → SSE 帧（含错误帧 / 收尾记账回调）
  workbuddy/
    adapter.py           # WorkBuddy 组合成员（ui_visible / routable 均为 False）
  combo/
    adapter.py           # 模型组合（虚拟平台，ui_visible=False）
  trae/
    __init__.py
    constants.py         # 双区主机、路径、App-Id、UA
    fingerprint.py       # 由 uid 稳定派生设备指纹
    catalog.py           # 模型目录三层合并（导入 > 客户端快照 > 内置）
    model_catalog.json   # 目录内置默认值（脚本可刷新）
    rates.py             # 积分倍率三层合并
    model_rates.json     # 倍率内置默认值（脚本可刷新）
    store.py             # 账号文件（原子写 + 文件锁）
    client.py            # 上游协议层（httpx 异步）
    chat.py              # SSE → OpenAI chunk / chat.completion
    icube.py             # 客户端凭据 blob 的 AES 编解码
    desktop.py           # 从本机客户端导入、并把新凭据回写客户端
    adapter.py           # 实现 PlatformAdapter：账号/签到/额度/模型/对话
  qoder/
    __init__.py
    adapter.py           # 实现 PlatformAdapter：账号/签到/额度/模型/对话
    client.py            # 内置网关的 HTTP 客户端（回环端口）
    mapping.py           # 网关字段 → 平台账号 / 模型 / 积分 / 签到
    embedded.py          # 在回环随机端口拉起内置网关（懒加载）
    _vendor/             # qoder2api-hub 的源码副本（相对导入，见其 README）
    tools/vendor_qoder.py # 重新 vendor / 校验导入改写
  loomy/
    __init__.py
    constants.py         # 网关 / 账号服务地址、签名 AK、模型别名与兜底目录
    crypto.py            # 登录用 RSA/PKCS#1 v1.5 加密（纯标准库）
    signer.py            # 账号服务 HMAC-SHA1 签名
    store.py             # 账号文件（原子写 + 文件锁 + 脱敏）
    client.py            # 上游协议层（登录 / 模型 / 积分 / 签到 / 对话）
    wechat.py            # 微信开放平台「网站应用」扫码（取码 / 长轮询 / 换 session）
    login.py             # 扫码登录会话状态机（服务端取码 + 粘回调兜底）
    desktop.py           # 从本机客户端读已登录会话（只读，不写回）
    adapter.py           # 实现 PlatformAdapter：账号/签到/积分/模型/对话
  dumate/
    __init__.py
    catalog.json         # 内置模型目录快照（在线 / 桌面端拿不到时兜底）
    constants.py         # 站点 / 网关 / 业务路径 / 输出上限
    store.py             # 账号文件（原子写 + 文件锁 + 脱敏）
    client.py            # 网页接口换 token / 对话 / 签到 / 积分
    login.py             # 网页登录：百度 Passport 扫码（取码 / 长轮询 / BDUSS 兑换）
    catalog.py           # 目录三层降级：桌面端配置 → 进程缓存 → 快照
    adapter.py           # 实现 PlatformAdapter：账号/签到/积分/模型/对话
  minimax/
    __init__.py
    constants.py         # 双区站点 / OAuth / 签名常量 / 模型快照与上限
    store.py             # 账号文件（原子写 + 文件锁 + 脱敏）
    catalog.py           # 在线模型配置解析（`providers[minimax]`）
    translate.py         # OpenAI Chat ↔ Anthropic Messages 请求 / 响应 / SSE
    client.py            # OAuth 设备码 / 签名账号接口 / 对话端点
    login.py             # 设备码登录后台线程（PKCE + 轮询）
    adapter.py           # 实现 PlatformAdapter：双区选号 / 轮换 / 签到 / 积分 / 对话
  discovery/
    __init__.py
    constants.py         # 网关地址、默认模型 `auto`、额度探针错误码
    store.py             # API Key 账号文件（原子写 + 文件锁 + 脱敏）
    catalog.py           # 在线目录解析 / 公开目录补元信息 + 内置 9 条兜底
    client.py            # `/v1/models` 额度探针 / 公开目录 / 对话
    adapter.py           # 实现 PlatformAdapter：选号 / 冷却 / 探活 / 对话
  kilo/
    __init__.py
    constants.py         # 账号侧 / 模型侧两套域名、伪装头、一年期 token
    store.py             # token 账号文件（原子写 + 文件锁 + 脱敏）
    catalog.py           # OpenRouter schema 目录归一 + 自动路由兜底
    client.py            # 设备码（同步 / 异步）/ 资料 / 余额（美元）/ 对话
    login.py             # 设备授权码登录后台线程（用 `code` 轮询）
    adapter.py           # 实现 PlatformAdapter：选号 / 余额 / 探活 / 对话
  cline/
    __init__.py
    constants.py         # 上游 / WorkOS 设备码、伪装头、强制流式前缀
    store.py             # refresh token 账号文件（原子写 + 文件锁 + 脱敏）
    catalog.py           # 免费档 + 全量目录合并（免费排前面）
    client.py            # WorkOS 设备码 / register / token 轮换 / SSE 聚合
    login.py             # WorkOS 设备码登录后台线程
    adapter.py           # 实现 PlatformAdapter：选号 / 轮换 / 强制流式 / 对话
  doubao/
    __init__.py
    constants.py         # 上游地址 / 查询参数 / 客户端版本 / 模型表与别名
    store.py             # Cookie 账号文件（原子写 + 文件锁 + 脱敏 + 设备指纹）
    chat.py              # 请求体构造 + SSE → OpenAI chunk / chat.completion
    catalog.py           # 内置目录归一（豆包无在线目录接口）
    client.py            # 对话 / 签到 / 额度（Cookie 鉴权 + 设备查询参数）
    adapter.py           # 实现 PlatformAdapter：选号 / 冷却 / 探活 / 签到 / 对话
  lingxi/
    __init__.py
    constants.py         # 双基址 / 客户端指纹 / 内置模型快照与别名
    store.py             # Cookie 账号文件（原子写 + 文件锁 + 脱敏 + 设备号）
    catalog.py           # `/sessions/plans` 解析 + 内置快照兜底
    chat.py              # 请求体归一 + SSE → OpenAI chunk / chat.completion
    client.py            # 三步握手 / run 缓存 / 余额 / 任务 / 探活
    adapter.py           # 实现 PlatformAdapter：选号 / 冷却 / 签到 / 余额 / 对话
  raccoon/
    __init__.py
    constants.py         # 站点 / 路径 / 请求头 / 令牌寿命 / 内置模型快照
    store.py             # JWT 账号文件（原子写 + 文件锁 + 脱敏 + 设备号）
    catalog.py           # 在线目录归一 + 内置快照兜底
    client.py            # 刷新 / 目录 / 对话 / 积分 / 账单 / 每日发放触发
    desktop.py           # 从本机 `.box-agent/config/auth.json` 读登录态（只读）
    adapter.py           # 实现 PlatformAdapter：选号 / 轮换 / 签到 / 积分 / 对话
  codearts/
    __init__.py
    constants.py         # 各主机 / 端点 / 模型种子与别名 / 错误码分类
    signer.py            # 华为云 SDK-HMAC-SHA256 的 AK/SK 请求签名
    dpop.py              # ES256 DPoP 证明 + P-256 密钥归一 + PKCE（纯标准库）
    store.py             # 账号文件（STS 凭据 + refresh + DPoP 私钥，原子写）
    client.py            # 换 / 刷令牌 / 目录三路 / SSE 重拼 / 签到
    catalog.py           # 按账号缓存 + 来源退避 + 福利标记
    login.py             # OAuth2 PKCE 回环回调 + ticket 轮询 + 粘贴回调兜底
    adapter.py           # 实现 PlatformAdapter：选号 / 轮换 / 签到 / 积分 / 对话
  autoclaw/
    __init__.py
    constants.py         # 双区基址与回退 / 版本矩阵 / 路径 / 业务码
    protocol.py          # 区域归一 / URL / X-Auth-Sign / 鉴权头 / JWT / 错误分级
    catalog.py           # 模型目录归一（不内置离线快照）
    store.py             # JWT 账号文件（原子写 + 文件锁 + 脱敏 + 持久化设备号）
    client.py            # 短信登录 / OAuth / 刷新 / 目录 / 对话 / 钱包 / 任务
    login.py             # 国内短信会话机 + 国际 OAuth「粘回调」
    adapter.py           # 实现 PlatformAdapter：双区选号 / 轮换 / 签到 / 积分 / 对话
  server/services/wbforward.py  # WorkBuddy 反代传输层（网关直连与组合成员共用）
```

新增平台的模板：

```python
# server/platforms/foo/adapter.py
class FooAdapter(PlatformAdapter):
    name = 'foo'
    label = 'Foo'
    model_prefix = 'foo/'
    supports_checkin = False
    ...
registry.register(FooAdapter())
```

---

## 4. 适配器契约

`server/platforms/base.py`：

| 成员 | 说明 |
| --- | --- |
| `name` | 路由前缀（`trae`），全局唯一 |
| `label` | 界面上显示的名字 |
| `model_prefix` | `f'{name}/'`，旧式兼容前缀 |
| `model_prefix_for(realm)` | 区域化前缀：国内版 `traecn/`、国际版 `traecom/`；`realm=None` 退回旧前缀 |
| `public_model_id(model, realm)` | 裸模型名 → 对外模型 ID（按区域加前缀） |
| `realm_of_prefix(head)` | `traecn` → `cn`、`traecom` → `global`（仅 `realm_aware` 平台） |
| `supports_checkin` | 该平台是否有「每日签到」 |
| `supports_web_login` | 能否在网页里直接发起登录（需要平台实现 `login_start` / `login_poll`） |
| `supports_tasks()` | **可选**：是否有平台任务面板（签到之外的邀请码 / 兑换码等，见 §4.1） |
| `supports_cookie_import` / `supports_key_import` | 手工导入是否接受整段网页 Cookie / 单段裸凭据 |
| `import_fields` | **可选**：手工导入弹窗按「一段凭据一个输入框」展示的字段顺序（`key` / `cookie` / `project_ak`）；为空仍用 JSON 文本域 |
| `homepage` / `homepage_intl` | **可选**：平台官网 / 登录页。导入弹窗据此显示「打开官网」按钮；分版本平台按当前版本选国际版地址 |
| `list_accounts()` | 不含明文凭据的账号列表 |
| `export_accounts()` | **可选**：导出含明文凭据的账号行，只由管理员导出接口调用（默认不支持） |
| `import_account(payload)` | 导入 / 更新一个账号 |
| `delete_account(id)` | 删除 |
| `refresh_account(id, force)` | 刷新令牌（轮换式必须原子落盘） |
| `checkin(id)` | 执行签到，返回结构化结果 |
| `usage(id)` | 额度 / 用量快照 |
| `list_models()` | 该平台可调模型（`id` 为区域化前缀 + 裸名，`model_name` 为裸名） |
| `chat(model, body, ctx)` | 返回 `PlatformChat`；`ctx` 是请求上下文（`key` / `ip` / `ua` / `upstream_path` / `realm`），不需要的平台忽略 |
| `upstream_model(model)` | **可选**：成员名 → 上游线上名（Loomy 的别名映射、Qoder 剥 `global:` 前缀）。默认原样 |
| `chat_body(model, body)` | 复制请求体并写入线上名。**适配器不要自己写 `body['model']`**：漏改会让组合把 `combo/fast` 原样发给上游，而报错完全指不到这里 |
| `ui_visible` / `combo_member` / `routable` | 是否出现在平台下拉 / 组合成员候选 / `<平台>[cn|com]/<模型>` 前缀解析（见 §12.1） |
| `pool_weight` | 账号权重是否只在上游**池内**生效（WorkBuddy 为 `True`，界面标注「池级权重」） |
| `record_name(bare_model)` | 记账用的 `mapped_model`：默认 `<平台>/<模型>`；WorkBuddy 为裸名 |
| `import_from_desktop()` | **可选**：从本机客户端一键导入（没有该方法的平台，管理端会回 400） |
| `set_account_options(id, weight)` / `set_account_disabled` / `set_account_checkin_only` | **可选**：账号级调度参数（权重 / 停用 / 仅签到）。基类默认抛 400，`/api/platforms` 的 `supports_*` 据此决定是否露出入口 |
| `set_account_proxy(id, proxy)` | **可选**：账号级出口线路（空串 = 跟随号池，`__direct__` = 直连）。原生选号的平台都实现了；Qoder 的选号在内置网关里，不提供 |
| `set_account_cooling` / `clear_account_cooling` | **可选**：强制冷却（定时 / 永久）与解除 |
| `login_start/poll/cancel` | **可选**：网页登录（`login_start` / `login_poll` / `login_cancel` / `login_submit_callback`，见下节） |

`PlatformChat` 有三种形态：

- **非流式**：直接给 `payload`（已经是 OpenAI 形状的 `chat.completion`）；
- **流式（chunk）**：给 `stream`，异步产出 OpenAI `chat.completion.chunk` 字典，
  由 `platforms/sse.py` 拼成 SSE 字节流（网关不拼帧——`routers/gateway.py`
  里「只透传上游 chunk」的架构约束由 `test_gateway_passthrough` 逐行守着）；
- **流式（原始字节）**：给 `raw_stream`，已经是**拼好的 SSE 字节**，网关原样透传。
  WorkBuddy 用这一形态：解析成 dict 再拼回去会改变字节、丢掉未知帧。

这样协议差异（Trae 永远返回 SSE、WorkBuddy 返回标准 SSE）被关在适配器内，
网关只认 OpenAI 形状。

管理端端点：

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/api/platforms` | 平台清单与能力（含账号数） |
| GET | `/api/platforms/{name}/accounts` | 脱敏账号列表 |
| GET | `/api/platforms/{name}/accounts/export` | 导出账号（**含明文凭据**；仅会话管理员，写审计） |
| POST | `/api/platforms/{name}/accounts/import` | 手工导入（单条或 `{accounts:[...]}`） |
| POST | `/api/platforms/{name}/accounts/import-desktop` | 从本机客户端导入 |
| POST | `/api/platforms/{name}/accounts/{id}/refresh` | 刷新令牌 |
| DELETE | `/api/platforms/{name}/accounts/{id}` | 删除 |
| GET | `/api/platforms/{name}/accounts/{id}/usage` | 额度快照 |
| POST | `/api/platforms/{name}/accounts/{id}/checkin` | 单个签到 |
| POST | `/api/platforms/{name}/checkin-all` | 批量签到（并发与账号间隔按平台设置，默认并发 1、间隔 8–25 秒，Trae 为 25–30 秒；单条失败不中断；跳过已冻结账号） |
| GET | `/api/platforms/{name}/settings` | 平台设置：单账号在途上限（总吞吐按可用账号数折算）+ 批量签到节奏 + 请求超时 / 换号次数 / 平台专属开关（会话亲和、桌面端回写）+ 积分倍率（本平台原生积分 → 面板统一积分，默认 1），以及设置页顶部的本地「平台概况」（账号池状态 + 已登记积分，不发上游请求） |
| PUT | `/api/platforms/{name}/settings` | 改上述设置（可只提交要改的字段；不支持的字段会 400） |
| PATCH | `/api/platforms/{name}/accounts/{id}` | 账号调度参数（`weight` / `disabled` / `checkin_only` / `proxy`） |
| POST | `/api/platforms/{name}/accounts/{id}/cooling` | 强制冷却（定时 / 永久） |
| DELETE | `/api/platforms/{name}/accounts/{id}/cooling` | 立即解除冷却 |
| POST | `/api/platforms/{name}/login/start` | 发起网页登录，返回授权 URL |
| POST | `/api/platforms/{name}/login/{login_id}/callback` | 提交浏览器回调 URL（远程部署兜底） |
| GET | `/api/platforms/{name}/login/poll?login_id=…` | 轮询登录状态 |
| DELETE | `/api/platforms/{name}/login/{login_id}` | 取消登录（释放本机回调端口） |
| GET | `/api/platforms/{name}/models` | 模型目录（`?refresh=true` 拉线上） |

权限分四档（与账号页同口径，不是一律「已登录」）：

- **读**（平台清单 / 账号列表 / 额度 / 模型目录）→ `current_user`，只读令牌也能看；
- **添加账号**（手工导入 / 一键导入 / 网页登录 / 登录轮询与取消）→
  `require_session_account_adder`：管理员或 `operator`（只读 + 添加账号）都能用，
  但 operator 只能**新增**（重复 uid 会被拒绝），仍拒绝 API Token；
- **操作**（刷新令牌 / 签到 / 批量签到）→ `require_admin`；
- **删除账号 / 导出账号** → `require_session_admin`，与 `/api/accounts/upload` 同级：
  把外部平台凭据写进池子、从池子里删掉、或打包带走这件事只对真人开放。
  导出会写一条 `export_platform_accounts` 审计。

这些写端点已登记进 `test_api_tokens` 的 `SESSION_ONLY` 清单；`realm` /
`force` 两个 query 参数已登记进 `test_request_binding` 的
`ALLOWED_QUERY_POSTS` —— 两处都是仓库既有的「权限 / 参数形态必须显式声明」
闸门，新增接口不登记就会红。

### 账号调度：权重、冷却与临时冻结

平台账号页与 WorkBuddy 账号页保持同一套用户语义，避免同一个词在两处含义不同：

- **权重**（`weight`，0.1–100，0 = 默认 1.0）：同一平台内多个账号之间的分摊比例。
  选号用平滑加权轮询，高权重不会把低权重账号饿死。存在平台账号文件里，不需要
  重启上游，下一次选号立即生效。
- **强制冷却**（`coolingUntil` + `coolingReason`）：只暂停**选号**，到期自动恢复，
  也可随时手动解除；令牌刷新、积分查询、批量签到照常可用。永久冷却的截止时刻是
  2099-12-31，与 WorkBuddy 的口径一致。
- **仅签到**（`checkinOnly`）：退出推理选号（对话不再消耗它的积分），但签到、
  批量签到与平台任务照常执行；随时可以关掉并恢复选号。它解决的是「这个号只用来
  攒签到 / 做任务」，而不是「先别用了」——所以不要用 `disabled` 代替它。
- **临时冻结**（`disabled` + `disabledReason`）：退出选号**与批量任务**（批量签到
  会跳过它），凭据仍保留，随时可以恢复。它解决的是「这个号先别用了」而不是
  「这个号坏了」——所以界面把它归进「已停用」，而不是「需处理」。它与「仅签到」
  互斥：设冻结会清掉 `checkinOnly`，设仅签到也会清掉冻结。
- **出口线路**（`proxy`）：账号级绑定，取值与 WorkBuddy 账号一致——空 = 跟随
  号池（按「设置 → 代理」的池策略分配），`__direct__` = 强制直连，其余为线路名
  （必须存在且启用，否则保存会被拒绝）。国际站账号（MiniMax 国际版、Trae 国际版）
  常需要境外出口；改完下一次上游请求即生效。Qoder 的选号在网关进程里，不提供这个
  入口。
- **会话粘性（提示词缓存亲和）**：上游 prompt cache 按账号隔离，同一段对话每轮
  换号会让前缀缓存作废。第一个请求按权重选出账号后，按会话键（`prompt_cache_key`
  → 会话 id → 首条 user 消息哈希，见 `services/session_affinity.py`）钉住
  默认 30 分钟；命中绑定**不推进** SWRR，新会话仍按权重分摊。账号被冻结 / 冷却或
  凭据失败换号成功时改绑。绑定是进程内状态（上限 4096，按到期时间淘汰）。
  开关与时长在「设置 → 上游配置」随平台切换后可见（Trae 专属）。
- **请求预算**：`request_timeout`（单次读超时）与 `idle_timeout`（流式响应多久
  没新数据就中止）同样按平台保存；Trae 另有 `max_accounts_try`（单次对话最多
  试几个账号）与 `desktop_sync`（刷新令牌后是否写回本机客户端）。这些值默认
  沿用适配器原来的常量，保存后下一次请求立即生效，不需要重启。
- **缓存与冷却**（Trae）：模型目录缓存 `catalog_ttl`（默认 6 小时）、目录失败
  冷却 `catalog_retry_ttl`（默认 10 分钟）、隐式拉取超时 `catalog_timeout`
  （默认 10 秒）、刷新退避的起点 / 封顶 `catalog_backoff_base` /
  `catalog_backoff_max`（默认 30 秒 / 30 分钟）、积分缓存 `credits_ttl`
  （默认 60 秒）与积分查询超时 `credits_timeout`（默认 20 秒）。
  `cooldown_429` / `cooldown_5xx` 是 429 / 5xx 时冻结账号的秒数，**默认 0**：
  维持改动前的「直接上抛、不冻结也不换号」，只有大于 0 才启用强制冷却；
  `4023 model is unknown` 是模型走错通道，永不冻结账号。
- **输出与计量**（Trae）：`solo_max_tokens` 是 SOLO 通道客户端没传
  `max_tokens` 时的默认预算（思考与正文共享）；`credit_meter` 选实扣积分口径
  （不计量 / 累计差值 / 会话明细）。这两项的默认值仍实时跟随
  `TF_TRAE_SOLO_MAX_TOKENS` 与 `TF_TRAE_CREDIT_METER`——**环境变量照常生效**，
  只有面板显式保存过才以库里的值为准。灵犀也有同名的 `credit_meter`，但默认
  跟随 `TF_LINGXI_CREDIT_METER`，语义与「打开即真实扣费」见 §15.6。
- **Trae 协议开关**：原先只能用 `TF_TRAE_*` 环境变量改的十个兼容开关（原生
  工具透传、正文 / 标签调用还原、工具协议提示、退化调用判错、尾部规则、思考
  强度透传、思考内容兜底、空产出判错、严格结束判据）现在也在同一张表单里，
  同样「未保存跟随环境变量、保存后以面板为准」，改完立即生效。
- **协议兼容开关**（Qoder）：内置网关的工具残片收尾 / Anthropic 思考块 /
  结构化工具历史 / 图片预处理 / 本地 Web 工具在同一张表单的「协议兼容」里，
  默认「网关默认」= 与改动前完全一致。网关每次请求现读，保存即生效，不用重启
  内置网关；本地 Web 工具是唯一由模型驱动出网的能力，默认关闭。这个开关只切
  **总开关**——联网工具还支持「官方搜索接口」与「外部搜索 API」两种后端，切换
  后端要改 `accounts/settings.json`（见 [`docs/qoder.md`](qoder.md) 的
  「协议兼容开关」）。
- **Loomy 的设置集**：与 Trae 同构的选号 / 缓存 / 冷却参数（`max_accounts_try`、
  `min_credits`、`session_affinity`、`catalog_*`、`credits_*`、`cooldown_*`）。
  其中 `min_credits`（保底积分，默认 5000）只属于 Loomy：余额低于阈值的账号只
  作最后候选。它支持「从本机导入」，但客户端文件是**只读**的（没有会话回写），
  也没有协议兼容开关，因此不含 `desktop_sync` / `solo_max_tokens` /
  `credit_meter`。详见 [`docs/loomy.md`](loomy.md)。
- **DuMate / MiniMax Code 的设置集**：直接复用 Loomy 那一组选号 / 缓存 / 冷却
  参数（见 `server/platforms/settings.py` 的 `_DUMATE`、`_MINIMAX`）。两边都支持
  网页登录：MiniMax Code 走 OAuth 设备码，DuMate 走百度 Passport 扫码（见下节）。
  DuMate 另有 `usage_ledger` / `usage_sync_days`（对话扣费入账）与
  `auto_draw` / `auto_draw_hour`（每日自动抽奖，默认开、10 点），以及
  `request_interval`（单账号对话请求最小间隔，默认 500ms；上游的
  `user_rate_limit_exceeded` 按用户维度记滑动窗口，连发请求最容易踩）。
  DuMate 的凭证仍是网页 Cookie，手工导入后**不联网**校验，首次刷新或对话时才
  向上游换 token。
- **Discovery / Kilo / Cline 的设置集**：同一组选号 / 缓存 / 冷却参数，集中在
  `server/platforms/settings.py` 的 `_NATIVE_POOL`（= `_LOOMY` 去掉 `min_credits`）。
  三者都没有 `min_credits`（余额口径不是积分）、没有 `desktop_sync`（不读本机
  客户端）、没有协议兼容开关。Kilo 与 Cline 保留 `catalog_timeout`（在线目录），
  Discovery 也一样——它的目录拉取同时是额度探针，超时同样要能中断。

三种状态都只写平台自己的账号文件（`data/platforms/<平台>/accounts/*.json`），
不会改动 WorkBuddy 的 `auths/`，也不会删除凭据。

### 网页登录（Trae）

「多平台 → Trae → 网页登录」会在本机开一个临时回调服务，用户在弹出的授权页
完成登录后，后端用回调里的凭据兑换令牌、拉一次用户资料并落盘，整个过程不需要
手工粘贴凭据。国内版与国际版的授权回调**形状不同**，后端按区分别处理。

链路（逆向自 Trae CN 3.4.11 / Trae 国际版 3.6.4）：

1. `login_start` 生成 `machine_id` / `device_id`、`login_trace_id`，起
   `http.server` 监听 `127.0.0.1:0`，返回授权 URL。国内版用机器维度指纹；
   国际版优先复用本机客户端身份（`telemetry.machineId` +
   `iCubeAuthInfo://icube-dc:<holderId>`），没有客户端时由面板自己生成一套
   稳定的设备身份（P-256 密钥对 + 19 位设备号 + 64 位机器号）并保存在
   `data/platforms/trae/device.json`，登录与后续刷新都用它；
2. 授权页完成后回调 `http://127.0.0.1:<port>/authorize`：
   - 国内版带 `refreshToken` / `loginTraceID` / `userRegion` / `refreshExpireAt`；
   - 国际版带 `authCodeInfo`（URL 编码的 JSON，内含一次性 `AuthCode`）与
     `loginTraceID`；
3. 后端校验 `loginTraceID`，按区兑换：
   - 国内版：`ExchangeToken`（轮换 refreshToken）；
   - 国际版：用会话内存里的 PKCE `code_verifier` 调
     `exchange_token_by_auth_code`（请求体 `AuthCode` + `CodeVerifier` +
     `DeviceInfo` + `IDEVersion`，**不带** `DeviceProof`）；
   然后统一 `GetUserInfo`（`x-cloudide-token`）→ `adapter.import_account` 落盘；
4. 前端每 2 秒轮询 `/login/poll`，`success` 后刷新账号列表。

**PKCE 按区分叉**：国际版客户端**始终**带 PKCE（`code_challenge_method=S256`），
网页登录照做；`verifier` 是 48 字节随机数的 base64url，只存在于内存会话里。
国内版仍不带 PKCE，授权页直接回 `refreshToken`，复用已有的刷新链路。早先
「国际版也可以主动省略 PKCE」的结论已作废——省略后走的是 refreshToken 分支，
兑换形状与真实客户端不一致。

**登录设备贯穿到数据面**：登录时上报并随账号落盘的 `deviceId` / `machineId`，
之后所有 IDE 数据面请求的 `X-Device-Id` / `X-Machine-Id` 都继续用这两个值，
而不是按 uid 重新派生——浏览器令牌绑定的是授权时那台设备，换成另一套设备画像
会被上游按异常处理。只有没有登录设备记录的账号（手工粘贴 / 旧版导入）才回退到
按 uid 派生。

**本机回调监听器**：只绑定 `127.0.0.1`、只处理 `GET /authorize`，并校验
`Host` / `Origin` 必须来自同一回环端口（挡 DNS rebinding 与跨站请求）；回包带
`Cache-Control: no-store` 与 `Referrer-Policy: no-referrer`，也不把查询串写进
访问日志。同时最多 16 个挂起会话，超过后新请求直接拒绝，避免反复点「开始授权」
把本机端口耗尽。

**同机约束与远程兜底**：授权页强校验 `auth_callback_url` 必须是
`http://127.0.0.1:<port>/authorize`，所以后端只能在本机回环地址上等回调。
面板与浏览器同机时链路是全自动的；远程部署时用户浏览器里的 `127.0.0.1`
指向用户自己的电脑，后端收不到回调——此时让用户把授权页失败后地址栏里
的**完整链接**粘贴到登录弹窗（`POST .../login/{login_id}/callback`）。
后端按同一套规则校验 `loginTraceID`、解析 `refreshToken` 或 `authCodeInfo`
并完成兑换，不需要域名、IP 白名单或 SSH 隧道。

**国际版已开放（2026-11-01 实测）**：

- 授权页：`https://www.trae.ai/authorization`，`client_id` 仍为
  `ono9krqynydwx5`，请求带上真实客户端的 `x_app_version=3.6.4` /
  `plugin_version=2.3.93439`，并带 `code_challenge` / `S256`；
- 授权码兑换：`POST https://grow-normal.trae.ai/trae/api/v3/oauth/ExchangeToken`，
  请求体 `ClientID` / `AuthCode` / `CodeVerifier` / `DeviceInfo` / `IDEVersion`，
  请求头 `x-cloudide-token: ""`。`DeviceInfo` 要带设备公钥、`DeviceID`
  （私钥 holderId）与 `MachineID`（`telemetry.machineId`）；
- 令牌刷新：同一路径，`ClientSecret=""`，带 `DeviceInfo` + `DeviceProof` +
  `IDEVersion`；签名原文是**秒级**时间戳、六段用 `\n` 连接（见 §11）；
- 用户资料：`GetUserInfo` 必须走 `grow-normal.trae.ai`；同账号在
  `grow-normal.traeapi.us` 会回 `20315 User Not Found`；
- 设备身份：本机有 Trae 国际版客户端时优先复用它；没有时面板自动生成
  一套稳定身份（不再要求先安装客户端），并把私钥 / 公钥 / 设备号 / 机器号
  随账号落盘，后续刷新由面板自己签 `DeviceProof`。私钥只存在 `data/` 与
  账号文件里，不进日志、不回传前端。

### 网页登录（Loomy，微信扫码 / 手机验证码）

Loomy 的网页授权主链路是微信开放平台「网站应用」扫码
（`open.weixin.qq.com/connect/qrconnect`）；另有短信验证码登录（客户端内部
接口，不跳外部页面）。回调域被微信白名单锁死在 `loomy.xunfei.cn`，**不能**
改成本机回环，所以这里扩展了契约：

- `login_start` 接受 `mode`（`qr` / `sms`）并额外返回 `qr`（二维码图片地址，
  可空）。前端看到 `qr` 就在弹窗里内嵌二维码，**不**自动打开浏览器；
- 取码是异步的：`login_start` 立刻返回 `pending` + `message="正在获取二维码…"`，
  后台线程拉授权页、从 HTML 里抠 `uuid`，之后 `login_poll` 带出 `qr`；
- 后台线程继续长轮询 `l/qrconnect`，`wx_errcode=405` 时拿 `wx_code` →
  `bind/auth` → `bind/skip` 换 session → `adapter.import_account` 落盘
  （`source=web`，没有密码）；
- `bind=0`（微信未绑手机号）不算失败：`login_poll` 返回 `status=needs_bind`，
  前端就地收手机号，`login_send_code` / `login_submit_code` 走
  `bind/sendMsg` + `bind/checkCode` 完成绑定 + 登录（`rcode` 只留在服务端）；
- `mode=sms` 时不能扫码：`login_send_code` 走 `/login/phone/sendMsgCode`、
  `login_submit_code` 走 `/login/phone/checkCode`；同一会话发码冷却 60 秒、
  最多 5 次，连错 5 次作废；
- 服务端连不上微信时退化为「打开授权页 + 粘回调」：
  `login_submit_callback` 解析 `https://loomy.xunfei.cn/oauth/wechat/callback?code=…`，
  并用 `state == login_id` 校验是不是本次会话的链接；
- 登录会话只在内存里：二维码 4 分钟、验证码阶段 15 分钟有效；`login_id`
  直接复用微信的 `state`。

### 网页登录（MiniMax Code，OAuth 设备码）

MiniMax Code 用标准 OAuth 设备码 + PKCE，没有二维码，也没有回调地址：

- `login_start(realm)` 先同步向 `account.minimax.cn` / `account.minimax.io`
  申请设备码，**拿到授权页地址再返回**，前端可以立刻 `window.open(url)`；
- 后台线程按 `interval` 轮询 `/oauth2/token`
  （`grant_type=urn:ietf:params:oauth:grant-type:device_code`），
  `authorization_pending` 继续等、`slow_down` 拉长间隔、`denied` / `expired`
  结束会话；
- 成功后用 access token 读一次账号信息，设备码登录结果按 `realUserID` 派生
  `uid` 落盘（同一用户重新登录是覆盖，不会多出一条账号）；
- refresh token 是一次性的：`adapter` 每次刷新都先落盘新的 refresh token，
  再拿去发请求；旧 token 再用会被上游判成 `invalid_grant`。

### 网页登录（DuMate，百度 Passport 扫码）

DuMate 的网页登录本质就是百度账号登录：官方登录页
（`login.bce.baidu.com`）走 Passport 的二维码协议。这里不引入 playwright，
也不要求面板和浏览器同机，服务端自己完成「取码 → 长轮询 → 兑换 → 落域」：

- `login_start` 立刻返回 `pending`，后台线程去
  `passport.baidu.com/v2/api/getqrcode` 取 `sign` + `imgurl`，再把图片取回来
  **内联成 data URL** 交给 `login_poll`：面板是静态导出且 CSP 只允许
  `self` / `data:` / `blob:` 的图片，直接给 passport 外链会被浏览器拦掉；
  面板内嵌显示（`url` 为空，不自动开浏览器）；
- `channel/unicast` 是 30 秒长轮询：`errno=1` 表示还没扫码；`errno=0` 且
  `channel_v.status=0` 时 `channel_v.v` 是一次性 bduss，`status=1` 是
  「已扫码待确认」，继续等；
- 拿到一次性 bduss 后调 `v3/login/main/qrbdusslogin` 换正式 `BDUSS` /
  `STOKEN`。响应是单/双引号混用的 JSON（也可能是 JSONP 或只靠
  `Set-Cookie`），实现里逐字段抠，不整体 `json.loads`；
- 带着 BDUSS 访问 `login.bce.baidu.com` → `/postlogin/passport/wap`，再落到
  `console.bce.baidu.com` 与 `dumate.baidu.com/app`，让服务端种下
  `bce-long-term-sessionid`。**这一步不能省**：`/api/dumate/*` 依赖 console
  会话，只有 Passport 的 BDUSS 会一直回 `10001`；
- 最后用组装好的整段 Cookie 调一次 `/api/dumate/app/token/get` 探活：
  401/403 判登录失败，错误信息会提示改用「粘贴 Cookie」；网络 5xx 只把账号
  标成「待验证」，凭证照常落盘；
- 登录会话只在内存里，二维码 5 分钟有效；成功后 `login_id` 对应的会话保留
  一段时间供前端轮询收尾。手工粘贴 Cookie 的导入路径不变，扫码不可用时仍可
  使用：账号页的「手工导入」既接受 `{"cookie": "..."}`，也接受直接粘贴整行
  `BDUSS=...; bce-long-term-sessionid=...`（前端会替你包成 JSON）；空状态里
  同时给出「网页登录」和「手工导入」两个入口，不再只提示从本机导入。

### 网页登录（Kilo，官方设备授权码）

Kilo 的登录与官方 CLI 同一套协议，没有二维码，也没有回调地址：

- `login_start()` 先**同步**向 `api.kilo.ai/api/device-auth/codes` 申请设备码，
  拿到 `verificationUrl` 再返回，前端可以立刻打开浏览器；`login_start` **不声明
  `mode` 参数**（那是 Loomy 独有的），路由按签名判断后不会传。
- 后台线程按 `interval` 轮询 `GET /api/device-auth/codes/{code}`：202 等待、
  403 拒绝、410 过期、200 通过并带 `token`。⚠️ 轮询用的是响应里的 **`code`**，
  不是 `device_code`——实测拿 `device_code` 会直接 410。
- 设备码（`user_code`）放在 `message` 文案里，前端目前没有单独渲染它的字段，
  所以文案必须自带代码，否则用户不知道要在授权页确认什么。
- 拿到 token 后读一次 `/api/profile` 补邮箱 / 组织，落盘时按一年期推算
  `expiredAt`（上游不回到期时间），界面因此有「何时该重登」的依据。

### 网页登录（Cline，WorkOS 设备授权码）

Cline 的登录是两段：先 WorkOS 授权，再用 WorkOS token 换 Cline 凭证。

- `POST api.workos.com/user_management/authorize/device`（`client_id` 是公开值）
  拿 `device_code` / `user_code` / `verification_uri_complete`；
- 后台线程 `POST .../authenticate`（`grant_type=…:device_code`）：
  `authorization_pending` 继续等、`slow_down` 拉长间隔、`access_denied` /
  `expired_token` 结束会话；
- 通过后调 `POST api.cline.bot/api/v1/auth/register`
  `{accessToken, refreshToken}` 换 Cline 的 **refresh token**——后续所有对话都
  靠它，WorkOS token **不进账号文件**；
- 换来的 refresh token 一次性轮换：适配器每次刷新都先落盘新的，再拿去发请求。

三个新平台都不实现 `login_submit_code`，所以前端不会显示「粘验证码」的输入框。
Kilo 与 Cline 也不实现 `login_submit_callback`（没有可粘贴的回调），Discovery
则实现了它：本机 Cookie 读不到时粘贴控制台 Cookie 兜底。这些能力是按
`hasattr(adapter, ...)` 推导的，不是按平台名硬编码。

### 网页登录（Discovery，打开控制台登录页 + 读本机浏览器 Cookie）

书生·端砚控制台的登录态是一枚 `uaa-token` Cookie，没有设备码、没有回环回调，
也没有可供本仓兑换的 OAuth 授权页。所以「网页登录」分两段：

- `login_start()` 返回控制台登录页 `https://discovery.intern-ai.org.cn/token-plan/home`，
  前端用浏览器打开；用户在页面里用密码 / 短信 / 扫码完成登录。
- 后台线程每 1.5 秒**只读**扫描本机 Chrome / Edge / Brave / Chromium 的
  `User Data/*/Network/Cookies`，筛出 `intern-ai.org.cn` 域下的 `uaa-token`。
  Cookie 值是 `v10` / `v11` + AES-256-GCM，master key 从 `Local State` 的
  `os_crypt.encrypted_key` 经 DPAPI 解出；Chromium ≥ 130 明文前 32 字节是
  `sha256(host_key)`，剥掉才是真正的值。`v20`（app-bound）解不了，直接跳过。
- 读到新 token 后调 `users/validate` 校验会话；按「会话 → 手机号 → 邮箱」找同一条
  账号，已有 Key 还能用就复用，否则在控制台 `POST /api/tokenplan/v1/keys` 新建一把
  （Key 名 `tf-<指纹4>-<随机4>`，带 `Idempotency-Key`）。账号上限 10 把 Key，达到
  上限时只保存控制台会话并提示去控制台删一把或手工粘贴现有 Key。
- `login_submit_callback()` 接受整段 Cookie、`uaa-token=…`、裸 token，或
  `{"api_key": "…", "uaa_token": "…"}` JSON，走同一条校验 / 建 Key 流程；面板与
  浏览器不在同一台机器时靠它完成登录。

实现把 `Cookies` 及其 WAL 复制到临时目录再查（先尝试共享读打开），不修改浏览器
文件；若库正被浏览器独占而读不到，则当作这一轮没读到、下一轮再试。
`DISCOVERY_BROWSER_DATA_DIR` 可覆盖 User Data 目录（测试 / 非标准
安装）。这条路径**不是** `import_from_desktop`：它只读浏览器 Cookie，不读也不回写
任何桌面客户端。

### 前端：国内版 / 国际版切换（Trae）

Trae 的账号按 `realm`（`cn` / `intl`）分成两池，前端沿用 WorkBuddy 已有的版本开关：

- `/api/platforms` 的每一项带 `supports_realm`（Trae 为 `true`）。只有它或
  WorkBuddy 才显示右上角的版本切换；其它平台不会出现一个不起作用的开关。
- 界面上的版本名是 `cn` / `global`（与 WorkBuddy 一致），平台账号与模型里存的是
  `cn` / `intl`。两者只在 `web/lib/platform-realm.ts` 翻译一次，禁止在组件里
  各自判断。
- 账号页、模型页与仪表盘的平台账号快照按当前版本过滤，计数 / 分页 / 统计卡都
  跟着当前版本走；请求日志与用量统计仍按平台整体统计（原因见 §5）。
- **版本选择按平台分别保存**：WorkBuddy 沿用 `wb.realm`，其它平台用
  `wb.realm.<平台名>`。把 WorkBuddy 切到国际版不会把 Trae 也带进国际版，反之
  亦然；切换平台时读的是该平台自己的历史选择。
- **只属于 WorkBuddy 的页面固定读 WorkBuddy 的版本**：密钥的版本限制、签到 /
  任务记录、扫码添加账号都不跟随顶部当前平台。否则把 Trae 切到国际版后新建
  密钥会默认变成「仅全球版」，任务页也会误显示「国际版没有任务体系」。
- 「从本机导入」把当前版本传给后端，只导入该版本客户端目录里的账号；手工导入会
  给没写 `realm` 的条目补上当前版本，避免在国际版视图里粘贴的账号落进国内版池。

### 4.1 平台任务（可选能力）

「任务」指该平台客户端里除对话之外的成长 / 福利动作——Loomy 是签到、绑定
邀请码、兑换兑换码、领取新手任务。与 `checkin` 的分工：`checkin` 是每日固定动作，
调度器会自己跑；任务由用户**显式**触发，且需要按账号返回状态。

| 成员 | 说明 |
| --- | --- |
| `supports_tasks()` | 返回 `True` 时 `/api/platforms` 带 `supports_tasks`，账号页出现「任务」分段 |
| `task_status(id)` | **只读**：激活情况 + 最近一次同步的缓存。不得在这里替用户签到 / 领奖 |
| `run_task(id, action, **params)` | 执行 `checkin` / `bind_invite` / `redeem` / `complete_task` 等动作 |

默认实现全部回 400（`tasks_unsupported`）。路由（`server/routers/platforms.py`）：

- `GET /api/platforms/{name}/accounts/{uid}/tasks` —— `current_user` 可读；
- `POST /api/platforms/{name}/accounts/{uid}/tasks/{action}` —— `require_admin`。

任务里的 `checkin` 与账号页的 `/checkin` 共用同一把「平台 + 账号」锁，避免
手动签到与批量签到同时命中同一个号、把当天的奖励记两遍。写操作一律审计
（`run_platform_task`）。

#### Loomy 的任务体系

Loomy 复用同一组契约，动作来自官方客户端的积分域：

| 动作 | 上游 | 说明 |
| --- | --- | --- |
| `checkin` | `POST /points/first-login` | 与账号页签到同一实现 |
| `bind_invite` | `POST /points/activation` | `{inviteCode, deviceId?}`，一次性 |
| `redeem` | `POST /points/redemption-codes/redeem` | `{code}`，成功后积分到账 |
| `complete_task` | `POST /onboarding/tasks/complete` | `{key}` 领取单个新手任务奖励 |

`task_status` 并发拉激活状态 / 新手任务 / 邀请码三路只读端点，各自容错：
失败写进对应字段的 `error`（邀请码回落上一次缓存，错误进 `invite_error`）。
新手任务清单来自 `GET /onboarding/tasks`，奖励表与 key 与官方
`native-points-client.js` 一致；`first_message` / `pick_skill` / `generate_ppt`
需 loomy-core 记录到真实运行证据，面板上只展示、不提供领取按钮——本仓库既
造不出证据，也不代替用户过腾讯验证码。其余任务直接打上游，需验证 / 证据不足
时把上游原因原样上抛（`onboarding_failed`），不伪造成功。

#### DuMate 的任务体系

DuMate（百度搭子）复用同一组契约，但动作集合不同：任务来自「成长计划」，
另有抽奖与「邀请有礼」。`task_status` 只读地并发拉四路（任务 / 抽奖 /
邀请码 / 邀请统计），单路失败按路回落上次缓存，错误放 `errors`：

| 动作 | 上游 | 说明 |
| --- | --- | --- |
| `checkin` | `login_bonus_info` + `claim_login_bonus` | 与账号页签到同一实现 |
| `complete_task` | `POST /activity/growth-plan/task/complete` | `task_id` 为空时只跑可自动任务（`QUERY_INPUT` / `USE_SKILL`） |
| `draw` | `POST /activity/growth-plan/draw` | 每次由后端生成新 UUID 幂等键；UI 禁连点 |
| `claim_prize` | `POST /activity/growth-plan/prize/claim` | 只给实物奖；积分 / 会员奖自动到账 |
| `bind_invite` | `POST /invitation_code/redeem` | 填写别人的邀请码，一次性；不能填自己的 |

`QUERY_INPUT` 会先用该账号发一条匹配 `query` 的消息（`model-text`，
`max_tokens=128`）再上报完成。`completed_count >= repeat_count` 即已完成；
上游业务码 `410121`（次数已发放）按已完成处理，不算失败。`task_id` /
`draw_record_id` 在上游是 JSON 数字，上报时要还原成 int（字符串会报
「参数错误:TaskID」/「参数错误:DrawRecordID」）。不能自动完成的
任务按原因归类（`invite` / `subscription` / `client`），面板据此给本地化
提示，而不是一律「去客户端」。抽奖响应里的奖品字段在**顶层**
（`prize_name` / `prize_type`），不是嵌套的 `prize`。

完成任务返回逐项 `results` 与 `new_count` / `already_count` / `skipped_count` /
`fail_count` 计数，界面据此渲染「最近一次结果」，无需自行统计。单条上报遇
`429` / `5xx` 按 `Retry-After` 重试一次；业务拒绝不重试。

任务写操作按账号串行，但用的是独立的 `_task_locks`，不能复用 token 锁：
完成任务途中 `_token_for` 会拿 token 锁，同一把锁不可重入会死锁。

抽奖另有**每日自动**入口：适配器实现 `auto_draw_all()`，由
`services/platformdraw.py` 按平台设置 `auto_draw` / `auto_draw_hour`（默认开、
10 点）每天巡检一次。巡检只对实现了该方法的适配器生效，先读
`draw_status.remaining_draws`，有次数才请求抽奖，抽到用完为止；停用 / 冷却中
的账号跳过，单个账号失败不影响其它账号。同一平台同一小时只跑一次（先记
`last_run` 再执行），失败也不会在本小时反复触发。这是平台设置，不是
`dailyplan` 的全局任务；两者互不影响。

DuMate 的每日签到奖励由服务端 00:00 自动发放，手动签到时 `hasIssued` 往往已是
`true`、余额差为 0。适配器因此从 `quota_overview.packages` 里认当天那笔
`source='login_bonus'` 的发放额作为 `earned_credit`，用 `checkin.auto_grant_at`
做每日幂等，保证「签到收支」只记一次。对话消耗走
`/points/records/usage`（按会话记账），在账号用量弹窗里展示今日 / 近 7 天消耗；
它不写 `usage_daily.credit`（上游对话 usage 只有 token，没有积分字段）。

前端按 `platform === 'dumate'` 渲染成长任务 / 抽奖 / 邀请三个分段；Loomy 的
「激活状态 / 兑换码」分段不出现。任务面板字段见 `web/lib/types.ts`
的 `PlatformTaskItem` / `PlatformDrawStatus` / `PlatformInviteStatus`。

#### 灵犀的任务体系

灵犀复用同一组契约（`supports_tasks` / `task_status` / `run_task`）：

| 动作 | 上游 | 说明 |
| --- | --- | --- |
| `checkin` | `GET /tasks` + `POST /tasks/daily_check_in/claim` | 与账号页签到同一实现 |
| `complete_task` | `POST /tasks/{task_key}/claim` | 只代领 `claimable`；`incomplete` 提示去客户端；每日签到才带 `?date=` |
| `bind_invite` | `POST /referral/bind` | body `{referral_code, source:"manual"}`，6 位字母数字，一次性 |
| `redeem` | `POST /tasks/gift_card/redeem` | 任务中心的「兑换权益」，与邀请码是两套东西 |

`task_status` 并发拉任务中心 + 邀请活动 / 我的邀请码 / 邀请进度四路。
邀请接口必须带 `X-Open-Position: invite_rewards`，响应是
`{v7code, result, data}` 信封，由 `client.referral_data` 拆包；单路失败放
`errors`，其余分段照常显示。任务状态词是 `incomplete` / `claimable` /
`claimed`，签到日历同时接受 `day`（桌面端实际形状）与 `date`。绑定失败
（`already_bound` / `invalid_code` / `self_invite` / `not_new_user` /
`activity_ended` 等）映射成 4xx，不按 502。前端复用 DuMate 的
「签到 / 任务 / 邀请」分段，但没有抽奖，另加兑换码与连签天数。

---

## 5. 路由与模型命名

- `traecn/<model>` / `traecom/<model>` → Trae（国内版 / 国际版）。前缀在转发前
  剥掉，上游只看到裸模型名。
- `trae/<model>` 是旧式兼容前缀：不带区域提示，选号行为与改造前一致。
- `qodercn/<model>` / `qodercom/<model>`、`loomy/<model>` 分别走 Qoder 与
  Loomy；前缀同样在转发前剥掉。
- `dumate/<model>` 走 DuMate（百度搭子）；它是单区域平台，账号与模型统一
  `realm='cn'`。
- `minimaxcn/<model>` / `minimaxcom/<model>` 走 MiniMax Code（国内站 /
  国际站）；旧式 `minimax/<model>` 不带区域提示，按目录 / 账号推断。
- `discovery/<model>` 走 Discovery（Intern TokenPlan / 书生·端砚，单区域，对话
  用 API Key，墨点余额 / 签到用控制台 Token）。
- `kilo/<model>` 走 Kilo（单区域，模型名本身含 `kilo-auto/…` 这类斜杠，前缀
  仍然只剥一层：`kilo/kilo-auto/free` → 上游 `kilo-auto/free`）。
- `cline/<model>` 走 Cline（单区域，模型名含 `cline-free/…`、`openai/…` 这类
  厂商前缀，同样只剥一层）。
- `doubao/<model>` 走豆包（单区域，Cookie 账号池）。目录里是友好的短名
  （`deepseek-v4-flash` / `kimi-k3` / `doubao-2.1-pro` …），转发前翻成上游的
  `model_item_key`；未收录的名字原样透传，方便上游上架新模型时先试。
- `lingxi/<model>` 走 WPS 灵犀（单区域，Cookie 账号池）。目录里的 id 就是上游
  `model_id`（`deepseek-v4.1-flash` / `GLM-5.3` / `kimi-k3` / `plan_pro` …），
  只剥 `wps-lingxi/` / `lingxi/` 前缀；`default` 落到默认模型，未收录的名字
  原样透传。
- `raccoon/<model>` 走商汤小浣熊（单区域，JWT 账号池）。目录里的 id 就是上游
  `model_name`（`sn-glm-5-3` / `sn-kimi-k3-1-pro` /
  `sn-deepseek-v4-1-flash-1017` …）；`default` 落到内置默认模型，未收录的名字
  在本地就拒绝（上游会对未知模型静默回落默认模型并返回 200）。
- `codearts/<model>` 走华为云 CodeArts 码道（单区域，STS 临时凭据池）。目录
  里的 id 就是上游注册名（区分大小写：`GLM-5.2` / `glm-5.3-flash` /
  `deepseek-v4.1-flash-1017` …）；请求名先做大小写归一与静态别名（`snap-chat` /
  `glm-5.2` → `GLM-5.2`），`default` 落到 `GLM-5.2`。
- `autoclawcn/<model>` / `autoclawcom/<model>` 走 AutoClaw（双区域，JWT 账号
  池）。两区模型名单不同，缓存也分开；`autoclawcn/` 只在 `realm=cn` 的账号里
  选，`autoclawcom/` 只在 `global` 里选，一个都没有时直接报错、不回退到另一区
  ——把国内 token 打到国际域只会 401，还会把好号标成「登录已失效」。旧式
  `autoclaw/<model>` 两区都在池里。
- `acciocn/<model>` / `acciocom/<model>` 走 Accio（双站，OAuth 账号池）。两站
  只有登录页域名不同、token 通用，但目录仍然按区域分别缓存（同名模型在不同区
  可能有不同的 `modelCode`）；`acciocn/` 只在 `realm=cn` 的账号里选，
  `acciocom/` 只在 `global` 里选。旧式 `accio/<model>` 两区都在池里，实际区域
  由选中的账号决定。
- 其他模型名 → 原样走 WorkBuddy（与今天完全一致）。
- `/v1/models` 会把 Trae 的模型**按区域**并入列表（`traecn/` / `traecom/`），
  `owned_by` 标成 `trae`、`realm` 标出所属区域，客户端据此区分来源。

**为什么必须带前缀**：Trae 的模型 id 大小写混排（`DeepSeek-V4-Flash-Official`），
且与腾讯的模型名可能重名。前缀是唯一稳定的路由信号，不依赖探测或猜测。

区域化前缀同时也是**选号约束**：`traecom/<model>` 只会在国际版账号里选，一个
国际版账号都没有时直接报错，不回退到国内版——否则「我只想走国际版」会静默变成
国内版调用。旧式 `trae/<model>` 仍按目录 / 密钥推断区域。

前缀只加在**模型名**上，不影响密钥白名单语义：白名单里写 `traecn/glm-5.2`
即可精确限制到国内版；写旧式 `trae/glm-5.2` 则视为跨区域通配（两个区域都放行），
保证存量密钥继续可用。

### 协议覆盖（chat / responses / messages）

平台与组合路由在**三条对话入口上同一口径**，都由模型名决定，不由路径决定：

| 入口 | 平台 / 组合 | 说明 |
|---|---|---|
| `POST /v1/chat/completions`（与既有 `/v2` 兼容路径） | ✅ | 网关 `_platform_chat` |
| `POST /v1/responses`（与 `/responses`） | ✅ | 本层翻译成 OpenAI Chat 后交给适配器 |
| `POST /v1/messages` | ✅ | 同上；Anthropic 协议翻译不变 |

实现要点：

- 鉴权时按 `platforms.route_model(mapped or model)` 判定 `platform_model=True`，
  与 chat 路径同一判据——平台模型不属于腾讯账号池的任何版本，否则限定版本的
  密钥会被 `combo/fast` 误拒。`/v1/messages/count_tokens` 也要带这个标志：
  客户端发消息前会先数 token，用的还是同一个模型名。
- 适配器返回的已经是 OpenAI 形状，翻译层**复用**既有实现（`to_responses_object`
  / `to_anthropic_response` / 各自的 `_StreamTranslator`）。流式有三种来源形态
  （JSON、dict chunk、原始 SSE 字节），由 `services/platformcall.py` 归一化成
  字节流后走**同一份**解析循环，避免「直连好了、组合还坏着」。
- 记账只在协议层做一次，`mapped_model` 用实际去向（组合回填成员真名），
  日志的 `platform` / `realm` 两列与 chat 路径一致。
- 错误按各自协议的形状返回：Responses 用 OpenAI 错误体，Anthropic 用
  `{"type":"error", ...}`；上游在开流前报错时保留真实状态码，不以 200 开流。

### 模型列表的来源与缓存

国内版的 `model_list` 会随账号权益变化，而且**比客户端目录小很多**：实测一个
新账号只回 7 个模型，客户端的 `model_list_map` 里则有一长串；反过来，`model_list`
里的老模型（`seed_m8` 等）客户端目录里又没有。两边的缺口正好互补，所以一次
刷新按下面的顺序合并（同一 id 大小写不敏感、先出现者胜出，见 `catalog.py`）：

1. 面板导入的目录（显式覆盖）
2. 本机客户端快照的聊天分组（`chat_v3`，3.4.46 起在 `solo_agent` / `solo_agent_remote`；
   其它可调用分组 `solo_coder`（代码模型）与 `agent`（`Seed-2.1-Pro` / `Qwen3.7-Plus`）
   里的模型会作为补充追加在后，各自带上 `group` 以便按分组选 `llm_utils_chat` 的
   `function`）
3. 线上 `model_list`
4. 仓库内置的 `model_catalog.json`

刷新结果进缓存（6 小时），之后以缓存为准：

- 管理端「刷新模型」→ 重算一次上面的合并并写缓存；
- `/v1/models` 默认只读缓存，**不发网络请求**（客户端启动时不能被上游超时拖住）；
- 只有「完全没有缓存」时才隐式尝试一次（10 秒超时，失败后冷却 10 分钟），
  这样首次使用不会把一堆调不通的模型推给客户端；
- 缓存与失败冷却都存在 `settings` 表里，重启不丢。

服务器部署没有客户端快照时，第 1 层（面板导入）和第 4 层（内置默认值）仍然
保证目录不空——这正是「与倍率同构」的意思，细节见第 7 节。

#### Discovery / Kilo / Cline 的目录

这三个平台的目录都是**在线拉取**（没有桌面端快照那一层），降级链只有两级：

| 平台 | 在线来源 | 离线兜底 |
| --- | --- | --- |
| Discovery | `GET /v1/models`（要任意一把可用 Key）+ 免登录 `public/models` | 内置 9 条（含 `auto`） |
| Kilo | `GET ai-gateway.kilo.ai/api/v1/models`（免鉴权） | `kilo-auto/free` / `balanced` / `efficient` |
| Cline | `/models` + `/ai/cline/recommended-models` 的 `free` 分组 | 4 条 `cline-free/*` |

三者的缓存 / 失败冷却口径与 Trae 一致（`catalog_ttl` / `catalog_retry_ttl` /
`catalog_timeout` 都在平台设置里）。差别只在兜底内容：**兜底只放免费档与自动
路由**——付费模型的可用性取决于账号余额，放进兜底等于把一堆点了必然失败的
模型推给用户。

Cline 的合并规则是「免费档优先」：`recommended` 的 `free` 分组是官方标记的
权威来源，`/models` 补其余条目，同 id 以免费档为准，合并后免费排前面（账号
没余额时用户最该先看到能用的那几条）。Kilo 的目录是 OpenRouter schema，
`pricing` 是按 token 的字符串价，只用来判断「是不是免费」，不做金额换算。
Discovery 的目录是 OpenAI schema，`/v1/models` 同时承担**额度探针**的角色
（见 §6.3），所以拉目录本身要用一把真 Key；它是「Key 真能调用什么」的权威
名单。另有免登录的 `/api/tokenplan/v1/public/models`，提供上下文长度、输入
类型、能力位与墨点单价：同一个 id 用它的元信息补展示名 / 上下文 / 图片输入 /
思考位，但**不增加条目**（在售不等于这把 Key 能调）；一把 Key 都没导入或
全部拉取失败时，才单独用它兜底。两路都失败才退内置快照。公开目录里只收
`supported_protocols` 含 `openai_chat` 的模型，只支持 `systemone` 的
`intern-decision-4b` 不会出现在聊天目录里。

#### 豆包的目录

豆包**没有**公开的模型列表接口：可调用模型由客户端版本与账号权益决定，名字是
内部的 `model_item_key`（`person-deepseek-v4-1-flash-261017` 这类）。所以目录
只能是**内置快照**（`server/platforms/doubao/constants.py`），没有「在线拉取 →
缓存 → 降级」三级，平台设置里也刻意**不给** `catalog_ttl` / `catalog_retry_ttl`
/ `catalog_timeout`——露出来就是「保存成功但不生效」的假开关。

内置 20 条（2026-12-21 按 DoubaoWork 2.41.19 的本地配置复核）：`auto`、
`doubao-2.1-lite` / `pro`、`doubao-2.2-turbo`、`deepseek-v4-flash` / `pro`、
`glm-5.4` / `5.3` / `5.3-flash`、`kimi-k3`、`kimi-k3.1-pro`、
`kimi-k3.1-pro-fast`、`minimax-m4`、`minimax-m4-fast`、`mimo-v2.6-pro` /
`flash`、`qwen4-max`、`qwen3.8-max` / `flash`、`step-5`。
参考实现曾把两个 GLM 模型记为「上游报错」而不收录；复核发现是思考档位不合法
（GLM 只认 3 / 5 / 7），按模型校验档位后可以正常调用。目录外的 `model_item_key`
仍原样透传（与 Discovery 的 `force-model` 相反：**不改写**客户端要的模型，否则
报错指不回适配器）。

**档位是数字，不是文字**：20 个模型的 `reasoning_effort_config` 只接受
3 / 4 / 5 / 6 / 7 / 8（显示名为 低 / 中 / 高 / 极高 / 最高 / 自动），且各模型
支持的范围不同。适配器会先把调用方传来的 `low` / `medium` / `high` /
`xhigh` / `max`（以及中文档位名）翻成候选数字，再按该模型的范围校验；不支持就回落
到该模型的默认档。`/v1/models` 同时给出 `reasoning_efforts` /
`reasoning_default_effort`，测试台的档位下拉不用再猜。CLI
（`@bytedance/doubao-cli` 2.41.1）的文本档位与桌面数字档位不是一一对应，
不能照抄。

#### 灵犀的目录

灵犀**有**在线目录：`GET /api/aioffice/v1/sessions/plans` 返回 `data.plans[]`
（Pro / Max 模式）与 `data.models[]`（具体模型），顺序必须保持「先模式、后模型」。
它没有桌面端快照那一层，降级链是「在线目录 → 内置快照」两级，缓存 / 失败冷却
口径与 Trae 一致（`catalog_ttl` / `catalog_retry_ttl` / `catalog_timeout`）。

字段归一见 `server/platforms/lingxi/catalog.py`：`reasoning_efforts` 存在才算
思考模型（`[]` = 确实没有，不猜），`max_new_tokens` 是输出上限，倍率的
`~` / `～` / `〜` 统一成 ASCII，徽标字段叫 `tag`，介绍字段叫 `intro`（`desc`
常为空）。`default` 映射到 `deepseek-v4.1-flash`，并剥掉 `wps-lingxi/` /
`lingxi/` 前缀。

内置快照是 13 条真实响应（2026-11-10），包含两种模式和 11 个模型；上游新上架
的模型只要在目录里出现就会被带出来，未收录的名字也可以显式发
`lingxi/<model>`，`upstream_model()` 原样透传。

**推理档位（`efforts`）**：平台模型条目可以带 `efforts`（如
`['low','high','max']`），测试台的模型下拉据此显示档位选择器；空数组 = 不显示。
目前四个平台提供：

- **Kilo**：上游 `opencode.reasoning_options` 归一而来。`[]`（推理常开）→ 单档
  `high`；只有 `toggle` → `none` / `high`；有 `effort` 档位 → 去重后按上游
  schema 白名单（`none/minimal/low/medium/high/xhigh/max`）过滤，带 `toggle`
  且没有 `none` 时补一档。认不出的条目（如 `budget_tokens`）逐条丢弃，不让整份
  清单失效。legacy `variants` 不当档位用——它是「变体名 → 参数覆盖」。
- **DuMate**：只对同一后端的五个白名单模型（`deepseek-v41-flash` /
  `model-text` / `dm-auto-model` 的 `text.L0`、`mm.L0`、`mm.L2`）暴露
  `['none','high','max']`。`low` 在百度渠道与 `high` 同强度，内部归一到 `high`，
  对外不再单列；`none` 会显式下发 `thinking:{type:'disabled'}` +
  `enable_thinking:false`（只删 `reasoning_effort` 不够，上游仍会按默认档思考）。
- **灵犀**：目录里声明了 `reasoning_efforts` 的模型原样透传（当前实测均为
  `['low','high','max']`）；没有声明的模型是空数组，界面不显示档位选择器。
- **豆包**：档位是上游自己的数字（`['3','5','7']` 这类），随模型不同；原样
  列出是为了与真实请求体一致。调用方传文字档位（`low` / `high` 等）也可以，
  适配器会先翻成候选数字再按该模型范围校验（见上文「豆包的目录」）。

**Kilo 网关地址可覆盖**：默认 `https://ai-gateway.kilo.ai/api/v1`。设
`KILO_AI_GATEWAY_URL` 可指向自建 / 代理网关（末尾斜杠自动剥掉）；只配了 legacy
的 `KILO_API_URL` 时走 `${KILO_API_URL}/api/gateway/v1`（该 API 会改写到 AI 网关
的 `/api/v1`）。两者都不设才是官方地址，已有部署不受影响。

**Cline 的模型排序**：`list_models()` 会把真实请求观测到的模型级成败参与排序
（可用 → 未知 → 失败，稳定排序）。失败信号保鲜 30 分钟、成功 2 小时，只影响
排序不影响可用性判定，纯内存不落盘。只记模型级失败（404/429/5xx）；401/402/403
是账号或余额问题，记进来会把整池拖下水。上游把限流伪装成 200 正常帧的情况没有
状态码可看，走「直接记一次失败」的入口。参考仓的主动 15 分钟补测不取：本仓有
402 冷却、无池级 `probeTier` 排序体系，定时补测还会额外消耗免费额度。

### 平台归属与用量统计

平台归属落库，不靠前端按模型名前缀猜：

| 表 | 列 | 口径 |
|---|---|---|
| `request_logs` | `platform` | `''` / NULL = WorkBuddy；`trae` = 平台调用 |
| `usage_daily` | `platform`（在主键里） | 同上，同名模型跨平台分行累计 |
| `usage_hourly` | `platform`（在主键里） | 同上，供「今日」趋势图 |

- 网关在 `_record` 里用 `platforms.route_model(mapped or model)` 判定归属，
  与分流用的是同一个函数；平台调用的 `account` 来自适配器的 `account_hint`。
- 统计 / 日志接口接受 `platform` 参数：缺省 / `all` 不过滤；`workbuddy` 表示
  `platform` 为 NULL 或空串；其他值按平台名精确匹配。
- 升级时 `_backfill_platform_from_model` 按 `trae/` 前缀回填一次历史日志与
  汇总，幂等。
- 平台模式下积分**收入**只覆盖签到：由本端路由写入 `checkin_logs.credits`（带
  `platform` / `realm`），`/api/stats/credits` 同时返回 `income_partial=true`——
  平台没有 WorkBuddy 那样的活跃 / 旅行流水。**支出**（`usage.credit`）与 token
  用量照常按平台统计。
- **积分倍率**（`platforms.<name>.credit_scale`，默认 1）：不同平台的原生积分不在
  一个量级，密钥的积分额度只能按统一口径判定。网关在 `_record` 里把上游原生扣费
  × 倍率后再写 `request_logs.credit`、`usage_daily` / `usage_hourly.credit` 与
  `api_keys.used_credit`，`keysvc.touch` 收到的已是统一积分；灵犀的延迟补记在
  `settle._write` 换算一次再调 `apply_deferred_credit`。`/api/stats/credits` 的
  签到收入与 DuMate 对话支出在**读取时**按同一倍率折算。`checkin_logs.credits`
  与账号余额快照仍存**原生积分**（签到页 / 账号页显示的就是上游实际发放 / 剩余）。
- 每次平台余额查询成功都会登记一份快照（存在 `credits_snapshot_platforms`，
  与 WorkBuddy 的 `credits_snapshot` 分开），余额之外**同时记下到期明细**
  （`expires` / `next_expire_at`）；可用 `GET /api/platforms/{name}/credits-snapshot`
  只读对账。查询失败时账号列表会带回 `last_credits` / `last_registered_at`，以及
  同一份快照里的 `last_expires` / `last_next_expire_at`，界面以 `~` 标成上次登记值，
  有效期照常显示，而不是把旧数字伪装成实时余额或让到期时间整块消失。
  到期明细的契约固定为 `{'amount', 'expire_at', 'label'}`：`amount` 是该包
  **当前剩余**（不是包上限），`expire_at` 是 **epoch 秒**。上游给毫秒的平台
  （MiniMax / DuMate）在适配器里折回秒，字段名也在适配器里归一——这两处不一致
  不会报错，只会让界面的有效期整列静默变空，新增平台时注意对齐 `trae`。
- 快照里**只在余额确实是美元时**才写 `unit: 'usd'`（Kilo、Trae 国际版），积分
  平台不写这一项——老条目与外部对账脚本读出来的形状与改造前一致。查询失败
  回退旧值时路由会把该字段带回 `unit`，界面才不会把 `$12.34` 画成「12 积分」。
  设置页「已登记余额」的合计另给 `credits_unit`：整批都是美元才标 `usd`，
  混合单位退回 `credits`（那种合计本身没有意义，更不能冒充美元）。
- **版本的统计口径按平台分两类**。WorkBuddy 的版本是账号池划分，看客户端传的
  `global:` 前缀；Trae 这类分版本的平台，模型名是 `trae/<model>`、本身不含
  版本，版本由**实际选中的账号**决定。适配器在 `PlatformChat.realm` 里回报
  账号版本（`intl` → `global`），网关记账时优先用它，失败路径才退回按模型名
  判——否则国际版的调用会全部记成国内版。
- 仪表盘 / 统计 / 日志在 `isWorkbuddy || platformInfo.supports_realm` 时才传
  `realm`；没有版本概念的平台（组合等）不传，否则用户上次选的「国际版」会把
  该平台的行全部过滤掉，表现为「切到 Trae 后图表全空」——比看到错误的数字更
  难查。账号与模型列表是另一回事：它们直接读本端账号/目录里的 `realm`，所以
  会按版本过滤（见 §4「前端」）。
- 升级到 1.0.8 时，启动会按 `request_logs.account` 与 Trae 账号的版本回填一次
  历史日志，并以它为准重建 `trae` 的用量汇总（只影响 Trae，其他平台原样保留）。
- 仪表盘同样按平台切换：顶部五张卡片、账号快照与右侧面板在平台模式下换成该
  平台自己的账号 / 积分 / 令牌状态；「反代上游」与账号池健康度是 WorkBuddy
  独有的能力，平台模式下换成一句说明 + 该平台的账号签发状态，而不是留一个
  空面板让人以为上游挂了。

---

## 6. 账号存储

```
data/platforms/trae/accounts/<uid>.json
```

与 WorkBuddy 的 `auths/` 严格分开：两边文件格式、刷新语义、失效判断都不同，
混放会让「账号页显示一个、上游池里是另一个」这类不一致重新出现。

每个平台一个目录，文件名是 `<uid>.json`，uid 由凭据派生（同一份凭据重复导入
会覆盖同一条账号）：

| 平台 | 目录 | uid 前缀 | 凭据字段 |
| --- | --- | --- | --- |
| Trae | `platforms/trae/` | 上游 uid | `token` / `refreshToken` |
| Loomy | `platforms/loomy/` | `s_` | `session` |
| DuMate | `platforms/dumate/` | `dm_` | `cookie`（BDUSS 为核心） |
| MiniMax Code | `platforms/minimax/` | `mm_` | `token` / `refreshToken` |
| Discovery | `platforms/discovery/` | `dc_` | `apiKey`（对话）+ `uaaToken`（控制台：墨点 / 签到），可只给一种；网页登录会自动读本机浏览器 Cookie 并建 Key |
| Kilo | `platforms/kilo/` | `kl_` | `token`（一年期，无 refresh） |
| Cline | `platforms/cline/` | `cl_` | `refreshToken`（+ 缓存的 `token`） |
| 豆包 | `platforms/doubao/` | `db_` | `cookie`（`sessionid` 为稳定标识） |
| 灵犀 | `platforms/lingxi/` | `lx_` | `cookie`（`wps_sid`） |
| 商汤小浣熊 | `platforms/raccoon/` | `rc_` | `token` / `refreshToken`（两个 JWT） |
| 华为云 CodeArts 码道 | `platforms/codearts/` | `ca_` | `accessKeyId` / `secretAccessKey` / `securityToken`（STS）+ `refreshToken` + `dpopJwk` |
| AutoClaw | `platforms/autoclaw/` | `ac_` | `accessToken` / `refreshToken`（两个 JWT）+ `deviceId` |
| 魔搭 ModelScope | `platforms/modelscope/` | `ms_` | `apiKey`（`ms-…` 访问令牌）+ 可选 `cookie`（网页会话，自动换出 / 新建令牌），按 `realm` 分池 |
| LobsterAI | `platforms/lobsterai/` | `lb_` | `accessToken`（JWT）+ `refreshToken` |
| QuWork | `platforms/quwork/` | `qw_` | `llmToken`（模型，`sk-…`）+ `token`（平台，积分 / 签到），可只给一种 |
| 华为云果办 OfficeAce | `platforms/officeace/` | `oa_` | `modelAppKey` / `modelAppSecret`（模型网关 Basic，不过期）+ `access` / `secret` / `securityToken` / `projectId`（订阅面 STS）+ `refreshToken` + `dpopJwk`，模型凭据可单独给 |
| 蚂蚁数科 DTMaaS | `platforms/dtmaas/` | `dt_` | `apiKey`（对话 / 模型目录，`sk-…`）+ `cookie` + `tenantId`（控制台 Credits），可只给 API Key 或只给控制台 Cookie |
| CCode | `platforms/ccode/` | `cc_` | `apiKey`（对话 / 模型目录 / 额度 / 用量，`sk-…`） |

三个新平台（Discovery / Kilo / Cline）与豆包都**没有** `desktopPath`：它们不读也
不回写本机客户端，`import_from_desktop` 不存在，管理端的「从本机导入」入口不会
出现。Discovery 的网页登录会另读本机**浏览器** Cookie（见上文），那是登录流程的
一部分，不是账号文件层面的桌面导入。

单账号文件字段：

```json
{
  "uid": "1234567890123456789",
  "nickname": "",
  "email": "",
  "realm": "cn",
  "token": "<access token>",
  "refreshToken": "<rotating refresh token>",
  "expiredAt": "2026-10-30T15:04:05.123Z",
  "refreshExpiredAt": "2026-12-01T00:00:00.000Z",
  "proxy": "",
  "createdAt": 0,
  "updatedAt": 0
}
```

### 轮换安全（最容易出事的一处）

Trae 的 `ExchangeToken` 每刷新一次就作废旧的 `refreshToken`。因此：

1. 刷新结果必须**先落盘再使用**；落盘用临时文件 + `os.replace` 原子替换。
2. 同一账号的刷新必须**串行**（进程内 `asyncio.Lock`），否则并发请求会拿同一个
   旧 refreshToken 去换两次，第二次必然失败并被上游判定为异常。
3. 刷新失败后指数退避，避免「1 秒一次 401」把账号打黑。

多进程部署时进程内锁不够，此时需要外部互斥（本轮不做，先按单 worker 运行；
`uvicorn` 默认就是单 worker）。

### 6.1 本机客户端一键导入与**双向同步**

Trae 没有导出账号的入口，登录态只存在 `%APPDATA%\Trae CN\User\globalStorage\
storage.json` 的 `iCubeAuthInfo://icube.cloudide` 里，值是加密的
（见 `icube.py`：`tc` 头 + AES-128-CBC，密钥由 blob 自带的 key material 派生）。
`POST /api/platforms/trae/accounts/import-desktop` 直接读它，凭据只在内存里过一遍
就落到 `data/platforms/trae/accounts/`，接口只返回脱敏结构。

路径按平台取（Windows `%APPDATA%`、macOS `~/Library/Application Support`、
Linux `$XDG_CONFIG_HOME`）；`TRAE_DESKTOP_DIRS` 可指定自定义安装目录，
`TRAE_USER_HOME` 可覆盖下面临时 token 所在的用户主目录。

桌面客户端没登录、但 IDE / CLI 留了 7 天临时 token 时，还会兜底读
`~/.trae-cn/trae-jwt-token`（国际版 `~/.trae/trae-jwt-token`）。这种 token 只有
access token、不能刷新，也没有 userId，导入时按 token 摘要生成稳定的合成 uid；
同一区域已有 `storage.json` 登录态时不使用它——用不能刷新的一次性令牌顶替
可刷新账号只会让账号更快失效。

**同步是双向的**，否则会把用户从 IDE 里踢出去：

| 方向 | 时机 | 为什么 |
| --- | --- | --- |
| 客户端 → 网关 | 刷新前先读客户端 | 用户开着 IDE 时它可能已经轮换过，我们手里的 refreshToken 已被作废 |
| 网关 → 客户端 | 刷新成功后回写 | 轮换是单向的：不写回，用户下次打开 IDE 就登出 |

回写只改 `iCubeAuthInfo://icube.cloudide` 这一个键，先备份
`storage.json.bak-trae-gateway`，用临时文件 + `os.replace` 原子替换。回写失败
只记日志，绝不让「同步失败」连累刷新结果。手工粘贴 token 的账号（没有
`desktopPath`）不会去碰客户端的文件。

**共用的一层：`server/platforms/chromium.py`**

读本机 Chromium 系客户端的 Cookie 库是好几家平台共同的需求（Tabbit / Coze /
Discovery / 豆包），而「定位 User Data 目录、共享读复制 Cookie 库、`Local State`
→ DPAPI → master key、`v10` / `v11` → AES-256-GCM → 剥域哈希」这几步与平台无关，
原先各平台各写一份。现在集中在 `chromium.py`，各平台 `desktop.py` 只留差异：

| 平台 | 读什么 | 认哪些 Cookie |
| --- | --- | --- |
| Tabbit | `%LOCALAPPDATA%\Tabbit Browser\User Data` | `web.tabbit.com` / `web.tabbit.ai` 的 `token` / `next-auth.session-token` |
| Coze | `%APPDATA%\Coze` | `.coze.cn` / `.trae.cn` 的会话字段（有 `.trae.cn` 会话优先） |
| Discovery | 本机 Chrome / Edge / Brave / Chromium | 控制台域的 `uaa-token`，按 `creation_utc` 取最新 |
| 豆包 | `%LOCALAPPDATA%\DoubaoWork\User Data` | `doubao.com` 子域的 `sessionid` / `sid_tt`（合并多 host 成一条） |

公共层对外只有这些：`user_data_dir` / `cookie_db` / `profile_dirs`（定位）、
`read_file_shared` / `cookie_rows`（共享读 + 查询）、`master_key` /
`decrypt_value` / `value_of`（解密）。密码学原语在 `platforms/_os_crypt.py`
（纯标准库 AES-256-GCM + Windows DPAPI），Qoder 的 vendor 文件也从这里转发，
不再跨平台 import 别人的私有模块。

`read_file_shared` 用 `FILE_SHARE_READ|WRITE|DELETE` 打开——**对方也共享打开时**
能读；但 Chromium 系客户端常把 Cookie 库以**独占**方式持有，这时共享位救不了。
2026-12-21 实测豆包桌面端运行期间 `CreateFileW` 直接返回
`ERROR_SHARING_VIOLATION`，必须完全退出客户端（含托盘图标）。公共层的
`read_error` 把这类错误翻译成可执行提示，豆包的 `import_from_desktop` 会带在
响应的 `message` 里，面板优先展示它，而不是笼统的「没有登录态」。

### 6.2 令牌自动续期（哪些平台、什么阈值）

进程内巡检（`server/services/renew.py`，每小时一跳）对平台账号做两件事：按剩余
寿命续期，以及「每 N 天全量刷一次」的计划任务。两份排程共用同一张清单
`_PLATFORM_RENEWERS`，新增平台只加一行，巡检循环 / 计划任务 / 「立即执行一次」
三处自动覆盖。

| 平台 | 判据 | 阈值 | 为什么不更短 / 更长 |
| --- | --- | --- | --- |
| Trae | accessToken `expiredAt` | 3 天 | 令牌寿命约 60 天，3 天足够覆盖闲置号 |
| Qoder | `expiredAt`（网关 `expiresAt`） | 6 小时 | jobToken 约 24 小时，按天判会让刚签发的令牌立刻进窗口 |
| MiniMax Code | **refreshToken** `refreshExpiredAt` | 3 天 | access token 只有约 1 小时，由适配器按需刷新；拿它判会每小时轮换一遍一次性 refresh token |
| Cline | **refreshToken** `refreshExpiredAt` | 3 天 | 与 MiniMax 同理：access token 约 10 分钟且由 `_token_for` 按需轮换；refresh token 一次性，按 access 判会反复轮换 |
| 商汤小浣熊 | **refreshToken** `refreshExpiredAt` | 3 天 | access token 约 3 小时且由 `_token_for` 按需轮换；refresh token 一次性、约 30 天，按 access 判会每小时轮换一遍 |
| 华为云 CodeArts 码道 | **STS 凭据** `expiredAt` | 10 分钟（`TOKEN_SKEW_SECONDS`） | STS 临时凭据只有约 1 小时，且刷新本身就要做一次 DPoP 签名请求；按 10 分钟余量提前换新，与 `_token_for` 的判据一致，避免巡检与第一次请求各刷一遍 |
| AutoClaw | **refreshToken** `refreshExpiredAt` | 3 天 | access token 约 5 小时且由 `_token_for` 按需轮换；refresh token 一次性，按 access 判会每小时轮换一遍 |
| Accio | accessToken `expiredAt` | 2 小时 | upstream 只下发 access 的寿命（refresh token 没有单独的 `refreshExpiredAt`）；2 小时窗口配 1 小时巡检，足够在过期前换新 |
| LobsterAI | accessToken（JWT `exp`） | 2 小时 | accessToken 是分钟级到小时级的 JWT，refresh 可能轮换；没有 refreshToken 的账号跳过。2 小时窗口配 1 小时巡检，足够在过期前换新 |

三条共同口径：

- **续期一律走适配器的 `refresh_account`**。轮换式令牌（Trae / MiniMax / Cline）
  必须先原子落盘再使用，Qoder 的 token 落盘与 COSY 会话重建都在内置网关里；绕开
  适配器会丢令牌或把用户登出。
- **解不出到期时间就不刷**，交给「刷新」按钮与计划任务，不按小时去猜。
- **停用的号跳过**；「仅签到」的号照常续期（它只是不参与对话，凭证要活着）。

以下七个平台**有意不在巡检里**：

- **Loomy**：没有 refresh token，只能密码重登。按小时对一批账号重复登录既没有
  意义，也容易触发风控；闲置号在下次请求 401 时自动重登即可（见
  [`loomy.md`](loomy.md)）。
- **DuMate**：凭证是长期 Cookie，换 token 只是探活；账号文件里也没有 token
  到期时间可判，强行定时探活只会多打上游。失效时由 401 触发重新导入。
- **Kilo**：token 是一年期、**没有 refresh token**，续不了；过期只能重新登录。
  按小时去读资料 / 余额既没有意义，也只是多打上游。账号页的「过期时间」直接
  显示 token 的 `expiredAt`（按一年期推算），到期前重新登录即可。
- **Discovery**：两种凭据都约定期 / 无 refresh。巡检里的「续期」只能是探活：
  API Key 走 `/v1/models`，控制台 Token 走 `users/validate`。前者同时还是
  **额度探针**，按小时对整池 Key 打一轮会让已经耗尽的账号反复被计入限流；
  失效与耗尽都由对话的 401 / 402 触发，不需要定时任务。控制台 Token 的失效
  也会在查墨点 / 签到时按 401 暴露。
- **豆包**：凭证是网页 Cookie，没有 refresh token，也拿不到可靠的过期时间
  （失效只能从上游 401 得知）。巡检只能探活，而探活要打额度接口；失效同样由
  401 触发重新抓取 Cookie，不需要定时任务。
- **灵犀**：凭证与豆包同为网页 Cookie，没有 refresh token，也没有可靠的过期
  时间可判。失效由 401 触发重新抓取 Cookie；按小时探活只会多打上游。
- **QuWork**：平台 token 约 2 小时且没有独立 refresh token，续期在查积分 /
  签到时由适配器按「剩余 ≤ 总有效期 50%」惰性完成（60 秒节流），不做定时巡检：
  对话只认 `llmToken`，平台 token 失效不换号、不冻号；按小时把整池两小时令牌
  各续一遍只会多打上游。
- **OfficeAce**：订阅面 STS 约 1 小时、由一次性轮换的 `refreshToken` 续，续期
  与 DPoP 私钥绑定（换了私钥就续不上），所以同样只在查额度 / 签到时惰性续
  （60 秒节流 + 先落盘再使用），不进定时巡检：对话只认模型网关凭据，STS 失效
  不换号、不冻号。刻意不做巡检是因为并发续期会把一次性 token 换废。

「令牌刷新计划」默认开启（每 5 天凌晨 3 点全量刷一遍），对 MiniMax 与 Cline
尤其重要：设备码登录拿不到 refresh token 的寿命，`refreshExpiredAt` 为空的账号
只能靠这条排程定期轮换。

MiniMax 的 refresh token 是**一次性**的：换发后旧的立即作废，所以轮换成功后
旧记录里那个到期时间也一并失效，适配器会把它清空（上游回 `refresh_expires_in`
时按它记新的）。不清空的话，巡检每小时都会把「旧的到期时间快到了」当成理由再
轮换一轮，白打上游。

账号页对 MiniMax 的「过期时间」一列显示的是 **refresh token** 的到期时间
（`token_auto_refresh` 标记告诉前端换字段）：它的 access token 只有约 1 小时，
按它判「已过期」会把闲置一小时的正常账号整片标红。首页的平台卡片与「令牌最早
过期」排序用同一份判定。

Cline 是同一个问题、同一个做法：access token 约 10 分钟且由适配器按需轮换，
`public_account()` 也把 `token_auto_refresh` 置为 `True`。区别在于 Cline 的
`refreshExpiredAt` 通常是空的（上游不告诉 refresh token 的寿命），所以这条排程
对它是**唯一**的定期轮换入口——`refresh_cline_all(force=False)` 在
`refreshExpiredAt` 缺失时一律跳过，只有「令牌刷新计划」以 `force=True` 调用时才
真正换发。这与 MiniMax 的「解不出到期时间就不刷」是同一条口径的两种落法：
一个是「按 refresh 寿命判」，一个是「没有寿命可判就只靠计划任务」。

#### 6.2.1 平台账号页的「任务」视图

每个平台账号页都有「账号 / 任务」切换，任务页对齐 WorkBuddy 的 `/tasks`：

- **签到记录**（`supports_checkin`）：读 `checkin_logs`，按 `platform` + `realm`
  过滤；清空也只删该平台的行。WorkBuddy 任务页不带 `platform`，只看
  `platform=''` 的行，两边的「清空」互不影响。
- **令牌续期记录**（`supports_token_refresh`）：读 `task_logs` 里本平台写入的
  `kind='keepalive'` 行（`platform` / `realm` 由 `renew._record` 落库），并给出
  「立即刷新全部」——`POST /api/platforms/{name}/accounts-refresh?force=true`
  只跑该平台的 `refresh_*_all`，不会顺带刷新别的平台；没有续期能力的平台回
  400，不伪装成「刷了 0 个」。
- **自动任务与积分记录**：与 WorkBuddy 任务页同一块能力，读 `task_logs` 里
  `platform=<本平台>` 的全部行，支持时间范围、按任务类型筛选与累计积分汇总。
  平台签到成功 / 失败都会写一行 `kind='checkin'`（带 `earned_credit` 的实际
  到账额），令牌续期写 `kind='keepalive'`；续期行的 `credits=1` 只是成功标记，
  界面汇总会把它排除，避免把续期次数当成积分收入。
- **平台专属动作**（`supports_tasks`）：邀请码 / 兑换码 / 成长任务等，仍由
  `PlatformTasksPanel` 承担。

能力位由 `/api/platforms` 返回（`supports_checkin` / `supports_token_refresh` /
`supports_tasks`），前端据此隐藏整块卡片，**不按平台名硬编码**，也不给没有
这套概念的平台铺空面板。`task_logs` 的 WorkBuddy 采集行固定 `platform=''`，
与平台续期行互不混排；`/api/task-logs` 在不带 `platform` 时只返回 WorkBuddy
行，平台页必须显式带 `platform`。

### 6.3 三个新平台的能力边界：签到 / 余额 / 续期

| 平台 | 签到 | 余额接口 | 续期 | 说明 |
| --- | --- | --- | --- | --- |
| Discovery | 有（每月免费墨点，幂等领取） | 有（墨点余额 + 5h/7d 窗口 + 墨点包） | 无 | 对话仍用 API Key；余额 / 签到用控制台 Token（`uaa-token`），没有它时只保留 `/v1/models` 探针三态 |
| Kilo | 无 | 有（**美元**） | 无 | token 一年期、不可刷新；余额走 `/api/profile/balance` |
| Cline | 无 | 无 | 有（refresh token） | 余额不足由 402 `insufficient_credits` 表达 |
| 豆包 | 有 | 有（额度汇总） | 无 | Cookie 无 refresh；额度来自 `window_limits` 汇总，401 换号、429/5xx 按设置冷却 |
| 灵犀 | 有（每日签到） | 有（智点 + 赠送批次） | 无 | Cookie 无 refresh；余额来自 `credits/balance`，15 天内到期批次单列；401 换号、429/5xx 按设置冷却 |
| 商汤小浣熊 | 有（触发每日积分） | 有（积分 + 明细） | 有（一次性 refresh） | 余额来自 `points/v1/balance`；签到靠桌面端 `setting_info` 触发后核对账单；401 / 403（无模型服务权限）换号、200108 按 12 小时冷却 |
| 华为云 CodeArts 码道 | 有（`/v1/ops/*` 三步） | 有（套餐剩余 / 总额 / 已用，`/snap-manager/v1/statistics/plugin`） | 有（一次性 refresh + DPoP） | 签到所得直接并入主余额；余额接口正常但没有套餐指标时才退回累计领取量，接口失败时保留上次真实余额并标旧；签到 claim 成功才算数；401 换号、429 冷却 |
| AutoClaw | 有（`daily_signin`，按任务列表判断） | 有（钱包 `total_balance`） | 有（一次性 refresh） | 余额来自 `/agent-assetmgr/api/v2/wallets`；国内站可能没有签到任务，这时返回「没有可签到的任务」而不是失败；`810000` 只冷却「账号 + 模型」 |

Discovery 的「额度」在界面上是**三态**，不是数字：`ok` / `rate_limited` /
`quota_exhausted`。把 `429 quota_exceeded` 当成普通限流（几十秒冷却）会让已经
耗尽的账号被反复重打，所以适配器把它映射成 **402** 并冻 1 小时；`rate_limit_exceeded`
仍按 429 + `retry-after` 处理。这条区分是整个 Discovery 适配里最容易被「顺手
简化」掉的地方。

书生·端砚与 Discovery 是**同一个上游**（`discovery-api.intern-ai.org.cn`），
所以不新增平台前缀，而是在同一个适配器里补两种凭据：

- **API Key**（约 6 个月）：对话与 `/v1/models`，`Authorization: Bearer`。
- **控制台 Token**（网页登录态 `uaa-token` cookie 的值）：只用于
  `https://discovery.intern-ai.org.cn/api/tokenplan/v1/*`，包括
  `credits/balance`（`available_credits`、`usage_windows['5h'|'7d']`、RPM/TPM）、
  `credits/packages`（墨点包名 / 剩余 / `current_cycle.end_at`）、
  `users/validate` 与 `users/free-grant`。

两者可以只给一种，也可以一起导入（`{"api_key": "...", "uaa_token": "..."}`，
整段 Cookie 也认）。同一把 Key / 同一个 Token 重复导入命中同一条账号；给已有
账号补另一种凭据时，同时带上原有凭据即可，不要只粘一段新 Token——离线阶段
没有把控制台身份映射到 API Key 的办法。

控制台接口认 `Authorization: Bearer <uaa-token>`（不是 `Cookie` 头），且要求
浏览器形状的 `origin` / `referer` / `sec-fetch-*` / `sec-ch-ua` 头，缺了会被
WAF 拒。错误映射有两层：HTTP 401/403 与业务码 `-10002` 都按「控制台登录失效」
（401）；`-15900` 表示未绑定手机号，签到按 `ineligible` 返回，不当作网络错误。
免费墨点领取是**幂等**的：`data.has_received` 为 true 即已领取，false 表示本月
尚未开放；上游不返回本次发放数量，所以适配器把 `earned_credit` 固定为 0，不
虚构「今日 +N」。签到成功按自然日记 `checked_day`，当天再次点击直接返回「今日
已签到」，不再打上游；批量签到按 `checkin_eligible` 跳过没有控制台 Token 的
纯 API Key 账号。

只绑控制台 Token 的账号可以查墨点 / 签到，但 `has_token=false`（对话需要
API Key），不会进入推理选号。`has_api_key` / `has_console_token` 分别表达两种
凭据是否存在，账号页据此显示，而不是靠猜。

Cline 的免费档有两处硬约束，都写在 `client.py` 里：`deepseek/` / `cline-free/` /
`cline-pass/` 前缀**只认流式**（非流式会被回 500 `empty response content`），
请求体也**不能带 `max_tokens`**。适配器因此对这几类前缀强制走流式、再聚合成
`chat.completion`；上游把限流伪装成 200 正常帧时（`Daily free limit` /
`INFERENCE_CAP_ERROR` / 只有 reasoning 没有正文），按 429 换号而不是把空回复
交给用户。

余额的**单位**会一路带到界面：`credits()` 给出的 `unit` 字段（`usd` / `credits`）
也随快照一起存下来，所以查询失败回退「上次登记」时不会把 `$12.34` 画成
「12 积分」。账号页的列头、首页的平台卡片与设置页的「已登记余额」合计都按同一
份单位走；同一平台的账号单位一致，取到一个 `usd` 就整列按美元，混合单位退回
积分口径（那种合计本身没有意义，更不能冒充美元）。

---

## 7. Trae 协议要点（实现依据）

来源：[`shuishuipingan/trae2api-hub`](https://github.com/shuishuipingan/trae2api-hub)（MIT）
的 `trae_client.py`，本仓库只借鉴协议事实，不复制其看板/任务编排代码。

两边**没有共享提交历史**（这里是按协议重写的原生实现，不是 fork），所以不合并：
它以只读远端 `trae-ref` 的形式接进来，用 `bash deploy/sync-upstream.sh --refs`
对照协议事实文件有没有变，人工决定是否跟进。

每次同步到哪个提交、同步了什么、哪些有意不跟，记录在 `docs/reference/refs.json`
（`sources.trae`）与 `docs/reference/trae-ref.txt`。

企业版 / SaaS 租户走独立协议，个人版的 `ExchangeToken` / 设备证明刷新不了它们。
`server/platforms/trae/enterprise.py` 在导入、网页登录收尾、刷新响应落盘与本机
`storage.json` 扫描四个入口，按显式租户元数据（`realm=enterprise|saas`、
`scope` / `loginScope=saas`、非空 `saasBootConfig` 或 `TenantInfoBase`）拒绝，
不根据裸 token 猜、也不扫描用户正文（来源 `c724a65`，v1.6.1）。

| 用途 | 国内版 | 国际版 |
| --- | --- | --- |
| 核心数据面 | `https://trae-api-cn.mchost.guru` | `https://core-normal.traeapi.us` |
| 账号 / 刷新 | `https://api.trae.com.cn` | `https://grow-normal.trae.ai` |
| 用户资料 | `https://api.trae.cn` | `https://grow-normal.trae.ai` |
| 付费 / 权益 | `https://api.trae.com.cn` | `https://grow-normal.traeapi.us` |
| 用量（国际版） | 无（积分走付费接口） | `https://ug-normal.trae.ai`（US 备选 `api-us-east`，其余 `api-sg-central`） |
| 签到 | `https://api.trae.cn` | 无（404） |
| UA | `Trae CN/3.4.48` | `Trae/3.6.2` |

- 对话：`POST /api/ide/v1/llm_raw_chat`，**服务端始终 SSE**。
- 鉴权：`x-ide-token` + `Authorization: Cloud-IDE-JWT <token>`（国内版）；
  国际版对话改用 `Authorization: Bearer <token>` 并额外带客户端版本头。
- 刷新：国内版 `POST /cloudide/api/v3/trae/oauth/ExchangeToken`；国际版
  `POST /trae/api/v3/oauth/ExchangeToken`（带 `DeviceInfo` / `DeviceProof`）。
- 签到：`/trae/api/v2/ug/checkin_credits/{status,claim}`，国内版真实可用。
- 国际版用量：`POST /trae/api/v1/pay/user_current_entitlement_list`，请求体
  `{"require_usage": true}`；读 `entitlement_base_info.quota` 的
  `basic/bonus_usage_limit`（美元额度）与 `usage` 的
  `basic/bonus_usage_amount`（已用）。官网「Usage」页就是这一口径，
  与国内版积分池不是同一个接口。
- 免费额度用尽：上游回业务码 `4008`（`quota exceeded`），网关改判成
  `429 Too Many Requests` + `Retry-After: 60`，错误码 `quota_exceeded`，
  同时给命中的账号标记积分耗尽冷却（`coolingReason` 追加 `[credit_exhausted]`，
  默认 1 小时），并**终止本次请求、不换号**；下次签到确实获得积分并到账后自动
  解除。它**不是**风控：4015 / 4019 才是风控（403）。
  风控命中后只冷却命中的那个账号并**终止本次请求**，不再轮换整池——风控是设备 /
  出口维度，换号只会拿到同一个答复，还会把每个号逐个推进 1800 秒冷却
  （来源 `683a3385`）。
- 模型通道：`llm_utils_chat` 按 `function` 分组，各组模型集合不通用。网关按模型
  所属客户端分组选 `function`（`server/platforms/trae/catalog.py` 的
  `solo_function_for`）：`solo_agent` 主分组按 `SOLO_AGENT_ONLY` 落到
  `solo_work_lite` / `solo_agent_remote`；`solo_coder`（代码模型）与 `agent`
  （`Seed-2.1-Pro` / `Qwen3.7-Plus`）分组则直接用分组名当 `function`。选错时上游
  回的是 `4001 the param is invalid` 而不是「模型不存在」（来源 `32961736` /
  `93d24a14`）。
- **CN 3.4.46+ 首选 agent-v3 任务通道**：2026-12-31 用本机 `Trae CN 3.4.46`
  实号对 `trae-api-cn.mchost.guru` 实测：
  `POST /api/agent/v3/llm_utils_chat` 对所有模型、所有 `function`、以及换
  `X-Helios` / `X-Medusa` / 版本码 / 设备头均恒回 403
  `{"code":4011,"message":"access_rejected [U002]"}`；`llm_raw_chat` 回 4120
  「Please update your client to the latest version」；同账号同模型的
  `POST https://api5-normal.mchost.guru/api/agent/v3/create_agent_task`
  却 200 正常出字。因此 CN 个人版账号默认先走 `agent_v3` 并保留 1 小时优先窗口
  （`_v3_hold`），失败再退回普通通道且 5 分钟内不重复撞两条路；`4011` 本身仍
  不冷却账号、不换号。
- **新模型的「自定义模型」路由（agent-v3 4023 → is_custom_model + provider）**：
  CN 3.4.48 客户端目录里的新模型（`glm-5.3` / `glm-5.4` / `glm-5.3-flash` /
  `kimi-k3*` / `qwen4-max` / `qwen3.8-max` / `minimax-m4*` / `mimo-v2.6*` /
  `step-5-preview` / `doubao-seed-2.2-turbo` / `deepseek-v4.1-flash*` …）**不在
  上游 `batch_get_detail_param` 的预置配置表里**（实测该账号 17 个 function 去重
  仅 73 个配置名，最新的只到 `glm-5.2`）。以 `config_name=<模型名>` 发
  `create_agent_task` 一律回 `4023 model config not found for <模型>`；换
  `<group>__<model>` 前缀、`__max` / `__dev` 后缀、`agent_type` / `function` /
  `mode_type` / `agent_version`、`X-Helios` / `X-Medusa` 都无效（按名字查表）。
  同一模型改发**自定义模型形态**（`is_custom_model: true` + `provider: <id>`）
  即可正常出字：上游按 `provider + 模型名` 解析（`/api/ide/v1/providers` 25 个
  provider、`batch_get_detail_param` 的 `custom_models` 给出
  `provider//model` 全表，共 140 个模型 × 37 个 provider）。provider 必须**确实
  托管该模型**——给不托管它的 provider，上游会换一个模型顶上（实测
  `deepseek-v4.1-flash` + 非 `tokenpony` 会答「我是 Anthropic 的 Claude」）。
  映射见 `server/platforms/trae/custom_models.py`：先把上游注册表读成
  `{模型 → [provider…]}` 缓存（TTL 6 小时，`TF_TRAE_CUSTOM_REGISTRY_TTL` 可调），
  注册表里没有的版本号按模型家族兜底（`glm-*`→`zai-plan`、`kimi-*`→`Kimi-CN`、
  `qwen*`→`aliyuncs`、`minimax-*`→`MiniMax-cn`、`mimo-*`→`xiaomi-mimo`、
  `doubao-*`→`volcengine-plan`、`step-*`→`tokenpony`、`deepseek-v4.1-*`→
  `tokenpony`）。适配器在 agent-v3 首个 error 帧命中该 4023 时自动换自定义形态
  重试一次并记住路由（`_custom_providers`），后续同模型直接走；`4023 model
  config not found` 与 `4023 model is unknown` 分开识别，前者不换通道、也不
  冷却账号。仍不可用（两种形态都 4023）：`Doubao-Seed-2.1-Pro` /
  `Doubao-Seed-2.1-Turbo` / `Kuka-T` / `qwen-3.6-plus`。
- 模型列表：`POST /api/ide/v1/model_list`（仅国内版；国际版 403，用本地目录）。
  客户端 `model_list_map` 里的新模型来自 fusion 接口 `/api/ide/v1/get_model_list`
  / `model_list_by_function`（3.4.48 起 trae-api-cn 与 api5-normal 均 404，网关
  读本地快照即可）。

### 流结束判据（不要静默截断）

流式回复的收尾只认两种信号：`event: done`（或裸 `data: [DONE]`）。两者都没
收到就说明连接被掐断（代理重置 / 上游提前关闭），**不能**再按 `finish_reason:
stop` 下发——客户端会把它当成一条完整回复，用户看到的就是「回复到一半没了」。

- 流式：补一帧 `{"error": {...}}`，`finish_reason` 用 `length`（断流）或
  `error`（上游明确报错）；
- 非流式：保留已经拿到的正文，`finish_reason` 标成 `length` / `error`；
- 空闲超时：连续 60 秒没有任何新行就按上游卡死处理，补 `idle_timeout` 错误帧。
  以前只有 httpx 的 300 秒读超时，客户端会空等到挂死。

开关 `TF_TRAE_STRICT_STREAM_END=0` 可退回旧行为（用于确认某个通道本来就不发
结束帧的场合）。

### 工具调用（Agent 通道，实测 2026-11-01）

`llm_utils_chat` 收的是**客户端私有形状**，和 OpenAI 有两处硬差异，发错时上游
直接 400（`cannot unmarshal object into Go struct field ... of type string`）：

| 位置 | 上游要的 | 我们发出的 |
| --- | --- | --- |
| `tools[].function.parameters` | JSON **字符串** | `{"type":"object",...}` 序列化后的文本 |
| `tool_choice` | **字符串** | `auto` / `none` / `required` / 函数名 |

回到客户端的形状是 `choices[].delta.tool_calls` 的 OpenAI 形状，由 `chat.py`
把上游的 `function_call` + 按 `index` 分片的 `arguments` 重新聚合。上游即使
带工具调用也报 `finish_reason: "stop"`，适配器改写成 `tool_calls`。

**历史里的工具痕迹不能结构化传**：上游只认 `role` + `content` parts，`assistant.
tool_calls` 与 `role: "tool"` 会被静默丢掉。于是折成正文的 `[历史调用] …` /
`[历史结果] …`，模型仍能读懂上下文。前缀刻意不用 `[tool_call]`——那是正文
还原器认的调用语法，会让模型复述历史时被当成新请求执行。整体开关：
`TF_TRAE_NATIVE_TOOLS=0`。

折叠有个副作用：上下文里这类文本多了，flash 档模型会照着**文本格式**念出下一次
调用（`output.response` 里出现 `tool_call edit({...})`），客户端只收到一条普通回复
就停住。`chat.py` 因此带一层还原（跨平台共享的 `server/tools/text_tools.py`），
把这种正文里的调用解析回 `delta.tool_calls` / `message.tool_calls`；只对声明了
tools 的请求生效，参数不是合法 JSON 就原样透传。

除了 `tool_call` 家族，还原器也认 Trae 原生文本标记（参考实现叫
`ToolMarkerStream`）：

```
<|FunctionCallBegin|>[{"name":"bash","parameters":{"command":"ls"}}]<|FunctionCallEnd|>
```

数组里可以有多条调用；流式下标记被帧切开会先扣住，收尾仍不完整则按退化调用
报错，不会把协议标记漏成正文。这里只做**防御性还原**，协议提示里不教模型写
这个格式——原生 tools 通道正常时教它只会诱导模型退化。

### 采样参数与思考强度

- `llm_raw_chat` 的采样参数（`temperature` / `top_p` / `max_tokens` / `stop` /
  penalties）必须放在 `parameters` 对象里；平铺在请求体顶层**上游不读**。
- `reasoning_effort` / `reasoning.effort` / `thinking.effort|level` /
  `thinking: false` 会归一成 Trae 的 `reasoning_effort_level`：
  `minimal|low|light → light`、`medium|high → high`、
  `xhigh|max|extra_high → extra_high`、关闭类取值 → `none`。
  raw chat 放在 `parameters` 下，solo 通道是平铺字段。开关
  `TF_TRAE_REASONING_EFFORT=0` 可整体关掉。
- solo 通道客户端不传 `max_tokens` 时默认发
  `TF_TRAE_SOLO_MAX_TOKENS`（默认 `1000000`）。思考 token 与正文共享预算，
  空着走默认值容易出现「思考完就没额度」。

### 积分消耗倍率（「积分消耗速度」）

Trae 客户端在选择模型时显示的 `{rate} ×` 来自模型条目的
`features.consumption_rate = {enable, data:{rate}}`。`model_list` **不带**这个字段，
所以按优先级取三层来源（合并规则在 `server/platforms/trae/rates.py`）：

| 优先级 | 来源 | 说明 |
| --- | --- | --- |
| 1 | 面板导入的 JSON | `<DATA_DIR>/platforms/trae/model_rates.json`，显式覆盖 |
| 2 | 本机客户端快照 | `state.vscdb` 的 `<uid>_AI.agent.model.model_list_map` |
| 3 | 仓库内置默认值 | `server/platforms/trae/model_rates.json`，随代码发布 |

- 服务器部署没有客户端快照，靠第 3 层也能显示倍率，不必与客户端同机；
- 同一模型在不同分组（`chat_v3` / `solo_agent` / `solo_coder`）里的 rate 一致，
  读取时**跨分组汇总**，避免只出现在某个分组里的模型缺倍率；
- 取不到 → `credit_ratio: null`（界面显示 `—`），**不写 0**（0 会被读成「免费」）；
- 对外字段是 `credit_ratio`（float），出现在
  `/api/platforms/{name}/models` 与 `/api/platforms/model-catalog` 的模型条目里。

**为什么不用服务端接口**：`POST /api/ide/v1/batch_get_detail_param`
（`{"functions": ["chat_v3"], "mode_type": 1}`）确实会回每个模型的
`display_contact_config.consumption_rate.data.rate`，但它和客户端拉清单的通道
**不是同一条**：客户端走内部 RPC `model/model_list_by_function`
（`{functions: [...], force_refresh}`，由本地 `ai_agent` 服务处理，结果落
`model_list_map`），条目里带 `features` / `icon` / `fee_model_level`；
`batch_get_detail_param` 回的是 `function_configs[].config_info_list[]`
「配置明细」，字段是 `config_name` / `display_config` 那一套。

两边的目录因此在时间上错开，实测 2026-11-01：服务端只有 `glm-5.2` /
`kimi-k2-0905`，没有客户端已经上架的 `glm-5.3` / `kimi-k3` / `qwen3.8`；连
同一模型的倍率都不同（`DeepSeek-V4-Pro-Official` 服务端 0.72、客户端 0.36）。
换参数也救不回来：`mode_type` 0-3、`access_type` 0-2、各种 `agent_type`、以及
16 个 `functions`（`chat_v3` / `solo_agent` / `builder_v3` / `solo_work_lite` …）
返回的都是同一份旧目录。云端 `get_model_list` 系列（`/api/ide/v1|v2`、
`/api/agent/v3` × core / api.trae.com.cn / api.trae.cn）实测全部 404，所以
服务端拿不到新模型的倍率是确定事实，不是配置问题。

**维护内置默认值**（在装了客户端的机器上跑）：

```powershell
python dev/update_trae_rates.py            # 检测本机 Trae，有变化才写回 JSON
python dev/update_trae_rates.py --check    # 只检查：有变化时退出码 1（CI 可用）
python dev/update_trae_rates.py --dry-run  # 打印差异，不落盘
python dev/update_trae_rates.py --prune    # 连客户端已下架的模型一起删
```

脚本先探测安装目录与 `state.vscdb`，没装 Trae 时退出码 2；读到快照后与目标 JSON
逐项比较（模型 id 大小写不敏感），只有新增 / 变更（或 `--prune` 下的删除）才写回。

**面板入口**：模型页的「导入倍率 / 导出倍率 / 重置」三个按钮，只在
`supports_model_rates` 的平台显示（Trae 有）。导入走
`POST /api/platforms/{name}/model-rates/import`（`require_admin`），接受三种形状：

- `{"glm-5.3": 0.78, ...}`
- `{"rates": {...}}`（本项目导出的形状）
- `[{"id": "glm-5.3", "credit_ratio": 0.78}, ...]`

解析不到任何条目时返回 400 且**不清空**已有配置（多半是选错了文件）。
`DELETE /api/platforms/{name}/model-rates/import` 丢掉导入表，回到下面两层。

### 模型目录（有哪些模型 / 上下文多长 / 走哪条通道）

目录与倍率同构，也是三层来源（合并规则在 `server/platforms/trae/catalog.py`）：

| 优先级 | 来源 | 说明 |
| --- | --- | --- |
| 1 | 面板导入的 JSON | `<DATA_DIR>/platforms/trae/model_catalog.json`，显式覆盖 |
| 2 | 本机客户端快照 | 同一个 `model_list_map`，优先 `chat_v3`（旧版），3.4.46 起取 `solo_agent` / `solo_agent_remote` |
| 3 | 仓库内置默认值 | `server/platforms/trae/model_catalog.json`，随代码发布 |

- 运行时缓存（`platforms.trae.models`，TTL 6 小时）记录上次合并结果；读取时
  导入的条目会再叠一次，所以导入新目录**立刻生效**，不必等刷新或缓存过期；
- 同一 id 大小写不敏感、先出现者胜出，`channel` 跟随保留（决定
  `llm_raw_chat` 还是 `llm_utils_chat`）；
- 线上 `model_list` 只回 5 个老模型，插在「客户端快照」与「内置默认值」之间；
- 服务器部署没有客户端时，靠第 3 层也能列出完整目录，不必与客户端同机。

**维护内置默认值**（在装了客户端的机器上跑，与倍率脚本同构）：

```powershell
python dev/update_trae_catalog.py            # 检测本机 Trae，有变化才写回 JSON
python dev/update_trae_catalog.py --check    # 只检查：有变化时退出码 1（CI 可用）
python dev/update_trae_catalog.py --dry-run  # 打印差异，不落盘
python dev/update_trae_catalog.py --prune    # 连客户端 chat_v3 里已消失的模型一起删
```

脚本逐字段比较 `name` / `realm` / `context_window` / `max_tokens` / `multimodal` /
`thinking` / `channel`，只有新增或变更才写回；没装 Trae 时退出码 2。
`--prune` 只删「本次读取的那个区」的条目——跑 `--realm cn` 不会误删国际版。

**面板入口**：「导入目录 / 导出目录 / 重置」，只在 `supports_model_catalog` 的
平台显示。导入走 `POST /api/platforms/{name}/model-catalog/import`
（`require_admin`），接受：

- `{"models": [...]}`（本项目导出的形状）
- 裸数组 `[...]`
- `{"glm-5.3": {"name": ..., "context_window": ...}}`（id → 字段）
- 参考项目 `trae2api-hub` 的 `trae_catalog_*.json`（`upstream_key` /
  `display_name` / `context_window_size` / `thinking.supported` / `chat`）

解析不到任何条目时返回 400 且**不清空**已有配置。
`DELETE /api/platforms/{name}/model-catalog/import` 丢掉导入表，回到下面两层。

### 每请求实扣积分（可选）

Trae 的**流里没有**「本次扣费」：末帧 `token_usage` 只有 token 数，
`prompt_completion_id` 恒为 0。但上游另有一个「用量明细」接口，
就是这个数在客户端 UI 里的来源：

```
POST https://api.trae.cn/trae/api/v1/pay/query_user_usage_group_by_session
{start_time, end_time, page_size, page_num, usage_type: [7], Request}
```

`usage_type` 必须带 **7**（积分计费）。只传 1..6（autocomplete / advanced /
fast / slow / dollar）时，v2 计费账号恒返回 `total=0`——看起来像「没有明细」，
其实只差这一个枚举值。返回按 `session_id` 分组，每条给
`amount_float`/`credits_float`（积分）、`cost_money_float`（美元）与四段 token。

明细**按请求里的 `session_id` 归属**：请求体不带会话号时上游照样扣费
（账户累计会涨），但不会生成明细行。所以 `TF_TRAE_CREDIT_METER` 有三档：

- 关（**默认**）：不记，热路径零额外开销。
- `1`（delta）：请求前后各查一次账户累计求增量。便宜，但**并发在途时不归属**
  （分不清是谁的），后到的请求干脆不记。
- `detail`：给请求生成 `session_id`，流结束后按它去明细里取这条的
  `amount_float`。**精确到 4 位小数且并发安全**；请求前不打上游、不抢锁，
  收尾只查一次（实测落账与请求同步：流结束后首查即中，0.24–0.48 秒基本是
  一次网络往返），重试 0/0.25/0.5 秒兜底。

`amount_float` 与账户 `credits_amount` 的增量完全相等，也确实就是客户端
「用量明细」里显示的那个数（UI 只保留两位小数，0.416 显示成 0.42）。
三档都可以用，但默认关闭：打开 `detail` 会给每个请求多加一次上游请求和
约 0.3–0.5 秒尾延迟。

倍率与实扣是两个口径——倍率只是「相对贵不贵」，不同模型的每 token 基准价并不
相同（实测 deepseek-v4.1-flash 与 glm-5.3-flash 同样 token 下相差数倍），
所以**不能**用 `tokens × rate` 反推积分。

### 设备指纹

Trae 客户端长期复用同一组设备头，跨账号绝不共享。这里全部由 uid 单向派生：

```
machineId = sha256("trae-machine:" + uid)
deviceId  = uid（纯数字时）否则 19 位派生数字
brand/os  = 本机真实值，取不到用固定兜底
```

同一个 uid 永远得到同一台「虚拟物理机」，改了会让账号的历史设备画像断裂。

---

## 8. SSE 翻译

Trae 事件 → OpenAI chunk：

| Trae `event` | `data` 字段 | 映射 |
| --- | --- | --- |
| `output` | `response` | `delta.content` |
| `output` | `reasoning_content` | `delta.reasoning_content` |
| `output` | `tool_calls` | `delta.tool_calls` |
| `metadata` | — | 记下 model / session，不发给客户端 |
| `token_usage` | — | 转成 `usage`，末帧带 `include_usage` |
| `done` | `finish_reason` | `finish_reason`，随后 `[DONE]` |
| `error` | `code/message` | 已经产出正文时**不能**改状态码，追加一个错误块并结束 |

非流式请求：把整条 SSE 聚合后拼一个 `chat.completion`，`usage` 原样带上。

**只有思考、没有正文**在正常回合里不会发生：实测 `deepseek-v4.1-flash` /
`glm-5.3-flash` 的文本回合都会在 `reasoning_content` 之后继续下发 `response`。
唯一合法的「无正文」是**工具调用轮**——此时正文为空、`tool_calls` 非空，OpenAI
客户端据此执行工具，属于正常语义。因此适配器不干预这类轮次。

异常的空产出不再伪装成 `stop`：默认按错误收尾（流式补 `error` 帧、非流式
502），`code` 为 `reasoning_only`（只有思考）或 `empty_response`（什么都没有），
让 Agent 客户端知道该重试而不是静默停住。开关：
`TF_TRAE_EMPTY_OUTPUT_ERROR=0` 退回旧行为。

`TF_TRAE_REASONING_AS_CONTENT` 默认**关闭**：打开后，整轮既没有正文也没有工具
调用时，先把思考原文补一帧 `delta.content`，于是不会触发上面的空产出错误。
上游明确报错时不补，避免把错误伪装成回答。

---

## 9. 安全边界

1. **平台账号凭据只在本地落盘**，管理端接口永远不返回 `token` / `refreshToken`
   原文，只返回掩码与过期时间。
2. 账号目录的文件名必须过白名单校验（纯字母数字下划线连字符），拒绝 `..`、
   路径分隔符与 NUL。
3. 网关侧所有既有防线（密钥校验、IP 规则、限流、请求体上限、日志清洗）对
   Trae 请求同样生效——分流发生在鉴权之后。
4. 平台调用复用 `config.http_client`，因此沿用「内网直连 / 外网走设置代理」的
   规则，不会把凭据发给错误的出口。

---

## 10. 测试策略

- `server/tests/test_platform_trae_store.py`：账号文件的原子写、路径校验、
  凭据掩码、轮换落盘。
- `server/tests/test_platform_trae_client.py`：请求头、SSE 解析、事件→chunk 翻译、
  usage 的**对象身份**（换对象会让网关记账丢 token）。
- `server/tests/test_platform_trae_adapter.py`：目录缓存策略、隐式拉取冷却、
  多账号选择。
- `server/tests/test_platform_trae_desktop.py`：blob 编解码（含 FIPS-197 官方向量）、
  导入（含 CLI 临时 token 兜底）、回写、备份。
- `server/tests/test_platform_loomy_adapter.py`：Loomy 的签名 / RSA 原语、账号文件、
  模型别名与输出上限、`/no_think` 翻译、本机会话导入、微信扫码登录状态机。
- `server/tests/test_platform_dumate_adapter.py`：DuMate 的 Cookie 归一与脱敏、
  目录降级、选号、token 缓存与 401 重试、`max_tokens` 钳制、SSE 扫描、签到与积分、
  成长任务（字段归一 / 自动完成 / 410121 / 一键完成的跳过口径）、抽奖（请求体
  双幂等键、每次新 UUID、空池）、邀请码（拒绝自己的码 / 大小写只 strip）、
  任务缓存的按路回落，以及百度扫码登录的事件 / 兑换解析与会话状态机。
- `server/tests/test_platform_auto_draw.py`：每日自动抽奖巡检的到点 / 开关 /
  同一小时只跑一次 / 单平台失败隔离；抽奖循环在 DuMate 适配器测试里覆盖。
- `server/tests/test_platform_minimax_adapter.py`：MiniMax Code 的账号脱敏、目录解析、
  双区选号、refresh token 轮换落盘（含换发后清掉旧 refresh 到期时间）、401 重试、
  签到 / 积分、OpenAI ↔ Anthropic 请求 / 响应 / 流式翻译。
- `server/tests/test_minimax_renew.py`：MiniMax 的续期判据（看 refresh token 的
  寿命而不是 1 小时的 access token）、force 全刷、缺 refreshToken 记失败、
  仅签到号照常续期、解不出到期时间不臆测。
- `server/tests/test_cline_renew.py`：Cline 的续期判据（上游不给 refresh 寿命，
  `force=False` 一律跳过）、force 全刷、缺 refreshToken 记失败、仅签到号照常
  续期、没进窗口的号不计「跳过」、适配器缺失时返回空统计。
- `server/tests/test_platform_discovery_adapter.py`：Discovery 的 Key 脱敏与
  `dc_` uid 派生、目录归一与 9 条兜底、公开目录的协议过滤与元信息合并、
  `quota_exceeded` → 402 冻 1 小时 / `rate_limit_exceeded` → 429 的区分、
  空模型名补 `auto`、`max_tokens` 原样透传、流式透传与 `usage` / 首字统计、
  `credits` / `checkin`。
- `server/tests/test_platform_kilo_adapter.py`：Kilo 的 token 脱敏与 `kl_` uid
  派生、资料两种形状、余额坏值返回 None、OpenRouter schema 目录（`isFree` /
  `pricing=0` / `supported_parameters`）、选号跳过 disabled / checkinOnly /
  冷却、`stream_options` 保留而 `store` / `service_tier` 被剥、美元额度与 60 秒
  缓存、空模型名兜底 `kilo-auto/free`。
- `server/tests/test_platform_cline_adapter.py`：Cline 的 refresh token 脱敏与
  `cl_` uid 派生、免费档合并顺序、`needs_force_stream` / `limit_signal`、
  「先落盘再使用」的 token 轮换、401 后同账号换 token 重试一次、SSE 聚合
  （reasoning 兜底 / `tool_calls` / 伪装限流抛 429）、非流式免费档被强制走流式
  且 `max_tokens` 被剥、空模型名兜底。
- `server/tests/test_platform_credits_snapshot.py`：平台余额快照的登记与回退，
  含美元单位（`unit='usd'`）随快照存取、积分平台不写该字段、设置页合计在整批
  美元时标 `usd` 而混合单位退回 `credits`。
- `server/tests/test_platform_credits.py`：前端余额展示口径（借 Node 跑
  `web/lib/platform-credits.ts`），含美元 `$` 格式化与「没有 unit 按积分」的兜底。
- `server/tests/test_platform_sse.py`：SSE 拼帧、错误帧、断开时不补错误帧。
- `server/tests/test_platform_realm.py`：前端版本映射（`global` ↔ `intl`）、
  版本开关的显示条件、账号 / 模型过滤、导入时补 `realm`。
- `server/tests/test_platform_routing.py`：`trae/` / `traecn/` / `traecom/` 前缀分流、
  非前缀模型不变、密钥版本旁路 + 白名单（含区域别名兼容）、`/v1/models` 合并。
- `server/tests/test_combo.py`：组合的写路径严格 / 读路径宽容、平滑加权选路、
  失败切换（含 402 额度耗尽与「模型不存在」这类 4xx 错误码）、全部失败时的状态码
  （429 / 402 / 404 与仍回 503 的凭据失效）、选路指标、配置快照在保存与整库
  替换后立即失效（读库失败时退回上一份）。
- `server/tests/test_protocol_platform_routing.py`：`/v1/responses` 与
  `/v1/messages` 的平台 / 组合路由（非流式、dict chunk 流、原始 SSE 字节流、
  错误体、版本旁路、`count_tokens`）。

测试一律离线（打桩 httpx / 用固定 SSE 文本 / 用自造 blob），不依赖真实账号。

---

## 11. 已知限制

1. **国际版刷新**已用真实 SG 账号跑通（2026-11-01）。
   `deviceproof.py` 的 ECDSA-P256 签名私钥优先取本机 `storage.json` 的
   `iCubeAuthInfo://icube-dc:<holder>`；没有客户端时用面板自生成的
   `data/platforms/trae/device.json`。签名原文是**秒级**时间戳 + `\n` 连接，
   路径 `/trae/api/v3/oauth/ExchangeToken`；`DeviceInfo.DeviceID` 用 holderId、
   `MachineID` 用绑定时上报的机器号。
   服务器部署没有客户端时，网页登录会自动生成并随账号保存
   `deviceKeyPEM` + `deviceId` + `machineId` + `devicePublicKeyPEM`；手工导入
   的账号若要刷新，也需要四项齐全且来自同一套设备（缺一项或对不上上游会以
   设备不匹配 20405 拒绝）。没有私钥时不带该字段，上游报错会如实回给界面，
   不会假装成功。
2. 平台调用在 `request_logs.realm` 里仍记成 `cn`（`realm` 语义是腾讯账号池）；
   平台归属另存 `request_logs.platform`（WorkBuddy 为空串），统计与日志都按它
   过滤。`usage_daily` / `usage_hourly` 的主键也含 `platform`，同名模型不会跨
   平台合并累计。
3. 刷新互斥是进程内锁：`uvicorn --workers N > 1` 时仍可能并发刷新同一账号，
   需要外部锁（Redis / 文件锁）才能多进程部署。

## 12. 模型组合（combo）

**目标**：让同一个下游模型名由多个平台成员分摊请求，从而让积分从多个平台扣。
单个请求仍然只落在一个成员上——上游的一次对话没法拆成两半计费。

- **虚拟平台**：组合注册成 `name='combo'` 的适配器，复用 `route_model` /
  `_platform_chat` / `/v1/models` 合并 / 密钥的 `platform_model` 旁路，网关不需要
  为它加分支。它没有账号，所以 `ui_visible=False`，不出现在平台下拉与账号页。
- **命名**：对外 `combo/<name>`；成员是 `platform/model`，**不要求同名**——不同
  平台对同一个模型叫法不同，要求同名会把最常见的情况挡在门外。
- **版本**：分版本平台（Trae / MiniMax / Qoder）的同一个裸模型可能在国内外两版
  都存在，只靠裸名无法区分。成员因此可以带一个可选的 `realm`（统计口径
  `cn` / `global`，也接受 Trae / Qoder 的 `intl` 与 `com`）：调用成员时透传成
  `ctx.realm`，与客户端直接发 `traecn/x` / `traecom/x` 是同一个提示。留空 =
  不指定，沿用平台原来的自动判断（Trae 按目录、MiniMax 按账号池、Qoder 按
  前缀/目录/密钥）。成员键包含版本（`trae/cn/x` 与 `trae/global/x` 不同），
  因此两版同名模型可以同时挂进一个组合，也可以各给不同权重。组合编辑页在
  目录出现多个版本时显示「版本」下拉；非分版本平台（WorkBuddy）不接受
  `realm`，它的版本写在模型名前缀里。限定版本的密钥调用组合时，裸模型名成员若
  属于另一版本会在选路前被过滤；只有组合里**全部**成员都不符合时才返回 400
  `realm_mismatch`。
- **权重**：0.1–100（与账号权重同一口径），相对比例而不是优先级。选路用平滑加权
  轮询（SWRR）：只推进**被选中**成员的游标，否则没被用到的成员游标也会漂移，
  实际比例会偏离配置值。
- **失败切换**：一次请求最多**真正打到上游 3 次**（含首选）。切换的条件是「换一个成员
  可能成功」：401/402/403/404/408/409/425/429 与 ≥500，以及虽然常是 4xx、但
  换成员有意义的错误码（`unsupported_model` / `model_not_found` /
  `model_unavailable` / `quota_exceeded` / `login_expired` / `no_account` 等）。
  **本地失败不占这 3 次预算**：成员在没出网时就失败（`no_account` 没有可用账号、
  `account_busy` 单账号并发已满）时，只记冷却、继续试下一个——它们不花积分，
  跳过它们的代价是零。否则「前三个成员都没配账号、后面一个健康」的组合会一直回
  「全部失败」，健康成员因为排在第 4 位从没被试过。
  请求本身的问题（`invalid_request` / 上下文超长 / 不支持的参数以及其他 4xx）
  原样抛出——换个平台也一样会失败，只会把真实原因换成笼统的「全部失败」。
  成员把错误**返回**成非 2xx 的 `PlatformChat`（WorkBuddy 反代与直连一样原样
  透传上游错误体）时同样按失败处理：可切换的照常冷却并换成员，请求级错误则把
  上游错误体原样交给客户端（`gateway_hint` 不会丢）。流式一旦产出首帧就不再
  切换。失败过的成员进入短冷却（15 秒起、按连续失败次数指数退避、封顶 10
  分钟；429 优先采用上游的 `retry_after`；402 额度耗尽从 120 秒起，短退避只会
  白撞；本地 `account_busy` 只冷却 3 秒起、封顶 5 秒，并发槽位可能马上空出来），
  冷却期内不再参与选路。**全部成员都失败时按失败原因决定状态码**：
  全 429 → 429 `combo_rate_limited`（带 `Retry-After`），全 402 → 402
  `combo_quota_exhausted`，全 404 / 全是「模型不认识」（含 Loomy / DuMate 的
  400 `unsupported_model` 与上游新版的 400 `model_unavailable`）→ 404
  `combo_model_not_found`（配置问题，重试不会好），其余才是 503
  `combo_all_failed`。一律回 503 会让客户端把「额度用完了」当成「网关抽风」而
  立即重试。**全 401/403 仍然回 503**：那是成员侧的账号坏了，不是调用方的密钥
  无效，对客户端说 403 会让人去改一个没写错的 token。`error.type` 与状态码
  同口径：402 与「额度用尽」类 code 给 `insufficient_quota`，聚合出的 429 给
  `rate_limit_error`——只看状态码的话 402 会落到 `invalid_request_error`，客户端
  会去改一个没写错的请求体。`Retry-After` 只取自**本次真正出网过**的成员：全是
  「没账号」时不带它（等 15 秒回来还是同一个错，只会让客户端空转）。
- **会话粘性**：上游提示词缓存按账号/平台隔离，同一段对话换成员等于缓存全部
  作废；纯 SWRR 在等权两成员上几乎每轮换一次。所以第一个请求按权重选出成员后，
  按会话键钉住 30 分钟（与 Trae 账号粘性共用 `services/session_affinity.py`）：
  键的优先级是 `prompt_cache_key` → 会话 id
  （`conversation_id` / `conversation` / `metadata.*`）→ 首条 user 消息的哈希
  （**不用 `user`**：它通常是终端用户维度，恒定值会让权重分配失效）。显式键
  未命中时还会用「instructions / system + 首条 user」的内容指纹兜底——有些
  客户端每轮都换 `prompt_cache_key`，只按显式键会让同一段对话退化成纯轮询。
  内容兜底命中时不会写入新的显式键，避免随机键把绑定表撑爆。内容指纹按需计算：
  显式键命中时不再每轮哈希整段 system / 首条 user，只有显式键未命中时才计算兜底。
  命中绑定**不推进** SWRR 游标（长会话会把全局比例带偏），只有新会话
  参与加权，长期比例仍符合权重。
  **绑定成员只是暂时不可用（429 / 5xx）时，本次请求切到其它成员但保留绑定**，
  冷却结束后自动回到原成员；只有 401/403/404（凭据或模型确定不可用）或连续
  失败 3 次才改绑。否则一次限流就会把整段对话永久搬到另一个平台，缓存反复
  作废、上下文被重复读取。粘性可在组合页右上角的「会话粘性」弹窗里关闭或
  调整时长（对应平台设置 `platforms.combo.session_affinity` /
  `session_affinity_ttl`，1–720 分钟）。绑定是进程内状态（上限 4096，按到期
  时间淘汰），重启后各会话重新选一次。
- **记账**：`_platform_chat` 用 `outcome.model`（组合适配器回填成真实成员，
  如 `trae/deepseek-V3`）作为 `mapped_model`，日志的 `platform` 列因此反映**实际
  去向**，而不是每次都记在虚拟平台名下。没有平台前缀的成员（WorkBuddy）记裸名，
  `platform` 列为空串、`realm` 由 `global:` 前缀判定，与直连一致。
- **请求日志**：组合卡片上的「请求日志」走 `GET /api/logs/combo/<name>`，按
  `request_logs.model = 'combo/<name>'` **等值**筛选（日志页的模型筛是 LIKE，
  会把 `combo/fast` 与 `combo/fast2` 混在一起）。明细按 `page`（从 1 开始）
  与 `limit`（每页条数，上限 200）分页，并附带整段时间范围的汇总（请求数、
  成功率、成功请求平均耗时、token、积分）。汇总不受分页影响；平均耗时只统计
  成功请求，避免 429 / 5xx 的毫秒级失败把均值拉低。明细里的「实际成员」取
  `mapped_model`，版本取该行的 `realm`。
  「导出 CSV」走 `GET /api/logs/combo/<name>/export`：同一时间范围、同样的
  等值筛选，但**不受弹窗分页限制**；列里带首字延迟、生成耗时与输出速率
  （与统计页同一公式 `latency − first_token`），便于按成员 / 时间透视比较快慢。
  行数上限为 20000，超出时只给最近的一段，并用 `X-Export-Truncated` /
  `X-Export-Rows` / `X-Export-Total` 响应头告知，前端据此提示缩小时间范围。
  CSV 带 BOM（Excel 中文不乱码），以 `= + - @` 开头的文本单元格会加前导
  `'`，避免上游返回的错误文案在表格里被当成公式执行。
- **配置存储**：`settings.model_combos`，已加入 PG 同步白名单（`pgsync`），否则
  多实例部署时组合配置会丢。
- **读路径缓存**：组合配置在**每个组合请求**上都要读一次，所以网关走
  `combo.snapshot()` 的进程内快照，不再每请求 `get_setting` + 归一化。失效挂在
  `db` 的写入通知上（`on_setting_change`）：面板保存（`set_setting`）与 PG 恢复
  （`replace_database` 整库替换）都会立即生效。只挂保存路由的话，从 PG 恢复后
  网关会继续用旧组合——那是最难查的一类状态。读库失败时退回上一份快照，不把
  正在跑的请求变成 404。
- **下发模型名只有一个出口**：成员名 → 线上名的翻译（Loomy 别名、Qoder 剥
  `global:` 前缀）收敛到适配器的 `upstream_model()`，`chat_body()` 是**唯一**
  写 `body['model']` 的地方。各适配器自己写 `{**body, 'model': ...}` 时，新平台
  漏改就会把 `combo/fast` 原样发给上游，而上游报错完全指不到这里。组合这一层
  还会在调用成员之前先用 `chat_body()` 把入口名换成成员名，并且**每个成员各拿
  一份副本**——`body` 在多个成员之间复用，原地改写会让切成员后的请求带着上一个
  成员的模型名。
- **选路可观测性**：每次「入口名 × 成员 × 成败」都打一个
  `tokenfarm_combo_route_total{combo,member,result}`（见 `docs/metrics.md`），
  回答的是「这个成员是不是被反复选中后一直失败」。日志侧用一行 debug 说清
  **这次为什么落到这里**：`reason=pinned`（命中会话粘性）/ `pinned-cooling`
  （粘性成员在冷却，临时借道）/ `pinned-unavailable`（粘性成员账号池不可用，
  临时借道）/ `weighted`（新会话按权重）/ `realm`（全部成员被密钥版本过滤），
  同时列出当前冷却中的成员。排障时最常见的两个问题——「流量为什么全在同一个成员」与「某个成员
  为什么一直没被选中」——分别靠 `reason` 和 `cooling` 列表回答。成员失败本身
  记 warning（带 status / code / 连续次数 / 冷却秒数），因为它是「上游坏了」而
  不是「请求有问题」；成员平台未注册同样记 warning，否则表现只是「这个成员从来
  没被用过」。
- **账号池可用性选路（无条件生效）**：选路前用 `services/capacity.py` 预判每个
  成员账号池是否有可用账号，明确不可用的成员本轮跳过（不打到上游、不占尝试
  预算）：无账号（`no_accounts`）、全部冷却（`all_cooling`）、无可用账号
  （`unavailable`，如停用 / 仅签到 / 刷新风控）。被密钥版本限制拒绝的成员也在
  选路前过滤（不参与权重/粘性、不写入绑定，`skipped.reason=realm`），全部被过滤
  时直接回 400 `realm_mismatch`，不会撞上上游。账号列表按平台做 2 秒短缓存并放到
  工作线程读取（同平台并发冷启动 single-flight 合并，不同平台并发预加载），先查
  各适配器的 `has_accounts_hint()`（Qoder 没有账号时不会拉起内置网关）；同一平台
  多个版本成员复用同一份账号快照。其余成员的加权选路、失败切换
  与会话粘性不变。粘性成员账号池不可用时本次临时借道
  （`reason=pinned-unavailable`）但**保留绑定**，恢复后自动回去；账号池从不可用
  恢复为可用时还会清掉该成员残留的进程内失败冷却。WorkBuddy 成员（无法在热路径
  廉价拿到 `/status`）、嵌套组合与读账号失败的成员按未知放行；全部成员都被跳过
  时不再强行回退请求，直接返回聚合失败并附各成员跳过原因，`Retry-After` 只汇总
  全部冷却账号池的预计恢复时间。
- **选路现场落到日志行**：上面那行 debug 只活在进程日志里，翻历史请求时看不到。
  所以每次组合请求（成功与失败都算）还会把现场写进 `request_logs.combo_route`
  （JSON：`reason` / `chosen` / `switched` / `attempts` / `failures` / `cooling` /
  `skipped`；列表截断 16 条、每条文本 200 字符）。`skipped` 列出选路阶段被跳过
  的成员与原因（`member` / `reason` / `detail`）。组合日志弹窗在成员列标出
  `reason`（发生切换时追加 `↷`，悬停看尝试链），展开行给出实际尝试顺序与失败
  原因；日志页的详情抽屉同样列出这几个字段。非组合请求该列为 NULL，历史行也是
  NULL。`/v1/responses` 与 `/v1/messages` 的平台/组合分支同样透传 `combo_route`
  （`PlatformCall.combo_route`），成功、失败与流式收尾口径与 chat 路径一致。

### 12.1 WorkBuddy 作为成员（v2）

WorkBuddy 在网关里的形态与平台适配器不同：它没有自己的账户页，走的是
`platform_route` 为空时的**直接反代**（分组解析 → 请求头 → JSON / SSE 转发），
账号选择、冷却、粘性会话、账号权重都在 `workbuddy2api` 进程里。因此它被接成
一个**伪适配器**（`platforms/workbuddy/`），并且**只能**作为组合成员：

- `ui_visible=False`：不进平台下拉与账号页（账号仍由上游池管理）；
- `combo_member=True`：出现在组合编辑页的成员候选里；
- `routable=False`：`workbuddy/<模型>` **不参与前缀解析**。它只给组合内部调用，
  若让前缀生效，就等于凭空多出一个与直连语义重复、且绕开请求上下文的入口。

三条实现要点：

1. **请求上下文透传**。`PlatformAdapter.chat(model, body, ctx)` 的 `ctx` 是
   `ChatContext(key / ip / ua / upstream_path)`，由网关的 `_authorize` 之后构造。
   WorkBuddy 成员用 `upstreamsvc.resolve_for_key(ctx.key)` 解析上游——绑定分组优先，
   **不回落默认上游**（否则密钥的分组隔离静默失效）；`upstream_path` 让成员沿用
   客户端打的那条入站路径（`/v1/chat/completions` 或 `/v2/chat/completions`，
   两条都是既有路由），被组合包一层不换协议版本。`ip` / `ua`
   留给需要按调用方区分的适配器；WorkBuddy 反代时上游看到的是面板自己的出口 IP
   （与直连路径一致，不伪造 `X-Forwarded-For`）。
2. **传输层只有一份**。`services/wbforward.py` 提供 `forward()` 与相关助手
   （请求头、超时、SSE 逐字节透传、`11102` / `14401` → 404 改判、429 `Retry-After`、
   usage 提取、首字延迟）。网关直连与组合成员共用它——分头写必然漂移，而漂移
   只会表现在其中一条路径上。
3. **记账只做一次**。鉴权（密钥 / IP / 版本 / 白名单 / 限流）在 `_authorize` 做，
   记账在 `_platform_chat` 做；成员适配器**不记账、不鉴权**。否则一次请求会出现
   两条日志、配额窗口被双倍消耗。

上游 4xx/5xx 在成员路径上**不抛异常**：状态码、错误体与 `Retry-After` 原样
放进 `PlatformChat` 返回，与直连的透传语义一致。组合层据 `status >= 400` 判定
成员失败——可切换的换成员并把 `Retry-After` 带进冷却，请求级的错误体原样交给
客户端。这一条必须成立：若错误被当成成功返回，组合会清冷却、写粘性绑定，于是
单账号平台被限流后会一直命中同一个成员，永远不会切换。

另外两处细节：

- **版本校验补丁**。组合入口名是 `combo/<name>`，不属于任何版本，`_authorize` 传
  `platform_model=True` 跳过了版本检查。成员却可能指向 `global:xxx`。所以组合
  适配器在**调用成员之前**对非 routable 成员补一次
  `keysvc.realm_allows(key, member_model, member=True)`：限定国内版的密钥拿到
  国际版成员时直接 400 `realm_mismatch`（拒绝发生在出网之前，不白花一次上游请求）。
- **成员模型名按版本限定**。模型目录里国际版的 id 是裸名，成员清单会补回
  `global:` 前缀。否则上游会把国际版模型当国内版去查，报 11102「模型不存在」——
  而不是报「版本不对」，排查时几乎看不出来。
- **权重是池级的**。成员权重只决定「组合内选到它的概率」；WorkBuddy 的账号权重
  仍由上游按 `auth.weight` 调度。两者不是一个口径，编辑页对该平台标注「池级权重」。

保存期校验：`services/combo.py:validate()` 只校验形状，路由层
（`routers/settings.py:save_combos`）再要求成员平台**存在且可用**
（`ui_visible or combo_member`）。未知平台、以及嵌套组合（虚拟平台）都会在保存
时被 400 拒绝，而不是等到调用时才表现为「全部失败」。

---

## 13. Qoder（内置网关）

Qoder 的协议包含 COSY 签名、设备指纹、OAuth 设备授权、模型目录与签到风控，
[`qoder2api-hub`](https://github.com/shuishuipingan/qoder2api-hub)（MIT）已经
把这些实现成一个完整的网关。token-farm 把它的协议层**以源码副本内置**在
`server/platforms/qoder/_vendor/`，由 `embedded.py` 在回环地址的随机空闲端口
拉起——不需要单独部署第二个项目，也没有额外的容器 / 端口 / 密钥要配。

部署与使用见 [`docs/qoder.md`](qoder.md)。架构上有四点值得记住：

1. **复用而不是复刻**。对话管线包含 SSE 心跳、工具调用泄漏回收、队列等待、
   账号熔断与换号、usage 记账；抄一遍必然与上游漂移。内置网关只在本进程内
   可达，适配器仍按 HTTP 形状调用它（`/v1/*`、`/accounts*`），行为与独立部署
   时逐字节一致。
2. **凭据不出进程**。账号池在内置网关里，`public()` 不返回明文令牌，所以管理端
   接口天然只拿到脱敏字段；内置网关的 API Key 每个进程随机生成、只在内存里，
   面板口令首次启动随机生成、只落哈希（默认 `admin` 不可用）。
3. **双区口径翻译**。网关用 `cn` / `intl`，token-farm 统计用 `cn` / `global`；
   `mapping.db_realm()` 是唯一的翻译点。模型列表把上游条目**按区域各列一条**
   （`qodercn/` / `qodercom/`），双区同名模型因此出现两条。
4. **能力开关**。Qoder 有账号权重（与 Trae / WorkBuddy 同一口径，只影响选号
   分摊），但没有强制冷却 API，也没有本机回环回调，所以
   `supports_cooling` / `supports_login_callback` 为 false，前端据此隐藏按钮，
   而不是让用户点下去才收到 400。**出口线路同理**：Qoder 的选号与出网都在
   内置网关进程里，账号级 `proxy` 没有落点，`supports_proxy` 也为 false；
   要给 Qoder 换出口，改网关自身的代理配置，而不是账号行上的线路。
5. **会话粘性由网关执行，键由适配器传**。真实选号在网关进程里，厂商自带的
   亲和有两种：消息前缀（`messages[:2]` 的哈希）与会话 id。前者在客户端每轮
   重排 system 消息时会漂移，且厂商**不认识** `prompt_cache_key`。所以
   `QoderClient.open_chat()` 用 `services/session_affinity.affinity_key()` 取键
   （`prompt_cache_key` → 会话 id → 首条 user 消息哈希），非空时随请求发
   `X-Session-Id`（厂商 `extract_session_key` 识别该头）；没有会话维度时不发，
   仍由厂商的前缀亲和兜底。绑定的 TTL / 容量与换号失效规则都在网关的
   `SessionAffinity` 里。

模型名对外是 `qodercn/<官方模型名>`（国内版）与 `qodercom/<官方模型名>`
（国际版）；旧式 `qoder/<官方模型名>` 继续兼容，`qoder/cn:` / `qoder/intl:`
仍可显式指定区域。未指定区域时交给内置网关按账号与模型自动选区。

---

## 14. 豆包（Doubao）

原生实现，包在 `server/platforms/doubao/`，不引入第三方运行时，也没有浏览器 /
签名依赖。协议事实来自 [`yyydsz/doubao2api`](https://github.com/yyydsz/doubao2api)
（MIT），核对范围见 `docs/reference/doubao-ref.txt`。

> **豆包工作（DoubaoWork）不是新平台**：它是豆包的桌面客户端（内部代号
> `Samantha Doubao Work`，`DoubaoWork.exe` 的 OriginalFilename 是
> `samantha.exe`）。登录态与网页版同在 `.doubao.com`，对话同样走
> `POST /chat/completion`，模型目录也共用 `model_item_key`；本平台的请求指纹
> （`SamanthaDoubao/<ver>` UA、`samantha_web=1`、`client_platform=pc_client`、
> `doubao_device_platform=desktop`）就是按这个桌面客户端抓的。客户端独有的本地
> Agent 运行时（`sbox` / `cloud-desktop` / `terminal_conpty` /
> `.doubaowork/agent_mode/workspace`）对应 `agent_task_param` 那组字段，无头
> 网关不实现（见 14.2 第 3 条）。所以导入桌面客户端的 Cookie 与导入网页 Cookie
> 在**协议**上等价，不需要单独的 `doubaowork` 平台；但**会话归属**不同——
> 桌面会话（`app_id=1044603`）能自动签到，网页会话（`497858`）不能，见 14.1。

### 14.1 凭据与导入

凭证是**网页 Cookie**（`sessionid` / `sid_tt` / `session_tt` / `ttwid` /
`s_v_web_id` / `odin_tt` / `passport_csrf_token` …）。导入时只要求**会话级**字段
`sessionid` / `sid_tt` / `session_tt` 至少有一个——`ttwid` / `s_v_web_id` 是设备
指纹，未登录也有值，认它们会让一条未登录的 Cookie 导入成功、第一次对话才 401。
没有 OAuth、没有 refresh token，Cookie 失效只能重新登录网页版再抓一次。

- uid 由 `sessionid` 派生（缺失时退到 `sid_tt`，再退到整串 Cookie 的哈希），
  前缀 `db_`；同一份登录态重复导入覆盖同一条账号。
- **从本机客户端导入**：账号页点「从本机导入」，`desktop.py` 只读扫描
  `%LOCALAPPDATA%\DoubaoWork\User Data`。2.42.x 起客户端把当前主账号放在
  `Profile *`，内嵌 WebView（侧边栏 / AI Explorer）另存在
  `aha\users\<hash>\profile_explorer`、`profile_ai_explorer` 下；`Default` 往往
  只是旧版的过期会话，所以会收齐所有 profile 的候选登录态（按 Cookie 库修改
  时间排序、按登录态字段去重），再由适配器联网校验后只导入仍有效的账号。
  Cookie 全在 `.doubao.com` 下（含 `sessionid` / `sid_tt` / `ttwid` /
  `s_v_web_id` / `odin_tt` / `passport_csrf_token` 等），是 `v10` +
  AES-256-GCM，master key 由 DPAPI 保护；解密与共享读走公共层
  `platforms/chromium.py`（见 6.1 末尾）。当前主 profile 的 `Cookies` 库在
  客户端运行期间可能被独占锁住（`ERROR_SHARING_VIOLATION`），登录器读不到会
  跳过它继续读其它可读 profile；全部读不到时接口的 `message` 会提示「先完全
  退出客户端」，与「没有登录态」区分开。`.doubao.com` 与 `www.doubao.com` 的
  Cookie 合并成一条账号，只认 `sessionid` / `sid_tt` / `session_tt` 为登录态——
  `ttwid` / `s_v_web_id` 是设备指纹，打开过客户端但没登录也会有值，不能当成
  已登录。桌面会话按 `localAppId=1044603` 落库，可自动签到。
  `DOUBAO_USER_DATA_DIR` 可覆盖目录。
- 面板的「手工导入」支持直接粘贴整段 Cookie（后端认 `{cookie: ...}`），也能粘
  JSON。
- **网页登录**（面板「网页登录」/ 登录客户端）：打开 `https://www.doubao.com/chat/`，
  登录后把整段 Cookie 粘回来；登录客户端走 `web_paste` + `_BROWSER['doubao']`，
  会另开独立浏览器窗口用 CDP 自动读 `doubao.com` 域下的 `sessionid` / `sid_tt`。
  提交时用 Passport 账号资料接口校验并识别会话归属（见下）。**不做**扫码 / 短信：
  字节 Passport 的三层签名在参考实现里自己也不稳，提供一个必然失败的入口只会
  误导用户。
- **会话归属看 Passport 的 `app_id`**：`GET accounts.doubao.com/passport/account/info/v2/`
  返回的 `data.app_id` 是**会话自己的**应用 id（实测桌面 Cookie 请求时 `aid`
  传 497858 仍回 `1044603`），`497858` = 网页会话、`1044603` / `582478` = 桌面
  会话。登录时按它写 `localAppId`（探不到才按网页 497858 兜底）；`refresh_account`
  会顺手用同一份回包纠正判错归属的老账号并回填昵称 / 邮箱；签到收到
  `710010702` 时也会确认一次，确认为网页会话就改判、之后不再重复失败。
- Cookie 明文只落盘（`data/platforms/doubao/accounts/<uid>.json`，文件锁 + 原子
  替换 + 0600），接口只回摘要（有哪些字段、`sessionid` 尾部 6 位、长度）。

可选的设备字段随账号落盘：`deviceId` / `webId` / `localAppId`（默认 `1044603`，
即桌面客户端当前的 `aid`；老账号里残留的 `582478` 也按桌面会话处理）。
缺 `deviceId` 时由 Cookie 哈希派生稳定值（`store.device_of`）——上游用
`device_id` / `fp=verify_<dev>` / `tea_uuid` 做风控，同一个账号每次随机换设备
指纹等于自己制造风险特征。

### 14.2 对话协议

`POST https://www.doubao.com/chat/completion`，查询参数是 `constants.QUERY`
（`aid=1044603`、`os=windows`、`pc_version=2.41.19`、`runtime_version=3.50.6`、
`language=zh` 等，2026-12-21 按本机 DoubaoWork 2.41.19 对齐）加上逐请求的
`device_id` / `fp` / `tea_uuid` / `web_tab_id`；缺这些参数上游会按匿名网页会话
处理，表现为「200 但没有正文」。

请求体是豆包自己的「客户端消息 + option」结构，三条硬约束：

1. `messages[]` 只有一条 `block_type=10000` 的文本块；新建上游会话时，历史由
   `chat.flatten_messages` 压成「系统指令 / 用户 / 助手」的一段文本，最后一条
   user 放在末尾（豆包没有 OpenAI 那种多轮数组语义）。首轮历史有 24K 字符预算
   （`MAX_HISTORY_CHARS`）：单条按角色做头尾摘要、预算不足时优先丢更早轮次；
   上游 502/504 时用 10K 预算（`COMPACT_RETRY_HISTORY_CHARS`）重试一次——超长
   首轮会被上游 OpenResty 直接 502。**复用上游会话**时（见下）不再压平历史：
   `client_meta.conversation_id` 带上一轮的 id、`need_create_conversation=false`，
   `messages[]` 只放最后一条 user 的文本（上游已有前几轮上下文，重发全文会让
   上下文翻倍）。
2. `option.model_config.model_item_key`、`option.conversation_init_ext.model_item_key`、
   `option.aggregate_params.model_item_key` **三处必须一致**；只改一处，上游会
   按默认模型回答且不报错。
3. 工作模式（`agent_mode=1` / `conversation_mode=2` / `mode_id="3"`）带两处 `ext`
   （`option.ext` 与顶层 `ext`，值一律字符串），但**不下发** `agent_task_param` /
   `general_task_param` / sandbox `client_option`：那是本地 Agent 桥接（在网关里
   执行豆包下发的 cmd_call）才需要的字段。本仓只做纯文本转发，带上它们会让上游
   尝试连接不存在的本地设备（`block_type=10019` 文件操作块反复重试），表现为
   一直转圈或空响应。工作模式且无工具时，正文会前置 `[API运行约束]`、末尾追加
   `[重要执行约束]`，显式禁止模型调用豆包内置沙箱 / 技能文档 / 文件工具；带客户端
   `tools` 时改用放行客户端工具的约束版本（仍禁内置沙箱 / 文件 / 技能工具），
   详见下方「工具调用模拟」。

响应**固定是 SSE**（没有 `stream` 开关），翻译在 `chat.StreamTranslator`：

| 上游事件 | 处理 |
| --- | --- |
| `CHUNK_DELTA.text` | 正文增量 |
| `STREAM_CHUNK` + `block_type=10000` | `text_block.text` 可能是增量、也可能是累计快照，且与 `CHUNK_DELTA` 交替出现——两者都收；以已累计正文开头的按快照只发尾巴，与上一帧相同的丢弃。只收 `CHUNK_DELTA` 会丢掉夹在中间的片段（实测 Kimi / MiMo 回复中间少一句） |
| `STREAM_CHUNK` + `block_type=10040` | `thinking_block.streaming_title`（或 `finish_title`）→ `reasoning_content`；标题去重、相邻标题用换行分隔 |
| `STREAM_CHUNK` + `block_type=10019` | `file_operation_block.header.summary` → `reasoning_content`（`[...]`），正文不混入工具痕迹 |
| `SSE_REPLY_END` | `end_type=1` 正常结束；`end_type=3` 是上游异常结束（限流 / 风控），无正文时按错误抛出。`msg_finish_attr.brief` 只是截断预览，**没有正文时**才兜底 |
| `STREAM_ERROR` | `{error_code, error_msg}`；`710022004`（`rate limited`）→ 429，适配器据此冷却 / 换号。`extra.decision.type=verify` 是风控人机验证，错误文案会提示先去豆包网页 / 客户端完成验证。它不属于 `SSE_ERROR` 家族，漏判会静默变空回复 |
| `SSE_ACK` | `ack_client_meta.conversation_id` 存到 `StreamTranslator.conversation_id`，成功产出正文后由适配器写入 `doubao/conversations.ConversationCache`，供同一段对话的下一轮续写 |

#### 工具调用模拟

豆包没有原生 function calling，带 `tools` / 旧式 `functions` 的请求走提示词模拟
（与 Runable / Coze 同一思路，网关**不代执行**任何工具）：

- 请求侧：`chat.tool_brief` 把工具清单压成紧凑文本（上限 6000 字符，兼容
  OpenAI `{type,function}`、Responses 平铺与 Anthropic `input_schema`），以
  `[工具调用协议]` 插在正文前，约定模型需要工具时输出
  `<doubao_tool_call>{"name":"…","arguments":{…}}</doubao_tool_call>`，一次可输出
  多个标签并行调用；`tool_choice` 的 `required` / 指定工具会追加强制要求，`none`
  不注入协议也不启用工具过滤。旧式
  `{"tool_calls":[{"id":…,"type":"function","function":{…}}]}` JSON 继续兼容。
  历史预算同步扣掉协议长度，避免首轮超长 502。历史压平时 `assistant.tool_calls`
  写成 `助手：…工具调用：<JSON>`，`role=tool` 写成
  `工具返回(name)[call_id=…]：…`，工具轮次不会丢上下文。
- 响应侧：`chat.ToolStreamFilter` 流式拦截标签——普通正文尽早透传，仅缓冲疑似
  标签边界、标签内部与回复开头的旧 JSON 形态；支持跨 chunk、单块多调用、
  JSON 轻修（非法转义 / 真实换行 / 尾随逗号 / 连续对象 / 缺括号 / 字符串化
  arguments / 代码围栏）与工具名白名单校验（容忍大小写、下划线、连字符差异），
  解析失败的标签原样退回正文。流式调用在 `finish()` 统一下发 `delta.tool_calls`
  （带 `index`），非流式聚合为 `message.tool_calls` 且 `content` 为空
  （`finish_reason: "tool_calls"`）；模型改写成 `[tool_call] name(args)` / DSML
  等文本形态时，非流式兜底交给 `tools/text_tools.parse_calls`。
  `max_tokens` / `max_completion_tokens` / `max_output_tokens` 按「字符 ÷ 1.7」
  折算输出预算：文本超限截断并标 `length`，工具调用只保留完整前缀、丢弃超限调用；
  正文已截断则丢弃全部工具调用。`brief` 只在从未收到任何原始正文时兜底，不会把
  被过滤的工具 JSON 泄漏成正文。
- 会话复用：带 tools 的请求**不复用**上游会话（`tool_choice=none` 也算声明了
  tools；复用只发最后一条 user 会丢掉工具调用与结果的历史），每轮按新会话重发
  压平历史，也不把工具轮写进缓存。
- 模型目录的 `tool_call` 由 `false` 改为 `true`；`AGENT_TOOLS_ENABLED` 仍为
  `False`，本地 Agent 桥接 / 沙箱字段依旧不下发。

#### 上游会话复用

`server/platforms/doubao/conversations.py` 保存「会话键 → 上游会话 id + 账号 +
历史指纹」，TTL 24h、容量上限 4096。会话键沿用 `services/session_affinity.py`
的 `affinity_key(body)`（与选号亲和同一个维度，关掉会话亲和时没有稳定的账号
维度，也不复用）。复用有五道约束：

1. **账号绑定**：条目记了创建它的账号 uid，只有同一账号能取回；换号时取不到
   旧 id，按新会话 + 压平历史重发。
2. **历史指纹**：`chat.history_digest` 计算「最后一条 user 之前」的历史哈希
   （跳过 system / developer 提示）。适配器取会话时校验它与上一轮结束时
   `chat.next_history_digest` 记录的值一致；客户端编辑 / 删除旧消息或碰巧同
   首条的另段对话会校验失败，丢弃旧会话按新会话重发。`take()` 取走即删，失败
   的请求不会把半截会话留给下一轮。
3. **空响应 / 流出错**：不写缓存；带旧 id 的请求遇到 502 时自动去掉 id，用压平
   历史 + 紧凑预算重试一次。
4. **工作模式约束**：续写时只追加尾部 `[重要执行约束]`，头部
   `[API运行约束]` 首轮已进上游历史，不再重复。
5. **开关**：平台设置 `conversation_reuse`（默认开启）；关掉即回到每轮新建
   上游会话的旧行为。

流式出口是 `PlatformChat.stream`（OpenAI chunk dict），由 `platforms/sse.py` 拼帧；
非流式则把整条 SSE 读完聚合成 `chat.completion`。上游错误帧（`error` /
`SSE_ERROR` / `STREAM_ERROR`）翻成 `StreamError`，收尾后继续抛出，让 `openai_sse`
补一帧错误；限流（`710022004`）映射 429，其余记 502——只设 `chat.error` 不抛，
客户端会看到一条「正常结束的空流」。

另外，`option.model_config.reasoning_effort` **按模型校验**：GLM 只认 3 / 5 / 7，
Qwen 4 / 3.8 只认 3 / 5 / 6，Auto / 豆包 2.1 Lite 多一个 8。传了不支持的档位时
上游不报参数错误，而是把正文换成「出了点问题，请稍后重试。」，所以
`chat.normalize_effort` 会回落到该模型的默认档（见 `constants.MODEL_REASONING`）。
调用方习惯传的文字档位会先按客户端显示名表翻成候选数字（低 3 / 中 4 / 高 5 /
极高 6 / 最高 7 / 自动 8；也认 `low` / `medium` / `high` / `xhigh` / `max`），
再按本模型的档位范围校验——不支持的组合仍回落默认档，不会把非法数字发上去。

### 14.3 usage 是估算值

豆包 SSE 里没有 token 计数。`chat.StreamTranslator` 按「字符 ÷ 1.7」估算
（`constants.CHARS_PER_TOKEN`），`usage.prompt_tokens` 用请求体里最终发给上游的
提示文本长度、`completion_tokens` 用已产出正文、思考标题与返回的 `tool_calls`
（工具名 + 参数）字符数估算；命中 `max_tokens` 截断时不超过该上限。这是**估算**，
不是上游账单；统计页的数字只用于趋势与配额参考，不能拿去对账。

### 14.4 签到与额度

- 签到：`POST /alice/ug/campaign/landing/checkin`，body
  `{"scene": "pc_incentive_task_mvp_v3"}`（真实客户端还带 `biz_params` /
  `AgwCommonParam`，本仓只下发 `scene`，实测可用）。判定顺序：`data.idempotent`
  或文案含「已签到 / already」→ 已签到；`code=0` → `data.checked_in` 成功；
  `code=710010702` → 上游系统错误（活动仍在、这次没放行），回查活动面板后区分
  「其实已签上 / 仍然没签上」；`code=2 / campaign not found` → 当前账号没有活动；
  其余算失败。上游按自然日幂等，重复调用不会多发。`earned_credit` 只在奖励类型
  是积分时用 `reward_amount`（幂等命中时为 0）；额度类奖励（`reward_type=
  quota_grant`，真实日签就是 400 **额度**）不进积分账户，只把「400 额度」写进
  `reward` 文案，同时把 `continuous_days` 写入账号快照。
- 只读签到面板：`POST /alice/ug/campaign/v3/detail/`，body
  `{"campaign_group_code": "pc_incentive_task_mvp_v3"}`。任务里 `task_status`
  是**活动状态**（0 未投放 / 1 可参与 / 2 已完成待领奖），今天签没签看
  `daily_checkin.checked_in_today`；`reward.{reward_amount,reward_type}` 给出
  待领奖励。写接口被 710010702 拒绝时用它回查，避免把「上游系统错误」误报成
  「没有活动」；回查发现登录态已失效则直接按 401 报错。
- **网页版 Cookie 不自动签到**：`localAppId=497858` 的账号（只登录过
  `www.doubao.com` 的 Cookie）走 `checkin_eligible=False`，批量签到直接跳过，
  单账号签到返回明确说明而不是打上游。原因是参考实现实测：网页登录态调签到
  会返回 `710010702`，甚至有概率吞掉当天额度——活动按客户端版本放行，网页
  上下文不在名单里。这类账号的**对话与额度查询完全正常**，只是签到要在客户端
  手动点。同一个 `aid` 还会切换对话的查询参数（`web_platform=browser`、
  `doubao_device_platform=web`，去掉 `client_platform` / `runtime*`）。
- 额度：`POST /alice/commerce/sale/subscription/quota/summary/`，body `{}`。
  递归找所有 `window_limits[]` 累加 `total_amount` / `used_amount`，
  `total_amount` 可能是带千分位 / `¥` / `$` 的字符串，统一清洗；每个窗口的
  `end_time`（**毫秒**时间戳，先换算成秒）作为到期明细。`credits()` 返回剩余额度
  （`unit='credits'`），并写 `quota` 快照供账号页展示。
- **业务错误是 HTTP 200**：登录态失效回
  `{"code": 710012001, "msg": "登录已过期，请重新登录"}`，对话 / 签到 / 签到面板
  / 额度四个接口都一样。每个接口都先看业务码再解析数据：额度接口遇到它必须
  报 401（旧实现会静默算成「额度 0」），签到 / 面板同理；非登录类业务码按上游
  错误处理，不误判成 Cookie 失效。
- 探活：`POST /samantha/user/setting/get`，`data.is_login` 直接给出登录态
  （真实 Cookie `true`、伪造 Cookie `false`，两者都是 HTTP 200 + `code=0`）。
  `POST /alice/user/launch/core` 另给 `data.web_id` / `data.ttwid`。探活只在
  「刷新」按钮 / `refresh_account` 里调用，**不**进巡检（见 §6.2）。

### 14.5 账号调度

与 Discovery / Kilo / Cline 同一套 `_NATIVE_POOL`：权重 SWRR + LRU、会话亲和
（`session_affinity`）、单账号并发闸门、`max_accounts_try` 换号、`cooldown_429` /
`cooldown_5xx` 冷却。差别：

- **401 只换号、不冷却**：Cookie 失效不会自己好，冻一段时间没有意义。
- **429 默认冷却 60 秒**（`cooldown_429=0` 时也按 60 秒处理，与 Discovery 一致），
  额度耗尽的文案走 429，冻 1 小时由 `_cool_down` 的 402 / 额度类错误分支承担
  （`client` 把明确的额度错误映射成 402 `credits_exhausted` 后触发），账号
  `coolingReason` 追加 `[credit_exhausted]`，签到确实到账后自动解除。
- 「仅签到」与「停用」互斥：开「仅签到」会清掉停用位，停用会清掉「仅签到」。

### 14.6 有意不跟

- **扫码登录 / 批量注册**：见 §14.1。
- **附件 / 图片**：本轮只做文本；模型条目 `attachment=False`，界面据此隐藏上传
  入口。
- **GLM 模型进目录**：2026-12-14 复核后已收录。参考实现当年报错是因为思考档位
  不合法（GLM 只认 3 / 5 / 7），按模型校验档位后 5.4 / 5.3 / 5.3 Flash 都能正常
  回答，详见 §14.7。
- **本地 Agent 桥接 / 沙箱**：参考实现可以在网关里执行豆包下发的 cmd_call，需要
  下发 `agent_task_param` / `general_task_param` / sandbox `client_option`。本仓是
  纯文本转发（`AGENT_TOOLS_ENABLED=False`），这些字段一律不下发；否则 headless
  环境会尝试连接不存在的本地设备，表现为一直转圈或空响应。客户端声明的 `tools`
  只走提示词模拟并把 `tool_calls` 返回给客户端执行，不在网关侧执行。

### 14.7 模型目录与积分倍率

豆包没有在线模型目录接口，`catalog.py` 是内置快照（20 个模型，2026-12-21 按
本机 DoubaoWork 2.41.19 的本地配置复核）。每条包含 `model_item_key` /
`memory_profile` / `total_window_size`、思考档位（`reasoning_efforts` /
`reasoning_default_effort`）以及 `ratio`（积分消耗倍率）。

`ratio` 取自客户端模型标签（`0.80x` 这类），对外映射成 `/v1/models` 的
`credit_ratio`（面板「积分倍率」列）：

| 模型 | 倍率 |
|---|---:|
| `auto` | 0（免费） |
| `doubao-2.1-lite` | 0.01（限时） |
| `doubao-2.1-pro` | 0.65 |
| `doubao-2.2-turbo` | 0.05 |
| `deepseek-v4-flash` | 0.01（限时） |
| `deepseek-v4-pro` | 0.46 |
| `glm-5.4` | 0.80 |
| `glm-5.3` | 0.80 |
| `glm-5.3-flash` | 0.08 |
| `kimi-k3` | 1.48 |
| `kimi-k3.1-pro` | 0.95 |
| `kimi-k3.1-pro-fast` | 1.44 |
| `minimax-m4` | 0.38 |
| `minimax-m4-fast` | 0.76 |
| `mimo-v2.6-pro` | 0.07 |
| `mimo-v2.6-flash` | 0.03 |
| `qwen4-max` | 0.47 |
| `qwen3.8-max` | 0.74 |
| `qwen3.8-flash` | 0.05 |
| `step-5` | 0.38 |

约定：`0` = 明确免费，`null` = 未知（界面显示 `—`），两者不能混用。限时活动价
会变，表里只是抓取时的快照；`item_id` 只用于面板展示，不参与 `/chat/completion`
请求体，所以没有落进目录。

思考档位同样按模型区分（`constants.MODEL_REASONING`）：GLM 5.4 / 5.3 / 5.3 Flash
只认 `3 / 5 / 7`，Qwen 4 Max / 3.8 Max / 3.8 Flash 只认 `3 / 5 / 6`，Auto 与豆包
2.1 Lite 支持 `8`，其余多为 `3~7`；默认档除 Auto / Lite 是 8 外都是 5。
数字与客户端显示名的对应是固定且全模型一致的：3 低 / 4 中 / 5 高 / 6 极高 /
7 最高 / 8 自动；调用方传中文名或 `low|medium|high|xhigh|max` 也会先翻成数字
再按模型校验。

---

## 15. WPS 灵犀（Lingxi）

原生实现，包在 `server/platforms/lingxi/`，不引入第三方运行时。灵犀没有开放
平台 API，协议事实来自其桌面客户端自己使用的私有 **app-server** 接口，核对
自两份社区实现（均 MIT）：`xinstart-1/dsh-connect-lingxi`（含
`docs/PROTOCOL.md` 与逐字段抓包）与 `xfyang728/dsh-router-wpslingxi`。

### 15.1 凭据与导入

凭证是**网页 Cookie**，登录态字段是 `wps_sid`（导入时校验，缺了直接 400）。
没有 OAuth、没有 refresh token；Cookie 失效只能重新登录网页版再抓一次，所以
`refresh_account` 做的是「拿 Cookie 探一次活」，不是续期。

- uid 由 `wps_sid` 派生，前缀 `lx_`；同一份登录态重复导入覆盖同一条账号。
- 面板「手工导入」支持整段 Cookie、`Cookie:` 前缀、以及只粘 `wps_sid` 的值
  （后端正回键名）。没有扫码登录。
- Cookie 明文只落盘（`data/platforms/lingxi/accounts/<uid>.json`，文件锁 + 原子
  替换 + 0600），接口只回摘要与尾部 6 位。
- 请求头里的客户端指纹三件套 `x-kso-app-name` / `x-kso-app-version` /
  `x-kso-device-id` 由适配器补齐；设备号默认由 Cookie 稳定派生
  （`constants.device_id_for`），同一账号不会每次换一台设备。
- `User-Agent` 用桌面端改写后的 Chromium UA
  （`… Lingxi Claw/<版本> Chrome/144… Electron/40… Safari/537.36`），
  版本与 `x-kso-app-version` 同步，而不是裸 Chrome UA —— 部分接口据此识别桌面端。

### 15.2 对话协议：三步握手

一次对话是三次 HTTP 请求，全部带同一份 Cookie：

1. `POST /api/aioffice/v1/cowork/sessions` 建会话，取 `data.session_id`；
2. `POST /api/public/v1/credits/runs` 领 run，取 `data.run_id` / `group_id`；
   `client_request_id` 是上游的幂等键——同一个值重复提交会回 409，本端按
   毫秒时间戳单调递增生成，保证并发下不重复；
3. `POST /api/public/v1/agent-runtime/chat/completions`（OpenAI 形状请求体）。

部分账号的会话只在 `lingxi.kdocs.cn` 有效，建会话 / 领 run 按「主站 → 登录域」
两个基址都试；**401 立即上抛**，不换基址也不重试。

**run 每轮新建，会话按对话缓存 1 小时**（`constants.RUN_TTL_SECONDS`）：run
是上游的计费单元，同一个 run 只接受一次对话——复用 / 并发共用会让第二次请求回
`409 {"code":"ResourceConflict","message":"资源已存在"}`。会话按「账号 + 设备 +
模型 + 会话键」缓存（保住 prompt cache 亲和），同一会话同一时刻只给一个在途
请求用（并发时另开一个，流关闭 / 客户端断开即释放）。会话失效（404 且文案含
run / 会话 / 过期 / not found / 不存在）或资源冲突（409）时丢缓存重建一次再试，
且**不冷却账号**——那是瞬时冲突，不是账号问题。开实扣积分后会话口径按模式变
（见 §15.6），run 仍然每轮新建。对话头另带 `Accept: text/event-stream` /
`X-Client-Type` / `X-Client-Lang` / `X-Client-Language`（新老 app-server 各取
其一，两个都发）/ `X-Cc-Session-ID` / `X-Cc-Run-ID` / `X-Request-Id`，Cookie 有
`copilot_server_branch` 时再带 `X-Cc-Region`。

请求体本身是 OpenAI 形状，但实测有几条硬约束（`chat.build_body`）：

- `content` **只能是字符串**：分段数组（`[{type:"text",text}]`）任何角色都
  400 `InvalidArgument`，逐条展平；`developer` 角色换成 `system`。
- `tool_choice` **只能是字符串**：对象形式（指定具体函数）同样 400，降级成
  `required` / `auto`；`tools[].function.strict` 原样保留。
- 工具参数 schema 只认朴素 JSON Schema：`anyOf` / `oneOf` / `allOf` / `not` /
  `const` / `$ref` 会让整轮对话回 `AIError：AI服务异常`（HTTP 200 错误帧，
  usage 全 0）；`type` 写成数组回 400 `InvalidArgument`；节点缺 `type` 也回
  `AIError`。出站前压平组合关键字、解析 `$ref`、`const` 转 `enum`、`type`
  数组取单值、缺 `type` 按结构补全，同时按 RE2 口径清洗 `pattern`
  （`platforms/toolschema.py`）。

另外 `max_tokens` 要写进 `base_llm_arguments.max_tokens`，`reasoning_effort`
同时写顶层与 `llm_arguments.reasoning_effort`（只写一处上游行为不稳定）。

### 15.3 SSE 翻译

上游与 OpenAI 有几处本质差异（`chat.StreamTranslator`）：

| 上游 | 处理 |
| --- | --- |
| `choices[].text` | 正文增量 → `delta.content`（新版帧也可能放在 `choices[].delta.content`，两种都认） |
| `choices[].reasoning_content` | 同层思考内容 → `delta.reasoning_content` |
| `choices[].tool_calls` | 同层工具调用；按 `index` 聚合 `function.arguments` |
| `finish_reason` | 唯一的结束标记；**没有** `[DONE]`，收尾帧由 `finish()` 统一发 |
| `usage.total_tokens` | 上游给的是**上下文大小**，必须 `prompt + completion` 重算 |

流结束前没见到 `finish_reason` → `truncated_stream`（502）；一条正文都没有 →
非流式 `empty_response`（502），流式补一段「(空响应)」再正常收尾。

`code !== "Success"` 与审核拦截都是**流内错误**：翻成 `StreamError` 后继续抛，
让 `openai_sse` 补错误帧并记 502。审核判定只看 `code` / `message` / `msg` /
`errmsg` / `error_msg` / `error` / `detail` / `reason` 等诊断字段（以及顶层的
纯字符串 `data`），**不看模型正文**——正文里出现 `sensitive` 这种普通英文词
曾被误判成审核拦截。

`AIError` / `AI服务异常`（usage 全 0、choices 空）是上游 AI 网关的兜底拒绝，
模型没有开始生成。最常见的是工具 schema 写法不被支持，或输入超过模型上下文
（上游不会报「太长」，同一帧）。本仓不裁剪历史，只按 messages + tools 粗估
prompt token（中文 ≈1.9 字符/token、英文 ≈4.5 字符/token），接近 1M 上限时
在错误文案里提示新开会话或清理历史。

### 15.4 模型目录

在线目录是 `GET /api/aioffice/v1/sessions/plans`，`plans[]`（Pro / Max 模式）
在前、`models[]` 在后，顺序必须保持；有 `reasoning_efforts` 才算思考模型，
`max_new_tokens` 是输出上限，倍率里的全角 / 日文波浪线统一成 ASCII，徽标字段
叫 `tag`，介绍字段叫 `intro`（`desc` 常为空）。`default` 映射到
`deepseek-v4.1-flash`，并剥掉 `wps-lingxi/` / `lingxi/` 前缀。

读不到目录（未登录 / 接口失败）时回退 `constants.DEFAULT_MODELS`（逐字段抄自
一次真实响应，2026-11-10）。目录缓存与刷退避走 `catalog_ttl` /
`catalog_retry_ttl` / `catalog_timeout`。

### 15.5 签到与余额

- 签到 = 任务中心的 `daily_check_in`：先 `GET /api/public/v1/tasks` 找任务与
  可用日期（优先北京时间今天，否则第一个 `available`），再
  `POST /api/public/v1/tasks/daily_check_in/claim[?date=YYYY-MM-DD]`。
  `result == "ok" || "Success"` 或缺失按成功；「已领取 / 已签到」按 `already`
  处理而不是失败（否则用户会以为签到坏了）。
- 余额 = `GET /api/public/v1/credits/balance`：优先 `data.total_balance`，
  否则 `data.balance`；赠送批次取 `data.bonus_credits` 或
  `data.bonus_summary.items`，无时区的时间串按北京时间（`+08:00`）解析；
  15 天内到期的批次汇总成 `expiring`，`credits()` 一并给出到期明细。
- 探活 = `GET /api/public/v1/account/profile`：200 且 `result` 不是
  `UserUnauthorized` → `ok`，顺带取昵称。
- 任务面板（§4.1）：`GET /api/public/v1/tasks` 只读；`claimable` 由
  `POST /tasks/{key}/claim` 代领。邀请接口四个：`referral/activity` /
  `referral/code` / `referral/summary` / `referral/bind`，都要
  `X-Open-Position: invite_rewards`，返回 `{v7code, result, data}` 信封；
  `bind` body `{referral_code, source:"manual"}`。兑换权益走
  `POST /tasks/gift_card/redeem`（body `{code}`，`data.granted` 判成功）。
  签到日历实际下发 `{day, status}`，`parse_tasks` 同时保留 `day` 与 `date`。

### 15.6 每请求实扣积分（`credit_meter`）

设置页「实扣积分模式」与 Trae 同形（`''` / `delta` / `detail`），默认值跟随
`TF_LINGXI_CREDIT_METER`。**灵犀与 Trae 有一个关键差别**：上游只在网关上报了
run 生命周期（`running → completed`）后才结算，不上报的 run 永远不扣费。所以
对灵犀来说，这个开关同时决定「是否计费」：

| 取值 | 生命周期 | 实际扣费 | 取回本次金额的方式 |
| --- | --- | --- | --- |
| `''`（默认） | 不上报 | **不扣费**（旧行为） | 不取，日志 `credit` 为 NULL |
| `detail` | 每轮新会话 + 新 run，上报 `running` / `completed` | **扣** | 按 `session_id` 查上游流水 |
| `delta` | 同上，但会话复用 | **扣** | 账户累计消耗前后相减 |

> 打开任一非空档位 = 与桌面客户端一样真实消耗智点。不想扣费就保持 `''`。

实现要点（`adapter._meter_*`、`client.report_status`、`settle.py`）：

- 发对话前 `PUT /api/public/v1/sessions/{session_id}/execution_status`，body
  `{group_id, status:"running", run_token, session_type:"cowork_client",
  lease_seconds:90}`；成功收尾再报 `completed`（`terminal_reason: completed`），
  失败收尾报 `failed`。`completed` 是上游结算的**唯一触发点**，缺了就不扣费。
- `completed` 的上报**扛得住取消**：客户端断开会让请求作用域被取消，但这时
  上报会改用独立任务补发一次——否则这次对话白跑（上游不扣费，本端也查不到
  流水）。这与参考实现「必须用独立 context」的口径一致。
- 灵犀的账是**延迟归账**：对话结束后立刻查余额 / 流水通常是 0，真实记录要过
  几分钟才出现。所以收尾**不等待**（否则 SSE 会挂几分钟），而是注册一个后台
  探针（20s / 40s / 60s / 120s / 180s / 300s，共约 12 分钟）：
  - `detail`：`GET /api/public/v1/credits/transaction/expense?session_id=…`，
    会话是本次请求专用的，负数 `amount` 即这次实付；并发安全。
  - `delta`：先记账户累计消耗基线，结算后再查一次求增量。并发时新请求会让
    旧窗口主动放弃（宁少勿重）；**因为延迟归账，这一档多数拿不到值**，只作
    兼容保留，优先用 `detail`。
- 查到后一次性补齐三处口径：`request_logs.credit`（日志页）、`usage_daily` /
  `usage_hourly`（统计页）、`api_keys.used_credit`（密钥积分额度）。补记按**请求
  发生那天**回填统计行（跨午夜的请求不会算到新的一天）；密钥的**每日**额度
  只在请求发生在今天时才动 —— 跨午夜的补记只进总额，否则会把今天的额度改
  写成昨天、等于凭空清零。窗口内始终查不到就保持 NULL（界面显示「—」），
  **绝不写估算值**。
- 未结算的探针只在内存里：进程重启会丢掉它们，那些请求的 `credit` 继续为空。
  丢的只是展示值，上游自己的账不受影响。

### 15.7 账号调度

与 DuMate / Discovery 同一套 `_NATIVE_POOL`：权重 SWRR + LRU、会话亲和
（`session_affinity`）、单账号并发闸门、`max_accounts_try` 换号、
`cooldown_429` / `cooldown_5xx` 冷却。**401 只换号、不冷却**；`min_credits`
不适用于灵犀（没有保底积分选号实现），设置页也不会露出该字段。

### 15.8 有意不跟

- **群聊任务**：`try_group_chat` 需要 WebSocket（`completions/ws`）+ 建群 /
  解散，本轮只做普通对话与每日签到。
- **一次性任务的自动完成**：专家模式 / 客户端任务需要用户在客户端产生行为，
  本端只展示并代领已经 `claimable` 的奖励，不代做。
- **图片输入**：`content` 只接受字符串，分段里的图片会被丢弃（日志记数量），
  模型条目仍如实标 `attachment` 供界面展示。
- **扫码登录**：见 §15.1。

---

## 16. 商汤小浣熊（Raccoon）

原生实现，包在 `server/platforms/raccoon/`，不引入第三方运行时，也没有 vendor
任何参考仓源码。小浣熊（`xiaohuanxiong.com`，商汤「办公小浣熊」）没有开放平台
API，协议事实来自其网页 / 桌面客户端共用的私有后端，核对自四份社区实现：
`haoxinyu1/xiaohuanxiong2api`（协议主体，Go）、
`flying-dragon-ai/pi-provider-xhx`（v1 / v2 差异、OAuth、思考档位）、
`zhlcba/dsh-raccoon-connect`（实测头、目录、对话、刷新、识图、风控）与
`RobbsLuo/Coding2API`（网页 JWT 交叉核对）。此后又按本机安装版 **1.3.3**
（asar 解包 + 真机日志）、**1.3.8**、**1.3.9**（asar 解包 + 只读真机探测）逐版
复核目录解析、展示 / 计费字段、领取校验与请求头族；协议本身各版一致，客户端
版本头随之更新为 `v1.3.9`。取用范围与「有意不跟」见
`docs/reference/raccoon-ref.txt`。

### 16.1 凭据与导入

凭证（网页版）是**两个 JWT**：access token（约 3 小时）与 refresh token（约
30 天）。安装版桌面客户端反过来**只有 access token**（约 30 天，没有 refresh），
按「仅 access」账号使用。refresh token 是**一次性轮换**的——上游换发后旧的
立即作废，所以刷新成功必须**先原子落盘再使用**（§16.2）。

- uid 派生优先读 JWT 里的 `user_id` / `userId` / `uid` / `userID` / `sub`，
  前缀 `rc_`；拿不到才退回凭证哈希。**不能用 refresh token 哈希**：它每次
  轮换都会变，会把同一个账号拆成多条。
- 面板「手工导入」接受裸 JWT、`Bearer` 前缀、整段 Cookie（里面的 `xhx_token`
  / `access_token` 会被抽出来），也支持 `{account: {...}}` 与扁平对象两种形状。
  导入阶段**不联网**，首次刷新 / 探活发生在 `refresh_account` 或第一次对话时。
- **本机客户端一键导入**：优先只读
  `%USERPROFILE%\.office-raccoon\agent\config\auth.json`（安装版 1.2.x），
  兼容旧版 `%USERPROFILE%\.box-agent\config\auth.json`；
  `RACCOON_DESKTOP_CONFIG_DIR` / `BOX_AGENT_CONFIG_DIR` 可覆盖。兼容嵌套
  `auth` / `tokens` 与 `token` / `auth_token` 作为 access 别名；不回写客户端。
  安装版只有 `access_token`（JWT 约 30 天）、没有 refresh，按「仅 access」
  账号使用。设备号从 `%APPDATA%\office-raccoon\desktop-device-identity.json`
  的 `clientDeviceId` 带出，桌面端请求的 `X-Client-Device-ID` 用它。
  `import_from_desktop` 因此存在，「从本机导入」入口会出现。
- 凭据明文只落盘（`data/platforms/raccoon/accounts/<uid>.json`，文件锁 +
  原子替换 + 0600），接口只回摘要与 `has_token` / `has_refresh_token`。
- 请求头默认只带 `Content-Type` / `Accept` / `User-Agent`（Chrome 131
  Windows）/ `X-Org-Code`（个人版空）/ `X-Raccoon-Language: zh`，少带指纹；
  桌面端专用接口（每日积分触发、显式领取）另补 `X-Client-Platform` /
  `X-Client-Version`（`v1.3.9`，与安装版 1.3.9 对齐）/ `X-Client-Device-ID`。
  模型目录是主进程请求，1.3.3 只带 `Authorization` + `X-Org-Code`，本仓同样
  不带 `X-Client-*`（多带浏览器 UA / `X-Raccoon-Language` 实测无害）。
  **对话是另一套头**（由 box-agent-runtime 的 OpenAI SDK 拼），带
  `x-client-name=@raccoon/office-desktop` / `x-client-platform=
  desktop-windows-x64` / `x-client-channel=official`，见 §16.3。两套不合并。

### 16.2 令牌轮换

`_token_for` 是唯一的取 token 入口：

- 内存缓存 access token 过期时刻（`exp`），按 5 分钟余量提前刷新；refresh
  token 永远以磁盘为准，因为它一次性、轮换后内存副本立刻过期。
- 刷新由**账号级锁**串行，避免并发请求拿同一个旧 refresh 去换两次。
- `POST /api/web/auth/v1/refresh`，body 只有 `{"refresh_token":"<jwt>"}`，
  不带 `Authorization`。响应 `{code:0,data:{access_token,refresh_token}}`；
  上游可能不回 `refresh_token`，此时沿用旧值。
- **先落盘再使用**：把新 access / refresh 与到期时间写回账号文件成功后才更新
  内存并返回。进程崩在中间时，至少新的 refresh 已在文件里，不会把账号永久
  踢下线。
- 刷新失败（非 401）先冷却一段时间（`REFRESH_FAIL_COOLDOWN`），避免上游抖动
  时每个请求都去轮换一次性 token、放大丢链窗口；401 则标记登录失效。

巡检（§6.2）看的是 **refresh token 的到期时间**，不是 access：access 只有约
3 小时且由 `_token_for` 按需换，拿它当判据会每小时轮换一遍一次性 refresh。

### 16.3 对话协议与端点降级

对话是标准 OpenAI Chat Completions 形状，路径 `POST /api/web/llm/v2/chat/completions`
（v1 同路径在 `/llm/v1`）。流式是真增量 SSE，末尾 `data: [DONE]`，思考在
`choices[].delta.reasoning_content`；非流式在 `choices[0].message`。

参考实现与真机抓包共同确认的三条事实决定了降级策略：

| 端点 | 流式 | 非流式 |
| --- | --- | --- |
| v2 | 官方客户端路径，最完整；非官网客户端偶被风控 `429 code 200108` | 可用 |
| v1 | 实测报 `invalid upstream stream response` | 可用 |

- 客户端要流式：先走 v2 流式；非鉴权类失败（401/402/403 除外）退回 v1
  **非流式**，再由 `synthesize_stream` 合成 OpenAI chunk——客户端仍然拿到 SSE，
  只是正文一次性到达。
- 非流式请求：先 v2、失败再 v1，不合成。
- **未知模型**：上游会**静默回落默认模型并返回 200**。所以本地先按目录校验
  （`_ensure_known_model`：缓存为空 / 过期时先补拉一次在线目录，见 §16.4），
  并在首帧比对上游回显的 `model`：不一致判 `model_fallback`（502），绝不把
  「默认模型的回答」当成用户请求的模型。
- 请求体归一（`chat_body`）：`reasoning_effort` 只做半套校验（垃圾值也可能
  200），默认剥离；控制思考用 `raccoon_thinking`；`verbose: true` 是官方
  客户端会带的字段；`max_tokens` 缺省补 16384（太小会得到「只有思考没有
  正文」），客户端只发 OpenAI 新字段 `max_completion_tokens` 时沿用它的预算。
- **响应信封兼容**：完成对象正常在根上；有的账号 / 网关会再包一层
  `data`（偶尔是 JSON 字符串），根上取不到 `choices` 时再看 `data` / `result`，
  命中就把外层 `id` / `model` 补回去。都没有才按 502 报错，并把上游返回的
  摘要写进错误里——不要退化成一句无从查起的「缺少 choices」。

### 16.4 模型目录

在线目录是 `GET /api/web/llm/v2/model_catalog`，口径对齐安装版 **1.3.3** 的
`normalizeLocalAgentRoutingCatalog`（`localAgentModelRoutingCore.js`）与
`hostedModelPresentation`（1.3.8 / 1.3.9 逐条复核，解析与字段已无变化）：

- 要求 `code === 0`；取 `data.categories` 里**第一条** `type === "chat"` 的
  分类，只解析它的 `models[]`。**没有 chat 分类就没有目录**（返回空表）。早先
  「平铺所有 `categories[].models[]`」的宽松口径已废弃：非 chat 分类里的条目
  不是可对话模型，混进来会让未知模型校验放行不该放行的名字。同名模型首次
  出现者胜；`raccoon-work` 是应用内建 agent 路由位，跳过。
- `visible === false` 的条目**仍在目录里、仍可调用**，只影响客户端 UI 是否
  展示。1.3.2 快照里 3 条 `raccoon-*` 就属于这种，且都在 chat 分类内，所以
  改成 chat-only 不会丢掉任何可调用模型。
- 字段：id 取 `model_name`（字符串原样用）否则 `name`；`name` / `description`
  （短名）/ `display_description`（长卖点）都做 trim，界面用短名作标题、长句
  作副标题；`ability_level` 正整数、缺省 1；`context_window` **先看
  `params.context_window`，缺失才看顶层**；`max_tokens` **只认
  `params.max_tokens`**；`tags` 按 `normalizeModelTags` 归一（trim + 小写 +
  去重，`image` / `image-understanding` → `vision`，丢空 / 超 64 字符 / 含
  控制字符的项，上限 32 条）。
- 计费展示字段：`billing_multiplier` / `billing_effective_multiplier` /
  `points_multiplier` 只认有限非负数字；`billing_status` 只认 `normal` /
  `discount` / `limited_free`，另有 `billing_status_note` 与
  `billing_discounts[]`（`name` 为空或 `multiplier` 非正数的项丢弃）。
  `billing_effective_multiplier=0` 为限免（`free` 优先看它，其次看 `raw.free`）。
- 思考：`params.raccoon_thinking`（`supported` / `can_disable` /
  `display_levels[].value` / `default_level`），上游思考字段同名。档位不是
  统一五档：`raccoon-*` / `sn-minimax-m4` 是 1~5 五档且不可关
  （`can_disable=false`）；`sn-glm-5-3` / `sn-glm-5-3-flash` /
  `sn-kimi-k3-1-pro` 只有 1/3/5 三档；`sn-sensenova-6-9-flash` /
  `sn-qwen4-max` / `sn-deepseek-v4-1-flash-1017` 默认 `off`（可关）；
  `sn-sensenova-6-8-flash-lite` 是 1/2/4/5 四档。1.3.3 对 `display_levels`
  的 `label` 有严格校验，本仓**有意不跟**（内置快照没有 label，照抄会丢掉
  全部档位），仍输出内部形状 `{supported, can_disable, levels,
  default_level}`。
- **识图标签不可靠**：`sn-glm-5-3` 标 vision 实际丢图；`sn-glm-5-3-flash` /
  `sn-deepseek-v4-1-flash` 无标签却能识图。已实测模型以
  `constants.MEASURED_VISION` 为准，未测过才回退标签；只作展示参考，不用它
  决定是否接受图片（1.3.3 的 `hostedModelImageInput` 直接看标签，本仓有意不跟）。
  模型改名后结论跟着新 id 走
  （`sn-kimi-k3` → `sn-kimi-k3-1-pro`、`sn-deepseek-v4-1-flash` →
  `sn-deepseek-v4-1-flash-1017`），旧 id 留在表里给过期缓存用。1.3.2 的目录
  标签已经和实测对齐（`sn-glm-5-3` 不再标 vision，其他视觉模型都带 vision），
  表仍保留：旧缓存 / 上游回滚可能重新给出错标签。

目录请求本身（1.3.3 `hostedModels.js`，1.3.9 复核不变）：超时 10s，**只有超时**
重试一次（间隔 500ms），其它网络错误直接失败；HTTP 401 时用同一账号强制刷新
一次 access token 再试（`_live_models` 只在账号有 refresh token 时才重试）。
客户端在 401 / 403 时会清掉**本账号**那份目录缓存；本仓的目录缓存是多账号
共用的全局缓存，单个账号被拒（例如没有模型服务权限）不代表缓存过期，所以
**不清**，只记下这次失败用于未知模型的判定。`!response.ok` 直接抛错，解析
返回 null 时按「内置模型目录暂不可用」处理。

读不到目录时回退 `constants.DEFAULT_MODELS`：**2026-12-14 安装版 1.3.2 的 11
条真机快照**（1.3.3 / 1.3.8 / 1.3.9 复核时都没能重新抓真机目录——本机账号
没有模型服务权限，目录恒回 403 `200114`，所以兜底仍是这份），含三条
`visible=false` 的内建 agent 路由位（`raccoon-090dd3` / `raccoon-19b265` /
`raccoon-405a1c`，仍可调用）与客户端 `config.yaml` 当前的默认模型
`sn-deepseek-v4-1-flash-1017`。已下线 / 已改名的 `sn-deepseek-v4-pro`、
`sn-kimi-k3`、`sn-deepseek-v4-1-flash` 不再写进兜底。
`sn-sensenova-6-8-flash-lite` 的上下文 / 输出上限按真机是 262144 / 65536，
`sn-minimax-m4` 输出 262144。目录缓存与刷退避走 `catalog_ttl` /
`catalog_retry_ttl` / `catalog_timeout`。

**冷启动模型校验**：本地校验按目录拒绝未知模型，但缓存为空时兜底目录只有
这 11 条固定模型。发送对话前若模型不在已知清单里，先按 `catalog_retry_ttl`
冷却地拉一次在线目录再判——否则客户端默认名（`raccoon-090dd3`）和目录里的
新模型会被本地误判成「小浣熊没有模型」。拉不到目录才按缓存结论拒绝，不盲目
放行未知模型（上游会静默回落默认模型）。

### 16.5 签到与积分

积分口径：每笔请求扣 1 积分（与 token 无关），每日 00:00 发 300 分（7 天
有效）。

- 余额 = `GET /api/web/points/v1/balance` →
  `data.{available_points,daily_points,monthly_points,reward_points,topup_points}`
  （数字或字符串，统一转数值）。1.3.9 真机的 `data` 还多了
  `total_chargeable_points`（可计费总额，个人账号等于 `available_points`）、
  `enterprise_topup_points`（企业共享充值分）、`enterprise_reserved` /
  `topup_frozen`（充值池冻结）、`owner_type`（个人是 `users`）/ `owner_id`；
  这些字段原样透传，**主余额仍以 `available_points` 为准**。
  `credits()` 返回 `credits` / `remain` / `daily_points` / `monthly_points` 等，
  默认 60 秒缓存。
- 明细 = `GET /api/web/points/v2/bills?paging.limit=&type=income[&cursor=]`
  （官方客户端 1.3.2 起走 v2 + cursor，1.3.3 不变；v1 `.../points/v1/bills`
  仍可用、字段相同，本仓 v2 优先、404/405 才退回 v1），列表在 `data.items[]`，
  字段 `bill_id/client_type/event_name/biz_type/points/created_at`，发放条目另有
  `grant_at` / `expire_at`；`type=income` 只看发放。签到与到期明细都用它。
  游标与翻页按 1.3.3 `getBills` 兜底：`cursor` 依次取
  `data.next_cursor` / `data.cursor` / `data.paging.next_cursor` /
  `data.paging.cursor`，`has_more = (data.has_more ?? data.paging.has_more ??
  !!cursor) && !!cursor`（没有游标就不能翻页）；`client.bills_page` 返回
  `{items, cursor, has_more}`，`client.bills` 仍只回 `items` 列表兼容旧调用方。
- **到期明细**：每日 `daily_grant` 300 分带 `expire_at`（`grant_at` + 168h
  - 1s，即北京时间第 7 天 23:59:59）；登录奖励 / 新人礼包等 `reward_grant`
  没有 `expire_at`，不过期。`daily_points` 是会过期那一池的剩余数，与发放总额的差值就是已消耗
  部分；按最早到期先扣（FIFO）后得到每个到期时刻真正还能花的金额，写进
  `credits()` 的 `expires` / `next_expire_at`。
- **每日积分入口**：1.3.0 起有三条路径，签到仍然先走登录发放，再按
  `daily_point_claim` 决定要不要显式领取，最后用账单核对。
  - **登录发放（老链路，仍是首选）**：`POST /api/web/desktop/v1/login/points/grant`
    （响应 `data.{granted,popup}`）+ `GET /api/web/office/v3/setting_info`
    （响应 `data.point_grant_popups` / `data.point_grant_toast`）。1.2.x 个人版
    上 grant 恒回 `granted=false`、不发放，真正懒发放的是 setting_info；真机
    2026-12-07 / 2026-12-10 都是读完 setting_info 后立刻入账 300 分，已发过时
    连读是空数组且余额不变，幂等。
  - **显式领取（1.3.0 新增）**：`setting_info` 回
    `data.daily_point_claim={enabled,status,points,business_date}`，只有
    `enabled===true && status==="claimable"` 才表示今天还没领；`claimed` 是已领
    （登录发放或显式领取都算），`enabled=false` 只是没有这个入口，**不能**当成
    「今天没发」。`business_date_timestamp` 是这份状态**属于哪一天**（客户端用它
    做 localStorage 每日去重键），宽限窗口里指向昨天的遗留状态不参与今天的判定。
    真要领取需先 `POST /api/web/points/v2/daily-claim/prepare`
    拿 `claim_token`，再带阿里云滑块产出的 `captcha_param` 调
    `POST /api/web/points/v2/daily-claim`（成功回
    `{status:"claimed",granted_points,available_points,expire_at}`）。1.3.3
    的客户端对两次调用都做严格校验：prepare 要求 `claim_token` 非空且 `points`
    是有限数字；claim 要求 `status==="claimed"` 且 `granted_points` /
    `available_points` **都是有限数字**（字符串 / null / NaN 不算），否则按
    「结果未确认」重试。本仓同口径——任一条件不满足就 502 `bad_upstream`，
    宁可报错也不记账。滑块在无头环境拿不到，所以只在拿到验证码时才尝试——
    来源是签到接口的
    `body.captcha_param`，或账号上预存的 `captchaParam`（人工逃生口）。预存的
    验证码是一次性的，领取成功 / 1000201 / 1000206 后立刻清空。没有验证码就
    如实提示「需要客户端人工领取」，**不空打**上游（空值会回 `1000208`
    `claim_busy`，既拿不到分还多一次失败记录）。客户端错误表只有
    1000201~1000207：`1000204 already_claimed` 当「今天已领」处理；
    `1000206 failed` 是验证码已过、业务侧失败，提示「稍后重试」而不是让用户再滑
    一次；服务端另可能回 `1000208 claim_busy`（并发领取），映射成 503 可重试。
    显式带 `captcha_param` 的调用会跳过「今日已签」缓存，保证用户过完滑块后真的
    打一次领取。
  - **账单核对**：`checkin` 先打 grant、没发分再读 setting_info，然后查
    `bills(type=income)`（官方客户端 1.3.2 起走 `points/v2/bills` + cursor，
    1.3.3 不变；本仓 v2 优先、404/405 才退回 v1），
    **只认 `biz_type=daily_grant`** 且
    `points > 0` 的条目：`reward_grant`（登录奖励 / 新人礼包）与
    `daily_makeup:*`（补签）都不是当天签到，不能算。归属日优先 `grant_at`
    （每日积分固定为当天 00:00），缺字段才退回 `created_at`。01:30 前（凌晨
    宽限）**今天与前一天都算**：今天
    已有到账就只算今天，今天为 0 才退回前一天——旧实现把目标日期整体改成前一天，
    会漏掉今天 00:00 刚发的分（真机 2026-12-01 的 `daily_grant` 就是
    `created_at=00:00:00`），凌晨签到因此误报「今天还没有积分到账」。
    **同一笔发放只记一次收入**：上游在当天第一次登录时就发好了那 300 分，
    每日 09:00 跑签到时上游已回 `granted=false`——旧口径把它一律记 0，于是
    小浣熊的每日积分在收支里从来不出现，看着像「签到没完成」。现在按**发放日**
    记一次：发放日已在账上就记 0，同一天再点不重复入账。连签天数用同一批
    `daily_grant` 按自然日回溯；今天已经成功过的账号直接复用上次结果，不再打
    上游。领取 / 账单返回 401 时强制轮换一次 access token 重试。
- **签到失败会区分两种原因**：每日积分只在**当天第一次网页登录**时补发。
  「今天没到账」既可能是上游还没发（等一会就好），也可能是这个会话已经不被
  上游信任（再点多少次都不会发，必须去网页重新登录后重新导入）。签到失败时
  读一次会话状态（`GET /api/web/auth/v1/user_info`）把两者分开：会话绑在
  另一台设备上时提示「需在网页端重新登录后重新导入凭据」，读不到会话状态
  时保持中性提示，不误导用户。1.3.0 的 `claimable` / `claimed` 两种情况不再
  提示「去登录客户端」：前者是「需要客户端点领取并过验证码」，后者是「已领但
  账单尚未入账（稍后重试）」。
- **排查用抓包**：设 `WB_RACCOON_DUMP_DIR=<目录>` 会把上游请求（方法 / URL /
  请求体）与响应（状态码 / 响应体）、以及对话原始 SSE 落盘；**不写任何请求头
  或凭据**（Authorization / Bearer token 不会进文件）。默认关闭，单文件超过
  4 MB 截断，与 `WB_CODEARTS_DUMP_DIR` 同一套开关思路。对话内容会进文件，用完
  自行清理。

### 16.6 账号调度

与 DuMate / Discovery / 灵犀同一套 `_NATIVE_POOL`：权重 SWRR + LRU、会话
亲和（`session_affinity`）、单账号并发闸门、`max_accounts_try` 换号、
`cooldown_429` / `cooldown_5xx` 冷却。**401 只换号、不冷却**；账号并发默认 **1**
（官方桌面客户端一次只发一个请求；上游约 5 并发，第 6 个回
`429 user_model_rate_limited`），并加 `request_interval`（毫秒，默认 500）的
同账号请求发起间隔——间隔在**拿到并发名额之后**才等，否则排队请求会同时开跑。
账号级风控 `200108` 按 12h 冷却、`200109` 按 3h（换号 / 换模型 / 重登都无效）；
积分耗尽按 402 冻 10 分钟。`min_credits` / `credit_meter`
不适用：上游每请求扣固定 1 分，账单延迟归账，无法按本次对话精确计量。

**403「当前请求无权访问模型服务」不是登录失效，也不是限流**：1.3.9 真机上，
没有开通模型服务权限的账号拉模型目录恒回
`HTTP 403 + {"error":{"code":200114,"message":"当前请求无权访问模型服务"}}`，
而同一个账号读余额 / 用户信息 / 签到状态全都正常（200）。所以它**换号能解决
、重登和等待都没用**：本仓对它给独立的 `model_access_denied` 错误码，
**只换号、不冷却、不摘出号池**（标 401 会把好账号误摘掉，当 429 会去冷却一个
本来换个号就能用的账号）。所有账号都没权限时，把上游那句原样返回，
而不是笼统报「没有可用账号」。同一个原因也会影响模型名校验：目录拉不下来时
不再说成「小浣熊没有这个模型」，而是提示该账号没有模型服务权限。

**模型级限流与账号级风控要分开**：`user_model_rate_limited` 是账号×模型的频率
窗口（恢复中位约 25 分钟），不是封号。早先它落进「普通 429」分支、只冻 60 秒，
解冻即再撞同一窗口，表现为「账号频繁进入冷却」；之后改成按 `cooldown_model_rate`
（默认 25 分钟；`Retry-After` 优先）冷却，但最初写成**账号级** `coolingUntil`，
会把同账号的其它模型也一并摘掉。现在按 **(账号, 模型)** 单独记录在账号文件的
`modelCooling` 里（对外汇总成 `rate_limited_models`），只跳过被限流的那个模型，
账号仍可服务其它模型；所有账号对该模型都在限流期时返回 `429 model_rate_limited`
并带 `Retry-After`，不再误报 `no_account`。且**任何 429 都不再同账号回退 v1**——
v1 命中同一窗口，补打只会让请求翻倍、窗口更深。

### 16.7 有意不跟

- **网页 OAuth 扫码登录**：回环回调需要常驻回调端口，面板已有「手工导入 +
  本机客户端导入」两条路径。授权码换 token
  （`POST /auth/v1/login_with_authorization_code`）已记录协议，但本轮不接。
- **设备绑定 / 心跳**：`POST /auth/v1/devices_current_bind` 本身幂等（已绑回
  100002），但需要按账号持久化稳定的 `client_device_id` 并周期发心跳；本仓账号
  存储没有服务端 device id 字段，也没有调度器。需要绑定态时由用户在真机客户端
  登录一次再导入（导入会带出 `clientDeviceId`）。换 `client_device_id` 重绑才会
  回 `device_session_mismatch` 并把设备标 suspicious。
- **参考仓的 Go 运行时 / 账号池 / 面板**：选号 / 冷却 / 亲和全部按 token-farm
  口径。
- **按目录 vision 标签决定接受图片**：标签实测两个方向都错过。
- **1.3.3 思考档位的 label 严格校验**：`normalizeRaccoonThinking` 要求
  `display_levels` 每项带非空 `label`、索引严格递增且首项 `level_1`、末项
  `level_5`；本仓内置快照只有 `value`，照抄会让所有模型丢掉思考档位。本仓继续
  输出内部形状 `{supported, can_disable, levels, default_level}`，不引入 label。
- **目录的 `default_model` 字段**：1.3.3 会在 chat 分类上解析 `default_model`
  并归一成模型名，本仓只回模型列表，不暴露默认模型（默认模型由平台设置
  `DEFAULT_MODEL` 决定，属运行策略）。

---

## 17. 华为云 CodeArts 码道（CodeArts Agent）

原生实现，包在 `server/platforms/codearts/`，不引入第三方运行时（只用 httpx +
标准库），也没有 vendor 任何参考仓源码。CodeArts 码道没有开放平台 API，协议
事实来自官方 CodeArts Agent 插件（`resources/app/extensions/vscode-codebot`）与
真机抓包，核对自 `HITZY2002/codearts2api`（MIT，Go）。取用范围与「有意不跟」
见 `docs/reference/codearts-ref.txt`。

### 17.1 凭据与导入

一个账号是**一组绑定的凭据**，少一个都不完整：

| 字段 | 含义 |
| --- | --- |
| `accessKeyId` / `secretAccessKey` / `securityToken` | 华为云 STS 临时凭据，约 1 小时；`securityToken` 同时是对话的 `x-auth-token` |
| `refreshToken` | **一次性轮换**，每次刷新上游换发新的，旧的立即作废 |
| `dpopJwk` | DPoP 私钥（P-256，`{kty,crv,x,y,d}`）；refresh_token 与它**绑定** |
| `codeVerifier` | 登录时的 PKCE verifier，刷新时上游也要求带上 |
| `clientId` | 签发 refresh_token 的 OAuth client，默认 `codearts-snap` |

- refresh_token 与 **client_id + DPoP 私钥**三者绑定：换一个 client_id 刷新回
  `invalid client id`，换一把私钥回 `InvalidDPoPHeader`，都是终态失效，只能
  重新登录。所以 DPoP 私钥必须与 refresh token 一起持久化、长期复用。
- uid 派生优先 `user_id`，其次 `user_name`，最后凭证哈希；前缀 `ca_`。
  **不能用 refresh token 哈希**：它每次轮换都会变。
- 面板「网页登录」走 §17.2；「手工导入」接受本面板导出的账号文件、参考实现的
  `{user_id, refresh_token, credentials:{...}, dpop_private_key}`，以及抓包里
  抄的扁平字段，也接受 `{account: {...}}` 包装。导入阶段**不联网**，首次刷新 /
  探活发生在 `refresh_account` 或第一次对话时。
- 只有 STS 临时凭据也能导入：能用，但约 1 小时后需要重新导入（界面按
  `token_auto_refresh` 区分）。
- 凭据明文只落盘（`data/platforms/codearts/accounts/<uid>.json`，文件锁 +
  原子替换 + 0600），接口只回摘要与 `has_token` / `has_refresh_token` /
  `has_dpop_key`。

### 17.2 网页登录（OAuth2 PKCE + DPoP）

与官方插件一致（26.11.302 安装版 / 插件 26.11.300）：`client_id` =
`codearts-snap`（= `uri_scheme`，取自插件 `package.json` 的 `name`），
`plugin-name` = `snap_vscode`，`plugin-version` = `26.11.300`，
`code_challenge_method` 只认字符串 `SHA-256`（**不是**标准写法 `S256`）。

1. 生成 `ticket_id` / `secret`（各 16 字节 hex）、PKCE
   `(verifier, challenge)`（verifier 为 128 位 hex）、以及一把新的 DPoP 私钥；
2. 在 `127.0.0.1:<随机端口>` 起临时 HTTP 服务，回调路径 `/oauth/callback`
   （与 `redirect_uri`、授权页的 `auth_callback_url` 严格一致）；
3. 让用户打开 `{PortalHost}/authorize?...`；
4. Portal **两次**回调本机：第一次带 `secret` + `redirect`、不带 `code`（按 307
   跳去登录页）；第二次**只带 `code`**（实测 2026-09-16：
   `has_code=true has_secret=false has_redirect=false`）；
5. 用 `code` + 本机 `verifier` 调 STS `/v1/oauth2/tokens`（带 DPoP 头）换 STS
   临时凭据与 refresh_token。

第二次回调无法自证属于哪个会话，所以候选顺序是：`secret` 命中 → `ticket_id`
命中 → 全部活跃会话按创建时间**倒序**逐个试。授权码与 PKCE verifier 一对一，
用错只回 `STS5.1805` 且**不消耗**授权码，逐个试是安全的；带了 `secret` 却不
命中即放弃，不再往下猜。会话 TTL 15 分钟，同时挂起上限 8 个（每个占一个本机
端口 + 一条线程）。

远程部署时浏览器回不到服务器上的 `127.0.0.1`：面板兜底让用户把地址栏里的完整
链接粘回来（`submit_callback`），走同一套校验与兑换。

另外保留 ticket 通道（`GET {snap-manager}/v1/login/ticket?ticket_id=&secret=`），
**只在收到过 portal `secret` 的会话上跑**：否则并行轮询会抢在授权码之前存下一份
不含 refresh_token 的临时凭据，把账号变成「一小时后必须重新登录」。

### 17.3 请求签名与 DPoP

每个业务请求都要用 AK/SK 做一次华为云 `SDK-HMAC-SHA256` 签名（`signer.py`）：

- `SignedHeaders` = 请求里**全部**头的小写名排序拼接。因此 `maas_type` 必须在
  **签名前**加上（漏了上游按未签名头处理），`Chat-Id` / `Session-Id` 必须在
  **签名后**加（上游不校验它们）。
- `canonicalURI` 每段 percent-encode 且末尾补 `/`；`canonicalQuery` 按 key
  排序、同 key 按 value 排序后 `quote_plus`；`stringToSign` 是
  `"SDK-HMAC-SHA256\n" + X-Sdk-Date + "\n" + sha256hex(canonicalRequest)`。
- GET 空 body 的 payload hash 取 `sha256(b"")`；`Content-Length` **不**计入
  签名（客户端发送时才补）。

DPoP 证明（`dpop.py`，纯标准库 P-256）：JWT header 带
`{alg:"ES256", typ:"dpop+jwt", jwk:{kty,crv,x,y}}`，payload
`{htm:"POST", htu:<token 端点>, iat, jti}`；签名值是 `r||s` 各 32 字节
（**不是 DER**），低 S 归一化。私钥归一化校验 `d` 范围、点在曲线上、
`d·G == (x,y)`——三个条件都过才写进账号。

### 17.4 令牌轮换

`_token_for` 是唯一的取 token 入口：

- 内存缓存 STS 凭据的到期时刻，按 10 分钟余量提前刷新；refresh token 永远以
  磁盘为准，因为它一次性、轮换后内存副本立刻过期。
- 刷新由**账号级锁**串行，避免并发请求拿同一个旧 refresh 去换两次。
- `POST {STS_HOST}/v1/oauth2/tokens`（form-urlencoded + DPoP 头），
  `grant_type=refresh_token` + `client_id` + `code_verifier` + `refresh_token`。
- **先落盘再使用**：把新 AK/SK、security_token、refresh_token 与到期时间写回
  账号文件成功后才更新内存并返回。进程崩在中间时，新的 refresh 已在文件里，不会
  把账号永久踢下线。
- 终态失效判据：`invalid_grant` / `ExpiredRefreshToken` / `InvalidDPoPHeader` /
  `invalid client id` / 消息含 `has been used`。命中即标「登录已失效」并停用，
  不再重试。
- 非鉴权类刷新失败冷却 60 秒（`REFRESH_FAIL_COOLDOWN`），避免上游抖动时每个
  请求都去轮换一次性 token、放大丢链窗口。
- 刷新回了 200 却没有 STS 凭据：旧 refresh 可能已经轮换掉了，只剩重新登录一条
  路，**不能**把空凭据写进账号。

巡检（§6.2）看的是 **STS 凭据的 `expiredAt`**，阈值 10 分钟（与 `_token_for`
的余量一致）：凭据只有约 1 小时，按天判会让账号在两次巡检之间掉线；refresh
token 的寿命上游不回，无法当判据。

### 17.5 对话协议

对话是原生 OpenAI 形状：`POST /api/v2/chat/completions`。头里
`x-auth-token: <security_token>`（**同时**还要做 AK/SK 签名）、`x-snap-traceid`、
`X-Language: zh-cn`、`app-id: CodeAgent3.0`、`is_confidential: false`、
`Accept: text/event-stream`、`Chat-Id`、`Session-Id`；福利模型另加
`maas_type: benefit`。

- `chat_id` 必须 32 位 hex；`Session-Id` = `sha256("codearts-session:"+chatID)`
  取前 32 hex。
- **`chat_id` 按会话稳定复用**：上游每账号只有 3 个并发会话槽，槽位释放有
  延迟（实测 >15s）。每请求新开 `chat_id` 会让同一段对话的每一轮都占一个槽，
  几轮后串行请求也开始报 `TM.00001041`。适配器用会话键（`affinity_key`，
  来自 `prompt_cache_key` / 会话 id / 首条 user 消息）哈希成 32 hex
  （`client.chat_id_for`），同一对话跨轮复用；没有会话键时才随机。
- **排队已满时先等再重扫**：所有候选账号都回 `TM.00001041` 时，按
  `QUEUE_RETRY_DELAY` / `QUEUE_WAIT_ROUNDS` 有界等待后重试，而不是立刻 429；
  有其它账号可换时仍然先换号。单账号在途上限保持 ≤2（`max_in_flight`，默认 1）。
- **上游永远走流式**：客户端要非流式时在适配器本地聚合（`client.aggregate`），
  不向上游要 JSON。
- SSE 逐行 `data:` JSON（也兼容 `event:` + `data:`、裸 JSON 行）。
  `{"text": ...}` 是**累计全文**（替换语义），不能当增量透传——必须经
  `StreamTranslator` 重拼成 OpenAI chunk；`{"delta":{"content",
  "reasoning_content"}}` 才是增量；`event: reasoning` / `thinking` 追加思考；
  结束帧是 `{"text":"[DONE]"}` 或 `event: done|end|finish`。
- HTTP 200 里也可能内嵌业务错误（`error_code` 非 `"0"`）：`open_chat` 的
  preflight 在首个非 role-only 事件前把它抛成 HTTP 错误（role-only chunk 先
  缓存继续读，但模型 ID 类错误即使已见 role 也要抛）。
- 错误映射：429 / `tm.00001041` / `tpm` / 并发会话 → 429；
  `InferHub.002002009` / `not registered` / `4004.200` / `benefit not found` /
  `tm.000010051` / 无权调用该模型 → 400（模型或权限问题，不是账号故障）；
  `InferHub.001001005` / `request param is invalid` → 400；其余 → 502。
- **模型名大小写**：上游按注册名**精确匹配**（`GLM-5.2` 与 `glm-5.2` 不是
  同一个），客户端习惯写小写。适配器先做大小写归一 + 静态别名
  （`snap-chat` / `glm-5.2` → `GLM-5.2`），并在首次模型 ID 类错误时换一种拼写
  （全大写 / 全小写）重试一次，成功后记住这个拼写。
- **未知模型**：本地按目录校验（`_assert_known_model`）。校验只在**真发现过
  目录**时启用（`catalog.has_live_catalog()`）：冷启动只有种子，拿种子去判
  「未知」会把账号其实有的模型误拒成 400。
- **工具调用**按 OpenAI 增量转发：首帧带 `index` / `id` / `type` /
  `function.name`，后续帧只补 `function.arguments`；`finish_reason` 在
  `choices[0]` 里（不在 `delta` 里），为 `tool_calls` 时客户端才会执行工具。
  只把工具调用收进聚合结果、不发 delta，客户端会看到「正文结束、没有工具」，
  表现成回答突然中断。
- **排查用抓包**：设 `WB_CODEARTS_DUMP_DIR=<目录>` 会把积分接口响应、对话
  请求体（含提示词）与上游原始 SSE 落盘；只写请求体与响应，不写请求头，
  AK/SK 与 `x-auth-token` 不会进文件。默认关闭，单文件超过 8 MB 截断。

### 17.6 模型目录（三路合并，按账号）

目录是**按账号**的：福利是授予到账号的，所以缓存键是 `uid`，落库
`platforms.codearts.catalog`；对外给并集（福利标记取或），真正决定带不带
`maas_type` 头的仍是**选中的那个账号**（`is_benefit(uid, model)`）。

| 来源 | 端点 | 说明 |
| --- | --- | --- |
| agent-center | `GET /v1/agent-center/agents/useragents?offset=0&limit=100&status=1&is_primary_agent=true&is_system=0&agent_tag=CodeArts%20Doer%20for%20coding&is_codearts=true`（头带 `plugin-version`）→ `detail?agent_id=` | 取 `gpts.models`；默认 agent 口径与官方客户端一致（`agent_name=="CodeAgent"` 且 `alias.alias_zh_cn=="智能体"` 且 `show_in_ide`），退化 `is_primary_agent`，再退化首个 |
| 内置模型 | `GET /v1/model/builtin`（`Agent-Type: PromptCenter`） | `{builtinModels:[{model_id, model_name, model_desc, context_window, max_tokens}]}` |
| 限时福利 | `GET {BENEFIT_HOST}/api/v1/gateway/config` | `{error_code:"0000", result:{base_url, models:[...]}}`；返回的模型全部标 `benefit=True` |

- 某一路连续失败退避 5 分钟（`srcFail` / `noteSrcFail` / `srcBlocked` /
  `clearSrcFail`）；福利源失败时保留上一轮的福利标记（`keepBenefit`）——漏标
  就是漏头，宁可多带。
- 合并按小写 ID 去重、福利标记取或、参数更全者优先、按小写 ID 排序，保证
  `/v1/models` 刷新前后顺序一致。目录 TTL 1 小时；每个账号的目录是**整体
  替换**而非增补。
- **模型目录不自动领取福利**（参考实现的 `claimAuto` 默认 true）：领取是写
  操作，只允许在显式 `checkin` / 平台任务时执行。
- 读不到目录时回退 `constants.SEED_MODELS`（26.11 安装版 `/v1/model/builtin`
  实测的 9 个模型）；福利种子已清空：26.10 起「限时体验」模型已进内置模型表，
  客户端冷启动不再给它们带 `maas_type`。发现到福利网关的模型才标福利，
  来源失败时继续沿用上一轮标记。

### 17.7 签到与积分

三步走，都在 snap 根路径（不是 `/snap-manager`），头
`Content-Type` / `Agent-Type: PromptCenter` / `X-Language: zh-cn` /
`plugin-name` / `plugin-version` / `x-snap-traceid`，并做 AK/SK 签名：

1. `GET /v1/ops/delivery?channel=IDE` 查活动列表（只读）；
2. `POST /v1/ops/claim` `{campaignId, channel:"IDE",
   idempotentKey:"claim_<campaignId>_<benefitId|all>_<毫秒>"}`；
3. `POST /v1/ops/confirm` `{campaignId}`。

- 只领两类：`USER_LOGIN`（每日签到）与 `NEW_USER_REGISTER`（新用户），
  **按 `type` 识别、不写死活动 ID**（ID 会变：2026-11 每日签到是 34，
  新用户是 62；旧版是 1 / 4）。学生认证 `STUDENT_CERTIFIED` 需要人工认证，
  一律跳过。
- 2026-11 实测每日签到是活动 34「每日签到领50积分」：`benefitAmount` /
  `pendingTotalAmount` 都是 50，`status=ELIGIBLE` 且 `claimable=true` 才
  claim，claim 成功后立刻 confirm。`CONFIRMED` / `CONSUMED` 按「今日已领」
  处理，不再 claim。
- `triggerMode=AUTO_GRANT` 的活动（新用户注册 300 积分）由上游自动入账，
  不 claim、不 confirm；只回报「已自动发放」。
- `benefitUnit` 非空且非 `CREDIT` 跳过；按 `extra.startTime` / `endTime`
  （RFC3339Nano）判未开始 / 已结束。
- 状态 `CLAIMED` **只补 confirm**（崩溃恢复，不得重复领取、不再记一次积分）。
- 只有 `code == 0` 才算成功。**同一账号领取必须串行**：幂等键按毫秒生成，两个
  并发请求会各领一次。
- **积分余额**走 `GET /snap-manager/v1/statistics/plugin`（与 `/v1/current/user`
  同主机、同 AK/SK 签名，签名头里额外带 `x-auth-token`）。响应里的
  `usageTotalPackageCredit` 给出 `package_credit_amount`（总额）/
  `package_credit_used`（已用）/ `package_credit_remain`（剩余）/
  `package_credit_expiring_amount`（将过期）与 `value`（已用百分比）；
  `package.status` 按 `normal→active`、`closed→expired`、`freeze→frozen`
  映射。面板的 `remain` / `limit` / `used` 就是这三个数，`credits` 取剩余。
- 签到所得**直接并入主余额**，不再单独当奖池相加；当天签过到时 `checked_in`
  为真，`source` 为 `entitlement+checkin`。面板把这一行标成「今日签到」而不是
  「签到奖池」，因为它已经算在余额里了。
- 「今天是否已签到」优先用本地记录；本地没有时读一次活动列表：`USER_LOGIN`
  活动处于 `CLAIMED` / `CONFIRMED` / `CONSUMED` 且 `claimable` 为假，就算
  今天已领——在**桌面客户端**领过也会显示已签到。已领时 `pendingTotalAmount`
  是 0，当天金额取 `benefitAmount`；活动列表查询失败只影响签到标记，不影响
  余额（`→ client.checkin_state`）。
- 余额接口**正常返回、但响应里没有 `usageTotalPackageCredit`** 时，`credits()`
  才退回累计领取量：`remain` 为 `None`、`source` 为 `checkin`；本地还没有
  累计值时，只读查一次活动列表，用「已到账活动合计」补上并落盘
  （`source: campaign`），连已到账活动都没有时给 `credits_unsupported` 错误，
  而不是画一个假余额。接口本身失败（账号失效 / 网络）时直接抛错，由路由保留
  上一次登记的真实余额并标成旧数据，**不会**用累计量覆盖它。
- 「已到账活动合计」只统计 `CLAIMED` / `CONFIRMED` / `CONSUMED` 的
  `USER_LOGIN` 与 `NEW_USER_REGISTER`，同一活动只算一次，学生认证与
  `benefitUnit` 非 `CREDIT` 的活动不计入；`AUTO_GRANT`（新用户注册 300）虽然
  不 claim / confirm，也按 `benefitAmount` 计入。活动列表只保留当前周期，所以
  它与本地累计取**较大值**而不是相加，避免每次签到重复计入。
- 签到失败只记签到结果，不计入推理错误、不冷却、不停用账号。

### 17.8 账号调度

与 DuMate / Discovery / 灵犀 / 小浣熊同一套 `_NATIVE_POOL`：权重 SWRR + LRU、
会话亲和（`session_affinity`）、单账号并发闸门、`max_accounts_try` 换号、
`cooldown_429` / `cooldown_5xx` 冷却。401 只换号、不冷却；`min_credits` /
`credit_meter` 不适用（余额可查，但扣费在上游按 token 结算，无法按本次对话精确计量）。

### 17.9 有意不跟

- **参考实现的 Go 运行时 / 账号池 / 面板 / 轮询调度**：选号 / 冷却 / 亲和
  全部按 token-farm 口径。
- **模型目录自动领福利**（`claimAuto`）：写操作只在显式签到 / 平台任务里做。
- **浏览器自动化 / TLS 指纹伪造**：项目红线；登录走回环回调 + 粘贴兜底。
- **`/v1/chat/chat` 与 `/v1/chat/start-chat` 那套旧通道**：`/api/v2/chat/
  completions` 已是原生 OpenAI 形状，旧通道只是多一层翻译。

---

## 18. AutoClaw（智谱 / Z.ai）

原生实现，包在 `server/platforms/autoclaw/`，不引入第三方运行时（只用 httpx +
标准库）。AutoClaw（中文名「澳龙」）是智谱基于 OpenClaw 封装的桌面端 AI Agent，
积分制，模型为 GLM 系列 + DeepSeek 系列。它没有开放平台 API，协议事实来自
社区实现与真机抓包，核对自 `VVVVVILK` / `ZFXing-lite` / `hubo1989` /
`hj01857655` 等参考仓（取用范围与「有意不跟」见 `docs/reference/autoclaw-ref.txt`）。

**国内版与国际版是两套完全独立的账号体系**：域名、客户端版本、登录方式、
模型名单都不同，token 不通用。国内 token 打国际域只会 401，反之亦然。

### 18.1 双区对照

| | 国内版 `cn` | 国际版 `global` |
| --- | --- | --- |
| 模型前缀 | `autoclawcn/` | `autoclawcom/` |
| 登录 | +86 手机号 + 短信验证码 | Google / z.ai 网页 OAuth |
| 账号面 | `autoglm-acceleration-api.zhipuai.cn`（回退 `autoglm-api`） | `autoglm-api.autoglm.ai` |
| 推理面 | `autoglm-acceleration-api.zhipuai.cn`（回退 `autoglm-api`） | `autoglm-api.autoglm.ai` |
| 客户端版本 | 2.6.0（`X-Channel: official`） | 1.18.1（`X-Channel: official`） |
| 请求体 | 2.x：小 `max_tokens`（16..8192）会 406，本适配器不发该族；首条 system 必须以官方身份句开头（本适配器在最前面补一条）；禁发 `X-Harness-Type` | 1.x，可用 `max_tokens` |
| 签到 | 签到卡 `/asset-operation/api/v1/checkin/*`（老号回退 `daily_signin`） | 同左 |

国内两个域名已实测收敛：**账号面也是 acceleration**。`agent-send-code` 在
`autoglm-acceleration-api` 返回 `code:0`，在 `autoglm-api` 返回 `630101`（频控）。
`autoglm-api` 只作回退（老账号 / 旧链路）。国内 chat 路径同样以官方 2.6.0 为准：
`/autoclaw-proxy/proxy/autoclaw/chat/completions`（**不带 `/v1`**），带 `/v1` 的
写法保留成回退。

旧式 `autoclaw/` 前缀继续可用（按账号池里有什么选什么），但**不猜区域**：
区域只来自账号记录的 `realm` 与模型前缀。把国内 token 发到国际域只会 401，
而 401 会把好号标成「登录已失效」。

### 18.2 凭据与导入

| 字段 | 说明 |
| --- | --- |
| `realm` | `cn` / `global`；决定域名、版本、请求体形状与登录方式 |
| `accessToken` | 上游 JWT；`exp` 优先，否则 `expires_in`，都没有按 5 小时保守记 |
| `refreshToken` | **一次性轮换**，刷新必须先落盘再使用 |
| `deviceId` | 贯穿登录 / 刷新 / 积分 / 任务；JWT 里也可能有 `device_id` claim |
| `phone` / `email` / `nickname` | 展示与去重；**不用来选域** |
| `source` | `sms` / `oauth` / `manual` |

- uid 由「区域 + 用户标识」派生（`ac_<sha256 前缀 24>`），同一手机号 / 同一
  用户重登覆盖同一条账号。**不能用 refresh token 哈希**：它每次刷新都会变。
- 同一手机号在两区是**两条**账号（seed 含区域），这与上游「两套账号体系」一致。
- `deviceId` 必须持久化：`store.device_id_for()` 的优先级是记录值 → JWT claim →
  `'ac-' + sha256 前缀 32`。设备号每次变会被上游当成新设备。
- 凭据明文只落盘（`data/platforms/autoclaw/accounts/<uid>.json`，文件锁 + 原子
  替换 + 0600），接口只回摘要与 `has_token` / `has_refresh_token`。
- **第一版不做「从本机导入」**：2.x 桌面端凭证是 DPAPI + AES-GCM，解密与设备
  绑定是另一条链路，且与桌面端共用 refresh token 会互踢。

### 18.3 登录

**国内：手机号 + 短信**

1. `login_start(mode='sms')` 只建会话（不发短信），前端就地收手机号；
2. `POST /userapi/v1/agent-send-code` 下发验证码，body 含 `source_id:"autoclaw"`、
   `device_id`；
3. `POST /userapi/v1/agent-login`（**末尾不能带斜杠**）提交
   `{phone, code, source_id, device_id}`。验证码必须 6 位纯数字，且以 **JSON 数字
   类型**提交。

**尾斜杠是个真实的坑**：`/userapi/v1/agent-login/` 会被网关 307 重定向到无尾斜杠
版本，重定向响应体是空的。httpx 默认不跟随重定向，读到的就是空 body，表现为
「上游返回不是 JSON 对象」。官方客户端用的是无尾斜杠路径；`client._request` 现在
也显式 `follow_redirects=True` 兜底。

发码冷却 60 秒、单会话最多 5 条、验证码最多错 5 次、同时挂起上限 6 个，与 Loomy
的短信模式同一套口径（界面级约束，不是上游契约）。会话 TTL 15 分钟，只存在内存。

**国际：OAuth「打开授权页 + 粘回调」**

1. `login_start(mode='zai'|'google')` 申请授权页（`POST
   /userapi/overseasv1/{vendor}-oauth-url`），返回 `url`；
2. 用户在浏览器里完成授权，浏览器会跳到
   `http://localhost:<端口>/auth/callback-<vendor>`；
3. 把地址栏里的完整链接粘回来（`login_submit_callback`），后端取出 `code` 与
   `state`，state 与授权页 URL 里的 state 比对后调 `{vendor}-oauth-login` 兑换。

回调端口是官方 client 的**白名单**（`18432 / 19654 / 19723 / 53699`），随便挑会
得到 `Redirect URI not registered for this client`，所以固定取第一个。vendor 只有
`zai` / `google`。

**第一版不内嵌阿里云滑块**：纯服务端做不了，内嵌浏览器自动化又违反项目红线
（不引入 playwright、不做 TLS 指纹伪造）。上游要求人机校验时会明确提示「第一版
不支持内嵌滑块，请稍后重试」，而不是假装成功。

### 18.4 请求签名与请求体

所有账号面请求都带：

- `X-Auth-Sign = MD5("100003&<unix秒>&38d2391985e2369a5fb8227d8e6cd5e5")`
- `X-Product: autoclaw`、`X-Version`（按区域，国内 2.6.0）、
  `X-Tm: win`（`linux` 在部分实现里会被 **403**）、`X-Channel: official`、`X-Lang`
- 鉴权头 `Authorization` 与 `X-Authorization` 都可能被用到（`bearer_headers`
  可以只发一个或两个都发）。

**身份网关不发 `X-Client-Type` / `X-Trace-Id`**：官方 2.6.0 只在模型网关发这两个
头。`protocol.signed_headers()` 默认都不发，需要时由调用方显式传值。

对话请求：`POST {inference}/autoclaw-proxy/proxy/autoclaw/chat/completions`
（官方 2.6.0 **不带 `/v1`**；带 `/v1` 的写法保留成回退）。
国内 2.x 不发 `max_tokens` 族（小值 16..8192 会被上游 406，不传或 ≥10000 放行），
也不发 `X-Harness-Type`；国际 1.x 可以用 `max_tokens`。2.x 还有一条硬性指纹：
**首条 system 消息的内容必须以 `You are AutoClaw. Answer the user directly and
concisely` 开头**（2026-12 实测，少一个字符就 406），否则模型 / 头 / 体全对也
不放行。适配器只在最前面追加这一条身份 system，用户自己的 system 原样排在
后面（实测 200），不改写、不删除用户内容。流式补
`stream_options.include_usage=true`，否则拿不到 usage。

国内 2.x 的对话头按官方模型网关对齐：`X-Request-Model`、`X-Client-Type: pc`、
`x_trace_id: autoclaw-desktop`、`X-Trace-Id` = `X-Request-Id`（同一个 UUID）、
`X-Session-Id`（带连字符的 UUID）。官方对话头里还有 `X-Agent-Id: main`
（实测会发，但不是 406 的必要条件），适配器不发；`X-Device-Id` 官方也不发。

### 18.5 错误分级

信封是 `{code,msg,time,trace,data}`，`code=0` 才算成功。**HTTP 200 + 非零 code
是常态**，不能只看状态码。`protocol.classify_error()` 把结果映射成
`Failure(kind, status, code, message, retry_after, model_scoped, disable_account,
biz_code)`：

| 上游 | 处理 |
| --- | --- |
| `410000` / `400000` | 会话失效（401），停用账号 |
| `400002`（刷新时） | 不是失效：回落 `agent-refresh` 再试 |
| `810000` | **单模型额度耗尽**：只冷却「账号 + 模型」，不冻整号 |
| 403 | 风控 / 指纹错误：换号，但**不**冻号（`X-Tm` 写错也会 403） |
| 402 | 额度耗尽：冻 10 分钟 |
| 5xx | 统一报 502（与其它平台一致） |
| 406 | 请求形态被拒（空体）：给可排查提示，不冷却账号、不换号重试；**不是**模型 id 问题 |
| `DANGEROUS_ACTIVITY_BLOCKED` | 内容拦截（403），不换号 |

刷新还有一条单独的分级：`400002` 回落 `agent-refresh`；`400000` 只说明「这个域名
不认」，要换下一个 host 再试，**全部 host 都失败**才判会话失效。国内账号面主备
双域名正是为这条服务的。

### 18.6 令牌轮换

`_token_for` 是唯一的取 token 入口：

- access token 还有 120 秒余量就直接复用；否则用磁盘上的 refresh 去换。
- **先落盘再使用**：新 access / refresh / 到期时间写回账号文件成功后才更新内存。
  进程崩在中间时，新的 refresh 已在文件里，不会把账号永久踢下线。
- 上游没回 `refresh_expires_at` 时，用 JWT `exp`；两者都没有就**清空**旧的
  `refreshExpiredAt`——旧值描述的是已经作废的那一枚。
- 刷新失败按 60 秒冷却（`REFRESH_FAIL_COOLDOWN`），并把原因落 `lastRefreshError`：
  上游抖动时不该每个请求都去轮换一次性 token。
- 巡检（§6.2）只看 `refreshExpiredAt`（3 天窗口），只调
  `adapter.refresh_account(uid, force=True)`。

### 18.7 模型目录

`GET {inference}/autoclaw-proxy/proxy/autoclaw-model-config`，兼容顶层 `models`
与 `data.models`。字段按驼峰 / 下划线 / 几种旧写法归一（`id` / `name` /
`contextWindow` / `maxTokens` / `reasoning` / `input[]` / `creditConsumptionLevel`）。

- **按区域独立缓存**（`platforms.autoclaw.models.<realm>`），不共用：两区模型名单
  不同，共用一份会让国际站显示国内模型名。
- **不内置离线快照**：模型上下线以实时目录为准。某区没有可用账号时目录就是
  空表，**不**把另一区的借过来。
- 缓存过目录时本地校验模型名（`_assert_known_model`）；缓存为空时该检查是 no-op
  ——拿不到清单时一切名字都会被判错，那是假警报。
- `_live_models` 换号时**只在本区内换**，跨区拿 token 只会 401。

### 18.8 对话

- 非流式：上游回 JSON，直接透传。
- 流式：SSE 原样转 OpenAI chunk，`stream_options.include_usage=true` 拿 usage；
  `relay` 检测到空响应（只有 role-only 帧）时报 `empty_response`，不当成功。
- 租约（`AccountLimiter`）在 `closer` 里幂等释放：流读完、异常、客户端断开都
  只释放一次。
- 401 时强制刷新一次同号重试（refresh 可能只是过期），仍失败才换号。
- **不改写用户给的 system / messages**，也不做 force-model 静默改写。国内 2.x
  唯一例外是网关硬性指纹：首条 system 必须以官方身份句开头，`prepare_chat_body`
  在最前面**追加**一条身份 system，用户自己的 system 原样保留在后面。

### 18.9 积分与签到

- 余额：`GET /agent-assetmgr/api/v2/wallets?biz_app_id=autoclaw` 取
  `data.total_balance`；另有 `wallet-instances` / `ledgers_std` / `points/expiring`。
  缓存 `credits_ttl`，签到前后各读一次算差额。
- 签到（官方 2.6.0）：`GET /asset-operation/api/v1/checkin/card` 读签到卡，
  `POST /asset-operation/api/v1/checkin/claim` `{client_request_id: uuid}` 领取，
  两者都带 `X-Request-ID`；uuid 用带连字符的标准形式（官方
  `f.string().uuid()`），32 位裸 hex 会被判非法。`claim_status` 为 `claimed`
  时不再打领取接口。
- 业务码：`650301` 无可领、`650302` 处理中、`650303` 身份不可用、`650304` 今日
  已领——后两个按成功语义处理，不记失败。
- 回退：卡片读不到（老账号 / 该区没投放）时用 `POST
  /autoclaw-proxy/proxy/autoclaw-task-complete {"task_id":"daily_signin"}`
  （幂等，`already_completed=true`），先读 `GET .../autoclaw-task-list` 判断有没有。
- **没有任务不是失败**：两处都读不到时返回 `ok=True, checked_in=False` 的
  「本区没有每日签到任务」，而不是让每天的批量签到记一串失败。任务接口 404 /
  路径不对同样按「本区没有签到」处理；只有 401 才上抛。

### 18.10 任务面板（邀请码 / 签到 / 兑换码）

`supports_tasks = True`，任务页复用通用面板（`PlatformTasksPanel`）的
`structured` 分支。`task_status` 只读、三路各自容错：

| 分段 | 端点 | 说明 |
| --- | --- | --- |
| 签到卡 | `GET /asset-operation/api/v1/checkin/card` | 需登录；`card_visible` 为假 = 不可用 |
| 邀请活动 | `GET /agent-assetmgr/api/v1/fission-v2/online-activity-info` | **不需要登录** |
| 邀请入口 | `POST /agentdr/v1/assistant/conf-get` | **不需要登录**；`data.value` 是 JSON 字符串 |

单路失败不影响其它分段，原因进 `errors`。**AutoClaw 没有成长任务，也没有
「查看自己邀请码」的读接口**，所以面板只画三块：签到卡、邀请码绑定（展示
邀请页入口与活动奖励）、兑换码。

邀请页入口来自 `conf-get`（**不需要登录**），模板里的 `{{token}}` 是本人
access token——官方也是渲染完整 URL 后 `window.open`，所以它只能自己打开，
前端同时给「复制 / 打开」并明确提示，不当分享链接用。`{{userId}}` 取
`user-info` 的 `user_id`（落盘 `userId`），缺了就整条按不可用处理。

`run_task` 支持 `checkin` / `bind_invite` / `redeem`，同一账号的写操作串行
（`_task_lock`），避免连点重复提交。绑定固定 `activity_id=autoclaw_fission`、
`business=autoclaw`；`code===0` 才算成功，其余业务码一律按「上游拒绝」返回 400
（`invite_rejected`），不换号重试。

### 18.11 账号调度

与 DuMate / Discovery / 灵犀 / 小浣熊 / CodeArts 同一套 `_NATIVE_POOL`：权重
SWRR + LRU、会话亲和（`session_affinity`）、单账号并发闸门、`max_accounts_try`
换号、`cooldown_429` / `cooldown_5xx` 冷却。`min_credits` / `credit_meter` /
`desktop_sync` 不适用（上游按额度扣减，不是按积分挑号，也没有桌面端回写）。

选号按区域过滤：`autoclawcn/` 只挑 `realm=cn` 的账号，`autoclawcom/` 只挑
`global`；旧式 `autoclaw/` 两区都在池里。单模型冷却表在内存里，不落盘——它是
上游配额的短期事实，进程重启后重试一次没有代价。

### 18.12 有意不跟

- **参考实现的 Go 运行时 / 账号池 / 面板 / 轮询调度**：选号 / 冷却 / 亲和全部按
  token-farm 口径。
- **内嵌阿里云滑块 / 浏览器自动化 / TLS 指纹伪造**：项目红线；国际 OAuth 只做
  「打开授权页 + 粘回调」。
- **从本机桌面端导入凭证**：DPAPI + AES-GCM 与设备绑定，且会与桌面端互踢。
- **写死离线模型快照**、**跨区借用目录**、**替换 / 删除用户 system prompt 绕
  406**、**force-model 静默改写**：都会让用户看到一个上游并不支持的模型 /
  请求。（网关强制要求的身份句是追加在最前面的独立一条，不覆盖用户内容。）

## 19. Accio（阿里国际站 AI 电商工作台）

原生实现，包在 `server/platforms/accio/`，只用 httpx + 标准库，不引入第三方
运行时。Accio 是阿里国际站的 AI 电商工作台，没有开放平台 API，协议事实来自
网页端与桌面端的真实请求，核对自 `dsh-providers-hub`（MIT，DSH 插件包），并用
本机桌面客户端 **0.39.3** 的 `app.asar` 静态校正版本、域名与请求字段。取用
范围与「有意不跟」见 `docs/reference/accio-ref.txt`。

**两个区域只差登录页域名**：网关、推理面、token 都是同一套，区域由服务端按
账号下发（`userinfo.routeRegion`），因此**登录前无法自动判断区域**，发起登录时
必须让用户先选。

### 19.1 双区对照

| | 国内版 `cn` | 国际版 `global` |
| --- | --- | --- |
| 模型前缀 | `acciocn/` | `acciocom/` |
| 登录页 | `https://www.accio-ai.com/login` | `https://www.accio.com/login` |
| 网关（两区相同） | `https://phoenix-gw.alibaba.com` | 同左 |
| `x-package-region` | `CN` | `GLOBAL` |
| 额度 / 目录 | 按账号区域下发，两区接口一致 | 同左 |

旧式 `accio/` 前缀继续可用：账号池里两区都在候选内，真正决定区域的是被选中
账号记录里的 `realm`。**不按 token 猜区域**，因为 token 两区通用。

### 19.2 凭据与导入

| 字段 | 说明 |
| --- | --- |
| `realm` | `cn` / `global`；只决定登录页，网关与 token 通用 |
| `accessToken` | 上游不透明 32 位串（**不是 JWT**）；过期时刻只能来自 `expiresAt` |
| `refreshToken` | 续期用；缺失时手工导入的 access token 仍可用一次，401 再换号 |
| `expiredAt` | 落盘为 ISO；上游 `expiresAt` 是**秒**，读取时归一成毫秒 |
| `utdid` | 设备指纹，首次生成后持久化；只在请求体 `properties.utdid` 被校验 |
| `sgcookie` | 兑换响应偶尔下发，缺了不影响请求 |
| `teamId` / `routeRegion` | 登录后 `userinfo` 回填，写进 `x-team-id` / `x-accio-route-region` |
| `userName` / `userId` | 展示与去重 |

- uid 由「区域 + 用户标识」派生（`ao_<sha256 前缀>`），同一账号重登覆盖同一条。
- 导入接受 `access_token` / `accessToken` 两种写法、`Bearer ...`、裸 token，以及
  整段 Cookie（自动取出 `ac_token`）。
- 凭据明文只落盘（`data/platforms/accio/accounts/<uid>.json`，文件锁 + 临时文件 +
  `os.replace` 原子替换 + 0600），接口只回摘要与 `has_token` / `has_refresh_token`。
- **`expiresAt` 的量纲是这套接入最容易出事的地方**：忘乘 1000 会被判成 1970 年
  已过期，于是每个请求都去续期，并发下把 refresh 用废、账号被标死。

### 19.3 登录（OAuth 2.0 + PKCE）

1. 面板先让用户选国内版 / 国际版（`realm`），再调 `login_start`；
2. 后端生成 `verifier`（48 随机字节 base64url）、`challenge`（SHA-256）、
   `state`（32 字节 hex）与一次性 `utdid`（`utd-<毫秒时间戳>-<16 hex>`，对齐
   桌面端 0.39.3；早期版本的 `ttid` + `language` 参数已废弃），拼授权 URL 并在
   浏览器打开；
3. `return_url` 用本机回环 `http://127.0.0.1:<端口>/auth/callback`（只绑
   127.0.0.1），回调里的 `state` 必须与发起时**逐字相同**；
4. 兑换 `POST /api/oauth/token`，body 是
   `{code, codeVerifier, clientId, redirectUri}`；`client_id='accio-work'` 是
   公开客户端，**没有 secret**；
5. 续期 `POST /api/auth/refresh_token`，body `{accessToken, refreshToken}`；
   0.39.3 另有账号切换专用的 `POST /api/auth/safe/refresh_token`，本仓库没有
   账号切换面板，不消费它（只在 `constants.SAFE_REFRESH_PATH` 登记事实）；
6. 登录成功后补一次 `userinfo` 拿 `routeRegion` / `activeTeam.teamId` /
   `userName`，失败不影响登录。

授权 URL 必须带 `code_challenge_method=S256`：缺 `code_challenge` 会命中上游的
legacy 门禁。响应信封是 `{success, code, message, data}`，`success !== true` 即
失败；`accessToken` / `refreshToken` / `expiresAt` 三者缺一即无效。

面板与浏览器不在同一台机器时，把浏览器地址栏里的整条回调链接粘回面板即可；
后端只接受回环主机名，拒绝外部域名伪造。

### 19.4 请求头与请求体

账号面与推理面共用客户端指纹头：

- 固定发：`Content-Type: application/json`、`Accept`、`utdid`、`version`、
  `appKey: OneChat`、`x-package-region`；
- 有值才发：`sgcookie`、`x-team-id`、`x-accio-route-region`；空串一律不发。

对话 `POST /api/adk/llm/generateContent?sg_k=<md5(requestId)>`，body 是 Gemini
风格信封（键 snake_case）：

- **`token` 必须在请求体里**。放 `Authorization` 头会恒回 HTTP 200 + 流内 402，
  这是本平台最隐蔽的坑；
- `system_instruction` 是**字符串**（不是 `{parts:[{text}]}`），空 system 时整个
  键都不出现；
- `tools` 是**扁平**形态：`{name, description, parameters_json}`，schema 是
  **字符串**；没有工具时不发 `tools` 键；
- `properties` 子树不参与通用 snake 化，固定
  `{utdid, version, appKey, normalized_response:'true'}`（两种键形混用是实测成功
  形状）；
- `empid` / `tenant` / `iai_tag` 固定空串；`stop_sequences: []`、
  `normalized_response: 'true'` 固定；`message_id` 必填且同一次 `requestId` 内
  不能重复；`incremental: true` 是为兼容早期版本保留（0.39.3 的 HTTP body
  已不含它，它只是客户端侧的增量/累积开关）；
- 0.39.3 的 `oe()` 还支持 `timeout` / `include_thoughts` / `thinking_budget` /
  `thinking_level` / `reasoning_effort` / `top_p` / `tool_choice` /
  `response_format` / `auto_model` 等可选字段：调用方不传时**整个键都不出现**
  （对齐桌面端的 `undefined`），不要写 `null` 或空串；
- provider 分支：openai 系的 `reasoning_effort` 挪进
  `properties.reasoning_effort`、顶层不发；gemini 系在 `properties` 内补
  `toolConfig`（JSON 字符串，`streamFunctionCallArguments:true`）。两者都在
  `properties` 子树内，不是请求体顶层；provider 按模型名启发式判断（gpt/o1-/o3-/
  o4- → openai，claude / gemini / qwen / whale，其余默认 openai）。

历史消息：system / developer 拼进 `system_instruction`；`role='tool'` 转成
`{role:'user', parts:[{function_response:{id,name,response_json}}]}`；assistant 的
文本与 `tool_calls` 转成 `{role:'model', parts:[{text},{function_call:{...}}]}`。
**图片本轮不实装**：遇到图片块直接报「不支持图片输入」，不静默丢弃。

### 19.5 模型目录

目录是 `POST /api/llm/config/v2`，body `{token, supportAutoModel}`（0.39.3 新增
`supportAutoModel` 灰度开关，默认 `false`），读 `data[].modelList[]`。请求头用
桌面端口径：`Accept: application/json`、`Accept-Language` / `x-language`、
`x-app-version`、`x-package-region`，可选 `If-None-Match`（304 时复用缓存，
**不要**用空表覆盖）；`utdid` / `version` / `appKey` 是对话端指纹，目录端点不发。

- `visible !== true` 的模型剔除（桌面端放宽成 `visible !== false` 并保留
  `auto:*` 伪条目；本适配器不消费自动选模，仍要求显式可见）；
- 对外 id 用展示名归一后的 slug（先剥第一个 `·` 之后的内容，含「免费」后缀），
  上行用上游 `modelCode`（0.39.3 允许 `modelName` 兜底）；反查不到时原样发
  slug，由上游报错；
- 倍率回退链：`effectiveMultiple` → `discount.effectiveMultiplier` →
  `usageMultiple` → `usageMultiplier`；倍率拼进展示名 `名称 · x倍率`，0 与 1
  也拼；已带 `· x1.5` 后缀的先剥再拼，避免重复；
- 目录按倍率升序，无倍率的排最后；
- `reasoningEfforts` 原样保留远端顺序；`null` / `[]` 都表达为「无档位」，
  但 `efforts` 为 null 而 `defaultReasoningEffort` 有值时声明为单档；
  `defaultEffort` 只有落在 `efforts` 集合里才声明；
- `multimodal: false` 的模型逐条声明 `modalities.input = ['text']`，不省略。

目录**按区域分别缓存**（`platforms.accio.models.<realm>`），没有离线快照：本区
拉不到就是空表，**不借另一区的名单**。

### 19.6 对话与工具调用

上游是 SSE 的 Gemini 风格帧，`content.parts` 在顶层：

- 判成功不能只看 HTTP 200：必须有 `content.parts` 且带 `text`，且没有
  `error_code`；`error_code === '200'` 是成功哨兵，必须先于错误判据返回；
- 帧按**逐行**解析 `data:`：上游会把多帧拼成连续的 `data:` 行，不用空行分隔；
- 工具调用分片到达：首帧只有 `{id, name}`，后续帧重复完整的 `args_json`。
  合并职责在适配器，**只缓冲工具 part**，按 `id` 分组，flush 排在当前行之前；
  匿名 id 用 `anon-<n>`；
- 参数三形态：`args_json` 非空串优先；空串回退同帧 `args` 对象；再容忍
  `argsJson`；参数为空时省略 `args_json` 键；
- 纯 usage / finish 帧不丢弃（否则会丢结尾用量或 finish_reason）；
  同一帧上的 `turn_complete` / `usage_metadata` / `finish_reason` 跟着合并，
  usage 取 `total` 最大者；
- 输出统一成 OpenAI chunk：正文 `delta.content`、思考
  `delta.reasoning_content`、工具 `delta.tool_calls`；非流式聚合成
  `object='chat.completion'`，有工具时 `finish_reason='tool_calls'`；
- usage 映射：`promptTokenCount` → `prompt_tokens`、`candidatesTokenCount` →
  `completion_tokens`、`totalTokenCount` → `total_tokens`。

### 19.7 积分与签到

**Accio 没有签到端点**：每日额度由服务端在登录时按日发放（24 小时不累积），
新用户另有一次性额度，都是服务端行为，没有可点的按钮。因此
`supports_checkin = False`，账号页**不显示签到按钮**，`checkin()` 明确报
`checkin_unsupported`，不伪造一个假签到。

余额来自两段只读查询：

| 端点 | 用途 |
| --- | --- |
| `GET /api/entitlement/currentSubscription` | `entitlement.daily` / `monthly` / `referral` 三桶，各取 `remaining` / `total` / `used` |
| `GET /api/entitlement/quota` | `usagePercent` / `refreshCountdownSeconds`，只展示余额与重置倒计时 |

- 三桶顺序固定：每日 → 每月 → 推荐，标签「每日积分」/「每月积分」/「推荐积分」；
- 总额优先 `data.remaining`，缺席才逐桶求和；桶有对象但 `remaining` 读不到时
  跳过该桶，**不编造 0**（0 会被读成额度已用光）；
- 只有每日桶知道周期何时结束（quota 的倒计时），其余桶不臆造到期时刻；
- 额度端点用 `?accessToken=` 查询参数，`userinfo` 反而是 `POST + body`（GET 会
  405）；额度信封判据是 `success !== false`；
- 认证失败判据是 HTTP 401/403 或 body `code` / `message` 为 `'401'` /
  `NOT_LOGIN`。

### 19.8 账号调度与失败分级

与其它原生平台同一套 `_NATIVE_POOL`：权重 SWRR + LRU、会话亲和、单账号并发
闸门、`max_accounts_try`（单次请求最多试 8 个账号）。选号按区域过滤：
`acciocn/` 只挑 `realm=cn`，`acciocom/` 只挑 `global`。

| 失败 | 处理 |
| --- | --- |
| `402` / `QUOTA_EXCEEDED` | 换号 + 冷却至 **UTC+8 当日 24:00** |
| `429` | 换号 + 冷却 **1 小时** |
| `401` / `403` | 只换号，**绝不**写冷却（写冷却会把好号冻住） |
| `403 + text/html` | 判 `PERMISSION_DENIED`：不换号、不写冷却（权限 / 风控页） |
| `400` / `5xx` / 风控页 | 不换号，原样回给调用方 |

续期巡检只按 access 到期判断：提前 2 小时刷新，刷新成功**先落盘再使用**；只有
终态错误（`invalid_grant` 一类）才把账号标成「登录已失效」。

### 19.9 有意不跟

- **图片上行**：参考实现有图片通路，但本轮未实测，宁可明确报不支持，也不把
  图片悄悄丢掉。
- **团队额度（`/gateway/subscription/current`）**：只认网页 Cookie，token 打过去
  401，如实记录为「不支持」，不伪造数字。
- **浏览器自动化 / TLS 指纹伪造 / 内嵌滑块**：项目红线；登录只做 OAuth 回环回调
  与「粘回调链接」。
- **写死离线模型快照**、**跨区借用目录**、**改写 system prompt 绕风控**、
  **force-model 静默改写**：都会让用户看到一个上游并不支持的模型 / 请求。

## 20. Runable

原生实现，包在 `server/platforms/runable/`，只用 httpx + 标准库。Runable
（runable.com）没有开放平台 API，协议事实来自社区插件
`ddfc1991/magpie-runable-auth`（MIT）的 `index.mjs` 与 `README.md`，只取协议、
不引入插件运行时。已核对范围与「有意不跟」见 `docs/reference/runable-ref.txt`。

### 20.1 单区域与模型

Runable 是**单区域**平台（`realm_aware=False`），模型名以 `runable/` 为前缀，
账号与统计统一 `realm='cn'`。上游模型 id 本身含斜杠，因此对外名字有两层斜杠：

| 对外模型名 | 上游 `modelId` |
| --- | --- |
| `runable/anthropic/claude-sonnet-5.5` | `anthropic/claude-sonnet-5.5`（默认） |
| `runable/anthropic/claude-sonnet-5.0` | `anthropic/claude-sonnet-5.0` |
| `runable/anthropic/claude-haiku-5.5` | `anthropic/claude-haiku-5.5` |

网关只剥一层平台前缀，内层 `/` 原样保留。三个短名也可以直接写
（`runable/claude-sonnet-5.0`），由适配器补成完整 id。Opus / Fable 是付费档，
**故意不收录**：模型名不在免费白名单时适配器直接回 400，不把请求发到上游白跑
一次积分。

上游没有模型列表接口（`/api/models` 404），所以目录是内置快照；`/v1/models`
与密钥白名单校验都直接用这三条，不联网、不缓存。

### 20.2 凭据与导入

| 字段 | 说明 |
| --- | --- |
| `token` | runable.com 的**网页会话 token**；`access_token` / `session_token` / `authorization` / `key` / `cookie` / `session` 都按同一字段处理 |
| `expiresAt` | 可选；不填不影响使用，401 时会被标记「登录已失效」 |

- 登录 runable.com 后，从浏览器开发者工具里发往 `api.runable.com` 的请求复制
  `Authorization` 头（`Bearer <token>`）或 Cookies 里的那串长 token 即可；
- 粘贴时也接受整段 Cookie（`__Secure-better-auth.session_token=…; 其它=…`）、
  `authorization: …` 前缀与 URL 编码的 `%3D`：`store.split_tokens` 会先按 Cookie
  取出会话值，不会因为分号把一段凭据拆成「多个账号」；
- 没有 refresh token：会话过期只能重新登录换 token。**网页登录做不了**，不是没做
  ——上游 better-auth 只开 Google / Apple / Microsoft 三个 OAuth，回调地址白名单
  只认 `https://runable.com/` 与自定义 scheme，`http://127.0.0.1:<port>` 会被 403
  `INVALID_CALLBACK_URL` 拒绝，回环回调这条路走不通。所以适配器声明
  `supports_web_login = False`，只提供粘贴导入（`supports_key_import = True`，
  面板按 `{key}` 提交）；
- 导入阶段**不联网**：凡是非计费的校验接口上游都不提供，探活靠第一次对话的
  401；「刷新」只更新时间戳，不偷偷消耗一次对话；
- 同一串 token 重复导入命中同一个 `rn_…` uid（token 哈希派生），覆盖而不是新增；
- 文件权限按高敏处理；接口只回 `token_preview` 尾部，明文永不下发浏览器。

### 20.3 请求与 SSE

Runable **不是 OpenAI 兼容接口**，对话端点是自定义事件流：

```
POST https://api.runable.com/api/chat/text
Authorization: Bearer <token>
Accept: text/event-stream
Origin: https://runable.com
Referer: https://runable.com/
User-Agent: Mozilla/5.0 (Linux; Android 14) MagpieRunable/1.1.0
x-runable-device: dweb/a69d4f72ddd711c660237adaf5c76287ac5473f5
```

请求体只有一条压平后的文本，不是 `messages` 数组：

```json
{"id":"<uuid>","trigger":"submit-message","modelId":"anthropic/claude-sonnet-5.5",
 "message":{"id":"<uuid>","role":"user","parts":[{"type":"text","text":"…"}]}}
```

响应事件：`text-delta` / `reasoning-delta` / `finish` / `abort` / `error`。
适配器内部翻译成 OpenAI `chat.completion.chunk`，流式由网关补 `data: [DONE]`；
非流式聚合成 `chat.completion`。上游不返回 usage，按「字符 ÷ 1.7」估算（与豆包
同一口径），这是估算值，不能拿去对账。

### 20.4 压平、截断与工具调用

- 单条 user 消息直接取文本；多轮拼 `[system]\n…`、`[user]\n…`、
  `[assistant]\n…`，tool 角色写 `[tool result for call <id>]`；
- 上游约 7800～8000 字符硬上限，超过直接 400。本实现取 **7800**：工具说明最多
  占 40%；正文超预算时保留头部 400 字 + 截断标记 + 最新尾部，最后硬截到 7800；
- Runable 没有原生 function calling。带 `tools` 时把工具清单写进提示词，约定
  模型只输出一段 JSON；收尾解析成 OpenAI `tool_calls`（兼容 ```json 代码块与
  正文前缀）；
- **带 tools 时正文先缓冲**：参考实现边流正文边解析，客户端会先看到工具 JSON、
  再收到 `tool_calls`。本实现收尾再判定：命中工具调用就只发 `tool_calls`，
  没命中才一次性发正文。代价是这类请求没有逐字流式，换来客户端不会把工具 JSON
  当正文执行。

### 20.5 调度与失败分级

与其它原生平台同一套选号：权重 SWRR + LRU、会话亲和、单账号并发闸门、
`max_accounts_try`。冷却时长是**固定值**（不开放 `cooldown_*` 设置）：

| 失败 | 处理 |
| --- | --- |
| `401` 会话过期 | 换号 + 冻 **6 小时**，账号标记「登录已失效」 |
| `402` 额度耗尽 | 换号 + 冻 **1 小时** |
| `403` 被拒 | 换号 + 冻 **10 分钟** |
| `429` 限流 | 换号 + 冻 **60 秒**（保留 `retry-after`） |
| `400` / 模型不在白名单 | 不换号，原样回给调用方 |
| `5xx` / 网络错误 | 只换号，不冷却、不归因到账号 |

### 20.6 额度

上游**没有公开的额度 / 用量接口**（`/api/credits`、`/api/usage` 等均 404，SSE
里也不带积分）。真实剩余积分只能看 runable.com 网页；账号页的「额度」如实返回
「上游不提供」，不伪造 0。因此平台设置里没有 `catalog_*` / `credits_*`，避免
出现「保存成功但行为不变」的假开关。

### 20.7 有意不跟

- **网页登录**：上游 better-auth 只开 Google / Apple / Microsoft 三个 OAuth，回调
  白名单只认 `https://runable.com/` 与自定义 scheme，`http://127.0.0.1:<port>`
  会被 403 `INVALID_CALLBACK_URL` 拒绝，回环回调走不通（见 §20.2）；
- **图片 / 附件上行**：本轮未实测，明确报不支持，不把图片悄悄丢掉；
- **自动签到**：Runable 没有签到概念；
- **探测额度**：没有稳定且不计费的端点，刷新不消耗额度；
- **插件运行时 / 源码副本**：只按协议事实原生重写；
- **边流正文边解析工具 JSON**：见 §20.4 的缓冲取舍。

## 21. 白鹿（BAILU）

原生实现，包在 `server/platforms/bailu/`，只用 httpx + 标准库。协议事实来自社区
插件 `magpie-community/plugins` 的 `packages/bailucode`（MIT），只取协议、不引入
插件运行时。核对范围与「有意不跟」见 `docs/reference/bailu-ref.txt`。

### 21.1 单区域与模型

单区域（`realm_aware=False`），模型名前缀 `bailu/`。对话走 OpenAI 兼容网关
`https://bailucode.com/openapi/v1`，目录来自 `GET /models`，拉不到时退回内置种子。
默认模型 `bailu-2.9-preview`。

### 21.2 凭据与导入

| 字段 | 说明 |
| --- | --- |
| `apiKey` | `sk-…`，调模型网关 |
| `cookie` | 门户会话 Cookie，查积分与签到 |

- 两种凭据互相独立，可以只给一个；`supports_cookie_import` / `supports_key_import`
  都打开，手工导入时整段 Cookie 按 `{cookie}`、裸 Key 按 `{key}` 提交；
- 同一凭据重复导入命中同一个 `bl_…` uid，覆盖而不是新增；
- 明文只落盘，接口只回 `token_preview` / `console_token_preview`。

### 21.3 积分与签到

- 余额：读门户页 `GET https://bailucode.com/auth/` 内嵌的 `var S = {...}`，取
  `planRemain` 与 `addonTokens`，`addonTokens ÷ 1000 = 积分`；
- 签到：`POST https://bailucode.com/api/auth`，`{action:"claim_daily_checkin"}`，
  可选带 `captcha_ticket`；
- **人机验证如实报告**：没有 ticket 时照常尝试领取，被拒就返回「需人机验证」，
  绝不伪造签到成功；
- 302 会话过期、403 Cloudflare 验证页都按掉登录 / 验证处理。

### 21.4 有意不跟

- 不求解人机验证；
- 不写死签到奖励：金额以门户接口返回为准；
- 不引入插件运行时。

## 22. 墨宝（MoBook）

原生实现，包在 `server/platforms/mobook/`。协议事实来自社区插件
`magpie-community/plugins` 的 `packages/mobook`（MIT），见
`docs/reference/mobook-ref.txt`。

### 22.1 单区域与模型

单区域，模型名前缀 `mobook/`。对话两条链路，按凭据自动选：

- **模型网关** `https://model-gateway.shuwenda.com/v1`（账号级 API Key，
  `dcg-…`）：真流式、有 token 用量，图片输入只能走这条；
- **网页智能体会话**（网页 Cookie `_tk`）：建会话 → 发一条 → 轮询回复 →
  删会话，一问一答，没有工具调用与多模态。

目录以网页在售清单 `GET /modelgw/v1/model-show` 为准（25 个模型，带
`multiplier` 倍率），默认模型 `booksgpt`。**不要**用模型网关的 `/v1/models`：
那里有 62 个 id，混着历史别名与已下架模型（`deepseek-v3` / `deepseek-r1`
已经下架，选了必报「当前选择的模型暂时无法使用」）。

### 22.2 凭据与导入

| 字段 | 说明 |
| --- | --- |
| `apiKey` | 调模型网关；没有也能对话（走网页会话） |
| `cookie` | 网页 Cookie（`_tk` / `_uid` / `_oid`），网页会话、墨点积分与签到 |
| `botToken` | 桌面客户端 `mobook.json` 的登录态；可换与 `_tk` 同权的 user token |

- 网页接口在 `https://api-gateway.shuwenda.com`，每个请求带 `appKey` 与
  `MD5(排序 key+value + APP_SECRET).toUpperCase()` 签名；
- 整段 Cookie / 裸 Key 都支持（两个能力位都打开）；
- 「从本机导入」读三处：Cookie 库（`Partitions/ai/Network/Cookies`，DPAPI +
  AES-256-GCM）、`~/.mobook-harness/.credentials.yaml` 的 `MOBOOK_API_KEY`、
  `~/.mobook-harness/mobook.json` 的 `account` / `hardware` 运行态；
- 只导入到 `botToken` 也能用：刷新 / 签到 / 查余额时会先换 user token 并
  落盘成 Cookie，Cookie 库被客户端独占读不到时仍可恢复网页会话；
- 网页接口按 **user token 里的 `appId`** 鉴权：请求 `_appId` 必须与 token 一致
  （网页 Cookie / botToken 换出的 token 是网页 `100` 或桌面 `110`），固定用 `40`
  或映射成 `200/210` 都会回 `Illegal authorization`；`botToken` 换 user token 也
  只认客户端 appId 本身（`100/110`，传 `200/210` 回 `code 2001 参数错误`）。
  `getApiKeyConfigDetail` 带设备指纹（`hardware.fingerprint`）时若该设备未登记
  会回 `code 2022`，此时去掉设备字段重试，不伪造设备；
- 网页作用域取不到 API Key 是常态（`openClawProviders:null`），此时账号
  只能走网页会话，不算登录失效；
- 测试环境（`mobook.json` 的 `environment=test`）走
  `https://api-gateway.mobook.vip` 与 `https://model-gateway.shuwenda.icu/v1`。

### 22.3 积分与签到

- 余额：`POST /point/getUserPointAccount`；
- 签到状态：`POST /activity/getUserCheckinActivity`（`appId` 与 user token 一致
  ——网页 `100` / 桌面 `110`，并带上 `appVersion`）；签到领取：`POST /activity/dailyCheckin`
  （同样带 `appVersion`）。上游 `code=0` 但 `data` 为空按失败（`领取失败，请稍后
  重新领取`），成功时返回里的 `checkinStat` / `dailyAmount` 优先用于到账与天数；
- 成长计划任务：`/activity/queryUserTaskList` → `/activity/addUserTask`
  （领取任务）/ `/activity/earnUserTaskPoint`（领墨滴）；任务需在客户端或网页
  完成，服务端只展示状态、领取任务与领取已完成奖励；
  - 状态语义：`0 Init` 待领取 → 面板给「领取任务」（`action='accept'`）；
    `1 Doing` 进行中 → 需去客户端 / 网页实际用一次，标 `manual_reason='client'`；
    `2 Completed` 已完成 → 给「领取墨滴」（`action='claim'`）；`3 Claimed`
    已领取 → 完成态，无按钮；
  - 任务通过 `ruleType` 标记形态（12 使用专家、13 使用技能、14 设置定时任务、
    15 桌面端对话、16 小程序对话、20 审校批注、22/23 知识库、26/27 关注公众号 /
    服务号等），面板展示 `rule_name`；`condition.path` / `condition.qrCodeUrl`
    下发为 `jump_link` / `qr_code_url`，正在进行的任务可一键打开对应网页入口或
    公众号二维码；
  - 小程序 webview 的 `platform=ios|android` 会额外带 `appId/_appId`（70 / 60），
    网页 / 桌面端不带；进度缺省时已完成 / 已领取按满进度、其余按 0；
  - 分组按 `activity.activityType`：7/10 → 专家与技能、8 → 效率工具、12 → 笔记、
    9 → 客户端与小程序、11 → 公众号与互动，其余归「其它任务」；
  - 活动过期（`activity.status` 非启用，或 `startTime`/`endTime` 不在当前
    时间窗）判断 `active=false`，标 `manual_reason='expired'`，不再给按钮；
    显式指定过期任务会抛 `task_expired`，批量动作跳过并计入 `skipped_count`；
- 活跃地图与补签：`/activity/queryUserActiveStat` → `/activity/queryUserActiveRewardList`
  → `/activity/redeemUserActiveReward`（Day7 / Day14 / Day28 档位发墨滴 + 补登卡；
  档位 `status` 0 未解锁 / 1 可兑换 / 2 已兑换 / 3 已使用，并给出 `unlock_days`
  与 `reached`）；`/activity/queryUserActiveList` 取当月活跃记录，面板展示本月
  已对话天数与可补登日期（`makeup_options` 只列本月已过去且当天未对话的日期）；
  `/activity/queryUserYearActiveStat` 给出全年活跃天数 / 活跃率；补签仍走
  `/activity/makeupUserActiveRecord`（`YYYY-MM-DDT00:00:00`，消耗补登卡；本地先
  拦掉不存在与未来日期）。任务页支持 `sync` / `checkin` / `complete_task` /
  `redeem_reward` / `makeup` 动作；
- 错误：HTTP 200 + `code=1003`（「1003-额度不足请充值」）统一归
  `402 credits_exhausted`，账号进入积分冷却，组合路线切换其它成员。

### 22.4 有意不跟

- 不换算墨点单位（`unit='credits'`，上游给多少是多少）；
- 不引入插件运行时；
- 网页会话不支持工具调用与图片输入：目录里 `tool_call=false`，图片输入需要
  API Key，取不到就明确报错，不静默丢图。

## 23. Tabbit

原生实现，包在 `server/platforms/tabbit/`。协议事实来自社区插件
`magpie-community/plugins` 的 `packages/tabbit`（MIT），见
`docs/reference/tabbit-ref.txt`。

### 23.1 站点与模型

单区域，但两站账号库独立：

```
https://web.tabbit.com   （默认）
https://web.tabbit.ai
```

token 里没有站点时先试 `.com` 再试 `.ai`。目录来自
`GET /proxy/v1/model_config/models?a=0&scene=chat`，`display_name` 即模型 id。

### 23.2 凭据与对话

- 凭证是登录后的 `token` cookie（RS256 JWT，`sub` / `id` 即 uid），没有 refresh；
- 对话是自定义三步 SSE：`POST /api/v3/chat/rooms` → `/runs` → `/join`，头部带
  固定 `DEVICE_HASH`；适配器把自定义帧翻译成 OpenAI chunk。

### 23.3 积分与签到

- 用量：`GET /api/commerce/quota/v1/usage?user_id=<uid>` 返回
  `usage_percentage`；**没有绝对积分**，前端按剩余百分比展示
  （`unit='credits'`、`limit=100`、`remain=100-used_percent`）；
- 签到场景固定 `desktop_pet`：
  `GET/POST /api/commerce/activity/v1/sign-in[/status]?scene_codes=desktop_pet`，
  `sign_in_result` 为 `signed` / `already_signed` 才算成功，其余按上游原话返回；
- 403 的 `code == 492` 是付费墙，不是掉登录。

### 23.4 登录与导入

Tabbit 的登录在**桌面客户端内**完成（网页 `/login` 在普通浏览器里不会弹出登录
表单；发码接口有美团滑块验证），所以面板不提供短信验证码登录。获取登录态有两条路：

1. **从本机导入（推荐）**：在 Tabbit 浏览器里登录后，账号页点「从本机导入」。
   `desktop.py` 只读扫描 `%LOCALAPPDATA%\Tabbit Browser\User Data`：`Local State`
   的 `os_crypt.encrypted_key` 经 DPAPI 解出 32 字节 AES key，
   `Default\Network\Cookies` 里的 `v10` 载荷解出后剥掉前 32 字节 `sha256(host_key)`
   域哈希，取 `web.tabbit.com` 的 `token`（退回 `next-auth.session-token`）与
   `user_id`。客户端开着时先尝试共享读；若库被独占则要先退出客户端再导入。
   `TABBIT_USER_DATA_DIR` 可覆盖目录。
   解密与扫库的公共实现在 `server/platforms/chromium.py`（见 6.3），Tabbit 只留
   「读哪个目录、要哪些域与 Cookie 名」。
2. **手工导入 / 粘贴 Cookie**：在已登录的 Tabbit 里按 F12 → Console 执行
   `document.cookie`，整段粘回来；后端先用 `GET /proxy/v0/user/base-info` 验证再
   落盘。整段 Cookie 只含 `next-auth.session-token` 时按原样回放，不会被塞进
   `token=`。

## 24. 讯飞星辰（AStudio）

原生实现，包在 `server/platforms/astudio/`。协议事实来自社区插件
`magpie-community/plugins` 的 `packages/astudio`（MIT），见
`docs/reference/astudio-ref.txt`。

### 24.1 单区域与模型

单区域，模型名前缀 `astudio/`。对话走 OpenAI **Responses** 协议：

```
POST https://astronstudio-api-volces-prod.xf-yun.com/model-gateway/v1/responses
Authorization: Bearer <modelBearerToken>
```

目录来自 `/api/v1/model-manager/models`，默认模型 `astronclaw-auto`。

### 24.2 凭据与导入

| 字段 | 说明 |
| --- | --- |
| `modelBearerToken` | 模型凭据，调 Responses 网关（导入别名 `bearer_token` / `bearerToken` / `key`） |
| `cookie` | 网页会话 Cookie（`ssoSessionId` + `account_id` + `token`），积分与签到 |

账号面在 `https://agent.xfyun.cn/xingchen-studio/`，请求头
`clientType: 21` / `studioVersion: 3.5.5`，信封统一 `{flag:true, code:0}`。

**只贴 Cookie 也能对话**：导入时若没有模型凭据，会用 Cookie 调
`POST auth/bearer-token` 换发 `modelBearerToken`（JWT，实测 3 年有效，换发
不作废旧 token）；刷新时凭据缺失（或 `force`）也会再换一次。换发失败不阻断
导入——账号以「仅签到」形态落地，仍可查积分 / 签到，重导入或刷新时会重试。
把整段 Cookie 误填进「模型凭据」框的账号也会被认回网页会话并换发，不再拿
Cookie 当 `Bearer` 打到网关（那种账号上游报
`HMAC signature cannot be verified: apikey not found`）。

### 24.3 积分与签到

- 余额：`GET points/balance` → `totalBalance`；
- 会员：`membership/me`、`membership/plan-config`（`dailyLoginEnabled`）；
- 流水：`points/details?direction=CREDIT…`，`reason == "每日登录赠送"` 且
  `cstStamp` 落在今天才算当日已领；
- 签到：`client-popups/pending` 找 `DAILY_REWARD_DIALOG`，再
  `client-popups/complete {popupId, instanceKey}`；**以流水为唯一判据**，complete
  之后流水不出现就不算成功；
- 只有模型凭据、没有网页会话的账号 `checkin_eligible=False`。

### 24.4 正文里的工具调用还原

AStudio 的 Responses 通道只翻文本、不转发 `tools`，DeepSeek 系模型
（`xdeepseek-flash-in` 实测）会把调用写成 DSML 正文：

```
<｜｜DSML｜｜tool_calls>
<｜｜DSML｜｜invoke name="shell">
<｜｜DSML｜｜parameter name="command">ls -la</｜｜DSML｜｜parameter>
</｜｜DSML｜｜invoke>
</｜｜DSML｜｜tool_calls>
```

这种回复以前会原样下发给客户端，Agent 循环拿到 `finish_reason: stop` 后
静默停住。现在客户端声明了 `tools` 时，AStudio 走**跨平台共享的文本还原层**
（`server/tools/text_tools.py`，Trae 与 AStudio 共用）：流式用 `Sniffer`、
非流式用 `parse_calls`，把可执行的调用还原成 `delta.tool_calls` /
`message.tool_calls`，正文只留模型真正说过的话；整轮只剩空标签或半截调用
时报 `degenerate_tool_call`，不再下发空正文 + `stop`。没声明 `tools` 的
请求按纯文本处理，一个字都不改写。

同一层还认 DeepSeek 的**原生特殊 token**（分词器级，不是 DSML）：

```
<｜｜tool▁calls▁begin｜｜><｜｜tool▁call▁begin｜｜>function<｜｜tool▁sep｜｜>shell
```json
{"command": "ls -la"}
```<｜｜tool▁call▁end｜｜><｜｜tool▁calls▁end｜｜>
```

`▁` 是 U+2581，竖线可能是全角 `｜` / 半角 `|`、单根或双根；参数载荷可以包在
` ```json ` 围栏里。这族 token 以前一条都认不出来，整段原样漏进正文。单行
写法、一次回复多条调用、以及块前后还有说明文字的情况都已覆盖：块前同一行
有正文视为「格式演示」整段丢弃，行首起块一律当真调用还原。

## 25. 秒悟（Meoo）

原生实现，包在 `server/platforms/meoo/`。协议事实来自社区插件
`magpie-community/plugins` 的 `packages/meoo`（MIT），见
`docs/reference/meoo-ref.txt`。

### 25.1 单区域与模型

单区域，模型名前缀 `meoo/`。对话走 OpenAI 兼容网关
`https://api.meoo.host/meoo-ai/compatible-mode/v1`，请求头 `X-Meoo-Client: cli`。
目录 `GET /models` 有两种形状（`{data:[…]}` / `{models:[…]}`），两种都吃；拉不到
时退回 `qwen3.8-flash` 等内置种子。

### 25.2 三段凭据

| 字段 | 说明 |
| --- | --- |
| `apiKey` | 个人 AK（`meoo_ak_…`），身份与积分，派生 uid 的主凭据 |
| `projectAk` | 项目 AK，调模型网关；缺失时用个人 AK 现场开通并落盘 |
| `cookie` | 网页 Cookie（可选），**只有它能签到**；设备授权拿不到 |

项目 AK 开通：`GET projects` 按选择链复用已开通项目（本人 + `service_access.enabled`
+ `ak_status=active`）→ 复用建了一半的 `token-farm-meoo-*` 项目 → `POST projects`
建项目 → `POST projects/<id>/cloud`（409 = 已开通）→
`GET projects/<id>/cloud/environment` 异步取 `meooProjectApiKey`。
`QUOTA_EXCEEDED` 时只读复用，绝不改动远端。

项目选择链：`MEOO_PROJECT_ID` > 上次选中的项目 > 账号默认项目（identity 的
`defaultProject*`）> 名字像 AI 项目 > 第一个可用项目。显式指定时只认那一个：
列表里没匹配到、或匹配到但读不到 `meooProjectApiKey`，都直接报错，不会悄悄换成
别的项目。

### 25.3 请求体预算与签到

- 网关单请求体 **1 MiB** 硬上限（超限 413）。`fit_body` 按 900 KiB 预算分级裁剪
  （去历史图片 → 单条掐头去尾 → 成组丢最旧消息 → 最后一条也去图 → 按字节兜底），
  `tools` 与最后一条消息始终保留；仍 413 时压一半重试一次；
- 签到：`GET /api/mc/entitlement/init`（Cookie）→ `dailyLoginGranted` /
  `dailyLoginSkipReason`（`ALREADY_GRANTED_TODAY` = 今日已领）；Cookie 为空直接
  `unsupported`，绝不请求；
- 积分批次：`GET /api/mc/entitlement/get`，按 `sourceType`（`DAILY_LOGIN` /
  `SUBSCRIPTION`）与 `expiresDate`（北京时间无时区，按 `+08:00` 解析）展示到期。

## 26. Coze（火山引擎 coze.cn / 桌面端 Coze Claw）

原生实现，包 `server/platforms/coze/`。协议事实来自本机 Coze 桌面客户端 1.1.53 /
1.1.54（1.1.54 起界面品牌显示为「TRAE轻量版」；`app.asar` 主进程 `main.js` 的
`AUTH_COOKIE_NAMES` 与 Cookie 解密逻辑 + renderer `clawService` 的全部端点定义），
并用真实 Cookie 验证过完整链路。

### 26.1 单区域与凭证

模型名前缀 `coze/`，单区域（coze.cn 体系）。凭证是**整段网页 Cookie**：
`sessionid` / `sessionid_ss` / `sid_tt` / `uid_tt` / `odin_tt` 等
（桌面端 `AUTH_COOKIE_NAMES` 全集），至少要有一个 session 类 Cookie 才算有效；
不是开放平台 API Key。请求统一走 `https://lite.trae.cn`（1.1.55 起桌面端
主站；与 `www.coze.cn` 是同一套后端，旧 `.coze.cn` Cookie 实测同样可用）。
两种导入方式：

- 手工导入：整段 Cookie 原样粘贴，或 `{"cookie": "...", "claw_id": "..."}`；
- 本机导入：从 `%APPDATA%\Coze\Network\Cookies`（Chromium v10/v11 AES-GCM，
  master key 在 `Local State` 的 `os_crypt.encrypted_key`，Windows 下由 DPAPI
  保护）只读解密，Chromium >= 130 需剥掉明文前 32 字节的域哈希。
  1.1.55 起会话可能写在 `.trae.cn`（`lite.trae.cn`）而不是 `.coze.cn`：
  两域都有 session 时只取 `.trae.cn`，只有 `.trae.cn` 设备 Cookie 时回退
  `.coze.cn`——与客户端自己的「二选一、不混回放」一致。

### 26.2 对话（三步轮询）

1. `POST /api/coze_claw/resource/select_model` `{claw_id, name}` → `code=0`。
   **不能带 `session_id`**（否则 1000001）；每次调用都选一遍，保证与本次模型一致。
2. `POST /api/coze_claw/message/chat` `{session_id, content}` → `data.message_id`。
   **不能带 `device_info`**：传本地设备信息报 1007005「当前所选设备不在线」，
   传 `{"deviceType":"cloud"}` 报 1000001；适配器不依赖在线设备。
3. 轮询 `POST /api/coze_claw/message/list` `{session_id, size}`：`data.messages[]`
   里 `message_type == "reply"` 的 `content` 是 **JSON 字符串**，二次解析后取
   `message_data.reply.content`，用 `reply_to_message_id` 匹配第 2 步的
   `message_id`。实测约 4 秒出结果；超时 180 秒。

会话用 `POST /api/coze_claw/session/get_main` `{claw_id}` 的 `main_session_id`
（`session/create` 返回 1000003 数据库错误，不用）。`claw_id` 缺省取
`agent/list` 的 `is_main` 条目，取不到回退到内置的已知 claw id。

上游没有 SSE 端点，流式由整段回复切成约 24 字一段的 OpenAI chunk（伪流式）。
`tools` 以提示词形式附在压平文本末尾，模型按约定输出工具 JSON（无原生
function calling）。

### 26.3 积分余额与每日登录积分（签到）

「剩余积分」是 `GET /api/marketplace/trade/credit/balance`（参数
`account_type=2` + `coze_account_id` 取 `/passport/account/info/v2/` 的
`user_id_str`），顶层用 `total_remain_normalized` / `total_balance_normalized`
（旧积分 ÷ 25），到期批次来自 `items[]`。`GET /api/coze_claw/agent/quota`
返回 `{total, used, remaining, status}` 只是 Agent 额度（剩余对话次数，POST
会 404），不能当积分；`/device/agent_computer/quota` 是云端电脑容量，也不用于
余额。

每日登录积分（签到）走 marketplace incentive：
`POST /api/marketplace/incentive/activity/reward`，请求体
`{"activity_types":[1,2],"source":"web_new"}`（1 = 新用户首登奖励，
2 = 每日登录积分）。桌面端的「查询」与「立即领取」是**同一个端点**：
`data.activity_points[]` 给奖励面额（`point_num_normalized` / `point_num` /
`point_num_origin`），`data.activity_grant_infos[]` 里 `activity_type=2` 的条目
给出 `granted_today`（今天是否已领，前端的已领判据）与 `granted_this_time`
（本次调用是否真的发放）。适配器只有 `granted_today` 为真才报成功，只有
`granted_this_time` 为真才计 `earned_credit`；HTTP 200 或 `code=0` 本身不算
到账。`/passport/token/beat/v2/` 只是保活，不是签到。

模型目录 `POST /api/coze_claw/resource/get_model_list` `{claw_id}`
给 `data.models[]`，`name` 就是线上模型名；拉不到时用内置 10 个模型兜底。

### 26.4 Coze ↔ Trae 国内版：共享登录态与积分互通

两代客户端（Coze 桌面端 = TRAE轻量版、Trae CN IDE）登的是同一字节账号：
Coze `/passport/account/info/v2/` 的 `user_id_str`（如 `1607956949108364`）
就是 Trae `uidFusionInfo.newUid` / `GetUserInfo.UserID`，Trae JWT 里的老
`userId` 在 `uidFusionInfo.oldUid` 里。两边积分余额也是同一个钱包——实测
Coze `credit/balance` 的 `total_remain_normalized` 与 Trae
`ide_user_ent_usage` 的 `total_amount - consumed_amount` 完全一致；每日奖励
则是两个入口（Coze `activity/reward` 与 Trae `checkin_credits/claim`），都
计到同一余额。

凭据不通用的是**形式**而不是账号：Trae CN 的 `iCubeAuthInfo` JWT /
`refreshToken` 不能调 `coze.cn` / `lite.trae.cn` 接口；反过来，Coze 桌面端
整段 Cookie（`.coze.cn` 或 1.1.55 新登录写的 `.trae.cn`）可以当 Trae 国内版
凭据用（实测 `api.trae.cn` 的 `GetUserInfo`、签到状态、权益、`llm_raw_chat`、
`create_agent_task` 以及 `trae-api-cn.mchost.guru` 的会话接口都认）。

因此 token-farm 的 Trae 适配器支持 **Cookie 模式**（`realm=cn`）：

- 导入：`POST /api/platforms/trae/accounts/import` 接受
  `{"cookie": "sessionid=...; ...", "realm": "cn"}`，也支持整段 Cookie 直接
  粘贴（`supports_cookie_import=true`）；没有 `uid` 时用 Cookie 调一次
  `GetUserInfo` 取 `UserID`（融合后的 business uid）并落盘 `businessUid` /
  `oldUid`。`GET /api/platforms/coze/accounts` 与 Trae 账号都会回
  `shared_uid`：两边相等即同一账号、同一积分池。
- 互通：Coze 与 Trae 的账号各自独立导入、独立管理，**不会**把 Coze 的 Cookie
  自动写入 Trae。需要同时用 `traecn/<模型>` 时，在 Trae 面板里手动粘贴同一段
  Cookie（Cookie 模式）即可；Trae 已有 `businessUid` / `uid` 相同的账号（比如
  从 Trae IDE 导入的 JWT 账号）时也不会被改写。两边 `shared_uid` 相等只表示
  同一账号、同一积分池。
- 鉴权：没有 `token` 时 `auth_headers` / `chat_headers` / `solo_headers` /
  agent-v3 统一发 `Cookie: ...`，不发明文 token 头；`_ensure_token` 直接跳过
  `ExchangeToken`（不轮换 refreshToken，也就不会把本机 Trae IDE 蹬下线）；
  「刷新」按钮变成向上游探活并补昵称。
- 积分 / 签到 / 对话 / 目录全部复用现有 Trae 协议端点；`credits()` 与 Coze
  返回同一余额，两个平台的每日奖励各自可领。

## 27. DevEco Code（华为 DevEco Studio 内置 AI 编码）

原生实现，包 `server/platforms/deveco/`。协议事实来自社区实现
[`misakano7545/deveco2api-panel`](https://github.com/misakano7545/deveco2api-panel)
（Go，2026-10 核对），并用 `CC11001100/DevEcoCodeGenie2Api`、`XxxXTeam/deveco2api`
等实现交叉核对；登录 / 令牌部分另外按本机安装的官方 CLI（`@deveco/deveco-cli`）
对齐。来源与锚点见 `docs/reference/refs.json` 的 `sources.deveco`，逐条协议
笔记见 `docs/reference/deveco-ref.txt`。

### 27.1 单区域与凭证

模型名前缀 `deveco/`，单区域（`cn.devecostudio.huawei.com`，没有国际站）。
凭证是华为账号的 **`accessToken`**（对话与模型目录的 `Authorization: Bearer`），
以及约 30 天有效的 **`jwtToken`**（用于换发 accessToken）。导入接受：

- `accessToken` 单独（能对话，过期后重新导入）；
- `jwtToken` 单独（导入阶段同步换一次 accessToken；换发失败不阻断导入，
  账号仍可点「刷新」再试）；
- 两者一起：`{"accessToken": "...", "jwtToken": "...", "refreshToken": "...", "userId": "..."}`。

也可以点「从本机导入」直接读本机官方 CLI（`devecocli auth login`）的登录态：
CLI 把 jwtToken 加密存在 `~/.config/deveco-cli/token.enc`（AES-256-GCM，
数据密钥再由 `~/.local/share/deveco-cli/keys/<kekId>.bin` 包裹），面板只读
解开、取出 jwtToken，再按上面的「只贴 jwtToken」路径导入。

`refreshToken` 一起落盘，但参考实现只用 JWT 续期。换发端点是
`GET /authrouter/auth/api/jwToken/check`（`refresh: true` + `jwtToken` 请求头），
返回 `{status, userInfo:{accessToken, refreshToken, userId, name, realName}}`。
`realName` 为 `false`（未实名）时可能登录成功但对话 403，适配器不伪造实名状态，
只把上游错误原样暴露。

### 27.2 网页登录（OAuth 回环回调）

1. 生成 16 字节随机 `code`，起一个本机回调 HTTP 服务。端口先让内核分配空闲
   端口（与官方 CLI 的 `listen(0)` 一致），失败才回落到 `10101` / `34567`–`34570`；
2. 打开
   `/console/DevEcoIDE/apply?port=<port>&appid=1009&code=<secret>`，
   用户在浏览器完成华为账号登录（`appid` 1009 是官方 CLI、1008 是 IDE 插件，
   登的是同一个账号、同一张授权页）；
3. 浏览器回调本机，带 `code` / `tempToken` / `siteId` / `quit`。`code` 必须
   与本次 secret 一致（常量时间比较），`siteId` 只支持 `1`（中国区），
   `quit` 表示用户取消；
4. `tempToken` → `jwtToken`：`GET /authrouter/auth/api/temptoken/check`，
   响应是**裸 JWT 文本**；
5. `jwtToken` → `userInfo`：同上的 `jwToken/check`；
6. 回调是**表单 POST**，地址栏里没有参数。界面默认走面板内登录中继
   （授权页与回调都经面板转发，远程部署也能用）；把浏览器地址栏的完整回调
   链接粘回来（`login_submit_callback`）只作兜底。

### 27.3 对话与协议翻译

流式与非流式是两个路径：

- `POST /sse/codeGenie/maas/v2/chat/completions`
- `POST /sse/codeGenie/maas/v2/no-stream/chat/completions`

请求头除 `Authorization` 外还要 `Chat-Id`（32 位小写 hex）、`Session-Id`、
`x-deveco-client: cli`、`x-deveco-project: global`、`x-deveco-request`（每条消息
唯一）、`x-deveco-session`、`User-Agent: deveco/0.2.0`、`lang: en`。ID 由时间戳
生成：`ses_` / `msg_` + 12 位 hex + 14 位 base62。

请求体只保留白名单字段：`model`、`messages`、`max_tokens`（默认 32000）、
`stream`、`stream_options{include_usage}`、`tools`、`tool_choice`（只认字符串
`none` / `auto` / `required`，对象形式归一）、`temperature`、`top_p`、
`frequency_penalty`、`presence_penalty`、`stop`、`seed`。消息只保留
`role` / `content` / `name` / `tool_calls` / `tool_call_id` / `function_call`。

多模态只有 `Qwen3_VL_235B_A22B_Instruct` 收 `image_url`；其余模型带图会 403
`ModelServiceError`，适配器把 content 数组压成纯文本（图片写成 `[image: url]`）。

GLM-5.3 把思维链写在 `content` 里，以 `</think>` 为界：流式先缓冲到标记，之前
的内容转成 `reasoning_content` 帧，之后的正文保留在 `content`；没有标记时整段
仍按 `content` 发出，不丢字。非流式原地拆分到 `message.reasoning_content`。
SSE 里可能出现的 `id: N` 行会被丢掉，其余帧重新序列化为标准 `data: {...}`。

错误有三种形态：HTTP 4xx/5xx + JSON、HTTP 200 + SSE `error` 帧、HTTP 200 +
裸 JSON error。`error.type == "UserSessionLimitExceeded"` 映射 429；错误 `code`
是 400..599 时原样透传；其余 502。

### 27.4 模型目录与限流

`GET /codeGenie/modelConfig?localVersion=0&pluginVersion=CLI.0.2.0` 返回
`{success, body:{inner_models:[{group_name, model_configs:[{model_id, ...}],
task_default_model_map:{blacklist}}]}}`；`blacklist` 是逗号分隔的模型名，命中
的模型不下发。`thinking_mode == "on"` 或 `reasoning_effort` 非空即标记为支持
思考。目录拉不到时回退内置快照（GLM-5.1 / GLM-5.3 / deepseek-v4-flash /
Qwen3-VL-235B），不把「目录失败」当成「账号失效」。

上游按「新建会话」限流：新会话约 5 次/分就会 429，复用同一 `Session-Id` +
`Chat-Id` 才能接近官方 50 次/分。本适配层默认**不复用会话**（与参考实现默认
一致），每次请求新建会话，由选号层负责换号 / 冷却。

### 27.5 任务与余额

DevEco Code **没有签到、没有积分 / 余额接口**：`checkin` 明确返回
`checkin_unsupported`，`credits` 报不支持，`usage` 返回
`entitlement.quota_known = false`，只给出脱敏后的 accessToken 预览。
401 时先用 `jwtToken` 换发一次 accessToken 再重试同一账号；仍失败才交给
选号层标记失效 / 换号。

## 28. 魔搭 ModelScope（魔搭社区）

原生实现，包 `server/platforms/modelscope/`（`constants.py` / `store.py` /
`client.py` / `catalog.py` / `adapter.py`）。

### 28.1 双站与凭证

| 区域 | 网页 / 目录站 | 推理 API | 对话模型前缀 |
| --- | --- | --- | --- |
| 国内站 `cn` | `https://modelscope.cn` | `https://api-inference.modelscope.cn/v1` | `modelscopecn/` |
| 国际站 `global` | `https://www.modelscope.ai` | `https://api-inference.modelscope.ai/v1` | `modelscopeai/` |

旧式 `modelscope/` 按账号池自动选区域，`modelscopecom/` 视为国际站。两站
账号体系独立，同一段 `ms-…` 令牌只对签发它的站点有效，因此 uid 种子包含区域
（`ms_` 前缀 + 区域 + 令牌哈希），账号按 `realm` 分池，显式复用另一区 uid 会报
`realm_mismatch`。

鉴权使用同一段 `ms-…` 访问令牌：推理链路（对话 / 模型目录）用
`Authorization: Bearer`；网页链路（签到 / 余额 / 账单 / 今日用量）用
`Cookie: m_session_id=<token>`；`/openapi/v1/users/me` 用 Bearer。导入接受裸
令牌、`Bearer …` 或整段 Cookie 并清洗；不做网页登录 / 扫码 / 自动注册。

导入能力位：`supports_key_import=True`、`supports_cookie_import=True`、
`import_fields=('key', 'cookie')`。`import_account` 按输入形状分流：`ms-…`
令牌（含 `m_session_id=ms-…`）存进 `apiKey`；其余整段网页 Cookie（含
`m_session_id=…; xsrf=…` 或裸会话 JWT）存进 `cookie`，两种凭据分开落盘。
只贴网页 Cookie 时，导入阶段同步调用网页令牌接口：

| 用途 | 接口 | 口径 |
| --- | --- | --- |
| 列出访问令牌 | `GET /api/v1/users/tokens/list`（Cookie） | `Data.SdkTokens[*]` 含 `SdkTokenName` / `SdkToken`（完整 `ms-…`）/ `ExpiresAt` / `Scope` |
| 新建访问令牌 | `POST /api/v1/users/tokens`（Cookie） | `{TokenName, ExpireMonths: 1200, Scope: 'api-inference'}`；清单为空时才建 |
| 验证网页会话 | `GET /api/v1/users/info`（Cookie） | 只读用户信息，**不触发签到**（区别于 `login/info`） |

自动获取规则：清单里已有未过期令牌时优先选 `api-inference`，其次 `write` /
`admin`，`read` 最后；没有可用令牌就新建一把（必要时回读清单）。换不到不
阻断导入（账号仍可用 Cookie 签到 / 查余额）；「刷新」与对话前会重试，拿到后
回写 `apiKey`。发网页请求时整段 Cookie 原样回放，Cookie 里带 `xsrf` /
`csrf_token` 时自动补 `X-XSRF-TOKEN` 头。

### 28.2 模型目录与计费

- `GET {api}/models` 只返回模型 ID，命名空间与大小写敏感
  （`Qwen/Qwen3.5-27B`、`zai-org/GLM-5.2`），对外 id 保留多斜杠形态，按
  `realm` 独立缓存（`platforms.modelscope.models.<realm>`）。
- 元数据（上下文窗口、多模态、是否思考、单次魔粒价格）来自实测快照
  `_SEED_ROWS`，未知 ID 不猜；`HIDDEN_MODELS`（实测不可用）与
  `IMAGE_MODELS`（图片生成 / 编辑）不进入对话目录。
- 计费按 **魔粒 / 次**：已知单价的模型在成功响应中注入 `usage.credit`——
  非流式写入 `usage.credit`，流式在携带 usage 的末帧写入，若上游未回 usage
  帧则补发一帧 `choices: []` 的 OpenAI 形状末帧。未知单价（`rate=None`）不注入。

### 28.3 签到、积分与用量

| 用途 | 接口 | 口径 |
| --- | --- | --- |
| 触发签到 | `GET /api/v1/users/login/info`（Cookie） | 调用本身幂等触发当日发放 |
| 核对到账 | `GET /openapi/v1/magicubes/transactions`（Cookie） | `type=EARN`、`rule_key ∈ {daily_active, aliyun_bindlogin}`、`gmt_created` 为北京时间当日 |
| 余额 | `GET /openapi/v1/magicubes/balance` | 先 Bearer，401/403 回退 Cookie；取 `available_balance` / `total_balance` / `frozen_amount` |
| 今日用量 | `GET /api/v1/inference/rate-limit`（Cookie） | `currentUsagePerDay` |
| 用户信息 | `GET /openapi/v1/users/me`（Bearer） | 刷新时补昵称 / 邮箱 |

签到先读账单：今日已有发放记录则直接返回 `already=True`、`earned_credit=0`；
否则调用登录接口触发，再查账单核对实际到账（首次未查到会等待后复查一次）。
**登录接口返回 200 不等于签到成功**：账单仍未查到发放记录时如实返回
`ok=False`（`checked_in=False`），不写成功记录、不虚报收入；国际站没有账单
回读时同样按未确认处理。

### 28.4 错误与调度

- 401 `Please bind your Alibaba Cloud account before use` → `aliyun_unbound`：
  账号未绑阿里云，令牌可能有效，**不标过期**，换下一个账号重试。
- 其余 401 → `login_expired`（令牌无效或站点不匹配），标失效并换号。
- 403 → `risk_control`：风控拒绝，不冻号、不标过期，换号可能有效。
- 404 → `model_not_found`：多为模型 ID 写错（大小写 / 命名空间），不换号重试。
- 402 → `credits_exhausted`：冷却 10 分钟；429 → `rate_limited`：按
  `Retry-After`（或平台默认）冷却；5xx → `upstream_error` 按 5xx 冷却。
- 对话请求按 `realm` 选号，`modelscopecn/` 只选国内站账号，
  `modelscopeai/` 只选国际站账号；旧 `modelscope/` 两区都在池里并优先认识该
  模型的区域。流式经 `client.iter_chunks` 解析成 chunk dict 后由
  `openai_sse` 组帧输出。

## 29. LobsterAI（网易有道龙虾）

原生实现，包 `server/platforms/lobsterai/`（`constants.py` / `store.py` /
`catalog.py` / `client.py` / `login.py` / `adapter.py`）。协议事实来自社区
实现与官方桌面端文档，详见 `docs/reference/lobsterai-ref.txt`。

> **官方条款提示**：LobsterAI 官方的使用条款不允许第三方插件转接上游，接入
> 本适配器的账号可能因此受限或封禁。本仓库只做协议实现，不绕过任何限制。

### 29.1 单区域与凭证

- 单区域平台（`realm_aware=False`），模型名前缀 `lobsterai/`；接口在
  `https://lobsterai-server.youdao.com`。
- 凭据是 `accessToken`（JWT）与 `refreshToken`；续期走
  `POST /api/auth/refresh`，响应可能轮换 refresh，缺省沿用旧值；401 或业务码
  `40100` / `40101` 视为登录失效。access 过期前 2 分钟先续期再发。
- 导入接受裸 accessToken、`Bearer …`、`Authorization: Bearer …`，或登录回调
  的授权码（同步调 `POST /api/auth/exchange`）。账号 uid 以 `lb_` 开头，同一
  userId / access / refresh 重复导入会覆盖同一条记录。
- 企业账号（`accountMode=enterprise`）的对话头带
  `X-LobsterAI-Account-Mode: enterprise` 与 `X-LobsterAI-Enterprise-Id`。

### 29.2 对话与思考档位

- 对话 `POST /api/proxy/v1/chat/completions` 是 OpenAI Chat Completions 形状，
  但上游**只接受流式**（`stream:false` 返回 500）：请求体强制 `stream:true`，
  非流式请求由客户端聚合整条流回单个响应。
- 模型目录 `GET /api/models/available` 归一后过滤虚拟模型（`yd-fast` /
  `yd-ultra`）与 `accessible === false` 的条目；上下文取
  `contextWindowOptions` 最大值。Kimi K3 固定 1,048,576 上下文 / 输出，按
  Magpie 契约剥离思考 / 采样字段并设 `reasoning_effort=max`。
- 思考档位：顶层 `thinking` / `reasoningEffort` 剥掉，包进
  `lobsterai_options: {version:1, thinking:{level}}`；重试阶梯
  default → `high` → 完全不带 `lobsterai_options`（按模型进程内记忆形态）。
- 流首错误预读：HTTP 200 流首的 `event:error` / `proxy_error` /
  `upstream_error` 按 `classify` 映射，40301 换号、401 登录失效、封禁词表
  为 403。
- 流中额度 / 推广文案整行替换成中立 error 事件（`upstream_quota`），并给账号
  硬冷却 12 小时（`QUOTA_COOLDOWN_SECONDS`）。

### 29.3 签到、积分与用量

| 用途 | 接口 | 口径 |
| --- | --- | --- |
| 签到活动位 | `GET /api/client-activities/slot` | `slotState=available` + `activityType=daily_check_in` |
| 签到上下文 | `GET /api/client-activities/{code}/context` | `claimedToday` / `claimedCredits`；`until` = 北京时间次日 0 点 |
| 领取 | `POST /api/client-activities/{code}/actions/check_in` | 幂等 `idempotencyKey`；51104 视为已领，51106 重读 context 重试，51102 登录失效 |
| 余额（权威） | `GET /api/user/profile-summary` | `totalCreditsRemaining` 与 `creditItems[]` |
| 套餐额度 | `GET /api/user/quota` | `limit/used`、免费 / 月度 / 日度字段、套餐与周期结束时间 |
| 邀请进度 | `GET /api/invitation/progress` | 面板展示用 |

`usage` 的 `entitlement.quota_known` 在快照可读时为 `true`；余额接口与额度
接口都失败时如实报错，不把「查不到」写成 0。签到 401 会把账号标为
`登录已失效`。

### 29.4 网页登录与回调

- OAuth 授权码 + 本机回环：登录页地址从 Overmind 查询（失败回落
  `https://lobsterai.youdao.com/portal#/login`），`state` 为 24 字节 urlsafe
  随机串，回环地址 `http://127.0.0.1:<port>/auth/callback` 只认 GET。
- 回调缺 code → 400；state 不等 → 400；其它路径 404；非 GET 405。
- 远程部署兜底：`login_submit_callback` 接收粘贴的回调地址 / 查询串 / 裸授权
  码，经 `parse_callback_input`（state 校验）后走同一单飞兑换路径。调用方可
  传 `callback_port` 让客户端托管端口，服务端不再绑端口。

### 29.5 错误与调度

- 402 或命中额度词表 → 硬冷却 12 小时；429 → 短冷却；5xx → 换号；
  401 → 标失效并换号；其它 4xx → 原状态上抛不换号；`_chat_once` 遇到 401
  且账号有 refreshToken 时会先续期一次再重试同一账号。
- 续期巡检 `refresh_lobsterai_all`：按 JWT `exp` 进入 2 小时窗口才调
  `/api/auth/refresh`；没有 refreshToken 的账号跳过，到期后重新导入 / 网页
  登录。
- 注册为 `lobsterai` 原生平台，配置组沿用 `_NATIVE_POOL`。

## 30. QuWork（qurvis）

原生实现，包 `server/platforms/quwork/`（`constants.py` / `store.py` /
`catalog.py` / `client.py` / `login.py` / `desktop.py` / `adapter.py`）。协议
事实来自两个 MIT 社区实现（`Practice019/magpie-quwork` 与
`Haruka06317/dsh-connect-quwork`），只取协议、原生重写，详见
`docs/reference/quwork-ref.txt`。

### 30.1 单区域与两段凭据

- 单区域平台（`realm_aware=False`），模型名前缀 `quwork/`，账号 uid 前缀
  `qw_`，配置组沿用 `_NATIVE_POOL`。
- **两个 base 必须分开**：模型面 `https://llm.quwork.cn/v1`（对话 / 模型目录，
  Bearer `llmToken`）；平台面 `https://llm.rrzu.com`（登录 / 积分 / 签到 /
  续期，Bearer 平台 `token`），平台面 5xx 或网络失败时才依次重试
  `https://qurwork-llm.rrzu.com`，4xx 与业务失败不换 host。
- **两段 token 用途分离**：`llmToken`（`sk-…`）调模型但读不到积分，也是派生
  uid 的主凭据；`token`（平台 token，通常是 JWT）查积分 / 签到 / 续期但不能
  调模型，约 2 小时过期。导入可只给一种——只配 `llmToken` 能对话 / 拉目录但
  没有积分与签到，只配平台 token 只能签到 / 查积分（前端按「仅签到」归组）。
- 导入接受 `llmToken` / `llm_token` / `key` / `apiKey` 与 `token` /
  `platform_token` 等别名；`accessToken` 默认当模型凭据，若它很长且不像
  `sk-…` 则改判成平台 token。同一 `llmToken` / 平台 token 重复导入覆盖同一条
  记录。
- 平台 token 续期：`expire` 缺失按 2 小时；有 JWT `iat` 时剩余 ≤ 总有效期 50%
  才续，否则剩余 ≤ 1 小时；`GET /api/user/refresh` 用旧 token 换新 token，只
  覆盖 `token` / `expire`，**绝不动 `llmToken`**；60 秒内最多续一次，续期失败
  只记 `tokenRefreshAt` 并继续用旧 token。
- 平台 token 401 只记 `platformState=expired`，不影响对话与换号；`llmToken`
  401 才标 `loginState=登录已失效` 并由网关换号。

### 30.2 模型面与请求体

- 模型目录 `GET /v1/models` 是标准 OpenAI 形状但字段很少；按 id 与内置快照
  合并（补齐上下文 / 输出上限 / 图像能力 / 思考能力），追加快照里有、在线
  没有的模型；整表拉不到时回落 12 条内置表，默认模型 `deepseek-flash`。
- 上游**只实现流式**：请求体强制 `stream:true` 并补
  `stream_options.include_usage`；流式直接透传上游 SSE，非流式由 `client.chat`
  读完再聚合，工具调用按 `index` 拼接 `arguments`。
- 思考开关：deepseek 系默认 `thinking:{type:enabled}` +
  `reasoning_effort:"high"`，显式关则 `thinking:{type:disabled}`；glm / qwen
  只在显式关时发 `thinking:disabled`；kimi / MiniMax / Doubao 剥离所有思考
  字段。`reasoning_effort:"off"` 会被上游 HTTP 400 拒掉，统一改写成
  `thinking:disabled`。
- 请求头：模型面带 `X-QurWork-Env: prod`、`X-QurWork-Version: 1.7.5` 与
  `pi/1.5.0 (win32; node/v22.19.0; x64)` UA；平台面 / 登录只带 `Accept` /
  `Content-Type` / UA，**不带** `X-QurWork-*`（带上会触发阿里云滑块）。

### 30.3 积分、续期与签到

| 用途 | 接口 | 口径 |
| --- | --- | --- |
| 积分 | `GET /api/user/self` | `data.points_entitlement.total_points`（字符串），另给永久 / 限时与订阅；`amount` / `quota` 恒 0，不读 |
| 续期 | `GET /api/user/refresh` | → `{token, expire}`，只换平台 token |
| 签到状态 | `GET /api/user/daily-reward/status` | `claimed` / `can_claim` / `points` / `consecutive_days` / `next_refresh_at` |
| 签到领取 | `POST /api/user/daily-reward/claim` | 只回 `granted` / `points` / `consecutive_days`，不回 `next_refresh_at` |

- 余额按预付费钱包处理：`credits` / `remain` 来自 `total_points`，不发
  `limit` / `used`，避免被算成「已用 100% / 剩余 0%」；`breakdown` 给永久 /
  限时，按 `credits_ttl` 缓存，导入时清缓存。
- 签到先读 status；`can_claim=false` 时按 `claimed` 报「今日已签到」或上游
  说明；领取后必须**再读一次 status**，`claimed=true` 才报成功（claim 成功 ≠
  到账），返回的 `next_refresh_at` 取自回读。领取被拒（风控 / 未绑微信）如实
  抛错，不伪造成功。
- 查询 / 签到时平台 token 遇到 401，会强制续期一次再重试同一个号；平台调用
  失败只影响积分 / 签到功能，不冻结对话。

### 30.4 网页登录（手机号 + 短信验证码）

- 只有短信登录（没有二维码 / 授权页）：`login_start` 建内存会话，
  `login_send_code` 发码，`login_submit_code` 校验并落盘；会话只在内存里，
  进程重启需重新发码。
- 发码 `POST /api/sendVerifyCode` 为 form-urlencoded
  （`phone=<11位>&type=login`），`success === true` 才算成功；「发送过于频繁」
  是业务回执，原样透给用户。同一会话 60 秒内只能发一次、最多 5 次；连续输错
  5 次作废，需重新发起。手机号只支持大陆 11 位。
- 登录 `POST /api/user/client/login`（JSON）返回 `token` + `llm_token` +
  `expire` + `user`；**登录即注册**，成功后走与手工导入相同的落盘路径。
- `device_identifier = sha256("quwork-sha256-v1:" + 机器标识)`；服务端只能
  对齐服务器设备，不假装是用户本机。

### 30.5 本机导入与调度

- 只读两处本机文件：`%APPDATA%\qurwork-desktop\qurwork-desktop.sqlite` 的
  `auth_session.session_json`（`llmToken` + `accessToken` + 毫秒
  `expiresAt`，以 `mode=ro` 打开）与
  `~/.qurwork-desktop-dsh/.dsh/.credentials.yaml` 的 `QURIVS_LLM_API_KEY`。
  两处合并成一个账号，`llmToken` 优先 sqlite（客户端当前在用的），yaml 只补
  模型密钥；两处 `llmToken` 不同则视为两个账号分别导入。目录可用
  `QUWORK_USER_DATA_DIR` / `QUWORK_DSH_HOME` 覆盖。
- 402（余额耗尽）按 `EXHAUSTED_REST`（30 分钟）冷却；429 / 5xx 走通用冷却与
  换号；`llmToken` 401 标失效换号；平台接口 401 只影响平台功能。
- 不进 `renew.py` 定时巡检（见 §6.2）：平台 token 由适配器在查积分 / 签到时
  惰性续期；对话只认 `llmToken`，不需要定时任务。

## 31. 华为云果办 OfficeAce（OfficeClaw · AgentArts）

原生实现，包 `server/platforms/officeace/`（`constants.py` / `signer.py` /
`dpop.py` / `store.py` / `catalog.py` / `client.py` / `login.py` /
`desktop.py` / `adapter.py`）。协议事实来自五个 MIT 社区实现
（`Practice019/magpie-officeace`、`hxgh776/dsh-connect-officeAce`、
`L0NE-6/OfficeAce-Daily`、`theseaiying/magpie-officeace-plugin`、
`tastypear/magpie-officeace-aksk`），只取协议、原生重写，详见
`docs/reference/officeace-ref.txt`。

### 31.1 单区域与两组凭据

- 单区域平台（`realm_aware=False`），模型名前缀 `officeace/`，账号 uid 前缀
  `oa_`，配置组沿用 `_NATIVE_POOL`。
- **三个域不能混**（打错域只会 404 `APIGW.0101`）：
  - CLAW 域 `https://agentarts.cn-southwest-2.myhuaweicloud.com`：登录 /
    授权码 / 权限校验 / 接入模型；
  - 华为云 STS `https://sts.cn-north-4.myhuaweicloud.com/v1/oauth2/tokens`：
    授权码或 refresh token 换 STS 临时凭据（必须带 DPoP）；
  - 推理域（凭据里的 `model_api_url_base`）：模型目录 / 对话，以及**订阅面**
    的额度 / 签到 / 倍率。
- **两组凭据用途分离**：
  - 模型网关 Basic 凭据 `modelAppKey` / `modelAppSecret`：对话与
    `/v2/models`，**不过期**，但不能查额度 / 签到，也是派生 uid 的主凭据；
  - 订阅面 STS 三元组 `access` / `secret` / `securityToken` + `projectId`：
    额度 / 签到 / 倍率，约 1 小时过期，由 `refreshToken` 续（**一次性轮换**，
    与 `dpopJwk` 绑定）。
  导入可只给模型凭据——能对话 / 拉目录但没有积分与签到；只有模型凭据的账号
  `can_subscribe=false`，前端按「仅对话」呈现，绝不伪造 0 额度。
- 导入接受 `modelAppKey` / `model_app_key` / `appKey` / `key` / `apiKey` 与
  `modelAppSecret` / `appSecret` / `secret` 等别名；`key` 里带冒号时按
  `key:secret` 拆开；`Authorization: Basic …` 优先于 `api_key`。`token` 这个
  通用别名有歧义：看起来像 STS（很长且不是 JWT 三段式）就当 `securityToken`，
  否则当订阅面 `refreshToken`。重复导入按 `modelAppKey` / `refreshToken` /
  `access` 归到同一条记录。
- **`refreshToken` 只在明确给了新值时才覆盖**：补模型凭据、改备注都不会清掉
  还能用的续期密钥。

### 31.2 模型面与请求体

- 推理域基址 `maas_base()` 要认三种形态：裸域名补 `https://`、带 `/v1` 或
  `/v2` 后缀剥掉、空串回退 `https://api.modelarts-maas.com`。漏掉第一条报
  `Failed to parse URL`。
- 鉴权是 `Authorization: Basic base64(appKey:appSecret)`，**不是** Bearer。
- 上游是**原生 OpenAI 协议**：`/v2/chat/completions`（`/v1` 会落到
  `/inference/v1/chat/completions`，对 deepseek-v4.1-flash 等模型回 404
  `ModelArts.81016`；MaaS V1 已停止演进，统一走 V2），SSE 里
  `reasoning_content` / `tool_calls` / usage 都是标准字段，所以对话不做任何
  形状翻译，只剥掉 `officeace/` 前缀并补 `stream_options.include_usage`。
- 出站 UA 必须是**完整 Chrome UA**：网关按 `<产品名>/<版本>` 形态识别第三方
  客户端，命中即 403 `TM.00000001`。UA 不参与签名。

### 31.3 模型目录（37 条里只有 7 条能调）

- `/v2/models` 实测回 37 条，多数是图像 / 视频 / embedding / rerank 或该账号
  没权限的占位。用订阅面的 `/v1/model-token-rates` 当白名单过滤——把选不了的
  模型列出来比少给更糟。
- ⚠ 倍率表的 `model_name` 带**尾部换行**（`"kimi-k3\n"`），必须 trim，否则
  一条都匹配不上。
- 倍率表返回空表 = **从未拿到过**（不是「没有模型有倍率」）：保留上一份缓存
  并重置 20 分钟计时，不拿空表当权威清单；整条链路拿不到就退回内置的 7 条
  （`glm-5.3-flash` x0.08 … `kimi-k3` x2.38，全部 1M 上下文 / 128K 输出 /
  纯文本），默认 `glm-5.3`。

### 31.4 额度、续期与签到

| 用途 | 接口 | 口径 |
| --- | --- | --- |
| 额度 | `GET /v1/subscription` | `skus[].quotas[]` 里 `sku_attr_code == officeace_points` 的套餐桶（`sku_value` 总额、`current_value` 已用）+ `bonus_skus[]` 活动桶 |
| 签到 | `POST /v1/subscription/bonus/claim` | 2xx 且 `bonus_skus` 非空 = 本次领到；2xx 且为空 = **今天已领**（`credit:0`） |
| 倍率 | `GET /v1/model-token-rates` | `{model_name: cost_coefficient}`，20 分钟缓存 |
| 续期 | STS token 端点 | `grant_type=refresh_token` + DPoP，一次性轮换 |

- 额度分桶：套餐桶 + 活动桶各自有总额 / 已用 / 剩余 / 到期；`.trial` 后缀的
  套餐**不带到期时间**（试用不过期语义），照实留空不猜。已过期桶仍列出但**不计
  入**剩余 / 总额；全部过期时退回按全部桶算，避免显示成 0 剩余。
- 查询失败**不吞**：带原因抛出，由调用方显示。静默变 0 会被当成空号排到队首。
- 签到幂等：2xx + 空 `bonus_skus` 报 `claimed` + `credit:0` 并盖当天时间戳，
  不重复记账、不编造 streak；非 2xx 报 `failed` 并带出上游文案。因为响应可能
  不回点数，签到前后各读一次订阅，用总额增长兜底核对（接口报了点数以接口为准）。
- 续期：`refresh_token` 一次性轮换且与 DPoP 私钥 / `client_id` 绑定，
  **先落盘再使用**（落盘失败就中止，否则这个账号永久废掉）；60 秒内最多续一次
  （并发续期会把 token 换废）；剩余 ≤ 总有效期 50% 才续；`STS5.1806` /
  `ExpiredRefreshToken` = 已消费 → 只能重新登录。续期失败只记
  `tokenRefreshAt` 并继续用旧 STS。

### 31.5 网页登录（华为云 OAuth2 PKCE + DPoP，云端 state 轮询）

- `login_start` 先 `POST /v1/claw/auth/state` 登记 state，再生成 PKCE 对与
  DPoP 私钥，返回 `https://auth.huaweicloud.com/authui/login.html?service=…`
  的授权页地址；用户在自己的浏览器里登录。
- 授权码由**云端 state 轮询**取回（`GET /v1/claw/auth/code?state=…`，404 /
  空 code = 继续等），**没有本机回环回调**——服务端可以跑在任意机器上。因此
  适配器不声明 `login_submit_callback`，前端只显示链接 + 轮询状态。
- 拿到 code 后：STS 换凭据 → `GET /v1/claw/client-permission-validate` 读
  MaaS 的 `model_app_key` / `model_app_secret` / `model_api_url_base`；没给
  model_info 时自动 `POST /v1/claw/client-subscription`「接入模型」一次（与
  客户端登录后点「接入华为云 MaaS 模型」同一个端点，幂等）。
- 会话只在内存里，进程重启需重新发起；轮询上限 10 分钟。

### 31.6 本机导入与调度

- 只读果办桌面端的 `models.json`：`<root>/<账号ID>/models.json`，`<root>`
  候选 `~/.office-claw/.jiuwenclaw/config/routing_state/users`、
  `~/.office-claw/config/routing_state/users`、
  `~/.jiuwenclaw/config/routing_state/users`（`OFFICEACE_CLIENT_DIR` 可覆盖）。
  认三种形状：`[{api_base, api_key:"key:secret"}]`、
  `custom_headers.Authorization = "Basic …"`（优先）、
  `providers.*.model_auth_info.{model_app_key, model_app_secret, model_api_url_base}`。
- **有意只取一半**：不做 `storage.sqlite` 的 DPAPI `session.cookie` 解密——
  那属于读用户系统机密、换机器就废，而且模型网关凭据已经够对话。因此桌面端
  导入的账号**能对话、不能签到 / 查额度**（`can_subscribe=false`），前端与
  管理端文案都明说这一点。
- 402（余额耗尽）按 `EXHAUSTED_REST`（30 分钟）冷却；429 / 5xx 走通用冷却与
  换号；模型网关 401 标 `loginState=登录已失效` 并由网关换号；订阅面 401 只
  影响额度 / 签到，不冻结对话。
- 不进 `renew.py` 定时巡检（见 §6.2）：订阅凭据由适配器在查额度 / 签到时惰性
  续期，且**刻意不做定时巡检**——一次性 refresh token 被并发续两次就换废了。

## 32. 蚂蚁数科 DTMaaS（Ant Digital MaaS）

原生实现，包 `server/platforms/dtmaas/`（`constants.py` / `store.py` /
`catalog.py` / `client.py` / `adapter.py`）。协议事实来自社区实现
`ikashana/magpie-dtmaas-auth` 与 `LxxfyHcc/dsh-antdigital-credits`（另有
`magpie-maas-antdigital` / `magpie-maas` / `opencode-antdigital-auth` /
`opencode-antmaas-auth` 交叉核对），只取协议、原生重写，详见
`docs/reference/dtmaas-ref.txt`。

### 32.1 单区域与两组凭据

- 单区域平台（`realm_aware=False`），模型名前缀 `dtmaas/`，账号 uid 前缀
  `dt_`，配置组沿用 `_NATIVE_POOL`。
- **两条链路、两组凭据用途分离**：
  - 模型网关 `https://maas-api.antdigital.com/v1`：`apiKey`（`sk-…`，
    `Authorization: Bearer`），走 `/chat/completions` 对话与 `/models` 目录；
  - 控制台 `https://maas.antdigital.com`：会话 `cookie` + `tenantId`，走
    `/onexapi/common/spi/userInfo` 解析租户、`/api/v1/tenants/{tenantId}/credit/plan/overview`
    查 Credits 余额与套餐到期。
- 导入字段 `('key', 'cookie', 'tenantId')`（`supports_key_import=True`、
  `supports_cookie_import=True`）：别名接受 `apiKey` / `api_key` / `key` /
  `token` / `secret`、`cookie` / `console_cookie` / `consoleCookie` /
  `session`、`tenantId` / `tenant_id` / `tenant`；API Key 与 Cookie 至少给一个。
  Cookie 归一化逐行、非回溯地识别 cURL `-H` / `-b`、JSON `"cookie"="…"`、
  PowerShell `cookie = "…"`、`Cookie:` 行，最后才退回整段文本。
- 只有控制台 Cookie 的账号允许保存（能查积分 / 解析 tenantId），但
  `_credential()` 只看 API Key，因此不参与推理选号。同一把 API Key / 同一段
  Cookie / 同一个 tenantId 重复导入命中同一 `uid`，补字段时保留旧值。
- **没有签到**（`supports_checkin=False`，`checkin` 明确报
  `checkin_unsupported`），**没有网页登录**（`supports_web_login=False`），
  也没有本机桌面端导入。

### 32.2 模型目录

- 主目录 `GET /v1/models?limit=100&after_id=…` 按 `last_id` 翻页，
  `has_more=false` 停；游标重复 / 空即停，最多 20 页。主目录 401 判
  `login_expired`；非 401 失败退回 `GET /compatible-mode/v1/models`，两条都
  失败时错误信息同时带两边原因。
- 同时并行拉公开目录 `GET /api/v1/model-service/public/page-list`（最多 10 页，
  失败静默忽略）：`free=true` 列表里的模型打 `free: true` / `tag: "限时免费"`；
  完整目录补展示名、上下文 / 输出上限、`VISUAL_UNDERSTANDING` 读图能力，并用
  `modelProtocolCompatibility` 判断是否 OpenAI 兼容对话模型。
- 非对话模型过滤：名称按 `-/_` 边界命中 `asr` / `audio` / `tts` /
  `embedding` / `rerank` / `image` / `video` / `decision` / `medguard` 的排除
  （如 `happywan`、`qwen-audio-3.1-tts-next`、`lingdt-decision-fast-1.0`）；
  目录声明只走其它协议（如 `System One`）的排除；目录全 false 时退回类型 /
  系列规则（`ling` / `deepseek` / `glm` / `kimi` / `minimax` / `qwen` / `step`）。
- 热门模型（`deepseek-v4.1-flash-1214`、`ling-3.2-air`、`ling-3.2-flash`、
  `qwen3-coder-flash`、`glm-5.4`）排前，其余保持上游顺序。在线目录拉不到时
  退回 43 条内置快照，默认 `deepseek-v4.1-flash-1214`。模型 ID 大小写敏感
  （如 `MiniMax-M2.5`），公开目录索引用小写匹配但保留原始 ID。

### 32.3 对话与 SSE 终止帧修复

- 上游是原生 OpenAI Chat Completions，只剥 `dtmaas/` 前缀并透传，不做形状
  翻译。
- Ling 系列的流式响应常常干净结束但没有 `data: [DONE]`。`client.open_chat`
  包一层透传响应：逐字节转发，同时按行检查 SSE——只有「已出现非 error 的
  `finish_reason`、没有流内 error / 非法 JSON 帧、没有仍未结束的 choice、结尾
  没有未换行残留」全部满足时才追加 `\ndata: [DONE]\n\n`，其它情况一字节不改。
  多字节 UTF-8 被切在字符中间也安全（行检查按字节缓冲，只在换行处解码）。

### 32.4 Credits 余额、刷新与降级

| 用途 | 接口 | 口径 |
| --- | --- | --- |
| 租户解析 | `GET /onexapi/common/spi/userInfo` | 递归找 `tenantId`（大小写不敏感、深度 ≤ 8、防环），缺 `tenantId` 时自动回填 |
| 余额 | `GET /api/v1/tenants/{tenantId}/credit/plan/overview` | 带 `Cookie`、`Accept: application/json`、`Referer: …/console/token-plan`，不跟随重定向 |
| 探活 | 模型网关 `GET /v1/models` / 控制台 overview | 401 / 会话失效分别记录 |

- 余额字段：`totalCredit` 总额、`totalRemainingCredit`（兼容
  `totalRemainCredit`）剩余、`totalConsumedCredit` 已用（缺失按总额 - 剩余）、
  `monthlyConsumedCredit` 本月消费；三者全缺报 502，不伪造 0。
  `activePackages[]` 给出套餐名（`packageDisplayName` / `packageName` /
  `packageCode`）、总额 / 剩余 / 已用与到期（`expireTime` 或 `expireDays`）。
  最早到期只收 `remaining > 0` 且有到期时间的套餐；没有时退回
  `nearestExpireDays`，按本地日终 23:59:59.999 归一。
- **控制台会话失效判定**：HTTP 401 / 403、3xx、HTML / login 页面、200 信封
  `success:false` 且 `errorCode == 10002` / `errorMsg` 为 `Forbidden` /
  `errorDetail` 含 `verifyUserSession failed` → `login_expired`（401）。其它
  `success:false` / 5xx 是 `upstream_error`（502），不误判成 Cookie 过期。
- 积分查询 60 秒缓存（按 uid）；失败但有旧快照时回退旧数据并带 `stale: true`
  与错误后缀「（显示的是上次数据）」。没有 Cookie 报 `no_cookie`，缺 tenantId
  且 userInfo 也解析不出报 `no_tenant_id`（均 400）。
- 刷新 / 探活矩阵：API Key 用 `/v1/models` 探活，401 标
  `loginState=登录已失效` 并抛 401；控制台 Cookie 失效只记
  `consoleState=expired` / `consoleError`，**不改变仍有 API Key 的
  `loginState`**；只有 Cookie 且失效才抛 401。其它上游错误只记错误信息。
- 只有 API Key 的账号能对话，`usage` 报 `quota_known=False` 并附脱敏 Key，
  不伪造 0；`credits` 明确报 `no_cookie`。不进 `renew.py` 定时巡检：没有
  refresh token，刷新只在用户手动刷新 / 探活时发生。

## 33. CCode（ccode.si）

原生实现，包 `server/platforms/ccode/`（`constants.py` / `store.py` /
`catalog.py` / `client.py` / `adapter.py`）。协议事实来自社区实现
`aqiu817/magpie-ccode` 与 `top728272-oss/magpie-ccode`（另以
`dawn1115/opencode-ccode-auth`、`serein772/dsh-ccode` 交叉核对登录口径），
只取协议、原生重写，详见 `docs/reference/ccode-ref.txt`。

### 33.1 单区域与单一凭据

- 单区域平台（`realm_aware=False`），模型名前缀 `ccode/`，账号 uid 前缀
  `cc_`，配置组沿用 `_NATIVE_POOL`。
- 唯一凭据是 API Key（`Authorization: Bearer <key>`），在
  `https://app.ccode.si/keys` 创建；导入接受 `apiKey` / `api_key` / `key` /
  `token` 以及 `Authorization: Bearer sk-…` 整行，同把 Key 重复导入命中同一
  `uid`。**没有签到**（`supports_checkin=False`，`checkin` 明确报 400
  `checkin_unsupported`）、**没有网页登录**（`supports_web_login=False`）、
  **没有 Cookie 流程**（`supports_cookie_import=False`），
  `supports_key_import=True`、`import_fields=('key',)`。
- 上游地址 `https://api.ccode.si/v1`：对话 `POST /chat/completions`（OpenAI
  兼容；上游另有 Anthropic `/v1/messages`，本仓只接 OpenAI 形状），只读
  `GET /models`、`GET /limits`、`GET /key`、`GET /usage?days=N`。

### 33.2 对话门槛与 403 改写

- 免费 plan 的 Key 只允许官方客户端调用，三道门槛缺一即 403
  `plan_required`：
  - `User-Agent: Bun/1.4.2`（值敏感，换成插件 UA 会被拒）；
  - `x-ccode-client: ccode/1.12.9`；
  - `messages[0]` 必须是 `role: "system"` 且 content 字符串以
    `You are CCode, an interactive agent that helps you with software
    engineering tasks. You work with the user toward their goal, using your
    own judgment along the way.` 开头。
- 系统开头句补齐是纯函数：已有 system 但没开头句 → 前置开头句 + `\n\n`
  保留原内容；首条不是 system / 为空 / 非数组 → 在最前 `unshift` 一条
  system；首条 system 的 content 不是字符串（如多模态块列表）→ 原样返回。
  绝不修改调用方 payload 与 messages。
- 错误改写只针对 **JSON 体 `error.code == "plan_required"`** 的 403：换成
  双语提示（「free plan 只能在官方应用内使用；外部调用需要 Starter 或 Pro
  plan」），`status=403`、`code='plan_required'`，保留原始 payload。其他
  403 JSON（如 `model_not_allowed`）与非 JSON 403（WAF / Cloudflare HTML）
  原样透传，401 不动。注意共享网关 `response_error` 会把 401/403 都映成
  `status=401 / code='login_expired'`，因此判定只看 `payload.error.code`。
  `plan_required` 不把账号标失效、不冷却，由选号换下一个账号重试。
- 只读端点带插件 UA `magpie-ccode/1.0.0` + `x-ccode-client: ccode/1.12.9`
  与同一个 Bearer。

### 33.3 模型目录与静态兜底

| 字段 | 来源 / 归一化 |
| --- | --- |
| id / name | `id ?? model ?? name`；`display_name` / `displayName` / `name` → id |
| 上下文 / 输出 | `context_window` / `contextWindow` / `context_length` / `limit.context`（默认 131072）；`max_output_tokens` / `maxTokens` / `max_tokens` / `limit.output`（默认 16384） |
| reasoning | `capabilities.reasoning`（对象或布尔）/ `raw.reasoning`；对象给 `modes` + `efforts` 时生成 `thinking.levels`（`modes` 含 `none` 时合入 `none`），已归一化条目二次归一幂等 |
| modalities | `modalities.input` / `capabilities.input`（列表或 `{text,image}`）/ `capabilities.vision` / `vision`，默认 `['text']`，读图 `['text','image']` |
| 价格 | `pricing`（兼容 `prompt` / `completion` / `input_per_million` 等别名）→ `cost.{input,output,reasoning,cache_read,cache_write}` |
| 其他 | `tool_call` 默认 true；`free` = 上游标记或 id 以 `-free` 结尾；`family` = `/^claude/i` 为 anthropic，其余 openai |

- **保留 `-free` 孪生**：上游目录里的 `-free` 模型如实列出并标
  `free: true`（参考实现会过滤掉）。
- `GET /models` 对 free Key 可能返回 `data: []`，或请求失败时，退回内置
  `SEED_MODELS`（2026-12-03 快照，14 条 = 7 条正名 + 7 条 `-free` 孪生，
  默认 `glm-5.4`，规格 / 价格合并参考仓库数据，并发上限 4）。

### 33.4 额度、用量与刷新

| 用途 | 接口 | 口径 |
| --- | --- | --- |
| 三池额度 | `GET /v1/limits` | `{plan, windows:{five_hour,weekly,monthly}, tiers}`，单位美元；跳过缺 limit 或 `limit<=0` 的窗口；空 / 缺 windows 报「CCode quota response is empty / CCode 额度响应为空」 |
| 付费余额 | `GET /v1/key` | `{plan, credits:{limit,used,remaining}, topup_credits, rate_limits, expires_at}`；free plan `credits.limit=0` 不生成余额窗口；付费 plan 生成 `Balance / 余额` 窗口 |
| 用量 | `GET /v1/usage?days=30` | `totals`（requests / input_tokens / output_tokens / cost）+ 按天 / 模型明细，放进 `usage()` 的 `api_usage` |
| 探活 | `GET /v1/key` | 401/403 标 `loginState=登录已失效` 并抛 401；成功落盘 `keyId` / `keyPrefix` / `keyPlan` / `rateLimits` |

- 窗口名固定 `5-hour / 5 小时池`、`Weekly / 周池`、`Monthly / 月池`，span
  5h / 7 天 / 30 天；`used` 是已用百分比
  `Math.round((used/limit)*1000)/10`（如 5/70 → 7.1），`display` 是
  `$<已用> / $<上限>`（`fmtUsd`：≥100 取整、≥1 两位、≥0.01 三位、其余五位，
  如 0.000615 → `0.00062`）；`amount` 是已用金额、`limit`、`unit: 'usd'`，
  `resetsAt` 保留上游 `Date.parse` 毫秒。付费余额窗口的 `amount` 是已用金额
  （不是剩余），显示 `$<剩余> left of $<上限>`，remaining 缺失回退
  `max(limit-used, 0)`。
- `credits` 合并 `/limits` + `/key`：主数字优先取付费 Key 的
  `credits.remaining`，否则取 `/limits` 的月池；`expires` 只收 `remaining>0`
  且有 `resets_at` 的窗口，`{amount: 剩余, expire_at: epoch 秒, label}` 按
  到期升序，`next_expire_at` 取最早一条；`source='ccode/limits+key'`，
  60 秒缓存。单个端点失败不拖垮另一个；`/usage` 失败只进 `errors` 不影响
  `credits` 与用量主数字。
- 免费档官方额度 $10/月、$2/5 小时、$5/周，30 RPM、4 并发。不进
  `renew.py` 定时巡检：没有 refresh token，刷新只在用户手动刷新 / 探活时发生。

### 33.5 有意不跟

- 不做 Anthropic `/v1/messages`：本仓网关只接 OpenAI 形状，客户端自行走
  OpenAI 兼容入口。
- 不过滤 `-free` 孪生条目，也不伪造签到 / 网页登录 / Cookie 导入。
- 不改写非 JSON 403（WAF / Cloudflare 页）或非 `plan_required` 的 403。

