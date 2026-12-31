// Package headers 构造三类上游请求头（common / chat / billing / refresh）。
// 规则来自 docs/api-reference.md §0/§4/§6。
package upstream

import (
	"net/http"
	"strings"

	"workbuddy2api/internal/auth"
	"workbuddy2api/internal/session"
)

const (
	// defaultClientVersionCN / defaultClientVersionGlobal 出站 WorkBuddy 客户端版本段
	// （UA 的 `WorkBuddy/<ver>` 与白名单头组的 X-IDE-Version）。
	//
	// 取值来自官方分发包（2026-12-25 复核：CN 5.13.2 / GL 5.13.4 拆包 + 真机抓包双证；
	// 2026-12-31 本机安装包复核 CN 5.14.2 / CLI 2.191.1，GL 未安装新包保持 5.13.4）：
	//
	//	国内版 WorkBuddy    5.14.2（endpoint www.workbuddy.cn）
	//	国际版 WorkBuddy AI 5.13.4（endpoint www.workbuddy.ai）
	//
	// config upstream.client_version 可覆盖（空 = 按 realm 取内置默认）。
	defaultClientVersionCN     = "5.14.2"
	defaultClientVersionGlobal = "5.13.4"
	// defaultCliVersion* 出站 UA 中 `CLI/<ver>` 段版本 = 各分发包内置的
	// @genie/agent-cli，**随包走**：CN 5.14.2 为 2.191.1；GL 5.13.4 仍 2.185.0。
	// config upstream.cli_version 可覆盖（空 = 按 realm 取默认）。
	defaultCliVersionCN     = "2.191.1"
	defaultCliVersionGlobal = "2.185.0"

	// defaultClientIdentityPlatform / defaultClientIdentityProduct 桌面端
	// X-Client-* 头里的两段固定值。真机国内版恒为 windows / WorkBuddy
	// （mac 包会是 macos；产品名取 product config 的 applicationName）。
	// 国际版产品段是打包期改写后的小写 slug `workbuddy-ai`（同 UA 第二段的由来），
	// 见 defaultClientIdentityProductGlobal。版本段不在这里，走 clientVersion（可被 config 覆盖）。
	defaultClientIdentityPlatform      = "windows"
	defaultClientIdentityProduct       = "WorkBuddy"
	defaultClientIdentityProductGlobal = "workbuddy-ai"

	originRefererCN     = "https://www.codebuddy.cn"
	originRefererGlobal = "https://www.workbuddy.ai"

	// 官方 WorkBuddy AI 桌面端 5.13.4 国际版签到抓包（2026-12-25）的完整画像。
	// 版本号、Chrome、Electron 必须成套使用：通用默认也是 5.13.4，但配置可覆盖；
	// 若只替换版本号会拼出自相矛盾的客户端指纹。
	globalCheckinClientVersion   = "5.13.4"
	globalCheckinChromeVersion   = "138.0.7204.251"
	globalCheckinElectronVersion = "37.10.3"
)

// originRefererFor 按账号 realm 返回 Origin/Referer 基础域：
// global → https://www.workbuddy.ai；cn（含全局开关未开）→ https://www.codebuddy.cn。
func originRefererFor(a *auth.Auth) string {
	if a != nil && a.IsGlobal() {
		return originRefererGlobal
	}
	return originRefererCN
}

// clientVersion 生效的 WorkBuddy 客户端版本：Client.ClientVersion 非空则取之，
// 否则按 realm 取内置默认（CN 5.13.1 / global 5.12.5）。
func (c *Client) clientVersion(a *auth.Auth) string {
	if c != nil && c.ClientVersion != "" {
		return c.ClientVersion
	}
	if a != nil && a.IsGlobal() {
		return defaultClientVersionGlobal
	}
	return defaultClientVersionCN
}

// defaultCliVersionFor 按 realm 取内置 CLI 版本（分发包自带，两档不同）。
func defaultCliVersionFor(a *auth.Auth) string {
	if a != nil && a.IsGlobal() {
		return defaultCliVersionGlobal
	}
	return defaultCliVersionCN
}

// cliVersion 生效的 CLI 版本：Client.CliVersion 非空则取之，否则按 realm 取内置默认。
func (c *Client) cliVersion(a *auth.Auth) string {
	if c != nil && c.CliVersion != "" {
		return c.CliVersion
	}
	return defaultCliVersionFor(a)
}

