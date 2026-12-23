"""华为云两种请求签名。

  · `SDK-HMAC-SHA256`（CLAW 域：权限校验 / 接入模型）
      —— 直接复用 `codearts/signer.py` 的实现（那里已在真机跑通）；
  · `V11-HMAC-SHA256`（**订阅面**：额度 / 签到 / 倍率）
      —— 与 SDK 的区别有四条，抄错任何一条都只会得到 `APIG.0301`：

      1. 密钥要**派生**：`HMAC(HMAC(access, secret), scope + 0x01)`，
         取前 32 字节再转 hex 当 HMAC key；
      2. 必须带 `X-Security-Token`（STS 临时凭据三元组之一）；
      3. 必须带 `x-subscription-type: v2`；
      4. `stringToSign` 比 SDK 多一行 `scope`（`YYYYMMDD/region/service`）。

    参与签名的头是**固定那一小组**（不是「请求里的全部头」），且值先
    trim + 折叠空白；UA 故意**不**参与签名，只随请求发出去。

协议事实见 `docs/reference/officeace-ref.txt`（magpie-officeace `src/crypto.mjs`
的 `signV11Request`）。
"""
from __future__ import annotations

import hashlib
import hmac
import urllib.parse
from typing import Mapping

from ..codearts.signer import (canonical_uri, sha256_hex, sdk_date,
                               sign as sdk_sign)

__all__ = ['sdk_sign', 'sdk_sign_aksk', 'v11_sign', 'v11_sign_aksk',
           'sdk_date']


def _escape(value: str) -> str:
    """RFC 3986 严格编码（V11 用的是 `encodeURIComponent` 口径）。"""
    return urllib.parse.quote(str(value), safe='-_.~')


def _collapse(value: object) -> str:
    return ' '.join(str(value or '').split())


def v11_sign(method: str, url: str, body: bytes = b'', *,
             access_key: str, secret_key: str, security_token: str = '',
             project_id: str = '', region: str, service: str,
             extra_headers: Mapping[str, str] | None = None,
             now: float | None = None,
             subscription_type: bool = True) -> dict[str, str]:
    """返回**完整的**请求头（含 `Authorization`），调用方原样发出即可。

    `body` 是真正要发的字节（GET 传 `b''`）：它的 sha256 同时进
    canonical request 的最后一行。`now` 只给测试钉住 `X-Sdk-Date`。
    `subscription_type=False` 用于企业版两步鉴权（网关只认 V11 基础头，
    不带 `x-subscription-type`）。
    """
    parsed = urllib.parse.urlsplit(str(url or ''))
    host = parsed.netloc or ''
    xdate = sdk_date(now)
    scope = f'{xdate[:8]}/{region}/{service}'

    signed: dict[str, str] = {
        'x-sdk-date': xdate,
        'x-security-token': str(security_token or '').strip(),
        'host': host,
    }
    if subscription_type:
        signed['x-subscription-type'] = 'v2'
    if str(method or '').upper() == 'POST':
        signed['content-type'] = 'application/json;charset=utf8'
    if project_id:
        signed['x-project-id'] = str(project_id)
    for key, value in (extra_headers or {}).items():
        signed[str(key).lower()] = str(value)

    lower = {key: _collapse(value) for key, value in signed.items()}
    signed_headers = sorted(lower)
    canonical_headers = ''.join(f'{key}:{lower[key]}\n' for key in signed_headers)

    # V11 的 canonical URI 先 decode 再 encode（与 SDK 版本不同）；本包的路径
    # 都是纯 ASCII 占位符，两种算法结果相同。
    canonical_path = canonical_uri(urllib.parse.unquote(parsed.path or '/'))
    canonical_query_text = '&'.join(
        f'{_escape(key)}={_escape(value)}'
        for key, value in sorted(urllib.parse.parse_qsl(
            parsed.query, keep_blank_values=True), key=lambda item: item[0]))

    payload_hash = sha256_hex(body or b'')
    canonical_request = '\n'.join((
        str(method or 'GET').upper(),
        canonical_path,
        canonical_query_text,
        canonical_headers,
        ';'.join(signed_headers),
        payload_hash,
    ))
    string_to_sign = '\n'.join((
        'V11-HMAC-SHA256',
        xdate,
        scope,
        sha256_hex(canonical_request.encode('utf-8')),
    ))

    # 密钥派生：第一层 HMAC(access, secret)，第二层再混进 scope + 0x01。
    first = hmac.new(str(access_key or '').encode('utf-8'),
                     str(secret_key or '').encode('utf-8'),
                     hashlib.sha256).digest()
    derived = hmac.new(first, scope.encode('utf-8') + b'\x01',
                       hashlib.sha256).digest()[:32].hex()
    signature = hmac.new(derived.encode('utf-8'),
                         string_to_sign.encode('utf-8'),
                         hashlib.sha256).hexdigest()

    out = {
        'X-Sdk-Date': xdate,
        'X-Security-Token': str(security_token or '').strip(),
        'Host': host,
        'Authorization': (f'V11-HMAC-SHA256 Credential={access_key}/{scope}, '
                          f'SignedHeaders={";".join(signed_headers)}, '
                          f'Signature={signature}'),
    }
    if subscription_type:
        out['x-subscription-type'] = 'v2'
    if str(method or '').upper() == 'POST':
        out['Content-Type'] = 'application/json;charset=utf8'
    if project_id:
        out['X-Project-ID'] = str(project_id)
    return out


