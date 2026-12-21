# DuMate 模型实测（2026-12-21，客户端 1.0.103.676）

对本机安装版 DuMate（1.0.103.676）同步到 `opencode.json` 的 **42 条模型**逐条发起真实对话请求，
记录实际路由模型、积分消耗、耗时与速率。测试结束后已关闭本次启动的 DuMate 进程。

## 测试口径

- 入口：本机 `qianfanproxy` 的 OpenAI 兼容接口 `POST /api/qianfanproxy/v1/chat/completions`
  （经 `dumate-main-server` 转发到 `https://dumate-svc.baidu.com/gateway/apis/v1`）。
- 固定提示词：`Write the numbers 1 through 100 separated by commas. Output only the numbers.`
- 参数：`max_tokens=512`、`temperature=0`、`stream=true`、`stream_options.include_usage=true`。
- **实际模型**：取自响应头 `x-dumate-gw-realmodel`（显示名 `x-dumate-gw-realmodel-displayname`）。
- **耗时 / 首包**：客户端发起请求到流结束 / 收到第一个 SSE chunk 的毫秒数。
- **速率**：`completion_tokens / (总耗时 - 首包耗时)`，单位 tok/s（含思考 token）。
- **token**：`prompt_tokens / completion_tokens`，括号内为 `reasoning_tokens`。
- **本次积分**：调用前后 `quota_overview.usedPoints` 差值，精度 0.01 积分。
- **实测倍率**：按单位 token 实际积分（`积分 / 总 token`）相对 `glm-5`（DeepSeek）折算，
  **不是**官方 `ratio` 字段——本机客户端接口未返回各模型 `ratio`。0.02 积分档受 0.01 取整影响误差较大。
- 本轮 42 条请求合计消耗 **44.54 积分**（`usedPoints` 13214.40 → 13258.94）。
- 仅每模型单次请求，未做并发 / 多轮压测；视觉、OCR、生图、嵌入、重排未按各自专用协议完整测试。

## 主要发现

- **DeepSeek-V4.1 Flash 仍在提供，但隐藏在其他模型名之后**：
  `glm-5`、`dm-auto-model/text.L0`、`dm-auto-model/mm.L0` / `mm.L1` / `mm.L2`、`model-text`、
  `qianfan-ocr`、`qwen2.5-vl-32b-instruct` 实际调用均为
  `deepseek-v4.1-flash-low-latency-1017`（`DeepSeek-V4.1 Flash`），约 1× 价格档。
  在客户端 `opencode.json` 里 `glm-5` 是指向 `id: model-text` 的显示别名；token-farm
  目录会丢掉别名条目，对外只暴露 **`dumate/model-text`**（推荐配置名），`dumate/glm-5`
  不在模型列表里。
- **名不符实的映射**：
  - `qwen3.5-397b-a17b` 实际调用 `qwen3.8-flash`，不是 397B；
  - `qwen3.5-35b-a3b` 实际调用内部 `n2p5sdmw_qwen35-35b-a3b`；
  - `dm-auto-model/text.L1` 路由到 `kimi-k3.1-pro`（约 8.7×），`text.L2` 路由到 `qwen4-max`（约 5.2×），
    高档位 auto 并不便宜。
- **最贵**：`kimi-k31` / `dm-auto-model/text.L1`（约 8.7×，且较慢）；
  `qwen4-max` / `dm-auto-model/text.L2`（约 5.2×）。
- **最便宜**：`qwen3.5-27b` / `qwen3.5-35b-a3b`（0.02 积分，约 0.02×，较慢）；
  `ernie-v55-flash-preview`（0.02 积分，约 0.03×，首包 313ms、266 tok/s）。
- **内部模型大多不扣积分**（0 积分），但 `model-text` 等 DeepSeek 别名仍按约 1× 扣费。
  `model-routing3` 返回 400（`client protocol "openai" cannot hit "TypeSafe"`）；
  `model-compression` 返回 200 但无 SSE chunk、无 token、83ms 结束。
- **非对话模型**：`dumate-image0.1` 要求 `prompt` 字段（生图接口）；`qwen3-embedding-4b` /
  `qwen3-reranker-4b` 是嵌入 / 重排接口，用 chat 请求格式均返回 400。

