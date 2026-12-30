"""Coze 平台：账号存储、协议翻译、额度与适配器策略。

全部离线：上游请求都替换成假实现，**不发出任何真实网络请求**。

钉住的关键事实（来自本机 Coze 桌面端 1.1.53 / 1.1.54（TRAE轻量版）
逆向 + 真机验证）：

  · 凭证是整段 `.coze.cn` 网页 Cookie，必须含 sessionid 类会话 Cookie；
  · 对话是 select_model → message/chat → 轮询 message/list 三步；
  · `message/chat` 不带 `device_info`（否则 1007005 / 1000001）；
  · reply 的 `content` 是 JSON 字符串，正文在 `message_data.reply.content`，
    用 `reply_to_message_id` 匹配本次 message_id；
  · 积分余额是 `GET /api/marketplace/trade/credit/balance`（`/agent/quota`
    只是 Agent 额度）；
  · 每日登录积分是 `POST /api/marketplace/incentive/activity/reward`
    （查询 / 领取同一个端点），以 `activity_grant_infos[]` 的
    `granted_today` / `granted_this_time` 判到账。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from server import config
from server.platforms import _os_crypt, chromium, registry
from server.platforms.base import PlatformError
from server.platforms.coze import adapter as coze_singleton
from server.platforms.coze import catalog, client, constants as C, desktop, store
from server.platforms.coze.adapter import CozeAdapter

_COOKIE = ('has_biz_token=false; is_staff_user=false; '
           'sessionid=abc1234567890; sessionid_ss=abc1234567890; '
           'sid_tt=abc1234567890; uid_tt=deadbeef; odin_tt=cafe; '
           'other_site_cookie=ignored')


class CozeStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)

    def test_parse_cookie_filters_to_auth_names(self) -> None:
        pairs = store.parse_cookie_pairs(_COOKIE)
        self.assertEqual(pairs['sessionid'], 'abc1234567890')
        self.assertNotIn('other_site_cookie', pairs)

    def test_normalize_is_order_independent(self) -> None:
        a = store.normalize_cookie(_COOKIE)
        b = store.normalize_cookie('uid_tt=deadbeef; sessionid=abc1234567890')
        self.assertIn('sessionid=abc1234567890', a)
        self.assertEqual(store.normalize_cookie(b),
                         'sessionid=abc1234567890; uid_tt=deadbeef')

    def test_has_session_cookie(self) -> None:
        self.assertTrue(store.has_session_cookie(_COOKIE))
        self.assertFalse(store.has_session_cookie('foo=bar'))

    def test_parse_credentials_json(self) -> None:
        raw = json.dumps({'cookie': _COOKIE, 'claw_id': 'claw-1',
                          'name': '工作号'})
        cookie, claw, name = store.parse_credentials(raw)
        self.assertEqual(claw, 'claw-1')
        self.assertEqual(name, '工作号')
        self.assertIn('sessionid=abc1234567890', cookie)

    def test_public_account_masks_cookie(self) -> None:
        saved = store.save_account({'uid': 'co_1', 'cookie': _COOKIE,
                                    'userId': '1607956949108364'})
        public = store.public_account(saved)
        self.assertTrue(public['has_token'])
        self.assertTrue(public['has_cookie'])
        self.assertNotIn('abc1234567890', json.dumps(public, ensure_ascii=False))
        self.assertEqual(public['realm'], 'cn')
        self.assertEqual(public['auth_mode'], 'cookie')
        self.assertEqual(public['shared_uid'], '1607956949108364')


class CozeAesGcmTest(unittest.TestCase):
    """纯 Python AES-256-GCM：NIST 向量（验证无第三方依赖也能正确解密）。"""

    def test_aes256_block_vector(self) -> None:
        # FIPS-197 AES-256 known-answer test
        key = bytes(range(32))
        pt = bytes.fromhex('00112233445566778899aabbccddeeff')
        rks = _os_crypt._expand_key(key)
        self.assertEqual(_os_crypt._encrypt_block(pt, rks).hex(),
                         '8ea2b7ca516745bfeafc49904b496089')

    def test_gcm_empty_plaintext(self) -> None:
        # NIST GCM case 9: AES-256, K=0^32, IV=0^12, empty PT
        key, iv = bytes(32), bytes(12)
        tag = bytes.fromhex('530f8afbc74536b9a963b4f1c4cb738b')
        self.assertEqual(_os_crypt.aes_gcm_decrypt(key, iv, tag), b'')

    def test_gcm_rejects_tampering(self) -> None:
        key, iv = bytes(32), bytes(12)
        blob = bytearray(bytes.fromhex('530f8afbc74536b9a963b4f1c4cb738b'))
        blob[-1] ^= 1
        with self.assertRaises(ValueError):
            _os_crypt.aes_gcm_decrypt(key, iv, bytes(blob))


class CozeDesktopTest(unittest.TestCase):
    def test_decrypt_value_strips_host_hash(self) -> None:
        # Chromium >= 130：明文 = sha256(host_key)(32B) + 真 Cookie 值。
        # 打桩 GCM 解密，验证 decrypt_value 会剥掉前缀。
        host = '.coze.cn'
        payload = hashlib.sha256(host.encode()).digest() + b'sessionid=abc123'
        with mock.patch.object(_os_crypt, 'aes_gcm_decrypt',
                               return_value=payload):
            out = chromium.decrypt_value(b'v10' + b'\x00'*12 + b'\x00'*16,
                                         host, b'\x00'*32)
        self.assertEqual(out, 'sessionid=abc123')

    def test_decrypt_value_without_hash_prefix(self) -> None:
        # 老版本 Chromium（无域哈希前缀）应原样返回。
        with mock.patch.object(_os_crypt, 'aes_gcm_decrypt',
                               return_value=b'sessionid=plain'):
            out = chromium.decrypt_value(b'v10' + b'\x00'*12 + b'\x00'*16,
                                         '.coze.cn', b'\x00'*32)
        self.assertEqual(out, 'sessionid=plain')

    def test_decrypt_value_rejects_v20(self) -> None:
        self.assertEqual(chromium.decrypt_value(b'v20' + b'\x00'*20,
                                                '.coze.cn', b'\x00'*32), '')

    def _fake_cookie_db(self, hosts: list[tuple[str, str]]):
        """建一个空的 Cookies 文件，cookie_rows / value_of 用假行替换。"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        (base / 'Network').mkdir(parents=True)
        (base / 'Network' / 'Cookies').write_bytes(b'')
        rows = [(host, name, b'', None) for host, name in hosts]
        return base, rows

    def test_read_accounts_returns_session_group(self) -> None:
        # 回归：此前 `read_accounts` 少写 append/return，导入永远返回 None。
        base, rows = self._fake_cookie_db([
            ('.coze.cn', 'sessionid'), ('.coze.cn', 'uid_tt'),
            ('.coze.cn', 'odin_tt'), ('other.example', 'sessionid'),
        ])
        with mock.patch.object(desktop, 'user_data_dir', return_value=base), \
             mock.patch.object(chromium, 'master_key', return_value=b'k' * 32), \
             mock.patch.object(chromium, 'cookie_rows', return_value=rows), \
             mock.patch.object(chromium, 'value_of',
                               side_effect=lambda host, name, *_a: f'{name}-v'):
            out = desktop.read_accounts()
        self.assertEqual(len(out), 1)
        self.assertIn('sessionid=sessionid-v', out[0]['cookie'])
        self.assertIn('.coze.cn', out[0]['name'])
        self.assertEqual(out[0]['source'], 'desktop')

    def test_read_accounts_prefers_trae_cn_session(self) -> None:
        # Coze 1.1.55 主站迁到 lite.trae.cn：两套会话同时存在时只取 trae.cn，
        # 不把新旧 Cookie 混在一起（桌面端自己也是二选一）。
        base, rows = self._fake_cookie_db([
            ('.coze.cn', 'sessionid'), ('.coze.cn', 'uid_tt'),
            ('.trae.cn', 'sessionid'), ('.trae.cn', 'uid_tt'),
        ])
        with mock.patch.object(desktop, 'user_data_dir', return_value=base), \
             mock.patch.object(chromium, 'master_key', return_value=b'k' * 32), \
             mock.patch.object(chromium, 'cookie_rows', return_value=rows), \
             mock.patch.object(chromium, 'value_of',
                               side_effect=lambda host, name, *_a: f'{host}:{name}'):
            out = desktop.read_accounts()
        self.assertEqual(len(out), 1)
        self.assertIn('.trae.cn', out[0]['name'])
        self.assertIn('sessionid=.trae.cn:sessionid', out[0]['cookie'])
        self.assertNotIn('coze.cn', out[0]['cookie'])

    def test_read_accounts_falls_back_when_trae_is_only_device_cookie(self) -> None:
        # 实机 1.1.55 常见状态：.trae.cn 只有 odin_tt（设备号），会话还在
        # .coze.cn —— 应回退旧 Coze 分组。
        base, rows = self._fake_cookie_db([
            ('.coze.cn', 'sessionid'), ('.trae.cn', 'odin_tt'),
        ])
        with mock.patch.object(desktop, 'user_data_dir', return_value=base), \
             mock.patch.object(chromium, 'master_key', return_value=b'k' * 32), \
             mock.patch.object(chromium, 'cookie_rows', return_value=rows), \
             mock.patch.object(chromium, 'value_of',
                               side_effect=lambda host, name, *_a: f'{name}-v'):
            out = desktop.read_accounts()
        self.assertEqual(len(out), 1)
        self.assertIn('.coze.cn', out[0]['name'])

    def test_read_bundle_accepts_trae_and_coze_domains(self) -> None:
        rows = [('.trae.cn', 'sessionid', b'', None)]
        fake_blobs = {'Cookies': [b'x'], 'master-key': [b'k' * 32]}
        with mock.patch('server.platforms.bundle.read', return_value=fake_blobs), \
             mock.patch.object(desktop, '_rows_from_bytes', return_value=rows), \
             mock.patch.object(chromium, 'value_of',
                               side_effect=lambda host, name, *_a: f'{name}-v'):
            out = desktop.read_bundle({})
        self.assertEqual(len(out), 1)
        self.assertIn('.trae.cn', out[0]['name'])


