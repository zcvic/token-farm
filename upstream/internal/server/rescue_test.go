package server

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"workbuddy2api/internal/auth"
	"workbuddy2api/internal/upstream"
)

// TestRescueMemoryIsolationExpiryCapacity 记忆表的四条不变量：
// 形态隔离、TTL 到点淘汰（命中不续期）、容量 LRU、并发安全。
func TestRescueMemoryIsolationExpiryCapacity(t *testing.T) {
	key := func(body, realm, model, mode string) string {
		return rescueKey([]byte(body), realm, model, mode, "")
	}
	a := `{"messages":[{"role":"system","content":"A"}],"tools":[{"name":"one"}]}`
	k := key(a, "cn", "m", "passthrough")
	for _, other := range []string{
		key(strings.Replace(a, `"A"`, `"B"`, 1), "cn", "m", "passthrough"),
		key(a, "global", "m", "passthrough"), key(a, "cn", "other", "passthrough"),
		key(a, "cn", "m", "append"), key(strings.Replace(a, "one", "two", 1), "cn", "m", "passthrough"),
	} {
		if other == k {
			t.Fatal("unrelated input shared a rescue key")
		}
	}
	// custom 模式不参与抢救：key 恒空。
	if got := key(a, "cn", "m", "custom"); got != "" {
		t.Fatalf("custom mode should have empty rescue key, got %q", got)
	}

	var m rescueMemory
	now := time.Now()
	steps := []int{1, 2}
	m.remember(k, steps, now)
	steps[0] = 3 // 调用方改切片不得污染记忆（内部要复制）
	if got := m.lookup(k, now); len(got) != 2 || got[0] != 1 {
		t.Fatal(got)
	}
	// 命中不续期：29 分钟时再 remember 也不能把 30 分钟截止推后。
	m.remember(k, []int{3}, now.Add(29*time.Minute))
	if got := m.lookup(k, now.Add(30*time.Minute)); got != nil {
		t.Fatal("cache hits extended raw probe deadline")
	}
	for i := 0; i < rescueStepLimit+1; i++ {
		m.remember(fmt.Sprint(i), []int{1}, now.Add(time.Duration(i)))
	}
	if len(m.entries) != rescueStepLimit || m.lookup("0", now) != nil {
		t.Fatal("LRU capacity not enforced")
	}

	var wg sync.WaitGroup
	for i := 0; i < 10; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for j := 0; j < 100; j++ {
				m.remember("race", []int{2}, now)
				m.lookup("race", now)
				m.forget("race")
			}
		}()
	}
	wg.Wait()
}

// TestRescueKeyIgnoresVolatileBillingHeader 客户端每轮变化的账务 header 行不得
// 参与哈希，否则记忆永远命不中。
func TestRescueKeyIgnoresVolatileBillingHeader(t *testing.T) {
	body := func(v string) string {
		return `{"messages":[{"role":"system","content":"hello\n` +
			billingHeaderKey + `header: ` + v + `"},{"role":"user","content":"hi"}]}`
	}
	a := rescueKey([]byte(body("1700000000")), "cn", "m", "passthrough", "")
	b := rescueKey([]byte(body("1700009999")), "cn", "m", "passthrough", "")
	if a == "" || a != b {
		t.Fatalf("volatile billing header should not change key: %q vs %q", a, b)
	}
}

