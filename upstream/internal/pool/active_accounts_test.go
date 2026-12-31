package pool

import (
	"path/filepath"
	"testing"
	"time"

	"workbuddy2api/internal/auth"
)

func activeFixture(t *testing.T, limit int, uids ...string) (*Pool, []*auth.Auth) {
	t.Helper()
	p := New(filepath.Join(t.TempDir(), "state.json"))
	p.SetRandomSource(func(int64) int64 { return 0 })
	auths := make([]*auth.Auth, 0, len(uids))
	for _, uid := range uids {
		a := &auth.Auth{UID: uid, Domain: "www.codebuddy.cn",
			AccessToken: "test-" + uid, ExpiresAt: 9999999999}
		auths = append(auths, a)
	}
	p.SyncToDir(auths)
	p.SetAccountPolicy(false, limit)
	for i, uid := range uids {
		p.SetCredits(uid, int64(1000-i))
	}
	return p, auths
}

func TestActiveAccountLimitSelectsOnlyMembers(t *testing.T) {
	p, auths := activeFixture(t, 2, "a", "b", "c")
	first := p.Pick("m")
	if first == nil {
		t.Fatal("initial pick failed")
	}
	st := p.ActiveStatus()
	if st.Limit != 2 || st.CN != 2 || st.Global != 0 {
		t.Fatalf("unexpected roster status: %+v", st)
	}
	members := p.ActiveMembers("cn")
	if len(members) != 2 {
		t.Fatalf("want 2 members, got %v", members)
	}
	for i := 0; i < 20; i++ {
		got := p.Pick("m")
		if got == nil {
			t.Fatal("pick returned nil")
		}
		found := false
		for _, uid := range members {
			if got.UID == uid {
				found = true
			}
		}
		if !found {
			t.Fatalf("picked %s outside fixed roster %v", got.UID, members)
		}
	}
	outside := "c"
	for _, uid := range members {
		if uid == "c" {
			outside = "a"
		}
	}
	for _, a := range auths {
		if a.UID == outside {
			if p.Lease(a) != nil || p.PickByUIDForModel(outside, "m") != nil {
				t.Fatalf("outside account %s was admitted", outside)
			}
		}
	}
}

func TestActiveAccountLimitManualDisableBackfills(t *testing.T) {
	p, _ := activeFixture(t, 2, "a", "b", "c")
	if p.Pick("m") == nil {
		t.Fatal("initial pick failed")
	}
	members := p.ActiveMembers("cn")
	if len(members) != 2 {
		t.Fatalf("want 2 members, got %v", members)
	}
	old := members[0]
	if _, changed := p.SetManualDisabled(old, true, "rotation"); !changed {
		t.Fatal("failed to disable active account")
	}
	if all := p.ActiveMembers("cn"); len(all) != 1 || all[0] != members[1] {
		t.Fatalf("manual disable should free slot, got %v", all)
	}
	// 下一次请求按正常选号自动补位，且不选已停用旧号。
	for i := 0; i < 10 && len(p.ActiveMembers("cn")) < 2; i++ {
		if got := p.Pick("m"); got != nil && got.UID == old {
			t.Fatalf("disabled old member picked: %s", got.UID)
		}
	}
	if len(p.ActiveMembers("cn")) != 2 {
		t.Fatalf("roster did not refill: %v", p.ActiveMembers("cn"))
	}
	if p.PickByUIDForModel(old, "m") != nil {
		t.Fatal("disabled old member still picked")
	}
	if p.SetActiveMembers("cn", p.ActiveMembers("cn")) {
		t.Fatal("unchanged roster reported as changed")
	}
	if !p.SetActiveMembers("cn", []string{"c", members[1]}) {
		t.Fatal("SetActiveMembers failed")
	}
	if got := p.ActiveMembers("cn"); len(got) != 2 || got[0] != "c" || got[1] != members[1] {
		t.Fatalf("roster not replaced: %v", got)
	}
}

func TestActiveAccountLimitRejectsBadRoster(t *testing.T) {
	p, _ := activeFixture(t, 2, "a", "b", "c")
	if p.SetActiveMembers("cn", []string{"a", "b", "c"}) {
		t.Fatal("accepted roster larger than limit")
	}
	if p.SetActiveMembers("cn", []string{"a", "missing"}) {
		t.Fatal("accepted unknown uid")
	}
	if !p.SetActiveMembers("cn", []string{"b", "c"}) {
		t.Fatal("rejected valid roster")
	}
}

func TestActiveAccountLimitPersistsAcrossReload(t *testing.T) {
	fp := filepath.Join(t.TempDir(), "state.json")
	p := New(fp)
	p.SetAccountPolicy(false, 2)
	auths := []*auth.Auth{}
	for _, uid := range []string{"a", "b", "c"} {
		auths = append(auths, &auth.Auth{UID: uid, Domain: "www.codebuddy.cn",
			AccessToken: "test-" + uid, ExpiresAt: 9999999999})
	}
	p.SyncToDir(auths)
	if p.Pick("m") == nil {
		t.Fatal("initial pick failed")
	}
	roster := p.ActiveMembers("cn")
	p.Flush()
	q := New(fp)
	q.SetAccountPolicy(false, 2)
	if q.activeLimit != 2 || len(q.ActiveMembers("cn")) != len(roster) {
		t.Fatalf("roster lost across reload: limit=%d active=%v", q.activeLimit, q.ActiveMembers("cn"))
	}
}

func TestActiveAccountLimitDoesNotFailoverOnCooldown(t *testing.T) {
	p, _ := activeFixture(t, 2, "a", "b", "c")
	if p.Pick("m") == nil {
		t.Fatal("initial pick failed")
	}
	active := p.ActiveMembers("cn")
	p.CooldownSoftRate(active[0], time.Minute, time.Now().Add(time.Hour), "429 rate limit")
	// 还有健康的固定成员时照常接单，但不扩到名单外账号。
	if got := p.Pick("m"); got != nil && got.UID == "c" {
		t.Fatalf("cooled member leaked to outside account %s", got.UID)
	}
	p.CooldownSoftRate(active[1], time.Minute, time.Now().Add(time.Hour), "429 rate limit")
	if p.RetryAfter("cn", "m") <= 0 {
		t.Fatal("missing wait for cooled fixed members")
	}
	if got := p.Pick("m"); got != nil {
		t.Fatalf("all-cooling fixed roster fell back to %s", got.UID)
	}
}