class CozeCatalogTest(unittest.TestCase):
    def test_seed_models_present(self) -> None:
        ids = [m['id'] for m in catalog.default_models()]
        self.assertIn('deepseek-v4.1-flash', ids)
        self.assertIn('glm-5.1', ids)

    def test_from_model_list(self) -> None:
        rows = [{'name': 'glm-5.1', 'display_name': 'GLM 5.1',
                 'selected': True},
                {'name': 'deepseek-v4.1-flash'},
                {'name': ''}]
        out = catalog.from_model_list({'data': {'models': rows}})
        self.assertEqual([m['id'] for m in out],
                         ['glm-5.1', 'deepseek-v4.1-flash'])
        self.assertEqual(out[0]['name'], 'GLM 5.1')

    def test_normalize_is_idempotent(self) -> None:
        rows = catalog.normalize([{'id': 'glm-5.1', 'name': 'GLM 5.1'}])
        self.assertEqual(catalog.normalize(rows), rows)


class CozeProtocolTest(unittest.TestCase):
    def test_flatten_single_user_message_is_verbatim(self) -> None:
        prompt = client.flatten([{'role': 'user', 'content': 'hello'}])
        self.assertEqual(prompt, 'hello')

    def test_flatten_multi_turn_keeps_roles(self) -> None:
        prompt = client.flatten([
            {'role': 'system', 'content': 'be brief'},
            {'role': 'user', 'content': 'hi'},
            {'role': 'assistant', 'content': 'hello'},
        ])
        self.assertIn('[system]', prompt)
        self.assertIn('[assistant]', prompt)

    def test_to_completion_shape(self) -> None:
        data = client.to_completion('hello world', 'answer', 'glm-5.1')
        self.assertEqual(data['object'], 'chat.completion')
        self.assertEqual(data['choices'][0]['message']['content'], 'answer')
        self.assertGreater(data['usage']['total_tokens'], 0)

    def test_to_chunks_ends_with_usage_frame(self) -> None:
        chunks = client.to_chunks('answer', 'glm-5.1')
        self.assertEqual(chunks[0]['choices'][0]['delta']['role'], 'assistant')
        self.assertEqual(chunks[-1]['choices'], [])
        self.assertIn('usage', chunks[-1])

    def test_headers_include_agw_conv(self) -> None:
        headers = client._headers(_COOKIE)
        self.assertEqual(headers['Agw-Js-Conv'], 'str')
        self.assertEqual(headers['Cookie'], _COOKIE)

    def test_reply_parse_json_string(self) -> None:
        # 直接钉住解析形状：content 是 JSON 字符串，reply 里按 message_id 匹配。
        content = json.dumps({'message_data': {'reply': {
            'reply_to_message_id': 'mid-1', 'content': 'HTTP 404 表示找不到资源'}}})
        parsed = json.loads(content)
        reply = parsed['message_data']['reply']
        self.assertEqual(reply['reply_to_message_id'], 'mid-1')
        self.assertEqual(reply['content'], 'HTTP 404 表示找不到资源')

    def test_reply_of_reads_message_type_from_content(self) -> None:
        # 1.1.55 实测：外层消息对象没有 message_type，类型在 content JSON 里。
        content = json.dumps({
            'message_type': 'reply',
            'message_data': {'reply': {
                'reply_to_message_id': 'mid-1', 'content': 'hi'}},
        })
        reply = client.reply_of({'id': 'm1', 'content': content})
        self.assertIsNotNone(reply)
        self.assertEqual(reply['content'], 'hi')

    def test_reply_of_falls_back_to_outer_message_type(self) -> None:
        content = json.dumps({'message_data': {'reply': {
            'reply_to_message_id': 'mid-1', 'content': 'hi'}}})
        reply = client.reply_of({'message_type': 'reply', 'content': content})
        self.assertIsNotNone(reply)
        self.assertEqual(reply['content'], 'hi')

    def test_reply_of_ignores_non_reply(self) -> None:
        content = json.dumps({'message_type': 'tool_call',
                              'message_data': {'tool_call': {}}})
        self.assertIsNone(client.reply_of({'content': content}))
        self.assertIsNone(client.reply_of({'content': 'not json'}))

    def test_to_completion_parses_tool_calls(self) -> None:
        raw = json.dumps({'tool_calls': [{
            'id': 'call_1', 'type': 'function',
            'function': {'name': 'get_weather', 'arguments': '{"city":"北京"}'},
        }]}, ensure_ascii=False)
        data = client.to_completion('q', raw, 'glm-5.1')
        choice = data['choices'][0]
        self.assertEqual(choice['finish_reason'], 'tool_calls')
        self.assertIsNone(choice['message']['content'])
        call = choice['message']['tool_calls'][0]
        self.assertEqual(call['id'], 'call_1')
        self.assertEqual(call['function']['name'], 'get_weather')
        self.assertEqual(call['function']['arguments'], '{"city":"北京"}')

    def test_to_completion_keeps_normal_json_text(self) -> None:
        data = client.to_completion('q', '{"answer": 42}', 'glm-5.1')
        choice = data['choices'][0]
        self.assertEqual(choice['finish_reason'], 'stop')
        self.assertEqual(choice['message']['content'], '{"answer": 42}')

    def test_to_chunks_tool_calls(self) -> None:
        raw = json.dumps({'tool_calls': [{
            'function': {'name': 'ping', 'arguments': {'n': 1}},
        }]})
        chunks = client.to_chunks(raw, 'glm-5.1')
        delta = chunks[1]['choices'][0]['delta']
        self.assertEqual(delta['tool_calls'][0]['index'], 0)
        self.assertEqual(delta['tool_calls'][0]['function']['name'], 'ping')
        self.assertEqual(delta['tool_calls'][0]['function']['arguments'], '{"n": 1}')
        self.assertEqual(chunks[2]['choices'][0]['finish_reason'], 'tool_calls')
        self.assertEqual(chunks[-1]['choices'], [])
        self.assertIn('usage', chunks[-1])


