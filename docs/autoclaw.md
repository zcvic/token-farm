# AutoClaw 接入（智谱 / Z.ai）

> **状态：已接入。** `server/platforms/autoclaw/` 已包含 `constants.py` /
> `protocol.py` / `catalog.py` / `store.py` / `client.py` / `login.py` /
> `adapter.py`，并已注册到平台列表（前缀 `autoclawcn/` / `autoclawcom/`，
> 旧式 `autoclaw/` 兼容）。用户向的完整说明见
> [`docs/multi-platform.md`](multi-platform.md) §18；本文保留接入前的协议事实、
> 分歧记录与「有意不做」。
>
> **本文中标注「待实测」的端点仍没有用本仓库的真实账号跑过**——实现按
> 「主地址 + 回退」与「首选路径 + 回退路径」写，联调后只需调整
> `constants.SITES` / `protocol.chat_paths()` 的顺序，不必改策略层。
> 协议事实与来源见 [`docs/reference/autoclaw-ref.txt`](reference/autoclaw-ref.txt)。

AutoClaw（中文名「澳龙」）是智谱推出的桌面端 AI Agent，基于 OpenClaw 封装，
积分制，模型为 GLM 系列 + DeepSeek 系列。官方站：国内
`https://autoclaw.zhipuai.cn`，国际 `https://autoclaw.z.ai`。

它与本仓库已有的 Trae / Qoder / MiniMax Code 属于同一类接入对象：
**国内版与国际版是两套账号体系，凭证不通用**。

---

## 1. 双区对照

| | 国内版 | 国际版 |
| --- | --- | --- |
| 登录 | +86 手机号 + 短信验证码 | Google / z.ai 网页 OAuth |
| 账号面（登录 / 刷新 / 签到 / 钱包 / 邀请码 / 模型目录） | `https://autoglm-acceleration-api.zhipuai.cn` | `https://autoglm-api.autoglm.ai` |
| 推理面 | `https://autoglm-acceleration-api.zhipuai.cn` | `https://autoglm-api.autoglm.ai` |
| 客户端版本（官方 2.6.0） | 2.6.0（2.x，`X-Channel: official`） | 1.18.x（1.x，`X-Channel: official`） |
| 模型目录（参考） | 实时快照 6 个：`zai_auto` / `zai_auto-fast` / `zai_glm-x-preview` / `zaicoding_glm-5.3` / `zai_glm-5.3-flash` / `zai_glm-5.3-flashx-legal` | 另含 `zai_glm-5-turbo`、`tdpsk_deepseek-*` |
| 签到 | 签到卡 `/asset-operation/api/v1/checkin/*` | 同左；老账号回退 `daily_signin` |

国内版两个域名已实测收敛：**账号面也在 acceleration**。`agent-send-code` 在
`autoglm-acceleration-api` 返回 `code:0`，在 `autoglm-api` 返回 `630101`（频控）。
`autoglm-api` 只作回退（老账号 / 旧链路）。国内 token 打国际 chat 域会 401，
国际 token 打国内同理——适配器必须按 token 的 JWT `source_id`
（`agent` 开头 = 国内短信号）或账号记录的 realm 选域，不能按模型名猜。

---

## 2. 接入后的形态（拟）

```
client ──autoclawcn/<model>──┐
       ──autoclawcom/<model>─┤
                             ▼
                    token-farm 网关
                      │ 鉴权 / IP / 限流 / 记账（与其他平台共用）
                      └──> AutoClawAdapter
                             ├── 账号池（双区，data/platforms/autoclaw/accounts/）
                             ├── 国内：短信登录 + 账号面签名
                             ├── 国际：OAuth 回环 + 粘回调兜底
                             ├── 模型目录：实时 model-config
                             ├── 积分：wallets / ledgers_std
                             └── 对话：OpenAI 兼容端点（SSE 原样透传）
```

