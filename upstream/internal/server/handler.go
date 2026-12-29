// Package server 暴露 OpenAI 兼容 HTTP 接口，内部驱动 pool 挑号 + upstream 转发。
package server

import (
	"bytes"
	"context"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"net/http"
	"os"
	"strconv"
	"strings"
	"sync"
	"time"

	"workbuddy2api/internal/auth"
	"workbuddy2api/internal/logfmt"
	"workbuddy2api/internal/pool"
	"workbuddy2api/internal/prompt"
	"workbuddy2api/internal/scheduler"
	"workbuddy2api/internal/session"
	"workbuddy2api/internal/upstream"
)

// preferredAccountHeader 面板用它告诉上游「这次请求优先消耗哪个账号的积分」。
//
// 为什么需要这个头：选号在上游，面板只负责鉴权与转发。一把密钥被管理员指定了
// 优先账号后，面板必须能让上游知道——否则「优先」只能靠改全局权重实现，而那会
// 影响所有密钥。
//
// **只是「优先」**：上游会先用 PickByUIDForModel 校验该账号（冷却 / 禁用 /
// 在途占满 / 模型级 6004 限额 / 保底积分），不可用就静默回落到普通轮换。
// 头由面板从**已鉴权的密钥**取值后重新构造，客户端伪造的同名头不会被转发。
const preferredAccountHeader = "X-Preferred-Account"

// preferredAccountFromRequest 读取并校验「优先账号」头。
// 只接受可见 ASCII（0x21–0x7e，长度 ≤128）：这是 HTTP 头的安全子集，
// 也避免把异常字节当成 uid 去查表。非法值按「未指定」处理，不影响请求。
func preferredAccountFromRequest(r *http.Request) string {
	uid := strings.TrimSpace(r.Header.Get(preferredAccountHeader))
	if uid == "" || len(uid) > 128 {
		return ""
	}
	for i := 0; i < len(uid); i++ {
		if uid[i] < 0x21 || uid[i] > 0x7e {
			return ""
		}
	}
	return uid
}

// Config handler 依赖。
type Config struct {
	Pool *pool.Pool
	// LargeRequestBytes 大上下文请求阈值（本地增强）：请求体 ≥ 该字节数时按
	// LargeRequestMode 处理。默认 256 KiB；<=0 关闭该策略。
	LargeRequestBytes int
	// LargeRequestCooldown 大请求的「同号禁用窗口」：窗口内不再把大请求给同一个号。
	LargeRequestCooldown time.Duration
	// LargeRequestMode 大请求选号策略：
	//   sticky（默认）—— 保留会话粘性，首次绑定后整段会话固定走同一账号，
	//     上游 prompt cache 持续命中；只有首次绑定会在窗口内分散。
	//   rotate —— 放弃会话粘性、逐请求轮换（0044 旧行为，缓存命中率低）。
	LargeRequestMode string
	// CreditFloor 保底积分（issue #364）：低于该值的账号只作最后候选；0 = 关闭。
	CreditFloor int64
	// MaxPayloadBytes 入站 chat 请求体上限（server.max_payload_bytes）。0 = 缺省 64 MiB。
	// 只挂 chat 主链路；/v1/models、/status 的 body 都很小，不值得加。
	MaxPayloadBytes int64
	// HiddenModels 返回当前全局隐藏名单（config.json 的 models.hidden）。
	// nil = 不隐藏（零配置行为与引入前逐字一致）。每次调用都读，实现方负责缓存。
	//
	// 用回调而不是 []string：名单会随面板保存变化，构造时快照一份会让「面板上藏掉
	// 了但直连端口仍看得到」成为常态。
	HiddenModels func() []string
	Upstream     *upstream.Client
	APIKey       string // 空 = 不鉴权
	MaxRotate    int    // 单请求最多换号次数，默认 3
	// Session 会话粘性路由器（可选；nil = 关闭粘性，纯 Pick 轮换）。
	Session *session.Router
	// StickyCount 返回当前粘性会话绑定数（供 /status）；nil 时报告 0。
	StickyCount func() int
	// RedisMode 观测字段（"upstash" / "noop"），供 /status 透出。
	RedisMode    string
	SoftCooldown time.Duration // 429/限流文案软冷却基数，默认 600s（连续触发指数退避，封顶 soft_rate_max）
	RefreshSkew  time.Duration // token 提前刷新窗口，默认 10m

	// PromptMode "passthrough"（默认，透传客户端原始 system）/ "custom"（网关替换）。
	PromptMode string
	// PromptText custom 模式下注入的系统提示词文本（来自 config.PromptText）。
	PromptText string

	// GlobalEnabled global realm 路由开关（config global.enabled，缺省 true）。
	// handler 侧第三道闸（与 main 注入 auth 开关、upstream.GlobalEnabled 呼应）：
	// false（显式逃生门）时即便 auth realm=global 也不提供 global: 模型名
	// （modelList 不列 global 名单）。
	GlobalEnabled bool

	// AdminEnabled 运维管理端点开关（config admin.enabled，默认 false）。
	// 关闭时 /admin/* 一律 404（而非 403——不向外暴露"这里存在管理面"）。
	AdminEnabled bool

	// RestrictionHold 11140 风控连坐的全池暂停时长（upstream.restriction_hold_seconds，
	// 缺省 1800s）。命中 11140 一律就地停手；同域窗口内多个不同账号被限制时，该域暂停
	// 派发这么久。0 = 关掉全池暂停，只保留「命中即停手」。见 restrict.go。
	RestrictionHold time.Duration
	// HeadKeepalive 等上游首帧期间的 SSE 注释帧间隔（server.head_keepalive）。
	// 0 = 关闭（回到「首帧否决窗口内零字节」的旧行为）。见 headkeepalive.go。
	HeadKeepalive time.Duration
	// Scheduler 定时任务调度器（可选；nil = 不提供余额刷新端点）。
	// 仅供 POST /v1/balance/refresh：手动触发一次全池余额刷新，
	// 让 /status 的 credits 立刻反映上游真实值（不必等到下一个签到时刻）。
	Scheduler BalanceRefresher
}

// BalanceRefresher 余额刷新能力（由 scheduler.Scheduler 实现）。
// 用接口而非具体类型，避免 server 包反向依赖 scheduler 的实现细节。
type BalanceRefresher interface {
	RefreshBalances() []scheduler.BalanceOutcome
}

// notFoundCooldown 上游 404 的固定短冷却时长。
// 与 SoftCooldown 分流的原因：404 是上游**偶发**路径缺失，不是"本账号在限流"，
// 若共用 soft_rate（600s 起 + 指数升级），一次偶发 404 会把好账号罚 10 分钟并逐次加倍。
// 故固定 60s 防雪崩即可，不随 soft_rate 配置、也不参与软退避指数。
const notFoundCooldown = 60 * time.Second

// wafCooldownBase WAF 403 软冷却基数（任务书 P0-1 建议 60s 起；抖动 ±25% 后落
// [45s,75s]，实际进入 CooldownSoftRate 后再按 softStreak 指数、封顶 soft_rate_max）。
// 与 SoftCooldown 分流的原因：WAF 403 是 IP/指纹维频控（WAF 403 报告 §6），信号比
// 429「账号级限流」轻（账号本身健康、直连 200 实证），但比 404 重（带粘性会连环）；
// 60s 级的快速避让已足够让频控窗口滑过，指数升级由 CooldownSoftRate 既有机制接管。
// 抖动复用 backoff.go jitterDur（单一来源，不重复造轮子）。
const wafCooldownBase = 60 * time.Second

// upstreamRestrictionCooldown 上游「账号异常行为」风控限制的软冷却时长。
// 这类限制可申诉、会自行解除（现场观测同一账号数小时后恢复 200），
// 而凭证本身有效 —— 因此只把它移出轮换，不 Disable、不清凭证。
const upstreamRestrictionCooldown = 45 * time.Minute

// ServiceName 网关身份标识。经 /healthz 响应体 service 字段与 X-Service 头同时透出：
// 宿主（如 workbuddy-switch 托管网关子进程）探测同端口的旧服务/其他服务时，对方即使
// 返回 2xx 也不带本标识，宿主据此可识别"假成功"。
const ServiceName = "workbuddy2api"

// dumpReqMinBytes WB2A_DUMP_REQ 调试落盘的"大请求"固定阈值（4MB）。原判断是
// 「超过 max_body_mb 上限一半」，max_body_mb 移除后改为固定值，语义不变：
// 小探针（{"input":"hi"} 之类）不落盘，避免覆盖真正要看的对话请求。
const dumpReqMinBytes = 4 << 20

// Handler 主路由。
type Handler struct {
	cfg    Config
	mux    *http.ServeMux
	rescue rescueMemory
	// wafIP WAF IP 级拦截状态机（fail-fast，wafip.go）：短窗多号 WAF 403 →
	// 激活期轮转遇 WAF 403 直接终止（不放大请求量）。进程内状态、重启清零。
	wafIP wafIPGate
	// restrict 11140 风控连坐保护按域状态机（restrict.go）。进程内状态、重启清零。
	restrict restrictionGate

	// largeUsed 最近承接过大上下文请求的号（uid → 时刻），见 LargeRequestBytes。
	largeMu   sync.Mutex
	largeUsed map[string]time.Time
}

// largeExclusions 返回「LargeRequestCooldown 窗口内已承接过大请求」的号集合，
// 顺手清掉过期项。窗口内这些号不再参与大请求选号 —— 这就是逐请求轮换。
func (h *Handler) largeExclusions(now time.Time) map[string]bool {
	if h.cfg.LargeRequestBytes <= 0 {
		return nil // 策略关闭：不排除任何号
	}
	h.largeMu.Lock()
	defer h.largeMu.Unlock()
	if len(h.largeUsed) == 0 {
		return nil
	}
	out := make(map[string]bool, len(h.largeUsed))
	for uid, at := range h.largeUsed {
		if now.Sub(at) < h.cfg.LargeRequestCooldown {
			out[uid] = true
			continue
		}
		delete(h.largeUsed, uid)
	}
	return out
}

// noteLargeUse 登记某号刚承接了一次大请求（无论成败，避免紧接着再压给它）。
func (h *Handler) noteLargeUse(uid string, now time.Time) {
	if uid == "" {
		return
	}
	h.largeMu.Lock()
	if h.largeUsed == nil {
		h.largeUsed = make(map[string]time.Time)
	}
	h.largeUsed[uid] = now
	h.largeMu.Unlock()
}

// NewHandler 构建 handler。
func NewHandler(cfg Config) *Handler {
	if cfg.MaxRotate <= 0 {
		cfg.MaxRotate = 3
	}
	if cfg.SoftCooldown <= 0 {
		cfg.SoftCooldown = 600 * time.Second // 软限流基数（连续触发按指数退避放大）
	}
	if cfg.Pool != nil {
		cfg.Pool.SetCreditFloor(cfg.CreditFloor)
	}
	if cfg.LargeRequestBytes == 0 {
		cfg.LargeRequestBytes = 256 << 10 // 256 KiB ≈ 6–8 万 token
	}
	if cfg.LargeRequestCooldown <= 0 {
		cfg.LargeRequestCooldown = 90 * time.Second
	}
	if cfg.LargeRequestMode == "" {
		cfg.LargeRequestMode = "sticky" // 缓存优先：大请求也保持会话粘性
	}
	if cfg.RefreshSkew <= 0 {
		cfg.RefreshSkew = 10 * time.Minute
	}
	if cfg.PromptMode == "" {
		cfg.PromptMode = "passthrough" // 缺省 passthrough：透传客户端原始 system
	}
	h := &Handler{cfg: cfg, mux: http.NewServeMux(), largeUsed: make(map[string]time.Time)}
	h.mux.HandleFunc("POST /v1/chat/completions", h.withAuth(h.chatCompletions))
	// agenttool web search 透传（0057）：与 chat 同鉴权面；账号池轮转 +
	// 15001 搜索配额软冷却（见 tool_search.go）。
	h.mux.HandleFunc("POST /v1/tools/search", h.withAuth(h.toolSearch))
	h.mux.HandleFunc("GET /v1/models", h.withAuth(h.models))
	h.mux.HandleFunc("GET /codex/models", h.withAuth(h.codexModels))
	h.mux.HandleFunc("GET /status", h.withAuth(h.status))
	h.mux.HandleFunc("GET /v1/stats", h.withAuth(h.stats))
	h.mux.HandleFunc("POST /v1/stats/reset", h.withAuth(h.statsReset))
	// 手动触发全池余额刷新（不签到）：让 /status 的 credits 立刻对齐上游。
	if h.cfg.Scheduler != nil {
		h.mux.HandleFunc("POST /v1/balance/refresh", h.withAuth(h.balanceRefresh))
	}
	// 运维管理端点（默认关闭，config admin.enabled 开启后生效）。
	// 路径用 {uid} 通配而非查询参数：uid 是账号身份，放进路径便于审计与直观。
	// 条件注册而非 handler 内 404（设计 supplement §2.3）：未注册的路由对未鉴权
	// 探测回 mux 默认纯文本 404、对 GET 探测无 405+Allow 头，与真 404 完全不可
	// 区分——路由一旦注册，"带 key 得 401 / GET 得 405 / JSON 信封 404" 三者都会
	// 暴露管理面存在。
	if cfg.AdminEnabled {
		h.mux.HandleFunc("POST /admin/accounts/{uid}/disable", h.withAuth(h.adminAccountDisable))
		h.mux.HandleFunc("POST /admin/accounts/{uid}/enable", h.withAuth(h.adminAccountEnable))
		h.mux.HandleFunc("POST /admin/accounts/{uid}/revive", h.withAuth(h.adminAccountRevive))
		h.mux.HandleFunc("POST /admin/accounts/{uid}/refresh-risk", h.withAuth(h.adminRefreshRisk))
		h.mux.HandleFunc("POST /admin/accounts/{uid}/refresh-risk/clear", h.withAuth(h.adminClearRefreshRisk))
		h.mux.HandleFunc("POST /admin/accounts/{uid}/refresh-risk/success", h.withAuth(h.adminRefreshRiskSuccess))
		h.mux.HandleFunc("POST /admin/accounts/{uid}/models/{model}/available", h.withAuth(h.adminModelAvailable))
	}
	h.mux.HandleFunc("GET /healthz", h.healthz)
	return h
}

func (h *Handler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	h.mux.ServeHTTP(w, r)
}

func (h *Handler) withAuth(next http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if h.cfg.APIKey != "" {
			authz := r.Header.Get("Authorization")
			// 常量时间比较（发现 7）：!= 短路时序随前缀长度变化，公网暴露下
			// 理论上可逐字节探测 key 前缀；ConstantTimeCompare 消除该信号。
			provided := strings.TrimPrefix(authz, "Bearer ")
			if !strings.HasPrefix(authz, "Bearer ") ||
				subtle.ConstantTimeCompare([]byte(provided), []byte(h.cfg.APIKey)) != 1 {
				writeOpenAIError(w, http.StatusUnauthorized, "invalid_api_key", "missing or invalid API key")
				return
			}
		}
		next(w, r)
	}
}

