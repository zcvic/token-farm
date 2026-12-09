"""Tabbit 平台：账号存储、自定义 SSE 翻译、签到 / 用量与适配器策略。

全部离线：上游请求都替换成假实现，**不发出任何真实网络请求**。

钉住的关键事实（协议来自 `magpie-community/plugins/packages/tabbit`，MIT）：

  · 只有 `token` 一种凭据（JWT / 整段 Cookie），两个站点账号库独立；
  · 对话是三步自定义 SSE，必须翻译成 OpenAI chunk；
  · 签到按 `sign_in_result` 归类：`signed` = 刚签，`already_signed` = 今天已签，
    没见过的词如实报失败（不能猜成成功）；
  · 用量是周期百分比，不是绝对积分。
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
from server.platforms.base import PlatformError
from server.platforms.tabbit import adapter as tabbit_singleton
from server.platforms.tabbit import catalog, client, constants as C, store
from server.platforms.tabbit.adapter import TabbitAdapter

_TOKEN = 'header.eyJzdWIiOiJ1aWQtNDIifQ.sig'
_COOKIE = 'token=' + _TOKEN + '; user_id=uid-42'


def _sse(*frames: tuple[str, object]) -> bytes:
    out = []
    for event, data in frames:
        out.append(f'event: {event}\n')
        out.append('data: ' + json.dumps(data, ensure_ascii=False) + '\n\n')
    return ''.join(out).encode('utf-8')


class FakeResponse:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.closed = False

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


class TabbitStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)

    def test_parse_bare_jwt_and_cookie(self) -> None:
        self.assertEqual(store.parse_credentials(_TOKEN),
                         (_TOKEN, '', ''))
        self.assertEqual(store.parse_credentials(_COOKIE),
                         (_TOKEN, 'uid-42', ''))

    def test_parse_json(self) -> None:
        raw = json.dumps({'token': _TOKEN, 'userId': 'u1',
                          'site': 'https://web.tabbit.ai'})
        self.assertEqual(store.parse_credentials(raw),
                         (_TOKEN, 'u1', 'https://web.tabbit.ai'))

    def test_uid_of_token_reads_claims(self) -> None:
        self.assertEqual(store.uid_of_token(_TOKEN), 'uid-42')

    def test_public_account_masks_token(self) -> None:
        saved = store.save_account({'uid': 'tb_1', 'token': _TOKEN,
                                    'userId': 'uid-42'})
        public = store.public_account(saved)
        self.assertTrue(public['has_token'])
        self.assertNotIn(_TOKEN, json.dumps(public, ensure_ascii=False))
        self.assertEqual(public['realm'], 'cn')


class TabbitCatalogTest(unittest.TestCase):
    def test_seed_models_present(self) -> None:
        ids = [m['id'] for m in catalog.default_models()]
        self.assertIn('Default', ids)
        self.assertIn('DeepSeek-V4.1-Flash', ids)

    def test_raw_rows_become_models(self) -> None:
        rows = catalog.normalize([
            {'display_name': 'DeepSeek-V4.1-Flash', 'supports_images': True,
             'support_thinking': True},
            {'display_name': 'Default', 'supports_images': False,
             'support_thinking': True},
            {'display_name': 'Hidden', 'hidden': True},
        ])
        by_id = {m['id']: m for m in rows}
        self.assertIn('image', by_id['DeepSeek-V4.1-Flash']['modalities'])
        self.assertTrue(by_id['Default']['reasoning'])
        self.assertFalse(by_id['Default']['tool_call'])
        self.assertNotIn('Hidden', by_id)

    def test_normalize_is_idempotent(self) -> None:
        once = catalog.normalize([{'display_name': 'Default'}])
        twice = catalog.normalize(once)
        self.assertEqual([m['id'] for m in once], [m['id'] for m in twice])


class TabbitClientTest(unittest.TestCase):
    def test_cookie_header_from_bare_jwt(self) -> None:
        header = client._cookie_header({'key': _TOKEN, 'userId': 'uid-42'})
        self.assertIn(f'token={_TOKEN}', header)
        self.assertIn('user_id=uid-42', header)

    def test_cookie_header_kept_verbatim(self) -> None:
        self.assertEqual(client._cookie_header({'key': _COOKIE}), _COOKIE)

    def test_turn_deltas_thinking_and_text(self) -> None:
        body = _sse(
            ('assistant_message_started',
             {'payload': {'run_id': 'r1', 'message_id': 'm1'}}),
            ('event_message_chunk',
             {'payload': {'chunk_type': 'thinking',
                          'chunk_payload': {'reasoning_content': '想'}}}),
            ('assistant_message_delta',
             {'payload': {'chunk_payload': {'content': '你好'}}}),
            ('assistant_message_finished',
             {'payload': {'model_name': 'Default'}}),
            ('run_completed', {'payload': {}}),
        )
        response = FakeResponse([body])

        async def run():
            return [part async for part in client._turn_deltas(response)]

        parts = asyncio.run(run())
        kinds = [kind for kind, _ in parts]
        self.assertIn('thinking', kinds)
        self.assertIn('text', kinds)
        end = parts[-1][1]
        self.assertTrue(end['completed'])
        self.assertFalse(end['truncated'])
        self.assertEqual(end['text'], '你好')
        self.assertEqual(end['model'], 'Default')

    def test_turn_deltas_truncated_without_run_completed(self) -> None:
        body = _sse(('assistant_message_delta',
                     {'payload': {'chunk_payload': {'content': '半'}}}))
        response = FakeResponse([body])

        async def run():
            return [part async for part in client._turn_deltas(response)]

        parts = asyncio.run(run())
        self.assertTrue(parts[-1][1]['truncated'])

    def test_stream_translates_to_openai_chunks(self) -> None:
        body = _sse(
            ('event_message_chunk',
             {'payload': {'chunk_type': 'thinking',
                          'chunk_payload': {'reasoning_content': '想'}}}),
            ('assistant_message_delta',
             {'payload': {'chunk_payload': {'content': '你好'}}}),
            ('run_completed', {'payload': {}}),
        )
        stream = client._TabbitStream({}, 'room', FakeResponse([body]),
                                      'Default', None)

        async def run():
            return [chunk async for chunk in stream.aiter_bytes()]

        chunks = b''.join(asyncio.run(run())).decode('utf-8')
        self.assertIn('"reasoning_content": "想"', chunks)
        self.assertIn('"content": "你好"', chunks)
        self.assertIn('"finish_reason": "stop"', chunks)
        self.assertIn('[DONE]', chunks)

    def test_chat_collects_non_stream(self) -> None:
        body = _sse(
            ('assistant_message_delta',
             {'payload': {'chunk_payload': {'content': '答'}}}),
            ('run_completed', {'payload': {}}),
        )

        async def fake_room(auth, **kwargs):
            return 'room-1'

        async def fake_run(auth, room, payload, **kwargs):
            return None

        async def fake_join(auth, room, **kwargs):
            return FakeResponse([body])

        with mock.patch.object(client, '_create_room', new=fake_room), \
                mock.patch.object(client, '_run_turn', new=fake_run), \
                mock.patch.object(client, '_join', new=fake_join):
            out = asyncio.run(client.chat({}, {'model': 'Default',
                                               'messages': []}))
        self.assertEqual(out['choices'][0]['message']['content'], '答')
        self.assertEqual(out['object'], 'chat.completion')

    def test_flatten_keeps_last_user(self) -> None:
        text = client.flatten([
            {'role': 'system', 'content': 'be brief'},
            {'role': 'user', 'content': 'first'},
            {'role': 'assistant', 'content': 'ok'},
            {'role': 'user', 'content': 'last'},
        ])
        self.assertIn('last', text)
        self.assertIn('first', text)
        self.assertIn('[system]', text)


class TabbitAdapterTest(unittest.TestCase):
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
        self.adapter = TabbitAdapter()

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db

    def _seed(self, **overrides) -> dict:
        uid = str(overrides.pop('uid', 'tb_1'))
        data = {'uid': uid, 'token': overrides.pop('token', _TOKEN),
                'userId': overrides.pop('userId', 'uid-42')}
        data.update(overrides)
        store.save_account(data)
        return data

    def test_import_cookie_derives_uid(self) -> None:
        public = self.adapter.import_account({'cookie': _COOKIE})
        self.assertTrue(public['has_token'])
        self.assertEqual(public['user_id'], 'uid-42')
        self.assertEqual(public['uid'], 'uid-42')

    def test_import_requires_token(self) -> None:
        with self.assertRaises(PlatformError):
            self.adapter.import_account({'name': 'x'})

    def test_import_same_token_overwrites(self) -> None:
        first = self.adapter.import_account({'token': _TOKEN})
        second = self.adapter.import_account({'token': _TOKEN, 'name': 'n'})
        self.assertEqual(first['uid'], second['uid'])
        self.assertEqual(len(self.adapter.list_accounts()), 1)

    def test_import_normalizes_site(self) -> None:
        public = self.adapter.import_account(
            {'token': _TOKEN, 'site': 'https://web.tabbit.ai/x'})
        self.assertEqual(public['site'], 'https://web.tabbit.ai')

    def test_checkin_eligible_with_token(self) -> None:
        self.assertTrue(self.adapter.checkin_eligible({'token': _TOKEN}))
        self.assertFalse(self.adapter.checkin_eligible({'token': ''}))

    def test_checkin_eligible_accepts_public_account(self) -> None:
        # 批量签到传的是 public_account（没有明文 token），要看能力位。
        self.assertTrue(self.adapter.checkin_eligible({'has_token': True}))
        self.assertFalse(self.adapter.checkin_eligible({'has_token': False}))

    def test_checkin_already_signed(self) -> None:
        self._seed()

        async def fake_status(auth, **kwargs):
            return {'results': [{'scene_code': 'desktop_pet',
                                 'activity_open': True,
                                 'signed_today': True, 'signed_days': 1}]}

        with mock.patch.object(client, 'signin_status', new=fake_status):
            out = asyncio.run(self.adapter.checkin('tb_1'))
        self.assertTrue(out['ok'])
        self.assertTrue(out['already'])

    def test_checkin_claimed_with_reward(self) -> None:
        self._seed()

        async def fake_status(auth, **kwargs):
            return {'results': [{'scene_code': 'desktop_pet',
                                 'activity_open': True,
                                 'signed_today': False}]}

        async def fake_signin(auth, **kwargs):
            return {'results': [{'scene_code': 'desktop_pet',
                                 'sign_in_result': 'signed',
                                 'usage_reward_result': {'amount': 5}}]}

        with mock.patch.object(client, 'signin_status', new=fake_status), \
                mock.patch.object(client, 'signin', new=fake_signin):
            out = asyncio.run(self.adapter.checkin('tb_1'))
        self.assertTrue(out['ok'])
        self.assertFalse(out['already'])
        self.assertEqual(out['earned_credit'], 5)

    def test_checkin_unknown_word_reports_failure(self) -> None:
        self._seed()

        async def fake_status(auth, **kwargs):
            return {'results': [{'scene_code': 'desktop_pet',
                                 'activity_open': True,
                                 'signed_today': False}]}

        async def fake_signin(auth, **kwargs):
            return {'results': [{'sign_in_result': 'captcha_required'}]}

        with mock.patch.object(client, 'signin_status', new=fake_status), \
                mock.patch.object(client, 'signin', new=fake_signin):
            out = asyncio.run(self.adapter.checkin('tb_1'))
        self.assertFalse(out['ok'])
        self.assertIn('captcha_required', out['message'])
        raw = store.read_account('tb_1')
        self.assertEqual(raw['checkin']['last_result'], 'error')

    def test_checkin_closed_activity(self) -> None:
        self._seed()

        async def fake_status(auth, **kwargs):
            return {'results': [{'activity_open': False}]}

        with mock.patch.object(client, 'signin_status', new=fake_status):
            out = asyncio.run(self.adapter.checkin('tb_1'))
        self.assertFalse(out['ok'])
        self.assertIn('未开放', out['message'])

    def test_credits_from_usage_percentage(self) -> None:
        self._seed()

        async def fake_usage(auth, **kwargs):
            return {'usage_percentage': '12.18%'}, 'https://web.tabbit.com'

        with mock.patch.object(client, 'fetch_usage', new=fake_usage):
            out = asyncio.run(self.adapter.credits('tb_1'))
        self.assertEqual(out['used'], 12.18)
        self.assertEqual(out['credits'], 88)
        self.assertEqual(out['limit'], 100)

    def test_usage_without_token_reports_error(self) -> None:
        self._seed(token='')
        out = asyncio.run(self.adapter.usage('tb_1'))
        self.assertTrue(out['errors'])

    def test_chat_via_gateway_uses_token(self) -> None:
        self._seed()
        seen: dict = {}

        async def fake_chat(auth, payload, **kwargs):
            seen['auth'] = auth
            return {'choices': [{'message': {'content': 'ok'}}], 'usage': {}}

        with mock.patch.object(client, 'chat', new=fake_chat):
            result = asyncio.run(self.adapter.chat(
                'Default', {'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(seen['auth']['key'], _TOKEN)
        self.assertEqual(result.payload['choices'][0]['message']['content'],
                         'ok')

    def test_capabilities_and_registry(self) -> None:
        self.assertTrue(self.adapter.supports_checkin)
        self.assertTrue(self.adapter.supports_cookie_import)
        self.assertIs(registry.get('tabbit'), tabbit_singleton)
        self.assertEqual(registry.route_model('tabbit/Default'),
                         ('tabbit', 'Default', None))


if __name__ == '__main__':
    unittest.main()
