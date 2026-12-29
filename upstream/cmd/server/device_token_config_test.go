package main

import "testing"

// 设备令牌新配置项与环境变量：默认不改旧行为（intl=false、feeder 关）。
func TestDeviceTokenConfigDefaultsAndEnv(t *testing.T) {
	c := Default()
	if c.Upstream.DeviceTokenIntl || c.Upstream.DeviceTokenSDKDir != "" ||
		c.Upstream.DeviceTokenNode != "" || c.Upstream.DeviceTokenMaxLen != 0 {
		t.Errorf("unexpected non-zero device token defaults: %+v", c.Upstream)
	}
	t.Setenv("WB2A_DEVICE_TOKEN", "v3:cfg")
	t.Setenv("WB2A_DEVICE_TOKEN_FILE", "/tmp/dt")
	t.Setenv("WB2A_DEVICE_TOKEN_INTL", "true")
	t.Setenv("WB2A_DEVICE_TOKEN_SDK_DIR", "/opt/turing-sdk")
	t.Setenv("WB2A_DEVICE_TOKEN_NODE", "/opt/node.exe")
	t.Setenv("WB2A_DEVICE_TOKEN_MAX_LEN", "131072")
	c = Default()
	applyEnv(c)
	if c.Upstream.DeviceToken != "v3:cfg" || c.Upstream.DeviceTokenFile != "/tmp/dt" ||
		!c.Upstream.DeviceTokenIntl || c.Upstream.DeviceTokenSDKDir != "/opt/turing-sdk" ||
		c.Upstream.DeviceTokenNode != "/opt/node.exe" || c.Upstream.DeviceTokenMaxLen != 131072 {
		t.Errorf("env override mismatch: %+v", c.Upstream)
	}
	t.Setenv("WB2A_DEVICE_TOKEN_INTL", "not-a-bool")
	c = Default()
	applyEnv(c)
	if c.Upstream.DeviceTokenIntl {
		t.Error("invalid bool env should be ignored")
	}
}
