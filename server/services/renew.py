"""token 自动续期（issue #40）。

## 背景：为什么需要这个模块

用户报的是「登录的账号那个 token 不会自动续期，到期了需要重新扫码或登录」。
排查后确认这不是我们的 bug，而是**没有被任何一方覆盖到的空档**：

上游 workbuddy2api **有**刷新能力，但只在三个**内部**时机触发：

  · 保活排程：`schedule.keepalive_hours`，**默认每天只有 22 点一次**；
  · 每次 chat 选号后、token 距到期不足 `RefreshSkew`（默认 10 分钟）时；
  · 签到前 token 临近过期时。

后两条都要求**真的有人在用这个号**。于是下面这几种情况下 token 会一路走到
过期而无人续期：

  · 账号长期闲置、没有对话流量（第二、三条永不触发）；
  · 上游容器停机、或调度器没跑（第一条也断了）；
  · 保活时刻那一刻网络抖动，而下次要等一整天。

而 accessToken 的有效期是**有限的**（实测签发 60 天；短的可到几天）。一旦过期，
该账号就彻底不可用了——只能重新扫码。用户看到的正是这个。

## 本模块做什么

进程内定时巡检，**只做上游没覆盖的那部分**：账号的 token 剩余时间低于阈值时
主动调腾讯的刷新接口续期，并把新 token 原子写回账号文件（上游热加载会自己
捡起来）。

刻意**不重复上游的保活排程**：
  · 不按整点跑（上游已有 keepalive_hours），而是按**剩余寿命**判断——
    「快过期了才刷」，与「到点就刷一遍」是两件事，前者才能覆盖长期闲置的号；
  · 不看上游的开关（`keepalive_enabled=false` 是用户对**上游排程**的选择，
    而 token 过期会让账号彻底报废，属于我们不能放任的那类问题）；
  · 不做签到、不做任何业务动作，只续期。

## 阈值为什么是「剩余 3 天」

太短（比如上游选号路径的 10 分钟）要求巡检足够频繁才赶得上，而巡检间隔本身
有几小时的粒度；太长会在 token 刚签发时白白多刷几次。3 天给了足够余量：
巡检间隔（1 小时）远小于它，且一个 60 天有效期的令牌只会在最后 5% 寿命里被刷。

刷新失败时**不做惩罚**（不冷却、不禁用账号）：续期是尽力而为的辅助动作，
失败可能只是网络抖动；真正的可用性判断仍由上游的选号与保活负责。失败会记在
任务日志里（kind=keepalive），用户能看见。

## 平台账号（Trae / Qoder / MiniMax Code / Cline）

平台账号**不在**上面那套目录里（`platforms/<name>/accounts/`），刷新协议也各不
相同：Trae 是轮换式 `ExchangeToken`，Qoder 是内置网关里的 OAuth token 刷新，
MiniMax Code 与 Cline 都是 OAuth 一次性 refresh token。它们各自由 `refresh_trae_all` /
`refresh_qoder_all` / `refresh_minimax_all` / `refresh_cline_all` 单独巡检，接在同一条
循环上，但状态互不影响（一段抛错不让另一段整小时都跑不到）。续期一律走适配器的
`refresh_account`：

  · Trae：适配器负责「先看客户端是否已刷新」「刷新后原子落盘并回写客户端」，
    绕开它会因为轮换把用户的 IDE 登出；
  · Qoder：适配器转给内置网关，网关负责 token 落盘与 COSY 会话失效重建；
    直接打回环 HTTP 会漏掉这两步；
  · MiniMax：refresh token 换发后旧的立即作废，适配器按账号加锁并**先落盘
    再使用**；绕开它会丢掉新 token，账号只能重新登录。
  · Cline：与 MiniMax 同一套一次性令牌语义，判据却不同——上游不给 refresh
    token 的寿命，所以 `force=False` 时一律跳过，只由「令牌刷新计划」定期轮换，
    见 `refresh_cline_all`。

Qoder 的 accessToken 寿命比 WorkBuddy 短得多（jobToken 约 24 小时、deviceToken
约 30 天），所以阈值单独取 6 小时，见 `_QODER_RENEW_BEFORE_SECONDS`。MiniMax
的 accessToken 只有约 1 小时，但它本来就由适配器在每次使用前按需刷新——按剩余
寿命巡检等于让闲置号每小时轮换一次一次性 refresh token，所以这里判的是
**refresh token 的到期时间**，见 `refresh_minimax_all`。Cline 的 access token
更短（约 10 分钟）、refresh token 又没有寿命可判，于是只剩「计划任务定期轮换」
这一条路，见 `refresh_cline_all`。

Loomy / DuMate / Kilo / Discovery **有意不在这里**：Loomy 没有 refresh token，
只能密码重登（按小时重复登录容易触发风控）；DuMate 的凭证是长期 Cookie，既没有
到期时间可判，换 token 也只是探活；Kilo 的 token 是一年期且没有 refresh token，
续不了；Discovery 是 API Key，巡检里的「续期」只能退化成探活，而探活本身就是一次
额度探针，按小时打整池会把耗尽的账号反复计入限流。四者都靠「下次请求 401 / 402
时重登、重新导入或换号」兜底，理由见 `docs/multi-platform.md`。

没有账号的平台会被 `has_accounts_hint()` 直接跳过——Qoder 的内置网关不该因为
一条令牌巡检就被拉起来。
"""
from __future__ import annotations

import asyncio
import datetime
import logging
import time
from pathlib import Path

from .. import config, db, upstreamsvc
from . import credits as creditsvc
from . import taskpacing
from . import accountrisk
from . import tencent, wb2api
from .errtext import err_text


logger = logging.getLogger(__name__)

# 巡检间隔（秒）。1 小时：与「剩余 3 天」的阈值配合，最多晚 1 小时发现
# 待续期账号，仍远早于过期。
_CHECK_INTERVAL_SECONDS = 3600

# 剩余寿命低于此值即续期（秒）。见模块文档「阈值为什么是剩余 3 天」。
_RENEW_BEFORE_SECONDS = 3 * 86400

# Qoder 的续期窗口（秒）。**不能**直接复用 3 天：它的 jobToken 寿命约 24 小时、
# deviceToken 约 30 天，按 3 天判会让每个刚签发的 jobToken 立刻落进窗口，等于
# 每小时都去换一遍 token（还可能把上游风控喂饱）。取 6 小时：巡检一小时一跳，
# 最长晚 1 小时发现，仍远早于过期。
_QODER_RENEW_BEFORE_SECONDS = 6 * 3600

# MiniMax 的续期窗口（秒），判的是 **refresh token** 的到期时间，不是 access
# token。access token 只有约 1 小时，而适配器每次使用前会按 2 分钟余量自己换；
# 巡检再按 access token 判，等于让每个闲置号每小时轮换一次**一次性** refresh
# token——多一轮上游风控，也把「上游已换发、本地还没落盘」的丢链窗口放大 N 倍。
# refresh token 的寿命是天级的，所以沿用 WorkBuddy 的 3 天：巡检一小时一跳，
# 有足够余量。
_MINIMAX_RENEW_BEFORE_SECONDS = 3 * 86400

