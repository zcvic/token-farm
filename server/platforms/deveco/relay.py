"""DevEco Code 登录中继：把华为授权页反代到面板同源路径下。

官方 authorize 页（appid 1009 / 1008 同一个入口）由浏览器直接访问
`cn.devecostudio.huawei.com` 与 `id1.cloud.huawei.com`，登录完成后再让页面里的
表单 POST 到 `http://localhost:<port>/callback`。远程部署时浏览器访问不到服务器
上的 127.0.0.1，表单体里也没有可粘贴的地址栏参数，所以仅靠「粘贴回调链接」
无法完成登录。

这里的做法与 `misakano7545/deveco2api-panel/internal/relay/relay.go` 一致：

  · 授权入口经面板跳转到上游 `/authrouter/forward?redirect_url=<apply>`；
  · 上游授权页用到的华为域名统一反代到面板根路径（`/console/`、
    `/authrouter/`、`/CAS/` 等），并按登录会话维护独立的 Cookie Jar；
  · HTML / JS / JSON / CSS 里的华为绝对地址改写为面板同源地址，剥掉
    上游 CSP / integrity；`http://localhost:<port>/callback` 改写为
    `<面板>/cb/<port>/callback`；
  · 回调请求由中继转发给本进程 127.0.0.1 上的临时回调服务，再按原有状态机
    兑换 token、落盘账号。

每次登录使用独立的 `relay_key`（随机 32 位 hex）作为能力口令：入口 URL 带
`?k=`，校验通过后写入 HttpOnly Cookie，后续代理 / 回调请求凭 Cookie 找到
对应登录会话，避免多个登录会话互相串 Cookie，也避免未授权者把中继当开放
代理使用。
"""
from __future__ import annotations

import html
import json
import re
import time
import urllib.parse
from datetime import timezone
from email.utils import parsedate_to_datetime
from http.cookies import CookieError, SimpleCookie
from typing import Any

import httpx
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from ... import config
from . import constants as C, login as loginmod

HOST_ID1 = 'id1.cloud.huawei.com'
HOST_OAUTH = 'oauth-login.cloud.huawei.com'
HOST_OAUTH1 = 'oauth-login1.cloud.huawei.com'
HOST_DEVECO = 'cn.devecostudio.huawei.com'

# 前缀顺序有意义：更长的前缀（/oauth2/v3/loginCallback）必须排在 /oauth2/ 前。
PREFIX_ROUTES: tuple[tuple[str, str], ...] = (
    ('/CAS/', 'https://' + HOST_ID1),
    ('/DimensionalCode/', 'https://' + HOST_ID1),
    ('/IDMW/', 'https://' + HOST_ID1),
    ('/cch5/', 'https://' + HOST_ID1),
    ('/uniportal/', 'https://' + HOST_ID1),
    ('/remoteLogin', 'https://' + HOST_ID1),
    ('/AMW/', 'https://' + HOST_ID1),
    ('/oauth2/v3/loginCallback', 'https://' + HOST_OAUTH1),
    ('/oauth2/', 'https://' + HOST_OAUTH),
    ('/static_rss_vue3/', 'https://' + HOST_OAUTH),
    # 授权页旧版兜底页（js-index.html）与它引用的脚本；两者在 oauth 与
    # oauth1 上内容一致，统一走 oauth。
    ('/static_html/', 'https://' + HOST_OAUTH),
    ('/static_rss_js/', 'https://' + HOST_OAUTH),
    # jsAnalysis 的埋点上报 /ui/reportData：失败不影响登录，但反代掉可以
    # 避免浏览器控制台报错、也避免请求落到面板 SPA 上。
    ('/ui/', 'https://' + HOST_OAUTH),
    ('/authrouter/', 'https://' + HOST_DEVECO),
    ('/console/', 'https://' + HOST_DEVECO),
    ('/devspaceapi/', 'https://' + HOST_DEVECO),
)

RELAY_COOKIE = 'deveco_relay'
CALLBACK_COOKIE_PATH = '/'

_HOSTS = (HOST_ID1, HOST_OAUTH, HOST_OAUTH1, HOST_DEVECO)
_HOST_ALT = '|'.join(re.escape(host) for host in _HOSTS)
_HOST_URL_RE = re.compile(
    r'^(?:(?:https?:)?//(?:' + _HOST_ALT + r')(?::\d{1,5})?)(/.*)?$',
    re.IGNORECASE)
