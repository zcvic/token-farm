"""DevEco Code 网页登录：华为账号 OAuth + 本机回环回调。

协议（2026-10 由社区实现与官方客户端抓包确认，2026-12 按本机官方 CLI
1.3.1 核对；见 `docs/reference/deveco-ref.txt`）：

  1. 生成 16 字节随机 `secret`，在本机起一个临时 HTTP 服务：先试内核分配的
     空闲端口（官方 CLI 的 `listen(0)`），失败才回落到固定端口；
  2. 打开授权页
     `{base}/console/DevEcoIDE/apply?port=<port>&appid=1009&code=<secret>`；
  3. 华为账号登录完成后，浏览器带 `code` / `tempToken` / `siteId` / `quit`
     回调本机；
  4. 用 `tempToken` 调 `temptoken/check` 换 `jwtToken`，再调 `jwToken/check`
     拿 `accessToken` / `refreshToken` / `userId`；
  5. 落到本平台账号目录，浏览器跳回华为的 `loginSuccess` / `loginFailed` 页。

appid 1009 的回调同样是**表单 POST**（`code` / `tempToken` / `siteId` 都在请求体里，
地址栏不会出现参数），所以远程部署时粘贴地址栏链接并不能
兜底。面板内置登录中继（`relay.py`）：授权页及其依赖的华为静态资源经面板
反代，页面里写死的 `http://localhost:<port>/callback` 被改写成
`<面板>/cb/<port>/callback`，再由面板转发给本机回调服务。`direct_url` 仍
保留直连授权页，供本机调试 / 兼容旧调用方。

**客户端托管回调（`callback_port`）**：本地登录器在**用户本机**占一个端口、
把收到的表单原样交回面板时，服务端不绑任何端口——端口由客户端选、写进授权页
（`apply?port=<客户端端口>`），浏览器登录完成后直接 POST 到客户端。这条链路
不需要改写华为页面，因此比中继更稳；中继仍是「没装登录器 / 端口都占不到」时
的兜底。两条路的回调参数与状态机完全一样，`code` 一律按本次登录的 secret
做常量时间比较。
"""
from __future__ import annotations

import hmac
import logging
import secrets
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from ... import config
from ..base import PlatformError
from . import client, constants as C

logger = logging.getLogger('workbuddy.platforms.deveco')

LOGIN_TTL = 15 * 60
_KEEP_DONE = 600
# 同时挂着的登录会话上限。回调端口是内核分配的，不再受「官方只有 5 个端口」
# 约束；这里只是防止有人反复点「登录」把线程和监听 socket 堆起来。
_MAX_PENDING = 8
_MAX_CALLBACK_LEN = 16 * 1024
_LOOPBACK_HOSTS = {'127.0.0.1', 'localhost', '::1'}
_SUCCESS_PAGE = C.BASE_URL + C.LOGIN_SUCCESS_PATH
_FAILURE_PAGE = C.BASE_URL + C.LOGIN_FAILED_PATH

_sessions: dict[str, dict[str, Any]] = {}
_lock = threading.Lock()


def _now() -> float:
    return time.time()


def _prune(now: float) -> None:
    for key, sess in list(_sessions.items()):
        if now - float(sess.get('updated') or sess.get('created') or now) \
                > _KEEP_DONE:
            _sessions.pop(key, None)


def _close_server(session: dict[str, Any]) -> None:
    server = session.get('server')
    if server is None:
        return
    session['server'] = None
    try:
        server.shutdown()
        server.server_close()
    except Exception:  # noqa: BLE001 —— 关闭失败不该影响登录结果
        logger.debug('deveco login server close failed', exc_info=True)


def _expire(login_id: str) -> None:
    with _lock:
        session = _sessions.get(login_id)
        if not session or session.get('state') != 'pending':
            return
        session['state'] = 'expired'
        session['updated'] = _now()
    _close_server(session)


# ── 回调解析 ────────────────────────────────────────────────
def _query_params(query: str) -> dict[str, str]:
    return {key: (values[0] if values else '')
            for key, values in urllib.parse.parse_qs(
                query, keep_blank_values=True).items()}


