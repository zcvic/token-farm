"""WorkBuddy 桌面端本机登录态的只读解析（「从本机导入」用）。

## 登录文件在哪

官方 WorkBuddy / WorkBuddy AI 桌面端把登录态写在：

  · 国内版：`%LOCALAPPDATA%\\CodeBuddyExtension\\Data\\Public\\auth\\workbuddy-desktop.info`
  · 国际版：`%LOCALAPPDATA%\\CodeBuddyExtension\\Data\\Public\\auth\\workbuddy-desktop-ai.info`

新版客户端（实测 5.13.2 / 5.14.2）还会写 `~/.workbuddy/auth/workbuddy-desktop.info`（国际版
对应 `~/.workbuddy-ai/auth/workbuddy-desktop-ai.info`）。同一个 uid 可能在两处各有一份
新旧不同的凭证，`read_bundle` 按 `lastRefreshTime` / `expiresAt` 取最新的一份。

文件是 JSON：`auth` 是当前登录账号的 token，`account` 是账号资料，`accounts` /
`allAccounts` 只是账号列表元数据（不含 token）。桌面端同时只保留当前账号的凭证，
所以一个版本最多导入一个账号（国内版 + 国际版同时登录就是两个）。

## `$wbEncrypted` 字段信封

桌面端 5.6.0+ 把 `accessToken` / `refreshToken` / `nickname` / `phoneNumber` 换成：

    {"$wbEncrypted": 1, "envelope": "<base64(JSON{suite,keyId,nonce,authTag,ciphertext})>"}

字段密钥不落盘：它是从客户端构建期密钥 `atRestSecretKey` 派生的
（`key = sha256(utf8(atRestSecretKey))`，`keyId = sha256(key).hex[:16]`），
AES-256-GCM 的 AAD 是固定的 `WB-AAD\\0` 前缀 + framing/keyId 长度前缀结构。
客户端只能通过**运行已安装的官方客户端二进制**（Electron 的 node 模式）向它的
原生绑定 `electron_browser_workbuddy_storage.loggerGet()` 要这份密钥载荷；登录器
按 manifest 的 `exe_key` 在本机跑一次客户端、把 stdout 作为 `workbuddy-atrest-key.json`
发上来，真正的解密仍只在这里做。

只读：本模块不写回桌面端文件，也不改客户端登录态；导入后的账号落到上游
`workbuddy2api` 的 `auths/` 目录（`adapter.import_account`）。
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
from typing import NamedTuple

from .. import bundle
from ...services.realm import resolve_realm

#: 登录器跑官方客户端拿到的密钥载荷（stdout）上传时用的文件名。
KEY_FILE = 'workbuddy-atrest-key.json'
#: 国内版 / 国际版登录文件名。
INFO_FILE_CN = 'workbuddy-desktop.info'
INFO_FILE_AI = 'workbuddy-desktop-ai.info'
INFO_FILES = (INFO_FILE_CN, INFO_FILE_AI)

#: 信封 AAD 的固定前缀与 framing 编号（与客户端 `buildAuthenticatedContextAad` 同口径）。
_AAD_DOMAIN = b'WB-AAD\0'
_FORMAT_FIELD = 'WBEV1'
_SCHEME_SYMMETRIC = 'sym-v1'
_FRAMING_FIELD = 2

#: 让登录器运行哪个原生绑定取密钥（见模块头）。
KEY_BINDING = 'electron_browser_workbuddy_storage'

#: 官方客户端的可执行文件候选（`*` 由登录器按本机通配符展开）。
#: 国内版真实主程序是 `versions/<ver>/WorkBuddy-app.exe`（外层 `WorkBuddy.exe`
#: 是启动器，拿不到密钥）；国际版按产品名给出对应候选，找不到时自然跳过。
_EXE_PATHS = (
    'C:/Program Files/WorkBuddy/versions/*/WorkBuddy-app.exe',
    'D:/Program Files/WorkBuddy/versions/*/WorkBuddy-app.exe',
    '%ProgramFiles%/WorkBuddy/versions/*/WorkBuddy-app.exe',
    '%ProgramW6432%/WorkBuddy/versions/*/WorkBuddy-app.exe',
    '%LOCALAPPDATA%/Programs/WorkBuddy/versions/*/WorkBuddy-app.exe',
    '%LOCALAPPDATA%/WorkBuddy/versions/*/WorkBuddy-app.exe',
    'C:/Program Files/WorkBuddyAI/versions/*/WorkBuddyAI-app.exe',
    'D:/Program Files/WorkBuddyAI/versions/*/WorkBuddyAI-app.exe',
    'C:/Program Files/WorkBuddy AI/versions/*/WorkBuddyAI-app.exe',
    'D:/Program Files/WorkBuddy AI/versions/*/WorkBuddyAI-app.exe',
    '%ProgramFiles%/WorkBuddyAI/versions/*/WorkBuddyAI-app.exe',
    '%ProgramW6432%/WorkBuddyAI/versions/*/WorkBuddyAI-app.exe',
    '%LOCALAPPDATA%/Programs/WorkBuddyAI/versions/*/WorkBuddyAI-app.exe',
    '%LOCALAPPDATA%/Programs/WorkBuddyAI/versions/*/WorkBuddy-app.exe',
    '%LOCALAPPDATA%/Programs/WorkBuddy AI/versions/*/WorkBuddyAI-app.exe',
    '%LOCALAPPDATA%/Programs/WorkBuddy AI/versions/*/WorkBuddy-app.exe',
    '%LOCALAPPDATA%/WorkBuddyAI/versions/*/WorkBuddyAI-app.exe',
)


class AtRestKey(NamedTuple):
    key: bytes
    key_id: str


def local_import_spec() -> dict:
    """manifest 的 `local_import` 段：读哪些文件 + 怎么在本机取字段密钥。"""
    auth_dir = '%LOCALAPPDATA%/CodeBuddyExtension/Data/Public/auth'
    return {
        'files': [
            {'name': INFO_FILE_CN, 'path': f'{auth_dir}/{INFO_FILE_CN}'},
            {'name': INFO_FILE_AI, 'path': f'{auth_dir}/{INFO_FILE_AI}'},
            # 新版客户端把凭证写在用户数据目录的 auth/ 下（与上面两处可能同时存在）。
            {'name': INFO_FILE_CN, 'path': f'~/.workbuddy/auth/{INFO_FILE_CN}'},
            {'name': INFO_FILE_AI, 'path': f'~/.workbuddy-ai/auth/{INFO_FILE_AI}'},
            {'name': INFO_FILE_CN, 'path': f'~/.workbuddy-ai/auth/{INFO_FILE_CN}'},
        ],
        'exe_key': [
            {
                'name': KEY_FILE,
                'binding': KEY_BINDING,
                'env': 'WORKBUDDY_APP_EXE',
                'paths': list(_EXE_PATHS),
            },
        ],
    }


# ── 密钥载荷 ────────────────────────────────────────────────
def derive_key(secret: str) -> AtRestKey:
    """`atRestSecretKey` 字符串 → (32 字节字段密钥, 16 位 keyId)。

    注意哈希的是**字符串本身的 UTF-8 字节**，不是 base64 解码后的 32 字节。
    """
    key = hashlib.sha256(secret.encode('utf-8')).digest()
    key_id = hashlib.sha256(key).hexdigest()[:16]
    return AtRestKey(key, key_id)


def _load_keys(raw_blobs: list[bytes]) -> list[AtRestKey]:
    """从上传的 `workbuddy-atrest-key.json` 里取候选密钥（按 keyId 去重）。

    一台机器上可能装了多个版本的客户端（每个 build 的构建期密钥未必相同），
    登录器会把每个候选 exe 的输出都发上来；真正用哪一把由信封里的 keyId 决定。
    """
    keys: list[AtRestKey] = []
    seen: set[str] = set()
    for raw in raw_blobs:
        try:
            payload = json.loads(raw.decode('utf-8-sig'))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        secret = payload.get('atRestSecretKey')
        if not isinstance(secret, str) or not secret:
            continue
        try:
            decoded = base64.b64decode(secret, validate=True)
        except (binascii.Error, ValueError):
            continue
        if len(decoded) != 32:
            continue
        item = derive_key(secret)
        if item.key_id not in seen:
            seen.add(item.key_id)
            keys.append(item)
    return keys


# ── 信封解密 ────────────────────────────────────────────────
def _length_prefixed(value: str) -> bytes:
    raw = value.encode('utf-8')
    return len(raw).to_bytes(4, 'big') + raw


def field_aad(key_id: str, suite: int) -> bytes:
    """FIELD framing 的 `sym-v1` AAD（逐字节对齐官方客户端）。"""
    return b''.join((
        _AAD_DOMAIN,
        b'\x01',
        _length_prefixed(_FORMAT_FIELD),
        _length_prefixed(_SCHEME_SYMMETRIC),
        int(suite).to_bytes(4, 'big'),
        _length_prefixed(key_id),
        bytes([_FRAMING_FIELD]),
        b'\x00',
        b'\x00',
    ))


def _decode_envelope(value: object) -> dict:
    if not isinstance(value, dict):
        raise ValueError('加密字段不是对象')
    if value.get('$wbEncrypted') != 1 or not isinstance(value.get('envelope'), str):
        raise ValueError('加密字段的信封格式不认识')
    try:
        text = base64.b64decode(value['envelope'], validate=True).decode('utf-8')
        record = json.loads(text)
    except (binascii.Error, ValueError, UnicodeDecodeError) as exc:
        raise ValueError('加密字段的信封不是合法的 base64 JSON') from exc
    if not isinstance(record, dict):
        raise ValueError('加密字段的信封不是对象')
    return record


def _plain_text(raw: bytes) -> str:
    """解密后的明文字节 → 文本；兼容纯文本、JSON 字符串与 Buffer 包装。"""
    text = raw.decode('utf-8')
    for _ in range(2):
        stripped = text.strip()
        if not stripped:
            return ''
        try:
            parsed = json.loads(stripped)
        except ValueError:
            return stripped
        if isinstance(parsed, str):
            text = parsed
            continue
        if isinstance(parsed, dict) and parsed.get('type') == 'Buffer' \
                and isinstance(parsed.get('data'), list):
            try:
                return bytes(int(item) & 0xFF for item in parsed['data']).decode('utf-8')
            except (TypeError, ValueError, UnicodeDecodeError) as exc:
                raise ValueError('加密字段的 Buffer 明文不合法') from exc
        return stripped
    return text.strip()


def open_field(value: object, keys: list[AtRestKey], label: str = '字段') -> str:
    """打开一个字段：明文原样返回，`$wbEncrypted` 信封按 keyId 选钥解密。"""
    if value is None:
        return ''
    if isinstance(value, str):
        return value.strip()
    if not isinstance(value, dict):
        raise ValueError(f'{label} 的形态不认识')
    record = _decode_envelope(value)
    suite = record.get('suite')
    key_id = record.get('keyId')
    if not isinstance(suite, int) or isinstance(suite, bool) or not isinstance(key_id, str):
        raise ValueError(f'{label} 的信封缺少 suite / keyId')
    if not all(isinstance(record.get(name), str)
               for name in ('nonce', 'authTag', 'ciphertext')):
        raise ValueError(f'{label} 的信封缺少 nonce / authTag / ciphertext')
    match = next((item for item in keys if item.key_id == key_id), None)
    if match is None:
        raise ValueError(
            '没有找到能解开 WorkBuddy 登录文件的密钥（请确认本机已安装并登录'
            ' WorkBuddy 桌面客户端后重试）')
    try:
        nonce = base64.b64decode(record['nonce'], validate=True)
        tag = base64.b64decode(record['authTag'], validate=True)
        ciphertext = base64.b64decode(record['ciphertext'], validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f'{label} 的信封不是合法 base64') from exc
    from .._os_crypt import aes_gcm_decrypt  # noqa: PLC0415 —— 局部导入避免包初始化环
    try:
        plain = aes_gcm_decrypt(
            match.key, nonce, ciphertext + tag, field_aad(key_id, suite))
    except ValueError as exc:
        raise ValueError(f'{label} 解密失败（密钥不匹配或密文损坏）') from exc
    return _plain_text(plain)


# ── 登录文件解析 ────────────────────────────────────────────
def _jwt_sub(token: str) -> str:
    """JWT 的 `sub`（极少数旧文件缺 `account.uid` 时兜底）。"""
    try:
        payload = token.split('.')[1]
        padded = payload + '=' * (-len(payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded).decode('utf-8'))
        return str(data.get('sub') or '').strip() if isinstance(data, dict) else ''
    except Exception:  # noqa: BLE001 —— 只是兜底，解析失败按缺失处理
        return ''


def _parse_info(raw: bytes, filename: str, keys: list[AtRestKey]) -> dict:
    try:
        doc = json.loads(raw.decode('utf-8-sig'))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f'{filename} 不是合法的 JSON') from exc
    if not isinstance(doc, dict):
        raise ValueError(f'{filename} 不是 JSON 对象')
    auth = doc.get('auth') if isinstance(doc.get('auth'), dict) else {}
    account = doc.get('account') if isinstance(doc.get('account'), dict) else {}
    if not auth or not account:
        raise ValueError(f'{filename} 缺少 auth / account')

    access = open_field(auth.get('accessToken'), keys, 'accessToken')
    if not access:
        raise ValueError(f'{filename} 缺少 accessToken')
    refresh = open_field(auth.get('refreshToken'), keys, 'refreshToken')
    uid = str(account.get('uid') or '').strip() or _jwt_sub(access)
    if not uid:
        raise ValueError(f'{filename} 缺少 uid')
    try:
        nickname = open_field(account.get('nickname'), keys, 'nickname')
    except ValueError:
        nickname = ''
    domain = str(auth.get('domain') or '').strip()
    if not domain:
        domain = 'www.workbuddy.ai' if filename == INFO_FILE_AI else 'www.workbuddy.cn'
    enterprise = str(account.get('enterpriseId') or account.get('enterprise_id')
                     or auth.get('enterpriseId') or '').strip()

    def _number(value: object) -> int:
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    return {
        # 形状与面板 `routers/accounts._uploaded_account` 认的一致；毫秒 expiresAt
        # 由 `_uploaded_account` 归一成秒，再由 `write_auth_file` 落盘。
        'uid': uid,
        'accessToken': access,
        'refreshToken': refresh,
        'expiresAt': auth.get('expiresAt') or 0,
        'domain': domain,
        'realm': resolve_realm('', domain),
        'enterpriseId': enterprise,
        'nickname': nickname,
        # 只用于同一 uid 多份文件时挑最新，不进落盘文件。
        '_freshness': (_number(auth.get('lastRefreshTime')),
                       _number(auth.get('expiresAt'))),
    }


def read_bundle(files: object) -> tuple[list[dict], list[dict]]:
    """登录器上传的 `[{name, data}]` → `(待导入账号列表, 失败列表)`。

    不直接写账号池：调用方（`adapter.import_local_bundle`）再走
    `import_account` 完成落盘 / 记账 / 热加载。
    """
    blobs = bundle.read(files)
    keys = _load_keys(blobs.get(KEY_FILE, ()))
    chosen: dict[str, dict] = {}
    failed: list[dict] = []
    found_info = False
    for name in INFO_FILES:
        for raw in blobs.get(name, ()):
            found_info = True
            try:
                item = _parse_info(raw, name, keys)
            except ValueError as exc:
                failed.append({'uid': name, 'error': str(exc)})
                continue
            uid = item['uid']
            previous = chosen.get(uid)
            if previous is None or item['_freshness'] > previous['_freshness']:
                chosen[uid] = item
    if not found_info and not failed:
        raise ValueError('缺少 WorkBuddy 登录文件（请先在本机登录 WorkBuddy 桌面客户端）')
    accounts = []
    for item in chosen.values():
        item = dict(item)
        item.pop('_freshness', None)
        accounts.append(item)
    return accounts, failed


__all__ = [
    'INFO_FILE_AI', 'INFO_FILE_CN', 'INFO_FILES', 'KEY_BINDING', 'KEY_FILE',
    'AtRestKey', 'derive_key', 'field_aad', 'local_import_spec', 'open_field',
    'read_bundle',
]
