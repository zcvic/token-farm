# 网关（`upstream/`）改成「上游基线 + 本地定制」的正规 fork

> 维护者文档，不进发布包。目标是把 `upstream/` 从**一次性快照 + 手工移植**改成
> **可合并的 fork**：上游每出一版只做一次三方合并，不再逐个补丁评估能不能 apply。
>
> 这是「方案 A」。截至 2026-12-29，基线建设、分 7 批向前移植与 `main` 切换均已完成；
> 以后上游出新版按第 3 节合并即可。

## 1. 结论先说

- 上游的 `workbuddy2api` 源码**没有公开 git 地址**，但维护者把它打成一个固定
  Release 附件公开分发：<https://github.com/ithtelab/workbuddy-manager/releases/download/upstream-src/workbuddy2api-src.tar.gz>
  （每次发版覆盖，内容 = 该版本 112 个顺序补丁后的完整源码）。
- 本仓已把该附件落成基线分支 `wb2a/base`（**已推送 origin**），并且**校验过来源**：
  下载文件的 sha256 = `be471c73172ef5b0eb2964d9b44f9fdeb972c21c297deaccbc7b64cc9703e8a1`，
  与记录在 `dev/wb2a-baseline.json` 的 `sha256` 逐字节一致（对应 v2.17.0）。
- 基线树 id：`a3afd4402d11a8bb8e36accf4d69bd07553d7a56`（`git rev-parse wb2a/base:upstream`）。
  上游自己记的 `upstream_id` 是 `90e651e6…`；本地算不出同一个值只是因为 Windows
  检出丢了可执行位（tree 哈希含 mode），**内容一致**，溯源以压缩包 sha256 为准。

## 2. 分支布局

```text
main              日常开发；upstream/ 是「当前在用的网关源码」（origin/main）
wb2a/base         只放**纯上游**源码（subtree = upstream/），一次一个版本（已推送 origin）
wb2a/port         基线 + 本仓定制（fork 分支；已推送 origin）
wb2a/core-*       移植期间的批次分支（可只留本地；提交均已合入 wb2a/port）
```

当前状态（2026-12-30）：

| 分支 | 提交 | 说明 |
|---|---|---|
| `wb2a/base` | `1bed03c4` | 纯上游 v2.17.0（`upstream-src` 附件解包，已推送 origin） |
| `wb2a/port` | `7a8ed1a6` | 基线 + 本仓定制的 7 批移植与合并提交（已推送 origin） |
| `main` | `3f4801cc` | 本仓在用版本；`upstream/` 取自 `wb2a/port`（v1.5.0） |

**远端保存约定（2026-12-30 补）**：`wb2a/base` 与 `wb2a/port` 必须推送到 `origin`，
不能只留本地。只在本地保存有真实丢失风险：`dev/wb2a-baseline.json` 只记了来源 URL 与
sha256，而上游 `upstream-src` 附件每次发版都会覆盖，旧版本的 tarball 未必还能重新下载；
同时本地分支丢了也会丢失分 7 批的合并与冲突处理历史。`wb2a/core-*` 中间分支可以只留本地
（其提交已被 `wb2a/port` 的合并历史包含），但 `wb2a/base` 和 `wb2a/port` 建议随仓库远端
长期保留；更稳妥的做法是再把每个版本的 `wb2a-src.tar.gz` 也归档到内部存储。

## 3. 以后怎么用

### 3.1 上游出新版（刷新基线）

```bash
# 1) 下载新附件并核对 sha256（必须与上游 dev/upstream-source.json 一致）
curl -L -o wb2a-src.tar.gz \
  https://github.com/ithtelab/workbuddy-manager/releases/download/upstream-src/workbuddy2api-src.tar.gz
sha256sum wb2a-src.tar.gz

# 2) 在基线工作树里换掉 upstream/，提交一次（历史按版本线性增长）
cd <wb2a/base 工作树>
rm -rf upstream && mkdir upstream
tar -xzf wb2a-src.tar.gz --strip-components=1 -C upstream
git add -A upstream && git commit -m "chore(wb2a-base): pristine workbuddy2api <版本> (sha256 ...)"

# 3) 把新基线合进 fork（冲突 = 我们改过的地方，按模块解决）
git switch wb2a/port
git merge wb2a/base

# 4) 跑网关验收（见第 5 节），通过后把 wb2a/port 的 upstream/ 同步回 main
#    并把两个远端分支一起推走（别只留在本地）
git push origin wb2a/base wb2a/port
```