# Accio 的 refresh token 没有单独寿命（上游只下发 access 的 `expiresAt`），
# 所以巡检只看 access 的到期时间。提前 2 小时续期：既不会让令牌在两次巡检
# 之间过期，也不会把一个还很久的 token 反复轮换。
_ACCIO_RENEW_BEFORE_SECONDS = 2 * 3600

# LobsterAI 的 accessToken 是分钟级到小时级的 JWT，refreshToken 续期时可能轮换。
# 同样只看 access 的到期时间，窗口取 2 小时（大于 1 小时的巡检间隔，保证一定能
# 赶上）。没有 refreshToken 的账号（手工只贴了 access）跳过，到期后重新导入。
_LOBSTERAI_RENEW_BEFORE_SECONDS = 2 * 3600

# 连续写入失败（磁盘只读等）时不刷屏的间隔
_LOG_THROTTLE_SECONDS = 6 * 3600

_loop_task: asyncio.Task | None = None
_last_fail_log: dict[str, float] = {}


def _needs_renew(expires_at: int, now: int | None = None) -> bool:
    """该到期时刻是否已进入续期窗口。"""
    if expires_at <= 0:
        return False          # 解不出到期时间：不臆测，交给上游
    now = int(time.time()) if now is None else now
    return expires_at - now <= _RENEW_BEFORE_SECONDS


def _account_payload(raw: dict, base_dir: Path | None = None) -> dict:
    """账号文件 → `tencent.refresh_token` 需要的扁平结构。"""
    acct = raw.get('account') if isinstance(raw.get('account'), dict) else {}
    auth = raw.get('auth') if isinstance(raw.get('auth'), dict) else {}
    return {
        '_risk_auth_dir': str(base_dir or config.AUTH_DIR),
        'access_token': auth.get('accessToken', ''),
        'refresh_token': auth.get('refreshToken', ''),
        'uid': acct.get('uid', ''),
        'nickname': str(acct.get('nickname') or ''),
        'enterprise_id': acct.get('enterpriseId', ''),
        'domain': auth.get('domain', ''),
        'realm': raw.get('realm') or auth.get('realm'),
        'device_token': str(raw.get('device_token') or ''),
        'proxy': str(raw.get('proxy') or ''),
        'proxy_session': str(raw.get('proxy_session') or ''),
    }


async def refresh_and_save(filename: str, base_dir: Path | None,
                           auth: dict) -> tuple[bool, str, dict]:
    """刷新一次并写回：发送前/写回前都核对凭证，明确拒绝才计入登录态失效。

    `auth` 需含 `_refresh_file = (filename, base_dir)`（由调用方设置），
    使其在真正发请求前回读文件复核；写回时 `expected=` 再在文件锁内复核一次。
    """
    uid = str(auth.get('uid') or '')
    ok, message, fields = await tencent.refresh_token(auth)
    if not ok:
        if fields.get('session_rejected'):
            # 若等待响应期间已重登，不把旧账号的失败记到新的登录态上。
            try:
                current = wb2api.read_account_file(filename, base_dir)
            except (ValueError, OSError):
                current = None
            if current is not None and tencent.same_credentials(current, auth):
                try:
                    creditsvc.note_session_failure(uid)
                except Exception:  # noqa: BLE001
                    pass
        return False, message, {}
    try:
        tencent.update_auth_tokens(filename, fields, base_dir, expected=auth)
    except (ValueError, OSError) as exc:
        # 刷新成功但写不进去：如实说清。**不能报成功**——磁盘上还是旧 token，
        # 重启后又变回过期状态，比直接失败更难查。
        return False, f'{message}，但写入账号文件失败：{err_text(exc)}（有效期未保存）', {}
    # 刷新成功证明 refreshToken 仍有效、会话已恢复：清掉「登录态失效（需重登）」
    # 标记（issue #546），否则刚被续期救回来的账号列表里还挂着旧徽章。
    try:
        creditsvc.clear_session_dead(uid)
    except Exception:  # noqa: BLE001
        pass
    return True, message, fields


def _iter_accounts():
    """续期巡检覆盖的账号：默认目录 + 各分组登记的账号目录。

    产出 `(目录, 账号)` 对——目录必须一路带着：读文件与回写必须落在同一个
    目录里，否则会把 A 组的凭证写进 B 组（或读错对象）；两边文件名相同时
    这种错误完全看不出来。
    """
    dirs: list[Path | None] = [None]
    # 按解析后的绝对路径去重：不同分组可能登记同一个目录（或它的别名），
    # 同一账号会被巡检两次，第二次拿着刚轮换过的旧 RT 再刷一次。
    seen = {config.AUTH_DIR.resolve()}
    for up in upstreamsvc.list_upstreams(include_default=False):
        raw = str(up.get('auth_dir') or '').strip()
        if not raw:
            continue
        directory = Path(raw).resolve()
        if directory in seen:
            continue
        seen.add(directory)
        dirs.append(Path(raw))
    for d in dirs:
        for acct in wb2api.list_auth_accounts(d):
            yield d, acct


async def refresh_all(force: bool = False, now: int | None = None) -> dict:
    """巡检一遍所有账号并续期，返回统计（`{checked, renewed, failed, skipped}`）。

    `force=False`（默认）：只处理进入续期窗口（剩余 < `_RENEW_BEFORE_SECONDS`）
    的账号——自动续期的主路径。

    `force=True`：**无条件**刷新所有账号，与剩余寿命无关。供「令牌刷新计划」
    及其「立即执行一次」用——对应「每 N 天全量刷一次」的诉求，也覆盖那些距
    过期还早、但用户就是想定期换一遍令牌的场景。

    逐个串行：账号数是个位数到几十，且腾讯那边对高频请求有风控——并发刷新
    得不偿失（上游保活也是串行）。分组（多账号池）登记的目录一并巡检。
    """
    stats = {'checked': 0, 'renewed': 0, 'failed': 0, 'skipped': 0}
    pacer = taskpacing.AccountPacer('keepalive')
    for base_dir, acct in _iter_accounts():
        # 面板停用（改名）的账号不续期：它已退出账号池，用户明确表示不用它。
        # 但**状态位停用（manual_disabled）要照常续期**——那条路的语义是
        # 「只摘对话流量，凭证与积分保持活跃」（issue #45）。
        if acct.get('disabled_by_panel'):
            stats['skipped'] += 1
            continue
        # 风控等待窗口（上游 #610「共享续期等待」的本地落点）：网关或面板已经登记
        # 「到点之前不要再刷」时，巡检不能在这里反复试。429 期间连刷既不会换到新
        # 凭证，还会把一次临时限流累积成 session_dead，用户看到的就是「刚续期又
        # 提示登录失效」。手动单号刷新在 accounts 路由里另判（那里会告诉用户还要等多久）。
        if accountrisk.is_risk_pause(acct):
            stats['skipped'] += 1
            logger.info('续期命中风控等待窗口，跳过: %s', acct.get('file'))
            continue
        # `skip_tasks` 只跳过**成长任务**（签到 / 旅行 / 活跃等），**不跳过**
        # token 续期：只转发的账号也必须续期，否则 AT 到期后转发会 401
        # （2026-11-28 审查：曾把保活一起停掉，等于两个月后自动废号）。
        if not force and not _needs_renew(int(acct.get('expires_at') or 0), now):
            continue
        await pacer.wait()
        name = acct['file']
        # 日志与限频用的标签：不同分组的同名文件要区分开，否则两组的同名账号
        # 会共用同一条限频记录，其中一组的问题被另一组静默掩盖。
        label = name if base_dir is None else f'{base_dir.name}/{name}'
        try:
            # 排队期间可能已停用、删除、重新登录或续期。定时任务只认原来的在线
            # 文件，不能沿用手工操作的 .disabled 回退读取（那个文件已退出账号池）。
            raw = wb2api.read_account_file(name, base_dir)
        except FileNotFoundError:
            stats['skipped'] += 1
            continue
        except Exception as exc:  # noqa: BLE001
            _note_failure(label, f'读取失败: {err_text(exc)}', acct)
            stats['checked'] += 1
            stats['failed'] += 1
            continue
        payload = _account_payload(raw, base_dir)
        # 发送前与写回前都要核对凭证：排队期间账号可能已经重登或续期。
        payload['_refresh_file'] = (name, base_dir)
        expires_at = wb2api.account_expiry((raw.get('auth') or {}).get('expiresAt'))
        if (acct.get('uid') and str(acct['uid']) != str(payload['uid'])) or (
                not force and not _needs_renew(expires_at, now)):
            stats['skipped'] += 1
            continue
        stats['checked'] += 1
        if not payload['refresh_token']:
            # 没有 refreshToken 就是真的续不了（要么重新扫码，要么它本就只有
            # 一个长期令牌）。记一次日志，别静默——用户看任务记录能明白原因。
            _note_failure(label, '缺少 refreshToken，无法续期（需重新扫码或登录）', acct)
            stats['failed'] += 1
            continue
        ok, message, _fields = await refresh_and_save(name, base_dir, payload)
        if not ok:
            _note_failure(label, message, acct)
            stats['failed'] += 1
            continue
        stats['renewed'] += 1
        _last_fail_log.pop(label, None)
        logger.info('token 已续期: %s（%s）', label, message)
        _record(acct, 1, f'token 自动续期成功（{message}）')
    return stats


