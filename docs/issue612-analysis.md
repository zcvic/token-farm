# 结论

> **更新（2026-12-31）**：本项目已实现 #612 的合理部分——网关侧 `pool.active_account_limit`
> 固定接单人数（`upstream/internal/pool/active_accounts.go` 等，默认关闭）；面板侧
> `server/services/activerotation.py` 活跃账号周期轮换调度器（设置页「活跃账号周期轮换」，
> 默认关闭），覆盖异常替换、周期整批轮换、候选预选、实时积分判活、部分替换与补位重试。
> 仍未实现：按出口 IP 分组限制名额（当前按网关进程 × 版本固定名额）、`manual_disabled`
> 方式的「先停旧号再启新号」（改为原子替换网关固定名单，排空在途请求后生效）。
> 下文为实施前的核查记录，保留作背景。实施细节见 `docs/issue612-implementation.md`。

本项目（token-farm v1.7.0）**没有**实现 GitHub issue `ithtelab/workbuddy-manager#612` 描述的「按出口 IP / 上游固定 2 个账号参与调度 + 周期轮换」整套方案。

只有其中**部分底层能力**重合，且缺最关键的两块：固定接单人数（N=2）和周期轮换。

## issue #612 的方案分解

该 issue 是作者 zml939311350-eng 分享的自用运维方案（外置调度器，不改管理端/上游容器）：

1. 每个出口 IP / 上游下同时参与调度的账号固定 2 个，其余账号 `manual_disabled` 留在池中，不接聊天请求，但签到、保活等定时任务照常执行；
2. 用外部调度器通过管理端 HTTP 接口维护这 2 个活跃名额：日常只读本地 `/status` 检查、不请求腾讯接口；
3. 活跃账号出现系统禁用、需重登或未到期 6004 模型限流时自动替换；
4. 到达设定时间按周期（每天/2/3/5/7 天）整批轮换；
5. 替换前从停用账号中预选候选并做实时积分判活，「先停旧号、再启新号」，候选不足时部分替换、15 分钟后重试补位；
6. 预选优先从未参与调度过的账号（按添加时间从早到晚），其次按最后参与调度时间从旧到新；
7. 全程不修改、不重启管理端和上游容器。

## 本项目的对应情况

| 能力 | 本项目 | 位置 / 说明 |
| --- | --- | --- |
| `manual_disabled` 只摘对话流量、签到保活照常 | **有** | `server/services/wb2api.py:857`、`server/routers/accounts.py:3772`（`/api/accounts/{filename}/disabled`），上游 `admin.enabled` 未开时回退改名 `.disabled` |
| 管理端 HTTP 接口读 `/status`、启停账号 | **有** | `GET /api/upstream/status`（`server/routers/accounts.py:859`）；`POST /api/accounts/{filename}/disabled` 与 `/api/accounts/batch-disabled` |
| 6004 模型级限流识别与冷却、换号重试 | **有** | `upstream/internal/upstream/client.go:423`、`upstream/internal/session/session.go`、`upstream/internal/pool/` |
| 单账号接单 `pool.single_account`（每版本 1 个） | **有**（上游内核） | `upstream/config.example.json:88`、`upstream/cmd/server/config.go:215`、`upstream/internal/pool/single_account.go`、`upstream/cmd/server/single_account_reload.go`。但**面板设置页未开放该开关**：`web/app/(main)/settings/layout.tsx` 的 `POOL_FIELDS` 与 `server/services/wb2api.py:2134` 均无该键 |
| 固定接单人数 N（如 2）/ `pool.active_account_limit` | **无** | 上游 `cmd/server/config.go` 与 `internal/pool/` 均无；面板 `POOL_FIELDS` 无；`web/`、`server/` 无相关字段 |
| 周期轮换（每天 / 每 N 天整批换活跃账号） | **无** | `server/main.py:90-139` 的调度器只有任务/续期/冷却清理/每日计划/抽奖/备份/监控/更新，无账号轮换调度器 |
| 异常自动替换（系统禁用、需重登、6004 时换名额） | **无** | 活跃名额概念不存在，`server/services/accountrisk.py` 只做刷新退避与告警，不切换到候选账号 |
| 按出口 IP / 代理线路统计活跃账号数并限流 | **无** | `upstream/internal/upstream/transport.go` 的 `Proxies` 只是「线路名 → 代理地址」表，`Auth.ProxyName` 绑定线路；无按出口 IP 的活跃名额约束 |
| 候选预选、实时积分判活、先停旧再启新、15 分钟补位 | **无** | 无对应实现 |