_ATTR_RE = re.compile(
    r'''(?i)(\b(?:href|src|action|formaction|data-src|data-href|poster)\s*=\s*)'''
    r'''(?:"([^"]*)"|'([^']*)')''')
_INTEGRITY_RE = re.compile(
    r'''(?i)\s+integrity\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)''')
_META_CSP_RE = re.compile(
    r'''(?i)<meta[^>]*http-equiv\s*=\s*["']?Content-Security-Policy["']?[^>]*>''')
_JS_HOST_RE = re.compile(
    r'(?i)https?:(?://|\\/\\/|\\\\/\\\\/)(?:' + _HOST_ALT + r')(?::\d{1,5})?')

_DROP_REQUEST_HEADERS = {
    'host', 'cookie', 'content-length', 'accept-encoding', 'referer', 'origin',
    'connection', 'accept-charset', 'transfer-encoding', 'keep-alive',
    'upgrade', 'proxy-authorization', 'proxy-connection', 'te', 'trailer',
}
_DROP_RESPONSE_HEADERS = {
    'content-security-policy', 'content-security-policy-report-only',
    'strict-transport-security', 'x-frame-options', 'expect-ct', 'report-to',
    'nel', 'set-cookie', 'set-cookie2', 'content-length', 'content-encoding',
    'transfer-encoding', 'connection', 'keep-alive', 'etag', 'content-md5',
    'digest',
}
_RELAY_CSP = (
    "default-src 'self' 'unsafe-inline' 'unsafe-eval' data: blob: https:; "
    "script-src 'self' 'unsafe-inline' 'unsafe-eval' https:; "
    "style-src 'self' 'unsafe-inline' https:; "
    "img-src 'self' data: blob: https:; font-src 'self' data: https:; "
    "connect-src 'self' https:; frame-src 'self' https:; "
    "form-action 'self'; base-uri 'self'; frame-ancestors 'self'"
)


def route_for(path: str) -> str:
    """按路径前缀路由到上游主机（与 Go relay 的 prefixRoutes 一致）。"""
    for prefix, base in PREFIX_ROUTES:
        if path.startswith(prefix):
            return base
    return ''


def apply_url(port: int, secret: str) -> str:
    """授权页地址；appid / 路径与 `client.login_url` 共用常量，别各写一份。"""
    code = urllib.parse.quote(str(secret), safe='')
    return (f'{C.BASE_URL}{C.AUTH_APPLY_PATH}'
            f'?port={int(port)}&appid={C.APP_ID}&code={code}')


def _with_base(path: str, base_path: str) -> str:
    if not base_path:
        return path or '/'
    if not path:
        path = '/'
    if path == base_path or path.startswith(base_path + '/'):
        return path
    return base_path + path


def rewrite_url(value: str, base_path: str = '') -> str:
    """把上游绝对地址改写成面板同源相对地址；其它地址原样返回。"""
    text = str(value or '').strip()
    match = _HOST_URL_RE.match(text)
    if match is None:
        return value
    return _with_base(match.group(1) or '/', base_path)


def rewrite_html(text: str, base_path: str = '') -> str:
    """改写 HTML 里指向华为域名的属性，剥掉 integrity 与 meta CSP。"""

    def _attr(match: re.Match[str]) -> str:
        attr = match.group(1)
        if match.group(2) is not None:
            value, quote = match.group(2), '"'
        else:
            value, quote = match.group(3), "'"
        new = rewrite_url(value, base_path)
        if new == value and base_path and value.startswith('/') \
                and not value.startswith('//'):
            new = _with_base(value, base_path)
        if new == value:
            return match.group(0)
        return f'{attr}{quote}{new}{quote}'

    out = _ATTR_RE.sub(_attr, text)
    out = _INTEGRITY_RE.sub('', out)
    out = _META_CSP_RE.sub('', out)
    return out


def rewrite_text_body(text: str, origin: str, base_path: str = '') -> str:
    """改写 JS / JSON / CSS 里的 localhost 回调与华为绝对地址。"""
    relay_base = origin.rstrip('/')
    if base_path:
        relay_base += base_path.rstrip('/')
    out = text
    # 官方页面用 http://localhost:<port>/callback；顺便兼容 https 与 JS
    # 字符串里的转义写法（http:\/\/localhost:、http:\\/\\/localhost:）。
    for scheme in ('http://', 'https://', 'http:\\/\\/', 'https:\\/\\/',
                   'http:\\\\/\\\\/', 'https:\\\\/\\\\/'):
        out = out.replace(scheme + 'localhost:', relay_base + '/cb/')
        out = out.replace(scheme + '127.0.0.1:', relay_base + '/cb/')
    out = _JS_HOST_RE.sub(relay_base, out)
    return out


