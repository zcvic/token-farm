"""Loomy 平台：协议原语、账号文件、适配器策略。

全部离线：登录 / 对话 / 签到 / 积分都替换成假客户端，测的是
「上游字段 → token-farm 形状」的翻译与选号 / 续期策略。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import tempfile
import threading
import time
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest import mock

import httpx

from server import config, db
from server.platforms.base import PlatformError
from server.platforms.loomy import (client, constants as C, crypto, desktop, login,
                                    signer, store, wechat)
from server.platforms.loomy.adapter import (LoomyAdapter, _multiplier_of,
                                            _no_think_messages, _points_of,
                                            _scan_sse)
from server.services import credits as creditsvc


# ── 测试用 DER 构造 ────────────────────────────────────────
def _der_len(length: int) -> bytes:
    if length < 0x80:
        return bytes([length])
    raw = length.to_bytes((length.bit_length() + 7) // 8, 'big')
    return bytes([0x80 | len(raw)]) + raw


def _der_int(value: int) -> bytes:
    raw = value.to_bytes(max(1, (value.bit_length() + 7) // 8), 'big')
    if raw[0] & 0x80:
        raw = b'\x00' + raw
    return b'\x02' + _der_len(len(raw)) + raw


def _spki_b64(modulus: int, exponent: int) -> str:
    rsa_public = _der_int(modulus) + _der_int(exponent)
    rsa_public = b'\x30' + _der_len(len(rsa_public)) + rsa_public
    algorithm = bytes.fromhex('300d06092a864886f70d0101010500')
    bit_string = b'\x03' + _der_len(len(rsa_public) + 1) + b'\x00' + rsa_public
    body = algorithm + bit_string
    der = b'\x30' + _der_len(len(body)) + body
    return base64.b64encode(der).decode()


class LoomyCryptoTest(unittest.TestCase):
    def test_der_numbers_roundtrip(self) -> None:
        modulus = int.from_bytes(b'\x7f' + b'\x11' * 63, 'big')
        payload = _spki_b64(modulus, 65537)
        der = base64.b64decode(payload)
        n, e = crypto.der_to_numbers(der)
        self.assertEqual(n, modulus)
        self.assertEqual(e, 65537)

    def test_rsa_encrypt_matches_manual_pkcs1(self) -> None:
        modulus = int.from_bytes(b'\x00\xff' + b'\x22' * 62, 'big')
        size = (modulus.bit_length() + 7) // 8
        message = b'secret-password'
        padding = b'\x01' * (size - len(message) - 3)
        block = b'\x00\x02' + padding + b'\x00' + message
        expected = pow(int.from_bytes(block, 'big'), 65537, modulus)
        out = crypto.rsa_encrypt(_spki_b64(modulus, 65537),
                                 message.decode(), rng=padding)
        self.assertEqual(base64.b64decode(out),
                         expected.to_bytes(size, 'big'))

    def test_rsa_rejects_overlong_message(self) -> None:
        modulus = int.from_bytes(b'\xff' * 16, 'big')  # 128-bit → 16 bytes
        with self.assertRaises(ValueError):
            crypto.rsa_encrypt(_spki_b64(modulus, 65537), 'x' * 20)


class LoomySignerTest(unittest.TestCase):
    def test_string_to_sign_has_nine_lines(self) -> None:
        text = signer.string_to_sign(
            method='post', path='/login/account/getPuKey', body='',
            date='Tue, 18 Nov 2026 00:00:00 GMT', nonce='n-1')
        lines = text.split('\n')
        self.assertEqual(len(lines), 9)
        self.assertEqual(lines[0], 'POST')
        self.assertEqual(lines[1], '/login/account/getPuKey')
        self.assertEqual(lines[2], '')
        self.assertEqual(lines[3], '')          # 空 body → 无 Content-MD5
        self.assertEqual(lines[4], 'application/json')
        self.assertEqual(lines[7], '')
        self.assertEqual(lines[8], '')

    def test_sign_is_hmac_sha1_of_string_to_sign(self) -> None:
        kwargs = dict(method='POST', path='/login/account/byPwd',
                      body='{"a":1}', date='d', nonce='n')
        expected = base64.b64encode(hmac.new(
            b'secret', signer.string_to_sign(**kwargs).encode(), hashlib.sha1
        ).digest()).decode()
        self.assertEqual(signer.sign(secret='secret', **kwargs), expected)

    def test_build_headers_shape(self) -> None:
        headers = signer.build_headers(
            'ak-id', 'ak-secret', method='POST', path='/x', body='{}',
            clock=1700000000)
        self.assertTrue(headers['Authorization'].startswith('account ak-id:'))
        self.assertEqual(headers['Content-Type'], 'application/json')
        self.assertEqual(headers['Content-MD5'],
                         base64.b64encode(hashlib.md5(b'{}').digest()).decode())
        self.assertTrue(headers['Date'].endswith('GMT'))
        self.assertTrue(headers['Nonce'])


class LoomyStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)

    def test_derive_uid_prefers_userid_then_phone(self) -> None:
        self.assertEqual(store.derive_uid('123', '13800000000', 's'), '123')
        self.assertEqual(store.derive_uid('', '13800000000', 's'), '13800000000')
        hashed = store.derive_uid('', '', 'session-value')
        self.assertTrue(hashed.startswith('s_'))
        self.assertEqual(hashed, store.derive_uid('', '', 'session-value'))
        with self.assertRaises(ValueError):
            store.derive_uid('', '', '')

    def test_public_account_hides_session_and_password(self) -> None:
        saved = store.save_account({
            'uid': 'u-1', 'session': 'very-secret-session-token',
            'password': 'very-secret-password', 'phone': '13800000000',
            'nickname': '小明',
        })
        public = store.public_account(saved)
        dumped = json.dumps(public, ensure_ascii=False)
        self.assertNotIn('very-secret-session-token', dumped)
        self.assertNotIn('very-secret-password', dumped)
        self.assertTrue(public['has_token'])
        self.assertTrue(public['has_password'])
        self.assertFalse(public['has_refresh_token'])
        self.assertEqual(public['realm'], 'cn')
        self.assertEqual(public['phone'], '13800000000')

    def test_safe_id_rejects_traversal(self) -> None:
        for bad in ('../x', 'a/b', 'a\\b', '', 'x' * 200):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    store.safe_id(bad)


class LoomyDesktopTest(unittest.TestCase):
    """本机客户端登录态的读取（只读、按 `<用户目录>/userData` 扫）。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'Loomy'
        patch = mock.patch.dict(os.environ,
                                {'LOOMY_CLIENT_ROOT': str(self.root)})
        patch.start()
        self.addCleanup(patch.stop)

    def _write(self, user: str, payload: dict) -> Path:
        path = self.root / user / 'userData' / desktop.SESSION_FILE
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(payload), encoding='utf-8')
        return path

    def test_reads_every_client_install(self) -> None:
        first = self._write('aaaa', {'session': 's1', 'userid': '11',
                                     'phone': '13800000000',
                                     'updatedAt': 1763000000000})
        self._write('bbbb', {'session': 's2', 'userid': '22'})
        paths = [item['path'] for item in desktop.storage_paths()]
        self.assertEqual(paths, [first, self.root / 'bbbb' / 'userData'
                                 / desktop.SESSION_FILE])
        accounts = desktop.read_accounts()
        self.assertEqual([a['session'] for a in accounts], ['s1', 's2'])
        self.assertEqual(accounts[0]['phone'], '13800000000')
        self.assertEqual(accounts[0]['userid'], '11')
        self.assertEqual(accounts[0]['source'], 'desktop')
        # 客户端文件没有昵称：用手机尾号占位，导入时不再打 baseInfo
        self.assertEqual(accounts[0]['nickname'], 'Loomy 0000')
        # 毫秒 → 秒，并按客户端声称的 14 天算到期
        self.assertEqual(accounts[0]['obtainedAt'], 1763000000)
        self.assertEqual(accounts[0]['expireAt'],
                         1763000000 + C.SESSION_EXPIRE_SECONDS)
        # 没有时间戳的条目由适配器按导入时刻补
        self.assertEqual(accounts[1]['obtainedAt'], 0)

    def test_skips_empty_and_duplicate_sessions(self) -> None:
        self._write('aaaa', {'session': 'same'})
        self._write('bbbb', {'session': 'same'})
        self._write('cccc', {'session': '   '})
        self.assertEqual(len(desktop.read_accounts()), 1)

    def test_ignores_files_outside_userdata(self) -> None:
        stray = self.root / 'aaaa' / desktop.SESSION_FILE
        stray.parent.mkdir(parents=True)
        stray.write_text('{"session": "nope"}', encoding='utf-8')
        self.assertEqual(desktop.read_accounts(), [])

    def test_missing_root_is_not_an_error(self) -> None:
        self.assertEqual(desktop.storage_paths(), [])
        self.assertEqual(desktop.read_accounts(), [])

    def test_broken_json_is_skipped(self) -> None:
        path = self.root / 'aaaa' / 'userData' / desktop.SESSION_FILE
        path.parent.mkdir(parents=True)
        path.write_text('{oops', encoding='utf-8')
        self.assertEqual(desktop.read_accounts(), [])

    def test_read_bundle_imports_every_uploaded_session(self) -> None:
        """一台机器上可能有多份客户端：客户端把每一份都发上来，全部导入。"""
        def file(payload: object) -> dict:
            return {'name': desktop.SESSION_FILE,
                    'data': base64.b64encode(
                        json.dumps(payload).encode('utf-8')).decode('ascii')}

        files = [
            file({'session': 's1', 'userid': '11', 'phone': '13800000000',
                  'updatedAt': 1763000000000}),
            file({'session': 's2', 'userid': '22'}),
            file({'session': 's1', 'userid': 'dup'}),
            file({'session': '   '}),
        ]
        accounts = desktop.read_bundle(files)
        self.assertEqual([a['session'] for a in accounts], ['s1', 's2'])
        self.assertEqual(accounts[0]['nickname'], 'Loomy 0000')
        self.assertEqual(accounts[0]['obtainedAt'], 1763000000)
        # 路径属于用户电脑：不回到服务端
        self.assertNotIn('desktopPath', accounts[0])

    def test_read_bundle_rejects_files_without_a_session(self) -> None:
        files = [{'name': desktop.SESSION_FILE,
                  'data': base64.b64encode(b'{"userid": "11"}').decode()}]
        with self.assertRaises(ValueError):
            desktop.read_bundle(files)

    def test_local_import_spec_uses_a_glob_for_the_hash_dir(self) -> None:
        entries = LoomyAdapter.local_import_spec()
        paths = [item['path'] for item in entries if item['path']]
        self.assertTrue(any('*/userData' in path for path in paths), paths)
        self.assertTrue(any(item.get('env') == 'LOOMY_CLIENT_ROOT'
                            for item in entries), entries)


class _FakeStreamResponse:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)
        self.closed = False
        self.headers = {'content-type': 'text/event-stream'}

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


