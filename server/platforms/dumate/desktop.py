"""从本机 DuMate 客户端导入已登录的会话（**只读**）。

安装版 DuMate（Electron，`DumateApp/1.0.104.678`）把浏览器 Cookie 加密后写在
用户目录：

    %APPDATA%\\qianfan-desktop-app\\auth.json

字段 `cookies` 是 `base64(iv(12) || authTag(16) || ciphertext)`，算法为
AES-256-GCM（客户端 `lib/crypto/cookie.js` 与 `cookie_crypto.node` 同口径），
密钥是同一目录下的 `.cookie-key`（32 字节）。`accountProfiles[]` 里另有
`bceAccountId` / `displayName` / `encryptedCookies`，历史账号也能各解一份。

设备号单独写在：

    %APPDATA%\\qianfan-desktop-app\\qianfan_desk_xdg\\data\\sts\\device_id.json

字段 `device_id`（形如 `1|windows.<sha256>`）。桌面端网关请求会带
`X-Dumate-Device-Id`，导入时一并带出来，避免每个请求都像一台新设备。

这里**只读不写**：客户端自己维护这些文件；我们借它的登录态换一次 token，
再落到本平台的账号目录。写回反而可能把它正在用的会话顶掉。

`DUMATE_USER_DATA_DIR` 可覆盖客户端用户目录（便携版、测试与自定义数据目录）。
"""
from __future__ import annotations

import base64
import binascii
import hmac
import json
import logging
import os
import re
from pathlib import Path

from .. import bundle
from . import constants as C, store

logger = logging.getLogger('workbuddy.platforms.dumate.desktop')

APP_DIR_NAME = 'qianfan-desktop-app'
AUTH_FILE = 'auth.json'
KEY_FILE = '.cookie-key'
DEVICE_FILE = 'device_id.json'
COOKIE_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")

# AES-256-GCM 的 GCM 域乘常数（GF(2^128)，R = 0xe1 << 120）。
_GCM_R = 0xE1 << 120


# ── 目录与文件 ──────────────────────────────────────────────
def user_data_dir() -> Path:
    """客户端用户目录；`DUMATE_USER_DATA_DIR` 优先。"""
    override = str(os.environ.get('DUMATE_USER_DATA_DIR') or '').strip()
    if override:
        return Path(override).expanduser()
    roaming = str(os.environ.get('APPDATA') or '').strip()
    if roaming:
        return Path(roaming) / APP_DIR_NAME
    return Path.home() / 'AppData' / 'Roaming' / APP_DIR_NAME


def auth_path() -> Path:
    return user_data_dir() / AUTH_FILE


def key_path() -> Path:
    return user_data_dir() / KEY_FILE


def storage_paths() -> list[dict]:
    """本机存在的登录态文件：`[{path, user}]`。"""
    path = auth_path()
    if not path.is_file():
        return []
    try:
        user = Path.home().name or os.environ.get('USERNAME') or ''
    except OSError:  # pragma: no cover —— 极少数无主目录环境
        user = ''
    return [{'path': path, 'user': user}]


def device_id_paths() -> list[Path]:
    base = user_data_dir() / 'qianfan_desk_xdg'
    return [
        base / 'data' / 'sts' / DEVICE_FILE,
        base / 'global' / 'data' / 'sts' / DEVICE_FILE,
    ]


def read_device_id() -> str:
    """读出本机客户端的 `device_id`（没有则空串）。"""
    for path in device_id_paths():
        data = _read_json(path)
        if not isinstance(data, dict):
            continue
        value = str(data.get('device_id') or data.get('deviceId')
                    or data.get('deviceID') or '').strip()
        if value and len(value) <= 160:
            return value
    return ''


def _read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError) as exc:
        if path.is_file():
            logger.warning('读取 DuMate 客户端文件失败（%s）：%s', path, exc)
        return None


def _read_key(path: Path | None = None) -> bytes | None:
    target = path or key_path()
    try:
        data = target.read_bytes()
    except OSError as exc:
        logger.warning('读取 DuMate Cookie 密钥失败（%s）：%s', target, exc)
        return None
    if len(data) != 32:
        logger.warning('DuMate Cookie 密钥长度异常：%s 字节', len(data))
        return None
    return data


# ── AES-256-GCM（纯标准库，避免新增依赖）────────────────────
def _gf_mul(a: int, b: int) -> int:
    out = 0
    for _ in range(8):
        if b & 1:
            out ^= a
        high = a & 0x80
        a = (a << 1) & 0xFF
        if high:
            a ^= 0x1B
        b >>= 1
    return out