// cliVersionForRealm 与 cliVersion 同口径，但按 realm 串取（prepareBody 手上只有 realm）。
func (c *Client) cliVersionForRealm(realm string) string {
	if c != nil && c.CliVersion != "" {
		return c.CliVersion
	}
	if r := realmKey(realm); r == "global" || strings.HasPrefix(r, "global:") {
		return defaultCliVersionGlobal
	}
	return defaultCliVersionCN
}

// injectClientIdentityHeaders 注入桌面端新增的 X-Client-* 三头。
//
// **两侧都发，只有产品段按 realm 分叉**：国内版 applicationName 是驼峰 `WorkBuddy`，
// 国际版是打包期改写后的小写 slug `workbuddy-ai`（与 UA 第二段同源）。
//
// 旧口径是「国际版不发这三头」，理由是「国际版停在 5.9.4，app.asar 里没有
// proxy-env2 的 registerOutboundHeaderProvider」。那条理由建立在**版本**上而不是
// realm 上，国际版升到 5.11.7 后前提消失。2026-12-02 本机国际版 5.11.7 真机抓包
// （339 条首方 flow）实测：280 条带 X-Client-*，取值恒为 `5.11.7 / windows /
// workbuddy-ai`，覆盖 chat、/v3/config、/v2/report、refresh、billing、portal 等
// 全部 origin——与国内版 5.11.3 的「按 origin 注入」行为一致。
//
// 依据（国内版，2026-11-18 抓包 130 次）：三个头恒同现，取值固定；覆盖范围不只
// RPC 族，/v2/chat/completions 与 /v3/config 也带——注入点在全局请求拦截器，按
// origin 判定，不按路径。官方客户端自身的头序三族各异（node fetch / axios /
// 渲染器），且 Go 的 net/http 落盘时按字典序写头，逐字节复刻头序不可行、也不是
// 判别特征，故不复刻。
//
// X-Device-Token 不在这里补：真机确实几乎每请求都带，但它的取值来自客户端 Turing
// SDK，网关侧没有等价来源，凭空造一个反而更可疑；账号配了 device_token 时由
// injectDeviceToken 在它自己的调用点注入。
func (c *Client) injectClientIdentityHeaders(req *http.Request, a *auth.Auth) {
	// nil 账号（匿名探测/无 realm 语义的调用）不发：没有 realm 就取不出产品段。
	// 真机侧该头由 origin 拦截器注入、与登录态无关，但网关没有匿名出站的真实样本，
	// 不在这里凭空扩面。
	if a == nil {
		return
	}
	req.Header.Set("X-Client-Version", c.clientVersion(a))
	req.Header.Set("X-Client-Platform", defaultClientIdentityPlatform)
	req.Header.Set("X-Client-Product", clientIdentityProductFor(a))
}

// clientIdentityProductFor X-Client-Product 取值：国际版取小写 slug，其余（含 nil
// 账号的国内默认形态）取驼峰 productName。
func clientIdentityProductFor(a *auth.Auth) string {
	if a != nil && a.IsGlobal() {
		return defaultClientIdentityProductGlobal
	}
	return defaultClientIdentityProduct
}

// dropClientIdentityHeaders 撤掉 injectClientIdentityHeaders 注入的三头，供
// **小程序口径**的请求使用：这些路径先经 BillingHeaders（CN 号会把三头打上）
// 再覆写 X-Client-Platform: miniprogram，不撤就会发出
// `5.13.1 / miniprogram / WorkBuddy`——桌面端不会说 miniprogram，小程序也不会
// 自报 5.13.1 与 WorkBuddy（真机小程序是 2.4.0 / mp-weixin / workbuddy-mp）。
func (c *Client) dropClientIdentityHeaders(req *http.Request) {
	req.Header.Del("X-Client-Version")
	req.Header.Del("X-Client-Platform")
	req.Header.Del("X-Client-Product")
}

// uaBrandFor 出站 UA 的**品牌段**：按 realm 取，两版形态不同。
//
// CN 5.13.1 → `WorkBuddy`（驼峰 productName 原样）；
// global 5.12.5 → `workbuddy-ai`（Electron userAgentFallback 的 asciiSlug：非字母
// 数字换成 `-` 并转小写）。此前 global 用 `WorkBuddy AI`（带空格）是旧证据，
// 与真机不符，品牌段错曾触发上游 403 code 11140 "request illegal"。
func uaBrandFor(a *auth.Auth) string {
	if a != nil && a.IsGlobal() {
		return "workbuddy-ai"
	}
	return "WorkBuddy"
}

