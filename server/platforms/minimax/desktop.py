"""从本机 MiniMax Code 桌面端只读导入已登录的 OAuth 凭据。

MiniMax Code 1.3.x 把登录态存在 **OAuth 核心文件库**里（不是 Electron 的
`minimax-agent-cn-config.json`，那份 JSON 只放界面配置 / 身份快照，`tokens`
字段通常为空）：

    %USERPROFILE%\\.minimax\\auth\\<buildEnv>\\<region>\\<clientId>\\auth.json
    %USERPROFILE%\\.minimax\\auth\\<buildEnv>\\<region>\\<clientId>\\auth-state.json

`buildEnv` 是 `prod` / `staging` / `test` / `dev`，`region` 是 `cn` / `en`，
`clientId` 是 `mcode-public`。`auth.json` 的形状是：

    {"schemaVersion": 1,
     "records": {"<accountKey>": {"accessToken": "mmoat_…",
                                  "refreshToken": "mmort_…",
                                  "expiresAtMs": 1797424307886,
                                  "clientId": "mcode-public", ...}}}

同一个文件里可能有多个账号（`records` 的多个 key），逐个导入。`auth-state.json`
只用来判定这份库**当前是否已登录**（`status: "authenticated"`）并读出
`buildEnv` / `region`，不参与凭据提取。

身份快照（昵称 / realUserID）在应用商店 JSON 里：
`%APPDATA%\\MiniMax\\minimax-agent-cn-config.json` 的 `sharedUser`；它只用来
补名字，**不当作凭据来源**（`tokens` 字段通常是空的）。

本模块**只读**。`MINIMAX_AUTH_DIR` 可覆盖 `~/.minimax/auth`。
"""
from __future__ import annotations

import json
import os
from pathlib import Path

APP_DIR_NAME = 'MiniMax'
AUTH_DIR_NAME = '.minimax'
AUTH_SUBDIR = 'auth'
AUTH_FILE = 'auth.json'
STATE_FILE = 'auth-state.json'
CONFIG_FILE = 'minimax-agent-cn-config.json'

#: 客户端认的区域 → 本平台的 `realm`（`store.normalize_realm` 认得这两个值）。
REGION_REALMS = {'cn': 'cn', 'en': 'global'}
#: 身份快照里的区域写法（应用商店 JSON 的 `buildEnv` / `region`）。
DEFAULT_REALM = 'cn'

__all__ = ['auth_root', 'app_config_path', 'storage_paths', 'read_accounts',
           'read_bundle']


def auth_root() -> Path:
    """`~/.minimax/auth`（`MINIMAX_AUTH_DIR` 优先）。"""
    text = str(os.environ.get('MINIMAX_AUTH_DIR') or '').strip()
    if text:
        return Path(text).expanduser()
    return Path.home() / AUTH_DIR_NAME / AUTH_SUBDIR


def app_config_path() -> Path:
    """应用商店 JSON（只用来补昵称 / realUserID，不是凭据来源）。"""
    roaming = str(os.environ.get('APPDATA') or '').strip()
    base = Path(roaming) if roaming else Path.home() / 'AppData' / 'Roaming'
    return base / APP_DIR_NAME / CONFIG_FILE


def _credential_files(root: Path | None = None) -> list[Path]:
    """所有 `auth.json`（`<env>/<region>/<clientId>/auth.json`），按路径排序。"""
    base = root or auth_root()
    try:
        return sorted(path for path in base.glob(f'*/*/*/{AUTH_FILE}')
                      if path.is_file())
    except OSError:
        return []


def storage_paths() -> list[dict]:
    paths: list[dict] = []
    for path in _credential_files():
        # `<clientId>` 的上一级就是 region，用它标出这份库属于哪个区。
        region = path.parent.parent.name
        paths.append({'path': str(path), 'user': f'{region}/{path.parent.name}'})
    config = app_config_path()
    if config.is_file():
        paths.append({'path': str(config), 'user': ''})
    return paths


def _realm_of(region: object, build_env: object = '') -> str:
    """`auth.json` 所在 region 目录 → `realm`（认不出就退回默认区）。"""
    return REGION_REALMS.get(str(region or '').strip().lower(), DEFAULT_REALM)


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding='utf-8', errors='replace'))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _records_of(data: dict) -> list[dict]:
    """`auth.json` 的 `records` → 记录列表（也兼容平铺的单账号写法）。"""
    records = data.get('records')
    if isinstance(records, dict):
        return [item for item in records.values() if isinstance(item, dict)]
    # 少数版本直接把 token 写在顶层。
    if isinstance(data.get('accessToken'), str) \
            or isinstance(data.get('refreshToken'), str):
        return [data]
    return []


