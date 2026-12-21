// sse.go 处理上游 SSE 流：聚合成单个 OpenAI 响应，或透传给客户端。
package upstream

import (
	"bufio"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"sort"
	"strings"
	"time"

	"workbuddy2api/internal/session"
)

// errEmptyStream 上游返回 200 但没有有效 SSE 数据帧（空流/只有注释/[DONE]）。
// 用哨兵错误替代裸 fmt.Errorf：StreamHint 的调用方（handler 流式路径）需要区分
// 「上游空流」与「客户端断连写失败」——空流是上游缺陷，应记 502 观测；写失败是
// 客户端已走，日志口径不同。Aggregate 与 StreamHint 共用同一哨兵（errors.Is 判定）。
var errEmptyStream = errors.New("upstream stream contained no valid data events")

// IsEmptyStreamError 报告错误是否为「上游空流」（无有效 SSE 帧）——供 handler
// 在流式路径把空流记为失败观测（HTTP 头已发出只能 200，但日志/状态应收敛到
// upstream_parse 同语义），与客户端断连类错误区分。
func IsEmptyStreamError(err error) bool { return errors.Is(err, errEmptyStream) }

// HeadVetoError 首帧否决：网关向客户端写出第一个字节**之前**，上游第一帧就是
// error 帧（6004 限流 / 审核 / 会话失效），或干脆一个有效帧都没有。
//
// 为什么单独成一类：这一帧不是「已开流的失败」，整次尝试对客户端无痕——调用方
// 可以照常换号重试，客户端最终拿到别的账号的成功响应，而不是「HTTP 200 + error
// 帧」（SSE 一旦发过字节就无法改状态码，此前只能这么兜底）。
//
// Payload 是 error 帧原文（空串 = 零有效帧），供调用方按分类处置账号，并在轮转
// 全败时把原文透传给客户端。
type HeadVetoError struct{ Payload string }

func (e *HeadVetoError) Error() string {
	if e.Payload == "" {
		return "upstream produced no frame before head commit"
	}
	return "upstream error frame before head commit: " + e.Payload
}

// errTruncatedStream 上游流「中途断掉」：转发过有效帧，但既没有 finish_reason
// 也没有 data: [DONE] 就 EOF（服务端流超时、限流后直接关 TCP 等）。
// 与 errEmptyStream 分开：那是「一帧都没有」，这是「有内容但没正常收尾」——
// 两种上游缺陷在日志里应能区分。
var errTruncatedStream = errors.New("upstream stream ended before completion")

// IsTruncatedStreamError 报告错误是否为「上游截断」——供 handler 在流式路径把
// 截断记为失败观测（HTTP 头已发出只能 200，但日志/状态不应留下成功）。
// 告知客户端的义务由 StreamHint 在 [DONE] 之前插入的 error 帧与截断终态帧承担。
func IsTruncatedStreamError(err error) bool { return errors.Is(err, errTruncatedStream) }

// TruncationFinishReason 上游没有给出正常收尾时（既无 finish_reason 也无
// data: [DONE] 就 EOF = 断流）如实上报的截断终态取值。
//
// 为什么是 "length"：OpenAI 协议的 finish_reason 词表里没有「上游断流」这一项，
// 而客户端真正需要知道的事实是「这条输出是残缺的，别当完整结果用」——"length"
// 是唯一既合法又让三条适配器如实标截断的取值：
//   - chat：finish_reason="length"（客户端据此提示被截断）；
//   - responses：response.incomplete + incomplete_details.reason=max_output_tokens
//     （见 server/routers/responses.py 的 finish_reason=="length" 分支）；
//   - messages：stop_reason="max_tokens"。
//
// 不给这个取值时，三条路径各自 default 成「正常完成」（空 finish_reason /
// response.completed / end_turn），客户端把半截内容当完整答案落库——那是静默丢内容。
// 同一判据（!sawDone）本文件处理残缺 tool_calls 时早已在用：代码知道这是截断，
// 只是此前没让它出现在客户端可见的协议字段里。
//
// 流式与非流式共用这一个常量，避免两处口径漂移（改一处忘另一处）。
const TruncationFinishReason = "length"

