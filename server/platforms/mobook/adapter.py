"""MoBook（墨宝）平台适配器。

与 BAILU / Discovery 同构：本文件只负责**策略**，协议在 `client.py`。

  · 选号 / 并发 / 目录由 `GatewayAdapter` 提供；
  · 对话两条链路，按凭据自动选：账号级 API Key 走模型网关；只有网页
    Cookie（`_tk` + `_uid`）时走网页智能体会话（一问一答，无工具 / 图片）；
  · 墨滴积分与签到只认网页 Cookie；
  · 目录以网页在售清单（`/modelgw/v1/model-show`，带倍率）为准。

MoBook 单区域平台（`realm_aware=False`）。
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


def _rate(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


class MoBookAdapter(GatewayAdapter):
    name = 'mobook'
    label = 'MoBook（墨宝）'
    store = store.STORE
    client = client
    catalog = catalog
    C = C

    supports_checkin = True
    supports_web_login = False
    supports_cookie_import = True
    supports_key_import = True
    supports_desktop_import = True
    import_fields = ('key', 'cookie')
    realm_aware = False
    homepage = 'https://mobook.me/login'

    def __init__(self) -> None:
        super().__init__()
        self._credits: dict[str, tuple[float, dict]] = {}

    # ── 凭据 ──────────────────────────────────────────────
    def _auth(self, account: dict) -> dict:
        """客户端认的凭据：`key` 走模型网关，`tk`/`uid` 走网页接口与会话。

        网页公共 appKey 被误存进 apiKey 时不当成账号 Key（否则走网关必 401），
        鉴权形状里把 key 置空，让 client 回落到网页会话。
        """
        tk, uid = self._tk_uid(account)
        raw_key = str(account.get('apiKey') or '').strip()
        return {'key': raw_key if C.is_account_key(raw_key) else '',
                'tk': tk, 'uid': uid}

    def _credential(self, account: dict) -> str:
        """「能不能对话」的判据：有效 API Key 与网页 Cookie 都算。"""
        raw_key = str(account.get('apiKey') or '').strip()
        return (raw_key if C.is_account_key(raw_key) else '') \
            or self._tk_uid(account)[0]

    @staticmethod
    def _cookie_of(account: dict) -> str:
        return str(account.get('cookie') or '').strip()

    def _tk_uid(self, account: dict) -> tuple[str, str]:
        return store.parse_session(self._cookie_of(account))

    def checkin_eligible(self, account: dict) -> bool:
        if self._cookie_of(account):
            return True
        return account.get('has_console_token') is True

    # ── 模型目录 ──────────────────────────────────────────
    def _public_model(self, raw: dict) -> dict:
        """在网关骨架的字段上补 MoBook 的两处差异。

        · `credit_ratio`：网页 `model-show` 的 `multiplier` 就是「每 Token 扣
          多少墨滴」，界面上按倍率展示与排序；
        · `tool_call`：网页智能体会话是一问一答，没有工具调用通道，声明成
          True 会让客户端发出它必然丢掉的 tools 参数。
        """
        out = super()._public_model(raw)
        out['credit_ratio'] = _rate(raw.get('multiplier'))
        out['tool_call'] = False
        return out

    def _models_account(self) -> dict | None:
        """拉目录用哪个账号：优先有网页 Cookie 的（目录在网页接口上）。"""
        accounts = [a for a in self.store.list_accounts()
                    if not self.store.is_disabled(a) and self._credential(a)]
        accounts.sort(key=lambda a: 0 if self._tk_uid(a)[0] else 1)
        return accounts[0] if accounts else None

    async def _live_models(self, *, refresh: bool = False) -> list[dict]:
        """目录以网页在售清单为准（带倍率），与参考实现同口径。

        模型网关的 `/v1/models` 有 62 个 id，混着已下架模型与历史别名；把它当
        目录下发正是「客户端选到 `deepseek-v3` 然后必报错」的来源。所以只有
        网页清单拿不到时才退回内置快照（由 `list_models` 处理）。
        """
        timeout = 45 if refresh else runtime_settings.catalog_timeout(self.name)
        account = self._models_account()
        if account is None:
            return []
        try:
            proxy = self._proxy_for(account)
        except PlatformError:
            proxy = None
        tk, uid = self._tk_uid(account)
        if not tk:
            return []
        try:
            show = await client.fetch_model_show(tk, uid, proxy=proxy,
                                                 timeout=timeout)
        except PlatformError:
            return []
        return catalog.curated(show)

    # ── 导入 ──────────────────────────────────────────────
    def import_account(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise PlatformError('账号必须是 JSON 对象', status=400,
                                code='invalid_account')
        raw = payload.get('account') if isinstance(payload.get('account'), dict) \
            else payload
        api_key = store.normalize_key(
            _pick(raw, 'apiKey', 'api_key', 'key', 'secret'))
        # 网页前端公共常量不是账号 Key：拒绝它单独作为凭据，避免存进去后
        # 对话误走模型网关 401。导出文件里带着它是历史脏数据，导入时清成空，
        # 让账号回落到可用的网页会话。
        if api_key and not C.is_account_key(api_key):
            api_key = ''
        cookie = store.normalize_cookie(
            _pick(raw, 'cookie', 'tk', 'token', 'session', 'console_token'))
        if not api_key and not cookie:
            raise PlatformError('需要提供 MoBook API Key 或网页 Cookie',
                                status=400, code='invalid_account')
        tk, uid_from_cookie = store.parse_session(cookie) if cookie else ('', '')
        if cookie and not uid_from_cookie:
            raise PlatformError(
                '只给 _tk 不够：请粘贴整段 Cookie（_tk=…; _uid=…），_uid 在'
                '同一个 Cookie 里', status=400, code='invalid_account')
        try:
            uid = store.safe_id(
                _pick(raw, 'uid') or self._resolve_uid(api_key, cookie))
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account') from exc

        old = store.read_account(uid) or {}
        account = {
            **old,
            'uid': uid,
            'apiKey': api_key or str(old.get('apiKey') or ''),
            'cookie': cookie or str(old.get('cookie') or ''),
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

    def _resolve_uid(self, api_key: str, cookie: str) -> str:
        for account in store.list_accounts():
            existing = str(account.get('uid') or '')
            if not existing:
                continue
            if api_key and str(account.get('apiKey') or '') == api_key:
                return existing
            if cookie and str(account.get('cookie') or '') == cookie:
                return existing
        return store.derive_uid(api_key or cookie)

    # ── 从本机客户端导入 ──────────────────────────────────
    def import_from_desktop(self, *, realm: str | None = None) -> dict:
        """一键导入本机 MoBook 桌面端已登录的 Cookie 与 API Key（只读）。

        接口返回结构与手工导入一致。客户端没装 / 没登录 / 解密失败都只是返回
        空列表，由前端提示用户先在客户端里登录，而不是把整次导入报红。
        `realm` 只为符合路由的统一签名（MoBook 是单区域平台，忽略）。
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
            'sources': desktop.storage_paths(),
            'imported': imported,
            'failed': failed,
        }

    def import_local_bundle(self, files: object) -> dict:
        """登录器「从本机导入」：解用户电脑上传的 Cookie 库 + DPAPI 主密钥 + YAML。

        与 `import_from_desktop` 的区别只在**文件从哪来**：那条路径读的是
        token-farm 所在机器，这里读的是用户电脑（经登录器上传）。登录器只做
        机器绑定的 DPAPI 解包，AES-GCM 与 Cookie / YAML 语义都在
        `desktop.read_bundle`。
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

        MoBook 桌面端有两份凭据：Cookie 库在 `Partitions\\ai\\Network\\Cookies`
        （Chromium DPAPI + AES-256-GCM，需 `Local State` 解主密钥），API Key 在
        明文 `.mobook-harness\\.credentials.yaml`。两份都可能有，所以清单里都列：
        Cookie 库走 `dpapi` 段（主密钥在用户机器解，AES-GCM 仍在服务端），
        YAML 原样上传。`MOBOOK_USER_DATA_DIR` 可覆盖 `%APPDATA%\\mobook`。
        """
        from . import desktop  # noqa: PLC0415

        base = '%APPDATA%/mobook'
        cookie_rel = desktop.COOKIE_REL.as_posix()
        return {
            'files': [
                {'name': 'Cookies', 'path': f'{base}/{cookie_rel}',
                 'env': 'MOBOOK_USER_DATA_DIR',
                 'subdir': 'Partitions/ai/Network'},
                {'name': 'Cookies',
                 'path': f'{base}/{desktop.LEGACY_COOKIE_REL.as_posix()}',
                 'env': 'MOBOOK_USER_DATA_DIR'},
                # 只用来解 DPAPI 主密钥，不上传。
                {'name': desktop.LOCAL_STATE_NAME,
                 'path': f'{base}/{desktop.LOCAL_STATE_NAME}',
                 'env': 'MOBOOK_USER_DATA_DIR', 'send': False},
                # 明文 YAML 里的账号 API Key（dcg-sk-…），直接上传。
                {'name': desktop.CREDENTIALS_FILE,
                 'path': f'~/{desktop.HARNESS_DIR}/{desktop.CREDENTIALS_FILE}'},
            ],
            'dpapi': [
                {'file': desktop.LOCAL_STATE_NAME,
                 'key_path': 'os_crypt.encrypted_key', 'out': 'master-key'},
            ],
        }

    # ── 刷新 / 探活 ───────────────────────────────────────
    async def refresh_account(self, account_id: str, *,
                              force: bool = False) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        raw_key = str(account.get('apiKey') or '').strip()
        # 只认真正的账号 Key：网页 appKey 公共常量与 `_tk` 都不能拿去调模型
        # 网关（会得到假的 401）。`_credential` 把 Cookie 算作可对话凭据，但
        # 网关探活只看 Key。
        api_key = raw_key if C.is_account_key(raw_key) else ''
        tk, u = self._tk_uid(account)
        if not api_key and not tk:
            raise PlatformError('MoBook 账号缺少 API Key / 网页 Cookie',
                                status=401, code='login_expired')
        timeout = runtime_settings.credits_timeout(self.name)
        patch: dict[str, Any] = {'refreshedAt': store.iso_from_epoch(time.time())}
        # 只有网页 Cookie 的账号：借它去取账号级 API Key（网页作用域 40 +
        # 桌面作用域 200）。取到就落盘，后续对话改用模型网关（真流式 /
        # token 用量 / 图片）；取不到就留空，回落网页会话，不算登录失效。
        key_invalid = False
        if not api_key and tk:
            try:
                discovered = await client.fetch_api_key(
                    tk, u, proxy=self._proxy_for(account), timeout=timeout)
            except Exception:  # noqa: BLE001 —— 取不到 Key 不该让探活失败
                discovered = ''
            if C.is_account_key(discovered):
                api_key = discovered
                patch['apiKey'] = discovered
        if api_key:
            try:
                await client.fetch_models({'key': api_key},
                                          proxy=self._proxy_for(account),
                                          timeout=timeout)
            except PlatformError as exc:
                if exc.status == 401:
                    key_invalid = True
                    patch['loginState'] = '登录已失效'
                    patch['lastRefreshError'] = exc.message[:200]
            else:
                patch['loginState'] = '正常'
                patch['lastRefreshError'] = ''

        cookie_invalid = False
        if tk:
            try:
                user = await client.fetch_user(tk, u,
                                               proxy=self._proxy_for(account),
                                               timeout=timeout)
            except PlatformError as exc:
                cookie_invalid = exc.status == 401
                patch['consoleState'] = 'expired' if cookie_invalid else 'error'
                patch['consoleError'] = exc.message[:200]
                if not api_key:
                    patch['loginState'] = '登录已失效'
                    patch['lastRefreshError'] = exc.message[:200]
            else:
                patch['consoleState'] = 'ok'
                patch['consoleError'] = ''
                nickname = str(user.get('name') or '')
                if nickname and not str(account.get('nickname') or ''):
                    patch['nickname'] = nickname
                mobile = str(user.get('mobile') or '')
                if mobile and not str(account.get('name') or ''):
                    patch['name'] = mobile

        saved = store.patch_account(uid, patch)
        if key_invalid or (cookie_invalid and not api_key):
            raise PlatformError(patch.get('lastRefreshError') or 'MoBook 凭据已失效',
                                status=401, code='login_expired')
        return store.public_account(saved)

    # ── 签到 ──────────────────────────────────────────────
    async def checkin(self, account_id: str) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        tk, u = self._tk_uid(account)
        if not tk:
            raise PlatformError('该账号没有绑定网页 Cookie，无法签到',
                                status=400, code='no_cookie')
        timeout = runtime_settings.credits_timeout(self.name)
        proxy = self._proxy_for(account)
        activity = await client.checkin_activity(tk, u, proxy=proxy,
                                                 timeout=timeout)
        if activity is None:
            return {
                'ok': False, 'checked_in': False, 'already': False,
                'credits': 0, 'earned_credit': 0, 'reward': 0,
                'message': '当前没有进行中的签到活动', 'uid': uid,
                'realm': store.STORE.realm,
            }
        if activity['claimedToday']:
            message = '今日已签到'
            self._write_checkin(uid, ok=True, reward=0, message=message)
            return {
                'ok': True, 'checked_in': True, 'already': True,
                'credits': 0, 'earned_credit': 0, 'reward': 0,
                'message': message, 'uid': uid, 'realm': store.STORE.realm,
            }

        try:
            await client.claim_checkin(tk, u, activity['activityId'],
                                       proxy=proxy, timeout=timeout)
        except PlatformError as exc:
            if exc.status == 401:
                store.patch_account(uid, {'loginState': '登录已失效',
                                          'consoleState': 'expired'})
            self._write_checkin(uid, ok=False, reward=0, message=exc.message)
            raise

        reward = int(activity.get('dailyAmount') or 0)
        message = '签到成功'
        self._write_checkin(uid, ok=True, reward=reward, message=message)
        self._credits.pop(uid, None)
        return {
            'ok': True, 'checked_in': True, 'already': False,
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
        tk, u = self._tk_uid(account)
        if not tk:
            raise PlatformError('该账号没有绑定网页 Cookie，无法查询墨滴',
                                status=400, code='no_cookie')
        cached = self._credits.get(uid)
        if cached and cached[0] > time.time():
            return cached[1]
        data = await client.fetch_balance(
            tk, u, proxy=self._proxy_for(account),
            timeout=runtime_settings.credits_timeout(self.name))
        cstate = account.get('checkin')
        checked_in = (isinstance(cstate, dict)
                      and str(cstate.get('checked_day') or '') == _today())
        out = {
            'uid': uid,
            'realm': store.STORE.realm,
            'credits': int(data['amount']),
            'remain': data['amount'],
            'limit': None,
            'used': None,
            'unit': 'credits',
            'expires': [],
            'next_expire_at': None,
            'checkin_credits': None,
            'checked_in': checked_in,
            'checkin_included': True,
            'source': 'mobook/point',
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
        if self._tk_uid(account)[0]:
            try:
                snap = await self.credits(account_id)
            except PlatformError as exc:
                out['errors'].append({'endpoint': 'point',
                                      'code': exc.code,
                                      'message': exc.message})
            else:
                out['session_usage'] = {'available': snap['remain'],
                                        'at': int(time.time())}
                out['entitlement'] = {'quota_known': True,
                                     'remaining': snap['remain']}
        if out['session_usage'] is None:
            api_key = str(account.get('apiKey') or '').strip()
            if C.is_account_key(api_key):
                out['entitlement'] = {
                    'quota_known': False,
                    'api_key': store.mask(api_key),
                }
            elif self._tk_uid(account)[0]:
                out['entitlement'] = {
                    'quota_known': False,
                    'session': store.mask(self._cookie_of(account)),
                }
        return out


adapter = MoBookAdapter()
