"""Typed, account-scoped refresh backoff and durable warnings."""
from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
import re
import time

from .. import config, db, upstreamsvc
from . import wb2api

_task: asyncio.Task | None = None
MIN_WAIT, MAX_WAIT = 300, 21600


def initialize() -> int:
    db.execute('''CREATE TABLE IF NOT EXISTS account_risk_events (
        id TEXT PRIMARY KEY, scope TEXT NOT NULL, uid TEXT NOT NULL,
        nickname TEXT NOT NULL, realm TEXT NOT NULL, operation TEXT NOT NULL,
        http_status INTEGER NOT NULL, ts INTEGER NOT NULL, historical INTEGER NOT NULL,
        acknowledged INTEGER NOT NULL DEFAULT 0, action_error TEXT NOT NULL DEFAULT '',
        protection_active INTEGER NOT NULL DEFAULT 0)''')
    with db._lock:
        columns = {row['name'] for row in db.query('PRAGMA table_info(account_risk_events)')}
        for name in ('pause_until', 'needs_review', 'failures', 'last_failure_at'):
            if name not in columns:
                db.execute(f'ALTER TABLE account_risk_events ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0')
        enabled = db.get_setting('account_risk_enabled_at')
        if not isinstance(enabled, int) or enabled <= 0:
            enabled = int(time.time())
            db.set_setting('account_risk_enabled_at', enabled)
    return enabled


def scope_of(directory: Path | str | None) -> str:
    return str(Path(directory or config.AUTH_DIR).resolve())


def _groups() -> list[dict]:
    return [g for g in upstreamsvc.list_upstreams() if g.get('auth_dir')]


def _group(directory: Path | str | None) -> dict | None:
    return next((g for g in _groups() if scope_of(g['auth_dir']) == scope_of(directory)), None)


def is_risk_pause(account: dict) -> bool:
    risk = account.get('refresh_risk') or {}
    return bool(risk.get('needs_review') or int(risk.get('until') or 0) > time.time())


def record(directory: Path | str | None, account: dict, operation: str, status: int,
           ts: int, *, historical: bool = False) -> tuple[str, bool]:
    initialize()
    scope, uid = scope_of(directory), str(account.get('uid') or '')
    ident = hashlib.sha256(f'{scope}\0{uid}\0{operation}\0{status}\0{ts}'.encode()).hexdigest()[:32]
    with db._lock:
        conn = db.connect()
        cursor = conn.execute('''INSERT OR IGNORE INTO account_risk_events
            (id,scope,uid,nickname,realm,operation,http_status,ts,historical)
            VALUES (?,?,?,?,?,?,?,?,?)''',
            (ident, scope, uid, str(account.get('nickname') or uid), account.get('realm') or 'cn',
             operation, status, ts, int(historical)))
        conn.commit()
        return ident, cursor.rowcount == 1


def observe_pause(directory: Path | str | None, account: dict) -> None:
    """Import structured metadata, including expired warnings; never parse reasons."""
    risk = account.get('refresh_risk') or {}
    ts = int(risk.get('last_failure_at') or 0)
    if ts <= 0:
        return
    scope, uid = scope_of(directory), str(account['uid'])
    record(scope, account, 'token_refresh', 429, ts)
    db.execute('''UPDATE account_risk_events SET pause_until=?,needs_review=?,failures=?,last_failure_at=?,
        protection_active=? WHERE scope=? AND uid=? AND operation='token_refresh' ''',
        (int(risk.get('until') or 0), int(bool(risk.get('needs_review'))), int(risk.get('failures') or 0),
         ts, int(is_risk_pause(account)), scope, uid))


