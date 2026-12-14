// client_identity_test.go 钉住桌面端 X-Client-* 三头的口径：
// 两侧都发，只有产品段按 realm 分叉（CN 驼峰 WorkBuddy / GL slug workbuddy-ai）；
// 版本段按 realm 取内置默认，可被 config 覆盖。
//
// 为什么必须有这条测试：两侧分发包版本不同（CN 5.12.3 / GL 5.12.4），国际版
// 自 5.11.7 起 app.asar 已有 proxy-env2 的 registerOutboundHeaderProvider，真机
// 280/339 条首方 flow 带三头，取值恒为 `5.11.7 / windows / workbuddy-ai`（5.12.4
// 静态拆包确认 buildClientIdentityHeaders 取值口径未变）。旧实现
// 按「国际版停在 5.9.4」跳过这三头，前提已消失。
package upstream

import (
	"net/http"
	"net/http/httptest"
	"testing"

	"workbuddy2api/internal/auth"
)

func TestClientIdentityCN(t *testing.T) {
	a := &auth.Auth{AccessToken: "at", UID: "u1"}
	c := &Client{}
	req := httptest.NewRequest(http.MethodPost, "https://copilot.tencent.com/v2/report", nil)
	c.CommonHeaders(req, a)
	for hdr, want := range map[string]string{
		"X-Client-Version":  "5.12.3",
		"X-Client-Platform": "windows",
		"X-Client-Product":  "WorkBuddy",
	} {
		if got := req.Header.Get(hdr); got != want {
			t.Errorf("CN %s = %q want %q", hdr, got, want)
		}
	}
}

func TestClientIdentityGlobal(t *testing.T) {
	a := &auth.Auth{AccessToken: "at", UID: "u1", Domain: "www.workbuddy.ai"}
	c := &Client{}
	req := httptest.NewRequest(http.MethodPost, "https://www.workbuddy.ai/v2/report", nil)
	c.CommonHeaders(req, a)
	for hdr, want := range map[string]string{
		"X-Client-Version":  "5.12.4",
		"X-Client-Platform": "windows",
		"X-Client-Product":  "workbuddy-ai",
	} {
		if got := req.Header.Get(hdr); got != want {
			t.Errorf("global %s = %q want %q", hdr, got, want)
		}
	}
}

func TestClientIdentityBillingByRealm(t *testing.T) {
	c := &Client{}
	for _, tc := range []struct {
		name        string
		a           *auth.Auth
		wantVersion string
		wantProduct string
	}{
		{"cn", &auth.Auth{AccessToken: "at", UID: "u1"}, "5.12.3", "WorkBuddy"},
		{"global", &auth.Auth{AccessToken: "at", UID: "u1", Domain: "www.workbuddy.ai"}, "5.12.4", "workbuddy-ai"},
	} {
		req := httptest.NewRequest(http.MethodGet, "https://billing.example/v2/billing/meter/x", nil)
		c.BillingHeaders(req, tc.a)
		if got := req.Header.Get("X-Client-Platform"); got != "windows" {
			t.Errorf("%s billing X-Client-Platform = %q want windows", tc.name, got)
		}
		if got := req.Header.Get("X-Client-Version"); got != tc.wantVersion {
			t.Errorf("%s billing X-Client-Version = %q want %q", tc.name, got, tc.wantVersion)
		}
		if got := req.Header.Get("X-Client-Product"); got != tc.wantProduct {
			t.Errorf("%s billing X-Client-Product = %q want %q", tc.name, got, tc.wantProduct)
		}
	}
}

func TestClientIdentityFollowsClientVersion(t *testing.T) {
	a := &auth.Auth{AccessToken: "at", UID: "u1"}
	c := &Client{ClientVersion: "6.0.0"}
	req := httptest.NewRequest(http.MethodPost, "https://copilot.tencent.com/v2/report", nil)
	c.CommonHeaders(req, a)
	if got := req.Header.Get("X-Client-Version"); got != "6.0.0" {
		t.Errorf("X-Client-Version = %q want 6.0.0（config client_version 覆盖）", got)
	}
}

