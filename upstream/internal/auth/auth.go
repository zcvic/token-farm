// Package auth 解析 WorkBuddy auth 文件（嵌套形/扁平形双形态），
// 提供 refresh 后的原子写回。
package auth

import (
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"log"
	"math"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"workbuddy2api/internal/logfmt"
	"workbuddy2api/internal/safefile"
)

// Auth 是归一化后的账号凭证（来源可以是插件 OAuth 嵌套形或手写扁平形）。
type Auth struct {
	// mu 串行化 RefreshToken 写与 SaveAtomic 读，防止并发写回半更新 token。
	mu sync.Mutex

	AccessToken  string
	RefreshToken string
	ExpiresAt    int64 // Unix 秒
	Domain       string
	// realm 账号域（"cn" / "global"），落盘于 auth.realm（嵌套形）或顶层 realm（扁平形）。
	// 空 = 缺省：Realm() 按 domain 后缀回落，最终恒非空。
	//
	// 命名注记：Go 不允许字段与方法同名，持久化字段用未导出 realm，计算访问器用
	// 导出的 Realm()（跨包调用全部走方法）。Parse/SaveAtomic/login 在包内读写字段。
	realm        string
	UID          string
	EnterpriseID string
	Nickname     string
	FilePath     string // 来源文件；refresh 后原子写回此处

	// ProxyName 账号级出口线路**名**（不是地址），来源 auth 文件顶层 `proxy` 字段，
	// 由面板的「出口线路」功能写入；线路名 → 代理地址的映射在上游 config.json 的
	// `proxies` 里。空 = 跟随进程级代理（WB_HTTP_PROXY / 环境变量）。
	//
	// 为什么存在这个字段：面板早就能给账号绑线路，但上游此前完全不读它 —— 于是
	// 「每个号一条出口」只是界面上看起来生效，真正的对话流量还是全池共用宿主出口
	// （多号同 IP 容易被平台关联）。现在上游按它选 transport（见 upstream.TransportFor）。
	ProxyName string
	// DeviceToken 设备风控 Token（X-Device-Token 头），来源 auth 文件的 device_token 键。
	// 缺省为空 = 不注入该头（容器内无桌面端 Turing SDK 的常见部署）。
	// 手写扁平形 auth 文件可直接写 "device_token": "..."；插件 OAuth 嵌套形
	// 顶层 device_token 也会被解析（与桌面端共用状态文件的部署方式）。
	DeviceToken string

	// Weight 账号级手写权重（issue #187），来源 auth 文件顶层 `weight` 字段，
	// 由面板的「权重」写入。0 = 未设置（等价 1.0）。
	//
	// 语义是**乘数**而非优先级：选号本来就按「余额 + 快过期占比 + 闲置时长」
	// 三因子加权随机（见 pool.weightOf），这里把结果再乘上该值 —— 权重 3 表示
	// 同等条件下被抽中的机会约为默认的 3 倍。之所以不做成「权重高的恒定优先」：
	// 那会让低权重的号一直闲置，积分用不完就过期（正是 #187 另一半诉求要避免的）。
	// 硬门槛（冷却 / 熔断 / 禁用 / 在途占满）与成本分层不受本字段影响。
	Weight float64

	// SkipTasks 账号级「只转发、不跑定时任务」开关（issue #437），来源 auth 文件
	// 顶层 `skip_tasks`。true 时账号仍在池里、照常参与选号转发，但 scheduler 的
	// 签到 / 保活 / 旅行 / 活跃 / 开学季 / 夜猫子等任务逐号跳过它。
	//
	// 为什么需要：企业账号没有个人成长体系，签到端点恒返回 400 code=10001；
	// 面板的「临时停用」会把账号摘出池子、连转发也停掉，不满足「只是别跑任务」。
	// 本字段只在 Parse 时写入、之后不变（热加载整体替换 *Auth），读侧无需加锁。
	SkipTasks bool

	// expiresAtMillis 来源文件的 expiresAt 是**毫秒**（官方 CLI / 桌面端口径）。
	// 内存里统一按秒，写回时换回毫秒 —— 否则刷新一次就把用户那份官方凭据改成
	// 「公元 58800 年」，桌面端读回去直接当成永不过期。只在 Parse 里置位。
	expiresAtMillis bool
}

// 手写权重的取值区间：低于 MinWeight 等于「几乎不用」（但仍留一丝机会，与
// pickWeighted 的权重保底 ≥1 同口径），高于 MaxWeight 没有实际意义。
const (
	MinWeight = 0.1
	MaxWeight = 100.0
)