class LoomyAdapterTest(unittest.TestCase):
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
        self.adapter = LoomyAdapter()

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db

    def _seed(self, **overrides) -> dict:
        data = {
            'uid': 'u-1', 'session': 'session-1', 'password': 'pw',
            'phone': '13800000000', 'nickname': 'n', 'obtainedAt': int(time.time()),
        }
        data.update(overrides)
        store.save_account(data)
        return data

    # ── 解析 ──────────────────────────────────────────────
    def test_points_of_ignores_signin_current_balance(self) -> None:
        self.assertEqual(_points_of({'availableBalance': 5}), 5)
        self.assertEqual(_points_of({'totalBalance': 7}), 7)
        # 签到响应的 currentBalance 与 points/records 不是同一口径
        self.assertIsNone(_points_of({'currentBalance': 99}))

    def test_multiplier_last_x_wins(self) -> None:
        self.assertEqual(_multiplier_of({'multiplier': 2.0}), 2.0)
        # 0.0 是合法倍率，不能被当成缺失再从名字里读 2.6
        self.assertEqual(_multiplier_of(
            {'multiplier': 0.0, 'name': 'Spark X2.6'}), 0.0)
        self.assertEqual(_multiplier_of(
            {'name': 'Spark-X2.6 正式版(限时免费)(x0.0)', 'multiplier': 0}),
            0.0)
        self.assertIsNone(_multiplier_of({'multiplier': None, 'name': 'auto'}))

    def test_from_live_pins_spark_multiplier_and_keeps_1214(self) -> None:
        spark = LoomyAdapter._from_live(
            {'id': 'spark-x2.6', 'name': 'Spark X2.6', 'type': 'chat',
             'context_length': 1048576})
        self.assertEqual(spark['multiplier'], 0.0)
        snapshot = LoomyAdapter._from_live(
            {'id': 'deepseek-v4.1-flash-1214', 'name': 'DeepSeek V4.1 Flash 1214',
             'type': 'chat', 'context_length': 1000000})
        self.assertEqual(snapshot['id'], 'deepseek-v4.1-flash-1214')
        self.assertEqual(snapshot['wire_id'], 'deepseek-v4.1-flash-1214')

    def test_scan_sse_extracts_usage_and_first_content(self) -> None:
        usage: dict = {}
        pending, saw, error = _scan_sse(
            b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n'
            b'data: {"choices":[{"delta":{"content":"hi"}}]}\n',
            usage)
        self.assertTrue(saw)
        self.assertEqual(error, '')
        self.assertEqual(pending, b'')
        pending, saw, error = _scan_sse(
            b'data: {"choices":[{"delta":{"content":"!"}}],"usage":'
            b'{"prompt_tokens":3,"completion_tokens":4,"points_consumed":2}}\n',
            usage)
        self.assertTrue(saw)
        self.assertEqual(usage['prompt_tokens'], 3)
        self.assertEqual(usage['credit'], 2.0)

    def test_scan_sse_keeps_partial_line(self) -> None:
        usage: dict = {}
        pending, saw, _ = _scan_sse(b'data: {"choices":[{"delta":{"con', usage)
        self.assertEqual(pending, b'data: {"choices":[{"delta":{"con')
        self.assertFalse(saw)

    # ── 关闭思考（/no_think）──────────────────────────────
    def test_no_think_only_when_client_asks(self) -> None:
        body = {'messages': [{'role': 'user', 'content': 'hi'}]}
        self.assertIsNone(_no_think_messages(body))
        self.assertEqual(body['messages'][0]['content'], 'hi')
        self.assertIsNone(_no_think_messages(
            {'messages': [{'role': 'user', 'content': 'hi'}],
             'reasoning_effort': 'high'}))

    def test_no_think_prefixes_first_user_message(self) -> None:
        body = {'reasoning_effort': 'none',
                'messages': [{'role': 'system', 'content': 's'},
                             {'role': 'user', 'content': 'hi'},
                             {'role': 'user', 'content': 'again'}]}
        out = _no_think_messages(body)
        self.assertEqual([m['content'] for m in out], ['s', '/no_think hi', 'again'])
        # 不改调用方传进来的请求体
        self.assertEqual(body['messages'][1]['content'], 'hi')

    def test_no_think_accepts_thinking_flags(self) -> None:
        for extra in ({'enable_thinking': False},
                      {'chat_template_kwargs': {'enable_thinking': False}}):
            with self.subTest(extra=extra):
                out = _no_think_messages(
                    {'messages': [{'role': 'user', 'content': 'hi'}], **extra})
                self.assertEqual(out[0]['content'], '/no_think hi')

    def test_no_think_does_not_double_prefix(self) -> None:
        out = _no_think_messages({'reasoning_effort': 'none',
                                  'messages': [{'role': 'user',
                                                'content': '/no_think hi'}]})
        self.assertIsNone(out)

    def test_no_think_handles_multimodal_content(self) -> None:
        out = _no_think_messages({'reasoning_effort': 'none', 'messages': [{
            'role': 'user',
            'content': [{'type': 'text', 'text': 'look'},
                        {'type': 'image_url', 'image_url': {'url': 'x'}}]}]})
        self.assertEqual(out[0]['content'][0]['text'], '/no_think look')
        self.assertEqual(out[0]['content'][1]['type'], 'image_url')

    # ── 导入 / 续期 ───────────────────────────────────────
    def test_import_session_only_derives_uid(self) -> None:
        with mock.patch.object(client, 'query_base_info_sync',
                               return_value={'userid': 'u-9',
                                             'nickname': '昵称'}) as info:
            public = self.adapter.import_account({'session': 'abc123'})
        info.assert_called_once()
        self.assertEqual(public['uid'], 'u-9')
        self.assertEqual(public['nickname'], '昵称')
        self.assertTrue(public['has_token'])
        self.assertFalse(public['has_password'])

    def test_import_with_password_logs_in(self) -> None:
        fake = {
            'session': 'new-session', 'userid': 'u-7', 'phone': '13900000000',
            'nickname': '新号', 'expire_at': int(time.time()) + 3600,
        }
        with mock.patch.object(client, 'login_by_password_sync',
                               return_value=fake) as login:
            public = self.adapter.import_account({
                'phone': '13900000000', 'password': 'pw-1',
            })
        login.assert_called_once()
        self.assertEqual(public['uid'], 'u-7')
        self.assertTrue(public['has_password'])
        raw = store.read_account('u-7')
        self.assertEqual(raw['session'], 'new-session')
        self.assertEqual(raw['password'], 'pw-1')

    def test_import_requires_credentials(self) -> None:
        with self.assertRaises(PlatformError):
            self.adapter.import_account({'nickname': 'x'})

    def test_import_from_desktop_skips_bad_entries(self) -> None:
        sessions = [
            {'phone': '13800000000', 'userid': 'u-1', 'session': 's1',
             'source': 'desktop'},
            {'source': 'desktop'},          # 既没 session 也没密码
        ]
        info = mock.patch.object(
            client, 'query_base_info_sync',
            side_effect=PlatformError('登录已失效', status=401,
                                      code='login_expired'))
        with mock.patch.object(desktop, 'read_accounts',
                               return_value=sessions), \
                mock.patch.object(desktop, 'storage_paths', return_value=[
                    {'path': 'C:/Users/Public/Loomy/aaaa/userData/auth-session.json',
                     'user': 'aaaa'}]), info:
            out = self.adapter.import_from_desktop()
        self.assertEqual(out['platform'], 'loomy')
        self.assertEqual(len(out['imported']), 1)
        self.assertEqual(out['imported'][0]['uid'], 'u-1')
        self.assertEqual(len(out['failed']), 1)
        self.assertIn('auth-session.json', out['sources'][0])

    def test_import_from_desktop_writes_session(self) -> None:
        with mock.patch.object(desktop, 'read_accounts', return_value=[
                {'phone': '13800000000', 'userid': 'u-5', 'session': 'from-client',
                 'nickname': '', 'source': 'desktop'}]), \
                mock.patch.object(desktop, 'storage_paths', return_value=[]), \
                mock.patch.object(client, 'query_base_info_sync',
                                  return_value={'nickname': '本机号'}):
            self.adapter.import_from_desktop()
        raw = store.read_account('u-5')
        self.assertEqual(raw['session'], 'from-client')
        self.assertEqual(raw['nickname'], '本机号')
        # 只有会话没有密码：能用到失效为止，不能续期
        self.assertEqual(raw['password'], '')
        self.assertEqual(raw['source'], 'desktop')

    def test_refresh_requires_password(self) -> None:
        self._seed(password='')
        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(self.adapter.refresh_account('u-1'))
        self.assertEqual(ctx.exception.code, 'no_password')

    def test_refresh_relogins_and_saves(self) -> None:
        self._seed(session='old')
        with mock.patch.object(client, 'login_by_password',
                               new=mock.AsyncMock(return_value={
                                   'session': 'fresh', 'userid': 'u-1',
                                   'phone': '13800000000',
                                   'expire_at': int(time.time()) + 60})) as login:
            asyncio.run(self.adapter.refresh_account('u-1'))
        login.assert_awaited_once()
        self.assertEqual(store.read_account('u-1')['session'], 'fresh')

    # ── 选号 ──────────────────────────────────────────────
    def test_candidates_skip_disabled_and_cooling(self) -> None:
        self._seed(uid='u-1')
        self._seed(uid='u-2', disabled=True)
        self._seed(uid='u-3', coolingUntil=time.time() + 600)
        ids = [a['uid'] for a in self.adapter._candidates()]
        self.assertEqual(ids, ['u-1'])

    def test_candidates_skip_checkin_only(self) -> None:
        """仅签到账号不参与推理，但仍在账号列表里照常做任务。"""
        self._seed(uid='u-1')
        self._seed(uid='u-2', checkinOnly=True)
        ids = [a['uid'] for a in self.adapter._candidates()]
        self.assertEqual(ids, ['u-1'])

    def test_checkin_only_state_roundtrip(self) -> None:
        """仅签到与完全停用互斥：开一个必须清掉另一个。"""
        self._seed(uid='u-1')
        only = store.set_checkin_only('u-1', True)
        self.assertTrue(only['checkin_only'])
        self.assertFalse(only['disabled'])

        frozen = store.set_disabled('u-1', True, '完全停用')
        self.assertTrue(frozen['disabled'])
        self.assertFalse(frozen['checkin_only'])

        only_again = store.set_checkin_only('u-1', True)
        self.assertTrue(only_again['checkin_only'])
        self.assertFalse(only_again['disabled'])

        off = store.set_checkin_only('u-1', False)
        self.assertFalse(off['checkin_only'])

    def test_weights_rotate_first_choice(self) -> None:
        self._seed(uid='u-1', weight=1)
        self._seed(uid='u-2', weight=1)
        firsts = [self.adapter._candidates()[0]['uid'] for _ in range(4)]
        self.assertEqual(sorted(firsts), ['u-1', 'u-1', 'u-2', 'u-2'])

    def test_affinity_pins_account(self) -> None:
        self._seed(uid='u-1', weight=1)
        self._seed(uid='u-2', weight=1)
        self.adapter._affinity.bind('k', 'u-2')
        self.assertEqual(self.adapter._candidates('k')[0]['uid'], 'u-2')

    # ── 保底积分（默认 5000，只对 Loomy）──────────────────
    def test_floor_pushes_low_balance_accounts_to_the_end(self) -> None:
        self._seed(uid='u-1')
        self._seed(uid='u-2')
        creditsvc.record_platform_balance('loomy', 'u-1', 100)
        creditsvc.record_platform_balance('loomy', 'u-2', 9000)
        ids = [a['uid'] for a in self.adapter._candidates()]
        self.assertEqual(ids, ['u-2', 'u-1'])
        # 0 = 关闭：恢复成原来的 SWRR 顺序（u-1 先）
        self.assertEqual(self.adapter._candidates(floor=0)[0]['uid'], 'u-1')

    def test_floor_still_uses_accounts_when_everyone_is_below(self) -> None:
        """全池都低于保底时必须退化到原候选，而不是没有账号可用。"""
        self._seed(uid='u-1')
        self._seed(uid='u-2')
        creditsvc.record_platform_balance('loomy', 'u-1', 100)
        creditsvc.record_platform_balance('loomy', 'u-2', 200)
        ids = {a['uid'] for a in self.adapter._candidates()}
        self.assertEqual(ids, {'u-1', 'u-2'})

    def test_floor_ignores_accounts_without_registered_balance(self) -> None:
        """余额从没登记过（新导入的号）不参与判断，不能被当成 0 分。"""
        self._seed(uid='u-1')
        self._seed(uid='u-2')
        creditsvc.record_platform_balance('loomy', 'u-1', 100)
        ids = [a['uid'] for a in self.adapter._candidates()]
        self.assertEqual(ids, ['u-2', 'u-1'])

    def test_affinity_yields_when_bound_account_is_below_floor(self) -> None:
        self._seed(uid='u-1')
        self._seed(uid='u-2')
        creditsvc.record_platform_balance('loomy', 'u-1', 100)
        creditsvc.record_platform_balance('loomy', 'u-2', 9000)
        self.adapter._affinity.bind('k', 'u-1')
        self.assertEqual(self.adapter._candidates('k')[0]['uid'], 'u-2')

    # ── 对话 ──────────────────────────────────────────────
    def test_chat_nonstream_passthrough_model_and_credit(self) -> None:
        self._seed()
        captured: dict = {}

        async def fake_chat(session, body, **kwargs):
            captured.update(body)
            return {'choices': [{'message': {'content': 'ok'}}],
                    'usage': {'prompt_tokens': 1, 'completion_tokens': 2,
                              'points_consumed': 3}}

        with mock.patch.object(client, 'chat', new=fake_chat):
            chat = asyncio.run(self.adapter.chat(
                'deepseek-v4.1-flash-1214',
                {'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(captured['model'], 'deepseek-v4.1-flash-1214')
        self.assertEqual(chat.payload['choices'][0]['message']['content'], 'ok')
        self.assertEqual(chat.usage['credit'], 3.0)
        self.assertEqual(chat.model, 'loomy/deepseek-v4.1-flash-1214')

    def test_chat_old_model_id_passes_through_verbatim(self) -> None:
        self._seed()
        captured: dict = {}

        async def fake_chat(session, body, **kwargs):
            captured.update(body)
            return {'choices': [], 'usage': {}}

        with mock.patch.object(client, 'chat', new=fake_chat):
            asyncio.run(self.adapter.chat(
                'deepseek-v4.1-flash-1017',
                {'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(captured['model'], 'deepseek-v4.1-flash-1017')

    def test_chat_sends_no_think_prefix(self) -> None:
        self._seed()
        captured: dict = {}

        async def fake_chat(session, body, **kwargs):
            captured.update(body)
            return {'choices': [], 'usage': {}}

        body = {'reasoning_effort': 'none',
                'messages': [{'role': 'user', 'content': 'hi'}]}
        with mock.patch.object(client, 'chat', new=fake_chat):
            asyncio.run(self.adapter.chat('m', body))
        self.assertEqual(captured['messages'][0]['content'], '/no_think hi')
        # 调用方（网关日志 / 重试）拿到的还是原始请求体
        self.assertEqual(body['messages'][0]['content'], 'hi')

    def test_chat_retries_after_session_invalid(self) -> None:
        self._seed(session='dead')
        calls = {'n': 0}

        async def fake_chat(session, body, **kwargs):
            calls['n'] += 1
            if calls['n'] == 1:
                raise PlatformError('401', status=401, code='session_invalid')
            return {'choices': [], 'usage': {}}

        relogin = mock.AsyncMock(return_value={
            'session': 'alive', 'userid': 'u-1', 'phone': '13800000000'})
        with mock.patch.object(client, 'chat', new=fake_chat), \
                mock.patch.object(client, 'login_by_password', new=relogin):
            asyncio.run(self.adapter.chat('m', {'messages': []}))
        relogin.assert_awaited_once()
        self.assertEqual(calls['n'], 2)
        self.assertEqual(store.read_account('u-1')['session'], 'alive')

    def test_chat_skips_406_without_cooling_the_account(self) -> None:
        """406（账号暂不支持该能力）只换号，不把账号打出聊天池。"""
        self._seed(uid='u-1', session='session-1')
        self._seed(uid='u-2', session='session-2')

        async def fake_chat(session, body, **kwargs):
            if session == 'session-1':
                raise PlatformError('当前账号暂不支持该能力', status=406,
                                    code='upstream_error')
            return {'choices': [], 'usage': {}}

        with mock.patch.object(client, 'chat', new=fake_chat):
            chat = asyncio.run(self.adapter.chat('m', {'messages': []}))
        self.assertEqual(chat.account_hint, 'u-2')
        self.assertFalse(store.is_cooling(store.read_account('u-1')))

    def test_chat_stream_relays_bytes_and_fills_usage(self) -> None:
        self._seed()
        chunks = [
            b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n',
            b'data: {"choices":[{"delta":{"content":"hi"}}]}\n',
            b'data: {"usage":{"prompt_tokens":5,"completion_tokens":6,',
            b'"points_consumed":4}}\n',
            b'data: [DONE]\n',
        ]
        response = _FakeStreamResponse(chunks)

        async def fake_open(*args, **kwargs):
            return response

        with mock.patch.object(client, 'open_chat', new=fake_open):
            chat = asyncio.run(self.adapter.chat(
                'm', {'stream': True, 'messages': []}))

            async def collect():
                out = b''
                async for chunk in chat.raw_stream:
                    out += chunk
                return out

            out = asyncio.run(collect())
        self.assertEqual(out, b''.join(chunks))
        self.assertEqual(chat.usage['prompt_tokens'], 5)
        self.assertEqual(chat.usage['credit'], 4.0)
        self.assertIsNotNone(chat.first_token_ms)
        self.assertTrue(response.closed)

    # ── 任务 ──────────────────────────────────────────────
    def test_credits_parses_available_balance(self) -> None:
        self._seed()
        payload = {'data': {'availableBalance': 321, 'totalBalance': 400,
                            'dailyQuota': 1000}}
        with mock.patch.object(client, 'fetch_points',
                               new=mock.AsyncMock(return_value=payload)):
            out = asyncio.run(self.adapter.credits('u-1'))
        self.assertEqual(out['credits'], 321)
        self.assertEqual(out['remain'], 321)
        self.assertEqual(out['unit'], 'credits')
        self.assertEqual(out['daily_quota'], 1000)

    def test_credits_sums_permanent_and_daily_on_v1(self) -> None:
        """v1 `points/records` 只给 `balance` + `dailyBalance`（无 availableBalance）：
        客户端的「可用」是两者之和，不能只取 balance 漏掉当日额度。"""
        self._seed()
        payload = {'data': {'balance': 100, 'dailyBalance': 50}}
        with mock.patch.object(client, 'fetch_points',
                               new=mock.AsyncMock(return_value=payload)):
            out = asyncio.run(self.adapter.credits('u-1'))
        self.assertEqual(out['credits'], 150)
        self.assertEqual(out['remain'], 150)
        self.assertEqual(out['permanent'], 100)
        self.assertEqual(out['daily'], 50)

    def test_usage_includes_seven_day_stats(self) -> None:
        self._seed()
        breakdown = {'available': 100, 'daily_quota': 1000,
                     'daily_consumed': 20, 'cycle': '2026-12-08'}
        days = [{'date': f'2026-12-0{i}', 'points': i} for i in range(1, 8)]
        usage_payload = {'code': '000000', 'data': {
            'days': days, 'today': '2026-12-07', 'timezone': 'Asia/Shanghai',
            'total': sum(range(1, 8)), 'current': 7, 'yesterday': 6}}
        with mock.patch.object(
                client, 'fetch_points_breakdown',
                new=mock.AsyncMock(return_value=breakdown)), \
                mock.patch.object(
                    client, 'fetch_points_usage',
                    new=mock.AsyncMock(return_value=usage_payload)):
            out = asyncio.run(self.adapter.usage('u-1'))
        self.assertEqual(out['session_usage'], breakdown)
        self.assertIsNotNone(out['daily_usage'])
        self.assertEqual(out['daily_usage']['total'], 28)
        self.assertEqual(out['daily_usage']['current'], 7)
        self.assertEqual(len(out['daily_usage']['days']), 7)

    def test_usage_rejects_inconsistent_days(self) -> None:
        """7 日统计不自洽（桶数与 total 对不上）→ 返回 None，展示「暂无统计」。"""
        self._seed()
        usage_payload = {'code': '000000', 'data': {
            'days': [{'date': '2026-12-07', 'points': 5}],
            'total': 5, 'current': 5, 'yesterday': 0}}
        with mock.patch.object(
                client, 'fetch_points_breakdown',
                new=mock.AsyncMock(return_value={})), \
                mock.patch.object(
                    client, 'fetch_points_usage',
                    new=mock.AsyncMock(return_value=usage_payload)):
            out = asyncio.run(self.adapter.usage('u-1'))
        self.assertIsNone(out['daily_usage'])

    def test_usage_rejects_non_contiguous_dates(self) -> None:
        """日期不连续（缺一天 / 错位）也是坏数据，不能画成完整图。"""
        self._seed()
        days = [{'date': '2026-12-01', 'points': 0},
                {'date': '2026-12-02', 'points': 0},
                {'date': '2026-12-03', 'points': 0},
                {'date': '2026-12-04', 'points': 0},
                {'date': '2026-12-05', 'points': 0},
                {'date': '2026-12-06', 'points': 0},
                {'date': '2026-12-08', 'points': 0}]  # 跳过 12-07
        with mock.patch.object(
                client, 'fetch_points_breakdown',
                new=mock.AsyncMock(return_value={})), \
                mock.patch.object(
                    client, 'fetch_points_usage',
                    new=mock.AsyncMock(return_value={'data': {
                        'days': days, 'today': '2026-12-08',
                        'total': 0, 'current': 0, 'yesterday': 0}})):
            out = asyncio.run(self.adapter.usage('u-1'))
        self.assertIsNone(out['daily_usage'])

    def test_usage_rejects_summary_mismatch(self) -> None:
        """上游 `total` 与桶求和矛盾时同样丢弃，不采用任何一个数字。"""
        self._seed()
        days = [{'date': f'2026-12-0{i}', 'points': 1} for i in range(1, 8)]
        with mock.patch.object(
                client, 'fetch_points_breakdown',
                new=mock.AsyncMock(return_value={})), \
                mock.patch.object(
                    client, 'fetch_points_usage',
                    new=mock.AsyncMock(return_value={'data': {
                        'days': days, 'today': '2026-12-07',
                        'total': 99, 'current': 1, 'yesterday': 1}})):
            out = asyncio.run(self.adapter.usage('u-1'))
        self.assertIsNone(out['daily_usage'])

    def test_usage_requires_today_and_summary_fields(self) -> None:
        """`today` 缺失或汇总字段不全 → 同样当成坏数据（客户端要求全都在）。"""
        from server.platforms.loomy.adapter import _usage_view

        days = [{'date': f'2026-12-0{i}', 'points': 1} for i in range(1, 8)]
        self.assertIsNone(_usage_view({'data': {
            'days': days, 'total': 7, 'current': 1, 'yesterday': 1}}))
        self.assertIsNone(_usage_view({'data': {
            'days': days, 'today': '2026-12-07', 'current': 1,
            'yesterday': 1}}))
        self.assertIsNotNone(_usage_view({'data': {
            'days': days, 'today': '2026-12-07',
            'total': 7, 'current': 1, 'yesterday': 1}}))

    def test_usage_bare_data_is_accepted(self) -> None:
        """协议层拆过信封时，直接传内层 `data` 也要能用。"""
        from server.platforms.loomy.adapter import _usage_view

        days = [{'date': f'2026-12-0{i}', 'points': 0} for i in range(1, 8)]
        view = _usage_view({'days': days, 'today': '2026-12-07',
                            'total': 0, 'current': 0, 'yesterday': 0})
        self.assertIsNotNone(view)
        self.assertEqual(view['total'], 0)
        self.assertIsNone(view['change_percent'])

    def test_usage_isolates_endpoint_errors(self) -> None:
        self._seed()
        with mock.patch.object(
                client, 'fetch_points_breakdown',
                new=mock.AsyncMock(side_effect=PlatformError(
                    '炸了', status=500, code='bad_upstream'))), \
                mock.patch.object(
                    client, 'fetch_points_usage',
                    new=mock.AsyncMock(return_value={'data': {
                        'days': [{'date': f'2026-12-0{i}', 'points': 0}
                                 for i in range(1, 8)],
                        'today': '2026-12-07',
                        'total': 0, 'current': 0, 'yesterday': 0}})):
            out = asyncio.run(self.adapter.usage('u-1'))
        self.assertIsNone(out['session_usage'])
        self.assertIsNotNone(out['daily_usage'])
        self.assertEqual(out['errors'][0]['endpoint'], 'points')

    def test_credits_reports_expired_session(self) -> None:
        self._seed()
        payload = {'code': '100002', 'desc': '登录已失效', 'data': {}}
        with mock.patch.object(client, 'fetch_points',
                               new=mock.AsyncMock(return_value=payload)):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter.credits('u-1'))
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(ctx.exception.code, 'login_expired')

    def test_checkin_computes_earned_delta(self) -> None:
        self._seed()
        balances = iter([100, 150])
        payload = {'code': '000000', 'data': {
            'alreadyProcessed': False, 'currentBalance': 150,
            'permanentBalance': 150, 'dailyBalance': 0, 'dailyQuota': 1000}}

        async def fake_fetch(*args, **kwargs):
            return {'data': {'availableBalance': next(balances)}}

        with mock.patch.object(client, 'fetch_points', new=fake_fetch), \
                mock.patch.object(client, 'first_login',
                                  new=mock.AsyncMock(return_value=payload)):
            result = asyncio.run(self.adapter.checkin('u-1'))
        self.assertTrue(result['ok'])
        self.assertFalse(result['already'])
        self.assertEqual(result['earned_credit'], 50)
        self.assertEqual(result['credits'], 150)
        # 签到会顺手登记余额，保底积分不必等用户再打开账号页刷新
        self.assertEqual(
            creditsvc.platform_snapshot_entry('loomy', 'u-1')['credits'], 150)

    def test_checkin_already_processed_earns_zero(self) -> None:
        self._seed()
        payload = {'code': '000000', 'data': {'alreadyProcessed': True,
                                              'currentBalance': 150}}
        with mock.patch.object(client, 'fetch_points',
                               new=mock.AsyncMock(return_value={
                                   'data': {'availableBalance': 150}})), \
                mock.patch.object(client, 'first_login',
                                  new=mock.AsyncMock(return_value=payload)):
            result = asyncio.run(self.adapter.checkin('u-1'))
        self.assertTrue(result['already'])
        self.assertEqual(result['earned_credit'], 0)

    # ── 模型 ──────────────────────────────────────────────
    def test_list_models_exposes_prefix_and_filters_images(self) -> None:
        models = asyncio.run(self.adapter.list_models())
        ids = {m['id'] for m in models}
        self.assertIn('loomy/deepseek-v4.1-flash-1214', ids)
        self.assertNotIn('loomy/deepseek-v4.1-flash-1017', ids)
        self.assertNotIn('loomy/deepseek-v4.1-flash', ids)
        self.assertNotIn('loomy/Hy-Image-3.5-preview', ids)
        for item in models:
            self.assertEqual(item['realm'], 'cn')
            self.assertEqual(item['platform'], 'loomy')

    def test_cached_model_ids_include_fallback(self) -> None:
        ids = self.adapter.cached_model_ids()
        self.assertIn('loomy/spark-x2.6', ids)


class LoomyTaskTest(unittest.TestCase):
    """平台任务：激活状态 / 绑定邀请码 / 兑换码 / 签到缓存。

    全部把 `client` 的联网函数换成假实现——这里测的是**状态编排**：
    已绑定要不要拦、失败怎么归、缓存落到哪个字段、返回值是不是前端要的形状。
    """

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
        self.adapter = LoomyAdapter()

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db

    def _seed(self, **overrides) -> dict:
        data = {
            'uid': 'u-1', 'session': 'session-1', 'password': 'pw',
            'phone': '13800000000', 'nickname': 'n',
            'obtainedAt': int(time.time()),
        }
        data.update(overrides)
        store.save_account(data)
        return data

    # ── 只读状态 ──────────────────────────────────────────
    def test_task_status_reads_activation_and_cache(self) -> None:
        self._seed(taskCache={
            'syncedAt': 100,
            'checkin': {'ok': True, 'balance': 7},
            'inviteCodes': [{'inviteCode': 'MINE'}],
        })
        view = {'code': '000000',
                'data': {'activated': True, 'appliedInvitationCode': 'ABC'}}
        with mock.patch.object(client, 'query_activation',
                               new=mock.AsyncMock(return_value=view)), \
                mock.patch.object(
                    client, 'fetch_onboarding',
                    new=mock.AsyncMock(return_value={'data': {
                        'tasks': {'first_message': True}}})), \
                mock.patch.object(
                    client, 'fetch_invitations',
                    new=mock.AsyncMock(side_effect=PlatformError(
                        '炸了', status=500, code='bad_upstream'))):
            out = asyncio.run(self.adapter.task_status('u-1'))
        self.assertTrue(out['activation']['activated'])
        self.assertEqual(out['activation']['applied_invitation_code'], 'ABC')
        # 邀请码端点失败 → 回落到缓存里的那一份，不会把界面清空。
        self.assertEqual(out['invite_codes'], [{'inviteCode': 'MINE'}])
        self.assertEqual(out['checkin'], {'ok': True, 'balance': 7})
        self.assertEqual(out['synced_at'], 100)
        self.assertEqual(out['onboarding']['tasks'][0]['key'], 'first_message')
        self.assertTrue(out['onboarding']['tasks'][0]['done'])

    def test_task_status_does_not_checkin(self) -> None:
        """打开任务页绝不能顺手领奖——那是写操作。"""
        self._seed()
        with mock.patch.object(client, 'query_activation',
                               new=mock.AsyncMock(return_value={'data': {}})), \
                mock.patch.object(
                    client, 'fetch_onboarding',
                    new=mock.AsyncMock(return_value={'data': {}})), \
                mock.patch.object(
                    client, 'fetch_invitations',
                    new=mock.AsyncMock(return_value={'data': {}})), \
                mock.patch.object(client, 'first_login',
                                  new=mock.AsyncMock()) as first_login:
            asyncio.run(self.adapter.task_status('u-1'))
        first_login.assert_not_called()

    def test_task_status_survives_activation_error(self) -> None:
        self._seed()
        with mock.patch.object(
                client, 'query_activation',
                new=mock.AsyncMock(side_effect=PlatformError(
                    '上游炸了', status=500, code='bad_upstream'))), \
                mock.patch.object(
                    client, 'fetch_onboarding',
                    new=mock.AsyncMock(return_value={'data': {}})), \
                mock.patch.object(
                    client, 'fetch_invitations',
                    new=mock.AsyncMock(return_value={'data': {}})):
            out = asyncio.run(self.adapter.task_status('u-1'))
        self.assertEqual(out['activation']['code'], 'bad_upstream')
        self.assertIn('上游炸了', out['activation']['error'])

    def test_task_status_onboarding_error_is_isolated(self) -> None:
        """新手任务端点失败只影响它自己那一块，激活 / 邀请码照常返回。"""
        self._seed()
        with mock.patch.object(
                client, 'query_activation',
                new=mock.AsyncMock(return_value={'data': {
                    'activated': True}})), \
                mock.patch.object(
                    client, 'fetch_onboarding',
                    new=mock.AsyncMock(side_effect=PlatformError(
                        '炸了', status=500, code='bad_upstream'))), \
                mock.patch.object(
                    client, 'fetch_invitations',
                    new=mock.AsyncMock(return_value={'data': {'list': [
                        {'inviteCode': 'C1', 'status': 1,
                         'usedCount': 2, 'maxUses': 5}]}})):
            out = asyncio.run(self.adapter.task_status('u-1'))
        self.assertEqual(out['onboarding']['code'], 'bad_upstream')
        self.assertEqual(out['onboarding']['tasks'], [])
        self.assertTrue(out['activation']['activated'])
        self.assertEqual(out['invite_codes'][0]['inviteCode'], 'C1')

    def test_task_status_invitations_error_falls_back_to_cache(self) -> None:
        self._seed(taskCache={'inviteCodes': [{'inviteCode': 'CACHED'}]})
        with mock.patch.object(client, 'query_activation',
                               new=mock.AsyncMock(return_value={'data': {}})), \
                mock.patch.object(client, 'fetch_onboarding',
                                  new=mock.AsyncMock(return_value={'data': {}})), \
                mock.patch.object(
                    client, 'fetch_invitations',
                    new=mock.AsyncMock(side_effect=PlatformError(
                        '炸了', status=500, code='bad_upstream'))):
            out = asyncio.run(self.adapter.task_status('u-1'))
        self.assertEqual(out['invite_codes'], [{'inviteCode': 'CACHED'}])
        self.assertEqual(out['invite_error']['code'], 'bad_upstream')

    def test_task_status_survives_relogin_failure(self) -> None:
        """没有会话、重登也失败时，整页不该 500：缓存照常展示，错误写进各块。"""
        self._seed(session='', taskCache={
            'syncedAt': 7, 'checkin': {'ok': True, 'balance': 3},
            'inviteCodes': [{'inviteCode': 'CACHED'}]})
        with mock.patch.object(
                self.adapter, '_ensure_session',
                new=mock.AsyncMock(side_effect=PlatformError(
                    '登录失败', status=401, code='login_failed'))):
            out = asyncio.run(self.adapter.task_status('u-1'))
        self.assertEqual(out['activation']['code'], 'login_failed')
        self.assertEqual(out['onboarding']['code'], 'login_failed')
        self.assertEqual(out['invite_error']['code'], 'login_failed')
        self.assertEqual(out['invite_codes'], [{'inviteCode': 'CACHED'}])
        self.assertEqual(out['checkin'], {'ok': True, 'balance': 3})
        self.assertEqual(out['synced_at'], 7)

    # ── 绑定邀请码 ────────────────────────────────────────
    def test_bind_invite_success_returns_activation(self) -> None:
        self._seed()
        views = iter([
            {'code': '000000', 'data': {'activated': False}},
            {'code': '000000',
             'data': {'activated': True, 'appliedInvitationCode': 'INV1'}},
        ])

        async def fake_query(*args, **kwargs):
            return next(views)

        bind = mock.AsyncMock(return_value={
            'code': '000000', 'desc': '绑定成功', 'data': {}})
        with mock.patch.object(client, 'query_activation', new=fake_query), \
                mock.patch.object(client, 'bind_invite_code', new=bind):
            out = asyncio.run(self.adapter.run_task(
                'u-1', 'bind_invite', invite_code=' INV1 '))
        self.assertTrue(out['ok'])
        self.assertEqual(out['invite_code'], 'INV1')
        self.assertTrue(out['activation']['activated'])
        self.assertEqual(out['activation']['applied_invitation_code'], 'INV1')
        # 邀请码前后的空白必须先去掉再上报，否则上游会判无效。
        self.assertEqual(bind.await_args.args[1], 'INV1')

    def test_bind_invite_rejects_already_activated(self) -> None:
        """已绑定是**一次性**的：必须在前端就拦在 409，而不是让上游报错。"""
        self._seed()
        bind = mock.AsyncMock()
        with mock.patch.object(
                client, 'query_activation',
                new=mock.AsyncMock(return_value={
                    'data': {'activated': True,
                             'appliedInvitationCode': 'OLD'}})), \
                mock.patch.object(client, 'bind_invite_code', new=bind):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter.run_task(
                    'u-1', 'bind_invite', invite_code='NEW'))
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.code, 'already_activated')
        self.assertIn('OLD', ctx.exception.message)
        bind.assert_not_called()

    def test_bind_invite_requires_code(self) -> None:
        self._seed()
        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(self.adapter.run_task('u-1', 'bind_invite',
                                              invite_code='  '))
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(ctx.exception.code, 'missing_invite_code')

    def test_bind_invite_upstream_failure_raises(self) -> None:
        self._seed()
        with mock.patch.object(
                client, 'query_activation',
                new=mock.AsyncMock(return_value={'data': {'activated': False}})), \
                mock.patch.object(
                    client, 'bind_invite_code',
                    new=mock.AsyncMock(return_value={
                        'code': '400001', 'desc': '邀请码不存在'})):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter.run_task('u-1', 'bind_invite',
                                                  invite_code='BAD'))
        self.assertEqual(ctx.exception.code, 'invite_failed')
        self.assertIn('邀请码不存在', ctx.exception.message)

    def test_bind_invite_session_expired_is_401(self) -> None:
        self._seed()
        with mock.patch.object(
                client, 'query_activation',
                new=mock.AsyncMock(return_value={'data': {'activated': False}})), \
                mock.patch.object(
                    client, 'bind_invite_code',
                    new=mock.AsyncMock(return_value={
                        'code': '100002', 'desc': '登录已失效'})):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter.run_task('u-1', 'bind_invite',
                                                  invite_code='X'))
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(ctx.exception.code, 'login_expired')

    # ── 兑换码 ────────────────────────────────────────────
    def test_redeem_success(self) -> None:
        self._seed()
        redeem = mock.AsyncMock(return_value={
            'code': '000000', 'desc': '兑换成功', 'data': {'points': 100}})
        with mock.patch.object(client, 'redeem_code', new=redeem):
            out = asyncio.run(self.adapter.run_task('u-1', 'redeem',
                                                    code=' CODE-1 '))
        self.assertTrue(out['ok'])
        self.assertEqual(out['desc'], '兑换成功')
        self.assertEqual(out['data'], {'points': 100})
        self.assertEqual(redeem.await_args.args[1], 'CODE-1')

    def test_redeem_requires_code(self) -> None:
        self._seed()
        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(self.adapter.run_task('u-1', 'redeem', code=''))
        self.assertEqual(ctx.exception.code, 'missing_redeem_code')

    def test_redeem_upstream_failure_raises(self) -> None:
        self._seed()
        with mock.patch.object(
                client, 'redeem_code',
                new=mock.AsyncMock(return_value={
                    'code': '400002', 'desc': '兑换码已使用'})):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter.run_task('u-1', 'redeem',
                                                  code='USED'))
        self.assertEqual(ctx.exception.code, 'redeem_failed')
        self.assertIn('兑换码已使用', ctx.exception.message)

    # ── 新手任务 ──────────────────────────────────────────
    def test_complete_task_success(self) -> None:
        self._seed()
        complete = mock.AsyncMock(return_value={
            'code': '000000', 'desc': '领取成功',
            'data': {'alreadyCompleted': False, 'balance': 200}})
        with mock.patch.object(client, 'complete_onboarding', new=complete):
            out = asyncio.run(self.adapter.run_task(
                'u-1', 'complete_task', task_id='pick_skill'))
        self.assertTrue(out['ok'])
        self.assertEqual(out['task_id'], 'pick_skill')
        self.assertFalse(out['already_completed'])
        self.assertEqual(out['balance'], 200)
        # key 必须原样上报给上游
        self.assertEqual(complete.await_args.args[1], 'pick_skill')

    def test_complete_task_accepts_key_alias(self) -> None:
        self._seed()
        complete = mock.AsyncMock(return_value={'code': '000000',
                                                'data': {}})
        with mock.patch.object(client, 'complete_onboarding', new=complete):
            out = asyncio.run(self.adapter.run_task(
                'u-1', 'complete_task', key='generate_ppt'))
        self.assertEqual(out['task_id'], 'generate_ppt')
        self.assertEqual(complete.await_args.args[1], 'generate_ppt')

    def test_complete_task_already_completed(self) -> None:
        self._seed()
        with mock.patch.object(
                client, 'complete_onboarding',
                new=mock.AsyncMock(return_value={
                    'code': '000000',
                    'data': {'alreadyCompleted': True}})):
            out = asyncio.run(self.adapter.run_task(
                'u-1', 'complete_task', task_id='first_message'))
        self.assertTrue(out['already_completed'])

    def test_complete_task_upstream_rejection_raises(self) -> None:
        """需验证 / 证据不足时如实上抛，绝不伪造成功。"""
        self._seed()
        with mock.patch.object(
                client, 'complete_onboarding',
                new=mock.AsyncMock(return_value={
                    'code': '200047', 'desc': '任务证据尚未就绪'})):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter.run_task(
                    'u-1', 'complete_task', task_id='generate_ppt'))
        self.assertEqual(ctx.exception.code, 'onboarding_failed')
        self.assertIn('任务证据尚未就绪', ctx.exception.message)

    def test_complete_task_session_expired_is_401(self) -> None:
        self._seed()
        with mock.patch.object(
                client, 'complete_onboarding',
                new=mock.AsyncMock(return_value={
                    'code': '100002', 'desc': '登录已失效'})):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter.run_task(
                    'u-1', 'complete_task', task_id='first_message'))
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(ctx.exception.code, 'login_expired')

    def test_complete_task_rejects_unknown_key(self) -> None:
        self._seed()
        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(self.adapter.run_task(
                'u-1', 'complete_task', task_id='not_a_task'))
        self.assertEqual(ctx.exception.code, 'task_unknown')

    def test_complete_task_requires_key(self) -> None:
        self._seed()
        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(self.adapter.run_task('u-1', 'complete_task'))
        self.assertEqual(ctx.exception.code, 'missing_task_key')

    def test_onboarding_view_lists_declared_tasks_only(self) -> None:
        """上游只回已声明的 key；未知 key 忽略，奖励 / 进度按官方奖励表算。"""
        from server.platforms.loomy.adapter import _onboarding_view

        payload = {'code': '000000', 'data': {
            'tasks': {'first_message': True, 'set_schedule': False,
                      'mystery_task': True},
        }}
        view = _onboarding_view(payload)
        keys = [item['key'] for item in view['tasks']]
        self.assertEqual(keys, ['first_message', 'set_schedule'])
        self.assertNotIn('mystery_task', keys)
        self.assertEqual(view['tasks'][0]['reward'], 500)
        self.assertTrue(view['tasks'][0]['server_verified'])
        # 其余任务由客户端本地动作触发，可以在这里直接点「领取」。
        self.assertFalse(view['tasks'][1]['server_verified'])
        self.assertEqual(view['tasks'][1]['reward'], 1000)
        self.assertEqual(view['earned'], 500)
        self.assertEqual(view['total'], 10000)

    def test_onboarding_view_handles_inner_data_and_empty(self) -> None:
        from server.platforms.loomy.adapter import _onboarding_view

        # 直接传内层 data 也可以（协议层已拆信封时）。
        view = _onboarding_view({'tasks': {'set_schedule': True}})
        self.assertEqual(view['tasks'][0]['key'], 'set_schedule')
        self.assertEqual(view['earned'], 1000)
        # 上游回了任务清单 → 空清单的 total 仍是官方总量（不是 0）。
        self.assertEqual(_onboarding_view({})['tasks'], [])
        self.assertEqual(_onboarding_view({})['earned'], 0)

    # ── 签到 + 缓存 ───────────────────────────────────────
    def test_task_checkin_caches_invite_codes(self) -> None:
        self._seed()
        balances = iter([100, 150])
        payload = {'code': '000000', 'data': {
            'alreadyProcessed': False, 'currentBalance': 150,
            'permanentBalance': 150, 'dailyBalance': 0, 'dailyQuota': 1000,
            'invitationCodes': [
                {'inviteCode': 'MINE', 'status': 'active',
                 'usedCount': 0, 'maxUses': 5},
            ]}}

        async def fake_fetch(*args, **kwargs):
            return {'data': {'availableBalance': next(balances)}}

        with mock.patch.object(client, 'fetch_points', new=fake_fetch), \
                mock.patch.object(client, 'first_login',
                                  new=mock.AsyncMock(return_value=payload)), \
                mock.patch.object(
                    client, 'query_activation',
                    new=mock.AsyncMock(return_value={'data': {
                        'activated': True,
                        'appliedInvitationCode': 'MINE'}})):
            out = asyncio.run(self.adapter.run_task('u-1', 'checkin'))

        self.assertTrue(out['checkin']['ok'])
        self.assertEqual(out['invite_codes'][0]['inviteCode'], 'MINE')
        self.assertTrue(out['activation']['activated'])
        self.assertGreater(out['synced_at'], 0)

        # 缓存必须真的落盘，否则重开页面又看不到自己的邀请码。
        raw = store.read_account('u-1')
        self.assertEqual(raw['taskCache']['inviteCodes'][0]['inviteCode'],
                         'MINE')
        self.assertTrue(raw['taskCache']['checkin']['ok'])
        self.assertEqual(raw['taskCache']['syncedAt'], out['synced_at'])

    def test_public_account_exposes_task_cache(self) -> None:
        account = self._seed(taskCache={
            'syncedAt': 9, 'checkin': {'ok': True},
            'inviteCodes': [{'inviteCode': 'MINE'}, 'junk'],
        })
        view = store.public_account(account)
        self.assertEqual(view['task_cache']['synced_at'], 9)
        self.assertEqual(view['task_cache']['checkin'], {'ok': True})
        # 脏条目直接丢弃，前端不用再防一遍。
        self.assertEqual(view['task_cache']['invite_codes'],
                         [{'inviteCode': 'MINE'}])

    def test_public_account_without_cache_is_empty(self) -> None:
        view = store.public_account(self._seed())
        self.assertEqual(view['task_cache'],
                         {'synced_at': 0, 'checkin': None,
                          'invite_codes': []})

    def test_unknown_task_action_is_rejected(self) -> None:
        self._seed()
        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(self.adapter.run_task('u-1', 'self-destruct'))
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(ctx.exception.code, 'task_unsupported')

    def test_adapter_declares_task_support(self) -> None:
        self.assertTrue(self.adapter.supports_tasks())


