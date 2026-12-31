//go:build !windows

package pool

import "os"

// publishNewStateFile 以「不覆盖已有目标」的方式发布首次状态快照。
// 另一个写入者已经发布过时返回 os.IsExist 错误，调用方保留对方的快照。
func publishNewStateFile(tmp, path string) error {
	return os.Link(tmp, path)
}
