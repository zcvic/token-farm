"""华为云 CodeArts 码道（CodeArts Agent）平台适配器。

与其它原生平台同构：本文件只负责**策略**，协议在 `client.py`，签名 / DPoP 在
`signer.py` / `dpop.py`。

CodeArts 与其它平台最大的三处不同：

  1. **凭证是一组 STS 临时凭据**（AK/SK + `security_token`），约 1 小时有效。
     每个业务请求都要用 AK/SK 做一次 `SDK-HMAC-SHA256` 签名；
  2. **`refresh_token` 一次性轮换**，且与 `client_id` + DPoP 私钥三者绑定。
     刷新成功必须**先落盘再使用**（同 Cline / MiniMax / 小浣熊）；
  3. **模型目录按账号**：限时福利模型是授予到账号的，对话时必须带
     `maas_type: benefit`，漏带就是 `model is not registered`。

`realm_aware=False`：只有华为云商业版 `cn-north-4`，账号与模型统一 `cn`。
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from typing import Any, AsyncIterator, Callable

from ... import config, db
from ...services.session_affinity import SessionAffinity, affinity_key
from .. import settings as runtime_settings
from ..base import ChatContext, PlatformAdapter, PlatformChat, PlatformError
from ..creditcooling import is_quota_failure, quota_cooling_reason
from ..limiter import AccountLimiter
from . import catalog, client, constants as C, dpop, store

logger = logging.getLogger('workbuddy.platforms.codearts')

SETTING_MODELS_ATTEMPT = 'platforms.codearts.models_attempt'

# 积分耗尽 / 每日额度用尽：等次日发放或充值，冻 10 分钟足够让批量任务改投。
CREDITS_COOLDOWN_SECONDS = 600

# 上游账号级并发会话槽只有 3 个，且槽位释放有延迟（参考实现实测 >15s）。
# 所有候选账号都回 `TM.00001041` 时，先等一轮再重扫——比立刻把 429 甩给
# 客户端更接近官方客户端的行为（官方会排队重试）。轮数是**有界**的，避免
# 把请求无限期挂住。两轮 ≈ 16s。
QUEUE_RETRY_DELAY = 8.0
QUEUE_WAIT_ROUNDS = 2


# ── 小工具 ──────────────────────────────────────────────────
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


def _credit_number(value: object) -> float | int:
    """积分显示口径：整数就回 int，有小数（部分福利按小数计）保留两位。"""
    number = _num(value) or 0.0
    return int(number) if float(number).is_integer() else round(number, 2)


def _checkin_today(account: dict) -> tuple[bool, float | None]:
    """本地签到记录里今天是否已签到，以及当天实际到账的积分。"""
    checkin = account.get('checkin')
    if not isinstance(checkin, dict):
        return False, None
    if str(checkin.get('last_result') or '') != 'ok':
        return False, None
    at = _num(checkin.get('last_at'))
    if not at or at <= 0:
        return False, None
    today = time.strftime('%Y-%m-%d')
    if time.strftime('%Y-%m-%d', time.localtime(at)) != today:
        return False, None
    return True, _num(checkin.get('reward')) or 0.0


def _account_weight(account: dict) -> float:
    value = _num(account.get('weight'))
    if value is None or value <= 0:
        return 1.0
    return min(store.WEIGHT_MAX, max(store.WEIGHT_MIN, value))


def _noop() -> None:
    """未占位时的空释放动作。"""


def _lease_releaser(limiter: AccountLimiter, lease) -> Callable[[], None]:
    released = False

    def release() -> None:
        nonlocal released
        if released:
            return
        released = True
        limiter.release(lease)

    return release


class CodeArtsAdapter(PlatformAdapter):
    name = 'codearts'
    label = '华为云 CodeArts 码道'
    # 每日签到 + 新用户积分（`/v1/ops/*`）。
    supports_checkin = True
    # 网页登录：本机回环回调 + ticket 轮询双通道。
    supports_web_login = True
    # 凭证是 AK/SK + security_token 一组 JSON，不是整段 Cookie。
    supports_cookie_import = False
    supports_key_import = True
    # 参考实现永久 AK/SK：auth methods 收 AK / SK 两个字段。
    import_fields = ('ak', 'sk')
    # 单区域（华为云商业版 cn-north-4）。
    realm_aware = False
    homepage = 'https://codearts.huaweicloud.com'

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}
        # 签到必须串行（`/v1/ops/claim` 的幂等键按毫秒生成，并发会重复领取）。
        self._checkin_locks: dict[str, asyncio.Lock] = {}
        self._last_used: dict[str, float] = {}
        # uid -> (security_token 到期时刻, Credential)。refresh token 永远以
        # 磁盘为准：它是一次性的，内存副本轮换后立刻过期。
        self._creds: dict[str, tuple[float, client.Credential]] = {}
        # uid -> (过期时刻, 探活结果)
        self._probes: dict[str, tuple[float, dict]] = {}
        # uid -> (过期时刻, credits 结果)
        self._credits: dict[str, tuple[float, dict]] = {}
        # (小写模型 id, 是否福利) -> 上游确认可用的精确拼写
        self._model_ids: dict[tuple[str, bool], str] = {}
        self._limiter = AccountLimiter(self.name)
        self._swrr: dict[str, float] = {}
        self._affinity = SessionAffinity()
        self._model_meta: dict[str, dict] = {}

    # ── 内部工具 ──────────────────────────────────────────
    def _lock(self, account_id: str) -> asyncio.Lock:
        lock = self._locks.get(account_id)
        if lock is None:
            lock = self._locks[account_id] = asyncio.Lock()
        return lock

    def _checkin_lock(self, account_id: str) -> asyncio.Lock:
        lock = self._checkin_locks.get(account_id)
        if lock is None:
            lock = self._checkin_locks[account_id] = asyncio.Lock()
        return lock

    def _require(self, account_id: object) -> dict:
        account = store.read_account(account_id)
        if not account:
            raise PlatformError('账号不存在', status=404, code='account_not_found')
        return account

    def _proxy_for(self, account: dict) -> str | None:
        try:
            return config.resolve_account_proxy(account)
        except ValueError as exc:
            raise PlatformError(str(exc), status=503,
                                code='proxy_invalid') from exc

    @staticmethod
    def _refresh_of(account: dict) -> str:
        return str(account.get('refreshToken') or '').strip()

    def _mark_expired(self, uid: str, message: str = '') -> None:
        # 永久 AK/SK 没有「登录失效」语义：401 不把账号标成失效。
        try:
            account = store.read_account(uid)
        except (FileNotFoundError, ValueError, OSError):
            account = None
        if isinstance(account, dict) and store.is_aksk_account(account):
            return
        try:
            store.patch_account(uid, {
                'loginState': '登录已失效',
                'lastRefreshError': str(message or '')[:200],
            })
        except (FileNotFoundError, ValueError, OSError):
            pass

    def _timeout(self, field: str, fallback: float) -> float:
        try:
            getter = getattr(runtime_settings, field)
            value = float(getter(self.name))
        except Exception:  # noqa: BLE001 —— 配置读不到时不能把请求打挂
            return fallback
        return value if value > 0 else fallback

    # ── 令牌 ─────────────────────────────────────────────
    async def _token_for(self, account: dict, *, proxy: str | None,
                         force: bool = False) -> client.Credential:
        """取（或轮换）一份可用的 STS 临时凭据。

        refresh token 是**一次性**的：上游换发后旧的立即作废。因此刷新成功
        必须先把新 token 落盘，再返回给调用方；并发刷新由账号级锁串行。
        """
        uid = str(account.get('uid') or '')
        if store.is_aksk_account(account):
            fresh = store.read_account(uid) or account
            permanent = client.Credential(
                fresh.get('ak') or fresh.get('accessKeyId'),
                fresh.get('sk') or fresh.get('secretAccessKey'),
                '', permanent=True)
            if not permanent:
                raise PlatformError('CodeArts 账号缺少永久 AK/SK', status=401,
                                    code='login_expired')
            return permanent
        now = time.time()
        cached = self._creds.get(uid)
        if cached and not force and cached[0] - C.TOKEN_SKEW_SECONDS > now:
            return cached[1]

        async with self._lock(uid):
            cached = self._creds.get(uid)
            if cached and not force \
                    and cached[0] - C.TOKEN_SKEW_SECONDS > time.time():
                return cached[1]

            fresh = store.read_account(uid) or account
            current = client.Credential.of(fresh)
            expires = store.epoch_from_iso(fresh.get('expiredAt'))
            if not force and current and expires - C.TOKEN_SKEW_SECONDS > now:
                self._creds[uid] = (expires, current)
                return current

            refresh_token = self._refresh_of(fresh)
            if not refresh_token:
                if current and (not expires or expires > now):
                    self._creds[uid] = (expires or now + C.TOKEN_SKEW_SECONDS,
                                        current)
                    return current
                self._mark_expired(uid, 'STS 临时凭证已过期且没有 refresh_token')
                raise PlatformError(
                    'CodeArts 凭证已过期，请重新登录（该账号没有 refresh_token）',
                    status=401, code='login_expired')

            jwk = fresh.get('dpopJwk')
            try:
                dpop.normalize_jwk(jwk)
            except ValueError as exc:
                self._mark_expired(uid, str(exc))
                raise PlatformError(
                    f'CodeArts DPoP 私钥不可用，请重新登录：{exc}',
                    status=401, code='login_expired') from exc

            try:
                token = await client.refresh(
                    refresh_token,
                    str(fresh.get('codeVerifier') or ''),
                    jwk,
                    client_id=str(fresh.get('clientId') or C.CLIENT_ID),
                    proxy=proxy,
                    timeout=self._timeout('request_timeout', C.TOKEN_TIMEOUT))
            except PlatformError as exc:
                if exc.status == 401:
                    self._mark_expired(uid, exc.message)
                else:
                    try:
                        store.patch_account(uid, {
                            'lastRefreshError': exc.message[:200]})
                    except (FileNotFoundError, ValueError, OSError):
                        pass
                raise

            patch: dict[str, Any] = {
                'accessKeyId': str(token.get('access_key_id') or ''),
                'secretAccessKey': str(token.get('secret_access_key') or ''),
                'securityToken': str(token.get('security_token') or ''),
                'expiredAt': store.iso_from_epoch(token.get('expires_at'))
                or str(token.get('expiration') or ''),
                'refreshToken': str(token.get('refresh_token') or '')
                or refresh_token,
                'refreshedAt': store.iso_from_epoch(time.time()),
                'lastRefreshError': '',
                'loginState': '正常',
            }
            if not patch['securityToken'] or not patch['accessKeyId']:
                # 刷新接口回了 200 却没有凭据：旧 refresh token 可能已经轮换掉了，
                # 这时只剩「重新登录」一条路，不能把空凭据写进账号。
                self._mark_expired(uid, '刷新响应缺少 STS 凭据')
                raise PlatformError(
                    'CodeArts 刷新响应缺少 STS 凭据，请重新登录',
                    status=401, code='login_expired')
            if token.get('user_id') and not str(fresh.get('userId') or ''):
                patch['userId'] = token['user_id']
            if token.get('user_name') and not str(fresh.get('userName') or ''):
                patch['userName'] = token['user_name']
            if token.get('domain_id') and not str(fresh.get('domainId') or ''):
                patch['domainId'] = token['domain_id']
            try:
                store.patch_account(uid, patch)
            except (FileNotFoundError, ValueError, OSError) as exc:
                # 已经作废旧 refresh token，落盘失败就等于账号掉线：必须让
                # 调用方知道，不能假装成功继续用一份下次就失效的凭据。
                raise PlatformError(
                    f'CodeArts 新令牌落盘失败：{exc}', status=500,
                    code='store_error') from exc

            cred = client.Credential(patch['accessKeyId'],
                                     patch['secretAccessKey'],
                                     patch['securityToken'])
            new_expires = token.get('expires_at') or (
                time.time() + C.ACCESS_TTL_SECONDS)
            self._creds[uid] = (float(new_expires), cred)
            return cred

    def _drop_token(self, uid: str) -> None:
        self._creds.pop(str(uid or ''), None)

    # ── 账号 ──────────────────────────────────────────────
    def list_accounts(self) -> list[dict]:
        return [store.public_account(a) for a in store.list_accounts()]

    def export_accounts(self) -> list[dict]:
        """导出含明文凭据的账号，仅供管理员导出接口调用。"""
        return store.list_accounts()

    def find_existing_account(self, payload: dict) -> dict | None:
        """按身份推导 uid，已有同身份记录时返回脱敏账号（双登录判断用）。"""
        if not isinstance(payload, dict):
            return None
        try:
            normalized = store.normalize_credentials(payload)
        except ValueError:
            return None
        body = payload.get('account') if isinstance(payload.get('account'),
                                                     dict) else payload
        try:
            uid = normalized['uid']
            uid = store.safe_id(uid) if uid else store.derive_uid(
                normalized['uid'], normalized['userName'])
        except ValueError:
            uid = ''
        if uid:
            existing = store.read_account(uid)
            if existing:
                return store.public_account(existing)
        # 老记录可能是按 user_id / userName / refresh token 存的，uid 推导
        # 规则不完全一致：按身份字段再扫一遍，避免同一个人多出一条账号。
        user_id = str(body.get('userId') or body.get('user_id')
                      or body.get('uid') or '').strip()
        user_name = str(normalized.get('userName') or '').strip()
        refresh = str(normalized.get('refreshToken') or '').strip()
        aksk_ak = str(normalized.get('ak') or '').strip()
        for account in store.list_accounts():
            if user_id and str(account.get('userId') or '') == user_id:
                return store.public_account(account)
            if user_name and str(account.get('userName') or '') == user_name:
                return store.public_account(account)
            if refresh and str(account.get('refreshToken') or '') == refresh:
                return store.public_account(account)
            if aksk_ak and (str(account.get('ak') or '') == aksk_ak
                            or (store.is_aksk_account(account)
                                and str(account.get('accessKeyId') or '')
                                == aksk_ak)):
                return store.public_account(account)
        return None

    def import_account(self, payload: dict) -> dict:
        """导入账号：STS 临时凭据 +（推荐）refresh token + DPoP 私钥。

        接受 `{account: {...}}` 与扁平对象两种形状，也兼容参考实现的
        `auths/codearts-*.json`（`credentials` 嵌套 / `cloud_dragon_token` /
        `dpop_private_key`）。导入阶段**不联网**：第一次刷新 / 探活发生在
        `refresh_account` 或第一次对话时。
        """
        if not isinstance(payload, dict):
            raise PlatformError('账号必须是 JSON 对象', status=400,
                                code='invalid_account')
        try:
            normalized = store.normalize_credentials(payload)
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account') from exc

        aksk_ak = str(normalized.get('ak') or '').strip()
        aksk_sk = str(normalized.get('sk') or '').strip()
        if aksk_ak or aksk_sk:
            if not aksk_ak or not aksk_sk:
                raise PlatformError('AK 和 SK 都不能为空', status=400,
                                    code='invalid_account')
            try:
                client.verify_ca_aksk_sync(
                    aksk_ak, aksk_sk,
                    proxy=normalized.get('proxy') or None)
            except PlatformError as exc:
                raise PlatformError(
                    client.ca_redacted(aksk_ak, aksk_sk, exc.message),
                    status=exc.status, code=exc.code) from exc
            uid = str(normalized.get('uid') or '').strip()
            if not uid:
                for account in store.list_accounts():
                    if str(account.get('ak') or '') == aksk_ak or (
                            store.is_aksk_account(account)
                            and str(account.get('accessKeyId') or '')
                            == aksk_ak):
                        uid = str(account.get('uid') or '')
                        break
            try:
                if uid:
                    uid = store.safe_id(uid)
                else:
                    derived = 'ca_ak_' + hashlib.sha256(
                        f'aksk:{aksk_ak}'.encode('utf-8')).hexdigest()[:24]
                    uid = store.derive_uid(explicit=derived)
            except ValueError as exc:
                raise PlatformError(str(exc), status=400,
                                    code='invalid_account') from exc
            old = store.read_account(uid) or {}
            account = {
                **old,
                'uid': uid,
                'authMode': 'aksk',
                'ak': aksk_ak,
                'sk': aksk_sk,
                'accessKeyId': aksk_ak,
                'secretAccessKey': aksk_sk,
                'securityToken': '',
                'expiredAt': '',
                'refreshToken': '',
                'refreshExpiredAt': '',
                'codeVerifier': '',
                'dpopJwk': None,
                'userId': normalized['uid'] or str(old.get('userId') or ''),
                'userName': normalized['userName']
                or str(old.get('userName') or ''),
                'domainId': normalized['domainId']
                or str(old.get('domainId') or ''),
                'proxy': normalized['proxy'] or str(old.get('proxy') or ''),
                'source': normalized['source']
                or str(old.get('source') or 'manual'),
                'lastRefreshError': '',
                'loginState': '正常',
                'refreshedAt': store.iso_from_epoch(time.time()),
            }
            self._drop_token(uid)
            self._probes.pop(uid, None)
            self._credits.pop(uid, None)
            return store.public_account(store.save_account(account))

        refresh = normalized['refreshToken']
        access = normalized['securityToken']
        if not refresh and not (access and normalized['accessKeyId']):
            raise PlatformError(
                '需要提供 CodeArts 的 security_token + AK/SK，或 refresh_token',
                status=400, code='invalid_account')

        try:
            uid = normalized['uid']
            if uid:
                uid = store.safe_id(uid)
            else:
                uid = store.derive_uid(
                    normalized['uid'], normalized['userName'])
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account') from exc

        old = store.read_account(uid) or {}
        dpop_jwk = normalized.get('dpopJwk') or old.get('dpopJwk')
        if dpop_jwk is not None:
            try:
                dpop_jwk = dpop.normalize_jwk(dpop_jwk)
            except ValueError as exc:
                raise PlatformError(f'DPoP 私钥无效：{exc}', status=400,
                                    code='invalid_account') from exc

        expires = store.epoch_from_iso(normalized['expiredAt'])
        if not expires and access:
            expires = time.time() + C.ACCESS_TTL_SECONDS
        refresh_expires = store.epoch_from_iso(normalized['refreshExpiredAt'])
        if not refresh_expires and refresh:
            refresh_expires = time.time() + C.REFRESH_TTL_SECONDS

        account = {
            **old,
            'uid': uid,
            'authMode': '',
            'ak': '',
            'sk': '',
            'userId': normalized['uid'] or str(old.get('userId') or ''),
            'userName': normalized['userName'] or str(old.get('userName') or ''),
            'domainId': normalized['domainId'] or str(old.get('domainId') or ''),
            'accessKeyId': normalized['accessKeyId'],
            'secretAccessKey': normalized['secretAccessKey'],
            'securityToken': access,
            'expiredAt': store.iso_from_epoch(expires),
            'refreshToken': refresh or str(old.get('refreshToken') or ''),
            'refreshExpiredAt': store.iso_from_epoch(refresh_expires),
            'codeVerifier': normalized['codeVerifier']
            or str(old.get('codeVerifier') or ''),
            'clientId': normalized['clientId'] or C.CLIENT_ID,
            'dpopJwk': dpop_jwk,
            'proxy': normalized['proxy'] or str(old.get('proxy') or ''),
            'source': normalized['source'] or str(old.get('source') or 'manual'),
            'lastRefreshError': '',
            'loginState': '正常',
        }
        self._drop_token(uid)
        self._probes.pop(uid, None)
        self._credits.pop(uid, None)
        return store.public_account(store.save_account(account))

    # ── 从本机客户端导入 ──────────────────────────────────
    def import_from_desktop(self, *, realm: str | None = None) -> dict:
        """一键导入本机 CodeArts Agent 已登录的华为云会话（只读）。

        会话存在 VS Code secret storage（`state.vscdb` 里的 `HuaweiCloudSession`
        信封，Electron safeStorage = DPAPI + AES-256-GCM），master key 在
        `Local State`。这里只读不写，逐会话解密后按普通导入落盘。`realm` 忽略
        （CodeArts 只有 cn-north-4 一个区域）。
        """
        from . import desktop  # noqa: PLC0415 —— desktop 只被这条路径使用

        imported: list[dict] = []
        failed: list[dict] = []
        for entry in desktop.read_accounts():
            try:
                imported.append(self.import_account(entry))
            except PlatformError as exc:
                failed.append({'error': exc.message, 'code': exc.code})
            except ValueError as exc:
                failed.append({'error': str(exc), 'code': 'invalid_account'})
        return {
            'platform': self.name,
            'sources': [str(item['path']) for item in desktop.storage_paths()],
            'imported': imported,
            'failed': failed,
        }

    def import_local_bundle(self, files: object) -> dict:
        """登录器「从本机导入」：解用户电脑上传的 `state.vscdb` + DPAPI 主密钥。

        与 `import_from_desktop` 的区别只在**文件从哪来**：那条路径读的是
        token-farm 所在机器，这里读的是用户电脑（经登录器上传）。登录器只做
        机器绑定的 DPAPI 解包，AES-GCM 与会话字段提取都在 `desktop.read_bundle`。
        """
        from . import desktop  # noqa: PLC0415

        imported: list[dict] = []
        failed: list[dict] = []
        for entry in desktop.read_bundle(files):
            try:
                imported.append(self.import_account(entry))
            except PlatformError as exc:
                failed.append({'error': exc.message, 'code': exc.code})
            except ValueError as exc:
                failed.append({'error': str(exc), 'code': 'invalid_account'})
        return {'platform': self.name, 'imported': imported, 'failed': failed}

    @staticmethod
    def local_import_spec() -> dict:
        """manifest 里「从本机读哪些文件」的清单（客户端读、服务端解）。

        CodeArts Agent 的登录会话在 VS Code secret storage：`state.vscdb` 里
        `HuaweiCloudSession` 信封是 Electron safeStorage（Chromium 同款 DPAPI +
        AES-256-GCM）。DPAPI 只能在用户那台机器上解，所以清单里带上 `Local State`，
        并要求登录器把里面的 `os_crypt.encrypted_key` 用 DPAPI 解开后以
        `master-key` 发上来（`dpapi` 段）。`Local State` 本身不必上传
        （`send: False`），AES-GCM 解密仍在服务端。
        `CODEARTS_USER_DATA_DIR` 可覆盖 `%APPDATA%\\codearts-agent`。
        """
        from . import desktop  # noqa: PLC0415

        base = '%APPDATA%/codearts-agent'
        vscdb_rel = desktop.VSCDB_REL.as_posix()
        return {
            'files': [
                {'name': 'state.vscdb', 'path': f'{base}/{vscdb_rel}',
                 'env': 'CODEARTS_USER_DATA_DIR',
                 'subdir': 'User/globalStorage'},
                # 只用来解 DPAPI 主密钥，不上传。
                {'name': desktop.LOCAL_STATE_NAME,
                 'path': f'{base}/{desktop.LOCAL_STATE_NAME}',
                 'env': 'CODEARTS_USER_DATA_DIR', 'send': False},
            ],
            'dpapi': [
                {'file': desktop.LOCAL_STATE_NAME,
                 'key_path': 'os_crypt.encrypted_key', 'out': 'master-key'},
            ],
        }

    def delete_account(self, account_id: str) -> bool:
        uid = str(account_id or '')
        self._drop_token(uid)
        self._probes.pop(uid, None)
        self._credits.pop(uid, None)
        catalog.cache_drop(uid)
        return store.delete_account(account_id)

    # ── 网页登录 ──────────────────────────────────────────
    def login_start(self, *, realm: str | None = None,
                    skip_existing: bool = False) -> dict:
        """发起一次网页登录：本机回环回调 + ticket 轮询双通道。

        `realm` 只为路由统一签名：CodeArts 只有 `cn-north-4` 一个区域。
        """
        from . import login as loginmod  # noqa: PLC0415 —— 避免循环导入
        return loginmod.start(realm, skip_existing=skip_existing)

    def login_poll(self, login_id: str) -> dict:
        from . import login as loginmod  # noqa: PLC0415
        return loginmod.poll(login_id)

    def login_cancel(self, login_id: str) -> bool:
        from . import login as loginmod  # noqa: PLC0415
        return loginmod.cancel(login_id)

    def login_submit_callback(self, login_id: str, callback: str) -> dict:
        """远程部署兜底：提交浏览器地址栏里的完整回调 URL。"""
        from . import login as loginmod  # noqa: PLC0415
        return loginmod.submit_callback(login_id, callback)

    async def refresh_account(self, account_id: str, *,
                              force: bool = False) -> dict:
        """轮换一次令牌（顺便验证凭证）。"""
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        proxy = self._proxy_for(account)
        if store.is_aksk_account(account):
            ak = str(account.get('ak') or account.get('accessKeyId') or '')
            sk = str(account.get('sk') or account.get('secretAccessKey') or '')
            try:
                await client.verify_ca_aksk(
                    ak, sk, proxy=proxy,
                    timeout=self._timeout('catalog_timeout',
                                          C.CATALOG_TIMEOUT))
            except PlatformError as exc:
                try:
                    store.patch_account(uid, {
                        'lastRefreshError': exc.message[:200]})
                except (FileNotFoundError, ValueError, OSError):
                    pass
                raise
            saved = store.patch_account(uid, {
                'refreshedAt': store.iso_from_epoch(time.time()),
                'lastRefreshError': '',
                'loginState': '正常',
            })
            return store.public_account(saved)
        if self._refresh_of(account):
            await self._token_for(account, proxy=proxy, force=True)
            return store.public_account(store.patch_account(uid, {
                'refreshedAt': store.iso_from_epoch(time.time()),
                'lastRefreshError': '',
                'loginState': '正常',
            }))

        # 只有 STS 临时凭据：用身份接口探活，能读就说明还没过期。
        cred = await self._token_for(account, proxy=proxy)
        out = await client.probe(cred, proxy=proxy,
                                 timeout=self._timeout('catalog_timeout',
                                                       C.CATALOG_TIMEOUT))
        state = str(out.get('state') or 'unknown')
        patch: dict[str, Any] = {
            'refreshedAt': store.iso_from_epoch(time.time())}
        identity = out.get('identity') if isinstance(out.get('identity'),
                                                      dict) else {}
        if identity:
            patch['userId'] = str(identity.get('user_id')
                                  or account.get('userId') or '')
            patch['userName'] = str(identity.get('user_name')
                                    or account.get('userName') or '')
            patch['domainId'] = str(identity.get('domain_id')
                                    or account.get('domainId') or '')
        if state == 'invalid':
            patch['loginState'] = '登录已失效'
            patch['lastRefreshError'] = str(
                out.get('message') or 'token 无效')[:200]
        elif state == 'ok':
            patch['loginState'] = '正常'
            patch['lastRefreshError'] = ''
        else:
            patch['lastRefreshError'] = str(out.get('message') or '')[:200]
        saved = store.patch_account(uid, patch)
        self._probes[uid] = (
            time.time() + runtime_settings.credits_ttl(self.name), out)
        if state == 'invalid':
            raise PlatformError(str(out.get('message') or 'token 无效'),
                                status=401, code='auth_expired')
        return store.public_account(saved)

    # ── 签到 / 积分 ───────────────────────────────────────
    async def checkin(self, account_id: str) -> dict:
        """领取每日签到（`USER_LOGIN`，2026-11 是活动 34，每天 50 积分）。

        新用户注册等活动若是 `AUTO_GRANT`，上游自动入账，不 claim/confirm。
        同一账号的领取必须串行：`/v1/ops/claim` 的幂等键按毫秒生成，两个并发
        请求会各自领一次。活动故障只记签到结果，不计入推理错误、不冷却、不停用。
        """
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        proxy = self._proxy_for(account)
        timeout = self._timeout('credits_timeout', C.CREDITS_TIMEOUT)
        if store.is_aksk_account(account):
            # 参考实现永久 AK/SK 没有 ops 签到活动；不误打未验证的接口。
            return {
                'ok': False,
                'checked_in': False,
                'already': False,
                'credits': _credit_number(account.get('creditsAwarded') or 0),
                'earned_credit': 0,
                'message': '永久 AK/SK 账号不参与签到活动',
                'uid': uid,
                'realm': store.REALM,
                'reward': [],
                'continuous_days': None,
            }
        async with self._checkin_lock(uid):
            cred = await self._token_for(account, proxy=proxy)
            result = await client.checkin(cred, proxy=proxy, timeout=timeout)
            reward = float(result.get('credits') or 0.0)
            ok = bool(result.get('ok'))
            previous = store.read_account(uid) or {}
            previous_total = _num(previous.get('creditsAwarded'))
            # 本地累计 + 本轮领取；再和「活动列表里已到账的合计」取较大值：
            # 导入前就已经在官方 IDE 领过签到的账号，本轮 reward 是 0，只靠
            # 本地累计会永远显示 0。活动列表只保留当前周期，所以只能取较大值，
            # 不能相加（否则每次签到都会把同一个活动重复计入）。
            observed = float(result.get('claimed_total') or 0.0)
            total = max(float(previous_total or 0.0) + reward, observed)
            patch: dict[str, Any] = {
                'checkin': {
                    'last_at': int(time.time()),
                    'last_result': 'ok' if ok else 'error',
                    'reward': reward,
                    'campaigns': result.get('campaigns') or [],
                },
                'loginState': '正常',
            }
            if total > 0 or previous_total is not None:
                patch['creditsAwarded'] = total
                # 账号列表里的 `credits` 字段与快照同口径，避免同一个人在两处
                # 显示不同的数字（public_account 只读这个字段）。
                patch['credits'] = total
                patch['creditsAt'] = int(time.time())
            try:
                store.patch_account(uid, patch)
            except (FileNotFoundError, ValueError, OSError):
                pass
            self._credits.pop(uid, None)

        return {
            'ok': ok,
            'checked_in': ok,
            'already': ok and reward <= 0,
            'credits': total,
            'earned_credit': reward,
            'message': str(result.get('message') or ''),
            'uid': uid,
            'realm': store.REALM,
            'reward': result.get('campaigns') or [],
            'continuous_days': None,
        }

    async def usage(self, account_id: str) -> dict:
        """额度 / 用量快照：套餐余额（剩余 / 总额 / 已用）+ 今日签到与活动列表。

        余额来自桌面端同款 `/snap-manager/v1/statistics/plugin`；签到活动列表
        只读，不在这里领取。余额接口失败时不编数字，`entitlement` 标成未知。
        """
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        proxy = self._proxy_for(account)
        timeout = self._timeout('credits_timeout', C.CREDITS_TIMEOUT)
        checked_in, today_reward = _checkin_today(account)
        out: dict[str, Any] = {
            'uid': uid,
            'realm': store.REALM,
            'session_usage': None,
            'entitlement': None,
            'campaigns': [],
            'checked_in': checked_in,
            'errors': [],
        }
        if store.is_aksk_account(account):
            usage = await client.ca_usage(
                str(account.get('ak') or account.get('accessKeyId') or ''),
                str(account.get('sk') or account.get('secretAccessKey') or ''),
                proxy=proxy, timeout=timeout)
            if usage.get('error'):
                out['errors'].append({
                    'endpoint': 'statistics/plugin',
                    'code': 'aksk_error',
                    'message': str(usage.get('error') or '')})
                out['entitlement'] = {'quota_known': False, 'remaining': None}
                return out
            windows = usage.get('windows') if isinstance(
                usage.get('windows'), list) else []
            if windows:
                main = next((w for w in windows
                             if isinstance(w, dict) and not w.get('aside')),
                            windows[0])
                limit = float(main.get('limit') or 0)
                used = float(main.get('amount') or 0)
                remaining = max(0.0, limit - used)
                out['session_usage'] = {
                    'total': _credit_number(limit),
                    'used': _credit_number(used),
                    'remaining': _credit_number(remaining),
                    'at': int(time.time()),
                }
                reset_value = main.get('resetsAt') or usage.get('until')
                out['entitlement'] = {
                    'quota_known': True,
                    'remaining': _credit_number(remaining),
                    'limit': _credit_number(limit),
                    'used': _credit_number(used),
                    'reset_at': (store.epoch_from_iso(reset_value)
                                 or None) if reset_value else None,
                    'status': '',
                    'package_name': str(usage.get('plan') or ''),
                }
            else:
                out['entitlement'] = {'quota_known': False, 'remaining': None}
            out['checked_in'] = checked_in
            return out
        cred = None
        try:
            cred = await self._token_for(account, proxy=proxy)
        except PlatformError as exc:
            out['errors'].append({'endpoint': 'token', 'code': exc.code,
                                  'message': exc.message})

        if cred is not None:
            balance, campaigns = await asyncio.gather(
                client.fetch_credit_package(cred, proxy=proxy, timeout=timeout),
                client.fetch_campaigns(cred, proxy=proxy, timeout=timeout),
                return_exceptions=True)
            if isinstance(balance, PlatformError):
                out['errors'].append({'endpoint': 'statistics/plugin',
                                      'code': balance.code,
                                      'message': balance.message})
                out['entitlement'] = {'quota_known': False, 'remaining': None}
            elif isinstance(balance, dict):
                remaining = float(balance.get('remaining') or 0)
                total = float(balance.get('total') or 0)
                used = float(balance.get('used') or 0)
                out['session_usage'] = {
                    'total': _credit_number(total),
                    'used': _credit_number(used),
                    'remaining': _credit_number(remaining),
                    'at': int(time.time()),
                }
                out['entitlement'] = {
                    'quota_known': True,
                    'remaining': _credit_number(remaining),
                    'limit': _credit_number(total),
                    'used': _credit_number(used),
                    'reset_at': balance.get('reset_at') or None,
                    'status': balance.get('status') or '',
                    'package_name': balance.get('package_name') or '',
                }
            else:
                # 接口正常但没给套餐指标：退回累计领取量，并明确余额未知。
                observed = (client.claimed_credits(campaigns)
                            if isinstance(campaigns, list) else 0.0)
                awarded = max(
                    float(_num(account.get('creditsAwarded')) or 0.0), observed)
                if awarded > 0:
                    out['session_usage'] = {
                        'total': _credit_number(awarded),
                        'used': None,
                        'remaining': None,
                        'at': int(time.time()),
                    }
                out['entitlement'] = {'quota_known': False, 'remaining': None}
            if isinstance(campaigns, PlatformError):
                out['errors'].append({'endpoint': 'v1/ops/delivery',
                                      'code': campaigns.code,
                                      'message': campaigns.message})
            elif isinstance(campaigns, list):
                out['campaigns'] = campaigns
                # 签到状态以**上游活动列表**为准：今天可能在桌面端领过，
                # 本地没有 `checkin` 记录，只看本地会一直显示「未签到」。
                state = client.checkin_state(campaigns)
                if state['known']:
                    checked_in = bool(state['checked_in'])
                    if state['credits'] is not None:
                        today_reward = float(state['credits'])
        out['checked_in'] = checked_in
        out['checkin_credits'] = (_credit_number(today_reward)
                                  if checked_in and today_reward else None)
        return out

    async def credits(self, account_id: str) -> dict:
        """积分快照（默认 60 秒缓存）：套餐池的剩余 / 总额 / 已用。

        与桌面端同一个接口和口径（`usageTotalPackageCredit`）：`credits` 是
        **剩余**，`limit` 是总额，`used` 是已用；签到所得直接并入主余额，不再
        当成另一个奖池相加。仅当接口正常返回、但响应里没有套餐指标时才退回
        「累计领取量」（`source: checkin` / `campaign`），并明确 `remain` 未知。
        接口本身失败（账号失效 / 网络）时直接抛出，让路由保留上一条真实余额
        快照并标成旧数据，而不是用累计领取量覆盖它。

        「今天是否已签到」优先看本地记录；本地没有时读一次活动列表，这样在
        **桌面端**领过积分也能显示成已签到（活动列表失败不影响余额）。
        """
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        cached = self._credits.get(uid)
        if cached and cached[0] > time.time():
            return cached[1]

        proxy = self._proxy_for(account)
        timeout = self._timeout('credits_timeout', C.CREDITS_TIMEOUT)
        checked_in, today_reward = _checkin_today(account)

        if store.is_aksk_account(account):
            usage = await client.ca_usage(
                str(account.get('ak') or account.get('accessKeyId') or ''),
                str(account.get('sk') or account.get('secretAccessKey') or ''),
                proxy=proxy, timeout=timeout)
            if usage.get('error'):
                message = str(usage.get('error') or '积分查询失败')
                status = 401 if ('拒绝' in message or '失效' in message) else 502
                raise PlatformError(
                    message, status=status,
                    code='login_expired' if status == 401 else 'upstream_error')
            windows = usage.get('windows') if isinstance(
                usage.get('windows'), list) else []
            if windows:
                main = next((w for w in windows
                             if isinstance(w, dict) and not w.get('aside')),
                            windows[0])
                limit = float(main.get('limit') or 0)
                used = float(main.get('amount') or 0)
                remain = max(0.0, limit - used)
                expires: list[dict] = []

                def _add_expire(amount: float, iso: object, label: str) -> None:
                    epoch = store.epoch_from_iso(iso)
                    if amount > 0 and epoch:
                        expires.append({'amount': _credit_number(amount),
                                        'expire_at': int(epoch),
                                        'label': label})

                if main.get('runsOutAt'):
                    _add_expire(float(main.get('runsOut') or 0),
                                main.get('runsOutAt'), '积分')
                for window in windows:
                    if not isinstance(window, dict) or not window.get(
                            'resetsAt'):
                        continue
                    if window is main and not window.get('aside'):
                        continue
                    w_limit = float(window.get('limit') or 0)
                    w_amount = float(window.get('amount') or 0)
                    if w_limit > 0:
                        _add_expire(max(0.0, w_limit - w_amount),
                                    window.get('resetsAt'),
                                    str(window.get('name') or '积分'))
                expires.sort(key=lambda item: item['expire_at'])
                out = {
                    'uid': uid,
                    'realm': store.REALM,
                    'credits': _credit_number(remain),
                    'remain': _credit_number(remain),
                    'limit': _credit_number(limit),
                    'used': _credit_number(used),
                    'unit': 'credits',
                    'checkin_credits': None,
                    'checked_in': checked_in,
                    'checkin_included': True,
                    'expires': expires,
                    'next_expire_at': expires[0]['expire_at'] if expires
                    else None,
                    'source': 'entitlement',
                    'package': str(usage.get('plan') or ''),
                    'package_status': '',
                    'reset_at': (store.epoch_from_iso(main.get('resetsAt'))
                                 or None) if main.get('resetsAt') else None,
                }
                if usage.get('plan'):
                    out['plan_name'] = str(usage['plan'])
                if usage.get('until'):
                    out['until'] = usage['until']
                self._credits[uid] = (
                    time.time() + runtime_settings.credits_ttl(self.name), out)
                return out
            out = {
                'uid': uid,
                'realm': store.REALM,
                'credits': 0,
                'remain': None,
                'limit': None,
                'used': None,
                'unit': 'credits',
                'checkin_credits': None,
                'checked_in': checked_in,
                'checkin_included': True,
                'expires': [],
                'next_expire_at': None,
                'source': 'entitlement',
                'package': str(usage.get('plan') or ''),
                'note': '套餐未返回用量指标（token 制或接口无指标）',
            }
            if usage.get('plan'):
                out['plan_name'] = str(usage['plan'])
            self._credits[uid] = (
                time.time() + runtime_settings.credits_ttl(self.name), out)
            return out

        cred = await self._token_for(account, proxy=proxy)
        if checked_in:
            balance = await client.fetch_credit_package(
                cred, proxy=proxy, timeout=timeout)
        else:
            # 本地没有今天的签到记录时，顺带读一次活动列表：今天可能在**桌面端**
            # 领过，只看本地会一直显示「未签到」。活动列表失败不影响余额。
            balance, campaign_list = await asyncio.gather(
                client.fetch_credit_package(cred, proxy=proxy,
                                            timeout=timeout),
                client.fetch_campaigns(cred, proxy=proxy, timeout=timeout),
                return_exceptions=True)
            if isinstance(balance, BaseException):
                raise balance
            if isinstance(campaign_list, list):
                state = client.checkin_state(campaign_list)
                if state['known']:
                    checked_in = bool(state['checked_in'])
                    if state['credits'] is not None:
                        today_reward = float(state['credits'])

        if balance is not None:
            remain = float(balance.get('remaining') or 0)
            total = float(balance.get('total') or 0)
            used = float(balance.get('used') or 0)
            out = {
                'uid': uid,
                'realm': store.REALM,
                'credits': _credit_number(remain),
                'remain': _credit_number(remain),
                'limit': _credit_number(total),
                'used': _credit_number(used),
                'unit': 'credits',
                'checkin_credits': _credit_number(today_reward)
                if checked_in and today_reward else None,
                'checked_in': checked_in,
                # 签到所得已经算在套餐池里（不是另一个奖池），界面据此换标签。
                'checkin_included': True,
                'expires': [],
                'next_expire_at': None,
                'source': 'entitlement+checkin' if checked_in else 'entitlement',
                'package': str(balance.get('package_name') or ''),
                'package_status': str(balance.get('status') or ''),
                'reset_at': balance.get('reset_at') or None,
            }
            self._credits[uid] = (
                time.time() + runtime_settings.credits_ttl(self.name), out)
            return out

        awarded = _num(account.get('creditsAwarded'))
        if awarded is None:
            checkin = account.get('checkin')
            if isinstance(checkin, dict):
                awarded = _num(checkin.get('reward'))
        source = 'checkin'
        if awarded is None or awarded <= 0:
            # 停用 / 凭据不全的账号不在这里触发上游查询：积分列表是全量遍历的，
            # 每张卡片都去换一次一次性 refresh token 只会放大掉线窗口。
            if store.is_disabled(account) \
                    or not store.has_credentials(account):
                raise PlatformError(
                    'CodeArts 积分余额接口未返回套餐数据；账号当前不可用，'
                    '暂时无法给出累计领取量', status=400,
                    code='credits_unsupported')
            try:
                cred = await self._token_for(account, proxy=proxy)
                campaigns = await client.fetch_campaigns(
                    cred, proxy=proxy, timeout=timeout)
            except PlatformError as exc:
                raise PlatformError(
                    'CodeArts 积分余额接口未返回套餐数据；签到还没成功过，'
                    '暂时无法给出累计领取量', status=400,
                    code='credits_unsupported') from exc
            derived = client.claimed_credits(campaigns)
            if derived <= 0:
                raise PlatformError(
                    'CodeArts 积分余额接口未返回套餐数据；当前活动里还没有'
                    '已到账的积分', status=400, code='credits_unsupported')
            awarded = derived
            source = 'campaign'
            # 落盘后下一次（包括仪表盘快照）就不用再打一次活动列表。
            try:
                store.patch_account(uid, {
                    'creditsAwarded': awarded,
                    'credits': awarded,
                    'creditsAt': int(time.time()),
                })
            except (FileNotFoundError, ValueError, OSError):
                pass

        out = {
            'uid': uid,
            'realm': store.REALM,
            'credits': _credit_number(awarded),
            'remain': None,
            'limit': None,
            'used': None,
            'unit': 'credits',
            'checkin_credits': _credit_number(today_reward)
            if checked_in and today_reward else None,
            'checked_in': checked_in,
            'checkin_included': True,
            'expires': [],
            'next_expire_at': None,
            'source': source,
            'note': '累计签到领取量（含已到账活动），不是账户余额'
                    '（积分余额接口未返回套餐数据）',
        }
        self._credits[uid] = (
            time.time() + runtime_settings.credits_ttl(self.name), out)
        return out

    # ── 模型目录 ──────────────────────────────────────────
    def _cached_models(self) -> list[dict] | None:
        models = catalog.all_models()
        return models or None

    def _implicit_live_allowed(self) -> bool:
        try:
            last = float(db.get_setting(SETTING_MODELS_ATTEMPT, 0) or 0)
        except Exception:  # noqa: BLE001
            return False
        return time.time() - last > runtime_settings.catalog_retry_ttl(
            self.name)

    @staticmethod
    def _note_implicit_attempt() -> None:
        try:
            db.set_setting(SETTING_MODELS_ATTEMPT, int(time.time()))
        except Exception:  # noqa: BLE001
            pass

    async def _refresh_catalog(self, account: dict, *, proxy: str | None,
                               timeout: float) -> bool:
        """刷新单个账号的目录；失败保留旧缓存，返回是否写入。"""
        uid = str(account.get('uid') or '')
        if not uid:
            return False
        try:
            cred = await self._token_for(account, proxy=proxy)
        except PlatformError:
            return False
        try:
            models = await catalog.discover(cred, uid, proxy=proxy,
                                            timeout=timeout)
        except PlatformError as exc:
            logger.info('codearts 目录刷新失败 uid=%s: %s', uid, exc.message)
            return False
        catalog.cache_put(uid, models)
        return True

    async def list_models(self, *, refresh: bool = False) -> list[dict]:
        ttl = runtime_settings.catalog_ttl(self.name)
        accounts = [a for a in store.list_accounts()
                    if store.has_credentials(a) and not store.is_disabled(a)]
        due = [a for a in accounts
               if refresh or catalog.cache_get(str(a.get('uid') or ''),
                                               ttl=ttl) is None]
        if due and (refresh or self._implicit_live_allowed()):
            timeout = (45.0 if refresh
                       else runtime_settings.catalog_timeout(self.name))
            for account in due:
                await self._refresh_catalog(
                    account, proxy=self._proxy_for(account), timeout=timeout)
            self._note_implicit_attempt()

        models = self._cached_models() or catalog.seed_models()
        self._model_meta = {str(m.get('id') or '').strip().lower(): m
                            for m in models if m.get('id')}
        return [self._public_model(m) for m in models if m.get('id')]

    def _public_model(self, raw: dict) -> dict:
        model_id = str(raw.get('id') or '')
        benefit = bool(raw.get('benefit'))
        return {
            'id': self.public_model_id(model_id, store.REALM),
            'object': 'model',
            'created': 0,
            'owned_by': self.name,
            'name': str(raw.get('name') or model_id),
            'platform': self.name,
            'realm': store.REALM,
            'context_window': int(_num(raw.get('context_length')) or 0),
            'max_tokens': int(_num(raw.get('max_tokens')) or 0),
            'model_name': model_id,
            'supports_reasoning': True,
            'reasoning_efforts': [],
            'modalities': {'input': ['text']},
            'tool_call': True,
            'attachment': False,
            'free': benefit,
            'badge': '限免' if benefit else '',
            'description': str(raw.get('description') or ''),
        }

    def cached_model_ids(self) -> set[str] | None:
        """已缓存的对外模型 id（`codearts/...`），只读不联网。"""
        models = self._cached_models()
        if not models:
            return None
        return {self.public_model_id(str(m.get('id') or ''), store.REALM)
                for m in models if m.get('id')}

    def upstream_model(self, model: str) -> str:
        """成员名 → 上游注册名（大小写归一 + 静态别名）。

        上游按注册名**精确匹配（区分大小写）**，而客户端习惯写小写；这里先用
        目录 + 种子 + 静态别名归一，真的拼错了还有 `_chat_once` 的一次重试。
        """
        text = str(model or '').strip()
        if not text or text.lower() == 'default':
            return C.DEFAULT_MODEL
        return client.canonical_model(text, catalog.known_spellings())

    # ── 账号调度参数 ──────────────────────────────────────
    def set_account_options(self, account_id: str, *, weight=None) -> dict:
        if weight is None:
            raise PlatformError('没有要修改的项', status=400,
                                code='nothing_to_update')
        try:
            return store.set_weight(account_id, weight)
        except FileNotFoundError as exc:
            raise PlatformError('账号不存在', status=404,
                                code='account_not_found') from exc
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_weight') from exc

    def set_account_disabled(self, account_id: str, disabled: bool,
                             reason: str = '') -> dict:
        try:
            return store.set_disabled(account_id, bool(disabled), reason)
        except FileNotFoundError as exc:
            raise PlatformError('账号不存在', status=404,
                                code='account_not_found') from exc
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account_state') from exc

    def set_account_checkin_only(self, account_id: str, enabled: bool) -> dict:
        try:
            return store.set_checkin_only(account_id, bool(enabled))
        except FileNotFoundError as exc:
            raise PlatformError('账号不存在', status=404,
                                code='account_not_found') from exc
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account_state') from exc

    def set_account_cooling(self, account_id: str, until: float,
                            reason: str = '') -> dict:
        try:
            return store.set_cooling(account_id, until, reason)
        except FileNotFoundError as exc:
            raise PlatformError('账号不存在', status=404,
                                code='account_not_found') from exc
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_cooling') from exc

    def clear_account_cooling(self, account_id: str) -> dict:
        try:
            return store.clear_cooling(account_id)
        except FileNotFoundError as exc:
            raise PlatformError('账号不存在', status=404,
                                code='account_not_found') from exc
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_cooling') from exc

    def set_account_proxy(self, account_id: str, proxy: str) -> dict:
        """给账号绑定出口线路（空串 = 跟随号池，`__direct__` = 强制直连）。"""
        try:
            return store.set_proxy(account_id, proxy)
        except FileNotFoundError as exc:
            raise PlatformError('账号不存在', status=404,
                                code='account_not_found') from exc
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account_state') from exc

    def invalidate_limit(self) -> None:
        self._limiter.invalidate()

    # ── 选号 ──────────────────────────────────────────────
    def _candidates(self, affinity: str | None = None) -> list[dict]:
        accounts = [a for a in store.list_accounts()
                    if str(a.get('uid') or '').strip()
                    and store.has_credentials(a)
                    and not store.is_disabled(a)
                    and not store.is_checkin_only(a)
                    and not store.is_cooling(a)]
        if not accounts:
            return []

        def uid_of(account: dict) -> str:
            return str(account.get('uid') or '')

        accounts.sort(key=lambda a: self._last_used.get(uid_of(a), 0.0))

        if affinity:
            bound_uid = self._affinity.get(affinity)
            if bound_uid:
                bound = next((a for a in accounts if uid_of(a) == bound_uid), None)
                if bound is not None:
                    rest = [a for a in accounts if a is not bound]
                    rest.sort(key=lambda a: (-_account_weight(a),
                                             self._last_used.get(uid_of(a), 0.0)))
                    return [bound, *rest]
                self._affinity.unbind(affinity)

        total = sum(_account_weight(a) for a in accounts)
        first = max(accounts, key=lambda a: (
            self._swrr.get(uid_of(a), 0.0) + _account_weight(a)))
        first_uid = uid_of(first)
        self._swrr[first_uid] = (self._swrr.get(first_uid, 0.0)
                                 + _account_weight(first) - total)
        rest = [a for a in accounts if a is not first]
        rest.sort(key=lambda a: (-_account_weight(a),
                                 self._last_used.get(uid_of(a), 0.0)))
        if affinity:
            self._affinity.bind(affinity, first_uid)
        return [first, *rest]

    def _cool_down(self, uid: str, exc: PlatformError) -> bool:
        """按设置把出错的账号冻结一段时间；返回 True = 应换下一个账号。"""
        if C.is_gateway_transient(exc.message):
            # 平台级抖动不是账号故障，冷却会把整池账号依次判死。
            return False
        if C.is_queue_limit(exc.message):
            # 上游该账号排队已满：换号即可，不冷却账号。
            return False
        quota = is_quota_failure(exc)
        if quota:
            seconds = CREDITS_COOLDOWN_SECONDS
        elif exc.status == 429:
            seconds = exc.retry_after or runtime_settings.cooldown_429(self.name) \
                or 60
        elif exc.status >= 500:
            seconds = runtime_settings.cooldown_5xx(self.name)
        else:
            return False
        if seconds <= 0 or not uid:
            return False
        reason = quota_cooling_reason(f'chat {exc.status}') if quota \
            else f'chat {exc.status}'
        try:
            store.set_cooling(uid, time.time() + seconds, reason)
        except (FileNotFoundError, ValueError, OSError):
            return False
        return True

    # ── 对话 ──────────────────────────────────────────────
    async def chat(self, model: str, body: dict,
                   ctx: ChatContext | None = None) -> PlatformChat:
        return await self._chat_accounts(model, body)

    def _assert_known_model(self, model: str) -> None:
        """本地按目录校验模型名。

        上游对未注册模型回 `InferHub.002002009.404 model is not registered`，
        但那要等一次完整往返；这里先按目录（大小写不敏感）拒绝，错误信息也
        指得到正确的模型名。

        只在**真的发现过目录**时启用：冷启动只有种子，拿种子去判「未知模型」
        会把账号其实有的模型误拒成 400。
        """
        text = str(model or '').strip()
        if not text or text.lower() == 'default':
            return
        if not catalog.has_live_catalog():
            return
        known = {str(item.get('id') or '').strip().lower()
                 for item in (self._cached_models() or [])
                 if item.get('id')}
        if known and text.lower() not in known:
            raise PlatformError(f'CodeArts 没有模型 {text}', status=400,
                                code='model_not_found')

    def _assert_request_params(self, model: str, body: dict) -> None:
        """选号前校验请求参数，避免把客户端错误打给上游再连累账号健康。

        参考仓 bc261fc330：`max_tokens` 超过模型目录声明的输出上限时，上游以
        `InferHub.001001005 request param is invalid` 拒绝（issue #9 实测
        DeepSeek-V4.1-Flash >64K 必现）；`top_p` 为 0 会触发
        `InferHub.001001028`。这两类都是请求形状问题，换号结果相同，应在本地
        快速失败并给可读 400。
        """
        limit = catalog.max_output_tokens(model)
        if limit > 0:
            for key in ('max_tokens', 'max_completion_tokens'):
                value = _num(body.get(key))
                if value is not None and int(value) > limit:
                    raise PlatformError(
                        f'max_tokens {int(value)} 超过模型 {model} 的输出上限 '
                        f'{limit}', status=400, code='invalid_request')
        top_p = body.get('top_p')
        if top_p is not None:
            # bool 是 int 子类，必须显式排除；字符串等非数值也不透传给上游
            # （上游对 top_p=0 / 非法类型回 001001028 / 001001005）。
            if (isinstance(top_p, bool)
                    or not isinstance(top_p, (int, float))
                    or not (0 < top_p <= 1)):
                if isinstance(top_p, bool) or not isinstance(
                        top_p, (int, float)):
                    raise PlatformError(
                        'top_p 必须是 0 到 1 之间的数值', status=400,
                        code='invalid_request')
                raise PlatformError(
                    f'top_p 必须大于 0 且不超过 1（当前 {top_p}）', status=400,
                    code='invalid_request')

    async def _chat_accounts(self, model: str, body: dict) -> PlatformChat:
        wrapper_model = f'{self.model_prefix}{model}'
        runtime = runtime_settings.load(self.name)
        # 会话键同时用于两件事：选号亲和，以及派生稳定的上游 chat_id。即使
        # 面板关掉了「会话亲和」，chat_id 也必须按会话稳定复用——否则同一段
        # 对话每一轮都会新开一个上游会话，几轮就占满 3 个并发会话槽。
        chat_key = affinity_key(body)
        affinity = chat_key if runtime['session_affinity'] else ''
        if affinity:
            self._affinity.set_ttl(runtime['session_affinity_ttl'])

        self._assert_known_model(model)
        self._assert_request_params(model, body)
        candidates = self._candidates(affinity)
        if not candidates:
            raise PlatformError(
                '没有可用的 CodeArts 账号（请在面板里登录或粘贴凭据）',
                status=503, code='no_account')

        last_error: PlatformError | None = None
        # 先按候选账号轮换；所有候选都回排队已满时，等一轮再重扫（有界）。
        for round_index in range(QUEUE_WAIT_ROUNDS + 1):
            for account in candidates[:runtime['max_accounts_try']]:
                uid = str(account.get('uid') or '')
                lease = None
                release: Callable[[], None] = _noop
                try:
                    proxy = self._proxy_for(account)
                    lease = await self._limiter.acquire(uid)
                    if lease is False:
                        lease = None
                        last_error = PlatformError(
                            f'CodeArts 账号并发已满（单账号上限 '
                            f'{self._limiter.limit()}）', status=429,
                            code='account_busy')
                        continue
                    release = _lease_releaser(self._limiter, lease)
                    try:
                        result = await self._chat_once(
                            account, model, body, wrapper_model,
                            proxy=proxy, runtime=runtime, chat_key=chat_key)
                    except PlatformError as exc:
                        if exc.status != 401:
                            raise
                        if store.is_aksk_account(account):
                            raise
                        # STS 凭据失效：换一份再试一次（同一账号，不消耗选号次数）。
                        self._drop_token(uid)
                        result = await self._chat_once(
                            account, model, body, wrapper_model,
                            proxy=proxy, runtime=runtime, chat_key=chat_key,
                            force_token=True)
                except PlatformError as exc:
                    release()
                    last_error = exc
                    if affinity and (exc.status in (401, 403, 429)
                                     or exc.status >= 500):
                        self._affinity.unbind(affinity)
                    if C.is_waf_block(exc.message):
                        # 显式 WAF 拦截是本次请求的终点：上游已明确拒绝，换号只会
                        # 再被拦一次。直接返回上游失败，不轮转、不处罚账号。
                        raise
                    if exc.status == 401:
                        if not store.is_aksk_account(account):
                            self._mark_expired(uid, exc.message)
                        continue
                    if C.is_gateway_transient(exc.message):
                        # APIG / WAF 平台抖动与账号无关；换号重试，但不冷却账号。
                        continue
                    if self._cool_down(uid, exc):
                        continue
                    if (exc.status in (403, 429)
                            or C.is_queue_limit(exc.message)):
                        # 403 = 该账号不能做这件事；429 / 队列已满 = 换个号即可。
                        continue
                    raise
                except BaseException:
                    release()
                    raise

                self._last_used[uid] = time.time()
                if affinity:
                    self._affinity.bind(affinity, uid)
                if result.stream is None and result.raw_stream is None:
                    release()
                    return result
                inner = result.closer

                async def closer(inner=inner, release=release) -> None:
                    try:
                        if inner is not None:
                            await inner()
                    finally:
                        release()

                result.closer = closer
                return result

            if (round_index >= QUEUE_WAIT_ROUNDS
                    or last_error is None
                    or not C.is_queue_limit(last_error.message)):
                break
            # 会话槽释放有延迟：同一批账号立刻重扫只会再撞一次，先等一轮。
            await asyncio.sleep(QUEUE_RETRY_DELAY)

        if affinity:
            self._affinity.unbind(affinity)
        raise last_error or PlatformError('CodeArts 账号均不可用', status=503,
                                          code='no_account')

    async def _open(self, cred: client.Credential, payload: dict, *,
                    chat_id: str, benefit: bool, proxy: str | None,
                    idle_timeout: float) -> client.ChatStream:
        return await client.open_chat(
            cred, payload, chat_id=chat_id,
            session_id=client.session_id_for(chat_id), benefit=benefit,
            proxy=proxy, idle_timeout=idle_timeout,
            inject_thinking=('thinking' in payload))

    async def _chat_once(self, account: dict, model: str, body: dict,
                         wrapper_model: str, *, proxy: str | None,
                         runtime: dict, chat_key: str = '',
                         force_token: bool = False) -> PlatformChat:
        uid = str(account.get('uid') or '')
        cred = await self._token_for(account, proxy=proxy, force=force_token)
        upstream = self.upstream_model(model)
        benefit = catalog.is_benefit(uid, upstream)
        # 同一会话复用同一个上游 chat_id（= 会话槽），见 client.chat_id_for。
        chat_id = client.chat_id_for(chat_key)
        # 上游**永远**走流式（`/api/v2/chat/completions` 的 SSE 是唯一稳定
        # 出口）；客户端要非流式时在本地聚合，不要向上去要一份 JSON。
        want_stream = bool(body.get('stream'))
        payload = client.build_chat_body(
            list(body.get('messages') or []), upstream, chat_id,
            options=body)
        if store.is_aksk_account(account):
            # 永久 AK/SK 走参考实现的直连协议：不向 /api/v2 发 CodeArts
            # 会话体字段（会话由头 x-ot-session-id 表达）。
            for extra_key in ('prompt_cache_key', 'tool_stream', 'chat_id'):
                payload.pop(extra_key, None)

        # 上游会把「拼写不匹配」报成权限错误（`tm.000010051`）。换一种拼写
        # 重试一次，成功就记住——同一账号后续请求直接命中。
        # `thinking` 是本端形状修补加的：个别模型不认它时，去掉再发一次
        # （与 magpie 的 injected 回退同口径），不把请求失败甩给客户端。
        key = (upstream.lower(), benefit)
        first = self._model_ids.get(key) or upstream
        alternate = upstream if first != upstream else _other_spelling(upstream)

        async def send(send_model: str,
                       send_body: dict) -> client.ChatStream:
            return await self._open(
                cred, {**send_body, 'model': send_model}, chat_id=chat_id,
                benefit=benefit, proxy=proxy,
                idle_timeout=float(runtime['idle_timeout']))

        try:
            try:
                stream = await send(first, payload)
                self._model_ids[key] = first
            except PlatformError as exc:
                if (exc.status != 400
                        or 'thinking' not in str(exc.message).lower()
                        or 'thinking' not in payload):
                    raise
                payload = {k: v for k, v in payload.items() if k != 'thinking'}
                stream = await send(first, payload)
                self._model_ids[key] = first
        except PlatformError as exc:
            if alternate == first or not C.is_model_error(exc.message):
                raise
            stream = await send(alternate, payload)
            self._model_ids[key] = alternate

        if not want_stream:
            events: list[tuple[str, object]] = []
            try:
                async for event in client.iter_events(stream):
                    events.append(event)
            finally:
                await stream.aclose()
            data = client.aggregate(events, wrapper_model)
            usage = data.get('usage') if isinstance(data.get('usage'),
                                                    dict) else {}
            return PlatformChat(payload=data, usage=usage,
                                model=wrapper_model, account_hint=uid,
                                realm=store.REALM)

        translator = client.StreamTranslator(wrapper_model)
        usage: dict = translator.usage
        chat = PlatformChat(usage=usage, model=wrapper_model,
                            account_hint=uid, realm=store.REALM)

        async def relay() -> AsyncIterator[dict]:
            finished = False
            try:
                async for event, payload_obj in client.iter_events(stream):
                    for chunk in translator.feed(event, payload_obj):
                        yield chunk
                finished = True
            finally:
                if finished:
                    for chunk in translator.finish_chunks():
                        yield chunk
                await stream.aclose()

        chat.stream = relay()
        # 即使网关还没开始迭代就收尾（客户端提前断开 / 上层报错），也要保证
        # 上游连接被关闭：`relay` 的 finally 与这里都调 `aclose`，httpx 幂等。
        async def _close() -> None:
            await stream.aclose()

        chat.closer = _close
        return chat


def _other_spelling(model: str) -> str:
    """给「拼写不匹配」重试用：全大写 / 全小写里挑一个不同的。"""
    text = str(model or '').strip()
    if not text:
        return ''
    swapped = text.lower() if text != text.lower() else text.upper()
    return swapped if swapped != text else ''


adapter = CodeArtsAdapter()