class LoomyConstantsTest(unittest.TestCase):
    def test_model_ids_pass_through_without_aliases(self) -> None:
        # 2026-12-19：旧 id 不再翻译（上游已下线 1017 / DeepSeek-V4.1-Flash），
        # 全部 id 原样透传，配置直接写 1214。
        self.assertEqual(C.wire_model('deepseek-v4.1-flash'),
                         'deepseek-v4.1-flash')
        self.assertEqual(C.wire_model('deepseek-v4.1-flash-1017'),
                         'deepseek-v4.1-flash-1017')
        self.assertEqual(C.wire_model('deepseek-v4-flash-1017'),
                         'deepseek-v4-flash-1017')
        self.assertEqual(C.wire_model('deepseek-v4.1-flash-1214'),
                         'deepseek-v4.1-flash-1214')
        self.assertEqual(C.outward_model('DeepSeek-V4.1-Flash'),
                         'DeepSeek-V4.1-Flash')
        self.assertEqual(C.outward_model('deepseek-v4.1-flash-1017'),
                         'deepseek-v4.1-flash-1017')
        self.assertEqual(C.outward_model('deepseek-v4.1-flash-1214'),
                         'deepseek-v4.1-flash-1214')
        self.assertEqual(C.wire_model('GLM-5.3-Flash'), 'GLM-5.3-Flash')
        self.assertEqual(C.DEFAULT_MODEL, 'deepseek-v4.1-flash-1214')
        self.assertFalse(hasattr(C, 'MODEL_ALIASES'))
        self.assertFalse(hasattr(C, 'OUTWARD_MODEL_ALIASES'))

    def test_fallback_catalogue_matches_20261219(self) -> None:
        ids = [m['id'] for m in C.FALLBACK_MODELS]
        self.assertEqual(len(ids), 12)
        for gone in ('qwen-image-3.0-pro', 'mimo-v2.5',
                     'DeepSeek-V4.1-Flash', 'deepseek-v4.1-flash-1017'):
            self.assertNotIn(gone, ids)
        for added in ('Hy4-Flash', 'doubao-seedream-5.5',
                      'seedance-2-0-fast', 'seedance-2-0', 'seedance-2-5',
                      'deepseek-v4.1-flash-1214'):
            self.assertIn(added, ids)
        deepseek = next(m for m in C.FALLBACK_MODELS
                        if m['id'] == 'deepseek-v4.1-flash-1214')
        self.assertEqual(deepseek['name'], 'DeepSeek V4.1 Flash 1214')
        self.assertIsNone(deepseek['multiplier'])
        self.assertEqual(deepseek['context_length'], 1000000)
        self.assertEqual(deepseek['max_tokens'], 393216)
        self.assertEqual(deepseek['modalities'], ['text', 'image'])
        auto = next(m for m in C.FALLBACK_MODELS if m['id'] == 'auto')
        self.assertEqual(auto['context_length'], 1048576)
        self.assertEqual(auto['max_tokens'], 384000)
        self.assertEqual(auto['modalities'], ['text', 'image'])


