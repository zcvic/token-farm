package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"workbuddy2api/internal/upstream"
)

// TestLoginTokenHeadersDeviceToken auth/token 头：CN 带令牌；国际版默认不带，WB2A_DEVICE_TOKEN_INTL=true 才带。
func TestLoginTokenHeadersDeviceToken(t *testing.T) {
	t.Setenv("CODEBUDDY_LOGIN_DEVICE_TOKEN", "v3:tok-cn")
	t.Setenv("CODEBUDDY_LOGIN_DEVICE_TOKEN_FILE", "")
	t.Setenv("WB2A_DEVICE_TOKEN_INTL", "")
	if got := loginTokenHeaders(realmCN)["X-Device-Token"]; got != "v3:tok-cn" {
		t.Errorf("cn token header = %q want v3:tok-cn", got)
	}
	if got := loginTokenHeaders(realmGlobal)["X-Device-Token"]; got != "" {
		t.Errorf("global token header = %q want empty", got)
	}
	t.Setenv("WB2A_DEVICE_TOKEN_INTL", "true")
	if got := loginTokenHeaders(realmGlobal)["X-Device-Token"]; got != "v3:tok-cn" {
		t.Errorf("global token header (intl=true) = %q want v3:tok-cn", got)
	}
	// #441：上限已可配（默认 64KiB）；按当前上限构造超长令牌，验证拒绝路径仍生效。
	t.Setenv("CODEBUDDY_LOGIN_DEVICE_TOKEN", "v3:"+strings.Repeat("a", upstream.DeviceTokenMaxLen))
	if got := loginTokenHeaders(realmCN)["X-Device-Token"]; got != "" {
		t.Errorf("oversized token should be ignored, got len=%d", len(got))
	}
	t.Setenv("CODEBUDDY_LOGIN_DEVICE_TOKEN", "v3:bad\ntoken")
	if got := loginTokenHeaders(realmCN)["X-Device-Token"]; got != "" {
		t.Errorf("invalid token should be ignored, got %q", got)
	}
}

// TestLoginDeviceTokenFromFile 支持 CODEBUDDY_LOGIN_DEVICE_TOKEN_FILE，且同样校验长度与可见 ASCII。
func TestLoginDeviceTokenFromFile(t *testing.T) {
	p := filepath.Join(t.TempDir(), "device_token")
	if err := os.WriteFile(p, []byte("v3:tok-file\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("CODEBUDDY_LOGIN_DEVICE_TOKEN", "")
	t.Setenv("CODEBUDDY_LOGIN_DEVICE_TOKEN_FILE", p)
	if got := loginDeviceToken(); got != "v3:tok-file" {
		t.Errorf("loginDeviceToken() = %q want v3:tok-file", got)
	}
	if err := os.WriteFile(p, []byte("v3:bad token"), 0o600); err != nil {
		t.Fatal(err)
	}
	if got := loginDeviceToken(); got != "" {
		t.Errorf("invalid file token = %q want empty", got)
	}
}
