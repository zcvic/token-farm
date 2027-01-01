"""豆包（www.doubao.com）平台：账号存储、请求体构造、SSE 翻译与适配器策略。

全部离线：上游 HTTP 一律用 `httpx.MockTransport` 打桩。这里钉住几件容易回归
的事：

  · Cookie 只落盘、不出圈：对外结构只有摘要与尾部，明文只在 `export_accounts`；
  · `model_item_key` 必须同时出现在请求体的三处（只改一处上游会按默认模型答）；
  · 上游 SSE 的两种正文形状（`CHUNK_DELTA` 增量 / `STREAM_CHUNK` 快照）都要能
    翻成 OpenAI chunk，且 `SSE_REPLY_END.brief` 只在没有正文时兜底；
  · 上游不返回 usage：`completion_tokens` 是「字符 ÷ 1.7」的**估算值**；
  · 额度汇总要能穿透 `window_limits` 并清洗千分位 / 货币符号；
  · 流中途出错要**抛出去**（`platforms/sse` 据此补错误帧并记 502），不能安静
    地以 200 正常结束。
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
from server.platforms import settings as runtime_settings
from server.platforms.base import PlatformError
from server.platforms.doubao import catalog, chat, client, constants as C, store
from server.platforms.doubao.adapter import DoubaoAdapter
from server.platforms.doubao.conversations import ConversationCache
from server.platforms.sse import DONE, openai_sse

_COOKIE = ('sessionid=abc123def456; sid_tt=xyz789; ttwid=tt-001; '
           's_v_web_id=verify_1; odin_tt=odin-1; passport_csrf_token=csrf-1')


def _sse(*frames: tuple[str, dict]) -> bytes:
    out = []
    for event, payload in frames:
        out.append(f'event: {event}\ndata: '
                   f'{json.dumps(payload, ensure_ascii=False)}\n\n')
    return ''.join(out).encode('utf-8')


class _FakeResponse:
    """最小上游响应：只需要 `aiter_lines` / `text` / `aclose`。"""

    def __init__(self, body: bytes, *, status: int = 200,
                 content_type: str = 'text/event-stream') -> None:
        self._body = body
        self.status_code = status
        self.headers = {'content-type': content_type}
        self.closed = False
        self.text = body.decode('utf-8', 'replace')

    async def aiter_lines(self):
        for line in self.text.split('\n'):
            yield line.rstrip('\r')

    async def aread(self) -> bytes:
        return self._body

    async def aclose(self) -> None:
        self.closed = True


def _client(reply) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(reply))


# ── 账号存储 ────────────────────────────────────────────────
class DoubaoStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)

    def test_normalize_cookie_strips_prefix_and_newlines(self) -> None:
        raw = 'Cookie: sessionid=a;  sid_tt=b\r\nttwid=c;\n\n'
        self.assertEqual(store.normalize_cookie(raw),
                         'sessionid=a; sid_tt=b; ttwid=c')

    def test_has_login_requires_session_field(self) -> None:
        """设备指纹不算登录态：`ttwid` 打开过客户端就有，认它等于导入废号。"""
        self.assertTrue(store.has_login('sessionid=only-one'))
        self.assertTrue(store.has_login('sid_tt=only-one'))
        self.assertTrue(store.has_login('session_tt=only-one'))
        self.assertFalse(store.has_login('ttwid=only-one'))
        self.assertFalse(store.has_login('s_v_web_id=1; passport_csrf_token=2'))
        self.assertFalse(store.has_login('foo=1; bar=2'))
        self.assertFalse(store.has_login(''))

    def test_uid_is_stable_and_cookie_never_leaves_the_process(self) -> None:
        first = store.derive_uid(_COOKIE)
        second = store.derive_uid('sessionid=abc123def456; other=changed')
        self.assertEqual(first, second, '同一 sessionid 必须命中同一条账号')
        self.assertTrue(first.startswith('db_'))

        saved = store.save_account({'uid': first, 'cookie': _COOKIE})
        public = store.public_account(saved)
        self.assertNotIn('cookie', public)
        self.assertTrue(public['has_token'])
        self.assertTrue(public['cookie_summary']['has_sessionid'])
        self.assertEqual(public['cookie_summary']['sessionid_tail'], 'def456')
        self.assertTrue(public['token_preview'].startswith('…'))
        self.assertNotIn('abc123def456', json.dumps(public, ensure_ascii=False))

    def test_device_id_is_derived_and_stable(self) -> None:
        account = {'cookie': _COOKIE}
        first = store.device_of(account)
        self.assertEqual(first, store.device_of({'cookie': _COOKIE}))
        self.assertEqual(store.device_of({'cookie': _COOKIE, 'deviceId': 'dev-1'}),
                         'dev-1')

    def test_public_account_reports_checkin_and_quota(self) -> None:
        saved = store.save_account({
            'uid': 'db_1', 'cookie': _COOKIE,
            'checkin': {'last_at': 1700000000, 'last_result': 'ok',
                        'continuous_days': 3, 'reward': '10 积分'},
            'quota': {'state': 'ok', 'at': 1700000001, 'remaining': 12.5},
        })
        public = store.public_account(saved)
        self.assertEqual(public['checkin']['last_result'], 'ok')
        self.assertEqual(public['checkin']['continuous_days'], 3)
        self.assertEqual(public['quota']['remaining'], 12.5)
        self.assertEqual(public['realm'], 'cn')


# ── 请求体 ──────────────────────────────────────────────────
class DoubaoBuildBodyTest(unittest.TestCase):
    def _body(self, **kwargs):
        model = kwargs.pop('model', 'deepseek-v4-flash')
        entry = C.model_entry(model)
        return chat.build_body(
            kwargs.pop('messages', [{'role': 'user', 'content': '你好'}]),
            C.upstream_model_key(model),
            entry, account={'deviceId': 'dev-1'}, **kwargs)

    def test_model_key_appears_in_all_three_places(self) -> None:
        body = self._body(model='kimi-k3')
        key = 'person-kimi-k3-261111'
        option = body['option']
        self.assertEqual(option['conversation_init_ext']['model_item_key'], key)
        self.assertEqual(option['model_config']['model_item_key'], key)
        self.assertEqual(option['aggregate_params']['model_item_key'], key)

    def test_model_params_follow_the_catalogue(self) -> None:
        body = self._body(model='auto')
        extra = body['option']['model_config']['model_extra_params']
        self.assertEqual(extra['memory_profile'], '256k')
        self.assertEqual(extra['total_window_size'], '256000')

    def test_upstream_model_key_resolves_to_the_same_entry(self) -> None:
        """直接透传上游 key 时也要拿到该模型的窗口 / 思考档位。"""
        entry = C.model_entry('person-glm-5-4')
        self.assertEqual(entry['id'], 'glm-5.4')
        body = self._body(model='person-glm-5-4', effort='4')
        self.assertEqual(body['option']['model_config']['reasoning_effort'], 5)

    def test_history_is_flattened_into_the_last_user_turn(self) -> None:
        body = self._body(messages=[
            {'role': 'system', 'content': '你是助手'},
            {'role': 'user', 'content': '第一问'},
            {'role': 'assistant', 'content': '第一答'},
            {'role': 'user', 'content': '第二问'},
        ])
        text = body['messages'][0]['content_block'][0]['content']['text_block']['text']
        self.assertIn('系统指令：你是助手', text)
        self.assertIn('用户：第一问', text)
        self.assertIn('助手：第一答', text)
        self.assertIn('用户：第二问', text)
        self.assertEqual(text.count('第二问'), 1, '最后一条 user 不能重复')
        self.assertIn('[API运行约束]', text)
        self.assertIn('严禁调用豆包内置沙箱', text)

    def test_tools_are_written_into_prompt_without_agent_bridge(self) -> None:
        tools = [{
            'type': 'function',
            'function': {
                'name': 'bash',
                'description': 'run shell',
                'parameters': {
                    'type': 'object',
                    'properties': {'command': {'type': 'string'}},
                },
            },
        }]
        body = self._body(tools=tools)
        text = body['messages'][0]['content_block'][0]['content'][
            'text_block']['text']
        self.assertIn('[工具调用协议]', text)
        self.assertIn('<doubao_tool_call>', text)
        self.assertIn('bash', text)
        self.assertIn('run shell', text)
        self.assertIn('tool_calls', text)
        self.assertIn('客户端声明的工具', text)
        self.assertIn('严禁调用豆包内置沙箱', text)
        option = body['option']
        self.assertNotIn('general_task_param', option)
        self.assertNotIn('agent_task_param', option['conversation_init_ext'])

    def test_tool_choice_required_and_named_are_written_into_prompt(self) -> None:
        tools = [{'type': 'function', 'function': {
            'name': 'bash', 'description': 'run shell',
            'parameters': {'type': 'object'}}}]
        required = self._body(tools=tools, tool_choice='required')
        text = required['messages'][0]['content_block'][0]['content'][
            'text_block']['text']
        self.assertIn('必须至少调用', text)
        named = self._body(tools=tools, tool_choice={
            'type': 'function', 'function': {'name': 'bash'}})
        text = named['messages'][0]['content_block'][0]['content'][
            'text_block']['text']
        self.assertIn('必须调用工具 "bash"', text)
        anthropic = self._body(tools=tools, tool_choice={
            'type': 'tool', 'name': 'bash'})
        text = anthropic['messages'][0]['content_block'][0]['content'][
            'text_block']['text']
        self.assertIn('必须调用工具 "bash"', text)

    def test_tool_choice_none_does_not_inject_tool_protocol(self) -> None:
        tools = [{'type': 'function', 'function': {
            'name': 'bash', 'parameters': {'type': 'object'}}}]
        body = self._body(tools=tools, tool_choice='none')
        text = body['messages'][0]['content_block'][0]['content'][
            'text_block']['text']
        self.assertNotIn('[工具调用协议]', text)
        self.assertNotIn('<doubao_tool_call>', text)

    def test_flat_responses_and_anthropic_tool_definitions(self) -> None:
        tools = [
            {'type': 'function', 'name': 'search', 'description': 'web search',
             'parameters': {'type': 'object', 'properties': {'q': {'type': 'string'}}}},
            {'name': 'fetch', 'description': 'fetch page',
             'input_schema': {'type': 'object', 'properties': {'url': {'type': 'string'}}}},
        ]
        self.assertEqual(chat.tool_names(tools), ['search', 'fetch'])
        body = self._body(tools=tools)
        text = body['messages'][0]['content_block'][0]['content'][
            'text_block']['text']
        self.assertIn('search', text)
        self.assertIn('web search', text)
        self.assertIn('"q"', text)
        self.assertIn('fetch', text)
        self.assertIn('"url"', text)

    def test_tool_round_history_is_flattened(self) -> None:
        body = self._body(messages=[
            {'role': 'user', 'content': '看看状态'},
            {'role': 'assistant', 'content': '', 'tool_calls': [{
                'id': 'call_1', 'type': 'function',
                'function': {'name': 'bash',
                             'arguments': '{"command":"git status"}'}}]},
            {'role': 'tool', 'tool_call_id': 'call_1', 'name': 'bash',
             'content': 'On branch main'},
            {'role': 'user', 'content': '提交'},
        ])
        text = body['messages'][0]['content_block'][0]['content'][
            'text_block']['text']
        self.assertIn('工具调用', text)
        self.assertIn('bash', text)
        self.assertIn('call_id=call_1', text)
        self.assertIn('On branch main', text)
        self.assertIn('提交', text)

    def test_reused_conversation_sends_only_the_last_user_turn(self) -> None:
        body = self._body(
            messages=[
                {'role': 'system', 'content': '你是助手'},
                {'role': 'user', 'content': '第一问'},
                {'role': 'assistant', 'content': '第一答'},
                {'role': 'user', 'content': '第二问'},
            ],
            conversation_id='conv-123')
        self.assertEqual(body['client_meta']['conversation_id'], 'conv-123')
        self.assertIs(body['option']['need_create_conversation'], False)
        text = body['messages'][0]['content_block'][0]['content']['text_block']['text']
        # 续写会话时上游已有前几轮上下文，只发最后一条 user；历史不能再压一遍。
        self.assertIn('第二问', text)
        self.assertNotIn('第一问', text)
        self.assertNotIn('第一答', text)
        self.assertNotIn('系统指令', text)
        # 头部约束只在首轮发送（已在上游历史里），尾部约束每轮都带。
        self.assertNotIn('[API运行约束]', text)
        self.assertIn('严禁调用豆包内置沙箱', text)

    def test_first_round_still_creates_a_conversation(self) -> None:
        body = self._body(conversation_id='')
        self.assertEqual(body['client_meta']['conversation_id'], '')
        self.assertIs(body['option']['need_create_conversation'], True)

    def test_history_digest_matches_normal_next_turn(self) -> None:
        messages = [
            {'role': 'system', 'content': '系统'},
            {'role': 'user', 'content': '第一问'},
        ]
        digest = chat.next_history_digest(messages, '第一答')
        # 下一轮客户端重发「第一问 + 第一答 + 第二问」，最后一条 user 之前
        # 的历史应与上一轮结束时的指纹一致。
        self.assertEqual(
            chat.history_digest([
                {'role': 'system', 'content': '系统'},
                {'role': 'user', 'content': '第一问'},
                {'role': 'assistant', 'content': '第一答'},
                {'role': 'user', 'content': '第二问'},
            ]), digest)
        # 客户端编辑了旧回复后指纹必须变化，调用方据此放弃复用。
        self.assertNotEqual(
            chat.history_digest([
                {'role': 'user', 'content': '第一问'},
                {'role': 'assistant', 'content': '被改过的答'},
                {'role': 'user', 'content': '第二问'},
            ]), digest)

    def test_missing_user_message_is_a_400(self) -> None:
        with self.assertRaises(PlatformError) as ctx:
            self._body(messages=[{'role': 'system', 'content': 'x'}])
        self.assertEqual(ctx.exception.status, 400)

    def test_effort_is_validated_per_model(self) -> None:
        # DeepSeek 支持 3~7：显式给的合法档位原样透传。
        self.assertEqual(self._body(effort='6')['option']['model_config']
                         ['reasoning_effort'], 6)
        # GLM 只认 3 / 5 / 7。传 4 时上游不报参数错误，而是把正文换成
        # 「出了点问题，请稍后重试。」，所以必须回落到该模型的默认档 5。
        glm = self._body(model='glm-5.4', effort='4')
        self.assertEqual(glm['option']['model_config']['reasoning_effort'], 5)
        self.assertEqual(glm['option']['aggregate_params']
                         ['reasoning_effort'], '5')
        self.assertEqual(glm['option']['conversation_init_ext']
                         ['reasoning_effort'], '5')
        # 认不出的文字档位沿用该模型的默认档；auto 的默认档是 8（客户端同款）。
        self.assertEqual(self._body(model='auto', effort='turbo')['option']
                         ['model_config']['reasoning_effort'], 8)
        self.assertEqual(self._body(model='auto', effort='')['option']
                         ['model_config']['reasoning_effort'], 8)

    def test_named_efforts_map_to_client_levels(self) -> None:
        """文字档位要翻成客户端真实数字，而不是一律回落默认档。

        映射取自客户端 `reasoning_effort_config.option_list` 的
        `level → name`（低3 / 中4 / 高5 / 极高6 / 最高7 / 自动8）。
        """
        effort = lambda model, raw: self._body(model=model, effort=raw)[
            'option']['model_config']['reasoning_effort']
        # 中文显示名（客户端菜单原文）
        self.assertEqual(effort('deepseek-v4-flash', '低'), 3)
        self.assertEqual(effort('deepseek-v4-flash', '中'), 4)
        self.assertEqual(effort('deepseek-v4-flash', '高'), 5)
        self.assertEqual(effort('deepseek-v4-flash', '极高'), 6)
        self.assertEqual(effort('deepseek-v4-flash', '最高'), 7)
        self.assertEqual(effort('auto', '自动'), 8)
        # OpenAI / Codex 的英文档位（大小写不敏感）
        self.assertEqual(effort('deepseek-v4-flash', 'low'), 3)
        self.assertEqual(effort('deepseek-v4-flash', 'medium'), 4)
        self.assertEqual(effort('deepseek-v4-flash', 'high'), 5)
        self.assertEqual(effort('deepseek-v4-flash', 'xhigh'), 6)
        self.assertEqual(effort('deepseek-v4-flash', 'max'), 7)
        self.assertEqual(effort('deepseek-v4-flash', 'HIGH'), 5)
        # 翻出来的数字仍要过本模型档位校验：GLM 没有 4 / 6，
        # `medium`(4) / `xhigh`(6) 都回落默认档 5。
        self.assertEqual(effort('glm-5.4', 'medium'), 5)
        self.assertEqual(effort('glm-5.4', 'xhigh'), 5)
        self.assertEqual(effort('glm-5.4', 'max'), 7)
        self.assertEqual(effort('glm-5.4', 'low'), 3)
        # Qwen 4 只认 3 / 5 / 6：`high`(5) 合法，`max`(7) 回落默认 5。
        self.assertEqual(effort('qwen4-max', 'high'), 5)
        self.assertEqual(effort('qwen4-max', 'max'), 5)

    def test_effort_label_table_matches_the_client(self) -> None:
        """标签表必须与 `MODEL_REASONING` 的档位集合自洽，不能出现孤儿标签。"""
        for entry in C.DEFAULT_MODELS:
            for level in entry['reasoning_levels']:
                self.assertIn(level, C.EFFORT_LABELS, entry['id'])
                self.assertIn(str(level), entry['reasoning_labels'], entry['id'])
            self.assertEqual(
                entry['reasoning_efforts'],
                [str(level) for level in entry['reasoning_levels']])
            self.assertEqual(entry['reasoning_default_effort'],
                             entry['reasoning_effort'])

    def test_work_mode_fields_are_present_and_sandbox_is_not_requested(self) -> None:
        option = self._body()['option']
        self.assertEqual(option['agent_mode'], 1)
        self.assertEqual(option['conversation_mode'], 2)
        # 纯文本 API 模式不下发本地 Agent 桥接字段：带了会让上游尝试连
        # 不存在的本地设备，表现为卡死 / 空响应。
        self.assertNotIn('general_task_param', option)
        self.assertNotIn('agent_task_param', option['conversation_init_ext'])
        self.assertNotIn('client_option', option)
        self.assertEqual(option['ext']['use_deep_think'], '10001')

    def test_first_round_shape_keeps_ext_but_skips_client_option(self) -> None:
        body = self._body()
        top = body['ext']
        self.assertEqual(top['agent_mode'], '1')
        self.assertEqual(top['sub_conv_firstmet_type'], '1')
        self.assertEqual(top['collection_id'], '')
        self.assertNotIn('general_task_param', top)
        # ext 内的值必须是字符串，否则上游报 710020202 common invalid param。
        for key, value in top.items():
            self.assertIsInstance(value, str, key)

    def test_option_defaults_are_filled(self) -> None:
        option = self._body()['option']
        self.assertEqual(option['queue_client_state']['queue_submit_mode'], 2)
        self.assertIn('related_deleted_message_ids', option)
        self.assertEqual(option['connector_info_list'], [])

    def test_long_history_is_compacted_to_budget(self) -> None:
        messages = [{'role': 'system', 'content': '系统指令'}]
        for i in range(40):
            messages.append({'role': 'user',
                             'content': f'问题{i} ' + 'x' * 2000})
            messages.append({'role': 'assistant',
                             'content': f'回答{i} ' + 'y' * 2000})
        messages.append({'role': 'user', 'content': '最后问题'})
        body = self._body(messages=messages)
        text = body['messages'][0]['content_block'][0]['content']['text_block']['text']
        # 24K 预算 + 首尾约束；允许少量溢出，但必须远小于完整历史（约 160K）。
        self.assertLess(len(text), C.MAX_HISTORY_CHARS + 1200)
        self.assertIn('最后问题', text)
        self.assertIn('已省略更早的', text)


# ── SSE 翻译 ────────────────────────────────────────────────
class DoubaoConversationCacheTest(unittest.TestCase):
    def test_take_is_exclusive_and_account_bound(self) -> None:
        cache = ConversationCache()
        cache.bind('k', 'conv-1', 'db_1', 'fp-1')
        # 换号不能拿到别的账号的会话，但条目要保留。
        self.assertIsNone(cache.take('k', 'db_2'))
        self.assertEqual(cache.peek('k', 'db_1').conversation_id, 'conv-1')
        state = cache.take('k', 'db_1')
        self.assertEqual(state.conversation_id, 'conv-1')
        self.assertEqual(state.fingerprint, 'fp-1')
        # 取走之后同一时刻不能再被另一条请求续写。
        self.assertIsNone(cache.take('k', 'db_1'))

    def test_expired_entry_is_dropped(self) -> None:
        cache = ConversationCache(ttl=0)
        cache.bind('k', 'conv-1', 'db_1', 'fp-1')
        self.assertIsNone(cache.take('k', 'db_1'))
        self.assertEqual(len(cache), 0)

    def test_overflow_keeps_table_bounded(self) -> None:
        cache = ConversationCache(max_entries=2)
        cache.bind('a', 'c-a', 'db_1', 'fp')
        cache.bind('b', 'c-b', 'db_1', 'fp')
        cache.bind('c', 'c-c', 'db_1', 'fp')
        self.assertLess(len(cache), 3)

    def test_unbind_only_drops_the_same_conversation(self) -> None:
        cache = ConversationCache()
        cache.bind('k', 'conv-1', 'db_1', 'fp')
        cache.unbind('k', 'conv-2')
        self.assertIsNotNone(cache.peek('k', 'db_1'))
        cache.unbind('k', 'conv-1')
        self.assertIsNone(cache.peek('k', 'db_1'))


class DoubaoTranslatorTest(unittest.TestCase):
    def test_chunk_delta_streams_content(self) -> None:
        tr = chat.StreamTranslator('doubao/x')
        tr.start()
        chunks = tr.feed('CHUNK_DELTA', {'text': '你'})
        chunks += tr.feed('CHUNK_DELTA', {'text': '好'})
        self.assertEqual(''.join(c['choices'][0]['delta'].get('content', '')
                                 for c in chunks), '你好')
        tr.feed('SSE_REPLY_END', {'end_type': 1, 'msg_finish_attr': {'brief': '你好'}})
        self.assertEqual(tr.text, '你好', 'brief 不能与正文重复')

    def test_sse_ack_captures_conversation_id(self) -> None:
        tr = chat.StreamTranslator('doubao/x')
        self.assertEqual(tr.feed('SSE_ACK', {'ack_client_meta': {}}), [])
        self.assertEqual(tr.conversation_id, '')
        self.assertEqual(tr.feed('SSE_ACK', {'ack_client_meta': {
            'conversation_id': 'conv-1', 'section_id': 'sec-1'}}), [])
        self.assertEqual(tr.conversation_id, 'conv-1')
        self.assertEqual(tr.section_id, 'sec-1')
        # 后续帧不覆盖已取到的会话 id。
        tr.feed('SSE_ACK', {'ack_client_meta': {'conversation_id': ''}})
        self.assertEqual(tr.conversation_id, 'conv-1')

    def test_stream_chunk_snapshot_only_yields_the_delta(self) -> None:
        tr = chat.StreamTranslator('doubao/x')
        frame = {'patch_op': [{'patch_value': {'content_block': [
            {'block_type': 10000,
             'content': {'text_block': {'text': '你好世界'}}}]}}]}
        first = tr.feed('STREAM_CHUNK', frame)
        second = tr.feed('STREAM_CHUNK', frame)
        self.assertEqual(first[0]['choices'][0]['delta']['content'], '你好世界')
        self.assertEqual(second, [], '同一份快照不能重复发')
        self.assertEqual(tr.text, '你好世界')

    def test_stream_chunk_fragments_survive_between_chunk_deltas(self) -> None:
        """两种正文事件会交替出现：夹在中间的 STREAM_CHUNK 片段不能丢。

        实测 Kimi / MiMo 会先发几段 `STREAM_CHUNK` 增量，再切到
        `CHUNK_DELTA`，随后又回到 `STREAM_CHUNK`。旧实现一旦见过
        `CHUNK_DELTA` 就丢弃后续 `STREAM_CHUNK`，回复中间会少一整句。
        """
        tr = chat.StreamTranslator('doubao/x')

        def frame(text: str) -> dict:
            return {'patch_op': [{'patch_value': {'content_block': [
                {'block_type': 10000,
                 'content': {'text_block': {'text': text}}}]}}]}

        tr.feed('STREAM_CHUNK', frame('杭州是浙江省会，'))
        tr.feed('CHUNK_DELTA', {'text': '地处江南，'})
        tr.feed('STREAM_CHUNK', frame('以西湖闻名。'))
        tr.feed('CHUNK_DELTA', {'text': '结束'})
        self.assertEqual(tr.text, '杭州是浙江省会，地处江南，以西湖闻名。结束')

    def test_cumulative_snapshot_after_delta_appends_only_the_tail(self) -> None:
        tr = chat.StreamTranslator('doubao/x')

        def frame(text: str) -> dict:
            return {'patch_op': [{'patch_value': {'content_block': [
                {'block_type': 10000,
                 'content': {'text_block': {'text': text}}}]}}]}

        tr.feed('STREAM_CHUNK', frame('你好'))
        tr.feed('CHUNK_DELTA', {'text': '世界'})
        chunks = tr.feed('STREAM_CHUNK', frame('你好世界！'))
        self.assertEqual(chunks[0]['choices'][0]['delta']['content'], '！')
        self.assertEqual(tr.text, '你好世界！')

    def test_thinking_block_becomes_reasoning_content(self) -> None:
        tr = chat.StreamTranslator('doubao/x')
        frame = {'patch_op': [{'patch_value': {'content_block': [
            {'block_type': 10040,
             'content': {'thinking_block': {'streaming_title': '思考中'}}}]}}]}
        chunks = tr.feed('STREAM_CHUNK', frame)
        self.assertEqual(chunks[0]['choices'][0]['delta']['reasoning_content'],
                         '思考中')
        self.assertEqual(tr.reasoning, '思考中')

    def test_successive_thinking_titles_are_newline_separated_and_deduped(self) -> None:
        tr = chat.StreamTranslator('doubao/x')

        def frame(title: str) -> dict:
            return {'patch_op': [{'patch_value': {'content_block': [
                {'block_type': 10040,
                 'content': {'thinking_block': {'streaming_title': title}}}]}}]}

        first = tr.feed('STREAM_CHUNK', frame('第一'))
        duplicate = tr.feed('STREAM_CHUNK', frame('第一'))
        second = tr.feed('STREAM_CHUNK', frame('第二'))
        self.assertEqual(first[0]['choices'][0]['delta']['reasoning_content'],
                         '第一')
        self.assertEqual(duplicate, [])
        self.assertEqual(second[0]['choices'][0]['delta']['reasoning_content'],
                         '\n第二')
        self.assertEqual(tr.reasoning, '第一\n第二')

    def test_file_operation_block_becomes_reasoning(self) -> None:
        tr = chat.StreamTranslator('doubao/x')
        frame = {'patch_op': [{'patch_value': {'content_block': [
            {'block_type': 10019,
             'content': {'file_operation_block': {
                 'header': {'summary': '读取文件'}}}}]}}]}
        chunks = tr.feed('STREAM_CHUNK', frame)
        self.assertEqual(chunks[0]['choices'][0]['delta']['reasoning_content'],
                         '[读取文件]')
        self.assertEqual(tr.reasoning, '[读取文件]')
        self.assertEqual(tr.text, '')

    def test_brief_is_used_only_when_there_is_no_body(self) -> None:
        tr = chat.StreamTranslator('doubao/x')
        chunks = tr.feed('SSE_REPLY_END',
                         {'end_type': 2, 'msg_finish_attr': {'brief': '兜底答案'}})
        self.assertEqual(chunks[0]['choices'][0]['delta']['content'], '兜底答案')
        self.assertEqual(tr.text, '兜底答案')

    def test_usage_is_estimated_from_characters(self) -> None:
        tr = chat.StreamTranslator('doubao/x', prompt_chars=17)
        tr.feed('CHUNK_DELTA', {'text': 'x' * 34})
        usage = tr.usage_dict()
        self.assertEqual(usage['completion_tokens'], int(34 / C.CHARS_PER_TOKEN))
        self.assertEqual(usage['prompt_tokens'], int(17 / C.CHARS_PER_TOKEN))
        self.assertEqual(usage['total_tokens'],
                         usage['prompt_tokens'] + usage['completion_tokens'])

    def test_parse_tool_calls_json_fence_and_plain_text(self) -> None:
        payload = ('{"tool_calls":[{"id":"call_1","type":"function",'
                   '"function":{"name":"bash","arguments":'
                   '"{\\"command\\":\\"ls\\"}"}}]}')
        calls = chat.parse_tool_calls(payload, ['bash'])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['id'], 'call_1')
        self.assertEqual(calls[0]['function']['name'], 'bash')
        self.assertEqual(json.loads(calls[0]['function']['arguments']),
                         {'command': 'ls'})
        fenced = '好的：\n```json\n' + payload + '\n```'
        self.assertEqual(chat.parse_tool_calls(fenced, ['bash'])[0]['id'],
                         'call_1')
        tagged = '[tool_call] bash({"command": "ls"})'
        self.assertEqual(
            chat.parse_tool_calls(tagged, ['bash'])[0]['function']['name'],
            'bash')
        self.assertEqual(chat.parse_tool_calls('{"answer": 42}', ['bash']), [])
        self.assertEqual(chat.parse_tool_calls('普通回答，不用工具。', ['bash']),
                         [])
        # 正文里普通的 JSON（name/arguments 不是声明的工具）不能被误判成调用。
        self.assertEqual(
            chat.parse_tool_calls('{"name": "x", "arguments": "y"}', ['bash']),
            [])

    def test_tools_buffer_text_and_emit_tool_calls_on_finish(self) -> None:
        tr = chat.StreamTranslator('doubao/x', tool_names=['bash'],
                                   buffer_tools=True)
        payload = ('{"tool_calls":[{"id":"call_1","type":"function",'
                   '"function":{"name":"bash","arguments":'
                   '"{\\"command\\":\\"ls\\"}"}}]}')
        self.assertEqual(tr.feed('CHUNK_DELTA', {'text': payload[:15]}), [])
        self.assertEqual(tr.feed('CHUNK_DELTA', {'text': payload[15:]}), [])
        chunks = tr.finish()
        deltas = [c['choices'][0]['delta'] for c in chunks if c['choices']]
        self.assertFalse(any(d.get('content') for d in deltas))
        calls = [tc for d in deltas for tc in (d.get('tool_calls') or [])]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['index'], 0)
        self.assertEqual(calls[0]['function']['name'], 'bash')
        self.assertEqual(json.loads(calls[0]['function']['arguments']),
                         {'command': 'ls'})
        finishes = [c['choices'][0]['finish_reason'] for c in chunks
                    if c['choices'] and c['choices'][0].get('finish_reason')]
        self.assertEqual(finishes, ['tool_calls'])

    def test_tools_plain_reply_streams_without_buffering(self) -> None:
        tr = chat.StreamTranslator('doubao/x', tool_names=['bash'],
                                   buffer_tools=True)
        chunks = tr.feed('CHUNK_DELTA', {'text': '直接回答。'})
        self.assertEqual(''.join(
            c['choices'][0]['delta'].get('content') or ''
            for c in chunks if c['choices']), '直接回答。')
        end = tr.finish()
        contents = ''.join(
            c['choices'][0]['delta'].get('content') or ''
            for c in end if c['choices'])
        self.assertEqual(contents, '', '正文已经流式发过，收尾不能重复')
        self.assertEqual(tr.finish_reason, 'stop')
        self.assertEqual(tr.tool_calls, [])

    def test_tools_nonstream_completion_returns_tool_calls(self) -> None:
        tr = chat.StreamTranslator('doubao/x', tool_names=['bash'],
                                   buffer_tools=True)
        tr.feed('CHUNK_DELTA', {'text': (
            '{"tool_calls":[{"id":"call_1","type":"function",'
            '"function":{"name":"bash","arguments":"{}"}}]}')})
        payload = tr.completion()
        message = payload['choices'][0]['message']
        self.assertEqual(message['content'], '')
        self.assertEqual(message['tool_calls'][0]['function']['name'], 'bash')
        self.assertEqual(payload['choices'][0]['finish_reason'], 'tool_calls')

    def test_tools_tag_stream_intercepted_across_chunks_with_parallel_calls(
            self) -> None:
        tr = chat.StreamTranslator('doubao/x',
                                   tool_names=['bash', 'read_file'])
        reply = (
            '先看看。'
            '<doubao_tool_call>{"name":"bash","arguments":'
            '{"command":"ls"}}</doubao_tool_call>'
            '<doubao_tool_call>{"name":"read_file","arguments":'
            '"{\\"path\\":\\"a.txt\\"}"}</doubao_tool_call>'
        )
        emitted = ''
        for index in range(0, len(reply), 7):
            chunks = tr.feed('CHUNK_DELTA', {'text': reply[index:index + 7]})
            emitted += ''.join(
                c['choices'][0]['delta'].get('content') or ''
                for c in chunks if c['choices'])
        end = tr.finish()
        emitted += ''.join(
            c['choices'][0]['delta'].get('content') or ''
            for c in end if c['choices'])
        self.assertEqual(emitted, '先看看。')
        self.assertEqual(tr.text, '先看看。')
        calls = [call for c in end if c['choices']
                 for call in (c['choices'][0]['delta'].get('tool_calls') or [])]
        self.assertEqual([c['function']['name'] for c in calls],
                         ['bash', 'read_file'])
        self.assertEqual([c['index'] for c in calls], [0, 1])
        self.assertEqual(json.loads(calls[0]['function']['arguments']),
                         {'command': 'ls'})
        self.assertEqual(json.loads(calls[1]['function']['arguments']),
                         {'path': 'a.txt'})
        self.assertEqual(tr.finish_reason, 'tool_calls')

    def test_tools_filter_repairs_json_and_rejects_undeclared_names(self) -> None:
        tools = ['workspace_shell']
        raw1 = (
            '<doubao_tool_call>{"name":"workspace_shell","arguments":'
            '{"command":"echo \'=== count ===\'; grep -c -E '
            '\'^\\s+--[a-z0-9-]+:\' /tmp/a; echo DONE"}}'
            '</doubao_tool_call>'
        )
        calls = chat.parse_tool_calls(raw1, tools)
        self.assertEqual(len(calls), 1)
        args = json.loads(calls[0]['function']['arguments'])
        self.assertIn("grep -c -E '^\\s+--[a-z0-9-]+:'", args['command'])

        raw2 = (
            '<doubao_tool_call>{"name":"workspace_shell","arguments":'
            '{"command":"cat > a.sh <<\'EOF\'\ngrep -E \'\\d+\\w+\' $HOME\nEOF",},}'
            '</doubao_tool_call>'
        )
        calls2 = chat.parse_tool_calls(raw2, tools)
        self.assertEqual(len(calls2), 1)
        args2 = json.loads(calls2[0]['function']['arguments'])
        self.assertIn('\n', args2['command'])

        raw3 = (
            '<doubao_tool_call>{"name":"workspace_shell","arguments":'
            '{"command":"ls -la"}}\n{"name":"workspace_shell","arguments":'
            '{"command":"pwd"}}</doubao_tool_call>'
        )
        self.assertEqual(
            [json.loads(c['function']['arguments'])['command']
             for c in chat.parse_tool_calls(raw3, tools)],
            ['ls -la', 'pwd'])

        raw4 = (
            '<doubao_tool_call>{"name":"workspace_shell","arguments":'
            '{"command":"ls -la"}</doubao_tool_call>'
        )
        self.assertEqual(len(chat.parse_tool_calls(raw4, tools)), 1)

        # 已正确转义的 \\s 不能被二次转义。
        raw5 = (
            '<doubao_tool_call>{"name":"workspace_shell","arguments":'
            '{"command":"grep \'\\\\s+\'"}}</doubao_tool_call>'
        )
        args5 = json.loads(
            chat.parse_tool_calls(raw5, tools)[0]['function']['arguments'])
        self.assertEqual(args5['command'], "grep '\\s+'")

        raw6 = (
            '<doubao_tool_call>{"name":"not_declared","arguments":{}}'
            '</doubao_tool_call>'
        )
        self.assertEqual(chat.parse_tool_calls(raw6, tools), [])

    def test_tools_brief_does_not_leak_when_only_tool_call_was_filtered(
            self) -> None:
        tr = chat.StreamTranslator('doubao/x', tool_names=['bash'])
        tr.feed('CHUNK_DELTA', {'text': (
            '<doubao_tool_call>{"name":"bash","arguments":'
            '{"command":"ls"}}</doubao_tool_call>')})
        brief = '{"name":"bash","arguments":{"command":"ls"}}'
        chunks = tr.feed('SSE_REPLY_END', {
            'end_type': 1, 'msg_finish_attr': {'brief': brief}})
        self.assertEqual(chunks, [])
        self.assertEqual(tr.text, '')
        end = tr.finish()
        contents = ''.join(
            c['choices'][0]['delta'].get('content') or ''
            for c in end if c['choices'])
        self.assertEqual(contents, '')
        calls = [call for c in end if c['choices']
                 for call in (c['choices'][0]['delta'].get('tool_calls') or [])]
        self.assertEqual(calls[0]['function']['name'], 'bash')
        self.assertEqual(tr.finish_reason, 'tool_calls')

    def test_tools_legacy_json_stream_fallback(self) -> None:
        tr = chat.StreamTranslator('doubao/x', tool_names=['bash'])
        reply = ('{"tool_calls":[{"id":"call_1","type":"function",'
                 '"function":{"name":"bash","arguments":'
                 '"{\\"command\\":\\"ls\\"}"}}]}')
        emitted = ''
        for index in range(0, len(reply), 9):
            chunks = tr.feed('CHUNK_DELTA', {'text': reply[index:index + 9]})
            emitted += ''.join(
                c['choices'][0]['delta'].get('content') or ''
                for c in chunks if c['choices'])
        end = tr.finish()
        emitted += ''.join(
            c['choices'][0]['delta'].get('content') or ''
            for c in end if c['choices'])
        self.assertEqual(emitted, '')
        calls = [call for c in end if c['choices']
                 for call in (c['choices'][0]['delta'].get('tool_calls') or [])]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['id'], 'call_1')
        self.assertEqual(calls[0]['function']['name'], 'bash')
        self.assertEqual(tr.finish_reason, 'tool_calls')

    def test_tools_pretty_printed_legacy_json_stream_fallback(self) -> None:
        tr = chat.StreamTranslator('doubao/x', tool_names=['bash'])
        reply = ('{\n  "tool_calls": [\n    {"name": "bash", '
                 '"arguments": {"command": "ls"}}\n  ]\n}')
        emitted = ''
        for index in range(0, len(reply), 4):
            chunks = tr.feed('CHUNK_DELTA', {'text': reply[index:index + 4]})
            emitted += ''.join(
                c['choices'][0]['delta'].get('content') or ''
                for c in chunks if c['choices'])
        end = tr.finish()
        emitted += ''.join(
            c['choices'][0]['delta'].get('content') or ''
            for c in end if c['choices'])
        self.assertEqual(emitted, '')
        self.assertEqual(tr.tool_calls[0]['function']['name'], 'bash')
        self.assertEqual(tr.finish_reason, 'tool_calls')

    def test_tools_fenced_legacy_json_stream_and_nonstream_fallback(self) -> None:
        payload = (
            '```json\n{"tool_calls":[{"name":"bash",'
            '"arguments":{"command":"ls"}}]}\n```')
        stream_tr = chat.StreamTranslator('doubao/x', tool_names=['bash'])
        emitted = ''
        for index in range(0, len(payload), 5):
            chunks = stream_tr.feed(
                'CHUNK_DELTA', {'text': payload[index:index + 5]})
            emitted += ''.join(
                c['choices'][0]['delta'].get('content') or ''
                for c in chunks if c['choices'])
        end = stream_tr.finish()
        emitted += ''.join(
            c['choices'][0]['delta'].get('content') or ''
            for c in end if c['choices'])
        self.assertEqual(emitted, '')
        self.assertEqual(stream_tr.tool_calls[0]['function']['name'], 'bash')

        nonstream_tr = chat.StreamTranslator('doubao/x', tool_names=['bash'])
        nonstream_tr.feed('CHUNK_DELTA', {'text': '好的：\n' + payload})
        completion = nonstream_tr.completion()
        message = completion['choices'][0]['message']
        self.assertEqual(message['content'], '')
        self.assertEqual(message['tool_calls'][0]['function']['name'], 'bash')
        self.assertEqual(completion['choices'][0]['finish_reason'],
                         'tool_calls')

    def test_tools_budget_keeps_complete_prefix_calls(self) -> None:
        tr = chat.StreamTranslator('doubao/x', tool_names=['bash'],
                                   max_tokens=15)
        reply = (
            '<doubao_tool_call>{"name":"bash","arguments":'
            '{"command":"ls"}}</doubao_tool_call>'
            '<doubao_tool_call>{"name":"bash","arguments":'
            '{"command":"pwd"}}</doubao_tool_call>'
        )
        tr.feed('CHUNK_DELTA', {'text': reply})
        tr.feed('SSE_REPLY_END', {'end_type': 1})
        chunks = tr.finish()
        calls = [call for c in chunks if c['choices']
                 for call in (c['choices'][0]['delta'].get('tool_calls') or [])]
        self.assertEqual(len(calls), 1)
        self.assertEqual(json.loads(calls[0]['function']['arguments']),
                         {'command': 'ls'})
        self.assertEqual(tr.finish_reason, 'length')
        usage = tr.usage_dict()
        self.assertLessEqual(usage['completion_tokens'], 15)
        self.assertGreater(usage['completion_tokens'], 0)

    def test_tool_stream_filter_recognises_name_case_and_separators(self) -> None:
        calls = chat.parse_tool_calls(
            '<doubao_tool_call>{"name":"Workspace-Shell",'
            '"arguments":{"command":"ls"}}</doubao_tool_call>',
            ['workspace_shell'])
        self.assertEqual(calls[0]['function']['name'], 'workspace_shell')

    def test_max_tokens_budget_truncates_text_and_marks_length(self) -> None:
        tr = chat.StreamTranslator('doubao/x', max_tokens=5)
        chunks = tr.feed('CHUNK_DELTA', {'text': 'x' * 30})
        content = ''.join(
            c['choices'][0]['delta'].get('content') or ''
            for c in chunks if c['choices'])
        self.assertEqual(len(content), int(5 * C.CHARS_PER_TOKEN))
        tr.feed('SSE_REPLY_END', {'end_type': 1})
        tr.finish()
        self.assertEqual(tr.finish_reason, 'length')
        self.assertLessEqual(tr.usage_dict()['completion_tokens'], 5)

    def test_max_tokens_budget_drops_incomplete_tool_call(self) -> None:
        tr = chat.StreamTranslator('doubao/x', tool_names=['bash'],
                                   max_tokens=2)
        tr.feed('CHUNK_DELTA', {'text': (
            '<doubao_tool_call>{"name":"bash","arguments":'
            '{"command":"ls"}}</doubao_tool_call>')})
        tr.feed('SSE_REPLY_END', {'end_type': 1})
        tr.finish()
        self.assertEqual(tr.tool_calls, [])
        self.assertEqual(tr.finish_reason, 'length')

    def test_tool_stream_filter_passes_plain_text_immediately(self) -> None:
        stream_filter = chat.ToolStreamFilter(['bash'])
        self.assertEqual(stream_filter.feed('你好'), '你好')
        self.assertEqual(stream_filter.feed('，世界'), '，世界')
        self.assertEqual(stream_filter.flush(), '')
        self.assertEqual(stream_filter.calls, [])

    def test_inline_error_raises(self) -> None:
        tr = chat.StreamTranslator('doubao/x')
        with self.assertRaises(chat.StreamError):
            tr.feed('CHUNK_DELTA', {'error': {'message': '额度不足',
                                              'code': 'quota'}})

    def test_stream_error_event_is_mapped_to_rate_limited(self) -> None:
        """`STREAM_ERROR` 是豆包自己的错误事件，不能当未知事件跳过。"""
        tr = chat.StreamTranslator('doubao/x')
        with self.assertRaises(chat.StreamError) as ctx:
            tr.feed('STREAM_ERROR', {
                'error_code': 710022004, 'error_msg': 'rate limited',
                'extra': {'decision': '{}'}})
        self.assertEqual(ctx.exception.code, 'rate_limited')
        self.assertIn('rate limited', ctx.exception.message)

    def test_verify_decision_is_explained_in_the_error(self) -> None:
        """限流里 `type=verify` 是人机验证：告诉用户去客户端过验证，别只说限流。"""
        tr = chat.StreamTranslator('doubao/x')
        decision = json.dumps({
            'type': 'verify', 'verify_scene': 'doubao_message_web'})
        with self.assertRaises(chat.StreamError) as ctx:
            tr.feed('STREAM_ERROR', {
                'error_code': 710022004, 'error_msg': 'rate limited',
                'extra': {'decision': decision}})
        self.assertEqual(ctx.exception.code, 'rate_limited')
        self.assertIn('风控验证', ctx.exception.message)
        self.assertIn('doubao_message_web', ctx.exception.message)

    def test_end_type_3_without_body_raises_instead_of_empty_reply(self) -> None:
        tr = chat.StreamTranslator('doubao/x')
        with self.assertRaises(chat.StreamError) as ctx:
            tr.feed('SSE_REPLY_END', {'end_type': 3})
        self.assertEqual(ctx.exception.code, 'empty_response')


# ── 协议层 ──────────────────────────────────────────────────
class DoubaoClientTest(unittest.TestCase):
    def _account(self) -> dict:
        return {'uid': 'db_1', 'cookie': _COOKIE, 'deviceId': 'dev-1'}

    def test_iter_events_joins_multiline_data_and_skips_noise(self) -> None:
        response = _FakeResponse(
            b': comment\n\n'
            b'event: CHUNK_DELTA\ndata: {"text":"hi"}\n\n'
            b'event: STREAM_CHUNK\ndata: {"patch_op":\ndata: []}\n\n'
            b'event: X\ndata: [DONE]\n\n')

        async def collect():
            return [item async for item in client.iter_events(response)]

        events = asyncio.run(collect())
        self.assertEqual(events[0], ('CHUNK_DELTA', {'text': 'hi'}))
        self.assertEqual(events[1], ('STREAM_CHUNK', {'patch_op': []}))

    def test_open_chat_raises_401_for_json_login_error(self) -> None:
        def reply(request):
            return httpx.Response(200, json={'code': 1001, 'message': '未登录'})

        async def run():
            with mock.patch.object(config, 'http_client',
                                   lambda *a, **k: _client(reply)):
                await client.open_chat(self._account(), {})

        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(run())
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(ctx.exception.code, 'login_expired')

    def test_open_chat_recognises_the_real_login_expired_envelope(self) -> None:
        """真实登录过期是 HTTP 200 + `code=710012001`（2026-12-21 实测）。"""
        envelope = {'data': None, 'code': 710012001,
                    'msg': '登录已过期，请重新登录', 'message': 'login invalid',
                    'error': {'code': 710012001,
                              'message': '登录已过期，请重新登录'}}

        def reply(request):
            return httpx.Response(200, json=envelope)

        async def run():
            with mock.patch.object(config, 'http_client',
                                   lambda *a, **k: _client(reply)):
                await client.open_chat(self._account(), {})

        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(run())
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(ctx.exception.code, 'login_expired')
        self.assertIn('登录', ctx.exception.message)

    def test_business_code_does_not_leak_into_a_successful_chat(self) -> None:
        """`code=0` 的正常 SSE 不受新判定影响。"""
        def reply(request):
            return httpx.Response(
                200, headers={'content-type': 'text/event-stream'},
                content=_sse(('CHUNK_DELTA', {'text': 'ok'})))

        async def run():
            with mock.patch.object(config, 'http_client',
                                   lambda *a, **k: _client(reply)):
                response = await client.open_chat(self._account(), {})
                await response.aclose()

        asyncio.run(run())  # 不抛异常即可

    def test_open_chat_maps_429_and_5xx(self) -> None:
        async def run(status):
            def reply(request):
                return httpx.Response(status, json={'message': 'busy'})

            with mock.patch.object(config, 'http_client',
                                   lambda *a, **k: _client(reply)):
                await client.open_chat(self._account(), {})

        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(run(429))
        self.assertEqual(ctx.exception.status, 429)
        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(run(503))
        self.assertEqual(ctx.exception.status, 502)

    def test_open_chat_sends_device_query_and_headers(self) -> None:
        seen: dict = {}

        def reply(request):
            seen['url'] = request.url
            seen['headers'] = request.headers
            return httpx.Response(200, headers={'content-type': 'text/event-stream'},
                                  content=b'event: CHUNK_DELTA\ndata: {"text":"x"}\n\n')

        async def run():
            with mock.patch.object(config, 'http_client',
                                   lambda *a, **k: _client(reply)):
                response = await client.open_chat(self._account(), {'messages': []})
                await response.aclose()

        asyncio.run(run())
        query = dict(seen['url'].params)
        self.assertEqual(query['device_id'], 'dev-1')
        self.assertEqual(query['fp'], 'verify_dev-1')
        self.assertEqual(query['tea_uuid'], 'dev-1')
        self.assertEqual(query['aid'], C.QUERY['aid'])
        self.assertIn('web_tab_id', query)
        self.assertEqual(seen['headers']['cookie'], _COOKIE)

    def test_web_cookie_uses_browser_query_params(self) -> None:
        # 网页版 Cookie（aid=497858）不能带桌面端参数：上游会把它当成客户端
        # 会话，而它没有本地设备可连。
        seen: dict = {}

        def reply(request):
            seen['url'] = request.url
            return httpx.Response(200, headers={'content-type': 'text/event-stream'},
                                  content=b'event: CHUNK_DELTA\ndata: {"text":"x"}\n\n')

        account = {**self._account(), 'localAppId': C.WEB_LOCAL_APP_ID}

        async def run():
            with mock.patch.object(config, 'http_client',
                                   lambda *a, **k: _client(reply)):
                response = await client.open_chat(account, {'messages': []})
                await response.aclose()

        asyncio.run(run())
        query = dict(seen['url'].params)
        self.assertEqual(query['aid'], C.WEB_LOCAL_APP_ID)
        self.assertEqual(query['real_aid'], C.WEB_LOCAL_APP_ID)
        self.assertEqual(query['web_platform'], 'browser')
        self.assertEqual(query['doubao_device_platform'], 'web')
        self.assertNotIn('client_platform', query)
        self.assertNotIn('runtime_version', query)
        self.assertEqual(query['device_id'], 'dev-1')

    def test_checkin_parses_ok_and_already(self) -> None:
        def make(payload):
            def reply(request):
                return httpx.Response(200, json=payload)
            return reply

        async def run(payload):
            with mock.patch.object(config, 'http_client',
                                   lambda *a, **k: _client(make(payload))):
                return await client.checkin(self._account())

        ok = asyncio.run(run({'code': 0, 'data': {
            'checked_in': True, 'reward_amount': 30, 'continuous_days': 4}}))
        self.assertTrue(ok['ok'])
        self.assertFalse(ok['already'])
        self.assertEqual(ok['reward_amount'], 30)
        self.assertEqual(ok['days'], 4)
        # 没有 reward_type 时沿用旧口径（积分）。
        self.assertEqual(ok['reward'], '30 积分')

        # 真实 `daily_signin` 发的是 `quota_grant`（额度），不是积分。
        quota = asyncio.run(run({'code': 0, 'data': {
            'checked_in': True, 'reward_amount': 400,
            'reward_type': 'quota_grant', 'continuous_days': 1}}))
        self.assertEqual(quota['reward'], '400 额度')
        self.assertEqual(quota['reward_type'], 'quota_grant')

        already = asyncio.run(run({'code': 0, 'data': {'idempotent': True}}))
        self.assertTrue(already['already'])
        self.assertEqual(already['reward_amount'], 0)

    def test_checkin_campaign_not_found_is_no_campaign(self) -> None:
        def reply(request):
            return httpx.Response(200, json={'code': 2,
                                             'message': 'campaign not found'})

        async def run():
            with mock.patch.object(config, 'http_client',
                                   lambda *a, **k: _client(reply)):
                return await client.checkin(self._account())

        out = asyncio.run(run())
        self.assertFalse(out['ok'])
        self.assertEqual(out['code'], 'no_campaign')
        self.assertIn('没有每日签到活动', out['message'])

    def test_checkin_710010702_reconciles_already_checked_in(self) -> None:
        # 写接口回了系统错误，但回查面板发现今天其实已经签上了。
        detail = {'code': 0, 'data': {'tasks': [{
            'campaign_code': 'daily_signin', 'task_status': 1,
            'daily_checkin': {'checked_in_today': True, 'continuous_days': 5,
                              'reward': {'reward_amount': 200}},
        }]}}

        def reply(request):
            if 'v3/detail' in str(request.url):
                return httpx.Response(200, json=detail)
            return httpx.Response(200, json={'code': 710010702,
                                             'message': 'system error'})

        async def run():
            with mock.patch.object(config, 'http_client',
                                   lambda *a, **k: _client(reply)):
                return await client.checkin(self._account())

        out = asyncio.run(run())
        self.assertTrue(out['ok'])
        self.assertTrue(out['already'])
        self.assertEqual(out['days'], 5)
        self.assertTrue(out['status']['checked_in_today'])

    def test_checkin_recheck_login_expired_raises_401(self) -> None:
        """写接口回 710010702、回查却已登录失效：不能报「上游系统错误」。"""
        expired = {'code': 710012001, 'msg': '登录已过期，请重新登录',
                   'data': None}

        def reply(request):
            if 'v3/detail' in str(request.url):
                return httpx.Response(200, json=expired)
            return httpx.Response(200, json={'code': 710010702,
                                             'message': 'system error'})

        async def run():
            with mock.patch.object(config, 'http_client',
                                   lambda *a, **k: _client(reply)):
                return await client.checkin(self._account())

        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(run())
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(ctx.exception.code, 'login_expired')

    def test_checkin_710010702_is_not_reported_as_no_campaign(self) -> None:
        # 活动还在、今天还没签：如实报「上游系统错误」，而不是「没有活动」。
        detail = {'code': 0, 'data': {'tasks': [{
            'campaign_code': 'daily_signin', 'task_status': 1,
            'daily_checkin': {'checked_in_today': False, 'continuous_days': 0,
                              'reward': {'reward_amount': 200}},
        }]}}

        def reply(request):
            if 'v3/detail' in str(request.url):
                return httpx.Response(200, json=detail)
            return httpx.Response(200, json={'code': 710010702,
                                             'message': 'system error'})

        async def run():
            with mock.patch.object(config, 'http_client',
                                   lambda *a, **k: _client(reply)):
                return await client.checkin(self._account())

        out = asyncio.run(run())
        self.assertFalse(out['ok'])
        self.assertEqual(out['code'], 'upstream_error')
        self.assertEqual(out['upstream_code'], 710010702)
        self.assertIn('710010702', out['message'])
        self.assertFalse(out['status']['checked_in_today'])
        self.assertTrue(out['status']['available'])

    def test_checkin_status_parses_the_real_daily_signin_shape(self) -> None:
        """2026-12-21 真实账号的 `v3/detail` 形状（其余任务混在一起）。"""
        payload = {'code': 0, 'data': {'tasks': [
            {'campaign_code': 'c2b_guide', 'task_kind': 'c2b_guide',
             'task_status': 0},
            {'campaign_code': 'select_work_fields', 'task_kind': 'chat_activity',
             'task_status': 2},
            {'campaign_code': 'daily_signin', 'task_kind': 'daily_signin',
             'task_status': 1, 'daily_checkin': {
                 'checked_in_today': False, 'continuous_days': 0,
                 'last_checkin_date': '2026-12-17', 'total_days': 5,
                 'reward': {'reward_amount': 400, 'reward_type': 'quota_grant'}}},
        ]}}

        def reply(request):
            return httpx.Response(200, json=payload)

        async def run():
            with mock.patch.object(config, 'http_client',
                                   lambda *a, **k: _client(reply)):
                return await client.checkin_status(self._account())

        out = asyncio.run(run())
        self.assertTrue(out['known'])
        self.assertTrue(out['available'])
        self.assertFalse(out['checked_in_today'])
        self.assertEqual(out['continuous_days'], 0)
        self.assertEqual(out['total_days'], 5)
        self.assertEqual(out['reward_amount'], 400)
        self.assertEqual(out['reward_type'], 'quota_grant')
        self.assertFalse(out['login_expired'])

    def test_checkin_status_without_signin_task_is_known_empty(self) -> None:
        payload = {'code': 0, 'data': {'tasks': [
            {'campaign_code': 'c2b_guide', 'task_status': 0}]}}

        def reply(request):
            return httpx.Response(200, json=payload)

        async def run():
            with mock.patch.object(config, 'http_client',
                                   lambda *a, **k: _client(reply)):
                return await client.checkin_status(self._account())

        out = asyncio.run(run())
        self.assertTrue(out['known'])
        self.assertFalse(out['available'])
        self.assertIn('没有每日签到活动', out['message'])

    def test_quota_sums_window_limits_and_cleans_amounts(self) -> None:
        payload = {'code': 0, 'data': {
            'feature_group_name': 'root',
            'children': [{
                'feature_group_name': '活动额度',
                'window_limits': [
                    {'total_amount': '1,000', 'used_amount': '250',
                     'used_percent': 25, 'end_time': 1800000000},
                    {'total_amount': '¥500.5', 'used_amount': '0.5',
                     'used_percent': 0.1, 'end_time': 1800000001},
                ],
            }],
        }}

        def reply(request):
            return httpx.Response(200, json=payload)

        async def run():
            with mock.patch.object(config, 'http_client',
                                   lambda *a, **k: _client(reply)):
                return await client.quota(self._account())

        out = asyncio.run(run())
        self.assertAlmostEqual(out['total'], 1500.5, places=4)
        self.assertAlmostEqual(out['used'], 250.5, places=4)
        self.assertAlmostEqual(out['remaining'], 1250.0, places=4)
        self.assertEqual(len(out['groups']), 2)
        self.assertEqual(out['groups'][0]['name'], '活动额度')

    def test_quota_normalizes_millisecond_end_time(self) -> None:
        """上游 `end_time` 是毫秒；组里必须换成秒，否则倒计时会显示两千万天。"""
        end_ms = 1800000000000
        payload = {'code': 0, 'data': {
            'feature_group_name': '活动额度',
            'window_limits': [{'total_amount': '1,000', 'used_amount': '250',
                               'used_percent': 25, 'end_time': end_ms}],
        }}

        def reply(request):
            return httpx.Response(200, json=payload)

        async def run():
            with mock.patch.object(config, 'http_client',
                                   lambda *a, **k: _client(reply)):
                return await client.quota(self._account())

        out = asyncio.run(run())
        self.assertEqual(out['groups'][0]['end_time'], end_ms // 1000)

    def test_quota_empty_payload_is_zeroed(self) -> None:
        def reply(request):
            return httpx.Response(200, json={'code': 0, 'data': {}})

        async def run():
            with mock.patch.object(config, 'http_client',
                                   lambda *a, **k: _client(reply)):
                return await client.quota(self._account())

        out = asyncio.run(run())
        self.assertEqual(out['total'], 0.0)
        self.assertEqual(out['percent'], 0.0)

    def test_quota_login_expired_is_401_not_zero(self) -> None:
        """HTTP 200 + `code=710012001` 必须报登录失效。

        旧实现只看 HTTP 状态，把过期账号算成「额度 0」，面板上看不出区别，
        也不会触发换号——这是最容易被误当成「额度用完了」的静默故障。
        """
        envelope = {'data': None, 'code': 710012001,
                    'msg': '登录已过期，请重新登录', 'message': 'login invalid'}

        def reply(request):
            return httpx.Response(200, json=envelope)

        async def run():
            with mock.patch.object(config, 'http_client',
                                   lambda *a, **k: _client(reply)):
                await client.quota(self._account())

        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(run())
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(ctx.exception.code, 'login_expired')

    def test_quota_other_business_code_is_an_upstream_error(self) -> None:
        """非登录类业务码不能当「额度 0」，也不该判成 Cookie 失效。"""
        def reply(request):
            return httpx.Response(200, json={'code': 500001, 'msg': '系统繁忙',
                                             'data': None})

        async def run():
            with mock.patch.object(config, 'http_client',
                                   lambda *a, **k: _client(reply)):
                await client.quota(self._account())

        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(run())
        self.assertEqual(ctx.exception.status, 502)
        self.assertEqual(ctx.exception.code, 'upstream_error')

    def test_probe_reads_is_login_from_account_settings(self) -> None:
        """探活走 `/samantha/user/setting/get`：`is_login` 是直接答案。

        2026-12-21 实测两种 Cookie 都回 HTTP 200 + `code=0`，区别只在
        `data.is_login`——只看状态码根本发现不了失效账号。
        """
        def reply(request):
            self.assertIn('/samantha/user/setting/get', str(request.url))
            return httpx.Response(200, json={'code': 0, 'data': {'is_login': True}})

        async def run():
            with mock.patch.object(config, 'http_client',
                                   lambda *a, **k: _client(reply)):
                return await client.probe(self._account())

        self.assertEqual(asyncio.run(run())['state'], 'ok')

    def test_probe_reports_invalid_when_is_login_is_false(self) -> None:
        def reply(request):
            return httpx.Response(200, json={'code': 0,
                                             'data': {'is_login': False}})

        async def run():
            with mock.patch.object(config, 'http_client',
                                   lambda *a, **k: _client(reply)):
                return await client.probe(self._account())

        out = asyncio.run(run())
        self.assertEqual(out['state'], 'invalid')
        self.assertTrue(out['message'])

    def test_probe_without_is_login_and_with_data_is_unknown(self) -> None:
        """结构换了（有 data 却没有 `is_login`）不能凭「没报错」当健康。"""
        def reply(request):
            return httpx.Response(200, json={'code': 0, 'data': {'lang': 'zh'}})

        async def run():
            with mock.patch.object(config, 'http_client',
                                   lambda *a, **k: _client(reply)):
                return await client.probe(self._account())

        self.assertEqual(asyncio.run(run())['state'], 'unknown')

    def test_probe_reports_invalid_for_business_login_expiry(self) -> None:
        envelope = {'data': None, 'code': 710012001,
                    'msg': '登录已过期，请重新登录'}

        def reply(request):
            return httpx.Response(200, json=envelope)

        async def run():
            with mock.patch.object(config, 'http_client',
                                   lambda *a, **k: _client(reply)):
                return await client.probe(self._account())

        out = asyncio.run(run())
        self.assertEqual(out['state'], 'invalid')
        self.assertIn('登录', out['message'])

    def test_probe_unknown_business_code_is_not_ok(self) -> None:
        """业务码非 0 时不能报 ok——否则面板会把抖动的上游当成健康账号。"""
        def reply(request):
            return httpx.Response(200, json={'code': 500001, 'msg': '系统繁忙'})

        async def run():
            with mock.patch.object(config, 'http_client',
                                   lambda *a, **k: _client(reply)):
                return await client.probe(self._account())

        out = asyncio.run(run())
        self.assertEqual(out['state'], 'unknown')

    def test_account_info_returns_session_app_id_and_profile(self) -> None:
        """Passport 资料接口：`app_id` 是会话归属，`name` 用来回填昵称。"""
        payload = {
            'message': 'success',
            'data': {'app_id': 1044603, 'user_id_str': '1607956949108364',
                     'name': 'A柒', 'screen_name': 'A柒', 'email': '',
                     'mobile': '133******41',
                     'avatar_url': 'https://p3-passport.example/a.png'},
        }

        def reply(request):
            self.assertIn('/passport/account/info/v2/', str(request.url))
            self.assertIn('account_sdk_source=web', str(request.url))
            return httpx.Response(200, json=payload)

        async def run():
            with mock.patch.object(config, 'http_client',
                                   lambda *a, **k: _client(reply)):
                return await client.account_info(self._account())

        out = asyncio.run(run())
        self.assertEqual(out['state'], 'ok')
        self.assertEqual(out['app_id'], '1044603')
        self.assertEqual(out['name'], 'A柒')
        self.assertEqual(out['uid'], '1607956949108364')

    def test_account_info_error_code_13_is_invalid(self) -> None:
        """失效也是 HTTP 200，只能读 `data.error_code`（2026-12-21 实测形状）。"""
        payload = {'message': 'error',
                   'data': {'description': '会话过期，请重新登录',
                            'error_code': 13, 'name': 'account_info_error',
                            'session_key': '', 'user_id': 0}}

        def reply(request):
            return httpx.Response(200, json=payload)

        async def run():
            with mock.patch.object(config, 'http_client',
                                   lambda *a, **k: _client(reply)):
                return await client.account_info(self._account())

        out = asyncio.run(run())
        self.assertEqual(out['state'], 'invalid')
        self.assertIn('会话过期', out['message'])

    def test_account_info_without_data_is_unknown(self) -> None:
        def reply(request):
            return httpx.Response(200, json={'message': 'success', 'data': {}})

        async def run():
            with mock.patch.object(config, 'http_client',
                                   lambda *a, **k: _client(reply)):
                return await client.account_info(self._account())

        self.assertEqual(asyncio.run(run())['state'], 'unknown')

    def test_checkin_raises_401_for_business_login_expiry(self) -> None:
        envelope = {'data': None, 'code': 710012001,
                    'msg': '登录已过期，请重新登录'}

        def reply(request):
            return httpx.Response(200, json=envelope)

        async def run():
            with mock.patch.object(config, 'http_client',
                                   lambda *a, **k: _client(reply)):
                return await client.checkin(self._account())

        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(run())
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(ctx.exception.code, 'login_expired')

    def test_checkin_status_marks_login_expiry_separately(self) -> None:
        """回查面板遇到登录过期时不能落成「没有活动」。"""
        envelope = {'data': None, 'code': 710012001,
                    'msg': '登录已过期，请重新登录'}

        def reply(request):
            return httpx.Response(200, json=envelope)

        async def run():
            with mock.patch.object(config, 'http_client',
                                   lambda *a, **k: _client(reply)):
                return await client.checkin_status(self._account())

        out = asyncio.run(run())
        self.assertFalse(out['known'], '登录过期不是「没有活动」')
        self.assertTrue(out['login_expired'])
        self.assertIn('登录', out['message'])


# ── 适配器 ──────────────────────────────────────────────────
class DoubaoAdapterTest(unittest.TestCase):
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
        self.adapter = DoubaoAdapter()

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db

    def _seed(self, **overrides) -> dict:
        uid = str(overrides.pop('uid', 'db_1'))
        data = {'uid': uid, 'cookie': overrides.pop('cookie', _COOKIE)}
        data.update(overrides)
        store.save_account(data)
        return data

    # ── 导入 / 探活 ───────────────────────────────────────
    def test_import_account_derives_uid_and_hides_cookie(self) -> None:
        public = self.adapter.import_account({'cookie': _COOKIE})
        self.assertTrue(public['uid'].startswith('db_'))
        self.assertTrue(public['has_token'])
        self.assertEqual(store.read_account(public['uid'])['cookie'], _COOKIE)
        self.assertEqual(public['cookie_summary']['sessionid_tail'], 'def456')
        # 设备字段默认带桌面端 app id。
        self.assertEqual(store.read_account(public['uid'])['localAppId'],
                         C.DEFAULT_LOCAL_APP_ID)

    def test_import_from_web_login_defaults_to_web_app_id(self) -> None:
        """`source='web'` 没带 `localAppId` 时按网页会话（497858），不能签到。

        网页登录 / 浏览器读到的 Cookie 是网页会话；落成桌面默认值会让它去调
        签到接口（710010702，还可能吞掉当天额度）。
        """
        public = self.adapter.import_account(
            {'cookie': _COOKIE, 'source': 'web'})
        self.assertEqual(public['local_app_id'], C.WEB_LOCAL_APP_ID)
        self.assertFalse(self.adapter.checkin_eligible(public))
        # 显式给的 `localAppId`（登录模块探到的 Passport `app_id`）优先。
        explicit = self.adapter.import_account(
            {'cookie': 'sessionid=another-session; sid_tt=2',
             'source': 'web', 'localAppId': C.DEFAULT_LOCAL_APP_ID})
        self.assertEqual(explicit['local_app_id'], C.DEFAULT_LOCAL_APP_ID)
        self.assertTrue(self.adapter.checkin_eligible(explicit))

    def test_import_rejects_cookie_without_login_state(self) -> None:
        with self.assertRaises(PlatformError) as ctx:
            self.adapter.import_account({'cookie': 'foo=1; bar=2'})
        self.assertEqual(ctx.exception.status, 400)
        with self.assertRaises(PlatformError):
            self.adapter.import_account({'nickname': 'x'})

    def test_refresh_account_records_probe_state(self) -> None:
        self._seed()

        async def fake_probe(account, **kwargs):
            return {'state': 'ok', 'message': ''}

        async def fake_info(account, **kwargs):
            return {'state': 'unknown', 'message': ''}

        with mock.patch.object(client, 'probe', new=fake_probe), \
                mock.patch.object(client, 'account_info', new=fake_info):
            public = asyncio.run(self.adapter.refresh_account('db_1'))
        self.assertEqual(public['login_state'], '正常')

    def test_refresh_account_fills_profile_and_fixes_web_session(self) -> None:
        """探活后顺手回填昵称、纠正判错归属的会话（网页 Cookie 不能自动签到）。"""
        self._seed(localAppId=C.DEFAULT_LOCAL_APP_ID)

        async def fake_probe(account, **kwargs):
            return {'state': 'ok', 'message': ''}

        async def fake_info(account, **kwargs):
            return {'state': 'ok', 'app_id': C.WEB_LOCAL_APP_ID,
                    'name': 'A柒', 'email': 'a@b.c'}

        with mock.patch.object(client, 'probe', new=fake_probe), \
                mock.patch.object(client, 'account_info', new=fake_info):
            public = asyncio.run(self.adapter.refresh_account('db_1'))
        self.assertEqual(public['nickname'], 'A柒')
        self.assertEqual(public['email'], 'a@b.c')
        self.assertEqual(public['local_app_id'], C.WEB_LOCAL_APP_ID)
        self.assertFalse(self.adapter.checkin_eligible(public))

    def test_refresh_account_keeps_desktop_aid_between_known_values(self) -> None:
        """两个桌面 aid（582478 / 1044603）之间不该来回改号。"""
        self._seed(localAppId='582478')

        async def fake_probe(account, **kwargs):
            return {'state': 'ok', 'message': ''}

        async def fake_info(account, **kwargs):
            return {'state': 'ok', 'app_id': C.DEFAULT_LOCAL_APP_ID,
                    'name': 'A柒'}

        with mock.patch.object(client, 'probe', new=fake_probe), \
                mock.patch.object(client, 'account_info', new=fake_info):
            public = asyncio.run(self.adapter.refresh_account('db_1'))
        self.assertEqual(public['local_app_id'], '582478')
        self.assertTrue(self.adapter.checkin_eligible(public))

    def test_refresh_account_raises_401_when_cookie_invalid(self) -> None:
        self._seed()

        async def fake_probe(account, **kwargs):
            return {'state': 'invalid', 'message': 'Cookie 无效'}

        async def fake_info(account, **kwargs):
            raise AssertionError('登录已失效时不该再查资料')

        with mock.patch.object(client, 'probe', new=fake_probe), \
                mock.patch.object(client, 'account_info', new=fake_info):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter.refresh_account('db_1'))
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(store.read_account('db_1')['loginState'], '登录已失效')

    # ── 网页登录 ──────────────────────────────────────────
    def test_web_login_records_session_app_id_and_profile(self) -> None:
        """网页登录：校验 Cookie、按 Passport 的 app_id 写归属、回填昵称。"""
        started = self.adapter.login_start(realm='cn', mode='qr')
        login_id = started['login_id']
        self.assertEqual(started['url'], C.LOGIN_URL)
        self.assertEqual(started['status'], 'pending')

        seen: list[dict] = []

        async def fake_info(account, **kwargs):
            seen.append(account)
            return {'state': 'ok', 'app_id': '497858', 'name': 'A柒',
                    'email': ''}

        with mock.patch.object(client, 'account_info', new=fake_info):
            out = self.adapter.login_submit_callback(login_id, _COOKIE)
        self.assertEqual(out['status'], 'success')
        self.assertEqual(seen[0]['cookie'], _COOKIE)
        account = out['account']
        self.assertEqual(account['local_app_id'], C.WEB_LOCAL_APP_ID)
        self.assertEqual(account['nickname'], 'A柒')
        self.assertEqual(account['source'], 'web')
        self.assertFalse(self.adapter.checkin_eligible(account))
        self.assertEqual(self.adapter.login_poll(login_id)['status'], 'success')
        self.assertTrue(self.adapter.login_cancel(login_id))

    def test_web_login_rejects_expired_cookie(self) -> None:
        started = self.adapter.login_start()
        login_id = started['login_id']

        async def fake_info(account, **kwargs):
            return {'state': 'invalid', 'message': '会话过期，请重新登录'}

        with mock.patch.object(client, 'account_info', new=fake_info):
            with self.assertRaises(PlatformError) as ctx:
                self.adapter.login_submit_callback(
                    login_id, 'sessionid=dead; sid_tt=dead')
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(ctx.exception.code, 'login_invalid_cookie')
        self.assertEqual(self.adapter.login_poll(login_id)['status'], 'error')
        self.adapter.login_cancel(login_id)

    def test_web_login_falls_back_to_probe_when_account_info_unknown(self) -> None:
        started = self.adapter.login_start()
        login_id = started['login_id']

        async def fake_info(account, **kwargs):
            return {'state': 'unknown', 'message': '连接失败'}

        async def fake_probe(account, **kwargs):
            return {'state': 'ok', 'message': ''}

        with mock.patch.object(client, 'account_info', new=fake_info), \
                mock.patch.object(client, 'probe', new=fake_probe):
            out = self.adapter.login_submit_callback(login_id, _COOKIE)
        self.assertEqual(out['status'], 'success')
        # 没探到 app_id 时按网页会话兜底。
        self.assertEqual(out['account']['local_app_id'], C.WEB_LOCAL_APP_ID)
        self.adapter.login_cancel(login_id)

    def test_web_login_rejects_paste_without_login_fields(self) -> None:
        started = self.adapter.login_start()
        login_id = started['login_id']
        with self.assertRaises(PlatformError) as ctx:
            self.adapter.login_submit_callback(login_id, 'foo=1; bar=2')
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(ctx.exception.code, 'login_no_credential')
        self.adapter.login_cancel(login_id)

    # ── 模型目录 ──────────────────────────────────────────
    def test_list_models_is_offline_and_prefixed(self) -> None:
        models = asyncio.run(self.adapter.list_models())
        ids = {m['id'] for m in models}
        self.assertIn('doubao/deepseek-v4-flash', ids)
        self.assertIn('doubao/glm-5.3', ids, '补齐思考档位后 GLM 可以正常调用')
        self.assertTrue(all(m['realm'] == 'cn' for m in models))
        self.assertTrue(all(m['attachment'] is False for m in models))
        self.assertTrue(all(m['tool_call'] is True for m in models))
        self.assertIn('doubao/auto', self.adapter.cached_model_ids())
        self.assertEqual(catalog.default_models()[0]['id'], 'auto')

    def test_list_models_exposes_credit_ratio(self) -> None:
        models = asyncio.run(self.adapter.list_models())
        by_id = {m['id']: m for m in models}
        self.assertAlmostEqual(by_id['doubao/kimi-k3']['credit_ratio'], 1.48)
        self.assertAlmostEqual(
            by_id['doubao/deepseek-v4-pro']['credit_ratio'], 0.46)
        # 0 = 明确免费，必须保留成数字，不能变成 None。
        self.assertEqual(by_id['doubao/auto']['credit_ratio'], 0.0)
        self.assertTrue(
            all(isinstance(m['credit_ratio'], float) for m in models))

    def test_list_models_exposes_reasoning_efforts(self) -> None:
        """档位元数据要出现在 `/v1/models`，否则调用方只能传数字还得猜。"""
        models = asyncio.run(self.adapter.list_models())
        by_id = {m['id']: m for m in models}
        glm = by_id['doubao/glm-5.4']
        # GLM 只有 3 / 5 / 7，默认 5；对外是字符串数组（OpenAI 风格的档位名）。
        self.assertEqual(glm['reasoning_efforts'], ['3', '5', '7'])
        self.assertEqual(glm['reasoning_supported_efforts'], ['3', '5', '7'])
        self.assertEqual(glm['reasoning_default_effort'], '5')
        # 聊天测试台读 `efforts`，与上面同源。
        self.assertEqual(glm['efforts'], ['3', '5', '7'])
        deepseek = by_id['doubao/deepseek-v4-flash']
        self.assertEqual(deepseek['reasoning_efforts'],
                         ['3', '4', '5', '6', '7'])
        self.assertEqual(by_id['doubao/auto']['reasoning_default_effort'], '8')
        # 每个模型都得有，不能只有一部分模型能选档位。
        self.assertTrue(all(m['reasoning_efforts'] for m in models))
        self.assertTrue(all(m['reasoning_default_effort'] for m in models))

    def test_catalog_preserves_effort_metadata(self) -> None:
        """`normalize()` 不能把档位丢掉：请求体校验靠的就是它。"""
        models = catalog.normalize([
            {'id': 'x', 'reasoning_efforts': ['3', '5'],
             'reasoning_default_effort': '5'},
            {'id': 'y', 'reasoning_levels': (3, 4, 5),
             'reasoning_effort': '4'},
        ])
        by_id = {m['id']: m for m in models}
        self.assertEqual(by_id['x']['reasoning_efforts'], ['3', '5'])
        self.assertEqual(by_id['x']['reasoning_default_effort'], '5')
        # 只有整数元组时也要派生出字符串数组。
        self.assertEqual(by_id['y']['reasoning_efforts'], ['3', '4', '5'])
        self.assertEqual(by_id['y']['reasoning_default_effort'], '4')
        # 归一后的条目直接交给 normalize_effort 也要按模型校验。
        self.assertEqual(by_id['x']['reasoning_levels'], (3, 5))
        self.assertEqual(chat.normalize_effort('4', by_id['x']), '5')
        self.assertEqual(chat.normalize_effort('high', by_id['y']), '5')

    def test_catalog_ratio_zero_is_free_not_unknown(self) -> None:
        models = catalog.normalize([
            {'id': 'free', 'ratio': 0},
            {'id': 'paid', 'credit_ratio': '0.5'},
            {'id': 'unknown'},
        ])
        by_id = {m['id']: m for m in models}
        self.assertEqual(by_id['free']['ratio'], 0.0)
        self.assertAlmostEqual(by_id['paid']['ratio'], 0.5)
        self.assertIsNone(by_id['unknown']['ratio'])

    def test_upstream_model_translates_alias_and_passthrough(self) -> None:
        self.assertEqual(self.adapter.upstream_model('doubao'),
                         'person-deepseek-v4-1-flash-261017')
        self.assertEqual(self.adapter.upstream_model('glm-5.3'),
                         'person-glm-5-3-261111')
        self.assertEqual(self.adapter.upstream_model('vendor-custom-key-9000'),
                         'vendor-custom-key-9000', '目录外的 key 原样透传')

    # ── 从本机客户端导入 ──────────────────────────────────
    def test_desktop_import_merges_hosts_into_one_account(self) -> None:
        """同一份登录态散在 `.doubao.com` 与 `www.doubao.com`，要合并成一条。

        按 host 分组会把桌面端导成两个账号（一个只有 sessionid、一个只有
        `s_v_web_id`），号池里立刻多一条废号。
        """
        from server.platforms import chromium
        from server.platforms.doubao import desktop

        rows = [
            ('.doubao.com', 'sessionid', b'', 'sid-abc'),
            ('.doubao.com', 'sid_tt', b'', 'sid-abc'),
            ('.doubao.com', 'ttwid', b'', 'tt-1'),
            ('www.doubao.com', 's_v_web_id', b'', 'verify_1'),
            # 别的域不该进来。
            ('.feishu.cn', 'session', b'', 'nope'),
        ]
        with mock.patch.object(desktop, 'profile_dirs',
                               return_value=[Path('x')]), \
                mock.patch.object(chromium, 'cookie_db',
                                  return_value=Path('x/Cookies')), \
                mock.patch.object(chromium, 'read_error', return_value=''), \
                mock.patch.object(chromium, 'master_key', return_value=None), \
                mock.patch.object(chromium, 'cookie_rows', return_value=rows):
            entries, error = desktop.read_accounts()
        self.assertEqual(error, '')
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry['source'], 'desktop')
        self.assertEqual(entry['localAppId'], C.DEFAULT_LOCAL_APP_ID)
        jar = store.parse_cookie(entry['cookie'])
        self.assertEqual(jar['sessionid'], 'sid-abc')
        self.assertEqual(jar['s_v_web_id'], 'verify_1')
        self.assertNotIn('session', jar)

    def test_desktop_import_ignores_device_fingerprint_only(self) -> None:
        """只有 `ttwid` / `s_v_web_id` 不算登录态——打开过客户端但没登录也会写。"""
        from server.platforms import chromium
        from server.platforms.doubao import desktop

        rows = [
            ('.doubao.com', 'ttwid', b'', 'tt-1'),
            ('www.doubao.com', 's_v_web_id', b'', 'verify_1'),
        ]
        with mock.patch.object(desktop, 'profile_dirs',
                               return_value=[Path('x')]), \
                mock.patch.object(chromium, 'cookie_db',
                                  return_value=Path('x/Cookies')), \
                mock.patch.object(chromium, 'read_error', return_value=''), \
                mock.patch.object(chromium, 'master_key', return_value=None), \
                mock.patch.object(chromium, 'cookie_rows', return_value=rows):
            entries, error = desktop.read_accounts()
        self.assertEqual(entries, [])
        # 读得到、只是没登录：不该报「请退出客户端」。
        self.assertEqual(error, '')

    def test_desktop_import_reports_locked_cookie_db(self) -> None:
        """客户端开着时库被独占：要回报「先退出客户端」，而不是「没有登录」。

        2026-12-21 实测：豆包客户端运行时 `CreateFileW` 直接
        `ERROR_SHARING_VIOLATION`，共享位救不了——面板必须给出可执行的提示。
        """
        from server.platforms import chromium
        from server.platforms.doubao import desktop

        locked = 'Cookie 库正被客户端独占，请先完全退出客户端（含托盘图标）再点导入'
        with mock.patch.object(desktop, 'profile_dirs',
                               return_value=[Path('x')]), \
                mock.patch.object(chromium, 'cookie_db',
                                  return_value=Path('x/Cookies')), \
                mock.patch.object(chromium, 'read_error', return_value=locked):
            entries, error = desktop.read_accounts()
        self.assertEqual(entries, [])
        self.assertEqual(error, locked)

    def test_desktop_import_decrypts_v10_rows(self) -> None:
        """`encrypted_value` 要按 `v10` 解开，并剥掉 Chromium >= 130 的域哈希。"""
        import hashlib
        from server.platforms import chromium
        from server.platforms.doubao import desktop

        host = '.doubao.com'
        plain = hashlib.sha256(host.encode()).digest() + b'sid-from-v10'
        rows = [(host, 'sessionid', b'v10' + b'\x00' * 12 + b'\x00' * 16, '')]
        with mock.patch.object(desktop, 'profile_dirs',
                               return_value=[Path('x')]), \
                mock.patch.object(chromium, 'cookie_db',
                                  return_value=Path('x/Cookies')), \
                mock.patch.object(chromium, 'read_error', return_value=''), \
                mock.patch.object(chromium, 'master_key',
                                  return_value=b'k' * 32), \
                mock.patch.object(chromium, 'cookie_rows', return_value=rows), \
                mock.patch.object(chromium._os_crypt, 'aes_gcm_decrypt',
                                  return_value=plain):
            entries, _ = desktop.read_accounts()
        self.assertEqual(len(entries), 1)
        self.assertEqual(store.parse_cookie(entries[0]['cookie'])['sessionid'],
                         'sid-from-v10')

    def test_import_from_desktop_reports_sources_and_accounts(self) -> None:
        """适配器把桌面端导入装配成与手工导入一致的返回结构。"""
        from server.platforms.doubao import desktop

        with mock.patch.object(desktop, 'read_accounts',
                               return_value=([{'cookie': _COOKIE,
                                               'source': 'desktop',
                                               'localAppId': C.DEFAULT_LOCAL_APP_ID}],
                                             '')), \
                mock.patch.object(desktop, 'storage_paths',
                                  return_value=[{'path': 'x', 'user': 'Default'}]):
            out = self.adapter.import_from_desktop()
        self.assertEqual(out['platform'], 'doubao')
        self.assertEqual(out['sources'], [{'path': 'x', 'user': 'Default'}])
        self.assertEqual(out['failed'], [])
        self.assertEqual(out['message'], '')
        self.assertEqual(len(out['imported']), 1)
        account = out['imported'][0]
        self.assertEqual(account['source'], 'desktop')
        self.assertEqual(account['local_app_id'], C.DEFAULT_LOCAL_APP_ID)
        # 桌面会话可以自动签到。
        self.assertTrue(self.adapter.checkin_eligible(account))

    def test_import_from_desktop_surfaces_lock_message(self) -> None:
        """库被锁住时把原因透传给面板（与「没有登录态」区分开）。"""
        from server.platforms.doubao import desktop

        with mock.patch.object(desktop, 'read_accounts',
                               return_value=([], '请先退出客户端')), \
                mock.patch.object(desktop, 'storage_paths', return_value=[]):
            out = self.adapter.import_from_desktop()
        self.assertEqual(out['imported'], [])
        self.assertEqual(out['message'], '请先退出客户端')

    def test_import_from_desktop_is_offline_and_never_raises(self) -> None:
        """读不到 / 解不开只是空列表；一条坏凭据也只进 `failed`。"""
        from server.platforms.doubao import desktop

        with mock.patch.object(desktop, 'read_accounts', return_value=([], '')), \
                mock.patch.object(desktop, 'storage_paths', return_value=[]):
            out = self.adapter.import_from_desktop()
        self.assertEqual(out['imported'], [])
        self.assertEqual(out['failed'], [])

        bad = [{'cookie': 'foo=1; bar=2', 'source': 'desktop'}]
        with mock.patch.object(desktop, 'read_accounts',
                               return_value=(bad, '')), \
                mock.patch.object(desktop, 'storage_paths', return_value=[]):
            out = self.adapter.import_from_desktop()
        self.assertEqual(out['imported'], [])
        self.assertEqual(len(out['failed']), 1)
        self.assertEqual(out['failed'][0]['code'], 'invalid_account')

    def test_local_import_spec_declares_dpapi_master_key(self) -> None:
        """manifest 清单：Cookie 库 + `Local State`（不上传）+ dpapi 段。"""
        spec = self.adapter.local_import_spec()
        names = {item['name'] for item in spec['files']}
        # `Cookies` 有多处候选（Default / Profile * / aha 内嵌 profile ×
        # 新旧布局），`Local State` 只用来解 DPAPI 主密钥，`send: False` 不上传。
        self.assertIn('Cookies', names)
        self.assertIn('Local State', names)
        paths = [item['path'] for item in spec['files']
                 if item['name'] == 'Cookies']
        self.assertTrue(any('aha/users/*/profile_*' in p for p in paths),
                        paths)
        state = next(i for i in spec['files'] if i['name'] == 'Local State')
        self.assertFalse(state['send'])
        # 客户端从 Local State 里解出 32 字节主密钥，以 master-key 发上来。
        self.assertTrue(spec['dpapi'])
        self.assertEqual(spec['dpapi'][0]['file'], 'Local State')
        self.assertEqual(spec['dpapi'][0]['key_path'], 'os_crypt.encrypted_key')
        self.assertEqual(spec['dpapi'][0]['out'], 'master-key')

    def test_desktop_profile_dirs_include_aha_profiles(self) -> None:
        """新版客户端把内嵌 WebView profile 放在 `aha/users/<hash>/profile_*`。"""
        from server.platforms.doubao import desktop

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for rel in ('Default/Network/Cookies',
                        'Profile 2/Network/Cookies',
                        'aha/users/588b77/profile_explorer/Network/Cookies',
                        'aha/users/588b77/profile_ai_explorer/Network/Cookies'):
                path = base / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b'db')
            names = {p.relative_to(base).as_posix()
                     for p in desktop.profile_dirs(base)}
        self.assertEqual(names, {
            'Default', 'Profile 2',
            'aha/users/588b77/profile_explorer',
            'aha/users/588b77/profile_ai_explorer',
        })

    def test_desktop_import_collects_all_profiles(self) -> None:
        """不能读到第一份带 sessionid 的库就停：旧 `Default` 可能是过期会话。"""
        from server.platforms import chromium
        from server.platforms.doubao import desktop

        by_profile = {
            Path('old'): [('.doubao.com', 'sessionid', b'', 'sid-old')],
            Path('active'): [('.doubao.com', 'sessionid', b'', 'sid-new')],
            # 与 old 相同的登录态要按指纹去重。
            Path('dup'): [('.doubao.com', 'sessionid', b'', 'sid-old')],
        }

        def rows_for(db: Path, *_args, **_kwargs):
            return by_profile.get(db.parent, [])

        with mock.patch.object(desktop, 'profile_dirs',
                               return_value=list(by_profile)), \
                mock.patch.object(chromium, 'cookie_db',
                                  side_effect=lambda p: p / 'Cookies'), \
                mock.patch.object(chromium, 'read_error', return_value=''), \
                mock.patch.object(chromium, 'master_key', return_value=None), \
                mock.patch.object(chromium, 'cookie_rows',
                                  side_effect=rows_for):
            entries, error = desktop.read_accounts()
        self.assertEqual(error, '')
        self.assertEqual(len(entries), 2)
        sessions = {store.parse_cookie(e['cookie'])['sessionid']
                    for e in entries}
        self.assertEqual(sessions, {'sid-old', 'sid-new'})

    def test_read_bundle_returns_all_candidates(self) -> None:
        """上传多份 Cookie 库时收齐候选（去重），不再取到第一份就停。"""
        import base64
        from server.platforms.doubao import desktop

        rows = [
            [('.doubao.com', 'sessionid', b'', 'sid-old')],
            [('.doubao.com', 'sessionid', b'', 'sid-new')],
            [('.doubao.com', 'sessionid', b'', 'sid-old')],
        ]
        files = [
            {'name': 'Cookies', 'data': base64.b64encode(b'db-1').decode()},
            {'name': 'Cookies', 'data': base64.b64encode(b'db-2').decode()},
            {'name': 'Cookies', 'data': base64.b64encode(b'db-3').decode()},
            {'name': 'master-key',
             'data': base64.b64encode(b'k' * 32).decode()},
        ]
        with mock.patch.object(desktop, '_rows_from_bytes',
                               side_effect=rows):
            entries = desktop.read_bundle(files)
        self.assertEqual(len(entries), 2)
        sessions = {store.parse_cookie(e['cookie'])['sessionid']
                    for e in entries}
        self.assertEqual(sessions, {'sid-old', 'sid-new'})

    def test_read_bundle_decrypts_with_uploaded_master_key(self) -> None:
        """登录器上传 Cookie 库 + DPAPI 解出的主密钥，服务端解出登录态。"""
        import base64
        import hashlib
        from server.platforms import chromium
        from server.platforms.doubao import desktop

        host = '.doubao.com'
        plain = hashlib.sha256(host.encode()).digest() + b'sid-bundle'
        rows = [(host, 'sessionid', b'v10' + b'\x00' * 28, '')]
        files = [
            {'name': 'Cookies', 'data': base64.b64encode(b'cookie-db').decode()},
            {'name': 'master-key',
             'data': base64.b64encode(b'k' * 32).decode()},
        ]
        with mock.patch.object(desktop, '_rows_from_bytes',
                               return_value=rows), \
                mock.patch.object(chromium, 'value_of',
                                  return_value='sid-bundle'):
            entries = desktop.read_bundle(files)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]['source'], 'desktop')
        self.assertEqual(entries[0]['localAppId'], C.DEFAULT_LOCAL_APP_ID)
        self.assertEqual(store.parse_cookie(entries[0]['cookie'])['sessionid'],
                         'sid-bundle')

    def test_read_bundle_rejects_missing_cookie_db_or_master_key(self) -> None:
        """缺 Cookie 库或缺主密钥时给出可执行的中文提示，而不是静默空列表。"""
        import base64
        from server.platforms.doubao import desktop

        with self.assertRaises(ValueError) as ctx:
            desktop.read_bundle([{'name': 'master-key',
                                  'data': base64.b64encode(b'k' * 32).decode()}])
        self.assertIn('Cookie 库', str(ctx.exception))

        with self.assertRaises(ValueError) as ctx:
            desktop.read_bundle([{'name': 'Cookies',
                                  'data': base64.b64encode(b'db').decode()}])
        self.assertIn('解密密钥', str(ctx.exception))

    def test_import_local_bundle_routes_through_read_bundle(self) -> None:
        """适配器 `import_local_bundle` 把 `read_bundle` 结果校验后交给 import_account。"""
        from server.platforms.doubao import desktop

        entry = {'cookie': _COOKIE, 'source': 'desktop',
                 'localAppId': C.DEFAULT_LOCAL_APP_ID}

        async def fake_info(account, **kwargs):
            return {'state': 'ok', 'app_id': C.DEFAULT_LOCAL_APP_ID,
                    'name': '测试用户', 'email': '', 'uid': 'user-1'}

        with mock.patch.object(desktop, 'read_bundle', return_value=[entry]), \
                mock.patch.object(client, 'account_info', new=fake_info):
            out = self.adapter.import_local_bundle([{'name': 'Cookies'}])
        self.assertEqual(out['platform'], 'doubao')
        self.assertEqual(len(out['imported']), 1)
        self.assertEqual(out['imported'][0]['source'], 'desktop')
        self.assertEqual(out['imported'][0]['nickname'], '测试用户')
        self.assertEqual(out['failed'], [])

    def test_import_local_bundle_drops_stale_and_dedups_user(self) -> None:
        """过期 profile 不进号池；同一 Passport 用户只留字段更全的一份。"""
        from server.platforms.doubao import desktop

        stale = {'cookie': 'sessionid=stale; sid_tt=stale',
                 'source': 'desktop', 'localAppId': C.DEFAULT_LOCAL_APP_ID}
        thin = {'cookie': 'sessionid=new; sid_tt=new',
                'source': 'desktop', 'localAppId': C.DEFAULT_LOCAL_APP_ID}
        rich = {'cookie': 'sessionid=new; sid_tt=new; ttwid=tt-1',
                'source': 'desktop', 'localAppId': C.DEFAULT_LOCAL_APP_ID}

        async def fake_info(account, **kwargs):
            cookie = str(account.get('cookie') or '')
            if cookie.startswith('sessionid=stale'):
                return {'state': 'invalid', 'message': '会话过期'}
            return {'state': 'ok', 'app_id': C.DEFAULT_LOCAL_APP_ID,
                    'name': '同一用户', 'email': '', 'uid': 'user-9'}

        with mock.patch.object(desktop, 'read_bundle',
                               return_value=[stale, thin, rich]), \
                mock.patch.object(client, 'account_info', new=fake_info):
            out = self.adapter.import_local_bundle([{'name': 'Cookies'}])
        self.assertEqual(len(out['imported']), 1)
        self.assertEqual(len(out['failed']), 1)
        self.assertEqual(out['failed'][0]['code'], 'login_expired')
        saved = store.list_accounts()
        self.assertEqual(len(saved), 1)
        self.assertIn('ttwid=tt-1', saved[0]['cookie'])

    # ── 选号 / 冷却 ───────────────────────────────────────
    def test_candidates_skip_disabled_checkin_only_and_cooling(self) -> None:
        self._seed(uid='db_1')
        self._seed(uid='db_2', disabled=True)
        self._seed(uid='db_3', coolingUntil=time.time() + 600)
        self._seed(uid='db_4', checkinOnly=True)
        ids = [a['uid'] for a in self.adapter._candidates()]
        self.assertEqual(ids, ['db_1'])

    def test_weights_rotate_first_choice(self) -> None:
        self._seed(uid='db_1', weight=1)
        self._seed(uid='db_2', weight=1)
        firsts = [self.adapter._candidates()[0]['uid'] for _ in range(4)]
        self.assertEqual(sorted(firsts), ['db_1', 'db_1', 'db_2', 'db_2'])

    def test_429_cools_the_account(self) -> None:
        self._seed()
        db.set_setting('platforms.doubao.cooldown_429', 60)

        async def fake_open(*args, **kwargs):
            raise PlatformError('busy', status=429, code='rate_limited')

        with mock.patch.object(client, 'open_chat', new=fake_open):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter.chat('auto', {
                    'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(ctx.exception.status, 429)
        raw = store.read_account('db_1')
        self.assertGreater(raw.get('coolingUntil') or 0, time.time())

    def test_401_does_not_cool_but_switches_account(self) -> None:
        self._seed(uid='db_1')
        self._seed(uid='db_2')
        seen: list[str] = []

        async def fake_open(account, body, **kwargs):
            seen.append(str(account.get('uid')))
            if len(seen) == 1:
                raise PlatformError('登录已失效', status=401, code='login_expired')
            return _FakeResponse(_sse(('CHUNK_DELTA', {'text': 'ok'})))

        with mock.patch.object(client, 'open_chat', new=fake_open):
            result = asyncio.run(self.adapter.chat('auto', {
                'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(result.payload['choices'][0]['message']['content'], 'ok')
        self.assertEqual(len(seen), 2)
        # 401 是凭证问题：只换号，不冻结（冻了也不会自己好）。
        for uid in ('db_1', 'db_2'):
            self.assertFalse(store.read_account(uid).get('coolingUntil'))

    # ── 对话 ──────────────────────────────────────────────
    def test_chat_nonstream_aggregates_sse(self) -> None:
        self._seed()
        captured: dict = {}

        async def fake_open(account, body, **kwargs):
            captured['body'] = body
            return _FakeResponse(_sse(
                ('CHUNK_DELTA', {'text': '你'}),
                ('CHUNK_DELTA', {'text': '好'}),
                ('SSE_REPLY_END', {'end_type': 1,
                                   'msg_finish_attr': {'brief': '你好'}})))

        with mock.patch.object(client, 'open_chat', new=fake_open):
            result = asyncio.run(self.adapter.chat('kimi-k3', {
                'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(result.payload['object'], 'chat.completion')
        self.assertEqual(result.payload['choices'][0]['message']['content'], '你好')
        self.assertEqual(result.model, 'doubao/kimi-k3')
        self.assertEqual(result.realm, 'cn')
        self.assertGreater(result.usage['completion_tokens'], 0)
        self.assertEqual(captured['body']['option']['model_config']
                         ['model_item_key'], 'person-kimi-k3-261111')

    def test_502_on_long_history_retries_with_compact_budget(self) -> None:
        self._seed()
        captured: list[dict] = []

        async def fake_open(account, body, **kwargs):
            captured.append(body)
            if len(captured) == 1:
                raise PlatformError('bad gateway', status=502,
                                    code='upstream_error')
            return _FakeResponse(_sse(('CHUNK_DELTA', {'text': 'ok'})))

        messages = ([{'role': 'user', 'content': 'u' * 3500},
                     {'role': 'assistant', 'content': 'a' * 3500}] * 5
                    + [{'role': 'user', 'content': 'hi'}])
        with mock.patch.object(client, 'open_chat', new=fake_open):
            result = asyncio.run(self.adapter.chat('auto',
                                                   {'messages': messages}))
        self.assertEqual(
            result.payload['choices'][0]['message']['content'], 'ok')
        self.assertEqual(len(captured), 2, '502 时应用紧凑预算重试一次')

        def prompt_len(payload: dict) -> int:
            return len(payload['messages'][0]['content_block'][0]
                       ['content']['text_block']['text'])

        self.assertLess(prompt_len(captured[1]), prompt_len(captured[0]))

    def test_chat_stream_yields_openai_chunks(self) -> None:
        self._seed()

        async def fake_open(account, body, **kwargs):
            return _FakeResponse(_sse(
                ('CHUNK_DELTA', {'text': 'hi'}),
                ('SSE_REPLY_END', {'end_type': 1})))

        async def collect():
            result = await self.adapter.chat('auto', {
                'stream': True,
                'messages': [{'role': 'user', 'content': 'hi'}]})
            chunks = [c async for c in result.stream]
            return result, chunks

        with mock.patch.object(client, 'open_chat', new=fake_open):
            result, chunks = asyncio.run(collect())
        self.assertEqual(chunks[0]['choices'][0]['delta']['role'], 'assistant')
        text = ''.join(c['choices'][0]['delta'].get('content', '') if c['choices']
                       else '' for c in chunks)
        self.assertEqual(text, 'hi')
        self.assertEqual(chunks[-2]['choices'][0]['finish_reason'], 'stop')
        self.assertEqual(result.usage['completion_tokens'],
                         int(2 / C.CHARS_PER_TOKEN) or 1)

    def test_chat_nonstream_empty_output_is_an_error(self) -> None:
        self._seed()

        async def fake_open(account, body, **kwargs):
            return _FakeResponse(_sse(('SSE_REPLY_END', {'end_type': 1})))

        with mock.patch.object(client, 'open_chat', new=fake_open):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter.chat('auto', {
                    'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(ctx.exception.code, 'empty_response')

    def test_stream_error_is_raised_after_the_frames_are_sent(self) -> None:
        """上游中途报错时，流必须**抛出去**（而不是安静地正常结束）。

        只设 `chat.error` 不抛的话，客户端会收到一条「正常结束但没有正文」的
        流，日志里还记 200 —— 故障被藏起来了。`platforms/sse.openai_sse` 接到
        异常会补一帧 error 并记 502。
        """
        self._seed()

        async def fake_open(account, body, **kwargs):
            return _FakeResponse(_sse(
                ('CHUNK_DELTA', {'text': 'hi'}),
                ('CHUNK_DELTA', {'error': {'message': '额度不足',
                                          'code': 'quota'}})))

        async def collect():
            result = await self.adapter.chat('auto', {
                'stream': True,
                'messages': [{'role': 'user', 'content': 'hi'}]})
            return result, [c async for c in result.stream]

        with mock.patch.object(client, 'open_chat', new=fake_open):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(collect())
        self.assertEqual(ctx.exception.status, 502)
        self.assertIn('额度不足', ctx.exception.message)

    def test_stream_rate_limit_error_reaches_the_caller_as_429(self) -> None:
        """限流发生在流内：必须抛 429，而不是伪装成正常结束的空回复。"""
        self._seed()

        async def fake_open(account, body, **kwargs):
            return _FakeResponse(_sse(('STREAM_ERROR', {
                'error_code': 710022004, 'error_msg': 'rate limited'})))

        async def collect():
            result = await self.adapter.chat('auto', {
                'stream': True,
                'messages': [{'role': 'user', 'content': 'hi'}]})
            return [c async for c in result.stream]

        with mock.patch.object(client, 'open_chat', new=fake_open):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(collect())
        self.assertEqual(ctx.exception.status, 429)
        self.assertEqual(ctx.exception.code, 'rate_limited')

    def test_stream_network_error_becomes_502(self) -> None:
        """流中途断网：原始 httpx 异常要翻成 502 的 `network_error`。"""
        self._seed()

        class _BrokenResponse(_FakeResponse):
            async def aiter_lines(self):
                yield 'event: CHUNK_DELTA'
                yield 'data: {"text":"hi"}'
                yield ''
                raise httpx.ReadError('peer closed')

        async def fake_open(account, body, **kwargs):
            return _BrokenResponse(b'')

        async def collect():
            result = await self.adapter.chat('auto', {
                'stream': True,
                'messages': [{'role': 'user', 'content': 'hi'}]})
            return [c async for c in result.stream]

        with mock.patch.object(client, 'open_chat', new=fake_open):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(collect())
        self.assertEqual(ctx.exception.status, 502)
        self.assertEqual(ctx.exception.code, 'network_error')

    def test_stream_error_reaches_the_sse_layer_as_502(self) -> None:
        """端到端：适配器抛出的错 → `openai_sse` 补一帧 error 并记 502。

        这是「故障不会被藏起来」的那一环：只设 `chat.error` 不抛的话，客户端
        收到一条正常结束的空流，日志里也还是 200。
        """
        self._seed()

        async def fake_open(account, body, **kwargs):
            return _FakeResponse(_sse(
                ('CHUNK_DELTA', {'text': 'hi'}),
                ('CHUNK_DELTA', {'error': {'message': '额度不足',
                                          'code': 'quota'}})))

        calls: list[tuple] = []

        async def run():
            with mock.patch.object(client, 'open_chat', new=fake_open):
                outcome = await self.adapter.chat('auto', {
                    'stream': True,
                    'messages': [{'role': 'user', 'content': 'hi'}]})
                return [frame async for frame in openai_sse(
                    outcome, started=0.0, on_finish=lambda *a: calls.append(a))]

        frames = asyncio.run(run())
        self.assertNotIn(DONE, frames, '错误流不能发 [DONE]：客户端会当成正常结束')
        error = json.loads(frames[-1][6:].decode('utf-8'))['error']
        self.assertIn('额度不足', error['message'])
        self.assertEqual(calls[0][0], 502, '出错必须记 502，不能记 200')

    def test_chat_streams_tool_calls_when_tools_declared(self) -> None:
        self._seed()
        bodies: list[dict] = []
        reply = ('{"tool_calls":[{"id":"call_1","type":"function",'
                 '"function":{"name":"bash","arguments":'
                 '"{\\"command\\":\\"git status\\"}"}}]}')
        tools = [{'type': 'function', 'function': {
            'name': 'bash', 'description': 'run shell',
            'parameters': {'type': 'object',
                           'properties': {'command': {'type': 'string'}}}}}]

        async def fake_open(account, body, **kwargs):
            bodies.append(body)
            return _FakeResponse(_sse(
                ('SSE_ACK', {'ack_client_meta': {
                    'conversation_id': 'conv-tool'}}),
                ('CHUNK_DELTA', {'text': reply[:20]}),
                ('CHUNK_DELTA', {'text': reply[20:]}),
                ('SSE_REPLY_END', {'end_type': 1})))

        async def collect():
            result = await self.adapter.chat('auto', {
                'stream': True,
                'messages': [{'role': 'user', 'content': 'run git status'}],
                'tools': tools})
            return result, [chunk async for chunk in result.stream]

        with mock.patch.object(client, 'open_chat', new=fake_open):
            result, chunks = asyncio.run(collect())
        prompt = bodies[0]['messages'][0]['content_block'][0]['content'][
            'text_block']['text']
        self.assertIn('[工具调用协议]', prompt)
        self.assertIn('bash', prompt)
        contents = ''.join(
            chunk['choices'][0]['delta'].get('content') or ''
            for chunk in chunks if chunk['choices'])
        self.assertEqual(contents, '')
        calls = [call for chunk in chunks if chunk['choices']
                 for call in (chunk['choices'][0]['delta'].get('tool_calls')
                              or [])]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['index'], 0)
        self.assertEqual(calls[0]['function']['name'], 'bash')
        self.assertEqual(json.loads(calls[0]['function']['arguments']),
                         {'command': 'git status'})
        finishes = [chunk['choices'][0]['finish_reason'] for chunk in chunks
                    if chunk['choices']
                    and chunk['choices'][0].get('finish_reason')]
        self.assertEqual(finishes, ['tool_calls'])
        self.assertGreater(result.usage['completion_tokens'], 0)

    def test_chat_nonstream_returns_tool_calls(self) -> None:
        self._seed()
        reply = ('{"tool_calls":[{"id":"call_1","type":"function",'
                 '"function":{"name":"bash","arguments":"{}"}}]}')
        tools = [{'type': 'function',
                  'function': {'name': 'bash',
                               'parameters': {'type': 'object'}}}]

        async def fake_open(account, body, **kwargs):
            return _FakeResponse(_sse(
                ('CHUNK_DELTA', {'text': reply}),
                ('SSE_REPLY_END', {'end_type': 1})))

        with mock.patch.object(client, 'open_chat', new=fake_open):
            result = asyncio.run(self.adapter.chat('auto', {
                'messages': [{'role': 'user', 'content': 'run it'}],
                'tools': tools}))
        message = result.payload['choices'][0]['message']
        self.assertEqual(message['content'], '')
        self.assertEqual(message['tool_calls'][0]['function']['name'], 'bash')
        self.assertEqual(result.payload['choices'][0]['finish_reason'],
                         'tool_calls')

    def test_tools_disable_conversation_reuse(self) -> None:
        self._seed()
        bodies: list[dict] = []
        reply = ('{"tool_calls":[{"id":"call_1","type":"function",'
                 '"function":{"name":"bash","arguments":"{}"}}]}')
        tools = [{'type': 'function',
                  'function': {'name': 'bash',
                               'parameters': {'type': 'object'}}}]

        async def fake_open(account, body, **kwargs):
            bodies.append(body)
            n = len(bodies)
            return _FakeResponse(_sse(
                ('SSE_ACK', {'ack_client_meta': {
                    'conversation_id': f'conv-{n}'}}),
                ('CHUNK_DELTA', {'text': reply}),
                ('SSE_REPLY_END', {'end_type': 1})))

        with mock.patch.object(client, 'open_chat', new=fake_open):
            asyncio.run(self.adapter.chat('auto', {
                'messages': [{'role': 'user', 'content': 'q1'}],
                'tools': tools}))
            asyncio.run(self.adapter.chat('auto', {
                'messages': [
                    {'role': 'user', 'content': 'q1'},
                    {'role': 'assistant', 'content': '', 'tool_calls': [{
                        'id': 'call_1', 'type': 'function',
                        'function': {'name': 'bash', 'arguments': '{}'}}]},
                    {'role': 'tool', 'tool_call_id': 'call_1', 'name': 'bash',
                     'content': 'ok'},
                    {'role': 'user', 'content': 'continue'},
                ],
                'tools': tools}))

        self.assertEqual(bodies[0]['client_meta']['conversation_id'], '')
        self.assertEqual(bodies[1]['client_meta']['conversation_id'], '')
        self.assertIs(bodies[1]['option']['need_create_conversation'], True)
        text = bodies[1]['messages'][0]['content_block'][0]['content'][
            'text_block']['text']
        self.assertIn('工具调用', text)
        self.assertIn('工具返回', text)

    def test_chat_streams_tag_tool_calls_and_hides_brief(self) -> None:
        self._seed()
        bodies: list[dict] = []
        reply = ('<doubao_tool_call>{"name":"bash","arguments":'
                 '{"command":"ls"}}</doubao_tool_call>')
        tools = [{'type': 'function', 'function': {
            'name': 'bash', 'description': 'run shell',
            'parameters': {'type': 'object',
                           'properties': {'command': {'type': 'string'}}}}}]

        async def fake_open(account, body, **kwargs):
            bodies.append(body)
            return _FakeResponse(_sse(
                ('SSE_ACK', {'ack_client_meta': {
                    'conversation_id': 'conv-tag'}}),
                ('CHUNK_DELTA', {'text': reply[:12]}),
                ('CHUNK_DELTA', {'text': reply[12:35]}),
                ('CHUNK_DELTA', {'text': reply[35:]}),
                ('SSE_REPLY_END', {'end_type': 1, 'msg_finish_attr': {
                    'brief': '{"name":"bash","arguments":'}})))

        async def collect():
            result = await self.adapter.chat('auto', {
                'stream': True,
                'messages': [{'role': 'user', 'content': 'run ls'}],
                'tools': tools})
            return result, [chunk async for chunk in result.stream]

        with mock.patch.object(client, 'open_chat', new=fake_open):
            result, chunks = asyncio.run(collect())
        prompt = bodies[0]['messages'][0]['content_block'][0]['content'][
            'text_block']['text']
        self.assertIn('<doubao_tool_call>', prompt)
        contents = ''.join(
            chunk['choices'][0]['delta'].get('content') or ''
            for chunk in chunks if chunk['choices'])
        self.assertEqual(contents, '')
        calls = [call for chunk in chunks if chunk['choices']
                 for call in (chunk['choices'][0]['delta'].get('tool_calls')
                              or [])]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['function']['name'], 'bash')
        self.assertEqual(json.loads(calls[0]['function']['arguments']),
                         {'command': 'ls'})
        finishes = [chunk['choices'][0]['finish_reason'] for chunk in chunks
                    if chunk['choices']
                    and chunk['choices'][0].get('finish_reason')]
        self.assertEqual(finishes, ['tool_calls'])
        self.assertGreater(result.usage['completion_tokens'], 0)

    def test_chat_nonstream_returns_tag_tool_calls(self) -> None:
        self._seed()
        reply = ('<doubao_tool_call>{"name":"bash","arguments":'
                 '{"command":"ls"}}</doubao_tool_call>')
        tools = [{'type': 'function',
                  'function': {'name': 'bash',
                               'parameters': {'type': 'object'}}}]

        async def fake_open(account, body, **kwargs):
            return _FakeResponse(_sse(
                ('CHUNK_DELTA', {'text': reply}),
                ('SSE_REPLY_END', {'end_type': 1})))

        with mock.patch.object(client, 'open_chat', new=fake_open):
            result = asyncio.run(self.adapter.chat('auto', {
                'messages': [{'role': 'user', 'content': 'run it'}],
                'tools': tools}))
        message = result.payload['choices'][0]['message']
        self.assertEqual(message['content'], '')
        self.assertEqual(message['tool_calls'][0]['function']['name'], 'bash')
        self.assertEqual(json.loads(
            message['tool_calls'][0]['function']['arguments']),
            {'command': 'ls'})
        self.assertEqual(result.payload['choices'][0]['finish_reason'],
                         'tool_calls')

    def test_chat_tool_choice_none_disables_tool_protocol(self) -> None:
        self._seed()
        bodies: list[dict] = []
        tools = [{'type': 'function', 'function': {
            'name': 'bash', 'parameters': {'type': 'object'}}}]

        async def fake_open(account, body, **kwargs):
            bodies.append(body)
            return _FakeResponse(_sse(
                ('CHUNK_DELTA', {'text': '普通回答'}),
                ('SSE_REPLY_END', {'end_type': 1})))

        async def collect():
            result = await self.adapter.chat('auto', {
                'stream': True,
                'messages': [{'role': 'user', 'content': 'hi'}],
                'tools': tools, 'tool_choice': 'none'})
            return [chunk async for chunk in result.stream]

        with mock.patch.object(client, 'open_chat', new=fake_open):
            chunks = asyncio.run(collect())
        prompt = bodies[0]['messages'][0]['content_block'][0]['content'][
            'text_block']['text']
        self.assertNotIn('[工具调用协议]', prompt)
        contents = ''.join(
            chunk['choices'][0]['delta'].get('content') or ''
            for chunk in chunks if chunk['choices'])
        self.assertEqual(contents, '普通回答')

    def test_chat_accepts_flat_tool_shapes_and_named_tool_choice(self) -> None:
        self._seed()
        bodies: list[dict] = []
        reply = ('<doubao_tool_call>{"name":"fetch","arguments":'
                 '{"url":"https://example.com"}}</doubao_tool_call>')
        tools = [
            {'type': 'function', 'name': 'search', 'description': 'web search',
             'parameters': {'type': 'object',
                            'properties': {'q': {'type': 'string'}}}},
            {'name': 'fetch', 'description': 'fetch page',
             'input_schema': {'type': 'object',
                               'properties': {'url': {'type': 'string'}}}},
        ]

        async def fake_open(account, body, **kwargs):
            bodies.append(body)
            return _FakeResponse(_sse(
                ('CHUNK_DELTA', {'text': reply}),
                ('SSE_REPLY_END', {'end_type': 1})))

        async def collect():
            result = await self.adapter.chat('auto', {
                'stream': True,
                'messages': [{'role': 'user', 'content': 'open it'}],
                'tools': tools,
                'tool_choice': {'type': 'tool', 'name': 'fetch'}})
            return [chunk async for chunk in result.stream]

        with mock.patch.object(client, 'open_chat', new=fake_open):
            chunks = asyncio.run(collect())
        prompt = bodies[0]['messages'][0]['content_block'][0]['content'][
            'text_block']['text']
        self.assertIn('search', prompt)
        self.assertIn('fetch', prompt)
        self.assertIn('必须调用工具 "fetch"', prompt)
        calls = [call for chunk in chunks if chunk['choices']
                 for call in (chunk['choices'][0]['delta'].get('tool_calls')
                              or [])]
        self.assertEqual(calls[0]['function']['name'], 'fetch')
        self.assertEqual(json.loads(calls[0]['function']['arguments']),
                         {'url': 'https://example.com'})

    def test_chat_max_tokens_truncates_and_drops_incomplete_tool_call(
            self) -> None:
        self._seed()
        reply = ('<doubao_tool_call>{"name":"bash","arguments":'
                 '{"command":"ls"}}</doubao_tool_call>')
        tools = [{'type': 'function', 'function': {
            'name': 'bash', 'parameters': {'type': 'object'}}}]

        async def fake_open(account, body, **kwargs):
            return _FakeResponse(_sse(
                ('CHUNK_DELTA', {'text': reply}),
                ('SSE_REPLY_END', {'end_type': 1})))

        async def collect():
            result = await self.adapter.chat('auto', {
                'stream': True,
                'messages': [{'role': 'user', 'content': 'run it'}],
                'tools': tools, 'max_tokens': 2})
            return result, [chunk async for chunk in result.stream]

        with mock.patch.object(client, 'open_chat', new=fake_open):
            result, chunks = asyncio.run(collect())
        calls = [call for chunk in chunks if chunk['choices']
                 for call in (chunk['choices'][0]['delta'].get('tool_calls')
                              or [])]
        self.assertEqual(calls, [])
        finishes = [chunk['choices'][0]['finish_reason'] for chunk in chunks
                    if chunk['choices']
                    and chunk['choices'][0].get('finish_reason')]
        self.assertEqual(finishes, ['length'])
        self.assertLessEqual(result.usage['completion_tokens'], 2)

    def test_reuses_upstream_conversation_across_turns(self) -> None:
        self._seed()
        bodies: list[dict] = []

        async def fake_open(account, body, **kwargs):
            bodies.append(body)
            n = len(bodies)
            return _FakeResponse(_sse(
                ('SSE_ACK', {'ack_client_meta': {
                    'conversation_id': f'conv-{n}'}}),
                ('CHUNK_DELTA', {'text': f'answer{n}'}),
                ('SSE_REPLY_END', {'end_type': 1})))

        with mock.patch.object(client, 'open_chat', new=fake_open):
            asyncio.run(self.adapter.chat('auto', {
                'messages': [{'role': 'user', 'content': 'q1'}]}))
            asyncio.run(self.adapter.chat('auto', {
                'messages': [
                    {'role': 'user', 'content': 'q1'},
                    {'role': 'assistant', 'content': 'answer1'},
                    {'role': 'user', 'content': 'q2'},
                ]}))

        self.assertEqual(len(bodies), 2)
        # 首轮新建会话。
        self.assertEqual(bodies[0]['client_meta']['conversation_id'], '')
        self.assertIs(bodies[0]['option']['need_create_conversation'], True)
        # 次轮带回首轮会话 id，且只发最后一条 user（不能把 q1/answer1 再压一遍）。
        self.assertEqual(bodies[1]['client_meta']['conversation_id'], 'conv-1')
        self.assertIs(bodies[1]['option']['need_create_conversation'], False)
        text = bodies[1]['messages'][0]['content_block'][0]['content'][
            'text_block']['text']
        self.assertIn('q2', text)
        self.assertNotIn('q1', text)
        self.assertNotIn('answer1', text)

    def test_edited_history_does_not_reuse_the_conversation(self) -> None:
        self._seed()
        bodies: list[dict] = []

        async def fake_open(account, body, **kwargs):
            bodies.append(body)
            n = len(bodies)
            return _FakeResponse(_sse(
                ('SSE_ACK', {'ack_client_meta': {
                    'conversation_id': f'conv-{n}'}}),
                ('CHUNK_DELTA', {'text': f'answer{n}'}),
                ('SSE_REPLY_END', {'end_type': 1})))

        with mock.patch.object(client, 'open_chat', new=fake_open):
            asyncio.run(self.adapter.chat('auto', {
                'messages': [{'role': 'user', 'content': 'q1'}]}))
            asyncio.run(self.adapter.chat('auto', {
                'messages': [
                    {'role': 'user', 'content': 'q1'},
                    {'role': 'assistant', 'content': '被改过的回复'},
                    {'role': 'user', 'content': 'q2'},
                ]}))

        # 客户端历史被改过：不能续写旧会话，改为新建会话并重发压平历史。
        self.assertEqual(bodies[1]['client_meta']['conversation_id'], '')
        self.assertIs(bodies[1]['option']['need_create_conversation'], True)
        text = bodies[1]['messages'][0]['content_block'][0]['content'][
            'text_block']['text']
        self.assertIn('q1', text)
        self.assertIn('被改过的回复', text)

    def test_stale_conversation_502_retries_without_the_id(self) -> None:
        self._seed()
        bodies: list[dict] = []

        async def fake_open(account, body, **kwargs):
            bodies.append(body)
            if len(bodies) == 1:
                return _FakeResponse(_sse(
                    ('SSE_ACK', {'ack_client_meta': {
                        'conversation_id': 'conv-1'}}),
                    ('CHUNK_DELTA', {'text': 'answer1'}),
                    ('SSE_REPLY_END', {'end_type': 1})))
            if len(bodies) == 2:
                raise PlatformError('bad gateway', status=502,
                                    code='upstream_error')
            return _FakeResponse(_sse(
                ('SSE_ACK', {'ack_client_meta': {
                    'conversation_id': 'conv-2'}}),
                ('CHUNK_DELTA', {'text': 'answer2'}),
                ('SSE_REPLY_END', {'end_type': 1})))

        with mock.patch.object(client, 'open_chat', new=fake_open):
            asyncio.run(self.adapter.chat('auto', {
                'messages': [{'role': 'user', 'content': 'q1'}]}))
            result = asyncio.run(self.adapter.chat('auto', {
                'messages': [
                    {'role': 'user', 'content': 'q1'},
                    {'role': 'assistant', 'content': 'answer1'},
                    {'role': 'user', 'content': 'q2'},
                ]}))

        self.assertEqual(result.payload['choices'][0]['message']['content'],
                         'answer2')
        self.assertEqual(len(bodies), 3)
        # 第一次续写带了旧 id，502 后重试必须去掉 id 并重发压平历史。
        self.assertEqual(bodies[1]['client_meta']['conversation_id'], 'conv-1')
        self.assertEqual(bodies[2]['client_meta']['conversation_id'], '')
        self.assertIs(bodies[2]['option']['need_create_conversation'], True)
        text = bodies[2]['messages'][0]['content_block'][0]['content'][
            'text_block']['text']
        self.assertIn('q1', text)
        self.assertIn('answer1', text)

    def test_empty_response_does_not_cache_the_conversation(self) -> None:
        self._seed()
        bodies: list[dict] = []

        async def fake_open(account, body, **kwargs):
            bodies.append(body)
            if len(bodies) == 1:
                return _FakeResponse(_sse(
                    ('SSE_ACK', {'ack_client_meta': {
                        'conversation_id': 'conv-1'}}),
                    ('SSE_REPLY_END', {'end_type': 1})))
            return _FakeResponse(_sse(
                ('SSE_ACK', {'ack_client_meta': {
                    'conversation_id': 'conv-2'}}),
                ('CHUNK_DELTA', {'text': 'answer2'}),
                ('SSE_REPLY_END', {'end_type': 1})))

        with mock.patch.object(client, 'open_chat', new=fake_open):
            with self.assertRaises(PlatformError):
                asyncio.run(self.adapter.chat('auto', {
                    'messages': [{'role': 'user', 'content': 'q1'}]}))
            asyncio.run(self.adapter.chat('auto', {
                'messages': [
                    {'role': 'user', 'content': 'q1'},
                    {'role': 'assistant', 'content': 'answer1'},
                    {'role': 'user', 'content': 'q2'},
                ]}))

        # 首轮虽然拿到了会话 id 但没有正文：不能缓存给下一轮续写。
        self.assertEqual(bodies[1]['client_meta']['conversation_id'], '')
        self.assertIs(bodies[1]['option']['need_create_conversation'], True)

    def test_account_switch_never_reuses_the_old_conversation(self) -> None:
        self._seed(uid='db_1')
        self._seed(uid='db_2')
        bodies: list[tuple[str, dict]] = []

        async def fake_open(account, body, **kwargs):
            uid = str(account.get('uid'))
            bodies.append((uid, body))
            n = len(bodies)
            if n == 2:
                # 第二轮把首轮账号打成 401，逼适配器换号。
                raise PlatformError('登录已失效', status=401,
                                    code='login_expired')
            return _FakeResponse(_sse(
                ('SSE_ACK', {'ack_client_meta': {
                    'conversation_id': f'conv-{n}'}}),
                ('CHUNK_DELTA', {'text': f'answer{n}'}),
                ('SSE_REPLY_END', {'end_type': 1})))

        with mock.patch.object(client, 'open_chat', new=fake_open):
            first = asyncio.run(self.adapter.chat('auto', {
                'messages': [{'role': 'user', 'content': 'q1'}]}))
            second = asyncio.run(self.adapter.chat('auto', {
                'messages': [
                    {'role': 'user', 'content': 'q1'},
                    {'role': 'assistant', 'content': 'answer1'},
                    {'role': 'user', 'content': 'q2'},
                ]}))

        self.assertNotEqual(first.account_hint, second.account_hint)
        self.assertEqual(len(bodies), 3)
        # 第二轮命中旧账号（带 conv-1），401 后换到另一个账号必须新建会话。
        self.assertEqual(bodies[1][1]['client_meta']['conversation_id'], 'conv-1')
        self.assertIs(bodies[1][1]['option']['need_create_conversation'], False)
        self.assertEqual(bodies[2][1]['client_meta']['conversation_id'], '')
        self.assertIs(bodies[2][1]['option']['need_create_conversation'], True)

    def test_conversation_reuse_can_be_turned_off(self) -> None:
        self._seed()
        runtime_settings.save('doubao', {'conversation_reuse': False})
        bodies: list[dict] = []

        async def fake_open(account, body, **kwargs):
            bodies.append(body)
            n = len(bodies)
            return _FakeResponse(_sse(
                ('SSE_ACK', {'ack_client_meta': {
                    'conversation_id': f'conv-{n}'}}),
                ('CHUNK_DELTA', {'text': f'answer{n}'}),
                ('SSE_REPLY_END', {'end_type': 1})))

        with mock.patch.object(client, 'open_chat', new=fake_open):
            asyncio.run(self.adapter.chat('auto', {
                'messages': [{'role': 'user', 'content': 'q1'}]}))
            asyncio.run(self.adapter.chat('auto', {
                'messages': [
                    {'role': 'user', 'content': 'q1'},
                    {'role': 'assistant', 'content': 'answer1'},
                    {'role': 'user', 'content': 'q2'},
                ]}))

        self.assertEqual(bodies[1]['client_meta']['conversation_id'], '')
        self.assertIs(bodies[1]['option']['need_create_conversation'], True)

    def test_no_account_raises_503(self) -> None:
        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(self.adapter.chat('auto', {
                'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(ctx.exception.status, 503)
        self.assertEqual(ctx.exception.code, 'no_account')

    # ── 签到 / 额度 ───────────────────────────────────────
    def test_checkin_records_snapshot_and_earned_credit(self) -> None:
        self._seed()

        async def fake_checkin(account, **kwargs):
            return {'ok': True, 'already': False, 'code': 0,
                    'message': '签到成功', 'reward': '30 积分',
                    'reward_amount': 30, 'days': 4}

        with mock.patch.object(client, 'checkin', new=fake_checkin):
            out = asyncio.run(self.adapter.checkin('db_1'))
        self.assertTrue(out['ok'])
        self.assertEqual(out['earned_credit'], 30)
        raw = store.read_account('db_1')
        self.assertEqual(raw['checkin']['last_result'], 'ok')
        self.assertEqual(raw['checkin']['continuous_days'], 4)

    def test_checkin_quota_reward_is_not_credits(self) -> None:
        """真实 `daily_signin` 发 400 额度（`quota_grant`），不能记成 400 积分。"""
        self._seed()

        async def fake_checkin(account, **kwargs):
            return {'ok': True, 'already': False, 'code': 0,
                    'message': '', 'reward': '400 额度',
                    'reward_amount': 400, 'reward_type': 'quota_grant',
                    'days': 1}

        with mock.patch.object(client, 'checkin', new=fake_checkin):
            out = asyncio.run(self.adapter.checkin('db_1'))
        self.assertTrue(out['ok'])
        self.assertEqual(out['reward'], '400 额度')
        self.assertEqual(out['earned_credit'], 0)
        raw = store.read_account('db_1')
        self.assertEqual(raw['checkin']['reward'], '400 额度')
        self.assertEqual(raw['checkin']['last_result'], 'ok')

    def test_checkin_already_earns_nothing(self) -> None:
        self._seed()

        async def fake_checkin(account, **kwargs):
            return {'ok': True, 'already': True, 'code': 0,
                    'message': '今日已签到', 'reward': '',
                    'reward_amount': 0, 'days': 4}

        with mock.patch.object(client, 'checkin', new=fake_checkin):
            out = asyncio.run(self.adapter.checkin('db_1'))
        self.assertTrue(out['already'])
        self.assertEqual(out['earned_credit'], 0)

    def test_checkin_ledger_keeps_upstream_error_and_no_campaign_apart(self) -> None:
        # 记账口径要能区分「活动在、上游这次没放行」（可重试）与「账号本来就
        # 没这个任务」；都写成 error 的话排查时看不出该不该重试。
        self._seed()
        cases = (
            ({'ok': False, 'already': False, 'code': 'upstream_error',
              'upstream_code': 710010702, 'message': '上游拒绝',
              'reward': '', 'reward_amount': 0, 'days': None},
             'upstream_error'),
            ({'ok': False, 'already': False, 'code': 'no_campaign',
              'message': '当前账号没有每日签到活动',
              'reward': '', 'reward_amount': 0, 'days': None},
             'no_campaign'),
        )
        for payload, expected in cases:
            with self.subTest(result=expected):
                calls = []

                async def fake_checkin(account, **kwargs):
                    calls.append(account)
                    return payload

                async def fake_info(account, **kwargs):
                    return {'state': 'unknown', 'message': ''}

                with mock.patch.object(client, 'checkin', new=fake_checkin), \
                        mock.patch.object(client, 'account_info', new=fake_info):
                    out = asyncio.run(self.adapter.checkin('db_1'))
                self.assertFalse(out['ok'])
                self.assertEqual(out['earned_credit'], 0)
                raw = store.read_account('db_1')
                self.assertEqual(raw['checkin']['last_result'], expected)

    def test_checkin_710010702_reclassifies_web_session(self) -> None:
        """手工粘贴的网页 Cookie 没标来源时，靠签到时那一次 710010702 改判。

        导入是离线路径（没法验证会话归属），默认按桌面处理；第一次签到被拒后
        用 Passport 的 `app_id` 确认是网页会话，写回 `localAppId`，之后不再重复
        失败。
        """
        self._seed(localAppId=C.DEFAULT_LOCAL_APP_ID)

        async def fake_checkin(account, **kwargs):
            return {'ok': False, 'already': False, 'code': 'upstream_error',
                    'upstream_code': 710010702, 'message': '上游拒绝',
                    'reward': '', 'reward_amount': 0, 'days': None}

        async def fake_info(account, **kwargs):
            return {'state': 'ok', 'app_id': C.WEB_LOCAL_APP_ID, 'name': 'A柒'}

        with mock.patch.object(client, 'checkin', new=fake_checkin), \
                mock.patch.object(client, 'account_info', new=fake_info):
            out = asyncio.run(self.adapter.checkin('db_1'))
        self.assertIn('网页会话', out['message'])
        raw = store.read_account('db_1')
        self.assertEqual(raw['localAppId'], C.WEB_LOCAL_APP_ID)
        self.assertEqual(raw['nickname'], 'A柒')
        self.assertEqual(raw['checkin']['last_result'], 'no_campaign')
        self.assertFalse(self.adapter.checkin_eligible(raw))

    def test_checkin_skips_web_cookie_without_calling_upstream(self) -> None:
        # 网页版 Cookie 自动签到会被上游 710010702 拒绝，甚至吞额度：
        # 必须连请求都不发，返回明确说明而不是一条假失败。
        self._seed(localAppId=C.WEB_LOCAL_APP_ID)
        calls: list = []

        async def fake_checkin(account, **kwargs):
            calls.append(account)
            return {'ok': True}

        with mock.patch.object(client, 'checkin', new=fake_checkin):
            out = asyncio.run(self.adapter.checkin('db_1'))
        self.assertEqual(calls, [], '网页 Cookie 不该真的打签到接口')
        self.assertFalse(out['ok'])
        self.assertFalse(out['already'])
        self.assertIn('网页版', out['message'])
        self.assertEqual(store.read_account('db_1')['checkin']['last_result'],
                         'no_campaign')

    def test_checkin_eligible_only_for_desktop_cookie(self) -> None:
        # 桌面客户端的 aid 是 1044603（`local_app_id` 就是 `getParam("aid")`）。
        # 老账号文件里残留的 582478 也是桌面会话，同样不该被跳过。
        self.assertTrue(self.adapter.checkin_eligible(
            {'localAppId': C.DEFAULT_LOCAL_APP_ID}))
        self.assertTrue(self.adapter.checkin_eligible({'localAppId': '582478'}))
        self.assertTrue(self.adapter.checkin_eligible({}))
        self.assertFalse(
            self.adapter.checkin_eligible({'localAppId': C.WEB_LOCAL_APP_ID}))

    def test_credits_exposes_remaining_and_expiries(self) -> None:
        self._seed()
        future = int(time.time()) + 86400

        async def fake_quota(account, **kwargs):
            return {'total': 1000.0, 'used': 250.0, 'remaining': 750.0,
                    'percent': 25.0,
                    'groups': [{'name': '活动额度', 'total': 1000.0,
                                'used': 250.0, 'percent': 25.0,
                                'end_time': future}]}

        with mock.patch.object(client, 'quota', new=fake_quota):
            out = asyncio.run(self.adapter.credits('db_1'))
        self.assertEqual(out['credits'], 750.0)
        self.assertEqual(out['limit'], 1000.0)
        self.assertEqual(out['next_expire_at'], future)
        self.assertEqual(out['expires'][0]['amount'], 750.0)
        self.assertEqual(store.read_account('db_1')['quota']['remaining'], 750.0)

    def test_usage_reports_quota_errors_without_raising(self) -> None:
        self._seed()

        async def fake_quota(account, **kwargs):
            raise PlatformError('boom', status=502, code='upstream_error')

        with mock.patch.object(client, 'quota', new=fake_quota):
            out = asyncio.run(self.adapter.usage('db_1'))
        self.assertIsNone(out['session_usage'])
        self.assertEqual(out['errors'][0]['code'], 'upstream_error')


# ── 设置能力表 ──────────────────────────────────────────────
class DoubaoMalformedToolCallTest(unittest.TestCase):
    """工具调用 JSON 修复（对齐参考仓 issue #16）。"""

    TOOLS = ('bash', 'read', 'get_weather', 'web_search')

    def _calls(self, tag_body: str, tools=None):
        raw = f'<doubao_tool_call>{tag_body}</doubao_tool_call>'
        return chat.parse_tool_calls(raw, tools or self.TOOLS)

    def _args(self, tag_body: str, tools=None, index: int = 0) -> dict:
        calls = self._calls(tag_body, tools)
        self.assertEqual(len(calls), 1, calls)
        return json.loads(calls[0]['function']['arguments'])

    def test_double_escaped_and_multiline_payloads(self) -> None:
        single = self._args(
            r'{\"name\":\"get_weather\",\"arguments\":'
            r'{\"city\":\"上海\",\"path\":\"C:\\ temp\"},}')
        self.assertEqual(single, {'city': '上海', 'path': 'C:\\ temp'})
        multi = self._args(
            r'{\n  \"name\": \"get_weather\",\n  \"arguments\": '
            r'{\"city\": \"上海\", \"note\": \"line1\\nline2\", '
            r'\"quote\": \"say \\\"hi\\\"\"}\n}')
        self.assertEqual(multi['city'], '上海')
        self.assertEqual(multi['note'], 'line1\nline2')
        self.assertEqual(multi['quote'], 'say "hi"')
        quoted = self._args(
            r'"{\"name\":\"get_weather\",\"arguments\":'
            r'{\"city\":\"北京\",\"path\":\"C:\\ temp\"},}"')
        self.assertEqual(quoted, {'city': '北京', 'path': 'C:\\ temp'})
        for body in (
                r'Calling tool: {"name":"read","arguments":'
                r'{"path":"C:\\Users\\test\\file.txt"}}',
                r'{"name":"read","arguments":'
                r'{"path":"C:\\Users\\test\\file.txt"}'):
            args = self._args(body)
            self.assertEqual(args['path'], 'C:\\Users\\test\\file.txt')

    def test_unescaped_inner_quotes_in_commands(self) -> None:
        cases = (
            ('if [ "$x" ]; then echo ok; fi',
             'if [ "$x" ]; then echo ok; fi'),
            ("awk '{print \"hi\"}' f", "awk '{print \"hi\"}' f"),
            ("python -c 'd = {\"a\": 1}'", "python -c 'd = {\"a\": 1}'"),
            ('grep "foo", bar', 'grep "foo", bar'),
        )
        for raw_cmd, want in cases:
            args = self._args(
                '{"name":"bash","arguments":{"command":"' + raw_cmd + '"}}')
            self.assertEqual(args['command'], want)

    def test_dangling_keys_stripped_but_arrays_preserved(self) -> None:
        variants = (
            '{"name":"bash","arguments":{"command":"ls","a","b"}}',
            '{"name":"bash","arguments":{"command":"ls","x":}}',
            '{"name":"bash","arguments":{"x","command":"ls"}}',
            '{"name":"bash","arguments":{"command":"ls","能力"}}',
        )
        for body in variants:
            self.assertEqual(self._args(body)['command'], 'ls')
        args = self._args(
            '{"name":"web_search","arguments":{"queries":["a","b","c"]}}')
        self.assertEqual(args['queries'], ['a', 'b', 'c'])

    def test_truncated_stream_recovers_call_without_tag_leak(self) -> None:
        raw = ('<doubao_tool_call>\n{"name": "web_search", "arguments": '
               '{"queries":["ColorOS 17.0.2 更新 值得买吗酷安",'
               '"真我 GT7 Pro ColorOS 17 升级 体验问题 论坛",'
               '"ColorOS 17 升级 耗电 卡顿 bug 避坑","realme 17.0.2 更新 吗')
        f = chat.ToolStreamFilter(['web_search', 'bash'], id_prefix='call_')
        out = ''.join(f.feed(raw[i:i + 17]) for i in range(0, len(raw), 17))
        out += f.flush()
        self.assertNotIn('<doubao_tool_call>', out)
        self.assertEqual(len(f.calls), 1)
        self.assertEqual(f.calls[0]['function']['name'], 'web_search')
        args = json.loads(f.calls[0]['function']['arguments'])
        self.assertEqual(len(args['queries']), 4)
        for raw in (
                '<doubao_tool_call>{"name":"bash","arguments":{"command":"ls","desc',
                '<doubao_tool_call>{"name":"bash","arguments":{"command":"ls","desc":',
                '<doubao_tool_call>{"name":"bash","arguments":{"command":"ls",',
                '<doubao_tool_call>{"name":"bash","arguments":{"command":"ls\\'):
            f = chat.ToolStreamFilter(['bash'])
            out = f.feed(raw) + f.flush()
            self.assertNotIn('<doubao_tool_call>', out)
            self.assertEqual(len(f.calls), 1, (raw, f.calls, f.dropped))
            self.assertEqual(
                json.loads(f.calls[0]['function']['arguments'])['command'], 'ls')

    def test_unrecoverable_call_is_dropped_without_xml_leak(self) -> None:
        for raw in ('<doubao_tool_call>{not json at all}</doubao_tool_call>',
                    '<doubao_tool_call>{broken'):
            f = chat.ToolStreamFilter(['bash'])
            out = f.feed(raw) + f.flush()
            self.assertEqual(out, '')
            self.assertEqual(f.calls, [])
            self.assertEqual(len(f.dropped), 1)
        mixed = ('先执行一步<doubao_tool_call>{"name":"bash","arguments":'
                 '{"command":"pwd"}}</doubao_tool_call>中间<doubao_tool_call>'
                 '{garbage}</doubao_tool_call>结束')
        f = chat.ToolStreamFilter(['bash'])
        out = f.feed(mixed) + f.flush()
        self.assertNotIn('<doubao_tool_call>', out)
        self.assertNotIn('{garbage}', out)
        for text in ('先执行一步', '中间', '结束'):
            self.assertIn(text, out)
        self.assertEqual(len(f.calls), 1)
        self.assertEqual(len(f.dropped), 1)

    def test_unparseable_tool_call_reports_notice_instead_of_empty(self) -> None:
        tr = chat.StreamTranslator('doubao/x', tool_names=['bash'])
        tr.feed('CHUNK_DELTA', {
            'text': '<doubao_tool_call>{broken}</doubao_tool_call>'})
        tr.feed('SSE_REPLY_END', {'end_type': 1})
        chunks = tr.finish()
        content = ''.join(
            c['choices'][0]['delta'].get('content') or ''
            for c in chunks if c['choices'])
        self.assertEqual(content, chat.MALFORMED_TOOL_CALL_NOTICE)
        self.assertEqual(tr.finish_reason, 'stop')
        self.assertEqual(tr.tool_calls, [])


class DoubaoSettingsTest(unittest.TestCase):
    def test_capabilities_exclude_the_fake_catalog_switches(self) -> None:
        caps = runtime_settings.capabilities('doubao')
        self.assertTrue(caps['max_accounts_try'])
        self.assertTrue(caps['session_affinity'])
        self.assertTrue(caps['credits_ttl'])
        self.assertTrue(caps['cooldown_429'])
        self.assertTrue(caps['conversation_reuse'])
        # 豆包没有在线目录：露出来就是「保存成功但不生效」。
        self.assertFalse(caps['catalog_ttl'])
        self.assertFalse(caps['catalog_timeout'])
        self.assertFalse(caps['min_credits'])


if __name__ == '__main__':
    unittest.main()