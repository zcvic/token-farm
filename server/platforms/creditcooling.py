"""账号积分耗尽冷却的统一标记与签到解锁。

各平台的积分冷却时长各不相同（Gateway 10 分钟、日额度类 1 小时、LobsterAI
12 小时……），这里只统一两件事：

  · **识别**：哪些失败属于「积分 / 额度耗尽」，不只是看 HTTP 402，也认各平台
    把额度错误包成 429 / 业务码的情况（如 Meoo 的 `credits_exhausted`、
    AStudio 的 `quota_exceeded`、Trae 4008 的 `quota_exceeded`）；
  · **标记**：写 `coolingReason` 时保留原有文案（既有界面与测试依赖其中的
    `402` / `额度` 等词），再追加一个稳定标记，供签到到账后精确解锁——
    只清积分冷却，绝不误清手动冻结、风控、刷新失败等其它冷却。

签到是否「确实到账」也由这里判定：`ok` 必须为真、不能是今日已签到
（`already=True`），要有正积分或平台明确回报本次领取成功。Discovery 首次
领取只回 `earned_credit=0, already=False, checked_in=True`，同样视为到账；
AutoClaw 的 `processing / claimed_amount=0` 等未到账结果则不解锁。
"""
from __future__ import annotations

import re
from typing import Any

from .base import PlatformAdapter
from . import platformbreaker

#: 追加在 `coolingReason` 末尾的稳定标记。修改这里会让旧账号记录无法解锁，
#: 所以只做追加、不做兼容别名。
QUOTA_COOLING_MARK = '[credit_exhausted]'

#: 额度 / 积分耗尽类错误码（小写比较）。覆盖 402 与平台把额度错误包成 429 /
#: 业务失败码的情况。
QUOTA_ERROR_CODES = frozenset({
    'quota_exceeded',
    'quota_exhausted',
    'model_quota_exhausted',
    'model_quota_exceeded',
    'insufficient_quota',
    'insufficient_credits',
    'credits_exhausted',
    'credit_exhausted',
    'insufficient_balance',
    'balance_insufficient',
    'not_enough_credits',
})

#: 明确的非积分错误码：即便状态码看起来像额度错误（例如某些平台把权限拒绝
#: 包装成 4xx / 429），也不能误标成积分冷却。
NON_QUOTA_ERROR_CODES = frozenset({
    'permission_denied',
    'model_rate_limited',
    'rate_limited',
    'rate_limit_exceeded',
    'account_busy',
    'login_expired',
    'session_invalid',
    'model_unavailable',
    'unsupported_model',
    'model_not_found',
})


def _text(value: object) -> str:
    return str(value or '').strip()


#: 错误文案里的额度耗尽提示。MoBook 等平台会把额度错误包在 HTTP 200 的
#: 业务信封 / 流内 error 帧里，单看状态码与 error.code 会漏掉。
QUOTA_MESSAGE_HINTS = (
    '额度不足', '余额不足', '积分不足', '墨滴不足', '额度用完', '额度用尽',
    '积分用完', '积分耗尽', '请充值', 'insufficient quota',
    'insufficient credit', 'insufficient balance', 'quota exceeded',
    'quota exhausted', 'credit exhausted', 'out of credit',
    'payment required', 'not enough credit',
)

_QUOTA_CODE_RE = re.compile(r'(?<!\d)1003(?!\d)')


def is_quota_message(value: object) -> bool:
    """错误文案是否代表额度 / 积分耗尽（兼容中文与英文提示）。"""
    text = _text(value)
    if not text:
        return False
    low = text.casefold()
    if any(hint.casefold() in low for hint in QUOTA_MESSAGE_HINTS):
        return True
    return bool(_QUOTA_CODE_RE.search(text))


def is_quota_failure(exc: object) -> bool:
    """该失败是否代表「账号积分 / 额度耗尽」。

    `PlatformError` 的 `status == 402` 是通用口径；此外按错误码识别各平台
    的额度类错误（例如 429 `quota_exceeded` / `credits_exhausted`）。
    显式风控 / 限流 / 权限错误码直接排除，避免误冷却。
    """
    code = _text(getattr(exc, 'code', '')).lower()
    if code in QUOTA_ERROR_CODES:
        return True
    if code in NON_QUOTA_ERROR_CODES:
        return False
    try:
        status = int(getattr(exc, 'status', 0) or 0)
    except (TypeError, ValueError):
        status = 0
    return status == 402


def quota_cooling_reason(base: object) -> str:
    """给额度冷却原因追加统一标记；保留原本文案以兼容既有展示 / 断言。"""
    text = _text(base) or 'quota exhausted'
    if QUOTA_COOLING_MARK in text:
        return text[:200]
    return f'{text} {QUOTA_COOLING_MARK}'[:200]


def is_quota_cooling(reason: object) -> bool:
    """`coolingReason` 是否是积分耗尽冷却（而非手动冻结 / 风控 / 刷新失败）。"""
    return QUOTA_COOLING_MARK in _text(reason)


