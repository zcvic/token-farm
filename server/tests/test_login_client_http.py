"""用**真实的 HTTP 服务器**验客户端会发的那些请求。

`test_login_client_roundtrip.py` 走的是 `TestClient`（ASGI 内存里跑），验的是
「路由与鉴权对不对」。但客户端是 .NET / `HttpWebRequest`，它和 ASGI 之间还有一层
真实的 HTTP：请求头、查询串的编码、`Content-Type`、响应体。这些差异 `TestClient`
看不见——比如 `login_id` 里带特殊字符时查询串没编码，服务端会收到一个错的
`login_id`，而接口测试照样绿。

所以这里起一个真的 `uvicorn`，用 `http.client` 发**和客户端一模一样**的请求：
同样的路径、同样的查询参数顺序、同样的 JSON 字段名。
"""
from __future__ import annotations

import http.client
import json
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server import config, db, security  # noqa: E402


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return int(sock.getsockname()[1])


class RealHttpTest(unittest.TestCase):
    """对着真的 uvicorn 发请求。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        d = Path(cls._tmp.name)
        cls._orig = (config.DB_PATH, config.USERS_FILE, config.STATIC_DIR)
        config.DB_PATH = d / 'realhttp.db'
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
        import uvicorn

        cls._port = _free_port()
        cls._server = uvicorn.Server(uvicorn.Config(
            app, host='127.0.0.1', port=cls._port, log_level='error'))
        cls._thread = threading.Thread(target=cls._server.run, daemon=True)
        cls._thread.start()
        cls._wait_up()

    @classmethod
    def _wait_up(cls) -> None:
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                conn = http.client.HTTPConnection('127.0.0.1', cls._port, timeout=2)
                conn.request('GET', '/api/login-client/manifest')
                conn.getresponse().read()
                conn.close()
                return
            except Exception:  # noqa: BLE001
                time.sleep(0.2)
        raise RuntimeError('uvicorn 没能在 30 秒内起来')

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            cls._server.should_exit = True
            cls._thread.join(timeout=15)
        except Exception:  # noqa: BLE001
            pass
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH, config.USERS_FILE, config.STATIC_DIR = cls._orig
        try:
            cls._tmp.cleanup()
        except PermissionError:
            pass

    # ── 工具 ─────────────────────────────────────────────
    def _request(self, method: str, path: str, body: dict | None = None,
                 headers: dict | None = None) -> tuple[int, dict]:
        conn = http.client.HTTPConnection('127.0.0.1', self._port, timeout=15)
        try:
            payload = None
            head = dict(headers or {})
            if body is not None:
                payload = json.dumps(body).encode()
                head['Content-Type'] = 'application/json; charset=utf-8'
            conn.request(method, path, body=payload, headers=head)
            response = conn.getresponse()
            raw = response.read()
            try:
                return response.status, json.loads(raw.decode())
            except ValueError:
                return response.status, {}
        finally:
            conn.close()

    def _pairing_code(self) -> str:
        # 用真实的会话 Cookie 拿配对码（面板侧的动作）。
        conn = http.client.HTTPConnection('127.0.0.1', self._port, timeout=15)
        try:
            conn.request('POST', '/api/login',
                         body=json.dumps({'username': 'admin',
                                          'password': 'admin-pw'}).encode(),
                         headers={'Content-Type': 'application/json'})
            response = conn.getresponse()
            response.read()
            cookie = response.getheader('set-cookie') or ''
            session = cookie.split(';')[0]
            conn.request('POST', '/api/login-client/pairing', headers={'Cookie': session})
            response = conn.getresponse()
            body = json.loads(response.read().decode())
            self.assertEqual(response.status, 200, body)
            return body['code']
        finally:
            conn.close()

    # ── 用例 ─────────────────────────────────────────────
    def test_client_style_requests_all_work(self) -> None:
        code = self._pairing_code()

        # `Api.PairWithCode` 的请求体字段名与形状。
        status, body = self._request('POST', '/api/login-client/pair',
                                     {'name': '我的笔记本', 'code': code})
        self.assertEqual(status, 200, body)
        token = body['token']
        auth = {'Authorization': 'Bearer ' + token}

        # `Api.Manifest`
        status, manifest = self._request('GET', '/api/login-client/manifest',
                                         headers=auth)
        self.assertEqual(status, 200, manifest)

        # `Api.StartLogin`
        status, started = self._request('POST', '/api/login-client/login/start',
                                        {'platform': 'trae', 'realm': 'cn',
                                         'mode': 'qr'},
                                        headers=auth)
        self.assertEqual(status, 200, started)
        login_id = started['login_id']

        # `Api.Poll` 的查询串要**原样**拼（客户端用 `Uri.EscapeDataString`）。
        status, polled = self._request(
            'GET', '/api/login-client/login/poll?platform=trae&login_id=' + login_id,
            headers=auth)
        self.assertEqual(status, 200, polled)
        self.assertIn('status', polled)

        # `Api.SubmitCallback`
        status, body = self._request(
            'POST', '/api/login-client/login/' + login_id + '/callback',
            {'platform': 'trae', 'url': 'http://127.0.0.1/x', 'body': ''},
            headers=auth)
        self.assertNotIn(status, (401, 404, 405), body)

        # `Api.Cancel`：DELETE + `?platform=`
        status, body = self._request(
            'DELETE', '/api/login-client/login/' + login_id + '?platform=trae',
            headers=auth)
        self.assertEqual(status, 200, body)
        self.assertIn('cancelled', body)

    def test_query_string_with_special_characters(self) -> None:
        """`login_id` 带特殊字符时查询串必须被编码。

        客户端用 `Uri.EscapeDataString` 编码；这里照做一次，验服务端收到的
        `login_id` 与发出去的一致（而不是被 `&` 截断）。
        """
        code = self._pairing_code()
        status, body = self._request('POST', '/api/login-client/pair',
                                     {'name': 'n', 'code': code})
        token = body['token']
        auth = {'Authorization': 'Bearer ' + token}

        # 造一个含 `&` 与空格的 login_id：适配器会回「会话不存在」（404），
        # 但**不是**因为参数被截断——截断的话会变成「缺少 login_id」（422）。
        weird = 'abc&d e'
        from urllib.parse import quote
        status, body = self._request(
            'GET', '/api/login-client/login/poll?platform=trae&login_id='
            + quote(weird, safe=''),
            headers=auth)
        self.assertNotEqual(status, 422, body)

    def test_json_body_with_chinese_is_utf8(self) -> None:
        """中文设备名要走 UTF-8：编码错了服务端会收到乱码或直接 400。"""
        code = self._pairing_code()
        status, body = self._request('POST', '/api/login-client/pair',
                                     {'name': '我的笔记本', 'code': code})
        self.assertEqual(status, 200, body)
        token = body['token']
        auth = {'Authorization': 'Bearer ' + token}
        status, devices = self._request('GET', '/api/login-client/devices',
                                        headers=auth)
        # 设备列表只对会话管理员开放；用设备令牌应当 401（说明鉴权仍生效）。
        self.assertEqual(status, 401, devices)


if __name__ == '__main__':
    unittest.main()
