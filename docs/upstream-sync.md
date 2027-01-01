# 上游源码的布局与同步（维护者）

本项目是**单仓**：面板（Python / Next.js）与上游网关（Go，`workbuddy2api`）在同一个
git 仓库里，上游源码就是 `upstream/` 这个普通目录。

> 这篇文档是维护者文档，不进发布包。发版流程本身见
> [release-process.md](release-process.md)。

## 为什么放在同一个仓库

早先上游放在独立仓，用「快照资产 + 顺序补丁 + `deploy/upstream-pin.json`」对齐。
那种方式的代价：每次改上游都要重打资产、重传 Release、更新 pin 与 sha256；补丁顺序
切片，上下文一漂移就要人工重做（`patch does not apply`）；面板与上游的改动没法放在
一起看。

现在源码就在同一棵树里：改完直接提交，发布包用 `git archive HEAD:upstream` 导出，
不从任何外部地址下载源码。

## 布局

```text
upstream/
  cmd/ internal/ scripts/       Go 源码、测试与运行时脚本
  Dockerfile docker-compose.yml 上游自己的构建与容器定义
  LICENSE                       MIT，版权归原作者 —— 必须保留
  config.example.json           示例配置（真实 config.json 不入库）
  login.sh signin.sh …          Dockerfile 会打进镜像的入口脚本
  start/stop/status-*.cmd       Windows 原生启动脚本
  .gitignore                    运行时数据的兜底忽略
```

上游自带的开发辅助与测试脚本（`dev.sh` 与
`scripts/test_*.{py,sh}`）随 fork 基线保留、不影响运行；账号运维与签到仍可用
`acct.sh` / `checkin.sh`，面板里也有对应入口。

**永远不要提交**（根 `.gitignore` 与 `upstream/.gitignore` 都锚定了）：

| 路径 | 为什么 |
|---|---|
| `upstream/config.json` | 含 `api_key` |
| `upstream/auths/` | 真实 CodeBuddy 账号授权凭据 |
| `upstream/data/` | 上游运行时数据 |
| `upstream/backups/` | 备份含授权 |
| `upstream/.apikey`、`.server.pid`、`*.log` | 运行期生成的密钥 / 进程号 / 日志 |

`upstream/LICENSE` 与版权声明必须随包分发：再发布时不能删。

## `.upstream-id` 从哪来

发布包里的 `upstream/.upstream-id` 是**发布时派生**的，不在仓库里存值：

```text
.upstream-id = sha256(ASCII(git rev-parse HEAD:upstream))
```

也就是「上游目录树对象 id 的 sha256」，64 位小写 hex。CI（`.github/workflows/
release.yml`）与 `windows/launcher/build.ps1` 用同一算法、同一字节（末尾一个 LF）。

- 同一份内容永远得到同一个值，与构建时间、机器、平台无关；
- 面板用它判断「这次更新是否需要同步上游」，上游镜像把它打成
  `dev.workbuddy.upstream-id` label；
- 因为值来自**已提交**的树，`upstream/` 有未提交改动时不能打包
  （`build.ps1` 会直接拒绝；CI 只导出已提交内容）。

## 改上游代码

```bash
cd upstream
# 改源码 / 加测试
go build ./... && go vet ./... && go test ./... -count=1
cd ..
git add upstream
git commit -m "upstream: 说清这次改了什么"
```

面板侧需要配套改动时，放在同一个提交或紧邻的提交里 —— 两边的协议耦合点见
[release-process.md](release-process.md) 的「仍然要守的老规矩」。

## 从参考仓同步能力

参考来源分两类：

- **面板 / 账号池语义**：`misakano7545/workbuddy2api-panel`、`ithtelab/workbuddy-manager`；
- **协议层**：Qoder、Loomy、trae、discovery、dumate、cline、kilo 等（各自的协议事实
  写在 `docs/reference/*-ref.txt`）。

原则没变：**只挑需要的提交，不整仓 merge**。它们的面板、配置结构与账号池语义都和我们
不同，整仓合并会冲掉本项目的改动。

**哪些已经同步、有意偏离在哪**：`docs/reference/*-ref.txt`（协议事实与偏离）+
`docs/reference/refs.json`（anchor / checked / tests）。

**哪些还没同步**：

- [upstream-sync-misakano.md](upstream-sync-misakano.md)：`M-` / `B-` / `D-` 项；
- [upstream-sync-baseline-gaps.md](upstream-sync-baseline-gaps.md)：`G-` 项。

两份清单都用裸编号，同名条目不是同一件事；跨文档引用一律带 `M-` / `G-` 前缀。
逐批记录与「其他参考仓核查」不再写进本文：每轮的 HEAD 与结论落在 `refs.json`
的 `checked` / `note`，评估过程用 `git log -p` 查。

## 怎么同步一个提交

```bash
# 1) 在参考仓的临时 clone 里，把目标提交导出成补丁（一次一个提交）
git format-patch -1 <commit> -o /tmp/sync

# 2) 应用进本仓的 upstream/ 目录
#    -p1            去掉补丁里的 a/ b/ 前缀
#    --directory    把路径落到 upstream/ 下
#    -3             允许三方合并（本机有改动时不会硬失败）
git am -3 -p1 --directory=upstream /tmp/sync/0001-*.patch
```

