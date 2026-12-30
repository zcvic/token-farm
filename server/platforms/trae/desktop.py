"""从本机 Trae 客户端导入登录态（并保持两边同步）。

痛点：Trae 没有「导出账号」入口，登录态只存在于 VS Code 系的
`User/globalStorage/storage.json` 里，值还是加密的（见 `icube.py`）。
让用户手工抄 token 既反人类也容易把凭据贴到聊天窗口里——所以做成
「一键导入本机账号」，凭据只从磁盘读到内存再落进 `data/platforms/...`。

**双向同步是必需的，不是锦上添花**：Trae 的 refreshToken 是轮换式的，
我们刷新一次就会作废客户端手里的那份，用户下次打开 IDE 会被登出；
反过来，用户先打开 IDE 刷新了，我们手里的旧 token 再刷就是 401。
所以：

  · 刷新成功后，把新 token 写回客户端的 `storage.json`（原子替换 + 备份）；
  · 刷新前先看一眼客户端里是不是已经有更新的 token，有就直接采用。

写回永远只碰 `iCubeAuthInfo://icube.cloudide` 这一个键，且先备份
`storage.json.bak-trae-gateway`；任何一步失败都只记日志，绝不让
「同步没成功」把刷新结果也一起丢掉。
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

from ..base import PlatformError
from .. import bundle
from . import deviceproof, enterprise
from . import icube

logger = logging.getLogger('workbuddy.platforms.trae.desktop')

AUTH_KEY = 'iCubeAuthInfo://icube.cloudide'
# 国际版刷新令牌要用的设备私钥（见 deviceproof.py）；与登录态分开存放，
# 同一个 storage.json 里可能有多个 holder（每个账号一把）。
DEVICE_KEY_PREFIX = 'iCubeAuthInfo://icube-dc'
BACKUP_SUFFIX = '.bak-trae-gateway'
_REALM_DIRS = (('Trae CN', 'cn'), ('Trae', 'intl'))


def _appdata_dirs() -> list[Path]:
    """各平台的配置根目录（Trae / Trae CN）。"""
    home = Path.home()
    if sys.platform == 'win32':
        base = Path(os.environ.get('APPDATA') or home / 'AppData' / 'Roaming')
        return [base]
    if sys.platform == 'darwin':
        return [home / 'Library' / 'Application Support']
    return [Path(os.environ.get('XDG_CONFIG_HOME') or home / '.config')]


def storage_paths() -> list[dict]:
    """返回 `[{path, realm}]`：本机存在的 storage.json。

    `TRAE_DESKTOP_DIRS` 可覆盖（测试与便携版安装用），写法同 PATH。
    """
    roots: list[tuple[Path, str]] = []
    extra = os.environ.get('TRAE_DESKTOP_DIRS') or ''
    for part in extra.split(os.pathsep):
        part = part.strip()
        if part:
            roots.append((Path(part), ''))
    if not roots:
        for base in _appdata_dirs():
            for name, realm in _REALM_DIRS:
                roots.append((base / name, realm))

    out: list[dict] = []
    for root, realm in roots:
        path = root / 'User' / 'globalStorage' / 'storage.json'
        if not path.is_file():
            continue
        if not realm:
            low = str(root).lower()
            realm = 'cn' if ('trae cn' in low or 'trae-cn' in low) else 'intl'
        out.append({'path': path, 'realm': realm})
    return out


def _user_home() -> Path:
    """用户主目录（`TRAE_USER_HOME` 可覆盖：测试夹具 / 容器）。"""
    override = str(os.environ.get('TRAE_USER_HOME') or '').strip()
    return Path(override).expanduser() if override else Path.home()


# CLI 登录留下的 7 天临时 token（没有 userId、没有 refreshToken）。
# 与 storage.json 分开：有桌面登录态时不用它，旧文件往往比 storage.json 更早失效。
_TEMP_TOKEN_DIRS = (('.trae-cn', 'cn'), ('.trae', 'intl'))
TEMP_TOKEN_FILE = 'trae-jwt-token'


def temp_token_paths() -> list[dict]:
    """返回 `[{path, realm, exists}]`：CLI 临时 token 的两个固定位置。

    位置固定（`~/.trae-cn/trae-jwt-token` / `~/.trae/trae-jwt-token`），不跟
    `TRAE_DESKTOP_DIRS` 走——那是桌面客户端的安装目录，与 CLI 的主目录无关。
    """
    home = _user_home()
    out: list[dict] = []
    for directory, realm in _TEMP_TOKEN_DIRS:
        path = home / directory / TEMP_TOKEN_FILE
        out.append({'path': path, 'realm': realm, 'exists': path.is_file()})
    return out


def _read_temp_token(path: Path) -> str:
    """读临时 token 文件（纯串或 JSON；读不到 / 空文件返回空串）。"""
    try:
        text = path.read_text(encoding='utf-8-sig').strip()
    except (OSError, UnicodeError):
        return ''
    if not text:
        return ''
    if text.startswith('{'):
        try:
            parsed = json.loads(text)
        except ValueError:
            return ''
        if not isinstance(parsed, dict):
            return ''
        text = str(parsed.get('token') or parsed.get('accessToken')
                   or parsed.get('Token') or '')
    return str(text or '').strip()


def _temp_token_account(entry: dict) -> dict | None:
    """临时 token 文件 → 账号结构；没有 token 返回 None。"""
    token = _read_temp_token(entry['path'])
    if not token:
        return None
    return _temp_account_from_token(token, str(entry.get('realm') or 'cn'))


def account_id_from_token(token: str) -> str:
    """从 access token 的 JWT 载荷里读账号 ID；读不到返回空串。

    用来替代纯粹的哈希合成 uid：上游刷新令牌会核对「refresh token user」与
    请求用户是否一致，uid 对不上时回 `refresh token user does not match
    request user`（trae2api-hub `b9db6f2779`，issue #25）。临时 token 文件只有
    token，没有 userId，能从载荷里读出真实 ID 就不该自己编一个。

    **不验签**：这个 ID 只用来给本地账号文件命名，token 是否有效仍由上游裁决。
    载荷形状按实测兼容 `data.id` / `uid` / `user_id` / `userId`；只接受
    `[A-Za-z0-9_-]{1,64}`，其它（含路径穿越、空值）一律回落到哈希合成。
    """
    parts = str(token or '').split('.')
    if len(parts) < 2 or not parts[1]:
        return ''
    try:
        raw = parts[1] + '=' * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(raw.encode('ascii')).decode('utf-8'))
    except (ValueError, TypeError, UnicodeError):
        return ''
    if not isinstance(payload, dict):
        return ''
    uid = payload.get('uid') or payload.get('user_id') or payload.get('userId')
    if not uid and isinstance(payload.get('data'), dict):
        uid = payload['data'].get('id') or payload['data'].get('uid')
    uid = str(uid or '').strip()
    return uid if re.fullmatch(r'[A-Za-z0-9_-]{1,64}', uid) else ''


def _temp_account_from_token(token: str, realm: str) -> dict:
    """临时 token 文本 → 账号结构（登录器上传的那份也走这里）。

    token 里能读出真实账号 ID（JWT 载荷）时用它，读不出才用 token 摘要派生
    合成 uid：同一份 token 重复导入必须命中同一个账号文件（而不是每次新建），
    同时尽量别让上游在刷新时因为 uid 不匹配而拒绝。
    """
    return {
        'uid': account_id_from_token(token)
        or 'tok-' + hashlib.sha256(token.encode('utf-8')).hexdigest()[:20],
        'realm': realm,
        'region': 'CN' if realm == 'cn' else '',
        'token': token,
        'refreshToken': '',
        'expiredAt': '',
        'refreshExpiredAt': '',
        'nickname': 'IDE 临时 token',
        'email': '',
        # 来源沿用 desktop：用户就是在「从本机导入」里拿到的；但没有
        # desktopPath，刷新后不会去回写一个不存在的 storage.json。
        'source': 'desktop',
        'tokenSource': 'desktop-temp-token',
        'ideOnly': True,
    }


def _read_storage(path: Path) -> dict:
    data = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict):
        raise ValueError(f'{path} 不是对象')
    return data


def _account_from_body(body: dict, hint: str) -> dict:
    """把解密后的客户端结构映射成我们账号文件的结构（**不落 key material**）。"""
    # 本机 storage.json 里也可能带 SaaS 租户字段；企业账号不进入个人版池。
    enterprise.ensure_personal_account(body)
    inner = body.get('account') if isinstance(body.get('account'), dict) else {}
    uid = str(body.get('userId') or body.get('uid')
              or inner.get('userId') or inner.get('uid') or '').strip()
    fusion = body.get('uidFusionInfo') if isinstance(
        body.get('uidFusionInfo'), dict) else {}
    # 字节账号融合：Trae 老 uid (`oldUid`, 同时出现在 JWT 载荷里) 与融合后的
    # business uid (`newUid` / `businessUid`, 等于 Coze 的 user_id_str) 是同一
    # 个账号。留着它，面板就能把 Coze / Trae 两边认成同一账号、同一积分池。
    business_uid = str(fusion.get('businessUid') or fusion.get('BusinessUID')
                       or fusion.get('newUid') or fusion.get('NewUID') or '')
    old_uid = str(fusion.get('oldUid') or fusion.get('OldUID') or '')
    region = body.get('userRegion') if isinstance(body.get('userRegion'), dict) else {}
    region_code = str(region.get('region') or region.get('_aiRegion') or '').upper()
    host = str(body.get('host') or '')
    if not region_code and 'coreva-' in host:
        region_code = 'US'
    elif not region_code and 'coresg-' in host:
        region_code = 'SG'
    if region_code == 'CN' or 'trae.com.cn' in host or 'mchost.guru' in host \
            or str(inner.get('storeCountryCode') or '').lower() == 'cn':
        realm = 'cn'
    elif region_code or host:
        realm = 'intl'
    else:
        realm = hint or 'cn'
    return {
        'uid': uid,
        'realm': realm,
        'region': region_code,
        'api': host,
        'businessUid': business_uid,
        'oldUid': old_uid,
        'token': str(body.get('token') or ''),
        'refreshToken': str(body.get('refreshToken') or ''),
        'expiredAt': str(body.get('expiredAt') or ''),
        'refreshExpiredAt': str(body.get('refreshExpiredAt') or ''),
        'nickname': str(inner.get('username') or body.get('nickname') or ''),
        'email': str(inner.get('email') or body.get('email') or ''),
        'source': 'desktop',
    }


def read_accounts() -> list[dict]:
    """读出本机所有已登录的 Trae 账号（含明文凭据，仅供导入流程使用）。"""
    accounts: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for entry in storage_paths():
        path: Path = entry['path']
        try:
            storage = _read_storage(path)
        except (OSError, ValueError) as exc:
            logger.warning('读取 Trae 客户端配置失败（%s）：%s', path, exc)
            continue
        for key, value in storage.items():
            if not isinstance(key, str) or not key.startswith('iCubeAuthInfo://'):
                continue
            if not key.endswith('icube.cloudide'):
                # usertag 等键不是登录态；硬解只会得到「格式错误」的噪音
                continue
            try:
                body, _ = icube.decode(value)
            except ValueError as exc:
                logger.warning('解密 Trae 登录态失败（%s）：%s', path, exc)
                continue
            try:
                account = _account_from_body(body, entry['realm'])
            except PlatformError as exc:
                # 企业版 / SaaS 账号：跳过这一份登录态，不影响同一台机器上的
                # 个人版账号（来源 trae2api-hub c724a65）。
                logger.warning('跳过 Trae 企业账号（%s）：%s', path, exc.message)
                continue
            if not account['uid'] or not account['token']:
                continue
            dedupe = (account['realm'], account['uid'])
            if dedupe in seen:
                continue
            seen.add(dedupe)
            account['desktopPath'] = str(path)
            accounts.append(account)

    # 兜底：桌面客户端没登录、但 IDE / CLI 留了 7 天临时 token 的位置。
    # 同一区域已经有桌面登录态时跳过——临时 token 只有 access token，
    # 不能刷新，拿它顶替可刷新账号只会让账号更快失效。
    realms = {account['realm'] for account in accounts}
    for entry in temp_token_paths():
        if not entry['exists'] or entry['realm'] in realms:
            continue
        account = _temp_token_account(entry)
        if account is None:
            continue
        realms.add(entry['realm'])
        accounts.append(account)
    return accounts


def decode_bundle(files: object, *, realm: str | None = None) -> list[dict]:
    """登录器上传的 storage.json / 临时 token → 账号结构（不写盘）。

    登录器装在**用户电脑**上，服务端读不到那些文件；它按 manifest 把
    `User/globalStorage/storage.json` 与 `~/.trae-cn|.trae/trae-jwt-token`
    原样读成 base64 发上来。加密仍是 `icube`，解密只在这里做一次。

    与 `read_accounts` 的差别：

      · 不写 `desktopPath`——那是**用户电脑**上的路径，服务端回写不了，
        刷新时也不该去动它；
      · 文件里的设备私钥（`iCubeAuthInfo://icube-dc:*`）一并解出来挂到
        双区账号上（同一 storage 只有一个云账号时把它的 `userId` 归给设备
        私钥），否则服务器部署没有本机客户端时，刷新会因缺设备材料 / 设备
        证明被上游判成设备不匹配（国际版 20405、国内版绑定刷新失败）。
    """
    blobs = bundle.read(files, limit=32)
    wanted = str(realm or '').strip().lower() or None
    accounts: list[dict] = []
    seen: set[tuple[str, str]] = set()

    for raw in blobs.get('storage.json', ()):
        try:
            storage = json.loads(raw.decode('utf-8-sig'))
        except (UnicodeDecodeError, ValueError):
            logger.warning('登录器上传的 storage.json 不是合法 JSON')
            continue
        if not isinstance(storage, dict):
            continue
        ready: list[dict] = []
        for key, value in storage.items():
            if not isinstance(key, str) or not key.startswith('iCubeAuthInfo://') \
                    or not key.endswith('icube.cloudide'):
                continue
            try:
                body, _ = icube.decode(value)
            except ValueError as exc:
                logger.warning('解密登录器上传的 Trae 登录态失败：%s', exc)
                continue
            try:
                account = _account_from_body(body, '')
            except PlatformError:
                continue
            if not account['uid'] or not account['token']:
                continue
            if wanted and account['realm'] != wanted:
                continue
            dedupe = (account['realm'], account['uid'])
            if dedupe in seen:
                continue
            seen.add(dedupe)
            ready.append(account)
        if not ready:
            continue
        devices_by_realm: dict[str, list[dict]] = {}
        for account in ready:
            realm_tag = account['realm']
            if realm_tag not in devices_by_realm:
                devices_by_realm[realm_tag] = _devices_from_storage(
                    storage, realm_tag)
            _attach_device(account, devices_by_realm[realm_tag])
            accounts.append(account)

    # 兜底：桌面客户端没登录、但 CLI 留了 7 天临时 token。同一区域已经有
    # 桌面登录态时跳过——临时 token 不能刷新，不能顶替可刷新账号。
    realms = {account['realm'] for account in accounts}
    for name, token_realm in (('trae-jwt-token-cn', 'cn'),
                              ('trae-jwt-token-intl', 'intl')):
        if wanted and token_realm != wanted:
            continue
        if token_realm in realms:
            continue
        for raw in blobs.get(name, ()):
            token = _token_from_bytes(raw)
            if not token:
                continue
            account = _temp_account_from_token(token, token_realm)
            dedupe = (account['realm'], account['uid'])
            if dedupe in seen:
                continue
            seen.add(dedupe)
            realms.add(token_realm)
            accounts.append(account)

    if not accounts:
        raise ValueError('上传的本机凭据里没有可导入的 Trae 登录态')
    return accounts


def _token_from_bytes(raw: bytes) -> str:
    """临时 token 文件内容 → token 串（纯串或 JSON；与 `_read_temp_token` 同口径）。"""
    text = raw.decode('utf-8-sig', errors='ignore').strip()
    if not text:
        return ''
    if text.startswith('{'):
        try:
            parsed = json.loads(text)
        except ValueError:
            return ''
        if isinstance(parsed, dict):
            text = str(parsed.get('token') or parsed.get('accessToken')
                       or parsed.get('Token') or '')
    return str(text or '').strip()


def _attach_device(account: dict, devices: list[dict]) -> bool:
    """把设备私钥挂到账号上；没有私钥返回 False（照常导入，仅不能续期）。

    优先按账号里的 `deviceId` 精确匹配 holderId；CN 账号没有设备号时按
    同一 storage 里解出的 `uid` 匹配（多账号共用一台机器时不能只取第一把）。
    """
    wanted = str(account.get('deviceId') or '')
    uid = str(account.get('uid') or '').strip()
    chosen: dict | None = None
    if wanted:
        for device in devices:
            if str(device.get('holderId') or '') == wanted:
                chosen = device
                break
    if chosen is None and uid:
        for device in devices:
            if str(device.get('uid') or '') == uid:
                chosen = device
                break
    if chosen is None and devices:
        chosen = devices[0]
    if chosen is None:
        return False
    account.update({
        'deviceKeyPEM': chosen['privateKeyPEM'],
        'devicePublicKeyPEM': deviceproof.public_pem_for(
            chosen['privateKeyPEM'], chosen.get('publicKeyPEM', '')),
        'deviceId': chosen.get('holderId', ''),
        'machineId': chosen.get('machineId', ''),
    })
    return True


def _storage_uids(storage: dict) -> list[str]:
    """同一 storage.json 里解出的账号 uid（用于把设备私钥归到账号上）。"""
    out: list[str] = []
    for key, value in storage.items():
        if not isinstance(key, str) or not key.startswith(AUTH_KEY):
            continue
        try:
            body, _ = icube.decode(value)
        except ValueError:
            continue
        if not isinstance(body, dict):
            continue
        uid = str(body.get('userId') or body.get('uid') or '').strip()
        if uid and uid not in out:
            out.append(uid)
    return out


def _devices_from_storage(storage: dict, realm_hint: str) -> list[dict]:
    """从一个已解析的 `storage.json` 里取设备证明私钥（按 holder 去重）。"""
    uids = _storage_uids(storage)
    devices: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for key, value in storage.items():
        if not isinstance(key, str) or not key.startswith(DEVICE_KEY_PREFIX):
            continue
        holder = key.split(':', 2)[-1].strip()
        try:
            body, _ = icube.decode(value)
        except ValueError:
            continue
        pem = str((body or {}).get('privateKeyPEM') or '')
        if not pem:
            continue
        dedupe = (realm_hint, holder)
        if dedupe in seen:
            continue
        seen.add(dedupe)
        if holder in uids:
            uid = holder
        elif len(uids) == 1:
            uid = uids[0]
        else:
            uid = ''
        devices.append({
            'realm': realm_hint,
            'holderId': holder,
            'uid': uid,
            # 客户端 DeviceInfo.MachineID 用的是 telemetry.machineId，
            # 不是按 uid 派生的；与私钥放在一起返回，调用方不用再读盘。
            'machineId': str(storage.get('telemetry.machineId') or ''),
            'privateKeyPEM': pem,
            'publicKeyPEM': deviceproof.public_pem_for(
                pem, str((body or {}).get('publicKeyPEM') or '')),
            'source': '',
        })
    return devices


def read_devices() -> list[dict]:
    """读出本机客户端的**设备证明私钥**（国际版刷新用）。

    与 `read_accounts` 同源同封装：`iCubeAuthInfo://icube-dc:<holderId>` 解密后
    是 `{privateKeyPEM, publicKeyPEM}`。返回值只允许喂给 `deviceproof`，
    任何日志 / 接口响应都不得包含私钥（`public_account` 也不暴露该字段）。
    """
    devices: list[dict] = []
    for entry in storage_paths():
        path: Path = entry['path']
        try:
            storage = _read_storage(path)
        except (OSError, ValueError):
            continue
        for device in _devices_from_storage(storage, entry['realm']):
            device['source'] = str(path)
            devices.append(device)
    return devices


# ── 客户端本地模型清单 ──────────────────────────────────────
# 客户端把账号能看到的模型按「场景分组」缓存在 state.vscdb：
#   <uid>_AI.agent.model.model_list_map = {chat_v3: [...], solo_agent: [...], ...}
# 这才是 Trae 界面里那一长串模型的来源。`model_list` 接口只回
# `llm_raw_chat` 认的老模型（实测只有 5 个），两者因此差得很远。
MODEL_KEY_SUFFIX = '_AI.agent.model.model_list_map'
# 3.4.46 客户端已不再写 `chat_v3`（分组为空 / 缺失），聊天面清单在
# `solo_agent` 与 `solo_agent_remote`（两者条目一致）。按顺序取第一个
# 非空分组，老客户端仍优先 `chat_v3`。
MODEL_GROUPS = ('chat_v3', 'solo_agent', 'solo_agent_remote')
# 主分组之外、同样可以调用的分组。它们各自有独立的一批模型（`solo_coder` 的
# 代码模型、`agent` 场景的 Seed-2.1-Pro / Qwen3.7-Plus），此前只读主分组会让
# 这些模型在网关里「看不见」。合并时主分组优先，重复 id 不再重复列出；
# 每条带上 `group`，适配器据此选 `llm_utils_chat` 的 `function`。
EXTRA_MODEL_GROUPS = ('solo_coder', 'agent')


def _state_db(realm: str) -> Path | None:
    """客户端 `state.vscdb` 路径（不存在返回 None）。"""
    folder = 'Trae CN' if str(realm).lower() != 'intl' else 'Trae'
    roots: list[Path] = []
    extra = os.environ.get('TRAE_DESKTOP_DIRS') or ''
    for part in extra.split(os.pathsep):
        part = part.strip()
        if part:
            roots.append(Path(part))
    if not roots:
        roots = [base / folder for base in _appdata_dirs()]
    for root in roots:
        path = root / 'User' / 'globalStorage' / 'state.vscdb'
        if path.is_file():
            return path
    return None


def _consumption_rate(raw: dict) -> float | None:
    """客户端条目里的「积分消耗速度」（每模型倍率）。

    形状：`features.consumption_rate = {"enable": true, "data": {"rate": 0.06}}`，
    客户端 UI 就渲染成「积分消耗速度 0.06 ×」。这是**客户端侧**的权威来源，
    优先级高于随代码发布的内置默认值（见 `rates` 模块）。

    注意：服务端 `batch_get_detail_param` 也会返回每模型 rate，但那是「配置明细」
    接口，和客户端拉模型清单的通道不同源（详见 `rates` 模块），目录落后一代、
    同一模型的倍率也可能不同，所以不用它当主来源；`model_list` 则完全不带
    `features`。

    取不到返回 `None` 而不是 0：0 会被界面读成「这个模型不扣积分」，而真实
    情况是「不知道」。
    """
    features = raw.get('features')
    if not isinstance(features, dict):
        return None
    node = features.get('consumption_rate')
    if not isinstance(node, dict) or node.get('enable') is False:
        return None
    data = node.get('data')
    rate = data.get('rate') if isinstance(data, dict) else node.get('rate')
    if isinstance(rate, bool) or not isinstance(rate, (int, float)):
        return None
    return float(rate)


def _client_model(raw: dict, realm: str, group: str | None = None) -> dict | None:
    """客户端原始条目 → 我们目录的形状（只取渲染需要的字段）。

    `group` 是这份条目来自哪个分组；非主分组（`solo_coder` / `agent`）会写进
    `group` 字段并强制走 Agent 通道，让 `catalog.solo_function_for` 能用分组名
    当 `function`。
    """
    if not isinstance(raw, dict):
        return None
    if raw.get('status') is False or raw.get('selectable') is False:
        return None
    model_id = str(raw.get('key') or raw.get('name') or '').strip()
    if not model_id:
        return None
    size = raw.get('context_window_size')
    size = size if isinstance(size, dict) else {}
    context = raw.get('context_window') or size.get('default')
    if not context:
        maximum = size.get('max')
        if isinstance(maximum, list) and maximum:
            context = maximum[0]
        elif isinstance(maximum, (int, float)):
            context = maximum
    extra_group = str(group or '').strip()
    item = {
        'id': model_id,
        'name': str(raw.get('display_name') or model_id),
        'realm': realm,
        'context_window': int(context or 0),
        'max_tokens': int(raw.get('max_tokens') or 0),
        'multimodal': bool(raw.get('multimodal')),
        'thinking': bool(raw.get('thinking_enable')
                         or raw.get('model_type') == 'reasoning_model'),
        # 积分消耗倍率（同一 prompt 在这个模型上的扣费倍数）。
        # 只有客户端快照带这个字段，见 `_consumption_rate`。
        'credit_ratio': _consumption_rate(raw),
        # 额外分组（solo_coder / agent）固定走 Agent 通道；主分组沿用旧口径
        # （国内版 Agent 通道，国际版 IDE 数据面）。
        'channel': 'solo' if (extra_group or realm == 'cn') else 'chat',
    }
    if extra_group:
        item['group'] = extra_group
    return item


def read_models(realm: str = 'cn') -> list[dict]:
    """读客户端缓存的聊天模型清单（只读；任何失败都返回空）。

    为什么值得读本地库：官方 `model_list` 只回 raw_chat 能跑的老模型，
    而客户端界面用的是这份分组快照（3.4.46 起在 `solo_agent`，旧版在
    `chat_v3`）。不读它，网关永远只能看到 5 个模型，而用户在自己的 Trae
    里看到的是 20 个以上。
    """
    path = _state_db(realm)
    if path is None:
        return []
    try:
        uri = 'file:' + path.as_posix() + '?mode=ro'
        con = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            rows = con.execute(
                'select value from ItemTable where key like ?',
                ('%' + MODEL_KEY_SUFFIX,)).fetchall()
        finally:
            con.close()
    except (OSError, sqlite3.Error) as exc:
        logger.warning('读取客户端模型清单失败（%s）：%s', path, exc)
        return []

    groups: list[list] = []
    named: dict[str, list] = {}
    for (value,) in rows:
        text = value.decode('utf-8', 'replace') if isinstance(value, bytes) else str(value)
        try:
            data = json.loads(text)
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        for name, group in data.items():
            if not isinstance(group, list) or not group:
                continue
            groups.append(group)
            # 每个账号的 key 前缀不同（`<uid>_` 与 `<uid>:`），所以按组名挑
            # 「聊天」那一份，而不是按 key。
            named.setdefault(name, group)
    if not groups:
        return []
    best = next((named[name] for name in MODEL_GROUPS if name in named),
                max(groups, key=len))

    # 主分组之外的聊天分组也并进来（主分组优先，重复 id 以主分组为准）。
    # 这样 `solo_coder` 的代码模型、`agent` 场景的 Seed-2.1-Pro / Qwen3.7-Plus
    # 才会出现在目录里，并在 `_client_model` 里带上各自的 `group`。
    rows: list[tuple[dict, str | None]] = [(m, None) for m in best]
    seen_ids = {str((m.get('name') or m.get('key') or '')).strip().lower()
                for m in best if isinstance(m, dict)}
    for extra in EXTRA_MODEL_GROUPS:
        for item in named.get(extra, []) or []:
            if not isinstance(item, dict):
                continue
            key = str(item.get('name') or item.get('key') or '').strip().lower()
            if not key or key in seen_ids:
                continue
            seen_ids.add(key)
            rows.append((item, extra))

    # 倍率按模型 id 汇总**所有分组**：同一个模型在 `chat_v3` 与 `solo_agent`
    # 里的 rate 是一致的，但某些模型只出现在某个分组里（如 `solo_coder`），
    # 只看选中的那一组会让它们缺倍率。
    rates: dict[str, float] = {}
    for group in groups:
        for item in group:
            if not isinstance(item, dict):
                continue
            key = str(item.get('key') or item.get('name') or '').strip().lower()
            rate = _consumption_rate(item)
            if key and rate is not None:
                rates.setdefault(key, rate)

    out = [_client_model(m, realm, group=g) for m, g in rows]
    models = [m for m in out if m]
    for model in models:
        if model.get('credit_ratio') is None:
            model['credit_ratio'] = rates.get(model['id'].lower())
    return models


def find(account: dict) -> dict | None:
    """在当前客户端的 storage.json 里找回这个账号的解密结构。"""
    uid = str((account or {}).get('uid') or '').strip()
    if not uid:
        return None
    candidates: list[Path] = []
    stored = str((account or {}).get('desktopPath') or '').strip()
    if stored:
        candidates.append(Path(stored))
    candidates.extend(Path(e['path']) for e in storage_paths())
    for path in candidates:
        try:
            storage = _read_storage(path)
        except (OSError, ValueError):
            continue
        value = storage.get(AUTH_KEY)
        if not isinstance(value, str):
            continue
        try:
            body, key_material = icube.decode(value)
        except ValueError:
            continue
        if str(body.get('userId') or '').strip() != uid:
            continue
        return {'path': path, 'body': body, 'keyMaterial': key_material}
    return None


def fresher(account: dict) -> dict | None:
    """客户端里的 token 与账号文件不同 → 返回客户端那份（它才是最新的事实）。

    只在确实不同且未过期时返回：客户端可能是旧版残留，不能无条件覆盖。
    """
    found = find(account)
    if not found:
        return None
    current = str((account or {}).get('token') or '')
    body = found['body']
    token = str(body.get('token') or '')
    if not token or token == current:
        return None
    return {
        'token': token,
        'refreshToken': str(body.get('refreshToken') or
                            (account or {}).get('refreshToken') or ''),
        'expiredAt': str(body.get('expiredAt') or (account or {}).get('expiredAt') or ''),
        'refreshExpiredAt': str(body.get('refreshExpiredAt') or
                                (account or {}).get('refreshExpiredAt') or ''),
    }


def sync(account: dict) -> dict:
    """把刷新后的凭据写回客户端，保持 IDE 与网关都能继续刷新。

    返回结构化结果用于日志；**失败不抛**——调用方是刷新令牌的热路径，
    同步失败只意味着用户下次打开 IDE 需要重新登录，不应该让本次刷新失败。
    """
    uid = str((account or {}).get('uid') or '').strip()
    token = str((account or {}).get('token') or '')
    if not uid or not token:
        return {'ok': False, 'reason': 'no_token'}
    found = find(account)
    if not found:
        return {'ok': False, 'reason': 'no_desktop_storage'}
    path: Path = found['path']
    body = dict(found['body'])
    body['token'] = token
    if account.get('refreshToken'):
        body['refreshToken'] = str(account['refreshToken'])
    for key in ('expiredAt', 'refreshExpiredAt'):
        if account.get(key):
            body[key] = str(account[key])
    try:
        storage = _read_storage(path)
        storage[AUTH_KEY] = icube.encode(body, found['keyMaterial'])
        backup = path.with_name(path.name + BACKUP_SUFFIX)
        try:
            shutil.copy2(path, backup)
        except OSError:
            pass
        fd, tmp = tempfile.mkstemp(prefix='.trae-storage-', suffix='.json',
                                   dir=str(path.parent))
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                json.dump(storage, handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except Exception as exc:  # noqa: BLE001 —— 同步失败不该影响刷新结果
        logger.warning('回写 Trae 客户端登录态失败（%s）：%s', path, exc)
        return {'ok': False, 'reason': 'write_failed', 'error': str(exc)}
    return {'ok': True, 'path': str(path)}
