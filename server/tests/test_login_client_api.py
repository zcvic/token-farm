"""本地登录器 HTTP 接口的行为测试（契约见 docs/local-login-client.md）。

`test_login_client.py` 守的是**模块内部**的性质（配对码单次有效、令牌最小权限、
manifest 不漂移）。这里守的是**接口形状**——也就是客户端真正依赖的那些约定：

  · 配对码接口要**会话**（不是设备令牌，也不是 API Token）；
  · 设备管理要**会话管理员**，且不接受设备令牌；
  · 登录 / 回调 / 导入只接受**设备令牌**，不接受会话；
  · 失败的状态码与文案能被客户端分支出「下一步该做什么」。

为什么这两层要分开：模块内部对、接口形状错，客户端照样跑不起来——而后者
（路径拼错、鉴权依赖挂错）恰恰是最容易在改路由时犯的错。
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from fastapi.testclient import TestClient  # noqa: E402

from server import config, db, loginclient, security  # noqa: E402
from server.platforms.discovery import login as discovery_login  # noqa: E402
from server.routers import login_client as login_client_router  # noqa: E402


class _RouteTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        d = Path(cls._tmp.name)
        cls._orig = (config.DB_PATH, config.USERS_FILE, config.STATIC_DIR)
        config.DB_PATH = d / 'login_client_api.db'
        config.USERS_FILE = d / 'users.json'
        config.STATIC_DIR = d / 'no-static'
        config.USERS_FILE.write_text(json.dumps({
            'secret': 'S' * 64,
            'users': [
                {'username': 'admin', 'role': 'admin',
                 'pwd_hash': security.make_hash('admin-pw')},
                {'username': 'op', 'role': 'operator',
                 'pwd_hash': security.make_hash('op-pw')},
                {'username': 'viewer', 'role': 'viewer',
                 'pwd_hash': security.make_hash('viewer-pw')},
            ],
            'api_keys': [],
        }), encoding='utf-8')
        db._conn = None
        db.connect()
        from server.main import app
        cls.c = TestClient(app)

    @classmethod
    def tearDownClass(cls) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH, config.USERS_FILE, config.STATIC_DIR = cls._orig
        try:
            cls._tmp.cleanup()
        except PermissionError:
            pass

    def setUp(self) -> None:
        security._fail.clear()
        security._user_fail.clear()
        self.c.cookies.clear()
        loginclient._codes.clear()
        loginclient._fails.clear()

    def tearDown(self) -> None:
        security._fail.clear()
        security._user_fail.clear()
        self.c.cookies.clear()
        loginclient._codes.clear()
        loginclient._fails.clear()

    # ── 工具 ─────────────────────────────────────────────
    @contextmanager
    def _as(self, username: str = 'admin', password: str = 'admin-pw'):
        r = self.c.post('/api/login', json={'username': username, 'password': password})
        self.assertEqual(r.status_code, 200, r.text)
        self.c.cookies.update(dict(r.cookies))
        try:
            yield self.c
        finally:
            self.c.cookies.clear()

    def _pair_device(self, name: str = '本机') -> str:
        """用配对码换一枚设备令牌，返回明文。"""
        with self._as() as c:
            code = c.post('/api/login-client/pairing').json()['code']
        r = self.c.post('/api/login-client/pair',
                        json={'code': code, 'name': name})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()['token']

    @staticmethod
    def _bearer(token: str) -> dict:
        return {'Authorization': f'Bearer {token}'}


class PairingRouteTest(_RouteTest):
    def test_pairing_code_requires_session(self) -> None:
        """没登录就拿不到配对码——它是「真人坐在面板前做」的那一步。"""
        r = self.c.post('/api/login-client/pairing')
        self.assertEqual(r.status_code, 401, r.text)

    def test_pairing_code_rejects_api_token(self) -> None:
        """API Token 不能替人签发设备令牌（那等于自助提权）。"""
        with self._as() as c:
            token = c.post('/api/tokens',
                           json={'name': 'ci', 'scope': 'admin',
                                 'expires_at': None}).json()['token']
        r = self.c.post('/api/login-client/pairing', headers=self._bearer(token))
        self.assertEqual(r.status_code, 403, r.text)

    def test_operator_can_pair(self) -> None:
        """operator 有「添加账号」权限，所以也应该能配对登录器。"""
        with self._as('op', 'op-pw') as c:
            r = c.post('/api/login-client/pairing')
        self.assertEqual(r.status_code, 200, r.text)
        self.assertRegex(r.json()['code'], r'^[A-Z0-9]{4}-[A-Z0-9]{4}$')

    def test_viewer_cannot_pair(self) -> None:
        with self._as('viewer', 'viewer-pw') as c:
            r = c.post('/api/login-client/pairing')
        self.assertEqual(r.status_code, 403, r.text)
        # 文案要在短语表里整串命中，否则非中文界面会退回中文。
        self.assertEqual(r.json()['detail'], '没有添加账号的权限')

    def test_pair_with_code_returns_token_once(self) -> None:
        with self._as() as c:
            code = c.post('/api/login-client/pairing').json()['code']
        r = self.c.post('/api/login-client/pair',
                        json={'code': code, 'name': '我的笔记本'})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body['token'].startswith(loginclient.TOKEN_PREFIX))
        # 再用一次同一个码必须失败（配对码是一次性的）。
        again = self.c.post('/api/login-client/pair',
                             json={'code': code, 'name': '再来一次'})
        self.assertEqual(again.status_code, 403, again.text)

    def test_pair_without_code_or_password_is_rejected(self) -> None:
        r = self.c.post('/api/login-client/pair', json={'name': 'x'})
        self.assertEqual(r.status_code, 400, r.text)

    def test_pair_with_password_works_and_keeps_no_password(self) -> None:
        r = self.c.post('/api/login-client/pair',
                        json={'username': 'admin', 'password': 'admin-pw',
                              'name': '本机'})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()['token'].startswith(loginclient.TOKEN_PREFIX))

    def test_pair_with_bad_password_is_401(self) -> None:
        r = self.c.post('/api/login-client/pair',
                        json={'username': 'admin', 'password': 'wrong'})
        self.assertEqual(r.status_code, 401, r.text)


class DeviceManagementRouteTest(_RouteTest):
    def test_device_list_requires_session_admin(self) -> None:
        r = self.c.get('/api/login-client/devices')
        self.assertEqual(r.status_code, 401, r.text)

    def test_device_list_rejects_operator(self) -> None:
        """设备管理是「吊销凭据」的入口，只对管理员开放。"""
        with self._as('op', 'op-pw') as c:
            r = c.get('/api/login-client/devices')
        self.assertEqual(r.status_code, 403, r.text)

    def test_device_list_rejects_device_token(self) -> None:
        """设备令牌不能列设备——那是在给自己发权限。"""
        token = self._pair_device()
        r = self.c.get('/api/login-client/devices', headers=self._bearer(token))
        self.assertEqual(r.status_code, 401, r.text)

    def test_list_hides_plaintext_and_hash(self) -> None:
        token = self._pair_device('我的笔记本')
        with self._as() as c:
            rows = c.get('/api/login-client/devices').json()
        self.assertTrue(rows)
        raw = json.dumps(rows, ensure_ascii=False)
        self.assertNotIn(token, raw)
        self.assertNotIn(loginclient._hash(token), raw)

    def test_disable_then_delete(self) -> None:
        token = self._pair_device()
        with self._as() as c:
            rows = c.get('/api/login-client/devices').json()
            client_id = rows[0]['id']
            r = c.patch(f'/api/login-client/devices/{client_id}',
                        json={'enabled': False})
            self.assertEqual(r.status_code, 200, r.text)
        # 停用后令牌立刻失效。
        r = self.c.get('/api/login-client/manifest', headers=self._bearer(token))
        self.assertEqual(r.status_code, 401, r.text)

        with self._as() as c:
            r = c.delete(f'/api/login-client/devices/{client_id}')
            self.assertEqual(r.status_code, 200, r.text)
            r = c.delete(f'/api/login-client/devices/{client_id}')
            self.assertEqual(r.status_code, 404, r.text)


class ClientApiRouteTest(_RouteTest):
    def test_manifest_requires_device_token(self) -> None:
        r = self.c.get('/api/login-client/manifest')
        self.assertEqual(r.status_code, 401, r.text)

    def test_manifest_rejects_session(self) -> None:
        """会话**不能**当设备令牌用——两种身份要分得清。"""
        with self._as() as c:
            r = c.get('/api/login-client/manifest')
        self.assertEqual(r.status_code, 401, r.text)

    def test_manifest_lists_every_visible_platform(self) -> None:
        token = self._pair_device()
        r = self.c.get('/api/login-client/manifest', headers=self._bearer(token))
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body['manifest_version'], loginclient.MANIFEST_VERSION)
        self.assertTrue(body['platforms'])
        for item in body['platforms']:
            self.assertIn('flows', item)
            self.assertTrue(item['flows'])
        items = {p['name']: p for p in body['platforms']}
        # 豆包走网页登录（粘贴 / 浏览器读 Cookie），不是手工导入：
        # 它要由服务端校验 Cookie 并识别会话归属，兜底成 `cookie` 就绕过了那一步。
        self.assertEqual(items['doubao']['flows']['default'], loginclient.WEB_PASTE)
        self.assertIn('sessionid', items['doubao']['browser']['names'])

    def test_device_token_cannot_call_admin_routes(self) -> None:
        """设备令牌不是管理员令牌：它连设备管理都碰不到。"""
        token = self._pair_device()
        r = self.c.get('/api/login-client/devices', headers=self._bearer(token))
        self.assertEqual(r.status_code, 401, r.text)

    def test_login_start_requires_device_token(self) -> None:
        r = self.c.post('/api/login-client/login/start',
                        json={'platform': 'trae', 'realm': 'cn'})
        self.assertEqual(r.status_code, 401, r.text)

    def test_login_start_rejects_unknown_platform(self) -> None:
        token = self._pair_device()
        r = self.c.post('/api/login-client/login/start',
                        json={'platform': 'nope'}, headers=self._bearer(token))
        self.assertEqual(r.status_code, 404, r.text)

    def test_login_start_returns_callback_url_for_loopback(self) -> None:
        """回环回调的平台必须带 `callback_url`——客户端照它的端口监听。"""
        token = self._pair_device()
        r = self.c.post('/api/login-client/login/start',
                        json={'platform': 'trae', 'realm': 'cn'},
                        headers=self._bearer(token))
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertIn('login_id', body)
        self.assertIn('callback_url', body)
        self.assertIn('127.0.0.1', body['callback_url'])

    def test_callback_rejects_empty_payload(self) -> None:
        token = self._pair_device()
        r = self.c.post('/api/login-client/login/abc/callback',
                        json={'platform': 'trae', 'url': ''},
                        headers=self._bearer(token))
        self.assertEqual(r.status_code, 400, r.text)

    def test_callback_accepts_a_long_cookie(self) -> None:
        """Tabbit / Discovery / 豆包 收的是整段 Cookie（上限 16 KB），不能被 8 KB 卡掉。"""
        token = self._pair_device()
        cookie = 'x' * (9 * 1024)
        for platform in ('tabbit', 'doubao'):
            r = self.c.post('/api/login-client/login/abc/callback',
                            json={'platform': platform, 'url': cookie},
                            headers=self._bearer(token))
            # 不是 400「回调内容过长」即可：会话不存在会返回 404，那是正常的下一步。
            self.assertNotEqual(r.status_code, 400, platform + ': ' + r.text)

    def test_import_requires_account_object(self) -> None:
        token = self._pair_device()
        r = self.c.post('/api/login-client/accounts/import',
                        json={'platform': 'trae'}, headers=self._bearer(token))
        self.assertEqual(r.status_code, 400, r.text)

    def test_import_accepts_both_shapes(self) -> None:
        """凭据放在 `account` 里、或直接摊在顶层，都要能导入。

        面板那条接口用的是「摊在顶层」的形状（`platforms.py` 的
        `import_accounts`：`payload.get('accounts')` 是列表，否则把整个
        `payload` 当一条）。客户端若只支持其中一种，就会出现「界面上填了
        凭据却提示没读到」。
        """
        token = self._pair_device()
        credential = {'uid': 'u-import-shape', 'refreshToken': 'r',
                      'accessToken': 'a'}
        flat = {'platform': 'trae', **credential}
        r = self.c.post('/api/login-client/accounts/import', json=flat,
                        headers=self._bearer(token))
        self.assertEqual(r.status_code, 200, r.text)

        nested = {'platform': 'trae',
                  'account': {'uid': 'u-import-nested', 'refreshToken': 'r',
                              'accessToken': 'a'}}
        r = self.c.post('/api/login-client/accounts/import', json=nested,
                        headers=self._bearer(token))
        self.assertEqual(r.status_code, 200, r.text)

    def test_import_accepts_every_field_combination_the_client_sends(self) -> None:
        """登录器会发的那几种字段组合，每一种都要能被服务端认下来。

        为什么钉这一条：客户端是**按 manifest 的 `import_fields` 分项填**的，
        于是同一个平台会有好几种形状（`key` + `cookie`、`key` + `project_ak`
        + `cookie`、`key` + `jwt_token`、只有一个 `key`）。这些组合在服务端
        落到不同的适配器上，各自信各自的字段名——客户端少填一项、多填一项，
        服务端就会回一句「需要提供 X 的 API Key 或网页 Cookie」，而用户根本
        看不出是自己贴错了地方。

        这里用的是**真数据**（不是打桩的适配器）：只有真适配器才会挑字段名。
        """
        token = self._pair_device()
        cases = [
            ('bailu', {'key': 'ak-test', 'cookie': 'a=b'}),
            ('mobook', {'key': 'ak-test', 'cookie': '_tk=1; _uid=2'}),
            ('astudio', {'key': 'bearer-test', 'cookie': 'sessionToken=x'}),
            ('meoo', {'key': 'meoo_ak_test', 'project_ak': 'proj',
                      'cookie': 'k=v'}),
            ('deveco', {'key': 'access-test', 'jwt_token': 'jwt-test'}),
            ('doubao', {'cookie': 'sessionid=1; sid_tt=2; ttwid=3'}),
            ('modelscope', {'key': 'ms-test'}),
        ]
        for name, account in cases:
            with self.subTest(platform=name):
                r = self.c.post('/api/login-client/accounts/import',
                                json={'platform': name, 'account': account},
                                headers=self._bearer(token))
                self.assertEqual(r.status_code, 200, r.text)

    def test_import_keeps_non_string_values(self) -> None:
        """账号 JSON 原样送上去：数字与嵌套对象不能被压成字符串。

        登录器的「贴账号 JSON」那条路会把整份 JSON 原样转发。若中间把它
        压成字符串（`{"n": 3}` → `"{'n': '3'}"`），凭据就坏了，而服务端
        不一定当场报错——难查。
        """
        token = self._pair_device()
        r = self.c.post('/api/login-client/accounts/import',
                        json={'platform': 'modelscope',
                              'account': {'key': 'ms-test', 'num': 7,
                                          'nested': {'n': 3}}},
                        headers=self._bearer(token))
        self.assertEqual(r.status_code, 200, r.text)

    def test_server_side_browser_watch_is_disabled(self) -> None:
        """`auto` 必须关掉：服务端读的是**自己**的浏览器。

        Discovery 的 `start(auto=True)` 会起一条后台线程去轮询「这台机器上的
        浏览器」有没有 Cookie。登录器场景里浏览器在用户电脑上，服务端永远
        读不到——那条线程只会白轮询到超时，还让人以为服务端接手了。
        """
        token = self._pair_device()
        with mock.patch('server.platforms.discovery.login.start',
                        wraps=discovery_login.start) as start:
            r = self.c.post('/api/login-client/login/start',
                            json={'platform': 'discovery', 'realm': 'cn',
                                  'mode': 'qr'},
                            headers=self._bearer(token))
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(start.called)
        self.assertFalse(start.call_args.kwargs.get('auto', True),
                         '登录器发起登录时必须关掉服务端浏览器轮询')

    # ── 客户端托管回调（DevEco）────────────────────────────────
    def test_start_forwards_callback_port(self) -> None:
        """`callback_port` 必须原样转到适配器：它就是授权页里的那个端口。"""
        token = self._pair_device()
        r = self.c.post('/api/login-client/login/start',
                        json={'platform': 'deveco', 'realm': 'cn',
                              'mode': 'qr', 'callback_port': 24717},
                        headers=self._bearer(token))
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body['callback_url'], 'http://127.0.0.1:24717/callback')
        self.assertIn('port=24717', body['url'])
        self.assertNotIn('/login/relay/', body['url'])
        # 用完就取消，别让会话占着名额。
        self.c.delete('/api/login-client/login/' + body['login_id']
                      + '?platform=deveco', headers=self._bearer(token))

    def test_start_without_callback_port_keeps_relay(self) -> None:
        """没给端口时照旧走中继：旧客户端不认 `callback_port`，不能坏。"""
        token = self._pair_device()
        r = self.c.post('/api/login-client/login/start',
                        json={'platform': 'deveco', 'realm': 'cn'},
                        headers=self._bearer(token))
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertIn('/login/relay/', body['url'])
        self.assertNotIn('callback_url', body)
        self.c.delete('/api/login-client/login/' + body['login_id']
                      + '?platform=deveco', headers=self._bearer(token))

    def test_start_rejects_a_privileged_callback_port(self) -> None:
        token = self._pair_device()
        r = self.c.post('/api/login-client/login/start',
                        json={'platform': 'deveco', 'callback_port': 80},
                        headers=self._bearer(token))
        self.assertEqual(r.status_code, 400, r.text)

    def test_manifest_declares_client_hosted_callback(self) -> None:
        """客户端要据 `callback.mode` 决定「自己占端口」还是「等中继」。"""
        token = self._pair_device()
        r = self.c.get('/api/login-client/manifest', headers=self._bearer(token))
        self.assertEqual(r.status_code, 200, r.text)
        deveco = next(p for p in r.json()['platforms'] if p['name'] == 'deveco')
        self.assertEqual(deveco['callback']['mode'], 'client_chooses')
        self.assertEqual(deveco['callback']['method'], 'POST')
        self.assertEqual(deveco['callback']['path'], '/callback')

    def test_manifest_declares_local_import(self) -> None:
        """`local_import` 是客户端读用户电脑文件的唯一依据。"""
        token = self._pair_device()
        r = self.c.get('/api/login-client/manifest', headers=self._bearer(token))
        items = {p['name']: p for p in r.json()['platforms']}
        deveco = items['deveco']['local_import']
        self.assertIsNotNone(deveco)
        self.assertEqual(deveco['endpoint'],
                         '/api/login-client/accounts/import-local')
        names = {item['name'] for item in deveco['files']}
        self.assertIn('token.enc', names)
        # 装了桌面客户端 / CLI 的平台都应能「从本机导入」：凭据在用户电脑上，
        # 远程服务端读不到，只能由登录器按清单读文件。大多数平台附带一个
        # `dpapi` 段：Cookie 库 / 凭据信封是 Chromium DPAPI + AES-GCM，主密钥
        # 只能在用户那台机器上解，客户端负责把解出的 32 字节主密钥作为
        # `master-key` 发上来。纯明文来源的平台（officeace / quwork / minimax）
        # 没有 `dpapi` 段。
        for name in ('trae', 'raccoon', 'loomy', 'dumate', 'qoder', 'doubao',
                     'coze', 'tabbit', 'mobook', 'autoclaw', 'codearts',
                     'officeace', 'quwork', 'minimax'):
            spec = items[name]['local_import']
            self.assertIsNotNone(spec, name)
            self.assertTrue(spec['files'], name)
            for item in spec['files']:
                self.assertTrue(item['name'], name)
                # 每个条目必须有路径模板或环境变量覆盖，否则客户端不知道读哪
                self.assertTrue(item.get('path') or item.get('env'), item)
        # 走 DPAPI 的平台额外声明主密钥解包：客户端从 `Local State` 里解出
        # 32 字节主密钥、以 `master-key` 上传。
        for name in ('doubao', 'coze', 'tabbit', 'mobook', 'autoclaw',
                     'codearts'):
            spec = items[name]['local_import']
            self.assertTrue(spec.get('dpapi'), name)
            self.assertEqual(spec['dpapi'][0]['out'], 'master-key', name)
        # 纯明文来源的平台不声明 DPAPI。
        for name in ('officeace', 'quwork', 'minimax'):
            self.assertFalse(items[name]['local_import'].get('dpapi'), name)

    def test_import_local_reports_multiple_accounts(self) -> None:
        """一次上传可能带出多个账号（双区 / 多用户）：客户端按计数提示。"""
        token = self._pair_device()
        uploaded: dict = {}

        class _Fake:
            name = 'trae'
            label = 'Trae'
            ui_visible = True

            def import_local_bundle(self, files: object) -> dict:
                uploaded['files'] = files
                return {
                    'imported': [{'uid': 'u-1', 'name': 'A'},
                                 {'uid': 'u-2', 'name': 'B'}],
                    'failed': [{'uid': 'u-3', 'error': '解不开'}],
                }

        with mock.patch.object(login_client_router, 'get_platform',
                               return_value=_Fake()):
            r = self.c.post('/api/login-client/accounts/import-local',
                            json={'platform': 'trae', 'files': [
                                {'name': 'storage.json', 'data': 'e30='}]},
                            headers=self._bearer(token))
        self.assertEqual(r.status_code, 200, r.text)
        out = r.json()
        # `imported` 仍是一个脱敏账号（客户端只拿它显示名字）
        self.assertEqual(out['imported'], {'uid': 'u-1', 'name': 'A'})
        self.assertEqual(out['imported_count'], 2)
        self.assertEqual(out['failed_count'], 1)

    def test_import_local_accepts_single_account_shape(self) -> None:
        """DevEco 仍直接返回一个脱敏账号（不是 {imported: [...]}）。"""
        token = self._pair_device()

        class _Fake:
            name = 'deveco'
            label = 'DevEco'
            ui_visible = True

            def import_local_bundle(self, files: object) -> dict:
                return {'uid': 'u-single', 'name': '单号'}

        with mock.patch.object(login_client_router, 'get_platform',
                               return_value=_Fake()):
            r = self.c.post('/api/login-client/accounts/import-local',
                            json={'platform': 'deveco', 'files': [
                                {'name': 'token.enc', 'data': 'e30='}]},
                            headers=self._bearer(token))
        self.assertEqual(r.status_code, 200, r.text)
        out = r.json()
        self.assertEqual(out['imported'], {'uid': 'u-single', 'name': '单号'})
        self.assertEqual(out['imported_count'], 1)
        self.assertEqual(out['failed_count'], 0)

    def test_manifest_declares_browser_cookie_capture(self) -> None:
        """`browser` 是客户端「调起浏览器读 Cookie」的唯一依据。"""
        token = self._pair_device()
        r = self.c.get('/api/login-client/manifest', headers=self._bearer(token))
        self.assertEqual(r.status_code, 200, r.text)
        items = {p['name']: p for p in r.json()['platforms']}
        discovery = items['discovery']['browser']
        self.assertIsNotNone(discovery)
        self.assertTrue(discovery['url'].startswith('https://'))
        self.assertIn('intern-ai.org.cn', discovery['domains'])
        self.assertIn('uaa-token', discovery['names'])
        # Coze 1.1.55 主站迁到 lite.trae.cn：登录态可能落在 .trae.cn 或旧
        # .coze.cn，浏览器抓取两域都要覆盖。
        coze_browser = items['coze']['browser']
        self.assertIsNotNone(coze_browser)
        self.assertEqual(coze_browser['url'], 'https://lite.trae.cn/')
        self.assertIn('trae.cn', coze_browser['domains'])
        self.assertIn('coze.cn', coze_browser['domains'])
        # 没登记的平台字段是 null：客户端据此不显示「从浏览器登录」按钮。
        self.assertIsNone(items['trae']['browser'])
        # 清单只给「能收整段 Cookie」的平台：否则客户端读到了也提交不上去。
        for name, item in items.items():
            spec = item['browser']
            if spec is None:
                continue
            self.assertTrue(spec['domains'], name)
            self.assertTrue(spec['names'], name)
            self.assertTrue(
                item['cookie_import'] or 'cookie' in item['import_fields'], name)

    def test_import_local_rejects_garbage(self) -> None:
        token = self._pair_device()
        r = self.c.post('/api/login-client/accounts/import-local',
                        json={'platform': 'deveco', 'files': []},
                        headers=self._bearer(token))
        self.assertEqual(r.status_code, 400, r.text)
        r = self.c.post('/api/login-client/accounts/import-local',
                        json={'platform': 'trae', 'files': []},
                        headers=self._bearer(token))
        self.assertEqual(r.status_code, 400, r.text)

    def test_import_local_requires_device_token(self) -> None:
        r = self.c.post('/api/login-client/accounts/import-local',
                        json={'platform': 'deveco', 'files': []})
        self.assertEqual(r.status_code, 401, r.text)


if __name__ == '__main__':
    unittest.main()
