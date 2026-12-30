"""平台级不可用熔断标记（`(平台, 版本)` → 截止时间）。

## 为什么需要它

组合的成员级冷却只解决「这一次别再去撞」，而且只活在进程内：

  · 进程重启后清空，重启后第一批请求会把所有坏平台再撞一遍；
  · 同一个平台的多个成员（不同模型 / 版本）各自冷却，表达不了「这个平台整体
    不可用」；
  · 额度耗尽、账号全部冷却往往要等到签到到账或账号冷却到期才恢复，远长于成员
    冷却的上限（旧实现只有 10 分钟）。
  · 有些成员（WorkBuddy、Qoder）在热路径上根本拿不到账号池快照，池级预判只能
    返回 `unknown`，只能靠失败次数推断。

这里按 `(平台, 版本)` 记一条带截止时间的标记。命中时组合在**选路前**跳过该平台
的全部成员：不请求上游，也不做账号池扫描。

版本作为键的一部分：Trae / MiniMax / Qoder 的国内版与国际版是两套账号池，一边
耗尽不该把另一边一起停掉。`realm` 为空表示「整个平台」。

## 存储

标记要跨重启生效，所以落库（settings 表）；但热路径不能每请求读库，所以读走
进程内快照（TTL + `db` 写入通知失效），与 `services/combo.py` 同一套路。条目过期
只在读取时过滤，不主动写库清理——为一次懒清理再写一次库不值得。

## 什么时候解除

  · 截止时间到（读取时自然失效）；
  · 签到确实到账（见 `creditcooling.maybe_clear_credit_cooling`）；
  · 账号池恢复可用 / 成员调用成功（组合适配器在状态翻转时清）；
  · 管理员刷新账号、清除冷却或重新保存组合配置。
"""
from __future__ import annotations

import logging
import threading
import time

from .. import db

logger = logging.getLogger('workbuddy.platformbreaker')

SETTING_KEY = 'platform_breaker'

# 快照有效期（秒）。写入路径会显式更新快照，TTL 只兜「别的进程 / 手工改库」。
CACHE_TTL = 5.0

_lock = threading.RLock()
# (写入时刻, {key: entry})。None = 尚未读过。
_cache: tuple[float, dict[str, dict]] | None = None
_generation = 0


def _key(platform: object, realm: object = '') -> str:
    """标记键：`平台` 或 `平台|版本`（都小写）。非法平台名返回空串。"""
    name = str(platform or '').strip().lower()
    if not name:
        return ''
    real = str(realm or '').strip().lower()
    return f'{name}|{real}' if real else name


def _number(value: object) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if number != number or number in (float('inf'), float('-inf')):
        return None
    return number


def _clean(raw: object) -> dict[str, dict]:
    """把库里的原始值归一成 `{key: entry}`，坏条目逐条跳过。"""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict] = {}
    for raw_key, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        until = _number(entry.get('until'))
        if until is None or until <= 0:
            continue
        try:
            streak = int(entry.get('streak') or 1)
        except (TypeError, ValueError):
            streak = 1
        out[str(raw_key)] = {
            'until': until,
            'reason': str(entry.get('reason') or '')[:80],
            'detail': str(entry.get('detail') or '')[:200],
            'at': _number(entry.get('at')) or 0.0,
            'streak': max(1, streak),
        }
    return out


def _load() -> dict[str, dict]:
    # 未连接数据库（测试 / CLI）时不读库：`db.get_setting` 会顺手建库文件，
    # 而这类场景只需要进程内标记。
    if getattr(db, '_conn', None) is None:
        return {}
    try:
        return _clean(db.get_setting(SETTING_KEY, None))
    except Exception:  # noqa: BLE001 —— 读标记失败不能让网关挂掉
        return {}


def snapshot() -> dict[str, dict]:
    """当前全部标记（含已过期条目；调用方按 `until` 判断）。"""
    global _cache
    cached = _cache
    if cached is not None and time.monotonic() - cached[0] < CACHE_TTL:
        return cached[1]
    generation_before = _generation
    value = _load()
    with _lock:
        # 读库期间有写入：这份是旧值，不能覆盖新标记。
        if generation_before == _generation:
            _cache = (time.monotonic(), value)
    return value


def _persist(items: dict[str, dict]) -> None:
    """落库。未连接数据库时只留在内存（测试 / CLI 场景不建库）。"""
    if getattr(db, '_conn', None) is None:
        return
    try:
        db.set_setting(SETTING_KEY, items)
    except Exception:  # noqa: BLE001 —— 标记是旁路，写失败不能影响调用
        logger.warning('平台熔断标记落库失败', exc_info=True)


