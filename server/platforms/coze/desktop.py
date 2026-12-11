"""从本机 Coze 桌面客户端（1.x，Electron）只读导入已登录的 Cookie。

安装版布局（Windows）：

    %APPDATA%\\Coze\\Network\\Cookies        Chromium Cookie 数据库（SQLite）
    %APPDATA%\\Coze\\Local State            `os_crypt.encrypted_key`（DPAPI 保护）

Cookie 值多为 `v10` / `v11` 前缀 + AES-256-GCM：nonce 12 字节，ciphertext 含
16 字节 auth tag。master key = Local State 的 `encrypted_key` 去掉 `DPAPI`
前缀后经 `CryptUnprotectData` 解出。Chromium >= 130 的明文前 32 字节是域哈希，
需剥掉才是真正的 Cookie 值（与 `coze_cookie.js` 的解密口径一致）。

本模块**只读**：复制数据库到临时文件再查，不碰客户端自己的文件；解密失败的
Cookie 跳过，不让一条坏记录挡住整个导入。`COZE_USER_DATA_DIR` 可覆盖目录。
"""
from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path

from . import constants as C

APP_DIR_NAME = 'Coze'
COOKIE_REL = Path('Network') / 'Cookies'
LOCAL_STATE_NAME = 'Local State'


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [('cbData', ctypes.c_ulong),
                ('pbData', ctypes.POINTER(ctypes.c_char))]


def _dpapi_unprotect(blob: bytes) -> bytes:
    if os.name != 'nt':
        raise RuntimeError('DPAPI 只在 Windows 可用')
    buf = ctypes.create_string_buffer(blob)
    blob_in = _DATA_BLOB(len(blob), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = _DATA_BLOB()
    ok = ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out))
    if not ok:
        raise RuntimeError('CryptUnprotectData 失败')
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def user_data_dir() -> Path:
    override = str(os.environ.get('COZE_USER_DATA_DIR') or '').strip()
    if override:
        return Path(override).expanduser()
    roaming = str(os.environ.get('APPDATA') or '').strip()
    if roaming:
        return Path(roaming) / APP_DIR_NAME
    return Path.home() / 'AppData' / 'Roaming' / APP_DIR_NAME


def storage_paths() -> list[dict]:
    base = user_data_dir()
    paths: list[dict] = []
    if (base / COOKIE_REL).is_file():
        paths.append({'path': base / COOKIE_REL, 'user': Path.home().name})
    if (base / LOCAL_STATE_NAME).is_file():
        paths.append({'path': base / LOCAL_STATE_NAME, 'user': ''})
    return paths


def _master_key(base: Path):
    try:
        state = json.loads((base / LOCAL_STATE_NAME).read_text(encoding='utf-8'))
        enc = base64.b64decode(state['os_crypt']['encrypted_key'])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if enc[:5] == b'DPAPI':
        enc = enc[5:]
    try:
        key = _dpapi_unprotect(enc)
    except (RuntimeError, OSError):
        return None
    return key if len(key) == 32 else None


def _decrypt_value(value: bytes, host: str, master: bytes | None):
    if not value:
        return ''
    if value[:3] not in (b'v10', b'v11'):
        return ''  # v20（app-bound）等不支持
    if master is None:
        return ''
    try:
        from . import _aesgcm
        plain = _aesgcm.aes_gcm_decrypt(master, value[3:15], value[15:])
    except Exception:  # noqa: BLE001 —— 单条坏 Cookie 不该挡住导入
        return ''
    # Chromium >= 130：明文前 32 字节是 sha256(host_key)，剥掉才是 Cookie 值。
    if len(plain) > 32 and plain[:32] == hashlib.sha256(host.encode('utf-8')).digest():
        plain = plain[32:]
    return plain.decode('utf-8', 'replace')


def read_accounts() -> list[dict]:
    """读取本机客户端 Cookie，产出 `import_account` 认识的对象列表。

    一次返回所有 `.coze.cn` 域 Cookie（通常属于同一账号）。按 host 分组，
    每组一个账号；只保留带 session cookie 的组。
    """
    base = user_data_dir()
    db_path = base / COOKIE_REL
    if not db_path.is_file():
        return []
    master = _master_key(base)
    out: list[dict] = []
    with tempfile.TemporaryDirectory(prefix='coze-desktop-') as tmp:
        copy = Path(tmp) / 'Cookies'
        try:
            shutil.copy2(db_path, copy)
            con = sqlite3.connect(str(copy))
            rows = con.execute(
                'select host_key, name, encrypted_value, value from cookies'
            ).fetchall()
            con.close()
        except (OSError, sqlite3.Error):
            return []
    grouped: dict[str, dict[str, str]] = {}
    for host, name, encrypted, plain in rows:
        host = str(host or '')
        if not host.endswith('coze.cn'):
            continue
        value = str(plain or '') or _decrypt_value(bytes(encrypted or b''),
                                                   host, master)
        if not value or name not in C.AUTH_COOKIE_NAMES:
            continue
        grouped.setdefault(host, {})[name] = value
    for host, pairs in grouped.items():
        cookie = '; '.join(f'{k}={pairs[k]}' for k in sorted(pairs))
        if not any(k in pairs for k in C.SESSION_COOKIE_NAMES):
            continue
        out.append({'cookie': cookie, 'source': 'desktop',
                    'name': f'Coze 桌面端 ({host})'})
    return out
