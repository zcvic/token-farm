"""Discovery 网页登录：打开控制台登录页，自动读取本机浏览器的登录态。

书生·端砚控制台的登录态是一枚 `uaa-token` Cookie，没有设备码 / 回环回调 /
可用的 OAuth 授权页，所以「网页登录」分两段：

  1. 前端打开 `https://discovery.intern-ai.org.cn/token-plan/home`，用户在
     浏览器里完成登录（密码 / 短信 / 扫码都行）；
  2. 后端轮询本机 Chrome / Edge / Brave / Chromium 的 Cookie 库，读到
     `intern-ai.org.cn` 下的 `uaa-token` 后校验会话，并在账号上自动创建
     （或复用）一把 TokenPlan API Key，落盘成一个普通账号。

面板与浏览器不在同一台机器时读不到本机 Cookie：此时可以把控制台 Cookie
（含 `uaa-token=…`）粘贴到登录弹窗里，走同一条校验 / 建 Key 流程。

登录态只存在内存（`_sessions`）：进程重启后要重新发起；会话单次使用，
成功后保留一小段时间供前端轮询读取。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import threading
import time
import uuid
from typing import Any

from .. import registry
from ..base import PlatformError
from . import browser, client, constants as C, store

__all__ = ['start', 'poll', 'cancel', 'submit_callback', 'LOGIN_TTL']

LOGIN_TTL = 600                 # 等用户登录的有效期（秒）
_KEEP_DONE = 300                # 终态后保留多久供前端轮询（秒）
_MAX_PENDING = 6                # 同时挂起的登录会话上限
_MAX_PASTE_LEN = 16 * 1024      # 粘贴内容长度上限
_WATCH_INTERVAL = 1.5           # 轮询本机 Cookie 的间隔（秒）
_READER = browser.read_tokens   # 测试注入点

_sessions: dict[str, dict[str, Any]] = {}
_lock = threading.Lock()


def _now() -> float:
    return time.time()


def _prune(now: float) -> None:
    """清掉终态很久的会话（调用方持锁）。"""
    for key, session in list(_sessions.items()):
        updated = float(session.get('updated')
                        or session.get('created') or now)
        if now - updated > _KEEP_DONE:
            _sessions.pop(key, None)


def _pick(raw: dict, *keys: str) -> str:
    for key in keys:
        value = raw.get(key)
        if value not in (None, ''):
            return str(value).strip()
    return ''


def _view(session: dict) -> dict:
    now = _now()
    return {
        'login_id': str(session.get('id') or ''),
        'status': str(session.get('status') or 'pending'),
        'message': str(session.get('message') or ''),
        'account': session.get('account'),
        'realm': store.REALM,
        # 没有二维码 / 设备码；`url` 是要打开的登录页。
        'qr': '',
        'url': C.CONSOLE_LOGIN_URL,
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


def _get(login_id: str) -> dict | None:
    with _lock:
        session = _sessions.get(login_id)
        return dict(session) if session else None


def _run_sync(coro):
    """在同步调用里跑一段协程（登录线程 / `asyncio.to_thread` 里都没有事件循环）。"""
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

    thread = threading.Thread(target=runner, name='discovery-login',
                              daemon=True)
    thread.start()
    thread.join()
    if 'error' in box:
        raise box['error']
    return box.get('value')


# ── 发起 / 轮询 / 取消 ──────────────────────────────────────
def start(realm: str | None = None, mode: str = '',
          auto: bool = True) -> dict:
    """发起一次网页登录，返回 `{login_id, url, expires_in, ...}`。

    `auto=True` 时后台线程轮询本机浏览器 Cookie；`mode` 只是路由统一签名的
    一部分，Discovery 只有「打开登录页」这一种方式。
    """
    login_id = uuid.uuid4().hex
    now = _now()
    can_auto = bool(auto and browser.available())
    message = ('请在打开的页面完成登录；登录后会自动读取本机浏览器里的控制台'
               '会话，无需手动复制 Cookie。' if can_auto else
               '请在打开的页面完成登录，然后把控制台 Cookie（含 uaa-token）'
               '粘贴到下方。')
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
            'message': message,
            'url': C.CONSOLE_LOGIN_URL,
            'account': None,
            'auto': can_auto,
            'tried': set(),
            'created': now,
            'updated': now,
            'deadline': now + LOGIN_TTL,
        }
        view = _view(_sessions[login_id])
    if can_auto:
        thread = threading.Thread(target=_watch, args=(login_id,),
                                  name='discovery-login-watch', daemon=True)
        thread.start()
    return view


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


# ── 自动读取本机浏览器 Cookie ──────────────────────────────
def _watch(login_id: str) -> None:
    """轮询本机 Cookie，直到登录成功 / 失败 / 超时。"""
    while True:
        session = _get(login_id)
        if session is None:
            return
        if str(session.get('status') or '') != 'pending':
            return
        if _now() > float(session.get('deadline') or 0):
            _set(login_id, 'expired', '登录已超时，请重新发起')
            return
        try:
            entries = _READER()
        except Exception:  # noqa: BLE001 —— 读本机 Cookie 失败不该终止登录
            entries = []
        for entry in entries or []:
            token = str(entry.get('token') or '').strip() \
                if isinstance(entry, dict) else ''
            if not token:
                continue
            with _lock:
                current = _sessions.get(login_id)
                status = str((current or {}).get('status') or '')
                if current is None or status != 'pending':
                    return
                tried = current.get('tried')
                if not isinstance(tried, set):
                    tried = current['tried'] = set()
                if token in tried:
                    continue
                tried.add(token)
            try:
                _exchange(login_id, token, source='web',
                          browser_name=str(entry.get('browser') or ''))
            except PlatformError as exc:
                if exc.status == 401:
                    # 浏览器里的这份会话已失效：继续等用户在页面里登录。
                    _set(login_id, 'pending',
                         '浏览器里的控制台登录态已失效，请在打开的页面重新登录；'
                         '也可以把新的 Cookie 粘贴到下方。')
                    continue
                if exc.status == 429:
                    # 创建 Key 被软限流：把这份 token 放回待试集合，稍后重试。
                    with _lock:
                        current = _sessions.get(login_id)
                        if current is not None:
                            tried = current.get('tried')
                            if isinstance(tried, set):
                                tried.discard(token)
                    _set(login_id, 'pending',
                         f'{exc.message}；稍后会自动重试。')
                    continue
                _set(login_id, 'error', exc.message)
                return
            else:
                return
        time.sleep(_WATCH_INTERVAL)


# ── 粘贴 Cookie / 会话 ─────────────────────────────────────
def _parse_paste(raw: object) -> tuple[str, str]:
    """解析粘贴内容，返回 `(uaa_token, api_key)`。

    接受：整段 Cookie、`uaa-token=…`、裸 token，或
    `{"api_key": "…", "uaa_token": "…"}` JSON。
    """
    text = str(raw or '').strip()
    if not text:
        raise PlatformError('请先粘贴 Discovery 控制台的 Cookie 或 token',
                            status=400, code='missing_cookie')
    if len(text) > _MAX_PASTE_LEN:
        raise PlatformError('粘贴内容过长，请只复制 Cookie 本身', status=400,
                            code='cookie_too_long')
    if text.startswith('{'):
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise PlatformError('JSON 格式不正确', status=400,
                                code='invalid_cookie') from exc
        if not isinstance(data, dict):
            raise PlatformError('JSON 格式不正确', status=400,
                                code='invalid_cookie')
        token = store.normalize_console_token(
            _pick(data, 'uaa_token', 'uaaToken', 'console_token',
                  'consoleToken', 'cookie'))
        api_key = store.normalize_key(
            _pick(data, 'api_key', 'apiKey', 'key', 'token', 'secret'))
        return token, api_key
    # 整段 Cookie / `uaa-token=…` / 裸 token 都按控制台会话处理。
    return store.normalize_console_token(text), ''


def submit_callback(login_id: str, callback: object) -> dict:
    """把登录页复制出来的 Cookie 校验并落盘。"""
    login_id = str(login_id or '').strip()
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

    token, api_key = _parse_paste(callback)
    if not token and not api_key:
        raise PlatformError('没有从粘贴内容里解析出控制台 Cookie / token',
                            status=400, code='login_no_credential')
    try:
        return _exchange(login_id, token, source='manual', api_key=api_key)
    except PlatformError as exc:
        # 粘贴的内容坏了 / 控制台会话失效 / 被软限流，都是用户可修正的错误：
        # 把会话留在 pending，允许再贴一次或稍后重试。
        if exc.status in (400, 401, 429):
            _set(login_id, 'pending', f'{exc.message}（可以重新粘贴或稍后重试）')
        else:
            _set(login_id, 'error', exc.message)
        raise


# ── 校验 / 建 Key / 落盘 ───────────────────────────────────
def _exchange(login_id: str, token: str, *, source: str,
              api_key: str = '', browser_name: str = '') -> dict:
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
        session['message'] = '正在校验控制台登录态并准备 API Key…'
        session['updated'] = _now()

    user: dict = {}
    if token:
        try:
            user = _run_sync(client.validate_console_token(token))
        except PlatformError as exc:
            raise PlatformError(
                f'这份控制台登录态没有通过校验：{exc.message}',
                status=401 if exc.status in (401, 403) else exc.status,
                code='login_invalid_session') from exc
        if not isinstance(user, dict):
            user = {}

    nickname = _pick(user, 'name', 'username', 'nickname')
    phone = _pick(user, 'phone', 'mobile')
    email = _pick(user, 'email')
    identity = nickname or phone or email or ''

    existing = _find_existing(token, phone, email)
    key_note = ''
    created_key = False
    if not api_key:
        existing_key = str((existing or {}).get('apiKey') or '').strip()
        if existing_key and _key_usable(existing_key):
            api_key = existing_key
        elif token:
            try:
                api_key = _create_key(token, identity)
                created_key = True
            except PlatformError as exc:
                if exc.code != 'key_limit':
                    raise
                if existing_key:
                    # 旧 Key 已确认失效，又建不了新的：只存控制台会话会让
                    # 账号看起来「有 Key」但每次对话都 401，不如直接说清楚。
                    raise PlatformError(
                        '该账号现有的 API Key 已失效，且控制台 Key 已达上限；'
                        '请先在控制台删掉一把，再把新 Key 和 Cookie 一起粘贴导入',
                        status=400, code='key_limit') from exc
                key_note = exc.message

    adapter = registry.get('discovery')
    if adapter is None:
        raise PlatformError('Discovery 平台未注册', status=500,
                            code='platform_missing')
    payload: dict[str, Any] = {
        'uaa_token': token,
        'source': source,
        'nickname': nickname or phone or email,
        'email': email,
        'console_name': nickname,
        'console_phone': phone,
        'console_email': email,
    }
    if existing:
        payload['uid'] = str(existing.get('uid') or '')
    if api_key:
        payload['api_key'] = api_key
    if browser_name:
        payload['login_browser'] = browser_name
    account = adapter.import_account(payload)

    message = '登录成功'
    if token:
        message += '，已保存控制台登录态'
    if created_key:
        message += '并创建了 API Key'
    elif api_key and not token:
        message += '，已保存 API Key'
    if key_note:
        message = f'登录成功，但未能自动创建 API Key：{key_note}'
    _set(login_id, 'success', message, account)
    return _view(_get(login_id) or {})


def _find_existing(token: str, phone: str, email: str) -> dict | None:
    """按「会话 → 手机号 → 邮箱」找同一条账号，避免每次登录多出一个号。"""
    for account in store.list_accounts():
        if token and str(account.get('uaaToken') or '') == token:
            return account
        if phone and str(account.get('consolePhone') or '') == phone:
            return account
        if email and str(account.get('consoleEmail') or '') == email:
            return account
    return None


def _key_usable(api_key: str) -> bool:
    """现有 Key 还能用就复用；只有明确 401 / 403 才换一把。"""
    try:
        out = _run_sync(client.probe(api_key))
    except PlatformError:
        return True
    return str(out.get('state') or '') != 'invalid'


def _key_name(identity: str) -> str:
    """控制台 Key 名上限 20 字符；`tf-<账号指纹4>-<随机4>` 足够区分。"""
    tag = hashlib.sha256(
        str(identity or 'account').encode('utf-8')).hexdigest()[:4]
    return f'tf-{tag}-{secrets.token_hex(2)}'


def _create_key(token: str, identity: str) -> str:
    listing = _run_sync(client.list_keys(token))
    total = int(listing.get('total') or 0)
    if total >= C.CONSOLE_KEY_LIMIT:
        raise PlatformError(
            f'该账号已有 {total} 把 API Key（上限 {C.CONSOLE_KEY_LIMIT} 把）。'
            '请先在控制台删掉一把，或把现有 Key 和 Cookie 一起粘贴导入',
            status=400, code='key_limit')
    # 名字随机，撞名概率很低；真撞上（-15109）就换一个名字重试，最多三次。
    last: PlatformError | None = None
    for _ in range(3):
        try:
            return _run_sync(client.create_key(
                token, _key_name(identity),
                idempotency_key=uuid.uuid4().hex))
        except PlatformError as exc:
            if exc.code != 'key_name_conflict':
                raise
            last = exc
    raise last or PlatformError('控制台 Key 名一直冲突，请重试', status=409,
                                code='key_name_conflict')