## 用户可选对话模型（19 条）

`catalog.json` 快照中的 18 条 + 被目录过滤的别名 `glm-5` / OCR 条目 `qianfan-ocr`（不含内部 `model-*`）。
其中 `model-text` 是官方客户端默认对话模型，实测归在内部模型表。

| 模型 | 实际调用模型 | 耗时(ms) | 首包(ms) | 速率(tok/s) | token(入/出) | 本次积分 | 实测倍率 |
|---|---|---:|---:|---:|---:|---:|---:|
| `dm-auto-model/mm.L0` | `deepseek-v4.1-flash-low-latency-1017` | 1380 | 620 | 422.4 | 47/321 | 0.99 | 0.99× |
| `dm-auto-model/mm.L1` | `deepseek-v4.1-flash-low-latency-1017` | 1210 | 436 | 412.1 | 47/319 | 1.00 | 1.01× |
| `dm-auto-model/mm.L2` | `deepseek-v4.1-flash-low-latency-1017` | 1225 | 326 | 381.5 | 47/343 | 1.06 | 1.00× |
| `dm-auto-model/text.L0` | `deepseek-v4.1-flash-low-latency-1017` | 1161 | 432 | 436.2 | 47/318 | 0.99 | 1.00× |
| `dm-auto-model/text.L1` | `kimi-k3.1-pro` | 4139 | 1904 | 105.6 | 103/236 | 8.00 | 8.69× |
| `dm-auto-model/text.L2` | `qwen4-max` | 4125 | 1180 | 139.9 | 41/412 | 6.38 | 5.19× |
| `doubao-seed-2-0-pro` | `doubao-seed-2-0-pro-260215` | 10683 | 1495 | 71.6 | 69/658 | 0.14 | 0.07× |
| `doubao-seed-2-1-lite` | `doubao-seed-2-1-lite-260915` | 5905 | 759 | 137.2 | 66/706 | 0.12 | 0.06× |
| `ernie-v55-flash-preview` | `ernie-5.5-flash-preview` | 1225 | 313 | 266.4 | 42/243 | 0.02 | 0.03× |
| `glm-5` | `deepseek-v4.1-flash-low-latency-1017` | 1096 | 340 | 429.9 | 47/325 | 1.01 | 1.00× |
| `kimi-k31` | `kimi-k3.1-pro` | 5070 | 1927 | 76.0 | 103/239 | 8.10 | 8.72× |
| `qianfan-ocr` | `deepseek-v4.1-flash-low-latency-1017` | 1823 | 917 | 321.2 | 47/291 | 0.91 | 0.99× |
| `qwen2.5-vl-32b-instruct` | `deepseek-v4.1-flash-low-latency-1017` | 1058 | 299 | 318.8 | 47/242 | 0.76 | 0.97× |
| `qwen3.5-27b` | `qwen3.5-27b` | 5458 | 576 | 80.1 | 31/391 | 0.02 | 0.02× |
| `qwen3.5-35b-a3b` | `n2p5sdmw_qwen35-35b-a3b` | 2734 | 264 | 158.3 | 31/391 | 0.02 | 0.02× |
| `qwen3.5-397b-a17b` | `qwen3.8-flash` | 3091 | 646 | 142.3 | 80/348 | 0.04 | 0.03× |
| `qwen3.8-max` | `qwen3.8-max` | 8069 | 2371 | 60.5 | 80/345 | 0.70 | 0.61× |
| `qwen38-flash` | `qwen3.8-flash` | 4028 | 450 | 123.5 | 80/442 | 0.05 | 0.04× |
| `qwen4-max` | `qwen4-max` | 4104 | 1361 | 150.2 | 41/412 | 6.39 | 5.20× |

## 内部模型（20 条）

