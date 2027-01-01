"""Trae 平台适配器：把协议层与存储层组装成平台能力。

这里负责「策略」而非「协议」：

  · 选哪个账号（按模型所属区域 + 最近最少使用）；
  · 过期先刷新、刷新串行且失败退避；
  · 模型目录的缓存与兜底；
  · 流式 / 非流式两条出口的最后一步。

模型对外按区域加前缀：`traecn/<模型>`（国内版）/ `traecom/<模型>`（国际版）；
旧式 `trae/<模型>` 继续兼容，但只按目录 / 密钥推断区域。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
import time
from typing import Any, Callable, NamedTuple

from ... import config, db
from ...services.session_affinity import SessionAffinity, affinity_key
from .. import settings as runtime_settings
from ..base import ChatContext, PlatformAdapter, PlatformChat, PlatformError
from ..creditcooling import quota_cooling_reason
from ..limiter import AccountLimiter
from . import (agent_v3, catalog, chat as chatmod, client, desktop,
               deviceproof, enterprise, rates, store)
from .constants import DEFAULT_REALM, REALMS, normalize_realm

logger = logging.getLogger(__name__)

SETTING_MODELS = 'platforms.trae.models'
SETTING_MODELS_ATTEMPT = 'platforms.trae.models_attempt'
# 历史用量版本归属的一次性回填标记（见 backfill_realm_stats）。
SETTING_REALM_BACKFILL = 'platforms.trae.realm_backfill_done'
# 目录缓存 / 刷新退避 / 积分查询的节奏都在「平台配置」里可调，见
# `platforms/settings.py` 的 catalog_* 与 credits_*（默认值等于这里原先的常量）。


class _CreditMeter(NamedTuple):
    """一次请求的计量凭据。

    `session_id` 非空表示走了「明细模式」：请求里带这个会话号，结束后按它去
    用量明细里取这一条的实扣积分（并发安全，请求前零开销）。
    `token` / `before` 只属于「增量模式」：账号级锁 + 请求前的累计基线。
    """

    token: object | None
    before: float | None
    session_id: str | None
    started: int



def _pick(raw: dict, *keys: str) -> str:
    for key in keys:
        value = raw.get(key)
        if value not in (None, ''):
            return str(value)
    return ''


def _run_sync(coro):
    """同步导入路径里跑一次异步协议调用（路由器已在线程池里调用导入）。

    若当前线程本来就有事件循环（例如测试里直接同步调用），换一条线程跑，
    避免 `asyncio.run() cannot be called from a running event loop`。
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    import threading  # noqa: PLC0415 —— 只有极少数同步导入路径会走到这里
    box: dict[str, object] = {}

    def runner() -> None:
        try:
            box['value'] = asyncio.run(coro)
        except BaseException as exc:  # noqa: BLE001 —— 原样抛回调用线程
            box['error'] = exc

    worker = threading.Thread(target=runner, name='trae-cookie-probe',
                              daemon=True)
    worker.start()
    worker.join()
    if 'error' in box:
        raise box['error']  # type: ignore[misc]
    return box.get('value')


def _cookie_profile(payload: object) -> dict[str, str]:
    """从 `GetUserInfo` 响应提取 Cookie 账号需要的身份字段（兼容锚点层级）。"""
    root = payload if isinstance(payload, dict) else {}
    if isinstance(root.get('Result'), dict):
        root = root['Result']
    elif isinstance(root.get('Data'), dict) and isinstance(
            root['Data'].get('UserInfo'), dict):
        root = root['Data']['UserInfo']
    fusion = root.get('UIDFusionInfo') if isinstance(
        root.get('UIDFusionInfo'), dict) else (
        root.get('uidFusionInfo') if isinstance(root.get('uidFusionInfo'), dict)
        else {})
    business_uid = str(
        fusion.get('BusinessUID') or fusion.get('businessUid')
        or fusion.get('NewUID') or fusion.get('newUid') or root.get('UserID')
        or root.get('userId') or '').strip()
    old_uid = str(fusion.get('OldUID') or fusion.get('oldUid') or '').strip()
    return {
        'uid': str(root.get('UserID') or root.get('userId') or '').strip(),
        'business_uid': business_uid,
        'old_uid': old_uid,
        'nickname': str(root.get('ScreenName') or root.get('username')
                        or root.get('name') or '').strip(),
        'email': str(root.get('NonPlainTextEmail') or root.get('email')
                     or '').strip(),
    }


def _num(value: object) -> float:
    """上游金额字段可能是字符串 / None / 浮点；非数字一律当 0。"""
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def _account_weight(account: dict) -> float:
    """选号用的权重：缺省 / 非法 / <=0 → 默认 1，合法值钳到 0.1–100。

    钳制放在选号时而不是读文件时：界面要回显文件里的真实值（与 WorkBuddy
    的 `_weight_of` 同一原则），而调度只认一个安全区间。
    """
    value = _num(account.get('weight'))
    if value <= 0:
        return 1.0
    return min(store.WEIGHT_MAX, max(store.WEIGHT_MIN, value))


def _noop() -> None:
    """未占位时的空释放动作（`_ensure_token` 失败等路径复用同一段收尾）。"""


def _key_scope(ctx: ChatContext | None) -> str:
    """API key 维度的会话隔离标识（用于 SOLO session_id 的 scope）。"""
    key = ctx.key if ctx is not None else None
    if not isinstance(key, dict):
        return ''
    value = key.get('id')
    if value in (None, ''):
        return ''
    return str(value)


def _lease_releaser(limiter: AccountLimiter, lease) -> Callable[[], None]:
    """把一个已占到的名额包成**只释放一次**的闭包。

    流式请求会把它挂到 `PlatformChat.closer` 上；失败换号时则立刻调用。
    两处都可能走到，所以必须幂等。
    """
    released = False

    def release() -> None:
        nonlocal released
        if released:
            return
        released = True
        limiter.release(lease)

    return release


def _is_model_unknown(exc: PlatformError) -> bool:
    """是不是「这条通道不认识这个模型」（`[4023] model is unknown`）。

    这个错误决定**换通道**而不是换账号：模型本身存在，只是走错了门
    （老模型在 IDE 数据面、新模型在 Agent 通道）。认错了会把一个本来能用的
    模型报成不可用，所以三个来源都看：payload 的 code、payload 的正文、
    以及异常消息本身。

    注意与「上游没把这模型登记成预置配置」（`4023 model config not found`）
    区分：后者换通道没用，得走自定义模型形态（见 `agent_v3.is_model_config_missing`）。
    """
    if _is_model_config_missing(exc):
        return False
    payload = exc.payload
    if isinstance(payload, dict):
        code = payload.get('code')
        try:
            if int(code) == 4023:  # type: ignore[arg-type]
                return True
        except (TypeError, ValueError):
            pass
        text = ' '.join(str(payload.get(key) or '')
                        for key in ('message', 'Message', 'msg'))
        if '4023' in text or 'model is unknown' in text.lower():
            return True
    text = f'{exc.message}\n{exc.payload if isinstance(exc.payload, str) else ""}'
    return '4023' in text or 'model is unknown' in text.lower()


def _is_model_config_missing(exc: PlatformError) -> bool:
    """上游回「没这模型的预置配置」（4023 model config not found）。"""
    payload = exc.payload if isinstance(exc.payload, dict) else None
    if payload is not None and agent_v3.is_model_config_missing(payload):
        return True
    if agent_v3.is_model_config_missing(
            {'code': exc.code, 'message': exc.message}):
        return True
    text = str(exc.message or '').lower()
    return ('model config not found' in text
            or 'unavailable for current mode' in text)


# 风控命中（4015/4019）是设备 / 出口维度，不是账号故障。只冻结命中的那个号，
# 并终止本次请求：继续换号会让下一个号得到同样的答案，还会把整池逐个冷却。
RISK_COOLDOWN_SECONDS = 30 * 60
# 积分耗尽（4008）只冻命中账号、不换号；签到到账或到期后可立即恢复。
QUOTA_COOLDOWN_SECONDS = 60 * 60


def _is_risk_control(exc: PlatformError) -> bool:
    """是不是上游显式风控（4015/4019）—— 命中后必须停止整池轮换。"""
    if str(exc.code or '').strip() in ('risk_control', *chatmod.RISK_CODES):
        return True
    return chatmod.is_risk_error({'code': exc.code, 'message': exc.message})


def _is_quota_terminal(exc: PlatformError) -> bool:
    """4008 额度用尽是终止错误：标记账号积分冷却，不换号。"""
    if str(exc.code or '').strip() == 'quota_exceeded':
        return True
    return chatmod.is_quota_error({'code': exc.code, 'message': exc.message})


def _is_access_rejected(exc: PlatformError) -> bool:
    """4011 显式准入拒绝（access_rejected [U002]）：停止重试/换号/冷却。"""
    if str(exc.code or '').strip() == 'access_rejected':
        return True
    return chatmod.is_access_rejected_error(
        {'code': exc.code, 'message': exc.message})


def _is_endpoint_limited(exc: PlatformError) -> bool:
    """4011 端点级限流：整条通路对调用方限流，不是账号的问题。

    命中后必须终止整次请求且**不冷却、不换号**：同池零消耗的冷号也会被拒，
    换号只会让同一份拒绝在多个号上各撞一次，还会把整池推进冷却
    （raccoon/coding2api a643cdbffd，issue #205）。
    """
    if str(exc.code or '').strip() in ('endpoint_rate_limited',
                                       chatmod.ENDPOINT_CODE):
        return True
    return chatmod.is_endpoint_error({'code': exc.code, 'message': exc.message})


def _credit_expiries(ent_usage: object, *, now: float | None = None) -> list[dict]:
    """把权益包拆成 `[{amount, expire_at, label}]`，按到期时间升序。

    积分是**分批过期**的（实测：4000 的新用户包到 11-30，500 的每月登录包
    到下月初），`usage_summary` 只给合计。只显示一个总额会让用户以为全部
    积分同时作废，所以逐包给出金额与到期时刻。

    `amount` 是这一包的**剩余**，不是额度上限：
      · 额度在上游是 `quota.credits_limit`（总量），已用在
        `usage.credits_amount`（与 `client.fetch_consumed` 同口径，累计消耗）；
      · **已用满（剩余 <= 0）或到期时刻已过**的包不进列表 —— 它们已经不可用，
        列出来会让「逐包合计」大于余额，用户按明细去花就会对不上账；
      · 取不到额度 / 到期时刻的包也跳过（宁可不显示，也不给一个假到期日）。
    """
    if not isinstance(ent_usage, dict):
        return []
    packs = ent_usage.get('user_entitlement_pack_list')
    if not isinstance(packs, list):
        return []
    cutoff = time.time() if now is None else float(now)
    out: list[dict] = []
    for pack in packs:
        if not isinstance(pack, dict):
            continue
        base = pack.get('entitlement_base_info')
        base = base if isinstance(base, dict) else {}
        quota = pack.get('quota')
        if not isinstance(quota, dict):
            quota = base.get('quota') if isinstance(base.get('quota'), dict) else {}
        limit = _num(quota.get('credits_limit'))
        if limit <= 0:
            continue
        usage = pack.get('usage')
        usage = usage if isinstance(usage, dict) else {}
        used = _num(usage.get('credits_amount'))
        if used <= 0:
            # 少数响应只给「已消耗」的另一种字段名；取不到就按 0 处理，
            # 与改动前一致（那时根本不扣减）。
            used = _num(usage.get('consumed_amount'))
        amount = max(0.0, limit - used)
        if amount <= 0:
            continue
        expire = (_num(pack.get('expire_time'))
                  or _num(base.get('end_time'))
                  or _num(pack.get('yearly_expire_time')))
        if expire <= 0 or expire <= cutoff:
            continue
        extra = base.get('package_extra')
        extra = extra if isinstance(extra, dict) else {}
        out.append({
            'amount': int(amount) if amount.is_integer() else round(amount, 2),
            'expire_at': int(expire),
            'label': str(pack.get('display_desc')
                         or extra.get('package_name') or ''),
        })
    out.sort(key=lambda item: item['expire_at'])
    return out


