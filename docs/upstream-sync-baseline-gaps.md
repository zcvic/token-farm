# 参考仓基线能力缺口（workbuddy2api-panel）

> 维护者文档，不进发布包。同步原则与 `git am` 操作见
> [upstream-sync.md](upstream-sync.md)。

这份清单按「**基线之前就一直没移植**的能力」组织，与
[upstream-sync-misakano.md](upstream-sync-misakano.md)（按新提交组织）互补：
同一项只在一处展开，另一处只加索引。

- 状态、锚点、参考仓 HEAD 在 `docs/reference/refs.json` 的 `sources.misakano`；
- 已同步的 `G-P0-1`～`G-P0-4`、`G-P1-12`、`G-P1-15`、`G-P1-16` 与三处**有意偏离**在
  `docs/reference/workbuddy-panel-ref.txt`；
- 逐批评估记录不再另存，`git log -p docs/upstream-sync-baseline-gaps.md` 就是流水。

编号：本页条目带 `G-`；`upstream-sync-misakano.md` 那份带 `M-`。两边都有 `P2-8`
这样的裸编号，指向的是完全不同的两件事。

## 待同步（G-）

### G-P1-1　`GET /v1/capacity?model=`

**能力**：对外暴露「这个模型现在有几号可服务」，返回
`model_available_accounts` / `available_accounts` 两个数。供面板和脚本在发请求前
判断容量，不必靠 503 撞出来。

**来源**：`afdfe936` `feat: expose authenticated model capacity counts`；参考文件
`internal/server/handler.go` 的 `capacity`。

**本地现状**：无此路由。`handler.go:186–210` 注册的是 chat / models / status /
stats / balance-refresh / admin / healthz。`/status` 有全池
`total/healthy/cooling/disabled`（`CountsDetailed`），但没有模型维度。

**建议动作**：参考实现是 `pool.CapacityForModel(model, realm) (modelAvailable,
poolAvailable)`（`internal/pool/state.go:498`）一次给出两个数，路由层再做三步：
先 `resolveModel`，再套 `modelAlias`（别名解析），最后 hidden / allowed 命中
就把 `modelAvailable` 归零。本地 `pool` 没有 `CapacityForModel`，但有
`AvailableUIDsForModel`（`state.go:309`）与 `AvailableUIDsForModelRealm`
（`realm.go:29`），按 model 参数（可带 `cn:` / `global:` 前缀）过滤即可。

注意：hidden / allowed 归零这一层依赖 G-P1-16 与 M-P2-3——**G-P1-16 已落地**，
**M-P2-3 的 Python 侧（`models.allowed`）也已落地**；Go 侧仍未读 `models.allowed`
（镜像会写进 `config.json`，等 Go 侧补读）。别名解析
同理，依赖 G-P1-13（Go 侧 aliases 已判定不做，见「明确不做」；Python
`modelmap.py` 已覆盖直连以外的路径）。

**成本与风险**：低。只读接口，不改选号。

**状态**：已落地（Python 侧）。口径见 `server/services/capacity.py`，路由在
`server/routers/gateway.py` 的 `GET /v1/capacity`；组合模型按启用成员聚合，
WorkBuddy 成员查对应上游的 `/status`。Go 侧仍未加。

---

### G-P1-2　Go 侧 `/metrics`（Prometheus）

**能力**：`GET /metrics` 输出 Prometheus 文本 0.0.4，零第三方依赖；请求计数来自
`chatStat.done()` → `recordChatMetric()` 的现成累加器（`logging.go:61` /
`metrics.go:63`），池健康来自 `Pool` 的 realm 计数；不输出 uid。

**来源**：`0662608b`；参考文件 `internal/server/metrics_prom.go`。

**本地现状**：

- Python 侧已有 `/api/metrics` 与 `/metrics`（`server/routers/metrics.py:47/52`），
  外部观测走它没问题；
- Go 上游自己没有 `/metrics`。一旦直连上游、或只跑 Go 容器，就没有任何指标；
- `upstream/internal/server/metrics.go` 已有按模型的内存聚合（`/v1/stats`
  的数据源，含 requests/success/failed/ttfb/tokens/cache/credit），转成
  Prometheus 文本是纯映射。

**建议动作**：在 `metrics.go` 上加一个渲染函数，注册 `GET /metrics`；池健康用
`CountsDetailed` + `ServableForRealm`。指标前缀要与 Python 侧区分（例如
`wb2api_upstream_*`），避免两边同时抓取时重名。

**成本与风险**：低。风险是认证方式：`/metrics` 通常给 Prometheus 裸抓，用
`withAuth` 会让抓取端必须带 key。建议单独加一个 `metrics.public` 开关（默认
关，绑回环时再开）。

---

### G-P1-3　「思考吃光预算」救援重发（starved）

**能力**：当上游把 reasoning 与正文算在**同一份** `max_tokens` 预算里、且思考
独吞整份额度时，响应会结束于 `finish_reason=length`、正文零字节、没有
`tool_calls`——客户端看到的就是「空回复」。救援动作是「**同预算、关思考**」重发
一次（`thinking:{type:disabled}`），不放大客户端要的额度。

**来源**：`b0320cf1`；参考文件 `internal/server/starved.go`。参考仓的真机实测：
`max_tokens=60/100/150/200/300` 全部正文 0 字节，400 开始时好时坏，
关思考后同预算正常。

