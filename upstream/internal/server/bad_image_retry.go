// bad_image_retry.go 坏图块剥离重试预算（见 upstream/bad_image.go 与 chatCompletions）。
package server

import "time"

var (
	// badImageRetryMax 单次请求最多剥 4 张坏图。
	badImageRetryMax = 4
	// badImageRetryWait 每次剥离后同号重发前的短暂等待。
	badImageRetryWait = 200 * time.Millisecond
)
