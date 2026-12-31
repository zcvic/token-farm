package pool

import (
	"slices"
	"strings"
	"time"
)

// 固定接单人数（pool.active_account_limit）：每个版本固定 N 个账号参与调度，
// 其余账号留在池里照常执行签到/保活等定时任务，但不接聊天请求。
// 与 single_account 共用同一套「固定名单」语义，single_account 优先（每版本 1 个）。
// 限流、需重登、受限的账号仍占名额，不借冷却兜底或跨号重试——与上游 v2.18.0 一致。

const MaxActiveAccountLimit = 100

// ActiveAccountStatus 报告名额配置与当前成员数（只报数量，不泄露账号标识）。
type ActiveAccountStatus struct {
	Limit  int `json:"limit"`
	CN     int `json:"cn"`
	Global int `json:"global"`
}

func (p *Pool) ActiveStatus() ActiveAccountStatus {
	p.mu.RLock()
	defer p.mu.RUnlock()
	return p.activeStatusLocked()
}

func (p *Pool) activeStatusLocked() ActiveAccountStatus {
	count := func(realm string) int {
		if p.singleAccount {
			if p.primaryLocked(realm) != nil || (p.primary[realm] != "" && p.heldStateLocked(realm) != "") {
				return 1
			}
			return 0
		}
		if p.activeLimit == 0 {
			return 0
		}
		return len(p.active[realm])
	}
	return ActiveAccountStatus{Limit: p.activeLimit, CN: count("cn"), Global: count("global")}
}

// SetAccountPolicy 在一把锁内同时应用单账号开关与固定接单人数。
// 切换策略时先等待原策略的在途请求结束，避免短暂把整池暴露给并发请求。
func (p *Pool) SetAccountPolicy(single bool, limit int) bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.setAccountPolicyLocked(single, limit)
}

func (p *Pool) setAccountPolicyLocked(single bool, limit int) bool {
	if limit < 0 || limit > MaxActiveAccountLimit || (p.policySet && p.singleAccount == single && p.activeLimit == limit) {
		return false
	}
	if (single && !p.singleAccount) || (!single && limit > 0 && (p.activeLimit == 0 || limit < p.activeLimit)) {
		for _, e := range p.byUID {
			p.drainLocked(e)
		}
	}
	p.singleAccount, p.activeLimit, p.policySet = single, limit, true
	p.alignActiveLocked()
	return true
}

// FixedAccountsEnabled 表示任一种固定名额策略已开启。
func (p *Pool) FixedAccountsEnabled() bool {
	p.mu.RLock()
	defer p.mu.RUnlock()
	return p.fixedAccountsLocked()
}

func (p *Pool) fixedAccountsLocked() bool { return p.singleAccount || p.activeLimit > 0 }

// alignActiveLocked 在策略切换、重启恢复时对齐 primary 与 active 两套名单。
// 缩容时保留靠前的成员；从单账号切到固定人数时沿用原主号。
func (p *Pool) alignActiveLocked() {
	if !p.policySet {
		return
	}
	if !p.fixedAccountsLocked() {
		if len(p.primary)+len(p.active) > 0 {
			p.primary, p.active = nil, nil
			p.dirty.Store(true)
		}
		return
	}
	for _, realm := range []string{"cn", "global"} {
		owners := p.active[realm]
		if p.singleAccount {
			if p.primary[realm] == "" && len(owners) > 0 {
				if p.primary == nil {
					p.primary = make(map[string]string)
				}
				p.primary[realm] = owners[0]
			}
			if len(owners) > 0 {
				delete(p.active, realm)
				p.dirty.Store(true)
			}
			continue
		}
		if uid := p.primary[realm]; uid != "" {
			owners = []string{uid}
			if e := p.byUID[uid]; e != nil && e.manualDisabled {
				p.drainLocked(e)
				owners = nil
			}
			delete(p.primary, realm)
			p.dirty.Store(true)
		}
		if len(owners) > p.activeLimit {
			owners = owners[:p.activeLimit]
			p.dirty.Store(true)
		}
		if len(owners) > 0 {
			if p.active == nil {
				p.active = make(map[string][]string)
			}
			p.active[realm] = owners
		} else {
			delete(p.active, realm)
		}
	}
}

// boundLocked 判断账号是否属于当前固定名单。直接 UID、粘性会话、探测或租约
// 都不能把未入选账号拉进名单。
func (p *Pool) boundLocked(e *entry) bool {
	realm := e.a.NativeRealm()
	if p.singleAccount {
		return p.primaryLocked(realm) == e
	}
	return p.activeLimit > 0 && p.heldStateLocked(realm) == "" && slices.Contains(p.active[realm], e.a.UID)
}

