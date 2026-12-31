// 猫猫旅行使用官方活动服务。其他成长接口保留原路由。
package upstream

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"

	"workbuddy2api/internal/auth"
)

// growth 域路径（实测）。
const (
	travelStatusPath   = "/activity/growth/buddy/travel/status"
	travelDepartPath   = "/activity/growth/buddy/travel/depart"
	travelClaimPath    = "/activity/growth/buddy/travel/claim"
	buddyInfoPath      = "/activity/growth/buddy/info"
	buddyFirstPath     = "/activity/growth/buddy/first"
	buddyAgreementPath = "/activity/growth/buddy/agreement"
	buddyQuotaPath     = "/activity/growth/buddy/quota"
	buddyOpenPath      = "/activity/growth/buddy/open"
	travelConfigPath   = "/activity/growth/buddy/travel/config"
	streakPath         = "/activity/growth/streak"
)

// buddyTaskIncompleteMarker 领养门槛未达标的业务错误关键词（HTTP 400 时出现）。
const buddyTaskIncompleteMarker = "first_buddy task not completed yet"

// Buddy 账号当前猫档案；nil（data.buddy 为 null）表示无猫。
type Buddy struct {
	ID     int64           `json:"id"`
	Name   string          `json:"name"`
	Agreed json.RawMessage `json:"agreed"`
}

// TravelState 猫猫旅行状态。
type TravelState struct {
	State             string `json:"state"` // idle / traveling / arrived
	DailyLimitReached *bool  `json:"daily_limit_reached"`
	BuddyID           int64  `json:"buddy_id"`
	ArriveAt          int64  `json:"arrive_at"`
	ServerNow         int64  `json:"server_now"`
	RecordID          int64  `json:"record_id"`     // 在途/到站记录 id，claim 必带
	RewardCredit      int64  `json:"reward_credit"` // 到站可领奖励积分
}

// growthJSON 发 growth 域请求并解信封；body 为 nil 时不带请求体。
// 错误语义与 doJSON 一致：HTTP 非 2xx / 业务 code != 0 → *Error。
func (c *Client) growthJSON(a *auth.Auth, method, path string, body any) (json.RawMessage, error) {
	return c.growthJSONContext(context.Background(), a, method, path, body)
}

// growthJSONContext 与 growthJSON 同协议，但请求生命周期跟随调用方 ctx。
func (c *Client) growthJSONContext(ctx context.Context, a *auth.Auth, method, path string, body any) (json.RawMessage, error) {
	var rdr io.Reader
	if body != nil {
		raw, err := json.Marshal(body)
		if err != nil {
			return nil, err
		}
		rdr = bytes.NewReader(raw)
	}
	req, err := http.NewRequestWithContext(ctx, method, c.chatBase(a)+path, rdr)
	if err != nil {
		return nil, err
	}
	c.BillingHeaders(req, a)
	return c.doJSON(a, req)
}

// TravelSession 将一次巡检绑定到同一登录、同一活动域。只请求国内个人账号。
// 每次发出请求前复核池状态，绝不跟随跳转或尝试备用地址。
type TravelSession struct {
	client  *Client
	account *auth.Auth
	current func() bool
}

func (c *Client) NewTravelSession(a *auth.Auth, current func() bool) *TravelSession {
	return &TravelSession{client: c, account: a, current: current}
}

func (s *TravelSession) valid() bool {
	a := s.account
	return a != nil && !a.SkipTasks && a.NativeRealm() == "cn" && a.EnterpriseID == "" &&
		strings.TrimSpace(a.UID) != "" && strings.TrimSpace(a.AccessTokenValue()) != "" &&
		(s.current == nil || s.current())
}

var (
	ErrTravelUnavailable = errors.New("旅行未开放或目的地不可用")
	ErrBuddySetup        = errors.New("请在官方服务确认协议并完成领养后再开启旅行")
	errTravelReply       = errors.New("无法确认旅行状态")
	ErrTravelNetwork     = errors.New("旅行请求连接失败或响应中断")
	ErrTravelSession     = errors.New("旅行账号或登录状态已变化")
	ErrTravelStale       = errors.New("旅行响应已被缓存")
)

