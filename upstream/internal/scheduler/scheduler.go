// Package scheduler 定时任务：签到 / 活跃上报 / 猫猫旅行 / token keepalive / 开学季 / 夜猫子 六类独立排程。
// 签到成功后重新查余额，余额 > 0 的冷却账号自动解冻。
package scheduler

import (
	"context"
	"errors"
	"fmt"
	"log"
	"os"
	"sort"
	"sync"
	"sync/atomic"
	"time"

	"workbuddy2api/internal/auth"
	"workbuddy2api/internal/cst"
	"workbuddy2api/internal/logfmt"
	"workbuddy2api/internal/pool"
	"workbuddy2api/internal/upstream"
)

// Config 调度器依赖。
//
// 任务开关用「禁用」命名而非「启用」：零值 Config 即六类任务都启用（hours 回落默认），
// 与引入开关前的行为逐字一致（老调用方/老测试无需改动）。
type Config struct {
	AccountDelayMinSeconds int // scheduled accounts only; zero range keeps existing pacing
	AccountDelayMaxSeconds int
	RandomDelayMinutes     int    // 0 = exact hours; 1..60 = randomized slot offset
	RandomDelaySeed        string // private stable deployment identity; never logged
	Pool                   *pool.Pool
	Upstream               *upstream.Client
	CheckinHours           []int // 默认 [9, 21]
	TravelHours            []int // 默认 [9,21]：一趟派出 + 一趟领奖闭环
	ActivityHours          []int // 默认 [10]
	KeepaliveHours         []int // 默认 [22]
	SchoolHours            []int // 默认 [12]：开学季任务（迁移自系统 crontab）
	CatHours               []int // 默认 [1]：夜猫子任务（迁移自系统 crontab）
	// ActivityReportCount 每号每次活跃上报的条数：领猫前置需 5 次对话，
	// 默认 5 条同一 conversationId 内多轮上报把 chat_5 刷满；0/缺省=1 兼容旧行为。
	ActivityReportCount int

	// ExpiringSoonWindow 快过期积分窗口：签到查余额时，把到期时间 <= now+window 的
	// 套餐余额标记为"快过期"（pool 据此优先消耗，见 entry.creditsExpiring）。
	// <=0 时禁用分桶（全部归长期，行为与引入前一致）。默认建议 7*24h。
	ExpiringSoonWindow time.Duration

	// KeepaliveRefreshWindow 周期保活只刷新「剩余有效期 <= 该窗口」或已过期的凭证
	// （schedule.keepalive_refresh_window，默认 720h）。零值（未注入配置）在运行期
	// 回落到 keepaliveRefreshWindow。
	//
	// 为什么需要它：全量保活每天轮换一遍全池的 refresh token，无谓轮换等于无谓风险
	// （上游对 refresh 有频次限制，轮换出来的新 token 还要多写一次盘）。窗口过滤让
	// 大多数号在窗口外直接跳过。
	//
	// 手动「全部保活」（RunKeepaliveNow）**不受**该窗口影响：人点了按钮就是要全刷。
	KeepaliveRefreshWindow time.Duration

	// CheckinDisabled 显式关闭签到排程（对应 config 的 schedule.checkin_enabled=false）。
	// 禁用后不再有任何签到时点。旅行不再搭签到便车（已剥离为独立排程）。
	CheckinDisabled bool
	// TravelDisabled 显式关闭猫猫旅行排程（schedule.travel_enabled=false）。
	TravelDisabled bool
	// ActivityDisabled 显式关闭活跃上报排程（schedule.activity_enabled=false）。
	ActivityDisabled bool
	// KeepaliveDisabled 显式关闭 token 保活排程（schedule.keepalive_enabled=false）。
	KeepaliveDisabled bool
	// SchoolDisabled 显式关闭开学季任务排程（schedule.school_enabled=false）。
	SchoolDisabled bool
	// CatDisabled 显式关闭夜猫子任务排程（schedule.cat_enabled=false）。
	CatDisabled bool
}

// Scheduler 调度器。
type Scheduler struct {
	cfg Config

	// mu/adoptTried 领养当日失败记录：uid → 自然日（CST）。门槛未达的账号当日不再重试，
	// 避免同日多趟对上游重试轰炸；进程重启即清零（无需持久化）。
	mu         sync.Mutex
	adoptTried map[string]string

	// rewardClaimed 连登奖励按自然日（CST）领取标记：uid → 当日日期。已领/已尝试的账号
	// 当日不再重打 redeem（领取类写操作按天幂等，避免对上游重复写请求）；自然日 00:00
	// CST 重置（上游增长体系按 CST 自然日刷新，见 travelDay/cstZone）。进程重启即清零
	// （服务端幂等兜底：重启后当日重复 redeem 会拿 409 正常态，无副作用）。
	rewardClaimed map[string]string

	// checkinMu 串行化签到：定时入口与手动触发互斥，避免同一时刻重复打上游签到接口。
	checkinMu sync.Mutex

	// retryMu/retryPending 补签队列去重：手动与排程签到各自失败时会各排一次补签，
	// 同一个 uid 不能被两条队列重复打。只在进程内，队列退出即出队。
	retryMu      sync.Mutex
	retryPending map[string]bool

	// useMu/lastUse 同一账号最近一次被哪类任务批次开始处理（见 accountGate）。
	// 只服务跨任务间隔，不参与选号 / 冷却 / 权重。
	useMu   sync.Mutex
	lastUse map[string]accountUse

	// makeupPerRound 每轮连登管家最多用几张补签卡（0 = 不限，补到卡用光）。
	// atomic 读写，面板保存配置后可热改（schedule.makeup_cards_per_round）。
	//
	// 为什么要封顶：补签是**改账号历史**的写操作，一次把整月漏签全补上风险不可逆
	// （上游按日期逐条校验，拒绝即停也挡不住"多补了本不该补的日子"）。保守部署
	// 可以一轮只补一张，剩下的交给次日签到再补。
	makeupPerRound atomic.Int64

	// benefitGuardMu/benefitGuard 福利领取「本期已试过」记账（key = "gift|" + uid + "|" + end_time）。
	//
	// 为什么需要：上游福利 status 端点的 claimed 字段**可能恒为 false**（2026-10-20
	// 实测：已领过的号照样回 claimed:false），于是 Pending() 恒真 → 每次签到都重打
	// 一遍全池的 claim，白打请求却永远拿不到新发放。
	// 只记进程内：重启后每期再试一次，代价可接受（次数极少），也不会漏掉上游新开的期
	//（end_time 变了就是新 key）。
	benefitGuardMu sync.Mutex
	benefitGuard   map[string]bool
}

// New 构建。
func New(cfg Config) *Scheduler {
	if len(cfg.CheckinHours) == 0 {
		cfg.CheckinHours = []int{9, 21}
	}
	if len(cfg.TravelHours) == 0 {
		cfg.TravelHours = []int{9, 21}
	}
	if len(cfg.ActivityHours) == 0 {
		cfg.ActivityHours = []int{10}
	}
	if len(cfg.KeepaliveHours) == 0 {
		cfg.KeepaliveHours = []int{22}
	}
	if len(cfg.SchoolHours) == 0 {
		cfg.SchoolHours = []int{12}
	}
	if len(cfg.CatHours) == 0 {
		cfg.CatHours = []int{1}
	}
	// 0/缺省 = 1 条（兼容旧行为：每号每天 1 条上报点亮连登）。
	if cfg.ActivityReportCount <= 0 {
		cfg.ActivityReportCount = 1
	}
	return &Scheduler{cfg: cfg, adoptTried: make(map[string]string), rewardClaimed: make(map[string]string)}
}

