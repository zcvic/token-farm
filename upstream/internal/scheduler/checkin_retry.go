// 签到延后补签：主批结束后把「上游瞬时拒绝」的账号排进内存队列，在 10 / 40 分钟
// 后各补签一次。
//
// 内联退避只等秒级，线上实测上游 `http 500 {"code":10001,"msg":"签到失败，请稍后重试"}`
// 需要分钟级沉降。两轮之后仍失败等下一个签到整点。
package scheduler

import (
	"context"
	"fmt"
	"log"
	"math/rand"
	"time"

	"workbuddy2api/internal/auth"
	"workbuddy2api/internal/logfmt"
	"workbuddy2api/internal/upstream"
)

var checkinLateRetryDelays = []time.Duration{10 * time.Minute, 40 * time.Minute}

// checkinRetryMinGap 补签时账号之间的最小间隔。
var checkinRetryMinGap = 2 * time.Second

// lateRetryWait 返回第 round 轮补签相对上一轮实际要睡的时长（绝对偏移之差）。
func lateRetryWait(round int, prev time.Duration, delays []time.Duration) time.Duration {
	return delays[round] - prev
}

// checkinOne 对单个 CN 账号执行一次签到（不含余额查询、不含 token 预刷新）。
//
// 判定走 CheckinReceipt 的四态（checked / already / pending / failed）。
func (s *Scheduler) checkinOne(a *auth.Auth, uid string) (CheckinStatus, error) {
	label := logfmt.Label(uid, a.Nickname)
	rec, err := s.cfg.Upstream.CheckinReceipt(a)
	switch rec.State {
	case upstream.CheckinChecked:
		s.cfg.Pool.NoteCheckinDone(uid)
		log.Printf("checkin %s: 签到成功%s", label, checkinCreditNote(rec))
		return CheckinOK, nil
	case upstream.CheckinAlready:
		s.cfg.Pool.NoteCheckinDone(uid)
		log.Printf("checkin %s: 今天已签到（幂等，本次未发积分）", label)
		return CheckinAlready, nil
	case upstream.CheckinPending:
		if s.authoritativeAlready(a, uid, label, "pending") {
			return CheckinAlready, nil
		}
		log.Printf("checkin %s: 上游处理中，稍后重试: %v", label, err)
		return CheckinFail, err
	}
	if s.authoritativeAlready(a, uid, label, "failed") {
		return CheckinAlready, nil
	}
	return CheckinFail, err
}

// authoritativeAlready 写请求失败/待重试后用 `checkin-activity-status` 复核
// 「今天是否已签到」。复核失败保持原判定。
func (s *Scheduler) authoritativeAlready(a *auth.Auth, uid, label, kind string) bool {
	act, aerr := s.cfg.Upstream.GetCheckinActivityStatus(a)
	if aerr != nil || !act.TodayCheckedIn {
		return false
	}
	s.cfg.Pool.NoteCheckinDone(uid)
	log.Printf("checkin %s: 上游 today_checked_in=true（连登 %d 天），本次 %s 判定改记已签到",
		label, act.StreakDays, kind)
	return true
}

// checkinCreditNote 回执里的积分说明：只有上游真带回 credit 才显示数字。
func checkinCreditNote(rec upstream.CheckinReceipt) string {
	if rec.CreditDelayed && (!rec.CreditKnown || rec.Credit == 0) {
		return "（积分延迟到账）"
	}
	if rec.CreditKnown {
		return fmt.Sprintf("（+%d 积分）", rec.Credit)
	}
	if rec.CreditDelayed {
		return "（积分延迟到账）"
	}
	return ""
}

// checkinWithRetry 执行签到，遇到上游瞬时失败按 checkinRetryDelays 原地退避重试。
func (s *Scheduler) checkinWithRetry(ctx context.Context, a *auth.Auth, uid string) (CheckinStatus, error) {
	st, err := s.checkinOne(a, uid)
	label := logfmt.Label(uid, a.Nickname)
	for i, delay := range checkinRetryDelays {
		if st != CheckinFail || !checkinRetryable(err) {
			return st, err
		}
		log.Printf("checkin %s: %v — %s 后重试(%d/%d)", label, err, delay, i+1, len(checkinRetryDelays))
		if !sleepCtx(ctx, delay) {
			return st, err
		}
		st, err = s.checkinOne(a, uid)
	}
	return st, err
}

