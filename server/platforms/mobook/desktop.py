"""从本机 MoBook（墨宝）桌面端只读导入已登录的凭据。

桌面端 0.5.14 的登录态分散在三处，彼此独立、都只读：

  · **网页 Cookie**：`%APPDATA%\\mobook\\Partitions\\ai\\Network\\Cookies`
      登录态在 `.mobook.me` 域的 `_tk` + `_uid`（+ `_oid` 机构 id），
      Chromium DPAPI + AES-256-GCM，master key 在同目录 `Local State` 的
      `os_crypt.encrypted_key`。能对话、签到、查积分（墨滴）。
  · **账号 API Key**：`%USERPROFILE%\\.mobook-harness\\.credentials.yaml`
      `refs.MOBOOK_API_KEY`（`dcg-sk-…`，明文 YAML）。走模型网关，能对话但
      网页接口（签到 / 积分 / 目录）用不了。
  · **客户端运行态**：`%USERPROFILE%\\.mobook-harness\\mobook.json`
      `account.{userId,botToken,appId,domainId,wsUrl}`、`hardware.fingerprint`、
      `environment`、`servers.apiGatewayBaseUrl`、`appVersion`、`defaultModel`。
      `botToken` 能通过 `/organization/queryUserTokenByBotTokenV2` 换到与 `_tk`
      同权的 user token；Cookie 库被客户端独占 / 读不到时，导入仍能靠它恢复
      网页会话。`hardware.fingerprint` 是客户端已登记设备的 `deviceId`。

三份可能同时存在：合并成一个账号（`cookie` + `apiKey` + `botToken` 与
`orgId` / `appId` / `deviceId` 等上下文），让两条链路都可用；只存在一份时
各导各的。`MOBOOK_USER_DATA_DIR` 可覆盖 `%APPDATA%\\mobook`；
`MOBOOK_HARNESS_HOME` / `DSH_HOME` 可覆盖 `~/.mobook-harness`。
"""
from __future__ import annotations

import json
import os
import platform
import re
import tempfile
from pathlib import Path

from .. import chromium

APP_DIR_NAME = 'mobook'
HARNESS_DIR = '.mobook-harness'
HARNESS_HOME_ENVS = ('MOBOOK_HARNESS_HOME', 'DSH_HOME')
CREDENTIALS_FILE = '.credentials.yaml'
METADATA_FILE = 'mobook.json'
COOKIE_REL = Path('Partitions') / 'ai' / 'Network' / 'Cookies'
LEGACY_COOKIE_REL = chromium.LEGACY_COOKIE_REL
LOCAL_STATE_NAME = chromium.LOCAL_STATE_NAME

# 登录态 Cookie：`_tk` 是会话令牌，`_uid` 是签名里的用户 id（必须一起）；
# `_oid` 是机构 id，桌面端 0.5.14 起参与签名里的 `_orgId`。
LOGIN_COOKIE_NAMES = ('_tk', '_uid')
COOKIE_DOMAIN = 'mobook.me'

_API_KEY_RE = re.compile(
    r'^\s*MOBOOK_API_KEY\s*:\s*(.+?)\s*$', re.MULTILINE)
_OID_RE = re.compile(r'(?:^|;\s*)_oid=([^;]+)')

__all__ = ['user_data_dir', 'harness_dir', 'harness_candidates',
           'metadata_path', 'credentials_path', 'read_client_state',
           'storage_paths', 'read_accounts', 'read_bundle']


def user_data_dir() -> Path:
    """`%APPDATA%\\mobook`（`MOBOOK_USER_DATA_DIR` 优先）。"""
    return chromium.user_data_dir(APP_DIR_NAME, override='MOBOOK_USER_DATA_DIR',
                                  roaming=True)


def harness_candidates() -> list[Path]:
    """客户端 DSH 主目录候选：环境变量覆盖优先，最后是 `~/.mobook-harness`。"""
    out: list[Path] = []
    for name in HARNESS_HOME_ENVS:
        raw = str(os.environ.get(name) or '').strip()
        if not raw:
            continue
        path = Path(raw).expanduser()
        if path not in out:
            out.append(path)
    default = Path.home() / HARNESS_DIR
    if default not in out:
        out.append(default)
    return out


def harness_dir() -> Path:
    """客户端 DSH 主目录（`MOBOOK_HARNESS_HOME` / `DSH_HOME` 优先）。"""
    return harness_candidates()[0]