命名跟随仓库既有约定，而不是照抄参考项目的 `autoclawglobal`：

- 平台名：`autoclaw`，`label` 用「AutoClaw」；
- `realm_aware=True`，前缀 `autoclawcn/` 与 `autoclawcom/`；
- 旧式 `autoclaw/` 作为兼容前缀（按账号或目录推断区域）；
- 内部 realm 值用 `cn` / `global`（与 MiniMax Code 一致，也是 db 口径），
  界面显示 `cn` / `global`，只在 `web/lib/platform-realm.ts` 翻译一次。

---

## 3. 账号

拟落 `data/platforms/autoclaw/accounts/<uid>.json`，字段：

| 字段 | 说明 |
| --- | --- |
| `realm` | `cn` / `global`；决定基址、客户端版本与登录方式 |
| `accessToken` / `refreshToken` | refresh token 一次一换，刷新必须先落盘 |
| `expiresAt` | 优先取 JWT `exp`，其次 `expires_in`，都没有按 5 小时保守记（宁可早刷新） |
| `deviceId` | 登录时生成并贯穿刷新 / 积分 / 任务；JWT 里也有 `device_id` claim 可兜底 |
| `userId` / `phone` / `email` | 展示与去重用；不要用来选域 |
| `source` | `sms` / `oauth` / `manual` |

账号 id 拟由「区域 + 用户标识」派生（例如 `ac_<sha256 前缀>`），同一用户重登
覆盖，不新增一条。**第一版不做「从本机导入」**：2.x 桌面端凭证是 DPAPI + AES-GCM，
解密与设备绑定是另一条链路，且与桌面端共用 refresh token 会互踢。

---

## 4. 登录

### 国内：手机号 + 短信

两步，没有浏览器：

1. `POST {CN_ACCOUNT}/userapi/v1/agent-send-code`
   `{phone, source_id:"autoclaw", device_id}` → 记住 `device_id`；
2. `POST {CN_ACCOUNT}/userapi/v1/agent-login`（**末尾不能带斜杠**）
   `{phone, code:<数字>, source_id, device_id}` → tokens。

**尾斜杠是个真实的坑**：`/userapi/v1/agent-login/` 会被网关 307 重定向到无
尾斜杠版本，重定向响应体是空的。httpx 默认不跟随重定向，读到的就是空 body，
表现为「上游返回不是 JSON 对象」——用户完全看不出真正原因。官方客户端用的是
无尾斜杠路径；同时 `client._request` 现在也显式 `follow_redirects=True` 兜底。

另外两个同样实测过的请求体约束（错一个都回 `400001 请求数据有问题`，与验证码
对错无关，很容易误判成「上游坏了」）：

- `device_id` **不能为空**，发码与登录两步必须用同一个非空值；为空时
  `client.send_code` / `client.login` 会现造一个 `uuid4().hex` 兜底。
- `code` 必须是 **JSON 数字**（`123456`，不是 `"123456"`）；字符串会被判参数
  错误。手机号只收 11 位大陆号，带 `+86` 会回 `630006 手机号码不合法`。

登录失败时上游经常只回 `{"code":630201}` 这类裸业务码、不带 `msg`，所以
`constants.BIZ_MESSAGES` 按官方 `k6e()` 的分级表补了人话（验证码错误 / 已过期 /
频控 / 企业相关码），`msg` 存在时仍以上游文案为准。

契约映射与 Loomy 的短信登录相同：`login_start` 返回 `pending`，
`login_send_code` / `login_submit_code` 完成，前端就地收手机号与验证码。
发码冷却、错误次数上限走同一套会话状态机。

### 国际：OAuth 回环

1. `POST {GLOBAL}/userapi/overseasv1/oauth-captcha-config` 拿阿里云滑块配置；
2. 本机起临时 HTTP 服务，内嵌 AliyunCaptcha 引导页完成滑块；
3. `POST .../{zai|google}-oauth-url` → `oauth_url`，打开授权页；
4. 回调 `http://localhost:<白名单端口>/auth/callback-<vendor>` 收 `code` / `state`；
5. `POST .../{zai|google}-oauth-login` 换 tokens。

