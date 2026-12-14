"""魔搭 ModelScope 账号文件存储。

位置：`<DATA_DIR>/platforms/modelscope/accounts/<uid>.json`

一份凭据就是一段 `ms-...` 令牌，它同时能当两种用法：

  · `Authorization: Bearer ms-...` —— 对话与模型目录；
  · `Cookie: m_session_id=<ms-token>` —— 签到 / 余额 / 账单 / 当日用量。

国内站与国际站**凭据不通用**：同一个令牌只对签发它的站点有效，发到另一站
只会得到 401。因此 uid 的区域种子是必须的——同一段令牌在国内 / 国际两个池里
导入时必须是两条记录，否则一次导入会覆盖另一区的账号。

`public_account` 走通用 `keystore.AccountStore`，区域字段由 `extra_public`
覆盖（通用实现把 `realm` 写死成构造时的默认值）。
"""
from __future__ import annotations

import re
import time

from ..keystore import (AccountStore, epoch_from_iso, epoch_from_time,
                        iso_from_epoch)
from . import constants as C

# 任意写法的区域 → 协议口径（`cn` / `global`）。`ai` / `com` 是域名后缀，
# `intl` / `international` 是旧前端与 MiniMax 口径。
_REALM_ALIASES = {
    'cn': 'cn', 'china': 'cn', 'domestic': 'cn', '国内': 'cn', '国内版': 'cn',
    'modelscope.cn': 'cn', 'modelscopecn': 'cn',
    'global': 'global', 'intl': 'global', 'international': 'global',
    'ai': 'global', 'com': 'global', '海外': 'global', '国际': 'global',
    '国际版': 'global', 'modelscope.ai': 'global',
    'modelscopeai': 'global',
}

# `m_session_id=<token>`（整段 Cookie / 带 Cookie 头时取这一段）。
_COOKIE_TOKEN = re.compile(r'm_session_id\s*=\s*([^;,\s"\']+)', re.I)


def normalize_realm(value: object) -> str:
    """任意写法 → `cn` / `global`；认不出按国内站（默认站点）。"""
    text = str(value or '').strip().lower()
    return _REALM_ALIASES.get(text, C.DEFAULT_REALM)


def realm_label(realm: object) -> str:
    return C.REALM_LABELS.get(normalize_realm(realm), '')


def today() -> str:
    """ModelScope 账单按北京时间自然日（不依赖宿主机时区）。"""
    return time.strftime('%Y-%m-%d', time.gmtime(time.time() + 8 * 3600))


def normalize_token(raw: object) -> str:
    """清洗用户粘贴的 `ms-...` 令牌。

    支持：裸 `ms-...`、`Bearer ms-...`、`authorization: Bearer ms-...`、
    `Cookie: m_session_id=ms-...; ...`、`m_session_id=ms-...` 以及整段 Cookie。
    """
    text = str(raw or '').strip()
    text = re.sub(r'^(?:authorization|cookie)\s*[:=]\s*', '', text, flags=re.I)
    text = re.sub(r'^bearer\s+', '', text, flags=re.I)
    match = _COOKIE_TOKEN.search(text)
    if match:
        text = match.group(1)
    elif ';' in text:
        # 整段 Cookie 里没写 `m_session_id` 的名字：`m_session_id` 通常在最前。
        text = text.split(';', 1)[0]
    text = re.sub(r'^m_session_id\s*=\s*', '', text.strip(), flags=re.I)
    return text.strip().strip('"').strip("'").strip()


def _extra_public(account: dict) -> dict:
    realm = normalize_realm(account.get('realm'))
    return {
        'realm': realm,
        'realm_label': C.REALM_LABELS.get(realm, ''),
        # 令牌要同时用于对话与签到，前端只显示一个「凭据」位即可；这里仍按
        # 通用约定暴露 has_api_key（由 key_fields 自动补上）。
        'console_realm': realm,
    }


_STORE = AccountStore(
    'modelscope',
    id_prefix='ms_',
    key_fields=('apiKey',),
    realm=C.DEFAULT_REALM,
    realm_label=C.REALM_LABELS[C.DEFAULT_REALM],
    normalize=normalize_token,
    extra_public=_extra_public,
)


def derive_uid(realm: object, credential: object) -> str:
    """派生稳定 uid：区域 + 令牌哈希。

    区域必须进种子：同一段令牌在国内 / 国际是两条互不相干的账号，uid 撞车
    会让一次导入覆盖掉另一区的记录。
    """
    region = normalize_realm(realm)
    token = normalize_token(credential)
    if not token:
        raise ValueError('缺少 ModelScope 令牌')
    return _STORE.derive_uid(f'{region}:{token}')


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
is_disabled = _STORE.is_disabled
is_cooling = _STORE.is_cooling
is_checkin_only = _STORE.is_checkin_only
safe_id = _STORE.safe_id
mask = _STORE.mask

__all__ = [
    'STORE', 'C', 'epoch_from_iso', 'epoch_from_time', 'iso_from_epoch',
    'normalize_realm', 'realm_label', 'normalize_token', 'today',
    'derive_uid', 'public_account', 'list_accounts', 'read_account',
    'save_account', 'patch_account', 'delete_account', 'set_weight',
    'set_proxy', 'set_disabled', 'set_checkin_only', 'set_cooling',
    'clear_cooling', 'is_disabled', 'is_cooling', 'is_checkin_only',
    'safe_id', 'mask',
]
