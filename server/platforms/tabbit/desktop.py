"""从本机 Tabbit 浏览器客户端只读导入已登录的 Cookie。

安装版布局（Windows）：

    %LOCALAPPDATA%\\Tabbit Browser\\User Data\\Default\\Network\\Cookies
    %LOCALAPPDATA%\\Tabbit Browser\\User Data\\Local State

Cookie 是 `v10` 前缀 + nonce(12) + AES-256-GCM。master key = Local State 的
`os_crypt.encrypted_key` 去掉 `DPAPI` 前缀后经 `CryptUnprotectData` 解出。
Chromium >= 130 的明文前 32 字节是 `sha256(host_key)` 的域绑定哈希，剥掉才是
真正的 Cookie 值。

本模块**只读**，扫盘全程不修改客户端文件：

  · Cookie 库被浏览器独占时，用 `CreateFileW(FILE_SHARE_READ|WRITE|DELETE)`
    读原始字节到临时文件再查（与 coze 的 `shutil.copy2` 相比，客户端开着也能读）；
  · 解密工具复用 `qoder/_vendor/qoder_sign.py` 的纯标准库 AES-GCM —— 本机环境
    没有 `cryptography`，不能走 coze/desktop.py 那条路径；
  · 单条 Cookie 解密失败就跳过，不让一条坏记录挡住整个导入。

`TABBIT_USER_DATA_DIR` 可覆盖 User Data 目录（测试 / 非标准安装用）。
"""
from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import sqlite3
import tempfile
from ctypes import wintypes
from pathlib import Path

from ..qoder._vendor.qoder_sign import aes_gcm_decrypt, dpapi_unprotect
from . import constants as C

APP_DIR_NAME = 'Tabbit Browser'
USER_DATA_DIR_NAME = 'User Data'
COOKIE_REL = Path('Network') / 'Cookies'
LOCAL_STATE_NAME = 'Local State'

# 只有 web.* 两个主域的 Cookie 是 API 用的；skills.* 是子产品的，忽略。
SITE_HOSTS = {
    'web.tabbit.com': C.SITES[0],
    'web.tabbit.ai': C.SITES[1],
}
TOKEN_COOKIE_NAMES = ('token', '_token')
SESSION_COOKIE_NAMES = ('next-auth.session-token',
                        '__Secure-next-auth.session-token')
UID_COOKIE_NAMES = ('user_id', 'userId', 'uid')

__all__ = ['user_data_dir', 'profile_dirs', 'storage_paths', 'read_accounts']


def user_data_dir() -> Path:
    override = str(os.environ.get('TABBIT_USER_DATA_DIR') or '').strip()
    if override:
        return Path(override).expanduser()
    local = str(os.environ.get('LOCALAPPDATA') or '').strip()
    if local:
        return Path(local) / APP_DIR_NAME / USER_DATA_DIR_NAME
    return (Path.home() / 'AppData' / 'Local'
            / APP_DIR_NAME / USER_DATA_DIR_NAME)


def profile_dirs(base: Path | None = None) -> list[Path]:
    base = base or user_data_dir()
    dirs: list[Path] = []
    default = base / 'Default'
    if (default / COOKIE_REL).is_file():
        dirs.append(default)
    for profile in sorted(base.glob('Profile *')):
        if (profile / COOKIE_REL).is_file() and profile not in dirs:
            dirs.append(profile)
    return dirs


def storage_paths() -> list[dict]:
    """返回导入来源（面板的「来源」列表用）；路径仅用于展示，不回传明文。"""
    base = user_data_dir()
    paths: list[dict] = []
    for profile in profile_dirs(base):
        paths.append({'path': str(profile / COOKIE_REL),
                      'user': profile.name})
        state = base / LOCAL_STATE_NAME
        if state.is_file():
            paths.append({'path': str(state), 'user': ''})
    return paths


