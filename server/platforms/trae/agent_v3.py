# -*- coding: utf-8 -*-
"""Trae CN agent-v3 传输：`POST /api/agent/v3/create_agent_task`。

为什么需要这条通道：

  · Trae CN 自 2026-12-21 起对部分账号的 `llm_utils_chat` 整条通路返回
    `[4011] access_rejected`（本仓旧实现把它记成端点级限流），换号 / 换模型 /
    等多久都没用；同一账号在官方客户端里仍能聊天，因为客户端走的是这里的
    agent 任务通道（`api5-normal.mchost.guru`）。
  · 请求体按客户端协议做 AES-256-GCM 密封：内置 key 的前 8 字节与随机盐
    (`X-Request-Pin`) 异或，12 字节 nonce，`X-Requested-At` 作为 AAD，
    body 为 `base64(nonce || ciphertext || tag)`。
  · 对话被压平成一条 prompt（`user_input`），system 放进 `raw_rules`，工具
    声明成名为 `client` 的 MCP server；模型调用以 `run_mcp` 包装回来，这里
    还原成 OpenAI `tool_calls`。
  · 当前轮图片先按官方 IDE 三步上传（取上传地址 → PUT → commit），再把
    `image_id` 放进 `user_input`；历史轮图片只留文本占位。

协议事实来源：`trae2api-hub/trae_agent_v3.py`（MIT）与
`magpie-community/plugins` 的 `packages/trae/agentv3.mjs`。这里只做协议层，
重试策略、账号选择与错误归因留在 `adapter.py`。
"""
from __future__ import annotations

import asyncio
import base64
import datetime
import hashlib
import hmac
import json
import os
import re
import threading
import time
import urllib.parse
import uuid
import zlib
from collections import OrderedDict
from typing import Any, AsyncIterator

import httpx

from ... import config
from . import fingerprint
from .constants import APP_ID, IDE_VERSION, IDE_VERSION_CODE

AGENT_V3_ORIGIN = 'https://api5-normal.mchost.guru'
TASK_PATH = '/api/agent/v3/create_agent_task'
UPLOAD_URL_PATH = '/api/ide/v1/get_resource_upload_url'
UPLOAD_COMMIT_PATH = '/api/ide/v1/commit_resource_upload_result'

# Trae CN 客户端内置 key（协议事实，非密钥管理：客户端里就是明文）。
DEFAULT_BASE_KEY_HEX = (
    '6195f24ca4d430f8a4833de7db8dac37d148a084e7464a351ffa68585c16b955'
)
# 参考实现抓包确认能拿到 200 的客户端版本；允许环境变量覆盖以跟上客户端升级。
V3_CLIENT_VERSION = (os.environ.get('TF_TRAE_AGENT_V3_IDE_VERSION')
                      or os.environ.get('TRAE_AGENT_V3_IDE_VERSION')
                      or IDE_VERSION).strip()
# 与本机 Trae CN 3.4.48 客户端（harness / ai-completion 的 versionCode）一致：
# 20260212。旧值 20261124 在客户端与 product.json 里都找不到对应来源。
V3_CLIENT_VERSION_CODE = (os.environ.get('TF_TRAE_AGENT_V3_IDE_VERSION_CODE')
                          or os.environ.get('TRAE_AGENT_V3_IDE_VERSION_CODE')
                          or IDE_VERSION_CODE).strip()
V3_HOLD_SECONDS = 60 * 60
IDLE_TIMEOUT = 60
HISTORICAL_IMAGE_PLACEHOLDER = '[历史图片（早前轮次已发过，本轮未重新附上）]'
_IMAGE_MIME_EXT = {'image/png': 'png', 'image/jpeg': 'jpg',
                   'image/webp': 'webp', 'image/gif': 'gif'}
_IMAGE_CACHE_LIMIT = 1024


class AgentV3Error(ValueError):
    """请求无法用 agent-v3 表示（400 口径）。"""


class AgentV3ImageError(AgentV3Error):
    """图片不合法或超出边界。"""


class AgentV3RemoteError(RuntimeError):
    """agent-v3 以 error 事件拒绝/失败。"""

    def __init__(self, code: Any, message: str = '') -> None:
        self.code = code
        self.message = str(message or '')
        super().__init__(
            f'agent-v3 error {code}: {self.message or "(no message)"}')


def is_disabled() -> bool:
    """环境变量关闭开关（排障时强制走旧通道）。"""
    for name in ('TF_TRAE_AGENT_V3_DISABLE', 'TRAE_AGENT_V3_DISABLE'):
        if str(os.environ.get(name) or '').strip().lower() in (
                '1', 'true', 'yes', 'on'):
            return True
    return False


def resolve_model_key(model: object) -> str:
    """上游模型键；`-max` 后缀只在它不是目录里的独立模型时剥掉。

    参考实现 0.2.84：agent task 的 `config_name` / `model_name` 用基础模型名，
    但 `qwen4-max` / `qwen3.8-max` 这类本身名字就以 `-max` 结尾的模型要原样
    发送，否则会变成不存在的模型。
    """
    raw = str(model or '').strip()
    if not raw:
        return ''
    try:
        from . import catalog
        key = catalog.upstream_key(raw) or raw
        if key.lower().endswith('-max'):
            found = catalog.resolve(key, 'cn')
            if found is None:
                return key[:-4]
        return key
    except Exception:  # noqa: BLE001 — 协议层不依赖目录可用
        return raw[:-4] if raw.lower().endswith('-max') else raw


# ── AES-256-GCM（纯标准库；复用 _os_crypt 的 AES 轮函数）──────────────
_gcm_r = 0xe1000000000000000000000000000000


class _FastAES256:
    """AES-256 单块加密（T-table，纯 Python）。"""

    def __init__(self, key: bytes) -> None:
        from .. import _os_crypt
        self._sbox = _os_crypt._S
        self._te0, self._te1, self._te2, self._te3 = self._build_tables()
        self._rounds = []
        for rk in _os_crypt._expand_key(key):
            self._rounds.append(tuple(int.from_bytes(rk[i:i + 4], 'big')
                                      for i in (0, 4, 8, 12)))

    def _build_tables(self):
        sbox = self._sbox
        te0, te1, te2, te3 = [], [], [], []
        for x in range(256):
            s = sbox[x]
            s2 = ((s << 1) ^ 0x1b) & 0xff if s & 0x80 else (s << 1) & 0xff
            s3 = s2 ^ s
            te0.append((s2 << 24) | (s << 16) | (s << 8) | s3)
            te1.append((s3 << 24) | (s2 << 16) | (s << 8) | s)
            te2.append((s << 24) | (s3 << 16) | (s2 << 8) | s)
            te3.append((s << 24) | (s << 16) | (s3 << 8) | s2)
        return te0, te1, te2, te3

    def encrypt_block(self, block: bytes) -> bytes:
        if len(block) != 16:
            raise ValueError('AES block must be 16 bytes')
        rk = self._rounds[0]
        w0 = int.from_bytes(block[0:4], 'big') ^ rk[0]
        w1 = int.from_bytes(block[4:8], 'big') ^ rk[1]
        w2 = int.from_bytes(block[8:12], 'big') ^ rk[2]
        w3 = int.from_bytes(block[12:16], 'big') ^ rk[3]
        te0, te1, te2, te3 = self._te0, self._te1, self._te2, self._te3
        for rnd in range(1, len(self._rounds) - 1):
            rk = self._rounds[rnd]
            n0 = (te0[(w0 >> 24) & 255] ^ te1[(w1 >> 16) & 255]
                  ^ te2[(w2 >> 8) & 255] ^ te3[w3 & 255] ^ rk[0])
            n1 = (te0[(w1 >> 24) & 255] ^ te1[(w2 >> 16) & 255]
                  ^ te2[(w3 >> 8) & 255] ^ te3[w0 & 255] ^ rk[1])
            n2 = (te0[(w2 >> 24) & 255] ^ te1[(w3 >> 16) & 255]
                  ^ te2[(w0 >> 8) & 255] ^ te3[w1 & 255] ^ rk[2])
            n3 = (te0[(w3 >> 24) & 255] ^ te1[(w0 >> 16) & 255]
                  ^ te2[(w1 >> 8) & 255] ^ te3[w2 & 255] ^ rk[3])
            w0, w1, w2, w3 = n0, n1, n2, n3
        sbox, rk = self._sbox, self._rounds[-1]

        def col(a: int, b: int, c: int, d: int, key_word: int) -> int:
            return ((sbox[(a >> 24) & 255] << 24)
                    | (sbox[(b >> 16) & 255] << 16)
                    | (sbox[(c >> 8) & 255] << 8)
                    | sbox[d & 255]) ^ key_word

        o0 = col(w0, w1, w2, w3, rk[0])
        o1 = col(w1, w2, w3, w0, rk[1])
        o2 = col(w2, w3, w0, w1, rk[2])
        o3 = col(w3, w0, w1, w2, rk[3])
        return b''.join(x.to_bytes(4, 'big') for x in (o0, o1, o2, o3))