def _dollar_usage(payload: object, *, now: float | None = None) -> dict | None:
    """把国际版 `user_current_entitlement_list` 的权益包读成美元额度。

    实测（2026-11-01，Free plan）：
      · 额度在 `entitlement_base_info.quota.basic_usage_limit`（美元），
        `bonus_usage_limit` 另算；
      · 已用在 `usage.basic_usage_amount` / `bonus_usage_amount`（美元）；
      · 到期时间 `entitlement_base_info.end_time`（epoch 秒）。

    **多包一起算**：以前只取第一个包，界面于是只看到一个到期日；现在把每个
    包的剩余 / 到期都列出来，并丢掉已用满或已过期的包（理由同
    `_credit_expiries`）。没有权益包时返回 None——调用方据此区分「取不到」
    和「额度为 0」。
    """
    packs = payload.get('user_entitlement_pack_list') \
        if isinstance(payload, dict) else None
    if not isinstance(packs, list):
        return None
    cutoff = time.time() if now is None else float(now)
    limit = used = 0.0
    found = False
    end_at: int | None = None
    label = ''
    expires: list[dict] = []
    for pack in packs:
        if not isinstance(pack, dict):
            continue
        base = pack.get('entitlement_base_info')
        base = base if isinstance(base, dict) else {}
        quota = base.get('quota')
        if not isinstance(quota, dict):
            quota = pack.get('quota')
        if not isinstance(quota, dict):
            continue
        found = True
        usage = pack.get('usage')
        usage = usage if isinstance(usage, dict) else {}
        pack_limit = _num(quota.get('basic_usage_limit')) \
            + _num(quota.get('bonus_usage_limit'))
        pack_used = _num(usage.get('basic_usage_amount')) \
            + _num(usage.get('bonus_usage_amount'))
        end = _num(base.get('end_time')) or _num(pack.get('expire_time'))
        # 已过期的包**整包**不算：它没用完的额度已经作废，再把它的 limit
        # 加进总额会让「余额」比实际可花的钱多。没有到期时刻的包照常计入
        # （上游没给，不能自行判断过期）。
        if end > 0 and end <= cutoff:
            continue
        pack_label = str(pack.get('display_desc')
                         or base.get('product_name') or '')
        limit += pack_limit
        used += pack_used
        if not label:
            label = pack_label
        if end > 0 and (end_at is None or end < end_at):
            end_at = int(end)
        remain = max(0.0, pack_limit - pack_used)
        if remain > 0 and end > 0:
            expires.append({
                'amount': round(remain, 2),
                'expire_at': int(end),
                'label': pack_label,
            })
    if not found:
        return None
    expires.sort(key=lambda item: item['expire_at'])
    return {
        'limit': round(limit, 4),
        'used': round(used, 4),
        'end_at': end_at,
        'label': label,
        'expires': expires,
    }


def _normalize_realm_value(value: object) -> str:
    text = str(value or '').strip().lower()
    if text in ('intl', 'international', 'global', 'us', '海外', '国际'):
        return 'intl'
    if text in ('cn', 'china', 'domestic', '国内'):
        return 'cn'
    return DEFAULT_REALM


def _db_realm(realm: object) -> str:
    """Trae 的版本口径（cn / intl）→ 统计口径（cn / global）。

    两个模块故意用了不同的词：Trae 协议里叫 `intl`，而库里（以及 WorkBuddy）
    一直叫 `global`。转换只放在这一处，避免各处各自拼字符串。兼容 `global`
    / `us` 等别名（账号文件是用户可编辑的）。
    """
    return 'global' if _normalize_realm_value(realm) == 'intl' else 'cn'



