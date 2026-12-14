"""从本机 Chromium 系浏览器只读读取 Discovery 控制台登录态。

网页登录页 `https://discovery.intern-ai.org.cn/token-plan/home` 登录成功后
会在 `intern-ai.org.cn` 下种一枚 `uaa-token` Cookie。面板后端与浏览器在
同一台机器时，登录完成后可以直接从浏览器的 Cookie 库把它读出来，用户不必
再开 DevTools 复制。

支持 Chrome / Edge / Brave / Chromium 的标准安装（Windows）：

    %LOCALAPPDATA%\\Google\\Chrome\\User Data\\Default\\Network\\Cookies
    %LOCALAPPDATA%\\Microsoft\\Edge\\User Data\\Default\\Network\\Cookies
    %LOCALAPPDATA%\\BraveSoftware\\Brave-Browser\\User Data\\...
    %LOCALAPPDATA%\\Chromium\\User Data\\...

Cookie 值是 `v10` / `v11` 前缀 + nonce(12) + AES-256-GCM；master key 来自
`Local State` 的 `os_crypt.encrypted_key`（DPAPI 保护）。Chromium >= 130
的明文前 32 字节是 `sha256(host_key)` 的域绑定哈希，剥掉才是真正的值。
`v20`（app-bound）等读不了的记录直接跳过。

本模块**只读**：Cookie 库被浏览器占用时，用共享读复制到临时文件再查，
不修改浏览器自己的文件。`DISCOVERY_BROWSER_DATA_DIR` 可覆盖 User Data
目录（测试 / 非标准安装用）。
"""
from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import sqlite3
import tempfile
from pathlib import Path
from urllib.parse import unquote

from ..qoder._vendor.qoder_sign import aes_gcm_decrypt, dpapi_unprotect
from . import constants as C

__all__ = ['available', 'user_data_dirs', 'profile_dirs', 'read_tokens']

# 浏览器名 → User Data 目录相对 `%LOCALAPPDATA%` 的路径。
_BROWSER_DIRS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ('Chrome', ('Google', 'Chrome', 'User Data')),
    ('Edge', ('Microsoft', 'Edge', 'User Data')),
    ('Brave', ('BraveSoftware', 'Brave-Browser', 'User Data')),
    ('Chromium', ('Chromium', 'User Data')),
)
_COOKIE_REL = Path('Network') / 'Cookies'
# Chrome 96 之前把 Cookie 库放在 profile 根目录；新版才移到 `Network/`。
_LEGACY_COOKIE_REL = Path('Cookies')
_LOCAL_STATE = 'Local State'

# DPAPI 解出的 master key 在一个进程里不会变；网页登录每 1.5 秒扫一次
# Cookie 库，缓存后不必反复调 DPAPI。
_MASTER_CACHE: dict[str, bytes] = {}


def _local_appdata() -> Path | None:
    if os.name != 'nt':
        return None
    text = str(os.environ.get('LOCALAPPDATA') or '').strip()
    if text:
        return Path(text)
    home = str(os.environ.get('USERPROFILE') or '').strip()
    return Path(home) / 'AppData' / 'Local' if home else None


def user_data_dirs() -> list[tuple[str, Path]]:
    """本机可用的浏览器 User Data 目录 `[(浏览器名, 路径)]`。"""
    override = str(os.environ.get('DISCOVERY_BROWSER_DATA_DIR') or '').strip()
    if override:
        path = Path(override).expanduser()
        return [('自定义', path)] if path.is_dir() else []
    local = _local_appdata()
    if local is None:
        return []
    out: list[tuple[str, Path]] = []
    for name, parts in _BROWSER_DIRS:
        path = local.joinpath(*parts)
        if path.is_dir():
            out.append((name, path))
    return out


def available() -> bool:
    return bool(user_data_dirs())


def _cookie_db(profile: Path) -> Path | None:
    """profile 下实际的 Cookie 库路径（新版 `Network/` 优先）。"""
    for rel in (_COOKIE_REL, _LEGACY_COOKIE_REL):
        path = profile / rel
        if path.is_file():
            return path
    return None


def profile_dirs(base: Path) -> list[Path]:
    """`Default` 与 `Profile *` 下确实有 Cookie 库的目录。"""
    dirs: list[Path] = []
    default = base / 'Default'
    if _cookie_db(default) is not None:
        dirs.append(default)
    try:
        profiles = sorted(base.glob('Profile *'))
    except OSError:
        profiles = []
    for profile in profiles:
        if _cookie_db(profile) is not None and profile not in dirs:
            dirs.append(profile)
    return dirs