class CozeCreditBalanceTest(unittest.TestCase):
    """`credit/balance` 的解析口径（纯函数，离线）。"""

    def test_parse_normalized_and_expiries(self) -> None:
        data = {
            'total_remain_normalized': '125.5',
            'total_balance_normalized': '200',
            'items': [
                {'source': 21, 'remaining_normalized': '100',
                 'total_normalized': '150', 'expired_at': 2000,
                 'title': '订阅积分包'},
                {'source': 24, 'remaining_normalized': '25.5',
                 'total_normalized': '50', 'expired_at': 1000},
                # 只有旧字段时按 remaining / total 回退。
                {'source': 22, 'remaining': '5', 'total': '5',
                 'expired_at': 1000},
                # 已过期 / 无余额的包不进 expires。
                {'source': 21, 'remaining_normalized': '9',
                 'expired_at': 100},
                {'source': 24, 'remaining_normalized': '0',
                 'expired_at': 3000},
            ],
        }
        out = client.parse_credit_balance(data, now=500)
        self.assertEqual(out['remaining'], 125.5)
        self.assertEqual(out['total'], 200.0)
        self.assertEqual(out['used'], 74.5)
        self.assertEqual(out['status'], 'normal')
        self.assertEqual([e['expire_at'] for e in out['expires']],
                         [1000, 1000, 2000])
        self.assertEqual(out['expires'][0]['label'], '活动积分')
        self.assertEqual(out['expires'][1]['label'], '购买积分')
        self.assertEqual(out['expires'][2]['label'], '订阅积分包')

    def test_parse_falls_back_to_items(self) -> None:
        # 顶层字段缺失（旧账号）时，按 items 汇总，单位混用也能算。
        data = {'items': [
            {'source': 21, 'remaining': '7', 'total': '10'},
            {'source': 22, 'remaining': 3, 'total': '5'},
        ]}
        out = client.parse_credit_balance(data, now=0)
        self.assertEqual(out['remaining'], 10.0)
        self.assertEqual(out['total'], 15.0)
        self.assertEqual(out['used'], 5.0)
        self.assertEqual(out['expires'], [])

    def test_parse_exhausted(self) -> None:
        out = client.parse_credit_balance(
            {'total_remain_normalized': '0',
             'total_balance_normalized': '50'}, now=0)
        self.assertEqual(out['remaining'], 0.0)
        self.assertEqual(out['used'], 50.0)
        self.assertEqual(out['status'], 'exhausted')


