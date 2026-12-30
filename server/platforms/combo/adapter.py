"""模型组合的适配器：把 `combo/<name>` 路由到真实成员平台。

## 为什么是一个「平台」

网关只认识「模型名 → 平台适配器」这一条路（见 `registry.route_model`）。
组合要能被调用，最省事也最一致的做法就是注册成一个平台：模型名变成
`combo/fast`，前缀解析、鉴权、记账全部沿用既有路径，不必在网关里加分支。

但它**不是真的平台**：没有账号、没有凭据、也没有自己的并发池。所以：

  · `ui_visible = False` —— 不出现在平台下拉与账号页；
  · 账号类方法一律抛 `combo_virtual`，而不是返回空列表（空列表会被读成
    「这个平台还没导入账号」，把配置问题说成数据问题）；
  · **不在这里加并发闸门**：每个成员适配器自己有限流（Trae 已实现），
    再加一层只会让两处上限互相掩盖。

## 失败切换

一次请求最多**真正打到上游 3 次**（含首选）。组合的意义是分摊积分，不是无限重试：
持续 5xx 时把每个成员都试一遍会让一次用户请求变成 N 次上游调用，既慢又可能
把成员平台一起打挂。**本地失败（没账号 / 并发已满）不占这 3 次预算**——它们没有
出网、不花积分，跳过它们的代价是零；否则「前几个成员都没配账号、后面一个健康」的
组合会永远回「全部失败」。
不可切换的错误（请求本身有问题，如参数非法 / 上下文超长）
原样抛出——换一个平台同样会失败，只会把真实原因换成一句笼统的「全部失败」。

失败过的成员会进入**短冷却**：冷却期内选路直接跳过它，不再每轮先撞一次。
冷却按连续失败次数指数退避，且**按原因分档封顶**——5xx / 429 封顶 10 分钟，
额度耗尽 30 分钟起、封顶 6 小时，凭据失效 1 小时起、封顶 6 小时；429 优先采用
上游给的 `retry_after`。成功的成员立即解除冷却。3 个以上成员时也必须有第三次
机会：只试两个成员会让「前两个故障、第三个健康」的组合持续 503。

**平台级熔断**：同一 `(平台, 版本)` 连续 3 次额度 / 凭据失败，或账号池预判为
「全部冷却」，就把整个平台标记为不可用一段时间（见 `platformbreaker`）。命中
时选路**在读账号池之前**跳过该平台的全部成员：不请求上游、不扫盘。标记落库，
重启后仍然生效；到期、签到确实到账、账号池恢复或管理员操作时解除。这是
WorkBuddy / Qoder 这类热路径拿不到账号池快照的成员唯一的保护。

## 会话粘性（prompt cache 亲和）

上游的提示词缓存按**账号/平台**隔离，同一段对话换成员就等于缓存全部作废；
而纯 SWRR 在等权两成员上几乎每轮换一次。所以第一个请求按权重选出成员后，
把「会话键 → 成员」钉住（默认 TTL 30 分钟，可通过平台设置
`platforms.combo.session_affinity` / `session_affinity_ttl` 关掉或调整时长），
后续同一会话直接复用，不再推进 SWRR 游标——否则一个长会话会把全局分配比例
带偏。新会话才参与加权选路，整体比例仍由权重决定。会话键的提取见
`services/session_affinity.affinity_key`（`prompt_cache_key` → 会话 id →
首条 user 消息哈希），显式键未命中时还会用 `content_key` 的内容指纹兜底。

**绑定的成员只是「暂时」不可用时（429 / 5xx），本次请求会切到别的成员，但
不改写绑定**：冷却结束后会话自动回到原成员。否则一次限流就会把这段对话永久
搬到另一个平台；等新平台再出一次故障又会搬一次，之前建立的缓存反复作废，
积分全花在重新读上下文上。只有凭据 / 模型确定不可用（401 / 403 / 404）或
连续失败达到阈值，才解除绑定并改绑到本次能成功的成员。
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import replace

from ... import keysvc
from ...services import capacity
from ...services import combo as combo_svc
from ...services import metrics
from ...services.session_affinity import (SessionAffinity, affinity_key,
                                          content_key)
from .. import platformbreaker
from .. import settings as runtime_settings
from ..base import (ChatContext, PlatformAdapter, PlatformChat, PlatformError)
from ..creditcooling import is_quota_failure
from ..registry import get as get_platform

logger = logging.getLogger('workbuddy.combo')

# 换一个成员**可能**成功的状态：凭据 / 模型下线 / 限流 / 配额耗尽 / 上游故障。
#
# 402 一定要在列表里：成员平台「积分用完」是组合最典型的分摊场景——一个成员
# 没额度了，换一个成员就能成。漏掉它会让整个组合在某个成员余额归零后持续
# 503，而实际上其它成员都健康。
_SWITCHABLE_STATUS = frozenset({401, 402, 403, 404, 408, 409, 425, 429})

# 换平台一定也失败的错误码：请求本身不合法（参数、上下文、不支持的字段）。
# 文档里明确这几种不切换，避免把确定性的 400 变成「全部失败」的 503。
_NO_SWITCH_CODES = frozenset({
    'invalid_request',
    'context_length_exceeded',
    'unsupported_parameter',
})

# 状态码是 4xx、但**换成员有意义**的错误码：平台不认识这个模型 id（各平台对
# 同一个模型的命名不同，成员配错或目录换了都会这样）、模型已下线。它们通常是
# 400 / 404，单看状态码会被当成「请求写错了」而原样抛出。
_MODEL_MISSING_CODES = frozenset({
    'unsupported_model',
    'model_not_found',
    # 上游新版本把 11102 / 14401（模型不存在）归请求级，回 400
    # `model_unavailable`。它对**这个成员**是确定性的，但换一个成员可能就有
    # 这个模型，所以必须当作可切换，而不是「请求写错了」原样抛出。
    'model_unavailable',
})
_SWITCHABLE_CODES = frozenset({
    *_MODEL_MISSING_CODES,
    'not_found',
    'quota_exceeded',
    'quota_exhausted',
    'login_expired',
    'session_invalid',
    'no_account',
})

# 确定「这个成员本身不可用」的状态：换一次不会好，继续探测只会白花积分。
# 402 不在里面：额度会恢复，只是不该在 15 秒后再撞一次（见 `_cool`）。
_PERMANENT_STATUS = frozenset({401, 403, 404})

# 一次请求最多**真正打到上游**几次（含首选）。
#
# 只有「发出了上游请求」的失败才占这个预算。成员在本地就失败的（没有可用账号、
# 并发已满）不占：它们没有出网、不花积分，跳过它们的代价是零。把这类失败也
# 算进预算会让「前几个成员都没配账号、后面有一个健康」的组合永远回「全部失败」
# ——最典型的就是 minimax / raccoon 没导入账号、dumate 被限流，而 trae 好好的，
# 却因为排在前 3 之外从没被试过。
MAX_ATTEMPTS = 3

# 在**本地**就失败、没有打到上游的错误码：只冷却，不占上面的尝试预算。
#   · no_account    —— 账号池里没有可用账号（要用户去导入，等不来）；
#   · account_busy  —— 单账号并发已满（换一个成员立刻就可能空出来）。
# 它们都没有出网、不花积分，跳过它们的代价是零。
_FREE_CODES = frozenset({'no_account', 'account_busy'})

# 上面这些里**等一会儿也没用**的：只有用户去导入账号才能恢复。它们的冷却很短，
# 但绝不能当成「稍后重试就好」回给客户端——那样客户端会每 15 秒空转一次。
# `account_busy` 不在此列：并发腾出来后重试是对的，它的 Retry-After 有指导意义。
_NO_RETRY_CODES = frozenset({'no_account'})

# 成员冷却（秒）：连续失败按 2 的幂退避。**按失败原因分档封顶**——额度耗尽
# 与凭据失效不是「等一会儿就好」，用 10 分钟的旧上限会变成每 10 分钟撞一次、
# 永远不停（见模块 docstring 的「失败切换」）。
_COOLDOWN_START = 15.0            # 5xx / 超时 / 网络类
_COOLDOWN_MAX = 600.0             # 5xx / 429 类的封顶
_COOLDOWN_RATE_LIMIT = 30.0       # 429：通常要等配额窗口
_COOLDOWN_QUOTA = 30 * 60.0       # 402 / 额度耗尽：30 分钟起
_COOLDOWN_QUOTA_MAX = 6 * 3600.0  # 额度一般要等签到或人工充值
_COOLDOWN_AUTH = 60 * 60.0        # 401 / 403 / 404：凭据或模型确定不可用
_COOLDOWN_AUTH_MAX = 6 * 3600.0
# 绑定的成员连续失败到这个次数，认为它对当前会话已不可用：允许改绑，
# 避免「每轮探测一次坏成员 → 换走 → 冷却结束再探测」的长期抖动。
_BREAK_AFTER = 3

# 本地失败 `account_busy`（单账号并发已满）的冷却：并发通常几秒内就腾出来，
# 不该和 5xx 一样固定冻结 15 秒。按连续失败次数短退避，封顶 5 秒。
_COOLDOWN_BUSY = 3.0
_COOLDOWN_BUSY_MAX = 5.0

# ── 平台级熔断（方案 B）────────────────────────────────────
#
# 成员冷却只在一段短时间、单个「平台/模型」上生效。额度耗尽 / 账号全部冷却
# 往往要等到签到或账号冷却到期，而且同一平台可能挂了好几个模型成员。这里
# 用 `platformbreaker` 记一条**平台级**标记：命中时整平台在选路前被跳过，
# 不请求上游、不扫账号池；到期 / 签到到账 / 池恢复 / 管理员操作时解除。
#
# 连续额度失败达到阈值才标记：单个成员调错模型（400）不该把健康平台一起停掉。
_PLATFORM_FAIL_THRESHOLD = 3
_PLATFORM_FAIL_WINDOW = 30 * 60.0   # 超过这么久没再失败就重新计数
_PLATFORM_QUOTA_TTL = 30 * 60.0     # 额度耗尽默认标记 30 分钟
_PLATFORM_QUOTA_TTL_MAX = 6 * 3600.0
_PLATFORM_BLOCK_MIN = 60.0
_PLATFORM_BLOCK_MAX = 6 * 3600.0
_PLATFORM_BLOCK_DETAIL = {
    'quota': '平台额度耗尽',
    'auth': '平台凭据不可用',
}
# 账号池快照的跨请求短缓存（秒）。容量预判在**每个组合请求**上都要跑，
# 文件型平台每次读盘、Qoder 每次走本地网关 HTTP；短 TTL 足以避免同一波
# 请求重复扫盘，又不会让刚停用/冷却的账号长时间不可见。
_POOL_CACHE_TTL = 2.0

# 选路现场（`request_logs.combo_route`）的截断：只用于展示，条数 / 文本都封顶，
# 避免成员很多或上游报错很长时把一条日志行放大。失败原因本身已含成员名。
_ROUTE_MAX_ITEMS = 16
_ROUTE_MAX_TEXT = 200


# 账号池可用性状态：只有 `available` / `unknown` 会被选路放行。
#   · no_accounts  —— 该成员账号池（按版本过滤后）一个账号都没有；
#   · all_cooling  —— 有账号但全部处于冷却（签到到账 / 到期后恢复）；
#   · unavailable  —— 有账号但全被停用 / 仅签到 / 熔断 / 并发占满等。
_AVAIL_AVAILABLE = 'available'
_AVAIL_UNKNOWN = 'unknown'
_AVAIL_NO_ACCOUNTS = 'no_accounts'
_AVAIL_ALL_COOLING = 'all_cooling'
_AVAIL_UNAVAILABLE = 'unavailable'
_UNAVAILABLE_STATES = frozenset({
    _AVAIL_NO_ACCOUNTS, _AVAIL_ALL_COOLING, _AVAIL_UNAVAILABLE,
})
_AVAIL_DETAILS = {
    _AVAIL_NO_ACCOUNTS: '账号池无账号',
    _AVAIL_ALL_COOLING: '账号全部冷却',
    _AVAIL_UNAVAILABLE: '账号池无可用账号',
}


def _account_cooling_until(account: dict, now_epoch: float) -> float | None:
    """账号冷却截止时刻：未冷却返回 0；冷却中但不知道何时到期返回 None。"""
    until = account.get('cooling_until')
    if until is None:
        until = account.get('coolingUntil')
    try:
        value = float(until)
    except (TypeError, ValueError):
        value = 0.0
    if value > now_epoch:
        return value
    if account.get('cooling') is True:
        return None
    return 0.0


def _load_pool_accounts(adapter, platform_name: str) -> list[dict] | None:
    """同步读取一个成员的账号池快照；失败/不支持返回 None（按未知放行）。

    先问 `has_accounts_hint()`（不联网的廉价判断）：Qoder 这类内置网关平台，
    直接 `list_accounts()` 会把网关进程拉起来；没有账号时热路径不该有这种
    副作用。真正调用放在工作线程里（见 `ComboAdapter._prime_pool_accounts`）。
    """
    hint = getattr(adapter, 'has_accounts_hint', None)
    if callable(hint):
        try:
            if not hint():
                return []
        except Exception as exc:  # noqa: BLE001 —— 提示失败按未知继续
            logger.debug('combo 容量预判：平台 %s has_accounts_hint 失败：%s',
                         platform_name, exc)
    list_accounts = getattr(adapter, 'list_accounts', None)
    if not callable(list_accounts):
        return None
    try:
        return list_accounts()
    except Exception as exc:  # noqa: BLE001 —— 容量预判失败按未知放行
        logger.debug('combo 容量预判：平台 %s 账号列表不可用：%s',
                     platform_name, exc)
        return None


def _member_realm(member: dict, adapter) -> str:
    """成员的实际版本（db 口径 `cn` / `global`）；不分版本或判定不出返回空串。

    平台熔断按 `(平台, 版本)` 归档，所以这一步必须与 `_member_availability`
    里的版本过滤同口径：两者不一致会让「标记一个版本、跳过另一个版本」。
    """
    if adapter is None or not getattr(adapter, 'realm_aware', False):
        return ''
    realm = str(member.get('realm') or '').strip()
    if realm:
        return realm
    try:
        return str(adapter.realm_of_model(str(member.get('model') or ''))
                   or '').strip()
    except Exception:  # noqa: BLE001 —— 判定失败按「不分版本」处理
        return ''


def _member_availability(member: dict, accounts_cache: dict,
                         now_epoch: float | None = None
                         ) -> tuple[str, str, float | None, str]:
    """成员账号池可用性：`(状态, 说明, 预计恢复秒数, 版本)`。

    只对本地账号池型成员判定（复用 `services/capacity.py` 口径）。以下情况
    一律返回 `unknown` 放行，**不误杀**：

      · WorkBuddy 成员（`routable=False`）：账号在密钥绑定的上游池，热路径上
        拿不到 `/status` 快照；
      · 组合嵌套成员（平台为 combo）：避免递归；
      · 适配器读账号列表失败 / 不支持（没有 `list_accounts`）。

    `accounts_cache` 是本次请求内的平台 → 账号列表缓存；组合适配器会在进入
    选路前用跨请求短缓存预加载它（`_prime_pool_accounts`），这里直接复用。
    返回的版本供调用方归档平台熔断标记；unknown 时也尽量给出。
    """
    platform_name = str(member.get('platform') or '').strip().lower()
    model = str(member.get('model') or '').strip()
    adapter = get_platform(platform_name) if platform_name else None
    realm = _member_realm(member, adapter)
    if not platform_name or not model:
        return _AVAIL_UNKNOWN, '', None, realm
    if adapter is None or getattr(adapter, 'name', '') == 'combo':
        return _AVAIL_UNKNOWN, '', None, realm
    if not getattr(adapter, 'routable', True):
        return _AVAIL_UNKNOWN, '', None, realm
    list_accounts = getattr(adapter, 'list_accounts', None)
    if not callable(list_accounts):
        return _AVAIL_UNKNOWN, '', None, realm
    if platform_name not in accounts_cache:
        accounts_cache[platform_name] = _load_pool_accounts(adapter, platform_name)
    accounts = accounts_cache[platform_name]
    if not isinstance(accounts, list):
        return _AVAIL_UNKNOWN, '', None, realm
    now_epoch = time.time() if now_epoch is None else now_epoch
    matching = [a for a in accounts
                if isinstance(a, dict)
                and capacity.account_matches_realm(a, realm or None)]
    if not matching:
        return (_AVAIL_NO_ACCOUNTS, _AVAIL_DETAILS[_AVAIL_NO_ACCOUNTS],
                None, realm)
    model_available, _pool_available = capacity.platform_counts(
        matching, now=now_epoch)
    if model_available > 0:
        return _AVAIL_AVAILABLE, '', None, realm
    # 没有任何可用账号：区分「全部冷却」与「全被停用 / 并发占满等」。
    all_cooling = True
    waits: list[float] = []
    for account in matching:
        until = _account_cooling_until(account, now_epoch)
        if until == 0.0:
            all_cooling = False
            break
        if until is not None and until > now_epoch:
            waits.append(until - now_epoch)
    if all_cooling:
        wait = max(1.0, min(waits)) if waits else None
        return (_AVAIL_ALL_COOLING, _AVAIL_DETAILS[_AVAIL_ALL_COOLING],
                wait, realm)
    return _AVAIL_UNAVAILABLE, _AVAIL_DETAILS[_AVAIL_UNAVAILABLE], None, realm


def _member_has_capacity(member: dict, accounts_cache: dict) -> bool | None:
    """兼容旧口径的布尔包装：`True` 有可用账号 / `False` 明确不可用 / `None` 未知。"""
    state, _detail, _wait, _realm = _member_availability(member, accounts_cache)
    if state == _AVAIL_UNKNOWN:
        return None
    return state == _AVAIL_AVAILABLE


def _route_snapshot(reason: str, chosen: dict | None,
                    attempts: list[dict], failures: list[str],
                    cooling: list[str],
                    skipped: list[dict] | None = None) -> dict:
    """把这次选路压成一小段可入日志的 JSON。

    字段口径（日志页原样展示，不做二次推断）：
      · `reason`    —— 初选依据：`pinned`（粘性命中）/ `pinned-cooling`
                       （粘性成员在冷却，本次临时切走）/ `pinned-unavailable`
                       （粘性成员被账号池可用性判定跳过，本次临时切走）/
                       `weighted`（新会话加权）/ `realm`（全部成员被密钥版本
                       限制过滤，未发出任何上游请求）；
      · `chosen`    —— 初选成员（不是最终去向：最终去向看 `attempts` 与日志
                       `mapped_model`）；为空表示一个候选都没有；
      · `attempts`  —— 实际尝试顺序（含初选）。末个不是 `chosen` 即发生了切换；
      · `failures`  —— 尝试失败的成员与原因，按发生顺序；
      · `cooling`   —— 本次选路时被跳过的冷却成员；
      · `skipped`   —— 选路阶段被跳过的成员与原因（账号池无账号 / 全部冷却 /
                       无可用账号 / 成员冷却 / 平台熔断中 / 密钥版本不匹配）。

    `switched` 单独给一个布尔：日志页只读它就能标出「这次是故障切换」，
    不必两处比对。
    """
    chosen_key = combo_svc.member_key(chosen) if chosen else ''
    attempt_keys = [combo_svc.member_key(m) for m in attempts][:_ROUTE_MAX_ITEMS]
    skipped_items = [
        {'member': str(item.get('member') or '')[:_ROUTE_MAX_TEXT],
         'reason': str(item.get('reason') or '')[:_ROUTE_MAX_TEXT],
         'detail': str(item.get('detail') or '')[:_ROUTE_MAX_TEXT]}
        for item in (skipped or [])[:_ROUTE_MAX_ITEMS]
        if isinstance(item, dict)
    ]
    return {
        'v': 1,
        'reason': reason,
        'chosen': chosen_key,
        'switched': bool(attempt_keys and attempt_keys[-1] != chosen_key),
        'attempts': attempt_keys,
        'failures': [str(x)[:_ROUTE_MAX_TEXT] for x in failures[:_ROUTE_MAX_ITEMS]],
        'cooling': cooling[:_ROUTE_MAX_ITEMS],
        'skipped': skipped_items,
    }


def _switchable(exc: PlatformError) -> bool:
    """这个失败换一个成员还值得再试吗？"""
    if exc.code in _NO_SWITCH_CODES:
        return False
    if exc.code in _SWITCHABLE_CODES:
        return True
    return exc.status in _SWITCHABLE_STATUS or exc.status >= 500


def _outcome_failure(outcome: PlatformChat) -> PlatformError | None:
    """成员**返回**的错误状态码 → 一次可切换的失败。

    适配器契约要求失败抛 `PlatformError`，但 WorkBuddy 成员走的是与直连相同的
    反代路径：上游 4xx/5xx 被 `wbforward` 原样包进 `PlatformChat(status=...)`
    返回，而不是抛异常。组合原先只看 `outcome.model`，于是 429 / 503 被当成
    成功——清冷却、写粘性绑定、把错误直接回给客户端，**永远不会换成员**。
    单账号平台被限流后一直撞同一个平台，根因就在这里。

    只在 `status >= 400` 时判定：`error` 非空但状态是 200 的是「有正文的
    半截流」（例如 Trae 的截断响应），不能当失败丢掉。
    """
    if outcome.status < 400:
        return None
    payload = outcome.payload if isinstance(outcome.payload, dict) else None
    err = payload.get('error') if payload else None
    message = ''
    code = ''
    if isinstance(err, dict):
        message = str(err.get('message') or err.get('msg') or '').strip()
        code = str(err.get('code') or err.get('type') or '').strip()
    elif isinstance(err, str):
        message = err.strip()
    if not message:
        message = str(outcome.error or '').strip()
    if not message:
        message = f'成员返回 HTTP {outcome.status}'
    return PlatformError(message, status=outcome.status,
                         code=code or 'upstream_error',
                         retry_after=outcome.retry_after,
                         payload=outcome.payload)


def _aggregate_failure(errors: list[PlatformError]) -> tuple[int, str]:
    """所有成员都失败时，回给客户端的状态码与错误码。

    默认 503（「稍后重试」）；但如果失败原因**一致**且更具体，就用它：

      · 全是 429 → 429 `combo_rate_limited`（带 Retry-After，客户端才知道等多久）
      · 全是 402 → 402 `combo_quota_exhausted`（额度耗尽，重试没用）
      · 全是 404 / 全是「模型不认识」→ 404 `combo_model_not_found`
      · 其余 → 503 `combo_all_failed`

    为什么值得区分：503 会被客户端当成「网关暂时抽风」而立刻重试，面对额度
    耗尽只会雪上加霜；而 429 不带 Retry-After 同样会引发立即重试。反过来，
    「所有成员都报模型不存在」是**配置问题**，回 503 会让人一直重试一个永远
    不会成功的请求。

    「模型不认识」不能只看 404：Loomy / DuMate 报的是 400 `unsupported_model`，
    只看状态码会漏成 503。所以同时认 `_MODEL_MISSING_CODES`——它们表达的是同一
    件事（这个成员不认这个模型 id），与状态码无关。

    **不**把「全 401/403」翻成 403：那是成员侧的账号 / 凭据坏了，不是调用方的
    密钥无效。对客户端说 403 会让人去改一个没写错的 token，503 才是实话。
    """
    if not errors:
        return 503, 'combo_all_failed'
    statuses = {e.status for e in errors}
    codes = {e.code for e in errors}
    if statuses == {429}:
        return 429, 'combo_rate_limited'
    if statuses == {402}:
        return 402, 'combo_quota_exhausted'
    # 「模型不认识」不一定带 404：Loomy / DuMate 报的是 400 `unsupported_model`。
    # 只在 4xx 且错误码确实都是「模型/接口找不到」时才归到这一类，避免把
    # 「参数写错了」也报成模型不存在。
    if statuses == {404} or (
            statuses <= {400, 404}
            and codes <= _MODEL_MISSING_CODES | {'not_found'}):
        return 404, 'combo_model_not_found'
    return 503, 'combo_all_failed'


class ComboAdapter(PlatformAdapter):
    name = 'combo'
    label = '组合'
    # 虚拟平台：只借路由，不该出现在平台下拉 / 账号页。
    ui_visible = False

    def __init__(self) -> None:
        # 每个组合一份 SWRR 游标（成员键 → 当前权重）。进程内状态即可：
        # 重启后从 0 开始只影响第一批请求的分配顺序，不影响长期比例。
        self._currents: dict[str, dict[str, float]] = {}
        # 会话粘性：组合名 + 会话键 → 成员键。绑定表自带 TTL / 容量上限。
        self._affinity = SessionAffinity()
        # 成员级短冷却：(组合名, 成员键) → (恢复时间, 连续失败次数)。
        # 失败过的成员在一段时间内不参与选路，避免每次请求都先撞一次。
        self._cooldowns: dict[tuple[str, str], tuple[float, int]] = {}
        # 成员账号池上一次观测到的可用性状态：(组合名, 成员键) → state。
        # 账号池从不可用恢复为可用时清除该成员的进程内失败冷却（签到解锁、
        # 账号冷却到期、新增账号都能让下一请求立刻恢复）。
        self._availability: dict[tuple[str, str], str] = {}
        # 跨请求的账号池快照短缓存：平台名 → (适配器对象, 观测时刻, 账号列表)。
        # 键里记录适配器对象是为了测试/热替换时自动失效；TTL 见
        # `_POOL_CACHE_TTL`。存的是原始账号列表而不是可用性结论——同一平台
        # 可能被多个成员配成不同版本（realm），结论必须按成员再算。
        self._pool_accounts: dict[str, tuple[object, float, list[dict] | None]] = {}
        # 同一平台的并发冷启动去重（single-flight）：多个请求同时未命中缓存时
        # 只让一个去扫盘 / 打本地网关，其余等它填好缓存后直接复用。
        self._pool_locks: dict[str, asyncio.Lock] = {}
        # 平台级连续额度失败计数：(平台, 版本) → (次数, 最近一次单调时刻)。
        # 达到 `_PLATFORM_FAIL_THRESHOLD` 才写平台熔断；成功 / 非额度失败清零。
        self._platform_fails: dict[tuple[str, str], tuple[int, float]] = {}

    async def _prime_pool_accounts(self, member: dict,
                                   accounts_cache: dict) -> None:
        """把成员的账号列表预加载进本次请求的 `accounts_cache`。

        命中跨请求短缓存时零 I/O；未命中时把同步的 `list_accounts()` 放进
        工作线程，避免文件扫描 / Qoder 本地网关 HTTP 阻塞事件循环。
        """
        platform_name = str(member.get('platform') or '').strip().lower()
        model = str(member.get('model') or '').strip()
        if not platform_name or not model or platform_name in accounts_cache:
            return
        adapter = get_platform(platform_name)
        if adapter is None or getattr(adapter, 'name', '') == 'combo':
            return
        if not getattr(adapter, 'routable', True):
            return
        if not callable(getattr(adapter, 'list_accounts', None)):
            return

        def fresh(entry) -> bool:
            return (entry is not None and entry[0] is adapter
                    and time.monotonic() - entry[1] < _POOL_CACHE_TTL)

        entry = self._pool_accounts.get(platform_name)
        if fresh(entry):
            accounts_cache[platform_name] = entry[2]
            return
        lock = self._pool_locks.get(platform_name)
        if lock is None:
            lock = asyncio.Lock()
            self._pool_locks[platform_name] = lock
        async with lock:
            # 等锁期间可能已有别的请求填好缓存：再查一次，避免重复加载。
            entry = self._pool_accounts.get(platform_name)
            if fresh(entry):
                accounts_cache[platform_name] = entry[2]
                return
            try:
                accounts = await asyncio.to_thread(
                    _load_pool_accounts, adapter, platform_name)
            except Exception as exc:  # noqa: BLE001 —— 线程/执行器异常按未知放行
                logger.debug('combo 容量预判：平台 %s 异步读取失败：%s',
                             platform_name, exc)
                accounts = None
            self._pool_accounts[platform_name] = (
                adapter, time.monotonic(), accounts)
            accounts_cache[platform_name] = accounts

    # ── 会话粘性 ────────────────────────────────────────────
    def _binding(self, combo_name: str, key: str) -> str:
        # 同一会话键在不同组合里可以落不同成员，所以带组合名做命名空间。
        return f'{combo_name}\x00{key}'

    def _bound_member(self, combo_name: str, key: str,
                      members: list[dict]) -> dict | None:
        """取这个会话钉住的成员；成员已不在启用列表里则丢弃绑定。"""
        if not key:
            return None
        binding = self._binding(combo_name, key)
        bound = self._affinity.get(binding)
        if not bound:
            return None
        member = next((m for m in members
                       if combo_svc.member_key(m) == bound), None)
        if member is None:
            # 成员被停用或删掉了：留着绑定只会每次都白找一遍。
            self._affinity.unbind(binding)
        return member

    def _bind(self, combo_name: str, key: str, member: dict) -> None:
        if key:
            self._affinity.bind(self._binding(combo_name, key),
                                combo_svc.member_key(member))

    # ── 成员冷却 ────────────────────────────────────────────
    def _cooling(self, combo_name: str, member_key: str, now: float) -> bool:
        item = self._cooldowns.get((combo_name, member_key))
        return item is not None and item[0] > now

    def _cool(self, combo_name: str, member: dict,
              exc: PlatformError) -> int:
        """记一次失败并返回连续失败次数。429 优先用上游的 retry_after。

        冷却上限按失败原因分档（见 `_COOLDOWN_QUOTA` / `_COOLDOWN_AUTH`）：
        额度耗尽与凭据失效不会在 10 分钟内自愈，用统一上限会让组合每 10 分钟
        撞一次同一个坏平台，永远不停。
        """
        key = (combo_name, combo_svc.member_key(member))
        now = time.monotonic()
        _, streak = self._cooldowns.get(key, (0.0, 0))
        streak += 1
        if exc.code == 'account_busy':
            # 并发已满只是本地瞬时状态：短退避即可，并发的槽位可能马上空出来。
            delay = min(_COOLDOWN_BUSY_MAX,
                        _COOLDOWN_BUSY * (2 ** (streak - 1)))
            cap = _COOLDOWN_BUSY_MAX
        elif is_quota_failure(exc) or exc.status == 402:
            delay = min(_COOLDOWN_QUOTA_MAX,
                        _COOLDOWN_QUOTA * (2 ** (streak - 1)))
            cap = _COOLDOWN_QUOTA_MAX
        elif exc.status in _PERMANENT_STATUS:
            delay = min(_COOLDOWN_AUTH_MAX,
                        _COOLDOWN_AUTH * (2 ** (streak - 1)))
            cap = _COOLDOWN_AUTH_MAX
        elif exc.status == 429:
            delay = min(_COOLDOWN_MAX,
                        _COOLDOWN_RATE_LIMIT * (2 ** (streak - 1)))
            cap = _COOLDOWN_MAX
        else:
            delay = min(_COOLDOWN_MAX, _COOLDOWN_START * (2 ** (streak - 1)))
            cap = _COOLDOWN_MAX
        hint = getattr(exc, 'retry_after', None)
        if exc.code != 'account_busy' and isinstance(hint, int) and hint > 0:
            delay = min(cap, max(delay, float(hint)))
        self._cooldowns[key] = (now + delay, streak)
        return streak

    def _recover(self, combo_name: str, member: dict) -> None:
        self._cooldowns.pop((combo_name, combo_svc.member_key(member)), None)

    # ── 平台级熔断 ──────────────────────────────────────────
    def _mark_platform(self, platform: str, realm: str, ttl: float,
                       reason: str, detail: str = '', *,
                       streak: int | None = None, force: bool = False) -> bool:
        """把 `(平台, 版本)` 标记为不可用 `ttl` 秒。"""
        if not platform or not ttl or ttl <= 0:
            return False
        ttl = min(_PLATFORM_BLOCK_MAX, max(_PLATFORM_BLOCK_MIN, float(ttl)))
        return platformbreaker.mark(platform, realm, time.time() + ttl,
                                    reason=reason, detail=detail,
                                    streak=streak, force=force)

    def _note_platform_failure(self, member: dict,
                               failure: PlatformError) -> None:
        """累计平台级额度 / 凭据失败；达到阈值就把整个平台标记为不可用。

        这是「账号池不可见」成员的兜底：WorkBuddy 拿不到 `/status`、适配器读
        账号列表失败、或平台报 402 但没把账号写成冷却时，只能靠连续失败推断。
        非额度失败会打断连续计数——一个成员调错模型不该把健康平台一起停掉。
        """
        platform = str(member.get('platform') or '').strip().lower()
        if not platform:
            return
        adapter = get_platform(platform)
        key = (platform, _member_realm(member, adapter))
        quota = is_quota_failure(failure) or failure.status == 402
        auth = failure.status in (401, 403)
        if not (quota or auth):
            # 非额度 / 凭据失败（400、5xx、429 等）打断连续计数：一个成员调错
            # 模型或临时超时，不该和「整平台没额度」累加成同一个信号。
            self._platform_fails.pop(key, None)
            return
        now = time.monotonic()
        count, last = self._platform_fails.get(key, (0, 0.0))
        if now - last > _PLATFORM_FAIL_WINDOW:
            count = 0
        count += 1
        if count < _PLATFORM_FAIL_THRESHOLD:
            self._platform_fails[key] = (count, now)
            return
        self._platform_fails.pop(key, None)
        reason = 'quota' if quota else 'auth'
        current = platformbreaker.blocked(key[0], key[1], time.time())
        streak = int((current or {}).get('streak') or 0) + 1
        base = _PLATFORM_QUOTA_TTL if quota else _COOLDOWN_AUTH
        ttl = min(_PLATFORM_QUOTA_TTL_MAX, base * (2 ** (streak - 1)))
        detail = f'{count} 次{_PLATFORM_BLOCK_DETAIL.get(reason, "失败")}：{failure.message}'
        self._mark_platform(key[0], key[1], ttl, reason, detail,
                            streak=streak, force=True)
        logger.warning('combo: 平台 %s 连续 %s 次失败，熔断 %ss（%s）',
                       platform, count, int(ttl), failure.message)

    def _forget_platform_failures(self, member: dict) -> None:
        """成员成功 / 池恢复：清掉平台失败计数与该平台的熔断标记。"""
        platform = str(member.get('platform') or '').strip().lower()
        if not platform:
            return
        adapter = get_platform(platform)
        realm = _member_realm(member, adapter)
        self._platform_fails.pop((platform, realm), None)
        platformbreaker.clear(platform, realm)

    def forget_all_failures(self) -> None:
        """清掉全部进程内失败状态（保存组合配置 / 管理员恢复后调用）。"""
        self._cooldowns.clear()
        self._platform_fails.clear()
        self._availability.clear()
        self._pool_accounts.clear()

    def _currents_for(self, combo_name: str,
                      members: list[dict]) -> dict[str, float]:
        """取该组合的 SWRR 游标，并清掉已被删除 / 改名的成员及过期冷却。"""
        currents = self._currents.setdefault(combo_name, {})
        live = {combo_svc.member_key(m) for m in members}
        for stale in [k for k in currents if k not in live]:
            currents.pop(stale, None)
        # 只清「成员已被删除」的条目；**过期但不删**。`_cooling` 本身按截止
        # 时间判断，而过期条目还带着 streak——删掉它会让连续失败次数重新从 1
        # 开始，指数退避永远升不上去（每次到期都被当成第一次失败）。
        for key in [k for k in list(self._cooldowns)
                    if k[0] == combo_name and k[1] not in live]:
            self._cooldowns.pop(key, None)
        for key in [k for k in list(self._availability)
                    if k[0] == combo_name and k[1] not in live]:
            self._availability.pop(key, None)
        return currents

    # ── 账号：虚拟平台没有账号 ────────────────────────────
    def list_accounts(self) -> list[dict]:
        return []

    def import_account(self, payload: dict) -> dict:
        raise PlatformError('组合是虚拟平台，没有账号可导入', status=400,
                            code='combo_virtual')

    def delete_account(self, account_id: str) -> bool:
        return False

    async def refresh_account(self, account_id: str, *, force: bool = False) -> dict:
        raise PlatformError('组合是虚拟平台，没有账号可刷新', status=400,
                            code='combo_virtual')

    async def checkin(self, account_id: str) -> dict:
        raise PlatformError('组合是虚拟平台，没有账号可签到', status=400,
                            code='combo_virtual')

    async def usage(self, account_id: str) -> dict:
        raise PlatformError('组合是虚拟平台，没有账号可查询用量', status=400,
                            code='combo_virtual')

    # ── 模型 ────────────────────────────────────────────────
    async def list_models(self, *, refresh: bool = False) -> list[dict]:
        """只列出**启用**的组合；停用的组合不出现在 `/v1/models` 里。"""
        return [self._public_model(name) for name in combo_svc.cached_names()]

    def cached_model_ids(self) -> set[str] | None:
        """已定义的组合名（`combo/<name>`）；没有组合时返回空集合（= 都不认）。

        组合清单读的是 `combo_svc` 的进程内快照（保存 / PG 恢复后立即失效），
        所以这里**不返回 None**：没有组合时白名单里写 `combo/x` 确实是个无效
        名字，应当被点出来。
        """
        return {f'{self.model_prefix}{name}' for name in combo_svc.cached_names()}

    def _public_model(self, name: str) -> dict:
        return {
            'id': f'{self.model_prefix}{name}',
            'object': 'model',
            'created': 0,
            'owned_by': self.name,
            'name': name,
            'platform': self.name,
            'realm': 'cn',
            'context_window': 0,
            'max_tokens': 0,
            'supports_reasoning': False,
            'modalities': {'input': ['text']},
            'model_name': name,
        }

    # ── 网关 ────────────────────────────────────────────────
    async def chat(self, model: str, body: dict,
                   ctx: ChatContext | None = None) -> PlatformChat:
        # 读进程内快照（保存 / PG 恢复后立即失效），不再每请求 `get_setting` +
        # 全量 `load()`。`find` 仍按名字过滤，未知 / 停用的组合照旧 404。
        target = combo_svc.cached(model)
        if target is None:
            raise PlatformError(f'未知组合 {model!r}', status=404,
                                code='combo_not_found')

        all_members = combo_svc.enabled_members(target)
        if not all_members:
            # `load` 允许「全部成员停用」的组合存在（用户可能只是临时关掉），
            # 但调用时它没有任何可用去向，必须明确报错而不是静默回落到别处。
            raise PlatformError(f'组合「{target["name"]}」没有启用的成员',
                                status=503, code='combo_all_failed')
        members = all_members

        combo_name = target['name']
        # 版本限制在选路**之前**过滤：不匹配的成员若先被权重/粘性选中再抛 400，
        # 会让限定版本的密钥随机撞上错误成员；而且首次选路时已写入的绑定会把它
        # 一直钉在该成员上。这里先把它们排除出候选，并在日志 skipped 里说明。
        realm_rejections: list[tuple[dict, object]] = []
        if ctx is not None and ctx.key:
            allowed_members: list[dict] = []
            for member in members:
                adapter = get_platform(member['platform'])
                # 与调用前校验同一判据：只有裸模型名（非 routable）成员受
                # 密钥版本约束，真实平台成员 trae/xxx 与直连一样不受限。
                if adapter is None or getattr(adapter, 'routable', True):
                    allowed_members.append(member)
                    continue
                reject = keysvc.realm_allows(ctx.key, member['model'],
                                             member=True)
                if reject is None:
                    allowed_members.append(member)
                else:
                    realm_rejections.append((member, reject))
            if not allowed_members:
                skipped_realm = [
                    {'member': combo_svc.member_key(member),
                     'reason': 'realm', 'detail': str(reject)}
                    for member, reject in realm_rejections
                ]
                reject = realm_rejections[0][1]
                raise PlatformError(
                    str(reject), status=getattr(reject, 'status', 403),
                    code=getattr(reject, 'code', 'realm_mismatch'),
                    route=_route_snapshot('realm', None, [], [], [],
                                          skipped_realm))
            members = allowed_members

        candidates: list[str] = []
        explicit = ''
        content_ready = False
        content_value = ''

        def content_candidate() -> str:
            """懒计算内容指纹：显式键命中时不必每轮哈希整段 system/首条 user。

            `messages:` 本身已经由内容派生，不再重复加一条 `content:`。
            """
            nonlocal content_ready, content_value
            if not content_ready:
                content_ready = True
                if not explicit or not explicit.startswith('messages:'):
                    content_value = content_key(body)
            return content_value

        def binding_keys() -> list[str]:
            keys = list(candidates)
            derived = content_candidate()
            if derived and derived not in keys:
                keys.append(derived)
            return keys

        pinned = None
        hit_key = ''
        # 粘性可在平台设置里关闭（`platforms.combo.session_affinity`）：
        # 有些客户端每轮都换会话键，关掉比让它随机钉在某个成员上更可控。
        if runtime_settings.session_affinity(self.name):
            self._affinity.set_ttl(
                float(runtime_settings.session_affinity_ttl(self.name)))
            explicit = affinity_key(body)
            if explicit:
                candidates.append(explicit)
                pinned = self._bound_member(combo_name, explicit, members)
                if pinned is not None:
                    hit_key = explicit
            # 显式键可能每轮都变（客户端把随机串塞进 prompt_cache_key）。
            # 只有显式键**未命中**时才计算内容键兜底并查找；命中时不写入新的
            # 显式键，否则「每请求一个随机键」会把绑定表撑爆。
            if pinned is None:
                derived = content_candidate()
                if derived and derived not in candidates:
                    candidates.append(derived)
                if derived:
                    pinned = self._bound_member(combo_name, derived, members)
                    if pinned is not None:
                        hit_key = derived
        had_pin = pinned is not None

        now = time.monotonic()
        now_epoch = time.time()
        accounts_cache: dict = {}
        routing_members: list[dict] = []
        skipped_entries: list[dict] = [
            {'member': combo_svc.member_key(member),
             'reason': 'realm', 'detail': str(reject)}
            for member, reject in realm_rejections
        ]
        # 账号池 / 平台熔断的等待提示（秒），用于全部跳过时给客户端一个早于
        # 自身退避策略的 Retry-After。
        pool_waits: list[float] = []
        # ── 平台级熔断预过滤 ──
        # 命中平台标记的成员在**读账号池之前**就被跳过：不再请求该平台，也不
        # 为它扫描账号文件 / 拉起本地网关。这样「整平台没额度」不会每轮都撞
        # 一次，也不会反复扫盘。
        blocked_quota = 0
        blocked_other = 0
        active_members: list[dict] = []
        for member in members:
            member_key = combo_svc.member_key(member)
            platform_name = str(member.get('platform') or '').strip().lower()
            realm = _member_realm(member, get_platform(platform_name))
            entry = platformbreaker.blocked(platform_name, realm, now_epoch)
            if entry is not None:
                wait = max(0.0, float(entry.get('until') or 0) - now_epoch)
                reason = str(entry.get('reason') or '')
                if reason == 'quota':
                    blocked_quota += 1
                else:
                    blocked_other += 1
                skipped_entries.append({
                    'member': member_key, 'reason': 'platform_blocked',
                    'detail': (f'{_PLATFORM_BLOCK_DETAIL.get(reason, "平台不可用")}'
                               f'（剩余 {int(wait)} 秒）')})
                if wait > 0:
                    pool_waits.append(wait)
                continue
            active_members.append(member)
        # 不同成员平台并发预加载：同一平台多个版本成员只读一次；并发冷启动
        # 由 `_prime_pool_accounts` 内的 single-flight 锁合并。
        primed: set[str] = set()
        prime_members: list[dict] = []
        for member in active_members:
            name = str(member.get('platform') or '').strip().lower()
            if name and name not in primed:
                primed.add(name)
                prime_members.append(member)
        if prime_members:
            await asyncio.gather(*(
                self._prime_pool_accounts(item, accounts_cache)
                for item in prime_members))
        for member in active_members:
            member_key = combo_svc.member_key(member)
            state, detail, wait, _realm = _member_availability(
                member, accounts_cache, now_epoch)
            state_key = (combo_name, member_key)
            previous = self._availability.get(state_key)
            if previous in _UNAVAILABLE_STATES and state not in _UNAVAILABLE_STATES:
                # 账号池恢复（签到解锁 / 冷却到期 / 新导入账号）：清掉可能
                # 残留的进程内成员冷却与平台熔断，本次请求立即重新参与选路。
                self._recover(combo_name, member)
                self._forget_platform_failures(member)
            self._availability[state_key] = state
            if state in _UNAVAILABLE_STATES:
                skipped_entries.append({
                    'member': member_key, 'reason': state, 'detail': detail})
                if wait is not None:
                    pool_waits.append(float(wait))
                # 「账号全部冷却」不写平台熔断：它带着**精确的恢复时刻**
                # （`wait`），每请求重算比落一条近似标记更准，而且账号冷却
                # 被签到清除后能立刻恢复，不用等标记到期。真正的兜底留给
                # `_note_platform_failure`（额度 / 凭据连续失败 → 平台熔断）。
                continue
            routing_members.append(member)
        if skipped_entries:
            logger.debug(
                'combo %s: 账号池 / 平台熔断跳过 %s',
                combo_name,
                [f'{item["member"]}({item["reason"]})'
                 for item in skipped_entries])
        available = [m for m in routing_members
                     if not self._cooling(combo_name,
                                          combo_svc.member_key(m), now)]
        cooling_keys = [combo_svc.member_key(m) for m in members
                        if self._cooling(combo_name, combo_svc.member_key(m), now)]
        for member in routing_members:
            member_key = combo_svc.member_key(member)
            if member_key in cooling_keys:
                skipped_entries.append({
                    'member': member_key, 'reason': 'cooling',
                    'detail': '成员冷却中'})

        currents = self._currents_for(combo_name, all_members)
        pinned_usable = bool(had_pin and pinned in available)
        if pinned_usable:
            # 粘住的成员仍可用：直接用，**不推进 SWRR 游标**——长会话会把
            # 全局比例带偏，只有新会话才参与加权选路。
            chosen = pinned
            rest = combo_svc.alternatives(available, pinned)
        elif had_pin:
            # 粘住的成员只是暂时不可用（冷却 / 容量预判为 0）：本次临时切到
            # 权重最高的可用成员，**不推进游标、不改绑定**，恢复后自动回原成员。
            ranked = combo_svc.alternatives(available, pinned)
            chosen = ranked[0] if ranked else None
            rest = ranked[1:]
        else:
            chosen, rest = combo_svc.pick(available, currents)
            # 先绑定再调用：同一会话并发发出的两条请求也应落同一成员，等结果
            # 回来才绑定就晚了。首次请求若失败切走，会在成功分支改绑。
            if chosen is not None:
                for candidate in candidates:
                    self._bind(combo_name, candidate, chosen)
        attempts = ([chosen] + rest if chosen else rest)
        pinned_key = combo_svc.member_key(pinned) if pinned else ''
        if pinned_usable:
            reason = 'pinned'
        elif had_pin:
            reason = ('pinned-cooling' if pinned_key in cooling_keys
                      else 'pinned-unavailable')
        else:
            reason = 'weighted'
        # 一行说清「这次为什么落到这里」：命中粘性 / 粘性成员在冷却 / 新会话加权。
        # 排障时最常见的两个问题——「流量为什么全在同一个成员」与「某个成员为什么
        # 一直没被选中」——都只能靠这一行回答（后者看 cooling 列表）。
        logger.debug(
            'combo %s: affinity=%s reason=%s pinned=%s chosen=%s cooling=%s attempts=%s',
            combo_name, 'yes' if candidates else 'no', reason,
            combo_svc.member_key(pinned) if pinned else '-',
            combo_svc.member_key(chosen) if chosen else '-',
            cooling_keys,
            [combo_svc.member_key(m) for m in attempts])

        failures: list[str] = []
        errors: list[PlatformError] = []
        # 实际尝试过的成员（按调用顺序）。与上面的 `attempts` 不同：那是「计划
        # 顺序」，会被 `MAX_ATTEMPTS` 提前截断，日志里要的是真正发出去的顺序。
        tried: list[dict] = []
        # 真正打到上游的次数。只有它受 `MAX_ATTEMPTS` 约束：本地失败（没账号 /
        # 并发已满）不出网、不花积分，跳过它们不该挤掉后面健康成员的额度。
        upstream_tries = 0
        # 本次「本地失败」的成员键：它们的冷却不该被当成 Retry-After 的依据
        # ——没有账号要用户去导入，等 15 秒回来还是同一个错。
        no_retry_failed: set[str] = set()
        # 指标里的入口名用对外的完整写法（`combo/fast`），与日志 `model` 列一致，
        # 排查时可以直接对照；`model` 本身是去掉前缀的裸名。
        route_label = f'{self.model_prefix}{combo_name}'
        for member in attempts:
            if upstream_tries >= MAX_ATTEMPTS:
                # 上游预算用完了：剩下的成员即便健康也不再试（避免一次用户
                # 请求变成 N 次上游调用）。
                break
            key = f'{member["platform"]}/{member["model"]}'
            adapter = get_platform(member['platform'])
            if adapter is None:
                # 成员平台被卸载 / 配置里写了不存在的平台：跳过它，继续下一个。
                failures.append(f'{key}: 未知平台')
                # 这条不是「上游故障」，而是配置与代码不一致，必须能在日志里
                # 看见——否则表现只是「这个成员从来没被用过」。
                logger.warning('combo %s: 成员平台 %s 未注册，已跳过',
                               combo_name, member['platform'])
                continue
            # 版本过滤已在选路之前完成（见 chat 开头）：不匹配的成员不会进入
            # attempts，也不会写入会话绑定。这里只需按成员做版本透传。
            # 成员可以指定版本（`cn` / `global`）。组合入口 `combo/<name>` 自身
            # 不属于任何版本，网关传来的 `ctx.realm` 是 None；若不在这里补上，
            # 双区同名模型只能由平台自己猜（MiniMax 会在两版之间按账号分摊，
            # Trae 会按目录推一个），用户无法指定「这个成员走国际版」。
            # 只对 `realm_aware` 平台透传：WorkBuddy 的版本写在模型名前缀里，
            # 不是在账号池维度上区分的。
            member_ctx = ctx
            member_realm = str(member.get('realm') or '').strip()
            if member_realm and getattr(adapter, 'realm_aware', False):
                member_ctx = (replace(ctx, realm=member_realm)
                              if ctx is not None
                              else ChatContext(realm=member_realm))
            # 模型 id 下发：**在这一层就换成成员名**，不指望每个成员适配器都记得改。
            #
            # `body['model']` 进组合时是 `combo/fast`——它不是任何上游认识的模型
            # 名字。以前靠各成员适配器自己 `{**body, 'model': ...}` 覆盖，于是
            # 「新平台忘了改」的表现是把 `combo/fast` 原样发给上游：一个只在组合
            # 路径上出现、且上游报错完全指不到这里的故障。
            #
            # 现在用基类的 `chat_body()`（见 `platforms/base.py`，唯一写
            # `body['model']` 的地方）把入口名换成成员名；成员适配器内部再调一次
            # 自己的 `chat_body()`，把成员名翻译成真正的线上名（Loomy 的别名、
            # Qoder 的 `global:` 前缀），两步都是幂等的。
            #
            # 每个成员各拿一份**副本**：`body` 在多个成员之间复用，原地改写会让
            # 第一个成员已经发出的请求被第二个成员的模型名污染（流式场景下请求
            # 对象在生成器里还被引用着）。
            member_body = self.chat_body(member['model'], body)
            outcome: PlatformChat | None = None
            # 先记一次上游尝试；本地失败（没账号 / 并发满）在下面回滚——它没有
            # 出网，不该占用额度。
            upstream_tries += 1
            tried.append(member)
            try:
                # `ctx` 原样透传：WorkBuddy 成员要靠它拿到调用方的密钥与来源 IP
                # （分组绑定 / 粘性会话都在这两条上）。真实平台忽略这个参数。
                outcome = await adapter.chat(member['model'], member_body, member_ctx)
            except PlatformError as exc:
                failure = exc
            else:
                # 成员把上游错误**返回**成 `PlatformChat(status>=400)`（WorkBuddy
                # 反代就是这样），组合必须把它补成失败，否则会被当成成功：清
                # 冷却、写绑定、错误直接回给客户端，永远不会切到其它成员。
                failure = _outcome_failure(outcome)
                if failure is None:
                    # 成员适配器不一定填 model（WorkBuddy 那条老路径没有）。补成
                    # 真实去向，网关记账才能记出「这次到底走了哪个平台」。
                    if not outcome.model:
                        outcome.model = key
                    metrics.note_route(combo=route_label, member=key, ok=True)
                    self._recover(combo_name, member)
                    # 这个平台刚刚成功过：清掉它的连续失败计数与熔断标记。
                    self._forget_platform_failures(member)
                    if candidates:
                        same = (had_pin and pinned is not None
                                and combo_svc.member_key(member)
                                == combo_svc.member_key(pinned))
                        if not had_pin:
                            # 新会话（或绑定已判定失效）：把本次成功的成员记到
                            # 所有候选键上，后续任何一条兜底路径都能命中。
                            for candidate in binding_keys():
                                self._bind(combo_name, candidate, member)
                        elif same and hit_key:
                            # 已建立绑定：只续期**命中过的那个键**。显式键每轮
                            # 都变时不要顺手写入新键，否则绑定表会被随机键撑爆。
                            self._bind(combo_name, hit_key, member)
                        # 已建立绑定 + 临时故障切换：保留原绑定。
                    outcome.combo_route = _route_snapshot(
                        reason, chosen, tried, failures, cooling_keys,
                        skipped_entries)
                    return outcome

            # ── 成员失败：可切换的记冷却并继续，请求级错误原样交出 ──
            failures.append(f'{key}: {failure.message}')
            errors.append(failure)
            member_key = combo_svc.member_key(member)
            self._note_platform_failure(member, failure)
            if failure.code in _FREE_CODES:
                # 本地失败：没有出网，不占上游尝试预算（见 `_FREE_CODES`）。
                upstream_tries -= 1
            if failure.code in _NO_RETRY_CODES:
                no_retry_failed.add(f'{combo_name}\x00{member_key}')
            metrics.note_route(combo=route_label, member=key, ok=False)
            if not _switchable(failure):
                if outcome is not None:
                    # 错误是成员**返回**的（不是抛的）：上游错误体、状态码与
                    # `gateway_hint` 都还在 `outcome` 里。原样回给客户端，比
                    # 重新拼一个错误体更接近直连体验（hint 不会丢）。
                    if not outcome.model:
                        outcome.model = key
                    outcome.combo_route = _route_snapshot(
                        reason, chosen, tried, failures, cooling_keys,
                        skipped_entries)
                    return outcome
                # 请求本身的问题：换平台也一样失败，把原始状态码与错误码
                # 透给客户端，它才知道该改哪里。
                raise failure
            if outcome is not None:
                # 防御：错误结果理论上不带流；真带了也不能留着占上游连接。
                await outcome.aclose()
            streak = self._cool(combo_name, member, failure)
            bound_now = any(
                self._affinity.peek(self._binding(combo_name, candidate))
                == member_key
                for candidate in candidates)
            if bound_now and (failure.status in _PERMANENT_STATUS
                              or streak >= _BREAK_AFTER):
                # 绑定的成员确定不可用 / 连续多次失败：解除绑定，
                # 本次若切到别的成员并成功，就改绑过去。
                for candidate in binding_keys():
                    self._affinity.unbind(
                        self._binding(combo_name, candidate))
                had_pin = False
            # 成员失败是**运维要看的**事件（不是调试细节）：一行里带齐
            # 成员、状态码、错误码、连续失败次数与本次冷却，才能回答
            # 「为什么这个组合一直落到同一个成员 / 为什么它被跳过了」。
            until, _ = self._cooldowns.get(
                (combo_name, member_key), (0.0, 0))
            logger.warning(
                'combo %s: 成员 %s 失败（status=%s code=%s），连续第 %s 次，'
                '冷却 %ss', combo_name, key, failure.status, failure.code,
                streak, max(0, int(until - time.monotonic())))
            continue

        # 全部失败（或一个候选都没有）。状态码按**失败原因**决定，而不是一律
        # 503：成员全都没额度（402）时回 503 会让客户端以为「稍后重试就好」，
        # 实际要等额度恢复；全被限流（429）时不给 Retry-After，客户端会立刻
        # 重试并把冷却中的成员再撞一遍。详见 `_aggregate_failure`。
        skipped_parts = [
            f'{item["member"]}: {item.get("detail") or item["reason"]}'
            for item in skipped_entries
        ]
        detail = ('；'.join(failures + skipped_parts)
                  or '没有可尝试的成员')
        status, code = _aggregate_failure(errors)
        # 全被平台熔断跳过、且熔断原因都是额度耗尽：回 402 而不是 503，客户端
        # 才知道该等签到 / 充值，而不是当成「网关抽风」立刻重试。
        if not errors and blocked_quota and not blocked_other:
            status, code = 402, 'combo_quota_exhausted'
        retry_after = None
        if status in (402, 429, 503):
            # 取该组合里**最早**结束的冷却作为等待提示：它是最可能先恢复的成员。
            # 但**跳过本次「没账号」的成员**：它们要用户去导入，等 15 秒回来
            # 还是同一个错——回一个短 Retry-After 只会让客户端空转重试。没有可等
            # 的外部成员时不带 Retry-After，让客户端按自己的退避策略走。
            # 用 `list(...)` 取快照再筛，避免与其它协程改写冷却表时迭代出错。
            waits = [int(until - time.monotonic())
                     for (name, member_key), (until, _streak)
                     in list(self._cooldowns.items())
                     if name == combo_name
                     and f'{name}\x00{member_key}' not in no_retry_failed]
            waits.extend(int(w) for w in pool_waits if w > 0)
            waits = [w for w in waits if w > 0]
            if waits:
                retry_after = min(waits)
        raise PlatformError(
            f'组合「{target["name"]}」全部失败：{detail}', status=status,
            code=code, retry_after=retry_after,
            route=_route_snapshot(reason, chosen, tried, failures,
                                  cooling_keys, skipped_entries))


adapter = ComboAdapter()