// SetMakeupCardsPerRound 热改每轮补签卡上限；<0 视为 0（不限）。
func (s *Scheduler) SetMakeupCardsPerRound(n int) {
	if n < 0 {
		n = 0
	}
	s.makeupPerRound.Store(int64(n))
}

// MakeupCardsPerRound 当前每轮补签卡上限（0 = 不限）。
func (s *Scheduler) MakeupCardsPerRound() int { return int(s.makeupPerRound.Load()) }

// checkinRefreshSkew 签到前判定"token 是否临近过期"的时间窗口（10 分钟）。
// 长时间停机/容器长期停跑后 access token 往往已过期，不先刷新则签到必然 401 白跑。
const checkinRefreshSkew = 10 * time.Minute

// CheckinStatus 单账号签到结果状态。
type CheckinStatus string

const (
	CheckinOK      CheckinStatus = "ok"      // 签到成功
	CheckinAlready CheckinStatus = "already" // 上游判定今天已签到（幂等重复，视为正常）
	CheckinFail    CheckinStatus = "fail"    // 刷新 token / 签到 / 余额查询失败
	CheckinSkipped CheckinStatus = "skipped" // 禁用账号或无有效凭证，未参与
)

// CheckinOutcome 单账号签到结果（供手动签到回执与日志汇总）。
type CheckinOutcome struct {
	UID      string        `json:"uid"`
	Nickname string        `json:"nickname,omitempty"`
	Status   CheckinStatus `json:"status"`
	Credits  *int64        `json:"credits,omitempty"` // 签到后余额（余额查询成功才有值）
	Detail   string        `json:"detail,omitempty"`  // 失败/跳过原因（"已签到"不填）
}

// ErrBusy 已有一次签到正在执行（手动入口与定时撞车）。
var ErrBusy = errors.New("checkin already running")

// nextFire 返回 now 之后最近的一个整点触发时间；hours 为 CST 小时（0-23）。
//
// 钟点按 CST 解释：排程小时是上游自然日的小时，宿主时区一换（NAS / 海外 VPS），
// 同一份配置就落到不同时刻——UTC 主机上配 [10] 实际是 CST 18:00 跑。
func nextFire(now time.Time, hours []int) time.Time {
	var earliest time.Time
	for _, h := range hours {
		t := cst.NextAt(now, h, 0, 0)
		if earliest.IsZero() || t.Before(earliest) {
			earliest = t
		}
	}
	return earliest
}

// taskKind 调度任务类型。
type taskKind int

// slot 一个候选唤醒时刻（nextWake 的内部形状）。
type slot struct {
	at   time.Time
	kind taskKind
}

// schedule 一类任务的排程：小时表 + 该类的启用位。
type schedule struct {
	hours    []int
	kind     taskKind
	disabled bool
}

// schedules 六类任务的排程表（顺序即 kinds 的稳定顺序）。
func (s *Scheduler) schedules() []schedule {
	return []schedule{
		{s.cfg.CheckinHours, taskCheckin, s.cfg.CheckinDisabled},
		{s.cfg.TravelHours, taskTravel, s.cfg.TravelDisabled},
		{s.cfg.ActivityHours, taskActivity, s.cfg.ActivityDisabled},
		{s.cfg.KeepaliveHours, taskKeepalive, s.cfg.KeepaliveDisabled},
		{s.cfg.SchoolHours, taskSchool, s.cfg.SchoolDisabled},
		{s.cfg.CatHours, taskCat, s.cfg.CatDisabled},
	}
}

const (
	taskCheckin taskKind = iota
	taskTravel
	taskActivity
	taskKeepalive
	taskSchool
	taskCat
)

// nextWake 返回 now 之后最近的唤醒时刻，以及该时刻需要执行的全部任务。
// 多类任务若配到同一小时（如签到与旅行都含 9），该时刻多类任务需一并执行。
// 已显式禁用的任务不进候选（nextFire 对其零值返回零时间，nextWake 再跳过零时点）。
func (s *Scheduler) nextWake(now time.Time) (time.Time, []taskKind) {
	var slots []slot
	for _, sch := range s.schedules() {
		if sch.disabled {
			continue
		}
		slots = append(slots, slot{s.nextScheduledFire(now, sch), sch.kind})
	}
	var earliest time.Time
	for _, sl := range slots {
		if sl.at.IsZero() {
			continue
		}
		if earliest.IsZero() || sl.at.Before(earliest) {
			earliest = sl.at
		}
	}
	if earliest.IsZero() {
		return time.Time{}, nil
	}
	var kinds []taskKind
	for _, sl := range slots {
		if !sl.at.IsZero() && sl.at.Equal(earliest) {
			kinds = append(kinds, sl.kind)
		}
	}
	return earliest, kinds
}

// wakeupGraceDelay 迟到唤醒补跑的派发前网络宽限：Windows Modern Standby exit 后
// 网络栈/DNS 1-2s 才恢复（issue #152 实测 dial tcp lookup no such host 与
// Kernel-Power 507 standby exit ≤1s 重合），宽限 5s 覆盖 90%+ 唤醒场景。
// 只对迟到补跑生效（准点触发零延迟），零配置（分析报告裁定全套配置不成比例）。
// 测试可缩短（与 travelAccountDelay「测试可置 0」同口径）。
var wakeupGraceDelay = 5 * time.Second

// wakeupLateThreshold 迟到判定阈值：now 晚于槽位计划时刻超过 1s 才算迟到补跑。
// 毫秒级抖动（timer 正常触发的偏移量级）不算，避免准点触发被误宽限。
const wakeupLateThreshold = 1 * time.Second

// awaitWakeupGrace 迟到唤醒补跑派发前的网络宽限：槽位时刻已过点超过阈值
// （机器刚从睡眠唤醒）时先等满 wakeupGraceDelay 让网络栈/DNS 就绪再派发。
// 准点/阈值内抖动零延迟直接放行。ctx 取消立即返回 false（优雅停机不等宽限睡满，
// 本批放弃，下轮 nextWake 照旧从"现在"起算）。返回是否继续派发。
func awaitWakeupGrace(ctx context.Context, planned time.Time) bool {
	if late := time.Since(planned); late <= wakeupLateThreshold {
		return ctx.Err() == nil // 准点触发：零延迟放行
	}
	log.Printf("wakeup grace %s: late catch-up for slot %s", wakeupGraceDelay, planned.Format("15:04"))
	return sleepCtx(ctx, wakeupGraceDelay)
}

// ── 唤醒与补跑：睡眠 / 休眠跨过槽位 ─────────────────────────────
//
// 原实现用一个 `time.NewTimer(time.Until(next))` 直接睡到下一个槽位，而**定时器
// 走的是单调时钟，机器睡眠期间不推进**：睡眠结束后那个长 timer 只相当于「睡了
// 清醒时间的那么久」，槽位被整体顺延（macOS 实测：01:14 起睡 7h23m，09:00 的签到
// 到 15:02 仍没跑）；更糟的是 09:00 那一刻机器其实已经醒着，却因为没人再对一次
// **墙钟**而整段跳过 —— 一天里最重要的一次签到就这么没了。
//
// 两个对策：
//  1. waitForSlot 分段小睡（≤ slotPoll）并在每段醒来时重新对墙钟；
//  2. Run 用 cursor（已派发的最后一个槽位）而不是 time.Now() 作为起点，睡眠跨过的
//     多个槽位按时间顺序逐个补跑（超出 catchupWindow 的老槽位不补）。
var slotPoll = time.Minute