端口必须是官方 OAuth client 注册过的白名单端口（18432 / 19654 / 19723 /
53699 等），随便挑端口会得到 `Redirect URI not registered for this client`。
远程部署时浏览器里的 `127.0.0.1` 指向用户自己的电脑，后端收不到回调——这时
退化为「打开授权页 + 粘回完整回调 URL」，与 Trae 国际版的兜底同形。

**滑块是这套接入最大的不确定性**：纯服务端做不了，必须在本机浏览器里完成。
第一版可以只做「粘回调」，把内嵌滑块留给后续。

---

## 5. 模型与对话

### 目录

`GET {host}/autoclaw-proxy/proxy/autoclaw-model-config`，每个区域用本区账号拉。
响应兼容顶层 `models` 与 `data.models`，字段：

```
id / name / tooltip / contextWindow / maxTokens / reasoning
input[]（含 image 才算多模态）/ creditConsumptionLevel
```

目录是实时事实源，不在代码里写死模型表；在线失败时可以退「上一份真实目录」，
连历史目录都没有就返回空表，**不内置离线快照**——写死一份名单会让客户端照着
已经下线的名字发请求。某区没有可用账号时，该区目录也应为空，**不要**把另一区
的目录借过来，那会让用户以为模型在本区可用。

### 对话

- 国际：`POST {GLOBAL}/autoclaw-proxy/proxy/autoclaw/v1/chat/completions`
- 国内：`POST {CN_INFERENCE}/autoclaw-proxy/proxy/autoclaw[/v1]/chat/completions`

两版都返回 OpenAI 兼容响应（SSE / 非流式），模型经 `X-Request-Model` 头指定，
部分版本也要求 `body.model` 保留带前缀的目录名。流式默认补
`stream_options.include_usage=true`。

**两代客户端的请求体 / 请求头约束不同**，这是接入时最容易被混用的地方：

| | 国际 1.x | 国内 2.x（参考） |
| --- | --- | --- |
| `max_tokens` 族 | 可用 | 小值（16..8192）上游 406；本适配器不发 |
| system | 常规 | **首条 system 必须以 `You are AutoClaw. Answer the user directly and concisely` 开头**，否则 406；本适配器在最前面补这一条，用户自己的 system 原样保留在后面 |
| `X-Harness-Type` | 账号面需要 | 对话禁发（403 / 406） |
| 额外头 | `X-Request-Model` | `X-Request-Model` / `X-Client-Type` / `x_trace_id` / `X-Trace-Id` + `X-Request-Id` / `X-Session-Id` |
| 鉴权头 | `Authorization` / `X-Authorization` | 只认 `X-Authorization` |

国内 2.x 的对话头按官方 2.6.0 的 `managed_model_gateway` 对齐：除了签名头
（`X-Auth-Appid` / `X-Auth-TimeStamp` / `X-Auth-Sign`）、`X-Product` /
`X-Version` / `X-Tm` / `X-Lang` / `X-Channel` 与 `X-Authorization` 外，只发
`X-Request-Model`、`X-Client-Type: pc`、`x_trace_id: autoclaw-desktop`、
`X-Trace-Id` 与 `X-Request-Id`（**同一个 UUID**，官方一个
`physicalRequestId` 写两处）、`X-Session-Id`（**带连字符的 UUID**，不是
`ses_...`）。官方对话头里还有 `X-Agent-Id: main`（实测会发，但不是 406 的
必要条件）；`X-Device-Id` 则不在官方对话头里，早期实现多带过，已在国内 2.x
上去掉——多出来的头只会扩大与官方请求的形态差异。

