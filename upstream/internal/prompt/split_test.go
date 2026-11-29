package prompt

import (
	"encoding/json"
	"strings"
	"testing"
)

// SplitSystemMessages 是 11-128 的首选抢救：按句界拆成多条 system，文本一字
// 不改、承载仍在 system（模型的指令优先级不变）。
func TestSplitSystemMessagesKeepsTextInSystem(t *testing.T) {
	const sys = "Tokens prefixed with @ are paths. Relative paths resolve from the workspace base. Anything else is a file."
	body, _ := json.Marshal(map[string]any{
		"model": "m",
		"messages": []any{
			map[string]any{"role": "system", "content": sys},
			map[string]any{"role": "user", "content": "hi"},
		},
	})
	out, ok := SplitSystemMessages(body)
	if !ok {
		t.Fatal("多句 system 应该能拆")
	}
	var got map[string]any
	if err := json.Unmarshal(out, &got); err != nil {
		t.Fatal(err)
	}
	msgs := got["messages"].([]any)
	if len(msgs) != 4 {
		t.Fatalf("want 3 条 system + 1 条 user, got %d: %v", len(msgs), msgs)
	}
	var joined []string
	for i := 0; i < 3; i++ {
		m := msgs[i].(map[string]any)
		if m["role"] != "system" {
			t.Errorf("第 %d 条应为 system，got %v", i, m["role"])
		}
		joined = append(joined, m["content"].(string))
	}
	// 拼回去必须等于原文（只丢句界空白，一个实词都不能少）。
	if strings.Join(joined, " ") != sys {
		t.Errorf("拆句改动了文本: %q", strings.Join(joined, " "))
	}
}

// 拆不动的输入必须原样返回 false，让调用方走下一层抢救。
func TestSplitSystemMessagesBails(t *testing.T) {
	cases := map[string]string{
		"非 JSON":                 `not json`,
		"无 messages":             `{}`,
		"只有单句 system":            `{"messages":[{"role":"system","content":"one sentence"}]}`,
		"system 是 content parts": `{"messages":[{"role":"system","content":[{"type":"text","text":"a. b."}]}]}`,
	}
	for name, body := range cases {
		if _, ok := SplitSystemMessages([]byte(body)); ok {
			t.Errorf("%s 应保守返回 false", name)
		}
	}
}

// 句界只认 . ! ? 后的空白：版本号/域名/小数不应被切开。
func TestSplitSentencesIgnoresNonBoundaries(t *testing.T) {
	got := splitSentences("Use v1.2.3 from example.com. Then stop!")
	want := []string{"Use v1.2.3 from example.com.", "Then stop!"}
	if len(got) != len(want) {
		t.Fatalf("got %q want %q", got, want)
	}
	for i := range want {
		if got[i] != want[i] {
			t.Errorf("[%d] got %q want %q", i, got[i], want[i])
		}
	}
}
