"""Runable 平台：账号存储、压平 / 截断、SSE 翻译、错误映射与适配器策略。

全部离线：上游请求都替换成假客户端，**不发出任何真实网络请求**。

钉住的关键事实（协议来自 `ddfc1991/magpie-runable-auth`，MIT）：

  · 请求体是**一条压平后的文本**，不是 `messages` 数组；
  · 响应是自定义 SSE（`text-delta` / `reasoning-delta` / `finish` / `error`），
    适配器翻译成 OpenAI chunk；
  · 只有三个免费模型，付费模型在选号 / 出网之前就以 400 拒绝；
  · 401 → 6h、402 → 1h、403 → 10min、429 → 60s；5xx / 链路错误只换号不冻号；
  · 上游没有 usage：按「字符 ÷ 1.7」估算。
"""
from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx

from server import config, db
from server.platforms import registry
from server.platforms.base import PlatformError
from server.platforms.runable import adapter as runable_singleton
from server.platforms.runable import catalog, chat as chatmod, client, constants as C
from server.platforms.runable import store
from server.platforms.runable.adapter import RunableAdapter

_TOKEN = 'rn-session-token-abcdefghijklmnop'


class FakeResponse:
    """最小可用的上游响应：逐行 SSE + `aclose`。"""

    def __init__(self, lines: list[str]) -> None:
        self.lines = lines
        self.closed = False

    async def aiter_lines(self):
        for line in self.lines:
            yield line

    async def aclose(self) -> None:
        self.closed = True


def _events(*items: dict) -> list[str]:
    lines: list[str] = []
    for item in items:
        lines.append('data: ' + json.dumps(item, ensure_ascii=False))
        lines.append('')
    lines.append('data: [DONE]')
    return lines


class RunableStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)

    def test_derive_uid_is_stable(self) -> None:
        first = store.derive_uid(_TOKEN)
        self.assertTrue(first.startswith('rn_'))
        self.assertEqual(first, store.derive_uid(f'  Bearer {_TOKEN}  '))
        self.assertNotEqual(first, store.derive_uid('other-token'))

    def test_derive_uid_requires_token(self) -> None:
        with self.assertRaises(ValueError):
            store.derive_uid('   ')

    def test_split_tokens_accepts_header_and_lists(self) -> None:
        self.assertEqual(store.split_tokens(f'Bearer {_TOKEN}'), [_TOKEN])
        self.assertEqual(
            store.split_tokens(f'authorization: Bearer {_TOKEN}'), [_TOKEN])
        self.assertEqual(store.split_tokens('a,b;c\nd'), ['a', 'b', 'c', 'd'])
        self.assertEqual(store.split_tokens(f'{_TOKEN},{_TOKEN}'), [_TOKEN])

    def test_split_tokens_extracts_session_from_whole_cookie(self) -> None:
        """DevTools 里「复制 Cookie」拿到的是整段：必须取出会话值，而不是存整行。"""
        for raw in (
            f'__Secure-better-auth.session_token={_TOKEN}; theme=dark',
            f'Cookie: other=1; __Secure-better-auth.session_token={_TOKEN}',
            f'better-auth.session_token={_TOKEN}',
            f'"__Secure-better-auth.session_token={_TOKEN}"',
            f'__Secure-better-auth.session_token="{_TOKEN}"',
        ):
            with self.subTest(raw=raw):
                self.assertEqual(store.split_tokens(raw), [_TOKEN])

    def test_split_tokens_does_not_mistake_equals_for_cookie(self) -> None:
        """不是 Cookie 键名的 `=` 不能被吞掉（base64 padding 之类）。"""
        self.assertEqual(store.split_tokens('abc='), ['abc='])
        self.assertEqual(store.split_tokens('a,b;c'), ['a', 'b', 'c'])

    def test_public_account_hides_token(self) -> None:
        saved = store.save_account({'uid': 'rn_1', 'token': _TOKEN})
        public = store.public_account(saved)
        dumped = json.dumps(public, ensure_ascii=False)
        self.assertNotIn(_TOKEN, dumped)
        self.assertTrue(public['has_token'])
        self.assertFalse(public['has_refresh_token'])
        self.assertEqual(public['realm'], 'cn')
        self.assertTrue(public['token_preview'].endswith(_TOKEN[-4:]))

    def test_safe_id_rejects_traversal(self) -> None:
        for bad in ('../x', 'a/b', 'a\\b', '', 'x' * 200):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    store.safe_id(bad)

    def test_weight_and_cooling_mutations(self) -> None:
        store.save_account({'uid': 'rn_1', 'token': _TOKEN})
        store.set_weight('rn_1', 2.5)
        self.assertEqual(store.read_account('rn_1')['weight'], 2.5)
        store.set_cooling('rn_1', time.time() + 60, 'test')
        self.assertTrue(store.is_cooling(store.read_account('rn_1')))
        store.clear_cooling('rn_1')
        self.assertFalse(store.is_cooling(store.read_account('rn_1')))

    def test_save_merges_existing_fields(self) -> None:
        store.save_account({'uid': 'rn_1', 'token': _TOKEN, 'name': 'a'})
        store.save_account({'uid': 'rn_1', 'token': _TOKEN, 'email': 'b'})
        raw = store.read_account('rn_1')
        self.assertEqual(raw['name'], 'a')
        self.assertEqual(raw['email'], 'b')
        self.assertGreater(raw['createdAt'], 0)