// startCheckinLateRetry 把本轮瞬时失败的账号排进后台补签队列（按 uid 去重）。
func (s *Scheduler) startCheckinLateRetry(ctx context.Context, uids []string) {
	delays := append([]time.Duration(nil), checkinLateRetryDelays...)
	if len(uids) == 0 || len(delays) == 0 {
		return
	}
	s.retryMu.Lock()
	if s.retryPending == nil {
		s.retryPending = map[string]bool{}
	}
	var pending []string
	for _, uid := range uids {
		if !s.retryPending[uid] {
			s.retryPending[uid] = true
			pending = append(pending, uid)
		}
	}
	s.retryMu.Unlock()
	if len(pending) == 0 {
		return
	}
	log.Printf("[checkin] %d 个账号本轮瞬时失败，将在 %s、%s 后各补签一次（期间整点排程照常）",
		len(pending), delays[0], delays[len(delays)-1])
	go s.checkinLateRetryLoop(ctx, pending, delays, checkinRetryMinGap)
}

func (s *Scheduler) checkinLateRetryLoop(ctx context.Context, pending []string, delays []time.Duration, minGap time.Duration) {
	all := append([]string(nil), pending...)
	defer func() {
		s.retryMu.Lock()
		for _, uid := range all {
			delete(s.retryPending, uid)
		}
		s.retryMu.Unlock()
	}()
	prev := time.Duration(0)
	for round := 0; round < len(delays); round++ {
		if !sleepCtx(ctx, lateRetryWait(round, prev, delays)) {
			return
		}
		prev = delays[round]

		var still []string
		called := false
		for _, uid := range pending {
			if ctx.Err() != nil {
				return
			}
			// 已签（含用户自己签了、或上一轮补签成功）就不再打上游。
			if s.cfg.Pool.CheckinDoneToday(uid) {
				continue
			}
			a := s.cfg.Pool.AuthByUID(uid)
			if a == nil || a.RefreshTokenValue() == "" || a.IsGlobal() || a.SkipTasks {
				continue
			}
			st, ok := s.cfg.Pool.Status(uid)
			if !ok || st.Disabled || st.RealmUnavailable || s.cfg.Pool.RiskPaused(uid) {
				continue
			}
			if !s.cfg.Pool.TaskCurrent(a) || !s.taskAccessReady(a) {
				continue
			}
			if called && minGap > 0 {
				if !sleepCtx(ctx, minGap+time.Duration(rand.Int63n(int64(minGap)))) {
					return
				}
			}
			called = true
			current := a.AccessUnchanged()
			stStatus, err := s.checkinOne(a, uid)
			if !current() {
				continue
			}
			switch {
			case stStatus != CheckinFail:
				log.Printf("[checkin] 补签成功 %s（第 %d 轮 / 共 %d 轮）",
					logfmt.Label(uid, a.Nickname), round+1, len(delays))
			case checkinRetryable(err) || lateRetryable(err):
				still = append(still, uid)
			default:
				// 非瞬时错误：本轮就放弃它。
				log.Printf("[checkin] %s 补签遇到不可重试的错误，放弃补签（%v）",
					logfmt.Label(uid, a.Nickname), err)
			}
		}
		pending = still
		if len(pending) == 0 {
			return
		}
	}
	log.Printf("WARN: [checkin] 补签 %d 轮后仍有 %d 个账号失败（等下一个签到整点再试）：%s",
		len(delays), len(pending), joinUIDs(pending))
}

// joinUIDs 只打 uid 前 8 位。
func joinUIDs(uids []string) string {
	out := ""
	for i, u := range uids {
		if i > 0 {
			out += ", "
		}
		if len(u) > 8 {
			u = u[:8]
		}
		out += u
	}
	return out
}