// Aggregate 读取完整 SSE 流，聚合 delta.content 为单个 OpenAI chat.completion 响应。
// 分片/半行由 bufio.Reader.ReadString 处理；遇到 "data: [DONE]" 结束。
// tool_calls 以流式 delta 到达（按 index 合并：首片带 id/type/name，后续只带 arguments 片段）。
func Aggregate(r io.Reader) (map[string]any, error) {
	br := bufio.NewReaderSize(r, 64*1024)
	var (
		id, model     string
		created       float64
		content       strings.Builder
		reasoning     strings.Builder
		role          = "assistant"
		finishReason  = "stop"
		usage         map[string]any
		gotAnyContent bool
		validEvents   int
		sawDone       bool // 上游显式发过 data: [DONE]（正常收尾）
		sawFinish     bool // 上游显式给过非空 finish_reason（与默认值 "stop" 区分开）
		toolCalls     = map[int]map[string]any{}
		toolOrder     []int
		// toolSeq 缺 index 的 tool_call 的分配序号源：跨帧延续「最近分配」槽位，
		// 同帧内递增（见 mergeToolCallsChunk 注释）。
		toolSeq int
		// idIndex id → 已分配的 index：跨帧持续（延续碎片的 id 常出现在后续帧），
		// 供缺 index 时按 id 归位既有调用（见 mergeToolCallsChunk 注释）。
		idIndex = map[string]int{}
	)
	// appendContent 是「已取到正文」（gotAnyContent latch）的唯一写入点：delta 与
	// message 两路 content 都必须经此并入，规约只有一份（issue #142）——
	//   S1 空串不算「已取到正文」、不占 latch 名额：OpenAI 风格 role-only 首帧
	//      （delta.content=""）和整条空 message 帧是常态帧，若空串置位 latch，
	//      后续真正文会被 message 回退分支的 !gotAnyContent 守卫静默拒绝；
	//   S2 空串本身也无可追加字节，跳过 WriteString 与追加语义自洽。
	appendContent := func(txt string) {
		if txt == "" {
			return
		}
		content.WriteString(txt)
		gotAnyContent = true
	}
	// mergeToolCallsChunk 把一段 tool_calls 数组按 index 合并进累计表。
	// delta（流式分片，按 index 累积）与 message（非 delta 整条）共用同一合并逻辑，
	// 保证「上游给的身份/函数名不丢、arguments 拼接语义一致」。
	//
	// index 缺失兼容：OpenAI 规范要求 delta 帧的 tool_call 带 index（标记分片归属），
	// 但部分上游省略它。此前缺 index 一律归 0——多调用场景下不同 call 被合并进同一
	// index 槽，arguments 串联、name 互相覆盖（数据污染）。修法按「id 优先、lastIdx 兜底」：
	//   - 带 index → 按 index 累积（合规形态，零改动）；
	//   - 缺 index 带 id 且 id 已见过 → 延续该 id 所在 index；
	//   - 缺 index 带 id 且 id 是新的 → 开新序号（多调用不合并）；
	//   - 缺 index 无 id → 追加到最近收到碎片的 index（单个调用的延续分片无 id
	//     是标准形态），无既往则开新号。
	// 带 index 的碎片照常按 index 累积，不受影响。
	// nextToolIndex 分配下一个不冲突的缺 index 序号：从 toolSeq 起递增跳过既有
	// index（合规流的 index 是 0..N-1，缺 index 的补位不能覆盖它们）。
	nextToolIndex := func() int {
		for {
			idx := toolSeq
			toolSeq++
			if _, used := toolCalls[idx]; !used {
				return idx
			}
		}
	}
	mergeToolCallsChunk := func(tcs []any) {
		for _, tc := range tcs {
			call, ok := tc.(map[string]any)
			if !ok {
				continue
			}
			idx := -1
			if v, ok := call["index"].(float64); ok {
				idx = int(v)
			} else if cid := strings.TrimSpace(func() string { v, _ := call["id"].(string); return v }()); cid != "" {
				if mid, seen := idIndex[cid]; seen {
					idx = mid // 该 id 已归位过：延续既有调用（跨帧有效）
				} else {
					idx = nextToolIndex()
				}
			} else if len(toolOrder) > 0 {
				idx = toolOrder[len(toolOrder)-1] // 无 id 碎片：延续最近调用
			} else {
				idx = nextToolIndex()
			}
			merged, seen := toolCalls[idx]
			if !seen {
				merged = map[string]any{"index": idx}
				toolCalls[idx] = merged
				toolOrder = append(toolOrder, idx)
			}
			if cid := strings.TrimSpace(func() string { v, _ := call["id"].(string); return v }()); cid != "" {
				idIndex[cid] = idx
			}
			if cid, _ := merged["id"].(string); strings.TrimSpace(cid) != "" {
				idIndex[strings.TrimSpace(cid)] = idx
			}
			mergeToolCallDelta(merged, call)
		}
	}
	// mergeMessageFields 把非 delta 的完整 message 内容并入聚合（message 是整条下发，
	// 非流式拼接，content 只取一次）。role/reasoning_content/tool_calls 与 delta 分支
	// 同构透出；content 同样置 gotAnyContent，与 delta 路径的 latch 语义一致
	// （一帧整条 message 之后，后续 delta 帧不重复追加）。
	mergeMessageFields := func(msg map[string]any) {
		if r2, ok := msg["role"].(string); ok && r2 != "" {
			role = r2
		}
		if txt, ok := msg["content"].(string); ok {
			appendContent(txt)
		}
		if rc, ok := msg["reasoning_content"].(string); ok {
			reasoning.WriteString(rc)
		}
		if tcs, ok := msg["tool_calls"].([]any); ok {
			mergeToolCallsChunk(tcs)
		}
	}
	for {
		line, err := br.ReadString('\n')
		if err != nil && err != io.EOF {
			return nil, err
		}
		line = strings.TrimRight(line, "\r\n")
		if strings.HasPrefix(line, "data: ") {
			payload := strings.TrimPrefix(line, "data: ")
			if payload == "[DONE]" {
				// 上游显式结束：停止读取，DONE 之后的任何数据一律忽略。
				sawDone = true
				break
			} else {
				// 粘帧（issue #197）：一个 data 行里塞了多个 JSON 对象。流式路径在
				// writeFrame 里拆分；聚合路径此前直接解析失败后静默 continue ——
				// 内容不是「报错」而是**整段丢失**，比流式那边更隐蔽。这里拆开后
				// 逐个并入聚合。
				chunks := []string{payload}
				if parts := splitConcatenatedJSON(payload); len(parts) > 1 {
					log.Printf("WARN: [upstream] 聚合流 data 帧内含 %d 个 JSON 对象（上游粘帧）→ 拆开并入",
						len(parts))
					chunks = parts
				}
				for _, one := range chunks {
					var chunk map[string]any
					if json.Unmarshal([]byte(one), &chunk) != nil {
						continue
					}
					// 有效事件计数：仅 JSON 解析成功的数据帧计入（解析失败沿用静默 continue）。
					validEvents++
					if v, ok := chunk["id"].(string); ok && id == "" {
						id = v
					}
					if v, ok := chunk["model"].(string); ok && model == "" {
						model = v
					}
					if v, ok := chunk["created"].(float64); ok && created == 0 {
						created = v
					}
					if u, ok := chunk["usage"].(map[string]any); ok {
						usage = u
					}
					if ch, ok := chunk["choices"].([]any); ok {
						for _, ci := range ch {
							c, _ := ci.(map[string]any)
							if c == nil {
								continue
							}
							if fr, ok := c["finish_reason"].(string); ok && fr != "" {
								finishReason = fr
								sawFinish = true
							}
							if delta, ok := c["delta"].(map[string]any); ok {
								if r2, ok := delta["role"].(string); ok && r2 != "" {
									role = r2
								}
								if txt, ok := delta["content"].(string); ok {
									appendContent(txt)
								}
								if rc, ok := delta["reasoning_content"].(string); ok {
									reasoning.WriteString(rc)
								}
								if tcs, ok := delta["tool_calls"].([]any); ok {
									mergeToolCallsChunk(tcs)
								}
							}
							// 有的上游把完整消息放在 message 里（非 delta）：
							// 整条并入（role/content/reasoning_content/tool_calls），
							// 与 delta 分支同构。delta 已取过正文（gotAnyContent）则跳过
							// （避免与 delta 路径重复拼接——PR #134 的 latch 语义）。
							if msg, ok := c["message"].(map[string]any); ok && !gotAnyContent {
								mergeMessageFields(msg)
							}
						}
					}
				}
			}
		}
		if err == io.EOF {
			break
		}
	}
	if validEvents == 0 {
		// 上游返回 200 但没有任何有效数据事件（空流/只有 [DONE]/只有注释行）：
		// 不再合成空 content 的假成功响应，直接报错，由 handler 映射为 502 upstream_parse。
		return nil, errEmptyStream
	}
	// 断流如实上报：既没给 finish_reason 也没给 data: [DONE] 就 EOF（上游连接中断），
	// 此时 finishReason 还是初始默认值 "stop"——直接下发等于告诉客户端「模型正常
	// 说完了」，而半截正文/残缺 tool_calls 会被当完整结果。同一判据（!sawDone）下方
	// 处理 tool_calls 时早已在用，这里只是让它同时出现在客户端可见的 finish_reason 上。
	// 已收到任一正常收尾信号（sawFinish 或 sawDone）则一律不动。
	if !sawDone && !sawFinish {
		finishReason = TruncationFinishReason
	}
	if id == "" {
		id = fmt.Sprintf("chatcmpl-%d", time.Now().UnixNano())
	}
	if created == 0 {
		created = float64(time.Now().Unix())
	}
	// reasoningBackfill（issue #135）：整轮没有正文、也没有工具调用时，把思考
	// 原文当正文下发 —— 只看 content 的客户端否则会看到空回复。正常轮次零改动。
	bodyText := content.String()
	if ReasoningFallbackEnabled() && bodyText == "" && len(toolOrder) == 0 && reasoning.Len() > 0 {
		bodyText = reasoning.String()
	}
	message := map[string]any{
		"role":    role,
		"content": bodyText,
	}
	if reasoning.Len() > 0 {
		message["reasoning_content"] = reasoning.String()
	}
	if len(toolOrder) > 0 {
		sort.Ints(toolOrder)
		calls := make([]map[string]any, 0, len(toolOrder))
		for _, idx := range toolOrder {
			calls = append(calls, toolCalls[idx])
		}
		// P1b：流被截断时 tool_call 的 arguments 是残缺 JSON（解析失败），不把脏参数
		// 交给客户端——残留分片会被客户端解析成非法 JSON 卡死会话。截断的两个来源：
		//   - finish_reason=="length"（模型因 max_tokens 提前中止）；
		//   - 上游连接中断（EOF 收尾但未发 data: [DONE]，sawDone=false）。
		// 完整参数原样保留（正例零改动）；空参数（无参工具）不是截断，同样保留。
		// 此前只认 finish_reason=="length"，EOF 截断的 tool_calls 残缺参数被原样下发。
		if finishReason == TruncationFinishReason || !sawDone {
			calls = dropTruncatedToolCalls(calls)
		}
		// 收尾补齐仍为空的 id/type（issue #547）：上游整条流都没给 id 时，
		// 聚合结果里 tool_call 的 id 会一直是空串，严格客户端按 id 配对工具结果
		// 会直接中断。id 现造一个稳定的非空值，type 缺省补 "function"。
		for _, call := range calls {
			if v, _ := call["id"].(string); strings.TrimSpace(v) == "" {
				call["id"] = newToolCallID()
			}
			if v, _ := call["type"].(string); strings.TrimSpace(v) == "" {
				call["type"] = "function"
			}
		}
		if len(calls) > 0 {
			message["tool_calls"] = calls
		}
	}
	resp := map[string]any{
		"id":      id,
		"object":  "chat.completion",
		"created": int64(created),
		"model":   model,
		"choices": []any{
			map[string]any{
				"index":         0,
				"message":       message,
				"finish_reason": finishReason,
			},
		},
	}
	if usage != nil {
		// OpenAI 非流式 usage 必含 total_tokens。上游若只发 prompt_tokens +
		// completion_tokens（部分上游末帧缺 total），网关合成补齐——否则严格按
		// schema 校验的客户端收不到 total_tokens。已有 total 或二者缺一不补
		// （不臆造：单边有值无法合成可信的 total）。
		// 缓存命中别名归一（见 usage_alias.go）：真命中在 details 里、兼容别名是 0
		// 时，下游读别名会把命中当全量 miss。
		resp["usage"] = normalizeUsageCacheAliases(ensureUsageTotal(usage))
	}
	return resp, nil
}

