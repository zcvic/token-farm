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

解密（v10 / v11 + AES-256-GCM、DPAPI master key、域哈希前缀）与共享读都在
`platforms/chromium.py`；这里只留 Discovery 自己的事：扫哪些浏览器、认哪个域
和 Cookie 名、按 `creation_utc` 挑最新的一份。

本模块**只读**，不修改浏览器自己的文件。`DISCOVERY_BROWSER_DATA_DIR` 可覆盖
User Data 目录（测试 / 非标准安装用）。
"""
from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import unquote

from .. import chromium
from . import constants as C

__all__ = ['available', 'user_data_dirs', 'profile_dirs', 'read_tokens']

# 浏览器名 → User Data 目录相对 `%LOCALAPPDATA%` 的路径。
_BROWSER_DIRS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ('Chrome', ('Google', 'Chrome', 'User Data')),
    ('Edge', ('Microsoft', 'Edge', 'User Data')),
    ('Brave', ('BraveSoftware', 'Brave-Browser', 'User Data')),
    ('Chromium', ('Chromium', 'User Data')),
)
_COOKIE_REL = chromium.COOKIE_REL
_LOCAL_STATE = chromium.LOCAL_STATE_NAME


def user_data_dirs() -> list[tuple[str, Path]]:
    """本机可用的浏览器 User Data 目录 `[(浏览器名, 路径)]`。"""
    override = str(os.environ.get('DISCOVERY_BROWSER_DATA_DIR') or '').strip()
    if override:
        path = Path(override).expanduser()
        return [('自定义', path)] if path.is_dir() else []
    local = chromium.appdata_dir()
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


def profile_dirs(base: Path) -> list[Path]:
    """`Default` 与 `Profile *` 下确实有 Cookie 库的目录。"""
    return chromium.profile_dirs(base)


def _host_matches(host: object) -> bool:
    """精确匹配控制台域及其子域，避免放过 `evilintern-ai.org.cn`。"""
    text = str(host or '').strip().lower().lstrip('.')
    domain = C.CONSOLE_COOKIE_DOMAIN
    return text == domain or text.endswith('.' + domain)


def read_tokens() -> list[dict]:
    """读取本机浏览器里的 Discovery 控制台会话，最新的在前。

    返回 `[{token, browser, profile, host, created}]`；同一枚 token 只保留
    最新的一条。读不到任何登录态时返回空列表（由调用方提示粘贴兜底）。
    """
    found: dict[str, dict] = {}
    for browser, base in user_data_dirs():
        master = chromium.master_key(base)
        for profile in profile_dirs(base):
            db = chromium.cookie_db(profile)
            if db is None:
                continue
            rows = chromium.cookie_rows(
                db, 'host_key, name, encrypted_value, value, creation_utc')
            for host, name, encrypted, plain, created in rows:
                if name != C.CONSOLE_COOKIE_NAME or not _host_matches(host):
                    continue
                value = chromium.value_of(host, name, encrypted, plain, master)
                value = str(value or '').strip()
                if not value:
                    continue
                # 控制台可能把值写成 URL 编码（js-cookie 的默认行为）。
                if '%' in value:
                    try:
                        value = unquote(value)
                    except ValueError:
                        pass
                try:
                    stamp = int(created or 0)
                except (TypeError, ValueError):
                    stamp = 0
                old = found.get(value)
                if old is None or stamp > int(old.get('created') or 0):
                    found[value] = {
                        'token': value,
                        'browser': browser,
                        'profile': profile.name,
                        'host': host.lstrip('.'),
                        'created': stamp,
                    }
    return sorted(found.values(),
                  key=lambda item: int(item.get('created') or 0),
                  reverse=True)
