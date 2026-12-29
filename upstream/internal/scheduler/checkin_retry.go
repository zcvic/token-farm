// 签到延后补签：主批结束后把「上游瞬时拒绝」的账号排进内存队列，在 10 / 40 分钟
// 后各补签一次。
//
// 为什么需要独立于 checkinWithRetry 的内联退避：后者只等 5s/15s/60s，而线上实测
// 的上游形态是 `http 500 {"code":10001,"msg":"签到失败，请稍后重试"}`——这类要求
// 「稍后」的失败需要分钟级沉降，一分半内三次全败，之后就要等下一个签到整点
// （最长 12 小时），中间这段时间账号当天的签到就是没有的（漏一天就是断连登）。
//
// 为什么只有两轮：下一个签到整点是天然的第二次机会，再加轮次收益递减，而每轮都是
// 真实写调用。10 分钟覆盖「刚结算完的抖动」，40 分钟覆盖「上游处理慢」；两轮之后
// 仍失败基本是账号或上游的系统性问题，靠重试解决不了，落 WARN 让运维看见。
//
// 变量而非常量：测试要把它压到毫秒级，避免真等 40 分钟。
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

// checkinRetryMinGap 补签时账号之间的最小间隔。主批已有 checkinAccountDelay，
// 补签循环此前没有——一批号在同一秒打上游，正是「等距节拍」这种可识别特征。
// 实际间隔取 [gap, 2×gap) 里的随机值；变量：测试压到零。
var checkinRetryMinGap = 2 * time.Second

// lateRetryWait 返回第 round 轮补签相对上一轮实际要睡的时长。
//
// delays 是**从本批结束起算的绝对偏移**（10m、40m），所以每轮要睡的是与上一轮的
// 差值。写成函数是为了能被单测钉住：直接内联 `[round]-prev` 时，漏掉 `-prev` 只是
// 「第二轮从第一轮结束时起算」，行为差异藏在分钟级时间里，功能测试看不出来（实际
// 变成 10m 后 40m 再补，等于 50m 才补第二次）。
func lateRetryWait(round int, prev time.Duration, delays []time.Duration) time.Duration {
	return delays[round] - prev
}

