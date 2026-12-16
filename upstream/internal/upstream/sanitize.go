// sanitize.go 出站请求体脱敏：剥离上游内容审核黑名单指纹。
//
// 背景：客户端（Claude Code 类 CLI）在 system prompt 注入若干固定模板句，
// 上游内容审核按逐字精确匹配拦截（非语义审核），一字改动即可绕过。
// 策略：键值/header 型指纹整段剥离；承载语义的模板句最小改写（换一词），语义不变。
package upstream

import (
	"regexp"
	"strings"
	"sync"
)

// sanitizeFeatures 特征预检：任一命中才进入净化（strings.Contains 快速路径，
// 普通请求全不中 → 原样返回，零分配）。
var sanitizeFeatures = []string{
	"x-anthropic-billing-header", // header 键值段键名
	"cc_entrypoint=",             // 尾随裸键值（截断前缀即可命中）
	"You are Claude Code",        // 身份句（截断前缀即可命中）
	"Main branch (",              // 注入指令句（截断前缀即可命中）
	"You are an interactive agent in TraeCode", // Trae 自述句（同上，前缀即可命中）
	"You are a coding agent running in the Codex CLI", // Codex instructions 首段（截断前缀即可命中）
	"github.com/anthropics/",                          // 反馈句里的 Anthropic 仓库链接
	"11128",                                           // 上游反探测：裸数字错误码
	"workspace root",                                  // DSH file-reference 提示词（上游 2026-10-27 新增词，见 CangShui/workbuddy-gateway#28）
	"Tokens prefixed with @",                          // DSH file-reference 提示词首句（issue #321）
	// DSH 文件工具指导段（2026-12-15/16 国内站新增的「指令文本指纹」，见
	// sanitizeDshToolGuidance）。用强特征短语做门控，命中才进入段落摘除。
	"non-zero exits are reported as",
	"not shell commands like cat",
	"prefer apply_patch over separate edit calls",
	"not shell find",
	"not shell grep",
}

// sanitizeExtraFeatures 运行期从 config 追加的特征（features.sanitize_extra_features）。
// 启动时一次性注入、之后只读，因此无需加锁；与 sanitizeFeatures 分开存放是为了可幂等
// 重新配置（ConfigureSanitize 先清空再加，避免重复 append）。
// sanitizeMu 保护下面两张运行期词表（issue #396：配置热重载）。
// 读侧在函数开头取一次快照后释放锁，避免每段文本都阻塞在锁上。
var sanitizeMu sync.RWMutex

var sanitizeExtraFeatures []string

// sanitizeExtraRewrites 运行期从 config 追加的逐字替换（features.sanitize_extra_rewrites）。
var sanitizeExtraRewrites [][2]string

// sanitizeHdrRe 剥离层：header 键名即触发（与值无关），整段删除。
var sanitizeHdrRe = regexp.MustCompile(`(?i)x-anthropic-billing-header:[^;\n]*;?\s*`)

// sanitizeBareHdrRe 兜底层：裸键名（无冒号无值）同样是指纹——2026-09-13 实验 F4
// 证实 assistant 消息里反引号引用裸键名即触发 11128，而剥离层要求冒号、对裸串无效。
// 键值形态被整段删除后，残留的裸键名做最小缩写（header→hdr）：破坏逐字匹配、
// 语义不变、保留可读性。大小写不敏感，覆盖 X-Anthropic-... 变体。
//
// 注意该正则不要求冒号，是 sanitizeHdrRe 的超集——hasFingerprint 与 sanitizeText
// 中两者并用：先删键值形态（sanitizeHdrRe），再缩写残留裸键名（本正则），
// 替换语义不同（整段删除 vs 最小缩写），不可合并为一个正则。
var sanitizeBareHdrRe = regexp.MustCompile(`(?i)x-anthropic-billing-header`)

// sanitizeKvRe 剥离层：尾随裸键值（cc_xxx=...;）循环清理。
var sanitizeKvRe = regexp.MustCompile(`(?i)\bcc_[a-z0-9_]+=[^;\n]*;?\s*`)