// nowFunc 取当前**墙钟**时间。抽成变量只为一件事：测试能拨表（模拟机器睡了一夜），
// 生产路径恒为 time.Now（与 wakeupGraceDelay 同口径：可注入、默认真实实现）。
var nowFunc = time.Now

// catchupWindow 补跑窗口：早于 now-catchupWindow 的槽位不再补跑（关机几天后不该把
// 几天的任务一次性全跑一遍）。
const catchupWindow = 24 * time.Hour

// waitForSlot 等到 planned（按**墙钟**判定）到点；ctx 取消返回 false。
//
// 为什么分段：见上方说明。Round(0) 去掉可能带上的单调读数，保证下面的差值是墙钟差。
func waitForSlot(ctx context.Context, planned time.Time) bool {
	planned = planned.Round(0)
	for {
		d := planned.Sub(nowFunc())
		if d <= 0 {
			return ctx.Err() == nil
		}
		if d > slotPoll {
			d = slotPoll
		}
		if !sleepCtx(ctx, d) {
			return false
		}
	}
}

// dueSlot 一个待补跑的槽位（时刻 + 同刻需要执行的全部任务）。
type dueSlot struct {
	planned time.Time
	kinds   []taskKind
}

// dueSlots 返回 (cursor, now] 之间的槽位，按时间升序；同一时刻的多类任务合并成
// 一批（与 nextWake 同口径）。cursor 是**已派发的最后一个槽位**，从它往后枚举才能
// 保证「睡过 21:00 与 01:00 之后，09:00 的签到仍在醒来时补上」。
func (s *Scheduler) dueSlots(cursor, now time.Time) []dueSlot {
	start := cursor.Round(0).Add(time.Nanosecond) // 严格晚于已派发的那个
	if !start.Before(now) {
		return nil
	}
	// 日界按 CST：day 只作为「哪一天」的载体传给 scheduledSlot，而 scheduledSlot
	// 内部用 cst.At 重新解释小时。这里必须同样按 CST 取日起点，否则宿主时区不是
	// UTC+8 时，枚举出的 day 序列与槽位实际所属的日期错位一天。
	var out []dueSlot
	for day := cst.At(start, 0, 0, 0); !day.After(now); day = day.AddDate(0, 0, 1) {
		for _, sch := range s.schedules() {
			if sch.disabled {
				continue
			}
			for _, h := range sch.hours {
				t := s.scheduledSlot(day, h, sch.kind)
				if !t.After(cursor.Round(0)) || t.After(now) {
					continue
				}
				out = append(out, dueSlot{planned: t, kinds: []taskKind{sch.kind}})
			}
		}
	}
	sort.SliceStable(out, func(i, j int) bool { return out[i].planned.Before(out[j].planned) })
	merged := make([]dueSlot, 0, len(out))
	for _, d := range out {
		if n := len(merged); n > 0 && merged[n-1].planned.Equal(d.planned) {
			merged[n-1].kinds = append(merged[n-1].kinds, d.kinds...)
			continue
		}
		merged = append(merged, d)
	}
	return merged
}

// Run 主循环，阻塞直到 ctx 取消。
func (s *Scheduler) Run(ctx context.Context) {
	// cursor：已派发的最后一个槽位（不是 time.Now()）。见上方「唤醒与补跑」。
	cursor := nowFunc()
	for {
		// ① 先补齐睡眠 / 休眠期间跨过的槽位（可能不止一个，按时间顺序）。
		for _, d := range s.dueSlots(cursor, nowFunc()) {
			if late := nowFunc().Sub(d.planned); late > catchupWindow {
				log.Printf("skip stale slot %s (%.0fh late, beyond catch-up window)",
					d.planned.Format("15:04"), late.Hours())
				cursor = d.planned
				continue
			}
			log.Printf("catch-up slot %s: %d task(s) late by %s",
				d.planned.Format("15:04"), len(d.kinds), nowFunc().Sub(d.planned).Round(time.Second))
			// 迟到补跑前的网络宽限（见 awaitWakeupGrace）。
			if !awaitWakeupGrace(ctx, d.planned) {
				return
			}
			s.runBatch(ctx, d.kinds)
			cursor = d.planned
		}
		// ② 再等下一个槽位：分段小睡、每段重新对墙钟（睡眠跨过槽位也能按时发现）。
		next, kinds := s.nextWake(cursor)
		if next.IsZero() {
			// 六类任务全部禁用：不空转，只等退出信号。
			<-ctx.Done()
			return
		}
		if !waitForSlot(ctx, next) {
			return // ctx 取消
		}
		// 同一个窗口判定也要管到这一条：机器关机/离线一周后，睡前列的**那一个**
		// 槽位（next）同样是陈旧的，不能因为它走的是「正常等待」这条路就补跑。
		if late := nowFunc().Sub(next); late > catchupWindow {
			log.Printf("skip stale slot %s (%.0fh late, beyond catch-up window)",
				next.Format("15:04"), late.Hours())
			cursor = next
			continue
		}
		// 到点任务在排程时确定（不依赖唤醒时刻的小时数），迟到唤醒也不会漏跑。
		// 迟到唤醒（睡眠跨过槽位时刻）先等网络宽限：唤醒瞬间 DNS 未就绪，零宽限
		// 派发等于把唯一一次补跑机会打在注定失败的窗口里（issue #152）；准点触发
		// 零延迟不受影响。
		if !awaitWakeupGrace(ctx, next) {
			return // ctx 取消：放弃本批，优雅退出
		}
		s.runBatch(ctx, kinds)
		cursor = next
	}
}

// accountTaskGap 同一账号被**不同任务批次**处理时的最小开始间隔。
//
// 为什么需要：签到与猫猫旅行的默认时点相同（都是 9 / 21 点）。当
// schedule.account_delay_max_seconds=0（默认）时，runBatch 把同刻的多类任务
// **并行**派发；两个遍历都按 UID 排序取号，且首个账号都零延迟，于是排第一的
// 账号会在同一秒被「签到 + 查余额」和「旅行 buddy-info/status/quota/open」两串
// 请求同时打中，上游回 429 `{"error_msg":"Too Many Requests"}`——任务记录里
// 就是一条「余额查询 · upstream soft_rate」。
//
// 本闸门只约束**跨批次**：同一批次内部仍由各自的 accountGap 控节奏，不同账号
// 之间也仍然并行（不把整批任务串行化）。测试可置 0（与 travelAccountDelay 同口径）。
var accountTaskGap = 3 * time.Second

// checkinBalanceDelay 签到调用与随后余额查询之间的间隔。
//
// checkinAll 在 daily-checkin 返回后**立即**发 get-user-resource：同账号两次
// billing 请求贴在同一秒里，上游对余额接口的限流更紧时第二次就 429。余额查询是
// 只读的、失败只丢一次刷新（fail_resource），所以这里宁慢一秒。
var checkinBalanceDelay = 1 * time.Second

// accountUse 账号最近一次处理的预约（taskKind + 开始时刻），供 accountGate 用。
type accountUse struct {
	kind taskKind
	at   time.Time
}