// ensureUsageTotal 在 usage 缺 total_tokens 但 prompt_tokens/completion_tokens 都在时
// 补齐 total = prompt + completion（通过新 map 合并，不修改原上游 map）。
// 任一缺失或已有 total 时原样返回。
func ensureUsageTotal(u map[string]any) map[string]any {
	if _, ok := u["total_tokens"]; ok {
		return u
	}
	pt, pok := num64(u["prompt_tokens"])
	ct, cok := num64(u["completion_tokens"])
	if !pok || !cok {
		return u
	}
	out := make(map[string]any, len(u)+1)
	for k, v := range u {
		out[k] = v
	}
	out["total_tokens"] = pt + ct
	return out
}

// num64 把 JSON number（float64/int64 均可）归一为 float64；非数字返回 ok=false。
//
// 注意与 payload.go 的类型 switch 语义不同：那边是翻译请求别名字段（非数字拒绝
// 整个请求），这边是聚合响应求和（非数字只跳过合成）。防后人合并两处。
func num64(v any) (float64, bool) {
	switch n := v.(type) {
	case float64:
		return n, true
	case int64:
		return float64(n), true
	case int:
		return float64(n), true
	default:
		return 0, false
	}
}

// mergeToolCallDelta 把流式 tool_call 片段合并到累计对象：
// id/type/function.name **只认首个非空值**，function.arguments 拼接。
//
// 为什么身份字段不能直覆盖（issue #547）：上游后续分片偶尔带空串 id，覆盖会把
// 已经记下的有效 id 抹掉，聚合出来的 tool_call 没有 id，严格客户端（Codex
// app-server / T3 Code）按 call_id 配对工具结果时就中断整轮。同理 name 也可能在
// 后续分片里重复出现（甚至只在前几片为空、后面才补上），这里统一「首个非空胜出」：
// 后续重复值不覆盖，晚到的首个非空值能补上。
func mergeToolCallDelta(merged, delta map[string]any) {
	if v, ok := delta["id"].(string); ok && strings.TrimSpace(v) != "" {
		if cur, _ := merged["id"].(string); strings.TrimSpace(cur) == "" {
			merged["id"] = strings.TrimSpace(v)
		}
	}
	if v, ok := delta["type"].(string); ok && strings.TrimSpace(v) != "" {
		if cur, _ := merged["type"].(string); strings.TrimSpace(cur) == "" {
			merged["type"] = strings.TrimSpace(v)
		}
	}
	df, _ := delta["function"].(map[string]any)
	if df == nil {
		return
	}
	mf, _ := merged["function"].(map[string]any)
	if mf == nil {
		mf = map[string]any{}
		merged["function"] = mf
	}
	if v, ok := df["name"].(string); ok && strings.TrimSpace(v) != "" {
		if cur, _ := mf["name"].(string); strings.TrimSpace(cur) == "" {
			mf["name"] = v
		}
	}
	if v, ok := df["arguments"].(string); ok && v != "" {
		if prev, _ := mf["arguments"].(string); prev != "" {
			mf["arguments"] = prev + v
		} else {
			mf["arguments"] = v
		}
	}
}

