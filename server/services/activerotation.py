"""活跃账号周期轮换与异常替换（对应 workbuddy-manager#612 的合理部分）。

网关池 `pool.active_account_limit` 为每个版本固定 N 个接单账号，其余账号仍在池里
照常执行签到/保活等定时任务，但不接聊天请求。本调度器负责「哪些账号占这 N 个名额」：

- 默认关闭，不影响任何现有部署；
- 只读 `/status` 巡检活跃账号，不额外请求腾讯；仅在预选候选时做一次实时积分判活；
- 活跃账号出现系统禁用、需重登或未到期的 6004 模型限流时自动替换；
- 到达周期（1/2/3/5/7 天）整批轮换；候选优先从未参与过调度的账号（按添加时间
  从早到晚），其次按最后参与调度时间从旧到新；
- 候选不足时先替换能换的，15 分钟后重试补位；
- 全程走管理端 HTTP 接口，不重启容器、不改上游文件。

配置保存在面板设置 `active_rotation`：
  enabled, interval_days, threshold（实时积分下限，0=不判活）, retry_minutes。
"""
from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

from .. import db, upstreamsvc
from . import credits as creditsvc, wb2api

logger = logging.getLogger(__name__)

_KEY = 'active_rotation'
_STATE_KEY = 'active_rotation_state'
_ALLOWED_DAYS = (1, 2, 3, 5, 7)
_TICK_SECONDS = 60
_FIRST_DELAY_SECONDS = 60
_loop_task: asyncio.Task | None = None


def _default() -> dict:
    return {'enabled': False, 'interval_days': 2, 'threshold': 100, 'retry_minutes': 15}


def get_plan() -> dict:
    raw = db.get_setting(_KEY)
    plan = _default()
    if isinstance(raw, dict):
        if isinstance(raw.get('enabled'), bool):
            plan['enabled'] = raw['enabled']
        if raw.get('interval_days') in _ALLOWED_DAYS:
            plan['interval_days'] = raw['interval_days']
        for key, lo, hi in (('threshold', 0, 1000000), ('retry_minutes', 1, 1440)):
            val = raw.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and lo <= val <= hi:
                plan[key] = val
    return plan


def save_plan(body: object) -> dict:
    if not isinstance(body, dict):
        raise ValueError('配置必须是对象')
    plan = get_plan()
    if 'enabled' in body:
        if not isinstance(body['enabled'], bool):
            raise ValueError('enabled 必须是布尔值')
        plan['enabled'] = body['enabled']
    if 'interval_days' in body:
        if body['interval_days'] not in _ALLOWED_DAYS:
            raise ValueError('interval_days 只能是 1 / 2 / 3 / 5 / 7')
        plan['interval_days'] = body['interval_days']
    for key, lo, hi in (('threshold', 0, 1000000), ('retry_minutes', 1, 1440)):
        if key in body:
            val = body[key]
            if isinstance(val, bool) or not isinstance(val, int) or not lo <= val <= hi:
                raise ValueError(f'{key} 必须是 {lo}-{hi} 的整数')
            plan[key] = val
    db.set_setting(_KEY, plan)
    return plan


def _group_dir(group: dict) -> Path | None:
    raw = str(group.get('auth_dir') or '').strip()
    return Path(raw) if raw else None


def _account_files(base_dir: Path) -> list[dict]:
    """只读本地账号文件：uid / 添加时间近似（mtime）/ realm。"""
    out: list[dict] = []
    try:
        paths = sorted(base_dir.glob('workbuddy*.json'), key=lambda p: p.stat().st_mtime)
    except OSError:
        return out
    for path in paths:
        try:
            raw = wb2api.read_account_file(path.name, base_dir)
            uid = str((raw.get('account') or {}).get('uid') or '')
            if not uid:
                continue
            realm = wb2api.realm_of(wb2api.account_auth_dict(raw, base_dir))
            out.append({'uid': uid, 'name': path.name, 'added': path.stat().st_mtime,
                        'realm': realm})
        except Exception:  # noqa: BLE001 —— 单个坏文件不影响整轮巡检
            continue
    return out


def _needs_replace(row: dict) -> bool:
    """活跃账号是否需要替换：系统禁用、需重登或未到期的 6004 模型限流。"""
    if row.get('disabled'):
        return True
    for item in row.get('rate_limited_models') or []:
        if isinstance(item, dict) and str(item.get('reason') or '').startswith('6004'):
            until = item.get('until')
            if until is None or float(until) > time.time():
                return True
    cool = row.get('cool_remaining_sec')
    if isinstance(cool, (int, float)) and cool > 0 and str(row.get('cool_reason') or '').startswith('6004'):
        return True
    return False


async def _alive(uid: str, threshold: int, files: dict[str, dict]) -> bool:
    """候选实时积分判活；threshold=0 或没有账号文件时保守放行。"""
    if threshold <= 0:
        return True
    info = files.get(uid)
    if not info:
        return True
    try:
        raw = wb2api.read_account_file(info['name'], info['dir'])
        acct = wb2api.account_auth_dict(raw, info['dir'])
    except Exception:  # noqa: BLE001
        return False
    try:
        ok, credits, _msg, _cached, _age, _exp = await creditsvc.get_credits(
            acct, force=True, record=False)
    except Exception:  # noqa: BLE001
        return False
    if not ok or credits is None:
        return False
    return float(credits) >= threshold


def _state_key(group: dict, realm: str) -> str:
    return f"{group.get('id') or 0}:{realm}"


def _get_state() -> dict:
    raw = db.get_setting(_STATE_KEY)
    return dict(raw) if isinstance(raw, dict) else {}


def _save_state(state: dict) -> None:
    db.set_setting(_STATE_KEY, state)