def blocked(platform: object, realm: object = '',
            now: float | None = None) -> dict | None:
    """该 `(平台, 版本)` 是否仍在熔断期；是则返回条目（含 `key`），否则 None。

    先查精确键，再查平台级键：平台级标记（`realm` 为空）对它的所有版本生效。
    """
    items = snapshot()
    if not items:
        return None
    stamp = time.time() if now is None else now
    platform_key = _key(platform, '')
    if not platform_key:
        return None
    for candidate in dict.fromkeys((_key(platform, realm), platform_key)):
        entry = items.get(candidate)
        if entry and entry['until'] > stamp:
            return {**entry, 'key': candidate}
    return None


def remaining(platform: object, realm: object = '',
              now: float | None = None) -> int:
    """剩余秒数；未被熔断返回 0。"""
    stamp = time.time() if now is None else now
    entry = blocked(platform, realm, stamp)
    if entry is None:
        return 0
    return max(0, int(entry['until'] - stamp))


def mark(platform: object, realm: object, until: float, *,
         reason: str = '', detail: str = '', streak: int | None = None,
         force: bool = False) -> bool:
    """写入一条熔断标记，返回是否真的改了标记。

    `force=False` 时，已有同原因标记且距到期还很久就**不重写**：账号池持续
    「全部冷却」时每个请求都会算出大致相同的截止时刻，逐请求落库没有意义。
    """
    key = _key(platform, realm)
    if not key:
        return False
    stamp = time.time()
    try:
        stop = float(until)
    except (TypeError, ValueError):
        return False
    if stop != stop or stop in (float('inf'), float('-inf')) or stop <= stamp:
        return False
    global _cache
    # 读库 / 写库都在锁外：`db.set_setting` 会回调本模块的写通知（它要拿
    # `_lock`），持锁写库会让两条路径的加锁顺序相反，并发下互等。
    items = dict(snapshot())
    existing = items.get(key)
    if (not force and existing is not None
            and existing.get('reason') == reason
            and stop <= existing['until'] + 60.0):
        # 已有同原因标记，且新截止时刻没有明显更晚：不重写。账号池持续
        # 「全部冷却」时每个请求都会算出相近的截止时刻，逐请求落库没有意义。
        return False
    items[key] = {
        'until': stop,
        'reason': str(reason or '')[:80],
        'detail': str(detail or '')[:200],
        'at': stamp,
        'streak': max(1, int(streak if streak is not None
                             else (existing or {}).get('streak', 1))),
    }
    # 先落库、再写快照：`db.set_setting` 会回调本模块把快照打回「过期」，
    # 若先写快照，标记会立刻变成「需要重新读库」——一旦这次落库失败（或测试
    # 里 db 未连接），内存标记就被一份旧库内容吞掉，熔断实际不生效。
    _persist(items)
    with _lock:
        _cache = (time.monotonic(), items)
    return True


def clear(platform: object, realm: object = '') -> bool:
    """清除一条标记（同时清掉同平台的「整平台」标记）。返回是否真的删了东西。"""
    key = _key(platform, realm)
    platform_key = _key(platform, '')
    if not platform_key:
        return False
    targets = {candidate for candidate in (key, platform_key) if candidate}
    return _drop(targets)


def clear_platform(platform: object) -> bool:
    """清除某个平台的全部标记（不分版本）。签到到账 / 手动恢复时用。"""
    platform_key = _key(platform, '')
    if not platform_key:
        return False
    items = snapshot()
    targets = {k for k in items
               if k == platform_key or k.startswith(f'{platform_key}|')}
    return _drop(targets)


def _drop(targets: set[str]) -> bool:
    if not targets:
        return False
    global _cache
    # 与 `mark` 同口径：读库 / 写库都在锁外。`db.replace_database` 会在持有
    # `db._lock` 时回调本模块清缓存，若这里持 `_lock` 去读/写库，两边就会互等。
    items = dict(snapshot())
    removed = [key for key in targets if key in items]
    if not removed:
        return False
    for key in removed:
        items.pop(key, None)
    # 与 `mark` 一致：先落库再写快照，避免写后失效把内存里的清除结果吞掉。
    _persist(items)
    with _lock:
        _cache = (time.monotonic(), items)
    return True


def reset() -> None:
    """清空进程内快照（测试用；不碰数据库）。"""
    global _cache
    with _lock:
        _cache = (time.monotonic(), {})


def _on_setting_change(key: str | None) -> None:
    """存储层写通知：整库替换或本键被改时丢掉快照。"""
    if key is None or key == SETTING_KEY:
        global _cache, _generation
        with _lock:
            if _cache is not None:
                # `-inf` 保证下一次读一定重新读库（见 services/combo.py 同名处理）。
                _cache = (float('-inf'), _cache[1])
            _generation += 1


db.on_setting_change(_on_setting_change)
