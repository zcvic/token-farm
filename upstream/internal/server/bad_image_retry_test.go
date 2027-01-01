package server

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"workbuddy2api/internal/auth"
	"workbuddy2api/internal/upstream"
)

func TestChatStripsBadImageAndRetriesSameAccount(t *testing.T) {
	var bodies []string
	up := &upstream.Client{
		HTTP: &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
			raw, _ := io.ReadAll(r.Body)
			bodies = append(bodies, string(raw))
			if len(bodies) == 1 {
				return &http.Response{
					StatusCode: 400,
					Header:     http.Header{"Content-Type": []string{"application/json"}},
					Body: io.NopCloser(strings.NewReader(
						`{"code":11135,"msg":"unsupported_image_format","param":"messages[0].content[1]"}`)),
				}, nil
			}
			return &http.Response{
				StatusCode: 200,
				Header:     http.Header{"Content-Type": []string{"text/event-stream"}},
				Body:       io.NopCloser(strings.NewReader(sseOK)),
			}, nil
		})},
		ChatBaseCN:    "https://cn.example",
		BillingBaseCN: "https://cn.example",
	}
	p := testPoolWith(&auth.Auth{UID: "u1", AccessToken: "at1", ExpiresAt: 9999999999})
	h := NewHandler(Config{Pool: p, Upstream: up})
	body := `{"model":"glm-5.2","messages":[{"role":"user","content":[` +
		`{"type":"text","text":"看看这张图"},` +
		`{"type":"image_url","image_url":{"url":"data:image/png;base64,AAAA"}}]}],"stream":true}`
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(body)))
	if rec.Code != 200 {
		t.Fatalf("code=%d body=%s", rec.Code, rec.Body.String())
	}
	if len(bodies) != 2 {
		t.Fatalf("upstream calls=%d want 2（剥坏图后同号重试一次）", len(bodies))
	}
	var first, second map[string]any
	_ = json.Unmarshal([]byte(bodies[0]), &first)
	_ = json.Unmarshal([]byte(bodies[1]), &second)
	if !strings.Contains(bodies[0], "image_url") {
		t.Fatalf("first request should carry image: %s", bodies[0])
	}
	if strings.Contains(bodies[1], "image_url") {
		t.Fatalf("second request still carries bad image: %s", bodies[1])
	}
	if !strings.Contains(bodies[1], "看看这张图") {
		t.Fatalf("second request lost text part: %s", bodies[1])
	}
	if st, ok := p.Status("u1"); !ok || st.InFlight != 0 || st.Disabled || st.Cooling {
		t.Fatalf("same-account retry must not penalize account: %+v", st)
	}
}
