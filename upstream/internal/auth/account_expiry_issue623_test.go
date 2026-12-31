package auth

import (
	"errors"
	"path/filepath"
	"testing"
	"time"
)

// #623：旧导出文件的 expiresAt 可能与另一层凭证冲突，或与另一个 expiresAt
// 键重复。重复键必须拒绝（无法判断取哪一个），与另一层凭证冲突时必须按
// 冲突拒绝（不能静默选一边）。到期时间到期后必须仍然到期，且续期写回后
// 能重新加载，不能因为兼容解析被延长或改写。
func TestAccountExpiryRejectsAmbiguousOrConflictingValues(t *testing.T) {
	if a, err := Parse([]byte(`{"uid":"u","accessToken":"at","expires_at":"1700000000"}`)); err != nil || a.ExpiresAt != 0 {
		t.Fatalf("noncanonical expiry became a new source: a=%+v err=%v", a, err)
	}
	if _, err := Parse([]byte(`{"uid":"u","accessToken":"at","expiresAt":1700000000.0,"expiresAt":"1700000000"}`)); !errors.Is(err, errAmbiguousAccount) {
		t.Fatalf("duplicate expiry accepted: %v", err)
	}
	for _, stamp := range []string{"1700000000.0", `" 1700000000 "`} {
		raw := `{"account":{"uid":"u"},"auth":{"accessToken":"at","refreshToken":"rt","expiresAt":` +
			stamp + `},"access_token":"other","expires_at":1500000000,"refresh_succeeded_at":1600000000}`
		if a, err := Parse([]byte(raw)); a != nil || !errors.Is(err, errAccountConflict) {
			t.Fatalf("accepted conflicting credentials for expiry %q: %+v %v", stamp, a, err)
		}
	}
}

// 到期的账号加载后仍是到期态，文件未被改写；续期写回后重新加载能读到新凭证。
func TestAccountExpiryRemainsDueAndRotates(t *testing.T) {
	for _, raw := range []string{
		`{"uid":"u","accessToken":"first","refreshToken":"rt","realm":"cn","expiresAt":" 1600000000000 "}`,
		`{"account":{"uid":"u"},"auth":{"accessToken":"first","refreshToken":"rt","realm":"cn","expiresAt":1600000000.0}}`,
	} {
		dir := t.TempDir()
		path := filepath.Join(dir, "workbuddy-expiry.json")
		putReserveFile(t, path, raw)
		a := loadReserveAccount(t, dir)
		if !a.NeedsRefresh(0) || a.ExpiresAt != 1600000000 || string(mustRead(t, path)) != raw {
			t.Fatal("expired account was extended or rewritten on load")
		}
		end := time.Now().Unix() + 3600
		a.Lock()
		err := a.CommitRefreshLocked("new-access", "new-refresh", "", end)
		a.Unlock()
		if err != nil {
			t.Fatal(err)
		}
		b := loadReserveAccount(t, dir)
		if b.ExpiresAt != end || b.NeedsRefresh(0) || b.AccessToken != "new-access" || b.RefreshToken != "new-refresh" {
			t.Fatal("renewed session was not reloaded")
		}
	}
}
