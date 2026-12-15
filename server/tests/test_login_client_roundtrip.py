"""客户端与服务端之间的**往返**冒烟测试（ASGI 层）。

`test_login_client.py` 与 `test_login_client_api.py` 分别守模块内部与接口形状，
但两者都没验「客户端实际会发的那个请求」能通。这里按客户端 `Api.cs` 的调用
序列走一遍：配对 → 拉 manifest → 起一次登录 → 轮询 → 提交回调 → 取消。

为什么值得单独写：客户端是 **C# / .NET Framework**，跑不了 Python 的单测，
所以它的请求形状（字段名、查询参数、路径前缀）从来没被自动验过。改坏了的
表现是「界面上一闪就没反应」，本地还看不出来。

真实 HTTP 那一层（查询串编码、请求头、响应体）由
`test_login_client_http.py` 负责——它起真的 uvicorn。
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from fastapi.testclient import TestClient  # noqa: E402

from server import config, db, security  # noqa: E402


class ClientRoundTripTest(unittest.TestCase):
    """照 `client/src/Api.cs` 的调用序列走一遍。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        d = Path(cls._tmp.name)
        cls._orig = (config.DB_PATH, config.USERS_FILE, config.STATIC_DIR)
        config.DB_PATH = d / 'roundtrip.db'
        config.USERS_FILE = d / 'users.json'
        config.STATIC_DIR = d / 'no-static'
        config.USERS_FILE.write_text(json.dumps({
            'secret': 'S' * 64,
            'users': [{'username': 'admin', 'role': 'admin',
                       'pwd_hash': security.make_hash('admin-pw')}],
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

    def tearDown(self) -> None:
        security._fail.clear()
        security._user_fail.clear()
        self.c.cookies.clear()

    def test_full_client_sequence(self) -> None:
        # ── 1. 面板侧生成配对码（会话）──
        r = self.c.post('/api/login', json={'username': 'admin', 'password': 'admin-pw'})
        self.assertEqual(r.status_code, 200, r.text)
        self.c.cookies.update(dict(r.cookies))
        r = self.c.post('/api/login-client/pairing')
        self.assertEqual(r.status_code, 200, r.text)
        code = r.json()['code']
        # 客户端用完就退出登录了——后面的请求都只带设备令牌。
        self.c.cookies.clear()

        # ── 2. 客户端拿码换设备令牌（`Api.PairWithCode`）──
        r = self.c.post('/api/login-client/pair',
                        json={'name': '我的笔记本', 'code': code})
        self.assertEqual(r.status_code, 200, r.text)
        token = r.json()['token']
        headers = {'Authorization': 'Bearer ' + token}

        # ── 3. 拉 manifest（`Api.Manifest`）──
        r = self.c.get('/api/login-client/manifest', headers=headers)
        self.assertEqual(r.status_code, 200, r.text)
        manifest = r.json()
        self.assertEqual(manifest['manifest_version'], 1)
        self.assertTrue(manifest['client']['min_version'])
        names = [p['name'] for p in manifest['platforms']]
        self.assertIn('trae', names)

        # ── 4. 起一次登录（`Api.StartLogin`）──
        r = self.c.post('/api/login-client/login/start',
                        json={'platform': 'trae', 'realm': 'cn', 'mode': 'qr'},
                        headers=headers)
        self.assertEqual(r.status_code, 200, r.text)
        started = r.json()
        self.assertTrue(started['login_id'])
        self.assertIn('url', started)
        # 回环回调的平台必须带 `callback_url`，客户端照它的端口监听。
        self.assertIn('callback_url', started)

        # ── 5. 轮询（`Api.Poll`，查询参数顺序与客户端一致）──
        r = self.c.get('/api/login-client/login/poll?platform=trae&login_id='
                       + started['login_id'], headers=headers)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn('status', r.json())

        # ── 6. 提交回调（`Api.SubmitCallback`，带 url 与 body 两个字段）──
        r = self.c.post('/api/login-client/login/'
                        + started['login_id'] + '/callback',
                        json={'platform': 'trae', 'url': 'http://127.0.0.1/x',
                              'body': ''},
                        headers=headers)
        # 回调内容不合法会让适配器报错，但**不能**是「路由不存在」或「鉴权失败」——
        # 那说明契约错位了。
        self.assertNotIn(r.status_code, (401, 404, 405), r.text)

    def test_manifest_has_everything_the_client_reads(self) -> None:
        """客户端会读的字段必须都在——少一个就是「界面上是空的」。"""
        r = self.c.post('/api/login', json={'username': 'admin', 'password': 'admin-pw'})
        self.c.cookies.update(dict(r.cookies))
        code = self.c.post('/api/login-client/pairing').json()['code']
        self.c.cookies.clear()
        token = self.c.post('/api/login-client/pair',
                            json={'name': 'n', 'code': code}).json()['token']

        r = self.c.get('/api/login-client/manifest',
                       headers={'Authorization': 'Bearer ' + token})
        self.assertEqual(r.status_code, 200, r.text)
        for item in r.json()['platforms']:
            for field in ('name', 'label', 'flows', 'realms', 'callback',
                          'supports_code', 'cookie_import', 'key_import'):
                with self.subTest(platform=item['name'], field=field):
                    self.assertIn(field, item)
            # `flows` 至少要有一个条目，且取值必须是客户端认识的形态。
            self.assertTrue(item['flows'])
            for flow in item['flows'].values():
                self.assertIn(flow, {
                    'client_loopback', 'server_relay', 'web_paste', 'device_code',
                    'qr', 'sms', 'cookie', 'key', 'unsupported',
                })

    def test_cancel_login_shape(self) -> None:
        """`Api.Cancel` 走的是 DELETE + `?platform=` 查询参数。"""
        r = self.c.post('/api/login', json={'username': 'admin', 'password': 'admin-pw'})
        self.c.cookies.update(dict(r.cookies))
        code = self.c.post('/api/login-client/pairing').json()['code']
        self.c.cookies.clear()
        token = self.c.post('/api/login-client/pair',
                            json={'name': 'n', 'code': code}).json()['token']
        headers = {'Authorization': 'Bearer ' + token}

        r = self.c.post('/api/login-client/login/start',
                        json={'platform': 'trae', 'realm': 'cn', 'mode': 'qr'},
                        headers=headers)
        login_id = r.json()['login_id']
        r = self.c.delete('/api/login-client/login/' + login_id + '?platform=trae',
                          headers=headers)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn('cancelled', r.json())


if __name__ == '__main__':
    unittest.main()
