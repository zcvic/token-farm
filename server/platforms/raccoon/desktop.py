"""从本机小浣熊客户端导入已登录的会话（**只读**）。

桌面客户端（v1.2.x / 1.3.x，`@raccoon/office-desktop`）把登录态明文写在用户目录：

    %USERPROFILE%\\.office-raccoon\\agent\\config\\auth.json

旧版 / 独立运行时写在：

    %USERPROFILE%\\.box-agent\\config\\auth.json

1.3.6 企业版使用独立 profile / agent home（不迁移默认产品数据）：

    %USERPROFILE%\\.box-agent-<enterpriseId>\\config\\auth.json

`RACCOON_DESKTOP_CONFIG_DIR`（本仓兼容）与 `BOX_AGENT_CONFIG_DIR`（官方
`getBoxAgentAuthPath` 优先）都可以覆盖配置目录；`BOX_AGENT_HOME` 是
box-agent 专用目录（必须是绝对路径、不能是根目录 / home 或其祖先），对应
`<BOX_AGENT_HOME>/config/auth.json`。文件里的有用字段：

    access_token / refresh_token / office_identity / office_org_name
    / office_org_role

也兼容 `token` / `auth_token` 作为 access 别名——不同版本客户端的写法不完全
一致。1.3.6 `boxAgentAuthFile` 只认这 5 个字段并统一 trim；IAM access
（`iss` 以 `/iam` 结尾）不写 refresh_token，这里导入时也丢弃 refresh。
安装版 `auth.json` 可能只有 `access_token`（JWT 约 30 天，或 IAM token），
因此导入后按「仅 access」或 IAM 账号工作。

设备号单独记在 `%APPDATA%\\office-raccoon\\desktop-device-identity.json`
（企业版 `%APPDATA%\\raccoon-enterprise-<id>\\desktop-device-identity.json`），
内容 `{schemaVersion: 1, clientDeviceId, createdAt}`。桌面端接口会校验
`X-Client-Device-ID`，导入时一并带出来，避免每个请求都像一台新设备。

这里**只读不写**：客户端自己维护这些文件，我们借它的登录态用一次，再落到本
平台的账号目录；写回反而可能把它正在用的 refresh token 顶掉。
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from .. import bundle
from . import store

logger = logging.getLogger('workbuddy.platforms.raccoon.desktop')

#: 客户端配置目录（相对用户主目录），按优先级排列。
#: 安装版在前，旧运行时在后；同一个文件只会被导入一次。
CONFIG_DIRS: tuple[tuple[str, ...], ...] = (
    ('.office-raccoon', 'agent', 'config'),
    ('.office-raccoon', 'config'),
    ('.box-agent', 'config'),
)
CONFIG_FILE = 'auth.json'

#: 设备身份文件（相对 `%APPDATA%` / 用户主目录）。
DEVICE_IDENTITY_DIRS: tuple[tuple[str, ...], ...] = (
    ('office-raccoon',),
    ('.office-raccoon',),
)
DEVICE_IDENTITY_FILE = 'desktop-device-identity.json'

#: 环境变量覆盖（新名优先）。
CONFIG_DIR_ENV = ('RACCOON_DESKTOP_CONFIG_DIR', 'BOX_AGENT_CONFIG_DIR')
#: box-agent 专用 home（含 `config/auth.json`）。
AGENT_HOME_ENV = 'BOX_AGENT_HOME'
#: 1.3.6 企业 profile / agent home 的标识。
ENTERPRISE_ID_ENV = ('RACCOON_ENTERPRISE_ID', 'RACCOON_OFFICE_ENTERPRISE_ID')
ENTERPRISE_PREFIX = 'raccoon-enterprise-'


def _env_dir(name: str) -> Path | None:
    value = str(os.environ.get(name) or '').strip()
    if not value:
        return None
    return Path(value).expanduser()


def _dedicated_agent_home(raw: object) -> Path | None:
    """对齐 1.3.6 `resolveBoxAgentHome`：只接受绝对、非根、非 home 祖先目录。"""
    text = str(raw or '').strip()
    if not text or '\x00' in text:
        return None
    try:
        path = Path(text).expanduser()
        if not path.is_absolute():
            return None
        resolved = path.resolve()
        home = Path.home().resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if resolved.parent == resolved:
        return None
    if resolved == home or resolved in home.parents:
        return None
    return resolved


def _safe_enterprise_id(raw: object) -> str:
    text = str(raw or '').strip()
    if not text or any(ch in text for ch in ('/', '\\', '\x00', '..')):
        return ''
    if not all(ch.isalnum() or ch in '-_.' for ch in text):
        return ''
    return text


def _enterprise_ids() -> list[str]:
    ids: list[str] = []
    for name in ENTERPRISE_ID_ENV:
        value = _safe_enterprise_id(os.environ.get(name))
        if value and value not in ids:
            ids.append(value)
    return ids


def _enterprise_dirs(base: Path, *, include_env: bool = True,
                     prefix: str = ENTERPRISE_PREFIX) -> list[Path]:
    ids = _enterprise_ids() if include_env else []
    try:
        for path in sorted(base.glob(f'{prefix}*')):
            if not path.is_dir():
                continue
            suffix = path.name[len(prefix):]
            if _safe_enterprise_id(suffix) and suffix not in ids:
                ids.append(suffix)
    except OSError:
        pass
    return [base / f'{prefix}{value}' for value in ids]


def client_roots() -> list[Path]:
    """所有候选配置目录（去重，保持优先级）。

    环境变量一旦设置就只认覆盖目录，不再扫用户主目录——否则测试 / 便携版会
    把本机真实登录态一起导入。`BOX_AGENT_HOME` 与官方一致只接受专用绝对目录。
    """
    roots: list[Path] = []
    overridden = False
    for name in CONFIG_DIR_ENV:
        root = _env_dir(name)
        if root is not None:
            roots.append(root)
            overridden = True
    agent_home_raw = os.environ.get(AGENT_HOME_ENV)
    if str(agent_home_raw or '').strip():
        overridden = True
        agent_home = _dedicated_agent_home(agent_home_raw)
        if agent_home is not None:
            roots.append(agent_home / 'config')
    if not overridden:
        home = Path.home()
        for parts in CONFIG_DIRS:
            roots.append(home.joinpath(*parts))
        # 1.3.6 企业版：`~/.box-agent-<id>/config`（含环境指定与目录扫描）。
        for path in _enterprise_dirs(home, prefix='.box-agent-'):
            roots.append(path / 'config')
    out: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        key = os.path.normcase(str(root))
        if key in seen:
            continue
        seen.add(key)
        out.append(root)
    return out


def client_root() -> Path:
    """首选配置目录（安装版）；保留给旧调用方。"""
    roots = client_roots()
    return roots[0] if roots else Path.home() / CONFIG_DIRS[0][0]


def storage_paths() -> list[dict]:
    """本机存在的登录态文件：`[{path, user}]`（按优先级、去重）。"""
    try:
        user = Path.home().name or os.environ.get('USERNAME') or ''
    except OSError:  # pragma: no cover —— 极少数无主目录环境
        user = ''
    out: list[dict] = []
    seen: set[str] = set()
    for root in client_roots():
        # 配置目录下，或（部分版本）直接放在上一级。
        for path in (root / CONFIG_FILE, root.parent / CONFIG_FILE):
            if not path.is_file():
                continue
            key = os.path.normcase(str(path.resolve()))
            if key in seen:
                continue
            seen.add(key)
            out.append({'path': path, 'user': user})
    return out


def device_identity_paths() -> list[Path]:
    """设备身份文件的候选路径（按优先级，含企业 profile 扫描）。"""
    roots: list[Path] = []
    roaming = str(os.environ.get('APPDATA') or '').strip()
    if roaming:
        roots.append(Path(roaming))
    roots.append(Path.home())
    out: list[Path] = []

    def add(path: Path) -> None:
        if path not in out:
            out.append(path)

    for base in roots:
        for parts in DEVICE_IDENTITY_DIRS:
            add(base.joinpath(*parts) / DEVICE_IDENTITY_FILE)
        for directory in _enterprise_dirs(base):
            add(directory / DEVICE_IDENTITY_FILE)
    return out


def _client_device_id(data: object) -> str:
    """设备身份 JSON → clientDeviceId（校验 1.3.6 schemaVersion）。"""
    if not isinstance(data, dict):
        return ''
    if 'schemaVersion' in data:
        version = data.get('schemaVersion')
        if isinstance(version, bool) or version != 1:
            return ''
    value = data.get('clientDeviceId')
    if value in (None, ''):
        value = data.get('client_device_id') or data.get('deviceId') or ''
    if not isinstance(value, str):
        return ''
    text = value.strip()
    return text[:64] if text else ''


def read_device_id() -> str:
    """读出本机客户端的 `clientDeviceId`（没有则空串）。"""
    for path in device_identity_paths():
        data = _read_json(path)
        value = _client_device_id(data)
        if value:
            return value
    return ''


def _read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError) as exc:
        if path.is_file():
            logger.warning('读取小浣熊客户端文件失败（%s）：%s', path, exc)
        return None


def _read_auth(path: Path) -> dict | None:
    data = _read_json(path)
    return _normalize_auth(data) if isinstance(data, dict) else None


def _normalize_auth(data: dict) -> dict:
    """有些版本把凭据包在 `auth` / `tokens` 里。"""
    for key in ('auth', 'tokens', 'credential', 'credentials'):
        nested = data.get(key)
        if isinstance(nested, dict):
            data = {**data, **nested}
    return data


def _pick(raw: dict, *keys: str) -> str:
    for key in keys:
        value = raw.get(key)
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return ''


def _account_from_auth(data: dict, device_id: str) -> dict | None:
    """一份 `auth.json` → 导入用账号结构；没有凭据返回 None。"""
    access = _pick(data, 'access_token', 'accessToken', 'token',
                   'auth_token', 'authToken')
    refresh = _pick(data, 'refresh_token', 'refreshToken', 'refresh')
    if store.is_iam_token(access):
        # 1.3.6 boxAgentAuthFile：IAM access 不落 refresh_token。
        refresh = ''
    if not access and not refresh:
        return None
    return {
        'access_token': access,
        'refresh_token': refresh,
        'deviceId': device_id,
        'orgCode': _pick(data, 'org_code', 'orgCode', 'X-Org-Code'),
        'office_identity': _pick(data, 'office_identity', 'officeIdentity'),
        'office_org_name': _pick(data, 'office_org_name', 'officeOrgName'),
        'office_org_role': _pick(data, 'office_org_role', 'officeOrgRole'),
        'nickname': _pick(data, 'nickname', 'name', 'display_name'),
        'email': _pick(data, 'email'),
        'source': 'desktop',
    }


def read_accounts() -> list[dict]:
    """读出本机已登录的小浣熊账号（含明文 token，仅供导入流程）。"""
    accounts: list[dict] = []
    seen: set[str] = set()
    device_id = read_device_id()
    for entry in storage_paths():
        data = _read_auth(entry['path'])
        if data is None:
            continue
        account = _account_from_auth(data, device_id)
        if account is None:
            continue
        stamp = account['access_token'] or account['refresh_token']
        if stamp in seen:
            continue
        seen.add(stamp)
        account['desktopPath'] = str(entry['path'])
        accounts.append(account)
    return accounts


def _device_id_from_blob(raw: bytes) -> str:
    try:
        data = json.loads(raw.decode('utf-8-sig'))
    except (UnicodeDecodeError, ValueError):
        return ''
    return _client_device_id(data)


def read_bundle(files: object) -> list[dict]:
    """登录器上传的 `auth.json`（+ 设备身份）→ 导入用账号结构。

    登录器装在**用户电脑**上，服务端读不到那些文件；它按 manifest 把
    `~/.office-raccoon/.../auth.json` 与 `desktop-device-identity.json` 原样
    读成 base64 发上来。格式是明文 JSON，这里只做字段提取。

    不写 `desktopPath`：路径属于用户电脑，服务端不回写（小浣熊这边本来
    也只读不写）。
    """
    blobs = bundle.read(files)
    device_id = ''
    for raw in blobs.get(DEVICE_IDENTITY_FILE, ()):
        device_id = _device_id_from_blob(raw)
        if device_id:
            break

    accounts: list[dict] = []
    seen: set[str] = set()
    for raw in blobs.get(CONFIG_FILE, ()):
        try:
            data = json.loads(raw.decode('utf-8-sig'))
        except (UnicodeDecodeError, ValueError):
            logger.warning('登录器上传的小浣熊 auth.json 不是合法 JSON')
            continue
        if not isinstance(data, dict):
            continue
        account = _account_from_auth(_normalize_auth(data), device_id)
        if account is None:
            continue
        stamp = account['access_token'] or account['refresh_token']
        if stamp in seen:
            continue
        seen.add(stamp)
        accounts.append(account)

    if not accounts:
        raise ValueError('上传的本机凭据里没有可导入的小浣熊登录态')
    return accounts


__all__ = ['client_root', 'client_roots', 'storage_paths',
           'device_identity_paths', 'read_device_id', 'read_accounts',
           'read_bundle']
