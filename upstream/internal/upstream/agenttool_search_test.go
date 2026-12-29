package upstream

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"workbuddy2api/internal/auth"
)

// TestAgentToolSearchNormalizesDate 锁定搜索结果条目的 date 口径：
// string 原样保留，缺失 / 数字 / null 统一成 JSON null（DSH 校验 string | null）。
func TestAgentToolSearchNormalizesDate(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"code":0,"msg":"","results":[
			{"title":"a","url":"https://a","snippet":"s","date":"2026-01-02"},
			{"title":"b","url":"https://b","snippet":"s"},
			{"title":"c","url":"https://c","snippet":"s","date":20260102},
			{"title":"d","url":"https://d","snippet":"s","date":null}
		],"total_results":4}`))
	}))
	defer srv.Close()

	c := &Client{HTTP: srv.Client(), AgentToolBaseOverride: srv.URL}
	out, err := c.AgentToolSearch(context.Background(), &auth.Auth{UID: "u", AccessToken: "at"}, AgentToolSearchRequest{Query: "q"})
	if err != nil {
		t.Fatalf("AgentToolSearch: %v", err)
	}
	if len(out.Results) != 4 {
		t.Fatalf("results=%d want 4", len(out.Results))
	}
	raw, _ := json.Marshal(out)
	var decoded struct {
		Results []map[string]any `json:"results"`
	}
	_ = json.Unmarshal(raw, &decoded)
	if got := decoded.Results[0]["date"]; got != "2026-01-02" {
		t.Errorf("string date=%v want 2026-01-02", got)
	}
	for i := 1; i < 4; i++ {
		if got := decoded.Results[i]["date"]; got != nil {
			t.Errorf("result[%d].date=%v want null", i, got)
		}
	}
}