**本地现状**：无。`handler.go` 对 `finish_reason=length` 只透传；Python
`server/routers/responses.py` 有 length 分支（把 status 置为 incomplete），但
不重发。

**建议动作**：

1. 触发条件四条同时成立：`finish_reason=length` + 正文零字节 + 无 `tool_calls`
   + 预算 `>= 16`（`minStarvedBudget`；低于 16 是 key 探活，按原样失败）。预算
   三个键都要读：`max_tokens` / `max_completion_tokens` / `max_output_tokens`，
   取客户端实际传的那个；
2. 只重发一次，预算不变，body 里把 `thinking` 改成 `{type: disabled}`，并
   **删掉 `reasoning_effort`**——参考仓明确不赌「disabled + effort」组合的语义
   （上游 `thinking.go` 的 disabled 分支本来就要求两者不共存）；
3. 流式要缓冲「直到能判定零产出」——即收到 `finish_reason` 才能判定，不能看
   首帧；
4. 打 WARN 记模型、预算、原始 finish_reason。

**成本与风险**：中。流式判定要缓冲到结束，等于这一轮多占一份内存；误判会多发
一次上游请求（只多一次，不会放大）。

---

### G-P1-4　`budget` 积分闸（当日上限 + 突发 + 低缓存率）

**能力**：三道闸，按 CST 自然日惰性归零，进程内不落盘：

1. `daily_credit_limit`：当日累计 `usage.credit` 达上限即拒；
2. `burst_credit_limit`：5 分钟窗口内累计 credit 达上限即拒（高倍率模型一次
   140k 上下文就能吃 20+ 积分，日上限止血太慢）；
3. `cache_low_rate`：连续 5 轮缓存命中率低于阈值即冷 60 秒。

只累加**观测到的** `usage.credit`，缺失不等于 0。

**来源**：`0662608b` + `58262f31`；参考文件 `internal/server/budget.go`；配置段
`budget`。

**本地现状**：Go 侧无。Python 侧有 per-key 的 `quota` / `quota_credit`
（`server/keysvc.py:620/624`，拒绝码 `insufficient_quota`），那是**按密钥**的
额度；没有「整个实例当日烧了多少 credit」这一层。

**建议动作**：先做 `daily_credit_limit`（默认 0 = 不限），再做 burst；cache 闸
最后做，它需要先有稳定的 cache 命中率口径。

拒绝形状参考仓与直觉不同，**不是** `insufficient_quota`：它回
`429` + `code=daily_budget_exceeded`，message 里带「用了多少 / 上限多少 /
CST 00:00 重置」；快速闸（burst / cache）另用 `credit_guard_tripped`，
message 是闸自带的可读拒因。**不写 `Retry-After`**——当日额度要等到零点，
给一个秒数反而误导。两个码分开是有意的：客户端看到 `insufficient_quota` 会
判定「不可重试」，而当日额度到点会恢复。

`admitBudget()` 要在 `chatCompletions` 入口和「Responses 托管出图先走对话」
入口**共用**，否则两处的拒绝形状会漂移。参考仓还留了一个
`budgetAdmittedKey` context 标记：同一请求里出图已经过闸，后面的对话环节不再
重判——代价是最多超支一次对话，收益是「图扣了钱却交不出去」不会发生。

实现细节按参考仓的 `dailyBudget` 收敛：日键用 `cst.Day(now)`（依赖 G-P0-4，
否则日界随宿主时区漂移）；`admit()` 是**严格小于才放行**（`>= limit` 即拒），
拒绝原因要区分 `daily` / `burst` / `cache` 三种并各自计数——面板排障时
「是哪个闸在拦」比「被拦了」有用得多。三道闸都要能热改（`0` = 关），
改配置不应重置已累计的窗口与连败计数。

**成本与风险**：中低。最大风险是误拒真实流量——三道闸默认全部关闭，只在明确
需要止血时打开；缓存率闸依赖上游 `usage` 的缓存字段，缺失时应跳过而不是当成 0%。

---

### G-P1-5　`pool.reserve_credits` / `reserve_credits_by_realm`

**能力**：账号余额低于阈值时**停止派发**（默认 10），免费模型豁免；支持按域
覆盖（CN / global 共用一个数值时只能取更严的那个）。与 `credit_floor` 的区别：
`credit_floor` 是「不接实测收费模型」，`reserve_credits` 是「什么请求都不接，
把余额留着」。

**来源**：`d1995558`、`7be4c3b9`（按域覆盖，issue #147）、`5ee3b8fe`。

**本地现状**：`upstream/internal/pool/pick.go:69` 只有 `creditFloor` 过滤；没有
`reserveCredits`，没有按域覆盖。配置 `pool` 段里搜 `reserve_credits` 为 0 命中。

**建议动作**：`pick` 的候选过滤加一层 `credits <= reserve` 剔除；用 `*int64`
区分「键缺席 = 默认 10」与「显式 0 = 关闭」；按域时 `reserve_credits_by_realm`
优先，未写的域回落全局值；tier 0（免费）模型不受限。

参考仓的判据只有一行，但三个前提都不能少：

```go
func (p *Pool) reserveBlocked(e *entry, modelFree bool) bool {
    if modelFree { return false }
    t := p.reserveThreshold(e.a.Realm())
    return t > 0 && e.creditsTotal > 0 && e.credits <= t
}
```

