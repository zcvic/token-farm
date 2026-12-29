package auth

import (
	"encoding/json"
	"fmt"
	"io"
	"log"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestParseNested(t *testing.T) {
	raw := []byte(`{"auth":{"accessToken":"at","refreshToken":"rt","expiresAt":1753600000,"domain":""},"account":{"uid":"u1","enterpriseId":"e1","nickname":"n1"}}`)
	sa, err := Parse(raw)
	if err != nil {
		t.Fatalf("nested parse err: %v", err)
	}
	if sa.AccessToken != "at" || sa.RefreshToken != "rt" || sa.ExpiresAt != 1753600000 {
		t.Errorf("tokens: %+v", sa)
	}
	if sa.UID != "u1" || sa.EnterpriseID != "e1" || sa.Nickname != "n1" {
		t.Errorf("account: %+v", sa)
	}
}

func TestParseFlat(t *testing.T) {
	raw := []byte(`{"accessToken":"at","refreshToken":"rt","expiresAt":1753600000,"uid":"u2","nickname":"n2"}`)
	sa, err := Parse(raw)
	if err != nil || sa.UID != "u2" || sa.AccessToken != "at" {
		t.Fatalf("flat: %+v %v", sa, err)
	}
}

func TestParseMissingToken(t *testing.T) {
	if _, err := Parse([]byte(`{"uid":"u3"}`)); err == nil {
		t.Fatal("want error for missing accessToken")
	}
}

func TestSaveAtomicRoundtrip(t *testing.T) {
	dir := t.TempDir()
	fp := filepath.Join(dir, "workbuddy-u1.json")
	a := &Auth{AccessToken: "at", RefreshToken: "rt", ExpiresAt: 1753600000,
		UID: "u1", EnterpriseID: "e1", Nickname: "n1", FilePath: fp}
	if err := a.SaveAtomic(); err != nil {
		t.Fatalf("save: %v", err)
	}
	if _, err := os.Stat(fp + ".tmp"); !os.IsNotExist(err) {
		t.Error("tmp file should not remain")
	}
	raw, err := os.ReadFile(fp)
	if err != nil {
		t.Fatalf("read: %v", err)
	}
	b, err := Parse(raw)
	if err != nil {
		t.Fatalf("reparse: %v", err)
	}
	if b.AccessToken != "at" || b.UID != "u1" || b.EnterpriseID != "e1" {
		t.Errorf("roundtrip: %+v", b)
	}
}

// TestLoadDirLoadsAllValid 不再按 region 过滤：所有可解析的 auth 文件都被加载，
// 解析失败的文件静默跳过。
func TestLoadDirLoadsAllValid(t *testing.T) {
	dir := t.TempDir()
	cn := `{"auth":{"accessToken":"at1","refreshToken":"r","expiresAt":1,"domain":""},"account":{"uid":"cn1"}}`
	other := `{"auth":{"accessToken":"at2","refreshToken":"r","expiresAt":1,"domain":"example.com"},"account":{"uid":"u2"}}`
	bad := `not json`
	os.WriteFile(filepath.Join(dir, "workbuddy-cn1.json"), []byte(cn), 0o600)
	os.WriteFile(filepath.Join(dir, "workbuddy-u2.json"), []byte(other), 0o600)
	os.WriteFile(filepath.Join(dir, "workbuddy-bad.json"), []byte(bad), 0o600)

	list, err := LoadDir(dir)
	if err != nil {
		t.Fatalf("load: %v", err)
	}
	if len(list) != 2 {
		t.Fatalf("want 2 valid accounts, got %+v", list)
	}
	for _, a := range list {
		if a.FilePath == "" {
			t.Error("FilePath not set")
		}
	}
}

func TestNeedsRefresh(t *testing.T) {
	a := &Auth{ExpiresAt: 0}
	if !a.NeedsRefresh(0) {
		t.Error("zero expiry should need refresh")
	}
	a.ExpiresAt = 9999999999
	if a.NeedsRefresh(0) {
		t.Error("far future should not need refresh")
	}
}

// TestParseDeviceToken 嵌套形与扁平形 auth 文件的顶层 device_token 键均被解析。
func TestParseDeviceToken(t *testing.T) {
	nested := []byte(`{"auth":{"accessToken":"at","refreshToken":"rt","expiresAt":1,"domain":""},"account":{"uid":"u1"},"device_token":"dev-tok-nested"}`)
	sa, err := Parse(nested)
	if err != nil {
		t.Fatalf("nested parse: %v", err)
	}
	if sa.DeviceToken != "dev-tok-nested" {
		t.Errorf("nested DeviceToken = %q want %q", sa.DeviceToken, "dev-tok-nested")
	}

	flat := []byte(`{"accessToken":"at","refreshToken":"rt","expiresAt":1,"uid":"u2","device_token":"dev-tok-flat"}`)
	fa, err := Parse(flat)
	if err != nil {
		t.Fatalf("flat parse: %v", err)
	}
	if fa.DeviceToken != "dev-tok-flat" {
		t.Errorf("flat DeviceToken = %q want %q", fa.DeviceToken, "dev-tok-flat")
	}
}

// TestSaveAtomicPreservesDeviceToken SaveAtomic 写回后顶层 device_token 被保留并重新解析回来。
func TestSaveAtomicPreservesDeviceToken(t *testing.T) {
	dir := t.TempDir()
	fp := filepath.Join(dir, "workbuddy-dt.json")
	a := &Auth{AccessToken: "at", RefreshToken: "rt", ExpiresAt: 1,
		UID: "u1", DeviceToken: "persisted-tok", FilePath: fp}
	if err := a.SaveAtomic(); err != nil {
		t.Fatalf("save: %v", err)
	}
	raw, err := os.ReadFile(fp)
	if err != nil {
		t.Fatalf("read: %v", err)
	}
	b, err := Parse(raw)
	if err != nil {
		t.Fatalf("reparse: %v", err)
	}
	if b.DeviceToken != "persisted-tok" {
		t.Errorf("roundtrip DeviceToken = %q want %q", b.DeviceToken, "persisted-tok")
	}
}

// TestLoadDirBackfillsRealm 存量迁移：LoadDir 加载目录时对空 realm 的 auth 自动
// backfill + SaveAtomic；已有 realm 的保持原值（不被 domain 覆盖）；文件全部带标识。
func TestLoadDirBackfillsRealm(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	fixtures := map[string]string{
		"workbuddy-g1.json": `{"auth":{"accessToken":"at","refreshToken":"r","expiresAt":1,"domain":"www.workbuddy.ai"},"account":{"uid":"g1"}}`,
		"workbuddy-c1.json": `{"auth":{"accessToken":"at","refreshToken":"r","expiresAt":1,"domain":""},"account":{"uid":"c1"}}`,
		// 已有 realm 的不因 domain 变化被覆盖：global domain + 显式 cn → 保持 cn
		"workbuddy-c2.json": `{"auth":{"accessToken":"at","refreshToken":"r","expiresAt":1,"domain":"www.workbuddy.ai","realm":"cn"},"account":{"uid":"c2"}}`,
	}
	for name, body := range fixtures {
		if err := os.WriteFile(filepath.Join(dir, name), []byte(body), 0o600); err != nil {
			t.Fatal(err)
		}
	}

	list, err := LoadDir(dir)
	if err != nil {
		t.Fatalf("load: %v", err)
	}
	if len(list) != 3 {
		t.Fatalf("want 3 accounts, got %d", len(list))
	}
	want := map[string]string{"g1": "global", "c1": "cn", "c2": "cn"}
	for _, a := range list {
		// 内存态已补标识
		if got := a.RealmStored(); got != want[a.UID] {
			t.Errorf("uid=%s in-memory realm=%q want %q", a.UID, got, want[a.UID])
		}
		// 落盘文件也带 realm 键
		raw, err := os.ReadFile(a.FilePath)
		if err != nil {
			t.Fatalf("read %s: %v", a.FilePath, err)
		}
		b, err := Parse(raw)
		if err != nil {
			t.Fatalf("reparse %s: %v", a.FilePath, err)
		}
		if got := b.RealmStored(); got != want[a.UID] {
			t.Errorf("uid=%s on-disk realm=%q want %q", a.UID, got, want[a.UID])
		}
	}
}

// TestLoadDirBackfillWriteFailureDoesNotBlock 单个文件在读取后被停用，backfill
// 落盘失败不阻断启动：其他文件照常迁移，LoadDir 不向上抛错。
// （历史纯 CN auth 目录一次性迁移时，个别文件不可写不应让整个服务起不来。）
func TestLoadDirBackfillWriteFailureDoesNotBlock(t *testing.T) {
	t.Parallel()
	dir := t.TempDir()
	good := `{"auth":{"accessToken":"at","refreshToken":"r","expiresAt":1,"domain":"www.workbuddy.ai"},"account":{"uid":"g1"}}`
	if err := os.WriteFile(filepath.Join(dir, "workbuddy-g1.json"), []byte(good), 0o600); err != nil {
		t.Fatal(err)
	}
	bad := `{"auth":{"accessToken":"at","refreshToken":"r","expiresAt":1},"account":{"uid":"c1"}}`
	if err := os.WriteFile(filepath.Join(dir, "workbuddy-c1.json"), []byte(bad), 0o600); err != nil {
		t.Fatal(err)
	}

	list, err := LoadDirWithReader(dir, func(path string) ([]byte, error) {
		raw, err := ReadAuthFile(path)
		if err == nil && filepath.Base(path) == "workbuddy-c1.json" {
			err = os.Rename(path, path+".disabled")
		}
		return raw, err
	})
	if err != nil {
		t.Fatalf("load err=%v want nil (write failure must not block startup)", err)
	}
	if _, err := os.Stat(filepath.Join(dir, "workbuddy-c1.json")); !os.IsNotExist(err) {
		t.Fatalf("backfill recreated a disabled account: %v", err)
	}
	if len(list) != 1 || list[0].UID != "g1" {
		t.Fatalf("only the still-enabled account should load, got %d", len(list))
	}
	// 好文件迁移成功
	raw, _ := os.ReadFile(filepath.Join(dir, "workbuddy-g1.json"))
	b, _ := Parse(raw)
	if b.RealmStored() != "global" {
		t.Errorf("good file realm=%q want global (migration should succeed)", b.RealmStored())
	}
}

// TestLoadDirDuplicateUIDWarning 同 UID 双 realm auth 文件（概率近零的 EDGE）：LoadDir
// 检测到重复 UID 时打 WARN（含两文件路径），且不改变加载行为——后载入者胜出（返回 1 个、
// 不 panic、realm 为后载入者值）。LoadDir 现在有额外 seenUID 副作用，逐字验证 WARN。
func TestLoadDirDuplicateUIDWarning(t *testing.T) {
	dir := t.TempDir()
	// 同一 UID u9 的两个文件：cn realm 文件按文件名排序在前（workbuddy-a-...），
	// global realm 文件在后 → 后载入者（global）胜出。
	cn := `{"auth":{"accessToken":"at1","refreshToken":"r","expiresAt":1,"domain":"www.codebuddy.cn"},"account":{"uid":"u9"}}`
	gl := `{"auth":{"accessToken":"at2","refreshToken":"r","expiresAt":1,"domain":"www.workbuddy.ai"},"account":{"uid":"u9"}}`
	if err := os.WriteFile(filepath.Join(dir, "workbuddy-a-cn.json"), []byte(cn), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "workbuddy-z-global.json"), []byte(gl), 0o600); err != nil {
		t.Fatal(err)
	}

	// 捕获 log 输出（本测试不 t.Parallel：log.SetOutput 是进程级全局，需串行）。
	old := log.Writer()
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	log.SetOutput(w)

	list, err := LoadDir(dir)
	_ = w.Close()
	raw, _ := io.ReadAll(r)
	log.SetOutput(old)

	if err != nil {
		t.Fatalf("load err=%v", err)
	}
	// 行为稳定（不改加载结果）：LoadDir 返回全部可解析文件（去重发生在 pool.SyncToDir
	// 的 UID 键 upsert），不 panic。
	if len(list) != 2 {
		t.Fatalf("want 2 accounts loaded (dedup later in pool), got %d", len(list))
	}
	// WARN 已触发且含两文件路径。
	if !strings.Contains(string(raw), "WARN: uid") ||
		!strings.Contains(string(raw), "duplicated") ||
		!strings.Contains(string(raw), "workbuddy-a-cn.json") ||
		!strings.Contains(string(raw), "workbuddy-z-global.json") {
		t.Errorf("expected WARN with both paths, got output: %s", string(raw))
	}
}