def _gf_inv(value: int) -> int:
    """乘法逆元（value != 0）：a^254。"""
    result = 1
    power = value
    exponent = 254
    while exponent:
        if exponent & 1:
            result = _gf_mul(result, power)
        power = _gf_mul(power, power)
        exponent >>= 1
    return result


def _build_sbox() -> bytes:
    table: list[int] = []
    for value in range(256):
        inverse = 0 if value == 0 else _gf_inv(value)
        rotated = mixed = inverse
        for _ in range(4):
            rotated = ((rotated << 1) | (rotated >> 7)) & 0xFF
            mixed ^= rotated
        table.append(mixed ^ 0x63)
    return bytes(table)


_SBOX = _build_sbox()


def _expand_key(key: bytes) -> list[bytes]:
    """AES 密钥扩展，返回 nr+1 个 16 字节轮密钥。"""
    if len(key) not in (16, 24, 32):
        raise ValueError(f'AES 密钥长度非法：{len(key)}')
    nk = len(key) // 4
    rounds = nk + 6
    words = [list(key[4 * i:4 * i + 4]) for i in range(nk)]
    rcon = 1
    for i in range(nk, 4 * (rounds + 1)):
        temp = list(words[i - 1])
        if i % nk == 0:
            temp = temp[1:] + temp[:1]
            temp = [_SBOX[b] for b in temp]
            temp[0] ^= rcon
            rcon = _gf_mul(rcon, 2)
        elif nk > 6 and i % nk == 4:
            temp = [_SBOX[b] for b in temp]
        words.append([words[i - nk][j] ^ temp[j] for j in range(4)])
    return [bytes(sum(words[4 * r:4 * r + 4], [])) for r in range(rounds + 1)]


def _add_round_key(state: list[int], round_key: bytes) -> None:
    for i in range(16):
        state[i] ^= round_key[i]


def _shift_rows(state: list[int]) -> None:
    # 状态按列优先展平：state[row + 4*col]；加密时第 row 行左移 row 格。
    for row in range(1, 4):
        values = [state[row + 4 * col] for col in range(4)]
        for col in range(4):
            state[row + 4 * col] = values[(col + row) % 4]


def _mix_columns(state: list[int]) -> None:
    for col in range(4):
        i = 4 * col
        a0, a1, a2, a3 = state[i:i + 4]
        state[i] = _gf_mul(a0, 2) ^ _gf_mul(a1, 3) ^ a2 ^ a3
        state[i + 1] = a0 ^ _gf_mul(a1, 2) ^ _gf_mul(a2, 3) ^ a3
        state[i + 2] = a0 ^ a1 ^ _gf_mul(a2, 2) ^ _gf_mul(a3, 3)
        state[i + 3] = _gf_mul(a0, 3) ^ a1 ^ a2 ^ _gf_mul(a3, 2)


def _encrypt_block(block: bytes, round_keys: list[bytes]) -> bytes:
    if len(block) != 16:
        raise ValueError('AES 分组必须是 16 字节')
    state = list(block)
    _add_round_key(state, round_keys[0])
    for rnd in range(1, len(round_keys) - 1):
        state[:] = [_SBOX[b] for b in state]
        _shift_rows(state)
        _mix_columns(state)
        _add_round_key(state, round_keys[rnd])
    state[:] = [_SBOX[b] for b in state]
    _shift_rows(state)
    _add_round_key(state, round_keys[-1])
    return bytes(state)


def _ghash_mul(x: int, y: int) -> int:
    z = 0
    for i in range(127, -1, -1):
        if (y >> i) & 1:
            z ^= x
        x = (x >> 1) ^ _GCM_R if x & 1 else x >> 1
    return z


def _ghash(h: int, data: bytes) -> int:
    y = 0
    for off in range(0, len(data), 16):
        block = data[off:off + 16].ljust(16, b'\x00')
        y = _ghash_mul(y ^ int.from_bytes(block, 'big'), h)
    return y


def _gcm_ctr(round_keys: list[bytes], nonce: bytes,
             data: bytes) -> bytes:
    out = bytearray()
    counter = 2
    for off in range(0, len(data), 16):
        keystream = _encrypt_block(
            nonce + (counter & 0xFFFFFFFF).to_bytes(4, 'big'), round_keys)
        out.extend(bytes(a ^ b for a, b in zip(
            data[off:off + 16], keystream)))
        counter += 1
    return bytes(out)


