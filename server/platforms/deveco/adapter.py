"""DevEco Code（华为 DevEco Studio 内置 AI 编码后端）平台适配器。

与 AStudio / Coze 同构：本文件只负责**策略**，协议在 `client.py`。

  · 选号（权重 SWRR + LRU + 会话粘性）与单账号并发闸门由 `GatewayAdapter` 提供；
  · 唯一对话凭据是华为账号的 `accessToken`（Bearer），`jwtToken` 用于换发；
  · 模型目录在线拉取，拉不到时用内置快照；
  · 对话是 OpenAI Chat Completions 形状，`client.py` 负责请求体白名单、思维链
    拆分与 SSE 错误映射；
  · 凭据可以手贴，也可以从本机官方 CLI（`devecocli auth login`）一键读取
    （`desktop.py`：解 AES-256-GCM 的 `token.enc`，只读不写）；
  · 没有签到、没有积分 / 余额接口，`checkin` / `credits` 明确报「不支持」。

DevEco Code 是单区域平台（`realm_aware=False`），模型名前缀 `deveco/`。
"""
from __future__ import annotations

import time
from typing import Any

from .. import settings as runtime_settings
from ..base import PlatformError
from ..gateway import GatewayAdapter
from . import catalog, client, constants as C, desktop, store


def _pick(raw: dict, *keys: str) -> str:
    for key in keys:
        value = raw.get(key)
        if value not in (None, ''):
            return str(value).strip()
    return ''


