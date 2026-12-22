package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"testing"
)

// TestExampleConfigLoads 钉住「仓库里那份 config.example.json 一定能被 Load 读进来」。
//
// 为什么值得单独一条测试：示例配置是用户部署时的照抄对象。新加的配置键如果只写进
// 结构体、忘了写进示例（或者写进去但格式不对），用户照抄示例就起不来，而这在
// 开发机上永远复现不了。放在这里，任何一次 go test 都会替用户先试一遍。
func TestExampleConfigLoads(t *testing.T) {
	c, err := Load("../../config.example.json")
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if c.Server.MaxPayloadBytes != 64<<20 {
		t.Fatalf("max_payload_bytes=%d", c.Server.MaxPayloadBytes)
	}
	if c.KeepaliveRefreshWindowDur.Hours() != 720 {
		t.Fatalf("keepalive window=%v", c.KeepaliveRefreshWindowDur)
	}
	if c.ReadTimeoutDur.Seconds() != 300 {
		t.Fatalf("read_timeout=%v", c.ReadTimeoutDur)
	}
	if c.ShutdownTimeoutDur.Seconds() != 30 {
		t.Fatalf("shutdown_timeout=%v", c.ShutdownTimeoutDur)
	}
}

// TestConfigExampleCoversAllConfigKeys 示例必须把 Config 默认序列化出的每个键都写出来
// （值不同没关系，键缺失才是问题：用户从示例建配置时看不到这项，只有读代码才知道有它）。
// 只查「Config 有而示例缺」，示例里多出的注释键（`_comment` 等）不参与比较。
func TestConfigExampleCoversAllConfigKeys(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "config.example.json"))
	if err != nil {
		t.Fatal(err)
	}
	var ex map[string]any
	if err := json.Unmarshal(raw, &ex); err != nil {
		t.Fatal(err)
	}
	b, err := json.Marshal(Default())
	if err != nil {
		t.Fatal(err)
	}
	var full map[string]any
	if err := json.Unmarshal(b, &full); err != nil {
		t.Fatal(err)
	}
	exKeys, allKeys := map[string]bool{}, map[string]bool{}
	flattenConfigKeys("", ex, exKeys)
	flattenConfigKeys("", full, allKeys)
	var missing []string
	for k := range allKeys {
		if !exKeys[k] {
			missing = append(missing, k)
		}
	}
	if len(missing) > 0 {
		sort.Strings(missing)
		t.Errorf("config.example.json 缺少 Config 字段（%d 项）: %v", len(missing), missing)
	}
}

// flattenConfigKeys 把嵌套 JSON 摊平成点分键。`_` 开头的是示例自用的注释键，跳过。
func flattenConfigKeys(prefix string, v any, out map[string]bool) {
	m, ok := v.(map[string]any)
	if !ok {
		return
	}
	for k, val := range m {
		if strings.HasPrefix(k, "_") {
			continue
		}
		key := k
		if prefix != "" {
			key = prefix + "." + k
		}
		out[key] = true
		flattenConfigKeys(key, val, out)
	}
}
