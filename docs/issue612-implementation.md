# issue #612 相关处理：实现说明

对应 `ithtelab/workbuddy-manager#612` 的合理部分，在本项目分两层实现，**默认都关闭**。

## 1. 网关固定接单人数（`pool.active_account_limit`）

- 配置：`config.json` → `pool.active_account_limit`，0 关闭，1–100 开启。支持热加载（2 秒轮询）。
- 面板入口：「设置 → 上游配置 → 并发与熔断 → 固定接单人数」；「单账号接单」也一并开放开关，对应 `pool.single_account`。
- 语义：
  - 以单个网关进程 × 版本（`cn` / `global`）为单位，首个请求到来时按正常加权选号选定 1 个成员并一次性补齐 N 个（其余按 UID 稳定排序补位），名单随 `state.json` 保存（`active_by_realm`），重启沿用。
  - 名单外账号不接聊天请求，但仍留在池中照常执行签到 / 保活 / 活跃等定时任务。
  - 手动停用（`manual_disabled`）或文件被停用 / 移除后，从名单释放，等在途请求结束，由后续请求或轮换调度器补位。
  - 成员处于冷却、限流、需重登、受限、并发占满时**仍占名额**，不借全冷却兜底或请求级重试换到名单外账号。
  - 开启 `single_account` 时优先按单账号（每版本 1 个）处理。
  - `/status` 新增 `active_accounts: {limit, cn, global}`（只报数量）。
- 管理端点（`admin.enabled=true` 时注册）：
  - `GET /admin/accounts/active/{realm}` → `{realm, uids, active_accounts}`
  - `PUT /admin/accounts/active/{realm}`，body `{"uids":["..."]}` → 原子替换该版本固定名单，旧成员在途请求排空后新名单生效；名单不能超过上限，只能包含存在且属于该版本的账号。
- 主要文件：`upstream/internal/pool/active_accounts.go`、`pool.go`、`single_account.go`、`pick.go`、`availability.go`、`state.go`、`cooldown.go`、`entry.go`、`persist.go`、`cmd/server/config.go`、`cmd/server/single_account_reload.go`、`internal/server/admin.go`、`internal/server/handler.go`。

## 2. 面板活跃账号周期轮换（`server/services/activerotation.py`）

- 仅当目标分组的网关已开启 `pool.active_account_limit > 0` 且管理接口可用时接管；不满足则跳过该分组。
- 配置存数据库设置 `active_rotation`：
  - `enabled`（默认 `false`）
  - `interval_days`：1 / 2 / 3 / 5 / 7，默认 2
  - `threshold`：候选实时积分下限，默认 100，0 = 不判活
  - `retry_minutes`：候选不足后的补位重试间隔，默认 15
- 状态存 `active_rotation_state`（按 `分组ID:版本` 记录 `last_rotation`、`participated`、`pending_old`、`retry_at`）。
- 行为：
  - 每 60 秒巡检一次；日常只读 `/status` + 管理端名单接口，不请求腾讯。
  - **异常替换**：活跃账号 `disabled`、未到期的 6004 模型限流（`rate_limited_models` 或 `cool_reason` 以 6004 开头）时立即替换该成员，不必等周期。
  - **周期轮换**：到期整批替换当前名单。候选排除当前名单、`manual_disabled`、`disabled` 与在限流中的账号；排序为「未参与过调度优先（按添加时间从早到晚），其次按最后参与时间从旧到新」；预选时调用实时积分查询判活（失败或低于阈值跳过）。
  - 替换通过 `PUT /admin/accounts/active/{realm}` 原子更新名单；旧成员在途请求由网关排空后才换入新成员。**不改 `manual_disabled`**，签到与保活不受影响，也不重启任何容器。
  - 候选不足时先替换能换的名额，记录下来剩余 `pending_old` 与 `retry_at`，到重试时间再补位；整批完成后才记录 `last_rotation`。
- API（管理员可写，登录用户可读配置）：
  - `GET /api/settings/active-rotation`
  - `PUT /api/settings/active-rotation`
  - `POST /api/settings/active-rotation/run`（立即巡检一轮）
- 设置页入口：设置页顶部新增「活跃账号周期轮换」卡片（`web/components/common/settings/ActiveRotationPanel.tsx`，管理员可见）。
- 服务启动：`server/main.py` 中 `activerotation.start_scheduler()` / `stop_scheduler()`。

## 3. 回归测试

- Go：`upstream/internal/pool/active_accounts_test.go`、`upstream/cmd/server/active_accounts_test.go`；`go test ./...` 全绿。
- Python：`server/tests/test_active_rotation.py`（配置校验、周期轮换、异常替换、候选不足补位、积分判活、未开启跳过、配置字段校验）。
- 前端：`web` 下 `npx tsc --noEmit` 通过。

## 4. 仍未覆盖（超出合理范围）

- 按出口 IP / 代理线路分别限制活跃账号数（当前按网关进程 × 版本固定名额）。
- #612 原外置调度器的「先停旧号（manual_disabled）、再启新号」顺序；本实现用固定名单原子替换 + 在途排空达到等价效果。