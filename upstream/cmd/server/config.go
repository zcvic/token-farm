// config.go 加载 JSON 配置 + 环境变量覆盖。
package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"log"
	"net"
	"net/url"
	"os"
	"strconv"
	"strings"
	"time"

	"workbuddy2api/internal/config"
	"workbuddy2api/internal/prompt"
	"workbuddy2api/internal/upstream"
)

// Config 顶层配置。
type Config struct {
	Listen    string `json:"listen"`     // "127.0.0.1:7863"（默认只绑回环）
	APIKey    string `json:"api_key"`    // 空 = 不鉴权（非回环监听会拒绝）
	AuthDir   string `json:"auth_dir"`   // ./auths
	StateFile string `json:"state_file"` // ./data/state.json

	// Proxies 账号级出口线路表：线路名 → 代理地址（http / https / socks5 / socks5h）。
	//
	// 面板会给账号绑一条线路（auths/*.json 顶层 `proxy` 写的是**线路名**），这个名字
	// 在这里解析成地址；线路名查不到时上游**明确报错、不静默直连**（静默直连等于
	// 「以为隔离了其实没隔离」，见 upstream.TransportFor）。
	Proxies upstream.ProxyTable `json:"proxies"`

	// ReasoningAsContent 思考通道兜底（issue #135）：国际版 deepseek 思考模式下
	// 答案只出现在 reasoning_content、content 恒空，只看 content 的客户端会看到
	// 空回复。开启后，**整轮既无正文也无工具调用**时把思考原文同时作为 content
	// 下发；正常轮次零改动。
	//
	// 默认 true（空回复比重复更难接受）。代价：同时渲染两个字段的客户端会把同一
	// 段话显示两遍 —— 遇到就设 `"reasoning_as_content": false`，或环境变量
	// WB2A_REASONING_AS_CONTENT=0。指针类型用于区分「没写」与「显式 false」。
	ReasoningAsContent *bool `json:"reasoning_as_content"`

	// Server 入站服务端参数（此前是已退役的空段：max_body_mb 移除后无字段）。
	//
	// 三个键的共同点：都是「本进程与客户端/编排系统之间」的边界，不是上游策略，
	// 因此都不该写死在代码里——不同部署（反代链、容器编排、Windows 原生）合理值不同。
	Server struct {
		// MaxPayloadBytes chat 入站请求体上限（字节）。默认 64 MiB，允许 8–512 MiB。
		// 越界 fail fast 而不是静默钳：一个被悄悄改小的上限会在长会话上误杀正常请求，
		// 且现象是「偶发 413」，极难归因。
		//
		// 与 Python 侧 WB_GATEWAY_MAX_BODY_MB（默认 32 MB）不要强行统一：Go 侧是最后
		// 一道护栏，宜宽不宜窄；两边同时收紧会让长会话先撞 Python 再撞 Go。
		MaxPayloadBytes int64 `json:"max_payload_bytes"`
		// ReadTimeout 入站请求读 body 的总时长上限（如 "300s"）。空 = 默认 300s；
		// 显式 "0" = 不限（慢连接可以长期占一个 goroutine，只在完全可信的内网用）。
		ReadTimeout string `json:"read_timeout"`
		// ShutdownTimeout 收到 SIGTERM / 更新重启时等在途请求排干的窗口（如 "30s"）。
		// 空 = 默认 30s；显式 "0" = 不等待，直接 Close（在途 SSE 会被立刻掐断）。
		ShutdownTimeout string `json:"shutdown_timeout"`
		// HeadKeepalive 等上游首帧期间向客户端补 SSE 注释帧的间隔。
		// 缺省 "1500ms"；"0" = 关闭（回到首帧否决窗口内零字节的旧行为）。
		// 改动需重启进程。
		HeadKeepalive string `json:"head_keepalive"`
	} `json:"server"`

	Cooldown struct {
		// hard_credit / err_threshold / err_cooldown 三个历史键已退役：
		// 硬冷却固定为次日 04:00（CooldownUntilTomorrow4AM），连续错误语义并入熔断器。
		// 旧 config 中的这些键因 JSON 未知字段而自然忽略，不报错。
		SoftRate string `json:"soft_rate"` // "600s"，软限流冷却基数
		// SoftRateMax 软冷却指数退避的封顶，默认 "2h"。
		// 空值回落默认，非法值报错（处理风格同 soft_rate）。
		SoftRateMax string `json:"soft_rate_max"` // "2h"
		// CreditExhausted 积分耗尽后的冷却时长（如 "10m"）。空 = 旧行为：硬冷却到次日 04:00
		// （等签到恢复）。配了就只退出这一小段，到期回到候选池（issue #78）。
		CreditExhausted string `json:"credit_exhausted"`
	} `json:"cooldown"`

	Schedule config.Schedule `json:"schedule"`

	// Admin 运维管理端点开关（issue #138/#118）。默认**关闭**：管理能力默认不暴露，
	// 避免「开了网关就等于开了账号管理面」。开启后
	// /admin/accounts/{uid}/{disable,enable,revive} 可用；鉴权与 /status 同源
	// （withAuth + 同一个 api_key，不另立管理密钥）。
	Admin struct {
		Enabled bool `json:"enabled"` // 默认 false
	} `json:"admin"`

	// Models 模型策略段。
	Models struct {
		// Hidden 全局隐藏名单：裸名 = 两个域都藏，`cn:` / `global:` 前缀只藏对应域。
		//
		// 两份闸都要：列表过滤 + 点名调用直接拒绝。只藏列表等于没藏——客户端存下
		// id 后照样能调。
		//
		// 这份配置是 Python 面板「模型可见性」设置的**单向镜像**：面板把名单写进
		// config.json 的 models.hidden，Go 只读不写。两者不能各存一份——那必然漂移。
		Hidden []string `json:"hidden"`
	} `json:"models"`

	Global struct {
		// Enabled global realm 路由开关。缺省 true：Realm() 正常把 realm=global/
		// domain=workbuddy.ai 的账号判为 global 并路由 global base/路径。
		// 显式 "enabled": false 关闭（逃生门，纯 CN 锁定：即便 auth 写了 realm=global
		// 也不路由，auth.Realm() 双保险的第一道闸）。纯 CN 部署行为不变：CN 账号
		// 恒判 cn，global base 只在 realm=global 的账号上被使用。
		Enabled bool `json:"enabled"`
		// ChatBase / BillingBase 国际版上游 base 覆盖；空 = 回落内置默认
		// https://www.workbuddy.ai（D5，internal/upstream.defaultGlobalBase）。
		ChatBase    string `json:"chat_base"`
		BillingBase string `json:"billing_base"`
	} `json:"global"`

	Upstream struct {
		// TimeoutSeconds 短 RPC（refresh/checkin/balance/FetchModels）总时长上限，默认 120。
		TimeoutSeconds int `json:"timeout_seconds"`
		// HeaderTimeoutSeconds 聊天 SSE 首字节前（响应头）上限；<=0 回落 TimeoutSeconds。
		HeaderTimeoutSeconds int `json:"header_timeout_seconds"`
		// IdleTimeoutSeconds 聊天 SSE 流中空闲上限（活跃吐数据续命不掐）；<=0 回落默认 300。
		IdleTimeoutSeconds int `json:"idle_timeout_seconds"`
		// UserAgent 出站 User-Agent 显式覆盖（非空时全路径生效，优先于默认三段式）。
		// 全部出站请求生效：chat/refresh/checkin/balance/report/travel/FetchModels。
		// issue #42 深挖：官网「使用端」列基于出站请求 UA 的服务端归因，官方 WorkBuddy
		// 桌面 UA 为 `WorkBuddy/<version>`。默认值已对齐官方（A 段变更），用户仍可配完全
		// 自定义值改写。
		UserAgent string `json:"user_agent"`
		// ClientVersion WorkBuddy 客户端版本段（出站 UA 的 `WorkBuddy/<ver>` 与白名单
		// 头组 X-IDE-Version 的取值）。空 = 内置默认，**按 realm 分档**：国内 5.13.1 /
		// 国际 5.12.5（两侧分发包不同档）；显式配置则两条链路都随配置走。
		ClientVersion string `json:"client_version"`
		// CliVersion 出站 UA 中 `CLI/<ver>` 段的版本。空 = 内置默认，按 realm 分档：
		// 国内 2.185.0 / 国际 2.181.0（随各分发包内置的 @genie/agent-cli）；显式配置
		// 则随配置走。
		CliVersion string `json:"cli_version"`

		// DeviceToken 设备风控 Token（X-Device-Token 头）静态全局兜底；空 = 不注入。
		// 解析优先级：按号推送 > device_token_file > 全局推送（含内置供给器）> 账号凭证 > 本项（见 internal/upstream/device_token.go）。
		DeviceToken string `json:"device_token"`
		// DeviceTokenFile device token 文件或按号目录路径（5 秒热读缓存；目录模式按 <dir>/<uid>.txt，缺号不回退）。
		DeviceTokenFile string `json:"device_token_file"`
		// DeviceTokenIntl 国际版是否也发 X-Device-Token（默认 false：只发 CN，避免多号共用设备令牌被关联）。
		DeviceTokenIntl bool `json:"device_token_intl"`
		// DeviceTokenSDKDir 非空 = 启用内置供给器：由本进程周期拉起本机 WorkBuddy 桌面端
		// 自带的 native/turing-sdk 目录生成真实令牌（4 分钟刷新，失败 1 分钟重试），写入
		// 内存全局推送槽位。本仓不下载、不分发 SDK / Node / Wine，目录须用户自备。
		DeviceTokenSDKDir string `json:"device_token_sdk_dir"`
		// DeviceTokenNode 运行 SDK 用的可执行文件（WorkBuddy-app.exe / node / node.exe；
		// 空 = PATH 里的 node）。非 Windows 上指向 .exe 时自动经 wine64/wine 执行。
		DeviceTokenNode string `json:"device_token_node"`
		// DeviceTokenMaxLen 设备令牌长度上限（字节）；0/未设 = 内置默认 64KiB。真机 5.13.x
		// 令牌实测 22–30KB，旧 4096 上限会误拒真令牌（issue #441），可经本配置或 env
		// WB2A_DEVICE_TOKEN_MAX_LEN 抬高。仅校验门槛，不预分配内存。
		DeviceTokenMaxLen int `json:"device_token_max_len"`
		// ClientName 用量归属头 X-Product/X-IDE-Name/X-IDE-Type 的取值。
		// 空（缺省）= "WorkBuddy"：伪造官方桌面端指纹（X-IDE-* 四头 + X-Agent-Purpose，
		// 上游用量归因不再出现 client/agentPurpose 为空的网关特征）。
		// 显式配 "SaaS" 还原旧行为（仅 X-Product="SaaS"，不设 X-IDE-*）。
		ClientName string `json:"client_name"`
		// PassthroughIP 是否透传客户端 IP（X-Forwarded-For/X-Real-IP 首段）给上游。
		// 缺省 false（反代安全边界：不把内网/代理 IP 暴露给上游）；true 才透传。
		PassthroughIP bool `json:"passthrough_ip"`
		// GzipBody chat 请求体超过阈值时用 gzip 压缩后再发上游（issue #297）。
		// 缺省 true：服务器出口带宽窄时（实测 1Mbps）3MB 上下文可省 20s+ 首字节；
		// 小于阈值（64KB）的请求不压缩，短对话零开销。排障可显式配 false。
		GzipBody bool `json:"gzip_body"`
		// HTTP2 出站启用 HTTP/2（issue #392）。默认 false：现行 HTTP/1.1 路径经过
		// 长流/代理/WAF 验证；开启前请确认 SSE 长流与线路代理在目标网络可用。
		HTTP2 bool `json:"http2"`
		// RestrictionHoldSeconds 11140 风控连坐的全池暂停时长（秒），缺省 1800。
		// 上游把「账号存在异常行为」判在设备/出口上：一个请求顺着换号打下去会把
		// 一串账号送进风控。命中 11140 网关一律就地停手（不换号）；同一 15 分钟窗
		// 内出现阈值个不同账号被限制时，再全池暂停这么久（期间 503 + Retry-After）。
		// 0 = 关掉全池暂停，只保留「命中即停手」。改动需重启进程。
		RestrictionHoldSeconds int `json:"restriction_hold_seconds"`
	} `json:"upstream"`

	Features struct {
		// SanitizeBlacklistFingerprints 出站请求体黑名单指纹脱敏（默认 true；false 完全还原）。
		SanitizeBlacklistFingerprints bool `json:"sanitize_blacklist_fingerprints"`
		// SanitizeExtraFeatures 运行期追加的特征预检串：任一命中即进入净化。
		// 上游黑名单是逐词扩充的（GUI 句 → workspace root → 后续还会加），
		// 放配置里就不必为每个新词重编译镜像；空 = 只用内置静态表。
		SanitizeExtraFeatures []string `json:"sanitize_extra_features"`
		// SanitizeExtraRewrites 运行期追加的逐字替换对，格式 [["原串","替换串"], …]。
		// 只做精确替换（大小写敏感），与 sanitize_extra_features 配套使用：
		// 通常把新增词先加进 features 保证进入净化分支，再加进 rewrites 做实际改写。
		SanitizeExtraRewrites [][2]string `json:"sanitize_extra_rewrites"`
	} `json:"features"`

	Prompt struct {
		// Mode passthrough（默认）= 透传客户端原始 system（撞 11-128 时由内容抢救
		// 逐级处理，最后一层才换 Degraded）；
		// custom = 网关用自有系统提示词替换客户端 system/developer（显式配置仍可覆盖回替换）；
		// append = 两者并用：开头连续 system/developer 块后插网关 system，既有消息逐字不动（issue #129）。
		Mode string `json:"mode"` // "custom" / "append" / "passthrough"
		// File 提示词文件路径；空 = 中性兜底 prompt.Degraded（issue #498 起不再内置人设）；
		// 路径非空但不可读 → 启动报错（fail fast，避免静默回落到兜底文本）。
		File string `json:"file"`
	} `json:"prompt"`

	// PromptText 解析后的系统提示词文本（custom/append 模式使用）。
	PromptText string `json:"-"`

	Upstash struct {
		URL   string `json:"url"`   // 空 = 纯内存模式；支持完整 rediss:// URL 或 https://xxx.upstash.io host
		Token string `json:"token"` // url 非完整连接串时用于组装 rediss://default:<token>@<host>:6379
	} `json:"upstash"`

	Pool struct {
		// 大上下文请求的选号策略（本地增强）：请求体 ≥ large_request_bytes 时生效。
		//   sticky（默认）—— 保留会话粘性，首次绑定后整段会话固定走同一账号，
		//     上游 prompt cache 可以持续命中；只有「首次绑定」会在窗口内分散到不同号。
		//   rotate —— 0044 旧行为：放弃会话粘性、逐请求换号，并在
		//     large_request_cooldown 窗口内不再复用同号。缓存命中率低，仅在上游
		//     风控极严、宁可牺牲缓存也要把大请求摊开时使用。
		LargeRequestBytes    int    `json:"large_request_bytes"`    // 默认 262144；<=0 关闭
		LargeRequestCooldown string `json:"large_request_cooldown"` // 默认 "90s"
		LargeRequestMode     string `json:"large_request_mode"`     // "sticky"（默认）/ "rotate"
		CreditFloor          int64  `json:"credit_floor"`           // 保底积分（issue #364）：低于该值的账号只作最后候选，0 = 关闭
		MaxInFlight          int    `json:"max_in_flight"`          // 单账号最大在途请求数，0 = 不限
		MaxInFlightGlobal    int    `json:"max_in_flight_global"`   // global 域单账号在途上限（WAF 403 风控分档），0 = 回落 max_in_flight
		BreakerThreshold     int    `json:"breaker_threshold"`      // 连续失败次数触发熔断，默认 3
		BreakerCooldown      string `json:"breaker_cooldown"`       // 基础熔断时长，默认 "30m"
		BreakerCooldownMax   string `json:"breaker_cooldown_max"`   // 指数退避封顶，默认 "6h"
		// 连败降权（issue #114「累计错误率高/连续失败 N 次的账号移出候选池一段时间」）：
		// ErrClient/传输层这类「不罚号」失败连续计数，达阈临时出池。与冷却/熔断
		// 并存取更长者不叠加。默认 5 次 / 10m。
		DegradeThreshold   int     `json:"degrade_threshold"`    // 连败次数触发降权，默认 5
		DegradeCooldown    string  `json:"degrade_cooldown"`     // 降权时长（固定，非指数退避），默认 "10m"
		DegradeCooldownMax string  `json:"degrade_cooldown_max"` // 降权时长的上限钳制，默认 "2h"（仅当 cooldown 超该值才钳制）
		IdleWeightPerHour  float64 `json:"idle_weight_per_hour"` // 闲置补偿：每小时未用 +0.5 权重
		IdleWeightMax      float64 `json:"idle_weight_max"`      // 闲置补偿封顶，默认 5.0
		// ExpiringSoon 快过期积分窗口（如 "168h"=7天）：签到查余额时，到期时间在此窗口内
		// 的积分被标记为"快过期"，选号优先消耗（issue:积分过期）。空/0 = 禁用分桶。
		ExpiringSoon string `json:"expiring_soon"`
		// ExpiringFirst 临期积分优先（参考仓 #610）：新会话只在「窗口内最早到期那一天」
		// 的候选里抽签，让快作废的积分先花掉；已绑定会话不受影响。默认关闭。
		// 依赖 expiring_soon 窗口（窗口为 0 时本项不生效），两者一起开才有意义。
		ExpiringFirst bool `json:"expiring_first"`
		// CostExploreInterval costTier 条件探索窗口（issue #136 方案 a′）：tier 0
		// 垄断层存在且 tier 1 有成员时，距上次探索 ≥ 窗口则本次 pick 生效层切
		// tier 1-only（探索=搭车改道，零新增上游请求；成功即毕业，失败走既有
		// 错误策略）。默认 "30m"（≤48 次/天/模型）；"0" 关停（完全回到现状行为）；
		// 空值回落默认。
		CostExploreInterval string `json:"cost_explore_interval"`
	} `json:"pool"`

	SessionSticky struct {
		Enabled    bool   `json:"enabled"`     // 默认 true
		TTL        string `json:"ttl"`         // 会话绑定 TTL，默认 "30m"
		GCInterval string `json:"gc_interval"` // 会话 GC 周期，默认 "5m"
	} `json:"session_sticky"`

	// 解析后
	SoftRateDur             time.Duration `json:"-"`
	SoftRateMaxDur          time.Duration `json:"-"`
	CreditExhaustedDur      time.Duration `json:"-"`
	BreakerCooldownDur      time.Duration `json:"-"`
	BreakerCooldownMaxD     time.Duration `json:"-"`
	DegradeCooldownDur      time.Duration `json:"-"`
	DegradeCooldownMaxD     time.Duration `json:"-"`
	SessionTTL              time.Duration `json:"-"`
	LargeRequestCooldownDur time.Duration `json:"-"`
	SessionGCInterval       time.Duration `json:"-"`
	ExpiringSoonDur         time.Duration `json:"-"`
	// KeepaliveRefreshWindowDur 解析后的 schedule.keepalive_refresh_window（config.Normalize 已校验 > 0）。
	KeepaliveRefreshWindowDur time.Duration `json:"-"`
	// CostExploreIntervalDur 解析后的 costTier 探索窗口（issue #136）；0 = 关停。
	CostExploreIntervalDur time.Duration `json:"-"`
	// Server 段解析后的时长（0 是合法值：ReadTimeout=不限 / ShutdownTimeout=立即退出，
	// 所以用指针以外的额外布尔区分「显式 0」与「没写」，见 normalize）。
	ReadTimeoutDur     time.Duration `json:"-"`
	ShutdownTimeoutDur time.Duration `json:"-"`
	// HeadKeepaliveDur 解析后的首帧心跳间隔（缺省 1.5s，0 = 关闭）。
	HeadKeepaliveDur time.Duration `json:"-"`
}

