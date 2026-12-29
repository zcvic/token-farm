// 聊天路径的账号级授权失败要带会话代次：旧会话的迟到失败不罚新会话。
package server

import (
	"testing"
	"time"

	"workbuddy2api/internal/auth"
	"workbuddy2api/internal/pool"
	"workbuddy2api/internal/upstream"
)

func TestApplyErrorPolicyForDropsStaleSession(t *testing.T) {
	now := time.Now().Unix()
	p := pool.New("")
	defer p.Close()
	a := &auth.Auth{UID: "u1", AccessToken: "old-at", RefreshToken: "old-rt", ExpiresAt: now + 3600}
	p.Add(a)
	h := &Handler{cfg: Config{Pool: p}}

	gen := a.SessionGeneration()
	// 同一秒内续期换发凭证（池里的对象就地更新）。
	a.AdoptNewer(&auth.Auth{UID: "u1", AccessToken: "new-at", RefreshToken: "new-rt", ExpiresAt: now + 7200})

	h.applyErrorPolicyFor(a, gen, upstream.ErrSessionDead, "", "", nil)
	if st, _ := p.Status("u1"); st.Disabled {
		t.Fatal("旧会话的 12153 不应禁用刚续期的账号")
	}

	h.applyErrorPolicyFor(a, a.SessionGeneration(), upstream.ErrSessionDead, "", "", nil)
	if st, _ := p.Status("u1"); !st.Disabled {
		t.Fatal("当前会话的 12153 仍应立即禁用")
	}
}

func TestApplyErrorPolicyForCountsRejectedSession(t *testing.T) {
	now := time.Now().Unix()
	p := pool.New("")
	defer p.Close()
	a := &auth.Auth{UID: "u2", AccessToken: "old-at", RefreshToken: "old-rt", ExpiresAt: now + 3600}
	p.Add(a)
	h := &Handler{cfg: Config{Pool: p}}

	gen := a.SessionGeneration()
	a.AdoptNewer(&auth.Auth{UID: "u2", AccessToken: "new-at", RefreshToken: "new-rt", ExpiresAt: now + 7200})
	h.applyErrorPolicyFor(a, gen, upstream.ErrAuthRejected, `{"code":401}`, "", nil)
	if st, _ := p.Status("u2"); st.Disabled {
		t.Fatal("旧会话的 401 不应禁用刚续期的账号")
	}

	disabledAt := 0
	for i := 1; i <= pool.SessionDeadThreshold(); i++ {
		h.applyErrorPolicyFor(a, a.SessionGeneration(), upstream.ErrAuthRejected, `{"code":401}`, "", nil)
		if st, _ := p.Status("u2"); st.Disabled {
			disabledAt = i
			break
		}
	}
	if disabledAt != pool.SessionDeadThreshold() {
		t.Fatalf("同一会话连续纯 401 在第 %d 次才禁用，want %d（旧会话的那次不该计入）",
			disabledAt, pool.SessionDeadThreshold())
	}
}
