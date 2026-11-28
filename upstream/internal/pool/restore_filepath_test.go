package pool

import (
	"os"
	"path/filepath"
	"testing"

	"workbuddy2api/internal/auth"
)

// TestSyncToDirRestoresFilePath 重启后从 state.json 恢复的账号必须拿到来源文件路径。
//
// 背景：pool.New 的 load() 用 state.json 里每个 uid 建**占位凭证**（&auth.Auth{UID}，
// FilePath 为空），启动时的 SyncToDir 再把这个号的完整凭证 AdoptNewer 进占位对象。
// AdoptNewer 早先不拷贝 FilePath，于是这类账号在内存里永远没有落盘目标：令牌保活 /
// 签到刷新成功后 SaveAtomic 恒失败（no FilePath set），新令牌写不回文件——上游轮换
// refresh token 后，磁盘留着已作废的旧值，下次重启该号直接刷新失败。
func TestSyncToDirRestoresFilePath(t *testing.T) {
	dir := t.TempDir()
	fp := filepath.Join(dir, "workbuddy-restore.json")
	raw := []byte(`{"auth":{"accessToken":"at","refreshToken":"rt","expiresAt":9999999999,` +
		`"domain":"www.codebuddy.cn","realm":"cn"},"account":{"uid":"u1","nickname":"柒"}}`)
	if err := os.WriteFile(fp, raw, 0o600); err != nil {
		t.Fatal(err)
	}

	// 预置 state.json：模拟上一轮进程已经落过盘（因此本次启动走占位凭证路径）。
	state := filepath.Join(dir, "state.json")
	if err := os.WriteFile(state, []byte(`{"accounts":{"u1":{"credits":0}}}`), 0o600); err != nil {
		t.Fatal(err)
	}

	p := New(state)
	t.Cleanup(p.Close)

	auths, err := auth.LoadDir(dir)
	if err != nil {
		t.Fatal(err)
	}
	if len(auths) != 1 {
		t.Fatalf("auths=%d want 1", len(auths))
	}
	p.SyncToDir(auths)

	a := p.AuthByUID("u1")
	if a == nil {
		t.Fatal("u1 未进池")
	}
	if got := a.FilePathValue(); got != fp {
		t.Fatalf("FilePath=%q want %q（占位凭证没拿到来源文件路径）", got, fp)
	}
	// 落盘目标存在后，刷新成功的新令牌必须能写回（这正是日志里失败的那一步）。
	if err := a.SaveAtomic(); err != nil {
		t.Fatalf("SaveAtomic: %v（刷新成功但令牌无法落盘）", err)
	}
}
