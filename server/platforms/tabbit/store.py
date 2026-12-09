"""Tabbit 账号文件存储。

位置：`<DATA_DIR>/platforms/tabbit/accounts/<uid>.json`

只有一种凭据：`token`（RS256 JWT，或带 `user_id` 的整段 Cookie）。另外记录
`userId` 与 `site`（`web.tabbit.com` / `web.tabbit.ai`）——前者进 `user_id`
Cookie，后者决定请求发往哪个站（两站账号库独立）。

凭据明文落盘（上游要原样回放），对外结构走 `public_account` 只回尾部几位。
"""
from __future__ import annotations

import base64
import json
import re

from ..keystore import AccountStore, epoch_from_iso, epoch_from_time, iso_from_epoch


def normalize_token(raw: object) -> str:
    """去掉 `cookie:` / `authorization:` 前缀、`Bearer `、引号与空白。"""
    text = str(raw or '').strip()
    text = re.sub(r'^authorization:\s*', '', text, flags=re.I)
    text = re.sub(r'^cookie:\s*', '', text, flags=re.I)
    text = re.sub(r'^bearer\s+', '', text, flags=re.I)
    return text.strip().strip('"').strip("'").strip()


def claims_of(token: object) -> dict | None:
    """不验签地读 JWT payload（只用来取名 / uid / 到期）。"""
    parts = str(token or '').split('.')
    if len(parts) < 2:
        return None
    part = parts[1]
    padded = part.replace('-', '+').replace('_', '/')
    padded += '=' * ((4 - len(padded) % 4) % 4)
    try:
        data = json.loads(base64.b64decode(padded).decode('utf-8'))
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def parse_credentials(raw: object) -> tuple[str, str, str]:
    """把粘贴内容解析成 `(token, uid, site)`。

    接受：裸 JWT、`token=…; user_id=…` 整段 Cookie、`{token,userId,site}` JSON。
    """
    text = normalize_token(raw)
    token = ''
    uid = ''
    site = ''
    if text.startswith('{'):
        try:
            obj = json.loads(text)
        except ValueError:
            obj = {}
        if isinstance(obj, dict):
            token = str(obj.get('token') or obj.get('cookie')
                        or obj.get('access') or '')
            uid = str(obj.get('userId') or obj.get('user_id')
                      or obj.get('uid') or '')
            site = str(obj.get('site') or '')
    elif '=' in text:
        for part in text.split(';'):
            at = part.find('=')
            if at < 0:
                continue
            key = part[:at].strip()
            value = part[at + 1:].strip().strip('"').strip("'")
            if key in ('token', '_token'):
                token = value
            elif key in ('user_id', 'userId', 'uid'):
                uid = value
    else:
        token = text
    if not token:
        # 带 `=` 但不是已知 cookie 名：整段当 token 用。
        token = text
    return token.strip(), uid.strip(), site.strip()


def uid_of_token(token: object) -> str:
    claims = claims_of(token)
    if not claims:
        return ''
    value = claims.get('sub') or claims.get('id') or ''
    return str(value).strip() if isinstance(value, str) else ''


def _extra_public(account: dict) -> dict:
    token = str(account.get('token') or '')
    claims = claims_of(token)
    expires = ''
    if isinstance(claims, dict) and isinstance(claims.get('exp'), (int, float)):
        expires = iso_from_epoch(claims['exp'])
    return {
        # 签到 / 用量都只用同一个 token，前端据此显示入口。
        'has_console_token': bool(token),
        'console_token_preview': AccountStore.mask(token),
        'token_expires_at': expires,
        'site': str(account.get('site') or ''),
        'user_id': str(account.get('userId') or ''),
    }


_STORE = AccountStore(
    'tabbit',
    id_prefix='tb_',
    key_fields=('token',),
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

__all__ = [
    'STORE', 'epoch_from_iso', 'epoch_from_time', 'iso_from_epoch',
    'normalize_token', 'claims_of', 'parse_credentials', 'uid_of_token',
    'public_account', 'list_accounts', 'read_account', 'save_account',
    'patch_account', 'delete_account', 'set_weight', 'set_proxy',
    'set_disabled', 'set_checkin_only', 'set_cooling', 'clear_cooling',
    'derive_uid', 'safe_id', 'mask',
]
