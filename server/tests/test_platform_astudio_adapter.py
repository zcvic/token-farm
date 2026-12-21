"""AStudio 平台：账号存储、Responses 翻译、积分 / 每日登录积分与适配器策略。

全部离线：上游请求都替换成假实现，**不发出任何真实网络请求**。

钉住的关键事实（协议来自 `magpie-community/plugins/packages/astudio`，MIT）：

  · 两种凭据彼此独立：模型凭据管对话 / 目录，网页会话管积分 / 签到；
  · 对话是 OpenAI Responses，必须翻译成 Chat 形状与 OpenAI chunk；
  · 签到以「每日登录赠送」GRANT 流水为唯一判据：没有流水就不算成功，
    complete 弹窗成功但流水没出现也只能如实报失败；
  · 只有模型凭据的账号不能签到（`ineligible`）。
"""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from server import config, db
from server.platforms import registry
from server.platforms.astudio import adapter as astudio_singleton
from server.platforms.astudio import catalog, client, constants as C, store
from server.platforms.astudio.adapter import AStudioAdapter
from server.platforms.base import PlatformError

_MODEL_TOKEN = 'model.jwt.token'
_COOKIE = 'ssoSessionId=sso-1; account_id=acc-42; token=web-token'


def _sse(*events: dict) -> bytes:
    return ''.join('data: ' + json.dumps(e, ensure_ascii=False) + '\n\n'
                   for e in events).encode('utf-8')


# DeepSeek 系模型的 DSML 令牌：`<｜｜DSML｜｜tool_calls>` / `<｜｜DSML｜｜invoke …>`。
# 竖线是全角 `｜`（U+FF5C），成对出现；用转义写出来，免得源码里出现一长串
# 看起来像乱码的字符。
_DSML = '<\uff5c\uff5cDSML\uff5c\uff5c'
_DSML_CLOSE = '</\uff5c\uff5cDSML\uff5c\uff5c'


def _dsml_call(name: str, **params: str) -> str:
    lines = [_DSML + 'tool_calls>', _DSML + f'invoke name="{name}">']
    for key, value in params.items():
        lines.append(_DSML + f'parameter name="{key}">{value}'
                     + _DSML_CLOSE + 'parameter>')
    lines.extend([_DSML_CLOSE + 'invoke>', _DSML_CLOSE + 'tool_calls>'])
    return '\n'.join(lines)


# DeepSeek 的**原生**特殊 token（不是 DSML）：分词器级 token，`▁` 是 U+2581，
# 竖线是全角 `｜`（U+FF5C）。开标签 `<｜｜tool▁…｜｜>`，闭标签 `</｜｜tool▁…｜｜>`。
_NATIVE_OPEN = '<\uff5c\uff5ctool\u2581'
_NATIVE_CLOSE = '</\uff5c\uff5ctool\u2581'


def _native_call(name: str, payload: str, *, wrap: bool = True) -> str:
    """`<｜｜tool▁calls▁begin｜｜>…` 一条调用的完整文本。"""
    body = (_NATIVE_OPEN + 'call\u2581begin\uff5c\uff5c>'
            + 'function' + _NATIVE_OPEN + 'sep\uff5c\uff5c>' + name + '\n'
            + payload
            + _NATIVE_CLOSE + 'call\u2581end\uff5c\uff5c>')
    if not wrap:
        return body
    return (_NATIVE_OPEN + 'calls\u2581begin\uff5c\uff5c>' + body
            + _NATIVE_CLOSE + 'calls\u2581end\uff5c\uff5c>')


def _tools(*names: str) -> list[dict]:
    return [{'type': 'function', 'function': {'name': name}}
            for name in names]


class FakeResponse:
    def __init__(self, chunks: list[bytes], status: int = 200) -> None:
        self._chunks = chunks
        self.status_code = status
        self.headers = {'content-type': 'text/event-stream'}
        self.text = ''
        self.closed = False

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


class AStudioStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)

    def test_parse_cookie(self) -> None:
        parsed = store.parse_cookie(_COOKIE)
        self.assertEqual(parsed['ssoSessionId'], 'sso-1')
        self.assertEqual(parsed['accountId'], 'acc-42')
        self.assertEqual(parsed['sessionToken'], 'web-token')

    def test_normalize_key_strips_bearer(self) -> None:
        self.assertEqual(store.normalize_key('Bearer abc'), 'abc')
        self.assertEqual(store.normalize_key('authorization: abc'), 'abc')

    def test_public_account_hides_credentials(self) -> None:
        saved = store.save_account({
            'uid': 'as_1', 'modelBearerToken': _MODEL_TOKEN,
            'sessionToken': 'web-token', 'accountId': 'acc-42',
            'ssoSessionId': 'sso-1'})
        public = store.public_account(saved)
        self.assertTrue(public['has_model_bearer_token'])
        self.assertTrue(public['has_session_token'])
        self.assertTrue(public['has_console_token'])
        self.assertNotIn(_MODEL_TOKEN, json.dumps(public, ensure_ascii=False))
        self.assertNotIn('web-token', json.dumps(public, ensure_ascii=False))

    def test_console_token_requires_session(self) -> None:
        public = store.public_account({
            'uid': 'as_2', 'modelBearerToken': _MODEL_TOKEN})
        self.assertFalse(public['has_console_token'])

    def test_usable_model_token_rejects_cookie(self) -> None:
        # 整段 Cookie 冒充模型凭据：不算对话凭据（否则界面显示正常、调用必失败）。
        self.assertEqual(store.usable_model_token(_COOKIE), '')
        self.assertEqual(store.usable_model_token(_MODEL_TOKEN), _MODEL_TOKEN)
        self.assertEqual(store.usable_model_token(''), '')
        self.assertEqual(store.usable_model_token(None), '')

    def test_public_account_treats_cookie_credential_as_missing(self) -> None:
        public = store.public_account({
            'uid': 'as_3', 'modelBearerToken': _COOKIE,
            'sessionToken': 'web-token', 'accountId': 'acc-42'})
        self.assertFalse(public['has_token'])
        self.assertFalse(public['has_model_bearer_token'])
        self.assertTrue(public['has_console_token'])
        # 凭据列不再显示那段 Cookie；前端在 `token_preview` 为空时退回
        # `console_token_preview`（见 PlatformAccountsPanel 的 credentialText）。
        self.assertEqual(public['token_preview'], '')
        self.assertEqual(public['console_token_preview'],
                         store.mask('web-token'))


