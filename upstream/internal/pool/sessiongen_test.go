// 会话代次：在途旧请求的失败不能罚新会话（同步上游 #610「旧会话误判」）。
//
// 现场：同一秒内续期换发凭证时，先前发出、仍带着旧 AT 的请求会在稍后收到
// 12153 / 401。旧逻辑不看凭证是否换过，直接给账号记一次会话失效 / 直接禁用，
// 于是一个刚续期成功的号被旧请求打倒，用户看到「刚续期又提示登录失效」。
package pool

import (
	"testing"
	"time"

	"workbuddy2api/internal/auth"
)

func newGenerationAccount(uid, access, refresh string, expires int64) *auth.Auth {
	return &auth.Auth{UID: uid, AccessToken: access, RefreshToken: refresh, ExpiresAt: expires}
}

// rotate 模拟续期 / 重登：池里的同一个 *Auth 对象换成新凭证。
func rotate(a *auth.Auth, access, refresh string, expires int64) {
	a.AdoptNewer(&auth.Auth{UID: a.UID, AccessToken: access, RefreshToken: refresh, ExpiresAt: expires})
}

func TestNoteAuthFailureForIgnoresStaleSession(t *testing.T) {
	now := time.Now().Unix()
	a := newGenerationAccount("u1", "old-at", "old-rt", now+3600)
	p := New("")
	defer p.Close()
	p.Add(a)

	stale := a.SessionGeneration()
	rotate(a, "new-at", "new-rt", now+7200)

	if p.NoteAuthFailureFor(a, stale, "401 auth rejected") {
		t.Fatal("旧会话的失败不该触发禁用")
	}
	if fails, _ := p.sessionDeadFailsOf("u1"); fails != 0 {
		t.Fatalf("sessionDeadFails=%d，旧会话的迟到失败不能记到新会话上", fails)
	}

	// 新凭证自己的失败照常计数。
	if p.NoteAuthFailureFor(a, a.SessionGeneration(), "401 auth rejected") {
		t.Fatal("第一次失败不该禁用")
	}
	if fails, _ := p.sessionDeadFailsOf("u1"); fails != 1 {
		t.Fatalf("sessionDeadFails=%d want 1", fails)
	}
}

func TestNoteAuthFailureForIgnoresReplacedAccount(t *testing.T) {
	now := time.Now().Unix()
	old := newGenerationAccount("u1", "old-at", "old-rt", now+3600)
	p := New("")
	defer p.Close()
	p.Add(old)
	gen := old.SessionGeneration()

	// 重登 / 热重载换上另一个账号对象（同 uid），旧对象上的失败不该罚新对象。
	replaced := newGenerationAccount("u1", "new-at", "new-rt", now+7200)
	p.Add(replaced)

	if p.NoteAuthFailureFor(old, gen, "401 auth rejected") {
		t.Fatal("已被替换的账号对象不该触发禁用")
	}
	if fails, _ := p.sessionDeadFailsOf("u1"); fails != 0 {
		t.Fatalf("sessionDeadFails=%d，替换后的账号不能继承旧对象的失败", fails)
	}
}

func TestDisableForIgnoresStaleSession(t *testing.T) {
	now := time.Now().Unix()
	a := newGenerationAccount("u1", "old-at", "old-rt", now+3600)
	p := New("")
	defer p.Close()
	p.Add(a)

	stale := a.SessionGeneration()
	rotate(a, "new-at", "new-rt", now+7200)

	if p.DisableFor(a, stale, "12153 session dead") {
		t.Fatal("旧会话的 12153 不该禁用刚续期的账号")
	}
	if st, _ := p.Status("u1"); st.Disabled {
		t.Fatal("刚续期的账号被旧请求禁用了")
	}

	if !p.DisableFor(a, a.SessionGeneration(), "12153 session dead") {
		t.Fatal("当前会话的 12153 仍应立即禁用")
	}
	if st, _ := p.Status("u1"); !st.Disabled {
		t.Fatal("当前会话的 12153 没有被禁用")
	}
}