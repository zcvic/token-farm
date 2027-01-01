"""商汤小浣熊（Raccoon / xiaohuanxiong.com）平台适配器。

与其它原生平台同构：本文件只负责**策略**，协议在 `client.py`。

  · 选号（权重 SWRR + LRU + 会话粘性）与单账号并发闸门；
  · JWT 刷新（refresh token **一次性轮换**，先落盘再使用，账号级锁串行）；
  · 模型目录缓存（在线拉取，失败时退回内置快照）；
  · 每日积分（1.2.x 登录发放 / 懒发放 + 1.3.0 显式领取，再按账单核对到账）；
  · 流式（OpenAI chunk）/ 非流式两条出口的最后一步。

小浣熊是**单区域**平台（`realm_aware=False`），账号与模型统一 `realm='cn'`。

## 端点降级

参考实现与真机抓包给出的事实是：

  · v2 流式是官方客户端的路径，最完整；
  · v1 **流式**会报 `invalid upstream stream response`，但 v1 **非流式**可用；
  · v2 非官网客户端偶尔会被风控 `429 code 200108`。

因此：客户端要流式时先走 v2 流式；失败（非鉴权类）就退回 v1 非流式，再由
`synthesize_stream` 合成 OpenAI chunk——客户端仍然拿到 SSE，只是正文一次性
到达。非流式请求同样先 v2、失败再 v1，不额外合成。

## 未知模型

上游对未知模型**静默回落默认模型并返回 200**。所以本地必须先按目录校验，
并在首帧比对上游回显的 `model`：两者不一致时判错，不能把「默认模型的回答」
当成用户请求的模型。
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, AsyncIterator, Callable

from ... import db
from ...services.session_affinity import SessionAffinity, affinity_key
from .. import settings as runtime_settings
from ..base import ChatContext, PlatformAdapter, PlatformChat, PlatformError
from ..creditcooling import is_quota_failure, quota_cooling_reason
from ..limiter import AccountLimiter
from ..pacing import RequestPacer
from . import catalog, client, constants as C, store

logger = logging.getLogger('workbuddy.platforms.raccoon')

SETTING_MODELS = 'platforms.raccoon.models'
SETTING_MODELS_ATTEMPT = 'platforms.raccoon.models_attempt'

# 余额不足 / 积分耗尽的冷却：小浣熊每请求扣 1 分，积分见底后要等人充值或
# 次日发放，冻 10 分钟足够让批量任务改投别的号。
CREDITS_COOLDOWN_SECONDS = 600


# 对话请求节流器与小浣熊、DuMate 共用（见 `platforms/pacing.py`）：官方桌面
# 客户端一次只发一个请求，本仓放宽并发后靠最小间隔压住突发。
_RequestPacer = RequestPacer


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


class RaccoonAdapter(PlatformAdapter):
    name = 'raccoon'
    label = '商汤小浣熊（Raccoon）'
    # 每日积分：登录发放 / setting_info 懒发放，1.3.0 另需客户端过验证码领取；
    # 拿到状态后统一按账单核对。
    supports_checkin = True
    # 登录是网页 OAuth / 桌面客户端授权码，适配层不内置回环回调；面板支持
    # 手工粘贴与「导入本机客户端」。
    supports_web_login = False
    # 凭证不是整段网页 Cookie，而是 access/refresh 两个 JWT；前端要求用户
    # 贴 JSON（或本机客户端一键导入）。
    supports_cookie_import = False
    # 单区域平台。
    realm_aware = False
    homepage = 'https://xiaohuanxiong.com'

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}
        # 签到串行锁：与 token 刷新锁分开，否则 checkin 里再取 token 会自锁。
        self._checkin_locks: dict[str, asyncio.Lock] = {}
        self._last_used: dict[str, float] = {}
        # uid -> (access token 到期时刻, access token)。refresh token 永远以
        # 磁盘为准：它是一次性的，内存副本轮换后立刻过期。
        self._tokens: dict[str, tuple[float, str]] = {}
        # uid -> (过期时刻, 探活结果)
        self._probes: dict[str, tuple[float, dict]] = {}
        # uid -> (过期时刻, credits 结果)
        self._credits: dict[str, tuple[float, dict]] = {}
        self._limiter = AccountLimiter(self.name)
        self._pacer = _RequestPacer()
        self._swrr: dict[str, float] = {}
        self._affinity = SessionAffinity()
        self._model_meta: dict[str, dict] = {}
        # 最近一次拉在线目录的失败（`None` = 最近一次成功 / 没拉过）。目录拉不
        # 下来时，未知模型的判定要按「上游到底怎么了」给消息，而不是笼统说
        # 「小浣熊没有这个模型」。
        self._catalog_error: PlatformError | None = None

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
        from ... import config  # noqa: PLC0415 —— 与其它平台同一取法
        try:
            return config.resolve_account_proxy(account)
        except ValueError as exc:
            raise PlatformError(str(exc), status=503,
                                code='proxy_invalid') from exc

    @staticmethod
    def _refresh_of(account: dict) -> str:
        return str(account.get('refreshToken') or '').strip()

    @staticmethod
    def _access_of(account: dict) -> str:
        return str(account.get('token') or account.get('accessToken')
                   or '').strip()

    @staticmethod
    def _mark_expired(uid: str, message: str = '') -> None:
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

    # ── token ─────────────────────────────────────────────
    @staticmethod
    def _is_iam_account(account: dict) -> bool:
        return store.is_iam_token(RaccoonAdapter._access_of(account))

    async def _token_for(self, account: dict, *, proxy: str | None,
                         force: bool = False) -> str:
        """取（或轮换）access token。

        refresh token 是**一次性**的：上游换发后旧的立即作废。因此刷新成功
        必须先把新 token 落盘，再返回给调用方；并发刷新由账号级锁串行。

        1.3.6：IAM access（`iss` 以 `/iam` 结尾）不可 refresh。普通账号沿用
        提前 300s 换新的窗口；IAM 与 box-agent
        `refresh_hosted_auth_token_if_needed` 同口径，只在 `exp <= now`
        时判失效（过期后只能重新登录 / 重新导入）。
        """
        uid = str(account.get('uid') or '')
        now = time.time()
        cached = self._tokens.get(uid)
        if cached and not force:
            if store.is_iam_token(cached[1]):
                if cached[0] > now:
                    return cached[1]
            elif cached[0] - C.TOKEN_SKEW_SECONDS > now:
                return cached[1]

        async with self._lock(uid):
            cached = self._tokens.get(uid)
            if cached and not force:
                if store.is_iam_token(cached[1]):
                    if cached[0] > time.time():
                        return cached[1]
                elif cached[0] - C.TOKEN_SKEW_SECONDS > time.time():
                    return cached[1]

            fresh = store.read_account(uid) or account
            access = self._access_of(fresh)
            access_exp = store.epoch_from_iso(fresh.get('expiredAt'))
            if not access_exp:
                access_exp = store.jwt_exp(access)
            refresh = self._refresh_of(fresh)

            if store.is_iam_token(access):
                # IAM token 不能 refresh；有效性的权威口径是
                # `iamTokenIsValid`（issuer / 非空 sub / exp > now）。
                if not force and store.iam_token_is_valid(access):
                    token_exp = store.jwt_exp(access) or access_exp
                    self._tokens[uid] = (token_exp, access)
                    return access
                self._mark_expired(uid, 'IAM access token 已过期或无效，无法刷新')
                raise PlatformError(
                    '小浣熊 IAM 登录态已失效，请重新登录或重新导入客户端登录态',
                    status=401, code='login_expired')

            if access and not force and access_exp \
                    and access_exp - C.TOKEN_SKEW_SECONDS > time.time():
                self._tokens[uid] = (access_exp, access)
                return access

            if not refresh:
                if access and not force:
                    # 手工粘贴的 access token 没有 refresh：先用一次，401 再换号。
                    self._tokens[uid] = (time.time() + 60, access)
                    return access
                self._mark_expired(uid, 'refresh token 缺失')
                raise PlatformError(
                    '小浣熊账号缺少 refresh token，请重新登录或导入客户端登录态',
                    status=401, code='login_expired')

            try:
                data = await client.refresh(
                    refresh, access_token=access, proxy=proxy,
                    timeout=self._timeout('request_timeout',
                                          C.REFRESH_TIMEOUT))
            except PlatformError as exc:
                if exc.status == 401:
                    self._mark_expired(uid, exc.message)
                else:
                    try:
                        store.patch_account(uid, {
                            'lastRefreshError': exc.message[:200]})
                    except (FileNotFoundError, ValueError, OSError):
                        pass
                    # 刷新失败先冷一会儿：上游抖动时不该每个请求都去轮换一次
                    # 一次性 token（那会把「没落盘」的丢链窗口放大）。
                    try:
                        store.set_cooling(
                            uid, time.time() + C.REFRESH_FAIL_COOLDOWN,
                            'refresh failed')
                    except (FileNotFoundError, ValueError, OSError):
                        pass
                raise

            new_access = str(data.get('access_token') or '')
            new_refresh = str(data.get('refresh_token') or '') or refresh
            new_expires = float(data.get('expires_at') or 0) \
                or time.time() + C.ACCESS_TTL_SECONDS
            refresh_expires = float(data.get('refresh_expires_at') or 0) \
                or time.time() + C.REFRESH_TTL_SECONDS
            # **先落盘再使用**：进程崩在中间时，至少新的 refresh 已经在文件
            # 里，不会把账号永久踢下线。
            try:
                store.patch_account(uid, {
                    'token': new_access,
                    'refreshToken': new_refresh,
                    'expiredAt': store.iso_from_epoch(new_expires),
                    'refreshExpiredAt': store.iso_from_epoch(refresh_expires),
                    'refreshedAt': store.iso_from_epoch(time.time()),
                    'lastRefreshError': '',
                    'loginState': '正常',
                })
            except (FileNotFoundError, ValueError, OSError) as exc:
                raise PlatformError(f'保存小浣熊新 token 失败：{exc}',
                                    status=500, code='store_error') from exc
            self._tokens[uid] = (new_expires, new_access)
            return new_access

    def _drop_token(self, uid: str) -> None:
        self._tokens.pop(str(uid or ''), None)

    # ── 账号 ──────────────────────────────────────────────
    def list_accounts(self) -> list[dict]:
        return [store.public_account(a) for a in store.list_accounts()]

    def export_accounts(self) -> list[dict]:
        """导出含明文凭据的账号，仅供管理员导出接口调用。"""
        return store.list_accounts()

    def import_account(self, payload: dict) -> dict:
        """导入账号：access token +（推荐）refresh token。

        接受 `{account: {...}}` 与扁平对象两种形状。凭据字段兼容
        `access_token` / `accessToken` / `token` / `auth_token` 与
        `refresh_token` / `refreshToken` / `refresh`；也接受整段 Cookie（里面
        的 `xhx_token` / `access_token` 会被抽出来）。导入阶段**不联网**，
        第一次刷新 / 探活在 `refresh_account` 或第一次对话时发生。
        """
        if not isinstance(payload, dict):
            raise PlatformError('账号必须是 JSON 对象', status=400,
                                code='invalid_account')
        raw = payload.get('account') if isinstance(payload.get('account'), dict) \
            else payload

        access = store.normalize_token(
            _pick(raw, 'access_token', 'accessToken', 'token', 'auth_token',
                  'authToken', 'cookie', 'cookies', 'key'))
        refresh = store.normalize_refresh(
            _pick(raw, 'refresh_token', 'refreshToken', 'refresh'))
        if store.is_iam_token(access):
            # 1.3.6：IAM access 不可刷新，boxAgentAuthFile 也不落 refresh；导入时丢弃。
            refresh = ''
        if not access and not refresh:
            raise PlatformError(
                '需要提供小浣熊的 access token 或 refresh token',
                status=400, code='invalid_account')

        try:
            uid = _pick(raw, 'uid')
            if uid:
                uid = store.safe_id(uid)
            else:
                uid = store.derive_uid(access, refresh)
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account') from exc

        old = store.read_account(uid) or {}
        if not access and str(old.get('refreshToken') or '') == refresh:
            access = str(old.get('token') or '')
        access_exp = store.jwt_exp(access) \
            or store.epoch_from_iso(_pick(raw, 'expiresAt', 'expiredAt',
                                          'expires_at'))
        if not access_exp and access:
            access_exp = time.time() + C.ACCESS_TTL_SECONDS
        refresh_exp = store.jwt_exp(refresh) \
            or store.epoch_from_iso(_pick(raw, 'refreshExpiresAt',
                                          'refresh_expires_at'))
        if not refresh_exp and refresh:
            refresh_exp = time.time() + C.REFRESH_TTL_SECONDS

        account = {
            **old,
            'uid': uid,
            'deviceId': _pick(raw, 'deviceId', 'device_id', 'clientDeviceId')
            or str(old.get('deviceId') or ''),
            'token': access,
            'refreshToken': refresh,
            'expiredAt': store.iso_from_epoch(access_exp),
            'refreshExpiredAt': store.iso_from_epoch(refresh_exp),
            'name': _pick(raw, 'name') or str(old.get('name') or ''),
            'nickname': _pick(raw, 'nickname', 'displayName')
            or str(old.get('nickname') or ''),
            'email': _pick(raw, 'email') or str(old.get('email') or ''),
            'orgCode': _pick(raw, 'orgCode', 'org_code')
            or str(old.get('orgCode') or ''),
            'office_identity': _pick(raw, 'office_identity', 'officeIdentity')
            or str(old.get('office_identity') or ''),
            'office_org_name': _pick(raw, 'office_org_name', 'officeOrgName')
            or str(old.get('office_org_name') or ''),
            'office_org_role': _pick(raw, 'office_org_role', 'officeOrgRole')
            or str(old.get('office_org_role') or ''),
            'proxy': _pick(raw, 'proxy', 'egress') or str(old.get('proxy') or ''),
            'source': _pick(raw, 'source') or str(old.get('source') or 'manual'),
            'lastRefreshError': '',
            'loginState': '正常',
        }
        self._drop_token(uid)
        self._probes.pop(uid, None)
        self._credits.pop(uid, None)
        return store.public_account(store.save_account(account))

    def import_from_desktop(self, *, realm: str | None = None) -> dict:
        """一键导入本机小浣熊客户端里已登录的会话。

        `realm` 只为符合路由的统一签名（小浣熊是单区域平台，忽略）。
        """
        from . import desktop  # noqa: PLC0415 —— desktop 只被这条路径使用

        imported: list[dict] = []
        failed: list[dict] = []
        for account in desktop.read_accounts():
            try:
                imported.append(self.import_account(account))
            except (PlatformError, ValueError) as exc:
                failed.append({
                    'uid': str(account.get('uid') or ''),
                    'error': getattr(exc, 'message', str(exc)),
                })
        return {
            'platform': self.name,
            'sources': [str(item['path']) for item in desktop.storage_paths()],
            'imported': imported,
            'failed': failed,
        }

    def import_local_bundle(self, files: object) -> dict:
        """登录器「从本机导入」：解析客户端上传的明文 `auth.json`。

        与 `import_from_desktop` 的区别只在**文件从哪来**：那条路径读的是
        token-farm 所在机器，这里读的是用户电脑（经登录器上传）。格式是明文
        JSON，客户端不需要理解任何字段。
        """
        from . import desktop  # noqa: PLC0415 —— desktop 只被这条路径使用

        imported: list[dict] = []
        failed: list[dict] = []
        for account in desktop.read_bundle(files):
            try:
                imported.append(self.import_account(account))
            except (PlatformError, ValueError) as exc:
                failed.append({
                    'uid': str(account.get('uid') or ''),
                    'error': getattr(exc, 'message', str(exc)),
                })
        return {'platform': self.name, 'imported': imported, 'failed': failed}

    @staticmethod
    def local_import_spec() -> list[dict]:
        """manifest 里「从本机读哪些文件」的清单（客户端读、服务端解）。

        安装版与旧运行时（`.box-agent`）的配置目录不同，都列上；环境变量
        `RACCOON_DESKTOP_CONFIG_DIR` / `BOX_AGENT_CONFIG_DIR` 是官方的目录
        覆盖，设了它时归客户端读取时改用那个目录。设备身份文件随账号一起
        上传，导入后请求头里的设备号才不会每次都像一台新设备。
        """
        from . import desktop  # noqa: PLC0415

        auth = desktop.CONFIG_FILE
        device = desktop.DEVICE_IDENTITY_FILE
        return [
            {'name': auth, 'path': '~/.office-raccoon/agent/config/auth.json'},
            {'name': auth, 'path': '~/.office-raccoon/agent/auth.json'},
            {'name': auth, 'path': '~/.office-raccoon/config/auth.json'},
            {'name': auth, 'path': '~/.office-raccoon/auth.json'},
            {'name': auth, 'path': '', 'env': 'RACCOON_DESKTOP_CONFIG_DIR'},
            {'name': auth, 'path': '', 'env': 'BOX_AGENT_CONFIG_DIR'},
            {'name': auth, 'path': '', 'env': 'BOX_AGENT_HOME',
             'subdir': 'config'},
            {'name': auth, 'path': '~/.box-agent/config/auth.json'},
            {'name': auth, 'path': '~/.box-agent/auth.json'},
            # 1.3.6 企业版：独立 profile（`raccoon-enterprise-<id>`）与独立
            # agent home（`~/.box-agent-<id>`），路径用通配符让登录器展开。
            {'name': auth, 'path': '~/.box-agent-*/config/auth.json'},
            {'name': device,
             'path': '~/AppData/Roaming/office-raccoon/desktop-device-identity.json'},
            {'name': device,
             'path': '~/AppData/Roaming/.office-raccoon/desktop-device-identity.json'},
            {'name': device,
             'path': '~/AppData/Roaming/raccoon-enterprise-*/desktop-device-identity.json'},
            {'name': device,
             'path': '~/office-raccoon/desktop-device-identity.json'},
            {'name': device,
             'path': '~/.office-raccoon/desktop-device-identity.json'},
            {'name': device,
             'path': '~/raccoon-enterprise-*/desktop-device-identity.json'},
        ]

    def delete_account(self, account_id: str) -> bool:
        uid = str(account_id or '')
        self._drop_token(uid)
        self._probes.pop(uid, None)
        self._credits.pop(uid, None)
        return store.delete_account(account_id)

    async def refresh_account(self, account_id: str, *,
                              force: bool = False) -> dict:
        """轮换一次 token（顺便验证凭证）；没有余额接口可查。"""
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        proxy = self._proxy_for(account)
        access = self._access_of(account)
        if self._refresh_of(account) and not store.is_iam_token(access):
            try:
                await self._token_for(account, proxy=proxy, force=True)
            except PlatformError as exc:
                if exc.status != 401:
                    try:
                        store.patch_account(uid, {
                            'lastRefreshError': exc.message[:200]})
                    except (FileNotFoundError, ValueError, OSError):
                        pass
                raise
        else:
            # 只有 access token（或 1.3.6 IAM token 不可 refresh）：用目录接口
            # 探活，能读就说明登录态还没过期。
            out = await client.probe(
                access, proxy=proxy,
                timeout=self._timeout('credits_timeout',
                                      C.CATALOG_TIMEOUT))
            state = str(out.get('state') or 'unknown')
            patch: dict[str, Any] = {
                'refreshedAt': store.iso_from_epoch(time.time())}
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
        return store.public_account(store.patch_account(uid, {
            'refreshedAt': store.iso_from_epoch(time.time()),
            'lastRefreshError': '',
            'loginState': '正常',
        }))

    # ── 签到 / 余额 ───────────────────────────────────────
    @staticmethod
    def _cached_checkin(account: dict) -> dict | None:
        """今天已经成功签到过：返回可直接复用的结果（不再打上游）。

        上游的发放本身幂等，但重复调用会让「本次到账」反复出现，也会把同一天
        的同一笔收入重复写进签到流水。今天的成功结果只记一次，之后一律按
        `already` + `earned_credit=0` 返回。
        """
        checkin = account.get('checkin')
        if not isinstance(checkin, dict):
            return None
        if str(checkin.get('last_result') or '') not in ('ok', 'already'):
            return None
        last_at = int(checkin.get('last_at') or 0)
        if last_at <= 0:
            return None
        # 只认「今天这笔 daily_grant 真的到账」的记录。凌晨宽限窗口里退回
        # 昨天发放而写成 ok 的旧状态（checked_day=昨天）不能挡掉今天的签到。
        if str(checkin.get('checked_day') or '') != client.beijing_date():
            return None
        reward = int(checkin.get('reward') or 0)
        if reward <= 0:
            return None
        return {
            'ok': True,
            'checked_in': True,
            'already': True,
            'credits': 0,
            'earned_credit': 0,
            'message': '今日已签到',
            'uid': str(account.get('uid') or ''),
            'realm': store.REALM,
            'reward': reward,
            'continuous_days': checkin.get('continuous_days'),
            'bills_scanned': int(checkin.get('bills_scanned') or 0),
            # 今天已签的缓存结果同样带上显式领取状态，界面不会因为走了缓存
            # 就丢掉 `claimed` 这个结论。
            'claim_status': str(checkin.get('claim_status') or ''),
        }

    async def _grant_and_bills(self, account: dict, access: str, *,
                               proxy: str | None,
                               timeout: float) -> tuple[dict, list[dict]]:
        """触发一次每日积分发放，再读账单核对；账单延迟时短暂重查一次。"""
        grant = await client.claim_daily_grant(
            account, access, proxy=proxy, timeout=timeout)
        items = await client.bills(
            access, limit=50, kind='income', proxy=proxy, timeout=timeout)
        # 只认**今天**的发放：凌晨宽限窗口里「昨天那笔」也会让 `daily_reward > 0`，
        # 若本次真的触发了发放、今天的账单只是还没出现，不能因为看到昨天的就
        # 跳过重查。
        if client.reward_day(items) == client.beijing_now().date():
            return grant, items
        # 1.3.0 的显式领取还没完成时，账单里本来就不会有今天这笔，等一秒再查
        # 没有意义（只会拖慢一次注定为空的签到）。
        claim = grant.get('daily_claim')
        claim = claim if isinstance(claim, dict) else {}
        if claim.get('enabled') is True \
                and str(claim.get('status') or '') == 'claimable':
            return grant, items
        # 上游「发放」与「账单入账」之间有延迟：本次确实发了分、账单却还没
        # 出现时，短暂等待后重查一次，避免刚领取就报「今天还没有积分到账」。
        await asyncio.sleep(1.0)
        try:
            retry = await client.bills(
                access, limit=50, kind='income', proxy=proxy,
                timeout=timeout)
        except PlatformError:
            retry = []
        return grant, (retry or items)

    async def _relogin_hint(self, account: dict, access: str, *,
                            proxy: str | None, timeout: float) -> str:
        """会话是否需要重新登录（需要时给出可操作的一句话，否则空串）。

        每日积分只在**当天第一次网页登录**时补发。会话被上游判为不可信时，
        再点多少次签到都不会发分——这时必须告诉用户「去网页重新登录」，否则
        用户只会看到一个「今天没有积分到账」然后反复重试。

        读会话状态失败不算失败：这只是给失败提示补一句原因，不能反过来把
        整个签到打挂。
        """
        try:
            info = await client.session_info(
                access, proxy=proxy, timeout=timeout)
        except PlatformError as exc:
            # 1.3.8 user_info 401 带 `X-Raccoon-Session-Reason` 时给出明确重登提示。
            if exc.status == 401 and exc.code in ('login_expired', 'auth_expired'):
                return exc.message
            return ''
        except (OSError, ValueError):
            return ''
        try:
            return client.session_needs_relogin(info)
        except Exception:  # noqa: BLE001 —— 提示失败不能影响签到结论
            return ''

    async def _try_daily_claim(self, account: dict, access: str, *,
                               proxy: str | None, timeout: float,
                               captcha: str = '') -> dict:
        """v1.3.0 的显式领取（`v2/daily-claim`，需要阿里云滑块验证码）。

        `captcha_param` 只能由前端完成验证后产出，无头环境拿不到。来源有两条：
        调用方本次显式传入（`checkin(captcha_param=...)`，人工在客户端过完滑块
        后立刻提交），或账号上预存的 `captchaParam`（逃生口）。两者都没有就直接
        交给调用方报「需要人工领取」，**不要**用空验证码硬打——上游会回
        `claim_busy`（503），既拿不到分还会给账号添一次失败记录。

        返回 `{ok, attempted, points, message, clear_captcha}`；鉴权 / 风控等真正
        的错误照常抛出，只有「验证码 / 系统繁忙 / 今天已领 / 业务失败」这几类在
        本地消化。`clear_captcha=True` 表示预存的那份验证码已经作废（一次性），
        调用方要把它从账号上删掉，否则之后每次签到都会拿它撞同一个 1000201。
        """
        captcha = str(captcha or account.get('captchaParam')
                      or account.get('captcha_param') or '').strip()
        if not captcha:
            return {'ok': False, 'attempted': False, 'points': 0,
                    'message': '', 'clear_captcha': False}
        try:
            # 客户端领取请求写死 15s（`claimDailyPoints` 的 `timeout:15e3`）：
            # `claim_token` 寿命短，等超过这个时长只会白占签到锁。
            claim_timeout = min(timeout, C.DAILY_CLAIM_TIMEOUT)
            prep = await client.daily_claim_prepare(
                account, access, proxy=proxy, timeout=claim_timeout)
            result = await client.daily_claim(
                account, access, prep.get('claim_token') or '', captcha,
                proxy=proxy, timeout=claim_timeout)
        except PlatformError as exc:
            if exc.code == 'daily_claim_already_claimed':
                return {'ok': True, 'attempted': True, 'points': 0,
                        'message': '', 'clear_captcha': True}
            if exc.code == 'daily_claim_captcha_invalid':
                # 验证码是一次性的：这份已经作废，留着只会让后续签到继续失败。
                return {'ok': False, 'attempted': True, 'points': 0,
                        'message': '每日积分领取验证码无效或已过期，请重新验证',
                        'clear_captcha': True}
            if exc.code == 'daily_claim_claim_failed':
                # 1000206：验证码**已经通过**，是业务侧领取失败。提示用户重试
                # 验证码是错的（再滑一次也没用），也不能记成「今天没发」。
                return {'ok': False, 'attempted': True, 'points': 0,
                        'message': '小浣熊每日领取未成功（验证已通过，业务侧失败），请稍后重试',
                        'clear_captcha': True}
            if exc.code in ('daily_claim_captcha_unavailable',
                            'daily_claim_claim_busy',
                            'daily_claim_claim_processing',
                            'daily_claim_claim_expired'):
                return {'ok': False, 'attempted': True, 'points': 0,
                        'message': '小浣熊每日领取暂时不可用，请稍后重试',
                        'clear_captcha': False}
            raise
        return {'ok': True, 'attempted': True,
                'points': int(result.get('granted_points') or 0),
                'message': '', 'clear_captcha': True}

    async def checkin(self, account_id: str, *, captcha_param: str = '') -> dict:
        """每日积分：触发上游发放，再按账单核对今天的 `daily_grant`。

        两个入口**都要打**（`client.claim_daily_grant` 已串好）：桌面端
        `POST /api/web/desktop/v1/login/points/grant`，以及真正懒发放的
        `GET /api/web/office/v3/setting_info`。个人版 grant 恒回
        `granted=false`，只打 grant 永远拿不到分。领取后查
        `bills(type=income)`，**只认 `biz_type=daily_grant`**
        的正向条目（登录奖励 `reward_grant`、补签 `daily_makeup:*` 都不算
        签到），按 `grant_at`（缺省 `created_at`）归到北京时间当天，01:30 前
        对前一天宽限。

        三种结果要分得清：**本次拿到的**（上游说本次发了分 / 账单落账就在刚才）
        → 记收入；**今天早些时候已经发过**（桌面端自己登录时发的那 300 分）
        → 同样记收入，但只记一次；**今天压根没发** → 失败并说明原因。
        同一笔发放不论是谁触发的，都按「发放日」只记一次收入（`checked_day`），
        重复点签到不会再重复记账。

        1.3.0 起 `setting_info` 还会回 `daily_point_claim`：`enabled && claimable`
        表示今天需要在小浣熊客户端点「领取」并过阿里云滑块（无头环境做不到），
        这时失败提示必须指向「客户端领取」而不是「去登录」；`claimed` 则是今天
        已领，照常按账单核对。详见 `_try_daily_claim`。

        `captcha_param` 是可选的显式逃生口：用户在客户端过完滑块后，把
        `captcha_param` 提交进来，这里会立刻 prepare + claim 一次。
        """
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        # 同一账号的签到必须串行：否则两个并发调用会在「今天已签」落盘前
        # 各自领取一次，把同一笔收入重复写进流水。
        async with self._checkin_lock(uid):
            fresh = store.read_account(uid) or account
            return await self._checkin_locked(
                fresh, captcha_param=captcha_param)

    async def _checkin_locked(self, account: dict, *,
                              captcha_param: str = '') -> dict:
        uid = str(account.get('uid') or '')
        cached = self._cached_checkin(account)
        # 显式带了验证码 = 用户刚在客户端过完滑块，必须真的去打一次领取；
        # 命中「今日已签」缓存会把它吞掉，用户会以为点了没反应。
        if cached is not None and not captcha_param:
            return cached

        proxy = self._proxy_for(account)
        timeout = self._timeout('credits_timeout', C.BALANCE_TIMEOUT)
        access = await self._token_for(account, proxy=proxy)
        started = time.time()
        try:
            grant, items = await self._grant_and_bills(
                account, access, proxy=proxy, timeout=timeout)
        except PlatformError as exc:
            if exc.status != 401:
                raise
            # access token 刚过期：refresh token 是一次性的，强制轮换一次再重试。
            access = await self._token_for(account, proxy=proxy, force=True)
            started = time.time()
            grant, items = await self._grant_and_bills(
                account, access, proxy=proxy, timeout=timeout)

        reward = client.daily_reward(items)
        # 统计到的是哪一天的发放（宽限窗口里可能是昨天）。
        counted_day = client.reward_day(items)
        today = client.beijing_now().date()
        # 1.3.0 起每日积分多了一条「显式领取」链路：`setting_info` 回
        # `daily_point_claim`，只有 `enabled && status=claimable` 才说明今天
        # 还没领；`claimed` 是已领（登录发放或显式领取都算），`enabled=false`
        # 只是没有这个入口，不能当成「今天没发」。
        claim = grant.get('daily_claim')
        claim = claim if isinstance(claim, dict) else {}
        claim_enabled = claim.get('enabled') is True
        # `enabled=false` 时 `status` 没有意义（老账号会回 status=claimed /
        # points=0 的占位值），对外统一报空串，别让界面显示成「今天已领」。
        claim_status = ''
        claim_points = 0
        # 这份领取状态属于哪一天（`business_date_timestamp`，北京时间）。
        # 客户端的每日去重键就带它；宽限窗口里上游可能还挂着**昨天**的
        # `claimable`，把它当今天会误报「待领取」。
        claim_day = str(claim.get('business_date') or '').strip()
        claim_stale = bool(claim_day) and claim_day != client.beijing_date()
        if claim_enabled:
            claim_status = str(claim.get('status') or '').strip()
            claim_points = int(claim.get('points') or 0)
            if claim_stale:
                # 昨天的遗留状态：不参与今天的判定（`claimed` 不能说明今天已领，
                # `claimable` 也不能说明今天还要领）。
                claim_status = ''
                claim_points = 0
        claim_error = ''
        fresh_grant = False
        # 今天的发放已经在账上就不用再领（宽限窗口里只到账昨天那笔时要领）。
        pending_claim = claim_enabled and claim_status == 'claimable' \
            and not (reward > 0 and counted_day == today)
        if pending_claim:
            outcome = await self._try_daily_claim(
                account, access, proxy=proxy, timeout=timeout,
                captcha=captcha_param)
            if outcome.get('clear_captcha') and not captcha_param:
                # 预存的验证码是一次性的，失败/用掉后必须删掉，否则之后每次
                # 签到都会拿同一份废码去撞 1000201。
                try:
                    store.patch_account(uid, {'captchaParam': ''})
                except (ValueError, OSError):
                    pass
            if outcome.get('ok'):
                claim_status = 'claimed'
                points = int(outcome.get('points') or 0)
                # 领取成功但账单可能还没落：先按领取响应记账，再顺手重读一次
                # 账单（连签 / 到期包都要它）。`already_claimed`（1000204）没有
                # 领取金额，但今天的分可能刚由客户端领到，也要重读一次才能对账。
                if points > 0 or reward <= 0:
                    try:
                        items = await client.bills(
                            access, limit=50, kind='income',
                            proxy=proxy, timeout=timeout) or items
                    except PlatformError:
                        pass
                    bill_day = client.reward_day(items)
                    bill_reward = client.daily_reward(items)
                    if bill_reward > 0 and bill_day == today:
                        reward = bill_reward
                        counted_day = bill_day
                    elif points > 0:
                        reward = points
                        counted_day = today
                # 只有真的拿到了分才算「本次发放」；`already_claimed` 是今天
                # 早些时候已经领过，交给下面的账单时间戳判定成 `already`。
                fresh_grant = points > 0
            else:
                claim_error = str(outcome.get('message') or '')
                if outcome.get('attempted'):
                    # 真的打了上游、只是没领到：状态已经不再是「待领取」，
                    # 报同一句「请去客户端领取」会让用户重复做无效动作。
                    claim_status = 'failed' if claim_error else claim_status
        # 「本次触发」的三种证据，按可信度从高到低：
        #   ① 上游明说这次请求发了分（`granted`）；
        #   ② 弹窗里带了积分（弹窗只在真发分时出现）；
        #   ③ 账单落账就在刚才这一两分钟内。
        # 只有「今天早些时候已经发过」（桌面端自己登录时发的那 300 分）才算
        # `already` —— 上游在当天第一次登录时就发好了分，签到只负责核对。
        popup_points = 0
        for popup in grant.get('popups') or []:
            if isinstance(popup, dict):
                try:
                    popup_points += int(float(popup.get('points') or 0))
                except (TypeError, ValueError):
                    continue
        fresh_grant = fresh_grant or bool(grant.get('granted')) \
            or popup_points > 0
        if not fresh_grant and counted_day:
            row = client.daily_grant_on(items, counted_day)
            created = client.bill_created_at(row) if row else 0.0
            fresh_grant = bool(
                created and
                created >= started - client.CLAIMED_WINDOW_SECONDS)
        if reward <= 0:
            # 账单仍未入账，但领取提示里带了本次发放的积分：以提示为准。
            if popup_points > 0:
                reward = popup_points
                counted_day = counted_day or today
                fresh_grant = True
        ok = reward > 0
        if claim_enabled and claim_status in ('claimable', 'failed'):
            if counted_day == today:
                # 今天确实到账了（哪怕上游还标着 claimable）：按已领记，避免
                # 界面同时显示「已签到」和「待领取」。
                claim_status = 'claimed'
            else:
                # 显式领取没完成（没验证码 / 验证失败 / 业务失败）= 今天确实
                # 没领到。`status` 是权威信号：宽限窗口里看到的昨天那笔不能
                # 算今天已签。
                ok = False
                reward = 0
                counted_day = None
        # 上游在 00:00 会主动发放；用户点「签到」时积分可能已经在账上，
        # 只有本次真的触发了发放才算「本次发放」。
        already = ok and not fresh_grant
        continuous_days = client.streak_days(items) or None
        # 同一笔发放只记一次收入：发放日已经在账上就记 0。上游的 `granted`
        # 只说明「这次请求有没有触发发放」，不决定「今天有没有赚到这 300 分」
        # —— 桌面端自己登录时发的分同样要进账。
        checkin_state = account.get('checkin')
        recorded_day = str(checkin_state.get('checked_day') or '') \
            if isinstance(checkin_state, dict) else ''
        day_key = counted_day.isoformat() if counted_day else ''
        earned = 0 if (day_key and recorded_day == day_key) else reward
        if claim_error and not ok:
            message = claim_error
        elif claim_enabled and claim_status == 'claimable' and not ok:
            # 新链路里「没到账」的原因不是没登录，而是今天需要人工点「领取」
            # 并过阿里云滑块；再提示「去登录客户端」只会让用户做无效操作。
            message = ('今日积分需要在小浣熊客户端点「领取」并完成验证码'
                       f'（约 {claim_points or 300} 分）')
        elif claim_enabled and claim_status == 'failed' and not ok:
            message = '今日积分领取未成功（验证已通过，业务侧失败），请稍后重试'
        elif claim_enabled and claim_status == 'claimed' and not ok:
            message = '今日积分已在客户端领取，但账单尚未入账（稍后重试）'
        elif claim_enabled and claim_stale and not ok:
            # 上游还挂着昨天的领取状态：今天到底要不要领还没算出来。让用户
            # 打开客户端看一眼即可，别断言「今天没发」。
            message = '今日领取状态尚未刷新，请打开小浣熊客户端确认领取'
        else:
            message = (str(grant.get('toast') or '')
                       or ('今日已签到' if already else
                           ('签到成功' if ok else
                            '今日每日积分尚未发放（需当天登录小浣熊客户端）')))
        if not ok and not claim_error and not claim_stale and not (
                claim_enabled and claim_status in ('claimable', 'claimed',
                                                   'failed')):
            # 「今天没到账」有两种截然不同的原因：上游还没发（等一等就好），
            # 与这个会话已经不被上游信任（再点多少次都不会发，必须网页重登）。
            # 只有会话状态接口知道后者，读不到就保持上面那句中性提示。
            relogin = await self._relogin_hint(account, access, proxy=proxy,
                                                timeout=timeout)
            if relogin:
                message = f'{relogin}；今日每日积分尚未发放'

        try:
            store.patch_account(uid, {
                'checkin': {
                    'last_at': int(time.time()),
                    'last_result': 'already' if already else (
                        'ok' if ok else 'error'),
                    'continuous_days': continuous_days,
                    'reward': reward,
                    # 实际统计到的发放日；宽限窗口里可能是昨天，用于避免把
                    # 「昨天已发」误当成「今天已签」而跳过后面的签到。
                    # 这一轮没查到发放时**保留**上一次记下的日子：那笔发放的
                    # 收入已经记过了，清掉会让当天再查一次时重复入账。
                    'checked_day': day_key if ok else recorded_day,
                    'bills_scanned': len(items),
                    # 1.3.0 显式领取状态（claimable / claimed / 空）。
                    'claim_status': claim_status,
                    'claim_points': claim_points,
                },
                'loginState': '正常',
            })
        except (FileNotFoundError, ValueError, OSError):
            pass

        return {
            'ok': ok,
            'checked_in': ok,
            'already': already,
            'credits': 0,
            # 同一笔发放只记一次收入：重复点签到不再重复入账。
            'earned_credit': earned,
            'message': message,
            'uid': uid,
            'realm': store.REALM,
            'reward': reward,
            'continuous_days': continuous_days,
            'bills_scanned': len(items),
            'claim_status': claim_status,
        }

    async def usage(self, account_id: str) -> dict:
        """额度 / 用量快照（积分余额接口）。"""
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        out: dict[str, Any] = {
            'uid': uid,
            'realm': store.REALM,
            'session_usage': None,
            'entitlement': None,
            'errors': [],
        }
        try:
            access = await self._token_for(
                account, proxy=self._proxy_for(account))
            data = await client.balance(
                access, proxy=self._proxy_for(account),
                timeout=self._timeout('credits_timeout', C.BALANCE_TIMEOUT))
        except PlatformError as exc:
            out['errors'].append({'endpoint': 'points/balance',
                                  'code': exc.code, 'message': exc.message})
            return out
        out['session_usage'] = {
            'total': data['available_points'],
            'used': None,
            'remaining': data['available_points'],
            'daily_points': data.get('daily_points'),
            'monthly_points': data.get('monthly_points'),
            'at': int(time.time()),
        }
        out['entitlement'] = {
            'quota_known': True,
            'remaining': data['available_points'],
        }
        return out

    async def credits(self, account_id: str) -> dict:
        """积分余额 + 到期明细快照（默认 60 秒缓存）。

        余额来自 `points/v1/balance`；到期明细来自积分账单的发放条目
        （`client.bills`：官方客户端走 `points/v2/bills` + cursor，本仓 v2 优先、
        404/405 才退回 v1）的 `expire_at`。`daily_points` 是会过期那一池的剩余数，
        与账单发放总额的差值就是已消耗部分，按最早到期先扣（FIFO）后才是
        每个到期时刻真正还能花的金额。
        """
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        cached = self._credits.get(uid)
        if cached and cached[0] > time.time():
            return cached[1]

        proxy = self._proxy_for(account)
        access = await self._token_for(account, proxy=proxy)
        data = await client.balance(
            access, proxy=proxy,
            timeout=self._timeout('credits_timeout', C.BALANCE_TIMEOUT))
        expiries: list[dict] = []
        checkin_credits: int | None = None
        try:
            items = await client.bills(
                access, limit=100, kind='income', proxy=proxy,
                timeout=self._timeout('credits_timeout', C.BILLS_TIMEOUT))
            expiries = client.expire_packs(
                items, remaining=data.get('daily_points'))
            # 今日签到到账（只认 `daily_grant`）：界面在余额后标注「签到 N」，
            # 与 Trae / Qoder / CodeArts 的同一口径。
            today_reward = client.daily_reward(items)
            if today_reward > 0:
                checkin_credits = today_reward
        except PlatformError:
            # 余额已经拿到；账单只是「有效期明细」，失败不能把整次查询打挂。
            expiries = []
        out = {
            'uid': uid,
            'realm': store.REALM,
            'credits': data['available_points'],
            'remain': data['available_points'],
            'limit': None,
            'used': None,
            'unit': 'points',
            'daily_points': data.get('daily_points'),
            'monthly_points': data.get('monthly_points'),
            'reward_points': data.get('reward_points'),
            'topup_points': data.get('topup_points'),
            'expires': expiries,
            'next_expire_at': expiries[0]['expire_at'] if expiries else None,
            'checkin_credits': checkin_credits,
            # 每日积分已经算在 available_points 里（不是独立奖池），界面按
            # CodeArts 的同一口径标注「今日签到」。
            'checked_in': checkin_credits is not None,
            'checkin_included': True,
            'source': 'points/v1/balance+bills',
        }
        self._credits[uid] = (
            time.time() + runtime_settings.credits_ttl(self.name), out)
        try:
            store.patch_account(uid, {'balance': {
                'state': 'ok', 'at': int(time.time()), 'message': '',
                'remaining': data['available_points'],
            }})
        except (FileNotFoundError, ValueError, OSError):
            pass
        return out

    # ── 模型目录 ──────────────────────────────────────────
    def _cached_models(self) -> list[dict] | None:
        try:
            cached = db.get_setting(SETTING_MODELS, None)
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(cached, dict):
            return None
        if float(cached.get('fetched_at') or 0) \
                + runtime_settings.catalog_ttl(self.name) < time.time():
            return None
        models = catalog.normalize(cached.get('models'))
        return models or None

    @staticmethod
    def _save_models(models: list[dict]) -> None:
        try:
            db.set_setting(SETTING_MODELS, {'fetched_at': int(time.time()),
                                            'models': models})
        except Exception:  # noqa: BLE001 —— 缓存写不进去不影响本次返回
            pass

    def _implicit_live_allowed(self) -> bool:
        try:
            last = float(db.get_setting(SETTING_MODELS_ATTEMPT, 0) or 0)
        except Exception:  # noqa: BLE001
            return False
        return time.time() - last > runtime_settings.catalog_retry_ttl(self.name)

    @staticmethod
    def _note_implicit_attempt() -> None:
        try:
            db.set_setting(SETTING_MODELS_ATTEMPT, int(time.time()))
        except Exception:  # noqa: BLE001
            pass

    def _all_models(self) -> list[dict]:
        """缓存目录（过期也算）→ 内置兜底。用于本地模型校验。"""
        try:
            cached = db.get_setting(SETTING_MODELS, None)
        except Exception:  # noqa: BLE001
            cached = None
        if isinstance(cached, dict):
            models = catalog.normalize(cached.get('models'))
            if models:
                return models
        return catalog.default_models()

    async def _live_models(self, *, timeout: float) -> list[dict]:
        """用一个可用账号拉一次上游目录；失败就换下一个。

        对齐 1.3.3 `hostedModels.js`：目录请求 401 时用同一账号强制刷新
        一次 access token 再试一次（只重试一次，且仅当账号有 refresh
        token——仅有 access 的安装版账号刷新不了，直接换下一个）。

        1.3.9 起官方客户端在 401 / 403 时清掉**本账号**那份目录缓存；本仓的
        目录缓存是全局的（多账号共用），单个账号被拒不代表缓存过期，所以
        不清——只把最后一次失败记在 `_catalog_error` 上，供未知模型判定用。
        """
        last_error: PlatformError | None = None
        for account in store.list_accounts():
            if not (self._access_of(account) or self._refresh_of(account)):
                continue
            if store.is_disabled(account):
                continue
            try:
                proxy = self._proxy_for(account)
                access = await self._token_for(account, proxy=proxy)
                try:
                    models = await client.fetch_catalog(
                        access, proxy=proxy, timeout=timeout)
                except PlatformError as exc:
                    if exc.status != 401 or not self._refresh_of(account) \
                            or self._is_iam_account(account):
                        raise
                    access = await self._token_for(
                        account, proxy=proxy, force=True)
                    models = await client.fetch_catalog(
                        access, proxy=proxy, timeout=timeout)
            except PlatformError as exc:
                last_error = exc
                continue
            if models:
                self._catalog_error = None
                return models
        self._catalog_error = last_error
        return []

    async def list_models(self, *, refresh: bool = False) -> list[dict]:
        models = None if refresh else self._cached_models()
        if models is None and (refresh or self._implicit_live_allowed()):
            live = await self._live_models(
                timeout=45 if refresh
                else runtime_settings.catalog_timeout(self.name))
            self._note_implicit_attempt()
            if live:
                self._save_models(live)
                models = live
        if models is None:
            models = catalog.default_models()
        self._model_meta = {str(m.get('id') or '').strip().lower(): m
                            for m in models if m.get('id')}
        return [self._public_model(m) for m in models if m.get('id')]

    def _public_model(self, raw: dict) -> dict:
        model_id = str(raw.get('id') or '')
        modalities = raw.get('modalities')
        if not isinstance(modalities, list) or not modalities:
            modalities = ['text']
        thinking = raw.get('thinking') if isinstance(raw.get('thinking'),
                                                      dict) else {}
        levels = [str(item) for item in thinking.get('levels') or []
                  if str(item or '').strip()]
        if not levels:
            levels = [str(item.get('value'))
                      for item in thinking.get('display_levels') or []
                      if isinstance(item, dict) and item.get('value')]
        # 1.3.8 模型目录可显式声明 `reasoning_efforts`（fast/medium/high/xhigh/max
        # 的有序子集）；有就用它，缺省仍沿用 thinking 档位，兼容旧缓存 / 兜底快照。
        declared = raw.get('reasoning_efforts')
        if isinstance(declared, list):
            declared_levels = [str(item) for item in declared
                               if isinstance(item, str) and item.strip()]
            if declared_levels:
                levels = declared_levels
        thinking_out = dict(thinking)
        if thinking_out and not isinstance(
                thinking_out.get('display_levels'), list):
            # 旧缓存 / 1.3.2 兜底只有 `levels`；补上 1.3.6 的
            # `display_levels: [{value,label}]`，label 缺失回退 value。
            thinking_out['display_levels'] = [
                {'value': value, 'label': value} for value in levels]
        multiplier = _num(raw.get('billing_effective_multiplier'))
        if multiplier is None:
            multiplier = _num(raw.get('billing_multiplier'))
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
            'supports_reasoning': bool(raw.get('reasoning')),
            'reasoning_efforts': levels,
            'modalities': {'input': [str(x) for x in modalities]},
            'model_name': model_id,
            'tool_call': bool(raw.get('tool_call', True)),
            'attachment': 'image' in modalities,
            'credit_ratio': multiplier,
            'free': bool(raw.get('free')),
            'badge': '限免' if raw.get('free') else '',
            'visible': True if raw.get('visible') is None
            else bool(raw.get('visible')),
            'description': str(raw.get('description') or ''),
            'thinking': thinking_out,
        }

    def cached_model_ids(self) -> set[str] | None:
        """已缓存的对外模型 id（`raccoon/...`），只读不联网。"""
        models = self._all_models()
        if not models:
            return None
        return {self.public_model_id(str(m.get('id') or ''), store.REALM)
                for m in models if m.get('id')}

    def upstream_model(self, model: str) -> str:
        """成员名 → 上游模型名；空名 / `default` 补默认模型，其余原样。"""
        text = str(model or '').strip()
        return C.DEFAULT_MODEL if text in ('', 'default') else text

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
        """只把账号从推理选号池里摘出去，签到照常。"""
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
    def _eligible_accounts(self) -> list[dict]:
        """未被账号级停用 / 冷却排除的账号（不含模型级限流过滤）。"""
        return [a for a in store.list_accounts()
                if str(a.get('uid') or '').strip()
                and (self._access_of(a) or self._refresh_of(a))
                and not store.is_disabled(a)
                and not store.is_checkin_only(a)
                and not store.is_cooling(a)]

    def _model_limited_wait(self, model: str) -> float | None:
        """账号池里还有账号，但该模型在全部账号上都处于限流期时返回最少等待秒数。"""
        accounts = self._eligible_accounts()
        if not accounts:
            return None
        now = time.time()
        waits: list[float] = []
        for account in accounts:
            until = store.model_cooling_until(account, model, now)
            if until <= 0:
                return None
            waits.append(until - now)
        return min(waits) if waits else None

    def _candidates(self, affinity: str | None = None,
                    model: str = '') -> list[dict]:
        accounts = [a for a in self._eligible_accounts()
                    if not model or not store.is_model_cooling(a, model)]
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

    def _cool_down(self, uid: str, exc: PlatformError,
                   model: str = '') -> bool:
        """按失败分级处理；返回 True = 应换下一个账号 / 模型。

        模型级限流（`user_model_rate_limited`）只影响“账号 × 该模型”，不能把整个
        账号冻住——否则同账号的其他模型也被一起摘掉，表现就是“调一次某个模型，
        整池账号全部冷却”。这里按（uid, model）单独冷却，账号仍可服务其他模型。
        """
        quota = is_quota_failure(exc)
        if not quota and exc.status == 429 \
                and exc.code == 'model_rate_limited':
            if not uid:
                return False
            configured = (runtime_settings.cooldown_model_rate(self.name)
                          or C.MODEL_RATE_LIMIT_COOLDOWN)
            retry = exc.retry_after
            # classify 会给模型限流填内置默认 retry_after；只有响应头另有值时
            # 才优先采用（保证设置项 cooldown_model_rate 覆盖默认值仍生效）。
            seconds = retry if (retry and retry
                                != C.MODEL_RATE_LIMIT_COOLDOWN) else configured
            if seconds <= 0:
                return False
            target = self.upstream_model(model) \
                if str(model or '').strip() else ''
            try:
                if target:
                    store.set_model_cooling(
                        uid, target, time.time() + seconds,
                        'chat model_rate_limited')
                else:
                    # 兜底：没带模型名的旧调用方仍按账号级冷却（保守）。
                    store.set_cooling(uid, time.time() + seconds,
                                      'chat model_rate_limited')
            except (FileNotFoundError, ValueError, OSError):
                return False
            return True
        if quota:
            seconds = CREDITS_COOLDOWN_SECONDS
        elif exc.status == 429:
            # 账号级风控（200108 / 200109）已在 client.classify 里按实测时长
            # 填好 retry_after（12h / 3h）；普通 429 才走 cooldown_429。
            seconds = (exc.retry_after
                       or runtime_settings.cooldown_429(self.name) or 60)
        elif exc.status >= 500:
            seconds = runtime_settings.cooldown_5xx(self.name)
        else:
            return False
        if seconds <= 0 or not uid:
            return False
        reason = f'chat {exc.status}'
        if quota:
            reason = quota_cooling_reason(reason)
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

        上游对未知模型会静默回落默认模型并返回 200，等到首帧再发现已经晚了；
        这里在发请求前就明确拒绝，错误信息也指得到正确的模型名。
        """
        text = str(model or '').strip()
        if not text or text.lower() == 'default':
            return
        known = {str(item.get('id') or '').strip().lower()
                 for item in self._all_models() if item.get('id')}
        if known and text.lower() not in known:
            # 目录拉不下来（账号没有模型服务权限）时，说「没有这个模型」是误导：
            # 模型名可能根本没问题，是这个账号用不了模型服务。把上游那次失败
            # 原样抛出去，用户才知道该换账号而不是改模型名。
            error = self._catalog_error
            if error is not None and error.code == 'model_access_denied':
                raise error
            raise PlatformError(f'小浣熊没有模型 {text}', status=400,
                                code='model_not_found')

    async def _ensure_known_model(self, model: str) -> None:
        """校验模型；目录还没拉过 / 已过期时先补拉一次。

        `_assert_known_model` 只看本地缓存与内置兜底。冷启动时缓存为空，兜底
        里只有几个固定模型，用户按客户端默认名（`raccoon-090dd3`）或目录里的
        新模型调用会被本地判死——上游其实完全可用。这里在拒绝之前按
        `catalog_retry_ttl` 冷却地拉一次在线目录，拉到了再判；拉不到才按原
        逻辑报错（不盲目放过未知模型，避免上游静默回落）。
        """
        try:
            self._assert_known_model(model)
            return
        except PlatformError:
            pass
        if not self._implicit_live_allowed():
            self._assert_known_model(model)
            return
        try:
            await self.list_models()
        except Exception:  # noqa: BLE001 —— 目录失败时仍按缓存结论报错
            pass
        self._assert_known_model(model)

    async def _chat_accounts(self, model: str, body: dict) -> PlatformChat:
        wrapper_model = f'{self.model_prefix}{model}'
        runtime = runtime_settings.load(self.name)
        affinity = affinity_key(body) if runtime['session_affinity'] else ''
        if affinity:
            self._affinity.set_ttl(runtime['session_affinity_ttl'])

        await self._ensure_known_model(model)
        upstream = self.upstream_model(model)
        candidates = self._candidates(affinity, upstream)
        if not candidates:
            wait = self._model_limited_wait(upstream)
            if wait is not None:
                seconds = max(1, int(wait))
                raise PlatformError(
                    f'小浣熊模型 {upstream} 当前被限流，请约 {seconds} 秒后重试',
                    status=429, code='model_rate_limited',
                    retry_after=seconds)
            raise PlatformError(
                '没有可用的小浣熊账号（请粘贴 token 或导入本机客户端登录态）',
                status=503, code='no_account')

        last_error: PlatformError | None = None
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
                        f'小浣熊账号并发已满（单账号上限 '
                        f'{self._limiter.limit()}）', status=429,
                        code='account_busy')
                    continue
                release = _lease_releaser(self._limiter, lease)
                try:
                    # 拿到并发名额之后再等间隔：否则排队请求会在间隔结束时
                    # 同时开跑（官方客户端一次只发一个请求）。
                    await self._pacer.wait(
                        uid, int(runtime['request_interval']))
                    result = await self._chat_once(
                        account, model, body, wrapper_model,
                        proxy=proxy, runtime=runtime, affinity=affinity)
                except PlatformError as exc:
                    if exc.status != 401:
                        raise
                    # access token 失效：换一份再试一次（同一账号，不消耗
                    # 选号次数）。
                    self._drop_token(uid)
                    result = await self._chat_once(
                        account, model, body, wrapper_model,
                        proxy=proxy, runtime=runtime, affinity=affinity,
                        force_token=True)
            except PlatformError as exc:
                release()
                last_error = exc
                if affinity and (exc.status in (401, 403, 429)
                                 or exc.status >= 500):
                    self._affinity.unbind(affinity)
                if exc.status == 401:
                    self._mark_expired(uid, exc.message)
                    continue
                if self._cool_down(uid, exc, model):
                    continue
                if exc.status == 403:
                    # 403 不是登录失效，也不冷却：`model_access_denied`（200114，
                    # 账号没有模型服务权限）换号仍可能找到有权限的账号；其它 403
                    # 同理只换号。候选全失败时 last_error 原样上抛。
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

        if affinity:
            self._affinity.unbind(affinity)
        raise last_error or PlatformError('小浣熊账号均不可用', status=503,
                                          code='no_account')

    async def _complete(self, account: dict, access: str, payload: dict,
                        *, proxy: str | None, timeout: float) -> dict:
        """非流式对话：v2 优先，失败退回 v1（两者都可用）。"""
        body = {**payload, 'stream': False}
        try:
            return await client.chat(account, access, body, base=C.LLM_V2,
                                     proxy=proxy, timeout=timeout)
        except PlatformError as exc:
            if exc.status in (401, 402, 403):
                raise
            if exc.status == 429:
                # 任何 429 都不再同账号补打 v1：账号级风控换接口只会再撞一次、
                # 加深封禁；模型级限流命中的是**同一频率窗口**，补一发只会让
                # 窗口更深更久（请求翻倍）。交给上层冷却并换号。
                raise
            return await client.chat(account, access, body, base=C.LLM_V1,
                                     proxy=proxy, timeout=timeout)

    async def _chat_once(self, account: dict, model: str, body: dict,
                         wrapper_model: str, *, proxy: str | None,
                         runtime: dict, affinity: str = '',
                         force_token: bool = False) -> PlatformChat:
        uid = str(account.get('uid') or '')
        access = await self._token_for(account, proxy=proxy, force=force_token)
        upstream = self.upstream_model(model)
        payload = client.chat_body(self.chat_body(model, body))
        timeout = float(runtime['request_timeout'])

        if not payload.get('stream'):
            data = await self._complete(account, access, payload,
                                        proxy=proxy, timeout=timeout)
            usage = data.get('usage') if isinstance(data.get('usage'), dict) else {}
            return PlatformChat(payload=data, usage=usage,
                                model=wrapper_model, account_hint=uid,
                                realm=store.REALM)

        # ── 流式：v2 失败后退回 v1 非流式，再合成为 chunk 流 ──
        try:
            response = await client.open_chat(
                account, access, payload, base=C.LLM_V2, proxy=proxy,
                idle_timeout=float(runtime['idle_timeout']))
        except PlatformError as exc:
            if exc.status in (401, 402, 403):
                raise
            if exc.status == 429:
                # 任何 429 都不再回退 v1（见 _complete 的同一说明）：风控与
                # 模型级限流都在同一账号上重打一次，只会加深/延长窗口。
                raise
            completion = await client.chat(
                account, access, {**payload, 'stream': False}, base=C.LLM_V1,
                proxy=proxy, timeout=timeout)
            usage = (completion.get('usage')
                     if isinstance(completion.get('usage'), dict) else {})
            return PlatformChat(
                stream=client.synthesize_stream(completion, wrapper_model),
                usage=usage, model=wrapper_model, account_hint=uid,
                realm=store.REALM)

        usage: dict = {}
        chat = PlatformChat(usage=usage, model=wrapper_model,
                            account_hint=uid, realm=store.REALM)
        closed = False

        async def _close() -> None:
            nonlocal closed
            if closed:
                return
            closed = True
            try:
                await response.aclose()
            except Exception:  # noqa: BLE001 —— 收尾失败不该影响记账
                pass

        async def relay() -> AsyncIterator[dict]:
            seen_model = False
            saw_content = False
            try:
                async for chunk in client.iter_chunks(response):
                    if not seen_model:
                        echoed = str(chunk.get('model') or '')
                        if echoed:
                            seen_model = True
                            if echoed != upstream:
                                # 上游静默回落默认模型：不能把别人的回答当成
                                # 用户请求的模型。
                                raise PlatformError(
                                    f'小浣熊把模型 {upstream} 回落成了 {echoed}',
                                    status=502, code='model_fallback')
                    data = chunk.get('usage')
                    if isinstance(data, dict):
                        usage.update(data)
                    choices = chunk.get('choices')
                    if isinstance(choices, list):
                        for choice in choices:
                            delta = choice.get('delta') if isinstance(
                                choice, dict) else None
                            if isinstance(delta, dict) and any(
                                    value for key, value in delta.items()
                                    if key != 'role'):
                                saw_content = True
                    yield chunk
                if not saw_content:
                    raise PlatformError('小浣熊没有返回内容', status=502,
                                        code='empty_response')
            finally:
                await _close()

        chat.stream = relay()
        # 即使网关还没开始迭代就收尾（客户端提前断开 / 上层报错），也要保证上游
        # 连接被关闭：`relay` 的 finally 与这里都调 `_close`，靠 `closed` 幂等。
        chat.closer = _close
        return chat


adapter = RaccoonAdapter()