// Default 默认配置。
func Default() *Config {
	c := &Config{
		// 默认只绑回环：日志 + 面板 + 空 api_key 同时暴露在公网是最危险的配置组合。
		// 要对外先过反代（nginx/caddy），确需直连再显式改 0.0.0.0:7863。
		Listen:    "127.0.0.1:7863",
		APIKey:    "",
		AuthDir:   "./auths",
		StateFile: "./data/state.json",
	}
	c.Cooldown.SoftRate = "600s"
	c.Cooldown.SoftRateMax = "2h"
	// 排程段默认值由 internal/config 集中维护（cmd/server 与 cmd/activity 共用，
	// 消除 issue #49 的默认值漂移）。
	c.Schedule = config.DefaultSchedule()
	c.Upstream.TimeoutSeconds = 120
	c.Upstream.RestrictionHoldSeconds = 1800
	// HeaderTimeoutSeconds/IdleTimeoutSeconds 默认 0（未设置态），回落见 normalize()。
	c.Upstream.HeaderTimeoutSeconds = 0
	c.Upstream.IdleTimeoutSeconds = 0
	// Global.Enabled 缺省 true（纯 CN 行为不变：CN 账号恒判 cn，global base 不被使用）；
	// ChatBase/BillingBase 缺省空（回落内置默认）。
	c.Global.Enabled = true
	// 出站指纹默认伪造官方 WorkBuddy 桌面端：UA 三段式 + X-IDE-* 头组
	// （upstream.Client 的 attributionClientName 空值也回落 WorkBuddy，双保险）；
	// 显式 client_name="SaaS" 还原旧行为。
	c.Upstream.ClientName = "WorkBuddy"
	// 大请求体压缩默认开：省的是本机出口带宽（issue #297 实测 1Mbps 出口下 3MB 差 20s+）。
	c.Upstream.GzipBody = true
	c.Features.SanitizeBlacklistFingerprints = true
	reasoningFallback := true
	c.ReasoningAsContent = &reasoningFallback
	c.Prompt.Mode = "passthrough" // 缺省 passthrough：默认透传客户端原始 system；显式配置 custom 仍可覆盖回替换
	c.Pool.MaxInFlight = 3
	// MaxInFlightGlobal 缺省 2：global 域 WAF 风控更紧，压低单号并发（WAF 403
	// 修复 P1-1）；0/负数 normalize 回落。显式 0 需配 -1 之外的方式关闭分档
	// ——这里约定 0 = 未设置回落默认 2（与 max_in_flight 的 0=不限语义不同，
	// 分档键的 0 没有合理语义，回退分档默认最稳）。
	c.Pool.MaxInFlightGlobal = 2
	c.Pool.BreakerThreshold = 3
	c.Pool.BreakerCooldown = "30m"
	c.Pool.BreakerCooldownMax = "6h"
	c.Pool.DegradeThreshold = 5
	c.Pool.DegradeCooldown = "10m"
	c.Pool.DegradeCooldownMax = "2h"
	c.Pool.IdleWeightPerHour = 0.5
	c.Pool.IdleWeightMax = 5.0
	c.Pool.ExpiringSoon = "168h" // 快过期窗口默认 7 天：官方活动奖励积分多在两周内过期
	// costTier 探索默认 30m（issue #136：垄断破除 + 搭车改道零新增请求）；"0" 关停。
	c.Pool.CostExploreInterval = "30m"
	c.SessionSticky.Enabled = true
	c.SessionSticky.TTL = "30m"
	c.SessionSticky.GCInterval = "5m"
	// server 段默认值：64 MiB / 300s / 30s。
	// ReadTimeout 从旧硬编码的 60s 放宽到 300s——反代链上传大 body 超过 60 秒会被
	// 掐成 "read body: i/o timeout"，客户端看到的是「请求没到」而不是「上传太慢」。
	// ShutdownTimeout 从旧硬编码的 5s 放宽到 30s——5 秒必然掐断在途 SSE，长流式
	// 响应合法时长可达分钟级，容器每次重启都会留下「内容正常但连接被重置」。
	c.Server.MaxPayloadBytes = 64 << 20
	c.Server.ReadTimeout = "300s"
	c.Server.ShutdownTimeout = "30s"
	return c
}

