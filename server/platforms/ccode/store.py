"""CCode 账号文件存储。

位置：`<DATA_DIR>/platforms/ccode/accounts/<uid>.json`

CCode 只有一种凭据：在 https://app.ccode.si/keys 创建的 API key
（`Authorization: Bearer`）。没有签到、网页登录或 Cookie 流程，因此不需要
第二组凭据字段。同一把 Key 重复导入命中同一个 `uid`，覆盖而不是新增。
"""
from __future__ import annotations

import re

from ..keystore import AccountStore, epoch_from_iso, epoch_from_time, iso_from_epoch


def normalize_key(raw: object) -> str:
    """清洗 API Key：去掉 `Bearer ` / `authorization:` 前缀、引号与空白。"""
    text = str(raw or '').strip()
    text = re.sub(r'^authorization:\s*', '', text, flags=re.I)
    text = re.sub(r'^bearer\s+', '', text, flags=re.I)
    return text.strip().strip('"').strip("'").strip()


_STORE = AccountStore(
    'ccode',
    id_prefix='cc_',
    key_fields=('apiKey',),
    normalize=normalize_key,
)


# 直接透出 AccountStore 的能力（适配器与测试都从这里取）。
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
is_disabled = _STORE.is_disabled
is_cooling = _STORE.is_cooling
is_checkin_only = _STORE.is_checkin_only


__all__ = [
    'STORE', 'epoch_from_iso', 'epoch_from_time', 'iso_from_epoch',
    'normalize_key', 'public_account', 'list_accounts', 'read_account',
    'save_account', 'patch_account', 'delete_account', 'set_weight',
    'set_proxy', 'set_disabled', 'set_checkin_only', 'set_cooling',
    'clear_cooling', 'derive_uid', 'safe_id', 'mask', 'is_disabled',
    'is_cooling', 'is_checkin_only',
]