### 近似但不同的实现（容易误认）

- `pool.max_in_flight` / `max_in_flight_global`（`upstream/internal/pool/pool.go:234-265`）：限制的是**每个账号**的在途请求数，不是「每个出口 IP 上挂几个活跃账号」。
- `pool.single_account`（`upstream/internal/pool/single_account.go`）：按版本固定 **1 个**主账号，不是「每个出口 IP 固定 N 个」；且面板未开放入口。
- `wafIPGate`（`upstream/internal/server/wafip.go`）：在 60 秒内同一出口 IP 出现 2 个不同 UID 且触发 WAF 403 时，**被动**中止本请求的换号重试并 fail-fast 60 秒——是反应式的风控熔断，不是主动的活跃名额上限或轮换。
- 代理池策略 / `interval_seconds` 粘性重选（`server/services/proxyroutes.py:611-637`、`server/services/config.py:514-572`）：轮换的是**一个账号走哪条出口线路**，不限制一条线路上有多少账号同时接单。
- `checkinpacing` / `taskpacing`：批量签到、任务的节奏与并发控制，不涉及接单活跃集。
- `auto_assign`（`server/services/proxyroutes.py:474`）：一次性的批量绑定，不持续维护名额。

后台核查逐文件确认：`upstream/internal/pool/` 全目录中 `ProxyName` 仅出现在 `single_account.go:174,184`（`ReplaceDisconnected` 要求候补账号绑定另一条已配置线路，属单次转交条件，不是按 IP 计数）；`server/main.py:90-139` 启动的调度器里没有任何账号轮换调度器；`server/services/grouppool.py` 在本仓不存在（上游参考仓的模块，未移植）。

## 与上游参考仓（workbuddy-manager）的差距

上游在 v2.18.0（2026-12-29，补丁 `0113-session-recovery-model-waits-and-account-limits.patch`）加入了 **「固定接单人数」**：`pool.active_account_limit`（0–100，默认 0 关闭；填 2 则国内版/国际版各固定 2 个接单账号），手动停用或移除成员后在途请求结束再补位；限流/需重登/受限账号仍占名额；定时任务不受影响。新增 `internal/pool/active_accounts.go` 与 `/status` 的 `active_accounts` 字段，面板「设置 → 上游配置 → 并发与熔断」有对应入口。

本仓 `docs/reference/workbuddy-panel-ref.txt` 显示参考源同步到 2026-12-30 晚间（upstream `74e03a26..5cfaa64a56`），但 `0113` 属于上游 `debc092a9b` 批次的一部分；`docs/reference/workbuddy-panel-ref.txt:1757-1764` 明确把 `debc092a9b` 的大部分列作「未同步评估」，补丁上下文与本仓 v2.17.0 fork 树不一致（`git apply --check` 失败），故固定接单人数未移植。上游的「周期轮换」功能在 v2.19.4 中同样没有——#612 提到的周期轮换仍是用户侧外置调度器方案。

## 可复用的现有接口（若要做外置调度器）

- 只读状态：`GET /api/upstream/status`（转发上游 `/status`，含 `accounts[].manual_disabled` / `disabled` / `cool_remaining_sec` / `rate_limited_models` 等）
- 启停：`POST /api/accounts/{filename}/disabled`，body `{"disabled": bool, "reason": "...", "reload": bool}`；批量 `POST /api/accounts/batch-disabled`
- 查积分：`POST /api/accounts/{filename}/credits`、`POST /api/accounts/refresh-credits`
- 权重/排序：`PUT /api/accounts/{filename}/weight`、`PUT /api/accounts/order`

注意：`/api/accounts/{filename}/disabled` 等管理接口需要管理员登录态（`security.require_admin`），且上游需开启 `admin.enabled` 才能走 `manual_disabled` 语义（否则回退为改名停用，定时任务也会停）。