func (h *Handler) healthz(w http.ResponseWriter, r *http.Request) {
	total, healthy, _, _, _ := h.cfg.Pool.CountsDetailed()
	// 用 ServableNow 判定：healthy>0 但全占满在途时 chat 会 503，探活必须同口径，
	// 否则负载均衡器会把流量持续打进无法受理的实例。
	status := http.StatusOK
	if !h.cfg.Pool.ServableNow() {
		status = http.StatusServiceUnavailable
	}
	// realm_servable 域可服务维度：不改判活语义（存在性探活保持不变），
	// 只新增 CN/global 各自可达性供双域部署运维观察（任一域不可用单独告警）。
	realmServable := map[string]bool{
		"cn":     h.cfg.Pool.ServableForRealm("cn"),
		"global": h.cfg.Pool.ServableForRealm("global"),
	}
	// 恒无鉴权（负载均衡/编排探活只需 2xx/503 语义），身份靠 service 字段 + X-Service 头双保险。
	w.Header().Set("X-Service", ServiceName)
	writeJSON(w, status, map[string]any{
		"healthy":        healthy,
		"total":          total,
		"service":        ServiceName,
		"realm_servable": realmServable,
	})
}

func (h *Handler) status(w http.ResponseWriter, r *http.Request) {
	total, healthy, cooling, disabled, inFlightFull := h.cfg.Pool.CountsDetailed()
	sticky := 0
	if h.cfg.StickyCount != nil {
		sticky = h.cfg.StickyCount()
	}
	redisMode := h.cfg.RedisMode
	if redisMode == "" {
		redisMode = "noop"
	}
	// cost_explore 探索台账（issue #136 §5 可观测性）：累计探索事件数 + 各
	// (域, 模型) 的最近探索时刻（键 "realm|model"）。与 accounts[].model_costs
	// 行对照即可读出「探索→毕业」全链路（单一事实来源，不做双表示）。零回归只增键。
	exploreEvents, exploreLast := h.cfg.Pool.CostExploreStatus()
	// realm_totals 按域分组的计数汇总（双 realm 并存时运维一眼看到各域可用性）：
	// 只新增字段，既有 total/healthy/cooling/disabled/in_flight_full 汇总键不变（零回归）。
	writeJSON(w, http.StatusOK, map[string]any{
		"accounts":       h.cfg.Pool.List(),
		"total":          total,
		"healthy":        healthy,
		"cooling":        cooling,
		"disabled":       disabled,
		"in_flight_full": inFlightFull,
		"realm_totals": map[string]map[string]int{
			"cn":     countsMapFrom(h.cfg.Pool.CountsDetailedForRealm("cn")),
			"global": countsMapFrom(h.cfg.Pool.CountsDetailedForRealm("global")),
		},
		"sticky_sessions": sticky,
		"redis_mode":      redisMode,
		// cost_explore 事件与 per-model 时间戳（时间值由 encoding/json 写 RFC3339）。
		"cost_explore": map[string]any{
			"events_total": exploreEvents,
			"per_model":    exploreLast,
		},
	})
}

// countsMapFrom 把 CountsDetailed 五元组编码为 /status realm_totals 的字段对象。
func countsMapFrom(total, healthy, cooling, disabled, inFlightFull int) map[string]int {
	return map[string]int{
		"total":          total,
		"healthy":        healthy,
		"cooling":        cooling,
		"disabled":       disabled,
		"in_flight_full": inFlightFull,
	}
}

// dynamicModelsCache 动态模型缓存。
var dynamicModelsCache struct {
	sync.RWMutex
	ids      []upstream.ModelInfo
	fetched  time.Time // 最近一次成功拉取时间
	lastFail time.Time // 最近一次拉取失败时间（负缓存）
}

const (
	dynamicModelsTTL        = time.Hour
	modelsFetchFailCooldown = 5 * time.Minute
)

// models 返回模型列表：纯动态（缓存 1h），失败/无号返回空列表（无静态兜底）。
func (h *Handler) models(w http.ResponseWriter, r *http.Request) {
	writeJSON(w, http.StatusOK, map[string]any{
		"object": "list",
		"data":   filterHidden(h.modelList(), h.hiddenModels()),
	})
}

// hiddenModels 当前隐藏名单；未接线时返回 nil（不隐藏）。
func (h *Handler) hiddenModels() []string {
	if h.cfg.HiddenModels == nil {
		return nil
	}
	return h.cfg.HiddenModels()
}

// globalModels 国际版（global realm）模型名名单（PLAN §7.2 附录 21 名）——已删。
// 纯动态化后 handler 不再持有任何静态名单：无 global 账号 / 探测失败 → 空列表。

// fmtCreditsPrefix 从上游 credits 原文提取倍率并格式化为 "[x0.05 credit]"。
// 上游格式不统一："x0.05 credits" / "x0.29" / "x0.00 credits" 等，
// 统一提取 x数字 部分，去 "credits" 后缀。
func fmtCreditsPrefix(raw string) string {
	s := strings.TrimSpace(raw)
	// 去掉 "credits" 后缀
	s = strings.TrimSuffix(s, "credits")
	s = strings.TrimSpace(s)
	if s == "" {
		return ""
	}
	return "[" + s + " credit]"
}

// addListingCompat 补上第三方模型目录客户端要读的能力字段（issue #156：Magpie）。
//
// 它们不看我们自己的 supports_images / reasoning_supported_efforts，只看
// `modalities.input` 里有没有 "image"、以及 `supported_reasoning_levels` 里每项的
// `effort`。我们的字段是既有约定（面板与别的客户端在用），所以这里**只增不改**：
// 两边同时输出，谁都能读。模型 ID 上的 cn:/global: 前缀保持不变 —— 它区分版本，
// 不能为了目录兜底而抹掉。
func addListingCompat(entry map[string]any) map[string]any {
	if entry["supports_images"] == true {
		entry["modalities"] = map[string]any{"input": []string{"text", "image"}}
	}
	var efforts []string
	switch raw := entry["reasoning_supported_efforts"].(type) {
	case []string:
		efforts = raw
	case []any:
		for _, v := range raw {
			if s, ok := v.(string); ok {
				efforts = append(efforts, s)
			}
		}
	}
	if len(efforts) > 0 {
		levels := make([]map[string]any, 0, len(efforts))
		for _, e := range efforts {
			levels = append(levels, map[string]any{"effort": e})
		}
		entry["supported_reasoning_levels"] = levels
	}
	return entry
}

// applyModelInfoFields 把上游模型对象全字段（ModelInfo）按「空值省略」写出规则
// 合入 /v1/models 条目：name/description/credits/tags/vendor/能力旗标/
// max_allowed_size/reasoning_effort/reasoning_summary。CN 动态分支与 global
// 探测命中分支共用（两域模型对象同构），保证输出字段集一致。
// 不覆盖 id/object/created/owned_by 及调用方先前写好的基础字段；上游未下发的
// 字段（零值）整体省略——不编造。
func applyModelInfoFields(entry map[string]any, mi upstream.ModelInfo) map[string]any {
	if mi.Name != "" {
		entry["name"] = mi.Name
	}
	if mi.Description != "" {
		// 积分倍率前缀：从 "x0.05 credits" / "x0.29" 等格式提取纯数字，
		// 统一为 "[x0.05 credit]" 前缀拼入 description，方便下游面板直接展示。
		if mi.Credits != "" {
			entry["description"] = fmtCreditsPrefix(mi.Credits) + " " + mi.Description
		} else {
			entry["description"] = mi.Description // descriptionZh 中文描述
		}
	}
	if mi.Credits != "" {
		entry["credits"] = mi.Credits // 积分倍率原文（如 "x0.05"），仅展示
	}
	if len(mi.Tags) > 0 {
		entry["tags"] = mi.Tags
	}
	if mi.Vendor != "" {
		entry["vendor"] = mi.Vendor
	}
	if mi.IsDefault {
		entry["is_default"] = true
	}
	// 限时优惠（上游 modelPromotions）：credits 是**牌价**，promo_* 是当前生效折扣。
	// 这两个字段原先只在面板的 /panel/api/models 里透出，OpenAI 兼容端点看不到——
	// 而第三方启动器/客户端恰恰只读 /v1/models 来判断「这个模型现在是不是免费」
	// （issue #203）。口径与面板一致：PromoFactor 为 nil 表示上游没给可计算的折扣
	// （例如「错峰使用」只有标签没有系数），此时不写 promo_factor，但仍写标签。
	// 判据用非 nil 而不是 != 0：0 恰恰是「限时免费」这个最该被看到的取值。
	if mi.PromoFactor != nil {
		entry["promo_factor"] = *mi.PromoFactor
		entry["promo_credits"] = mi.PromoCredits
	}
	if mi.PromoLabel != "" {
		entry["promo_label"] = mi.PromoLabel
	}
	if mi.SupportsImages {
		entry["supports_images"] = true // 多模态能力透出
	}
	if mi.SupportsReasoning {
		entry["supports_reasoning"] = true
	}
	if mi.SupportsToolCall {
		entry["supports_tool_call"] = true
	}
	if mi.OnlyReasoning {
		entry["only_reasoning"] = true
	}
	if mi.MaxAllowedSize > 0 {
		entry["max_allowed_size"] = mi.MaxAllowedSize
	}
	if mi.ReasoningEffort != "" {
		entry["reasoning_effort"] = mi.ReasoningEffort
	}
	if mi.ReasoningSummary != "" {
		entry["reasoning_summary"] = mi.ReasoningSummary
	}
	return entry
}

// modelList 动态获取模型列表并包装成 OpenAI 格式（含 context_length）。
// CN 模型输出统一加 "cn:" 前缀（gateway 路由协议，与 resolveModel 对称）。
// 纯动态：动态拉取失败/无号 → 该域空列表，无静态兜底；
// global.enabled=false（显式逃生门）时只列 CN（global 名单不出现）。
func (h *Handler) modelList() []map[string]any {
	out := make([]map[string]any, 0)
	for _, mi := range h.fetchDynamicModels() {
		entry := map[string]any{
			"id":       "cn:" + mi.ID,
			"object":   "model",
			"created":  1753600000,
			"owned_by": "workbuddy",
		}
		// context_length / max_output_tokens 四级查找（upstream.context_catalog +
		// model_catalog）：上游动态值（maxInputTokens/maxOutputTokens）权威 → 静态
		// 种子表 → model.json 本地缓存 → models.dev 按需拉取（异步不阻塞本次响应，
		// 拉到后写 model.json 供下次命中）→ 1M 兜底 / max_output_tokens 省略。
		// 上游零值不再透出假 131072（误导 Codex/ZCode 等按 context_length 提前
		// 截断、白白丢上下文）。
		entry["context_length"] = upstream.ContextWindowListingV4(mi.ID, mi.ContextWindow, h.cfg.Upstream.HTTP)
		if mo, ok := upstream.MaxOutputTokensListingV4(mi.ID, mi.MaxTokens, h.cfg.Upstream.HTTP); ok {
			entry["max_output_tokens"] = mo
		}
		// 上游模型对象全字段透出（name/描述/标签/倍率/能力旗标等，空值省略）。
		entry = applyModelInfoFields(entry, mi)
		// P0：effort 能力透出——远端 supportedEfforts 权威，缺失落到 CN 静态兜底表
		// （issue #84 客户端可发现档位，不再盲传）。无档位→省略字段（非空数组）。
		if efforts, def := upstream.EffortListing("cn", mi.ID, mi.Efforts, mi.DefaultEffort); efforts != nil {
			entry["reasoning_supported_efforts"] = efforts
			if def != "" {
				entry["reasoning_default_effort"] = def
			}
		}
		addListingCompat(entry)
		out = append(out, entry)
	}
	// global 模型名单：仅 GlobalEnabled=true 时列出（逃生门）。
	// 名单 = 探测结果（fetchGlobalModels 纯动态，失败/无号 → 空）；无 global 账号时
	// 空名单且零上游调用。
	if h.cfg.GlobalEnabled {
		// global 域 effort 能力三级查找：探测下发桶（权威）→ 静态兜底表 → 省略。
		// 先 fetchGlobalModels（内部探测并落 effort 桶），再按 id 取快照。
		globalIDs, globalAccount := h.fetchGlobalModels()
		// 探测对象形态的全字段条目（与 fetchGlobalModels 共享同一次探测缓存）：
		// 命中 id 才透出富字段；窄表/失败 → nil，按裸 ID 条目输出（不编造字段）。
		// globalAccount 为 nil（无 global 号）时返回 nil，跳过富字段映射。
		globalInfos := map[string]upstream.ModelInfo{}
		for _, mi := range h.cfg.Upstream.FetchGlobalModelInfos(globalAccount) {
			globalInfos[mi.ID] = mi
		}
		globalEfforts, globalDefaults := h.cfg.Upstream.GlobalEffortSnapshot()
		for _, id := range globalIDs {
			entry := map[string]any{
				"id":       "global:" + id,
				"object":   "model",
				"created":  1753600000,
				"owned_by": "workbuddy",
			}
			// context_length / max_output_tokens 四级查找（upstream.model_catalog，
			// 与 CN 动态分支同口径）：探测富条目真实值权威 → 静态种子表 →
			// model.json 缓存 → models.dev 按需拉取（异步）→ 1M 兜底/省略。
			// 裸 ID 条目（窄表探测）也经种子表补齐，不再裸 131072。
			var remoteCtx, remoteOut int64
			if mi, ok := globalInfos[id]; ok {
				entry = applyModelInfoFields(entry, mi)
				remoteCtx, remoteOut = mi.ContextWindow, mi.MaxTokens
			}
			entry["context_length"] = upstream.ContextWindowListingV4(id, remoteCtx, h.cfg.Upstream.HTTP)
			if mo, ok := upstream.MaxOutputTokensListingV4(id, remoteOut, h.cfg.Upstream.HTTP); ok {
				entry["max_output_tokens"] = mo
			}
			if efforts, def := upstream.EffortListing("global", id, globalEfforts[id], globalDefaults[id]); efforts != nil {
				entry["reasoning_supported_efforts"] = efforts
				if def != "" {
					entry["reasoning_default_effort"] = def
				}
			}
			addListingCompat(entry)
			out = append(out, entry)
		}
	}
	disambiguatePromoNames(out)
	return out
}

// disambiguatePromoNames 给「同域内与兄弟模型重名」的优惠条目补上标签。
// 上游 hy4-flash-free 与 hy4-flash 都叫「Hy4 flash」，而一个 0 分、一个 x0.03——
// 只认 name 的客户端里这两行长一样，选了免费那行的可能实际发出付费 id（issue #286）。
// 名字唯一的条目不碰（多数优惠模型如 glm-5.2 夜间折扣没有同名兄弟）；跨域同名也不碰，
// id 前缀本来就不同。
func disambiguatePromoNames(list []map[string]any) {
	key := func(e map[string]any) string {
		id, _ := e["id"].(string)
		realm, name := id, ""
		if i := strings.IndexByte(id, ':'); i >= 0 {
			realm = id[:i]
		}
		name, _ = e["name"].(string)
		return realm + "|" + name
	}
	count := map[string]int{}
	for _, e := range list {
		count[key(e)]++
	}
	for _, e := range list {
		name, _ := e["name"].(string)
		label, _ := e["promo_label"].(string)
		if name == "" || label == "" || count[key(e)] < 2 {
			continue
		}
		e["name"] = name + "（" + label + "）"
		count[key(e)]-- // 同名同标签的兄弟只改一条，够区分即可
	}
}

// fetchGlobalModels 返回 global 模型名单（纯动态探测结果）及被探测账号。
// 与 fetchDynamicModels（CN 侧）同语义不同归位：缓存/失败回落/多号顺延封在
// upstream.FetchGlobalModelsAny（内部 1h + 5min 负缓存，首号失败顺延下一个号，
// 最多 upstream.CatalogProbeAccounts 个）。本方法只负责"何时探测"：
//   - 池中无 global 账号 → 空名单 + nil 账号（不发起上游调用）；
//   - 有 global 账号 → RealmAuths（global 域谓词）交 upstream 探测。
//
// 返回的 acct 供调用方在同一账号上取富 ModelInfo（FetchGlobalModelInfos 与
// FetchGlobalModels 共享缓存，不会触发第二次上游探测）。
// GlobalEnabled=false 时 modelList 已不进入本分支（逃生门在调用方 gate）。
func (h *Handler) fetchGlobalModels() ([]string, *auth.Auth) {
	accts := h.cfg.Pool.RealmAuths("global", upstream.CatalogProbeAccounts)
	if len(accts) == 0 {
		return nil, nil
	}
	names, used := h.cfg.Upstream.FetchGlobalModelsAny(accts)
	return names, used
}