// accountGate 预约账号 uid 在 kind 这一批里的开始时刻：与上一次**其它批次**的
// 处理至少隔 accountTaskGap；同一批次内直接放行。返回 false 表示 ctx 已取消。
//
// 写入的是**预约时刻**而不是「刚处理完的时刻」：多个并发批次因此会按顺序排队
// （第二批复用「上一批 + gap」，第三批再顺延），不会同时醒在同一秒。
func (s *Scheduler) accountGate(ctx context.Context, uid string, kind taskKind) bool {
	if accountTaskGap <= 0 {
		return ctx.Err() == nil
	}
	s.useMu.Lock()
	if s.lastUse == nil {
		s.lastUse = make(map[string]accountUse)
	}
	now := time.Now()
	prev, seen := s.lastUse[uid]
	next := now
	if seen && prev.kind != kind && prev.at.Add(accountTaskGap).After(now) {
		next = prev.at.Add(accountTaskGap)
	}
	s.lastUse[uid] = accountUse{kind: kind, at: next}
	s.useMu.Unlock()
	if wait := time.Until(next); wait > 0 {
		return sleepCtx(ctx, wait)
	}
	return ctx.Err() == nil
}

// runBatch 并行派发一批任务（同一唤醒时刻的多类任务），等全部完成返回。
// 供 Run 主循环与测试使用；ctx 取消时由各任务内部的 sleepCtx 快速收尾。
func (s *Scheduler) runBatch(ctx context.Context, kinds []taskKind) {
	// Account staggering also serializes coincident task types. Otherwise two
	// independent batches can operate on different accounts at the same time.
	if s.cfg.AccountDelayMaxSeconds > 0 {
		for _, kind := range kinds {
			if ctx.Err() != nil {
				return
			}
			s.dispatch(ctx, kind)
		}
		return
	}
	var wg sync.WaitGroup
	for _, k := range kinds {
		wg.Add(1)
		go func(k taskKind) {
			defer wg.Done()
			s.dispatch(ctx, k)
		}(k)
	}
	wg.Wait()
}

// dispatch 按任务类型分发到对应执行函数。脚本类（school/cat）失败只记 WARN、
// 不影响其余任务继续执行（与现有各任务"单账号失败不阻断遍历"同口径）。
// ctx 传导给带账号间限速的遍历（取消时立即放弃剩余账号），纯脚本类任务不感知。
func (s *Scheduler) dispatch(ctx context.Context, k taskKind) {
	ctx = context.WithValue(ctx, scheduledAccountKey{}, true)
	switch k {
	case taskCheckin:
		s.runCheckinNow(ctx)
	case taskTravel:
		s.runTravel(ctx)
	case taskActivity:
		s.runActivity(ctx)
	case taskKeepalive:
		// 排程路径传 selective=true：只刷临期，避免每天全量轮换 refresh token
		// （无谓轮换 = 无谓风险，且上游对 refresh 有频次限制）。
		s.runKeepalive(ctx, true, false)
	case taskSchool:
		s.runSchool(ctx)
	case taskCat:
		s.runCat(ctx)
	}
}

// RunCheckinNow 定时触发的立即签到：逐账号结果由 CheckinAll 记日志，此处只兜住"撞车跳过"。
func (s *Scheduler) RunCheckinNow() { s.runCheckinNow(context.Background()) }

func (s *Scheduler) runCheckinNow(ctx context.Context) {
	if _, err := s.checkinAll(ctx); err != nil {
		log.Printf("scheduled checkin skipped: %v", err)
	}
}

// checkinAccountDelay 相邻账号之间的最小间隔（issue #256）。
//
// 12 个账号一轮里，3 个国内版的签到请求落在 3 秒窗口内，上游直接回
// `http 500 {"code":10001,"msg":"签到失败，请稍后重试"}`；同一批账号当天稍后
// 手动单独点击全部成功，因此不是账号问题而是短时并发被限流。串行 + 固定间隔
// 把一轮 12 个号摊到 30 秒以上，远低于上游限流窗口。
// 配置了 account-delay-min/max 的定时遍历会在此基础上再叠加随机抖动（accountGap）。
// 测试可置 0。
// 2026-12-17 风控复盘：签到不再只图快。旧值 3s 在几十个号时仍会形成持续扫描；
// 默认提高到 5s，配置了 account_delay_min/max 时 accountGap 还会在这个基线上叠加。
var checkinAccountDelay = 5 * time.Second

// checkinRetryDelays 签到遇到上游瞬时拒绝时的退避序列（issue #256）。
//
// 只对 HTTP 5xx 与业务码 10001 生效；"今天已签到"（同样是 10001）在判定前已按
// 幂等成功处理，不会走到这里。重试次数 = len(checkinRetryDelays)，全部失败才
// 记 fail_checkin。测试可置空。
var checkinRetryDelays = []time.Duration{5 * time.Second, 15 * time.Second, 60 * time.Second}

// checkinRetryable 报告签到错误是否属于明确的服务端故障（HTTP 5xx）。
// 2026-12-17 风控复盘：业务码 10001 的「签到失败，请稍后重试」是歧义的软拒绝，
// 也可能是风控在礼貌劝退；以前把 HTTP 400 + 10001 也自动重试 3 次（5/15/60s），
// 会把一次可疑请求放大成四次。现在只对明确的 5xx 重试，10001 一律如实报失败，
// 由用户稍后手动重试或等下一轮定时。HTTP 5xx 即使响应体夹带 10001 仍是服务端故障。
func checkinRetryable(err error) bool {
	var ue *upstream.Error
	if !errors.As(err, &ue) {
		return false
	}
	if ue.Status >= 500 && ue.Status <= 599 {
		return true
	}
	return false
}

// CheckinAll 全量签到：按需刷新 token → daily-checkin → 查余额 → 解冻冷却账号。
// 冷却中的账号也参与（签到就是为了解冻它们）；禁用的跳过。
// 同一时刻只允许一次签到在跑，重复调用返回 ErrBusy（防止手动触发与定时撞车重复打上游）。
//
// session dead 走 Pool.NoteSessionDead 的**连续计数**语义（与 keepalive 一致）：
// 一次刷新失败不再立即杀号，连续 sessionDeadThreshold 次才禁用，刷新成功清计数。

// BalanceOutcome 单个账号的余额刷新结果（供 POST /v1/balance/refresh 回执）。
type BalanceOutcome struct {
	UID      string `json:"uid"`
	Nickname string `json:"nickname,omitempty"`
	Credits  *int64 `json:"credits,omitempty"`
	Expiring *int64 `json:"expiring,omitempty"`
	Error    string `json:"error,omitempty"`
}

// RefreshBalances 对全池账号执行一次余额刷新（**不签到、不改 token**）。
//
// 为什么需要这个入口：上游的 credits 只在签到定时任务（checkin_hours，默认
// 9/21 点）里刷新，而 /status 与面板读的是那个快照 —— 两次签到之间余额变化
// 反映不到界面（企业账号的周期额度尤其明显：周期内消耗变化不会自己出现）。
// 手动触发一次刷新即可让状态与上游真实值对齐。
//
// 与 checkinAll 的差异：只查余额，不发起签到。企业账号签不了（400 code=10001），
// 个人账号签到有副作用，两者都不该被"刷新余额"连带触发。
// 企业账号的额度由 UserResourceDetailed 内的企业分支处理
// （remain = limitNum - credit，见 internal/upstream/enterprise_usage.go）。
func (s *Scheduler) RefreshBalances() []BalanceOutcome {
	statuses := s.cfg.Pool.List()
	out := make([]BalanceOutcome, 0, len(statuses))
	for _, st := range statuses {
		if st.Disabled {
			continue
		}
		a := s.cfg.Pool.AuthByUID(st.UID)
		if a == nil || a.RefreshTokenValue() == "" {
			continue
		}
		oc := BalanceOutcome{UID: st.UID, Nickname: st.Nickname}
		remain, buckets, err := s.cfg.Upstream.UserResourceDetailed(a, s.cfg.ExpiringSoonWindow)
		if err != nil {
			oc.Error = err.Error()
			log.Printf("balance-refresh %s: %v", logfmt.Label(st.UID, st.Nickname), err)
			out = append(out, oc)
			continue
		}
		// 写回池状态：与签到路径同口径，保证 /status 与选号用的都是新值。
		s.cfg.Pool.SetCreditsDetailed(st.UID, remain, buckets.Expiring)
		s.cfg.Pool.SetExpiryFirstAt(st.UID, buckets.FirstExpiryAt)
		r := remain
		oc.Credits = &r
		e := buckets.Expiring
		oc.Expiring = &e
		out = append(out, oc)
	}
	return out
}