def _code_ok(expected: object, code: object) -> bool:
    """常量时间比较回调 `code` 与本次登录的 secret。

    `code` 是本次登录的能力口令：普通字符串比较会按首个不同字符提前返回，
    理论上可以逐位试出来。两边都先编码成 bytes，非 ASCII 的伪造值也能比较。
    """
    left = str(expected or '')
    right = str(code or '').strip()
    if not left or not right:
        return False
    return hmac.compare_digest(left.encode('utf-8'), right.encode('utf-8'))


def parse_callback_url(text: str) -> dict[str, str]:
    """从用户粘贴的地址里取出回调参数（只做形状校验）。"""
    raw = str(text or '').strip()
    if not raw:
        raise PlatformError('请粘贴浏览器地址栏里的完整回调地址', status=400,
                            code='callback_required')
    if len(raw) > _MAX_CALLBACK_LEN:
        raise PlatformError('回调地址过长', status=400, code='callback_too_long')

    if '://' in raw:
        parts = urllib.parse.urlsplit(raw)
        host = str(parts.hostname or '').strip().lower()
        if host and host not in _LOOPBACK_HOSTS:
            raise PlatformError(
                '回调地址应来自 127.0.0.1（浏览器地址栏里的链接）',
                status=400, code='callback_host_invalid')
        query = parts.query or parts.fragment
    elif '?' in raw:
        before, _, query = raw.partition('?')
        authority = before.split('/', 1)[0]
        host = (authority.rsplit(':', 1)[0].strip('[]').lower()
                if ':' in authority else authority.strip('[]').lower())
        if host and host not in _LOOPBACK_HOSTS:
            raise PlatformError(
                '回调地址应来自 127.0.0.1（浏览器地址栏里的链接）',
                status=400, code='callback_host_invalid')
    elif '=' in raw:
        query = raw.lstrip('?')
    else:
        raise PlatformError('无法识别回调地址，请复制浏览器地址栏里的完整链接',
                            status=400, code='callback_invalid')

    params = _query_params(query)
    if not params:
        raise PlatformError('回调地址里没有参数，请复制包含 code 的完整链接',
                            status=400, code='callback_invalid')
    return params


def _is_real_name(value: object) -> bool:
    """上游把实名状态给成布尔 true 或字符串 "true"（两种都见过）。"""
    if isinstance(value, bool):
        return value
    return str(value or '').strip().lower() == 'true'


# ── 回调处理 ────────────────────────────────────────────────
def _finish(session: dict[str, Any]) -> dict:
    """回调参数 → 账号：tempToken 换 jwt，再校验 jwt 并导入。"""
    params = session.get('callback') or {}
    if not isinstance(params, dict):
        raise PlatformError('登录回调参数异常', status=400,
                            code='callback_invalid')
    quit_value = str(params.get('quit') or '').strip().lower()
    if quit_value in ('true', '1', 'quit', 'yes', 'access_denied'):
        raise PlatformError('用户在浏览器中取消了授权', status=400,
                            code='login_cancelled')
    site_id = str(params.get('siteId') or params.get('site_id') or '').strip()
    if site_id != '1':
        if site_id:
            raise PlatformError(f'不支持的 region（siteId={site_id}），目前只支持'
                                '中国区', status=400, code='login_region')
        raise PlatformError('回调缺少 siteId，请重新发起登录', status=400,
                            code='login_region')
    temp_token = str(params.get('tempToken') or params.get('temp_token')
                     or '').split('&', 1)[0].strip()
    if not temp_token:
        raise PlatformError('回调缺少 tempToken，请重新发起登录', status=400,
                            code='login_no_credential')

    jwt = client.exchange_temp_token(temp_token)
    info = client.check_jwt_sync(jwt)
    if not isinstance(info, dict):
        raise PlatformError('登录响应缺少 userInfo', status=502,
                            code='bad_upstream')

    national = str(info.get('nationalCode')
                   or info.get('national_code') or '').strip().upper()
    if national and national != 'CN':
        raise PlatformError(f'该华为账号所属地区为 {national}，DevEco Code '
                            '只支持中国大陆（CN）账号', status=403,
                            code='login_region')

    # 未实名时用 refresh=true 再问一次：jwToken/check 不带 refresh 可能返回
    # 签发 JWT 时的旧状态（用户刚完成实名时尤其明显，参考 magpie / 官方客户端）。
    if not _is_real_name(info.get('realName')):
        try:
            fresh = client.refresh_access_sync(jwt)
        except PlatformError:
            fresh = None
        if isinstance(fresh, dict):
            # 合并而不是替换：refresh 响应可能只带 token / 实名状态，丢掉
            # 第一次响应里的 userId / name 会让账号列表没有名字。
            info = {**info, **fresh}
    if not _is_real_name(info.get('realName')):
        raise PlatformError('该华为账号尚未完成实名认证，请先完成华为账号实名'
                            '认证后重新登录', status=403,
                            code='real_name_required')

    access = str(info.get('accessToken') or '').strip()
    claims = client.jwt_claims(jwt)
    user_id = str(info.get('userId') or claims.get('userId')
                  or claims.get('user_id') or '').strip()
    user_name = str(info.get('name') or info.get('userName')
                    or claims.get('userName') or claims.get('name')
                    or '').strip()
    payload: dict[str, Any] = {
        'jwtToken': jwt,
        'accessToken': access,
        'refreshToken': str(info.get('refreshToken') or '').strip(),
        'userId': user_id,
        'userName': user_name,
        # 面板展示名取 name / nickname；只写 userName 会让网页登录的账号在
        # 列表里没有名字（导入逻辑分别读这三个字段）。
        'name': user_name,
        'nickname': user_name,
        'source': 'web',
        'loginState': '正常',
    }
    from .. import registry  # noqa: PLC0415 —— 避免 adapter ↔ login 循环导入
    adapter = registry.get('deveco')
    if adapter is None:
        raise PlatformError('DevEco 平台未注册', status=500,
                            code='platform_missing')
    return adapter.import_account(payload)


