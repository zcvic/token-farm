"""LobsterAI（网易有道龙虾）网页登录：有道账号 OAuth + 本机回环回调。

协议（2026-11 由 Magpie 插件 `BowlongRise/magpie-lobsterai-auth` 与
`zgumengyang/lobsterai2api` 交叉确认，详见 `docs/reference/lobsterai-ref.txt`）：

  1. 从 Overmind 查询登录页地址（失败回落 `https://lobsterai.youdao.com/portal#/login`）；
  2. 生成随机 `state`，在本机 `127.0.0.1` 的临时端口起 HTTP 服务，路径
     `/auth/callback`（只认 GET）；
  3. 打开 `appendLoginParams(loginBase, {source:'electron', redirect_uri, state})`；
  4. 登录完成后浏览器带 `code` / `state` 回调本机；校验 state（常量时间比较）后
     把 `code` 记到会话；
  5. 面板轮询 `poll()` 时唯一地调 `POST /api/auth/exchange` 换
     `accessToken + refreshToken`，落盘到本平台账号目录。

远程部署时本机回环不可达，`submit_callback()` 接收用户粘贴的回调地址 / 授权码，
走与 HTTP 回调相同的 `parse_callback_input`（state 校验）与单飞兑换路径。
"""
from __future__ import annotations

import hmac
import logging
import re
import secrets
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx

from ... import config
from .. import openai_gateway as gw
from ..base import PlatformError
from . import client, constants as C

logger = logging.getLogger('workbuddy.platforms.lobsterai')

LOGIN_TTL = 15 * 60
_KEEP_DONE = 600
_MAX_PENDING = 8
_MAX_CALLBACK_LEN = 16 * 1024
_LOGIN_URL_CACHE_SECONDS = 600
_LOOPBACK_HOSTS = {'127.0.0.1', 'localhost', '::1'}
_URL_SCHEME = re.compile(r'^[a-z][a-z0-9+.-]*://', re.I)

_sessions: dict[str, dict[str, Any]] = {}
_lock = threading.Lock()
_login_base_cache: dict[str, Any] = {'value': '', 'at': 0.0}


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
        logger.debug('lobsterai login server close failed', exc_info=True)


def _expire(login_id: str) -> None:
    with _lock:
        session = _sessions.get(login_id)
        if not session or session.get('status') != 'pending':
            return
        session['status'] = 'expired'
        session['updated'] = _now()
    _close_server(session)


# ── URL 参数拼接（对齐 Magpie appendLoginParams / appendCallbackReturnTo）──
def _params_of(query: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in urllib.parse.parse_qsl(
            str(query or '').lstrip('?'), keep_blank_values=True):
        out[str(key)] = str(value)
    return out


def _encode_params(params: dict[str, str]) -> str:
    return urllib.parse.urlencode(
        [(str(key), str(value)) for key, value in params.items()])


def append_login_params(base_url: str, params: dict[str, str]) -> str:
    """与 Magpie `appendLoginParams` 一致：有 hash 时参数写进 hash query。"""
    parts = urllib.parse.urlsplit(str(base_url or ''))
    if parts.fragment:
        hash_path, sep, hash_query = str(parts.fragment).partition('?')
        merged = _params_of(hash_query)
        for key, value in params.items():
            merged[str(key)] = str(value)
        next_query = _encode_params(merged)
        fragment = f'{hash_path}?{next_query}' if next_query else hash_path
        return urllib.parse.urlunsplit(
            (parts.scheme, parts.netloc, parts.path, parts.query, fragment))
    merged = _params_of(parts.query)
    for key, value in params.items():
        merged[str(key)] = str(value)
    next_query = _encode_params(merged)
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path, next_query, parts.fragment))


def append_callback_return_to(redirect_uri: str, return_to: str) -> str:
    """给回环地址的普通 query 写（覆盖）`return_to`。"""
    return append_login_params(str(redirect_uri or ''),
                               {'return_to': str(return_to or '')})


# ── 登录页地址查询 ────────────────────────────────────────────
def _fetch_login_url_raw() -> dict | None:
    kwargs: dict[str, Any] = {'timeout': 3.0, 'trust_env': False}
    selected = config.effective_http_proxy()
    if selected:
        kwargs['proxy'] = selected
    try:
        with httpx.Client(**kwargs) as http:
            response = http.get(C.LOGIN_URL_LOOKUP,
                                headers={'Accept': 'application/json',
                                         'User-Agent': C.CLIENT_UA})
    except Exception:  # noqa: BLE001 —— 查询失败一律回落
        return None
    if response.status_code != 200:
        return None
    payload = gw.json_or_none(response)
    return payload if isinstance(payload, dict) else None