// TestAuthFileGlobUnification (P2-10, 发现 10)：网关 LoadDir 与 cmd 运维工具
// （signin/credit/trial）此前用两套 glob——workbuddy*.json vs workbuddy-*.json，
// 不带连字符的文件（如 workbuddy_new.json）被网关加载却被运维工具跳过。
// 统一导出宽侧模式 AuthFileGlob + 文件清单函数 LoadAuthFiles，cmd 工具复用。
func TestAuthFileGlobUnification(t *testing.T) {
	if AuthFileGlob != "workbuddy*.json" {
		t.Errorf("AuthFileGlob=%q want workbuddy*.json（宽侧为准）", AuthFileGlob)
	}
	dir := t.TempDir()
	doc := `{"auth":{"accessToken":"at","refreshToken":"r","expiresAt":1,"domain":""},"account":{"uid":"u1"}}`
	os.WriteFile(filepath.Join(dir, "workbuddy-cn1.json"), []byte(doc), 0o600)
	os.WriteFile(filepath.Join(dir, "workbuddy_new.json"), []byte(doc), 0o600)

	files, err := LoadAuthFiles(dir)
	if err != nil {
		t.Fatalf("LoadAuthFiles: %v", err)
	}
	if len(files) != 2 {
		t.Fatalf("files=%v want 2（含不带连字符的 workbuddy_new.json）", files)
	}
	// 只断言「两个文件都在」：排序口径是 mtime 升序（见 sortAuthFilesByModTime），
	// 不再是字典序。同一秒内写入时两者 mtime 相同、退回字典序，但那是 tie-break，
	// 不该被这条用例锁死——否则换个文件系统粒度就假红。
	got := map[string]bool{}
	for _, f := range files {
		got[filepath.Base(f)] = true
	}
	for _, want := range []string{"workbuddy-cn1.json", "workbuddy_new.json"} {
		if !got[want] {
			t.Errorf("files 缺 %s: %v", want, files)
		}
	}
}