class _GHash:
    """GF(2^128) 乘 H 的查表实现（GCM 位序）。"""

    def __init__(self, h_int: int) -> None:
        self.tables = []
        powers = []
        v = h_int
        for _ in range(128):
            powers.append(v)
            v = (v >> 1) ^ _gcm_r if v & 1 else v >> 1
        for pos in range(16):
            bits = [powers[127 - (8 * pos + j)] for j in range(8)]
            arr = [0] * 256
            for val in range(1, 256):
                low = val & -val
                arr[val] = arr[val ^ low] ^ bits[low.bit_length() - 1]
            self.tables.append(arr)

    def mul_h(self, x: int) -> int:
        out = 0
        for pos, table in enumerate(self.tables):
            out ^= table[(x >> (8 * pos)) & 255]
        return out

    def mac(self, aad: bytes, ct: bytes) -> int:
        y = 0
        for data in (aad, ct):
            for off in range(0, len(data), 16):
                block = data[off:off + 16]
                if len(block) < 16:
                    block += b'\0' * (16 - len(block))
                y = self.mul_h(y ^ int.from_bytes(block, 'big'))
        lengths = ((len(aad) * 8) << 64) | (len(ct) * 8)
        return self.mul_h(y ^ lengths)


def _ctr_xor(aes: _FastAES256, nonce: bytes, start: int, data: bytes) -> bytes:
    if not data:
        return b''
    stream = bytearray()
    blocks = (len(data) + 15) // 16
    for i in range(blocks):
        counter = ((start + i) & 0xffffffff).to_bytes(4, 'big')
        stream.extend(aes.encrypt_block(nonce + counter))
    return bytes(a ^ b for a, b in zip(data, stream[:len(data)]))


def gcm_encrypt(key: bytes, nonce: bytes, plaintext: bytes,
                aad: bytes = b'') -> bytes:
    """AES-256-GCM 加密，返回 `ciphertext || tag`。"""
    if len(key) != 32 or len(nonce) != 12:
        raise ValueError('AES-256-GCM requires 32-byte key and 12-byte nonce')
    aes = _FastAES256(key)
    h = int.from_bytes(aes.encrypt_block(b'\0' * 16), 'big')
    ghash = _GHash(h)
    j0 = nonce + b'\0\0\0\1'
    s0 = aes.encrypt_block(j0)
    ct = _ctr_xor(aes, nonce, 2, plaintext)
    tag = bytes(a ^ b for a, b in zip(
        s0, ghash.mac(aad, ct).to_bytes(16, 'big')))
    return ct + tag


def gcm_decrypt(key: bytes, nonce: bytes, data: bytes,
                aad: bytes = b'') -> bytes:
    """AES-256-GCM 解密（测试/排障用），认证失败抛 ValueError。"""
    if len(key) != 32 or len(nonce) != 12 or len(data) < 16:
        raise ValueError('invalid AES-GCM parameters')
    ct, tag = data[:-16], data[-16:]
    aes = _FastAES256(key)
    h = int.from_bytes(aes.encrypt_block(b'\0' * 16), 'big')
    ghash = _GHash(h)
    s0 = aes.encrypt_block(nonce + b'\0\0\0\1')
    expected = bytes(a ^ b for a, b in zip(
        s0, ghash.mac(aad, ct).to_bytes(16, 'big')))
    if not hmac.compare_digest(expected, tag):
        raise ValueError('AES-GCM authentication failed')
    return _ctr_xor(aes, nonce, 2, ct)


def _base_key() -> bytes:
    raw = (os.environ.get('TRAE_AGENT_V3_BASE_KEY')
           or os.environ.get('TRAE_BASE_KEY')
           or DEFAULT_BASE_KEY_HEX)
    try:
        key = bytes.fromhex(str(raw).strip())
    except ValueError:
        raise ValueError('BASE_KEY must be hex') from None
    if len(key) != 32:
        raise ValueError('BASE_KEY must be 32 bytes')
    return key


def derive_key(base_key: bytes, salt: bytes) -> bytes:
    if len(base_key) != 32:
        raise ValueError('BASE_KEY must be 32 bytes')
    if len(salt) != 8:
        raise ValueError('salt must be 8 bytes')
    key = bytearray(base_key)
    for i in range(8):
        key[i] ^= salt[i]
    return bytes(key)


def encrypt_payload(plaintext: object, *, base_key_hex: str | None = None,
                    salt: bytes | None = None, nonce: bytes | None = None,
                    requested_at: int | None = None) -> dict[str, str]:
    """按官方客户端形状密封请求体。"""
    raw = plaintext.encode('utf-8') if isinstance(plaintext, str) else bytes(plaintext)  # type: ignore[arg-type]
    key = bytes.fromhex(base_key_hex) if base_key_hex else _base_key()
    if len(key) != 32:
        raise ValueError('BASE_KEY must be 32 bytes')
    salt = os.urandom(8) if salt is None else bytes(salt)
    nonce = os.urandom(12) if nonce is None else bytes(nonce)
    ts = str(int(time.time()) if requested_at is None else int(requested_at))
    sealed = gcm_encrypt(derive_key(key, salt), nonce, raw,
                         ts.encode('ascii'))
    return {
        'body': base64.b64encode(nonce + sealed).decode('ascii'),
        'request_pin': salt.hex(),
        'requested_at': ts,
    }


def decrypt_payload(body_b64: str, request_pin: str, requested_at: object,
                    *, base_key_hex: str | None = None) -> bytes:
    """`encrypt_payload` 的逆操作（测试/排障）。"""
    key = bytes.fromhex(base_key_hex) if base_key_hex else _base_key()
    salt = bytes.fromhex(str(request_pin))
    blob = base64.b64decode(body_b64)
    if len(blob) < 28:
        raise ValueError('encrypted body too short')
    return gcm_decrypt(derive_key(key, salt), blob[:12], blob[12:],
                       str(requested_at).encode('ascii'))


# ── 账号身份 / 请求头 ─────────────────────────────────────────
def _account_token(account: dict) -> str:
    token = str(account.get('token') or account.get('access_token')
                or account.get('accessToken') or '').strip()
    return token


def _account_cookie(account: dict) -> str:
    return str(account.get('cookie') or '').strip()


def _device_identity(account: dict) -> tuple[str, str, str]:
    """返回 `(uid, 15 位十进制 device_id, 64 位 hex machine_id)`。"""
    uid = str(account.get('uid') or account.get('userId')
              or account.get('user_id') or '').strip()
    extra = account.get('extra') if isinstance(account.get('extra'), dict) else {}
    raw_dev = str(account.get('deviceId') or account.get('device_id')
                  or extra.get('device_id') or extra.get('deviceId')
                  or '').strip()
    raw_mid = str(account.get('machineId') or account.get('machine_id')
                  or extra.get('machine_id') or extra.get('machineId')
                  or '').strip()
    dev, mid = fingerprint.cn_chat_device(uid, raw_dev, raw_mid)
    return uid, dev, mid