async def renew_once(now: int | None = None) -> dict:
    """按剩余寿命巡检一遍（保留原入口，等价于 `refresh_all(force=False)`）。"""
    return await refresh_all(force=False, now=now)


# ── 令牌刷新计划：「每 N 天全量刷一次」────────────────────────
#
# 与上面的「按剩余寿命续期」并列的第二条路径：用户显式要求「每 5 天把全部账号
# 刷一遍」，不看剩多少天。配置存 db 的 settings 表（与「定时领奖」同一套），
# 因为它是**本端**的调度意图，不该写进上游 config.json（那是上游自己的排程）。
_PLAN_KEY = 'token_refresh_plan'
# **默认开启**：令牌过期是不可逆的（只能重新扫码 / 重新登录），而「每 N 天全量刷
# 一遍」本身幂等、又不看剩余寿命，正好补上「剩下的 3 天窗口巡检」覆盖不到的那种
# 「到期时间解不出来 / 时钟漂移」的账号。每 5 天凌晨 3 点一次，成本可忽略。
_PLAN_DEFAULTS = {'enabled': True, 'interval_days': 5, 'hour': 3, 'last_run': 0}


def _normalise_plan(raw: object) -> dict:
    """把库里的值收敛成合法计划：字段缺失/被手改成非法值时逐项兜底。"""
    plan = dict(_PLAN_DEFAULTS)
    if isinstance(raw, dict):
        plan.update({k: raw[k] for k in _PLAN_DEFAULTS if k in raw})
    # 脏值一律**关掉**，不做 `bool(...)` 强转：把 'yes' / 1 之类的非布尔值
    # 当开启，会在用户不知情时开始定时打腾讯接口。宁可默认关，让它显式打开。
    if not isinstance(plan['enabled'], bool):
        plan['enabled'] = False
    for key, lo, hi, default in (('interval_days', 1, 365, 5), ('hour', 0, 23, 3)):
        val = plan.get(key)
        if isinstance(val, bool) or not isinstance(val, int) or not lo <= val <= hi:
            plan[key] = default
    last = plan.get('last_run')
    plan['last_run'] = int(last) if (isinstance(last, (int, float))
                                     and not isinstance(last, bool) and last > 0) else 0
    return plan


def get_plan() -> dict:
    """当前计划（含 `last_run`，可能为 0 = 从未跑过）。"""
    return _normalise_plan(db.get_setting(_PLAN_KEY))


def set_plan(enabled: object, interval_days: object, hour: object) -> dict:
    """保存计划；校验失败抛 `ValueError` / `TypeError`（路由转 400）。

    参数声明为 `object` 而不是 `bool`/`int`：值与类型都由本函数在运行时校验
    （输入来自 HTTP JSON，类型本就不受信），调用方不必先强转。

    `last_run` **保持不变**：改间隔不该把「上次跑过」这件事抹掉，否则调完设置
    会被判成逾期、立刻又触发一轮全量刷新。
    """
    if not isinstance(enabled, bool):
        raise TypeError('enabled 必须是布尔值')
    if isinstance(interval_days, bool) or not isinstance(interval_days, int):
        raise TypeError('interval_days 必须是整数')
    if not 1 <= interval_days <= 365:
        raise ValueError('interval_days 必须是 1-365 的整数')
    if isinstance(hour, bool) or not isinstance(hour, int):
        raise TypeError('hour 必须是整数')
    if not 0 <= hour <= 23:
        raise ValueError('hour 必须是 0-23 的整点')
    plan = get_plan()
    plan.update({'enabled': enabled, 'interval_days': interval_days, 'hour': hour})
    db.set_setting(_PLAN_KEY, plan)
    return plan


def plan_is_due(plan: dict | None = None, now: int | None = None) -> bool:
    """是否到点该跑全量刷新。

    两条同时成立：①距上次执行已满 `interval_days` 天；②当前整点等于 `hour`。
    按整点对齐而不是精确到秒——巡检本就是一小时一跳，要求秒级对齐只会永远
    命中不了。

    从未跑过（`last_run=0`）时不算「逾期」，只等下一个配置整点：避免刚打开
    开关就立刻打一轮腾讯（用户可能只是想先配好、到点再跑）。
    """
    plan = get_plan() if plan is None else _normalise_plan(plan)
    if not plan['enabled']:
        return False
    now = int(time.time()) if now is None else now
    if time.localtime(now).tm_hour != plan['hour']:
        return False
    last = plan['last_run']
    if last <= 0:
        return True
    return now - last >= plan['interval_days'] * 86400


def plan_next_run(plan: dict | None = None, now: int | None = None) -> int | None:
    """下一次执行时刻（epoch 秒）；未启用返回 None。

    供界面显示「下次执行」——用户据此确认计划真的排上了，而不是只能信任开关。
    """
    plan = get_plan() if plan is None else _normalise_plan(plan)
    if not plan['enabled']:
        return None
    now = int(time.time()) if now is None else now
    last = plan['last_run']
    base = max(now, last + plan['interval_days'] * 86400) if last > 0 else now
    # 巡检并非一定在 00 分完成。间隔到期时仍落在计划小时内，就在该分钟可执行，
    # 不能把「03:20 已满五天」错误推迟到第六天的 03:00。
    if time.localtime(base).tm_hour == plan['hour']:
        return base
    day = datetime.date(*time.localtime(base)[:3])
    for i in range(400):
        cand = int(datetime.datetime.combine(
            day + datetime.timedelta(days=i),
            datetime.time(hour=plan['hour']),
        ).timestamp())
        if cand >= base:
            return cand
    return None