- 有冲突：按普通 git 冲突解决，`git add` 后 `git am --continue`；放弃用
  `git am --abort`。
- 多个提交按顺序 `git am`，顺序不能乱（后面的提交可能依赖前面的）。
- **PowerShell 不能用 `|` 直接管道**给 `git am`：先把补丁落成文件再传路径。
- 如果参考仓的改动依赖它自己的逆向协议或运行时（uTLS 代理、SSE 续写、媒体 /
  MCP / Embeddings 等），先判断与本项目是否兼容；不兼容就只移植其中协议无关的
  部分，不要为了「同步完整」把两套运行时耦在一起。

> 同步完在提交信息里写清来源仓库与提交号，并把来源补进对应的
> `docs/reference/*-ref.txt`；最后用 `python dev/refs_status.py mark <来源>` 推进
> `refs.json` 的锚点。

## 剩余待办

只做索引，明细以两份清单为准：

- **需要灰度**（改选号 / 粘性 / 风控）：`G-P1-5` → `G-P1-7` → `G-P1-6` → `G-P1-8`。
- **中风险**（协议 / 账号健康）：`M-P2-10` 免费号避让 `exclusive`、`M-P2-12` 日志 / 劣化 / 选号策略、
  `M-B-5` 401 三态、`M-B-7` global 余额三件套、`M-B-6` 活跃上报 body 形态、
  `M-P0-4` Go 侧 `$wbEncrypted`（仅当 Go 直读桌面目录时才需要，Python 导入已落地）。
- **要排期**（新功能 / 面板可见口径）：`M-P1-3` + `M-P2-17` 续写救援链、`D-8` 模型规则、
  `D-11` 积分语义、`M-B-1` DSML、`M-B-14` picker、`M-B-15` 思考档位策略、`M-B-17` busy、
  `M-B-21` 黄金头集。
- **上游网关补丁候选**：workbuddy-manager v2.18–v2.19 的 `0112` / `0113`（访问令牌提前过期
  核心）/ `0114` / `0115` 已按语义落地，`0116` 为局部；`0117` 已补齐
  （请求级拒绝终态：渠道/内容/通用拒绝脱敏、SSE 单帧收尾、搜索/媒体/聊天统一终止且
  不罚账号；`credit_reserve` 账单核验与 reserve_reason 原因分类：来源分组/模型专属
  扣减/企业归属与到期校验、固定脱敏原因）；`0113` 已补齐 14003 模型繁忙分档（ErrModelBusy / 按 realm+model 等待 /
  `Throttled()` / SSE 首帧拒绝直出）、目录身份核对（重复文件冲突隔离）与
  会话预检整合（prepareSession / 提前过期续期与 Retry-After / videos 独立查询），
  `0116` 已补 #617 普通 14003 限流/SSE 等待收口、#440 忙位不继承他人等待、
  Windows 首次状态发布不覆盖已有快照与 status 快照一次性读取（StatusSnapshot），
  并补齐账单 401 证据分类、签到回环、到期时间冲突与续期回归；其余 0116 仍待移植
  的只剩本仓已吸收或有意不取的项；详见
  `docs/reference/workbuddy-panel-ref.txt`。
- **已落地**：`G-P1-1` `/v1/capacity`、`G-P1-9` models.dev 形状、会话亲和的
  `X-Conversation-ID` 键、组合选路现场（`request_logs.combo_route`）、
  `G-P1-17` `can_disable_thinking` + `off` 档位（Python 侧）、`M-P2-3` 全局
  `models.allowed` 白名单（Python 与 Go 侧）、组合容量感知选路（默认关闭开关）、
  misakano 清单已同步的 `M-P0-1` / `M-P0-2` / `M-P0-3` / `M-P1-1` / `M-P1-2` /
  `M-P1-5`～`M-P1-15`（含 `M-P1-7` 首帧注释帧与派生粘性键；两份清单以
  `upstream-sync-misakano.md` 为准）。
- **纯追加、随时可做**：`G-P1-2` `/metrics`、`G-P1-10` `/admin/tasks/{name}/run`、
  `G-P1-11` 模型锁视图、`G-P1-14` `dump_dir`、
  `G-P1-4` `budget`、`G-P2-1` admin 审计、
  `G-P2-4` `cmd/login` 版本对齐、`G-P2-8` / `M-P2-4` 目录指纹与池健康告警。
- **已判定不做**：见两份清单各自的「不做」表（媒体 / MCP / TLS 指纹 / 10105 /
  proxypool / pprof / 内嵌持久作业等）。

## 三步发版（与上游相关的最小检查）

```bash
# 1) 上游已提交、工作区干净
git status --short upstream          # 必须无输出

# 2) 上游能构建、测试全绿（CI 也会再跑一遍）
(cd upstream && go build ./... && go vet ./... && go test ./... -count=1)

# 3) 版本号与 CHANGELOG 落地，然后打 tag（推 tag 即发布）
python -m unittest discover -s server/tests -t .
git tag vX.Y.Z && git push origin vX.Y.Z
```

发布包里的 `upstream/` 由 CI 用 `git archive HEAD:upstream` 导出，**不需要**再
手工打包或上传任何「上游源码资产」。完整步骤见
[release-process.md](release-process.md)。
