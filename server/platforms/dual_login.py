"""双平台串行登录编排：一次验证码登录果办 OfficeAce + 码道 CodeArts。

协议事实来自 `magpie-officeace/docs/ONE-SMS-TWO-CREDENTIALS.md`：

  · 两个平台是两个独立 OAuth client，各自有自己的 authorization code 与
    refresh token；绝不能拿同一个 code / STS / refresh token 写进两个平台；
  · 「一次验证码」靠的是**同一个隔离浏览器 profile 串行完成两次 OAuth**：
    第一个平台登录成功之前不关它的窗口，第二个平台复用同一个临时 profile，
    华为云 IAM 登录态还在，所以通常不再要求短信。浏览器窗口由本地登录器负责，
    本模块只编排服务端两个 OAuth 会话的先后顺序；
  · 第一个平台成功后才会启动第二个平台的 OAuth；第二个平台失败 / 超时 /
    已有同身份记录，都**不会**推翻第一个平台已经成功的凭据；
  · 已有同身份记录时第二个平台不覆盖并告知用户（`exists`）。

两个入口只影响先后顺序：
  · 从 `officeace` 入口进入：先果办，后码道；
  · 从 `codearts` 入口进入：先码道，后果办。
"""
from __future__ import annotations

import inspect
import logging
import threading
import time
import urllib.parse
import uuid
from typing import Any

from . import registry
from .base import PlatformError

logger = logging.getLogger('workbuddy.platforms.dual_login')

DUAL_LOGIN_LABEL = '一次验证码登录两个平台'
PAIR_ORDER: dict[str, tuple[str, str]] = {
    'officeace': ('officeace', 'codearts'),
    'codearts': ('codearts', 'officeace'),
}
PLATFORMS = ('officeace', 'codearts')

SESSION_TTL = 30 * 60          # 整个双登录会话最长保留（秒）
KEEP_DONE = 600                # 终态后保留多久供客户端轮询
_MAX_PENDING = 4               # 同时挂起的双登录会话上限
_MAX_CALLBACK_LEN = 16 * 1024

_sessions: dict[str, dict[str, Any]] = {}
_lock = threading.Lock()


def _now() -> float:
    return time.time()


def _label(platform: str) -> str:
    adapter = registry.get(platform)
    return str(getattr(adapter, 'label', '') or platform)


def _new_platform(platform: str, role: str) -> dict[str, Any]:
    return {
        'platform': platform,
        'role': role,
        'status': 'idle',
        'login_id': '',
        'url': '',
        'callback_url': '',
        'expires_in': 0,
        'account': None,
        'message': '',
        'started_at': 0.0,
        'finished_at': 0.0,
    }


def _prune(now: float) -> None:
    for key, session in list(_sessions.items()):
        status = str(session.get('status') or '')
        last = float(session.get('updated') or session.get('created') or now)
        if status == 'pending':
            if now - float(session.get('created') or now) > SESSION_TTL:
                _expire_session(session)
            continue
        if now - last > KEEP_DONE:
            _sessions.pop(key, None)


def _expire_session(session: dict[str, Any]) -> None:
    """整个会话超时：把仍在等待的平台标成 timeout 并收尾。"""
    first = session['platforms'][session['order'][0]]
    second = session['platforms'][session['order'][1]]
    for item in (first, second):
        if item['status'] in ('pending', 'exchanging', 'idle'):
            item['status'] = 'timeout'
            item['message'] = item['message'] or '授权超时，请重新发起登录'
            if item['login_id']:
                _cancel_platform(item['platform'], item['login_id'])
    if first['status'] in ('success', 'exists'):
        session['status'] = 'partial'
        text = (f'{_label(second["platform"])} 授权超时，可单独登录'
                f'（{_label(first["platform"])} 登录已成功）')
        session['message'] = text
    else:
        session['status'] = 'failed'
        session['message'] = first['message'] or '授权超时，请重新发起登录'
    session['stage'] = 'done'
    session['current'] = None
    session['updated'] = _now()


def _call_start(platform: str, realm: str, mode: str, *,
                skip_existing: bool) -> dict[str, Any]:
    adapter = registry.get(platform)
    if adapter is None:
        raise PlatformError(f'{platform} 平台未注册', status=500,
                            code='platform_missing')
    starter = getattr(adapter, 'login_start', None)
    if not callable(starter):
        raise PlatformError(f'{platform} 不支持网页登录', status=400,
                            code='login_unsupported')
    kwargs: dict[str, Any] = {}
    try:
        params = inspect.signature(starter).parameters
    except (TypeError, ValueError):
        params = {}
    if 'realm' in params:
        kwargs['realm'] = realm
    if 'mode' in params:
        kwargs['mode'] = mode
    if 'skip_existing' in params or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        kwargs['skip_existing'] = skip_existing
    return starter(**kwargs) or {}


