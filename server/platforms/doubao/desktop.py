"""从本机豆包桌面客户端（DoubaoWork）只读导入已登录的 Cookie。

安装版布局（Windows）：

    %LOCALAPPDATA%\\DoubaoWork\\User Data\\Default\\Network\\Cookies
    %LOCALAPPDATA%\\DoubaoWork\\User Data\\Local State

Cookie 全在 `.doubao.com`（`sessionid` / `sid_tt` / `ttwid` / `s_v_web_id` /
`odin_tt` / `passport_csrf_token` …），是 `v10` + AES-256-GCM，master key 由
DPAPI 保护。这些**与平台无关**的部分都在 `platforms/chromium.py`；这里只留
豆包自己的事：读哪个目录、认哪些 Cookie 名、拼成 `import_account` 认识的对象。

与网页 Cookie 的区别（很重要）：桌面客户端的会话在 Passport 里回
`app_id=1044603`，是**桌面会话**——可以自动签到，查询参数也按桌面端下发。
所以这里落 `localAppId=DESKTOP_AID`，不能套网页登录那条 497858。

本模块**只读**。⚠️ 客户端运行期间会以**独占**方式持有 `Cookies` 库，这时
`CreateFileW` 也会失败（2026-12-21 实测 `ERROR_SHARING_VIOLATION`），所以导入前
要**完全退出豆包客户端**（含托盘图标）。`read_accounts()` 读不到库时把
`chromium.read_error()` 的说明带出来，面板据此提示「先退出客户端」，而不是让
用户以为「没登录」。`DOUBAO_USER_DATA_DIR` 可覆盖目录。
"""
from __future__ import annotations

import tempfile
from pathlib import Path

from .. import chromium
from . import constants as C

APP_DIR_NAME = 'DoubaoWork'
USER_DATA_DIR_NAME = 'User Data'
COOKIE_REL = chromium.COOKIE_REL
LEGACY_COOKIE_REL = chromium.LEGACY_COOKIE_REL
LOCAL_STATE_NAME = chromium.LOCAL_STATE_NAME

# 主域（含子域匹配，见 `_host_matches`）。豆包的 Cookie 落在 `.doubao.com`
# 与 `www.doubao.com`，两者都要。
COOKIE_DOMAIN = 'doubao.com'
# 这些字段有就说明是登录态；`sessionid` 是稳定标识，其余用来拼整段 Cookie。
# 与 `constants.SESSION_FIELDS` 同一口径（手工粘贴 / 网页登录也用它）——
# `ttwid` / `s_v_web_id` 是设备指纹，未登录也会有值，不能当「已登录」。
LOGIN_COOKIE_NAMES = C.SESSION_FIELDS

__all__ = ['user_data_dir', 'profile_dirs', 'storage_paths', 'read_accounts',
           'read_bundle']


def user_data_dir() -> Path:
    """`%LOCALAPPDATA%\\DoubaoWork\\User Data`（`DOUBAO_USER_DATA_DIR` 优先）。"""
    return chromium.user_data_dir(APP_DIR_NAME, USER_DATA_DIR_NAME,
                                  override='DOUBAO_USER_DATA_DIR')


def profile_dirs(base: Path | None = None) -> list[Path]:
    return chromium.profile_dirs(base or user_data_dir())


def storage_paths() -> list[dict]:
    """导入来源（面板的「来源」列表用）；路径仅用于展示，不回传明文。"""
    base = user_data_dir()
    paths: list[dict] = []
    for profile in profile_dirs(base):
        paths.append({'path': str(profile / COOKIE_REL),
                      'user': profile.name})
        state = base / LOCAL_STATE_NAME
        if state.is_file():
            paths.append({'path': str(state), 'user': ''})
    return paths


def _host_matches(host: object) -> bool:
    """`doubao.com` 及其子域；`evil-doubao.com` 这类不算。"""
    text = str(host or '').strip().lower().lstrip('.')
    return text == COOKIE_DOMAIN or text.endswith('.' + COOKIE_DOMAIN)