// TestLoadDirLoadsNonHyphenFile 网关侧零回归锚点：不带连字符文件本就
// 被宽侧 glob 加载，此测试锁死该行为不被"统一"改窄。
func TestLoadDirLoadsNonHyphenFile(t *testing.T) {
	dir := t.TempDir()
	doc := `{"auth":{"accessToken":"at1","refreshToken":"r","expiresAt":1,"domain":""},"account":{"uid":"u1"}}`
	os.WriteFile(filepath.Join(dir, "workbuddy_new.json"), []byte(doc), 0o600)

	list, err := LoadDir(dir)
	if err != nil {
		t.Fatalf("load: %v", err)
	}
	if len(list) != 1 || list[0].UID != "u1" {
		t.Fatalf("list=%+v want 1 account (uid=u1)", list)
	}
}

// TestParseNormalizesMillisExpiresAt 官方 CLI 凭据的 expiresAt 是**毫秒**，解析入口
// 必须归一到秒：不归一的话到期时间落到公元 58800 年，NeedsRefresh 恒 false，token
// 永不刷新，到期后账号静默 401。
//
// 夹具**相对当前时间**构造，不写死毫秒串：写死具体值的用例会在那一天之后变成
// 「已过期」，断言无故变红。
func TestParseNormalizesMillisExpiresAt(t *testing.T) {
	ms := time.Now().Add(28 * 24 * time.Hour).UnixMilli()
	raw := []byte(fmt.Sprintf(
		`{"auth":{"accessToken":"at","refreshToken":"rt","expiresAt":%d,`+
			`"domain":"www.codebuddy.ai"},"account":{"uid":"u1"}}`, ms))
	a, err := Parse(raw)
	if err != nil {
		t.Fatalf("parse: %v", err)
	}
	if want := ms / 1000; a.ExpiresAt != want {
		t.Errorf("ExpiresAt=%d want %d（毫秒未归一）", a.ExpiresAt, want)
	}
	if a.NeedsRefresh(time.Hour) {
		t.Error("28 天后的令牌不该被判定为需要刷新（毫秒被当成秒会恒 true/false）")
	}
	if !a.expiresAtMillis {
		t.Error("来源是毫秒的文件应记住单位，写回时才不会改掉它的口径")
	}
}

