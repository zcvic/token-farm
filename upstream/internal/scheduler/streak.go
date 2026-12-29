// streak.go 连登管家：补签 → 礼包 → 兑换所有已解锁档位 → 抽完次数。
//
// 背景：成长中心连登档位（7d/14d/28d）按连续登录天数解锁，兑换发
// credit/energy/补签卡/抽奖次数；抽奖次数只能从兑换获得。抽奖/兑换幂等，
// 到天数那天自动完成「兑换 → 抽奖」闭环，无需人工盯。
//
// 与旧链路（claimGrowthRewards 挂在活跃上报之后）的差别：
//   - 触发点解耦（A-5）：挂在签到排程末尾，activity 只负责点亮与自检。
//   - 全档兑换（A-3）：遍历 tiers 跳过 locked/claimed，其余全部 redeem。
//   - 抽完次数（A-4）：按 chances 循环抽完（单轮上限保护）。
//   - 本月漏签全补（A-2）：从本月最近的漏签往回补。
package scheduler

import (
	"context"
	"log"

	"workbuddy2api/internal/auth"
	"workbuddy2api/internal/logfmt"
	"workbuddy2api/internal/upstream"
)

// lotteryDrawPerRoundCap 单轮单账号最多抽几次：抽奖是消耗性写操作，chances 异常
// 时不能变成死循环。正常一次兑换最多送 1~2 次。
const lotteryDrawPerRoundCap = 50

// RunStreakBonusNow 对所有可用账号执行「补签 + 礼包 + 兑换 + 抽奖」。
func (s *Scheduler) RunStreakBonusNow() {
	s.runStreakBonus(context.Background(), true)
}

func (s *Scheduler) runStreakBonus(ctx context.Context, includeGlobal bool) {
	for _, st := range s.cfg.Pool.List() {
		if st.RealmUnavailable || st.Disabled || s.cfg.Pool.RiskPaused(st.UID) {
			continue
		}
		a := s.cfg.Pool.AuthByUID(st.UID)
		if a == nil || a.AccessTokenValue() == "" {
			continue
		}
		if upstream.IsEnterprise(a) {
			continue // 企业版门控：无个人成长体系
		}
		if a.IsGlobal() && !includeGlobal {
			continue
		}
		if !s.taskAccessReady(a) {
			continue
		}
		active := s.activityGuard(ctx, a)
		if !active(nil) {
			continue
		}
		if a.IsGlobal() {
			// D4 门控只覆盖 CN 成长体系；礼包是 billing 域、按 realm 走 base。
			s.claimGiftQuietGuarded(a, active)
			continue
		}
		s.streakBonusAccount(a, active)
	}
}

