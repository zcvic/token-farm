"""Tabbit 平台适配器。

与 BAILU / MoBook 同构：本文件只负责**策略**，协议在 `client.py`。

  · 选号 / 并发 / 目录由 `GatewayAdapter` 提供；
  · 只有一种凭据：`token`（JWT / 整段 Cookie），对话、目录、用量、签到都用它；
  · 网页登录是「打开登录页 + 粘贴 Cookie / 会话」：上游登录页有滑块验证，没有
    可在纯服务端完成的短信 / 设备码流程（见 `login.py`）；
  · 对话是三步自定义 SSE，由 `client.open_chat` 翻译成 OpenAI chunk；
  · 签到是桌面宠物活动，结果按 `sign_in_result` 原话归类，没见过的词如实报失败。

Tabbit 单区域平台（`realm_aware=False`），但账号分国内站 / 国际站，站点记在账号
的 `site` 字段里。
"""
from __future__ import annotations

import time
from typing import Any

from .. import settings as runtime_settings
from ..base import PlatformError
from ..gateway import GatewayAdapter
from . import catalog, client, constants as C, store

_SIGNED = {'signed', 'success', 'signed_in'}
_ALREADY = {'already_signed', 'already', 'duplicate'}


def _pick(raw: dict, *keys: str) -> str:
    for key in keys:
        value = raw.get(key)
        if value not in (None, ''):
            return str(value).strip()
    return ''


def _today() -> str:
    return time.strftime('%Y-%m-%d')


def _normalize_site(value: object) -> str:
    text = str(value or '').strip().lower()
    if not text:
        return ''
    if '://' in text:
        text = text.split('://', 1)[1]
    host = text.split('/', 1)[0]
    for site in C.SITES:
        if host == site.split('://', 1)[1]:
            return site
    return ''


def _percent(payload: dict) -> float | None:
    raw = payload.get('usage_percentage')
    try:
        return float(str(raw).replace('%', '').strip())
    except (TypeError, ValueError):
        return None


def _reward_of(row: object) -> int:
    """从签到结果里取奖励数（可能是数字，也可能嵌在 amount/credit 里）。"""
    if not isinstance(row, dict):
        return 0
    for key in ('usage_reward_result', 'reward_result', 'reward'):
        reward = row.get(key)
        if reward is None:
            continue
        if isinstance(reward, (int, float)) and not isinstance(reward, bool):
            return int(reward)
        if isinstance(reward, dict):
            for field in ('amount', 'credit', 'value', 'quota', 'count'):
                value = reward.get(field)
                try:
                    return int(float(value))
                except (TypeError, ValueError):
                    continue
    return 0