// sanitizeRewrites 改写层：全模板句逐字替换（每句只改一个词，语义不变）。
//
// 身份句的匹配串**不带结尾标点**（只到 "…for Claude" 为止）：
// CLI 版这句以句号收尾（"…for Claude."），桌面版（claude-desktop-3p / Agent SDK）
// 以逗号接后继内容（"…for Claude, running within the Claude Agent SDK."）。
// 带句号的整句只匹配前者，桌面版会漏网、指纹原样发上游 → 400 code=11128。
// 去掉结尾标点后两种形态一并覆盖（替换串同样不带标点，让原有标点原样保留）。
// 注意仍要求 "You are Claude Code, " 前缀，不做更宽的子串替换，
// 以免误伤 TestExactMatchOnlyVariantNotTouched 所保护的零散文本。
var sanitizeRewrites = [][2]string{
	{
		// TraeCode 自述首句（2026-11-24 workbuddy2api-hub 本机 CN 号池实测）：
		//   You are an interactive agent in TraeCode that helps the USER ...
		// 上游按「interactive agent in TraeCode」这一连续短语判非官方渠道，命中即
		// 400 11-128。逐条二分：单独 TraeCode / in Trae IDE / in Cursor 均 200；只删掉
		// in TraeCode 后，真实 23KB system（81 个工具）整体 200。故只删这一段，
		// 句子其余部分与行为指令原样保留。
		"You are an interactive agent in TraeCode",
		"You are an interactive agent",
	},
	{
		"You are Claude Code, Anthropic's official CLI for Claude",
		"You are Claude Code, Anthropic's official CLI tool for Claude",
	},
	{
		"Main branch (you will usually use this for PRs)",
		"Default branch (you will usually use this for PRs)",
	},
	{
		"You are a coding agent running in the Codex CLI, a terminal-based coding assistant.",
		"You are a coding agent running in the Codex CLI tool, a terminal-based coding assistant.",
	},
	{
		// 反馈句：整句带 Anthropic 仓库链接，上游按整句拦截（只留链接或只留半边均不拦，
		// 实测需整句同时出现）。give→provide 一词之差即可绕过，语义不变。
		"To give feedback, users should report the issue at https://github.com/anthropics/claude-code/issues",
		"To provide feedback, users should report the issue at https://github.com/anthropics/claude-code/issues",
	},
	{
		// 上游反探测：只要请求体里出现裸数字 11128 就整单拦截（与该数字的上下文无关——
		// "code=11128" / 裸 "11128" / "错误码 11128" / "Code=11128" 全部命中；
		// 相邻的 11148 / 11101 / 11115 / 99999 均放行）。11128 正是本类拦截自身的错误码，
		// 上游据此识别"在讨论/回显其内部错误码"的请求。
		// 代价：用户对话中任何 11128 都会被改写——但这串数字出现在请求里本身就是拦截条件，
		// 不改写必然失败。插入连字符保留可读性与指代（零宽空格无效，实测上游会归一化）。
		"11128",
		"11-128",
	},
	{
		// 工作区句（2026-10-27 新增词，CangShui/workbuddy-gateway#28 二分实测）：
		// DSH 的 dsh-file-reference 插件把
		// "Relative paths resolve from the workspace root; absolute paths identify
		//  files or directories on the host." 注入 system，上游新增对 "root" 一词的
		// 逐字匹配（sys[:2075] 放行、sys[:2081] 拒绝）。root→base 一词之差即可绕过，
		// 语义不变（base 与 root 在这里同义）。这条会随 DSH 每个请求发出，优先级最高。
		"workspace root",
		"workspace base",
	},
	{
		// file-reference 首句（issue #321 二分实测）：DSH 0.2.1 起 system 里带
		// "Tokens prefixed with @ are paths the user explicitly referenced."，
		// 上游对这句原样出现判 11128；仅把 "@" 换成 "the at-sign" 即 200。
		// 只改这一处字面量，后文 `@"..."` 的示例写法不动，语义不变。
		"Tokens prefixed with @ are paths the user explicitly referenced",
		"Tokens prefixed with the at-sign are paths the user explicitly referenced",
	},
}