_PAGE = ('<!doctype html><meta charset="utf-8"><title>{title}</title>'
         '<body style="font-family:system-ui,sans-serif;padding:48px;line-height:1.6">'
         '<h2>{title}</h2><p>{message}</p></body>')


def _page(title: str, message: str) -> bytes:
    return _PAGE.format(title=title, message=message).encode('utf-8')


def _handler_factory(login_id: str):
    class Handler(BaseHTTPRequestHandler):
        def _respond(self, status: int, title: str, message: str) -> None:
            body = _page(title, message)
            self.send_response(status)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Pragma', 'no-cache')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.end_headers()
            self.wfile.write(body)

        def _origin_allowed(self) -> bool:
            address = getattr(self.server, 'server_address', ('127.0.0.1', 0))
            port = int(address[1])
            host = str(self.headers.get('Host') or '').strip().lower()
            return host in {f'127.0.0.1:{port}', f'localhost:{port}',
                            f'[::1]:{port}'}

        def _collect(self, query: str) -> dict[str, str]:
            params = _query_params(query)
            if self.command in ('POST', 'PUT', 'PATCH'):
                try:
                    length = int(self.headers.get('Content-Length') or 0)
                except ValueError:
                    length = 0
                if length > 0:
                    raw = self.rfile.read(min(length, 64 * 1024)).decode(
                        'utf-8', errors='replace')
                    # 表单体覆盖 query 里的同名参数（官方回调只有表单体）。
                    params.update(_query_params(raw))
            return params

        def _handle(self, params: dict[str, str]) -> None:
            with _lock:
                session = _sessions.get(login_id)
                if session is None or session.get('state') != 'pending':
                    self._respond(409, '登录会话已失效',
                                  '请回到面板重新发起登录。')
                    return
                expected = str(session.get('secret') or '')
            code = str(params.get('code') or '').strip()
            if not _code_ok(expected, code):
                self._respond(400, '等待授权',
                              'code 不匹配，仍在等待本次登录的回调。')
                return
            with _lock:
                session = _sessions.get(login_id)
                if session is None or session.get('state') != 'pending':
                    self._respond(409, '登录会话已失效',
                                  '请回到面板重新发起登录。')
                    return
                session['callback'] = params
                session['updated'] = _now()
            quit_value = str(params.get('quit') or '').strip().lower()
            site_id = str(params.get('siteId') or '').strip()
            failed = (quit_value in ('true', '1', 'quit', 'yes', 'access_denied')
                      or not str(params.get('tempToken') or '').strip()
                      or site_id != '1')
            location = _FAILURE_PAGE if failed else _SUCCESS_PAGE
            self.send_response(302)
            self.send_header('Location', location)
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()

        def _callback_path(self) -> bool:
            path = urllib.parse.urlsplit(self.path).path
            if path == '/callback':
                return True
            self._respond(404, '页面不存在',
                          '该地址只接受 /callback 授权回调。')
            return False

        def do_GET(self) -> None:  # noqa: N802
            if not self._origin_allowed():
                self._respond(403, '拒绝访问', '该地址只接受本机授权回调。')
                return
            if not self._callback_path():
                return
            parts = urllib.parse.urlsplit(self.path)
            self._handle(self._collect(parts.query))

        def do_POST(self) -> None:  # noqa: N802
            if not self._origin_allowed():
                self._respond(403, '拒绝访问', '该地址只接受本机授权回调。')
                return
            if not self._callback_path():
                return
            self._handle(self._collect(''))

        def do_PUT(self) -> None:  # noqa: N802
            self.do_POST()

        def log_message(self, *args: object) -> None:  # noqa: D102
            pass

    return Handler


