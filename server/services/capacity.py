"""模型可用容量（`GET /v1/capacity`，G-P1-1）。

回答一个只读问题：**这个模型现在有几号能服务**。供面板 / 脚本在发请求前判断
容量，不必靠 503 撞出来。口径与上游池的 `AvailableUIDsForModel` 对齐：

  · `pool_available`：账号级不可用全部排除（停用 / 仅签到 / 冷却 / 熔断降权 /
    刷新风险 / 在途占满）；
  · `model_available`：在 `pool_available` 基础上再排掉**该模型专属**的限制
    （WorkBuddy `/status` 的 `rate_limited_models`，即 6004 模型级限流）。
    平台适配器的账号文件没有模型维度，两者相同。

两套数据源：

  · 平台（trae / qoder…）：`adapter.list_accounts()` 的脱敏账号；
  · WorkBuddy：上游 `/status` 的账号池快照（由路由层按密钥绑定的分组拉取）。

这里只做**计数**，不选号、不写盘，坏数据只影响自己那一条。
"""
from __future__ import annotations

import datetime
import time

# 账号快照里的 `quota.state`：只有**新鲜**的额度耗尽才挡路。
# 旧状态可能是上一轮签到 / 充值之前的，按它排掉账号会把已经恢复的号一直挡在
# 外面——所以要求 `quota.at` 可解析且不超过这个 TTL。字段缺失时保守放行。
_QUOTA_EXHAUSTED_STATES = frozenset({
    'quota_exhausted', 'quota_exceeded', 'insufficient_quota',
    'insufficient_credits', 'credits_exhausted', 'credit_exhausted',
    'insufficient_balance', 'balance_insufficient', 'exhausted',
})
_QUOTA_STATE_TTL = 600.0


def _epoch(value: object) -> float | None:
    """ISO 8601 / epoch 秒 → epoch 秒；解析不出返回 None。"""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value or '').strip()
    if not text:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.timestamp()


def _still_blocking(row: dict, now: float) -> bool:
    """模型限流台账行是否仍挡路。

    `/status` 只列出未到期的行，但查询与到期之间有竞态，旧版本也可能不带时间：
    · `until` / `reset_at` 有一个能解析 → 只在**未来**才算挡（`until` 是截断后的
      实际恢复时刻，优先看它）；
    · 一个都解析不出 → 台账存在即未清，按「挡」处理（宁严勿松）。
    """
    for name in ('until', 'reset_at'):
        at = _epoch(row.get(name))
        if at is not None:
            return at > now
    return True


def _model_key(value: object) -> str:
    """台账 / 请求模型名的比对口径：去路由前缀、忽略大小写。"""
    text = str(value or '').strip().lower()
    for prefix in ('cn:', 'global:'):
        if text.startswith(prefix):
            text = text[len(prefix):]
            break
    return text


def _account_available(account: dict, now: float) -> bool:
    """账号级可用性（平台账号文件与上游 `/status` 的公共字段）。"""
    if not isinstance(account, dict):
        return False
    if account.get('disabled') or account.get('manual_disabled'):
        return False
    if account.get('checkin_only') or account.get('checkinOnly'):
        return False
    if account.get('cooling'):
        return False
    until = account.get('cooling_until')
    if until is None:
        until = account.get('coolingUntil')
    at = _epoch(until)
    if at is not None and at > now:
        return False
    # 额度耗尽：账号还没被打成「冷却」时（0 积分但没触发 402，或冷却存储不支持），
    # 单看停用 / 冷却字段会把一个没额度的号算成可用，组合于是反复选中它。
    # 只信新鲜的 `quota.state`，避免旧状态把已充值的号一直排除。
    quota = account.get('quota')
    if isinstance(quota, dict):
        state = str(quota.get('state') or '').strip().lower()
        if state in _QUOTA_EXHAUSTED_STATES:
            observed = _epoch(quota.get('at'))
            if observed is not None and 0 <= now - observed <= _QUOTA_STATE_TTL:
                return False
    # 刷新风险暂停（与上游 healthy() 一致）：needs_review 或 until 未到。
    risk = account.get('refresh_risk')
    if isinstance(risk, dict):
        if risk.get('needs_review'):
            return False
        risk_until = _epoch(risk.get('until'))
        if risk_until is not None and risk_until > now:
            return False
    # 熔断 / 连败降权（WorkBuddy `/status` 的 `breaker_until` / `degrade_until`）：
    # 上游 `healthy()` 把这两个截止与冷却并列成「或门」——任一未到期即不可选。
    # 漏掉它们会把一个仍在熔断期的号算进容量，客户端照数字发请求却必然换号。
    for name in ('breaker_until', 'degrade_until'):
        until = _epoch(account.get(name))
        if until is not None and until > now:
            return False
    # 在途占满：Pick 会跳过它，这一刻它确实分不到新请求。
    limit = account.get('in_flight_max')
    in_flight = account.get('in_flight')
    if (isinstance(limit, (int, float)) and not isinstance(limit, bool) and limit > 0
            and isinstance(in_flight, (int, float)) and not isinstance(in_flight, bool)
            and in_flight >= limit):
        return False
    return True


def _realm_matches(account: dict, realm: str | None) -> bool:
    """账号版本过滤。分不清账号版本时不过滤（宁可多算，也不要漏算）。"""
    if not realm:
        return True
    value = str(account.get('realm') or '').strip().lower()
    if not value:
        return True
    # 各平台自己的写法（trae 的 intl / qoder 的 global…）先归一到 db 口径。
    from ..platforms.base import normalize_db_realm
    return (normalize_db_realm(value) or value) == realm


def account_matches_realm(account: dict, realm: str | None) -> bool:
    """账号版本过滤（`capacity.platform_counts` 的同口径公开版）。"""
    return _realm_matches(account, realm)


def platform_counts(accounts: list, *, realm: str | None = None,
                    now: float | None = None) -> tuple[int, int]:
    """平台账号文件的可用数（平台没有模型维度，两个数相同）。"""
    now = time.time() if now is None else now
    available = 0
    for account in accounts if isinstance(accounts, list) else []:
        if not _realm_matches(account, realm):
            continue
        if _account_available(account, now):
            available += 1
    return available, available


def workbuddy_counts(accounts: list, *, model: str, realm: str | None = None,
                      now: float | None = None) -> tuple[int, int]:
    """WorkBuddy `/status` 账号池的 `(model_available, pool_available)`。"""
    now = time.time() if now is None else now
    want = _model_key(model)
    model_available = 0
    pool_available = 0
    for account in accounts if isinstance(accounts, list) else []:
        if not _realm_matches(account, realm):
            continue
        if not _account_available(account, now):
            continue
        pool_available += 1
        rows = account.get('rate_limited_models')
        blocked = any(
            isinstance(row, dict) and _model_key(row.get('model')) == want
            and _still_blocking(row, now)
            for row in (rows if isinstance(rows, list) else []))
        if not blocked:
            model_available += 1
    return model_available, pool_available