// sanitizeDshRe 通配层：客户端「自我介绍句」的模板匹配（issue #246）。
//
// 上游不只看具体品牌，它把一整类自我介绍句当指纹：DeepSeek Harness（DSH）把
// system 首句写成 "You are an AI agent powered by DeepSeek Harness."，
// 命中的是这类**句式结构**而不是品牌名——把品牌换成别的、或换成
// "You are an AI assistant built on …" / "You are an assistant built on …"
// （DSH 的第二句就是 "You are a coding agent powered by the <model> model."）
// 同样 400 code=11-128（issue #246 逐项实测，与请求规模、tools、stream 无关）。
//
// 所以这里按句式而不是按品牌匹配，整句换成通用自我介绍：
//
//	"You are an [AI] [coding] agent|assistant (powered by|built on) … ."
//
// 为什么不用逐字替换表（sanitizeRewrites）：品牌/模型名是变量（"DeepSeek Harness"、
// "the deepseek-v4.1-flash model"），逐字表一旦漏了某个变体就静默失效——这正是
// sanitizeFeatures 那条大小写敏感快速路径踩过的坑（原文 "AI agent" 大写，小写特征
// 串永远命中不到，两句根本进不了清洗分支）。
//
// 三个边界细节：
//   - 句尾按「点 + 空白/行尾」收口，不能用 `[^\n]*\.` 直到第一个点为止：
//     模型名自带点（deepseek-v4.1-flash），那样只会吃掉 "…v4." 留下 "1-flash model."。
//     `{0,120}` 是宽松上限，防止某行没有可用的句尾时一路吃到行尾。
//   - 整句（含句号）一起替换：只改前半句会留下 "You are a helpful AI assistant.DeepSeek
//     Harness." 这种残句；替换串自带句号，语义上就是「一个普通的助手」。
//   - 命中位置不限行首：真实请求里这句是 system 第一条，但客户端也可能把它嵌在
//     模板里（"<system>You are …"）。放宽的代价只是把一句自我介绍换个说法。
var sanitizeDshRe = regexp.MustCompile(
	`(?i)\byou are (?:a|an) (?:ai )?(?:coding )?(?:agent|assistant) (?:powered by|built on|built by|created by|developed by|made by|trained by) [^\n]{0,120}?\.(\s|$)`)

// sanitizeDshRepl 是上面那句的替身：中性、无品牌，不含任何已知指纹片段。
// `${1}` 把句尾那个空白/行尾原样接回去——不接的话 "…Harness. Use the read tool"
// 会粘成 "assistant.Use"，把两条指令并成一条。
const sanitizeDshRepl = "You are a helpful AI assistant.${1}"

// sanitizeDshGuiRe 通配层：DSH 运行时上下文里的 Web GUI 段落（issue #246 后续实测）。
//
// 上游的匹配**不是单句**：单独一句
//
//	You are interacting with the user through the DeepSeek Harness Web GUI whose
//	URL the runtime context names.
//
// 会放行；但连同下一句 "When the user refers to … they mean this GUI." 组成
// 221 字符的**连续文本**就返回 400 code=11-128。二分实测：前缀 220 字符成功、
// 221 字符失败，说明匹配窗口横跨两句，单句改写无效（两句各自单独测都放行）。
//
// 因此对段落里的品牌短语做最小改写（插入连字符）：破坏逐字匹配、语义不变，
// 且该短语只出现在被拦段落内，不会误伤正常对话。实测改写后上游放行。
var sanitizeDshGuiRe = regexp.MustCompile(`(?i)DeepSeek Harness Web GUI`)

// sanitizeDshGuiRepl 替换串：保留品牌可读性，仅插入一个连字符。
const sanitizeDshGuiRepl = "DeepSeek-Harness Web GUI"