// TestSaveAtomicKeepsMillisUnit 毫秒来源的文件写回仍是毫秒。
//
// 反向代价最要紧：按秒写回会把官方桌面端 / CLI 的到期时间缩到 1970 年代，
// 桌面端随后立刻判定过期并要求重新登录。
func TestSaveAtomicKeepsMillisUnit(t *testing.T) {
	dir := t.TempDir()
	fp := filepath.Join(dir, "workbuddy-u1.json")
	ms := time.Now().Add(28 * 24 * time.Hour).UnixMilli()
	raw := []byte(fmt.Sprintf(
		`{"auth":{"accessToken":"at","refreshToken":"rt","expiresAt":%d,`+
			`"domain":"www.codebuddy.ai"},"account":{"uid":"u1"}}`, ms))
	a, err := Parse(raw)
	if err != nil {
		t.Fatalf("parse: %v", err)
	}
	a.FilePath = fp
	a.AccessToken = "at2" // 模拟刷新后写回
	if err := a.SaveAtomic(); err != nil {
		t.Fatalf("save: %v", err)
	}
	out, err := os.ReadFile(fp)
	if err != nil {
		t.Fatalf("read: %v", err)
	}
	var doc struct {
		Auth struct {
			ExpiresAt int64 `json:"expiresAt"`
		} `json:"auth"`
	}
	if err := json.Unmarshal(out, &doc); err != nil {
		t.Fatalf("unmarshal: %v", err)
	}
	if doc.Auth.ExpiresAt != ms {
		// 秒是内存口径，毫秒里不足一秒的部分会被截掉（597ms 这类精度没人需要）；
		// 关键是**量级**没变 —— 按秒写回会得到 1797916099（1970 年代）。
		if got := doc.Auth.ExpiresAt / 1000; got != ms/1000 {
			t.Errorf("写回 expiresAt=%d（秒值 %d）want 毫秒量级的 %d"+
				"（毫秒来源必须仍写毫秒）", doc.Auth.ExpiresAt, got, ms)
		}
	}
}

