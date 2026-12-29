package server

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"workbuddy2api/internal/auth"
)

// TestChatModelParamInvalidRetryOnceRecovers 11133 偶发：同号重试一次就成功——
// 回 200 正常流，不换号、不罚号。
func TestChatModelParamInvalidRetryOnceRecovers(t *testing.T) {
	const upstreamBody = `{"code":11133,"msg":"the request parameters were rejected by the model provider"}`
	var calls int
	var auths []string
	up := newFakeUpstream(t, func(authz string) (int, string, bool) {
		calls++
		auths = append(auths, authz)
		if calls == 1 {
			return 400, upstreamBody, false
		}
		return 200, sseOK, true
	})
	p := testPoolWith(
		&auth.Auth{UID: "bad", AccessToken: "at-bad", ExpiresAt: 9999999999},
		&auth.Auth{UID: "good", AccessToken: "at-good", ExpiresAt: 9999999999},
	)
	p.SetCredits("bad", 2000)
	p.SetCredits("good", 1000)
	h := NewHandler(Config{Pool: p, Upstream: up})
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"model":"glm-5.2"}`)))
	if rec.Code != http.StatusOK {
		t.Fatalf("code=%d body=%s (11133 偶发重试应成功)", rec.Code, rec.Body)
	}
	if calls != 2 {
		t.Fatalf("upstream calls=%d want 2（原请求 + 一次同号重试）", calls)
	}
	if auths[0] != auths[1] {
		t.Fatalf("重试必须同号：%v", auths)
	}
	if !strings.Contains(rec.Body.String(), "你好") {
		t.Errorf("body 缺正常内容：%s", rec.Body.String())
	}
	for _, uid := range []string{"bad", "good"} {
		st, _ := p.Status(uid)
		if st.Cooling || st.Disabled || st.ErrTotal != 0 || st.BreakerFails != 0 ||
			st.ConsecutiveFails != 0 || !st.DegradeUntil.IsZero() {
			t.Errorf("%s: 11133 重试不得罚号: %+v", uid, st)
		}
	}
}
