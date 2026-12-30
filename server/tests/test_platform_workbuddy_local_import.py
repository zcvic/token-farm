"""WorkBuddy「从本机导入」：桌面端 `$wbEncrypted` 信封的解析与落盘。

合成夹具（固定密钥 + 固定 nonce），不碰真实凭据；覆盖：

  · AAD 版 AES-256-GCM 与 Node/OpenSSL 的已知向量逐字节一致；
  · 桌面端登录文件字段解密（accessToken / refreshToken / nickname）；
  · 密钥不匹配时明确失败，不把乱码当 token；
  · 同一 uid 多份文件按 `lastRefreshTime` 取最新；
  · 国内版 / 国际版同时登录 → 两个账号、realm 各自正确；
  · 旧版明文登录文件仍可导入；
  · 导入落到上游 auths（嵌套结构、毫秒 expiresAt 归一到秒）。
"""
from __future__ import annotations

import base64
import importlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server import config, upstreamsvc  # noqa: E402
from server.platforms._os_crypt import aes_gcm_decrypt, aes_gcm_encrypt  # noqa: E402

wb_adapter = importlib.import_module('server.platforms.workbuddy.adapter')
desktop = importlib.import_module('server.platforms.workbuddy.desktop')
ADAPTER = wb_adapter.adapter

# 合成的构建期密钥（canonical base64 of 32 bytes）。
_SECRET = base64.b64encode(bytes(range(32))).decode('ascii')
_KEY = desktop.derive_key(_SECRET)
_OTHER_SECRET = base64.b64encode(bytes(range(32, 64))).decode('ascii')
_OTHER_KEY = desktop.derive_key(_OTHER_SECRET)


def _seal(value: str, key=None) -> dict:
    """按客户端口径把字段封成 `$wbEncrypted` 信封（固定 nonce，便于复现）。"""
    key = key or _KEY
    nonce = bytes(range(12))
    sealed = aes_gcm_encrypt(
        key.key, nonce, value.encode('utf-8'), desktop.field_aad(key.key_id, 1))
    ciphertext, tag = sealed[:-16], sealed[-16:]
    record = {
        'suite': 1,
        'keyId': key.key_id,
        'nonce': base64.b64encode(nonce).decode('ascii'),
        'authTag': base64.b64encode(tag).decode('ascii'),
        'ciphertext': base64.b64encode(ciphertext).decode('ascii'),
    }
    return {
        '$wbEncrypted': 1,
        'envelope': base64.b64encode(json.dumps(record).encode('utf-8')).decode('ascii'),
    }


def _key_payload(secret: str = _SECRET) -> bytes:
    return json.dumps({
        'version': 1,
        'atRestSecretKey': secret,
        'atRestDeveloperPublicKey': 'ignored-by-import',
    }).encode('utf-8')


def _info_doc(uid: str = 'u-cn', domain: str = 'www.workbuddy.cn',
              access: str = 'AT-cn', refresh: str = 'RT-cn',
              nickname: str = '测试号', last_refresh: int = 1798000000000,
              expires_at: int = 1800515976735) -> bytes:
    doc = {
        'auth': {
            'accessToken': _seal(access),
            'refreshToken': _seal(refresh),
            'tokenType': 'Bearer',
            'domain': domain,
            'expiresAt': expires_at,
            'lastRefreshTime': last_refresh,
            'expiresIn': 2419200,
            'refreshExpiresIn': 2591999,
        },
        'account': {
            'uid': uid,
            'nickname': _seal(nickname),
        },
        'accounts': [{'uid': uid}],
        'allAccounts': [{'uid': uid}],
    }
    return json.dumps(doc, ensure_ascii=False).encode('utf-8')


def _upload(name: str, data: bytes) -> dict:
    return {'name': name, 'data': base64.b64encode(data).decode('ascii')}