// rewriteModel 把 outbound chat body 的 model 字段替换为 bare（保留其余字段原样）。
// 仅当 bare != 原 model 时由 chatCompletions 调用；body 不可解析时原样返回（不二次错误化）。
func rewriteModel(body []byte, bare string) []byte {
	if len(body) == 0 || bare == "" {
		return body
	}
	var obj map[string]any
	if err := json.Unmarshal(body, &obj); err != nil {
		return body
	}
	if cur, ok := obj["model"].(string); !ok || cur == bare {
		return body
	}
	obj["model"] = bare
	out, err := json.Marshal(obj)
	if err != nil {
		return body
	}
	return out
}

// fetchDynamicModels 从池中任一健康 CN 账号拉模型列表（含 contextWindow/maxTokens），缓存 1h。
// 拉取失败记录时间戳进入 5min 负缓存，冷却期内先沿用上次成功快照（纯动态，无静态表兜底），
// 避免反复打上游。
// 只从 CN realm 账号拉取：全局账号的模型列表未必与 CN 一致，动态模型表只服务 CN 前缀
// （global 走独立探测）。首号探测失败顺延下一个号（最多 upstream.CatalogProbeAccounts 个），
// 全失败才进负缓存。
func (h *Handler) fetchDynamicModels() []upstream.ModelInfo {
	dynamicModelsCache.RLock()
	if len(dynamicModelsCache.ids) > 0 && time.Since(dynamicModelsCache.fetched) < dynamicModelsTTL {
		out := dynamicModelsCache.ids
		dynamicModelsCache.RUnlock()
		return out
	}
	// 失败负缓存：冷却期内不再请求上游。
	if !dynamicModelsCache.lastFail.IsZero() && time.Since(dynamicModelsCache.lastFail) < modelsFetchFailCooldown {
		stale := dynamicModelsCache.ids
		dynamicModelsCache.RUnlock()
		return stale
	}
	dynamicModelsCache.RUnlock()

	accts := h.cfg.Pool.RealmAuths("cn", upstream.CatalogProbeAccounts)
	if len(accts) == 0 {
		return nil
	}
	infos, _, err := h.cfg.Upstream.FetchModelsFirstOK(accts)
	if err != nil || len(infos) == 0 {
		// 拉取失败只进负缓存（5min lastFail），不 NoteError（P1-6/发现 6）：
		// NoteError 喂的是 chat 熔断器，models 端点偶发 5xx 跨界惩罚 chat 通道
		// 健康的账号；models 拉取失败 ≠ 账号 chat 不可用。
		if err == nil {
			err = fmt.Errorf("models api returned empty list")
		}
		log.Printf("WARN: [server] /v1/models: CN 模型目录拉取失败（%s 内不再重试，先沿用上次成功快照）: %v",
			modelsFetchFailCooldown, err)
		dynamicModelsCache.Lock()
		dynamicModelsCache.lastFail = time.Now()
		stale := dynamicModelsCache.ids
		dynamicModelsCache.Unlock()
		// 失败回退：TTL 已过也先沿用上次成功快照——直接返回空会让 /v1/models 的
		// cn: 段整段消失（客户端缓存随之清空），等下一次拉取成功才回来。
		return stale
	}
	dynamicModelsCache.Lock()
	dynamicModelsCache.ids = infos
	dynamicModelsCache.fetched = time.Now()
	dynamicModelsCache.lastFail = time.Time{} // 成功则清空负缓存
	dynamicModelsCache.Unlock()
	return infos
}