`e.creditsTotal > 0` 是「**余额已知**」的哨兵：从未查过余额的号（刚装机、
`credits == 0` 但 `creditsTotal == 0`）不受影响，否则全新部署会看起来整池不可用。
本地 `entry.go` 只有 `credits` / `creditsExpiring`，**没有 `creditsTotal`**——
移植时要么先加这个字段（它同时是面板「总额度」的展示口径），要么用一个显式的
`creditsKnown bool`，别直接用 `credits > 0` 代替：那会把「余额真的 0」和
「还没查过」混成一类。

**两处容易漏的点**：

1. **全冷却兜底路径也要判**（`5ee3b8fe` 就是补这个）。本地 `pick.go` 的兜底分支
   会把「健康候选全被拦净」时的号捞回来；如果兜底不看 reserve，刚停牌的号会被
   重新选中接付费模型，reserve 形同虚设。更糟的是 `ServableForRealm` 按 reserve
   判「不可服务」，于是出现 `healthz` 报不可用、真请求却还能选到号的口径裂缝；
2. **免费模型豁免**：参考仓用 `modelFreeOf`（上游目录倍率 == 0）判断；本地没有
   这个函数，最接近的是 `pick.go:110` 的 `costTier`（`modelCostOf` 的实测扣费
   分层，tier 0 = 已实测免费）。豁免口径要选一个写死：按「目录倍率」还是按
   「实测扣费」，两者在限免期会给出不同答案。

**成本与风险**：低。语义边界要写进文档，否则会和 `credit_floor` 混淆。

---

### G-P1-6　`pool.account_priority` / `account_share`

**能力**：

- `account_share`：uid → 归一化流量占比。配了占比的号**独占本层流量**，按 share
  抽签；不在占比表里的号不参与这一层。优先级高于 `prefer_expiring`——配了占比的
  号独占本层，到期优先只对没配占比的号生效。
- `account_priority`：uid → 优先级层。高优先层的号先用完，才轮到下一层。

**来源**：`90eb0479` `feat(pool): 账号优先级与账号占比（issue #62）`。

**本地现状**：`auth.Weight` + `pool/pick.go` 的 `weightOf` 只有三个因子：
credits 占比、快过期积分占比、闲置补偿；没有 uid 维度的优先级或占比。

**建议动作**：先做 share（`pickByShare`：权重 = share，**不走 top5 截断**，否则
比例会失真），再做 priority。两者都要在 `/status` 或面板可见，否则运维无法验证
「我配的 30% 真的是 30%」。

**顺序是硬要求**（参考仓踩过）：

1. `account_priority` 的 `prioritizeLocked(cands)` 放在**成本分层之前**——人的
   显式配置压过自动启发式；
2. `account_share` 的 `sharePoolLocked(candsAll)` 放在**top5 截断之后**，且必须用
   **截断前的 `candsAll`**：截断按权重取前 5，低占比号会永远进不了短名单；
3. 两者都在「快过期虚拟实例加权」之前——显式占比压过自动启发式；
4. 占比层内号全不可用（冷却 / 在途满 / 停牌已被逐出）时**自动让位**回既有加权
   路由：占比是分配偏好，不是排他锁，不能把请求饿死。

零配置时两个函数都原样返回候选，对现有选号零影响——这一条要写成测试。

**成本与风险**：中。会直接改变现有流量分布；配错一个号就会把流量全压到它身上。
建议加「配置校验：share 之和必须 > 0，非正值剔除」。

---

### G-P1-7　`pool.model_fallback`（6004 等价降级）

**能力**：只在 **6004**（模型级限流）时，同账号把请求改道到等价模型再试一次；
限流解除后自动回原模型，不写持久状态。语义是「同一底层能力、只是计价不同」，
便宜的那个被限流时改走稍贵的继续服务。

**来源**：`0eb9e37d` `feat(server): 模型降级路由 model_fallback——6004 限流时同账号改道等价模型`、
`9b9174b1`（支持带域前缀的键，issue #127）。

**本地现状**：**没有**。另一份清单把「等价模型降级」标为已覆盖，实际那是 Python
`server/services/modelmap.py` 的**别名映射**：`target_for()` 把客户端模型名换成
真实模型名（`FALLBACK_KEY = '*'` 做兜底），是「请求入口的改名」，不是「运行时
的降级」。Go `handler.go` 对 6004 只做模型级冷却（`CooldownSoftForModel`），
然后换号。

**建议动作**：参考仓有**两个**触发点，只做第一个会在最需要降级的场景失效：

1. **上游返回 6004 之后**：先按**原模型**罚账号/记冷却，再同账号改道等价模型重试。
   关键是把该账号从 `tried` 里移除——降级是「换模型」不是「换号」，同一账号仍应
   有机会；
2. **选不到号时（`PickExcludingForRealm` 返回 nil）**：此时全池该模型都在 6004
   冷却里，如果只在「收到 6004 之后」降级，这里会**先报 503、根本走不到降级**。
   所以 `acct == nil` 分支也要尝试切模型，然后 `continue` 重新进入选号。

实现上要维护**两个模型变量**，这是最容易做错的地方：

- `curModel`：本轮**实际使用**的模型（选号 / 出站 body 重写 / 成本记账 / 提示语）；
- `bareModel`：**冷却记账**口径，始终是原模型。