### 3.2 为什么不是 `git subtree`

本仓是单仓、`upstream/` 就在 `main` 里；用两个普通分支 + 目录级 diff 已经够用，
且 `git archive HEAD:upstream` 的发版方式不变。引入 subtree 只会多一层命令负担。

## 4. 当前差异盘点（`git diff main wb2a/base -- upstream/`）

461 个文件：**205 个上游新增**（`A`）、**119 个本仓独有**（`D`）、**137 个两边都改**
（`M`）。完整清单见 [upstream-fork-inventory.txt](upstream-fork-inventory.txt)。

注意：这份 diff 同时包含「上游这几个月新增/改写的部分」与「本仓定制」，因为本仓
快照落后上游若干版本；向前移植时要按下列三类分别处理，**不能整份当定制**。

### 4.1 上游新增、本仓该直接采用（205 个，`A`）

包括上游近半年拆出来的模块与工程配套，例如：

- `internal/upstream/resource_summary.go`、`credit_reserve*.go`、`expiry_window*`：
  资源汇总从 `client.go` 内联实现拆成模块并加了 raw 字段校验 / 定点数 / 冻结额度
  ——这正是 0111 补丁的底座（本仓之前无法 apply 的根因）。
- `internal/auth/storage.go`、`refresh_generation.go`：0105–0108 的底座。
- `internal/pool/availability.go`、`cmd/server/single_account_reload.go`：0109 的底座。
- `.github/**`、`docs/**`、`scripts/test_*`：上游工程配套，本仓发版不打包，**不影响
  运行时**；移植时按本仓既有口径（en/doc 取舍见 upstream-sync.md）筛掉即可。

### 4.2 本仓独有、需要保留并适配（119 个，`D`）

多为本仓自己抽象出来的模块，上游没有同名文件，向前移植时**整文件带过去**，只需
跟着上游改它们的调用点：`internal/cst/*`（CST 日界）、`internal/pool/checkin.go`、
`cmd/server/hidden_models.go`、`internal/upstream/{device_token*,usage_alias,proxies_json}`
等，以及本仓补的测试。

### 4.3 两边都改（137 个，`M`）——主要工作量

按模块聚合，冲突最密的是：`internal/server/handler.go`、`internal/pool/{pick,state,pool}.go`、
`internal/upstream/client.go`、`cmd/server/{config,main}.go`、`internal/scheduler/scheduler.go`。
这些文件本仓的改动多集中在：

- 出站头集 / UA / 版本三元组（`headers.go`、`client.go` 的请求装配）
- 工具配对与 schema 纠偏（`tool_pairing.go`、`schema_normalize.go`）
- 内容抢救 / 脱敏 / reasoning 镜像（`sanitize*.go`、`content` 相关）
- 选号权重（`weightOf` 的 `expiringWeight`、creditFloor）与本次新增的会话代次、
  `expiring_first`

## 5. 下一步（移植工作清单，按依赖顺序）

1. **先落底座**：把 4.1 的上游新模块原样带入（`resource_summary.go`、`credit_reserve*.go`、
   `auth/storage.go`、`refresh_generation.go`、`pool/availability.go`、
   `cmd/server/single_account_reload.go`）。这些是上游其余改动的编译前提。