| 内部模型 | 实际调用模型 | 耗时(ms) | 首包(ms) | 速率(tok/s) | token(入/出) | 积分 |
|---|---|---:|---:|---:|---:|---:|
| `model-agent-perm` | `x95u7erf_qwen4b_base` (Qwen-3.5) | 2323 | 257 | 141.3 | 31/292 | 0 |
| `model-aiassist` | `deepseek-v4.1-flash-low-latency-1017` | 1844 | 570 | 260.6 | 47/332 | 1.03 |
| `model-artifact-validate` | `deepseek-v4.1-flash-low-latency-1017` | 1213 | 397 | 393.4 | 47/321 | 1.00 |
| `model-coding-routing` | `djteamoq_qwen35_4b_sft_coding` | 3966 | 198 | 135.9 | 31/512 | 0 |
| `model-coding-routing2` | `grxewaje_qwen35_4b_sft_coding2` | 192 | 178 | 214.3 | 31/3 | 0 |
| `model-compression` | `u2v3lfny_qwen35_2b_compression` | 83 | - | - | 0/0 | 0 |
| `model-followup` | `n2p5sdmw_qwen35-35b-a3b` | 4296 | 234 | 96.3 | 31/391 | 0 |
| `model-gui-use` | `deepseek-v4.1-flash-low-latency-1017` | 1237 | 386 | 433.6 | 47/369 | 1.14 |
| `model-meeting-notes` | `deepseek-v4.1-flash-low-latency-1017` | 1524 | 473 | 356.8 | 47/375 | 1.16 |
| `model-mm` | `deepseek-v4.1-flash-low-latency-1017` | 1776 | 712 | 413.5 | 47/440 | 1.35 |
| `model-mm-fallback` | `qwen3.8-flash` | 3750 | 639 | 127.9 | 80/398 | 0.05 |
| `model-ppt-validate` | `qwen3.5-27b` | 3887 | 625 | 119.9 | 31/391 | 0.02 |
| `model-reason-summary` | `n2p5sdmw_qwen35-35b-a3b` | 2654 | 270 | 164.0 | 31/391 | 0 |
| `model-routing` | `r21zknu0_qwen4b_sft` | 2471 | 232 | 130.4 | 31/292 | 0 |
| `model-routing2` | `x95u7erf_qwen4b_base` | 2368 | 243 | 137.4 | 31/292 | 0 |
| `model-routing3` | 调用失败：400 TypeSafe 协议不兼容 | 314 | - | - | - | 0 |
| `model-text` | `deepseek-v4.1-flash-low-latency-1017` | 1218 | 379 | 410.0 | 47/344 | 1.07 |
| `model-tm-deepseek` | `deepseek-v4.1-flash-low-latency-1017` | 1387 | 454 | 373.0 | 47/348 | 0 |
| `model-tm-qwen-small` | `n2p5sdmw_qwen35-35b-a3b` | 3370 | 196 | 123.2 | 31/391 | 0 |
| `model-wiki` | `deepseek-v4.1-flash-low-latency-1017` | 1409 | 428 | 335.4 | 47/329 | 1.02 |

## 非对话模型（3 条）

- `dumate-image0.1`：返回 400，要求 `prompt` 字段，属于图像生成接口，不是 chat 模型。
- `qwen3-embedding-4b`：返回 400，属于 embedding 接口，chat 请求格式不对。
- `qwen3-reranker-4b`：返回 400，属于 rerank 接口，chat 请求格式不对。

## 使用建议

- **日常主力**：`dumate/model-text`（实际 DeepSeek-V4.1 Flash，与 `glm-5` 同后端）——约 1× 档、
  首包约 380–340ms、约 410–430 tok/s，最快且稳定；token-farm 配置应写
  `dumate/model-text` 而不是 `dumate/glm-5`。
- **高频 / 轻任务**：`ernie-v55-flash-preview`——约 0.03×、首包 313ms、266 tok/s，成本极低。
- **需要推理 / 复杂任务**：`qwen38-flash`——约 0.04×，实际 Qwen-3.8 Flash，带思考但便宜；
  `qwen3.5-397b-a17b` 实际同为 `qwen3.8-flash`，可直接用命名更明确的 `qwen38-flash`。
- **高质量兜底**：`qwen3.8-max`——约 0.61×，质量档更高但耗时约 8s、60 tok/s。
- **谨慎使用**：`kimi-k31` / `dm-auto-model/text.L1`（约 8.7×）、`qwen4-max` / `dm-auto-model/text.L2`
  （约 5.2×）不建议作为默认；`dm-auto-model` 的 L1 / L2 档会自动落到这两个高价模型上。