// streamToolKey 定位一个流式工具调用：choice 下标 + tool_calls 里的 index。
// 带上 choice 是因为并行多 choice 的流里 index 会在每个 choice 内各自从 0 起。
type streamToolKey struct {
	choice int
	index  int
}

// streamToolState 一个工具调用已经发出去的身份字段。
type streamToolState struct {
	id       string
	nameSent bool
}

// newToolCallID 为缺失 / 空白的工具调用 ID 生成非空 ID（issue #547）。
// 严格客户端（Codex app-server / T3 Code）要求 call_id 非空，否则中断整轮。
func newToolCallID() string {
	return "call_wb_" + session.NewMessageID()[:16]
}

// normalizeStreamToolCalls 在流式透传前统一 tool_calls 的身份字段（issue #547）：
//   - 首片 id 缺失 / 空白 → 现造 call_wb_xxx；type 缺失 / 空白 → "function"；
//   - 后续分片一律删掉 id 键（上游偶尔带空串，覆盖会抹掉客户端已存的有效 call_id）；
//   - function.name 只在首次出现非空值时保留；首片只有 id 没有 name 时，允许后续
//     分片补上 name（按「首片即 seen」直接删会丢掉工具名）。
//
// 与旧的 stripToolCallNames 的差别：那个只收敛 name，id/type 原样透传；现在
// 三者一起收敛，且状态按 choice+index 定位。
func normalizeStreamToolCalls(obj map[string]any, state map[streamToolKey]*streamToolState) {
	choices, _ := obj["choices"].([]any)
	for _, ci := range choices {
		c, _ := ci.(map[string]any)
		if c == nil {
			continue
		}
		choiceIdx := 0
		if v, ok := c["index"].(float64); ok {
			choiceIdx = int(v)
		}
		delta, _ := c["delta"].(map[string]any)
		if delta == nil {
			continue
		}
		tcs, _ := delta["tool_calls"].([]any)
		for _, tci := range tcs {
			tc, _ := tci.(map[string]any)
			if tc == nil {
				continue
			}
			idx := 0
			if v, ok := tc["index"].(float64); ok {
				idx = int(v)
			}
			key := streamToolKey{choice: choiceIdx, index: idx}
			st := state[key]
			fn, _ := tc["function"].(map[string]any)
			if st == nil {
				id, _ := tc["id"].(string)
				if strings.TrimSpace(id) == "" {
					id = newToolCallID()
				} else {
					id = strings.TrimSpace(id)
				}
				tc["id"] = id
				typ, _ := tc["type"].(string)
				if strings.TrimSpace(typ) == "" {
					tc["type"] = "function"
				}
				st = &streamToolState{id: id}
				state[key] = st
				if fn != nil {
					if name, _ := fn["name"].(string); strings.TrimSpace(name) != "" {
						st.nameSent = true
					}
				}
				continue
			}
			delete(tc, "id")
			if fn != nil {
				name, _ := fn["name"].(string)
				if st.nameSent || strings.TrimSpace(name) == "" {
					delete(fn, "name")
				} else {
					st.nameSent = true
				}
			}
		}
	}
}

// StreamErrorFrame 识别「HTTP 200 流里内嵌的失败帧」，返回 (code, message, ok)。
//
// 上游把安全策略拦截（11140 request illegal）这类失败塞在 SSE 里，报文是**顶层**
// {code,msg,displayMsg}——既没有 choices 也没有 error。normalizeFrame 的白名单会把
// code/msg 一并剥掉，客户端于是只看到「干净地停止、无任何失败」，我们自己的日志也只
// 剩一条「段无 finish 结束」，把策略拦截误记成上游断流。
//
// 判据必须**窄**：只认「没有 choices 的帧」——正文里出现「安全审核」「request illegal」
// 甚至字面 11140 都是常态（模型讨论这类话题时就会说这几个词），按文本判必误伤。
func StreamErrorFrame(obj map[string]any) (int, string, bool) {
	if _, has := obj["choices"]; has {
		return 0, "", false
	}
	if _, has := obj["error"]; has { // 已是标准 error 帧：走既有 error-passthrough
		return 0, "", false
	}
	code, _ := obj["code"].(float64)
	if code <= 0 {
		return 0, "", false
	}
	msg, _ := obj["msg"].(string)
	if msg == "" {
		msg, _ = obj["displayMsg"].(string)
	}
	return int(code), msg, true
}

// streamErrorPayload 把内嵌失败帧改写成标准 error 帧：客户端据此看到真实失败，
// 而不是一个空 chunk。code/message 原样带上，requestId 有则带上（排障靠它对上游工单），
// 其余字段不编造。
func streamErrorPayload(code int, msg, payload string) string {
	e := map[string]any{"message": msg, "code": code}
	var obj map[string]any
	if json.Unmarshal([]byte(payload), &obj) == nil {
		if rid, ok := obj["requestId"].(string); ok && rid != "" {
			e["requestId"] = rid
		}
	}
	raw, err := json.Marshal(map[string]any{"error": e})
	if err != nil {
		return payload
	}
	return string(raw)
}