func (s *Scheduler) CheckinAll() ([]CheckinOutcome, error) {
	return s.checkinAll(context.Background())
}

func (s *Scheduler) checkinAll(ctx context.Context) ([]CheckinOutcome, error) {
	if !s.checkinMu.TryLock() {
		return nil, ErrBusy
	}
	defer s.checkinMu.Unlock()

	statuses := s.cfg.Pool.List()
	out := make([]CheckinOutcome, 0, len(statuses))
	var okN, alreadyN, failCheckinN, failResourceN, skipN int
	// lateRetry 收集本轮「瞬时失败」的账号，主批结束后交给 startCheckinLateRetry
	// 在 10/40 分钟后补签（分钟级沉降，见 checkin_retry.go）。
	var lateRetry []string
	first := true
	// pace 相邻账号之间的间隔：签到与只读余额查询都会打上游，global 账号也要限速。
	// 返回 false 表示 ctx 已取消。
	pace := func() bool {
		if first {
			first = false
			return true
		}
		return sleepCtx(ctx, s.accountGap(ctx, checkinAccountDelay))
	}
	for _, st := range statuses {
		oc := CheckinOutcome{UID: st.UID, Nickname: st.Nickname}
		if st.Disabled || s.cfg.Pool.RiskPaused(st.UID) {
			oc.Status, oc.Detail = CheckinSkipped, "disabled"
			skipN++
			out = append(out, oc)
			continue
		}
		a := s.cfg.Pool.AuthByUID(st.UID)
		if a == nil || a.RefreshTokenValue() == "" {
			oc.Status, oc.Detail = CheckinSkipped, "no credentials"
			skipN++
			out = append(out, oc)
			continue
		}
		// 账号级「不参与任务」（issue #437）：企业账号没有个人成长体系，签到恒
		// 400/10001；它在池里照常转发，但任何定时任务都不该再打它。
		if a.SkipTasks {
			oc.Status, oc.Detail = CheckinSkipped, "skip_tasks"
			skipN++
			out = append(out, oc)
			continue
		}
		// D4 门控：realm=global 账号无 CN 签到体系/任务中心。
		// 经 auth.Realm() 统一判定：逃生门（global.enabled=false）下 global 账号被降级为 cn、
		// 按 CN 处理——这是 D5 逃生门的刻意语义（纯 CN 部署锁死一切 global），与引用处一致。
		//
		// 但「无签到体系」是 2026-09 的判断，2026-10 复验发现国际版两个端点都存在
		// （checkin-activity-status 200 / daily-checkin 在活动未开时 400 10001）——
		// 见 checkin_global.go。所以这里不再一刀切跳过，而是走 fail-closed 的
		// 「先查状态、仅 active 且未签才 claim」。
		if a.IsGlobal() {
			oc.Status, oc.Detail = CheckinSkipped, "global"
			skipN++
			if !pace() {
				return out, ctx.Err()
			}
			if !s.accountGate(ctx, st.UID, taskCheckin) {
				return out, ctx.Err()
			}
			// 签到按状态门控（见 checkinGlobal）。
			s.checkinGlobal(a)
			// **只读**余额必须刷新：否则 pool 里的 credits 恒 0，weightOf 的
			// 「余额 / 快过期」两个因子对 global 完全失效，选号退化成纯轮询（issue #228）。
			// UserResourceDetailed 只调 billing/meter 只读接口，不碰签到，
			// 风控语义与 D4 门控一致。
			if !sleepCtx(ctx, checkinBalanceDelay) {
				return out, ctx.Err()
			}
			if remain, buckets, err := s.cfg.Upstream.UserResourceDetailed(a, s.cfg.ExpiringSoonWindow); err != nil {
				log.Printf("user-resource(global) %s: %v", logfmt.Label(st.UID, st.Nickname), err)
			} else {
				s.cfg.Pool.ReenableIfCredits(st.UID, remain)
				s.cfg.Pool.SetCreditsDetailed(st.UID, remain, buckets.Expiring)
				s.cfg.Pool.SetExpiryFirstAt(st.UID, buckets.FirstExpiryAt)
				oc.Credits = &remain
			}
			out = append(out, oc)
			continue
		}
		if !pace() {
			return out, ctx.Err()
		}
		if ctx.Err() != nil {
			return out, ctx.Err()
		}
		if !s.accountGate(ctx, st.UID, taskCheckin) {
			return out, ctx.Err()
		}
		// 停机跨过 token 有效期（关机过夜/容器长期停跑）时先补一次刷新，否则签到必然 401 白跑。
		if a.NeedsRefresh(checkinRefreshSkew) {
			if err := s.cfg.Upstream.RefreshToken(a); err != nil {
				log.Printf("checkin %s refresh: %v", logfmt.Label(st.UID, st.Nickname), err)
				var ue *upstream.Error
				if errors.As(err, &ue) && ue.Kind == upstream.ErrSessionDead {
					if s.cfg.Pool.NoteSessionDead(st.UID) {
						log.Printf("WARN: checkin %s: 连续 %d 次 12153 session dead — 禁用", logfmt.Label(st.UID, st.Nickname), pool.SessionDeadThreshold())
					}
				}
				// 刷新只是"提前补票"：token 若仍有效，继续照常签到（否则刷新接口抖动
				// 会让本可成功的签到被白白跳过）；真正过期才判定失败。
				if a.NeedsRefresh(0) {
					oc.Status, oc.Detail = CheckinFail, "refresh: "+err.Error()
					failCheckinN++
					out = append(out, oc)
					continue
				}
			} else {
				a.BackfillRealm() // 老 auth 空 realm → 落盘前补标识（幂等：已有不动）
				if err := a.SaveAtomic(); err != nil {
					// 刷新成功但落盘失败：重启会用旧 token，必须暴露。
					log.Printf("checkin %s save: %v", logfmt.Label(st.UID, st.Nickname), err)
				}
			}
		}
		// 签到返回错误（含"今天已签到"）也继续查余额：余额恢复即可解冻账号。
		// 瞬时失败（HTTP 5xx / 10001）先在原地退避重试，避免错过当天签到；
		// 秒级退避仍失败的排进分钟级补签队列（lateRetry）。
		if cs, err := s.checkinWithRetry(ctx, a, st.UID); err != nil {
			oc.Status = CheckinFail
			oc.Detail = err.Error()
			log.Printf("checkin %s: %v", logfmt.Label(st.UID, st.Nickname), err)
			if checkinRetryable(err) {
				lateRetry = append(lateRetry, st.UID)
			}
		} else {
			oc.Status = cs
		}
		// 签到与余额查询之间留出间隔：两次 billing 请求贴在同一秒时，第二次
		// （get-user-resource）容易被上游 soft_rate 429。只读查询失败只丢一次刷新，
		// 慢这一点比每天一条 429 划算。取消时放弃本号（与 pace 同口径）。
		if !sleepCtx(ctx, checkinBalanceDelay) {
			return out, ctx.Err()
		}
		// 分桶查余额：快过期窗口内的积分单独标记，pool 优先消耗（issue:积分过期）。
		// ExpiringSoonWindow<=0 时退化为纯总量（与引入前一致）。
		remain, buckets, err := s.cfg.Upstream.UserResourceDetailed(a, s.cfg.ExpiringSoonWindow)
		if err != nil {
			log.Printf("user-resource %s: %v", logfmt.Label(st.UID, st.Nickname), err)
			oc.Status = CheckinFail
			oc.Detail = joinDetail(oc.Detail, "resource: "+err.Error())
			failResourceN++
			out = append(out, oc)
			continue
		}
		s.cfg.Pool.ReenableIfCredits(st.UID, remain)
		s.cfg.Pool.SetCreditsDetailed(st.UID, remain, buckets.Expiring)
		s.cfg.Pool.SetExpiryFirstAt(st.UID, buckets.FirstExpiryAt)
		oc.Credits = &remain
		switch oc.Status {
		case CheckinOK:
			okN++
		case CheckinAlready:
			alreadyN++
		default:
			failCheckinN++
		}
		out = append(out, oc)
	}
	// fail 保留原有语义（签到 + 余额查询失败合计）供既有解析器/面板统计口径不变；
	// 末尾追加拆分字段，排障时能直接区分「上游限流」与「账号/余额异常」。
	log.Printf("checkin done: total=%d ok=%d already=%d fail=%d skipped=%d fail_checkin=%d fail_resource=%d",
		len(statuses), okN, alreadyN, failCheckinN+failResourceN, skipN, failCheckinN, failResourceN)
	// 分钟级补签：只排「瞬时失败」（HTTP 5xx / code 10001）。业务拒绝重试必然同样
	// 失败，排进去只会每天多打几轮无效写调用。后台 goroutine，不阻塞本函数返回。
	s.startCheckinLateRetry(ctx, lateRetry)
	// 连登管家（streak.go）：补签 → 礼包 → 全档兑换 → 抽完次数。
	// 挂在这里而不是活跃上报之后：activity 关闭、上报失败或不足条数时也要能领
	//（A-5「成长奖励与 activity 解耦」）。幂等，一天多跑几趟只是多几次只读。
	s.RunStreakBonusNow()
	return out, nil
}