def read_accounts() -> tuple[list[dict], str]:
    """读取本机客户端 Cookie，产出 `(账号列表, 读不了的原因)`。

    同一份登录态会散落在 `.doubao.com` 与 `www.doubao.com` 两个 host 下，
    这里**合并成一个账号**（按登录态字段去重，不按 host 分组）：桌面端只有
    一个登录态，按 host 分组会把同一账号导成两条。

    只保留带会话字段的组；`ttwid` / `s_v_web_id` 这类设备指纹不算登录态
    （未登录也有值），否则会把「打开过客户端但没登录」的机器也导进来。

    第二个返回值区分**两种空**：`''` = 读到了但没有登录态（提示去登录）；
    非空 = 库被客户端锁住 / 读失败（提示先退出客户端）。两者在面板上是完全
    不同的动作，不能都报成「没有账号」。
    """
    base = user_data_dir()
    profiles = profile_dirs(base)
    if not profiles:
        return [], ''
    key = chromium.master_key(base)
    merged: dict[str, str] = {}
    read_errors: list[str] = []
    for profile in profiles:
        db = chromium.cookie_db(profile)
        if db is None:
            continue
        error = chromium.read_error(db)
        if error:
            read_errors.append(error)
            continue
        for host, name, encrypted, plain in chromium.cookie_rows(db):
            if not _host_matches(host) or name in merged:
                continue
            value = chromium.value_of(host, name, encrypted, plain, key)
            if value:
                merged[name] = value
        # 找到一份完整登录态就不再翻后面的 profile：桌面端多 profile 属于
        # 不同 Windows 用户目录，同一进程里极少同时存在。
        if any(merged.get(n) for n in LOGIN_COOKIE_NAMES):
            break
    if not any(merged.get(n) for n in LOGIN_COOKIE_NAMES):
        # 一个都读不到时把「锁住了」的原因带出去；部分读到就按正常流程走。
        return [], (read_errors[0] if read_errors and not merged else '')
    cookie = '; '.join(f'{k}={merged[k]}' for k in sorted(merged))
    return [{
        'cookie': cookie,
        'source': 'desktop',
        # 桌面会话的 Passport `app_id`；决定能否自动签到（见 store.session_kind）。
        'localAppId': C.DEFAULT_LOCAL_APP_ID,
        'name': '豆包桌面端',
    }], ''


def _rows_from_bytes(raw: bytes) -> list[tuple]:
    """把登录器上传的 `Cookies` 库字节写成临时文件，复用公共的查询 / 解密。"""
    with tempfile.TemporaryDirectory(prefix='doubao-cookies-') as tmp:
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

    为什么需要 `master-key`：Chromium 的 Cookie 库是 DPAPI + AES-256-GCM，而
    DPAPI 只能在用户那台机器、那个用户下解。所以**登录器负责把 `Local State`
    里的 `os_crypt.encrypted_key` 用 DPAPI 解开**，把 32 字节主密钥以
    `master-key` 发上来；AES-GCM 解密与「哪些 Cookie 算登录态」仍在服务端
    （`chromium.value_of` / `LOGIN_COOKIE_NAMES`）。这样换机器（服务端在远端）
    也能导入，客户端只需要多做一个机器绑定的 DPAPI 动作——与浏览器自己解密
    Cookie 是同一类取舍。
    """
    from .. import bundle as bundle_mod

    blobs = bundle_mod.read(files)
    cookie_dbs = blobs.get('Cookies') or []
    keys = [key for key in (blobs.get('master-key') or ()) if len(key) == 32]
    if not cookie_dbs:
        raise ValueError(
            '没有读到豆包桌面端的 Cookie 库：请先完全退出豆包客户端'
            '（含托盘图标）再点「从本机导入」')
    if not keys:
        raise ValueError(
            '没有拿到豆包桌面端的解密密钥：请确认本机已登录豆包桌面端，'
            '并用登录器在同一台电脑上导入')
    key = keys[0]
    merged: dict[str, str] = {}
    for raw in cookie_dbs:
        for host, name, encrypted, plain in _rows_from_bytes(raw):
            if not _host_matches(host) or name in merged:
                continue
            value = chromium.value_of(host, name, encrypted, plain, key)
            if value:
                merged[name] = value
        if any(merged.get(n) for n in LOGIN_COOKIE_NAMES):
            break
    if not any(merged.get(n) for n in LOGIN_COOKIE_NAMES):
        return []
    cookie = '; '.join(f'{k}={merged[k]}' for k in sorted(merged))
    return [{
        'cookie': cookie,
        'source': 'desktop',
        'localAppId': C.DEFAULT_LOCAL_APP_ID,
        'name': '豆包桌面端',
    }]
