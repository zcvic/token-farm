"""Discovery（Intern TokenPlan / 书生·端砚）平台适配器。

与 Loomy / DuMate 同构：本文件只负责**策略**，协议在 `client.py`。

  · 选号（权重 SWRR + LRU + 会话粘性）与单账号并发闸门；
  · API Key 的探活（上游没有余额接口，只能问「还能不能调」）；
  · 控制台 Token 的墨点余额 / 免费墨点签到；
  · 模型目录缓存（在线 → 内置快照）；
  · 流式（原始字节透传）/ 非流式两条出口的最后一步。

Discovery 是**单区域**平台（`realm_aware=False`），账号与模型统一 `realm='cn'`。

账号可以持有两种互相独立的凭据：

  · **API Key**（约 6 个月有效）：对话 / 模型目录。没有 refresh token，
    `refresh_account` 做的是「拿 Key 探一次活」；
  · **控制台 Token**（`uaa-token` cookie 的值）：墨点余额与免费墨点签到。
    它也不是 OAuth token，过期后要重新登录控制台再粘一次。

只绑了控制台 Token 的账号不参与对话选号（选号要求 `apiKey`），但照常签到。

## 关于 `force-model`

参考实现有一个 `force-model` 开关：因为上游只暴露一个聚合模型，它把请求里的
`model` 一律改写成配置值。这里**不做**这件事——静默改写会让「我要的是 A，
回来的是 B」变得无法解释。适配器只做两件事：空模型名补成 `auto`；目录里的
名字原样透传。真要固定模型，在客户端写 `discovery/auto` 即可。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, AsyncIterator, Callable

from ... import db
from ...services.session_affinity import SessionAffinity, affinity_key
from .. import settings as runtime_settings
from ..base import ChatContext, PlatformAdapter, PlatformChat, PlatformError
from ..creditcooling import is_quota_failure, quota_cooling_reason
from ..limiter import AccountLimiter
from . import catalog, client, constants as C, store

logger = logging.getLogger('workbuddy.platforms.discovery')

SETTING_MODELS = 'platforms.discovery.models'
SETTING_MODELS_ATTEMPT = 'platforms.discovery.models_attempt'

# 额度耗尽（402）的冷却时长。额度是按账户算的，同一账户下的其它 Key 也一样
# 耗尽；冻 1 小时足够让批量任务改投别的账户，也不至于把「明天恢复」的号冻死。
QUOTA_COOLDOWN_SECONDS = 3600

# Cluster TPM 429 是**账户级**上限：同一账户下的 Key 共享同一个 ceiling，
# 换号逃不掉。等窗口（上游约 1 分钟）比把整池挨个冻一遍便宜；一次请求最多
# 等两轮、每轮不超过 15 秒，避免客户端被挂死。
CLUSTER_WAIT_LIMIT = 2
CLUSTER_WAIT_MAX_SECONDS = 15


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


def _error_message(error: object) -> str:
    if isinstance(error, dict):
        for key in ('message', 'msg', 'desc'):
            value = error.get(key)
            if value:
                return str(value)
        return '上游返回错误'
    return str(error or '上游返回错误')


def _scan_sse(pending: bytes, usage: dict) -> tuple[bytes, bool, str]:
    """扫描 SSE 字节片段：填 `usage`、判断是否见到正文、抓流内错误。

    返回 `(未处理完的残留字节, 本次是否见到正文 delta, 错误文案)`。
    **只读**：本层不参与转发，字节原样透传。
    """
    saw_content = False
    error = ''
    while b'\n' in pending:
        line, pending = pending.split(b'\n', 1)
        text = line.strip()
        if not text.startswith(b'data:'):
            continue
        payload = text[5:].strip()
        if not payload or payload == b'[DONE]':
            continue
        try:
            obj = json.loads(payload.decode('utf-8', 'replace'))
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        data = obj.get('usage')
        if isinstance(data, dict):
            usage.update(data)
        if obj.get('error'):
            error = _error_message(obj.get('error'))
        choices = obj.get('choices')
        if isinstance(choices, list):
            for choice in choices:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get('delta')
                if not isinstance(delta, dict):
                    delta = choice.get('message') if isinstance(
                        choice.get('message'), dict) else {}
                if delta.get('content') or delta.get('reasoning_content'):
                    saw_content = True
    return pending, saw_content, error


class DiscoveryAdapter(PlatformAdapter):
    name = 'discovery'
    label = 'Discovery（Intern TokenPlan / 书生·端砚）'
    # 签到走控制台 Token 的免费墨点领取；只有 API Key 的账号跳过（见
    # `checkin_eligible`）。
    supports_checkin = True
    # 网页登录：打开控制台登录页 → 自动读取本机浏览器 Cookie → 校验会话并
    # 创建 / 复用 API Key。读不到本机 Cookie 时可粘贴，因此也支持远程部署。
    supports_web_login = True
    # API Key 与控制台 Token 是两种独立凭据：导入弹窗分两个输入框。
    import_fields = ('key', 'cookie')
    # 单区域平台。
    realm_aware = False
    homepage = 'https://discovery.intern-ai.org.cn'

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}
        self._checkin_locks: dict[str, asyncio.Lock] = {}
        self._last_used: dict[str, float] = {}
        # uid -> (过期时刻, 探针结果)：探活结果只缓存在内存，落盘的是摘要。
        self._probes: dict[str, tuple[float, dict]] = {}
        # uid -> (过期时刻, 墨点快照)：与 Trae 的 60 秒缓存同一口径。
        self._credits: dict[str, tuple[float, dict]] = {}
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
    def _key_of(account: dict) -> str:
        return str(account.get('apiKey') or '').strip()

    @staticmethod
    def _token_of(account: dict) -> str:
        return str(account.get('uaaToken') or '').strip()

    def checkin_eligible(self, account: dict) -> bool:
        """只有绑了控制台 Token 的账号才有签到可做。

        批量签到传进来的是 `public_account`（已脱敏，没有 `uaaToken` 明文），
        所以既要认明文，也要认 `has_console_token`。纯 API Key 账号据此跳过：
        把「这个号没绑 token」记成失败会让每日任务天天报错，而它本来就不该参与。
        """
        if self._token_of(account):
            return True
        return account.get('has_console_token') is True

    def _checkin_lock(self, uid: str) -> asyncio.Lock:
        lock = self._checkin_locks.get(uid)
        if lock is None:
            lock = self._checkin_locks[uid] = asyncio.Lock()
        return lock

    # ── 账号 ──────────────────────────────────────────────
    def list_accounts(self) -> list[dict]:
        return [store.public_account(a) for a in store.list_accounts()]

    def export_accounts(self) -> list[dict]:
        """导出含明文凭据的账号，仅供管理员导出接口调用。"""
        return store.list_accounts()

    def import_account(self, payload: dict) -> dict:
        """导入账号：粘贴 API Key、控制台 Token，或两者一起。

        接受 `{account: {...}}` 与扁平对象两种形状：

          · `api_key` / `apiKey` / `key` / `token` / `secret` → API Key；
          · `uaa_token` / `uaaToken` / `console_token` / `consoleToken` /
            `cookie` → 控制台 Token（整段 Cookie 也行，只取 `uaa-token`）。

        两种凭据可以只给一种：只有控制台 Token 的账号照常签到，只是不参与
        对话。导入阶段**不联网**，探活 / 会话校验在 `refresh_account` 或第一
        次对话 / 查询时发生。
        """
        if not isinstance(payload, dict):
            raise PlatformError('账号必须是 JSON 对象', status=400,
                                code='invalid_account')
        raw = payload.get('account') if isinstance(payload.get('account'), dict) \
            else payload

        api_key = store.normalize_key(
            _pick(raw, 'apiKey', 'api_key', 'key', 'token', 'secret'))
        console = store.normalize_console_token(
            _pick(raw, 'uaaToken', 'uaa_token', 'consoleToken',
                  'console_token', 'cookie'))
        if not api_key and not console:
            raise PlatformError('需要提供 API Key 或控制台 Token（uaa-token）',
                                status=400, code='invalid_account')
        try:
            uid = store.safe_id(
                _pick(raw, 'uid') or self._resolve_uid(api_key, console))
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account') from exc

        old = store.read_account(uid) or {}
        expires = store.epoch_from_iso(
            _pick(raw, 'expiresAt', 'expiredAt', 'expires_at'))
        if not expires:
            days = _num(raw.get('valid_days') or raw.get('validDays'))
            if days and days > 0:
                expires = time.time() + days * 86400
        # 只补控制台 Token 时不要抹掉原有 API Key 的有效期；换了一把新 Key
        # 才按新 Key 自己的有效期走（没填就是空）。
        if not expires and old and (not api_key
                                    or str(old.get('apiKey') or '') == api_key):
            expires = store.epoch_from_iso(old.get('expiredAt'))

        account = {
            **old,
            'uid': uid,
            'apiKey': api_key or str(old.get('apiKey') or ''),
            'uaaToken': console or str(old.get('uaaToken') or ''),
            'expiredAt': store.iso_from_epoch(expires) if expires else '',
            'name': _pick(raw, 'name') or str(old.get('name') or ''),
            'nickname': _pick(raw, 'nickname', 'displayName')
            or str(old.get('nickname') or ''),
            'email': _pick(raw, 'email') or str(old.get('email') or ''),
            # 控制台账号身份（users/validate 的结果）：网页登录复登时用它把
            # 新会话落回同一条账号，而不是每次多建一个号。不对外暴露。
            'consoleName': _pick(raw, 'console_name', 'consoleName')
            or str(old.get('consoleName') or ''),
            'consolePhone': _pick(raw, 'console_phone', 'consolePhone')
            or str(old.get('consolePhone') or ''),
            'consoleEmail': _pick(raw, 'console_email', 'consoleEmail')
            or str(old.get('consoleEmail') or ''),
            'proxy': _pick(raw, 'proxy', 'egress') or str(old.get('proxy') or ''),
            'proxy_session': _pick(raw, 'proxy_session', 'proxySession')
            or str(old.get('proxy_session') or ''),
            'source': _pick(raw, 'source') or str(old.get('source') or 'manual'),
            'lastRefreshError': '',
            'loginState': '正常',
        }
        self._probes.pop(uid, None)
        self._credits.pop(uid, None)
        return store.public_account(store.save_account(account))

    @staticmethod
    def _resolve_uid(api_key: str, console: str) -> str:
        """把新凭据落到已存在的同一条账号上，避免重复导入变成两个号。

        先按 API Key 找，再按控制台 Token 找；都没有才由新凭据派生。
        """
        for account in store.list_accounts():
            existing = str(account.get('uid') or '')
            if not existing:
                continue
            if api_key and str(account.get('apiKey') or '') == api_key:
                return existing
            if console and str(account.get('uaaToken') or '') == console:
                return existing
        return store.derive_uid(api_key or console)

    def delete_account(self, account_id: str) -> bool:
        uid = str(account_id or '')
        self._probes.pop(uid, None)
        self._credits.pop(uid, None)
        self._checkin_locks.pop(uid, None)
        return store.delete_account(account_id)

    # ── 网页登录 ──────────────────────────────────────────
    def login_start(self, *, realm: str | None = None,
                    mode: str | None = None,
                    auto: bool = True) -> dict:
        """打开控制台登录页；后台自动读取本机浏览器里的 `uaa-token`。

        `auto=False` 关掉那条后台轮询：它读的是**本机**的浏览器，而用本地
        登录器时浏览器在用户自己的电脑上，服务端读不到（见
        `server/routers/login_client.py` 里对 `auto` 的处理）。
        """
        from . import login as loginmod  # noqa: PLC0415 —— login 反向依赖 adapter
        return loginmod.start(realm, mode or '', auto=auto)

    def login_poll(self, login_id: str) -> dict:
        from . import login as loginmod  # noqa: PLC0415
        return loginmod.poll(login_id)

    def login_cancel(self, login_id: str) -> bool:
        from . import login as loginmod  # noqa: PLC0415
        return loginmod.cancel(login_id)

    def login_submit_callback(self, login_id: str, callback: str) -> dict:
        """粘贴控制台 Cookie / uaa-token（读不到本机 Cookie 时的兜底）。"""
        from . import login as loginmod  # noqa: PLC0415
        return loginmod.submit_callback(login_id, callback)

    async def refresh_account(self, account_id: str, *,
                              force: bool = False) -> dict:
        """探活 / 校验凭据（不是续期）：两种凭据都没有 refresh token。"""
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        api_key = self._key_of(account)
        console = self._token_of(account)
        if not api_key and not console:
            raise PlatformError('Discovery 账号缺少 API Key / 控制台 Token',
                                status=401, code='login_expired')
        proxy = self._proxy_for(account)
        timeout = runtime_settings.credits_timeout(self.name)
        patch: dict[str, Any] = {
            'refreshedAt': store.iso_from_epoch(time.time()),
        }

        key_invalid = False
        if api_key:
            out = await client.probe(api_key, proxy=proxy, timeout=timeout)
            state = str(out.get('state') or 'unknown')
            patch['quota'] = {'state': state, 'at': int(time.time()),
                              'message': str(out.get('message') or '')[:200]}
            if state == 'invalid':
                key_invalid = True
                patch['loginState'] = '登录已失效'
                patch['lastRefreshError'] = str(
                    out.get('message') or 'API Key 无效')[:200]
            elif state in ('ok', 'quota_exhausted', 'rate_limited'):
                patch['loginState'] = '正常'
                patch['lastRefreshError'] = ''
            else:
                patch['lastRefreshError'] = str(out.get('message') or '')[:200]
            self._probes[uid] = (
                time.time() + runtime_settings.credits_ttl(self.name), out)

        console_invalid = False
        if console:
            try:
                user = await client.validate_console_token(
                    console, proxy=proxy, timeout=timeout)
            except PlatformError as exc:
                console_invalid = exc.status == 401
                patch['consoleState'] = 'expired' if console_invalid else 'error'
                patch['consoleError'] = exc.message[:200]
                if not api_key:
                    patch['loginState'] = '登录已失效'
                    patch['lastRefreshError'] = exc.message[:200]
            else:
                patch['consoleState'] = 'ok'
                patch['consoleError'] = ''
                # 控制台会话有效时顺手补昵称 / 手机号，账号页更好认。
                if isinstance(user, dict):
                    nickname = _pick(user, 'name', 'nickname', 'username')
                    if nickname and not str(account.get('nickname') or ''):
                        patch['nickname'] = nickname
                    phone = _pick(user, 'phone')
                    if phone and not str(account.get('name') or ''):
                        patch['name'] = phone

        saved = store.patch_account(uid, patch)
        if key_invalid:
            raise PlatformError(
                str((patch.get('quota') or {}).get('message')
                    or 'API Key 无效'), status=401, code='login_expired')
        if console_invalid and not api_key:
            raise PlatformError(
                str(patch.get('consoleError') or '控制台 Token 已失效'),
                status=401, code='login_expired')
        return store.public_account(saved)

    # ── 任务 ──────────────────────────────────────────────
    async def checkin(self, account_id: str) -> dict:
        """领取当月免费墨点（控制台 `POST /users/free-grant`，幂等）。

        只有绑了控制台 Token 的账号能做；纯 API Key 账号直接说明原因（批量
        签到会先按 `checkin_eligible` 跳过它们，不会走到这里）。

        上游不返回本次发放的数量，所以 `earned_credit` 恒为 0——把「余额涨了
        多少」当成签到收益会在同时对话时误记。界面能看到的结论是「已确认
        领取 / 尚未开放 / 未绑定手机号」。
        """
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        console = self._token_of(account)
        if not console:
            raise PlatformError(
                '该账号没有绑定控制台 Token（uaa-token），无法签到',
                status=400, code='no_console_token')

        async with self._checkin_lock(uid):
            fresh = store.read_account(uid) or account
            cached = self._cached_checkin(fresh)
            if cached is not None:
                return cached
            if not client.token_fresh(console):
                message = '控制台会话已过期，请重新登录后再领取免费墨点'
                try:
                    store.patch_account(uid, {
                        'loginState': '登录已失效',
                        'consoleState': 'expired',
                        'checkin': {
                            'last_at': int(time.time()),
                            'last_result': 'error',
                            'reward': 0,
                            'message': message,
                        },
                    })
                except (FileNotFoundError, ValueError, OSError):
                    pass
                raise PlatformError(message, status=401,
                                    code='login_expired')
            proxy = self._proxy_for(account)
            timeout = runtime_settings.credits_timeout(self.name)
            try:
                data = await client.claim_free_grant(
                    console, proxy=proxy, timeout=timeout)
            except PlatformError as exc:
                patch: dict[str, Any] = {
                    'checkin': {
                        'last_at': int(time.time()),
                        'last_result': 'error',
                        'reward': 0,
                        'message': exc.message[:200],
                    },
                }
                if exc.status == 401:
                    patch['loginState'] = '登录已失效'
                    patch['consoleState'] = 'expired'
                try:
                    store.patch_account(uid, patch)
                except (FileNotFoundError, ValueError, OSError):
                    pass
                raise

            received = data.get('has_received')
            ok = received is not False
            ineligible = received is False
            reason = ''
            if ineligible:
                check = data.get('grant_check')
                raw_reason = check.get('reason') if isinstance(check, dict) else ''
                reason = str(raw_reason or '').strip()[:200]
            if ok:
                message = '已领取本月免费墨点'
            elif reason:
                message = f'平台未向该账号发放免费墨点：{reason}'
            else:
                message = '平台未向该账号发放免费墨点（控制台未说明原因）'
            day = time.strftime('%Y-%m-%d')
            try:
                store.patch_account(uid, {
                    'checkin': {
                        'last_at': int(time.time()),
                        # ineligible 是账号状态，不是错误：记为 ineligible，当天不再重复问。
                        'last_result': 'ok' if ok else 'ineligible',
                        'reward': 0,
                        'checked_day': day,
                        'message': message,
                    },
                    'consoleState': 'ok' if ok else 'pending',
                })
            except (FileNotFoundError, ValueError, OSError):
                pass
            if ok:
                # 墨点余额 / 签到标记变了，丢掉旧的积分快照，下一次查询重新读。
                self._credits.pop(uid, None)
            return {
                'ok': ok,
                'checked_in': ok,
                'already': False,
                'ineligible': ineligible,
                'credits': 0,
                'earned_credit': 0,
                'reward': 0,
                'message': message,
                'uid': uid,
                'realm': store.REALM,
            }

    def _cached_checkin(self, account: dict) -> dict | None:
        """今天已经问过：成功返回已领取；平台不发放返回 ineligible，不再重复打上游。"""
        state = account.get('checkin')
        if not isinstance(state, dict):
            return None
        result = str(state.get('last_result') or '')
        if result not in ('ok', 'ineligible'):
            return None
        if str(state.get('checked_day') or '') != time.strftime('%Y-%m-%d'):
            return None
        if result == 'ok':
            return {
                'ok': True,
                'checked_in': True,
                'already': True,
                'credits': 0,
                'earned_credit': 0,
                'reward': 0,
                'message': '今日已签到（本月免费墨点已领取）',
                'uid': str(account.get('uid') or ''),
                'realm': store.REALM,
            }
        return {
            'ok': False,
            'checked_in': False,
            'already': False,
            'ineligible': True,
            'credits': 0,
            'earned_credit': 0,
            'reward': 0,
            'message': str(state.get('message') or '平台未向该账号发放免费墨点'),
            'uid': str(account.get('uid') or ''),
            'realm': store.REALM,
        }

    async def usage(self, account_id: str) -> dict:
        """额度 / 用量快照：有控制台 Token 时给墨点窗口，否则只报探针状态。"""
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        api_key = self._key_of(account)
        console = self._token_of(account)
        out: dict[str, Any] = {
            'uid': uid,
            'realm': store.REALM,
            'session_usage': None,
            'entitlement': None,
            'errors': [],
        }

        if console:
            try:
                data = await client.fetch_credits(
                    console, proxy=self._proxy_for(account),
                    timeout=runtime_settings.credits_timeout(self.name))
            except PlatformError as exc:
                out['errors'].append({'endpoint': 'credits/balance',
                                      'code': exc.code,
                                      'message': exc.message})
            else:
                balance = data.get('balance') or {}
                out['session_usage'] = {
                    'available': balance.get('available'),
                    'active_packages': balance.get('active_packages'),
                    'windows': balance.get('windows') or {},
                    'rpm_limit': balance.get('rpm_limit'),
                    'tpm_limit': balance.get('tpm_limit'),
                    'at': int(time.time()),
                }
                out['entitlement'] = {
                    'quota_known': balance.get('available') is not None,
                    'remaining': balance.get('available'),
                }
                out['errors'].extend(data.get('errors') or [])

        if not console or out['session_usage'] is None:
            if not api_key:
                return out
            probe = await self._probe(account, force=True)
            state = str(probe.get('state') or 'unknown')
            out['session_usage'] = {
                'state': state,
                'message': str(probe.get('message') or ''),
                'at': int(time.time()),
                'models': len(probe.get('models') or []),
            }
            out['entitlement'] = {
                'quota_known': state == 'ok',
                'exhausted': state == 'quota_exhausted',
                'rate_limited': state == 'rate_limited',
                'api_key': store.mask_key(api_key),
            }
            if state in ('invalid', 'unknown'):
                out['errors'].append({
                    'endpoint': 'models',
                    'code': 'login_expired' if state == 'invalid'
                    else 'probe_failed',
                    'message': str(probe.get('message') or '')})
        return out

    async def credits(self, account_id: str) -> dict:
        """墨点余额 + 墨点包（控制台 Token）；默认按 `credits_ttl` 缓存。"""
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        console = self._token_of(account)
        if not console:
            raise PlatformError(
                '该账号没有绑定控制台 Token（uaa-token），无法查询墨点',
                status=400, code='no_console_token')
        cached = self._credits.get(uid)
        if cached and cached[0] > time.time():
            return cached[1]

        data = await client.fetch_credits(
            console, proxy=self._proxy_for(account),
            timeout=runtime_settings.credits_timeout(self.name))
        balance = data.get('balance') or {}
        available = balance.get('available')
        packs = data.get('packages') or []
        expires = []
        for pack in packs:
            at = store.epoch_from_time(pack.get('end_at'))
            if at <= 0:
                continue
            expires.append({'amount': pack.get('remaining') or 0,
                            'expire_at': int(at),
                            'label': str(pack.get('label') or '')})
        expires.sort(key=lambda item: item['expire_at'])
        state = account.get('checkin')
        checked_in = (isinstance(state, dict)
                      and str(state.get('last_result') or '') == 'ok'
                      and str(state.get('checked_day') or '')
                      == time.strftime('%Y-%m-%d'))
        out = {
            'uid': uid,
            'realm': store.REALM,
            'credits': int(available) if available is not None else None,
            'remain': available,
            'limit': None,
            'used': None,
            'unit': 'credits',
            'expires': expires,
            'next_expire_at': expires[0]['expire_at'] if expires else None,
            # 免费墨点是月度幂等领取，上游不返回本次数量；不虚构「今日 +N」。
            'checkin_credits': None,
            'checked_in': checked_in,
            'checkin_included': True,
            'source': 'tokenplan/credits/balance+packages',
        }
        if data.get('errors'):
            out['errors'] = data['errors']
        self._credits[uid] = (
            time.time() + runtime_settings.credits_ttl(self.name), out)
        try:
            store.patch_account(uid, {'balance': {
                'state': 'ok' if available is not None else 'unknown',
                'at': int(time.time()),
                'message': '',
                'remaining': available,
            }})
        except (FileNotFoundError, ValueError, OSError):
            pass
        return out

    async def _probe(self, account: dict, *, force: bool = False) -> dict:
        uid = str(account.get('uid') or '')
        cached = self._probes.get(uid)
        if cached and not force and cached[0] > time.time():
            return cached[1]
        api_key = self._key_of(account)
        out = await client.probe(
            api_key, proxy=self._proxy_for(account),
            timeout=runtime_settings.credits_timeout(self.name))
        self._probes[uid] = (time.time() + runtime_settings.credits_ttl(self.name),
                             out)
        return out

    # ── 模型目录 ──────────────────────────────────────────
    def _cached_models(self, *, allow_stale: bool = False) -> list[dict] | None:
        """已缓存的模型目录；`allow_stale=True` 时不看 TTL。

        陈旧兜底是刻意留的：上游抖一次、`/v1/models` 拉不到时，宁可继续用
        上一份真实目录，也不该退回内置快照——内置快照里的模型可能早就下线，
        客户端会照着一份过期的名单发请求。
        """
        try:
            cached = db.get_setting(SETTING_MODELS, None)
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(cached, dict):
            return None
        if not allow_stale and float(cached.get('fetched_at') or 0) \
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

    async def list_models(self, *, refresh: bool = False) -> list[dict]:
        models = None if refresh else self._cached_models()
        if models is None and (refresh or self._implicit_live_allowed()):
            live = await self._live_models(refresh=refresh)
            self._note_implicit_attempt()
            if live:
                self._save_models(live)
                models = live
            else:
                # 拉不到就继续用上一份真实目录（哪怕已过 TTL）：模型页 / 客户端
                # 需要的是「这个名字现在还能不能用」，一份过期但真实的名字
                # 远比内置快照可靠。完全没有历史目录时才退到内置快照。
                models = self._cached_models(allow_stale=True)
        # 空表也要兜底：`_live_models` 在「一个可用账号都没有」时返回 `[]`
        # 而不是 None，只判 None 会让模型页在一把 Key 都没导入时整片空白。
        if not models:
            models = catalog.default_models()
        self._model_meta = {str(m.get('id') or '').strip().lower(): m
                            for m in models if m.get('id')}
        return [self._public_model(m) for m in models if m.get('id')]

    async def _live_models(self, *, refresh: bool = False) -> list[dict]:
        """用**任意一把可用 Key** 拉目录：目录是按账户给的，与具体 Key 无关。

        `/v1/models` 拿到的名单是「这把 Key 真能调什么」的权威来源；再用免登录
        的公开目录补上下文 / 输入类型 / 展示名。全部账号都失败（或一把 Key 都
        没导入）时，退到公开目录——它只列控制台在售模型，不依赖账号，能让模型
        页至少有一份真实名单。两者都拿不到才返回空表，由调用方退内置快照。
        """
        timeout = 45 if refresh else runtime_settings.catalog_timeout(self.name)
        proxy: str | None = None
        for account in store.list_accounts():
            api_key = self._key_of(account)
            if not api_key or store.is_disabled(account):
                continue
            proxy = self._proxy_for(account)
            try:
                models = await client.fetch_models(
                    api_key, proxy=proxy, timeout=timeout)
            except PlatformError:
                continue
            if models:
                live = catalog.normalize(models)
                public = await self._public_models(proxy=proxy, timeout=timeout)
                return catalog.merge_meta(live, public) if public else live
        return await self._public_models(proxy=proxy, timeout=timeout)

    async def _public_models(self, *, proxy: str | None,
                             timeout: float) -> list[dict]:
        """免登录公开目录；失败时返回空表（目录降级链的一环，不该抛）。"""
        try:
            return catalog.normalize(await client.fetch_public_models(
                proxy=proxy, timeout=timeout))
        except PlatformError as exc:
            logger.debug('discovery 公开模型目录拉取失败：%s', exc.message)
            return []

    def _public_model(self, raw: dict) -> dict:
        model_id = str(raw.get('id') or '')
        modalities = raw.get('modalities')
        if not isinstance(modalities, list) or not modalities:
            modalities = ['text']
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
            'modalities': {'input': [str(x) for x in modalities]},
            'model_name': model_id,
            'tool_call': True,
            'attachment': 'image' in modalities,
            'credit_ratio': None,
        }

    def cached_model_ids(self) -> set[str] | None:
        """已缓存的对外模型 id（`discovery/...`），只读不联网。"""
        models = self._cached_models() or catalog.default_models()
        if not models:
            return None
        return {self.public_model_id(str(m.get('id') or ''), store.REALM)
                for m in models if m.get('id')}

    def upstream_model(self, model: str) -> str:
        """空模型名补成 `auto`；其余原样透传（见模块 docstring 的说明）。"""
        text = str(model or '').strip()
        return text or C.DEFAULT_MODEL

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
        """只把账号从推理选号池里摘出去，探活照常。"""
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
                    and self._key_of(a)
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
        # 链路失败（DNS / 超时 / 代理断开）与 Cluster TPM 都不是该 Key 的健康
        # 信号：前者换号仍可能走另一条代理，后者是账户级上限。都不冷却。
        if exc.code in ('network_error', 'cluster_rate_limited'):
            return False
        quota = is_quota_failure(exc)
        if quota:
            seconds = QUOTA_COOLDOWN_SECONDS
        elif exc.status == 429:
            seconds = runtime_settings.cooldown_429(self.name) or 60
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

    async def _chat_accounts(self, model: str, body: dict) -> PlatformChat:
        wrapper_model = f'{self.model_prefix}{model}'
        runtime = runtime_settings.load(self.name)
        affinity = affinity_key(body) if runtime['session_affinity'] else ''
        if affinity:
            self._affinity.set_ttl(runtime['session_affinity_ttl'])

        # 方言归一放在选号之前：它是「上游认不认这个请求体」的问题，与用哪把
        # Key 无关，重试之间也不必再算一遍。标准体（已经是上游方言）原样
        # 通过，一个字节都不改。
        body, notes = client.normalize_body(body)
        if notes:
            logger.info('discovery 请求体已归一：%s', ','.join(notes))

        candidates = self._candidates(affinity)
        if not candidates:
            raise PlatformError('没有可用的 Discovery 账号（请先导入 API Key）',
                                status=503, code='no_account')

        last_error: PlatformError | None = None
        # 慢速 400 的专用预算：只有一次，且与 `max_accounts_try` 独立——把它
        # 混进普通重试会让「上游抖一下」直接吃掉本该留给真正坏号的尝试次数。
        transient_budget = 1
        # Cluster TPM 的等待预算：上限按请求算，重排同一个账号而不是换号。
        cluster_waits = 0
        queue = list(candidates[:runtime['max_accounts_try']])
        while queue:
            account = queue.pop(0)
            uid = str(account.get('uid') or '')
            lease = None
            release: Callable[[], None] = _noop
            started = time.monotonic()
            try:
                proxy = self._proxy_for(account)
                lease = await self._limiter.acquire(uid)
                if lease is False:
                    lease = None
                    last_error = PlatformError(
                        f'Discovery 账号并发已满（单账号上限 '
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
                # 慢速 400：上游收下请求、处理了十几秒才说「不收」，是后端
                # 抖动而不是客户端写错。此刻还没有向客户端写任何字节，换把
                # Key 重试是安全的；schema 级 400 都在 1 秒内回来，不满足
                # 耗时门槛，仍走原来的快速失败。
                elapsed = time.monotonic() - started
                if transient_budget > 0 and client.is_transient_rejection(
                        exc, elapsed):
                    transient_budget -= 1
                    logger.warning(
                        'discovery 上游慢速拒绝（%.1fs，key=%s），换号重试：%s',
                        elapsed, store.mask_key(self._key_of(account)),
                        str(exc.message)[:200])
                    continue
                # Cluster TPM 429：账户级上限，换号没用。等共享窗口重开，
                # 把同一个账号放回队首再试；超过次数就按 429 交给客户端。
                if exc.code == 'cluster_rate_limited' \
                        and cluster_waits < CLUSTER_WAIT_LIMIT:
                    cluster_waits += 1
                    wait = min(float(exc.retry_after or 10),
                               CLUSTER_WAIT_MAX_SECONDS)
                    logger.warning(
                        'discovery Cluster TPM 限流（key=%s），等待 %.0fs 后'
                        '重试同一账号（%d/%d）：%s',
                        store.mask_key(self._key_of(account)), wait,
                        cluster_waits, CLUSTER_WAIT_LIMIT,
                        str(exc.message)[:200])
                    queue.insert(0, account)
                    await asyncio.sleep(wait)
                    continue
                # 链路失败不是该 Key 的健康信号：没配代理时换号无处可去，
                # 但每个账号可以走不同代理，换下一个仍有机会，且不冷却。
                if exc.code == 'network_error':
                    continue
                # 401 是 Key 失效：冻了也不会自己好，只换号不冷却。
                if exc.status != 401 and self._cool_down(uid, exc):
                    continue
                if exc.status in (401, 403):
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
        raise last_error or PlatformError('Discovery 账号均不可用', status=503,
                                          code='no_account')

    async def _chat_once(self, account: dict, model: str, body: dict,
                         wrapper_model: str, *, proxy: str | None,
                         runtime: dict) -> PlatformChat:
        uid = str(account.get('uid') or '')
        api_key = self._key_of(account)
        if not api_key:
            raise PlatformError('Discovery 账号缺少 API Key', status=401,
                                code='login_expired')

        payload = self.chat_body(model, body)
        if not payload.get('stream'):
            data = await client.chat(api_key, payload, proxy=proxy,
                                     timeout=runtime['request_timeout'])
            usage = data.get('usage') if isinstance(data.get('usage'), dict) else {}
            return PlatformChat(payload=data, usage=usage, model=wrapper_model,
                                account_hint=uid, realm=store.REALM)

        started = time.monotonic()
        response = await client.open_chat(
            api_key, payload, proxy=proxy,
            idle_timeout=runtime['idle_timeout'])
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

        async def relay() -> AsyncIterator[bytes]:
            """原样透传上游字节，同时扫描 usage / 首字 / 流内错误。"""
            pending = b''
            state = {'error': ''}
            try:
                async for chunk in response.aiter_bytes():
                    if not chunk:
                        continue
                    yield chunk
                    pending, saw_content, error = _scan_sse(pending + chunk, usage)
                    if error:
                        state['error'] = error
                    if saw_content and chat.first_token_ms is None:
                        chat.first_token_ms = int(
                            (time.monotonic() - started) * 1000)
            finally:
                if state['error']:
                    chat.error = state['error']
                await _close()

        chat.raw_stream = relay()
        return chat


adapter = DiscoveryAdapter()