def mark_plan_ran(now: int | None = None) -> dict:
    """记录计划刚跑过（重置计时）。返回更新后的计划。"""
    plan = get_plan()
    plan['last_run'] = int(time.time()) if now is None else int(now)
    db.set_setting(_PLAN_KEY, plan)
    return plan


def _record_plan(stats: dict) -> None:
    """把计划执行结果落一条任务记录（kind=keepalive，与续期同类别，用户看得见）。"""
    _record(
        {'uid': '', 'nickname': 'token-refresh-plan', 'file': 'token-refresh-plan'},
        1 if stats.get('renewed') and not stats.get('failed') else 0,
        f"计划任务全量刷新：成功 {stats.get('renewed', 0)}，失败 {stats.get('failed', 0)}，"
        f"跳过 {stats.get('skipped', 0)}",
    )


def _realm_key(acct: dict | None, platform: str) -> str:
    """平台账号的版本口径（cn / global）。

    WorkBuddy 的日志表没有版本列（沿用 uid 映射），所以 platform 为空时返回
    空串。平台账号的 realm 有 `intl` / `global` 两种写法，统一收窄为 `global`；
    缺省按 `cn`（与各适配器的默认区一致），否则记录会在平台页的版本视图里消失。
    """
    if not platform:
        return ''
    realm = str((acct or {}).get('realm') or '').strip().lower()
    return 'global' if realm in ('intl', 'global') else 'cn'


def _note_failure(name: str, message: str, acct: dict | None = None,
                  platform: str = '') -> None:
    """记失败：日志与任务记录都写，但**限频**避免每小时刷屏。

    `acct` 是巡检拿到的真实账号行。落库必须用它，而不是把文件名写进 `uid`：
    任务记录页的版本筛选按 uid 查账号表，文件名永远查不到，这条失败记录会在
    「国内版 / 国际版」视图里被整段过滤掉（用户看不到账号为什么掉线）。
    """
    now = time.time()
    last = _last_fail_log.get(name, 0.0)
    if now - last < _LOG_THROTTLE_SECONDS:
        return
    _last_fail_log[name] = now
    logger.warning('token 续期失败: %s（%s）', name, message)
    record_acct = acct if isinstance(acct, dict) else {'uid': '', 'nickname': name, 'file': name}
    _record(record_acct, 0, f'token 自动续期失败：{message}', platform=platform)


# ── 平台账号（Trae）的 token 续期 ─────────────────────────────
#
# 与上面 WorkBuddy 那段**并行**：两边账号文件格式、刷新协议、失效判断都不同，
# 共用同一条巡检循环但互不影响——任何一边抛错都不该拖住另一边。
#
# Trae 的 accessToken 由 `ExchangeToken` 轮换续期（refreshToken 同时换新）。
# 这条链路适配器已经实现好了（`_ensure_token`：先看客户端是否已刷新、刷新后
# 写回客户端），这里只是把「快过期了」这个触发时机补上——否则账号只有在
# 被用到或手动点刷新时才续，长期闲置会一路走到过期。
#
# 不能做的事：不能在这里绕过适配器直接调 `client.exchange_token`。轮换是单向
# 的，写回客户端与原子落盘都由适配器负责，漏一步就会把用户的 IDE 登出。


def _platform_adapter(name: str):
    """平台注册表里的适配器；未注册（被裁掉的部署）返回 None。"""
    from .. import platforms

    try:
        return platforms.get(name)
    except Exception:  # noqa: BLE001 —— 平台层异常不该打死续期巡检
        return None


def _trae_adapter():
    return _platform_adapter('trae')


def _qoder_adapter():
    return _platform_adapter('qoder')


def _minimax_adapter():
    return _platform_adapter('minimax')


def _cline_adapter():
    return _platform_adapter('cline')


def _raccoon_adapter():
    return _platform_adapter('raccoon')


def _autoclaw_adapter():
    return _platform_adapter('autoclaw')


def _accio_adapter():
    return _platform_adapter('accio')


def _lobsterai_adapter():
    return _platform_adapter('lobsterai')


def _trae_expires_at(account: dict) -> int | None:
    """账号的 accessToken 到期时刻（epoch 秒）；解不出返回 None。"""
    from ..platforms.trae.client import parse_epoch

    return parse_epoch(account.get('expiredAt'))


async def refresh_trae_all(force: bool = False, now: int | None = None) -> dict:
    """巡检一遍 Trae 账号并按需续期。

    与 `refresh_all` 同口径：`force=False` 只处理进入续期窗口（剩余 < 3 天）
    的账号；`force=True` 无条件全刷（「令牌刷新计划」用）。

    返回 `{checked, renewed, failed, skipped}`，与 WorkBuddy 那份形状一致，
    便于调用方统一打日志。
    """
    stats = {'checked': 0, 'renewed': 0, 'failed': 0, 'skipped': 0}
    adapter = _trae_adapter()
    if adapter is None:
        return stats
    now_ts = int(time.time()) if now is None else int(now)
    for account in adapter.list_accounts():
        uid = str(account.get('uid') or '').strip()
        if not uid:
            continue
        expires = _trae_expires_at(account)
        if expires is None:
            # 解不出到期时间：不臆测。交给面板的「刷新」按钮，避免每小时
            # 对一批「不知道什么时候过期」的账号发起无效轮换。
            stats['skipped'] += 1
            continue
        if not force and expires - now_ts > _RENEW_BEFORE_SECONDS:
            continue
        if not account.get('has_refresh_token'):
            _note_failure(f'trae/{uid}', '缺少 refreshToken，无法自动续期（需重新登录或导入）',
                          account, platform='trae')
            stats['failed'] += 1
            continue
        stats['checked'] += 1
        try:
            # 适配器内部串行（按 uid 加锁）、失败退避、成功后原子落盘并回写客户端。
            await adapter.refresh_account(uid, force=True)
        except Exception as exc:  # noqa: BLE001
            _note_failure(f'trae/{uid}', err_text(exc), account, platform='trae')
            stats['failed'] += 1
            continue
        stats['renewed'] += 1
        _last_fail_log.pop(f'trae/{uid}', None)
        logger.info('Trae token 已续期: %s', uid)
        _record({'uid': uid, 'nickname': str(account.get('nickname') or ''),
                 'file': uid, 'realm': account.get('realm')}, 1,
                'token 自动续期成功（Trae）', platform='trae')
    return stats


