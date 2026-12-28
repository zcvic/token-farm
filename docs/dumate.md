# DuMate 接入（百度搭子）

token-farm 的 **DuMate** 平台对接百度搭子（DuMate）的两套上游：

| 用途 | 地址 |
| --- | --- |
| 网页服务（登录 / token / 签到 / 任务 / 邀请码） | 官方桌面端 `https://console.bce.baidu.com/api/dumate`；旧 Cookie 兜底 `https://www.dumate.cn/api/dumate` → `https://dumate.baidu.com` |
| 模型网关（OpenAI 兼容） | `https://dumate-svc.baidu.com/gateway/apis/v1` |

协议照 [`dumate2api`](https://github.com/wearetheone777/dumate2api)（MIT）重写为
**原生实现**，代码在 `server/platforms/dumate/`；任务 / 抽奖 / 邀请码的细节
直接核对网页客户端 bundle，记录在 [`docs/reference/dumate-ref.txt`](reference/dumate-ref.txt)。
不需要额外部署进程、容器或端口，也没有新增 Python 依赖。

```
client ──dumate/<model>──> token-farm 网关
                             │ 鉴权 / 限流 / 记账（与其他平台共用）
                             └──> DumateAdapter
                                    ├── 账号池（data/platforms/dumate/accounts/）
                                    ├── 百度 Passport 扫码 / 手工粘贴 Cookie / 401 重探
                                    └── 模型网关（SSE 原样透传）
```

DuMate 是**单区域**平台（百度搭子国内站），账号与模型一律记 `realm='cn'`。

---

## 1. 数据存放

| 路径 | 内容 |
| --- | --- |
| `<WB_DATA_DIR>/platforms/dumate/accounts/<uid>.json` | 每个账号一个 JSON（**含明文 Cookie**） |

账号 id 取 `dm_<sha256 前缀>`，由 Cookie 派生：同一份凭据重复导入会覆盖同一条
账号。凭据是**网页 Cookie**，必须含 `BDUSS`；其余字段（`BAIDUID` / `STOKEN` /
`PTOKEN` 等）按 `; ` 归一后原样保存。导入阶段**不联网**。

Cookie 拿到模型网关 token 后才算可用：

```
GET /api/dumate/app/token/get  →  {result: {token, expired_at}}
```

token 约 1 小时，进程内缓存并在提前 5 分钟刷新；解析失败按 50 分钟兜底。
没有 refresh token，Cookie 失效只能重新登录（扫码或粘贴）。

---

## 2. 登录

- **扫码**：服务端走百度 Passport 取码 + 长轮询；连不上时退化成「打开登录页 +
  粘回调」。
- **手工导入**：直接粘贴整段 Cookie（或 `Cookie:` 头）。
- **从本机客户端导入**：读取安装版 DuMate 的
  `%APPDATA%\qianfan-desktop-app\auth.json`，用同目录 `.cookie-key` 做
  AES-256-GCM 解密（`base64(iv(12) | tag(16) | ciphertext)`），同时带出
  `accountProfiles[].bceAccountId` 与 `qianfan_desk_xdg\data\sts\device_id.json`
  的 `device_id`。**只读**，不写回客户端文件；`DUMATE_USER_DATA_DIR` 可覆盖
  用户目录（便携版 / 测试）。历史账号会各解一份，重复 uid 自动去重。

登录成功后凭据与设备信息一起落盘；探活失败会带「待验证 + 原因」导入，不会把
"能登录"误判成"已失效"。这些与其他网页登录平台共用
[`docs/multi-platform.md`](multi-platform.md) §3 的规则。对话请求会把
`bceAccountId` / `deviceId` 带进网关身份头（见 §5）：BG-* 这批新模型只认
`X-Dumate-Prd-Source: personal` + `X-Dumate-Device-Id`，缺了会 400。

`bceAccountId` 不只用于 BG-* 的必备头，它还是网关的**用户维度**。扫码 / 手工
Cookie 导入时如果账号文件里没有它，适配器会在探活（`refresh_account`）或首次
对话前用网页 `GET /api/dumate/user/info` 补一次并落盘（`bceAccountId` /
`userId` / `passportId`），之后出网头、`Baggage` 与 `extra_parameters.user_domain_id`
都使用真实 id；只有补失败时才退回本地占位 `global`。否则所有没有桌面身份的
账号会共用同一个匿名限流桶，`user_rate_limit_exceeded` 来得比官方客户端早得多。

---

## 3. 积分 / 签到

- **积分**：`GET /points/quota_overview` 的 `left`，默认 60 秒缓存。套餐明细里的
  `granted_at` 由上游 `startDate`（秒）折成毫秒。
- **签到**：每日奖励由服务端在 **00:00 自动发放**，`loginBonusInfo.hasIssued`
  通常已经为 `true`，手动 `loginBonus` 不会再发。因此 `earned_credit` 不能只看
  签到前后的 `left` 差额（会恒为 0）：适配器会从 `packages` 里找
  `source='login_bonus'` 且 `granted_at` 落在当天的包，取 `total` 作为到账额，
  并把这次发放时刻记进账号的 `checkin.auto_grant_at`，反复点签到不会重复计入
  「积分收支」。最近一次真正到账的 `earned_credit` / `earned_at` 会持久化，
  重载后仍可见；`month_points` / `total_times` / `sign_in_days` 原样透传给面板。
  签到接口同时校验 `X-Dumate-Client-Type` 与 `dumate-version`：必须按桌面端发
  `desktop` + 当前版本，只发 `web` 会被业务码 `410105` 拒掉
  （「您当前版本无法参加此活动，请更新成最新版本」）。1.0.105 起 `loginBonus`
  的 POST body 带 `riskContext`（见 `docs/reference/dumate-ref.txt`）。
- **一次性积分福利（1.0.105）**：`POST /points/activity/status`（body
  `{activityIds:["old_n4k7p2","new_r8m3x9"], activity_version:2}`）查新人 /
  老客 5000 积分活动，`activityList` 里有 `available` 且未 `granted` 时再
  `POST /points/activity/grant`（body `{activityId}`）。签到流程会在每日奖励
  之后顺带领取一次并把这些积分并入 `earned_credit`（结果里另带
  `bonus_credit` / `activity_grant`，账号 `checkin.activity_grant` 持久化）；
  活动是一次性的，已领取后重复签到不会再记收入。领取失败不影响每日签到。
- **对话消耗**：`GET /points/records/usage?startAt=&endAt=&page=&limit=`
  （必须带 `startAt` / `endAt`，否则报「参数错误:StartAt」）。`consumedPoints`
  是窗口内总扣费，`list[]` 是逐条扣费（`createdAt` 秒、`pointsChange` 带负号
  字符串、`conversationName`）。`adapter.usage` 查「今天」与「近 7 天」两段，
  在用量弹窗展示消耗额与最近明细。上游对话题 `usage` 不含积分字段（只有
  token），所以本端**不写** `usage_daily.credit`。
- **对话消耗入账（可选）**：默认关闭，只在用量弹窗展示。打开「上游配置 →
  对话消耗入账」后，适配器会把会话扣费记录同步到 `dumate_usage_records`
  （指纹去重，重复同步不会重复计账），并作为支出并入 `/api/stats/credits`
  的 DuMate 视图与「全部」视图（cn 口径）。回补窗口可设 1–90 天，默认 7 天；
  打开用量弹窗与每日平台签到时会各同步一次。关闭开关即恢复旧口径。
- **用量弹窗**：余额 + 套餐明细（过期时间上游给毫秒，对外统一成 epoch 秒）+
  今日 / 近 7 天对话消耗与最近扣费记录，并标明这些消耗是否已计入积分收支。

---

## 4. 平台任务

DuMate 账号页的「任务」分段（`supports_tasks=true`）包含成长任务、抽奖与
邀请码。与 `checkin` 的分工：`checkin` 是每日固定动作，调度器会自己跑；
任务由用户**显式**触发；抽奖另有每日自动入口（见 4.3）。

| 动作 | 上游 | 说明 |
| --- | --- | --- |
| `sync` | 四路只读接口 | 只刷新面板，**不签到**（签到必须显式走 `checkin`） |
| `checkin` | `loginBonusInfo` + `loginBonus` | 签到后刷新任务面板 |
| `complete_task` | `POST /activity/growth-plan/task/complete` | 传 `task_id` 只做一条；不传时只跑可自动任务 |
| `draw` | `POST /activity/growth-plan/draw` | 后端每次生成新 UUID；没有次数时直接 409 |
| `claim_prize` | `POST /activity/growth-plan/prize/claim` | 只给实物奖，积分 / 会员奖自动到账 |
| `bind_invite` | `POST /invitation_code/redeem` | 填写别人的邀请码，一次性 |

### 4.1 成长任务

任务列表 `POST /activity/growth-plan/tasks`，body 带 `device: pc`、`version` 与
`riskContext`（安装版 1.0.105 桌面端口径）；`device=pc` 才会返回 PC 侧任务
（`PC_PUSH` / `DUAL_LOGIN`），字段见 `docs/reference/dumate-ref.txt`。完成
判据与客户端一致：`completed_count >= repeat_count`。1.0.105 新增的
`CREATE_SCHEDULED_TASK` / `FIRST_CREATE_SCHEDULED_TASK` /
`MEDIA_SUITE_CREATION` / `SUITE` / `COFFEE_TEAM` / `CODE_MODE` 等类型归为
`manual_reason=client`，不冒充可自动完成。

可自动完成的类型：

| 类型 | 处理 |
| --- | --- |
| `QUERY_INPUT` | 先用该账号发一条匹配 `query` 的消息（`model-text`，`max_tokens=128`），再上报完成 |
| `USE_SKILL` | 直接上报完成 |
| `INVITATION` / `INVITED` | 标 `manual_reason=invite`，提示「需邀请好友注册」 |
| `FIRST_PRO_AUTO_RENEW` 等订阅类 | 标 `manual_reason=subscription`，提示「需开通 / 续费会员」 |
| 其它（`PC_PUSH` / `SUITE` …） | 标 `manual_reason=client`，提示「需在客户端完成」 |

`complete_task` 的返回除逐项 `results` 外还带计数：`new_count`（本次真正点亮）、
`already_count`（此前已完成 / `410121`）、`skipped_count`（需手动）、
`fail_count`，以及快照里的 `task_total` / `task_done` / `auto_pending`。
界面用这些数字直接更新面板，不用再猜「完成数」是否含旧账。

一键完成会连续发消息 + 多次上报，上游有频控：单条任务遇到 `429` 或 `5xx`
会按 `Retry-After` 重试**一次**（只重试该任务的上报，不重跑已发出的消息）；
业务拒绝（如 `410121`，协议层同样包成 502）不重试。

上游业务码 `410121` 表示「该任务次数已发放」，并发 / 重复提交时常见，按已
完成处理，不算失败。任务**非每日重置**。

`task_id` 在任务列表里是数字，完成时也必须按数字发送（`{"task_id": 10204}`）。
上游按 int 绑定，发字符串会返回「参数错误:TaskID」——这是 2026-12 实测的
接口行为；面板内部统一用字符串展示，`client.complete_task` 出网前会还原
成数字（纯数字串才转，`daily_signin` 这类字符串 id 保持原样）。

### 4.2 抽奖

`GET /activity/growth-plan/draw/status?source=pc` 返回剩余次数、奖品池、
我的奖品与中奖记录；`POST /activity/growth-plan/draw` 的幂等键在 body
（`x-bce-request-id`，请求头带同值 `X-Bce-Request-Id`），body 同时带
`source: pc` 与 `riskContext`（`completeTask` 同样带 `riskContext` 与
`source: pc`）。**每次必须新 UUID**，复用会被上游当成重复请求。

带 `bce-user-info` 的登录态会优先走官方桌面端同款 `console.bce.baidu.com`
并把 Cookie 里的 `bce-user-info` 作为 `csrftoken` 请求头，同时带账号的
`X-Dumate-Device-Id`；这样成长计划写动作不会被 `dumate.baidu.com` 判成
`antibot_risk_blocked`。若上游仍返回风控 `notice`，会按其中的业务码与文案
报错，而不是笼统的「缺少 draw_record_id」。

成功响应顶层就是中奖记录（`draw_record_id` / `prize_name` / `prize_type` /
`remaining_draws`）。`prize_type=PHYSICAL` 的实物奖需要收货信息后再调
`prize/claim`；对已 SUCCESS 的记录重复领取会报「参数错误:DrawRecordID」。

### 4.3 自动抽奖（每天一次）

抽奖次数不抽会过期，但任务页的抽奖要按账号一个个点。`services/platformdraw.py`
每天在**可配置的整点**巡检一次：读取每个账号的 `draw_status`，`remaining_draws > 0`
才请求抽奖，并一直抽到用完（单账号最多
`AUTO_DRAW_MAX_PER_ACCOUNT` 次，防止上游返回异常大的数字把巡检拖死）。

- 开关与时刻存在平台设置里：`platforms.dumate.auto_draw`（默认开）与
  `platforms.dumate.auto_draw_hour`（0–23，默认 10 点）。界面在「设置 →
  上游配置 → 自动抽奖」，也在任务页抽奖分段旁说明。
- **停用与冷却中的账号跳过**：这两个状态表示「现在不要动它」。
- 同一平台**同一小时只跑一次**：先记「已跑」再执行，中途失败或进程退出不会
  在同一小时反复触发；两个账号之间、两次抽奖之间都有间隔，避免频控。
- 单个账号 / 单个平台失败只记在该行摘要里，不影响其它账号与平台。
- 抽到实物奖只返回 `needs_claim=true`，不会自动填收货信息；积分 / 会员奖
  由上游自动到账。

自动抽奖与 `dailyplan` 的平台签到互不依赖：建议把抽奖时刻放在签到之后
（默认 10 点晚于签到默认 9 点），确保当天新发的次数已经到账。

### 4.4 邀请码

| 接口 | 用途 |
| --- | --- |
| `GET /invitation_code/get?activityId=` | 自己名下的邀请码与生成时间 |
| `GET /invitation_code/invited/count?activityId=` | 已邀请人数 / 累计积分 |
| `POST /invitation_code/redeem` | 填写别人的邀请码 |

规则：邀请码**区分大小写**（只 `strip()`，不折叠）；新账号注册 7 天内可填
一次，不能填自己的码。活动 id 为 `growth_plan_2026`，官方文案「双方各领
2000 积分」。

### 4.5 状态读取与缓存

`task_status` 并发读四路（任务 / 抽奖 / 邀请码 / 邀请统计），**只读**，
不会顺手签到或抽奖。单路失败按路回落账号文件里的 `taskCache`，并把
`{endpoint, code, message}` 放进 `errors`，面板其余分段照常显示。账号页的
批量签到写在账号的 `checkin` / `points` 字段上，任务面板会读取它显示上次
签到结果（不必在任务页再签一次）。

写操作按账号串行，使用独立的 `_task_locks`：完成任务途中 `_token_for` 会拿
token 锁，同一把锁不可重入会死锁。所有写接口由路由记审计
（`run_platform_task`），且要求管理员。

---

## 5. 模型

- 对外模型 id 统一加 `dumate/` 前缀（如 `dumate/model-text`）。
- 模型清单优先读本机客户端 `qianfan_desk_xdg/<account>/config/opencode/opencode.json`
  ，其次读缓存，最后回落到包内 `catalog.json` 快照。
- 内置快照按 2026-12-28 客户端目录（1.0.105.704）刷新（`asOf=2026-12-28`，
  与 1.0.104 同一份 43 条 / 18 个对话模型；仅版本与核对日期更新）：
  客户端启动时同步的 43 条模型里过滤出 18 个对话模型；`glm-5` 是 `model-text`
  的别名不进目录，内部 `model-*`（`model-text` 除外）、OCR / 向量 / 重排 / 生图
  条目也被过滤；已下线的 `BG-*` / `minimax-m4` / `glm-53` / `glm-54` /
  `deepseek-v4-pro` 不再保留。
- **实测模型映射 / 积分 / 速率（2026-12-21）**：`glm-5`、`dm-auto-model` L0 档、
  `qianfan-ocr`、`qwen2.5-vl-32b-instruct` 等实际路由到
  `deepseek-v4.1-flash-low-latency-1017`（DeepSeek-V4.1 Flash，约 1× 价格档）；
  `qwen3.5-397b-a17b` 实际为 `qwen3.8-flash`；`qwen3.5-35b-a3b` 实际为
  `n2p5sdmw_qwen35-35b-a3b`；`model-tm-deepseek` 内部调用不扣积分。
  完整 42 条模型的实测结果见
  [`dumate-model-benchmark-2026-12-21.md`](dumate-model-benchmark-2026-12-21.md)。
- `reasoning` 标记取客户端 `thinking.mode`（`switchable` / `always` 算会思考，
  `never` 不算）：1.0.105 目录里是 `dm-auto-model/text.L1` /
  `dm-auto-model/text.L2` / `ernie-v55-flash-preview` / `kimi-k31` /
  `qwen38-flash` / `qwen4-max` 六个。它只影响模型列表的
  「支持推理」标记与筛选；真正的档位下发仍只走 `reasoning.py` 的白名单。
- 上游只认 `max_tokens`：`max_completion_tokens` 会先收敛成单一 `max_tokens`
  （两值不等取较大者），再按模型实测上限钳制。
- 对话请求头对齐桌面客户端：`X-Dumate-Prd-Source: personal` +
  `X-Dumate-Device-Id`（账号里的 `deviceId`；扫码 / 手工账号没有时按 uid 派生
  稳定的 `1|windows.<sha256>`）+ `X-Dumate-Account-Id`（`bceAccountId`；扫码 /
  手工账号会先从 `/user/info` 补齐并落盘，见 §2，只有补失败时才用 `global`
  占位）。2026-12-10 实测 BG-* 缺设备号或来源头会回 400
  `required headers invalid: bad request`；旧模型带上无副作用。
- **按官方出网日志逐项对齐**（`Gateway.log` 的 `To remote-llm` 行；字段集合取自
  2026-12-10 的 1.0.101.613 样本，版本段已跟到安装版 1.0.105.704）：

  | 出网字段 | token-farm 取值 |
  | --- | --- |
  | `User-Agent` | `<ai-sdk 前缀> DumateApp/1.0.105.704`，见 `constants.CHAT_UA` |
  | `Baggage` | `dumate.uid` / `dumate.request_id` / `dumate.session_id` / `user.id` / `dumate.device_id` |
  | `X-Dumate-Session-Title` | 首条用户消息的纯文本（≤60 字），见 `_session_title` |
  | `X-Dumate-Request-Id` | 每次新 UUID（`X-Bce-Request-Id` 同值） |
  | 体 `extra_parameters` | `{"request_source": "qianfan-desk", "user_domain_id": "<bceAccountId>"}` |
  | 体 `stream_options` | `stream:true` 时补 `include_usage:true`（官方后端同口径） |

  `extra_parameters` 是官方客户端固定注入的一块（`dumate-main-server` 的
  `handler.injectExtraParameters`）：缺了它请求照样能跑，但网关认不出「来源是
  官方桌面端、用户是谁」，配额与频控按匿名口径统计，`user_rate_limit_exceeded`
  （用户级限流）会比官方客户端来得早得多。`Baggage` 则是网关的用户 / 会话计数
  键。两者都**只补缺不覆盖**：调用方自己带的键原样保留。

  2026-12-14 用安装版 `dumate-main-server.exe`（1.0.102.652）反汇编复核；
  2026-12-28 复核 1.0.105.704 仍保留同一组常量与头注入：
  `handler.extractAndOverrideLLMRequest` 注入的 `request_source` 固定为
  `qianfan-desk`，`user_domain_id` 取后端 `DUMATE_ACCOUNT_ID`（即登录态里的
  `bceAccountId`）；`helpers.AddDumateHeaders` 从登录态设置
  `X-Dumate-Account-Id` / `X-Appbuilder-Dumate-Account-Id` /
  `X-Dumate-Prd-Source` / `Authorization` / `X-Dumate-Device-Id`，并把
  `DumateApp/<版本>` 追加到 `User-Agent`。官方侧没有 `global` 这类占位账号，
  所以本仓把「补不齐真实 `bceAccountId`」视为身份缺失，而不是换一个假用户。
- **入站那一段的头**（`X-Requested-With` / `X-Dumate-Client-Type` /
  `dumate-version` / `X-Dumate-Channel`）在出网日志里并没有出现：网关不依赖，
  保留是因为多一个已知头不会更糟，删掉也换不来收益。网页接口（token / 签到 /
  任务等）也补了同样的 XHR / 版本 / 渠道指纹（与桌面端 `console-client.js`
  同口径），`X-Dumate-Client-Type` 统一发官方桌面端的 `desktop`；签到接口
  要求 `desktop` + `dumate-version`，发 `web` 会返回业务码 `410105`
  「您当前版本无法参加此活动，请更新成最新版本」（2026-12-21 实测）。
- **请求节奏**：上游的「用户级限流」按**用户维度**记滑动窗口
  （`user_rate_limit_exceeded`，实测 `Retry-After` 可达数分钟）。官方客户端在
  一条会话里一次只发一个请求，而本仓单账号并发放宽到 2，连发几轮就会整窗口被
  拒。因此对话请求在拿到并发名额之后还要按 `request_interval`（默认 500ms，
  0 = 关掉）排队，见 `platforms/pacing.py`。调大它能进一步压 429，代价是单号
  吞吐下降。
- **模型级小时额度**：`deepseek-v41-flash` 除用户级滑动窗口外，还另有一层很小
  的独立额度（2026-12-15 实测）：同一账号先成功后立刻再发就会 429
  `user_rate_limit_exceeded. 用户级限流`，响应只给 `guard-retry-after-ms`
  ≈ 3600000（没有标准 `Retry-After`）；空闲几分钟后再发又能成功一次。它和
  `model-text` / `dm-auto-model/text.L0` 是同一后端
  （`X-Dumate-Gw-Realmodel: deepseek-v4.1-flash-low-latency-1017`，价格与能力
  一致），官方桌面端自己对话也只发这两个名字，所以出网时按
  `constants.MODEL_ALIASES` 换成 `model-text`；对外的
  `dumate/deepseek-v41-flash` 与记账名不变。其它模型的 429 仍按上面的请求
  节奏处理。
- **429 的等待时间**：除标准 `Retry-After` 外，还读取网关的
  `guard-retry-after-ms`（响应头）和 `retry_after_ms`（错误体），把毫秒换算成
  秒交给客户端；模型级限流只回这两个字段，不读就会把一小时的窗口当作「立刻可
  重试」。
- 思考档位只对同一后端的白名单模型生效，见 `server/platforms/dumate/reasoning.py`。

### 5.1 与官方客户端对照（抓包 / 落盘）

排查限流差异时，两边各留一份请求样本再逐字段比：

| 来源 | 开关 | 内容 |
| --- | --- | --- |
| token-farm | `WB_DUMATE_DUMP_DIR=<目录>` | 网关请求方法 / URL / 头（`Authorization` / `Cookie` 等脱敏）/ 体 + 响应状态 / 体 |
| 官方客户端（实时） | `dev/dumate_capture.py` + mitmproxy | 命中 `dumate-svc` / `dumate.cn` / `console.bce` 等域的请求 NDJSON |
| 官方客户端（日志） | `dev/dumate_capture.py --from-log` | 把 `Main.log` 里的 `dumate gateway request` / `[OPENCODE PROXY]` 行转成同形状 |

```bash
# 官方侧：直接把现有日志转成 NDJSON（不开代理也能看一部分）
uv run python dev/dumate_capture.py --from-log \
  "%APPDATA%/qianfan-desktop-app/log/desktop-main/Main.log" \
  --out dev/dumate-capture/official.ndjson

# 实时抓包（需信任 mitmproxy CA，或给 Electron 加 --ignore-certificate-errors）
uv run --with mitmproxy mitmdump -s dev/dumate_capture.py \
  --set dumate_out=dev/dumate-capture

# 对比两份 NDJSON 的对话请求头
uv run python dev/dumate_capture.py --diff \
  dev/dumate-capture/official.ndjson dev/dumate-capture/requests.ndjson
```

> 官方聊天链路是 `opencode → http://127.0.0.1:52922/api/qianfanproxy/v1 →
> dumate-main-server → https://dumate-svc.baidu.com/gateway/apis/v1`。抓包看到的是
> 第一段（本地代理入站头）；它进网关前的出网头在 `Main.log` 的
> `dumate gateway request` 与 Go 二进制里，与 token-farm 对照时以出网头为准。

---

## 6. 测试

`server/tests/test_platform_dumate_adapter.py` 全部离线（假客户端），覆盖
Cookie 归一与脱敏、目录降级、选号、token 缓存与 401 重试、`max_tokens`
钳制、SSE 扫描、签到与积分、成长任务（字段归一 / 自动完成 / 410121 /
一键完成的跳过口径 / 限流重试 / 手动原因）、抽奖（请求体双幂等键、每次新
UUID、空池）、邀请码（拒绝自己的码 / 大小写只 strip）、任务缓存的按路回落、
本机客户端导入（AES-256-GCM 解密 / 多账号 / 设备号）、网关指纹（UA /
`Baggage` / 会话标题 / `extra_parameters` 补缺不覆盖 / `stream_options`）、
身份补齐（缺 `bceAccountId` 时从 `/user/info` 落盘真实 id）、对话请求间隔
（默认 500ms、0 = 关掉）、`riskContext`（网页写接口 / 签到 / 任务 / 抽奖 /
邀请码）、一次性积分福利的状态 / 领取 / 签到只记一次，以及百度扫码登录的
事件 / 兑换解析与会话状态机。

`server/tests/test_platform_auto_draw.py` 覆盖每日自动抽奖的调度口径：
到点、开关、同一小时只跑一次、失败不阻塞其它平台；抽奖循环本身（无次数不
发请求、抽到用完、单号失败隔离、单号上限）在 DuMate 适配器测试里。