def _bind_server(login_id: str) -> tuple[ThreadingHTTPServer, int]:
    """绑本机回调端口：先让内核分配空闲端口，再回落固定端口。

    固定端口（10101 / 34567-34570）是 IDE 插件的习惯，本机装了两份客户端时
    很容易被占；官方 CLI 现在就是 `listen(0)`，端口写进授权 URL，谁都不冲突。
    """
    handler = _handler_factory(login_id)
    last: OSError | None = None
    for port in C.CALLBACK_PORTS:
        try:
            server = ThreadingHTTPServer(('127.0.0.1', int(port)), handler)
        except OSError as exc:
            last = exc
            continue
        server.daemon_threads = True
        return server, int(server.server_address[1])
    raise PlatformError(f'本机回调端口均不可用：{last}', status=503,
                        code='login_port_unavailable')


# ── 对外接口 ────────────────────────────────────────────────
def _client_port(value: object) -> int:
    """校验客户端申请的回调端口。

    1024 以下需要管理员权限，1280 / 4096 之类还会被系统保留；这里只放行
    常规高位端口，越界就明确报错，而不是让客户端在错误的端口上白等。
    """
    try:
        port = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise PlatformError('callback_port 必须是整数', status=400,
                            code='callback_port_invalid') from exc
    if port < 1024 or port > 65535:
        raise PlatformError('callback_port 必须在 1024–65535 之间', status=400,
                            code='callback_port_invalid')
    return port


def start(realm: str | None = None, *,
          callback_port: int | None = None) -> dict[str, Any]:
    """发起一次网页登录。

    返回 `{login_id, url, relay_url, expires_in}`；给 `callback_port` 时走
    「客户端托管回调」：服务端不绑端口，授权页直接指向客户端选的端口，
    浏览器把表单 POST 到**用户本机**，再由客户端把 `{url, body}` 交回
    `submit_callback`。
    """
    login_id = uuid.uuid4().hex
    secret = secrets.token_hex(16)
    relay_key = secrets.token_hex(16)
    client_hosted = callback_port is not None
    server: ThreadingHTTPServer | None = None
    if client_hosted:
        port = _client_port(callback_port)
    else:
        server, port = _bind_server(login_id)
    direct_url = client.login_url(port, secret)
    relay_url = (f'{config.BASE_PATH}/api/platforms/deveco/login/relay/'
                 f'{login_id}/entry?k={relay_key}')
    # 客户端托管时授权页直接指向本报本机端口（无需中继改写）；
    # 服务端托管时浏览器访问不到服务器的 127.0.0.1，只能走中继入口。
    url = direct_url if client_hosted else relay_url

    now = _now()
    with _lock:
        _prune(now)
        pending = sum(1 for item in _sessions.values()
                      if str(item.get('state') or '')
                      in ('pending', 'exchanging'))
        reject = pending >= _MAX_PENDING
        if not reject:
            _sessions[login_id] = {
                'id': login_id,
                'secret': secret,
                'relay_key': relay_key,
                'relay_cookies': [],
                'port': port,
                'state': 'pending',
                'error': '',
                'account': None,
                'callback': None,
                'server': server,
                'client_hosted': client_hosted,
                'created': now,
                'updated': now,
            }
    if reject:
        if server is not None:
            try:
                server.server_close()
            except Exception:  # noqa: BLE001
                logger.debug('deveco login server close failed', exc_info=True)
        raise PlatformError('同时进行的登录会话过多，请稍后重试',
                            status=429, code='too_many_sessions')

    if server is not None:
        threading.Thread(target=server.serve_forever,
                         name='deveco-login-server', daemon=True).start()
    timer = threading.Timer(LOGIN_TTL, _expire, args=(login_id,))
    timer.daemon = True
    timer.start()
    out = {'login_id': login_id, 'status': 'pending', 'url': url,
           'relay_url': relay_url, 'direct_url': direct_url,
           'expires_in': LOGIN_TTL, 'realm': 'cn',
           'client_hosted': client_hosted}
    if client_hosted:
        # 客户端要按这个地址在本机监听，并原样把「地址 + 表单体」交回来。
        out['callback_url'] = f'http://127.0.0.1:{port}/callback'
        out['callback_method'] = 'POST'
    return out


