"""CCode（ccode.si）平台适配器。

与 BAILU / QuWork 同构：本文件只负责**策略**，协议在 `client.py`。

  · 选号 / 并发 / 目录缓存由 `GatewayAdapter` 提供；
  · 只有一种凭据：API key（`Authorization: Bearer`），没有签到、网页登录
    或 Cookie 流程；
  · 额度是美元三池（5 小时 / 周 / 月）+ 付费 plan 的 `/v1/key` 余额；
  · 对话由 `client.chat` / `open_chat` 注入系统开头句并带 chat 门槛头，
    403 `plan_required` 改写成双语升级提示。

CCode 单区域平台（`realm_aware=False`）。
"""
from __future__ import annotations

import math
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


def _num(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


class CcodeAdapter(GatewayAdapter):
    name = 'ccode'
    label = 'CCode'
    store = store.STORE
    client = client
    catalog = catalog
    C = C

    supports_checkin = False
    supports_web_login = False
    supports_cookie_import = False
    supports_key_import = True
    import_fields = ('key',)
    realm_aware = False
    homepage = C.HOMEPAGE
    unit = 'usd'

    def __init__(self) -> None:
        super().__init__()
        self._credits: dict[str, tuple[float, dict]] = {}

    # ── 凭据 ──────────────────────────────────────────────
    def _auth(self, account: dict) -> dict:
        return {'key': str(account.get('apiKey') or '').strip()}

    def _credential(self, account: dict) -> str:
        return str(account.get('apiKey') or '').strip()

    # ── 导入 ──────────────────────────────────────────────
    def import_account(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise PlatformError('账号必须是 JSON 对象', status=400,
                                code='invalid_account')
        raw = payload.get('account') if isinstance(payload.get('account'), dict) \
            else payload
        api_key = store.normalize_key(
            _pick(raw, 'apiKey', 'api_key', 'key', 'token', 'secret',
                  'Authorization', 'authorization'))
        if not api_key:
            raise PlatformError('需要提供 CCode API Key', status=400,
                                code='invalid_account')
        try:
            uid = store.safe_id(
                _pick(raw, 'uid') or self._resolve_uid(api_key))
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account') from exc

        old = store.read_account(uid) or {}
        account = {
            **old,
            'uid': uid,
            'apiKey': api_key,
            'name': _pick(raw, 'name') or str(old.get('name') or ''),
            'nickname': _pick(raw, 'nickname', 'displayName')
            or str(old.get('nickname') or ''),
            'email': _pick(raw, 'email') or str(old.get('email') or ''),
            'proxy': _pick(raw, 'proxy', 'egress')
            or str(old.get('proxy') or ''),
            'source': _pick(raw, 'source')
            or str(old.get('source') or 'manual'),
            'lastRefreshError': '',
            'loginState': '正常',
        }
        self._credits.pop(uid, None)
        return store.public_account(store.save_account(account))

    def _resolve_uid(self, api_key: str) -> str:
        for account in store.list_accounts():
            existing = str(account.get('uid') or '')
            if not existing:
                continue
            stored = str(account.get('apiKey') or '')
            if stored == api_key or store.normalize_key(stored) == api_key:
                return existing
        return store.derive_uid(api_key)

    # ── 刷新 / 探活 ───────────────────────────────────────
    async def refresh_account(self, account_id: str, *,
                              force: bool = False) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        api_key = self._credential(account)
        if not api_key:
            raise PlatformError('CCode 账号缺少 API Key', status=401,
                                code='login_expired')
        timeout = runtime_settings.credits_timeout(self.name)
        try:
            data = await client.fetch_key(
                {'key': api_key}, proxy=self._proxy_for(account),
                timeout=timeout)
        except PlatformError as exc:
            if exc.status == 401:
                patch = {
                    'refreshedAt': store.iso_from_epoch(time.time()),
                    'loginState': '登录已失效',
                    'lastRefreshError': exc.message[:200],
                }
                try:
                    store.patch_account(uid, patch)
                except (FileNotFoundError, ValueError, OSError):
                    pass
                raise PlatformError(exc.message or 'CCode 凭据已失效',
                                    status=401,
                                    code='login_expired') from exc
            raise

        patch: dict[str, Any] = {
            'refreshedAt': store.iso_from_epoch(time.time()),
            'loginState': '正常',
            'lastRefreshError': '',
        }
        if data.get('id'):
            patch['keyId'] = str(data.get('id')).strip()
        if data.get('prefix'):
            patch['keyPrefix'] = str(data.get('prefix')).strip()
        if data.get('plan'):
            patch['keyPlan'] = str(data.get('plan')).strip()
        rate_limits = data.get('rate_limits')
        if isinstance(rate_limits, dict) and rate_limits:
            patch['rateLimits'] = rate_limits
        self._credits.pop(uid, None)
        saved = store.patch_account(uid, patch)
        return store.public_account(saved)

    # ── 任务 ──────────────────────────────────────────────
    async def checkin(self, account_id: str) -> dict:
        raise PlatformError('CCode 没有签到', status=400,
                            code='checkin_unsupported')

    # ── 积分 / 额度 ───────────────────────────────────────
    async def credits(self, account_id: str) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        api_key = self._credential(account)
        if not api_key:
            raise PlatformError('CCode 账号缺少 API Key', status=401,
                                code='login_expired')
        cached = self._credits.get(uid)
        if cached and cached[0] > time.time():
            return cached[1]

        timeout = runtime_settings.credits_timeout(self.name)
        proxy = self._proxy_for(account)
        auth = {'key': api_key}

        limits_data: dict = {}
        key_data: dict = {}
        errors: list[PlatformError] = []
        try:
            limits_data = await client.fetch_limits(
                auth, proxy=proxy, timeout=timeout)
        except PlatformError as exc:
            if exc.status == 401:
                raise
            errors.append(exc)
        try:
            key_data = await client.fetch_key(
                auth, proxy=proxy, timeout=timeout)
        except PlatformError as exc:
            if exc.status == 401:
                raise
            errors.append(exc)
        if errors and not limits_data and not key_data:
            raise errors[0]

        mag = client.limits_to_magpie(limits_data)
        windows = list(mag.get('windows') or [])
        balance_window = client.key_to_magpie(key_data)
        if balance_window is not None:
            windows.append(balance_window)

        raw_windows = limits_data.get('windows') \
            if isinstance(limits_data.get('windows'), dict) else {}
        key_credits = key_data.get('credits') \
            if isinstance(key_data.get('credits'), dict) else {}
        key_limit = _num(key_credits.get('limit'))
        if key_limit is not None and key_limit > 0:
            limit: float | None = key_limit
            key_used = _num(key_credits.get('used'))
            key_remain = _num(key_credits.get('remaining'))
            if key_used is None:
                key_used = 0.0 if key_remain is None else max(
                    key_limit - key_remain, 0.0)
            if key_remain is None:
                key_remain = max(key_limit - key_used, 0.0)
            used: float | None = key_used
            remain = key_remain
        else:
            monthly = raw_windows.get('monthly') \
                if isinstance(raw_windows.get('monthly'), dict) else {}
            monthly_limit = _num(monthly.get('limit'))
            if monthly_limit is not None and monthly_limit > 0:
                limit = monthly_limit
                monthly_used = _num(monthly.get('used'))
                if monthly_used is None:
                    monthly_used = 0.0
                used = monthly_used
                monthly_remain = _num(monthly.get('remaining'))
                remain = monthly_remain if monthly_remain is not None \
                    else max(monthly_limit - monthly_used, 0.0)
            else:
                limit = None
                used = None
                remain = 0.0

        expires: list[dict] = []
        for name, label in C.WINDOW_NAMES.items():
            window = raw_windows.get(name)
            if not isinstance(window, dict):
                continue
            w_limit = _num(window.get('limit'))
            if w_limit is None or w_limit <= 0:
                continue
            w_used = _num(window.get('used'))
            if w_used is None:
                w_used = 0.0
            w_remain = _num(window.get('remaining'))
            if w_remain is None:
                w_remain = max(w_limit - w_used, 0.0)
            expire_at = client.parse_epoch(window.get('resets_at'))
            if w_remain > 0 and expire_at:
                expires.append({
                    'amount': float(w_remain),
                    'expire_at': int(expire_at),
                    'label': label,
                })
        expires.sort(key=lambda item: item['expire_at'])

        plan = limits_data.get('plan') or key_data.get('plan')
        plan_name = f"CCode {plan if plan is not None else 'unknown'}"
        out = {
            'uid': uid,
            'realm': store.STORE.realm,
            'credits': int(round(remain)),
            'remain': remain,
            'limit': limit,
            'used': used,
            'unit': 'usd',
            'expires': expires,
            'next_expire_at': expires[0]['expire_at'] if expires else None,
            'checkin_credits': None,
            'checked_in': False,
            'checkin_included': False,
            'source': 'ccode/limits+key',
            'plan_name': plan_name,
            'windows': windows,
        }
        self._credits[uid] = (
            time.time() + runtime_settings.credits_ttl(self.name), out)
        return out

    async def usage(self, account_id: str) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        api_key = self._credential(account)
        out: dict[str, Any] = {
            'uid': uid,
            'realm': store.STORE.realm,
            'session_usage': None,
            'entitlement': None,
            'errors': [],
        }
        if not api_key:
            out['errors'].append({'endpoint': 'key',
                                  'code': 'login_expired',
                                  'message': 'CCode 账号缺少 API Key'})
            return out

        try:
            snap = await self.credits(account_id)
        except PlatformError as exc:
            out['errors'].append({'endpoint': 'limits+key',
                                  'code': exc.code,
                                  'message': exc.message})
        else:
            out['session_usage'] = {
                'available': snap['remain'],
                'at': int(time.time()),
            }
            out['entitlement'] = {
                'quota_known': True,
                'remaining': snap['remain'],
                'limit': snap.get('limit'),
                'used': snap.get('used'),
            }
        if out['session_usage'] is None:
            # 额度接口失败时仍能对话：按参考实现补一个只读凭据占位，
            # 不泄漏明文。
            out['entitlement'] = {
                'quota_known': False,
                'api_key': store.mask(api_key),
            }

        try:
            raw_usage = await client.fetch_usage(
                {'key': api_key}, days=C.USAGE_DEFAULT_DAYS,
                proxy=self._proxy_for(account),
                timeout=runtime_settings.credits_timeout(self.name))
        except PlatformError as exc:
            out['errors'].append({'endpoint': 'usage',
                                  'code': exc.code,
                                  'message': exc.message})
        else:
            snapshot = client.usage_to_snapshot(raw_usage)
            if snapshot:
                out['api_usage'] = snapshot
        return out


adapter = CcodeAdapter()
