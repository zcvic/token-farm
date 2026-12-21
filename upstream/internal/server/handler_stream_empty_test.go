package server

import (
	"net/http/httptest"
	"strings"
	"testing"

	"workbuddy2api/internal/auth"
)

// TestChatStreamEmptyUpstreamLogged502 上游 200 + 空流（0 有效帧）：
//   - 零字节空流走首帧否决（HeadVetoError）：一个字节都不写，换号；单号池轮转耗尽
//     收敛为 503（客户端可重试），不再以 200 + error 帧假成功兜底；
//   - 只有注释行（响应头已提交）才走旧兜底：wire 200 + error 帧 + [DONE]，日志 502。
func TestChatStreamEmptyUpstreamLogged502(t *testing.T) {
	withChatLog(t)
	up := newFakeUpstream(t, func(authz string) (int, string, bool) {
		return 200, "", true // 空 body，非 SSE
	})
	p := testPoolWith(&auth.Auth{UID: "u1", AccessToken: "at1", ExpiresAt: 9999999999})
	h := NewHandler(Config{Pool: p, Upstream: up})
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest("POST", "/v1/chat/completions",
		strings.NewReader(`{"model":"glm-5.2","stream":true,"messages":[{"role":"user","content":"hi"}]}`)))
	if rec.Code != 503 {
		t.Fatalf("code=%d want 503 (empty stream vetoed before any byte written)", rec.Code)
	}
	if strings.Contains(rec.Body.String(), "data: [DONE]") {
		t.Errorf("vetoed stream must not write SSE body: %s", rec.Body)
	}
}

// TestChatStreamCommentThenEmptyLogged502 注释行先到（响应头已提交）后零有效帧：
// 走旧兜底 wire 200 + error 帧 + [DONE]，日志状态收敛为 502 观测。
func TestChatStreamCommentThenEmptyLogged502(t *testing.T) {
	withChatLog(t)
	up := newFakeUpstream(t, func(authz string) (int, string, bool) {
		return 200, ": comment\n\n", true
	})
	p := testPoolWith(&auth.Auth{UID: "u1", AccessToken: "at1", ExpiresAt: 9999999999})
	h := NewHandler(Config{Pool: p, Upstream: up})
	rec := httptest.NewRecorder()
	out := captureStdout(t, func() {
		h.ServeHTTP(rec, httptest.NewRequest("POST", "/v1/chat/completions",
			strings.NewReader(`{"model":"glm-5.2","stream":true,"messages":[{"role":"user","content":"hi"}]}`)))
	})
	if rec.Code != 200 {
		t.Fatalf("wire code=%d want 200 (headers already sent before empty-stream detected)", rec.Code)
	}
	if !strings.Contains(rec.Body.String(), "empty upstream stream") {
		t.Errorf("client should receive empty-stream error frame: %s", rec.Body)
	}
	if !strings.Contains(out, "| 502 |") {
		t.Errorf("log row status must be 502 (empty stream is upstream failure), got:\n%s", out)
	}
}

// TestChatStreamTruncatedLogged502 上游 200 + 流中途断掉（转发过内容帧，但既没有
// finish_reason 也没有 [DONE]）：客户端必须在 [DONE] 之前收到 error 帧 —— 否则半截
// 回答被当成「模型说完了」，客户端不再续跑；日志状态同时收敛为 502。
// 此前这种流被无条件补成 [DONE]，客户端按正常收尾处理，日志里只留一条 tok=... 的
// 假成功，问题因此长期不可见。
func TestChatStreamTruncatedLogged502(t *testing.T) {
	withChatLog(t)
	up := newFakeUpstream(t, func(authz string) (int, string, bool) {
		// 有内容帧，然后连接直接结束：不发 finish_reason、不发 [DONE]。
		return 200, "data: {\"id\":\"x1\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"half\"}}]}\n\n", true
	})
	p := testPoolWith(&auth.Auth{UID: "u1", AccessToken: "at1", ExpiresAt: 9999999999})
	h := NewHandler(Config{Pool: p, Upstream: up})
	rec := httptest.NewRecorder()
	out := captureStdout(t, func() {
		h.ServeHTTP(rec, httptest.NewRequest("POST", "/v1/chat/completions",
			strings.NewReader(`{"model":"glm-5.2","stream":true,"messages":[{"role":"user","content":"hi"}]}`)))
	})
	body := rec.Body.String()
	if !strings.Contains(body, "upstream_truncated") {
		t.Errorf("client must be told the stream was truncated:\n%s", body)
	}
	if strings.Index(body, "upstream_truncated") > strings.Index(body, "data: [DONE]") {
		t.Errorf("truncation error frame must precede [DONE]:\n%s", body)
	}
	if !strings.Contains(out, "| 502 |") {
		t.Errorf("log row status must be 502 (truncated stream is upstream failure), got:\n%s", out)
	}
}