// defaultWorkBuddyUAFor 组装默认客户端出站 UA（官方桌面端 SDK `buildUserAgent` 形态）：
// `WorkBuddy/<ver> <brand>/<ver> CLI/<cliVer>`。
//
// 首段**恒为驼峰 `WorkBuddy`**（SDK 把 productName 的驼峰形态写死），只有第二段
// 按 realm 换品牌 slug：
//
//	CN 5.13.2    → WorkBuddy/5.13.2 WorkBuddy/5.13.2 CLI/2.185.0
//	global 5.13.4 → WorkBuddy/5.13.4 WorkBuddy/5.13.4 CLI/2.185.0
//
// 2026-12-25 真机抓包：5.13.x 起两版第二段都统一成驼峰 `WorkBuddy`；slug 只留在 RPC 族。
// 官方无任何 UA 随机化，故默认确定性。realm 判定委托 auth.Realm()（含全局开关
// 逃生门）。
func (c *Client) defaultWorkBuddyUAFor(a *auth.Auth) string {
	ver := c.clientVersion(a)
	// 5.13.x 起两版 chat UA 第二段都统一成驼峰 `WorkBuddy`；slug 只留在 RPC 族。
	return "WorkBuddy/" + ver + " WorkBuddy/" + ver + " CLI/" + c.cliVersion(a)
}

// defaultWorkBuddyUA 返回 CN 形态的默认 UA（默认账号形态即 CN，零回归兼容
// 既有调用/测试）。
func (c *Client) defaultWorkBuddyUA() string {
	return c.defaultWorkBuddyUAFor(nil)
}

// userAgent 返回当前出站 UA（客户端 chat 出站路径）。
// 优先级：Client.UserAgent（config user_agent）显式覆盖 > 按账号 realm 的默认
// WorkBuddy 三段式。
func (c *Client) userAgent(a *auth.Auth) string {
	if c != nil && c.UserAgent != "" {
		return c.UserAgent
	}
	return c.defaultWorkBuddyUAFor(a)
}

// rpcUAFor 桌面端 **RPC/REST 层**出站 UA（不是 chat 那条 SDK 链）。
//
// 真机两族并存（2026-10-30 双版本抓包）：
//
//	chat → WorkBuddy/<ver> <brand>/<ver> CLI/<cli>    （SDK buildUserAgent，首段恒驼峰）
//	RPC  → <brand>/<ver> <brand>/<ver> CLI/<cli>      （首段即品牌 slug）
//
// RPC 族覆盖 /v2/report、/v2/chat/busy、/console/as/*、refresh、user-asset、
// portal/*：
//
//	CN 5.13.1    → WorkBuddy/5.13.1 WorkBuddy/5.13.1 CLI/2.185.0
//	global 5.12.5 → workbuddy-ai/5.12.5 workbuddy-ai/5.12.5 CLI/2.181.0
//
// CN 下与 userAgent 同值（品牌段本来就是驼峰），只有 global 会分叉——旧实现让
// global 的 RPC 请求也发 `WorkBuddy/…` 首段，与真机不符。
func (c *Client) rpcUAFor(a *auth.Auth) string {
	if c != nil && c.UserAgent != "" {
		return c.UserAgent
	}
	ver := c.clientVersion(a)
	brand := uaBrandFor(a)
	return brand + "/" + ver + " " + brand + "/" + ver + " CLI/" + c.cliVersion(a)
}

// billingUA 白名单类（billing/checkin/banner）出站 UA。
// 语义对齐官方 application-manifest.js:27590-27601（banner 白名单接口显式头组）：
// 这类接口用单段 `WorkBuddy/<clientVersion>`（不带 CLI 段——官方 banner 显式覆写 UA
// 为 `WorkBuddy/<pkgVer>`，RestOperations 层的 CLI 扩展段被业务层固化覆盖掉）。
// 版本段同样按 realm 取（CN 5.13.1 / global 5.12.5）。
// 默认（client_name 空）即生效（伪造官方桌面端指纹）；
// 显式 client_name="SaaS" 则不设 UA（还原旧行为，Go 默认 UA）。
func (c *Client) billingUA(a *auth.Auth) string {
	if c == nil || c.attributionClientName() == "SaaS" {
		return ""
	}
	return "WorkBuddy/" + c.clientVersion(a)
}

// resolveDeviceToken / injectDeviceToken 的定义在 device_token.go：
// 解析优先级为按号推送 > 文件/目录 > 全局推送 > 账号凭证 > 静态全局配置，
// 国际版默认不发（需 device_token_intl=true），详见 device_token.go 文件头注释。

