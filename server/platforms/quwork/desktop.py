"""从本机 QuWork 客户端只读导入已登录的凭据（Windows 桌面版）。

两个来源，**都只读**：

  · `%APPDATA%\\qurwork-desktop\\qurwork-desktop.sqlite`
      表 `auth_session`（`id = 1`）的 `session_json` 列：登录会话，
      含模型凭据 `llmToken` 与平台 token `accessToken`（+ `expiresAt`，毫秒）。
      以 `mode=ro` 打开，不碰客户端自己的文件。
  · `~/.qurwork-desktop-dsh/.dsh/.credentials.yaml`
      只有模型密钥：`QURIVS_LLM_API_KEY: sk-…`（QuWork 的 DSH 运行时写的）。

两处可能同时存在：sqlite 有平台 token（能签到 / 查积分），yaml 只有模型密钥。
所以合并成一个账号，`llmToken` 优先取 sqlite（它才是客户端当前真正在用的），
缺了再用 yaml 的；两处 `llmToken` 不同则视为两个账号分别导入
（`import_account` 按 llmToken 去重）。

目录可用环境变量覆盖：`QUWORK_USER_DATA_DIR`（桌面端 userData）、
`QUWORK_DSH_HOME`（DSH 运行时目录，默认 `~/.qurwork-desktop-dsh`）。
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path
from urllib.parse import quote

APP_DIR_NAME = 'qurwork-desktop'
DB_NAME = 'qurwork-desktop.sqlite'
DSH_DIR_NAME = '.qurwork-desktop-dsh'
CREDENTIALS_REL = Path('.dsh') / '.credentials.yaml'
LLM_KEY_NAME = 'QURIVS_LLM_API_KEY'

_LLM_KEY_RE = re.compile(
    r'^\s*' + re.escape(LLM_KEY_NAME) + r'\s*:\s*(.+?)\s*$', re.MULTILINE)


def user_data_dir() -> Path:
    override = str(os.environ.get('QUWORK_USER_DATA_DIR') or '').strip()
    if override:
        return Path(override).expanduser()
    roaming = str(os.environ.get('APPDATA') or '').strip()
    if roaming:
        return Path(roaming) / APP_DIR_NAME
    return Path.home() / 'AppData' / 'Roaming' / APP_DIR_NAME


def dsh_dir() -> Path:
    override = str(os.environ.get('QUWORK_DSH_HOME') or '').strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / DSH_DIR_NAME


def db_path() -> Path:
    return user_data_dir() / DB_NAME


def credentials_path() -> Path:
    return dsh_dir() / CREDENTIALS_REL


def storage_paths() -> list[dict]:
    paths: list[dict] = []
    if db_path().is_file():
        paths.append({'path': db_path(), 'user': Path.home().name})
    if credentials_path().is_file():
        paths.append({'path': credentials_path(), 'user': Path.home().name})
    return paths


def _clean(value: object) -> str:
    text = str(value or '').strip()
    if text[:1] in '"\'' and text[-1:] == text[:1]:
        text = text[1:-1].strip()
    if text.lower().startswith('bearer '):
        text = text[7:].strip()
    return text


def _yaml_key_from(text: str) -> str:
    match = _LLM_KEY_RE.search(text or '')
    return _clean(match.group(1)) if match else ''


def _read_yaml_key() -> str:
    try:
        text = credentials_path().read_text(encoding='utf-8', errors='replace')
    except OSError:
        return ''
    return _yaml_key_from(text)


def _read_session_from(path: Path) -> dict:
    """`auth_session` 的 `session_json` → 会话字典（读不到返回空）。"""
    if not path.is_file():
        return {}
    uri = 'file:' + quote(str(path).replace('\\', '/'), safe='/:') + '?mode=ro'
    try:
        con = sqlite3.connect(uri, uri=True, timeout=2.0)
    except sqlite3.Error:
        return {}
    try:
        rows = con.execute(
            'SELECT session_json FROM auth_session ORDER BY id LIMIT 5'
        ).fetchall()
    except sqlite3.Error:
        return {}
    finally:
        try:
            con.close()
        except sqlite3.Error:
            pass
    for (raw,) in rows:
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if isinstance(data, dict) and data:
            return data
    return {}


def _read_session() -> dict:
    return _read_session_from(db_path())


def _expire_of(session: dict) -> float:
    for key in ('expiresAt', 'expires_at', 'expireAt', 'expire'):
        value = session.get(key)
        try:
            number = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if number <= 0:
            continue
        return number / 1000 if number >= 1e12 else number
    return 0.0


def _phone_of(session: dict) -> str:
    for container in (session, session.get('user') if isinstance(
            session.get('user'), dict) else {}):
        for key in ('phone', 'mobile', 'phoneNumber', 'phone_number'):
            value = str(container.get(key) or '').strip()  # type: ignore[union-attr]
            if value:
                return value
    return ''


def _accounts_from(session: dict, yaml_key: str) -> list[dict]:
    """把会话字典 + yaml 模型密钥组合成 `import_account` 认识的对象列表。"""
    llm_from_db = ''
    for key in ('llmToken', 'llm_token', 'llmApiKey', 'llm_api_key'):
        llm_from_db = _clean(session.get(key))
        if llm_from_db:
            break
    platform_token = ''
    for key in ('accessToken', 'access_token', 'token'):
        platform_token = _clean(session.get(key))
        if platform_token:
            break
    expire_at = _expire_of(session)
    phone = _phone_of(session)

    out: list[dict] = []
    primary = llm_from_db or yaml_key
    if primary:
        out.append({
            'llmToken': primary,
            'token': platform_token,
            'expireAt': expire_at,
            'phone': phone,
            'name': f'QuWork 桌面端{"（" + phone[-4:] + "）" if phone else ""}',
            'source': 'desktop',
        })
    # yaml 里的模型密钥与 sqlite 的不是同一把：是另一个账号（只配了模型凭据）。
    if yaml_key and llm_from_db and yaml_key != llm_from_db:
        out.append({
            'llmToken': yaml_key,
            'token': '',
            'phone': '',
            'name': 'QuWork 桌面端（DSH 凭据）',
            'source': 'desktop',
        })
    return out


def read_accounts() -> list[dict]:
    """产出 `import_account` 认识的对象列表（可能为空）。"""
    return _accounts_from(_read_session(), _read_yaml_key())


def _session_from_bytes(raw: bytes) -> dict:
    """把登录器上传的 sqlite 字节写成临时文件，复用公共的只读查询。"""
    import tempfile
    with tempfile.TemporaryDirectory(prefix='quwork-db-') as tmp:
        path = Path(tmp) / DB_NAME
        try:
            path.write_bytes(raw)
        except OSError:
            return {}
        return _read_session_from(path)


def read_bundle(files: object) -> list[dict]:
    """登录器「从本机导入」：解客户端上传的 sqlite + yaml 凭据。

    与 `read_accounts` 的区别只在**文件从哪来**：那条路径读的是 token-farm
    所在机器，这里读的是用户电脑（经登录器上传）。两个来源都是明文
    （sqlite 的 `session_json` / yaml 的 `QURIVS_LLM_API_KEY`），客户端只负责
    按路径读成 base64，解析与字段提取都在服务端。
    """
    from .. import bundle as bundle_mod

    blobs = bundle_mod.read(files)
    db_blobs = blobs.get(DB_NAME) or []
    yaml_blobs = blobs.get(CREDENTIALS_REL.name) or []
    session: dict = {}
    for raw in db_blobs:
        session = _session_from_bytes(raw)
        if session:
            break
    yaml_key = ''
    for raw in yaml_blobs:
        yaml_key = _yaml_key_from(raw.decode('utf-8', errors='replace'))
        if yaml_key:
            break
    return _accounts_from(session, yaml_key)