第一版应固定一个版本矩阵（国际 1.18.x、国内 2.6.0），不要把两个参考源的
常量混在一起。请求体归一放在「选号之前」，与用哪个账号无关。

和本仓库其他平台一样，适配器只做协议翻译：**不改写用户给的 system /
messages**，也不做 `force-model` 静默改写。国内 2.x 的唯一例外是网关硬性
要求：首条 system 必须以官方 agent 身份句开头，所以 `prepare_chat_body` 会在
最前面**追加**一条身份 system，用户自己的 system 原样排在后面。

上游 406 或 WAF 拦截要原样暴露成可解释的错误。406 的上游响应体通常是空的，
所以 `classify_error` 会给一句可排查的提示（见 §7）。

---

## 6. 积分、签到与任务

| 能力 | 端点 | 备注 |
| --- | --- | --- |
| 总积分 | `GET /agent-assetmgr/api/v2/wallets?biz_app_id=autoclaw` | `data.total_balance`，兼容 `wallets[]` |
| 分类余额 | `GET /agent-assetmgr/api/v1/wallet-instances?wallet_type=all&wallet_scope=all` | daily / reward / subscription … |
| 逐条账单 | `GET /agent-assetmgr/api/v1/ledgers_std` | 可按模型 + token + 时间窗回填单请求实扣 |
| 临期积分 | `GET /agent-assetmgr/api/v1/points/expiring` | 展示用 |
| 签到卡 | `GET /asset-operation/api/v1/checkin/card`（带 `X-Request-ID`） | `card_visible` / `claim_status` / `daily` / `streak` |
| 领取签到 | `POST /asset-operation/api/v1/checkin/claim` `{"client_request_id": uuid}` | 幂等；`650304` 已领 / `650302` 处理中 |
| 老版签到 | `POST /autoclaw-proxy/proxy/autoclaw-task-complete` `{"task_id":"daily_signin"}` | 仅卡片读不到时回退 |
| 任务列表 | `GET /autoclaw-proxy/proxy/autoclaw-task-list` | 判断今日是否已签（回退路径） |
| 兑换码 | `POST /agent-assetmgr/api/v1/autoglm-codes/redeem` `{biz_app_id, code}` | 一次性 |
| 邀请活动 | `GET /agent-assetmgr/api/v1/fission-v2/online-activity-info?business=autoclaw` | **不需要登录** |
| 绑定邀请码 | `POST /agent-assetmgr/api/v1/fission-v2/bind` | `activity_id=autoclaw_fission` |
| 邀请入口 | `POST /agentdr/v1/assistant/conf-get` | `settings_page.credits.invite_fission` |
| 登录奖励 | `POST /userapi/v1/user-info` | 客户端启动那次登录会触发入账 |

**签到已经实测收敛**：官方 2.6.0 用 `/asset-operation/api/v1/checkin/*` 签到卡
（`card_visible` / `claim_status` / `total_claimable_amount` / `daily` / `streak`），
`daily_signin` 只是老账号的回退路径。业务码 `650301` 无可领、`650302` 处理中、
`650303` 身份不可用、`650304` 今日已领——后两个按成功语义处理，不记失败。
领取的 `client_request_id` 与 `X-Request-ID` 都用**带连字符的 UUID**：官方 schema
是 `f.string().uuid()`，32 位裸 hex 不是合法 UUID；`data.result` 只认 `success` /
`partial_success`，认不出时不写本地签到记录（避免把没到账记成已签）。

**邀请码绑定**（任务页用）：活动 id 固定 `autoclaw_fission`、`business` 固定
`autoclaw`；`code===0` 才算绑定成功，其余业务码（码无效 / 已绑定 / 活动结束）
都是拒绝，不能当网络错误重试。上游**没有**「查看自己邀请码」的读接口，能给的
只有 `conf-get` 里那条「打开我的邀请页」的模板链接（见下）。

