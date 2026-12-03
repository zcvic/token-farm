package main

import (
	"os"
	"path/filepath"
	"testing"
)

// hub#62 类比回归：Windows 记事本「UTF-8 带 BOM」存出来的 config.json，
// Load 必须正常工作，不得当成「文件坏了」拒启动。
func TestBOMConfigLoads(t *testing.T) {
	bom := []byte{0xEF, 0xBB, 0xBF}
	dir := t.TempDir()
	path := filepath.Join(dir, "config.json")

	if err := os.WriteFile(path, append(bom, []byte(`{"api_key":"sk-bom","listen":"127.0.0.1:7999"}`)...), 0o600); err != nil {
		t.Fatal(err)
	}
	cfg, err := Load(path)
	if err != nil {
		t.Fatalf("BOM 配置应能加载: %v", err)
	}
	if cfg.APIKey != "sk-bom" {
		t.Fatalf("api_key = %q", cfg.APIKey)
	}
	if cfg.Listen != "127.0.0.1:7999" {
		t.Fatalf("listen = %q", cfg.Listen)
	}
}
