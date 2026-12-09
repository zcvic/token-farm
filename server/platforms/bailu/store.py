"""BAILU 账号文件存储。

位置：`<DATA_DIR>/platforms/bailu/accounts/<uid>.json`

两种凭据，彼此独立、都没有 refresh token：

  · **API Key**（`sk-…`）：管对话与模型目录，`Authorization: Bearer`；
  · **门户 Cookie**（`bailucode.com` 登录态）：管积分查询与每日签到，上游要
    原样回放整段 Cookie。

因此两种凭据都明文落盘，对外结构走 `public_account` 只回尾部几位。同一把
Key / 同一段 Cookie 重复导入命中同一个 `uid`，覆盖而不是新增。
"""
from __future__ import annotations

import re

from ..keystore import AccountStore, epoch_from_iso, epoch_from_time, iso_from_epoch

def _extra_public(account: dict) -> dict:
    cookie = str(account.get('cookie') or '')
    return {
        # 签到 / 积分只需门户 Cookie，前端据此显示签到与积分入口。
        'has_console_token': bool(cookie),
        'console_token_preview': AccountStore.mask(cookie),
    }


_STORE = AccountStore(
    'bailu',
    id_prefix='bl_',
    key_fields=('apiKey', 'cookie'),
    extra_public=_extra_public,
)


def normalize_key(raw: object) -> str:
    """清洗 API Key：去掉 `Bearer ` / `authorization:` 前缀、引号与空白。"""
    text = str(raw or '').strip()
    text = re.sub(r'^authorization:\s*', '', text, flags=re.I)
    text = re.sub(r'^bearer\s+', '', text, flags=re.I)
    return text.strip().strip('"').strip("'").strip()


def normalize_cookie(raw: object) -> str:
    """清洗门户 Cookie：去掉可选的 `cookie:` 前缀与包裹引号。"""
    text = str(raw or '').strip()
    text = re.sub(r'^cookie:\s*', '', text, flags=re.I)
    return text.strip().strip('"').strip("'").strip()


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

__all__ = [
    'STORE', 'epoch_from_iso', 'epoch_from_time', 'iso_from_epoch',
    'normalize_key', 'normalize_cookie', 'public_account', 'list_accounts',
    'read_account', 'save_account', 'patch_account', 'delete_account',
    'set_weight', 'set_proxy', 'set_disabled', 'set_checkin_only',
    'set_cooling', 'clear_cooling', 'derive_uid', 'safe_id', 'mask',
]