**邀请入口在 `conf-get`，不在 `promotion-config`**：`POST /agentdr/v1/assistant/conf-get`
body `{source_id:"autoclaw", device_id, key:"client_common_config", app:"zwork"}`，
`data.value` 是一段 **JSON 字符串**，解析后取
`settings_page.value.credits.invite_fission.url`。它**不需要登录**（签名头即可，
实测 `code:0`）。而 `GET /autoclaw-proxy/proxy/autoclaw-promotion-config` 是另一个
接口，需要真 token（无 token 401 `Invalid token`），且**不含** `invite_fission`
——早先的实现把两者混了，是错的。

**这条链接是「打开我的邀请页」，不是可直接转发的分享链接**：官方
`renderUrlTemplate` 会替换 `{{name}}` / `{{channel}}` / `{{version}}` / `{{os}}` /
`{{userId}}` / `{{token}}` / `{{tokenType}}` / `{{lang}}` 后再 `window.open`，
`{{token}}` 是**本人 access token**。所以我们照官方语义渲染（已知占位符全填、
不认识的保留），前端只提供「复制 / 打开」并提示这条链接只能自己打开；好友的
邀请码填在下面的绑定框里。`{{userId}}` 取上游 `user-info` 的 `user_id`（落盘为
账号的 `userId`），取不到就整条链接按不可用处理，不瞎填。

积分消耗以账单为准，不在请求结束时就估算；延迟归账的补齐逻辑可与 Loomy /
灵犀的 deferred credit 共用同一套后台探针。

---

## 7. 调度与错误

- 选号、权重、会话亲和、账号级代理：直接复用现有 `_NATIVE_POOL` 设置集。
- `410000` / `400000` → 401，账号标记失效 / 需重登。
- `402` → 长冷却；`810000` 是**单模型额度耗尽**，只冷却「账号 + 模型」，
  不冻整号。
- `429` → 短冷却，按 `Retry-After`。
- 5xx / 超时 / DNS / 代理断开 → `transient`，换下一个账号，**不冻号**。
- WAF 表现不统一：`{"message":"forbidden"}` 前缀、406、以及把
  `DANGEROUS_ACTIVITY_BLOCKED` 当正常正文返回（HTTP 200 / finish_reason=stop）。
  最后一种不是协议错误，也不能靠换号绕过；按上游内容判定处理，不自动重试。
- **406 不等于「模型 id 不存在」**：上游通常只回空体。`classify_error` 会给一句
  可排查的提示，已实测的三类触发是：① `max_tokens` 取 16..8192 的小值会被
  预校验拦截（本适配器按国内 2.x 契约不发这类字段）；② **首条 system 没有以
  官方 agent 身份句 `You are AutoClaw. Answer the user directly and concisely`
  开头**（本适配器会在最前面补一条，用户自己的 system 原样保留在后面）；
  ③ 其它请求头 / 请求形态被风控拦截。406 不冷却账号、也不自动换号重试。
  模型名是否在上游目录里是另一回事：缓存过目录时适配器会在发请求前用 400
  拒绝未知模型，不会走到 406。

---

## 8. 接入前必须确认的 5 件事

1. **国内 chat 路径带不带 `/v1`** —— 已确认：官方 2.6.0 **不带**
   （`/autoclaw-proxy/proxy/autoclaw/chat/completions`），带 `/v1` 只作回退。
2. **国内有没有 `daily_signin`** —— 已确认：官方改用签到卡
   `/asset-operation/api/v1/checkin/*`，`daily_signin` 只给老账号回退。
3. **模型名放 header 还是 body** —— 已确认：官方两处都写
   （`X-Request-Model` 与 `body.model` 都是目录里的 id，例如
   `zai_glm-5.3-flash`），实测不会 400；适配器也两处都写。
4. **鉴权头**：`Authorization` 与 `X-Authorization` 都支持（按版本）。
5. **国际 OAuth 的端口池**与滑块引导页能否在服务器 + 远程浏览器场景下工作；
   如果不行，第一版只做「粘回调」。