def poll(login_id: str) -> dict[str, Any]:
    """查询登录状态；收到回调后在**第一个**轮询里唯一地完成兑换。

    并发轮询（多标签页 / 前端重试）只能有一个把 pending 改成 exchanging；
    其它请求直接读 exchanging/success/error，避免同一 tempToken 被兑换两次，
    也避免后到的失败覆盖先到的成功。
    """
    key = str(login_id or '')
    snapshot: dict[str, Any] | None = None
    server = None
    with _lock:
        session = _sessions.get(key)
        if not session:
            raise PlatformError('登录会话不存在或已过期', status=404,
                                code='login_not_found')
        if str(session.get('state') or 'pending') == 'pending' \
                and session.get('callback'):
            session['state'] = 'exchanging'
            session['updated'] = _now()
            snapshot = dict(session)
            # 回调已收到，端口立即从会话摘掉；等兑换结束后统一关闭。
            server = session.pop('server', None)
            snapshot['server'] = None

    if snapshot is not None:
        try:
            account = _finish(snapshot)
        except PlatformError as exc:
            with _lock:
                current = _sessions.get(key)
                if current is not None and current.get('state') == 'exchanging':
                    current['state'] = 'error'
                    current['error'] = exc.message
                    current['updated'] = _now()
        except Exception as exc:  # noqa: BLE001 —— 登录线程不能把异常抛给调用方
            with _lock:
                current = _sessions.get(key)
                if current is not None and current.get('state') == 'exchanging':
                    current['state'] = 'error'
                    current['error'] = f'登录失败：{exc}'
                    current['updated'] = _now()
        else:
            with _lock:
                current = _sessions.get(key)
                if current is not None and current.get('state') == 'exchanging':
                    current['state'] = 'success'
                    current['account'] = account
                    current['error'] = ''
                    current['updated'] = _now()
        finally:
            if server is not None:
                _close_server({'server': server})

    with _lock:
        session = _sessions.get(key)
        if not session:
            raise PlatformError('登录会话不存在或已过期', status=404,
                                code='login_not_found')
        if str(session.get('state') or '') == 'pending' \
                and _now() - float(session.get('created') or 0) > LOGIN_TTL:
            session['state'] = 'expired'
            session['updated'] = _now()
        return {
            'login_id': key,
            'status': str(session.get('state') or 'pending'),
            'realm': 'cn',
            'account': session.get('account'),
            'message': str(session.get('error') or ''),
        }


def submit_callback(login_id: str, callback: str) -> dict[str, Any]:
    """远程部署的兜底：接收用户粘贴的回调地址并完成兑换。"""
    key = str(login_id or '')
    params = parse_callback_url(callback)
    with _lock:
        session = _sessions.get(key)
        if not session:
            raise PlatformError('登录会话不存在或已过期', status=404,
                                code='login_not_found')
        if str(session.get('state') or '') != 'pending':
            raise PlatformError('登录会话已结束，请重新发起登录', status=409,
                                code='login_finished')
        expected = str(session.get('secret') or '')
    code = str(params.get('code') or '').strip()
    if not _code_ok(expected, code):
        raise PlatformError('回调里的 code 与本次登录不匹配', status=400,
                            code='callback_invalid')
    with _lock:
        session = _sessions.get(key)
        if session is None or str(session.get('state') or '') != 'pending':
            raise PlatformError('登录会话已结束，请重新发起登录', status=409,
                                code='login_finished')
        session['callback'] = params
        session['updated'] = _now()
    return poll(key)


def cancel(login_id: str) -> bool:
    with _lock:
        session = _sessions.pop(str(login_id or ''), None)
    if session is None:
        return False
    _close_server(session)
    return True