class DevecoAdapter(GatewayAdapter):
    name = 'deveco'
    label = 'DevEco Code（华为）'
    store = store.STORE
    client = client
    catalog = catalog
    C = C

    supports_checkin = False
    supports_web_login = True
    supports_key_import = True
    supports_cookie_import = False
    supports_desktop_import = True
    import_fields = ('key', 'jwt_token')
    realm_aware = False
    homepage = 'https://developer.huawei.com/consumer/cn/deveco-studio/'

    # ── 凭据 ──────────────────────────────────────────────
    def _auth(self, account: dict) -> dict:
        return {'key': self._credential(account)}

    def _credential(self, account: dict) -> str:
        return store.normalize_key(account.get('accessToken'))

    @staticmethod
    def _jwt_of(account: dict) -> str:
        return store.normalize_key(account.get('jwtToken'))

    # ── 导入 ──────────────────────────────────────────────
    def import_account(self, payload: dict) -> dict:
        """导入账号：accessToken、jwtToken，或两者一起。

        只贴 `jwtToken` 时在导入阶段同步换一次 accessToken（失败不阻断导入，
        账号仍可用「刷新」再试）。只贴 accessToken 时也能对话，过期后重新导入。
        """
        if not isinstance(payload, dict):
            raise PlatformError('账号必须是 JSON 对象', status=400,
                                code='invalid_account')
        raw = payload.get('account') if isinstance(payload.get('account'), dict) \
            else payload

        access = store.normalize_key(
            _pick(raw, 'accessToken', 'access_token', 'key', 'token',
                  'bearer', 'apiKey', 'api_key'))
        jwt = store.normalize_key(
            _pick(raw, 'jwtToken', 'jwt_token', 'jwt'))
        refresh = store.normalize_key(
            _pick(raw, 'refreshToken', 'refresh_token'))
        user_id = _pick(raw, 'userId', 'user_id', 'uid')
        user_name = _pick(raw, 'userName', 'user_name', 'name', 'nickname')

        if not access and not jwt:
            raise PlatformError(
                '需要提供 DevEco Code 的 accessToken，或用于换发的 jwtToken',
                status=400, code='invalid_account')

        refresh_error = ''
        if jwt and not access:
            try:
                info = client.refresh_access_sync(
                    jwt, timeout=runtime_settings.request_timeout(self.name))
            except PlatformError as exc:
                refresh_error = exc.message
            else:
                access = store.normalize_key(info.get('accessToken'))
                refresh = store.normalize_key(info.get('refreshToken')) or refresh
                user_id = _pick(info, 'userId') or user_id
                user_name = _pick(info, 'name', 'userName') or user_name

        try:
            uid = store.safe_id(_pick(raw, 'uid') or self._resolve_uid(
                user_id, jwt, access))
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account') from exc
        old = store.read_account(uid) or {}
        jwt_exp = store.jwt_exp(jwt)
        account = {
            **old,
            'uid': uid,
            'accessToken': access or str(old.get('accessToken') or ''),
            'jwtToken': jwt or str(old.get('jwtToken') or ''),
            'refreshToken': refresh or str(old.get('refreshToken') or ''),
            'userId': user_id or str(old.get('userId') or ''),
            'userName': user_name or str(old.get('userName') or ''),
            'name': _pick(raw, 'name') or str(old.get('name') or ''),
            'nickname': _pick(raw, 'nickname', 'displayName')
            or str(old.get('nickname') or ''),
            'email': _pick(raw, 'email') or str(old.get('email') or ''),
            'proxy': _pick(raw, 'proxy', 'egress') or str(old.get('proxy') or ''),
            'source': _pick(raw, 'source') or str(old.get('source') or 'manual'),
            'jwtExpiresAt': store.iso_from_epoch(jwt_exp) if jwt_exp else '',
            'lastRefreshError': refresh_error[:200],
            'loginState': '正常' if (access or jwt) else '登录已失效',
        }
        self._credits.pop(uid, None)
        return store.public_account(store.save_account(account))

    @staticmethod
    def _resolve_uid(user_id: str, jwt: str, access: str) -> str:
        for account in store.list_accounts():
            existing = str(account.get('uid') or '')
            if not existing:
                continue
            if user_id and str(account.get('userId') or '') == user_id:
                return existing
            if jwt and str(account.get('jwtToken') or '') == jwt:
                return existing
            if access and str(account.get('accessToken') or '') == access:
                return existing
        # 有 userId 时用它派生：accessToken / jwtToken 都会轮换，只有 userId 稳定。
        return store.derive_uid(user_id or jwt or access)

    # ── 本机导入 ──────────────────────────────────────────
    def import_from_desktop(self, *, realm: str | None = None) -> dict:
        """一键导入本机官方 CLI（`devecocli auth login`）已登录的账号。

        单区域平台，`realm` 忽略。CLI 只存 jwtToken，导入时照常走「先换成
        accessToken」那条路；换发失败不阻断（错误写进 `lastRefreshError`，
        账号仍可点刷新再试）。某个来源解不开不影响其它来源。
        """
        imported: list[dict] = []
        failed: list[dict] = []
        for entry in desktop.read_accounts():
            path = str(entry.get('path') or '')
            if entry.get('error'):
                failed.append({'uid': path, 'error': str(entry['error'])})
                continue
            try:
                imported.append(self.import_account({
                    'jwtToken': str(entry.get('jwtToken') or ''),
                    'source': 'desktop',
                }))
            except (PlatformError, ValueError) as exc:
                failed.append({'uid': path,
                               'error': getattr(exc, 'message', str(exc))})
        return {
            'platform': self.name,
            'sources': [item['path'] for item in desktop.storage_paths()],
            'imported': imported,
            'failed': failed,
        }

    def import_local_bundle(self, files: object) -> dict:
        """远程部署时的「从本机导入」：客户端把本机 CLI 的加密信封发上来。

        登录器在**用户本机**只能按 manifest 给的路径把文件原样读成 base64，
        解 AES-GCM 信封仍然只在这里做一次——客户端的加密知识为零，平台换
        信封版本时只发服务端。
        """
        if not isinstance(files, list) or not files:
            raise ValueError('缺少本机凭据文件')
        jwt = desktop.decode_bundle(files)
        return self.import_account({'jwtToken': jwt, 'source': 'desktop'})

    @staticmethod
    def local_import_spec() -> list[dict[str, str]]:
        """manifest 里「从本机读哪些文件」的清单（由客户端读、服务端解）。

        路径是**用户电脑**上的模板（`~` 由客户端展开成用户主目录）；`env` 是
        可选覆盖：该环境变量在用户机器上存在时，改读
        `<env 值>[/<subdir>]/<name>`。官方 CLI 的三个路径来源都覆盖到了：

          · `DEVECO_CLI_DATA_DIR` —— config 目录（默认 `~/.config/deveco-cli`）；
          · `DEVECO_CODE_AUTH_DIR` —— `auth-source=deveco-code` 时插件托管的
            目录，KEK 在 `<该目录>/keys`；
          · KEK 默认固定 `~/.local/share/deveco-cli/keys`（**不**跟着 config 走）。

        同一个 `name` 允许多个候选（`token.enc` 就有两处）：客户端把找到的
        都发上来，服务端按 `kekId` 挨个试——这样客户端不需要理解「哪个目录
        才对」，也不需要知道信封结构。
        """
        config = '~/.config/deveco-cli'
        keys = '~/.local/share/deveco-cli/keys'
        entries: list[dict[str, str]] = [
            {'name': C.CLI_TOKEN_FILE, 'path': f'{config}/{C.CLI_TOKEN_FILE}',
             'env': 'DEVECO_CLI_DATA_DIR'},
            {'name': C.CLI_KEY_FILE, 'path': f'{config}/{C.CLI_KEY_FILE}',
             'env': 'DEVECO_CLI_DATA_DIR'},
        ]
        for kek in C.CLI_KEK_VERSIONS:
            entries.append({'name': f'{kek}.bin', 'path': f'{keys}/{kek}.bin'})
        # 插件托管的会话（auth-source=deveco-code）：config 与 keys 都在
        # `DEVECO_CODE_AUTH_DIR` 下，优先于上面的默认路径（服务端会两个都试）。
        entries.append({'name': C.CLI_TOKEN_FILE, 'path': '',
                        'env': 'DEVECO_CODE_AUTH_DIR'})
        entries.append({'name': C.CLI_KEY_FILE, 'path': '',
                        'env': 'DEVECO_CODE_AUTH_DIR'})
        for kek in C.CLI_KEK_VERSIONS:
            entries.append({'name': f'{kek}.bin', 'path': '',
                            'env': 'DEVECO_CODE_AUTH_DIR', 'subdir': 'keys'})
        return entries

    # ── 刷新 / 探活 ───────────────────────────────────────
    async def refresh_account(self, account_id: str, *,
                              force: bool = False) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        access = self._credential(account)
        jwt = self._jwt_of(account)
        if not access and not jwt:
            raise PlatformError('DevEco 账号缺少 accessToken / jwtToken',
                                status=401, code='login_expired')
        timeout = runtime_settings.request_timeout(self.name)
        proxy = self._proxy_for(account)
        patch: dict[str, Any] = {
            'refreshedAt': store.iso_from_epoch(time.time()),
        }
        invalid = False

        if jwt:
            try:
                info = await client.refresh_access(jwt, proxy=proxy,
                                                   timeout=timeout)
            except PlatformError as exc:
                if exc.status == 401:
                    invalid = True
                    patch['loginState'] = '登录已失效'
                    patch['lastRefreshError'] = exc.message[:200]
                else:
                    patch['lastRefreshError'] = exc.message[:200]
            else:
                access = store.normalize_key(info.get('accessToken')) or access
                patch['accessToken'] = access
                fresh_refresh = store.normalize_key(info.get('refreshToken'))
                if fresh_refresh:
                    patch['refreshToken'] = fresh_refresh
                patch['userId'] = _pick(info, 'userId') or str(
                    account.get('userId') or '')
                patch['userName'] = _pick(info, 'name', 'userName') or str(
                    account.get('userName') or '')
                patch['loginState'] = '正常'
                patch['lastRefreshError'] = ''
        elif access:
            try:
                await client.fetch_models({'key': access}, proxy=proxy,
                                          timeout=timeout)
            except PlatformError as exc:
                if exc.status == 401:
                    invalid = True
                    patch['loginState'] = '登录已失效'
                    patch['lastRefreshError'] = exc.message[:200]
                else:
                    patch['lastRefreshError'] = exc.message[:200]
            else:
                patch['loginState'] = '正常'
                patch['lastRefreshError'] = ''

        saved = store.patch_account(uid, patch)
        if invalid:
            raise PlatformError(patch.get('lastRefreshError')
                                or 'DevEco 凭据已失效',
                                status=401, code='login_expired')
        return store.public_account(saved)

    async def _chat_once(self, account: dict, model: str, body: dict,
                         wrapper_model: str, *, proxy: str | None,
                         runtime: dict):
        """401 时先用 jwtToken 换发一次 accessToken，再重试同一账号。"""
        try:
            return await super()._chat_once(
                account, model, body, wrapper_model, proxy=proxy,
                runtime=runtime)
        except PlatformError as exc:
            if exc.status != 401:
                raise
            jwt = self._jwt_of(account)
            if not jwt:
                raise
            uid = str(account.get('uid') or '')
            info = await client.refresh_access(
                jwt, proxy=proxy, timeout=runtime['request_timeout'])
            access = store.normalize_key(info.get('accessToken'))
            if not access:
                raise PlatformError('DevEco 刷新未返回 accessToken',
                                    status=401, code='login_expired')
            patch: dict[str, Any] = {
                'accessToken': access,
                'loginState': '正常',
                'lastRefreshError': '',
                'refreshedAt': store.iso_from_epoch(time.time()),
            }
            fresh_refresh = store.normalize_key(info.get('refreshToken'))
            if fresh_refresh:
                patch['refreshToken'] = fresh_refresh
            try:
                store.patch_account(uid, patch)
            except (FileNotFoundError, ValueError, OSError):
                pass
            fresh = {**account, **patch}
            return await super()._chat_once(
                fresh, model, body, wrapper_model, proxy=proxy,
                runtime=runtime)

    # ── 任务 ──────────────────────────────────────────────
    async def checkin(self, account_id: str) -> dict:
        raise PlatformError('DevEco Code 没有签到 / 每日任务', status=400,
                            code='checkin_unsupported')

    async def usage(self, account_id: str) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        access = self._credential(account)
        return {
            'uid': uid,
            'realm': store.STORE.realm,
            'session_usage': None,
            'entitlement': {
                'quota_known': False,
                'api_key': store.mask(access),
            },
            'errors': [],
        }

    # ── 网页登录 ──────────────────────────────────────────
    def login_start(self, *, realm: str | None = None,
                    callback_port: int | None = None) -> dict:
        from . import login as loginmod  # noqa: PLC0415 —— 避免循环导入
        return loginmod.start(realm, callback_port=callback_port)

    def login_poll(self, login_id: str) -> dict:
        from . import login as loginmod  # noqa: PLC0415
        return loginmod.poll(login_id)

    def login_cancel(self, login_id: str) -> bool:
        from . import login as loginmod  # noqa: PLC0415
        return loginmod.cancel(login_id)

    def login_submit_callback(self, login_id: str, callback: str) -> dict:
        from . import login as loginmod  # noqa: PLC0415
        return loginmod.submit_callback(login_id, callback)


adapter = DevecoAdapter()
