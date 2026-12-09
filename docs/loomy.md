# Loomy 接入（讯飞星火）

token-farm 的 **Loomy** 平台对接讯飞星火 Loomy 桌面客户端的两套上游：

| 用途 | 地址 |
| --- | --- |
| 账号服务（登录 / 用户信息） | `https://account.xfinfr.com` |
| 模型网关（OpenAI 兼容） | `https://loomyad.xunfei.cn/api/v1` |

协议照 [`loomy2api`](https://github.com/xingluoyuankong/loomy2api)（MIT）重写为
**原生实现**，代码在 `server/platforms/loomy/`。不需要额外部署进程、容器或端口；
登录用的 RSA 加密与账号服务签名都是纯标准库实现，没有新增 Python 依赖。

```
client ──loomy/<model>──> token-farm 网关
                             │ 鉴权 / 限流 / 记账（与其他平台共用）
                             └──> LoomyAdapter
                                    ├── 账号池（data/platforms/loomy/accounts/）
                                    ├── 手机号密码登录 / 微信扫码 / 短信验证码 / 401 自动重登
                                    └── 模型网关（SSE 原样透传）
```

Loomy 是**单区域**平台（讯飞星火国内站），没有国内版 / 国际版之分：账号与模型
一律记 `realm='cn'`，也不需要在界面上切换版本。

---

## 1. 数据存放

| 路径 | 内容 |
| --- | --- |
| `<WB_DATA_DIR>/platforms/loomy/accounts/<uid>.json` | 每个账号一个 JSON（**含明文 session 与密码**） |

账号 id 依次取：显式 `uid` → 上游 `userid` → 手机号 → 会话摘要
（`s_<sha256 前缀>`，只粘 session 时用它去重）。

账号文件里含明文密码，因为 **Loomy 没有 refresh token**：会话失效后唯一的续期
方式就是拿手机号 + 密码重新登录。管理端接口一律走 `public_account` 脱敏，只返回
`has_token` / `has_password` / `token_preview`（`abc123…7890`），不返回 session
或密码明文（手机号用于账号识别，仍会展示）。

> `expiredAt` 对外**固定为空**：登录响应里没有可靠的到期时间，本地按 14 天估算
> 一次只会造成假警报。凭证是否还有效，唯一权威是上游返回 401 / 403。

---

## 2. 账号管理

五条录入路径：**微信扫码**（网页登录）、**手机验证码**（网页登录）、**手机号 +
密码**（导入）、**只粘 session**（导入）、**从本机客户端一键导入**。平台下拉 →
Loomy 后，「网页登录」在账号列表上方，弹窗里可切「扫码登录 / 验证码登录」；
「导入」接受两种形状（单个对象或 `{"accounts": [...]}` 批量，字段冗余写法也认）。

### 微信扫码（网页登录，推荐）

点「网页登录」→ 弹窗内嵌微信二维码 → 手机微信扫码并确认，账号自动加入。

这是 Loomy 客户端**唯一**的「跳转授权」链路（微信开放平台「网站应用」扫码）；
密码登录与短信登录都是客户端内部 API，不跳任何外部页面，也就没有别的网页
登录方式。链路：

1. 服务端拉一次授权页，从 HTML 里取 `uuid`；二维码图片是
   `https://open.weixin.qq.com/connect/qrcode/<uuid>`，直接内嵌；
2. 后台长轮询 `https://long.open.weixin.qq.com/connect/l/qrconnect?uuid=…`，
   `wx_errcode=405` 的响应里带 `wx_code`；404 表示已扫码待确认；
3. `code` → `POST /login/thirdAccount/bind/auth` → `bind=1` 时
   `POST /login/thirdAccount/bind/skip` 换 session → 落盘（`source=web`）。

几个要留意的点：

- **`bind=0`（该微信没绑手机号）转入补绑流程**：微信授权成功后，弹窗会提示
  「该微信还没绑定手机号」，就地填手机号 + 短信验证码即可完成绑定并登录
  （`bind/sendMsg` + `bind/checkCode`，等价于用这个微信注册讯飞账号）。这一步
  只带 `rcode`，不能和下面的「验证码登录」混用。
- **二维码取不到时自动退化**：服务端连不上 `open.weixin.qq.com`（海外 / 容器
  网络）时，弹窗会提示「二维码获取失败」，此时点「打开授权页」用浏览器扫码，
  再把回调链接粘回来即可。扫码后浏览器会停在
  `https://loomy.xunfei.cn/oauth/wechat/callback?code=…` 的 **404 页面**——
  这是正常现象（官方客户端把授权页塞进 Electron 窗口、在 `will-redirect`
  里截住跳转），按 `Ctrl+L` 再 `Ctrl+C` 复制地址栏整条链接即可。
- **不能做本机回环回调**：微信只认登记过的域名 `loomy.xunfei.cn`，所以没法
  像 Trae 那样在 `127.0.0.1:<端口>` 起临时服务自动收回调，这也是主路径要用
  「服务端自己的二维码会话」的原因。
- **扫码登录的账号没有密码**：`has_password=false`，会话失效后「刷新」会提示
  只能重新扫码（与只粘 session 的账号同一处境）。
- 登录会话只存内存：二维码 4 分钟有效，验证码 / 补绑阶段放宽到 15 分钟；进程
  重启后要重新发起。

### 手机验证码（网页登录）

弹窗切到「验证码登录」：

1. 填 11 位大陆手机号，点「获取验证码」（`POST /login/phone/sendMsgCode`，
   `ccode=86`）；
2. 收到短信后填验证码，点「登录」（`POST /login/phone/checkCode`）→ 落盘
   `source=web`。

限制与口径：

- 同一登录会话 **60 秒内只能发一次**，最多 5 次；连续输错 5 次验证码会话作废
  （要重新发起）。这是面板侧的节流，不仅为体验，也避免触发平台风控。
- 上游固定 `ccode=86`，**只支持大陆手机号**；其它地区请用密码或本机导入。
- 验证码登录**拿不到密码**（`has_password=false`），会话失效后只能重新收码
  登录，不会自动续期。
- 只在单进程内存里保存 `msgid`；`uvicorn --workers > 1` 时发码与提交可能落到
  不同 worker，会提示「会话不存在」。

### 手机号 + 密码（推荐用于需要自动续期）

```json
{"phone": "13800000000", "password": "…"}
```

服务端直接完成登录：`getPuKey` 取 RSA 公钥 → 加密密码 → `byPwd` 换 session →
落盘。以后会话失效时，对话路径会用保存的密码自动重登一次；积分 / 签到
不自动重登（避免后台巡检式重复登录），点账号上的「刷新」即可换新会话。

### 只粘 session

```json
{"session": "<Bearer token>", "userid": "1234567890", "nickname": "小明"}
```

`userid` / `nickname` 缺省时会尝试用 `/userinfo/query/baseInfo` 补全，补不到也能导入。
这种账号**不能刷新**——没有密码就无从重新登录，只能重新导入。

### 从本机客户端一键导入

token-farm 与 Loomy 客户端装在**同一台机器**上时，账号页的「从本机导入」会
直接读取客户端已登录的会话：

```
C:\Users\Public\Loomy\<hash>\userData\auth-session.json      （Windows）
/Users/Shared/Loomy/<hash>/userData/auth-session.json        （macOS）
```

`<hash>` 是客户端按用户生成的目录名；装了多份 / 多个用户的会全部扫出来，逐个
导入，单个文件坏掉只跳过它。`LOOMY_CLIENT_ROOT` 环境变量可覆盖根目录（便携版
安装与测试用）。

这份文件里只有 `session` / `userid` / `phone` / `updatedAt`，**没有密码**，所以
导入后的账号和「只粘 session」同一处境：能用到会话失效为止。昵称先显示成
`Loomy <手机尾号>`（客户端文件里没有昵称，导入时也不额外请求上游，避免账号服务
慢时「一键导入」长时间转圈）。与 Trae 的桌面导入不同，这里**不写回**客户端文件
——Loomy 没有 refresh token，我们用密码重登拿到的是另一个会话，写回去只会把
客户端正在用的那份顶掉。

### 「刷新」按钮

Loomy 没有 refresh token，所以「刷新」的语义是**用保存的手机号 / 密码重新登录
换一个新会话**：

- 有密码：直接重登，成功即写回；
- 只有 session（含微信扫码进来的账号）：返回明确的「只能重新导入 / 重新扫码」，
  而不是假装成功。

后台令牌巡检（`services/renew.py`）**不包含 Loomy**：它只能靠密码重登，
按小时对一批账号重复登录既没有意义，也容易触发风控。闲置账号的会话在下次
对话请求遇到 401 时自动续期即可。

---

## 3. 模型与网关前缀

- 对外模型 id 一律带 `loomy/` 前缀，例如 `loomy/deepseek-v4.1-flash-1017`；
- 不写平台前缀仍走 WorkBuddy（与 Trae / Qoder 同一规则）；
- 目录来自上游 `/models`，失败时退回内置兜底（`constants.FALLBACK_MODELS`）；
- 非 `chat` 模型（文生图等）不出现在模型清单里——本仓库只有
  `/v1/chat/completions` 一条上游通路。

上游有两处模型名与官方 id 对不上，请求时必须翻回上游名，否则上游会**静默
回落到默认模型**（实测是 `spark-x2.6`）：

| 对外 id | 上游线 id |
| --- | --- |
| `deepseek-v4.1-flash` | `DeepSeek-V4.1-Flash` |
| `deepseek-v4.1-flash-1017` | `deepseek-v4-flash-1017` |

翻名表在 `constants.MODEL_ALIASES`。

### 输出上限

思考类模型在小 `max_tokens` 下会把预算全花在 reasoning 上、正文为空。官方客户端
因此**始终**按模型最大值下发；适配器沿用同一口径：目录里有该模型时，把
`max_tokens`（以及客户端显式传的 `max_completion_tokens`）抬到模型最大值。
目录里查不到的模型不动客户端给的值。

### 关闭思考

上游没有 `reasoning_effort` / `enable_thinking` 这类开关字段（传过去会被静默
忽略），只认正文里的 `/no_think` 前缀。所以当客户端**显式**要求不思考时：

- `reasoning_effort: "none"`，或
- `enable_thinking: false`，或
- `chat_template_kwargs.enable_thinking: false`

适配器会在首条 user 消息的正文前加 `/no_think `（多模态消息加在第一个文本
片段上），已经带前缀的不重复加。没传这些字段时请求原样透传，思考类模型的默认
行为不受影响。

### 流式

上游本身就是 OpenAI 兼容 SSE，适配器**逐字节透传**（`PlatformChat.raw_stream`），
同时在本地扫描帧里的 `usage`（`prompt_tokens` / `completion_tokens` /
`points_consumed`）与首个正文 delta，用来填日志里的 token、实扣积分与首字延迟。
`points_consumed` 会归一成网关认的 `usage.credit`。

---

## 4. 积分 / 签到 / 用量

- **积分**（账号页那一列 / `credits()`）：`GET /points/records`，默认 60 秒缓存；
  查不到就是错误，不会显示成 0。余额口径照客户端 `auth/points-summary`：
  可用 = **永久余额 + 当日额度**。上游 v1 `points/records` 只给 `balance`
  （永久）与 `dailyBalance`（当日），两者相加才是「可用」；老响应若带
  `availableBalance` / `totalBalance` 则优先采用它们。
- **签到**：`POST /points/first-login`，每天首次登录发奖，重复调用幂等返回
  `alreadyProcessed`。`earned_credit` 用签到前后的可用余额差额计算，与「签到
  记录 / 积分收入」共用同一口径。
- **用量弹窗**（`usage()`）：两块数据，各自容错——
  - **余额 + 最近流水**：`points/records`（最多 3 页 × 100 条）；
  - **7 日消耗统计**：`GET /points/usage?timezone=…`。响应必须恰好 7 个连续
    日历桶、以 `today` 收尾，且 `total` / `current` / `yesterday` 三个汇总字段
    都在并与桶求和一致，否则当成「暂无统计」（`daily_usage=null`），绝不把
    截断 / 错位的图当完整数据。

注意 `points/records` 只认 **camelCase** 的 `pageNo` / `pageSize` / `recordType`；
写成 snake_case 会被静默忽略（永远只回 20 条）。

### 平台任务（账号页「任务」标签）

Loomy 客户端里除对话之外的福利动作，都在账号页的「任务」分段里（只有声明了
`supports_tasks` 的平台才出现这一栏）：

| 动作 | 上游接口 | 说明 |
| --- | --- | --- |
| 激活状态 | `GET /points/activation` | `data.activated` + `data.appliedInvitationCode` |
| 绑定邀请码 | `POST /points/activation` | body `{inviteCode, deviceId?}`，成功码 `code=000000` |
| 每日签到 | `POST /points/first-login` | 与账号页「签到」同一接口，返回自己名下的 `invitationCodes` |
| 兑换兑换码 | `POST /points/redemption-codes/redeem` | body `{code}`，成功后积分直接到账 |
| 我的邀请码 | `GET /invitation-codes` | 只读列表；与签到响应里的 `invitationCodes` 同源 |
| 新手任务 | `GET /onboarding/tasks` | 只读清单（`data.tasks` + `earned` / `total`） |
| 领取新手任务 | `POST /onboarding/tasks/complete` | body `{key}`；需求见下 |

绑定邀请码是**一次性**的：已经是 `activated=true` 的账号在服务端直接返回 409
（`already_activated`），前端对应地把输入框和按钮置灰，并显示已绑定的那一个
邀请码。邀请码会先 `strip()` 再上报；没有校园设备号时不带 `deviceId`。

签到响应的 `invitationCodes`（`inviteCode` / `status` / `usedCount` /
`maxUses`）会随签到结果写进账号文件的 `taskCache`，所以重开页面就能看到
「我的邀请码」，不必再点一次签到。`taskCache` 只是**展示用缓存**，真实状态
仍以 `GET /points/activation` 为准。任务页初次加载会并发拉 `points/activation`
/ `onboarding/tasks` / `invitation-codes` 三个只读端点，任一失败只影响它自己那
一块（写进对应字段的 `error`），不会拖垮整页。

#### 新手任务（onboarding）

客户端的新手任务共 8 项，奖励与 key 取自官方 `native-points-client.js`：

| key | 奖励 | 说明 |
| --- | --- | --- |
| `first_message` | 500 | 发送第一条消息（需服务端证据） |
| `pick_skill` | 1000 | 选择并使用一个技能（需服务端证据） |
| `generate_ppt` | 1500 | 生成一份 PPT（需服务端证据） |
| `set_schedule` | 1000 | 设置一个定时任务 |
| `install_skill` | 1500 | 安装一个技能 |
| `configure_remote` | 1000 | 配置远程连接 |
| `create_soul` | 1500 | 创建一个 Soul |
| `share_soul` | 2000 | 分享一个 Soul |

`first_message` / `pick_skill` / `generate_ppt` 属于**服务端核实**任务：发奖要由
loomy-core 记录到本账号真的做过（发消息 / 选技能 / 出 PPT），客户端只在对应运行
结束后才调 `complete`。token-farm 无法制造这些证据，也**不做**腾讯验证码，所以
面板上这三项只展示、不提供可点的领取按钮。

其余任务点「领取」会直接 `POST /onboarding/tasks/complete {key}`：成功则积分到账
（返回 `alreadyCompleted` / `balance`）；上游要奖励安全验证（`rewardVerification`
/ 验证码）或证据不足时，把上游 `code` / 描述**原样上抛**（`onboarding_failed`），
前端如实显示原因，绝不谎报成功。领取成功会清掉该账号的积分缓存，下次查询拿到新值。

HTTP 接口（`server/routers/platforms.py`）：

- `GET  /api/platforms/loomy/accounts/{uid}/tasks` —— 只读状态（登录用户）：
  激活情况 + 签到缓存 + 邀请码列表 + 新手任务清单；
- `POST /api/platforms/loomy/accounts/{uid}/tasks/{action}` —— 执行
  `checkin` / `bind_invite` / `redeem` / `complete_task`（管理员）。
  `checkin` 与 `/checkin` 共用同一把账号锁，不会重复入账；`complete_task`
  的 body 用 `{task_id}`（也认 `{key}`）。

---

## 5. 平台设置

`/api/platforms/loomy/settings`（界面：账号页 →「平台设置」）：

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `max_in_flight` | `2` | 单账号在途请求上限（0 = 不限） |
| `request_timeout` | `300` | 非流式请求读超时（秒） |
| `idle_timeout` | `60` | 流式连续无数据多久中止（秒） |
| `max_accounts_try` | `3` | 一次对话最多尝试几个账号 |
| `min_credits` | `5000` | 保底积分：余额低于该值的账号只作最后候选（`0` = 关闭） |
| `session_affinity` | 开 | 同一会话固定到同一账号（上游缓存按账号隔离） |
| `session_affinity_ttl` | `1800` | 会话亲和的滑动 TTL（秒） |
| `catalog_ttl` | `21600` | 模型目录缓存（秒） |
| `catalog_retry_ttl` | `600` | 目录拉取失败后多久不再尝试（秒） |
| `catalog_timeout` | `10` | 隐式拉取目录的超时（秒） |
| `credits_ttl` | `60` | 积分缓存（秒） |
| `credits_timeout` | `20` | 积分 / 签到查询超时（秒） |
| `cooldown_429` | `0` | 429 时冻结账号的秒数（0 = 不冻结，直接上抛；>0 冻结并换下一个账号） |
| `cooldown_5xx` | `0` | 5xx 时冻结账号的秒数（0 = 不冻结，直接上抛；>0 冻结并换号） |

账号级可改「权重」（SWRR 选号）、「仅签到」（退出选号但签到 / 任务照常）与
「停用 / 冷却」，与 Trae 同一套界面。

`min_credits`（保底积分）与 WorkBuddy 的「保底积分」同语义：池里还有余额充足
的号时，低于阈值的号只排到最后，不会被彻底排除；全部低于保底时照常使用，
不会因此报「没有可用账号」。余额取最近一次查询 / 签到登记的积分快照，
从未登记过余额的账号不参与判断（避免把刚导入的号误判成 0 分）。

---

## 6. 出口代理

与其它平台共用账号出口规则（见 [`account-proxy-routes.md`](account-proxy-routes.md)）：

1. 账号绑定的线路（`proxy` 字段）；
2. 代理池；
3. 全局上游代理（`WB_HTTP_PROXY`）；
4. 直连。

导入时如果账号已经绑定线路，登录请求也从同一条出口走；代理池线路里的
`{account}` 会话名会随账号一起保存（`proxy_session`），改昵称不会换出口 IP。

微信扫码登录的**取码请求**、短信验证码的**发码 / 验码请求**都发生在账号存在
之前，只能走「全局上游代理（`WB_HTTP_PROXY`）→ 直连」，与账号线路无关。

---

## 7. 已知限制与排障

- **没有 refresh token**：只有 session 的账号不能续期。想要自动续期，请用
  「手机号 + 密码」导入；微信扫码与短信验证码得到的账号同样没有密码，只能
  重新扫码 / 重新收码。
- **业务码级登录失效**：上游可能 HTTP 200 但返回 `code=100002` / `020002`
  或 desc 含「登录已失效」（实测 `/models`、`/points/records`、
  `/chat/completions` 都是这个形状，连流式请求也回 JSON 而不是 SSE）。适配器
  把两者都统一归成 401 `login_expired`，**但不清空本地会话**：凭据是否还有效
  由下一次真实请求说话。对话路径会在 401 / 403 时用保存的密码自动重登一次；
  积分 / 签到不自动重登，只报「登录已失效」，点「刷新」即可。
- **对话 401 / 403**：自动用保存的密码换一次新会话并重试；没有密码则换下一个
  账号，全部失败后返回明确错误。
- **上游要求 `traceparent` 头**：缺失时上游会挂起不回包。适配器已按客户端格式
  生成（`00-<32hex>-<16hex>-01`），不需要手工配置。
- **模型被静默换掉**：如果客户端一直拿到 `spark-x2.6` 的回答，通常是模型名没
  经过别名翻译——请确认请求用的是 `loomy/<对外 id>`。
- **扫码 / 验证码登录只存在单进程内存**：`uvicorn --workers N > 1` 时，
  `login/start` 落在哪个 worker、后续轮询 / 提交验证码打到哪个 worker 是不确定
  的，可能返回「登录会话不存在」；二维码会话与 Trae 的回调服务一样要求单进程
  部署。
- **签到收入为 0**：当天重复签到是幂等的（`already=true`），不是失败。
- **新手任务不能全部领取**：`first_message` / `pick_skill` / `generate_ppt` 需
  loomy-core 记录到本账号真实操作过才发奖，且上游可能要求腾讯验证码；token-farm
  既不能造证据也不做验证码，所以这三项只读展示。其余任务点「领取」直接打上游，
  若上游要验证 / 证据不足会把原因原样显示，属预期行为而非缺陷。

参考实现：[`xingluoyuankong/loomy2api`](https://github.com/xingluoyuankong/loomy2api)
（MIT）。本仓库只重写了与 token-farm 契约相关的部分，未引入其 HTTP 服务、面板
与账号池实现。已核对的参考提交（`eed1efa` → `cb27afd`）与取了 / 不取的能力
记在维护者文档 `docs/reference/loomy-ref.txt` 里（不在本发布包内）。