def build_headers(account: dict, request_pin: str | None = None,
                  requested_at: str | None = None, *,
                  accept: str = 'text/event-stream',
                  json_body: bool = True) -> dict[str, str]:
    token = _account_token(account)
    cookie = _account_cookie(account)
    if not token and not cookie:
        raise AgentV3Error('account access token is empty')
    uid, dev, mid = _device_identity(account)
    version = (os.environ.get('TF_TRAE_AGENT_V3_IDE_VERSION')
               or os.environ.get('TRAE_AGENT_V3_IDE_VERSION')
               or V3_CLIENT_VERSION).strip()
    code = (os.environ.get('TF_TRAE_AGENT_V3_IDE_VERSION_CODE')
            or os.environ.get('TRAE_AGENT_V3_IDE_VERSION_CODE')
            or V3_CLIENT_VERSION_CODE).strip()
    now_ms = int(time.time() * 1000)
    trace = uuid.uuid4().hex
    span = uuid.uuid4().hex[:16]
    brand = urllib.parse.quote(str(fingerprint.hardware_brand() or 'All Series'),
                               safe='')
    os_ver = str(fingerprint.os_version() or 'Windows 11 Pro')
    headers = {
        'Content-Type': 'application/json' if json_body else 'application/octet-stream',
        'Accept': accept,
        'User-Agent': 'TraeClient/TTNet',
        'X-Uid': uid,
        'X-App-Id': APP_ID,
        'App-Version': version,
        'X-App-Version': version,
        'X-Ide-Version': version,
        'X-Ide-Version-Code': code,
        'X-App-Version-Code': code,
        'X-Ide-Version-Type': 'stable',
        'X-Plugin-Channel': 'stable_cn',
        'Package-Type': 'stable_cn',
        'X-Device-Id': dev,
        'X-Machine-Id': mid,
        'X-Device-Type': 'windows',
        'X-Device-Cpu': 'Intel',
        'X-OS-Version': os_ver,
        'X-Device-Brand': brand,
        'Request-Traffic-Type': 'prod',
        'X-User-Region': 'CN',
        'X-Harness': '1',
        'X-Bridge-Transport': 'aha',
        'X-Agent-Host-Type': '0',
        'X-Lgw-Req-Sdk-Type': '3',
        'X-Custom-Trace-Id': trace,
        'Traceparent': '00-%s-%s-01' % (trace, span),
        'X-Flow-Traceparent': '04-%s-%s-01' % (trace, span),
        'X-Request-Id': 'req_' + str(uuid.uuid4()),
        'X-Trae-Request-Id': str(uuid.uuid4()),
        # Trae CN 2026-12-26 起对 create_agent_task 做头校验：缺 X-Helios 或
        # X-Medusa 直接 403 {"code":4011,"message":"access_rejected [U002]"}。
        # 见 magpie-community/plugins#2998：两个头都带上（任意值）即恢复 200。
        'X-Helios': '1:trae2api:agent',
        'X-Medusa': 'm' + uuid.uuid4().hex[:16],
    }
    if token:
        headers['Authorization'] = 'Cloud-IDE-JWT ' + token
        headers['X-Cloudide-Token'] = token
        headers['X-Ide-Token'] = token
    else:
        headers['Cookie'] = cookie
    if request_pin is not None:
        headers['X-Request-Pin'] = str(request_pin)
    if requested_at is not None:
        headers['X-Requested-At'] = str(requested_at)
        headers['X-Requested-At-Ms'] = str(now_ms)
    return headers


def _proxy_for(account: dict) -> str | None:
    try:
        return config.resolve_account_proxy(account)
    except ValueError as exc:
        raise AgentV3Error(str(exc)) from exc


# ── 图片上传（同账号上传，避免任务看不到图）──────────────────
class _ImageCache:
    def __init__(self, limit: int = _IMAGE_CACHE_LIMIT) -> None:
        self.limit = limit
        self.data: OrderedDict[tuple[str, str], str] = OrderedDict()
        self.lock = threading.Lock()

    def get(self, key: tuple[str, str]) -> str | None:
        with self.lock:
            value = self.data.get(key)
            if value is not None:
                self.data.move_to_end(key)
            return value

    def put(self, key: tuple[str, str], value: str) -> None:
        with self.lock:
            self.data[key] = value
            self.data.move_to_end(key)
            while len(self.data) > self.limit:
                self.data.popitem(last=False)

    def clear(self) -> None:
        with self.lock:
            self.data.clear()


IMAGE_CACHE = _ImageCache()


def clear_image_cache() -> None:
    IMAGE_CACHE.clear()


def _image_limits() -> tuple[int, int]:
    names = ('TF_TRAE_AGENT_V3_MAX_IMAGE_BYTES',
             'TF_TRAE_AGENT_V3_MAX_TOTAL_IMAGE_BYTES')
    defaults = (8 * 1024 * 1024, 20 * 1024 * 1024)
    values = []
    for name, default in zip(names, defaults):
        raw = os.environ.get(name) or os.environ.get(name.replace('TF_', ''))
        try:
            value = int(raw) if raw else default
        except ValueError:
            raise AgentV3ImageError(f'{name} must be a positive integer in bytes') from None
        if value <= 0:
            raise AgentV3ImageError(f'{name} must be a positive integer in bytes')
        values.append(value)
    if values[0] > values[1]:
        raise AgentV3ImageError('%s cannot exceed %s' % names)
    return values[0], values[1]