class AStudioCatalogTest(unittest.TestCase):
    def test_seed_models_present(self) -> None:
        ids = [m['id'] for m in catalog.default_models()]
        self.assertIn('astronclaw-auto', ids)
        self.assertIn('spark-x2.6', ids)

    def test_from_catalog_filters_hidden(self) -> None:
        rows = catalog.from_catalog({'data': {'models': [
            {'slug': 'spark-x2.6', 'display_name': 'Spark-X2.6',
             'context_window': 1000, 'max_output_tokens': 100},
            {'slug': 'gone', 'visibility': 'hidden'},
            {'slug': 'noapi', 'supported_in_api': False},
        ]}})
        ids = [m['id'] for m in rows]
        self.assertIn('spark-x2.6', ids)
        self.assertNotIn('gone', ids)
        self.assertNotIn('noapi', ids)

    def test_extra_catalog_only_when_absent(self) -> None:
        rows = catalog.from_catalog({'data': {'models': [
            {'slug': 'xdeepseek-flash-in', 'display_name': 'DeepSeek-V4.1-Flash',
             'context_window': 1000, 'max_output_tokens': 100},
        ]}})
        ids = [m['id'] for m in rows]
        self.assertEqual(ids.count('xdeepseek-flash-in'), 1)

    def test_third_party_models_fill_reported_six_model_catalog(self) -> None:
        # plugins#2734：目录只给 6 个，桌面端列 11 个；第三方 4 个由 EXTRA 补位。
        reported = ('xopglm52', 'astronclaw-auto', 'xopdsv4flash0731in',
                    'xopdeepseekv4pro0813', 'spark-x2.6', 'spark-x2.6-4b')
        rows = catalog.from_catalog({'data': {'models': [
            {'slug': slug, 'display_name': slug, 'context_window': 4096,
             'max_output_tokens': 512, 'input_modalities': ['text'],
             'visibility': 'list', 'supported_in_api': True,
             'supported_reasoning_levels': [{'effort': 'high'}]}
            for slug in reported]}})
        by_id = {m['id']: m for m in rows}
        expected = {
            'zhipu/glm-5.4': 'GLM-5.4',
            'zhipu/glm-5.3': 'GLM-5.3',
            'zhipu/glm-5.3-flash': 'GLM-5.3-Flash',
            'moonshot/kimi-k2.8-preview': 'Kimi-K2.8-Preview',
        }
        self.assertTrue(set(reported).issubset(by_id))
        for slug, name in expected.items():
            item = by_id[slug]
            self.assertEqual(item['name'], name)
            self.assertTrue(item['reasoning'])
            self.assertEqual(item['context_length'], 1048576)
            self.assertEqual(item['max_tokens'], 100000)
            self.assertEqual(item['modalities'], ['text'])
        self.assertEqual(len(rows), 11)

    def test_third_party_extra_only_when_absent_and_seed_lists_them(self) -> None:
        third = ('zhipu/glm-5.4', 'zhipu/glm-5.3',
                 'zhipu/glm-5.3-flash', 'moonshot/kimi-k2.8-preview')
        self.assertTrue(set(third).issubset(
            {raw['slug'] for raw in C.SEED_MODELS}))
        extras = {raw['slug']: raw for raw in C.EXTRA_CATALOG}
        for slug in third:
            levels = extras[slug].get('supported_reasoning_levels') or []
            for level in ('none', 'high', 'max'):
                self.assertIn(level, [x['effort'] for x in levels])
        rows = catalog.from_catalog({'data': {'models': [
            {'slug': 'zhipu/glm-5.4', 'display_name': 'GLM-5.4（目录）',
             'context_window': 123, 'max_output_tokens': 45}]}})
        by_id = {m['id']: m for m in rows}
        self.assertEqual(by_id['zhipu/glm-5.4']['name'], 'GLM-5.4（目录）')
        self.assertEqual(by_id['zhipu/glm-5.4']['context_length'], 123)
        self.assertEqual([m['id'] for m in rows].count('zhipu/glm-5.4'), 1)
        # 隐藏/下架的第三方 slug 不复活。
        hidden = catalog.from_catalog({'data': {'models': [
            {'slug': 'zhipu/glm-5.3', 'visibility': 'hidden'}]}})
        self.assertNotIn('zhipu/glm-5.3', [m['id'] for m in hidden])

    def test_normalize_idempotent(self) -> None:
        once = catalog.normalize([{'slug': 'spark-x2.6'}])
        twice = catalog.normalize(once)
        self.assertEqual([m['id'] for m in once], [m['id'] for m in twice])