def _num(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def checkin_credit_arrived(result: object) -> bool:
    """签到结果是否代表「本次确实获得了积分 / 权益并到账」。

    兼容任务面板返回 `{ok, checkin: {...}}` 的包装形状。排除：

      · 失败 / 今日已签到（`already=True`）；
      · 处理中 / 未确认（`claimed=False`、`claimed_amount<=0`、
        `checked_in=False` 且没有正积分、处理中文案）；
      · 只返回成功但没有到账证据的结果。

    Discovery 首次领取比较特殊：上游不回具体数额，只回
    `ok=True, checked_in=True, already=False, earned_credit=0`，按到账处理。
    """
    if not isinstance(result, dict):
        return False
    data: dict[str, Any] = result
    nested = data.get('checkin')
    if isinstance(nested, dict):
        # 任务面板外层 ok 表示「这次任务调用本身成功」，签到结果看内层。
        if data.get('ok') is False:
            return False
        data = nested

    if data.get('ok') is not True:
        return False
    if data.get('already') is True:
        return False
    if data.get('claimed') is False:
        return False

    status = _text(data.get('status') or data.get('claim_status')).lower()
    if status in ('processing', 'pending', 'claiming', 'failed', 'error'):
        return False

    message = _text(data.get('message'))
    if any(token in message for token in (
            '处理中', '正在处理', '稍后到账', '未确认', '未到账',
            '失败', '没有可领取', '不支持签到', '没有每日签到',
            '没有可用的签到', '没有签到', '尚未开放', '不可领取')):
        return False

    claimed_amount = None
    if 'claimed_amount' in data:
        claimed_amount = _num(data.get('claimed_amount'))
        if claimed_amount is None or claimed_amount <= 0:
            return False

    # 任务面板的签到快照里 `earned_credit` 可能是历史累计，本轮实际到账看
    # `earned_this_run`；有它时只信它，避免把上次的奖励当成本次到账，也不
    # 再退回 `checked_in=True` 误判（例如本轮 0 积分、只是面板上的旧签到状态）。
    if 'earned_this_run' in data:
        amount = _num(data.get('earned_this_run'))
        if amount is not None and amount > 0:
            return True
        if claimed_amount is not None and claimed_amount > 0:
            return True
        return False
    for key in ('earned_credit', 'reward', 'earned'):
        value = _num(data.get(key))
        if value is not None and value > 0:
            return True
    if claimed_amount is not None and claimed_amount > 0:
        return True

    # 没有正数金额时，只有「明确回报本次领取成功」的平台才放行。排除处理中
    # / 未确认文案，避免把未到账响应当成到账。
    if data.get('checked_in') is True:
        return True
    return False


def _capable_clear(adapter: object) -> bool:
    """适配器是否真的实现了账号冷却清除（不是基类默认的 unsupported）。"""
    cls = type(adapter)
    method = getattr(cls, 'clear_account_cooling', None)
    base = getattr(PlatformAdapter, 'clear_account_cooling', None)
    return callable(method) and method is not base


def clear_credit_cooling(adapter: object, account_id: object) -> bool:
    """若该账号当前是积分冷却，则清除它；其它冷却保持不动。

    返回是否真的清除了冷却。没有冷却存储能力的平台（qoder / workbuddy /
    combo）或读不到账号时安静返回 False。
    """
    uid = _text(account_id)
    if not uid or adapter is None or not _capable_clear(adapter):
        return False
    list_accounts = getattr(adapter, 'list_accounts', None)
    if not callable(list_accounts):
        return False
    try:
        accounts = list_accounts()
    except Exception:  # noqa: BLE001 —— 解锁是签到后的尽力动作，不拖垮签到结果
        return False
    target = None
    for account in accounts if isinstance(accounts, list) else []:
        if isinstance(account, dict) and _text(account.get('uid')) == uid:
            target = account
            break
    if target is None:
        return False
    reason = target.get('cooling_reason')
    if reason is None:
        reason = target.get('coolingReason')
    if not is_quota_cooling(reason):
        return False
    try:
        adapter.clear_account_cooling(uid)  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 —— 同上
        return False
    return True


def maybe_clear_credit_cooling(adapter: object, account_id: object,
                               result: object) -> bool:
    """签到结果确实到账时清除该账号的积分冷却。

    同时解除该**平台**的熔断标记：积分到账意味着「整平台没额度」的前提已经
    不成立，继续把请求挡在外面只会让恢复晚一个 TTL。账号冷却清不掉（平台没有
    冷却存储，如 qoder / workbuddy）也照样解熔断——那是平台级状态，与单账号
    的冷却能力无关。
    """
    if not checkin_credit_arrived(result):
        return False
    try:
        name = str(getattr(adapter, 'name', '') or '').strip()
        if name:
            platformbreaker.clear_platform(name)
    except Exception:  # noqa: BLE001 —— 解熔断是尽力动作，不拖垮签到结果
        pass
    return clear_credit_cooling(adapter, account_id)