class LoomyClientTest(unittest.TestCase):
    """上游「HTTP 200 + code=100002」的失效形态必须归成 401。"""

    @staticmethod
    def _mock_http(handler):
        @asynccontextmanager
        async def factory(*args, **kwargs):
            async with httpx.AsyncClient(
                    transport=httpx.MockTransport(handler)) as http:
                yield http
        return factory

    @staticmethod
    def _expired(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={'content-type': 'application/json'},
            json={'code': '100002', 'desc': '登录已失效，请重新登录',
                  'data': {}})

    def test_chat_nonstream_business_expiry_is_401(self) -> None:
        with mock.patch.object(config, 'http_client',
                               self._mock_http(self._expired)):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(client.chat('s', {'messages': []}))
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(ctx.exception.code, 'login_expired')

    def test_open_chat_business_expiry_is_401(self) -> None:
        with mock.patch.object(config, 'http_client',
                               self._mock_http(self._expired)):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(client.open_chat('s', {'stream': True}))
        self.assertEqual(ctx.exception.status, 401)
        # 关键：不是把 JSON 当 SSE 透传，也不是 502。
        self.assertEqual(ctx.exception.code, 'login_expired')

    def test_open_chat_passes_sse_through(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, headers={'content-type': 'text/event-stream'},
                content=b'data: {"choices":[]}\n\ndata: [DONE]\n\n')

        with mock.patch.object(config, 'http_client',
                               self._mock_http(handler)):
            response = asyncio.run(client.open_chat('s', {'stream': True}))

            async def read() -> bytes:
                try:
                    return await response.aread()
                finally:
                    await response.aclose()

            body = asyncio.run(read())
        self.assertIn(b'[DONE]', body)
        self.assertTrue(response.is_closed)

    def test_points_breakdown_reports_expired_session(self) -> None:
        payload = {'code': '100002', 'desc': '登录已失效', 'data': {}}
        with mock.patch.object(client, 'fetch_points',
                               new=mock.AsyncMock(return_value=payload)):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(client.fetch_points_breakdown('s'))
        self.assertEqual(ctx.exception.code, 'login_expired')

    def test_login_expired_covers_020002(self) -> None:
        """官方客户端把 100002 / 020002 都归成 401；两者都要认。"""
        self.assertTrue(client.login_expired({'code': '100002'}))
        self.assertTrue(client.login_expired({'code': '020002'}))
        self.assertFalse(client.login_expired({'code': '000000'}))

    def test_fetch_onboarding_is_get_tasks(self) -> None:
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen['method'] = request.method
            seen['path'] = request.url.path
            return httpx.Response(
                200, headers={'content-type': 'application/json'},
                json={'code': '000000',
                      'data': {'tasks': {'first_message': True},
                               'earned': 500, 'total': 10000}})

        with mock.patch.object(config, 'http_client',
                               self._mock_http(handler)):
            out = asyncio.run(client.fetch_onboarding('s'))
        self.assertEqual(seen['method'], 'GET')
        self.assertTrue(seen['path'].endswith('/onboarding/tasks'))
        self.assertTrue(out['data']['tasks']['first_message'])

    def test_complete_onboarding_posts_key(self) -> None:
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen['method'] = request.method
            seen['path'] = request.url.path
            seen['body'] = json.loads(request.content.decode('utf-8'))
            return httpx.Response(
                200, headers={'content-type': 'application/json'},
                json={'code': '000000', 'data': {'alreadyCompleted': False}})

        with mock.patch.object(config, 'http_client',
                               self._mock_http(handler)):
            out = asyncio.run(client.complete_onboarding('s', 'pick_skill'))
        self.assertEqual(seen['method'], 'POST')
        self.assertTrue(seen['path'].endswith('/onboarding/tasks/complete'))
        self.assertEqual(seen['body'], {'key': 'pick_skill'})
        self.assertFalse(out['data']['alreadyCompleted'])

    def test_fetch_invitations_is_get(self) -> None:
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen['method'] = request.method
            seen['path'] = request.url.path
            return httpx.Response(
                200, headers={'content-type': 'application/json'},
                json={'code': '000000', 'data': {'list': []}})

        with mock.patch.object(config, 'http_client',
                               self._mock_http(handler)):
            asyncio.run(client.fetch_invitations('s'))
        self.assertEqual(seen['method'], 'GET')
        self.assertTrue(seen['path'].endswith('/invitation-codes'))

    def test_fetch_points_usage_passes_timezone(self) -> None:
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen['path'] = request.url.path
            seen['query'] = request.url.params.get('timezone')
            return httpx.Response(
                200, headers={'content-type': 'application/json'},
                json={'code': '000000', 'data': {'days': []}})

        with mock.patch.object(config, 'http_client',
                               self._mock_http(handler)):
            asyncio.run(client.fetch_points_usage('s', timezone='Asia/Shanghai'))
        self.assertTrue(seen['path'].endswith('/points/usage'))
        self.assertEqual(seen['query'], 'Asia/Shanghai')

    # ── 邀请码 / 兑换码（协议形状）─────────────────────────
    def test_query_activation_is_get(self) -> None:
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen['method'] = request.method
            seen['path'] = request.url.path
            return httpx.Response(
                200, headers={'content-type': 'application/json'},
                json={'code': '000000',
                      'data': {'activated': False}})

        with mock.patch.object(config, 'http_client',
                               self._mock_http(handler)):
            out = asyncio.run(client.query_activation('s'))
        self.assertEqual(seen['method'], 'GET')
        self.assertTrue(seen['path'].endswith('/points/activation'))
        self.assertFalse(out['data']['activated'])

    def test_bind_invite_code_posts_invite_and_device(self) -> None:
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen['method'] = request.method
            seen['path'] = request.url.path
            seen['body'] = json.loads(request.content.decode('utf-8'))
            return httpx.Response(
                200, headers={'content-type': 'application/json'},
                json={'code': '000000', 'desc': 'ok', 'data': {}})

        with mock.patch.object(config, 'http_client',
                               self._mock_http(handler)):
            out = asyncio.run(client.bind_invite_code(
                's', '  ABC123 ', device_id='dev-1'))
        self.assertEqual(seen['method'], 'POST')
        self.assertTrue(seen['path'].endswith('/points/activation'))
        self.assertEqual(seen['body'],
                         {'inviteCode': 'ABC123', 'deviceId': 'dev-1'})
        self.assertEqual(out['code'], '000000')

    def test_bind_invite_code_omits_blank_device(self) -> None:
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen['body'] = json.loads(request.content.decode('utf-8'))
            return httpx.Response(
                200, headers={'content-type': 'application/json'},
                json={'code': '000000', 'data': {}})

        with mock.patch.object(config, 'http_client',
                               self._mock_http(handler)):
            asyncio.run(client.bind_invite_code('s', 'ABC', device_id=' '))
        self.assertEqual(seen['body'], {'inviteCode': 'ABC'})

    def test_bind_invite_code_requires_value(self) -> None:
        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(client.bind_invite_code('s', '   '))
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(ctx.exception.code, 'missing_invite_code')

    def test_redeem_code_posts_code(self) -> None:
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen['method'] = request.method
            seen['path'] = request.url.path
            seen['body'] = json.loads(request.content.decode('utf-8'))
            return httpx.Response(
                200, headers={'content-type': 'application/json'},
                json={'code': '000000', 'data': {'points': 5}})

        with mock.patch.object(config, 'http_client',
                               self._mock_http(handler)):
            out = asyncio.run(client.redeem_code('s', ' GIFT '))
        self.assertEqual(seen['method'], 'POST')
        self.assertTrue(
            seen['path'].endswith('/points/redemption-codes/redeem'))
        self.assertEqual(seen['body'], {'code': 'GIFT'})
        self.assertEqual(out['data'], {'points': 5})

    def test_redeem_code_requires_value(self) -> None:
        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(client.redeem_code('s', ''))
        self.assertEqual(ctx.exception.code, 'missing_redeem_code')

    def test_points_json_maps_http_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, text='upstream down')

        with mock.patch.object(config, 'http_client',
                               self._mock_http(handler)):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(client.query_activation('s'))
        self.assertEqual(ctx.exception.status, 503)