func (h *Handler) chatCompletions(w http.ResponseWriter, r *http.Request) {
	// 入站请求体护栏（server.max_payload_bytes，缺省 64 MiB）：io.ReadAll 无界，
	// 一次几百 MB 的 body 就能把进程读成 OOM。上限刻意远高于真实会话（长会话多图
	// base64 实测在几 MB 量级），只当护栏不当内容策略；真正的请求体策略在上游。
	// 超限时 readBody 先排空有限字节再回 413——直接 return 会让 net/http 关连接，
	// 客户端只看得到 connection reset，看不到 413。
	// 读体超过 3s 会打一条 WARN（方法/路径/字节数/耗时/Content-Length），不含 body。
	// 读错误就地 400，不把半截 JSON 喂上游 unmarshal 报 unexpected EOF 冤枉罚号。
	body, berr := h.readBody(w, r)
	if berr != nil {
		h.writeBodyError(w, berr)
		return
	}
	// 入站必须是 JSON。上游对畸形体只回「invalid character 'P' looking for beginning of
	// value」+ code 11101——从这句话看不出是谁把 body 发坏的，而网关此前会原样转发
	// （2026-11-27 真机实测：body 以 "POST " 开头也照转）。这里提前拦住，并把开头片段
	// 回给客户端：报的人一眼就能看到自己的客户端到底发了什么，不用等服务端抓包。
	if trimmed := bytes.TrimSpace(bytes.TrimPrefix(body, []byte("\xef\xbb\xbf"))); !json.Valid(trimmed) {
		writeOpenAIError(w, http.StatusBadRequest, "invalid_request",
			fmt.Sprintf("request body is not valid JSON; it starts with %q", logfmt.Truncate(string(trimmed), 48)))
		return
	}
	// 调试开关：设置 WB2A_DUMP_REQ 即把上游侧收到的原始请求体落盘，供离线二分定位指纹命中行。
	// 仅在排查上游指纹拦截时开启；不设置时零开销、不落盘。
	// 只落"大请求"（≥4MB 固定阈值，原 max_body_mb/2 语义的接替）：小探针
	// （{"input":"hi"} 之类）会覆盖掉真正要看的对话请求。
	if os.Getenv("WB2A_DUMP_REQ") != "" && len(body) >= dumpReqMinBytes {
		if err := os.WriteFile("/app/data/last_request.json", body, 0o600); err != nil {
			log.Printf("ERR: [server] dump req: %v", err)
		}
	}
	var peek struct {
		Stream bool   `json:"stream"`
		Model  string `json:"model"`
	}
	_ = json.Unmarshal(body, &peek)
	if strings.TrimSpace(peek.Model) == "" {
		// OpenAI 兼容客户端在只配了一个模型时经常省略 model。空串直发上游会被
		// 判成 model_unavailable（400），把一个无害的省略变成请求失败。回落上游
		// 的 "auto" 路由；显式点名模型的请求不受影响。
		peek.Model = "auto"
		var obj map[string]any
		if json.Unmarshal(body, &obj) == nil {
			obj["model"] = "auto"
			if nb, merr := json.Marshal(obj); merr == nil {
				body = nb
			}
		}
	}

	// realm 前缀解析（D6）：model 名可能带 "[realm:]" 前缀。剥出 realm + bareModel，
	// bareModel 用于选号/粘性/账本/出站 body 重写（前缀是网关侧路由协议，上游只认裸名）。
	// 裸名 → ("cn", 原串)，CN 现状零回归。
	realm, bareModel := resolveModel(peek.Model)

	// 全局隐藏名单第二道闸：点名调用直接拒绝。
	//
	// 只过滤 /v1/models 等于没藏——客户端存下 id 后照样能调。返回 404 而不是 403：
	// 对调用方来说它与「模型不存在」没有区别，不额外暴露这是一条策略。
	// 必须在选号之前拦：一旦进入轮转就会真的打到上游，藏了也没意义。
	if modelHidden(peek.Model, h.hiddenModels()) {
		writeJSON(w, http.StatusNotFound, map[string]any{
			"error": map[string]any{
				"message": "模型不存在: " + peek.Model,
				"type":    "invalid_request_error",
				"code":    "model_not_found",
			},
		})
		return
	}

	// 请求级统计：出口即打一行表格日志（任何路径都会走到）。
	st := newChatStat(time.Now(), body, peek.Stream)
	defer st.done()

	// 等上游首帧期间向客户端补 SSE 注释帧（见 headkeepalive.go）：大上下文 TTFB
	// 可达 3~6 秒，而 StreamHint 首帧否决窗口内一个字节都不写，客户端会把它当
	// 「连接僵死」自行放弃。包装只记录「响应头是否已提交」，心跳本身在 StreamHint
	// 里按节拍写（同一协程，绝不插进帧中间）；写过注释后后续错误由 writeOpenAIError*
	// 的「已提交」分支降级成协议内 error 帧。
	if h.cfg.HeadKeepalive > 0 && peek.Stream {
		w = &sseCommitWriter{ResponseWriter: w}
	}

	// 11140 风控连坐暂停（restrict.go）：本域同一窗口里已经有多个账号被上游判「异常行为」，
	// 说明这轮扫荡是冲设备/出口来的。此时再拿账号去试只会扩大损失，直接快速失败。
	if d := h.restrict.remaining(realm); d > 0 {
		secs := int(d.Seconds() + 0.999)
		w.Header().Set("Retry-After", strconv.Itoa(secs))
		writeOpenAIErrorHint(w, http.StatusServiceUnavailable, "account_restricted_hold",
			fmt.Sprintf("upstream restricted several accounts recently (403 / code 11140); dispatch paused for %ds to avoid further bans — do not rotate accounts or retry in a loop", secs),
			"wait for the restriction hold to expire or appeal to WorkBuddy; rotating accounts during a restriction wave gets more of them banned")
		st.status = http.StatusServiceUnavailable
		return
	}

	tried := map[string]bool{}
	var lastErr error
	// paramInvalidRetried 本次请求是否已为 11133（模型供应商拒绝参数）同号重试过一次。
	// 11133 的既定口径是请求级 fail-fast（同 body 换号也拒），但线上实测它也会偶发：
	// 2026-12-18 同一段 236K 前缀 19s 后下一轮完全相同报文就成功了，且上游拒前已烧
	// 数秒（不像参数校验的秒拒）。故给一次同号重试（保住账号级前缀缓存，不换号不罚号、
	// 不占 MaxRotate 槽位），仍 11133 才按原样 400 透传。
	paramInvalidRetried := false
	// afterToolsApplied 本次请求是否已做过 11153 修复（工具结果与尾部 user 之间
	// 插空 assistant，见 upstream/aftertools.go）。只做一次：形态修过仍被拒就是
	// 同一形态的确定性拒绝，重复插只会改坏历史。
	afterToolsApplied := false
	// pinnedRetryUID 非空 = 下一轮要钉死用这个账号重试（11133 偶发 / 11153 修复）。
	// 同号才能保住账号级前缀缓存，换号就是几十万 token 的全量 miss。
	pinnedRetryUID := ""
	// 多号同时限流时，整池恢复时刻是**最早**那个重置墙钟（issue #403）。记录
	// 最早的一条 6004 原文，末端若整体仍以限流收场就用它，而不是最后轮到的号
	// 的（会更晚，让客户端白等一整个周期）。
	var earliestRateBody string
	var earliestRateAt time.Time

	// 会话粘性：从请求体提取会话键并解析绑定号（找不到/无效则 stickyUID 为空，走普通轮换）。
	// 按模型解析：同一个会话可能换模型，绑定号若在当前模型上被 6004 限额（对其他模型
	// 仍可用），必须重分配——否则会被钉在这个号上反复失败。
	// 提取与下方会话头族的聚合键共用同一结果，故**不受粘性开关影响**：粘性未启用
	// （Session==nil）时聚合键仍应是会话级，而不是退化成轮级。
	sessKey := session.ExtractKey(body)
	// stickyKey 是**粘性专用**键，与 sessKey（会话头族聚合用）分开：
	// sessKey 为空时（OpenAI 兼容客户端——dsh / Codex 等既无 conversationId 也无
	// metadata）用内容派生键（system + 首条 user，user_id 作盐）——只发 user_id 的
	// 客户端同样获得对话级粘性，上游前缀缓存不再每轮全量 miss（M-P1-5）。
	// 不能直接改 sessKey：那会连带改变上游头族轮级复合键（sessKey 入键）的聚合
	// 语义，属于另一条链路的契约。
	stickyKey := sessKey
	if stickyKey == "" {
		stickyKey = session.DeriveCacheKey(body)
	}
	// 大上下文请求（本地增强）：在解析粘性之前先判定，sticky 模式据此只复用
	// 已有绑定、不新建绑定（首绑交给下面的 largeExclusions 分散）。
	// 用**入站 body** 长度：prompt 改写可能再加一点文本，但阈值本来就是
	// 「客户端这次发了多大的上下文」，按改写后算会让同一请求因配置变化跨线。
	largeCtx := h.cfg.LargeRequestBytes > 0 && len(body) >= h.cfg.LargeRequestBytes
	// rotate 是 0044 旧行为：放弃粘性、逐请求换号。sticky 是默认的缓存优先模式。
	largeRotate := largeCtx && h.cfg.LargeRequestMode == "rotate"
	// 面板按密钥指定的「优先账号」（可选）：表达「先花这个号的积分」。
	// 与粘性分开保存——它**不写会话绑定**，只在每次选号时优先尝试；账号不可用时
	// 由下面的普通轮换接手，所以一个坏号不会让整把密钥失败。
	preferredUID := preferredAccountFromRequest(r)
	stickyUID := ""
	if h.cfg.Session != nil && stickyKey != "" {
		// 传给 ResolveForModel 的是**完整**模型名（peek.Model，含 realm 前缀）。
		// 粘性命中校验走 injected AvailableForModel 闭包 → 闭包内部 resolveModel 剥前缀
		// 得 realm+bare，再按 realm 过滤可用集合。若传已剥前缀的 bareModel，闭包对裸名
		// 恒剥出 realm=cn，跨 realm 粘性会话会被错误钉回 CN 集合；完整前缀才能让
		// 闭包正确过滤到 global 集合（见 cmd/server/wiring.go realmAwareAvailableForModel）。
		// 模型名也参与成本账本与选号过滤，不能用 "-" 占位污染模型键。
		//
		// 大请求 + sticky 模式：只查已有绑定，不在会话路由里新建。没有绑定就交给
		// 下面的 largeExclusions 做首绑分散，成功后再 Bind；这样「同会话固定同号」
		// 和「新会话分散」两条语义不会互相覆盖，也不会先哈希绑一个再解绑重选。
		var uid string
		var ok bool
		if largeCtx && !largeRotate {
			uid, ok = h.cfg.Session.ResolveExistingForModel(stickyKey, peek.Model)
		} else {
			uid, ok = h.cfg.Session.ResolveForModel(stickyKey, peek.Model)
		}
		if ok {
			stickyUID = uid
		}
	}

	// 轮级聚合键：按 body 里最后一条 user 消息派生（同轮内所有上游调用同键，
	// 换 user 消息换键）。#170 起带会话键的客户端也统一走轮级（与官方桌面 CLI 的
	// X-Conversation-Request-ID 轮级语义对齐），故不再限 sessKey=="" 才计算；
	// sessKey 由调用侧以复合键方式入键（防不同会话同轮文本互撞）。
	// 必须在下方 prompt.Rewrite / rewriteModel 之前取——改写会动 messages 内容。
	turnKey := session.TurnKey(body)

	// gateway_hint 判定所需的请求形态（image_url part）：在改写前取（与 turnKey
	// 同理）。11133「模型不支持图片」指向的前提。
	reqHasImage := hasImagePart(body)

	// 在途租约：成功选中即占名额；函数出口（含成功 return 与 panic）统一释放。
	var heldUID string
	defer func() {
		if heldUID != "" {
			h.cfg.Pool.Release(heldUID)
		}
	}()
	releaseHeld := func() {
		if heldUID != "" {
			h.cfg.Pool.Release(heldUID)
			heldUID = ""
		}
	}
	// unbindSticky 解绑当前会话粘性号（stickyUID 非空时）。供「粘性号不可用/被抢」与 fail 共用。
	// 幂等：stickyUID 已空则空操作；不会误解绑其他轮的绑定。仅当 Session != nil 时 stickyUID 才会非空。
	unbindSticky := func() {
		if stickyUID != "" {
			h.cfg.Session.Unbind(stickyKey)
			stickyUID = ""
		}
	}
	// fail 在轮转失败分支统一：释放租约 + 若失败号正是粘性号则解绑（下次请求重新分配）。
	fail := func(uid string) {
		releaseHeld()
		if stickyUID != "" && uid == stickyUID {
			unbindSticky()
		}
	}
	// failKeepBinding 供**请求级错误**（内容拦截 / prompt 超长 / 图片无效 / 工具不匹配 /
	// 空消息 / 参数错）使用：只释放租约，**不解绑会话**。
	//
	// 这些错误与账号无关（同一个 body 换任何号都会撞），账号仍然健康、它的前缀缓存也
	// 还热着；一旦解绑，下一轮就会被分配到另一个号上，十万~几十万 token 的前缀从头
	// 重算——用户看到的就是「报错一次之后缓存就一直不生效」，而且报错越密集（例如
	// 上游 content_blocked 成片出现时）越会连环换号，每一跳都是全量 miss。
	//
	// 账号级故障（401/403/429 冷却、熔断、连败、12153）仍走 fail() 解绑——那些确实
	// 该换号，绑在坏号上只会反复撞墙。
	failKeepBinding := func() {
		releaseHeld()
	}

	// 系统提示词改写（出站前、轮转前；每个请求一次）。
	//   - custom：用自有提示词替换客户端 system/developer（从源头消灭 system 指纹误报）。
	//   - append：开头连续 system/developer 块后插自有提示词，既有消息逐字不动
	//     （客户端项目规范/工具约定与网关提示词并用，issue #129）。
	//   - passthrough / append 非 custom：透传客户端原始 system（append 再插一条
	//     网关 system），撞 11-128 时走下面的请求级内容抢救。
	// 内容抢救三级（passthrough/append 才参与，custom 已无客户端 system）：
	// 拆句留 system → system 文本搬进首条 user → 换 Degraded 中性提示词；每级
	// 只试一次，成功后把步骤记进 rescueMemory，同形态请求下一轮先重放。
	// 内容抢救记忆（c478bc7896）：同一个客户端形态一旦救成功过，30 分钟内先
	// 重放已确认的步骤再出站，省掉每轮先撞一次 400。key 落在改写前的原文上，
	// 所以先保存 origBody；表空时连 key 都不算（b8c466db49）。
	origBody := body
	rescueKeyValue := ""
	rescueKeyOf := func() string {
		if rescueKeyValue == "" {
			rescueKeyValue = rescueKey(origBody, realm, bareModel, h.cfg.PromptMode, h.cfg.PromptText)
		}
		return rescueKeyValue
	}
	var rescueSteps []int
	rescueStage, rescueAttempts := 0, 0
	rescueRemembered, rescueInvalidated := false, false
	// 11-128 请求级抢救：把 system 文本搬进首条 user 只做一次（搬两次没有意义，
	// 第二次仍被拦说明触发词在 user 侧或请求其它部分）。
	systemMoved := false
	if h.cfg.PromptMode == "custom" && h.cfg.PromptText != "" {
		body = prompt.Rewrite(body, h.cfg.PromptText)
	} else if h.cfg.PromptMode == "append" && h.cfg.PromptText != "" {
		body = prompt.Append(body, h.cfg.PromptText)
	}
	if !h.rescue.empty() {
		for _, step := range h.rescue.lookup(rescueKeyOf(), time.Now()) {
			if transformed, ok := applyRescueStep(body, step); ok {
				body = transformed
				rescueSteps = append(rescueSteps, step)
				rescueStage = step
			}
		}
	}
	if len(rescueSteps) > 0 {
		rescueAttempts = 1
		rescueRemembered = true
		log.Printf("[server] content rescue: replaying confirmed stage=%d", rescueStage)
	}
	// learnRescue 只在本次请求真正成功收尾时调用：把走过的步骤记下来供同形态
	// 请求复用。重放后又被拦（rescueInvalidated）或没走任何步骤则不记。
	learnRescue := func() {
		if !rescueInvalidated && len(rescueSteps) > 0 {
			h.rescue.remember(rescueKeyOf(), rescueSteps, time.Now())
		}
	}
	// rescueBlocked 在内容拦截后推进下一级抢救；返回 true 表示已换好 body、
	// 应立刻用同一请求重试。预算 3 次（三级各一次），与账号轮转名额分开。
	rescueBlocked := func() bool {
		if rescueRemembered {
			h.rescue.forget(rescueKeyOf())
			rescueInvalidated = true
		}
		if rescueKeyOf() == "" || rescueAttempts >= 3 {
			return false
		}
		for rescueStage < 3 {
			rescueStage++
			if transformed, ok := applyRescueStep(body, rescueStage); ok {
				body = transformed
				rescueSteps = append(rescueSteps, rescueStage)
				rescueAttempts++
				log.Printf("[server] content rescue: retry stage=%d attempt=%d", rescueStage, rescueAttempts)
				return true
			}
		}
		return false
	}

	// outbound model 名重写为 bareModel（D6）：realm 前缀是网关侧路由协议，
	// 上游不认前缀（global 账号也请求裸模型名）。裸名时 bareModel==peek.Model 恒等。
	if bareModel != peek.Model {
		body = rewriteModel(body, bareModel)
	}

	// 会话头族（issue #35 / #170）：后台按 X-Conversation-Request-ID 聚合请求，官方
	// 客户端一次 user send 内所有 tool call/重试/换号复用同一个 ID。**统一轮级**
	// （对齐官方桌面 CLI：TraceStartHook 每次 USER_PROMPT_SUBMIT 清空重生成
	// conversationRequestId，同轮内复用、跨轮必换；官方云链路 lfConvReqId 的会话级
	// 是服务端指令，走本网关的客户端不属于该形态）。此处**轮转循环外**生成一次，
	// 循环内每次出站原样复用 → 换号/重试/降级全部同 ID，后台不再碎片化（此前网关
	// 一个都不发，上游按 HTTP 请求逐条记账，同一对话几十上百个 RequestID）。
	//   - conversationID：body 提取（透传客户端原值，缺省空串——不伪造，见
	//     ResolveConversationID；官方后台不校验一致，空会话则不建立聚合键）；
	//   - conversationRequestID：入站 X-Conversation-Request-ID 透传优先（客户端已
	//     有自己的对话轮 ID 则以客户端为准）。派生分两态：
	//     * turnKey 非空（有末条 user 消息）→ 带会话键客户端走 TurnRequestID(
	//       sessKey+":"+turnKey) 复合键（会话段入键保证不同会话同轮文本不互撞，
	//       轮级粒度对齐官方 CLI）；无会话键客户端走既有 TurnRequestID(turnKey)
	//       纯轮级键（存量会话键值零漂移）。
	//     * turnKey 为空（残留空态：无 user 消息/无可签名内容）→ sessKey 非空时
	//       回落 RequestIDForKey(sessKey)（会话级兜底，好于请求级随机）；sessKey
	//       也空走 NewMessageID 请求级（TurnRequestID 空键行为）——轮转内捕获
	//       一次即共享。
	//   - messageID 在 ChatHeaders 内每条消息生成（消息级独立，无需外部可见）。
	//   - conversationID：客户端给了就透传原值；**没给时派生一个同会话稳定的值**
	//     （issue #193：上游对部分账号灰度启用渠道校验，缺 X-Conversation-ID 即判
	//     11-128「conversation id missing」，被灰度到的账号每次被选中都失败）。
	//     派生锚点见 session.ConversationIDForHeaders 的注释；只补**头**、不往 body
	//     里塞 conversationId —— #193 的剥离实测证明校验对象是头，body 那个字段不是
	//     必填项。
	chatMeta := upstream.ChatMeta{ConversationID: session.ConversationIDForHeaders(body, sessKey)}
	if v := r.Header.Get("X-Conversation-Request-ID"); v != "" {
		chatMeta.ConversationRequestID = v
	} else if turnKey != "" && sessKey != "" {
		// 轮级复合键：sessKey 入键防跨会话同轮文本互撞。
		chatMeta.ConversationRequestID = session.TurnRequestID(sessKey + ":" + turnKey)
	} else if turnKey != "" {
		// 无会话键客户端：纯轮级键（既有兜底语义不变，存量会话键值零漂移）。
		chatMeta.ConversationRequestID = session.TurnRequestID(turnKey)
	} else if sessKey != "" {
		// 残留空态兜底：无轮可聚合时维持会话级聚合（同会话恒同值）。
		chatMeta.ConversationRequestID = session.RequestIDForKey(sessKey)
	} else {
		// 无会话键也无轮级键：请求级随机（轮转内捕获一次即共享）。
		chatMeta.ConversationRequestID = session.TurnRequestID("")
	}
	chatMeta.TraceID = r.Header.Get("X-Trace-ID")

	if largeRotate {
		// rotate 旧语义：先解绑（ResolveForModel 可能刚建了一条），再逐请求轮换。
		unbindSticky()
	}

	modelBlocksCleared := false
	// noPick 选号失败的成因拆解（移植自 panel d40d4b8，issue #276）：号都在、
	// 却只回一句 no_healthy_account 时，得能从响应本身看出是谁挡的
	// （手动停用 / 系统禁用 / 冷却 / 在途占满 / 本次轮转已试过）。
	var noPick pool.NoPick
	for i := 0; i < h.cfg.MaxRotate; i++ {
		// 选号：**优先账号**（面板按密钥指定）优先于会话粘性——管理员明确要求
		// 先花某个号的积分时，不该被「这个会话上次绑在别的号上」覆盖。
		// PickByUIDForModel 已校验该模型可用性 + 在途未满 + 保底积分；它返回 nil
		// 就说明这个号现在用不了，直接落到下面的粘性 / 普通轮换，不改任何绑定。
		//
		// tried 里已有它 = 本次请求已经试过并失败，不再重复尝试（否则会在一个
		// 坏号上耗尽轮转次数，反而比不指定更差）。
		var acct *auth.Auth
		if pinnedRetryUID != "" {
			// 钉死同号重试（11133 偶发 / 11153 修复）：不走 sticky / tried 路径。
			// 该号若已不可用（冷却 / 在途占满 / 模型限额）→ PickByUIDForModel 返回
			// nil，下面照常回落常规选号。
			acct = h.cfg.Pool.PickByUIDForModel(pinnedRetryUID, bareModel)
			pinnedRetryUID = ""
			if acct != nil && realm != "" && acct.Realm() != realm {
				acct = nil
			}
		}
		if acct == nil && preferredUID != "" && !tried[preferredUID] {
			if a := h.cfg.Pool.PickByUIDForModel(preferredUID, bareModel); a != nil &&
				(realm == "" || a.Realm() == realm) {
				acct = a
			}
		}
		// 粘性号次之（PickByUIDForModel 已校验该模型可用性 + 在途未满），否则普通轮换。
		if acct == nil && stickyUID != "" {
			acct = h.cfg.Pool.PickByUIDForModel(stickyUID, bareModel)
			if acct == nil || (realm != "" && acct.Realm() != realm) {
				// 粘性号在当前模型不可用（冷却/占满/该模型被 6004 限额）或 realm 不符 → 解绑。
				unbindSticky()
			}
		}
		if acct == nil {
			// 模型感知 + realm 感知选号：模型非空时启用 6004 模型级冷却豁免
			// （healthyForModel），realm 谓词过滤跨域账号。
			pickTried := tried
			// 需要分散的范围：
			//   rotate  —— 每个大请求都避开窗口内用过的号（旧语义）；
			//   sticky  —— 只在大请求**尚未绑定**时避开；已绑定则照常命中粘性号，
			//              否则每轮都换号，上游 prompt cache 永远命不中。
			spreadLarge := largeRotate || (largeCtx && stickyUID == "")
			if spreadLarge {
				if extra := h.largeExclusions(time.Now()); len(extra) > 0 {
					pickTried = make(map[string]bool, len(tried)+len(extra))
					for k, v := range tried {
						pickTried[k] = v
					}
					for k := range extra {
						pickTried[k] = true
					}
				}
			}
			acct = h.cfg.Pool.PickExcludingForRealm(pickTried, bareModel, realm)
			if acct == nil && spreadLarge {
				// 所有号都在大请求窗口内：退化普通轮换，避免直接 503。
				acct = h.cfg.Pool.PickExcludingForRealm(tried, bareModel, realm)
			}
		}
		if acct != nil && largeCtx {
			// 无论本次是粘性命中还是首绑，都登记这个号刚吃过大请求：
			// 后续**新会话**的首绑会避开它，实现跨会话分散，而不打断本会话的缓存。
			h.noteLargeUse(acct.UID, time.Now())
		}
		if acct == nil {
			// 自愈：全池被同一个模型挡死时，几乎都是上游**瞬时**答复（模型注册表
			// 抖动 / 灰度切换），而不是所有账号真的没有权限。2m 起的指数退避会把
			// 一次抖动放大成半天 503（实测：deepseek-v4.1-flash 20/20 账号被写负缓存，
			// 直连全部 200）。这里对「该模型 0 个可用账号」清一次负缓存并重试；
			// 只清一次，避免模型真下线时死循环（届时仍返回 503，并透传上游原文）。
			// 注：负缓存条目由 11158「该账号类型无权限」写入（11102 已归请求级不写缓存，
			// 见 ErrModelMissing），reason 前缀沿用历史的 "11102" 以便旧 state.json 兼容。
			//
			// 判据必须与**选号同一个 realm 维度**（issue #332）：上面选号走
			// PickExcludingForRealm(realm)，这里却按全池看可用性 —— 双 realm 部署下
			// 只要另一个 realm 还有账号，全池判据就永远非空，自愈永不触发；而本次请求
			// 的 realm 池已被负缓存全挡，于是固定 503（换任何模型都一样，逐个被打成
			// 负缓存）。realm 为空时该变体退化为全池语义，单 realm 部署行为不变。
			if !modelBlocksCleared && bareModel != "" && len(h.cfg.Pool.AvailableUIDsForModelRealm(bareModel, realm)) == 0 {
				if n := h.cfg.Pool.ClearModelBlocks(bareModel); n > 0 {
					modelBlocksCleared = true
					tried = map[string]bool{}
					log.Printf("WARN: [server] model=%s: all accounts blocked by model negative cache, cleared %d and retrying (suspect transient upstream)", bareModel, n)
					continue
				}
			}
			st.status = http.StatusServiceUnavailable
			noPick = h.cfg.Pool.NoPickForRealm(bareModel, realm, tried)
			h.logNoSelectable(realm, bareModel, noPick)
			break
		}
		st.uid = acct.UID
		// 同步昵称：请求流水行只写 uid8 时无法直观看是哪一号，昵称随本次选号带入日志行。
		st.nick = acct.Nickname
		tried[acct.UID] = true

		// 占用在途名额：Pick 已跳过满额账号，此处 CAS 兜底并发抢名额的竞态。
		if !h.cfg.Pool.Acquire(acct.UID) {
			// 若被抢的正是粘性号，立即解绑并回落普通轮换，避免下一轮仍撞同一个
			// 满载粘性号再浪费一次粘性命中往返（语义与 fail()/粘性命中-nil 的解绑一致）。
			if stickyUID != "" && acct.UID == stickyUID {
				unbindSticky()
			}
			if !rotateBackoff(i, r.Context()) {
				// 客户端已断连：换号重试无意义，终止轮转走末端错误透传。
				break
			}
			continue // 最后一个名额被并发抢走 → 换号
		}
		heldUID = acct.UID

		// token 临近过期 → 先 refresh（失败冷却换号）
		if acct.NeedsRefresh(h.cfg.RefreshSkew) {
			// 记下发刷新之前的凭证代次：这次刷新失败如果是旧会话的（并发续期已经把
			// 凭证换掉了），不能记到现在的账号头上。
			beforeRefresh := acct.SessionGeneration()
			if err := h.cfg.Upstream.RefreshToken(acct); err != nil {
				lastErr = err
				var ue *upstream.Error
				if errors.As(err, &ue) && ue.Kind == upstream.ErrSessionDead {
					// 12153 一次失败不杀号（临时触发会误杀）：与 scheduler keepalive/checkin
					// 同口径走连续计数，达到 sessionDeadThreshold 才禁用。旧会话的迟到
					// 失败直接丢弃（凭证已换发，见 auth.SessionGeneration）。
					h.cfg.Pool.NoteAuthFailureFor(acct, beforeRefresh, "12153 session dead")
				} else {
					h.cfg.Pool.NoteError(acct.UID)
				}
				fail(acct.UID)
				if !rotateBackoff(i, r.Context()) {
					break // ctx 取消：终止轮转（refresh 失败换号退避，WAF P0-2）
				}
				continue
			}
			acct.BackfillRealm() // 老 auth 空 realm → 落盘前补标识（幂等：已有不动）
			if err := acct.SaveAtomic(); err != nil {
				// 刷新成功但落盘失败：下次启动会用旧 token，必须暴露
				log.Printf("ERR: [server] chat refresh acct=%s: save auth failed: %v", logfmt.Label(acct.UID, acct.Nickname), err)
			}
		}

		// 这次请求实际用的凭证代次。并发续期换发凭证后，在途旧请求的 401 / 12153
		// 会在此刻变成「旧会话的迟到失败」——失败回调里按它丢弃，不罚新会话。
		gen := acct.SessionGeneration()

		// 客户端 IP 透传（仅 PassthroughIP 开启）：按请求取首段作为参数传入 ChatStream，
		// 不再读写共享字段——并发请求各自携带独立 IP，互不串扰（issue：ClientIP 竞态）。
		var clientIP string
		if h.cfg.Upstream.PassthroughIP {
			clientIP = upstream.ExtractClientIP(r)
		}
		// 传 r.Context()：客户端断连/请求取消立即中断在途上游调用并释放租约，
		// 不再让"幽灵请求"占满账号在途名额直到 IdleTimeout。
		// hopTiming 记本跳的分段耗时（见 upstream.timing）：换号时用最后一次尝试的
		// 分段覆盖，与 st.status 同一口径（日志反映的是最终那次）。
		var hopTiming upstream.ChatTiming
		// 11153 记忆：该模型拒过「工具结果后直接跟 user」的历史 → 出站前先补空
		// assistant（aftertools.go），不必每条都先吃一次 400 再重试。
		body = upstream.ReplyAfterToolsIfKnown(bareModel, body)
		rc, status, respBody, terr := h.cfg.Upstream.ChatStreamContext(r.Context(), acct, body, clientIP, chatMeta, &hopTiming)
		st.prep, st.do = hopTiming.Prep, hopTiming.Do
		// 分类信封一次成型：upstream 已在错误路径返回 *upstream.Error（Kind +
		// Retry-After 头解析，见 ChatStreamContext 注释）。传输层错误（非 *Error）走
		// 抖动换号分支；防御分支（terr 为 nil 但 status>=400，如 ErrNone 兜底）回落
		// 本地 Classify，双保险不改变语义。
		var uerr *upstream.Error
		if errors.As(terr, &uerr) {
			status = uerr.Status
		}
		if uerr == nil && terr != nil {
			// 网络层抖动：只换号，不喂熔断计数（传输层错误对连续失败连坐熔断过于严苛）。
			// 连败兜底（issue #114）：喂连败计数——连不上上游是「不知道原因的失败」，
			// 连败 N 次临时出池，单次/偶发不罚（NoteFailures 内部达阈才动作）。
			// 上游 client 已打 transport error 日志。
			st.status = http.StatusServiceUnavailable
			lastErr = terr
			h.cfg.Pool.NoteFailures(acct.UID)
			fail(acct.UID)
			if !rotateBackoff(i, r.Context()) {
				break // ctx 取消：终止轮转（传输层错误换号退避，WAF P0-2）
			}
			continue
		}
		if status >= 400 {
			st.status = status
			var kind upstream.ErrKind
			if uerr != nil {
				kind = uerr.Kind
			} else {
				kind = upstream.Classify(status, string(respBody))
				uerr = &upstream.Error{Kind: kind, Status: status, Msg: string(respBody)}
			}
			// 渠道校验是本次请求被拒，不能据此给整个账号写冷却。先做一次
			// 请求级抢救（system 文本搬进首条 user），仍被拦就透传原始拒绝并
			// 停止换号，避免同一报文连坐整个账号池。
			if upstream.IsChannelCheck(string(respBody)) {
				if kind == upstream.ErrAccountFault && !systemMoved &&
					(h.cfg.PromptMode == "passthrough" || h.cfg.PromptMode == "append") {
					if moved, ok := prompt.MoveSystemToUser(body); ok {
						body = moved
						systemMoved = true
						// 单账号池也能拿到重试机会（重试占一次轮换名额，与原账号解绑）。
						delete(tried, acct.UID)
						releaseHeld()
						log.Printf("WARN: [server] channel-check (system content) -> moved system into user, retry")
						continue
					}
				}
				// 渠道校验不在此列：它按**账号**灰度启用（issue #193/#201），且本分支
				// 直接返回不轮转——解绑反而能让下一轮换到未被灰度的号，故仍走 fail()。
				fail(acct.UID)
				st.status = status
				writeOpenAIErrorHint(w, status, "channel_check_rejected", string(respBody),
					"upstream channel verification rejected this request; account availability is unchanged")
				return
			}
			// 11153「the conversation must end with a user message」：个别模型拒绝
			// 「工具结果后直接跟用户消息」的历史。请求形态问题、与账号无关（换号必然
			// 再撞）：在工具结果与尾部 user 之间补一条空 assistant 后同号重试一次，
			// 不罚号、不占轮转预算；后续同模型请求由上面的记忆直修，不再先吃一次 400。
			if upstream.IsAfterToolsRefused(string(respBody)) {
				if !afterToolsApplied {
					if fixed, ok := upstream.ReplyAfterTools(body); ok {
						body = fixed
						afterToolsApplied = true
						upstream.RememberAfterTools(bareModel)
						delete(tried, acct.UID)
						failKeepBinding()
						log.Printf("WARN: [server] 11153 acct=%s model=%s: inserted empty assistant between tool result and user message, retry once",
							logfmt.Label(acct.UID, acct.Nickname), bareModel)
						pinnedRetryUID = acct.UID
						i--
						continue
					}
				}
				// 形态不符（结尾是 assistant / 无 user）或修过仍被拒：确定性的请求级
				// 参数错误，不轮转不罚号，400 透传上游原文。
				h.applyErrorPolicyFor(acct, gen, kind, string(respBody), bareModel, uerr)
				failKeepBinding()
				msg := string(respBody)
				if strings.TrimSpace(msg) == "" {
					msg = "the conversation must end with a user message"
				}
				writeOpenAIErrorHint(w, http.StatusBadRequest, "invalid_request", msg,
					h.hintOf(kind, string(respBody), bareModel, reqHasImage, uerr))
				st.status = http.StatusBadRequest
				return
			}
			// 内容拦截：先走请求级抢救（拆句 → 搬家 → 中性替换，最多三级），
			// 每级都在同一请求内重试；成功则记住步骤供同形态请求复用。
			// 三级都试完仍被拦（用户内容本身触发审核）→ 回内容防火墙错误。
			// 内容问题非账号问题：applyErrorPolicy 不罚账号（见 ErrContentBlocked 分支）。
			// 抢救有自己的 3 次预算，不消耗账号轮转名额（i-- 抵消本轮的 i++）。
			if kind == upstream.ErrContentBlocked && rescueBlocked() {
				delete(tried, acct.UID)
				releaseHeld()
				i--
				continue
			}
			if kind == upstream.ErrContentBlocked {
				// 内容命中网关内容防火墙：立即回客户端，**不轮转**——换任何账号都会撞同一
				// 审核，轮转纯属浪费时间。不罚账号（ErrContentBlocked 分支无冷却/熔断/NoteError）。
				// error-passthrough：message 装上游 body 原文（code/msg/requestId 原样，
				// 任务书授权上游错误码/账号语义对客户端可见），不再改写成网关固定文案。
				h.applyErrorPolicyFor(acct, gen, kind, string(respBody), bareModel, uerr)
				failKeepBinding()
				msg := string(respBody)
				if strings.TrimSpace(msg) == "" {
					// 空 body 兜底：无上游原文可透传，保留可读分类文案（不编造原文）。
					msg = "content blocked by upstream content firewall"
				}
				writeOpenAIErrorHint(w, http.StatusBadRequest, "content_blocked", msg,
					h.hintOf(upstream.ErrContentBlocked, string(respBody), bareModel, reqHasImage, uerr))
				st.status = http.StatusBadRequest
				return
			}
			// 11115「prompt is too long」：立即透传上游原文回客户端，**不罚号不轮转**
			// ——上下文超限是请求的问题（同一 body 换任何号都超限，白扔健康号配额；
			// 与 WAF IP fail-fast 同哲学：确定与账号无关的错误直接终止轮转）。
			// applyErrorPolicy ErrPromptTooLong 分支零动作（不冷却/不熔断/不 NoteError，
			// 不喂连败），fail 只释放租约。error-passthrough：message 装上游 body 原文
			// （code/msg/requestId 原样，含真实 token 数与上限值——上游原文是最有价值
			// 的错误信息，客户端必须看到，禁止固定词覆盖）。
			if kind == upstream.ErrPromptTooLong {
				h.applyErrorPolicyFor(acct, gen, kind, string(respBody), bareModel, uerr)
				failKeepBinding()
				writeOpenAIErrorHint(w, http.StatusBadRequest, "prompt_too_long", promptTooLongMessage(string(respBody)),
					h.hintOf(upstream.ErrPromptTooLong, string(respBody), bareModel, reqHasImage, uerr))
				st.status = http.StatusBadRequest
				return
			}
			// 图片格式/数据无效：立即透传上游原文回客户端，不罚号不轮转。
			// 同一 body 换账号仍是同样的解析结果，轮转只会放大无效请求。
			if kind == upstream.ErrImageInvalid {
				h.applyErrorPolicyFor(acct, gen, kind, string(respBody), bareModel, uerr)
				failKeepBinding()
				msg := string(respBody)
				if strings.TrimSpace(msg) == "" {
					msg = "image request was rejected by upstream"
				}
				writeOpenAIErrorHint(w, http.StatusBadRequest, "image_invalid", msg,
					h.hintOf(upstream.ErrImageInvalid, string(respBody), bareModel, reqHasImage, uerr))
				st.status = http.StatusBadRequest
				return
			}
			// 11101 unsupported content type（input_audio / video 等）：请求内容决定，
			// 同 body 换任何账号都是同一个解析错误。首遇 400 透传原文，不轮转、不罚号
			// （issue #530：此前按 ErrBadParams 轮完整池，最后把 400 包装成 503）。
			if kind == upstream.ErrUnsupportedContent {
				h.applyErrorPolicyFor(acct, gen, kind, string(respBody), bareModel, uerr)
				failKeepBinding()
				msg := string(respBody)
				if strings.TrimSpace(msg) == "" {
					msg = "request contains a content type this model does not accept"
				}
				writeOpenAIErrorHint(w, http.StatusBadRequest, "unsupported_content", msg,
					h.hintOf(kind, string(respBody), bareModel, reqHasImage, uerr))
				st.status = http.StatusBadRequest
				return
			}
			// 11151「对话里有空消息」：请求内容的问题（同一 body 换任何号都一样）。
			// 以前它落通用 4xx → 只换号不罚号，轮一圈后拿 503 收场（issue #203：客户端
			// 看到「服务暂时不可用」，而真实原因只是某条消息内容为空）。这里直接 400 +
			// 上游原文（含 code/requestId，客户端按它自查），不罚号、不轮转。
			if kind == upstream.ErrEmptyMessage {
				h.applyErrorPolicyFor(acct, gen, kind, string(respBody), bareModel, uerr)
				failKeepBinding()
				msg := string(respBody)
				if strings.TrimSpace(msg) == "" {
					msg = "a message in the conversation has empty content"
				}
				writeOpenAIErrorHint(w, http.StatusBadRequest, "empty_message", msg,
					h.hintOf(kind, string(respBody), bareModel, reqHasImage, uerr))
				st.status = http.StatusBadRequest
				return
			}
			// 11102/14401「该模型 id 在上游不存在」：模型级确定性答复——同一 body 换遍
			// 全池都是同一句（issue #280 实测三号 4.1s 全 11102），立即 400 透传原文，
			// 不罚号不轮转。以前它落 ErrModelBlocked：全池白打一遍 + 各写一笔
			// (账号,模型) 负缓存，末端还回 no_healthy_account 把确定失败伪装成过载。
			// applyErrorPolicy 对应分支零动作（见 ErrModelMissing）。
			if kind == upstream.ErrModelMissing {
				h.applyErrorPolicyFor(acct, gen, kind, string(respBody), bareModel, uerr)
				failKeepBinding()
				msg := string(respBody)
				if strings.TrimSpace(msg) == "" {
					msg = "upstream does not have this model id"
				}
				writeOpenAIErrorHint(w, http.StatusBadRequest, "model_unavailable", msg,
					h.hintOf(kind, string(respBody), bareModel, reqHasImage, uerr))
				st.status = http.StatusBadRequest
				return
			}
			// 11148 is deterministic for this request body. Return immediately without
			// rotating accounts or incrementing account failure counters.
			if kind == upstream.ErrToolCallMismatch {
				failKeepBinding()
				writeOpenAIErrorHint(w, http.StatusBadRequest, "tool_call_mismatch",
					string(respBody), h.hintOf(kind, string(respBody), bareModel, reqHasImage, uerr))
				st.status = http.StatusBadRequest
				return
			}
			// 11133「Invalid request parameters」/ 11103「Backend [x] is not supported」：
			// 上游对**请求本身**的拒绝（如 Kimi 系模型要求工具 schema 里 enum 必须带
			// type，缺了整单 400；或客户端把生图模型当 chat 模型发）。同一 body 换任何
			// 账号都会得到同一个 400 —— 轮转只会把无效请求放大 MaxRotate 倍，而
			// ErrClient 默认策略里的 NoteFailures 还会把健康账号的连败计数喂高、临时
			// 踢出池（现场实测：一次连续探测把 healthy 从 19 打到 7；11103 真机 5 个号
			// 轮转 25 次全是同一句）。
			// 因此这里 fail-fast：400 + 上游原文，不轮转、不罚号（本分支不进
			// applyErrorPolicy，ErrClient 的 NoteFailures 不会执行）。
			if kind == upstream.ErrClient && upstream.IsRequestParamRejected(string(respBody)) {
				// 11133 偶发：同号重试一次（见 paramInvalidRetried 注释）。
				if upstream.IsModelParamInvalid(string(respBody)) && !paramInvalidRetried {
					paramInvalidRetried = true
					log.Printf("retry: model=%s acct=%s upstream 11133 model_param_invalid（疑似偶发），%s 后同号重试一次",
						bareModel, acct.UID, paramInvalidRetryWait)
					if !sleepCtx(r.Context(), paramInvalidRetryWait) {
						break // 客户端已断连：不必再试
					}
					failKeepBinding()
					pinnedRetryUID = acct.UID // 下一轮钉死同号（保住前缀缓存）
					i--                       // 重试不消耗 MaxRotate 槽位
					continue
				}
				failKeepBinding()
				msg := string(respBody)
				if strings.TrimSpace(msg) == "" {
					msg = "request parameters were rejected by the model provider"
				}
				writeOpenAIErrorHint(w, http.StatusBadRequest, "invalid_request", msg,
					h.hintOf(kind, string(respBody), bareModel, reqHasImage, uerr))
				st.status = http.StatusBadRequest
				return
			}
			// 上游明确声明 retry_policy.retry=false 的参数错误：换账号不会改变
			// 请求体，立即 400 透传原文，不轮转、不罚号（issue #577）。
			if kind == upstream.ErrBadParams && upstream.RetryDisabled(respBody) {
				h.applyErrorPolicyFor(acct, gen, kind, string(respBody), bareModel, uerr)
				fail(acct.UID)
				msg := string(respBody)
				if strings.TrimSpace(msg) == "" {
					msg = "request parameters were rejected by the upstream service"
				}
				writeOpenAIErrorHint(w, http.StatusBadRequest, "invalid_request", msg,
					h.hintOf(kind, string(respBody), bareModel, reqHasImage, uerr))
				st.status = http.StatusBadRequest
				return
			}
			// 6020「queue.waiting.title」/6021「queue.full.title」/11134 供应商过载：
			// 上游**容量信号**，与账号健康无关 —— 不罚号（保留既有修正：按 ErrSoftRate
			// 罚号会与全冷却兜底互相喂成整池停摆），但保留请求内轮转（排队可用性是
			// 间歇的：2026-10-28 生产实案同一分钟内既有 6021 也有成功，一次性 fail-fast
			// 把几秒的抖动直接交给客户端）。终态映射见末端 ErrUpstreamBusy 分支
			// （429 + Retry-After）。
			//
			// 与 6020/6021 的唯一差异是**解绑**：11134 是 provider 侧过载，账号级前缀
			// 缓存仍热；换号会丢掉它（issue #188：同号命中 97–99%、换号 0–12%）。所以
			// 只释放租约、保留绑定，客户端按 Retry-After 重试时仍回同一个号。
			if kind == upstream.ErrUpstreamBusy {
				h.applyErrorPolicyFor(acct, gen, kind, string(respBody), bareModel, uerr)
				failKeepBinding()
				lastErr = &upstream.Error{Kind: kind, Status: status, Msg: string(respBody), RetryAfter: uerr.RetryAfter}
				// body 已给出「N 秒后重试」的通道级口径时不再换号：在这几毫秒内换号
				// 必然撞同一堵墙，只是把同一份排队请求多发几次（issue #125）。
				// 6021（队列满、无 retry_after）与 11134 无 retry_after 时保留轮转：
				// 那是间歇空窗，换号有机会碰上。
				if uerr.RetryAfter > 0 {
					break
				}
				if !rotateBackoff(i, r.Context()) {
					break // ctx 取消：终止轮转（排队满载换号退避）
				}
				continue
			}
			if kind == upstream.ErrSoftRate {
				if at, ok := upstream.ParseRateReset(string(respBody)); ok &&
					(earliestRateAt.IsZero() || at.Before(earliestRateAt)) {
					earliestRateAt = at
					earliestRateBody = string(respBody)
				}
			}
			// lastErr 携带完整 body（uerr.Msg 在 upstream 侧截断 200 字符，透传语义
			// 5755fe3 要求原文全量）+ Kind/RetryAfter（末端映射与冷却时长共用）。
			lastErr = &upstream.Error{Kind: kind, Status: status, Msg: string(respBody), RetryAfter: uerr.RetryAfter}
			h.applyErrorPolicyFor(acct, gen, kind, string(respBody), bareModel, uerr)
			fail(acct.UID)
			// 11140 风控连坐（restrict.go）：上游判的是设备/出口而不是单个账号，换号等于
			// 把下一个号也送进去 → 就地停手，并把这次限制喂给所属域的暂停判定。
			if h.noteRestriction(acct, kind, string(respBody)) {
				break
			}
			// WAF IP 级 fail-fast（优先于 rotateBackoff 退避——IP 级拦截时退避无意义，
			// 任务书设计纪律）：该次 WAF 403 喂入 IP 级状态机，若激活（短窗多号命中，
			// IP 被拦而非账号）则立即终止轮转——继续换号只会把请求放大 MaxRotate 倍
			// 打同一出口 IP，加重风控。账号级软冷却已在上方 applyErrorPolicy 照常记账
			// （单号偶发 403 仍冷却），IP 级状态只改变「是否继续轮转」——协同不叠加。
			if kind == upstream.ErrWafBlock && h.wafIP.noteWaf(acct.UID) {
				break
			}
			if !rotateBackoff(i, r.Context()) {
				break // ctx 取消：终止轮转（分类错误换号退避，WAF P0-2）
			}
			continue
		}
		h.cfg.Pool.NoteSuccess(acct.UID)
		// 负缓存清命：该账号该模型实测成功，立即解除避让（不必等 TTL 到期）。
		// BlockModelClear 按 "11102" / "11158" reason 前缀识别，只清确定性模型拒绝
		// 条目、不碰 6004 独立冷却。
		h.cfg.Pool.BlockModelClear(acct.UID, bareModel)
		// 粘性跟随最终成功号：本轮成功的账号成为该会话的粘性绑定（覆盖旧绑定）。
		// 若 sticky 号失败、轮换到别的号成功，这里把会话重绑到新号，多轮对话下一跳不再随机抽。
		// sticky 模式下大请求同样要写绑定：否则下一轮又变成「无绑定 → 重新分散」，
		// 每轮都换号，上游 prompt cache 永远命不中。只有 rotate 旧模式不写。
		if stickyKey != "" && h.cfg.Session != nil && !largeRotate {
			h.cfg.Session.Bind(stickyKey, acct.UID)
		}
		if peek.Stream {
			// 流式：透传结束后立即关闭上游 body，避免 defer 在轮转场景下堆积 fd。
			st.status = http.StatusOK
			stats := newChatStatsReaderSince(rc, st.start)
			// gateway_hint（SSE）：成功状态 200 已开流，中途 error 帧透传时附加
			// hint 字段（hintFn 惰性求值——正常流零开销，只有真撞到 error 帧才
			// 组装请求上下文做判定）。
			sErr := upstream.StreamHint(w, stats, upstream.FrameHintFunc(func() upstream.HintContext {
				return h.hintContext(bareModel, reqHasImage)
			}), upstream.WithHeadKeepalive(h.cfg.HeadKeepalive))
			// 首帧否决（见 upstream.HeadVetoError）：网关一个字节都没写出，这次尝试对
			// 客户端完全无痕——按错误类型处置账号后换号，而不是把「HTTP 200 + error 帧」
			// 透给客户端（SSE 发过字节就改不了状态码，此前只能这么兜底）。
			var hv *upstream.HeadVetoError
			if errors.As(sErr, &hv) {
				st.status = http.StatusServiceUnavailable
				// 上游 body 是活的（200 长流），随轮转立即关闭，不留给函数末尾的 defer 堆 fd。
				rc.Close()
				fail(acct.UID)
				if hv.Payload == "" {
					// 零有效帧：上游缺陷，不是账号的问题（不罚号），但换号值得一试。
					lastErr = sErr
					log.Printf("WARN: [server] stream acct=%s model=%s: empty upstream stream (no byte written, rotating)", logfmt.Label(acct.UID, acct.Nickname), bareModel)
				} else {
					// 帧内错误没有独立 HTTP 状态：末端映射只看 Kind，Status 仅作信封占位。
					kind := upstream.FrameKind(hv.Payload)
					h.applyErrorPolicyFor(acct, gen, kind, hv.Payload, bareModel, nil)
					lastErr = &upstream.Error{Kind: kind, Msg: hv.Payload}
					log.Printf("WARN: [server] stream acct=%s model=%s: upstream error frame before first byte kind=%s payload=%s (rotating)",
						logfmt.Label(acct.UID, acct.Nickname), bareModel, kind, logfmt.Truncate(hv.Payload, 200))
					// 11140 风控限制与 HTTP 路径同口径：就地停手，不把下一个号也送进去。
					if h.noteRestriction(acct, kind, hv.Payload) {
						break
					}
				}
				if !rotateBackoff(i, r.Context()) {
					break // ctx 取消：终止轮转（首帧否决换号退避）
				}
				continue
			}
			if upstream.IsEmptyStreamError(sErr) {
				// 上游 200 但空流（0 有效帧）：StreamHint 已写 error 帧 + [DONE]
				// 兜底（HTTP 头已发出只能 200），但这是上游缺陷不是成功——日志/
				// 状态收敛到 502 观测，与非流式 Aggregate 空流→502 upstream_parse
				// 同语义（此前 `_ =` 吞错把失败流记成 200，运维看到假成功）。
				// 只认 IsEmptyStreamError：客户端断连的写失败不误标（人已走，
				// 502 观测没有意义）。
				st.status = http.StatusBadGateway
				log.Printf("WARN: [server] stream acct=%s model=%s: empty upstream stream (200+0 frames)", logfmt.Label(acct.UID, acct.Nickname), bareModel)
			} else if upstream.IsTruncatedStreamError(sErr) {
				// 上游 200 但流中途断掉（转发过内容帧、无 finish_reason、无 [DONE]）：
				// StreamHint 已在 [DONE] 之前补一条 error 帧（客户端由此判失败而非
				// 「完成」）。这里同样把日志/状态收敛到 502 —— 不这么做，日志里留下
				// 的是一条 tok=... 的假成功，正是本问题此前查不出来的原因。
				st.status = http.StatusBadGateway
				log.Printf("WARN: [server] stream acct=%s model=%s: upstream truncated (no finish_reason/[DONE])", logfmt.Label(acct.UID, acct.Nickname), bareModel)
			}
			// 只有真正成功的流才学习抢救步骤：空流 / 截断 / 上游 error 帧都不算。
			if sErr == nil && !stats.SawErrorFrame() {
				learnRescue()
			}
			st.ttfb = stats.TTFB()
			// usage 缺失时保留 chatStat.toks 的 -1 哨兵（观测缺失 → 显示 "-"），
			// 不写入零值——否则「没观测到 usage」被伪造成「测得 0 token」，
			// 与非流式走 completionTokens 返回 -1 的口径不一致。
			toks, hasUsage := stats.Tokens()
			if hasUsage {
				st.toks = toks
			}
			// metrics 采集：token 三段 + 缓存三段 + 真实扣费（供 /v1/stats）。
			// 与成本账本同源同口径（都读末帧 usage），故此处一并带出，避免二次解析。
			st.hasUsage = hasUsage
			st.prompt = stats.PromptTokens()
			st.cacheHit, st.cacheMiss, st.cacheWr = stats.CacheTokens()
			if credit, ok := stats.Credit(); ok {
				st.credit = credit
				st.hasCredit = true
			}
			// 成本账本：末帧 usage 带 credit 与 token 总数时记录实测单价，
			// 供下次选号把免费/便宜的号排在前面。
			if credit, ok := stats.Credit(); ok {
				h.cfg.Pool.NoteModelCost(acct.UID, bareModel, credit, stats.TotalTokens())
			} else if hasUsage {
				// R9(c) 防护观测：usage 存在但 credit 缺失（如 global SSE 末帧未带 credit）。
				// 不算合法成本观测（缺失≠0），仅记一条 WARN 协助排障，绝不写入账本。
				log.Printf("WARN: [server] stream usage without credit acct=%s model=%s (no cost observation)", logfmt.Label(acct.UID, acct.Nickname), bareModel)
			}
			rc.Close()
			return
		}
		resp, err := upstream.Aggregate(rc)
		rc.Close()
		if err != nil {
			// 聚合解析失败不是「记忆里的形态有效」的证据：忘掉记忆，下一轮重新试探。
			h.rescue.forget(rescueKeyOf())
			// 上游流解析失败：客户端还没看到任何输出，回 502 并告知原因。
			writeOpenAIError(w, http.StatusBadGateway, "upstream_parse", err.Error())
			st.status = http.StatusBadGateway
			return
		}
		learnRescue()
		writeJSON(w, http.StatusOK, resp)
		st.status = http.StatusOK
		st.toks = completionTokens(resp)
		// 成本账本（非流式）：从聚合响应的 usage 取 credit 与 token 总数。
		if credit, total, ok := usageCreditTotal(resp); ok {
			h.cfg.Pool.NoteModelCost(acct.UID, bareModel, credit, total)
		}
		// metrics 采集（非流式）：与流式同口径，从同一份 usage 带出。
		fillStatFromUsage(st, resp)
		return
	}
	// 末端错误透传（error-passthrough）：上游返回的错误原样透传，不再规范化成固定文案。
	//
	// 背景：此前把上游原始错误文本统一改写，防账号 UID / 上游内部错误码（11128 / 12153 /
	// 6004 后台措辞）泄露——但副作用是客户端看不到真实错误，根本没法排查上游问题。
	// 任务书规定上游错误码/账号语义**允许**泄露给客户端（有意为之），排查必须看到原文。
	//
	//   - 上游返回（*upstream.Error）→ error.message 装**上游 body 原文**（code/msg/
	//     requestId 原样保留，如 {"code":6004,"msg":"…","requestId":"…"}）。HTTP 状态码
	//     按 OpenAI 兼容口径映射类别：ErrSoftRate → 429（限流语义、客户端应等待重试），
	//     其余保持 503（网关侧无健康账号可用）。业务 code 取本地分类可读名
	//     （rate_limit_exceeded / no_healthy_account）。
	//   - 本地调度类错误（无可用账号 acct==nil、传输层抖动、非上游返回的 lastErr）
	//     → 保留自有文案 no_healthy_account（本地错误没有上游原文可透传，不编造）。
	status := http.StatusServiceUnavailable
	code := "no_healthy_account"
	msg := "all accounts are temporarily unavailable, please retry later"
	// retryAfterSec 非 0 时写 Retry-After 头：只有「上游只是忙/排队」这种可重试
	// 形态才有意义（见下方 ErrUpstreamBusy 分支）。
	retryAfterSec := 0
	// gateway_hint（末端透传）：上游错误按 Kind + 原文 + 请求形态判定（11133/11135
	// 在 hint 层自带形态判定，ErrClient 家族也能带上 hint）；本地调度类错误
	// （无上游原文）固定 no_healthy_account hint。
	hint := upstream.NoHealthyAccountHint()
	var ue *upstream.Error
	if errors.As(lastErr, &ue) {
		hint = h.hintOf(ue.Kind, ue.Msg, bareModel, reqHasImage, ue)
		switch ue.Kind {
		case upstream.ErrSoftRate:
			status = http.StatusTooManyRequests
			code = "rate_limit_exceeded"
			msg = "rate limited: all accounts are cooling down, please wait a moment and try again"
		case upstream.ErrUpstreamBusy:
			// 6020/6021 渠道级排队/容量满载 + 11134 供应商过载：轮转已耗尽（本请求
			// 每个号都撞同一堵墙，或上游明示了等待时长直接止损）。
			// 回 429 + Retry-After 而不是 503：上游对这些形态本身回的就是 429（6020
			// 还带 data.retry_after=40），网关改写成 503 等于把「稍后再试」翻译成
			// 「服务不可用」——WorkBuddy CLI 对 429 按 Retry-After 自动重试（官方排队
			// 语义），对 503 直接中断任务（2026-10-28 实案：任务在两次 503 后死亡）。
			// 上游原文（requestId / queue_position）仍在 message 原样透传。
			status = http.StatusTooManyRequests
			code = "upstream_busy"
			msg = "upstream is busy; retry after a short wait"
			if upstream.IsProviderOverloaded(ue.Msg) {
				// 11134 不是排队：本地兜底文案（上游原文为空时才用得上）照实说供应商过载。
				msg = "upstream model provider is temporarily overloaded; retry after a short wait or switch to another model"
			}
			if ue.RetryAfter > 0 {
				// 向上取整：8.4s 报 9s，客户端不会早醒一毫秒又撞同一堵墙。
				secs := int((ue.RetryAfter + time.Second - 1) / time.Second)
				if secs > 0 {
					retryAfterSec = secs
					if retryAfterSec > maxRetryAfterSec {
						retryAfterSec = maxRetryAfterSec
					}
				}
			}
			if retryAfterSec == 0 {
				retryAfterSec = 5 // 上游未给口径时的本地兜底（沿用旧 fail-fast 分支的 5s）
			}
		case upstream.ErrWafBlock:
			if h.wafIP.active() {
				// IP 级拦截措辞（fail-fast 终止路径）：空 body 时给出明确可读文案——
				// 网关出口 IP 被 WAF 拦截、轮转已止损、窗口 X 秒后自动解除。客户端
				// 提前重试无意义（换号不换 IP）；有上游原文时原文优先（下方统一）。
				code = "waf_ip_blocked"
				msg = "waf ip-level block: upstream firewall is blocking the gateway IP, rotation stopped; retry after the block window expires"
			}
		case upstream.ErrModelMissing, upstream.ErrModelBlocked:
			// 11102「该模型 id 上游不存在」（请求级，正常已在轮转循环内 fail-fast 返回）
			// 与 11158「该账号类型无权限」（轮转后末端）：原文透传，400 把不可重试讲清楚。
			// 两者都不给 no_healthy_account —— 那是"服务端过载"语义，客户端会无限重试。
			status = http.StatusBadRequest
			code = "model_unavailable"
			msg = "upstream does not have this model id"
		}
		if s := strings.TrimSpace(ue.Msg); s != "" {
			// 上游原文优先：透传 code/msg/requestId，不拼接本地前缀。
			msg = s
		}
		// 限流收场：用**最早**恢复的那个号的上游原文（issue #403）。「更晚」的
		// 那条会让客户端按错误的时间等待，而池子在更早就已能服务。
		if ue.Kind == upstream.ErrSoftRate && strings.TrimSpace(earliestRateBody) != "" {
			msg = strings.TrimSpace(earliestRateBody)
			hint = h.hintOf(ue.Kind, earliestRateBody, bareModel, reqHasImage, ue)
		}
	}
	if retryAfterSec > 0 {
		w.Header().Set("Retry-After", strconv.Itoa(retryAfterSec))
	}
	// 成因拆解（issue #276）：有号却选不到时，把各类计数直接塞进 gateway_hint——
	// 用户不必登服务器翻日志就知道该启用账号（paused/disabled）、等冷却（cooling）、
	// 提并发（in_flight_full）还是换号（tried）。只在选号失败时追加，正常流零开销。
	//
	// hint == "" 是「未覆盖的上游形态」的契约（error.gateway_hint 不落空字段）：
	// 轮转把号试光后也会走到选号失败分支，但最终错误仍是上游原文，此时不追加。
	if code == "no_healthy_account" && noPick.Total > 0 && hint != "" {
		hint += "; no_pick{" + noPick.String() + "}"
	}
	writeOpenAIErrorHint(w, status, code, msg, hint)
	st.status = status
}