class AesGcmAadTest(unittest.TestCase):
    def test_matches_node_crypto_vector(self) -> None:
        """AAD 参与的标签计算必须与 OpenSSL/Node 的 AES-256-GCM 逐字节一致。"""
        key = bytes.fromhex('00112233445566778899aabbccddeeff'
                            '00112233445566778899aabbccddeeff')
        nonce = bytes.fromhex('0102030405060708090a0b0c')
        aad = bytes.fromhex('57422d4141442d746573742d616164')
        plain = ('hello workbuddy encrypted field 你好').encode('utf-8')
        expected = bytes.fromhex(
            '121769cc8737d22e9893d9b4088b663216f0c0854e81922648b292c6295b4168'
            'a163e35964c2'
            '7066bef2193b2314629bcf5fcbbe732c')
        self.assertEqual(aes_gcm_encrypt(key, nonce, plain, aad), expected)
        self.assertEqual(aes_gcm_decrypt(key, nonce, expected, aad), plain)
        with self.assertRaises(ValueError):
            aes_gcm_decrypt(key, nonce, expected, b'wrong-aad')

    def test_without_aad_still_works(self) -> None:
        key = b'\x11' * 32
        nonce = b'\x22' * 12
        sealed = aes_gcm_encrypt(key, nonce, b'plain')
        self.assertEqual(aes_gcm_decrypt(key, nonce, sealed), b'plain')