// dropActiveLocked 仅由显式管理动作（停用/移除/周期轮换）调用，
// 失败请求、冷却与损坏文件绝不进入这里。
func (p *Pool) dropActiveLocked(uid string) bool {
	changed := false
	for realm, members := range p.active {
		if i := slices.Index(members, uid); i >= 0 {
			p.active[realm] = slices.Delete(members, i, i+1)
			if len(p.active[realm]) == 0 {
				delete(p.active, realm)
			}
			changed = true
		}
	}
	if changed {
		p.dirty.Store(true)
	}
	return changed
}

// canGrowLocked 名额未满时判断是否允许补位。已有成员只要处于冷却、限流、
// 需重登、在途或保护暂停中，就不扩张名单——避免把流量悄悄分给其他账号。
func (p *Pool) canGrowLocked(realm string, now time.Time) bool {
	members := p.active[realm]
	if p.singleAccount || p.activeLimit <= len(members) || p.heldStateLocked(realm) != "" {
		return false
	}
	for _, uid := range members {
		e := p.byUID[uid]
		if e == nil || e.a.NativeRealm() != realm || !e.healthy(now) || e.inFlight.Load() != 0 ||
			e.sessionDeadFails > 0 || e.consecutiveFails > 0 || e.fails > 0 || e.softStreak > 0 {
			return false
		}
		for _, mc := range e.modelCooldowns {
			if mc.active(now) {
				return false
			}
		}
	}
	return true
}

// growActiveLocked 在首个选中账号的同一临界区内一次性补齐整组名额。
// 第一个成员走正常选号逻辑，其余名额按 UID 稳定排序从预筛候选中补足，
// 并在派发前落盘（Windows 安装/容器强退不一定经过优雅 Close）。
func (p *Pool) growActiveLocked(selected *entry, candidates []*entry) {
	realm := selected.a.NativeRealm()
	if p.active == nil {
		p.active = make(map[string][]string)
	}
	members := p.active[realm]
	before := len(members)
	add := func(e *entry) {
		if len(members) < p.activeLimit && !slices.Contains(members, e.a.UID) {
			members = append(members, e.a.UID)
		}
	}
	add(selected)
	if len(members) < p.activeLimit {
		slices.SortFunc(candidates, func(a, b *entry) int { return strings.Compare(a.a.UID, b.a.UID) })
		for _, e := range candidates {
			if len(members) >= p.activeLimit {
				break
			}
			add(e)
		}
	}
	if len(members) != before {
		p.active[realm] = members
		p.saveLocked()
	}
}

// SetActiveMembers 由周期轮换管理器显式设置某个版本的固定成员。
// 只在当前已开启固定人数、且名单非空且全员存在/属于该版本时生效；
// 名单长度不得超过上限。返回是否发生变化。
func (p *Pool) SetActiveMembers(realm string, uids []string) bool {
	if len(uids) > p.activeLimit {
		return false
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	if !p.fixedAccountsLocked() || p.singleAccount {
		return false
	}
	seen := make(map[string]bool, len(uids))
	for _, uid := range uids {
		e := p.byUID[uid]
		if seen[uid] || e == nil || e.a.NativeRealm() != realm {
			return false
		}
		seen[uid] = true
	}
	if slices.Equal(p.active[realm], uids) {
		return false
	}
	// 旧成员仍有在途请求时等待其结束，不让新成员与旧成员同时接单。
	for _, uid := range p.active[realm] {
		if e := p.byUID[uid]; e != nil {
			p.drainLocked(e)
		}
	}
	if len(uids) > 0 {
		if p.active == nil {
			p.active = make(map[string][]string)
		}
		p.active[realm] = append([]string(nil), uids...)
	} else {
		delete(p.active, realm)
	}
	p.saveLocked()
	return true
}

// ActiveMembers 返回某个版本当前固定的成员 UID（按名单顺序，只读副本）。
func (p *Pool) ActiveMembers(realm string) []string {
	p.mu.RLock()
	defer p.mu.RUnlock()
	if p.singleAccount {
		if uid := p.primary[realm]; uid != "" {
			return []string{uid}
		}
		return nil
	}
	return append([]string(nil), p.active[realm]...)
}

// CanGrowActive 供周期轮换管理器判断是否处于「名单未满且成员健康」的补位窗口。
func (p *Pool) CanGrowActive(realm string) bool {
	p.mu.RLock()
	defer p.mu.RUnlock()
	return p.canGrowLocked(realm, time.Now())
}