// 拒绝相互覆盖的状态键。普通 map 解码会把前一个拒绝信号静默替换掉。
func travelFields(raw []byte) map[string]json.RawMessage {
	d := json.NewDecoder(bytes.NewReader(raw))
	if first, err := d.Token(); err != nil || first != json.Delim('{') {
		return nil
	}
	out := map[string]json.RawMessage{}
	for d.More() {
		tok, err := d.Token()
		key, ok := tok.(string)
		if err != nil || !ok {
			return nil
		}
		key = strings.ToLower(key)
		var v json.RawMessage
		if _, dup := out[key]; dup || d.Decode(&v) != nil {
			return nil
		}
		out[key] = v
	}
	if last, err := d.Token(); err != nil || last != json.Delim('}') {
		return nil
	}
	if _, err := d.Token(); err != io.EOF {
		return nil
	}
	return out
}

// 活动接口的成功回执必须明确。未知、过期或冲突的信号不能授权下一步写操作。
func (s *TravelSession) request(ctx context.Context, path string, body map[string]int64) (json.RawMessage, error) {
	if !s.valid() || ctx.Err() != nil {
		return nil, ErrTravelSession
	}
	method := http.MethodGet
	var reader io.Reader
	if body != nil {
		method = http.MethodPost
		raw, err := json.Marshal(body)
		if err != nil {
			return nil, errTravelReply
		}
		reader = bytes.NewReader(raw)
	}
	c, a := s.client, s.account
	req, err := http.NewRequestWithContext(ctx, method, c.billingBase(a)+path, reader)
	if err != nil {
		return nil, errTravelReply
	}
	c.BillingHeaders(req, a)
	req.Header.Set("Cache-Control", "no-store, no-cache")
	client, err := c.clientFor(a, false)
	if err != nil {
		return nil, ErrTravelNetwork
	}
	if !s.valid() {
		return nil, ErrTravelSession
	}
	httpClient := *client
	httpClient.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
	resp, err := httpClient.Do(req)
	if err != nil {
		return nil, ErrTravelNetwork
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(io.LimitReader(resp.Body, (1<<20)+1))
	if err != nil {
		return nil, ErrTravelNetwork
	}
	if len(raw) > 1<<20 {
		return nil, errTravelReply
	}
	if ue := HTTPError(resp.StatusCode, resp.Header, string(raw)); ue != nil {
		ue.Msg = "旅行请求未成功"
		return nil, ue
	}
	if !s.valid() || ctx.Err() != nil {
		return nil, ErrTravelSession
	}
	if resp.StatusCode != http.StatusOK {
		return nil, errTravelReply
	}
	if age := resp.Header.Get("Age"); age != "" && age != "0" {
		return nil, ErrTravelStale
	}
	env := travelFields(raw)
	switch string(env["code"]) {
	case "0", "200", `"0"`, `"200"`:
	default:
		return nil, errTravelReply
	}
	data := travelFields(env["data"])
	if data == nil {
		return nil, errTravelReply
	}
	for _, fields := range []map[string]json.RawMessage{env, data} {
		if !travelEntryOpen(fields) {
			return nil, ErrTravelUnavailable
		}
		if flag, ok := fields["agreed"]; ok && string(flag) != "true" {
			return nil, ErrBuddySetup
		}
	}
	// 旧版成功回执可省略提交的 ID；显式回显时必须与本次操作一致。
	for key, want := range body {
		for _, alias := range []string{key, strings.ReplaceAll(key, "_", "")} {
			var got int64
			if raw, ok := data[alias]; ok && (json.Unmarshal(raw, &got) != nil || got != want) {
				return nil, errTravelReply
			}
		}
	}
	if path == travelStatusPath {
		if alternate, ok := data["dailylimitreached"]; ok && string(alternate) != string(data["daily_limit_reached"]) {
			return nil, errTravelReply
		}
		// 空闲时 buddy_id 和 record_id 同为 0；零值不能用于推断是否已有档案。
		// 另一路字段相互覆盖或 null 不能当成 0 来放行。
		for _, key := range []string{"buddy_id", "record_id", "server_now", "arrive_at"} {
			if alt, ok := data[strings.ReplaceAll(key, "_", "")]; ok && !bytes.Equal(alt, data[key]) {
				return nil, errTravelReply
			}
		}
		if string(data["buddy_id"]) == "null" || string(data["record_id"]) == "null" {
			return nil, errTravelReply
		}
		if string(data["buddy_id"]) == "0" {
			var state string
			if json.Unmarshal(data["state"], &state) != nil || !strings.EqualFold(strings.TrimSpace(state), "idle") ||
				string(data["record_id"]) != "0" {
				return nil, errTravelReply
			}
		}
	}
	return env["data"], nil
}

// BuddyInfo 仅接受已开通的有效档案。明确无档案让用户去官方服务手动开通。
func (s *TravelSession) BuddyInfo(ctx context.Context) (*Buddy, error) {
	data, err := s.request(ctx, buddyInfoPath, nil)
	if err != nil {
		return nil, err
	}
	raw := travelFields(data)["buddy"]
	if string(raw) == "null" {
		return nil, nil
	}
	fields := travelFields(raw)
	if fields == nil {
		return nil, errTravelReply
	}
	var b Buddy
	// 当前选中档案用 instance_id，旧响应使用 id。template_id 只标记种类。
	for _, key := range []string{"instance_id", "id"} {
		if value, present := fields[key]; present {
			var id int64
			if json.Unmarshal(value, &id) != nil || id <= 0 || (b.ID != 0 && b.ID != id) {
				return nil, errTravelReply
			}
			b.ID = id
		}
	}
	if b.ID == 0 {
		return nil, errTravelReply
	}
	b.Agreed = fields["agreed"]
	if b.Agreed != nil && string(b.Agreed) != "true" {
		return nil, ErrBuddySetup
	}
	if !travelEntryOpen(fields) {
		return nil, ErrTravelUnavailable
	}
	if len(fields["name"]) > 0 {
		_ = json.Unmarshal(fields["name"], &b.Name)
	}
	return &b, nil
}

// status 的 arrive_at 与 server_now 有秒和毫秒两种精度。只检查矛盾，不靠本地时钟推断已到站。
func travelMillis(v int64) int64 {
	if v < 0 || v > 253402300799999 || (v > 253402300799 && v < 1_000_000_000_000) {
		return -1
	}
	if v < 1_000_000_000_000 {
		v *= 1000
	}
	return v
}

func (s *TravelSession) Status(ctx context.Context) (*TravelState, error) {
	data, err := s.request(ctx, travelStatusPath, nil)
	if err != nil {
		return nil, err
	}
	var st TravelState
	if json.Unmarshal(data, &st) != nil || st.RecordID < 0 || st.BuddyID < 0 || st.RewardCredit < 0 {
		return nil, errTravelReply
	}
	st.State = strings.ToLower(strings.TrimSpace(st.State))
	st.ArriveAt, st.ServerNow = travelMillis(st.ArriveAt), travelMillis(st.ServerNow)
	if st.ArriveAt < 0 || st.ServerNow < 0 {
		return nil, errTravelReply
	}
	switch st.State {
	case "idle":
		if st.DailyLimitReached == nil || st.RecordID != 0 || st.ArriveAt != 0 {
			return nil, errTravelReply
		}
	case "traveling":
	case "arrived":
		if st.ServerNow > 0 && st.ArriveAt > st.ServerNow {
			return nil, errTravelReply
		}
	default:
		return nil, errTravelReply
	}
	return &st, nil
}

// 有些活动配置只有 locations 列表。显式否定、null 或类型变化一律不放行。
func travelEntryOpen(fields map[string]json.RawMessage) bool {
	for _, key := range []string{"enabled", "active", "success"} {
		if flag, ok := fields[key]; ok && string(flag) != "true" {
			return false
		}
	}
	return fields != nil
}

// CheckConfig 派出前确认服务当前列出指定地点。到站只需确认活动仍开放。
func (s *TravelSession) CheckConfig(ctx context.Context, locationID int64) error {
	data, err := s.request(ctx, travelConfigPath, nil)
	if err != nil {
		return err
	}
	var locations []json.RawMessage
	if json.Unmarshal(travelFields(data)["locations"], &locations) != nil {
		return errTravelReply
	}
	seen := make(map[int64]bool, len(locations))
	found := false
	for _, raw := range locations {
		loc := travelFields(raw)
		var id int64
		if json.Unmarshal(loc["id"], &id) != nil || id <= 0 || seen[id] {
			return errTravelReply
		}
		seen[id] = true
		if (locationID == 0 || locationID == id) && travelEntryOpen(loc) {
			found = true
		}
	}
	if !found {
		return ErrTravelUnavailable
	}
	return nil
}

func (s *TravelSession) Depart(ctx context.Context, locationID int64) error {
	if locationID <= 0 {
		return errTravelReply
	}
	data, err := s.request(ctx, travelDepartPath, map[string]int64{"location_id": locationID})
	if err != nil {
		return err
	}
	var state string
	if raw, ok := travelFields(data)["state"]; ok && (json.Unmarshal(raw, &state) != nil || !strings.EqualFold(strings.TrimSpace(state), "traveling")) {
		return errTravelReply
	}
	return nil
}

func (s *TravelSession) Claim(ctx context.Context, recordID int64) (int64, error) {
	if recordID <= 0 {
		return 0, errTravelReply
	}
	data, err := s.request(ctx, travelClaimPath, map[string]int64{"record_id": recordID})
	if err != nil {
		return 0, err
	}
	var result struct {
		Reward *int64 `json:"reward_credit"`
	}
	if json.Unmarshal(data, &result) != nil || result.Reward == nil || *result.Reward < 0 {
		return 0, errTravelReply
	}
	return *result.Reward, nil
}

// GrowthStreak 查询连登天数（只读 oracle）。响应 `data.streak.days`（probe_active.py
// 实测口径：`(s.get("data", {}).get("streak", {}) or {}).get("days")`）。
// GET 失败（HTTP 非 2xx / 业务 code != 0）返回 *Error；缺 streak/days 字段返回 0
// （days==0 即活跃自检的「上报 200 但静默丢弃」告警信号）。
func (c *Client) GrowthStreak(a *auth.Auth) (int, error) {
	data, err := c.growthJSON(a, http.MethodGet, streakPath, nil)
	if err != nil {
		return 0, err
	}
	var resp struct {
		Streak struct {
			Days int `json:"days"`
		} `json:"streak"`
	}
	if err := json.Unmarshal(data, &resp); err != nil {
		return 0, err
	}
	return resp.Streak.Days, nil
}

// ---- 本仓历史 API（供 scheduler/活动巡检与测试使用；与 TravelSession 并存）----

// TravelStatus 查询猫猫旅行状态。
func (c *Client) TravelStatus(a *auth.Auth) (*TravelState, error) {
	data, err := c.growthJSON(a, http.MethodGet, travelStatusPath, nil)
	if err != nil {
		return nil, err
	}
	var st TravelState
	if err := json.Unmarshal(data, &st); err != nil {
		return nil, err
	}
	return &st, nil
}

// TravelDepart 派出猫旅行；locationID 实测 1~4。
func (c *Client) TravelDepart(a *auth.Auth, locationID int) error {
	_, err := c.growthJSON(a, http.MethodPost, travelDepartPath, map[string]any{"location_id": locationID})
	return err
}

// TravelClaim 领取到站奖励，返回 reward_credit。
func (c *Client) TravelClaim(a *auth.Auth, recordID int64) (int64, error) {
	data, err := c.growthJSON(a, http.MethodPost, travelClaimPath, map[string]any{"record_id": recordID})
	if err != nil {
		return 0, err
	}
	var resp struct {
		RewardCredit int64 `json:"reward_credit"`
	}
	if len(data) > 0 {
		// 奖励字段缺失不视为失败：调用方按 0 记日志即可。
		_ = json.Unmarshal(data, &resp)
	}
	return resp.RewardCredit, nil
}

// BuddyQuota 盲盒可开配额（GET /activity/growth/buddy/quota -> data）。
// Affordable 是「当前能量能开几次」，MaxOpenCount 是上游允许的单次上限。
type BuddyQuota struct {
	Affordable   int `json:"affordable"`
	MaxOpenCount int `json:"max_open_count"`
}

// BuddyQuota 查询盲盒配额。只读；无猫/无活动时上游返回业务错误，调用方静默跳过。
func (c *Client) BuddyQuota(a *auth.Auth) (*BuddyQuota, error) {
	data, err := c.growthJSON(a, http.MethodGet, buddyQuotaPath, nil)
	if err != nil {
		return nil, err
	}
	var q BuddyQuota
	if err := json.Unmarshal(data, &q); err != nil {
		return nil, err
	}
	return &q, nil
}

// BuddyOpen 开盲盒（POST /activity/growth/buddy/open，body {count, client_token}）。
// 返回开出物品名（取 data.results[].instance.name，缺失回退 template.name）；
// 名称缺失不算失败——上游只保证 code==0，日志按调用方请求的 count 记即可。
func (c *Client) BuddyOpen(a *auth.Auth, count int) ([]string, error) {
	if count < 1 {
		count = 1
	}
	data, err := c.growthJSON(a, http.MethodPost, buddyOpenPath, map[string]any{
		"count":        count,
		"client_token": growthClientToken("buddy-open"),
	})
	if err != nil {
		return nil, err
	}
	var resp struct {
		Results []struct {
			Instance struct {
				Name string `json:"name"`
			} `json:"instance"`
			Template struct {
				Name string `json:"name"`
			} `json:"template"`
		} `json:"results"`
	}
	if len(data) > 0 {
		_ = json.Unmarshal(data, &resp) // 回执形状随活动版本变化，解析失败不视为开盒失败。
	}
	names := make([]string, 0, len(resp.Results))
	for _, r := range resp.Results {
		if r.Instance.Name != "" {
			names = append(names, r.Instance.Name)
			continue
		}
		if r.Template.Name != "" {
			names = append(names, r.Template.Name)
		}
	}
	return names, nil
}

// BuddyInfo 查询当前猫档案；返回 (nil, nil) 表示无猫（data.buddy 为 null）。
func (c *Client) BuddyInfo(a *auth.Auth) (*Buddy, error) {
	data, err := c.growthJSON(a, http.MethodGet, buddyInfoPath, nil)
	if err != nil {
		return nil, err
	}
	var resp struct {
		Buddy json.RawMessage `json:"buddy"`
	}
	if err := json.Unmarshal(data, &resp); err != nil {
		return nil, err
	}
	// null / 缺字段 / 空对象都按无猫处理。
	trimmed := strings.TrimSpace(string(resp.Buddy))
	if trimmed == "" || trimmed == "null" {
		return nil, nil
	}
	var b Buddy
	if err := json.Unmarshal(resp.Buddy, &b); err != nil {
		return nil, err
	}
	return &b, nil
}

// BuddyFirst 领养第一只猫。无猫且已过 conversation 门槛时领 300 分。
// 门槛未达标返回 HTTP 400（见 IsBuddyTaskIncomplete），属预期行为，调用方静默跳过。
func (c *Client) BuddyFirst(a *auth.Auth) error {
	_, err := c.growthJSON(a, http.MethodPost, buddyFirstPath, map[string]any{})
	return err
}

// BuddyAgreement 同意协议（幂等，重复调用无副作用）。
func (c *Client) BuddyAgreement(a *auth.Auth) error {
	_, err := c.growthJSON(a, http.MethodPost, buddyAgreementPath, map[string]any{"agree": true})
	return err
}

// IsBuddyTaskIncomplete 判定「领养门槛未达标」：HTTP 400 + first_buddy 关键词。
// 该错误当日不应重试（避免对上游重试轰炸）。
func IsBuddyTaskIncomplete(err error) bool {
	if err == nil {
		return false
	}
	var ue *Error
	if !errors.As(err, &ue) || ue.Status != http.StatusBadRequest {
		return false
	}
	return strings.Contains(strings.ToLower(ue.Msg), buddyTaskIncompleteMarker)
}