class TabbitAdapter(GatewayAdapter):
    name = 'tabbit'
    label = 'Tabbit'
    store = store.STORE
    client = client
    catalog = catalog
    C = C

    supports_checkin = True
    supports_cookie_import = True
    supports_key_import = True
    supports_web_login = True
    supports_desktop_import = True
    realm_aware = False
    # 两站（.com / .ai）账号库独立，但界面没有版本切换，默认指 .com。
    homepage = 'https://web.tabbit.com'

    def __init__(self) -> None:
        super().__init__()
        self._credits: dict[str, tuple[float, dict]] = {}

    # ── 凭据 ──────────────────────────────────────────────
    def _auth(self, account: dict) -> dict:
        return {
            'key': str(account.get('token') or '').strip(),
            'userId': str(account.get('userId') or '').strip(),
            'site': str(account.get('site') or '').strip(),
        }

    def _credential(self, account: dict) -> str:
        return str(account.get('token') or '').strip()

    def checkin_eligible(self, account: dict) -> bool:
        # 批量签到传进来的是 `public_account`（没有明文 token），所以除了读原文
        # 凭据，还要认 `has_token` / `has_console_token` 能力位。
        return bool(self._credential(account)
                    or account.get('has_token') is True
                    or account.get('has_console_token') is True)

    # ── 导入 ──────────────────────────────────────────────
    def import_account(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise PlatformError('账号必须是 JSON 对象', status=400,
                                code='invalid_account')
        raw = payload.get('account') if isinstance(payload.get('account'), dict) \
            else payload
        token_raw = _pick(raw, 'token', 'cookie', 'key', 'access', 'session')
        if not token_raw:
            raise PlatformError('需要提供 Tabbit 的 token（JWT 或整段 Cookie）',
                                status=400, code='invalid_account')
        token, uid_from_token, site = store.parse_credentials(token_raw)
        if not token:
            raise PlatformError('没有解析出 token', status=400,
                                code='invalid_account')
        uid_hint = _pick(raw, 'uid', 'userId', 'user_id') or uid_from_token
        try:
            uid = store.safe_id(uid_hint or self._resolve_uid(token))
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account') from exc

        old = store.read_account(uid) or {}
        account = {
            **old,
            'uid': uid,
            'token': token,
            'userId': uid_hint or str(old.get('userId') or ''),
            'site': _normalize_site(_pick(raw, 'site')) or site
            or str(old.get('site') or ''),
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

    def _resolve_uid(self, token: str) -> str:
        for account in store.list_accounts():
            existing = str(account.get('uid') or '')
            if existing and str(account.get('token') or '') == token:
                return existing
        return store.uid_of_token(token) or store.derive_uid(token)

    # ── 从本机客户端导入 ──────────────────────────────────
    def import_from_desktop(self, *, realm: str | None = None) -> dict:
        """从本机 Tabbit 浏览器导入已登录的两个站点账号（只读 Cookie 库）。

        接口返回结构和手工导入一致。某个站点没登录 / 解密失败只是跳过，不会
        让整次导入报红；一个站点都没登录时返回空列表，由前端提示用户先在
        客户端里登录。
        """
        from . import desktop  # noqa: PLC0415 —— 只在此处加载 Windows 相关依赖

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
        """登录器「从本机导入」：解用户电脑上传的 Tabbit Cookie 库与 DPAPI 主密钥。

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

        Tabbit 浏览器的 Cookie 库是 Chromium 的 DPAPI + AES-256-GCM：DPAPI
        只能在用户那台机器上解，所以清单里除了 `Cookies` 还带上 `Local State`，
        并要求登录器把里面的 `os_crypt.encrypted_key` 用 DPAPI 解开后以
        `master-key` 发上来（`dpapi` 段）。`Local State` 本身不必上传
        （`send: False`），AES-GCM 解密仍在服务端。
        `TABBIT_USER_DATA_DIR` 是官方的 User Data 目录覆盖。
        """
        from . import desktop  # noqa: PLC0415

        base = '%LOCALAPPDATA%/Tabbit Browser/User Data'
        cookie_rel = desktop.COOKIE_REL.as_posix()
        legacy_rel = desktop.LEGACY_COOKIE_REL.as_posix()
        return {
            'files': [
                {'name': 'Cookies', 'path': f'{base}/Default/{cookie_rel}',
                 'env': 'TABBIT_USER_DATA_DIR', 'subdir': 'Default/Network'},
                {'name': 'Cookies', 'path': f'{base}/Profile */{cookie_rel}',
                 'env': 'TABBIT_USER_DATA_DIR', 'subdir': 'Profile */Network'},
                {'name': 'Cookies', 'path': f'{base}/Default/{legacy_rel}',
                 'env': 'TABBIT_USER_DATA_DIR', 'subdir': 'Default'},
                {'name': 'Cookies', 'path': f'{base}/Profile */{legacy_rel}',
                 'env': 'TABBIT_USER_DATA_DIR', 'subdir': 'Profile *'},
                # 只用来解 DPAPI 主密钥，不上传。
                {'name': desktop.LOCAL_STATE_NAME,
                 'path': f'{base}/{desktop.LOCAL_STATE_NAME}',
                 'env': 'TABBIT_USER_DATA_DIR', 'send': False},
            ],
            'dpapi': [
                {'file': desktop.LOCAL_STATE_NAME,
                 'key_path': 'os_crypt.encrypted_key', 'out': 'master-key'},
            ],
        }

    # ── 网页登录 ──────────────────────────────────────────
    def login_start(self, *, realm: str | None = None,
                    mode: str | None = None) -> dict:
        """发起网页登录：返回登录页地址，前端打开后由用户粘贴 Cookie。"""
        from . import login as loginmod  # noqa: PLC0415 —— login 反向依赖 adapter
        return loginmod.start(realm, mode or '')

    def login_poll(self, login_id: str) -> dict:
        from . import login as loginmod  # noqa: PLC0415
        return loginmod.poll(login_id)

    def login_cancel(self, login_id: str) -> bool:
        from . import login as loginmod  # noqa: PLC0415
        return loginmod.cancel(login_id)

    def login_submit_callback(self, login_id: str, callback: str) -> dict:
        """把登录页复制出来的 Cookie / 会话 JSON 粘回来完成登录。"""
        from . import login as loginmod  # noqa: PLC0415
        return loginmod.submit_callback(login_id, callback)

    # ── 刷新 / 探活 ───────────────────────────────────────
    async def refresh_account(self, account_id: str, *,
                              force: bool = False) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        token = self._credential(account)
        if not token:
            raise PlatformError('Tabbit 账号缺少 token', status=401,
                                code='login_expired')
        timeout = runtime_settings.credits_timeout(self.name)
        patch: dict[str, Any] = {'refreshedAt': store.iso_from_epoch(time.time())}
        try:
            _, site = await client.fetch_usage(
                self._auth(account), proxy=self._proxy_for(account),
                timeout=timeout)
        except PlatformError as exc:
            if exc.status == 401:
                patch['loginState'] = '登录已失效'
                patch['lastRefreshError'] = exc.message[:200]
                store.patch_account(uid, patch)
                raise
            raise
        else:
            patch['loginState'] = '正常'
            patch['lastRefreshError'] = ''
            if site and site != str(account.get('site') or ''):
                patch['site'] = site
        try:
            info = await client.fetch_base_info(
                self._auth(account), proxy=self._proxy_for(account),
                timeout=timeout)
        except PlatformError:
            info = {}
        if isinstance(info, dict):
            nickname = _pick(info, 'nickname', 'nick_name', 'name')
            if nickname and not str(account.get('nickname') or ''):
                patch['nickname'] = nickname
            email = _pick(info, 'email')
            if email and not str(account.get('email') or ''):
                patch['email'] = email
        saved = store.patch_account(uid, patch)
        return store.public_account(saved)

    # ── 签到 ──────────────────────────────────────────────
    async def checkin(self, account_id: str) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        if not self._credential(account):
            raise PlatformError('该账号没有 token，无法签到', status=400,
                                code='no_cookie')
        timeout = runtime_settings.credits_timeout(self.name)
        proxy = self._proxy_for(account)
        status = await client.signin_status(self._auth(account), proxy=proxy,
                                            timeout=timeout)
        rows = status.get('results') if isinstance(status, dict) else None
        row = rows[0] if isinstance(rows, list) and rows else None
        if not isinstance(row, dict):
            message = 'Tabbit 没有可用的签到活动'
            self._write_checkin(uid, ok=False, reward=0, message=message)
            return self._result(uid, ok=False, already=False, reward=0,
                                message=message)
        if row.get('activity_open') is False:
            message = 'Tabbit 的签到活动未开放'
            self._write_checkin(uid, ok=False, reward=0, message=message)
            return self._result(uid, ok=False, already=False, reward=0,
                                message=message)
        if row.get('signed_today') is True:
            message = '今日已签到'
            self._write_checkin(uid, ok=True, reward=0, message=message)
            return self._result(uid, ok=True, already=True, reward=0,
                                message=message)

        result = await client.signin(self._auth(account), proxy=proxy,
                                     timeout=timeout)
        answered_rows = result.get('results') if isinstance(result, dict) else None
        answered = (answered_rows[0] if isinstance(answered_rows, list)
                    and answered_rows else {})
        answered = answered if isinstance(answered, dict) else {}
        word = str(answered.get('sign_in_result') or '').lower()
        reward = _reward_of(answered) or _reward_of(row)
        if word in _SIGNED:
            message = '签到成功'
            self._write_checkin(uid, ok=True, reward=reward, message=message)
            self._credits.pop(uid, None)
            return self._result(uid, ok=True, already=False, reward=reward,
                                message=message)
        if word in _ALREADY:
            message = '今日已签到'
            self._write_checkin(uid, ok=True, reward=0, message=message)
            return self._result(uid, ok=True, already=True, reward=0,
                                message=message)
        if not word:
            message = 'Tabbit 的签到没有返回结果'
        else:
            message = f'Tabbit 拒绝了签到：{answered.get("sign_in_result")}'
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
        if not self._credential(account):
            raise PlatformError('该账号没有 token，无法查询用量', status=400,
                                code='no_cookie')
        cached = self._credits.get(uid)
        if cached and cached[0] > time.time():
            return cached[1]
        payload, _ = await client.fetch_usage(
            self._auth(account), proxy=self._proxy_for(account),
            timeout=runtime_settings.credits_timeout(self.name))
        used = _percent(payload)
        remaining = None if used is None else max(0.0, 100.0 - used)
        cstate = account.get('checkin')
        checked_in = (isinstance(cstate, dict)
                      and str(cstate.get('checked_day') or '') == _today())
        out = {
            'uid': uid,
            'realm': store.STORE.realm,
            'credits': int(round(remaining)) if remaining is not None else 0,
            'remain': remaining,
            'limit': 100,
            'used': used,
            'unit': 'credits',
            'expires': [],
            'next_expire_at': None,
            'checkin_credits': None,
            'checked_in': checked_in,
            'checkin_included': True,
            'source': 'tabbit/usage',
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
        try:
            snap = await self.credits(account_id)
        except PlatformError as exc:
            out['errors'].append({'endpoint': 'usage',
                                  'code': exc.code,
                                  'message': exc.message})
        else:
            out['session_usage'] = {'available': snap['remain'],
                                    'at': int(time.time())}
            out['entitlement'] = {'quota_known': snap['remain'] is not None,
                                  'remaining': snap['remain']}
        return out


adapter = TabbitAdapter()