def _parse_expiry(value: object) -> int | None:
    """ISO8601 / epoch（秒或毫秒）→ 秒级时间戳；解析不出返回 None。

    Qoder 的账号到期时间来自网关的 `expiresAt`（mapping 转成 UTC ISO 文本），
    形如 `2026-12-01T08:00:00+00:00`；也接受纯数字以防上游换回 epoch。
    """
    if value in (None, ''):
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = float(value)
        return int(seconds / 1000) if seconds > 1e11 else int(seconds)
    text = str(value).strip()
    if not text:
        return None
    iso = text[:-1] + '+00:00' if text.endswith('Z') else text
    try:
        parsed = datetime.datetime.fromisoformat(iso)
    except ValueError:
        try:
            seconds = float(text)
        except ValueError:
            return None
        return int(seconds / 1000) if seconds > 1e11 else int(seconds)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return int(parsed.timestamp())


async def refresh_qoder_all(force: bool = False, now: int | None = None) -> dict:
    """巡检一遍 Qoder 账号并按需续期。

    与 Trae 同口径，只有两点不同：

      · 阈值是 6 小时（`_QODER_RENEW_BEFORE_SECONDS`），因为它的令牌寿命短；
      · 账号到期时间来自内置网关的 `expiresAt`，mapping 已转成 ISO 文本。

    国区账号会用 `9999-12-31` 占位表示「永不过期」，解析出来是个极大的时间戳，
    自然落在窗口外——不需要特判。`force=True` 时仍然全刷（计划任务用）。
    """
    stats = {'checked': 0, 'renewed': 0, 'failed': 0, 'skipped': 0}
    adapter = _qoder_adapter()
    if adapter is None:
        return stats
    hint = getattr(adapter, 'has_accounts_hint', None)
    if hint is not None and not hint():
        # 没有 Qoder 账号：别为了巡检把内置网关拉起来（回环服务 + 后台线程）。
        return stats
    now_ts = int(time.time()) if now is None else int(now)
    for account in adapter.list_accounts():
        uid = str(account.get('uid') or '').strip()
        if not uid:
            continue
        # 冻结 / 停用的号不续期：它已退出调度，用户明确表示不用它。
        if account.get('disabled'):
            stats['skipped'] += 1
            continue
        expires = _parse_expiry(account.get('expiredAt'))
        if expires is None:
            # 解不出到期时间：不臆测（与 Trae 同口径，避免每小时打一批无效上游）。
            stats['skipped'] += 1
            continue
        if not force and expires - now_ts > _QODER_RENEW_BEFORE_SECONDS:
            continue
        if not account.get('has_refresh_token'):
            _note_failure(f'qoder/{uid}',
                          '缺少 refreshToken，无法自动续期（需重新登录或导入 PAT）',
                          account, platform='qoder')
            stats['failed'] += 1
            continue
        stats['checked'] += 1
        try:
            # 适配器转给内置网关：token 落盘与 COSY 会话失效重建都在网关里，
            # 绕开它直接打回环 HTTP 会漏掉这两步。它还会顺带强刷一次余额快照。
            await adapter.refresh_account(uid, force=True)
        except Exception as exc:  # noqa: BLE001
            _note_failure(f'qoder/{uid}', err_text(exc), account, platform='qoder')
            stats['failed'] += 1
            continue
        stats['renewed'] += 1
        _last_fail_log.pop(f'qoder/{uid}', None)
        logger.info('Qoder token 已续期: %s', uid)
        _record({'uid': uid, 'nickname': str(account.get('nickname') or ''),
                 'file': uid, 'realm': account.get('realm')}, 1,
                'token 自动续期成功（Qoder）', platform='qoder')
    return stats


async def refresh_minimax_all(force: bool = False, now: int | None = None) -> dict:
    """巡检一遍 MiniMax Code 账号并按需续期。

    判据与 Trae / Qoder 不同，看的是 **refresh token 的到期时间**
    （`refreshExpiredAt`），不是 access token 的 `expiredAt`：

      · access token 只有约 1 小时，适配器在每次使用前会按 2 分钟余量自己换，
        巡检不需要管它。拿它当判据会让**每个号每一轮**都落在窗口里，等于每小时
        轮换一遍一次性 refresh token——上游风控与「换发后没落盘」的丢链窗口
        都会被放大。
      · refresh token 才是会真正过期的那个（换发后旧的立即作废）。它的寿命是
        天级的，所以沿用 3 天的窗口。

    `refreshExpiredAt` 为空时（设备码登录拿不到这个字段，上游刷新响应通常也不回）
    非全量巡检一律跳过、不臆测：没有可靠的到期时间，按小时去轮换一次性 refresh
    token 只会白打上游。这类账号的主路径是「令牌刷新计划」（每 N 天 force 全刷
    一次，默认开启），所以 `force=True` **不要求**到期时间——计划的意义就是
    「不看剩多少天，定期换一遍」，缺了到期时间反而更需要它。
    """
    stats = {'checked': 0, 'renewed': 0, 'failed': 0, 'skipped': 0}
    adapter = _minimax_adapter()
    if adapter is None:
        return stats
    now_ts = int(time.time()) if now is None else int(now)
    for account in adapter.list_accounts():
        uid = str(account.get('uid') or '').strip()
        if not uid:
            continue
        # 停用 / 仅签到的号照样续期：仅签到的语义是「不参与对话」，签到与凭证
        # 必须保持活跃（与 WorkBuddy 的 manual_disabled 同一口径）。完全停用才跳过。
        if account.get('disabled'):
            stats['skipped'] += 1
            continue
        # 先判「有没有 refreshToken」再判到期时间：没有它无论剩多久都续不了，
        # 记成失败而不是跳过，否则用户只看到「跳过」却不知道号迟早会掉线。
        if not account.get('has_refresh_token'):
            _note_failure(f'minimax/{uid}',
                          '缺少 refreshToken，无法自动续期（需重新登录）',
                          account, platform='minimax')
            stats['failed'] += 1
            continue
        if not force:
            expires = _parse_expiry(account.get('refreshExpiredAt'))
            if expires is None:
                # 解不出 refresh token 的到期时间：不臆测，交给刷新计划与「刷新」按钮。
                stats['skipped'] += 1
                continue
            if expires - now_ts > _MINIMAX_RENEW_BEFORE_SECONDS:
                continue
        stats['checked'] += 1
        try:
            # refresh token 是一次性的：适配器按账号加锁、先落盘再使用，绕开它
            # 直接调 client.refresh_token 会在落盘前就把旧 token 作废。
            await adapter.refresh_account(uid, force=True)
        except Exception as exc:  # noqa: BLE001
            _note_failure(f'minimax/{uid}', err_text(exc), account, platform='minimax')
            stats['failed'] += 1
            continue
        stats['renewed'] += 1
        _last_fail_log.pop(f'minimax/{uid}', None)
        logger.info('MiniMax token 已续期: %s', uid)
        _record({'uid': uid, 'nickname': str(account.get('nickname') or ''),
                 'file': uid, 'realm': account.get('realm')}, 1,
                'token 自动续期成功（MiniMax Code）', platform='minimax')
    return stats