把冷却记到等价模型名下，会把本来好好的等价模型也冷却掉，降级就白做了。
另需一个 `fallbackTried` 集合防 `A→B→A` 循环（与按账号去重的 `tried` 正交）。
`fallbackTo()` 里的拒绝条件：未配置 / 已试过 / 自指 / 目标被 hidden / 目标不在
allowed 白名单——最后两条让降级不能成为绕过模型策略的后门。

只对 6004 生效（11102 换模型也救不了；11101 / 普通 429 / 5xx 是账号级或瞬时问题）。
键查找顺序是**先 `realm+":"+model` 再裸名**（参考仓 2026-10-25 实案：只查裸名会
让 `global:xxx` 这类前缀键整表失效）。

**成本与风险**：中。降级目标必须是同能力模型，否则是**静默换模型**，用户拿到
的答案质量会变；默认 `nil` = 不降级，对老配置零影响。

---

### G-P1-8　`pool.balance_window` 窗口用量调度

**能力**：记录每号在窗口内的 token 用量，按用量**反比降权**，把热点号打散到
闲置号上，避免一个号烧到 6004 而同期其他号闲置。属软降权：`credit_floor`、
`account_priority`、`account_share` 这些硬语义不受影响。

**来源**：`b2d130d8` `feat(pool): 窗口用量调度，按 token 用量反比降权打散热点号（issue #112）`。

**本地现状**：无。`weightOf` 的三个因子（`pick.go:312` 起的注释块）只有
credits 占比、`creditsExpiring` 占比、闲置时长，全部是**当前状态**，不看窗口内
已消耗的 token。

**建议动作**：加按号的窗口计数器（参考仓是**翻滚窗口**，从窗口内首次记账起算，
不是滑动窗口——跨边界的最后一段会短暂少算，省掉每秒桶的复杂度）；`weightOf`
乘一个 `1 / (1 + used / mean)` 因子，`mean` 取**同层平均用量**（`sum/n`），
而不是固定阈值：量纲自洽，换池规模或模型倍率都不用调参；全员零用量时除数恒
`1`，行为与旧版逐字节一致。

三个容易做错的地方：

1. 这个因子要套**两处**——top5 排序与实际抽签。只套排序的话，penalty 只影响
   谁进短名单，不影响抽签概率，热点号仍会被抽中；
2. **只降权不排除**：极端热点权重趋近 0 但永不为 0。需要硬隔离就用
   `account_priority` / `account_share`；
3. 配置 `pool.balance_window`（`"0"` = 关闭）关闭时**不记账**，不是记了再乘 1。

注意与 `expiring_soon` 的加权叠加顺序，否则两个因子会互相抵消。

**成本与风险**：中。需要新的计数器与过期清理；窗口长度配得太短会让权重抖动。

---

### G-P1-9　`/v1/models` 的 models.dev 形状 + listing 补全

**能力**：在 `/v1/models` 条目上**追加** models.dev / OpenRouter 词表的能力声明，
让只认这套词表的客户端（如 magpie）能识别「能不能看图」「能选哪几档思考」：

- `modalities`：`{"input": ["text"] + (["image"] if supports_images), "output": ["text"] 或 ["image"]}`；
- `limit`：`{"context": <context_length>, "output": <max_output_tokens>}`，只搬运不计算；
- `tool_call` / `reasoning` 布尔；
- 三条硬规则：纯追加（不覆盖原有字段）、同源派生（不重复算上下文/输出上限）、
  不编造（没有数据源的字段整体省略）。

**来源**：`7490cfbf` `feat(server): /v1/models 追加 models.dev 形状能力声明 (#119)`；
参考文件 `internal/server/modelsdev_shape.go`。

**本地现状**：

- Go：`handler.go:352` 的 `addListingCompat` 只补 `modalities.input`（且只在
  `supports_images == true` 时）与 `supported_reasoning_levels`；**没有**
  `modalities.output`、`limit` 对象、`tool_call`、`reasoning` 布尔；
- Python：`server/routers/gateway.py:966` 调 `_listing_compat_models`（定义在
  L1203），口径与 Go 的 `addListingCompat` **基本一致**——同样只有
  `modalities.input`（同样只在 `supports_images == true` 时补）、
  `supported_reasoning_levels`、`supports_reasoning`，同样没有 `output` /
  `limit` / `tool_call` / `reasoning`；
- 两边都缺 models.dev 独有键，**不是「谁比谁新」而是两边都没做**；
- 参考仓的实现还多两样本地完全没有的：`reasoning_options`（档位列表 +
  `{"type":"toggle"}` 的关闭开关，把 `off`/`none`/`disabled` 从档位里折出去，
  避免客户端把 "off" 当成一个档）与 `imageOut` 分支（出图模型
  `output=["image"]` 且整段省略 `limit`）。

**建议动作**：Go 侧新增 `applyModelsDevShape`，Python 侧同步补同一份键；两边都
只追加、不覆盖。`limit` 直接搬已有的 `context_length` / `max_output_tokens`，
出图模型 `output=["image"]` 且不写 `limit`。`reasoning_options` 只在有档位时才
写，且要把关闭态折成 `{"type":"toggle"}`，不要混进 `values`。

**成本与风险**：低。唯一要守住的是「纯追加」——任何覆盖都会破坏现有客户端。
参考仓的验收口径是「原有输出逐字节不变」，本地也应照此写测试。