// normalizeFrame 以 OpenAI 流式规范白名单重建帧：仅保留标准字段，
// 剔除上游噪声（finish_reason:"" → null、空 content/refusal、空 tool_calls 列表、
// 空占位 function_call、顶层未知字段），空 delta 键一律省略，
// usage 缺失 → null，保证任意标准客户端按规范解析。
func normalizeFrame(obj map[string]any) map[string]any {
	out := map[string]any{}
	for _, k := range []string{"id", "object", "created", "model", "system_fingerprint", "service_tier"} {
		if v, ok := obj[k]; ok && v != nil {
			out[k] = v
		}
	}
	if _, ok := out["object"]; !ok {
		out["object"] = "chat.completion.chunk"
	}
	if _, ok := out["id"]; !ok {
		out["id"] = "chatcmpl-wb2api"
	}
	if chs, ok := obj["choices"].([]any); ok {
		nchs := make([]any, 0, len(chs))
		for _, ci := range chs {
			c, ok := ci.(map[string]any)
			if !ok {
				continue
			}
			nc := map[string]any{}
			if idx, ok := c["index"]; ok {
				nc["index"] = idx
			}
			delta := map[string]any{}
			if d, ok := c["delta"].(map[string]any); ok {
				if v, ok := d["role"].(string); ok && v != "" {
					delta["role"] = v
				}
				if v, ok := d["content"].(string); ok && v != "" {
					delta["content"] = v
				}
				if v, ok := d["reasoning_content"].(string); ok && v != "" {
					delta["reasoning_content"] = v
				}
				if v, ok := d["refusal"].(string); ok && v != "" {
					delta["refusal"] = v
				}
				if tcs, ok := d["tool_calls"].([]any); ok && len(tcs) > 0 {
					delta["tool_calls"] = tcs
				}
				if fc, ok := d["function_call"]; ok && fc != nil {
					// 空占位 function_call（name/arguments 全空）视为噪声剔除
					keep := false
					if fcm, ok2 := fc.(map[string]any); ok2 {
						n, _ := fcm["name"].(string)
						a, _ := fcm["arguments"].(string)
						keep = n != "" || a != ""
					} else {
						keep = true
					}
					if keep {
						delta["function_call"] = fc
					}
				}
			}
			nc["delta"] = delta
			if fr, ok := c["finish_reason"].(string); ok && fr != "" {
				nc["finish_reason"] = fr
			} else {
				nc["finish_reason"] = nil
			}
			nchs = append(nchs, nc)
		}
		if len(nchs) == 0 {
			// 空 choices 帧（上游纯 usage 帧 / 解析不出 choice 的空壳）按规范合法，
			// 但严格客户端（Google Antigravity 等）见到 `"choices":[]` 会整轮报
			// "no choices in chunk" 判失败。补一个空 delta 的 choice：信息量等价，
			// 宽松与严格两种解析器都收。不带 finish_reason——空值也像终态，
			// 按 finish_reason 计终态的客户端/日志会把它当第二个收尾。
			nchs = append(nchs, map[string]any{"index": 0, "delta": map[string]any{}})
		}
		out["choices"] = nchs
	}
	if rawUsage, ok := obj["usage"]; ok {
		// 逐帧也要归一（见 usage_alias.go）：末帧 usage 里的命中量是面板统计与
		// 下游成本归因的唯一来源，别名留 0 会让整条链读成 miss。
		if u, ok := rawUsage.(map[string]any); ok {
			out["usage"] = normalizeUsageCacheAliases(u)
		} else {
			out["usage"] = rawUsage
		}
	} else {
		out["usage"] = nil
	}
	return out
}

// Stream 透传上游 SSE 到 w（逐帧规范化后 flush），保证至少写一个 [DONE]。
// 调用方必须先设置过 status 200；本函数自设 SSE headers。
// 流式策略：逐帧透传（规范化已剥空 content 噪声），恢复与上游一致的平滑流式。
//
// StreamHint 变体（gateway_hint 任务）：上游 error 帧透传时附加
// error.gateway_hint 字段——message 原文不动，hint 并列补充；hintFn 返回空串
// 或 nil 时与 Stream 行为逐字节一致。
func Stream(w http.ResponseWriter, r io.Reader) error {
	return StreamHint(w, r, nil)
}

// StreamOption StreamHint 的可选行为开关。
type StreamOption func(*streamOptions)

type streamOptions struct {
	// headKeepalive 首帧心跳间隔（见 headkeepalive.go）；0 = 关闭。
	headKeepalive time.Duration
}

