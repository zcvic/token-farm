"""QuWork 网页登录：手机号 + 短信验证码（**登录即注册**）。

只有一条入口（QuWork 没有扫码授权页）：

  ① `POST /api/sendVerifyCode`（form-urlencoded `phone=&type=login`）发码；
  ② `POST /api/user/client/login`（JSON）用验证码换 `token` + `llm_token`；
  ③ 落盘账号（`adapter.import_account`，与手工导入共用一条路径）。

三条踩过的坑，全部来自真机（magpie-quwork / dsh-connect-quwork）：

  · `aliyun_captcha` **不是必需的**：客户端那套滑块是前端 UX，服务端没强校验。
    但**不能带** `X-QurWork-*` 客户端头 —— 带上会要求滑块，不带就是
    「验证码发送成功」；
  · 发码端点只认 form（`phone` / `type`），JSON 会被拒；
  · 「验证码发送过于频繁」是**业务回执**，必须如实传回给用户，不能吞。

会话只存内存（进程重启要重新发码）。同会话 60 秒内只发一次、最多 5 次；
连续输错 5 次作废。
"""
from __future__ import annotations

import hashlib
import math
import platform
import re
import sys
import threading
import time
import uuid
from typing import Any

from .. import registry
from ..base import PlatformError
from . import client

__all__ = ['start', 'poll', 'cancel', 'send_code', 'submit_code',
           'device_identifier', 'CODE_TTL']

CODE_TTL = 900                  # 等短信 + 输码的有效期（秒）
_KEEP_DONE = 300                # 终态后保留多久供前端轮询（秒）
_MAX_PENDING = 8                # 同时挂起的登录会话上限
_SMS_COOLDOWN = 60              # 同一会话两次发码的最小间隔（秒）
_SMS_MAX_SENDS = 5              # 同一会话最多发几条短信
_CODE_MAX_FAILURES = 5          # 连续输错几次后作废会话
_PHONE_RE = re.compile(r'^1[3-9]\d{9}$')

_sessions: dict[str, dict[str, Any]] = {}
_lock = threading.Lock()
_device: str = ''


def _now() -> float:
    return time.time()


def _machine_guid() -> str:
    if sys.platform != 'win32':
        return ''
    try:
        import winreg  # noqa: PLC0415 —— 仅 Windows 存在
    except ImportError:  # pragma: no cover
        return ''
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r'SOFTWARE\Microsoft\Cryptography') as key:
            value, _ = winreg.QueryValueEx(key, 'MachineGuid')
    except OSError:
        return ''
    return str(value or '').strip()


def device_identifier() -> str:
    """`sha256("quwork-sha256-v1:" + 机器标识)`。

    参考实现把 SMBIOS UUID 与 MachineGuid 一起纳入哈希；服务端拿不到 SMBIOS
    时只用 MachineGuid（全 0 / 全 F 视为厂商未写入 ⇒ 跳过）。这里的进程是
    **服务端**，所以拿到的是服务器的设备标识——对「按设备发码 / 限流」这类
    风控只是尽力对齐，不假装是用户本机。
    """
    global _device
    if _device:
        return _device
    candidates = [str(_machine_guid()).strip().lower()]
    if not candidates[0] or set(candidates[0]) <= {'0', 'f'}:
        candidates = [f'{platform.node()}-{sys.platform}'.lower()]
    seed = '|'.join(item for item in candidates if item) or 'no-source'
    _device = hashlib.sha256(f'quwork-sha256-v1:{seed}'.encode('utf-8')).hexdigest()
    return _device


def _prune(now: float) -> None:
    for key, session in list(_sessions.items()):
        status = str(session.get('status') or '')
        if status in ('pending', 'exchanging'):
            if now - float(session.get('created') or now) > CODE_TTL + _KEEP_DONE:
                _sessions.pop(key, None)
            continue
        if now - float(session.get('updated') or now) > _KEEP_DONE:
            _sessions.pop(key, None)


def _mask_phone(phone: str) -> str:
    text = str(phone or '')
    return f'{text[:3]}****{text[-4:]}' if len(text) >= 7 else text