async def refresh_cline_all(force: bool = False, now: int | None = None) -> dict:
    """巡检一遍 Cline 账号并按需轮换 refresh token。

    Cline 的凭证有两层，判据与 MiniMax 同类但不完全一样：

      · access token 只有约 10 分钟，适配器在每次使用前按 2 分钟余量自己换，
        巡检不管它；
      · refresh token 是**一次性轮换**的，上游不给它的寿命（WorkOS 侧也不回），
        所以 `refreshExpiredAt` 基本永远是空的。

    没有可靠的到期时间就不臆测：`force=False` 时一律跳过，只由「令牌刷新计划」
    （默认每 5 天 `force=True`）定期换一遍。理由和 MiniMax 那段一样——按小时去
    轮换一次性 token，只会白白放大「上游已换发、本地还没落盘」的丢链窗口。
    """
    stats = {'checked': 0, 'renewed': 0, 'failed': 0, 'skipped': 0}
    adapter = _cline_adapter()
    if adapter is None:
        return stats
    now_ts = int(time.time()) if now is None else int(now)
    for account in adapter.list_accounts():
        uid = str(account.get('uid') or '').strip()
        if not uid:
            continue
        # 停用 / 仅签到的号照样续期：仅签到的语义是「不参与对话」，凭证必须
        # 保持活跃。完全停用才跳过。
        if account.get('disabled'):
            stats['skipped'] += 1
            continue
        if not account.get('has_refresh_token'):
            _note_failure(f'cline/{uid}',
                          '缺少 refreshToken，无法自动续期（需重新登录）',
                          account, platform='cline')
            stats['failed'] += 1
            continue
        if not force:
            expires = _parse_expiry(account.get('refreshExpiredAt'))
            if expires is None:
                # 解不出 refresh token 的到期时间：不臆测，交给刷新计划与「刷新」按钮。
                stats['skipped'] += 1
                continue
            # 还没进窗口的号不计数：它既不是跳过（有寿命可判）也不是失败，
            # 与 MiniMax 那段同一口径，否则任务页每天报一堆「跳过」。
            # 窗口也沿用同一条（两者判的都是 3 天寿命的一次性 refresh token）。
            if expires - now_ts > _MINIMAX_RENEW_BEFORE_SECONDS:
                continue
        stats['checked'] += 1
        try:
            # 适配器按账号加锁、先落盘再使用，绕开它直接调 client 会在落盘前
            # 就把旧 refresh token 作废。
            await adapter.refresh_account(uid, force=True)
        except Exception as exc:  # noqa: BLE001
            _note_failure(f'cline/{uid}', err_text(exc), account, platform='cline')
            stats['failed'] += 1
            continue
        stats['renewed'] += 1
        _last_fail_log.pop(f'cline/{uid}', None)
        logger.info('Cline token 已续期: %s', uid)
        _record({'uid': uid, 'nickname': str(account.get('nickname') or ''),
                 'file': uid, 'realm': account.get('realm')}, 1,
                'token 自动续期成功（Cline）', platform='cline')
    return stats


async def refresh_raccoon_all(force: bool = False, now: int | None = None) -> dict:
    """巡检一遍小浣熊账号并按需轮换 refresh token。

    access token 约 3 小时，由适配器的 `_token_for` 在每次使用前按 5 分钟余量
    自己换；巡检只看 **refresh token 的到期时间**（约 30 天），否则每小时都会
    落在 access 的窗口里，等于每小时轮换一遍一次性 refresh token。

    refresh token 是一次性轮换的：刷新成功必须由适配器先落盘再使用，所以这里
    只调用 `refresh_account`，不绕过它直接打 `/auth/v1/refresh`。
    """
    stats = {'checked': 0, 'renewed': 0, 'failed': 0, 'skipped': 0}
    adapter = _raccoon_adapter()
    if adapter is None:
        return stats
    now_ts = int(time.time()) if now is None else int(now)
    for account in adapter.list_accounts():
        uid = str(account.get('uid') or '').strip()
        if not uid:
            continue
        # 「仅签到」的号照常续期：它只是不参与对话，凭证必须保持活跃。
        if account.get('disabled'):
            stats['skipped'] += 1
            continue
        if not account.get('has_refresh_token'):
            # 只有手工粘贴的 access token：没法续期，也不算故障（到期后用户
            # 重新导入即可）。
            stats['skipped'] += 1
            continue
        if not force:
            expires = _parse_expiry(account.get('refreshExpiredAt'))
            if expires is None:
                # 解不出 refresh token 的寿命：不臆测，交给刷新计划与「刷新」按钮。
                stats['skipped'] += 1
                continue
            if expires - now_ts > _MINIMAX_RENEW_BEFORE_SECONDS:
                continue
        stats['checked'] += 1
        try:
            await adapter.refresh_account(uid, force=True)
        except Exception as exc:  # noqa: BLE001
            _note_failure(f'raccoon/{uid}', err_text(exc), account, platform='raccoon')
            stats['failed'] += 1
            continue
        stats['renewed'] += 1
        _last_fail_log.pop(f'raccoon/{uid}', None)
        logger.info('小浣熊 token 已续期: %s', uid)
        _record({'uid': uid, 'nickname': str(account.get('nickname') or ''),
                 'file': uid, 'realm': account.get('realm')}, 1,
                'token 自动续期成功（商汤小浣熊）', platform='raccoon')
    return stats


async def refresh_codearts_all(force: bool = False, now: int | None = None) -> dict:
    """巡检一遍 CodeArts 账号并按需轮换 STS 临时凭据。

    与其它平台不同，CodeArts 的「access token」是一组 **STS 临时 AK/SK +
    `security_token`**，寿命只有 1 小时。所以巡检看的是**这组凭据的到期时间**
    （`expiredAt`），而不是 refresh token 的寿命——后者只是凭据的来源，到期
    还有 30 天，按它判断等于永远不刷新，账号在一小时后集体掉线。

    `refresh_token` 是一次性轮换的：刷新成功必须由适配器**先落盘再使用**，
    所以这里只调用 `refresh_account`，不绕过它直接打 `/v1/oauth2/tokens`。

    余量用 `TOKEN_SKEW_SECONDS`（10 分钟）：与适配器 `_token_for` 的判据一致，
    否则巡检刚跳过、下一个请求又立刻触发一次刷新。
    """
    from ..platforms.codearts import constants as codearts_constants

    stats = {'checked': 0, 'renewed': 0, 'failed': 0, 'skipped': 0}
    adapter = _platform_adapter('codearts')
    if adapter is None:
        return stats
    now_ts = int(time.time()) if now is None else int(now)
    skew = int(codearts_constants.TOKEN_SKEW_SECONDS)
    for account in adapter.list_accounts():
        uid = str(account.get('uid') or '').strip()
        if not uid:
            continue
        # 「仅签到」的号照常续期：它只是不参与对话，凭据必须保持活跃。
        if account.get('disabled'):
            stats['skipped'] += 1
            continue
        if not account.get('has_refresh_token'):
            # 只有手工粘贴的 STS 凭据：没法续期，到期后重新导入即可。
            stats['skipped'] += 1
            continue
        if not force:
            expires = _parse_expiry(account.get('expiredAt'))
            if expires is None:
                # 解不出凭据寿命：不臆测，交给「刷新」按钮。
                stats['skipped'] += 1
                continue
            if expires - now_ts > skew:
                continue
        stats['checked'] += 1
        try:
            await adapter.refresh_account(uid, force=True)
        except Exception as exc:  # noqa: BLE001
            _note_failure(f'codearts/{uid}', err_text(exc), account, platform='codearts')
            stats['failed'] += 1
            continue
        stats['renewed'] += 1
        _last_fail_log.pop(f'codearts/{uid}', None)
        logger.info('CodeArts STS 凭据已续期: %s', uid)
        _record({'uid': uid, 'nickname': str(account.get('nickname') or ''),
                 'file': uid, 'realm': account.get('realm')}, 1,
                'token 自动续期成功（华为云 CodeArts 码道）', platform='codearts')
    return stats