class CozeDailyRewardTest(unittest.TestCase):
    """每日登录积分的发放状态解析（纯函数，离线）。"""

    def test_parse_already_granted_today(self) -> None:
        out = client.parse_activity_reward({
            'activity_grant_infos': [
                {'activity_type': 1},
                {'activity_type': 2, 'granted_today': True,
                 'granted_this_time': False},
            ],
            'activity_points': [
                {'activity_type': 2, 'point_num': '60',
                 'point_num_normalized': '60', 'point_num_origin': '1500'},
            ],
        })
        self.assertEqual(out['daily_reward'], 60)
        self.assertTrue(out['granted_today'])
        self.assertFalse(out['granted_this_time'])
        self.assertEqual(out['earned_credit'], 0)

    def test_parse_fresh_grant_sums_this_call(self) -> None:
        out = client.parse_activity_reward({
            'activity_grant_infos': [
                {'activity_type': 1, 'granted_today': True,
                 'granted_this_time': True},
                {'activity_type': 2, 'granted_today': True,
                 'granted_this_time': True},
            ],
            'activity_points': [
                {'activity_type': 1, 'point_num_normalized': '30'},
                {'activity_type': 2, 'point_num_normalized': '60'},
            ],
        })
        self.assertTrue(out['granted_this_time'])
        self.assertEqual(out['daily_reward'], 60)
        self.assertEqual(out['earned_credit'], 90)

    def test_parse_not_granted(self) -> None:
        out = client.parse_activity_reward({
            'activity_grant_infos': [
                {'activity_type': 2, 'granted_today': False,
                 'granted_this_time': False},
            ],
            'activity_points': [],
        })
        self.assertFalse(out['granted_today'])
        self.assertFalse(out['granted_this_time'])
        self.assertEqual(out['earned_credit'], 0)


