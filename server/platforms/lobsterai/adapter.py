"""LobsterAI（网易有道龙虾）平台适配器。

与其它原生平台同构：本文件只负责**策略**（选号 / 冷却 / 刷新 / 积分 / 签到），
协议在 `client.py`，登录状态机在 `login.py`。

  · 单区域平台（`realm_aware=False`），模型名前缀 `lobsterai/`；
  · 唯一对话凭据是 accessToken（JWT，Bearer）；refreshToken 用于续期，
    续期会轮换两枚 token；
  · 对话是 OpenAI Chat Completions 形状，但上游**只接受流式**，请求体在
    `client.build_body` 里强制 `stream:true`，非流式请求由 `client.chat`
    聚合回单个响应；
  · 思考档位阶梯、流首判错、流中额度文案替换与硬冷却都在 `client.py`；
  · 每日签到走活动三步（slot → context → check_in），积分以
    `/api/user/profile-summary` 的 `totalCreditsRemaining` 为权威判据。

**注意**：LobsterAI 官方的使用条款不允许第三方插件转接上游，账号可能因此
受限。这一点在 `docs/reference/lobsterai-ref.txt` 与
`docs/multi-platform.md` 里如实记录，本适配器只做协议实现，不绕过任何限制。
"""
from __future__ import annotations

import time
from typing import Any

from .. import settings as runtime_settings
from ..base import PlatformError
from ..gateway import GatewayAdapter
from . import catalog, client, constants as C, store

__all__ = ['LobsteraiAdapter', 'adapter']


def _pick(raw: dict, *keys: str) -> str:
    for key in keys:
        value = raw.get(key)
        if value not in (None, ''):
            return str(value).strip()
    return ''