// StreamHint 同 Stream，但上游 error 帧透出前把 hintFn(payload) 的返回值写入
// error.gateway_hint。hintFn 为 nil 或返回空串 → 原样透传（零改写）。
// 空流兜底 error 帧（"empty upstream stream"）不带 hint（网关本地故障形态
// 未覆盖，不编造）。
//
// 首帧否决：**首个字节写出前**，若上游第一帧就是 error 帧或整个流零有效帧，
// 不写任何字节直接返回 HeadVetoError —— 调用方换号重试即可，客户端无痕。
func StreamHint(w http.ResponseWriter, r io.Reader, hintFn func(string) string, opts ...StreamOption) error {
	o := streamOptions{}
	for _, opt := range opts {
		if opt != nil {
			opt(&o)
		}
	}
	h := w.Header()
	h.Set("Content-Type", "text/event-stream")
	h.Set("Cache-Control", "no-cache")
	h.Set("Connection", "keep-alive")
	h.Set("X-Accel-Buffering", "no")
	fl, _ := w.(http.Flusher)

	// toolCallState 跨帧记录 delta.tool_calls 的身份字段（按 choice + tool index），
	// 供逐 chunk 透传时生成 / 收敛 id、type 与 name（issue #547）。
	toolCallState := map[streamToolKey]*streamToolState{}

	// reasoningBackfill 的整轮状态（issue #135）：是否出现过正文 / 工具调用，
	// 以及思考通道累积的原文。收尾时若两者都没有而思考有内容，补发一帧正文。
	// 只在开关打开时维护（关掉时零开销、与旧行为逐字节一致）。
	sawContent := false
	sawToolCalls := false
	var reasoningBuf strings.Builder

	// 收尾帧缓冲（issue #135 的帧序修正）：一旦出现 finish_reason，后续帧先存着，
	// 循环结束后按「补发正文 → 原收尾帧 → [DONE]」发出。
	//
	// 为什么必须重排：直接转发的话，补发的 content 排在 finish_reason **之后** ——
	// 很多 OpenAI 兼容客户端看到 finish_reason 就停止累积/渲染，那一帧等于没发，
	// 「只看正文的客户端不再空回复」这个修复对它们完全无效。
	var tailBuf []string
	tailing := false
	// 收尾判据（**独立于 ReasoningFallback 开关**，关掉时也要生效）：
	// 上游是否显式发过 data: [DONE]、是否出现过带 finish_reason 的帧。
	// 两者皆无而流已结束 = 中途断掉，不是「模型说完了」。
	sawDone := false
	sawFinish := false
	// errorSent 本流已向客户端写出过 error 帧（上游 error 透传）：error 帧本身就是终态，
	// 流尾不得再补截断终态——客户端按最后一个终态判结果，「截断」会盖掉「失败」。
	errorSent := false
	flushTail := func() error {
		for _, p := range tailBuf {
			if _, err := io.WriteString(w, "data: "+p+"\n\n"); err != nil {
				return err
			}
		}
		if len(tailBuf) > 0 && fl != nil {
			fl.Flush()
		}
		tailBuf = nil
		return nil
	}

	// firstID 透传流的消息级 id 基准：缓存首个非空上游 id，后续帧缺失/空串时复用
	// （issue #35：同一条 SSE 消息所有帧共用一个真实 id，后台按 id 归并；此前中间帧
	// 一律补 chatcmpl-wb2api 哨兵，造成同流 id 分裂）。全流无真实 id → 才出现哨兵。
	firstID := ""

	// writeRaw 原样写出一帧（绕过 normalizeFrame）并 flush。上游 error 帧（error-passthrough）
	// 与空流错误帧需保留 error 字段，不能被白名单剥掉，故经此写出。
	// gateway_hint：上游 error 帧透出前按 hintFn 附加 error.gateway_hint 字段
	// （error 对象上加一个键，message/code/requestId 等原文不动；hintFn 为
	// nil / 空串 / 非 JSON 帧 → 原样写出，零改写）。
	writeRaw := func(payload string) error {
		if hint := frameGatewayHint(hintFn, payload); hint != "" {
			payload = attachHintToErrorFrame(payload, hint)
		}
		if _, werr := io.WriteString(w, "data: "+payload+"\n\n"); werr != nil {
			return werr
		}
		if fl != nil {
			fl.Flush()
		}
		return nil
	}

	// writeFinishOnlyFrame 写一帧「只有 finish_reason、没有正文」的收尾帧（delta 为空）。
	// 用于断流兜底：让只读 finish_reason 的客户端也知道这一轮是残缺的。
	// 用 JSON 构造而非手拼字符串，避免 id 里出现引号/反斜杠时写出坏帧。
	writeFinishOnlyFrame := func(id, finish string) error {
		if id == "" {
			id = "chatcmpl-wb2api"
		}
		frame := map[string]any{
			"id":      id,
			"object":  "chat.completion.chunk",
			"created": time.Now().Unix(),
			"choices": []any{map[string]any{
				"index":         0,
				"delta":         map[string]any{},
				"finish_reason": finish,
			}},
		}
		raw, merr := json.Marshal(frame)
		if merr != nil {
			return nil // 构造失败不阻断收尾（比写出坏帧更安全的是不写）
		}
		if _, werr := io.WriteString(w, "data: "+string(raw)+"\n\n"); werr != nil {
			return werr
		}
		if fl != nil {
			fl.Flush()
		}
		return nil
	}

	// writeFrame 把 payload 按规范白名单重建后以 data: 帧写出并 flush。
	// 仅 JSON 解析成功时计数记为一次有效转发（JSON 解析失败照常降级原样写出，但不计数）。
	//
	// 声明与赋值分开：粘帧拆分需要递归调用本帧处理（见下方 issue #197 分支）。
	var writeFrame func(string) (int, error)
	writeFrame = func(payload string) (int, error) {
		var obj map[string]any
		valid := 0
		if json.Unmarshal([]byte(payload), &obj) != nil {
			// 粘帧（issue #197）：上游偶发把两个 chunk 塞进同一个 data 行，形如
			// `data: {a} {b}`。原样透传会让客户端按 SSE 规范把整行当一个 JSON 解析，
			// 直接失败在「第二个对象」上，整轮对话作废。这里拆成多个对象逐个走常规
			// 路径，客户端看到的每帧都是单个合法 JSON。
			if parts := splitConcatenatedJSON(payload); len(parts) > 1 {
				log.Printf("WARN: [upstream] data 帧内含 %d 个 JSON 对象（上游粘帧）→ 拆成独立帧透传，首个 %.120q",
					len(parts), truncate(parts[0], 120))
				n := 0
				for _, part := range parts {
					c, werr := writeFrame(part)
					if werr != nil {
						return n, werr
					}
					n += c
				}
				return n, nil
			}
			// 非 JSON 帧：原样降级写出，不计数（与修复前一致）。但「看起来该是 JSON
			// 却解析失败」此前是静默透传，线上完全查不到，这里补一条 WARN——纯文本
			// 心跳不刷屏（looksLikeJSON 只认 { / [ 开头）。
			if looksLikeJSON(payload) {
				log.Printf("WARN: [upstream] data 帧不是合法 JSON → 原样透传 %.160q", truncate(payload, 160))
			}
			if _, werr := io.WriteString(w, "data: "+payload+"\n\n"); werr != nil {
				return 0, werr
			}
			if fl != nil {
				fl.Flush()
			}
			return 0, nil
		}
		// 上游错误帧透传（error-passthrough）：带 error 键的帧**原样写出**，不走
		// normalizeFrame 白名单——白名单会剥掉 error 字段，客户端就看不到上游
		// code/msg/requestId。error.message 即上游原文（如 6004 限流、审核拦截），
		// 计入有效帧（避免误判空流补写 "empty upstream stream"）。
		if _, hasErr := obj["error"]; hasErr {
			errorSent = true
			// 已进入收尾段：先把缓冲的收尾帧发出去，再发错误帧，避免顺序反转。
			if werr := flushTail(); werr != nil {
				return 0, werr
			}
			if werr := writeRaw(payload); werr != nil {
				return 0, werr
			}
			return 1, nil
		}
		// 流内失败帧（HTTP 200 内嵌 {code,msg,displayMsg}，无 choices）：白名单会把
		// code/msg 剥掉，客户端只看到「干净地停止、无任何失败」——如实透出为 error 帧，
		// 并留一行日志（此前这种帧完全无痕，策略拦截被误记成上游断流）。
		if code, msg, ok := StreamErrorFrame(obj); ok {
			log.Printf("WARN: [upstream] 流内失败帧（HTTP 200 内嵌）code=%d msg=%q → 如实透出为 error 帧", code, msg)
			errorSent = true
			if werr := flushTail(); werr != nil {
				return 0, werr
			}
			if werr := writeRaw(streamErrorPayload(code, msg, payload)); werr != nil {
				return 0, werr
			}
			return 1, nil
		}
		// reasoningBackfill：记录整轮是否出现正文/工具调用，并累积思考原文。
		// 放在错误帧早退之后 —— 上游错误帧不属于正常内容，不该参与判定。
		if ReasoningFallbackEnabled() {
			if chs, ok := obj["choices"].([]any); ok {
				for _, ci := range chs {
					c, _ := ci.(map[string]any)
					if c == nil {
						continue
					}
					d, _ := c["delta"].(map[string]any)
					if d == nil {
						continue
					}
					if v, ok := d["content"].(string); ok && v != "" {
						sawContent = true
					}
					if tcs, ok := d["tool_calls"].([]any); ok && len(tcs) > 0 {
						sawToolCalls = true
					}
					if v, ok := d["reasoning_content"].(string); ok && v != "" {
						reasoningBuf.WriteString(v)
					}
				}
			}
		}
		// 统一 tool_calls 的 id/type/name（首片补非空 ID、后续分片不覆盖 id，
		// issue #547），再规范化透传。
		normalizeStreamToolCalls(obj, toolCallState)
		// id 续传：首帧非空真实 id 缓存；后续帧缺 id / 空 id 一律用缓存值，
		// 有自己 id 的帧保持原样（不同流分裂的帧允许各自 id）。
		if firstID == "" {
			if v, ok := obj["id"].(string); ok && v != "" {
				firstID = v
			}
		} else {
			if v, ok := obj["id"].(string); !ok || v == "" {
				obj["id"] = firstID
			}
		}
		if raw, err := json.Marshal(normalizeFrame(obj)); err == nil {
			payload = string(raw)
		}
		valid = 1
		// 收尾观测：出现过 finish_reason 即算上游正常收了尾（与开关无关）。
		if frameHasFinish(obj) {
			sawFinish = true
		}
		// 帧序修正：出现 finish_reason 后（含本条）先缓冲，等补发正文后再发。
		// 开关关闭时整段不执行 —— 与改造前逐字节一致。
		if ReasoningFallbackEnabled() && (tailing || frameHasFinish(obj)) {
			tailing = true
			tailBuf = append(tailBuf, payload)
			return valid, nil
		}
		if _, werr := io.WriteString(w, "data: "+payload+"\n\n"); werr != nil {
			return 0, werr
		}
		if fl != nil {
			fl.Flush()
		}
		return valid, nil
	}

	br := bufio.NewReaderSize(r, 64*1024)
	validFrames := 0
	// headOpen 首帧否决窗口：尚未向客户端写出任何字节。窗口内遇到上游 error 帧
	// （或整个流零有效帧）就返回 HeadVetoError 而不写字节——上层据此换号重试，
	// 客户端看不到这次失败（见 HeadVetoError）。
	headOpen := true
	// 首帧心跳（见 headkeepalive.go）：否决窗口开着时经辅助协程读行、本协程按节拍写注释帧；
	// 窗口一关就直接读。注释帧不关闭否决窗口（它不是上游内容，首帧仍可能是 error 帧要换号）。
	// 注释帧的写失败不在这里返回（此时辅助协程可能正在读）：只停掉心跳，真实帧的写会碰到
	// 同一个错误并正常返回。
	var hb *headHeartbeat
	hbDead := false
	if o.headKeepalive > 0 {
		hb = newHeadHeartbeat(br, o.headKeepalive)
		defer hb.stop()
	}
	heartbeat := func() {
		if hbDead {
			return
		}
		if _, werr := io.WriteString(w, ": keepalive\n\n"); werr != nil {
			hbDead = true
			return
		}
		// 只能直接 Flush：辅助协程此刻可能正在读 br。
		if fl != nil {
			fl.Flush()
		}
	}
	readLine := func() (string, error) {
		if hb != nil && headOpen {
			return hb.readLine(heartbeat)
		}
		return br.ReadString('\n')
	}
readLoop:
	for {
		line, err := readLine()
		trimmed := strings.TrimRight(line, "\r\n")
		switch {
		case strings.HasPrefix(trimmed, "data: [DONE]"):
			// 上游显式结束：停止读取，DONE 之后的任何数据（含垃圾帧）一律不再透传。
			// [DONE] 统一在循环结束后写出，保证恰好一个。
			sawDone = true
			break readLoop
		case strings.HasPrefix(trimmed, "data: "):
			payload := strings.TrimPrefix(trimmed, "data: ")
			if headOpen {
				headOpen = false
				// 带 error 键的帧即上游 error-passthrough 形态（判据同 writeFrame）：
				// 它不含可用正文，换号重试对客户端无痕。
				// 粘帧（issue #197）：首行是 `{a} {b}` 时整行解析失败，首帧是其中第一个对象。
				// 不拆开探测的话粘在第一个位置的 error 帧会漏过否决，响应头照常提交、
				// 客户端拿到 200 + error 帧（writeFrame 随后才拆）。
				var probe map[string]any
				first := payload
				if json.Unmarshal([]byte(first), &probe) != nil {
					probe = nil
					if parts := splitConcatenatedJSON(payload); len(parts) > 1 {
						first = parts[0]
						if json.Unmarshal([]byte(first), &probe) != nil {
							probe = nil
						}
					}
				}
				if probe != nil {
					if _, hasErr := probe["error"]; hasErr {
						return &HeadVetoError{Payload: first}
					}
					// 流内失败帧（HTTP 200 内嵌顶层 {code,msg}，无 choices；判据同
					// writeFrame 的 StreamErrorFrame）：首帧即失败同样否决换号——否则
					// 响应头一旦提交，可重试的失败（11140 审核拦截、6021 队列满）就只能
					// 以「200 + error 帧」透给客户端。payload 改写成标准 error 帧后再带出，
					// FrameKind 与末端错误映射的口径和 writeFrame 的透出形态一致。
					if code, msg, ok := StreamErrorFrame(probe); ok {
						return &HeadVetoError{Payload: streamErrorPayload(code, msg, first)}
					}
				}
			}
			n, werr := writeFrame(payload)
			validFrames += n
			if werr != nil {
				return werr
			}
		case trimmed != "":
			// 注释/其他行：原样透传，并补回帧分隔空行。
			// shortcut: 这一行就提交了响应头，首帧否决窗口随之关闭（首帧即注释的
			// 形态罕见，不为此缓冲整段头部）。补空行避免与下一个 data 帧粘连。
			headOpen = false
			if _, werr := io.WriteString(w, line); werr != nil {
				return werr
			}
			if _, werr := io.WriteString(w, "\n"); werr != nil {
				return werr
			}
			if fl != nil {
				fl.Flush()
			}
		}
		// 空行（帧分隔）吞掉：本函数自产 "\n\n"
		if err != nil {
			if err == io.EOF {
				break
			}
			return err
		}
	}
	// 空流（0 有效帧）：尚未写出任何字节时先走首帧否决（上层换号比补一帧假成功的
	// error 更有价值）；已经写过注释/心跳行（响应头已提交）则只能照旧兜底——先写一帧
	// error（绕过 normalizeFrame 原样保留 error 字段），再补 [DONE] 保证客户端能正常
	// 收尾，并返回非 nil error 供调用方记录。
	// 网关本地空流兜底帧走 hintFn=nil 的直写路径：该形态未覆盖（不编造 hint），
	// 且 writeRaw 的 hintFn 闭包在空流路径下可能携带上一帧的上下文造成误配。
	if validFrames == 0 {
		if headOpen {
			return &HeadVetoError{}
		}
		_ = writeRaw(`{"error":{"message":"upstream stream ended before completion (empty upstream stream)","type":"upstream_error","code":"upstream_parse"}}`)
	}
	// 保证恰好写一个 [DONE]（上游漏发时兜底补上）。
	// reasoningBackfill：整轮无正文、无工具调用，但思考通道有内容 —— 补发一帧
	// 正文，让只看 content 的客户端拿到输出，而不是判成「模型没有输出」。
	// 放在 [DONE] 之前，客户端仍按正常流收尾；开关关闭时这段不执行。
	if ReasoningFallbackEnabled() && !sawContent && !sawToolCalls && reasoningBuf.Len() > 0 {
		rid := firstID
		if rid == "" {
			rid = "chatcmpl-wb2api"
		}
		chunk := map[string]any{
			"id":      rid,
			"object":  "chat.completion.chunk",
			"created": time.Now().Unix(),
			"choices": []any{map[string]any{
				"index":         0,
				"delta":         map[string]any{"content": reasoningBuf.String()},
				"finish_reason": nil,
			}},
		}
		if raw, merr := json.Marshal(chunk); merr == nil {
			if _, werr := io.WriteString(w, "data: "+string(raw)+"\n\n"); werr != nil {
				return werr
			}
			if fl != nil {
				fl.Flush()
			}
		}
	}
	// 收尾帧（含 finish_reason 与之后的 usage 帧）：补发正文之后才发，
	// 客户端才会把正文算进这一轮。
	if err := flushTail(); err != nil {
		return err
	}
	// 截断判定：转发过有效帧，但上游既没给 finish_reason、也没给 [DONE] 就结束
	// —— 连接中断（流超时 / 限流后直接关 TCP），不是「模型说完了」。
	//
	// 为什么保留 [DONE] 兜底而不换掉它：管理端 responses 转换层依赖 chat 流以
	// [DONE] 收尾来补齐推理事件，去掉会让 /v1/responses 的思考内容显示不全
	// （实测回归过、已回退）。所以收尾契约不动，只在 [DONE] **之前**插两条帧。
	//
	// 判据与非流式 Aggregate 同构：那边同样以 !sawDone 认定「未正常收尾」。
	// 空流（validFrames == 0）走上方的 errEmptyStream 分支，不重复判定。
	// 已写出 error 帧同样算终态：否则「上游报错后断开」会被后面补的 length 帧洗成
	// 「只是截断」，客户端据此续写一条注定失败的回合。
	truncated := validFrames > 0 && !sawDone && !sawFinish && !errorSent
	if truncated {
		// 第一帧：截断终态 finish_reason=length（TruncationFinishReason）。
		//
		// 为什么必须补这一帧：只补 error 帧时，**只读 finish_reason 的客户端**
		// （很多 SDK 都是）看到的是空 finish_reason + 正常 [DONE]，仍把半截回答当
		// 完整结果；responses 适配器按 finish_reason 分流，也仍会回
		// response.completed。补上 length 之后三条适配器同时如实标截断：
		// chat 侧看到 length，responses 侧走 incomplete(max_output_tokens)，
		// messages 侧走 max_tokens —— 与非流式 Aggregate 的口径一致。
		//
		// 只在这一层一个终态都没发过时补（truncated 已含 !sawFinish 与 !sawDone），
		// 否则两个 finish_reason 里后一个会把前一个洗掉。
		if werr := writeFinishOnlyFrame(firstID, TruncationFinishReason); werr != nil {
			return werr
		}
		// 第二帧：本地 error 帧，给「优先识别 error」的客户端（NarraFork 等）判失败 /
		// 可续跑。两者语义不冲突：error 帧说「这是故障」，finish_reason 帧说
		// 「内容被截断了」。
		//
		// 本地判定帧不走 writeRaw：它的 hintFn 是给**上游** error 帧配建议用的，
		// 这里不是上游错误，不编造 hint。
		if _, werr := io.WriteString(w,
			"data: {\"error\":{\"message\":\"upstream stream ended before completion\",\"type\":\"upstream_error\",\"code\":\"upstream_truncated\"}}\n\n"); werr != nil {
			return werr
		}
	}
	if _, err := io.WriteString(w, "data: [DONE]\n\n"); err != nil {
		return err
	}
	if fl != nil {
		fl.Flush()
	}
	if validFrames == 0 {
		return errEmptyStream
	}
	if truncated {
		return errTruncatedStream
	}
	return nil
}