def _read_file_shared(path: Path) -> bytes:
    """用共享读打开可能被浏览器独占的文件，绕开 CopyFile2 的独占锁。"""
    if os.name != 'nt':
        return path.read_bytes()
    k32 = ctypes.windll.kernel32
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    k32.ReadFile.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    k32.GetFileSize.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    # GENERIC_READ | FILE_SHARE_READ|WRITE|DELETE | OPEN_EXISTING
    handle = k32.CreateFileW(str(path), 0x80000000, 0x1 | 0x2 | 0x4,
                             None, 3, 0x80, None)
    if not handle or handle == ctypes.c_void_p(-1).value:
        raise OSError(f'CreateFileW failed: {ctypes.get_last_error()}')
    try:
        size = int(k32.GetFileSize(handle, None))
        buf = ctypes.create_string_buffer(size)
        read = wintypes.DWORD(0)
        k32.ReadFile(handle, buf, size, ctypes.byref(read), None)
        return buf.raw[:read.value]
    finally:
        k32.CloseHandle(handle)


def _master_key(base: Path) -> bytes | None:
    try:
        state = json.loads((base / LOCAL_STATE_NAME).read_text(encoding='utf-8'))
        enc = base64.b64decode(
            (state.get('os_crypt') or {}).get('encrypted_key') or '')
    except (OSError, ValueError, TypeError):
        return None
    if enc[:5] == b'DPAPI':
        enc = enc[5:]
    try:
        key = dpapi_unprotect(enc)
    except (OSError, RuntimeError):
        return None
    return key if len(key) == 32 else None


def _decrypt_value(blob: bytes, host: str, key: bytes | None) -> str:
    if not blob or key is None:
        return ''
    if blob[:3] not in (b'v10', b'v11'):
        return ''  # v20（app-bound）等不支持
    try:
        plain = aes_gcm_decrypt(key, blob[3:15], blob[15:])
    except Exception:  # noqa: BLE001 —— 单条坏 Cookie 不该挡住导入
        return ''
    # Chromium >= 130：明文前 32 字节是 sha256(host_key)，剥掉才是 Cookie 值。
    if len(plain) > 32 and plain[:32] == hashlib.sha256(
            host.encode('utf-8')).digest():
        plain = plain[32:]
    return plain.decode('utf-8', 'replace')


def _cookie_rows(db: Path) -> list[tuple[str, str, bytes, str]]:
    """复制 Cookie 库（含 WAL）到临时目录再查，避免锁库 / 部分写入。"""
    with tempfile.TemporaryDirectory(prefix='tabbit-desktop-') as tmp:
        copy = Path(tmp) / 'Cookies'
        try:
            copy.write_bytes(_read_file_shared(db))
            for suffix in ('-wal', '-shm'):
                source = Path(str(db) + suffix)
                if source.is_file():
                    Path(str(copy) + suffix).write_bytes(
                        _read_file_shared(source))
            con = sqlite3.connect(str(copy))
            rows = con.execute(
                'select host_key, name, encrypted_value, value from cookies'
            ).fetchall()
            con.close()
            return rows
        except (OSError, sqlite3.Error):
            return []


def read_accounts() -> list[dict]:
    """读取本机客户端 Cookie，产出 `import_account` 认识的对象列表。

    按 host 分组，每个主域最多一个账号：优先 `token`（JWT），否则退回
    `next-auth.session-token`（整段回放）；只保留带登录 cookie 的组。
    """
    base = user_data_dir()
    key = _master_key(base)
    out: list[dict] = []
    for profile in profile_dirs(base):
        rows = _cookie_rows(profile / COOKIE_REL)
        grouped: dict[str, dict[str, str]] = {}
        for host, name, encrypted, plain in rows:
            host = str(host or '')
            if host not in SITE_HOSTS:
                continue
            value = str(plain or '') or _decrypt_value(
                bytes(encrypted or b''), host, key)
            if value:
                grouped.setdefault(host, {})[str(name or '')] = value
        for host, pairs in grouped.items():
            token = next((pairs[n] for n in TOKEN_COOKIE_NAMES
                          if pairs.get(n)), '')
            session = next((pairs[n] for n in SESSION_COOKIE_NAMES
                            if pairs.get(n)), '')
            if not token and not session:
                continue
            uid = next((pairs[n] for n in UID_COOKIE_NAMES
                        if pairs.get(n)), '')
            out.append({
                'token': token or session,
                'userId': uid,
                'site': SITE_HOSTS[host],
                'source': 'desktop',
                'name': f'Tabbit 桌面端 ({host})',
            })
    return out
