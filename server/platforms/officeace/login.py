"""OfficeAce（果办）网页登录：华为云账号 OAuth 授权码 + PKCE + DPoP。

流程与果办客户端一致（§ `magpie-officeace/src/login.mjs`）：

  1. `POST {CLAW}/v1/claw/auth/state` —— 先在云端登记一个 state（这一步由
     果办自己的服务端接管「授权完成后把 code 写到 state 上」）；
  2. 本地生成 PKCE verifier/challenge 与 DPoP 私钥，拼出华为云授权页地址，
     把用户丢到浏览器里登录；
  3. 后端每 3 秒 `GET {CLAW}/v1/claw/auth/code?state=…`，拿到 code 为止；
  4. `POST sts.cn-north-4/v1/oauth2/tokens`（DPoP 头，PKCE verifier）换 STS；
  5. `GET /v1/claw/client-permission-validate`（SDK-HMAC）读模型网关凭据，
     缺 `model_info` 时自动「接入模型」一次。

与其它平台的网页登录一样：会话只在内存里，进程重启后要重新发起；`start`
同步完成第 1 步再返回，前端拿到 `url` 就能立刻打开浏览器。**不需要**本机
回环回调：`redirect_uri` 指向果办自己的回调地址，code 由 state 轮询取回，
所以面板与浏览器不在同一台机器也能完成登录。

⚠ refresh token 是**一次性轮换**的，与这一把 DPoP 私钥绑定：`dpopJwk` 必须
和账号一起落盘，丢了就只能重新登录。
"""
from __future__ import annotations

import threading
import time
import uuid
from typing import Any

from .. import registry
from ..base import PlatformError
from . import client, constants as C, store

__all__ = ['start', 'poll', 'cancel', 'LOGIN_TTL']

LOGIN_TTL = C.LOGIN_TIMEOUT       # 授权码等待上限（秒）
_KEEP_DONE = 300                  # 终态后保留多久供前端轮询
_MAX_PENDING = 6                  # 同时挂起的登录会话上限
_RETRY_DELAY = 3                  # 网络失败后的重试间隔

_sessions: dict[str, dict[str, Any]] = {}
_lock = threading.Lock()


def _now() -> float:
    return time.time()