def parse_inline_image(url: object, *, limit: int | None = None
                       ) -> tuple[bytes, str, str]:
    if limit is None:
        limit, _ = _image_limits()
    if not isinstance(url, str) or not url.strip():
        raise AgentV3ImageError('image_url.url must be a non-empty string')
    if not url.startswith('data:'):
        raise AgentV3ImageError(
            'agent-v3 images require inline base64 data URLs '
            '(data:image/png;base64,...); remote URLs are not supported')
    header, sep, encoded = url.partition(',')
    if not sep or not encoded:
        raise AgentV3ImageError('invalid data URL in image')
    m = re.match(r'^data:(image/(?:png|jpeg|webp|gif));base64$',
                 header.strip().lower())
    if not m:
        raise AgentV3ImageError(
            'unsupported image data URL (png/jpeg/webp/gif base64 only)')
    mime = m.group(1)
    if len(encoded) > 4 * ((limit + 2) // 3):
        raise AgentV3ImageError(
            'image size limit exceeded (%d bytes decoded)' % limit)
    try:
        data = base64.b64decode(encoded, validate=True)
    except Exception:  # noqa: BLE001
        raise AgentV3ImageError('invalid base64 data in image') from None
    if not data:
        raise AgentV3ImageError('empty image')
    if len(data) > limit:
        raise AgentV3ImageError(
            'image size limit exceeded (%d bytes decoded)' % limit)
    return data, mime, _IMAGE_MIME_EXT[mime]


def _unwrap_envelope(obj: object) -> dict:
    if not isinstance(obj, dict):
        return {}
    for key in ('Result', 'result', 'data', 'Data'):
        inner = obj.get(key)
        if isinstance(inner, dict) and (
                inner.get('store_infos') or inner.get('upload_hosts')
                or inner.get('success_oids')
                or inner.get('override_resource_id')
                or inner.get('overrideResourceId')):
            return inner
    return obj


def _first_upload_host(upload_hosts: object) -> str:
    if isinstance(upload_hosts, str):
        return upload_hosts
    if isinstance(upload_hosts, list):
        for host in upload_hosts:
            if isinstance(host, str) and host.strip():
                return host.strip()
            if isinstance(host, dict):
                for key in ('host', 'url', 'upload_host', 'domain'):
                    value = host.get(key)
                    if isinstance(value, str) and value.strip():
                        return value.strip()
    return ''


def _find_override_id(obj: object) -> str:
    if isinstance(obj, dict):
        for key in ('override_resource_id', 'overrideResourceId'):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        for val in obj.values():
            found = _find_override_id(val)
            if found:
                return found
    elif isinstance(obj, list):
        for val in obj:
            found = _find_override_id(val)
            if found:
                return found
    return ''


async def upload_image(account: dict, data: bytes, mime: str, *,
                       timeout: float = 60,
                       origin: str | None = None) -> str:
    """按官方 IDE 资源接口上传图片并返回 `image_id`。"""
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise AgentV3ImageError('empty image data')
    data = bytes(data)
    mime = str(mime or '').lower()
    if mime not in _IMAGE_MIME_EXT:
        raise AgentV3ImageError('unsupported image MIME type: %s' % mime)
    uid, _, _ = _device_identity(account)
    cache_key = (uid, hashlib.sha256(data).hexdigest())
    cached = IMAGE_CACHE.get(cache_key)
    if cached:
        return cached
    base = str(origin or os.environ.get('TRAE_AGENT_V3_ORIGIN')
               or AGENT_V3_ORIGIN).rstrip('/')
    headers = build_headers(account, accept='application/json', json_body=True)
    filename = '%s.%s' % (uuid.uuid4(), _IMAGE_MIME_EXT[mime])
    proxy = _proxy_for(account)
    tmo = httpx.Timeout(timeout, connect=5)

    async def post_json(url: str, payload: dict) -> dict:
        async with config.http_client(tmo, proxy=proxy) as hc:
            resp = await hc.post(url, headers=headers, json=payload)
            text = resp.text
        if resp.status_code >= 400:
            raise RuntimeError('image upload URL request failed: HTTP %s %s'
                               % (resp.status_code, text[:200]))
        if not text.strip():
            return {}
        try:
            parsed = json.loads(text)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    try:
        meta = await post_json(base + UPLOAD_URL_PATH,
                               {'targets': [filename], 'biz_type': 'image'})
    except RuntimeError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError('image upload URL request failed: %s' % exc) from exc
    info = _unwrap_envelope(meta)
    stores = info.get('store_infos') or []
    store = stores[0] if isinstance(stores, list) and stores and isinstance(stores[0], dict) else {}
    store_uri = str(store.get('store_uri') or store.get('storeUri') or '').strip()
    auth = str(store.get('auth') or store.get('Authorization') or '').strip()
    session_key = str(info.get('session_key') or info.get('sessionKey') or '').strip()
    override = str(store.get('override_resource_id')
                   or store.get('overrideResourceId')
                   or _find_override_id(info) or '').strip()
    if not store_uri:
        raise RuntimeError('image upload URL response has no store_uri')
    host = _first_upload_host(info.get('upload_hosts') or info.get('uploadHosts'))
    if store_uri.startswith(('http://', 'https://')):
        put_url = store_uri
    else:
        if not host:
            raise RuntimeError('image upload URL response has no upload_hosts')
        if '://' not in host:
            host = 'https://' + host
        put_url = host.rstrip('/') + '/' + store_uri.lstrip('/')
    crc = zlib.crc32(data) & 0xffffffff
    put_headers = {
        'Authorization': auth,
        'Content-CRC32': '%08x' % crc,
        'Content-Type': mime,
    }
    try:
        async with config.http_client(tmo, proxy=proxy) as hc:
            resp = await hc.put(put_url, headers=put_headers, content=data)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError('image upload failed: %s' % exc) from exc
    if resp.status_code >= 400:
        raise RuntimeError('image upload failed: HTTP %s %s'
                           % (resp.status_code, resp.text[:200]))
    # commit 是补充步骤：失败不掩盖已经成功的 PUT。
    try:
        committed = await post_json(base + UPLOAD_COMMIT_PATH, {
            'oids': [store_uri], 'success_oids': [store_uri],
            'session_key': session_key, 'biz_type': 'image',
        })
        override = _find_override_id(committed) or override
    except Exception:  # noqa: BLE001
        pass
    image_id = override or store_uri
    IMAGE_CACHE.put(cache_key, image_id)
    return image_id


# ── 请求体构造 ────────────────────────────────────────────────
def _is_system_role(role: object) -> bool:
    return str(role or '').strip().lower() in ('system', 'developer')


def _part_text(part: object) -> str:
    if isinstance(part, str):
        return part
    if not isinstance(part, dict):
        return ''
    ptype = str(part.get('type') or '').lower()
    if ptype in ('text', 'input_text', 'output_text'):
        val = part.get('text')
        if val is None:
            val = part.get('content')
        return '' if val is None else str(val)
    if 'text' in part and not ptype:
        return str(part.get('text') or '')
    return ''


def _part_image_url(part: object) -> str | None:
    if isinstance(part, str) or not isinstance(part, dict):
        return None
    img = part.get('image_url')
    if isinstance(img, dict) and isinstance(img.get('url'), str):
        return img['url']
    if isinstance(img, str):
        return img
    ptype = str(part.get('type') or '').lower()
    if ptype in ('image_url', 'image', 'input_image') or 'image_url' in part:
        for key in ('url', 'image', 'data'):
            val = part.get(key)
            if isinstance(val, str) and val:
                return val
            if isinstance(val, dict) and isinstance(val.get('url'), str):
                return val['url']
    return None


def _content_parts(content: object) -> list:
    if content is None:
        return []
    if isinstance(content, str):
        return [{'type': 'text', 'text': content}]
    if isinstance(content, list):
        return content
    if isinstance(content, dict):
        return [content]
    return [{'type': 'text', 'text': str(content)}]


def _render_message_parts(content: object, *, current: bool,
                          image_limit: int, image_total_limit: int,
                          image_remaining: int,
                          collected: dict) -> tuple[str, int]:
    pieces = []
    for part in _content_parts(content):
        url = _part_image_url(part)
        if url is not None:
            if current:
                limit = min(image_limit, image_remaining)
                try:
                    data, mime, _ext = parse_inline_image(url, limit=limit)
                except AgentV3ImageError as exc:
                    if image_remaining < image_limit and 'size limit' in str(exc):
                        raise AgentV3ImageError(
                            'agent-v3 image size limit exceeded '
                            '(request total %d bytes)' % image_total_limit
                        ) from None
                    raise
                image_remaining -= len(data)
                collected['images'].append({
                    'data': data, 'mime': mime,
                    'sha256': hashlib.sha256(data).hexdigest(),
                })
                pieces.append('[Image #%d]' % len(collected['images']))
            else:
                pieces.append(HISTORICAL_IMAGE_PLACEHOLDER)
            continue
        text = _part_text(part)
        if text:
            pieces.append(text)
    return '\n'.join(pieces).strip(), image_remaining


def flatten_messages(messages: object, *, image_limit: int | None = None,
                     image_total_limit: int | None = None
                     ) -> tuple[str, list[dict], str]:
    """把 OpenAI messages 压平成 `(prompt, current_images, system_prompt)`。

    只有末尾连续的 `role=user` 段算当前轮：其中的内联图片会被收集上传；
    更早轮次 / assistant / tool 消息里的图片只留占位，避免把旧图重发。
    """
    if image_limit is None or image_total_limit is None:
        lim, total = _image_limits()
        image_limit = lim if image_limit is None else image_limit
        image_total_limit = total if image_total_limit is None else image_total_limit
    if not isinstance(messages, list):
        raise AgentV3Error('messages must be an array')
    turn_start = len(messages)
    if messages:
        last = messages[-1]
        last_role = str((last or {}).get('role') or '').strip().lower() \
            if isinstance(last, dict) else ''
        if last_role == 'user':
            turn_start = len(messages) - 1
            while turn_start > 0:
                prev = messages[turn_start - 1]
                if isinstance(prev, dict) and \
                        str(prev.get('role') or '').strip().lower() == 'user':
                    turn_start -= 1
                else:
                    break
    call_names: dict[str, str] = {}
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        for call in msg.get('tool_calls') or []:
            if not isinstance(call, dict):
                continue
            fn = call.get('function') if isinstance(call.get('function'), dict) else {}
            if call.get('id') and fn.get('name'):
                call_names[str(call['id'])] = str(fn['name'])
    collected: dict[str, list] = {'images': []}
    remaining = image_total_limit
    blocks: list[str] = []
    system_texts: list[str] = []
    seen_non_system = False
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        role = str(msg.get('role') or 'user').strip().lower()
        content = msg.get('content')
        if _is_system_role(role):
            text, _ = _render_message_parts(
                content, current=False, image_limit=image_limit,
                image_total_limit=image_total_limit,
                image_remaining=remaining, collected=collected)
            if text:
                system_texts.append(text)
            continue
        seen_non_system = True
        is_current = turn_start <= idx < len(messages)
        if role == 'user':
            text, remaining = _render_message_parts(
                content, current=is_current, image_limit=image_limit,
                image_total_limit=image_total_limit,
                image_remaining=remaining, collected=collected)
            blocks.append('User: ' + text)
        elif role == 'assistant':
            text, _ = _render_message_parts(
                content, current=False, image_limit=image_limit,
                image_total_limit=image_total_limit,
                image_remaining=remaining, collected=collected)
            out = 'Assistant: ' + text if text else 'Assistant:'
            for call in msg.get('tool_calls') or []:
                if not isinstance(call, dict):
                    continue
                fn = call.get('function') if isinstance(call.get('function'), dict) else {}
                name = str(fn.get('name') or call.get('name') or '').strip()
                args = fn.get('arguments')
                if isinstance(args, (dict, list)):
                    args = json.dumps(args, ensure_ascii=False)
                args = '' if args is None else str(args)
                cid = str(call.get('id') or '')
                out += ('\n[Assistant called tool %s (call_id=%s) with arguments: %s]'
                        % (name, cid, args))
            blocks.append(out)
        elif role in ('tool', 'function'):
            text, _ = _render_message_parts(
                content, current=False, image_limit=image_limit,
                image_total_limit=image_total_limit,
                image_remaining=remaining, collected=collected)
            cid = str(msg.get('tool_call_id') or '')
            name = str(msg.get('name') or call_names.get(cid) or '').strip()
            label = 'Tool result (call_id=%s%s)' % (
                cid, (', name=' + name) if name else '')
            blocks.append(label + ':\n' + text)
        else:
            text, _ = _render_message_parts(
                content, current=False, image_limit=image_limit,
                image_total_limit=image_total_limit,
                image_remaining=remaining, collected=collected)
            blocks.append('%s: %s' % (role or 'user', text))
    if not seen_non_system or not blocks:
        raise AgentV3Error('messages must contain a non-system message')
    return '\n\n'.join(blocks), collected['images'], '\n\n'.join(system_texts)


def _tool_specs(payload: dict) -> tuple[list[dict], dict[str, list[str]], list[str]]:
    tools = payload.get('tools')
    choice = payload.get('tool_choice')
    choice_name = None
    if isinstance(choice, str):
        low = choice.strip().lower()
        if low == 'none':
            return [], {}, []
        if low not in ('', 'auto', 'required', 'any'):
            choice_name = choice.strip()
    elif isinstance(choice, dict):
        fn = choice.get('function') if isinstance(choice.get('function'), dict) else choice
        choice_name = str(fn.get('name') or '').strip() or None
    specs: list[dict] = []
    names: list[str] = []
    seen: set[str] = set()
    if isinstance(tools, list):
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            fn = tool.get('function') if isinstance(tool.get('function'), dict) else tool
            name = str(fn.get('name') or '').strip()
            if not name or name in seen or (choice_name and name != choice_name):
                continue
            desc = str(fn.get('description') or '')
            params = fn.get('parameters')
            if params is None:
                params = {'type': 'object', 'properties': {}}
            if isinstance(params, str):
                try:
                    json.loads(params)
                    schema = params
                except Exception:  # noqa: BLE001
                    schema = json.dumps({'type': 'object', 'properties': {}})
            else:
                schema = json.dumps(params, ensure_ascii=False)
            specs.append({
                'name': name, 'full_label': 'client_' + name,
                'description': desc, 'input_schema': schema,
            })
            names.append(name)
            seen.add(name)
    if not specs:
        return [], {}, []
    return ([{'server_name': 'client', 'defer_loading_server_name': 'client',
              'tools': specs}], {'client': names}, names)


# ── 会话 ID（按 scope + 显式会话/首条 user 稳定派生，可轮换）─────
_CONV_LOCK = threading.Lock()
_CONV_SALTS: OrderedDict[str, str] = OrderedDict()
_CONV_SALT_LIMIT = 4096


def _first_user_basis(messages: object, explicit_session: str | None = None,
                      scope: str = '') -> str:
    if explicit_session:
        return 'agent-v3-session|%s|%s' % (str(scope or ''), str(explicit_session))
    first = ''
    if isinstance(messages, list):
        for msg in messages:
            if not isinstance(msg, dict) or \
                    str(msg.get('role') or '').lower() != 'user':
                continue
            content = msg.get('content')
            if isinstance(content, str) and content.strip():
                first = content.strip()
                break
            if isinstance(content, list):
                parts = []
                for part in content:
                    if isinstance(part, str):
                        parts.append(part)
                    elif isinstance(part, dict):
                        text = _part_text(part)
                        if text:
                            parts.append(text)
                        else:
                            url = _part_image_url(part)
                            if url:
                                parts.append('[image:%s]' % hashlib.sha256(
                                    str(url).encode('utf-8')).hexdigest()[:16])
                first = '\n'.join(parts).strip()
                if first:
                    break
            elif isinstance(content, dict):
                first = (_part_text(content)
                         or str(content.get('content') or '')).strip()
                if first:
                    break
    if not first:
        head = messages[:1] if isinstance(messages, list) and messages else messages
        first = json.dumps(head, ensure_ascii=False, sort_keys=True)
    return 'agent-v3-first|%s|%s' % (str(scope or ''), first)


def _conversation_key(messages: object, explicit_session: str | None,
                      scope: str) -> str:
    return _first_user_basis(messages, explicit_session, scope)


def effective_scope(scope: str, messages: object,
                    explicit_session: str | None = None) -> str:
    key = _conversation_key(messages, explicit_session, scope)
    with _CONV_LOCK:
        salt = _CONV_SALTS.get(key)
    base = str(scope or '')
    return base + (('|conv=%s' % salt) if salt else '')


def rotate_conversation(messages: object, explicit_session: str | None = None,
                        scope: str = '') -> None:
    """某条会话在 agent-v3 上撞 4011 时换一份盐 → 新 conversation_id。"""
    key = _conversation_key(messages, explicit_session, scope)
    with _CONV_LOCK:
        while len(_CONV_SALTS) >= _CONV_SALT_LIMIT:
            _CONV_SALTS.popitem(last=False)
        _CONV_SALTS[key] = uuid.uuid4().hex[:16]
        _CONV_SALTS.move_to_end(key)


def derive_conversation_id(messages: object, explicit_session: str | None = None,
                           scope: str = '') -> str:
    basis = _first_user_basis(messages, explicit_session=explicit_session,
                              scope=scope)
    raw = bytearray(hashlib.sha256(basis.encode('utf-8')).digest()[:16])
    raw[6] = (raw[6] & 0x0f) | 0x40
    raw[8] = (raw[8] & 0x3f) | 0x80
    h = bytes(raw).hex()
    return '%s-%s-%s-%s-%s' % (h[:8], h[8:12], h[12:16], h[16:20], h[20:32])


def _render_variables(uid: str, device_id: str, model_key: str, prompt: str,
                      system_prompt: str, now: datetime.datetime | None = None
                      ) -> dict[str, Any]:
    now = now or datetime.datetime.now(
        datetime.timezone(datetime.timedelta(hours=8)))
    weekday = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday',
               'Saturday', 'Sunday'][now.weekday()]
    return {
        'agent_name': 'Agent',
        'agent_type': 'solo_agent',
        'is_solo_mode': True,
        'is_in_chat_mode': False,
        'is_in_plan_v2': True,
        'finish_tool_name': 'finish',
        'response_can_be_text': True,
        'native_function_call': True,
        'is_auto_mode': False,
        'powered_by': model_key,
        'date': now.strftime('%Y-%m-%d'),
        # 同一天内固定到零点，避免每秒变化的 current_time 破坏前缀缓存。
        'current_time': now.strftime('%Y%m%d') + ' 00:00:00, ' + weekday,
        'user_timezone': 'Asia/Shanghai',
        'workspace_folder': '',
        'workspace_folders': '',
        'workspace_rule': '',
        'global_rule': '',
        'left_turns': None,
        'enable_multi_agent_reader': False,
        'sub_agents': None,
        'parent_agent_instruction': None,
        'user_auto_run_prompt': None,
        'custom_agent_prompt': system_prompt or None,
        'system_type': 'Windows',
        'locale': 'zh-cn',
        'language_settings': 'zh-cn',
        'environment_context': '',
        'os_version': 'Windows 11 Pro',
        'available_commands': None,
        'actived_environments': '',
        'supported_environments': '',
        'init_env_enabled': 'true',
        'has_terminal_info': True,
        'max_terminals_count': 5,
        'available_terminals_count': 0,
        'available_terminals': (
            '<available_terminal>\nNo available terminals. Running command '
            'will automatically create a new terminal.\n</available_terminal>'),
        'terminal_shell_type': 'powershell7+',
        'memory_info': None,
        'project_chat_memory_folder': '',
        'chat_memory_folder': '',
        'project_id_for_chat_memory': '',
        'enable_chat_memory_with_history': False,
        'enable_todo_list': True,
        'empty_todo_list': True,
        'current_filename': '',
        'brand': 'Trae',
        'hash_workspace': False,
        'hash_code': 0,
        'hash_file': 0,
        'hash_folder': 0,
        'is_command': False,
        'identifier': '',
        'is_inline_chat': False,
        'badge_clickable': True,
        'workspace_path': '',
        'file_path': None,
        'is_workspace_folder_changed': False,
        'is_worktree': False,
        'home_dir': '',
        'unique_user_id': device_id or uid,
        'workspace_id': '',
        'user_data_dir': '',
        'skills_dir': None,
        'vm_session_base_dir': None,
        'work_dir': None,
        'upload_dir': None,
        'design_libraries_dir': None,
        'enable_terminal_tool': None,
        'enable_plan_mode': None,
        'language': '',
        'raw_input': prompt,
        'input': prompt,
        'doc_type': '',
        'sandbox_mode_enabled': 'true',
        'sandbox_filesystem_config': '',
        'sandbox_network_config': None,
        'ralph_loop_context': None,
        'is_scheduled_task': None,
    }


