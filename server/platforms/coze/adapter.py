"""Coze 平台适配器（火山引擎 coze.cn 桌面客户端 Coze Claw）。

与 Runable / Tabbit 同构：本文件只负责**策略**，协议在 `client.py` / `chat.py`。
1.1.54 起客户端界面品牌显示为「TRAE轻量版」，协议端点不变。

  · 选号（权重 SWRR + LRU + 会话粘性）与单账号并发闸门由 `GatewayAdapter` 提供；
  · 唯一凭据是整段 `.coze.cn` 网页 Cookie，手工粘贴 / 本机桌面端一键导入都支持；
  · 对话是三步轮询链路（选模型 → 发消息 → 轮询 reply），由 `client.chat` 翻译成
    OpenAI Chat Completion；流式由 `to_chunks` 做伪流式（上游没有 SSE 端点）；
  · 积分是 `GET /api/marketplace/trade/credit/balance`（桌面端卡片上的
    「剩余积分」）；`GET /api/coze_claw/agent/quota` 只是 Agent 额度，不能用
    来表示积分；
  · 每日登录积分走 `POST /api/marketplace/incentive/activity/reward`（查询与
    领取同一个端点），以响应 `activity_grant_infos[]` 的 `granted_today` /
    `granted_this_time` 判到账，不把 HTTP 200 当成已到账；
    `/passport/token/beat/v2/` 只是保活。

Coze 是单区域平台（`realm_aware=False`），模型名前缀 `coze/`。
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, AsyncIterator, Callable

from ...services.session_affinity import affinity_key
from .. import settings as runtime_settings
from ..base import ChatContext, PlatformChat, PlatformError
from ..gateway import GatewayAdapter, _lease_releaser
from . import catalog, client, constants as C, store

logger = logging.getLogger('workbuddy.platforms.coze')


def _noop() -> None:
    pass


def _today() -> str:
    return time.strftime('%Y-%m-%d')


def _pick(raw: dict, *keys: str) -> str:
    for key in keys:
        value = raw.get(key)
        if value not in (None, ''):
            return str(value).strip()
    return ''


class CozeAdapter(GatewayAdapter):
    name = 'coze'
    label = 'Coze（火山）'
    store = store.STORE
    client = client
    catalog = catalog
    C = C

    supports_checkin = True
    supports_cookie_import = True
    supports_key_import = False
    supports_web_login = False
    realm_aware = False
    homepage = 'https://www.coze.cn'

    def __init__(self) -> None:
        super().__init__()
        self._quota: dict[str, tuple[float, dict]] = {}

    # ── 凭据 ──────────────────────────────────────────────
    def _auth(self, account: dict) -> dict:
        return {
            'cookie': str(account.get('cookie') or '').strip(),
            'clawId': str(account.get('clawId') or '').strip(),
            # 积分接口的 `coze_account_id`：桌面端个人号用 user_id_str。
            'userId': str(account.get('userId') or '').strip(),
        }

    def _credential(self, account: dict) -> str:
        return str(account.get('cookie') or '').strip()

    def _sync_trae_shared(self, account: dict, user_id: str = '') -> None:
        """把同一份登录态共享给 Trae 国内版（积分互通）。

        Coze 的 `user_id_str` 就是 Trae 的融合 business uid，同一段网页
        Cookie 也被 `api.trae.cn` / core 主机接受。拿到 userId 后顺手把
        Trae CN 账号建好（已有同账号则复用，不重复建号）；失败只记日志，
        不影响 Coze 自己的刷新 / 积分查询。
        """
        cookie = str(account.get('cookie') or '').strip()
        shared_uid = str(user_id or account.get('userId') or '').strip()
        if not cookie or not shared_uid:
            return
        try:
            from .. import registry  # noqa: PLC0415 —— 延迟取，避免平台注册环
            trae = registry.get('trae')
            sync = getattr(trae, 'sync_shared_cookie', None)
            if sync is None:
                return
            sync(cookie, uid=shared_uid,
                 nickname=str(account.get('nickname') or account.get('name') or ''),
                 email=str(account.get('email') or ''))
        except Exception:  # noqa: BLE001 —— 共享失败不阻断主流程
            logger.warning('sync Coze login to Trae CN failed', exc_info=True)

    # ── 导入 ──────────────────────────────────────────────
    def import_account(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise PlatformError('账号必须是 JSON 对象', status=400,
                                code='invalid_account')
        raw = payload.get('account') if isinstance(payload.get('account'), dict) \
            else payload
        cookie, claw_hint, name_hint = store.parse_credentials(raw)
        if not store.has_session_cookie(cookie):
            raise PlatformError('需要提供 Coze 的 .coze.cn 网页 Cookie（至少含 sessionid）',
                                status=400, code='invalid_account')
        uid_hint = _pick(raw, 'uid', 'user_id', 'userId')
        try:
            uid = store.safe_id(uid_hint or self._resolve_uid(cookie))
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account') from exc

        old = store.read_account(uid) or {}
        account = {
            **old,
            'uid': uid,
            'cookie': cookie,
            'clawId': claw_hint or str(old.get('clawId') or ''),
            'name': name_hint or _pick(raw, 'name')
            or str(old.get('name') or ''),
            'nickname': _pick(raw, 'nickname', 'displayName')
            or str(old.get('nickname') or ''),
            'email': _pick(raw, 'email') or str(old.get('email') or ''),
            'proxy': _pick(raw, 'proxy', 'egress') or str(old.get('proxy') or ''),
            'source': _pick(raw, 'source') or str(old.get('source') or 'manual'),
            'lastRefreshError': '',
            'loginState': '正常',
        }
        self._quota.pop(uid, None)
        return store.public_account(store.save_account(account))

    def _resolve_uid(self, cookie: str) -> str:
        for account in store.list_accounts():
            existing = str(account.get('uid') or '')
            if existing and store.normalize_cookie(
                    account.get('cookie')) == store.normalize_cookie(cookie):
                return existing
        return store.derive_uid(cookie)

    def import_from_desktop(self, *, realm: str | None = None) -> dict:
        """一键导入本机 Coze 桌面客户端里已登录的账号。

        桌面端把 Cookie 用 Chromium v10/v11 AES-256-GCM 加密写在
        `%APPDATA%\\Coze\\Network\\Cookies`，master key 在同目录 `Local State`
        的 `os_crypt.encrypted_key`（Windows 下由 DPAPI 保护）。这里只读不写，逐
        账号解密后按普通导入落盘；版本 `realm` 被忽略（单区域平台）。
        """
        from . import desktop  # noqa: PLC0415 —— desktop 只被这条路径使用

        imported: list[dict] = []
        failed: list[dict] = []
        for account in desktop.read_accounts():
            account['source'] = 'desktop'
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
        """登录器「从本机导入」：解用户电脑上传的 Coze Cookie 库与 DPAPI 主密钥。

        与 `import_from_desktop` 的区别只在**文件从哪来**：那条路径读的是
        token-farm 所在机器，这里读的是用户电脑（经登录器上传）。登录器只做
        机器绑定的 DPAPI 解包，AES-GCM 与 Cookie 语义都在 `desktop.read_bundle`。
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

        Coze 桌面端（Electron 1.x）的 Cookie 库是 Chromium 的 DPAPI +
        AES-256-GCM：DPAPI 只能在用户那台机器上解，所以清单里除了 `Cookies`
        还带上 `Local State`，并要求登录器把里面的 `os_crypt.encrypted_key`
        用 DPAPI 解开后以 `master-key` 发上来（`dpapi` 段）。`Local State` 本身
        不必上传（`send: False`），AES-GCM 解密仍在服务端。
        `COZE_USER_DATA_DIR` 是官方的用户目录覆盖；Coze 是平铺布局
        （`%APPDATA%\\Coze\\Network\\Cookies`），没有 `Default` / `Profile *`。
        """
        from . import desktop  # noqa: PLC0415

        base = '%APPDATA%/Coze'
        cookie_rel = desktop.COOKIE_REL.as_posix()
        return {
            'files': [
                {'name': 'Cookies', 'path': f'{base}/{cookie_rel}',
                 'env': 'COZE_USER_DATA_DIR', 'subdir': 'Network'},
                # 只用来解 DPAPI 主密钥，不上传。
                {'name': desktop.LOCAL_STATE_NAME,
                 'path': f'{base}/{desktop.LOCAL_STATE_NAME}',
                 'env': 'COZE_USER_DATA_DIR', 'send': False},
            ],
            'dpapi': [
                {'file': desktop.LOCAL_STATE_NAME,
                 'key_path': 'os_crypt.encrypted_key', 'out': 'master-key'},
            ],
        }

    def delete_account(self, account_id: str) -> bool:
        self._quota.pop(str(account_id or ''), None)
        return store.delete_account(account_id)

    # ── 刷新 / 探活 ───────────────────────────────────────
    async def refresh_account(self, account_id: str, *,
                              force: bool = False) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        auth = self._auth(account)
        if not auth['cookie']:
            raise PlatformError('Coze 账号缺少 Cookie', status=401,
                                code='login_expired')
        proxy = self._proxy_for(account)
        patch: dict[str, Any] = {'refreshedAt': store.iso_from_epoch(time.time())}
        try:
            info = await client.probe_login(auth, proxy=proxy,
                                            timeout=runtime_settings.credits_timeout(
                                                self.name))
        except PlatformError as exc:
            patch['loginState'] = '登录已失效' if exc.status == 401 else '异常'
            patch['lastRefreshError'] = exc.message[:200]
            saved = store.patch_account(uid, patch)
            if exc.status == 401:
                raise
            return store.public_account(saved)
        patch['loginState'] = '正常'
        patch['lastRefreshError'] = ''
        if info.get('user_id') and not str(account.get('userId') or ''):
            patch['userId'] = info['user_id']
        if info.get('name') and not str(account.get('name') or ''):
            patch['name'] = info['name']
        if info.get('email') and not str(account.get('email') or ''):
            patch['email'] = info['email']
        # clawId 缺省时从 agent/list 的 is_main 条目补出来。
        if not str(account.get('clawId') or ''):
            try:
                agents = await client.fetch_agents(
                    auth, proxy=proxy,
                    timeout=runtime_settings.credits_timeout(self.name))
                main = next((a for a in agents if a.get('is_main')), None)
                claw = _pick(main or {}, 'claw_id', 'agent_id', 'id')
                if claw:
                    patch['clawId'] = claw
            except PlatformError:
                pass
        saved = store.patch_account(uid, patch)
        self._sync_trae_shared(saved)
        return store.public_account(saved)

    # ── 任务 ──────────────────────────────────────────────
    async def checkin(self, account_id: str) -> dict:
        """每日登录积分（签到）。

        上游把查询与领取合成一个端点（桌面端「立即领取」也只调它），
        到账判据是响应里 `activity_grant_infos[]` 的 `granted_today` /
        `granted_this_time`；领取后让积分缓存失效，下一次查询重新打上游。
        """
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        auth = self._auth(account)
        if not auth['cookie']:
            raise PlatformError('Coze 账号缺少 Cookie', status=401,
                                code='login_expired')
        out = await client.claim_daily_reward(
            auth, proxy=self._proxy_for(account),
            timeout=runtime_settings.credits_timeout(self.name))
        ok = bool(out.get('ok'))
        already = bool(out.get('already'))
        earned = max(0, int(out.get('earned_credit') or 0)) if ok else 0
        reward = int(out.get('reward') or 0)
        message = str(out.get('message') or '')
        # 签到会改变积分：让下一次查询重新去上游取，而不是用缓存里的旧值。
        self._quota.pop(uid, None)
        try:
            store.patch_account(uid, {
                'checkin': {
                    'last_at': int(time.time()),
                    'last_result': ('already' if already else
                                    ('ok' if ok else 'error')),
                    'reward': reward,
                    'checked_day': _today() if ok else '',
                    'message': message[:200],
                },
            })
        except (FileNotFoundError, ValueError, OSError):
            pass
        return {
            'ok': ok,
            'checked_in': bool(out.get('checked_in')),
            'already': already,
            'credits': 0,
            'earned_credit': 0 if already else earned,
            'reward': reward,
            'message': message or ('今日已领取每日登录积分' if already else
                                   ('每日登录积分领取成功' if ok else '领取失败')),
            'uid': uid,
            'realm': store.STORE.realm,
        }

    # ── 额度 / 用量 ───────────────────────────────────────
    async def credits(self, account_id: str) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        cached = self._quota.get(uid)
        if cached and cached[0] > time.time():
            return cached[1]
        try:
            account_type = int(account.get('accountType')
                               or C.ACCOUNT_TYPE_PERSONAL)
        except (TypeError, ValueError):
            account_type = C.ACCOUNT_TYPE_PERSONAL
        usage = await client.fetch_credit_balance(
            self._auth(account), account_type=account_type,
            enterprise_id=str(account.get('enterpriseId') or ''),
            proxy=self._proxy_for(account),
            timeout=runtime_settings.credits_timeout(self.name))
        # 首次查询可能借 `/passport/account/info/v2/` 现查 user_id_str；
        # 顺手记到账号上，后续不必重复探活。
        coze_uid = str(usage.get('account_id') or '')
        synced = account
        if coze_uid and coze_uid != str(account.get('userId') or ''):
            try:
                store.patch_account(uid, {'userId': coze_uid})
                synced = store.read_account(uid) or {**account, 'userId': coze_uid}
            except (FileNotFoundError, ValueError, OSError):
                pass
        # 首次拿到 user_id_str 就把同一份 Cookie 共享给 Trae CN（同一账号、
        # 同一积分池）；已有同账号时内部会复用，不重复建号。
        self._sync_trae_shared(synced, coze_uid)
        total = float(usage.get('total') or 0)
        remain = float(usage.get('remaining') or 0)
        used = float(usage.get('used') or 0)
        expiries = usage.get('expires') or []
        cstate = account.get('checkin')
        checked_in = (isinstance(cstate, dict)
                      and str(cstate.get('checked_day') or '') == _today())
        out = {
            'uid': uid,
            'realm': store.STORE.realm,
            # 与 Trae 同一钱包时保留小数（2820.27 不能被四舍五入成 2820，
            # 否则两边页面展示对不上）；整数值仍回 int，与既有口径一致。
            'credits': (int(remain) if float(remain).is_integer()
                        else round(remain, 2)),
            'remain': remain,
            'limit': total if total > 0 else None,
            'used': used,
            'unit': 'credits',
            'expires': expiries,
            'next_expire_at': expiries[0]['expire_at'] if expiries else None,
            'checkin_credits': None,
            'checked_in': checked_in,
            'checkin_included': True,
            'shared_uid': coze_uid or str(account.get('userId') or ''),
            'source': 'coze/credit_balance',
        }
        self._quota[uid] = (time.time() + runtime_settings.credits_ttl(self.name), out)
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
            out['errors'].append({'endpoint': 'credit_balance',
                                  'code': exc.code,
                                  'message': exc.message})
        else:
            out['session_usage'] = {'available': snap['remain'],
                                    'at': int(time.time())}
            out['entitlement'] = {'quota_known': True,
                                  'remaining': snap['remain'],
                                  'total': snap['limit']}
        return out

    # ── 网关 ──────────────────────────────────────────────
    def _models_auth(self) -> dict | None:
        return super()._models_auth()

    async def chat(self, model: str, body: dict,
                   ctx: ChatContext | None = None) -> PlatformChat:
        return await self._chat_accounts(model, body)

    async def _chat_accounts(self, model: str, body: dict) -> PlatformChat:
        wrapper_model = f'{self.model_prefix}{model}'
        runtime = runtime_settings.load(self.name)
        affinity = affinity_key(body) if runtime['session_affinity'] else ''
        if affinity:
            self._affinity.set_ttl(runtime['session_affinity_ttl'])
        candidates = self._candidates(affinity)
        if not candidates:
            raise PlatformError('没有可用的 Coze 账号（请先导入网页 Cookie）',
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
                        f'Coze 账号并发已满（单账号上限 '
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
        raise last_error or PlatformError('Coze 账号均不可用', status=503,
                                          code='no_account')

    def _mark_expired(self, uid: str, message: str = '') -> None:
        try:
            store.patch_account(uid, {'loginState': '登录已失效',
                                      'lastRefreshError': str(message or '')[:200]})
        except (FileNotFoundError, ValueError, OSError):
            pass

    async def _chat_once(self, account: dict, model: str, body: dict,
                         wrapper_model: str, *, proxy: str | None,
                         runtime: dict) -> PlatformChat:
        uid = str(account.get('uid') or '')
        auth = self._auth(account)
        payload = dict(body or {})
        payload['model'] = model
        data = await client.chat(auth, payload, proxy=proxy,
                                 timeout=runtime['request_timeout'])
        if not body.get('stream'):
            return PlatformChat(payload=data, usage=dict(data.get('usage') or {}),
                                model=wrapper_model, account_hint=uid,
                                realm=store.STORE.realm)

        text = ''
        choices = data.get('choices') if isinstance(data.get('choices'), list) else []
        if choices and isinstance(choices[0], dict):
            message = choices[0].get('message') or {}
            if isinstance(message, dict):
                text = str(message.get('content') or '')
        chunks = client.to_chunks(text, model)
        usage: dict = dict(data.get('usage') or {})

        async def stream() -> AsyncIterator[dict]:
            for chunk in chunks:
                yield chunk

        return PlatformChat(stream=stream(), usage=usage, model=wrapper_model,
                            account_hint=uid, realm=store.STORE.realm)


adapter = CozeAdapter()