class AStudioClientTest(unittest.TestCase):
    def test_responses_body_moves_system_to_instructions(self) -> None:
        body = client.responses_body({
            'model': 'spark-x2.6',
            'messages': [{'role': 'system', 'content': 'be brief'},
                         {'role': 'user', 'content': 'hi'}],
            'max_tokens': 99,
        })
        self.assertEqual(body['instructions'], 'be brief')
        self.assertEqual(body['model'], 'spark-x2.6')
        self.assertEqual(body['max_output_tokens'], 99)
        self.assertTrue(body['stream'])
        self.assertEqual(body['input'][0]['role'], 'user')

    def test_responses_body_carries_user_when_given(self) -> None:
        """桌面端内置连接在体里放 `user: <uid>`（参考仓 astudio 0.2.11）。"""
        body = client.responses_body({'model': 'spark-x2.6', 'messages': []},
                                     'u-9')
        self.assertEqual(body['user'], 'u-9')
        self.assertNotIn('user', client.responses_body(
            {'model': 'spark-x2.6', 'messages': []}))

    def test_model_headers_carry_desktop_identity(self) -> None:
        headers = client._model_headers('tok')
        self.assertEqual(headers['clientType'], C.CLIENT_TYPE)
        self.assertEqual(headers['studioVersion'], C.STUDIO_VERSION)
        self.assertEqual(headers['Authorization'], 'Bearer tok')

    def test_model_uid_prefers_jwt_uid(self) -> None:
        """uid 以凭据 JWT 为准，手填 auth 的 uid 只是兜底。"""
        import base64
        payload = base64.urlsafe_b64encode(
            json.dumps({'uid': 'jwt-u'}).encode()).decode().rstrip('=')
        token = f'h.{payload}.s'
        self.assertEqual(client._model_uid({'key': token, 'uid': 'typed'}),
                         'jwt-u')
        self.assertEqual(client._model_uid({'key': 'not-a-jwt', 'uid': 'typed'}),
                         'typed')
        self.assertEqual(client._model_uid({}), '')
        self.assertEqual(client._model_uid({'key': 'x.', 'uid': ''}), '')

    def test_peek_stream_maps_no_order_to_429(self) -> None:
        """HTTP 200 流里正文之前的「no valid authorization」= 429 配额用尽。"""
        response = FakeResponse([_sse(
            {'type': 'response.created', 'response': {}},
            {'type': 'error',
             'error': {'message': 'no valid authorization: the account lacks '
                                  'an active order'}},
        )])

        async def run():
            return [e async for e in await client._peek_stream(response)]

        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(run())
        self.assertEqual(ctx.exception.status, 429)
        self.assertEqual(ctx.exception.code, 'quota_exceeded')
        self.assertIn('no valid authorization', ctx.exception.message)
        self.assertIn('配额', ctx.exception.message)

    def test_peek_stream_passes_through_to_first_answer(self) -> None:
        """开头事件（created）不吞：peek 后接回，正文事件一个不少。"""
        response = FakeResponse([_sse(
            {'type': 'response.created', 'response': {}},
            {'type': 'response.output_text.delta', 'delta': '答'},
            {'type': 'response.completed', 'response': {'usage': {}}},
        )])

        async def run():
            return [e async for e in await client._peek_stream(response)]

        kinds = [e.get('type') for e in asyncio.run(run())]
        self.assertEqual(kinds, ['response.created', 'response.output_text.delta',
                                 'response.completed'])

    def test_peek_stream_lets_late_error_through(self) -> None:
        """正文事件之后的错误不归 429（与上游「其余原样透传」一致）。"""
        response = FakeResponse([_sse(
            {'type': 'response.output_text.delta', 'delta': '答'},
            {'type': 'error', 'error': {'message': 'no valid authorization'}},
        )])

        async def run():
            return [e async for e in await client._peek_stream(response)]

        kinds = [e.get('type') for e in asyncio.run(run())]
        self.assertEqual(kinds, ['response.output_text.delta', 'error'])

    def test_chat_no_order_stream_raises_quota(self) -> None:
        response = FakeResponse([_sse(
            {'type': 'response.created', 'response': {}},
            {'type': 'response.failed',
             'response': {'error': {
                 'message': 'no valid authorization: the account lacks an '
                            'active order, has insufficient quota, or the '
                            'order is invalid'}}},
        )])

        async def fake_open(auth, payload, **kwargs):
            return response

        with mock.patch.object(client, '_open_responses', new=fake_open):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(client.chat({'key': 'k', 'uid': 'u'},
                                        {'model': 'xdeepseek-v4-pro',
                                         'messages': []}))
        self.assertEqual(ctx.exception.status, 429)
        self.assertEqual(ctx.exception.code, 'quota_exceeded')
        self.assertTrue(response.closed)      # 判失败也要关上游连接

    def test_open_chat_no_order_raises_quota(self) -> None:
        response = FakeResponse([_sse(
            {'type': 'error',
             'error': {'message': 'no valid authorization'}})])

        async def fake_open(auth, payload, **kwargs):
            return response

        with mock.patch.object(client, '_open_responses', new=fake_open):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(client.open_chat({'key': 'k'},
                                             {'model': 'xdeepseek-v4-pro'}))
        self.assertEqual(ctx.exception.status, 429)
        self.assertTrue(response.closed)

    def test_stream_translates_to_openai_chunks(self) -> None:
        response = FakeResponse([_sse(
            {'type': 'response.created', 'response': {}},
            {'type': 'response.output_text.delta', 'delta': '你'},
            {'type': 'response.reasoning_summary_text.delta', 'delta': '想'},
            {'type': 'response.output_text.delta', 'delta': '好'},
            {'type': 'response.completed',
             'response': {'usage': {'input_tokens': 3, 'output_tokens': 2}}},
        )])
        stream = client._AStudioStream(response, 'spark-x2.6')

        async def run():
            return [c async for c in stream.aiter_bytes()]

        text = b''.join(asyncio.run(run())).decode('utf-8')
        self.assertIn('"content": "你"', text)
        self.assertIn('"reasoning_content": "想"', text)
        self.assertIn('"finish_reason": "stop"', text)
        self.assertIn('"prompt_tokens": 3', text)
        self.assertIn('[DONE]', text)

    def test_stream_reports_failed_event(self) -> None:
        response = FakeResponse([_sse(
            {'type': 'response.failed',
             'response': {'error': {'message': '炸了'}}})])
        stream = client._AStudioStream(response, 'spark-x2.6')

        async def run():
            return [c async for c in stream.aiter_bytes()]

        text = b''.join(asyncio.run(run())).decode('utf-8')
        self.assertIn('炸了', text)
        self.assertIn('[DONE]', text)

    def test_chat_collects_non_stream(self) -> None:
        response = FakeResponse([_sse(
            {'type': 'response.output_text.delta', 'delta': '答'},
            {'type': 'response.completed',
             'response': {'usage': {'input_tokens': 1, 'output_tokens': 1}}},
        )])

        async def fake_open(auth, payload, **kwargs):
            return response

        with mock.patch.object(client, '_open_responses', new=fake_open):
            out = asyncio.run(client.chat({}, {'model': 'spark-x2.6',
                                               'messages': []}))
        self.assertEqual(out['choices'][0]['message']['content'], '答')
        self.assertEqual(out['object'], 'chat.completion')
        self.assertEqual(out['usage']['total_tokens'], 2)

    def test_chat_rescues_dsml_tool_call(self) -> None:
        # xdeepseek-flash-in 把调用写成 DSML 正文：客户端声明了 tools 时必须
        # 还原成结构化调用，正文只留模型真正说过的话。
        body = '先看目录。\n' + _dsml_call('bash', command='ls -la')
        response = FakeResponse([_sse(
            {'type': 'response.output_text.delta', 'delta': body},
            {'type': 'response.completed', 'response': {'usage': {}}},
        )])

        async def fake_open(auth, payload, **kwargs):
            return response

        with mock.patch.object(client, '_open_responses', new=fake_open):
            out = asyncio.run(client.chat({}, {
                'model': 'xdeepseek-flash-in', 'messages': [],
                'tools': _tools('bash')}))
        choice = out['choices'][0]
        message = choice['message']
        self.assertEqual(message['content'], '先看目录。')
        self.assertEqual(choice['finish_reason'], 'tool_calls')
        self.assertEqual(message['tool_calls'][0]['function']['name'], 'bash')
        self.assertEqual(
            json.loads(message['tool_calls'][0]['function']['arguments']),
            {'command': 'ls -la'})
        self.assertNotIn('DSML', json.dumps(message, ensure_ascii=False))

    def test_chat_keeps_text_when_no_tools_declared(self) -> None:
        # 没声明 tools 的请求里，DSML 文本就是正文，不能被改写（宁可漏不可错）。
        body = _dsml_call('bash', command='ls -la')
        response = FakeResponse([_sse(
            {'type': 'response.output_text.delta', 'delta': body},
            {'type': 'response.completed', 'response': {'usage': {}}},
        )])

        async def fake_open(auth, payload, **kwargs):
            return response

        with mock.patch.object(client, '_open_responses', new=fake_open):
            out = asyncio.run(client.chat({}, {'model': 'xdeepseek-flash-in',
                                               'messages': []}))
        message = out['choices'][0]['message']
        self.assertNotIn('tool_calls', message)
        self.assertIn('DSML', message['content'])

    def test_chat_rejects_degenerate_dsml(self) -> None:
        # 只有调用开头、没有闭合（参数被截断）：无法执行，也绝不能当正文下发。
        body = (_DSML + 'tool_calls>\n'
                + _DSML + 'invoke name="bash">\n')
        response = FakeResponse([_sse(
            {'type': 'response.output_text.delta', 'delta': body},
            {'type': 'response.completed', 'response': {'usage': {}}},
        )])

        async def fake_open(auth, payload, **kwargs):
            return response

        with mock.patch.object(client, '_open_responses', new=fake_open):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(client.chat({}, {
                    'model': 'xdeepseek-flash-in', 'messages': [],
                    'tools': _tools('bash')}))
        self.assertEqual(caught.exception.code, 'degenerate_tool_call')

    def test_chat_rescues_spaced_dsml_variant(self) -> None:
        # 线上样本的写法：令牌名前面多一个空格（`<｜｜DSML｜｜ calls>`），参数标签
        # 还带 `string="true"` 这类额外属性，且一个块里有多条 invoke。
        body = (_DSML + ' calls>\n'
                + _DSML + ' invoke name="shell">\n'
                + _DSML + ' parameter name="command" string="true">ls -la'
                + _DSML_CLOSE + ' parameter>\n'
                + _DSML_CLOSE + ' invoke>\n'
                + _DSML + ' invoke name="execute">\n'
                + _DSML + ' parameter name="code" string="true">console.log(1)'
                + _DSML_CLOSE + ' parameter>\n'
                + _DSML_CLOSE + ' invoke>\n'
                + _DSML_CLOSE + ' calls>')
        response = FakeResponse([_sse(
            {'type': 'response.output_text.delta', 'delta': body},
            {'type': 'response.completed', 'response': {'usage': {}}},
        )])

        async def fake_open(auth, payload, **kwargs):
            return response

        with mock.patch.object(client, '_open_responses', new=fake_open):
            out = asyncio.run(client.chat({}, {
                'model': 'xdeepseek-flash-in', 'messages': [],
                'tools': _tools('bash')}))
        message = out['choices'][0]['message']
        # `shell` / `execute` 都在 bash 同义组里，唯一命中时映射到已声明的
        # `bash`；`execute` 的 `code` 参数一并改名为 `command`。
        calls = message['tool_calls']
        self.assertEqual([c['function']['name'] for c in calls],
                         ['bash', 'bash'])
        self.assertEqual(json.loads(calls[0]['function']['arguments']),
                         {'command': 'ls -la'})
        self.assertEqual(json.loads(calls[1]['function']['arguments']),
                         {'command': 'console.log(1)'})
        self.assertFalse((message['content'] or '').strip())

    def test_stream_rescues_dsml_tool_call(self) -> None:
        body = '先看目录。\n' + _dsml_call('bash', command='ls -la') + '\n'
        response = FakeResponse([_sse(
            {'type': 'response.output_text.delta', 'delta': body},
            {'type': 'response.completed',
             'response': {'usage': {'input_tokens': 3, 'output_tokens': 2}}},
        )])
        stream = client._AStudioStream(response, 'xdeepseek-flash-in',
                                       tool_names=['bash'])

        async def run():
            return [c async for c in stream.aiter_bytes()]

        text = b''.join(asyncio.run(run())).decode('utf-8')
        self.assertIn('"tool_calls"', text)
        self.assertIn('"name": "bash"', text)
        self.assertIn('"finish_reason": "tool_calls"', text)
        self.assertNotIn('DSML', text)

    def test_chat_rescues_single_line_dsml(self) -> None:
        # 线上还会把整块 DSML 写成**一行**（令牌之间没有换行）。旧判据把这种
        # 块当成「同一行后面还有字」的散文举例放行，`_strip_tags` 剥掉标签后
        # **参数值直接漏成正文**（实测回复里出现 `ls -la` / `a.pyx=1`）。
        body = (_DSML + 'tool_calls>'
                + _DSML + 'invoke name="edit">'
                + _DSML + 'parameter name="path">a.py'
                + _DSML_CLOSE + 'parameter>'
                + _DSML + 'parameter name="content">x = 1'
                + _DSML_CLOSE + 'parameter>'
                + _DSML_CLOSE + 'invoke>'
                + _DSML_CLOSE + 'tool_calls>')
        response = FakeResponse([_sse(
            {'type': 'response.output_text.delta', 'delta': body},
            {'type': 'response.completed', 'response': {'usage': {}}},
        )])

        async def fake_open(auth, payload, **kwargs):
            return response

        with mock.patch.object(client, '_open_responses', new=fake_open):
            out = asyncio.run(client.chat({}, {
                'model': 'xdeepseek-flash-in', 'messages': [],
                'tools': _tools('edit')}))
        message = out['choices'][0]['message']
        self.assertFalse((message['content'] or '').strip())
        self.assertEqual(message['tool_calls'][0]['function']['name'], 'edit')
        self.assertEqual(
            json.loads(message['tool_calls'][0]['function']['arguments']),
            {'path': 'a.py', 'content': 'x = 1'})

    def test_chat_rescues_two_invokes_on_one_line(self) -> None:
        # 两条 invoke 写在同一行：第二条前面同一行是**上一条调用的脚手架**，
        # 不能当成「前面的正文」把第二条误判成举例丢掉。
        body = (_DSML + 'tool_calls>'
                + _DSML + 'invoke name="bash">'
                + _DSML + 'parameter name="command">ls'
                + _DSML_CLOSE + 'parameter>'
                + _DSML_CLOSE + 'invoke>'
                + _DSML + 'invoke name="read">'
                + _DSML + 'parameter name="path">a.py'
                + _DSML_CLOSE + 'parameter>'
                + _DSML_CLOSE + 'invoke>'
                + _DSML_CLOSE + 'tool_calls>')
        response = FakeResponse([_sse(
            {'type': 'response.output_text.delta', 'delta': body},
            {'type': 'response.completed', 'response': {'usage': {}}},
        )])

        async def fake_open(auth, payload, **kwargs):
            return response

        with mock.patch.object(client, '_open_responses', new=fake_open):
            out = asyncio.run(client.chat({}, {
                'model': 'xdeepseek-flash-in', 'messages': [],
                'tools': _tools('bash', 'read')}))
        calls = out['choices'][0]['message']['tool_calls']
        self.assertEqual([c['function']['name'] for c in calls],
                         ['bash', 'read'])

    def test_chat_drops_dsml_example_inside_prose(self) -> None:
        # 块前同一行已经有正文：这是在讲解格式。DSML 是协议令牌、不是正文，
        # 整块丢弃——绝不能把参数值（`ls -la`）漏进回复。
        body = ('我建议这样写：'
                + _DSML + 'tool_calls>'
                + _DSML + 'invoke name="bash">'
                + _DSML + 'parameter name="command">ls -la'
                + _DSML_CLOSE + 'parameter>'
                + _DSML_CLOSE + 'invoke>'
                + _DSML_CLOSE + 'tool_calls>')
        response = FakeResponse([_sse(
            {'type': 'response.output_text.delta', 'delta': body},
            {'type': 'response.completed', 'response': {'usage': {}}},
        )])

        async def fake_open(auth, payload, **kwargs):
            return response

        with mock.patch.object(client, '_open_responses', new=fake_open):
            out = asyncio.run(client.chat({}, {
                'model': 'xdeepseek-flash-in', 'messages': [],
                'tools': _tools('bash')}))
        message = out['choices'][0]['message']
        self.assertNotIn('tool_calls', message)
        self.assertIn('我建议这样写：', message['content'])
        self.assertNotIn('ls -la', message['content'])

    def test_stream_rescues_single_line_dsml(self) -> None:
        body = (_DSML + 'tool_calls>'
                + _DSML + 'invoke name="bash">'
                + _DSML + 'parameter name="command">ls -la'
                + _DSML_CLOSE + 'parameter>'
                + _DSML_CLOSE + 'invoke>'
                + _DSML_CLOSE + 'tool_calls>')
        response = FakeResponse([_sse(
            {'type': 'response.output_text.delta', 'delta': body},
            {'type': 'response.completed', 'response': {'usage': {}}},
        )])
        stream = client._AStudioStream(response, 'xdeepseek-flash-in',
                                       tool_names=['bash'])

        async def run():
            return [c async for c in stream.aiter_bytes()]

        text = b''.join(asyncio.run(run())).decode('utf-8')
        self.assertIn('"tool_calls"', text)
        self.assertIn('"finish_reason": "tool_calls"', text)
        # 参数值只该出现在 arguments 里，绝不能作为正文 delta 下发。
        content = ''.join(
            (frame['choices'][0]['delta'] or {}).get('content') or ''
            for frame in (json.loads(line[len('data: '):])
                          for line in text.split('\n')
                          if line.startswith('data: ') and '[DONE]' not in line))
        self.assertNotIn('ls -la', content)

    def test_chat_rescues_native_deepseek_tokens(self) -> None:
        # DeepSeek 的原生特殊 token（`<｜｜tool▁calls▁begin｜｜>` 族）是另一套
        # 形态，旧版一条都认不出来，整段原样漏进正文。
        body = _native_call('bash', '```json\n{"command": "ls -la"}\n```')
        response = FakeResponse([_sse(
            {'type': 'response.output_text.delta', 'delta': body},
            {'type': 'response.completed', 'response': {'usage': {}}},
        )])

        async def fake_open(auth, payload, **kwargs):
            return response

        with mock.patch.object(client, '_open_responses', new=fake_open):
            out = asyncio.run(client.chat({}, {
                'model': 'xdeepseek-flash-in', 'messages': [],
                'tools': _tools('bash')}))
        message = out['choices'][0]['message']
        self.assertFalse((message['content'] or '').strip())
        self.assertEqual(message['tool_calls'][0]['function']['name'], 'bash')
        self.assertEqual(
            json.loads(message['tool_calls'][0]['function']['arguments']),
            {'command': 'ls -la'})

    def test_chat_rescues_two_native_calls(self) -> None:
        body = (_native_call('bash', '{"command": "ls"}', wrap=False)
                + _native_call('read', '{"path": "a.py"}', wrap=False))
        response = FakeResponse([_sse(
            {'type': 'response.output_text.delta', 'delta': body},
            {'type': 'response.completed', 'response': {'usage': {}}},
        )])

        async def fake_open(auth, payload, **kwargs):
            return response

        with mock.patch.object(client, '_open_responses', new=fake_open):
            out = asyncio.run(client.chat({}, {
                'model': 'xdeepseek-flash-in', 'messages': [],
                'tools': _tools('bash', 'read')}))
        calls = out['choices'][0]['message']['tool_calls']
        self.assertEqual([c['function']['name'] for c in calls],
                         ['bash', 'read'])

    def test_stream_rescues_native_tokens(self) -> None:
        body = _native_call('bash', '{"command": "ls"}')
        response = FakeResponse([_sse(
            {'type': 'response.output_text.delta', 'delta': body},
            {'type': 'response.completed', 'response': {'usage': {}}},
        )])
        stream = client._AStudioStream(response, 'xdeepseek-flash-in',
                                       tool_names=['bash'])

        async def run():
            return [c async for c in stream.aiter_bytes()]

        text = b''.join(asyncio.run(run())).decode('utf-8')
        self.assertIn('"tool_calls"', text)
        content = ''.join(
            (frame['choices'][0]['delta'] or {}).get('content') or ''
            for frame in (json.loads(line[len('data: '):])
                          for line in text.split('\n')
                          if line.startswith('data: ') and '[DONE]' not in line))
        self.assertNotIn('tool\u2581', content)
        self.assertNotIn('function', content)

    def test_chat_truncated_native_call_leaks_nothing(self) -> None:
        # 上游把原生 token 调用截断（缺 `call▁end`）时，剩下的协议载荷
        # （`functionbash\n{"command": "ls`）绝不能漏成正文。
        body = ('我先看下目录。\n'
                + _NATIVE_OPEN + 'call\u2581begin\uff5c\uff5c>'
                + 'function' + _NATIVE_OPEN + 'sep\uff5c\uff5c>bash\n'
                + '{"command": "ls')
        response = FakeResponse([_sse(
            {'type': 'response.output_text.delta', 'delta': body},
            {'type': 'response.completed', 'response': {'usage': {}}},
        )])

        async def fake_open(auth, payload, **kwargs):
            return response

        with mock.patch.object(client, '_open_responses', new=fake_open):
            out = asyncio.run(client.chat({}, {
                'model': 'xdeepseek-flash-in', 'messages': [],
                'tools': _tools('bash')}))
        message = out['choices'][0]['message']
        self.assertEqual((message['content'] or '').strip(), '我先看下目录。')
        self.assertNotIn('tool\u2581', message['content'])
        self.assertNotIn('"command"', message['content'])

    def test_chat_native_placeholder_leaks_nothing(self) -> None:
        # 占位符参数（`{"command": "..."}`）是格式示例，不能执行；但原生 token
        # 是协议令牌，整段丢弃，不能剥掉令牌后把 `function bash` 漏成正文。
        body = _native_call('bash', '{"command": "..."}')
        response = FakeResponse([_sse(
            {'type': 'response.output_text.delta', 'delta': body},
            {'type': 'response.completed', 'response': {'usage': {}}},
        )])

        async def fake_open(auth, payload, **kwargs):
            return response

        with mock.patch.object(client, '_open_responses', new=fake_open):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(client.chat({}, {
                    'model': 'xdeepseek-flash-in', 'messages': [],
                    'tools': _tools('bash')}))
        self.assertEqual(ctx.exception.code, 'degenerate_tool_call')

    def test_read_daily_grant_matches_reason(self) -> None:
        async def fake_json(path, session, **kwargs):
            self.assertIn('points/details', path)
            self.assertIn('direction=CREDIT', path)
            return {'items': [
                {'direction': 'DEBIT', 'operation': 'GRANT',
                 'reason': C.DAILY_GRANT_REASON},
                {'direction': 'CREDIT', 'operation': 'GRANT',
                 'reason': C.DAILY_GRANT_REASON, 'amount': 30},
            ]}

        with mock.patch.object(client, '_studio_json', new=fake_json):
            grant = asyncio.run(client.read_daily_grant({}))
        self.assertEqual(grant['amount'], 30)


