package pool

import (
	"bytes"
	"os"
	"path/filepath"
	"testing"
)

// 首次状态发布只允许补缺，不能覆盖已经存在的快照。
// Windows 上旧的 os.Link + 删除临时名还会影响后续替换 state.json，
// publishNewStateFile 按平台实现，这里锁住「第二个写入者不生效」的语义。
func TestPublishInitialStateKeepsExistingFile(t *testing.T) {
	path := filepath.Join(t.TempDir(), "state.json")
	first := stateFile{Accounts: map[string]stateAccount{"u1": {Credits: 10}}}
	second := stateFile{Accounts: map[string]stateAccount{"u1": {Credits: 99}}}

	if err := publishInitialState(path, first); err != nil {
		t.Fatalf("first publish: %v", err)
	}
	if err := publishInitialState(path, second); err != nil {
		t.Fatalf("second publish must be a no-op: %v", err)
	}

	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read state: %v", err)
	}
	if !bytes.Contains(raw, []byte(`"credits": 10`)) || bytes.Contains(raw, []byte(`"credits": 99`)) {
		t.Fatalf("existing snapshot was overwritten: %s", raw)
	}
}