**状态**：已落地（Python 侧）。`_listing_compat_models` 现在补 `modalities.output`、
`limit`、`tool_call`、`reasoning`、`reasoning_options`，出图 / 出视频模型省略
`limit`；只合并平台模型与上游目录各一次，不重复派生。Go 侧 `addListingCompat`
仍未补这些键。

> 与 **G-P1-17** 的关系容易混淆：「关闭思考」这一个语义在参考仓要写进**三套**词表，
> 三种写法——models.dev 的 `reasoning_options` 里是 `{"type":"toggle"}`；
> magpie 私有方言 `supported_reasoning_levels` 里是 `{"effort":"none"}`
> （`off` 不被它的档位排序识别）；既有字段 `reasoning_supported_efforts` 里是
> 字符串 `"off"`。三处都要写，不能只写一个，也不要把 `off` 混进 models.dev 的
> `values` 数组。

---

### G-P1-10　`POST /admin/tasks/{name}/run`

**能力**：在 `admin.enabled` 下暴露任务触发口：`checkin` / `activity` /
`keepalive` / `travel` / `growth`。参考仓是**异步**语义——立刻回 `202 Accepted`
`{"task": name, "status": "started"}`，任务在后台 goroutine 里跑，**不返回**
每号结果摘要（结果看日志或 `/status`）。未知任务回 404 并列出已知名字，
同名任务已在跑回 409 `busy`。

**来源**：`0662608b`；参考文件 `internal/server/admin_tasks.go`。

**本地现状**：只有 `POST /v1/balance/refresh`（`handler.go:193`，且仅在
`Scheduler != nil` 时注册）。签到 / 活跃 / 保活 / 旅行 / 成长没有 HTTP 触发口；
Python 面板靠 `server/routers/accounts.py:1705` 的 `POST /task-run` 走
`upstream/scripts/task_runner.py`。

**建议动作**：`admin.enabled` 下注册 `/admin/tasks/{name}/run`，name 走白名单
映射到已有的 `RunCheckinNow`（`scheduler.go:422`）/ `RunActivityNow`（L702）/
`RunKeepaliveNow`（L946）/ `RunTravelNow`（`travel.go:65`）。`growth` 目前没有
独立的 `RunGrowthNow`——它挂在 `runActivity` 里（`scheduler.go:750`），要么加一个
只跑 `claimGrowthRewards` 的入口，要么先不暴露 growth。

参考仓用**按任务名的互斥表**（`taskRunning[name]` + `sync.Mutex`）防重入，比复用
scheduler 的 `ErrBusy` 更细：`checkin` 在跑不妨碍同时手动触发 `keepalive`。若本地
坚持复用 `ErrBusy`，就只能全 scheduler 串行，面板体验会差一截。

**成本与风险**：低到中。要防「面板连点两次触发两轮全池请求」——按任务名加互斥，
或直接返回 409。

---

### G-P1-11　`pool` 模型锁视图 + 手动开关 + 套餐分类

**能力**（三件独立的小事，按此顺序做）：

1. `modelview`：模型 × 域的聚合行——模型名、realm、总数、可服务数、锁定数、
   状态（`locked` / `starved` / `partial`）、最早解锁时刻、全部解锁时刻、锁因。
   只读，面板「模型锁池」视图直接用。与参考仓的 `ModelBlocked`（单次请求失败时
   才回答「这个模型此刻是不是全池被挡」）分工：这一份是全清单版本，不必先失败
   一次才知道哪些模型被锁。本地对应的「单次失败」回答是 `handler.go:1187` 的
   `no_healthy_account`，只区分「没号」不区分「被模型冷却挡住」。
2. `toggle`：人工把某个 `(账号, 模型)` 组合**永久**关掉，直到手动解除。与自动
   机制（6004 限流 / 11102 无此模型）语义正交；**手动优先**——自动恢复不能打开
   手动关掉的组合。存储只存被关闭的组合（稀疏），不存全矩阵。
3. `plan`：从上游积分包名判定「免费版 / 体验版 / 活动号 / 标准版」，用关键词
   宽松匹配（上游随时改文案），匹配不上返回 `unknown`，不猜。

**来源**：`545f706b`（modelview）、`0eb9e37d`（toggle）、`cac595a9`（plan）。

**本地现状**：

- `pool` 没有 `modelview.go` / `toggle.go` / `plan.go`；
- `/status` 的账号行有 `RateLimitedModels`（`entry.go:79` 的 `RateLimitedModel` 切片，
  含 `Model` / `Until` / `ResetAt` / `Reason`），但**没有**按模型聚合的视图；
- 没有人工永久关闭组合的入口；`/admin/accounts/{uid}/models/{model}/available`
  （`admin.go`）只能**清除**已有冷却，不能主动关闭；
- Python 侧没有套餐分类（`server/services` 里搜不到 trial/standard 的包名判定）。

**建议动作**：modelview 先做（只读、零风险）；toggle 第二（要写进 `state.json`，
与 G-P0-1 一起做）；plan 最后（纯展示，收益最低）。

toggle 的存储形态值得先定下来：`stateAccount` 加 `model_off`
（`map[model]stateModelOff`，`{since, note}`，`omitempty`），**只存被关闭的组合**
——全矩阵是「账号数 × 模型数」，号一多就膨胀。`model` 存**裸名**，不存
`cn:` / `global:` 前缀：前缀是网关侧路由协议，同一账号的域固定，带前缀存会在
「模型改名 / 换域」时对不上，剥前缀由调用方负责。