// maxRetryAfterSec Retry-After 上报上限（秒，10 分钟）。客户端普遍把该头当成
// 「睡多久」的指令（codebuddy CLI 直接 delayMs = retry-after×1000，不设上限），
// 把几十分钟的冷却原样报出去等于让客户端静默挂起；超过上限按上限报，到点重试
// 再拿一次 429 即可（只是选号失败，不打上游）。
const maxRetryAfterSec = 600

// promptTooLongMessage 11115 透传 message：上游 body 原文（含真实 token 数/
// 上限值/requestId，客户端自行排查）；空 body 兜底为可读分类短文案（不编造原文）。
func promptTooLongMessage(body string) string {
	if strings.TrimSpace(body) == "" {
		return "prompt is too long"
	}
	return body
}

// rotateBackoff 轮转间指数退避 + 抖动（WAF 403 修复 P0-2，报告 §6）：
// 第 i 次轮转失败（continue 换号前）等待 backoffAfter(i)（500ms·2^i 封顶 8s，
// ±25% 抖动），ctx 取消（客户端断连/优雅停机）返回 false——调用方立即终止轮转
// （客户端已走，换号重试无意义）。退避是「换号前歇一下」让上游频控窗口滑过；
// 正常单号请求（首次成功）不经过本函数，零开销。
func rotateBackoff(i int, ctx context.Context) bool {
	d := backoffAfter(i)
	if d <= 0 {
		return ctx.Err() == nil
	}
	if !sleepCtx(ctx, d) {
		log.Printf("WARN: [server] rotate backoff aborted: ctx cancelled")
		return false
	}
	return true
}

