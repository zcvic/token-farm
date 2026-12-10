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


if __name__ == '__main__':
    unittest.main()
