"""QuWork 账号文件存储。

位置：`<DATA_DIR>/platforms/quwork/accounts/<uid>.json`

两段凭据，**用途分离**（这是 QuWork 最反直觉的地方）：

  · `llmToken`（`sk-…`）—— 调模型（对话 / 模型目录），**读不到积分**；
    也是派生 uid 的主凭据；
  · `token`（平台 token，通常是一段 JWT）—— 积分 / 签到 / 续期，
    **不能调模型**。约 2 小时过期，可 `GET /api/user/refresh` 续；
    可选：只配 `llmToken` 的账号能对话，但积分与签到不可用。

凭据明文落盘（上游要原样回放），对外结构走 `public_account` 只回尾部几位。
"""
from __future__ import annotations

from ..keystore import (AccountStore, epoch_from_iso, epoch_from_time,
                       iso_from_epoch)


def _extra_public(account: dict) -> dict:
    platform_token = str(account.get('token') or '')
    llm_token = str(account.get('llmToken') or '')
    return {
        # 签到 / 积分 / 续期需要平台 token；没有就明确说不可用，绝不伪造。
        # `has_console_token` 是前端「只有签到凭据」的判定位：只配平台 token
        # 的账号等同「仅签到」，不该因为缺对话凭据被标成需处理 / 已过期。
        'has_console_token': bool(platform_token),
        'has_platform_token': bool(platform_token),
        'platform_token_preview': AccountStore.mask(platform_token),
        # 模型凭据单独回一位：前端凭证列不必靠 `has_token` 二次推断。
        'has_llm_token': bool(llm_token),
        'phone': str(account.get('phone') or ''),
        'platform_expires_at': int(float(account.get('expireAt') or 0) or 0),
        'issued_at': int(float(account.get('issuedAt') or 0) or 0),
    }


class _QuWorkStore(AccountStore):
    def public_account(self, account: dict) -> dict:
        out = super().public_account(account)
        # 基类会按 `key_fields` 逐个写 `has_<field>`；第二段字段名正好是
        # `token`，于是 `has_token` 被平台 token 覆盖。这里把主凭据位（模型
        # 凭据）改回来：前端凭证列靠它判断能不能对话。
        out['has_token'] = bool(str(account.get('llmToken') or ''))
        return out


_STORE = _QuWorkStore(
    'quwork',
    id_prefix='qw_',
    # `key_fields[0]` 决定 `has_token`（模型凭据）；平台 token 作为第二顺位
    # 参与 `token_preview` 的兜底，只配平台 token 的账号也能看到尾部几位。
    key_fields=('llmToken', 'token'),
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
is_disabled = _STORE.is_disabled
is_cooling = _STORE.is_cooling
is_checkin_only = _STORE.is_checkin_only
derive_uid = _STORE.derive_uid
safe_id = _STORE.safe_id
mask = _STORE.mask
normalize_key = _STORE.normalize

__all__ = [
    'STORE', 'epoch_from_iso', 'epoch_from_time', 'iso_from_epoch',
    'normalize_key', 'public_account', 'list_accounts', 'read_account',
    'save_account', 'patch_account', 'delete_account', 'set_weight',
    'set_proxy', 'set_disabled', 'set_checkin_only', 'set_cooling',
    'clear_cooling', 'is_disabled', 'is_cooling', 'is_checkin_only',
    'derive_uid', 'safe_id', 'mask',
]