async def paused_targets(directory: Path | str | None) -> set[str]:
    initialize()
    scope = scope_of(directory)
    # Cached deadlines expire during outages too. Old protection_active flags
    # and reason prefixes cannot create permanent automatic stops.
    protected = {r['uid'] for r in db.query('''SELECT DISTINCT uid FROM account_risk_events
        WHERE scope=? AND (pause_until>? OR needs_review=1)''', (scope, int(time.time())))}
    group = _group(directory)
    if group is None:
        return protected
    status = await wb2api.get_status(base_url=group['base_url'], api_key=upstreamsvc.forward_api_key(group))
    if status.get('connected'):
        for account in status.get('accounts') or []:
            uid = str(account.get('uid') or '')
            observe_pause(scope, account)
            if is_risk_pause(account):
                protected.add(uid)
            else:
                protected.discard(uid)
                db.execute('''UPDATE account_risk_events SET protection_active=0,pause_until=0,needs_review=0
                    WHERE scope=? AND uid=?''', (scope, uid))
    return protected


async def paused(uid: str, directory: Path | str | None) -> bool:
    return uid in await paused_targets(directory)


async def pause_refresh(uid: str, directory: Path | str | None, *, ts: int | None = None,
                        retry_after: int = MIN_WAIT) -> bool:
    now = int(time.time()) if ts is None else ts
    account = next((a for a in wb2api.list_auth_accounts(Path(scope_of(directory))) if a.get('uid') == uid), None)
    if account is None:
        return False
    ident, inserted = record(directory, account, 'token_refresh', 429, now)
    group = _group(directory)
    if group is None:
        db.execute('UPDATE account_risk_events SET action_error=? WHERE id=?', ('group_unavailable', ident))
        return False
    if ts is not None:
        status = await wb2api.get_status(base_url=group['base_url'], api_key=upstreamsvc.forward_api_key(group))
        live = next((a for a in status.get('accounts') or [] if str(a.get('uid')) == uid), {})
        observe_pause(directory, {**account, **live})
        # Native callbacks already applied these events. Replayed logs must not
        # extend holds or undo recovery, even when a deadline has already passed.
        if not inserted or int((live.get('refresh_risk') or {}).get('last_failure_at') or 0) >= ts:
            return is_risk_pause(live)
    else:
        db.execute('UPDATE account_risk_events SET acknowledged=0 WHERE id=?', (ident,))
    ok, _, code, payload = await wb2api.set_refresh_risk(uid, max(MIN_WAIT, min(MAX_WAIT, retry_after)),
        base_url=group['base_url'], api_key=upstreamsvc.forward_api_key(group))
    if ok and isinstance(payload.get('refresh_risk'), dict):
        observe_pause(directory, {**account, **payload})
        db.execute('UPDATE account_risk_events SET action_error=? WHERE id=?', ('', ident))
        return is_risk_pause(payload)
    # Older gateways remain warning-only: never rename files or set manual_disabled.
    db.execute('UPDATE account_risk_events SET action_error=? WHERE id=?', (code if not ok else 'pause_unconfirmed', ident))
    return False


def classify_task(event: dict) -> tuple[str, int] | None:
    message, kind = str(event.get('message') or ''), event.get('kind')
    if kind not in ('keepalive', 'checkin', 'travel', 'activity', 'user-resource'):
        return None
    # 重试中间态不是最终结果（issue #405）：上游偶发 5xx 时先记一条
    # 「— 5s 后重试(1/3)」，同一轮往往随后成功。这类行会长期留在容器日志
    # 末尾被反复重放，据此告警等于噪音。
    if '后重试' in message:
        return None
    if re.search(r'\b429\b', message):
        return ('token_refresh' if kind == 'keepalive' or 'refresh:' in message else str(kind), 429)
    server_error = re.search(r'http (5\d\d)', message, re.I)
    if server_error or 'grant credits failed' in message:
        return str(kind), int(server_error.group(1)) if server_error else 500
    return None


