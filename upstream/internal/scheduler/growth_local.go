// growth_local.go 连登管家所需的完整 streak / heatmap 数据读取。
//
// 基线 upstream 只暴露 GrowthRewardState / GrowthStreakWithCards / GrowthHeatmap，
// 缺 launch_date / makeup_dates / heatmap today.date（补签窗口必须收窄）。这里以
// 调度器侧只读调用补齐这几个字段，不修改 upstream 包。
package scheduler

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"sort"
	"strconv"
	"strings"
	"time"

	"workbuddy2api/internal/auth"
	"workbuddy2api/internal/upstream"
)

// makeupLaunchFloor 官方成长中心活动起始日（canMakeup 的硬地板）。
const makeupLaunchFloor = "2026-06-17"

type growthStreakFull struct {
	LaunchDate string `json:"launch_date"`
	Streak     struct {
		Days        int      `json:"days"`
		MakeupDates []string `json:"makeup_dates"`
	} `json:"streak"`
	MakeupCards      upstream.GrowthMakeupCards      `json:"makeup_cards"`
	RedemptionStatus upstream.GrowthRedemptionStatus `json:"redemption_status"`
}

func (s *Scheduler) growthGet(a *auth.Auth, path string, out any) error {
	c := s.cfg.Upstream
	if c == nil {
		return errors.New("upstream client unavailable")
	}
	base := strings.TrimRight(c.ChatBaseCN, "/")
	if base == "" {
		base = "https://copilot.tencent.com"
	}
	hc := c.HTTP
	if hc == nil {
		hc = http.DefaultClient
	}
	req, err := http.NewRequest(http.MethodGet, base+path, nil)
	if err != nil {
		return err
	}
	c.BillingHeaders(req, a)
	resp, err := hc.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(io.LimitReader(resp.Body, (1<<20)+1))
	if err != nil {
		return err
	}
	if len(raw) > 1<<20 {
		return errors.New("growth response too large")
	}
	if ue := upstream.HTTPError(resp.StatusCode, resp.Header, string(raw)); ue != nil {
		return ue
	}
	var env struct {
		Code int             `json:"code"`
		Msg  string          `json:"msg"`
		Data json.RawMessage `json:"data"`
	}
	if err := json.Unmarshal(raw, &env); err != nil {
		return fmt.Errorf("parse growth response: %w", err)
	}
	if env.Code != 0 && env.Code != 200 {
		return &upstream.Error{Kind: upstream.ErrClient, Status: resp.StatusCode,
			Code: strconv.Itoa(env.Code), Msg: env.Msg}
	}
	if len(env.Data) == 0 {
		return errors.New("empty growth response data")
	}
	return json.Unmarshal(env.Data, out)
}

func (s *Scheduler) growthStreakFull(a *auth.Auth) (*growthStreakFull, error) {
	var full growthStreakFull
	if err := s.growthGet(a, "/activity/growth/streak", &full); err != nil {
		return nil, err
	}
	return &full, nil
}

func growthDateOnly(s string) (string, bool) {
	if len(s) < 10 {
		return "", false
	}
	d := s[:10]
	if _, err := time.Parse("2006-01-02", d); err != nil {
		return "", false
	}
	return d, true
}

// heatmapBrokenDates 返回可补签的漏签日期（升序）：
// launch_date 与本月 1 号中较晚者，到昨天（不含今天）之间 score==0 的日期。
// 排除上线前、已补签（makeup_dates）、官方硬地板之前；缺关键字段 fail-closed。
func (s *Scheduler) heatmapBrokenDates(a *auth.Auth, launchDate string, makeupDates []string) ([]string, error) {
	launch, ok := growthDateOnly(launchDate)
	if !ok {
		return nil, fmt.Errorf("streak 缺有效 launch_date %q，不敢猜活动起点", launchDate)
	}
	madeUp := make(map[string]struct{}, len(makeupDates))
	for _, raw := range makeupDates {
		d, ok := growthDateOnly(raw)
		if !ok {
			return nil, fmt.Errorf("streak.makeup_dates 含非法日期 %q", raw)
		}
		madeUp[d] = struct{}{}
	}
	var page struct {
		Today struct {
			Date string `json:"date"`
		} `json:"today"`
		Cells []upstream.HeatmapCell `json:"cells"`
	}
	if err := s.growthGet(a, "/activity/growth/heatmap", &page); err != nil {
		return nil, err
	}
	today, ok := growthDateOnly(page.Today.Date)
	if !ok {
		return nil, errors.New("heatmap 缺 today.date（结构未知，不敢猜窗口）")
	}
	monthStart := today[:8] + "01"
	start := monthStart
	if launch > start {
		start = launch
	}
	if makeupLaunchFloor > start {
		start = makeupLaunchFloor
	}
	var out []string
	for _, cell := range page.Cells {
		d, ok := growthDateOnly(cell.Date)
		if !ok {
			continue
		}
		if cell.Score != 0 || d < start || d >= today {
			continue
		}
		if _, done := madeUp[d]; done {
			continue
		}
		out = append(out, d)
	}
	sort.Strings(out)
	return out, nil
}