2. **先切 `client.go` + `headers.go`（含设备令牌子系统）**：本仓的 `device_token.go`
   是上游的**超集**（多出 `intl` 开关、`device_token_max_len`、内置 SDK 供给器与推送
   槽位），它依赖 `client.go` 里的 `dtPushMu` / `dtPushByUID` / `dtPushGlobal` / `dtFeed`
   字段，而 `headers.go` 在基线里也有一份 `resolveDeviceToken`。所以「设备令牌」不能
   单独成批，必须和这两个文件一起合：先并 `resolveDeviceToken`，再补 Client 字段与
   feeder，最后接 `config.go`（`device_token_intl` / `_max_len` / `_sdk_dir` / `_node`）
   与 `main.go` / `proxy_reload.go` 的 `SetDeviceTokenConfig` / `ConfigureDeviceTokenFeeder`
   / `RunDeviceTokenFeeder`。
3. **其余核心文件**：`handler.go` / `pick.go` / `state.go` / `config.go` / `scheduler.go`
   以**上游版为底**，把 4.3 列出的本仓定制逐段回贴；每回贴一块就 `go build ./...`。
4. **本仓独有模块**（4.2）跟随编译错误改引用点（例如 `cst` 与上游 `softRateResetLoc`
   并存时只保留一套）。
5. **丢掉重复实现**：上游已同构的能力（资源汇总、保活窗口、签到安全等）删掉本仓
   旧写法，避免两套逻辑漂移——这一步会让 `wb2a/port` 的 diff 显著变小。
6. **验收**：`go build ./... && go vet ./... && go test ./... -count=1`（本仓与上游两套
   测试都在），再做 CN/GL 双版本真机冒烟（登录/对话/签到/积分）。
7. **收尾**：`main` 的 `upstream/` 换成 `wb2a/port` 的树 → 发版；此后每批上游更新
   只需 3.1 的三步。

### 已落地的批次（`wb2a/port` 分支）

| 批次 | 内容 | 结论 |
|---|---|---|
| 第 1 批（`7af38736`） | `internal/cst`、`cmd/server/hidden_models.go`、`internal/upstream/usage_alias.go` | `cst`/`hidden_models` 直接可用；`usage_alias` 需把调用点接回上游 `sse.go` 的 `Aggregate` 与逐帧 `NormalizeFrame`；`proxies_json.go` **丢弃**（上游 `routes_file.go` 已有同名 `ProxyTable`） |
| 第 2 批（`6ee9d119`） | 设备令牌子系统：Client 字段（`DeviceTokenIntl`/`dtCfgMu`/`dtPushMu`/`dtPushGlobal`/`dtPushByUID`/`dtFeed`）、`device_token.go` + `device_token_feeder*.go`、`config.go` 四个字段与环境变量、`main.go` 接线 | `headers.go` 的 `resolveDeviceToken` 删掉（我们的实现整份在 `device_token.go`）；`cmd/server` 的 `client_test.go` 里国际版签到用例补 `DeviceTokenIntl: true`（本仓口径：GL 默认不发设备令牌）；基线的 `reloadProxyConfig` 没有 `*upstream.Client` 参数，设备令牌配置的热重载与 `proxy_reload.go` 接线留到 core 批次 |
| 第 3 批（`f2502f2b`） | 签到记账：`pool/checkin.go` + `entry.lastCheckinDay` + `stateAccount.LastCheckinDay` + `persist.go` 往返 | 与基线无冲突，直接可用 |

| 第 4a 批（`b9f87111`） | 10 个可独立编译的 upstream 功能模块：`timing` / `sse_frame_split` / `schema_normalize` / `conv_fields` / `aftertools` / `empty_text_part` / `reasoning_mirror` / `output_budget` / `enterprise_usage` / `benefit` | 只搬源码（测试引用了本仓 `prepareBody` 的新签名，跟 core 批次一起进来）。同批的 `restrict`/`promo`/`checkin_activity`/`checkin_receipt`/`payload_extras`/`headkeepalive` 依赖本仓 `client.go` 的 `billingMeterJSON*`、`checkinMeterPaths`、`defaultCliVersionCN`、`StreamOption` 等，必须等 core 批次 |

四批累计后 `go build ./... && go vet ./... && go test ./... -count=1` 全绿（在 `wb2a/port`）。