def _view(session: dict) -> dict:
    return {
        'login_id': str(session.get('id') or ''),
        'status': str(session.get('status') or 'pending'),
        'message': str(session.get('message') or ''),
        'account': session.get('account'),
        'realm': store.STORE.realm,
        # 授权码轮询没有二维码；`url` 是浏览器要打开的华为云登录页。
        'qr': '',
        'url': str(session.get('url') or ''),
        'user_code': '',
        'existing': bool(session.get('existing')),
        'expires_in': max(0, int(float(session.get('deadline') or 0) - _now())),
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


def _prune(now: float) -> None:
    for key, session in list(_sessions.items()):
        status = str(session.get('status') or '')
        if status in ('pending', 'exchanging'):
            if now - float(session.get('created') or now) > LOGIN_TTL + _KEEP_DONE:
                stop = session.get('stop')
                if stop is not None:
                    stop.set()
                _sessions.pop(key, None)
            continue
        if now - float(session.get('updated') or now) > _KEEP_DONE:
            _sessions.pop(key, None)


def start(realm: str | None = None, mode: str | None = None, *,
          skip_existing: bool = False) -> dict:
    """发起一次华为云账号授权，返回 `{login_id, url, expires_in}`。

    `mode='enterprise'` 走企业版端点与两步鉴权；其余（含默认 'qr'）为个人版。
    `skip_existing=True` 用于双平台登录的第二个平台：已有同身份账号记录时
    不覆盖旧凭据，会话以 success + `existing=True` 结束并提示未覆盖。
    """
    login_context = client.normalize_login_context(mode)
    with _lock:
        _prune(_now())
        pending = sum(1 for s in _sessions.values()
                      if s.get('status') in ('pending', 'exchanging'))
        if pending >= _MAX_PENDING:
            raise PlatformError('登录会话过多，请稍后再试', status=429,
                                code='too_many_logins')
        login_id = uuid.uuid4().hex
        _sessions[login_id] = {
            'id': login_id,
            'realm': store.STORE.realm,
            'status': 'pending',
            'message': '正在向果办申请授权地址…',
            'created': _now(),
            'updated': _now(),
            'url': '',
            'clockOffsetMs': None,
            'loginContext': login_context,
            'deadline': _now() + LOGIN_TTL,
            'skip_existing': bool(skip_existing),
            'existing': False,
            'stop': threading.Event(),
        }

    # state 登记同步做完再返回：前端拿到 `login_id` 后会立刻打开 `url`，若
    # 交给后台线程，返回的 `url` 还是空串，浏览器会先开一个空白页。
    try:
        begin = client.start_login_sync(login_context=login_context)
    except PlatformError as exc:
        _set(login_id, 'error', exc.message)
        return poll(login_id)
    except Exception as exc:  # noqa: BLE001 —— 不能把会话挂在 pending
        _set(login_id, 'error', f'申请授权地址失败：{exc}')
        return poll(login_id)

    with _lock:
        session = _sessions.get(login_id)
        if session is not None:
            session['url'] = str(begin.get('url') or '')
            session['state'] = str(begin.get('state') or '')
            session['verifier'] = str(begin.get('verifier') or '')
            session['jwk'] = begin.get('jwk')
            session['clockOffsetMs'] = begin.get('clockOffsetMs')
            session['loginContext'] = client.normalize_login_context(
                begin.get('loginContext') or login_context)
            session['message'] = '请在浏览器中完成华为云账号登录；完成后本页会自动加入账号'
            session['updated'] = _now()

    threading.Thread(target=_run, args=(login_id, begin), daemon=True,
                     name=f'officeace-login-{login_id[:8]}').start()
    return poll(login_id)


def poll(login_id: str) -> dict:
    with _lock:
        _prune(_now())
        session = _sessions.get(str(login_id or '').strip())
        if session is None:
            raise PlatformError('登录会话不存在或已过期，请重新发起',
                                status=404, code='login_not_found')
        return _view(session)


def cancel(login_id: str) -> bool:
    with _lock:
        session = _sessions.pop(str(login_id or '').strip(), None)
    if session is None:
        return False
    stop = session.get('stop')
    if stop is not None:
        stop.set()
    return True


# ── 后台线程 ────────────────────────────────────────────────
def _run(login_id: str, begin: dict) -> None:
    state = str(begin.get('state') or '')
    deadline = _now() + LOGIN_TTL
    interval = C.LOGIN_POLL_INTERVAL
    code = ''
    while _now() < deadline:
        with _lock:
            session = _sessions.get(login_id)
            if session is None or session.get('status') != 'pending':
                return
            stop = session.get('stop')
        if stop is not None and stop.wait(interval):
            return
        if _now() >= deadline:
            break
        try:
            code = client.poll_login_sync(state)
        except PlatformError:
            interval = min(15.0, interval + _RETRY_DELAY)
            continue
        except Exception:  # noqa: BLE001 —— 单次轮询失败不应结束会话
            interval = min(15.0, interval + _RETRY_DELAY)
            continue
        if code:
            break

    if not code:
        _set(login_id, 'expired', '等待授权超时，请重新发起登录')
        return

    _set(login_id, 'exchanging', '已收到授权，正在换取凭据…')
    jwk = begin.get('jwk')
    verifier = str(begin.get('verifier') or '')
    if not isinstance(jwk, dict) or not verifier:
        _set(login_id, 'error', '登录会话缺少 PKCE / DPoP 材料，请重新发起')
        return
    with _lock:
        session = _sessions.get(login_id) or {}
        clock_offset = begin.get('clockOffsetMs', session.get('clockOffsetMs'))
        login_context = (begin.get('loginContext')
                         or session.get('loginContext'))
    try:
        credential = client.finish_login_sync(
            code, verifier, jwk,
            clock_offset_ms=clock_offset,
            login_context=login_context)
    except PlatformError as exc:
        _set(login_id, 'error', exc.message)
        return
    except Exception as exc:  # noqa: BLE001
        _set(login_id, 'error', f'换取凭据失败：{exc}')
        return
    _finish(login_id, credential)


def _finish(login_id: str, credential: dict) -> None:
    adapter = registry.get('officeace')
    if adapter is None:
        _set(login_id, 'error', 'OfficeAce 平台未注册')
        return
    payload = {**credential, 'source': 'web'}
    with _lock:
        session = _sessions.get(login_id) or {}
        skip_existing = bool(session.get('skip_existing'))
    if skip_existing:
        finder = getattr(adapter, 'find_existing_account', None)
        existing = finder(payload) if callable(finder) else None
        if existing is not None:
            with _lock:
                current = _sessions.get(login_id)
                if current is not None:
                    current['existing'] = True
            _set(login_id, 'success',
                 '已有同身份账号记录，未覆盖已存在账号', existing)
            return
    try:
        account = adapter.import_account(payload)
    except PlatformError as exc:
        _set(login_id, 'error', exc.message)
        return
    except Exception as exc:  # noqa: BLE001
        _set(login_id, 'error', f'保存登录态失败：{exc}')
        return
    message = '登录成功'
    if not account.get('has_maas'):
        message = '登录成功（未能取到模型网关凭据，请稍后刷新或重新「接入模型」）'
    _set(login_id, 'success', message, account)