class LoomyWechatTest(unittest.TestCase):
    """微信授权页 / 回调解析（全部离线，只测形状与错误分类）。"""

    def test_build_auth_url(self) -> None:
        state = 'a' * 32
        url = wechat.build_auth_url(state)
        self.assertTrue(url.startswith(
            'https://open.weixin.qq.com/connect/qrconnect?'))
        self.assertIn('appid=wx18d60be432287cf8', url)
        self.assertIn(
            'redirect_uri=https%3A%2F%2Floomy.xunfei.cn%2Foauth%2Fwechat%2Fcallback',
            url)
        self.assertIn('response_type=code', url)
        self.assertIn('scope=snsapi_login', url)
        self.assertIn(f'state={state}', url)
        self.assertTrue(url.endswith('#wechat_redirect'))

    def test_build_auth_url_requires_state(self) -> None:
        with self.assertRaises(PlatformError) as ctx:
            wechat.build_auth_url('')
        self.assertEqual(ctx.exception.code, 'login_state_required')

    def test_parse_callback_full_url(self) -> None:
        parsed = wechat.parse_callback(
            'https://loomy.xunfei.cn/oauth/wechat/callback'
            '?code=061abcDEF_-&state=deadbeef#wechat_redirect')
        self.assertEqual(parsed, {'code': '061abcDEF_-', 'state': 'deadbeef'})

    def test_parse_callback_query_and_bare_code(self) -> None:
        self.assertEqual(wechat.parse_callback('code=abcdefgh12&state=x'),
                         {'code': 'abcdefgh12', 'state': 'x'})
        self.assertEqual(wechat.parse_callback('abcdefgh12'),
                         {'code': 'abcdefgh12', 'state': ''})

    def test_parse_callback_denied(self) -> None:
        with self.assertRaises(PlatformError) as ctx:
            wechat.parse_callback(
                'https://loomy.xunfei.cn/oauth/wechat/callback'
                '?errmsg=access_denied&state=x')
        self.assertEqual(ctx.exception.code, 'login_denied')
        self.assertIn('access_denied', ctx.exception.message)

    def test_parse_callback_short_code_rejected(self) -> None:
        with self.assertRaises(PlatformError) as ctx:
            wechat.parse_callback('abcd')
        self.assertEqual(ctx.exception.code, 'callback_invalid')

    def test_fetch_login_qr_uses_fordevtool_uuid(self) -> None:
        html = ('<script>var fordevtool = "https://long.open.weixin.qq.com'
                '/connect/l/qrconnect?uuid=0712abcdEFG-x_y";</script>')
        with mock.patch.object(wechat, '_get', return_value=html):
            out = wechat.fetch_login_qr('s' * 32)
        self.assertEqual(out['uuid'], '0712abcdEFG-x_y')
        self.assertEqual(out['qr_url'],
                         'https://open.weixin.qq.com/connect/qrcode/0712abcdEFG-x_y')
        self.assertIn('qrconnect', out['auth_url'])

    def test_fetch_login_qr_loose_match(self) -> None:
        with mock.patch.object(wechat, '_get',
                               return_value='<img src="x?uuid=0123456789abcdef">'):
            out = wechat.fetch_login_qr('s' * 32)
        self.assertEqual(out['uuid'], '0123456789abcdef')

    def test_fetch_login_qr_without_uuid(self) -> None:
        with mock.patch.object(wechat, '_get', return_value='<html>403</html>'):
            with self.assertRaises(PlatformError) as ctx:
                wechat.fetch_login_qr('s' * 32)
        self.assertEqual(ctx.exception.code, 'wechat_no_qr')

    def test_poll_login_confirmed(self) -> None:
        body = "window.wx_errcode=405;window.wx_code='CODE-1';"
        with mock.patch.object(wechat, '_get', return_value=body) as get:
            out = wechat.poll_login('uuid-1', timeout=5)
        self.assertEqual(out['errcode'], wechat.ERR_CONFIRMED)
        self.assertEqual(out['code'], 'CODE-1')
        self.assertIn('uuid=uuid-1', get.call_args[0][0])

    def test_poll_login_timeout_is_waiting(self) -> None:
        timeout = PlatformError('微信服务响应超时', status=504,
                                code='wechat_timeout')
        with mock.patch.object(wechat, '_get', side_effect=timeout):
            out = wechat.poll_login('uuid-1', timeout=1)
        self.assertEqual(out['errcode'], wechat.ERR_WAITING)
        self.assertEqual(out['code'], '')