// applyErrorPolicy 按错误分类对账号施加冷却/禁用/熔断策略（最终版状态机）。
// kind 是唯一权威分类（来自 upstream.Classify / ChatStreamContext 的 *Error 信封），
// 此处不再按原始 status 二次判断。仅在 chatCompletions 轮转循环内调用：内容拦截
// 会立即 400 返回，其余种类 continue 换号（continue 前由 rotateBackoff 退避）。
//
// 十条路径，各司其职：
//   - ErrHardCredit → CooldownUntilTomorrow4AM：即时硬冷却到次日 04:00（等签到恢复）。
//   - ErrSoftRate → 优先对齐上游重置墙钟（带「将在 … 重置」时 6004 走模型级豁免、
//     非 6004 走账号级，均不指数堆加）；无重置时间才走有界退避（soft_rate 基数起、
//     softStreak 翻倍、封顶 soft_rate_max，冷却中兜底探测不翻倍）。P1-2 后冷却时长
//     优先采信 Retry-After 头（uerr.RetryAfter，body 文案墙钟之外的头形态来源）。
//   - ErrWafBlock → 账号级软冷却（WAF 403 修复 P0-1）：**不 Disable**——WAF 403 是
//     IP/指纹维频控信号（报告 §6：双账号 403 后账号本身健康），罚过即走、到期自愈。
//     时长优先 Retry-After 头（P1-2）；缺失按 wafCooldownBase(60s) 起 · 2^softStreak
//     封顶 soft_rate_max 的既有 CooldownSoftRate 有界退避（比 429 的 soft_rate 严：
//     基数小但响应快；WAF 信号带 IP 级粘性故指数升级保底存在）。基数经 jitterDur
//     抖动（复用 backoff.go 单一抖动来源，防多账号同相位冷却到期再聚团）。
//   - ErrNotFound → Cooldown(CoolSoft, notFoundCooldown 固定 60s)：短冷却防雪崩，不随 soft_rate 退避。
//   - ErrSessionDead → Disable：session 死亡，永久禁用（需人工重登）。
//   - ErrContentBlocked → 不罚账号（无冷却/熔断/NoteError）；passthrough 首遇触发
//     降级重试，最终仍拦则回 400 content_blocked（防火墙文案，不含账号/错误码）。
//   - ErrBadParams → 不罚账号（无冷却/熔断/NoteError，同 ErrContentBlocked 待遇），但仍轮转。
//   - ErrPromptTooLong → 11115「prompt is too long」：请求的问题不是账号的问题
//     （同一 body 换任何号都超限）。零动作（不冷却/不熔断/不 NoteError、不喂连败，
//     同 ErrContentBlocked 待遇），chatCompletions 已直接透传原文返回不轮转——
//     该分支只为文档完备，不指望走到换号路径。
//   - ErrImageInvalid → 图片格式/数据无效：请求的问题不是账号的问题（同一 body
//     换任何号都会得到相同的解析错误）。零动作（不冷却/不熔断/不 NoteError、
//     不喂连败），chatCompletions 已直接透传原文返回不轮转。
//   - ErrServer → NoteError：喂单一连续失败计数器 fails + 累计错误 errTotal，
//     达到 breakerThreshold 触发熔断（指数退避）。
//   - ErrModelMissing → 11102/14401「该模型 id 上游不存在」：模型级（换遍全池同一句），
//     零动作（不冷却/不熔断/不 NoteError、不喂连败），chatCompletions 已 fail-fast 透传。
//   - ErrModelBlocked → BlockModelBackoff：(账号, 模型) 11158 负缓存避让（复用 modelCooldowns
//     机制，Until=指数退避 TTL，选号侧 healthyForModel 避开，换到有权限的号仍可成功）。
//   - ErrFallbackModelMissing → 回退路径上的 11102（issue #245）：零动作（不冷却/不熔断/
//     不 NoteError），仍然轮转 —— 失败的是路径不是账号，写成模型级冷却会把整池打穿。
//   - 其他（default：ErrClient/ErrNone）→ 只换号不罚（防雪崩），不喂熔断；ErrClient
//     额外喂连败计数（NoteFailures，issue #114）：未知 4xx 连败 N 次临时出池——
//     「不知道原因的兜底」，与冷却「知道原因的惩罚」并存取更长者不叠加（health
//     或门；带权威分类的错误不喂连败，防重复计罚）。ErrNone 零防御路径不喂。
//
// body 仅在 ErrSoftRate 分支用于识别上游 6004 模型级限流并解析重置时间；model 为请求
// 携带的模型名（触发 6004 时记录以便后续切模型豁免）。uerr 是 ChatStreamContext 返回的
// 分类信封（可携带 RetryAfter，P1-2）；零值/防御路径下为 nil，冷却时长回落既有计算。
//
// 恢复出口：CoolSoft/CoolHard 各自到期自动恢复；熔断按其指数退避截止到期；
// 成功（NoteSuccess）清 fails/熔断；签到解冻（ReenableIfCredits→reviveCoolingLocked）只清冷却，不动熔断。
// upstreamCodeLabel 给「禁用/冷却理由」用的短标签：优先取响应体里的**真实业务码**
// （数字，或 11-128 这种带横线的字符串），取不到再回落到 HTTP 状态。
//
// 不写死具体码是刻意的（issue #201 缺陷 1）：这条分支历史上只见过 11140，于是理由
// 里写死了它；现场实际是 `http 400 + code 11-128`，排障的人拿着 11140 去搜方向全错
// （11140 指向"UA 平台段送错"，而真实原因是渠道校验）。
func upstreamCodeLabel(body string, uerr *upstream.Error) string {
	if code := upstream.CodeOf(body); code != "" {
		if uerr != nil && uerr.Status > 0 {
			return fmt.Sprintf("code %s, http %d", code, uerr.Status)
		}
		return "code " + code
	}
	if uerr != nil && uerr.Status > 0 {
		return fmt.Sprintf("http %d", uerr.Status)
	}
	return "unknown code"
}