// frameHasFinish 判断一帧是否携带收尾信号（choices[].finish_reason 非 null / 非空）。
// 只用于流式帧序重排（issue #135）：收尾帧之后的帧要被缓冲。
func frameHasFinish(obj map[string]any) bool {
	chs, ok := obj["choices"].([]any)
	if !ok {
		return false
	}
	for _, ci := range chs {
		c, _ := ci.(map[string]any)
		if c == nil {
			continue
		}
		switch v := c["finish_reason"].(type) {
		case nil:
			// null = 还在生成
		case string:
			if v != "" {
				return true
			}
		default:
			return true
		}
	}
	return false
}

// frameGatewayHint 取 error 帧的 gateway_hint（hintFn 缺失/异常返回空串 → 不附加）。
func frameGatewayHint(hintFn func(string) string, payload string) string {
	if hintFn == nil {
		return ""
	}
	// panic 隔离：hint 判定是补充功能，任何实现缺陷不得击穿流透传主路径。
	defer func() { _ = recover() }()
	return strings.TrimSpace(hintFn(payload))
}

// attachHintToErrorFrame 在 error 帧的 error 对象上附加 gateway_hint 字段。
// message/code/requestId 等既有键原样保留（只加不改）；非 JSON / 无 error 对象 →
// payload 原样返回（宁可不加 hint 也不破坏原文透传）。
func attachHintToErrorFrame(payload, hint string) string {
	var obj map[string]any
	if json.Unmarshal([]byte(payload), &obj) != nil {
		return payload
	}
	e, ok := obj["error"].(map[string]any)
	if !ok {
		return payload
	}
	e["gateway_hint"] = hint
	out, err := json.Marshal(obj)
	if err != nil {
		return payload
	}
	return string(out)
}