def normalize_phone(phone: object) -> str:
    """只支持大陆手机号（上游固定 `ccode=86`）。"""
    text = ''.join(ch for ch in str(phone or '').strip() if ch not in ' -()')
    for prefix in ('+86', '0086', '86'):
        if text.startswith(prefix) and len(text) > len(prefix):
            text = text[len(prefix):]
            break
    if not text:
        raise PlatformError('请先填写手机号', status=400, code='missing_phone')
    if not _PHONE_RE.match(text):
        raise PlatformError('手机号格式不正确（需要 11 位大陆手机号）',
                            status=400, code='invalid_phone')
    return text


def _view(session: dict) -> dict:
    now = _now()
    sent_at = float(session.get('code_sent_at') or 0)
    cooldown = max(0, int(math.ceil(sent_at + _SMS_COOLDOWN - now))) if sent_at else 0
    return {
        'login_id': str(session.get('id') or ''),
        'status': str(session.get('status') or 'pending'),
        'message': str(session.get('message') or ''),
        'account': session.get('account'),
        'realm': 'cn',
        # QuWork 没有二维码 / 授权页：这两个字段固定空，前端据此不画扫码块。
        'qr': '',
        'url': '',
        'mode': str(session.get('mode') or 'sms'),
        'needs_bind': False,
        'code_sent': bool(session.get('code_sent_at')),
        'retry_after': cooldown,
        'phone': _mask_phone(str(session.get('phone') or '')),
    }


def _set_status(login_id: str, status: str, message: str = '',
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


def _finish(login_id: str, info: dict) -> dict:
    adapter = registry.get('quwork')
    if adapter is None:
        message = 'QuWork 平台未注册'
        _set_status(login_id, 'error', message)
        raise PlatformError(message, status=500, code='platform_missing')
    user = info.get('user') if isinstance(info.get('user'), dict) else {}
    try:
        account = adapter.import_account({
            'llmToken': str(info.get('llmToken') or ''),
            'token': str(info.get('token') or ''),
            'expire': info.get('expire') or 0,
            'phone': str(user.get('phone') or user.get('mobile') or ''),
            'nickname': str(user.get('nickname') or user.get('name') or ''),
            'source': 'web',
        })
    except PlatformError as exc:
        _set_status(login_id, 'error', exc.message)
        raise
    except Exception as exc:  # noqa: BLE001 —— 落盘异常也要让前端看到原因
        message = f'登录成功但账号保存失败：{exc}'
        _set_status(login_id, 'error', message)
        raise PlatformError(message, status=500,
                            code='login_save_failed') from exc
    _set_status(login_id, 'success', '登录成功', account=account)
    return _view(_sessions.get(login_id) or {})


def start(mode: str = 'sms') -> dict:
    """建一个验证码会话。QuWork 只有短信登录，`mode` 只为统一签名。"""
    now = _now()
    login_id = uuid.uuid4().hex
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
            'mode': 'sms',
            'status': 'pending',
            'message': '填写手机号并获取验证码',
            'phone': '',
            'code_sent_at': 0.0,
            'sms_sends': 0,
            'code_failures': 0,
            'sending': False,
            'account': None,
            'created': now,
            'updated': now,
        }
        return {**_view(_sessions[login_id]), 'expires_in': CODE_TTL}


def _require(login_id: str) -> dict:
    with _lock:
        session = _sessions.get(login_id)
        if session is None:
            raise PlatformError('登录会话不存在或已过期，请重新发起',
                                status=404, code='login_not_found')
        if str(session.get('status') or '') == 'exchanging':
            raise PlatformError('正在处理上一步，请稍候', status=429,
                                code='login_busy')
        return dict(session)


def poll(login_id: str) -> dict:
    login_id = str(login_id or '').strip()
    with _lock:
        session = _sessions.get(login_id)
        if session is None:
            raise PlatformError('登录会话不存在或已过期，请重新发起',
                                status=404, code='login_not_found')
        if str(session.get('status') or '') in ('pending', 'exchanging') \
                and _now() - float(session.get('created') or 0) > CODE_TTL:
            session['status'] = 'expired'
            session['message'] = '登录已超时，请重新发起'
            session['updated'] = _now()
        return _view(session)