// TestRescueLearningReplayAndInvalidation 端到端：首请求逐级抢救成功后记住步骤；
// 同形态下一轮直接重放（一次出站即成功）；无关形态不被改写；记忆失效后立即
// 退化为逐级试探。
func TestRescueLearningReplayAndInvalidation(t *testing.T) {
	t.Skip("基线 handler 已移除内容抢救重试策略（服务端拒绝不改写/重发请求），仅保留单元测试")
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprint(stream), func(t *testing.T) {
			var bodies []string
			blockAll := false
			up := &upstream.Client{ChatBaseCN: "https://fake.example", HTTP: &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
				raw, _ := io.ReadAll(r.Body)
				bodies = append(bodies, string(raw))
				var req struct {
					Messages []struct{ Role, Content string }
				}
				_ = json.Unmarshal(raw, &req)
				blocked := blockAll
				for _, m := range req.Messages {
					if m.Role == "system" && strings.Contains(m.Content, "RESCUE") {
						blocked = true
					}
				}
				if blocked {
					return &http.Response{StatusCode: 400, Header: http.Header{"Content-Type": {"application/json"}}, Body: io.NopCloser(strings.NewReader(`{"code":11-128,"msg":"blocked by security policy"}`))}, nil
				}
				return &http.Response{StatusCode: 200, Header: http.Header{"Content-Type": {"text/event-stream"}}, Body: io.NopCloser(strings.NewReader(sseOK))}, nil
			})}}
			h := NewHandler(Config{Pool: testPoolWith(&auth.Auth{UID: "u1", AccessToken: "at1", ExpiresAt: 9999999999}), Upstream: up, PromptMode: "passthrough"})
			call := func(sys string) *httptest.ResponseRecorder {
				t.Helper()
				rec := httptest.NewRecorder()
				body := fmt.Sprintf(`{"model":"glm-5.2","stream":%t,"messages":[{"role":"system","content":%q},{"role":"user","content":"hi"}]}`, stream, sys)
				h.ServeHTTP(rec, httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(body)))
				return rec
			}
			// 两句 system：stage 1 拆句仍含 RESCUE 被拦，stage 2 把文本搬进 user
			// 后 system 变成中性词，所以第 3 次出站成功。
			const system = "RESCUE first sentence. Clean second sentence."
			if rec := call(system); rec.Code != 200 || len(bodies) != 3 {
				t.Fatalf("first code=%d calls=%d body=%s", rec.Code, len(bodies), rec.Body)
			}
			learnedBody := bodies[2]
			bodies = nil
			// 同形态：先重放 [1,2]，一次出站即成功，且 body 与上次成功体逐字一致。
			// 同形态：先重放 [1,2]，一次出站即成功，且消息体与上次成功体逐字一致。
			// prompt_cache_key 是本地按账号/会话注入的一次性哈希（每次请求都不同），
			// 不属于抢救产物，比较前剔掉。
			if rec := call(system); rec.Code != 200 || len(bodies) != 1 ||
				messagesOf(t, bodies[0]) != messagesOf(t, learnedBody) {
				t.Fatalf("did not replay exact successful sequence: code=%d calls=%d", rec.Code, len(bodies))
			}
			bodies = nil
			// 无关形态（单句、不含 RESCUE）：原样透传，不加任何抢救步骤。
			if rec := call("Unrelated single sentence"); rec.Code != 200 || len(bodies) != 1 ||
				!strings.Contains(bodies[0], "Unrelated single sentence") {
				t.Fatalf("unrelated input modified: %v", bodies)
			}
			// 记忆失效：同样形态现在全被拦 → 必须 forget，并回到逐级试探（3 次）。
			blockAll = true
			bodies = nil
			if rec := call(system); rec.Code != 400 || len(bodies) > 4 {
				t.Fatalf("stale memory code=%d calls=%d", rec.Code, len(bodies))
			}
			if len(h.rescue.entries) != 0 {
				t.Fatal("failed memory retained or upgraded")
			}
		})
	}
}

// TestRescueBoundWithAccountFailures 抢救预算（3 次）与账号轮转预算分开：
// MaxRotate=2 时，内容拦截的 3 次抢救不消耗名额；之后账号级 5xx 按轮转处理，
// 总出站次数 = MaxRotate + 3，末端 503。
func TestRescueBoundWithAccountFailures(t *testing.T) {
	t.Skip("基线 handler 已移除内容抢救重试策略（服务端拒绝不改写/重发请求），仅保留单元测试")
	calls := 0
	up := &upstream.Client{ChatBaseCN: "https://fake.example", HTTP: &http.Client{Transport: roundTripFunc(func(r *http.Request) (*http.Response, error) {
		calls++
		status, body := 400, `{"code":11-128,"msg":"blocked by security policy"}`
		if calls >= 4 {
			status, body = 500, `{"msg":"server unavailable"}`
		}
		return &http.Response{StatusCode: status, Header: http.Header{"Content-Type": {"application/json"}}, Body: io.NopCloser(strings.NewReader(body))}, nil
	})}}
	p := testPoolWith(&auth.Auth{UID: "u1", AccessToken: "at1", ExpiresAt: 9999999999}, &auth.Auth{UID: "u2", AccessToken: "at2", ExpiresAt: 9999999999})
	h := NewHandler(Config{Pool: p, Upstream: up, PromptMode: "passthrough", MaxRotate: 2})
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest("POST", "/v1/chat/completions", strings.NewReader(`{"model":"glm-5.2","messages":[{"role":"system","content":"First sentence. Second sentence."},{"role":"user","content":"hi"}]}`)))
	if calls != 5 || rec.Code != 503 {
		t.Fatalf("calls=%d want MaxRotate+3=5; code=%d", calls, rec.Code)
	}
	if len(h.rescue.entries) != 0 {
		t.Fatal("learned unsuccessful rescue")
	}
}

// messagesOf 取出出站 body 的 messages 数组（规范化 JSON），用于跨请求比较抢救
// 产物；prompt_cache_key 这类本地注入的一次性字段不参与。
func messagesOf(t *testing.T, body string) string {
	t.Helper()
	var obj map[string]any
	if err := json.Unmarshal([]byte(body), &obj); err != nil {
		t.Fatalf("outbound body not json: %v", err)
	}
	out, err := json.Marshal(obj["messages"])
	if err != nil {
		t.Fatalf("marshal messages: %v", err)
	}
	return string(out)
}
