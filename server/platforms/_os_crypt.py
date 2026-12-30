"""Chromium `os_crypt` 用的两个密码学原语：AES-256-GCM 与 Windows DPAPI。

为什么要自己实现：本仓**不引入第三方运行时依赖**，而解桌面端 Cookie 需要
`v10` 载荷（AES-256-GCM）和 `Local State` 里的 master key（DPAPI 保护的
`encrypted_key`）。本机环境也没有装 `cryptography`，所以 AES 与 GCM 都用纯
标准库写。

AES 用标准 S-box / key expansion；GCM 用标准 GHASH（GF(2^128) 位反射乘法）
+ CTR。经 NIST GCM test case 3 / 9（AES-256）与 FIPS-197 已知答案验证。
支持 12 字节 nonce / 可选 AAD / AES-256 —— Chromium Cookie 无 AAD；WorkBuddy
桌面端的 `$wbEncrypted` 字段级信封带 AAD（见 `workbuddy/desktop.py`）。

DPAPI 只在 Windows 可用；其它平台调用会抛 `OSError`，由调用方转成「读不了」
（见 `chromium.master_key`）。

历史：这两个函数原先分别住在 `coze/_aesgcm.py` 与 `qoder/_vendor/qoder_sign.py`，
Tabbit / Discovery / 豆包都得跨平台 import 别人的私有模块；2026-12-21 提到
这一层，qoder 的 vendor 文件改为从这里 import（保持它的对外 API 不变）。
"""
from __future__ import annotations

import ctypes
import hmac
import os

_S = [
0x63,0x7c,0x77,0x7b,0xf2,0x6b,0x6f,0xc5,0x30,0x01,0x67,0x2b,0xfe,0xd7,0xab,0x76,
0xca,0x82,0xc9,0x7d,0xfa,0x59,0x47,0xf0,0xad,0xd4,0xa2,0xaf,0x9c,0xa4,0x72,0xc0,
0xb7,0xfd,0x93,0x26,0x36,0x3f,0xf7,0xcc,0x34,0xa5,0xe5,0xf1,0x71,0xd8,0x31,0x15,
0x04,0xc7,0x23,0xc3,0x18,0x96,0x05,0x9a,0x07,0x12,0x80,0xe2,0xeb,0x27,0xb2,0x75,
0x09,0x83,0x2c,0x1a,0x1b,0x6e,0x5a,0xa0,0x52,0x3b,0xd6,0xb3,0x29,0xe3,0x2f,0x84,
0x53,0xd1,0x00,0xed,0x20,0xfc,0xb1,0x5b,0x6a,0xcb,0xbe,0x39,0x4a,0x4c,0x58,0xcf,
0xd0,0xef,0xaa,0xfb,0x43,0x4d,0x33,0x85,0x45,0xf9,0x02,0x7f,0x50,0x3c,0x9f,0xa8,
0x51,0xa3,0x40,0x8f,0x92,0x9d,0x38,0xf5,0xbc,0xb6,0xda,0x21,0x10,0xff,0xf3,0xd2,
0xcd,0x0c,0x13,0xec,0x5f,0x97,0x44,0x17,0xc4,0xa7,0x7e,0x3d,0x64,0x5d,0x19,0x73,
0x60,0x81,0x4f,0xdc,0x22,0x2a,0x90,0x88,0x46,0xee,0xb8,0x14,0xde,0x5e,0x0b,0xdb,
0xe0,0x32,0x3a,0x0a,0x49,0x06,0x24,0x5c,0xc2,0xd3,0xac,0x62,0x91,0x95,0xe4,0x79,
0xe7,0xc8,0x37,0x6d,0x8d,0xd5,0x4e,0xa9,0x6c,0x56,0xf4,0xea,0x65,0x7a,0xae,0x08,
0xba,0x78,0x25,0x2e,0x1c,0xa6,0xb4,0xc6,0xe8,0xdd,0x74,0x1f,0x4b,0xbd,0x8b,0x8a,
0x70,0x3e,0xb5,0x66,0x48,0x03,0xf6,0x0e,0x61,0x35,0x57,0xb9,0x86,0xc1,0x1d,0x9e,
0xe1,0xf8,0x98,0x11,0x69,0xd9,0x8e,0x94,0x9b,0x1e,0x87,0xe9,0xce,0x55,0x28,0xdf,
0x8c,0xa1,0x89,0x0d,0xbf,0xe6,0x42,0x68,0x41,0x99,0x2d,0x0f,0xb0,0x54,0xbb,0x16,
]
_RCON = [0x01,0x02,0x04,0x08,0x10,0x20,0x40,0x80,0x1b,0x36,0x6c,0xd8,0xab,0x4d]