class ReadBundleTest(unittest.TestCase):
    def test_decrypts_desktop_fields(self) -> None:
        files = [
            _upload(desktop.KEY_FILE, _key_payload()),
            _upload(desktop.INFO_FILE_CN, _info_doc()),
        ]
        accounts, failed = desktop.read_bundle(files)
        self.assertEqual(failed, [])
        self.assertEqual(len(accounts), 1)
        account = accounts[0]
        self.assertEqual(account['uid'], 'u-cn')
        self.assertEqual(account['accessToken'], 'AT-cn')
        self.assertEqual(account['refreshToken'], 'RT-cn')
        self.assertEqual(account['nickname'], '测试号')
        self.assertEqual(account['domain'], 'www.workbuddy.cn')
        self.assertEqual(account['realm'], 'cn')
        self.assertEqual(account['expiresAt'], 1800515976735)

    def test_key_mismatch_is_reported_not_used(self) -> None:
        files = [
            _upload(desktop.KEY_FILE, _key_payload(_OTHER_SECRET)),
            _upload(desktop.INFO_FILE_CN, _info_doc()),
        ]
        accounts, failed = desktop.read_bundle(files)
        self.assertEqual(accounts, [])
        self.assertEqual(len(failed), 1)
        self.assertIn('密钥', failed[0]['error'])

    def test_wrong_key_payload_is_not_fatal_for_other_candidates(self) -> None:
        """一台机器多个客户端版本：登录器把所有候选密钥都发上来，按 keyId 挑。"""
        files = [
            _upload(desktop.KEY_FILE, b'not-json'),
            _upload(desktop.KEY_FILE, _key_payload(_OTHER_SECRET)),
            _upload(desktop.KEY_FILE, _key_payload()),
            _upload(desktop.INFO_FILE_CN, _info_doc()),
        ]
        accounts, failed = desktop.read_bundle(files)
        self.assertEqual(failed, [])
        self.assertEqual(accounts[0]['accessToken'], 'AT-cn')

    def test_same_uid_keeps_newest_file(self) -> None:
        files = [
            _upload(desktop.KEY_FILE, _key_payload()),
            _upload(desktop.INFO_FILE_CN, _info_doc(
                access='AT-old', last_refresh=1798000000000,
                expires_at=1800515976735)),
            _upload(desktop.INFO_FILE_CN, _info_doc(
                access='AT-new', last_refresh=1798532757834,
                expires_at=1800951957696)),
        ]
        accounts, failed = desktop.read_bundle(files)
        self.assertEqual(failed, [])
        self.assertEqual(len(accounts), 1)
        self.assertEqual(accounts[0]['accessToken'], 'AT-new')
        self.assertEqual(accounts[0]['expiresAt'], 1800951957696)

    def test_cn_and_ai_import_as_two_realms(self) -> None:
        files = [
            _upload(desktop.KEY_FILE, _key_payload()),
            _upload(desktop.INFO_FILE_CN, _info_doc()),
            _upload(desktop.INFO_FILE_AI, _info_doc(
                uid='u-ai', domain='www.workbuddy.ai',
                access='AT-ai', refresh='RT-ai', nickname='Intl')),
        ]
        accounts, failed = desktop.read_bundle(files)
        self.assertEqual(failed, [])
        by_uid = {item['uid']: item for item in accounts}
        self.assertEqual(by_uid['u-cn']['realm'], 'cn')
        self.assertEqual(by_uid['u-ai']['realm'], 'global')
        self.assertEqual(by_uid['u-ai']['domain'], 'www.workbuddy.ai')
        self.assertEqual(by_uid['u-ai']['accessToken'], 'AT-ai')

    def test_legacy_plaintext_file_still_imports(self) -> None:
        doc = {
            'auth': {
                'accessToken': 'AT-plain',
                'refreshToken': 'RT-plain',
                'domain': 'www.workbuddy.cn',
                'expiresAt': 1800515976735,
            },
            'account': {'uid': 'u-plain', 'nickname': '旧版'},
        }
        accounts, failed = desktop.read_bundle([
            _upload(desktop.INFO_FILE_CN,
                    json.dumps(doc, ensure_ascii=False).encode('utf-8')),
        ])
        self.assertEqual(failed, [])
        self.assertEqual(accounts[0]['accessToken'], 'AT-plain')
        self.assertEqual(accounts[0]['nickname'], '旧版')

    def test_missing_login_file_is_explicit(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            desktop.read_bundle([_upload(desktop.KEY_FILE, _key_payload())])
        self.assertIn('缺少 WorkBuddy 登录文件', str(ctx.exception))

    def test_missing_key_file_reports_key_not_missing_account(self) -> None:
        accounts, failed = desktop.read_bundle([
            _upload(desktop.INFO_FILE_CN, _info_doc()),
        ])
        self.assertEqual(accounts, [])
        self.assertEqual(len(failed), 1)
        self.assertIn('密钥', failed[0]['error'])


class AdapterImportLocalTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._dir = Path(self._tmp.name)
        self._patch = mock.patch.object(config, 'AUTH_DIR', self._dir)
        self._patch.start()
        self.auth_dir = Path(upstreamsvc.default_upstream()['auth_dir'])
        self.assertEqual(self.auth_dir, self._dir)
        self._reload = mock.patch.object(
            wb_adapter.reload, 'request_reload_or_restart', return_value=True)
        self.reload = self._reload.start()
        self._record = mock.patch.object(wb_adapter.db, 'record_account_added')
        self.record = self._record.start()
        self._clear_dead = mock.patch.object(
            wb_adapter.creditsvc, 'clear_session_dead')
        self.clear_dead = self._clear_dead.start()

    def tearDown(self) -> None:
        self._clear_dead.stop()
        self._record.stop()
        self._reload.stop()
        self._patch.stop()
        self._tmp.cleanup()

    def test_import_local_bundle_writes_upstream_auth(self) -> None:
        result = ADAPTER.import_local_bundle([
            _upload(desktop.KEY_FILE, _key_payload()),
            _upload(desktop.INFO_FILE_CN, _info_doc()),
        ])
        self.assertEqual(len(result['imported']), 1)
        self.assertEqual(result['failed'], [])
        files = sorted(self.auth_dir.glob('workbuddy-*.json'))
        self.assertEqual(len(files), 1)
        payload = json.loads(files[0].read_text(encoding='utf-8'))
        self.assertEqual(payload['account']['uid'], 'u-cn')
        self.assertEqual(payload['account']['nickname'], '测试号')
        self.assertEqual(payload['auth']['accessToken'], 'AT-cn')
        self.assertEqual(payload['auth']['refreshToken'], 'RT-cn')
        # 桌面端是毫秒，落盘按秒（与导入 / 扫码同一口径）。
        self.assertEqual(payload['auth']['expiresAt'], 1800515976)
        self.assertEqual(payload['auth']['domain'], 'www.workbuddy.cn')
        self.assertEqual(payload['auth']['realm'], 'cn')
        self.reload.assert_called_once()
        self.record.assert_called_once()

    def test_import_local_bundle_reports_failure_without_writing(self) -> None:
        result = ADAPTER.import_local_bundle([
            _upload(desktop.KEY_FILE, _key_payload(_OTHER_SECRET)),
            _upload(desktop.INFO_FILE_CN, _info_doc()),
        ])
        self.assertEqual(result['imported'], [])
        self.assertEqual(len(result['failed']), 1)
        self.assertEqual(list(self.auth_dir.glob('workbuddy-*.json')), [])
        self.reload.assert_not_called()


if __name__ == '__main__':
    unittest.main()
