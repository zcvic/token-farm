"""本地登录器的服务端契约：manifest 不漂移、配对单次有效、令牌最小权限。

这个文件守的是三件「静默出错」的事：

1. **manifest 与平台常量漂移**。客户端只认 manifest 里的端口和回调形状；一旦
   某个平台在 `server/platforms/*/constants.py` 里改了端口而这里没跟上，客户端
   会在错误的端口上白等，界面上却只表现为「一直没反应」。
2. **配对码可重复使用**。配对码是「一次性授权」，重放等于把设备令牌发给别人。
3. **设备令牌越权**。登录器只该拿到「发起登录 / 提交回调 / 导入账号」三类动作；
   如果哪天有人把它塞进 `current_user` 的 Bearer 分支，它就会连带拿到日志、
   密钥与设置——那是本设计明确要避免的面。
"""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server import config, db, loginclient, security  # noqa: E402
from server.platforms import registry  # noqa: E402,F401  —— 导入即注册
from server.platforms.accio import constants as accio_constants  # noqa: E402
from server.platforms.accio import store as accio_store  # noqa: E402
from server.platforms.autoclaw import constants as autoclaw_constants  # noqa: E402
from server.platforms.autoclaw import store as autoclaw_store  # noqa: E402
from server.platforms.codearts import constants as codearts_constants  # noqa: E402


class _DbCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig = config.DB_PATH
        config.DB_PATH = Path(self._tmp.name) / 'lc.db'
        db._conn = None
        db.connect()
        loginclient._codes.clear()
        loginclient._fails.clear()

    def tearDown(self) -> None:
        try:
            if db._conn is not None:
                db._conn.close()
        except Exception:  # noqa: BLE001
            pass
        db._conn = None
        config.DB_PATH = self._orig
        loginclient._codes.clear()
        loginclient._fails.clear()
        self._tmp.cleanup()