async def refresh_autoclaw_all(force: bool = False, now: int | None = None) -> dict:
    """巡检一遍 AutoClaw 账号并按需轮换 refresh token。

    国内 / 国际两区共用同一份账号目录，`list_accounts()` 已经把两区都列出来，
    这里不按区域过滤：每区各自的 refresh 端点由适配器按账号里的 `realm` 选。

    access token 约 5 小时（上游不给 `expires_in` 时本仓库按 5 小时记），由
    `_token_for` 在每次使用前按 5 分钟余量自己换；巡检只看 **refresh token 的
    到期时间**，否则每几小时就会落在 access 的窗口里，等于反复轮换一次性
    refresh token（轮换是单向的，多刷一次就多一次丢链风险）。

    refresh token 是一次性轮换的：刷新成功必须由适配器先落盘再使用，所以这里
    只调用 `refresh_account`，不绕过它直接打 `/userapi/v1/refresh`。
    """
    stats = {'checked': 0, 'renewed': 0, 'failed': 0, 'skipped': 0}
    adapter = _autoclaw_adapter()
    if adapter is None:
        return stats
    now_ts = int(time.time()) if now is None else int(now)
    for account in adapter.list_accounts():
        uid = str(account.get('uid') or '').strip()
        if not uid:
            continue
        # 「仅签到」的号照常续期：它只是不参与对话，凭据必须保持活跃。
        if account.get('disabled'):
            stats['skipped'] += 1
            continue
        if not account.get('has_refresh_token'):
            # 只有手工粘贴的 access token：没法续期，也不算故障。
            stats['skipped'] += 1
            continue
        if not force:
            expires = _parse_expiry(account.get('refreshExpiredAt'))
            if expires is None:
                # 解不出 refresh token 的寿命：不臆测，交给「刷新」按钮。
                stats['skipped'] += 1
                continue
            if expires - now_ts > _MINIMAX_RENEW_BEFORE_SECONDS:
                continue
        stats['checked'] += 1
        try:
            await adapter.refresh_account(uid, force=True)
        except Exception as exc:  # noqa: BLE001
            _note_failure(f'autoclaw/{uid}', err_text(exc), account, platform='autoclaw')
            stats['failed'] += 1
            continue
        stats['renewed'] += 1
        _last_fail_log.pop(f'autoclaw/{uid}', None)
        logger.info('AutoClaw token 已续期: %s', uid)
        _record({'uid': uid, 'nickname': str(account.get('nickname') or ''),
                 'file': uid, 'realm': account.get('realm')}, 1,
                'token 自动续期成功（AutoClaw）', platform='autoclaw')
    return stats


async def refresh_accio_all(force: bool = False, now: int | None = None) -> dict:
    """巡检一遍 Accio 账号并按需续期 access token。

    国内 / 国际两区共用同一份账号目录，`list_accounts()` 已经把两区都列出来，
    这里不按区域过滤：网关与 token 两区通用。

    Accio 的 refresh token 没有单独寿命（上游只下发 access 的 `expiresAt`），
    所以只看 **access 的到期时间**：进入 2 小时窗口才续期。续期成功后由适配器
    **先落盘再使用**，这里只调用 `refresh_account`，不绕过它直接打端点。
    """
    stats = {'checked': 0, 'renewed': 0, 'failed': 0, 'skipped': 0}
    adapter = _accio_adapter()
    if adapter is None:
        return stats
    now_ts = int(time.time()) if now is None else int(now)
    for account in adapter.list_accounts():
        uid = str(account.get('uid') or '').strip()
        if not uid:
            continue
        if account.get('disabled'):
            stats['skipped'] += 1
            continue
        if not account.get('has_refresh_token'):
            # 只有手工粘贴的 access token：没法续期，也不算故障。
            stats['skipped'] += 1
            continue
        if not force:
            expires = _parse_expiry(account.get('expiredAt'))
            if expires is None:
                # 解不出 access 的寿命：不臆测，交给「刷新」按钮。
                stats['skipped'] += 1
                continue
            if expires - now_ts > _ACCIO_RENEW_BEFORE_SECONDS:
                continue
        stats['checked'] += 1
        try:
            await adapter.refresh_account(uid, force=True)
        except Exception as exc:  # noqa: BLE001
            _note_failure(f'accio/{uid}', err_text(exc), account, platform='accio')
            stats['failed'] += 1
            continue
        stats['renewed'] += 1
        _last_fail_log.pop(f'accio/{uid}', None)
        logger.info('Accio token 已续期: %s', uid)
        _record({'uid': uid, 'nickname': str(account.get('nickname') or ''),
                 'file': uid, 'realm': account.get('realm')}, 1,
                'token 自动续期成功（Accio）', platform='accio')
    return stats


async def refresh_lobsterai_all(force: bool = False, now: int | None = None) -> dict:
    """巡检一遍 LobsterAI 账号并按需续期 access token。

    LobsterAI 的 accessToken 是分钟级到小时级的 JWT，由 `/api/auth/refresh`
    续期（返回新的 access，refresh 可能轮换、缺省沿用旧值）。巡检只看 access
    的到期时间：进入 2 小时窗口才刷，避免把还很久的令牌反复轮换。

    没有 refreshToken 的账号（面板只贴了 access）跳过，不记失败：到期后重新
    导入 / 走网页登录即可；与 Accio 同一口径。
    """
    stats = {'checked': 0, 'renewed': 0, 'failed': 0, 'skipped': 0}
    adapter = _lobsterai_adapter()
    if adapter is None:
        return stats
    now_ts = int(time.time()) if now is None else int(now)
    for account in adapter.list_accounts():
        uid = str(account.get('uid') or '').strip()
        if not uid:
            continue
        if account.get('disabled'):
            stats['skipped'] += 1
            continue
        if not account.get('has_refresh_token'):
            stats['skipped'] += 1
            continue
        if not force:
            expires = _parse_expiry(account.get('access_expires_at')
                                    or account.get('expiredAt'))
            if expires is None:
                stats['skipped'] += 1
                continue
            if expires - now_ts > _LOBSTERAI_RENEW_BEFORE_SECONDS:
                continue
        stats['checked'] += 1
        try:
            await adapter.refresh_account(uid, force=True)
        except Exception as exc:  # noqa: BLE001
            _note_failure(f'lobsterai/{uid}', err_text(exc), account,
                          platform='lobsterai')
            stats['failed'] += 1
            continue
        stats['renewed'] += 1
        _last_fail_log.pop(f'lobsterai/{uid}', None)
        logger.info('LobsterAI token 已续期: %s', uid)
        _record({'uid': uid, 'nickname': str(account.get('nickname') or ''),
                 'file': uid, 'realm': account.get('realm')}, 1,
                'token 自动续期成功（LobsterAI）', platform='lobsterai')
    return stats


