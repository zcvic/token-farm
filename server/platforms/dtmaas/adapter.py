"""蚂蚁数科 DTMaaS（Ant Digital MaaS）平台适配器。

与 BAILU / QuWork 同构：本文件只负责**策略**，协议在 `client.py`。

  · 选号（权重 SWRR + LRU + 会话粘性）、并发闸门、目录缓存、SSE 原始字节
    透传由 `GatewayAdapter` 提供；
  · 两组凭据**用途分离**：
      - `apiKey`（`sk-…`，Bearer）：对话与模型目录，OpenAI 兼容网关；
      - 控制台 `cookie` + `tenantId`：查 Credits 余额（`credit/plan/overview`）。
    只有 API Key 的账号能对话、读不到积分；控制台 Cookie 失效**不能**把
    API Key 判成登录失效，下次对话照常选它。
  · 没有签到（`supports_checkin=False`）、没有网页登录；控制台登录需要用户
    自己粘贴整段 Cookie（`supports_cookie_import=True`）。
  · 上游 Ling 系列的 SSE 常常干净结束但没有 `[DONE]` 终止帧，`client.py`
    的透传包装在确认「已 finish、无流内错误、无未结束 choice、结尾无残留」
    时补一帧，不改动其它字节。

单区域平台（`realm_aware=False`），模型前缀 `dtmaas/`。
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


class DtmaasAdapter(GatewayAdapter):
    name = 'dtmaas'
    label = '蚂蚁数科 DTMaaS'
    store = store.STORE
    client = client
    catalog = catalog
    C = C

    supports_checkin = False
    supports_web_login = False
    supports_cookie_import = True
    supports_key_import = True
    import_fields = ('key', 'cookie', 'tenantId')
    realm_aware = False
    homepage = C.HOMEPAGE

    def __init__(self) -> None:
        super().__init__()
        self._credits: dict[str, tuple[float, dict]] = {}

    # ── 凭据 ──────────────────────────────────────────────
    def _auth(self, account: dict) -> dict:
        return {'key': str(account.get('apiKey') or '').strip()}

    def _credential(self, account: dict) -> str:
        """对话只需要 API Key：只有控制台 Cookie 的账号不参与推理选号。"""
        return str(account.get('apiKey') or '').strip()

    @staticmethod
    def _cookie_of(account: dict) -> str:
        return str(account.get('cookie') or '').strip()

    @staticmethod
    def _tenant_of(account: dict) -> str:
        return str(account.get('tenantId') or '').strip()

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
            _pick(raw, 'cookie', 'console_cookie', 'consoleCookie', 'session'))
        tenant_id = store.normalize_tenant_id(
            _pick(raw, 'tenantId', 'tenant_id', 'tenant'))
        if not api_key and not cookie:
            raise PlatformError('需要提供 DTMaaS API Key 或控制台 Cookie',
                                status=400, code='invalid_account')
        try:
            uid = store.safe_id(
                _pick(raw, 'uid')
                or self._resolve_uid(api_key, cookie, tenant_id))
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account') from exc

        old = store.read_account(uid) or {}
        account = {
            **old,
            'uid': uid,
            'apiKey': api_key or str(old.get('apiKey') or ''),
            'cookie': cookie or str(old.get('cookie') or ''),
            'tenantId': tenant_id or str(old.get('tenantId') or ''),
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

    def _resolve_uid(self, api_key: str, cookie: str,
                     tenant_id: str) -> str:
        for account in store.list_accounts():
            existing = str(account.get('uid') or '')
            if not existing:
                continue
            if api_key and str(account.get('apiKey') or '') == api_key:
                return existing
            if cookie and str(account.get('cookie') or '') == cookie:
                return existing
            if tenant_id and str(account.get('tenantId') or '') == tenant_id:
                return existing
        return store.derive_uid(api_key or cookie)

    # ── 刷新 / 探活 ───────────────────────────────────────
    async def refresh_account(self, account_id: str, *,
                              force: bool = False) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        api_key = self._credential(account)
        cookie = self._cookie_of(account)
        tenant = self._tenant_of(account)
        if not api_key and not cookie:
            raise PlatformError('DTMaaS 账号缺少 API Key / 控制台 Cookie',
                                status=401, code='login_expired')
        timeout = runtime_settings.credits_timeout(self.name)
        proxy = self._proxy_for(account)
        patch: dict[str, Any] = {
            'refreshedAt': store.iso_from_epoch(time.time()),
        }
        key_invalid = False
        if api_key:
            try:
                await client.fetch_models({'key': api_key}, proxy=proxy,
                                          timeout=timeout)
            except PlatformError as exc:
                if exc.status == 401:
                    key_invalid = True
                    patch['loginState'] = '登录已失效'
                    patch['lastRefreshError'] = exc.message[:200]
                else:
                    patch['lastRefreshError'] = exc.message[:200]
            else:
                patch['loginState'] = '正常'
                patch['lastRefreshError'] = ''

        cookie_invalid = False
        if cookie:
            try:
                if not tenant:
                    tenant = await client.probe_user_info(
                        cookie, proxy=proxy, timeout=timeout)
                    if tenant:
                        patch['tenantId'] = tenant
                    else:
                        raise PlatformError(
                            '控制台账号信息中没有 tenantId', status=502,
                            code='no_tenant_id')
                if tenant:
                    await client.fetch_credit_overview(
                        tenant, cookie, proxy=proxy, timeout=timeout)
            except PlatformError as exc:
                cookie_invalid = (exc.status in (401, 403)
                                  or exc.code == 'login_expired')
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
            raise PlatformError(
                patch.get('lastRefreshError') or 'DTMaaS 凭据已失效',
                status=401, code='login_expired')
        return store.public_account(saved)

    # ── 签到：平台没有 ────────────────────────────────────
    async def checkin(self, account_id: str) -> dict:
        raise PlatformError('DTMaaS 不支持签到', status=400,
                            code='checkin_unsupported')

    # ── 积分 / 额度 ───────────────────────────────────────
    async def credits(self, account_id: str) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        cookie = self._cookie_of(account)
        if not cookie:
            raise PlatformError('该账号没有绑定控制台 Cookie，无法查询积分',
                                status=400, code='no_cookie')
        timeout = runtime_settings.credits_timeout(self.name)
        proxy = self._proxy_for(account)
        tenant = self._tenant_of(account)
        if not tenant:
            # 导入时没填 tenantId：用 Cookie 问一次控制台 userInfo 并回填。
            try:
                tenant = await client.probe_user_info(
                    cookie, proxy=proxy, timeout=timeout)
            except PlatformError as exc:
                if exc.status in (401, 403) or exc.code == 'login_expired':
                    self._note_console_failure(account, exc)
                    raise
                raise PlatformError(
                    '该账号缺少租户 ID（tenantId），无法查询积分',
                    status=400, code='no_tenant_id') from exc
            if not tenant:
                raise PlatformError(
                    '该账号缺少租户 ID（tenantId），无法查询积分',
                    status=400, code='no_tenant_id')
            store.patch_account(uid, {'tenantId': tenant})

        cached = self._credits.get(uid)
        if cached and cached[0] > time.time():
            return cached[1]
        try:
            overview = await client.fetch_credit_overview(
                tenant, cookie, proxy=proxy, timeout=timeout)
        except PlatformError as exc:
            if exc.status in (401, 403) or exc.code == 'login_expired':
                self._note_console_failure(account, exc)
            if cached is not None:
                stale = dict(cached[1])
                stale['stale'] = True
                stale['error'] = f'{exc.message}{C.STALE_SUFFIX}'
                return stale
            raise

        data = client.credits_from_overview(overview)
        out = {
            'uid': uid,
            'realm': store.STORE.realm,
            'credits': int(data['credits']),
            'remain': data['remain'],
            'limit': data['limit'],
            'used': data['used'],
            'monthly_used': data.get('monthly_used'),
            'unit': 'credits',
            'expires': data.get('expires') or [],
            'next_expire_at': data.get('next_expire_at'),
            'packages': data.get('packages') or [],
            'checkin_credits': None,
            'checked_in': False,
            'checkin_included': True,
            'source': 'dtmaas/console',
        }
        self._credits[uid] = (
            time.time() + runtime_settings.credits_ttl(self.name), out)
        if account.get('consoleState') in ('expired', 'error') \
                or account.get('consoleError'):
            try:
                store.patch_account(uid, {'consoleState': 'ok',
                                          'consoleError': ''})
            except (FileNotFoundError, ValueError, OSError):
                pass
        return out

    def _note_console_failure(self, account: dict, exc: PlatformError) -> None:
        """记录控制台会话状态，但绝不把仍有 API Key 的账号判成登录失效。"""
        uid = str(account.get('uid') or '')
        patch: dict[str, Any] = {
            'consoleState': 'expired',
            'consoleError': exc.message[:200],
        }
        if not self._credential(account):
            patch['loginState'] = '登录已失效'
            patch['lastRefreshError'] = exc.message[:200]
        try:
            store.patch_account(uid, patch)
        except (FileNotFoundError, ValueError, OSError):
            pass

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
                out['errors'].append({'endpoint': 'console',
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
        if out['session_usage'] is None and self._credential(account):
            # 只有 API Key：能对话，但控制台额度不可见。
            out['entitlement'] = {
                'quota_known': False,
                'api_key': store.mask(self._credential(account)),
            }
            out['notes'] = ['该账号只配置了 API Key，读不到控制台 Credits']
        return out


adapter = DtmaasAdapter()
