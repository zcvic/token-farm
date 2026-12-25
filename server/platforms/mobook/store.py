"""MoBook（墨宝）账号文件存储。

位置：`<DATA_DIR>/platforms/mobook/accounts/<uid>.json`

凭据彼此独立、都没有 refresh token：

  · **API Key**（`dcg-…`）：管对话与模型目录，`Bearer` 直连模型网关；
  · **网页 Cookie**（`_tk` + `_uid` + `_oid`）：管墨滴积分与签到，每个请求带签名；
  · **桌面 botToken**（`btk_…`）：客户端 0.5.14 的 `mobook.json#account`，
    可换 user token 补出网页会话。

因此凭据都明文落盘，对外结构走 `public_account` 只回尾部几位与布尔位。
"""
from __future__ import annotations

import re

from ..keystore import AccountStore, epoch_from_iso, epoch_from_time, iso_from_epoch


def _extra_public(account: dict) -> dict:
    cookie = str(account.get('cookie') or '')
    org_id = account.get('orgId')
    if not org_id and cookie:
        org_id = parse_cookie(cookie).get('orgId')
    return {
        'has_console_token': bool(cookie),
        'console_token_preview': AccountStore.mask(cookie),
        'has_bot_token': bool(str(account.get('botToken') or '').strip()),
        'has_device_id': bool(str(account.get('deviceId') or '').strip()),
        'org_id': str(org_id or ''),
        'app_id': str(account.get('appId') or ''),
        'environment': str(account.get('environment') or ''),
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


def _numeric(value: object) -> str:
    """只保留纯数字 id（`_uid` / `_oid` / `domainId`）；其余返回空串。"""
    text = str(value or '').strip()
    return text if text.isdigit() else ''


def parse_cookie(raw: object) -> dict:
    """把粘贴内容解析成 Cookie 字段：`tk` / `uid` / `orgId`（`_oid`）。

    兼容整段 Cookie、`_tk=…; _uid=…`、JSON 与裸 `_tk`。不认识的字段忽略。
    """
    text = str(raw or '').strip()
    if not text:
        return {'tk': '', 'uid': '', 'orgId': ''}
    text = re.sub(r'^cookie:\s*', '', text, flags=re.I)
    tk = ''
    uid = ''
    org = ''
    if text.startswith('{'):
        import json
        try:
            obj = json.loads(text)
        except ValueError:
            obj = {}
        if isinstance(obj, dict):
            tk = str(obj.get('_tk') or obj.get('tk') or obj.get('token') or '')
            uid = str(obj.get('_uid') or obj.get('uid') or obj.get('userId') or '')
            org = str(obj.get('_oid') or obj.get('oid') or obj.get('orgId') or '')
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
            elif key in ('_oid', 'oid', 'orgId'):
                org = value
    else:
        tk = text
    return {'tk': tk.strip(), 'uid': uid.strip(),
            'orgId': _numeric(org)}


def parse_session(raw: object) -> tuple[str, str]:
    """把粘贴内容解析成 `(tk, uid)`：整段 Cookie / `_tk=…; _uid=…` / JSON。"""
    parsed = parse_cookie(raw)
    return parsed['tk'], parsed['uid']


def build_cookie(tk: str, uid: str, *, org_id: object = '',
                 existing: object = '') -> str:
    """用 `tk/uid/orgId` 重建整段 Cookie，保留已有 Cookie 里的其他字段。"""
    parts: dict[str, str] = {}
    text = normalize_cookie(existing)
    if text and '=' in text and not text.startswith('{'):
        for part in text.split(';'):
            at = part.find('=')
            if at <= 0:
                continue
            key = part[:at].strip()
            value = part[at + 1:].strip()
            if key:
                parts[key] = value
    if tk:
        parts['_tk'] = str(tk).strip()
    if uid:
        parts['_uid'] = str(uid).strip()
    org = _numeric(org_id)
    if org:
        parts['_oid'] = org
    return '; '.join(f'{k}={parts[k]}' for k in sorted(parts))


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
    'normalize_key', 'normalize_cookie', 'parse_cookie', 'parse_session',
    'build_cookie', 'public_account',
    'list_accounts', 'read_account', 'save_account', 'patch_account',
    'delete_account', 'set_weight', 'set_proxy', 'set_disabled',
    'set_checkin_only', 'set_cooling', 'clear_cooling', 'derive_uid',
    'safe_id', 'mask',
]