#: 平台账号的续期入口：`(平台名, 日志标签, 巡检函数)`。新增平台只加一行——
#: 巡检循环、计划任务与「立即执行一次」都从这里遍历，避免三处各写一份清单。
_PLATFORM_RENEWERS = (
    ('trae', 'Trae', refresh_trae_all),
    ('qoder', 'Qoder', refresh_qoder_all),
    ('minimax', 'MiniMax Code', refresh_minimax_all),
    ('cline', 'Cline', refresh_cline_all),
    ('raccoon', '商汤小浣熊', refresh_raccoon_all),
    ('codearts', '华为云 CodeArts 码道', refresh_codearts_all),
    ('autoclaw', 'AutoClaw', refresh_autoclaw_all),
    ('accio', 'Accio', refresh_accio_all),
    ('lobsterai', 'LobsterAI', refresh_lobsterai_all),
)

_PLATFORM_RENEWER_MAP = {name: runner for name, _label, runner in _PLATFORM_RENEWERS}


def supports_platform(name: str) -> bool:
    """该平台是否接入令牌续期（前端据此决定任务页是否显示续期卡片）。"""
    return str(name or '').strip().lower() in _PLATFORM_RENEWER_MAP


async def refresh_platform(name: str, force: bool = True,
                           now: int | None = None) -> dict | None:
    """只刷新一个平台的全部账号（平台任务页的「立即刷新」）。

    返回统计；平台没有续期能力时返回 None，让路由层回 400——不要把「没这个
    功能」伪装成「刷了 0 个」。
    """
    runner = _PLATFORM_RENEWER_MAP.get(str(name or '').strip().lower())
    if runner is None:
        return None
    return await runner(force=force, now=now)


async def refresh_all_platforms(force: bool = False, now: int | None = None) -> dict:
    """**全部来源**的全量刷新：WorkBuddy + 平台账号（Trae / Qoder / MiniMax Code / Cline）。

    「立即执行一次」用它，而不是只调 `refresh_all`：用户按下的是「把所有令牌
    刷一遍」，只刷 WorkBuddy 会让他以为计划对平台账号没生效（计划里的自动执行
    本来就是各段都跑，手动入口不该更弱）。

    每段各自兜底：一段抛错不让其他段整轮不跑——与巡检循环同一原则。
    返回合并后的统计，并带 `platforms` 明细，界面能说明这一轮到底刷了什么。
    """
    stats = await refresh_all(force=force, now=now)
    platform_stats: dict[str, dict] = {}
    for name, _label, runner in _PLATFORM_RENEWERS:
        try:
            platform_stats[name] = await runner(force=force, now=now)
        except Exception as exc:  # noqa: BLE001 —— 平台段异常不该吞掉 WorkBuddy 的结果
            logger.warning('%s 全量刷新异常: %s', name, exc)
            platform_stats[name] = {'checked': 0, 'renewed': 0,
                                    'failed': 0, 'skipped': 0}
    merged = dict(stats)
    for key in ('checked', 'renewed', 'failed', 'skipped'):
        merged[key] = int(stats.get(key, 0)) + sum(
            int(part.get(key, 0)) for part in platform_stats.values())
    merged['platforms'] = platform_stats
    return merged


def _record(acct: dict, credits: float, message: str, platform: str = '') -> None:
    """落一条任务日志（复用「令牌保活」这一类，用户能在任务页看到）。

    为什么单独记一条而不是只打日志：用户排查「为什么这个号掉线了」时看的是
    任务记录页，不是容器日志（容器日志重建即丢）。续期是账号存活的关键动作，
    必须留痕。

    `platform` 是平台归属：平台任务页按它取数，空串 = WorkBuddy（上游采集行
    与 WorkBuddy 续期共用一组视图）。`realm` 同步落库，让分版本的平台能把
    Trae 国际版 / 国内版的续期记录分开显示。
    """
    scope = str(platform or '').strip().lower()
    try:
        uid = str(acct.get('uid') or '') or str(acct.get('file') or '')
        db.add_task_logs([{
            'ts': int(time.time()),
            'uid': uid,
            'kind': 'keepalive',
            'level': 'credit' if credits else 'warn',
            'credits': credits,
            'message': message,
            'platform': scope,
            'realm': _realm_key(acct, scope),
            # 同一账号同一秒内重复写会被去重；续期事件天然低频，加时间戳即可
            'dedup_key': f'renew:{scope}:{uid}:{int(time.time())}',
        }])
    except Exception as exc:  # noqa: BLE001
        logger.warning('写续期任务日志失败: %s', exc)


async def _loop() -> None:
    """定时巡检（首轮延迟一点，避免与启动期的其他初始化抢资源）。"""
    await asyncio.sleep(30)
    while True:
        due = False
        next_run = None
        try:
            plan = get_plan()
            due = plan_is_due(plan)
            if not due:
                next_run = plan_next_run(plan)
        except Exception as exc:  # noqa: BLE001
            logger.warning('读取令牌刷新计划失败，继续按有效期巡检: %s', exc)
        if due:
            # 全量刷新已经包含临期账号与平台账号。同一轮再单独巡检会把这些账号
            # 刷新两次——多一次一次性 refresh token 轮换，只增加丢链风险。
            try:
                logger.info('令牌刷新计划触发（每 %d 天，%02d 点档）',
                            plan['interval_days'], plan['hour'])
                with taskpacing.scheduled_execution():
                    pstats = await refresh_all(force=True)
                    # 平台账号也吃这份「每 N 天全量刷一次」的排程：用户设的是
                    # 「把所有令牌刷一遍」，只刷 WorkBuddy 会让他以为计划没生效。
                    for _name, label, runner in _PLATFORM_RENEWERS:
                        try:
                            s = await runner(force=True)
                            if any(s[k] for k in ('renewed', 'failed')):
                                logger.info('令牌刷新计划（%s）：%s', label, s)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:  # noqa: BLE001
                            logger.warning('令牌刷新计划（%s）异常：%s', label, exc)
                mark_plan_ran()
                _record_plan(pstats)
                logger.info('令牌刷新计划完成：%s', pstats)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning('令牌刷新计划异常: %s', exc)
        else:
            try:
                with taskpacing.scheduled_execution():
                    stats = await renew_once()
                if any(stats[k] for k in ('renewed', 'failed')):
                    logger.info('token 续期巡检：%s', stats)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning('token 续期巡检异常: %s', exc)
            # 平台账号（Trae / Qoder / MiniMax Code / Cline）各单独一段：账号目录与刷新协议
            # 都与 WorkBuddy 不同，一段抛错不该让其他段整小时都跑不到。
            for _name, label, runner in _PLATFORM_RENEWERS:
                try:
                    pstats = await runner()
                    if any(pstats[k] for k in ('renewed', 'failed')):
                        logger.info('%s token 续期巡检：%s', label, pstats)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    logger.warning('%s token 续期巡检异常: %s', label, exc)
        delay = _CHECK_INTERVAL_SECONDS
        if next_run is not None:
            delay = min(delay, max(1, next_run - int(time.time())))
        await asyncio.sleep(delay)


def start_scheduler() -> bool:
    """启动续期巡检（幂等）。无事件循环时返回 False（如 CLI 场景）。"""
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