// Load 从文件读，再用 WB2A_* env 覆盖。
// UTF-8 BOM 在解析前剥掉：Windows 记事本「UTF-8 带 BOM」保存的 JSON 会让
// json.Unmarshal 直接报 invalid character '\ufeff'，启动 Fatalf（hub#62 同款）。
func Load(path string) (*Config, error) {
	c := Default()
	if path != "" {
		raw, err := os.ReadFile(path)
		if err != nil {
			return nil, fmt.Errorf("read config: %w", err)
		}
		raw = bytes.TrimPrefix(raw, []byte{0xEF, 0xBB, 0xBF})
		if err := json.Unmarshal(raw, c); err != nil {
			return nil, fmt.Errorf("parse config: %w", err)
		}
	}
	applyEnv(c)
	if err := c.normalize(); err != nil {
		return nil, err
	}
	// 非回环监听 + 空/样例占位 api_key = 对外无有效鉴权（issue #458）：直接拒绝启动，
	// 而不是只打一条 WARN。放在 env 覆盖之后：WB2A_API_KEY / WB2A_LISTEN 都算数。
	if err := insecureKeyError(c.Listen, c.APIKey); err != nil {
		return nil, err
	}
	return c, nil
}

func applyEnv(c *Config) {
	if v := os.Getenv("WB2A_LISTEN"); v != "" {
		c.Listen = v
	}
	if v := os.Getenv("WB2A_API_KEY"); v != "" {
		c.APIKey = v
	}
	if v := os.Getenv("WB2A_AUTH_DIR"); v != "" {
		c.AuthDir = v
	}
	if v := os.Getenv("WB2A_STATE_FILE"); v != "" {
		c.StateFile = v
	}
	if v := os.Getenv("WB2A_SOFT_RATE"); v != "" {
		c.Cooldown.SoftRate = v
	}
	if v := os.Getenv("WB2A_SOFT_RATE_MAX"); v != "" {
		c.Cooldown.SoftRateMax = v
	}
	if v := os.Getenv("WB2A_CREDIT_EXHAUSTED"); v != "" {
		c.Cooldown.CreditExhausted = v
	}
	if v := strings.TrimSpace(os.Getenv("WB2A_REASONING_AS_CONTENT")); v != "" {
		on := !(v == "0" || strings.EqualFold(v, "false") || strings.EqualFold(v, "off"))
		c.ReasoningAsContent = &on
	}
	if v := strings.TrimSpace(os.Getenv("WB2A_PROXIES")); v != "" {
		var table map[string]string
		if err := json.Unmarshal([]byte(v), &table); err == nil {
			c.Proxies = table
		}
	}
	if v := os.Getenv("WB2A_TIMEOUT_SECONDS"); v != "" {
		if n, err := strconv.Atoi(v); err == nil {
			c.Upstream.TimeoutSeconds = n
		}
	}
	if v := os.Getenv("WB2A_HEADER_TIMEOUT_SECONDS"); v != "" {
		if n, err := strconv.Atoi(v); err == nil {
			c.Upstream.HeaderTimeoutSeconds = n
		}
	}
	if v := os.Getenv("WB2A_IDLE_TIMEOUT_SECONDS"); v != "" {
		if n, err := strconv.Atoi(v); err == nil {
			c.Upstream.IdleTimeoutSeconds = n
		}
	}
	if v := os.Getenv("WB2A_RESTRICTION_HOLD_SECONDS"); v != "" {
		if n, err := strconv.Atoi(v); err == nil {
			c.Upstream.RestrictionHoldSeconds = n
		}
	}
	if v := os.Getenv("WB2A_USER_AGENT"); v != "" {
		c.Upstream.UserAgent = v
	}
	if v := os.Getenv("WB2A_DEVICE_TOKEN"); v != "" {
		c.Upstream.DeviceToken = v
	}
	if v := os.Getenv("WB2A_DEVICE_TOKEN_FILE"); v != "" {
		c.Upstream.DeviceTokenFile = v
	}
	if v := os.Getenv("WB2A_DEVICE_TOKEN_INTL"); v != "" {
		if b, err := strconv.ParseBool(v); err == nil {
			c.Upstream.DeviceTokenIntl = b
		}
	}
	if v := os.Getenv("WB2A_DEVICE_TOKEN_SDK_DIR"); v != "" {
		c.Upstream.DeviceTokenSDKDir = v
	}
	if v := os.Getenv("WB2A_DEVICE_TOKEN_NODE"); v != "" {
		c.Upstream.DeviceTokenNode = v
	}
	if v := os.Getenv("WB2A_DEVICE_TOKEN_MAX_LEN"); v != "" {
		if n, err := strconv.Atoi(v); err == nil {
			c.Upstream.DeviceTokenMaxLen = n
		}
	}
	if v := os.Getenv("WB2A_CLIENT_NAME"); v != "" {
		c.Upstream.ClientName = v
	}
	if v := os.Getenv("WB2A_CLIENT_VERSION"); v != "" {
		c.Upstream.ClientVersion = v
	}
	if v := os.Getenv("WB2A_CLI_VERSION"); v != "" {
		c.Upstream.CliVersion = v
	}
	if v := os.Getenv("WB2A_PASSTHROUGH_IP"); v != "" {
		if b, err := strconv.ParseBool(v); err == nil {
			c.Upstream.PassthroughIP = b
		}
	}
	if v := os.Getenv("WB2A_GZIP_BODY"); v != "" {
		if b, err := strconv.ParseBool(v); err == nil {
			c.Upstream.GzipBody = b
		}
	}
	if v := os.Getenv("WB2A_HTTP2"); v != "" {
		if b, err := strconv.ParseBool(v); err == nil {
			c.Upstream.HTTP2 = b
		}
	}
	if v := os.Getenv("WB2A_SANITIZE_FINGERPRINTS"); v != "" {
		if b, err := strconv.ParseBool(v); err == nil {
			c.Features.SanitizeBlacklistFingerprints = b
		}
	}
	if v := os.Getenv("WB2A_PROMPT_MODE"); v != "" {
		c.Prompt.Mode = v
	}
	if v := os.Getenv("WB2A_PROMPT_FILE"); v != "" {
		c.Prompt.File = v
	}
	if v := os.Getenv("WB2A_EXPIRING_SOON"); v != "" {
		c.Pool.ExpiringSoon = v
	}
	if v := os.Getenv("WB2A_EXPIRING_FIRST"); v != "" {
		if b, err := strconv.ParseBool(v); err == nil {
			c.Pool.ExpiringFirst = b
		}
	}
	if v := os.Getenv("WB2A_ADMIN_ENABLED"); v != "" {
		if b, err := strconv.ParseBool(v); err == nil {
			c.Admin.Enabled = b
		}
	}
}

