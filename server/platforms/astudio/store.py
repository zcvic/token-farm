"""AStudio 账号文件存储。

位置：`<DATA_DIR>/platforms/astudio/accounts/<uid>.json`

两种凭据，彼此独立：

  · **模型凭据**（`modelBearerToken`，JWT）：管对话与模型目录，`Bearer` 直连
    模型网关；
  · **网页会话**（`sessionToken` + `accountId`，可带 `ssoSessionId`）：管积分
    余额与每日登录积分（签到）。

因此两种凭据都明文落盘，对外结构走 `public_account` 只回尾部几位。只有模型
凭据的账号不参与签到（`checkin_eligible` 为 False）。

只有网页会话、没有模型凭据的账号会在导入 / 刷新时用 Cookie 换发一份
`modelBearerToken`（见 `client.exchange_model_token_sync`），因此「只贴
Cookie」也能对话；换发失败时账号仍以「仅签到」形态可用。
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


def usable_model_token(raw: object) -> str:
    """`modelBearerToken` 里真正能当 `Bearer` 用的那部分。

    整段 Cookie 被误填进「模型凭据」框是常见错误（它的开头是 `ssoSessionId=…`
    而不是 JWT），拿去调模型网关只会得到
    `HMAC signature cannot be verified: apikey not found`。这种值一律当作
    「没有模型凭据」，让调用方走 Cookie 换发补出真正的 JWT。
    """
    token = str(raw or '').strip()
    if token and parse_cookie(token):
        return ''
    return token


def _extra_public(account: dict) -> dict:
    session = str(account.get('sessionToken') or '')
    sso = str(account.get('ssoSessionId') or '')
    account_id = str(account.get('accountId') or '')
    # 与适配器的 `_credential` 同口径：Cookie 冒充的「模型凭据」不算数，
    # 否则面板会显示它有对话凭据、实际每次都失败（还会被排进可用组）。
    model_token = usable_model_token(account.get('modelBearerToken'))
    return {
        # 积分 / 签到需要网页会话（account_id + token / ssoSessionId）。
        'has_console_token': bool(account_id and (session or sso)),
        'console_token_preview': AccountStore.mask(session or sso),
        'account_id': account_id,
        'has_sso': bool(sso),
        'has_model_bearer_token': bool(model_token),
        # `has_token` 是通用字段（取 key_fields 第一个，即 `modelBearerToken`），
        # 这里覆盖成「真正能当 Bearer 用」的那份：脏数据账号应显示为仅签到，
        # 而不是「正常」却每次调用都失败。`token_preview` 同理覆盖成空串——
        # keystore 的默认值会取第一个非空凭据字段，脏账号会把整段 Cookie 的
        # 尾巴显示在「凭据」列；前端在它为空时退回 `console_token_preview`。
        'has_token': bool(model_token),
        'token_preview': AccountStore.mask(model_token),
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
    'normalize_key', 'parse_cookie', 'usable_model_token', 'public_account',
    'list_accounts', 'read_account', 'save_account', 'patch_account',
    'delete_account', 'set_weight', 'set_proxy', 'set_disabled',
    'set_checkin_only', 'set_cooling', 'clear_cooling', 'derive_uid',
    'safe_id', 'mask',
]
