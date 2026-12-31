"""MoBook（墨宝）平台：账号存储、签名、墨滴 / 签到、目录与两条对话链路。

全部离线：上游请求都替换成假实现，**不发出任何真实网络请求**。

钉住的关键事实（协议来自 `magpie-community/plugins/packages/mobook`，MIT）：

  · 对话两条链路：有 API Key 走模型网关；只有网页 Cookie 走网页智能体会话
    （`/chat/new_session` → `/chat/chat_service` → 轮询 → `/chat/delete`）；
  · 墨滴 / 签到走签名网页接口，签名 = `MD5(排序 key+value + secret)`；
  · Cookie 必须整段（`_tk` + `_uid`），只给 `_tk` 报错；
  · 目录以网页在售清单（`/modelgw/v1/model-show`）为准，倍率来自
    `multiplier`；内置快照里不能留下已下架的 `deepseek-v3` / `deepseek-r1`。
"""
from __future__ import annotations

import asyncio
import base64
import datetime
import importlib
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
from server.platforms.mobook import adapter as mobook_singleton
from server.platforms.mobook import (catalog, client, client_identity as identity,
                                    constants as C, desktop, store)
from server.platforms.mobook.adapter import MoBookAdapter

_KEY = 'dcg-abcdefghijklmnop'
_COOKIE = '_tk=tk-abcdefgh; _uid=12345'


def _jwt_with_exp(exp: float) -> str:
    def seg(obj: dict) -> str:
        raw = json.dumps(obj, separators=(',', ':')).encode('utf-8')
        return base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')
    return f'{seg({"alg": "HS256"})}.{seg({"exp": int(exp)})}.sig'


def _jwt_with_app(app_id: object, *, exp: float | None = None) -> str:
    def seg(obj: dict) -> str:
        raw = json.dumps(obj, separators=(',', ':')).encode('utf-8')
        return base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')
    payload: dict = {'appId': str(app_id), 'userId': '105967'}
    if exp is not None:
        payload['exp'] = int(exp)
    return f'{seg({"alg": "HS256"})}.{seg(payload)}.sig'


class MoBookStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)

    def test_derive_uid_prefixed(self) -> None:
        uid = store.derive_uid(_KEY)
        self.assertTrue(uid.startswith('mb_'))

    def test_parse_session_cookie_and_json(self) -> None:
        self.assertEqual(store.parse_session(_COOKIE), ('tk-abcdefgh', '12345'))
        self.assertEqual(store.parse_session('{"_tk": "x", "_uid": "9"}'),
                         ('x', '9'))
        self.assertEqual(store.parse_session('bare-tk'), ('bare-tk', ''))

    def test_public_account_flags_both(self) -> None:
        saved = store.save_account({'uid': 'mb_1', 'apiKey': _KEY,
                                    'cookie': _COOKIE})
        public = store.public_account(saved)
        dumped = json.dumps(public, ensure_ascii=False)
        self.assertNotIn(_KEY, dumped)
        self.assertTrue(public['has_api_key'])
        self.assertTrue(public['has_console_token'])


