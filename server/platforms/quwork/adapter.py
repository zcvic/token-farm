"""QuWork（qurvis）平台适配器。

与 BAILU / Meoo 同构：本文件只负责**策略**，协议在 `client.py`。

  · 选号 / 并发 / 目录由 `GatewayAdapter` 提供；
  · 两段凭据，**用途分离**：
      - `llmToken`（模型凭据）—— 对话与模型目录，**读不到积分**；
      - `token`（平台 token）—— 积分 / 签到 / 续期，**不能调模型**；
  · 平台 token 约 2 小时过期，由 `_platform_auth` 在调用前按「剩余 ≤ 总有效期
    50%」续（`GET /api/user/refresh`，只换平台 token，绝不动 `llmToken`）；
  · 平台 token 失效**只影响积分 / 签到**，不该冻结账号——对话继续可用；
  · 签到必须**回读确认**：claim 只回 `granted/points/consecutive_days`，
    不返回 `next_refresh_at`，所以领完要再读一次 status 才敢说成功。

QuWork 单区域平台（`realm_aware=False`）。`checkin_eligible` 只看有没有
平台 token；没有就明确说签到不可用，绝不伪造成功。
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


class QuWorkAdapter(GatewayAdapter):
    name = 'quwork'
    label = 'QuWork'
    store = store.STORE
    client = client
    catalog = catalog
    C = C

    supports_checkin = True
    supports_key_import = True
    # 模型凭据 + 平台 token 是两段独立凭据：导入弹窗按段分框。
    import_fields = ('key', 'token')
    # 手机号 + 短信验证码（登录即注册）。
    supports_web_login = True
    realm_aware = False
    homepage = 'https://quwork.cn'
    # 余额是预付费点数：402 耗尽后按 `EXHAUSTED_REST`（30 分钟）冷却，比通用
    # 的 10 分钟更接近上游「余额恢复 / 换号」的节奏。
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
            'llmToken': str(account.get('llmToken') or '').strip(),
            'token': str(account.get('token') or '').strip(),
            'uid': uid,
            'expireAt': float(account.get('expireAt') or 0),
            'issuedAt': float(account.get('issuedAt') or 0),
            'onPlatform': _persist,
        }

    def _credential(self, account: dict) -> str:
        # 能不能对话只看模型凭据：平台 token 换不来模型调用。
        return str(account.get('llmToken') or '').strip()

    @staticmethod
    def _platform_token_of(account: dict) -> str:
        return str(account.get('token') or '').strip()

    def checkin_eligible(self, account: dict) -> bool:
        # 批量签到传进来的是 `public_account`（没有明文 token），所以还要认
        # `has_platform_token` 能力位。
        return bool(self._platform_token_of(account)
                    or account.get('has_platform_token') is True)

    # ── 导入 ──────────────────────────────────────────────
    def import_account(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise PlatformError('账号必须是 JSON 对象', status=400,
                                code='invalid_account')
        raw = payload.get('account') if isinstance(payload.get('account'), dict) \
            else payload
        llm_token = store.normalize_key(
            _pick(raw, 'llmToken', 'llm_token', 'key', 'access', 'apiKey',
                  'accessToken'))
        platform_token = store.normalize_key(
            _pick(raw, 'token', 'platform_token', 'platformToken', 'refresh',
                  'refreshToken'))
        # `accessToken` 在客户端会话里是平台 token，但在某些导出里是模型凭据。
        # 上面已把 `accessToken` 当模型凭据的别名；若它像平台 token（很长且
        # 不像 sk- 前缀）就改判成平台 token。
        raw_access = store.normalize_key(_pick(raw, 'accessToken'))
        if raw_access and not llm_token.startswith('sk-') \
                and not platform_token and len(raw_access) > 40:
            platform_token, llm_token = raw_access, ''
        if not llm_token and not platform_token:
            raise PlatformError(
                '需要提供 QuWork 模型凭据（llmToken，`sk-…`）或平台 token',
                status=400, code='invalid_account')
        user_id = _pick(raw, 'uid', 'user_id')
        phone = _pick(raw, 'phone', 'mobile')
        issued_at = client.jwt_server_time(platform_token) if platform_token else 0.0
        if not issued_at:
            issued_raw = _pick(raw, 'issuedAt', 'issued_at')
            try:
                issued_at = float(issued_raw)
            except (TypeError, ValueError):
                issued_at = 0.0
        if issued_at <= 0:
            issued_at = time.time()
        expire_at = client.expires_of(
            _pick(raw, 'expire', 'expires', 'expireAt', 'expiresAt'), issued_at)
        try:
            uid = store.safe_id(
                user_id or phone
                or self._resolve_uid(llm_token, platform_token))
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account') from exc

        old = store.read_account(uid) or {}
        account = {
            **old,
            'uid': uid,
            'llmToken': llm_token or str(old.get('llmToken') or ''),
            'token': platform_token or str(old.get('token') or ''),
            # 模型凭据换了就重算有效期基线；只补平台 token 时沿用旧值。
            'issuedAt': (issued_at if (platform_token
                                       or not old.get('issuedAt'))
                         else old.get('issuedAt')),
            'expireAt': (expire_at if (platform_token
                                       or not old.get('expireAt'))
                         else old.get('expireAt')),
            'phone': phone or str(old.get('phone') or ''),
            'name': _pick(raw, 'name') or str(old.get('name') or ''),
            'nickname': _pick(raw, 'nickname', 'username', 'displayName')
            or str(old.get('nickname') or ''),
            'proxy': _pick(raw, 'proxy', 'egress') or str(old.get('proxy') or ''),
            'source': _pick(raw, 'source') or str(old.get('source') or 'manual'),
            'platformState': str(old.get('platformState') or ''),
            'platformError': '',
            'lastRefreshError': '',
            'loginState': '正常',
        }
        self._credits.pop(uid, None)
        return store.public_account(store.save_account(account))

    def _resolve_uid(self, llm_token: str, platform_token: str) -> str:
        for account in store.list_accounts():
            existing = str(account.get('uid') or '')
            if not existing:
                continue
            if llm_token and str(account.get('llmToken') or '') == llm_token:
                return existing
            if platform_token and str(account.get('token') or '') == platform_token:
                return existing
        return store.derive_uid(llm_token or platform_token)

    # ── 平台 token 续期 ───────────────────────────────────
    async def _platform_auth(self, account: dict, *, force: bool = False) -> dict:
        """取一份可用的平台凭据；到期就续（只换 `token`，不动 `llmToken`）。"""
        auth = self._auth(account)
        token = str(auth.get('token') or '').strip()
        if not token:
            raise PlatformError(
                '该账号没有平台 token（只能调模型），无法查询积分 / 签到 / 续期。'
                '请在导入时补上平台 token', status=400,
                code='no_platform_token')
        now = time.time()
        expire_at = float(account.get('expireAt') or 0)
        issued_at = float(account.get('issuedAt') or 0)
        last_try = float(account.get('tokenRefreshAt') or 0)
        due = force or client.should_refresh(expire_at, issued_at, now=now)
        if not due:
            return auth
        if not force and last_try and now - last_try < C.REFRESH_THROTTLE:
            # 60 秒内已经试过：不重复续（并发请求各续一次会把 token 换废）。
            return auth
        proxy = self._proxy_for(account)
        timeout = runtime_settings.credits_timeout(self.name)
        try:
            renewed = await client.refresh_token(auth, proxy=proxy,
                                                 timeout=timeout)
        except PlatformError:
            # 续期失败不代表凭据坏了（magpie 口径）：只记一笔，继续用旧 token。
            try:
                store.patch_account(str(account.get('uid') or ''), {
                    'tokenRefreshAt': now,
                })
            except (FileNotFoundError, ValueError, OSError):
                pass
            raise
        new_token = str(renewed.get('token') or '')
        new_issued = client.jwt_server_time(new_token) or now
        new_expire = client.expires_of(renewed.get('expire'), new_issued)
        auth['token'] = new_token
        auth['expireAt'] = new_expire
        auth['issuedAt'] = new_issued
        account['token'] = new_token
        account['expireAt'] = new_expire
        account['issuedAt'] = new_issued
        account['tokenRefreshAt'] = now
        persist = auth.get('onPlatform')
        if callable(persist):
            persist({'token': new_token, 'expireAt': new_expire,
                     'issuedAt': new_issued, 'tokenRefreshAt': now})
        return auth

    async def _call_platform(
        self, account: dict,
        call: Callable[[dict], Awaitable[dict]],
        *, force_refresh: bool = False,
    ) -> dict:
        """一次平台调用；401 时强制续一次再重试（token 过期但能续的常见情形）。"""
        auth = await self._platform_auth(account, force=force_refresh)
        try:
            return await call(auth)
        except PlatformError as exc:
            if exc.status != 401 or force_refresh:
                raise
            auth = await self._platform_auth(account, force=True)
            return await call(auth)

    # ── 刷新 / 探活 ───────────────────────────────────────
    async def refresh_account(self, account_id: str, *,
                              force: bool = False) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        llm_token = self._credential(account)
        platform_token = self._platform_token_of(account)
        if not llm_token and not platform_token:
            raise PlatformError('QuWork 账号缺少凭据', status=401,
                                code='login_expired')
        timeout = runtime_settings.credits_timeout(self.name)
        proxy = self._proxy_for(account)
        patch: dict[str, Any] = {'refreshedAt': store.iso_from_epoch(time.time())}
        invalid = False

        if llm_token:
            try:
                await client.fetch_models({'llmToken': llm_token},
                                          proxy=proxy, timeout=timeout)
            except PlatformError as exc:
                if exc.status == 401:
                    invalid = True
                    patch['loginState'] = '登录已失效'
                    patch['lastRefreshError'] = exc.message[:200]
            else:
                patch['loginState'] = '正常'
                patch['lastRefreshError'] = ''

        if platform_token and not invalid:
            try:
                auth = await self._platform_auth(account, force=force)
                data = await client.fetch_self(auth, proxy=proxy, timeout=timeout)
            except PlatformError as exc:
                patch['platformState'] = ('expired' if exc.status == 401
                                          else 'error')
                patch['platformError'] = exc.message[:200]
            else:
                patch['platformState'] = 'ok'
                patch['platformError'] = ''
                who = data.get('user') if isinstance(data.get('user'), dict) else data
                phone = str(who.get('phone') or who.get('mobile') or '')
                if phone and not str(account.get('phone') or ''):
                    patch['phone'] = phone
                nickname = str(who.get('nickname') or who.get('name')
                               or who.get('username') or '')
                if nickname and not str(account.get('nickname') or ''):
                    patch['nickname'] = nickname
                total = client.entitlement_of(data).get('total')
                if total is not None:
                    patch['points'] = float(total)
                    patch['pointsAt'] = int(time.time())
                # 续期成功的新 token / 有效期已由 `_platform_auth` 落盘，这里
                # 不再重复写（否则会把刚续到的值覆盖成旧值）。

        saved = store.patch_account(uid, patch)
        if invalid:
            raise PlatformError(patch.get('lastRefreshError') or 'QuWork 凭据已失效',
                                status=401, code='login_expired')
        return store.public_account(saved)

    # ── 签到 ──────────────────────────────────────────────
    async def checkin(self, account_id: str) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        if not self._platform_token_of(account):
            raise PlatformError(
                '该账号没有平台 token（只能调模型），无法签到。'
                '请在导入时补上平台 token', status=400,
                code='no_platform_token')
        timeout = runtime_settings.credits_timeout(self.name)
        proxy = self._proxy_for(account)

        async def _status(auth: dict) -> dict:
            return await client.daily_status(auth, proxy=proxy, timeout=timeout)

        before = await self._call_platform(account, _status)
        can_claim = before.get('can_claim') is True
        claimed_before = before.get('claimed') is True
        points = before.get('points')
        days = before.get('consecutive_days')

        if not can_claim:
            message = '今日已签到' if claimed_before else (
                str(before.get('message') or '').strip() or '当前没有可领取的奖励')
            self._write_checkin(uid, ok=claimed_before, reward=0,
                                message=message)
            return {
                'ok': claimed_before, 'checked_in': claimed_before,
                'already': claimed_before, 'earned_credit': 0, 'reward': 0,
                'message': message, 'uid': uid, 'realm': store.STORE.realm,
                'consecutive_days': int(days or 0),
            }

        async def _claim(auth: dict) -> dict:
            return await client.daily_claim(auth, proxy=proxy, timeout=timeout)

        try:
            result = await self._call_platform(account, _claim)
        except PlatformError as exc:
            # 「领取被拒」通常意味着风控 / 需要绑微信；如实报，不伪造成功。
            message = exc.message or '签到领取被拒'
            self._write_checkin(uid, ok=False, reward=0, message=message)
            raise PlatformError(message, status=exc.status, code=exc.code,
                               payload=exc.payload) from exc

        granted = int(float(result.get('points') or result.get('granted') or 0))
        days = int(float(result.get('consecutive_days') or days or 0))

        # 回读确认：claim 只回 granted/points/consecutive_days，不返回
        # next_refresh_at；「返回成功但没到账」只能靠再查一次 status 发现。
        confirmed = claimed_before
        after: dict = {}
        try:
            after = await self._call_platform(account, _status)
        except PlatformError:
            after = {}
        if after:
            confirmed = after.get('claimed') is True

        if not confirmed:
            message = '领取请求已提交，但回读状态仍未标记为已签到'
            self._write_checkin(uid, ok=False, reward=0, message=message)
            return {
                'ok': False, 'checked_in': False, 'already': False,
                'earned_credit': 0, 'reward': 0, 'message': message,
                'uid': uid, 'realm': store.STORE.realm,
                'consecutive_days': days, 'granted': granted,
            }

        message = '签到成功'
        if granted <= 0 and isinstance(points, (int, float)):
            message = '签到成功（本次未发放积分）'
        self._write_checkin(uid, ok=True, reward=granted, message=message)
        return {
            'ok': True, 'checked_in': True, 'already': granted <= 0,
            'earned_credit': granted, 'reward': granted, 'message': message,
            'uid': uid, 'realm': store.STORE.realm,
            'consecutive_days': days,
            'next_refresh_at': int(float(after.get('next_refresh_at') or 0) or 0),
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
        if not self._platform_token_of(account):
            raise PlatformError(
                '该账号没有平台 token（只能调模型），无法查询积分',
                status=400, code='no_platform_token')
        cached = self._credits.get(uid)
        if cached and cached[0] > time.time():
            return cached[1]
        timeout = runtime_settings.credits_timeout(self.name)
        proxy = self._proxy_for(account)

        async def _self(auth: dict) -> dict:
            return await client.fetch_self(auth, proxy=proxy, timeout=timeout)

        data = await self._call_platform(account, _self)
        ent = client.entitlement_of(data)
        total = float(ent.get('total') or 0.0)
        cstate = account.get('checkin')
        checked_in = (isinstance(cstate, dict)
                      and str(cstate.get('checked_day') or '') == _today())
        out = {
            'uid': uid,
            'realm': store.STORE.realm,
            'credits': int(round(total)),
            'remain': total,
            # 预付费钱包、没有总量：只给 balance 语义，不发 limit/used，
            # 避免被算成「已用 100% / 剩余 0%」。
            'limit': None,
            'used': None,
            'unit': 'credits',
            'expires': [],
            'next_expire_at': None,
            'checkin_credits': None,
            'checked_in': checked_in,
            'checkin_included': True,
            'source': 'quwork/points',
        }
        if ent.get('permanent') is not None or ent.get('limited') is not None:
            out['breakdown'] = {
                'permanent': ent.get('permanent'),
                'limited': ent.get('limited'),
            }
        if ent.get('subscription'):
            out['subscription'] = ent.get('subscription')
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
        if self._platform_token_of(account):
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
            # 只有模型凭据：能对话，但读不到积分（两个 token 用途分离）。
            out['entitlement'] = {
                'quota_known': False,
                'api_key': store.mask(self._credential(account)),
            }
            out['notes'] = ['该账号只配置了模型凭据（llmToken），读不到平台积分']
        return out

    # ── 网页登录（手机号 + 短信验证码）────────────────────
    def login_start(self, *, realm: str | None = None,
                    mode: str | None = None) -> dict:
        """发起登录。QuWork 没有扫码，`mode` 只为符合路由的统一签名。"""
        from . import login as loginmod  # noqa: PLC0415 —— login 反向依赖 adapter
        return loginmod.start(mode or 'sms')

    def login_poll(self, login_id: str) -> dict:
        from . import login as loginmod  # noqa: PLC0415
        return loginmod.poll(login_id)

    def login_cancel(self, login_id: str) -> bool:
        from . import login as loginmod  # noqa: PLC0415
        return loginmod.cancel(login_id)

    def login_send_code(self, login_id: str, phone: str) -> dict:
        from . import login as loginmod  # noqa: PLC0415
        return loginmod.send_code(login_id, phone)

    def login_submit_code(self, login_id: str, code: str) -> dict:
        from . import login as loginmod  # noqa: PLC0415
        return loginmod.submit_code(login_id, code)

    # ── 从本机客户端导入 ──────────────────────────────────
    def import_from_desktop(self, *, realm: str | None = None) -> dict:
        """一键导入本机 QuWork 桌面端已登录的会话（只读 sqlite / yaml）。"""
        from . import desktop  # noqa: PLC0415 —— 只被这条路径使用

        imported: list[dict] = []
        failed: list[dict] = []
        for account in desktop.read_accounts():
            try:
                imported.append(self.import_account(account))
            except (PlatformError, ValueError) as exc:
                failed.append({
                    'uid': str(account.get('phone')
                               or account.get('llmToken') or '')[:16],
                    'error': getattr(exc, 'message', str(exc)),
                })
        return {
            'platform': self.name,
            'sources': [str(item['path']) for item in desktop.storage_paths()],
            'imported': imported,
            'failed': failed,
        }

    def import_local_bundle(self, files: object) -> dict:
        """登录器「从本机导入」：解用户电脑上传的 sqlite + yaml 凭据。

        与 `import_from_desktop` 的区别只在**文件从哪来**：那条路径读的是
        token-farm 所在机器，这里读的是用户电脑（经登录器上传）。两个来源都是
        明文，客户端只负责按路径读成 base64，解析与字段提取在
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
                    'uid': str(account.get('phone')
                               or account.get('llmToken') or '')[:16],
                    'error': getattr(exc, 'message', str(exc)),
                })
        return {'platform': self.name, 'imported': imported, 'failed': failed}

    @staticmethod
    def local_import_spec() -> list[dict]:
        """manifest 里「从本机读哪些文件」的清单（客户端读、服务端解）。

        QuWork 桌面端的会话在明文 sqlite（`auth_session.session_json`），
        模型密钥还可能单独写在 DSH 运行时的 `.credentials.yaml`。两份都是明文，
        客户端只负责按路径读成 base64；`QUWORK_USER_DATA_DIR` /
        `QUWORK_DSH_HOME` 是官方的覆盖变量。
        """
        from . import desktop  # noqa: PLC0415

        base = f'%APPDATA%/{desktop.APP_DIR_NAME}'
        cred_rel = desktop.CREDENTIALS_REL.as_posix()
        return [
            {'name': desktop.DB_NAME, 'path': f'{base}/{desktop.DB_NAME}',
             'env': 'QUWORK_USER_DATA_DIR'},
            {'name': desktop.CREDENTIALS_REL.name,
             'path': f'~/{desktop.DSH_DIR_NAME}/{cred_rel}',
             'env': 'QUWORK_DSH_HOME',
             'subdir': desktop.CREDENTIALS_REL.parent.as_posix()},
        ]


adapter = QuWorkAdapter()