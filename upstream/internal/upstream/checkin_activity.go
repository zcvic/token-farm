// checkin_activity.go 签到活动状态查询（POST /billing/meter/checkin-activity-status）。
//
// 逆向来源：同族实现（HanawaBanana/workbuddy2api 延续上游 Sliverkiss 的副本）的
// internal/upstream/checkin_activity.go；路径与 daily-checkin 同族，cn 域带 /v2 前缀
// （实测无前缀也通，global 口径按 checkinMeterPaths 的老规矩先行无前缀、404 再回落）。
//
// 线上实测（2026-10-16，CN）：
//
//	{"code":0,"msg":"OK","data":{"active":true,"today_checked_in":true,"streak_days":17,
//	   "daily_credit":100,"today_credit":100,"is_streak_day":false,"next_streak_day":0,
//	   "streak_bonus_days":0,"streak_bonus_credit":0,"checkin_dates":["2026-10-16",...],
//	   "week_checkin_days":5,"week_progress":[true,...],"total_credits":1700,
//	   "start_time":"2026-10-01 00:00:00","end_time":"2026-10-31 23:59:59"}}
//
// 为什么值得一查：本机 pool 的 checkin_done 只记录**我们自己**发起的签到，用户从手机 /
// 官方客户端签过就看不到；上游的 today_checked_in 才是权威事实。且活动带截止日，
// 停摆（关链 / 排程关）会静默过期——active=false 与 end_time 让这件事提前显形。
// 本方法只读、无副作用，调用方失败只记日志（不得据此跳过签到）。
package upstream

import (
	"encoding/json"
	"net/http"

	"workbuddy2api/internal/auth"
)

const (
	checkinActivityPath   = "/billing/meter/checkin-activity-status"
	checkinActivityPathV2 = "/v2/billing/meter/checkin-activity-status"
)

// CheckinMilestone 签到活动的里程碑奖励（5.13.2 客户端 `milestones[]`）。
// type = `streak` 按连续天数计，`cumulative` 按累计天数计；领取由上游自动完成，
// claimed 只是回显（客户端同样只读）。
type CheckinMilestone struct {
	Days    int64  `json:"days"`
	Type    string `json:"type"`
	Credit  int64  `json:"credit"`
	Claimed bool   `json:"claimed"`
}

// CheckinTier 签到档位的每日额度（5.13.2 客户端 `tier_info.current` / `upgrades[]`）。
type CheckinTier struct {
	DailyCredit    int64 `json:"daily_credit"`
	MaxCredits     int64 `json:"max_credits"`
	MaxCreditsDiff int64 `json:"max_credits_diff,omitempty"`
}

// CheckinTierInfo 当前档位与可升级档位。
type CheckinTierInfo struct {
	Current  CheckinTier   `json:"current"`
	Upgrades []CheckinTier `json:"upgrades"`
}

// CheckinActivity 签到活动状态（只解析调用方要用的字段；`checkin_dates` 这类
// 按日期铺开的数组刻意不收——排程只需要汇总值与里程碑）。
//
// 字段来源：2026-12-16 打包的 WorkBuddy 5.13.2 `main/account.js` 的
// `checkinStatus()`。它把 `milestones` / `tier_info` / `season` / `theme_name`
// 直接交给签到弹窗，说明服务端已在返回这些字段；此前本结构只收了六个汇总
// 字段，面板无从展示「连登礼包 / 档位 / 赛季」。
type CheckinActivity struct {
	Active          bool   `json:"active"`            // 活动是否生效（false = 已结束 / 未开始）
	TodayCheckedIn  bool   `json:"today_checked_in"`  // 今天是否已签到（权威口径）
	StreakDays      int64  `json:"streak_days"`       // 当前连续签到天数
	DailyCredit     int64  `json:"daily_credit"`      // 每日签到积分
	TodayCredit     int64  `json:"today_credit"`      // 今天已到账积分
	WeekCheckinDays int64  `json:"week_checkin_days"` // 本周已签天数
	TotalCredits    int64  `json:"total_credits"`     // 活动累计积分
	EndTime         string `json:"end_time"`          // 活动截止（"2006-01-02 15:04:05"，无时区）

	// 5.13.2 客户端新增 / 此前未解析的汇总字段。
	StartTime         string `json:"start_time"`
	CumulativeDays    int64  `json:"cumulative_days"` // 活动累计签到天数（含断签）
	IsStreakDay       bool   `json:"is_streak_day"`
	NextStreakDay     int64  `json:"next_streak_day"`
	StreakBonusDays   int64  `json:"streak_bonus_days"`
	StreakBonusCredit int64  `json:"streak_bonus_credit"`
	BonusCredit       int64  `json:"bonus_credit"`    // 今天额外到账（里程碑等）
	TomorrowCredit    int64  `json:"tomorrow_credit"` // 明天签到的预计积分（含里程碑）
	ThemeName         string `json:"theme_name"`
	Season            string `json:"season"`
	ActivityName      string `json:"activity_name"`
	ClaimButtonText   string `json:"claim_button_text"`

	Milestones []CheckinMilestone `json:"milestones"`
	TierInfo   *CheckinTierInfo   `json:"tier_info"`
}

// checkinActivityPaths 与 checkinMeterPaths 同口径：global 先无 /v2 前缀、404 再回落；
// cn 单路径（有 /v2）。
func (c *Client) checkinActivityPaths(a *auth.Auth) []string {
	if c.globalOn(a) {
		return []string{checkinActivityPath, checkinActivityPathV2}
	}
	return []string{checkinActivityPathV2}
}

// GetCheckinActivityStatus 查签到活动状态。走 billingMeterJSON（与 daily-checkin 同域同头
// 同 fallback 语义）；只读，不参与任何账号惩罚。
func (c *Client) GetCheckinActivityStatus(a *auth.Auth) (CheckinActivity, error) {
	data, err := c.billingMeterJSON(a, c.checkinActivityPaths(a), http.MethodPost, map[string]any{})
	if err != nil {
		return CheckinActivity{}, err
	}
	var st CheckinActivity
	if err := json.Unmarshal(data, &st); err != nil {
		return CheckinActivity{}, err
	}
	return st, nil
}