async def build_task_body(account: dict, payload: dict, model_key: str, *,
                          effort: str | None = None,
                          uploader: Any = None,
                          now: datetime.datetime | None = None,
                          session_scope: str = '',
                          explicit_session: str | None = None,
                          conversation_id: str | None = None,
                          session_id: str | None = None,
                          provider: str | None = None) -> dict:
    """构造 `create_agent_task` 请求体（当前轮图片会上传）。

    `provider` 非空时按**自定义模型**形态发送（`is_custom_model: true` +
    `provider: <id>`）：上游此时不查「预置配置表」，而是按
    `provider + 模型名` 解析——这是客户端目录里那些**上游还没登记成预置配置**
    的新模型（`glm-5.3` / `glm-5.4` / `kimi-k3` / `qwen4-max` …）唯一能出字的
    形态。provider 怎么选见 `custom_models`。
    """
    if not isinstance(payload, dict):
        raise AgentV3Error('payload must be an object')
    token = _account_token(account)
    if not token and not _account_cookie(account):
        raise AgentV3Error('account access token is empty')
    uid, device_id, _ = _device_identity(account)
    prompt, images, system_prompt = flatten_messages(payload.get('messages'))
    image_ids: list[str] = []
    if images:
        upload = uploader or upload_image
        for image in images:
            result = upload(account, image['data'], image['mime'])
            if asyncio.iscoroutine(result):
                result = await result
            image_id = str(result or '').strip()
            if not image_id:
                raise RuntimeError('image upload returned an empty image_id')
            image_ids.append(image_id)
    user_messages: list[dict] = [{'type': 'text', 'text_content': prompt}]
    query_items: list[dict] = [{'type': 'text', 'data': {'content': prompt}}]
    for image_id in image_ids:
        user_messages.append({'type': 'image', 'image_id': image_id})
        query_items.append({'type': 'image', 'data': {'image_id': image_id}})
    query = json.dumps(query_items, ensure_ascii=False)
    tool_servers, tool_names, _ = _tool_specs(payload)
    raw_rules = []
    if system_prompt:
        raw_rules.append({'file_path': 'SYSTEM_INSTRUCTIONS.md',
                          'content': system_prompt,
                          'rule_type': 'always_apply'})
    messages = payload.get('messages')
    scope = effective_scope(session_scope, messages, explicit_session)
    conv_id = conversation_id or derive_conversation_id(
        messages, explicit_session=explicit_session, scope=scope)
    variables = _render_variables(uid, device_id, model_key, prompt,
                                  system_prompt, now=now)
    body = {
        'agent_id': None,
        'tunnel_id': None,
        'is_custom_model': bool(provider),
        'provider': str(provider or ''),
        'conversation_id': conv_id,
        'session_id': str(session_id or uuid.uuid4().hex[:24]),
        'user_id': uid,
        'device_id': device_id,
        'ide_version': (os.environ.get('TF_TRAE_AGENT_V3_IDE_VERSION')
                        or os.environ.get('TRAE_AGENT_V3_IDE_VERSION')
                        or V3_CLIENT_VERSION).strip(),
        'plugin_channel': 'stable_cn',
        'agent_type': 'solo_agent',
        'function': 'solo_agent',
        'config_name': model_key,
        'model_name': model_key,
        'config_source': 1,
        'agent_version': 'v3',
        'mode_type': 2,
        'is_solo_mode': True,
        'session_type': 'side_chat',
        'permission_profile_id': 'auto_approval',
        'extra': {'auth_token': token, 'user_scope': 'marscode'},
        'query': query,
        'user_input': {
            'id': uuid.uuid4().hex[:24],
            'messages': user_messages,
            'query': query,
        },
        'history_id_list': [],
        'missing_history': None,
        # Trae CN 2026-12-26 起要求 available_tool_list >= 10 项（官方 3.4.44
        # 客户端带 113 个内置工具）。空数组会 403 4011 access_rejected [U002]。
        # 真实工具仍走 mcp_tool_list / mcp_tool_name；这里补占位槽满足准入门槛。
        # 见 misakano7545/traework2api-panel#44。
        'available_tool_list': ['__trae_client_tool_slot_%d' % _i
                                 for _i in range(16)],
        'mcp_tool_list': tool_servers,
        'mcp_tool_name': tool_names,
        'render_context': {
            'variables': json.dumps(variables, ensure_ascii=False),
            'references': {},
        },
        'request_seq': 1,
        'queue_id': None,
        'custom_agent_list': [],
        'custom_subagent_info': {},
        'extra_config': {
            'disable_parallel_agent': True,
            'enable_todo_list': True,
            'enable_core_memory': False,
            'enable_ask_user_question_tool_user_config': True,
            'enable_init_command_user_config': False,
            'enable_chat_memory_user_config': False,
            'enable_cloud_memory_client_config': False,
            'disable_exit_plan_mode_tool': True,
            'visible_session_ids': None,
            'hooks_configured': False,
        },
        'skill_list': [],
        'skill_list_changed': False,
        'access_type': 0,
        'is_remote_req': False,
        'mcp_folder_base_path': '',
        'enable_decouple_model_extra_config': True,
        'history_message_limit': 600,
        'raw_rules': raw_rules,
    }
    if effort:
        body['reasoning_effort_level'] = str(effort)
    return body


