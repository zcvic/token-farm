"""MoBook（墨宝）平台适配器。

与 BAILU / Discovery 同构：本文件只负责**策略**，协议在 `client.py`。

  · 选号 / 并发 / 目录由 `GatewayAdapter` 提供；
  · 凭证两种：API Key 管对话 / 目录，网页 Cookie（`_tk` + `_uid`）管墨滴积分
    与签到；
  · 签到走 `/activity/getUserCheckinActivity` → `/activity/dailyCheckin`。

MoBook 单区域平台（`realm_aware=False`）。
"""
from __future__ import annotations

import time
from typing import Any

from .. import settings as runtime_settings
from ..base import PlatformError
from ..gateway import GatewayAdapter
from . import catalog, client, constants as C, store


def _pick(raw: dict, *keys: str) -> str:
    for key in keys:
        value = raw.get(key)
        if value not in (None, ''):
            return str(value).strip()
    return ''


def _today() -> str:
    return time.strftime('%Y-%m-%d')


class MoBookAdapter(GatewayAdapter):
    name = 'mobook'
    label = 'MoBook（墨宝）'
    store = store.STORE
    client = client
    catalog = catalog
    C = C

    supports_checkin = True
    supports_web_login = False
    supports_cookie_import = True
    supports_key_import = True
    import_fields = ('key', 'cookie')
    realm_aware = False
    homepage = 'https://mobook.me/login'

    def __init__(self) -> None:
        super().__init__()
        self._credits: dict[str, tuple[float, dict]] = {}

    # ── 凭据 ──────────────────────────────────────────────
    def _auth(self, account: dict) -> dict:
        return {'key': str(account.get('apiKey') or '').strip()}

    def _credential(self, account: dict) -> str:
        return str(account.get('apiKey') or '').strip()

    @staticmethod
    def _cookie_of(account: dict) -> str:
        return str(account.get('cookie') or '').strip()

    def _tk_uid(self, account: dict) -> tuple[str, str]:
        return store.parse_session(self._cookie_of(account))

    def checkin_eligible(self, account: dict) -> bool:
        if self._cookie_of(account):
            return True
        return account.get('has_console_token') is True

    # ── 导入 ──────────────────────────────────────────────
    def import_account(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise PlatformError('账号必须是 JSON 对象', status=400,
                                code='invalid_account')
        raw = payload.get('account') if isinstance(payload.get('account'), dict) \
            else payload
        api_key = store.normalize_key(
            _pick(raw, 'apiKey', 'api_key', 'key', 'secret'))
        cookie = store.normalize_cookie(
            _pick(raw, 'cookie', 'tk', 'token', 'session', 'console_token'))
        if not api_key and not cookie:
            raise PlatformError('需要提供 MoBook API Key 或网页 Cookie',
                                status=400, code='invalid_account')
        tk, uid_from_cookie = store.parse_session(cookie) if cookie else ('', '')
        if cookie and not uid_from_cookie:
            raise PlatformError(
                '只给 _tk 不够：请粘贴整段 Cookie（_tk=…; _uid=…），_uid 在'
                '同一个 Cookie 里', status=400, code='invalid_account')
        try:
            uid = store.safe_id(
                _pick(raw, 'uid') or self._resolve_uid(api_key, cookie))
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account') from exc

        old = store.read_account(uid) or {}
        account = {
            **old,
            'uid': uid,
            'apiKey': api_key or str(old.get('apiKey') or ''),
            'cookie': cookie or str(old.get('cookie') or ''),
            'name': _pick(raw, 'name') or str(old.get('name') or ''),
            'nickname': _pick(raw, 'nickname', 'displayName')
            or str(old.get('nickname') or ''),
            'email': _pick(raw, 'email') or str(old.get('email') or ''),
            'proxy': _pick(raw, 'proxy', 'egress') or str(old.get('proxy') or ''),
            'source': _pick(raw, 'source') or str(old.get('source') or 'manual'),
            'lastRefreshError': '',
            'loginState': '正常',
        }
        self._credits.pop(uid, None)
        return store.public_account(store.save_account(account))

    def _resolve_uid(self, api_key: str, cookie: str) -> str:
        for account in store.list_accounts():
            existing = str(account.get('uid') or '')
            if not existing:
                continue
            if api_key and str(account.get('apiKey') or '') == api_key:
                return existing
            if cookie and str(account.get('cookie') or '') == cookie:
                return existing
        return store.derive_uid(api_key or cookie)

    # ── 刷新 / 探活 ───────────────────────────────────────
    async def refresh_account(self, account_id: str, *,
                              force: bool = False) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        api_key = self._credential(account)
        tk, u = self._tk_uid(account)
        if not api_key and not tk:
            raise PlatformError('MoBook 账号缺少 API Key / 网页 Cookie',
                                status=401, code='login_expired')
        timeout = runtime_settings.credits_timeout(self.name)
        patch: dict[str, Any] = {'refreshedAt': store.iso_from_epoch(time.time())}
        key_invalid = False
        if api_key:
            try:
                await client.fetch_models({'key': api_key},
                                          proxy=self._proxy_for(account),
                                          timeout=timeout)
            except PlatformError as exc:
                if exc.status == 401:
                    key_invalid = True
                    patch['loginState'] = '登录已失效'
                    patch['lastRefreshError'] = exc.message[:200]
            else:
                patch['loginState'] = '正常'
                patch['lastRefreshError'] = ''

        cookie_invalid = False
        if tk:
            try:
                user = await client.fetch_user(tk, u,
                                               proxy=self._proxy_for(account),
                                               timeout=timeout)
            except PlatformError as exc:
                cookie_invalid = exc.status == 401
                patch['consoleState'] = 'expired' if cookie_invalid else 'error'
                patch['consoleError'] = exc.message[:200]
                if not api_key:
                    patch['loginState'] = '登录已失效'
                    patch['lastRefreshError'] = exc.message[:200]
            else:
                patch['consoleState'] = 'ok'
                patch['consoleError'] = ''
                nickname = str(user.get('name') or '')
                if nickname and not str(account.get('nickname') or ''):
                    patch['nickname'] = nickname
                mobile = str(user.get('mobile') or '')
                if mobile and not str(account.get('name') or ''):
                    patch['name'] = mobile

        saved = store.patch_account(uid, patch)
        if key_invalid or (cookie_invalid and not api_key):
            raise PlatformError(patch.get('lastRefreshError') or 'MoBook 凭据已失效',
                                status=401, code='login_expired')
        return store.public_account(saved)

    # ── 签到 ──────────────────────────────────────────────
    async def checkin(self, account_id: str) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        tk, u = self._tk_uid(account)
        if not tk:
            raise PlatformError('该账号没有绑定网页 Cookie，无法签到',
                                status=400, code='no_cookie')
        timeout = runtime_settings.credits_timeout(self.name)
        proxy = self._proxy_for(account)
        activity = await client.checkin_activity(tk, u, proxy=proxy,
                                                 timeout=timeout)
        if activity is None:
            return {
                'ok': False, 'checked_in': False, 'already': False,
                'credits': 0, 'earned_credit': 0, 'reward': 0,
                'message': '当前没有进行中的签到活动', 'uid': uid,
                'realm': store.STORE.realm,
            }
        if activity['claimedToday']:
            message = '今日已签到'
            self._write_checkin(uid, ok=True, reward=0, message=message)
            return {
                'ok': True, 'checked_in': True, 'already': True,
                'credits': 0, 'earned_credit': 0, 'reward': 0,
                'message': message, 'uid': uid, 'realm': store.STORE.realm,
            }

        try:
            await client.claim_checkin(tk, u, activity['activityId'],
                                       proxy=proxy, timeout=timeout)
        except PlatformError as exc:
            if exc.status == 401:
                store.patch_account(uid, {'loginState': '登录已失效',
                                          'consoleState': 'expired'})
            self._write_checkin(uid, ok=False, reward=0, message=exc.message)
            raise

        reward = int(activity.get('dailyAmount') or 0)
        message = '签到成功'
        self._write_checkin(uid, ok=True, reward=reward, message=message)
        self._credits.pop(uid, None)
        return {
            'ok': True, 'checked_in': True, 'already': False,
            'credits': 0, 'earned_credit': reward, 'reward': reward,
            'message': message, 'uid': uid, 'realm': store.STORE.realm,
        }

    @staticmethod
    def _write_checkin(uid: str, *, ok: bool, reward: int, message: str) -> None:
        try:
            store.patch_account(uid, {
                'checkin': {
                    'last_at': int(time.time()),
                    'last_result': 'ok' if ok else 'error',
                    'reward': reward,
                    'checked_day': _today() if ok else '',
                    'message': message[:200],
                },
            })
        except (FileNotFoundError, ValueError, OSError):
            pass

    # ── 积分 / 额度 ───────────────────────────────────────
    async def credits(self, account_id: str) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        tk, u = self._tk_uid(account)
        if not tk:
            raise PlatformError('该账号没有绑定网页 Cookie，无法查询墨滴',
                                status=400, code='no_cookie')
        cached = self._credits.get(uid)
        if cached and cached[0] > time.time():
            return cached[1]
        data = await client.fetch_balance(
            tk, u, proxy=self._proxy_for(account),
            timeout=runtime_settings.credits_timeout(self.name))
        cstate = account.get('checkin')
        checked_in = (isinstance(cstate, dict)
                      and str(cstate.get('checked_day') or '') == _today())
        out = {
            'uid': uid,
            'realm': store.STORE.realm,
            'credits': int(data['amount']),
            'remain': data['amount'],
            'limit': None,
            'used': None,
            'unit': 'credits',
            'expires': [],
            'next_expire_at': None,
            'checkin_credits': None,
            'checked_in': checked_in,
            'checkin_included': True,
            'source': 'mobook/point',
        }
        self._credits[uid] = (
            time.time() + runtime_settings.credits_ttl(self.name), out)
        return out

    async def usage(self, account_id: str) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        out: dict[str, Any] = {
            'uid': uid,
            'realm': store.STORE.realm,
            'session_usage': None,
            'entitlement': None,
            'errors': [],
        }
        if self._tk_uid(account)[0]:
            try:
                snap = await self.credits(account_id)
            except PlatformError as exc:
                out['errors'].append({'endpoint': 'point',
                                      'code': exc.code,
                                      'message': exc.message})
            else:
                out['session_usage'] = {'available': snap['remain'],
                                        'at': int(time.time())}
                out['entitlement'] = {'quota_known': True,
                                     'remaining': snap['remain']}
        if out['session_usage'] is None and self._credential(account):
            out['entitlement'] = {
                'quota_known': False,
                'api_key': store.mask(self._credential(account)),
            }
        return out


adapter = MoBookAdapter()
