"""魔搭 ModelScope 平台适配器。

与其它原生平台同构：本文件只负责**策略**，协议在 `client.py`。

  · `realm_aware=True`：国内站（`modelscopecn/`）与国际站（`modelscopeai/`）
    是两套互相独立的账号体系，令牌不通用、域名不同；旧式 `modelscope/` 与
    `modelscopecom/` 继续兼容（区域只在能确定时使用）。
  · 账号按区域分池；模型目录按区域独立缓存，**只在本区换号拉目录**——跨区
    拿到的是另一份名单，混进来等于谎报可用模型。
  · 计费按**魔粒 / 次**：成功响应会把快照里已知的单次价格写进 `usage.credit`
    （网关按它记账）；快照里没有的模型不猜，留空。

## 区域不猜

区域**只**来自账号记录与模型前缀，绝不从模型名或令牌猜。把国内令牌发到
国际域只会得到 401，而 401 会让适配器把好号标成「登录失效」。

## 401 / 403 的语义

`Please bind your Alibaba Cloud account before use` 是**未绑定阿里云**，
不是令牌过期，更不该把账号标成失效；403 是风控，换号可能有效但不冻号；
404 多为模型 ID 写错（大小写 / 命名空间），直接如实返回。

## 签到

ModelScope 没有单独的签到接口：`GET /api/v1/users/login/info` 调用本身触发
当日发放（常见 `daily_active` 200 + `aliyun_bindlogin` 50 魔粒），重复调用
幂等。是否真的到账用 `/openapi/v1/magicubes/transactions` 的 `EARN` 行核对，
**不按登录接口 200 直接宣布成功**。
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, AsyncIterator, Callable

from ... import db
from ...services.session_affinity import affinity_key
from .. import settings as runtime_settings
from ..base import ChatContext, PlatformChat, PlatformError
from ..creditcooling import is_quota_failure, quota_cooling_reason
from ..gateway import GatewayAdapter
from ..keystore import WEIGHT_MAX, WEIGHT_MIN
from . import catalog, client, constants as C, store

#: 模型目录缓存按区域分开：两区名单不同，共用一份会让国际站显示国内的模型名
#: （发过去必然报错）。
SETTING_MODELS = 'platforms.modelscope.models.{realm}'
SETTING_MODELS_ATTEMPT = 'platforms.modelscope.models_attempt.{realm}'

# 魔粒不足（402）：等充值 / 次日发放，冻 10 分钟足够让批量任务改投。
CREDITS_COOLDOWN_SECONDS = 600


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


def _fmt_credit(value: object) -> str:
    number = _num(value)
    if number is None:
        return '0'
    return str(int(number)) if float(number).is_integer() else f'{number:g}'


def _account_weight(account: dict) -> float:
    value = _num(account.get('weight'))
    if value is None or value <= 0:
        return 1.0
    return min(WEIGHT_MAX, max(WEIGHT_MIN, value))


def _noop() -> None:
    """未占位时的空释放动作。"""


def _lease_releaser(limiter, lease) -> Callable[[], None]:
    released = False

    def release() -> None:
        nonlocal released
        if released:
            return
        released = True
        limiter.release(lease)

    return release


def _first_text(data: dict, keys: tuple[str, ...]) -> str:
    for key in keys:
        value = data.get(key)
        if value not in (None, ''):
            return str(value).strip()
    return ''


class ModelscopeAdapter(GatewayAdapter):
    name = 'modelscope'
    label = '魔搭 ModelScope'
    store = store.STORE
    client = client
    catalog = catalog
    C = C

    # 签到：登录接口调用即触发，账单核对到账。
    supports_checkin = True
    # 没有可自动化的网页登录；令牌要用户从 modelscope 网页自己复制。
    supports_web_login = False
    # 两种凭据二选一：`ms-...` 访问令牌，或网页 Cookie（自动换出 / 新建令牌）。
    supports_cookie_import = True
    supports_key_import = True
    import_fields = ('key', 'cookie')
    # 国内 / 国际两套账号体系。
    realm_aware = True
    homepage = C.SITES['cn']['homepage']
    homepage_intl = C.SITES['global']['homepage']

    # 余额单位：魔粒（按次扣费），不是美元。
    unit = 'credits'
    quota_cooldown = CREDITS_COOLDOWN_SECONDS

    def __init__(self) -> None:
        super().__init__()

    # ── 区域 / 前缀 ───────────────────────────────────────
    @staticmethod
    def _realm_of(account: dict) -> str:
        return store.normalize_realm(account.get('realm'))

    def model_prefix_for(self, realm: object = None) -> str:
        """`modelscopecn/` / `modelscopeai/`；未指定区域仍用旧式 `modelscope/`。"""
        if realm:
            region = store.normalize_realm(realm)
            suffix = C.REALM_PREFIX_SUFFIX.get(region)
            if suffix:
                return f'{self.name}{suffix}/'
        return self.model_prefix

    def realm_of_prefix(self, head: object) -> str | None:
        """平台名前缀 → 版本：`modelscopecn` → cn、`modelscopeai`/`modelscopecom`
        → global；旧式 `modelscope` 由注册表精确匹配，不在这里判区域。"""
        text = str(head or '').strip().lower()
        for realm, suffix in C.REALM_PREFIX_SUFFIX.items():
            if text == f'{self.name}{suffix}':
                return realm
        if text == f'{self.name}{C.LEGACY_GLOBAL_PREFIX_SUFFIX}':
            return 'global'
        return None

    # ── 凭据 ──────────────────────────────────────────────
    @staticmethod
    def _key_of(account: dict) -> str:
        """账号里的 `ms-...` 访问令牌（对话 / 模型目录用）。"""
        return store.normalize_key(account.get('apiKey'))

    @staticmethod
    def _cookie_of(account: dict) -> str:
        """账号里的网页 Cookie；历史脏数据（Cookie 存进 apiKey）也认。"""
        cookie = store.normalize_cookie(account.get('cookie'))
        if not cookie:
            cookie = store.normalize_cookie(account.get('apiKey'))
        return cookie

    def _web_credential(self, account: dict) -> str:
        """网页接口（签到 / 余额 / 账单）的凭据：令牌优先，其次网页 Cookie。"""
        return self._key_of(account) or self._cookie_of(account)

    def _auth(self, account: dict) -> dict:
        return {
            'key': self._key_of(account),
            'realm': self._realm_of(account),
        }

    def _credential(self, account: dict) -> str:
        """能不能参与调度：有令牌或有网页 Cookie（对话前会自动补令牌）。"""
        return self._web_credential(account)

    # ── 导入 ──────────────────────────────────────────────
    def import_account(self, payload: dict) -> dict:
        """导入一段 `ms-...` 访问令牌，或一整段网页 Cookie。

        Cookie 只给了网页登录态（没有 `ms-`）时，导入阶段就顺手换一把访问
        令牌（网页「访问令牌」清单里已有的优先，没有才新建）：对话要用 Bearer，
        Cookie 本身不能当 Bearer。换不到也不阻断导入——签到 / 余额仍可用，
        对话前与「刷新」时会再试。
        """
        if not isinstance(payload, dict):
            raise PlatformError('账号必须是 JSON 对象', status=400,
                                code='invalid_account')
        raw = payload.get('account') if isinstance(payload.get('account'), dict) \
            else payload

        realm = store.normalize_realm(
            _pick(raw, 'realm', 'site', 'region')
            or _pick(payload, 'realm', 'site', 'region'))
        # 同一个框里可能贴的是令牌，也可能是整段 Cookie（老前端只有一个文本域）；
        # 先按字段分别清洗，再对主凭据做一次分类兜底。
        key = store.normalize_key(_pick(
            raw, 'apiKey', 'api_key', 'key', 'token', 'access_token',
            'accessToken'))
        cookie = store.normalize_cookie(_pick(
            raw, 'cookie', 'cookies', 'session', 'm_session_id', 'session_id'))
        if not key:
            key, fallback_cookie = store.split_credential(_pick(
                raw, 'apiKey', 'api_key', 'key', 'token', 'access_token',
                'accessToken', 'cookie', 'cookies', 'session',
                'm_session_id', 'session_id'))
            cookie = cookie or fallback_cookie
        if not key and not cookie:
            raise PlatformError(
                '需要提供魔搭（ModelScope）的 ms- 访问令牌，或网页 Cookie：'
                '令牌可在网页「访问令牌」里创建；Cookie 会自动换出 / 新建令牌',
                status=400, code='invalid_account')
        explicit_uid = _pick(raw, 'uid')
        try:
            prov = store.safe_id(explicit_uid) if explicit_uid \
                else self._resolve_uid(key, cookie, realm)
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account') from exc
        old = store.read_account(prov) or {}
        if old and store.normalize_realm(old.get('realm')) != realm:
            raise PlatformError('该账号已属于另一个站点，请按对应区域导入',
                                status=409, code='realm_mismatch')

        proxy = _pick(raw, 'proxy', 'egress') or str(old.get('proxy') or '')
        if not key and cookie:
            try:
                key = client.discover_key_sync(
                    realm, cookie,
                    proxy=self._proxy_for({'proxy': proxy}),
                    timeout=runtime_settings.credits_timeout(self.name))
            except PlatformError as exc:
                # 线路配置错误要如实报出来；其它失败（网络 / 上游拒绝）先按
                # 「只有网页 Cookie」落地，别让一次换号失败挡住导入。
                if exc.code == 'proxy_invalid':
                    raise
                key = ''
        try:
            uid = store.safe_id(explicit_uid) if explicit_uid \
                else self._resolve_uid(key, cookie, realm,
                                       preferred=prov)
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account') from exc
        if uid != prov:
            old = store.read_account(uid) or old
            if old and store.normalize_realm(old.get('realm')) != realm:
                raise PlatformError('该账号已属于另一个站点，请按对应区域导入',
                                    status=409, code='realm_mismatch')

        # 历史脏数据：网页 Cookie / 登录态被存进 `apiKey`。按清洗后的口径
        # 迁移，避免把它当 Bearer 再发出去换来一个假的 401。
        old_key = self._key_of(old)
        old_cookie = self._cookie_of(old)
        source = _pick(raw, 'source')
        if source not in ('manual', 'desktop', 'web'):
            source = str(old.get('source') or 'manual')
        account = {
            **old,
            'uid': uid,
            'realm': realm,
            'apiKey': key or old_key,
            'cookie': cookie or old_cookie,
            'name': _pick(raw, 'name') or str(old.get('name') or ''),
            'nickname': _pick(raw, 'nickname', 'displayName')
            or str(old.get('nickname') or ''),
            'email': _pick(raw, 'email') or str(old.get('email') or ''),
            'proxy': proxy,
            'source': source,
            'lastRefreshError': '',
            'loginState': '正常',
        }
        self._credits.pop(uid, None)
        return store.public_account(store.save_account(account))

    @staticmethod
    def _resolve_uid(key: str, cookie: str, realm: str, *,
                     preferred: str = '') -> str:
        """同一凭据再次导入 → 同一条记录。

        先按访问令牌、再按网页 Cookie 匹配**本区**已有账号；都没匹配上时用
        区域 + 凭据派生，Cookie 导入的账号在换出令牌后仍保留原 uid。
        """
        region = store.normalize_realm(realm)
        for account in store.list_accounts():
            existing = str(account.get('uid') or '')
            if not existing:
                continue
            if store.normalize_realm(account.get('realm')) != region:
                continue
            if key and store.normalize_key(account.get('apiKey')) == key:
                return existing
            cookie_of = store.normalize_cookie(account.get('cookie')) \
                or store.normalize_cookie(account.get('apiKey'))
            if cookie and cookie_of == cookie:
                return existing
        return preferred or store.derive_uid(region, key or cookie)

    def delete_account(self, account_id: str) -> bool:
        self._credits.pop(str(account_id or ''), None)
        return store.delete_account(account_id)

    # ── 刷新 / 探活 ───────────────────────────────────────
    async def refresh_account(self, account_id: str, *,
                              force: bool = False) -> dict:
        """探活一次（目录接口），顺手从网页 Cookie 补出 / 修复访问令牌。

        令牌是静态的，没有轮换，所以「刷新」= 验证它还能用。只有网页 Cookie
        的账号会用 Cookie 列出网页令牌清单（已有的优先，没有就新建一把）——
        这正是导入后「自动获取 key」的重试入口。
        """
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        realm = self._realm_of(account)
        key = self._key_of(account)
        cookie = self._cookie_of(account)
        if not key and not cookie:
            raise PlatformError('魔搭账号缺少 ms- 令牌或网页 Cookie', status=401,
                                code='login_expired')
        proxy = self._proxy_for(account)
        timeout = runtime_settings.credits_timeout(self.name)
        patch: dict[str, Any] = {
            'refreshedAt': store.iso_from_epoch(time.time()),
            'realm': realm,
        }
        # 只有网页 Cookie（或旧令牌已失效）时，先换一把能用的令牌。
        if not key and cookie:
            discovered = await client.discover_key(realm, cookie, proxy=proxy,
                                                   timeout=timeout)
            if discovered:
                key = discovered
                patch['apiKey'] = discovered

        key_invalid = False
        if key:
            try:
                await client.fetch_models(
                    {'key': key, 'realm': realm}, proxy=proxy, timeout=timeout)
            except PlatformError as exc:
                if exc.code == 'aliyun_unbound':
                    # 令牌本身有效，只是没绑阿里云；别把账号标成失效。
                    patch.update({'loginState': '正常',
                                  'lastRefreshError': exc.message[:200]})
                    store.patch_account(uid, patch)
                    raise
                if exc.status != 401:
                    store.patch_account(uid, {
                        'lastRefreshError': exc.message[:200]})
                    raise
                key_invalid = True
                if cookie:
                    # 旧令牌失效，但网页会话还在：现场再换一把。换到了就继续
                    # 用新令牌验证；换不到就把失效的旧值清掉，让对话前自动补。
                    rediscovered = await client.discover_key(
                        realm, cookie, proxy=proxy, timeout=timeout)
                    if rediscovered and rediscovered != key:
                        key = rediscovered
                        patch['apiKey'] = rediscovered
                        key_invalid = False
                        try:
                            await client.fetch_models(
                                {'key': rediscovered, 'realm': realm},
                                proxy=proxy, timeout=timeout)
                        except PlatformError as exc2:
                            if exc2.status == 401 \
                                    and exc2.code != 'aliyun_unbound':
                                key_invalid = True
                                patch['apiKey'] = ''
                    else:
                        patch['apiKey'] = ''
                else:
                    self._mark_expired(uid, exc.message)
                    raise
            else:
                patch.update({'loginState': '正常', 'lastRefreshError': ''})

        cookie_invalid = False
        expired_message = ''
        if cookie:
            try:
                info = await client.session_info(realm, cookie, proxy=proxy,
                                                 timeout=timeout)
            except PlatformError as exc:
                cookie_invalid = exc.status == 401
                if cookie_invalid:
                    expired_message = exc.message
                    # 会话已失效：清掉，别让每次刷新都拿它再试；有令牌就继续用。
                    patch['cookie'] = ''
            else:
                nickname = _first_text(info, ('NickName', 'nickname', 'Name',
                                              'name', 'username', 'Username'))
                if nickname:
                    patch['nickname'] = nickname
                email = _first_text(info, ('Email', 'email'))
                if email:
                    patch['email'] = email

        key_ok = bool(key) and not key_invalid
        if key_ok:
            try:
                info = await client.user_info(realm, key, proxy=proxy,
                                              timeout=timeout)
            except PlatformError:
                info = {}
            if info:
                nickname = _first_text(info, ('NickName', 'nickname', 'Name',
                                              'name', 'username', 'Username'))
                if nickname:
                    patch['nickname'] = nickname
                email = _first_text(info, ('Email', 'email'))
                if email:
                    patch['email'] = email

        cookie_ok = bool(cookie) and not cookie_invalid
        self._credits.pop(uid, None)
        if not key_ok and not cookie_ok:
            reason = expired_message or '魔搭凭据已失效'
            patch.update({'loginState': '登录已失效',
                          'lastRefreshError': reason[:200]})
            store.patch_account(uid, patch)
            raise PlatformError(reason, status=401, code='login_expired')
        patch.setdefault('loginState', '正常')
        patch.setdefault('lastRefreshError', '')
        saved = store.patch_account(uid, patch)
        return store.public_account(saved)

    # ── 签到 ──────────────────────────────────────────────
    async def checkin(self, account_id: str) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        realm = self._realm_of(account)
        token = self._web_credential(account)
        if not token:
            raise PlatformError('该账号缺少 ms- 令牌或网页 Cookie，无法签到',
                                status=400, code='invalid_account')
        proxy = self._proxy_for(account)
        timeout = runtime_settings.credits_timeout(self.name)
        day = store.today()

        # ① 先看账单：今天已经发过就不再调登录接口，避免把「已领取」记成新收入。
        before = await self._earnings_or_none(realm, token, day, proxy=proxy,
                                              timeout=timeout)
        if before and before.get('found'):
            balance = await self._balance_or_none(realm, token, proxy=proxy,
                                                  timeout=timeout)
            message = '今日已签到'
            if before.get('credit'):
                message += f'，已领取 {_fmt_credit(before["credit"])} 魔粒'
            self._write_checkin(uid, ok=True, reward=0, message=message)
            return self._checkin_result(
                uid, realm, ok=True, already=True, earned=0,
                message=message, credits=balance)

        # ② 登录接口调用即触发当日发放（幂等）。
        try:
            identity = await client.login_info(realm, token, proxy=proxy,
                                               timeout=timeout)
        except PlatformError as exc:
            if exc.status == 401:
                self._mark_expired(uid, exc.message)
            raise

        nickname = _first_text(identity, ('NickName', 'nickname', 'Name',
                                          'name', 'username', 'Username',
                                          'HavanaId'))
        patch: dict[str, Any] = {'loginState': '正常'}
        if nickname:
            patch['nickname'] = nickname

        # ③ 用账单核对实际到账；一次没查到就稍等再查一遍（发放有延迟）。
        after = await self._earnings_or_none(realm, token, day, proxy=proxy,
                                             timeout=timeout)
        if after is not None and not after.get('found'):
            await asyncio.sleep(C.CHECKIN_VERIFY_DELAY)
            after = await self._earnings_or_none(realm, token, day, proxy=proxy,
                                                 timeout=timeout)
        balance = await self._balance_or_none(realm, token, proxy=proxy,
                                              timeout=timeout)
        if after and after.get('found'):
            earned = int(round(_num(after.get('credit')) or 0))
            message = '签到成功'
            if earned:
                message += f'，到账 {_fmt_credit(earned)} 魔粒'
                titles = after.get('titles') or []
                if titles:
                    message += f'（{" + ".join(titles[:3])}）'
            ok = True
        else:
            earned = 0
            # 登录接口返回成功 ≠ 已发放：账单没查到就如实报「未能确认」，
            # 不能写成功记录、更不能把没到账的奖励记成收入。
            message = ('登录已触达，但今日账单里没有查到魔粒发放记录'
                       '（账号可能不在活动范围，或账单延迟）')
            ok = False

        self._write_checkin(uid, ok=ok, reward=earned, message=message)
        store.patch_account(uid, patch)
        return self._checkin_result(
            uid, realm, ok=ok, already=False, earned=earned,
            message=message, credits=balance)

    async def _earnings_or_none(self, realm: str, token: str, day: str, *,
                                proxy: str | None, timeout: float) -> dict | None:
        """读今日签到到账；任何失败退化为 None，由 login_info 判定令牌是否有效。

        返回 None 表示「没核对上」，调用方据此如实说「未查到」，不能当成
        成功，也不能把账号标成失效——国际站没有账单回读，或接口偶尔抖动，
        都不说明令牌坏了。
        """
        try:
            return await client.daily_earnings(realm, token, day, proxy=proxy,
                                              timeout=timeout)
        except PlatformError:
            return None

    @staticmethod
    def _checkin_result(uid: str, realm: str, *, ok: bool, already: bool,
                        earned: int, message: str,
                        credits: dict | None) -> dict:
        available = _num((credits or {}).get('available'))
        return {
            'ok': ok,
            'checked_in': ok,
            'already': already,
            'credits': int(round(available)) if available is not None else 0,
            'earned_credit': earned,
            'reward': earned,
            'message': message,
            'uid': uid,
            'realm': realm,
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
    async def _balance_or_none(self, realm: str, token: str, *,
                               proxy: str | None,
                               timeout: float) -> dict | None:
        try:
            return await client.balance(realm, token, proxy=proxy,
                                        timeout=timeout)
        except PlatformError:
            return None

    async def credits(self, account_id: str) -> dict:
        """魔粒余额快照（默认 60 秒缓存，`platforms.modelscope.credits_ttl`）。"""
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        cached = self._credits.get(uid)
        if cached and cached[0] > time.time():
            return cached[1]
        realm = self._realm_of(account)
        token = self._web_credential(account)
        if not token:
            raise PlatformError('该账号缺少 ms- 令牌或网页 Cookie，无法查询积分',
                                status=400, code='invalid_account')
        proxy = self._proxy_for(account)
        timeout = runtime_settings.credits_timeout(self.name)
        data = await client.balance(realm, token, proxy=proxy, timeout=timeout)

        usage_today = None
        try:
            limits = await client.rate_limit(realm, token, proxy=proxy,
                                             timeout=timeout)
            usage_today = _num(limits.get('currentUsagePerDay'))
        except PlatformError:
            usage_today = None

        stored = account.get('checkin') if isinstance(
            account.get('checkin'), dict) else {}
        checked_in = (str(stored.get('checked_day') or '') == store.today()
                      and str(stored.get('last_result') or '')
                      in ('ok', 'already'))
        available = data.get('available')
        out = {
            'uid': uid,
            'realm': realm,
            'credits': int(round(available)) if available is not None else 0,
            'remain': available,
            'limit': data.get('total'),
            'used': None,
            'unit': 'credits',
            'expires': [],
            'next_expire_at': None,
            'checkin_credits': None,
            'checked_in': checked_in,
            'checkin_included': True,
            'frozen': data.get('frozen'),
            'usage_today': usage_today,
            'source': 'modelscope/openapi/v1/magicubes/balance',
        }
        self._credits[uid] = (
            time.time() + runtime_settings.credits_ttl(self.name), out)
        try:
            store.patch_account(uid, {
                'balance': {
                    'state': 'ok',
                    'at': int(time.time()),
                    'message': '',
                    'available': available,
                    'total': data.get('total'),
                },
            })
        except (FileNotFoundError, ValueError, OSError):
            pass
        return out

    async def usage(self, account_id: str) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        realm = self._realm_of(account)
        out: dict[str, Any] = {
            'uid': uid,
            'realm': realm,
            'session_usage': None,
            'entitlement': None,
            'errors': [],
        }
        try:
            snap = await self.credits(account_id)
        except PlatformError as exc:
            out['errors'].append({'endpoint': 'magicubes/balance',
                                  'code': exc.code, 'message': exc.message})
            return out
        out['session_usage'] = {
            'available': snap.get('remain'),
            'total': snap.get('limit'),
            'used_today': snap.get('usage_today'),
            'at': int(time.time()),
        }
        out['entitlement'] = {'quota_known': True,
                              'remaining': snap.get('remain')}
        return out

    # ── 模型目录 ──────────────────────────────────────────
    @staticmethod
    def _models_key(realm: str) -> str:
        return SETTING_MODELS.format(realm=store.normalize_realm(realm))

    @staticmethod
    def _attempt_key(realm: str) -> str:
        return SETTING_MODELS_ATTEMPT.format(
            realm=store.normalize_realm(realm))

    def _cached_models(self, realm: str) -> list[dict] | None:
        try:
            cached = db.get_setting(self._models_key(realm), None)
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(cached, dict):
            return None
        if float(cached.get('fetched_at') or 0) \
                + runtime_settings.catalog_ttl(self.name) < time.time():
            return None
        models = catalog.normalize(cached.get('models'), realm=realm)
        return models or None

    def _stored_models(self, realm: str) -> list[dict] | None:
        """缓存目录（过期也算）：给本地模型校验 / 选号偏好用。"""
        try:
            cached = db.get_setting(self._models_key(realm), None)
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(cached, dict):
            return None
        return catalog.normalize(cached.get('models'), realm=realm) or None

    def _save_models(self, realm: str, models: list[dict]) -> None:
        try:
            db.set_setting(self._models_key(realm),
                           {'fetched_at': int(time.time()), 'models': models})
        except Exception:  # noqa: BLE001 —— 缓存写不进去不影响本次返回
            pass

    def _implicit_live_allowed(self, realm: str) -> bool:
        try:
            last = float(db.get_setting(self._attempt_key(realm), 0) or 0)
        except Exception:  # noqa: BLE001
            return False
        return time.time() - last > runtime_settings.catalog_retry_ttl(
            self.name)

    def _note_implicit_attempt(self, realm: str) -> None:
        try:
            db.set_setting(self._attempt_key(realm), int(time.time()))
        except Exception:  # noqa: BLE001
            pass

    async def _live_models(self, realm: str, *,
                           timeout: float) -> list[dict]:
        """用一个**本区**账号拉一次上游目录；失败就换下一个。

        只在本区换号：跨区拿到的是另一份名单，混进来等于谎报可用模型。
        """
        for account in store.list_accounts():
            if self._realm_of(account) != realm:
                continue
            if store.is_disabled(account):
                continue
            if not self._key_of(account):
                continue
            try:
                models = await client.fetch_models(
                    self._auth(account), proxy=self._proxy_for(account),
                    timeout=timeout)
            except PlatformError:
                continue
            if models:
                return models
        return []

    async def list_models(self, *, refresh: bool = False) -> list[dict]:
        """两个区域的目录各拉各的，最后合并成一份带区域前缀的清单。"""
        out: list[dict] = []
        for realm in C.REALMS:
            models = None if refresh else self._cached_models(realm)
            if models is None and (refresh or self._implicit_live_allowed(realm)):
                live = await self._live_models(
                    realm,
                    timeout=45 if refresh
                    else runtime_settings.catalog_timeout(self.name))
                self._note_implicit_attempt(realm)
                if live:
                    models = catalog.normalize(live, realm=realm)
                    self._save_models(realm, models)
            if not models:
                # 拉不到上游时优先沿用过期的缓存目录，最后才退回内置快照。
                models = self._stored_models(realm) or catalog.default_models(realm)
            for raw in models:
                if raw.get('id'):
                    out.append(self._public_model(raw, realm))
        self._model_meta = {
            str(m.get('model_name') or '').strip().lower(): m for m in out
            if m.get('model_name')}
        return out

    def _public_model(self, raw: dict, realm: str) -> dict:
        model_id = str(raw.get('id') or '')
        modalities = [str(item) for item in raw.get('modalities') or []
                      if str(item or '').strip()]
        if not modalities:
            modalities = ['text']
        efforts = [str(item) for item in raw.get('reasoning_efforts') or []
                   if str(item or '').strip()]
        rate = _num(raw.get('rate'))
        return {
            'id': self.public_model_id(model_id, realm),
            'object': 'model',
            'created': 0,
            'owned_by': self.name,
            'name': str(raw.get('name') or model_id),
            'platform': self.name,
            'realm': realm,
            'context_window': int(_num(raw.get('context_length')) or 0),
            'max_tokens': int(_num(raw.get('max_tokens')) or 0),
            'supports_reasoning': bool(raw.get('reasoning')),
            'reasoning_efforts': efforts,
            'modalities': {'input': modalities},
            'model_name': model_id,
            'tool_call': True,
            'attachment': 'image' in modalities,
            'credit_ratio': None,
            # 魔搭按次扣魔粒；`credit_ratio` 在上游是「消耗倍率」，口径不同，
            # 不混用。单次价格放独立字段，界面不展示时也不影响。
            'credit_per_call': rate,
            'free': False,
            'description': '',
        }

    def cached_model_ids(self) -> set[str] | None:
        """已缓存（或内置快照）的对外模型 id；只读不联网。"""
        out: set[str] = set()
        for realm in C.REALMS:
            models = self._stored_models(realm) or catalog.default_models(realm)
            for raw in models:
                model_id = str(raw.get('id') or '')
                if model_id:
                    out.add(self.public_model_id(model_id, realm))
        return out or None

    # ── 选号 ──────────────────────────────────────────────
    def _realm_knows_model(self, realm: str, model: str) -> bool:
        text = str(model or '').strip().lower()
        if not text:
            return False
        models = self._stored_models(realm) or catalog.default_models(realm)
        return any(str(raw.get('id') or '').lower() == text for raw in models)

    @staticmethod
    def _weighted_order(accounts: list[dict],
                        last_used: dict[str, float],
                        swrr: dict[str, float]) -> list[dict]:
        def uid_of(account: dict) -> str:
            return str(account.get('uid') or '')

        total = sum(_account_weight(a) for a in accounts)
        first = max(accounts, key=lambda a: (
            swrr.get(uid_of(a), 0.0) + _account_weight(a)))
        first_uid = uid_of(first)
        swrr[first_uid] = (swrr.get(first_uid, 0.0)
                           + _account_weight(first) - total)
        rest = [a for a in accounts if a is not first]
        rest.sort(key=lambda a: (-_account_weight(a),
                                 last_used.get(uid_of(a), 0.0)))
        return [first, *rest]

    def _candidates(self, realm: str | None = None,
                    affinity: str | None = None,
                    model: str = '') -> list[dict]:
        wanted = store.normalize_realm(realm) if realm else None
        accounts = [a for a in store.list_accounts()
                    if str(a.get('uid') or '').strip()
                    and self._credential(a)
                    and not store.is_disabled(a)
                    and not store.is_checkin_only(a)
                    and not store.is_cooling(a)
                    and (wanted is None or self._realm_of(a) == wanted)]
        if not accounts:
            return []

        def uid_of(account: dict) -> str:
            return str(account.get('uid') or '')

        if affinity:
            bound_uid = self._affinity.get(affinity)
            if bound_uid:
                bound = next((a for a in accounts if uid_of(a) == bound_uid),
                             None)
                if bound is not None:
                    rest = [a for a in accounts if a is not bound]
                    rest.sort(key=lambda a: (-_account_weight(a),
                                             self._last_used.get(uid_of(a), 0.0)))
                    return [bound, *rest]
                self._affinity.unbind(affinity)

        # 没指定版本时：先选「本区目录里有这个模型」的账号，再按权重轮转。
        # 两区都认识或都不认识时退回纯权重，与单区平台一致。
        groups: dict[int, list[dict]] = {}
        for account in accounts:
            rank = 0
            if wanted is None and model and not self._realm_knows_model(
                    self._realm_of(account), model):
                rank = 1
            groups.setdefault(rank, []).append(account)
        out: list[dict] = []
        for rank in sorted(groups):
            group = groups[rank]
            group.sort(key=lambda a: self._last_used.get(uid_of(a), 0.0))
            out.extend(self._weighted_order(group, self._last_used, self._swrr))
        if affinity and out:
            self._affinity.bind(affinity, uid_of(out[0]))
        return out

    def _cool_down(self, uid: str, exc: PlatformError) -> bool:
        """按失败分级处理；返回 True = 应换下一个账号。"""
        if exc.code in ('network_error',):
            return False
        quota = is_quota_failure(exc)
        if quota:
            seconds = self.quota_cooldown
        elif exc.status == 429:
            seconds = (exc.retry_after
                       or runtime_settings.cooldown_429(self.name) or 60)
        elif exc.status >= 500:
            seconds = runtime_settings.cooldown_5xx(self.name)
        elif exc.status == 403:
            # 风控：换号可能有效，但**不冻号**（令牌本身可能是好的）。
            return True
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
        return await self._chat_accounts(model, body, ctx)

    async def _chat_accounts(self, model: str, body: dict,
                             ctx: ChatContext | None = None) -> PlatformChat:
        runtime = runtime_settings.load(self.name)
        affinity = affinity_key(body) if runtime['session_affinity'] else ''
        if affinity:
            self._affinity.set_ttl(runtime['session_affinity_ttl'])

        realm_hint = str(getattr(ctx, 'realm', '') or '').strip() or None
        upstream = self.upstream_model(model)
        candidates = self._candidates(realm_hint, affinity, upstream)
        if not candidates:
            detail = (f'（{store.realm_label(realm_hint)}）'
                      if realm_hint else '')
            raise PlatformError(
                f'没有可用的 {self.label} 账号{detail}'
                '（请在面板导入 ms- 令牌或网页 Cookie）',
                status=503, code='no_account')

        last_error: PlatformError | None = None
        for account in candidates[:runtime['max_accounts_try']]:
            uid = str(account.get('uid') or '')
            realm = self._realm_of(account)
            wrapper_model = self.public_model_id(upstream, realm)
            lease = None
            release: Callable[[], None] = _noop
            try:
                proxy = self._proxy_for(account)
                lease = await self._limiter.acquire(uid)
                if lease is False:
                    lease = None
                    last_error = PlatformError(
                        f'{self.label} 账号并发已满（单账号上限 '
                        f'{self._limiter.limit()}）', status=429,
                        code='account_busy')
                    continue
                release = _lease_releaser(self._limiter, lease)
                result = await self._chat_once(
                    account, model, body, wrapper_model,
                    proxy=proxy, runtime=runtime)
            except PlatformError as exc:
                release()
                last_error = exc
                if affinity and (exc.status in (401, 403, 429)
                                 or exc.status >= 500):
                    self._affinity.unbind(affinity)
                if exc.code == 'aliyun_unbound':
                    # 账号没死，只是没绑阿里云：换号，但**不标过期**。
                    continue
                if exc.code == 'no_api_key':
                    # 只有网页 Cookie、这次没换出令牌：换下一个号，别标失效。
                    continue
                if exc.status == 401:
                    self._mark_expired(uid, exc.message)
                    continue
                if self._cool_down(uid, exc):
                    continue
                if exc.status == 403:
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
        raise last_error or PlatformError(f'{self.label} 账号均不可用',
                                          status=503, code='no_account')

    async def _ensure_key(self, account: dict, *, proxy: str | None,
                          timeout: float) -> str:
        """对话前确保有 `ms-...`：只有网页 Cookie 时现场换一把并落盘。

        导入与「刷新」已经会补；这里是兜底（导入时上游抖动 / 旧令牌被删）。
        """
        key = self._key_of(account)
        if key:
            return key
        cookie = self._cookie_of(account)
        if not cookie:
            return ''
        uid = str(account.get('uid') or '')
        discovered = await client.discover_key(
            self._realm_of(account), cookie, proxy=proxy, timeout=timeout)
        if discovered:
            try:
                store.patch_account(uid, {
                    'apiKey': discovered,
                    'loginState': '正常',
                    'lastRefreshError': '',
                })
            except (FileNotFoundError, ValueError, OSError):
                pass
        return discovered

    async def _chat_once(self, account: dict, model: str, body: dict,
                         wrapper_model: str, *, proxy: str | None,
                         runtime: dict) -> PlatformChat:
        uid = str(account.get('uid') or '')
        realm = self._realm_of(account)
        upstream = self.upstream_model(model)
        rate = catalog.rate_of(upstream, realm)
        payload = self.chat_body(model, body)
        key = await self._ensure_key(
            account, proxy=proxy,
            timeout=runtime_settings.credits_timeout(self.name))
        if not key:
            raise PlatformError(
                '该账号只有网页 Cookie，本次没能换出 ms- 访问令牌；'
                '请在面板点「刷新」重试，或重新导入一段 ms- 令牌',
                status=400, code='no_api_key')
        auth = {'key': key, 'realm': realm}

        if not payload.get('stream'):
            data = await client.chat(
                auth, payload, proxy=proxy,
                timeout=runtime['request_timeout'])
            usage = data.get('usage') if isinstance(data.get('usage'), dict) else {}
            if rate is not None:
                # 魔搭按次扣魔粒：上游 usage 里没有计费字段，用已知单价补上。
                usage['credit'] = rate
            return PlatformChat(payload=data, usage=usage, model=wrapper_model,
                                account_hint=uid, realm=realm)

        response = await client.open_chat(
            auth, payload, proxy=proxy,
            idle_timeout=runtime['idle_timeout'])
        usage: dict = {}
        chat = PlatformChat(usage=usage, model=wrapper_model,
                            account_hint=uid, realm=realm)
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
            saw_content = False
            saw_usage = False
            last_meta: dict[str, Any] = {}
            try:
                async for chunk in client.iter_chunks(response):
                    error = chunk.get('error')
                    if error:
                        if isinstance(error, dict):
                            said = str(error.get('message') or error.get('msg')
                                        or '').strip()
                        else:
                            said = str(error).strip()
                        raise PlatformError(
                            f'魔搭流式返回错误：{said or "上游错误"}',
                            status=502, code='upstream_error', payload=error)
                    for key in ('id', 'created', 'model'):
                        if chunk.get(key) is not None:
                            last_meta[key] = chunk[key]
                    data = chunk.get('usage')
                    if isinstance(data, dict):
                        saw_usage = True
                        usage.update(data)
                        if rate is not None:
                            data['credit'] = rate
                            usage['credit'] = rate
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
                if rate is not None:
                    usage['credit'] = rate
                if not saw_content:
                    raise PlatformError('魔搭没有返回内容', status=502,
                                        code='empty_response')
                if rate is not None and not saw_usage:
                    # 上游没回 usage 帧时补一帧 OpenAI 形状的末帧，让客户端也能
                    # 看到本次按次扣费；网关记账读的是 outcome.usage，同样不丢。
                    yield {
                        'id': str(last_meta.get('id') or 'modelscope-usage'),
                        'object': 'chat.completion.chunk',
                        'created': last_meta.get('created') or int(time.time()),
                        'model': last_meta.get('model') or wrapper_model,
                        'choices': [],
                        'usage': {'credit': rate},
                    }
            finally:
                await _close()

        chat.stream = relay()
        # 网关还没开始迭代就收尾（客户端提前断开 / 上层报错）也要释放上游。
        chat.closer = _close
        return chat


adapter = ModelscopeAdapter()