async def open_task(account: dict, body_bytes: bytes, *, timeout: float = 180,
                    origin: str | None = None,
                    encrypt_kwargs: dict | None = None) -> httpx.Response:
    """加密并 POST `create_agent_task`，返回未读取的 SSE 响应。"""
    enc = encrypt_payload(body_bytes, **(encrypt_kwargs or {}))
    headers = build_headers(account, enc['request_pin'], enc['requested_at'])
    base = str(origin or os.environ.get('TRAE_AGENT_V3_ORIGIN')
               or AGENT_V3_ORIGIN).rstrip('/')
    proxy = _proxy_for(account)
    tmo = httpx.Timeout(timeout, connect=5)
    async with config.http_client(tmo, proxy=proxy) as client:
        request = client.build_request(
            'POST', base + TASK_PATH, headers=headers,
            content=enc['body'].encode('ascii'))
        try:
            response = await client.send(request, stream=True)
        except httpx.HTTPError as exc:
            raise AgentV3Error(f'agent-v3 上游不可达：{exc}') from exc
        if response.status_code >= 400:
            text = (await response.aread()).decode('utf-8', errors='replace')
            await response.aclose()
            from . import client as _client
            raise _client._http_error(response.status_code, text)
        return response


# ── SSE 解析 ────────────────────────────────────────────────
class _IdleTimeout(Exception):
    pass