// checkinOne 对单个 CN 账号执行一次签到（不含余额查询、不含 token 预刷新）。
//
// 判定走 CheckinReceipt 的四态（checked / already / pending / failed）：
//   - checked：本次真签上，落 NoteCheckinDone，日志带上回执里的真实积分；
//   - already：今天已签过（上游幂等拒绝），同样落 NoteCheckinDone，但日志明确
//     「本次没发积分」——旧代码把这两种都打成「签到成功」，面板据此显示 +100，
//     实际一个积分都没发；
//   - pending：上游说还在处理 / 稍后重试，可重试（交回上层退避与补签队列）；
//   - failed：终态失败，带 err 让调用方决定是否重试。
//
// 抽出来是为了让「排程主批」与「延后补签」共用同一份判据——两处各写一遍必然漂移，
// 而漂移的表现就是补签把幂等拒绝当成失败（白打写调用），或者把真失败当成已签
// （当天积分静默丢失）。
func (s *Scheduler) checkinOne(a *auth.Auth, uid string) (CheckinStatus, error) {
	label := logfmt.Label(uid, a.Nickname)
	rec, err := s.cfg.Upstream.CheckinReceipt(a)
	switch rec.State {
	case upstream.CheckinChecked:
		// 成功也落一行：此前静默，排查「签到到底跑没跑」时无迹可循（幂等行只在重复
		// 触发时出现，正常成功反而没有日志）。
		s.cfg.Pool.NoteCheckinDone(uid)
		log.Printf("checkin %s: 签到成功%s", label, checkinCreditNote(rec))
		return CheckinOK, nil
	case upstream.CheckinAlready:
		s.cfg.Pool.NoteCheckinDone(uid)
		log.Printf("checkin %s: 今天已签到（幂等，本次未发积分）", label)
		return CheckinAlready, nil
	case upstream.CheckinPending:
		// 上游明确「还在处理」：文案与 failed 区分开，但状态仍是可重试的失败，
		// checkinRetryable 按 HTTP 状态 / code 10001 决定要不要等。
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
// 「今天是否已签到」。5.13.2 客户端把 `today_checked_in` 当权威事实：用户可能
// 已在官方客户端签过，此时 daily-checkin 的 10001 只是幂等拒绝，不该记失败、
// 也不该排分钟级补签（补签会对已签账号反复打写接口）。
//
// 复核失败保持原判定：网络抖动时不能因为一次只读失败就把失败改记成成功。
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
// 没带回时不能补 0（会被读成「发了 0 分」），更不能硬编码 100；5.13.2 的
// credit_delayed 单独说明「延迟到账」，否则运维会把延迟当成没发积分。
func checkinCreditNote(rec upstream.CheckinReceipt) string {
	// 延迟到账优先于「0」：credit_delayed=true 时上游可能仍回 credit=0
	//（尚未结算），照抄会把「稍后到账」写成「发了 0 分」。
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

// checkinWithRetry 执行签到，遇到上游瞬时失败（HTTP 5xx / code 10001）按
// checkinRetryDelays 原地退避重试；ctx 取消立即返回最后一次结论。
//
// 秒级退避只覆盖「一闪而过」的抖动；分钟级的「请稍后重试」交给 startCheckinLateRetry。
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

// startCheckinLateRetry 把本轮瞬时失败的账号排进后台补签队列。
//
// 不阻塞调用方：runBatch 要等各任务返回才继续下一批，阻塞会让下一个整点的整批
// 任务被跳过。ctx 取消即退，不拖住优雅停机。
//
// 入口去重：手动签到与排程签到各自失败时会各排一次补签，同一个号不能被两条补签
// 队列重复打。队列退出后整批出队（见 checkinLateRetryLoop 的 defer）。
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
	// 节奏快照后作参数传进 goroutine：不在后台循环里读包级变量。
	go s.checkinLateRetryLoop(ctx, pending, delays, checkinRetryMinGap)
}

func (s *Scheduler) checkinLateRetryLoop(ctx context.Context, pending []string, delays []time.Duration, minGap time.Duration) {
	all := append([]string(nil), pending...) // 退出时整批出队（pending 会逐轮缩短）
	defer func() {
		s.retryMu.Lock()
		for _, uid := range all {
			delete(s.retryPending, uid)
		}
		s.retryMu.Unlock()
	}()
	prev := time.Duration(0)
	for round := 0; round < len(delays); round++ {
		// 延迟是**绝对偏移**（10m、40m），所以这里睡的是与上一轮的差值。
		if !sleepCtx(ctx, lateRetryWait(round, prev, delays)) {
			return // ctx 取消：停机，不补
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
			if a == nil || a.RefreshTokenValue() == "" || a.IsGlobal() {
				continue
			}
			// 与主批同一条跳过规则：禁用/风控暂停的账号不签（补签也不该绕过）。
			if st, ok := s.cfg.Pool.Status(uid); ok && (st.Disabled || s.cfg.Pool.RiskPaused(uid)) {
				continue
			}
			if called && minGap > 0 {
				if !sleepCtx(ctx, minGap+time.Duration(rand.Int63n(int64(minGap)))) {
					return
				}
			}
			called = true
			st, err := s.checkinOne(a, uid)
			switch {
			case st != CheckinFail:
				log.Printf("[checkin] 补签成功 %s（第 %d 轮 / 共 %d 轮）",
					logfmt.Label(uid, a.Nickname), round+1, len(delays))
			case checkinRetryable(err):
				still = append(still, uid)
			default:
				// 非瞬时错误（业务拒绝、session dead 等）：重试不会有不同结果，
				// 本轮就放弃它，免得每天多打几轮注定失败的写调用。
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

// joinUIDs 只打 uid 前 8 位：日志里出现完整 uuid 没有额外信息，短前缀与面板一致。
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
