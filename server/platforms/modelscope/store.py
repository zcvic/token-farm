"""魔搭 ModelScope 账号文件存储。

位置：`<DATA_DIR>/platforms/modelscope/accounts/<uid>.json`

一份账号有两种凭据，可以只给其中一种：

  · `ms-...` **访问令牌** —— `Authorization: Bearer ms-...`（对话 / 模型目录），
    同一段值也能当 `Cookie: m_session_id=ms-...` 用于签到 / 余额 / 账单；
  · 网页登录 Cookie —— `Cookie: m_session_id=...; ...`（通常是登录会话 JWT）。
    它不能当 Bearer 用，但网页接口认它，而且可以凭它列出 / 新建访问令牌
    （`adapter` 在导入与刷新时自动补出 `ms-...`）。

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

# 整段 Cookie 里开始一项 `name=value`（`session=…` / `xsrf=…`）的形状。
_COOKIE_HEADER = re.compile(r'^[A-Za-z0-9_-]+\s*=', re.I)
# `m_session_id=<token>`（整段 Cookie / 带 Cookie 头时取这一段）。
_COOKIE_TOKEN = re.compile(r'm_session_id\s*=\s*["\']?([^;,\s"\']+)', re.I)
# 用户从浏览器复制的完整 Cookie 头。
_COOKIE_PREFIX = re.compile(r'^(?:authorization|cookie)\s*[:=]\s*', re.I)
_BEARER_PREFIX = re.compile(r'^bearer\s+', re.I)
# 访问令牌：`ms-` 开头的 opaque token。网页登录态（JWT / session id）不是它。
_ACCESS_TOKEN = re.compile(r'^ms-[A-Za-z0-9._~+/=-]{4,}$', re.I)


def normalize_realm(value: object) -> str:
    """任意写法 → `cn` / `global`；认不出按国内站（默认站点）。"""
    text = str(value or '').strip().lower()
    return _REALM_ALIASES.get(text, C.DEFAULT_REALM)


def realm_label(realm: object) -> str:
    return C.REALM_LABELS.get(normalize_realm(realm), '')


def today() -> str:
    """ModelScope 账单按北京时间自然日（不依赖宿主机时区）。"""
    return time.strftime('%Y-%m-%d', time.gmtime(time.time() + 8 * 3600))


def is_access_token(value: object) -> bool:
    """是否 `ms-...` 访问令牌（不是网页登录态）。"""
    return bool(_ACCESS_TOKEN.match(str(value or '').strip()))


def _clean(raw: object) -> str:
    text = str(raw or '').strip()
    text = _COOKIE_PREFIX.sub('', text)
    text = _BEARER_PREFIX.sub('', text)
    return text.strip().strip('"').strip("'").strip()


def _cookie_value(raw: object) -> str:
    """从整段 Cookie / 裸值里取 `m_session_id` 的值。

    也认「没有 Cookie 名的裸会话值」：可能是 JWT（点分三段的 base64url，尾部
    可能带 `=`），也可能是 `ms-…` 令牌。整段 Cookie（`name=value` / 带 `;`）
    但没写 `m_session_id` 时返回空串，由 `normalize_cookie` 原样保留。
    """
    text = _clean(raw)
    match = _COOKIE_TOKEN.search(text)
    if match:
        return match.group(1).strip().strip('"').strip("'")
    if not text or text.startswith(('{', '[')):
        return ''
    if ';' in text or _COOKIE_HEADER.match(text):
        return ''
    return text


def normalize_key(raw: object) -> str:
    """清洗访问令牌：裸 `ms-...`、`Bearer ms-...`、`m_session_id=ms-...`。

    只认 `ms-` 开头的令牌；网页登录态（JWT / session id）返回空串——把它
    当 Bearer 发出去只会得到假的 401。
    """
    text = _clean(raw)
    if is_access_token(text):
        return text
    # `ms-...; path=/` 这类「令牌 + Cookie 属性」：第一段就是令牌。
    head = text.split(';', 1)[0].strip()
    if is_access_token(head):
        return head
    value = _cookie_value(text)
    return value if is_access_token(value) else ''


def normalize_cookie(raw: object) -> str:
    """清洗网页 Cookie（整段 `m_session_id=...; ...` 或裸 session 值）。

    `ms-...` 访问令牌返回空串：它属于 `normalize_key`，不是网页登录态。
    """
    text = _clean(raw)
    if not text or is_access_token(text) or text.startswith(('{', '[')):
        return ''
    value = _cookie_value(text)
    if value and is_access_token(value):
        return ''
    if value:
        # 用户只粘了 `m_session_id` 的值：补回 Cookie 名，后续请求才能直接用。
        if not _COOKIE_TOKEN.search(text):
            return f'm_session_id={value}'
        return text
    if ';' in text or '=' in text:
        return text
    # 没有 Cookie 名的裸会话值（JWT / session id）。
    return f'm_session_id={text}'


def split_credential(raw: object) -> tuple[str, str]:
    """一段粘贴值 → (`ms-...` 访问令牌, 网页 Cookie)；两者最多有一个。"""
    text = _clean(raw)
    key = normalize_key(text)
    return key, ('' if key else normalize_cookie(text))


def normalize_token(raw: object) -> str:
    """清洗用户粘贴的凭据，返回用于派生 uid 的稳定凭据串。

    支持：裸 `ms-...`、`Bearer ms-...`、`authorization: Bearer ms-...`、
    `Cookie: m_session_id=ms-...; ...`、`m_session_id=...`、整段 Cookie，
    以及只有网页登录态的裸 session 值。
    """
    key, cookie = split_credential(raw)
    return key or cookie


def _extra_public(account: dict) -> dict:
    realm = normalize_realm(account.get('realm'))
    key = normalize_key(account.get('apiKey'))
    cookie = normalize_cookie(account.get('cookie'))
    if not cookie:
        # 历史脏数据：整段 Cookie / 网页登录态被存进了 `apiKey`。它不能当
        # Bearer，但仍是可用的网页会话（签到 / 余额 / 自动补令牌）。
        cookie = normalize_cookie(account.get('apiKey')) if not key else ''
    return {
        'realm': realm,
        'realm_label': C.REALM_LABELS.get(realm, ''),
        # 令牌要同时用于对话与签到，前端只显示一个「凭据」位即可；这里仍按
        # 通用约定暴露 has_api_key（由 key_fields 自动补上，这里按清洗后的
        # 口径覆盖，避免历史脏数据把 Cookie 报成 API Key）。
        'has_api_key': bool(key),
        'has_cookie': bool(cookie),
        # 只有网页 Cookie、还没换出访问令牌：对话前会自动补，界面可据此提示。
        'key_auto': bool(cookie and not key),
        'console_realm': realm,
    }


_STORE = AccountStore(
    'modelscope',
    id_prefix='ms_',
    key_fields=('apiKey', 'cookie'),
    realm=C.DEFAULT_REALM,
    realm_label=C.REALM_LABELS[C.DEFAULT_REALM],
    normalize=normalize_token,
    extra_public=_extra_public,
)


def derive_uid(realm: object, credential: object) -> str:
    """派生稳定 uid：区域 + 凭据哈希。

    区域必须进种子：同一段令牌在国内 / 国际是两条互不相干的账号，uid 撞车
    会让一次导入覆盖掉另一区的记录。
    """
    region = normalize_realm(realm)
    token = normalize_token(credential)
    if not token:
        raise ValueError('缺少 ModelScope 凭据')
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
    'normalize_realm', 'realm_label', 'today', 'is_access_token',
    'normalize_key', 'normalize_cookie', 'split_credential', 'normalize_token',
    'derive_uid', 'public_account', 'list_accounts', 'read_account',
    'save_account', 'patch_account', 'delete_account', 'set_weight',
    'set_proxy', 'set_disabled', 'set_checkin_only', 'set_cooling',
    'clear_cooling', 'is_disabled', 'is_cooling', 'is_checkin_only',
    'safe_id', 'mask',
]