面板侧入口在参考仓是**一个** POST（`internal/panel/panel.go:1394` 的
`modelToggle`），body `{model, off, note}`，`off` 为真即关、为假即开，返回
`{ok, uid, model, off, list}`。`model` 接受带前缀形式（`cn:gpt-4`），入库前统一
剥前缀。本项目的面板是 Python，所以 Go 侧只要提供 `/admin` 下对应写接口，
面板路由照既有 `/admin/*` 风格接即可。

**成本与风险**：中低。toggle 的「手动优先」规则必须写死，否则「我关了它，一次
自动恢复又开了」会让人无法信任这个开关。

---

### G-P1-14　`upstream.dump_dir` + `dump_max_bytes`

**能力**：显式配置目录时，每个 chat 请求落一个自包含文件——出站请求体 + 上游
原始响应字节，不经任何改写。单文件封顶（默认 8 MiB，**请求片段 + 响应体合计**），
文件名 `20060102-150405.000-<realm>-<uid前8位>.log`（可排序、不落完整 UID）。
默认空 = 不落盘、零开销。

还有一个独立的上限容易被漏掉：**请求体片段只写前 256 KiB**
（`dumpRequestMax = 1 << 18`，可被 `DumpRequestMax` 覆盖）。原因是长会话会把
`tools` 排在几百条 `messages` 之后，不截断的话请求片段就能吃光整个 8 MiB 配额，
响应一个字都留不下。

**来源**：`2892e6a8`（`WB2A_DUMP_UPSTREAM`，issue #149）、`575611b5`
（`upstream.dump_max_bytes`，issue #44）；参考文件 `internal/upstream/dump.go`。

**本地现状**：只有 `handler.go:609` 的 `WB2A_DUMP_REQ`：

- 固定阈值 4 MB（`dumpReqMinBytes`，`handler.go:108`）；
- 固定路径 `/app/data/last_request.json`，Windows 与容器外都不可用；
- 只落**入站**请求体，不落上游响应，排障时看不到上游到底回了什么。

**建议动作**：加 `upstream.dump_dir`（空 = 关）+ `dump_max_bytes`（默认 8 MiB）；
在出站响应包装处落「请求体片段 + 原始 SSE 字节」；保留现有 `WB2A_DUMP_REQ` 作为
轻量模式（只落入站请求体）。落盘用 `O_EXCL`，同名不覆盖；`MkdirAll` 与
`OpenFile` 失败都只 WARN 后**原样透传**，不能让排障开关把正常请求打挂。

**成本与风险**：低。正文含用户提示词，默认必须关；落盘失败只 WARN，不影响请求。

---

### G-P1-17　`/v1/models` 的思考声明：`can_disable_thinking` + `off` 档位

**能力**：`/v1/models` 里三处声明要与网关**实际行为**一致：

1. `can_disable_thinking`：该模型是否允许关思考（`thinking:{type:"disabled"}` /
   `effort:"off"`）；
2. `reasoning_supported_efforts` 里要能选到 `off`——`off` 是**开关不是档位**，
   上游的 `supportedEfforts` 本来不含它，但网关接受它，客户端要看到它才会把它当
   合法选项；
3. `reasoning_default_effort` 要写**网关实际生效**的默认档，不是上游自己的默认档。

第 3 条只在网关有档位策略层（M-B-15）时才成立：策略开启时网关会把缺档补成
`thinking.default_effort`（默认 `max`），客户端若按上游的 `high` 预填，正好把网关
的补档抵消掉。策略关闭时保持上游原值（网关不再干预）。

有一个反直觉的收尾：网关默认档解析成 `off` 时，参考仓是**删掉**
`reasoning_default_effort` 而不是写 `"off"`——`off` 不是可发送的档位，写进默认档
会让客户端发出一个语义含糊的值；客户端不填档位时网关自己会关思考。

**来源**：`b3623b59` `feat(server): /v1/models 按网关策略声明思考档位`；参考文件
`internal/server/listing.go`（`declareReasoning`，调用点在参考仓 `handler.go:682` /
`:742`）。

**本地现状**：

- `can_disable_thinking` **完全没有**：`upstream.ModelInfo`（`client.go:1573`）没有
  这个字段，`dynModelEntry`（`client.go:1599`）也没解析，`/v1/models` 自然不输出
  （全仓搜 `can_disable_thinking` / `CanDisableThinking` 0 命中）；
- `off` **能被接受但从不声明**：`payload.go:139` 的 `effortRank` 里 `"off": 0`，
  `thinking.go:169` 的 `disabled` 分支也按「关思考且删 effort」处理——即网关行为上
  允许 off，但 `EffortListing`（`effort_catalog.go:111`）只搬远端/静态档位表，
  不会追加 `off`；
- `reasoning_default_effort` 有，但只是**透传上游值**（`handler.go:462` / `:506`）：
  `EffortListing` 只在「上游默认档恰好在本模型的档位表里」时原样返回，不做任何
  网关侧改写；
- Python 侧同样没有：`server/routers/gateway.py:1203` 的 `_listing_compat_models`
  只补 `modalities.input` / `supported_reasoning_levels` / `supports_reasoning`，
  搜 `can_disable_thinking` / `reasoning_options` 0 命中。

结果是「支持哪些档位」与「能不能关」两份声明互相矛盾：客户端看到 `off` 不在列表里，
就不会给出关闭选项，即使网关完全支持。