def _call_poll(platform: str, login_id: str) -> dict[str, Any]:
    adapter = registry.get(platform)
    poller = getattr(adapter, 'login_poll', None) if adapter is not None else None
    if not callable(poller):
        raise PlatformError(f'{platform} 不支持网页登录', status=400,
                            code='login_unsupported')
    return poller(login_id) or {}


def _cancel_platform(platform: str, login_id: str) -> None:
    if not login_id:
        return
    adapter = registry.get(platform)
    canceller = getattr(adapter, 'login_cancel', None) if adapter is not None else None
    if not callable(canceller):
        return
    try:
        canceller(login_id)
    except Exception:  # noqa: BLE001 —— 清理失败不该影响结果返回
        logger.debug('dual login cancel failed for %s', platform, exc_info=True)


def _start_platform(session: dict[str, Any], platform: str, *,
                    skip_existing: bool) -> bool:
    """启动一个平台登录；成功返回 True。失败时把状态写到 platform 项上。"""
    item = session['platforms'][platform]
    try:
        started = _call_start(platform, str(session.get('realm') or 'cn'),
                              str(session.get('mode') or 'qr'),
                              skip_existing=skip_existing)
    except PlatformError as exc:
        item['status'] = 'failed'
        item['message'] = exc.message
        item['finished_at'] = _now()
        return False
    except Exception as exc:  # noqa: BLE001
        item['status'] = 'failed'
        item['message'] = f'发起登录失败：{exc}'
        item['finished_at'] = _now()
        return False
    item['status'] = 'pending'
    item['login_id'] = str(started.get('login_id') or '')
    item['url'] = str(started.get('url') or '')
    item['callback_url'] = str(started.get('callback_url') or '')
    item['expires_in'] = int(started.get('expires_in') or 0)
    item['message'] = str(started.get('message') or '')
    item['started_at'] = _now()
    session['current'] = platform
    return True


def _finish_platform(item: dict[str, Any], result: dict[str, Any]) -> None:
    raw_status = str(result.get('status') or 'pending').strip().lower()
    message = str(result.get('message') or '')
    if raw_status == 'success':
        account = result.get('account')
        item['account'] = account if isinstance(account, dict) else None
        if bool(result.get('existing')):
            item['status'] = 'exists'
            item['message'] = message or '已有同身份账号记录，未覆盖已存在账号'
        else:
            item['status'] = 'success'
            item['message'] = message or '登录成功'
        item['finished_at'] = _now()
        return
    if raw_status in ('error', 'failed', 'needs_bind'):
        item['status'] = 'failed'
        item['message'] = message or '登录失败'
        item['finished_at'] = _now()
        return
    if raw_status in ('expired', 'timeout'):
        item['status'] = 'timeout'
        item['message'] = message or '授权超时，请重新发起登录'
        item['finished_at'] = _now()
        return
    # pending / exchanging：仍然等待。
    item['status'] = raw_status if raw_status in ('pending', 'exchanging') else 'pending'
    if message:
        item['message'] = message


def _log_status(session: dict[str, Any]) -> None:
    """只记状态，不记授权 URL / 登录码 / 任何凭据。"""
    logger.info('dual login %s entry=%s stage=%s status=%s order=%s',
                session.get('id'), session.get('entry'), session.get('stage'),
                session.get('status'), '->'.join(session.get('order') or ()))


def _finalize(session: dict[str, Any], status: str, message: str) -> None:
    session['status'] = status
    session['message'] = message
    session['stage'] = 'done'
    session['current'] = None
    session['updated'] = _now()
    for platform in session['order']:
        item = session['platforms'][platform]
        if item['login_id']:
            _cancel_platform(platform, item['login_id'])
    _log_status(session)


