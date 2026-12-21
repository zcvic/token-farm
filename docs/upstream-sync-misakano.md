# 参考仓待同步清单（workbuddy2api-panel）

> 维护者文档，不进发布包。同步原则与 `git am` 操作见
> [upstream-sync.md](upstream-sync.md)。

参考仓是 [`misakano7545/workbuddy2api-panel`](https://github.com/misakano7545/workbuddy2api-panel)。
本页**只保留尚未同步的条目**，以及在本地判定「不做 / 暂不移植」的理由。

- 状态、锚点、参考仓 HEAD 在 `docs/reference/refs.json` 的 `sources.misakano`；
- 已同步的能力、落点与**有意偏离**在 `docs/reference/workbuddy-panel-ref.txt`；
- 逐批评估与提交索引（附录 A–K）不再另存，`git log -p docs/upstream-sync-misakano.md`
  就是流水。

已同步、不再展开：`M-P0-2`、`M-P0-3`、`M-P1-2`、`M-P1-6`、`M-P1-8`～`M-P1-15`、
`M-P2-13`～`M-P2-16`、`A-1`～`A-8`、`B-2`～`B-4`、`B-8`～`B-11`、`B-16`、`B-19`、
`D-9`、`D-12`、`E-1`～`E-3`、`F-1`、`F-2`。其中 `M-P2-16`（资料接口空昵称判失败）
随 `M-B-11` 一起落：`fetch_account_profile` 兼容信封与顶层平铺，昵称 trim 后为空
按失败抛异常。

编号：本页条目带 `M-`（协议层用 `B-`，后期的排期项用 `D-`）；
[upstream-sync-baseline-gaps.md](upstream-sync-baseline-gaps.md) 那份带 `G-`。
两边都有 `P0-1`、`P2-8` 这样的裸编号，同名条目不是同一件事。

## 待同步：账号、调度与账号健康（M-）

### M-P0-1　11140 风控连坐保护（命中即停手 + 全池暂停）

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

---

### M-P0-4　新版桌面端 `$wbEncrypted` auth 文件（解密 + 回写保持加密）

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

### M-P1-1　覆盖已有凭据前先验证新凭据「还活着」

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

---

### M-P1-3　截断自动续写（长输出场景）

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

> 续写状态机的另一半（救援触发与闸门）见下一节 `M-P2-17`，两节是同一套机制。

### M-P2-17　思考完直接收尾时救援一次 / 说一句就停的救援链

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

---

### M-P1-5　只发 `user_id` 的客户端也按内容派生键粘账号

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

---

### M-P1-7　等上游首帧期间补 SSE 注释帧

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

---

### M-P2-3　全局模型白名单 `models.allowed`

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

**状态**：已落地（Python 侧）。`server/services/modelpolicy.py` 在原有 `hidden`
之外新增独立 `allowed`（空 = 不限制），匹配复用同一套 realm 前缀规则；优先级：
`allowed`（实例级上限）→ `hidden`（同时命中以隐藏为准）→ per-key `models`
（再取交集，沿用密钥白名单的既有错误码）。`/v1/models`、chat / responses /
anthropic 点名调用与 `/v1/capacity` 全部接入；DB 设置 `model_policy` 同时镜像到
上游 `config.json` 的 `models.hidden` / `models.allowed`（仅更新出现过的键）。
设置页模型管理里可编辑白名单；Go 侧尚未读取 `models.allowed`。

---

### M-P2-4　池健康告警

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

---

### M-P2-5　余额趋势、错误汇总、模型锁池视图

**来源**：参考仓内嵌面板（`internal/panel/*`，如 `f6335ce8` 余额趋势筛选器）。

**本地现状**：

- 数据侧已有基础：`server/services/credits.py` 会在每次真实查询后记录余额增加
  流水（`record_balance`），`tasklog.py` 也有变动流水；
- Web 侧没有余额趋势图、错误汇总页、模型锁池 / 实时繁忙视图。

**建议**：这些是**产品功能**，不是可直接移植的上游补丁。参考仓的面板是内嵌
Go/JS，本项目是 Next.js，必须自研。若要做，先做「余额趋势（按账号 / 时间筛选）」
和「错误汇总（按模型 / 错误码 / 时间段）」，两者数据都已具备。

**成本/风险**：中；主要是前端与聚合查询，不涉及协议。

---

### M-P2-6　慢上传可见性 + 在途名额释放回归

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

---

### M-P2-10　免费号事前不派「免费调不通」的模型（`modelTiers accessMode`）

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
（本地只有 `ResourceSummary`，见本节 `M-B-7` 的 global 余额三件套）。

**建议**：**依赖两件事先做**——`ModelInfo` 解析 `modelTiers.accessMode`，
以及 billing summary 解析 `IsPaidUser`（后者与 M-B-7 的 global 余额三件套
同源）。两者都有之后，选号只需加一条 `exclusive` 过滤。没有付费状态时一律放行，
不要用「没数据 → 当作免费」的反向默认。

**成本/风险**：中。依赖两个解析层改动；判据写宽（把「订阅优先」也算进去）会
误拒能用模型，这是参考仓专门记录过的教训。

---

### M-P2-12　运行日志落盘 + 导出、上游劣化滑窗告警、选号策略可配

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

## 待同步：协议层（B-）

| 项 | 能力与建议 | 成本/风险 |
|---|---|---|
| **M-B-1** | DSML 工具调用还原：识别正文里的全角竖线 DSML 标记，流式/非流式都还原成标准 `tool_calls`；严格判定优先，只处理完整闭合块，必须有开关与日志 | 中高；误判正文会破坏正常输出，**所有出站协议层改动里最需要证据才动的一项** |
| **M-B-5** | 401 三态求证：refresh 做权威求证，`VerifyAlive` 不罚 / `VerifyDead` 计 session dead / `VerifyInconclusive` 不写池状态；chat 401 与余额探测共用一条 `VerifySessionByRefresh`；轮换后的新 token 必须落盘 | 中；轮换 token 丢了会把号弄坏 |
| **M-B-6** | 活跃上报 body 形态：本地走 `billingBase` + 自造 ID，参考仓走 `chatBase` + 官方 UUID + 设备/包指纹；先同号 A/B 各发一条，回读 streak 与任务进度再切，企业号跳过 | 中到高；200 ≠ 计分，必须实测 |
| **M-B-7** | global 余额 summary/paid/free：`get-user-resource-summary` + paid/free packages，`flexFloat` 兼容字符串小数；明细失败只降级到期批次；CN 保持现状 | 中；解析兼容与降级策略是关键 |
| **M-B-12** | 桌面事件 / 外观：Python 有桌面事件链，但没有真实 `appearance/set`；先补真实 apply，事件链按任务完成率再决定 | 低到中 |
| **M-B-14** | 模型 picker 裁剪：以默认 agent 的 `models` 为菜单源，`paidId` 并到 `freeId` 行不单列，`auto*` 不画成菜单行；没有 agents 时不裁剪 | 低到中；列表变短要在文档里解释 |
| **M-B-15** | 思考档位策略层：`Enabled` / `ClientPriority` / `OverrideScope`；默认关闭，复用现有 catalog；与 `G-P1-17` 的 `/v1/models` 声明改写一起做 | 中；会改写用户意图，默认必须保守 |
| **M-B-17** | `/v2/chat/busy`：单次最多 50 个模型，`busy_level` 六态，`unknown` 不当不可用；只做观测，不参与选号（等价 `M-P1-4`） | 低到中 |
| **M-B-18** | 模型目录 UA 探测：v3 探测换 IDE UA 拿更全目录；只在确认目录缺模型时再加，不要把所有路径的 UA 混成一个 | 低到中 |
| **M-B-20** | billing UA / v3 探测 UA：品牌段与 RPC/chat 分族已落地；`axios/1.16.1` 与两段式 `v3ProbeUA` 未取，需真实抓包复核 | 中；品牌段错曾触发 11140 |
| **M-B-21** | 出站头集合：不要零散改。先建「官方黄金头集」分组回归（chat/report/refresh/billing/v3），再逐组对齐；先改版本/UA，再改增删头，最后动头顺序 / TLS。**已取（2026-12-02 `a278249355` / `e39e9f56f7`）**：GL 版本段 5.11.7 / CLI 2.176.0、X-Client-* 两侧都发（产品段 GL `workbuddy-ai`）、登录 version 跟 5.11.7；**2026-12-13 已取 `6986f7aaaa` / `04a6f26729`**：CN 5.12.3 / GL 5.12.4、CLI 2.181.0（Go `internal/upstream/headers.go` 与 Python `server/services/realm.py` 两侧默认值同步）。**未取**：链路族会话级稳定（X-Trace-ID / X-B3-ParentSpanId 按会话键派生、只有 SpanId 逐次变）与 body 历史消息 `traceId` / tool `agent=cli`——依赖本仓还没有的 acp-connection-id / traceparent / buildTimeOrderedUUID 整套头族，单独搬半边会头体不一致 | 中到高；头改错影响全部出站请求 |
| **M-B-23** | sanitize / thinking / tool_pairing 双向分叉：逐函数 diff，保留本地已有特征，只补参考新增（优先 `sanitize_brand_scope` 与 reasoning backfill） | 中；整段覆盖会丢本地特征 |
| **M-B-24** | 代理池 / 按账号路由：本地已有 `Auth.ProxyName` 与按账号 transport；池级轮换只在多出口是刚需时评估 | 中 |

## 待排期：模型规则与积分语义（D-）

### D-8　模型规则：按号批量 deny / allow（`8519ea26` + `74456c87`）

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

---

### D-11　积分语义：可用量 vs 冻结快照（`eca5f30b` + `f5d08c04`）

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

## 低优先候选

2026-12-01 核对参考仓 HEAD（`678ae17e`）时记下的两项，均未取：

- `96afee8ff6`（#305 窗口额度百分比）：纯追加、默认关闭，但要新增「模型 × 窗口」
  运行态；
- `dfef02e57a`（TTFB EWMA 选号）：改选号权重的灰度项，账号样本少时 EWMA 抖动会
  放大冷号效应，参考仓自己也没有对比数据。

另外一项**暂缓**：`b957e32b`（6020/6021 带 `retry_after` 时网关内先等一轮）。半边
依赖参考仓的 `headkeepalive.go`，本地没有；剩下的「等一轮 + `features.busy_retry` /
`busy_wait_seconds`」要么与 `M-P1-7` 一起评估，要么先确认把本地 `RetryAfter>0`
直接 `break` 的行为改掉后客户端超时预算够不够，不单独引入半边语义的开关。

## 一并采纳的参考仓后续修正

这些提交本身不是新能力，而是上面某些待办的**后续修正**；实现那一项时要一起带上，
否则等于移植一个已知有 bug 的版本（`M-P1-10` 的输出预算下限已落地，不再列）。

| 目标项 | 提交 | 一并采纳的内容 |
|---|---|---|
| **M-P0-1**（11140 连坐保护） | `d3edea90`、`de24d38f`、`7dcae8ed` | 判据按 `code==11140`（不看文案）、命中即停手（**首帧同样否决**）、按 realm 分别统计；阈值随池子规模缩放；暂停时长指数退避；平静期后 streak 真的清零 |
| **M-P0-4**（`$wbEncrypted` auth） | `8622073e` | 回写保持加密、保留桌面端字段与 JSON 类型（数字不要变字符串） |
| **M-P1-1**（覆盖前先验活） | `6be18704` | 验活改有界并发 + 总时限；轮换后落盘失败不能丢刚拿到的新凭据。本地 `upload_accounts` 目前直接覆盖、不验活 |
| **M-P1-5**（派生粘性键） | `d700ec56` | 把 caller id（`metadata.user_id` 优先，其次顶层 `user_id`）**掺进**派生哈希，而不是拿它当键：不同下游用户不再撞同一账号，同一用户同一段对话仍稳定。本地 `StickyFallbackKey` 今天对带 `user_id` 的 body 直接返回空串，移植时按「盐」改并重写那段 anti-monopoly 契约注释 |

另外两条**不属于**上表、但同源：`d3edea90` 里「11134 文案不再说队列满」只改文案，
可随 M-P0-1 顺手；`de24d38f` 的指数退避要配 `7dcae8ed` 的清零，否则退避永远涨。

## 已判定不做 / 暂不移植

| 项 | 理由 |
|---|---|
| `M-P2-1` 媒体接口（生图 / 改图 / 视频 / 去水印） | 本仓没有媒体数据面（产物协议、积分闸、直链回读都没有），没有落点 |
| `M-P2-2` MCP、Embeddings、`/v1/search`、`/v1/fetch` | 同上，整条数据面不存在 |
| 语音链路（`/v1/audio/*`、ASR / TTS） | 本仓没有 audio 路由与面板入口，整条数据面不存在；真要接应先有真机抓包，不照抄未验证的参数 |
| `M-P2-7` / `M-B-22` 出站 TLS 指纹与头顺序 | 没有封号对比数据，改造成本高；HTTP/2 头顺序还受库控制 |
| `M-P2-8` 10105 网页活跃自救 | 本地没有网页活跃腿，单独搬清理逻辑没有触发场景 |
| `M-P2-9` Windows 常驻运行文档 | 不搬参考仓 README；需要时按本仓部署写自己的说明 |
| `M-P2-11` 运营活动批量读进度 / 一键领奖 | 活动 2026-11-16 已结束 |
| `M-P2-18` `WB2API_PPROF` 独立 pprof | 没有 profiling 需求；真要加必须独立端口 + 默认关闭，不挂主 mux |
| `M-P2-19` proxypool 出口归属 | 参考仓自己刚 revert 了「号池分区」，设计还没稳定；本地按账号代理已够用 |
| `A-9` / `A-14` Go 内嵌持久作业与 sweep | 本地是 Python + Next.js，另开一套运行时只为一个任务中心 |
| `A-15`～`A-18` 补跑标记 / 外观单点 / spread / humanize | 只解决时间相关性，不是防封；参考仓也没有对比数据 |
| `B-10` 国际版注册 / 地区、`B-13` 小程序任务 | Python 侧已有等价实现，不搬 Go |
| （无编号）桌面端托盘 + 统一用户数据目录（`6d83a228b4`、`53db2a749f`、`3e132e11e3`） | 本仓已有 C# 启动器托盘；数据目录刻意留在项目内 `data/`（可配 `WB_DATA_DIR`），迁到 `%APPDATA%` 会破坏便携包 / 容器挂载。`auth_dir` 迁移、失败回滚、快照版号注入都只在参考仓单二进制与它的 CI 里成立 |
| 面板单列付费变体（`47e040ed4d`，#310） | Go 内嵌面板 UI 能力；本仓模型中心只做展示，网关不读 `paidId`，不引入旁路表。协议事实已记入 `docs/reference/workbuddy-panel-ref.txt`（ModelRateLimitCap 语义；不做撞顶自动改道） |
| 控制台写失败容错（`81a9209a2d`，#314） | 参考仓的 Windows 托盘 / `-H=windowsgui` 构建与 `cmd/server/console.go` / `desktop_*.go` 本仓没有（本仓用 C# 启动器托盘）；日志链与 sink 也不同。BOM 与配置可读部分见 `ede604514d` |
| refresh 失败死法标签（`369526f1e4`，#296） | 只改日志标签（revoked / expired / invalid_grant / 12153 / gateway401），依赖参考仓 `internal/upstream/verify.go` 与 `SessionDeadButUsable`；本仓 upstream 没有这条 refresh 三态求证链（见 `M-B-5`），先不搬孤立标签 |
| proxypool 探测超时默认 30s + 抖动用例（`ede604514d` / `9d1d0190c0`） | 本仓 upstream 没有 `internal/proxypool`（代理按账号路由，见 `M-P2-19` / `M-B-24`）。同提交里的 **BOM 配置可读**已单独移植（`safefile.Read/keep` + `cmd/server.Load`） |

## 维护

1. 真正移植一项后，在 `docs/reference/workbuddy-panel-ref.txt` 写清「提交号 + 只取了哪部分 + 有意偏离」；
2. 推进状态：`python dev/refs_status.py mark misakano --anchor <已取提交> --checked <HEAD>`；
3. 本页只加「还没做」的条目；做完的从本页删除，历史交给 git。