// insecureKeyError 非回环监听 + 空/样例占位 api_key 时返回错误（issue #458）。
//
// 空 api_key = 完全无鉴权（httpauth.VerifyBearer 对空 key 恒放行）；样例占位符
// test_key 公开在仓库与镜像里。叠加非回环监听（0.0.0.0 / :: / 具体网卡）即把网关
// 与面板 API 暴露给能访问该端口的所有人，所以直接拒绝加载，而不是启动时只打 WARN。
func insecureKeyError(listen, apiKey string) error {
	if apiKey != "" && apiKey != "test_key" {
		return nil
	}
	host, _, err := net.SplitHostPort(listen)
	if err != nil {
		host = listen // 非 host:port 形态：按具名地址保守处理
	}
	switch {
	case host == "127.0.0.1", host == "::1", strings.EqualFold(host, "localhost"):
		return nil // 只听回环
	}
	what := "为空（网关与面板完全不鉴权）"
	if apiKey != "" {
		what = "为样例占位符 test_key（公开在仓库里）"
	}
	return fmt.Errorf("api_key %s，且监听 %s 非回环地址——对外无有效鉴权，拒绝启动。"+
		"请设置 api_key 或环境变量 WB2A_API_KEY（如 openssl rand -hex 24），或把 listen 改回 127.0.0.1:7863", what, listen)
}

