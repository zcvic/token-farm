"""AStudio 账号文件存储。

位置：`<DATA_DIR>/platforms/astudio/accounts/<uid>.json`

两种凭据，彼此独立：

  · **模型凭据**（`modelBearerToken`，JWT）：管对话与模型目录，`Bearer` 直连
    模型网关；
  · **网页会话**（`sessionToken` + `accountId`，可带 `ssoSessionId`）：管积分
    余额与每日登录积分（签到）。

因此两种凭据都明文落盘，对外结构走 `public_account` 只回尾部几位。只有模型
凭据的账号不参与签到（`checkin_eligible` 为 False）。
"""
from __future__ import annotations

import re

from ..keystore import AccountStore, epoch_from_iso, epoch_from_time, iso_from_epoch

_COOKIE_KEYS = {
    'ssosessionid': 'ssoSessionId',
    'sso_sessionid': 'ssoSessionId',
    'account_id': 'accountId',
    'accountid': 'accountId',
    'token': 'sessionToken',
}


def normalize_key(raw: object) -> str:
    text = str(raw or '').strip()
    text = re.sub(r'^authorization:\s*', '', text, flags=re.I)
    text = re.sub(r'^bearer\s+', '', text, flags=re.I)
    return text.strip().strip('"').strip("'").strip()


def parse_cookie(raw: object) -> dict:
    """把整段 Cookie 拆成 `{ssoSessionId, accountId, sessionToken}`。"""
    text = str(raw or '').strip()
    text = re.sub(r'^cookie:\s*', '', text, flags=re.I)
    out: dict[str, str] = {}
    for part in text.split(';'):
        at = part.find('=')
        if at < 0:
            continue
        key = part[:at].strip().lower()
        value = part[at + 1:].strip().strip('"').strip("'")
        field = _COOKIE_KEYS.get(key)
        if field and value and field not in out:
            out[field] = value
    return out


def _extra_public(account: dict) -> dict:
    session = str(account.get('sessionToken') or '')
    sso = str(account.get('ssoSessionId') or '')
    account_id = str(account.get('accountId') or '')
    return {
        # 积分 / 签到需要网页会话（account_id + token / ssoSessionId）。
        'has_console_token': bool(account_id and (session or sso)),
        'console_token_preview': AccountStore.mask(session or sso),
        'account_id': account_id,
        'has_sso': bool(sso),
    }


_STORE = AccountStore(
    'astudio',
    id_prefix='as_',
    key_fields=('modelBearerToken', 'sessionToken'),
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
    'normalize_key', 'parse_cookie', 'public_account', 'list_accounts',
    'read_account', 'save_account', 'patch_account', 'delete_account',
    'set_weight', 'set_proxy', 'set_disabled', 'set_checkin_only',
    'set_cooling', 'clear_cooling', 'derive_uid', 'safe_id', 'mask',
]