def _gcm_tag(round_keys: list[bytes], nonce: bytes,
             ciphertext: bytes) -> bytes:
    h = int.from_bytes(_encrypt_block(b'\x00' * 16, round_keys), 'big')
    # 无 AAD：S = GHASH(H, C || len(A)=0 || len(C))。
    s = _ghash(h, ciphertext)
    lengths = (0).to_bytes(8, 'big') + (len(ciphertext) * 8).to_bytes(8, 'big')
    s = _ghash_mul(s ^ int.from_bytes(lengths, 'big'), h)
    j0 = nonce + b'\x00\x00\x00\x01'
    return bytes(a ^ b for a, b in zip(
        _encrypt_block(j0, round_keys), s.to_bytes(16, 'big')))


def decrypt_gcm(key: bytes, nonce: bytes, ciphertext: bytes,
                tag: bytes) -> bytes:
    """AES-256-GCM 解密（无 AAD）；标签校验失败抛 `ValueError`。"""
    if len(nonce) != 12:
        raise ValueError('GCM nonce 必须是 12 字节')
    if len(tag) != 16:
        raise ValueError('GCM tag 必须是 16 字节')
    round_keys = _expand_key(key)
    expected = _gcm_tag(round_keys, nonce, ciphertext)
    if not hmac.compare_digest(expected, tag):
        raise ValueError('GCM 认证标签校验失败')
    return _gcm_ctr(round_keys, nonce, ciphertext)


def encrypt_gcm(key: bytes, nonce: bytes,
                plaintext: bytes) -> tuple[bytes, bytes]:
    """AES-256-GCM 加密（仅供离线测试构造夹具）。"""
    round_keys = _expand_key(key)
    ciphertext = _gcm_ctr(round_keys, nonce, plaintext)
    return ciphertext, _gcm_tag(round_keys, nonce, ciphertext)


# ── Cookie 解析 ─────────────────────────────────────────────
def _decrypt_blob(blob: object, key: bytes) -> list[dict]:
    """把 `auth.json` 里的 `cookies` 还原成 cookie 数组。

    兼容两种历史形态：明文 JSON 数组（早期版本），以及
    `base64(iv || tag || ciphertext)`。两种都只返回列表，其余抛 `ValueError`。
    """
    text = str(blob or '').strip()
    if not text:
        raise ValueError('Cookie 为空')
    if text.startswith('['):
        payload: object = json.loads(text)
    else:
        try:
            raw = base64.b64decode(text, validate=False)
        except (binascii.Error, ValueError) as exc:
            raise ValueError('Cookie 不是合法 base64') from exc
        if len(raw) < 12 + 16:
            raise ValueError('Cookie 密文长度异常')
        plain = decrypt_gcm(key, raw[:12], raw[28:], raw[12:28])
        payload = json.loads(plain.decode('utf-8'))
    if not isinstance(payload, list):
        raise ValueError('Cookie 载荷不是数组')
    return [item for item in payload if isinstance(item, dict)]


def _domain_allowed(domain: str) -> bool:
    value = str(domain or '').lstrip('.').lower()
    return any(value == item or value.endswith('.' + item)
               for item in C.COOKIE_DOMAINS)


def cookie_header(cookies: list[dict]) -> str:
    """从客户端 cookie 数组里挑出百度域凭证，拼成 `k=v; k=v`。

    同名 cookie 取域名更具体的那个（与扫码登录的 `login.cookie_header`
    同口径）；空名 / `undefined` / 非法字符一律丢弃。
    """
    best: dict[str, tuple[str, str]] = {}
    for item in cookies:
        if not isinstance(item, dict):
            continue
        name = str(item.get('name') or '').strip()
        value = str(item.get('value') or '')
        domain = str(item.get('domain') or '').lstrip('.').lower()
        if not name or not COOKIE_NAME_RE.match(name):
            continue
        if not value or value == 'undefined' or not _domain_allowed(domain):
            continue
        prev = best.get(name)
        if prev is None or len(prev[0]) < len(domain):
            best[name] = (domain, value)
    return '; '.join(f'{name}={best[name][1]}' for name in sorted(best))


def _profiles(auth: dict) -> list[dict]:
    raw = auth.get('accountProfiles')
    return [item for item in raw if isinstance(item, dict)] \
        if isinstance(raw, list) else []


def _active_profile(auth: dict) -> dict:
    profiles = _profiles(auth)
    active_id = str(auth.get('activeProfileId') or '').strip()
    for profile in profiles:
        if active_id and str(profile.get('profileId') or '') == active_id:
            return profile
    return profiles[0] if len(profiles) == 1 else {}


def _pick(raw: dict, *keys: str) -> str:
    for key in keys:
        value = raw.get(key)
        if value not in (None, ''):
            return str(value).strip()
    return ''


