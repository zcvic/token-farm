// checkin_global.go 国际版（global realm）每日签到辅助。
//
// 基线统一签到路径（DailyCheckinIfCurrent）已内置签到活动状态门控；这里保留
// 显式「先查活动状态，仅 active 且未签才提交」的单账号入口，使用 upstream 的
// checkin-activity-status 与四态回执（CheckinReceipt）完成判据与记账。
package scheduler

import (
	"log"

	"workbuddy2api/internal/auth"
	"workbuddy2api/internal/logfmt"
	"workbuddy2api/internal/upstream"
)

// checkinGlobal 国际版签到：状态查询 →（仅 active 且未签）claim。
// 状态查询失败时不发写请求（fail-closed）。
func (s *Scheduler) checkinGlobal(a *auth.Auth) {
	if a == nil || a.AccessTokenValue() == "" {
		return
	}
	// 企业版无签到体系：上游对 daily-checkin 直接 400 10001「企业账号不支持该操作」。
	if upstream.IsEnterprise(a) {
		return
	}
	label := logfmt.Label(a.UID, a.Nickname)
	act, err := s.cfg.Upstream.GetCheckinActivityStatus(a)
	if err != nil {
		log.Printf("WARN: checkin %s: 国际版活动状态查询失败（不发签到请求）: %v", label, err)
		return
	}
	if !act.Active {
		log.Printf("checkin %s: 国际版签到活动未开启（每日 %d 积分），跳过", label, act.DailyCredit)
		return
	}
	if act.TodayCheckedIn {
		// 上游 today_checked_in 是权威事实。
		s.cfg.Pool.NoteCheckinDone(a.UID)
		log.Printf("checkin %s: 国际版今天已签到（连登 %d 天，每日 %d 积分）", label, act.StreakDays, act.DailyCredit)
		return
	}
	rec, err := s.cfg.Upstream.CheckinReceipt(a)
	switch rec.State {
	case upstream.CheckinChecked:
		s.cfg.Pool.NoteCheckinDone(a.UID)
		log.Printf("checkin %s: 国际版签到成功%s（每日 %d 积分）", label, checkinCreditNote(rec), act.DailyCredit)
	case upstream.CheckinAlready:
		s.cfg.Pool.NoteCheckinDone(a.UID)
		log.Printf("checkin %s: 国际版今天已签到（幂等）", label)
	default:
		log.Printf("WARN: checkin %s: 国际版签到失败: %v", label, err)
	}
}
