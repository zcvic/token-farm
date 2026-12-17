"""LobsterAI（网易有道龙虾）账号文件存储。

位置：`<DATA_DIR>/platforms/lobsterai/accounts/<uid>.json`

两种凭据，彼此独立：

  · **accessToken**：对话 / 模型目录 / 签到 / 积分查询的 Bearer（JWT，约
    分钟级到小时级有效，靠 refreshToken 续期）；
  · **refreshToken**：`/api/auth/refresh` 续期用；续期响应会**轮换** access
    token 与 refresh token（refresh 缺省时沿用旧值）。

对外结构统一走 `public_account`，只回 token 尾部几位，并额外给出 access
token 的剩余有效期（JWT `exp`，秒）。
"""
from __future__ import annotations

import base64
import json
import time

from ..keystore import AccountStore, iso_from_epoch, normalize_token

__all__ = [
    'STORE', 'normalize_key', 'jwt_exp', 'access_days_left', 'today',
    'public_account', 'list_accounts', 'read_account', 'save_account',
    'patch_account', 'delete_account', 'set_weight', 'set_proxy',
    'set_disabled', 'set_checkin_only', 'set_cooling', 'clear_cooling',
    'derive_uid', 'safe_id', 'mask', 'iso_from_epoch',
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


def access_days_left(account: dict, *, now: float | None = None) -> int | None:
    """access token 剩余天数；没有 JWT / 无 exp 返回 None。"""
    exp = jwt_exp(account.get('accessToken'))
    if exp <= 0:
        return None
    current = time.time() if now is None else now
    return max(0, int((exp - current) // 86400))


def today() -> str:
    """LobsterAI 活动按北京时间自然日（不依赖宿主机时区）。"""
    return time.strftime('%Y-%m-%d', time.gmtime(time.time() + 8 * 3600))


def _extra_public(account: dict) -> dict:
    access = str(account.get('accessToken') or '')
    return {
        'user_id': str(account.get('userId') or ''),
        'uid_visible': str(account.get('userId') or ''),
        'email': str(account.get('email') or ''),
        'enterprise_id': str(account.get('enterpriseId') or ''),
        'account_mode': str(account.get('accountMode') or ''),
        'access_expires_at': iso_from_epoch(jwt_exp(access)),
        'access_days_left': access_days_left(account),
        'has_refresh': bool(str(account.get('refreshToken') or '')),
    }


_STORE = AccountStore(
    'lobsterai',
    id_prefix='lb_',
    key_fields=('accessToken', 'refreshToken'),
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