def metadata_path() -> Path:
    return harness_dir() / METADATA_FILE


def credentials_path() -> Path:
    return harness_dir() / CREDENTIALS_FILE


def _cookie_path(base: Path) -> Path | None:
    for rel in (COOKIE_REL, LEGACY_COOKIE_REL):
        p = base / rel
        if p.is_file():
            return p
    return None


def storage_paths() -> list[dict]:
    base = user_data_dir()
    paths: list[dict] = []
    db = _cookie_path(base)
    if db is not None:
        paths.append({'path': str(db), 'user': Path.home().name})
    state = base / LOCAL_STATE_NAME
    if state.is_file():
        paths.append({'path': str(state), 'user': ''})
    meta = metadata_path()
    if meta.is_file():
        paths.append({'path': str(meta), 'user': Path.home().name})
    cred = credentials_path()
    if cred.is_file():
        paths.append({'path': str(cred), 'user': Path.home().name})
    return paths


def _host_matches(host: object) -> bool:
    text = str(host or '').strip().lower().lstrip('.')
    return text == COOKIE_DOMAIN or text.endswith('.' + COOKIE_DOMAIN)


def _cookie_from_rows(rows, key) -> str:
    """从一组 Cookie 行里拼出整段 Cookie；缺登录态返回空串。"""
    merged: dict[str, str] = {}
    for host, name, encrypted, plain in rows:
        if not _host_matches(host) or name in merged:
            continue
        value = chromium.value_of(host, name, encrypted, plain, key)
        if value:
            merged[name] = value
    if not all(merged.get(n) for n in LOGIN_COOKIE_NAMES):
        return ''
    return '; '.join(f'{k}={merged[k]}' for k in sorted(merged))


def _api_key_from(text: str) -> str:
    match = _API_KEY_RE.search(text or '')
    if not match:
        return ''
    return match.group(1).strip().strip('"').strip("'").strip()


def _state_from_obj(obj: object) -> dict:
    """把 `mobook.json` 归一成导入/协议需要的字段（不含任何凭据以外的猜测）。"""
    if not isinstance(obj, dict):
        return {}
    account = obj.get('account') if isinstance(obj.get('account'), dict) else {}
    hardware = obj.get('hardware') if isinstance(obj.get('hardware'), dict) else {}
    servers = obj.get('servers') if isinstance(obj.get('servers'), dict) else {}
    device_id = str(hardware.get('fingerprint') or '').strip()
    state = {
        'userId': str(account.get('userId') or '').strip(),
        'botToken': str(account.get('botToken') or '').strip(),
        'appId': str(account.get('appId') or '').strip(),
        'domainId': str(account.get('domainId') or '').strip(),
        'wsUrl': str(account.get('wsUrl') or '').strip(),
        'environment': str(obj.get('environment') or '').strip(),
        'gatewayBaseUrl': str(servers.get('apiGatewayBaseUrl') or '').strip(),
        'appVersion': str(obj.get('appVersion') or '').strip(),
        'platform': str(obj.get('platform') or '').strip(),
        'deviceId': device_id,
        'defaultModel': str(obj.get('defaultModel') or '').strip(),
    }
    # 桌面端登记设备时提交的就是本机名（app-main 里的 GC() / 主机名）。
    if device_id:
        try:
            state['botName'] = platform.node() or ''
        except Exception:  # noqa: BLE001
            state['botName'] = ''
    return {k: v for k, v in state.items() if v}


def read_client_state() -> dict:
    """读取客户端 `mobook.json` 运行态；没有 / 损坏返回空字典。"""
    for base in harness_candidates():
        path = base / METADATA_FILE
        try:
            raw = path.read_text(encoding='utf-8', errors='replace')
            obj = json.loads(raw)
        except (OSError, ValueError):
            continue
        state = _state_from_obj(obj)
        if state:
            state['home'] = str(base)
            return state
    return {}


def _read_api_key() -> str:
    for base in harness_candidates():
        try:
            text = (base / CREDENTIALS_FILE).read_text(
                encoding='utf-8', errors='replace')
        except OSError:
            continue
        key = _api_key_from(text)
        if key:
            return key
    return ''


