// 临期积分优先（pool.expiring_first）：新会话只在「最早到期那一天」的候选里抽签。
package pool

import (
	"testing"
	"time"

	"workbuddy2api/internal/auth"
)

func addExpiryAccount(t *testing.T, p *Pool, uid string, credits int64, earliest int64) *auth.Auth {
	t.Helper()
	a := &auth.Auth{UID: uid, AccessToken: "at-" + uid, RefreshToken: "rt-" + uid,
		ExpiresAt: time.Now().Add(48 * time.Hour).Unix()}
	p.Add(a)
	if earliest > 0 {
		q := beginTestBalance(t, p, a).WithExpiry(earliest, credits)
		if !p.ApplyBalanceFor(a, credits, credits, a.AccessUnchanged(), q) {
			t.Fatalf("apply expiry balance for %s failed", uid)
		}
	} else {
		p.SetCreditsDetailed(uid, credits, credits)
	}
	return a
}

func TestExpiringFirstPrefersEarliestDay(t *testing.T) {
	p := New("")
	defer p.Close()
	withNoPickGap(t)
	now := time.Now()
	// 两天后到期的号余额更高（加权抽签会偏它），一天后到期的号余额低。
	addExpiryAccount(t, p, "due", 100, now.Add(20*time.Hour).Unix())
	addExpiryAccount(t, p, "later", 10000, now.Add(40*time.Hour).Unix())
	addExpiryAccount(t, p, "stable", 10000, 0)
	p.SetExpiryPolicy(7*24*time.Hour, true)

	for i := 0; i < 30; i++ {
		if got := p.Pick(""); got == nil || got.UID != "due" {
			t.Fatalf("第 %d 次选中 %v（enabled=%v window=%v）",
				i, got, p.expiringFirst, p.expiryWindow)
		}
		time.Sleep(time.Millisecond)
	}
}

func TestExpiringFirstDisabledKeepsOldBehavior(t *testing.T) {
	p := New("")
	defer p.Close()
	withNoPickGap(t)
	now := time.Now()
	addExpiryAccount(t, p, "due", 100, now.Add(20*time.Hour).Unix())
	addExpiryAccount(t, p, "later", 10000, now.Add(40*time.Hour).Unix())

	// 默认关闭：高余额号仍会被选中（不是被临期规则钉死）。
	seen := map[string]bool{}
	for i := 0; i < 40; i++ {
		if got := p.Pick(""); got != nil {
			seen[got.UID] = true
		}
		time.Sleep(time.Millisecond)
	}
	if !seen["later"] {
		t.Fatal("未开启临期优先时不应把流量全钉到低余额的临期号上")
	}
}

func TestExpiringFirstWithoutExpiryDataKeepsCandidates(t *testing.T) {
	p := New("")
	defer p.Close()
	withNoPickGap(t)
	addExpiryAccount(t, p, "a", 100, 0)
	addExpiryAccount(t, p, "b", 100, 0)
	p.SetExpiryPolicy(7*24*time.Hour, true)

	seen := map[string]bool{}
	for i := 0; i < 40; i++ {
		if got := p.Pick(""); got != nil {
			seen[got.UID] = true
		}
		time.Sleep(time.Millisecond)
	}
	if len(seen) < 2 {
		t.Fatalf("没有到期数据时应退回普通抽签（实际看到了 %v）", seen)
	}
}

func TestExpiryPolicyIgnoresZeroWindow(t *testing.T) {
	p := New("")
	defer p.Close()
	withNoPickGap(t)
	now := time.Now()
	addExpiryAccount(t, p, "due", 100, now.Add(20*time.Hour).Unix())
	p.SetExpiryPolicy(0, true)
	e := p.byUID["due"]
	if got := p.expiringCredits(e, now); got != 0 {
		t.Fatalf("窗口为 0 时临期权重应关闭，got %d", got)
	}
	if _, n := p.expiryRank(e, now); n != 0 {
		t.Fatalf("窗口为 0 时临期优先应不生效，rank amount=%d", n)
	}
}