// streakBonusAccount 单账号：补签保连登 → 礼包 → 兑换所有已解锁档位 → 抽完所有 chances。
// 返回 true 表示本轮真的发过写请求（补签 / 兑换 / 抽奖），供手动入口的「当日已处理」闸使用。
func (s *Scheduler) streakBonusAccount(a *auth.Auth, active func(error) bool) bool {
	if !active(nil) {
		return false
	}
	// 0. 补签保连登：本月漏签且有补签卡则从最近一天往回补（连续天数优先）。
	full, wrote := s.makeupMissed(a, active)
	if !active(nil) {
		return wrote
	}
	// 0.5 礼包：走「先查状态 → 待领才领」（见 benefit.go）。
	s.claimGiftQuietGuarded(a, active)
	if !active(nil) {
		return wrote
	}

	if full == nil {
		var err error
		full, err = s.growthStreakFull(a)
		if err != nil {
			active(err)
			log.Printf("WARN: streak-bonus %s: %v", logfmt.Label(a.UID, a.Nickname), err)
			return wrote
		}
	}
	label := logfmt.Label(a.UID, a.Nickname)
	statuses := map[string]string{
		"7d":  full.RedemptionStatus.Tier7dStatus,
		"14d": full.RedemptionStatus.Tier14dStatus,
		"28d": full.RedemptionStatus.Tier28dStatus,
	}
	for _, tier := range full.RedemptionStatus.Tiers {
		if !active(nil) {
			return wrote
		}
		// 状态以 tiers 里逐档的字段为准；缺失时回落 tier_7d/14d/28d_status。
		// locked = 天数未达（写必然 403），claimed = 本月已领（写必然 409）——都不写。
		status := statuses[tier.Tier]
		if status == "locked" || status == "claimed" {
			continue
		}
		wrote = true // 发了写请求（无论成败），当日不再重复
		res, err := s.cfg.Upstream.GrowthRedeem(a, tier.Tier, "")
		switch {
		case err == nil:
			log.Printf("streak-bonus %s: ★ 兑换 %s 档（+%dc +%de 卡×%d 抽奖×%d）",
				label, tier.Tier, res.CreditGranted, res.EnergyGranted, res.CardsGranted, res.ChancesGranted)
		case upstream.IsRedeemAlreadyClaimed(err) || upstream.IsRedeemNotEnoughDays(err):
			// 服务端正常态：状态字段滞后，静默。
		default:
			active(err)
			log.Printf("WARN: streak-bonus %s: redeem %s: %v", label, tier.Tier, err)
		}
		if err != nil && !active(nil) {
			return wrote
		}
	}
	if !active(nil) {
		return wrote
	}
	// 抽奖：按当前 chances 全抽完（兑换刚发的次数已在服务端累加）。
	chances, err := s.cfg.Upstream.GrowthLotteryChances(a)
	if err != nil {
		active(err)
		log.Printf("WARN: streak-bonus %s: lottery-chances: %v", label, err)
		return wrote
	}
	if chances <= 0 {
		return wrote
	}
	if chances > lotteryDrawPerRoundCap {
		log.Printf("WARN: streak-bonus %s: 抽奖次数 %d 超过单轮上限 %d，本轮只抽 %d 次",
			label, chances, lotteryDrawPerRoundCap, lotteryDrawPerRoundCap)
		chances = lotteryDrawPerRoundCap
	}
	for i := 0; i < chances; i++ {
		if !active(nil) {
			return wrote
		}
		wrote = true
		res, err := s.cfg.Upstream.GrowthLotteryDraw(a, "") // 每次自动新 client_token
		if err != nil {
			active(err)
			if upstream.IsLotteryNoChance(err) || upstream.IsLotteryDisabled(err) {
				return wrote // 正常态：次数已用完 / 活动关闭，不再续抽
			}
			log.Printf("WARN: streak-bonus %s: lottery draw: %v", label, err)
			return wrote
		}
		log.Printf("streak-bonus %s: 🎲 第%d抽 %s（%s）", label, i+1, res.PrizeName, res.PrizeType)
	}
	log.Printf("streak-bonus %s: 抽奖完成 %d 次", label, chances)
	return wrote
}

// makeupMissed 本月漏签且有补签卡时自动补签（保住连登连续天数）。
// 从最近一天往回补（最近的最值钱），最多补到卡用光或本轮上限。
// 上游拒绝即停：注册前的日子同样是 0 分，无法与漏签区分，只能由拒绝兜底。
// 无卡 / 无漏签 / 查询失败均静默（不影响主流程）。
func (s *Scheduler) makeupMissed(a *auth.Auth, active func(error) bool) (*growthStreakFull, bool) {
	full, err := s.growthStreakFull(a)
	if err != nil {
		active(err)
		return nil, false
	}
	if full.MakeupCards.Balance <= 0 {
		return full, false
	}
	broken, err := s.heatmapBrokenDates(a, full.LaunchDate, full.Streak.MakeupDates)
	if err != nil || len(broken) == 0 {
		// heatmap 判据失败静默（不阻断后续兑换），不把失败算到会话守卫上。
		return full, false
	}
	label := logfmt.Label(a.UID, a.Nickname)
	n := full.MakeupCards.Balance
	if n > len(broken) {
		n = len(broken)
	}
	done := false
	for i := 0; i < n; i++ {
		if !active(nil) {
			break
		}
		if limit := s.MakeupCardsPerRound(); limit > 0 && i >= limit {
			log.Printf("streak-bonus %s: 本轮已用 %d 张补签卡（schedule.makeup_cards_per_round 上限），剩余漏签下一轮继续",
				label, i)
			break
		}
		d := broken[len(broken)-1-i]
		if err := s.cfg.Upstream.UseMakeupCard(a, d); err != nil {
			active(err)
			log.Printf("WARN: streak-bonus %s: 补签 %s 失败: %v", label, d, err)
			break
		}
		done = true
		log.Printf("streak-bonus %s: ★ 已用补签卡补签 %s（保连登）", label, d)
	}
	if done {
		return nil, true
	}
	return full, false
}