// applyErrorPolicyFor 是 applyErrorPolicy 的「带会话代次」版本：两种账号级授权失败
// （12153 会话失效 / 无业务码的纯 401）只在**这次请求用的凭证仍是当前凭证**时才
// 罚号。凭证已经换过（并发续期成功、重登、热重载采纳新凭证）之后才到达的失败属于
// 旧会话——旧逻辑会把它记到新会话头上，表现就是「刚续期又提示登录失效」。
// 其余错误类型与会话身份无关，直接沿用 applyErrorPolicy。
func (h *Handler) applyErrorPolicyFor(acct *auth.Auth, gen auth.SessionGeneration,
	kind upstream.ErrKind, body, model string, uerr *upstream.Error) {
	switch kind {
	case upstream.ErrSessionDead:
		h.cfg.Pool.DisableFor(acct, gen, "12153 session dead")
	case upstream.ErrAuthRejected:
		h.cfg.Pool.NoteAuthFailureFor(acct, gen, "401 auth rejected")
	default:
		h.applyErrorPolicy(acct.UID, kind, body, model, uerr)
	}
}

func (h *Handler) applyErrorPolicy(uid string, kind upstream.ErrKind, body, model string, uerr *upstream.Error) {
	switch kind {
	case upstream.ErrHardCredit:
		// 402 + 余额关键词即积分耗尽：同步冷却到次日 04:00（签到任务 09/21 点恢复），
		// 不需要异步核查（冗余）。立即换号。
		h.cfg.Pool.CooldownUntilTomorrow4AM(uid, "余额不足")
	case upstream.ErrSoftRate:
		// 统一对齐上游重置时间（重构核心）：只要 body 带「将在 … 重置」，无论业务
		// code 是 6004 还是 11140 rate-limiting 等形态，都精确冷却到该墙钟、绝不
		// softStreak 指数堆加。
		//   - 模型级（6004）→ CooldownSoftForModel：写 modelCooldowns[model]，切模型
		//     豁免（既有 issue #31 语义）。
		//   - 账号级（非 6004）→ CooldownSoftRate：写账号级 until，不产生模型豁免
		//     （普通账号级限流不该因切模型绕过）。
		if resetAt, ok := upstream.ParseRateReset(body); ok {
			if upstream.IsModelRateLimit(body) {
				h.cfg.Pool.CooldownSoftForModel(uid, h.cfg.SoftCooldown, resetAt, model, "6004 model rate limit")
				return
			}
			h.cfg.Pool.CooldownSoftRate(uid, h.cfg.SoftCooldown, resetAt, "429 rate limit")
			return
		}
		// P1-2：body 无重置文案但带 Retry-After 头 → 冷却到该时刻（不做指数堆加，
		// 与重置墙钟同一对齐语义）。头优先于「有界退避」，但**低于** body 重置文案
		// （上方已 return）——文案是上游更权威的口径（WAF 403 报告 §2.1：intl CLI
		// 同序，Retry-After 也只在无重置文案时兜底）。
		if uerr != nil && uerr.RetryAfter > 0 {
			h.cfg.Pool.CooldownSoftRate(uid, h.cfg.SoftCooldown, time.Now().Add(uerr.RetryAfter), "429 rate limit (retry-after)")
			return
		}
		// 无重置时间 → 账号级有界退避（soft_rate 基数起、softStreak 翻倍、封顶
		// soft_rate_max）；已在冷却中的兜底探测不翻倍（见 CooldownSoftRate）。
		h.cfg.Pool.CooldownSoftRate(uid, h.cfg.SoftCooldown, time.Time{}, "429 rate limit")
	case upstream.ErrWafBlock:
		// P0-1：WAF 403（无业务信封拦截形态）。软冷却复用 CooldownSoftRate 家族
		// （不新建平行冷却系统）：基数 wafCooldownBase（60s，抖动后落 [45s,75s]）、
		// softStreak 指数升级、封顶 soft_rate_max、冷却中兜底探测不翻倍——全部继承
		// 既有语义。Retry-After 头优先（P1-2，WAF 拦截页可能带该头）。不 Disable。
		if uerr != nil && uerr.RetryAfter > 0 {
			h.cfg.Pool.CooldownSoftRate(uid, jitterDur(wafCooldownBase), time.Now().Add(uerr.RetryAfter), "waf 403 block (retry-after)")
			return
		}
		h.cfg.Pool.CooldownSoftRate(uid, jitterDur(wafCooldownBase), time.Time{}, "waf 403 block")
	case upstream.ErrSessionDead:
		h.cfg.Pool.Disable(uid, "12153 session dead")
	case upstream.ErrUpstreamBusy:
		// 上游容量信号（6020/6021 排队 + 11134 供应商过载），与账号无关：不冷却、
		// 不计数、不禁用。是否继续轮转由调用方按 RetryAfter 有无决定，最终统一映射
		// 为 429 + Retry-After 让客户端等待。
	case upstream.ErrAuthRejected:
		// 纯 401（无 12153、无业务信封）：凭证被上游拒绝，但单次可能是网关抖动
		// 或 token 轮换竞态 —— 不直接 Disable（chat 路径误判一次就是永久杀号），
		// 改走连续计数，达到 sessionDeadThreshold 才禁用。计数器与 12153 共用：
		// 同一账号先后撞到两种形态，本来就说明凭证不会自己好转。
		h.cfg.Pool.NoteAuthFailure(uid, "401 auth rejected")
	case upstream.ErrNotFound:
		// 404 短冷却（软冷却），防雪崩。固定 notFoundCooldown，不随 soft_rate 退避：
		// 偶发路径缺失不是限流信号，不该按限流惩罚升级。
		h.cfg.Pool.Cooldown(uid, pool.CoolSoft, notFoundCooldown, "upstream 404")
	case upstream.ErrAccountFault:
		// 账号级授权/配额故障按 msg 分野（口径与 Classify 的 accountFaultRule 一致）：
		//   - "request illegal"（本机实测是 11-128；历史注释里的 11140 是 403 平台段
		//     错误场景）→ 账号级**授权封禁**：软冷却到期也不会自动恢复（需重新 OAuth
		//     登录），到期后重新选号只会再撞一次同样的答复、白费一次轮换——硬禁用
		//     （Disable），不再参与选号。/status 以 disabled + disabled_reason 呈现。
		//   - "conversation id missing"（同为 11-128）→ 上游**按账号灰度**启用的渠道
		//     校验（issue #193）。出站已补会话头族（session.ConversationIDForHeaders），
		//     仍撞上说明该账号被灰度到了别的口径：按账号级**软冷却**处理 —— 只换号不
		//     禁用（灰度随时可能放开，禁用会让用户白重新登录），但必须把它暂时挪出池子，
		//     否则它留在池里"显示健康、每次被选中都失败"（issue #201 缺陷 2）。
		//   - 14017（trial not activated）→ register 未完成，补完 register 后可能自愈，
		//     **保持软冷却**（禁用会让用户补完 register 后仍无法用）。
		// 三条路径对坏号都立刻换号（同一请求轮转出池），只是后续可恢复性不同。
		// 大小写不敏感（与 Classify 的 marker 匹配同口径）。
		lowerBody := strings.ToLower(body)
		// **渠道校验必须判在「request illegal」之前**（用户报告 2026-10-17）：同一次
		// 渠道校验会随封套给出不同的 msg（`request illegal` / `conversation id missing`
		// / 中文「没通过渠道校验」），而按 msg 分野时 `request illegal` 那条会**硬禁用**
		// 账号 —— 于是被校验到的号在面板上显示「已禁用（需重新登录）」，用户以为凭证
		// 坏了去重扫，扫完还是被禁（凭证从来没问题）。账号本身是好的，禁用是误判。
		// 上游层已先做过换路径兜底（/v2 → /console，见 upstream.chatPaths）；两条都被
		// 拒才走到这里：软冷却让它退出轮换（别被反复选中），但**不清凭证、不标禁用**。
		// 11140 账号风控限制文书（「账号存在异常行为，已被限制使用」/ "unusual activity"）
		// 必须先于 request illegal 判：同一响应常同时带 "request illegal" 与中文风控文书，
		// 两者的禁用理由与对外提示不同（前者写申诉/明确封禁，后者是历史授权风控）。
		if upstream.IsRestricted(body) {
			h.cfg.Pool.Disable(uid, "account banned by upstream ("+
				upstreamCodeLabel(body, uerr)+
				", 账号存在异常行为/已被限制使用, appeal required, re-login ineffective)")
			return
		}
		if strings.Contains(lowerBody, "request illegal") {
			// 11-128 渠道校验也会带 "request illegal"：请求级可自愈拦截，只软冷却该号
			// （密码/凭证本身有效），绝不能硬禁用。
			if upstream.HasCodeMarker(body, "11-128") {
				h.cfg.Pool.CooldownSoftRate(uid, h.cfg.SoftCooldown, time.Time{},
					"channel verification blocked ("+upstreamCodeLabel(body, uerr)+" request illegal)")
				return
			}
			// 理由里带**响应自己的码**（issue #201 缺陷 1：此前写死 11140，而真实响应
			// 是 http 400 + code 11-128 —— 按 11140 去搜会把排障方向带偏）。
			h.cfg.Pool.Disable(uid, fmt.Sprintf(
				"account banned by upstream (request illegal, %s), re-login required",
				upstreamCodeLabel(body, uerr),
			))
			return
		}
		if upstream.IsChannelCheck(body) {
			// chatCompletions 已直接透传；防御调用同样不硬禁用。
			h.cfg.Pool.CooldownSoftRate(uid, h.cfg.SoftCooldown, time.Time{},
				"channel check ("+upstreamCodeLabel(body, uerr)+")")
			return
		}
		if strings.Contains(lowerBody, "conversation id missing") {
			h.cfg.Pool.Cooldown(uid, pool.CoolSoft, h.cfg.SoftCooldown,
				"channel check (conversation id missing, "+upstreamCodeLabel(body, uerr)+")")
			return
		}
		h.cfg.Pool.Cooldown(uid, pool.CoolSoft, h.cfg.SoftCooldown, "account fault (14017)")
	case upstream.ErrServer:
		// 5xx 上游故障：Classify 已把 ≥500 判为 ErrServer，在此喂熔断计数（不再手写 status>=500）。
		h.cfg.Pool.NoteError(uid)
	case upstream.ErrContentBlocked:
		// 内容策略拦截：内容问题非账号问题，不罚账号（无冷却/熔断/NoteError）。
		// passthrough 首遇由 chatCompletions 内降级重试处理；最终仍拦则回 400
		// content_blocked（防火墙文案），不再轮转、不暴露账号/冷却/错误码。
	case upstream.ErrEmptyMessage:
		// 11151 空消息：请求的问题（同 body 换号结果不变），零动作 —— 不冷却/不熔断/
		// 不 NoteError，由 chatCompletions 的 fail-fast 分支直接 400 透传（issue #203）。
	case upstream.ErrPromptTooLong:
		// 11115「prompt is too long」：请求的问题不是账号的问题（同一 body 换任何
		// 号都超限）。零动作（不冷却/不熔断/不 NoteError，同 ErrContentBlocked
		// 待遇），chatCompletions 已直接透传原文返回不轮转——该分支只为文档完备，
		// 不指望走到换号路径。
	case upstream.ErrImageInvalid:
		// 图片格式/数据无效：请求的问题不是账号的问题（同一 body 换任何号都会
		// 得到相同解析错误）。零动作，chatCompletions 已 fail-fast 透传。
	case upstream.ErrUnsupportedContent:
		// 11101 unsupported content type（input_audio / video 等）：同样是请求内容
		// 决定的错误（issue #530）。零动作，chatCompletions 已 fail-fast 透传。
	case upstream.ErrBadParams:
		// 请求体解析失败（400 + Unmarshal chat params failed / 11101）：发给上游的 body
		// 有问题（网关截断已由 413 消灭，剩余为客户端畸形 JSON）。换了账号照样 400，
		// 不罚账号（无冷却/熔断/NoteError，同 ErrContentBlocked 待遇）；但**仍然轮转**
		// ——不同账号可能有不同的模型权限，值得换号再试一次。
	case upstream.ErrFallbackModelMissing:
		// 回退路径（/console）报的 11102（issue #245）：只说明「这条路径没有这个模型」，
		// 不是「该账号缺这个模型」。零动作（不冷却/不熔断/不 NoteError），仍然轮转 ——
		// 换个号可能压根不需要回退（渠道校验与账号灰度有关），而写成模型级冷却会让
		// 十几个号轮一圈就把整池打满，对外变成 503 no_healthy_account。
	case upstream.ErrModelMissing:
		// 11102/14401「该模型 id 在上游不存在」：模型级而非账号级——换遍全池是同一句
		// （issue #280 实测三号一字不差），轮转只会白打号、并把该号该模型刷进负缓存。
		// 零动作（不冷却/不熔断/不 NoteError/不喂连败），终止轮转与 400 透传原文由
		// chatCompletions 的请求级分支负责。
	case upstream.ErrModelBlocked:
		// 11158「该账号类型无权使用该模型」（不是 11102——那个走上面的请求级分支）：
		// (账号, 模型) 负缓存避让。复用 modelCooldowns 机制（与 6004 同域），写
		// modelCooldowns[model]，Until 为指数退避 TTL（2m 起、封顶 10m）。选号侧
		// healthyForModel 对该账号自动避开该模型；立即换号（本轮 continue）——换到有
		// 权限的账号（如 Pro 号）真能成功，故这里保留轮转。
		// reason 用独立前缀（11158），/status 台账与日志才分得清两种拒绝。
		h.cfg.Pool.BlockModelBackoff(uid, model, upstream.ModelBlockReasonFor(body))
	default:
		// 其余（ErrClient/ErrNone）：只换号不罚（防雪崩），不喂熔断。
		// ErrClient（未知 4xx）喂连败计数（issue #114）：连续 N 次该形态失败 →
		// 账号临时出池（NoteFailures 达阈降权），单次/偶发不罚（不误伤）。ErrNone
		// 到这里属防御路径（status>=400 但分类成功），语义不明不喂。
		if kind == upstream.ErrClient {
			h.cfg.Pool.NoteFailures(uid)
		}
	}
}

