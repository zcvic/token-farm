"""豆包网页登录：打开登录页 → 粘贴 / 抓取整段 Cookie。

为什么不做扫码、短信、设备码登录：

  · 豆包登录页走字节 Passport，扫码 / 短信都要 Passport 的三层签名（`a_bogus`
    / `msToken` / `webid`），社区实现也不稳，参考仓 README 明说；
  · 桌面客户端的登录态是本机 `Cookies` 库（`%LOCALAPPDATA%\\DoubaoWork`），
    运行期被 Chromium 独占锁住，服务端也读不到用户那台机器。

所以这里与 Tabbit / Discovery 同形（`web_paste`）：打开 `www.doubao.com/chat/`，
用户登录后把整段 Cookie 粘回来——或者由登录器调起独立浏览器窗口，用 CDP 把
`doubao.com` 域的 Cookie 读出来直接提交（见 `server/loginclient.py` 的 `_BROWSER`
与 `client/src/BrowserCookies.cs`）。

提交时**会联网校验**（`client.account_info`）：

  · `data.app_id` 回答「这份 Cookie 是网页会话还是桌面会话」，直接决定
    `localAppId`（网页 497858 → 不自动签到、查询参数换网页端）；
  · `name` / `email` 回填账号资料，面板不用只显示 `db_<hash>`；
  · 失效形状是 HTTP 200 + `error_code=13`，必须读 `error_code` 而不是状态码。

登录态只存在内存（`_sessions`）：进程重启后要重新发起，与其它平台的网页登录
一致。会话单次使用，成功后保留一小段时间供前端轮询读取。
"""
from __future__ import annotations

import asyncio
import threading
import time
import uuid
from typing import Any

from .. import registry
from ..base import PlatformError
from . import client, constants as C, store

__all__ = ['start', 'poll', 'cancel', 'submit_callback', 'LOGIN_TTL']

LOGIN_TTL = 900                 # 等用户登录 / 粘贴的有效期（秒）
_KEEP_DONE = 300                # 终态后保留多久供前端轮询（秒）
_MAX_PENDING = 6                # 同时挂起的登录会话上限
_MAX_PASTE_LEN = 16 * 1024      # 粘贴内容长度上限（整段 Cookie 通常 < 4KB）

_sessions: dict[str, dict[str, Any]] = {}
_lock = threading.Lock()


def _now() -> float:
    return time.time()


def _prune(now: float) -> None:
    """清掉终态很久的会话（调用方持锁）。"""
    for key, session in list(_sessions.items()):
        if now - float(session.get('updated') or session.get('created') or now) \
                > _KEEP_DONE:
            _sessions.pop(key, None)


def _view(session: dict) -> dict:
    now = _now()
    return {
        'login_id': str(session.get('id') or ''),
        'status': str(session.get('status') or 'pending'),
        'message': str(session.get('message') or ''),
        'account': session.get('account'),
        'realm': store.REALM,
        # 没有二维码，也没有设备码；`url` 是要打开的登录页。
        'qr': '',
        'url': str(session.get('url') or ''),
        'user_code': '',
        'expires_in': max(0, int(float(session.get('deadline') or now) - now)),
    }


def _set(login_id: str, status: str, message: str = '',
         account: dict | None = None) -> None:
    with _lock:
        session = _sessions.get(login_id)
        if session is None:
            return
        session['status'] = status
        session['message'] = message
        session['updated'] = _now()
        if account is not None:
            session['account'] = account