def fetch_login_base_url() -> str:
    """查登录页地址（缓存 600 秒）；失败 / 非 https 回落内置地址。"""
    now = _now()
    cached = str(_login_base_cache.get('value') or '')
    if cached and now - float(_login_base_cache.get('at') or 0.0) \
            < _LOGIN_URL_CACHE_SECONDS:
        return cached
    payload = _fetch_login_url_raw()
    if isinstance(payload, dict) and payload.get('code') in (0, '0'):
        data = payload.get('data') if isinstance(payload.get('data'), dict) else {}
        value = str(data.get('value') or '').strip()
        if value.startswith('https://'):
            _login_base_cache['value'] = value
            _login_base_cache['at'] = now
            return value
    return C.LOGIN_FALLBACK_URL


def build_login_url(login_base: str, redirect_uri: str, state: str) -> str:
    return_to = append_login_params(login_base, {
        'source': 'electron', 'electronLogin': 'success'})
    redirect_with_return = append_callback_return_to(redirect_uri, return_to)
    return append_login_params(login_base, {
        'source': 'electron',
        'redirect_uri': redirect_with_return,
        'state': state,
    })


# ── 回调解析 ────────────────────────────────────────────────
def _strip_quotes(value: object) -> str:
    text = str(value or '').strip()
    if len(text) >= 2 and text[:1] in ('"', "'") and text[-1] == text[:1]:
        return text[1:-1].strip()
    return text


def _query_params(query: str) -> dict[str, str]:
    return {key: (values[0] if values else '')
            for key, values in urllib.parse.parse_qs(
                str(query or '').lstrip('?'),
                keep_blank_values=True).items()}


def _params_from_url(url: str) -> dict[str, str]:
    parts = urllib.parse.urlsplit(url)
    params = _query_params(parts.query)
    fragment = str(parts.fragment or '')
    if '?' in fragment:
        hash_query = fragment.partition('?')[2]
        for key, value in _query_params(hash_query).items():
            if key not in params:
                params[key] = value
    return params


def parse_callback_input(raw: object,
                         expected_state: object = '') -> str:
    """用户粘贴的回调地址 / 查询串 / 裸授权码 → `code`（带 state 校验）。"""
    text = _strip_quotes(raw)
    if not text:
        raise PlatformError('请粘贴登录跳转后的回调地址或授权码',
                            status=400, code='callback_required')
    if len(text) > _MAX_CALLBACK_LEN:
        raise PlatformError('回调地址过长', status=400,
                            code='callback_too_long')
    expected = str(expected_state or '').strip()

    if _URL_SCHEME.match(text):
        try:
            params = _params_from_url(text)
        except Exception as exc:  # noqa: BLE001
            raise PlatformError(
                '回调地址格式无效，请复制浏览器地址栏的完整链接',
                status=400, code='callback_invalid') from exc
        code = str(params.get('code') or '').strip()
        returned = str(params.get('state') or '').strip()
        if not code:
            if 'redirect_uri' in params:
                raise PlatformError(
                    '你粘贴的是登录页链接，请先在浏览器完成登录，再复制'
                    '跳转后的回调地址', status=400, code='callback_login_page')
            raise PlatformError(
                '回调地址缺少授权码（code），请确认已复制登录跳转后的完整地址',
                status=400, code='callback_no_code')
        if expected and returned != expected:
            raise PlatformError('LobsterAI 登录回调 state 不匹配，请重新登录',
                                status=400, code='callback_state_mismatch')
        return code

    if text.startswith('?') or re.compile(r'(?:^|&)code=').search(text):
        params = _query_params(text[1:] if text.startswith('?') else text)
        code = str(params.get('code') or '').strip()
        returned = str(params.get('state') or '').strip()
        if not code:
            raise PlatformError('回调参数缺少授权码（code），请重新复制',
                                status=400, code='callback_no_code')
        if expected and returned and returned != expected:
            raise PlatformError('LobsterAI 登录回调 state 不匹配，请重新登录',
                                status=400, code='callback_state_mismatch')
        return code

    if re.compile(r'\s').search(text):
        raise PlatformError('无法识别输入内容，请粘贴完整的回调地址或授权码',
                            status=400, code='callback_invalid')
    # 裸授权码：没有 state 可校验，交给上游兑换判真伪。
    return text


def _state_ok(expected: object, returned: object) -> bool:
    left = str(expected or '')
    right = str(returned or '').strip()
    if not left or not right:
        return False
    return hmac.compare_digest(left.encode('utf-8'), right.encode('utf-8'))


