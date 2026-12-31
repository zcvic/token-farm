"""Meoo（秒悟）平台适配器。

与 BAILU / MoBook 同构：本文件只负责**策略**，协议在 `client.py`。

  · 选号 / 并发 / 目录由 `GatewayAdapter` 提供；
  · 三段凭据：个人 AK（`apiKey`，身份 / 积分）、项目 AK（`projectAk`，模型网关）、
    网页 Cookie（可选，每日登录积分 / 签到）；
  · 对话走 OpenAI 兼容网关（项目 AK），缺项目 AK 时用个人 AK 现场开通并落盘；
  · 签到只有网页 Cookie 能做——设备授权拿不到它，没有就明确说不可用，绝不伪造。

Meoo 单区域平台（`realm_aware=False`）。`checkin_eligible` 只看有没有 Cookie。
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


class MeooAdapter(GatewayAdapter):
    name = 'meoo'
    label = 'Meoo（秒悟）'
    store = store.STORE
    client = client
    catalog = catalog
    C = C

    supports_checkin = True
    supports_cookie_import = True
    supports_key_import = True
    # 个人 AK / 项目 AK / 网页 Cookie 三段凭据，导入弹窗按段分框。
    import_fields = ('key', 'project_ak', 'cookie')
    supports_web_login = False
    realm_aware = False
    homepage = 'https://meoo.com'

    def __init__(self) -> None:
        super().__init__()
        self._credits: dict[str, tuple[float, dict]] = {}

    # ── 凭据 ──────────────────────────────────────────────
    def _auth(self, account: dict) -> dict:
        uid = str(account.get('uid') or '')

        def _persist(project_ak: str, project: str) -> None:
            try:
                store.patch_account(uid, {'projectAk': project_ak,
                                          'project': project})
            except (FileNotFoundError, ValueError, OSError):
                pass

        return {
            'key': str(account.get('projectAk') or '').strip(),
            'projectAk': str(account.get('projectAk') or '').strip(),
            'apiKey': str(account.get('apiKey') or '').strip(),
            'cookie': str(account.get('cookie') or '').strip(),
            'userId': str(account.get('userId') or '').strip(),
            'project': str(account.get('project') or '').strip(),
            'defaultProject': str(account.get('defaultProject') or '').strip(),
            'onProjectAk': _persist,
        }

    def _credential(self, account: dict) -> str:
        # 能不能对话：有项目 AK 直接可以；只有个人 AK 也能现场开通项目 AK。
        return (str(account.get('projectAk') or '').strip()
                or str(account.get('apiKey') or '').strip())

    @staticmethod
    def _cookie_of(account: dict) -> str:
        return str(account.get('cookie') or '').strip()

    def checkin_eligible(self, account: dict) -> bool:
        # 批量签到传进来的是 `public_account`（没有明文 cookie），所以还要认
        # `has_cookie` / `has_console_token` 能力位。
        return bool(self._cookie_of(account)
                    or account.get('has_cookie') is True
                    or account.get('has_console_token') is True)

    # ── 导入 ──────────────────────────────────────────────
    def import_account(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise PlatformError('账号必须是 JSON 对象', status=400,
                                code='invalid_account')
        raw = payload.get('account') if isinstance(payload.get('account'), dict) \
            else payload
        api_key = store.normalize_key(
            _pick(raw, 'apiKey', 'api_key', 'key', 'token', 'personalAk'))
        project_ak = store.normalize_key(
            _pick(raw, 'projectAk', 'project_ak', 'meooProjectApiKey'))
        cookie = store.normalize_cookie(_pick(raw, 'cookie', 'console_token'))
        user_id = _pick(raw, 'userId', 'user_id', 'uid')
        if not api_key and not project_ak and not cookie:
            raise PlatformError(
                '需要提供 Meoo 个人 AK（meoo_ak_…）、项目 AK 或网页 Cookie',
                status=400, code='invalid_account')
        try:
            uid = store.safe_id(
                user_id
                or _pick(raw, 'accountId')
                or self._resolve_uid(api_key, project_ak, cookie))
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account') from exc

        old = store.read_account(uid) or {}
        account = {
            **old,
            'uid': uid,
            'apiKey': api_key or str(old.get('apiKey') or ''),
            'projectAk': project_ak or str(old.get('projectAk') or ''),
            'cookie': cookie or str(old.get('cookie') or ''),
            'userId': user_id or str(old.get('userId') or ''),
            'name': _pick(raw, 'name') or str(old.get('name') or ''),
            'nickname': _pick(raw, 'nickname', 'username', 'displayName')
            or str(old.get('nickname') or ''),
            'email': _pick(raw, 'email') or str(old.get('email') or ''),
            'proxy': _pick(raw, 'proxy', 'egress') or str(old.get('proxy') or ''),
            'source': _pick(raw, 'source') or str(old.get('source') or 'manual'),
            'lastRefreshError': '',
            'loginState': '正常',
        }
        self._credits.pop(uid, None)
        return store.public_account(store.save_account(account))

    def _resolve_uid(self, api_key: str, project_ak: str, cookie: str) -> str:
        for account in store.list_accounts():
            existing = str(account.get('uid') or '')
            if not existing:
                continue
            if api_key and str(account.get('apiKey') or '') == api_key:
                return existing
            if project_ak and str(account.get('projectAk') or '') == project_ak:
                return existing
            if cookie and str(account.get('cookie') or '') == cookie:
                return existing
        return store.derive_uid(api_key or project_ak or cookie)

    # ── 刷新 / 探活 ───────────────────────────────────────
    async def refresh_account(self, account_id: str, *,
                              force: bool = False) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        api_key = str(account.get('apiKey') or '').strip()
        cookie = self._cookie_of(account)
        if not api_key and not cookie and not account.get('projectAk'):
            raise PlatformError('Meoo 账号缺少凭据', status=401,
                                code='login_expired')
        timeout = runtime_settings.credits_timeout(self.name)
        proxy = self._proxy_for(account)
        patch: dict[str, Any] = {'refreshedAt': store.iso_from_epoch(time.time())}
        invalid = False

        if api_key:
            try:
                who = await client.fetch_identity(
                    {'apiKey': api_key, 'cookie': cookie}, proxy=proxy,
                    timeout=timeout)
            except PlatformError as exc:
                if exc.status == 401:
                    invalid = True
                    patch['loginState'] = '登录已失效'
                    patch['lastRefreshError'] = exc.message[:200]
            else:
                patch['loginState'] = '正常'
                patch['lastRefreshError'] = ''
                user_id = str(who.get('userId') or who.get('id')
                              or who.get('user_id') or '')
                if user_id and not str(account.get('userId') or ''):
                    patch['userId'] = user_id
                nickname = str(who.get('username') or who.get('nickname')
                               or who.get('name') or '')
                if nickname and not str(account.get('nickname') or ''):
                    patch['nickname'] = nickname
                default_project = client.default_project_of(who)
                if default_project and not str(account.get('defaultProject') or ''):
                    patch['defaultProject'] = default_project

            # 缺项目 AK 时用个人 AK 现场开通（失败不致命，下次对话再试）。
            if not account.get('projectAk') and not invalid:
                try:
                    got = await client.ensure_project_ak(
                        api_key, str(patch.get('userId')
                                     or account.get('userId') or ''), proxy=proxy,
                        timeout=timeout,
                        last_project=str(account.get('project') or ''),
                        default_project=str(patch.get('defaultProject')
                                            or account.get('defaultProject') or ''))
                except PlatformError:
                    pass
                else:
                    if got.get('projectAk'):
                        patch['projectAk'] = got['projectAk']
                        patch['project'] = str(got.get('project') or '')

        if cookie:
            try:
                await client.point_grants(
                    {'cookie': cookie}, proxy=proxy, timeout=timeout)
            except PlatformError as exc:
                patch['consoleState'] = 'expired' if exc.status == 401 else 'error'
                patch['consoleError'] = exc.message[:200]
            else:
                patch['consoleState'] = 'ok'
                patch['consoleError'] = ''

        saved = store.patch_account(uid, patch)
        if invalid:
            raise PlatformError(patch.get('lastRefreshError') or 'Meoo 凭据已失效',
                                status=401, code='login_expired')
        return store.public_account(saved)

    # ── 签到 ──────────────────────────────────────────────
    async def checkin(self, account_id: str) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        cookie = self._cookie_of(account)
        if not cookie:
            raise PlatformError(
                '该账号没有网页 Cookie（设备授权拿不到它），无法领取每日登录积分。'
                '请在导入时粘贴网页 Cookie', status=400, code='no_cookie')
        timeout = runtime_settings.credits_timeout(self.name)
        proxy = self._proxy_for(account)
        try:
            result = await client.daily_login({'cookie': cookie}, proxy=proxy,
                                              timeout=timeout)
        except PlatformError as exc:
            if exc.status == 401:
                store.patch_account(uid, {'loginState': '登录已失效',
                                          'consoleState': 'expired'})
            self._write_checkin(uid, ok=False, reward=0, message=exc.message)
            return self._result(uid, ok=False, already=False, reward=0,
                                message=exc.message)

        if result.get('unsupported'):
            message = '该账号没有可用的网页 Cookie'
            self._write_checkin(uid, ok=False, reward=0, message=message)
            return self._result(uid, ok=False, already=False, reward=0,
                                message=message)
        if result.get('already'):
            message = '今日已签到'
            self._write_checkin(uid, ok=True, reward=0, message=message)
            return self._result(uid, ok=True, already=True, reward=0,
                                message=message)
        if result.get('granted'):
            reward = int(result.get('amount') or 0)
            message = f'签到成功 +{reward}' if reward else '签到成功'
            self._write_checkin(uid, ok=True, reward=reward, message=message)
            self._credits.pop(uid, None)
            return self._result(uid, ok=True, already=False, reward=reward,
                                message=message)
        message = '上游未发放今日积分（也没有已领标记）'
        self._write_checkin(uid, ok=False, reward=0, message=message)
        return self._result(uid, ok=False, already=False, reward=0,
                            message=message)

    def _result(self, uid: str, *, ok: bool, already: bool, reward: int,
                message: str) -> dict:
        return {
            'ok': ok, 'checked_in': ok, 'already': already,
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
        api_key = str(account.get('apiKey') or '').strip()
        cookie = self._cookie_of(account)
        if not api_key and not cookie:
            raise PlatformError('该账号没有个人 AK / 网页 Cookie，无法查询积分',
                                status=400, code='no_cookie')
        cached = self._credits.get(uid)
        if cached and cached[0] > time.time():
            return cached[1]
        timeout = runtime_settings.credits_timeout(self.name)
        proxy = self._proxy_for(account)

        amount: float | None = None
        used: float | None = None
        limit: float | None = None
        if api_key:
            data = await client.fetch_points({'apiKey': api_key}, proxy=proxy,
                                             timeout=timeout)
            amount = float(data['amount'])
            granted = data.get('total_granted')
            consumed = data.get('total_consumed')
            if (isinstance(granted, (int, float)) and not isinstance(granted, bool)
                    and granted > 0 and isinstance(consumed, (int, float))
                    and not isinstance(consumed, bool) and consumed >= 0):
                limit = float(granted)
                used = float(consumed)
        expires: list[dict] = []
        if cookie:
            try:
                grants = await client.point_grants({'cookie': cookie},
                                                   proxy=proxy, timeout=timeout)
            except PlatformError:
                grants = []
            window: dict[str, float] = {}
            for grant in grants:
                if grant.get('expires'):
                    window[grant['name']] = window.get(
                        grant['name'], 0.0) + float(grant['remaining'])
            for name, remaining in window.items():
                matching = next((g for g in grants
                                 if g.get('name') == name and g.get('expires')), None)
                if matching:
                    expires.append({'amount': remaining,
                                    'expire_at': int(matching['expires'])})
            if amount is None:
                amount = sum(float(g.get('remaining') or 0) for g in grants)

        total = float(amount or 0.0)
        cstate = account.get('checkin')
        checked_in = (isinstance(cstate, dict)
                      and str(cstate.get('checked_day') or '') == _today())
        out = {
            'uid': uid,
            'realm': store.STORE.realm,
            'credits': int(round(total)),
            'remain': total,
            'limit': limit,
            'used': used,
            'unit': 'credits',
            'expires': expires,
            'next_expire_at': min((e['expire_at'] for e in expires),
                                  default=None),
            'checkin_credits': None,
            'checked_in': checked_in,
            'checkin_included': True,
            'source': 'meoo/points',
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
        if str(account.get('apiKey') or '') or self._cookie_of(account):
            try:
                snap = await self.credits(account_id)
            except PlatformError as exc:
                out['errors'].append({'endpoint': 'points',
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


adapter = MeooAdapter()