class _FakeMigrationClient:
    """按脚本回状态的假 httpx 客户端；记下每次请求。"""

    def __init__(self, statuses: list[int], sink: list[dict]) -> None:
        self._statuses = statuses
        self._sink = sink

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, *, headers, content):
        self._sink.append({'url': url, 'headers': dict(headers),
                           'body': json.loads(content.decode('utf-8'))})
        status = self._statuses.pop(0) if self._statuses else 500
        return _FakeResp(status)


class _FakeResp:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


def _jwt(claims: dict) -> str:
    import base64
    payload = base64.urlsafe_b64encode(
        json.dumps(claims).encode('utf-8')).decode('ascii').rstrip('=')
    return f'header.{payload}.sig'


class AStudioBillingMigrationTest(unittest.TestCase):
    """新计费迁移：请求形状、重试范围、每凭据每进程一次。"""

    def test_uid_from_model_token_prefers_jwt_claim(self) -> None:
        self.assertEqual(client.uid_from_model_token(_jwt({'uid': 'u-1'})), 'u-1')
        self.assertEqual(client.uid_from_model_token(_jwt({'sub': 'u-2'})), 'u-2')
        # 不是 JWT / 没有声明 → 空串，调用方再退回账号 uid。
        self.assertEqual(client.uid_from_model_token('model.jwt.token'), '')
        self.assertEqual(client.uid_from_model_token(_jwt({'nope': 1})), '')
        self.assertEqual(client.uid_from_model_token(''), '')

    def test_posts_bearer_uid_and_idempotency_key(self) -> None:
        seen: list[dict] = []

        def fake_http(*args, **kwargs):
            return _FakeMigrationClient([200], seen)

        with mock.patch.object(config, 'http_client', fake_http):
            ok = asyncio.run(client.migrate_billing('key-1', 'u-1'))
        self.assertTrue(ok)
        self.assertEqual(len(seen), 1)
        req = seen[0]
        self.assertEqual(req['url'], C.BILLING_MIGRATION_URL)
        self.assertEqual(req['headers']['Authorization'], 'Bearer key-1')
        self.assertEqual(req['body'], {'user_id': 'u-1'})
        self.assertTrue(req['headers']['Idempotency-Key'])

    def test_retries_transient_statuses_only(self) -> None:
        seen: list[dict] = []
        statuses = [429, 503, 200]

        def fake_http(*args, **kwargs):
            return _FakeMigrationClient(statuses, seen)

        with mock.patch.object(config, 'http_client', fake_http):
            self.assertTrue(asyncio.run(client.migrate_billing('key-1', 'u-1')))
        self.assertEqual(len(seen), 3)
        # 重试共用同一个 Idempotency-Key（上游按它去重）。
        self.assertEqual(len({r['headers']['Idempotency-Key'] for r in seen}), 1)

    def test_400_is_not_retried(self) -> None:
        seen: list[dict] = []

        def fake_http(*args, **kwargs):
            return _FakeMigrationClient([400], seen)

        with mock.patch.object(config, 'http_client', fake_http):
            self.assertFalse(asyncio.run(client.migrate_billing('key-1', 'u-1')))
        self.assertEqual(len(seen), 1)

    def test_missing_key_or_uid_never_calls_out(self) -> None:
        seen: list[dict] = []

        def fake_http(*args, **kwargs):
            return _FakeMigrationClient([200], seen)

        with mock.patch.object(config, 'http_client', fake_http):
            self.assertFalse(asyncio.run(client.migrate_billing('', 'u-1')))
            self.assertFalse(asyncio.run(client.migrate_billing('key-1', '')))
        self.assertEqual(seen, [])


