"""OfficeAce（果办）账号文件存储。

位置：`<DATA_DIR>/platforms/officeace/accounts/<uid>.json`

一个账号里有两组**用途分离**的凭据：

  · **模型网关凭据** `modelAppKey` / `modelAppSecret` + `maasBaseUrl`
      —— 对话与模型目录，`Authorization: Basic base64(key:secret)`，
      **不过期**（这是果办客户端 `models.json` 里那份）；
  · **订阅面 STS 三元组** `access` / `secret` / `securityToken` + `projectId`
      —— 额度 / 签到 / 倍率，每个请求做 `V11-HMAC-SHA256` 签名，约 1 小时
      过期，由 `refreshToken` 续（**一次性轮换**，与 `dpopJwk` 绑定）。

只有模型网关凭据的账号也能对话；没有 STS 的账号查不了额度、签不了到 ——
适配器会如实说「不支持」，绝不伪造 0。

凭据明文落盘（上游要原样回放），对外结构走 `public_account` 只回尾部几位。
"""
from __future__ import annotations

from ..keystore import AccountStore, epoch_from_iso, epoch_from_time, iso_from_epoch


def _extra_public(account: dict) -> dict:
    app_key = str(account.get('modelAppKey') or '')
    app_secret = str(account.get('modelAppSecret') or '')
    access = str(account.get('access') or '')
    token = str(account.get('securityToken') or '')
    refresh = str(account.get('refreshToken') or '')
    ak = str(account.get('ak') or '')
    sk = str(account.get('sk') or '')
    aksk = bool(ak and sk)
    enterprise = account.get('enterpriseSession')
    credential_v3 = account.get('credentialV3')
    login_context = str(account.get('loginContext') or '').strip().lower()
    if login_context not in ('personal', 'enterprise'):
        login_context = 'enterprise' if isinstance(enterprise, dict) else 'personal'
    return {
        # 能不能对话：模型网关的 Basic 凭据齐了才行。
        'has_maas': bool(app_key and app_secret),
        'app_key_preview': AccountStore.mask(app_key),
        # 能不能查额度 / 签到 / 续期：STS 三元组或可续期的 refresh token。
        'has_sts': bool(access and token),
        'has_refresh_token': bool(refresh),
        'has_aksk': aksk,
        'can_subscribe': bool((access and token) or refresh or aksk),
        'account_id': str(account.get('accountId') or ''),
        'user_name': str(account.get('userName') or ''),
        'login_context': login_context,
        'has_enterprise_session': bool(
            isinstance(enterprise, dict) and enterprise.get('credential')),
        'has_credential_v3': bool(
            isinstance(credential_v3, dict) and credential_v3.get('access')),
        'maas_base': str(account.get('maasBaseUrl') or ''),
        'phone': str(account.get('phone') or ''),
        'sts_expires_at': int(epoch_from_iso(account.get('expiresAt'))),
    }


_STORE = AccountStore(
    'officeace',
    id_prefix='oa_',
    # 第一段决定 `public_account.has_token`（能否对话）与预览位；后两段参与
    # `has_*` 位。基类已经按 snake_case 生成 `has_model_app_key` /
    # `has_model_app_secret` / `has_refresh_token`。
    key_fields=('modelAppKey', 'modelAppSecret', 'refreshToken'),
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