class LoomyWechatClientTest(unittest.TestCase):
    """`bind/auth` → `bind/skip` 的字段与错误分类。"""

    def _calls(self, auth_data: dict, skip_data: dict | None = None,
               extra: list | None = None):
        calls: list = []

        def fake(path, body, **kwargs):
            calls.append((path, body))
            if path.endswith('/bind/auth'):
                if extra is not None:
                    extra.append(path)
                return {'code': '000000', 'data': auth_data}
            return {'code': '000000', 'data': skip_data or {}}

        return calls, mock.patch.object(client, '_account_call_sync',
                                        side_effect=fake)

    def test_bind_one_exchanges_session(self) -> None:
        calls, patch = self._calls(
            {'bind': 1, 'rcode': 'rc-1'},
            {'session': 'wx-session', 'userid': 'u-3', 'phone': '13800000001'})
        with patch:
            out = client.login_by_wechat_sync('wx-code')
        self.assertEqual([c[0] for c in calls],
                         ['/login/thirdAccount/bind/auth',
                          '/login/thirdAccount/bind/skip'])
        self.assertEqual(calls[0][1]['param'],
                         {'tcode': {'code': 'wx-code'}, 'type': 'wx'})
        self.assertEqual(calls[1][1]['param']['rcode'], 'rc-1')
        self.assertEqual(out['session'], 'wx-session')
        self.assertEqual(out['userid'], 'u-3')

    def test_bind_zero_requires_phone_binding(self) -> None:
        calls, patch = self._calls({'bind': 0, 'rcode': 'rc-1'})
        with patch:
            with self.assertRaises(client.AccountError) as ctx:
                client.login_by_wechat_sync('wx-code')
        self.assertEqual(ctx.exception.code, 'wechat_needs_bind')
        self.assertEqual(ctx.exception.status, 409)
        # rcode 留在 payload 里交给登录状态机，不直接回客户端
        self.assertEqual(ctx.exception.payload['rcode'], 'rc-1')
        self.assertEqual(len(calls), 1)          # 不能再去 bind/skip

    def test_missing_rcode_is_upstream_error(self) -> None:
        _calls, patch = self._calls({'bind': 1})
        with patch:
            with self.assertRaises(client.AccountError) as ctx:
                client.login_by_wechat_sync('wx-code')
        self.assertEqual(ctx.exception.code, 'wechat_no_rcode')
        self.assertEqual(ctx.exception.status, 502)

    def test_missing_code_never_hits_upstream(self) -> None:
        calls, patch = self._calls({'bind': 1})
        with patch:
            with self.assertRaises(client.AccountError) as ctx:
                client.login_by_wechat_sync('  ')
        self.assertEqual(ctx.exception.code, 'missing_code')
        self.assertEqual(calls, [])