### 第 4b 批的发现：`client.go` 要「以基线为骨架、回贴本仓定制」

把本仓 `client.go` 覆盖到基线后编译，基线新增的文件（`auth_policy.go`、`refresh_wait.go`、
`refresh_backoff.go`、`agenttool_search.go` 等）立刻报缺本仓没有的东西：

- 错误分类：`ErrTokenRevoked`、`ErrTokenExpired`、`ErrAccountRestricted`、`ErrRefreshSuperseded`、
  `*upstream.Error.Code`
- 刷新链：`SharedRefreshFailure`、`RefreshTokenWithFallback`、`RefreshTokenIfCurrent`、
  `refreshTokenOnce`、`refreshTokenCore`、`credentialResponse`、`syncRefreshSession`、
  `validRefreshCredential`
- 请求构造：`prepareBody(body, realm, uid, conversationID)`（基线 5 参 vs 本仓 4 参）、
  `checkAccountRealm`、`newV3Request`、`doModelRequest`、`classifyResponse`、`generationKind`
- 资源/流式：`getUserResourceBody(a, soon)`、`CreditBuckets.addExpiry`、`ChatStreamOnce`、
  `chatStreamContext`、`IsUpstreamRestriction`、`StreamOption`

结论：**不能整文件二选一**。正确做法是先采用基线 `client.go` 的骨架（新错误分类 + 刷新链 +
资源汇总新签名），再把本仓独有的 22 个函数与各处定制（设备令牌解析入口、5.13.x 出站头、
缓存别名归一、reasoning 镜像 / 空文本补位 / 工具配对 / schema 纠偏的调用点）逐段回贴。
之后按同样方式处理 `handler.go`、`scheduler.go`、`pick.go`、`state.go`、`config.go`，
每合并一个文件跑一次 `go test ./...`。

### 第 4b–6 批与并行合并（截至 2026-12-29）

- 第 4b 批（`74148169`）：`client.go` 以基线骨架 + 回贴本仓定制（设备令牌字段、11102/14401
  请求级 `ErrModelMissing`、11158 `ErrModelBlocked`、容量信号 `ErrUpstreamBusy` 兼容
  `ErrUpstreamQueue`、restrict/promo/checkin 辅助、billingMeterJSON*、doJSONRaw、
  FetchModelsFirstOK、prepareBody 五参、ChatStream 可选 timing）；`headers.go` 采用本仓
  5.13.x 出站形态（移除基线重新引入的 X-Machine-ID/X-Session-ID）；`payload.go` 合并本仓
  出站管线与基线 tool_choice 严格校验/enum 补 type；`tool_pairing.go` 采用本仓版本；
  `hint.go` 合并 auth 类错误与自身文案；`report.go` 补 billingJSONRaw*；带入
  restrict/promo/checkin_activity/checkin_receipt/headkeepalive 模块；`server/handler.go`
  最小接线 `ErrModelMissing` 400 与 11158 reason。
- 第 5 批（`fa70ff50`）：补齐 `travel.go`（基线 TravelSession + 本仓历史 API）、
  `global_models.go`（基线缓存/媒体旁路 + 本仓多号顺延/失败回退快照/degradedWarnOnce/
  promo）、`sanitize.go`（基线身份注入清洗 + 本仓 TraeCode/DSH 指导段）、
  `agenttool_search.go`、`context_catalog.go`、`growth_bonus.go` 及基线安全加固文件；
  `sse_reader/sse` 接入粘帧拆分与安全心跳透传；checkin_status 兼容平铺成功回执；
  带入 20+ 本仓定制测试。
- 并行合并：`internal/pool`（`dde182a7`，基线 availability/expiry_priority/reply_scope/
  single_account + 本仓 nopick/Status 字段/RealmAuths/CST）、`internal/scheduler`
  （`19b2b795`，基线任务会话守卫/旅行安全状态机 + 本仓签到四态/补签/连登/福利定制）、
  `cmd/server`（`2ac3e1ff`/`9a7d617c`，基线配置骨架 + 本仓热重载/设备令牌/入站体限制/
  restriction_hold/expiring_first 等）、`internal/auth`（`c2fb11dd`，基线 storage/刷新锁/
  配额预留 + 本仓会话代际/毫秒到期/原地热重载/LoadDirReport）。
