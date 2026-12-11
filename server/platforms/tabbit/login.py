"""Tabbit 网页登录：打开登录页 → 粘贴 Cookie / 会话。

Tabbit 没有设备码、没有回环回调，也没有可在纯服务端完成的短信登录：

  · 登录页本身是 Next.js + 美团滑块验证。`POST /proxy/v0/oauth/send-verification-code`
    会返回 `{"code":1,"error":{"msg":"需要进行滑块验证"}}`，滑块只能在内嵌浏览器里
    过——项目红线不允许内嵌浏览器自动化，所以这里**不提供短信验证码登录**。
  · 桌面客户端也是在内嵌窗口里完成同一套网页登录，再把 `next-auth.session-token`
    写进自己的 Cookie 库，没有可复用的服务端流程。

因此这里走「网页登录」最常见、也最稳的一种：前端打开 `https://web.tabbit.com/login`，
用户登录后把 `document.cookie`（或 `{token, user_id, site}` JSON）粘贴回来；后端
先用 `/proxy/v0/user/base-info` 验证这份凭据，再落盘成普通账号。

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
        'realm': store.STORE.realm,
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
    """在同步调用里跑一段协程。

    `submit_callback` 由路由放进 `asyncio.to_thread`，那个线程里没有正在跑的
    事件循环，`asyncio.run` 可以直接用；测试里若从事件循环内调用，则换一个
    线程跑，避免 `asyncio.run() cannot be called from a running event loop`。
    """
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

    thread = threading.Thread(target=runner, name='tabbit-login', daemon=True)
    thread.start()
    thread.join()
    if 'error' in box:
        raise box['error']
    return box.get('value')


# ── 发起 / 轮询 / 取消 ──────────────────────────────────────
def start(realm: str | None = None, mode: str = '') -> dict:
    """发起一次网页登录，返回 `{login_id, url, expires_in, ...}`。

    `mode` 只是路由统一签名的一部分：Tabbit 只有「打开登录页 + 粘贴」这一种，
    传什么都按它处理。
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
            'message': '请在浏览器里打开 Tabbit 登录页完成登录，'
                       '然后把 Cookie 粘贴到下方',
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


# ── 粘贴 Cookie / 会话 ──────────────────────────────────────
def submit_callback(login_id: str, callback: object) -> dict:
    """把登录页复制出来的 Cookie（或 JSON）验证并落盘。"""
    login_id = str(login_id or '').strip()
    raw = str(callback or '').strip()
    if not raw:
        raise PlatformError('请先粘贴 Tabbit 的 Cookie 或会话 JSON', status=400,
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
    token, uid_hint, site = store.parse_credentials(raw)
    if not token:
        raise PlatformError('没有从粘贴内容里解析出 Tabbit 的 Cookie / token',
                            status=400, code='login_no_credential')

    auth = {'key': token, 'userId': uid_hint, 'site': site}
    try:
        info, resolved_site = _run_sync(
            client.probe_login(auth, timeout=C.REQUEST_TIMEOUT))
    except PlatformError as exc:
        raise PlatformError(
            f'这份 Cookie 没有通过 Tabbit 校验：{exc.message}',
            status=exc.status if exc.status in (400, 401, 403) else 400,
            code='login_invalid_cookie') from exc

    info = info if isinstance(info, dict) else {}
    uid = str(info.get('user_id') or info.get('userId') or info.get('uid')
              or info.get('id') or uid_hint or '').strip()
    adapter = registry.get('tabbit')
    if adapter is None:
        raise PlatformError('Tabbit 平台未注册', status=500,
                            code='platform_missing')
    payload = {
        'token': token,
        'uid': uid,
        'userId': uid,
        'site': resolved_site,
        'nickname': str(info.get('nickname') or info.get('nick_name')
                        or info.get('name') or ''),
        'email': str(info.get('email') or ''),
        'source': 'web',
    }
    account = adapter.import_account(payload)
    _set(login_id, 'success', '登录成功', account)
    with _lock:
        return _view(_sessions.get(login_id) or {})
