// payload_extras_test.go 钉住出站 body 的三条客户端形态字段（cache_retention /
// reasoning_summary / extra_vars）——依据 2026-12-25 双版本真机抓包（CN 5.13.2 /
// GL 5.13.4）与 cli/dist/codebuddy-lite-wb.mjs 里的客户端实现，见 payload_extras.go。
package upstream

import (
	"encoding/json"
	"reflect"
	"regexp"
	"strings"
	"testing"
)

var uuidV7ShapeRe = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$`)

func extrasOf(t *testing.T, in string, cliVer, convKey, convReqID string) map[string]any {
	t.Helper()
	out := prepareBodyOptWithExtras([]byte(in), false, nil, nil, cliVer, convKey, convReqID, true)
	var obj map[string]any
	if err := json.Unmarshal(out, &obj); err != nil {
		t.Fatalf("unmarshal out: %v (out=%s)", err, out)
	}
	return obj
}

func TestClientExtrasCacheRetention(t *testing.T) {
	got := extrasOf(t, `{"model":"glm-5.2","messages":[{"role":"user","content":"hi"}]}`, "2.185.0", "conv-1", "")
	if got["cache_retention"] != "long" {
		t.Errorf("cache_retention=%v want \"long\"", got["cache_retention"])
	}
	got = extrasOf(t, `{"model":"glm-5.2","messages":[{"role":"user","content":"hi"}],"cache_retention":"short"}`, "2.185.0", "conv-1", "")
	if got["cache_retention"] != "short" {
		t.Errorf("客户端自带 cache_retention 被覆盖: %v", got["cache_retention"])
	}
}

func TestClientExtrasReasoningSummary(t *testing.T) {
	cases := []struct {
		name string
		in   string
		want any
	}{
		{"无档位无 thinking 不写", `{"model":"glm-5.2","messages":[{"role":"user","content":"hi"}]}`, nil},
		{"reasoning_effort 是字符串", `{"model":"glm-5.2","messages":[{"role":"user","content":"hi"}],"reasoning_effort":"high"}`, "auto"},
		{"reasoning.effort", `{"model":"glm-5.2","messages":[{"role":"user","content":"hi"}],"reasoning":{"effort":"high"}}`, "auto"},
		{"thinking enabled", `{"model":"glm-5.2","messages":[{"role":"user","content":"hi"}],"thinking":{"type":"enabled"}}`, "auto"},
		{"已有 reasoning_summary 不覆盖", `{"model":"glm-5.2","messages":[{"role":"user","content":"hi"}],"reasoning_effort":"high","reasoning_summary":"detailed"}`, "detailed"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got := extrasOf(t, tc.in, "2.185.0", "conv-1", "")
			v, has := got["reasoning_summary"]
			if tc.want == nil {
				if has {
					t.Errorf("不该有 reasoning_summary，实际 %v", v)
				}
				return
			}
			if v != tc.want {
				t.Errorf("reasoning_summary=%v want %v", v, tc.want)
			}
		})
	}
}

func TestClientExtrasExtraVarsShape(t *testing.T) {
	got := extrasOf(t, `{"model":"glm-5.2","messages":[{"role":"system","content":"s"},{"role":"user","content":"hi"}]}`, "2.185.0", "conv-1", "")
	ev, ok := got["extra_vars"].(map[string]any)
	if !ok {
		t.Fatalf("extra_vars 缺失或非对象: %v", got["extra_vars"])
	}
	if ev["initiator"] != "user" {
		t.Errorf("initiator=%v want user", ev["initiator"])
	}
	if ev["interactionType"] != "prompt" {
		t.Errorf("interactionType=%v want prompt", ev["interactionType"])
	}
	if _, has := ev["growthEvent"]; has {
		t.Errorf("growthEvent 不该由网关伪造: %v", ev["growthEvent"])
	}
	hmRaw, ok := ev["harnessMetadata"].(string)
	if !ok {
		t.Fatalf("harnessMetadata 必须是 JSON 字符串（不是对象）: %T", ev["harnessMetadata"])
	}
	var hm map[string]any
	if err := json.Unmarshal([]byte(hmRaw), &hm); err != nil {
		t.Fatalf("harnessMetadata 不是合法 JSON: %v (%s)", err, hmRaw)
	}
	if hm["schemaVersion"] != float64(1) {
		t.Errorf("schemaVersion=%v want 1", hm["schemaVersion"])
	}
	if hm["harnessVersion"] != "2.185.0" {
		t.Errorf("harnessVersion=%v want 2.185.0", hm["harnessVersion"])
	}
	if hm["stepIndex"] != float64(0) {
		t.Errorf("stepIndex=%v want 0", hm["stepIndex"])
	}
	agent, ok := hm["agent"].(map[string]any)
	if !ok || agent["depth"] != float64(0) {
		t.Errorf("agent=%v want {depth:0}", hm["agent"])
	}
	win, _ := hm["contextWindowId"].(string)
	if !uuidV7ShapeRe.MatchString(win) {
		t.Errorf("contextWindowId=%q 不是 UUIDv7 形态", win)
	}
	if !strings.HasPrefix(hmRaw, `{"schemaVersion":1,"harnessVersion":"2.185.0","stepIndex":0,"contextWindowId":`) {
		t.Errorf("harnessMetadata 字段顺序与客户端不一致: %s", hmRaw)
	}
}

func TestClientExtrasInitiatorAgent(t *testing.T) {
	got := extrasOf(t, `{"model":"glm-5.2","messages":[{"role":"user","content":"hi"},{"role":"assistant","content":"x"},{"role":"tool","content":"r","tool_call_id":"c1"}]}`, "2.185.0", "conv-1", "")
	ev, _ := got["extra_vars"].(map[string]any)
	if ev["initiator"] != "agent" {
		t.Errorf("initiator=%v want agent", ev["initiator"])
	}
}

func TestClientExtrasPreserveClientExtraVars(t *testing.T) {
	in := `{"model":"glm-5.2","messages":[{"role":"user","content":"hi"}],"extra_vars":{"initiator":"user","interactionType":"title","harnessMetadata":"{}"}}`
	got := extrasOf(t, in, "2.185.0", "conv-1", "")
	ev, _ := got["extra_vars"].(map[string]any)
	if ev["interactionType"] != "title" || ev["harnessMetadata"] != "{}" {
		t.Errorf("客户端自带 extra_vars 被改动: %v", ev)
	}
}

func TestContextWindowIDStablePerConversation(t *testing.T) {
	a1 := contextWindowIDFor("conv-a", "")
	a2 := contextWindowIDFor("conv-a", "")
	b := contextWindowIDFor("conv-b", "")
	if a1 != a2 {
		t.Errorf("同一会话 contextWindowId 不稳定: %q vs %q", a1, a2)
	}
	if a1 == b {
		t.Errorf("不同会话 contextWindowId 撞了: %q", a1)
	}
	for _, v := range []string{a1, b} {
		if !uuidV7ShapeRe.MatchString(v) {
			t.Errorf("contextWindowId=%q 不是 UUIDv7 形态", v)
		}
	}
	if contextWindowIDFor("", "req-1") == contextWindowIDFor("", "req-2") {
		t.Errorf("无会话键时轮次 ID 未参与派生")
	}
}

func TestClientExtrasCliVersionFromClient(t *testing.T) {
	c := New()
	c.CliVersion = "9.9.9"
	if got := c.cliVersionForRealm("cn"); got != "9.9.9" {
		t.Errorf("cliVersionForRealm(cn)=%q want 9.9.9", got)
	}
	c2 := New()
	if got, want := c2.cliVersionForRealm("cn"), defaultCliVersionCN; got != want {
		t.Errorf("cliVersionForRealm(cn)=%q want %q", got, want)
	}
	if got, want := c2.cliVersionForRealm("global"), defaultCliVersionGlobal; got != want {
		t.Errorf("cliVersionForRealm(global)=%q want %q", got, want)
	}
	if got, want := c2.cliVersionForRealm("global:deepseek-v4.1-flash"), defaultCliVersionGlobal; got != want {
		t.Errorf("带 realm 前缀时=%q want %q", got, want)
	}
}

func TestClientExtrasBodyKeyOrder(t *testing.T) {
	out := prepareBodyOptWithExtras([]byte(`{"model":"deepseek-v4.1-flash","messages":[{"role":"user","content":"hi"}],"reasoning_effort":"high"}`),
		false, nil, nil, "2.185.0", "conv-1", "req-1", true)
	s := string(out)
	order := []string{`"cache_retention"`, `"extra_vars"`, `"messages"`, `"model"`, `"reasoning_effort"`, `"reasoning_summary"`, `"stream"`, `"stream_options"`}
	prev := -1
	for _, k := range order {
		i := strings.Index(s, k)
		if i < 0 {
			t.Fatalf("缺键 %s: %s", k, s)
		}
		if i < prev {
			t.Errorf("键序与真机不一致（%s 位置提前）: %s", k, s)
		}
		prev = i
	}
}

func TestNormalizeStopParameter(t *testing.T) {
	cases := []struct {
		name string
		in   string
		want any
		has  bool
	}{
		{name: "string becomes singleton array", in: `"stop":"\n\n"`, want: []any{"\n\n"}, has: true},
		{name: "empty string removed", in: `"stop":""`, want: nil, has: false},
		{name: "array preserved", in: `"stop":["a","b"]`, want: []any{"a", "b"}, has: true},
		{name: "null preserved", in: `"stop":null`, want: nil, has: true},
		{name: "missing unchanged", in: ``, want: nil, has: false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			body := `{"model":"m","messages":[]`
			if tc.in != "" {
				body += "," + tc.in
			}
			body += `}`
			out := PrepareBodyOptWithEfforts([]byte(body), false, nil)
			var obj map[string]any
			if err := json.Unmarshal(out, &obj); err != nil {
				t.Fatal(err)
			}
			got, has := obj["stop"]
			if has != tc.has {
				t.Fatalf("has stop=%v, want %v; body=%s", has, tc.has, out)
			}
			if tc.has && !reflect.DeepEqual(got, tc.want) {
				t.Fatalf("stop=%#v, want %#v", got, tc.want)
			}
		})
	}
}