// injectDeviceToken 在 req 注入 X-Device-Token 头（仅当取到非空 token）。
func (c *Client) injectDeviceToken(req *http.Request, a *auth.Auth) {
	if tok := c.resolveDeviceToken(a); tok != "" {
		req.Header.Set("X-Device-Token", tok)
	}
}

// CommonHeaders 设置所有 API 共享的请求头。
func (c *Client) CommonHeaders(req *http.Request, a *auth.Auth) {
	req.Header.Set("Content-Type", "application/json")
	// Accept 非流式默认 application/json（D6：去掉宽松的 text/plain, */*）。
	// chat 路径在 ChatHeaders 覆盖为流式 event-stream。
	req.Header.Set("Accept", "application/json")
	req.Header.Set("X-Requested-With", "XMLHttpRequest")
	origin := originRefererFor(a)
	req.Header.Set("Origin", origin)
	req.Header.Set("Referer", origin+"/")
	// User-Agent 按账号 realm 切换版本与品牌段（RPC 层形态，见 rpcUAFor）。
	req.Header.Set("User-Agent", c.rpcUAFor(a))
	// 5.13.1 的 X-Client-* 身份头：按 realm 隔离注入（国际版不发），见
	// injectClientIdentityHeaders。放在这里是因为 chat / refresh / v3-config /
	// console / report / busy 各族都从 CommonHeaders 起头，一处覆盖 RPC 层全部路径。
	c.injectClientIdentityHeaders(req, a)
	// 5.13.2 / 5.13.4 真机 RPC 全链路携带 X-Device-Token；没有配置 device_token
	// 时 injectDeviceToken 直接跳过（不伪造）。
	c.injectDeviceToken(req, a)
	// X-CodeBuddy-Request: 1（官方客户端风控闸门头，所有 API 请求必带，D1）。
	req.Header.Set("X-CodeBuddy-Request", "1")
	// Accept-Language 按 realm 切（D5）：CN zh-CN，global en-US。官方客户端按账号域
	// 发对应语言标识，对齐避免上游风控按语言缺失误判。
	req.Header.Set("Accept-Language", acceptLanguageFor(a))
	// 客户端从不发 X-Machine-ID / X-Session-ID（2026-10-28 5.9.3 真机 40 个出站头逐一
	// 比对 + app.asar 反编译双重确认：asar 里 X-Machine-ID 命中 0 次，X-Session-ID 只作为
	// 常量表条目存在；设备标识在 /v2/report 的 **body** 里，不是头）。旧实现在这里按 uid
	// 派生两个 36 hex 塞进头里，是网关自造指纹，misakano bc595ff073 已整体删除；
	// 回归锚点见 client_identity_test.go 的 TestNoAccountStableDeviceHeaders。
}

// acceptLanguageFor 按账号 realm 返回 Accept-Language：global → en-US，cn → zh-CN。
func acceptLanguageFor(a *auth.Auth) string {
	if a != nil && a.IsGlobal() {
		return "en-US"
	}
	return "zh-CN"
}

// injectCodeBuddyRequest 在 req 注入 X-CodeBuddy-Request: 1。
// billing 域未走 CommonHeaders，单独注入保证全出站覆盖。
func (c *Client) injectCodeBuddyRequest(req *http.Request) {
	req.Header.Set("X-CodeBuddy-Request", "1")
}

// injectGlobalChatHeaders global 账号（无企业 ID）的 chat 专属声明头，对齐 intl 项目
// （ANALYSIS-global-chat-solutions.md）：
//   - X-No-Enterprise-Id: 1  个人账号无企业 ID，显式声明（避免上游按缺省/可疑判定）
//   - X-Domain: www.workbuddy.ai  显式声明国际版域（与 Origin/Referer 同域）
//
// 仅 global realm 注入；CN 账号走既有 X-No-Department-Info 等分支，零回归。
func (c *Client) injectGlobalChatHeaders(req *http.Request, a *auth.Auth) {
	if a == nil || !a.IsGlobal() {
		return
	}
	req.Header.Set("X-No-Enterprise-Id", "1")
	req.Header.Set("X-Domain", "www.workbuddy.ai")
}