**一个会踩的顺序陷阱**：本地**两侧**都是**从 `reasoning_supported_efforts`
派生** `supported_reasoning_levels` 的——Go 是 `addListingCompat`
（`handler.go:352`，每项 `{"effort": e}`），Python 是 `_listing_compat_models`
（`gateway.py:1239`，同样的推导）。如果先把 `off` 追加进
`reasoning_supported_efforts` 再派生，就会产出 `{"effort":"off"}`——而 magpie
那条私有方言的档位排序只认 `none/minimal/.../max/ultra`，`off` 会被忽略，等于
「关闭选项没出现，还多了一条无效档位」。参考仓的做法是**不再从前者派生**：
`supported_reasoning_levels` 由「档位列表 + `disable` 标志」独立构造，`disable`
时插一条 `{"effort":"none"}`，与 `reasoning_supported_efforts` 的 `"off"` 各写
各的。本地移植时照这个拆开最省事，别复用现有的派生逻辑（两侧都要改）。

**建议动作**：

1. `ModelInfo` / `dynModelEntry` 补 `CanDisableThinking`（上游字段名待抓包确认），
   `applyModelInfoFields` 里为真才写出（沿用「零值省略、不编造」）；
2. 在 `EffortListing` **之后**加一层收尾（不要塞进 `EffortListing` 内部——它只负责
   「哪些档位可用」，不认识 `can_disable_thinking`）：为真且档位表里没有 `off` 时
   追加 `off`，去重要**大小写不敏感**（参考仓 `hasEffort` 用 `EqualFold`，与
   payload 侧归一化同口径）；档位表为空时整段不动，不编造。同时把
   `supported_reasoning_levels` 改成独立构造（见上面的顺序陷阱）；
3. 第 3 条**不要单独做**，等 M-B-15 的策略层落地后一起改；在此之前保持透传，避免
   引入「改写了一个还没生效的默认值」这种半成品；
4. 补测试：`off` 追加幂等、无档位表时不编造字段、策略关闭时 default 不变、
   默认档解析成 `off` 时该键被删除而不是写成 `"off"`、`supported_reasoning_levels`
   里出现的是 `none` 而不是 `off`。

**成本与风险**：低。纯追加，不改路由；唯一风险是 `can_disable_thinking` 的上游字段名
要确认——写错就永远是 false，功能静默失效。

**状态**：已落地（Python 侧，第 2、4 条；第 3 条按要求等 M-B-15 策略层）。
`server/routers/gateway.py` 的 `_can_disable_thinking` / `_listing_compat_models`：
显式 `can_disable_thinking` / `thinking.can_disable` 优先，否则从 `thinking_mode`、
档位表 off 族与 `reasoning_options` toggle 等目录信号派生；只在为真时输出
`true`。`reasoning_supported_efforts` 仅在已存在且非空时追加 `off`（大小写不敏感、
off 全家族去重）；`supported_reasoning_levels` 独立构造（关闭态插
`{"effort":"none"}`）；`reasoning_default_effort` 保持透传不动。平台侧补透出
MiniMax 的 `thinking_mode` 与通用网关适配器的 `thinking` 字段。测试在
`server/tests/test_models_listing_compat.py` 的 `ThinkingDeclarationTest`。

---

### G-P2-1　`admin.audit_enabled` + `/admin` 操作审计

**来源**：`0662608b`；参考文件 `internal/server/admin_audit.go`。

**本地现状**：Python 有 `audit_logs` 表与 `GET /audit-logs`
（`server/routers/settings.py:528`）；Go `/admin` 的
禁用 / 启用 / 复活 / 清冷却操作**没有**审计记录。

**建议**：若面板已经记录了所有管理操作，Go 侧可只记「谁在什么时候调了
`/admin/*`」一行 JSONL，默认关。

**成本/风险**：低。

---

### G-P2-4　登录链路版本对齐（`cmd/login`）

Python 登录链已对齐（2026-12-13 复核）：`server/services/realm.py` 的
`LOGIN_VERSION_CN = '5.12.3'` / `LOGIN_VERSION_GLOBAL = '5.12.4'`、
`login_session_id()`（只 CN 给 uuid）、`login_platform()`（CN `workbuddy` /
GL `workbuddy-ai`）、`decorate_auth_url()` 只补缺不覆盖。

**仍未做**：Go 侧 `upstream/cmd/login/main.go` 还停在 `platform=CLI` +
`CLI/2.63.2 CodeBuddy/2.63.2` UA，且缺 `x-domain` / 哨兵头。只补 `version`
会形成半对齐；要动就整条按 `internal/loginsite/loginsite.go` 对齐。

**成本/风险**：低，但要真实抓包复核，不要凭 npm dist-tag 猜。

---

### G-P2-8　上游模型目录指纹监控（`WatchCatalog`）

**能力**：周期对「客户端实际看到的 `/v1/models`」取指纹（条目按 id 排序后
sha256，与顺序无关，任一字段变化即变），变了就经现有告警通道推送；未配通道时只写
日志。首轮只建基线不通知（否则每次重启都报一次「变化」）。配置
`watchdog.enabled` / `interval_seconds`，**默认关**。

为什么要它：上游改目录 / 改能力字段（换模型名、加档位表、改 `can_disable_thinking`、
下架某模型）时，客户端只会表现为「报错」或「选项没了」，看不出是上游改的。盯住
这份指纹，变化能第一时间落到告警，而不是等用户来报。

