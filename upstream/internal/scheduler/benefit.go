// benefit.go 福利活动（新手礼包）的执行侧。
//
// 历史：这里原本还承载「官方补偿」——补偿带截止日，且盲领会把「无活动/已领过/真失败」
// 混成假的「+0」日志；该活动已结束，本包不再自动调用补偿，保留新手礼包：
// 要么成功、要么显形——无待领静默，查询/领取失败一律 WARN。
package scheduler

import (
	"context"
	"log"

	"workbuddy2api/internal/auth"
	"workbuddy2api/internal/logfmt"
	"workbuddy2api/internal/upstream"
)

// claimGiftQuiet 排程侧单账号新手礼包：先查状态，待领才领。
// 返回本次到账 credit（0 = 未领或没领到）。
func (s *Scheduler) claimGiftQuiet(a *auth.Auth) int64 {
	if a == nil {
		return 0
	}
	active := s.activityGuard(context.Background(), a)
	if !active(nil) {
		return 0
	}
	return s.claimGiftQuietGuarded(a, active)
}

func (s *Scheduler) claimGiftQuietGuarded(a *auth.Auth, active func(error) bool) int64 {
	if a == nil {
		return 0
	}
	label := logfmt.Label(a.UID, a.Nickname)
	src, err := s.cfg.Upstream.GetGiftStatus(a)
	if err != nil {
		active(err)
		// 已知没有个人礼包体系的账号（企业版 / 已禁用）查询失败属预期，静默。
		if upstream.IsEnterprise(a) || s.accountDisabled(a.UID) {
			return 0
		}
		log.Printf("WARN: streak-bonus %s: 礼包状态查询失败: %v", label, err)
		return 0
	}
	if !src.Pending() {
		return 0
	}
	// 本期（同 uid + 同 end_time）已试过就不再重复 claim。
	guardKey := "gift|" + a.UID + "|" + src.EndTime
	if s.benefitGuarded(guardKey) {
		return 0
	}
	credit, err := s.cfg.Upstream.ClaimGift(a)
	s.markBenefitGuarded(guardKey) // 无论成败都记：重试交给下一期或面板手动
	if err != nil {
		active(err)
		log.Printf("WARN: streak-bonus %s: 礼包领取失败（可领 %dc，截止 %s）: %v",
			label, src.CreditNum, src.EndTime, err)
		return 0
	}
	if credit <= 0 {
		return 0
	}
	log.Printf("streak-bonus %s: 🎁 新手礼包 +%dc（截止 %s）", label, credit, src.EndTime)
	return credit
}

// accountDisabled 账号是否已被池标记禁用。
func (s *Scheduler) accountDisabled(uid string) bool {
	if s.cfg.Pool == nil {
		return false
	}
	st, ok := s.cfg.Pool.Status(uid)
	return ok && st.Disabled
}

// benefitGuarded 报告本期福利是否已在本进程内尝试过。
func (s *Scheduler) benefitGuarded(key string) bool {
	s.benefitGuardMu.Lock()
	defer s.benefitGuardMu.Unlock()
	return s.benefitGuard[key]
}

// markBenefitGuarded 记下「本期已尝试」。懒初始化 map。
func (s *Scheduler) markBenefitGuarded(key string) {
	s.benefitGuardMu.Lock()
	defer s.benefitGuardMu.Unlock()
	if s.benefitGuard == nil {
		s.benefitGuard = make(map[string]bool)
	}
	s.benefitGuard[key] = true
}
