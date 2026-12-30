"""小浣熊账号文件存储。

位置：`<DATA_DIR>/platforms/raccoon/accounts/<uid>.json`

凭证是一对 JWT：

  · `access_token`（约 3 小时）放在 `token` 字段，所有请求用
    `Authorization: Bearer <token>`；
  · `refresh_token`（约 30 天）放在 `refreshToken` 字段，刷新时**单次使用**，
    上游会同时换发新的 access 与 refresh。刷新成功必须先原子落盘，再拿去
    发请求——否则进程崩在中间就会把账号永久踢下线。

外部只通过 `public_account` 拿脱敏摘要；明文只在本机账号文件里。

写入与其它平台一致：文件锁 + 临时文件 + `os.replace` 原子替换。
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ... import config
from ...services.filelock import file_lock
from . import constants as C

# uid 会成为文件名，必须限制成最小安全字符集。
_SAFE_ID = re.compile(r'^[0-9A-Za-z_-]{1,128}$')

# 与 WorkBuddy / Trae / Loomy 的账号权重同一口径。
WEIGHT_MIN = 0.1
WEIGHT_MAX = 100.0

# 单区域平台：上游没有国内 / 国际分站。
REALM = 'cn'

# JWT 里可能出现的用户 id 字段（不同版本 / 不同登录来源写法不一）。
_UID_KEYS = ('user_id', 'userId', 'uid', 'userID', 'sub')


def accounts_dir() -> Path:
    path = config.DATA_DIR / 'platforms' / 'raccoon' / 'accounts'
    path.mkdir(parents=True, exist_ok=True)
    if os.name != 'nt':
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
    return path


def safe_id(account_id: object) -> str:
    value = str(account_id or '').strip()
    if not _SAFE_ID.match(value):
        raise ValueError('非法的账号 id')
    return value


def account_path(account_id: object) -> Path:
    return accounts_dir() / f'{safe_id(account_id)}.json'


# ── token 清洗 ──────────────────────────────────────────────
def normalize_token(raw: object) -> str:
    """清洗用户粘贴的 access token / Cookie 片段。

    支持：裸 JWT、`Bearer xxx`、`authorization: Bearer xxx`、整段 Cookie 里的
    `xhx_token=...` / `access_token=...`。
    """
    text = str(raw or '').strip()
    text = re.sub(r'^authorization:\s*', '', text, flags=re.I)
    text = re.sub(r'^bearer\s+', '', text, flags=re.I)
    # 整段 Cookie：按分号拆开找登录态字段。
    if ';' in text or '=' in text:
        for part in text.split(';'):
            key, _, value = part.strip().partition('=')
            if key.strip().lower() in ('xhx_token', 'access_token', 'token'):
                text = value.strip()
                break
    return text.strip().strip('"').strip("'").strip()


def normalize_refresh(raw: object) -> str:
    return normalize_token(raw)


# ── JWT（只读 payload，不验签）──────────────────────────────
def jwt_payload(token: object) -> dict:
    text = normalize_token(token)
    parts = text.split('.')
    if len(parts) < 2:
        return {}
    body = parts[1]
    body += '=' * (-len(body) % 4)
    try:
        raw = base64.urlsafe_b64decode(body.encode('ascii'))
        payload = json.loads(raw.decode('utf-8'))
    except (ValueError, TypeError, UnicodeDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def jwt_exp(token: object) -> float:
    try:
        return float(jwt_payload(token).get('exp') or 0)
    except (TypeError, ValueError):
        return 0.0


def jwt_uid(token: object) -> str:
    payload = jwt_payload(token)
    for key in _UID_KEYS:
        value = payload.get(key)
        if value not in (None, ''):
            return str(value).strip()
    return ''


def jwt_name(token: object) -> str:
    payload = jwt_payload(token)
    for key in ('name', 'nickname', 'display_name'):
        value = payload.get(key)
        if value not in (None, ''):
            return str(value).strip()
    return ''


def jwt_iss(token: object) -> str:
    """JWT `iss` 原值；不是字符串返回空串。"""
    value = jwt_payload(token).get('iss')
    return value if isinstance(value, str) else ''


def normalize_issuer(value: object) -> str:
    """把 issuer 归一成「只有 host + path」的形态，便于等价比较。

    上游 `iamToken.js` 的每个调用方都用 `${new URL(ORIGIN).host}/iam`——**不带
    协议**；生产 token 的 `iss` 实测就是 `xiaohuanxiong.com/iam`。但同一份代码
    里也有 `NEXT_PUBLIC_IAM_ISSUER` 这类「按 URL 写」的配置入口，历史账号 /
    手工粘贴的 token 里出现过 `https://xiaohuanxiong.com/iam`。两种写法指的是
    同一个签发方，不该因为一个协议前缀就把账号判成失效，所以比较前统一剥掉
    协议与结尾斜杠。
    """
    text = str(value or '').strip()
    if not text:
        return ''
    lowered = text.lower()
    for prefix in ('https://', 'http://'):
        if lowered.startswith(prefix):
            text = text[len(prefix):]
            break
    return text.rstrip('/')


def is_iam_token(token: object) -> bool:
    """是否 IAM 签发的 access token（1.3.6 `iamToken.js`：`iss` 以 `/iam` 结尾）。

    只做协议识别，不验签；IAM token **不可 refresh**，到期只能重新登录。
    """
    try:
        return jwt_iss(token).endswith('/iam')
    except Exception:  # noqa: BLE001 —— 与前端 try/catch 同口径
        return False


def iam_token_status(token: object, *, issuer: str = C.IAM_ISSUER,
                     now: float | None = None) -> str:
    """对齐 1.3.8 `iamTokenStatus(token, issuer)` → `valid` / `expired` / `invalid`。

    要求 issuer 匹配（本仓保留 `normalize_issuer` 对带协议写法的兼容）、`sub`
    去空白后非空、`exp` 为有限正数且能组成合法日期；未过期返回 `valid`，已过期
    返回 `expired`，其余一律 `invalid`。
    """
    try:
        payload = jwt_payload(token)
        if not payload or normalize_issuer(payload.get('iss')) \
                != normalize_issuer(issuer):
            return 'invalid'
        subject = payload.get('sub')
        if not isinstance(subject, str) or not subject.strip():
            return 'invalid'
        exp = payload.get('exp')
        if isinstance(exp, bool) or not isinstance(exp, (int, float)):
            return 'invalid'
        exp = float(exp)
        if not math.isfinite(exp) or exp <= 0:
            return 'invalid'
        # JS `new Date(exp * 1000).getTime()` 超出 ±8.64e15ms 会是 Invalid Date。
        if not math.isfinite(exp * 1000) or abs(exp * 1000) > 8.64e15:
            return 'invalid'
    except Exception:  # noqa: BLE001 —— 与前端 try/catch 同口径
        return 'invalid'
    current = time.time() if now is None else now
    return 'valid' if exp > current else 'expired'


def iam_token_is_valid(token: object, *, issuer: str = C.IAM_ISSUER,
                       now: float | None = None) -> bool:
    """对齐 1.3.6 `iamTokenIsValid`：issuer / 非空 sub / 未过期 / 日期有效。

    issuer 用 `normalize_issuer` 归一后比较：上游权威写法是
    `xiaohuanxiong.com/iam`（只有 host），但带协议的等价写法也接受——否则
    生产上每一条 IAM 账号都会被误判成「已过期或无效」。
    """
    return iam_token_status(token, issuer=issuer, now=now) == 'valid'


def derive_uid(access: object = '', refresh: object = '',
               explicit: object = '') -> str:
    """派生稳定 uid：优先 JWT 里的用户 id，其次凭证哈希。

    不能用 refresh token 的哈希：refresh 每次轮换都会变，重新导入同一个人会
    变成两条账号。JWT 的 user id 在同一账号内稳定，拿不到才退回哈希。
    """
    raw = str(explicit or '').strip()
    if raw:
        return safe_id(raw)
    user = jwt_uid(access) or jwt_uid(refresh)
    seed = f'user:{user}' if user else f'token:{normalize_refresh(refresh) or normalize_token(access)}'
    if seed.endswith(':'):
        raise ValueError('缺少 access token 或 refresh token')
    return 'rc_' + hashlib.sha256(seed.encode('utf-8')).hexdigest()[:24]


def device_id_for(account: dict) -> str:
    """稳定派生客户端设备号（官方形状：UUID v4）。

    1.3.6 安装版把设备身份写在
    `%APPDATA%\\office-raccoon\\desktop-device-identity.json`（企业版
    `%APPDATA%\\raccoon-enterprise-<id>\\desktop-device-identity.json`），
    内容 `{schemaVersion: 1, clientDeviceId: <uuid v4>, createdAt: ISO}`。
    上游部分桌面接口会校验 `X-Client-Device-ID` / `X-Client-Device-Id`。同一
    账号必须稳定，否则每次请求都像一台新设备，容易触发设备风控。从本机客户
    端导入时优先用客户端自己的 `clientDeviceId`，其它情况按账号稳定派生一个
    **UUID v4 形状**的号：历史用 `rc-<hex>`，既非 UUID 也不像官方客户端，
    是「非官方客户端」的强指纹差。
    """
    stored = str(account.get('deviceId') or account.get('device_id')
                 or '').strip()
    if stored:
        cleaned = re.sub(r'[^0-9A-Za-z._:-]', '', stored)[:64]
        if cleaned:
            return cleaned
    seed = str(account.get('uid') or account.get('token')
               or account.get('refreshToken') or 'raccoon')
    # 用 SHA-256 的前 16 字节构造 UUID v4：低 16 位固定为
    # `0100`(version 4) + `10xx`(variant RFC 4122)，既稳定又与官方同形状。
    digest = hashlib.sha256(seed.encode('utf-8')).digest()[:16]
    value = bytearray(digest)
    value[6] = (value[6] & 0x0F) | 0x40
    value[8] = (value[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(value)))


def mask_token(value: object) -> str:
    """只露尾部，绝不把 token 明文回给浏览器。"""
    text = str(value or '')
    if not text:
        return ''
    tail = text[-6:] if len(text) > 8 else ''
    return f'…{tail}' if tail else '…'


# ── 时间 ────────────────────────────────────────────────────
def iso_from_epoch(value: object) -> str:
    try:
        seconds = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return ''
    if seconds <= 0:
        return ''
    return datetime.fromtimestamp(seconds, tz=timezone.utc).strftime(
        '%Y-%m-%dT%H:%M:%SZ')


def epoch_from_iso(value: object) -> float:
    text = str(value or '').strip()
    if not text:
        return 0.0
    try:
        number = float(text)
    except ValueError:
        number = 0.0
    if number > 0:
        return number / 1000.0 if number > 1e11 else number
    try:
        parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


# ── 调度字段 ────────────────────────────────────────────────
def weight_of(account: dict) -> float:
    try:
        value = float(account.get('weight') or 0)
    except (TypeError, ValueError):
        return 0.0
    if value != value or value in (float('inf'), float('-inf')) or value < 0:
        return 0.0
    return value


def cooling_until(account: dict, now: float | None = None) -> float:
    try:
        value = float(account.get('coolingUntil') or 0)
    except (TypeError, ValueError):
        return 0.0
    if value != value or value in (float('inf'), float('-inf')):
        return 0.0
    current = time.time() if now is None else now
    return value if value > current else 0.0


def is_cooling(account: dict, now: float | None = None) -> bool:
    return cooling_until(account, now) > 0


# ── 模型级限流冷却（账号 × 模型）────────────────────────────
# 上游 `user_model_rate_limited` 只限制“这个账号的这个模型”的频率窗口，
# 不是账号级冷却：换模型仍然可用。因此单独记在账号文件的 `modelCooling`
# 映射里，不与 `coolingUntil` 混用；过期条目读取时忽略。
def _model_cooling_key(model: object) -> str:
    return str(model or '').strip().lower()


def model_cooling_until(account: dict, model: object,
                        now: float | None = None) -> float:
    """该账号该模型的冷却截止时刻；未冷却 / 已过期返回 0。"""
    if not isinstance(account, dict):
        return 0.0
    table = account.get('modelCooling')
    if not isinstance(table, dict):
        return 0.0
    key = _model_cooling_key(model)
    if not key:
        return 0.0
    entry = table.get(key)
    if not isinstance(entry, dict):
        return 0.0
    try:
        value = float(entry.get('until') or 0)
    except (TypeError, ValueError):
        return 0.0
    if value != value or value in (float('inf'), float('-inf')):
        return 0.0
    current = time.time() if now is None else now
    return value if value > current else 0.0


def is_model_cooling(account: dict, model: object,
                     now: float | None = None) -> bool:
    return model_cooling_until(account, model, now) > 0


def model_cooling_rows(account: dict, now: float | None = None) -> list[dict]:
    """当前仍在限流期的模型清单（对外 `rate_limited_models` 形状）。"""
    if not isinstance(account, dict):
        return []
    table = account.get('modelCooling')
    if not isinstance(table, dict):
        return []
    current = time.time() if now is None else now
    rows: list[dict] = []
    for model, entry in table.items():
        if not isinstance(entry, dict):
            continue
        try:
            until = float(entry.get('until') or 0)
        except (TypeError, ValueError):
            continue
        if not (until > current):
            continue
        rows.append({
            'model': str(model),
            'reason': str(entry.get('reason') or ''),
            'until': iso_from_epoch(until),
            'reset_at': iso_from_epoch(until),
        })
    rows.sort(key=lambda row: str(row.get('model') or ''))
    return rows


def is_disabled(account: dict) -> bool:
    return bool(account.get('disabled'))


def is_checkin_only(account: dict) -> bool:
    return bool(account.get('checkinOnly'))


# ── 读 ─────────────────────────────────────────────────────
def list_accounts() -> list[dict]:
    """全部账号（**含**明文 token，仅限内部使用）。坏文件跳过。"""
    out: list[dict] = []
    for path in sorted(accounts_dir().glob('*.json')):
        if not _SAFE_ID.match(path.stem):
            continue
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and str(data.get('uid') or '').strip():
            out.append(data)
    out.sort(key=lambda a: str(a.get('uid') or ''))
    return out


def read_account(account_id: object) -> dict | None:
    try:
        data = json.loads(account_path(account_id).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


# ── 写 ─────────────────────────────────────────────────────
def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    fd, tmp = tempfile.mkstemp(prefix='.raccoon-', suffix='.json.tmp',
                               dir=str(path.parent))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != 'nt':
            os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save_account(account: dict) -> dict:
    """保存账号（合并旧字段），返回落盘后的完整结构。"""
    if not isinstance(account, dict):
        raise ValueError('账号必须是对象')
    uid = safe_id(account.get('uid'))
    now = int(time.time())
    path = account_path(uid)
    with file_lock(path):
        old: dict = {}
        try:
            raw = json.loads(path.read_text(encoding='utf-8'))
            if isinstance(raw, dict):
                old = raw
        except (OSError, ValueError):
            old = {}
        merged = {**old, **account, 'uid': uid}
        merged['createdAt'] = int(old.get('createdAt')
                                  or account.get('createdAt') or now)
        merged['updatedAt'] = now
        _atomic_write(path, merged)
    return merged


def patch_account(account_id: object, patch: dict) -> dict:
    """只改给定字段（token 轮换、探活结果等）。"""
    if not isinstance(patch, dict):
        raise ValueError('patch 必须是对象')
    path = account_path(account_id)
    with file_lock(path):
        try:
            raw = json.loads(path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            raise
        except (OSError, ValueError) as exc:
            raise ValueError('账号文件格式异常') from exc
        if not isinstance(raw, dict):
            raise ValueError('账号文件格式异常')
        raw.update(patch)
        raw['updatedAt'] = int(time.time())
        _atomic_write(path, raw)
    return raw


def delete_account(account_id: object) -> bool:
    try:
        account_path(account_id).unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise ValueError(f'删除账号失败: {exc}') from exc


def set_weight(account_id: object, weight: object) -> dict:
    try:
        value = float(weight)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError('权重必须是数字') from exc
    if value != value or value in (float('inf'), float('-inf')):
        raise ValueError('权重必须是有限数字')
    if value != 0 and not (WEIGHT_MIN <= value <= WEIGHT_MAX):
        raise ValueError(
            f'权重需在 {WEIGHT_MIN:g} 与 {WEIGHT_MAX:g} 之间（0 = 恢复默认）')

    def mutate(raw: dict) -> None:
        if value == 0:
            raw.pop('weight', None)
        else:
            raw['weight'] = value

    return _update(account_id, mutate)


def set_proxy(account_id: object, proxy: object) -> dict:
    """改写账号绑定的出口线路（空串 = 跟随号池，`__direct__` = 强制直连）。"""
    value = str(proxy or '').strip()

    def mutate(raw: dict) -> None:
        if value:
            raw['proxy'] = value
        else:
            raw.pop('proxy', None)

    return _update(account_id, mutate)


def set_disabled(account_id: object, disabled: bool, reason: str = '') -> dict:
    def mutate(raw: dict) -> None:
        if disabled:
            raw['disabled'] = True
            raw['disabledReason'] = str(reason or '').strip()[:200]
            raw['disabledAt'] = int(time.time())
            raw.pop('checkinOnly', None)
        else:
            raw.pop('disabled', None)
            raw.pop('disabledReason', None)
            raw.pop('disabledAt', None)

    return _update(account_id, mutate)


def set_checkin_only(account_id: object, enabled: bool) -> dict:
    """开启 / 关闭「仅签到」：只摘推理流量，签到与探活照常。"""
    def mutate(raw: dict) -> None:
        if enabled:
            raw['checkinOnly'] = True
            raw.pop('disabled', None)
            raw.pop('disabledReason', None)
            raw.pop('disabledAt', None)
        else:
            raw.pop('checkinOnly', None)

    return _update(account_id, mutate)


def set_cooling(account_id: object, until: float, reason: str = '') -> dict:
    try:
        value = float(until)
    except (TypeError, ValueError) as exc:
        raise ValueError('冷却截止时间必须是数字') from exc
    if value != value or value in (float('inf'), float('-inf')):
        raise ValueError('冷却截止时间必须是有限数字')
    if value <= time.time():
        raise ValueError('冷却截止时间必须在未来')

    def mutate(raw: dict) -> None:
        raw['coolingUntil'] = value
        raw['coolingReason'] = str(reason or '').strip()[:200]
        raw['coolingAt'] = int(time.time())

    return _update(account_id, mutate)


def clear_cooling(account_id: object) -> dict:
    def mutate(raw: dict) -> None:
        for key in ('coolingUntil', 'coolingReason', 'coolingAt'):
            raw.pop(key, None)
        # 管理端「清除冷却」应同时清掉模型级限流，否则界面显示已解冻但该模型仍被跳过。
        raw.pop('modelCooling', None)

    return _update(account_id, mutate)


def set_model_cooling(account_id: object, model: object, until: float,
                      reason: str = '') -> dict:
    """记录账号 × 模型的限流截止时间（顺手清掉已过期条目）。"""
    key = _model_cooling_key(model)
    if not key:
        raise ValueError('模型名不能为空')
    try:
        value = float(until)
    except (TypeError, ValueError) as exc:
        raise ValueError('模型冷却截止时间必须是数字') from exc
    if value != value or value in (float('inf'), float('-inf')):
        raise ValueError('模型冷却截止时间必须是有限数字')
    if value <= time.time():
        raise ValueError('模型冷却截止时间必须在未来')

    def mutate(raw: dict) -> None:
        table = raw.get('modelCooling')
        cleaned: dict[str, dict] = {}
        current = time.time()
        if isinstance(table, dict):
            for name, entry in table.items():
                if not isinstance(entry, dict):
                    continue
                try:
                    old_until = float(entry.get('until') or 0)
                except (TypeError, ValueError):
                    continue
                if old_until > current:
                    cleaned[str(name)] = entry
        cleaned[key] = {
            'until': value,
            'reason': str(reason or '').strip()[:200],
            'at': int(current),
        }
        raw['modelCooling'] = cleaned

    return _update(account_id, mutate)


def clear_model_cooling(account_id: object, model: object = None) -> dict:
    """清除单个模型的限流冷却；`model=None` 清掉该账号全部模型冷却。"""
    key = _model_cooling_key(model) if model is not None else ''

    def mutate(raw: dict) -> None:
        if model is None:
            raw.pop('modelCooling', None)
            return
        table = raw.get('modelCooling')
        if isinstance(table, dict) and key:
            table.pop(key, None)
            if table:
                raw['modelCooling'] = table
            else:
                raw.pop('modelCooling', None)

    return _update(account_id, mutate)


def _update(account_id: object, mutate) -> dict:
    path = account_path(account_id)
    with file_lock(path):
        try:
            raw = json.loads(path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            raise
        except (OSError, ValueError) as exc:
            raise ValueError('账号文件格式异常') from exc
        if not isinstance(raw, dict):
            raise ValueError('账号文件格式异常')
        mutate(raw)
        raw['updatedAt'] = int(time.time())
        _atomic_write(path, raw)
    return public_account(raw)


# ── 脱敏 ────────────────────────────────────────────────────
def public_account(account: dict) -> dict:
    uid = str(account.get('uid') or '')
    now = time.time()
    cool_until = cooling_until(account, now)
    cool_remaining = max(0, int(cool_until - now)) if cool_until else 0
    access = str(account.get('token') or account.get('accessToken') or '')
    refresh = str(account.get('refreshToken') or '')
    iam = is_iam_token(access)
    if iam:
        # 1.3.6：IAM access 不可刷新，boxAgentAuthFile 也不落 refresh_token。
        refresh = ''
    source = str(account.get('source') or '')
    if source not in ('manual', 'desktop', 'web'):
        source = 'manual'
    checkin = account.get('checkin') if isinstance(account.get('checkin'), dict) else {}
    balance = account.get('balance') if isinstance(account.get('balance'), dict) else {}
    return {
        'platform': 'raccoon',
        'uid': uid,
        'name': str(account.get('name') or ''),
        'nickname': str(account.get('nickname') or ''),
        'email': str(account.get('email') or ''),
        'realm': REALM,
        'realm_label': '国内版',
        'proxy': str(account.get('proxy') or ''),
        'weight': weight_of(account),
        'disabled': is_disabled(account),
        'disabled_reason': str(account.get('disabledReason') or ''),
        'disabled_at': int(account.get('disabledAt') or 0),
        'checkin_only': is_checkin_only(account),
        'cooling': cool_until > 0,
        'cooling_until': int(cool_until) if cool_until else 0,
        'cool_remaining_sec': cool_remaining,
        'cooling_reason': str(account.get('coolingReason') or '') if cool_until else '',
        # 模型级限流清单（账号×模型窗口）；账号仍在线，只是对应模型暂时不可用。
        'rate_limited_models': model_cooling_rows(account, now),
        'expiredAt': str(account.get('expiredAt') or ''),
        'refreshExpiredAt': str(account.get('refreshExpiredAt') or ''),
        'has_token': bool(access or refresh),
        'has_refresh_token': bool(refresh),
        'token_preview': mask_token(access or refresh),
        'is_iam': iam,
        # access token 由适配器按需轮换，到期不代表账号不可用；IAM token
        # 不能 refresh，到期后只能重新登录或重新导入。
        'token_auto_refresh': not iam,
        'source': source,
        'createdAt': int(account.get('createdAt') or 0),
        'updatedAt': int(account.get('updatedAt') or 0),
        'refreshedAt': str(account.get('refreshedAt') or ''),
        'lastRefreshError': str(account.get('lastRefreshError') or ''),
        'fingerprint': {'device_id': device_id_for(account)},
        'checkin': {
            'last_at': int(checkin.get('last_at') or 0),
            'last_result': str(checkin.get('last_result') or ''),
            'continuous_days': checkin.get('continuous_days'),
            'reward': checkin.get('reward'),
            'checked_day': str(checkin.get('checked_day') or ''),
            'bills_scanned': int(checkin.get('bills_scanned') or 0),
            # 1.3.x 显式领取状态：`claimable` = 今天还没领（要客户端过验证码），
            # `claimed` = 今天已领，`failed` = 验证已过但领取失败（待重试），
            # 空串 = 账号没有这个入口。
            'claim_status': str(checkin.get('claim_status') or ''),
            'claim_points': int(checkin.get('claim_points') or 0),
        },
        'balance': {
            'state': str(balance.get('state') or ''),
            'at': int(balance.get('at') or 0),
            'message': str(balance.get('message') or ''),
            'remaining': balance.get('remaining'),
        },
        'login_state': str(account.get('loginState') or ''),
    }