def _advance(session: dict[str, Any]) -> dict[str, Any]:
    """推进状态机，返回安全视图。调用方持 session['lock']。"""
    if session['status'] != 'pending':
        return _view(session)
    if _now() - float(session.get('created') or 0) > SESSION_TTL:
        _expire_session(session)
        return _view(session)

    order = session['order']
    first_name, second_name = order[0], order[1]
    first = session['platforms'][first_name]
    second = session['platforms'][second_name]

    current_name = first_name if session.get('stage') == 'first' else second_name
    current = session['platforms'][current_name]

    if current['status'] in ('pending', 'exchanging'):
        try:
            result = _call_poll(current_name, str(current['login_id'] or ''))
        except PlatformError as exc:
            if exc.status in (400, 401, 404, 410):
                current['status'] = 'failed'
                current['message'] = exc.message
                current['finished_at'] = _now()
            else:
                # 暂时性错误：保留 pending，等下一次轮询。
                current['message'] = exc.message
                session['updated'] = _now()
                return _view(session)
        except Exception as exc:  # noqa: BLE001
            current['message'] = f'查询登录状态失败：{exc}'
            session['updated'] = _now()
            return _view(session)
        else:
            _finish_platform(current, result)
            session['updated'] = _now()

    if current['status'] in ('pending', 'exchanging'):
        return _view(session)

    if current_name == first_name:
        if first['status'] != 'success':
            _finalize(session, 'failed',
                      first['message'] or '第一个平台登录失败，请重新发起')
            return _view(session)
        # 第一个平台成功：保持它的浏览器窗口不关，用同一 profile 启动第二个。
        session['stage'] = 'second'
        session['current'] = second_name
        session['updated'] = _now()
        if not _start_platform(session, second_name, skip_existing=True):
            text = (f'{_label(second_name)} 未启动登录，可单独登录'
                    f'（{_label(first_name)} 登录已成功）')
            _finalize(session, 'partial', text)
            return _view(session)
        return _view(session)

    # 第二个平台已到终态：无论成功、已存在、失败还是超时，第一个平台都保留。
    if second['status'] == 'success':
        _finalize(session, 'success',
                  f'{_label(first_name)} 与 {_label(second_name)} 均已登录')
    elif second['status'] == 'exists':
        text = (f'{_label(second_name)} 已有同身份账号记录，未覆盖已存在账号'
                f'（{_label(first_name)} 登录已成功）')
        _finalize(session, 'partial', text)
    elif second['status'] == 'timeout':
        text = (f'{_label(second_name)} 授权超时，可单独登录'
                f'（{_label(first_name)} 登录已成功）')
        _finalize(session, 'partial', text)
    elif second['status'] == 'cancelled':
        text = (f'{_label(second_name)} 已取消，可单独登录'
                f'（{_label(first_name)} 登录已成功）')
        _finalize(session, 'partial', text)
    else:
        text = (f'{_label(second_name)} 授权未完成，可单独登录'
                f'（{_label(first_name)} 登录已成功）')
        _finalize(session, 'partial', text)
    return _view(session)


def _public_platform(item: dict[str, Any]) -> dict[str, Any]:
    return {
        'platform': item['platform'],
        'label': _label(item['platform']),
        'role': item['role'],
        'status': item['status'],
        'message': item['message'],
        'account': item['account'],
    }


def _view(session: dict[str, Any]) -> dict[str, Any]:
    order = list(session['order'])
    current = None
    if session['status'] == 'pending' and session.get('current'):
        item = session['platforms'][session['current']]
        current = {
            'platform': item['platform'],
            'label': _label(item['platform']),
            'role': item['role'],
            'login_id': item['login_id'],
            'url': item['url'],
            'callback_url': item['callback_url'],
            'expires_in': item['expires_in'],
        }
    message = str(session.get('message') or '')
    if not message and session['status'] == 'pending':
        active = session['platforms'].get(session.get('current') or order[0])
        message = str(active.get('message') or '') if active else ''
        if not message:
            message = '请在隔离窗口中完成授权'
    return {
        'dual_id': session['id'],
        'entry': session['entry'],
        'order': order,
        'label': DUAL_LOGIN_LABEL,
        'stage': session['stage'],
        'status': session['status'],
        'done': session['status'] != 'pending',
        'message': message,
        'current': current,
        'platforms': [_public_platform(session['platforms'][name])
                      for name in order],
        'expires_in': max(0, int(float(session.get('created') or 0)
                                  + SESSION_TTL - _now())),
    }


def _find(dual_id: str) -> dict[str, Any]:
    with _lock:
        _prune(_now())
        session = _sessions.get(str(dual_id or '').strip())
    if session is None:
        raise PlatformError('双平台登录会话不存在或已过期，请重新发起',
                            status=404, code='login_not_found')
    return session