关键设计是**不新起抓取**：指纹取自网关自己维护、已被各类轮询刷新的那份
`modelList()`，零新增上游调用，而且盯的正是客户端真正拿到的东西（含 hidden /
allowed 过滤后的结果）。

**来源**：`49f9db49`（第 4 件事，移植 ithtelab/workbuddy-manager #295 的最小形态）；
参考文件 `internal/server/watchdog.go`（`WatchCatalog` / `catalogFingerprint` /
`catalogDiff`），调用点 `cmd/server/main.go:600`。

**本地现状**：

- Go 侧**没有**：全仓搜 `WatchCatalog` / `catalogFingerprint` 0 命中；
- Python `server/services/watchdog.py` 有完整的监控骨架——目标列表、HTML/JS
  归一化、sha256 指纹、快照落盘（`_save_snapshot` / `load_snapshot`）、变化判定
  （`_should_notify`）、Webhook / 邮件 / QQ 通道——但它的 `targets` 是**外部页面
  URL**，监控的是页面改版与补偿领取，**不监控模型目录**（搜 `/v1/models` 0 命中）。

**建议**：**不移植 Go 侧实现**，在 Python watchdog 里加一个「内置目标」类型即可——
直接读本机网关的 `/v1/models`（或复用它已有的快照表），走同一套指纹与告警通道。
这样告警只有一条链路、不需要第二份 webhook 配置，也不用把模型目录再抄一份到 Go。

实现时照抄参考仓的三条细节：排序后哈希（否则上游调换顺序就误报）、首轮只建基线、
变化消息只列前若干个新增/下线模型（`catalogDiff` 的做法，避免一条消息刷屏）。

**成本/风险**：低。默认关；唯一要小心的是别和现有页面改版告警互相刷屏——建议
共用「同一目标静默 N 分钟」的抑制逻辑。

---

---

## 建议实施顺序

### 第二批（改流量分布，需要灰度）

一步一发，每步都能在 `/status` 或面板上验证，**不要合并成一个大提交**：

1. `G-P1-5` `reserve_credits`：只改「选号时是否预留额度」，失败面最小，先做；
2. `G-P1-7` `model_fallback`：6004 时同账号改道等价模型。依赖上一步的额度预留，
   否则降级后额度判定会错；
3. `G-P1-6` `account_priority` / `account_share`：直接改权重分布，灰度时盯每号
   QPS 与冷却次数；
4. `G-P1-8` `balance_window`：窗口用量调度，最后做——它需要前四项的计数口径稳定。

### 第三批（观测 / 管理，按需）

`/metrics`（`G-P1-2`）→ `/admin/tasks/*`（`G-P1-10`）→ modelview / toggle / plan
（`G-P1-11`）→ `budget`（`G-P1-4`，依赖 credit 累加，放最后以免「闸做了但看不见它
在拦什么」）。

**已落地**（纯追加，随时可做）：`/v1/capacity`（`G-P1-1`）、models.dev shape
（`G-P1-9`）、会话亲和的 `X-Conversation-ID` 键、组合选路现场
（`request_logs.combo_route`）、`can_disable_thinking` + `off` 档位（`G-P1-17`，
第 3 条待 M-B-15）、组合容量感知选路（默认关闭开关）。

**纯追加、随时可做**：`dump_dir`（`G-P1-14`）。

### P2 剩余

`admin` 审计（`G-P2-1`）、登录链路版本（`G-P2-4`）、目录指纹监控（`G-P2-8`）
成本低但优先级低，按需。

## 明确不做

| 项 | 理由 |
|---|---|
| `G-P2-2` `livecfg` | `docker restart` 到可用约 0.45s，不值得引入并发快照 |
| `G-P2-3` `httpauth` | 本地已是常量时间比较，收益近乎为零 |
| `G-P2-5` `internal/probe` | 开发期测量工具，不进发布链路 |
| `G-P2-6` `internal/updater` | 二进制自替换与容器部署冲突 |
| `G-P2-7` Go 侧 `reqlog` / `usage` / `balance` / `credithist` | Python 侧已有等价观测，Go 再记一份是重复 |
| `G-P1-13` `models.aliases`（Go 侧） | Python `modelmap.py` 已覆盖非直连路径；只有确认「直连 Go 也要别名」时才做，且优先由面板镜像进 `config.json` |
| Go 侧 `/v1/responses`、`/v1/messages`、媒体、search / fetch / MCP | 外部协议入口在 Python 面板侧，Go 只做 chat 主链路 |
| uTLS / TLS 指纹、头顺序 | 收益不明确，维护成本高 |
| 10105 网页活跃自救 | 已判定不做（见 `M-P2-8`） |
| Windows README 段落 | 与代码无关 |

## 维护

1. 真正移植一项后，在 `docs/reference/workbuddy-panel-ref.txt` 写清「提交号 + 只取了哪部分」；
   如果只取了一个提交的一部分，注明「部分同步」，避免下次误以为整提交已合入；
2. 推进状态：`python dev/refs_status.py mark misakano --anchor <已取提交> --checked <HEAD>`；
3. 本页只加「还没做」的条目；做完的从本页删除，历史交给 git；
4. 这是**分析结果**，不是承诺：优先级随线上问题变化，实施前再核对参考仓当时的最新实现。