class ManifestTest(_DbCase):
    def test_schema_has_login_clients_table(self) -> None:
        row = db.query_one(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='login_clients'")
        self.assertIsNotNone(row)

    def test_manifest_covers_every_visible_adapter(self) -> None:
        """可见 = 面板可见（`ui_visible`）**或**登录器可见（`login_client_visible`）。

        WorkBuddy 是后者的唯一例子：面板里没有账号页（账号在上游池里），但
        登录器要能替它扫码 / 粘贴导入。
        """
        names = {p['name'] for p in loginclient.manifest()['platforms']}
        expected = {a.name for a in registry.all_adapters()
                    if (getattr(a, 'ui_visible', True)
                        or getattr(a, 'login_client_visible', False))}
        self.assertEqual(names, expected)

    def test_known_flows_are_explicit(self) -> None:
        """已核对的平台必须走**明确的**形态，不能落到兜底。"""
        platforms = {p['name']: p for p in loginclient.manifest()['platforms']}
        self.assertEqual(platforms['trae']['flows'], {'default': 'client_loopback'})
        self.assertEqual(platforms['accio']['flows'], {'default': 'client_loopback'})
        self.assertEqual(platforms['codearts']['flows'], {'default': 'client_loopback'})
        self.assertEqual(platforms['deveco']['flows'], {'default': 'server_relay'})
        self.assertEqual(platforms['autoclaw']['flows'],
                         {'cn': 'sms', 'global': 'client_loopback'})
        # 设备码 / 扫码：客户端只负责展示码并轮询。
        self.assertEqual(platforms['qoder']['flows'], {'default': 'device_code'})
        self.assertEqual(platforms['dumate']['flows'], {'default': 'qr'})
        # 收整段 Cookie 的两个平台必须走 `web_paste`：它们的
        # `login_submit_callback` 收的不是地址，兜底成 `server_relay` 会让
        # 客户端去等服务端读用户电脑上的浏览器 Cookie —— 永远等不到。
        self.assertEqual(platforms['tabbit']['flows'], {'default': 'web_paste'})
        self.assertEqual(platforms['discovery']['flows'], {'default': 'web_paste'})

    def test_web_paste_platforms_can_accept_a_cookie(self) -> None:
        """`web_paste` 的前提是适配器真的能收粘贴内容，否则客户端会白提示。"""
        for item in loginclient.manifest()['platforms']:
            if 'web_paste' in item['flows'].values():
                adapter = registry.get(item['name'])
                self.assertIsNotNone(adapter)
                self.assertTrue(hasattr(adapter, 'login_submit_callback'),
                                f'{item["name"]} 标了 web_paste 但没有提交入口')

    def test_mobook_login_contract(self) -> None:
        """墨宝登录器契约：分项导入 + 浏览器 Cookie + 从本机导入（DPAPI）。

        墨宝没有服务端网页登录，登录器必须能靠这三条路把凭据送上远端面板：
          · 「导入凭据」按 `key`(dcg- API Key) / `cookie`(整段网页 Cookie) 分项填；
          · 「从浏览器登录」打开 mobook.me 读 `_tk`（整段 Cookie 里同时带 `_uid`）；
          · 「从本机导入」读桌面客户端 Cookie 库（DPAPI + AES-GCM，客户端只解
            `Local State` 主密钥）+ `.credentials.yaml` + `mobook.json`。
        任何一项从 manifest 消失，登录器就会退回「手抄 token」或根本导入不了。
        """
        item = next(p for p in loginclient.manifest()['platforms']
                    if p['name'] == 'mobook')
        self.assertEqual(item['flows'], {'default': 'cookie'})
        self.assertTrue(item['cookie_import'])
        self.assertTrue(item['key_import'])
        self.assertEqual(item['import_fields'], ['key', 'cookie'])
        # 浏览器 Cookie：只认 mobook.me 域，登录态键是 `_tk`。
        self.assertIsNotNone(item['browser'])
        self.assertEqual(item['browser']['url'], 'https://mobook.me/login')
        self.assertEqual(item['browser']['domains'], ['mobook.me'])
        self.assertIn('_tk', item['browser']['names'])
        # 墨宝按整段 Cookie 签名：必须 `_tk` 与 `_uid` 一起出现才收尾。
        self.assertEqual(item['browser']['required'], ['_tk', '_uid'])
        # 从本机导入：文件清单 + DPAPI 主密钥，缺一个服务端就解不了 Cookie 库。
        local = item['local_import']
        self.assertIsNotNone(local)
        self.assertEqual(local['endpoint'],
                         '/api/login-client/accounts/import-local')
        names = {f['name'] for f in local['files']}
        self.assertTrue({'Cookies', 'Local State', 'mobook.json',
                         '.credentials.yaml'} <= names, names)
        # `Local State` 只用于解主密钥，不上传。
        local_state = [f for f in local['files'] if f['name'] == 'Local State']
        self.assertTrue(local_state and local_state[0].get('send') is False)
        self.assertEqual(local['dpapi'],
                         [{'file': 'Local State',
                           'key_path': 'os_crypt.encrypted_key',
                           'out': 'master-key'}])

    def test_callback_ports_match_platform_constants(self) -> None:
        """固定端口是平台注册过的白名单，抄错一个数字客户端就永远等不到回调。"""
        item = next(p for p in loginclient.manifest()['platforms']
                    if p['name'] == 'autoclaw')
        self.assertEqual(item['callback']['ports'],
                         list(autoclaw_constants.OAUTH_CALLBACK_PORTS))

    def test_callback_paths_match_platform_constants(self) -> None:
        platforms = {p['name']: p for p in loginclient.manifest()['platforms']}
        self.assertEqual(platforms['accio']['callback']['path'],
                         accio_constants.CALLBACK_PATH)
        self.assertEqual(platforms['codearts']['callback']['path'],
                         codearts_constants.REDIRECT_PATH)

    def test_declared_realms_survive_normalization(self) -> None:
        """分区名必须被平台自己认：认不出会被静默归到默认区。

        AutoClaw 用 `cn` / `global`，Trae 用 `cn` / `intl` —— 传错不会报错，
        只会让用户拿到另一个区的账号。
        """
        for value, _label in loginclient._REALMS['autoclaw']:
            self.assertEqual(autoclaw_store.normalize_realm(value), value)
        for value, _label in loginclient._REALMS['accio']:
            self.assertEqual(accio_store.normalize_realm(value), value)

    def test_loopback_platforms_declare_callback(self) -> None:
        for item in loginclient.manifest()['platforms']:
            if 'client_loopback' in item['flows'].values():
                self.assertIsNotNone(item['callback'], item['name'])

    def test_manifest_declares_a_client_version_gate(self) -> None:
        """manifest 必须带 `client.min_version`——客户端版本闸门。

        少了它，服务器改了 manifest 的字段含义，旧客户端会**静默**按旧理解
        解析：表现是某个平台的登录方式认不出来、按钮点下去没反应，
        而日志里什么都看不到。
        """
        body = loginclient.manifest()
        self.assertEqual(body['manifest_version'], loginclient.MANIFEST_VERSION)
        client = body.get('client')
        self.assertIsInstance(client, dict)
        min_version = str(client.get('min_version') or '')
        self.assertTrue(min_version, 'manifest 没有声明 client.min_version')
        # 版本号必须是「数字.数字.数字」形状：客户端按这个形状比较。
        parts = min_version.split('.')
        self.assertEqual(len(parts), 3, f'min_version 不是三段：{min_version}')
        for part in parts:
            self.assertTrue(part.isdigit(), f'min_version 含非数字段：{min_version}')


class PairingTest(_DbCase):
    def _user(self) -> dict:
        return {'username': 'admin', 'role': security.ROLE_ADMIN}

    def test_code_is_single_use(self) -> None:
        out = loginclient.issue_code(self._user())
        first = loginclient.pair_with_code(out['code'], name='本机', ip='1.2.3.4')
        self.assertTrue(first['token'].startswith(loginclient.TOKEN_PREFIX))
        with self.assertRaises(ValueError):
            loginclient.pair_with_code(out['code'], name='再来一次', ip='1.2.3.4')

    def test_code_expires(self) -> None:
        out = loginclient.issue_code(self._user())
        norm = loginclient._norm_code(out['code'])
        loginclient._codes[norm]['created'] = time.time() - loginclient.PAIR_TTL - 1
        with self.assertRaises(ValueError):
            loginclient.pair_with_code(out['code'], ip='1.2.3.4')

    def test_bad_code_counts_as_failure(self) -> None:
        with self.assertRaises(ValueError):
            loginclient.pair_with_code('ZZZZ-ZZZZ', ip='9.9.9.9')
        self.assertFalse(loginclient.pair_limited('9.9.9.9'))
        for _ in range(loginclient.PAIR_FAIL_LIMIT):
            with self.assertRaises(ValueError):
                loginclient.pair_with_code('ZZZZ-ZZZZ', ip='9.9.9.9')
        self.assertTrue(loginclient.pair_limited('9.9.9.9'))

    def test_codes_are_capped(self) -> None:
        for _ in range(loginclient.MAX_PENDING_CODES):
            loginclient.issue_code(self._user())
        with self.assertRaises(ValueError):
            loginclient.issue_code(self._user())

    def test_failure_status_codes_are_distinguishable(self) -> None:
        """配对失败的状态码是客户端的分支依据，不能都塌成 403。

        「码错了」（403，重开一个码）、「试太多次」（429，等十分钟）、
        「凭据不对」（401，别重试）在界面上要给的下一步完全不同。
        """
        with self.assertRaises(loginclient.PairError) as bad_code:
            loginclient.pair_with_code('ZZZZ-ZZZZ', ip='8.8.8.8')
        self.assertEqual(bad_code.exception.status, 403)

        with self.assertRaises(loginclient.PairError) as bad_format:
            loginclient.pair_with_code('ABC', ip='8.8.8.9')
        self.assertEqual(bad_format.exception.status, 400)

        users = {'users': [{'username': 'admin', 'role': security.ROLE_ADMIN,
                            'pwd_hash': 'h'}]}
        with mock.patch.object(security, 'load_users', return_value=users), \
                mock.patch.object(security, 'verify_pwd', return_value=False), \
                mock.patch.object(security, 'dummy_verify', return_value=None), \
                mock.patch.object(security, 'record_fail'), \
                mock.patch.object(security, 'audit'):
            with self.assertRaises(loginclient.PairError) as bad_pwd:
                loginclient.pair_with_password('admin', 'nope', ip='8.8.8.10')
        self.assertEqual(bad_pwd.exception.status, 401)

    def test_permission_denied_uses_a_translated_phrase(self) -> None:
        """403 文案必须能在短语表里整串命中，否则非中文界面会退回中文。"""
        users = {'users': [{'username': 'viewer', 'role': security.ROLE_VIEWER,
                            'pwd_hash': 'h'}]}
        with mock.patch.object(security, 'load_users', return_value=users), \
                mock.patch.object(security, 'verify_pwd', return_value=True):
            with self.assertRaises(loginclient.PairError) as exc:
                loginclient.pair_with_password('viewer', 'x', ip='8.8.8.11')
        self.assertEqual(exc.exception.status, 403)
        self.assertEqual(exc.exception.message, '没有添加账号的权限')


class TokenTest(_DbCase):
    def _mint(self) -> dict:
        return loginclient.issue_code({'username': 'admin'})

    def test_authenticate_roundtrip(self) -> None:
        code = self._mint()
        out = loginclient.pair_with_code(code['code'], name='本机', ip='1.2.3.4')
        device = loginclient.authenticate(out['token'], '1.2.3.4')
        self.assertIsNotNone(device)
        self.assertEqual(device['client_id'], out['id'])
        self.assertTrue(device['via_login_client'])

    def test_wrong_token_rejected(self) -> None:
        code = self._mint()
        out = loginclient.pair_with_code(code['code'], ip='1.2.3.4')
        self.assertIsNone(loginclient.authenticate(out['token'] + 'x'))
        self.assertIsNone(loginclient.authenticate('wbc_short'))

    def test_disabled_token_rejected(self) -> None:
        code = self._mint()
        out = loginclient.pair_with_code(code['code'], ip='1.2.3.4')
        self.assertTrue(loginclient.set_enabled(out['id'], False))
        self.assertIsNone(loginclient.authenticate(out['token']))
        self.assertTrue(loginclient.set_enabled(out['id'], True))
        self.assertIsNotNone(loginclient.authenticate(out['token']))

    def test_expired_token_rejected(self) -> None:
        code = self._mint()
        out = loginclient.pair_with_code(code['code'], ip='1.2.3.4')
        db.execute('UPDATE login_clients SET expires_at = ? WHERE id = ?',
                   (int(time.time()) - 1, out['id']))
        self.assertIsNone(loginclient.authenticate(out['token']))

    def test_delete_revokes(self) -> None:
        code = self._mint()
        out = loginclient.pair_with_code(code['code'], ip='1.2.3.4')
        self.assertTrue(loginclient.delete(out['id']))
        self.assertIsNone(loginclient.authenticate(out['token']))
        self.assertFalse(loginclient.delete(out['id']))

    def test_password_pair_requires_adder_role(self) -> None:
        users = {'users': [
            {'username': 'admin', 'role': security.ROLE_ADMIN, 'pwd_hash': 'h'},
            {'username': 'viewer', 'role': security.ROLE_VIEWER, 'pwd_hash': 'h'},
        ]}
        with mock.patch.object(security, 'load_users', return_value=users), \
                mock.patch.object(security, 'verify_pwd', return_value=True):
            with self.assertRaises(ValueError):
                loginclient.pair_with_password('viewer', 'x', ip='1.1.1.1')
            out = loginclient.pair_with_password('admin', 'x', ip='1.1.1.1')
        self.assertTrue(out['token'].startswith(loginclient.TOKEN_PREFIX))

    def test_password_pair_failure_is_recorded(self) -> None:
        users = {'users': [
            {'username': 'admin', 'role': security.ROLE_ADMIN, 'pwd_hash': 'h'},
        ]}
        with mock.patch.object(security, 'load_users', return_value=users), \
                mock.patch.object(security, 'verify_pwd', return_value=False), \
                mock.patch.object(security, 'dummy_verify', return_value=None), \
                mock.patch.object(security, 'record_fail') as record_fail:
            with self.assertRaises(ValueError):
                loginclient.pair_with_password('admin', 'bad', ip='1.1.1.1')
        record_fail.assert_called_once()


if __name__ == '__main__':
    unittest.main()