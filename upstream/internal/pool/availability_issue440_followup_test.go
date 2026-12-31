package pool

import (
	"path/filepath"
	"testing"
	"time"

	"workbuddy2api/internal/auth"
)

// activeFixtureAt 在指定状态文件上装配与 activeFixture 相同的固定名单夹具，
// 供需要关闭后重开同一状态的用例使用。
func activeFixtureAt(t *testing.T, path string, uids ...string) (*Pool, []*auth.Auth) {
	t.Helper()
	p := New(path)
	p.SetRandomSource(func(int64) int64 { return 0 })
	auths := make([]*auth.Auth, 0, len(uids))
	for _, uid := range uids {
		a := &auth.Auth{UID: uid, Domain: "www.codebuddy.cn",
			AccessToken: "test-" + uid, ExpiresAt: 9999999999}
		auths = append(auths, a)
	}
	p.SyncToDir(auths)
	p.SetAccountPolicy(false, len(uids))
	for i, uid := range uids {
		p.SetCredits(uid, int64(1000-i))
	}
	return p, auths
}

func TestIssue440OnlyEligibleBusySlotsAffectWait(t *testing.T) {
	path := filepath.Join(t.TempDir(), "state.json")
	p, accounts := activeFixtureAt(t, path, "a", "b")
	p.SetMaxInFlight(1)
	if p.PickExcludingForRealm(nil, "m", "cn") == nil {
		t.Fatal("failed to establish an active set")
	}
	a, b := accounts[0], accounts[1]
	release := p.Lease(a)
	if release == nil {
		t.Fatal("missing lease")
	}
	defer release()
	now := time.Now()
	reset := now.Add(time.Hour)
	p.CooldownSoftRate(b.UID, time.Minute, reset, "429 rate limit")
	requireWait(t, p, "m", "unavailable", time.Time{})
	if p.RetryAfter("cn", "m") != 0 {
		t.Fatal("busy member inherited another account's deadline")
	}
	// A real wait on the busy member is independent of its in-flight slot.
	modelReset := now.Add(15 * time.Minute)
	p.CooldownSoftForModel(a.UID, time.Minute, modelReset, "m", "6004")
	requireWait(t, p, "m", "unavailable", modelReset)
	requireWait(t, p, "other", "unavailable", time.Time{})
	release()
	requireWait(t, p, "other", "", time.Time{})
	p.Close()

	q, restored := activeFixtureAt(t, path, "a", "b")
	q.SetMaxInFlight(1)
	q.Add(&auth.Auth{UID: "global-only", Domain: "www.workbuddy.ai"})
	if q.PickExcludingForRealm(nil, "m", "global") == nil {
		t.Fatal("global member missing")
	}
	releaseGlobal := q.Lease(q.AuthByUID("global-only"))
	if releaseGlobal == nil {
		t.Fatal("missing global lease")
	}
	defer releaseGlobal()
	requireWait(t, q, "m", "unavailable", modelReset)
	requireWait(t, q, "other", "", time.Time{})
	if !q.ServableForRealm("cn") || q.ServableForRealm("global") ||
		q.PickExcludingForRealm(nil, "m", "cn") != nil || q.PickExcludingForRealm(nil, "other", "cn") != restored[0] {
		t.Fatal("restored model restriction or realm isolation lost")
	}
	q.SetManualDisabled(a.UID, true, "")
	requireWait(t, q, "m", "cooling", reset)
}
