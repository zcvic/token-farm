"""从本机豆包桌面客户端（DoubaoWork）只读导入已登录的 Cookie。

安装版布局（Windows，2026-12-22 按 DoubaoWork 2.42.5 实测）：

    %LOCALAPPDATA%\\DoubaoWork\\User Data\\Default\\Network\\Cookies
    %LOCALAPPDATA%\\DoubaoWork\\User Data\\Profile 2\\Network\\Cookies
    %LOCALAPPDATA%\\DoubaoWork\\User Data\\aha\\users\\<hash>\\
        profile_explorer\\Network\\Cookies
    %LOCALAPPDATA%\\DoubaoWork\\User Data\\aha\\users\\<hash>\\
        profile_ai_explorer\\Network\\Cookies
    %LOCALAPPDATA%\\DoubaoWork\\User Data\\Local State

2.42.x 起客户端把当前主账号放在 `Profile *`，内嵌 WebView（侧边栏 / AI
Explorer）另存在 `aha/users/<hash>/profile_*` 下；`Default` 往往只是旧版的
「工作」账号、登录态可能早已失效。所以不能只读 `Default`，更不能按固定顺序
遇到第一份带 `sessionid` 的库就停——那样导进来的正是一条过期会话（表现为
「导入成功但第一次请求就 401 / 登录已失效」）。本模块会收齐所有 profile 的
候选登录态，由适配器联网校验后只保留真正可用的账号。

Cookie 全在 `.doubao.com`（`sessionid` / `sid_tt` / `ttwid` / `s_v_web_id` /
`odin_tt` / `passport_csrf_token` …），是 `v10` + AES-256-GCM，master key 由
DPAPI 保护。这些**与平台无关**的部分都在 `platforms/chromium.py`；这里只留
豆包自己的事：读哪个目录、认哪些 Cookie 名、拼成 `import_account` 认识的对象。

与网页 Cookie 的区别（很重要）：桌面客户端的会话在 Passport 里回
`app_id=1044603`，是**桌面会话**——可以自动签到，查询参数也按桌面端下发。
所以这里落 `localAppId=DESKTOP_AID`，不能套网页登录那条 497858。

本模块**只读**。⚠️ 客户端运行期间会以**独占**方式持有当前主 profile 的
`Cookies` 库（如 `Profile 2`），这时 `CreateFileW` 也会失败（2026-12-21 实测
`ERROR_SHARING_VIOLATION`）；`aha/users/.../profile_*` 通常仍可读。读不到的主
profile 会被跳过，读到的候选由适配器联网校验；`read_accounts()` 读不到任何库时
把 `chromium.read_error()` 的说明带出来，面板据此提示「先退出客户端」，而不是
让用户以为「没登录」。`DOUBAO_USER_DATA_DIR` 可覆盖目录。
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

# 新版客户端（2.42.x）把内嵌浏览器 profile 放在 `aha/users/<hash>/profile_*`
# 下（实测出现过 `profile_explorer` / `profile_ai_explorer`）。这些 profile 与
# `Default` / `Profile *` 一样是标准 Chromium profile 布局，Cookie 库都在
# `Network/Cookies`。
EXTRA_PROFILE_GLOBS = ('aha/users/*/profile_*',)

__all__ = ['user_data_dir', 'profile_dirs', 'storage_paths', 'read_accounts',
           'read_bundle']


def user_data_dir() -> Path:
    """`%LOCALAPPDATA%\\DoubaoWork\\User Data`（`DOUBAO_USER_DATA_DIR` 优先）。"""
    return chromium.user_data_dir(APP_DIR_NAME, USER_DATA_DIR_NAME,
                                  override='DOUBAO_USER_DATA_DIR')


def profile_dirs(base: Path | None = None) -> list[Path]:
    """所有含 Cookie 库的 profile：`Default` / `Profile *` + `aha/users/...`。"""
    root = base or user_data_dir()
    dirs = list(chromium.profile_dirs(root))
    for pattern in EXTRA_PROFILE_GLOBS:
        try:
            candidates = sorted(root.glob(pattern))
        except OSError:
            candidates = []
        for profile in candidates:
            try:
                if (profile.is_dir()
                        and chromium.cookie_db(profile) is not None
                        and profile not in dirs):
                    dirs.append(profile)
            except OSError:
                continue
    return dirs


def _profile_db_mtime(profile: Path) -> float:
    try:
        db = chromium.cookie_db(profile)
        return float(db.stat().st_mtime) if db is not None else 0.0
    except OSError:
        return 0.0


def _ordered_profile_dbs(profiles: list[Path]) -> list[tuple[Path, Path]]:
    """按 Cookie 库修改时间从新到旧排序；读不到 mtime 时保持原顺序。

    客户端运行期间当前主 profile（如 `Profile 2`）可能被独占读不了，
    最新且可读的往往是 `aha/users/.../profile_explorer`。按时间倒序能先看
    活跃 profile，避开 `Default` 里遗留的旧登录态。
    """
    scored: list[tuple[float, int, Path, Path]] = []
    for index, profile in enumerate(profiles):
        try:
            db = chromium.cookie_db(profile)
        except OSError:
            db = None
        if db is None:
            continue
        scored.append((_profile_db_mtime(profile), index, profile, db))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [(profile, db) for _, _, profile, db in scored]


def storage_paths() -> list[dict]:
    """导入来源（面板的「来源」列表用）；路径仅用于展示，不回传明文。"""
    base = user_data_dir()
    paths: list[dict] = []
    for profile in profile_dirs(base):
        try:
            label = profile.relative_to(base).as_posix()
        except ValueError:
            label = profile.name
        paths.append({'path': str(profile / COOKIE_REL), 'user': label})
    state = base / LOCAL_STATE_NAME
    if state.is_file():
        paths.append({'path': str(state), 'user': ''})
    return paths


def _host_matches(host: object) -> bool:
    """`doubao.com` 及其子域；`evil-doubao.com` 这类不算。"""
    text = str(host or '').strip().lower().lstrip('.')
    return text == COOKIE_DOMAIN or text.endswith('.' + COOKIE_DOMAIN)


def _header_safe(value: object) -> str:
    """只接受能安全放进 `Cookie:` 请求头的可见 ASCII 值。

    上游 Cookie 库偶尔混入二进制 / 非 ASCII 值（实测 `locale` 解密后是乱码）；
    带进 httpx 请求头会直接 `UnicodeEncodeError`，整条账号废掉。跳过坏值比
    让整份 Cookie 不可用更稳——登录态字段本身都是普通 ASCII。
    """
    text = str(value or '')
    if not text:
        return ''
    if any(ord(ch) < 0x20 or ord(ch) > 0x7e for ch in text):
        return ''
    return text


def _merge_rows(rows: list[tuple], key: bytes | None) -> dict[str, str]:
    """把一个 Cookie 库里的豆包域记录解成 `{名字: 值}`（同名先到先得）。"""
    merged: dict[str, str] = {}
    for host, name, encrypted, plain in rows:
        if not _host_matches(host):
            continue
        clean_name = _header_safe(name).strip()
        if not clean_name or clean_name in merged:
            continue
        value = _header_safe(chromium.value_of(
            host, clean_name, encrypted, plain, key))
        if value:
            merged[clean_name] = value
    return merged


def _has_login(merged: dict[str, str]) -> bool:
    return any(merged.get(name) for name in LOGIN_COOKIE_NAMES)


def _entry_from_merged(merged: dict[str, str]) -> dict | None:
    if not _has_login(merged):
        return None
    cookie = '; '.join(f'{k}={merged[k]}' for k in sorted(merged))
    return {
        'cookie': cookie,
        'source': 'desktop',
        # 桌面会话的 Passport `app_id`；决定能否自动签到（见 store.session_kind）。
        'localAppId': C.DEFAULT_LOCAL_APP_ID,
        'name': '豆包桌面端',
    }


def _session_signature(merged: dict[str, str]) -> tuple:
    """同一份登录态的指纹：用于跨 profile 去重。"""
    return tuple((name, merged.get(name) or '')
                 for name in LOGIN_COOKIE_NAMES if merged.get(name))


def read_accounts() -> tuple[list[dict], str]:
    """读取本机客户端 Cookie，产出 `(候选账号列表, 读不了的原因)`。

    收齐**所有**带登录态的 profile（按 Cookie 库修改时间从新到旧、按登录态
    字段去重），而不是遇到第一份就返回：新版客户端里 `Default` 可能残留早已
    失效的旧账号，活跃账号在 `Profile *` 或 `aha/users/.../profile_*` 下，
    而哪个还能用只有联网校验才知道。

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
    read_errors: list[str] = []
    entries: list[dict] = []
    seen: set[tuple] = set()
    for _profile, db in _ordered_profile_dbs(profiles):
        error = chromium.read_error(db)
        if error:
            read_errors.append(error)
            continue
        merged = _merge_rows(chromium.cookie_rows(db), key)
        entry = _entry_from_merged(merged)
        if entry is None:
            continue
        signature = _session_signature(merged)
        if signature in seen:
            continue
        seen.add(signature)
        entries.append(entry)
    if entries:
        return entries, ''
    return [], (read_errors[0] if read_errors else '')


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

    返回**所有**带登录态的 profile 候选（按上传顺序、按登录态字段去重），
    不再遇到第一份就停：新版客户端的 `Default` 往往残留旧账号的过期会话，
    而有效登录态在 `Profile *` / `aha/users/.../profile_*` 里。离线只做解密
    与形态筛选，真正「哪份还能用」由 `adapter.import_local_bundle` 联网校验。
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
    entries: list[dict] = []
    seen: set[tuple] = set()
    for raw in cookie_dbs:
        merged = _merge_rows(_rows_from_bytes(raw), key)
        entry = _entry_from_merged(merged)
        if entry is None:
            continue
        signature = _session_signature(merged)
        if signature in seen:
            continue
        seen.add(signature)
        entries.append(entry)
    return entries