// ChatMeta 一次 chat 出站的会话头族元数据（issue #35：后台按 X-Conversation-Request-ID
// 聚合请求，官方客户端一次 user send 内所有 tool call/重试/换号复用同一个 ID）。
// handler 在轮转循环外生成 conversationID / conversationRequestID，循环内每次出站
// 复用同值；TraceID 透传入站值（空 = 回落 conversationRequestID）。
// messageID（消息级，每条独立）由 ChatHeaders 内部生成，无需外部可见。
type ChatMeta struct {
	ConversationID        string // X-Conversation-ID：body 提取的入站值，空则不发（透传优先，不伪造）
	ConversationRequestID string // X-Conversation-Request-ID / X-Root-Request-ID：聚合主键，必发
	TraceID               string // X-Trace-ID：入站透传值，空则回落 conversationRequestID
}

// ChatHeaders 在 common 之上加 chat 专属的账号头。
// 缺省字段用 X-No-* 约定（与 CodeBuddy 官方 CLI 一致）。
// clientIP 为本次请求的客户端 IP（按参数传递，不读共享字段——避免并发串扰）；
// PassthroughIP=false 或 clientIP 为空时不注入 IP 头。
// meta 为会话头族元数据（CN/global 同构，纯新增，不改既有头），见 injectConversationHeaders。
func (c *Client) ChatHeaders(req *http.Request, a *auth.Auth, clientIP string, meta ChatMeta) {
	c.CommonHeaders(req, a)
	// 5.13.x chat 不再带 X-Requested-With / X-CodeBuddy-Request；RPC 族仍保留。
	req.Header.Del("X-Requested-With")
	req.Header.Del("X-CodeBuddy-Request")
	// 5.13.x chat 每条模型请求无条件带这两个头。
	req.Header.Set("X-Agent-Core", "agent-cli")
	req.Header.Set("X-Feature-Module", "local-task")
	// chat 流式 Accept 覆盖 CommonHeaders 的非流式默认（D6）。
	req.Header.Set("Accept", "application/json, text/event-stream")
	// 5.13.x 真机 chat 不再带 X-Requested-With / X-CodeBuddy-Request；RPC 族
	//（/v3/config 等）仍由 CommonHeaders 保留。
	req.Header.Del("X-Requested-With")
	req.Header.Del("X-CodeBuddy-Request")
	// 5.13.x chat 每条模型请求无条件带这两个头。
	req.Header.Set("X-Agent-Core", "agent-cli")
	req.Header.Set("X-Feature-Module", "local-task")
	// UA 覆盖回 chat（SDK buildUserAgent）形态：CommonHeaders 按 RPC 层把 global 的
	// 首段写成品牌 slug，chat 首段必须是驼峰 `WorkBuddy`（见 userAgent/rpcUAFor）。
	req.Header.Set("User-Agent", c.userAgent(a))
	// AccessToken 加锁快照：keepalive 定时刷新会在 a.mu 内改写它，锁外直读构成数据竞争
	// （见 auth.AccessTokenValue 注释与 upstream.TestChatHeadersRacesRefreshToken）。
	if at := a.AccessTokenValue(); at != "" {
		req.Header.Set("Authorization", "Bearer "+at)
	} else {
		req.Header.Set("X-No-Authorization", "1")
	}
	if a.UID != "" {
		req.Header.Set("X-User-Id", a.UID)
	} else {
		req.Header.Set("X-No-User-Id", "1")
	}
	// 安全红线：绝不在 chat 请求里携带 X-Refresh-Token。
	// 企业与域头按 realm 分发：CN 走既有分支（EnterpriseID/Domain 原样透传，缺省 X-No-*）；
	// global 账号由 injectGlobalChatHeaders 统一覆写为国际客户端形态
	// （X-No-Enterprise-Id=1 声明无企业 + X-Domain=www.workbuddy.ai 声明国际版域），
	// 且不回退 X-Domain 到登录会话原值——对齐 intl 项目出站头。
	if a != nil && !a.IsGlobal() {
		if a.EnterpriseID != "" {
			req.Header.Set("X-Enterprise-Id", a.EnterpriseID)
		} else {
			req.Header.Set("X-No-Enterprise-Id", "1")
		}
		if d := a.DomainValue(); d != "" {
			req.Header.Set("X-Domain", d)
		} else {
			req.Header.Set("X-No-Department-Info", "1")
		}
	} else {
		c.injectGlobalChatHeaders(req, a)
	}
	// 用量归属头：真实桌面端发 X-Agent-Purpose="conversation" + X-IDE-Name/Type/X-Product
	// 识别 client，避免上游用量统计里 client/agentPurpose 为空。来源 xiaofan6ya/converter.py。
	// 默认（ClientName 空）即伪造 WorkBuddy 桌面端头组（见 injectAttribution）；
	// 显式 ClientName="SaaS" 还原旧行为（仅 X-Product="SaaS"）。
	c.injectAttribution(req, a)
	// 客户端 IP 透传：仅当 PassthroughIP=true 且本次请求 clientIP 参数非空（见 handler 设置）。
	// 缺省 false（反代安全边界：不把内网/代理 IP 暴露给上游）。
	c.injectClientIP(req, clientIP)
	// 设备风控头：按号推送 > 文件/目录 > 全局推送 > 账号凭证 > 静态全局配置；空则不注入（见 resolveDeviceToken）。
	c.injectDeviceToken(req, a)
	// 会话头族（对话/请求/消息/B3 链路）：纯新增，CN/global 同构，见 injectConversationHeaders。
	c.injectConversationHeaders(req, meta)
}