// joinDetail 拼接多段原因，避免后一段覆盖前一段的失败信息。
func joinDetail(existing, add string) string {
	if existing == "" {
		return add
	}
	return existing + "; " + add
}

// RunActivityNow 立即对池内所有可用账号执行对话活跃上报。
// 禁用账号跳过；无 AccessToken 的跳过；账号间限速 activityAccountDelay。
// CN 与 global 账号**都上报**（PR #45 实测国际版 /v2/report 可用）；单账号失败
// 只记 WARN 不影响遍历。
//
// 每号上报 N 条（ActivityReportCount，默认 5）：N 条共用同一 conversationId
// （wb2api-<ms>），模拟同一会话内 N 轮对话——这是领养猫（buddy/first）对话量
// 门槛的实测刷法（chat_5 前置需 5 次对话）。requestId 各条独立（同会话多轮）。
// 账号内 N 条之间间隔 activityReportGap（1.5s）避免秒发触发风控。
//
// 0/缺省 ActivityReportCount = 1 条，兼容旧行为（仅点亮连登 + 解锁 first_buddy）。
//
// 上报成功后：① streak 自检（回读连登，发现「200 但静默丢弃」）；
// ② 无猫账号立即重试领养（travelAdoptForce）——对话量刚补满的新状态，不算重试，
// 豁免 adoptTriedToday 当日防抖（旅行排程 09 点已领养过且 skip，10 点上报补满后
// 不能依赖下一轮旅行领养，就地闭环）。
// RunActivityNow 立即对池内所有可用账号执行对话活跃上报（无 ctx 的外部入口：
// cmd/activity 一次性触发、测试）。内部走 runActivity，取背景 ctx（不可取消，
// 语义与引入前 time.Sleep 版一致）。
func (s *Scheduler) RunActivityNow() {
	s.runActivity(context.Background())
}

// runActivity 活跃上报遍历，随 ctx 取消立即退出。
func (s *Scheduler) runActivity(ctx context.Context) {
	count := s.cfg.ActivityReportCount
	first := true
	for _, st := range s.cfg.Pool.List() {
		if st.Disabled || s.cfg.Pool.RiskPaused(st.UID) {
			continue
		}
		a := s.cfg.Pool.AuthByUID(st.UID)
		if a == nil || a.AccessTokenValue() == "" {
			continue
		}
		if a.SkipTasks {
			continue // 账号级「只转发、不跑任务」（issue #437）
		}
		// global 账号同样上报（PR #45 实测国际版 /v2/report 在 workbuddy.ai 上 code=0 OK，
		// 点亮连登）；realmBase 路由/头由 upstream.billingJSON/BillingHeaders 按 realm 切。
		// 单账号失败只记 WARN 不影响遍历（下方 report err → break 该号 → continue 下号）。
		if !first {
			if !sleepCtx(ctx, s.accountGap(ctx, activityAccountDelay)) {
				return // 优雅停机：不等限速睡满，剩余账号下轮再报
			}
		}
		first = false
		if !s.accountGate(ctx, st.UID, taskActivity) {
			return // ctx 取消：剩余账号下轮再报
		}
		// N 条共用同一 conversationId（同会话），requestId 各自独立（每条一个）。
		cid := fmt.Sprintf("wb2api-%d", time.Now().UnixMilli())
		ok := 0
		for i := 1; i <= count; i++ {
			rid := fmt.Sprintf("%s-r%d", cid, i)
			if err := s.cfg.Upstream.ReportChatActivity(a, cid, rid); err != nil {
				log.Printf("activity %s: report %d/%d: %v", logfmt.Label(a.UID, a.Nickname), i, count, err)
				break // 本号上报失败：不再续发，streak 自检无意义
			}
			log.Printf("activity %s: report %d/%d ok", logfmt.Label(a.UID, a.Nickname), i, count)
			ok++
			if i < count {
				// 账号内 5 条之间间隔，避免秒发风控；取消时立即放弃本号剩余条数。
				if !sleepCtx(ctx, activityReportGap) {
					return
				}
			}
		}
		if ok < count {
			continue // N 条未发满：streak 自检与领养均无意义，下个账号
		}
		s.checkActivityStreak(a) // N 条全发满 → 回读 streak 自检（只留结论行）
		s.travelAdoptForce(a)    // 无猫账号对话量刚补满 → 立即重试领养（豁免防抖）
		// 连登兑换/抽奖**不在这里**：已移到签到排程末尾（RunStreakBonusNow，见
		// streak.go）。activity 只管点亮连登与自检——否则 activity 一关、上报失败
		// 或不足 ActivityReportCount 条，兑换/抽奖就整天不跑（A-5）。
	}
}

// checkActivityStreak 上报成功后回读连登天数（只读 oracle，发现静默失败）。
// 背景：REPORT-active-map.md §2 实测「上报 200 但静默丢弃」（缺 userId 时 progress 不动），
// 上报 200 ≠ streak 计分——需要回读验证闭环。
// 异常检测口径：days==0 → warn（report OK but streak.days=0 (silent drop?)）；
// GET 失败 → warn 但不影响主流程（上报本身已成功，按天幂等，不做重试）。
// 日志每号一行、一眼可 grep：`activity %s: streak days=%d`（成功也打，方便对账）。
// 返回 true 表示「上报 OK 但 streak 可疑」（days==0 或回读失败），供测试断言。
func (s *Scheduler) checkActivityStreak(a *auth.Auth) bool {
	days, err := s.cfg.Upstream.GrowthStreak(a)
	if err != nil {
		log.Printf("WARN: activity %s: streak check failed (report OK): %v", logfmt.Label(a.UID, a.Nickname), err)
		return true
	}
	if days == 0 {
		log.Printf("WARN: activity %s: report OK but streak.days=0 (silent drop?)", logfmt.Label(a.UID, a.Nickname))
		return true
	}
	log.Printf("activity %s: streak days=%d", logfmt.Label(a.UID, a.Nickname), days)
	return false
}