- 第 6 批（`b9512971`）：`cmd/login` 设备令牌注入、`internal/session` 派生粘性键与
  `ResolveExistingForModel`、`internal/config` 补签上限与保活窗口、`internal/prompt`
  SplitSystemMessages；随后补 sse 截断终态 `TruncationFinishReason` 与身份清洗测试
  （`82b05074`）。

剩余：`internal/server`（非 handler 模块与 `handler.go` 本体、SSE 首帧否决/心跳在基线
sse 框架上的接线）、`cmd/server` 对新 handler 配置字段的接线、最终清理重复实现、
全量测试、CN/GL 冒烟，以及把 `main` 的 `upstream/` 换成 port 树发版。

### 第 7 批与收尾（2026-12-29 完成切换）

- 并行合并 `internal/server` 非 handler 模块（`d95736af`：admin/backoff/logging/
  metrics/tool_search/wafip 合并 + 带入 bodylimit/codexmodels/headkeepalive/
  modelhidden/noselect/rescue/restrict 及测试）。
- 第 7 批（`d7fdeccf`）：`handler.go` 合并（入站体上限/JSON 预检/BOM 容错、空 model
  回落 auto、隐藏名单动态回调、promo 透出与重名消歧、首帧心跳 + sseCommitWriter、
  11140 连坐暂停门、优先账号头、DeriveCacheKey、11133/11153 请求级重试、
  ErrUpstreamQueue 分流与 429/Retry-After 映射、noPick hint、balance refresh 端点、
  applyErrorPolicyFor 会话代次守卫）；`upstream/sse.go` 实现 keepaliveWriter 首帧
  注释心跳；带入本仓 server 测试。`cmd/server` 接线 KeepaliveRefreshWindow/
  MakeupCardsPerRound、hiddenProvider、RestrictionHold/HeadKeepalive/
  MaxPayloadBytes/HiddenModels/Scheduler。
- 收尾（`7a8ed1a6` 同步 config.example.json 覆盖全部配置键；`49da1646` 切换）：
  `main` 的 `upstream/` 已整体替换为 `wb2a/port` 合并树；`upstream` 下
  `go build/vet/test ./...` 全绿，相关 Python 网关/配置/部署测试通过（290 passed）。

说明：基线 v2.17.0 明确移除的服务端拒绝后改写/重放（内容抢救 e2e、首帧否决
HeadVetoError）按上游新策略保留基线语义，对应本仓 e2e 用例保留跳过与说明；
`internal/upstream/headkeepalive_test.go` 中依赖 HeadVetoError 的用例已移除。
补充：`upstream/scripts/` 的 Python 任务脚本（`task_common.py`、`task_runner.py`、
`school_open_day_2026.py`、`scripts/device-token/` 等）沿用本仓版本，未采用基线的
重写版——基线版删除了本仓面板测试依赖的 429 重试、领奖回读、mp 口径回落、技能分享
等行为；后续合并基线脚本改动时需按本仓语义回贴。

此后上游出新版按 3.1 节流程：刷新 `wb2a/base` 后 merge 进 fork 分支即可。

## 6. 风险与取舍

- 这是一次**大改动**（`upstream/` 461 个文件、约 +5.0 万/−2.6 万行），必须独立分支、
  全量 go test + 真机冒烟，不能与面板改动混在一次发版里。
- 移植期间 `main` 继续按「逐批语义同步」（现有做法）走，不受影响；两者可以并行。
- 若上游 `upstream-src` 附件停更或改为私有，基线刷新会断——届时应把每次的
  `wb2a-src.tar.gz` 与 sha256 归档到内部存储，作为不可变基线；同时 `wb2a/base`
  与 `wb2a/port` 两个分支必须长期保留在远端，避免本机丢失导致 fork 历史与基线不可恢复。