def _run_sync(coro):
    """在同步调用里跑一段协程（`submit_callback` 由路由放进线程里调用）。"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    box: dict[str, Any] = {}

    def runner() -> None:
        try:
            box['value'] = asyncio.run(coro)
        except BaseException as exc:  # noqa: BLE001 —— 原样回抛给调用方
            box['error'] = exc

    thread = threading.Thread(target=runner, name='doubao-login', daemon=True)
    thread.start()
    thread.join()
    if 'error' in box:
        raise box['error']
    return box.get('value')


# ── 发起 / 轮询 / 取消 ──────────────────────────────────────
def start(realm: str | None = None, mode: str = '') -> dict:
    """发起一次网页登录，返回 `{login_id, url, expires_in, ...}`。

    `mode` 只是路由统一签名的一部分：豆包只有「打开登录页 + 粘贴 / 读 Cookie」
    这一种，传什么都按它处理（面板的扫码 / 短信切换对它没有意义）。
    """
    login_id = uuid.uuid4().hex
    now = _now()
    with _lock:
        _prune(now)
        pending = sum(1 for item in _sessions.values()
                      if str(item.get('status') or '')
                      in ('pending', 'exchanging'))
        if pending >= _MAX_PENDING:
            raise PlatformError('同时进行的登录会话过多，请稍后重试',
                                status=429, code='too_many_sessions')
        _sessions[login_id] = {
            'id': login_id,
            'status': 'pending',
            'message': '请在浏览器里打开豆包并登录，然后把整段 Cookie 粘到下方',
            'url': C.LOGIN_URL,
            'account': None,
            'created': now,
            'updated': now,
            'deadline': now + LOGIN_TTL,
        }
        return _view(_sessions[login_id])


def poll(login_id: str) -> dict:
    login_id = str(login_id or '').strip()
    with _lock:
        session = _sessions.get(login_id)
        if session is None:
            raise PlatformError('登录会话不存在或已过期，请重新发起',
                                status=404, code='login_not_found')
        if str(session.get('status') or '') in ('pending', 'exchanging') \
                and _now() > float(session.get('deadline') or 0):
            session['status'] = 'expired'
            session['message'] = '登录已超时，请重新发起'
            session['updated'] = _now()
        return _view(session)


def cancel(login_id: str) -> bool:
    with _lock:
        return _sessions.pop(str(login_id or '').strip(), None) is not None


# ── 粘贴 / 抓取到的 Cookie ──────────────────────────────────
def submit_callback(login_id: str, callback: object) -> dict:
    """把登录页拿到的整段 Cookie 校验并落盘。"""
    login_id = str(login_id or '').strip()
    raw = str(callback or '').strip()
    if not raw:
        raise PlatformError('请先粘贴豆包的 Cookie', status=400,
                            code='missing_cookie')
    if len(raw) > _MAX_PASTE_LEN:
        raise PlatformError('粘贴内容过长，请只复制 Cookie 本身', status=400,
                            code='cookie_too_long')

    with _lock:
        session = _sessions.get(login_id)
        if session is None:
            raise PlatformError('登录会话不存在或已过期，请重新发起',
                                status=404, code='login_not_found')
        status = str(session.get('status') or '')
        if status == 'success':
            return _view(session)
        if status not in ('pending', 'exchanging'):
            raise PlatformError('登录会话已失效，请重新发起', status=409,
                                code='login_not_pending')
        session['status'] = 'exchanging'
        session['message'] = '正在校验 Cookie…'
        session['updated'] = _now()

    try:
        return _finish(login_id, raw)
    except PlatformError as exc:
        _set(login_id, 'error', exc.message)
        raise


def _finish(login_id: str, raw: str) -> dict:
    cookie = store.normalize_cookie(raw)
    if not cookie or not store.has_login(cookie):
        raise PlatformError(
            '没有从粘贴内容里找到登录态字段（需要 sessionid / sid_tt / '
            'session_tt 之一）。请从已登录的 www.doubao.com 复制整段 Cookie，'
            '不要只复制某一个值',
            status=400, code='login_no_credential')

    account = {'cookie': cookie}
    info = _run_sync(client.account_info(account, timeout=C.QUOTA_TIMEOUT))
    state = str(info.get('state') or '')
    if state == 'invalid':
        raise PlatformError(
            f'这份 Cookie 已失效：{info.get("message") or "会话过期，请重新登录"}',
            status=401, code='login_invalid_cookie')
    if state != 'ok':
        # Passport 资料接口没给出结论（网络 / 上游结构变化）时退回探活接口，
        # 两个都不认就拒绝——登录时宁可让用户重试，也不要落一份坏凭据进号池。
        probe = _run_sync(client.probe(account, timeout=C.QUOTA_TIMEOUT))
        probe_state = str(probe.get('state') or '')
        if probe_state == 'invalid':
            raise PlatformError(
                f'这份 Cookie 已失效：{probe.get("message") or "登录已过期"}',
                status=401, code='login_invalid_cookie')
        if probe_state != 'ok':
            raise PlatformError(
                '暂时无法校验这份 Cookie'
                f'（{info.get("message") or probe.get("message") or "上游无响应"}），'
                '请稍后重试',
                status=502, code='login_verify_unavailable')
        info = {}

    # 会话归属以 `app_id` 为准：网页 Cookie 是 497858，桌面会话是 1044603 /
    # 582478。`account_info` 没给出来才按「网页登录拿到的就是网页会话」兜底。
    detected = str(info.get('app_id') or '').strip()
    app_id = detected or C.WEB_LOCAL_APP_ID
    adapter = registry.get('doubao')
    if adapter is None:
        raise PlatformError('豆包平台未注册', status=500,
                            code='platform_missing')
    payload = {
        'cookie': cookie,
        'nickname': str(info.get('name') or ''),
        'email': str(info.get('email') or ''),
        'localAppId': app_id,
        # `source` 记的是「这份凭据怎么来的」：网页登录 / 浏览器读到的都是 web。
        'source': store.WEB,
    }
    imported = adapter.import_account(payload)
    _set(login_id, 'success', '登录成功', imported)
    with _lock:
        return _view(_sessions.get(login_id) or {})
