"""从本机果办（OfficeAce）桌面端只读导入模型网关凭据。

⚠ 这里**只**读模型网关那一半：`~/.office-claw/.jiuwenclaw/config/routing_state/
users/<账号ID>/models.json`（也接受 `~/.office-claw/config/routing_state/users`
与 `~/.jiuwenclaw/config/routing_state/users`）。

  ✅ `api_base` / `model_api_url_base` —— 网关基址（形如 `…/v2` 或裸域名）
  ✅ `api_key`（常是 `key:secret`）或 `custom_headers.Authorization`
     （`Basic base64(key:secret)`）

**读不到**订阅面 STS 三元组：那是 OAuth 换来的临时凭据，不落在这份配置里
（见 `OfficeAce-Daily/officeace_get_token.py` 的说明）。所以从本机导入的账号
**能对话、不能签到 / 查额度**——适配器会如实说「不支持」，绝不伪造 0。要控制面
能力请走网页登录。

会话文件 `~/.office-claw/session.cookie` 是 DPAPI 加密的，导入它需要在
Windows 上调 `CryptUnprotectData`；那属于「用浏览器替用户做加密」，收益只
限于「本来就要登录」的场景，这里不做（与参考实现的取舍一致）。

目录可用环境变量覆盖：`OFFICEACE_CLIENT_DIR`（models.json 文件或搜索根目录）。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from . import client, constants as C

_MAX_FILES = 12


def _roots() -> list[Path]:
    override = str(os.environ.get('OFFICEACE_CLIENT_DIR') or '').strip()
    if override:
        return [Path(override).expanduser()]
    return [Path(root).expanduser() for root in C.DESKTOP_ROOTS]


def _models_files(root: Path) -> list[Path]:
    """root 可能是 models.json 本身、账号目录、或 `users/` 搜索根。"""
    if root.is_file() and root.name == C.DESKTOP_MODELS_FILE:
        return [root]
    if not root.is_dir():
        return []
    direct = root / C.DESKTOP_MODELS_FILE
    if direct.is_file():
        return [direct]
    out: list[Path] = []
    try:
        children = sorted(root.iterdir())
    except OSError:
        return []
    for child in children:
        if not child.is_dir():
            continue
        candidate = child / C.DESKTOP_MODELS_FILE
        if candidate.is_file():
            out.append(candidate)
        if len(out) >= _MAX_FILES:
            break
    return out


def storage_paths() -> list[dict]:
    """本机找到的 models.json 清单（给导入结果的 `sources` 用）。"""
    seen: set[str] = set()
    out: list[dict] = []
    for root in _roots():
        for path in _models_files(root):
            key = str(path.resolve()) if path.exists() else str(path)
            if key in seen:
                continue
            seen.add(key)
            out.append({'path': path, 'user': path.parent.name})
    return out


def _first_text(entry: dict, names: tuple[str, ...]) -> str:
    for name in names:
        value = entry.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ''


def _entry_of(data: object) -> list[dict]:
    """models.json 可能是数组、或 `{models: [...]}` / `{providers: {...}}`。"""
    if isinstance(data, list):
        return [row for row in data if isinstance(row, dict)]
    if not isinstance(data, dict):
        return []
    for key in ('models', 'providers', 'entries', 'items'):
        value = data.get(key)
        if isinstance(value, list):
            return [row for row in value if isinstance(row, dict)]
        if isinstance(value, dict):
            rows = []
            for name, row in value.items():
                if isinstance(row, dict):
                    rows.append({'id': str(name), **row})
            if rows:
                return rows
    if data.get('api_key') or data.get('apiKey') or data.get('model_auth_info'):
        return [data]
    return []


def _parse(entry: dict) -> dict | None:
    """一条模型记录 → `{maasBaseUrl, modelAppKey, modelAppSecret, name, id}`。"""
    base = _first_text(entry, ('model_api_url_base', 'api_base', 'apiBase',
                               'base_url', 'baseUrl'))
    key = _first_text(entry, ('api_key', 'apiKey', 'model_app_key',
                              'modelAppKey', 'key'))
    secret = _first_text(entry, ('api_secret', 'apiSecret', 'model_app_secret',
                                 'modelAppSecret', 'secret'))
    if key and not secret:
        key, secret = client.split_key_secret(key)
    headers = entry.get('custom_headers') or entry.get('customHeaders')
    if isinstance(headers, dict):
        for name, value in headers.items():
            if str(name).lower() == 'authorization':
                h_key, h_secret = client.decode_basic(value)
                if h_key:
                    key, secret = h_key, h_secret
    nested = entry.get('model_auth_info')
    if isinstance(nested, dict) and not key:
        key = str(nested.get('model_app_key') or '').strip()
        secret = str(nested.get('model_app_secret') or '').strip()
        if not base:
            base = str(nested.get('model_api_url_base') or '').strip()
    if not key or not secret:
        return None
    return {
        'id': _first_text(entry, ('id', 'model', 'name')),
        'name': _first_text(entry, ('name', 'provider', 'label')),
        'maasBaseUrl': base,
        'modelAppKey': key,
        'modelAppSecret': secret,
    }


def _read_file(path: Path) -> list[dict]:
    try:
        data: Any = json.loads(path.read_text(encoding='utf-8', errors='replace'))
    except (OSError, ValueError):
        return []
    out: list[dict] = []
    for entry in _entry_of(data):
        parsed = _parse(entry)
        if parsed is not None:
            parsed['sourcePath'] = str(path)
            out.append(parsed)
    return out


def read_accounts() -> list[dict]:
    """本机能读到的模型网关凭据（按 `appKey:appSecret` 去重）。"""
    seen: set[str] = set()
    out: list[dict] = []
    for item in storage_paths():
        for parsed in _read_file(Path(item['path'])):
            fingerprint = f"{parsed['modelAppKey']}:{parsed['modelAppSecret']}"
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            out.append({
                **parsed,
                'source': 'desktop',
                'nickname': parsed.get('name') or '',
            })
    return out


def read_bundle(files: object) -> list[dict]:
    """登录器「从本机导入」：解客户端上传的 `models.json`。

    与 `read_accounts` 的区别只在**文件从哪来**：那条路径读的是 token-farm
    所在机器，这里读的是用户电脑（经登录器上传）。`models.json` 是明文 JSON，
    客户端只负责按路径读成 base64；解析与字段提取都在服务端。
    """
    from .. import bundle as bundle_mod

    blobs = bundle_mod.read(files)
    seen: set[str] = set()
    out: list[dict] = []
    for raw in blobs.get(C.DESKTOP_MODELS_FILE) or ():
        try:
            data: Any = json.loads(raw.decode('utf-8-sig'))
        except (UnicodeDecodeError, ValueError):
            continue
        for entry in _entry_of(data):
            parsed = _parse(entry)
            if parsed is None:
                continue
            fingerprint = f"{parsed['modelAppKey']}:{parsed['modelAppSecret']}"
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            out.append({
                **parsed,
                'source': 'desktop',
                'nickname': parsed.get('name') or '',
            })
    return out