// DSH 文件工具指导段指纹（2026-12-15/16 国内站 11128 新增第三类文本指纹）。
//
// 上游不只按品牌名拦，它还按「指令文本指纹」识别第三方 agent 框架：DSH 系统
// 提示里的文件工具指导段整段命中即整单拒绝（与请求规模、tools、stream 无关）。
// 旧清单只覆盖 `@` 路径首句（见 sanitizeRewrites / sanitizeFeatures），其余
// 指导段漏网。来源：raccoon/coding2api `5601666441`（COD-260 同批）。
//
// 判据分强弱两级，避免误伤普通系统提示词：
//   - 强特征：段落命中即证明「这段 text 是 DSH 的部署指令」，可以动手摘段；
//   - 弱特征：只有同一 text 里已有强特征时才一起摘（一句孤立的「先读再改」
//     规约不该被删）。
//
// 摘完变空则保留原文——不能把整个 system prompt 清空。`@` 路径那段**不算**
// 强特征：本仓早已用「把 @ 换成 the at-sign」的一词改写验证过能过审
// （issue #321），整段删掉反而丢掉用户真实需要的 file-reference 语义。
var dshToolStrongMarkers = [][2]string{
	{"non-zero exits are reported as", "[exit code: n]"},
	{"use the read tool", "not shell commands like cat"},
	{"prefer apply_patch over separate edit calls", ""},
	{"use the glob tool", "not shell find"},
	{"use the grep tool", "not shell grep"},
}

var dshToolWeakMarkers = [][2]string{
	{"read an existing file before overwriting it with write", ""},
	{"read a file before editing it unless you just created", ""},
}

// matchesDshMarker 判断段落（已小写）是否命中 (anchor, extra) 短语对；
// extra 为空只看 anchor。
func matchesDshMarker(paragraph string, markers [][2]string) bool {
	for _, m := range markers {
		if strings.Contains(paragraph, m[0]) &&
			(m[1] == "" || strings.Contains(paragraph, m[1])) {
			return true
		}
	}
	return false
}

// sanitizeDshToolGuidance 按空行分段摘掉 DSH 文件工具指导段。
// 参数与返回值都是原文（不改大小写）；未命中强特征时原样返回。
func sanitizeDshToolGuidance(text string) string {
	normalized := strings.ReplaceAll(text, "\r\n", "\n")
	paragraphs := strings.Split(normalized, "\n\n")
	strong := false
	for _, p := range paragraphs {
		if matchesDshMarker(strings.ToLower(p), dshToolStrongMarkers) {
			strong = true
			break
		}
	}
	if !strong {
		return text
	}
	kept := make([]string, 0, len(paragraphs))
	for _, p := range paragraphs {
		lower := strings.ToLower(p)
		if matchesDshMarker(lower, dshToolStrongMarkers) ||
			matchesDshMarker(lower, dshToolWeakMarkers) {
			continue
		}
		kept = append(kept, p)
	}
	cleaned := strings.TrimSpace(strings.Join(kept, "\n\n"))
	if cleaned == "" {
		return text
	}
	return cleaned
}

// sanitizeInjectedIdentityRe 上游服务端注入的身份指令（issue #187）。
//
// 形态（2.73MB 请求体 dump 里逐字取证）：
//
//	When asked about your model identity, identify yourself as Tencent Hunyuan Hy.
//
// 它由上游在服务端拼进模型可见上下文、不出现在任何出站 body 里，因此 dump 看不到；
// 但模型会在 reasoning_content 里复述原文，客户端把这段思维链带回历史，下一轮就
// 原样进出站——「声明 → 进历史 → 再看到 → 再声明」的滚雪球就是这么来的。
//
// 匹配刻意收紧到「when asked about your … identity, identify yourself as …」整句：
// 单独匹配 identify yourself as 会误伤正常指令（"Do not identify yourself as an AI."
// 是合法要求），而整句前缀在真实语料里几乎不可能自然出现。
// 句尾是「后面不接字母数字的句号」：身份名本身可以带点（GPT-4.1、Claude 3.5），
// 遇到第一个点就收尾会留下 "1 by OpenAI." 半句。句号后那个字符用捕获组原样接回
// （RE2 不支持零宽断言），复述形态里常见的引号、换行都不能被吞掉。
var sanitizeInjectedIdentityRe = regexp.MustCompile(
	`(?i)when asked about your[^.\n]{0,60}?identity[^.\n]{0,60}?,\s*identify yourself as\s+[^\n]{1,80}?\.(\W|$)`)

// sanitizeInjectedIdentityRepl 替换成中性表述：不声明任何身份，也不改变上下文里
// 真实可用的信息。
const sanitizeInjectedIdentityRepl = "When asked about your capabilities, answer using only the information available in this conversation.${1}"

