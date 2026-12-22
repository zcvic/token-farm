"""从本机 MoBook（墨宝）桌面端只读导入已登录的凭据。

两份**独立**的凭据，都只读：

  · **网页 Cookie**：`%APPDATA%\\mobook\\Partitions\\ai\\Network\\Cookies`
      登录态在 `.mobook.me` 域的 `_tk` + `_uid`（Chromium DPAPI + AES-256-GCM，
      master key 在同目录 `Local State` 的 `os_crypt.encrypted_key`）。能对话、
      能签到、能查积分（墨滴）。
  · **账号 API Key**：`%USERPROFILE%\\.mobook-harness\\.credentials.yaml`
      `refs.MOBOOK_API_KEY`（`dcg-sk-…`，明文 YAML）。走模型网关，能对话但
      网页接口（签到 / 积分 / 目录）用不了。

两份可能同时存在：合并成一个账号（`cookie` + `apiKey`），让两条链路都可用；
只存在一份时各导各的。`MOBOOK_USER_DATA_DIR` 可覆盖 `%APPDATA%\\mobook`。
"""
from __future__ import annotations

import re
import tempfile
from pathlib import Path

from .. import chromium

APP_DIR_NAME = 'mobook'
HARNESS_DIR = '.mobook-harness'
CREDENTIALS_FILE = '.credentials.yaml'
COOKIE_REL = Path('Partitions') / 'ai' / 'Network' / 'Cookies'
LEGACY_COOKIE_REL = chromium.LEGACY_COOKIE_REL
LOCAL_STATE_NAME = chromium.LOCAL_STATE_NAME

# 登录态 Cookie：`_tk` 是会话令牌，`_uid` 是签名里的用户 id（必须一起）。
LOGIN_COOKIE_NAMES = ('_tk', '_uid')
COOKIE_DOMAIN = 'mobook.me'

_API_KEY_RE = re.compile(
    r'^\s*MOBOOK_API_KEY\s*:\s*(.+?)\s*$', re.MULTILINE)

__all__ = ['user_data_dir', 'credentials_path', 'storage_paths', 'read_accounts',
           'read_bundle']


def user_data_dir() -> Path:
    """`%APPDATA%\\mobook`（`MOBOOK_USER_DATA_DIR` 优先）。"""
    return chromium.user_data_dir(APP_DIR_NAME, override='MOBOOK_USER_DATA_DIR',
                                  roaming=True)


def credentials_path() -> Path:
    return Path.home() / HARNESS_DIR / CREDENTIALS_FILE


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
    if credentials_path().is_file():
        paths.append({'path': str(credentials_path()), 'user': Path.home().name})
    return paths


def _host_matches(host: object) -> bool:
    text = str(host or '').strip().lower().lstrip('.')
    return text == COOKIE_DOMAIN or text.endswith('.' + COOKIE_DOMAIN)


def _cookie_from_rows(rows, key) -> str:
    """从一组 Cookie 行里拼出 `_tk=…; _uid=…` 整段；缺登录态返回空串。"""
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
    return match.group(1).strip() if match else ''


def read_accounts() -> list[dict]:
    """本机能读到的凭据（Cookie 与 API Key 合并成一个账号）。"""
    base = user_data_dir()
    key = chromium.master_key(base)
    cookie = ''
    db = _cookie_path(base)
    if db is not None and key is not None:
        cookie = _cookie_from_rows(chromium.cookie_rows(db), key)
    api_key = ''
    try:
        api_key = _api_key_from(
            credentials_path().read_text(encoding='utf-8', errors='replace'))
    except OSError:
        api_key = ''
    return _assemble(cookie, api_key)


def _assemble(cookie: str, api_key: str) -> list[dict]:
    if not cookie and not api_key:
        return []
    out: list[dict] = []
    if cookie and api_key:
        out.append({'cookie': cookie, 'apiKey': api_key,
                    'source': 'desktop', 'name': 'MoBook 桌面端'})
    elif cookie:
        out.append({'cookie': cookie, 'source': 'desktop',
                    'name': 'MoBook 桌面端（网页会话）'})
    else:
        out.append({'apiKey': api_key, 'source': 'desktop',
                    'name': 'MoBook 桌面端（API Key）'})
    return out


def _rows_from_bytes(raw: bytes) -> list[tuple]:
    with tempfile.TemporaryDirectory(prefix='mobook-cookies-') as tmp:
        path = Path(tmp) / 'Cookies'
        try:
            path.write_bytes(raw)
        except OSError:
            return []
        return chromium.cookie_rows(path)


def read_bundle(files: object) -> list[dict]:
    """登录器「从本机导入」：解客户端上传的 Cookie 库 + DPAPI 主密钥 + 明文 YAML。

    与 `read_accounts` 的区别只在**文件从哪来**：那条路径读的是 token-farm
    所在机器，这里读的是用户电脑（经登录器上传）。MoBook 的 Cookie 库是
    Chromium DPAPI + AES-256-GCM，DPAPI 只能在用户那台机器上解——所以**登录器
    负责把 `Local State` 里的 `os_crypt.encrypted_key` 用 DPAPI 解开**，把 32
    字节主密钥以 `master-key` 发上来；AES-GCM 解密与 Cookie 语义仍在服务端。
    `.credentials.yaml` 是明文，直接上传。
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
    if not cookie and not api_key:
        if not keys:
            raise ValueError(
                '没有拿到 MoBook 桌面端的解密密钥：请确认本机已登录 MoBook 桌面端，'
                '并用登录器在同一台电脑上导入')
        return []
    return _assemble(cookie, api_key)