class _FakeResponse:
    def __init__(self, payload: dict, status: int = 200) -> None:
        self._payload = payload
        self.status_code = status
        self.text = json.dumps(payload, ensure_ascii=False)

    def json(self) -> dict:
        return self._payload


class CozeClientAsyncTest(unittest.IsolatedAsyncioTestCase):
    async def test_chat_full_chain(self) -> None:
        calls: list[tuple[str, dict]] = []

        async def fake_post(path, body, cookie, *, proxy, timeout, what='Coze'):
            calls.append((path, body or {}))
            if path == C.GET_MAIN_SESSION_PATH:
                return {'code': 0, 'data': {'session': {'id': 'sid-1'}}}
            if path == C.SELECT_MODEL_PATH:
                return {'code': 0}
            if path == C.CHAT_PATH:
                return {'code': 0, 'data': {'message_id': 'mid-1'}}
            if path == C.MESSAGE_LIST_PATH:
                return {'code': 0, 'data': {'messages': [{
                    'message_type': 'reply',
                    'content': json.dumps({'message_data': {'reply': {
                        'reply_to_message_id': 'mid-1',
                        'content': 'HTTP 404 表示找不到资源'}}}),
                }]}}
            raise AssertionError(f'unexpected path {path}')

        with mock.patch.object(client, '_post', side_effect=fake_post), \
             mock.patch.object(client.asyncio, 'sleep', new_callable=mock.AsyncMock):
            data = await client.chat(
                {'cookie': _COOKIE},
                {'model': 'glm-5.1', 'messages': [{'role': 'user', 'content': 'hi'}]},
                proxy='', timeout=10)

        paths = [p for p, _ in calls]
        self.assertEqual(paths, [C.GET_MAIN_SESSION_PATH, C.SELECT_MODEL_PATH,
                                 C.CHAT_PATH, C.MESSAGE_LIST_PATH])
        # message/chat 只带 session_id + content，绝不能带 device_info。
        chat_body = [b for p, b in calls if p == C.CHAT_PATH][0]
        self.assertEqual(set(chat_body), {'session_id', 'content'})
        self.assertEqual(data['choices'][0]['message']['content'],
                         'HTTP 404 表示找不到资源')

    async def test_reply_uses_content_message_type_and_latest_order(self) -> None:
        # 1.1.55：message/list 的 message_type 在 content JSON 里，且要倒序取最新。
        calls: list[tuple[str, dict]] = []

        async def fake_post(path, body, cookie, *, proxy, timeout, what='Coze'):
            calls.append((path, body or {}))
            if path == C.GET_MAIN_SESSION_PATH:
                return {'code': 0, 'data': {'session': {'id': 'sid-1'}}}
            if path == C.SELECT_MODEL_PATH:
                return {'code': 0}
            if path == C.CHAT_PATH:
                return {'code': 0, 'data': {'message_id': 'mid-2'}}
            if path == C.MESSAGE_LIST_PATH:
                return {'code': 0, 'data': {'messages': [
                    # 另一条旧回复不应被误认。
                    {'content': json.dumps({'message_type': 'reply',
                     'message_data': {'reply': {
                         'reply_to_message_id': 'mid-1', 'content': 'old'}}})},
                    # 本次回复：外层没有 message_type，只在 content 里。
                    {'id': 'reply-2', 'source': 2, 'content': json.dumps({
                        'message_type': 'reply',
                        'message_data': {'reply': {
                            'reply_to_message_id': 'mid-2',
                            'content': '来自 content 的回复'}}})},
                ]}}
            raise AssertionError(f'unexpected path {path}')

        with mock.patch.object(client, '_post', side_effect=fake_post), \
             mock.patch.object(client.asyncio, 'sleep', new_callable=mock.AsyncMock):
            data = await client.chat(
                {'cookie': _COOKIE},
                {'model': 'glm-5.1', 'messages': [{'role': 'user', 'content': 'hi'}]},
                proxy='', timeout=10)
        self.assertEqual(data['choices'][0]['message']['content'],
                         '来自 content 的回复')
        list_body = [b for p, b in calls if p == C.MESSAGE_LIST_PATH][0]
        self.assertIs(list_body['asc_mode'], False)
        self.assertEqual(list_body['size'], C.MESSAGE_LIST_PAGE_SIZE)

    async def test_chat_reply_tool_calls_become_message_tool_calls(self) -> None:
        raw = json.dumps({'tool_calls': [{
            'id': 'call_1', 'type': 'function',
            'function': {'name': 'get_weather', 'arguments': '{"city":"北京"}'},
        }]}, ensure_ascii=False)

        async def fake_post(path, body, cookie, *, proxy, timeout, what='Coze'):
            if path == C.GET_MAIN_SESSION_PATH:
                return {'code': 0, 'data': {'session': {'id': 'sid-1'}}}
            if path == C.SELECT_MODEL_PATH:
                return {'code': 0}
            if path == C.CHAT_PATH:
                return {'code': 0, 'data': {'message_id': 'mid-1'}}
            if path == C.MESSAGE_LIST_PATH:
                return {'code': 0, 'data': {'messages': [
                    {'content': json.dumps({'message_type': 'reply',
                     'message_data': {'reply': {
                         'reply_to_message_id': 'mid-1', 'content': raw}}})}]}}
            raise AssertionError(f'unexpected path {path}')

        with mock.patch.object(client, '_post', side_effect=fake_post), \
             mock.patch.object(client.asyncio, 'sleep', new_callable=mock.AsyncMock):
            data = await client.chat(
                {'cookie': _COOKIE},
                {'model': 'glm-5.1', 'messages': [{'role': 'user', 'content': 'hi'}]},
                proxy='', timeout=10)
        choice = data['choices'][0]
        self.assertEqual(choice['finish_reason'], 'tool_calls')
        self.assertEqual(choice['message']['tool_calls'][0]['function']['name'],
                         'get_weather')

    async def test_fetch_usage_reads_credit_balance(self) -> None:
        # 积分来自 marketplace 的交易接口，不是 agent/quota；个人号 account_type=2。
        calls: list[tuple[str, dict | None]] = []

        async def fake_get(path, cookie, *, proxy, timeout, params=None,
                           what='Coze'):
            calls.append((path, params))
            return {'code': 0, 'data': {
                'total_remain_normalized': '18.5',
                'total_balance_normalized': '20',
                'items': [],
            }}

        with mock.patch.object(client, '_get', side_effect=fake_get):
            quota = await client.fetch_usage(
                {'cookie': _COOKIE, 'userId': 'u-1'}, proxy='')
        self.assertEqual(quota['remaining'], 18.5)
        self.assertEqual(quota['total'], 20.0)
        self.assertEqual(quota['used'], 1.5)
        self.assertEqual(quota['account_id'], 'u-1')
        self.assertEqual(calls, [(C.CREDIT_BALANCE_PATH, {
            'account_type': C.ACCOUNT_TYPE_PERSONAL,
            'coze_account_id': 'u-1',
        })])

    async def test_fetch_credit_balance_resolves_user_id(self) -> None:
        # auth 上没有 userId 时，先用 /passport/account/info/v2 的 user_id_str。
        async def fake_login(auth, *, proxy=None, timeout=30.0):
            return {'user_id': 'resolved-1'}

        seen: dict = {}

        async def fake_get(path, cookie, *, proxy, timeout, params=None,
                           what='Coze'):
            seen.update(params or {})
            return {'code': 0, 'data': {'total_remain_normalized': '0'}}

        with mock.patch.object(client, 'probe_login', side_effect=fake_login), \
             mock.patch.object(client, '_get', side_effect=fake_get):
            out = await client.fetch_credit_balance(
                {'cookie': _COOKIE}, proxy='')
        self.assertEqual(seen['coze_account_id'], 'resolved-1')
        self.assertEqual(out['account_id'], 'resolved-1')
        self.assertEqual(out['remaining'], 0.0)

    async def test_business_code_error(self) -> None:
        # 设备不在线（1007005）要映射成 401 → 适配器换号，而不是当成 400。
        resp = _FakeResponse({'code': 1007005, 'msg': '当前所选设备不在线'})
        ctx = mock.MagicMock()
        ctx.__aenter__ = mock.AsyncMock(return_value=ctx)
        ctx.__aexit__ = mock.AsyncMock(return_value=None)
        ctx.post = mock.AsyncMock(return_value=resp)
        with mock.patch.object(config, 'http_client', return_value=ctx):
            with self.assertRaises(PlatformError) as cm:
                await client._post(C.CHAT_PATH, {}, _COOKIE, proxy='', timeout=5)
        self.assertEqual(cm.exception.status, 401)

    async def test_claim_daily_reward_success(self) -> None:
        calls: list[tuple[str, dict]] = []

        async def fake_post(path, body, cookie, *, proxy, timeout, what='Coze'):
            calls.append((path, body or {}))
            return {'code': 0, 'data': {
                'activity_grant_infos': [
                    {'activity_type': 1},
                    {'activity_type': 2, 'granted_today': True,
                     'granted_this_time': True},
                ],
                'activity_points': [
                    {'activity_type': 2, 'point_num_normalized': '60'},
                ],
            }}

        with mock.patch.object(client, '_post', side_effect=fake_post):
            out = await client.claim_daily_reward(
                {'cookie': _COOKIE}, proxy='', timeout=10)
        self.assertEqual(calls[0][0], C.ACTIVITY_REWARD_PATH)
        self.assertEqual(calls[0][1], {
            'activity_types': [C.ACTIVITY_NEW_USER, C.ACTIVITY_DAILY_LOGIN],
            'source': C.ACTIVITY_SOURCE,
        })
        self.assertTrue(out['ok'])
        self.assertFalse(out['already'])
        self.assertTrue(out['checked_in'])
        self.assertEqual(out['reward'], 60)
        self.assertEqual(out['earned_credit'], 60)

    async def test_claim_daily_reward_already_today(self) -> None:
        async def fake_post(path, body, cookie, *, proxy, timeout, what='Coze'):
            return {'code': 0, 'data': {
                'activity_grant_infos': [
                    {'activity_type': 1},
                    {'activity_type': 2, 'granted_today': True,
                     'granted_this_time': False},
                ],
                'activity_points': [
                    {'activity_type': 2, 'point_num_normalized': '60'},
                ],
            }}

        with mock.patch.object(client, '_post', side_effect=fake_post):
            out = await client.claim_daily_reward(
                {'cookie': _COOKIE}, proxy='', timeout=10)
        self.assertTrue(out['ok'])
        self.assertTrue(out['already'])
        self.assertEqual(out['earned_credit'], 0)
        self.assertIn('今日已领取', out['message'])

    async def test_claim_daily_reward_not_granted_is_failure(self) -> None:
        # 接口 200 但 granted_today 为假：没有到账，必须如实报失败。
        async def fake_post(path, body, cookie, *, proxy, timeout, what='Coze'):
            return {'code': 0, 'data': {
                'activity_grant_infos': [
                    {'activity_type': 2, 'granted_today': False,
                     'granted_this_time': False},
                ],
                'activity_points': [
                    {'activity_type': 2, 'point_num_normalized': '60'},
                ],
            }}

        with mock.patch.object(client, '_post', side_effect=fake_post):
            out = await client.claim_daily_reward(
                {'cookie': _COOKIE}, proxy='', timeout=10)
        self.assertFalse(out['ok'])
        self.assertFalse(out['already'])
        self.assertFalse(out['checked_in'])
        self.assertEqual(out['earned_credit'], 0)
        self.assertIn('未发放', out['message'])

    async def test_checkin_unknown_account(self) -> None:
        with self.assertRaises(PlatformError):
            await coze_singleton.checkin('nonexistent')


class CozeAdapterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)

    def test_import_from_desktop(self) -> None:
        fake = [{'cookie': _COOKIE, 'source': 'desktop', 'name': 'Coze 桌面端'}]
        with mock.patch('server.platforms.coze.desktop.read_accounts',
                        return_value=fake), \
             mock.patch('server.platforms.coze.desktop.storage_paths',
                        return_value=[{'path': 'C:/Coze/Cookies'}]):
            result = coze_singleton.import_from_desktop()
        self.assertEqual(len(result['imported']), 1)
        self.assertEqual(result['failed'], [])
        self.assertTrue(result['imported'][0]['has_cookie'])
        self.assertEqual(result['sources'], ['C:/Coze/Cookies'])

    def test_registry_and_route(self) -> None:
        self.assertIs(registry.get('coze'), coze_singleton)
        self.assertEqual(registry.route_model('coze/glm-5.1'),
                         ('coze', 'glm-5.1', None))

    def test_capabilities(self) -> None:
        self.assertTrue(coze_singleton.supports_checkin)
        self.assertTrue(coze_singleton.supports_cookie_import)
        self.assertFalse(coze_singleton.supports_key_import)
        self.assertEqual(coze_singleton.model_prefix, 'coze/')

    def test_import_requires_session_cookie(self) -> None:
        with self.assertRaises(PlatformError):
            coze_singleton.import_account({'cookie': 'foo=bar'})

    def test_import_account_and_public(self) -> None:
        pub = coze_singleton.import_account({'cookie': _COOKIE,
                                             'claw_id': 'claw-1'})
        self.assertTrue(pub['has_token'])
        self.assertEqual(pub['claw_id'], 'claw-1')
        self.assertNotIn('abc1234567890', json.dumps(pub, ensure_ascii=False))
        # 同一 Cookie 重复导入命中同一 uid。
        again = coze_singleton.import_account({'cookie': _COOKIE})
        self.assertEqual(again['uid'], pub['uid'])

    def test_import_dedupes_rotated_cookie_by_session(self) -> None:
        # 其它认证 Cookie 轮换（如 uid_tt / sid_guard）但 sessionid 未变时，
        # 重新导入应命中同一账号文件，而不是新增一条重复账号。
        first = coze_singleton.import_account({'cookie': _COOKIE})
        rotated = _COOKIE.replace('uid_tt=deadbeef', 'uid_tt=rotated-new')
        second = coze_singleton.import_account({'cookie': rotated})
        self.assertEqual(second['uid'], first['uid'])
        self.assertEqual(len(store.list_accounts()), 1)

    def test_credits_reads_credit_balance(self) -> None:
        adapter = CozeAdapter()
        uid = adapter.import_account({'cookie': _COOKIE})['uid']
        fake = {
            'account_id': 'real-user-1', 'total': 20.0, 'remaining': 18.0,
            'used': 2.0, 'status': 'normal',
            'expires': [{'amount': 18.0, 'expire_at': 4102444800,
                         'label': '订阅积分'}],
        }
        calls: list[dict] = []

        async def fake_balance(auth, **kwargs):
            calls.append({'auth': auth, **kwargs})
            return fake

        with mock.patch.object(client, 'fetch_credit_balance',
                               side_effect=fake_balance):
            out = asyncio.run(adapter.credits(uid))
        self.assertEqual(out['credits'], 18)
        self.assertEqual(out['remain'], 18.0)
        self.assertEqual(out['limit'], 20.0)
        self.assertEqual(out['used'], 2.0)
        self.assertEqual(out['source'], 'coze/credit_balance')
        self.assertEqual(out['next_expire_at'], 4102444800)
        self.assertFalse(out['checked_in'])
        self.assertEqual(calls[0]['account_type'], C.ACCOUNT_TYPE_PERSONAL)
        # 查到的真实 user_id 会登记到账号上，供后续请求复用。
        self.assertEqual(store.read_account(uid)['userId'], 'real-user-1')
        # 第二次命中缓存，不再打上游。
        with mock.patch.object(client, 'fetch_credit_balance',
                               side_effect=fake_balance):
            again = asyncio.run(adapter.credits(uid))
        self.assertEqual(again['credits'], 18)
        self.assertEqual(len(calls), 1)

    def test_credits_does_not_auto_create_trae_account(self) -> None:
        adapter = CozeAdapter()
        uid = adapter.import_account({'cookie': _COOKIE})['uid']
        fake = {
            'account_id': '1607956949108364', 'total': 20.0,
            'remaining': 18.0, 'used': 2.0, 'status': 'normal',
            'expires': [],
        }

        async def fake_balance(auth, **kwargs):
            return fake

        from server.platforms.trae import store as trae_store
        with mock.patch.object(client, 'fetch_credit_balance',
                               side_effect=fake_balance):
            asyncio.run(adapter.credits(uid))
        self.assertIsNone(trae_store.read_account('1607956949108364'))
        self.assertEqual(store.read_account(uid)['userId'],
                         '1607956949108364')

    def test_checkin_claims_daily_reward_and_drops_cache(self) -> None:
        adapter = CozeAdapter()
        uid = adapter.import_account({'cookie': _COOKIE})['uid']
        adapter._quota[uid] = (time.time() + 1000, {'credits': 999})
        seen: dict = {}

        async def fake_claim(auth, **kwargs):
            seen.update({'auth': auth, **kwargs})
            return {'ok': True, 'checked_in': True, 'already': False,
                    'earned_credit': 60, 'reward': 60,
                    'message': '每日登录积分到账 60 积分'}

        with mock.patch.object(client, 'claim_daily_reward',
                               side_effect=fake_claim):
            out = asyncio.run(adapter.checkin(uid))
        self.assertIn('sessionid=abc1234567890', seen['auth']['cookie'])
        self.assertTrue(out['ok'])
        self.assertTrue(out['checked_in'])
        self.assertFalse(out['already'])
        self.assertEqual(out['earned_credit'], 60)
        self.assertEqual(out['reward'], 60)
        self.assertEqual(out['uid'], uid)
        self.assertNotIn(uid, adapter._quota)
        stored = store.read_account(uid)['checkin']
        self.assertEqual(stored['last_result'], 'ok')
        self.assertEqual(stored['checked_day'], time.strftime('%Y-%m-%d'))

        async def fake_balance(auth, **kwargs):
            return {'account_id': 'real-user-1', 'total': 20.0,
                    'remaining': 18.0, 'used': 2.0, 'status': 'normal',
                    'expires': []}

        with mock.patch.object(client, 'fetch_credit_balance',
                               side_effect=fake_balance):
            snap = asyncio.run(adapter.credits(uid))
        self.assertTrue(snap['checked_in'])

    def test_checkin_already_today_earns_nothing(self) -> None:
        adapter = CozeAdapter()
        uid = adapter.import_account({'cookie': _COOKIE})['uid']

        async def fake_claim(auth, **kwargs):
            return {'ok': True, 'checked_in': True, 'already': True,
                    'earned_credit': 60, 'reward': 60,
                    'message': '今日已领取每日登录积分（60 积分）'}

        with mock.patch.object(client, 'claim_daily_reward',
                               side_effect=fake_claim):
            out = asyncio.run(adapter.checkin(uid))
        self.assertTrue(out['ok'])
        self.assertTrue(out['already'])
        self.assertEqual(out['earned_credit'], 0)
        self.assertEqual(store.read_account(uid)['checkin']['last_result'],
                         'already')


if __name__ == '__main__':
    unittest.main()