// PickWeight 返回用于选号的权重乘数：未设置（0）或非法值给 1，合法值钳制在
// [MinWeight, MaxWeight]。选号侧只读本方法、不直读字段 —— 钳制口径只有一处，
// 否则「文件里写了 1e9」这种输入会把选号直接压成一号独大。
func (a *Auth) PickWeight() float64 {
	w := a.Weight
	if math.IsNaN(w) || math.IsInf(w, 0) || w <= 0 {
		return 1
	}
	if w < MinWeight {
		return MinWeight
	}
	if w > MaxWeight {
		return MaxWeight
	}
	return w
}

// sanitizeWeight 解析期清洗：非有限值与负数一律当「未设置」（0）。合法但越界的
// 值**保留原样**，由 PickWeight 在选号时钳制 —— 面板靠原值回显「用户填了什么」，
// 这里改写会让界面显示与文件内容不一致。手改坏的值打一行 WARN，否则「权重没生效」
// 会变成没有线索的悬案。
func sanitizeWeight(w float64) float64 {
	if math.IsNaN(w) || math.IsInf(w, 0) || w < 0 {
		log.Printf("WARN: [auth] 忽略非法的 weight=%v（按未设置处理，应为 %v..%v）",
			w, MinWeight, MaxWeight)
		return 0
	}
	return w
}

// persistedExpiresAt 写回磁盘用的 expiresAt：来源是毫秒的文件仍写毫秒。
//
// 为什么必须跟随来源单位：官方桌面端 / CLI 的凭据文件里 expiresAt 是毫秒，
// 刷一次 token 后按秒写回等于把它的到期时间缩到 1970 年代（或者反过来放大到
// 公元 58800 年），桌面端随后要么立刻判定过期、要么永不刷新。内存统一用秒，
// 只在落盘这一处换算回去。
//
// 调用方持 a.mu（SaveAtomic 在锁内调用它）。
func (a *Auth) persistedExpiresAt() int64 {
	if a.expiresAtMillis && a.ExpiresAt > 0 {
		return a.ExpiresAt * 1000
	}
	return a.ExpiresAt
}

// Lock 供同进程内其他包（upstream.RefreshToken）在改写 Auth 字段期间加锁。
func (a *Auth) Lock() { a.mu.Lock() }

// Unlock 释放 a.Lock 获取的锁。
func (a *Auth) Unlock() { a.mu.Unlock() }