class _FakeSyncResp:
    """同步响应的替身：`gw.json_or_none` 只读 `.text` 与 `.status_code`。"""

    def __init__(self, payload: object, status: int = 200) -> None:
        self.status_code = status
        self.text = '' if payload is None else json.dumps(
            payload, ensure_ascii=False)


class _FakeSyncClient:
    """同步 httpx 客户端的替身：记下请求，按脚本回响应。"""

    def __init__(self, responses: list[_FakeSyncResp],
                 sink: list[dict] | None = None) -> None:
        self._responses = responses
        self._sink = sink if sink is not None else []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, *, headers, **kwargs):
        self._sink.append({'url': url, 'headers': dict(headers)})
        return self._responses.pop(0)


class AStudioTokenExchangeTest(unittest.TestCase):
    """Cookie → 模型凭据换发：请求形状与失败口径。"""

    def test_posts_cookie_with_desktop_headers(self) -> None:
        sink: list[dict] = []
        fake = _FakeSyncClient([_FakeSyncResp(
            {'flag': True, 'code': 0,
             'data': {'modelBearerToken': 'exchanged.jwt.token'}})], sink)
        with mock.patch.object(client.httpx, 'Client', lambda **kw: fake):
            token = client.exchange_model_token_sync(
                {'ssoSessionId': 'sso-1', 'accountId': 'acc-42',
                 'token': 'web-token'})
        self.assertEqual(token, 'exchanged.jwt.token')
        self.assertEqual(len(sink), 1)
        req = sink[0]
        self.assertEqual(req['url'], C.STUDIO_API_BASE + C.BEARER_TOKEN_PATH)
        self.assertEqual(req['headers']['clientType'], C.CLIENT_TYPE)
        self.assertEqual(req['headers']['studioVersion'], C.STUDIO_VERSION)
        self.assertIn('ssoSessionId=sso-1', req['headers']['cookie'])
        self.assertIn('account_id=acc-42', req['headers']['cookie'])

    def test_missing_session_never_calls_out(self) -> None:
        sink: list[dict] = []
        fake = _FakeSyncClient([], sink)
        with mock.patch.object(client.httpx, 'Client', lambda **kw: fake):
            with self.assertRaises(PlatformError) as caught:
                client.exchange_model_token_sync({})
        self.assertEqual(caught.exception.code, 'no_cookie')
        self.assertEqual(sink, [])

    def test_401_is_login_expired(self) -> None:
        fake = _FakeSyncClient([_FakeSyncResp(None, status=401)])
        with mock.patch.object(client.httpx, 'Client', lambda **kw: fake):
            with self.assertRaises(PlatformError) as caught:
                client.exchange_model_token_sync(
                    {'ssoSessionId': 'sso-1', 'accountId': 'acc-42'})
        self.assertEqual(caught.exception.status, 401)
        self.assertEqual(caught.exception.code, 'login_expired')

    def test_envelope_without_token_is_error(self) -> None:
        fake = _FakeSyncClient([_FakeSyncResp({'flag': True, 'code': 0,
                                               'data': {}})])
        with mock.patch.object(client.httpx, 'Client', lambda **kw: fake):
            with self.assertRaises(PlatformError) as caught:
                client.exchange_model_token_sync(
                    {'ssoSessionId': 'sso-1', 'accountId': 'acc-42'})
        self.assertEqual(caught.exception.status, 502)