// claimGrowthRewards 手动/兼容入口：对单账号执行一次连登管家全链。
//
// 主体已迁到 streak.go 的 streakBonusAccount（补签 → 礼包 → 全档兑换 → 抽完次数），
// 这里只保留两件旧语义，供面板手动触发与既有调用方复用：
//   - global 跳过（连登链只服务 CN；礼包另由 RunStreakBonusNow 的 global 分支处理）；
//   - 当日幂等闸（同一账号当日只跑一轮，避免手动连点对上游重复写）。
//
// 注意：签到排程走的是 RunStreakBonusNow（不设闸——它本身幂等，且签到一天两趟
// 需要第二趟也能补上第一趟失败的那一档）。
func (s *Scheduler) claimGrowthRewards(a *auth.Auth) {
	if a == nil || a.AccessTokenValue() == "" {
		return
	}
	// global 门控：连登奖励/抽奖链只服务 CN。国际版 /activity/growth/* 端点虽同构存在
	// （/tmp/analysis-global-credit.md §1.1：lottery/streak/redeem 在国际版上线），但真实
	// global 新账号 GET /activity/growth/streak 返回 500（实测 sliverkiss）——链上第一步就
	// 拿不到 days，无法挑档；且 streak 500 会每趟刷 WARN 污染日志。结论：证据不足，跳过
	// global（不发起任何领取类调用）。CN 账号无此问题（CN streak 200 days=N）。
	if a.IsGlobal() {
		return
	}
	if s.rewardClaimedToday(a.UID) {
		return // 当日已领过一轮，跳过（按天幂等）
	}
	// 只有真的发过写请求（补签/兑换/抽奖）才标记当日已处理：全 locked 且无存量
	// 抽奖次数时什么都没写，留出「下一趟补上刚解锁的档位」的余地。
	if s.streakBonusAccount(a) {
		s.markRewardClaimed(a.UID)
	}
}

// growthEligibleTier 按当前连登天数挑选「尚未领取且达标」的最高档位。
// 返回 "" 表示无可领档（未达标或全部已领），调用方据此跳过 redeem（正常态）。
//
// 注意：**排程已不再用它**（A-3 改成遍历 tiers 全档兑换，见 streakBonusAccount）。
// 保留是因为面板侧的「下一档还差几天」展示与单测仍按这个口径描述档位选择。
func growthEligibleTier(days int, rs *upstream.GrowthRedemptionStatus) string {
	if rs == nil {
		return ""
	}
	// 档位按 days 升序，从高到低挑最高的已达标未领档。
	for i := len(rs.Tiers) - 1; i >= 0; i-- {
		sp := rs.Tiers[i]
		if days >= sp.Days && !rs.Claimed(sp.Tier) {
			return sp.Tier
		}
	}
	return ""
}

// rewardClaimedToday 该账号当日是否已处理过连登奖励领取（自然日 CST）。
func (s *Scheduler) rewardClaimedToday(uid string) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.rewardClaimed[uid] == travelDay(time.Now())
}

// markRewardClaimed 记录该账号当日已处理连登奖励领取。
func (s *Scheduler) markRewardClaimed(uid string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.rewardClaimed[uid] = travelDay(time.Now())
}

// keepaliveRefreshWindow 保活只刷「AT 剩余有效期小于该窗口」的号。
//
// 为什么需要这道闸：refresh 响应实测 expiresIn=5184000 秒 = **60 天**
// （internal/upstream/client.go 的 preserveExpiry 分支），而旧行为每天都把全池号
// 刷一遍 —— 每个令牌一生要打 60 倍于必要的刷新请求，且 30+ 个号集中在同一分钟刷新，
// 正是上游判「过频」的直接诱因（v2.11.12 #413 的 429 提示）。
//
// 旧注释把后果写成「429 → AT 过期 → 网关 401 → 大批账号同时 401」，这条因果链在代码
// 里没有依据：刷新失败不会让已签发的 AT 提前失效（ExpiresAt 只在 RefreshToken
// **成功**时写回），而纯 401 另有 ErrAuthRejected 分类，与 429 无因果关系。闸门的
// 真实收益是：把刷新量从 30+/天 降到临近到期的 0~3/天，减少无谓的 token 轮换与上游
// 限流/风控暴露，并让 keepalive 日志不再被 429 噪声淹没。
//
// 注意与 Config.KeepaliveRefreshWindow 的分工：那个是**可配置**的排程闸门（默认
// 720h），这里是零值 Config（测试 / 未注入配置）时的运行期回落值。两者都在
// keepaliveRefreshDue 里作为 window 传入，配置了正值就按配置走。
const keepaliveRefreshWindow = 72 * time.Hour

// keepaliveMaxRefreshAge 即使 AT 还很久，也至少每 14 天刷新一次。
//
// 为什么需要它：一次 refresh 会**同时轮换 refresh-token**（client.go 的写回段把
// accessToken 与 refreshToken 一起更新，上游实测两者一起 rotate）。旧行为每天全刷
// 顺带完成轮换；只按 72h 窗口刷，一个 60 天有效期的号会连续 ~57 天不动 RT。上游对 RT
// 的服务端有效期 / 撤销策略不公开，长期不轮换的风险不可控，故用 14 天上限兜底：每号
// 每个令牌生命周期的刷新次数从 ~60 次降到 ~4 次，又不让 RT 长期停滞。
//
// 「上次刷新时间」用 auth 文件 mtime 近似：上游刷新成功后 SaveAtomic 原子重写该文件
// （auth.go SaveAtomic），管理端的定时续期（server/services/renew.py →
// tencent.update_auth_tokens）与重新导入同样是整份重写 —— 任何一次刷新都会前移 mtime，
// 与面板「令牌签发时间」的 mtime 回落口径一致（server/services/wb2api.py
// list_auth_accounts）。非刷新的写入也会前移 mtime，那只会推迟轮换、不会跳过 72h
// 到期闸门，AT 仍然不会过期；反过来 SaveAtomic 失败时 mtime 不前移，该号会在下一轮
// keepalive 再试一次 —— keepalive 默认一天一轮，频次与旧行为持平，不会形成洪峰。
//
// 不新增 last_refresh 持久化字段的理由：auth 文件会被上游 SaveAtomic / 登录流程与
// 管理端 write_auth_file 整份重建（只有 update_auth_tokens 保留未知键），新增字段在
// 任一条写路径上都可能被静默丢掉；mtime 是两侧都天然维护、不会丢的共同信号。
const keepaliveMaxRefreshAge = 14 * 24 * time.Hour

// keepaliveUnknownExpiryGap expiresAt<=0（到期未知）的存量账号的兜底刷新间隔。
//
// NeedsRefresh 对 ExpiresAt<=0 恒为 true（auth.go NeedsRefresh），直接沿用就是
// 「每轮 keepalive 都刷」：管理端导入对没有到期信息的导出会写 expiresAt=0
// （server/routers/accounts.py，不臆造到期时间），存量里一定有这类号，闸门对它们
// 等于没生效。这类号按「上次刷新（auth 文件 mtime）+ 24h」兜底：一天最多刷一次；
// 刷新成功后上游返回的 expiresIn 会把 ExpiresAt 写成真实值，账号随即回到正常闸门。
const keepaliveUnknownExpiryGap = 24 * time.Hour