async def _iter_lines(response: httpx.Response,
                      idle_timeout: float = IDLE_TIMEOUT) -> AsyncIterator[str]:
    iterator = response.aiter_lines().__aiter__()
    while True:
        try:
            if idle_timeout and idle_timeout > 0:
                line = await asyncio.wait_for(iterator.__anext__(), idle_timeout)
            else:
                line = await iterator.__anext__()
        except StopAsyncIteration:
            return
        except asyncio.TimeoutError:
            raise _IdleTimeout(f'{int(idle_timeout)} 秒无数据') from None
        yield line


async def iter_events(response: httpx.Response,
                      idle_timeout: float = IDLE_TIMEOUT
                      ) -> AsyncIterator[tuple[str, Any]]:
    event: str | None = None
    data_lines: list[str] = []
    saw_event = False
    try:
        async for raw_line in _iter_lines(response, idle_timeout):
            line = str(raw_line or '').rstrip('\r\n')
            if line == '':
                if event is not None or data_lines:
                    name = event or ''
                    raw = '\n'.join(data_lines)
                    event, data_lines, saw_event = None, [], False
                    try:
                        data = json.loads(raw) if raw.strip() else {}
                    except Exception:  # noqa: BLE001
                        data = raw
                    yield name, data
                continue
            if line.startswith(':'):
                continue
            if line.startswith('event:'):
                saw_event = True
                event = line[6:].strip()
            elif line.startswith('data:'):
                data_lines.append(line[5:].lstrip(' '))
            elif (not saw_event and not data_lines
                  and line.strip().startswith('{')):
                data_lines.append(line.strip())
    except _IdleTimeout as exc:
        yield 'error', {'code': 'idle_timeout', 'message': f'上游 {exc}'}
        return
    if event is not None or data_lines:
        name = event or ''
        raw = '\n'.join(data_lines)
        try:
            data = json.loads(raw) if raw.strip() else {}
        except Exception:  # noqa: BLE001
            data = raw
        yield name, data


def _merge_tool_args(fragments: list) -> dict:
    acc: dict[str, dict] = {}
    order: list[str] = []
    for fragment in fragments:
        obj = fragment
        if isinstance(obj, str):
            try:
                obj = json.loads(obj)
            except Exception:  # noqa: BLE001
                continue
        if not isinstance(obj, dict):
            continue
        for key, val in obj.items():
            if key not in acc:
                acc[key] = {'s': '', 'raw': None, 'str': False}
                order.append(key)
            slot = acc[key]
            if isinstance(val, str):
                if val == '':
                    continue
                slot['str'] = True
                cur = slot['s']
                if cur and val.startswith(cur):
                    slot['s'] = val
                else:
                    slot['s'] += val
            else:
                slot['raw'] = val
    if not order:
        for fragment in reversed(fragments):
            try:
                parsed = json.loads(str(fragment))
            except Exception:  # noqa: BLE001
                continue
            if isinstance(parsed, dict):
                return parsed
        return {}
    out = {}
    for key in order:
        slot = acc[key]
        if slot['str']:
            out[key] = slot['s']
        elif slot['raw'] is not None:
            out[key] = slot['raw']
    return out


def _plain_name(name: object) -> str:
    return re.sub(r'[\s_.-]+', '', str(name or '')).lower()


def _unwrap_tool_call(tool_name: str, args_obj: dict,
                      allowed_names: set[str] | None = None
                      ) -> tuple[str, dict]:
    name = str(tool_name or '').strip()
    args = args_obj if isinstance(args_obj, dict) else {}
    if name == 'run_mcp' and isinstance(args_obj, dict):
        inner = args_obj.get('tool_name') or args_obj.get('name')
        if inner:
            inner_name = str(inner).strip()
            if (allowed_names and inner_name not in allowed_names
                    and inner_name.startswith('client_')
                    and inner_name[7:] in allowed_names):
                inner_name = inner_name[7:]
            inner_args = args_obj.get('args')
            if inner_args is None:
                inner_args = args_obj.get('arguments')
            if isinstance(inner_args, str):
                try:
                    inner_args = json.loads(inner_args)
                except Exception:  # noqa: BLE001
                    inner_args = {'arguments': inner_args}
            return inner_name, inner_args if isinstance(inner_args, dict) else {}
    if allowed_names and name not in allowed_names:
        plain = _plain_name(name)
        matches = [item for item in allowed_names if _plain_name(item) == plain]
        if len(matches) == 1:
            return matches[0], args
    return name, args


