"""Meoo 账号文件存储。

位置：`<DATA_DIR>/platforms/meoo/accounts/<uid>.json`

三段凭据各自独立：

  · `apiKey`（个人 AK，`meoo_ak_…`）——身份与积分查询，也是派生 uid 的主凭据；
  · `projectAk`（项目 AK）——调模型网关（对话 / 模型目录），可由个人 AK 自动
    开通；
  · `cookie`（网页会话，**可选**）——每日登录积分（签到），设备授权拿不到它，
    只能手工粘贴。

凭据明文落盘（上游要原样回放），对外结构走 `public_account` 只回尾部几位。
"""
from __future__ import annotations

import re

from ..keystore import AccountStore, epoch_from_iso, epoch_from_time, iso_from_epoch


def normalize_key(raw: object) -> str:
    """去掉 `Bearer ` / `authorization:` 前缀、引号与空白。"""
    text = str(raw or '').strip()
    text = re.sub(r'^authorization:\s*', '', text, flags=re.I)
    text = re.sub(r'^bearer\s+', '', text, flags=re.I)
    return text.strip().strip('"').strip("'").strip()


def normalize_cookie(raw: object) -> str:
    text = str(raw or '').strip()
    text = re.sub(r'^cookie:\s*', '', text, flags=re.I)
    return text.strip().strip('"').strip("'").strip()


def _extra_public(account: dict) -> dict:
    cookie = str(account.get('cookie') or '')
    project = str(account.get('projectAk') or '')
    api_key = str(account.get('apiKey') or '')
    return {
        # 签到 / 每日登录积分需要网页 Cookie。
        'has_console_token': bool(cookie),
        'console_token_preview': AccountStore.mask(cookie),
        'has_cookie': bool(cookie),
        # 项目 AK 是调模型网关的凭证，可能还没开通。
        'has_project_ak': bool(project),
        'project_ak_preview': AccountStore.mask(project),
        'user_id': str(account.get('userId') or ''),
        'has_api_key': bool(api_key),
    }


_STORE = AccountStore(
    'meoo',
    id_prefix='me_',
    # `key_fields[0]` 决定 `has_token`（个人 AK）；项目 AK 作为第二顺位参与
    # `token_preview` 的兜底，只有项目 AK 的账号也能在凭证列看到尾部几位。
    key_fields=('apiKey', 'projectAk'),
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
    'normalize_key', 'normalize_cookie', 'public_account', 'list_accounts',
    'read_account', 'save_account', 'patch_account', 'delete_account',
    'set_weight', 'set_proxy', 'set_disabled', 'set_checkin_only',
    'set_cooling', 'clear_cooling', 'derive_uid', 'safe_id', 'mask',
]