# ── 永久 AK/SK 直连签名 ─────────────────────────────────────
# 参考实现（magpie-officeace-aksk）的 signSdk / signV11 口径：
#   · 控制面 CPV：SDK-HMAC-SHA256，签 host / x-sdk-date /
#     x-subscription-type: v2，**不签也不发 x-sdk-content-sha256**；
#   · 订阅面 V11：无 security-token / project-id / subscription-type，
#     GET 不带 content-type，POST 才带 `application/json;charset=utf8`。
def _aksk_canonical_request(method: str, url: str, headers: Mapping[str, str],
                            body: bytes) -> tuple[str, str, dict[str, str]]:
    parsed = urllib.parse.urlsplit(str(url or ''))
    host = parsed.netloc or ''
    norm: dict[str, str] = {}
    for key, value in headers.items():
        norm[str(key).lower()] = _collapse(value)
    names = sorted(norm)
    head = ''.join(f'{name}:{norm[name]}\n' for name in names)
    canonical_path = canonical_uri(urllib.parse.unquote(parsed.path or '/'))
    query = '&'.join(
        f'{_escape(key)}={_escape(value)}'
        for key, value in sorted(
            urllib.parse.parse_qsl(parsed.query, keep_blank_values=True),
            key=lambda item: (item[0], item[1])))
    payload_hash = sha256_hex(body or b'')
    canonical_request = '\n'.join((
        str(method or 'GET').upper(),
        canonical_path,
        query,
        head,
        ';'.join(names),
        payload_hash,
    ))
    return host, canonical_request, norm


def sdk_sign_aksk(method: str, url: str, body: bytes = b'', *,
                  access_key: str, secret_key: str,
                  headers: Mapping[str, str] | None = None,
                  now: float | None = None) -> dict[str, str]:
    """永久 AK/SK 的控制面 SDK-HMAC-SHA256 签名（CPV 用）。"""
    xdate = sdk_date(now)
    out: dict[str, str] = {str(k): str(v) for k, v in (headers or {}).items()}
    parsed = urllib.parse.urlsplit(str(url or ''))
    out['Host'] = parsed.netloc or ''
    out['X-Sdk-Date'] = xdate
    for_signing = {key.lower(): value for key, value in out.items()}
    host, canonical_request, norm = _aksk_canonical_request(
        method, url, for_signing, body)
    string_to_sign = '\n'.join((
        'SDK-HMAC-SHA256',
        norm['x-sdk-date'],
        sha256_hex(canonical_request.encode('utf-8')),
    ))
    signature = hmac.new(str(secret_key or '').encode('utf-8'),
                         string_to_sign.encode('utf-8'),
                         hashlib.sha256).hexdigest()
    out['Authorization'] = (
        f'SDK-HMAC-SHA256 Access={access_key}, '
        f'SignedHeaders={";".join(sorted(norm))}, Signature={signature}')
    return out


def v11_sign_aksk(method: str, url: str, body: bytes = b'', *,
                  access_key: str, secret_key: str,
                  region: str, service: str, content_type: str = '',
                  headers: Mapping[str, str] | None = None,
                  now: float | None = None) -> dict[str, str]:
    """永久 AK/SK 的订阅面 V11-HMAC-SHA256 签名。

    没有 security token / project id / x-subscription-type；`content_type`
    只在 POST 等有正文的调用上传入（GET 传空串，不能发 content-type）。
    """
    xdate = sdk_date(now)
    parsed = urllib.parse.urlsplit(str(url or ''))
    host = parsed.netloc or ''
    scope = f'{xdate[:8]}/{region}/{service}'
    hv: dict[str, str] = {'host': host, 'x-sdk-date': xdate}
    if content_type:
        hv['content-type'] = content_type
    for key, value in (headers or {}).items():
        hv[str(key).lower()] = str(value)
    _, canonical_request, norm = _aksk_canonical_request(
        method, url, hv, body)
    names = sorted(norm)
    string_to_sign = '\n'.join((
        'V11-HMAC-SHA256',
        norm['x-sdk-date'],
        scope,
        sha256_hex(canonical_request.encode('utf-8')),
    ))
    first = hmac.new(str(access_key or '').encode('utf-8'),
                     str(secret_key or '').encode('utf-8'),
                     hashlib.sha256).digest()
    derived = hmac.new(first, scope.encode('utf-8') + b'\x01',
                       hashlib.sha256).digest()[:32].hex()
    signature = hmac.new(derived.encode('utf-8'),
                         string_to_sign.encode('utf-8'),
                         hashlib.sha256).hexdigest()
    out: dict[str, str] = {
        'Host': host,
        'X-Sdk-Date': xdate,
        'Authorization': (f'V11-HMAC-SHA256 Credential={access_key}/{scope}, '
                          f'SignedHeaders={";".join(names)}, '
                          f'Signature={signature}'),
    }
    if content_type:
        out['Content-Type'] = content_type
    return out