func (c *Config) normalize() error {
	var err error
	if c.SoftRateDur, err = time.ParseDuration(c.Cooldown.SoftRate); err != nil {
		return fmt.Errorf("cooldown.soft_rate: %w", err)
	}
	// 空值回落默认 2h（Default() 已置值；此兜底覆盖显式 "" 与 Default() 被绕过的场景）。
	if c.Cooldown.SoftRateMax == "" {
		c.Cooldown.SoftRateMax = "2h"
	}
	if c.SoftRateMaxDur, err = time.ParseDuration(c.Cooldown.SoftRateMax); err != nil {
		return fmt.Errorf("cooldown.soft_rate_max: %w", err)
	}
	// 出口线路表：名字与地址都去空白；scheme 只认 http/https/socks5/socks5h。
	// 这里**启动即校验**：地址写错时让上游起不来（带明确提示），比跑起来以后每个
	// 请求都失败容易发现得多；线路名查不到（账号引用了不存在的名字）则在用时明确报错。
	if c.ReasoningAsContent == nil {
		on := true
		c.ReasoningAsContent = &on
	}
	if len(c.Proxies) > 0 {
		clean := make(map[string]string, len(c.Proxies))
		for name, addr := range c.Proxies {
			n := strings.TrimSpace(name)
			v := strings.TrimSpace(addr)
			if n == "" || v == "" {
				continue
			}
			u, err := url.Parse(v)
			if err != nil {
				return fmt.Errorf("proxies[%s]: %w", n, err)
			}
			switch strings.ToLower(u.Scheme) {
			case "http", "https", "socks5", "socks5h":
			default:
				return fmt.Errorf("proxies[%s]: 不支持的协议 %q（只能是 http/https/socks5/socks5h）", n, u.Scheme)
			}
			if u.Host == "" {
				return fmt.Errorf("proxies[%s]: 地址缺少主机名（%q）", n, v)
			}
			clean[n] = v
		}
		c.Proxies = clean
	}

	// 积分耗尽后的冷却时长（issue #78）：空 = 保持「硬冷却到次日 04:00」的旧行为；
	// 填了必须是正时长（负值会让冷却立即到期，等于没冷却 —— 与其静默放行，不如报错）。
	if v := strings.TrimSpace(c.Cooldown.CreditExhausted); v == "" {
		c.CreditExhaustedDur = 0
	} else {
		d, perr := time.ParseDuration(v)
		if perr != nil {
			return fmt.Errorf("cooldown.credit_exhausted: %w", perr)
		}
		if d <= 0 {
			return fmt.Errorf("cooldown.credit_exhausted: must be a positive duration, got %q", v)
		}
		c.CreditExhaustedDur = d
	}
	if c.BreakerCooldownDur, err = time.ParseDuration(c.Pool.BreakerCooldown); err != nil {
		return fmt.Errorf("pool.breaker_cooldown: %w", err)
	}
	if c.BreakerCooldownMaxD, err = time.ParseDuration(c.Pool.BreakerCooldownMax); err != nil {
		return fmt.Errorf("pool.breaker_cooldown_max: %w", err)
	}
	if c.DegradeCooldownDur, err = time.ParseDuration(c.Pool.DegradeCooldown); err != nil {
		return fmt.Errorf("pool.degrade_cooldown: %w", err)
	}
	if c.DegradeCooldownMaxD, err = time.ParseDuration(c.Pool.DegradeCooldownMax); err != nil {
		return fmt.Errorf("pool.degrade_cooldown_max: %w", err)
	}
	if c.Pool.LargeRequestCooldown == "" {
		c.Pool.LargeRequestCooldown = "90s"
	}
	if c.LargeRequestCooldownDur, err = time.ParseDuration(c.Pool.LargeRequestCooldown); err != nil {
		return fmt.Errorf("pool.large_request_cooldown: %w", err)
	}
	if c.Pool.LargeRequestBytes == 0 {
		c.Pool.LargeRequestBytes = 262144
	}
	// 保底积分（issue #364）：负数非法，归零等于关闭。
	if c.Pool.CreditFloor < 0 {
		c.Pool.CreditFloor = 0
	}
	// 大请求选号策略：缺省 sticky（保留会话粘性、缓存优先），rotate 才走 0044 的
	// 逐请求轮换。写错不能静默回落——那会让人以为切换生效了，实际还在旧策略上。
	// 空串 = 未设置（老配置文件），按 sticky 归一。
	if c.Pool.LargeRequestMode == "" {
		c.Pool.LargeRequestMode = "sticky"
	}
	switch c.Pool.LargeRequestMode {
	case "sticky", "rotate":
	default:
		return fmt.Errorf("pool.large_request_mode: %q 不是合法值（sticky / rotate）", c.Pool.LargeRequestMode)
	}
	if c.SessionTTL, err = time.ParseDuration(c.SessionSticky.TTL); err != nil {
		return fmt.Errorf("session_sticky.ttl: %w", err)
	}
	if c.SessionGCInterval, err = time.ParseDuration(c.SessionSticky.GCInterval); err != nil {
		return fmt.Errorf("session_sticky.gc_interval: %w", err)
	}
	if c.Pool.BreakerThreshold <= 0 {
		c.Pool.BreakerThreshold = 3
	}
	// 连败降权参数缺省归一（非法/未设置回落默认，与 breaker_threshold 同风格）。
	if c.Pool.DegradeThreshold <= 0 {
		c.Pool.DegradeThreshold = 5
	}
	if c.Pool.DegradeCooldown == "" {
		c.Pool.DegradeCooldown = "10m"
	}
	if c.Pool.DegradeCooldownMax == "" {
		c.Pool.DegradeCooldownMax = "2h"
	}
	// global 在途分档：0/负数视为未设置回落默认 2（WAF 403 修复 P1-1）。
	if c.Pool.MaxInFlightGlobal <= 0 {
		c.Pool.MaxInFlightGlobal = 2
	}
	if c.Pool.IdleWeightPerHour <= 0 {
		c.Pool.IdleWeightPerHour = 0.5
	}
	if c.Pool.IdleWeightMax <= 0 {
		c.Pool.IdleWeightMax = 5.0
	}
	// 快过期窗口：空值回落默认 168h（Default 已置；此兜底覆盖显式 ""）；显式 "0"/负值 = 禁用分桶。
	if c.Pool.ExpiringSoon == "" {
		c.Pool.ExpiringSoon = "168h"
	}
	if c.ExpiringSoonDur, err = time.ParseDuration(c.Pool.ExpiringSoon); err != nil {
		return fmt.Errorf("pool.expiring_soon: %w", err)
	}
	if c.ExpiringSoonDur < 0 {
		c.ExpiringSoonDur = 0 // 负值视为禁用，避免 upstream 判定窗口反转
	}
	// costTier 探索窗口（issue #136）：空值回落默认 30m（Default 已置；此兜底覆盖
	// 显式 ""）；"0" 是合法值（关停，完全回到现状行为），不回落；负值钳 0 同关停
	// （"−5m" 无合理语义）。
	if c.Pool.CostExploreInterval == "" {
		c.Pool.CostExploreInterval = "30m"
	}
	if c.CostExploreIntervalDur, err = time.ParseDuration(c.Pool.CostExploreInterval); err != nil {
		return fmt.Errorf("pool.cost_explore_interval: %w", err)
	}
	if c.CostExploreIntervalDur < 0 {
		c.CostExploreIntervalDur = 0
	}
	if c.Upstream.TimeoutSeconds <= 0 {
		c.Upstream.TimeoutSeconds = 120
	}
	// header 缺省回落 timeout（保"首字节前换号"既有语义）；idle 缺省走内置大值。
	// 任务书约定：0 一律视为"未设置"走默认，真正的"禁用"留待后续（避免歧义）。
	if c.Upstream.HeaderTimeoutSeconds <= 0 {
		c.Upstream.HeaderTimeoutSeconds = c.Upstream.TimeoutSeconds
	}
	if c.Upstream.IdleTimeoutSeconds <= 0 {
		c.Upstream.IdleTimeoutSeconds = 300
	}
	// 11140 连坐暂停时长：0 = 关闭（只保留命中即停手），负值无意义。
	if c.Upstream.RestrictionHoldSeconds < 0 {
		return fmt.Errorf("upstream.restriction_hold_seconds: 负值 %d 无意义（0 = 关闭）", c.Upstream.RestrictionHoldSeconds)
	}
	if !strings.HasPrefix(c.Listen, ":") && !strings.Contains(c.Listen, ":") {
		c.Listen = ":" + c.Listen
	}
	if err := c.normalizeServer(); err != nil {
		return err
	}
	// fail-fast（设计 supplement §4.1）：admin.enabled=true 且 api_key 为空 = 未鉴权的
	// mutation 端点（disable/revive 是可用性操作，风险高于 /status 读泄漏），拒绝启动。
	// 校验放 applyEnv 之后：env 覆盖（WB2A_ADMIN_ENABLED / WB2A_API_KEY）与 config
	// 两条入口最终状态一致拦截。
	if c.Admin.Enabled && strings.TrimSpace(c.APIKey) == "" {
		return fmt.Errorf("admin.enabled=true 但 api_key 为空：请设置 api_key 或将 admin.enabled 置 false")
	}
	// 排程段归一（空数组回落默认、ActivityReportCount 归一、小时范围校验）
	// 由 internal/config 统一实现，cmd/server 与 cmd/activity 共用同一份语义。
	if err := c.Schedule.Normalize(); err != nil {
		return err
	}
	// 保活窗口：Normalize 已校验并归一为 > 0，这里只做解析。
	// 不复制参考仓「运行期 0 = 不过滤 / 配置校验拒绝 0」的两套口径——两处各说一套
	// 正是它的历史遗留，本地只保留「校验拒绝」这一种，要不过滤请配大值。
	if c.KeepaliveRefreshWindowDur, err = time.ParseDuration(c.Schedule.KeepaliveRefreshWindow); err != nil {
		return fmt.Errorf("schedule.keepalive_refresh_window: %w", err)
	}
	return c.normalizePrompt()
}

