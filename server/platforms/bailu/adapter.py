"""BAILU（白鹿）平台适配器。

与 Discovery / Runable 同构：本文件只负责**策略**，协议在 `client.py`。

  · 选号（权重 SWRR + LRU + 会话粘性）与单账号并发闸门由 `GatewayAdapter` 提供；
  · 凭证两种：API Key 管对话 / 目录，门户 Cookie 管积分 / 签到；
  · 签到 / 积分走门户页面（`var S`）与 `POST /api/auth`。

BAILU 单区域平台（`realm_aware=False`）。签到需要 Cap 人机验证 ticket：无
ticket 时尝试领取，被拒就如实报「需人机验证」，绝不伪造成功。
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


class BailuAdapter(GatewayAdapter):
    name = 'bailu'
    label = 'BAILU（白鹿）'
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
    homepage = 'https://bailucode.com'

    def __init__(self) -> None:
        super().__init__()
        self._credits: dict[str, tuple[float, dict]] = {}

    # ── 凭据 ──────────────────────────────────────────────
    def _auth(self, account: dict) -> dict:
        return {'key': str(account.get('apiKey') or '').strip()}

    def _credential(self, account: dict) -> str:
        """对话只需要 API Key：只有门户 Cookie 的账号不参与推理选号。"""
        return str(account.get('apiKey') or '').strip()

    @staticmethod
    def _cookie_of(account: dict) -> str:
        return str(account.get('cookie') or '').strip()

    def checkin_eligible(self, account: dict) -> bool:
        """只有绑了门户 Cookie 的账号才有签到 / 积分可做。"""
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
            _pick(raw, 'apiKey', 'api_key', 'key', 'token', 'secret'))
        cookie = store.normalize_cookie(
            _pick(raw, 'cookie', 'portal_cookie', 'console_token', 'session'))
        if not api_key and not cookie:
            raise PlatformError('需要提供 BAILU API Key 或门户 Cookie',
                                status=400, code='invalid_account')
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
        ticket = _pick(raw, 'captchaTicket', 'captcha_ticket')
        if ticket:
            account['captchaTicket'] = ticket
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
        cookie = self._cookie_of(account)
        if not api_key and not cookie:
            raise PlatformError('BAILU 账号缺少 API Key / 门户 Cookie',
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
        if cookie:
            try:
                await client.portal_state(cookie,
                                          proxy=self._proxy_for(account),
                                          timeout=timeout)
            except PlatformError as exc:
                cookie_invalid = exc.status in (401, 403)
                patch['consoleState'] = 'expired' if cookie_invalid else 'error'
                patch['consoleError'] = exc.message[:200]
                if not api_key:
                    patch['loginState'] = '登录已失效'
                    patch['lastRefreshError'] = exc.message[:200]
            else:
                patch['consoleState'] = 'ok'
                patch['consoleError'] = ''

        saved = store.patch_account(uid, patch)
        if key_invalid or (cookie_invalid and not api_key):
            raise PlatformError(patch.get('lastRefreshError') or 'BAILU 凭据已失效',
                                status=401, code='login_expired')
        return store.public_account(saved)

    # ── 签到 ──────────────────────────────────────────────
    async def checkin(self, account_id: str) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        cookie = self._cookie_of(account)
        if not cookie:
            raise PlatformError('该账号没有绑定门户 Cookie，无法签到',
                                status=400, code='no_cookie')
        timeout = runtime_settings.credits_timeout(self.name)
        proxy = self._proxy_for(account)
        ticket = str(account.get('captchaTicket') or '')
        state = await client.portal_state(cookie, proxy=proxy, timeout=timeout)
        before = client.credits_from_state(state)

        claims = state.get('claims')
        if not isinstance(claims, list):
            # 钱包里根本没有 claims 字段：页面结构变了，不能当成「今日已签」。
            message = '门户没有给出今日可领项'
            self._write_checkin(uid, ok=False, reward=0, message=message)
            return {
                'ok': False, 'checked_in': False, 'already': False,
                'credits': int(before['credits']), 'earned_credit': 0,
                'reward': 0, 'message': message, 'uid': uid,
                'realm': store.STORE.realm, 'claims': [],
            }
        targets = [c for c in claims if isinstance(c, dict)
                   and not c.get('claimed')
                   and str(c.get('id') or '') in C.CLAIM_ACTIONS]

        if not targets:
            # 门户明确给了空清单 = 今天没有可领项目（活动不在 / 已领完），属于完成；
            # 非空但都领过了，也同样是已完成，而不是失败。
            message = '门户今天没有可领取的项目' if not claims else '今日已签到'
            self._write_checkin(uid, ok=True, reward=0, message=message)
            return {
                'ok': True, 'checked_in': True, 'already': True,
                'credits': int(before['credits']), 'earned_credit': 0,
                'reward': 0, 'message': message, 'uid': uid,
                'realm': store.STORE.realm,
            }

        results: list[dict] = []
        newly = False
        rejected = ''
        for claim in targets:
            kind = str(claim.get('id'))
            try:
                res = await client.claim(cookie, kind, captcha_ticket=ticket,
                                         proxy=proxy, timeout=timeout)
            except PlatformError as exc:
                if exc.status == 401:
                    store.patch_account(uid, {'loginState': '登录已失效',
                                              'consoleState': 'expired'})
                    raise
                rejected = rejected or exc.message
                results.append({'kind': kind, 'ok': False,
                                'message': exc.message})
                continue
            if res['ok']:
                newly = newly or not res['already']
            else:
                rejected = rejected or (res.get('message')
                                        or '需人机验证（领取被拒绝）')
            results.append({'kind': kind, **{k: res[k]
                                             for k in ('ok', 'already', 'message')}})

        earned = 0
        after_credits = int(before['credits'])
        if newly:
            try:
                state_after = await client.portal_state(
                    cookie, proxy=proxy, timeout=timeout)
                after = client.credits_from_state(state_after)
                earned = max(0, int(round(after['credits'] - before['credits'])))
                after_credits = int(after['credits'])
            except PlatformError:
                after_credits = int(before['credits'])

        ok = newly or all(r['ok'] for r in results)
        if ok:
            message = '签到成功'
            self._write_checkin(uid, ok=True, reward=earned, message=message)
        else:
            message = rejected or '需人机验证（领取被拒绝）'
            self._write_checkin(uid, ok=False, reward=0, message=message)
        return {
            'ok': ok,
            'checked_in': ok,
            'already': (not newly) and ok,
            'credits': after_credits,
            'earned_credit': earned,
            'reward': earned,
            'message': message,
            'uid': uid,
            'realm': store.STORE.realm,
            'claims': results,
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
        cookie = self._cookie_of(account)
        if not cookie:
            raise PlatformError('该账号没有绑定门户 Cookie，无法查询积分',
                                status=400, code='no_cookie')
        cached = self._credits.get(uid)
        if cached and cached[0] > time.time():
            return cached[1]
        state = await client.portal_state(
            cookie, proxy=self._proxy_for(account),
            timeout=runtime_settings.credits_timeout(self.name))
        data = client.credits_from_state(state)
        cstate = account.get('checkin')
        checked_in = (isinstance(cstate, dict)
                      and str(cstate.get('checked_day') or '') == _today())
        out = {
            'uid': uid,
            'realm': store.STORE.realm,
            'credits': int(data['credits']),
            'remain': data['remain'],
            'limit': data['limit'],
            'used': data['used'],
            'unit': 'credits',
            'expires': [],
            'next_expire_at': None,
            'checkin_credits': None,
            'checked_in': checked_in,
            'checkin_included': True,
            'source': 'bailu/portal',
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
        if self._cookie_of(account):
            try:
                snap = await self.credits(account_id)
            except PlatformError as exc:
                out['errors'].append({'endpoint': 'portal',
                                      'code': exc.code,
                                      'message': exc.message})
            else:
                out['session_usage'] = {
                    'available': snap['remain'],
                    'at': int(time.time()),
                }
                out['entitlement'] = {'quota_known': True,
                                     'remaining': snap['remain']}
        if out['session_usage'] is None and self._credential(account):
            out['entitlement'] = {
                'quota_known': False,
                'api_key': store.mask(self._credential(account)),
            }
        return out


adapter = BailuAdapter()
