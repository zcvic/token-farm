package server

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"strings"
	"sync"
	"time"

	"workbuddy2api/internal/prompt"
)

// rescueMemory 只保留「请求形态哈希 → 已确认有效的抢救步骤序列」。
//
// 为什么要记：11-128 的内容拦截多来自 system 指纹，同一客户端同一套 system/tools
// 每轮对话都会撞同一堵墙。此前用 Handler 级全局 degradeGate 直接把整个实例切到
// 中性提示词直到次日 0 点——一个客户端的误报会污染所有客户端的请求（issue #270），
// 而且成功抢救过的形态下一轮还要从 stage 1 重新试一遍。
//
// 现在的语义：
//   - key = (realm, model, mode, promptText, system/developer 内容, tools) 的哈希；
//     只认请求形态，不存正文；
//   - 成功完成一次多级抢救后记住「走到第几步才成功」，30 分钟内同形态请求先按
//     原顺序重放这些步骤再出站；
//   - 重放命中后又被拦 = 记忆失效，立即 forget 并回到逐级试探；
//   - 30 分钟到点自动淘汰，让上游规则放宽后能恢复原始角色语义（成功命中不续期）。
//
// 表空时（绝大多数请求从未撞墙）lookup 直接返回 nil，调用方据此跳过一次整段
// JSON 解码（b8c466db49 的优化：key 计算要解出所有 system 内容与 tools）。
type rescueMemory struct {
	mu      sync.Mutex
	entries map[string]rescueEntry
}

type rescueEntry struct {
	steps   []int
	created time.Time
	used    time.Time
}

// rescueStepTTL 记忆有效期。到期后重放原文，让上游规则放宽时能恢复原始角色语义。
const rescueStepTTL = 30 * time.Minute

// rescueStepLimit 记忆表上限；超出按最久未用淘汰（LRU）。
const rescueStepLimit = 1024

// rescueKey 计算请求形态哈希。仅 passthrough / append 参与：custom 已经用自有
// 提示词替换了 system，不存在「客户端 system 指纹」这条抢救路径。
func rescueKey(body []byte, realm, model, mode, text string) string {
	if mode != "passthrough" && mode != "append" {
		return ""
	}
	var request struct {
		Messages []struct {
			Role    string `json:"role"`
			Content any    `json:"content"`
		} `json:"messages"`
		Tools any `json:"tools"`
	}
	if json.Unmarshal(body, &request) != nil {
		return ""
	}
	var systems []any
	for _, m := range request.Messages {
		if m.Role != "system" && m.Role != "developer" {
			continue
		}
		content := m.Content
		// 客户端会把随请求变化的账务 header 行塞进 system；不剥掉的话每次请求
		// 哈希都不同，记忆永远命不中。
		if s, ok := content.(string); ok {
			var lines []string
			for _, line := range strings.Split(s, "\n") {
				if isVolatileBillingLine(line) {
					continue
				}
				lines = append(lines, line)
			}
			content = strings.Join(lines, "\n")
		}
		systems = append(systems, []any{m.Role, content})
	}
	if len(systems) == 0 {
		return ""
	}
	b, err := json.Marshal([]any{realm, model, mode, text, systems, request.Tools})
	if err != nil {
		return ""
	}
	sum := sha256.Sum256(b)
	return hex.EncodeToString(sum[:])
}

// billingHeaderKey 账务 header 的键名主干。拆开拼接是为了不在源码里留下完整
// 指纹串（本仓上游净化层会处理它，这里只用于判断「这一行随请求变化」）。
const billingHeaderKey = "x-anthropic-billing-"

// isVolatileBillingLine 判断一行是否是该忽略的账务 header。
//
// 客户端常见的两种写法都覆盖：带冒号+值的键值行，以及裸键名行；大小写不敏感。
func isVolatileBillingLine(line string) bool {
	l := strings.ToLower(strings.TrimSpace(line))
	return strings.HasPrefix(l, billingHeaderKey)
}

// empty 判断记忆表是否为空。调用方先查它，表空就不必为计算 key 解码整段 body。
func (m *rescueMemory) empty() bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	return len(m.entries) == 0
}