// TestDropClientIdentityHeaders 小程序口径必须撤掉桌面三头，避免发出
// `5.12.3 / miniprogram / WorkBuddy` 这种官方不存在的第四种组合。
func TestDropClientIdentityHeaders(t *testing.T) {
	a := &auth.Auth{AccessToken: "at", UID: "u1"}
	c := &Client{}
	req := httptest.NewRequest(http.MethodPost, "https://copilot.tencent.com/v2/report", nil)
	c.BillingHeaders(req, a)
	c.dropClientIdentityHeaders(req)
	for _, hdr := range []string{"X-Client-Version", "X-Client-Platform", "X-Client-Product"} {
		if got := req.Header.Get(hdr); got != "" {
			t.Errorf("%s = %q want empty（小程序口径撤头）", hdr, got)
		}
	}
}

// TestRPCUAForRealmShape RPC 层 UA 首段即品牌 slug（global 为 workbuddy-ai），
// chat 层首段恒驼峰 WorkBuddy；两条链路不能混成一个 UA。
func TestRPCUAForRealmShape(t *testing.T) {
	c := &Client{}
	cn := &auth.Auth{}
	gl := &auth.Auth{Domain: "www.workbuddy.ai"}
	if got, want := c.rpcUAFor(cn), "WorkBuddy/5.12.3 WorkBuddy/5.12.3 CLI/2.181.0"; got != want {
		t.Errorf("rpcUAFor(cn) = %q want %q", got, want)
	}
	if got, want := c.rpcUAFor(gl), "workbuddy-ai/5.12.4 workbuddy-ai/5.12.4 CLI/2.181.0"; got != want {
		t.Errorf("rpcUAFor(global) = %q want %q", got, want)
	}
	if got, want := c.userAgent(gl), "WorkBuddy/5.12.4 workbuddy-ai/5.12.4 CLI/2.181.0"; got != want {
		t.Errorf("userAgent(global) = %q want %q", got, want)
	}
}

// TestNoAccountStableDeviceHeaders 客户端从不发 X-Machine-ID / X-Session-ID（2026-10-28
// 5.9.3 真机 40 个出站头逐一比对 + app.asar 反编译双重确认，见 CommonHeaders 注释）：
// 四条出站头族一条都不许带。设备标识在 /v2/report 的 body 里（本仓没有 desktop.go，
// 活跃上报不带设备标识），不是头。
//
// 为什么单独钉这条：上游 ithtelab/workbuddy-manager#514 报的是「某个域忘了注入」，
// 并建议把注入补进 BillingHeaders——照着补就是给全路径发客户端从不发的头。旧实现
// 按 uid 派生两个 36 hex 塞进 CommonHeaders（chat/refresh 全覆盖），misakano
// bc595ff073 已整体删除；谁再往任一头族补回来，这里立刻红。
func TestNoAccountStableDeviceHeaders(t *testing.T) {
	c := New()
	acct := &auth.Auth{AccessToken: "at", UID: "u1"}
	builders := []struct {
		name string
		set  func(*http.Request)
	}{
		{"CommonHeaders", func(r *http.Request) { c.CommonHeaders(r, acct) }},
		{"ChatHeaders", func(r *http.Request) { c.ChatHeaders(r, acct, "", ChatMeta{}) }},
		{"BillingHeaders", func(r *http.Request) { c.BillingHeaders(r, acct) }},
		{"RefreshHeaders", func(r *http.Request) { c.RefreshHeaders(r, acct) }},
	}
	for _, b := range builders {
		t.Run(b.name, func(t *testing.T) {
			req := httptest.NewRequest(http.MethodPost, "https://www.workbuddy.cn/v2/report", nil)
			b.set(req)
			for _, h := range []string{"X-Machine-ID", "X-Session-ID"} {
				if got := req.Header.Get(h); got != "" {
					t.Errorf("%s 发出了客户端从不发的 %s=%q", b.name, h, got)
				}
			}
		})
	}
}
