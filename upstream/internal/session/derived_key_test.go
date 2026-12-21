package session

import "testing"

// DeriveCacheKey：system + 首条 user 内容签名（user_id 作盐）派生对话级粘性键。
func TestDeriveCacheKey(t *testing.T) {
	mk := func(extra string, msgs string) []byte {
		return []byte(`{"model":"glm-5.2",` + extra + `"messages":[` + msgs + `]}`)
	}
	base := mk(`"metadata":{"user_id":"u-1"},`,
		`{"role":"system","content":"sys"},{"role":"user","content":"第一问"},{"role":"assistant","content":"ok"}`)
	k := DeriveCacheKey(base)
	if k == "" {
		t.Fatal("DeriveCacheKey 不应为空")
	}

	// 同一用户同一段对话追加历史：键稳定。
	longer := mk(`"metadata":{"user_id":"u-1"},`,
		`{"role":"system","content":"sys"},{"role":"user","content":"第一问"},{"role":"assistant","content":"ok"},{"role":"user","content":"第二问"}`)
	if got := DeriveCacheKey(longer); got != k {
		t.Errorf("追加历史后键漂移: %q vs %q", got, k)
	}

	// 同一用户的并行对话：首条 user 不同 → 不同键（对话级而非用户级）。
	parallel := mk(`"metadata":{"user_id":"u-1"},`,
		`{"role":"system","content":"sys"},{"role":"user","content":"另一个开场"}`)
	if got := DeriveCacheKey(parallel); got == k {
		t.Fatal("并行对话（首条 user 不同）必须分槽")
	}

	// 不同下游用户、同一份内容：user_id 作盐 → 不撞键。
	otherUser := mk(`"metadata":{"user_id":"u-2"},`,
		`{"role":"system","content":"sys"},{"role":"user","content":"第一问"}`)
	if got := DeriveCacheKey(otherUser); got == k {
		t.Fatal("不同 user_id 的同一段内容必须分槽")
	}
	// 顶层 user_id 同样参与盐；metadata.user_id 优先。
	topUser := mk(`"user_id":"u-2",`,
		`{"role":"system","content":"sys"},{"role":"user","content":"第一问"}`)
	if got := DeriveCacheKey(topUser); got != DeriveCacheKey(otherUser) {
		t.Error("顶层 user_id 与 metadata.user_id 同值应得到同键")
	}
	both := mk(`"user_id":"u-2","metadata":{"user_id":"u-1"},`,
		`{"role":"system","content":"sys"},{"role":"user","content":"第一问"}`)
	if got := DeriveCacheKey(both); got != k {
		t.Error("metadata.user_id 应优先于顶层 user_id")
	}

	// system 文本参与派生：同一条开场白在不同 system 下是不同对话。
	otherSys := mk(`"metadata":{"user_id":"u-1"},`,
		`{"role":"system","content":"另一个 system"},{"role":"user","content":"第一问"}`)
	if got := DeriveCacheKey(otherSys); got == k {
		t.Error("system 文本变化应换键")
	}

	// 无 user_id：键仍非空（不设 anti-monopoly 抑制），与带 user_id 的键不同（盐为空）。
	noUser := mk(``, `{"role":"system","content":"sys"},{"role":"user","content":"第一问"}`)
	if got := DeriveCacheKey(noUser); got == "" || got == k {
		t.Errorf("无 user_id 的派生键应非空且与带盐键不同: %q", got)
	}

	// 首条 user 无可签名内容：不往后找、返回空串。
	emptyFirst := mk(`"metadata":{"user_id":"u-1"},`,
		`{"role":"user","content":""},{"role":"user","content":"第二问"}`)
	if got := DeriveCacheKey(emptyFirst); got != "" {
		t.Errorf("首条 user 无内容应返回空串，got %q", got)
	}

	// 无 messages / 无 user / 坏 JSON / 空 body → 空串（不伪造键）。
	for _, c := range []struct {
		name string
		body []byte
	}{
		{"空 body", nil},
		{"坏 JSON", []byte("{")},
		{"无 messages", []byte(`{"model":"glm-5.2"}`)},
		{"只有 system", []byte(`{"messages":[{"role":"system","content":"sys"}]}`)},
	} {
		if got := DeriveCacheKey(c.body); got != "" {
			t.Errorf("%s: 应返回空串，got %q", c.name, got)
		}
	}

	// ExtractKey 的 anti-monopoly 闸不变：只发 user_id 的请求仍返回空（不复活 user 维度粘性）。
	if got := ExtractKey(base); got != "" {
		t.Errorf("ExtractKey 对只发 user_id 的请求应仍返回空，got %q", got)
	}
}
