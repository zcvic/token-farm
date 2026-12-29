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

// TestChatEmptyModelFallsBackToAuto 空 model 回落上游 "auto"：OpenAI 兼容客户端在
// 只配一个模型时经常省略 model，空串直发会被上游判 model_unavailable（400）。
// 这里断言出站 body 里已经补上 "model":"auto"，显式点名模型的请求不受影响。
func TestChatEmptyModelFallsBackToAuto(t *testing.T) {
	var gotModel string
	up := &upstream.Client{
		HTTP: &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
			body, _ := io.ReadAll(r.Body)
			var obj struct {
				Model string `json:"model"`
			}
			_ = json.Unmarshal(body, &obj)
			gotModel = obj.Model
			return &http.Response{
				StatusCode: 200,
				Header:     http.Header{"Content-Type": []string{"text/event-stream"}},
				Body:       io.NopCloser(strings.NewReader(sseOK)),
			}, nil
		})},
		ChatBaseCN:    "https://fake.example",
		BillingBaseCN: "https://fake.example",
	}
	h := NewHandler(Config{
		Pool:     testPoolWith(&auth.Auth{UID: "u1", AccessToken: "at1", ExpiresAt: 9999999999}),
		Upstream: up,
	})
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest("POST", "/v1/chat/completions",
		strings.NewReader(`{"messages":[{"role":"user","content":"hi"}]}`)))
	if rec.Code != 200 {
		t.Fatalf("code=%d body=%s", rec.Code, rec.Body)
	}
	if gotModel != "auto" {
		t.Fatalf("上游收到的 model=%q，want auto", gotModel)
	}
}
