"""`server/platforms/chromium.py` 与 `_os_crypt.py`：各平台共用的 Cookie 解密层。

这些测试守的是**公共层**，不是某个平台：定位、共享读、DPAPI master key、
`v10` 解密、域哈希剥离、`v20` 跳过。各平台自己的过滤口径（认哪些域 / 哪些
Cookie 名、怎么合并）在各自的测试里。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from server.platforms import _os_crypt, chromium


class OsCryptTest(unittest.TestCase):
    """纯标准库 AES-256-GCM / DPAPI（验证无第三方依赖也能正确解密）。"""

    def test_aes256_block_vector(self) -> None:
        # FIPS-197 AES-256 known-answer test
        key = bytes(range(32))
        pt = bytes.fromhex('00112233445566778899aabbccddeeff')
        rks = _os_crypt._expand_key(key)
        self.assertEqual(_os_crypt._encrypt_block(pt, rks).hex(),
                         '8ea2b7ca516745bfeafc49904b496089')

    def test_gcm_empty_plaintext(self) -> None:
        # NIST GCM case 9: AES-256, K=0^32, IV=0^12, empty PT
        tag = bytes.fromhex('530f8afbc74536b9a963b4f1c4cb738b')
        self.assertEqual(
            _os_crypt.aes_gcm_decrypt(bytes(32), bytes(12), tag), b'')

    def test_gcm_rejects_tampering(self) -> None:
        blob = bytearray(bytes.fromhex('530f8afbc74536b9a963b4f1c4cb738b'))
        blob[-1] ^= 1
        with self.assertRaises(ValueError):
            _os_crypt.aes_gcm_decrypt(bytes(32), bytes(12), bytes(blob))

    def test_gcm_rejects_wrong_key(self) -> None:
        tag = bytes.fromhex('530f8afbc74536b9a963b4f1c4cb738b')
        with self.assertRaises(ValueError):
            _os_crypt.aes_gcm_decrypt(b'\x01' * 32, bytes(12), tag)

    def test_gcm_rejects_bad_shapes(self) -> None:
        with self.assertRaises(ValueError):
            _os_crypt.aes_gcm_decrypt(b'k' * 16, bytes(12), b'x' * 16)
        with self.assertRaises(ValueError):
            _os_crypt.aes_gcm_decrypt(b'k' * 32, bytes(8), b'x' * 16)
        with self.assertRaises(ValueError):
            _os_crypt.aes_gcm_decrypt(b'k' * 32, bytes(12), b'x' * 4)

    @unittest.skipUnless(os.name == 'nt', 'DPAPI 只在 Windows 可用')
    def test_dpapi_round_trip_via_known_key(self) -> None:
        """本机 `Local State` 的 master key 能解出 32 字节（真实环境校验）。"""
        key = chromium.master_key(chromium.user_data_dir(
            'DoubaoWork', 'User Data', override='DOUBAO_USER_DATA_DIR'))
        if key is None:
            self.skipTest('本机没有豆包客户端或解不出 master key')
        self.assertEqual(len(key), 32)


class ChromiumLocateTest(unittest.TestCase):
    def test_user_data_dir_prefers_override(self) -> None:
        with mock.patch.dict(os.environ, {'TF_TEST_DATA_DIR': '/tmp/x'}):
            path = chromium.user_data_dir('App', 'User Data',
                                          override='TF_TEST_DATA_DIR')
        self.assertEqual(str(path), str(Path('/tmp/x').expanduser()))

    def test_user_data_dir_joins_appdata(self) -> None:
        with mock.patch.dict(os.environ, {'TF_TEST_DATA_DIR': ''}), \
                mock.patch.object(chromium, 'appdata_dir',
                                  return_value=Path('C:/Local')):
            path = chromium.user_data_dir('App', 'User Data',
                                          override='TF_TEST_DATA_DIR')
        self.assertEqual(str(path), str(Path('C:/Local/App/User Data')))

    def test_cookie_db_prefers_network_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp)
            (profile / 'Network').mkdir()
            (profile / 'Network' / 'Cookies').write_bytes(b'')
            (profile / 'Cookies').write_bytes(b'legacy')
            self.assertEqual(chromium.cookie_db(profile),
                             profile / 'Network' / 'Cookies')

    def test_cookie_db_falls_back_to_legacy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp)
            (profile / 'Cookies').write_bytes(b'legacy')
            self.assertEqual(chromium.cookie_db(profile),
                             profile / 'Cookies')

    def test_cookie_db_missing_is_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(chromium.cookie_db(Path(tmp)))

    def test_profile_dirs_only_returns_profiles_with_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for name in ('Default', 'Profile 1', 'Profile 2'):
                (base / name / 'Network').mkdir(parents=True)
            (base / 'Default' / 'Network' / 'Cookies').write_bytes(b'')
            (base / 'Profile 1' / 'Network' / 'Cookies').write_bytes(b'')
            # Profile 2 有目录但没有库，不该出现。
            dirs = [p.name for p in chromium.profile_dirs(base)]
        self.assertEqual(dirs, ['Default', 'Profile 1'])


class ChromiumMasterKeyTest(unittest.TestCase):
    def setUp(self) -> None:
        chromium._MASTER_CACHE.clear()
        self.addCleanup(chromium._MASTER_CACHE.clear)

    def _state(self, base: Path, enc: bytes) -> None:
        payload = {'os_crypt': {'encrypted_key': base64.b64encode(enc).decode()}}
        (base / chromium.LOCAL_STATE_NAME).write_text(
            json.dumps(payload), encoding='utf-8')

    def test_strips_dpapi_prefix_and_caches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            self._state(base, b'DPAPI' + b'sealed')
            with mock.patch.object(_os_crypt, 'dpapi_unprotect',
                                   return_value=b'k' * 32) as unprotect:
                first = chromium.master_key(base)
                second = chromium.master_key(base)
        self.assertEqual(first, b'k' * 32)
        self.assertEqual(second, b'k' * 32)
        # 缓存生效：只调一次 DPAPI。
        unprotect.assert_called_once_with(b'sealed')

    def test_wrong_key_length_is_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            self._state(base, b'DPAPI' + b'sealed')
            with mock.patch.object(_os_crypt, 'dpapi_unprotect',
                                   return_value=b'short'):
                self.assertIsNone(chromium.master_key(base))

    def test_missing_state_is_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(chromium.master_key(Path(tmp)))

    def test_dpapi_failure_is_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            self._state(base, b'DPAPI' + b'sealed')
            with mock.patch.object(_os_crypt, 'dpapi_unprotect',
                                   side_effect=OSError('nope')):
                self.assertIsNone(chromium.master_key(base))


class ChromiumDecryptTest(unittest.TestCase):
    def test_strips_host_hash(self) -> None:
        host = '.doubao.com'
        plain = hashlib.sha256(host.encode()).digest() + b'sid-1'
        with mock.patch.object(_os_crypt, 'aes_gcm_decrypt',
                               return_value=plain):
            out = chromium.decrypt_value(b'v10' + b'\x00' * 12 + b'\x00' * 16,
                                         host, b'k' * 32)
        self.assertEqual(out, 'sid-1')

    def test_without_hash_prefix_is_verbatim(self) -> None:
        with mock.patch.object(_os_crypt, 'aes_gcm_decrypt',
                               return_value=b'sid-2'):
            out = chromium.decrypt_value(b'v10' + b'\x00' * 12 + b'\x00' * 16,
                                         '.doubao.com', b'k' * 32)
        self.assertEqual(out, 'sid-2')

    def test_v11_is_supported(self) -> None:
        with mock.patch.object(_os_crypt, 'aes_gcm_decrypt',
                               return_value=b'sid-3'):
            out = chromium.decrypt_value(b'v11' + b'\x00' * 12 + b'\x00' * 16,
                                         '.doubao.com', b'k' * 32)
        self.assertEqual(out, 'sid-3')

    def test_v20_and_empty_are_skipped(self) -> None:
        self.assertEqual(
            chromium.decrypt_value(b'v20' + b'\x00' * 20, '.doubao.com',
                                   b'k' * 32), '')
        self.assertEqual(chromium.decrypt_value(b'', '.doubao.com', b'k' * 32), '')
        self.assertEqual(
            chromium.decrypt_value(b'v10' + b'\x00' * 28, '.doubao.com', None), '')

    def test_broken_payload_is_skipped(self) -> None:
        """一条坏记录不该让整次导入失败。"""
        with mock.patch.object(_os_crypt, 'aes_gcm_decrypt',
                               side_effect=ValueError('bad tag')):
            self.assertEqual(
                chromium.decrypt_value(b'v10' + b'\x00' * 28, '.doubao.com',
                                       b'k' * 32), '')

    def test_non_utf8_payload_is_skipped(self) -> None:
        """解密成功但不是合法 UTF-8 的值（实测 locale 字段是二进制）返回空串。"""
        with mock.patch.object(_os_crypt, 'aes_gcm_decrypt',
                               return_value=b'bad\xff\xfe'):
            self.assertEqual(
                chromium.decrypt_value(b'v10' + b'\x00' * 28, '.doubao.com',
                                       b'k' * 32), '')

    def test_value_of_prefers_plain_column(self) -> None:
        self.assertEqual(
            chromium.value_of('.doubao.com', 'sid', b'v10' + b'\x00' * 28,
                              'plain-wins', b'k' * 32), 'plain-wins')
        with mock.patch.object(_os_crypt, 'aes_gcm_decrypt',
                               return_value=b'from-v10'):
            self.assertEqual(
                chromium.value_of('.doubao.com', 'sid',
                                  b'v10' + b'\x00' * 28, '', b'k' * 32),
                'from-v10')


class ChromiumCookieRowsTest(unittest.TestCase):
    def _db(self, base: Path, rows: list[tuple]) -> Path:
        path = base / 'Cookies'
        con = sqlite3.connect(str(path))
        con.execute('create table cookies (host_key text, name text, '
                    'encrypted_value blob, value text, creation_utc integer)')
        con.executemany('insert into cookies values (?,?,?,?,?)', rows)
        con.commit()
        con.close()
        return path

    def test_reads_and_normalizes_types(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = self._db(Path(tmp), [
                ('.doubao.com', 'sessionid', b'enc', None, 123),
                (None, None, None, None, None),
            ])
            rows = chromium.cookie_rows(
                db, 'host_key, name, encrypted_value, value, creation_utc')
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][:4],
                         ('.doubao.com', 'sessionid', b'enc', ''))
        self.assertEqual(rows[0][4], 123)
        # 空值归一成空串 / 空 bytes，不留给调用方 None。
        self.assertEqual(rows[1][:4], ('', '', b'', ''))

    def test_missing_db_returns_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(chromium.cookie_rows(Path(tmp) / 'nope'), [])

    def test_corrupt_db_returns_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'Cookies'
            db.write_bytes(b'not a database')
            self.assertEqual(chromium.cookie_rows(db), [])

    def test_copies_wal_sidecar(self) -> None:
        """WAL 里未落盘的行也要读到——否则刚登录的 Cookie 会漏。"""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            db = base / 'Cookies'
            con = sqlite3.connect(str(db))
            con.execute('pragma journal_mode=wal')
            con.execute('create table cookies (host_key text, name text, '
                        'encrypted_value blob, value text)')
            con.execute("insert into cookies values ('.doubao.com','sid','',"
                        "'from-wal')")
            con.commit()
            # 不 close：数据还在 -wal 里，只有主库是空的。
            rows = chromium.cookie_rows(db)
            con.close()
        self.assertEqual([r[:4] for r in rows],
                         [('.doubao.com', 'sid', b'', 'from-wal')])


class ChromiumReadErrorTest(unittest.TestCase):
    """`read_error` 把 Windows 共享冲突翻译成「先退出客户端」。"""

    def test_ok_is_empty(self) -> None:
        with mock.patch.object(chromium, 'read_file_shared',
                               return_value=b'ok'):
            self.assertEqual(chromium.read_error(Path('x/Cookies')), '')

    def test_sharing_violation_asks_to_close_client(self) -> None:
        # 2026-12-21 实测：豆包客户端运行时 CreateFileW 返回错误码 32。
        # 注意 `OSError(32, ...)` 的 `winerror` 是 None，只有 errno=32。
        with mock.patch.object(chromium, 'read_file_shared',
                               side_effect=OSError(32, 'locked')):
            msg = chromium.read_error(Path('x/Cookies'))
        self.assertIn('退出客户端', msg)
        self.assertNotIn('读取 Cookie 库失败', msg)

    def test_access_denied_and_lock_violation_also_hint(self) -> None:
        for code in (5, 33):
            with mock.patch.object(chromium, 'read_file_shared',
                                   side_effect=OSError(code, 'locked')):
                msg = chromium.read_error(Path('x/Cookies'))
            self.assertIn('退出客户端', msg)

    def test_winerror_attribute_is_honoured(self) -> None:
        exc = OSError(0, 'nope')
        exc.winerror = 32  # type: ignore[attr-defined]
        with mock.patch.object(chromium, 'read_file_shared', side_effect=exc):
            self.assertIn('退出客户端', chromium.read_error(Path('x/Cookies')))

    def test_other_error_reports_original_message(self) -> None:
        with mock.patch.object(chromium, 'read_file_shared',
                               side_effect=OSError(2, 'No such file')):
            msg = chromium.read_error(Path('x/Cookies'))
        self.assertIn('读取 Cookie 库失败', msg)
        self.assertIn('No such file', msg)