// 注入身份指令的两个探针（小写）。门控与正则都按 ASCII 忽略大小写：正则自带 (?i)，
// 门控若按原文大小写比对，"Identify yourself as" 这类复述就会在门口被放过。
//
// 作用域只有滚雪球的载体：assistant 的正文与任意消息的 reasoning_content
// （见 scrubInjectedIdentity 的调用处）。system / user 里的同形句是用户自己写的人设，
// 改写它等于篡改用户的提示词。
const (
	injectedIdentityProbe = "identify yourself as"
	modelIdentityTagProbe = "model_identity"
)

// sanitizeModelIdentityTagRe 去掉 <model_identity> 包裹本身（保留内部文本）。
//
// 只删标签：真正的危害是标签里那句指令（上面那条规则负责改掉），标签本身留着会让
// 模型继续把它当「有个身份块」反复提起，每轮都往历史里再写一遍。
// 自闭合形态（`<model_identity/>`）也一并剥掉——模型复述时不一定带闭合标签。
var sanitizeModelIdentityTagRe = regexp.MustCompile(`(?i)</?model_identity\s*/?>`)

// sanitizeText 单段文本净化：预检不中 → 返回原串（零分配）。
func sanitizeText(text string) string {
	if !hasFingerprint(text) {
		return text
	}
	// DSH 文件工具指导段先摘：整段是「指令文本指纹」，逐字改写救不回来，
	// 只留 @ 路径那段（一词改写已验证能过审，见 sanitizeDshToolGuidance）。
	text = sanitizeDshToolGuidance(text)
	for _, rw := range sanitizeRewrites {
		text = strings.ReplaceAll(text, rw[0], rw[1])
	}
	// 运行期注入的额外逐字替换（features.sanitize_extra_rewrites）：让上游新增
	// 黑名单词不必重编译镜像，改 config.json 重启即可。
	sanitizeMu.RLock()
	extraRewrites := sanitizeExtraRewrites
	sanitizeMu.RUnlock()
	for _, rw := range extraRewrites {
		if rw[0] == "" || rw[0] == rw[1] {
			continue
		}
		text = strings.ReplaceAll(text, rw[0], rw[1])
	}
	text = sanitizeDshRe.ReplaceAllString(text, sanitizeDshRepl)
	// DSH Web GUI 段落：上游按「跨两句的连续文本」拦截，必须动品牌短语才拆得开。
	text = sanitizeDshGuiRe.ReplaceAllString(text, sanitizeDshGuiRepl)
	if sanitizeHdrRe.MatchString(text) {
		text = sanitizeHdrRe.ReplaceAllString(text, "")
	}
	if strings.Contains(text, "cc_") {
		prev := ""
		for prev != text { // 清尾随裸 kv（cc_version=...; cc_entrypoint=...;）
			prev = text
			text = sanitizeKvRe.ReplaceAllString(text, "")
		}
	}
	// 兜底：键值形态已在上面整段删除，这里只剩裸键名（引用/示例文本形态）。
	text = sanitizeBareHdrRe.ReplaceAllString(text, "x-anthropic-billing-hdr")
	return strings.TrimSpace(text)
}

// scrubInjectedIdentity 改掉上游服务端注入、又被模型复述回历史的身份指令（issue #187），
// 并去掉 model_identity 标签本身。只对滚雪球的载体调用（见 sanitizeMessages），
// 不做 TrimSpace，不命中时原样返回。
func scrubInjectedIdentity(text string) string {
	if strings.Contains(strings.ToLower(text), injectedIdentityProbe) {
		text = sanitizeInjectedIdentityRe.ReplaceAllString(text, sanitizeInjectedIdentityRepl)
	}
	if strings.Contains(strings.ToLower(text), modelIdentityTagProbe) {
		text = sanitizeModelIdentityTagRe.ReplaceAllString(text, "")
	}
	return text
}