// normalizeServer 校验并解析 server 段。
//
// 三条边界各自 fail fast，不做静默钳制：
//   - max_payload_bytes 允许 8–512 MiB。写错一个数量级（例如把 MiB 当字节填 64）
//     会让所有长会话 413，而现象是「偶发拒绝」，极难归因；
//   - read_timeout / shutdown_timeout 是时长字符串，显式 "0" 是合法值（不限 / 立即
//     退出），空串才回落默认。两者的区别必须保留——把 "0" 当空处理会让「不限」
//     变成 300s，语义反转且没人会发现。
func (c *Config) normalizeServer() error {
	const (
		minPayload = 8 << 20
		maxPayload = 512 << 20
	)
	if v := c.Server.MaxPayloadBytes; v != 0 {
		if v < minPayload || v > maxPayload {
			return fmt.Errorf("server.max_payload_bytes: %d 超出允许范围 %d–%d（字节）",
				v, minPayload, maxPayload)
		}
	} else {
		c.Server.MaxPayloadBytes = 64 << 20
	}
	var err error
	if c.ReadTimeoutDur, err = parseServerDur("server.read_timeout", c.Server.ReadTimeout, 300*time.Second); err != nil {
		return err
	}
	if c.ShutdownTimeoutDur, err = parseServerDur("server.shutdown_timeout", c.Server.ShutdownTimeout, 30*time.Second); err != nil {
		return err
	}
	// 首帧心跳间隔：空回落 1.5s（等上游首帧期间补 SSE 注释帧，见 headkeepalive.go）；
	// "0" 合法（关闭，回到零字节旧行为）；负值 fail fast。
	if c.HeadKeepaliveDur, err = parseServerDur("server.head_keepalive", c.Server.HeadKeepalive, 1500*time.Millisecond); err != nil {
		return err
	}
	return nil
}