class LoomySmsClientTest(unittest.TestCase):
    """短信验证码：手机号直接登录 / 微信补绑两套四步协议。"""

    @staticmethod
    def _patch(returns: dict):
        calls: list = []

        def fake(path, body, **kwargs):
            calls.append((path, body))
            return returns.get(path, {'code': '000000', 'data': {}})

        return calls, mock.patch.object(client, '_account_call_sync',
                                        side_effect=fake)

    def test_send_sms_code_returns_msgid(self) -> None:
        calls, patch = self._patch({
            '/login/phone/sendMsgCode':
                {'code': '000000', 'data': {'msgid': 'm-1'}},
        })
        with patch:
            out = client.send_sms_code_sync(' 13800000000 ')
        self.assertEqual(calls[0][0], '/login/phone/sendMsgCode')
        self.assertEqual(calls[0][1]['param'],
                         {'ccode': '86', 'phone': '13800000000', 'expire': 300})
        self.assertEqual(out['msgid'], 'm-1')

    def test_send_sms_code_requires_phone(self) -> None:
        calls, patch = self._patch({})
        with patch:
            with self.assertRaises(client.AccountError) as ctx:
                client.send_sms_code_sync('   ')
        self.assertEqual(ctx.exception.code, 'missing_phone')
        self.assertEqual(calls, [])

    def test_login_by_sms_checks_code(self) -> None:
        calls, patch = self._patch({
            '/login/phone/checkCode': {
                'code': '000000',
                'data': {'session': 's-1', 'userid': 'u-1',
                         'phone': '13800000000'},
            },
        })
        with patch:
            out = client.login_by_sms_sync('13800000000', '123456', 'm-1')
        self.assertEqual(calls[0][0], '/login/phone/checkCode')
        self.assertEqual(calls[0][1]['param'], {
            'ccode': '86', 'phone': '13800000000', 'mcode': '123456',
            'msgid': 'm-1', 'expire': C.SESSION_EXPIRE_SECONDS,
        })
        self.assertEqual(out['session'], 's-1')
        self.assertEqual(out['userid'], 'u-1')
        self.assertEqual(out['phone'], '13800000000')

    def test_bind_send_msg_uses_rcode(self) -> None:
        calls, patch = self._patch({
            '/login/thirdAccount/bind/sendMsg':
                {'code': '000000', 'data': {'msgid': 'm-2'}},
        })
        with patch:
            out = client.bind_send_msg_sync('rc-1', '13800000000')
        self.assertEqual(calls[0][0], '/login/thirdAccount/bind/sendMsg')
        self.assertEqual(calls[0][1]['param'],
                         {'rcode': 'rc-1', 'phone': '13800000000',
                          'ccode': '86', 'expire': 300})
        self.assertEqual(out['msgid'], 'm-2')

    def test_bind_check_code_requires_all_fields(self) -> None:
        calls, patch = self._patch({})
        with patch:
            with self.assertRaises(client.AccountError) as ctx:
                client.bind_check_code_sync('rc-1', '  ', 'm-2')
        self.assertEqual(ctx.exception.code, 'missing_param')
        self.assertEqual(calls, [])

    def test_bind_check_code_exchanges_session(self) -> None:
        calls, patch = self._patch({
            '/login/thirdAccount/bind/checkCode': {
                'code': '000000',
                'data': {'session': 's-bind', 'userid': 'u-bind',
                         'phone': '13800000000'},
            },
        })
        with patch:
            out = client.bind_check_code_sync('rc-1', '654321', 'm-2')
        self.assertEqual(calls[0][0], '/login/thirdAccount/bind/checkCode')
        self.assertEqual(calls[0][1]['param'], {
            'rcode': 'rc-1', 'mcode': '654321', 'msgid': 'm-2',
            'expire': C.SESSION_EXPIRE_SECONDS,
        })
        self.assertEqual(out['session'], 's-bind')
        self.assertEqual(out['userid'], 'u-bind')