class RunablePromptTest(unittest.TestCase):
    def test_single_user_is_sent_verbatim(self) -> None:
        self.assertEqual(chatmod.flatten_messages(
            [{'role': 'user', 'content': 'hello'}]), 'hello')

    def test_multi_turn_is_flattened(self) -> None:
        text = chatmod.flatten_messages([
            {'role': 'system', 'content': 'be nice'},
            {'role': 'user', 'content': 'hi'},
            {'role': 'assistant', 'content': 'hello'},
            {'role': 'tool', 'tool_call_id': 'call_1', 'content': '{"ok":1}'},
        ])
        self.assertIn('[system]\nbe nice', text)
        self.assertIn('[user]\nhi', text)
        self.assertIn('[assistant]\nhello', text)
        self.assertIn('[tool result for call call_1]', text)

    def test_empty_content_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            chatmod.flatten_messages([{'role': 'user', 'content': '  '}])

    def test_long_prompt_is_truncated_to_limit(self) -> None:
        content = 'a' * 4000 + 'MIDDLE' + 'b' * 40_000
        prompt = chatmod.build_prompt([{'role': 'user', 'content': content}])
        self.assertLessEqual(len(prompt), C.MAX_PROMPT_CHARS)
        self.assertIn('truncated', prompt)
        self.assertIn('a' * 100, prompt)
        self.assertTrue(prompt.endswith('b' * 100))
        self.assertNotIn('MIDDLE', prompt)

    def test_tools_instruction_capped_and_still_within_limit(self) -> None:
        tools = [{'type': 'function', 'function': {
            'name': 'tool_' + str(i),
            'description': 'd' * 200,
            'parameters': {'type': 'object'},
        }} for i in range(60)]
        prompt = chatmod.build_prompt(
            [{'role': 'user', 'content': 'x' * 20_000}], tools)
        self.assertLessEqual(len(prompt), C.MAX_PROMPT_CHARS)
        self.assertIn('tools truncated', prompt)
        # 用户正文仍然要留得下（不能被工具说明挤没）。正文尾部在最后。
        self.assertIn('x' * 50, prompt)

    def test_build_request_shape(self) -> None:
        payload = chatmod.build_request('anthropic/claude-sonnet-5.5', 'hello')
        self.assertEqual(payload['trigger'], 'submit-message')
        self.assertEqual(payload['modelId'], 'anthropic/claude-sonnet-5.5')
        self.assertEqual(payload['message']['role'], 'user')
        self.assertEqual(payload['message']['parts'],
                         [{'type': 'text', 'text': 'hello'}])
        self.assertTrue(payload['id'])
        self.assertTrue(payload['message']['id'])

    def test_parse_tool_calls_from_fence(self) -> None:
        calls = chatmod.parse_tool_calls(
            '```json\n{"tool_calls":[{"id":"call_1","type":"function",'
            '"function":{"name":"search","arguments":"{\\"q\\":\\"x\\"}"}}]}'
            '\n```')
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['function']['name'], 'search')
        self.assertEqual(json.loads(calls[0]['function']['arguments']),
                         {'q': 'x'})

    def test_parse_tool_calls_tolerates_leading_text(self) -> None:
        calls = chatmod.parse_tool_calls(
            'sure, here it is: {"tool_calls":[{"id":"c","type":"function",'
            '"function":{"name":"run","arguments":{"a":1}}}]}')
        self.assertEqual(calls[0]['function']['name'], 'run')
        self.assertEqual(json.loads(calls[0]['function']['arguments']), {'a': 1})

    def test_parse_tool_calls_returns_none_for_plain_text(self) -> None:
        self.assertIsNone(chatmod.parse_tool_calls('just an answer'))
        self.assertIsNone(chatmod.parse_tool_calls('{"foo": 1}'))
        self.assertIsNone(chatmod.parse_tool_calls(''))


