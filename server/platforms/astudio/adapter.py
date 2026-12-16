"""AStudio（讯飞星辰）平台适配器。

与 BAILU / Tabbit 同构：本文件只负责**策略**，协议在 `client.py`。

  · 选号 / 并发 / 目录由 `GatewayAdapter` 提供；
  · 两种凭据：模型凭据（`modelBearerToken`）管对话 / 目录，网页会话
    （`sessionToken` + `accountId`，可带 `ssoSessionId`）管积分 / 签到；
    只拿到网页会话时用 `POST auth/bearer-token` 换发模型凭据（导入 / 刷新时
    自动做，失败则账号以「仅签到」形态落地）；
  · 对话是 OpenAI Responses，由 `client.py` 翻译成 Chat 形状；
  · 签到以「每日登录赠送」GRANT 流水为唯一判据：已有流水 = 已签；没有才
    complete 每日奖励弹窗，再以流水认定，流水不出现就不算成功。

AStudio 单区域平台（`realm_aware=False`）。只有模型凭据的账号不能签到。
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

from .. import settings as runtime_settings
from ..base import PlatformError
from ..gateway import GatewayAdapter
from . import catalog, client, constants as C, store

_LEDGER_POLLS = 4
_LEDGER_POLL_SECONDS = 0.8


def _pick(raw: dict, *keys: str) -> str:
    for key in keys:
        value = raw.get(key)
        if value not in (None, ''):
            return str(value).strip()
    return ''


def _today() -> str:
    return time.strftime('%Y-%m-%d')


def _pick_daily_popup(popups: object) -> dict | None:
    for item in popups if isinstance(popups, list) else []:
        if not isinstance(item, dict):
            continue
        popup_id = item.get('popupId')
        instance = item.get('instanceKey')
        if (item.get('componentType') == C.DAILY_REWARD_DIALOG
                and isinstance(popup_id, int) and not isinstance(popup_id, bool)
                and popup_id > 0
                and isinstance(instance, str) and instance.strip()):
            return item
    return None


class AStudioAdapter(GatewayAdapter):
    name = 'astudio'
    label = 'AStudio（讯飞星辰）'
    store = store.STORE
    client = client
    catalog = catalog
    C = C

    supports_checkin = True
    supports_web_login = False
    supports_cookie_import = True
    supports_key_import = True
    # 模型凭据与网页会话是两种独立凭据：导入弹窗分两个输入框。
    import_fields = ('key', 'cookie')
    realm_aware = False
    homepage = 'https://agent.xfyun.cn/xingchen-studio/'

    def __init__(self) -> None:
        super().__init__()
        self._credits: dict[str, tuple[float, dict]] = {}
        # 每个模型凭据每进程只跑一次计费迁移；并发的第一批请求共用同一个结果。
        self._migrations: dict[str, asyncio.Task] = {}

    # ── 计费迁移 ──────────────────────────────────────────
    def _migrate_once(self, key: str, uid: str, proxy: str | None) -> asyncio.Task:
        """取（或建）这个凭据的迁移任务。失败不抛：调用方 await 后忽略结果。"""
        ident = f'{uid}\n{key}'
        task = self._migrations.get(ident)
        if task is None:
            task = asyncio.ensure_future(
                client.migrate_billing(key, uid, proxy=proxy))
            self._migrations[ident] = task
        return task

    async def _chat_once(self, account: dict, model: str, body: dict,
                         wrapper_model: str, *, proxy: str | None,
                         runtime: dict):
        """首次用某个凭据前跑一遍计费迁移，再交给通用实现。

        不迁的账号积分页显示有余额、模型网关却对通用积分模型回 429
        （AStudio 桌面端 3.6.0 起在换发 / 刷新凭据后都会迁一次）。迁移是
        旁路：失败只记日志，绝不挡这次请求。
        """
        key = self._credential(account)
        if key:
            uid = (client.uid_from_model_token(key)
                   or str(account.get('uid') or ''))
            try:
                await self._migrate_once(key, uid, proxy)
            except Exception:  # noqa: BLE001 —— 迁移是旁路
                pass
        return await super()._chat_once(
            account, model, body, wrapper_model, proxy=proxy, runtime=runtime)

    # ── 凭据 ──────────────────────────────────────────────
    def _auth(self, account: dict) -> dict:
        # uid 只作 `/responses` 体里 `user` 的**兜底**：凭据 JWT 里的 uid 优先
        # （手填值可能是手机号），与迁移链同口径。
        return {'key': self._credential(account),
                'uid': str(account.get('uid') or '')}

    def _session(self, account: dict) -> dict:
        return {
            'token': str(account.get('sessionToken') or '').strip(),
            'ssoSessionId': str(account.get('ssoSessionId') or '').strip(),
            'accountId': str(account.get('accountId') or '').strip(),
        }

    def _credential(self, account: dict) -> str:
        # 历史脏数据：整段 Cookie 被误填进「模型凭据」框。它不是 Bearer，拿去
        # 调模型网关只会得到 `HMAC signature cannot be verified: apikey not
        # found`；`usable_model_token` 会把它当作没有模型凭据，让它走换发流程
        # 补出真正的 JWT（面板的 `has_token` 也走同一口径）。
        return store.usable_model_token(account.get('modelBearerToken'))

    def checkin_eligible(self, account: dict) -> bool:
        # 批量签到传进来的是 `public_account`：明文会话字段不在，只能看
        # `has_console_token`（它的口径正是「有 accountId 且至少有会话 token」）。
        session = self._session(account)
        if session['accountId'] and (session['token'] or session['ssoSessionId']):
            return True
        return account.get('has_console_token') is True

    # ── 导入 ──────────────────────────────────────────────
    def import_account(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise PlatformError('账号必须是 JSON 对象', status=400,
                                code='invalid_account')
        raw = payload.get('account') if isinstance(payload.get('account'), dict) \
            else payload
        model_token = store.normalize_key(
            _pick(raw, 'modelBearerToken', 'model_bearer_token', 'bearerToken',
                  'bearer_token', 'apiKey', 'api_key', 'key', 'bearer',
                  'token'))
        session_token = _pick(raw, 'sessionToken', 'session_token',
                              'webToken', 'web_token')
        account_id = _pick(raw, 'accountId', 'account_id')
        sso = _pick(raw, 'ssoSessionId', 'sso_session_id')
        cookie = _pick(raw, 'cookie')
        if cookie:
            parsed = store.parse_cookie(cookie)
            session_token = session_token or parsed.get('sessionToken', '')
            account_id = account_id or parsed.get('accountId', '')
            sso = sso or parsed.get('ssoSessionId', '')
        # 整段 Cookie 被误填进「模型凭据」框是常见错误：它的开头是
        # `ssoSessionId=…` 而不是 JWT，拿去当 Bearer 会得到
        # 「HMAC signature cannot be verified」。这里把它认回网页会话，
        # 再走下面的换发流程补出真正的模型凭据。
        if model_token:
            parsed = store.parse_cookie(model_token)
            if parsed:
                session_token = session_token or parsed.get('sessionToken', '')
                account_id = account_id or parsed.get('accountId', '')
                sso = sso or parsed.get('ssoSessionId', '')
                model_token = ''
        if not model_token and not (account_id
                                    and (session_token or sso)):
            raise PlatformError(
                '需要提供 AStudio 模型凭据（modelBearerToken），或网页会话'
                '（accountId + sessionToken / ssoSessionId）', status=400,
                code='invalid_account')
        try:
            uid = store.safe_id(
                _pick(raw, 'uid') or account_id
                or self._resolve_uid(model_token, session_token))
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account') from exc
        old = store.read_account(uid) or {}

        session = {'token': session_token, 'ssoSessionId': sso,
                   'accountId': account_id}
        # 只有网页会话、没有模型凭据：用 Cookie 现场换发（桌面端启动时同款
        # 接口）。失败不阻断导入——签到 / 查积分仍然可用，只是不能对话；
        # 之后点「刷新」或重新导入时会再试一次。
        exchange_error = ''
        exchange_expired = False
        if not model_token and (account_id and (session_token or sso)):
            # 与 Loomy 一致：换发也从账号绑定的线路出去（重导入沿用旧绑定），
            # 否则登录 IP 与后续对话 IP 不一致，在风控里是特征变化。线路配置
            # 有问题时按换发失败处理（不阻断导入），账号先以「仅签到」落地。
            route_hint = {
                'uid': uid,
                'proxy': _pick(raw, 'proxy', 'egress')
                or str(old.get('proxy') or ''),
            }
            try:
                model_token = client.exchange_model_token_sync(
                    session, proxy=self._proxy_for(route_hint),
                    timeout=runtime_settings.request_timeout(self.name))
            except PlatformError as exc:
                exchange_error = exc.message
                exchange_expired = exc.status == 401

        # 旧值同样要过 `usable_model_token`：脏数据（Cookie 冒充的凭据）不能
        # 当作「已有可用模型凭据」保留下来，否则换发失败时它又会留在盘上。
        old_token = str(old.get('modelBearerToken') or '').strip()
        final_token = model_token or store.usable_model_token(old_token)
        dirty_token = bool(old_token) and not store.usable_model_token(old_token)
        # 换发失败只在「没有可用模型凭据、且会话确实过期」时才标失效；
        # 网络抖动之类的失败保留旧状态，别把还能用的账号标成掉登录。
        expired = bool(exchange_expired and not final_token)
        # 这次导入拿到了能用的模型凭据（自己填的或刚换发的）：盘上那条旧的
        # 「调用失败」已经不成立了。不清掉的话，面板会拿 `lastRefreshError`
        # 判成「需处理」，用户修好了却仍看到红字。盘上原本是 Cookie 冒充的
        # 废值（`HMAC … apikey not found` 说的就是它）时同理。
        # 其余换发失败（网络抖动 / 上游 4xx）不写错误：账号已按「仅签到」
        # 正常落地，写上去会被前端当成「签到失败」红字。
        if expired:
            last_error = exchange_error[:200]
        elif model_token or dirty_token:
            last_error = ''
        else:
            last_error = str(old.get('lastRefreshError') or '')
        account = {
            **old,
            'uid': uid,
            'modelBearerToken': final_token,
            'sessionToken': session_token or str(old.get('sessionToken') or ''),
            'accountId': account_id or str(old.get('accountId') or ''),
            'ssoSessionId': sso or str(old.get('ssoSessionId') or ''),
            'name': _pick(raw, 'name') or str(old.get('name') or ''),
            'nickname': _pick(raw, 'nickname', 'displayName')
            or str(old.get('nickname') or ''),
            'email': _pick(raw, 'email') or str(old.get('email') or ''),
            'proxy': _pick(raw, 'proxy', 'egress') or str(old.get('proxy') or ''),
            'source': _pick(raw, 'source') or str(old.get('source') or 'manual'),
            'lastRefreshError': last_error,
            'loginState': '登录已失效' if expired else '正常',
        }
        self._credits.pop(uid, None)
        return store.public_account(store.save_account(account))

    def _resolve_uid(self, model_token: str, session_token: str) -> str:
        for account in store.list_accounts():
            existing = str(account.get('uid') or '')
            if not existing:
                continue
            if model_token and str(account.get('modelBearerToken') or '') \
                    == model_token:
                return existing
            if session_token and str(account.get('sessionToken') or '') \
                    == session_token:
                return existing
        return store.derive_uid(model_token or session_token)

    # ── 刷新 / 探活 ───────────────────────────────────────
    async def refresh_account(self, account_id: str, *,
                              force: bool = False) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        model_token = self._credential(account)
        session = self._session(account)
        if not model_token and not self.checkin_eligible(account):
            raise PlatformError('AStudio 账号缺少凭据', status=401,
                                code='login_expired')
        timeout = runtime_settings.credits_timeout(self.name)
        patch: dict[str, Any] = {'refreshedAt': store.iso_from_epoch(time.time())}
        invalid = False
        # 盘上存的是 Cookie 冒充的「模型凭据」（历史脏数据）：`_credential`
        # 已经把它当空，这里顺手从盘上清掉，免得面板 / 导出继续带着这段废值；
        # 那条「HMAC … apikey not found」也不再成立，一并清掉，由下面的换发
        # 结果重新决定状态。
        stored_token = str(account.get('modelBearerToken') or '').strip()
        if stored_token and not model_token:
            patch['modelBearerToken'] = ''
            patch['lastRefreshError'] = ''
        # 只有网页会话的账号：先用 Cookie 换发模型凭据（桌面端启动时同款）。
        # 换发不会作废旧 token，因此「有 token 也换一次」只在 force 时才做，
        # 平时只补缺失的那份，避免每次刷新都打一次上游。
        if self.checkin_eligible(account) and (not model_token or force):
            try:
                fresh = await client.exchange_model_token(
                    session, proxy=self._proxy_for(account), timeout=timeout)
            except PlatformError as exc:
                patch['consoleState'] = 'expired' if exc.status == 401 else 'error'
                patch['consoleError'] = exc.message[:200]
                # 只有「原本就没有模型凭据」时，换发失败才代表账号不可用；
                # 已有 token 的账号换发失败（会话过期 / 网络抖动）不该把还能
                # 用的模型凭据判死，留给下面的 fetch_models 探活。
                if exc.status == 401 and not model_token:
                    invalid = True
                    patch['loginState'] = '登录已失效'
                    patch['lastRefreshError'] = exc.message[:200]
            else:
                if fresh and fresh != model_token:
                    model_token = fresh
                    patch['modelBearerToken'] = fresh
        if model_token:
            try:
                await client.fetch_models({'key': model_token},
                                          proxy=self._proxy_for(account),
                                          timeout=timeout)
            except PlatformError as exc:
                if exc.status == 401:
                    invalid = True
                    patch['loginState'] = '登录已失效'
                    patch['lastRefreshError'] = exc.message[:200]
            else:
                patch['loginState'] = '正常'
                patch['lastRefreshError'] = ''

        if self.checkin_eligible(account):
            try:
                balance = await client.fetch_balance(
                    session, proxy=self._proxy_for(account), timeout=timeout)
            except PlatformError as exc:
                patch['consoleState'] = 'expired' if exc.status == 401 else 'error'
                patch['consoleError'] = exc.message[:200]
                if not model_token:
                    invalid = invalid or exc.status == 401
                    patch['loginState'] = '登录已失效'
                    patch['lastRefreshError'] = exc.message[:200]
            else:
                patch['consoleState'] = 'ok'
                patch['consoleError'] = ''
                total = balance.get('totalBalance')
                if isinstance(total, (int, float)):
                    patch['quota'] = {'state': 'ok', 'at': int(time.time()),
                                      'message': f'通用积分 {total}'}
            try:
                membership = await client.fetch_membership(
                    session, proxy=self._proxy_for(account), timeout=timeout)
            except PlatformError:
                membership = {}
            if isinstance(membership, dict):
                plan = str(membership.get('planName') or '')
                if plan:
                    patch['plan'] = plan

        saved = store.patch_account(uid, patch)
        if invalid:
            raise PlatformError(patch.get('lastRefreshError') or 'AStudio 凭据已失效',
                                status=401, code='login_expired')
        return store.public_account(saved)

    # ── 签到 ──────────────────────────────────────────────
    async def checkin(self, account_id: str) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        if not self.checkin_eligible(account):
            raise PlatformError(
                '该账号只有模型凭据（无网页会话），无法执行每日登录签到',
                status=400, code='no_cookie')
        session = self._session(account)
        timeout = runtime_settings.credits_timeout(self.name)
        proxy = self._proxy_for(account)

        try:
            config = await client.fetch_plan_config(session, proxy=proxy,
                                                    timeout=timeout)
        except PlatformError as exc:
            if exc.status == 401:
                store.patch_account(uid, {'loginState': '登录已失效',
                                          'consoleState': 'expired'})
                raise
            self._write_checkin(uid, ok=False, reward=0, message=exc.message)
            return self._result(uid, ok=False, already=False, reward=0,
                                message=exc.message)
        if config.get('dailyLoginEnabled') is False:
            message = '当前没有每日登录积分活动'
            self._write_checkin(uid, ok=False, reward=0, message=message)
            return self._result(uid, ok=False, already=False, reward=0,
                                message=message)

        # 1) 流水优先：当日已有「每日登录赠送」GRANT 行 = 已发放，零写。
        try:
            grant = await client.read_daily_grant(session, proxy=proxy,
                                                  timeout=timeout)
        except PlatformError as exc:
            self._write_checkin(uid, ok=False, reward=0, message=exc.message)
            return self._result(uid, ok=False, already=False, reward=0,
                                message=exc.message)
        if grant is not None:
            reward = int(grant.get('amount') or 0)
            message = f'每日登录积分已发放 +{reward}（流水实证）'
            self._write_checkin(uid, ok=True, reward=reward, message=message)
            return self._result(uid, ok=True, already=True, reward=reward,
                                message=message)

        # 2) 未发放：只 complete pending 里的每日奖励弹窗。
        try:
            popups = await client.read_popups(session, proxy=proxy,
                                              timeout=timeout)
        except PlatformError as exc:
            self._write_checkin(uid, ok=False, reward=0, message=exc.message)
            return self._result(uid, ok=False, already=False, reward=0,
                                message=exc.message)
        popup = _pick_daily_popup(popups)
        if popup is None:
            message = '当日没有待领取的每日登录积分'
            self._write_checkin(uid, ok=False, reward=0, message=message)
            return self._result(uid, ok=False, already=False, reward=0,
                                message=message)
        try:
            await client.complete_popup(session, popup, proxy=proxy,
                                        timeout=timeout)
        except PlatformError as exc:
            message = f'每日登录积分领取失败：{exc.message}'
            self._write_checkin(uid, ok=False, reward=0, message=message)
            return self._result(uid, ok=False, already=False, reward=0,
                                message=message)

        # 3) 以流水认定：按状态轮询，出现即收工。
        grant = None
        for attempt in range(_LEDGER_POLLS + 1):
            try:
                grant = await client.read_daily_grant(session, proxy=proxy,
                                                      timeout=timeout)
            except PlatformError as exc:
                message = f'已提交领取，但当日获得流水读取失败：{exc.message}'
                self._write_checkin(uid, ok=False, reward=0, message=message)
                return self._result(uid, ok=False, already=False, reward=0,
                                    message=message)
            if grant is not None or attempt >= _LEDGER_POLLS:
                break
            await asyncio.sleep(_LEDGER_POLL_SECONDS)
        if grant is not None:
            reward = int(grant.get('amount') or 0)
            message = f'每日登录积分 +{reward}（本次领取，流水实证）'
            self._write_checkin(uid, ok=True, reward=reward, message=message)
            self._credits.pop(uid, None)
            return self._result(uid, ok=True, already=False, reward=reward,
                                message=message)
        message = '已提交领取，但当日获得流水未出现'
        self._write_checkin(uid, ok=False, reward=0, message=message)
        return self._result(uid, ok=False, already=False, reward=0,
                            message=message)

    def _result(self, uid: str, *, ok: bool, already: bool, reward: int,
                message: str) -> dict:
        return {
            'ok': ok, 'checked_in': ok, 'already': already,
            'credits': 0, 'earned_credit': reward, 'reward': reward,
            'message': message, 'uid': uid, 'realm': store.STORE.realm,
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
        if not self.checkin_eligible(account):
            raise PlatformError('该账号没有网页会话，无法查询积分', status=400,
                                code='no_cookie')
        cached = self._credits.get(uid)
        if cached and cached[0] > time.time():
            return cached[1]
        balance = await client.fetch_balance(
            self._session(account), proxy=self._proxy_for(account),
            timeout=runtime_settings.credits_timeout(self.name))
        total = balance.get('totalBalance')
        spark = balance.get('sparkTotalBalance')
        try:
            total_num = float(total)
        except (TypeError, ValueError):
            total_num = 0.0
        expires = []
        activity = balance.get('activityBalance')
        expire_at = balance.get('activityNextExpireTime')
        if isinstance(activity, (int, float)) and activity > 0 and expire_at:
            at = store.epoch_from_time(expire_at)
            if at > 0:
                expires.append({'amount': float(activity), 'expire_at': int(at)})
        cstate = account.get('checkin')
        checked_in = (isinstance(cstate, dict)
                      and str(cstate.get('checked_day') or '') == _today())
        out = {
            'uid': uid,
            'realm': store.STORE.realm,
            'credits': int(round(total_num)),
            'remain': total_num,
            'limit': None,
            'used': None,
            'unit': 'credits',
            'expires': expires,
            'next_expire_at': expires[0]['expire_at'] if expires else None,
            'checkin_credits': None,
            'checked_in': checked_in,
            'checkin_included': True,
            'spark_balance': spark,
            'source': 'astudio/points',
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
        if self.checkin_eligible(account):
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
            out['entitlement'] = {'quota_known': False,
                                  'api_key': store.mask(self._credential(account))}
        return out


adapter = AStudioAdapter()
