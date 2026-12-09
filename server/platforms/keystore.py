"""通用「一把凭据 → 一个账号文件」存储工厂。

本仓库既有平台各自抄了一份几乎相同的 `store.py`（读写、原子替换、权重 /
冷却 / 停用 / 仅签到、脱敏）。新增平台若是同一种「账号文件里放明文凭据」的
形态，再抄一份只会让同一处 bug 修五遍。这里把那份共同逻辑收拢成一个
`AccountStore`，平台自己的 `store.py` 只声明差异：

  · 平台名与账号目录（`<DATA_DIR>/platforms/<name>/accounts`）；
  · 凭据字段（`apiKey` / `cookie` / `token` / `projectAk` …）；
  · 派生 uid 的前缀；
  · `public_account` 里平台特有的几个布尔位。

敏感字段一律明文落盘（上游要原样回放），因此导出接口只允许管理员调用；对外
结构统一走 `public_account`，只回尾部几位。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .. import config
from ..services.filelock import file_lock

# uid 会成为文件名，必须限制成最小安全字符集。
_SAFE_ID = re.compile(r'^[0-9A-Za-z_-]{1,128}$')

# 与 WorkBuddy / Trae / Loomy / Discovery 的账号权重同一口径。
WEIGHT_MIN = 0.1
WEIGHT_MAX = 100.0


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
        parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def epoch_from_time(value: object) -> float:
    """控制台时间字段：ISO 字符串，或秒 / 毫秒时间戳（数字或纯数字串）。"""
    if isinstance(value, bool) or value is None:
        return 0.0
    if isinstance(value, (int, float)):
        seconds = float(value)
        if seconds <= 0:
            return 0.0
        return seconds / 1000 if seconds > 1e12 else seconds
    text = str(value).strip()
    if not text:
        return 0.0
    if re.fullmatch(r'\d+(?:\.\d+)?', text):
        seconds = float(text)
        if seconds <= 0:
            return 0.0
        return seconds / 1000 if seconds > 1e12 else seconds
    return epoch_from_iso(text)


# ── 凭据清洗 ────────────────────────────────────────────────
def normalize_token(raw: object) -> str:
    """去掉 `Bearer ` / `authorization:` 前缀、引号与空白。"""
    text = str(raw or '').strip()
    text = re.sub(r'^authorization:\s*', '', text, flags=re.I)
    text = re.sub(r'^bearer\s+', '', text, flags=re.I)
    return text.strip().strip('"').strip("'").strip()


class AccountStore:
    """一个平台的账号文件存储。

    `key_fields` 是落盘凭据字段名（第一个是「主凭据」，决定 uid 与
    `has_token`）。`extra_public` 接收已脱敏的账号字典，返回平台特有的公开
    字段（`has_api_key` / `has_console_token` / 额度摘要等）。
    """

    def __init__(
        self,
        platform: str,
        *,
        id_prefix: str,
        key_fields: tuple[str, ...],
        realm: str = 'cn',
        realm_label: str = '国内版',
        normalize: Callable[[object], str] | None = None,
        extra_public: Callable[[dict], dict] | None = None,
    ) -> None:
        self.platform = platform
        self.id_prefix = id_prefix
        self.key_fields = tuple(key_fields)
        self.realm = realm
        self.realm_label = realm_label
        self._normalize = normalize or normalize_token
        self._extra_public = extra_public

    # ── 目录 / 文件 ──────────────────────────────────────
    def accounts_dir(self) -> Path:
        path = config.DATA_DIR / 'platforms' / self.platform / 'accounts'
        path.mkdir(parents=True, exist_ok=True)
        if os.name != 'nt':
            try:
                os.chmod(path, 0o700)
            except OSError:
                pass
        return path

    def account_path(self, account_id: object) -> Path:
        return self.accounts_dir() / f'{self.safe_id(account_id)}.json'

    @staticmethod
    def safe_id(account_id: object) -> str:
        value = str(account_id or '').strip()
        if not _SAFE_ID.match(value):
            raise ValueError('非法的账号 id')
        return value

    # ── 凭据 ─────────────────────────────────────────────
    def normalize(self, raw: object) -> str:
        return self._normalize(raw)

    def derive_uid(self, credential: object) -> str:
        key = self.normalize(credential)
        if not key:
            raise ValueError('缺少凭据')
        digest = hashlib.sha256(key.encode('utf-8')).hexdigest()[:24]
        return f'{self.id_prefix}{digest}'

    @staticmethod
    def mask(value: object) -> str:
        text = str(value or '')
        if not text:
            return ''
        tail = text[-4:] if len(text) > 8 else ''
        return f'…{tail}' if tail else '…'

    # ── 调度字段 ─────────────────────────────────────────
    @staticmethod
    def weight_of(account: dict) -> float:
        try:
            value = float(account.get('weight') or 0)
        except (TypeError, ValueError):
            return 0.0
        if value != value or value in (float('inf'), float('-inf')) or value < 0:
            return 0.0
        return value

    @staticmethod
    def cooling_until(account: dict, now: float | None = None) -> float:
        try:
            value = float(account.get('coolingUntil') or 0)
        except (TypeError, ValueError):
            return 0.0
        if value != value or value in (float('inf'), float('-inf')):
            return 0.0
        current = time.time() if now is None else now
        return value if value > current else 0.0

    def is_cooling(self, account: dict, now: float | None = None) -> bool:
        return self.cooling_until(account, now) > 0

    @staticmethod
    def is_disabled(account: dict) -> bool:
        return bool(account.get('disabled'))

    @staticmethod
    def is_checkin_only(account: dict) -> bool:
        return bool(account.get('checkinOnly'))

    # ── 读 ───────────────────────────────────────────────
    def list_accounts(self) -> list[dict]:
        out: list[dict] = []
        for path in sorted(self.accounts_dir().glob('*.json')):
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

    def read_account(self, account_id: object) -> dict | None:
        try:
            data = json.loads(self.account_path(account_id).read_text(
                encoding='utf-8'))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    # ── 写 ───────────────────────────────────────────────
    def _atomic_write(self, path: Path, payload: dict[str, Any]) -> None:
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        fd, tmp = tempfile.mkstemp(prefix=f'.{self.platform}-',
                                   suffix='.json.tmp', dir=str(path.parent))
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

    def save_account(self, account: dict) -> dict:
        if not isinstance(account, dict):
            raise ValueError('账号必须是对象')
        uid = self.safe_id(account.get('uid'))
        now = int(time.time())
        path = self.account_path(uid)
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
            self._atomic_write(path, merged)
        return merged

    def patch_account(self, account_id: object, patch: dict) -> dict:
        if not isinstance(patch, dict):
            raise ValueError('patch 必须是对象')
        path = self.account_path(account_id)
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
            self._atomic_write(path, raw)
        return raw

    def delete_account(self, account_id: object) -> bool:
        try:
            self.account_path(account_id).unlink()
            return True
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise ValueError(f'删除账号失败: {exc}') from exc

    # ── 调度字段写 ───────────────────────────────────────
    def set_weight(self, account_id: object, weight: object) -> dict:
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

        return self._update(account_id, mutate)

    def set_proxy(self, account_id: object, proxy: object) -> dict:
        value = str(proxy or '').strip()

        def mutate(raw: dict) -> None:
            if value:
                raw['proxy'] = value
            else:
                raw.pop('proxy', None)

        return self._update(account_id, mutate)

    def set_disabled(self, account_id: object, disabled: bool,
                     reason: str = '') -> dict:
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

        return self._update(account_id, mutate)

    def set_checkin_only(self, account_id: object, enabled: bool) -> dict:
        def mutate(raw: dict) -> None:
            if enabled:
                raw['checkinOnly'] = True
                raw.pop('disabled', None)
                raw.pop('disabledReason', None)
                raw.pop('disabledAt', None)
            else:
                raw.pop('checkinOnly', None)

        return self._update(account_id, mutate)

    def set_cooling(self, account_id: object, until: float,
                    reason: str = '') -> dict:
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

        return self._update(account_id, mutate)

    def clear_cooling(self, account_id: object) -> dict:
        def mutate(raw: dict) -> None:
            for key in ('coolingUntil', 'coolingReason', 'coolingAt'):
                raw.pop(key, None)

        return self._update(account_id, mutate)

    def _update(self, account_id: object, mutate) -> dict:
        path = self.account_path(account_id)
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
            self._atomic_write(path, raw)
        return self.public_account(raw)

    # ── 脱敏 ─────────────────────────────────────────────
    def public_account(self, account: dict) -> dict:
        uid = str(account.get('uid') or '')
        now = time.time()
        cool_until = self.cooling_until(account, now)
        cool_remaining = max(0, int(cool_until - now)) if cool_until else 0
        primary = ''
        for field in self.key_fields:
            value = str(account.get(field) or '')
            if value:
                primary = primary or value
        source = str(account.get('source') or '')
        if source not in ('manual', 'desktop', 'web'):
            source = 'manual'
        quota = account.get('quota') if isinstance(account.get('quota'), dict) else {}
        checkin = account.get('checkin') if isinstance(account.get('checkin'), dict) else None
        out = {
            'platform': self.platform,
            'uid': uid,
            'name': str(account.get('name') or ''),
            'nickname': str(account.get('nickname') or ''),
            'email': str(account.get('email') or ''),
            'realm': self.realm,
            'realm_label': self.realm_label,
            'proxy': str(account.get('proxy') or ''),
            'weight': self.weight_of(account),
            'disabled': self.is_disabled(account),
            'disabled_reason': str(account.get('disabledReason') or ''),
            'disabled_at': int(account.get('disabledAt') or 0),
            'checkin_only': self.is_checkin_only(account),
            'cooling': cool_until > 0,
            'cooling_until': int(cool_until) if cool_until else 0,
            'cool_remaining_sec': cool_remaining,
            'cooling_reason': str(account.get('coolingReason') or '') if cool_until else '',
            'expiredAt': str(account.get('expiredAt') or ''),
            'refreshExpiredAt': '',
            'has_token': bool(str(account.get(self.key_fields[0]) or '')),
            'has_refresh_token': bool(str(account.get('refreshToken') or '')),
            'token_preview': self.mask(primary),
            'source': source,
            'createdAt': int(account.get('createdAt') or 0),
            'updatedAt': int(account.get('updatedAt') or 0),
            'refreshedAt': str(account.get('refreshedAt') or ''),
            'lastRefreshError': str(account.get('lastRefreshError') or ''),
            'fingerprint': account.get('fingerprint') if isinstance(
                account.get('fingerprint'), dict) else {},
            'quota': {
                'state': str(quota.get('state') or ''),
                'at': int(quota.get('at') or 0),
                'message': str(quota.get('message') or ''),
            },
            'checkin': checkin,
            'login_state': str(account.get('loginState') or ''),
        }
        # 每个凭据字段都回一个 has_* 位（snake_case），前端据此显示凭证列。
        for field in self.key_fields:
            out[f'has_{_snake(field)}'] = bool(str(account.get(field) or ''))
        if self._extra_public is not None:
            try:
                out.update(self._extra_public(account))
            except Exception:  # noqa: BLE001 —— 公开摘要失败不该让列表接口报错
                pass
        return out


def _snake(name: str) -> str:
    """`apiKey` → `api_key`，`uaaToken` → `uaa_token`。"""
    out = []
    for i, ch in enumerate(name):
        if ch.isupper() and i > 0:
            out.append('_')
        out.append(ch.lower())
    return ''.join(out)