// ---------------------------------------------------------------------------
// helpers
// ---------------------------------------------------------------------------

func writeJSON(w http.ResponseWriter, status int, v any) {
	raw, _ := json.Marshal(v)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_, _ = w.Write(raw)
}

func writeOpenAIError(w http.ResponseWriter, status int, code, msg string) {
	if k, ok := w.(*sseCommitWriter); ok && k.Committed() {
		k.writeErrorFrame(status, "api_error", code, msg, "")
		return
	}
	writeJSON(w, status, map[string]any{
		"error": map[string]any{
			"message": msg,
			"type":    "api_error",
			"code":    code,
		},
	})
}

// writeOpenAIErrorHint 同 writeOpenAIError，另在 error 对象上附加
// error.gateway_hint（hint 为空串时不带字段——未覆盖形态不编造）。
// message 仍是上游原文透传（hint 只做并列补充，绝不替换/包装 message）。
func writeOpenAIErrorHint(w http.ResponseWriter, status int, code, msg, hint string) {
	if k, ok := w.(*sseCommitWriter); ok && k.Committed() {
		k.writeErrorFrame(status, "api_error", code, msg, hint)
		return
	}
	if hint == "" {
		writeOpenAIError(w, status, code, msg)
		return
	}
	writeJSON(w, status, map[string]any{
		"error": map[string]any{
			"message":      msg,
			"type":         "api_error",
			"code":         code,
			"gateway_hint": hint,
		},
	})
}

// hasImagePart 报告聊天请求体是否携带多模态 image_url part（OpenAI 兼容形态
// messages[].content[] {type:"image_url"}）。畸形/其他形态一律 false（hint 侧
// 宁缺勿滥：判不出带图就不给「模型不支持图片」指向）。
func hasImagePart(body []byte) bool {
	var peek struct {
		Messages []struct {
			Content []struct {
				Type string `json:"type"`
			} `json:"content"`
		} `json:"messages"`
	}
	if json.Unmarshal(body, &peek) != nil {
		return false
	}
	for _, m := range peek.Messages {
		for _, p := range m.Content {
			if p.Type == "image_url" {
				return true
			}
		}
	}
	return false
}

// hintContext 组装 chatCompletions 的 gateway_hint 判定上下文：请求裸模型名 +
// 是否带图 + 模型目录 supports_images 声明（目录未收录 → ModelInCatalog=false，
// 不做「不支持」判定，防查不到误判）。仅错误路径调用（成功请求零开销）。
//
// 目录查询只读既有缓存快照（cachedModelsSnapshot），**不触发上游拉取**：错误路径
// 加一次 FetchModels 网络调用既拖慢错误响应、又污染上游调用语义（错误风暴时放大
// 请求量——与 WAF IP fail-fast 的「不放大请求量」哲学相悖）。缓存冷（最近 1h 未
// 拉过）→ ModelInCatalog=false，11133 退中性 hint（宁缺勿滥，不编造能力事实）。
func (h *Handler) hintContext(bareModel string, hasImage bool) upstream.HintContext {
	ctx := upstream.HintContext{Model: bareModel, HasImage: hasImage}
	if bareModel == "" {
		return ctx
	}
	for _, mi := range cachedModelsSnapshot() {
		if mi.ID == bareModel {
			ctx.ModelInCatalog = true
			ctx.ModelSupportsImages = mi.SupportsImages
			return ctx
		}
	}
	return ctx
}

// cachedModelsSnapshot 只读模型目录缓存（TTL 内快照）；缓存冷/空 → nil。
// 不发起任何上游调用（与 fetchDynamicModels 的差异点，见 hintContext 注释）。
func cachedModelsSnapshot() []upstream.ModelInfo {
	dynamicModelsCache.RLock()
	defer dynamicModelsCache.RUnlock()
	if len(dynamicModelsCache.ids) == 0 || time.Since(dynamicModelsCache.fetched) >= dynamicModelsTTL {
		return nil
	}
	return dynamicModelsCache.ids
}

// hintOf 末端错误透传的统一 hint 入口：kind + 上游原文 + 请求上下文 →
// gateway_hint 文案（upstream.GatewayHint 单一事实来源）。uerr 为 nil 时回落
// body 原文判定（防御路径）。transport 层错误（lastErr 非 *upstream.Error 且
// 上游没回 body）→ 无 hint（不编造）。
func (h *Handler) hintOf(kind upstream.ErrKind, body, bareModel string, hasImage bool, uerr *upstream.Error) string {
	msg := body
	if uerr != nil && uerr.Msg != "" {
		msg = uerr.Msg
	}
	return upstream.GatewayHint(kind, msg, h.hintContext(bareModel, hasImage))
}

// balanceRefresh 手动触发一次全池余额刷新（POST /v1/balance/refresh）。
//
// 上游 credits 只在签到定时任务里刷新，两次签到之间 /status 的余额是旧值。
// 本端点复用 scheduler.RefreshBalances()：只查余额、不签到、不改 token。
func (h *Handler) balanceRefresh(w http.ResponseWriter, r *http.Request) {
	if h.cfg.Scheduler == nil {
		writeJSON(w, http.StatusServiceUnavailable, map[string]any{
			"error": map[string]any{"message": "余额刷新未启用", "type": "api_error"},
		})
		return
	}
	outcomes := h.cfg.Scheduler.RefreshBalances()
	okN := 0
	for _, oc := range outcomes {
		if oc.Error == "" {
			okN++
		}
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"total":     len(outcomes),
		"succeeded": okN,
		"accounts":  outcomes,
	})
}