async def handle_tasks(events: list[dict]) -> None:
    enabled = initialize()
    directory = config.AUTH_DIR
    accounts = wb2api.list_auth_accounts(directory)
    for event in events:
        classified = classify_task(event)
        if not classified or not event.get('uid'):
            continue
        matches = [a for a in accounts if str(a.get('uid') or '').startswith(str(event['uid']))]
        operation, status = classified
        ts = int(event.get('ts') or 0)
        if ts <= 0:
            continue
        if len(matches) != 1:
            ident, _ = record(directory, {'uid': str(event['uid'])}, operation, status, ts, historical=ts < enabled)
            db.execute('UPDATE account_risk_events SET action_error=? WHERE id=?',
                       ('account_id_ambiguous' if matches else 'account_not_found', ident))
            continue
        if operation == 'token_refresh' and status == 429 and ts >= enabled:
            await pause_refresh(matches[0]['uid'], directory, ts=ts)
        else:
            record(directory, matches[0], operation, status, ts, historical=ts < enabled)


# 每个版本在普通历史里只取一页；保护中的暂停不受条数限制（见 `_warning_rows`）。
_WARNINGS_LIMIT = 200


def _warning_rows(scope: str, realm: str | None = None) -> list:
    """一次性取出本组预警：保护中的暂停**不受历史条数限制**，其余按版本各取一页。

    为什么单独挑出暂停行：可下载的历史只有 200 行，一旦账号池里旧记录把当前暂停
    挤到 200 行之外，界面就再也看不到「它被暂停了」，管理员也没法点恢复。
    同一账号的旧记录也可能带着当前暂停标志，只有最后一次失败对应本次暂停。
    """
    now = int(time.time())
    current = ("operation='token_refresh' AND http_status=429 AND ts=last_failure_at "
               "AND (needs_review=1 OR pause_until>?)")
    queries = [f'SELECT * FROM account_risk_events WHERE scope=? AND {current}']
    args: list = [scope, now]
    realms = (realm,) if realm in ('cn', 'global') else ('cn', 'global')
    # 在同一条语句中读取：确认或恢复操作不会造成两次查询之间的漏项、重复。
    for item in realms:
        queries.append(
            'SELECT * FROM (SELECT * FROM account_risk_events WHERE scope=? AND realm=? '
            f'AND NOT ({current}) ORDER BY ts DESC, id LIMIT ?)')
        args.extend((scope, item, now, _WARNINGS_LIMIT))
    return db.query(' UNION ALL '.join(queries), args)


async def warnings(*, group_id: int | None = None, all_groups: bool = False, realm: str | None = None,
                   include_acknowledged: bool = False) -> dict:
    initialize()
    groups = _groups() if all_groups else [upstreamsvc.default_upstream() if group_id is None else upstreamsvc.get_upstream(group_id)]
    items, failed_groups, total = [], [], 0
    for group in groups:
        if not group or not group.get('auth_dir'):
            continue
        scope = scope_of(group['auth_dir'])
        status = await wb2api.get_status(base_url=group['base_url'], api_key=upstreamsvc.forward_api_key(group))
        known = status.get('connected') is True
        if not known:
            failed_groups.append(group['name'])
        pool = {str(a.get('uid')): a for a in status.get('accounts') or []}
        local = {a['uid']: a for a in wb2api.list_auth_accounts(Path(scope))}
        for uid, account in pool.items():
            observe_pause(scope, {**local.get(uid, {}), **account})
        rows = _warning_rows(scope, realm)
        seen_paused = set()
        for row in rows:
            if realm in ('cn', 'global') and row['realm'] != realm:
                continue
            risk = (pool.get(row['uid'], {}).get('refresh_risk') or {}) if known else {
                'until': row['pause_until'], 'needs_review': bool(row['needs_review']),
                'failures': row['failures'], 'last_failure_at': row['last_failure_at']}
            token_warning = row['operation'] == 'token_refresh' and row['http_status'] == 429
            active = is_risk_pause({'refresh_risk': risk}) and token_warning and row['ts'] == risk.get('last_failure_at')
            if row['acknowledged'] and not active and not include_acknowledged:
                continue
            if active and row['uid'] in seen_paused:
                continue
            # 计数必须在**所有过滤之后**：issue #405 的现场是「确认后列表清空、
            # 但接口仍返回 total=4」，前端拿 total 做角标，于是怎么点都消不掉。
            # total 只统计本次真正返回的条目。
            total += 1
            if active:
                seen_paused.add(row['uid'])
            items.append({k: row[k] for k in ('id', 'uid', 'nickname', 'realm', 'operation', 'http_status', 'ts', 'action_error')} |
                         {'paused': active if known else None, 'pause_until': risk.get('until', 0),
                          'needs_review': bool(risk.get('needs_review')), 'failures': risk.get('failures', 0),
                          'group': group['name'], 'historical': bool(row['historical']), 'acknowledged': bool(row['acknowledged'])})
    return {'items': sorted(items, key=lambda x: x['ts'], reverse=True), 'failed_groups': failed_groups, 'total': total}


