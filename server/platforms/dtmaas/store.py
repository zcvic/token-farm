"""蚂蚁数科 DTMaaS 账号文件存储。

位置：`<DATA_DIR>/platforms/dtmaas/accounts/<uid>.json`

三种凭据字段，用途互相独立：

  · **apiKey**（`sk-…`）：对话与模型目录，`Authorization: Bearer`；
  · **cookie**（`maas.antdigital.com` 控制台会话）：查询 Credits 余额、
    校验租户，导入时可能整行粘贴 cURL / 浏览器请求头；
  · **tenantId**：控制台租户 ID，查积分 URL 的一部分；缺省时可从控制台
    `userInfo` 里自动解析并回填。

同一把 API Key / 同一段 Cookie / 同一个 tenantId 重复导入命中同一个 `uid`，
覆盖而不是新增。对外结构走 `public_account`，明文只落盘。
"""
from __future__ import annotations

import re

from ..keystore import (AccountStore, epoch_from_iso, epoch_from_time,
                        iso_from_epoch, normalize_token)

_COOKIE_CURL_HEADER = re.compile(
    r'''(?:^|\s)(?:-H|--header)\s+(['"])cookie\s*:\s*([^'"\n]*)\1''',
    re.IGNORECASE)
_COOKIE_CURL_FLAG = re.compile(
    r'''(?:^|\s)(?:-b|--cookie)\s+(['"])([^'"\n]*)\1''', re.IGNORECASE)
_COOKIE_JSON_PAIR = re.compile(
    r'''["']cookie["']\s*=\s*["']([^"'\n]*)["']''', re.IGNORECASE)
_COOKIE_PS_PAIR = re.compile(
    r'''(?:^|\s)cookie\s*=\s*["']([^"'\n]*)["']''', re.IGNORECASE)
_COOKIE_HEADER_LINE = re.compile(r'''^\s*cookie\s*:\s*(.+)$''', re.IGNORECASE)
_COOKIE_PREFIX = re.compile(r'''^cookie\s*:\s*''', re.IGNORECASE)


def _extra_public(account: dict) -> dict:
    cookie = str(account.get('cookie') or '')
    tenant = str(account.get('tenantId') or '').strip()
    return {
        # 前端据此显示控制台会话 / 积分入口；没有 Cookie 时仍可正常对话。
        'has_console_token': bool(cookie),
        'console_token_preview': AccountStore.mask(cookie),
        'tenant_id': tenant,
        'has_tenant_id': bool(tenant),
    }


_STORE = AccountStore(
    'dtmaas',
    id_prefix='dt_',
    key_fields=('apiKey', 'cookie', 'tenantId'),
    extra_public=_extra_public,
)


def normalize_key(raw: object) -> str:
    """清洗 API Key：去掉 `Bearer ` / `authorization:` 前缀、引号与空白。"""
    return normalize_token(raw)


def normalize_cookie(value: object) -> str:
    """从任意粘贴内容里抽出控制台 Cookie。

    与 `dsh-antdigital-credits` 的 `normalizeCookie` 同口径：逐行、非回溯的
    规则依次识别 cURL `-H/--header` / `-b/--cookie`、JSON `"cookie"="…"`、
    PowerShell `cookie = "…"`、`Cookie:` 头行，最后退回整段文本。多行粘贴
    只取命中的那一行，空白折叠成单空格。
    """
    if not isinstance(value, str):
        return ''
    lines = value.replace('\r\n', '\n').replace('\r', '\n').split('\n')

    def find(pattern: re.Pattern[str]):
        for line in lines:
            match = pattern.search(line)
            if match is not None:
                return match
        return None

    captured: str | None = None
    match = find(_COOKIE_CURL_HEADER)
    if match is not None:
        captured = match.group(2)
    if captured is None:
        match = find(_COOKIE_CURL_FLAG)
        if match is not None:
            captured = match.group(2)
    if captured is None:
        match = find(_COOKIE_JSON_PAIR)
        if match is not None:
            captured = match.group(1)
    if captured is None:
        match = find(_COOKIE_PS_PAIR)
        if match is not None:
            captured = match.group(1)
    if captured is None:
        match = find(_COOKIE_HEADER_LINE)
        if match is not None:
            captured = match.group(1)
    if captured is None:
        captured = value
    raw = _COOKIE_PREFIX.sub('', captured.strip())
    return re.sub(r'\s+', ' ', raw).strip()


def normalize_tenant_id(raw: object) -> str:
    """清洗租户 ID：去空白与包裹引号。"""
    return str(raw or '').strip().strip('"').strip("'").strip()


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
    'normalize_key', 'normalize_cookie', 'normalize_tenant_id',
    'public_account', 'list_accounts', 'read_account', 'save_account',
    'patch_account', 'delete_account', 'set_weight', 'set_proxy',
    'set_disabled', 'set_checkin_only', 'set_cooling', 'clear_cooling',
    'derive_uid', 'safe_id', 'mask',
]
