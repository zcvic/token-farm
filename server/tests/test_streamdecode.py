"""SSE 逐行解码与 scan_sse 的多行事件拼接。

上游错误有时跨块到达（`data: {"error":` + `data: {"code":6004,...` + `data: }}`）。
只按行解析会把半个错误当语法错误跳过，半条流被当成成功；本文件锁住：
  · 单行事件立即交付，多行只在同一事件内拼接；
  · 结束帧 `[DONE]` 与超长事件有明确状态；
  · scan_sse 不传 events 时仍保持旧调用方式（未闭合部分留给下一次）。
"""
from __future__ import annotations

import unittest

from server.services import streamdecode, wbforward


class SSEEventsTest(unittest.TestCase):
    def test_single_line_is_immediate(self) -> None:
        events = streamdecode.SSEEvents()
        obj, raw = events.line('data: {"choices":[]}')
        self.assertEqual(obj, {'choices': []})
        self.assertEqual(raw, '{"choices":[]}')

    def test_multiline_event_is_assembled(self) -> None:
        events = streamdecode.SSEEvents()
        self.assertIsNone(events.line('data: {"error":'))
        self.assertIsNone(events.line('data: {"code":6004,"message":"rate limit"'))
        obj, raw = events.line('data: }}')
        self.assertEqual(obj, {'error': {'code': 6004, 'message': 'rate limit'}})
        self.assertIn('\n', raw)
        self.assertEqual(events.parts, [])

    def test_multiline_keeps_following_single_line_usable(self) -> None:
        events = streamdecode.SSEEvents()
        self.assertIsNone(events.line('data: {"a":'))
        self.assertEqual(events.line('data: 1}'), ({'a': 1}, '{"a":\n1}'))
        self.assertEqual(events.line('data: {"b":2}'), ({'b': 2}, '{"b":2}'))

    def test_done_and_overflow_are_terminal(self) -> None:
        events = streamdecode.SSEEvents(limit=10)
        self.assertIsNone(events.line('data: [DONE]'))
        self.assertTrue(events.done)
        self.assertIsNone(events.line('data: {"a":1}'))
        overflow = streamdecode.SSEEvents(limit=4)
        self.assertIsNone(overflow.line('data: {"long":1}'))
        self.assertTrue(overflow.overflow)
        self.assertIsNone(overflow.line('data: {"a":1}'))

    def test_non_json_and_comments_are_ignored(self) -> None:
        events = streamdecode.SSEEvents()
        self.assertIsNone(events.line(': keepalive'))
        self.assertIsNone(events.line('data: not-json'))
        self.assertIsNone(events.line(''))


class ScanSSETest(unittest.TestCase):
    def test_multiline_content_across_chunks(self) -> None:
        usage: dict = {}
        events = streamdecode.SSEEvents()
        pending, saw = wbforward.scan_sse(
            'data: {"choices":[{"delta":', usage, [], events)
        self.assertFalse(saw)
        pending, saw = wbforward.scan_sse(
            pending + '\ndata: {"content":"OK"}}]}\n', usage, [], events)
        self.assertTrue(saw)
        self.assertEqual(pending, '')

    def test_without_events_partial_lines_are_kept(self) -> None:
        usage: dict = {}
        pending, saw = wbforward.scan_sse('data: {"choices":[{"delta":\n', usage)
        self.assertFalse(saw)
        self.assertIn('data: ', pending)
        pending, saw = wbforward.scan_sse(
            pending + 'data: {"content":"OK"}}]}\n', usage)
        self.assertTrue(saw)

    def test_overflow_is_reported_once(self) -> None:
        usage: dict = {}
        errors: list[dict] = []
        events = streamdecode.SSEEvents(limit=4)
        wbforward.scan_sse('data: {"long":1}\n', usage, errors, events)
        wbforward.scan_sse('data: {"long":2}\n', usage, errors, events)
        self.assertEqual(errors, [{'code': 'upstream_error',
                                   'message': '上游响应异常：数据流事件超限'}])