def cancel(login_id: str) -> bool:
    with _lock:
        return _sessions.pop(str(login_id or '').strip(), None) is not None


def send_code(login_id: str, phone: object) -> dict:
    login_id = str(login_id or '').strip()
    session = _require(login_id)
    with _lock:
        current = _sessions.get(login_id)
        if current is None:
            raise PlatformError('登录会话不存在或已过期，请重新发起',
                                status=404, code='login_not_found')
        if current.get('sending'):
            raise PlatformError('验证码正在发送，请稍候', status=429,
                                code='login_busy')
        now = _now()
        sent_at = float(current.get('code_sent_at') or 0)
        if sent_at and now - sent_at < _SMS_COOLDOWN:
            wait = int(math.ceil(sent_at + _SMS_COOLDOWN - now))
            raise PlatformError(f'请 {wait} 秒后再获取验证码', status=429,
                                code='sms_cooldown', retry_after=wait)
        if int(current.get('sms_sends') or 0) >= _SMS_MAX_SENDS:
            raise PlatformError('验证码发送次数过多，请重新发起登录',
                                status=429, code='sms_limit')
        normalized = normalize_phone(phone or session.get('phone'))
        current['sending'] = True
        current['updated'] = now

    try:
        _send(normalized)
    except PlatformError:
        with _lock:
            current = _sessions.get(login_id)
            if current is not None:
                current['sending'] = False
                current['updated'] = _now()
        raise

    with _lock:
        current = _sessions.get(login_id)
        if current is None:
            raise PlatformError('登录会话不存在或已过期，请重新发起',
                                status=404, code='login_not_found')
        current['sending'] = False
        current['phone'] = normalized
        current['code_sent_at'] = _now()
        current['sms_sends'] = int(current.get('sms_sends') or 0) + 1
        current['code_failures'] = 0
        current['message'] = '验证码已发送，请查收短信'
        current['updated'] = _now()
        return _view(current)


def _send(phone: str) -> None:
    """同步入口：路由层已经把 `send_code` 放进线程里跑。"""
    import asyncio  # noqa: PLC0415

    asyncio.run(client.send_verify_code(phone))


def submit_code(login_id: str, code: object) -> dict:
    login_id = str(login_id or '').strip()
    text = str(code or '').strip()
    if not text:
        raise PlatformError('请输入验证码', status=400, code='missing_code')
    session = _require(login_id)
    with _lock:
        current = _sessions.get(login_id)
        if current is None:
            raise PlatformError('登录会话不存在或已过期，请重新发起',
                                status=404, code='login_not_found')
        if int(current.get('code_failures') or 0) >= _CODE_MAX_FAILURES:
            raise PlatformError('验证码错误次数过多，请重新发起登录',
                                status=429, code='code_failures')
        if not current.get('code_sent_at'):
            raise PlatformError('还没有发送验证码，请先点「获取验证码」',
                                status=400, code='code_not_sent')
        phone = str(current.get('phone') or '')
        if not phone:
            raise PlatformError('请先填写手机号并获取验证码', status=400,
                                code='missing_phone')
        current['status'] = 'exchanging'
        current['message'] = '正在校验验证码…'
        current['updated'] = _now()

    try:
        info = _login(phone, text)
    except PlatformError as exc:
        with _lock:
            current = _sessions.get(login_id)
            if current is not None:
                failures = int(current.get('code_failures') or 0) + 1
                current['code_failures'] = failures
                current['status'] = 'pending'
                current['message'] = (exc.message or '验证码不正确，请重试')
                current['updated'] = _now()
                if failures >= _CODE_MAX_FAILURES:
                    current['status'] = 'error'
                    current['message'] = '验证码错误次数过多，请重新发起登录'
        raise

    return _finish(login_id, info)


def _login(phone: str, code: str) -> dict:
    import asyncio  # noqa: PLC0415

    return asyncio.run(client.login_with_code(phone, code,
                                             device_identifier()))