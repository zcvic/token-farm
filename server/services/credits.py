"""实时积分的短期缓存 + 积分变动留痕。

为什么要缓存：积分需要直接调腾讯接口（上游 /status 的 credits 只在它自己的
定时任务里刷新，滞后可达数小时）。但每次打开页面都全量查询会给腾讯带来
不必要的请求，账号多时更明显，也可能触发限流。

因此加一层 TTL 缓存：TTL 内的重复查询直接命中缓存，超过 TTL 才真正请求。
手动「刷新积分」可传 force=True 绕过缓存。命中缓存时会明确标记，
前端据此区分「实时」与「缓存」，不让滞后的数字伪装成刚查到的。

积分变动留痕：签到 / 活跃上报 / 猫猫旅行等都会让余额增加，但上游只在
旅行领奖时打印具体数额，签到与活跃都不打。因此这里在**每次真实查询成功后**
比对上一次的余额，只要增加就记一条流水，从而覆盖所有获取渠道。
（只记增加：减少是消耗，不属于"积分获取"。）
"""
from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
import re
import threading
import time
import uuid

from .. import db
from . import tencent

# uid -> (查询时间戳, 是否成功, 积分值, 消息, 到期列表)
# 到期列表跟着积分一起缓存：两者出自同一次账单请求，分开放会出现「余额是刚查的、
# 到期时间还是上一分钟那次查询的」这种自相矛盾的展示。
_cache: dict[str, tuple[float, bool, int | float | None, str, list[dict]]] = {}
TTL_SECONDS = 60
# 只让最后发起的查询修改登录标记和快照。重登/续期后忽略旧凭证的迟到结果，
# 避免并发打开多个页面的一批 401 被当成多次独立确认。
_pending_checks: dict[str, object] = {}

# 同一凭证的并发查账只打一次上游（上游 #610「余额反复查询」）。键是
# (uid, 凭证摘要)：重登 / 续期换了 AT 之后不能复用旧凭证的查询结果，否则会把
# 旧会话的余额和到期倒计时喂给新会话。值里的 bool 记发起方要不要留痕。
_inflight: dict[tuple[str, str], tuple[asyncio.Task, bool]] = {}


def _inflight_key(auth: dict) -> tuple[str, str] | None:
    """并发合并的键。拿不到 uid 或凭证时返回 None（各查各的）。"""
    uid = str(auth.get('uid') or '')
    token = str(auth.get('access_token') or '')
    if not uid or not token:
        return None
    return uid, hashlib.sha256(token.encode('utf-8')).hexdigest()[:16]


def _release_inflight(key: tuple[str, str], task: asyncio.Task) -> None:
    entry = _inflight.get(key)
    if entry is not None and entry[0] is task:
        _inflight.pop(key, None)

# 余额快照持久化在 settings 表，重启后仍能继续比对
_SNAP_KEY = 'credits_snapshot'

# 平台（Trae / Qoder）的余额快照**单独一份**。
#
# 为什么不并进上面那个 key：平台账号的 uid 与 WorkBuddy 不在同一个命名空间，
# 而 WorkBuddy 的余额合计（`balance.py` 的兜底）与积分收入比对都按 uid 取快照。
# 混在一起会让「某个平台的余额」被算进 WorkBuddy 的池子，金额虚高且很难查。
_PLATFORM_SNAP_KEY = 'credits_snapshot_platforms'

# 平台的批量积分查询会并发写快照（`asyncio.gather` / `to_thread`），
# 读改写同一份 JSON 必须串行，否则后写的会覆盖先写的账号。
_snap_lock = threading.Lock()

# 单次余额增加的记录上限，避免异常值刷屏（正常任务收益都远小于此）
_MAX_DELTA = 1_000_000


def cached_credits(uid: str) -> tuple[bool, int | float | None, str, list[dict]] | None:
    """命中未过期的缓存则返回，否则 None。"""
    item = _cache.get(uid)
    if not item:
        return None
    ts, ok, credits, message, expiries = item
    if time.time() - ts > TTL_SECONDS:
        return None
    return ok, credits, message, expiries


def cache_age(uid: str) -> int | None:
    """缓存已存在多少秒（未命中返回 None），用于界面标注「x 秒前」。"""
    item = _cache.get(uid)
    if not item:
        return None
    return max(0, int(time.time() - item[0]))


