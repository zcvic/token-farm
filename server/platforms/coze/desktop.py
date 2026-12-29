"""从本机 Coze 桌面客户端（1.x，Electron）只读导入已登录的 Cookie。

安装版布局（Windows）：

    %APPDATA%\\Coze\\Network\\Cookies        Chromium Cookie 数据库（SQLite）
    %APPDATA%\\Coze\\Local State            `os_crypt.encrypted_key`（DPAPI 保护）

Cookie 是 `v10` / `v11` + AES-256-GCM，master key 由 DPAPI 保护；Chromium >= 130
的明文前 32 字节是 `sha256(host_key)` 域哈希。这些**与平台无关**的部分都在
`platforms/chromium.py`（共享读、定位、解密），这里只留 Coze 自己的事：
读哪个目录、要哪些 Cookie 名、怎么拼成 `import_account` 认识的对象。

1.1.55 起客户端主站迁到 `lite.trae.cn`，新登录会把会话写在 `.trae.cn` 域；
旧会话仍在 `.coze.cn`。两者不能混着回放（客户端自己也是二选一），所以这里
优先取带会话的 `.trae.cn` 分组，没有才回退 `.coze.cn`。

本模块**只读**，不碰客户端自己的文件；解密失败的 Cookie 跳过，不让一条坏
记录挡住整个导入。`COZE_USER_DATA_DIR` 可覆盖目录。
"""
from __future__ import annotations

import tempfile
from pathlib import Path

from .. import chromium
from . import constants as C

APP_DIR_NAME = 'Coze'
COOKIE_REL = chromium.COOKIE_REL
LEGACY_COOKIE_REL = chromium.LEGACY_COOKIE_REL
LOCAL_STATE_NAME = chromium.LOCAL_STATE_NAME

__all__ = ['user_data_dir', 'storage_paths', 'read_accounts', 'read_bundle']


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


#: 客户端可能落会话的两个域名：1.1.55 起主站 `lite.trae.cn` 用 `.trae.cn`，
#: 旧版 / 兼容回退仍是 `.coze.cn`。顺序即优先级（见 `_select_session_groups`）。
_COOKIE_DOMAINS = ('coze.cn', 'trae.cn')


def _group_rows(rows, key: bytes) -> dict[str, dict[str, str]]:
    """把 Cookie 行按 host 分组，只留鉴权名。解密失败 / 非目标域跳过。"""
    grouped: dict[str, dict[str, str]] = {}
    for host, name, encrypted, plain in rows:
        if not str(host).endswith(_COOKIE_DOMAINS):
            continue
        if name not in C.AUTH_COOKIE_NAMES:
            continue
        value = chromium.value_of(host, name, encrypted, plain, key)
        if not value:
            continue
        grouped.setdefault(host, {})[name] = value
    return grouped


def _session_groups(grouped: dict[str, dict[str, str]]
                    ) -> list[tuple[str, dict[str, str]]]:
    """只选一套会话回放：有带会话的 `.trae.cn` 就优先它，否则回退 `.coze.cn`。

    与桌面端 `getMainSiteAuthCookieSelection` 同口径：当前站（trae.cn）有
    session cookie 时绝不混入旧 Coze Cookie，避免两份不同登录态互相覆盖。
    """
    for domain in ('trae.cn', 'coze.cn'):
        picked = [
            (host, pairs) for host, pairs in grouped.items()
            if str(host).endswith(domain)
            and any(k in pairs for k in C.SESSION_COOKIE_NAMES)
        ]
        if picked:
            return picked
    return []


def _accounts_from_groups(groups: list[tuple[str, dict[str, str]]]) -> list[dict]:
    out: list[dict] = []
    for host, pairs in groups:
        cookie = '; '.join(f'{k}={pairs[k]}' for k in sorted(pairs))
        out.append({'cookie': cookie, 'source': 'desktop',
                    'name': f'Coze 桌面端 ({host})'})
    return out


def read_accounts() -> list[dict]:
    """读取本机客户端 Cookie，产出 `import_account` 认识的对象列表。

    一次返回选中域里所有带 session cookie 的分组（通常属于同一账号）。按
    host 分组，每组一个账号；`trae.cn`（lite.trae.cn）优先于旧 `coze.cn`。
    """
    base = user_data_dir()
    db_path = base / COOKIE_REL
    if not db_path.is_file():
        return []
    master = chromium.master_key(base)
    grouped = _group_rows(chromium.cookie_rows(db_path), master)
    return _accounts_from_groups(_session_groups(grouped))


def _rows_from_bytes(raw: bytes) -> list[tuple]:
    """把登录器上传的 `Cookies` 库字节写成临时文件，复用公共的查询 / 解密。"""
    with tempfile.TemporaryDirectory(prefix='coze-cookies-') as tmp:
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

    Coze 的 Cookie 库是 Chromium DPAPI + AES-256-GCM，而 DPAPI 只能在用户那台
    机器上解——所以**登录器负责把 `Local State` 里的 `os_crypt.encrypted_key`
    用 DPAPI 解开**，把 32 字节主密钥以 `master-key` 发上来；AES-GCM 解密与
    「哪些 Cookie 算登录态」仍在服务端（`chromium.value_of` /
    `C.SESSION_COOKIE_NAMES`）。
    """
    from .. import bundle as bundle_mod

    blobs = bundle_mod.read(files)
    cookie_dbs = blobs.get('Cookies') or []
    keys = [key for key in (blobs.get('master-key') or ()) if len(key) == 32]
    if not cookie_dbs:
        raise ValueError(
            '没有读到 Coze 桌面端的 Cookie 库：请先完全退出 Coze 客户端'
            '（含托盘图标）再点「从本机导入」')
    if not keys:
        raise ValueError(
            '没有拿到 Coze 桌面端的解密密钥：请确认本机已登录 Coze 桌面端，'
            '并用登录器在同一台电脑上导入')
    key = keys[0]
    grouped: dict[str, dict[str, str]] = {}
    for raw in cookie_dbs:
        for host, name, encrypted, plain in _rows_from_bytes(raw):
            if not str(host).endswith(_COOKIE_DOMAINS) or name not in C.AUTH_COOKIE_NAMES:
                continue
            value = chromium.value_of(host, name, encrypted, plain, key)
            if not value:
                continue
            pairs = grouped.setdefault(host, {})
            pairs.setdefault(name, value)
    return _accounts_from_groups(_session_groups(grouped))