def _accounts_from_auth(auth: dict, key: bytes, device: str) -> list[dict]:
    """一份 `auth.json` × 一份 Cookie 密钥 → 导入用账号结构（可多份历史账号）。"""
    profiles = _profiles(auth)
    active = _active_profile(auth)

    # 顶层 `cookies` 是当前账号；历史 profile 各有一份 `encryptedCookies`。
    candidates: list[tuple[object, dict]] = []
    if auth.get('cookies'):
        candidates.append((auth.get('cookies'), active))
    for profile in profiles:
        if profile.get('encryptedCookies'):
            candidates.append((profile.get('encryptedCookies'), profile))

    out: list[dict] = []
    seen: set[str] = set()
    for blob, profile in candidates:
        try:
            jar = _decrypt_blob(blob, key)
        except (ValueError, OSError, UnicodeDecodeError) as exc:
            logger.warning('解密 DuMate 客户端 Cookie 失败：%s', exc)
            continue
        header = cookie_header(jar)
        try:
            uid = store.derive_uid(header)
        except ValueError:
            continue
        if uid in seen:
            continue
        seen.add(uid)
        out.append({
            'uid': uid,
            'cookie': header,
            'nickname': _pick(profile, 'displayName', 'nickname', 'name'),
            'bceAccountId': _pick(profile, 'bceAccountId', 'bceUserId',
                                  'accountId'),
            'deviceId': device,
            'source': 'desktop',
        })
    return out


def read_accounts() -> list[dict]:
    """读出本机已登录的 DuMate 账号（含明文 Cookie，仅供导入流程）。"""
    base = user_data_dir()
    auth = _read_json(base / AUTH_FILE)
    if not isinstance(auth, dict):
        return []
    key = _read_key(base / KEY_FILE)
    if key is None:
        return []
    accounts = _accounts_from_auth(auth, key, read_device_id())
    for account in accounts:
        account['desktopPath'] = str(base / AUTH_FILE)
    return accounts


def _device_id_from_blob(raw: bytes) -> str:
    try:
        data = json.loads(raw.decode('utf-8-sig'))
    except (UnicodeDecodeError, ValueError):
        return ''
    if not isinstance(data, dict):
        return ''
    return str(data.get('device_id') or data.get('deviceId')
               or data.get('deviceID') or '').strip()[:160]


def read_bundle(files: object) -> list[dict]:
    """登录器上传的 `auth.json` + `.cookie-key`（+ 设备号）→ 导入用账号结构。

    登录器装在**用户电脑**上，服务端读不到那些文件；它按 manifest 把
    `%APPDATA%/qianfan-desktop-app` 下的三份文件原样读成 base64 发上来。
    Cookie 是 AES-256-GCM 信封，密钥是旁边 32 字节的 `.cookie-key`——解密
    仍只在这里做一次，客户端不理解加密。

    同名的 `auth.json` / `.cookie-key` 可能有多份（多个用户目录），按组合
    逐个试；哪对解得开就收哪对。设备号不是必需，缺了也能导入，只是桌面端
    请求会少一个稳定的设备标识。
    """
    blobs = bundle.read(files)
    keys = [raw for raw in blobs.get(KEY_FILE, ()) if len(raw) == 32]
    if not keys:
        raise ValueError(f'缺少 DuMate 的 Cookie 密钥（{KEY_FILE}）')
    if not blobs.get(AUTH_FILE):
        raise ValueError(f'缺少 DuMate 的登录文件（{AUTH_FILE}）')

    device = ''
    for raw in blobs.get(DEVICE_FILE, ()):
        device = _device_id_from_blob(raw)
        if device:
            break

    out: list[dict] = []
    seen: set[str] = set()
    for raw in blobs.get(AUTH_FILE, ()):
        try:
            auth = json.loads(raw.decode('utf-8-sig'))
        except (UnicodeDecodeError, ValueError):
            logger.warning('登录器上传的 DuMate auth.json 不是合法 JSON')
            continue
        if not isinstance(auth, dict):
            continue
        for key in keys:
            for account in _accounts_from_auth(auth, key, device):
                if account['uid'] in seen:
                    continue
                seen.add(account['uid'])
                out.append(account)

    if not out:
        raise ValueError('上传的本机凭据里没有可导入的 DuMate 登录态')
    return out


__all__ = ['user_data_dir', 'auth_path', 'key_path', 'storage_paths',
           'device_id_paths', 'read_device_id', 'cookie_header',
           'decrypt_gcm', 'encrypt_gcm', 'read_accounts', 'read_bundle']
