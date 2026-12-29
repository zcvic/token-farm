// payload_extras.go 出站 chat body 的客户端形态字段：cache_retention / reasoning_summary / extra_vars。
//
// 依据 2026-12-25 双版本真机抓包（CN 5.13.2 / GL 5.13.4）与静态拆包
// （cli/dist/codebuddy-lite-wb.mjs 的客户端实现）：
//
//	{"cache_retention":"long","extra_vars":{...},"max_tokens":...,
//	 "messages":[...],"model":"...","reasoning_effort":"high",
//	 "reasoning_summary":"auto","stream":true,"stream_options":{"include_usage":true},...}
//
// 三条规则（与客户端逐条对齐，均「缺才补、已有不动」）：
//  1. cache_retention —— 客户端 resolveCacheRetention()：缺省 "long"；
//  2. reasoning_summary —— 客户端 injectReasoningSummaryIfNeeded()：
//     reasoning_effort / reasoningEffort / reasoning.effort 任一为字符串，或
//     thinking.type=enabled，且 body 尚无 reasoning_summary 时写 "auto"；
//  3. extra_vars —— 客户端 message_initiator_request_processor 的 {initiator,
//     interactionType} + harnessMetadata（JSON 字符串，不是对象）。
package upstream

import (
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"strings"
	"time"
)

const defaultCacheRetention = "long"

// procStartMs 进程启动毫秒时间：派生 contextWindowId 的 UUIDv7 时间字段用它。
var procStartMs = time.Now().UnixMilli()

type harnessMetadata struct {
	SchemaVersion   int                 `json:"schemaVersion"`
	HarnessVersion  string              `json:"harnessVersion"`
	StepIndex       int                 `json:"stepIndex"`
	ContextWindowID string              `json:"contextWindowId"`
	Agent           harnessMetadataAgnt `json:"agent"`
}

type harnessMetadataAgnt struct {
	Depth int `json:"depth"`
}

// injectClientExtras 在已解析的出站 body 上补三条客户端形态字段。
func injectClientExtras(obj map[string]any, cliVersion, convKey, convReqID string) {
	if obj == nil {
		return
	}
	if _, has := obj["cache_retention"]; !has {
		obj["cache_retention"] = defaultCacheRetention
	}
	if _, has := obj["reasoning_summary"]; !has && reasoningRequested(obj) {
		obj["reasoning_summary"] = "auto"
	}
	if _, has := obj["extra_vars"]; !has {
		obj["extra_vars"] = buildClientExtraVars(obj, cliVersion, convKey, convReqID)
	}
}

// reasoningRequested 复刻客户端 injectReasoningSummaryIfNeeded 的开启判据。
func reasoningRequested(obj map[string]any) bool {
	for _, k := range []string{"reasoning_effort", "reasoningEffort"} {
		if _, ok := obj[k].(string); ok {
			return true
		}
	}
	if r, ok := obj["reasoning"].(map[string]any); ok {
		if _, ok := r["effort"].(string); ok {
			return true
		}
	}
	if th, ok := obj["thinking"].(map[string]any); ok {
		if typ, _ := th["type"].(string); strings.EqualFold(strings.TrimSpace(typ), "enabled") {
			return true
		}
	}
	return false
}

// buildClientExtraVars 组装 extra_vars（客户端 message_initiator_request_processor +
// buildHarnessMetadata 的形态）。
func buildClientExtraVars(obj map[string]any, cliVersion, convKey, convReqID string) map[string]any {
	if cliVersion == "" {
		cliVersion = defaultCliVersionCN
	}
	raw, err := json.Marshal(harnessMetadata{
		SchemaVersion:   1,
		HarnessVersion:  cliVersion,
		StepIndex:       0,
		ContextWindowID: contextWindowIDFor(convKey, convReqID),
		Agent:           harnessMetadataAgnt{Depth: 0},
	})
	if err != nil {
		return nil
	}
	return map[string]any{
		"harnessMetadata": string(raw),
		"initiator":       trailingInitiator(obj),
		"interactionType": "prompt",
	}
}

// trailingInitiator 末条消息的发起方：role=user → "user"，其余续跑形态 → "agent"。
func trailingInitiator(obj map[string]any) string {
	msgs, ok := obj["messages"].([]any)
	if !ok || len(msgs) == 0 {
		return "user"
	}
	last, ok := msgs[len(msgs)-1].(map[string]any)
	if !ok {
		return "user"
	}
	if role, _ := last["role"].(string); strings.EqualFold(strings.TrimSpace(role), "user") {
		return "user"
	}
	return "agent"
}

// contextWindowIDFor 派生上下文窗口 ID（UUIDv7 形态，36 字符带横线）。
func contextWindowIDFor(convKey, convReqID string) string {
	seed := convKey
	if seed == "" {
		seed = convReqID
	}
	if seed == "" {
		seed = "\x00no-conversation"
	}
	sum := sha256.Sum256([]byte("wb2a:ctxwin:" + seed))
	var b [16]byte
	ms := uint64(procStartMs)
	b[0] = byte(ms >> 40)
	b[1] = byte(ms >> 32)
	b[2] = byte(ms >> 24)
	b[3] = byte(ms >> 16)
	b[4] = byte(ms >> 8)
	b[5] = byte(ms)
	copy(b[6:], sum[:10])
	b[6] = (b[6] & 0x0f) | 0x70 // version 7
	b[8] = (b[8] & 0x3f) | 0x80 // RFC 4122 variant
	return fmt.Sprintf("%x-%x-%x-%x-%x", b[0:4], b[4:6], b[6:8], b[8:10], b[10:16])
}
