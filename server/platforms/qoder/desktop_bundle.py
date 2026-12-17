"""登录器上传的 Qoder CLI 凭据 → 网关导入行（只读、纯标准库）。

Qoder 官方客户端有两套本地凭据：

  · 桌面 App（Electron）：`%APPDATA%\\com.qoder[.cn].app.stable\\auth.v1.dat`
    —— Chromium `v10` 载荷，密钥由 **DPAPI** 保护在 `Local State` 里。DPAPI
    绑定用户配置文件，换一台机器就解不开，所以远程服务端拿不到它——这条路
    继续走「在本机装登录器」之外的网页设备码登录，不做文件上传。
  · CLI / 官方 CLI 形态：`~/.qoder[.cn]/.auth/user[.<profile>]`
    —— AES-128-CBC，key = iv = 同目录 `machine_id` 的前 16 字节；也兼容
    明文 `{` 开头的旧形态。这条**可以**跨机器解密：客户端把 `user*` 与
    `machine_id` 一起发上来即可。

本模块只负责第二类：把上传文件还原成 `/accounts/import` 能吃的账号行。
真正落盘、去重与区域口径仍在内置网关里（`_vendor/qoder_accounts.py`）。

文件名约定（manifest 里写、客户端原样回传）：

    cn.user / cn.machine_id        国内版 `~/.qoder-cn/.auth`（含 VPC 实例目录）
    intl.user / intl.machine_id    国际版 `~/.qoder/.auth`

区域写在名字里，是因为上传只带**文件名**；同一台机器上双区可能各有一份
`user`，光看内容（明文里的 domain 不一定有）不足以稳定区分。
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json

from .. import bundle
from ._vendor.qoder_sign import aes_cbc_decrypt

REALMS = ('cn', 'intl')


def _secret_keys(blobs: dict[str, list[bytes]], realm: str) -> list[str]:
    """同一区域上传的 `machine_id`（可能有多份：主目录 + VPC 实例）。"""
    out: list[str] = []
    for raw in blobs.get(f'{realm}.machine_id', ()):
        text = raw.decode('utf-8-sig', errors='ignore').strip()
        if text and text not in out:
            out.append(text)
    return out


def _decode_user(raw: bytes, secrets: list[str]) -> dict | None:
    """一份 `user` / `user.<profile>` → 明文 UserInfo；解不开返回 None。"""
    text = raw.decode('utf-8-sig', errors='ignore').strip()
    if not text:
        return None
    if text.startswith('{'):
        try:
            data = json.loads(text)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    try:
        cipher = base64.b64decode(text, validate=True)
    except (ValueError, TypeError, binascii.Error):
        return None
    for secret in secrets:
        key = secret[:16].encode('utf-8')
        if len(key) != 16:
            continue
        try:
            plain = aes_cbc_decrypt(cipher, key, key)
            data = json.loads(plain.decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            continue
        if isinstance(data, dict):
            return data
    return None


def _row(data: dict, realm: str, domain: str) -> dict | None:
    token = str(data.get('access_token') or data.get('accessToken') or '').strip()
    if not token:
        return None
    uid = str(data.get('uid') or data.get('user_id') or '').strip()
    if not uid:
        # 与 Trae 的临时 token 同理：没有 uid 时用 token 摘要派生，重复导入
        # 命中同一个账号，而不是每次多出一个空号。
        uid = 'd-' + hashlib.sha256(token.encode('utf-8')).hexdigest()[:24]
    return {
        'uid': uid,
        'nickname': str(data.get('name') or data.get('nickname') or '').strip(),
        'accessToken': token,
        'refreshToken': str(data.get('refresh_token')
                            or data.get('refreshToken') or '').strip(),
        # 网关的 `normalise_import_row` 会自己归一化 0 / 缺失为导入时刻 +1h。
        'expiresAt': data.get('expire_time') or data.get('expiresAt') or 0,
        'realm': realm,
        'domain': domain,
        'platform': 'CLI',
        'source': 'desktop-app',
        'userType': str(data.get('user_type') or data.get('userType') or ''),
        'organizationId': str(data.get('organization_id')
                              or data.get('organizationId') or ''),
        'organizationName': str(data.get('organization_name')
                                or data.get('organizationName') or ''),
    }


def rows(files: object) -> list[dict]:
    """上传的 Qoder CLI 文件 → 网关导入行（按 uid 去重，可多账号）。"""
    blobs = bundle.read(files)

    # 延迟导入：`qoder_accounts` 会拉起整个网关模块，只有这条导入路径需要。
    from ._vendor.qoder_accounts import REALM_CONFIGS  # noqa: PLC0415

    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for realm in REALMS:
        users = blobs.get(f'{realm}.user', ())
        if not users:
            continue
        secrets = _secret_keys(blobs, realm)
        domain = str((REALM_CONFIGS.get(realm) or {}).get('domain') or '')
        for raw in users:
            data = _decode_user(raw, secrets)
            if data is None:
                continue
            row = _row(data, realm, domain)
            if row is None:
                continue
            dedupe = (row['realm'], row['uid'])
            if dedupe in seen:
                continue
            seen.add(dedupe)
            out.append(row)

    if not out:
        raise ValueError('上传的本机凭据里没有可导入的 Qoder CLI 登录态')
    return out


__all__ = ['REALMS', 'rows']