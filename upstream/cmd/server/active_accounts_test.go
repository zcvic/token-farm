package main

import (
	"encoding/json"
	"path/filepath"
	"testing"
	"time"

	"workbuddy2api/internal/pool"
)

func TestActiveAccountLimitConfigReloadAndValidation(t *testing.T) {
	t.Setenv("WB2A_CROSS_REALM", "")
	path := filepath.Join(t.TempDir(), "config.json")
	p := pool.New("")
	defer p.Close()
	var watch singleAccountWatch
	for _, tc := range []struct {
		doc    string
		single bool
		limit  int
	}{
		{`{}`, false, 0},
		{`{"pool":{"active_account_limit":1}}`, false, 1},
		{`{"pool":{"active_account_limit":2}}`, false, 2},
		{`{"pool":{"active_account_limit":100,"single_account":true}}`, true, 100},
	} {
		writeSingleAccountConfig(t, path, tc.doc)
		cfg, err := Load(path)
		if err != nil || cfg.Pool.ActiveAccountLimit != tc.limit || cfg.Pool.SingleAccount != tc.single {
			t.Fatalf("config %s: %v", tc.doc, err)
		}
		raw, err := json.Marshal(cfg.Pool)
		var values map[string]any
		if err != nil || json.Unmarshal(raw, &values) != nil || values["active_account_limit"] != float64(tc.limit) {
			t.Fatal("active_account_limit did not round trip")
		}
		watch.poll(path, p)
		if p.ActiveStatus().Limit != tc.limit || p.SingleAccountEnabled() != tc.single ||
			p.FixedAccountsEnabled() != (tc.single || tc.limit > 0) {
			t.Fatalf("policy did not reload %s", tc.doc)
		}
	}
	for _, invalid := range []string{"null", "false", "true", "[]", "{}", "-1", "101", "1.5", "2.0", "1e1", `"3"`, `5,"ACTIVE_ACCOUNT_LIMIT":2`, `4,"active_account_limit":0`} {
		doc := `{"pool":{"single_account":false,"active_account_limit":` + invalid + `}}`
		writeSingleAccountConfig(t, path, doc)
		if _, err := Load(path); err == nil {
			t.Errorf("accepted invalid active_account_limit %s", invalid)
		}
		watch.poll(path, p)
		if p.ActiveStatus().Limit != 100 || !p.SingleAccountEnabled() {
			t.Fatal("invalid config changed live policy")
		}
	}
}

func TestActiveAccountLimitStartupWatcher(t *testing.T) {
	path := filepath.Join(t.TempDir(), "config.json")
	writeSingleAccountConfig(t, path, `{"pool":{"active_account_limit":2}}`)
	cfg, err := Load(path)
	if err != nil {
		t.Fatal(err)
	}
	p := pool.New("")
	defer p.Close()
	stop := startSingleAccountConfig(path, cfg, p, 10*time.Millisecond)
	defer stop()
	if p.ActiveStatus().Limit != 2 {
		t.Fatalf("startup limit = %d, want 2", p.ActiveStatus().Limit)
	}
	writeSingleAccountConfig(t, path, `{"pool":{"active_account_limit":0}}`)
	deadline := time.Now().Add(time.Second)
	for p.ActiveStatus().Limit != 0 && time.Now().Before(deadline) {
		time.Sleep(10 * time.Millisecond)
	}
	if p.ActiveStatus().Limit != 0 {
		t.Fatal("watcher did not reload active_account_limit=0")
	}
}