def _profile_of(data: dict) -> dict:
    """应用商店 JSON 的身份快照：`sharedUser` 优先，其次 `user`。"""
    for key in ('sharedUser', 'user'):
        value = data.get(key)
        if isinstance(value, dict) and value:
            return value
    return {}


def _account_of(record: dict, *, region: str, profile: dict) -> dict | None:
    access = str(record.get('accessToken') or '').strip()
    refresh = str(record.get('refreshToken') or '').strip()
    if not access and not refresh:
        return None
    realm = _realm_of(region, record.get('buildEnv'))
    # `expiresAtMs` 是毫秒时间戳；`import_account` 只认秒级 `expiresAt`。
    expires_ms = record.get('expiresAtMs')
    expires = ''
    if isinstance(expires_ms, (int, float)) and not isinstance(expires_ms, bool) \
            and expires_ms > 0:
        from datetime import datetime, timezone
        try:
            expires = datetime.fromtimestamp(
                float(expires_ms) / 1000.0, tz=timezone.utc
            ).isoformat().replace('+00:00', 'Z')
        except (OverflowError, OSError, ValueError):
            expires = ''
    return {
        'access_token': access,
        'refresh_token': refresh,
        'realm': realm,
        'expiresAt': expires,
        'clientId': str(record.get('clientId') or '').strip(),
        # 稳定身份：应用商店 JSON 里的 realUserID / userID，没有就留空让
        # `import_account` 退回凭证派生。
        'realUserID': str(profile.get('realUserID') or profile.get('userID')
                          or '').strip(),
        'name': str(profile.get('userName') or '').strip(),
        'nickname': str(profile.get('subUserName')
                        or profile.get('userName') or '').strip(),
        'email': str(profile.get('userEmail') or '').strip(),
        'source': 'desktop',
    }


def read_accounts() -> list[dict]:
    """本机所有已登录账号（逐个 `auth.json` 的 `records` 展开）。"""
    profile = _profile_of(_read_json(app_config_path()))
    out: list[dict] = []
    for path in _credential_files():
        region = path.parent.parent.name
        for record in _records_of(_read_json(path)):
            account = _account_of(record, region=region, profile=profile)
            if account is not None:
                out.append(account)
    return out


def read_bundle(files: object) -> list[dict]:
    """登录器「从本机导入」：解客户端上传的 `auth.json`（+ 身份快照 JSON）。

    与 `read_accounts` 的区别只在**文件从哪来**：那条路径读的是 token-farm
    所在机器，这里读的是用户电脑（经登录器上传）。MiniMax Code 的 OAuth 凭据
    是**明文 JSON**（`records.*.accessToken` / `refreshToken`），所以没有
    `dpapi` 段——客户端只负责按路径读成 base64，解析与字段提取都在服务端。
    """
    from .. import bundle as bundle_mod

    blobs = bundle_mod.read(files)
    auth_blobs = blobs.get(AUTH_FILE) or []
    if not auth_blobs:
        raise ValueError(
            '没有读到 MiniMax Code 的登录凭据：请先在本机登录 MiniMax Code，'
            '再点「从本机导入」')
    # 身份快照（明文，补昵称 / realUserID）；没有也不影响导入。
    profile: dict = {}
    for raw in blobs.get(CONFIG_FILE) or ():
        try:
            data = json.loads(raw.decode('utf-8', errors='replace'))
        except (UnicodeDecodeError, ValueError):
            continue
        if isinstance(data, dict):
            profile = _profile_of(data) or profile
            if profile:
                break
    out: list[dict] = []
    for raw in auth_blobs:
        try:
            data = json.loads(raw.decode('utf-8', errors='replace'))
        except (UnicodeDecodeError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        # 上传的 `auth.json` 没有目录结构可依，region 从记录自己带不出来时
        # 退回默认区；`import_account` 会按 token 再做一次区域推断。
        for record in _records_of(data):
            account = _account_of(record, region='', profile=profile)
            if account is not None:
                out.append(account)
    return out