第 1、2 条已按官方 2.6.0 客户端（`main.cjs`）收敛，并在真实上游复验了登录
（`agent-send-code` 在 acceleration 域 `code:0`，`agent-login` 无尾斜杠返回业务
信封）；第 3 条同样按 `main.cjs` 收敛（两处都写）。第 4~5 条维持「不赌一个
答案」的实现：两种写法都保留，联调后只需收敛顺序，不需要改策略层。

阶段 2 已经把常量、签名、路径、目录归一与错误分级做成不联网的纯函数
（`constants.py` / `protocol.py` / `catalog.py`），并加了离线单测；协议结论回写
[`docs/reference/autoclaw-ref.txt`](reference/autoclaw-ref.txt)。

**接入完成后的现状**（第一版）：第 1 条按「首选路径 + 回退路径」处理
（`protocol.chat_paths()`），第 2 条按「先读签到卡、读不到再看任务列表」处理，
第 5 条只做「打开授权页 + 粘回调」。

---

## 9. 分阶段计划（拟）

| 阶段 | 状态 | 内容 | 验收 |
| --- | --- | --- | --- |
| 1 | 已完成 | `docs/reference/autoclaw-ref.txt` + 本文 | 事实有来源、分歧有标注 |
| 2 | 已完成 | 常量 / 签名 / 目录解析 / 错误分级（纯函数） | 离线单测通过 |
| 3 | 已完成 | 国内短信登录 + 账号存储 + 刷新 | 离线单测通过；真实国内号待联调 |
| 4 | 已完成 | 适配器注册、前缀路由、模型页、`/v1/models` | 网关三条入口都能走 `autoclawcn/` |
| 5 | 已完成（粘回调） | 国际 OAuth（先粘回调，后内嵌滑块） | 离线单测通过；真实国际号待联调 |
| 6 | 已完成 | 积分 / 签到 / 任务面板 | 钱包与签到幂等（离线单测） |
| 7 | 已完成 | 对齐官方 2.6.0：登录路径 / 版本 / 签到卡 / 邀请码 / 兑换码 | 真实上游登录信封 + 离线单测 |

阶段 2~6 的代码：

| 文件 | 内容 |
| --- | --- |
| `server/platforms/autoclaw/constants.py` | 双区三套基址、版本矩阵、路径、业务码、超时 |
| `server/platforms/autoclaw/protocol.py` | 区域归一、URL、`X-Auth-Sign`、鉴权头、JWT、错误分级 |
| `server/platforms/autoclaw/catalog.py` | 模型目录归一（不内置离线快照） |
| `server/platforms/autoclaw/store.py` | 账号存储、uid 派生、设备号、公开视图 |
| `server/platforms/autoclaw/client.py` | 登录 / 刷新 / 目录 / 对话 / 积分 / 任务 / OAuth |
| `server/platforms/autoclaw/login.py` | 国内短信会话机 + 国际 OAuth 粘回调 |
| `server/platforms/autoclaw/adapter.py` | 双区选号、冷却分级、签到、积分、对话出口 |
| `server/tests/test_platform_autoclaw_adapter.py` | 协议 + 适配器单测（不联网） |

验证命令：

```
python -m unittest server.tests.test_platform_autoclaw_adapter -v
```

---

## 10. 边界

- 只管理**本人及亲属自愿授权**的账号；不做批量注册、账号交易、接码、
  盗号、绕过滑块或风控。
- 不引入参考仓的沙箱 relay / WebSocket 云设备唤醒：它要求先上线设备，
  与本仓库「服务器直连」的形态冲突。
- 参考源中**无 LICENSE** 的仓库只用于核对协议事实，不复制代码；
  AGPL 项目只做行为对照。
- 与智谱 / Z.ai / AutoClaw 无隶属关系。