class RunableTranslatorTest(unittest.TestCase):
    def _translator(self, **kwargs) -> chatmod.StreamTranslator:
        return chatmod.StreamTranslator('runable/x', prompt_chars=170, **kwargs)

    def test_text_and_reasoning_chunks(self) -> None:
        tr = self._translator()
        chunks = tr.start()
        chunks += tr.feed({'type': 'reasoning-delta', 'delta': 'think'})
        chunks += tr.feed({'type': 'text-delta', 'delta': 'Hi'})
        chunks += tr.finish()
        self.assertEqual(chunks[0]['choices'][0]['delta']['role'], 'assistant')
        self.assertEqual(chunks[1]['choices'][0]['delta']['reasoning_content'],
                         'think')
        self.assertEqual(chunks[2]['choices'][0]['delta']['content'], 'Hi')
        self.assertEqual(chunks[-2]['choices'][0]['finish_reason'], 'stop')
        self.assertEqual(chunks[-1]['choices'], [])
        self.assertEqual(chunks[-1]['usage']['prompt_tokens'], 100)

    def test_tool_text_is_buffered_until_finish(self) -> None:
        tr = self._translator(buffer_tools=True)
        chunks = tr.start()
        chunks += tr.feed({'type': 'text-delta', 'delta': (
            '{"tool_calls":[{"id":"c1","type":"function",'
            '"function":{"name":"search","arguments":"{}"}}]}')})
        self.assertEqual(len(chunks), 1, '带 tools 时正文不能先流出去')
        chunks += tr.finish()
        tool_chunks = [c for c in chunks
                       if c['choices'] and 'tool_calls' in c['choices'][0]['delta']]
        self.assertEqual(len(tool_chunks), 1)
        self.assertEqual(tool_chunks[0]['choices'][0]['delta']['tool_calls'][0]
                         ['function']['name'], 'search')
        self.assertFalse(any(c['choices'] and c['choices'][0]['delta'].get('content')
                             for c in chunks))
        self.assertEqual(chunks[-2]['choices'][0]['finish_reason'], 'tool_calls')

    def test_error_event_raises(self) -> None:
        with self.assertRaises(PlatformError) as ctx:
            self._translator().feed({'type': 'error', 'errorText': 'boom'})
        self.assertEqual(ctx.exception.status, 502)
        self.assertEqual(ctx.exception.code, 'upstream_error')

    def test_empty_stream_raises(self) -> None:
        with self.assertRaises(PlatformError) as ctx:
            self._translator().finish()
        self.assertEqual(ctx.exception.code, 'empty_response')


class RunableClientTest(unittest.TestCase):
    def test_error_status_mapping(self) -> None:
        cases = {
            401: ('login_expired', 401),
            402: ('credits_exhausted', 402),
            403: ('request_denied', 403),
            429: ('rate_limited', 429),
            400: ('bad_request', 400),
            500: ('upstream_error', 502),
        }
        for status, (code, mapped) in cases.items():
            with self.subTest(status=status):
                response = httpx.Response(status,
                                          json={'message': 'm'},
                                          headers={'retry-after': '7'})
                exc = client.response_error(response, '{"message":"m"}',
                                            {'message': 'm'})
                self.assertEqual(exc.status, mapped)
                self.assertEqual(exc.code, code)
                if status == 429:
                    self.assertEqual(exc.retry_after, 7)

    def test_iter_events_reads_multiline_json(self) -> None:
        response = FakeResponse([
            'event: message',
            'data: {"type":"text-delta",',
            'data: "delta":"hi"}',
            '',
            'data: {"type":"finish"}',
            'data: [DONE]',
        ])

        async def collect() -> list[dict]:
            return [event async for event in client.iter_events(response)]

        events = asyncio.run(collect())
        self.assertEqual(events[0], {'type': 'text-delta', 'delta': 'hi'})
        self.assertEqual(events[1], {'type': 'finish'})

    def test_iter_events_stops_at_done(self) -> None:
        response = FakeResponse(['data: [DONE]', 'data: {"type":"text-delta"}'])

        async def collect() -> list[dict]:
            return [event async for event in client.iter_events(response)]

        self.assertEqual(asyncio.run(collect()), [])


