"""从本机 CodeArts Agent 客户端只读导入已登录的华为云会话。

CodeArts Agent 基于 VS Code，登录会话存在 VS Code 的 secret storage：

    %APPDATA%\\codearts-agent\\User\\globalStorage\\state.vscdb
    %APPDATA%\\codearts-agent\\Local State

`state.vscdb` 的 `ItemTable` 里，键 `secret://{"extensionId":
"huaweicloud.authentication","key":"HuaweiCloudSession"}` 的值是
`{"type":"Buffer","data":[...]}`——一个 `v10` + AES-256-GCM 信封（Electron
safeStorage，与 Chromium Cookie 同一套），master key 在同目录 `Local State`
的 `os_crypt.encrypted_key`（DPAPI 保护）。解密后是登录会话 JSON，含
`refresh_token` / `accessKey` / `secretKey` / `securitytoken` /
`loginContext.dpopKeyPair.privateKeyJwk` / `loginContext.pkcePair.codeVerifier`。

本模块**只读**。`CODEARTS_USER_DATA_DIR` 可覆盖 `%APPDATA%\\codearts-agent`。
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
from pathlib import Path
from urllib.parse import quote

from .. import chromium
from .. import _os_crypt

APP_DIR_NAME = 'codearts-agent'
VSCDB_REL = Path('User') / 'globalStorage' / 'state.vscdb'
LOCAL_STATE_NAME = chromium.LOCAL_STATE_NAME
SESSION_KEY_SUBSTR = 'HuaweiCloudSession'

__all__ = ['user_data_dir', 'vscdb_path', 'storage_paths', 'read_accounts',
           'read_bundle']


def user_data_dir() -> Path:
    """`%APPDATA%\\codearts-agent`（`CODEARTS_USER_DATA_DIR` 优先）。"""
    return chromium.user_data_dir(APP_DIR_NAME, override='CODEARTS_USER_DATA_DIR',
                                  roaming=True)


def vscdb_path(base: Path | None = None) -> Path:
    return (base or user_data_dir()) / VSCDB_REL


def storage_paths() -> list[dict]:
    base = user_data_dir()
    paths: list[dict] = []
    db = vscdb_path(base)
    if db.is_file():
        paths.append({'path': str(db), 'user': Path.home().name})
    state = base / LOCAL_STATE_NAME
    if state.is_file():
        paths.append({'path': str(state), 'user': ''})
    return paths


def _connect_ro(path: Path) -> sqlite3.Connection | None:
    uri = 'file:' + quote(str(path).replace('\\', '/'), safe='/:') + '?mode=ro'
    try:
        return sqlite3.connect(uri, uri=True, timeout=2.0)
    except sqlite3.Error:
        return None


def _session_rows_from(con: sqlite3.Connection) -> list[bytes]:
    """从一个已打开的 `state.vscdb` 连接里取出所有 HuaweiCloudSession 信封。"""
    try:
        rows = con.execute(
            'SELECT value FROM ItemTable WHERE key LIKE ?',
            (f'%{SESSION_KEY_SUBSTR}%',)).fetchall()
    except sqlite3.Error:
        return []
    out: list[bytes] = []
    for (raw,) in rows:
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        data = obj.get('data')
        if isinstance(data, list):
            try:
                out.append(bytes(int(b) & 0xff for b in data))
            except (TypeError, ValueError):
                continue
    return out


def _decrypt_session(blob: bytes, key: bytes) -> dict | None:
    if blob[:3] != b'v10' or len(blob) <= 15:
        return None
    try:
        plain = _os_crypt.aes_gcm_decrypt(key, blob[3:15], blob[15:])
    except Exception:  # noqa: BLE001
        return None
    try:
        obj = json.loads(plain.decode('utf-8', 'replace'))
    except (UnicodeDecodeError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def _account_of(session: dict) -> dict | None:
    refresh = str(session.get('refresh_token') or '').strip()
    access_key = str(session.get('accessKey') or '').strip()
    secret_key = str(session.get('secretKey') or '').strip()
    security = str(session.get('securitytoken') or '').strip()
    if not refresh and not (access_key and security):
        return None
    account = session.get('account') \
        if isinstance(session.get('account'), dict) else {}
    ctx = session.get('loginContext') \
        if isinstance(session.get('loginContext'), dict) else {}
    dpop_pair = ctx.get('dpopKeyPair') \
        if isinstance(ctx.get('dpopKeyPair'), dict) else {}
    pkce = ctx.get('pkcePair') if isinstance(ctx.get('pkcePair'), dict) else {}
    return {
        'refreshToken': refresh,
        'accessKeyId': access_key,
        'secretAccessKey': secret_key,
        'securityToken': security,
        'expiredAt': str(session.get('expires_at') or '').strip(),
        'uid': str(account.get('id') or '').strip(),
        'userName': str(account.get('label') or '').strip(),
        'domainId': str(session.get('domainId') or '').strip(),
        'dpopJwk': dpop_pair.get('privateKeyJwk')
        if isinstance(dpop_pair.get('privateKeyJwk'), dict) else None,
        'codeVerifier': str(pkce.get('codeVerifier') or '').strip(),
        'source': 'desktop',
        'name': 'CodeArts Agent 桌面端',
    }


def _sessions_from_vscdb(path: Path) -> list[dict]:
    con = _connect_ro(path)
    if con is None:
        return []
    try:
        blobs = _session_rows_from(con)
    finally:
        try:
            con.close()
        except sqlite3.Error:
            pass
    return blobs


def read_accounts() -> list[dict]:
    """本机所有已登录的 CodeArts Agent 会话。"""
    base = user_data_dir()
    key = chromium.master_key(base)
    if key is None:
        return []
    out: list[dict] = []
    for blob in _sessions_from_vscdb(vscdb_path(base)):
        session = _decrypt_session(blob, key)
        if session is None:
            continue
        account = _account_of(session)
        if account is not None:
            out.append(account)
    return out


def _vscdb_from_bytes(raw: bytes) -> Path | None:
    """把登录器上传的 `state.vscdb` 字节写成临时文件，返回路径。"""
    tmp = Path(tempfile.mkdtemp(prefix='codearts-vscdb-'))
    path = tmp / 'state.vscdb'
    try:
        path.write_bytes(raw)
    except OSError:
        return None
    return path


def read_bundle(files: object) -> list[dict]:
    """登录器「从本机导入」：解客户端上传的 `state.vscdb` + DPAPI 主密钥。

    与 `read_accounts` 的区别只在**文件从哪来**：那条路径读的是 token-farm
    所在机器，这里读的是用户电脑（经登录器上传）。CodeArts Agent 的会话信封
    是 Electron safeStorage（Chromium 同款 DPAPI + AES-256-GCM），DPAPI 只能
    在用户那台机器上解——所以**登录器负责把 `Local State` 里的
    `os_crypt.encrypted_key` 用 DPAPI 解开**，把 32 字节主密钥以 `master-key`
    发上来；AES-GCM 解密与会话字段提取仍在服务端。
    """
    from .. import bundle as bundle_mod

    blobs = bundle_mod.read(files)
    vscdb_blobs = blobs.get('state.vscdb') or []
    keys = [key for key in (blobs.get('master-key') or ()) if len(key) == 32]
    if not vscdb_blobs:
        raise ValueError(
            '没有读到 CodeArts Agent 的会话库：请先完全退出 CodeArts Agent'
            '（含托盘图标）再点「从本机导入」')
    if not keys:
        raise ValueError(
            '没有拿到 CodeArts Agent 的解密密钥：请确认本机已登录 CodeArts Agent，'
            '并用登录器在同一台电脑上导入')
    key = keys[0]
    out: list[dict] = []
    for raw in vscdb_blobs:
        tmp_path = _vscdb_from_bytes(raw)
        if tmp_path is None:
            continue
        for blob in _sessions_from_vscdb(tmp_path):
            session = _decrypt_session(blob, key)
            if session is None:
                continue
            account = _account_of(session)
            if account is not None:
                out.append(account)
    return out