class AStudioAdapterTest(unittest.TestCase):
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
        self.adapter = AStudioAdapter()
        # 导入时只有 Cookie 会现场换发模型凭据；默认让换发失败，测试保持离线
        # （需要成功路径的用例自己再打一次桩）。
        self._exchange = mock.patch.object(
            client, 'exchange_model_token_sync',
            side_effect=PlatformError('离线测试：不换发', status=400,
                                      code='upstream_error'))
        self._exchange.start()
        self.addCleanup(self._exchange.stop)
        # 签到等待入账的轮询间隔压成 0，测试不等真时间。
        poll = mock.patch.object(__import__(
            'server.platforms.astudio.adapter', fromlist=['x']),
            '_LEDGER_POLL_SECONDS', 0.0)
        poll.start()
        self.addCleanup(poll.stop)

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db

    def _seed(self, **overrides) -> dict:
        data = {
            'uid': str(overrides.pop('uid', 'as_1')),
            'modelBearerToken': overrides.pop('modelBearerToken', _MODEL_TOKEN),
            'sessionToken': overrides.pop('sessionToken', 'web-token'),
            'accountId': overrides.pop('accountId', 'acc-42'),
            'ssoSessionId': overrides.pop('ssoSessionId', 'sso-1'),
        }
        data.update(overrides)
        store.save_account(data)
        return data

    def test_import_cookie_session_only(self) -> None:
        public = self.adapter.import_account({'cookie': _COOKIE})
        self.assertTrue(public['has_console_token'])
        self.assertTrue(public['has_session_token'])
        self.assertFalse(public['has_model_bearer_token'])
        raw = store.read_account(public['uid'])
        self.assertTrue(self.adapter.checkin_eligible(raw))
        # 换发失败不阻断导入：仍然是一条可签到的账号，且不谎报掉登录。
        self.assertEqual(raw['loginState'], '正常')
        self.assertEqual(raw['lastRefreshError'], '')

    def test_import_cookie_only_exchanges_model_token(self) -> None:
        with mock.patch.object(client, 'exchange_model_token_sync',
                               return_value='exchanged.jwt.token') as exchange:
            public = self.adapter.import_account({'cookie': _COOKIE})
        self.assertTrue(public['has_model_bearer_token'])
        self.assertTrue(public['has_console_token'])
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['modelBearerToken'], 'exchanged.jwt.token')
        self.assertEqual(raw['loginState'], '正常')
        self.assertEqual(raw['lastRefreshError'], '')
        # 传过去的就是从 Cookie 拆出来的网页会话。
        session = exchange.call_args.args[0]
        self.assertEqual(session['accountId'], 'acc-42')
        self.assertEqual(session['token'], 'web-token')
        self.assertEqual(session['ssoSessionId'], 'sso-1')

    def test_import_cookie_pasted_as_model_token_is_recovered(self) -> None:
        # 真实事故：用户把整段 Cookie 填进「模型凭据」框，落盘后调模型网关报
        # 「HMAC signature cannot be verified」。重新导入时应认回网页会话并
        # 换发出真正的 JWT，而不是把 Cookie 当 Bearer 存下去。
        with mock.patch.object(client, 'exchange_model_token_sync',
                               return_value='exchanged.jwt.token'):
            public = self.adapter.import_account({'key': _COOKIE})
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['modelBearerToken'], 'exchanged.jwt.token')
        self.assertTrue(raw['accountId'])
        self.assertTrue(self.adapter.checkin_eligible(raw))

    def test_import_expired_session_without_token_reports_login_expired(
            self) -> None:
        with mock.patch.object(
                client, 'exchange_model_token_sync',
                side_effect=PlatformError('会话已失效', status=401,
                                          code='login_expired')):
            public = self.adapter.import_account({'cookie': _COOKIE})
        self.assertFalse(public['has_model_bearer_token'])
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['loginState'], '登录已失效')
        self.assertIn('会话已失效', raw['lastRefreshError'])

    def test_import_keeps_existing_token_when_exchange_fails(self) -> None:
        # 重导入时只贴了新 Cookie：换发失败不能把旧的可用模型凭据抹掉。
        self._seed(uid='acc-42')
        with mock.patch.object(
                client, 'exchange_model_token_sync',
                side_effect=PlatformError('网络错误', status=502,
                                          code='upstream_error')):
            public = self.adapter.import_account({'cookie': _COOKIE})
        self.assertTrue(public['has_model_bearer_token'])
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['modelBearerToken'], _MODEL_TOKEN)
        self.assertEqual(raw['loginState'], '正常')

    def test_import_repaired_account_clears_stale_error(self) -> None:
        # 脏数据账号在盘上带着「HMAC … apikey not found」：换发成功后这条旧
        # 错误必须消失，否则前端按 `lastRefreshError` 把它判成「需处理」。
        self._seed(uid='acc-42', modelBearerToken=_COOKIE,
                   lastRefreshError='HMAC signature cannot be verified: '
                                    'apikey not found')
        with mock.patch.object(client, 'exchange_model_token_sync',
                               return_value='exchanged.jwt.token'):
            public = self.adapter.import_account({'cookie': _COOKIE})
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['modelBearerToken'], 'exchanged.jwt.token')
        self.assertEqual(raw['lastRefreshError'], '')
        self.assertEqual(public['login_state'], '正常')
        self.assertTrue(public['has_token'])

    def test_import_accepts_bearer_token_alias(self) -> None:
        # 管理页的说明与占位符教用户写 {"bearer_token": ...}；不认这个别名
        # 会把模型凭据悄悄丢掉，只落网页会话，账号因此只能签到、界面还会把
        # 它标成「已过期」。
        public = self.adapter.import_account(
            {'bearer_token': _MODEL_TOKEN, 'cookie': _COOKIE})
        self.assertTrue(public['has_model_bearer_token'])
        self.assertTrue(public['has_console_token'])
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['modelBearerToken'], _MODEL_TOKEN)

    def test_import_model_token_only_is_not_checkin_eligible(self) -> None:
        public = self.adapter.import_account({'modelBearerToken': _MODEL_TOKEN})
        self.assertTrue(public['has_model_bearer_token'])
        self.assertFalse(public['has_console_token'])
        raw = store.read_account(public['uid'])
        self.assertFalse(self.adapter.checkin_eligible(raw))
        # 批量签到拿到的也是这个 public_account：能力位为假必须判不可签。
        self.assertFalse(self.adapter.checkin_eligible(public))

    def test_checkin_eligible_accepts_public_account(self) -> None:
        public = self.adapter.import_account({'cookie': _COOKIE})
        self.assertTrue(public['has_console_token'])
        self.assertTrue(self.adapter.checkin_eligible(public))

    def test_import_requires_something(self) -> None:
        with self.assertRaises(PlatformError):
            self.adapter.import_account({'name': 'x'})

    def test_import_merges_credentials(self) -> None:
        first = self.adapter.import_account(
            {'accountId': 'acc-42', 'cookie': _COOKIE})
        second = self.adapter.import_account(
            {'uid': first['uid'], 'modelBearerToken': _MODEL_TOKEN})
        self.assertEqual(first['uid'], second['uid'])
        self.assertTrue(second['has_model_bearer_token'])
        self.assertTrue(second['has_console_token'])

    def test_checkin_ineligible_without_session(self) -> None:
        self._seed(sessionToken='', ssoSessionId='', accountId='')
        with self.assertRaises(PlatformError) as caught:
            asyncio.run(self.adapter.checkin('as_1'))
        self.assertEqual(caught.exception.code, 'no_cookie')

    def test_checkin_disabled_activity(self) -> None:
        self._seed()

        async def fake_config(session, **kwargs):
            return {'dailyLoginEnabled': False}

        with mock.patch.object(client, 'fetch_plan_config', new=fake_config):
            out = asyncio.run(self.adapter.checkin('as_1'))
        self.assertFalse(out['ok'])
        self.assertIn('没有每日登录积分活动', out['message'])

    def test_checkin_grant_already_present(self) -> None:
        self._seed()

        async def fake_config(session, **kwargs):
            return {'dailyLoginEnabled': True}

        async def fake_grant(session, **kwargs):
            return {'amount': 30, 'reason': C.DAILY_GRANT_REASON}

        with mock.patch.object(client, 'fetch_plan_config', new=fake_config), \
                mock.patch.object(client, 'read_daily_grant', new=fake_grant):
            out = asyncio.run(self.adapter.checkin('as_1'))
        self.assertTrue(out['ok'])
        self.assertTrue(out['already'])
        self.assertEqual(out['earned_credit'], 30)

    def test_checkin_claims_popup_then_reads_grant(self) -> None:
        self._seed()
        grants = [None, {'amount': 30, 'reason': C.DAILY_GRANT_REASON}]
        seen: dict = {}

        async def fake_config(session, **kwargs):
            return {'dailyLoginEnabled': True}

        async def fake_grant(session, **kwargs):
            return grants.pop(0) if grants else None

        async def fake_popups(session, **kwargs):
            return [{'componentType': C.DAILY_REWARD_DIALOG,
                     'popupId': 7, 'instanceKey': 'inst-1'}]

        async def fake_complete(session, popup, **kwargs):
            seen['popup'] = popup
            return {}

        with mock.patch.object(client, 'fetch_plan_config', new=fake_config), \
                mock.patch.object(client, 'read_daily_grant', new=fake_grant), \
                mock.patch.object(client, 'read_popups', new=fake_popups), \
                mock.patch.object(client, 'complete_popup', new=fake_complete):
            out = asyncio.run(self.adapter.checkin('as_1'))
        self.assertTrue(out['ok'])
        self.assertFalse(out['already'])
        self.assertEqual(out['earned_credit'], 30)
        self.assertEqual(seen['popup']['popupId'], 7)

    def test_checkin_popup_closed_but_no_grant_is_failure(self) -> None:
        self._seed()

        async def fake_config(session, **kwargs):
            return {'dailyLoginEnabled': True}

        async def fake_grant(session, **kwargs):
            return None

        async def fake_popups(session, **kwargs):
            return [{'componentType': C.DAILY_REWARD_DIALOG,
                     'popupId': 7, 'instanceKey': 'inst-1'}]

        async def fake_complete(session, popup, **kwargs):
            return {}

        with mock.patch.object(client, 'fetch_plan_config', new=fake_config), \
                mock.patch.object(client, 'read_daily_grant', new=fake_grant), \
                mock.patch.object(client, 'read_popups', new=fake_popups), \
                mock.patch.object(client, 'complete_popup', new=fake_complete):
            out = asyncio.run(self.adapter.checkin('as_1'))
        self.assertFalse(out['ok'])
        self.assertIn('流水未出现', out['message'])
        raw = store.read_account('as_1')
        self.assertEqual(raw['checkin']['last_result'], 'error')

    def test_checkin_no_pending_popup_is_not_success(self) -> None:
        self._seed()

        async def fake_config(session, **kwargs):
            return {'dailyLoginEnabled': True}

        async def fake_grant(session, **kwargs):
            return None

        async def fake_popups(session, **kwargs):
            return []

        with mock.patch.object(client, 'fetch_plan_config', new=fake_config), \
                mock.patch.object(client, 'read_daily_grant', new=fake_grant), \
                mock.patch.object(client, 'read_popups', new=fake_popups):
            out = asyncio.run(self.adapter.checkin('as_1'))
        self.assertFalse(out['ok'])
        self.assertIn('没有待领取', out['message'])

    def test_credits_from_points_balance(self) -> None:
        self._seed()

        async def fake_balance(session, **kwargs):
            return {'totalBalance': 1234.0, 'sparkTotalBalance': 1000.0}

        with mock.patch.object(client, 'fetch_balance', new=fake_balance):
            out = asyncio.run(self.adapter.credits('as_1'))
        self.assertEqual(out['credits'], 1234)
        self.assertEqual(out['remain'], 1234.0)
        self.assertEqual(out['unit'], 'credits')

    def test_credits_without_session_reports_error(self) -> None:
        self._seed(sessionToken='', ssoSessionId='', accountId='')
        with self.assertRaises(PlatformError):
            asyncio.run(self.adapter.credits('as_1'))

    def test_refresh_repairs_cookie_stored_as_model_token(self) -> None:
        # 历史脏数据（Cookie 存进了模型凭据字段）：刷新时当作没有模型凭据，
        # 用网页会话换发一份真正的 JWT 并落盘，那条 HMAC 报错也随之清掉。
        self._seed(modelBearerToken=_COOKIE,
                   lastRefreshError='HMAC signature cannot be verified: '
                                    'apikey not found')
        calls: list[str] = []

        async def fake_exchange(session, **kwargs):
            return 'fresh.jwt.token'

        async def fake_models(auth, **kwargs):
            calls.append(auth['key'])
            return []

        async def fake_balance(session, **kwargs):
            return {'totalBalance': 10.0}

        async def fake_membership(session, **kwargs):
            return {}

        with mock.patch.object(client, 'exchange_model_token', new=fake_exchange), \
                mock.patch.object(client, 'fetch_models', new=fake_models), \
                mock.patch.object(client, 'fetch_balance', new=fake_balance), \
                mock.patch.object(client, 'fetch_membership', new=fake_membership):
            asyncio.run(self.adapter.refresh_account('as_1'))
        raw = store.read_account('as_1')
        self.assertEqual(raw['modelBearerToken'], 'fresh.jwt.token')
        self.assertEqual(raw['lastRefreshError'], '')
        self.assertEqual(calls, ['fresh.jwt.token'])

    def test_refresh_exchange_failure_keeps_working_token(self) -> None:
        # 已有可用模型凭据时，换发失败（force 刷新）不该把账号判成失效。
        self._seed()
        seen: list[str] = []

        async def fake_exchange(session, **kwargs):
            raise PlatformError('会话已失效', status=401, code='login_expired')

        async def fake_models(auth, **kwargs):
            seen.append(auth['key'])
            return []

        async def fake_balance(session, **kwargs):
            return {'totalBalance': 10.0}

        async def fake_membership(session, **kwargs):
            return {}

        with mock.patch.object(client, 'exchange_model_token', new=fake_exchange), \
                mock.patch.object(client, 'fetch_models', new=fake_models), \
                mock.patch.object(client, 'fetch_balance', new=fake_balance), \
                mock.patch.object(client, 'fetch_membership', new=fake_membership):
            public = asyncio.run(self.adapter.refresh_account('as_1', force=True))
        self.assertTrue(public['has_model_bearer_token'])
        self.assertEqual(public['login_state'], '正常')
        self.assertEqual(seen, [_MODEL_TOKEN])

    def test_chat_via_gateway_uses_model_token(self) -> None:
        self._seed()
        seen: dict = {}

        async def fake_chat(auth, payload, **kwargs):
            seen['auth'] = auth
            return {'choices': [{'message': {'content': 'ok'}}], 'usage': {}}

        async def fake_migrate(key, uid, **kwargs):
            seen.setdefault('migrated', []).append((key, uid))
            return True

        with mock.patch.object(client, 'chat', new=fake_chat), \
                mock.patch.object(client, 'migrate_billing', new=fake_migrate):
            result = asyncio.run(self.adapter.chat(
                'spark-x2.6', {'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(seen['auth']['key'], _MODEL_TOKEN)
        self.assertEqual(seen['migrated'], [(_MODEL_TOKEN, 'as_1')])
        self.assertEqual(result.payload['choices'][0]['message']['content'],
                         'ok')

    def test_billing_migration_runs_once_per_credential(self) -> None:
        """同一个凭据的第一批并发请求共用一次迁移，之后不再发。"""
        self._seed()
        calls: list[tuple[str, str]] = []

        async def fake_chat(auth, payload, **kwargs):
            return {'choices': [{'message': {'content': 'ok'}}], 'usage': {}}

        async def fake_migrate(key, uid, **kwargs):
            calls.append((key, uid))
            return True

        with mock.patch.object(client, 'chat', new=fake_chat), \
                mock.patch.object(client, 'migrate_billing', new=fake_migrate):
            for _ in range(3):
                asyncio.run(self.adapter.chat(
                    'spark-x2.6', {'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(calls, [(_MODEL_TOKEN, 'as_1')])

    def test_billing_migration_failure_does_not_block_chat(self) -> None:
        self._seed()
        seen: dict = {}

        async def fake_chat(auth, payload, **kwargs):
            seen['auth'] = auth
            return {'choices': [{'message': {'content': 'ok'}}], 'usage': {}}

        async def fake_migrate(key, uid, **kwargs):
            return False

        with mock.patch.object(client, 'chat', new=fake_chat), \
                mock.patch.object(client, 'migrate_billing', new=fake_migrate):
            result = asyncio.run(self.adapter.chat(
                'spark-x2.6', {'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(seen['auth']['key'], _MODEL_TOKEN)
        self.assertEqual(result.payload['choices'][0]['message']['content'],
                         'ok')

    def test_capabilities_and_registry(self) -> None:
        self.assertTrue(self.adapter.supports_checkin)
        self.assertFalse(self.adapter.realm_aware)
        self.assertIs(registry.get('astudio'), astudio_singleton)
        self.assertEqual(registry.route_model('astudio/spark-x2.6'),
                         ('astudio', 'spark-x2.6', None))


class AStudioReplySaidTest(unittest.TestCase):
    """失败回复要带出应答自己的话，并遮住会话凭据（plugins#2342 / #2423）。"""

    _SESSION = {'token': 'web-token-123456', 'ssoSessionId': 'sso-123456789',
                'accountId': 'acc-123456789'}

    def _run(self, handler):
        import httpx

        def factory(timeout, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(handler))

        with mock.patch.object(config, 'http_client', new=factory):
            return asyncio.run(client._studio_json(
                C.POINTS_BALANCE_PATH, self._SESSION))

    def test_message_field_is_used_when_desc_missing(self) -> None:
        import httpx

        def handler(request):
            return httpx.Response(200, json={'flag': False, 'code': 1,
                                             'message': '每日登录失败'})

        with self.assertRaises(PlatformError) as caught:
            self._run(handler)
        self.assertIn('每日登录失败', caught.exception.message)

    def test_non_json_error_page_says_its_first_words(self) -> None:
        import httpx

        def handler(request):
            return httpx.Response(502, text='<html><title>502 Bad Gateway'
                                            '</title><body>nginx</body></html>')

        with self.assertRaises(PlatformError) as caught:
            self._run(handler)
        self.assertIn('502 Bad Gateway', caught.exception.message)
        self.assertNotIn('<', caught.exception.message)

    def test_session_secret_is_masked(self) -> None:
        import httpx

        def handler(request):
            return httpx.Response(200, json={
                'flag': False, 'code': 2,
                'message': 'bad sso=' + self._SESSION['ssoSessionId']})

        with self.assertRaises(PlatformError) as caught:
            self._run(handler)
        self.assertNotIn(self._SESSION['ssoSessionId'],
                         caught.exception.message)
        self.assertIn('***', caught.exception.message)


if __name__ == '__main__':
    unittest.main()