class RunableCatalogTest(unittest.TestCase):
    def test_only_three_free_models(self) -> None:
        ids = [m['id'] for m in catalog.default_models()]
        self.assertEqual(ids, [
            'anthropic/claude-sonnet-5.5',
            'anthropic/claude-sonnet-5.0',
            'anthropic/claude-haiku-5.5',
        ])
        self.assertTrue(all(m['type'] == 'chat'
                            for m in catalog.default_models()))

    def test_normalize_dedupes_and_drops_bad_rows(self) -> None:
        rows = catalog.normalize([
            {'id': 'a', 'name': 'A'},
            {'id': 'A'},
            '',
            'not-a-dict',
            {'model': 'b', 'context_length': 10},
        ])
        self.assertEqual([m['id'] for m in rows], ['a', 'b'])
        self.assertEqual(rows[1]['context_length'], 10)


class RunableAdapterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._orig_db = config.DB_PATH
        config.DB_PATH = Path(self.tmp.name) / 'a.db'
        db._conn = None
        db.connect()
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)
        self.adapter = RunableAdapter()

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db

    def _seed(self, **overrides) -> dict:
        uid = str(overrides.pop('uid', 'rn_1'))
        data = {'uid': uid, 'token': overrides.pop('token', _TOKEN)}
        data.update(overrides)
        store.save_account(data)
        return data

    # ── 导入 ──────────────────────────────────────────────
    def test_import_account_derives_uid_and_hides_token(self) -> None:
        public = self.adapter.import_account({'access_token': f'Bearer {_TOKEN}'})
        self.assertTrue(public['uid'].startswith('rn_'))
        self.assertTrue(public['has_token'])
        self.assertEqual(store.read_account(public['uid'])['token'], _TOKEN)

    def test_import_rejects_multiple_tokens(self) -> None:
        with self.assertRaises(PlatformError) as ctx:
            self.adapter.import_account({'token': 'one\ntwo'})
        self.assertEqual(ctx.exception.status, 400)

    def test_import_requires_token(self) -> None:
        with self.assertRaises(PlatformError):
            self.adapter.import_account({'nickname': 'x'})

    def test_import_same_token_overwrites_same_account(self) -> None:
        first = self.adapter.import_account({'token': _TOKEN})
        second = self.adapter.import_account({'token': _TOKEN, 'name': 'n'})
        self.assertEqual(first['uid'], second['uid'])
        self.assertEqual(len(self.adapter.list_accounts()), 1)

    def test_import_accepts_key_alias(self) -> None:
        """面板「手工导入」按能力位 `supports_key_import` 提交 `{key}`。"""
        public = self.adapter.import_account({'key': _TOKEN})
        self.assertEqual(public['uid'], store.derive_uid(_TOKEN))
        self.assertTrue(public['has_token'])

    def test_import_accepts_whole_cookie(self) -> None:
        """用户从 DevTools 复制的常是整段 Cookie，不能因为分号被当成多段。"""
        public = self.adapter.import_account({
            'cookie': f'other=1; __Secure-better-auth.session_token={_TOKEN}; x=2'})
        self.assertEqual(public['uid'], store.derive_uid(_TOKEN))
        self.assertEqual(store.read_account(public['uid'])['token'], _TOKEN)

    # ── 刷新 / 额度 ───────────────────────────────────────
    def test_refresh_does_not_hit_the_network(self) -> None:
        self._seed()

        async def forbidden(*args, **kwargs):
            raise AssertionError('refresh 不该联网')

        with mock.patch.object(client, 'open_chat', new=forbidden):
            public = asyncio.run(self.adapter.refresh_account('rn_1'))
        self.assertTrue(public['refreshedAt'])
        self.assertIn(public['login_state'], ('', '正常'))

    def test_usage_reports_unknown_without_network(self) -> None:
        self._seed()
        out = asyncio.run(self.adapter.usage('rn_1'))
        self.assertEqual(out['session_usage']['state'], 'unknown')
        self.assertFalse(out['entitlement']['credits_api'])
        self.assertNotIn(_TOKEN, json.dumps(out, ensure_ascii=False))

    def test_checkin_is_unsupported(self) -> None:
        self._seed()
        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(self.adapter.checkin('rn_1'))
        self.assertEqual(ctx.exception.code, 'checkin_unsupported')

    # ── 目录 ──────────────────────────────────────────────
    def test_list_models_uses_runable_prefix(self) -> None:
        models = asyncio.run(self.adapter.list_models())
        ids = {m['id'] for m in models}
        self.assertIn('runable/anthropic/claude-sonnet-5.5', ids)
        self.assertTrue(all(m['realm'] == 'cn' for m in models))
        self.assertIn('runable/anthropic/claude-haiku-5.5',
                      self.adapter.cached_model_ids())

    def test_models_carry_no_paid_entries(self) -> None:
        ids = {m['id'] for m in asyncio.run(self.adapter.list_models())}
        self.assertFalse(any('opus' in model or 'fable' in model
                             for model in ids))

    # ── 选号 ──────────────────────────────────────────────
    def test_candidates_skip_disabled_cooling_and_checkin_only(self) -> None:
        self._seed(uid='rn_1')
        self._seed(uid='rn_2', token='t2', disabled=True)
        self._seed(uid='rn_3', token='t3', coolingUntil=time.time() + 600)
        self._seed(uid='rn_4', token='t4', checkinOnly=True)
        ids = [a['uid'] for a in self.adapter._candidates()]
        self.assertEqual(ids, ['rn_1'])

    def test_weights_rotate_first_choice(self) -> None:
        self._seed(uid='rn_1', weight=1)
        self._seed(uid='rn_2', token='t2', weight=1)
        firsts = [self.adapter._candidates()[0]['uid'] for _ in range(4)]
        self.assertEqual(sorted(firsts), ['rn_1', 'rn_1', 'rn_2', 'rn_2'])

    # ── 模型校验 ──────────────────────────────────────────
    def test_paid_model_is_rejected_before_network(self) -> None:
        self._seed()

        async def forbidden(*args, **kwargs):
            raise AssertionError('付费模型不该发到上游')

        with mock.patch.object(client, 'open_chat', new=forbidden):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter.chat(
                    'anthropic/claude-opus-5',
                    {'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(ctx.exception.code, 'model_not_supported')

    def test_short_alias_maps_to_free_model(self) -> None:
        self._seed()
        seen: dict = {}

        async def fake_open(token, payload, **kwargs):
            seen.update(payload)
            return FakeResponse(_events({'type': 'text-delta', 'delta': 'ok'},
                                        {'type': 'finish'}))

        with mock.patch.object(client, 'open_chat', new=fake_open):
            asyncio.run(self.adapter.chat(
                'claude-sonnet-5.0',
                {'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(seen['modelId'], 'anthropic/claude-sonnet-5.0')

    # ── 对话 ──────────────────────────────────────────────
    def test_nonstream_returns_openai_completion(self) -> None:
        self._seed()
        seen: dict = {}

        async def fake_open(token, payload, **kwargs):
            seen.update({'token': token, 'payload': payload, 'kwargs': kwargs})
            return FakeResponse(_events(
                {'type': 'reasoning-delta', 'delta': 'think'},
                {'type': 'text-delta', 'delta': 'Hi'},
                {'type': 'finish'}))

        with mock.patch.object(client, 'open_chat', new=fake_open):
            result = asyncio.run(self.adapter.chat(
                'anthropic/claude-haiku-5.5',
                {'messages': [{'role': 'user', 'content': 'hello'}]}))
        self.assertEqual(seen['token'], _TOKEN)
        self.assertEqual(seen['payload']['modelId'],
                         'anthropic/claude-haiku-5.5')
        self.assertEqual(seen['payload']['message']['parts'][0]['text'], 'hello')
        self.assertEqual(result.model, 'runable/anthropic/claude-haiku-5.5')
        self.assertEqual(result.realm, 'cn')
        message = result.payload['choices'][0]['message']
        self.assertEqual(message['content'], 'Hi')
        self.assertEqual(message['reasoning_content'], 'think')
        self.assertGreater(result.usage['prompt_tokens'], 0)

    def test_stream_translates_and_fills_usage(self) -> None:
        self._seed()
        response = FakeResponse(_events(
            {'type': 'text-delta', 'delta': 'He'},
            {'type': 'text-delta', 'delta': 'llo'},
            {'type': 'finish'}))

        async def fake_open(token, payload, **kwargs):
            return response

        async def collect():
            result = await self.adapter.chat(
                'anthropic/claude-sonnet-5.5',
                {'stream': True,
                 'messages': [{'role': 'user', 'content': 'hi'}]})
            chunks = [chunk async for chunk in result.stream]
            await result.aclose()
            return result, chunks

        with mock.patch.object(client, 'open_chat', new=fake_open):
            result, chunks = asyncio.run(collect())
        text = ''.join(chunk['choices'][0]['delta'].get('content', '')
                       for chunk in chunks if chunk.get('choices'))
        self.assertEqual(text, 'Hello')
        self.assertEqual(chunks[-2]['choices'][0]['finish_reason'], 'stop')
        self.assertEqual(result.usage['completion_tokens'],
                         int(5 / C.CHARS_PER_TOKEN))
        self.assertTrue(response.closed)

    def test_stream_with_tools_emits_tool_calls(self) -> None:
        self._seed()
        tool_text = ('{"tool_calls":[{"id":"c1","type":"function",'
                     '"function":{"name":"search","arguments":"{}"}}]}')
        response = FakeResponse(_events(
            {'type': 'text-delta', 'delta': tool_text},
            {'type': 'finish'}))

        async def fake_open(token, payload, **kwargs):
            return response

        async def collect():
            result = await self.adapter.chat(
                'anthropic/claude-sonnet-5.5',
                {'stream': True,
                 'tools': [{'type': 'function', 'function': {
                     'name': 'search', 'parameters': {'type': 'object'}}}],
                 'messages': [{'role': 'user', 'content': 'find it'}]})
            return [chunk async for chunk in result.stream]

        with mock.patch.object(client, 'open_chat', new=fake_open):
            chunks = asyncio.run(collect())
        deltas = [chunk['choices'][0]['delta'] for chunk in chunks
                  if chunk.get('choices')]
        self.assertFalse(any(delta.get('content') for delta in deltas))
        self.assertTrue(any(delta.get('tool_calls') for delta in deltas))

    def test_nonstream_with_tools_returns_tool_message(self) -> None:
        self._seed()
        tool_text = ('{"tool_calls":[{"id":"c1","type":"function",'
                     '"function":{"name":"search","arguments":"{}"}}]}')

        async def fake_open(token, payload, **kwargs):
            return FakeResponse(_events(
                {'type': 'text-delta', 'delta': tool_text},
                {'type': 'finish'}))

        with mock.patch.object(client, 'open_chat', new=fake_open):
            result = asyncio.run(self.adapter.chat(
                'anthropic/claude-sonnet-5.5',
                {'tools': [{'type': 'function', 'function': {'name': 'search'}}],
                 'messages': [{'role': 'user', 'content': 'find it'}]}))
        choice = result.payload['choices'][0]
        self.assertEqual(choice['finish_reason'], 'tool_calls')
        self.assertEqual(choice['message']['content'], '')
        self.assertEqual(choice['message']['tool_calls'][0]['function']['name'],
                         'search')

    # ── 冷却 / 换号 ───────────────────────────────────────
    def test_402_cools_for_one_hour_and_rotates(self) -> None:
        self._seed(uid='rn_1', token='t1', weight=10)
        self._seed(uid='rn_2', token='t2', weight=1)
        calls: list[str] = []

        async def fake_open(token, payload, **kwargs):
            calls.append(token)
            if token == 't1':
                raise PlatformError('额度耗尽', status=402,
                                    code='credits_exhausted')
            return FakeResponse(_events({'type': 'text-delta', 'delta': 'ok'},
                                        {'type': 'finish'}))

        with mock.patch.object(client, 'open_chat', new=fake_open):
            result = asyncio.run(self.adapter.chat(
                'anthropic/claude-sonnet-5.5',
                {'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(calls, ['t1', 't2'])
        self.assertEqual(result.payload['choices'][0]['message']['content'], 'ok')
        raw = store.read_account('rn_1')
        remaining = raw.get('coolingUntil') - time.time()
        self.assertGreater(remaining, C.QUOTA_COOLDOWN_SECONDS - 60)
        self.assertIn('402', raw.get('coolingReason') or '')

    def test_401_cools_six_hours_and_marks_login_expired(self) -> None:
        self._seed(uid='rn_1', token='t1', weight=10)
        self._seed(uid='rn_2', token='t2', weight=1)

        async def fake_open(token, payload, **kwargs):
            if token == 't1':
                raise PlatformError('会话过期', status=401, code='login_expired')
            return FakeResponse(_events({'type': 'text-delta', 'delta': 'ok'},
                                        {'type': 'finish'}))

        with mock.patch.object(client, 'open_chat', new=fake_open):
            asyncio.run(self.adapter.chat(
                'anthropic/claude-sonnet-5.5',
                {'messages': [{'role': 'user', 'content': 'hi'}]}))
        raw = store.read_account('rn_1')
        self.assertGreater(raw.get('coolingUntil') - time.time(),
                           C.SESSION_COOLDOWN_SECONDS - 60)
        self.assertEqual(raw.get('loginState'), '登录已失效')

    def test_429_cools_sixty_seconds(self) -> None:
        self._seed(uid='rn_1', token='t1', weight=10)
        self._seed(uid='rn_2', token='t2', weight=1)

        async def fake_open(token, payload, **kwargs):
            if token == 't1':
                raise PlatformError('限流', status=429, code='rate_limited',
                                    retry_after=1)
            return FakeResponse(_events({'type': 'text-delta', 'delta': 'ok'},
                                        {'type': 'finish'}))

        with mock.patch.object(client, 'open_chat', new=fake_open):
            asyncio.run(self.adapter.chat(
                'anthropic/claude-sonnet-5.5',
                {'messages': [{'role': 'user', 'content': 'hi'}]}))
        remaining = store.read_account('rn_1').get('coolingUntil') - time.time()
        self.assertGreater(remaining, C.RATE_COOLDOWN_SECONDS - 30)

    def test_5xx_rotates_without_cooling(self) -> None:
        self._seed(uid='rn_1', token='t1', weight=10)
        self._seed(uid='rn_2', token='t2', weight=1)
        calls: list[str] = []

        async def fake_open(token, payload, **kwargs):
            calls.append(token)
            if token == 't1':
                raise PlatformError('上游挂了', status=502,
                                    code='upstream_error')
            return FakeResponse(_events({'type': 'text-delta', 'delta': 'ok'},
                                        {'type': 'finish'}))

        with mock.patch.object(client, 'open_chat', new=fake_open):
            asyncio.run(self.adapter.chat(
                'anthropic/claude-sonnet-5.5',
                {'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(calls, ['t1', 't2'])
        self.assertIsNone(store.read_account('rn_1').get('coolingUntil'))

    def test_400_does_not_rotate(self) -> None:
        self._seed(uid='rn_1', token='t1', weight=10)
        self._seed(uid='rn_2', token='t2', weight=1)
        calls: list[str] = []

        async def fake_open(token, payload, **kwargs):
            calls.append(token)
            raise PlatformError('请求写错了', status=400, code='bad_request')

        with mock.patch.object(client, 'open_chat', new=fake_open):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter.chat(
                    'anthropic/claude-sonnet-5.5',
                    {'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(len(calls), 1, '客户端错误换号也没用')
        self.assertIsNone(store.read_account('rn_1').get('coolingUntil'))

    # ── 能力 / 注册 ───────────────────────────────────────
    def test_capabilities(self) -> None:
        self.assertFalse(self.adapter.supports_web_login)
        self.assertFalse(self.adapter.supports_checkin)
        self.assertFalse(self.adapter.realm_aware)
        # 凭证是一段裸凭据，面板可以走 `{key}` 的粘贴导入。
        self.assertTrue(self.adapter.supports_key_import)
        self.assertTrue(self.adapter.ui_visible)

    def test_registered_and_routable(self) -> None:
        self.assertIs(registry.get('runable'), runable_singleton)
        self.assertEqual(registry.route_model(
            'runable/anthropic/claude-sonnet-5.5'),
            ('runable', 'anthropic/claude-sonnet-5.5', None))


if __name__ == '__main__':
    unittest.main()