// injectConversationHeaders 注入官方客户端会话头族（issue #35 后台聚合）。
// 头族分四层，各司其职：
//   - X-Conversation-ID：会话级，多轮稳定（body 的 conversationId）。空则不发——
//     透传客户端原值优先，客户端没给就不伪造，避免误导后台建错会话。
//   - X-Conversation-Request-ID：**对话轮级聚合主键**，必发。一次 user send 内的
//     所有 tool call/重试/换号/降级复用同一个 → 后台按它聚合成一条（不再碎片化）；
//     换 user 消息即换键（#170 统一轮级，对齐官方 CLI 的 USER_PROMPT_SUBMIT 重生成
//     语义；调用方 handler 负责保证轮级键的生成，透传客户端值优先）。
//   - X-Conversation-Message-ID = X-Request-ID：消息级，每条独立（32 位 hex）。
//   - X-Root-Request-ID：= conversationRequestID（根请求追踪）。
//   - X-Trace-ID：入站透传或 = conversationRequestID。
//   - X-B3-TraceId / X-B3-SpanId / X-B3-Sampled：链路族。B3 规范只认 16/32 hex
//     TraceId 与 16 hex SpanId；入站 conversationRequestID 非法时 TraceId 回落
//     messageID（恒 32 hex），SpanId 取 messageID[:16]（每消息新）。
func (c *Client) injectConversationHeaders(req *http.Request, meta ChatMeta) {
	convReqID := meta.ConversationRequestID
	if convReqID == "" {
		// 零值 meta（直接调 ChatHeaders 的调用方/测试）也要保证聚合主键必发：
		// 本级补一个 32 hex，调用方（handler）已生成稳定的不走到这里。
		convReqID = session.NewMessageID()
	}
	messageID := session.NewMessageID()
	if meta.ConversationID != "" {
		req.Header.Set("X-Conversation-ID", meta.ConversationID)
	}
	req.Header.Set("X-Conversation-Request-ID", convReqID)
	req.Header.Set("X-Conversation-Message-ID", messageID)
	req.Header.Set("X-Request-ID", messageID)
	req.Header.Set("X-Root-Request-ID", convReqID)
	traceID := meta.TraceID
	if traceID == "" {
		traceID = convReqID
	}
	req.Header.Set("X-Trace-ID", traceID)
	b3Trace := convReqID
	if !validTraceID(b3Trace) {
		b3Trace = messageID // 非法 B3 TraceId → 回落恒 32 hex 的消息级 ID
	}
	req.Header.Set("X-B3-TraceId", b3Trace)
	req.Header.Set("X-B3-SpanId", messageID[:16])
	req.Header.Set("X-B3-Sampled", "1")
}