class LoomyWechatLoginTest(unittest.TestCase):
    """登录会话状态机：扫码完成、粘回调、取消、过期与退化路径。"""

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
        with login._lock:
            login._sessions.clear()
        self.addCleanup(self._clear_sessions)

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db

    @staticmethod
    def _clear_sessions() -> None:
        with login._lock:
            for session in login._sessions.values():
                stop = session.get('stop')
                if stop is not None:
                    stop.set()
            login._sessions.clear()

    def _session(self, login_id: str = 'a' * 32, qr_uuid: str = '',
                 mode: str = 'qr', phone: str = '') -> str:
        now = time.time()
        with login._lock:
            login._sessions[login_id] = {
                'id': login_id, 'mode': mode, 'status': 'pending', 'message': '',
                'uuid': qr_uuid, 'qr': '', 'url': wechat.build_auth_url(login_id),
                'phone': phone, 'msgid': '', 'bind_rcode': '',
                'code_sent_at': 0.0, 'sms_sends': 0, 'code_failures': 0,
                'sending': False,
                'account': None, 'created': now, 'updated': now,
                'stop': threading.Event(),
            }
        return login_id

    def test_start_returns_pending_flow(self) -> None:
        class _NoThread:
            def __init__(self, *args, **kwargs) -> None:
                pass

            def start(self) -> None:
                pass

        with mock.patch.object(login.threading, 'Thread', _NoThread):
            out = login.start()
        self.assertEqual(out['status'], 'pending')
        self.assertEqual(len(out['login_id']), 32)
        self.assertIn('qrconnect', out['url'])
        self.assertIn(out['login_id'], out['url'])
        self.assertEqual(out['expires_in'], login.LOGIN_TTL)
        self.assertEqual(login.poll(out['login_id'])['login_id'], out['login_id'])

    def test_start_rejects_too_many_pending(self) -> None:
        for index in range(login._MAX_PENDING):
            self._session(login_id=f'{index:032x}')
        with self.assertRaises(PlatformError) as ctx:
            login.start()
        self.assertEqual(ctx.exception.status, 429)

    def test_run_falls_back_to_paste_when_qr_fails(self) -> None:
        sid = self._session()
        failure = PlatformError('微信服务不可达', status=502,
                                code='wechat_unreachable')
        with mock.patch.object(wechat, 'fetch_login_qr', side_effect=failure):
            login._run(sid)
        view = login.poll(sid)
        self.assertEqual(view['status'], 'pending')
        self.assertIn('二维码获取失败', view['message'])
        self.assertEqual(view['qr'], '')

    def test_wait_confirmed_logs_in_and_saves(self) -> None:
        sid = self._session(qr_uuid='uuid-1')
        polls = [
            {'errcode': wechat.ERR_WAITING, 'code': '', 'text': ''},
            {'errcode': wechat.ERR_CONFIRMED, 'code': 'CODE-1', 'text': ''},
        ]
        account = {'session': 'sess-wx', 'userid': 'u-9',
                   'phone': '13800000000', 'nickname': '微信用户'}
        with mock.patch.object(wechat, 'poll_login', side_effect=polls), \
                mock.patch.object(client, 'login_by_wechat_sync',
                                  return_value=account) as exchange:
            login._wait(sid)
        exchange.assert_called_once_with('CODE-1')
        view = login.poll(sid)
        self.assertEqual(view['status'], 'success')
        self.assertEqual(view['account']['uid'], 'u-9')
        raw = store.read_account('u-9')
        self.assertEqual(raw['session'], 'sess-wx')
        self.assertEqual(raw['source'], 'web')
        self.assertFalse(raw['password'])

    def test_wait_marks_scanned(self) -> None:
        sid = self._session(qr_uuid='uuid-1')

        def fake_poll(uuid: str, *, timeout: float = 0) -> dict:
            with login._lock:
                login._sessions[sid]['stop'].set()
            return {'errcode': wechat.ERR_SCANNED, 'code': '', 'text': ''}

        with mock.patch.object(wechat, 'poll_login', side_effect=fake_poll):
            login._wait(sid)
        self.assertEqual(login.poll(sid)['message'], '已扫码，请在手机上确认')

    def test_wait_handles_user_cancel(self) -> None:
        sid = self._session(qr_uuid='uuid-1')
        with mock.patch.object(wechat, 'poll_login',
                               return_value={'errcode': wechat.ERR_CANCELLED,
                                             'code': '', 'text': ''}):
            login._wait(sid)
        view = login.poll(sid)
        self.assertEqual(view['status'], 'expired')
        self.assertIn('取消', view['message'])

    def test_submit_callback_checks_state(self) -> None:
        sid = self._session()
        with self.assertRaises(PlatformError) as ctx:
            login.submit_callback(
                sid, 'https://loomy.xunfei.cn/oauth/wechat/callback'
                     '?code=abcdefgh12&state=' + 'b' * 32)
        self.assertEqual(ctx.exception.code, 'login_state_mismatch')

    def test_submit_callback_success(self) -> None:
        sid = self._session()
        account = {'session': 'sess-wx', 'userid': 'u-2', 'phone': '',
                   'nickname': '微信用户'}
        url = ('https://loomy.xunfei.cn/oauth/wechat/callback'
               f'?code=abcdefgh12&state={sid}')
        with mock.patch.object(client, 'login_by_wechat_sync',
                               return_value=account) as exchange:
            out = login.submit_callback(sid, url)
        exchange.assert_called_once_with('abcdefgh12')
        self.assertEqual(out['status'], 'success')
        self.assertEqual(store.read_account('u-2')['source'], 'web')
        # 成功后再提交同一链接：直接返回成功，不重复打上游。
        with mock.patch.object(client, 'login_by_wechat_sync') as again:
            self.assertEqual(login.submit_callback(sid, url)['status'], 'success')
        again.assert_not_called()

    def test_submit_callback_switches_to_needs_bind(self) -> None:
        sid = self._session()
        denied = client.AccountError('该微信还没绑定手机号', status=409,
                                     code='wechat_needs_bind',
                                     payload={'rcode': 'rc-9'})
        with mock.patch.object(client, 'login_by_wechat_sync', side_effect=denied):
            out = login.submit_callback(sid, 'code=abcdefgh12&state=' + sid)
        # 不是失败：微信已授权，只差手机号绑定，会话转入 needs_bind。
        self.assertEqual(out['status'], 'needs_bind')
        self.assertTrue(out['needs_bind'])
        self.assertIn('手机号', out['message'])

    def test_bind_flow_sends_code_and_logs_in(self) -> None:
        sid = self._session()
        denied = client.AccountError('需要绑定手机号', status=409,
                                     code='wechat_needs_bind',
                                     payload={'rcode': 'rc-9'})
        with mock.patch.object(client, 'login_by_wechat_sync', side_effect=denied):
            login.submit_callback(sid, 'code=abcdefgh12&state=' + sid)
        with mock.patch.object(client, 'bind_send_msg_sync',
                               return_value={'msgid': 'm-bind'}) as send:
            sent = login.send_code(sid, '13800000000')
        send.assert_called_once_with('rc-9', '13800000000')
        self.assertTrue(sent['code_sent'])
        info = {'session': 's-bind', 'userid': 'u-bind',
                'phone': '13800000000'}
        with mock.patch.object(client, 'bind_check_code_sync',
                               return_value=info) as bind:
            done = login.submit_code(sid, '654321')
        bind.assert_called_once_with('rc-9', '654321', 'm-bind')
        self.assertEqual(done['status'], 'success')
        raw = store.read_account('u-bind')
        self.assertEqual(raw['session'], 's-bind')
        self.assertFalse(raw['password'])

    def test_start_sms_mode_has_no_qr(self) -> None:
        class _NoThread:
            def __init__(self, *args, **kwargs) -> None:
                pass

            def start(self) -> None:
                pass

        with mock.patch.object(login.threading, 'Thread', _NoThread):
            out = login.start(mode='sms')
        self.assertEqual(out['mode'], 'sms')
        self.assertEqual(out['status'], 'pending')
        self.assertEqual(out['url'], '')
        self.assertEqual(out['qr'], '')
        self.assertEqual(out['expires_in'], login.CODE_TTL)

    def test_send_code_sms_mode_stores_msgid(self) -> None:
        sid = self._session(mode='sms')
        with mock.patch.object(client, 'send_sms_code_sync',
                               return_value={'msgid': 'm-1'}) as send:
            out = login.send_code(sid, '138 0000 0000')
        send.assert_called_once_with('13800000000')
        self.assertTrue(out['code_sent'])
        self.assertEqual(out['phone'], '138****0000')
        self.assertGreater(out['retry_after'], 0)
        view = login.poll(sid)
        self.assertEqual(view['status'], 'pending')
        self.assertIn('验证码已发送', view['message'])

    def test_send_code_enforces_cooldown(self) -> None:
        sid = self._session(mode='sms')
        with mock.patch.object(client, 'send_sms_code_sync',
                               return_value={'msgid': 'm-1'}):
            login.send_code(sid, '13800000000')
        with self.assertRaises(PlatformError) as ctx:
            login.send_code(sid, '13800000000')
        self.assertEqual(ctx.exception.code, 'sms_cooldown')
        self.assertEqual(ctx.exception.status, 429)
        self.assertGreater(ctx.exception.retry_after or 0, 0)

    def test_send_code_rejects_bad_phone(self) -> None:
        sid = self._session(mode='sms')
        for phone in ('12345', '23800000000', '1380000000', ''):
            with self.subTest(phone=phone):
                with self.assertRaises(PlatformError) as ctx:
                    login.send_code(sid, phone)
                self.assertIn(ctx.exception.code,
                              ('invalid_phone', 'missing_phone'))

    def test_send_code_not_allowed_on_qr_session(self) -> None:
        sid = self._session()
        with self.assertRaises(PlatformError) as ctx:
            login.send_code(sid, '13800000000')
        self.assertEqual(ctx.exception.code, 'code_not_supported')

    def test_submit_code_sms_logs_in(self) -> None:
        sid = self._session(mode='sms')
        with mock.patch.object(client, 'send_sms_code_sync',
                               return_value={'msgid': 'm-1'}):
            login.send_code(sid, '13800000000')
        info = {'session': 's-sms', 'userid': 'u-sms',
                'phone': '13800000000', 'nickname': ''}
        with mock.patch.object(client, 'login_by_sms_sync',
                               return_value=info) as submit:
            out = login.submit_code(sid, '123456')
        submit.assert_called_once_with('13800000000', '123456', 'm-1')
        self.assertEqual(out['status'], 'success')
        raw = store.read_account('u-sms')
        self.assertEqual(raw['session'], 's-sms')
        self.assertEqual(raw['phone'], '13800000000')
        self.assertFalse(raw['password'])

    def test_submit_code_needs_a_sent_code(self) -> None:
        sid = self._session(mode='sms', phone='13800000000')
        with self.assertRaises(PlatformError) as ctx:
            login.submit_code(sid, '123456')
        self.assertEqual(ctx.exception.code, 'code_not_sent')

    def test_wrong_code_keeps_session_retryable(self) -> None:
        sid = self._session(mode='sms')
        with mock.patch.object(client, 'send_sms_code_sync',
                               return_value={'msgid': 'm-1'}):
            login.send_code(sid, '13800000000')
        failure = client.AccountError('验证码不正确', code='100001', status=400)
        with mock.patch.object(client, 'login_by_sms_sync', side_effect=failure):
            with self.assertRaises(client.AccountError):
                login.submit_code(sid, '000000')
        view = login.poll(sid)
        self.assertEqual(view['status'], 'pending')
        self.assertIn('验证码不正确', view['message'])
        with login._lock:
            self.assertEqual(login._sessions[sid]['code_failures'], 1)

    def test_cancel_removes_session(self) -> None:
        sid = self._session()
        self.assertTrue(login.cancel(sid))
        self.assertFalse(login.cancel(sid))
        with self.assertRaises(PlatformError) as ctx:
            login.poll(sid)
        self.assertEqual(ctx.exception.status, 404)

    def test_adapter_exposes_web_login(self) -> None:
        self.assertTrue(LoomyAdapter.supports_web_login)
        for name in ('login_start', 'login_poll', 'login_cancel',
                     'login_submit_callback', 'login_send_code',
                     'login_submit_code'):
            self.assertTrue(callable(getattr(LoomyAdapter, name, None)), name)


class LoomyRoutingTest(unittest.TestCase):
    def test_registry_routes_loomy_prefix(self) -> None:
        from server.platforms import registry

        self.assertEqual(registry.route_model('loomy/deepseek-v4.1-flash'),
                         ('loomy', 'deepseek-v4.1-flash', None))
        # 没有区域后缀这一说：`loomycn/...` 不是本平台的别名。
        self.assertIsNone(registry.route_model('loomycn/deepseek-v4.1-flash'))

    def test_settings_capabilities_exclude_trae_only_fields(self) -> None:
        from server.platforms import settings as runtime_settings

        caps = runtime_settings.capabilities('loomy')
        self.assertTrue(caps['session_affinity'])
        self.assertTrue(caps['catalog_ttl'])
        self.assertTrue(caps['credits_ttl'])
        self.assertFalse(caps['desktop_sync'])
        self.assertFalse(caps['solo_max_tokens'])


class LoomyTaskRoutingTest(unittest.TestCase):
    """任务接口的两个守卫：能力位要出现在 /api/platforms，路由要真的注册了。"""

    def test_capabilities_advertise_tasks(self) -> None:
        from server.routers import platforms as platforms_router

        items = {item['name']: item
                 for item in platforms_router.list_platforms({})['platforms']}
        self.assertTrue(items['loomy']['supports_tasks'])
        self.assertTrue(items['dumate']['supports_tasks'])
        self.assertTrue(items['lingxi']['supports_tasks'])
        self.assertTrue(items['autoclaw']['supports_tasks'])
        self.assertTrue(items['mobook']['supports_tasks'])
        # 其余平台没有这套概念：前端不该在它们身上渲染平台专属任务面板。
        for name, item in items.items():
            if name in ('loomy', 'dumate', 'lingxi', 'autoclaw', 'mobook'):
                continue
            self.assertFalse(item['supports_tasks'], name)

    def test_task_routes_are_registered(self) -> None:
        from server.routers import platforms as platforms_router

        routes = {(getattr(route, 'path', ''),
                   tuple(sorted(getattr(route, 'methods', ()) or ())))
                  for route in platforms_router.router.routes}
        self.assertIn(('/api/platforms/{name}/accounts/{account_id}/tasks',
                       ('GET',)), routes)
        self.assertIn(
            ('/api/platforms/{name}/accounts/{account_id}/tasks/{action}',
             ('POST',)), routes)

    def test_tasks_adapter_rejects_platforms_without_tasks(self) -> None:
        from fastapi import HTTPException

        from server.routers import platforms as platforms_router

        with self.assertRaises(HTTPException) as ctx:
            platforms_router._tasks_adapter('trae')
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(platforms_router._tasks_adapter('loomy').name, 'loomy')


if __name__ == '__main__':
    unittest.main()