def rewrite_location(location: str, base_path: str = '') -> str:
    if not location:
        return location
    rewritten = rewrite_url(location, base_path)
    if rewritten != location:
        return rewritten
    if base_path and location.startswith('/') and not location.startswith('//'):
        return _with_base(location, base_path)
    return location


# ── 会话 / Cookie Jar ───────────────────────────────────────
def session_cookie_value(login_id: str, relay_key: str) -> str:
    return f'{login_id}:{relay_key}'


def _authorize_cookie(value: str) -> dict[str, Any] | None:
    raw = str(value or '').strip()
    if ':' not in raw:
        return None
    login_id, relay_key = raw.split(':', 1)
    return authorize_login(login_id, relay_key)


def authorize_login(login_id: str, relay_key: str) -> dict[str, Any] | None:
    """按 login_id + relay_key 找到有效会话（常量时间比较）。"""
    import hmac
    key = str(relay_key or '').strip()
    with loginmod._lock:
        session = loginmod._sessions.get(str(login_id or ''))
        if not session:
            return None
        expected = str(session.get('relay_key') or '')
        if not expected or not key:
            return None
        try:
            valid = hmac.compare_digest(expected, key)
        except TypeError:  # 非 ASCII 的伪造口令：不可比较，直接拒绝
            return None
        if not valid:
            return None
        return session


def session_from_request(request: Request) -> dict[str, Any] | None:
    return _authorize_cookie(request.cookies.get(RELAY_COOKIE, ''))


def _domain_match(host: str, cookie_domain: str) -> bool:
    host = str(host or '').lower()
    cd = str(cookie_domain or '').lower()
    if cd.startswith('.'):
        bare = cd[1:]
        return host == bare or host.endswith('.' + bare)
    return host == cd


def _jar_header(cookies: list[dict[str, Any]], host: str, path: str) -> str:
    now = time.time()
    parts = []
    for item in cookies:
        if float(item.get('expires') or 0) and float(item['expires']) <= now:
            continue
        if _domain_match(host, item.get('domain') or '') \
                and str(path or '/').startswith(str(item.get('path') or '/')):
            parts.append(f"{item['name']}={item['value']}")
    return '; '.join(parts)


def _parse_cookie_header(header: str, request_host: str) -> list[dict[str, Any]]:
    jar = SimpleCookie()
    try:
        jar.load(header)
    except CookieError:
        return []
    out: list[dict[str, Any]] = []
    now = time.time()
    for name, morsel in jar.items():
        if not name:
            continue
        domain = str(morsel.get('domain') or '').strip().lower()
        if domain:
            domain = '.' + domain.lstrip('.')
        else:
            domain = request_host.lower()
        path = str(morsel.get('path') or '/') or '/'
        expires = 0.0
        delete = False
        max_age = str(morsel.get('max-age') or '').strip()
        if max_age:
            try:
                seconds = float(max_age)
            except (TypeError, ValueError):
                seconds = 0.0
            if seconds <= 0:
                # RFC 6265：Max-Age <= 0 就是删除，别依赖时间戳比较。
                delete = True
            else:
                expires = now + seconds
        elif morsel.get('expires'):
            try:
                dt = parsedate_to_datetime(str(morsel['expires']))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                expires = dt.timestamp()
            except (TypeError, ValueError, OverflowError):
                expires = 0.0
        out.append({
            'name': name,
            'value': morsel.value,
            'domain': domain,
            'path': path,
            'secure': bool(morsel.get('secure')),
            'httponly': bool(morsel.get('httponly')),
            'expires': expires,
            'delete': delete,
        })
    return out


def update_jar(session: dict[str, Any], request_host: str,
               set_cookie_headers: list[str]) -> None:
    now = time.time()
    parsed: list[dict[str, Any]] = []
    for header in set_cookie_headers:
        for item in _parse_cookie_header(header, request_host):
            if item.get('delete') or (
                    item.get('expires') and float(item['expires']) <= now):
                parsed.append({**item, 'remove': True})
            else:
                parsed.append(item)
    if not parsed:
        return
    with loginmod._lock:
        current = [dict(c) for c in (session.get('relay_cookies') or [])]
        for item in parsed:
            kept = [
                c for c in current
                if not (
                    c.get('name') == item['name']
                    and c.get('domain') == item['domain']
                    and c.get('path') == item['path']
                )
            ]
            if item.get('remove'):
                current = kept
            else:
                kept.append({
                    'name': item['name'], 'value': item['value'],
                    'domain': item['domain'], 'path': item['path'],
                    'secure': bool(item.get('secure')),
                    'httponly': bool(item.get('httponly')),
                    'expires': float(item.get('expires') or 0),
                })
                current = kept
        session['relay_cookies'] = current
        session['updated'] = now


