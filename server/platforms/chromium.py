"""本机 Chromium 系客户端的 Cookie 库读取与解密（各平台共用的那一层）。

为什么会有这个模块：Tabbit / Coze / Discovery / 豆包都要回答同一个问题——
「用户这台机器上某个 Chromium 系客户端里，某几个域的 Cookie 是什么」。原先
三个平台各写一份，连 `CreateFileW` 的 argtypes 都抄了三遍；豆包要接本机导入时
再抄第四遍就说不过去了，所以把**与平台无关**的部分集中在这里：

  · 定位 User Data 目录、枚举 `Default` / `Profile *`；
  · 复制 Cookie 库（含 `-wal` / `-shm`）到临时目录再查——不碰原库，也不会
    读到半写状态；共享读在有别人共享打开时能读，但客户端独占时仍然读不到
    （见 `read_file_shared`），由调用方用 `read_error` 翻译成可执行提示；
  · `Local State` → `os_crypt.encrypted_key` → DPAPI → 32 字节 master key；
  · `v10` / `v11` 载荷 → AES-256-GCM → 剥掉 Chromium >= 130 的 32 字节域哈希。

留在各平台 `desktop.py` 里的只有**平台自己的事**：读哪个目录、要哪些域、哪些
Cookie 名算登录态、怎么拼成 `import_account` 认识的对象。这一层不认识任何
平台，也不知道「登录态」长什么样。

加密细节（v10 布局、域哈希、v20 不支持）见 `cookies.md` 式的行内注释，来源是
Chromium 的 `os_crypt` 实现与本机实测（2026-12-21：豆包桌面端 29 条 Cookie
全部按此解出）。

本模块**只读**：不改客户端任何文件。DPAPI 只在 Windows 可用，其它平台
`master_key()` 返回 None，调用方据此跳过解密（`plain_value` 仍可读未加密的
老记录）。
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

from . import _os_crypt
__all__ = [
    'COOKIE_REL', 'LEGACY_COOKIE_REL', 'LOCAL_STATE_NAME',
    'appdata_dir', 'user_data_dir', 'cookie_db', 'profile_dirs',
    'read_file_shared', 'read_error', 'master_key', 'decrypt_value',
    'cookie_rows', 'value_of',
]

#: 新版 Chromium 的 Cookie 库位置（相对 profile 目录）。
COOKIE_REL = Path('Network') / 'Cookies'
#: Chrome 96 之前的旧位置，仍在少数客户端里出现。
LEGACY_COOKIE_REL = Path('Cookies')
#: master key 所在文件（相对 User Data 目录）。
LOCAL_STATE_NAME = 'Local State'

#: DPAPI 解出的 master key 在一个进程里不会变。网页登录会每 1.5 秒扫一次
#: Cookie 库（见 `platforms/discovery/browser.py`），缓存后不必反复调 DPAPI。
_MASTER_CACHE: dict[str, bytes] = {}


# ── 定位 ────────────────────────────────────────────────────
def appdata_dir(roaming: bool = False) -> Path | None:
    """`%LOCALAPPDATA%`（`roaming=True` 时是 `%APPDATA%`）；非 Windows 返回 None。"""
    if os.name != 'nt':
        return None
    var = 'APPDATA' if roaming else 'LOCALAPPDATA'
    text = str(os.environ.get(var) or '').strip()
    if text:
        return Path(text)
    home = str(os.environ.get('USERPROFILE') or '').strip()
    if not home:
        return None
    parts = ('AppData', 'Roaming') if roaming else ('AppData', 'Local')
    return Path(home).joinpath(*parts)


def user_data_dir(*parts: str, override: str = '', roaming: bool = False,
                  ) -> Path:
    """`<appdata>/<parts...>`；`override` 环境变量的值优先（测试 / 非标准安装）。

    `override` 传的是**环境变量名**而不是值：各平台用 `TABBIT_USER_DATA_DIR`
    这类官方约定，测试里设一下就能指向临时目录。
    """
    text = str(os.environ.get(override) or '').strip() if override else ''
    if text:
        return Path(text).expanduser()
    base = appdata_dir(roaming=roaming)
    if base is not None:
        return base.joinpath(*parts)
    home = Path.home()
    sub = ('AppData', 'Roaming') if roaming else ('AppData', 'Local')
    return home.joinpath(*sub, *parts)


def cookie_db(profile: Path) -> Path | None:
    """profile 下实际的 Cookie 库路径（新版 `Network/` 优先，旧布局兜底）。"""
    for rel in (COOKIE_REL, LEGACY_COOKIE_REL):
        path = profile / rel
        if path.is_file():
            return path
    return None


def profile_dirs(base: Path) -> list[Path]:
    """`Default` 与 `Profile *` 下**确实有 Cookie 库**的目录。"""
    dirs: list[Path] = []
    default = base / 'Default'
    if cookie_db(default) is not None:
        dirs.append(default)
    try:
        profiles = sorted(base.glob('Profile *'))
    except OSError:
        profiles = []
    for profile in profiles:
        if cookie_db(profile) is not None and profile not in dirs:
            dirs.append(profile)
    return dirs


# ── 读取 ────────────────────────────────────────────────────
def read_file_shared(path: Path) -> bytes:
    """用共享读打开可能被其它进程占用的文件；非 Windows 退回普通读。

    为什么不用 `copy2` / `read_bytes`：它们默认不共享，遇到别人持有句柄时直接
    失败；这里显式 `FILE_SHARE_READ|WRITE|DELETE`，对方也是共享打开时就能读。

    ⚠️ 但这**不是万能的**：Chromium 系客户端（Chrome / Edge / 豆包桌面端）把
    Cookie 库以**独占**方式打开，共享位救不了——2026-12-21 实测豆包客户端运行
    期间 `CreateFileW` 直接失败（`ERROR_SHARING_VIOLATION`），必须关掉客户端。
    调用方应当把「读不到」翻译成「请先退出客户端」，而不是「没有登录」。
    """
    if os.name != 'nt':
        return path.read_bytes()
    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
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
        # `use_last_error=True` + `ctypes.get_last_error()` 才拿得到真实错误码
        # （默认的 GetLastError 会被 ctypes 的调用覆盖成 0）。
        code = ctypes.get_last_error()
        detail = (ctypes.FormatError(code).strip() if code
                  else 'CreateFileW failed')
        raise OSError(code, detail, str(path))
    try:
        size = int(k32.GetFileSize(handle, None))
        buf = ctypes.create_string_buffer(max(size, 0))
        read = wintypes.DWORD(0)
        k32.ReadFile(handle, buf, size, ctypes.byref(read), None)
        return buf.raw[:read.value]
    finally:
        k32.CloseHandle(handle)


def read_error(db: Path) -> str:
    """这条 Cookie 库现在能不能读；能读返回空串，读不了返回给用户看的说明。

    `ERROR_SHARING_VIOLATION`（32）/ `ERROR_LOCK_VIOLATION`（33）与
    `ERROR_ACCESS_DENIED`（5）几乎都是「客户端还开着」，其余按原文回报。
    """
    try:
        read_file_shared(db)
        return ''
    except OSError as exc:
        # Python 在 Windows 上不一定填 `winerror`（`OSError(32, ...)` 实测是
        # None），所以两个字段都看，把 Windows 错误码当 errno 用。
        code = int(getattr(exc, 'winerror', 0) or getattr(exc, 'errno', 0) or 0)
        if code in (5, 32, 33):
            return ('Cookie 库正被客户端独占，请先完全退出客户端'
                    '（含托盘图标）再点导入')
        return f'读取 Cookie 库失败：{exc.strerror or exc}'


def cookie_rows(db: Path, columns: str = 'host_key, name, encrypted_value, value'
                ) -> list[tuple]:
    """复制 Cookie 库（含 WAL）到临时目录再查，避免锁库 / 读到半写状态。

    `columns` 是 `select` 列表，默认四列；需要 `creation_utc` 之类的时间戳时
    由调用方追加（Discovery 用它挑最新的一份登录态）。返回的行与列顺序一致，
    类型在这里归一：`host` / `name` / `value` 是 `str`，`encrypted_value` 是
    `bytes`，其余列原样（`int` 由调用方自己转，读不出就跳过这条）。
    """
    with tempfile.TemporaryDirectory(prefix='chromium-cookies-') as tmp:
        copy = Path(tmp) / 'Cookies'
        try:
            copy.write_bytes(read_file_shared(db))
            for suffix in ('-wal', '-shm'):
                source = Path(str(db) + suffix)
                if source.is_file():
                    Path(str(copy) + suffix).write_bytes(
                        read_file_shared(source))
            con = sqlite3.connect(str(copy))
            try:
                rows = con.execute(f'select {columns} from cookies').fetchall()
            finally:
                con.close()
        except (OSError, sqlite3.Error):
            return []
    out: list[tuple] = []
    for row in rows:
        items = list(row)
        if len(items) >= 4:
            items[0] = str(items[0] or '')
            items[1] = str(items[1] or '')
            items[2] = bytes(items[2] or b'')
            items[3] = str(items[3] or '')
        out.append(tuple(items))
    return out


# ── 解密 ────────────────────────────────────────────────────
def master_key(base: Path) -> bytes | None:
    """`Local State` 的 `os_crypt.encrypted_key` → DPAPI → 32 字节 AES key。

    解不出（非 Windows / 文件缺失 / DPAPI 失败 / 长度不对）返回 None，
    调用方据此跳过解密而不是让整次导入失败。成功结果按目录缓存。
    """
    cache_key = str(base)
    cached = _MASTER_CACHE.get(cache_key)
    if cached is not None:
        return cached
    try:
        state = json.loads((base / LOCAL_STATE_NAME).read_text(encoding='utf-8'))
        enc = base64.b64decode(
            (state.get('os_crypt') or {}).get('encrypted_key') or '')
    except (OSError, ValueError, TypeError):
        return None
    if enc[:5] == b'DPAPI':
        enc = enc[5:]
    if not enc:
        return None
    try:
        raw = _os_crypt.dpapi_unprotect(enc)
    except (OSError, RuntimeError):
        return None
    key = raw if len(raw) == 32 else None
    if key is not None:
        _MASTER_CACHE[cache_key] = key
    return key


def decrypt_value(blob: bytes, host: str, key: bytes | None) -> str:
    """解一条 `encrypted_value`；不支持 / 失败返回空串。

    支持 `v10` / `v11`（nonce 12 + AES-256-GCM + tag）。`v20`（app-bound，
    密钥绑定到具体可执行文件）不在这里实现——读不了就跳过，不猜。

    Chromium >= 130 把 `sha256(host_key)` 放在明文前 32 字节（域绑定，防止
    Cookie 库被拷到别的域下复用），剥掉才是真正的值。
    """
    if not blob or key is None:
        return ''
    if blob[:3] not in (b'v10', b'v11'):
        return ''
    try:
        plain = _os_crypt.aes_gcm_decrypt(key, blob[3:15], blob[15:])
    except Exception:  # noqa: BLE001 —— 单条坏 Cookie 不该挡住整次导入
        return ''
    if len(plain) > 32 and plain[:32] == hashlib.sha256(
            host.encode('utf-8')).digest():
        plain = plain[32:]
    # Cookie 值要原样放进 `Cookie:` 请求头：解出来不是合法 UTF-8 就跳过这条
    # （实测 `aha/users/.../profile_explorer` 里有一条 locale 是二进制，用
    # `errors='replace'` 会混进 U+FFFD，后续 httpx 构造请求头直接抛
    # UnicodeEncodeError，整条账号都不可用）。
    try:
        return plain.decode('utf-8')
    except UnicodeDecodeError:
        return ''


def value_of(host: str, name: str, encrypted: bytes, plain: str,
             key: bytes | None) -> str:
    """一条记录的最终值：优先库里明文的 `value`，否则解密 `encrypted_value`。"""
    return str(plain or '') or decrypt_value(bytes(encrypted or b''),
                                             str(host or ''), key)
