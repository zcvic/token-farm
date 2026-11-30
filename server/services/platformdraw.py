"""平台每日自动抽奖：到点把有次数的账号抽完。

抽奖次数不抽就作废，但平台账号的抽奖入口分散在任务页里，没人会每天都点。
这个巡检器按平台设置里的 `auto_draw` / `auto_draw_hour` 每天跑一次：

  · 只有实现了 `auto_draw_all()` 的适配器（当前是 DuMate）参与；
  · 同一平台同一小时只跑一次（`platform_auto_draw_last` 记 `YYYY-MM-DD-HH`，
    与 `services/dailyplan.py` 的 `last_run` 同口径）；
  · 先记「已跑」再执行：上游一次跑很久或进程退出时，不会在本小时重复触发；
  · 单个平台异常只打日志，不影响其它平台，也不影响主进程。

与 `dailyplan` 的分工：那边是**全局**的 WorkBuddy 任务与平台签到，这里只做
「按平台设置、每天一次」的抽奖。两者都走各自的 `last_run`，不会互相顶掉。
"""
from __future__ import annotations

import asyncio
import logging
import time

from .. import db
from ..platforms import settings as runtime_settings

logger = logging.getLogger(__name__)

_KEY = 'platform_auto_draw_last'
_TICK_SECONDS = 60
_FIRST_DELAY_SECONDS = 60
_loop_task: asyncio.Task | None = None


def _stamp(now: int) -> str:
    """「哪一天的哪个整点」——同一天同一小时只跑一次的去重键。"""
    lt = time.localtime(now)
    return f'{lt.tm_year:04d}-{lt.tm_mon:02d}-{lt.tm_mday:02d}-{lt.tm_hour:02d}'


def last_runs() -> dict:
    data = db.get_setting(_KEY, {})
    return dict(data) if isinstance(data, dict) else {}


def is_due(platform: str, now: int | None = None) -> bool:
    """该平台的自动抽奖现在是否到点。

    三条同时成立：①平台开关打开；②当前整点 == 配置的整点；③这一小时还没
    跑过。按整点对齐而非精确到秒——巡检是一分钟一跳，秒级对齐永远命中不了。
    """
    if not runtime_settings.auto_draw(platform):
        return False
    now = int(time.time()) if now is None else now
    if time.localtime(now).tm_hour != runtime_settings.auto_draw_hour(platform):
        return False
    return last_runs().get(platform) != _stamp(now)


def mark_ran(platform: str, now: int | None = None) -> dict:
    """记下该平台这一小时已经跑过（无论成败，避免同一小时反复触发）。"""
    runs = last_runs()
    runs[platform] = _stamp(int(time.time()) if now is None else now)
    db.set_setting(_KEY, runs)
    return runs


async def run_due(now: int | None = None) -> list[dict]:
    """把所有到点的平台跑一遍，返回每个平台的执行摘要。"""
    # 延迟导入：registry 会拉起各平台模块，测试里可以替换 all_adapters。
    from ..platforms import all_adapters  # noqa: PLC0415

    now = int(time.time()) if now is None else now
    out: list[dict] = []
    for adapter in all_adapters():
        runner = getattr(adapter, 'auto_draw_all', None)
        if not callable(runner):
            continue
        name = str(getattr(adapter, 'name', '') or '')
        try:
            if not is_due(name, now):
                continue
        except Exception as exc:  # noqa: BLE001 —— 一个坏设置不该拖垮巡检
            logger.warning('%s 自动抽奖判定失败：%s', name, exc)
            continue
        # 先记再跑：执行中途退出也不会在同一小时被再次拉起。
        mark_ran(name, now)
        label = str(getattr(adapter, 'label', '') or name)
        try:
            result = await runner()
            if not isinstance(result, dict):
                result = {'ok': True, 'message': str(result)}
            log = logger.warning if result.get('ok') is False else logger.info
            log('%s 自动抽奖：%s', label,
                result.get('message') or result)
            out.append({'platform': name, **result})
        except Exception as exc:  # noqa: BLE001 —— 单平台异常不影响其它平台
            logger.warning('%s 自动抽奖失败：%s', label, exc)
            out.append({'platform': name, 'ok': False,
                        'message': str(exc) or '自动抽奖失败'})
    return out


async def _loop() -> None:
    """定时巡检（首轮稍延迟，避开启动期的其他初始化）。"""
    await asyncio.sleep(_FIRST_DELAY_SECONDS)
    while True:
        try:
            await run_due()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning('自动抽奖巡检异常：%s', exc)
        await asyncio.sleep(_TICK_SECONDS)


def start_scheduler() -> bool:
    """启动巡检（幂等）。无事件循环时返回 False（如 CLI 场景）。"""
    global _loop_task
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    if _loop_task is None or _loop_task.done():
        _loop_task = loop.create_task(_loop())
    return True


def stop_scheduler() -> None:
    global _loop_task
    if _loop_task and not _loop_task.done():
        _loop_task.cancel()
