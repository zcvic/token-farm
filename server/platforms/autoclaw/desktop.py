"""从本机 AutoClaw 桌面端只读导入已登录的账号凭据。

AutoClaw 2.x 把每个账号的凭据写成 Electron safeStorage 加密的信封：

    %APPDATA%\\AutoClaw-official\\accounts\\<hash>\\account-credentials.enc
    %APPDATA%\\AutoClaw-official\\Local State

`.enc` 是 `v10` + AES-256-GCM（与 Chromium Cookie 同一套），明文前 12 字节
是 nonce，之后是密文 + tag；master key 在同目录 `Local State` 的
`os_crypt.encrypted_key`（DPAPI 保护）。解密后是 JSON：
`{accessToken, refreshToken, tokenType, updatedAt, …}`（token 带 `Bearer ` 前缀）。

本模块**只读**。`AUTOCLAW_USER_DATA_DIR` 可覆盖 `%APPDATA%\\AutoClaw-official`。
"""
from __future__ import annotations

import json
from pathlib import Path

from .. import chromium
from .. import _os_crypt
from . import protocol as P
from . import store as store_mod

APP_DIR_NAME = 'AutoClaw-official'
LOCAL_STATE_NAME = chromium.LOCAL_STATE_NAME
CREDENTIALS_FILE = 'account-credentials.enc'
PROFILE_FILE = 'account-profile.json'

__all__ = ['user_data_dir', 'accounts_dir', 'storage_paths', 'read_accounts',
           'read_bundle']


def user_data_dir() -> Path:
    """`%APPDATA%\\AutoClaw-official`（`AUTOCLAW_USER_DATA_DIR` 优先）。"""
    return chromium.user_data_dir(APP_DIR_NAME, override='AUTOCLAW_USER_DATA_DIR',
                                  roaming=True)


def accounts_dir(base: Path | None = None) -> Path:
    return (base or user_data_dir()) / 'accounts'


def storage_paths() -> list[dict]:
    base = user_data_dir()
    paths: list[dict] = []
    acct = accounts_dir(base)
    if acct.is_dir():
        try:
            children = sorted(acct.iterdir())
        except OSError:
            children = []
        for child in children:
            enc = child / CREDENTIALS_FILE
            if enc.is_file():
                paths.append({'path': str(enc), 'user': child.name})
    state = base / LOCAL_STATE_NAME
    if state.is_file():
        paths.append({'path': str(state), 'user': ''})
    return paths


def _decrypt(blob: bytes, key: bytes) -> dict | None:
    """解一份 `v10` 信封 → JSON 字典；失败返回 None。"""
    if blob[:3] != b'v10' or len(blob) <= 15:
        return None
    try:
        plain = _os_crypt.aes_gcm_decrypt(key, blob[3:15], blob[15:])
    except Exception:  # noqa: BLE001 —— 一份坏信封不该挡住其它账号
        return None
    try:
        obj = json.loads(plain.decode('utf-8', 'replace'))
    except (UnicodeDecodeError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def _account_of(data: dict, profile: dict | None = None) -> dict | None:
    access = str(data.get('accessToken') or '').strip()
    refresh = str(data.get('refreshToken') or '').strip()
    if not access and not refresh:
        return None
    realm = P.normalize_realm(P.realm_hint(access or refresh))
    phone = ''
    if isinstance(profile, dict):
        prof = profile.get('profile') if isinstance(profile.get('profile'), dict) \
            else profile
        phone = str(prof.get('phone') or '').strip()
    return {
        'accessToken': access,
        'refreshToken': refresh,
        'realm': realm,
        'phone': phone,
        'source': 'desktop',
        'name': 'AutoClaw 桌面端',
    }


def read_accounts() -> list[dict]:
    """本机所有已登录账号（按账号目录逐一解密）。"""
    base = user_data_dir()
    key = chromium.master_key(base)
    if key is None:
        return []
    out: list[dict] = []
    acct = accounts_dir(base)
    if not acct.is_dir():
        return out
    try:
        children = sorted(acct.iterdir())
    except OSError:
        children = []
    for child in children:
        enc = child / CREDENTIALS_FILE
        if not enc.is_file():
            continue
        try:
            data = _decrypt(enc.read_bytes(), key)
        except OSError:
            continue
        if data is None:
            continue
        profile = None
        prof_path = child / PROFILE_FILE
        if prof_path.is_file():
            try:
                profile = json.loads(prof_path.read_text(
                    encoding='utf-8', errors='replace'))
            except (OSError, ValueError):
                profile = None
        account = _account_of(data, profile)
        if account is not None:
            out.append(account)
    return out


def read_bundle(files: object) -> list[dict]:
    """登录器「从本机导入」：解客户端上传的 `.enc` + DPAPI 主密钥 + 明文 profile。

    与 `read_accounts` 的区别只在**文件从哪来**：那条路径读的是 token-farm
    所在机器，这里读的是用户电脑（经登录器上传）。AutoClaw 的凭据信封是
    DPAPI + AES-256-GCM，DPAPI 只能在用户那台机器上解——所以**登录器负责把
    `Local State` 里的 `os_crypt.encrypted_key` 用 DPAPI 解开**，把 32 字节
    主密钥以 `master-key` 发上来；AES-GCM 解密与字段提取仍在服务端。
    同目录的 `account-profile.json`（明文）一起上传，用来补手机号。
    """
    from .. import bundle as bundle_mod

    blobs = bundle_mod.read(files)
    enc_blobs = blobs.get(CREDENTIALS_FILE) or []
    profile_blobs = blobs.get(PROFILE_FILE) or []
    keys = [key for key in (blobs.get('master-key') or ()) if len(key) == 32]
    if not enc_blobs:
        raise ValueError(
            '没有读到 AutoClaw 桌面端的账号凭据：请先完全退出 AutoClaw 客户端'
            '（含托盘图标）再点「从本机导入」')
    if not keys:
        raise ValueError(
            '没有拿到 AutoClaw 桌面端的解密密钥：请确认本机已登录 AutoClaw 桌面端，'
            '并用登录器在同一台电脑上导入')
    key = keys[0]
    profiles: dict = {}
    for raw in profile_blobs:
        try:
            obj = json.loads(raw.decode('utf-8', 'replace'))
        except (UnicodeDecodeError, ValueError):
            continue
        if isinstance(obj, dict):
            prof = obj.get('profile') if isinstance(obj.get('profile'), dict) \
                else obj
            profiles[str(prof.get('accountId') or '')] = obj
    out: list[dict] = []
    for raw in enc_blobs:
        data = _decrypt(raw, key)
        if data is None:
            continue
        user_id = store_mod.jwt_uid(
            str(data.get('accessToken') or '') or str(data.get('refreshToken') or ''))
        account = _account_of(data, profiles.get(user_id))
        if account is not None:
            out.append(account)
    return out
