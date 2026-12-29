package server

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"workbuddy2api/internal/auth"
	"workbuddy2api/internal/upstream"
)

// committedWriter 返回一个已经提交过响应头（写过一条注释帧）的 sseCommitWriter。
func committedWriter(rec *httptest.ResponseRecorder) *sseCommitWriter {
	c := &sseCommitWriter{ResponseWriter: rec}
	_, _ = c.Write([]byte(": keepalive\n\n"))
	return c
}

// TestCommittedErrorBecomesSSEFrame 响应头已提交时，错误必须降级成协议内 error 帧。
func TestCommittedErrorBecomesSSEFrame(t *testing.T) {
	rec := httptest.NewRecorder()
	k := committedWriter(rec)
	writeOpenAIErrorHint(k, http.StatusServiceUnavailable, "no_healthy_account", "all accounts busy", "hint-x")

	out := rec.Body.String()
	if !strings.Contains(out, "data: [DONE]") {
		t.Fatalf("缺 [DONE]: %q", out)
	}
	// 取出最后一条 data 帧，确认是 error 对象且带 gateway_hint。
	var got map[string]any
	for _, line := range strings.Split(out, "\n") {
		if strings.HasPrefix(line, "data: {") {
			if err := json.Unmarshal([]byte(strings.TrimPrefix(line, "data: ")), &got); err != nil {
				t.Fatalf("错误帧不是合法 JSON: %v", err)
			}
		}
	}
	e, ok := got["error"].(map[string]any)
	if !ok {
		t.Fatalf("错误帧缺 error 对象: %v", got)
	}
	if e["code"] != "no_healthy_account" || e["gateway_hint"] != "hint-x" {
		t.Fatalf("错误帧字段不对: %v", e)
	}
}

// TestUncommittedErrorStaysJSON 没有补过注释时，仍然回 503 + JSON（旧行为不变）。
func TestUncommittedErrorStaysJSON(t *testing.T) {
	rec := httptest.NewRecorder()
	k := &sseCommitWriter{ResponseWriter: rec}
	writeOpenAIErrorHint(k, http.StatusServiceUnavailable, "no_healthy_account", "all accounts busy", "")
	if rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("未提交时应回 503，实际 %d", rec.Code)
	}
	if ct := rec.Header().Get("Content-Type"); !strings.Contains(ct, "application/json") {
		t.Fatalf("Content-Type 应为 JSON，实际 %q", ct)
	}
}

// delayBody 第一次 Read 前先睡 delay，模拟「上游 200 已回、首帧迟到」。
type delayBody struct {
	r     io.Reader
	delay time.Duration
	slept bool
}

func (d *delayBody) Read(p []byte) (int, error) {
	if !d.slept {
		d.slept = true
		time.Sleep(d.delay)
	}
	return d.r.Read(p)
}

func (d *delayBody) Close() error { return nil }

func slowStreamUpstream(t *testing.T, delay time.Duration, body string) *upstream.Client {
	t.Helper()
	return &upstream.Client{
		HTTP: &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
			return &http.Response{
				StatusCode: 200,
				Header:     http.Header{"Content-Type": []string{"text/event-stream"}},
				Body:       &delayBody{r: strings.NewReader(body), delay: delay},
			}, nil
		})},
		ChatBaseCN:    "https://fake.example",
		BillingBaseCN: "https://fake.example",
	}
}

// TestChatHeadKeepaliveEndToEnd 端到端：首帧迟到 → 客户端先收到注释帧，首帧到达后停手；
// 首帧快 → 一条注释都不写。
func TestChatHeadKeepaliveEndToEnd(t *testing.T) {
	t.Skip("待 handler.go 合并后启用：当前基线 handler 尚未接入 sseCommitWriter/WithHeadKeepalive")
	const body = `{"model":"glm-5.2","stream":true,"messages":[{"role":"user","content":"hi"}]}`
	t.Run("慢首帧补注释", func(t *testing.T) {
		up := slowStreamUpstream(t, 60*time.Millisecond, sseOK)
		p := testPoolWith(&auth.Auth{UID: "u1", AccessToken: "at1", ExpiresAt: 9999999999})
		h := NewHandler(Config{Pool: p, Upstream: up, HeadKeepalive: 10 * time.Millisecond})
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(body)))
		out := rec.Body.String()
		first := strings.Index(out, "data: ")
		if rec.Code != 200 || first < 0 || !strings.Contains(out[:first], ": keepalive") {
			t.Fatalf("慢首帧应补注释帧: code=%d body=%q", rec.Code, out)
		}
		if strings.Contains(out[first:], ": keepalive") {
			t.Fatalf("首帧之后不应再补注释: %q", out)
		}
	})
	t.Run("快首帧零注释", func(t *testing.T) {
		up := slowStreamUpstream(t, 0, sseOK)
		p := testPoolWith(&auth.Auth{UID: "u1", AccessToken: "at1", ExpiresAt: 9999999999})
		h := NewHandler(Config{Pool: p, Upstream: up, HeadKeepalive: time.Second})
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(body)))
		if strings.Contains(rec.Body.String(), ": keepalive") {
			t.Fatalf("首帧及时到达却写了注释: %q", rec.Body.String())
		}
	})
}

// TestChatHeadKeepaliveCommittedThenAllFail 心跳已提交 200 后首帧 error 且轮转全败：
// 末端错误降级为协议内 SSE error 帧 + [DONE]，不再往已提交的流里塞裸 JSON。
func TestChatHeadKeepaliveCommittedThenAllFail(t *testing.T) {
	t.Skip("待 handler.go 合并后启用：当前基线 handler 尚未接入 sseCommitWriter/WithHeadKeepalive")
	up := slowStreamUpstream(t, 50*time.Millisecond, `data: {"error":{"message":"busy","code":"6004"}}`+"\n\n")
	p := testPoolWith(&auth.Auth{UID: "u1", AccessToken: "at1", ExpiresAt: 9999999999})
	h := NewHandler(Config{Pool: p, Upstream: up, HeadKeepalive: 10 * time.Millisecond})
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest("POST", "/v1/chat/completions",
		strings.NewReader(`{"model":"glm-5.2","stream":true,"messages":[{"role":"user","content":"hi"}]}`)))
	out := rec.Body.String()
	if !strings.Contains(out, ": keepalive") {
		t.Fatalf("应已写过注释帧: %q", out)
	}
	if !strings.Contains(out, "data: [DONE]") {
		t.Fatalf("已提交流应以 [DONE] 收尾: %q", out)
	}
	// 末端错误必须以 data: 帧形式出现，而不是裸 JSON。
	hasErrorFrame := false
	for _, line := range strings.Split(out, "\n") {
		if strings.HasPrefix(line, "data: {") && strings.Contains(line, `"error"`) {
			hasErrorFrame = true
		}
	}
	if !hasErrorFrame {
		t.Fatalf("缺协议内 error 帧: %q", out)
	}
}
