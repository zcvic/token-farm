"""MoBook（墨宝）账号文件存储。

位置：`<DATA_DIR>/platforms/mobook/accounts/<uid>.json`

两种凭据，彼此独立、都没有 refresh token：

  · **API Key**（`dcg-…`）：管对话与模型目录，`Bearer` 直连模型网关；
  · **网页 Cookie**（`_tk` + `_uid`）：管墨滴积分与签到，每个请求带签名。

因此两种凭据都明文落盘，对外结构走 `public_account` 只回尾部几位。
"""
from __future__ import annotations

import re

from ..keystore import AccountStore, epoch_from_iso, epoch_from_time, iso_from_epoch


def _extra_public(account: dict) -> dict:
    cookie = str(account.get('cookie') or '')
    return {
        'has_console_token': bool(cookie),
        'console_token_preview': AccountStore.mask(cookie),
    }


_STORE = AccountStore(
    'mobook',
    id_prefix='mb_',
    key_fields=('apiKey', 'cookie'),
    extra_public=_extra_public,
)


def normalize_key(raw: object) -> str:
    text = str(raw or '').strip()
    text = re.sub(r'^authorization:\s*', '', text, flags=re.I)
    text = re.sub(r'^bearer\s+', '', text, flags=re.I)
    return text.strip().strip('"').strip("'").strip()


def parse_session(raw: object) -> tuple[str, str]:
    """把粘贴内容解析成 `(tk, uid)`：整段 Cookie / `_tk=…; _uid=…` / JSON。"""
    text = str(raw or '').strip()
    if not text:
        return '', ''
    text = re.sub(r'^cookie:\s*', '', text, flags=re.I)
    tk = ''
    uid = ''
    if text.startswith('{'):
        import json
        try:
            obj = json.loads(text)
        except ValueError:
            obj = {}
        if isinstance(obj, dict):
            tk = str(obj.get('_tk') or obj.get('tk') or obj.get('token') or '')
            uid = str(obj.get('_uid') or obj.get('uid') or obj.get('userId') or '')
    elif '=' in text:
        for part in text.split(';'):
            at = part.find('=')
            if at < 0:
                continue
            key = part[:at].strip()
            value = part[at + 1:].strip().strip('"').strip("'")
            if key in ('_tk', 'tk'):
                tk = value
            elif key in ('_uid', 'uid', 'userId'):
                uid = value
    else:
        tk = text
    return tk.strip(), uid.strip()


def normalize_cookie(raw: object) -> str:
    """保留整段 Cookie（签名需要 `_tk` 与 `_uid` 一起）。"""
    text = str(raw or '').strip()
    text = re.sub(r'^cookie:\s*', '', text, flags=re.I)
    return text.strip().strip('"').strip("'").strip()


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
    'normalize_key', 'normalize_cookie', 'parse_session', 'public_account',
    'list_accounts', 'read_account', 'save_account', 'patch_account',
    'delete_account', 'set_weight', 'set_proxy', 'set_disabled',
    'set_checkin_only', 'set_cooling', 'clear_cooling', 'derive_uid',
    'safe_id', 'mask',
]