def _read_file_shared(path: Path) -> bytes:
    """共享读打开可能被浏览器独占的文件。非 Windows 退回普通读。"""
    if os.name != 'nt':
        return path.read_bytes()
    k32 = ctypes.windll.kernel32
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.CreateFileW.argtypes = [
        ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    k32.ReadFile.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
    k32.GetFileSize.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    # GENERIC_READ | FILE_SHARE_READ|WRITE|DELETE | OPEN_EXISTING
    handle = k32.CreateFileW(str(path), 0x80000000, 0x1 | 0x2 | 0x4,
                             None, 3, 0x80, None)
    if not handle or handle == ctypes.c_void_p(-1).value:
        raise OSError(f'CreateFileW failed: {ctypes.get_last_error()}')
    try:
        size = int(k32.GetFileSize(handle, None))
        buf = ctypes.create_string_buffer(max(size, 0))
        read = ctypes.c_uint32(0)
        k32.ReadFile(handle, buf, size, ctypes.byref(read), None)
        return buf.raw[:read.value]
    finally:
        k32.CloseHandle(handle)


def _master_key(base: Path) -> bytes | None:
    cache_key = str(base)
    if cache_key in _MASTER_CACHE:
        return _MASTER_CACHE[cache_key]
    key: bytes | None = None
    try:
        state = json.loads((base / _LOCAL_STATE).read_text(encoding='utf-8'))
        enc = base64.b64decode(
            (state.get('os_crypt') or {}).get('encrypted_key') or '')
    except (OSError, ValueError, TypeError):
        enc = b''
    if enc[:5] == b'DPAPI':
        enc = enc[5:]
    if enc:
        try:
            raw = dpapi_unprotect(enc)
            key = raw if len(raw) == 32 else None
        except (OSError, RuntimeError):
            key = None
    if key is not None:
        _MASTER_CACHE[cache_key] = key
    return key


def _decrypt_value(blob: bytes, host: str, key: bytes | None) -> str:
    """解出一条 Cookie 的值；不支持 / 失败返回空串。"""
    if not blob or key is None:
        return ''
    if blob[:3] not in (b'v10', b'v11'):
        return ''  # v20（app-bound）等不支持
    try:
        plain = aes_gcm_decrypt(key, blob[3:15], blob[15:])
    except Exception:  # noqa: BLE001 —— 单条坏 Cookie 不该挡住整次读取
        return ''
    # Chromium >= 130：明文前 32 字节是 sha256(host_key)，剥掉才是 Cookie 值。
    if len(plain) > 32 and plain[:32] == hashlib.sha256(
            host.encode('utf-8')).digest():
        plain = plain[32:]
    return plain.decode('utf-8', 'replace')


def _host_matches(host: object) -> bool:
    """精确匹配控制台域及其子域，避免放过 `evilintern-ai.org.cn`。"""
    text = str(host or '').strip().lower().lstrip('.')
    domain = C.CONSOLE_COOKIE_DOMAIN
    return text == domain or text.endswith('.' + domain)


def _cookie_rows(db: Path) -> list[tuple[str, str, bytes, str, int]]:
    """复制 Cookie 库（含 WAL）到临时目录再查，避免锁库 / 读到半写状态。"""
    with tempfile.TemporaryDirectory(prefix='discovery-cookies-') as tmp:
        copy = Path(tmp) / 'Cookies'
        try:
            copy.write_bytes(_read_file_shared(db))
            for suffix in ('-wal', '-shm'):
                source = Path(str(db) + suffix)
                if source.is_file():
                    Path(str(copy) + suffix).write_bytes(
                        _read_file_shared(source))
            con = sqlite3.connect(str(copy))
            try:
                rows = con.execute(
                    'select host_key, name, encrypted_value, value, '
                    'creation_utc from cookies').fetchall()
            finally:
                con.close()
        except (OSError, sqlite3.Error):
            return []
        out: list[tuple[str, str, bytes, str, int]] = []
        for host, name, encrypted, plain, created in rows:
            try:
                stamp = int(created or 0)
            except (TypeError, ValueError):
                stamp = 0
            out.append((str(host or ''), str(name or ''),
                        bytes(encrypted or b''), str(plain or ''), stamp))
        return out


def read_tokens() -> list[dict]:
    """读取本机浏览器里的 Discovery 控制台会话，最新的在前。

    返回 `[{token, browser, profile, host, created}]`；同一枚 token 只保留
    最新的一条。读不到任何登录态时返回空列表（由调用方提示粘贴兜底）。
    """
    found: dict[str, dict] = {}
    for browser, base in user_data_dirs():
        master = _master_key(base)
        for profile in profile_dirs(base):
            db = _cookie_db(profile)
            if db is None:
                continue
            for host, name, encrypted, plain, created in _cookie_rows(db):
                if name != C.CONSOLE_COOKIE_NAME or not _host_matches(host):
                    continue
                value = plain or _decrypt_value(encrypted, host, master)
                value = str(value or '').strip()
                if not value:
                    continue
                # 控制台可能把值写成 URL 编码（js-cookie 的默认行为）。
                if '%' in value:
                    try:
                        value = unquote(value)
                    except ValueError:
                        pass
                old = found.get(value)
                if old is None or created > int(old.get('created') or 0):
                    found[value] = {
                        'token': value,
                        'browser': browser,
                        'profile': profile.name,
                        'host': host.lstrip('.'),
                        'created': created,
                    }
    return sorted(found.values(),
                  key=lambda item: int(item.get('created') or 0),
                  reverse=True)
