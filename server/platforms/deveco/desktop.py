"""从本机官方 CLI（`devecocli auth login`）只读导入 jwtToken。

CLI 把 jwtToken 存在 `~/.config/deveco-cli/token.enc`，是一个 AES-256-GCM
信封（`{version, algorithm, ciphertext, iv, authTag, timeStamp, kekId}`）：

  · `token.enc`        jwtToken 的密文，密钥是 32 字节 DEK；
  · `token.dek`        DEK 的密文（同一信封格式），密钥是 KEK；
  · `keys/<kekId>.bin` 32 字节随机 KEK，`kekId` ∈ `kek-v1..v3`。

三者都是本机普通文件，**没有** DPAPI / 系统钥匙串参与，所以纯标准库就能解开；
解密复用 `qoder/_vendor/qoder_sign.py` 的纯 Python AES-GCM（部署环境不保证装
了 `cryptography`，为一个可选的导入功能加二进制依赖不划算）。

路径规则照抄 CLI 的 `getLocalTokenFilePath` / `gl`：

  · config 目录 = `DEVECO_CLI_DATA_DIR`，否则 `~/.config/deveco-cli`；
  · KEK 目录固定 `~/.local/share/deveco-cli/keys`，**不**跟着 config 目录走；
  · `DEVECO_CLI_AUTH_SOURCE=deveco-code` 时改读 `DEVECO_CODE_AUTH_DIR`，KEK 在
    `<该目录>/keys`（DevEco Code 插件托管的会话，CLI 自己不碰凭据）。

本模块**只读**：不写、不迁移、不修复客户端文件；客户端没登录（没有
`token.enc`）不算错误，安静跳过；文件在但解不开才回报一条错误，交给界面显示。
"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
from typing import Any

from ..qoder._vendor.qoder_sign import aes_gcm_decrypt
from . import constants as C

__all__ = ['stores', 'storage_paths', 'read_accounts']

_DEK_LEN = 32
_AUTH_SOURCE_DEVECO_CODE = 'deveco-code'


def _env(name: str) -> str:
    return str(os.environ.get(name) or '').strip()


def _expand(raw: str) -> Path:
    return Path(os.path.expanduser(raw))


def stores() -> list[dict[str, Any]]:
    """候选凭据目录：`{config, keys, source}`（按 CLI 的 auth-source 选一条）。"""
    if _env('DEVECO_CLI_AUTH_SOURCE') == _AUTH_SOURCE_DEVECO_CODE:
        raw = _env('DEVECO_CODE_AUTH_DIR')
        if not raw:
            return []
        config = _expand(raw)
        return [{'config': config, 'keys': config / 'keys',
                 'source': 'deveco-code'}]
    raw = _env('DEVECO_CLI_DATA_DIR')
    config = _expand(raw) if raw else (
        Path.home().joinpath(C.CLI_CONFIG_DIR, C.CLI_APP_NAME))
    keys = Path.home().joinpath(*C.CLI_KEK_DIR)
    return [{'config': config, 'keys': keys, 'source': 'cli'}]


def _token_path(store: dict[str, Any]) -> Path:
    return Path(store['config']) / C.CLI_TOKEN_FILE


def storage_paths() -> list[dict[str, str]]:
    """导入来源（面板的「来源」列表用）；路径仅用于展示，不回传明文。"""
    out: list[dict[str, str]] = []
    for store in stores():
        path = _token_path(store)
        if path.is_file():
            out.append({'path': str(path), 'user': store['source']})
    return out


def _b64(raw: object, name: str) -> bytes:
    text = str(raw or '').strip()
    if not text:
        raise ValueError(f'加密信封缺少 {name}')
    try:
        return base64.b64decode(text, validate=True)
    except (ValueError, TypeError) as exc:
        raise ValueError(f'加密信封的 {name} 不是合法 base64') from exc


def _decrypt(blob: object, key: bytes) -> bytes:
    """解开一个 CLI 加密信封；信封形状不对或密钥错都抛 ValueError。"""
    if not isinstance(blob, dict):
        raise ValueError('不是 deveco-cli 的加密信封')
    if str(blob.get('algorithm') or '') != 'aes-256-gcm':
        raise ValueError(f"不支持的算法：{blob.get('algorithm') or '空'}")
    ciphertext = _b64(blob.get('ciphertext'), 'ciphertext')
    iv = _b64(blob.get('iv'), 'iv')
    tag = _b64(blob.get('authTag'), 'authTag')
    if len(tag) != 16:
        raise ValueError('加密信封的 authTag 长度不对')
    try:
        return aes_gcm_decrypt(key, iv, ciphertext + tag)
    except (ValueError, KeyError) as exc:
        raise ValueError('解密失败（KEK 与本机文件不匹配）') from exc


def _read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f'读取 {path.name} 失败：{exc}') from exc


def _read_jwt(store: dict[str, Any]) -> str:
    """`token.enc` → jwtToken。信封 / 密钥 / 明文格式任何一步不对都抛 ValueError。"""
    config = Path(store['config'])
    wrapper = _read_json(config / C.CLI_KEY_FILE)
    kek_id = str(wrapper.get('kekId') or '') if isinstance(wrapper, dict) else ''
    if kek_id not in C.CLI_KEK_VERSIONS:
        raise ValueError(f'未知的 kekId：{kek_id or "空"}')
    kek_path = Path(store['keys']) / f'{kek_id}.bin'
    try:
        kek = kek_path.read_bytes()
    except OSError as exc:
        raise ValueError(f'读取 KEK 失败：{kek_path}') from exc
    if len(kek) != _DEK_LEN:
        raise ValueError(f'KEK 长度不对（{len(kek)} 字节）')
    dek = _decrypt(wrapper, kek)
    if len(dek) != _DEK_LEN:
        raise ValueError('DEK 长度不对')
    try:
        jwt = _decrypt(_read_json(_token_path(store)), dek).decode('utf-8').strip()
    except UnicodeDecodeError as exc:
        raise ValueError('jwtToken 不是合法文本') from exc
    if jwt.count('.') != 2:
        raise ValueError('解出来的 jwtToken 格式不对')
    return jwt


def read_accounts() -> list[dict[str, str]]:
    """读取本机客户端已登录的账号。

    返回 `{jwtToken, path, source}`（成功）或 `{path, source, error}`（失败）。
    客户端没登录（没有 `token.enc`）直接跳过，不产生错误项。
    """
    out: list[dict[str, str]] = []
    for store in stores():
        path = _token_path(store)
        if not path.is_file():
            continue
        try:
            jwt = _read_jwt(store)
        except ValueError as exc:
            out.append({'path': str(path), 'source': store['source'],
                        'error': str(exc)})
        else:
            out.append({'jwtToken': jwt, 'path': str(path),
                        'source': store['source']})
    return out
