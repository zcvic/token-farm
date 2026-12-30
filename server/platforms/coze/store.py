"""Coze 账号文件存储。

位置：`<DATA_DIR>/platforms/coze/accounts/<uid>.json`

凭证是**整段 `.coze.cn` 网页 Cookie**（`sessionid` / `sessionid_ss` / `sid_tt`
等，桌面端 `AUTH_COOKIE_NAMES` 那一组），明文落盘——上游要原样回放。对外结构走
`public_account`，只回尾部几位，永不把整段 Cookie 下发给浏览器。

同一串 Cookie 重复导入命中同一个 uid（由规范化后的 Cookie 哈希派生），覆盖而
不是新增。Cookie 可按任意顺序粘贴：规范化会按 cookie 名排序，保证 uid 稳定。

另外记一个可选的 `claw_id`（Coze Claw 的 agent id）：缺省时客户端会从
`/agent/list` 的 is_main 条目动态取，取不到回退到 `C.DEFAULT_CLAW_ID`。
"""
from __future__ import annotations

import hashlib
import json
import re

from ..keystore import AccountStore, epoch_from_time, iso_from_epoch
from . import constants as C

_ALLOWED = set(C.AUTH_COOKIE_NAMES)


def parse_cookie_pairs(raw: object) -> dict[str, str]:
    """把整段 Cookie 拆成 `{name: value}`，只保留鉴权相关的名字。"""
    text = str(raw or '').strip()
    text = re.sub(r'^cookie:\s*', '', text, flags=re.I)
    out: dict[str, str] = {}
    for part in text.split(';'):
        part = part.strip()
        if not part or '=' not in part:
            continue
        name, value = part.split('=', 1)
        name = name.strip()
        if name not in _ALLOWED:
            continue
        value = value.strip().strip('"').strip("'")
        if value and name not in out:
            out[name] = value
    return out


def normalize_cookie(raw: object) -> str:
    """规范化整段 Cookie：按名字排序回放，便于派生稳定 uid。

    没有鉴权 Cookie 时（例如只粘了 `foo=bar`）返回清洗后的原文，让调用方自己
    判「缺少 sessionid」——这里不替它报错，保持与 keystore.normalize 同口径。
    """
    text = str(raw or '').strip()
    text = re.sub(r'^cookie:\s*', '', text, flags=re.I)
    pairs = parse_cookie_pairs(text)
    if pairs:
        return '; '.join(f'{name}={pairs[name]}' for name in sorted(pairs))
    return text.strip().strip('"').strip("'")


def has_session_cookie(raw: object) -> bool:
    pairs = parse_cookie_pairs(raw)
    return any(name in pairs for name in C.SESSION_COOKIE_NAMES)


def session_key(raw: object) -> str:
    """登录会话的稳定指纹：`sessionid` / `sessionid_ss` / `sid_tt` 的第一个值。

    其它认证 Cookie（`passport_csrf_token` / `sid_guard` / `uid_tt` 等）会随
    刷新轮换，用整段 Cookie 派生 uid 会让「同一账号刷新后重新导入」变成另一个
    账号；会话 Cookie 在一次登录内稳定，用它做身份键更合适。没有会话 Cookie
    时返回空串，由调用方回退到整段规范化 Cookie。
    """
    pairs = parse_cookie_pairs(raw)
    for name in C.SESSION_COOKIE_NAMES:
        value = pairs.get(name)
        if value:
            return f'{name}={value}'
    return ''


def parse_credentials(raw: object) -> tuple[str, str, str]:
    """从多种写法里解析出 `(cookie, claw_id, name)`。

    支持：
      · 整段 Cookie：`sessionid=...; sid_tt=...`;
      · JSON 对象 / JSON 字符串：`{"cookie": "...", "claw_id": "...", "name": "..."}`
        （也接受 `sessionid` / `token` 作为 cookie 别名，`uid` 作为 name 提示）。
    """
    obj: object = raw
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith('{'):
            try:
                obj = json.loads(text)
            except ValueError:
                obj = None
    if isinstance(obj, dict):
        cookie = ''
        for key in ('cookie', 'cookies', 'sessionid', 'session', 'token', 'value'):
            value = obj.get(key)
            if isinstance(value, str) and value.strip():
                cookie = value.strip()
                break
        if not cookie:
            # `{"sessionid": "...", "sid_tt": "..."}` 这类按 Cookie 名逐个给的写法。
            pairs = [f'{k}={v}' for k, v in obj.items()
                     if k in _ALLOWED and isinstance(v, (str, int))
                     and str(v).strip()]
            cookie = '; '.join(pairs)
        claw = str(obj.get('claw_id') or obj.get('agent_id') or '').strip()
        name = str(obj.get('name') or obj.get('nickname') or obj.get('uid')
                   or '').strip()
        return normalize_cookie(cookie), claw, name
    return normalize_cookie(raw), '', ''


def _extra_public(account: dict) -> dict:
    cookie = str(account.get('cookie') or '')
    pairs = parse_cookie_pairs(cookie)
    return {
        'has_cookie': bool(cookie),
        # 前端把「只有网页 Cookie、没有裸 key」的账号也算有对话凭据。
        'has_token': bool(cookie),
        'token_preview': AccountStore.mask(
            pairs.get('sessionid') or pairs.get('sessionid_ss')
            or pairs.get('sid_tt') or cookie),
        'has_console_token': bool(cookie),
        'console_token_preview': AccountStore.mask(cookie),
        'claw_id': str(account.get('clawId') or ''),
        'auth_mode': 'cookie',
        # Coze 的 user_id_str（= 字节账号新的 business uid）。和 Trae 桌面端
        # 的 uidFusionInfo.newUid / GetUserInfo.UserID 是同一个 ID，面板/脚本
        # 可以拿它把两边的账号认成「同一账号、同一积分池」。
        'shared_uid': str(account.get('userId') or ''),
    }


_STORE = AccountStore(
    'coze',
    id_prefix='co_',
    key_fields=('cookie',),
    normalize=normalize_cookie,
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
def derive_uid(raw: object) -> str:
    """按「会话 Cookie」派生稳定的账号 id（见 `session_key`）。

    没有会话 Cookie 时回退到整段规范化 Cookie（与 `AccountStore.derive_uid`
    同口径）。这样同一账号在 `sid_guard` / `passport_csrf_token` 轮换后重新
    导入仍会命中同一个账号文件，而不是不断新增账号。
    """
    key = session_key(raw) or normalize_cookie(raw)
    if not key:
        raise ValueError('缺少凭据')
    digest = hashlib.sha256(key.encode('utf-8')).hexdigest()[:24]
    return f'co_{digest}'


safe_id = _STORE.safe_id
mask = _STORE.mask
epoch_from_iso = iso_from_epoch  # 兼容其它平台 store 的导出名
epoch_from_time = epoch_from_time

__all__ = [
    'STORE', 'parse_cookie_pairs', 'normalize_cookie', 'has_session_cookie',
    'session_key', 'parse_credentials', 'iso_from_epoch', 'iso_from_time',
    'public_account', 'list_accounts', 'read_account', 'save_account',
    'patch_account', 'delete_account', 'set_weight', 'set_proxy',
    'set_disabled', 'set_checkin_only', 'set_cooling', 'clear_cooling',
    'derive_uid', 'safe_id', 'mask',
]