# ── 外部请求辅助 ────────────────────────────────────────────
def request_origin(request: Request) -> str:
    scheme = (request.headers.get('x-forwarded-proto') or '').split(',')[0].strip()
    if not scheme:
        scheme = request.url.scheme or 'http'
    host = (request.headers.get('x-forwarded-host') or '').split(',')[0].strip()
    if not host:
        host = request.headers.get('host') or request.url.netloc or '127.0.0.1'
    host = host.strip().replace('\r', '').replace('\n', '')
    return f'{scheme}://{host}'


def _strip_base_path(path: str) -> str:
    base = config.BASE_PATH
    if base and (path == base or path.startswith(base + '/')):
        return path[len(base):] or '/'
    return path


def _build_upstream_headers(request: Request, session: dict[str, Any],
                            host: str, path: str) -> dict[str, str]:
    headers: dict[str, str] = {}
    for key, value in request.headers.items():
        lk = key.lower()
        if lk in _DROP_REQUEST_HEADERS:
            continue
        headers[key] = value
    headers['Host'] = host
    headers['Accept-Encoding'] = 'identity'
    with loginmod._lock:
        cookies = [dict(c) for c in (session.get('relay_cookies') or [])]
    cookie_header = _jar_header(cookies, host, path)
    if cookie_header:
        headers['Cookie'] = cookie_header

    referer = request.headers.get('referer') or ''
    if referer:
        try:
            parts = urllib.parse.urlsplit(referer)
            ref_path = _strip_base_path(parts.path or '/')
            base = route_for(ref_path)
            if base:
                target = base.rstrip('/') + ref_path
                if parts.query:
                    target += '?' + parts.query
                headers['Referer'] = target
            else:
                headers.pop('Referer', None)
        except ValueError:
            headers.pop('Referer', None)
    if request.headers.get('origin'):
        base = route_for(path)
        if base:
            headers['Origin'] = base.rstrip('/')
    return headers


async def _proxy_request(request: Request, session: dict[str, Any]) -> Response:
    path = request.url.path
    base = route_for(path)
    if not base:
        return Response('relay: no route for ' + path, status_code=404,
                        media_type='text/plain; charset=utf-8')
    query = request.url.query
    target = base + path
    if query:
        target += '?' + query
    host = base.split('://', 1)[-1].split('/', 1)[0]
    body = await request.body()
    headers = _build_upstream_headers(request, session, host, path)
    timeout = httpx.Timeout(35.0, connect=10.0)
    try:
        async with config.http_client(timeout, lane='deveco-relay') as http:
            upstream = await http.request(
                request.method, target, headers=headers,
                content=body if body else None)
    except httpx.HTTPError as exc:
        return Response(f'relay upstream error: {exc}', status_code=502,
                        media_type='text/plain; charset=utf-8')

    update_jar(session, host, upstream.headers.get_list('set-cookie'))
    raw = upstream.content
    body_bytes = raw
    content_type = (upstream.headers.get('content-type') or '').lower()
    origin = request_origin(request)
    rewritten = False
    try:
        if body_bytes:
            if 'text/html' in content_type or 'application/xhtml' in content_type:
                html_text = rewrite_html(
                    raw.decode('utf-8', errors='replace'),
                    config.BASE_PATH)
                html_text = rewrite_text_body(
                    html_text, origin, config.BASE_PATH)
                body_bytes = html_text.encode('utf-8')
                rewritten = True
            elif ('javascript' in content_type or 'json' in content_type
                  or 'text/css' in content_type or 'text/plain' in content_type):
                body_bytes = rewrite_text_body(
                    raw.decode('utf-8', errors='replace'),
                    origin, config.BASE_PATH).encode('utf-8')
                rewritten = True
    except Exception:  # noqa: BLE001 —— 改写失败时退回原始响应体
        body_bytes = raw
        rewritten = False

    out_headers: dict[str, str] = {}
    for key, value in upstream.headers.multi_items():
        lk = key.lower()
        if lk in _DROP_RESPONSE_HEADERS:
            continue
        out_headers[lk] = value
    if out_headers.get('location'):
        out_headers['location'] = rewrite_location(
            out_headers['location'], config.BASE_PATH)
    out_headers['content-security-policy'] = _RELAY_CSP
    out_headers['referrer-policy'] = 'no-referrer'
    out_headers['x-content-type-options'] = 'nosniff'
    # 授权页可能用同源 iframe（隐私政策弹层）；面板中间件默认给 DENY，
    # 会把同源 iframe 也拦掉，这里显式放宽到 SAMEORIGIN。
    out_headers['x-frame-options'] = 'SAMEORIGIN'
    if 'text/html' in content_type:
        out_headers.setdefault('cache-control', 'no-store')
    if rewritten and out_headers.get('content-type'):
        # 我们用 utf-8 解码 / 重新编码过，撇掉上游可能声明的其它 charset。
        base_type = out_headers['content-type'].split(';', 1)[0].strip()
        out_headers['content-type'] = f'{base_type}; charset=utf-8'
    return Response(content=body_bytes, status_code=upstream.status_code,
                    headers=out_headers)