// lookup 返回该形态已确认的抢救步骤（副本）。超过 TTL 的条目当场删除：
// 到点重试原文，上游规则一旦放宽就能恢复原始角色语义。
func (m *rescueMemory) lookup(key string, now time.Time) []int {
	if key == "" {
		return nil
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	e, ok := m.entries[key]
	if !ok {
		return nil
	}
	if now.Sub(e.created) >= rescueStepTTL {
		delete(m.entries, key)
		return nil
	}
	e.used = now
	m.entries[key] = e
	return append([]int(nil), e.steps...)
}

// forget 删除一条记忆（重放后仍被拦 = 形态已变，记忆失效）。
func (m *rescueMemory) forget(key string) {
	if key == "" {
		return
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	delete(m.entries, key)
}

// remember 记录一次成功抢救。空 key / 空步骤不记；已存在时只更新使用时刻，
// 保留原 created（TTL 不因命中而续期）。
func (m *rescueMemory) remember(key string, steps []int, now time.Time) {
	if key == "" || len(steps) == 0 {
		return
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.entries == nil {
		m.entries = make(map[string]rescueEntry)
	}
	if e, ok := m.entries[key]; ok {
		e.used = now
		m.entries[key] = e
		return
	}
	if len(m.entries) >= rescueStepLimit {
		var oldest string
		var at time.Time
		for k, e := range m.entries {
			if oldest == "" || e.used.Before(at) {
				oldest, at = k, e.used
			}
		}
		delete(m.entries, oldest)
	}
	m.entries[key] = rescueEntry{
		steps:   append([]int(nil), steps...),
		created: now,
		used:    now,
	}
}

// applyRescueStep 应用一级抢救。必须严格按顺序重放：先拆句再搬家，与直接搬
// 原始整段 system 的结果不同。
func applyRescueStep(body []byte, step int) ([]byte, bool) {
	switch step {
	case 1:
		return splitSystemMessages(body)
	case 2:
		return prompt.MoveSystemToUser(body)
	case 3:
		return prompt.Rewrite(body, prompt.Degraded), true
	}
	return body, false
}

// splitSystemMessages 把最长的那条 system/developer 消息按句界拆成多条 system 消息。
//
// 本仓基线 prompt 包没有 SplitSystemMessages，这里在消费侧保留等价实现：只拆最长的
// 一条 system/developer，按句末标点切分并保留标点；没有可拆的句子时返回 false。
func splitSystemMessages(body []byte) ([]byte, bool) {
	if len(body) == 0 {
		return body, false
	}
	var obj map[string]any
	if err := json.Unmarshal(body, &obj); err != nil {
		return body, false
	}
	msgs, ok := obj["messages"].([]any)
	if !ok || len(msgs) == 0 {
		return body, false
	}
	best, bestLen := -1, 0
	for i, m := range msgs {
		mm, ok := m.(map[string]any)
		if !ok {
			continue
		}
		role, _ := mm["role"].(string)
		if role != "system" && role != "developer" {
			continue
		}
		txt, ok := mm["content"].(string)
		if !ok || len(txt) <= bestLen {
			continue
		}
		best, bestLen = i, len(txt)
	}
	if best < 0 {
		return body, false
	}
	parts := splitSentences(msgs[best].(map[string]any)["content"].(string))
	if len(parts) < 2 {
		return body, false
	}
	rebuilt := make([]any, 0, len(msgs)+len(parts)-1)
	rebuilt = append(rebuilt, msgs[:best]...)
	for _, p := range parts {
		rebuilt = append(rebuilt, map[string]any{"role": "system", "content": p})
	}
	rebuilt = append(rebuilt, msgs[best+1:]...)
	obj["messages"] = rebuilt
	out, err := json.Marshal(obj)
	if err != nil {
		return body, false
	}
	return out, true
}

// splitSentences 按句末标点切分并保留标点；句界后的空白丢掉（消息边界本身即分隔）。
func splitSentences(text string) []string {
	var out []string
	start := 0
	for i := 0; i < len(text); i++ {
		switch text[i] {
		case '.', '!', '?':
			if i+1 < len(text) && (text[i+1] == ' ' || text[i+1] == '\n' || text[i+1] == '\t') {
				if seg := strings.TrimSpace(text[start : i+1]); seg != "" {
					out = append(out, seg)
				}
				start = i + 1
			}
		}
	}
	if seg := strings.TrimSpace(text[start:]); seg != "" {
		out = append(out, seg)
	}
	return out
}