// parseServerDur 解析 server 段的时长键：空串回落 def，显式 "0" 保留为 0。
func parseServerDur(key, raw string, def time.Duration) (time.Duration, error) {
	if strings.TrimSpace(raw) == "" {
		return def, nil
	}
	d, err := time.ParseDuration(raw)
	if err != nil {
		return 0, fmt.Errorf("%s: %w", key, err)
	}
	if d < 0 {
		return 0, fmt.Errorf("%s: 不能为负（%q），不限/立即退出请显式写 \"0\"", key, raw)
	}
	return d, nil
}

// normalizePrompt 校验 prompt.mode 并按 file 加载提示词文本（custom/append 模式）。
// mode 非法（非 custom/append/passthrough）启动报错，避免静默回落到某一分支；
// custom/append 模式下 file 非空但不可读 → 报错（fail fast）；file 空 → 回落到
// prompt.Degraded 中性兜底（issue #498：不再有随二进制分发的人设文本）。
// passthrough 模式不加载文本（透传客户端原始 system；内容抢救的最后一层用 prompt.Degraded）。
func (c *Config) normalizePrompt() error {
	switch m := strings.ToLower(strings.TrimSpace(c.Prompt.Mode)); m {
	case "", "passthrough":
		c.Prompt.Mode = "passthrough" // 缺省 passthrough：默认透传客户端原始 system
	case "custom":
		c.Prompt.Mode = "custom"
	case "append":
		c.Prompt.Mode = "append"
	default:
		return fmt.Errorf("prompt.mode: %q 不是合法值（custom / append / passthrough）", c.Prompt.Mode)
	}
	if c.Prompt.Mode == "custom" || c.Prompt.Mode == "append" {
		text, err := prompt.Load(c.Prompt.Mode, c.Prompt.File)
		if err != nil {
			return err
		}
		if strings.TrimSpace(c.Prompt.File) == "" {
			// 不静默：issue #498 的抱怨之一就是「回落到内置文本却没有任何日志」。
			log.Printf("[WARN] prompt.mode=%s 但 prompt.file 为空，使用中性兜底提示词（不再内置人设）", c.Prompt.Mode)
		}
		c.PromptText = text
	}
	return nil
}