// TestParseSecondUnitNotMisread 秒制文件不能被误判成毫秒（阈值两侧都要覆盖）。
func TestParseSecondUnitNotMisread(t *testing.T) {
	sec := time.Now().Add(28 * 24 * time.Hour).Unix()
	raw := []byte(fmt.Sprintf(
		`{"auth":{"accessToken":"at","expiresAt":%d},"account":{"uid":"u1"}}`, sec))
	a, err := Parse(raw)
	if err != nil {
		t.Fatalf("parse: %v", err)
	}
	if a.ExpiresAt != sec {
		t.Errorf("秒制被改动: %d want %d", a.ExpiresAt, sec)
	}
	if a.expiresAtMillis {
		t.Error("秒制文件不该被标记成毫秒来源")
	}
}

// TestLoadDirReportCountsBadFiles 热重载要靠失败数决定「本轮只增不删」：
// 坏文件必须被计数，而「扫到后真被删了」的 ErrNotExist 不能计数（否则删除永远
// 被推迟一轮）。
func TestLoadDirReportCountsBadFiles(t *testing.T) {
	dir := t.TempDir()
	good := `{"auth":{"accessToken":"at1","refreshToken":"r","expiresAt":1},"account":{"uid":"u1"}}`
	os.WriteFile(filepath.Join(dir, "workbuddy-u1.json"), []byte(good), 0o600)
	os.WriteFile(filepath.Join(dir, "workbuddy-bad.json"), []byte(`{"auth":`), 0o600)

	list, failed, err := LoadDirReport(dir)
	if err != nil {
		t.Fatalf("load: %v", err)
	}
	if len(list) != 1 || failed != 1 {
		t.Fatalf("list=%d failed=%d want 1/1", len(list), failed)
	}

	// 只有好文件时失败数为 0（正常对齐可以删号）。
	os.Remove(filepath.Join(dir, "workbuddy-bad.json"))
	if _, failed, err := LoadDirReport(dir); err != nil || failed != 0 {
		t.Fatalf("failed=%d err=%v want 0/nil", failed, err)
	}
}

