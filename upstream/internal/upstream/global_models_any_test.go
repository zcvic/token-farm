// global_models_any_test.go global 目录探测按候选账号顺延（FetchGlobalModel*Any）。
//
// 首号 401 时整份目录一直拉不到、池里其它健康号从不被尝试，是生态同型缺陷；
// 负缓存只应在全部候选失败后才落。
package upstream

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"

	"workbuddy2api/internal/auth"
)

func TestFetchGlobalModelInfosAnyFallsOver(t *testing.T) {
	auth.SetGlobalEnabled(true)
	t.Cleanup(func() { auth.SetGlobalEnabled(true) })

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer g2" {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"code": 0,
			"data": map[string]any{"models": []map[string]any{
				{"id": "g-any-ok", "maxInputTokens": 100000, "maxOutputTokens": 32000},
			}},
		})
	}))
	defer srv.Close()

	c := &Client{
		HTTP:           srv.Client(),
		ChatBaseGlobal: srv.URL,
		GlobalEnabled:  true,
	}

	g1 := &auth.Auth{UID: "g1", AccessToken: "g1", Domain: "www.workbuddy.ai"}
	g2 := &auth.Auth{UID: "g2", AccessToken: "g2", Domain: "www.workbuddy.ai"}

	infos, used := c.FetchGlobalModelInfosAny([]*auth.Auth{g1, g2})
	if len(infos) == 0 || infos[0].ID != "g-any-ok" {
		t.Fatalf("infos=%v，应顺延到 g2 拿到目录", infos)
	}
	if used == nil || used.UID != "g2" {
		t.Errorf("used=%v，应为 g2", used)
	}
	// 成功的一轮不应留下负缓存：紧接着的调用直接命中缓存，不再打上游。
	names, _ := c.FetchGlobalModelsAny([]*auth.Auth{g1, g2})
	if len(names) == 0 || names[0] != "g-any-ok" {
		t.Errorf("缓存命中失败：names=%v", names)
	}
}

// TestFetchGlobalModelsAnyAllFail 全部候选失败 → 空结果 + 落负缓存（不 panic）。
func TestFetchGlobalModelsAnyAllFail(t *testing.T) {
	auth.SetGlobalEnabled(true)
	t.Cleanup(func() { auth.SetGlobalEnabled(true) })

	var calls atomic.Int64
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		w.WriteHeader(http.StatusUnauthorized)
	}))
	defer srv.Close()

	c := &Client{
		HTTP:           srv.Client(),
		ChatBaseGlobal: srv.URL,
		GlobalEnabled:  true,
	}
	g1 := &auth.Auth{UID: "g1", AccessToken: "g1", Domain: "www.workbuddy.ai"}
	g2 := &auth.Auth{UID: "g2", AccessToken: "g2", Domain: "www.workbuddy.ai"}

	names, used := c.FetchGlobalModelsAny([]*auth.Auth{g1, g2})
	if len(names) != 0 {
		t.Errorf("全失败应为空名单，got %v", names)
	}
	if used == nil || used.UID != "g2" {
		t.Errorf("used=%v，应为最后尝试的 g2", used)
	}
	firstCalls := calls.Load()
	if firstCalls == 0 {
		t.Fatal("应至少探测一次")
	}
	// 负缓存冷却期内不再打上游。
	_, _ = c.FetchGlobalModelsAny([]*auth.Auth{g1, g2})
	if got := calls.Load(); got != firstCalls {
		t.Errorf("负缓存期内又打了上游：%d -> %d", firstCalls, got)
	}
}
