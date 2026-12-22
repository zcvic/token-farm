"""从本机 Tabbit 浏览器客户端只读导入已登录的 Cookie。

安装版布局（Windows）：

    %LOCALAPPDATA%\\Tabbit Browser\\User Data\\Default\\Network\\Cookies
    %LOCALAPPDATA%\\Tabbit Browser\\User Data\\Local State

Cookie 是 `v10` + AES-256-GCM，master key 由 DPAPI 保护；Chromium >= 130 的
明文前 32 字节是域哈希。这些**与平台无关**的部分都在 `platforms/chromium.py`，
这里只留 Tabbit 自己的事：读哪个目录、要哪些域与 Cookie 名。

本模块**只读**，扫盘全程不修改客户端文件；客户端开着时先尝试共享读，若 Cookie
库被独占则需先退出客户端。
`TABBIT_USER_DATA_DIR` 可覆盖 User Data 目录（测试 / 非标准安装用）。
"""
from __future__ import annotations

import tempfile
from pathlib import Path

from .. import chromium
from . import constants as C

APP_DIR_NAME = 'Tabbit Browser'
USER_DATA_DIR_NAME = 'User Data'
COOKIE_REL = chromium.COOKIE_REL
LEGACY_COOKIE_REL = chromium.LEGACY_COOKIE_REL
LOCAL_STATE_NAME = chromium.LOCAL_STATE_NAME

# 只有 web.* 两个主域的 Cookie 是 API 用的；skills.* 是子产品的，忽略。
SITE_HOSTS = {
    'web.tabbit.com': C.SITES[0],
    'web.tabbit.ai': C.SITES[1],
}
TOKEN_COOKIE_NAMES = ('token', '_token')
SESSION_COOKIE_NAMES = ('next-auth.session-token',
                        '__Secure-next-auth.session-token')
UID_COOKIE_NAMES = ('user_id', 'userId', 'uid')

__all__ = ['user_data_dir', 'profile_dirs', 'storage_paths', 'read_accounts',
           'read_bundle']


def user_data_dir() -> Path:
    """`%LOCALAPPDATA%\\Tabbit Browser\\User Data`（`TABBIT_USER_DATA_DIR` 优先）。"""
    return chromium.user_data_dir(APP_DIR_NAME, USER_DATA_DIR_NAME,
                                  override='TABBIT_USER_DATA_DIR')


def profile_dirs(base: Path | None = None) -> list[Path]:
    return chromium.profile_dirs(base or user_data_dir())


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


def read_accounts() -> list[dict]:
    """读取本机客户端 Cookie，产出 `import_account` 认识的对象列表。

    按 host 分组，每个主域最多一个账号：优先 `token`（JWT），否则退回
    `next-auth.session-token`（整段回放）；只保留带登录 cookie 的组。
    """
    base = user_data_dir()
    key = chromium.master_key(base)
    out: list[dict] = []
    for profile in profile_dirs(base):
        rows = chromium.cookie_rows(profile / COOKIE_REL)
        grouped: dict[str, dict[str, str]] = {}
        for host, name, encrypted, plain in rows:
            if host not in SITE_HOSTS:
                continue
            value = chromium.value_of(host, name, encrypted, plain, key)
            if value:
                grouped.setdefault(host, {})[name] = value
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


def _rows_from_bytes(raw: bytes) -> list[tuple]:
    """把登录器上传的 `Cookies` 库字节写成临时文件，复用公共的查询 / 解密。"""
    with tempfile.TemporaryDirectory(prefix='tabbit-cookies-') as tmp:
        path = Path(tmp) / 'Cookies'
        try:
            path.write_bytes(raw)
        except OSError:
            return []
        return chromium.cookie_rows(path)


def read_bundle(files: object) -> list[dict]:
    """登录器「从本机导入」：解客户端上传的 Cookie 库 + DPAPI 解出的主密钥。

    与 `read_accounts` 的区别只在**文件从哪来**：那条路径读的是 token-farm
    所在机器，这里读的是用户电脑（经登录器上传）。

    Tabbit 浏览器的 Cookie 库是 Chromium DPAPI + AES-256-GCM，DPAPI 只能在用户
    那台机器上解——所以**登录器负责把 `Local State` 里的
    `os_crypt.encrypted_key` 用 DPAPI 解开**，把 32 字节主密钥以 `master-key`
    发上来；AES-GCM 解密与「哪些 Cookie 算登录态」仍在服务端（`SITE_HOSTS` /
    `TOKEN_COOKIE_NAMES`）。
    """
    from .. import bundle as bundle_mod

    blobs = bundle_mod.read(files)
    cookie_dbs = blobs.get('Cookies') or []
    keys = [key for key in (blobs.get('master-key') or ()) if len(key) == 32]
    if not cookie_dbs:
        raise ValueError(
            '没有读到 Tabbit 浏览器的 Cookie 库：请先完全退出 Tabbit 浏览器'
            '（含托盘图标）再点「从本机导入」')
    if not keys:
        raise ValueError(
            '没有拿到 Tabbit 浏览器的解密密钥：请确认本机已在 Tabbit 浏览器'
            '登录，并用登录器在同一台电脑上导入')
    key = keys[0]
    grouped: dict[str, dict[str, str]] = {}
    for raw in cookie_dbs:
        for host, name, encrypted, plain in _rows_from_bytes(raw):
            if host not in SITE_HOSTS:
                continue
            value = chromium.value_of(host, name, encrypted, plain, key)
            if not value:
                continue
            grouped.setdefault(host, {}).setdefault(name, value)
    out: list[dict] = []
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