def _pick_candidates(files: list[dict], active: list[str], rows: dict[str, dict],
                     info: dict[str, float]) -> list[dict]:
    """候选预选：排除名额内、手动停用、系统禁用与在限流中的账号。

    排序：从未参与调度过的优先（按添加时间从早到晚），其次按最后参与时间
    从旧到新。
    """
    pool = [f for f in files
            if f['uid'] not in active
            and not (rows.get(f['uid']) or {}).get('manual_disabled')
            and not _needs_replace(rows.get(f['uid']) or {})]
    pool.sort(key=lambda f: (
        0 if f['uid'] not in info else 1,
        f['added'] if f['uid'] not in info else 0,
        info.get(f['uid'], 0),
    ))
    return pool


async def _manage_realm(group: dict, realm: str, plan: dict, status: dict,
                        roster: list[str], files: list[dict], state: dict,
                        now: float) -> int:
    rows = {str(r.get('uid') or ''): r for r in (status.get('accounts') or [])
            if isinstance(r, dict) and (r.get('realm') in (None, '', realm))}
    key = _state_key(group, realm)
    entry = state.get(key) if isinstance(state.get(key), dict) else {}
    info = entry.get('participated') if isinstance(entry.get('participated'), dict) else {}
    last_rotation = float(entry.get('last_rotation') or 0)
    retry_at = float(entry.get('retry_at') or 0)
    pending_old = entry.get('pending_old') if isinstance(entry.get('pending_old'), list) else []
    bad = [uid for uid in roster if _needs_replace(rows.get(uid) or {})]
    due = last_rotation == 0 or now - last_rotation >= plan['interval_days'] * 86400
    retrying = bool(pending_old) and now >= retry_at
    if not due and not bad and not retrying:
        return 0
    if pending_old and not retrying and not bad:
        return 0

    if retrying:
        targets = [uid for uid in pending_old if uid in roster]
    elif due:
        targets = list(roster)
    else:
        targets = bad
    if not targets:
        return 0

    files_by_uid = {f['uid']: {'uid': f['uid'], 'name': f['name'], 'dir': f['dir']}
                    for f in files}
    candidates = _pick_candidates(files, roster, rows, info)
    need = len(targets)
    chosen: list[dict] = []
    for cand in candidates:
        if len(chosen) >= need:
            break
        if await _alive(cand['uid'], plan['threshold'], files_by_uid):
            chosen.append(cand)
    if not chosen:
        if due or retrying:
            entry['pending_old'] = targets
            entry['retry_at'] = now + plan['retry_minutes'] * 60
            state[key] = entry
        return 0
    old = targets[:len(chosen)]
    new_uids = [c['uid'] for c in chosen]
    new_roster = [u for u in roster if u not in old] + new_uids
    if not await wb2api.set_active_members(realm, new_roster,
                                           base_url=group['base_url'],
                                           api_key=upstreamsvc.forward_api_key(group)):
        logger.warning('活跃轮换 %s/%s：上游未接受新名单，稍后重试',
                       group.get('name') or group.get('id'), realm)
        if due or retrying:
            entry['pending_old'] = targets
            entry['retry_at'] = now + plan['retry_minutes'] * 60
            state[key] = entry
        return 0
    for uid in old:
        info[uid] = now
    for uid in new_uids:
        info[uid] = now
    entry['participated'] = info
    complete = len(chosen) >= need
    if complete:
        if due or retrying:
            entry['last_rotation'] = now
        entry['pending_old'] = []
        entry['retry_at'] = 0
    else:
        # 候选不足：保留已替换部分，稍后重试补齐剩余名额。
        entry['pending_old'] = targets[len(chosen):]
        entry['retry_at'] = now + plan['retry_minutes'] * 60
    state[key] = entry
    logger.info('活跃轮换 %s/%s：替换 %d/%d 个账号',
                group.get('name') or group.get('id'), realm, len(new_uids), need)
    return len(new_uids)


async def run_once(now: float | None = None) -> dict:
    """执行一轮巡检；返回 {"replaced": N, "groups": [...]}。"""
    plan = get_plan()
    if not plan['enabled']:
        return {'replaced': 0, 'groups': []}
    now = time.time() if now is None else now
    state = _get_state()
    before = dict(state)
    replaced = 0
    groups_out: list[dict] = []
    for group in upstreamsvc.list_upstreams():
        base_dir = _group_dir(group)
        if not base_dir or not base_dir.is_dir():
            continue
        status = await wb2api.get_status(base_url=group['base_url'],
                                         api_key=upstreamsvc.forward_api_key(group))
        if not status.get('connected'):
            continue
        active_cfg = status.get('active_accounts') or {}
        if not isinstance(active_cfg, dict) or int(active_cfg.get('limit') or 0) <= 0:
            continue  # 未开启固定接单人数，轮换器不接管
        files = _account_files(base_dir)
        for f in files:
            f['dir'] = base_dir
        if not files:
            continue
        n = 0
        for realm in ('cn', 'global'):
            ok, current, _code, _data = await wb2api.get_active_members(
                realm, base_url=group['base_url'],
                api_key=upstreamsvc.forward_api_key(group))
            if not ok or not isinstance(current, list) or not current:
                continue
            n += await _manage_realm(group, realm, plan, status, current, files,
                                     state, now)
        if n:
            groups_out.append({'group': group.get('name') or group.get('id'), 'replaced': n})
            replaced += n
    if state != before:
        _save_state(state)
    return {'replaced': replaced, 'groups': groups_out}


async def _loop() -> None:
    await asyncio.sleep(_FIRST_DELAY_SECONDS)
    while True:
        try:
            await run_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 —— 单轮异常不影响下一轮
            logger.warning('活跃轮换巡检异常：%s', exc)
        await asyncio.sleep(_TICK_SECONDS)


def start_scheduler() -> bool:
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