def start(platform: str, realm: str = 'cn', mode: str = 'qr') -> dict[str, Any]:
    """发起一次双平台串行登录。入口决定先后顺序。"""
    entry = str(platform or '').strip().lower()
    order = PAIR_ORDER.get(entry)
    if order is None:
        raise PlatformError('双平台登录只支持从 officeace 或 codearts 入口发起',
                            status=400, code='invalid_platform')
    dual_id = uuid.uuid4().hex
    now = _now()
    first, second = order
    session: dict[str, Any] = {
        'id': dual_id,
        'entry': entry,
        'realm': str(realm or 'cn').strip().lower() or 'cn',
        'mode': str(mode or 'qr').strip().lower() or 'qr',
        'order': [first, second],
        'stage': 'first',
        'status': 'pending',
        'message': '',
        'current': first,
        'created': now,
        'updated': now,
        'lock': threading.Lock(),
        'platforms': {
            first: _new_platform(first, 'first'),
            second: _new_platform(second, 'second'),
        },
    }
    with _lock:
        _prune(now)
        pending = sum(1 for item in _sessions.values()
                      if item.get('status') == 'pending')
        if pending >= _MAX_PENDING:
            raise PlatformError('同时进行的登录会话过多，请稍后重试',
                                status=429, code='too_many_logins')
        _sessions[dual_id] = session

    with session['lock']:
        if not _start_platform(session, first, skip_existing=False):
            item = session['platforms'][first]
            _finalize(session, 'failed',
                      item['message'] or '第一个平台登录启动失败')
        _log_status(session)
        return _view(session)


def poll(dual_id: str) -> dict[str, Any]:
    session = _find(dual_id)
    with session['lock']:
        return _advance(session)


def _intermediate_redirect(raw: str) -> str:
    """从 CodeArts 第一次回调里取出要浏览器继续跳转的 `redirect`。

    只接受绝对 http/https 地址；其它值一律当没有，避免把任意 location
    交给本机登录器去跳转。
    """
    try:
        parts = urllib.parse.urlsplit(raw)
        params = urllib.parse.parse_qs(parts.query, keep_blank_values=True)
        target = str((params.get('redirect') or [''])[0]).strip()
        parsed = urllib.parse.urlsplit(target)
        if parsed.scheme not in ('http', 'https') or not parsed.netloc:
            return ''
        if len(target) > 4096 or '\r' in target or '\n' in target:
            return ''
        return target
    except ValueError:
        return ''


def submit_callback(dual_id: str, platform: str, login_id: str,
                    callback: str, form_body: str = '') -> dict[str, Any]:
    session = _find(dual_id)
    name = str(platform or '').strip().lower()
    with session['lock']:
        if session['status'] != 'pending':
            raise PlatformError('双平台登录会话已结束', status=410,
                                code='login_finished')
        item = session['platforms'].get(name)
        if item is None:
            raise PlatformError('平台不在本次双平台登录范围内', status=400,
                                code='invalid_platform')
        if session.get('current') != name:
            raise PlatformError('当前还没有轮到该平台授权', status=409,
                                code='login_out_of_order')
        expected = str(item.get('login_id') or '')
        given = str(login_id or '').strip()
        if given and expected and given != expected:
            raise PlatformError('回调不属于当前登录会话', status=409,
                                code='login_id_mismatch')
        adapter = registry.get(name)
        submitter = getattr(adapter, 'login_submit_callback', None) \
            if adapter is not None else None
        if not callable(submitter):
            raise PlatformError(f'{_label(name)} 不支持提交登录回调',
                                status=400, code='callback_unsupported')
        raw = str(callback or '').strip()
        if not raw:
            raise PlatformError('缺少回调地址', status=400,
                                code='callback_required')
        form = str(form_body or '').strip()
        if form and '?' not in raw and '=' in form:
            raw = raw + '?' + form
        if len(raw) > _MAX_CALLBACK_LEN:
            raise PlatformError('回调内容过长', status=400,
                                code='callback_too_long')
        try:
            submitter(expected or given, raw)
        except PlatformError as exc:
            # CodeArts 的 Portal 会回调两次：第一次只带 `secret` + `redirect`
            # （不带 code），负责把浏览器再跳到登录页；第二次才带 code。
            # 登录模块在抛错前已经记下了 secret（ticket 兜底可继续轮询），
            # 这里不能把第一次当成失败：登录器需要拿到 redirect 去回 302，
            # 并且保持监听等第二次回调。
            if name == 'codearts' and exc.code == 'login_no_credential':
                redirect = _intermediate_redirect(raw)
                if redirect:
                    view = _advance(session)
                    view['browser_redirect'] = redirect
                    return view
            raise
        return _advance(session)


def cancel(dual_id: str) -> dict[str, Any]:
    session = _find(dual_id)
    with session['lock']:
        if session['status'] == 'pending':
            for name in session['order']:
                item = session['platforms'][name]
                if item['status'] in ('pending', 'exchanging', 'idle'):
                    item['status'] = 'cancelled'
                    item['message'] = '已取消'
                    item['finished_at'] = _now()
            _finalize(session, 'cancelled', '已取消双平台登录')
        return _view(session)