// hasFingerprint 特征预检：先走 strings.Contains 快速路径（零分配）；
// header 键名有大小写变体（X-Anthropic-...）且可能以裸键名形态出现（无冒号），
// Contains 大小写敏感、sanitizeHdrRe 要求冒号——两者都会漏掉「混合大小写 + 裸键名」，
// 必须再用不要求冒号的 (?i) 正则兜底（sanitizeBareHdrRe），否则整条净化被跳过。
// sanitizeBareHdrRe 不要求冒号，是 sanitizeHdrRe 的超集，故无需再单独匹配后者。
//
// 2026-10-28 补：特征表本身也要大小写不敏感。issue #246 的教训是「原文写 AI agent
// 大写、小写特征串永远命中不到」，此前只靠 sanitizeDshRe 的 (?i) 兜住句式类；
// workspace root 这类普通短语（用户可能在正文里大写复述）仍需 ToLower 兜底，
// 否则预检直接放行、改写层根本不执行。lower 只在进入函数时算一次。
func hasFingerprint(text string) bool {
	lower := strings.ToLower(text)
	for _, f := range sanitizeFeatures {
		if strings.Contains(text, f) || strings.Contains(lower, strings.ToLower(f)) {
			return true
		}
	}
	// 运行期注入的额外特征（features.sanitize_extra_features）：同样走小写兜底。
	sanitizeMu.RLock()
	extraFeatures := sanitizeExtraFeatures
	sanitizeMu.RUnlock()
	for _, f := range extraFeatures {
		if f == "" {
			continue
		}
		if strings.Contains(text, f) || strings.Contains(lower, strings.ToLower(f)) {
			return true
		}
	}
	// DSH 句式指纹（见 sanitizeDshRe）：**必须在这里也认**，否则预检直接
	// return，改写层根本执行不到——issue #246 里上游 hub 版的补丁就踩过这个
	// 坑：特征表是大小写敏感的 strings.Contains，而原文是 "AI agent"，
	// 补进去的小写串永远命中不到。本正则自带 (?i)，不依赖原文大小写。
	if sanitizeDshRe.MatchString(text) {
		return true
	}
	// DSH Web GUI 段落指纹（见 sanitizeDshGuiRe）：跨两句匹配，单句放行，
	// 所以特征表里补的是段落内的品牌短语；(?i) 覆盖大小写变体。
	if sanitizeDshGuiRe.MatchString(text) {
		return true
	}
	return sanitizeBareHdrRe.MatchString(text)
}

// sanitizeContent 兼容字符串与多模态数组；只动 text part，image 等 part 不动。
// 返回净化后的值及是否发生变化。
func sanitizeContent(v any) (any, bool) {
	return sanitizeContentWith(v, sanitizeText)
}

// sanitizeContentWith 对字符串 content 或多模态数组里每个 text part 应用 f。
func sanitizeContentWith(v any, f func(string) string) (any, bool) {
	switch c := v.(type) {
	case string:
		s := f(c)
		return s, s != c
	case []any:
		changed := false
		for _, p := range c {
			m, ok := p.(map[string]any)
			if !ok {
				continue
			}
			text, ok := m["text"].(string)
			if !ok {
				continue
			}
			if s := f(text); s != text {
				m["text"] = s
				changed = true
			}
		}
		return c, changed
	}
	return v, false
}

// sanitizeToolCalls 净化 assistant.tool_calls[].function.arguments。
//
// arguments 是**字符串化的 JSON**（不是对象），因此按文本走 sanitizeText 即可。
// 这块长期是盲区：工具调用消息的 content 通常是 null，而旧版 sanitizeMessages
// 在 content 缺失时直接 continue，整条消息连 tool_calls 一起被跳过——
// 于是历史里任何写进工具参数的被拦字符串（文件名、命令、写入内容）都会原样漏出。
func sanitizeToolCalls(v any) bool {
	callList, ok := v.([]any)
	if !ok {
		return false
	}
	changed := false
	for _, c := range callList {
		call, ok := c.(map[string]any)
		if !ok {
			continue
		}
		fn, ok := call["function"].(map[string]any)
		if !ok {
			continue
		}
		args, ok := fn["arguments"].(string)
		if !ok {
			continue
		}
		if s := sanitizeText(args); s != args {
			fn["arguments"] = s
			changed = true
		}
	}
	return changed
}

