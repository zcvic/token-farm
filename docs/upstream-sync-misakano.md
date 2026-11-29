# 参考仓待同步清单（workbuddy2api-panel）

> 维护者文档，不进发布包。同步原则与 `git am` 操作见
> [upstream-sync.md](upstream-sync.md)。

这份清单回答一个问题：参考仓
[`misakano7545/workbuddy2api-panel`](https://github.com/misakano7545/workbuddy2api-panel)
里还有哪些**对本项目有价值、但尚未同步**的能力。

结论按优先级分三档，每项都写清「能力 / 来源 / 本地现状 / 建议动作 / 成本与风险」。
清单本身不产生代码改动；真正移植时，一次同步对应一个提交，并在
`docs/reference/workbuddy-panel-ref.txt` 追加该提交号。

> **编号前缀**：本文的条目在正文里写成 `M-P0-1` 形式（M = misakano）；
> [upstream-sync-baseline-gaps.md](upstream-sync-baseline-gaps.md) 那份写成
> `G-P0-1` 形式（G = gaps）。两份文档原本都用裸 `P0-1`，同名条目指的不是同一件
> 事（例如两边的 `P2-8` 分别指「10105 会话自救」与「模型目录指纹监控」），
> 交叉引用时必须写明是哪一份。下文标题保留裸编号以便检索，**凡跨文档引用
> 一律带 `G-` / `M-` 前缀**。

成长任务与协议层的逐项对照，另外放在文末的**附录 A**、**附录 B**；主体清单只保留
优先级 P0/P1/P2，不重复展开附录里的行级细节。

## 基线

| 项 | 值 |
|---|---|
| 本地已核对到的参考提交 | `49fad282`（记录在 `docs/reference/workbuddy-panel-ref.txt`） |
| 本次分析的参考 HEAD | `7a48d72e`（2026-11-13） |
| 基线之后的非 merge 提交 | 76 个（2026-11-07 → 2026-11-13） |
| 其中应跳过 | 面板 / testdata / 依赖 / chore / proxypool 类，逐条见文末「提交索引」 |

`49fad282` 那次同步的成果是 1.1.0 的四项能力：`X-Request-Id`、Prometheus
`/api/metrics`、隐藏模型、通用 Webhook。基线之后的新提交，以及基线之前一直
没移植的较大能力，都列在下面。

> **基线已推进**：上一版按 `29e4701f`（2026-11-07）梳理，只有 10 个非 merge 提交；
> 本次按 `7a48d72e`（2026-11-13）重扫，非 merge 提交 76 个。新增条目集中在
> P0-2～P0-5、P1-5～P1-10、P2-10～P2-18，上一版的 P0-1 / P1-1～P1-4 / P2-1～P2-9
> 编号与内容保持不变，便于和旧记录对照。`29e4701f` 那批的三个 AutoBot chore
> （`0afd8ae4`、`e466d543`、`29e4701f`）仍在提交索引里，处置不变。

> **2026-11 第一批已落地**（六项，见
> [upstream-sync-baseline-gaps.md](upstream-sync-baseline-gaps.md) 的「同步状态」表）：
> `safefile`、Go 侧入站体上限、入站读取超时 / 关停窗口、CST 日界、
> `keepalive_refresh_window`、Go 侧 hidden 过滤。本文受影响的只有两处——
> P0-1 里的「入站请求体上限」那一半已完成（连坐保护仍未做），M-P2-6 的慢上传
> 可见性已完成（在途名额释放回归仍未做）。

> **2026-11 低风险批**（本文「一页摘要」前 9 项，逐项见各条目末尾的「落地状态」）：
> **九项全部落地**——M-P0-3、M-P2-14（Go 侧）、M-P2-15、M-P1-11、M-P1-6、
> M-P1-8、M-P1-14、M-P1-12、M-P1-15、M-P0-2。这批不改流量分布，与下一批
> （`reserve_credits` → `model_fallback` → 6020/6021 → `account_priority` /
> `account_share` → `balance_window`，需灰度）不是同一批。

> **2026-11 成长任务批**（附录 A 的 A-1～A-8 + 附录 B 的 B-8/B-9）：
> **八项全部落地**，逐项说明见 **A.1.1**。这一批只动签到后的成长奖励链与两个
> 只读状态端点，不改流量分布、不碰 transport；A-9/A-14 的 Go 内嵌持久作业
> 与 A-15～A-18 的调度健壮性仍未做（见 A.5）。

> **2026-11 登录与协议批**（参考仓 `7a48d72e` 之后的 8 个非 merge 提交）：
> 取 2 项、跳 4 项、暂缓 1 项，逐项说明见 **C.1**。已落地的是登录授权链接补真机参数
> （`320f5d4d` + `0e863d83`）与 Anthropic 结构化输出映射（`fa4d62ce`）；
> 6020/6021 网关内等一轮（`b957e32b`）因依赖本地没有的 headkeepalive 而暂缓。
> 这一批同样不改流量分布、不引入依赖。

> **2026-11 一档第一批**（M-P1-10 / M-P1-13 / B-4 / B-16）：**四项全部落地**，
> 每项一个提交并登记来源——M-P1-10 → `b8431873`、M-P1-13 → `c0d616aa`、
> B-4 → `e612cd5b`、B-16 → `3353cd8f`。四项都不改流量分布、不引入依赖、
> 不动 transport；逐项取舍见各条目末尾的「落地状态」。B-16 只落了 prep/do
> 分段耗时，「请求档位 / 实际生效档位」两列随 B-15 一起做。

> **剩余待办**（2026-11-18，参考仓 `34120825`）：附录 A–E 的判定都已完成，两份清单里
> **还没做**的项已合并到 [upstream-sync.md](upstream-sync.md) 的「剩余待办总览」，按
> 「下一批 / 需灰度 / 中风险 / 要排期」分档。本文各条目仍是判据、落点与取舍的详细出处，
> 总览只做索引。

## 先看两套运行时的差异

本项目是 **Python 面板 + Go 上游网关** 双运行时；参考仓是**单二进制 Go 程序，
面板内嵌在其中**。因此同一项能力在两边可能落在完全不同的位置：

- 本地面板侧：`server/routers/*.py`、`server/services/*.py`、`web/app/**`；
- 本地网关侧：`upstream/internal/**`、`upstream/cmd/**`；
- 两边同名文件 110 个，但实现已经分叉（参考仓 489 个文件，本地 `upstream/`
  274 个），**补丁不能盲目整段 `git am`**。移植时按能力在本地对应文件重写，
  保留本项目已有的注释、错误语义与测试风格。

`upstream-sync.md` 的原则在这里同样适用：只取协议无关、与本地运行时兼容的部分；
依赖参考仓特有运行时（内嵌面板、uTLS、SSE 续写状态机、媒体管线）的改动，
先评估再决定是否重写，不要为了「同步完整」把两套运行时耦在一起。

## 已覆盖，不必再同步

| 能力 | 本地落点 |
|---|---|
| 每次请求的可追踪 ID（`X-Request-Id`） | `server/services/requestctx.py` + 日志页 |
| Prometheus 指标 `/api/metrics`、`/metrics` | `server/routers/metrics.py`、`server/services/metrics.py` |
| 全局隐藏模型（裸名 / `cn:` / `global:`） | 面板 `server/services/modelpolicy.py`；**Go 侧已同步**（G-P1-16，含列表过滤与点名 404） |
| 通用 Webhook（HMAC 签名、多通道互不影响） | `server/services/watchdog.py` |
| 入站请求体上限 | Python 入口 `WB_GATEWAY_MAX_BODY_MB`（默认 32 MB，流式读、超限 413）；**Go 侧已同步**（G-P0-2，`server.max_payload_bytes` 默认 64 MiB） |
| 签名请求数 / Token / 积分 / 首字延迟等请求日志 | `server/routers/logs.py`、`web/app/(main)/logs` |
| 账号备注、积分倒计时、临时停用、分组 | 面板账号页与 `server/routers/accounts.py` |
| PostgreSQL 备份、一键更新 | 面板设置页与 `server/services/pgsync.py`、`autoupdate.py` |
| 11140 的识别（中文限制文案） | `upstream/internal/upstream/client.go` 的 `IsUpstreamRestriction` |
| 11102 模型误标复查 / 6004 恢复 | `server/services/modelrecovery.py` |
| 等价模型降级 | `server/services` 与各协议路由既有分支 |

> **两处已补齐**：请求体上限与全局隐藏模型这两项，原先只有 Python 侧，
> Go 上游的 `chatCompletions` 是 `io.ReadAll(r.Body)` 无上限、`/v1/models`
> 直连透传不过滤。2026-11 的第一批同步已按 G-P0-2 / G-P1-16 补上 Go 侧，
> 两处都**不再是部分覆盖**。
>
> 另一处需要更正的前提：初版这里写过「只要上游端口不直接暴露公网，现状可接受」。
> 这个前提**不成立**——`upstream/docker-compose.yml` 里是 `ports: - "7863:7863"`，
> Go 端口是**发布到宿主机**的。判断任何「只影响直连上游」的项，都按「已经直连」
> 评估，不要再用这条假设降级优先级。

> 这张表只覆盖「**Python 面板侧已有**」的能力，**不代表 Go 上游侧也已有**。
> 上表里原本至少有 5 行属于部分覆盖或口径不同（请求体上限、等价模型降级、
> Prometheus 指标、隐藏模型、11140 识别），其中请求体上限与隐藏模型已在第一批
> 同步里补齐 Go 侧（G-P0-2、G-P1-16），**剩下三项仍未覆盖**。另有若干基线之前
> 就缺的能力根本没进这张表。逐项更正与完整缺口见
> [upstream-sync-baseline-gaps.md](upstream-sync-baseline-gaps.md) 的
> 「对另一份清单「已覆盖」表的更正」一节；那份文档按「基线之前从未移植的能力」
> 组织，与本文互补。

---

## P0：建议优先移植

### P0-1　11140 风控连坐保护（命中即停手 + 全池暂停）

**能力**

上游把「账号存在异常行为，已被限制使用」（403 / code 11140）判在**设备与出口**
上，不是判在单个账号上。当前本地网关命中 11140 后只 `Pool.Disable` 这一个号，
然后 `fail()` + `rotateBackoff()` 继续换下一个号处理**同一个请求**；一个请求
最多轮转 `MaxRotate`（默认 3）个号，反复请求就能把整池号依次送进风控。

参考仓补了两道闸：

1. **命中即停手**：11140 不再换号，直接把拒绝返回客户端；
2. **全池暂停**：同一 15 分钟窗口内有 ≥2 个**不同账号**被限制，判定为连坐扫荡，
   暂停派发 `restriction_hold_seconds`（默认 1800s）；期间请求快速失败
   `503` + `Retry-After`，不再拿账号去试。

**来源**

- `b494426a` `feat(server): 吸收 hub 的两处加固——入站请求体上限、11140 风控连坐保护`
- 参考文件：`internal/server/restrict.go`、`internal/upstream/restrict.go`、
  `internal/server/handler.go`、`internal/upstream/client.go`、
  `cmd/server/config.go`（`upstream.restriction_hold_seconds`）

**本地现状**

- 已有识别：`upstream/internal/upstream/client.go` 的 `IsUpstreamRestriction`
  与 `upstream/internal/server/restriction_cooldown_test.go`；
- `handler.go:1392` 命中后 `Pool.Disable(uid, …)` 再 `return` 出该分支，但外层
  轮转循环继续（`handler.go:1072` 之后仍走 `rotateBackoff`）；
- 没有 `restrict.go`、没有全池暂停、没有 `account_restricted_hold` 错误码。

> 同一个提交 `b494426a` 里的**另一半**（入站请求体上限）已在第一批同步中完成
> （G-P0-2）。本项是剩下的一半，仍需独立做——两者没有代码依赖，只是同源提交。

**建议动作（只改 Go 上游）**

1. 新增 `upstream/internal/server/restrict.go`：`restrictionGate` 状态机，
   `note(uid, hold)` / `remaining()` / `reset()`，窗口 15 分钟、阈值 2 个不同账号；
2. `applyErrorPolicy` 在 `IsUpstreamRestriction` 分支返回「停止轮转」信号，
   主循环据此 `break`，并把客户端响应固定为风控语义；
3. 请求入口（chat 主链路，其它端点不必挂）先查 `remaining()`，命中则回
   `503`、`Retry-After: <秒>`、错误码 `account_restricted_hold`；
4. 配置加 `upstream.restriction_hold_seconds`，默认 1800；`0` 表示只保留
   「命中即停手」，关闭全池暂停；
5. 把 `restriction_test.go` / `restrict_test.go` 的用例按本地风格重写。

**成本与风险**

- 成本：中低。状态在进程内、重启清零，无需 DB；
- 风险：阈值与窗口不能太激进。单号偶发 11140 仍应归账号自己的禁用，只有
  「窗口内多个不同账号」才暂停全池，否则一次误判会误伤整池；
- 作用域只挂 chat：11140 只从 chat 返回，其他端点流量与风险都小得多。

### P0-2　签到「请稍后重试」的分钟级自动补签

**能力**

上游对签到偶发返回 `http 500 {"code":10001,"msg":"签到失败，请稍后重试"}`。
参考仓实测：同一批 25 个号里 2 个这样失败，20 分钟后手动重签立刻成功、各 +100
积分——是上游瞬时状态，不是账号问题。

本地对这类瞬时失败只有**秒级**原地重试，窗口一过就等 12 小时后的下一个签到时点，
当天积分直接丢掉；漏一天就是断连登，而面板只显示一行「签到失败」，看不出还会再试。

**来源**

- `1adfa520` `fix(scheduler): 签到遇到「请稍后重试」不再直接放弃，10/40 分钟后自动补签`
- 参考文件：`internal/scheduler/checkin_retry.go`、`scheduler.go`、
  `internal/pool/cooldown.go`、`internal/upstream/report.go`

**本地现状**

- `upstream/internal/scheduler/scheduler.go:460` 的 `checkinRetryDelays` 是
  `5s / 15s / 60s` 三次原地重试，`dailyCheckinWithRetry` 跑完就返回；
- `checkinRetryable`（同文件 `:465`）只认 HTTP 5xx 与 `code 10001`，判据本身
  与参考仓一致，缺的是「主批结束后再排一轮」的机制；
- 没有 `checkin_retry.go`，也没有后台补签队列。

**建议动作（只改 Go 上游）**

1. 新增 `internal/scheduler/checkin_retry.go`：主批结束后把「瞬时失败」的账号
   收进内存队列，在第 10、40 分钟各补签一次（两个延迟做成包级变量，测试可改小）；
2. 只排 `checkinRetryable` 为真的错误。业务拒绝（企业号「不支持该操作」、参数错）
   重试必然同样失败，排进去只会每天多打几轮无效请求；
3. 补签前先查本地 `checkin_done` 记账：用户可能已在手机上签过，上一轮补签也可能
   已经成功；
4. 后台 goroutine + ctx 取消即退。**不能阻塞 `runCheckin` 返回**——摊开启用时要
   等它返回才清状态，阻塞会让下一个时点整批被跳过；
5. 把单账号签到抽成 `checkinOne`，让主批与补签共用同一份判据（活动状态查询、
   已签记账、幂等拒绝三处语义原样搬过去）。

**成本与风险**

- 成本：低。纯调度层，不碰协议、不加依赖；
- 风险：补签是写操作，必须受「每账号每日最多补两次」约束；进程重启会丢队列，
  属于可接受的降级（次日排程仍在）；
- 与 P1-12（签到回执四态）有交集：补签成功/失败也要写进同一份回执，否则面板
  仍看不出「补签已重试过」。两项建议一起做。

**落地状态（2026-11 低风险批）**：✅ **已同步**。新增
`upstream/internal/scheduler/checkin_retry.go`：

- `checkinLateRetryDelays = []time.Duration{10m, 40m}`（包级变量，测试可改小）；
  与本地已有的 `checkinRetryDelays`（5s/15s/60s **原地**退避）语义不同，故另起名
  `checkinLateRetry*`——同名会让两套节奏混在一个变量里；
- 抽出 `checkinOne(a, uid) (CheckinStatus, error)`：成功 → `CheckinOK`；上游
  幂等拒绝 → `CheckinAlready` 且 err 为 nil；真失败 → `CheckinFail` + err。两种
  「今天确实已签」都落 `NoteCheckinDone`，主批与补签共用同一份判据；
  `dailyCheckinWithRetry` 改名 `checkinWithRetry` 并改为调它，语义不变；
- `checkinAll` 收集 `lateRetry`（只收 `checkinRetryable` 为真的错误），末尾
  `startCheckinLateRetry(ctx, lateRetry)` 起后台 goroutine，**不阻塞返回**；
- 每轮补签前先 `Pool.CheckinDoneToday(uid)` 跳过已签账号；再按主批同一条跳过
  规则排除 `Disabled` / `RiskPaused` / `global` / 无凭证；
- `lateRetryWait(round, prev)` 单独成函数：延迟是**从本批结束起算的绝对偏移**，
  第二轮只再等 40m−10m=30m。内联 `[round]-prev` 的算术差异藏在分钟级时间里，
  功能测试看不出来（漏掉 `-prev` 会让第二次补签被推到 50 分钟后）。

`pool` 侧补签到记账（参考仓已有、本地原先完全没有）：新增
`internal/pool/checkin.go` 的 `NoteCheckinDone` / `CheckinDoneToday`，日键走
`checkinDayKey` → `cst.Day`；`entry.lastCheckinDay` +
`stateAccount.LastCheckinDay`（`last_checkin_day`，空串省略）+ `persist.go`
落盘/恢复两处映射。**没有**照抄参考仓把记账塞进 `cooldown.go`——签到与冷却域
正交，混在冷却文件里会让人误以为改冷却会影响签到。

**有意不移植**（本地没有对应能力，照抄会引入空壳）：`GetCheckinActivityStatus`
（上游活动状态查询，本地无此接口，签到自身的幂等错误标记仍是兜底判据）、
`SupportsPersonalEndpoints`（本地用 `RefreshTokenValue() != ""` + `IsGlobal()`）、
`includeDisabledInTasks`（本地无此开关，直接按 `Disabled` 跳过）、
`upstream.IsTransientBilling`（本地等价物就是 `checkinRetryable`，判据一致）。

测试：`checkin_retry_test.go` 7 条（瞬时失败后补签成功 / 两轮后成功 /
两轮后放弃 / 业务拒绝不排 / 已签跳过 / 禁用与 global 跳过 / ctx 取消即退）+
`TestLateRetryWaitIsAbsoluteOffset` + `TestCheckinOneAlreadyIsIdempotent`；
`pool/checkin_test.go` 5 条（记账 / CST 日键 / 跨重启保留 / 空值不落盘 /
`checkinDayKey` 与宿主时区无关）。14 条变异全 RED。来源提交 `1adfa520`
（部分同步）。

**仍未做**：P1-12（签到回执四态）没做，所以补签成功/失败**不写进**
`CheckinOutcome` 回执——面板在补签那一轮看不到结果，只能从日志看。这是本项的
已知缺口，两项一起做才闭环。

### P0-3　单个 `data:` 行里塞了多个 JSON 时拆分

**能力**

上游偶发把两个 chunk 塞进同一个 `data:` 行：`data: {"id":"..."} {"id":"..."}`。
按 SSE 规范，一个事件的 data 值就是整行文本，客户端只能把它当一份 JSON 解析，
必然失败在「第二个对象」上（`Unexpected non-whitespace character after JSON`），
**整轮对话作废**，而报错在读侧，看不出是上游粘帧。

参考仓在 `writeFrame` 解析失败时先尝试切分：按字节扫描、跟踪字符串状态（含 `\`
转义）与 `{}`、`[]` 嵌套深度，深度从 0 回到 0 且下一段首尾相接就切一刀；每段
再单独 `json.Valid` 校验，**宁可少切也不产出半截对象**。切不动就保持原样透传。

**来源**

- `afb5f224` `fix(upstream): 一个 data 行里塞了多个 JSON 时拆分，不再让客户端解析失败`
- 参考文件：`internal/upstream/sse_frame_split.go`、`sse.go`

**本地现状**

- `upstream/internal/upstream/sse.go` 三处（`:167` 聚合、`:570` 流式 `writeFrame`、
  `:800` 另一条流式路径）都是直接 `json.Unmarshal` 整行，失败就原样透传；
- 没有 `sse_frame_split.go`，也没有「看起来该是 JSON 却解析失败」的 WARN——
  线上出现粘帧时完全查不到。

**建议动作（只改 Go 上游）**

1. 新增 `internal/upstream/sse_frame_split.go`：`splitConcatenatedJSON` +
   `looksLikeJSON`，单帧最多拆 64 份（防止几百 KB 的坏帧被切成上千次写）；
2. `writeFrame` 解析失败时先试拆分，切得动就逐个按常规路径递归写出（每段仍是
   独立事件、独立 `\n\n`），切不动保持原样透传；
3. 拆分命中打一条 WARN（含份数与首段截断预览）；以 `{` / `[` 开头却解析失败的帧
   也补一条 WARN——纯文本心跳不刷屏；
4. 聚合路径（`:167`）同样接入，否则非流式请求仍会整轮失败；
5. 测试：字符串内花括号、半截对象、括号不配平、纯文本反例，以及端到端
   「客户端每个事件恰好一个 data 行、每帧单个合法 JSON、`[DONE]` 恰好一个」。

**成本与风险**

- 成本：低。一个纯函数 + 三处接线，无新依赖；
- 风险：切分器必须严格——切错会把一个合法帧劈成两个半截，比不切更糟。所以每段
  都要单独 `json.Valid`，任何一段不合法就整体放弃拆分。

**落地状态（2026-11 低风险批）**：✅ **已同步**。新增
`upstream/internal/upstream/sse_frame_split.go`（`splitConcatenatedJSON` /
`looksLikeJSON` / `trimJSONValue` / `maxSplitParts=64`），`sse.go` 的流式
`writeFrame` 与聚合路径 `Aggregate` 两处接入（参考仓只改了流式一处，本地聚合路径
解析失败是静默 `continue`、内容整段丢失，所以一并接）。测试
`sse_frame_split_test.go` 7 组用例；三条变异（流式去拆分 / 聚合去拆分 / 切分器
去 `json.Valid`）全部 RED。来源提交 `afb5f224`。

### P0-4　新版桌面端 `$wbEncrypted` auth 文件（解密 + 回写保持加密）

**能力**

WorkBuddy 桌面端新版本把 auth 文件里的 `accessToken` / `refreshToken` /
`nickname` 等字段换成了**字段级信封**：

```json
{"$wbEncrypted":1,"envelope":"<base64(JSON{suite,keyId,nonce,authTag,ciphertext})>"}
```

参考仓补了两件事：

1. **读**：`key = sha256(utf8(atRestSecretKey))`，AES-256-GCM 解密；AAD 是按固定
   口径拼接的（`WB-AAD\0` + 版本/套件/`keyId` 的长度前缀 + framing），错一个字节
   就解不开；明文可能是纯文本 / JSON / Buffer 包装的 JSON，个别字段还双重 JSON；
   `keyId` 对不上直接报 `at_rest_key_mismatch`，**不猜、不拿乱码当 token 用**；
2. **写**：来源是加密文件的，`SaveAtomic` 必须**按读入时记录的字段清单**重新封成
   信封，否则刷新后的 token 会以明文覆盖掉桌面端的加密文件（桌面端读不了，加密
   也白做）。凭据两个字段漏封则拒绝落盘，不静默降级成明文。

第二条有个容易做错的细节：客户端自己只封 `accessToken` / `refreshToken` /
`nickname` / `phoneNumber`，`expiresAt` 保持明文。按固定清单封会把明文字段加密，
桌面端读不回来——所以必须按「解密时哪些字段是信封」逐个复原。

**来源**

- `c7cc2167` `feat(auth): 支持新版桌面端的 $wbEncrypted auth 文件（自动解密 + 回写保持加密）`
- `97d3f259` `fix(auth): 回写只封「读入时确实加密」的字段；同一 uid 多文件时最新凭证胜出`
- 参考文件：`internal/auth/wbencrypted.go`、`auth.go`

**本地现状**

- `upstream/internal/auth/auth.go` 的 `Parse` 按 `string` / `int64` 解字段，遇到
  信封直接 `storage_parse_error`；`SaveAtomic`（`:356`）只会写明文；
- 没有 `wbencrypted.go`，全仓搜 `wbEncrypted` 0 命中；
- Python 侧 `server/services/tencent.py:479` / `:533` 也是 `json.loads` 后直接读
  `account.uid`，信封形态同样读不出 uid——所以**面板导入也会失败**，不只是 Go。

**建议动作（Go 与 Python 都要改）**

1. Go：新增 `internal/auth/wbencrypted.go`，`Parse` 在字段解包失败时尝试解密；
   记录「哪些字段是信封」到 `Auth` 的私有字段，`SaveAtomic` 按这份清单复原；
2. Go：`keyId` 不匹配、AAD 校验失败、密文不完整一律返回明确错误码，不要回退成
   「当普通字符串用」；
3. Go：无 `$wbEncrypted` 字段的文件原样处理，不做二次序列化（零回归）；
4. Python：`find_auth_file_for_uid` / `write_auth_file` 也要认信封，否则面板导入
   仍然读不到 uid。**Python 侧只需要读 uid**，解密可以只做这一层，或直接复用
   Go 的解密结果；
5. 测试向量必须是**合成**的（同一套密钥 + AAD 口径加密，不是真凭据），并有一条
   对着参考实现逐字节校验 AAD、一条 `keyId` 不匹配必须报错、一条回写后文件里
   不得出现明文 token 且能再解析回来。

**成本与风险**

- 成本：中。密码学口径必须逐字节对齐，AAD 拼错就全解不开；
- 风险：**回写方向比读方向更危险**——一旦用固定清单封字段，会把桌面端要读的
  明文字段加密，用户升级客户端后账号就废了。所以「按读入清单复原」是硬要求，
  不是优化；
- 附带一条独立修复：同一 uid 出现在多个文件时（个人版与企业版 uid 相同、
  客户端还会写 `<name>.<ts>.<pid>.<uuid>.info` 轮转备份），参考仓改为**按 mtime
  升序载入**，最新凭证最后进池。本地 `LoadAuthFiles` 是 `sort.Strings(files)`
  （字典序），陈旧备份可能排在后面胜出。这一条可以单独先做，成本极低。

---

## P1：建议同步，收益明确、成本可控

### P1-1　覆盖已有凭据前先验证新凭据「还活着」

**能力**

导入账号时，如果池里已有同 uid 的账号，参考仓在 `SaveAtomic` 之前先用
`VerifySessionByRefresh` 做三态判定：

- `alive`（refresh 成功）→ 允许覆盖，落盘的是刚轮换出来的新 refresh token；
- `dead`（上游明确拒绝）→ 保留原凭据，拒绝覆盖；
- `inconclusive`（网络 5xx / 429 / 没判词）→ 同样保留原凭据。

起因是把一份旧导出重新导入时，文件里的 refresh token 早已被轮换；直接覆盖会把
本来能用的账号变成要重新登录，而 `.bak` 不会自动回退。

**来源**

- `e36ad073` `fix(panel): 覆盖已有凭据前先求证新凭据还活着`
- 参考文件：`internal/panel/import.go`、`internal/panel/import_verify_test.go`

**本地现状**

- 导入入口在 `server/routers/accounts.py`（`allow_overwrite=overwrite`，
  约 195–240 行），直接调 `tencent.write_auth_file(...)`；
- 覆盖路径没有「先验证新凭据」这一步；
- 已有可复用的 `tencent.refresh_token(auth)`（`server/services/tencent.py:535`），
  能返回新的 access / refresh / 过期时间，也可作为存活判定。

**建议动作（Python 面板侧）**

1. 在 `write_auth_file` 之前判断：目标 uid 是否已存在且本次是覆盖；
2. 是则对**待写入的新凭据**调用一次 `refresh_token`：
   - 成功：把返回的新 token 合并进待写入数据，再落盘；
   - 明确失败（12153 / 401 / 上游拒绝）：标记 rejected，保留原文件；
   - 网络错误 / 5xx / 429：保守保留原文件，并在返回结果里说明「未判定」；
3. 新账号（池里没有同 uid）不走额外请求，避免导入大批新号时放大上游调用；
4. 补单测：三态各一条，覆盖「覆盖成功」「明确失效拒绝」「无法判定保留」。

**成本与风险**

- 成本：低。复用现有 refresh 函数，改动集中在一个导入分支；
- 风险：refresh 会轮换 refresh token，必须保证「验证成功后写入的是新值」，
  否则会把账号的 RT 弄成已作废的旧值；
- 不要在导入大量新号时逐条验证（只对覆盖路径验证）。

### P1-2　盲盒消费（`buddy/quota` + `buddy/open`）

**能力**

任务奖励会发「能量」，但此前只解析、只展示，一个都花不掉。参考仓补了：

- `POST /activity/growth/buddy/quota` 现查可开次数；
- `POST /activity/growth/buddy/open` 连续开盲盒，单轮封顶 5 个；
- 挂在「猫猫旅行」巡检同一条腿上，**只有拥有猫的账号**才调用；
- 配额每次现查，避免「今天发的能量还没到账就判能量不足」的时序坑；
- 与派出 / 领奖互不影响。

**来源**

- `4fb7cb42` `feat(scheduler): 补上盲盒消费与 10105 活跃会话自救`
- 参考文件：`internal/upstream/travel.go`、`internal/scheduler/travel.go`

**落地（2026-11）**

已按「旅行巡检同腿」落地，逐项见 A.1.2。与本节原计划的差异：

- quota 是 **GET**（88lin / niyou 两份 MIT 实现一致），不是 POST；
- `open` 一次请求带 `count`，次数取 `min(affordable, max_open_count, 5)`；
- 只在 `idle` 开盒；`arrived` 先领奖且本轮不派出；开盒失败不阻断派出。

**本地现状（落地前）**

- `upstream/internal/upstream/travel.go` 只有 status / depart / claim / info /
  first / agreement，没有 `buddy/quota`、`buddy/open`；
- `upstream/internal/scheduler/travel.go` 没有盲盒消费；
- Python 的 `taskrun.py` 只调用 `scripts/task_runner.py`，该脚本也没有盲盒。

**建议动作（Go 上游侧）**

1. 在 `internal/upstream/travel.go` 增加 `BuddyQuota`、`BuddyOpen` 两个客户端方法
   （沿用现有 `chatBase` 与请求头口径）；
2. 在 `internal/scheduler/travel.go` 的旅行巡检里，对「有猫」的账号先查配额，
   再按 `affordable` 连续开，单轮上限 5；
3. 失败只记任务日志、不影响派出 / 领奖；每轮配额现查；
4. 补测试：无可开次数、单次成功、达到上限停止、quota 接口失败不阻断旅行。

**成本与风险**

- 成本：低。接口与现有 travel 同域，复用鉴权与请求封装；
- 风险：盲盒接口属于成长域写操作，频率必须低（跟随旅行巡检即可），
  不要做成独立高频任务。

### P1-3　截断自动续写（长输出场景）

**能力**

上游对单次响应有硬上限（例如 `deepseek-v4.1-flash` 约 32000 输出 token，
请求显式要 50000 也会被夹回）。Codex 这类客户端不带输出限额，写大文件 / 长分析
时会在 32000 处被截断，然后客户端重连、几乎从头生成。

参考仓在帧级把截断点接上：某段以 `finish_reason=length` 结束、且本段是纯文本 /
推理输出、客户端未显式带输出限额时，用同一账号同一模型补发
「已输出内容 + 续写指令」的请求，把后续帧接进同一条 SSE；终端帧吞掉、usage
跨段合并、客户端只看到一次连续输出。每请求最多 3 段。工具参数被截断不续。

**来源**

- `internal/server/continue.go`（基线之前就已有，尚未移植）
- 相关修复：`fa5d6148`、`f0ca4d3d`

**本地现状**

- Python `server/routers/responses.py` 对 `finish_reason=length` 只做提示 /
  不执行工具，没有自动续写；
- Go 上游 chat 路径也没有续写状态机；
- 本地已有 SSE 解析、usage 合并、工具配对等基础设施可复用。

**建议动作**

- 先评估目标客户端：如果主要用户是 Codex / 长文写作，收益明显；如果只是
  普通对话，优先级可降；
- 实现放在 Go 上游 chat 流式路径（与参考仓一致），不要在 Python 网关重复做，
  避免 usage 与终止帧在两处各算一次；
- 只续纯文本 / 推理段；工具参数截断只记日志；
- 必须有 `maxContinueSegments` 封顶与客户端显式 `max_tokens` 时尊重不续。

**成本与风险**

- 成本：中高。要处理帧级拼接、续写段静默保活、usage 合并、断连；
- 风险：续写会放大单请求的输出与积分消耗，必须封顶；续写措辞与上游行为
  需要真实环境验证，不能只靠单测。

### P1-4　`/v2/chat/busy` 模型忙闲预检

**能力**

官方客户端每次对话前会调 `POST /v2/chat/busy`，body 形如
`{"models":["deepseek-v4.1-flash", ...]}`，上游回每个模型的
`busy_level: idle | busy | unknown`，客户端据此给模型选择器打「繁忙」标记。

参考仓**本地按池状态算**，不打上游：模型在本域所有可用账号上都处于模型级冷却
→ `busy`；还有账号能服务 → `idle`；模型不在服务目录 / 请求为空 → `unknown`。
这样国区 / 国际版行为一致，也不额外消耗额度。

**来源**

- `internal/server/busy.go`（基线之前）
- 路由：`POST /v2/chat/busy`

**本地现状**

- 本地对外路由只有 `/v2/chat/completions`，没有 `/v2/chat/busy`；
- 本地 Go 有**模型级冷却台账**（`pool.CooldownSoftForModel` 写的
  `modelCooldowns`），但**没有**参考仓那种「按池状态算 busy」的聚合判定
  （`ModelBlocked` / `ModelBlockedForRealm`，`internal/pool/cooldown.go:456`）——
  要新写一层，不是直接调现成函数。

**建议动作（Go 上游侧）**

1. 在 `upstream/internal/server` 增加 `chatBusy` handler，复用本地模型冷却判定；
2. 注册 `POST /v2/chat/busy`（鉴权口径与 chat 一致）；
3. 未知模型回 `unknown`，不要回 `idle`；
4. 补测试：idle / busy / unknown 三态与空请求。

**成本与风险**

- 成本：低；
- 风险：几乎没有网络副作用；主要是 keep 住与官方一致的响应形状
  （`code/msg/data/requestId`）。如果本项目不打算兼容官方客户端，可降到 P2。

### P1-5　只发 `user_id` 的客户端也按内容派生键粘账号

**能力**

上游前缀缓存按账号隔离（`prompt_cache_key` 掺 uid），换号就是全量 miss。只发
`metadata.user_id` 的客户端被 `ExtractKey` 的 anti-monopoly 闸判成「无会话键」，
`StickyFallbackKey` 又会因为「带 user_id」主动返回空串，于是每轮都回落加权轮换。

参考仓实测（同一份 3.6k body 连发两次）：

| 客户端带什么 | 是否同号 | 第二轮缓存命中 |
|---|---|---|
| `conversation_id` | 是 | 3456/3634（95.1%） |
| 只有 `user_id` | **否**（两个不同号） | 0/3634 |
| 什么都不带 | 是 | 3456/3634（95.1%） |

改法：绑定键改成「`sessKey`，为空时用 `DeriveCacheKey`」——后者是
**system + 首条 user 的内容哈希**，天然是对话级而非用户级：同一用户的并行对话
首条 user 不同则键不同，照旧分散，anti-monopoly 想避免的「一个 user 全钉同一号」
不会发生。

**来源**

- `d165e6e1` `fix(session): 只发 user_id 的客户端也按内容派生键粘账号，前缀缓存不再全量 miss`
- 参考文件：`internal/server/handler.go`、`internal/server/sticky_derived_bind_test.go`

**本地现状**

- `upstream/internal/session/session.go:433` 的 `StickyFallbackKey` 在 body 带
  `user_id` 时**恒返回空串**（有意为之，注释在 `:425-429`）；
- 没有 `DeriveCacheKey`，全仓 0 命中；
- `upstream/internal/server/handler.go:683-685` 用的正是 `StickyFallbackKey`，
  所以「只发 user_id」的客户端确实每轮换号。

**建议动作（只改 Go 上游）**

1. 新增 `session.DeriveCacheKey(body)`：`system` 文本 + 首条 `user` 文本的
   sha256 前 16 字节，与 `StickyFallbackKey` 共用 `firstUserText` / 内容签名；
2. `handler.go` 的 `stickyKey` 取值链改为 `sessKey` → `DeriveCacheKey`，
   **去掉 `StickyFallbackKey` 的 `hasUserID` 抑制**（抑制的初衷是防 user 维度
   过粗，而内容哈希是对话级，不触发该问题）；
3. `StickyFallbackKey` 本身保留：它与 `DeriveCacheKey` 的差别只在是否看 `system`，
   两者可合并成一个函数 + 参数，但合并会改既有键的前缀，**存量绑定会全量失效
   一次**——宁可先并存；
4. 测试：`user_id`-only 请求两轮同号、并行对话不同号、无 `messages` 不伪造键。

**成本与风险**

- 成本：低。一个哈希函数 + 一行取值链；
- 风险：**这是一次流量分布变更**。改完第一批请求会重新洗一遍绑定，前缀缓存
  短期 miss 上升，之后才降。参考仓实测的代价是「每条 8k 前缀从 0.02 credit
  变 0.34」（约 17×）——那是**未命中时**的单价，命中后回到 0.02。要灰度的话
  先只对「body 里既无 conversation_id 也无 prompt_cache_key」的请求生效。

### P1-6　请求级错误不再解绑会话粘性

**能力**

`fail()` 把「释放租约」和「解绑会话」绑在一起，而请求级错误（内容拦截 11151 /
11-128、prompt 超长 11115、图片无效、工具与结果不匹配）**与账号无关**：同一个
body 换任何号都会撞。

解绑之后客户端重试会被分配到另一个号，而缓存键是 `hash(uid+会话)`、上游前缀
缓存按账号隔离，等于十万到几十万 token 的前缀从头重算。上游 `content_blocked`
成片出现时更会连环换号，每一跳都是全量 miss——观感就是「一旦报错，缓存就永远
热不起来」，同时首字延迟从 3~4 秒涨到 10~20 秒。

改法：新增 `failKeepBinding()`，**只释放租约、不解绑**，用在四个请求级分支。
账号级故障（401/403/429 冷却、熔断、连败）仍走 `fail()` 解绑——那些确实该换号。

**来源**

- `2b210e92` `fix(server): 请求级错误不再解绑会话粘性（报错一次缓存就再也不生效）`
- 参考文件：`internal/server/handler.go`、`internal/server/sticky_request_error_test.go`

**本地现状**

- `handler.go` 的 `fail` 定义在 `:747` 附近，语义是
  `releaseHeld()` + `if stickyUID != "" && uid == stickyUID { unbindSticky() }`；
- `fail(acct.UID)` 共 10 处调用（`:931`、`:969`、`:1000`、`:1026`、`:1046`、
  `:1056`、`:1072`、`:1085`、`:1099`、`:1120`），其中请求级分支与账号级分支
  **混在同一套收尾**里，没有区分；
- `ErrUpstreamBusy`（6020/6021）早就是这个语义，但请求级那几类没有跟上。

**建议动作（只改 Go 上游）**

1. 加 `failKeepBinding(uid)`：只 `releaseHeld()`，不动 `Session.Unbind`；
2. 把下列分支从 `fail()` 换成 `failKeepBinding()`：`ErrContentBlocked`、
   `ErrPromptTooLong`、`ErrImageInvalid`、`ErrToolCallMismatch`、
   `ErrEmptyMessage`、`ErrBadParams`（请求体本身畸形的那些）；
3. 账号级分支保持 `fail()`：`ErrSessionDead`、`ErrAuthRejected`、`ErrHardCredit`、
   `ErrSoftRate`、`ErrServer`、`ErrWafBlock`、`ErrAccountFault`；
4. 测试：用假 Store 直接断言绑定表**没被清空**。只看内存 `Resolve` 会因账号
   仍被租用而测不出差异——参考仓第一版就这么漏掉了变异。

**成本与风险**

- 成本：低。一个函数 + 若干调用点替换；
- 风险：请求级错误后不解绑，意味着客户端重试**会回到同一个号**。如果那个号
   恰好也在冷却，就会撞一次冷却再换——多一次往返，但换来的前缀缓存命中远大于
  这一跳成本。真正的账号级故障不受影响（仍解绑）。

**落地状态（2026-11 低风险批）**：✅ **已同步**。新增 `failKeepBinding()`（只
`releaseHeld()`），6 个请求级分支改用它：`ErrContentBlocked`、`ErrPromptTooLong`、
`ErrImageInvalid`、`ErrEmptyMessage`、`ErrToolCallMismatch`、`ErrClient`+11133。
**渠道校验分支（`IsChannelCheck`）仍走 `fail()` 解绑**——它按账号灰度启用、分支
直接返回不轮转，解绑才能换到未灰度号（与参考仓一致，参考仓也只改了 4 处）。新增
`sticky_request_error_test.go`（6 个子用例 + 账号级 429 反例 + 渠道校验反例）；
六处改回 `fail()` 全 RED。来源提交 `2b210e92`。

### P1-7　等上游首帧期间补 SSE 注释帧

**能力**

`StreamHint` 是「首帧否决」设计：上游第一个有效帧到达前一个字节都不写，好处是
首帧就是错误时可以静默换号，代价是客户端从建连起**零字节干等**，等满整个 TTFB。

大上下文把这个空窗拉到秒级：参考仓线上 160–320k 档 TTFB 中位 2.6s / P90 4.8s，
320k+ 档 P90 6.1s；而「零内容 + 客户端断开」的中断全部落在 3.46~4.09s 这个带上。

修法：在 chat 流式路径的轮转循环之前包一层 `ResponseWriter`，等首帧期间按
`server.head_keepalive`（缺省 1500ms）写 SSE **注释帧**（`": "` 开头的 no-op 行）。
首帧一到心跳立刻停手，正常流一条注释都不多写。

三条不变量（都是踩过的坑）：

1. 注释帧与真实写**共用一把锁**，绝不插进写了一半的事件帧中间；
2. 注释帧会提交响应头，所以 4 个 `writeOpenAIError*` 要增加「已提交」分支——
   全号失败时降级成 `200` + error 帧 + `[DONE]`，不再往已提交的 SSE 流里塞 JSON；
3. 注释帧自己补齐 `Content-Type` / `Cache-Control` / `X-Accel-Buffering`，
   否则内容类型为空、反代会缓冲。

**来源**

- `8df99ac3` `fix(server): 等上游首帧期间补 SSE 注释帧，客户端不再干等 3~6 秒`
- 参考文件：`internal/server/headkeepalive.go`、`handler.go`、`cmd/server/config.go`

**本地现状**

- 本地 `handler.go` 的流式路径**没有**任何「已提交响应头」的判定
  （全仓 `WriteHeader` 只在 `writeJSON` 与 `sse.go:498` 出现），也没有注释帧；
- `upstream/internal/upstream/sse.go:498` 只在 `StreamHint` 内部设头，说明响应头
  是等首帧才开始写的——与本项要改的位置一致；
- 没有 `headkeepalive.go`，也没有 `server.head_keepalive` 配置。

**建议动作（只改 Go 上游）**

1. 新增 `internal/server/headkeepalive.go`：包装 `ResponseWriter`，按间隔写
   `": \n\n"`，`WriteHeader` / 首次真实 `Write` 后关闭；
2. 锁要与 `StreamHint` 的写路径共用（`sse.go` 现在没有锁，需要一并加，
   否则注释帧可能插进帧中间）；
3. 配置 `server.head_keepalive`，缺省 1500ms，`0` 关闭；
4. 补「响应头已提交」分支：错误响应在头已发出时降级成 SSE error 帧 + `[DONE]`；
5. 测试：快首帧零注释、慢首帧按间隔出注释、注释不插进帧中间、头已提交后错误
   走 SSE 分支。

**成本与风险**

- 成本：中低。主要是并发正确性，参考仓实测热路径开销可忽略（14k 帧/请求约
  多 0.4ms）；
- 风险：写坏锁会产出交错帧，比干等更糟。**必须**有「注释不插进半帧」的测试；
- 与本地的 4 个 `writeOpenAIError*` 有耦合：不做第 4 步就会在头已提交后写出
  非法 JSON 混流。

### P1-8　出站补位空 text 段 + 11151 归请求级 + reasoning 镜像

**能力**

三件都是「同 body 换任何账号都必然失败」的形态，按同一批实测搬进来：

1. **空 text 段（上游 400 / code 11151）**：上游对每个 text 段判长度，空串 / null /
   缺失三种直接被拒，`"   "` 放行；未识别 type 被忽略，非数组对象不嗅探。更麻烦的
   是「字符串 content 只要去空白后以 `[` 开头，上游就当 parts 数组解析」——工具
   结果里抓到的表单/按钮数组正是这个形状，于是数据被嗅探成一个空文本段。
   修法**只补值不删段**（填一个空格）：删段会改段落数量与下标，而该段本来没有
   内容可给模型看。补位放在 repack / cleanup 之后，因为那两步会把字符串 content
   挪到别的消息上；
2. **11151 归请求级**：补位漏网时按请求级错误 fail-fast 400 透传原文，不轮转、
   不罚号。若退回 `ErrClient`，客户端拿到的是 `503 no_healthy_account`——把必然
   失败的请求报成「账号不可用，稍后重试」；
3. **`reasoning_content` → `reasoning` 镜像**：Kimi / GLM / MiniMax / MiMo / Step /
   Space-Bunny 按 `reasoning` 读历史，客户端只发 `reasoning_content` 时上游看到的
   是「assistant 没思考」。只镜像**已有的非空值**，绝不新建字段或填占位——
   与 `thinking.go` 里 DeepSeek 那份刻意分开（那份是补齐，连空历史都补占位，
   因为上游校验 `len>0`）。

**来源**

- `f987bacc` `fix(upstream): 出站补位空 text 段 + 11151 归请求级；Kimi/GLM 补 reasoning 镜像`
- 参考文件：`internal/upstream/empty_text_part.go`、`reasoning_mirror.go`、
  `payload.go`、`client.go`、`handler.go`

**本地现状**

- `payload.go:260` 有 `msg["content"].([]any)` 的遍历，但**没有**空 text 段补位，
  全仓搜「空 text」0 命中；
- 11151 已经有 `ErrEmptyMessage` 与 fail-fast 分支（`handler.go:1070` 一带），
  这一半**已完成**，不需要重做；
- `reasoning_content` 的镜像：`sse.go:243` 与 `thinking.go` 有 DeepSeek 方向的
  处理，但没有「Kimi/GLM 家族读 `reasoning`」这条镜像。

**建议动作（只改 Go 上游）**

1. 新增 `internal/upstream/empty_text_part.go`：`fillEmptyTextParts(body)`，
   在 repack / cleanup **之后**调用；只处理 `content` 是数组的 assistant /
   user 消息，`type` 为 `text` 且 `text` 为空串 / null / 缺失时填 `" "`；
2. 顺带处理「字符串 content 以 `[` 开头被上游嗅探成数组」：这类字符串不要动
   （它是工具结果原文），只保证嗅探出来的空段被补位；
3. 新增 `internal/upstream/reasoning_mirror.go`：对 Kimi / GLM / MiniMax / MiMo /
   Step / Space-Bunny 家族的 assistant 历史消息，`reasoning` 缺失或为空且
   `reasoning_content` 非空时镜像过去；**不新建字段**；
4. 测试：形态矩阵（空串 / null / 缺失 / 纯空白 / 未识别 type / 非数组）、
   镜像六家族命中 + `gpt` / `qwen` 反例 + 已非空不覆盖 + 空值不造字段。

**成本与风险**

- 成本：低。两个纯函数 + 两处接线；
- 风险：补位值是 `" "` 而不是 `""`——写错成空串等于没修。镜像方向也要小心：
  只在 `reasoning` **缺失或为空**时写，已非空绝不覆盖（客户端可能有意带空）。

**落地状态（2026-11 低风险批）**：✅ **已同步**（部分；11151 归请求级本地此前
已有 `ErrEmptyMessage` + fail-fast 分支，没重做）。新增
`internal/upstream/empty_text_part.go`（`guardEmptyTextParts` / `sniffParts` /
`fillEmptyTextParts` / `partType` / `isEmptyText`）与 `reasoning_mirror.go`
（`readsUpstreamReasoning` / `mirrorUpstreamReasoning` /
`upstreamReasoningModelPrefixes`），都在 `payload.go` 的
`PrepareBodyOptWithEffortsAndDefault` 里接线，位置在 repack / cleanup 之后。

与参考仓的一处**有意偏离**：镜像放在 `sanitize` **之后**（参考仓在之前）。
sanitize 只净化 `reasoning_content`、不看 `reasoning`，先镜像会把未净化的原文
抄进 `reasoning`，等于绕过脱敏；后置则抄的是已净化值。

补位只补值不删段（`" "`），嗅探只在「去前导空白后以 `[` 开头 + 能解析成非空
对象数组」时生效。测试 `empty_text_part_test.go`：形态矩阵 7 组 + 嗅探 1 组 +
不嗅探 5 组 + 零改动 1 组 + 六家族命中 + realm 前缀 + 5 条反例 + 管线级 2 条；
10 条变异里 9 条 RED（「嗅探去掉首字符判据」是等价变异——`json.Unmarshal` 本身
就容忍前导空白，已在注释里写明，不算漏测）。来源提交 `f987bacc`。

### P1-9　上游漏进正文的 `<think:...>` 拆回 thinking 块

**能力**

上游的 vLLM reasoning parser 偶发把整段 CoT 当 `content` 下发：`usage` 里
`reasoning_tokens=0`，正文首尾带模型自己的控制 token `<think:6124c78e>…</think:6124c78e>`
（实测 31 条 assistant 消息里 4 条）。Anthropic 客户端只认
`content_block.type=thinking`，内联标签一律当正文显示——上游 parser 修不了，
网关不该把控制 token 当正文发出去。

参考仓新增 `upstream.ThinkTag`：**只在 content 以 `<think:` 开头时启用**
（正文中间提到这几个字不重写），流式跨片维护半个标签，正文 / 思考按原顺序
各归各类。

**来源**

- `771c887f` `fix(messages): 上游漏进正文的 <think:SUF> 拆回 thinking 块（issue #194）`
- 参考文件：`internal/upstream/thinktag.go`、`internal/server/messages.go`

**本地现状**

- 全仓搜 `think:` 只有 `TrimSuffix` 的无关命中，**没有** ThinkTag 拆分；
- 本地 Go 侧**没有** `/v1/messages`（Anthropic 兼容端点由 Python 侧
  `server/platforms/anthropic.py` 承担）；
- Python 侧 `anthropic.py:390-431` 已能处理结构化 `thinking` / `redacted_thinking`
  块，但不处理「正文里内联的 `<think:...>` 标签」。

**建议动作**

1. 判断落点：本项的触发场景是 **Anthropic 客户端**，而 Go 侧没有 messages 端点，
   所以真正该改的是 **Python `server/platforms/anthropic.py`**——在把
   `content` 转成 `content_block` 时，若文本以 `<think:` 开头则拆成
   `thinking` 块 + 正文块；
2. 若将来 Go 侧要接 `/v1/messages`，再把 `thinktag.go` 搬过去（流式跨片状态机
   是 Go 侧才需要的部分）；
3. 测试：完整标签、跨片半个标签、正文中间提到 `<think:` 不重写、多段拼接。

**成本与风险**

- 成本：低（Python 侧只需在现有块转换处加一层）；
- 风险：判定必须严格到「content **以** `<think:` 开头」。放宽成「包含」会把
  正常讨论 thinking 的正文切开。

### P1-10　输出预算下限（修「高档位思考吃光自己额度」）

**能力**

客户端指定高档位思考、又把 `max_tokens` 给得比这档思考还小时，上游把额度先花在
思考上，正文只剩一半就断在句子中间——用户看到的就是「用着用着中断」。

参考仓实测（`cn:deepseek-v4.1-flash`，同一「写 3000+ 字文档」提示词）：

| 请求 | total | think | 正文 | finish |
|---|---|---|---|---|
| `effort=high` + `max_tokens=2048` | 4096 | 2048 | 2048 | `length` |
| `effort=max` + `max_tokens=2048` | 4096 | 2048 | 2048 | `length` |
| `effort=high` + 不给额度 | 16720 | 2998 | 13722 | `stop` |
| `effort=max` + 不给额度 | 48816 | 37110 | 11706 | `stop` |

客户端不可能知道模型的思考要花多少，它只能拍一个数；这个组合错误只能由网关修。

改法：`max_tokens` 低于「该档思考起码要花的量」时抬到下限（low/minimal 4096、
medium 6144、high 8192、xhigh 12288、max 16384）。**抬的是上限不是目标长度**——
模型写完自然停，不会因为上限变大而多写一个字，也不额外计费。

不动的四种情形：没给显式额度（目录已补 131072）、探活级额度（<16）、关闭思考
（`thinking.type=disabled`）、档位未知。目录 `maxOutputTokens` 更小时以目录封顶。

**来源**

- `2b9b7736` `feat(upstream): 输出预算下限，修掉「高档位思考把自己那份额度吃光」的截断`
- 相关：`34a3ae67`（抬过额度的请求在 `length` 处自动续接）、`e54c6e07`（续写段
  继承输出预算下限）、`29db8786`（续写闸门从「最多 3 段」改成「累计输出上限」）、
  `6e7fe628`（客户端额度 ≥ 32k 时按长文续接）
- 参考文件：`internal/upstream/output_budget.go`、`payload.go`

**本地现状**

- `payload.go` 对 `max_tokens` / `max_completion_tokens` 的处理是「显式给了就优先、
  只删不补」（`:46-123`），**没有下限**；
- 全仓搜 `budget_floor` / `outputFloor` 0 命中；
- 续写（M-P1-3）本地也还没有，所以「续写段继承下限」那部分可以等续写做完再补。

**建议动作（只改 Go 上游）**

1. 新增 `internal/upstream/output_budget.go`：`ensureMinOutputBudget(body, catalogMax)`，
   在 `PrepareBody*` 之后调用；
2. 档位映射表与 `effort_catalog.go` 共用，不要另写一份；
3. 目录 `maxOutputTokens` 更小时以目录封顶（否则会把上限抬到超过模型能力）；
4. 日志记一行「抬额」便于归因，但不要每请求都 WARN（改成 DEBUG 级或采样）；
5. 测试：抬额、四种不猜情形、目录封顶、端到端「抬额度但不改档位」、
   「客户端给了大额度时不动」。

**成本与风险**

- 成本：低。纯请求体重写，无新依赖；
- 风险：抬上限会让**最坏情况**的账单变大（模型真的写满）。参考仓实测
  `effort=max` 不给额度时正文 11706、think 37110，说明模型不会写满上限；
  但仍建议只在「客户端显式给了额度且额度 < 下限」时抬，不要给所有请求抬。

**落地状态（2026-11-18，`b8431873`）**

新增 `internal/upstream/output_budget.go`：档位下限表（low/minimal 4096、
medium 6144、high 8192、xhigh 12288、max 16384），`applyMinOutputBudget` 挂在
`PrepareBodyOptWithEffortsAndDefault` 的 `normalizeReasoningEffort` **之后**——
按实际生效档位算；档位被目录降级时不会按客户端最初要的那一档抬额。目录
`maxOutputTokens` 更小时以目录封顶；没给额度、探活级（<16）、显式
`thinking.type=disabled`、档位未知、额度已不低于下限五种情形一律不动。
第 4 条「抬额日志」没有做：每请求一行会把流水刷满，运维侧用 B-16 的 prep/do
与 tok 数已经能归因。续写段继承下限仍等 M-P1-3。

### P1-11　上游断流补截断终态

**能力**

上游既没给 `finish_reason`、也没发 `data: [DONE]` 就 EOF（连接说到一半断了）时，
`StreamHint` 只补一个 `[DONE]` 就当成功结束：chat 客户端看到「内容 + 正常结束」
但 `finish_reason` 为空，`/v1/responses` 适配器更直接回 `response.completed`。
Agent 侧的表现就是「说到一半停了、也不报错」，只能人工接着催。

改法：`StreamHint` 记录 `upstreamDone`，流结束时若
`!upstreamDone && !finishSeen && !toolFinishSent`（且写过有效帧）就补一帧
`finish_reason=length` 并落 WARN。chat 侧看到截断，responses 侧由既有映射转成
`incomplete` + `max_output_tokens`，messages 侧转 `stop_reason=max_tokens`——
三边共用这一处接缝。

**来源**

- `84a48d9e` `fix(upstream): 上游断流补截断终态，不再伪装成正常收尾`
- 参考文件：`internal/upstream/sse.go`

**本地现状**

- `sse.go:611` 已有截断判定
  `truncated := validFrames > 0 && !sawDone && !sawFinish`；
- 但**只**在 `[DONE]` 之前插了一帧 error
  （`code: "upstream_truncated"`），**没有补 `finish_reason=length`**——
  客户端如果只读 `finish_reason`（很多 SDK 都是）仍会当成正常结束；
- `Aggregate`（`:257`）在 `finishReason == "length" || !sawDone` 时会把
  `finish_reason` 改成 `length`，所以**非流式已经是正确语义，流式不是**。

**建议动作（只改 Go 上游）**

1. 在截断分支里，除了现有 error 帧，再补一帧带 `finish_reason=length` 的
   `choices[0]`（`delta` 为空）；
2. **只在一个终态都没发过时补**——补两帧会让后一个 wash 掉前一个；
3. 保留现有 error 帧（客户端优先识别 error 时仍能判失败），两者语义不冲突：
   error 帧给「这是故障」，`finish_reason` 帧给「内容被截断了」；
4. 与 `Aggregate` 的口径对齐，抽一个共用的 `truncationFinishReason` 常量；
5. 测试：断流必补且恰好一帧、正常收尾不得多补、变异把取值从 `length` 改成
   `stop` 时用例必须变红。

**成本与风险**

- 成本：低。流式收尾处加一帧；
- 风险：**多补一帧会污染正常流**。判据必须严格（`!sawDone && !sawFinish`），
  且要在 `flushTail()` 之后、`[DONE]` 之前。

**落地状态（2026-11 低风险批）**：✅ **已同步**。新增导出常量
`TruncationFinishReason = "length"`；`StreamHint` 的截断分支补
`finish_reason=length` 帧（在本地 error 帧之前、`[DONE]` 之前）；`Aggregate`
补 `sawFinish` 并在 `!sawDone && !sawFinish` 时改写 `finishReason`（本地此前
非流式已在 `finishReason == "length" || !sawDone` 时丢掉残缺 tool_calls，但
`finish_reason` 仍下发默认 `stop`）。新增 `sse_truncation_test.go` 6 条用例；
四条变异（流式不补帧 / 取值改 stop / 聚合去掉改写 / 判据放宽）全 RED。
来源提交 `84a48d9e`。

### P1-12　11134 供应商过载不罚号 / 不换号并保留会话粘性

**能力**

`11134`（`the model provider is temporarily unavailable, please retry later or
switch to another model`）是**模型供应商侧过载**，与账号健康无关（参考仓实测：
15 分钟内跨 6 个不同账号同时返回）。它落 `status>=500` → `ErrServer` 会走两条
错误的路：

- `applyErrorPolicy` 的 `ErrServer` 分支 `NoteError` → 熔断（threshold 3 →
  30m 冷却），高峰期把整片健康号打进冷却；
- 请求内换号重试撞的是同一个 provider，白耗在途名额；而换号会打断会话粘性，
  上游 prompt cache 按账号隔离，同号 97–99% vs 换号 0–12%。

三处改动：`Classify` 认结构化 `code:11134` → `ErrUpstreamBusy`（与 6020/6021
同族）；`parseQueueRetryAfter` 增加 `retry_policy.retry_after`；`ErrUpstreamBusy`
分支的 `fail(uid)` 改成 `releaseHeld()`（只释放在途租约，不解绑粘性）。末端仍是
`429` + `Retry-After`，上限 600s。

**来源**

- `48306862` `fix(upstream): 11134 供应商过载不再罚号/换号，并保留会话粘性（issue #188）`
- 参考文件：`internal/upstream/client.go`、`internal/server/handler.go`

**本地现状**

- 全仓搜 `11134` **0 命中**，`ErrUpstreamBusy` 也不存在；
- 已有 `ErrUpstreamQueue`（6020/6021 排队）与 `RetryAfter` 解析
  （`client.go:161`、`:454-460`），语义可复用；
- 11134 目前会落 `ErrServer`，即**确实在罚号**。

**建议动作（只改 Go 上游）**

1. `client.go` 的 `ErrKind` 增加 `ErrUpstreamBusy`（或直接复用 `ErrUpstreamQueue`
   并把名字改中性——本地已经有 `ErrUpstreamQueue`，加新枚举会让 `String()` 与
   面板文案都多一份）；
2. `Classify` 只认**结构化 `code:11134`**，不认「temporarily unavailable」文案——
   没有业务码的 5xx 仍是 `ErrServer`；
3. `parseQueueRetryAfter` 增加 `retry_policy.retry_after`（与 6020/6021 的
   `data.retry_after` 并列），头侧 `Retry-After` 仍优先；
4. 该分支的收尾改成只释放租约、不解绑（与 M-P1-6 同一套 `failKeepBinding`）；
5. 测试：端到端「只打粘性号一次、`429` + `Retry-After:8`、上游原文透传、
   绑定保留、账号零惩罚」。

**成本与风险**

- 成本：低。分类规则 + 一个分支；
- 风险：`retry_after` 的单位未能确认（参考仓按秒解释，日志 body 截断在 200 字符）。
  实现时按值域判断（>1000 视为毫秒）更稳；
- 与 M-P1-6 有依赖：`failKeepBinding` 先落地，这项才能直接复用。

**落地状态（2026-11 低风险批）**：✅ **已同步**（有意偏离见下）。不新增枚举，
把本地 `ErrUpstreamQueue` **全局改名 `ErrUpstreamBusy`**（`String()` 也从
`upstream_queue` 改为 `upstream_busy`），语义扩成「上游容量信号」三形态：6020
排队 / 6021 队列满 / 11134 供应商过载。`Classify` 只认结构化
`hasBusinessCode(body,"11134")`（无业务码的 5xx 仍是 `ErrServer`）；新增
`parseQueueRetryAfter`（认 `data.retry_after` 与 `retry_policy.retry_after`，超
`retryAfterSanity`=2h 封顶）；`IsUpstreamQueue` 补 6021（`queue.full` +
`hasBusinessCode("6021")`）；handler 新增 `ErrUpstreamBusy` 专用分支用
`failKeepBinding()`，且 `RetryAfter>0` 时 `break` 不轮转（无口径时保留轮转，撞
间歇空窗）；末端映射改 `429` + code `upstream_busy` + `Retry-After`（向上取整、
封顶 `maxRetryAfterSec`=600、无口径兜底 5s）。测试：
`queue_retry_after_test.go`（9 子用例 + 数字字段不误伤）、`upstream_busy_test.go`
（4 条端到端）；7 条变异全 RED。

有意偏离参考仓：`doJSON`（refresh/report/travel 共用）**不改** 429 口径
（`refreshRetryAfter` 有 300s 下限），只在 chat 流路径接 `parseQueueRetryAfter`。
`retry_after` 单位按秒解释（与参考仓一致），未加毫秒猜测。来源提交 `48306862`。

### P1-13　签到回执四态（`checked` / `already` / `pending` / `failed`）

**能力**

重复点签到，面板每次都弹「签到成功 (+100 积分)」，上游其实一个积分都没给。
参考仓在生产 1288 条签到记录里发现 250 条是幂等拒绝被当成新签到——根因是只按
code 分支判定、只看 `errors`，前端再拿一个布尔拼死字符串。

参考仓的本地实测（不是推断）：

```
首次  HTTP 200 {"credit":100,"streak_days":44,"is_streak_day":false}
重复  HTTP 400 {"code":10001,"msg":"今天已签到，请明天再来","requestId":"…"}
```

判定层本来就是对的（`IsAlreadyCheckin` 按文案匹配，不卡 code），病在**回执被丢掉**：
`DailyCheckin` 只有 `error`、没有回执，于是 handler 只能把 `already` 和 `checked`
归成同一个 `checkin_done=true`，前端又只认这个布尔——两种情况都显示绿色
「签到已完成」，上游那句「今天已签到」被吞掉。

参考仓新增 `CheckinReceipt` 四态，判定顺序 `pending → failed → already → checked`。
「失败」是硬词，必须压过 `already`；积分只取回执里真实带回的 `credit`，没带回时
`CreditKnown=false`，调用方不得显示数字（既不显示 0，也不硬编码 100）。

**来源**

- `8125831d` `fix(panel): 重复签到不再报「签到已完成」，按回执分四态出文案`
- 参考文件：`internal/upstream/checkin_receipt.go`、`client.go`、`report.go`

**本地现状**

- `upstream/internal/scheduler/scheduler.go:126-129` 已有 `CheckinStatus` 四态
  （`ok` / `already` / `fail` / `skipped`），但**没有「上游回执」这一层**：
  `DailyCheckin`（`client.go:2170`）只返回 `error`；
- 所以 `checkinAll` 只能靠 `IsAlreadyCheckin(err)` 二分（`:517`），
  `oc.Detail` 直接塞 `err.Error()`——面板看到的是
  `upstream client (http 400): {"code":10001,…}` 整段原文；
- Python 侧 `server/services/dailyplan.py:266-278` 已经有 `ok_n / already / failed`
  三计数，但同样拿不到「上游回执里的真实积分」；
- 有一个真错判：`签到失败，已签到天数不足 7 天` 同时含「已签到」，旧逻辑会把它
  当成幂等成功置 `checkin_done`，面板显示「今日已签」，其实是失败。

**建议动作**

1. Go：`DailyCheckin` 改为返回 `(receipt, error)`，或新增 `DailyCheckinReceipt`；
   四态判定放进 `upstream` 包，顺序 `pending → failed → already → checked`；
2. Go：`scheduler.CheckinStatus` 与上游四态**不要混用**——调度状态是「这一轮
   要不要再试」，回执是「上游到底给了什么」。两者可以映射，但不能合并；
3. Go：`oc.Credit` 只在 `CreditKnown=true` 时填，面板不得在未知时显示数字；
4. Python：`dailyplan.py` 的「成功 N 个」计数改成按回执四态分别计数——现在
   「HTTP 成功」也会把 `already` 算进成功（签到端点对失败也回 200）；
5. 测试：四态各一条 + 「失败文案含已签到」必须判 failed + `code=0` 但文案是
   「今天已签到」判 already。

**成本与风险**

- 成本：中低。要改 `DailyCheckin` 的签名，调用点集中在 scheduler；
- 风险：判定顺序不能错——`failed` 必须先于 `already`，否则「签到失败，已签到
  天数不足 7 天」会被误判成功。这是本项的核心，不是细节；
- 与 M-P0-2（分钟级补签）有交集：补签结果也要写进同一份回执。

**落地状态（2026-11-18，`c0d616aa`）**

- Go：新增 `internal/upstream/checkin_receipt.go`，四态判定顺序
  `pending → failed → already → checked`；already 复用 `isAlreadyCheckinMsg`
  （失败硬词已在内），不再另写一份判据。`scheduler.CheckinStatus` 保持原样，
  `checkinOne` 内部做映射：checked→OK（日志带回执积分）、already→Already
  （日志写「本次未发积分」）、pending→Fail（交回退避/补签）、failed→Fail。
- `DailyCheckin` 没有改成返回回执，而是**保留二元签名**（幂等拒绝仍是 error，
  `IsAlreadyCheckin` / `cmd/signin` 的 ALREADY 状态不受影响），需要四态的调用方
  走新的 `CheckinReceipt`。比参考仓的「改签名」少动 4 个调用点。
- 原始 body：`report.go` / `client.go` 拆出 `billingJSONRaw` /
  `billingMeterJSONRaw` / `doJSONRaw`——成功回执是平铺的、失败回执 ≥400 不解
  信封，只有原始 body 能取到 credit 与 msg。
- Python：`checkin_all` 逐条结果补 `already` / `pending` 标记（上游 10001 不再
  算进 `succeeded`），`dailyplan.py` 把「稍后重试」与真失败分开报数。
- 补的一条本地口径：`code=0` 但文案命中失败硬词时合成 `*Error`——Python 侧早已
  这样处理，Go 若继续静默记成功，两端会对同一回执给出相反结论。
- 未取：参考仓 `internal/panel` 的 app.js / panel.go 与 node 前端测试（本地面板
  是 Python + Next.js，等价口径落在 `checkin_all` / `dailyplan`）。

### P1-14　清洗上游注入的身份指令

**能力**

上游服务端会往模型可见上下文里拼一段 `model_identity` 注入块（不出站、不落盘，
所以 dump 里看不到），模型在 `reasoning_content` 里复述原文，客户端把这段思维链
带回历史，下一轮就原样进出站——「声明 → 进历史 → 再看到 → 再声明」，越滚越频繁。

网关侧能做且唯一有效的是**掐断回流**。参考仓补了两条规则：

1. 收紧到整句的
   `When asked about your <…> identity, identify yourself as <名字>.` → 中性表述。
   单独匹配 `identify yourself as` 会误伤合法指令（`Do not identify yourself as
   an AI.` 是正常要求），所以要求「identity, identify yourself as」连写才命中；
2. 去掉 `<model_identity>` 标签本身、保留内部文本——标签留着会让模型继续把它当
   「有个身份块」每轮重提。

两条规则**挂在通用门控**上，而不是 identity 门控：泄漏出现在 assistant 消息里，
而 identity 门控只对 `system` / `developer` 生效，挂错门控等于规则永远不执行。

**来源**

- `8f9fa3c5` `fix(upstream): 清洗上游注入的身份指令 + 去掉全球号「等签到恢复」的错误承诺`
- 参考文件：`internal/upstream/sanitize.go`、`hint.go`

**本地现状**

- `upstream/internal/upstream/sanitize.go` 有 `sanitizeText`（`:167`）与
  `hasFingerprint`（`:213`），清洗覆盖 `content` / `reasoning_content` / `reasoning`；
- 但**没有** `sanitizeInjectedIdentityRe` / `sanitizeModelIdentityTagRe`，
  全仓搜 `identify yourself` 与 `model_identity` 0 命中；
- 顺带一条：`ErrHardCredit` 的 `gateway_hint` 文案写「等签到恢复」，对国际版账号
  是永远不会兑现的承诺（国际版没有签到活动），应改 realm 中立表述。

**建议动作（只改 Go 上游）**

1. 在 `sanitize.go` 加两条规则，挂在 `sanitizeText` 的通用路径上（不是
   identity 门控）；
2. 清洗顺序不用改：`payload.go` 里 `mirrorUpstreamReasoning` 在 `sanitizeMessages`
   之前，而清洗覆盖三个字段，所以镜像出来的那份也一起被洗掉；
3. `hint.go` 里 `ErrHardCredit` 的文案改成 realm 中立（例如「今日额度已用尽，
   等待上游恢复」），不要承诺签到；
4. 测试：整句命中、夹在推理文本里的复述形态（含标签剥离、无关内容不动）、
   误伤防护（`Do not identify yourself as an AI.` 必须不动）。

**成本与风险**

- 成本：低。两条正则 + 一处文案；
- 风险：正则写宽会误伤正常 system prompt。参考仓的「连写」约束是关键，
  不要简化成单个短语。

**落地状态（2026-11 低风险批）**：✅ **已同步**。`sanitize.go` 加
`sanitizeInjectedIdentityRe`（`when asked about your … identity, identify yourself
as …` 整句，`{0,60}` 两段宽松上限 + `[^.\n]` 防跨句）+ `sanitizeModelIdentityTagRe`
（`</?model_identity\s*/?>`，含自闭合变体）；两条规则挂在 `sanitizeText` 的通用
路径上，并把 `identify yourself as` / `model_identity` 补进 `sanitizeFeatures`
预检（漏了预检等于规则永远不执行）。`hint.go` 的 `ErrHardCredit` 改成 realm 中立：
CN 号走次日签到、global 号需充值，不再承诺「等签到恢复」。

与上文建议的第 2 条**有意偏离**：`mirrorUpstreamReasoning` 现在排在
`sanitizeMessages` **之后**（见 M-P1-8 的落地状态），所以镜像出来的是**已净化**
值，不是原文。原方案「镜像在前、靠 sanitize 一并洗掉」依赖 sanitize 也清洗
`reasoning` 字段，而本地 `sanitizeMessages` 只洗 `content` / `reasoning_content` /
`tool_calls`——照原顺序会把未净化原文抄进 `reasoning`，等于绕过脱敏。

`TestSanitizeLiteralByteExact` 快照同步更新（features 9→11 项、正则 3→5 个）。
新增 `sanitize_identity_test.go` 6 条用例（整句命中 / 大写变体 / 4 条误伤反例 /
标签剥离 / 标签变体 / assistant reasoning 载体）；8 条变异全 RED。来源提交
`8f9fa3c5`。

### P1-15　`/v1/models` 透出 `promo_factor` / `promo_credits` / `promo_label`

**能力**

`credits` 是上游**牌价**倍率，`promo_*` 才是当前生效折扣（WorkBuddy 客户端显示的
就是生效价）。面板的 `/panel/api/models` 一直有这三个字段，但 OpenAI 兼容端点
没有——第三方客户端 / 启动器只读 `/v1/models`，于是限时免费的模型显示成收费，
或者显示旧牌价。

口径：`PromoFactor` 非 nil（上游给了可算的折扣系数）→ 写 `promo_factor` +
`promo_credits`；`PromoLabel` 非空 → 写 `promo_label`（「错峰使用」这类只有标签
没有系数的也透出）；都没有 → 一个都不写，不编造「原价」。

`promo_factor` 用**非 nil 判断**而不是 `!= 0`：`0` 恰恰是「限时免费」这个最该被
看到的取值，用零值判断会把它省略掉。

**来源**

- `b64773e8` `feat(server): /v1/models 透出 promo_factor / promo_credits / promo_label (#203)`
- 参考文件：`internal/server/handler.go`、`models_promo_test.go`、`billing_summary.go`

**本地现状**

- `handler.go` 的 `applyModelInfoFields`（`:399`）写 `credits` / `tags` /
  `vendor` / `is_default` 等字段，**没有** `promo_*`；
- `upstream.ModelInfo`（`client.go` 的 `type ModelInfo`）没有 `PromoFactor` /
  `PromoCredits` / `PromoLabel` 三个字段——解析层就没读；
- Python 侧 `/panel/api/models` 有这三个字段，但 Go 侧 `/v1/models` 没有。

**建议动作（只改 Go 上游）**

1. `ModelInfo` 增加三个字段，在 `FetchModels` / 动态目录解析处填充
   （`promoFactor` 用 `*float64`，才能区分「没有」与「0」）；
2. `applyModelInfoFields` 按上面的口径写三个键；
3. 测试：限时免费（`factor=0`）必须能被读出来、只有标签的优惠照常透出、
   无优惠时三个字段都不出现。

**成本与风险**

- 成本：低。解析 + 输出各一处；
- 风险：`promo_factor` 用零值判断会把「免费」吞掉——这是本项唯一容易做错的地方。

**落地状态（2026-11 低风险批）**：✅ **已同步**。新增
`upstream/internal/upstream/promo.go`（参考仓把 promo 塞在 `client.go`，本地拆成
独立文件）：

- `v3ModelPromotion` 用具名子结构 `v3PromoBadge` / `v3PromoDiscount` /
  `v3PromoWindow` / `v3PromoSchedule`，不照抄匿名嵌套——匿名结构体在测试里没法
  复用（构造一条带窗口的优惠要重复写三层类型字面量）；
- `promoActive` 的时段判定用本地 `internal/cst` 的 `cst.Loc`，不新建
  `promoZone`（`time.FixedZone`）。`cst` 已经承载「上游恒 UTC+8」这一事实，
  再开一个同义常量就是双表示；`TestPromoActiveCSTNotHostZone` 用 UTC 入参锁定
  「结论只取决于 CST，不取决于宿主时区」；
- 挂载点选在 `parseGlobalModelNames` 末尾（`applyPromotionsFromRaw`），而不是
  `fetchV3Models`。CN `FetchModels` 与 global 探测共用这条解析、响应同构，两处
  各写一遍必然漂移；
- `applyModelInfoFields` 按「`PromoFactor` 非 nil → 写 `promo_factor` +
  `promo_credits`；`PromoLabel` 非空 → 写 `promo_label`」输出，牌价 `credits`
  原样保留（启动器要拿它划掉显示）。

**有意不移植**：参考仓的 `PromoNote`（hover 文案，只有面板悬浮提示用得上）与
`applyModelTiers` / `ModelTier`（本地没有「官方标识文案」这个能力，属于
M-P2-10 的另一条线）。

测试：`promo_test.go` 8 条（时段矩阵 13 子用例、CST 非宿主时区、priority 取高、
`factor=0` 非 nil、badge-only、目录外不挂、坏 JSON/窄表不拖垮解析、目录解析挂载）
+ `models_promo_test.go` 4 条（三字段透出 / 只有标签 / 无优惠全省略 / 端到端）。
11 条变异全 RED。来源提交 `b64773e8`（部分同步）。

---

## P2：可选 / 需要先评估

### P2-1　媒体接口：生图 / 改图 / 视频 / 去水印

**来源**：`internal/server/images.go`、`videos.go`、`watermark.go`、
`media_fetch.go`；相关提交 `6df19e55`、`81b806c9`、`dab1b08c`、`49fad282`。

**能力**：`/v1/images/generations`、`/v1/images/edits`、`/v1/videos` 系列、
`/v1/images/strip-watermark`，以及 Responses 里托管的 `image_generation` 工具。

**本地现状**：Python 网关对未知 `/v1` 路径返回 JSON 404，不会透传；本地没有
媒体接口，也没有托管 `image_generation`。

**建议**：先确认上游是否真的支持媒体产物协议、积分闸与产物直链回读。参考仓的
实现依赖它自己的媒体管线与产物域校验，不能整段搬。若要做，优先只做
「`/v1/images/generations` + 积分闸 + 产物直链回读」，视频与去水印后置。

**成本/风险**：高。涉及 multipart、异步任务台账、产物域白名单、积分闸、
重启收养、直链回读，任何一处不严都会变成越权或重复计费。

### P2-2　MCP、Embeddings、`/v1/search`、`/v1/fetch`

**来源**：`internal/server/mcp.go`、`embeddings.go`、`search.go`、`fetch.go`；
`29d98794`（`/v1/search` 把上游卡片改写为等价检索链接，仅 DSH）。

**本地现状**：全部没有；未知 `/v1` 路径 404。

**建议**：

- Embeddings：如果上游没有对应能力，单独实现意义不大；
- `/v1/search` / `/v1/fetch`：属联网检索工具，依赖上游检索运行时；若将来新增
  search 端点，再移植 `29d98794` 的「卡片改写为等价检索链接」；
- MCP：参考仓是网关侧 MCP server，价值取决于是否要把工具统一暴露给下游，
  与当前「OpenAI 兼容反代」定位不同，暂不移植。

**成本/风险**：高，且与本地协议边界不一致。除非明确要做「一站式工具网关」，
否则不建议为同步而同步。

### P2-3　全局模型白名单 `models.allowed`

**来源**：`internal/server/allowed_models_test.go` 等（基线之前）。参考仓的白名单
由 `bd6f6cbb` 引入，与 hidden 取交集；`5ce1a2f4` 只是补全了 hidden 的生效面
（见 G-P1-16）。

**本地现状**：只有**全局隐藏名单**（`server/services/modelpolicy.py`，Go 侧已同步
见 G-P1-16）与**每把密钥的模型白名单**（`server/routers/keys.py` 的 `models`），
没有全局 allowed 白名单。

**建议**：先判断需求。隐藏名单表达「藏掉这一个」，全局白名单表达「只允许这些」；
两者混用会让排查变复杂。如果确有「整个实例只开放几个模型」的需求，再加一个
独立的全局 allowed，不要和 per-key 白名单耦合。Go 侧若要补，可复用 G-P1-16 的
`modelhidden.go` 匹配逻辑（同一套 realm 前缀规则），配置仍走 `config.json` +
面板镜像，不要再开第二套配置来源。

**成本/风险**：低到中；主要是语义与优先级要写清（allowed 与 hidden、
per-key models 三者如何叠加）。

### P2-4　池健康告警

**来源**：参考仓面板的池状态 / 告警能力（基线之前）。

**本地现状**：`server/services/watchdog.py` 主要监控页面改版与补偿领取，
并通过 Webhook / 邮件 / QQ 发告警；**没有把「健康账号数跌破阈值 / 全池不可服务」
作为独立告警项**。

**建议**：在现有 watchdog 里加一条池健康检查（例如 `healthy == 0` 或低于阈值
持续 N 分钟），复用现成 Webhook 通道。成本低，但要注意别和页面改版告警互相刷屏。

> 同一处还要加「上游模型目录指纹监控」（参考仓 `WatchCatalog`），见
> `upstream-sync-baseline-gaps.md` 的 **G-P2-8**；两者都建议共用同一套告警抑制
> 逻辑，且都**写进 Python watchdog**，不在 Go 里加 goroutine。

**成本/风险**：低。

### P2-5　余额趋势、错误汇总、模型锁池视图

**来源**：参考仓内嵌面板（`internal/panel/*`，如 `f6335ce8` 余额趋势筛选器）。

**本地现状**：

- 数据侧已有基础：`server/services/credits.py` 会在每次真实查询后记录余额增加
  流水（`record_balance`），`tasklog.py` 也有变动流水；
- Web 侧没有余额趋势图、错误汇总页、模型锁池 / 实时繁忙视图。

**建议**：这些是**产品功能**，不是可直接移植的上游补丁。参考仓的面板是内嵌
Go/JS，本项目是 Next.js，必须自研。若要做，先做「余额趋势（按账号 / 时间筛选）」
和「错误汇总（按模型 / 错误码 / 时间段）」，两者数据都已具备。

**成本/风险**：中；主要是前端与聚合查询，不涉及协议。

### P2-6　慢上传可见性 + 在途名额释放回归

**来源**：`c6f953a7`；参考文件 `internal/server/bodylimit.go` 与
`slotlease_test.go`。

**能力**：读请求体超过 3s 打一条 WARN（方法、路径、字节数、耗时、声明的
Content-Length），不记 body；以及一组回归测试，钉住成功 / 各类错误路径下
在途名额都会释放。

**本地现状**：

- **慢上传可见性已随 G-P0-2 同步**：`upstream/internal/server/bodylimit.go` 的
  `readBody` 在读体耗时超过 3 秒时打 WARN（方法、路径、字节数、耗时、声明的
  `Content-Length`），不记 body；
- Python 网关有在途 limiter（`server/platforms/limiter.py`），读体慢上传仍没有
  专门日志——若线上出现「请求没到 / 上传慢」难排查，可在 Python 侧补一条同口径
  的 WARN；
- Go 上游的在途名额由 pool 管理，释放路径已有 defer + 显式 fail 两处兜底。

**建议**：Go 侧那一半**已完成**（G-P0-2）。剩下的只有两件可选的收尾：
Python 侧慢读日志（按需），以及在途名额释放的回归测试（当前结构下泄漏风险
较低，可只补测试，不必搬实现）。

**成本/风险**：低。

### P2-7　出站 TLS 指纹与请求头顺序对齐

**来源**：参考仓 `internal/upstream/tlsfingerprint.go`、`headorder.go`、
`headorder_conn.go`、`headcase.go` 等（基线之前）。

**本地现状**：

- Python 管理端直连腾讯的请求头已与上游参照实现逐条对齐
  （`server/tests/test_outbound_alignment.py`）；
- Go 上游没有 TLS 指纹 / 头顺序控制。

**建议**：高成本、高风险。uTLS 指纹与连接级头顺序需要改 transport /
连接劫持，收益是「更像官方客户端」、降低风控概率，但一旦实现错误会直接
影响所有出站请求。建议只在确有封号证据、且前面几项都已做完时再评估。

**成本/风险**：高。

### P2-8　10105 活跃会话自救（依赖网页活跃腿）

**来源**：`4fb7cb42`；参考文件 `internal/upstream/webagent.go`、
`internal/scheduler/webactivity.go`。

**能力**：上游单账号同时活跃的网页会话上限 10 条（超了 429 / code 10105）。
进程被 kill 时可能留下未收尾的 `working` 会话，攒满后网页活跃腿永久静默失败。
参考仓撞 10105 时先列会话、停掉最旧的活跃会话、保留 8 条，再重试一次；
清理按 `expert-<slug>` 前缀**按账号**分组，避免跨任务累计永远清不掉。

**本地现状**：本地**没有网页活跃腿**（`web_activity` / `console/as` 在面板与
上游调度里都不存在）。因此 10105 自救目前没有触发场景。

**建议**：先决定是否要引入网页活跃任务。若引入，自救逻辑必须同步做；
若不引入，本项仅记录，不移植。

**成本/风险**：引入网页活跃本身是中高成本（ACP / 沙箱 / SSE / 会话收尾），
只移植 10105 清理没有意义。

### P2-9　Windows 常驻运行文档

**来源**：`df988aae`（README 增加开机自启 + 崩溃重启）。

**本地现状**：本项目已有 `docs/watchdog.md` 与 Windows 启动脚本，
覆盖范围不同。

**建议**：不直接搬 README 段落；如确有缺口，把「计划任务 / NSSM」的做法
补进 `docs/watchdog.md`，保持本项目文档结构。

### P2-10　免费号事前不派「免费调不通」的模型（`modelTiers accessMode`）

**来源**：`7a48d72e`；参考文件 `internal/pool/pick.go`、`pool.go`、
`upstream/billing_summary.go`、`client.go`。

**能力**：此前只在撞上 11158 之后做确定性负缓存，是事后补救；目录里的
`modelTiers` 本来就说明了哪些模型免费号根本调不通。判据只认
`accessMode=exclusive`——CN 那条「订阅优先」同样带 badge 文案但没有这个字段，
只是排队靠后，混成同一判据会误拒能用的模型。付费状态取自 billing summary 的
`IsPaidUser`（该字段一直在解析却被丢掉，现在顺手记在 `upstream`，零额外请求）。

三条安全默认：没观测过付费状态 → 放行；池里只剩已知免费的号 → 放行（宁可撞一次
11158，也不能说无号可用）；粘性绑定不拦，靠 11158 负缓存换号。

**本地现状**：全仓搜 `accessMode` / `modelTiers` / `11158` **0 命中**；
`ModelInfo` 不解析 `modelTiers`；billing summary 也没有 `IsPaidUser`
（本地只有 `ResourceSummary`，见 G-P1 的 global 余额一项）。

**建议**：**依赖两件事先做**——`ModelInfo` 解析 `modelTiers.accessMode`，
以及 billing summary 解析 `IsPaidUser`（后者与 M-B-7 的 global 余额三件套
同源）。两者都有之后，选号只需加一条 `exclusive` 过滤。没有付费状态时一律放行，
不要用「没数据 → 当作免费」的反向默认。

**成本/风险**：中。依赖两个解析层改动；判据写宽（把「订阅优先」也算进去）会
误拒能用模型，这是参考仓专门记录过的教训。

### P2-11　运营活动批量读进度 + 一键领奖（`campaign`）

**来源**：`0fadf989`、`1c007bb0`；参考文件 `internal/upstream/campaign.go`、
`internal/panel/campaign.go`、`docs/campaign-probe.md`。

**能力**：WorkBuddy × 星巴克活动（2026-11-12 ~ 11-16）每个号能拿 300 积分 +
1 张券，但要在小程序里逐号点三件事。参考仓先花了一整轮做**证伪**：六条路径
（mp 埋点、真实 chat、web agent 会话、小程序口径会话、origin 变体、真实
conversationId 埋点）都在服务端造出了「看起来像真对话」的证据，但
`ai_chat.progress` 全部保持 0——**任务判据依赖小程序客户端侧的埋点/设备指纹，
服务端无法伪造**。

所以只做了两件能做的：`GET /panel/api/campaign` 逐号读进度（3 并发），
`POST /panel/api/campaign/claim` 对 `ready` 的任务先 `viewed` 再 `claim`，
`dry_run` 缺省 `true`。

**本地现状**：Python 侧没有 campaign 模块（搜 `campaign` 只有无关的
「活动」字样的日志文案）；Go 侧也没有。

**建议**：**先判断活动是否还值得做**（2026-11-16 结束）。如果要做，只需要
「读进度 + 领奖」这两步，**不要**尝试自动完成任务——参考仓已经用六条证伪证明
服务端做不到。`activity_code` 要参数化（这期是 `campaign_starbucks_2026`，
模块名是 `campaign`，不是 `coffee_festival_`）。

**成本/风险**：中。接口本身不复杂，但活动有期限，做完可能已经结束；
`claim` 是写操作，`dry_run` 默认值必须保留。

### P2-12　运行日志落盘 + 导出、上游劣化滑窗告警、选号策略可配

**来源**：`18a67761`；参考文件 `internal/panel/logstore.go`、`logexport.go`、
`internal/server/upstreamhealth.go`、`internal/pool/strategy.go`。

**能力**（三件独立的事）：

1. **运行日志按天落盘**：三频道（chat/task/sys）统一按 CST 自然日写
   `panel-YYYY-MM-DD.jsonl`，单文件超上限轮转 `.2/.3`（不覆盖）；启动时从最近
   文件回填「最近 N 条」；保留 7 天 / 上限 50 MiB 可配；`GET /panel/api/logs/export`
   出 ZIP（先落临时文件再回传——zip 目录在尾部，边写边发会给出「看起来完整」的
   坏包；区间无数据回 404 而不是空 zip）；
2. **上游劣化滑窗告警**：网关只在请求失败时说话，上游慢到不可用时请求仍回 200、
   流水每行 success。参考仓实测 10 分钟 TTFB 中位 17.8s、最大 39.2s，6 条请求
   全部 success、零 WARN，客户端在自己 60s 超时里连撞后停摆。改法是在
   `chatStat.done()` 采样，5 分钟滑窗：TTFB ≥8s 占比 ≥30% 或 5xx ≥10% 且 ≥3 条时
   聚合打一条 WARN，10 分钟内不重复；`499` / `interrupted` 一律丢弃（那是调用方
   走了，混进来用户点个停止就能触发告警）；
3. **选号策略可配**：`weighted`（缺省）/ `round_robin` / `sequential`，
   `pool.selection_strategy`，热生效。边界：策略只在**已过全部可用性判定**的
   候选里决定「选哪个」——健康、冷却、在途上限、积分保底、成本分层、账号优先级
   全部先于它生效；切到 `sequential` 也烧不穿 `credit_floor`。游标按
   `(realm, 模型)` 分桶并带策略标签，在 `candsAll` 上选（不受 top5 截断）。

**本地现状**：

- 日志：Go 侧 `internal/server` 有 `chatStat` 但**没有按天落盘**；Python 侧有
  `server/services/tasklog.py` / `accountlog.py` 各自落盘，**没有统一的三频道
  JSONL + ZIP 导出**；
- 劣化告警：`server/services/watchdog.py` 只监控页面改版与补偿领取，
  **没有 TTFB 滑窗**；Go 侧也没有；
- 选号：`pool/pick.go` 只有加权随机，**没有策略配置**。

**建议**：

- 第 1 项**写进 Python 侧**（日志本来就归面板管），Go 不需要第二套 logstore；
  导出必须「先落盘再回传」；
- 第 2 项也**写进 Python watchdog**（与 G-P2-8 的模型目录指纹监控共用同一套
  告警抑制），不要在 Go 里加 goroutine；
- 第 3 项是**唯一该进 Go 的**：`pool/pick.go` 加策略枚举 + 游标，缺省 `weighted`
  保持现状。这一项会改流量分布，属于第二批（需灰度）的同类。

**成本/风险**：第 1、2 项低；第 3 项中低但要灰度。`sequential` 的语义容易
误解——它不绕过任何可用性判定，只是「在可用候选里按顺序选」。

### P2-13　账号目录热重载的护栏（本地已有轮询，缺四条保护）

**来源**：`9e5c2cda`、`c54c5176`、`4f6adc0e`、`a439202a`；
参考文件 `internal/panel/reload.go`、`internal/pool/pool.go`、`internal/auth/auth.go`。

**能力**：参考仓给「auths/ 增删改不必重启」补了四条防「踢号」护栏：

1. 本轮**任何文件解析失败 → 只增不删**。半写文件（`SaveAtomic` 瞬间）会被当成
   「文件已删」，而剔除结果会持久化，下次启动也不复活；
2. 删除要连续 N 次扫描确认（默认 2）；
3. 扫描前后各取一次目录指纹，变动则重扫一次再判；
4. 剔除前再 `stat` 一次该账号的文件（文件在 = 不是删除），且**在途请求未结束
   不删**。

轮询判据用**内容指纹**（`uid|expiresAt|realm` 的有序哈希）而不是 mtime：
`LoadDir` 的 realm 回填会自己改 mtime，按 mtime 判断会自激。

`c54c5176` 补的是串行化：`accountRemove` / `addAPIKey` / `loginPoll` 与重载
共用一个 `reloadMu`，锁序 `proxyAccountMu → reloadMu → pool.mu`。

**本地现状**：

- `upstream/internal/pool/watch.go:39` 已有 `StartAuthDirWatch`，并在
  `cmd/server/main.go:81` 装配——**热重载本身已覆盖**；
- 但**没有**上面四条护栏：`reloadAuthDir`（`:86`）直接 `SyncToDir`，
  `SyncToDir` 会删掉「这一轮没看到的 uid」；`dirFingerprint`（`:111`）用的是
  **文件名 + mtime + size**，不是内容指纹；
- 没有 `reloadMu`，面板写入与重载扫描没有串行化（Python 面板是另一个进程，
  这条在本地本来也不成立——面板写入是跨进程的）。

**建议**：**只补护栏 1 和 4**，这两条对应真实的「半写文件被当成删除」风险：

1. `reloadAuthDir` 里，若 `auth.LoadDir` 返回的解析失败数 > 0，本轮**只增不删**
   （`LoadDir` 目前只打 WARN 不回报失败数，需要加一个 `LoadDirReport` 或让
   `SyncToDir` 接受「本轮禁止删除」标志）；
2. 剔除前检查该 uid 是否还有在途请求（`pool.inFlight`），有则跳过本轮删除；
3. 护栏 2 / 3 与内容指纹可以不做——本地轮询间隔 10s、目录只有几十个文件，
   重复扫描的成本与收益不匹配；而且面板写入是跨进程，`reloadMu` 在 Go 侧
   拿不到面板的锁，做了也是假串行化。

**成本/风险**：低。改动集中在 `pool/watch.go` 与 `auth.LoadDir` 的返回值。
风险是「只增不删」会让坏文件永久滞留——需要一条手动「强制重扫」入口。

### P2-14　同一 uid 多文件时按 mtime 最新胜出

**来源**：`97d3f259`（与 M-P0-4 同批）；参考文件 `internal/auth/auth.go`。

**能力**：同一 uid 出现在多个文件时（个人版与企业版 uid 相同、客户端还会写
`<name>.<ts>.<pid>.<uuid>.info` 轮转备份），池里只有一个槽位、后载入者胜出。
参考仓原来「后载入」= glob 字典序，陈旧备份可能排在后面胜出，表现为那个账号
token 失效。改为**按 mtime 升序载入**，最新凭证最后进池。

**本地现状**：`internal/auth/auth.go` 的 `LoadAuthFiles` 是 `sort.Strings(files)`
（字典序）；`LoadDir` 有重复 UID 的 WARN（`:454`），但胜出规则仍是字典序。
Python 侧 `server/services/tencent.py:475` 是 `sorted(base.glob(...))`，同样字典序。

**建议**：Go 侧改成按 `os.Stat().ModTime()` 升序，字典序作为 tie-break；
Python 侧同样处理。**这是本清单里成本最低的一项**，可以单独先做。

**成本/风险**：极低。一个排序比较函数。

**落地状态（2026-11 低风险批）**：✅ **已同步**（Go 侧）。`LoadAuthFiles` 改为
`sortAuthFilesByModTime`（mtime 升序，mtime 相同或 `stat` 失败退回字典序
tie-break）；`LoadDir` 本身不去重，去重在 `pool.SyncToDir`（后载入者覆盖），
测试断言点是「最后一个是最新」。新增 `TestLoadAuthFilesSortsByModTime`、
`TestLoadDirNewestCredentialWins`，原 `TestAuthFileGlobUnification` 的排序断言
改为集合断言。变异回 `sort.Strings` 两条用例全 RED。Python 侧
`server/services/tencent.py` 的同类排序**未动**（部分同步）。来源提交 `97d3f259`。

### P2-15　`buddyapp_enter_click` 的 `isFirstPage` 改布尔

**来源**：`8818458b`、`cf16478d`（merge PR #206）；参考文件 `internal/upstream/desktop.go`。

**能力**：任务 `Buddy_App` 一直显示 0/1 完成不了，根因是 `isFirstPage` 发的是
字符串 `"1"` / `"0"`，上游按布尔解析。参考仓改成布尔后任务能正常完成。

**本地现状**：`upstream/scripts/task_runner.py:718` 发 `"isFirstPage": "1"`，
`:1563` 发 `"isFirstPage": "0"`——**同样的 bug 在本地存在**。

**建议**：改两处为 `True` / `False`。这是**一行修复**，收益是 `Buddy_App` 任务
能点亮。

**成本/风险**：极低。唯一风险是上游若对某些号仍接受字符串——布尔是更符合
命名的形态，且参考仓已实测有效。

**落地状态（2026-11 低风险批）**：✅ **已同步**。`task_runner.py` 两处改
`True` / `False`，并把降级单发事件抽成 `desktop_buddy_enter_single()`（便于测试
锁类型）。新增 `server/tests/test_task_runner_buddyapp_is_first_page.py`（3 条
用例，直接 `importlib` 加载真实脚本，不复制事件构造）；两处改回字符串全 RED。
来源提交 `8818458b`。

### P2-16　个人资料接口空昵称不再静默成功

**来源**：`d78131ba`；参考文件 `internal/upstream/profile.go`。

**能力**：资料接口返回空昵称时，参考仓不再当成成功（否则面板永远显示空昵称、
用户以为同步成功），并兼容「顶层平铺响应」（不带 `data` 信封）。

**本地现状**：Go 侧**没有** `/console/account` 调用（与 M-B-11 同一个缺口，
昵称只来自导入文件）；Python 侧也没有。

**建议**：与 M-B-11（账号昵称同步）合并做，不要单独做。做的时候带上这两条：
空昵称判失败、兼容顶层平铺。

**落地（`8b1f7cc5`）**：随 B-11 一起落。`tencent.fetch_account_profile` 现在对
`{code:0,data:{…}}` 与顶层平铺 `{uid,nickname}` 两种形态统一归一（信封里没有
`data` 对象时回落原始响应体）；昵称 trim 后为空按失败抛异常，调用方计入失败并
静默跳过，不再出现「同步成功但什么都没改」。

**成本/风险**：低。但依赖 M-B-11 先落地。

### P2-17　思考完直接收尾时救援一次 / 说一句就停的救援链

**来源**：`07f8ae03`、`c2003af1`、`1037397c`、`2e30d7d3`、`910d8517`、
`baf9155d`、`79ba3d62`、`92dadae3`、`4bdbd607`、`478d2aa8`；
参考文件 `internal/server/continue.go`、`narration.go`、`toolonly.go`。

**能力**：这一串提交都在修同一个体验问题——模型「说一句就停」或「思考完直接
收尾」，客户端看到空回复或半截回复。参考仓逐步补了：

- 思考吃光预算时自动续写一次（`562d0d88`）；
- 正文停在预告句上就收尾时续写一次（`c2003af1`），正文上限从 240B 放宽到 2000B
  （`910d8517`）；
- 工具轮里「说一句就停」时试续一次，只采纳工具调用（`1037397c`）；
- 两道闸门：正文 ≥120B 且以句末标点收尾 → 视为最终答复不救；续写段的工具调用
  与「请求体里最后一个带 `tool_calls` 的 assistant 消息」同名同参 → 判为重发，
  整段丢弃（`baf9155d`）；
- DSML 标记按完整性分流：完整块不续写、截断块必须续写补完（`92dadae3`）；
- 等用户拍板的收尾不再救援、narration 加长度闸门（`79ba3d62`）；
- 续写闸门从「最多 3 段」改成「累计输出上限」（`29db8786`）。

**本地现状**：本地 Go 侧**没有** `continue.go` / `narration.go` / `toolonly.go`
（全仓搜 `rescue` / `narration` / `toolonly` 0 命中）；只有
`reasoning_fallback.go` 的「整轮无正文时把思考当正文」兜底。

**建议**：**这一整串与 M-P1-3（截断自动续写）是同一套机制**，不要分开做。
按参考仓的演进顺序实施反而更稳：

1. 先做续写状态机（M-P1-3）；
2. 再加「说一句就停」的救援触发（`1037397c`）与两道闸门（`baf9155d`）——
   **闸门必须与触发同时上线**，参考仓实测「29 次试续、29 次采纳、0 次回滚」
   说明没有闸门的救援事实上在给每个 agent 回合追加一次工具调用；
3. 最后才做 narration 长度闸门与 DSML 完整性分流。

**成本/风险**：高。这是本清单里最复杂的一块，涉及帧级拼接、工具调用去重、
输出预算继承。没有真实环境验证不要上线——参考仓的每一条闸门都是从线上误救
样本反推出来的。

### P2-18　`WB2API_PPROF` 独立 pprof 监听

**来源**：`b42712c5`；参考文件 `cmd/server/main.go`。

**能力**：通过环境变量打开一个**独立**的 pprof 监听（不是挂在主 mux 上），
默认关闭。

**本地现状**：全仓搜 `pprof` **0 命中**；主 mux 也没有 `/debug/pprof`。

**建议**：如果需要线上 profiling，按参考仓做法加**独立监听**（`127.0.0.1:6060`
之类的单独端口），不要挂到主 mux——挂上去等于给所有能访问网关的人一个
CPU/内存 profile 接口。默认关闭，用环境变量打开。

**成本/风险**：极低。但要记住「独立端口 + 默认关闭」这两条，缺一条就是信息泄露。

### P2-19　代理出口归属记录（`proxypool`）

**来源**：`3d0f293e`、`73667400`、`bfdba519`、`592fb01a`、`65e644eb`；
参考文件 `internal/proxypool/*`。

**能力**：记下每个出口的归属（国家 / 住宅或机房 / ISP），供选号时按出口质量
排序；以及订阅里 `proxies` 的流式数组解析、直连传输层失败记到出口而不是按轮转
逐号记连败、代理订阅导入。`65e644eb` 是一次 revert（撤销号池分区），说明这套
设计本身还在调整。

**本地现状**：本地**没有** `proxypool` 包；只有 `Auth.ProxyName` 与按账号
transport（`upstream/transport.go`），Python 侧有
`server/services/proxyroutes.py`。

**建议**：**暂不移植**。参考仓自己刚 revert 了「号池分区」，说明出口归属与选号
的耦合方式还没稳定；本地按账号代理已够用。等参考仓稳定下来再评估。

**成本/风险**：高（要新建一整套出口池 + 订阅解析 + 归属探测）。

---

## 本版（`7a48d72e`）新增条目的一页摘要

按「本地缺不缺 + 收益 / 成本」排序，建议的实施顺序是：

| 顺序 | 条目 | 一句话 | 成本 | 状态 |
|---|---|---|---|---|
| 1 | **M-P0-3** | 一个 `data:` 行多个 JSON 会整轮失败，纯函数修复 | 低 | ✅ 已同步 |
| 2 | **M-P2-14** | 同 uid 多文件按 mtime 最新胜出，一个排序比较函数 | 极低 | ✅ 已同步（Go 侧；Python 侧未动） |
| 3 | **M-P2-15** | `isFirstPage` 字符串改布尔，一行修复 | 极低 | ✅ 已同步 |
| 4 | **M-P0-2** | 签到分钟级补签，纯调度层 | 低 | ✅ 已同步 |
| 5 | **M-P1-11** | 断流补 `finish_reason=length`，流式收尾加一帧 | 低 | ✅ 已同步 |
| 6 | **M-P1-6** | 请求级错误不解绑粘性，一个函数 + 调用点替换 | 低 | ✅ 已同步 |
| 7 | **M-P1-8** | 空 text 段补位 + reasoning 镜像，两个纯函数 | 低 | ✅ 已同步 |
| 8 | **M-P1-14** | 清洗注入的身份指令，两条正则 | 低 | ✅ 已同步 |
| 9 | **M-P1-15** | `/v1/models` 透出 promo 三字段 | 低 | ✅ 已同步 |
| 10 | **M-P1-13** | 签到回执四态（要改 `DailyCheckin` 签名） | 中低 | ✅ 已同步（`c0d616aa`） |
| 11 | **M-P1-12** | 11134 归供应商过载，依赖 `failKeepBinding` | 低 | ✅ 已同步 |
| 12 | **M-P1-10** | 输出预算下限 | 低 | ✅ 已同步（`b8431873`） |
| 13 | **M-P1-9** | `<think:...>` 拆回 thinking（落点在 Python） | 低 | ✅ 已同步（`c718da1b`） |
| 14 | **M-P1-7** | 首帧前 SSE 注释帧（并发正确性） | 中低 | 待做 |
| 15 | **M-P0-4** | `$wbEncrypted` 解密 + 回写保持加密（Go + Python） | 中 | 待做 |
| 16 | **M-P1-5** | 只发 `user_id` 也派生粘性键（改流量分布，需灰度） | 低 | 待做（单独灰度） |
| 17 | **M-P2-13** | 目录热重载补两条护栏 | 低 | ✅ 已同步（`6b7be32b`，只取护栏 1/4） |
| 18 | **M-P2-12** | 日志落盘 / 劣化告警 / 选号策略（三件分开做） | 中 | 待做 |
| 19 | **M-P2-10** | 免费号事前避让 `exclusive` 模型（依赖两处解析） | 中 | 待做 |
| 20 | **M-P2-17** | 续写 / 救援链（与 M-P1-3 同一套机制） | 高 | 待做 |

> **进度（2026-11 低风险批）**：前 9 项**全部落地**（M-P0-3、M-P2-14、
> M-P2-15、M-P1-11、M-P1-6、M-P1-8、M-P1-14、M-P1-12、M-P1-15、M-P0-2，
> 各项末尾都有「落地状态」段）。M-P1-12 原本排在第 11 位，
> 因为依赖的 `failKeepBinding` 已在第 6 项落地，提前并入本批一起做。
>
> **进度（2026-11 成长任务批）**：附录 A 的 A-1～A-8 与附录 B 的 B-8/B-9
> 也**全部落地**，不在这张表里（它们不属于「一页摘要」那 20 项），
> 逐项说明见 **A.1.1**。

明确**暂不移植**：M-P2-11（活动 2026-11-16 结束）、M-P2-18（无 profiling 需求
时不必开）、M-P2-19（参考仓自己刚 revert 了号池分区）、M-P2-16（与 M-B-11 合并
再做）。

> 前 9 项的共同点：都不改流量分布、不引入依赖、不动 transport，可以一批做完
> 再一起回归。第 16 项（M-P1-5）是唯一会立刻改变账号分配的一项，必须单独灰度。

## 附录 A：成长任务逐项对照

这一节只回答「成长中心 / 任务中心里还有哪些没同步」。判断口径：

- **已覆盖**：本地已有等价能力，只是文件/运行时不同；
- **弱化**：本地有入口，但范围、频率或闭环比参考仓窄；
- **缺失**：本地完全没有对应能力；
- **分叉**：两边都有实现，但通道、指纹或语义已经不同，不能简单判缺失。

### A.0 结论摘要

> **本节是 2026-11 初的判断，现已被 A.1.1 的实现取代**：下面三件事（A-1、
> A-5、A-2/A-3/A-4）连同 A-6～A-8、B-8/B-9 都已在**2026-11 成长任务批**
> 落地。保留原文是为了说明「当时为什么先做这三项」，不是待办。

优先做三件事，收益最大、风险最低：

1. **礼包改为「先查状态再领」，并把 global 从 early return 里拆出来**（A-1）。
   现状是 CN 盲领、global 完全不领；参考仓已经证明盲领会把「已领过」打成假的
   `+0c` 成功行。
2. **成长奖励从活跃上报链解耦**（A-5）。现在 `claimGrowthRewards` 只在
   `runActivity` 里调用，activity 一关或上报不满 5 条，连登兑换/抽奖当天就整条跳过。
3. **补签从「只补昨日」扩到「本月漏签，由近及远」**（A-2），并把兑换/抽奖
   从「每日一档/一次」改成「全部可领档/全部次数」（A-3、A-4）。

活跃上报通道（B-6）不要先动：本地注释称 global 的 billingBase 也返回 200，
但参考仓的真实抓包认为通道、UA、body 指纹都错了，且明确记录过「200 静默丢弃」。
这一项必须先做同号 A/B 实测，再决定是否切换。

> 上面 A-1～A-18 是**按旧基线（`29e4701f`）**整理的成长任务缺口。基线推进到
> `7a48d72e` 之后又筛出 3 项直接相关的（另 1 项是活动任务，不是成长中心），
> 展开在主体清单里，索引见 **A.4**。

### A.1 核心闭环

| 项 | 本地现状 | 参考实现 | 判定 | 建议动作 | 成本/风险 |
|---|---|---|---|---|---|
| A-1 新手礼包 / 补偿领取 | `scheduler.go:866` `claimGrowthBonus` 直接 `ClaimGift` + `ClaimCompensation`，业务错误静默；`claimGrowthRewards` 在 `scheduler.go:802` 对 global 提前 `return`，global 连礼包都不领 | `scheduler/benefit.go:23` `claimGiftQuiet`：`GetGiftStatus` → `Pending()` → `ClaimGift`；`gift\|uid\|endTime` guard 防同期重复；`scheduler/streak.go:28-32` 对 global 单独 `claimGiftQuiet`（礼包是 billing 域，国际号实测 200） | **缺失**（含 global 漏领）→ ✅ **已同步**（见 A.1.1） | 补 `upstream.GetGiftStatus`（`POST /billing/meter/check-gift-claimed`，**不带 `/v2`**）；scheduler 改为先查后领；把 global 的礼包领取移到 early return 之前。补偿活动已于 2026-10 结束，本地保留手动兜底即可，不必恢复状态查询 | 低；每号每天多一次只读请求。企业/禁用号查询失败应静默，其余 WARN |
| A-2 补签范围 | `scheduler.go:881` `makeupYesterday` 只判昨日；`growth_bonus.go:99` `UseMakeupCard`；补签成功重读 streak 挑档 | `scheduler/streak.go:103` `makeupMissed` + `streak_extras.go:36` `HeatmapBrokenDates`：取本月所有 `score==0`，从最近一天往回补，受 `schedule.makeup_cards_per_round` 上限 | **弱化** → ✅ **已同步**（launch_date / makeup_dates 收窄见 A.1.2） | 加 `HeatmapBrokenDates`；按日期倒序补；遇到上游拒绝即停（注册前日期同样是 0 分，无法与漏签区分）；加每轮上限配置 | 低到中；补签是改历史的写操作，必须封顶、必须可停 |
| A-3 连登兑换档位 | `scheduler.go:848` `growthEligibleTier` 从高到低只挑**一个**已达标未领档，每日一轮 | `scheduler/streak.go:40` 遍历 `full.RedemptionStatus.Tiers`，跳过 `locked`/`claimed`，其余**全部** redeem | **弱化** → ✅ **已同步** | 改为遍历所有 `available` 档；保留每日 `rewardClaimedToday` 闸；日志逐档记录 credit/energy/cards/chances | 低；只对 available 写，避免重复 redeem |
| A-4 抽奖次数 | `scheduler.go:907` `claimGrowthLottery` 只 `GrowthLotteryDraw` **一次** | `scheduler/streak.go:70` 按当前 `chances` 循环抽完 | **弱化** → ✅ **已同步** | 循环抽到 chances 用尽，失败即停；每次新 `client_token`；加单轮上限保护（例如 50） | 低；无次数/活动关闭按正常态静默 |
| A-5 成长奖励触发点 | `claimGrowthRewards` 只在 `runActivity`（`scheduler.go:750`）里调用；activity 关闭、上报失败或不足 `ActivityReportCount` 条时完全不领 | `RunStreakBonusNow` 在签到排程末尾调用（`scheduler/streak.go:17`），与 activity 解耦；面板也可手动触发 | **弱化 / 结构差异** → ✅ **已同步** | 在 `runCheckinNow` 每号签到+余额后调用 `claimGrowthRewards`，或做独立 `RunGrowthNow`；activity 只负责点亮与自检。保留每日闸防双触发 | 低；签到与 activity 可能同日各触发一次，有 `rewardClaimedToday` 兜底 |
| A-6 global 签到 | `checkinAll` 在 `scheduler.go:577` 直接 `CheckinSkipped, "global"`；Python `realm.supports_checkin()` 也返回 false | `scheduler/checkin_global.go`：先 `GetCheckinActivityStatus`，查询失败**直接返回**（不猜），只有 `active && !today_checked_in` 才 claim；国际活动当前常态关闭 | **弱化（可安全补）** → ✅ **已同步** | 加只读状态查询；global 走 fail-closed，CN 走 fail-open；面板文案同步。若不想发写请求，也可以只展示状态 | 低；国际活动可能 500/404，必须静默 |
| A-7 签到活动状态 | 无 `checkin-activity-status` 调用；Go 直接 `DailyCheckin`，靠 10001 判「今天已签」 | `upstream/checkin_activity.go`：`POST /billing/meter/checkin-activity-status`（CN `/v2`，global 无前缀优先、404 回落），返回 `active/today_checked_in/streak_days/end_time` | **缺失** → ✅ **已同步** | 补只读客户端；CN 失败不阻断签到，global 失败不写；面板显示活动是否有效、今天是否已签、连登天数、截止日 | 低；只读，无副作用 |
| A-8 国际版礼包 | 同 A-1，global 被 early return 挡住 | `scheduler/benefit.go` + `scheduler/streak.go` 的 global 分支 | **缺失** → ✅ **已同步** | 与 A-1 一起做；礼包按 realm 走 billing base，不要用 CN 固定 base | 低 |

### A.1.1 落地状态（2026-11 成长任务批）

A-1～A-8 与 B-8/B-9 **八项已同步**，来源提交见
`docs/reference/workbuddy-panel-ref.txt` 的「2026-11 成长任务批」段（逐项对照是在参考仓
`10d01b48` 上复核的，那个 HEAD 本身没有移植）。与参考仓的差异
逐条如下——**有意偏离的地方不要当成遗漏**。

**新增文件**

- `upstream/internal/upstream/benefit.go`（B-9）：`giftStatusPath` =
  `/billing/meter/check-gift-claimed`（**不带 `/v2`**，带前缀是 404）；
  `BenefitStatus.Pending() = active && !claimed && credit_num>0`。走
  `billingJSON`（billingBase），与领取端点同域同头。
- `upstream/internal/upstream/checkin_activity.go`（B-8）：CN 单路径 `/v2/...`；
  global 先无前缀、404 再回落（与 `checkinMeterPaths` 同口径）。走
  `billingMeterJSON`，`active=false` 是正常 200 不是错误。
- `upstream/internal/scheduler/benefit.go`（A-1/A-8）：`claimGiftQuiet` 先查
  `Pending()` 再领；`gift|uid|endTime` guard 保证同一期只试一次（上游 status 的
  `claimed` 实测有时恒 false，单靠 `Pending()` 会每次签到重打一遍全池 claim）。
  企业号 / 已禁用号查询失败静默，其余 WARN。`credit<=0` 不打成功行。
- `upstream/internal/scheduler/checkin_global.go`（A-6）：fail-closed——状态查询
  失败直接返回，`active && !today_checked_in` 才 `DailyCheckin`；
  `today_checked_in` 视为权威并落 `NoteCheckinDone`。
- `upstream/internal/scheduler/streak.go`（A-2/A-3/A-4/A-5）：`RunStreakBonusNow`
  + `streakBonusAccount` + `makeupMissed` + `lotteryDrawPerRoundCap = 50`。

**与参考仓不同的四处取舍**

1. **补偿整条下线**（`08700391` 的两端都不搬）。补偿活动 2026-10 已结束，
   Go 侧不再查状态、不再领；Python 面板保留手动兜底
   （`server/services/tencent.py` 的 `claim_compensation`，账号页仍可点）。
   参考仓把它连同礼包一起做成「先查后领」，本地只保留礼包那一半。
2. **抽奖次数端点沿用本地的**：参考仓用 `/lottery/summary` 读 `data.chances`，
   本地实测可用的是 `/activity/growth/lottery/chances` 的 `data.balance`，继续
   用后者，不为了对齐换端点。
3. **`streakBonusAccount` 返回 `bool`**：参考仓的 `makeupMissed` 无返回值、每轮
   都重读 streak。本地让 `makeupMissed` 返回 `(state, wrote)`——无漏签或热力图
   失败时 `state=nil`（调用方自己读）、有漏签无卡时直接交回已读 state（省一次
   往返）、补签成功时 `wrote=true` 且 state 作废必须重读。`streakBonusAccount`
   把这个 `wrote` 继续往上传给 `claimGrowthRewards`，只有真发过写请求才
   `markRewardClaimed`——全 locked 且无存量次数时什么都不写，留出下一趟补上刚
   解锁档位的余地。
4. **`claimGrowthRewards` 保留为手动/兼容入口**（不再被 `runActivity` 调用）：
   仍带 global 跳过与当日闸，主体转调 `streakBonusAccount`。签到排程走的是
   `RunStreakBonusNow`，**不设闸**——它本身幂等，一天两趟签到需要第二趟也能补上
   第一趟失败的那一档。

**新增配置**

- `schedule.makeup_cards_per_round`（`upstream/internal/config/schedule.go`）：
  每轮最多用几张补签卡，0 = 不限。负值 fail fast（不猜语义）。面板「设置 →
  上游配置」有对应输入项，`server/services/wb2api.py` 的 `_INT_RANGES` 限
  0～100。参考仓 `5367e78d` 引入同一个键，语义一致。

**任务记录与界面**

- 上游日志前缀从 `activity` 换成独立的 `streak-bonus`；
  `server/services/tasklog.py` 的 `_KINDS` / `KIND_LABELS` 同步收录，任务页
  `KIND_LABEL_KEYS` 与五份 locale 加「连登管家」。
- 「每轮补签上限」的 label / desc / unit 是拼接式文案，必须同时进四份目标语言
  的短语表（en/ja/ko/zh-TW）——漏一条会在非中文界面静默退回中文，由
  `test_web_i18n` 的 `test_setting_field_concats_have_translations` 守着。
- 中文成功行（`签到成功` / `已用补签卡补签` / `抽奖完成`）与中文跳过行
  （`，跳过` / `（跳过）` / `剩余漏签下一轮继续`）在 `_classify` 里单列判据，
  不再落到末尾的 error 兜底。积分口径只认 `+Nc`，`+Ne`（energy）不算。

**测试**

- Go：`scheduler/reward_test.go`（全档兑换、抽完次数、上限、global 只领礼包、
  activity 不再领奖、`RunStreakBonusNow` 全链）、`growth_bonus_test.go`
  （补签多日倒序 / 每轮上限 / 拒绝即停 / 无卡不重读 / 热力图失败）、
  `checkin_global_test.go`（8 个分支）、`upstream/benefit_test.go`、
  `upstream/checkin_activity_test.go`、`growth_bonus_test.go` 的
  `HeatmapBrokenDates` / `GrowthStreakFull`。`go build` / `go vet` /
  `go test ./...` 全绿。
- Python：`server/tests/test_tasklog.py` 的 `StreakBonusLogTest`（12 例）与
  `GlobalCheckinLogTest`（4 例）。

### A.1.2 补签窗口、盲盒与领奖回读补强（2026-11 P0）

这一轮补 A-2 的残余（`launch_date` / `makeup_dates`）、A-13（盲盒），以及
A-10 的两处判据（accept 幂等态、claim 回读）。盲盒/补签窗口的语义来源是
MIT 许可的 `88lin/workbuddy-auto-signin` 与 `niyouqianma/workbuddy2api-hub`
（后者明确致谢 88lin）；misakano 仓只作计划条目参考，
`yreidev/workbuddy2api-panel`（AGPL-3.0）只读语义、未复制代码。

**盲盒（A-13 / P1-2）**

- `upstream/internal/upstream/travel.go`：新增 `BuddyQuota`
  （`GET /activity/growth/buddy/quota` → `data.affordable` / `max_open_count`）
  与 `BuddyOpen`（`POST .../buddy/open`，body `{count, client_token}`，
  `client_token` 每次新建 `buddy-open-<uuid>`；`data.results[]` 的
  `instance.name` / `template.name` 只用于日志）。
  - **quota 是 GET，不是 POST**：两份 MIT 参考实现都用 GET；P1-2 原计划的
    「POST quota」是文档笔误。
- `upstream/internal/scheduler/travel.go`：有猫 + `idle` 时**先开盒再派出**；
  `arrived` 先领奖且本轮不派出、不开盒；`traveling` / 未知状态不开盒。
  次数取 `min(affordable, max_open_count, 5)`；quota 失败、能量不足、open
  失败都只记日志，**不阻断派出**；当日旅行名额已满仍可开盒（两套配额独立）。
- 单轮上限 `buddyOpenPerRoundCap = 5`；不另起高频任务，只跟随旅行巡检。

**补签窗口（A-2 残余）**

- `GrowthStreakFull` 增加 `launch_date` 与 `streak.makeup_dates`。
- `HeatmapBrokenDates` 改为 `(auth, launchDate, makeupDates)`：下界取
  `max(月首, launch_date)`，并排除 `makeup_dates` 已补过的日期；`launch_date`
  缺失/非法、`makeup_dates` 含非法日期一律报错（fail-closed，不消耗卡）。
- `makeupMissed` 先读 streak（拿窗口与卡余额），有卡才读 heatmap；无卡 /
  热力图失败 / 无候选时直接复用刚读到的 state，不再多打一次 streak。

**领奖回读与 accept 幂等态（A-10 补强）**

- `upstream/scripts/task_runner.py`：
  - accept 成功态改为 `accepted` / `already_accepted`，回读必须落在
    `accepted` / `completed` / `claimed`；mp accept 分支同口径。
  - claim 回执必须带实际奖励字段或 `claimed=true`；否则回读一次任务列表，
    只认 `claimed` / `claimed=true` / `actual_*` 实际发放字段。读不到不记
    新入账（计 fail），避免 `200 + code=0` 的静默丢弃被记成假账；任务行里的
    `reward_credit` / `reward_energy` 是配置值，不作为到账凭据。

**测试**

- Go：`upstream/travel_test.go`（quota 解析、open 的 count/token、业务错误）、
  `scheduler/travel_test.go`（idle 开盒后派出、arrived/traveling 不开盒、
  `affordable=0` / quota / open 失败仍派出、单轮上限与 `max_open_count` 夹取、
  旅行名额满仍开盒）、`upstream/growth_bonus_test.go`（`launch_date` 下界、
  `makeup_dates` 排除、缺失/非法 fail-closed）、`scheduler/growth_bonus_test.go`
  （窗口/已补签的集成用例）。`go build` / `go vet` / `go test ./...` 全绿。
- Python：`server/tests/test_task_runner_claim_readback.py`（回执有奖励不读回、
  空回执回读 `claimed`、读不到不记入账、任务行配置奖励不算凭据、mp 回读走 mp
  口径、`already_accepted` 成功且不重试、mp accept 认 `already_accepted`）；
  `test_task_summary.py` 补两条新文案的分类。

### A.2 任务执行与调度

| 项 | 本地现状 | 参考实现 | 判定 | 建议动作 | 成本/风险 |
|---|---|---|---|---|---|
| A-9 成长任务中心自动化 | Python `server/services/dailyplan.py` + `taskrun.py` + `upstream/scripts/task_runner.py` 有任务列表/接受/领奖/小程序/桌面事件；`full` 默认关闭；状态在进程内，无持久作业、无断点恢复 | `scheduler/growth.go` + `panel/taskjobs.go`：每日排程启动**持久化后台作业**，per-account 锁，调度器不等待完整扫描；`sweep.go` 分钟级补领清扫；`runstamps.go` 重启不重打 | **架构差异 + 部分弱化** | 不搬 Go 内嵌面板。在 Python 侧补「定时 growth 队列 + per-account 锁 + 状态持久化 + claim sweep」；把 `full` 拆成 scan/accept/action/claim 四段，允许只跑安全段 | 中；重复动作与写风控是主要风险 |
| A-10 任务列表/接受/领奖 API | `task_runner.py` 已覆盖 `/activity/growth/tasks`、`/tasks/accept`、`/tasks/{code}/claim`、web fallback、小程序任务 | `upstream/tasks.go`、`upstream/mp_events.go` | **已覆盖（架构不同）** | 不搬 Go 文件；只补 Python 侧调度、锁与持久化。判据补强（`already_accepted` / claim 回读）见 A.1.2 | 低 |
| A-11 桌面任务事件链 | `task_runner.py` 有 `RichMeow_Chat` 等桌面事件组，也发 `appearance_skin_apply` | `upstream/desktop.go` `desktopReport` + 桌面指纹；`SetAppearanceTheme` 走独立 API | **部分覆盖** | 先补 A-12 的真实主题应用；事件链/指纹按任务完成率再决定是否全量对齐 | 低到中 |
| A-12 外观任务（Hp_Appearance） | `task_runner.py:889` 只发 `appearance_skin_apply` 事件，没有 `POST /v2/user-asset/appearance/set` | `desktop.go` `SetAppearanceTheme`：先真正应用主题（`kind:"theme"` + `resource_key`），再发事件；参考仓注释明确这是「独有 API」 | **弱化（可能点不亮）** | 在 Python skin 任务里补真实 apply 调用，成功后再发事件；apply 失败降级为仅事件并记日志 | 低 |
| A-13 盲盒消费 | 本地无 `buddy/quota` / `buddy/open` | 参考仓 M-P1-2 已列：`internal/upstream/travel.go` + `scheduler/travel.go` | **缺失** → ✅ **已同步**（2026-11 P0，见 A.1.2） | 见主清单 P1-2，不重复展开 | 低 |
| A-14 补领清扫 | 无分钟级 sweep；Python `dailyplan` 的 `claim` 是小时级/手动 | `scheduler/sweep.go` + `panel/tasksweep.go`：只 accept 待接受、只 claim 已达标未领 | **缺失** | 在 Python 侧加独立周期任务；只做只读列表 + 安全写（accept/claim），不跑行为链 | 中；必须与手动任务共用 per-account 锁 |
| A-15 重启补跑标记 | 无；进程重启后 `missedToday` 会把当天时点全判为「已过、未跑」，可能重复打签到/旅行/活跃 | `scheduler/runstamps.go`：按天落一个小文件，重启不重打 | **缺失** | 优先补；只记日期不记时刻，旧日期写过即丢 | 低 |
| A-16 账号级摊开 | `random_schedule.go` 只给账号间 gap 加 jitter；同一任务仍是顺序/并发集中打 | `scheduler/spread.go`：按 `hash(task\|uid\|day)` 在窗口内摊开，冲突时推开 | **弱化** | 补账号级偏移；偏移当天确定性，重启不重排 | 低到中；只解决时间相关性，不是防封 |
| A-17 分钟级人味化抖动 | 无 | `scheduler/humanize.go`：余额刷新/补领清扫间隔 ±frac 抖动，进程内种子稳定 | **缺失** | 视是否启用分钟级任务再补；先做 `runstamps` + `spread` | 低 |
| A-18 余额 401 求证 | 余额刷新失败只记日志；没有把 401 转成 session dead 的求证链 | `scheduler/balance_401.go`：401 先 refresh 求证，`alive` 不罚、`dead` 计 session dead、`inconclusive` 不罚 | **缺失** | 见 B-5；与 401 三态一起做 | 中；refresh 会轮换 token，必须落盘新值 |

### A.3 建议实施顺序

1. ~~**第一批（只读 + 低风险）**：A-1 礼包状态查询、A-6/A-7 签到活动状态、A-2 的 `HeatmapBrokenDates` 只读部分。~~
2. ~~**第二批（闭环）**：A-5 成长奖励解耦、A-3 全部档兑换、A-4 抽完次数、A-2 补签范围、A-1 global 礼包。~~
   —— 两批已在 **2026-11 成长任务批**一起落地，逐项见 **A.1.1**。
3. **第三批（任务系统）**：A-9 的 Python 侧持久作业与锁、A-12 外观 API、A-14 补领清扫、A-15～A-18 调度健壮性（A-13 盲盒已提前落地，见 A.1.2）。
4. **最后再评估**：B-6 活跃上报通道切换。没有 A/B 实测数据不要动。

#### A.3.1 取舍：成长任务里哪些真值得做

判断口径只有一条——**这一项能不能换成积分**。成长任务里绝大多数动作是「该拿没拿到」，
不做就是每天确定性地少拿，收益随天数线性累积；纯调度健壮性（A-15～A-18）只防重复
写和降低时间相关性，不直接产生积分，所以排在后面。

| 结论 | 条目 | 理由 |
|---|---|---|
| ✅ 已落地 | A-5 | 现在 activity 一关或上报不满 5 条，连登兑换/抽奖**整条跳过**。这是最大的一处漏，成本却只有「换个调用点」 |
| ✅ 已落地 | A-3、A-4 | 只领一档 / 只抽一次，等于每天主动放弃 N-1 档和 N-1 次。改动小、只对 `available` 写 |
| ✅ 已落地 | A-1、A-8 | global 号**完全不领礼包**；CN 盲领把「已领过」打成假成功行。每天一次只读换确定性 |
| ✅ 已落地 | A-2 → M-P0-2 | 补签范围 + 失败重排。**顺序不能反**：先扩范围再排队，否则队列补的还是「只有昨日」。M-P0-2 先落、A-2 随后补上范围，现在两者都已生效 |
| ✅ 已落地 | A-7、A-6 | 只读状态查询，成本极低；A-6 的 global 分支最终**确实发了写请求**——但只在 `active && !today_checked_in` 时，常态零写 |
| **值得** | M-P1-13 | 回执四态。本身不产积分，但它是 M-P0-2 和 A-2 的观测前提——不修就看不见补签到底成没成 |
| **值得（一行）** | M-P2-15 | `isFirstPage` 字符串改布尔，`Buddy_App` 一直 0/1 的根因。改动两行，风险几乎为零（已同步） |
| **缓** | A-15 | 重启补跑标记只防重复写。**但如果 A-9 不做**，本地本来就没有分钟级任务，重复写风险很小 |
| **缓** | A-12 | 只点亮 `Hp_Appearance` 一个任务点，且要先确认该任务在当前账号上还挂得出来 |
| **缓** | A-16、A-17 | `spread` / `humanize` 只解决时间相关性，**不是防封**。参考仓自己也没给出封号对比数据 |
| **缓** | A-18 | 与 B-5 是同一件事，合并到协议层一起做，不要在成长任务里单独开一份 |
| **不做** | A-9、A-14 | Go 内嵌持久作业 + 分钟级 sweep，本地是 Python + Next.js，搬过来多一套运行时。只有在「确实要跑全自动任务中心」时才值得 |
| **不做** | A-11 全量对齐 | 桌面事件链/指纹按任务完成率再定，不要为了「同步完整」对齐 |
| **不做** | M-P2-11 | 活动 2026-11-16 就结束了，做完可能已经过期；且参考仓已用六条证伪证明「自动完成任务」服务端做不到 |
| **不做** | B-6 切换 | 必须先同号 A/B 实测。本地注释说 billingBase 返 200，但 200 ≠ 计分 |

### A.4 基线推进后新增的成长任务项（只做索引）

下表来自 `49fad282` 之后的提交，**展开在主体清单**，这里只回答「成长任务还差什么」
时能查到。判定与建议动作以主体条目为准：

| 能力 | M-位置 | 一句话 |
|---|---|---|
| 签到「请稍后重试」分钟级补签 | **M-P0-2** | 主批失败后第 10、40 分钟各补一次；只排 `checkinRetryable` 为真的错误 |
| 签到回执四态 | **M-P1-13** | 上游回执分 `checked`/`already`/`pending`/`failed`，面板不再把幂等拒绝显示成「+100」 |
| `isFirstPage` 改布尔 | **M-P2-15** | `Buddy_App` 一直 0/1 的根因，`task_runner.py:718`/`:1563` 两处 |
| 运营活动批量读进度 + 领奖 | **M-P2-11** | **不属于成长中心**（星巴克那期），但同属「任务面」；只做读进度 + 领奖，不要试图自动完成 |

> 与 A-1～A-18 的关系：A-1/A-2/A-3/A-4 是「闭环本身缺」，
> M-P0-2/M-P1-13 是「闭环有了但**失败路径**没兜住」——补签没排队、回执被丢掉。
> 「先做 A-2 的补签范围再做 M-P0-2」这个顺序现在**已经自然满足**：M-P0-2 先落地，
> A-2 随后补上本月漏签范围，补签队列补的已经是「本月断点」而不是只有昨日。
> M-P2-15 与 A-11/A-12 同属桌面任务链，但它是独立的一行修复，
> 不必等 A-12 的外观 apply。
>
> 另外两项**看着像成长任务、其实不是**，别在附录 A 找：
> M-P2-10（免费号避让 `exclusive` 模型）是模型目录问题，索引在 **B.7**；
> M-P2-12 第 1/2 项（日志落盘、劣化告警）是面板运维，主体清单已注明只取第 3 项进 Go。

### A.5 成长任务里明确不搬的

- `scheduler/growth.go` 的 Go 内嵌版持久作业：本地是 Python + Next.js，
  搬过来会多一套运行时（同 B.6 第一条）。
- `sweep.go` / `tasksweep.go`：只取「周期任务 + per-account 锁」的思路，
  实现写在 Python 侧（A-14）。
- `runstamps.go` 的「按天落小文件」：本地方案可以更简单——Python 侧已有
  `tasklog.py` 落盘，复用即可，不必新开一个 stamp 文件格式。

**这一批也明确没搬的**（A.1.1 落地时逐项评估过）：

- `scheduler/compensation.go` / `upstream/compensation.go`（`08700391` 两端）：
  补偿活动 2026-10 已结束，Go 侧不再自动领，只在 Python 面板留手动兜底。
- `scheduler/growth.go` 的「每日排程启动持久化后台作业」：同 A-9，不搬。
- `streak.go` 里的 `compactJSON` 奖品载荷裁剪：本地抽奖回执已解析成
  `PrizeName` / `PrizeType` 两个字段，不需要再截 JSON。

---

## 附录 B：协议层逐项对照

这一节只回答「请求/响应协议上还有哪些没同步」。按影响面分四组：

- B.1 请求体与响应体；
- B.2 端点与账号资料；
- B.3 模型目录、档位与观测；
- B.4 出站头与指纹。

### B.0 结论摘要

**低风险、建议先做**（均已于 2026-11-18 落地）：

- B-2 会话轮级 body 字段（`conversationRequestId` / `startsNewUserRequest` / `agent`）→ `4b3f7bc0`；
- B-3 Kimi 工具 `$ref` 展开 → 已由 E-1 覆盖（`90b93807`）；
- B-4 usage 缓存命中别名归一 → `e612cd5b`；
- B-11 账号昵称手动同步（只读、隐私边界清楚）→ `8b1f7cc5`；
- B-16 prep/do 分段耗时（纯观测）→ `3353cd8f`。

**收益明确、成本中等**：

- B-5 401 三态求证；
- B-7 global 余额 summary/paid/free；
- B-14 模型 picker 裁剪；
- B-15 思考档位策略层；
- B-17 `/v2/chat/busy`（本地池状态版或上游观测版二选一）。

**高收益但高风险，必须分组验证**：

- B-1 DSML 工具调用还原；
- B-21 出站头/UA 黄金头集；
- B-22 头顺序、大小写、TLS 指纹。

### B.1 请求体与响应体

| 项 | 本地现状 | 参考实现 | 判定 | 建议动作 | 成本/风险 |
|---|---|---|---|---|---|
| B-1 DSML 工具调用还原 | 无。`tool_pairing.go` 只修已结构化的 `tool_calls` / `tool` 消息；`sanitize.go` 只剥指纹 | `upstream/dsml.go`（`e0ee6b9a`）：识别正文里的全角竖线 DSML 标记，流式与非流式都还原成标准 `tool_calls`；严格判定（工具名在名单）与弱判定（名单为空但块完整闭合、工具名形态合法）两级；本回合已有结构化 `tool_calls` 时不覆盖 | **缺失** | 在 `sse.go` 与非流式响应组装处加一层 `repairDSML`；只处理完整闭合块，块内不夹带正文；工具参数被截断不修；必须有开关与日志 | 中高；误判正文会破坏正常输出，严格判定优先 |
| B-2 会话轮级 body 字段 | 只在头里写 `X-Conversation-ID` / `X-Conversation-Request-ID`；消息体没有 `conversationRequestId`、`startsNewUserRequest`、`agent` | `upstream/conv_fields.go`（`56057810`，issue #51）：只给当前轮最后一个 user 消息写 `conversationRequestId` + `startsNewUserRequest`，并补 `agent:"cli"`；历史消息不伪造 | **已覆盖（`4b3f7bc0`）**：新增 `upstream/internal/upstream/conv_fields.go`，`prepareBody` 在 `InjectPromptCacheKey` 之后调用 `injectConversationFields`；客户端已带字段的不覆盖 | — | 低 |
| B-3 Kimi 工具 `$ref` 展开 | ~~不展开 `$ref` / `$defs`~~ **已覆盖（E-1）**：`schema_normalize.go` 对**顶层** `$ref`（`#/$defs/…`）做内联展开（`inlineKimiSchema`，带深度/环保护），展不开就删键退化成无参工具；嵌套 `$ref` 实测上游 200，不动 | `upstream/kimi_tools.go`（`854e74cd`）：仅 CN 且模型名 `kimi*` 时，把 tools schema 里的 `$ref` 内联展开；不裁剪任何工具；解析失败原样返回 | **已覆盖** | 无需动作。E-1 的落地把范围放宽到全 realm 的顶层 `$ref`（上游对顶层 `$ref` 是整单 400 11129，与模型无关），比只对 CN Kimi 更严；`kimi*` 专属裁剪没有落点 | — |
| B-4 usage 缓存命中别名 | ~~`sse.go:287` 只补 `total_tokens`，不统一缓存命中字段~~ **已覆盖（`e612cd5b`）**：新增 `usage_alias.go`，按 `prompt_tokens_details.cached_tokens` → `prompt_cache_hit_tokens` → `cache_read_input_tokens` → `cached_tokens` → `input_tokens_details.cached_tokens` 取第一个正值回写全部别名；真 miss 不新增字段，`input_tokens_details` 只在原本就有时回填；聚合与逐帧两条路径都接 | `upstream/usage.go`（`782a6414`）：取五种写法中的最大正值，统一写回别名；流式与非流式都调用 | **已覆盖** | — | 低 |
| B-5 401 三态求证 | `handler.go:884` refresh 失败且 `ErrSessionDead` 才 `NoteSessionDead`；其余 401 没有统一求证；余额刷新失败只记日志（`scheduler.go:587`） | `upstream/verify.go`（`21a6e456`、`f6bd0539`）+ `scheduler/balance_401.go`：`VerifyAlive` / `VerifyDead` / `VerifyInconclusive`，refresh 做权威求证；alive 不罚、dead 计 session dead、inconclusive 不罚 | **部分覆盖** | 把 401 求证收敛到一个 `VerifySessionByRefresh`；chat 401 与余额探测共用；refresh 成功必须保存轮换后的新 token；inconclusive 不写池状态 | 中；轮换 token 必须落盘，否则会把号弄坏 |
| B-6 活跃上报的 body 形态 | `report.go:93` 发 `billingBase`，事件只含 20 多个字段；scheduler 用 `wb2api-<ms>` / `wb2api-<ms>-rN` 作 conversation/request ID，每号发 `ActivityReportCount`（默认 5）条 | `report.go:252` `ReportChatActivityModel` 发 `chatBase`，用 `session.NewConversationID()` 官方 UUID，body 带设备/包指纹；每号每天 1 条；企业号（`SupportsPersonalGrowth()==false`）直接跳过 | **分叉** | 先做同号 A/B：两通道各发 1 条，回读 streak 与任务进度；确认后再切。切换时一并改 UUID、UA、头和指纹；企业号加跳过；条数是否降为 1 也按实测决定 | 中到高；本地注释称 billingBase 200，但 200 ≠ 计分 |

### B.2 端点与账号资料

| 项 | 本地现状 | 参考实现 | 判定 | 建议动作 | 成本/风险 |
|---|---|---|---|---|---|
| B-7 global 余额 summary / paid / free | Python `tencent.fetch_credits:796` 始终走 CN 的 `get-user-resource` + CN body；Go `client.go:2040` 对 global 也用同一 body 与解析；没有 summary/paid/free | `upstream/billing_summary.go`（`bde6da11`）：`get-user-resource-summary` + `get-user-resource-paid-packages` + `get-user-resource-free-packages`；`flexFloat` 兼容字符串小数；按 `PackageCode` 关联；明细失败时只降级到期批次，不丢总额 | **缺失**（global 余额可能恒 0） | 先改 Python 面板展示，再改 Go 池权重。global 才走三件套，CN 保持现状；summary 给权威 remain/total，paid/free 只补到期；字段可能是字符串，必须宽容解析 | 中；解析兼容与降级策略是关键 |
| B-8 签到活动状态 | 无 | `upstream/checkin_activity.go`（`17d12a5f`）：`POST /billing/meter/checkin-activity-status`；CN `/v2`，global 无前缀优先、404 回落；只读 | **缺失** → ✅ **已同步**（见 A.1.1） | 见 A-6/A-7；CN 查询失败 fail-open，global fail-closed | 低 |
| B-9 礼包状态 | 无 | `upstream/benefit.go`（`5367e78d`、`16f39d26`）：`POST /billing/meter/check-gift-claimed`（**不带 `/v2`**）；`Pending() = active && !claimed && credit_num>0` | **缺失** → ✅ **已同步**（见 A.1.1） | 见 A-1；不要复用 CN `billingMeterPaths`（它只给 `/v2`） | 低 |
| B-10 国际版注册 / 地区 / trial | Python `tencent.py:1545` `registration_status`、`:1578` `submit_region`、`:1664` `claim_trial`，并已调 `get-country-code` | `upstream/global_register.go`：注册状态 + `get-user-area-info` 当前地区 + `console/login/account` 提交地区 + `ide/trial` 领 trial；响应可能是双层 JSON 字符串 | **基本覆盖（Python）** | 不搬 Go；如需面板回显「当前地区」，补 `get-user-area-info` 只读调用；地区选择仍由用户决定 | 低；隐私/地区合规 |
| B-11 账号昵称同步 | ~~无 `/console/account` 调用；昵称来自导入文件~~ **已覆盖（`8b1f7cc5`）**：`tencent.fetch_account_profile` 走 `GET {web_base}/console/account`（Bearer + `x-client-platform: web`），只解析 `nickname` / `uid`，uid 不一致报错；`profilesync.sync_nicknames` 只在手动刷新收尾触发（`WB_PROFILE_CONCURRENCY` 默认 3），单号失败静默；`wb2api.set_account_nickname` 只改 `account.nickname`，未变化不写盘 | `upstream/profile.go`（`04005ba2`，issue #94）：`GET {webBase}/console/account`，Bearer + `x-client-platform: web`；只解析 `nickname` 与 `uid`，手机号等字段不解析、不落日志、不透传；仅手动刷新触发 | **已覆盖** | — | 低 |
| B-12 桌面端 / 外观 | Python 有桌面事件链与 skin 事件，但没有真实 `appearance/set`；Go 无 | `upstream/desktop.go`（`5677928d`、`ee1c80d8`）：`desktopReport` + `SetAppearanceTheme`（`POST /v2/user-asset/appearance/set`，`kind:"theme"` + `resource_key`） | **部分覆盖 / 分叉** | 先补 A-12 的真实 apply；事件链与指纹按任务完成率再决定是否全量对齐 | 低到中 |
| B-13 小程序埋点 / 任务 | Python `school_open_day_2026.py` + `task_runner.py` 已覆盖小程序 `X-Client-Platform: miniprogram`、`chat_request_send` + `activityId`、小程序任务 | `upstream/mp_events.go`、`upstream/tasks.go` | **已覆盖（架构不同）** | 不搬；只补 Python 调度与锁 | 低 |

### B.3 模型目录、档位与观测

| 项 | 本地现状 | 参考实现 | 判定 | 建议动作 | 成本/风险 |
|---|---|---|---|---|---|
| B-14 模型 picker 裁剪 | `global_models.go` 已有 v3-config-merge；`client.go:1787` 已按 `agents[cli].models` 过滤企业端点；但没有 `ModelRateLimitCap.lines[].paidId` 合并、没有速度预设/auto 过滤，也没有多 UA 探测 | `upstream/clientpick.go`（`c5ac20fc`）：以默认 agent 的 `models` 为菜单源；`paidId` 并到 `freeId` 行不单列；`fast-model` / `balanced-model` / `deep-model` 预设保留；`auto` / `auto-chat` 不画成菜单行；没有 agents 时不裁剪 | **部分覆盖** | 在 `/v1/models` 输出前套 picker；只在 agents 存在时裁剪；不臆造目录里没有的 id；多 UA 探测（`v3ProbeUA` / `v3ProbeUALite`）只在目录明显不全时再加 | 低到中；列表变短需在文档里解释 |
| B-15 思考档位策略 | `effort_catalog.go` 有静态兜底表；`payload.go` 会把不支持的 effort 改到最近档；`thinking.go` 负责 DeepSeek 思维注入；没有网关策略层 | `upstream/effort_policy.go`（`1792ef1f`、`24b8f398`）：`Enabled` / `ClientPriority` / `OverrideScope=level\|all`；`default_effort=max` 取模型最高支持档；面板可配置 | **部分覆盖（缺策略层）** | 加 config 与 `SetEffortPolicy`；复用现有 catalog；默认关闭，保持现状；补客户端优先/网关优先/level/all 的测试矩阵。策略层落地时一并做 `/v1/models` 的声明改写（`can_disable_thinking` + `off` 档位 + 改写默认档），见 `upstream-sync-baseline-gaps.md` 的 **G-P1-17** | 中；会改写用户意图，默认必须保守 |
| B-16 分段耗时观测 | ~~`server/logging.go` 只有 TTFB（首 data 帧），把选号、准备、建连、上游首字节混在一起~~ **已覆盖（`3353cd8f`）**：新增 `upstream/timing.go`（`ChatTiming{Prep,Do}`，`ChatStreamContext` 的可选 nil 出参），流水行追加 ` prep=…ms do=…ms`，只在本跳真测量过时输出；非流式/未走到上游的旧行格式不变 | `upstream/timing.go`（`75576b8b`）：`Prep`（本地准备）/ `Do`（上游往返）分段；记录客户端请求档位与实际生效档位；纯观测，不参与判定 | **部分覆盖（档位列未取）** | prep/do 已落；`requested_effort` / `effort` 两列留到 B-15 档位策略层（`normalizeReasoningEffort` 当前只回写 body、不返回降级结果，要先改返回值或旁路） | 低 |
| B-17 模型忙闲观测 / `/v2/chat/busy` | 无上游客户端；本地对外也没有 `/v2/chat/busy` 路由（主清单 M-P1-4 建议本地按池状态算） | `upstream/modelbusy.go`（`2737aed3`）：`POST /v2/chat/busy`，单次最多 50 个模型，`busy_level=idle\|normal\|busy\|congested\|unavailable\|unknown`；unknown 不当不可用；不参与选号 | **缺失（观测/兼容）** | 二选一：做本地池状态版 `/v2/chat/busy`（M-P1-4），或只做面板观测。不要拿它当选号依据 | 低到中 |
| B-18 模型目录 UA 探测 | 本地 v3 探测用默认 UA | `headers.go` `v3ProbeUA` / `v3ProbeUALite` / `rpcUAFor` / `uaBrandFor`：按路径分 UA 族，v3 用 IDE UA 拿更全目录 | **弱化** | 只有在确认目录缺模型时再加；不要把所有路径的 UA 混成一个 | 低到中 |

### B.4 出站头与指纹

| 项 | 本地现状 | 参考实现 | 判定 | 建议动作 | 成本/风险 |
|---|---|---|---|---|---|
| B-19 客户端版本 / CLI 版本 | ~~`headers.go` 默认 `5.5.4` / `2.137.1`，不分 realm~~ **已对齐（2026-11-18）**：`defaultClientVersionCN/Global` = `5.11.3` / `5.9.4`，`defaultCliVersionCN/Global` = `2.176.0` / `2.165.0`，按 `a.IsGlobal()` 取值，config 仍可覆盖；Python `realm.py` 同口径，登录授权 `version` 也跟到 5.11.3 | `headers.go:33-38`（5.11.3 分发包口径）：CN `5.11.3` / CLI `2.176.0`、global `5.9.4` / CLI `2.165.0` | **已覆盖（D-12）** | — | — |
| B-20 UA 品牌段 | `defaultWorkBuddyUAFor` / `rpcUAFor` 已按 realm 取品牌段（global slug `workbuddy-ai`）；billing UA 仍为 `WorkBuddy/<ver>`；v3 探测仍走 `CommonHeaders` | `defaultWorkBuddyUAFor` 首段恒 `WorkBuddy`，第二段 global 用 slug `workbuddy-ai`；billing UA 用 `axios/1.16.1`；另有 `rpcUAFor` / `v3ProbeUA` 分族 | **部分覆盖** | 品牌段与 RPC/chat 分族已落地；billing UA 改 `axios/1.16.1` 与 `v3ProbeUA` 两段式未取（前者要连同 billing 全部头组复核，后者属 B-18「弱化」项），待独立批次 | 中；品牌段错曾触发 11140，需真实抓包复核 |
| B-21 出站头集合 | 本地有 Origin/Referer、Accept-Language、X-Requested-With、X-CodeBuddy-Request、X-Machine-ID、X-Session-ID 全路径发送；缺 `b3`/`baggage`/`traceparent`/`X-Agent-Intent`/`X-Agent-Runtime`/`X-Agent-Type`/`X-Id-Source`/`X-Userinfo`/`X-Private-Data`/`X-Stainless-*`/`Accept-Encoding`/`Connection`/`acp-connection-id` | `headers.go`（`8f7366f2`、`d9b92b2d`、`bde6da11`、`ee1c80d8`、`8ecf115a`、`847deb10`、`5677928d`）：RPC 链不发 Origin/Referer/Accept-Language/XRW；`X-CodeBuddy-Request` 只 chat 带；`X-Machine-ID`/`X-Session-ID` 从头发移除、设备标识改放 report body；`Accept-Encoding` 四段声明并自行解压；身份头按账号形态条件发送；chat 补 b3/baggage/traceparent 与 SDK 的 `X-Stainless-*` | **分叉 / 缺口（高风险高收益）** | 不要零散改。先建「官方黄金头集」回归（按 chat/report/refresh/billing/v3 分组），再逐组对齐；先改版本/UA，再改增删头，最后动头顺序/TLS。每一步都用真实抓包验证 | 中到高；头改错会直接影响所有出站请求 |
| B-22 头顺序 / 大小写 / TLS 指纹 | 无 | `headcase.go`、`headorder.go`、`headorder_conn.go`、`tlsfingerprint.go` | **缺失（M-P2-7）** | 先不做；除非有封号证据。HTTP/2 头顺序受库控制，改造成本高 | 高 |
| B-23 sanitize / thinking / tool_pairing 的双向分叉 | 本地有额外特征（`workspace base`、`Tokens prefixed with @` 等）、Kimi enum 补 type、tool result repack / orphan cleanup | 参考仓有 `DeepSeek Harness` 身份特征、`sanitize_brand_scope`、reasoning backfill、DSML、`$ref` 等 | **双向分叉，不是单向缺失** | 逐函数 diff，保留本地已有特征，只补参考新增；不要整文件覆盖。优先补 `sanitize_brand_scope` 与 reasoning backfill（若本地没有） | 中；整段覆盖会丢本地特征 |
| B-24 代理池 / 按账号路由 | 本地已有 `Auth.ProxyName` 与按账号 transport；没有池级代理轮换 | `proxy.go` + `56bef12d` 的代理池与按账号路由 | **部分覆盖（非协议）** | 多出口是刚需时再评估池级轮换；否则不做 | 中 |

### B.5 建议实施顺序

1. **零风险观测/修正**：B-2 body 字段、B-3 `$ref`、B-4 usage 别名、B-16 分段耗时、B-11 昵称手动同步。
2. **账号健康**：B-5 401 三态、B-7 global 余额、B-8 签到状态、B-9 礼包状态。
3. **兼容与体验**：B-14 picker、B-15 effort policy、B-17 busy。
4. **高风险协议层**：B-1 DSML、B-21 头/UA 黄金头集、B-22 头顺序/TLS。
5. **已覆盖，不要重复做**：B-10 国际版注册（Python 已有）、B-12 桌面事件链（Python 已有主体，只缺 apply）、B-13 小程序任务（Python 已有）。

#### B.5.1 取舍：协议层里哪些真值得做

判断口径比成长任务多一条——除了「有没有收益」，还要看**改错了会不会影响全部请求**。
协议层的改动分三类：纯函数（最安全）、错误分类与状态（影响单请求）、
出站头与 transport（影响所有请求）。第三类收益是「更像官方客户端」，但没有封号
对比数据，所以一律排到最后。

| 结论 | 条目 | 理由 |
|---|---|---|
| **值得，最优先** | **M-P0-3** | 一个 `data:` 行塞两个 JSON 会让**整轮对话作废**，且报错在读侧、完全查不到。纯函数修复，切不动就原样透传，没有下行风险 |
| **值得，最优先** | **M-P1-6** | 请求级错误解绑粘性 = 「报错一次，前缀缓存就永远热不起来」。一个函数 + 调用点替换，收益是十万到几十万 token 的前缀不用重算 |
| **值得，最优先** | **M-P1-11** | 断流伪装成正常收尾，agent 侧只能人工催。流式收尾加一帧，与 `Aggregate` 对齐即可 |
| **值得** | **M-P1-14** | 身份指令回流会「越滚越频繁」，两条正则就能掐断。风险只在正则写宽 |
| **值得** | **M-P1-8** | 空 text 段是同 body 必失败，补位是纯函数。11151 那半已完成，只需补补位与镜像 |
| **值得** | **M-P1-12** | 11134 高峰期会把整片健康号打进冷却，这是**真实罚号**。依赖 M-P1-6，一起做 |
| **值得** | **M-P1-15** | promo 三字段不做，第三方客户端把限时免费显示成收费。解析 + 输出各一处 |
| **值得** | **M-P2-14** | 一个排序比较函数，修「陈旧备份胜出」导致的 token 失效 |
| **值得** | **M-P1-10** | 高档位思考吃光自己额度，用户看到的是「用着用着中断」。注意只抬上限、不抬目标长度 |
| **值得（Python）** | **M-P1-9** | 落点在 Python 的 anthropic 适配层，Go 侧无 `/v1/messages`。改动小但只影响 Anthropic 客户端（✅ `c718da1b`） |
| **值得但需灰度** | **M-P1-5** | 唯一会**立刻改变账号分配**的一项。修好了前缀缓存命中，改错会短期 miss 上升。必须单独灰度 |
| **值得但需灰度** | **M-P2-12** 第 3 项 | 选号策略同理，缺省保持 `weighted`，只是把选择权交给配置 |
| **中，按需** | **M-P1-7** | 首帧注释帧解决「干等 3~6 秒」，但**并发正确性**要求高——写坏锁会产出交错帧，比干等更糟 |
| **中，按需** | **M-P0-4** | `$wbEncrypted` 是「新版客户端文件读不了」，不修就导不进来。但密码学口径要逐字节对齐，且**回写方向比读方向危险** |
| **中，按需** | **M-P2-13** | 只取护栏 1、4（防半写文件被当成删除）。本地轮询已能用，不做也不会立刻出问题（✅ `6b7be32b`） |
| **中，按需** | **M-P2-10** | 要等两处解析层先做（`modelTiers` + `IsPaidUser`）。收益是少撞 11158 |
| **缓** | **M-P2-16** | 与 B-11 合并做，单独做没有意义 |
| **缓** | **M-P2-17** | 最复杂的一块（帧级拼接 + 工具调用去重 + 预算继承），且与 M-P1-3 是同一套机制。没有真实环境验证不要上线 |
| **不做** | B-1 DSML | 收益明确但误判正文会破坏正常输出；严格判定优先，且必须有开关 |
| **不做** | B-21、B-22 | 出站头集合 / 头顺序 / TLS 指纹：改错影响**全部**出站请求，没有封号证据前不动 |
| **不做** | **M-P2-18** | pprof 不是协议能力，无 profiling 需求不必开 |
| **不做** | **M-P2-19** | 参考仓自己刚 revert 了号池分区，设计还没稳定 |
| **不做** | B-6 切换 | 200 ≠ 计分，必须先同号 A/B 实测 |

> 一句话总结：**协议层值得做的是「纯函数 + 错误分类」那一半**（M-P0-3、M-P1-6、
> M-P1-11、M-P1-8、M-P1-14、M-P1-12、M-P1-15），它们不改 transport、不改流量
> 分布、改错也只影响单个请求。**出站头 / TLS / 续写救援链**这三类一律往后放。
>
> 成长任务值得做的是「确定性少拿积分」那一半（A-5、A-3、A-4、A-1/A-8、
> A-2→M-P0-2），而 A-9/A-14 的 Go 版持久作业、A-16/A-17 的抖动摊开
> 都属于「不直接产生积分」，排最后。

### B.6 不要为了「同步完整」而搬的东西

- `internal/panel/*` 的内嵌面板、`taskjobs.go`、`tasksweep.go` 的 Go 实现：本地是 Next.js + Python，搬过来只会多一套运行时。
- `tlsfingerprint.go`、`headorder*`：收益是「更像官方客户端」，但改错会影响全部出站请求；没有封号证据前不做。
- `tasks.go`、`mp_events.go`：本地 Python 脚本已经覆盖，重写没有收益。
- `webactivity.go` / 10105 自救：本地没有网页活跃腿，单独搬清理逻辑没有触发场景（见主清单 M-P2-8）。

### B.7 基线推进后新增的协议层项（只做索引）

B-1～B-24 同样是按旧基线整理的。`7a48d72e` 之后又筛出 18 项协议层能力，
展开在主体清单里，按「改什么」分组索引如下：

**请求 / 响应体**

| 能力 | M-位置 | 改哪一侧 |
|---|---|---|
| 单个 `data:` 行多 JSON 拆分 | **M-P0-3** | Go `sse.go`（三处解析点）+ 新纯函数 |
| 空 text 段补位 + reasoning 镜像 | **M-P1-8** | Go `payload.go`（11151 那半已完成） |
| `<think:...>` 拆回 thinking 块 | **M-P1-9** | **Python** `platforms/anthropic.py`（Go 无 `/v1/messages`） |
| 输出预算下限 | **M-P1-10** | Go `payload.go` 之后 |
| 上游断流补截断终态 | **M-P1-11** | Go `sse.go` 收尾处（与 `Aggregate` 对齐） |
| 上游注入的身份指令清洗 | **M-P1-14** | Go `sanitize.go` 通用门控 |
| 续写 / 救援链 | **M-P2-17** | Go `server/` 新增 `continue.go` 一类（与 M-P1-3 同一套机制，**最复杂**） |
| 资料接口空昵称判失败 | **M-P2-16** | Go `upstream/profile.go`（与 B-11 合并做） |

**错误分类与会话粘性**

| 能力 | M-位置 | 改哪一侧 |
|---|---|---|
| 请求级错误不解绑粘性 | **M-P1-6** | Go `handler.go`（`failKeepBinding`） |
| 11134 供应商过载不罚号 | **M-P1-12** | Go `client.go` 的 `ErrKind` + `handler.go`（依赖 M-P1-6） |
| 只发 `user_id` 也派生粘性键 | **M-P1-5** | Go `session.go` + `handler.go`（**改流量分布，需灰度**） |

**流式体验**

| 能力 | M-位置 | 改哪一侧 |
|---|---|---|
| 首帧前 SSE 注释帧 | **M-P1-7** | Go `server/` 新增包装 + `sse.go` 加锁 |

**模型目录**

| 能力 | M-位置 | 改哪一侧 |
|---|---|---|
| `/v1/models` 透出 promo 三字段 | **M-P1-15** | Go `ModelInfo` 解析 + `applyModelInfoFields` |
| 免费号事前避让 `exclusive` 模型 | **M-P2-10** | Go `pool/pick.go`（依赖 `modelTiers` + `IsPaidUser` 两处解析） |
| 选号策略可配（`weighted`/`round_robin`/`sequential`） | **M-P2-12** 第 3 项 | Go `pool/pick.go`（**改流量分布，需灰度**） |

**账号文件与目录**

| 能力 | M-位置 | 改哪一侧 |
|---|---|---|
| `$wbEncrypted` 解密 + 回写保持加密 | **M-P0-4** | Go `auth/` **与** Python `tencent.py`（面板导入也读不出 uid） |
| 同 uid 多文件按 mtime 最新胜出 | **M-P2-14** | Go `auth.LoadAuthFiles` + Python `tencent.py` |
| 目录热重载护栏（只取 2 条） | **M-P2-13** | Go `pool/watch.go` |

> 与 B-1～B-24 的关系：B-1（DSML）、B-21/B-22（头集 / 头顺序 / TLS）仍是**未动的
> 高风险项**，本轮新增的 14 项都不碰 transport 与出站头，所以两批可以独立推进——
> 先做 B.7 这批，B-21/B-22 仍按原结论等封号证据。
>
> B-19（版本号偏旧）与 B-20（UA 品牌段）没有新增条目覆盖，仍是独立的一步：
> 改常量、按 realm 分档，风险低，可以和 B.7 一起做。

### B.8 协议层里明确不搬的（本轮新增的补充）

- `internal/proxypool/*`（M-P2-19）：参考仓自己刚 revert 了「号池分区」，
  说明出口归属与选号的耦合方式还没稳定；本地按账号代理已够用。
- `WB2API_PPROF`（M-P2-18）：不是协议能力，且本地没有 profiling 需求；
  真要加必须「独立端口 + 默认关闭」，不要挂主 mux。
- 参考仓 `cache_audit.py`（`24d0b61b`）、`reqlog` / `usage` / `balance` 面板侧
  记录层：本地 Python 面板已有自己的记录链路，不重复建。

---

## 提交索引

> 下表只列**基线之后**的提交（`49fad282` → `7a48d72e`）。附录 A/B 里引用的多数
> 提交早于 `49fad282`，属于「基线之前一直没移植」的能力，未在本表重复；真正移植
> 时同样要在 `docs/reference/workbuddy-panel-ref.txt` 追加提交号并注明「部分同步」。
>
> 表中「处置」列的 `M-` 编号指向本文正文条目。跳过项集中列在表末，原因写在同一行。

| 提交 | 标题 | 处置 |
|---|---|---|
| `7a48d72e` | 免费号事前不派「免费调不通」的模型（`modelTiers accessMode`） | **M-P2-10**，依赖两处解析层 |
| `3d0f293e` | 记下每个出口的归属（国家 / 住宅或机房 / ISP） | **M-P2-19**，暂不移植 |
| `1c007bb0` | 活动路径不带模块段（星巴克这期是 `/portal/activity/tasks`） | **M-P2-11** 的一部分 |
| `0fadf989` | 运营活动批量读进度 + 一键领奖 | **M-P2-11** |
| `8125831d` | 重复签到按回执分四态出文案 | **M-P1-13** |
| `8f9fa3c5` | 清洗上游注入的身份指令 + 去掉全球号「等签到恢复」的错误承诺 | **M-P1-14** |
| `79ba3d62` | 等用户拍板的收尾不再救援；narration 加长度闸门 | **M-P2-17** |
| `92dadae3` | 工具调用标记按完整性分流——截断的补完、完整的别续写 | **M-P2-17** |
| `2b210e92` | 请求级错误不再解绑会话粘性 | **M-P1-6** |
| `8818458b` | `buddyapp_enter_click` 的 `isFirstPage` 改布尔 | **M-P2-15**（一行修复） |
| `baf9155d` | 收尾误救两道闸门 | **M-P2-17** |
| `1adfa520` | 签到「请稍后重试」10/40 分钟后自动补签 | **M-P0-2** |
| `73667400` | 订阅里 `proxies` 的流式数组不再被静默丢掉 | **M-P2-19**，暂不移植 |
| `d011fc84` | `dayAt` 用当日 00:00 采样（修测试漂移） | 跳过：参考仓自己的测试修复 |
| `8df99ac3` | 等上游首帧期间补 SSE 注释帧 | **M-P1-7** |
| `cf2b80f9` | 到期窗口锚到日界（修测试漂移） | 跳过：参考仓自己的测试修复 |
| `4f6adc0e` | 轮询热重载在 `reload_delete_confirm>1` 时永不删号 | **M-P2-13**（护栏 2 的 bugfix） |
| `b64773e8` | `/v1/models` 透出 `promo_factor` / `promo_credits` / `promo_label` | **M-P1-15** |
| `849d3381` | `klauspost/compress` 升级（GO-2026-6865） | 跳过：本地无该依赖 |
| `cfac3703` | 面板单选框被全局 100% 宽撑开 | 跳过：面板 UI |
| `e8df35b6` | 正文里写成文本的工具调用（DSML）不再触发续写 | **M-P2-17**（闸门之一） |
| `cfef70da` | 国际版到期批次按 `(PackageCode, 计量周期)` 聚合 | 见 G-P1 的 global 余额三件套（M-B-7） |
| `2e30d7d3` | 扩大「说一句就停」的救援覆盖 | **M-P2-17** |
| `c54c5176` | 账号增删/登录落盘与目录热重载真正串行化 | **M-P2-13**（本地跨进程，只取护栏 1/4） |
| `9e5c2cda` | 账号目录热重载 + 更新代理/镜像/失败归因 | **M-P2-13**；更新器部分跳过（见 G-P2-6） |
| `afb5f224` | 一个 `data` 行里塞了多个 JSON 时拆分 | **M-P0-3** |
| `910d8517` | 安全续写的正文上限 240B → 2000B | **M-P2-17** |
| `d7ffe424` | 「缺函数名」告警不再把已发出的工具调用算进去 | 跳过：依赖参考仓的 `/v1/responses` 适配层 |
| `65e644eb` | 撤销号池分区 | 跳过：revert，参考仓自己在调整 |
| `592fb01a` | 额度窗口探针、号池分区、代理订阅导入 | **M-P2-19**，暂不移植 |
| `bfdba519` | 直连传输层失败记到出口，不再按轮转逐号记连败 | **M-P2-19**，暂不移植 |
| `18a67761` | 运行日志落盘+导出、上游劣化滑窗告警、选号策略可配 | **M-P2-12** |
| `4bdbd607` | narration/toolonly 记录尾部片段与续写结果 | **M-P2-17**（观测部分） |
| `1037397c` | 工具轮里「说一句就停」时试续一次 | **M-P2-17** |
| `44bc0595` | 工具调用缺函数名被丢弃时留 WARN | 跳过：同 `d7ffe424` |
| `c5ce29b1` | 账号导入支持多文件，选中先预览 | 跳过：面板 UI |
| `d78131ba` | 资料接口空昵称不再静默成功，并兼容顶层平铺响应 | **M-P2-16**（与 M-B-11 合并做，✅ `8b1f7cc5`） |
| `c2003af1` | 正文停在预告句上就收尾时续写一次 | **M-P2-17** |
| `24d0b61b` | `cache_audit.py` —— 按输入档位审计前缀缓存 | 跳过：参考仓的运维脚本 |
| `07f8ae03` | 思考完直接收尾时也救援一次 | **M-P2-17** |
| `f987bacc` | 出站补位空 text 段 + 11151 归请求级；Kimi/GLM 补 reasoning 镜像 | **M-P1-8**（11151 那半本地已完成） |
| `cd884503` | 导入时信封的值是对象时别把信封名当 uid | 跳过：面板导入细节，随 M-P0-4 一起看 |
| `585ae7f2` | 导入兼容 cockpit 详情导出的嵌套/驼峰/字典形态 | 跳过：面板 UI |
| `d165e6e1` | 只发 `user_id` 的客户端也按内容派生键粘账号 | **M-P1-5** |
| `478d2aa8` | 抓「声明了工具却只说一句就收尾」的真实样本 | 跳过：诊断开关，参考仓专用 |
| `7028676c` | 构建产物不进仓库 | 跳过：仓库卫生 |
| `877324fe` | `thinking.default_effort` 缺省值统一到 `DefaultGatewayEffort` | **M-P2-17** 的前置（默认档统一） |
| `6e7fe628` | 客户端额度 ≥ 32k 时按长文续接 | **M-P2-17** |
| `771c887f` | 上游漏进正文的 `<think:SUF>` 拆回 thinking 块 | **M-P1-9** |
| `89c9b7d9` | 流式透传只在缓冲读空时 flush | 跳过：性能优化，本地 flush 语义不同（逐帧 flush 是有意的） |
| `4b0a3b46` | 请求体只解析一次（零分配扫描） | 跳过：性能优化，收益在参考仓的体量下才明显 |
| `fe51fd66` | 请求体预处理的指纹预检去掉 RE2 大小写折叠 | 跳过：同 `4b0a3b46` |
| `b42712c5` | `WB2API_PPROF` 打开独立 pprof 监听 | **M-P2-18** |
| `29db8786` | 续写闸门从「最多 3 段」改成「累计输出上限」 | **M-P2-17** |
| `34a3ae67` | 抬过额度的请求在 `length` 处自动续接 | **M-P1-10** / **M-P2-17** |
| `e54c6e07` | 续写/救援段继承输出预算下限 | **M-P2-17** |
| `2b9b7736` | 输出预算下限 | **M-P1-10** |
| `12d9ea6b` | AutoBot chore：参考仓库清单加回一个仓库 | 跳过 |
| `1df3b836` | 示例配置的 `default_effort` 断言跟随 `high` | **M-P2-17** 的前置 |
| `ffca1daf` | 默认档位改用 `high`、只有思考没正文改为 `failed` | **M-P2-17** 的前置；默认档本地已是 `high`（`thinking.go:32`） |
| `562d0d88` | 思考吃光预算时也自动续写 | **M-P2-17** |
| `84a48d9e` | 上游断流补截断终态 | **M-P1-11** |
| `72978243` | 上游错误 WARN 的 body 截断 200 → 512 | 低优先：本地 `client.go` 的 `truncate(raw, 200)` 有 3 处，改大即可 |
| `b674f71a` | 模型可用性按 `model_eff` 的裸名形态命中 | 跳过：面板 + reqlog，本地无该层 |
| `efe64fd2` | `model_eff` 按线协议原值记录 | 跳过：同 `b674f71a` |
| `1b3361a5` | 清除筛选没清掉记住的状态偏好 | 跳过：面板 UI |
| `69248a63` | 配置页两处错位 | 跳过：面板 UI |
| `4f37ffab` | 统一按钮与下拉的尺寸、模型表内距 | 跳过：面板 UI |
| `48306862` | 11134 供应商过载不再罚号/换号，并保留会话粘性 | **M-P1-12** |
| `6671b8d7` | 请求记录全链路区分降级前后模型 | 跳过：面板 + reqlog |
| `97d3f259` | 回写只封「读入时确实加密」的字段；同一 uid 多文件时最新凭证胜出 | **M-P0-4** + **M-P2-14** |
| `c7cc2167` | 支持新版桌面端的 `$wbEncrypted` auth 文件 | **M-P0-4** |
| `e4e6f5ce` | 兜底 system 只写行为约定，不再声明身份 | 跳过：本地 `prompt` 包已有自己的口径，与 `8f9fa3c5` 不同源 |
| `35228b36` | 响应头禁搜索引擎收录 | 跳过：面板 UI |
| `2b7ac6de` | 官方凭据夹具里的真机 uin 一并脱敏 | 跳过：testdata 卫生 |
| `e5bf2c56` | 脱敏真机凭证与第三方路径 | 跳过：testdata 卫生 |
| `29d98794` | `/v1/search` 卡片改写为等价检索链接 | **P2-2**，等有 search 端点再说 |
| `f6335ce8` | 余额趋势时间筛选器与刷新按钮补事件绑定 | **P2-5**，面板需自研 |
| `df988aae` | README 补 Windows 常驻运行章节 | **P2-9**，按需并入 watchdog 文档 |
| `b494426a` | 入站请求体上限 + 11140 风控连坐保护 | **已同步一半**：上限见 G-P0-2 ✅；连坐保护仍待做（M-P0-1） |
| `c6f953a7` | 慢上传可见性 + 在途名额释放回归 | **已同步一半**：慢上传 WARN 随 G-P0-2 ✅；名额释放回归仍待做（M-P2-6） |
| `e36ad073` | 覆盖已有凭据前先求证新凭据还活着 | **P1-1** |
| `4fb7cb42` | 盲盒消费 + 10105 活跃会话自救 | **P1-2**（盲盒）；10105 见 P2-8 |
| `0afd8ae4` | AutoBot chore | 跳过 |
| `e466d543` | AutoBot chore | 跳过 |
| `29e4701f` | AutoBot chore | 跳过 |

> **合并提交**（`c33799da`、`cf16478d`、`a439202a`、`cffb0389`、`5702ab65`、
> `1aa917d4`、`865f7779`、`d580c95b`、`ee5ae705`）不单列：其内容已由对应的
> 非 merge 提交覆盖。

> 这张表只覆盖基线之后的 76 个非 merge 提交。第一批实际动到的另外 7 个提交
> （`4356a346`、`1e7a693b`、`16f83d75`、`025cc107`、`764293b8`、`b7297e5c`、
> `5ce1a2f4`）都**早于** `49fad282`，属于「基线之前」的缺口，已在
> `docs/reference/workbuddy-panel-ref.txt` 与
> [upstream-sync-baseline-gaps.md](upstream-sync-baseline-gaps.md) 的同步状态表里
> 记录。反过来说，上表里 `b494426a` / `c6f953a7` 虽然在这里，能力却归
> baseline-gaps 的 G-P0-2——判定依据是「本地缺不缺」，不是「提交早不早」。

## 维护方式

1. 真正移植某一项后，在 `docs/reference/workbuddy-panel-ref.txt` 追加对应提交号，
   并在提交信息里写清「来源仓库 + 提交号 + 只取了哪部分」；
2. 如果只移植了一个提交里的一部分（例如 `b494426a` 只取连坐保护），
   在 ref 文件里注明「部分同步」，避免下次误以为整提交已合入；
3. 本清单是**分析结果**，不是承诺：优先级会随线上问题变化，实施前再核对
   参考仓当时的最新实现。
4. **本文只收「基线之后」的新提交**。基线之前一直没移植的能力（`safefile`、
   Go 侧 body limit / 超时、CST 日界、`reserve_credits`、`account_share`、
   `model_fallback`、6020/6021、`/v1/capacity`、Go `/metrics`、`budget`、
   modelview/toggle/plan 等）见
   [upstream-sync-baseline-gaps.md](upstream-sync-baseline-gaps.md)，
   两份清单同一项只在一处展开。其中前四项与 `keepalive_refresh_window`、
   Go 侧 hidden 过滤**已于 2026-11 第一批落地**，状态见那份文档的「同步状态」表。
5. **2026-11 低风险批**：本文「一页摘要」里前 9 项已按本地风格**全部**逐项重写
   落地（M-P1-12 也提前并入，依赖的 `failKeepBinding` 已就绪）。这批都不改流量
   分布、不引入依赖、不动 transport，`docs/reference/workbuddy-panel-ref.txt` 里单独成段。
   下一批（`reserve_credits` → `model_fallback` → 6020/6021 →
   `account_priority`/`account_share` → `balance_window`）会改流量分布，必须灰度，
   与这批不是同一批。

## 附录 C：`7a48d72e` 之后的提交（2026-11-14 扫）

这一节只覆盖参考仓 `7a48d72e` → `10d01b48` 之间的 **8 个非 merge 提交**（另有
3 个 merge，内容已被非 merge 覆盖，不单列）。判断口径同附录 A/B：看**本地缺不缺**，
不看提交早不早。

### C.1 逐项判定

| 提交 | 标题 | 判定 | 落地状态 |
|---|---|---|---|
| `320f5d4d` | 授权链接补 `version` 与 `loginSessionId` | **值得（P1）** | ✅ 已同步（Python 登录链） |
| `0e863d83` | 国际版也补 `version=5.9.4`；`loginSessionId` 只给 CN | **值得（P1）** | ✅ 已同步 |
| `10d01b48` | `cmd/login` 的「不该带 version」断言跟随真机 | 测试跟随 | ✅ 随 P1 同口径（Python 侧无对应断言） |
| `fa4d62ce` | `/v1/messages` 转发 `output_config.format` 为 `response_format` | **值得（P2）** | ✅ 已同步（Python `anthropic.py`） |
| `b957e32b` | 6020/6021 带 `retry_after` 时网关内先等一轮 | **值得（P3），暂缓** | ⏸ 未做，见 C.3 |
| `ff398789` | 余额趋势折线/柱状图对失效号用灰线 | 跳过 | — |
| `1a294b73` | merge PR #215（同上） | 跳过 | — |
| `1ad68a0e` | 日柱图共用色板 + 补回 `models.allowed` 断言 | 跳过 | — |
| `eecc7299` | 手写二维码编码器补到 v9 | 跳过 | — |

### C.2 已同步两项的落点与取舍

**C-1 登录授权链接（`320f5d4d` + `0e863d83`）**

参考仓改的是 `internal/loginsite/loginsite.go` 的 `DecorateAuthURL` 与 `Site.Version`；
本地登录链在 Python（`server/services/tencent.py:start_login`），所以按语义重写在
`server/services/realm.py`：

| 项 | 真机口径 | 本地落点 |
|---|---|---|
| `version` | CN `5.11.3` / GL `5.9.4` | `LOGIN_VERSION_CN` / `LOGIN_VERSION_GLOBAL`、`login_version()` |
| `loginSessionId` | **只 CN**（官方 `platform!=='workbuddy'` 直接 return） | `login_session_id()`，GL 返回空串 |
| `?platform=` | CN `workbuddy` / GL `workbuddy-ai` | `login_platform()` |

三处有意取舍：

1. **不复用 `client_version()`**。那个是业务 UA 的版本段（按 realm 默认 CN `5.11.3` /
   GL `5.9.4`，可被 `upstream.client_version` 覆盖），而登录 `version` 进的是授权页自己
   的风控判定，真机取值与业务 UA 不是同一个数字（两端恰好都跟着各自分发包版本走）。
   两者解耦，各自有自己的出处。
2. **不覆盖服务端已给的参数**。上游若自己带上 `version`，以它为准——错值比缺值更
   容易被判异常。
3. **`?platform=` 一并改**。参考仓那处改动在更早的 `96b816da`（已记录在
   `upstream-sync-baseline-gaps.md` 的 P2-4）；只补 `version` 而留着 `platform=CLI`
   是半对齐状态，反而更不像真机。本批把这两半一起收口。

**未做：Go 侧 `cmd/login`**。它还停在 `platform=CLI` + `CodeBuddy/2.63.2` UA +
无 `x-domain`/哨兵头（P2-4 整条）。只补 `version` 会让它更自相矛盾；要动就按 P2-4
一次性对齐三端点头族与 UA，不在本批范围。

**C-2 Anthropic 结构化输出（`fa4d62ce`）**

参考仓改 `internal/server/messages.go`（它有自己的 Go `/v1/messages`）；本地
`/v1/messages` 在 Python `server/routers/anthropic.py`，所以只搬**语义**：

- 新增 `_response_format()`：`output_config.format{type:"json_schema", schema}` →
  `response_format{type:"json_schema", json_schema:{name:"response", strict:true, schema}}`；
- 只认 `type == "json_schema"` 且 `schema` 是对象；其它形态一律不写字段（宁可
  不约束，也不发上游看不懂的 `response_format` 把请求打成 400）；
- 与 `output_config.effort` 并存，互不覆盖。

### C.3 跳过与暂缓的理由

- **`b957e32b`（6020/6021 网关内等一轮）**：参考仓那半个提交依赖它自己的
  `headkeepalive.go`（已提交响应头后改写成 `rate_limit_error` + `statusCode=429`
  的 error 帧）。本地 Go 侧**没有** headkeepalive（M-P1-7 仍未做），所以「已提交
  响应头」那条路径无落点；剩下的「等一轮 + `features.busy_retry` /
  `busy_wait_seconds`」可以单独做，但要先确认把本地 `RetryAfter>0` 直接 `break`
  的行为（`upstream/internal/server/handler.go:1156`）改掉之后，客户端侧的超时
  预算够不够。**留待与 M-P1-7 一起评估**，不单独引入一个只有半边语义的开关。
- **`ff398789` / `1a294b73` / `1ad68a0e`（余额趋势灰线、色板口径、示例配置断言）**：
  改的是参考仓**内嵌面板**（`internal/panel/app.js`）与它自己的示例配置断言。
  本地面板是 Next.js，没有「按账号的余额曲线」视图（只有收支发散图），没有落点；
  本地 `config.example.json` 也没有 `models.allowed` 这个键。
- **`eecc7299`（二维码补到 v9）**：参考仓是手写编码器，CN 链接加了
  `loginSessionId` 后从 107B 涨到 158B 越过 v6 上限 134B。本地用 `qrcode.react`
  （`web/components/common/accounts/AddAccountDialog.tsx`），没有长度上限问题。
  但**要注意**：本批给 CN 链接补了 `loginSessionId`，链接同样变长——已验证
  `qrcode.react` 会按内容自动选版本，不需要额外处理。

## 附录 D：`10d01b48` 之后的提交（2026-11-16 扫，已逐项评估）

### D.1 范围与口径

参考仓范围 `10d01b48..c4b53cd`（2026-11-13 → 2026-11-16，`misakano/main` 当前 HEAD
是 `c4b53cd`），共 **69 个提交 = 54 个非 merge + 15 个 merge**（merge 的内容已被
非 merge 覆盖，不单列）。

2026-11-15 首次扫到 `7dcae8ed` 时（40 个非 merge）只做了初筛；本轮把范围补到当前
HEAD，并对着本地代码**逐项**判过一遍——下面 54 行每一行都是独立判定，不是「待评估
清单」。**判定只回答「本地缺不缺」**，不看提交早晚。

判定用六档：

| 判定 | 含义 | 位置 |
|---|---|---|
| **值得** | 本地有真实缺口、改动小、风险低，本轮可做 | D.3 |
| **值得·排期** | 是新功能（要动面板 / 数据模型 / 任务链），不塞进小修批次 | D.4 |
| **需确认** | 与本地既有口径冲突，或依赖尚未移植的层，要先定取舍 | D.5 |
| **随项** | 是某个**尚未移植**的 M-P* 项的一部分，实现那项时一并采纳 | D.6 |
| **已覆盖** | 本地已有等价能力或更严判据，不需要动作 | D.7 |
| **不适用** | 参考仓独有运行时（内嵌面板 / continue / toolonly / headkeepalive /
  3D / videos / narration / proxypool / windowprobe / upstreamhealth 等） | D.8 |

判「不适用」的本地事实前提（2026-11-16 核对，`upstream/internal/` 下确实没有）：
`server/restrict.go`、`server/continue.go`、`server/toolonly.go`、
`server/headkeepalive.go`、`server/upstreamhealth.go`、`upstream/output_budget.go`、
`upstream/webagent.go`、`upstream/billing_summary.go`、`upstream/campaign.go`、
`upstream/responses.go`、`upstream/desktop.go`、`upstream/checkin_receipt.go`、
`pool/strategy.go`、`proxypool/`、`auth/wbencrypted.go`、`scheduler/windowprobe.go`；
本地面板是 Next.js + Python，参考仓的 `internal/panel/` 没有对应文件。

### D.2 逐项判定（54 个非 merge）

| 提交 | 标题（简） | 判定 | 本地落点 / 理由 |
|---|---|---|---|
| `1414e9f7` | LoadDir 只给同 uid 胜出的文件回填 realm | **值得** | `auth.LoadDir` 仍对落败文件 `SaveAtomic`，刷新 mtime 后胜负来回翻（D-3） |
| `3bab4f8c` | 窗口探针对齐选号闸门 | 不适用 | 本地无 `windowprobe` / 选号窗口探针 |
| `8622073e` | 加密 auth 回写保持加密 | 随项 | M-P0-4 未移植（无 `wbencrypted.go`） |
| `6a3a58c0` | `IsPaidUser` 缺失不等于免费号 | 不适用 | 无 `billing_summary.go`；M-P2-10 一并 |
| `6be18704` | 导入覆盖前求证：有界并发 + 总时限 | 随项 | M-P1-1 未移植；本地 `upload_accounts` 覆盖前不验活 |
| `5d04ad21` | Clash 订阅导入 tls / 嵌套 / 注释 | 不适用 | 本地无 Clash 导入入口 |
| `1f67b377` | toolonly 续写裁决前不漏字节 | 不适用 | 无 toolonly / continue |
| `69b3a1e9` | 登录后「是否新号」在入池前判断 | 不适用 | 本地后台任务是全局排程（`taskrun._claim_loop` 跑 ALL），不按号启动 |
| `8a39572f` | 补签按账号错开 + 手动/排程去重 | **值得** | `scheduler/checkin_retry.go` 无 `retryMu` 去重、无按号间隔（D-2） |
| `a7983640` | 空 text 段逐字节补位 | **值得** | `empty_text_part.go` 仍是嗅探 + 整段 `json.Marshal` 重写（D-5） |
| `084176e4` | 截断终态不补在 error 帧 / `[DONE]` 之后 | **值得** | `sse.go` 无 `errorSent`，error 帧计入 `validFrames`（D-7） |
| `e4f7edae` | 模型可用性按事件所属域匹配裸名 | 已覆盖 | `request_logs.realm` 已有，gateway `_record` 落 `used_realm`（D.7） |
| `1e1ee4db` | 活跃会话上限按业务码 10105 判 | 不适用 | 无 webagent |
| `47cc7e22` | 热重载不清空整池、不覆盖刚刷新的令牌 | **值得** | `pool.watch` 空目录会 `SyncToDir` 删整池；`upsertLocked` 换指针（D-4） |
| `798458f8` | 已交付出图的回合不算「只有思考」 | 不适用 | 无 Go `responses.go`；Python `responses.py` 无该判据 |
| `a98ab36c` | 缓冲读空判据跳过帧分隔空行 | 不适用 | 本地逐帧 flush，没有「缓冲读空才 flush」这套优化 |
| `767056cc` | 身份指令改写作用域 / 带点身份名 | **值得** | `sanitize.go` 把身份词挂进通用特征门控，句尾断在第一个点（D-6） |
| `03a50ce0` | `code=0` 的失败回执不再判成已签到 | **值得** | Go `alreadyCheckinRule` 与 Python `is_already_checkin_message` 同一误判（D-1） |
| `2603cbff` | 出口画像经该代理查询 | 已覆盖 | `server/routers/proxies.py` 已有「经线路探测出口 IP」 |
| `56f76319` | 已领取的任务不再算「已达标待领」 | 已覆盖 | `task_runner.process_task` 先按 `accept_status=claimed` 跳过 |
| `93bbef3d` | 活动领奖护栏（账号/互斥/限速/断开即停） | 不适用 | 本地无 Go campaign 页；可借的护栏思路记在 D.8 |
| `9ba108fb` | 首帧心跳改为上游回 200 之后 | 不适用 | 无 headkeepalive |
| `0befb2b0` | 粘帧 error 触发首帧否决 + 聚合同样拆帧 | 已覆盖 | `Aggregate` 已按 `splitConcatenatedJSON` 拆帧；首帧否决本地没有 |
| `67386ae5` | 到期日推算标记不丢、告警按号限频 | 不适用 | 无 `billing_summary.go` |
| `bc8e1417` | `request_archive_max_mb<=0` 的回落 | 不适用 | 本地无该配置项 |
| `ee74f54c` | 运行日志落盘移出 log 输出路径 | 不适用 | 参考仓内嵌面板的日志方案 |
| `3fd3680a` | `/v1/search` 丢弃条目只扣丢弃数 | 不适用 | 本地 `/v1/tools/search` 纯透传，不丢条目 |
| `afda7e9c` | 选号策略不再每次把池置脏 | 不适用 | 本地无 `scheduling` 游标 |
| `b4012ceb` | 续写闸门按限额区分 | 不适用 | 无 continue |
| `b60f1c0b` | 输出预算下限按目录 `maxOutputTokens` 封顶 | 随项 | M-P1-10 未移植 |
| `2d03e4bd` | 上游劣化滑窗改固定桶计数 | 不适用 | 无 `upstreamhealth`；`degrade.go` 是降级状态机，不是滑窗 |
| `def074c5` | 续写 / 救援每段都记账 | 不适用 | 无 continue |
| `d3edea90` | 11140 判据收紧、首帧同样停手、按域 | 随项 | M-P0-1 未移植 |
| `ab679742` | 记账合计按段合并 | 不适用 | 无分段续写 |
| `629390de` | 6020 排队等待不提前写注释帧 | 不适用 | 本地 6020 直接 429 + `Retry-After` 透出，无 headkeepalive |
| `557b3d55` | 混元 3D 端点 + MCP 工具 | 不适用 | 本地无 videos / 3D |
| `d700ec56` | 派生粘性键掺入调用方 `user_id` | 随项 | M-P1-5；本地 `StickyFallbackKey` 对带 `user_id` 的 body 直接返回空串 |
| `de24d38f` | 连坐阈值随池缩放、暂停指数退避 | 随项 | M-P0-1 |
| `d2628962` | 领奖后回读 `claimed_at` 才算入账 | 已覆盖 | `task_runner._claim_parse` 回执缺奖励字段时回读确认，读不到不计入账 |
| `7dcae8ed` | 平静期后连坐 streak 真的清零 | 随项 | M-P0-1 |
| `8519ea26` | 模型规则（按号批量 deny / allow） | **值得·排期** | 与 `modelpolicy.py` 的全局隐藏不重合；是独立新功能（D-8） |
| `89cdfe71` | 句号收尾的「我继续」不算最终答复 | 不适用 | 无 narration |
| `0a2a55fb` | 合并默认 + mp 任务列表 | **值得·排期** | 本地 `Library_read` 只在默认列表找，miss 即判「任务不存在」（D-9） |
| `1166967d` | 回填用例改用相对日期 | 不适用 | 参考仓 Go 测试 |
| `74456c87` | 模型规则 review 补充（读锁/README/400） | **值得·排期** | 随 `8519ea26`（D-8） |
| `d2708ca6` | `/v1/search` 多卡片占位链接互不相同 | 不适用 | 本地纯透传 |
| `2fa6876e` | 指纹版本跟 5.11.3 分发包 | **已落地（D-12）** | 版本常量按 realm 分档 + desktop 三元组 + Python 登录 version 一起改 |
| `e069e65c` | 官方头对拍门禁按形态比版本号 | 不适用 | 参考仓 CI |
| `eca5f30b` | 积分语义分离：`credits` 可用 / `credits_raw` 快照 | **需确认** | 本地 `balance_realm` 明确「全池相加、不分停用」（D-11） |
| `452643bb` | logstore 用例改相对日期 | 不适用 | 参考仓 Go 测试 |
| `bd595648` | narration 长度闸门只拦标点型悬停 | 不适用 | 无 narration |
| `f5d08c04` | 禁用号冻结积分快照放进额度 tooltip | **需确认** | 随 D-11（语义依赖 `credits_raw`）；本地无该 tooltip |
| `09189a53` | narration 按末句判「等用户回话」 | 不适用 | 无 narration |
| `c4b53cd8` | `/v1/videos` 也进请求台账 | 不适用 | 无 videos |

按判定汇总：**值得 7**（`03a50ce0`、`8a39572f`、`1414e9f7`、`767056cc`、`a7983640`、
`47cc7e22`、`084176e4`）、**值得·排期 3**、**需确认 3**、**随项 7**、**已覆盖 5**、
**不适用 29**。

### D.3 值得做（7 项，已落地）

2026-11-16 已按下面的顺序全部落地：每项一个本地提交，来源提交号追加进
`docs/reference/workbuddy-panel-ref.txt` 第六批。

| 顺序 | 来源 | 本地提交 | 落点 |
|---|---|---|---|
| 1 | `03a50ce0` | `69406ee0` | `client.go` 的 `isAlreadyCheckinMsg`；`tencent.py` 的失败硬词与 `code=0` 分支 |
| 2 | `8a39572f` | `c4c44610` | `checkin_retry.go` 的 `retryMu/retryPending` 去重 + 按号间隔 |
| 3 | `1414e9f7` | `1e2acfe2` | `auth.LoadDir` 只给 winner 回填 realm |
| 4 | `767056cc` | `f7bf2f9e` | `sanitize.go` 的 `scrubInjectedIdentity` + 句尾正则 |
| 5 | `a7983640` | `527f9910` | `empty_text_part.go` 的 `fillSniffedEmptyText` 逐字节补位 |
| 6 | `47cc7e22` | `d771990c` | `auth.AdoptNewer` + `upsertLocked` 原地更新 + 空目录不清池 |
| 7 | `084176e4` | `6031f1c8` | `sse.go` 的 `errorSent` |

下面保留判定时的缺口描述，作为改动依据（不再表示「待做」）。

**D-1　签到回执误判（`03a50ce0`）：Go + Python 两处都要改**

两处都只判「含『已签到』就算幂等成功」，于是 `签到失败，已签到天数不足 7 天`
（同时含「失败」与「已签到」）被判成「今天已经签过了」——调度器/CLI 当成功跳过，
当天实际没签。

- Go（`upstream/internal/upstream/client.go`）：`alreadyCheckinRule` 只有
  `{"已签到", "already"}`。加一组失败硬词（`失败` / `fail` / `not started` /
  `未开始` / `不支持`），**失败词压过 already**；`IsAlreadyCheckin` 与将来的回执
  分类共用同一判据，别在两个出口各写一份。
- Python（`server/services/tencent.py`）：`is_already_checkin_message` 同病，加同一
  组失败硬词。另外 `checkin()` 对 `code == 0` 无条件返回「签到成功」——上游实测有
  HTTP 200 + `code=0` + 失败文案的形态，也要先看失败硬词，命中则返回 `-3`（可重试）
  而不是 `0`。
- 风险：低（只收窄「成功」的判定，不改请求）。测试：Python 加 10001 + 失败文案、
  code=0 + 失败文案两例；Go 加 `IsAlreadyCheckin` 的失败词用例。

**D-2　补签去重 + 按账号错开（`8a39572f`）**

`upstream/internal/scheduler/checkin_retry.go` 目前直接起 goroutine 遍历 uid，有两个
缺口：

- 手动签到与排程签到各自失败时会各排一次补签，同一个号被两条队列重复打；
- 补签循环没有按号间隔（主批有 `s.accountGap`），一批号在同一秒打上游，正是
  「等距节拍」这种可识别特征。

做法：加 `retryMu` + `retryPending map[string]bool`，`startCheckinLateRetry` 入口过滤
已在队列的 uid（结束后再清）；每号间隔取 `[gap, 2×gap)` 的随机值，`gap` 默认 2s，
变量化供测试压到 0。与 `checkinLateRetryDelays` 的「绝对偏移 + 差值」实现并存即可。

**D-3　realm 回填只给胜出文件（`1414e9f7`）**

`upstream/internal/auth/auth.go:LoadDir` 对**每个**缺 realm 的文件都做
`BackfillRealm + SaveAtomic`。同一 uid 出现在两个文件时（双 realm 同名 uid），落败的
旧文件被写盘后 mtime 变新，下次启动它就成「后载入者胜出」——胜负来回翻，realm 跟着
来回翻，表现为账号在两个域之间跳。

做法：先收齐 `out`，再按 uid 取「最后一个（mtime 最新）为 winner」，只给 winner 补写
realm。落败文件保持原样，胜负稳定。

**D-4　热重载不清空整池、不覆盖刚刷新的令牌（`47cc7e22`）**

参考仓那份提交有四块，本地只缺前两块（后两块依赖它的 parked 机制）：

1. **不覆盖新令牌**（必须做）：`pool.upsertLocked` 现在 `e.a = a` 换指针。池里的
   `*Auth` 被在途请求与 token 刷新共享，刷新在 `a.mu` 内原地写；换成一个从文件读出的
   新对象有两种坏结果——扫描早于刷新写回时带的是已作废的旧 token，刷新还在旧对象上
   进行时结果写进没人用的对象。做法：加 `auth.AdoptNewer(src) bool`，锁内比较
   `ExpiresAt`（两侧都为 0 的静态 API Key 以 token 不同为准），只拷更新的一份字段；
   `upsertLocked` 改成「存在则 AdoptNewer，不存在则插入」。
2. **空目录不删整池**（必须做）：`watch.reloadAuthDir` 拿到 `auths` 就 `SyncToDir`，
   而 `SyncToDir` 会把不在名单里的 uid 全删（并落盘）。auth 目录是 bind mount /
   volume 时，挂载掉一次就是整池清空 + 状态写死。做法：`LoadDirReport` 的
   `Files == 0 && 池非空` → 本轮什么都不动；解析失败 → 只增不删。
3. **单轮删除上限 / 暂存**（可选）：一轮要删超过 `max(2, 池/5)` 的号时放弃本轮，等
   手动 `force`；被移出的号状态暂存（`parked`），文件回来时禁用/暂停/分组复活。
   本地没有 confirm 轮次机制，先做第 1、2 条就能挡住最坏情形；第 3 条要不要做，取决
   于是否接受「临时移出的号在 state.json 里丢掉状态」。

**D-5　空 text 段逐字节补位（`a7983640`）**

`upstream/internal/upstream/empty_text_part.go` 现在是「`sniffParts` 解析 → 全段
`json.Marshal` 写回」。这会副带三件事：键序被重排、数字格式被规范化（`1e3` →
`1000`）、`\uXXXX` 转义变字面量——工具结果里的原始数据被无声改写，而这段内容本来
只是「数据」，不该由网关解释。

做法：在**原始字符串**里定位每个空 `text` 段的 value 字节区间（扫描时跟踪字符串与
转义，与 `splitConcatenatedJSON` 同一套状态机），只把那一段替换成 `" "`，其余字节
原样保留；解析失败/形状不认识就整段不动。净化顺序本地已经正确（`payload.go` 在
`sanitizeMessages` 之后调 `guardEmptyTextParts`），无需再挪。

**D-6　身份指令改写收窄（`767056cc`）**

`upstream/internal/upstream/sanitize.go` 有两处过宽：

- `sanitizeFeatures` 里挂了 `identify yourself as` / `model_identity`。这两个词只
  该在 **assistant 回流载体**上匹配（模型复述注入原文），挂在通用特征门控上意味着
  正常请求也进净化路径，且规则实际作用在所有角色上。
- 句尾正则 `[^.\n]{1,80}\.` 断在**第一个点**，身份名带点时（`GPT-4.1`、
  `Claude 3.5`）会留下 `1 by OpenAI.` 半句。

做法：特征门控只留真正需要预检的键（`x-anthropic-billing-hdr` 等），身份规则改为
「只在 assistant / 回流载体上执行」；句尾改成「点后不接字母数字」并保留点后那个字符
（RE2 不支持零宽断言，用捕获组接回），复述形态里的引号/换行不能被吞。大小写按实际
语料定，别为了覆盖而全量 `(?i)`。

**D-7　截断终态不盖掉 error（`084176e4`）**

`upstream/internal/upstream/sse.go` 的 error 透传分支返回 `1`（计入 `validFrames`），
但末尾 `truncated := validFrames > 0 && !sawDone && !sawFinish` 不知道「已经发过
error」。上游先发 error 帧再断流时，本地会在 error 之后再补 `finish_reason=length`
和 `upstream_truncated` —— 客户端按**最后一个**终态判结果，把「失败」洗成「截断」，
还会触发续写/重试语义。

做法：加 `errorSent`，error 透传帧（以及将来的流内失败帧）置位；`truncated` 判据加
`&& !errorSent`。测试：`error 帧 + 直接 EOF` 的流，断言 error 之后没有
`finish_reason`、且只有一个 `[DONE]`。

### D.4 值得做但要排期（3 项）

**D-8　模型规则：按号批量 deny / allow（`8519ea26` + `74456c87`）**

语义与本地已有的两层都不同：

- `server/services/modelpolicy.py` 是**全局隐藏**（列表不返回 + 点名 404）；
- 参考仓的 `model_toggle` 是「单个账号 × 单个模型」的点对点开关；
- 模型规则是**一条命名规则 = 一组模型 + deny/allow**，挂到多个账号上，改规则内容
  所有挂它的账号一起变。多条规则时 deny 并集、allow 并集、**deny 优先**；模型名可带
  `cn:` / `global:` 前缀，匹配时按账号 realm 过滤后取裸名。

落地成本：规则表 + 「账号 → 规则 id」持久化、选号闸门 `healthyForModel` 叠加判定、
`/status` 透出、`model_not_allowed`（400，不再落 `no_healthy_account` 让客户端反复
重试）、Next.js 的规则页与账号挂载 UI。**建议与 M-P2-10（模型目录 / 付费号）一起
做**，避免选号层改两遍。

**D-9　默认 + mp 任务列表合并（`0a2a55fb`）**

本地 `upstream/scripts/task_runner.py` 的常规任务只从 `tc.list_tasks` 建 `by_code`；
miss 就直接打「任务不存在」。`Library_read` 的 MAPPING kind 是 `library`，不在 mp
专段（`minichat` / `miniexpert` / …）里——上游改版后它只在 `X-Client-Platform:
miniprogram` 口径下发，于是本地把它判成「该账号没有此任务」并计 skip（参考仓 #243
同款）。

做法：默认列表 miss 时再按 mp 口径查一次（`_mp_task_status`），命中就走普通
`process_task`；同一提交还登记了 `wb_wechat_oa_subscribe_task`（关注公众号 24h，
进度由服务端计时发放、没有客户端动作），本地要加成一个 claim-only 的 mp kind
（跳过「点亮」直接等 `completed` 再领），否则它会被当成「无可用对象 id」而反复 pending。

**落地（`f55a8be8`）**：默认列表 miss 时回落 `_mp_task_status`（只有**列表**需要 mp 头，
命中后仍用默认头走 `process_task`，与上游 `taskByCode` 口径一致）；
`wb_wechat_oa_subscribe_task` 加进 MAPPING（kind `claimonly`）与 `minichat_in_map`，
并从默认 codes 里排除；`process_minichat_task` 对 claimonly 只 accept → 回读 → claim，
不构造事件。测试 `server/tests/test_task_runner_mp_fallback.py` 11 条。

**D-9 的副作用（本地补充，非参考仓改动）**：上面这条回落让「默认列表里没有的 code」
每条都去打一次 mp 列表。一个账号二十来条映射就是二十来次
`GET /v2/activity/growth/tasks`，实测跑到第 5 个任务之后整批 `list_tasks http=429`，
而 `process_account` 当时没有按任务兜异常 —— 一个 429 就把整轮带走，前面已点亮的
任务也来不及领奖。四处收口（`task_runner.py` / `task_common.py` / `school_open_day_2026.py`）：

- mp 列表按**账号一次**快照（`loaded` 标志，空列表与失败都算「已拉过」）。失败时后续
  code 不再各撞一次频控，也不谎报「任务不存在」：常规任务记 pending（没查清 ≠ 没有），
  mp 专段整体记一次 fail；
- `light_up` 接受调用方手里的任务行（`known`），不再为同一个任务重复读列表；accept
  之后的回读仍然现拉（progress 是登记后才下发的）；
- `task_common._request` 对 429 / GET 的 5xx 做有界重试（最多 3 次，认
  `Retry-After` 秒数；要求等待超过 30s 就把 429 交回调用方，不在脚本里干等 ——
  面板按空闲判卡死）。POST 的 5xx 不重试（可能已落账），POST 的 429 重试（没被处理，
  claim 本身幂等）。school 模块的 `request_retry` 同样把 429 纳入退避。
- `process_account` 的单任务异常记 fail 后继续下一个，不再中断整批；
- `main` 对**账号**再加一层兜底：某个账号意外异常只记 fail 并继续后面的账号
  （`ERR: [task_runner] <uid8> 账号处理中断: …`），不让一个账号带走整批。

测试 `server/tests/test_task_common_retry.py` 11 条。

**D-10　模型规则 review 补充**（`74456c87`）随 D-8，不单列。

### D.5 需确认（2 个主题，3 个提交）

**D-11　积分语义：可用量 vs 冻结快照（`eca5f30b` + `f5d08c04`）**

上游把 `/status.accounts[].credits` 改成**当前可用量**（禁用号一律报 0），另加
`credits_raw` 保留「禁用前最后一次成功刷新」的冻结快照，并在 `/status` 根部加
`credits{available, snapshot, quota, by_realm}`。理由是实测有账号封禁三周仍报 4,552
（其中 2,700 的积分包已过期）——死钱被算成可用额度，总额、积分保底、路由排序全建在
假数据上。暂停号不受影响（仍在保号、余额仍会刷新）。

本地 `server/services/balance_realm.py:realm_credits` 的注释与实现都是**全池相加、
不区分停用**，理由是「否则客户端数字与首页对不上」。两条口径互斥，必须选一条：

- **采用上游口径**：客户端看到的可用额度变准，但要**三处一起改**——`realm_credits`
  的注释与实现（禁用号按可用 0 计）、`_snapshot_total` 回退（上游报 0 时不要把死钱
  从本地快照加回来）、首页总额与积分保底排序。`f5d08c04` 的 tooltip 是同一语义的
  前端表达，随本项。
- **维持现状**：数字一致，但「可用额度」偏乐观，且封禁号会一直占着积分排序。

建议采用，但作为独立批次做（会改变用户可见数字，必须带迁移说明），不要混进小修。

**D-12　指纹版本（`2fa6876e`）——已落地（2026-11-18）**

参考仓把 CN 三元组抬到 5.11.3（`ideVersion 5.11.3` / 新 commit / 新 releaseDate）、
CLI 抬到 2.176.0，GL 仍是 5.9.4 / 2.165.0。本地原先只有**单一**默认 `5.5.4` /
`2.137.1`，也没有按 realm 拆版本的能力。

按原判断连同 M-P2-7 一起做，本批落点：

- Go `headers.go`：`defaultClientVersionCN/Global` = `5.11.3` / `5.9.4`，
  `defaultCliVersionCN/Global` = `2.176.0` / `2.165.0`，
  `clientVersion(a)` / `cliVersion(a)` / `defaultCliVersionFor(a)` 按
  `a.IsGlobal()` 取值；`billingUA(a)`、`injectAttribution(req, a)` 同步收 auth 参数
  （X-IDE-Version 也按 realm）。config `upstream.client_version` / `cli_version`
  仍可全局覆盖。
- Python `realm.py`：`CLIENT_VERSION_CN/GLOBAL`、`CLI_VERSION_CN/GLOBAL`，
  `client_version(realm)` / `cli_version(realm)`、`_ua`、`billing_ua`、
  `attribution_headers(realm)` 全部按 realm；登录授权链接的 `LOGIN_VERSION_CN`
  也从 5.9.3 跟到 5.11.3（与分发包同源）。
- 独立脚本：`task_runner.py` / `school_open_day_2026.py` 的 `DESKTOP_UA` 改
  `WorkBuddy/5.11.3 WorkBuddy/5.11.3 CLI/2.176.0`，`desktop_fingerprint` 三元组改
  `ideVersion/extVersion 5.11.3`、commit `ecace0f7028166695994300182295329b8b95449`、
  releaseDate `1794502169764`；`task_common.CLIENT_UA` 同步。
- 新增 `upstream/internal/upstream/client_identity_test.go` 与
  `test_realm.py` 的版本/身份头用例；`useragent_test.go`、`attribution_test.go`、
  `headers_global_test.go` 的旧期望值同步。

global 品牌段改用 slug `workbuddy-ai`（旧证据里的 `WorkBuddy AI` 不再适用，见 B-20）。

### D.6 随既有 M-P* 项一并采纳（7 项）

这些提交本身不是「独立新能力」，而是尚未移植的 M-P* 项在参考仓里的**后续修正**。
实现那一项时如果不带上这些修正，等于移植一个已知有 bug 的版本。

| 目标项 | 提交 | 一并采纳的内容 |
|---|---|---|
| **M-P0-1**（11140 连坐保护） | `d3edea90`、`de24d38f`、`7dcae8ed` | 判据按 `code==11140`（不看文案）、命中即停手（**首帧同样否决**）、按 realm 分别统计；阈值随池子规模缩放；暂停时长指数退避；平静期后 streak 真的清零 |
| **M-P0-4**（`$wbEncrypted` auth） | `8622073e` | 回写保持加密、保留桌面端字段与 JSON 类型（数字不要变字符串） |
| **M-P1-1**（覆盖前先验活） | `6be18704` | 验活改有界并发 + 总时限；轮换后落盘失败不能丢刚拿到的新凭据。本地 `upload_accounts` 目前直接覆盖、不验活 |
| **M-P1-5**（派生粘性键） | `d700ec56` | 把 caller id（`metadata.user_id` 优先，其次顶层 `user_id`）**掺进**派生哈希，而不是拿它当键：不同下游用户不再撞同一账号，同一用户同一段对话仍稳定。本地 `StickyFallbackKey` 今天对带 `user_id` 的 body 直接返回空串，移植时按「盐」改并重写那段 anti-monopoly 契约注释 |
| **M-P1-10**（输出预算下限） | `b60f1c0b` | 下限按目录 `maxOutputTokens` 封顶，目录外模型不抬 |

另外两条**不属于**上表、但同源：`d3edea90` 里「11134 文案不再说队列满」只改文案，
可随 M-P0-1 顺手；`de24d38f` 的指数退避要配 `7dcae8ed` 的清零，否则退避永远涨。

### D.7 已覆盖（5 项，本地无需动作）

- `e4f7edae`（模型可用性按域匹配裸名）：本地 `request_logs.realm` 已存在
  （`server/db.py`），`gateway._record` 按实际发往上游的模型名/适配器给出的
  `PlatformChat.realm` 落 `used_realm`；模型可用性侧也有 `_model_realm_of` 先按版本
  过滤。不需要再补 `ModelEff` 之外的新字段。
- `2603cbff`（出口画像经该代理查询）：本地 `server/routers/proxies.py` 已有「经该
  线路探测出口 IP」，不依赖 `proxypool` 那套开关。
- `56f76319`（已领任务不算待领）：`task_runner.process_task` 先看
  `accept_status == "claimed"` 直接跳过。
- `d2628962`（回读 `claimed_at` 才算入账）：`task_runner._claim_parse` 在回执没给
  奖励字段时会回读任务列表，读不到「已领」就记失败、不计入账（上游存在 200 + code=0
  但静默丢弃的形态）。
- `0befb2b0`（粘帧 error 触发首帧否决 + 聚合拆帧）：拆帧部分本地 `Aggregate` 已有
  （`splitConcatenatedJSON`）；首帧否决那一层本地 Go 没有，不需要对齐。

### D.8 不适用（29 项，按原因分组）

**参考仓 SSE / 续写 / 心跳状态机（本地没有这些模块，能力也未移植）**：
`1f67b377`（toolonly 不漏字节）、`b4012ceb`（续写闸门）、`def074c5`（续写分段记账）、
`ab679742`（记账按段合并）、`9ba108fb`（首帧心跳）、`629390de`（6020 等待不写注释帧）、
`a98ab36c`（缓冲读空跳过帧分隔空行）、`084176e4` 的 `continue.go` 部分、
`0befb2b0` 的首帧否决部分。
其中 `084176e4` 的 `sse.go` 部分**已按 D-7 收录**，不要因为这一行把它整条划掉。

**参考仓独有的上游客户端 / 端点（本地没有对应能力）**：`1e1ee4db`（webagent 会话
上限）、`798458f8`（responses 托管出图）、`6a3a58c0` 与 `67386ae5`（
`billing_summary` 的付费号 / 到期推算）、`557b3d55` 与 `c4b53cd8`（3D / videos）、
`89cdfe71`、`bd595648`、`09189a53`（narration）。

**内嵌面板 / 代理池 / 调度器实现细节**：`ee74f54c`（日志落盘）、`bc8e1417`（配置
回落）、`afda7e9c`（选号游标置脏）、`3bab4f8c`（窗口探针）、`2d03e4bd`
（`upstreamhealth` 滑窗——注意本地的 `degrade.go` 是「内容拦截降级状态机」，不是
同一个东西，旧版附录把它认错了；第三十四批起该状态机已换成 `rescue.go` 的
「按请求形态记忆的抢救步骤」，语义见上）、`5d04ad21`（Clash 导入）、`93bbef3d`（campaign
领奖页）。

**本地已换实现，没有落点**：`69b3a1e9`（登录新号判断——本地后台任务是全局排程，
不按号启动）、`3fd3680a` 与 `d2708ca6`（`/v1/search` 计数与占位链接——本地
`/v1/tools/search` 纯透传，不做卡片改写）。

**测试 / CI 用例维护**：`1166967d`、`452643bb`、`e069e65c`。

`93bbef3d` 虽然整条不适用，但它的护栏值得记下来：如果本地将来出现「用户可传
`module` / `code` 拼进上游 URL」的端点，必须做同款四件事——标识只允许
`[A-Za-z0-9_-]{0,64}`（否则 `../` 能带着账号 Bearer 打到同主机别的接口）、同一时刻
只跑一轮（`TryLock`）、按号随机间隔、客户端断开即停；真写操作还必须显式列出账号，
「空 = 全部」只给 dry-run。

## 附录 E：`c4b53cd..34120825` 增量评估（2026-11-18 扫）

### E.1 范围与统计

上游在附录 D 的扫描边界之后又推了 **67 个提交**（12 个 merge / 55 个非 merge），
时间跨度 2026-11-16 晚到 11-18。按与附录 D 相同的六档口径逐条判定：

| 判定 | 提交数 | 归并后 |
|---|---:|---|
| 值得做 | 9 | **3 项**（E-1 / E-2 / E-3） |
| 随项（随未移植的 M-P* 或随上面三项） | 15 | M-P2-7 一组 + 测试/探针 + 7 个 merge |
| 需确认 | 1 | 本地 updater 自查 |
| 已覆盖 | 0 | 见 E-3 的「主体已覆盖」说明 |
| 不适用 | 42 | 内嵌面板 / 换段 / narration / toolonly / rescue / CI |

这批的共同形状：11-17 是一次集中上线（narration 与 toolonly 救援、换段异步、内嵌
面板实时任务卡、tools schema 规整），11-18 收尾。本地**没有** narration、
toolonly、换段、内嵌 Go 面板四个模块，那四族整体不适用；真正的落点集中在
**Go 出站管线**（`upstream/internal/upstream`）与 **Python `/v1/responses` 回放层**
（`server/routers/responses.py`）。

### E.2 值得做（3 项）

**E-1　工具 schema 出站纠偏 + 11129 / 11152 登记**
（`615dc753`、`d6301fe9`、`733942a7`；`ae44d739` 的识别部分）

本地现状与参考仓的差距是逐层的：

- `payload.go:384 normalizeToolPatterns` 只做 `\_` → `_`；`payload.go:456
  normalizeToolEnumTypes` 只给「有 enum 无 type」补 type。参考仓后来加的
  **nil 键剔除、类型别名（str/int/dict/list…）、required 清污、array items 解包、
  容器键（properties/$defs）与关键字区分、关键字取值类型纠偏、顶层 `$ref` 展开**
  本地一概没有。
- `client.go` 里 `11129` / `11152` **零命中**：Classify 落到通用 4xx 兜底 →
  `ErrClient` → 喂连败 + 全池轮转 → 末端 503 `no_healthy_account`。客户端声明一个
  不合规的工具，表现成「所有账号暂时不可用」。
- `hint.go:112 FrameKind` 只读 `error.message`，不读 `code`：`{"error":{"code":11129}}`
  这种只有码没有文案的帧判成 `ErrNone`，hint 为空；也没有 `frameRequestCodes` 表。

落点：`payload.go` 增加 `normalizeToolParameters` / `normalizeSchemaTree` /
`coerceSchemaKeywords`；`client.go` 增加 `isToolSchemaRejected`（直接复用现有的
`hasBusinessCode`，容忍空白/字符串码/嵌套）；`hint.go` 给 `ErrBadParams` 补
「问题在 tools」的 hint。

**实施要点**：`615dc753` 是中间态，`d6301fe9` 修了它「把数据关键字当 schema 关键字」
的误伤（`schemaDataKeys` / `schemaContainerKeys`），`733942a7` 才补上 11152、关键字
取值类型与顶层 `$ref`。落地时直接取三者的**最终形态**，不要照抄第一个提交。
成本：单包改动 + 表驱动测试，无配置、无迁移。

**E-2　早到工具结果重排**（`27b7458f` + `e14a3d03`）

OpenAI 兼容协议按**位置**配对：`tool` 结果必须出现在声明它的 `assistant.tool_calls`
之后。Codex 经 cc-switch 类本地代理转发时，`/v1/responses` 的 `function_call_output`
会排在 `function_call` 之前。

- 本地 Go 只有 `repackToolResultBlocks` + `cleanupOrphanToolCalls` 两步
  （`payload.go:76-77`）：早到的 `tool` 被 repack 当普通消息直通，cleanup 又因两侧
  id 都在判「配对完整」→ 倒置一路带到上游，撞 11148 `tool_call_sequence_broken`。
- 本地 Python `responses.py` 按 input 原序 append（`:684`），带 call_id 的 output
  在 `open_call_ids` 里找不到也照样先落 `role=tool`（`:757-766`），assistant 在后，
  同样 11148。

**必须带 `e14a3d03` 的口径**：不能「同 id 跟最后一次声明走」。上游流里缺 id 时，
网关自己按轮内下标补 `call_0` / `toolu_0`，同一会话每轮都可能重复；按最后声明归组会
把顺序本来正确的第一轮结果搬到最后一轮，反而制造 11148。正确做法是正序扫描、
记每个 id「已声明、未应答」计数：命中未应答声明就原地配对，否则归后面**最近**一次
声明并预扣一次应答。本地 Python 的 `open_call_ids` 已经是这个语义，只是没用它做
重排。

落点：Go 新增 `reorderEarlyToolResults` + `declaredToolCallIDs`，管线改为
reorderEarly → repack → cleanup；Python 在 `convertInputItems` 收尾处补一遍同口径
重排（或把早到 output 暂存，等声明者落地后再排）。成本：两侧各约百行 + 6 种形状用例。

**E-3　`/v1/responses` 回放补齐**（`0e41952f`、`94a68792`、`fdf05eae`、`f6682159`）

本地 `server/routers/responses.py` 已经有 reasoning 暂存与挂载（`pending_reasoning` /
`attach_reasoning`）、并行结果图片延迟落盘、组内通知延后（`flush_tool_group`），
比参考仓 #252 之前的版本完整，所以 `0e41952f` 的**主体已覆盖**。仍缺四项：

1. **Chat 形状的 tool 结果丢 `tool_call_id`**（`94a68792`）：客户端把 chat messages
   直接塞进 input 时，`{"role":"tool","tool_call_id":…}` 落进默认分支，只保留
   role/content，配对信息没了。
2. **Chat 形状 assistant 的 `tool_calls` 与内联 `reasoning_content` 被丢**
   （`0e41952f` 的一部分）：默认分支只取 content，工具批次与调用前思考都出不了站。
3. **惰性项会打断工具组**（`fdf05eae` 的本地等价形态）：主循环在
   `:734-742` 对任何非结果、非 reasoning 的项先 `flush_tool_group()`；托管工具回执
   （`web_search_call` / `image_generation_call` / `mcp_call` / `computer_call` …）
   夹在并行结果之间时，图片和通知就被插进 tool 结果中间 → 11148。
4. **compaction 项被整条丢弃**：本地不解析，所以**不会**像参考仓修之前那样把密文当
   摘要送上游（这点比上游安全），但也丢掉了上下文交接摘要。要补就按 `f6682159` 的
   最终口径：只认解出的 JSON 对象、解不出且像密文（纯 base64/token 字符且 ≥32）就
   丢、纯文本保留并按 32 KiB 封顶。

落点：`convertInputItems` 主循环 + 一个与主循环共用的 `replayInert` 判据。成本：中，
建议顺着现有的 `pending_tool_images` / `pending_tool_notices` 统筹，不要另起一套。

### E.3 随项（15）

- **M-P2-7 指纹（5 条）——已落地（2026-11-18）**：`a0b9f87e`（文档）、
  `96265d71`（CN 5.11.3 补 `X-Client-*` 三头）、`77ca3fe7`（小程序口径撤掉桌面三头）、
  `b85d4f25`（对拍夹具）、`c9b059c4`（按取值认口径的测试）。本地实现：
  Go `injectClientIdentityHeaders`（CN 发 `X-Client-Version` /
  `X-Client-Platform: windows` / `X-Client-Product: WorkBuddy`，global 不发）接在
  `CommonHeaders` 与 `BillingHeaders`；`dropClientIdentityHeaders` 供小程序口径撤头；
  Python `client_identity_headers(realm)` / `drop_client_identity_headers(headers)`
  同语义，`task_runner._desktop_headers` 与 `school_open_day` 的 desktop 头上补齐。
  连同 D-12 的 desktop 三元组与按 realm 拆版本一起做，没有单独改数字。
  未取：`b85d4f25` 的官方头对拍夹具（本地没有 headorder/parity 门禁）、
  `c9b059c4` 的 panel 侧按取值测试（本地 Go 无小程序路径，等价语义落在 drop 测试里）。
- **测试 / 探针（3 条）**：`11c0d3f6`（11129 形态筛选）、`74922344`（null 与数据
  关键字回归）、`5f56e59a`（回放缺口拆子测试）。落 E-1 / E-3 时直接抄成表驱动用例，
  不单独立项。
- **merge 面（7 条）**：`a650bd04`、`392c4025`、`501242b3`（E-2 / E-1）、
  `929a4a9a`、`0294af8f`、`76af6262`（E-3）、`4ac80c3f`（识别部分随 E-1；首帧
  统一口径那半本地没有落点）。merge 单独看没有增量，只在这些子提交已判定时才有意义。

### E.4 需确认（1）

- `253864d6`（updater 失败后 30 分钟重试、下载失败不留 0 字节临时文件）：参考仓是
  Go 自带 updater，本地是 `deploy/update.py` + `server/services/updater.py`，实现
  不同 → 不适用。但这两条要在本地 updater 上**自查**：是否先写目标文件再校验、
  失败后是否把半截文件留在原地、是否有退避重试。确认后要么补护栏，要么在部署文档
  记一句「已具备」。

  **自查结论（2026-11-18：已具备，不改代码）**：`deploy/update.py` 的
  `_download_once` 对网络失败与 5xx 自动重试一次（4xx 直接抛，不重试）；
  下载完成后由 `verify_download` 在解压前核对大小 + 发布页 sha256，且
  `size < 100_000` 直接判为「错误页面」拒绝，所以 0 字节 / 半截文件不会被当安装包。
  目标文件用 `open(dest, 'wb')` 覆盖写：失败留下的半截文件下一次会被截断重写，
  校验不过也进不了解压。状态文件与包内文件写入都走 `tmp` + `os.replace`，
  不会把 0 字节目标文件留在原地。没有「失败后 30 分钟退避重试」——更新是低频
  人工操作，单次网络抖动已由重试一次覆盖，失败由面板提示用户手动再试；不补定时
  退避，避免把一次明确失败变成后台持续打 GitHub。

### E.5 逐项判定表（67）

| 提交 | 日期 | 判定 | 说明 |
|---|---|---|---|
| `38dca39c` | 11-16 | 不适用 | 内嵌 Go 面板的实时任务卡 |
| `06a401ed` | 11-16 | 不适用 | 换段异步 + keepalive（本地无换段） |
| `27b7458f` | 11-17 | 值得 | E-2；AutoBot 改址部分不适用 |
| `d3250fe8` | 11-17 | 不适用 | 面板测试夹具 |
| `43436be2` | 11-17 | 不适用 | 面板启动时机 |
| `f59964cd` | 11-17 | 不适用 | 面板行渲染 |
| `c30c358b` | 11-17 | 不适用 | 面板 mp 头（口径结论随 M-P2-7） |
| `ed6dfd62` | 11-17 | 不适用 | 面板每轮一次请求 |
| `da8eb977` | 11-17 | 不适用 | 面板 fresh 下限 |
| `e14a3d03` | 11-17 | 值得 | E-2 的最终口径（跨轮复用 id） |
| `46efa456` | 11-17 | 不适用 | 面板轮询间隔/缓存 |
| `9f1764cc` | 11-17 | 不适用 | 换段 Close 回收 |
| `75b109c7` | 11-17 | 不适用 | 面板后台跑一轮 |
| `cb8fdd52` | 11-17 | 不适用 | 本地无官方头对拍门禁 |
| `3117026e` | 11-17 | 不适用 | 面板任务表裁剪 |
| `a7e2820b` | 11-17 | 不适用 | 首帧否决窗口 + 换段 keepalive |
| `bc854c02` | 11-17 | 不适用 | 面板列表重建 |
| `ed7decbc` | 11-17 | 不适用 | 面板后台标签页刷新 |
| `c22310c6` | 11-17 | 不适用 | 面板 README |
| `e4492f0c` | 11-17 | 不适用 | 换段失败落决策链 |
| `183c470b` | 11-17 | 不适用 | narration |
| `6c508881` | 11-17 | 不适用 | narration |
| `0e41952f` | 11-17 | 值得 | E-3；reasoning 主体本地已覆盖 |
| `f1394fea` | 11-17 | 不适用 | toolonly 末句切分 |
| `bb8a9536` | 11-17 | 不适用 | narration |
| `224fc567` | 11-17 | 不适用 | toolonly 末句切分 |
| `89c84fb3` | 11-17 | 不适用 | narration |
| `8f8876c6` | 11-17 | 不适用 | 面板快照口径 |
| `d7dd327c` | 11-17 | 不适用 | 面板测试 |
| `6cd32a7d` | 11-17 | 不适用 | narration |
| `2159da4e` | 11-17 | 不适用 | 换段保活判据 |
| `40161992` | 11-17 | 不适用 | narration |
| `615dc753` | 11-16 | 值得 | E-1 的起点（中间态） |
| `36296df8` | 11-17 | 不适用 | CI merge |
| `a650bd04` | 11-17 | 随项 | E-2 merge |
| `1678fea6` | 11-17 | 不适用 | narration merge |
| `2827974f` | 11-17 | 不适用 | narration merge |
| `2e6007c0` | 11-17 | 不适用 | 注释更正 |
| `9c2a6926` | 11-17 | 不适用 | 换段 merge |
| `392c4025` | 11-17 | 随项 | E-1 merge |
| `e0e0e3f6` | 11-17 | 不适用 | 面板 merge |
| `929a4a9a` | 11-17 | 随项 | E-3 merge |
| `a0b9f87e` | 11-17 | 随项 | M-P2-7 文档 |
| `11c0d3f6` | 11-17 | 随项 | E-1 形态探针 |
| `d6301fe9` | 11-17 | 值得 | E-1 的修正（数据关键字/null） |
| `96265d71` | 11-17 | 随项 | M-P2-7 CN 三头 |
| `94a68792` | 11-17 | 值得 | E-3 第 1 项 |
| `fdf05eae` | 11-17 | 值得 | E-3 第 3 项 |
| `f6682159` | 11-17 | 值得 | E-3 第 4 项 |
| `ae44d739` | 11-17 | 随项 | 识别部分随 E-1；首帧帧口径本地无落点 |
| `5f56e59a` | 11-17 | 随项 | E-3 测试拆分 |
| `4bf01635` | 11-17 | 不适用 | 注释改口 |
| `c9b059c4` | 11-17 | 随项 | M-P2-7 测试 |
| `501242b3` | 11-17 | 随项 | E-1 merge |
| `74922344` | 11-17 | 随项 | E-1 回归探针 |
| `b85d4f25` | 11-17 | 随项 | M-P2-7 夹具 |
| `4ac80c3f` | 11-17 | 随项 | 识别部分随 E-1；帧部分不适用 |
| `6bc6ff28` | 11-17 | 不适用 | 请求级错误帧探针（本地无该窗口） |
| `a5890ef0` | 11-17 | 不适用 | 降级闸门探针（参考仓独有） |
| `77ca3fe7` | 11-17 | 随项 | M-P2-7 mp 撤头 |
| `0294af8f` | 11-17 | 随项 | E-3 merge |
| `76af6262` | 11-17 | 随项 | E-3 merge |
| `f8d83465` | 11-18 | 不适用 | narration |
| `75653945` | 11-18 | 不适用 | narration |
| `253864d6` | 11-18 | 需确认 | 本地 updater 自查（见 E.4） |
| `733942a7` | 11-18 | 值得 | E-1 的最终形态（11152 / 关键字类型 / 顶层 `$ref`） |
| `34120825` | 11-18 | 不适用 | rescue 诊断（本地无救援链路） |

### E.6 建议顺序

1. **E-1**：现在 11129/11152 会把「工具定义不合规」伪装成全池故障，逐个号记连败，
   运营代价最高；改动只在一包内。
2. **E-2**：Codex 经本地代理的形态稳定复现 11148，修完即消失；Go/Python 两侧同口径。
3. **E-3**：长任务回放一致性与上下文交接，可跟下一次 responses 改动合并做。
4. **M-P2-7**：`96265d71` / `77ca3fe7` 只在该项里做；单独改版本号会得到混合指纹
   （见 D-12）。**已于 2026-11-18 与 D-12 一起落地**（E-1…E-3 与指纹组均已提交）。

## 附录 F：`d40d4b8..937fef2` 增量评估（2026-11-20 扫）

### F.1 范围与统计

参考仓在第十三批（`d40d4b8`）之后又推了 **7 个非 merge 提交**，时间集中在
2026-11-20 上午，围绕五个 issue：

| issue | 提交 | 主题 |
|---|---|---|
| #276 | `abed8395`、`937fef2b` | 工具 schema 里 JS 的 `\u` 转义让上游 11129 整包拒收 |
| #277 | `923dbec2`、`b902132c` | 官方语音端点 `/v1/audio/*` 与 README 说明 |
| #278 | `6ef24501` | 加号登录本身也走代理，落盘后钉成固定绑定 |
| #279 | `676f9da9` | DeepSeek 官方形状别名 `/v1/tools/{search,fetch}` |
| #280 | `b35a8d03` | 11103 / fetch / 15021 / 15022 归请求级，不再轮转全池 |

判定汇总：

| 判定 | 提交数 | 归并后 |
|---|---:|---|
| 值得做 | 2 | **F-1 / F-2** |
| 随项（同一修复的对照用例） | 1 | F-1 |
| 不取（能力排期 / 落点不存在 / 纯文档） | 4 | F-3 逐条 |

这批的共同形状：全部是**线上故障复盘**（11129、11103、托管工具丢结果），
不是新功能铺开；因此「值不值得取」的判据是**本地是否也有这条链路**，
而不是参考仓做了什么。

### F.2 值得做（2 项）

**F-1　工具 schema 的 JS `\u` 转义 → RE2 `\x{...}`（`abed8395` + `937fef2b`）**

本地现状：pattern 修复只处理 `\_`（更早的 11129 实案）。REA 6.9.0 给每个路径
字段挂 `^[^\uD800-\uDFFF]*$`，这个 pattern 在 JSON 里是**双层转义**
（`"^[^\\uD800-\\uDFFF]*$"`），解码后仍是字面量 `\uD800`；上游按 RE2 解析没有
`\u` 转义 → 400/11129，**整个 tools 数组被拒**，客户端所有工具都用不了。

落点（`upstream/internal/upstream/schema_normalize.go`）：

- 新增 `reuEscape`（`\u{1-6 hex}` 与 `\uXXXX` 两形态）与 `re2Pattern()`；
- pattern 修复块从「只去 `\_`」改成三步：先去 `\_` → 再译 `\u` → 译完仍
  `regexp.Compile` 不过就 `delete(n, "pattern")`。丢一条本地正则只是放宽校验，
  留着等于让整包工具作废，取舍方向与上游一致；
- 不含 `\u` 的 pattern 走 `strings.Contains` 快路径原样返回。

测试：`TestNormalizeSchemaJsUnicodePattern` 覆盖双层转义、`\u{...}`、不可译丢弃、
兄弟字段不受影响；`937fef2b` 的对照用例说明**单层**转义（JSON 里 `"\ud800"`）
在解码阶段就被 Go 换成 U+FFFD，出站已是合法可编译正则，不需要修复——两条路径
必须分开断言，否则后人会以为「所有 `\u` 都要改写」。

**F-2　11103 归请求级，不再轮转全池（`b35a8d03` 的 11103 部分）**

本地现状：`handler.go` 的 fail-fast 分支只认 `strings.Contains(respBody, "11133")`。
11103「Backend [x] is not supported」是模型侧配置问题（该模型的后端没启用），
同一 body 换任何账号都是同一句——现场 5 个号轮转 25 次全一样，还顺带把健康号的
连败计数喂高。

落点：

- `hint.go` 新增 `IsRequestParamRejected()`（11133 家族 ∪ 11103）与
  `isBackendUnsupported()`（`codeMarker` / `hasBusinessCode` 双形态）；
- `GatewayHint` 顶部加 11103 文案，点明「换号无用、换模型」；
- `handler.go` 的 11133 fail-fast 分支改判 `upstream.IsRequestParamRejected(...)`，
  11103 自动走同一条 fail-fast；
- 刻意**不**新增 `ErrModelParamInvalid` 枚举：11103 与 11133 的处置完全相同
  （400 + 原文、不轮转、不罚号），多一个 Kind 只会让 `Classify` 与所有 switch
  都要跟着改，收益为零。

测试：`server/backend_unsupported_test.go`（11103 一次就停、账号连败不涨、
透传上游原文、hint 里带「switching accounts will not help」）；
`hint_test.go` 的 Kind 表补 11103 用例。

**同一提交里未取的两个子项**：

- `/v1/fetch`：本地没有这条路由（Go 侧只有 `/v1/tools/search`），没有可改的
  错误处置点；
- `15021` / `15022` 边缘级错误：本地没有对应的边缘网关链路，属于参考仓
  独有的部署形态。

### F.3 不取（4 项，逐条写原因）

| 提交 | 主题 | 不取原因 |
|---|---|---|
| `923dbec2` | 官方语音端点 `/v1/audio/speech`、`/v1/audio/transcriptions` | 本地 Go 侧没有 audio 路由，面板也没有语音入口。这是「新增一条数据面 + `features.tts_enabled` / `asr_enabled` 两个开关」，属于排期能力；且上游 PCM 参数是静态反查、未做真机抓包，照抄等于把未验证的协议塞进发布包。要接先补面板入口与抓包对照。 |
| `676f9da9` | DeepSeek 官方形状别名 `/v1/tools/search`、`/v1/tools/fetch` | 本地只有 `/v1/tools/search`，没有 `/v1/search` / `/v1/fetch`，所以「别名」没有第二条路径可指；「按路径而非 UA 判定 DeepSeek 形状」也不适用——本地该端点本来就原样透传，没有兼容层要门控。 |
| `6ef24501` | 加号绑定号池出口（登录本身也走代理） | 参考仓的加号链路在 Go 侧（`proxypool` + `panel.loginRoute`）；本地加号在 Python 面板（`server/services/proxyroutes.py` + 各平台 adapter 的登录），Go 侧没有 auth/state → token → account 这条路由。协议事实（登录、注册激活动作、余额刷新都要钉在同一条出口）已读并记在这里，但落点完全不同，不能照搬；要做应在面板侧单独设计。 |
| `b902132c` | README 补嵌入 / 语音两行端点说明 | 纯文档，且描述的两个端点本地都没有；写进 README 会指向不存在的路由。 |

### F.4 与 Qoder 第三批的关系

同一轮还评估了 qoder 参考仓的 `44b6f33..25d0594`（v1.9.12）。两项互不相干：
misakano 这批全在 Go 出站管线与 README，qoder 那批全在 `_vendor/` 的协议层。
两边都按「整目录 / 单点重写」各自落地，记录分别写在
`docs/reference/workbuddy-panel-ref.txt` 第十五批与 `docs/reference/qoder-ref.txt` 第三批。

## 附录 G：`937fef2..be99749d` 增量评估（2026-11-20 扫）

### G.1 范围与统计

参考仓在第十五批（`937fef2`）之后又推了 **7 个非 merge 提交**，全部在
2026-11-20，围绕 issue #277 的语音链路（TTS / ASR）与一个探针：

| 提交 | 主题 |
|---|---|
| `e1280ca5` | ASR 的 multipart Content-Type 被 CommonHeaders 覆盖成 `application/json` |
| `d582d709` | README 标注语音端点已真号跑通 TTS→ASR 闭环 |
| `269b92e2` | 未配置的音色归请求级，不再轮转全池 |
| `56c826c1` | 流式 ASR 探针加海外域对照（CN 素材 → global WS 同样通） |
| `b8a704b0` | 流式 ASR 探针补边界（分片大小 / 长语音推流 / 噪声抑制 / 空 final） |
| `08cb9351` | ASR 3MB 上限在入口挡掉；15053 归请求级；TTS 认 SSE 错误帧 |
| `be99749d` | crossacct 探针：判定上游前缀缓存是否跨账号共享 |

判定汇总：**0 取、7 不取**。理由与 F.3 对 `923dbec2` 的判定同源——本地 Go 侧
没有 `/v1/audio/speech`、`/v1/audio/transcriptions`，面板也没有语音入口；这一批
全是对那条尚未存在的数据面做 bug 修复、测试与探针，**没有可接的落点**。

### G.2 逐条判定

| 提交 | 判定 | 说明 |
|---|---|---|
| `e1280ca5` | 不取 | 修的是参考仓 `Transcribe` 里 `ChatHeaders` 覆盖 multipart boundary 的顺序问题；本地没有 `Transcribe`。 |
| `d582d709` | 不取 | 纯 README，描述的两个端点本地都不存在。 |
| `269b92e2` | 不取 | TTS 音色未配置时把 500 + 10000 归请求级，避免全池轮转；本地没有 speech 调用链，也没有 `TTSDefaultVoice`。 |
| `56c826c1` | 不取 | 流式 ASR 的海外域探针，依赖参考仓的 live WebSocket 夹具与真实凭据。 |
| `b8a704b0` | 不取 | 同上，流式 ASR 边界探针。 |
| `08cb9351` | 不取 | 四个子项（3MB 入口 413、15053 归请求级、TTS `Accept` 顺序、SSE error 帧）全在 audio 路由里；本地没有 audio 路由。 |
| `be99749d` | 不取（结论可参考） | `internal/probe/crossacct.go` 是 `//go:build ignore` 的实号探针，本地不引入；但结论「上游前缀缓存**按账号隔离**，换号等于从零重吃」与本地会话粘性策略一致（同一会话钉在同一账号），无需额外改动。 |

### G.3 何时再考虑

这批的门槛不是「代码复不复杂」，而是**本地要不要提供语音数据面**。要接时应先
在面板侧补入口与开关，再用真号对 TTS→ASR 抓包核对容器格式、PCM 参数与错误码，
最后才把 `08cb9351` 的入口限额与请求级分类一起移植；单独抄这几个补丁只会得到
一条没有调用方的死路由。记录同步写进 `docs/reference/workbuddy-panel-ref.txt` 第十七批。

## 附录 H：`be99749d..c4052548` 增量评估（2026-11-21 扫）

### H.1 范围与统计

参考仓在第十七批（`be99749d`）之后又推了 **5 个非 merge 提交**，`c4052548` 为
当前 `main` 头：

| 提交 | 主题 |
|---|---|
| `026f9c06` | ASR 请求体在落盘前钳到 3MB+64KiB，并清掉 multipart 临时文件 |
| `9ad206bd` | merge PR #281：同轮助手文字与工具调用合并回放 |
| `d5ce7de4` | TTS 缺 `done` 判截断；ASR 认 `response_format`；音频台账带账号（issue #277） |
| `d629a8ca` | 11102 模型 id 不存在归请求级，不再换号白打全池（issue #280） |
| `c4052548` | 补 TTS 截断后换号重试的回归位（issue #277 复测反馈） |

判定汇总：**2 取、3 不取**。三条音频提交（`026f9c06` / `d5ce7de4` /
`c4052548`）与 G 批同源——本地 Go 侧没有 `/v1/audio/*`，面板也没有语音入口，
仍无落点。真正有增量的是 `d629a8ca` 与 `9ad206bd`。

### H.2 `d629a8ca`：11102 与 11158 分家

上一批（第十三批）已经把 11158 接进 `ErrModelBlocked`，但 11102 仍走同一条
`(账号, 模型)` 负缓存 + 轮转。实测证据（issue #280）是「display name
`DeepSeek-V4.1-Flash` 三个号 4.1s 全 11102，换成 id `deepseek-v4.1-flash`
立刻 200」——同 body 换任何号都是同一句，轮转只是白打全池，最后还把确定失败
的请求伪装成 503「账号不可用、稍后再试」，客户端于是无限重试。

本地落点（`upstream/internal/upstream/client.go`）：

| 判定 | code | 处置 |
|---|---|---|
| `ErrModelMissing` | 11102 / 14401 | 请求级：不罚号、不轮转，末端透传 400 + 上游原文 |
| `ErrModelBlocked` | 11158 | (账号, 模型) 负缓存 + 轮转（换到 Pro 号真能成功） |

几个实现细节值得记：

- 14401「route config not found」是图像模型的同族答复（该模型在本域没有路由），
  与 11102 同属「换号与重试都不可能成功」，因此一并归 `ErrModelMissing`。
- 判定收口成共用的 `isModelCode(status, body, codes, markers)`：只看 400/404，
  字段遍历覆盖顶层与 `error` 子对象；`IsModelMissing` 先判 11102/14401，再
  **排除** 11158（11158 文案里也带 `model ... not allowed`）。
- 绝不做整段文本子串匹配：错误体带 requestId 等字段，裸匹配 `11102` 会撞在 ID
  上，误避让一个本来能用的模型（与 `converter._parse_not_servable` 同源坑）。
- `ModelBlockReasonFor(body)` 给 11158 独立前缀 `ModelForbiddenReason`，
  `/status` 台账与日志才分得清「模型不存在」与「账号类型无权限」；
  `ModelBlockReason` 的值**保持** `"11102"` 前缀，历史 `state.json` 里已有的
  负缓存条目继续可识别。
- `pool.BlockModelClear` / `ClearModelBlocks` 同时认 `"11102"` 与 `"11158"`
  前缀；`ClearModelBlocks` 是「全池被同一模型挡死」的自愈路径，现在两种条目
  都能清。

handler 侧：`chatCompletions` 的请求级 fail-fast 分支加入 `ErrModelMissing`
（与 11101 / 11133 / 11151 同一处置）；`applyErrorPolicy` 的
`ErrModelBlocked` 分支改用 `ModelBlockReasonFor`；console-first 回退判据
（issue #245 的 `ErrFallbackModelMissing`）同时认 `ErrModelBlocked` 与
`ErrModelMissing`，两者都说明「/console 与 chat 的模型可用性不一致」。

`hint.go` 也拆成两条：11102 的文案点名「换号无用、请从 /v1/models 复制 id」，
11158 的文案说「换到有权限的账号仍可成功」。此前两者共用一句
「retry on another account」——对 11102 正好是反向建议。

顺带订正了 `pool` 侧几处过期注释：负缓存 TTL 早在 2026-10-28 就从 6h/24h
缩到 2m/10m（`entry.go` 的常量与注释一致），但 `cooldown.go` / `handler.go` /
`admin.go` 的说明还写着 6 小时。行为没变，只是别让后人按旧注释推理。

面板侧也有一处必须跟着改的地方：`server/services/wb2api.py` 的
`_clear_cooling_online` 与 `server/services/modelrecovery.py` 的复查判据原先都写死
`reason.startswith('11102')`。11158 改成独立前缀后，新写入的负缓存会掉出「在线清除 /
自动复查」的范围，只能靠「停上游改 state.json」这条重路。现收口成一个
`is_model_block_reason()`（前缀元组 `('11102', '11158')`，仍只做前缀匹配，不能误伤
共用 `modelCooldowns` 的 6004）；`tencent.classify_probe_result` 也把 11102 / 14401 /
11158 统一归 `no_model`——对某个账号而言都是「用不了这个模型」，不是账号故障。
`wbforward.model_missing_body` 同步认 14401 的 `route config not found`：旧版本
上游会把它包成 503，同样要改判 404（新版本已直接回 400 `model_unavailable`）。

测试：`client_test.go` 的 `TestClassify` 补 14401 两行；`TestIsModelMissing`
与 `TestIsModelBlocked` 拆开（前者含 11158 排除、`route [x] not found` 不算、
空 body 不算）；新增 `TestModelBlockReasonFor`；新增
`upstream/internal/server/model_missing_test.go`，两条端到端用例分别锁定
「11102 一次就停、账号连败不涨」与「11158 仍轮转」。

### H.3 `9ad206bd`：同轮文字与调用合并

Responses 把一轮拆成 reasoning / message / function_call 三个 item，Chat 只有
一条 assistant。本地 `flush_calls` 原来的兜底是「复用最后一条没有 `tool_calls`
的 assistant」，这条判据在**跨轮**时会出错：

```
assistant(final_answer, "done")      ← 上一轮的收尾
function_call(c1)                    ← 下一轮
```

旧逻辑会把 `done` 认领给 `c1`，于是回放历史里「用户看到的那句回答」挂上了
后续工具调用。模型下一轮读到的是「我上一句还没说完」，表现是重复输出同一段
结论；Kimi 系更直接——在进度行之后停住，把工具结果当新一轮输入。

改法是显式暂存而不是回看列表：新增 `tool_turn_text`，只有 assistant 消息、
有正文、**无**内联 `tool_calls`、且 `phase != 'final_answer'` 才登记；
`user` / `system` / tool 结果 / compaction 都是回合边界，就地清空。
`flush_calls` 有暂存就把调用并进那一条，没有就新建一条只带 `tool_calls` 的
assistant。推理仍按既有口径累积拼接（进度前的 `inspect` 与调用前的
`run both checks` 都属于这一轮决策，不能只留最后一段）。

测试：`server/tests/test_responses_replay.py` 新增 `SameTurnReplayTest`，四条
用例分别是「进度行合并并行调用 + 两段 reasoning 按序拼接」「final_answer 是
回合边界」「compaction 是回合边界」「user 边界不合并」。

### H.4 三条音频提交：仍不取

`026f9c06` / `d5ce7de4` / `c4052548` 全部落在 `internal/server/audio.go` 与
`internal/upstream/speech.go` 上，本地没有 `/v1/audio/speech` 与
`/v1/audio/transcriptions`，面板也没有语音入口。判定与 G.3 一致：先有面板
入口与真机抓包，再谈移植；单独抄这几个补丁只会得到一条没有调用方的死路由。

### H.5 落地清单

| 位置 | 改动 |
|---|---|
| `upstream/internal/upstream/client.go` | `ErrModelMissing`、`isModelCode`、`modelMissingCodes` / `modelMissingMsgMarkers`、`ModelForbiddenReason`、`ModelBlockReasonFor`；`Classify` 先判 11102/14401 再判 11158；回退路径判据同时认两种 kind |
| `upstream/internal/upstream/hint.go` | 11102 与 11158 各自一条文案（「换号无用」vs「换到有权限的号仍可成功」） |
| `upstream/internal/server/handler.go` | `ErrModelMissing` 请求级 fail-fast；`applyErrorPolicy` 零动作分支；末端 400 + `model_unavailable` |
| `upstream/internal/pool/cooldown.go` · `entry.go` | `BlockModelClear` / `ClearModelBlocks` 同时认两种前缀；注释里的 6h/24h 订正为 2m/10m |
| `server/routers/responses.py` | `tool_turn_text` 同轮合并，四处回合边界清空 |
| `server/services/wb2api.py` · `modelrecovery.py` · `tencent.py` · `wbforward.py` | `is_model_block_reason` 收口双前缀；11158 纳入在线清除与自动复查；探测分类补 14401 / 11158；`model_missing_body` 认 14401 |
| 测试 | `client_test.go` / `hint_test.go` / `fallback_model_missing_test.go` / 新增 `model_missing_test.go`；`test_responses_replay.py` 的 `SameTurnReplayTest`；`test_clear_cooling_non_docker.py` / `test_model_recovery_scheduler.py` / `test_probe_models.py` |

记录同步写进 `docs/reference/workbuddy-panel-ref.txt` 第十八批。

## 附录 I：`c4052548..d221c721fc` 增量评估（2026-11-24 扫）

### I.1 范围与统计

参考仓在第十八批（`c4052548`）之后又推了 **8 个非 merge 提交**，`d221c721fc` 为
当前 `main` 头：

| 提交 | 主题 | 判定 |
|---|---|---|
| `d221c721fc` | 同域同名的优惠模型在列表里补标签（issue #286） | **取** |
| `24e59f89e3` | MCP `generate_video` 暴露三个 `reference_*` 参数 | 不取 |
| `4221f2b202` | 视频提交阶段 4xx 不罚号不换号 | 不取 |
| `e2d0eb6a40` | 视频参考素材形状与参考图 URL 可达性实测 | 不取 |
| `c84b6f2be7` | 过期时间夹具改成相对当前时间 | 只取教训 |
| `c27d73114c` | 视频参考素材补成上游要的对象数组 | 不取 |
| `5b40d46d8c` / `0eeeb1e69e` | 两个 README（合作伙伴广告位） | 不取 |

**1 取、5 不取、1 只取教训**。三条视频提交 + 一条 MCP 提交都围绕本仓不存在的
数据面（`/v1/videos/generations`、MCP 工具面），两个 README 与本项目无关。

另外**顺带补了一笔基线之前的漏取**：`f0c427d2ce` 的毫秒 `expiresAt` 归一。
它此前只在 [upstream-sync-baseline-gaps.md](upstream-sync-baseline-gaps.md) 的
P2-4「登录链路版本对齐」下被评估过（只取了登录链路那半），归一那半从未落地。
本批复核 `c84b6f2be7`（正是这个归一逻辑的测试夹具过期）时发现。

### I.2 `d221c721fc`：同名优惠模型补标签

**现场**（issue #286「使用免费模型也在消耗积分」）：上游把限时免费的
`hy4flash-free` 与付费的 `hy4flash` 的**显示名都写成「Hy4 flash」**，而前者
`x0.00`、后者 `x0.03`。只认 `name` 的客户端里这两行长完全一样，用户以为选了免费
那条，实际发出的却是付费 id。真号实测两条 id 本身都没问题（`-free` 12/12 次
credit=0，`hy4flash` 同一 prompt credit=0.01），错的只是展示。

**参考仓改法**：`/v1/models` 组装完成后跑 `disambiguatePromoNames` —— 同域内与
兄弟重名的条目若带 `promo_label`，就把标签并进 `name`（`Hy4 flash（限时免费）`）。
名字唯一的条目不碰，跨域同名也不碰，**id 一个字节没动**。代价是 `name` 不再是
上游原文，与官方客户端显示会差一个括号，且只在真有重名时发生。

**本仓落点不同**：本仓的 `/v1/models` 是**面板侧**组装的
（`server/routers/gateway.py` 的 `list_models`），Go 侧只负责返回上游原文。
所以按本仓结构重写为 `_disambiguate_promo_names(payload)`，挂在 `list_models`
的最后一步。

两处**有意偏离**：

1. **域判据**。参考仓靠 id 上的 `cn:` / `global:` 前缀取域。本仓在
   `_bare_cn_model_ids` 之后 `cn:` 已被剥掉（那是另一项既有能力：让 Cherry
   Studio 这类按 id 识别推理档位的客户端能认出国内版模型），照抄参考仓的实现会
   把国内版条目算成「另一个域」，永远判不出同名兄弟 —— 功能静默失效。改为：
   `global:` 前缀 = 国际版，其余裸名 = 国内版（与 `_model_realm_of` 同口径）；
   `<平台>/<模型>` 按平台分段，免得 Trae 的同名模型被算成国内版的兄弟。
2. **位置**。参考仓放在 Go 侧末尾，本仓必须放在 `modelpolicy.filter_payload`
   **之后**。反过来的话，被隐藏名单剔掉的那个兄弟仍参与计数，唯一剩下的那条会
   白拿一个后缀。

### I.3 `f0c427d2ce` 的漏取：毫秒 `expiresAt`

**现场**：官方 CodeBuddy CLI / 桌面端的凭据文件
（`%LOCALAPPDATA%\CodeBuddyExtension\Data\Public\auth\*.info`）把 `expiresAt`
写成**毫秒**（实测 `1795254516410`），而插件 OAuth 与本仓落盘的是**秒**。

**真实后果**（已用探针在 `upstream/internal/auth` 里实测，不是推测）：毫秒值按秒
解释 → 到期时间落在**公元 58800 年** → `NeedsRefresh` 恒 false → token 永不刷新
→ 到期后账号静默 401，表现为「用了一个月突然全部失效」。Python 侧同源且更早暴露：
`wb2api.list_auth_accounts` 会算出「剩余五万多年」（进度条永远满格），续期巡检
因此永不触发；`accounts._uploaded_account` 还会把这个毫秒值原样落盘。

**参考仓改法**：`normalizeExpiresAt`（阈值 `1e11`）+ 私有 `expiresAtMillis`
标志 —— 内存统一秒，`SaveAtomic` 按来源单位写回毫秒。反向的一步同样重要：只归一
读、写回按秒，会把官方凭据的到期时间缩到 1970 年代，桌面端随即判定过期。

**本仓落地**（两侧都补，因为两侧都能独立把文件读进来）：

| 位置 | 改动 |
|---|---|
| `upstream/internal/auth/auth.go` | `Parse` 末尾归一（阈值 `1e11`，两侧都不会误判）；新增私有 `expiresAtMillis`；`SaveAtomic` 经 `persistedExpiresAt()` 按来源单位写回；`AdoptNewer` 把标志一起带走（磁盘那份换成官方凭据后，后续刷新必须继续写毫秒） |
| `server/services/tencent.py` | 新增 `_normalise_expires_at` / `_expires_at_millis`；`update_auth_tokens` 写回按来源单位换算（上游若哪天回毫秒，也不会把毫秒写进秒制文件）；`write_auth_file` 重建整份文件时也跟随原文件单位（重登 / 覆盖导入不跟随就会把官方凭据缩到 1970 年代） |
| `server/services/wb2api.py` | `list_auth_accounts` 读侧归一（进度条 / 续期窗口 / 排序都拿秒） |
| `server/routers/accounts.py` | `_uploaded_account` 导入侧归一（官方凭据进入系统的入口） |

**为什么阈值取 `1e11`**：作为秒已是公元 5138 年（真实凭证不可能），作为毫秒是
1973 年（毫秒制当前值 ~1.8e12 远在其上）。两个口径都不会误判，也不依赖「现在
是哪一年」。

### I.4 `c84b6f2be7` 的教训（不取提交）

参考仓把这个归一逻辑的测试夹具写成了固定毫秒串 `1795254516410`
（2026-11-21T09:48Z 到期），到期那天 `NeedsRefresh(time.Hour)` 断言必然变红，
CI 的 binaries 就是这么挂的。改法是取 `now + 28 天`。

本仓 `upstream/internal/auth` 没有 `expires_test.go`，此前也没有任何写死毫秒的
夹具，**没有这个故障**。但 I.3 新增的用例同样要断言「未过期」，所以一律用
`time.Now().Add(28*24*time.Hour)` / `int(time.time()) + 28*86400` 构造；
写死的那份旧值（`1795254516410`，现在只出现在 I.3 的用例里）**只用来验证换算
本身**，不与当前时刻比较 —— 它已经过期，任何「未过期」断言挂在它上面都会在某天
变红。

**同类问题本仓真有一处**（全量回归时撞出来的，不是从参考仓抄的）：Cline 的
`test_list_models_adds_prefix_and_falls_back` 要验「拿不到线上目录 → 退回内置
免费档」，却没 patch 两个抓取函数 —— 有网机器上会真的拉线上目录，断言必然红；
没网机器上绿。已按本文件开头的「全部离线」约定堵住。顺着它又发现真缺口：
`list_models` 只判 `models is None`，而 `_live_models` 在两个接口都失败时按设计
返回**空表**，于是内置免费档的兜底永远走不到（模型页整片空白）。已改为按「空 /
没有」判断，并新增 `test_both_endpoints_down_falls_back_to_builtin_free_tier`
钉住 —— 判据改回 `is None` 那条用例就红。

### I.5 未取的三条视频与一条 MCP

`c27d73114c` / `e2d0eb6a40` / `4221f2b202` 全部围绕
`internal/server/videos.go` 的 `/v1/videos/generations`（参考素材从字符串数组补成
`[{image_url: ...}]` 对象数组、参考图 URL 必须上游自己拉得到、提交阶段 4xx 归
请求级不罚号）；`24e59f89e3` 是给 MCP 的 `generate_video` schema 补三个
`reference_*` 字段。本仓 Go 侧没有 `videos.go`、面板没有视频入口、也没有 MCP
工具面（全仓搜 `/v1/videos` 与 `mcp.go` 均零命中），整条数据面不存在。

其中 `4221f2b202` 的判据（提交阶段 4xx 除 401/403/429 归请求级、零动作不罚号）
与本仓 chat 链路既有的「请求级错误不罚号」同源 —— 本仓在第十八批（`d629a8ca`）
就已按同一思路落地，不需要为视频再抄一遍。

### I.6 落地清单

| 位置 | 改动 |
|---|---|
| `server/routers/gateway.py` | 新增 `_disambiguate_promo_names`，挂在 `list_models` 的 `filter_payload` 之后 |
| `upstream/internal/auth/auth.go` | `expiresAtMillis`、`persistedExpiresAt`、`Parse` 归一、`SaveAtomic` / `AdoptNewer` 跟随单位 |
| `server/services/tencent.py` · `wb2api.py` · `routers/accounts.py` | `_normalise_expires_at` / `_expires_at_millis` / `_write_back_expires_at`；读、导入、写回、整份重建四处归一 / 跟随单位 |
| `server/platforms/cline/adapter.py` | 目录兜底判据 `is None` → `not models`（两个接口都失败时退回内置免费档） |
| 测试 | 新增 `server/tests/test_models_listing_promo_names.py`（10 项）、`server/tests/test_expires_at_millis.py`（20 项）；`upstream/internal/auth/auth_test.go` 新增 3 项；`test_platform_cline_adapter.py` 修 1 项、新增 1 项 |

记录同步写进 `docs/reference/workbuddy-panel-ref.txt` 第二十批。


## 附录 J：`d221c721fc..b1233f09` 增量评估（2026-11-25 扫）

### J.1 范围与统计

参考仓在第二十批（`d221c721fc`）之后又推了 **6 个非 merge 提交**，`b1233f09` 为
当前 `main` 头：

| 提交 | 主题 | 判定 |
|---|---|---|
| `392f8ac7` | 模型目录降级 WARN 每种只报一次（issue #283） | **取** |
| `6dc02b30` | browser-complete 控制标记救援 | 不取 |
| `f60c68d5` | 续写提示中性化 | 不取 |
| `2e2358ca` | 合成续写不带网关身份 | 不取 |
| `53fbd2ec` | 面板错误汇总可标已读 + 账号池批量导出 | 不取 |
| `b1233f09` | 「每日变化」柱状图 `<title>` 挪进柱子自身（#289） | 不取 |

**1 取、5 不取**。三条 browser-complete / 续写提交依赖本仓不存在的 Go 运行时模块，
两条面板提交依赖本仓没有的渲染路径或已由本仓自己实现的能力。

### J.2 `392f8ac7`：模型目录降级 WARN 每种只报一次

**现场**（issue #283）：global 域的企业端点永续 500，而 `/v3/config` 每次都接住。
每轮 warm model rates 都会重打一行 WARN，四天 49 次——真故障被这条重复告警淹掉。

**参考仓做法**：新增 `degradedWarnOnce(key, format, args...)`（进程内 map + mutex，
同 key 只打一次），两条探测的四条降级路径各给一个 key。

**本仓落点**（按本仓结构重写，语义一致）：

- `upstream/internal/upstream/global_models.go`：放 `degradedWarnOnce` 与两个包级变量
  （`degradedWarnMu` / `degradedWarnSeen`），与参考仓同文件；`probeGlobalModels` 的两条
  降级路径给 `global-models/v3` 与 `global-models/enterprise` 两个 key。
- `upstream/internal/upstream/client.go`：`FetchModels` 的同两条路径给
  `fetch-models/v3` 与 `fetch-models/enterprise`。
- 企业端点持续失败那条文案补上「degraded to v3/config, catalog served normally」，
  第一次看到的人知道功能没坏。

**反向代价**（与参考仓相同）：恢复后再失败不会重新告警，得等重启；逐次可见性靠每轮
都写的 warm model rates 那行。

**测试**：新增 `upstream/internal/upstream/degraded_warn_test.go`（同 key 只报一次 /
不同 key 各报一次）。`go build ./...`、`go vet ./internal/upstream/`、
`go test ./internal/upstream/ -count=1` 通过。

### J.3 未取的三条续写 / browser-complete 提交

`6dc02b30` / `f60c68d5` / `2e2358ca` 的落点集中在参考仓的
`internal/server/{browser_complete.go,continue.go,narration.go,toolonly.go,handler.go}`。

本仓 `upstream/internal/server/` 有 60 个 go 文件但**没有**这几个：推理续写状态机
（narration / toolonly / continue）在本仓整段不存在，browser-complete 的独立控制标记
也没有入口。这不是「实现不同」而是**整段运行时不存在**，照搬会凭空多出一套没人驱动的
中间层。相关教训（合成续写不要冒充上游网关身份）只适用于有该状态机的实现。

### J.4 未取 `53fbd2ec`：面板错误汇总已读 + 账号池批量导出

- **错误汇总可标已读**：依赖参考仓内嵌 Go 面板的日志环聚合表（`internal/panel/errors.go`
  的 `ErrStat` + `last_unix`）。本仓日志页按请求行直出（`web/app/(main)/logs`），
  没有「按账号 × 错误类型聚合 + 本机已读标记」这一层。
- **账号池批量导出**：能力本仓已有。`server/routers/accounts.py` 的
  `GET /accounts/export` 与 `server/routers/platforms.py` 的 `/{name}/accounts/export`
  （含明文凭据、批量、审计日志 user/count/ip）；Qoder 走内置网关的 `/accounts/export`。
  导出格式与本仓导入格式的对齐已由 `server/tests/test_account_upload.py` 覆盖，
  不需要再抄一份参考仓的 `{accounts:[...]}` 形状。

### J.5 未取 `b1233f09`：每日变化柱状图 `<title>`

参考仓是手写 SVG 字符串，把 `<title>` 挂在 `<svg>` 根下，导致所有柱子共用第一条提示。
本仓仪表盘的柱子/折线是 React + recharts（`web/app/(main)/dashboard/page.tsx` 的
`<Bar>` + `<Tooltip>`），悬停提示由组件按每个数据点渲染，不存在「兄弟节点 `<title>`
被浏览器当成整图说明」这个形态——不是同一个渲染路径，无处可改。

### J.6 落地清单

| 位置 | 改动 |
|---|---|
| `upstream/internal/upstream/global_models.go` | 新增 `degradedWarnOnce` / `degradedWarnMu` / `degradedWarnSeen`；两处降级 WARN 改用它 |
| `upstream/internal/upstream/client.go` | `FetchModels` 两处降级 WARN 改用 `degradedWarnOnce` |
| `upstream/internal/upstream/degraded_warn_test.go` | 新增：同 key 只报一次 / 不同 key 各报一次 |

记录同步写进 `docs/reference/workbuddy-panel-ref.txt` 第二十一批。

## 附录 K：`b1233f09..e39c2528ba` 增量评估（2026-11-26 扫）

### K.1 范围与统计

参考仓在第二十一批（`b1233f09`）之后又推了 **4 个非 merge 提交**，`e39c2528ba` 为
当前 `main` 头：

| 提交 | 主题 | 判定 |
|---|---|---|
| `e39c2528ba` | TraeCode 自述句进脱敏表（参考 hub 2026-11-24 CN 池实测） | **取** |
| `e64f7d3162` | tool 配对吸收 hub #26 三修：相邻批合并、孤儿不遮挡、重复结果去重 | **取** |
| `f4c6f89b19` | embeddings 请求级错误码改成 `input_too_large`、日志带上游 code（#290） | 不取 |
| `787401df7d` | embeddings 11353（TEI 413）归请求级；面板按 `cool_kind` 判熔断（#290） | 不取 |

**2 取、2 不取**。两个 embeddings 提交依赖本仓不存在的数据面，整条链路没有落点；
两条 Go 侧修复都是上游内容审核 / tool 配对的直接对抗，照结构落位。

### K.2 `e39c2528ba`：TraeCode 自述句进脱敏表

**现场**：上游按「interactive agent in TraeCode」这一连续短语判非官方渠道，命中即
HTTP 400 code `11-128`。逐条二分：单独 `TraeCode` / `in Trae IDE` / `in Cursor` 都
200；只删掉 `in TraeCode` 后，真实 23KB system（81 个工具）整体 200。故只删这一段，
句子其余部分与行为指令原样保留。

**参考仓做法**：`sanitizeFeatures` 加 `"You are an interactive agent in TraeCode"`，
`sanitizeRewrites` 加 → `"You are an interactive agent"`。

**本仓落点**：`upstream/internal/upstream/sanitize.go` 结构相同，直接落位。逐字节
快照 `TestSanitizeLiteralByteExact` 的特征数 9→10、改写对数 7→8；新增
`TestTraeCodeIntroRewritten`，同时断言「散词 `TraeCode` 不得误伤」。

### K.3 `e64f7d3162`：tool 配对吸收 hub #26 三修

参考仓三处修复：

1. **相邻批合并**：Responses 回放里 `call` / `output` 交错时，正文消息把前一批调用
   拆成独立一条，后续调用落进正文那条，出站就是相邻两批 `assistant.tool_calls`，
   上一批成了「无结果调用」，上游判 `11148`。新增 `mergeAdjacentToolCalls`（正文
   拼接、`tool_calls` 并批；`content` 是结构化 parts 时不动，宁可漏修不改形状）。
2. **孤儿不遮挡**：`repackToolResultBlocks` 遇到对不上本批的孤儿 tool 结果原来直接
   `break`，孤儿后面的合法结果就永远停在原位、中间夹着插入物，照样 `11148`。改为
   暂存（`between`）后移，孤儿本身交给 `cleanupOrphanToolCalls` 删除。
3. **重复结果去重**：`cleanupOrphanToolCalls` 对同一 `tool_call_id` 只保留第一条
   `role:tool` 结果（上游一个调用只认一条结果，多出来的判 `11148`）。

**本仓落点**：本仓 repack 的变量名/边界写法与参考仓不同（本仓是 `notices` /
`noticeBeforeLaterResult`），按本仓结构重写为 `between` / `sawNonTool`；边界保留
本仓既有语义：结果前的 user/assistant 是轮次边界（`break`），只有 system/developer
视为插入物；后续带 `tool_calls` 的 assistant 是新组头，也必须 `break` 交还外层
（真实会话 `msg[181]` 就是被吞掉后漏排）。`payload.go` 的管线顺序改为
合并 → 重排早到结果 → repack → 清理。

**测试**：新增 `upstream/internal/upstream/tool_pairing_hub26_test.go`；
`go build ./...`、`go vet ./internal/upstream/`、`go test ./internal/upstream/ -count=1`
通过。

### K.4 未取的两个 embeddings 提交

`f4c6f89b19` / `787401df7d` 都围绕 `/v1/embeddings`：请求级错误码、TEI 413 归类、
日志带上游 code、面板 `cool_kind` 熔断。本仓没有 embeddings 数据面（全仓搜
`/v1/embeddings` 零命中），整条链路不存在，抄过来没有可挂载的入口。

### K.5 落地清单

| 位置 | 改动 |
|---|---|
| `upstream/internal/upstream/sanitize.go` | 新增 TraeCode 特征与改写对 |
| `upstream/internal/upstream/sanitize_test.go` | 快照 9→10 / 7→8；新增 `TestTraeCodeIntroRewritten` |
| `upstream/internal/upstream/tool_pairing.go` | 新增 `mergeAdjacentToolCalls`；repack 孤儿改暂存；cleanup 去重 |
| `upstream/internal/upstream/payload.go` | 管线加「合并相邻调用批」一步 |
| `upstream/internal/upstream/tool_pairing_hub26_test.go` | 新增 hub #26 三修回归用例 |

记录同步写进 `docs/reference/workbuddy-panel-ref.txt` 第二十三批。