def _nonneg_int(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        if value != value or value in (float('inf'), float('-inf')):
            return None
        return int(value) if value >= 0 and value.is_integer() else None
    if isinstance(value, str):
        try:
            number = int(value.strip(), 10)
        except ValueError:
            return None
        return number if number >= 0 else None
    return None


def _usage_frame(data: dict) -> dict | None:
    src = data.get('usage') if isinstance(data.get('usage'), dict) else data
    prompt = _nonneg_int(src.get('prompt_tokens'))
    if prompt is None:
        prompt = _nonneg_int(src.get('input_tokens'))
    completion = _nonneg_int(src.get('completion_tokens'))
    if completion is None:
        completion = _nonneg_int(src.get('output_tokens'))
    if prompt is None and completion is None:
        return None
    out: dict[str, Any] = {
        'prompt_tokens': prompt or 0,
        'completion_tokens': completion or 0,
        'total_tokens': (prompt or 0) + (completion or 0),
    }
    for key in ('cache_creation_input_tokens', 'cache_read_input_tokens',
                'cached_tokens', 'prompt_cache_hit_tokens',
                'prompt_cache_miss_tokens'):
        value = _nonneg_int(src.get(key))
        if value is not None:
            out[key] = value
    pdet = src.get('prompt_tokens_details')
    if isinstance(pdet, dict):
        out['prompt_tokens_details'] = {
            k: v for k, v in pdet.items()
            if _nonneg_int(v) is not None
        }
    cdet = src.get('completion_tokens_details')
    if isinstance(cdet, dict):
        out['completion_tokens_details'] = {
            k: v for k, v in cdet.items()
            if _nonneg_int(v) is not None
        }
    reasoning = _nonneg_int(src.get('reasoning_tokens'))
    if reasoning is not None:
        out['completion_tokens_details'] = {
            **out.get('completion_tokens_details', {}),
            'reasoning_tokens': reasoning,
        }
    credit = src.get('credit')
    if isinstance(credit, (int, float)) and not isinstance(credit, bool):
        out['credit'] = float(credit)
    return out


def _merge_usage(frames: list[dict]) -> dict | None:
    if not frames:
        return None
    # 同一轮里多次调用模型：prompt 相同的是重复/同一基数，只保留变化的那些。
    each = [u for i, u in enumerate(frames)
            if i + 1 >= len(frames)
            or u.get('prompt_tokens') != frames[i + 1].get('prompt_tokens')]
    if not each:
        each = [frames[-1]]
    if len(each) < 2:
        return each[0]
    first = dict(each[0])
    written = sum(int(u.get('completion_tokens') or 0) for u in each)
    thought = sum(int((u.get('completion_tokens_details') or {}).get(
        'reasoning_tokens') or 0) for u in each)
    first['completion_tokens'] = written
    first['total_tokens'] = int(first.get('prompt_tokens') or 0) + written
    if thought:
        details = dict(first.get('completion_tokens_details') or {})
        details['reasoning_tokens'] = thought
        first['completion_tokens_details'] = details
    return first


_FINISH_MAP = {
    'end_turn': 'stop', 'stop': 'stop', 'stop_sequence': 'stop',
    'tool_use': 'tool_calls', 'tool_calls': 'tool_calls',
    'max_tokens': 'length', 'length': 'length',
    'content_filter': 'content_filter',
}


def error_fields(data: Any) -> tuple[Any, str]:
    """从扁平或嵌套的 Trae 错误体里读业务码与消息。"""
    if not isinstance(data, dict):
        return None, str(data or '')
    error = data.get('error')
    nested = error if isinstance(error, dict) else {}
    code = data.get('code')
    if code in (None, ''):
        code = data.get('Code')
    if code in (None, ''):
        code = nested.get('code')
    if code in (None, ''):
        code = nested.get('Code')
    message = (data.get('message') or data.get('msg') or data.get('Message')
               or nested.get('message') or nested.get('msg')
               or (error if isinstance(error, str) else ''))
    return code, str(message or '')


def is_u002(code: Any, message: Any) -> bool:
    """4011 也承载显式准入拒绝；只有 4011 + access_rejected [U002] 才算。"""
    return (str(code) == '4011' and isinstance(message, str)
            and bool(re.match(r'\s*access_rejected\s*\[U002\](?:\s|$)',
                              message, re.I)))


def is_model_config_missing(data: Any) -> bool:
    """是不是「模型配置找不到」——`4023 model config not found for X`。

    与 `4023 model is unknown`（走错通道）不同：这是**模型没被登记成预置
    配置**，换通道没用，得改走自定义模型形态（见 `custom_models`）。
    """
    if isinstance(data, dict):
        code = data.get('code')
        if code is None:
            code = data.get('Code')
        error = data.get('error')
        nested = error if isinstance(error, dict) else {}
        if code in (None, ''):
            code = nested.get('code')
        message = (data.get('message') or data.get('msg')
                   or data.get('Message') or nested.get('message') or '')
    else:
        code = None
        message = str(data or '')
    try:
        is_4023 = int(code) == 4023  # type: ignore[arg-type]
    except (TypeError, ValueError):
        is_4023 = False
    text = str(message or '').lower()
    return is_4023 and ('model config not found' in text
                        or 'unavailable for current mode' in text)


async def custom_provider_for(account: dict, model: str, *,
                              realm: str = 'cn') -> str:
    """给「不是预置配置」的模型找一个可用 provider（找不到返回空串）。"""
    from . import custom_models
    try:
        data = await custom_models.registry(account, realm=realm)
    except Exception:  # noqa: BLE001 —— 注册表拿不到就退回内置家族表
        data = {}
    return custom_models.provider_for(model, data)


def _error_frame(data: Any, default: str = 'Trae agent 任务返回错误') -> dict:
    if isinstance(data, dict):
        code, message = error_fields(data)
        if not message:
            message = default
    else:
        code = None
        message = str(data or default)
    return {'code': code, 'message': str(message)}


async def iter_chat_events(response: httpx.Response, *,
                           allowed_names: object = (),
                           idle_timeout: float = IDLE_TIMEOUT
                           ) -> AsyncIterator[tuple[str, Any]]:
    """把 agent-v3 SSE 转成本仓 `chat.py` 认识的内部事件。

    产出 `output`（response / reasoning_content / tool_calls）、`token_usage`、
    `done` 或 `error`；bookkeeping 事件（task_created / model_config /
    agent_status 等）直接跳过。错误会在第一帧可能的时间以 `error` 返回，
    方便适配器在客户端收到任何字节前回退到 llm_utils_chat。
    """
    declared = {str(t or '').strip() for t in (allowed_names or ()) if str(t or '').strip()}
    calls: OrderedDict[str, dict] = OrderedDict()
    usage_frames: list[dict] = []
    finish_reason = ''
    done = False
    saw_text = False
    task_completion: bool | None = None
    first_event = True

    async for event, data in iter_events(response, idle_timeout):
        if first_event:
            first_event = False
            if not event and isinstance(data, str) and data.lstrip().startswith('{'):
                try:
                    data = json.loads(data)
                except Exception:  # noqa: BLE001
                    pass
        if event == 'error' or (
                not event and isinstance(data, dict)
                and (data.get('code') is not None or data.get('error') is not None)
                and not data.get('thought') and not data.get('content')):
            yield 'error', _error_frame(data)
            return
        if not isinstance(data, dict):
            continue
        if event == 'thought':
            reasoning = data.get('reasoning_content')
            thought = data.get('thought')
            if isinstance(reasoning, str) and reasoning:
                yield 'output', {'reasoning_content': reasoning}
            if isinstance(thought, str) and thought:
                saw_text = True
                yield 'output', {'response': thought}
            continue
        if event in ('output', 'message'):
            reasoning = data.get('reasoning_content')
            text = data.get('response') or data.get('content')
            if isinstance(reasoning, str) and reasoning:
                yield 'output', {'reasoning_content': reasoning}
            if isinstance(text, str) and text:
                saw_text = True
                yield 'output', {'response': text}
            continue
        if event == 'tool_call':
            tcid = str(data.get('toolcall_id') or data.get('tool_call_id')
                       or data.get('toolCallId') or '').strip()
            name = str(data.get('tool_name') or data.get('name') or '').strip()
            agent_run_id = str(data.get('agent_run_id') or '')
            if not tcid and not name:
                continue
            key = tcid or ('name:' + name)
            slot = calls.get(key)
            if slot is None:
                slot = {
                    'id': tcid or ('call_' + uuid.uuid4().hex[:24]),
                    'name': name, 'agent_run_id': agent_run_id,
                    'fragments': [],
                }
                calls[key] = slot
            if name:
                slot['name'] = name
            if agent_run_id:
                slot['agent_run_id'] = agent_run_id
            args = data.get('arguments')
            if args is not None and args != '':
                slot['fragments'].append(args)
            elif data.get('args') is not None:
                slot['fragments'].append(data.get('args'))
            continue
        if event == 'token_usage':
            frame = _usage_frame(data)
            if frame:
                usage_frames.append(frame)
            continue
        if event == 'turn_completion':
            done = True
            if 'task_completion' in data:
                task_completion = bool(data.get('task_completion'))
            reason = str(data.get('finish_reason')
                         or data.get('stop_reason') or '').strip().lower()
            if reason in _FINISH_MAP:
                finish_reason = _FINISH_MAP[reason]
            continue
        if event in ('done', 'chat_done'):
            done = True
            reason = str(data.get('finish_reason')
                         or data.get('stop_reason') or '').strip().lower()
            if reason:
                finish_reason = _FINISH_MAP.get(reason, reason)
            continue
        # task_created / model_config / agent_status / context_usage / history /
        # metadata / timing_cost / progress_notice：bookkeeping 忽略。

    if not done:
        yield 'error', {
            'code': 'stream_truncated',
            'message': "Trae's agent task ended before its turn did",
        }
        return

    out_calls: list[dict] = []
    for slot in calls.values():
        raw_args = _merge_tool_args(slot['fragments'])
        name, args = _unwrap_tool_call(slot['name'], raw_args, declared or None)
        if not name:
            continue
        out_calls.append({
            'index': len(out_calls),
            'id': slot['id'] or ('call_' + uuid.uuid4().hex[:24]),
            'type': 'function',
            'function': {
                'name': name,
                'arguments': json.dumps(args, ensure_ascii=False),
            },
        })
    if out_calls:
        yield 'output', {'tool_calls': out_calls}
        usage = _merge_usage(usage_frames)
        if usage:
            yield 'token_usage', usage
        final_finish = finish_reason or 'tool_calls'
        if final_finish not in ('length', 'tool_calls'):
            final_finish = 'tool_calls'
        yield 'done', {'finish_reason': final_finish}
        return
    if not saw_text:
        yield 'error', {
            'code': None,
            'message': (
                "Trae's agent task ended its turn unfinished, with nothing said"
                if task_completion is False
                else "Trae's agent task answered nothing"),
        }
        return
    usage = _merge_usage(usage_frames)
    if usage:
        yield 'token_usage', usage
    yield 'done', {'finish_reason': finish_reason or 'stop'}