# ── 路由处理器（由 server/routers/platforms.py 的 relay_router 调用）──
def entry(login_id: str, key: str, request: Request) -> Response:
    session = authorize_login(login_id, key)
    if session is None:
        return Response('403 Forbidden: invalid relay key', status_code=403,
                        media_type='text/plain; charset=utf-8')
    if session.get('client_hosted'):
        # 这条会话的回调端口在**用户本机**（登录器占着），服务端没有监听：
        # 继续走中继只会把回调转给一个不存在的本地端口。明确要求回登录器。
        return Response(
            '409 Conflict: 这次登录由本机登录器接管，请在登录器里等待结果，'
            '或重新发起一次登录', status_code=409,
            media_type='text/plain; charset=utf-8')
    state = str(session.get('state') or 'pending')
    if state in ('exchanging', 'success', 'error', 'expired') \
            or session.get('callback'):
        target = (f'{config.BASE_PATH}/api/platforms/deveco/login/relay/'
                  f'{urllib.parse.quote(login_id)}/finish')
        response: Response = RedirectResponse(target, status_code=307)
    else:
        target = (f'{config.BASE_PATH}/authrouter/forward?redirect_url='
                  + urllib.parse.quote(
                      apply_url(int(session.get('port') or 0),
                                str(session.get('secret') or '')), safe=''))
        response = RedirectResponse(target, status_code=307)
        response.set_cookie(
            RELAY_COOKIE, session_cookie_value(login_id, key),
            max_age=loginmod.LOGIN_TTL, httponly=True, samesite='lax',
            secure=(request_origin(request).startswith('https://')),
            path=CALLBACK_COOKIE_PATH)
    response.headers['Cache-Control'] = 'no-store'
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response


async def callback(port: int, request: Request) -> Response:
    session = session_from_request(request)
    if session is None:
        return Response('403 Forbidden: invalid relay session', status_code=403,
                        media_type='text/plain; charset=utf-8')
    if session.get('client_hosted'):
        return Response('409 Conflict: 回调由本机登录器接收', status_code=409,
                        media_type='text/plain; charset=utf-8')
    expected_port = int(session.get('port') or 0)
    if int(port) != expected_port:
        return Response('404 Not Found: callback port mismatch', status_code=404,
                        media_type='text/plain; charset=utf-8')
    body = await request.body()
    target = f'http://127.0.0.1:{expected_port}/callback'
    if request.url.query:
        target += '?' + request.url.query
    headers: dict[str, str] = {}
    ct = request.headers.get('content-type')
    if ct:
        headers['Content-Type'] = ct
    timeout = httpx.Timeout(15.0, connect=5.0)
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False,
                                     follow_redirects=False) as client:
            response = await client.request(
                request.method, target, headers=headers,
                content=body if body else None)
    except httpx.HTTPError as exc:
        return HTMLResponse(
            _finish_page_html(login_id=str(session.get('id') or ''),
                              initial_error=f'回调转发失败：{exc}'),
            status_code=502)
    if response.status_code in (301, 302, 303, 307, 308):
        finish = (f'{config.BASE_PATH}/api/platforms/deveco/login/relay/'
                  f'{urllib.parse.quote(str(session.get("id") or ""))}/finish')
        resp: Response = RedirectResponse(finish, status_code=303)
        resp.headers['Cache-Control'] = 'no-store'
        resp.headers['Referrer-Policy'] = 'no-referrer'
        return resp
    # 回调被本机服务拒绝（code 不匹配 / 会话失效等）：把本地页面的说明透传给用户。
    raw_text = _plain_text(response.text) if response.content else '回调未被接受'
    return HTMLResponse(
        _finish_page_html(login_id=str(session.get('id') or ''),
                          initial_error=raw_text),
        status_code=response.status_code or 400)