# ── 回环 HTTP 回调服务 ────────────────────────────────────────
def _page(title: str, message: str) -> bytes:
    return ('<!doctype html><meta charset="utf-8"><title>{title}</title>'
            '<body style="font-family:system-ui,sans-serif;padding:48px;'
            'line-height:1.6"><h2>{title}</h2><p>{message}</p></body>').format(
        title=title, message=message).encode('utf-8')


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

        def _set_error(self, message: str) -> None:
            with _lock:
                session = _sessions.get(login_id)
                if session is not None and session.get('status') == 'pending':
                    session['status'] = 'error'
                    session['error'] = message
                    session['updated'] = _now()

        def _handle(self, params: dict[str, str]) -> None:
            with _lock:
                session = _sessions.get(login_id)
                if session is None or session.get('status') != 'pending':
                    self._respond(409, '登录会话已失效',
                                  '请回到面板重新发起登录。')
                    return
                expected_state = str(session.get('state') or '')
            code = str(params.get('code') or '').strip()
            if not code:
                # 缺 code 多半是浏览器 / 用户操作问题，会话保持 pending：
                # 重新登录一次就能继续，不必回面板重发起。
                message = '登录回调缺少授权码，请重新登录。'
                self._respond(400, '登录失败', message)
                return
            returned_state = str(params.get('state') or '').strip()
            if not _state_ok(expected_state, returned_state):
                # state 不匹配是安全失败：这次会话作废，必须重新发起登录。
                message = '登录状态校验失败，请重新登录。'
                self._set_error(message)
                self._respond(400, '登录失败', message)
                return
            with _lock:
                session = _sessions.get(login_id)
                if session is None or session.get('status') != 'pending':
                    self._respond(409, '登录会话已失效',
                                  '请回到面板重新发起登录。')
                    return
                session['code'] = code
                session['updated'] = _now()
            self._respond(200, '登录已完成',
                          '登录已完成，可以关闭此页面并返回面板。')

        def do_GET(self) -> None:  # noqa: N802
            if not self._origin_allowed():
                self._respond(403, '拒绝访问', '该地址只接受本机授权回调。')
                return
            parts = urllib.parse.urlsplit(self.path)
            if parts.path != C.CALLBACK_PATH:
                self.send_response(404)
                body = 'Not found'.encode('utf-8')
                self.send_header('Content-Type',
                                 'text/plain; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                self.wfile.write(body)
                return
            self._handle(_query_params(parts.query))

        def _not_allowed(self) -> None:
            self._respond(405, '不支持的请求',
                          '登录回调只接受 GET 请求。')

        def do_POST(self) -> None:  # noqa: N802
            self._not_allowed()

        def do_PUT(self) -> None:  # noqa: N802
            self._not_allowed()

        def do_PATCH(self) -> None:  # noqa: N802
            self._not_allowed()

        def do_DELETE(self) -> None:  # noqa: N802
            self._not_allowed()

        def log_message(self, *args: object) -> None:  # noqa: D102
            pass

    return Handler


def _bind_server(login_id: str) -> tuple[ThreadingHTTPServer, int]:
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


# ── 兑换 / 落盘 ────────────────────────────────────────────────
def _finish(session: dict[str, Any]) -> dict:
    code = str(session.get('code') or '').strip()
    if not code:
        raise PlatformError('登录回调缺少授权码，请重新登录', status=400,
                            code='callback_no_code')
    info = client.exchange_code_sync(code, timeout=C.LOGIN_TIMEOUT)
    meta = client._account_of(info)
    user = info.get('user') if isinstance(info.get('user'), dict) else {}
    user_id = str(meta.get('user_id') or meta.get('uid') or '').strip()
    nick = str(meta.get('nickname') or '').strip()
    name = str(meta.get('name') or nick).strip()
    payload: dict[str, Any] = {
        'accessToken': str(info.get('access') or '').strip(),
        'refreshToken': str(info.get('refresh') or '').strip(),
        'userId': user_id,
        'email': str(meta.get('email') or '').strip(),
        'nickname': nick,
        'name': name,
        'enterpriseId': str(meta.get('enterprise_id') or '').strip(),
        'accountMode': str(meta.get('account_mode') or '').strip(),
        'enterpriseName': str(meta.get('enterprise_name') or '').strip(),
        'quota': info.get('quota') if isinstance(info.get('quota'), dict) else {},
        'source': 'web',
        'loginState': '正常',
    }
    if not payload['accessToken'] or not payload['refreshToken']:
        raise PlatformError('LobsterAI 登录响应缺少 accessToken / refreshToken',
                            status=502, code='bad_upstream')
    from .. import registry  # noqa: PLC0415 —— 避免 adapter ↔ login 循环导入
    adapter = registry.get('lobsterai')
    if adapter is None:
        raise PlatformError('LobsterAI 平台未注册', status=500,
                            code='platform_missing')
    return adapter.import_account(payload)


# ── 对外接口 ────────────────────────────────────────────────
def _client_port(value: object) -> int:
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
    """发起一次网页登录，返回 `{login_id, url, expires_in, realm, ...}`。"""
    login_id = uuid.uuid4().hex
    state = secrets.token_urlsafe(24)
    client_hosted = callback_port is not None
    server: ThreadingHTTPServer | None = None
    if client_hosted:
        port = _client_port(callback_port)
    else:
        server, port = _bind_server(login_id)
    redirect_uri = (f'http://{C.CALLBACK_HOST}:{port}{C.CALLBACK_PATH}')
    login_base = fetch_login_base_url()
    url = build_login_url(login_base, redirect_uri, state)

    now = _now()
    with _lock:
        _prune(now)
        pending = sum(1 for item in _sessions.values()
                      if str(item.get('status') or '')
                      in ('pending', 'exchanging'))
        reject = pending >= _MAX_PENDING
        if not reject:
            _sessions[login_id] = {
                'id': login_id,
                'state': state,
                'port': port,
                'status': 'pending',
                'error': '',
                'account': None,
                'code': '',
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
                logger.debug('lobsterai login server close failed', exc_info=True)
        raise PlatformError('同时进行的登录会话过多，请稍后重试',
                            status=429, code='too_many_sessions')

    if server is not None:
        threading.Thread(target=server.serve_forever,
                         name='lobsterai-login-server', daemon=True).start()
    timer = threading.Timer(LOGIN_TTL, _expire, args=(login_id,))
    timer.daemon = True
    timer.start()
    out: dict[str, Any] = {
        'login_id': login_id, 'status': 'pending', 'url': url,
        'expires_in': LOGIN_TTL, 'realm': 'cn',
        'client_hosted': client_hosted,
        # 与 Trae / Accio 同一口径：服务端的回环收不到**远程**浏览器的回调，
        # 客户端照这个地址在用户本机监听并把原始回调交回来；同机部署时服务端
        # 自己也在这个端口上等，两条路都通。
        'callback_url': (f'http://{C.CALLBACK_HOST}:{port}{C.CALLBACK_PATH}'),
        'callback_method': 'GET',
    }
    return out


def poll(login_id: str) -> dict[str, Any]:
    """查询登录状态；收到回调后在**第一个**轮询里唯一地完成兑换。"""
    key = str(login_id or '')
    snapshot: dict[str, Any] | None = None
    server = None
    with _lock:
        session = _sessions.get(key)
        if not session:
            raise PlatformError('登录会话不存在或已过期', status=404,
                                code='login_not_found')
        if str(session.get('status') or 'pending') == 'pending' \
                and session.get('code'):
            session['status'] = 'exchanging'
            session['updated'] = _now()
            snapshot = dict(session)
            server = session.pop('server', None)
            snapshot['server'] = None

    if snapshot is not None:
        try:
            account = _finish(snapshot)
        except PlatformError as exc:
            with _lock:
                current = _sessions.get(key)
                if current is not None and current.get('status') == 'exchanging':
                    current['status'] = 'error'
                    current['error'] = exc.message
                    current['updated'] = _now()
        except Exception as exc:  # noqa: BLE001 —— 不能把异常抛给轮询方
            with _lock:
                current = _sessions.get(key)
                if current is not None and current.get('status') == 'exchanging':
                    current['status'] = 'error'
                    current['error'] = f'登录失败：{exc}'
                    current['updated'] = _now()
        else:
            with _lock:
                current = _sessions.get(key)
                if current is not None and current.get('status') == 'exchanging':
                    current['status'] = 'success'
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
        if str(session.get('status') or '') == 'pending' \
                and _now() - float(session.get('created') or 0) > LOGIN_TTL:
            session['status'] = 'expired'
            session['updated'] = _now()
        return {
            'login_id': key,
            'status': str(session.get('status') or 'pending'),
            'realm': 'cn',
            'account': session.get('account'),
            'message': str(session.get('error') or ''),
        }


def submit_callback(login_id: str, callback: str) -> dict[str, Any]:
    """远程部署兜底：接收用户粘贴的回调地址 / 授权码并完成兑换。"""
    key = str(login_id or '')
    with _lock:
        session = _sessions.get(key)
        if not session:
            raise PlatformError('登录会话不存在或已过期', status=404,
                                code='login_not_found')
        if str(session.get('status') or '') != 'pending':
            raise PlatformError('登录会话已结束，请重新发起登录', status=409,
                                code='login_finished')
        expected = str(session.get('state') or '')
    code = parse_callback_input(callback, expected)
    with _lock:
        session = _sessions.get(key)
        if session is None or str(session.get('status') or '') != 'pending':
            raise PlatformError('登录会话已结束，请重新发起登录', status=409,
                                code='login_finished')
        session['code'] = code
        session['updated'] = _now()
    return poll(key)


def cancel(login_id: str) -> bool:
    with _lock:
        session = _sessions.pop(str(login_id or ''), None)
    if session is None:
        return False
    _close_server(session)
    return True