async def resume(ident: str) -> tuple[bool, str]:
    initialize()
    row = db.query_one('SELECT * FROM account_risk_events WHERE id=?', (ident,))
    if row is None:
        return False, '预警不存在'
    group = _group(row['scope'])
    if group is None:
        return False, '分组不可用'
    if row['operation'] != 'token_refresh' or row['http_status'] != 429:
        return False, '该预警不对应令牌刷新暂停'

    def newer_pause() -> bool:
        return db.query_one('''SELECT 1 FROM account_risk_events
            WHERE scope=? AND uid=? AND last_failure_at>? LIMIT 1''',
            (row['scope'], row['uid'], row['ts'])) is not None

    changed = '保护暂停记录已变化，请刷新后重新复核'
    if newer_pause():
        # 面板展示的可能是旧一轮暂停；直接清掉会误放行已经重新触发的账号。
        return False, changed
    ok, message, _, payload = await wb2api.clear_refresh_risk(row['uid'], base_url=group['base_url'],
        api_key=upstreamsvc.forward_api_key(group))
    if not ok:
        return False, message
    if is_risk_pause(payload):
        return False, '暂停尚未解除'
    # 等待上游期间可能又收到一次限流，旧的复核不能覆盖较新的暂停。
    with db._lock:
        if newer_pause():
            return False, changed
        db.execute('''UPDATE account_risk_events SET pause_until=0,needs_review=0,protection_active=0,failures=0
            WHERE scope=? AND uid=?''', (row['scope'], row['uid']))
    return True, ''


async def note_refresh_success(uid: str, directory: Path | str | None) -> None:
    initialize()
    if not db.query_one('SELECT id FROM account_risk_events WHERE scope=? AND uid=? AND failures>0 LIMIT 1',
                        (scope_of(directory), uid)):
        return
    group = _group(directory)
    if group:
        await wb2api._admin_account_call(uid, 'refresh-risk/success', base_url=group['base_url'],
            api_key=upstreamsvc.forward_api_key(group))


def acknowledge(ident: str) -> bool:
    initialize()
    with db._lock:
        conn = db.connect()
        cursor = conn.execute('UPDATE account_risk_events SET acknowledged=1 WHERE id=?', (ident,))
        conn.commit()
        return cursor.rowcount == 1


async def _loop() -> None:
    initialize()
    rows = db.query("SELECT * FROM task_logs WHERE ts>=? AND kind IN ('keepalive','checkin','travel','activity','user-resource') AND (message LIKE '%429%' OR lower(message) LIKE '%http 5%' OR message LIKE '%grant credits failed%') ORDER BY ts DESC LIMIT 500", (int(time.time())-48*3600,))
    await handle_tasks([dict(r) for r in rows])
    while True:
        try:
            await warnings(all_groups=True)
        except Exception:
            import logging
            logging.getLogger(__name__).exception('账号保护预警采集失败')
        await asyncio.sleep(30)


def start() -> None:
    global _task
    if _task is None or _task.done():
        _task = asyncio.get_running_loop().create_task(_loop())


def stop() -> None:
    if _task:
        _task.cancel()
