"""从本机 Coze 桌面客户端（1.x，Electron）只读导入已登录的 Cookie。

安装版布局（Windows）：

    %APPDATA%\\Coze\\Network\\Cookies        Chromium Cookie 数据库（SQLite）
    %APPDATA%\\Coze\\Local State            `os_crypt.encrypted_key`（DPAPI 保护）

Cookie 是 `v10` / `v11` + AES-256-GCM，master key 由 DPAPI 保护；Chromium >= 130
的明文前 32 字节是 `sha256(host_key)` 域哈希。这些**与平台无关**的部分都在
`platforms/chromium.py`（共享读、定位、解密），这里只留 Coze 自己的事：
读哪个目录、要哪些 Cookie 名、怎么拼成 `import_account` 认识的对象。

本模块**只读**，不碰客户端自己的文件；解密失败的 Cookie 跳过，不让一条坏
记录挡住整个导入。`COZE_USER_DATA_DIR` 可覆盖目录。
"""
from __future__ import annotations

from pathlib import Path

from .. import chromium
from . import constants as C

APP_DIR_NAME = 'Coze'
COOKIE_REL = chromium.COOKIE_REL
LOCAL_STATE_NAME = chromium.LOCAL_STATE_NAME

__all__ = ['user_data_dir', 'storage_paths', 'read_accounts']


def user_data_dir() -> Path:
    """`%APPDATA%\\Coze`（`COZE_USER_DATA_DIR` 优先）。"""
    return chromium.user_data_dir(APP_DIR_NAME, override='COZE_USER_DATA_DIR',
                                  roaming=True)


def storage_paths() -> list[dict]:
    base = user_data_dir()
    paths: list[dict] = []
    if (base / COOKIE_REL).is_file():
        paths.append({'path': base / COOKIE_REL, 'user': Path.home().name})
    if (base / LOCAL_STATE_NAME).is_file():
        paths.append({'path': base / LOCAL_STATE_NAME, 'user': ''})
    return paths


def read_accounts() -> list[dict]:
    """读取本机客户端 Cookie，产出 `import_account` 认识的对象列表。

    一次返回所有 `.coze.cn` 域 Cookie（通常属于同一账号）。按 host 分组，
    每组一个账号；只保留带 session cookie 的组。
    """
    base = user_data_dir()
    db_path = base / COOKIE_REL
    if not db_path.is_file():
        return []
    master = chromium.master_key(base)
    grouped: dict[str, dict[str, str]] = {}
    for host, name, encrypted, plain in chromium.cookie_rows(db_path):
        if not host.endswith('coze.cn'):
            continue
        value = chromium.value_of(host, name, encrypted, plain, master)
        if not value or name not in C.AUTH_COOKIE_NAMES:
            continue
        grouped.setdefault(host, {})[name] = value
    out: list[dict] = []
    for host, pairs in grouped.items():
        if not any(k in pairs for k in C.SESSION_COOKIE_NAMES):
            continue
        cookie = '; '.join(f'{k}={pairs[k]}' for k in sorted(pairs))
        out.append({'cookie': cookie, 'source': 'desktop',
                    'name': f'Coze 桌面端 ({host})'})
    return out