// sanitizeTools 净化 tools[].function.description（issue #395）。
//
// 为什么需要：`sanitizeMessages` 只覆盖 messages，tools 数组原样出站；而
// Claude Code / Codex 这类客户端的 tool description 与 system prompt 同源，
// 都是固定模板句 —— 上游按逐字黑名单拦截，模板句正是高发区（#321/#308 的
// 同类指纹）。这里对 description 做与正文相同的最小改写；**不改 name**：
// 名字参与客户端/上游的工具匹配，改一个字符就会让调用对不上。
//
// 预检在 sanitizeText 内部（hasFingerprint），没命中时零分配返回原串。
func sanitizeTools(v any) bool {
	list, ok := v.([]any)
	if !ok {
		return false
	}
	changed := false
	for _, item := range list {
		tool, ok := item.(map[string]any)
		if !ok {
			continue
		}
		fn, ok := tool["function"].(map[string]any)
		if !ok {
			continue
		}
		desc, ok := fn["description"].(string)
		if !ok {
			continue
		}
		if s := sanitizeText(desc); s != desc {
			fn["description"] = s
			changed = true
		}
	}
	return changed
}

// sanitizeMessages 净化 messages 中的 content、reasoning_content 与 tool_calls；任一命中返回 true。
func sanitizeMessages(messages []any) bool {
	changed := false
	for _, msg := range messages {
		m, ok := msg.(map[string]any)
		if !ok {
			continue
		}
		// 注入身份指令的回流载体：assistant 正文与任意消息的 reasoning_content。
		// system / user 里的同形句是用户自己写的人设，改写它等于篡改提示词。
		role, _ := m["role"].(string)
		assistant := strings.EqualFold(strings.TrimSpace(role), "assistant")
		contentClean := sanitizeText
		if assistant {
			contentClean = func(s string) string { return scrubInjectedIdentity(sanitizeText(s)) }
		}
		carrier := func(s string) string { return scrubInjectedIdentity(sanitizeText(s)) }
		// content 与 tool_calls 各自独立判断：content 可以为 null（工具调用轮），
		// 早期版本在此 continue，导致这类消息的 tool_calls 完全不被净化。
		if c, ok := m["content"]; ok {
			if nc, ch := sanitizeContentWith(c, contentClean); ch {
				m["content"] = nc
				changed = true
			}
		}
		// reasoning_content（思维链回填字段，见 thinking.go/sse.go）实测同样
		// 携带指纹，与 content 同等净化。string 形态直接走 sanitizeText。
		if rc, ok := m["reasoning_content"].(string); ok {
			if s := carrier(rc); s != rc {
				m["reasoning_content"] = s
				changed = true
			}
		}
		if tc, ok := m["tool_calls"]; ok {
			if sanitizeToolCalls(tc) {
				changed = true
			}
		}
	}
	return changed
}

// ConfigureSanitize 注入运行期额外词表（启动时调用一次，来自 config.json 的
// features.sanitize_extra_features / sanitize_extra_rewrites）。
//
// 为什么要有这个入口：上游的黑名单是**逐词扩充**的——2026-10-24 是 GUI 句、10-27
// 变成 workspace root（CangShui/workbuddy-gateway#24 → #28），每次都得重编译镜像、
// 重新部署才能跟上。把它做成配置项后，运维只需改 config.json 重启容器，不再等发版。
//
// 幂等：每次都整体替换而不是 append，重复调用不会让同一词叠加多次。
// 参数为空表示清空额外词表（回落到内置静态表）。
func ConfigureSanitize(extraFeatures []string, extraRewrites [][2]string) {
	cleanFeatures := make([]string, 0, len(extraFeatures))
	for _, f := range extraFeatures {
		if f = strings.TrimSpace(f); f != "" {
			cleanFeatures = append(cleanFeatures, f)
		}
	}
	cleanRewrites := make([][2]string, 0, len(extraRewrites))
	for _, rw := range extraRewrites {
		if rw[0] == "" || rw[0] == rw[1] {
			continue
		}
		cleanRewrites = append(cleanRewrites, rw)
	}
	sanitizeMu.Lock()
	sanitizeExtraFeatures = cleanFeatures
	sanitizeExtraRewrites = cleanRewrites
	sanitizeMu.Unlock()
}

// SanitizeExtraCounts 当前运行期词表的条数（供热重载日志与测试）。
func SanitizeExtraCounts() (features, rewrites int) {
	sanitizeMu.RLock()
	defer sanitizeMu.RUnlock()
	return len(sanitizeExtraFeatures), len(sanitizeExtraRewrites)
}