def _num(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _int(value: object) -> int | None:
    number = _num(value)
    return int(round(number)) if number is not None else None


class LobsteraiAdapter(GatewayAdapter):
    name = 'lobsterai'
    label = 'LobsterAI（网易有道龙虾）'
    store = store.STORE
    client = client
    catalog = catalog
    C = C
    unit = 'credits'
    quota_cooldown = C.QUOTA_COOLDOWN_SECONDS

    supports_checkin = True
    supports_web_login = True
    supports_key_import = True
    supports_cookie_import = False
    import_fields = ('key', 'refresh_token')
    realm_aware = False
    homepage = 'https://lobsterai.youdao.com/portal#/login'

    # ── 凭据 ──────────────────────────────────────────────
    def _auth(self, account: dict) -> dict:
        access = self._credential(account)
        return {
            'key': access,
            'uid': str(account.get('uid') or ''),
            'enterprise_id': str(account.get('enterpriseId') or ''),
            'account_mode': str(account.get('accountMode') or ''),
        }

    def _credential(self, account: dict) -> str:
        return store.normalize_key(account.get('accessToken'))

    @staticmethod
    def _refresh_of(account: dict) -> str:
        return store.normalize_key(account.get('refreshToken'))

    # ── 导入 ──────────────────────────────────────────────
    def import_account(self, payload: dict) -> dict:
        """导入账号：accessToken（或授权码）与可选 refreshToken。

        面板手工导入通常是 `{key: '...'}`；网页登录 / 登录器交回的是
        `client.exchange_code_sync` 已经换好的完整载荷。两者都走这里。
        """
        if not isinstance(payload, dict):
            raise PlatformError('账号必须是 JSON 对象', status=400,
                                code='invalid_account')
        raw = payload.get('account') if isinstance(payload.get('account'), dict) \
            else payload

        access = store.normalize_key(
            _pick(raw, 'accessToken', 'access_token', 'key', 'token',
                  'bearer', 'apiKey', 'api_key'))
        refresh = store.normalize_key(
            _pick(raw, 'refreshToken', 'refresh_token'))
        code = _pick(raw, 'code', 'authCode', 'auth_code')
        user_id = _pick(raw, 'userId', 'user_id', 'uid')
        email = _pick(raw, 'email')
        nickname = _pick(raw, 'nickname', 'name', 'displayName')
        name = _pick(raw, 'name', 'nickname', 'displayName')
        enterprise_id = _pick(raw, 'enterpriseId', 'enterprise_id')
        account_mode = _pick(raw, 'accountMode', 'account_mode')
        enterprise_name = _pick(raw, 'enterpriseName', 'enterprise_name')
        refresh_error = ''
        quota = raw.get('quota') if isinstance(raw.get('quota'), dict) else {}

        if not access and code:
            # 粘授权码也能导入：同步换一次 token（失败照常报错，不落半截账号）。
            info = client.exchange_code_sync(
                code, timeout=runtime_settings.request_timeout(self.name))
            access = store.normalize_key(info.get('access'))
            refresh = store.normalize_key(info.get('refresh')) or refresh
            meta = client._account_of(info)  # noqa: SLF001 —— 同包协议层
            user_id = user_id or str(meta.get('user_id') or '')
            email = email or str(meta.get('email') or '')
            nickname = nickname or str(meta.get('nickname') or '')
            name = name or str(meta.get('name') or '')
            enterprise_id = enterprise_id or str(meta.get('enterprise_id') or '')
            account_mode = account_mode or str(meta.get('account_mode') or '')
            enterprise_name = (enterprise_name
                               or str(meta.get('enterprise_name') or ''))
            if isinstance(info.get('quota'), dict):
                quota = info['quota']

        if not access:
            raise PlatformError(
                '需要提供 LobsterAI 的 accessToken（或登录回调里的授权码）',
                status=400, code='invalid_account')

        try:
            uid = store.safe_id(_pick(raw, 'uid') or self._resolve_uid(
                user_id, access, refresh))
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account') from exc
        old = store.read_account(uid) or {}
        exp = store.jwt_exp(access)
        account = {
            **old,
            'uid': uid,
            'accessToken': access,
            'refreshToken': refresh or str(old.get('refreshToken') or ''),
            'userId': user_id or str(old.get('userId') or ''),
            'email': email or str(old.get('email') or ''),
            'nickname': nickname or str(old.get('nickname') or ''),
            'name': name or str(old.get('name') or ''),
            'enterpriseId': enterprise_id
            or str(old.get('enterpriseId') or ''),
            'accountMode': account_mode or str(old.get('accountMode') or ''),
            'enterpriseName': enterprise_name
            or str(old.get('enterpriseName') or ''),
            'expires_at': store.iso_from_epoch(exp) if exp > 0 else str(
                old.get('expires_at') or ''),
            'proxy': _pick(raw, 'proxy', 'egress') or str(old.get('proxy') or ''),
            'source': _pick(raw, 'source') or str(old.get('source') or 'manual'),
            'lastRefreshError': refresh_error[:200],
            'loginState': '正常',
        }
        if quota:
            account['quota'] = quota
        self._credits.pop(uid, None)
        return store.public_account(store.save_account(account))

    @staticmethod
    def _resolve_uid(user_id: str, access: str, refresh: str) -> str:
        for account in store.list_accounts():
            existing = str(account.get('uid') or '')
            if not existing:
                continue
            if user_id and str(account.get('userId') or '') == user_id:
                return existing
            if access and str(account.get('accessToken') or '') == access:
                return existing
            if refresh and str(account.get('refreshToken') or '') == refresh:
                return existing
        # userId 最稳定；没有就按 access token 派生（token 轮换后由 userId 兜住）。
        return store.derive_uid(user_id or access)

    # ── 刷新 / 探活 ───────────────────────────────────────
    async def refresh_account(self, account_id: str, *,
                              force: bool = False) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        access = self._credential(account)
        refresh = self._refresh_of(account)
        if not access and not refresh:
            raise PlatformError('LobsterAI 账号缺少 accessToken / refreshToken',
                                status=401, code='login_expired')
        timeout = runtime_settings.request_timeout(self.name)
        proxy = self._proxy_for(account)
        patch: dict[str, Any] = {'refreshedAt': store.iso_from_epoch(time.time())}
        invalid = False

        if refresh:
            try:
                info = await client.refresh_tokens(refresh, proxy=proxy,
                                                   timeout=timeout)
            except PlatformError as exc:
                if exc.status == 401:
                    invalid = True
                    patch['loginState'] = '登录已失效'
                    patch['lastRefreshError'] = exc.message[:200]
                else:
                    patch['lastRefreshError'] = exc.message[:200]
            else:
                access = store.normalize_key(info.get('access')) or access
                fresh_refresh = store.normalize_key(info.get('refresh'))
                exp = store.jwt_exp(access)
                patch['accessToken'] = access
                if fresh_refresh:
                    patch['refreshToken'] = fresh_refresh
                patch['expires_at'] = (store.iso_from_epoch(exp) if exp > 0
                                       else str(account.get('expires_at') or ''))
                patch['loginState'] = '正常'
                patch['lastRefreshError'] = ''
        elif access:
            try:
                await client.fetch_models({'key': access}, proxy=proxy,
                                          timeout=runtime_settings.credits_timeout(
                                              self.name))
            except PlatformError as exc:
                if exc.status == 401:
                    invalid = True
                    patch['loginState'] = '登录已失效'
                    patch['lastRefreshError'] = exc.message[:200]
                else:
                    patch['lastRefreshError'] = exc.message[:200]
            else:
                patch['loginState'] = '正常'
                patch['lastRefreshError'] = ''

        saved = store.patch_account(uid, patch)
        if invalid:
            raise PlatformError(patch.get('lastRefreshError')
                                or 'LobsterAI 凭据已失效',
                                status=401, code='login_expired')
        return store.public_account(saved)

    async def _chat_once(self, account: dict, model: str, body: dict,
                         wrapper_model: str, *, proxy: str | None,
                         runtime: dict):
        """401 时先用 refreshToken 续期一次，再重试同一账号。"""
        try:
            return await super()._chat_once(
                account, model, body, wrapper_model, proxy=proxy,
                runtime=runtime)
        except PlatformError as exc:
            if exc.status != 401:
                raise
            refresh = self._refresh_of(account)
            if not refresh:
                raise
            info = await client.refresh_tokens(
                refresh, proxy=proxy, timeout=runtime['request_timeout'])
            access = store.normalize_key(info.get('access'))
            if not access:
                raise PlatformError('LobsterAI 续期未返回 accessToken',
                                    status=401, code='login_expired')
            fresh_refresh = store.normalize_key(info.get('refresh'))
            exp = store.jwt_exp(access)
            patch: dict[str, Any] = {
                'accessToken': access,
                'loginState': '正常',
                'lastRefreshError': '',
                'refreshedAt': store.iso_from_epoch(time.time()),
            }
            if fresh_refresh:
                patch['refreshToken'] = fresh_refresh
            if exp > 0:
                patch['expires_at'] = store.iso_from_epoch(exp)
            uid = str(account.get('uid') or '')
            try:
                store.patch_account(uid, patch)
            except (FileNotFoundError, ValueError, OSError):
                pass
            fresh = {**account, **patch}
            return await super()._chat_once(
                fresh, model, body, wrapper_model, proxy=proxy,
                runtime=runtime)

    # ── 签到 ──────────────────────────────────────────────
    async def checkin(self, account_id: str) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        auth = self._auth(account)
        proxy = self._proxy_for(account)
        timeout = runtime_settings.credits_timeout(self.name)
        try:
            result = await client.daily_checkin(auth, proxy=proxy,
                                                timeout=timeout)
        except PlatformError as exc:
            if exc.status == 401:
                self._mark_expired(uid, exc.message)
            raise

        ok = bool(result.get('ok'))
        already = bool(result.get('already'))
        granted = int(result.get('credits') or 0)
        message = str(result.get('message') or ('签到成功' if ok else '签到失败'))
        self._write_checkin(uid, ok=ok, reward=0 if already else granted,
                            message=message)

        balance = await self._balance_or_none(auth, proxy=proxy, timeout=timeout)
        available = _int((balance or {}).get('total'))
        return {
            'ok': ok,
            'checked_in': ok,
            'already': already,
            'credits': available if available is not None
            else (granted if ok else 0),
            'earned_credit': 0 if already else granted,
            'reward': 0 if already else granted,
            'message': message,
            'until': str(result.get('until') or ''),
            'uid': uid,
            'realm': store.STORE.realm,
        }

    @staticmethod
    def _write_checkin(uid: str, *, ok: bool, reward: int,
                       message: str) -> None:
        try:
            store.patch_account(uid, {
                'checkin': {
                    'last_at': int(time.time()),
                    'last_result': 'ok' if ok else 'error',
                    'reward': reward,
                    'checked_day': store.today() if ok else '',
                    'message': message[:200],
                },
            })
        except (FileNotFoundError, ValueError, OSError):
            pass

    # ── 积分 / 额度 ───────────────────────────────────────
    async def _balance_or_none(self, auth: dict, *, proxy: str | None,
                               timeout: float) -> dict | None:
        """`profile-summary` → `{total, items, ...}`；失败退化为 None。"""
        try:
            summary = await client.profile_summary(
                auth, proxy=proxy, timeout=timeout)
        except PlatformError:
            return None
        items: list[dict] = []
        expires: list[dict] = []
        for raw in summary.get('creditItems') \
                if isinstance(summary.get('creditItems'), list) else []:
            if not isinstance(raw, dict):
                continue
            remaining = _num(raw.get('creditsRemaining'))
            items.append({
                'label': str(raw.get('label') or raw.get('labelEn') or ''),
                'type': str(raw.get('type') or ''),
                'remaining': remaining,
                'expires_at': str(raw.get('expiresAt') or ''),
            })
            if raw.get('expiresAt'):
                expires.append({
                    'label': str(raw.get('label') or raw.get('labelEn') or ''),
                    'at': str(raw.get('expiresAt') or ''),
                    'amount': remaining,
                })
        return {
            'total': _num(summary.get('totalCreditsRemaining')),
            'items': items,
            'expires': expires,
            'summary': summary,
        }

    async def credits(self, account_id: str) -> dict:
        """积分余额快照（`profile-summary` 权威，`quota` 只补套餐字段）。"""
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        cached = self._credits.get(uid)
        if cached and cached[0] > time.time():
            return cached[1]
        auth = self._auth(account)
        proxy = self._proxy_for(account)
        timeout = runtime_settings.credits_timeout(self.name)

        balance = await self._balance_or_none(auth, proxy=proxy, timeout=timeout)
        quota: dict = {}
        try:
            quota = await client.quota(auth, proxy=proxy, timeout=timeout)
        except PlatformError as quota_exc:
            quota = {}
            if balance is None:
                # 两条链路都失败：如实上抛，别把「查不到」写成 0。
                raise quota_exc
        if balance is None and not quota:
            raise PlatformError('LobsterAI 积分查询失败', status=502,
                                code='bad_upstream')

        total = _int((balance or {}).get('total'))
        if total is None:
            total = _int(quota.get('creditsRemaining'))
        if total is None:
            limit = _int(quota.get('limit'))
            used = _int(quota.get('used'))
            if limit is not None and used is not None:
                total = max(0, limit - used)
        stored = account.get('checkin') if isinstance(
            account.get('checkin'), dict) else {}
        checked_in = (str(stored.get('checked_day') or '') == store.today()
                      and str(stored.get('last_result') or '') == 'ok')

        expires = list((balance or {}).get('expires') or [])
        next_expire_at = None
        if expires:
            next_expire_at = str(expires[0].get('at') or '') or None
        plan = _pick(quota, 'planName', 'plan')
        out = {
            'uid': uid,
            'realm': store.STORE.realm,
            'credits': total if total is not None else 0,
            'remain': (balance or {}).get('total') if balance is not None
            else quota.get('creditsRemaining'),
            'limit': _int(quota.get('limit')),
            'used': _int(quota.get('used')),
            'unit': 'credits',
            'expires': expires,
            'next_expire_at': next_expire_at,
            'checkin_credits': None,
            'checked_in': checked_in,
            'checkin_included': True,
            'plan': plan,
            'plan_status': _pick(quota, 'subscriptionStatus'),
            'free_credits_total': _int(quota.get('freeCreditsTotal')),
            'free_credits_used': _int(quota.get('freeCreditsUsed')),
            'monthly_credits_limit': _int(quota.get('monthlyCreditsLimit')),
            'monthly_credits_used': _int(quota.get('monthlyCreditsUsed')),
            'daily_credits_limit': _int(quota.get('dailyCreditsLimit')),
            'daily_credits_used': _int(quota.get('dailyCreditsUsed')),
            'period_end': _pick(quota, 'periodEndExclusive', 'periodEnd',
                                'nextResetAt', 'resetAt', 'expireAt',
                                'subscriptionEndAt', 'subscriptionExpireAt'),
            'items': (balance or {}).get('items') or [],
            'source': 'lobsterai/api/user/profile-summary',
        }
        self._credits[uid] = (
            time.time() + runtime_settings.credits_ttl(self.name), out)
        try:
            store.patch_account(uid, {
                'balance': {
                    'state': 'ok',
                    'at': int(time.time()),
                    'message': '',
                    'available': out['remain'],
                    'remaining': total,
                    'total': out['limit'],
                    'plan': plan,
                },
            })
        except (FileNotFoundError, ValueError, OSError):
            pass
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
        try:
            snap = await self.credits(account_id)
        except PlatformError as exc:
            out['errors'].append({'endpoint': 'api/user/profile-summary',
                                  'code': exc.code, 'message': exc.message})
            return out
        out['session_usage'] = {
            'available': snap.get('remain'),
            'total': snap.get('limit'),
            'used': snap.get('used'),
            'plan': snap.get('plan'),
            'at': int(time.time()),
        }
        out['entitlement'] = {'quota_known': True,
                              'remaining': snap.get('remain')}
        return out

    # ── 网页登录 ──────────────────────────────────────────
    def login_start(self, *, realm: str | None = None,
                    callback_port: int | None = None) -> dict:
        from . import login as loginmod  # noqa: PLC0415 —— 避免循环导入
        return loginmod.start(realm, callback_port=callback_port)

    def login_poll(self, login_id: str) -> dict:
        from . import login as loginmod  # noqa: PLC0415
        return loginmod.poll(login_id)

    def login_cancel(self, login_id: str) -> bool:
        from . import login as loginmod  # noqa: PLC0415
        return loginmod.cancel(login_id)

    def login_submit_callback(self, login_id: str, callback: str) -> dict:
        from . import login as loginmod  # noqa: PLC0415
        return loginmod.submit_callback(login_id, callback)


adapter = LobsteraiAdapter()