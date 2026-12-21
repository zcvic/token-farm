package upstream

import (
	"errors"
	"io"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

// delayedReader 第一次 Read 前先睡 delay（上游 200 已回、首帧迟到）。
type delayedReader struct {
	r     io.Reader
	delay time.Duration
	slept bool
}

func (d *delayedReader) Read(p []byte) (int, error) {
	if !d.slept {
		d.slept = true
		time.Sleep(d.delay)
	}
	return d.r.Read(p)
}

const hbStream = `data: {"id":"c","choices":[{"index":0,"delta":{"content":"hi"}}]}` + "\n\n" +
	`data: {"id":"c","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}` + "\n\n" +
	"data: [DONE]\n\n"

// TestHeadKeepaliveTicksUntilFirstFrame 首帧迟到：等待期间按间隔补注释帧，首帧之后一条都不再补。
func TestHeadKeepaliveTicksUntilFirstFrame(t *testing.T) {
	rec := httptest.NewRecorder()
	r := &delayedReader{r: strings.NewReader(hbStream), delay: 60 * time.Millisecond}
	if err := StreamHint(rec, r, nil, WithHeadKeepalive(10*time.Millisecond)); err != nil {
		t.Fatalf("StreamHint: %v", err)
	}
	body := rec.Body.String()
	first := strings.Index(body, "data: ")
	if first < 0 || strings.Count(body[:first], ": keepalive\n\n") < 2 {
		t.Fatalf("首帧迟到期间心跳不足:\n%s", body)
	}
	if strings.Contains(body[first:], ": keepalive") {
		t.Fatalf("首帧之后还在心跳:\n%s", body)
	}
	if ct := rec.Result().Header.Get("Content-Type"); ct != "text/event-stream" {
		t.Fatalf("心跳提交的 Content-Type=%q", ct)
	}
}

// TestHeadKeepaliveQuietWhenFast 首帧及时到达：一条注释都不写（正常流零改动）。
func TestHeadKeepaliveQuietWhenFast(t *testing.T) {
	rec := httptest.NewRecorder()
	if err := StreamHint(rec, strings.NewReader(hbStream), nil, WithHeadKeepalive(time.Second)); err != nil {
		t.Fatalf("StreamHint: %v", err)
	}
	if strings.Contains(rec.Body.String(), ": keepalive") {
		t.Fatalf("首帧及时到达却写了心跳:\n%s", rec.Body)
	}
}

// TestHeadKeepaliveStillVetoesErrorFirstFrame 心跳不关闭首帧否决窗口：首帧是 error 帧时仍返回
// HeadVetoError（handler 照常换号），error 帧本身不写给客户端。
func TestHeadKeepaliveStillVetoesErrorFirstFrame(t *testing.T) {
	rec := httptest.NewRecorder()
	r := &delayedReader{r: strings.NewReader(`data: {"error":{"message":"busy","code":"x"}}` + "\n\n"), delay: 40 * time.Millisecond}
	err := StreamHint(rec, r, nil, WithHeadKeepalive(10*time.Millisecond))
	var hv *HeadVetoError
	if !errors.As(err, &hv) {
		t.Fatalf("err=%v want HeadVetoError", err)
	}
	if strings.Contains(rec.Body.String(), `"error"`) {
		t.Fatalf("被否决的 error 帧写给了客户端:\n%s", rec.Body)
	}
}

// TestHeadKeepaliveNeverSplitsFrames 注释帧只在帧边界（每次写都是一整帧），不会切碎真帧。
func TestHeadKeepaliveNeverSplitsFrames(t *testing.T) {
	rec := httptest.NewRecorder()
	// 用每次 Read 只吐 1 字节的慢 reader 放大并发窗口，同时设极短间隔。
	slow := &chunkedReader{r: strings.NewReader(hbStream), delay: time.Millisecond}
	if err := StreamHint(rec, slow, nil, WithHeadKeepalive(time.Millisecond)); err != nil {
		t.Fatalf("StreamHint: %v", err)
	}
	out := rec.Body.String()
	for _, seg := range strings.Split(out, "\n\n") {
		if seg == "" || seg == ": keepalive" {
			continue
		}
		if !strings.HasPrefix(seg, "data: ") {
			t.Fatalf("注释帧切碎了事件帧: %q", seg)
		}
	}
	if got := strings.Count(out, "data: "); got < 2 {
		t.Fatalf("真实帧数量不足: %d\n%s", got, out)
	}
}

// chunkedReader 每次 Read 前睡 delay，模拟上游缓慢分片到达。
type chunkedReader struct {
	r     io.Reader
	delay time.Duration
}

func (c *chunkedReader) Read(p []byte) (int, error) {
	time.Sleep(c.delay)
	if len(p) > 1 {
		p = p[:1]
	}
	return c.r.Read(p)
}