// TestLoadDirOnlyBackfillsWinnerRealm 同 uid 多文件时只给胜出者做 realm 迁移落盘：
// 给落败的旧文件写盘会刷新它的 mtime，下次启动它就成了「最新」，胜负来回翻。
func TestLoadDirOnlyBackfillsWinnerRealm(t *testing.T) {
	dir := t.TempDir()
	write := func(name, at, realm string, mt time.Time) {
		body := fmt.Sprintf(`{"auth":{"accessToken":%q,"refreshToken":"r","expiresAt":1800000000,"domain":"www.codebuddy.cn","realm":%q},"account":{"uid":"u7"}}`, at, realm)
		p := filepath.Join(dir, name)
		if err := os.WriteFile(p, []byte(body), 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.Chtimes(p, mt, mt); err != nil {
			t.Fatal(err)
		}
	}
	// 字典序在后、但内容陈旧的那份故意命名 workbuddy-z-，mtime 设为 2020；
	// 它缺 realm，正是「载入时补写会刷新 mtime」的那一份。
	write("workbuddy-z-stale.json", "at-stale", "", time.Date(2020, 1, 1, 0, 0, 0, 0, time.UTC))
	write("workbuddy-a-fresh.json", "at-fresh", "cn", time.Date(2026, 1, 1, 0, 0, 0, 0, time.UTC))

	// 连续三次启动胜者不变：只给胜者做迁移落盘，落败的旧文件 mtime 不被刷新。
	for run := 1; run <= 3; run++ {
		list, err := LoadDir(dir)
		if err != nil || len(list) != 2 {
			t.Fatalf("第 %d 次 load err=%v n=%d", run, err, len(list))
		}
		if got := list[len(list)-1].AccessToken; got != "at-fresh" {
			t.Fatalf("第 %d 次：最后一项应是 mtime 最新的凭证（pool 按后载入者胜出），实际 %q", run, got)
		}
	}
}

// TestLoadAuthFilesSortsByModTime 同 uid 多文件时按 mtime 升序载入（最新凭证最后
// 进池）。字典序会给出相反结果，所以这条用例能区分两种排序口径。
func TestLoadAuthFilesSortsByModTime(t *testing.T) {
	dir := t.TempDir()
	// 刻意让**字典序靠后**的文件是**更旧**的，这样字典序与 mtime 序必然相反。
	older := filepath.Join(dir, "workbuddy-z-old.json")
	newer := filepath.Join(dir, "workbuddy-a-new.json")
	doc := `{"auth":{"accessToken":"at","refreshToken":"r","expiresAt":1,"domain":""},"account":{"uid":"u1"}}`
	if err := os.WriteFile(older, []byte(doc), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(newer, []byte(doc), 0o600); err != nil {
		t.Fatal(err)
	}
	// 显式把 older 的时间改早一小时，避免依赖两次写入的先后。
	past := time.Now().Add(-time.Hour)
	if err := os.Chtimes(older, past, past); err != nil {
		t.Fatal(err)
	}

	files, err := LoadAuthFiles(dir)
	if err != nil {
		t.Fatalf("LoadAuthFiles: %v", err)
	}
	if len(files) != 2 {
		t.Fatalf("files=%v want 2", files)
	}
	if filepath.Base(files[0]) != "workbuddy-z-old.json" {
		t.Errorf("第一个应为更旧的 workbuddy-z-old.json，实际 %v（字典序会把它排后面，说明没按 mtime）", files)
	}
	if filepath.Base(files[1]) != "workbuddy-a-new.json" {
		t.Errorf("最后一个应为最新的 workbuddy-a-new.json，实际 %v", files)
	}
}

// TestLoadDirNewestCredentialWins 端到端：同 uid 两个文件时，**最后载入**的必须是
// mtime 最新那份——池层（pool.SyncToDir）是「后载入者覆盖」，所以顺序决定胜出者。
// 这是本项真正要修的故障形态（陈旧备份把新 token 覆盖掉）。
func TestLoadDirNewestCredentialWins(t *testing.T) {
	dir := t.TempDir()
	stale := filepath.Join(dir, "workbuddy-z-stale.json")
	fresh := filepath.Join(dir, "workbuddy-a-fresh.json")
	write := func(path, token string) {
		doc := `{"auth":{"accessToken":"` + token + `","refreshToken":"r","expiresAt":1,"domain":""},"account":{"uid":"u1"}}`
		if err := os.WriteFile(path, []byte(doc), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	write(stale, "OLD")
	write(fresh, "NEW")
	past := time.Now().Add(-time.Hour)
	if err := os.Chtimes(stale, past, past); err != nil {
		t.Fatal(err)
	}

	list, err := LoadDir(dir)
	if err != nil {
		t.Fatalf("LoadDir: %v", err)
	}
	if len(list) != 2 {
		t.Fatalf("LoadDir 不去重，应返回 2 个条目（去重在 pool 层），实际 %d", len(list))
	}
	// 池层「后载入者胜出」→ 最后一个必须是 mtime 最新的那份。
	last := list[len(list)-1]
	if got := last.AccessTokenValue(); got != "NEW" {
		t.Errorf("最后一个应是 mtime 最新的 NEW，实际 %q（陈旧备份胜出 = 本项要修的故障）", got)
	}
}

// TestAdoptNewer 账号目录热重载的原地更新：令牌只向「更新」方向走（在途刷新写回的
// 新令牌不能被文件里的旧值盖回），非令牌字段（昵称 / 线路 / 权重）随时跟上磁盘。
func TestAdoptNewer(t *testing.T) {
	base := func() *Auth {
		return &Auth{UID: "u1", AccessToken: "old", RefreshToken: "old-r", ExpiresAt: 1000,
			Domain: "www.codebuddy.cn", realm: "cn"}
	}

	t.Run("磁盘令牌更新时采纳", func(t *testing.T) {
		a := base()
		src := &Auth{UID: "u1", AccessToken: "new", RefreshToken: "new-r", ExpiresAt: 2000,
			Domain: "www.workbuddy.ai", realm: "global", Nickname: "n2"}
		if !a.AdoptNewer(src) {
			t.Fatal("应报告有改动")
		}
		if a.AccessToken != "new" || a.RefreshToken != "new-r" || a.ExpiresAt != 2000 {
			t.Errorf("令牌未被采纳: %+v", a)
		}
		if a.Realm() != "global" {
			t.Errorf("realm=%q want global", a.Realm())
		}
		if a.Nickname != "n2" {
			t.Errorf("nickname=%q want n2", a.Nickname)
		}
	})

	t.Run("磁盘令牌更旧时保留内存里的新令牌", func(t *testing.T) {
		a := base()
		a.AccessToken, a.ExpiresAt = "fresh", 3000 // 模拟在途刷新刚写回
		src := &Auth{UID: "u1", AccessToken: "old", RefreshToken: "old-r", ExpiresAt: 1000, realm: "cn"}
		if a.AdoptNewer(src) {
			t.Error("旧令牌不该被采纳")
		}
		if a.AccessToken != "fresh" {
			t.Errorf("token=%q want fresh（刚刷新的令牌被文件旧值盖回）", a.AccessToken)
		}
	})

	t.Run("令牌相同也采纳非令牌字段", func(t *testing.T) {
		a := base()
		src := &Auth{UID: "u1", AccessToken: "old", RefreshToken: "old-r", ExpiresAt: 1000,
			realm: "cn", ProxyName: "line-2", Weight: 3, Nickname: "改名"}
		if !a.AdoptNewer(src) {
			t.Error("非令牌字段变了应报告改动")
		}
		if a.ProxyName != "line-2" || a.Weight != 3 || a.Nickname != "改名" {
			t.Errorf("非令牌字段未跟上: %+v", a)
		}
	})

	t.Run("静态 Key 以令牌不同为准", func(t *testing.T) {
		a := &Auth{UID: "u1", AccessToken: "k1"} // 过期时刻都为 0
		src := &Auth{UID: "u1", AccessToken: "k2"}
		if !a.AdoptNewer(src) {
			t.Error("静态 Key 换新应采纳")
		}
		if a.AccessToken != "k2" {
			t.Errorf("token=%q want k2", a.AccessToken)
		}
	})

	// FilePath 是「刷新成功后写回哪个文件」的唯一来源。占位凭证（state.json 恢复）
	// 没有路径，不补的话 SaveAtomic 恒报 no FilePath set（详见 pool 的恢复测试）。
	t.Run("来源文件路径跟随磁盘", func(t *testing.T) {
		a := &Auth{UID: "u1"} // 占位对象：无 FilePath
		src := &Auth{UID: "u1", AccessToken: "at", FilePath: "/auths/a.json"}
		if !a.AdoptNewer(src) {
			t.Fatal("补上 FilePath 应报告改动")
		}
		if a.FilePath != "/auths/a.json" {
			t.Errorf("FilePath=%q want /auths/a.json", a.FilePath)
		}
		// 同 uid 多文件时后载入者（胜出文件）必须覆盖旧路径，否则写入会落到落败文件。
		if !a.AdoptNewer(&Auth{UID: "u1", AccessToken: "at", FilePath: "/auths/b.json"}) {
			t.Fatal("换成胜出文件应报告改动")
		}
		if a.FilePath != "/auths/b.json" {
			t.Errorf("FilePath=%q want /auths/b.json", a.FilePath)
		}
		// 纯内存构造（无来源文件）不得把已有路径清空。
		if a.AdoptNewer(&Auth{UID: "u1", AccessToken: "at"}) {
			t.Error("空 FilePath 不该报告改动")
		}
		if a.FilePath != "/auths/b.json" {
			t.Errorf("FilePath 被空值清掉: %q", a.FilePath)
		}
	})
}
