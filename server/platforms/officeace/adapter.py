"""华为云 果办 OfficeAce（OfficeClaw）平台适配器。

与 QuWork / BAILU 同构：本文件只负责**策略**，协议在 `client.py`。

  · 选号 / 并发 / 目录 / 流式透传由 `GatewayAdapter` 提供；
  · 两组凭据，**用途分离**（与 QuWork 的设计同一个理由）：
      - 模型网关 Basic 凭据（`modelAppKey` / `modelAppSecret`）—— 对话与
        `/v2/models`，**不过期**，但不能查额度 / 签到；
      - 订阅面 STS 三元组（`access` / `secret` / `securityToken` +
        `projectId`）—— 额度 / 签到 / 倍率，每个请求做 `V11-HMAC-SHA256`
        签名，约 1 小时过期，由 `refreshToken` 续（**一次性轮换**，与
        `dpopJwk` 绑定）；
  · 订阅凭据失效**只影响额度 / 签到**，不该冻结账号——对话继续可用；
  · 签到是**幂等**的：2xx 且 `bonus_skus` 为空 = 今天已经领过，报「已签到
    + 本次 0」，并在前后读订阅核对 `used` 增量，不把接口 200 当成新增积分。

果办单区域平台（`realm_aware=False`）。`checkin_eligible` 看有没有 STS 或
可续期的 refresh token；只有模型凭据的账号（比如从本机桌面端导入的）明确
说「签到 / 额度不可用」，绝不伪造 0。

上游是**原生 OpenAI 协议**（`/v2/chat/completions`，SSE 带 `reasoning_content`
/ 工具调用帧 / usage），所以对话这里不做任何形状翻译——只把 `officeace/`
前缀剥掉、补 `stream_options.include_usage`。
"""
from __future__ import annotations

import time
from typing import Any, Awaitable, Callable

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


def _sts_of(account: dict) -> dict:
    """账号里的 STS 三元组（没有就是空串；不强求齐备，调用方自己判）。"""
    return {
        'access': str(account.get('access') or '').strip(),
        'secret': str(account.get('secret') or '').strip(),
        'securityToken': str(account.get('securityToken') or '').strip(),
        'projectId': str(account.get('projectId') or '').strip(),
    }