class MoBookClientTest(unittest.TestCase):
    def test_sign_is_stable_and_upper(self) -> None:
        data = {'b': 2, 'a': 1}
        sig = client.sign_of(data, 1700000000000, '/x')
        self.assertEqual(sig, sig.upper())
        self.assertEqual(len(sig), 32)
        # 同样的输入稳定，改变请求体就变。
        self.assertEqual(sig, client.sign_of(data, 1700000000000, '/x'))
        self.assertNotEqual(sig, client.sign_of({'a': 1}, 1700000000000, '/x'))

    def test_sign_orders_keys(self) -> None:
        # 排序后 'a' 在 'b' 前：{"a":1,"b":2} 与 {"b":2,"a":1} 同签名。
        one = client.sign_of({'a': 1, 'b': 2}, 1, '/p')
        two = client.sign_of({'b': 2, 'a': 1}, 1, '/p')
        self.assertEqual(one, two)

    def test_sign_serialises_booleans_like_web(self) -> None:
        """网页 `String(true)` 是小写：`currentMonth:true` 的签名不能写成 True。"""
        data = {'userId': 1, 'currentMonth': True}
        sig = client.sign_of(data, 1700000000000, '/activity/queryUserActiveList')
        parts = (
            f'currentMonthtruepath/activity/queryUserActiveList'
            f'timestamp1700000000000userId1version{C.VERSION}'
        )
        import hashlib
        want = hashlib.md5(
            (parts + C.APP_SECRET).encode('utf-8')).hexdigest().upper()
        self.assertEqual(sig, want)

    def test_app_key_is_not_account_key(self) -> None:
        """网页公共常量不是账号 Key：不能拿去模型网关（会 401）。"""
        for value in (C.APP_KEY, C.APP_SECRET, C.APP_KEY.lower(),
                      f' {C.APP_KEY} ', f'"{C.APP_KEY}"'):
            self.assertFalse(C.is_account_key(value))
            self.assertEqual(client._auth_key({'key': value}), '')
        self.assertTrue(C.is_account_key(_KEY))
        self.assertEqual(client._auth_key({'key': _KEY}), _KEY)

    def test_token_needs_refresh_reads_jwt_exp(self) -> None:
        now = time.time()
        expired = _jwt_with_exp(now - 60)
        self.assertGreater(client.token_expires_at(expired), 0)
        self.assertTrue(client.token_needs_refresh(expired))
        self.assertTrue(client.token_needs_refresh(_jwt_with_exp(now + 60)))
        self.assertFalse(client.token_needs_refresh(_jwt_with_exp(now + 3600)))
        # 非 JWT（离线测试 / 粘贴的裸串）不猜，保持原行为。
        self.assertEqual(client.token_expires_at('tk-abcdefgh'), 0.0)
        self.assertFalse(client.token_needs_refresh('tk-abcdefgh'))

    def test_token_app_id_reads_jwt_app_id(self) -> None:
        self.assertEqual(client.token_app_id(_jwt_with_app(110)), 110)
        self.assertEqual(client.token_app_id(_jwt_with_app(100)), 100)
        # 非 JWT / 没有 appId → 0（按未知处理）。
        self.assertEqual(client.token_app_id('tk-abcdefgh'), 0)
        self.assertEqual(client.token_app_id(_jwt_with_exp(time.time() + 60)), 0)

    def test_web_call_forces_app_id_to_token_scope(self) -> None:
        """网页接口的 `_appId` / `appId` 必须与 user token 的 appId 完全一致。

        桌面端 botToken 换出来的 token 是 appId=110；若沿用旧的「固定 40」或
        映射后的 200，上游一律回 `Illegal authorization`（真机实测）。
        """
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen['query'] = dict(request.url.params)
            seen['body'] = json.loads(request.content.decode('utf-8'))
            return httpx.Response(200, json={'code': 0, 'data': {'ok': True}})

        def fake_http(*args, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(handler))

        token = _jwt_with_app(110)
        with mock.patch.object(config, 'http_client', fake_http):
            out = asyncio.run(client._web_call(
                '/activity/getUserCheckinActivity', tk=token, uid='105967',
                data={'userId': 105967, 'appId': 40, '_appId': 40,
                      'appVersion': '0.6.0'}, app_id=40))
        self.assertEqual(out, {'ok': True})
        self.assertEqual(seen['query'].get('_appId'), '110')
        self.assertEqual(seen['body'].get('_appId'), 110)
        self.assertEqual(seen['body'].get('appId'), 110)
        # token 解不出 appId 时才退回入参（这里入参 40 → 老行为不变）。
        seen.clear()
        with mock.patch.object(config, 'http_client', fake_http):
            asyncio.run(client._web_call('/x', tk='tk-abcdefgh', uid='1'))
        self.assertEqual(seen['body'].get('_appId'), C.APP_ID)

    def test_parse_models_list(self) -> None:
        self.assertEqual(
            [m['id'] for m in client._parse_models(
                {'data': [{'id': 'a'}, {'id': 'b'}]})], ['a', 'b'])

    def test_prompt_from_messages(self) -> None:
        prompt = client.prompt_from_messages([
            {'role': 'system', 'content': 'be brief'},
            {'role': 'user', 'content': [{'type': 'text', 'text': 'hi'}]},
            {'role': 'tool', 'content': 'ignored'},
            {'role': 'assistant', 'content': 'hello'},
        ])
        self.assertEqual(prompt, '（系统设定）be brief\n\nhi\n\n（助手先说过的）hello')

    def test_pick_api_key_shapes(self) -> None:
        """getApiKeyConfigDetail openClawProviders shapes all yield key."""
        self.assertEqual(client._pick_api_key(
            {'apiKey': 'dcg-abc', 'baseUrl': 'https://model-gateway.shuwenda.com/v1'}),
            'dcg-abc')
        self.assertEqual(client._pick_api_key([{'apiKey': 'dcg-def'}]), 'dcg-def')
        self.assertEqual(client._pick_api_key(
            {'deepseek': {'apiKey': 'dcg-nested'}}), 'dcg-nested')
        self.assertEqual(client._pick_api_key({'apiKey': C.APP_KEY}), '')
        self.assertEqual(client._pick_api_key(None), '')

    def test_fetch_api_key_tries_web_then_desktop(self) -> None:
        calls: list[int] = []

        async def fake_call(path, *, tk, uid, data=None, method='POST',
                            proxy=None, timeout=0, app_id=None, platform=None,
                            **kw):
            calls.append(app_id)
            if app_id == C.APP_ID:
                return {'openClawProviders': None}
            return {'openClawProviders': {'apiKey': 'dcg-from-desktop'}}

        with mock.patch.object(client, '_web_call', new=fake_call):
            key = asyncio.run(client.fetch_api_key('tk', '42', timeout=5))
        self.assertEqual(key, 'dcg-from-desktop')
        self.assertEqual(calls, [C.APP_ID, C.DESKTOP_APP_ID])

    def test_fetch_api_key_both_empty_returns_empty(self) -> None:
        async def fake_null(*a, **kw):
            return {'openClawProviders': None}

        with mock.patch.object(client, '_web_call', new=fake_null):
            key = asyncio.run(client.fetch_api_key('tk', '42', timeout=5))
        self.assertEqual(key, '')

    def test_assistant_text_takes_last_non_empty_and_final(self) -> None:
        rows = [
            {'message_id': 3, 'message_type': 2, 'state': 'final',
             'message_content': '{"text": ""}'},
            {'message_id': 2, 'message_type': 2, 'state': 'chunk',
             'message_content': '{"text": "完整回答"}'},
            {'message_id': 1, 'message_type': 1, 'state': 'chunk',
             'message_content': '{"text": "用户问题"}'},
        ]
        self.assertEqual(client.assistant_text(rows), ('完整回答', True))

    def test_unavailable_model_detected(self) -> None:
        rows = [{'message_id': 1, 'message_type': 2, 'state': 'final',
                 'message_content': json.dumps(
                     {'text': '当前选择的模型暂时无法使用，请更换可用模型后重新发送。'},
                     ensure_ascii=False)}]
        text, final = client.assistant_text(rows)
        self.assertTrue(final)
        self.assertTrue(client._unavailable(text))

    def test_quota_1003_in_http_200_web_envelope_is_402(self) -> None:
        """网页接口 HTTP 200 + code=1003 必须判成额度耗尽，而不是 400/成功。"""
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={
                'code': 1003, 'message': '1003-额度不足请充值',
                'success': False})

        def fake_http(*args, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(handler))

        with mock.patch.object(config, 'http_client', fake_http):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(client._web_call('/x', tk='tk-1', uid='1'))
        self.assertEqual(ctx.exception.status, 402)
        self.assertEqual(ctx.exception.code, 'credits_exhausted')
        self.assertIn('1003', ctx.exception.message)

    def test_quota_1003_in_http_200_chat_json_is_402(self) -> None:
        """模型网关非流式 HTTP 200 + 业务错误信封不能被当成 200 成功返回。"""
        async def fake_chat_json(*args, **kwargs):
            return {'code': 1003, 'message': '1003-额度不足请充值'}

        with mock.patch.object(client.gw, 'chat_json', new=fake_chat_json):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(client.chat(
                    {'key': _KEY, 'tk': '', 'uid': ''},
                    {'model': 'booksgpt',
                     'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(ctx.exception.status, 402)
        self.assertEqual(ctx.exception.code, 'credits_exhausted')
        self.assertIn('1003', ctx.exception.message)

    def test_quota_1003_in_http_200_stream_head_is_402(self) -> None:
        """模型网关流式 HTTP 200 的 error / 1003 首帧要在返回流前判成 402。"""
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                content='data: {"code":1003,"message":"1003-额度不足请充值"}\n\n',
                headers={'content-type': 'text/event-stream'})

        def fake_http(*args, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(handler))

        with mock.patch.object(config, 'http_client', fake_http):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(client.open_chat(
                    {'key': _KEY, 'tk': '', 'uid': ''},
                    {'model': 'booksgpt', 'stream': True,
                     'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(ctx.exception.status, 402)
        self.assertEqual(ctx.exception.code, 'credits_exhausted')

    def test_normal_stream_head_is_replayed_intact(self) -> None:
        body = ('data: {"id":"c1","choices":[{"delta":{"content":"hi"}}]}\n\n'
                'data: [DONE]\n\n')

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=body,
                                  headers={'content-type': 'text/event-stream'})

        def fake_http(*args, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(handler))

        async def collect() -> bytes:
            stream = await client.open_chat(
                {'key': _KEY, 'tk': '', 'uid': ''},
                {'model': 'booksgpt', 'stream': True,
                 'messages': [{'role': 'user', 'content': 'hi'}]})
            try:
                return b''.join([chunk async for chunk in stream.aiter_bytes()])
            finally:
                await stream.aclose()

        with mock.patch.object(config, 'http_client', fake_http):
            self.assertEqual(asyncio.run(collect()), body.encode('utf-8'))

    def test_quota_reply_in_agent_session_is_402(self) -> None:
        """网页智能体把 1003 文案当正文返回时同样按额度耗尽处理。"""
        rows = [{'message_id': 1, 'message_type': 2, 'state': 'final',
                 'message_content': json.dumps(
                     {'text': '1003-额度不足请充值'}, ensure_ascii=False)}]
        self.assertTrue(client._quota_reply('1003-额度不足请充值'))
        self.assertFalse(client._quota_reply('普通回答'))
        ctx = {'tk': 'tk', 'uid': '1', 'model': 'booksgpt', 'agent_id': 13,
               'session_id': 9, 'bot': None}

        async def fake_call(*args, **kwargs):
            return rows

        async def run():
            gen = client._poll_deltas(ctx, proxy=None, timeout=5)
            await gen.__anext__()

        with mock.patch.object(client, '_web_call', new=fake_call), \
                mock.patch.object(client, '_delete_session', new=mock.AsyncMock()), \
                mock.patch.object(client.C, 'AGENT_POLL_INTERVAL', 0):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(run())
        self.assertEqual(caught.exception.status, 402)
        self.assertEqual(caught.exception.code, 'credits_exhausted')

    def test_growth_tasks_and_active_rewards_endpoints(self) -> None:
        """成长任务 / 活跃奖励 / 补签：路径、请求体与归一化字段。"""
        calls: list[tuple[str, dict]] = []

        async def fake_call(path, *, tk, uid, data=None, method='POST',
                            proxy=None, timeout=0, **kwargs):
            calls.append((path, dict(data or {})))
            if path == C.QUERY_TASK_LIST_PATH:
                return [{
                    'activity': {'activityId': 11,
                                 'activityName': '每日对话',
                                 'description': '发送一条消息',
                                 'activityType': 2},
                    'activityRule': {'ruleType': 12,
                                     'benefit': {'point': 30},
                                     'condition': {'totalCounts': 1,
                                                   'currentCounts': 0}},
                    'userTaskRecord': {'id': 99, 'status': 2,
                                       'ext': '{"point":30}'},
                }]
            if path == C.ADD_USER_TASK_PATH:
                return {'activity': {'activityId': 11,
                                     'activityName': '每日对话'},
                        'activityRule': {'ruleType': 12,
                                         'benefit': {'point': 30}},
                        'userTaskRecord': {'id': 99, 'status': 1}}
            if path == C.EARN_USER_TASK_POINT_PATH:
                return {'activity': {'activityId': 11,
                                     'activityName': '每日对话'},
                        'activityRule': {'benefit': {'point': 30}},
                        'userTaskRecord': {
                            'id': 99, 'status': 3,
                            'ext': {'point': 30, 'totalCounts': 1}}}
            if path == C.ACTIVE_STAT_PATH:
                return {'userActiveStat': {
                            'id': 7, 'activeDays': 5, 'makeupCardCounts': 2,
                            'redeemCounts': 0},
                        'userActiveReward': None}
            if path == C.ACTIVE_REWARD_LIST_PATH:
                return [{'id': 21, 'type': 1, 'status': 1,
                         'ext': '{"point":50,"makeupCardCounts":1}'}]
            if path == C.REDEEM_ACTIVE_REWARD_PATH:
                return {'id': 21, 'type': 1, 'status': 2,
                        'ext': {'point': 50, 'makeupCardCounts': 1}}
            if path == C.MAKEUP_ACTIVE_RECORD_PATH:
                return {'makeup': True}
            return None

        with mock.patch.object(client, '_web_call', new=fake_call):
            tasks = asyncio.run(client.fetch_tasks('tk', '12345'))
            added = asyncio.run(client.accept_task('tk', '12345', 11))
            earned = asyncio.run(
                client.claim_task_points('tk', '12345', 99, 11))
            stat = asyncio.run(client.fetch_active_stat('tk', '12345'))
            rewards = asyncio.run(
                client.fetch_active_rewards('tk', '12345', 7))
            redeemed = asyncio.run(
                client.redeem_active_reward('tk', '12345', 7, 21))
            makeup = asyncio.run(
                client.makeup_active_record('tk', '12345',
                                            '2026-12-23T00:00:00'))

        self.assertEqual(tasks[0]['status'], 'claimable')
        self.assertEqual(tasks[0]['reward_points'], 30)
        self.assertEqual(tasks[0]['activity_id'], 11)
        self.assertEqual(tasks[0]['user_task_id'], 99)
        self.assertEqual(added['status'], 'doing')
        self.assertEqual(earned['status'], 'claimed')
        self.assertEqual(earned['claimed_points'], 30)
        self.assertEqual(stat['stat_id'], 7)
        self.assertEqual(stat['active_days'], 5)
        self.assertEqual(stat['makeup_cards'], 2)
        self.assertEqual(rewards[0]['status'], 'available')
        self.assertEqual(rewards[0]['ink_drops'], 50)
        self.assertEqual(rewards[0]['makeup_cards'], 1)
        self.assertEqual(redeemed['status'], 'redeemed')
        self.assertEqual(makeup, {'makeup': True})
        paths = [path for path, _ in calls]
        self.assertEqual(paths, [
            C.QUERY_TASK_LIST_PATH, C.ADD_USER_TASK_PATH,
            C.EARN_USER_TASK_POINT_PATH, C.ACTIVE_STAT_PATH,
            C.ACTIVE_REWARD_LIST_PATH, C.REDEEM_ACTIVE_REWARD_PATH,
            C.MAKEUP_ACTIVE_RECORD_PATH])
        bodies = {path: data for path, data in calls}
        self.assertEqual(bodies[C.ADD_USER_TASK_PATH],
                         {'userId': 12345, 'activityId': 11})
        self.assertEqual(bodies[C.EARN_USER_TASK_POINT_PATH],
                         {'userId': 12345, 'userTaskId': 99,
                          'activityId': 11})
        self.assertEqual(bodies[C.ACTIVE_REWARD_LIST_PATH],
                         {'userActiveStatId': 7})
        self.assertEqual(bodies[C.REDEEM_ACTIVE_REWARD_PATH],
                         {'userActiveStatId': 7,
                          'userActiveRewardId': 21})
        self.assertEqual(bodies[C.MAKEUP_ACTIVE_RECORD_PATH],
                         {'userId': 12345,
                          'makeupTime': '2026-12-23T00:00:00'})

    def test_checkin_activity_app_scope_and_version(self) -> None:
        """桌面端签到：`appId/_appId` 用桌面作用域并带上 `appVersion`。"""
        calls: list[tuple[str, dict]] = []

        async def fake_call(path, *, tk, uid, data=None, **kwargs):
            calls.append((path, dict(data or {})))
            if path == C.CHECKIN_ACTIVITY_PATH:
                return {
                    'activity': {'activityId': 41, 'activityName': '领墨滴',
                                 'startTime': '2026-12-01 00:00:00',
                                 'endTime': '2026-12-31 23:59:59'},
                    'checkinStat': {'checkinStatus': 0, 'checkinDays': 2,
                                    'totalPoints': 1000},
                    'activityRule': {
                        'benefit': {'point': 500, 'previousPoint': 100},
                        'condition': {'productName': '体验官'},
                    },
                }
            if path == C.CHECKIN_CLAIM_PATH:
                return {
                    'activity': {'activityId': 41, 'activityName': '领墨滴'},
                    'checkinStat': {'checkinStatus': 1, 'checkinDays': 3,
                                    'totalPoints': 1500},
                    'activityRule': {'benefit': {'point': 500}},
                }
            return None

        with mock.patch.object(client, '_web_call', new=fake_call):
            activity = asyncio.run(client.checkin_activity(
                'tk', '12345', app_id=200, app_version='0.5.14'))
            claimed = asyncio.run(client.claim_checkin(
                'tk', '12345', 41, app_version='0.5.14'))

        self.assertEqual(activity['claimedToday'], False)
        self.assertEqual(activity['dailyAmount'], 500)
        self.assertEqual(activity['previousPoint'], 100)
        self.assertEqual(activity['productName'], '体验官')
        self.assertEqual(activity['endTime'], '2026-12-31 23:59:59')
        updated = client.parse_checkin_activity(claimed)
        self.assertEqual(updated['claimedToday'], True)
        self.assertEqual(updated['claimedDays'], 3)
        self.assertEqual(updated['totalClaimed'], 1500)
        bodies = [data for _, data in calls]
        self.assertEqual(bodies[0], {
            'userId': 12345, 'appId': 200, '_appId': 200,
            'appVersion': '0.5.14'})
        self.assertEqual(bodies[1], {
            'userId': 12345, 'activityId': 41, 'appVersion': '0.5.14'})

    def test_claim_checkin_empty_data_is_failure(self) -> None:
        async def fake_call(path, *, tk, uid, data=None, **kwargs):
            return None

        with mock.patch.object(client, '_web_call', new=fake_call):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(client.claim_checkin('tk', '12345', 41))
        self.assertEqual(caught.exception.code, 'bad_upstream')
        self.assertIn('领取失败', caught.exception.message)

    def test_fetch_tasks_platform_and_metadata(self) -> None:
        """小程序平台带 appId；任务行补 path / 二维码 / 规则名 / 进度默认 0。"""
        calls: list[dict] = []

        async def fake_call(path, *, tk, uid, data=None, **kwargs):
            calls.append(dict(data or {}))
            return [{
                'activity': {'activityId': 44, 'activityName': '关注公众号',
                             'description': '关注并登录小程序', 'activityType': 11,
                             'status': 1,
                             'startTime': '2026-01-01 00:00:00',
                             'endTime': '2099-01-01 00:00:00'},
                'activityRule': {
                    'ruleType': 26, 'benefit': {'point': 500},
                    'condition': {
                        'totalCounts': 1, 'qrCodeUrl': 'https://x/qr.png',
                        'productName': '墨宝', 'agentId': 16, 'productId': 9},
                },
                'userTaskRecord': {'id': None, 'status': 0},
            }]

        with mock.patch.object(client, '_web_call', new=fake_call):
            web = asyncio.run(client.fetch_tasks('tk', '12345'))
            ios = asyncio.run(client.fetch_tasks(
                'tk', '12345', platform='ios', app_version='0.5.14'))
            mobile = asyncio.run(client.fetch_tasks(
                'tk', '12345', platform='android'))

        self.assertEqual(calls[0], {'userId': 12345, 'platform': 'web'})
        self.assertEqual(calls[1], {
            'userId': 12345, 'platform': 'ios', 'appVersion': '0.5.14',
            'appId': 70, '_appId': 70})
        self.assertEqual(calls[2], {
            'userId': 12345, 'platform': 'android',
            'appId': 60, '_appId': 60})
        row = web[0]
        self.assertEqual(row['rule_code'], 'follow_official_account')
        self.assertEqual(row['rule_name'], '关注公众号')
        self.assertEqual(row['qr_code_url'], 'https://x/qr.png')
        self.assertEqual(row['product_name'], '墨宝')
        self.assertEqual(row['agent_id'], 16)
        self.assertEqual(row['product_id'], 9)
        self.assertEqual(row['progress_current'], 0)
        self.assertEqual(row['progress_target'], 1)
        self.assertEqual(ios[0]['progress_current'], 0)

    def test_normalize_active_reward_idempotent_and_locked(self) -> None:
        raw = {'id': 332274, 'type': 3, 'status': 0,
               'ext': {'point': 15000, 'makeupCardCounts': 1}}
        once = client.normalize_active_reward(raw)
        twice = client.normalize_active_reward(once)
        self.assertEqual(once['status'], 'locked')
        self.assertEqual(once['status_code'], 0)
        self.assertEqual(once['unlock_days'], 28)
        self.assertFalse(once['reached'])
        self.assertEqual(twice['status'], 'locked')
        self.assertEqual(twice['status_code'], 0)
        self.assertEqual(twice['unlock_days'], 28)
        self.assertFalse(twice['available'])
        avail = client.normalize_active_reward({
            'id': 1, 'type': 1, 'status': 1,
            'ext': '{"point":50,"makeupCardCounts":1}'})
        self.assertEqual(avail['status'], 'available')
        self.assertEqual(avail['unlock_days'], 7)
        self.assertTrue(avail['reached'])

    def test_harness_question_reads_ask_user_chain(self) -> None:
        """智能体反问用户时正文为空、没有 final：问题只在 thought_chain 里。"""
        chain = [{
            'title': 'ask_user_question', 'status': 'start_stream',
            'type': 'tool-call',
            'content': json.dumps({
                'question': '你想让我做什么？',
                'options': [{'label': '聊一聊'}, {'label': '写点东西'}],
            }, ensure_ascii=False),
        }]
        rows = [
            {'message_id': 2, 'message_type': 2, 'state': '',
             'message_content': '{"text": ""}',
             'thought_chain': json.dumps(chain, ensure_ascii=False)},
            {'message_id': 1, 'message_type': 1, 'state': '',
             'message_content': '{"text": "1"}'},
        ]
        question = client.harness_question(rows)
        self.assertIn('你想让我做什么？', question)
        self.assertIn('聊一聊', question)
        self.assertIn('写点东西', question)

    def test_harness_question_ignores_plain_reply(self) -> None:
        """正文已经给出答案时，中间出现的反问不算「在等用户」。"""
        chain = [{'title': 'ask_user_question', 'status': 'start_stream',
                  'content': '{"question": "选哪个？"}'}]
        rows = [{'message_id': 2, 'message_type': 2, 'state': 'final',
                 'message_content': '{"text": "答案是 2"}',
                 'thought_chain': json.dumps(chain, ensure_ascii=False)}]
        self.assertEqual(client.harness_question(rows), '')

    def test_harness_question_ignores_completed_question(self) -> None:
        """complete 表示用户已在网页上答过，之后会补正文，不再当反问。"""
        chain = [{'title': 'ask_user_question', 'status': 'complete',
                  'content': '{"question": "选哪个？"}'}]
        rows = [{'message_id': 2, 'message_type': 2, 'state': '',
                 'message_content': '{"text": ""}',
                 'thought_chain': json.dumps(chain, ensure_ascii=False)}]
        self.assertEqual(client.harness_question(rows), '')


class MoBookCatalogTest(unittest.TestCase):
    def test_seed_models_are_live(self) -> None:
        models = catalog.default_models()
        ids = [m['id'] for m in models]
        # 已下架的旧模型不能再出现在目录里（选了就必报错）。
        self.assertNotIn('deepseek-v3', ids)
        self.assertNotIn('deepseek-r1', ids)
        self.assertIn(C.DEFAULT_MODEL, ids)
        self.assertIn('booksgpt', ids)
        # 倍率随目录下发。
        books = next(m for m in models if m['id'] == 'booksgpt')
        self.assertEqual(books['multiplier'], 0.32)

    def test_seed_context_windows_match_upstream(self) -> None:
        """上下文窗口按参考仓 mobook 0.9.3 校正（静态 + 网关实测 + 官方文档）。"""
        windows = {m['id']: m['context_length']
                   for m in catalog.default_models()}
        self.assertEqual(windows['kimi-k3.1-pro'], 1048576)
        self.assertEqual(windows['kimi-k3'], 1048576)
        self.assertEqual(windows['kimi-k2.8-preview'], 1048576)
        self.assertEqual(windows['glm-5.3'], 1048576)
        self.assertEqual(windows['glm-5.2'], 1048576)
        self.assertEqual(windows['hy4'], 960000)
        self.assertEqual(windows['hy4-flash'], 960000)
        self.assertEqual(windows['minimax-m3'], 1000000)
        self.assertEqual(windows['minimax-m4'], 1000000)
        self.assertEqual(windows['glm-5.4'], 1048576)

    def test_live_only_overrides_known_windows(self) -> None:
        """目录外的两个 id 走实时清单时按实测覆盖窗口，不落 262144 默认。"""
        seeds = [m for m in C.SEED_MODELS
                 if m['id'] not in ('minimax-m4', 'glm-5.4')]
        with mock.patch.object(C, 'SEED_MODELS', seeds):
            rows = catalog.curated([{'id': 'minimax-m4', 'multiplier': 0.2},
                                    {'id': 'glm-5.4', 'multiplier': 0.4},
                                    {'id': 'brand-new', 'multiplier': 0.9}])
        by_id = {m['id']: m for m in rows}
        self.assertEqual(by_id['minimax-m4']['context_length'], 1000000)
        self.assertEqual(by_id['glm-5.4']['context_length'], 1048576)
        self.assertEqual(by_id['brand-new']['context_length'],
                         catalog.DEFAULT_CONTEXT)

    def test_curated_overrides_name_and_rate(self) -> None:
        rows = catalog.curated([
            {'id': 'booksgpt', 'name': '均衡（新）', 'multiplier': 0.5},
            {'id': 'brand-new', 'name': '新模型', 'multiplier': 0.9},
        ])
        books = next(m for m in rows if m['id'] == 'booksgpt')
        self.assertEqual(books['name'], '均衡（新）')
        self.assertEqual(books['multiplier'], 0.5)
        # 快照里没有的新模型也收进来，按默认窗口。
        fresh = next(m for m in rows if m['id'] == 'brand-new')
        self.assertEqual(fresh['multiplier'], 0.9)
        self.assertGreater(fresh['context_length'], 0)

    def test_normalize_dedupes(self) -> None:
        rows = catalog.normalize([{'id': 'a'}, {'id': 'A'}, '', 'x'])
        self.assertEqual([m['id'] for m in rows], ['a', 'x'])


class MoBookAdapterTest(unittest.TestCase):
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
        client._BOT_CACHE.clear()
        self.adapter = MoBookAdapter()

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db
        client._BOT_CACHE.clear()

    def _seed(self, **overrides) -> dict:
        uid = str(overrides.pop('uid', 'mb_1'))
        data = {'uid': uid,
                'apiKey': overrides.pop('apiKey', _KEY),
                'cookie': overrides.pop('cookie', _COOKIE)}
        data.update(overrides)
        store.save_account(data)
        return data

    def test_import_dual_credentials(self) -> None:
        public = self.adapter.import_account({'api_key': _KEY,
                                              'cookie': _COOKIE})
        self.assertTrue(public['has_api_key'])
        self.assertTrue(public['has_console_token'])
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['cookie'], _COOKIE)

    def test_import_cookie_without_uid_rejected(self) -> None:
        with self.assertRaises(PlatformError) as ctx:
            self.adapter.import_account({'cookie': '_tk=only-tk'})
        self.assertEqual(ctx.exception.status, 400)

    def test_import_app_key_is_cleared_to_web_session(self) -> None:
        """导出文件把网页 appKey 写进 apiKey：导入时清空，回落网页会话。"""
        public = self.adapter.import_account({'apiKey': C.APP_KEY,
                                              'cookie': _COOKIE})
        self.assertFalse(public['has_api_key'])
        self.assertTrue(public['has_console_token'])
        saved = store.read_account(public['uid'])
        self.assertEqual(saved['apiKey'], '')
        self.assertEqual(self.adapter._auth(saved),
                         {'key': '', 'tk': 'tk-abcdefgh', 'uid': '12345'})

    def test_import_same_key_overwrites(self) -> None:
        first = self.adapter.import_account({'apiKey': _KEY})
        second = self.adapter.import_account({'apiKey': _KEY, 'name': 'n'})
        self.assertEqual(first['uid'], second['uid'])
        self.assertEqual(len(self.adapter.list_accounts()), 1)

    def test_candidates_include_cookie_only(self) -> None:
        """只有 Cookie 的账号也能对话（走网页智能体会话）。"""
        self._seed(uid='mb_1', apiKey=_KEY)
        self._seed(uid='mb_2', apiKey='', cookie='_tk=x; _uid=1')
        self.assertEqual(sorted(a['uid'] for a in self.adapter._candidates()),
                         ['mb_1', 'mb_2'])

    def test_checkin_no_cookie_rejected(self) -> None:
        self._seed(cookie='')
        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(self.adapter.checkin('mb_1'))
        self.assertEqual(ctx.exception.code, 'no_cookie')

    def test_checkin_already_claimed(self) -> None:
        self._seed()

        async def fake_activity(tk, uid, **kwargs):
            return {'activityId': 7, 'claimedToday': True,
                    'dailyAmount': 5, 'claimedDays': 3, 'totalClaimed': 15}

        with mock.patch.object(client, 'checkin_activity', new=fake_activity):
            out = asyncio.run(self.adapter.checkin('mb_1'))
        self.assertTrue(out['ok'])
        self.assertTrue(out['already'])

    def test_checkin_success_reports_reward(self) -> None:
        self._seed()
        claimed: dict = {}

        async def fake_activity(tk, uid, **kwargs):
            return {'activityId': 7, 'claimedToday': False,
                    'dailyAmount': 5, 'claimedDays': 3, 'totalClaimed': 15}

        async def fake_claim(tk, uid, activity_id, **kwargs):
            claimed['id'] = activity_id

        with mock.patch.object(client, 'checkin_activity', new=fake_activity), \
                mock.patch.object(client, 'claim_checkin', new=fake_claim):
            out = asyncio.run(self.adapter.checkin('mb_1'))
        self.assertTrue(out['ok'])
        self.assertFalse(out['already'])
        self.assertEqual(out['earned_credit'], 5)
        self.assertEqual(claimed['id'], 7)

    def test_checkin_desktop_scope_and_claim_response(self) -> None:
        """桌面账号：签到处带 200/0.5.14；到账 / 天数取签到返回的新状态。"""
        self._seed(uid='mb_desk', apiKey='', cookie=_COOKIE,
                   appId='110', platform='win32', appVersion='0.5.14')
        seen: dict = {}
        claimed_kwargs: dict = {}

        async def fake_activity(tk, uid, **kwargs):
            seen.update(kwargs)
            return {'activityId': 41, 'name': '领墨滴', 'claimedToday': False,
                    'dailyAmount': 500, 'claimedDays': 2,
                    'totalClaimed': 1000, 'previousPoint': 100,
                    'productName': '体验官', 'endTime': '2026-12-31 23:59:59'}

        async def fake_claim(tk, uid, activity_id, **kwargs):
            claimed_kwargs.update(kwargs)
            return {
                'activity': {'activityId': 41, 'activityName': '领墨滴'},
                'checkinStat': {'checkinStatus': 1, 'checkinDays': 3,
                                'totalPoints': 1500},
                'activityRule': {'benefit': {'point': 500}},
            }

        with mock.patch.object(client, 'checkin_activity', new=fake_activity), \
                mock.patch.object(client, 'claim_checkin', new=fake_claim):
            out = asyncio.run(self.adapter.checkin('mb_desk'))
        self.assertEqual(seen.get('app_id'), 200)
        self.assertEqual(seen.get('app_version'), '0.5.14')
        self.assertEqual(claimed_kwargs.get('app_version'), '0.5.14')
        self.assertTrue(out['ok'])
        self.assertEqual(out['earned_credit'], 500)
        self.assertEqual(out['continuous_days'], 3)
        self.assertEqual(out['total_claimed'], 1500)

    def test_makeup_rejects_invalid_and_future_dates(self) -> None:
        self._seed()
        tomorrow = (datetime.date.today()
                    + datetime.timedelta(days=1)).isoformat()
        with self.assertRaises(PlatformError) as bad:
            asyncio.run(self.adapter.run_task('mb_1', 'makeup',
                                              date='2026-02-31'))
        self.assertEqual(bad.exception.code, 'invalid_makeup_date')
        with self.assertRaises(PlatformError) as future:
            asyncio.run(self.adapter.run_task('mb_1', 'makeup',
                                              date=tomorrow))
        self.assertEqual(future.exception.code, 'invalid_makeup_date')

    def test_checkin_no_activity(self) -> None:
        self._seed()

        async def fake_activity(tk, uid, **kwargs):
            return None

        with mock.patch.object(client, 'checkin_activity', new=fake_activity):
            out = asyncio.run(self.adapter.checkin('mb_1'))
        self.assertFalse(out['ok'])
        self.assertIn('签到活动', out['message'])

    def test_credits_reads_balance(self) -> None:
        self._seed()

        async def fake_balance(tk, uid, **kwargs):
            return {'amount': 1234, 'accountId': 9}

        with mock.patch.object(client, 'fetch_balance', new=fake_balance):
            out = asyncio.run(self.adapter.credits('mb_1'))
        self.assertEqual(out['credits'], 1234)

    def test_usage_without_cookie_reports_unknown(self) -> None:
        self._seed(uid='mb_1', cookie='')
        out = asyncio.run(self.adapter.usage('mb_1'))
        self.assertFalse(out['entitlement']['quota_known'])
        self.assertNotIn(_KEY, json.dumps(out, ensure_ascii=False))

    def test_chat_nonstream_uses_api_key(self) -> None:
        self._seed()
        seen: dict = {}

        async def fake_chat(auth, payload, **kwargs):
            seen['auth'] = auth
            return {'choices': [{'message': {'content': 'ok'}}], 'usage': {}}

        with mock.patch.object(client, 'chat', new=fake_chat):
            result = asyncio.run(self.adapter.chat(
                'booksgpt',
                {'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(seen['auth'], {'key': _KEY,
                                        'tk': 'tk-abcdefgh', 'uid': '12345'})
        self.assertEqual(result.payload['choices'][0]['message']['content'],
                         'ok')

    def test_refresh_discovers_api_key_from_cookie(self) -> None:
        """只有 Cookie 的账号刷新时自动取到 dcg- Key 并存盘。"""
        self._seed(uid='mb_discover', apiKey='', cookie='_tk=tk-x; _uid=99')
        with mock.patch.object(client, 'fetch_api_key', new=mock.AsyncMock(
                return_value='dcg-discovered')), \
                mock.patch.object(client, 'fetch_models', new=mock.AsyncMock(
                    return_value=[{'id': 'booksgpt'}])), \
                mock.patch.object(client, 'fetch_user', new=mock.AsyncMock(
                    return_value={'name': 'n', 'mobile': 'm'})):
            asyncio.run(self.adapter.refresh_account('mb_discover'))
        saved = store.read_account('mb_discover')
        self.assertEqual(saved['apiKey'], 'dcg-discovered')
        self.assertEqual(self.adapter._auth(saved)['key'], 'dcg-discovered')

    def test_chat_cookie_only_uses_agent_session(self) -> None:
        """没有 API Key 时，适配器仍能对话：走网页智能体会话。"""
        self._seed(uid='mb_2', apiKey='', cookie='_tk=tk-x; _uid=99')
        calls: list[tuple[str, dict]] = []

        async def fake_call(path, *, tk, uid, data=None, method='POST',
                            proxy=None, timeout=0):
            calls.append((path, data or {}))
            if path == client.C.BOT_LIST_PATH:
                return [{'id': 7, 'token': 'btk-1', 'name': 'bot'}]
            if path == client.C.SESSION_NEW_PATH:
                return {'session_id': 4242}
            if path == client.C.SESSION_MESSAGES_PATH:
                return [{'message_id': 1, 'message_type': 2, 'state': 'final',
                         'message_content': '{"text": "你好"}'}]
            return None

        with mock.patch.object(client, '_web_call', new=fake_call), \
                mock.patch.object(client, 'C', client.C), \
                mock.patch.object(client.C, 'AGENT_POLL_INTERVAL', 0):
            result = asyncio.run(self.adapter.chat(
                'booksgpt', {'messages': [{'role': 'user', 'content': 'hi'}]}))

        paths = [p for p, _ in calls]
        self.assertIn(client.C.SESSION_NEW_PATH, paths)
        self.assertIn(client.C.SESSION_SEND_PATH, paths)
        self.assertIn(client.C.SESSION_DELETE_PATH, paths)
        send = next(d for p, d in calls if p == client.C.SESSION_SEND_PATH)
        self.assertEqual(send['model'], 'booksgpt')
        self.assertEqual(send['bot_id'], 7)
        self.assertEqual(send['bot_token'], 'btk-1')
        self.assertEqual(result.payload['choices'][0]['message']['content'],
                         '你好')

    def test_agent_stream_emits_openai_chunks(self) -> None:
        self._seed(uid='mb_3', apiKey='', cookie='_tk=tk-y; _uid=77')
        polls = iter([('你', 'chunk'), ('你好', 'final')])

        async def fake_call(path, *, tk, uid, data=None, method='POST',
                            proxy=None, timeout=0):
            if path == client.C.BOT_LIST_PATH:
                return []
            if path == client.C.SESSION_NEW_PATH:
                return {'session_id': 5}
            if path == client.C.SESSION_MESSAGES_PATH:
                try:
                    piece, state = next(polls)
                except StopIteration:
                    piece, state = '你好', 'final'
                return [{'message_id': 1, 'message_type': 2,
                         'state': state,
                         'message_content': json.dumps({'text': piece},
                                                       ensure_ascii=False)}]
            return None

        async def collect() -> list[bytes]:
            out: list[bytes] = []
            with mock.patch.object(client, '_web_call', new=fake_call), \
                    mock.patch.object(client.C, 'AGENT_POLL_INTERVAL', 0):
                stream = await client.open_chat(
                    {'key': '', 'tk': 'tk-y', 'uid': '77'},
                    {'model': 'booksgpt',
                     'messages': [{'role': 'user', 'content': 'hi'}]})
                async for chunk in stream.aiter_bytes():
                    out.append(chunk)
            return out

        chunks = asyncio.run(collect())
        frames = [json.loads(c.decode('utf-8')[len('data: '):])
                  for c in chunks if c.startswith(b'data: ') and b'[DONE]' not in c]
        content = ''.join(
            frame['choices'][0]['delta'].get('content') or ''
            for frame in frames)
        self.assertEqual(content, '你好')
        self.assertEqual(frames[-1]['choices'][0]['finish_reason'], 'stop')

    def test_agent_chat_returns_question_instead_of_hanging(self) -> None:
        """智能体反问用户时不能挂到超时，也不能回空：把问题当回答下发。

        线上实测：输入「1」→ 模型调用 ask_user_question，正文永远为空、
        始终没有 state=='final'，旧逻辑要么轮询到 180s 超时，要么 final 空行
        到了之后报「没有返回内容」。两者对客户端都是空响应。
        """
        self._seed(uid='mb_9', apiKey='', cookie='_tk=tk-q; _uid=66')
        chain = [{'title': 'ask_user_question', 'status': 'start_stream',
                  'type': 'tool-call',
                  'content': json.dumps({'question': '你想做什么？',
                                         'options': [{'label': '聊一聊'}]},
                                        ensure_ascii=False)}]
        asked = [{'message_id': 2, 'message_type': 2, 'state': '',
                  'message_content': '{"text": ""}',
                  'thought_chain': json.dumps(chain, ensure_ascii=False)}]

        async def fake_call(path, *, tk, uid, data=None, method='POST',
                            proxy=None, timeout=0):
            if path == client.C.BOT_LIST_PATH:
                return []
            if path == client.C.SESSION_NEW_PATH:
                return {'session_id': 6}
            if path == client.C.SESSION_MESSAGES_PATH:
                return asked
            return None

        with mock.patch.object(client, '_web_call', new=fake_call), \
                mock.patch.object(client.C, 'AGENT_POLL_INTERVAL', 0), \
                mock.patch.object(client.C, 'AGENT_ASK_GRACE', 0):
            result = asyncio.run(client.agent_chat(
                {'key': '', 'tk': 'tk-q', 'uid': '66'},
                {'model': 'booksgpt',
                 'messages': [{'role': 'user', 'content': '1'}]},
                timeout=5))
        content = result['choices'][0]['message']['content']
        self.assertIn('你想做什么？', content)
        self.assertIn('聊一聊', content)

    def test_models_come_from_model_show(self) -> None:
        self._seed(uid='mb_4', apiKey='', cookie='_tk=tk-z; _uid=55')
        seen: dict = {}

        async def fake_show(tk, uid, **kwargs):
            seen['uid'] = uid
            return [{'id': 'booksgpt', 'name': '均衡', 'multiplier': 0.32},
                    {'id': 'eco', 'name': '快速', 'multiplier': 0.11}]

        with mock.patch.object(client, 'fetch_model_show', new=fake_show):
            models = asyncio.run(self.adapter.list_models(refresh=True))
        self.assertEqual(seen['uid'], '55')
        by_id = {m['model_name']: m for m in models}
        self.assertEqual(by_id['booksgpt']['credit_ratio'], 0.32)
        self.assertFalse(by_id['booksgpt']['tool_call'])

    def test_quota_1003_cools_account_and_stops_repeat_requests(self) -> None:
        """额度耗尽（402）写冷却标记；下一单不再选中该号，避免持续打上游。"""
        self._seed(uid='mb_q', apiKey=_KEY)
        calls: list[dict] = []

        async def fake_chat(auth, payload, **kwargs):
            calls.append(payload)
            raise PlatformError('1003-额度不足请充值', status=402,
                                code='credits_exhausted')

        with mock.patch.object(client, 'chat', new=fake_chat):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter.chat(
                    'booksgpt',
                    {'messages': [{'role': 'user', 'content': 'hi'}]}))
            self.assertEqual(ctx.exception.status, 402)
            raw = store.read_account('mb_q')
            self.assertGreater(float(raw.get('coolingUntil') or 0), time.time())
            self.assertIn('[credit_exhausted]', str(raw.get('coolingReason')))
            # 账号已冷却：第二次调用在本地就报没有可用账号，不再出网。
            with self.assertRaises(PlatformError) as again:
                asyncio.run(self.adapter.chat(
                    'booksgpt',
                    {'messages': [{'role': 'user', 'content': 'hi'}]}))
            self.assertEqual(again.exception.code, 'no_account')
        self.assertEqual(len(calls), 1)

    def test_task_status_reads_growth_tasks_rewards_and_makeup_cards(self) -> None:
        self._seed()
        raw_task = {
            'activity': {'activityId': 11, 'activityName': '每日对话',
                         'description': '发送一条消息'},
            'activityRule': {'ruleType': 12, 'benefit': {'point': 30},
                             'condition': {'totalCounts': 1,
                                           'currentCounts': 1}},
            'userTaskRecord': {'id': 99, 'status': 2,
                               'ext': {'point': 30}},
        }
        raw_reward = {'id': 21, 'type': 1, 'status': 1,
                      'ext': '{"point":50,"makeupCardCounts":1}'}
        locked_reward = {'id': 22, 'type': 3, 'status': 0,
                         'ext': '{"point":150,"makeupCardCounts":1}'}
        today = datetime.date.today()
        records = [
            {'userActiveRecordId': 1,
             'activeTime': f'{today.year:04d}-{today.month:02d}-01T10:00:00',
             'makeup': False},
            {'userActiveRecordId': 2,
             'activeTime': f'{today.year:04d}-{today.month:02d}-02T10:00:00',
             'makeup': True},
        ]
        seen_checkin: dict = {}

        async def fake_activity(tk, uid, **kwargs):
            seen_checkin.update(kwargs)
            return {'activityId': 7, 'name': '签到', 'claimedToday': False,
                    'claimedDays': 3, 'totalClaimed': 15,
                    'dailyAmount': 5, 'productName': '体验官',
                    'endTime': '2026-12-31 23:59:59'}

        async def fake_tasks(tk, uid, **kwargs):
            return [raw_task]

        async def fake_stat(tk, uid, **kwargs):
            return {'userActiveStat': {
                'id': 88, 'activeDays': 6, 'makeupCardCounts': 2,
                'redeemCounts': 1}}

        async def fake_rewards(tk, uid, stat_id, **kwargs):
            self.assertEqual(stat_id, 88)
            return [raw_reward, locked_reward]

        async def fake_records(tk, uid, **kwargs):
            self.assertTrue(kwargs.get('current_month'))
            return records

        async def fake_year(tk, uid, **kwargs):
            return {'active_days': 12, 'active_rate': 0.25, 'raw': {}}

        with mock.patch.object(client, 'checkin_activity', new=fake_activity), \
                mock.patch.object(client, 'fetch_tasks', new=fake_tasks), \
                mock.patch.object(client, 'fetch_active_stat', new=fake_stat), \
                mock.patch.object(client, 'fetch_active_rewards',
                                  new=fake_rewards), \
                mock.patch.object(client, 'fetch_active_records',
                                  new=fake_records), \
                mock.patch.object(client, 'fetch_year_active_stat',
                                  new=fake_year):
            out = asyncio.run(self.adapter.task_status('mb_1'))

        self.assertTrue(self.adapter.supports_tasks())
        # 未登记 appId 的网页账号按 40 发；桌面端 appId=110 的账号另见下测。
        self.assertEqual(seen_checkin.get('app_id'), 40)
        self.assertEqual(seen_checkin.get('app_version'), '')
        self.assertEqual(out['checkin']['already'], False)
        self.assertEqual(out['checkin']['continuous_days'], 3)
        self.assertEqual(out['checkin']['product_name'], '体验官')
        task = out['tasks'][0]
        self.assertEqual(task['task_id'], '11')
        self.assertEqual(task['title'], '每日对话')
        self.assertEqual(task['status'], 'claimable')
        self.assertTrue(task['auto'])
        self.assertEqual(task['reward_points'], 30)
        self.assertEqual(task['activity_id'], 11)
        self.assertEqual(task['user_task_id'], 99)
        self.assertEqual(out['task_groups'][0]['tasks'][0]['task_id'], '11')
        self.assertEqual(out['makeup_cards'], 2)
        self.assertEqual(out['active']['stat']['id'], 88)
        reward = out['active_rewards'][0]
        self.assertEqual(reward['reward_id'], 21)
        self.assertEqual(reward['status'], 'available')
        self.assertEqual(reward['status_code'], 1)
        self.assertEqual(reward['unlock_days'], 7)
        self.assertTrue(reward['reached'])
        self.assertEqual(reward['ink_drops'], 50)
        self.assertEqual(reward['makeup_cards'], 1)
        locked = out['active_rewards'][1]
        self.assertEqual(locked['status'], 'locked')
        self.assertEqual(locked['status_code'], 0)
        self.assertEqual(locked['unlock_days'], 28)
        self.assertFalse(locked['reached'])
        # 活跃地图：本月 1 日已对话、2 日补登；今天已对话则不在可补登日期里。
        self.assertEqual(out['dialogued_days'], [1, 2])
        self.assertEqual(out['makeup_days'], [2])
        self.assertEqual(out['active_month'],
                         f'{today.year:04d}-{today.month:02d}')
        self.assertEqual(out['today_dialogued'], today.day in (1, 2))
        self.assertEqual(out['year_active']['active_days'], 12)
        self.assertEqual(out['active_rate'], 0.25)
        expected_options = [
            f'{today.year:04d}-{today.month:02d}-{day:02d}'
            for day in range(1, today.day) if day not in (1, 2)]
        self.assertEqual(out['makeup_options'], expected_options)
        self.assertEqual(out['errors'], [])
        cached = store.read_account('mb_1')['taskCache']
        self.assertEqual(cached['tasks'][0]['task_id'], '11')
        self.assertEqual(cached['activeRewards'][0]['reward_id'], 21)
        self.assertEqual(cached['activeRecords'], records)
        self.assertEqual(cached['yearActive']['active_days'], 12)

    def test_expired_cookie_refreshes_from_bot_token_for_tasks(self) -> None:
        """桌面端 Cookie 库里的 `_tk` 过期但 `botToken` 仍有效：先换新再读任务。"""
        expired = _jwt_with_exp(time.time() - 60)
        fresh = _jwt_with_exp(time.time() + 3600)
        self._seed(uid='mb_exp', apiKey='',
                   cookie=f'_tk={expired}; _uid=105967; _oid=1000',
                   botToken='btk_1', userId='105967', appId='110',
                   platform='win32', orgId='1000', domainId='1000')
        exchanges: list[dict] = []

        async def fake_exchange(bot, uid, **kwargs):
            exchanges.append({'bot': bot, 'uid': uid, **kwargs})
            return {'token': fresh, 'uid': '105967', 'orgId': 1000}

        async def fake_activity(tk, uid, **kwargs):
            self.assertEqual(tk, fresh)
            return {'activityId': 7, 'name': '签到', 'claimedToday': True,
                    'claimedDays': 1, 'totalClaimed': 5, 'dailyAmount': 5}

        async def fake_tasks(tk, uid, **kwargs):
            self.assertEqual(tk, fresh)
            return [{'activity': {'activityId': 11, 'activityName': '任务'},
                     'activityRule': {'benefit': {'point': 30}},
                     'userTaskRecord': {'id': 99, 'status': 0}}]

        async def fake_stat(tk, uid, **kwargs):
            self.assertEqual(tk, fresh)
            return {'userActiveStat': {'id': 88, 'activeDays': 1,
                                       'makeupCardCounts': 0}}

        async def fake_rewards(tk, uid, stat_id, **kwargs):
            return []

        async def fake_records(tk, uid, **kwargs):
            return []

        async def fake_year(tk, uid, **kwargs):
            return {'active_days': 0, 'active_rate': 0.0, 'raw': {}}

        seen_app: dict = {}

        async def fake_activity_with_scope(tk, uid, **kwargs):
            seen_app.update(kwargs)
            return await fake_activity(tk, uid, **kwargs)

        with mock.patch.object(client, 'exchange_user_token',
                               new=fake_exchange), \
                mock.patch.object(client, 'checkin_activity',
                                  new=fake_activity_with_scope), \
                mock.patch.object(client, 'fetch_tasks', new=fake_tasks), \
                mock.patch.object(client, 'fetch_active_stat', new=fake_stat), \
                mock.patch.object(client, 'fetch_active_rewards',
                                  new=fake_rewards), \
                mock.patch.object(client, 'fetch_active_records',
                                  new=fake_records), \
                mock.patch.object(client, 'fetch_year_active_stat',
                                  new=fake_year):
            out = asyncio.run(self.adapter.task_status('mb_exp'))

        self.assertEqual(len(exchanges), 1)
        self.assertEqual(exchanges[0]['bot'], 'btk_1')
        self.assertTrue(exchanges[0]['force'])
        self.assertEqual(seen_app.get('app_id'), 200)
        self.assertEqual(seen_app.get('app_version'), '')
        self.assertEqual(out['errors'], [])
        self.assertTrue(out['checkin']['checked_in'])
        saved = store.read_account('mb_exp')
        self.assertEqual(store.parse_session(saved['cookie'])[0], fresh)

    def test_refresh_exchanges_expired_cookie_via_bot_token(self) -> None:
        expired = _jwt_with_exp(time.time() - 60)
        fresh = _jwt_with_exp(time.time() + 3600)
        self._seed(uid='mb_exp2', apiKey='',
                   cookie=f'_tk={expired}; _uid=105967; _oid=1000',
                   botToken='btk_2', userId='105967', appId='110',
                   platform='win32', orgId='1000', domainId='1000')
        seen: list[str] = []

        async def fake_exchange(bot, uid, **kwargs):
            return {'token': fresh, 'uid': '105967', 'orgId': 1000}

        async def fake_user(tk, uid, **kwargs):
            seen.append(tk)
            return {'name': 'new', 'id': 105967}

        with mock.patch.object(client, 'exchange_user_token',
                               new=fake_exchange), \
                mock.patch.object(client, 'fetch_api_key',
                                  new=mock.AsyncMock(return_value='')), \
                mock.patch.object(client, 'fetch_user', new=fake_user):
            asyncio.run(self.adapter.refresh_account('mb_exp2'))

        self.assertEqual(seen, [fresh])
        saved = store.read_account('mb_exp2')
        self.assertEqual(store.parse_session(saved['cookie'])[0], fresh)
        self.assertEqual(saved.get('consoleState'), 'ok')

    def test_run_task_complete_task_claims_reward_and_accepts_todo(self) -> None:
        self._seed()
        tasks = [
            {'activity': {'activityId': 11, 'activityName': '领任务'},
             'activityRule': {'benefit': {'point': 20}},
             'userTaskRecord': {'id': 91, 'status': 0}},
            {'activity': {'activityId': 12, 'activityName': '领墨滴'},
             'activityRule': {'benefit': {'point': 30}},
             'userTaskRecord': {'id': 92, 'status': 2}},
            {'activity': {'activityId': 13, 'activityName': '去客户端'},
             'activityRule': {'benefit': {'point': 40}},
             'userTaskRecord': {'id': 93, 'status': 1}},
        ]
        added: list[tuple] = []
        claimed: list[tuple] = []

        async def fake_tasks(tk, uid, **kwargs):
            return tasks

        async def fake_accept(tk, uid, activity_id, **kwargs):
            added.append(activity_id)
            return {'activity': {'activityId': activity_id,
                                 'activityName': '领任务'},
                    'userTaskRecord': {'id': 91, 'status': 1}}

        async def fake_claim(tk, uid, user_task_id, activity_id, **kwargs):
            claimed.append((user_task_id, activity_id))
            return {'activity': {'activityId': activity_id,
                                 'activityName': '领墨滴'},
                    'activityRule': {'benefit': {'point': 30}},
                    'userTaskRecord': {'id': user_task_id, 'status': 3,
                                       'ext': {'point': 30}}}

        async def fake_snapshot(account_id):
            return {'uid': account_id, 'tasks': [], 'task_groups': [],
                    'errors': []}

        with mock.patch.object(client, 'fetch_tasks', new=fake_tasks), \
                mock.patch.object(client, 'accept_task', new=fake_accept), \
                mock.patch.object(client, 'claim_task_points',
                                  new=fake_claim), \
                mock.patch.object(self.adapter, 'task_status',
                                  new=fake_snapshot):
            out = asyncio.run(
                self.adapter.run_task('mb_1', 'complete_task'))

        self.assertEqual(added, [11])
        self.assertEqual(claimed, [(92, 12)])
        self.assertEqual(out['action'], 'complete_task')
        self.assertEqual(out['new_count'], 2)
        self.assertEqual(out['fail_count'], 0)
        by_id = {item['task_id']: item for item in out['results']}
        self.assertTrue(by_id['12']['ok'])
        self.assertEqual(by_id['12']['reward_points'], 30)
        self.assertTrue(by_id['11']['ok'])
        self.assertEqual(by_id['11']['status'], 'doing')

    def test_run_task_redeems_active_reward_and_makes_up(self) -> None:
        self._seed()
        redeemed: list[tuple] = []
        made_up: list[str] = []

        async def fake_redeem(tk, uid, stat_id, reward_id, **kwargs):
            redeemed.append((stat_id, reward_id))
            return {'id': reward_id, 'type': 1, 'status': 2,
                    'ext': {'point': 50, 'makeupCardCounts': 1}}

        async def fake_makeup(tk, uid, makeup_time, **kwargs):
            made_up.append(makeup_time)
            return {'makeup': True}

        async def fake_snapshot(account_id):
            return {'uid': account_id, 'tasks': [], 'task_groups': [],
                    'errors': []}

        with mock.patch.object(client, 'redeem_active_reward',
                               new=fake_redeem), \
                mock.patch.object(client, 'makeup_active_record',
                                  new=fake_makeup), \
                mock.patch.object(self.adapter, 'task_status',
                                  new=fake_snapshot):
            out = asyncio.run(self.adapter.run_task(
                'mb_1', 'redeem_reward', reward_id=21,
                stat_id=88))
            made = asyncio.run(self.adapter.run_task(
                'mb_1', 'makeup', date='2026-12-23'))

        self.assertEqual(redeemed, [(88, 21)])
        self.assertEqual(out['action'], 'redeem_reward')
        self.assertEqual(out['reward_id'], 21)
        self.assertIn('50', out['desc'])
        self.assertIn('补登卡', out['desc'])
        self.assertEqual(made_up, ['2026-12-23T00:00:00'])
        self.assertEqual(made['action'], 'makeup')
        self.assertEqual(made['makeup_time'], '2026-12-23T00:00:00')
        self.assertTrue(made['ok'])

    def test_run_task_makeup_requires_date_and_rejects_unknown_action(self) -> None:
        self._seed()
        with self.assertRaises(PlatformError) as caught:
            asyncio.run(self.adapter.run_task('mb_1', 'makeup'))
        self.assertEqual(caught.exception.code, 'missing_makeup_date')
        with self.assertRaises(PlatformError) as caught:
            asyncio.run(self.adapter.run_task('mb_1', 'nope'))
        self.assertEqual(caught.exception.code, 'task_unsupported')

    def test_capabilities_and_registry(self) -> None:
        self.assertTrue(self.adapter.supports_checkin)
        self.assertIs(registry.get('mobook'), mobook_singleton)
        self.assertEqual(registry.route_model('mobook/booksgpt'),
                         ('mobook', 'booksgpt', None))


class MoBookDesktopStateTest(unittest.TestCase):
    """桌面客户端 0.5.14 的 `mobook.json` 运行态与 botToken 导入。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.meta = {
            'version': 1,
            'platform': 'win32',
            'appVersion': '0.5.14',
            'environment': 'production',
            'servers': {'apiGatewayBaseUrl': 'https://api-gateway.shuwenda.com'},
            'hardware': {'fingerprint': 'f' * 64},
            'account': {
                'userId': '105967',
                'botToken': 'btk_desktop',
                'appId': '110',
                'domainId': '1000',
                'wsUrl': 'wss://api-gateway.shuwenda.com/ws-agent/agentSocket',
            },
            'defaultModel': 'booksgpt',
        }
        (self.home / 'mobook.json').write_text(
            json.dumps(self.meta, ensure_ascii=False), encoding='utf-8')
        (self.home / '.credentials.yaml').write_text(
            'version: 1\nrefs:\n  MOBOOK_API_KEY: dcg-desktop-key\n',
            encoding='utf-8')
        patch = mock.patch.object(desktop, 'harness_candidates',
                                  return_value=[self.home])
        patch.start()
        self.addCleanup(patch.stop)
        base = self.home / 'appdata'
        patch = mock.patch.object(desktop, 'user_data_dir', return_value=base)
        patch.start()
        self.addCleanup(patch.stop)

    def test_read_client_state(self) -> None:
        state = desktop.read_client_state()
        self.assertEqual(state['userId'], '105967')
        self.assertEqual(state['botToken'], 'btk_desktop')
        self.assertEqual(state['appId'], '110')
        self.assertEqual(state['deviceId'], 'f' * 64)
        self.assertEqual(state['environment'], 'production')
        self.assertEqual(state['defaultModel'], 'booksgpt')
        self.assertTrue(state['botName'])

    def test_read_accounts_merges_key_and_state(self) -> None:
        rows = desktop.read_accounts()
        self.assertEqual(len(rows), 1)
        entry = rows[0]
        self.assertEqual(entry['apiKey'], 'dcg-desktop-key')
        self.assertEqual(entry['botToken'], 'btk_desktop')
        self.assertEqual(entry['orgId'], '1000')
        self.assertEqual(entry['source'], 'desktop')

    def test_read_bundle_accepts_metadata_file(self) -> None:
        import base64

        def blob(name: str, text: str) -> dict:
            return {'name': name,
                    'data': base64.b64encode(text.encode('utf-8')).decode()}

        rows = desktop.read_bundle([
            blob('mobook.json', json.dumps(self.meta)),
            blob('.credentials.yaml',
                 'refs:\n  MOBOOK_API_KEY: dcg-bundle\n'),
        ])
        self.assertEqual(rows[0]['apiKey'], 'dcg-bundle')
        self.assertEqual(rows[0]['botToken'], 'btk_desktop')
        self.assertEqual(rows[0]['deviceId'], 'f' * 64)


class MoBookClientDesktopScopeTest(unittest.TestCase):
    """客户端 appId 映射、botToken 换 token、设备 Key 配置探测。"""

    def setUp(self) -> None:
        client.clear_caches()
        self.addCleanup(client.clear_caches)

    def test_app_id_for_api_mapping(self) -> None:
        self.assertEqual(client.app_id_for_api(100, 'win32'), C.APP_ID)
        self.assertEqual(client.app_id_for_api(110, 'win32'),
                         C.WIN_DESKTOP_APP_ID)
        self.assertEqual(client.app_id_for_api(110, 'darwin'),
                         C.MAC_DESKTOP_APP_ID)
        self.assertEqual(client.app_id_for_api(210, 'win32'), 210)
        self.assertEqual(client.app_id_for_api(0, 'win32'),
                         C.WIN_DESKTOP_APP_ID)

    def test_exchange_user_token_caches(self) -> None:
        calls: list[dict] = []

        async def fake_call(path, *, tk, uid, data=None, method='POST',
                            proxy=None, timeout=0, app_id=None, platform=None,
                            org_id=0, domain_id=0, base_url='',
                            anonymous=False, **kw):
            calls.append({'path': path, 'data': data, 'app_id': app_id,
                          'platform': platform, 'anonymous': anonymous})
            return {'token': 'tk-exchanged', 'userId': 105967,
                    'orgId': 1000, 'expirationSeconds': 3600}

        with mock.patch.object(client, '_web_call', new=fake_call):
            first = asyncio.run(client.exchange_user_token(
                'btk_1', '105967', org_id=1000, domain_id=1000, app_id=110,
                platform='win32', timeout=5))
            second = asyncio.run(client.exchange_user_token(
                'btk_1', '105967', org_id=1000, domain_id=1000, app_id=110,
                platform='win32', timeout=5))
        self.assertEqual(first['token'], 'tk-exchanged')
        self.assertEqual(second['token'], 'tk-exchanged')
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['path'], C.USER_TOKEN_PATH)
        self.assertTrue(calls[0]['anonymous'])
        # 换 user token 必须用客户端 appId 本身（110），不能用映射后的 200：
        # 传 200/210 上游回 `code=2001 参数错误`。换出的 token appId 也是 110。
        self.assertEqual(calls[0]['app_id'], C.DESKTOP_CLIENT_APP_ID)
        self.assertEqual(first['appId'], C.DESKTOP_CLIENT_APP_ID)
        self.assertEqual(calls[0]['data'], {'botToken': 'btk_1'})

    def test_fetch_api_key_config_drops_unregistered_device(self) -> None:
        bodies: list[dict] = []

        async def fake_call(path, *, tk, uid, data=None, method='POST',
                            proxy=None, timeout=0, app_id=None, platform=None,
                            org_id=0, domain_id=0, base_url='',
                            anonymous=False, **kw):
            bodies.append(dict(data or {}))
            if data and data.get('deviceId'):
                raise PlatformError('device mismatch', status=400,
                                    code='web_error',
                                    payload={'code': '2022'})
            return {'openClawProviders': {'apiKey': 'dcg-live'},
                    'defaultModel': 'booksgpt',
                    'models': [{'id': 'eco', 'contextWindow': 128000,
                                'maxTokens': 4096, 'input': ['text']}]}

        with mock.patch.object(client, '_web_call', new=fake_call):
            config = asyncio.run(client.fetch_api_key_config(
                'tk-1', '42', timeout=5, device_id='fp', bot_name='PC'))
        self.assertEqual(config['apiKey'], 'dcg-live')
        self.assertEqual(config['defaultModel'], 'booksgpt')
        self.assertEqual(len(config['models']), 1)
        self.assertIn('deviceId', bodies[0])
        self.assertNotIn('deviceId', bodies[1])

    def test_agent_chat_rejects_image_without_key(self) -> None:
        with self.assertRaises(PlatformError) as caught:
            asyncio.run(client.agent_chat(
                {'key': '', 'tk': 'tk-1', 'uid': '1'},
                {'model': 'booksgpt', 'messages': [{
                    'role': 'user',
                    'content': [{'type': 'image_url',
                                 'image_url': {'url': 'data:image/png;base64,x'}}],
                }]}, timeout=5))
        self.assertEqual(caught.exception.code, 'image_requires_api_key')


class MoBookProtocolAddendumTest(unittest.TestCase):
    """0.5.14 新增的事实：isFinal 收尾、反问新形状、目录窗口补齐、Cookie 字段。"""

    def test_assistant_text_accepts_is_final_tag(self) -> None:
        rows = [{'message_id': 2, 'message_type': 2, 'state': '',
                 'message_tags': {'isFinal': 1},
                 'message_content': json.dumps({'text': '好'},
                                               ensure_ascii=False)}]
        self.assertEqual(client.assistant_text(rows), ('好', True))

    def test_harness_question_supports_questions_shape(self) -> None:
        payload = {
            'questions': [{
                'id': 'need', 'header': '需要什么帮助',
                'question': '是不是消息没发完整？',
                'options': [{'label': '审校文字'}, {'label': '写大纲'}],
            }],
            'description': '是不是消息没发完整？',
        }
        rows = [{'message_id': 3, 'message_type': 2, 'state': '',
                 'message_content': '{"text": ""}',
                 'thought_chain': json.dumps([{
                     'title': 'ask_user_question', 'status': 'start_stream',
                     'content': json.dumps(payload, ensure_ascii=False),
                 }], ensure_ascii=False)}]
        question = client.harness_question(rows)
        self.assertIn('是不是消息没发完整？', question)
        self.assertIn('审校文字', question)
        self.assertIn('写大纲', question)

    def test_curated_uses_provider_models_for_unknown_ids(self) -> None:
        seeds = [m for m in C.SEED_MODELS if m['id'] != 'brand-new']
        with mock.patch.object(C, 'SEED_MODELS', seeds):
            rows = catalog.curated(
                [{'id': 'brand-new', 'multiplier': 0.5, 'name': '新模型'}],
                provider_models=[{'id': 'brand-new',
                                  'contextWindow': 2000000,
                                  'maxTokens': 8192,
                                  'input': ['text', 'image'],
                                  'reasoning': True}])
        row = next(m for m in rows if m['id'] == 'brand-new')
        self.assertEqual(row['context_length'], 2000000)
        self.assertEqual(row['max_tokens'], 8192)
        self.assertIn('image', row['modalities'])
        self.assertTrue(row['reasoning'])
        self.assertEqual(row['multiplier'], 0.5)

    def test_cookie_parse_and_build_keep_org_and_extra_fields(self) -> None:
        raw = '_tk=tk-1; _uid=42; _oid=1000; acw_tc=abc'
        parsed = store.parse_cookie(raw)
        self.assertEqual(parsed['tk'], 'tk-1')
        self.assertEqual(parsed['uid'], '42')
        self.assertEqual(parsed['orgId'], '1000')
        built = store.build_cookie('tk-2', '43', org_id='1001',
                                   existing=raw)
        parsed_built = store.parse_cookie(built)
        self.assertEqual(parsed_built['tk'], 'tk-2')
        self.assertEqual(parsed_built['uid'], '43')
        self.assertEqual(parsed_built['orgId'], '1001')
        self.assertIn('acw_tc=abc', built)

    def test_import_bot_token_only_and_refresh_exchanges(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patch = mock.patch.object(config, 'DATA_DIR', Path(tmp.name))
        patch.start()
        self.addCleanup(patch.stop)
        adapter = MoBookAdapter()
        public = adapter.import_account({
            'botToken': 'btk_1', 'userId': '105967', 'orgId': '1000',
            'appId': '110', 'platform': 'win32', 'deviceId': 'fp',
            'botName': 'PC', 'defaultModel': 'booksgpt',
        })
        self.assertFalse(public['has_api_key'])
        self.assertTrue(public['has_bot_token'])
        self.assertEqual(public['org_id'], '1000')
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['botToken'], 'btk_1')
        self.assertEqual(raw['deviceId'], 'fp')
        self.assertEqual(adapter._credential(raw), 'btk_1')

        config_stub = {'apiKey': 'dcg-new', 'defaultModel': 'booksgpt',
                       'models': [{'id': 'eco', 'contextWindow': 128000,
                                   'maxTokens': 4096, 'input': ['text']}]}
        with mock.patch.object(client, 'exchange_user_token', new=mock.AsyncMock(
                return_value={'token': 'tk-1', 'uid': '105967',
                              'orgId': 1000})), \
                mock.patch.object(client, 'fetch_api_key', new=mock.AsyncMock(
                    return_value='dcg-new')), \
                mock.patch.object(client, 'last_api_key_config',
                                  new=mock.Mock(return_value=config_stub)), \
                mock.patch.object(client, 'fetch_models', new=mock.AsyncMock(
                    return_value=[{'id': 'eco'}])), \
                mock.patch.object(client, 'fetch_user', new=mock.AsyncMock(
                    return_value={'name': 'JZSM', 'id': 105967})):
            asyncio.run(adapter.refresh_account(public['uid']))
        saved = store.read_account(public['uid'])
        self.assertEqual(saved['apiKey'], 'dcg-new')
        fields = store.parse_cookie(saved['cookie'])
        self.assertEqual(fields['tk'], 'tk-1')
        self.assertEqual(fields['uid'], '105967')
        self.assertIn('eco', saved['providerModels'])
        self.assertEqual(saved['defaultModel'], 'booksgpt')
        self.assertEqual(adapter._auth(saved)['key'], 'dcg-new')


class MoBookGrowthTaskViewTest(unittest.TestCase):
    """成长任务的分类、可执行动作与活动有效期（桌面端 0.5.14 实测）。

    上游 `queryUserTaskList` 的 `userTaskRecord.status` 有四种：0 待领取 /
    1 进行中 / 2 已完成待领墨滴 / 3 已领取。面板要区分「领取任务」和「领取
    墨滴」两种动作，并让活动已结束的任务不再给按钮——否则点了必然报错。
    """

    module = importlib.import_module('server.platforms.mobook.adapter')

    @staticmethod
    def _raw(**over) -> dict:
        row = {
            'activity': {'activityId': 11, 'activityName': '完成一次审校',
                         'description': '用审校专家完成一次书稿审校',
                         'activityType': 7, 'status': 1,
                         'startTime': '2026-01-01 00:00:00',
                         'endTime': '2099-12-31 23:59:59'},
            'activityRule': {'ruleType': 12, 'benefit': {'point': 100},
                             'condition': {'totalCounts': 1}},
            'userTaskRecord': {'id': 99, 'status': 0},
            'sort': 3,
        }
        row.update(over)
        return row

    def test_todo_offers_accept(self) -> None:
        view = self.module._task_view(self._raw())
        self.assertEqual(view['status'], 'todo')
        self.assertEqual(view['action'], 'accept')
        self.assertTrue(view['auto'])
        self.assertEqual(view['group_code'], 'create')
        self.assertEqual(view['group_name'], '专家与技能')

    def test_claimable_offers_claim(self) -> None:
        view = self.module._task_view(self._raw(
            userTaskRecord={'id': 99, 'status': 2}))
        self.assertEqual(view['status'], 'claimable')
        self.assertEqual(view['action'], 'claim')
        self.assertEqual(view['completed_count'], 1)

    def test_doing_is_client_only(self) -> None:
        view = self.module._task_view(self._raw(
            userTaskRecord={'id': 99, 'status': 1}))
        self.assertFalse(view['auto'])
        self.assertEqual(view['action'], '')
        self.assertEqual(view['manual_reason'], 'client')

    def test_claimed_is_done(self) -> None:
        view = self.module._task_view(self._raw(
            userTaskRecord={'id': 99, 'status': 3}))
        self.assertTrue(view['done'])
        self.assertFalse(view['auto'])

    def test_task_view_exposes_rule_and_jump_target(self) -> None:
        """doing / todo 都能看到规则类型与去完成入口（path / 公众号二维码）。"""
        view = self.module._task_view(self._raw(
            userTaskRecord={'id': 99, 'status': 1},
            activityRule={
                'ruleType': 14, 'benefit': {'point': 300},
                'condition': {'totalCounts': 1, 'productName': '定时任务',
                              'path': '/scheduled-tasks'},
            }))
        self.assertEqual(view['rule_type'], 14)
        self.assertEqual(view['rule_code'], 'use_schedule_task')
        self.assertEqual(view['rule_name'], '设置定时任务')
        self.assertEqual(view['product_name'], '定时任务')
        self.assertEqual(view['jump_link'],
                         'https://www.mobook.me/scheduled-tasks')
        self.assertEqual(view['progress_current'], 0)

        qr = self.module._task_view(self._raw(
            activityRule={
                'ruleType': 26, 'benefit': {'point': 500},
                'condition': {'totalCounts': 1,
                              'qrCodeUrl': 'https://x/follow.png'},
            }))
        self.assertEqual(qr['rule_code'], 'follow_official_account')
        self.assertEqual(qr['qr_code_url'], 'https://x/follow.png')
        self.assertEqual(qr['jump_link'], 'https://x/follow.png')

        external = self.module._task_view(self._raw(
            activityRule={
                'ruleType': 15, 'benefit': {'point': 100},
                'condition': {'totalCounts': 1,
                              'path': 'https://mobook.me/promotional'},
            }))
        self.assertEqual(external['jump_link'],
                         'https://mobook.me/promotional')

    def test_expired_activity_disables_action(self) -> None:
        view = self.module._task_view(self._raw(
            activity={'activityId': 11, 'activityName': '旧活动',
                      'activityType': 7, 'status': 1,
                      'startTime': '2025-01-01 00:00:00',
                      'endTime': '2025-02-01 00:00:00'}))
        self.assertFalse(view['active'])
        self.assertFalse(view['auto'])
        self.assertEqual(view['manual_reason'], 'expired')

    def test_activity_active_window(self) -> None:
        self.assertTrue(client.activity_active(None))
        self.assertTrue(client.activity_active({'status': 1}))
        self.assertFalse(client.activity_active({'status': 0}))
        self.assertFalse(client.activity_active(
            {'endTime': '2020-01-01 00:00:00'}))
        self.assertFalse(client.activity_active(
            {'startTime': '2099-01-01 00:00:00'}))

    def test_group_order_is_stable(self) -> None:
        views = [
            self.module._task_view(self._raw(
                activity={'activityId': 1, 'activityName': '公众号',
                          'activityType': 11}, sort=1)),
            self.module._task_view(self._raw(
                activity={'activityId': 2, 'activityName': '审校',
                          'activityType': 7}, sort=2)),
            self.module._task_view(self._raw(
                activity={'activityId': 3, 'activityName': '定时任务',
                          'activityType': 8}, sort=3)),
        ]
        groups = self.module._group_tasks(views)
        self.assertEqual([g['group_code'] for g in groups],
                         ['create', 'tools', 'social'])
        self.assertEqual([len(g['tasks']) for g in groups], [1, 1, 1])


class MoBookGrowthTaskExpiredRunTest(unittest.TestCase):
    """活动已结束的任务不再被批量动作误领。"""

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
        self.adapter = MoBookAdapter()
        store.save_account({'uid': 'mb_1', 'apiKey': _KEY, 'cookie': _COOKIE})

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db

    @staticmethod
    def _expired_task() -> dict:
        return {
            'activity': {'activityId': 44, 'activityName': '关注公众号',
                         'activityType': 11, 'status': 1,
                         'startTime': '2025-01-01 00:00:00',
                         'endTime': '2025-02-01 00:00:00'},
            'activityRule': {'ruleType': 26, 'benefit': {'point': 500},
                             'condition': {'totalCounts': 1}},
            'userTaskRecord': {'id': None, 'status': 0},
        }

    def test_batch_skips_expired(self) -> None:
        accepted: list = []

        async def fake_tasks(tk, uid, **kwargs):
            return [self._expired_task()]

        async def fake_accept(tk, uid, activity_id, **kwargs):
            accepted.append(activity_id)

        async def fake_snapshot(account_id):
            return {'uid': account_id, 'tasks': [], 'task_groups': [],
                    'errors': []}

        with mock.patch.object(client, 'fetch_tasks', new=fake_tasks), \
                mock.patch.object(client, 'accept_task', new=fake_accept), \
                mock.patch.object(self.adapter, 'task_status',
                                  new=fake_snapshot):
            out = asyncio.run(
                self.adapter.run_task('mb_1', 'complete_task'))
        self.assertEqual(accepted, [])
        self.assertEqual(out['skipped_count'], 1)
        self.assertEqual(out['results'][0]['manual_reason'], 'expired')

    def test_explicit_expired_task_rejected(self) -> None:
        async def fake_tasks(tk, uid, **kwargs):
            return [self._expired_task()]

        with mock.patch.object(client, 'fetch_tasks', new=fake_tasks):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(self.adapter.run_task(
                    'mb_1', 'complete_task', task_id='44'))
        self.assertEqual(caught.exception.code, 'task_expired')


class MoBookClientIdentityTest(unittest.TestCase):
    """官方桌面端内置 DSH 的对话身份与账号 baseUrl（mobook 0.9.6）。"""

    def test_chat_uses_official_dsh_headers_body_and_chat_base_url(self) -> None:
        seen: dict = {}

        async def fake_chat_json(url, *, headers, body, **kwargs):
            seen.update(url=url, headers=headers, body=body)
            return {'choices': [{'message': {'content': 'ok'}}]}

        payload = {
            'model': 'mobook/booksgpt',
            'messages': [{'role': 'user', 'content': 'hi'}],
            'stream': False,
            'max_tokens': 100,
            'top_p': 0.9,
            'response_format': {'type': 'json_object'},
            'parallel_tool_calls': True,
        }
        with mock.patch.object(client.gw, 'chat_json', new=fake_chat_json):
            asyncio.run(client.chat(
                {'key': _KEY, 'chat_base_url': 'https://autoroute.mobook.me/v1/'},
                payload))
        self.assertEqual(seen['url'],
                         'https://autoroute.mobook.me/v1/chat/completions')
        headers = seen['headers']
        self.assertEqual(headers['authorization'], f'Bearer {_KEY}')
        self.assertEqual(headers['content-type'], 'application/json')
        self.assertEqual(headers['accept'], 'application/json')
        self.assertTrue(headers['user-agent'].startswith(
            'deepseek-harness/0.3.0-rc.2 '
            '(+https://github.com/deepseek-ai/deepseek-harness) dsh-profile/mobook'))
        self.assertNotIn('magpie/', headers['user-agent'])
        body = seen['body']
        self.assertEqual(body['model'], 'booksgpt')
        self.assertIs(body['stream'], False)
        self.assertIs(body['store'], False)
        self.assertEqual(body['max_completion_tokens'], 100)
        self.assertEqual(body['messages'], payload['messages'])
        for dropped in ('max_tokens', 'top_p', 'response_format',
                        'parallel_tool_calls'):
            self.assertNotIn(dropped, body)
        self.assertEqual(payload['model'], 'mobook/booksgpt')

    def test_chat_body_projection_stream_options(self) -> None:
        body = identity.chat_body({
            'model': 'booksgpt', 'stream': True, 'max_completion_tokens': '64',
            'temperature': 0.2, 'tools': [{'type': 'function'}],
            'tool_choice': 'auto', 'stop': ['x'], 'reasoning_effort': 'high',
        })
        self.assertIs(body['stream'], True)
        self.assertEqual(body['stream_options'], {'include_usage': True})
        self.assertEqual(body['max_completion_tokens'], 64)
        self.assertEqual(body['temperature'], 0.2)
        self.assertEqual(body['tools'], [{'type': 'function'}])
        self.assertEqual(body['tool_choice'], 'auto')
        self.assertEqual(body['stop'], ['x'])
        self.assertEqual(body['reasoning_effort'], 'high')

    def test_base_url_validation_and_fallback(self) -> None:
        self.assertEqual(identity.normalize_base_url('https://autoroute.mobook.me/v1/'),
                         'https://autoroute.mobook.me/v1')
        self.assertEqual(identity.normalize_base_url('https://model-gateway.shuwenda.com/v1'),
                         'https://model-gateway.shuwenda.com/v1')
        for bad in ('http://autoroute.mobook.me/v1', 'https://evil.example/v1',
                    'https://mobook.me/v1?x=1', 'https://mobook.me/v1#x',
                    'https://user:pass@mobook.me/v1', ''):
            self.assertEqual(identity.normalize_base_url(bad), '', bad)
        self.assertEqual(client._chat_gateway(
            {'key': _KEY, 'chat_base_url': 'https://evil.example/v1'}),
            C.MODEL_GATEWAY)
        self.assertEqual(client._chat_gateway(
            {'key': _KEY, 'chat_base_url': 'https://autoroute.mobook.me/v1'}),
            'https://autoroute.mobook.me/v1')

    def test_adapter_auth_passes_chat_base_url(self) -> None:
        adapter = MoBookAdapter()
        auth = adapter._auth({'apiKey': _KEY,
                              'apiKeyBaseUrl': 'https://autoroute.mobook.me/v1/'})
        self.assertEqual(auth['chat_base_url'], 'https://autoroute.mobook.me/v1')
        auth = adapter._auth({'apiKey': _KEY,
                              'apiKeyBaseUrl': 'https://evil.example/v1'})
        self.assertNotIn('chat_base_url', auth)


if __name__ == '__main__':
    unittest.main()