def _plain_text(text: str, limit: int = 300) -> str:
    stripped = re.sub(r'<[^>]+>', ' ', str(text or ''))
    stripped = html.unescape(stripped)
    return re.sub(r'\s+', ' ', stripped).strip()[:limit] or '回调未被接受'


def finish(login_id: str) -> Response:
    with loginmod._lock:
        exists = str(login_id or '') in loginmod._sessions
    if not exists:
        return Response('404 Not Found', status_code=404,
                        media_type='text/plain; charset=utf-8')
    return HTMLResponse(
        _finish_page_html(login_id=str(login_id or '')),
        headers={
            'Content-Security-Policy': _RELAY_CSP,
            'Referrer-Policy': 'no-referrer',
            'Cache-Control': 'no-store',
        })


def _finish_page_html(*, login_id: str, initial_error: str = '') -> str:
    base = html.escape(config.BASE_PATH or '', quote=True)
    poll_url = (f'{base}/api/platforms/deveco/login/poll?login_id='
                + urllib.parse.quote(str(login_id or ''), safe=''))
    safe_poll = json.dumps(poll_url)
    safe_id = json.dumps(str(login_id or ''))
    initial = html.escape(str(initial_error or ''), quote=True)
    has_error = json.dumps(bool(initial_error))
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>DevEco Code 登录</title>
<style>
:root{{color-scheme:light dark}}
body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;
background:#f6f7f9;color:#202124}}
.card{{background:#fff;border:1px solid #e3e5e8;border-radius:16px;padding:36px 40px;
max-width:460px;width:calc(100% - 48px);text-align:center;box-shadow:0 12px 40px rgba(0,0,0,.06)}}
h1{{font-size:20px;margin:0 0 10px}} p{{margin:6px 0;font-size:14px;line-height:1.7;color:#5f6368}}
.small{{font-size:12px;color:#9aa0a6;margin-top:14px}}
.spin{{width:34px;height:34px;margin:22px auto 6px;border-radius:50%;border:3px solid #d7dbe0;
border-top-color:#4285f4;animation:r 1s linear infinite}}
@keyframes r{{to{{transform:rotate(360deg)}}}}
@media(prefers-color-scheme:dark){{body{{background:#16181c;color:#e8eaed}}
.card{{background:#23262b;border-color:#3a3f46}}p{{color:#9aa0a6}}}}
</style></head>
<body><div class="card">
<div id="icon" class="spin"></div>
<h1 id="title">正在完成授权…</h1>
<p id="detail">授权回调已收到，面板正在换取令牌，请稍候。</p>
<p id="error" class="small" style="color:#d93025">{initial}</p>
<p class="small">完成后可以关闭本页面，回到面板查看账号。</p>
</div>
<script>
const icon=document.getElementById('icon'),title=document.getElementById('title'),
detail=document.getElementById('detail'),err=document.getElementById('error');
const pollUrl={safe_poll};
const loginId={safe_id};
const hasError={has_error};
async function tick(){{
  try {{
    const r=await fetch(pollUrl,{{cache:'no-store',credentials:'same-origin'}});
    if (!r.ok) throw new Error('HTTP '+r.status);
    const s=await r.json();
    if (s.status==='success') {{
      icon.className=''; icon.textContent='✅'; icon.style.fontSize='40px';
      title.textContent='登录成功'; detail.textContent='账号已加入 token-farm，可以关闭本页面。';
      err.textContent=''; return;
    }}
    if (s.status==='error' || s.status==='expired') {{
      icon.className=''; icon.textContent='⚠️'; icon.style.fontSize='40px';
      title.textContent='登录失败'; detail.textContent=s.message || '请回到面板重新发起登录。';
      err.textContent=''; return;
    }}
  }} catch (e) {{
    if (!err.textContent) err.textContent='无法读取登录状态，请回到面板查看结果。';
  }}
  setTimeout(tick, 1500);
}}
if (loginId && !hasError) tick();
</script></body></html>"""