class OfficeAceAdapter(GatewayAdapter):
    name = 'officeace'
    label = 'OfficeAce'
    store = store.STORE
    client = client
    catalog = catalog
    C = C

    supports_checkin = True
    # 模型网关凭据 + 订阅面 refresh token 是两段独立凭据：导入弹窗按段分框。
    # 旧后端不认识 `model_secret` 之类的字段，所以这里只用通用别名
    # （`key` = 模型凭据，`token` = 订阅面续期用的 refresh token）。
    supports_key_import = True
    import_fields = ('key', 'token', 'ak', 'sk')
    supports_web_login = True
    realm_aware = False
    homepage = C.HOMEPAGE
    # 积分是预付费点数：402 耗尽后按 `EXHAUSTED_REST`（30 分钟）冷却，比通用
    # 的 10 分钟更接近上游「充值 / 换号」的节奏。
    quota_cooldown = C.EXHAUSTED_REST

    def __init__(self) -> None:
        super().__init__()
        self._credits: dict[str, tuple[float, dict]] = {}

    # ── 凭据 ──────────────────────────────────────────────
    def _auth(self, account: dict) -> dict:
        uid = str(account.get('uid') or '')

        def _persist(patch: dict) -> None:
            try:
                store.patch_account(uid, patch)
            except (FileNotFoundError, ValueError, OSError):
                pass

        return {
            'authMode': str(account.get('authMode') or ''),
            'ak': str(account.get('ak') or ''),
            'sk': str(account.get('sk') or ''),
            'modelAppKey': str(account.get('modelAppKey') or '').strip(),
            'modelAppSecret': str(account.get('modelAppSecret') or '').strip(),
            'maasBaseUrl': str(account.get('maasBaseUrl') or '').strip(),
            **_sts_of(account),
            'refreshToken': str(account.get('refreshToken') or ''),
            'refreshExpiresAt': str(account.get('refreshExpiresAt') or ''),
            'expiresAt': str(account.get('expiresAt') or ''),
            'dpopJwk': account.get('dpopJwk'),
            'codeVerifier': str(account.get('codeVerifier') or ''),
            'oauthClient': str(account.get('oauthClient') or ''),
            'accountId': str(account.get('accountId') or ''),
            'userName': str(account.get('userName') or ''),
            'principalId': str(account.get('principalId') or ''),
            'principalUrn': str(account.get('principalUrn') or ''),
            'loginContext': client.normalize_login_context(
                account.get('loginContext')
                or ('enterprise' if account.get('enterpriseSession') else 'personal')),
            'clockOffsetMs': account.get('clockOffsetMs'),
            'credentialV3': (account.get('credentialV3')
                             if isinstance(account.get('credentialV3'), dict)
                             else None),
            'enterpriseSession': (account.get('enterpriseSession')
                                  if isinstance(account.get('enterpriseSession'), dict)
                                  else None),
            'uid': uid,
            'stsExpiresAt': float(account.get('stsExpiresAt') or 0),
            'stsIssuedAt': float(account.get('stsIssuedAt') or 0),
            'onPlatform': _persist,
        }

    def _credential(self, account: dict) -> str:
        # 能不能对话只看模型网关凭据：STS 换不来模型调用。
        return (str(account.get('modelAppKey') or '').strip()
                or str(account.get('ak') or '').strip())

    @staticmethod
    def _can_subscribe(account: dict) -> bool:
        """能不能查额度 / 签到：STS 三元组齐了，或有 refresh token / 永久 AK/SK。"""
        if (str(account.get('ak') or '').strip()
                and str(account.get('sk') or '').strip()):
            return True
        item = _sts_of(account)
        if item['access'] and item['secret'] and item['securityToken']:
            return True
        return bool(str(account.get('refreshToken') or '').strip())

    def _mark_expired(self, uid: str, message: str = '') -> None:
        """永久 AK/SK 账号的对话 401 不代表登录失效（参考实现 kept 语义）。"""
        try:
            account = store.read_account(uid)
        except Exception:  # noqa: BLE001
            account = None
        if isinstance(account, dict) and client.is_aksk_auth(account):
            return
        super()._mark_expired(uid, message)

    def checkin_eligible(self, account: dict) -> bool:
        # 批量签到传进来的是 `public_account`（没有明文凭据），所以还要认
        # `can_subscribe` 能力位。
        if self._can_subscribe(account):
            return True
        return account.get('can_subscribe') is True

    def find_existing_account(self, payload: dict) -> dict | None:
        """按 payload 推导账号 uid，已有同身份记录时返回脱敏账号。

        只给双平台串行登录判断「第二个平台是否已有同身份账号」用：已有就
        不覆盖并告知用户。单平台重新登录仍然正常更新凭据。
        """
        if not isinstance(payload, dict):
            return None
        raw = payload.get('account') if isinstance(payload.get('account'),
                                                   dict) else payload
        account_id = _pick(raw, 'accountId', 'account_id', 'user_id', 'userId')
        meta = raw.get('metadata') if isinstance(raw.get('metadata'), dict) else {}
        ak = store.normalize_key(_pick(raw, 'ak', 'AK'))
        sk = store.normalize_key(_pick(raw, 'sk', 'SK'))
        if not sk:
            sk = store.normalize_key(_pick(meta, 'sk'))
        if not ak and sk:
            ak = store.normalize_key(_pick(raw, 'key'))
        app_key = store.normalize_key(_pick(
            raw, 'modelAppKey', 'model_app_key', 'appKey', 'key', 'apiKey'))
        refresh = store.normalize_key(_pick(
            raw, 'refreshToken', 'refresh_token', 'token'))
        access = store.normalize_key(_pick(
            raw, 'access', 'accessKey', 'access_key', 'access_key_id'))
        if not (account_id or app_key or refresh or access or ak):
            return None
        try:
            uid = store.safe_id(account_id
                                or self._resolve_uid(app_key, refresh, access,
                                                     ak))
        except ValueError:
            return None
        existing = store.read_account(uid)
        if existing:
            return store.public_account(existing)
        # 老记录可能没存 accountId、uid 又是按 appKey 派生的：按身份字段再扫一遍，
        # 命中同样算「同身份已存在」，避免换个 uid 就多出一条重复账号。
        for account in store.list_accounts():
            if account_id and str(account.get('accountId') or '') == account_id:
                return store.public_account(account)
            if ak and str(account.get('ak') or '') == ak:
                return store.public_account(account)
            if app_key and str(account.get('modelAppKey') or '') == app_key:
                return store.public_account(account)
            if refresh and str(account.get('refreshToken') or '') == refresh:
                return store.public_account(account)
            if access and str(account.get('access') or '') == access:
                return store.public_account(account)
        return None

    # ── 导入 ──────────────────────────────────────────────
    def import_account(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise PlatformError('账号必须是 JSON 对象', status=400,
                                code='invalid_account')
        raw = payload.get('account') if isinstance(payload.get('account'), dict) \
            else payload

        # ── 永久 AK/SK（华为云 IAM）──
        meta = raw.get('metadata') if isinstance(raw.get('metadata'), dict) else {}
        aksk_ak = _pick(raw, 'ak', 'AK')
        aksk_sk = _pick(raw, 'sk', 'SK')
        if not aksk_sk:
            aksk_sk = _pick(meta, 'sk')
        if not aksk_ak and aksk_sk:
            aksk_ak = _pick(raw, 'key')
        aksk_info: dict | None = None
        if aksk_ak or aksk_sk:
            if not aksk_ak or not aksk_sk:
                raise PlatformError('AK 和 SK 都不能为空', status=400,
                                    code='invalid_account')
            try:
                info = client.fetch_permission_aksk_sync(
                    aksk_ak, aksk_sk,
                    proxy=_pick(raw, 'proxy', 'egress') or None)
            except PlatformError as exc:
                raise PlatformError(
                    client._aksk_redacted({'ak': aksk_ak, 'sk': aksk_sk},
                                          exc.message),
                    status=exc.status, code=exc.code) from exc
            if not info.get('appKey') or not info.get('baseUrl'):
                raise PlatformError(
                    '该账号没有可用的模型网关；请确认 OfficeAce 套餐已开通',
                    status=400, code='invalid_account')
            aksk_info = info

        # ── 模型网关凭据 ──
        app_key = store.normalize_key(_pick(
            raw, 'modelAppKey', 'model_app_key', 'appKey', 'key', 'apiKey'))
        app_secret = store.normalize_key(_pick(
            raw, 'modelAppSecret', 'model_app_secret', 'appSecret', 'secret',
            'apiSecret'))
        if app_key and not app_secret:
            app_key, app_secret = client.split_key_secret(app_key)
        auth_header = _pick(raw, 'Authorization', 'authorization')
        if auth_header:
            h_key, h_secret = client.decode_basic(auth_header)
            if h_key:
                app_key, app_secret = h_key, h_secret
        nested = raw.get('model_auth_info')
        if isinstance(nested, dict):
            app_key = app_key or str(nested.get('model_app_key') or '').strip()
            app_secret = (app_secret
                          or str(nested.get('model_app_secret') or '').strip())
        if aksk_info:
            app_key = aksk_info['appKey']
            app_secret = aksk_info['appSecret']

        # ── 订阅面凭据 ──
        access = store.normalize_key(_pick(
            raw, 'access', 'accessKey', 'access_key',
            'access_key_id'))
        secret = store.normalize_key(_pick(
            raw, 'secret', 'secretKey', 'secret_key', 'secret_access_key'))
        security = store.normalize_key(_pick(
            raw, 'securityToken', 'security_token', 'stsToken', 'sts_token'))
        refresh = store.normalize_key(_pick(
            raw, 'refreshToken', 'refresh_token', 'token'))
        # `token` 这个通用别名在果办里有歧义：导入弹窗第二框给的是订阅面
        # refresh token；但如果它看起来像一段 STS（很长且不像 JWT 三段式），
        # 就当成 securityToken，避免把 STS 当 refresh 存成续期密钥。
        if refresh and not security and refresh.count('.') != 2 \
                and len(refresh) > 200:
            security, refresh = refresh, ''
        account_id = _pick(raw, 'accountId', 'account_id', 'user_id', 'userId')

        if not (app_key and app_secret) and not (access and security) \
                and not refresh:
            raise PlatformError(
                '需要提供果办模型网关凭据（appKey / appSecret，或 `key:secret`）'
                '或订阅面 refresh token；也可以走网页登录一键加入',
                status=400, code='invalid_account')

        maas_base = _pick(raw, 'maasBaseUrl', 'maas_base_url',
                          'model_api_url_base', 'api_base', 'apiBase')
        if aksk_info:
            maas_base = aksk_info['baseUrl']
            account_id = account_id or aksk_info.get('accountId') or ''
        jwk = raw.get('dpopJwk') or raw.get('dpop_jwk')
        expires_raw = _pick(raw, 'expiresAt', 'expires_at', 'expiration')
        issued_raw = _pick(raw, 'stsIssuedAt', 'sts_issued_at')
        try:
            issued_at = float(issued_raw)
        except (TypeError, ValueError):
            issued_at = 0.0
        expires_at = client.sts_expiry(expires_raw)
        if not issued_at:
            issued_at = time.time() if (access and security) else 0.0

        try:
            uid = store.safe_id(
                account_id or self._resolve_uid(app_key, refresh, access,
                                                aksk_ak if aksk_info else ''))
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account') from exc

        old = store.read_account(uid) or {}
        credential_v3 = (raw.get('credentialV3') or raw.get('credential_v3'))
        if not isinstance(credential_v3, dict):
            old_v3 = old.get('credentialV3')
            credential_v3 = old_v3 if isinstance(old_v3, dict) else None
        enterprise_session = (raw.get('enterpriseSession')
                              or raw.get('enterprise_session'))
        if not isinstance(enterprise_session, dict):
            old_ent = old.get('enterpriseSession')
            enterprise_session = old_ent if isinstance(old_ent, dict) else None
        raw_login_context = _pick(raw, 'loginContext', 'login_context')
        if raw_login_context:
            login_context = client.normalize_login_context(raw_login_context)
        elif enterprise_session:
            login_context = 'enterprise'
        else:
            login_context = client.normalize_login_context(
                old.get('loginContext') or 'personal')
        has_clock_offset = ('clockOffsetMs' in raw
                            or 'clock_offset_ms' in raw)
        if not has_clock_offset:
            clock_offset = int(old.get('clockOffsetMs') or 0)
        else:
            parsed_offset = client.significant_clock_offset(
                raw.get('clockOffsetMs', raw.get('clock_offset_ms')))
            clock_offset = parsed_offset if parsed_offset is not None else 0
        principal_id = _pick(raw, 'principalId', 'principal_id',
                             'user_id', 'userId')
        oauth_creds = bool(refresh or (access and security))
        if aksk_info:
            auth_mode, stored_ak, stored_sk = (
                'aksk', aksk_ak, aksk_sk)
        elif oauth_creds:
            auth_mode, stored_ak, stored_sk = '', '', ''
        else:
            auth_mode = str(old.get('authMode') or '')
            stored_ak = str(old.get('ak') or '')
            stored_sk = str(old.get('sk') or '')
        account = {
            **old,
            'uid': uid,
            'authMode': auth_mode,
            'ak': stored_ak,
            'sk': stored_sk,
            'modelAppKey': app_key or str(old.get('modelAppKey') or ''),
            'modelAppSecret': app_secret or str(old.get('modelAppSecret') or ''),
            'maasBaseUrl': maas_base or str(old.get('maasBaseUrl') or ''),
            'access': access or str(old.get('access') or ''),
            'secret': secret or str(old.get('secret') or ''),
            'securityToken': security or str(old.get('securityToken') or ''),
            'projectId': _pick(raw, 'projectId', 'project_id', 'project')
            or str(old.get('projectId') or ''),
            # refresh token 是一次性轮换的：**只**在明确给了新值时才覆盖，
            # 否则补模型凭据 / 手工改备注会把还能用的续期密钥清掉。
            'refreshToken': refresh or str(old.get('refreshToken') or ''),
            'refreshExpiresAt': _pick(raw, 'refreshExpiresAt',
                                      'refresh_expires_at')
            or str(old.get('refreshExpiresAt') or ''),
            'dpopJwk': (jwk if isinstance(jwk, dict) else old.get('dpopJwk')),
            'codeVerifier': _pick(raw, 'codeVerifier', 'code_verifier')
            or str(old.get('codeVerifier') or ''),
            'oauthClient': _pick(raw, 'oauthClient', 'oauth_client', 'clientId')
            or str(old.get('oauthClient') or C.CLIENT_ID),
            'accountId': account_id or str(old.get('accountId') or ''),
            'userName': (_pick(raw, 'userName', 'user_name')
                         or str(old.get('userName') or '')),
            'principalId': principal_id or str(old.get('principalId') or ''),
            'principalUrn': _pick(raw, 'principalUrn', 'principal_urn')
            or str(old.get('principalUrn') or ''),
            'loginContext': login_context,
            'clockOffsetMs': clock_offset,
            'credentialV3': credential_v3,
            'enterpriseSession': enterprise_session,
            'stsExpiresAt': (expires_at if (access and security)
                             else float(old.get('stsExpiresAt') or 0)),
            'stsIssuedAt': (issued_at if (access and security)
                            else float(old.get('stsIssuedAt') or 0)),
            'expiresAt': (expires_raw if (access and security)
                          else str(old.get('expiresAt') or '')),
            'phone': _pick(raw, 'phone', 'mobile') or str(old.get('phone') or ''),
            'name': _pick(raw, 'name') or str(old.get('name') or ''),
            'nickname': _pick(raw, 'nickname', 'username', 'displayName',
                              'userName') or str(old.get('nickname') or ''),
            'proxy': _pick(raw, 'proxy', 'egress') or str(old.get('proxy') or ''),
            'source': _pick(raw, 'source') or str(old.get('source') or 'manual'),
            'platformState': str(old.get('platformState') or ''),
            'platformError': '',
            'lastRefreshError': '',
            'loginState': '正常',
        }
        self._credits.pop(uid, None)
        return store.public_account(store.save_account(account))

    def _resolve_uid(self, app_key: str, refresh: str, access: str = '',
                     ak: str = '') -> str:
        for account in store.list_accounts():
            existing = str(account.get('uid') or '')
            if not existing:
                continue
            if ak and str(account.get('ak') or '') == ak:
                return existing
            if app_key and str(account.get('modelAppKey') or '') == app_key:
                return existing
            if refresh and str(account.get('refreshToken') or '') == refresh:
                return existing
            if access and str(account.get('access') or '') == access:
                return existing
        return store.derive_uid(ak or app_key or refresh or access)

    # ── 订阅面续期 ────────────────────────────────────────
    async def _platform_auth(self, account: dict, *, force: bool = False) -> dict:
        """取一份可用的订阅面凭据；STS 到期就用 refresh token 续。"""
        auth = self._auth(account)
        if client.is_aksk_auth(account):
            return auth
        missing = [k for k in ('access', 'secret', 'securityToken')
                   if not str(auth.get(k) or '').strip()]
        refresh = str(auth.get('refreshToken') or '').strip()
        if not (auth.get('dpopJwk') and refresh):
            if missing:
                raise PlatformError(
                    '该账号没有订阅面凭据（STS 三元组），只能调模型，无法查询'
                    '额度 / 签到。请走网页登录，或在导入时带上 refresh token',
                    status=400, code='no_sts')
            return auth

        now = time.time()
        expire_at = float(auth.get('stsExpiresAt') or 0)
        issued_at = float(auth.get('stsIssuedAt') or 0)
        last_try = float(account.get('tokenRefreshAt') or 0)
        due = force or bool(missing) or client.should_refresh(
            expire_at, issued_at, now=now)
        if not due:
            return auth
        if not force and last_try and now - last_try < C.REFRESH_THROTTLE:
            # 60 秒内已经试过：不重复续。refresh token 是一次性轮换的，并发
            # 各续一次会把第二个请求的旧 token 换废（`STS5.1806`）。
            if not missing:
                return auth
            raise PlatformError('订阅凭据续期失败（刚刚尝试过），请稍后重试',
                                status=401, code='login_expired')

        proxy = self._proxy_for(account)
        timeout = runtime_settings.credits_timeout(self.name)
        try:
            renewed = await client.refresh_sts(auth, proxy=proxy,
                                               timeout=timeout)
        except PlatformError:
            # 续期失败不代表凭据坏了：只记一笔，继续用旧 STS（可能还能用）。
            try:
                store.patch_account(str(account.get('uid') or ''),
                                    {'tokenRefreshAt': now})
            except (FileNotFoundError, ValueError, OSError):
                pass
            if not missing:
                return auth
            raise

        # ⚠ refresh token 一次性轮换：**先落盘再使用**。落盘失败就不能把新
        # 凭据交出去——下一次续期拿的还是旧 token，只会得到 401。
        if 'clockOffsetMs' in renewed:
            try:
                raw_offset = renewed.get('clockOffsetMs')
                clock_offset = (int(raw_offset)
                                if raw_offset is not None else 0)
            except (TypeError, ValueError):
                clock_offset = 0
        else:
            clock_offset = int(auth.get('clockOffsetMs') or 0)
        patch: dict[str, Any] = {
            'access': renewed.get('access') or '',
            'secret': renewed.get('secret') or '',
            'securityToken': renewed.get('securityToken') or '',
            'projectId': renewed.get('projectId') or auth.get('projectId') or '',
            'refreshToken': renewed.get('refreshToken') or refresh,
            'refreshExpiresAt': (str(renewed.get('refreshExpiresAt') or '')
                                 or str(auth.get('refreshExpiresAt') or '')),
            'expiresAt': renewed.get('expiresAt') or '',
            'stsExpiresAt': renewed.get('stsExpiresAt') or 0,
            'stsIssuedAt': renewed.get('stsIssuedAt') or now,
            'clockOffsetMs': clock_offset,
            'tokenRefreshAt': now,
        }
        for key in ('userName', 'accountId'):
            if renewed.get(key):
                patch[key] = str(renewed[key])
        try:
            store.patch_account(str(account.get('uid') or ''), patch)
        except (FileNotFoundError, ValueError, OSError) as exc:
            raise PlatformError(
                f'新订阅凭据落盘失败，为避免丢失一次性 refresh token 已中止：{exc}',
                status=503, code='persist_failed') from exc

        auth.update({k: patch[k] for k in (
            'access', 'secret', 'securityToken', 'projectId',
            'refreshToken', 'refreshExpiresAt', 'clockOffsetMs')})
        if patch.get('userName'):
            auth['userName'] = patch['userName']
        if patch.get('accountId'):
            auth['accountId'] = patch['accountId']
        auth['stsExpiresAt'] = patch['stsExpiresAt']
        auth['stsIssuedAt'] = patch['stsIssuedAt']
        account.update(patch)

        # STS 已落盘；下面全是 best-effort 派生刷新（IAMv3 / 模型凭据 /
        # 企业会话），失败保留旧值，绝不影响刚换到的续期凭据。
        try:
            derived = await client.refresh_derived(
                auth, proxy=proxy, timeout=timeout)
        except Exception:  # noqa: BLE001
            derived = {}
        if isinstance(derived, dict) and derived:
            try:
                store.patch_account(str(account.get('uid') or ''), derived)
            except (FileNotFoundError, ValueError, OSError):
                pass
            else:
                account.update(derived)
            for key in ('modelAppKey', 'modelAppSecret', 'maasBaseUrl',
                        'credentialV3', 'enterpriseSession', 'accountId',
                        'principalId', 'userName'):
                if key in derived:
                    auth[key] = derived[key]
        return auth

    async def _call_platform(
        self, account: dict,
        call: Callable[[dict], Awaitable[Any]],
        *, force_refresh: bool = False,
    ) -> Any:
        """一次订阅面调用；401 时强制续一次再重试。"""
        auth = await self._platform_auth(account, force=force_refresh)
        try:
            return await call(auth)
        except PlatformError as exc:
            if (exc.status != 401 or force_refresh
                    or client.is_aksk_auth(account)):
                raise
            auth = await self._platform_auth(account, force=True)
            return await call(auth)

    # ── 刷新 / 探活 ───────────────────────────────────────
    async def refresh_account(self, account_id: str, *,
                              force: bool = False) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        if not self._credential(account) and not self._can_subscribe(account):
            raise PlatformError('OfficeAce 账号缺少凭据', status=401,
                                code='login_expired')
        timeout = runtime_settings.credits_timeout(self.name)
        proxy = self._proxy_for(account)
        patch: dict[str, Any] = {'refreshedAt': store.iso_from_epoch(time.time())}
        invalid = False

        if self._credential(account):
            try:
                await client.fetch_models(self._auth(account), proxy=proxy,
                                          timeout=timeout)
            except PlatformError as exc:
                if exc.status == 401:
                    invalid = True
                    patch['loginState'] = '登录已失效'
                    patch['lastRefreshError'] = exc.message[:200]
                else:
                    # 400 / 404 之类是「这次探活请求有问题」，不是凭据失效：
                    # 保留原来的登录态，别因为一次坏请求就把号标成过期。
                    patch['loginState'] = str(account.get('loginState') or '正常')
            else:
                patch['loginState'] = '正常'
                patch['lastRefreshError'] = ''

        if self._can_subscribe(account) and not invalid:
            if client.is_aksk_auth(account):
                try:
                    result = await client.aksk_subscription(
                        self._auth(account), proxy=proxy, timeout=timeout)
                except PlatformError as exc:
                    patch['platformState'] = ('expired' if exc.status == 401
                                              else 'error')
                    patch['platformError'] = exc.message[:200]
                else:
                    status = int(result.get('status') or 0)
                    payload = result.get('json')
                    if status in (401, 403):
                        patch['platformState'] = 'expired'
                        patch['platformError'] = (
                            '订阅被拒绝；AK/SK 可能已失效或被吊销')
                    elif status == 429:
                        patch['platformState'] = 'error'
                        patch['platformError'] = '订阅查询被限流；请稍后重试'
                    elif not result.get('ok'):
                        patch['platformState'] = 'error'
                        patch['platformError'] = (
                            f'订阅查询失败：HTTP {status}')
                    else:
                        why = client.aksk_vendor_error(payload)
                        if why:
                            patch['platformState'] = 'error'
                            patch['platformError'] = (
                                f'OfficeAce 订阅：{why}')[:200]
                        else:
                            usage = client.aksk_usage_of(payload)
                            windows = usage.get('windows') or []
                            remaining = 0.0
                            if windows:
                                main = windows[0]
                                remaining = max(
                                    0.0,
                                    float(main.get('limit') or 0)
                                    - float(main.get('amount') or 0))
                            patch['platformState'] = 'ok'
                            patch['platformError'] = ''
                            patch['points'] = remaining
                            patch['pointsAt'] = int(time.time())
                            if (usage.get('plan')
                                    and not str(account.get('plan') or '')):
                                patch['plan'] = usage['plan']
            else:
                async def _sub(auth: dict) -> dict:
                    return await client.fetch_subscription(auth, proxy=proxy,
                                                           timeout=timeout)

                try:
                    raw = await self._call_platform(account, _sub,
                                                    force_refresh=force)
                except PlatformError as exc:
                    patch['platformState'] = ('expired' if exc.status == 401
                                              else 'error')
                    patch['platformError'] = exc.message[:200]
                else:
                    windows = client.subscription_windows(raw)
                    patch['platformState'] = 'ok'
                    patch['platformError'] = ''
                    patch['points'] = float(windows['remaining'])
                    patch['pointsAt'] = int(time.time())
                    if windows.get('plan') and not str(account.get('plan') or ''):
                        patch['plan'] = windows['plan']
                    # 续期成功的新 STS / refresh token 已由 `_platform_auth`
                    # 落盘，这里不再重复写（否则会把刚续到的值覆盖成旧值）。
                    who = raw.get('user') if isinstance(raw.get('user'), dict) else {}
                    if who:
                        if not str(account.get('phone') or ''):
                            phone = str(who.get('phone') or who.get('mobile') or '')
                            if phone:
                                patch['phone'] = phone
                        if not str(account.get('nickname') or ''):
                            nick = str(who.get('nickname') or who.get('name') or '')
                            if nick:
                                patch['nickname'] = nick

        saved = store.patch_account(uid, patch)
        if invalid:
            raise PlatformError(patch.get('lastRefreshError') or 'OfficeAce 凭据已失效',
                                status=401, code='login_expired')
        return store.public_account(saved)

    # ── 签到 ──────────────────────────────────────────────
    async def checkin(self, account_id: str) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        if not self._can_subscribe(account):
            raise PlatformError(
                '该账号没有订阅面凭据（STS / refresh token），只能调模型，'
                '无法签到。请走网页登录', status=400, code='no_sts')
        timeout = runtime_settings.credits_timeout(self.name)
        proxy = self._proxy_for(account)
        if client.is_aksk_auth(account):
            outcome = await client.aksk_checkin(
                self._auth(account), proxy=proxy, timeout=timeout)
            kind = str(outcome.get('outcome') or 'failed')
            credit = int(outcome.get('credit') or 0)
            message = str(outcome.get('message') or '')
            ok = kind in ('claimed', 'done')
            self._write_checkin(uid, ok=ok, reward=credit, message=message)
            if kind == 'failed':
                raise PlatformError(message or '签到领取失败', status=502,
                                    code='upstream_error')
            return {
                'ok': ok,
                'checked_in': kind == 'claimed',
                'already': kind == 'done',
                'earned_credit': credit,
                'reward': credit,
                'message': message,
                'uid': uid,
                'realm': store.STORE.realm,
            }

        async def _sub(auth: dict) -> dict:
            return await client.fetch_subscription(auth, proxy=proxy,
                                                   timeout=timeout)

        try:
            before = await self._call_platform(account, _sub)
        except PlatformError:
            before = {}
        before_used = float(
            client.subscription_windows(before).get('used') or 0) if before else 0.0

        async def _claim(auth: dict) -> dict:
            return await client.bonus_claim(auth, proxy=proxy, timeout=timeout)

        try:
            result = await self._call_platform(account, _claim)
        except PlatformError as exc:
            self._write_checkin(uid, ok=False, reward=0,
                                message=exc.message or '签到领取失败')
            raise PlatformError(exc.message or '签到领取失败', status=exc.status,
                                code=exc.code, payload=exc.payload) from exc

        outcome = client.checkin_outcome(result)
        claimed = outcome['outcome'] == 'claimed'
        granted = int(outcome.get('credit') or 0)
        message = str(outcome.get('message') or '')

        # 回读核对：签到接口幂等，「2xx + 空 bonus_skus」= 今天已经领过。要
        # 区分「刚刚真的到账」与「早就领过」，只能比对订阅里的 `used` 增量。
        after: dict = {}
        if claimed:
            try:
                after = await self._call_platform(account, _sub)
            except PlatformError:
                after = {}
        if after:
            after_used = float(client.subscription_windows(after).get('used') or 0)
            before_w = client.subscription_windows(before) if before else {}
            after_w = client.subscription_windows(after)
            # 服务端没报点数（重复领取命中幂等分支）时，用「总额增长」当增量；
            # 报了点数就别用总额覆盖它——那会丢掉活动名。
            grown = float(after_w.get('total') or 0) - float(
                before_w.get('total') or 0)
            if granted <= 0 and grown > 0:
                granted = int(round(grown))
                message = f'签到成功 +{granted}'
            elif granted > 0 and after_used < before_used:
                # 总账落后（缓存 / 延迟），以接口报的为准，但记一笔不一致。
                message = f'{message}（订阅总账暂未更新）'

        ok = claimed
        self._write_checkin(uid, ok=ok, reward=granted, message=message)
        return {
            'ok': ok,
            'checked_in': claimed,
            'already': claimed and granted <= 0,
            'earned_credit': granted,
            'reward': granted,
            'message': message,
            'uid': uid,
            'realm': store.STORE.realm,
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
        if not self._can_subscribe(account):
            raise PlatformError(
                '该账号没有订阅面凭据（STS / refresh token），只能调模型，'
                '无法查询积分', status=400, code='no_sts')
        cached = self._credits.get(uid)
        if cached and cached[0] > time.time():
            return cached[1]
        timeout = runtime_settings.credits_timeout(self.name)
        proxy = self._proxy_for(account)

        if client.is_aksk_auth(account):
            usage = await client.aksk_usage(
                self._auth(account), proxy=proxy, timeout=timeout)
            if usage.get('error'):
                message = str(usage.get('error') or '积分查询失败')
                status = 401 if ('拒绝' in message or '失效' in message) else 502
                raise PlatformError(
                    message, status=status,
                    code='login_expired' if status == 401 else 'upstream_error')
            windows = usage.get('windows') if isinstance(
                usage.get('windows'), list) else []
            main = windows[0] if windows and isinstance(windows[0], dict) else {}
            limit = float(main.get('limit') or 0)
            used = float(main.get('amount') or 0)
            remain = max(0.0, limit - used)
            cstate = account.get('checkin')
            checked_in = (isinstance(cstate, dict)
                          and str(cstate.get('checked_day') or '') == _today())
            expires: list[dict] = []

            def _add_expire(amount: float, iso: str, label: str) -> None:
                epoch = client.sts_expiry(iso)
                if amount > 0 and epoch:
                    expires.append({'amount': float(amount),
                                    'expire_at': int(epoch),
                                    'label': label})

            if main.get('runsOutAt'):
                _add_expire(float(main.get('runsOut') or 0),
                            str(main.get('runsOutAt')), '积分')
            for window in windows:
                if not isinstance(window, dict):
                    continue
                if not window.get('resetsAt'):
                    continue
                if window is main and not window.get('aside'):
                    continue
                w_limit = float(window.get('limit') or 0)
                w_amount = float(window.get('amount') or 0)
                if w_limit > 0:
                    _add_expire(max(0.0, w_limit - w_amount),
                                str(window.get('resetsAt')),
                                str(window.get('name') or '积分'))
            expires.sort(key=lambda item: item['expire_at'])
            out = {
                'uid': uid,
                'realm': store.STORE.realm,
                'credits': int(round(remain)),
                'remain': remain,
                'limit': limit,
                'used': used,
                'unit': 'credits',
                'expires': expires,
                'next_expire_at': expires[0]['expire_at'] if expires else None,
                'checkin_credits': None,
                'checked_in': checked_in,
                'checkin_included': True,
                'source': 'officeace/subscription',
            }
            if usage.get('plan'):
                out['plan_name'] = usage['plan']
            if usage.get('until'):
                out['until'] = usage['until']
            self._credits[uid] = (
                time.time() + runtime_settings.credits_ttl(self.name), out)
            return out

        async def _sub(auth: dict) -> dict:
            return await client.fetch_subscription(auth, proxy=proxy,
                                                   timeout=timeout)

        raw = await self._call_platform(account, _sub)
        windows = client.subscription_windows(raw)
        cstate = account.get('checkin')
        checked_in = (isinstance(cstate, dict)
                      and str(cstate.get('checked_day') or '') == _today())
        # 只给有到期的包画有效期（trial 套餐不带到期，照实留空）。
        expires = [
            {'amount': float(bucket['remaining']),
             'expire_at': int(bucket['expires_at']),
             'label': str(bucket['name'])}
            for bucket in windows['active']
            if bucket.get('expires_at') and bucket['remaining'] > 0
        ]
        expires.sort(key=lambda item: item['expire_at'])
        out = {
            'uid': uid,
            'realm': store.STORE.realm,
            'credits': int(round(float(windows['remaining']))),
            'remain': float(windows['remaining']),
            'limit': float(windows['total']),
            'used': float(windows['used']),
            'unit': 'credits',
            'expires': expires,
            'next_expire_at': expires[0]['expire_at'] if expires else None,
            # 签到奖池已经并进套餐池（同一个 `officeace_points` 口径），
            # 所以没有独立奖池，也不能再相加。
            'checkin_credits': None,
            'checked_in': checked_in,
            'checkin_included': True,
            'source': 'officeace/subscription',
        }
        if windows.get('plan'):
            out['plan_name'] = windows['plan']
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
        if self._can_subscribe(account):
            try:
                snap = await self.credits(account_id)
            except PlatformError as exc:
                out['errors'].append({'endpoint': 'subscription',
                                      'code': exc.code,
                                      'message': exc.message})
            else:
                out['session_usage'] = {'available': snap['remain'],
                                        'at': int(time.time())}
                out['entitlement'] = {'quota_known': True,
                                      'remaining': snap['remain'],
                                      'limit': snap.get('limit'),
                                      'used': snap.get('used')}
        if out['session_usage'] is None and self._credential(account):
            # 只有模型凭据：能对话，但读不到积分（两组凭据用途分离）。
            out['entitlement'] = {
                'quota_known': False,
                'api_key': store.mask(self._credential(account)),
            }
            out['notes'] = ['该账号只配置了模型网关凭据，读不到订阅积分']
        return out

    # ── 网页登录（华为云账号 OAuth）────────────────────────
    def login_start(self, *, realm: str | None = None,
                    mode: str | None = None,
                    skip_existing: bool = False) -> dict:
        """发起登录。果办只有一种登录方式，`mode` 只为符合路由的统一签名。"""
        from . import login as loginmod  # noqa: PLC0415 —— login 反向依赖 adapter
        return loginmod.start(realm, mode, skip_existing=skip_existing)

    def login_poll(self, login_id: str) -> dict:
        from . import login as loginmod  # noqa: PLC0415
        return loginmod.poll(login_id)

    def login_cancel(self, login_id: str) -> bool:
        from . import login as loginmod  # noqa: PLC0415
        return loginmod.cancel(login_id)

    # ── 从本机客户端导入 ──────────────────────────────────
    def import_from_desktop(self, *, realm: str | None = None) -> dict:
        """一键导入本机果办桌面端 `models.json` 的模型网关凭据（只读）。"""
        from . import desktop  # noqa: PLC0415 —— 只被这条路径使用

        imported: list[dict] = []
        failed: list[dict] = []
        for account in desktop.read_accounts():
            try:
                imported.append(self.import_account(account))
            except (PlatformError, ValueError) as exc:
                failed.append({
                    'uid': str(account.get('id')
                               or account.get('modelAppKey') or '')[:16],
                    'error': getattr(exc, 'message', str(exc)),
                })
        return {
            'platform': self.name,
            'sources': [str(item['path']) for item in desktop.storage_paths()],
            'imported': imported,
            'failed': failed,
        }

    def import_local_bundle(self, files: object) -> dict:
        """登录器「从本机导入」：解用户电脑上传的 `models.json`。

        与 `import_from_desktop` 的区别只在**文件从哪来**：那条路径读的是
        token-farm 所在机器，这里读的是用户电脑（经登录器上传）。`models.json`
        是明文 JSON，客户端只负责按路径读成 base64，解析与字段提取在
        `desktop.read_bundle`。
        """
        from . import desktop  # noqa: PLC0415

        imported: list[dict] = []
        failed: list[dict] = []
        for account in desktop.read_bundle(files):
            try:
                imported.append(self.import_account(account))
            except (PlatformError, ValueError) as exc:
                failed.append({
                    'uid': str(account.get('id')
                               or account.get('modelAppKey') or '')[:16],
                    'error': getattr(exc, 'message', str(exc)),
                })
        return {'platform': self.name, 'imported': imported, 'failed': failed}

    @staticmethod
    def local_import_spec() -> list[dict]:
        """manifest 里「从本机读哪些文件」的清单（客户端读、服务端解）。

        果办桌面端的模型网关凭据在明文 `models.json` 里；账号 id 夹在路径里
        （`routing_state/users/<账号ID>/models.json`），所以用 `*` 通配符让客户端
        把所有账号的文件都读上来，服务端再按 key 去重。`OFFICEACE_CLIENT_DIR`
        是官方的覆盖变量（可以直接指向某个 models.json 或搜索根目录）。
        """
        from . import desktop  # noqa: PLC0415

        name = desktop.C.DESKTOP_MODELS_FILE
        return [
            {'name': name,
             'path': f'~/AppData/Roaming/.office-claw/.jiuwenclaw/config/'
                     f'routing_state/users/*/{name}',
             'env': 'OFFICEACE_CLIENT_DIR', 'subdir': 'routing_state/users/*'},
            {'name': name,
             'path': f'~/AppData/Roaming/.office-claw/config/routing_state/'
                     f'users/*/{name}',
             'env': 'OFFICEACE_CLIENT_DIR', 'subdir': 'routing_state/users/*'},
            {'name': name,
             'path': f'~/AppData/Roaming/.jiuwenclaw/config/routing_state/'
                     f'users/*/{name}',
             'env': 'OFFICEACE_CLIENT_DIR', 'subdir': 'routing_state/users/*'},
        ]


adapter = OfficeAceAdapter()