// validTraceID 判断 B3 TraceId 是否合法：16 或 32 位 hex（全新大小写均可）。
// 官方客户端生成的 conversationRequestId 是 32 位 hex（UUID 去横线），入站透传值
// 可能是任意形状（含横线/超长/非 hex），直接塞进 B3 头会破坏链路关联（issue #35）。
func validTraceID(s string) bool {
	if len(s) != 16 && len(s) != 32 {
		return false
	}
	for i := 0; i < len(s); i++ {
		c := s[i]
		if !((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F')) {
			return false
		}
	}
	return true
}

// attributionClientName 生效的用量归属名：ClientName 非空取之；
// 空默认 "WorkBuddy"（伪造官方桌面端指纹；显式配 "SaaS" 可还原旧行为）。
func (c *Client) attributionClientName() string {
	if c != nil && c.ClientName != "" {
		return c.ClientName
	}
	return "WorkBuddy"
}

// injectAttribution 注入用量归属头（X-Agent-Purpose / X-IDE-* / X-Product）。
// 仅在 chat/completions 路径生效（ChatHeaders 调用）。
//
// 默认（ClientName 空）即伪造官方 WorkBuddy 桌面端指纹：X-Agent-Purpose="conversation"
// + X-IDE-Name/Type/Product="WorkBuddy" + X-IDE-Version=client_version。该头组与官方
// banner 白名单头组完全同形（application-manifest.js:27590-27601），上游用量归因从此
// 不再出现 client/agentPurpose 为空的「网关特征」。显式 ClientName="SaaS" 还原旧行为
// （仅 X-Product="SaaS"，不设 X-IDE-*）；配其他值则四头跟随该值。
func (c *Client) injectAttribution(req *http.Request, a *auth.Auth) {
	name := c.attributionClientName()
	if name == "SaaS" {
		req.Header.Set("X-Product", "SaaS")
		return
	}
	req.Header.Set("X-Agent-Purpose", "conversation")
	req.Header.Set("X-IDE-Name", name)
	req.Header.Set("X-IDE-Type", name)
	req.Header.Set("X-IDE-Version", c.clientVersion(a))
	req.Header.Set("X-Product", name)
}

// injectClientIP 在 PassthroughIP 开启时把 clientIP 参数透传给上游。
// 三个等价头（X-Forwarded-For/X-Real-IP/X-Client-IP）一并设，与桌面端透传一致。
// 按**参数传递**而非读共享字段：避免并发请求交叉污染对方 IP（issue：ClientIP 竞态）。
func (c *Client) injectClientIP(req *http.Request, clientIP string) {
	if c == nil || !c.PassthroughIP || clientIP == "" {
		return
	}
	req.Header.Set("X-Forwarded-For", clientIP)
	req.Header.Set("X-Real-IP", clientIP)
	req.Header.Set("X-Client-IP", clientIP)
}

// ExtractClientIP 从入站请求提取客户端 IP 首段（X-Forwarded-For 首段，回落 X-Real-IP）。
// 供 handler 在 PassthroughIP 开启时按请求取值后传入 ChatStream（chat 路径专属，不跨请求）。
// 取不到返回空串（handler 据此跳过透传）。
func ExtractClientIP(r *http.Request) string {
	if r == nil {
		return ""
	}
	if xff := r.Header.Get("X-Forwarded-For"); xff != "" {
		for i := 0; i < len(xff); i++ {
			// 取逗号前首段并 trim 空白。
			if xff[i] == ',' {
				return strings.TrimSpace(xff[:i])
			}
		}
		return strings.TrimSpace(xff)
	}
	if real := strings.TrimSpace(r.Header.Get("X-Real-IP")); real != "" {
		return real
	}
	return ""
}

// BillingHeaders billing 接口请求头。
// UA 语义（对齐官方白名单头组，application-manifest.js:27590-27601）：
//  1. 显式配置 c.UserAgent 优先（用户自定义值，全路径生效）；
//  2. 未配且归属名非 SaaS（含默认 WorkBuddy）→ 单段 `WorkBuddy/<clientVersion>`
//     （官方 banner/check-in 显式覆写 UA 的形态，不带 CLI 段）；
//  3. 显式 client_name="SaaS" → 不设置（Go 客户端自带默认 UA，还原旧行为）。
func (c *Client) BillingHeaders(req *http.Request, a *auth.Auth) {
	// AccessToken 加锁快照（同 ChatHeaders：keepalive 可在 a.mu 内改写）。
	req.Header.Set("Authorization", "Bearer "+a.AccessTokenValue())
	req.Header.Set("Accept", "application/json")
	req.Header.Set("Content-Type", "application/json")
	c.injectCodeBuddyRequest(req)
	// Accept-Language 只在三条资源包明细上出现（2026-12-16 CN 5.13.1 / GL 5.12.5
	// 动态抓包：CN `zh`、GL `en`）；签到族等其余 billing 路径**不发**，别学旧实现
	// 的全路径注入（那是多出来的形态）。
	if p := req.URL.Path; strings.HasSuffix(p, "/billing/meter/get-user-resource-summary") ||
		strings.HasSuffix(p, "/billing/meter/get-user-resource-paid-packages") ||
		strings.HasSuffix(p, "/billing/meter/get-user-resource-free-packages") {
		lang := "zh"
		if c != nil && c.globalOn(a) {
			lang = "en"
		}
		req.Header.Set("Accept-Language", lang)
	}
	if c != nil && c.UserAgent != "" {
		req.Header.Set("User-Agent", c.UserAgent)
	} else if ua := c.billingUA(a); ua != "" {
		req.Header.Set("User-Agent", ua)
	}
	if a.UID != "" {
		req.Header.Set("X-User-Id", a.UID)
	}
	if a.EnterpriseID != "" {
		req.Header.Set("X-Enterprise-Id", a.EnterpriseID)
		req.Header.Set("X-Tenant-Id", a.EnterpriseID)
	}
	if d := a.DomainValue(); d != "" {
		req.Header.Set("X-Domain", d)
	}
	// 设备风控头：billing 域（report/travel/balance/checkin）同样注入（见 resolveDeviceToken）；
	// 国际版默认不发，由 device_token_intl 开关放行。
	c.injectDeviceToken(req, a)
	// X-Client-* 身份头：billing 真机同样带（3/3 条 resource-summary 全有），
	// 与 RPC 层同口径按 realm 隔离。
	c.injectClientIdentityHeaders(req, a)
}

// CheckinHeaders 签到域请求头。
//
// 国内版沿用 BillingHeaders（现状零回归）；国际版按 2026-12-16 官方 WorkBuddy AI
// 5.12.5 桌面端抓包构造：完整桌面 UA + X-Client-Version/Platform/Product +
// 每次独立的 X-Request-ID（32 位 hex），不再附加通用请求里的 Origin/Referer/
// X-CodeBuddy-Request 等头。2026-12-16 实测该形态 POST
// https://www.workbuddy.ai/v2/billing/meter/daily-checkin 返回 200 code=0。
//
// 与参考仓的一处**有意偏离**：没有真实 X-Device-Token 时不注入稳定派生设备头
// （X-Machine-ID / X-Session-ID）——本仓客户端从不发这两个头，是既有结论。
func (c *Client) CheckinHeaders(req *http.Request, a *auth.Auth) {
	if c == nil || !c.globalOn(a) {
		c.BillingHeaders(req, a)
		return
	}
	req.Header.Set("Accept", "application/json")
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+a.AccessTokenValue())
	if a.UID != "" {
		req.Header.Set("X-User-Id", a.UID)
	}
	if a.EnterpriseID != "" {
		req.Header.Set("X-Enterprise-Id", a.EnterpriseID)
		req.Header.Set("X-Tenant-Id", a.EnterpriseID)
	}
	if d := a.DomainValue(); d != "" {
		req.Header.Set("X-Domain", d)
	}
	if c.UserAgent != "" {
		req.Header.Set("User-Agent", c.UserAgent)
	} else if c.billingUA(a) != "" {
		req.Header.Set("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) WorkBuddyAI/"+
			globalCheckinClientVersion+" workbuddy-ai/"+globalCheckinClientVersion+
			" Chrome/"+globalCheckinChromeVersion+" Electron/"+globalCheckinElectronVersion+" Safari/537.36")
	}
	req.Header.Set("X-Request-ID", session.NewMessageID())
	req.Header.Set("X-Client-Version", globalCheckinClientVersion)
	req.Header.Set("X-Client-Platform", "windows")
	req.Header.Set("X-Client-Product", "workbuddy-ai")
	c.injectDeviceToken(req, a)
}

// RefreshHeaders refresh 端点专属头（X-Refresh-Token 只允许出现在这里）。
func (c *Client) RefreshHeaders(req *http.Request, a *auth.Auth) {
	c.CommonHeaders(req, a)
	req.Header.Set("X-Refresh-Token", a.RefreshToken)
	if a.EnterpriseID != "" {
		req.Header.Set("X-Enterprise-Id", a.EnterpriseID)
	}
	// X-Auth-Refresh-Source 对齐官方客户端 refresh 渠道标识 "plugin"（D3）。
	req.Header.Set("X-Auth-Refresh-Source", "plugin")
}

// legacyCLIUA 强制三段式 CLI UA（`WorkBuddy/<ver> <platform>/<ver> CLI/<cliVer>`）。
// 只给有 UA 门禁的端点用（/v3/config 等，历史上只有三段式能过）。
func (c *Client) legacyCLIUA(a *auth.Auth) string {
	ver := c.clientVersion(a)
	platform := "WorkBuddy"
	if a != nil && a.IsGlobal() {
		platform = "WorkBuddy AI"
	}
	return "WorkBuddy/" + ver + " " + platform + "/" + ver + " CLI/" + c.cliVersion(a)
}
