"""DPoP 证明：直接复用 CodeArts 的实现（RFC 9449，ES256 + P-256）。

华为云 STS 的 token 端点要求每个换 token 的请求都带 `DPoP` 头，且
`refresh_token` 与首次换取时的**公钥绑定**：

  · 换一把 DPoP 私钥去刷新 → `400 InvalidDPoPHeader`；
  · 用旧 refresh_token 再刷一次 → `the refresh token has been used`（一次性）。

所以私钥 JWK 必须与 refresh_token 一起持久化（账号文件里的 `dpopJwk`），长期
复用。这里只做转发，不复制实现：`codearts/dpop.py` 已经用 RFC 6979 官方向量
自检过，抄一份只会多一处写错的地方（与 `codearts/dpop.py` 复用
`trae/deviceproof.py` 是同一个理由）。
"""
from __future__ import annotations

from ..codearts.dpop import (b64url_decode, generate_jwk, jwk_public,
                             normalize_jwk, pkce_pair, proof)

__all__ = ['b64url_decode', 'generate_jwk', 'jwk_public', 'normalize_jwk',
           'pkce_pair', 'proof']