// authLastWrite 返回账号 auth 文件的最后写入时刻（≈ 最近一次刷新时刻）。
// FilePath 为空或 stat 失败返回 ok=false，调用方按「无法判断上次刷新」处理。
func authLastWrite(a *auth.Auth) (time.Time, bool) {
	if a == nil {
		return time.Time{}, false
	}
	fp := a.FilePathValue() // 运行期会被热重载更新（占位凭证补路径），必须加锁读
	if fp == "" {
		return time.Time{}, false
	}
	fi, err := os.Stat(fp)
	if err != nil {
		return time.Time{}, false
	}
	return fi.ModTime(), true
}

// keepaliveRefreshDue 报告本轮保活是否需要刷新该账号（now 由调用方传入，便于测试）。
//
// 三条判据，任一成立即刷：
//  1. AT 剩余有效期 < 窗口（包含已过期）；
//  2. 到期未知（ExpiresAt<=0）且距上次刷新 >= keepaliveUnknownExpiryGap；
//  3. 距上次刷新 >= keepaliveMaxRefreshAge（保证 RT 至少 14 天轮换一次）。
//
// 判据 2/3 依赖 auth 文件 mtime：FilePath 为空或 stat 失败时无法判断「上次刷新」，
// 此时 2/3 都不成立，只保留判据 1（AT 仍会在到期前被刷）。宁可少刷，也不退回
// 「每轮全刷」——否则这类号会重新成为 429 的固定来源。
func keepaliveRefreshDue(a *auth.Auth, window time.Duration, now time.Time) bool {
	if a == nil {
		return false
	}
	// 可配置窗口 <= 0 时回落到内部硬下限：配置校验本来就拒绝 <= 0（fail fast），
	// 运行期出现 0 只会来自零值 Config（测试/未注入配置），此时若真的「不过滤」
	// 就等于把闸门整个关掉。配置了正值则**原样采用**——运维配 24h 想要更勤地刷，
	// 不该被内部常量改宽。
	if window <= 0 {
		window = keepaliveRefreshWindow
	}
	expiresAt := a.ExpiresAtValue()
	last, hasLast := authLastWrite(a)
	if expiresAt <= 0 {
		return !hasLast || now.Sub(last) >= keepaliveUnknownExpiryGap
	}
	if a.NeedsRefresh(window) {
		return true
	}
	return hasLast && now.Sub(last) >= keepaliveMaxRefreshAge
}

// RunKeepaliveNow 立即跑一轮按需 token 保活；刷新成功的号清 session 死亡计数。
// 12153 禁用走 Pool.NoteSessionDead 的**连续计数**语义：一次刷新失败不再立即杀号，
// 连续 sessionDeadThreshold 次（3 次）才禁用（P0-1：13 个 disabled 号全是历史误判）。
// 刷新成功 → ClearSessionDead 清计数（错误判定的账号有复活路径）。
//
// **行为变化**：keepalive 不再兼做「死会话探针」。它只刷临近到期 / 到期未知且久未刷 /
// 久未轮换的号（见 keepaliveRefreshDue），绝大多数账号每轮都不会被请求 —— 靠它发现
// 12153 已不现实。死会话由聊天路径的 401 触发：handler 在 ErrSessionDead /
// ErrAuthRejected 分支调 Pool.NoteSessionDead，仍是连续 3 次才禁用。keepalive 侧保留
// 12153 计数，只是让「恰好被刷到的号」不丢原有语义。
//
// 手动入口覆盖禁用号（force=true）：禁用是自动判定，运维点「立即保活」就是在问
// 「这些号到底还救不救得回来」，此时跳过禁用号等于不回答（#296）。
func (s *Scheduler) RunKeepaliveNow() { s.runKeepalive(context.Background(), false, true) }

// runKeepalive 周期保活。selective=true 时只刷新「按需判定为到期」的凭证（排程
// 路径）；selective=false 时全量刷新（手动路径）。force=true（手动入口）时无视
// disabled 过滤。
//
// 用参数而不是「配置值 + 一个全局 bool」表达这个差别：两条路径的意图完全不同，
// 参数化后调用点一眼能看出走的是哪条语义，也不会出现「手动入口被窗口意外过滤」。
func (s *Scheduler) runKeepalive(ctx context.Context, selective, force bool) {
	checked, okN, failed, skipped, fresh := 0, 0, 0, 0, 0
	defer func() {
		// fresh 与 skipped 分开计数：否则日志里看不出「只刷了 2 个号」是窗口在起作用
		// 还是池里本来就没号。
		log.Printf("keepalive done: checked=%d ok=%d failed=%d skipped=%d not_due=%d",
			checked, okN, failed, skipped, fresh)
	}()
	window := s.cfg.KeepaliveRefreshWindow
	first := true
	for _, st := range s.cfg.Pool.List() {
		if st.Disabled && !force {
			skipped++
			continue
		}
		if s.cfg.Pool.RiskPaused(st.UID) {
			skipped++
			continue
		}
		a := s.cfg.Pool.AuthByUID(st.UID)
		if a == nil || a.RefreshTokenValue() == "" {
			skipped++
			continue
		}
		if a.SkipTasks {
			skipped++ // 账号级「不参与任务」：保活也不跑（issue #437）
			continue
		}
		// 按需刷新只作用于排程路径（手动「全部保活」就是要全刷一遍）。
		// 三条判据见 keepaliveRefreshDue：临期 / 到期未知且久未刷 / 久未轮换。
		if selective && !keepaliveRefreshDue(a, window, time.Now()) {
			fresh++
			continue
		}
		if !first && !sleepCtx(ctx, s.accountGap(ctx, 2*time.Second)) {
			return
		}
		if ctx.Err() != nil {
			return
		}
		if !s.accountGate(ctx, st.UID, taskKeepalive) {
			return
		}
		first = false
		checked++
		if err := s.cfg.Upstream.RefreshToken(a); err != nil {
			var ue *upstream.Error
			// 429 是上游限流，不是账号故障：记跳过，别算失败、也别触发 session_dead
			// 计数。否则连续三轮 429 就会把一个健康号禁用掉（#489）。
			if errors.As(err, &ue) && ue.Kind == upstream.ErrSoftRate {
				skipped++
				log.Printf("keepalive %s: rate limited upstream, skip", logfmt.Label(st.UID, st.Nickname))
				continue
			}
			failed++
			log.Printf("keepalive %s: %v", logfmt.Label(st.UID, st.Nickname), err)
			if errors.As(err, &ue) && ue.Kind == upstream.ErrSessionDead {
				if s.cfg.Pool.NoteSessionDead(st.UID) {
					log.Printf("WARN: keepalive %s: 连续 %d 次 12153 session dead — 禁用", logfmt.Label(st.UID, st.Nickname), pool.SessionDeadThreshold())
				}
			}
			continue
		}
		okN++
		log.Printf("keepalive %s: ok", logfmt.Label(st.UID, st.Nickname))
		s.cfg.Pool.ClearSessionDead(st.UID) // 刷新成功清误判计数，失败不该累计
		a.BackfillRealm()                   // 老 auth 空 realm → 落盘前补标识（幂等：已有不动）
		if err := a.SaveAtomic(); err != nil {
			log.Printf("keepalive %s save: %v", logfmt.Label(st.UID, st.Nickname), err)
		}
	}
}