class TraeAdapter(PlatformAdapter):
    name = 'trae'
    label = 'Trae'
    supports_checkin = True
    supports_web_login = True
    # 国内版接受整段 Coze / TRAE 网页 Cookie（`{"cookie": "..."}` 或直接粘贴
    # 整段 Cookie）：它和 Trae IDE JWT 是同一 ByteDance 账号的两种凭据，共用
    # 同一积分池；带了 Cookie 就不再需要 refreshToken 轮换。
    supports_cookie_import = True
    # 账号按 realm（cn / intl）分池，前端据此显示版本切换并按版本过滤。
    realm_aware = True
    # 导入弹窗的「打开官网」按钮：国内 / 国际两站域名不同。
    homepage = 'https://www.trae.cn'
    homepage_intl = 'https://www.trae.ai'

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}
        self._failures: dict[str, tuple[int, float]] = {}
        self._last_used: dict[str, float] = {}
        # uid -> (过期时间, 积分结果)。签到 / 导入 / 删除会主动清掉对应项。
        self._credits: dict[str, tuple[float, dict]] = {}
        # 模型 -> 实际可用的通道（chat / solo）。4023 换通道成功后写入，
        # 后续同模型请求不再先撞一次失败。
        self._routes: dict[str, str] = {}
        # 单账号并发闸门：每个账号各自一个在途上限，配置见 settings
        # `platforms.trae.max_in_flight`（0 = 不限）。流式请求会占到流结束才释放。
        self._limiter = AccountLimiter(self.name)
        # 账号权重的 SWRR 游标（uid -> current）。只在选号时原地推进被选中的
        # 那一个，重启后从头开始，不需要持久化。
        self._swrr: dict[str, float] = {}
        # 正在「前后夹一次权益接口」的账号（uid -> 1）。并发在途时增量无法归属，
        # 后来的请求直接跳过计量，见 _meter_start。
        self._metering: dict[str, int] = {}
        # 会话粘性：会话键 → 账号 uid。上游 prompt cache 按账号隔离，同一段对话
        # 在多账号间轮换会让前缀缓存全部作废（见 services/session_affinity）。
        self._affinity = SessionAffinity()
        # 账号级 agent-v3 优先窗口（uid -> 最近一次 agent-v3 成功的时刻）。
        # `llm_utils_chat` 返回 4011 后用 agent task 兜底成功，接下来一小时该号
        # 直接先走 agent-v3，避免每次请求都先撞一次 4011（参考 magpie 0.2.83）。
        # 3.4.46 起 CN 对 llm_utils_chat 整条通路准入拒绝（4011
        # access_rejected [U002]），而官方客户端本身走 create_agent_task；
        # 已验证可用的账号默认就以 agent-v3 为首选，不再逐请求白撞 4011。
        self._v3_hold: dict[str, float] = {}
        # 首次 agent-v3 也失败时短暂退避（uid -> 时间戳），避免每个请求都
        # 把 solo 和 agent-v3 两条路各打一次。
        self._v3_blocked: dict[str, float] = {}
        # 模型 -> provider。上游没有把这模型登记成预置配置（4023
        # `model config not found`）时，改走「自定义模型」形态
        # （is_custom_model + provider）成功后写入，后续同模型直接走这条。
        self._custom_providers: dict[str, str] = {}

    # ── 内部工具 ──────────────────────────────────────────
    def _lock(self, account_id: str) -> asyncio.Lock:
        lock = self._locks.get(account_id)
        if lock is None:
            lock = self._locks[account_id] = asyncio.Lock()
        return lock

    def _require(self, account_id: object) -> dict:
        account = store.read_account(account_id)
        if not account:
            raise PlatformError('账号不存在', status=404, code='account_not_found')
        return account

    def _backoff_remaining(self, uid: str) -> float:
        entry = self._failures.get(uid)
        if not entry:
            return 0.0
        return max(0.0, entry[1] - time.time())

    def _note_failure(self, uid: str) -> None:
        count = (self._failures.get(uid) or (0, 0.0))[0] + 1
        base = runtime_settings.catalog_backoff_base(self.name)
        ceiling = runtime_settings.catalog_backoff_max(self.name)
        delay = min(ceiling, base * (2 ** min(count - 1, 6)))
        self._failures[uid] = (count, time.time() + delay)

    def _clear_failure(self, uid: str) -> None:
        self._failures.pop(uid, None)

    async def _ensure_token(self, account: dict, *, force: bool = False) -> dict:
        """确保 access token 可用；需要时刷新并落盘。

        两个与客户端共存的细节：

          · **刷新前**先看客户端是不是已经刷新过（`desktop.fresher`）。用户开着
            IDE 时，它会在我们之前轮换 refreshToken，我们手里的那份已经作废；
            直接拿去换只会拿到 401，还会顺手把账号打进退避。
          · **刷新后**把新凭据写回客户端（`desktop.sync`）。轮换是单向的：
            不写回，用户下次打开 IDE 就会被登出。
        """
        if client.uses_cookie_auth(account):
            # 共享 Coze Cookie 的账号没有 refreshToken：鉴权完全靠 Cookie，
            # 不需要（也不应该）去调 ExchangeToken 刷新。
            return account
        uid = str(account.get('uid') or '')
        if not force and not store.expired(account):
            return account
        if not force:
            remaining = self._backoff_remaining(uid)
            if remaining > 0:
                raise PlatformError(
                    f'令牌刷新失败冷却中（约 {int(remaining)} 秒后可重试）',
                    status=429, code='refresh_backoff', retry_after=int(remaining))
        async with self._lock(uid):
            # 等锁期间别的请求可能已经刷好了
            fresh_read = store.read_account(uid) or account
            if not force and not store.expired(fresh_read):
                return fresh_read

            adopted = desktop.fresher(fresh_read)
            if adopted:
                fresh_read = store.save_account({**fresh_read, **adopted})
                if not store.expired(fresh_read):
                    return fresh_read

            try:
                fresh = await client.exchange_token(fresh_read)
            except PlatformError as exc:
                # 客户端可能刚好在我们重试之前完成了轮换
                adopted = desktop.fresher(fresh_read)
                if adopted:
                    saved = store.save_account({**fresh_read, **adopted})
                    if not store.expired(saved):
                        self._clear_failure(uid)
                        return saved
                self._note_failure(uid)
                raise
            except Exception as exc:  # noqa: BLE001 —— 网络类异常也要退避
                self._note_failure(uid)
                raise PlatformError(f'刷新令牌失败：{exc}', status=502,
                                    code='refresh_failed') from exc
            self._clear_failure(uid)
            # 刷新结果里的空串 / None 不能覆盖账号上已有的设备绑定材料：
            # 绑定失败回退旧路径时 `deviceBindError` 等字段并非每次都有。
            fresh_clean = {k: v for k, v in fresh.items()
                           if v is not None and v != ''}
            saved = store.save_account({**fresh_read, **fresh_clean})
            if saved.get('desktopPath') and runtime_settings.desktop_sync(self.name):
                desktop.sync(saved)
            return saved

    # ── 账号 ──────────────────────────────────────────────
    def list_accounts(self) -> list[dict]:
        return [store.public_account(a) for a in store.list_accounts()]

    def export_accounts(self) -> list[dict]:
        """导出含明文凭据的账号，仅供管理员导出接口调用。"""
        return store.list_accounts()

    def import_account(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise PlatformError('账号必须是 JSON 对象', status=400, code='invalid_account')
        # 企业版 / SaaS 租户用个人版协议刷新只会得到含混的上游错误：在落盘和
        # 发请求之前就明确拒绝（来源 trae2api-hub c724a65）。
        enterprise.ensure_personal_account(payload)
        raw = payload.get('account') if isinstance(payload.get('account'), dict) else payload
        token = _pick(raw, 'token', 'accessToken', 'access_token')
        refresh = _pick(raw, 'refreshToken', 'refresh_token')
        cookie_raw = _pick(raw, 'cookie', 'cookies')
        cookie = ''
        if cookie_raw:
            from ..coze.store import has_session_cookie, normalize_cookie  # noqa: PLC0415
            cookie = normalize_cookie(cookie_raw)
            if not has_session_cookie(cookie):
                if not token and not refresh:
                    raise PlatformError(
                        '共享 Cookie 需要至少包含 sessionid / sessionid_ss / sid_tt',
                        status=400, code='invalid_account')
                # 已给 token 时把非会话 Cookie 当作无关输入丢掉，保持旧导入口径。
                cookie = ''
        cookie_mode = bool(cookie) and not token and not refresh
        uid = _pick(raw, 'uid', 'user_id', 'userId')
        fusion_in = raw.get('uidFusionInfo') if isinstance(
            raw.get('uidFusionInfo'), dict) else {}
        business_uid = _pick(raw, 'businessUid', 'sharedUid', 'newUid') \
            or str(fusion_in.get('businessUid') or fusion_in.get('BusinessUID')
                   or fusion_in.get('newUid') or fusion_in.get('NewUID') or '')
        old_uid = _pick(raw, 'oldUid') or str(
            fusion_in.get('oldUid') or fusion_in.get('OldUID') or '')
        nickname = _pick(raw, 'nickname', 'name', 'displayName')
        email = _pick(raw, 'email')
        if cookie_mode:
            realm_hint = _normalize_realm_value(raw.get('realm'))
            if realm_hint != 'cn':
                raise PlatformError('共享 Coze Cookie 仅支持 Trae 国内版',
                                    status=400, code='invalid_account')
            if not uid:
                # GetUserInfo 的 Result.UserID 就是融合后的 business uid，
                # 与 Coze 的 user_id_str 一致；同时带回昵称与旧 uid 映射。
                try:
                    info = _run_sync(client.fetch_user_info_from_cookie(
                        {'cookie': cookie, 'realm': 'cn'}, realm='cn'))
                except PlatformError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    raise PlatformError(f'共享 Cookie 验证失败：{exc}', status=502,
                                        code='cookie_probe_failed') from exc
                profile = _cookie_profile(info)
                uid = profile['uid']
                nickname = nickname or profile['nickname']
                email = email or profile['email']
                business_uid = business_uid or profile['business_uid'] or uid
                old_uid = old_uid or profile['old_uid']
        if not uid:
            # 只给 token 的导入（临时 token / WorkBuddy 导出）：UP 的刷新接口会
            # 核对 uid 与 token 里的账号 ID，哈希合成 uid 会被拒
            # （`refresh token user does not match request user`）。能从 JWT
            # 载荷读出真实 ID 就用它，读不出再回落到稳定合成 uid。
            if token:
                uid = desktop.account_id_from_token(token) or (
                    'tok-' + hashlib.sha256(token.encode('utf-8')).hexdigest()[:20])
        if not uid:
            raise PlatformError('缺少 uid', status=400, code='invalid_account')
        if not token and not refresh and not cookie:
            raise PlatformError('缺少 token 或 refreshToken', status=400,
                                code='invalid_account')
        if cookie_mode and uid and not business_uid:
            # 直接给 uid 的共享导入（例如 Coze 同步过来的 user_id_str）默认
            # 就是融合后的 business uid。
            business_uid = uid

        old = store.read_account(uid) or {}
        expired_raw = raw.get('expiredAt', raw.get('expiresAt', raw.get('expired_at')))
        expired_at = client.iso_from_ms(expired_raw) if isinstance(expired_raw, (int, float)) \
            else (str(expired_raw) if expired_raw not in (None, '') else old.get('expiredAt', ''))

        device_info = raw.get('deviceInfo') if isinstance(raw.get('deviceInfo'), dict) else {}
        device_key = _pick(raw, 'deviceKeyPEM', 'devicePrivateKeyPEM',
                           'privateKeyPEM') or old.get('deviceKeyPEM', '')
        device_public = (_pick(raw, 'devicePublicKeyPEM', 'publicKeyPEM')
                         or device_info.get('DevicePublicKey')
                         or old.get('devicePublicKeyPEM', ''))
        account = {
            'uid': uid,
            'realm': _normalize_realm_value(raw.get('realm') or old.get('realm')),
            'token': token or old.get('token') or '',
            'refreshToken': refresh or old.get('refreshToken') or '',
            # 共享 Coze 登录态的 Cookie：没有 JWT 时 `client.auth_headers`
            # 自动切到 Cookie 鉴权，不参与 refreshToken 轮换（也就不会和
            # 本机 Trae IDE 互踢登录）。明文落盘、对外只露尾四位。
            'cookie': cookie or old.get('cookie', ''),
            'expiredAt': expired_at or '',
            'refreshExpiredAt': str(
                client.iso_from_ms(raw.get('refreshExpiredAt'))
                if isinstance(raw.get('refreshExpiredAt'), (int, float))
                else (raw.get('refreshExpiredAt') or old.get('refreshExpiredAt') or '')),
            'nickname': nickname or old.get('nickname', ''),
            'email': email or old.get('email', ''),
            # 字节账号融合信息：businessUid == Coze userId，用于两边认账号。
            'businessUid': business_uid or old.get('businessUid', ''),
            'oldUid': old_uid or old.get('oldUid', ''),
            # 国际版的地域与主机提示：决定用量接口走 api-us-east 还是
            # api-sg-central（`region` 来自登录 / 客户端导入，可能为空）。
            'region': _pick(raw, 'region', 'aiRegion', 'AIRegion', 'Region')
            or old.get('region', ''),
            'api': _pick(raw, 'api', 'host') or old.get('api', ''),
            'proxy': _pick(raw, 'proxy', 'egress') or old.get('proxy', ''),
            # 来源由调用方显式标注（web 登录 / 本机导入 / 手工粘贴）；
            # 缺省时按 desktopPath / 共享 Cookie 推断，兼容既有导入路径。
            'source': _pick(raw, 'source')
            or ('desktop' if _pick(raw, 'desktopPath') else (
                'coze' if cookie_mode else 'manual')),
            # 来自本机客户端的账号才做「回写」；手工粘贴的 token 不该去改 IDE 的
            # storage.json（路径可能根本不属于这个账号）。
            'desktopPath': _pick(raw, 'desktopPath') or old.get('desktopPath', ''),
            # 国际版刷新令牌要用的设备私钥（`icube-dc`）。默认从本机客户端现读；
            # 服务器部署没有客户端时才需要随账号导入。与 refreshToken 同级敏感，
            # 管理端接口永不返回明文（`public_account` 只给 has_device_key）。
            'deviceKeyPEM': device_key,
            # 私钥必须与**同一台设备**的设备号配对：ExchangeToken 的 DeviceInfo
            # 里 DeviceID / MachineID / DevicePublicKey 对不上时上游回 20405。
            # 本机导入不用填（刷新时现读 storage.json）；服务器部署没有客户端，
            # 才需要随账号一起给这三项。只带私钥时由私钥推导公钥（issue #39）。
            'deviceId': _pick(raw, 'deviceId', 'device_id', 'holderId')
            or old.get('deviceId', ''),
            'machineId': _pick(raw, 'machineId') or old.get('machineId', ''),
            'devicePublicKeyPEM': deviceproof.public_pem_for(device_key, device_public),
        }
        # 设备绑定刷新信息：v3 绑定结果需要随账号落盘，重新导入只有令牌的
        # 账号时保留旧值；空值不覆盖已有材料。
        for key in ('deviceBound', 'deviceInfo', 'deviceProofClient',
                    'deviceProofUsed', 'deviceBindError', 'refreshHost',
                    'tokenExpireDuration', 'userJwt', 'authCodeUsed'):
            value = raw.get(key)
            if value is None or value == '' or value == {}:
                value = old.get(key)
            if value is None or value == '' or value == {}:
                continue
            account[key] = value
        self._credits.pop(uid, None)
        return store.public_account(store.save_account(account))

    def import_from_desktop(self, *, realm: str | None = None) -> dict:
        """一键导入本机 Trae 客户端里已登录的账号。

        单个账号失败不影响其他账号：客户端可能同时装了国内版与国际版，其中
        一个的 blob 坏掉时，另一个仍然应该能导进来。
        """
        wanted = str(realm or '').strip().lower() or None
        imported: list[dict] = []
        failed: list[dict] = []
        for account in desktop.read_accounts():
            if wanted and account.get('realm') != wanted:
                continue
            account['source'] = 'desktop'
            try:
                imported.append(self.import_account(account))
            except (PlatformError, ValueError) as exc:
                failed.append({'uid': str(account.get('uid') or ''),
                               'error': getattr(exc, 'message', str(exc))})
        return {
            'platform': self.name,
            'sources': [str(e['path']) for e in desktop.storage_paths()],
            'imported': imported,
            'failed': failed,
        }

    def import_local_bundle(self, files: object) -> dict:
        """登录器「从本机导入」：解密客户端上传的 storage.json / 临时 token。

        与 `import_from_desktop` 的区别只在**文件从哪来**：那条路径读的是
        token-farm 所在机器，这里读的是用户电脑（经登录器上传）。解析与
        解密都复用 `desktop`，客户端不理解 iCube 信封。
        """
        accounts = desktop.decode_bundle(files)
        imported: list[dict] = []
        failed: list[dict] = []
        for account in accounts:
            account['source'] = 'desktop'
            # 用户电脑上的路径不回到服务端：回写不了，也不该拿服务端路径顶替。
            account.pop('desktopPath', None)
            try:
                imported.append(self.import_account(account))
            except (PlatformError, ValueError) as exc:
                failed.append({'uid': str(account.get('uid') or ''),
                               'error': getattr(exc, 'message', str(exc))})
        return {'platform': self.name, 'imported': imported, 'failed': failed}

    @staticmethod
    def local_import_spec() -> list[dict]:
        """manifest 里「从本机读哪些文件」的清单（客户端读、服务端解）。

        Windows 上 Trae 与 Trae CN 的配置目录不同（`Trae` / `Trae CN`），
        两处都列上；文件名相同（`storage.json`），区域由解密后的
        `userRegion` / `host` 决定，客户端不需要知道。

        CLI 只留 access token 的临时文件是兜底：清单用带区域的名字
        （`trae-jwt-token-cn`）区分，服务端按名字取 token。
        """
        return [
            {'name': 'storage.json',
             'path': '~/AppData/Roaming/Trae CN/User/globalStorage/storage.json'},
            {'name': 'storage.json',
             'path': '~/AppData/Roaming/Trae/User/globalStorage/storage.json'},
            {'name': 'trae-jwt-token-cn', 'path': '~/.trae-cn/trae-jwt-token'},
            {'name': 'trae-jwt-token-intl', 'path': '~/.trae/trae-jwt-token'},
        ]

    def delete_account(self, account_id: str) -> bool:
        self._credits.pop(str(account_id or ''), None)
        return store.delete_account(account_id)

    # ── 网页登录 ──────────────────────────────────────────
    def login_start(self, *, realm: str | None = None) -> dict:
        """发起一次网页登录（本机回环回调），返回 `{login_id, url, expires_in}`。"""
        from . import login as loginmod  # noqa: PLC0415 —— login 反向依赖 client/store
        return loginmod.start(normalize_realm(realm))

    def login_poll(self, login_id: str) -> dict:
        from . import login as loginmod  # noqa: PLC0415
        return loginmod.poll(login_id)

    def login_cancel(self, login_id: str) -> bool:
        from . import login as loginmod  # noqa: PLC0415
        return loginmod.cancel(login_id)

    def login_submit_callback(self, login_id: str, callback: str) -> dict:
        """远程部署时提交浏览器地址栏里的回调 URL（授权页仍只认 127.0.0.1）。"""
        from . import login as loginmod  # noqa: PLC0415
        return loginmod.submit_callback(login_id, callback)

    async def refresh_account(self, account_id: str, *, force: bool = False) -> dict:
        account = self._require(account_id)
        if client.uses_cookie_auth(account):
            # Cookie 账号没有 token 到期时间，刷新按钮 = 向上游探活 + 补昵称。
            # 探活失败不改 Cookie，只把错误留在账号上；401 时直接抛给调用方。
            try:
                info = await client.fetch_user_info_from_cookie(account)
            except PlatformError as exc:
                try:
                    store.save_account({**account,
                                        'lastRefreshError': exc.message[:200]})
                except (OSError, ValueError):
                    pass
                raise
            profile = _cookie_profile(info)
            patch: dict[str, Any] = {
                'lastRefreshError': '',
                'refreshedAt': client.now_iso(),
            }
            for key, source in (('nickname', 'nickname'), ('email', 'email'),
                                ('businessUid', 'business_uid'),
                                ('oldUid', 'old_uid')):
                value = profile.get(source)
                if value:
                    patch[key] = value
            saved = store.save_account({**account, **patch})
            self._credits.pop(str(account.get('uid') or ''), None)
            return store.public_account(saved)
        if not force and not store.expired(account):
            return store.public_account(account)
        fresh = await self._ensure_token(account, force=True)
        return store.public_account(fresh)

    def fingerprint(self, account_id: str) -> dict:
        account = self._require(account_id)
        from . import fingerprint

        return fingerprint.summary(str(account.get('uid') or ''))

    # ── 任务 ──────────────────────────────────────────────
    async def checkin(self, account_id: str) -> dict:
        account = self._require(account_id)
        realm = normalize_realm(account.get('realm'))
        if not REALMS[realm]['supports_checkin']:
            raise PlatformError(f'{REALMS[realm]["label"]}不支持每日签到',
                                status=400, code='checkin_unsupported')
        account = await self._ensure_token(account)
        result = await client.claim_checkin(account, realm=realm)
        result.pop('raw', None)
        # 签到会改变积分：让下一次查询重新去上游取，而不是用缓存里的旧值。
        self._credits.pop(str(account.get('uid') or ''), None)
        return {**result, 'uid': str(account.get('uid') or ''), 'realm': realm}

    async def usage(self, account_id: str) -> dict:
        account = self._require(account_id)
        realm = normalize_realm(account.get('realm'))
        account = await self._ensure_token(account)
        out: dict[str, Any] = {
            'uid': str(account.get('uid') or ''),
            'realm': realm,
            'session_usage': None,
            'entitlement': None,
            'errors': [],
        }
        try:
            out['session_usage'] = await client.fetch_usage(account, realm=realm)
        except PlatformError as exc:
            out['errors'].append({'endpoint': 'session_usage', 'code': exc.code,
                                  'message': exc.message})
        try:
            out['entitlement'] = await client.fetch_entitlement(account, realm=realm)
        except PlatformError as exc:
            out['errors'].append({'endpoint': 'entitlement', 'code': exc.code,
                                  'message': exc.message})
        return out

    async def credits(self, account_id: str) -> dict:
        """积分余额：**套餐积分池**和签到奖池分开返回。

        **口径修正（重要）**：以前只读签到接口的 `credits`，而它只是「签到奖池」
        （实测 100），不是账户余额。Trae 客户端右上角显示的几千分来自 v2
        entitlement 的 `usage_summary`（`total_amount` - `consumed_amount`），
        于是出现了「客户端 4700、面板 100」。现在两个都取：

          · `credits` / `remain` / `limit` / `used` —— 套餐积分池，界面主数字；
          · `checkin_credits` / `checked_in` —— 今日签到奖池，单独标注。

        签到奖池取状态接口的**基础额度**（`credits`），签到后若能读到当天的
        签到权益包，就用包里实际发下来的额度（免费 100、会员 200）。两个字段
        `credits` / `extra_credits` **不能相加**：后者是会员加赠位的展示值，
        免费号也会带上（见 `client.checkin_reward`）。

        国际版没有签到接口，且额度口径是**美元**而非积分：走网页同款的
        `user_current_entitlement_list`（`basic/bonus_usage_limit` 与
        `basic/bonus_usage_amount`）。两边都取不到时才抛错——返回 0 会被
        读成「积分用完了」。

        结果缓存默认 60 秒（`platforms.trae.credits_ttl` 可调）：界面进一次
        页面就会问全部账号，不缓存等于每刷新一次就往上游打一轮请求。签到 /
        导入 / 删除会主动让缓存失效。
        """
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        cached = self._credits.get(uid)
        if cached and cached[0] > time.time():
            return cached[1]

        realm = normalize_realm(account.get('realm'))
        ready = await self._ensure_token(account)
        timeout = runtime_settings.credits_timeout(self.name)

        limit = used = 0.0
        has_quota = False
        expires: list[dict] = []
        checkin_credits: int | None = None
        checked_in = False
        ent_usage: dict | None = None
        failures: list[PlatformError] = []

        # 「刷新积分」按钮会清缓存，这里只做普通的 TTL 复用
        if realm == 'intl':
            # 国际版是**美元额度**，与国内版积分池不是同一个接口/口径。
            try:
                data = await client.fetch_intl_entitlement(
                    ready, realm=realm, timeout=timeout)
                usage = _dollar_usage(data)
                if usage is not None:
                    limit = usage['limit']
                    used = usage['used']
                    has_quota = True
                    # 逐包明细（已扣减该包已用量、已去掉用满 / 过期的包），
                    # 与国内版同一个展示口径。
                    expires = usage.get('expires') or []
            except PlatformError as exc:
                failures.append(exc)
        else:
            try:
                ent = await client.fetch_entitlement(ready, realm=realm,
                                                     timeout=timeout)
                ent_usage = ent.get('ent_usage') if isinstance(ent, dict) else None
                summary = ((ent_usage or {}).get('usage_summary')
                           if isinstance(ent_usage, dict) else None)
                if isinstance(summary, dict) and 'total_amount' in summary:
                    limit = _num(summary.get('total_amount'))
                    used = _num(summary.get('consumed_amount'))
                    has_quota = True
                expires = _credit_expiries(ent_usage)
            except PlatformError as exc:
                failures.append(exc)

        if REALMS[realm]['supports_checkin']:
            try:
                status = await client.checkin_status(ready, realm=realm,
                                                     timeout=timeout)
                checkin_credits = client.checkin_reward(status)
                checked_in = bool(status.get('checked_in'))
                if checked_in:
                    # 已签到就用权益包里实际发下来的额度；读不到才留基础额度。
                    verified = client.checkin_credited_from_usage(ent_usage)
                    if verified is not None:
                        checkin_credits = verified
            except PlatformError as exc:
                failures.append(exc)

        if not has_quota and checkin_credits is None:
            raise failures[0] if failures else PlatformError(
                '取不到积分余额', status=502, code='credits_unavailable')

        remain = round(max(0.0, limit - used), 2)
        # 国内版积分是整数；国际版是美元，保留小数（0.99 不能截成 0）。
        credits_value = (int(remain) if float(remain).is_integer() else remain) \
            if has_quota else int(checkin_credits or 0)
        out = {
            'uid': uid,
            'realm': realm,
            # 主数字 = 套餐积分池 / 国际版美元额度；没有 entitlement 时才退回签到奖池。
            'credits': credits_value,
            'remain': remain if has_quota else None,
            'limit': limit if has_quota else None,
            'used': used if has_quota else None,
            # 单位随版本变化：国内版是积分，国际版是美元。
            'unit': 'usd' if realm == 'intl' else 'credits',
            'checkin_credits': checkin_credits,
            'checked_in': checked_in,
            'expires': expires,
            'next_expire_at': expires[0]['expire_at'] if expires else None,
            # 与 Coze 共享登录态时等于 Coze 的 user_id_str（同一账号 / 积分池）
            'shared_uid': str(account.get('businessUid')
                              or account.get('sharedUid')
                              or (uid if client.uses_cookie_auth(account) else '')),
            'source': 'entitlement+checkin' if has_quota and checkin_credits is not None
                      else ('entitlement' if has_quota else 'checkin'),
        }
        if failures:
            out['errors'] = [{'code': e.code, 'message': e.message} for e in failures]
        self._credits[uid] = (time.time()
                              + runtime_settings.credits_ttl(self.name), out)
        return out

    # ── 模型目录 ──────────────────────────────────────────
    def _cached_models(self) -> list[dict] | None:
        try:
            cached = db.get_setting(SETTING_MODELS, None)
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(cached, dict):
            return None
        if float(cached.get('fetched_at') or 0) + runtime_settings.catalog_ttl(self.name) \
                < time.time():
            return None
        models = cached.get('models')
        if not isinstance(models, list) or not models:
            return None
        return [m for m in models if isinstance(m, dict) and m.get('id')]

    def _save_models(self, models: list[dict]) -> None:
        try:
            db.set_setting(SETTING_MODELS, {'fetched_at': int(time.time()),
                                            'models': models})
        except Exception:  # noqa: BLE001 —— 缓存写不进去不影响本次返回
            pass

    def _implicit_live_allowed(self) -> bool:
        """首次启动（还没有缓存）时允许拉一次线上目录。

        为什么要允许：本地目录里有相当一部分模型对当前账号是**调不通**的
        （上游回 `4023 model is unknown`），客户端照着列表选一个就失败，比
        「列表略少」糟糕得多。只在**完全没有缓存**时尝试，且失败后按
        `catalog_retry_ttl`（默认 10 分钟）冷却，避免每次 `/v1/models` 都等超时。
        """
        try:
            last = float(db.get_setting(SETTING_MODELS_ATTEMPT, 0) or 0)
        except Exception:  # noqa: BLE001
            return False
        return time.time() - last > runtime_settings.catalog_retry_ttl(self.name)

    @staticmethod
    def _note_implicit_attempt() -> None:
        try:
            db.set_setting(SETTING_MODELS_ATTEMPT, int(time.time()))
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _from_live(raw: dict) -> dict | None:
        if raw.get('chat') is False:
            return None
        model_id = raw.get('key') or raw.get('name') or raw.get('id')
        if not model_id:
            return None
        # 国内的 `model_list` 只回 `{name, display_name}`（没有上下文长度等），
        # 而本地目录里有这些元数据：按 id 补上，客户端才不会把模型当成 0 上下文。
        known = catalog.find(str(model_id)) or {}
        thinking = raw.get('thinking') if isinstance(raw.get('thinking'), dict) else {}
        return {
            'id': str(model_id),
            'name': str(raw.get('display_name') or raw.get('name')
                        or known.get('name') or model_id),
            'realm': 'cn',
            'context_window': int(raw.get('context_window')
                                  or known.get('context_window') or 0),
            'max_tokens': int(raw.get('max_tokens') or known.get('max_tokens') or 0),
            'multimodal': bool(raw.get('multimodal', known.get('multimodal'))),
            'thinking': bool(thinking.get('supported', known.get('thinking'))),
            # 倍率不在 model_list 里；先留空，合并时按 id 从倍率表回填
            # （见 _live_models / rates）。
            'credit_ratio': None,
            # `model_list` 回来的模型正是 `llm_raw_chat` 认的那批。
            'channel': 'chat',
        }

    @staticmethod
    def _local_ratios() -> dict[str, float]:
        """模型 id（小写）→ 积分消耗倍率。

        倍率有三个来源，优先级与合并规则见 `rates` 模块：面板导入 >
        本机客户端快照 > 内置默认值。读本地 sqlite 是毫秒级，所以每次目录
        请求都现取，用户不用先点「刷新模型」才能看到倍率。
        """
        try:
            return rates.lookup()
        except Exception as exc:  # noqa: BLE001 —— 取不到就当作没有倍率
            logger.warning('读取模型倍率失败：%s', exc)
            return {}

    # ── 倍率表（面板导入 / 导出）─────────────────────────────
    def model_rates(self) -> dict:
        """当前生效的倍率表与各来源条数（面板展示用）。"""
        return rates.summary()

    def import_model_rates(self, payload: object) -> dict:
        """导入一份倍率 JSON（形状见 `rates.normalize`）。"""
        return rates.save_imported(payload)

    def reset_model_rates(self) -> dict:
        """丢弃导入的倍率表，回到客户端快照 + 内置默认值。"""
        return rates.clear_imported()

    def export_model_rates(self) -> dict:
        """把当前合并结果导成可再次导入的 JSON。"""
        return rates.export_payload()

    # ── 模型目录表（面板导入 / 导出）─────────────────────────
    def model_catalog(self) -> dict:
        """当前生效的模型目录与各来源条数（面板展示用）。"""
        return catalog.summary()

    def import_model_catalog(self, payload: object) -> dict:
        """导入一份目录 JSON（形状见 `catalog.normalize`）。"""
        return catalog.save_imported(payload)

    def reset_model_catalog(self) -> dict:
        """丢弃导入的目录，回到客户端快照 + 内置默认值。"""
        return catalog.clear_imported()

    def export_model_catalog(self) -> dict:
        """把当前合并结果导成可再次导入的 JSON。"""
        return catalog.export_payload()

    async def _live_models(self, *, timeout: float = 45) -> list[dict]:
        """拼一次完整目录：导入 > 客户端 `chat_v3` > `model_list` > 内置兜底。

        四个来源各有缺口，缺一不可：

          · **面板导入** —— 用户显式覆盖（服务器部署补模型、改元数据）；
          · **客户端 `chat_v3`** —— Trae 界面里那一长串模型的真实来源。
            `model_list` 只回 5 个老模型，不读本地库就永远看不到新模型；
          · **`model_list`** —— 老模型（`seed_m8` 等）走 IDE 数据面，本地
            快照里没有，也不能漏；
          · **内置兜底** —— 服务器不在客户端那台机器上时，前两者都拿不到。

        同一模型只保留第一次出现的那条，`channel` 也跟着保留——这决定了它
        走 `llm_raw_chat` 还是 Agent 通道。

        **不刷新令牌**：目录是只读信息，不值得为它阻塞一次可能 30 秒的刷新，
        更不该因为「客户端问了一下模型列表」就轮换掉用户的 refreshToken。
        过期的账号直接跳过，交给管理端的「刷新」按钮处理。
        """
        live: list[dict] = []
        for account in store.list_accounts():
            if normalize_realm(account.get('realm')) != 'cn':
                continue
            if store.expired(account):
                continue
            try:
                raw = await client.fetch_model_list(account, realm='cn',
                                                    timeout=timeout)
            except PlatformError:
                continue
            live = [m for m in (self._from_live(x) for x in raw) if m]
            if live:
                break

        local = desktop.read_models('cn')
        # 目录三层（导入 > 客户端快照 > 内置默认值），线上 `model_list` 插在
        # 「快照与兜底之间」：它确实是可调用的真实模型，但信息比客户端少
        # （没有倍率、没有上下文长度）。同一 id 先出现者胜出。
        #
        # 倍率按 id 从合并表覆盖（面板导入 > 客户端快照 > 内置默认值，见
        # rates 模块）——否则用户导入的倍率压不过客户端快照里的旧值，而且
        # 服务器部署只有本地清单里有倍率。
        rate_table = self._local_ratios()
        merged: list[dict] = []
        seen: set[str] = set()
        for group in (catalog.imported(), local, live, catalog.bundled()):
            for model in group:
                model_id = str(model.get('id') or '').strip()
                key = model_id.lower()
                if not key or key in seen:
                    continue
                seen.add(key)
                rate = rate_table.get(key)
                if rate is None:
                    merged.append(model)
                else:
                    merged.append({**model, 'credit_ratio': rate})
        return merged

    @staticmethod
    def _prefer_imported(models: list[dict]) -> list[dict]:
        """把「之后导入的目录」叠在缓存结果之上。

        缓存记录的是上一次合并结果（TTL 6 小时）；用户刚导入一份 JSON 却要等
        「刷新模型」才看得到，会以为导入没生效。导入的条目按 id 覆盖缓存里的
        同 id 条目，缓存里多出来的条目保留——导入是逐条覆盖而不是整表替换，
        与倍率表的口径一致。
        """
        imported = catalog.imported()
        if not imported:
            return models
        by_id = {str(m.get('id') or '').lower(): m for m in models}
        out: list[dict] = []
        seen: set[str] = set()
        for model in imported:
            key = str(model.get('id') or '').lower()
            if not key or key in seen:
                continue
            seen.add(key)
            # 缓存里同 id 的条目带着 credit_ratio 等字段，先展开再被导入覆盖。
            out.append({**by_id.get(key, {}), **model})
        for model in models:
            key = str(model.get('id') or '').lower()
            if not key or key in seen:
                continue
            seen.add(key)
            out.append(model)
        return out

    async def list_models(self, *, refresh: bool = False) -> list[dict]:
        """模型目录。

        默认**只读缓存**（发请求会让客户端启动时等上游超时），但缓存为空时
        允许尝试一次线上目录——本地兜底目录里有一部分模型对这个账号根本调
        不通（`4023 model is unknown`），照着它选模型必然失败。
        """
        models = self._cached_models() if not refresh else None
        if models is None and (refresh or self._implicit_live_allowed()):
            live = await self._live_models(
                timeout=45 if refresh else runtime_settings.catalog_timeout(self.name))
            self._note_implicit_attempt()
            if live:
                self._save_models(live)
                models = live
        if models is None:
            models = catalog.default_models()
        else:
            # 缓存是「上一次合并的结果」，TTL 6 小时。用户刚导入一份目录却要等
            # 「刷新模型」才看得到，会以为导入没生效——把导入表叠上去。
            models = self._prefer_imported(models)
        # 缓存里可能还没有倍率（老版本存下的），也可能用户刚导入了一份新倍率：
        # 统一按当前合并表覆盖一次，不必等用户点「刷新模型」。
        rate_table = self._local_ratios()
        models = [{**m, 'credit_ratio': rate_table.get(
                       str(m.get('id') or '').lower(), m.get('credit_ratio'))}
                  for m in models]
        return [self._public_model(m) for m in models if m.get('id')]

    def _public_model(self, raw: dict) -> dict:
        model_id = str(raw.get('id') or '')
        realm = normalize_realm(raw.get('realm'))
        inputs = ['text']
        if raw.get('multimodal'):
            inputs.append('image')
        ratio = raw.get('credit_ratio')
        return {
            # 目录里每个模型只属于一个区域：直接给出该区域的 ID
            # （`traecn/...` / `traecom/...`）。旧式 `trae/...` 仍可调用。
            'id': self.public_model_id(model_id, _db_realm(realm)),
            'object': 'model',
            'created': 0,
            'owned_by': self.name,
            'name': str(raw.get('name') or model_id),
            'platform': self.name,
            'realm': realm,
            'context_window': int(raw.get('context_window') or 0),
            'max_tokens': int(raw.get('max_tokens') or 0),
            'supports_reasoning': bool(raw.get('thinking')),
            'modalities': {'input': inputs},
            'model_name': model_id,
            # 「积分消耗速度」：同一 prompt 在这个模型上的扣费倍数（客户端显示
            # 成 `{rate} ×`）。None = 未知——不要把 0 当成免费。
            'credit_ratio': float(ratio) if isinstance(ratio, (int, float)) else None,
        }

    @staticmethod
    def _model_realm(model: str) -> str | None:
        # 用 `resolve` 而不是 `find`：客户端常用显示名（`Seed-Code`），只认 id
        # 时判不出版本，`_candidates` 就会跳过「按模型版本筛账号」这一步，把
        # 只在国内版有的模型派给国际版账号（必然 4023）。
        found = catalog.resolve(model)
        return normalize_realm(found['realm']) if found else None

    def realm_of_model(self, model: str) -> str | None:
        """按目录判模型属于哪个版本；目录没有这个模型时返回 None。

        成功调用不用它（`PlatformChat.realm` 才是实际账号的版本）；它只给
        **失败路径**用：调用还没选到账号就报错时，日志至少能按目录落对栏。
        """
        want = self._model_realm(model)
        return _db_realm(want) if want else None

    def cached_model_ids(self) -> set[str] | None:
        """已缓存的对外模型 id（`traecn/x` / `traecom/x`）。

        来源是「目录缓存 + 面板导入 + 内置兜底」，与 `list_models` 合并时用的
        那几层同源，但**只读不拉**：白名单校验挂在输入框失焦上，不该为它去问
        上游（`list_models` 在缓存为空时会尝试一次线上目录）。

        缓存为空且没有导入 / 内置兜底时返回 None —— 调用方据此跳过判定。
        """
        models = self._cached_models()
        if models is None:
            models = catalog.imported() or catalog.default_models()
        if not models:
            return None
        return {self.public_model_id(str(m.get('id') or ''), _db_realm(m.get('realm')))
                for m in models if m.get('id')}

    def _channel(self, model: str) -> str:
        """这个模型该走哪条通道：`chat`（IDE 数据面）还是 `solo`（Agent）。

        查询顺序是「最便宜且最准」在前：运行时探测结果 → 目录（面板导入 /
        内置默认值）→ 目录缓存 → 客户端快照。全都没有时才默认 `chat`
        （老模型的通路），因为猜错的代价只是一次 4023 + 自动换通道重试。
        """
        hit = self._routes.get(model)
        if hit:
            return hit
        # `resolve` 同时认 id / 显示名 / `-solo` 兼容名：客户端常用显示名
        # （`Seed-Code`），只按 id 查会先误走 chat 通道，再靠一次 4023 才切到
        # solo——多打一次失败请求，还会把「模型未知」写进日志误导排查。
        found = catalog.resolve(model)
        if found and found.get('channel'):
            return str(found['channel'])
        target = model.strip().lower()
        for item in self._cached_models() or []:
            if str(item.get('id') or '').strip().lower() == target:
                channel = item.get('channel')
                if channel:
                    return str(channel)
        for item in desktop.read_models('cn'):
            if item['id'].strip().lower() == target:
                return 'solo'
        return 'chat'

    @staticmethod
    def _agent_v3_eligible(account: dict) -> bool:
        """该账号能否在 `llm_utils_chat` 4011 时改走官方 agent 任务通道。"""
        if normalize_realm(account.get('realm')) != 'cn':
            return False
        if agent_v3.is_disabled():
            return False
        if enterprise.is_enterprise_account(account):
            return False
        return bool(str(account.get('token') or '').strip()
                    or client.cookie_of(account))

    def _agent_v3_held(self, uid: str) -> bool:
        at = self._v3_hold.get(uid)
        return bool(at) and time.time() - at < agent_v3.V3_HOLD_SECONDS

    @staticmethod
    def _agent_v3_preferred(account: dict) -> bool:
        """CN 3.4.46+ 的 llm_utils_chat 已被准入拒绝，默认先走官方 agent 通道。

        本机 Trae CN 3.4.46 实测：所有模型的 `llm_utils_chat` 恒回 403
        `{"code":4011,"message":"access_rejected [U002]"}`（加 X-Helios /
        X-Medusa、换版本号 / 设备头 / function 均无效），而同账号同模型的
        `create_agent_task` 200 正常出字。官方客户端的聊天本身就走 agent 任务
        通道，网关应对齐该事实而不是每次请求先吃一次 4011 再兜底。
        """
        return True

    # ── 对话 ──────────────────────────────────────────────
    def _candidates(self, model: str, realm_hint: str | None = None,
                    affinity: str | None = None) -> list[dict]:
        """本次请求的账号顺序：**权重决定分摊，权重相同才轮到 LRU**。

        权重用平滑加权轮询（SWRR）：只推进**被选中**的那个游标，而不是先把
        一整条顺序都算出来——后者会让没被用到的账号游标也漂移，实际比例
        偏离配置值。其余账号按权重降序作为失败重试顺序，权重相同则最近最少
        使用优先（保留升级前的分摊行为）。

        `affinity` 是会话键：命中绑定时沿用上次的账号，**不推进 SWRR 游标**
        （长会话会把全局比例带偏）；绑定账号被冻结 / 冷却 / 删除后重新选路。
        新会话才参与加权，长期分摊仍由权重决定。

        `realm_hint` 来自区域化模型名前缀（`traecn/` / `traecom/`），是**严格**
        约束：指定了区域却一个对应账号都没有时返回空列表，不回退到其他区域——
        回退会让「我只想走国际版」静默变成国内版调用。
        """
        accounts = [a for a in store.list_accounts()
                    if str(a.get('uid') or '').strip()
                    and (a.get('token') or a.get('refreshToken')
                         or client.cookie_of(a))
                    and not store.is_disabled(a)
                    and not store.is_checkin_only(a)
                    and not store.is_cooling(a)]
        if not accounts:
            return []
        if realm_hint:
            want = _normalize_realm_value(realm_hint)
            accounts = [a for a in accounts
                        if normalize_realm(a.get('realm')) == want]
            if not accounts:
                return []
        else:
            want = self._model_realm(model)
            if want:
                matched = [a for a in accounts
                           if normalize_realm(a.get('realm')) == want]
                if matched:
                    accounts = matched

        def uid_of(account: dict) -> str:
            return str(account.get('uid') or '')

        accounts.sort(key=lambda a: self._last_used.get(uid_of(a), 0.0))

        if affinity:
            bound_uid = self._affinity.get(affinity)
            if bound_uid:
                bound = next((a for a in accounts if uid_of(a) == bound_uid), None)
                if bound is not None:
                    rest = [a for a in accounts if a is not bound]
                    rest.sort(key=lambda a: (-_account_weight(a),
                                             self._last_used.get(uid_of(a), 0.0)))
                    return [bound, *rest]
                # 账号被冻结 / 冷却 / 删除：绑定失效，重新按权重选。
                self._affinity.unbind(affinity)

        total = sum(_account_weight(a) for a in accounts)
        first = max(accounts, key=lambda a: (
            self._swrr.get(uid_of(a), 0.0) + _account_weight(a)))
        first_uid = uid_of(first)
        self._swrr[first_uid] = (self._swrr.get(first_uid, 0.0)
                                 + _account_weight(first) - total)
        rest = [a for a in accounts if a is not first]
        rest.sort(key=lambda a: (-_account_weight(a),
                                 self._last_used.get(uid_of(a), 0.0)))
        # 先绑定再调用：同一会话并发发出的两条请求也应落同一账号，等结果回来
        # 才绑定就晚了；失败换号成功时 `_chat_accounts` 会改绑。
        if affinity:
            self._affinity.bind(affinity, first_uid)
        return [first, *rest]

    async def chat(self, model: str, body: dict,
                   ctx: ChatContext | None = None) -> PlatformChat:
        """一次真实的对话调用（单账号并发闸门在 `_chat_accounts` 里占位）。

        闸门**必须占到这个请求结束**：非流式在聚合完释放，流式在 `closer`
        里释放（客户端断开也会走到 `PlatformChat.aclose`）。在 `chat()`
        返回时就释放会让上限形同虚设——那时流才刚开始。

        `ctx` 提供按 API key 隔离的 session scope（`ctx.key['id']`）：SOLO 通道的
        稳定 session_id 按它隔离，避免两把密钥的首条消息相同而撞到同一个上游
        会话。其余选号仍由 Trae 自己的账号池决定。
        """
        return await self._chat_accounts(
            model, body, realm_hint=ctx.realm if ctx else None,
            session_scope=_key_scope(ctx))

    def _cool_down(self, uid: str, exc: PlatformError, channel: str) -> bool:
        """按设置把出错的账号冻结一段时间；返回 True = 应换下一个账号。

        三个前提，缺一不可：

          · 状态码是 429（用 `cooldown_429`）或 >= 500（用 `cooldown_5xx`）；
          · 对应阈值大于 0 —— 0 是默认值，表示**维持旧行为**（直接上抛，由
            客户端重试），这里不能悄悄改变默认路径；
          · 不是 `4023 model is unknown`：那是模型走错通道，账号本身没问题，
            冻结它只会白白少一个可用账号。

        冻结走 `store.set_cooling`，与界面上手动「强制冷却」同一份状态，所以
        到账号页能看到原因与到期时间。写不进去（账号文件不存在等）就当没设置，
        继续按旧行为抛错。
        """
        if _is_model_unknown(exc) or _is_model_config_missing(exc):
            return False
        if exc.status == 429:
            seconds = runtime_settings.cooldown_429(self.name)
        elif exc.status >= 500:
            seconds = runtime_settings.cooldown_5xx(self.name)
        else:
            return False
        if seconds <= 0 or not uid:
            return False
        try:
            store.set_cooling(uid, time.time() + seconds,
                              f'{channel} {exc.status}')
        except (FileNotFoundError, ValueError, OSError):
            return False
        return True

    async def _chat_accounts(self, model: str, body: dict,
                             realm_hint: str | None = None,
                             session_scope: str = '') -> PlatformChat:
        wrapper_model = f'{self.model_prefix}{model}'
        runtime = runtime_settings.load(self.name)
        # 同一会话粘同一账号：上游 prompt cache 按账号隔离（见 session_affinity）。
        # 开关关掉时传空串，选路退回纯加权轮换（仍然是稳定的 SWRR）。
        affinity = affinity_key(body) if runtime['session_affinity'] else ''
        if affinity:
            self._affinity.set_ttl(runtime['session_affinity_ttl'])
        candidates = self._candidates(model, realm_hint, affinity)
        if not candidates:
            where = '（指定区域）' if realm_hint else ''
            raise PlatformError(
                f'没有可用的 Trae 账号{where}（请先导入并刷新令牌）',
                status=503, code='no_account')
        preferred = self._channel(model)
        last_error: PlatformError | None = None
        for account in candidates[:runtime['max_accounts_try']]:
            uid = str(account.get('uid') or '')
            # Agent 通道只有国内版有；国际版账号只能走 IDE 数据面。
            order = [preferred]
            if normalize_realm(account.get('realm')) == 'cn':
                order.append('solo' if preferred == 'chat' else 'chat')
            v3_ok = self._agent_v3_eligible(account)
            # CN 3.4.46+ 的 llm_utils_chat 整条通路准入拒绝：默认先走官方
            # agent-v3 任务通道（同账号实测 200 正常出字）；成功则保持优先窗口，
            # 失败退回普通通道。若已经确认 agent-v3 不可用（短暂退避），
            # 本次直接走普通通道，避免每条请求把两条路各撞一次。
            if v3_ok and time.time() - self._v3_blocked.get(uid, 0.0) < 300:
                order = [c for c in order if c != 'agent_v3']
                if not order:
                    order = [preferred]
            elif v3_ok and (self._agent_v3_preferred(account)
                            or self._agent_v3_held(uid)):
                order = ['agent_v3', *order]
            channels = list(order)
            fallback_error: PlatformError | None = None
            index = 0
            while index < len(channels):
                channel = channels[index]
                index += 1
                lease = None
                release: Callable[[], None] = _noop
                try:
                    ready = await self._ensure_token(account)
                    # 单账号并发：只占**这个账号**自己的名额，账号之间互不影响。
                    # 令牌刷新不占名额（它有自己的账号级锁），拿到可用凭据后再占位。
                    lease = await self._limiter.acquire(uid)
                    if lease is False:
                        lease = None
                        last_error = PlatformError(
                            f'Trae 账号并发已满（单账号上限 '
                            f'{self._limiter.limit()}），请稍后重试',
                            status=429, code='account_busy', retry_after=1)
                        break
                    release = _lease_releaser(self._limiter, lease)
                    result = await self._chat_once(
                        ready, model, body, wrapper_model, channel=channel,
                        request_timeout=runtime['request_timeout'],
                        idle_timeout=runtime['idle_timeout'],
                        session_scope=session_scope)
                except PlatformError as exc:
                    # 失败换号 / 换通道前先把名额还回去，否则这个账号会永久少一个槽。
                    release()
                    last_error = exc
                    # 4011 + access_rejected [U002] 是显式准入拒绝：普通情况下不换号、
                    # 不冷却、不重试。但 Trae CN 自 2026-12-21 起会对
                    # llm_utils_chat（solo 通道）整条通路返回它，而同账号的官方
                    # agent-v3 任务通道仍可用，因此 solo 仍保留一次 agent-v3 兜底；
                    # agent-v3 自己也明确拒绝时才终止。
                    if _is_access_rejected(exc):
                        if channel == 'agent_v3':
                            self._v3_hold.pop(uid, None)
                            self._v3_blocked[uid] = time.time()
                            if fallback_error is not None:
                                raise fallback_error
                            if index < len(channels):
                                continue
                            raise
                        if (channel == 'solo' and v3_ok
                                and 'agent_v3' not in channels):
                            fallback_error = exc
                            channels.insert(index, 'agent_v3')
                            continue
                        raise
                    # 风控命中（4015/4019）是设备 / 出口维度，不是账号故障：只冻结命中的
                    # 这个号并终止本次请求。继续换号只会让下一个号得到同样的答案，还会
                    if _is_risk_control(exc):
                        if uid:
                            try:
                                store.set_cooling(uid, time.time() + RISK_COOLDOWN_SECONDS,
                                                  f'{channel} risk control')
                            except (FileNotFoundError, ValueError, OSError):
                                pass
                        raise
                    # 4008 额度用尽：标记该账号积分冷却，但不换号（额度是账号级
                    # 事实，换号只会把同一份拒绝扩散到更多号），把 429 交给客户端
                    # 按限流退避；签到到账后清除冷却。
                    if _is_quota_terminal(exc):
                        if uid:
                            try:
                                store.set_cooling(
                                    uid,
                                    time.time() + QUOTA_COOLDOWN_SECONDS,
                                    quota_cooling_reason(
                                        f'{channel} {exc.status}'),
                                )
                            except (FileNotFoundError, ValueError, OSError):
                                pass
                        raise
                    # 4011：Trae CN 自 2026-12-21 起对部分账号的 llm_utils_chat
                    # 整条通路直接拒绝（详情常是 access_rejected），换号 / 换模型 /
                    # 重登都无效；官方客户端此时能聊是因为走 agent-v3 任务通道。
                    # solo 撞 4011 时自动用 agent-v3 试一次，成功则记住一小时内优先；
                    # 仍失败则按原口径直接上抛（不冷却、不累计、不换号）。
                    if _is_endpoint_limited(exc):
                        if channel == 'agent_v3':
                            self._v3_hold.pop(uid, None)
                            self._v3_blocked[uid] = time.time()
                            if fallback_error is not None:
                                raise fallback_error
                            if index < len(channels):
                                continue
                            raise
                        if (channel == 'solo' and v3_ok
                                and 'agent_v3' not in channels):
                            fallback_error = exc
                            channels.insert(index, 'agent_v3')
                            continue
                        raise
                    if channel == 'agent_v3':
                        # agent task 拒绝/失败本次请求：若是 4011 兜底过来的，保
                        # 留原始 4011；若本来就在优先窗口里，退回普通通道再试。
                        self._v3_hold.pop(uid, None)
                        if fallback_error is not None:
                            raise fallback_error
                        # 上游明确说这个模型没有预置配置（4023 model config
                        # not found）：换普通通道也没用（新模型在 llm_utils_chat
                        # 上一样 4023，而那条路对 CN 还整条 4011），直接把真实
                        # 原因抛给调用方。
                        if _is_model_config_missing(exc):
                            raise
                        if index < len(channels):
                            # 只有连普通通道也失败（或本请求只有 agent_v3）时才
                            # 退避：这次若退回 solo 成功，agent-v3 仍值得下轮再试。
                            self._v3_blocked[uid] = time.time()
                            continue
                        raise
                    # 只有「凭据不可用」才换号；429/5xx 换号往往只是把限流扩散到更多账号
                    if exc.status in (401, 403):
                        break
                    # 通道不对（`[4023] model is unknown`）：换另一条通道再试一次，
                    # 并把结论记住，后续同模型请求不再白跑一次失败。
                    if _is_model_unknown(exc) and index < len(channels):
                        continue
                    # 账号 / 上游类错误：解绑，避免同一会话每轮都先撞同一个坏号。
                    # 请求本身的问题（400 等）保留绑定——账号没坏，下次还该走它。
                    if affinity and (exc.status in (401, 403, 429)
                                     or exc.status >= 500):
                        self._affinity.unbind(affinity)
                    # 面板把 cooldown_429 / cooldown_5xx 设成 > 0 时，改为
                    # 「把这个账号冻结 N 秒，换下一个」；0（默认）保持旧行为：直接上抛。
                    if self._cool_down(uid, exc, channel):
                        break
                    raise
                except BaseException:
                    # 取消 / 非 PlatformError 的意外异常：同样要把名额还回去。
                    release()
                    raise
                if channel == 'agent_v3':
                    # 只有 agent-v3 真正答完（到返回 PlatformChat 这一步）才进入
                    # 优先窗口；流中途断掉不算成功，由 gateway 另行记账。
                    self._v3_hold[uid] = time.time()
                    self._v3_blocked.pop(uid, None)
                elif self._v3_hold.get(uid):
                    # 普通通道（solo / chat）恢复可用：退出优先窗口。
                    self._v3_hold.pop(uid, None)
                if channel in ('chat', 'solo') and channel != preferred:
                    self._routes[model] = channel
                self._last_used[uid] = time.time()
                # 换号成功后改绑：否则这个会话每轮都会先撞一次坏号。
                if affinity:
                    self._affinity.bind(affinity, uid)
                if result.stream is None:
                    release()
                    return result
                # 流式：名额要占到流关闭。把释放挂在外层 closer 上，客户端断开
                # （`PlatformChat.aclose`）也会走到。
                inner = result.closer

                async def closer() -> None:
                    try:
                        if inner is not None:
                            await inner()
                    finally:
                        release()

                result.closer = closer
                return result
        # 试过的号都不可用：解绑，下一轮重新按权重选，不继续撞同一个坏号。
        if affinity:
            self._affinity.unbind(affinity)
        raise last_error or PlatformError('Trae 账号均不可用', status=503,
                                          code='no_account')

    # ── 账号调度参数（权重）──────────────────────────────
    def set_account_options(self, account_id: str, *, weight=None,
                            concurrency=None) -> dict:
        """只改调度参数，不动凭据。

        并发是**平台设置里的「单账号并发」**（`platforms.trae.max_in_flight`），
        对所有账号同样生效；不提供逐账号的并发覆盖——同一个数字才是「保护
        每个账号」的口径，逐账号填写只会让配置散落在几十个文件里。
        """
        if concurrency is not None:
            raise PlatformError(
                'Trae 的并发在「平台设置」里按单账号统一配置，不支持逐账号设置',
                status=400, code='unsupported_option')
        if weight is None:
            raise PlatformError('没有要修改的项', status=400, code='nothing_to_update')
        try:
            return store.set_weight(account_id, weight)
        except FileNotFoundError as exc:
            raise PlatformError('账号不存在', status=404,
                                code='account_not_found') from exc
        except ValueError as exc:
            raise PlatformError(str(exc), status=400, code='invalid_weight') from exc

    def set_account_disabled(self, account_id: str, disabled: bool,
                             reason: str = '') -> dict:
        """临时冻结 / 恢复：只改账号文件里的调度位，不动凭据。"""
        try:
            return store.set_disabled(account_id, bool(disabled), reason)
        except FileNotFoundError as exc:
            raise PlatformError('账号不存在', status=404,
                                code='account_not_found') from exc
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account_state') from exc

    def set_account_checkin_only(self, account_id: str, enabled: bool) -> dict:
        """只把账号从推理选号池里摘出去，签到与平台任务照常。"""
        try:
            return store.set_checkin_only(account_id, bool(enabled))
        except FileNotFoundError as exc:
            raise PlatformError('账号不存在', status=404,
                                code='account_not_found') from exc
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account_state') from exc

    def set_account_cooling(self, account_id: str, until: float,
                            reason: str = '') -> dict:
        try:
            return store.set_cooling(account_id, until, reason)
        except FileNotFoundError as exc:
            raise PlatformError('账号不存在', status=404,
                                code='account_not_found') from exc
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_cooling') from exc

    def set_account_proxy(self, account_id: str, proxy: str) -> dict:
        """给账号绑定出口线路（空串 = 跟随号池，`__direct__` = 强制直连）。

        线路是否存在的校验在路由层（`config.account_proxy`）做完，这里只落盘；
        出错只可能是账号文件读不到 / 写不进。
        """
        try:
            return store.set_proxy(account_id, proxy)
        except FileNotFoundError as exc:
            raise PlatformError('账号不存在', status=404,
                                code='account_not_found') from exc
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account_state') from exc

    def clear_account_cooling(self, account_id: str) -> dict:
        try:
            return store.clear_cooling(account_id)
        except FileNotFoundError as exc:
            raise PlatformError('账号不存在', status=404,
                                code='account_not_found') from exc
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_cooling') from exc

    def invalidate_limit(self) -> None:
        """单账号并发上限改了之后立刻生效，不用等 5 秒缓存。"""
        self._limiter.invalidate()

    # ── 每请求实扣积分（面板「实扣积分模式」/ TF_TRAE_CREDIT_METER）──
    async def _meter_start(self, account: dict) -> _CreditMeter | None:
        """请求前准备计量凭据；这次不做归属时返回 None。

        两种口径（面板的 `credit_meter` 或 `TF_TRAE_CREDIT_METER` 的取值决定）：

        · `delta`（`1/true/on`）：前后各查一次账户累计求增量。**要抢一把账号
          级锁**，并发在途时分不清归属，只能跳过后来的请求。
        · `detail`：给这次请求生成一个 `session_id`，结束后按它去「用量明细」
          （`query_user_usage_group_by_session`，`usage_type=7`）里取这一条的
          `amount_float`。**并发安全**，而且是上游逐条的扣费记录；实测落账是
          同步的（流结束后首查即中），所以这里**不查基线、不抢锁**，请求前
          零上游开销。
        """
        mode = runtime_settings.credit_meter(self.name)
        if not mode:
            return None
        if str(mode).strip().lower() == 'detail':
            # 明细模式：只要一个会话号，请求前不打任何上游接口。
            return _CreditMeter(None, None, secrets.token_hex(12),
                                int(time.time()) - 2)
        uid = str(account.get('uid') or '')
        token: object = object()
        if uid and self._metering.get(uid):
            return None
        if uid:
            self._metering[uid] = token
        try:
            before = await client.fetch_consumed(account)
        except PlatformError:
            before = None
        if before is None:
            self._release_meter(uid, token)
            return None
        # 往前留 2 秒：真发出去时上游记的是服务端收到的时刻。
        return _CreditMeter(token, before, None, int(time.time()) - 2)

    def _release_meter(self, uid: str, token: object | None) -> None:
        """只释放自己那把锁（并发下 A 的收尾不能删掉 B 的锁）。"""
        if uid and token is not None and self._metering.get(uid) is token:
            self._metering.pop(uid, None)

    async def _meter_finish(self, account: dict, meter: _CreditMeter | None,
                            usage: dict | None) -> None:
        """请求结束后把本次实付积分写进 `usage.credit`（网关据此记账）。

        `usage` 是 `StreamState.usage` 同一个 dict：非流式时它已经被塞进返回体，
        流式时网关在流结束后才读它——两种形态都能带上这个值。

        明细模式：**一次**查询（内部最多 3 次极短重试，合计 <1 秒），没有基线
        也就没有增量兜底——查不到就不写，宁可这一条空着也不写个错的。
        增量模式：查一次累计，与基线相减。
        """
        if meter is None:
            return
        uid = str(account.get('uid') or '')
        credit: float | None = None
        try:
            if meter.session_id:
                row = await client.fetch_request_credit(account, meter.session_id,
                                                        meter.started)
                if row:
                    value = row.get('amount_float')
                    if isinstance(value, (int, float)) and not isinstance(value, bool):
                        credit = round(float(value), 6)
            elif meter.before is not None:
                after = await client.fetch_consumed(account)
                if after is not None and after >= meter.before:
                    delta = round(after - meter.before, 4)
                    if delta > 0:
                        credit = delta
            if credit is not None and credit >= 0 and usage is not None:
                usage['credit'] = credit
        except PlatformError:
            pass
        finally:
            self._release_meter(uid, meter.token)

    def _meter_abort(self, account: dict, meter: _CreditMeter | None) -> None:
        """请求在拿到流之前就失败时，把计量锁释放掉。"""
        if meter is not None:
            self._release_meter(str(account.get('uid') or ''), meter.token)

    async def _chat_once(self, account: dict, model: str, body: dict,
                         wrapper_model: str, *, channel: str,
                         request_timeout: float, idle_timeout: float,
                         session_scope: str = '') -> PlatformChat:
        # 这次实际用的是哪个版本的账号：统计/日志必须按它归档，而不是按模型名
        # ——`trae/<model>` 没有 `global:` 前缀，按名字只会永远落到国内版。
        realm = _db_realm(account.get('realm'))
        # 协议兼容开关一次读全（面板优先，未设置时沿用 TF_TRAE_* 环境变量）。
        flags = runtime_settings.protocol_switches(self.name)
        # 判断依据是**客户端**声明了什么：关掉工具透传（`native_tools`）
        # 之后 body 里已经没有 tools，但客户端这一轮仍然在有工具的前提下对话，
        # 正文里的调用照样该还原。
        declared_tools = bool(body.get('tools'))
        # 标签形态的还原需要「客户端到底声明了哪些工具」当白名单；要在
        # `native_tools` 剥掉 body 之前取。
        rescue_names = client.tool_names(body.get('tools')) if declared_tools else []
        if not flags['native_tools']:
            # 总开关：确认上游行为变化后可以整体关掉工具透传，不必回滚代码。
            # 历史里的工具痕迹仍会折成正文（那是模型能看懂的纯文本，不属于
            # 这条通道的「工具字段」）。
            body = {key: value for key, value in body.items()
                    if key not in ('tools', 'tool_choice')}
        meter = await self._meter_start(account)
        session_id = meter.session_id if meter is not None else None
        # 两个请求体构造函数都要拿这三个开关：solo 还多一个输出预算默认值。
        build_flags = {
            'session_id': session_id,
            'protocol_hint': flags['tool_protocol_hint'],
            'reasoning_effort': flags['reasoning_effort'],
        }
        async def start_agent_v3(provider: str | None = None):
            try:
                payload = await agent_v3.build_task_body(
                    account, body, agent_v3.resolve_model_key(model),
                    effort=(client.normalize_effort(
                                client.requested_effort(body))
                            if build_flags['reasoning_effort'] else None),
                    session_scope=session_scope,
                    explicit_session=client._explicit_solo_session(body) or None,
                    session_id=build_flags['session_id'],
                    provider=provider)
            except agent_v3.AgentV3Error as exc:
                raise PlatformError(str(exc), status=400,
                                    code='agent_v3_invalid') from exc
            except (RuntimeError, ValueError) as exc:
                raise PlatformError(
                    f'Trae agent 任务无法构造请求：{exc}',
                    status=502, code='agent_v3_failed') from exc
            except Exception as exc:  # noqa: BLE001 — 任务通道故障不能拖垮整次请求
                raise PlatformError(
                    f'Trae agent 任务无法构造请求：{exc}',
                    status=502, code='agent_v3_failed') from exc
            raw = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            try:
                response = await agent_v3.open_task(
                    account, raw, timeout=request_timeout)
            except PlatformError:
                # open_task 已按上游错误体归一（如 4011 access_rejected），
                # 保留状态码与业务码交给外层选路逻辑。
                raise
            except agent_v3.AgentV3Error as exc:
                raise PlatformError(str(exc), status=502,
                                    code='agent_v3_unreachable') from exc
            except Exception as exc:  # noqa: BLE001 — 任务通道故障不能拖垮整次请求
                raise PlatformError(
                    f'Trae agent 任务请求失败：{exc}',
                    status=502, code='agent_v3_failed') from exc
            events = agent_v3.iter_chat_events(
                response,
                allowed_names=(rescue_names if declared_tools else ()),
                idle_timeout=idle_timeout)
            return payload, response, events

        try:
            retry_v3 = channel == 'agent_v3'
            route_key = agent_v3.resolve_model_key(model)
            custom_provider = self._custom_providers.get(route_key)
            custom_probe = False  # 本次是否是新探出来的 provider（成功后才记住）
            custom_tried = False  # 本次是否已经换过自定义模型形态
            prefetched: list[tuple[str, Any]] = []
            while True:
                if channel == 'solo':
                    payload = client.build_solo_body(
                        model, body.get('messages'), body,
                        max_tokens=runtime_settings.solo_max_tokens(self.name),
                        session_scope=session_scope,
                        **build_flags)
                    response = await client.open_solo_chat(
                        account, payload, timeout=request_timeout)
                    events = client.iter_solo_events(response,
                                                     idle_timeout=idle_timeout)
                elif channel == 'agent_v3':
                    payload, response, events = await start_agent_v3(
                        custom_provider)
                else:
                    payload = client.build_chat_body(model, body.get('messages'), body,
                                                     **build_flags)
                    response = await client.open_chat(
                        account, payload, timeout=request_timeout)
                    events = client.iter_events(response, idle_timeout=idle_timeout)
                stream = bool(body.get('stream'))

                # 先读到第一个「有效」帧：上游的鉴权/风控错误通常就在最前面，
                # 中间可能夹着 metadata / task_created 之类的 bookkeeping 帧。
                # 此时还没向客户端写任何字节，可以干净地改成 JSON 错误体，或
                # 在 agent-v3 上轮换 conversation_id 重试一次。
                prefetched = []
                first = None
                while True:
                    try:
                        item = await events.__anext__()
                    except StopAsyncIteration:
                        break
                    if item[0] == 'metadata':
                        prefetched.append(item)
                        continue
                    first = item
                    break
                if first is not None and first[0] == 'error':
                    await response.aclose()
                    # 上游按「预置配置名」查不到这个模型（4023 model config
                    # not found）：新模型（glm-5.3 / glm-5.4 / kimi-k3 /
                    # qwen4-max …）没被登记成预置配置，换通道没用，得改走
                    # 「自定义模型」形态（is_custom_model + provider）。
                    if (channel == 'agent_v3' and not custom_tried
                            and agent_v3.is_model_config_missing(first[1])):
                        custom_tried = True
                        provider = await agent_v3.custom_provider_for(
                            account, route_key)
                        if provider and provider != custom_provider:
                            custom_provider = provider
                            custom_probe = True
                            continue
                    if (retry_v3 and chatmod.is_endpoint_error(first[1])
                            and not chatmod.is_access_rejected_error(first[1])):
                        retry_v3 = False
                        agent_v3.rotate_conversation(
                            body.get('messages'),
                            client._explicit_solo_session(body) or None,
                            session_scope)
                        continue
                    raise chatmod.error_from_event(first[1])
                if first is not None:
                    prefetched.append(first)
                if custom_probe and custom_provider:
                    # 这次「自定义模型」形态真的出帧了：记住路由，下次直接走。
                    self._custom_providers[route_key] = custom_provider
                break
        except BaseException:
            self._meter_abort(account, meter)
            raise

        async def chained():
            for item in prefetched:
                yield item
            async for item in events:
                yield item

        state = chatmod.StreamState()
        # 只有客户端真的声明了 tools，正文里的调用才可能是「模型想调工具」；
        # 没声明工具的请求按纯文本处理，不做任何改写。
        rescue = flags['text_tool_rescue'] and declared_tools
        rescue_tags = rescue_names if (rescue and flags['text_tool_tags']) else ()
        tail_flags = {
            'degenerate_error': flags['degenerate_call_error'],
            'strict_end': flags['strict_stream_end'],
            'empty_output_error': flags['empty_output_error'],
        }
        if not stream:
            try:
                result = await chatmod.aggregate(
                    chained(), model=wrapper_model, state=state,
                    reasoning_as_content=flags['reasoning_as_content'],
                    text_tool_rescue=rescue, tool_names=rescue_tags,
                    strict_tail=flags['rescue_tail_strict'], **tail_flags)
            except BaseException:
                # 非流式在聚合阶段报错（含退化工具调用）也要释放计量锁，
                # 否则 delta 口径下这个账号会一直显示「有请求在途」。
                self._meter_abort(account, meter)
                raise
            finally:
                await response.aclose()
            await self._meter_finish(account, meter, state.usage)
            return PlatformChat(payload=result, usage=state.usage,
                                model=wrapper_model,
                                account_hint=str(account.get('uid') or ''),
                                realm=realm, error=state.error)

        generator = chatmod.translate(chained(), model=wrapper_model, state=state,
                                      reasoning_as_content=flags['reasoning_as_content'],
                                      text_tool_rescue=rescue, tool_names=rescue_tags,
                                      strict_tail=flags['rescue_tail_strict'],
                                      **tail_flags)

        if meter is not None:
            inner = generator

            async def metered():  # noqa: ANN202 —— 只有一个用途，不值得抽公共件
                """在流真正结束（或客户端断开）后再补一次积分查询。

                `usage` 要在**收尾时**才写：网关是流结束后才 `_record`，所以
                不会漏；客户端收到的末帧里没有这个值（它本来也拿不到扣费）。
                """
                try:
                    async for chunk in inner:
                        yield chunk
                finally:
                    try:
                        await inner.aclose()  # type: ignore[attr-defined]
                    finally:
                        await self._meter_finish(account, meter, state.usage)

            generator = metered()

        async def closer() -> None:
            try:
                await generator.aclose()  # type: ignore[attr-defined]
            finally:
                await response.aclose()
                self._meter_abort(account, meter)

        return PlatformChat(stream=generator, usage=state.usage, model=wrapper_model,
                            closer=closer, account_hint=str(account.get('uid') or ''),
                            realm=realm)


def backfill_realm_stats() -> dict:
    """一次性纠正历史上「国际版调用被记成国内版」的用量归属。

    成因：网关记 `realm` 时只按模型名前缀判（`global:`），而 Trae 的模型名是
    `trae/<model>`，永远不带前缀——国际版账号的调用因此全落进了国内版。
    修复后的新调用会带上实际账号的版本（`PlatformChat.realm`），这里只管旧数据。

    只跑一次（`SETTING_REALM_BACKFILL`）：修完之后的调用已经是对的，重复扫
    整张日志表只是拖慢启动。失败也不影响启动——统计暂时不准，但服务照常可用。
    """
    try:
        if db.get_setting(SETTING_REALM_BACKFILL, False):
            return {}
        pairs = []
        for account in store.list_accounts():
            uid = str(account.get('uid') or '').strip()
            if uid:
                pairs.append(('trae', uid, _db_realm(account.get('realm'))))
        result = db.reassign_platform_realms(pairs) if pairs else {}
        db.set_setting(SETTING_REALM_BACKFILL, True)
        return result
    except Exception as exc:  # noqa: BLE001 —— 旁路迁移，失败不该挡住启动
        logger.warning('Trae 历史用量版本归属回填失败: %s', exc)
        return {}


adapter = TraeAdapter()