# ── 余额快照与变动流水 ───────────────────────────────────
def _load_snapshot() -> dict:
    raw = db.get_setting(_SNAP_KEY, None)
    if not raw:
        return {}
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save_snapshot(snap: dict) -> None:
    try:
        db.set_setting(_SNAP_KEY, json.dumps(snap, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        pass


def _package_keys(expiries: list[dict] | None) -> list[list[int]] | None:
    """把到期积分包列表转成可持久化的 `[到期时刻, 额度, 到账时刻]` 键。

    第三个字段是上游 CreateTime（epoch 秒）；缺失/旧补丁给 0，记账时回退采集
    时刻。拿不到到期列表返回 None（与「空列表」区分）。
    """
    if not isinstance(expiries, list):
        return None
    out: list[list[int]] = []
    for e in expiries:
        if not isinstance(e, dict):
            continue
        try:
            at = int(e.get('at'))
            amount = int(e.get('amount'))
        except (TypeError, ValueError):
            continue
        try:
            created = int(e.get('created') or 0)
        except (TypeError, ValueError):
            created = 0
        out.append([at, amount, created])
    return sorted(out, key=lambda item: (item[0], item[2]))


def _package_balances(packages: list[list[int]]) -> dict[int, int]:
    """按到期时刻汇总剩余额度；兼容旧快照的两元组。"""
    balances: dict[int, int] = {}
    for item in packages:
        at, amount = int(item[0]), int(item[1])
        balances[at] = balances.get(at, 0) + amount
    return balances


def record_balance(uid: str, nickname: str, credits: int | float | None,
                   expiries: list[dict] | None = None) -> int | None:
    """记录一次余额；写一条积分获取流水并返回本次入账额度。

    收入判据（issue #393）优先用**积分包出现**而不是余额净增：签到发 100、同一天
    有 100 的旧包到期时，余额净增为 0，只按净增记账会把这次签到收入完全吞掉。
    `expiries.amount` 是套餐剩余额度，会随消费减少。按到期时间汇总后，只记
    剩余额度的正向差额。新增到期桶仍能识别同日旧包到期抵消的签到收入。
    到期列表不可用时回退余额净增。

    首次见到的账号只建立基线、不记流水，否则会把历史余额误报成「刚获得」。
    """
    if not uid or credits is None:
        return None
    try:
        value = int(credits)
    except (TypeError, ValueError):
        return None

    now = int(time.time())
    snap = _load_snapshot()
    prev_raw = snap.get(uid)
    prev = _snapshot_value(prev_raw)
    prev_packages = None
    if isinstance(prev_raw, dict):
        raw_packages = prev_raw.get('packages')
        if isinstance(raw_packages, list):
            prev_packages = []
            for item in raw_packages:
                if isinstance(item, list) and len(item) >= 2:
                    try:
                        prev_packages.append([int(item[0]), int(item[1]),
                                              int(item[2]) if len(item) >= 3 else 0])
                    except (TypeError, ValueError):
                        continue
    packages = _package_keys(expiries)
    # 正余额却没有到期数据，不代表已知的空包基线。
    if packages == [] and value > 0:
        packages = None
    if prev_packages == [] and prev is not None and prev > 0:
        prev_packages = None
    previous_observation = prev_raw.get('observation_id', prev_raw.get('at', 0)) if isinstance(prev_raw, dict) else 0
    entry = {'credits': value, 'at': now, 'observation_id': uuid.uuid4().hex}
    if packages is not None:
        entry['packages'] = packages
    snap[uid] = entry
    _save_snapshot(snap)

    if prev is None:
        return None

    # 1) 同一到期桶的余额下降是消费。补充额度只计增加的部分。
    income = 0
    logs: list[dict] = []
    if packages is not None and prev_packages is not None:
        before = _package_balances(prev_packages)
        # 同一到期桶可能有多条包，额度先汇总；到账时刻取该桶里最晚的 CreateTime。
        created_by_at: dict[int, int] = {}
        for at, _amount, created in packages:
            created_by_at[at] = max(created_by_at.get(at, 0), created)
        for at, amount in _package_balances(packages).items():
            increase = amount - before.get(at, 0)
            if increase <= 0 or increase > _MAX_DELTA:
                continue
            income += increase
            created = created_by_at.get(at, 0)
            # 用上游到账时刻，而不是采集时刻（issue #414）；异常/未来值回退 now。
            deliver_at = created if 0 < created <= now else now
            logs.append({
                'ts': deliver_at,
                'uid': uid,
                'kind': 'credit',
                'level': 'credit',
                'credits': increase,
                'message': f'积分包 +{increase}（{datetime.datetime.fromtimestamp(at).strftime("%m-%d %H:%M")} 到期）'
                           + (f' · {nickname}' if nickname else ''),
                # 同一快照的并发观察去重，消费后再次补充相同额度可再次入账。
                'dedup_key': f'credit|{uid}|pkg-delta|{previous_observation}|{at}|{amount}',
            })
    # 2) 到期列表拿不到/没有新包时，退回余额净增（存量行为）。
    if not logs:
        delta = value - prev
        if delta <= 0 or delta > _MAX_DELTA:
            return None
        income = delta
        logs.append({
            'ts': now,
            'uid': uid,
            'kind': 'credit',
            'level': 'credit',
            'credits': delta,
            'message': f'余额 +{delta}（{prev} → {value}）'
                       + (f' · {nickname}' if nickname else ''),
            # 用余额值做去重键：同一余额只会留下一条流水
            'dedup_key': f'credit|{uid}|{value}',
        })
    db.add_task_logs(logs)
    return income or None


# ── 登录态失效标记（issue #490）────────────────────────────────────────
#
# 现场：账号的登录态被上游作废后，billing 接口返回 401（网关层直接拒），面板
# 拿不到实时积分，只能回退展示 /status 里的旧快照 —— 那个数字会误导用户以为
# 账号还能用；而前端原先只在「未加载」分支用 invalid_reason，池内账号显示的是
# 「在线 + 积分空白」，tooltip 还说「上游不可达」，恰好把「该重登」说成「上游坏了」。
#
# 判定克制是这里最重要的部分：
#   · 只认**明确的 401**（`查询失败 code=401`）。非 401 的失败一律不动标记，
#     否则一次超时就把有效告警抹掉了；
#   · 连续 `_SESSION_DEAD_MIN_FAILS` 次才置位。上游自己的分类里，纯 401 可能
#     是网关抖动或 token 轮换竞态，一次就判死太重；
#   · 本地 `expiresAt` 已过的账号不计数：那时的 401 是「令牌还没续期」的预期
#     结果，不能把只需刷新的账号说成被上游作废（issue #546）；
#   · 置位后 7 天有效；期间任一次查询 / 测活 / 刷新成功（或重登成功）立即清除。
_SESSION_DEAD_KEY = 'credits_session_dead'
_SESSION_DEAD_TTL = 7 * 86400
_SESSION_DEAD_MIN_FAILS = 2
_401_RE = re.compile(r'^(?:企业额度)?查询失败 code=(?:401|12153)\b')


def _is_upstream_401(message: str) -> bool:
    """错误文案是否是**上游**的 401。

    `tencent.fetch_credits` 的失败文案有两种形态：
      · `查询失败 code=<业务码>` —— 拿到了响应，业务码来自信封或 HTTP 状态；
      · `查询异常: ...` —— 网络/代理层异常，不算登录态失效。

    代理认证失败通常以 `查询异常` 出现（httpx 的 ProxyError），不会命中这里；
    这里再排除文案里带「代理/proxy」的兜底形态。
    """
    text = str(message or '')
    if '查询异常' in text:
        return False
    if '代理' in text or 'proxy' in text.lower():
        return False
    return bool(_401_RE.search(text))


def _session_dead_raw() -> dict:
    """原始标记表。at 在待确认时记首次失败时间，确认时改为首次置位时间。"""
    try:
        raw = db.get_setting(_SESSION_DEAD_KEY)
    except Exception:  # noqa: BLE001
        return {}
    if isinstance(raw, str) and raw.strip():
        try:
            raw = json.loads(raw)
        except Exception:  # noqa: BLE001
            return {}
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    for k, v in raw.items():
        if isinstance(v, dict):
            try:
                out[str(k)] = {'n': int(v.get('n') or 0),
                               'at': float(v.get('at') or 0)}
            except (TypeError, ValueError, OverflowError):
                continue
        else:
            # 兼容旧形态（uid -> 时间戳）：当作已置位 1 次。
            try:
                out[str(k)] = {'n': _SESSION_DEAD_MIN_FAILS, 'at': float(v)}
            except (TypeError, ValueError, OverflowError):
                continue
    return out


def session_dead_since() -> dict[str, float]:
    """已确认且未过期的账号及本次首次确认时间。持续失败不重复触发通知。"""
    now = time.time()
    return {uid: rec['at'] for uid, rec in _session_dead_raw().items()
            if rec['n'] >= _SESSION_DEAD_MIN_FAILS and rec['at'] > 0
            and 0 <= now - rec['at'] <= _SESSION_DEAD_TTL}


def session_dead_uids() -> set[str]:
    """已置位且未过期的「登录态失效」uid 集合。"""
    return set(session_dead_since())


def _locally_expired(auth: dict) -> bool:
    """本地记录的令牌是否已过期（`expires_at` 已过）。

    积分查询只带账号文件里的 accessToken，不会先刷新。令牌已过期时返回 401
    是预期结果（网关或续期巡检还没来得及续期），不能据此认定「登录态被上游
    作废」并让用户重新扫码 —— 列表本来就会把这种账号标成「已过期」。
    字段缺失或解不出时返回 False（保守：仍按原口径计数）。
    """
    try:
        exp = int(auth.get('expires_at') or 0)
    except (TypeError, ValueError):
        return False
    return exp > 0 and time.time() >= exp


def _save_session_dead(marks: dict) -> None:
    try:
        db.set_setting(_SESSION_DEAD_KEY, json.dumps(marks, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        pass
    # 标记一变，两个缓存都得立刻失效：列表侧 30 秒的 uid 集合缓存，以及
    # 账号列表本身 4 秒的响应缓存 —— 否则用户刚恢复/刚置位看到的是旧状态。
    try:
        from .wb2api import invalidate_session_dead_cache
        invalidate_session_dead_cache()
    except Exception:  # noqa: BLE001
        pass
    try:
        from . import accountcache
        accountcache.clear()
    except Exception:  # noqa: BLE001
        pass


def note_session_failure(uid: str) -> None:
    """过期后重新累计。已确认的告警保持首次置位时间，不因轮询而无限续期。"""
    if not uid:
        return
    uid = str(uid)
    with db._lock:
        marks = _session_dead_raw()
        rec = marks.get(uid)
        now = time.time()
        n = 0
        if rec and rec['at'] > 0 and 0 <= now - rec['at'] <= _SESSION_DEAD_TTL:
            n = max(0, rec['n'])
        if n >= _SESSION_DEAD_MIN_FAILS:
            return
        marks[uid] = {'n': n + 1, 'at': now}
        _save_session_dead(marks)


def clear_session_dead(uid: str) -> None:
    """清除标记（查询 / 测活 / 刷新 / 重登成功，账号删除）。"""
    if not uid:
        return
    uid = str(uid)
    _pending_checks.pop(uid, None)
    with db._lock:
        marks = _session_dead_raw()
        if uid not in marks:
            return
        marks.pop(uid)
        _save_session_dead(marks)


async def get_credits(
    auth: dict,
    *,
    force: bool = False,
    nickname: str = '',
    record: bool = True,
) -> tuple[bool, int | float | None, str, bool, int | None, list[dict]]:
    """查询积分（带 TTL 缓存）。

    返回 (是否成功, 积分, 消息, 是否来自缓存, 缓存已存在秒数, 到期列表)。
    到期列表见 tencent.fetch_credits 的说明。
    真实查询成功且 record=True 时，顺带比对余额并记录积分变动流水。

    **同一凭证的并发查询只打一次上游**（参考仓 #610「余额反复查询」）：多个页面
    同时刷新同一账号时，后到的请求等第一笔的结果，而不是各自再查一遍账单。合并
    只在 uid 与 AT 都相同时成立——重登 / 续期换了凭证就必须重新查，旧会话的结果
    不能喂给新会话。force=True（手动刷新）既不搭车也不登记，就是要打一次上游。
    """
    uid = str(auth.get('uid') or '')
    if uid and not force:
        hit = cached_credits(uid)
        if hit is not None:
            ok, credits, message, expiries = hit
            return ok, credits, f'{message}（缓存）', True, cache_age(uid), expiries

    key = None if force else _inflight_key(auth)
    if key is not None:
        entry = _inflight.get(key)
        if entry is not None:
            task, records = entry
            # 发起方不留痕、本次要求留痕时不能搭车：否则这一笔收入会漏记。
            if not task.done() and (records or not record):
                return await asyncio.shield(task)

    async def _run() -> tuple[bool, int | float | None, str, bool, int | None, list[dict]]:
        ticket = object()
        if uid:
            _pending_checks[uid] = ticket
        try:
            ok, credits, message, expiries = await tencent.fetch_credits(auth)
        finally:
            current = _pending_checks.get(uid) is ticket
            if current:
                _pending_checks.pop(uid, None)
        if uid and not current:
            return ok, credits, message, False, None, expiries
        if uid:
            # 登录态失效标记：明确的 401 / 12153 连续达到阈值才算数。
            # 其他临时失败（超时 / 5xx / 代理错误）什么都不做 —— 不能把已有的
            # 有效标记清掉，否则一次网络抖动就抹掉告警。
            if ok:
                clear_session_dead(uid)
            elif _is_upstream_401(message):
                # 本地令牌已过期时，401 是「还没刷新」的预期结果，不记「被上游作废」。
                if not _locally_expired(auth):
                    note_session_failure(uid)
            # 仅缓存成功结果：失败往往是临时网络问题，不该被缓存住
            if ok:
                _cache[uid] = (time.time(), ok, credits, message, expiries)
            else:
                _cache.pop(uid, None)

        if ok and record:
            try:
                record_balance(uid, nickname, credits, expiries)
            except Exception:  # noqa: BLE001
                pass

        return ok, credits, message, False, None, expiries

    if key is None:
        return await _run()
    # 先登记再 await：同一事件循环里后到的调用才能看到这笔在途查询。
    task = asyncio.ensure_future(_run())
    _inflight[key] = (task, record)
    task.add_done_callback(lambda done: _release_inflight(key, done))
    return await asyncio.shield(task)


def forget(uid: str) -> None:
    """账号删除后把它的余额登记一并清掉（issue #404）。

    快照不是审计日志：它回答的是「这些账号现在还有多少积分」。账号都删了，
    留着这条登记只会让按 uid/按域汇总的外部调用方算出虚高的余额。历史留痕
    由 task_logs 负责，不靠这张设置表。
    """
    if not uid:
        return
    uid = str(uid)
    snap = _load_snapshot()
    if uid in snap:
        snap.pop(uid, None)
        _save_snapshot(snap)
    _cache.pop(uid, None)
    # 账号已经删了，登录态失效标记也一并清掉，避免 uid 被复用时误报。
    clear_session_dead(uid)


def invalidate(uid: str | None = None) -> None:
    """清除缓存（uid 为空则全清）。签到等会改变余额的操作后调用。"""
    if uid:
        _cache.pop(uid, None)
    else:
        _cache.clear()

def _snapshot_value(raw: object) -> int | None:
    """快照条目的数值。新形态是 {'credits': n, 'at': ts}；升级前存的是纯数字。"""
    if isinstance(raw, dict):
        raw = raw.get('credits')
    try:
        return int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _snapshot_time(raw: object) -> int | None:
    """快照条目的登记时刻（旧形态没有，返回 None）。"""
    if isinstance(raw, dict):
        try:
            return int(raw.get('at'))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None
    return None


def snapshot_entries() -> dict:
    """已登记的积分快照（**只读本地记录，不触发任何上游查询**）。

    给管理端的只读查询用：面板平时已经在记录余额（`record_balance`），这里只是把
    那份记录连同**登记时刻**一起交出来。数字可能是几分钟/几小时前的，调用方要如实
    标注为「已登记」而不是实时余额 —— 这也是它不查上游的原因：既省一次账单请求，
    也不会因为别人刷新页面就给上游加压。
    """
    snap = _load_snapshot()
    rows: list[dict] = []
    for uid, raw in snap.items():
        value = _snapshot_value(raw)
        if value is None:
            continue
        rows.append({'uid': str(uid), 'credits': value, 'registered_at': _snapshot_time(raw)})
    rows.sort(key=lambda r: r['uid'])
    newest = max((r['registered_at'] or 0 for r in rows), default=0)
    return {'snapshot_at': newest, 'count': len(rows), 'accounts': rows}


# ── 平台账号（Trae / Qoder）的余额快照 ────────────────────
def _platform_key(platform: str) -> str:
    return str(platform or '').strip().lower()


def _load_platform_snapshot() -> dict:
    raw = db.get_setting(_PLATFORM_SNAP_KEY, None)
    if not raw:
        return {}
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:  # noqa: BLE001
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(key): value for key, value in data.items() if isinstance(value, dict)}


def _save_platform_snapshot(snap: dict) -> None:
    try:
        db.set_setting(_PLATFORM_SNAP_KEY, json.dumps(snap, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        pass


def _platform_value(raw: object) -> int | float | None:
    """平台快照条目的数值。与 `_snapshot_value` 的区别是**保留小数**：

    国际版额度是美元（0.75），按 WorkBuddy 的整数口径 `int()` 会截成 0。
    """
    if isinstance(raw, dict):
        raw = raw.get('credits')
    if raw is None or isinstance(raw, bool):
        return None
    try:
        number = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if number != number or number in (float('inf'), float('-inf')):
        return None
    return int(number) if number.is_integer() else round(number, 2)


def _platform_unit(raw: object) -> str:
    """快照条目的单位：只有明确的 `usd` 才记下来，其余一律当积分。

    为什么要存：Kilo 的余额与 Trae 国际版都是美元。查询失败回退旧值时，若只
    交回数字而丢掉单位，界面会把 `$12.34` 画成「12 积分」——数量级完全错。
    默认值不写进快照（老条目只有 `credits`/`at`），这样升级前后读出来一致。
    """
    if isinstance(raw, dict) and raw.get('unit') == 'usd':
        return 'usd'
    return 'credits'


# 快照里愿意保留的到期包字段：余额是**数字**，到期是**明细**，两者一起存才能
# 在查询失败回退旧值时把「哪一笔、还有几天到期」一起交代清楚。
def _epoch_seconds(value: object) -> int | None:
    """时间戳统一成秒：兼容个别平台误传的毫秒值。

    `expire_at` / `next_expire_at` 全项目约定是 epoch 秒。豆包曾把上游的毫秒
    `end_time` 原样塞进来，界面上就成了「两千多万天后到期」。快照读写都走这里，
    修复后旧快照也会在读出时自动纠正，不必等下一次成功查询。
    """
    try:
        stamp = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if stamp <= 0:
        return None
    return stamp // 1000 if stamp >= 1_000_000_000_000 else stamp


# 快照里愿意保留的到期包字段：余额是**数字**，到期是**明细**，两者一起存才能
# 在查询失败回退旧值时把「哪一笔、还有几天到期」一起交代清楚。
def _platform_expiries(raw: object) -> list[dict]:
    """从适配器的积分结果 / 快照条目里取可展示的到期包。

    只留 `amount` / `expire_at` / `label` 三项：这是前端 `PlatformCreditsExpiry`
    的全部字段，多存只会让这份 JSON 随着上游响应结构一起漂移。余额为 0 的包
    （已用完）与没有到期时刻的包不存：前者永远不会再回到可花的余额，后者排不出
    倒计时，留在快照里只会让「最近到期」算错。
    """
    if not isinstance(raw, dict):
        return []
    packs = raw.get('expires')
    if not isinstance(packs, list):
        return []
    out: list[dict] = []
    for pack in packs:
        if not isinstance(pack, dict):
            continue
        amount = _platform_value(pack.get('amount'))
        expire_at = _epoch_seconds(pack.get('expire_at'))
        if amount is None or amount <= 0 or not expire_at:
            continue
        out.append({'amount': amount, 'expire_at': expire_at,
                    'label': str(pack.get('label') or '')[:120]})
    out.sort(key=lambda item: item['expire_at'])
    return out[:64]


def _platform_next_expire(expiries: list[dict], raw: object) -> int | None:
    """最早到期时刻：优先用适配器算好的 `next_expire_at`，否则从明细里取最小。"""
    if isinstance(raw, dict):
        value = _epoch_seconds(raw.get('next_expire_at'))
        if value:
            return value
    return min((item['expire_at'] for item in expiries), default=None)


def record_platform_balance(platform: str, uid: str,
                            credits: int | float | None) -> int | None:
    """登记一次平台账号余额，返回登记时刻（epoch 秒）。

    与 `record_balance` 的区别：**不写积分流水**。平台模式的收入已经由签到路由
    写进带 `platform` 列的 `checkin_logs` **和** `task_logs`（`kind='checkin'`，
    平台任务页的「自动任务与积分记录」读后者）；在这里再写一条 `kind='credit'`
    会让同一笔到账在平台任务页被统计两次，等于重复入账。

    所以这里只保存「最近一次看到的余额」，用途有两个：只读对账、以及实时查询
    失败时给界面一个明确标注过时间的上次登记值（而不是一个 `—`）。
    """
    return record_platform_balances(platform, {uid: credits})


def record_platform_balances(platform: str, entries: dict[str, object]) -> int | None:
    """批量登记（一次读改写），返回登记时刻；没有可登记的值时返回 None。

    批量查询是并发拿回 N 个账号的，逐个调用会让这份 JSON 被读改写 N 次；
    这里合并成一次，锁也只进一次。

    `entries` 的值可以是纯数字，也可以是适配器 `credits()` 的整条结果
    （`{credits, expires, next_expire_at}`）——后者让快照同时留下**到期明细**，
    查询失败回退旧值时界面才不会突然「有效期消失」。
    """
    platform = _platform_key(platform)
    if not platform or not isinstance(entries, dict):
        return None
    clean: dict[str, dict] = {}
    for uid, raw in entries.items():
        uid = str(uid or '').strip()
        value = _platform_value(raw)
        if not uid or value is None:
            continue
        expiries = _platform_expiries(raw)
        entry = {'credits': value, 'expires': expiries,
                 'next_expire_at': _platform_next_expire(expiries, raw)}
        # 只在确实是美元时写这一项：老条目 / 积分平台保持原有形状，读出与
        # 改造前一致（快照是对账用的，多一个恒为 `credits` 的字段只会让
        # 既有测试与外部脚本无谓地对不上）。
        if _platform_unit(raw) == 'usd':
            entry['unit'] = 'usd'
        clean[uid] = entry
    if not clean:
        return None
    now = int(time.time())
    with _snap_lock:
        snap = _load_platform_snapshot()
        bucket = snap.get(platform)
        if not isinstance(bucket, dict):
            bucket = {}
        for uid, entry in clean.items():
            bucket[uid] = {**entry, 'at': now}
        snap[platform] = bucket
        _save_platform_snapshot(snap)
    return now


def platform_snapshot_entry(platform: str, uid: str) -> dict | None:
    """单个平台账号的上次登记值（没有登记过返回 None）。

    带上 `expires` / `next_expire_at`：回退旧值时界面照常显示有效期，而不是
    把「这一笔什么时候到期」这一行整块吞掉。美元余额（Kilo / Trae 国际版）
    另带 `unit='usd'`，否则界面会把旧值按积分画。
    """
    bucket = _load_platform_snapshot().get(_platform_key(platform)) or {}
    raw = bucket.get(str(uid or '').strip())
    value = _platform_value(raw)
    if value is None:
        return None
    expiries = _platform_expiries(raw)
    entry = {'uid': str(uid), 'credits': value,
             'registered_at': _snapshot_time(raw),
             'expires': expiries,
             'next_expire_at': _platform_next_expire(expiries, raw)}
    if _platform_unit(raw) == 'usd':
        entry['unit'] = 'usd'
    return entry


def platform_snapshot_entries(platform: str) -> dict:
    """某个平台的已登记余额（只读本地记录，不触发上游查询）。"""
    key = _platform_key(platform)
    bucket = _load_platform_snapshot().get(key) or {}
    rows: list[dict] = []
    for uid, raw in bucket.items():
        value = _platform_value(raw)
        if value is None:
            continue
        expiries = _platform_expiries(raw)
        row = {'uid': str(uid), 'credits': value,
               'registered_at': _snapshot_time(raw),
               'expires': expiries,
               'next_expire_at': _platform_next_expire(expiries, raw)}
        if _platform_unit(raw) == 'usd':
            row['unit'] = 'usd'
        rows.append(row)
    rows.sort(key=lambda r: r['uid'])
    newest = max((r['registered_at'] or 0 for r in rows), default=0)
    return {'platform': key, 'snapshot_at': newest,
            'count': len(rows), 'accounts': rows}


def forget_platform(platform: str, uid: str) -> None:
    """删号后清掉该平台的登记（快照不是审计日志，见 `forget`）。"""
    key = _platform_key(platform)
    uid = str(uid or '').strip()
    if not key or not uid:
        return
    with _snap_lock:
        snap = _load_platform_snapshot()
        bucket = snap.get(key)
        if not isinstance(bucket, dict) or uid not in bucket:
            return
        bucket.pop(uid, None)
        if bucket:
            snap[key] = bucket
        else:
            snap.pop(key, None)
        _save_platform_snapshot(snap)
