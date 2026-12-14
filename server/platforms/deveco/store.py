"""DevEco Code 账号文件存储。

位置：`<DATA_DIR>/platforms/deveco/accounts/<uid>.json`

两种凭据，彼此独立：

  · **accessToken**：对话 / 模型目录的 Bearer；由华为账号登录后换发，过期时间
    上游不返回，只能靠 401 或定期刷新兜底；
  · **jwtToken**：约 30 天有效，用来通过 `jwToken/check?refresh=true` 换发新的
    accessToken。`refreshToken` 也一起落盘，但参考实现没有用它续期。

只有 accessToken 的账号照常对话，过期后要重新登录；只有 jwtToken 的账号在
刷新 / 首次导入时换出 accessToken。对外结构统一走 `public_account`，只回尾部
几位，并额外给出 JWT 剩余天数。
"""
from __future__ import annotations

import base64
import json
import time

from ..keystore import AccountStore, iso_from_epoch, normalize_token

__all__ = [
    'STORE', 'normalize_key', 'jwt_exp', 'jwt_days_left', 'public_account',
    'list_accounts', 'read_account', 'save_account', 'patch_account',
    'delete_account', 'set_weight', 'set_proxy', 'set_disabled',
    'set_checkin_only', 'set_cooling', 'clear_cooling', 'derive_uid',
    'safe_id', 'mask', 'iso_from_epoch',
]


def normalize_key(raw: object) -> str:
    """去掉 `Bearer ` / `authorization:` 前缀、引号与空白。"""
    return normalize_token(raw)


def jwt_exp(jwt: object) -> float:
    """JWT 的 `exp`（epoch 秒）；不是 JWT / 没有该声明返回 0。"""
    text = str(jwt or '').strip()
    parts = text.split('.')
    if len(parts) != 3:
        return 0.0
    body = parts[1]
    try:
        raw = base64.urlsafe_b64decode(body + '=' * (-len(body) % 4))
        claims = json.loads(raw.decode('utf-8'))
    except (ValueError, TypeError, UnicodeDecodeError):
        return 0.0
    if not isinstance(claims, dict):
        return 0.0
    try:
        value = float(claims.get('exp') or 0)
    except (TypeError, ValueError):
        return 0.0
    return value if value > 0 else 0.0


def jwt_days_left(jwt: object, *, now: float | None = None) -> int | None:
    exp = jwt_exp(jwt)
    if exp <= 0:
        return None
    current = time.time() if now is None else now
    return max(0, int((exp - current) // 86400))


def _extra_public(account: dict) -> dict:
    jwt = str(account.get('jwtToken') or '')
    return {
        'has_jwt': bool(jwt),
        'has_jwt_token': bool(jwt),
        'user_id': str(account.get('userId') or ''),
        'jwt_expires_at': iso_from_epoch(jwt_exp(jwt)),
        'jwt_days_left': jwt_days_left(jwt),
    }


_STORE = AccountStore(
    'deveco',
    id_prefix='dv_',
    key_fields=('accessToken', 'jwtToken'),
    extra_public=_extra_public,
)


STORE = _STORE
public_account = _STORE.public_account
list_accounts = _STORE.list_accounts
read_account = _STORE.read_account
save_account = _STORE.save_account
patch_account = _STORE.patch_account
delete_account = _STORE.delete_account
set_weight = _STORE.set_weight
set_proxy = _STORE.set_proxy
set_disabled = _STORE.set_disabled
set_checkin_only = _STORE.set_checkin_only
set_cooling = _STORE.set_cooling
clear_cooling = _STORE.clear_cooling
derive_uid = _STORE.derive_uid
safe_id = _STORE.safe_id
mask = _STORE.mask