// AccessTokenValue 加锁读取 AccessToken（出站请求头一律经此取值，勿直读字段）。
//
// 为什么必须加锁：RefreshToken 在 a.mu 内改写 AccessToken/RefreshToken/Domain/ExpiresAt
// （client.go「第 2 段（锁内）：校验快照一致后写回」），而所有出站请求头构造
// （ChatHeaders / BillingHeaders / fetchEnterpriseModels / fetchV3Models /
// global_models）与调度器的 token 检查都在锁外直读这些字段。生产上两侧真会并发：
// Scheduler.RunKeepaliveNow 定时对**每个**非禁用账号刷新（与是否有在途请求无关），
// 而 handler 正基于**同一个** *auth.Auth 指针构造请求头（Pool.AuthByUID/List 返回的
// 就是池内同一个对象）。无同步直读构成数据竞争，go test -race 实证：
//
//	WARNING: DATA RACE
//	Write at ... by goroutine:
//	  (*Client).RefreshToken()  internal/upstream/client.go:929
//	Previous read at ... by goroutine:
//	  (*Client).ChatHeaders()   internal/upstream/headers.go:224
//
// （回归测试 upstream.TestChatHeadersRacesRefreshToken）。
func (a *Auth) AccessTokenValue() string {
	if a == nil {
		return ""
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.AccessToken
}

// DomainValue 加锁读取 Domain（同 AccessTokenValue：RefreshToken 在锁内改写它）。
func (a *Auth) DomainValue() string {
	if a == nil {
		return ""
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.Domain
}

// FilePathValue 加锁读取来源文件路径。
//
// FilePath 原先只在 LoadDir 解析后写一次、之后只读，所以各处直接读字段；但
// AdoptNewer 现在会在运行期把它补/换到胜出文件上（state.json 恢复的占位凭证需要
// 拿到写回目标），热重载 goroutine 与调度器/开学季任务读取同一条目时会构成数据竞争。
// 读侧（authLastWrite、school 的账号文件名）一律经此取值，勿直读字段。
func (a *Auth) FilePathValue() string {
	if a == nil {
		return ""
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.FilePath
}

// RefreshTokenValue 加锁读取 RefreshToken（同 AccessTokenValue：RefreshToken 在锁内
// 改写它）。调度器的「有无凭证」前置守卫（checkin/keepalive/travel 的
// `a.RefreshToken == ""`）必须经此取值，勿直读字段。
//
// 与 #125 修的 AccessToken/Domain 属同一类：守卫是纯读、刷新是纯写，二者无同步即
// 构成数据竞争（RefreshToken 写回在 client.go「第 2 段（锁内）」的 `if tok.RefreshToken
// != ""` 分支）。go test -race 实证（回归测试 scheduler.TestKeepaliveGuardRacesRefreshToken）：
//
//	WARNING: DATA RACE
//	Read at ... by goroutine:
//	  (*Scheduler).RunKeepaliveNow()  internal/scheduler/scheduler.go:654
//	Previous write at ... by goroutine:
//	  (*Client).RefreshToken()        internal/upstream/client.go:931
func (a *Auth) RefreshTokenValue() string {
	if a == nil {
		return ""
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.RefreshToken
}

// ExpiresAtValue 加锁读取 ExpiresAt（Unix 秒；<=0 表示到期未知）。
//
// 与 AccessTokenValue / DomainValue / RefreshTokenValue 同族（#125）：RefreshToken 在
// a.mu 内写回 ExpiresAt，调度器（keepalive 的到期 / 未知到期判定）与刷新并发，锁外
// 直读即构成数据竞争。判「到期未知」也必须走这里 —— NeedsRefresh 对 ExpiresAt<=0
// 恒真，调用方要先区分「未知」与「已过期」才能给出不同的刷新节奏。
func (a *Auth) ExpiresAtValue() int64 {
	if a == nil {
		return 0
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.ExpiresAt
}

// globalEnabled 全局开关：global realm 是否路由（D5 双保险）。
// 默认开启（与 config global.enabled 缺省 true 一致）：Realm() 正常按显式 realm/
// domain 判定 global/cn。显式 SetGlobalEnabled(false)（config "enabled": false）关闭
// → 逃生门：纯 CN 部署，即便 auth 文件写了 realm=global 或 domain 为 .workbuddy.ai
// 也恒判 cn——「关了才锁死」的单一闸口集中收敛在 Realm()/IsGlobal() 里。
var globalEnabled atomic.Bool

func init() { globalEnabled.Store(true) }

// SetGlobalEnabled 注入 global realm 路由开关（false = 锁死纯 CN，逃生门）。
func SetGlobalEnabled(enabled bool) { globalEnabled.Store(enabled) }

// Realm 返回账号的归一化域：显式 Realm=="global" 或 domain 后缀 .workbuddy.ai → "global"，
// 否则 "cn"。显式 global 优先于 domain 回落（D1）。
// 全局开关 SetGlobalEnabled(false) 时恒 "cn"（逃生门：纯 CN 锁定，不影响默认行为）。
// 空 realm + 空 domain → "cn"（老 CN 凭证零回归）。
func (a *Auth) Realm() string {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.realmLocked()
}

// realmLocked Realm 的无锁内部实现：仅限**已持 a.mu** 的调用方使用（sync.Mutex 不可重入，
// 锁内再调 Realm() 会自锁）。realm 由 BackfillRealm 改写、Domain 由 RefreshToken 在锁内
// 改写，故读取必须与写方同锁（理由见 AccessTokenValue 注释）。
func (a *Auth) realmLocked() string {
	if !globalEnabled.Load() {
		return "cn"
	}
	if strings.TrimSpace(a.realm) == "global" || isGlobalDomain(a.Domain) {
		return "global"
	}
	return "cn"
}

// ResolveRealm 归一化 realm（cn/global）：显式非空优先，否则按原始 domain 推断
// （isGlobalDomain）。不受逃生门影响（逃生门是路由锁，不应影响标识判定）；
// domain 也为空 → "cn"（老 CN 凭证零回归）。
func ResolveRealm(explicit, domain string) string {
	if r := strings.TrimSpace(explicit); r != "" {
		return r
	}
	if isGlobalDomain(domain) {
		return "global"
	}
	return "cn"
}

// BackfillRealm 为缺省 realm 标识的账号持久化补标识：a.realm 为空时按「原始 domain 推断」
// 写回（cn/global），返回 (是否有变更, 归一化后的 realm)。已有标识不动（幂等）。
//
// 注意用 isGlobalDomain(a.Domain) 直接推断，而非 Realm()——Realm() 在逃生门
// （SetGlobalEnabled(false)）下恒降级 cn，把 global 账号写死成 cn 会永久污染凭证
// （逃生门是纯 CN 部署的临时锁，不应改写落盘数据）。domain 也为空时写 "cn"（老 CN 凭证）。
func (a *Auth) BackfillRealm() (bool, string) {
	a.mu.Lock()
	defer a.mu.Unlock()
	if strings.TrimSpace(a.realm) != "" {
		return false, a.realm
	}
	r := ResolveRealm("", a.Domain)
	a.realm = r
	return true, r
}

// RealmStored 直读持久化的 realm 标识（可能为空 = 未 backfill 的旧文件，Realm() 会 fallback）。
func (a *Auth) RealmStored() string {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.realm
}

// IsGlobal 报告账号是否属于 global realm（= Realm() == "global"）。
func (a *Auth) IsGlobal() bool { return a.Realm() == "global" }

// isGlobalDomain 判定 domain 是否指向 www.workbuddy.ai 家族。
// 同时接受裸域 workbuddy.ai 与任意子域（HasSuffix("www.workbuddy.ai") 或裸域本身）。
func isGlobalDomain(d string) bool {
	d = strings.ToLower(strings.TrimSpace(d))
	return d == "workbuddy.ai" || strings.HasSuffix(d, ".workbuddy.ai")
}

// NeedsRefresh 报告 token 是否将在 within 内过期（或已过期/无 expiry）。
func (a *Auth) NeedsRefresh(within time.Duration) bool {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.ExpiresAt <= 0 {
		return true
	}
	return time.Now().Add(within).Unix() >= a.ExpiresAt
}

// Parse 兼容两种磁盘形态：
//
//	嵌套形 {"auth":{...},"account":{...}}  （插件 OAuth 输出）
//	扁平形 {"accessToken":...,"uid":...}   （手写/旧版）
func Parse(raw []byte) (*Auth, error) {
	if len(raw) == 0 {
		return nil, fmt.Errorf("empty auth storage")
	}
	var probe map[string]json.RawMessage
	if err := json.Unmarshal(raw, &probe); err != nil {
		return nil, fmt.Errorf("storage_parse_error: %w", err)
	}
	var a Auth
	if _, nested := probe["auth"]; nested {
		var n struct {
			Auth struct {
				AccessToken  string `json:"accessToken"`
				RefreshToken string `json:"refreshToken"`
				ExpiresAt    int64  `json:"expiresAt"`
				Domain       string `json:"domain"`
				Realm        string `json:"realm"`
			} `json:"auth"`
			Account struct {
				UID          string `json:"uid"`
				EnterpriseID string `json:"enterpriseId"`
				Nickname     string `json:"nickname"`
			} `json:"account"`
			// DeviceToken 顶层 device_token（嵌套形与扁平形共用）。
			// 放在 auth 段之外，手写时无需嵌进 auth 对象，降低配置门槛。
			DeviceToken string `json:"device_token"`
			// Proxy 顶层 proxy（线路名，面板写入；见 Auth.ProxyName）。
			Proxy string `json:"proxy"`
			// Weight 顶层 weight（手写权重，面板写入；见 Auth.Weight）。
			Weight float64 `json:"weight"`
			// SkipTasks 顶层 skip_tasks（不参与定时任务，面板写入；见 Auth.SkipTasks）。
			SkipTasks bool `json:"skip_tasks"`
		}
		if err := json.Unmarshal(raw, &n); err != nil {
			return nil, fmt.Errorf("storage_parse_error: %w", err)
		}
		a = Auth{
			AccessToken:  n.Auth.AccessToken,
			RefreshToken: n.Auth.RefreshToken,
			ExpiresAt:    n.Auth.ExpiresAt,
			Domain:       n.Auth.Domain,
			realm:        n.Auth.Realm,
			UID:          n.Account.UID,
			EnterpriseID: n.Account.EnterpriseID,
			Nickname:     n.Account.Nickname,
			DeviceToken:  n.DeviceToken,
			ProxyName:    strings.TrimSpace(n.Proxy),
			Weight:       sanitizeWeight(n.Weight),
			SkipTasks:    n.SkipTasks,
		}
	} else {
		var f struct {
			AccessToken  string `json:"accessToken"`
			RefreshToken string `json:"refreshToken"`
			ExpiresAt    int64  `json:"expiresAt"`
			Domain       string `json:"domain"`
			Realm        string `json:"realm"`
			UID          string `json:"uid"`
			EnterpriseID string `json:"enterpriseId"`
			Nickname     string `json:"nickname"`
			DeviceToken  string `json:"device_token"`
			Proxy        string `json:"proxy"`

			// Weight 顶层 weight（与 proxy 同层级，面板写入；见 Auth.Weight）。
			// 单独成组（上方空行）是为了不改动既有字段的对齐 —— 补丁切片只描述
			// 自己的增量，gofmt 顺手重排别人的行会让前一个补丁的「已应用」判定失效。
			Weight float64 `json:"weight"`
			// SkipTasks 顶层 skip_tasks（不参与定时任务，面板写入；见 Auth.SkipTasks）。
			SkipTasks bool `json:"skip_tasks"`
		}
		if err := json.Unmarshal(raw, &f); err != nil {
			return nil, fmt.Errorf("storage_parse_error: %w", err)
		}
		a = Auth{
			AccessToken:  f.AccessToken,
			RefreshToken: f.RefreshToken,
			ExpiresAt:    f.ExpiresAt,
			Domain:       f.Domain,
			realm:        f.Realm,
			UID:          f.UID,
			EnterpriseID: f.EnterpriseID,
			Nickname:     f.Nickname,
			DeviceToken:  f.DeviceToken,
			ProxyName:    strings.TrimSpace(f.Proxy),
			Weight:       sanitizeWeight(f.Weight),
			SkipTasks:    f.SkipTasks,
		}
	}
	if strings.TrimSpace(a.AccessToken) == "" {
		return nil, fmt.Errorf("parse_error: missing accessToken")
	}
	// 官方 CodeBuddy CLI 的凭据文件写的是**毫秒**（实测 1795254516410），而插件
	// OAuth 与面板落盘的是**秒**。不归一的话到期时间落到公元 58800 年 →
	// NeedsRefresh 恒 false → token 永不刷新 → 到期后账号静默 401（表现为
	// 「用了一个月突然全部失效」）。导入官方凭据是本仓支持的用法，所以必须在
	// 解析入口归一，而不是让使用者手改文件。
	//
	// 阈值取 1e11：作为秒已是公元 5138 年（真实凭证不可能），作为毫秒是 1973 年
	// （毫秒制当前值 ~1.8e12 远在其上）。两个口径都不会误判。
	const expiresAtMillisThreshold = 100_000_000_000
	if a.ExpiresAt > expiresAtMillisThreshold {
		a.ExpiresAt /= 1000
		a.expiresAtMillis = true
	}
	return &a, nil
}

// SaveAtomic 以嵌套形原子写回 FilePath（tmp + rename），保持嵌套形（插件可读）格式。
// 全程持 a.mu：防止与 RefreshToken 修改 token 字段并发，杜绝写回半更新。
// 防御：accessToken 为空时拒绝写回，避免误用空凭证覆盖有效文件。
func (a *Auth) SaveAtomic() error {
	a.mu.Lock()
	defer a.mu.Unlock()
	if strings.TrimSpace(a.AccessToken) == "" {
		return fmt.Errorf("save refused: empty accessToken (uid=%s)", a.UID)
	}
	if a.FilePath == "" {
		return fmt.Errorf("no FilePath set")
	}
	doc := map[string]any{
		"auth": map[string]any{
			"accessToken":  a.AccessToken,
			"refreshToken": a.RefreshToken,
			"expiresAt":    a.persistedExpiresAt(),
			"domain":       a.Domain,
			"realm":        a.realm,
		},
		"account": map[string]any{
			"uid":          a.UID,
			"enterpriseId": a.EnterpriseID,
			"nickname":     a.Nickname,
		},
	}
	// DeviceToken 非空才写回顶层 device_token：避免在无该字段的旧文件里引入空键
	// （保持与插件 OAuth 输出形状一致，插件读取忽略未知键）。
	if a.DeviceToken != "" {
		doc["device_token"] = a.DeviceToken
	}
	// ProxyName 同理非空才写回：**刷新 token 会整份重建文件**，不保留就等于把面板
	// 绑好的出口线路静默解绑（出口随之改变，而这类变化没人会发现）。空值不写，
	// 避免在没绑线路的文件里引入空键。
	if a.ProxyName != "" {
		doc["proxy"] = a.ProxyName
	}
	// Weight 同理只在非零时写回（issue #187）：刷新 token 会整份重建文件，
	// 不保留等于把用户设的权重静默清零。0 = 未设置，不写键（面板把 1 当默认，
	// 手改过的文件也不会因此多出 weight: 1 这种噪音）。
	if a.Weight != 0 {
		doc["weight"] = a.Weight
	}
	// SkipTasks 只在 true 时写回：false / 缺省不落键，老文件不会被加上噪音键。
	// 刷新 token 会整份重建文件，不保留就等于把「不参与定时任务」静默清掉
	// （企业账号随即又开始在签到上白打 400/10001）。
	if a.SkipTasks {
		doc["skip_tasks"] = true
	}
	raw, err := json.MarshalIndent(doc, "", "  ")
	if err != nil {
		return err
	}
	// WriteKeep 而非 tmp+rename：auth 文件被读坏时 LoadDir 会静默跳过该号（等于凭空
	// 消失），随后 SyncToDir 把池里对应 uid delete 并立刻落盘，把「坏」固化成定局。
	// .bak 是唯一退路；fsync 保证掉电后文件内容不会只留长度正确的全 0 块。
	return safefile.WriteKeep(a.FilePath, raw, 0o600)
}

// AdoptNewer 用 src（同一账号从磁盘新读出的凭证）原地更新 a，返回是否有改动。
//
// 为什么原地改而不是换指针：池里的 *Auth 被在途请求与令牌刷新共享，刷新在 a.mu 内
// 原地写新令牌。热重载若把条目换成从文件读出的新对象，有两种坏结果：扫描早于刷新
// 写回时，新对象带的是已被轮换作废的 refresh token；刷新还在旧对象上进行时，结果
// 写进了没人再用的对象。
//
// 分工：非令牌字段（昵称 / 企业号 / 出口线路 / 权重）以内盘为准、随时跟上——面板改
// 这些正是靠写文件 + 热重载生效；令牌字段只在磁盘上的**确实更新**时覆盖（过期时刻
// 更晚，典型为外部重新登录），过期时刻都为 0 的静态 API Key 以令牌不同为准。
func (a *Auth) AdoptNewer(src *Auth) bool {
	if a == src {
		return false
	}
	src.mu.Lock()
	in := Auth{
		AccessToken: src.AccessToken, RefreshToken: src.RefreshToken, ExpiresAt: src.ExpiresAt,
		Domain: src.Domain, realm: src.realm, EnterpriseID: src.EnterpriseID,
		Nickname: src.Nickname, ProxyName: src.ProxyName, DeviceToken: src.DeviceToken,
		Weight: src.Weight, expiresAtMillis: src.expiresAtMillis,
		SkipTasks: src.SkipTasks,
		FilePath:  src.FilePath,
	}
	src.mu.Unlock()

	a.mu.Lock()
	defer a.mu.Unlock()
	changed := false
	if a.EnterpriseID != in.EnterpriseID {
		a.EnterpriseID = in.EnterpriseID
		changed = true
	}
	if a.Nickname != in.Nickname {
		a.Nickname = in.Nickname
		changed = true
	}
	if a.ProxyName != in.ProxyName {
		a.ProxyName = in.ProxyName
		changed = true
	}
	if a.Weight != in.Weight {
		a.Weight = in.Weight
		changed = true
	}
	if a.SkipTasks != in.SkipTasks {
		a.SkipTasks = in.SkipTasks
		changed = true
	}
	// 来源文件路径必须跟上：池启动时先用 state.json 建**占位凭证**（FilePath 为空），
	// 随后 SyncToDir 用磁盘读出的完整凭证 AdoptNewer 进来。不补 FilePath 的话，
	// 这类「重启后从 state.json 恢复」的账号会一直报 no FilePath set（auth.go
	// SaveAtomic），刷新成功的新令牌落不了盘——磁盘留着旧 refresh token，上游轮换后
	// 下次重启该号直接刷新失败。空 src（纯内存构造）不回填，避免把有效路径清掉。
	//
	// 覆盖而非仅补空：同一 uid 出现在多个文件时 LoadAuthFiles 按 mtime 升序、
	// 后载入者胜出，令牌与路径必须指向同一个胜出文件；只补空会让写入落到落败的旧文件，
	// 文件 mtime 反而前移，下一轮胜负翻转。
	if in.FilePath != "" && a.FilePath != in.FilePath {
		a.FilePath = in.FilePath
		changed = true
	}
	if in.AccessToken == "" || in.AccessToken == a.AccessToken {
		return changed
	}
	// 过期时刻必须严格更晚才采纳；都为 0（静态 API Key）时以令牌不同为准。
	if in.ExpiresAt <= a.ExpiresAt && !(in.ExpiresAt == 0 && a.ExpiresAt == 0) {
		return changed
	}
	a.AccessToken, a.RefreshToken, a.ExpiresAt = in.AccessToken, in.RefreshToken, in.ExpiresAt
	a.Domain, a.realm, a.DeviceToken = in.Domain, in.realm, in.DeviceToken
	// 单位标志跟着新凭证走：磁盘上那份若改成毫秒制（用户换成官方 CLI 凭据），
	// 后续刷新必须继续按毫秒写回，否则文件又被写回秒。
	a.expiresAtMillis = in.expiresAtMillis
	return true
}

// SessionGeneration 记录请求发出时看到的凭证代次，只用于判断「这次失败是否还属于
// 当前会话」。
//
// 为什么需要（上游 #610「刚续期又提示登录失效」）：同一秒内续期换发凭证时，先前
// 发出、仍带着旧 AT 的请求会在稍后收到 12153 / 401。旧逻辑不看凭证是否已经换过，
// 直接给账号记一次会话失效——一个刚续期成功的号就这样被在途的旧请求打倒，用户
// 看到的就是「刚续期又提示登录失效」，重登后还可能再被同一批旧请求打一次。
//
// 只保留用于比较的凭证副本：不落盘、不进日志、不做任何指纹输出。
type SessionGeneration struct {
	access    string
	refresh   string
	expiresAt int64
}

// SessionGeneration 取当前凭证代次。调用方在**发请求之前**取一次，失败时用它
// 判断这次失败还能不能算到现在的账号头上。
func (a *Auth) SessionGeneration() SessionGeneration {
	a.mu.Lock()
	defer a.mu.Unlock()
	return SessionGeneration{access: a.AccessToken, refresh: a.RefreshToken, expiresAt: a.ExpiresAt}
}

// SameSession 报告当前凭证是否仍是 g 记录的那一份：AT / RT / 到期时刻任一变化
// （续期、重登、热重载采纳了更新的凭证）都算换会话。
func (a *Auth) SameSession(g SessionGeneration) bool {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.AccessToken == g.access && a.RefreshToken == g.refresh && a.ExpiresAt == g.expiresAt
}

// AuthFileGlob auth 文件的统一 glob 模式（宽侧：workbuddy*.json）。
// 网关 LoadDir 与 cmd 运维工具（signin/credit/trial）共用此单一来源——
// 此前 cmd 侧私用 workbuddy-*.json 窄模式，不带连字符的文件（如
// workbuddy_new.json）被网关加载却被运维工具跳过，排障口径对不上
// （审查发现 10）。
const AuthFileGlob = "workbuddy*.json"

// LoadAuthFiles 返回 dir 下按 AuthFileGlob 匹配的 auth 文件清单（已排序）。
// 供 cmd 运维工具复用：只列文件、不解析不迁移（LoadDir 才做 backfill 等副作用），
// 保持 signin/credit/trial 原有的「逐文件 Parse、损坏即跳过/报行错」流程不变。
//
// 排序口径是 **mtime 升序**（最旧的在前，最新的最后载入），不是字典序。
//
// 为什么：同一 uid 可能出现在多个文件里——个人版与企业版 uid 相同、客户端还会写
// `<name>.<ts>.<pid>.<uuid>.info` 轮转备份，而池里一个 uid 只有一个槽位，由
// 「后载入者胜出」。字典序下陈旧备份可能恰好排在后面，把刚刷新的 token 覆盖掉，
// 表现为那个账号突然「凭证失效」。按 mtime 升序载入保证最新凭证最后进池。
// mtime 相同时退回字典序做 tie-break，保证结果稳定可测。
func LoadAuthFiles(dir string) ([]string, error) {
	entries, err := os.ReadDir(dir)
	if err != nil {
		// 目录不存在视为空目录（首次启动 / 还没建 auths）；其余错误（挂载掉了、
		// 权限丢了）必须原样返回。filepath.Glob 会把这类 I/O 错误吞成「0 个文件」，
		// 热重载据此同步就会把整个池删光并落盘。
		if errors.Is(err, fs.ErrNotExist) {
			return nil, nil
		}
		return nil, err
	}
	files := make([]string, 0, len(entries))
	for _, e := range entries {
		if e.IsDir() {
			continue
		}
		if ok, _ := filepath.Match(AuthFileGlob, e.Name()); ok {
			files = append(files, filepath.Join(dir, e.Name()))
		}
	}
	sortAuthFilesByModTime(files)
	return files, nil
}

// sortAuthFilesByModTime 按 mtime 升序就地排序，mtime 相同或 stat 失败时退回字典序。
//
// stat 失败的条目（刚被删/无权限）当作 mtime=0：它们排在最前，随后被 LoadDir
// 的读取失败分支跳过，不会因为「取不到时间」把一份新凭证排到旧凭证前面。
func sortAuthFilesByModTime(files []string) {
	type stamped struct {
		path string
		mod  int64
	}
	items := make([]stamped, 0, len(files))
	for _, f := range files {
		var mod int64
		if fi, err := os.Stat(f); err == nil {
			mod = fi.ModTime().UnixNano()
		}
		items = append(items, stamped{path: f, mod: mod})
	}
	sort.SliceStable(items, func(i, j int) bool {
		if items[i].mod != items[j].mod {
			return items[i].mod < items[j].mod
		}
		return items[i].path < items[j].path
	})
	for i := range items {
		files[i] = items[i].path
	}
}

// LoadDir 扫描并解析 dir 下 workbuddy*.json；解析失败的文件静默跳过（启动日志由调用方统计）。
// 顺带做 realm 标识存量迁移：对空 realm 的 auth 自动 backfill（原始 domain 推断）并 SaveAtomic
// 落盘，一次性把旧文件补上 realm 键。单个文件写失败不阻断启动（log WARN 继续），
// 避免历史 auth 目录个别文件不可写时整个服务起不来。
//
// 只给每个 uid **胜出**的那份做迁移落盘（mtime 最新、最后载入者胜出）：给落败的旧
// 文件写盘会刷新它的 mtime，下次启动它就成了「最新」——同 uid 双 realm 文件的胜负
// 来回翻，账号在两个域之间跳。
func LoadDir(dir string) ([]*Auth, error) {
	out, _, err := LoadDirReport(dir)
	return out, err
}

// LoadDirReport 是 LoadDir 的带计数版本：额外回报本轮**解析/读取失败**的文件数。
//
// 热重载用它区分两种「本轮没看到某个 uid」：真被删了（文件不在），还是这份文件
// 此刻读不出来（半写、掉电写坏、权限抖动）。后者若当成删除，会把这个账号从池里
// 剔除并持久化——下次启动也不会自己复活，属于最典型的「热重载踢号」。
// 文件在扫描后、读取前被删掉的 ErrNotExist 不计入失败：那本来就是一次删除，
// 计入会让删除被无限推迟一轮。
func LoadDirReport(dir string) ([]*Auth, int, error) {
	files, err := LoadAuthFiles(dir)
	if err != nil {
		return nil, 0, err
	}
	// seenUID 重复 UID 检测：同 UID 出现在多个文件时（双 realm 同名 UID 概率近零）
	// 打 WARN 告警含两文件路径，由「后载入者胜出」保持现状行为（不改变加载结果）。
	seenUID := make(map[string]string, len(files))
	var out []*Auth
	failed := 0
	for _, f := range files {
		// Read 而非裸 os.ReadFile：文件被截断/掉电写坏时回退 <f>.bak，避免
		// 「读坏 → Parse 失败 → continue」把该账号静默丢出池。
		raw, err := safefile.Read(f, nil)
		if err != nil {
			if !errors.Is(err, fs.ErrNotExist) {
				log.Printf("WARN: auth 文件不可用，跳过 %s: %v", f, err)
				failed++
			}
			continue
		}
		a, err := Parse(raw)
		if err != nil {
			log.Printf("WARN: auth 文件解析失败，跳过 %s: %v", f, err)
			failed++
			continue
		}
		a.FilePath = f
		if prev, ok := seenUID[a.UID]; ok {
			log.Printf("WARN: uid %s duplicated across %s and %s — 后者覆盖（不同 realm 同名 UID？）",
				logfmt.Label(a.UID, a.Nickname), prev, f)
		}
		seenUID[a.UID] = f
		out = append(out, a)
	}
	winner := make(map[string]*Auth, len(out))
	for _, a := range out {
		winner[a.UID] = a
	}
	for _, a := range out {
		if winner[a.UID] != a || a.RealmStored() != "" {
			continue
		}
		if changed, r := a.BackfillRealm(); changed {
			if err := a.SaveAtomic(); err != nil {
				log.Printf("WARN: auth %s realm backfill save: %v", logfmt.Label(a.UID, a.Nickname), err)
			} else if r == "global" {
				log.Printf("auth %s 存量迁移: 补 realm=global（domain=%s）", logfmt.Label(a.UID, a.Nickname), a.Domain)
			}
		}
	}
	return out, failed, nil
}