def _xtime(x: int) -> int:
    return ((x << 1) ^ 0x1b) & 0xff if x & 0x80 else (x << 1) & 0xff


def _mul(x: int, y: int) -> int:
    out = 0
    while y:
        if y & 1:
            out ^= x
        x = _xtime(x)
        y >>= 1
    return out


def _expand_key(key: bytes) -> list[bytes]:
    assert len(key) == 32
    w = [list(key[4*i:4*i+4]) for i in range(8)]
    for i in range(8, 60):
        t = list(w[i-1])
        if i % 8 == 0:
            t = [_S[b] for b in t[1:] + t[:1]]
            t[0] ^= _RCON[i//8 - 1]
        elif i % 8 == 4:
            t = [_S[b] for b in t]
        w.append([w[i-8][j] ^ t[j] for j in range(4)])
    return [bytes(sum(w[4*r:4*r+4], [])) for r in range(15)]


def _encrypt_block(block: bytes, rks: list[bytes]) -> bytes:
    s = [a ^ b for a, b in zip(block, rks[0])]
    for rnd in range(1, 14):
        s = [_S[b] for b in s]
        s = [s[0],s[5],s[10],s[15], s[4],s[9],s[14],s[3],
             s[8],s[13],s[2],s[7], s[12],s[1],s[6],s[11]]
        for c in range(4):
            a = s[4*c:4*c+4]
            s[4*c]   = _mul(a[0],2)^_mul(a[1],3)^a[2]^a[3]
            s[4*c+1] = a[0]^_mul(a[1],2)^_mul(a[2],3)^a[3]
            s[4*c+2] = a[0]^a[1]^_mul(a[2],2)^_mul(a[3],3)
            s[4*c+3] = _mul(a[0],3)^a[1]^a[2]^_mul(a[3],2)
        s = [a ^ b for a, b in zip(s, rks[rnd])]
    s = [_S[b] for b in s]
    s = [s[0],s[5],s[10],s[15], s[4],s[9],s[14],s[3],
         s[8],s[13],s[2],s[7], s[12],s[1],s[6],s[11]]
    return bytes(a ^ b for a, b in zip(s, rks[14]))


_R = 0xe1 << 120


def _gf_mul(x: int, y: int) -> int:
    """GF(2^128) multiply, bit-reflected as GCM specifies."""
    z = 0
    v = y
    for i in range(128):
        if (x >> (127 - i)) & 1:
            z ^= v
        v = (v >> 1) ^ _R if (v & 1) else (v >> 1)
    return z


def _ghash(h: int, data: bytes) -> int:
    y = 0
    for i in range(0, len(data), 16):
        block = int.from_bytes(data[i:i+16], 'big')
        y = _gf_mul(y ^ block, h)
    return y


def _ghash_padded(h: int, data: bytes) -> int:
    """把 `data` 补零到 16 字节对齐后喂给 GHASH（空串不产生块）。"""
    return _ghash_padded_from(0, h, data)


def _gcm_tag(key: bytes, nonce: bytes, aad: bytes, ciphertext: bytes) -> bytes:
    """GCM 认证标签：`AES_K(J0) XOR GHASH(H, A || pad || C || pad || len(A) || len(C))`。"""
    rks = _expand_key(key)
    h = int.from_bytes(_encrypt_block(b'\x00' * 16, rks), 'big')
    s = _ghash_padded_from(0, h, aad)
    s = _ghash_padded_from(s, h, ciphertext)
    length_block = (len(aad) * 8).to_bytes(8, 'big') + (len(ciphertext) * 8).to_bytes(8, 'big')
    s = _gf_mul(s ^ int.from_bytes(length_block, 'big'), h)
    j0 = nonce + b'\x00\x00\x00\x01'
    return bytes(a ^ b for a, b in zip(
        _encrypt_block(j0, rks), s.to_bytes(16, 'big')))


def _ghash_padded_from(state: int, h: int, data: bytes) -> int:
    """在已有 GHASH 状态 `state` 之后继续吸收 `data`（补零对齐）。"""
    if not data:
        return state
    padded = data + b'\x00' * ((-len(data)) % 16)
    for i in range(0, len(padded), 16):
        state = _gf_mul(state ^ int.from_bytes(padded[i:i + 16], 'big'), h)
    return state


def _gcm_ctr(key: bytes, nonce: bytes, data: bytes) -> bytes:
    rks = _expand_key(key)
    counter = int.from_bytes(nonce + b'\x00\x00\x00\x02', 'big')
    out = bytearray()
    for i in range(0, len(data), 16):
        ks = _encrypt_block(counter.to_bytes(16, 'big'), rks)
        out.extend(a ^ b for a, b in zip(data[i:i + 16], ks))
        counter = (counter & ~0xffffffff) | ((counter + 1) & 0xffffffff)
    return bytes(out)


def aes_gcm_decrypt(key: bytes, nonce: bytes, ciphertext: bytes,
                    aad: bytes = b'') -> bytes:
    """AES-256-GCM 解密（可选 AAD）；`ciphertext` 末 16 字节是 tag。失败抛 ValueError。"""
    if len(key) != 32 or len(nonce) != 12 or len(ciphertext) < 16:
        raise ValueError('invalid AES-GCM parameters')
    ct, tag = ciphertext[:-16], ciphertext[-16:]
    expected = _gcm_tag(key, nonce, bytes(aad or b''), ct)
    # 常量时间比较：tag 是唯一能判断「密钥对不对」的地方，别泄漏时序。
    if not hmac.compare_digest(expected, tag):
        raise ValueError('GCM authentication failed')
    return _gcm_ctr(key, nonce, ct)


def aes_gcm_encrypt(key: bytes, nonce: bytes, plaintext: bytes,
                    aad: bytes = b'') -> bytes:
    """AES-256-GCM 加密（可选 AAD），返回 `ciphertext || tag`；测试构造夹具用。"""
    if len(key) != 32 or len(nonce) != 12:
        raise ValueError('invalid AES-GCM parameters')
    aad = bytes(aad or b'')
    ct = _gcm_ctr(key, nonce, plaintext)
    return ct + _gcm_tag(key, nonce, aad, ct)


# ── Windows DPAPI ───────────────────────────────────────────
class _DATA_BLOB(ctypes.Structure):
    _fields_ = [('cbData', ctypes.c_ulong),
                ('pbData', ctypes.POINTER(ctypes.c_char))]


def dpapi_unprotect(data: bytes) -> bytes:
    """Windows `CryptUnprotectData`：解 `Local State` 里 DPAPI 保护的 master key。

    只能在**同一台机器、同一个用户**下解——这正是它作为保护手段的意义，
    也是「把账号文件拷到别的机器」解不开的原因。非 Windows 抛 `OSError`。
    """
    if os.name != 'nt':
        raise OSError('DPAPI 只在 Windows 可用')
    from ctypes import wintypes
    buf = ctypes.create_string_buffer(data)
    blob_in = _DATA_BLOB(len(data),
                         ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = _DATA_BLOB()
    # `use_last_error=True` 才能让 `ctypes.get_last_error()` 拿到真实错误码。
    crypt32 = ctypes.WinDLL('crypt32', use_last_error=True)
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB), ctypes.c_void_p,
        ctypes.POINTER(_DATA_BLOB), ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_ulong, ctypes.POINTER(_DATA_BLOB)]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, None, None, None, 0,
        ctypes.byref(blob_out))
    if not ok:
        raise OSError(f'CryptUnprotectData failed: {ctypes.get_last_error()}')
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        k32 = ctypes.WinDLL('kernel32', use_last_error=True)
        k32.LocalFree.argtypes = [ctypes.c_void_p]
        k32.LocalFree.restype = ctypes.c_void_p
        k32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))


__all__ = ['aes_gcm_decrypt', 'aes_gcm_encrypt', 'dpapi_unprotect']