def _org_from_cookie(cookie: str) -> str:
    match = _OID_RE.search(cookie or '')
    value = match.group(1).strip() if match else ''
    return value if value.isdigit() else ''


def read_accounts() -> list[dict]:
    """本机能读到的凭据（Cookie / API Key / 客户端登录态合并成一个账号）。"""
    base = user_data_dir()
    key = chromium.master_key(base)
    cookie = ''
    db = _cookie_path(base)
    if db is not None and key is not None:
        cookie = _cookie_from_rows(chromium.cookie_rows(db), key)
    api_key = _read_api_key()
    state = read_client_state()
    return _assemble(cookie, api_key, state)


def _assemble(cookie: str, api_key: str, state: dict | None = None) -> list[dict]:
    state = state if isinstance(state, dict) else {}
    bot_token = str(state.get('botToken') or '').strip()
    if not cookie and not api_key and not bot_token:
        return []
    entry: dict = {'source': 'desktop'}
    if cookie:
        entry['cookie'] = cookie
    if api_key:
        entry['apiKey'] = api_key
    if bot_token:
        entry['botToken'] = bot_token
    org_id = _org_from_cookie(cookie) or str(state.get('domainId') or '')
    if org_id:
        entry['orgId'] = org_id
    for key in ('userId', 'appId', 'domainId', 'platform', 'deviceId',
                'botName', 'environment', 'appVersion', 'defaultModel'):
        value = str(state.get(key) or '').strip()
        if value:
            entry[key] = value
    gateway = str(state.get('gatewayBaseUrl') or '').strip()
    if gateway:
        entry['apiGatewayBaseUrl'] = gateway
    if cookie and api_key:
        name = 'MoBook 桌面端'
    elif cookie:
        name = 'MoBook 桌面端（网页会话）'
    elif api_key:
        name = 'MoBook 桌面端（API Key）'
    else:
        name = 'MoBook 桌面端（待换取会话）'
    entry['name'] = name
    return [entry]


def _rows_from_bytes(raw: bytes) -> list[tuple]:
    with tempfile.TemporaryDirectory(prefix='mobook-cookies-') as tmp:
        path = Path(tmp) / 'Cookies'
        try:
            path.write_bytes(raw)
        except OSError:
            return []
        return chromium.cookie_rows(path)


def _state_from_bytes(raw: bytes) -> dict:
    try:
        obj = json.loads(raw.decode('utf-8', errors='replace'))
    except ValueError:
        return {}
    return _state_from_obj(obj)


def read_bundle(files: object) -> list[dict]:
    """登录器「从本机导入」：解客户端上传的 Cookie 库 + DPAPI 主密钥 + YAML + mobook.json。

    与 `read_accounts` 的区别只在**文件从哪来**：那条路径读的是 token-farm
    所在机器，这里读的是用户电脑（经登录器上传）。MoBook 的 Cookie 库是
    Chromium DPAPI + AES-256-GCM，DPAPI 只能在用户那台机器上解——所以**登录器
    负责把 `Local State` 里的 `os_crypt.encrypted_key` 用 DPAPI 解开**，把 32
    字节主密钥以 `master-key` 发上来；AES-GCM 解密与 Cookie 语义仍在服务端。
    `.credentials.yaml` 与 `mobook.json` 是明文，直接上传。
    """
    from .. import bundle as bundle_mod

    blobs = bundle_mod.read(files)
    cookie_dbs = blobs.get('Cookies') or []
    keys = [key for key in (blobs.get('master-key') or ()) if len(key) == 32]
    cookie = ''
    if cookie_dbs and keys:
        for raw in cookie_dbs:
            cookie = _cookie_from_rows(_rows_from_bytes(raw), keys[0])
            if cookie:
                break
    api_key = ''
    for raw in blobs.get(CREDENTIALS_FILE) or ():
        api_key = _api_key_from(raw.decode('utf-8', errors='replace'))
        if api_key:
            break
    state: dict = {}
    for raw in blobs.get(METADATA_FILE) or ():
        state = _state_from_bytes(raw)
        if state:
            break
    if not cookie and not api_key and not state.get('botToken'):
        if cookie_dbs and not keys:
            raise ValueError(
                '没有拿到 MoBook 桌面端的解密密钥：请确认本机已登录 MoBook 桌面端，'
                '并用登录器在同一台电脑上导入')
        return []
    return _assemble(cookie, api_key, state)
