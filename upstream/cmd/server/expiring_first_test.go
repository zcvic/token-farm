// pool.expiring_first：临期积分优先的开关，默认关闭、只认布尔值。
package main

import (
	"os"
	"path/filepath"
	"testing"
)

func loadConfigBody(t *testing.T, body string) (*Config, error) {
	t.Helper()
	path := filepath.Join(t.TempDir(), "config.json")
	if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
		t.Fatalf("write config: %v", err)
	}
	return Load(path)
}

func TestExpiringFirstDefaultsOff(t *testing.T) {
	for _, tc := range []struct {
		raw  string
		want bool
	}{
		{`{}`, false},
		{`{"pool":{}}`, false},
		{`{"pool":{"expiring_first":true}}`, true},
		{`{"pool":{"expiring_first":false}}`, false},
	} {
		cfg, err := loadConfigBody(t, tc.raw)
		if err != nil || cfg.Pool.ExpiringFirst != tc.want {
			t.Errorf("decode %s: want %t, err=%v", tc.raw, tc.want, err)
		}
	}
	if _, err := loadConfigBody(t, `{"pool":{"expiring_first":"true"}}`); err == nil {
		t.Fatal("字符串形式的布尔值应被拒绝（上游起不来）")
	}
}

func TestExpiringFirstEnvOverride(t *testing.T) {
	t.Setenv("WB2A_EXPIRING_FIRST", "1")
	cfg, err := loadConfigBody(t, `{"pool":{"expiring_first":false}}`)
	if err != nil || !cfg.Pool.ExpiringFirst {
		t.Fatalf("环境变量覆盖失败：%t, err=%v", cfg.Pool.ExpiringFirst, err)
	}
}
