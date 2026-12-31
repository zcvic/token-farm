"""MoBook（墨宝）平台适配器。

与 BAILU / Discovery 同构：本文件只负责**策略**，协议在 `client.py`。

  · 选号 / 并发 / 目录由 `GatewayAdapter` 提供；
  · 对话两条链路，按凭据自动选：账号级 API Key 走模型网关；只有网页
    Cookie（`_tk` + `_uid`）时走网页智能体会话（一问一答，无工具 / 图片）；
  · 墨滴积分与签到只认网页 Cookie；
  · 目录以网页在售清单（`/modelgw/v1/model-show`，带倍率）为准。

MoBook 单区域平台（`realm_aware=False`）。
"""
from __future__ import annotations

import asyncio
import datetime
import re
import time
from typing import Any

from .. import settings as runtime_settings
from ..base import PlatformError
from ..gateway import GatewayAdapter
from . import catalog, client, constants as C, store


def _pick(raw: dict, *keys: str) -> str:
    for key in keys:
        value = raw.get(key)
        if value not in (None, ''):
            return str(value).strip()
    return ''


def _today() -> str:
    return time.strftime('%Y-%m-%d')


def _rate(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _int(value: object) -> int:
    if isinstance(value, bool) or value in (None, ''):
        return 0
    try:
        return int(float(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def _int_or_none(value: object) -> int | None:
    if isinstance(value, bool) or value in (None, ''):
        return None
    try:
        return int(float(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


_TASK_STATUS_FROM_CODE = {0: 'todo', 1: 'doing', 2: 'claimable', 3: 'claimed'}
_TASK_STATUSES = frozenset(_TASK_STATUS_FROM_CODE.values())
_REWARD_STATUSES = frozenset({'available', 'redeemed', 'used', 'locked'})
_REWARD_STATUS_FROM_CODE = {1: 'available', 2: 'redeemed', 3: 'used'}
_REWARD_TIERS = {k: v[0] for k, v in C.ACTIVE_REWARD_TIERS.items()}
_REWARD_UNLOCK_DAYS = {k: v[1] for k, v in C.ACTIVE_REWARD_TIERS.items()}

# 成长任务分组：上游 `activity.activityType` 决定完成方式，同一类放一组，
# 面板才能按「在哪做」分开看。分类只用于展示，动作仍由 status + active 决定。
_TASK_GROUPS = {
    7: ('create', '专家与技能'),
    10: ('create', '专家与技能'),
    8: ('tools', '效率工具'),
    9: ('client', '客户端与小程序'),
    12: ('notes', '笔记'),
    11: ('social', '公众号与互动'),
}
_TASK_GROUP_ORDER = ('create', 'tools', 'notes', 'client', 'social', 'other')
_OTHER_GROUP = ('other', '其他任务')


def _date_prefix(value: object) -> datetime.date | None:
    match = re.match(r'^(\d{4})[-/](\d{1,2})[-/](\d{1,2})',
                     str(value or '').strip())
    if not match:
        return None
    try:
        return datetime.date(*(int(match.group(i)) for i in (1, 2, 3)))
    except ValueError:
        return None


def _active_calendar(records: object, today: datetime.date) -> tuple[list[int], list[int]]:
    """网页版月度活跃地图：本月已对话日 / 其中补登日（按天号排序）。"""
    dialogued: set[int] = set()
    made_up: set[int] = set()
    for row in records if isinstance(records, list) else []:
        if not isinstance(row, dict):
            continue
        day = _date_prefix(row.get('active_time') or row.get('activeTime'))
        if day is None or day.year != today.year or day.month != today.month:
            continue
        dialogued.add(day.day)
        if row.get('makeup') is True:
            made_up.add(day.day)
    return sorted(dialogued), sorted(made_up)


def _makeup_options(today: datetime.date,
                    dialogued_days: list[int]) -> list[str]:
    """网页版可补登的日期：本月已过去、且当天没有对话记录的日期。"""
    taken = set(dialogued_days)
    return [f'{today.year:04d}-{today.month:02d}-{day:02d}'
            for day in range(1, today.day) if day not in taken]


def _compact_provider_models(models: object) -> dict[str, dict]:
    """`openClawProviders.models` → 只保留目录补齐需要的窗口 / 模态元数据。"""
    out: dict[str, dict] = {}
    for row in models if isinstance(models, list) else []:
        if not isinstance(row, dict):
            continue
        model_id = str(row.get('id') or row.get('model') or '').strip()
        if not model_id:
            continue
        item: dict[str, Any] = {}
        context = _int_or_none(row.get('contextWindow')
                               or row.get('context_length'))
        if context:
            item['context_length'] = context
        max_tokens = _int_or_none(row.get('maxTokens') or row.get('max_tokens'))
        if max_tokens:
            item['max_tokens'] = max_tokens
        raw_input = row.get('input')
        if not isinstance(raw_input, list) or not raw_input:
            raw_input = row.get('modalities')
        if isinstance(raw_input, list) and raw_input:
            item['modalities'] = [str(x) for x in raw_input]
        if row.get('reasoning') or row.get('supports_reasoning'):
            item['reasoning'] = True
        if item:
            out[model_id] = item
    return out


def _makeup_time(value: object) -> str:
    """把 `2026-12-23` / 时间戳前缀统一成上游要的 `YYYY-MM-DDT00:00:00`。

    网页版只能点选「本月已过去、且当天未对话」的日期；这里至少拦掉不存在的
    日期与未来日期，月末 / 补登卡的资格仍以上游校验为准。
    """
    text = str(value or '').strip()
    if not text:
        raise PlatformError('请提供要补签的日期（YYYY-MM-DD）', status=400,
                            code='missing_makeup_date')
    match = re.match(r'^(\d{4})[-/](\d{1,2})[-/](\d{1,2})'
                     r'(?:[T\s](\d{1,2}):(\d{1,2}):(\d{1,2}))?', text)
    if not match:
        raise PlatformError(f'补签日期格式不正确：{text}', status=400,
                            code='invalid_makeup_date')
    year, month, day = (int(match.group(i)) for i in (1, 2, 3))
    hour, minute, second = (int(match.group(i) or 0) for i in (4, 5, 6))
    try:
        target = time.strptime(f'{year:04d}-{month:02d}-{day:02d}',
                               '%Y-%m-%d')
    except ValueError as exc:
        raise PlatformError(f'补签日期不存在：{text}', status=400,
                            code='invalid_makeup_date') from exc
    today = time.strptime(_today(), '%Y-%m-%d')
    if target > today:
        raise PlatformError(f'不能补签未来日期：{text}', status=400,
                            code='invalid_makeup_date')
    if not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
        raise PlatformError(f'补签日期格式不正确：{text}', status=400,
                            code='invalid_makeup_date')
    return f'{year:04d}-{month:02d}-{day:02d}T{hour:02d}:{minute:02d}:{second:02d}'


def _maybe_normalize_task(task: object, index: int = 0) -> dict:
    if not isinstance(task, dict):
        return {}
    status = task.get('status')
    if isinstance(status, str) and status in _TASK_STATUSES \
            and 'activity_id' in task and 'reward_points' in task:
        return dict(task)
    normalized = client.normalize_task(task, index)
    if normalized is not None:
        return normalized
    return dict(task)


def _task_group(activity_type: object) -> tuple[str, str]:
    return _TASK_GROUPS.get(_int_or_none(activity_type), _OTHER_GROUP)


def _group_tasks(tasks: list[dict]) -> list[dict]:
    """按 `group_code` 把任务列表分组；顺序固定，空组不出现。"""
    buckets: dict[str, dict] = {}
    for task in tasks:
        code = str(task.get('group_code') or 'other')
        name = str(task.get('group_name') or '')
        bucket = buckets.get(code)
        if bucket is None:
            bucket = buckets[code] = {'group_code': code,
                                      'group_name': name,
                                      'tasks': []}
        elif not bucket['group_name'] and name:
            bucket['group_name'] = name
        bucket['tasks'].append(task)
    order = {code: i for i, code in enumerate(_TASK_GROUP_ORDER)}
    return sorted(buckets.values(),
                  key=lambda g: (order.get(g['group_code'], len(order)),
                                 str(g['group_name'] or '')))


def _task_view(task: object, index: int = 0) -> dict:
    """成长任务 → 任务面板条目（同时保留上游定位字段供动作回传）。

    `auto` 的语义是「服务端还能替用户推进」：只在活动仍有效、且状态为
    待领取（todo，会调 `addUserTask` 领任务）或已完成待领墨滴（claimable，
    会调 `earnUserTaskPoint`）时为真。活动下线（`active=False`）后即使上游
    记录仍是 2 也不再给按钮，避免点了必然报错。

    `doing` 是「任务已领、要在客户端实际用一次」，服务端帮不了，标
    `manual_reason='client'`；活动过期标 `expired`，与「客户端完成」区分开。
    """
    data = _maybe_normalize_task(task, index)
    status = str(data.get('status') or '').strip().lower()
    if status not in _TASK_STATUSES:
        status = _TASK_STATUS_FROM_CODE.get(
            _int_or_none(data.get('status_code')), 'todo')
    active = data.get('active')
    if not isinstance(active, bool):
        active = True
    title = str(data.get('title') or data.get('name') or '').strip()
    description = str(data.get('description')
                      or data.get('sub_title') or '').strip()
    reward = _int(data.get('reward_points'))
    if not reward:
        reward = _int(data.get('reward_ink_drops'))
    target = _int_or_none(data.get('progress_target'))
    if target is None:
        target = _int_or_none(data.get('repeat_count'))
    current = _int_or_none(data.get('progress_current'))
    if current is None:
        current = _int_or_none(data.get('completed_count')) or 0
    if target:
        current = min(current, target)
    activity_id = data.get('activity_id')
    user_task_id = data.get('user_task_id')
    task_id = str(data.get('task_id') or data.get('id')
                  or (activity_id if activity_id is not None else index))
    done = status == 'claimed'
    auto = active and status in ('todo', 'claimable')
    manual = ''
    if not active and status != 'claimed':
        manual = 'expired'
    elif status == 'doing':
        manual = 'client'
    # `action` 决定面板按钮文案与语义：todo 是「领取任务」（addUserTask），
    # claimable 是「领取墨滴」（earnUserTaskPoint），其余没有可点的动作。
    action = ''
    if auto:
        action = 'accept' if status == 'todo' else 'claim'
    group_code, group_name = _task_group(data.get('activity_type'))
    condition = data.get('condition') if isinstance(data.get('condition'),
                                                    dict) else {}
    path = str(data.get('path') or condition.get('path') or '').strip()
    qr_code_url = str(data.get('qr_code_url')
                      or condition.get('qrCodeUrl') or '').strip()
    if path and not re.match(r'^https?://', path, flags=re.I):
        # 上游的 path 是站内路由（例如 /notes、/scheduled-tasks），面板在
        # 新标签页打开网站对应页面即可，不能让浏览器当成当前站点路径。
        path = 'https://www.mobook.me' + (path if path.startswith('/')
                                          else '/' + path)
    jump_link = path if re.match(r'^https?://', path, flags=re.I) \
        else (qr_code_url if re.match(r'^https?://', qr_code_url, flags=re.I)
              else '')
    rule_type = _int_or_none(data.get('rule_type'))
    item: dict[str, Any] = {
        'task_id': task_id,
        'task_type': str(data.get('task_type') or ''),
        'title': title or task_id,
        'sub_title': description if description and description != title else '',
        'description': description or title,
        'status': status,
        'done': done,
        'active': active,
        'group_code': group_code,
        'group_name': group_name,
        'reward_points': reward,
        'reward_count': 0,
        'repeat_count': max(1, target or 1),
        'completed_count': max(0, current or 0),
        'auto': auto,
        'action': action,
        'manual_reason': manual,
        'activity_id': activity_id,
        'user_task_id': user_task_id,
        'rule_type': rule_type,
        'rule_code': str(data.get('rule_code')
                         or C.TASK_RULE_TYPES.get(rule_type, '')),
        'rule_name': str(data.get('rule_name')
                         or C.TASK_RULE_LABELS.get(rule_type, '')),
        'activity_type': _int_or_none(data.get('activity_type')),
        'product_name': str(data.get('product_name')
                            or condition.get('productName') or '').strip(),
        'skill_name': str(data.get('skill_name')
                          or condition.get('skillName') or '').strip(),
        'product_id': _int_or_none(data.get('product_id')
                                   if data.get('product_id') is not None
                                   else condition.get('productId')),
        'agent_id': _int_or_none(data.get('agent_id')
                                 if data.get('agent_id') is not None
                                 else condition.get('agentId')),
        'jump_link': jump_link,
        'qr_code_url': qr_code_url,
        'progress_current': current,
        'progress_target': target,
    }
    if data.get('error'):
        item['error'] = str(data.get('error'))
    return item


def _reward_view(reward: object, index: int = 0) -> dict:
    data = reward if isinstance(reward, dict) else {}
    status = str(data.get('status') or '').strip().lower()
    already = status in _REWARD_STATUSES and 'status_code' in data
    if not already:
        normalized = client.normalize_active_reward(data, index)
        if normalized is not None:
            data = normalized
    status = str(data.get('status') or '').strip().lower()
    status_code = _int_or_none(data.get('status_code'))
    if status not in _REWARD_STATUSES:
        status = _REWARD_STATUS_FROM_CODE.get(status_code, 'locked')
    ext = data.get('ext') if isinstance(data.get('ext'), dict) \
        else client._json_dict(data.get('ext'))
    reward_id = _int(data.get('reward_id'))
    if not reward_id:
        reward_id = _int(data.get('user_active_reward_id'))
    if not reward_id:
        reward_id = _int(data.get('userActiveRewardId'))
    if not reward_id:
        reward_id = _int(data.get('id'))
    type_num = _int_or_none(data.get('type'))
    name = str(data.get('name') or data.get('reward_name') or '').strip() \
        or _REWARD_TIERS.get(type_num, '') or '活跃奖励'
    ink = data.get('ink_drops')
    if ink is None:
        ink = ext.get('point')
    cards = data.get('makeup_cards')
    if cards is None:
        cards = ext.get('makeupCardCounts')
    unlock_days = _int_or_none(data.get('unlock_days'))
    if unlock_days is None:
        unlock_days = _REWARD_UNLOCK_DAYS.get(type_num)
    unlocked = status in ('available', 'redeemed', 'used')
    reached = data.get('reached')
    if not isinstance(reached, bool):
        reached = unlocked
    return {
        'id': str(data.get('id') if data.get('id') is not None
                  else (reward_id or index)),
        'reward_id': reward_id,
        'user_active_reward_id': reward_id,
        'type': type_num,
        'name': name,
        'reward_name': name,
        'status': status,
        'status_code': status_code,
        'available': status == 'available',
        'reached': reached,
        'unlock_days': unlock_days,
        'ink_drops': _int(ink),
        'makeup_cards': _int(cards),
        'ext': ext,
    }


def _stat_view(stat: object) -> dict:
    raw = stat if isinstance(stat, dict) else {}
    if 'userActiveStat' in raw:
        data = client.normalize_active_stat(raw)
    else:
        data = dict(raw)
    inner = data.get('user_active_stat')
    if not isinstance(inner, dict):
        inner = data.get('userActiveStat')
    if not isinstance(inner, dict):
        inner = data.get('stat') if isinstance(data.get('stat'), dict) else {}
    stat_id = data.get('stat_id')
    if stat_id is None:
        stat_id = data.get('active_stat_id')
    if stat_id is None:
        stat_id = data.get('id')
    if stat_id is None:
        stat_id = inner.get('id')
    active_days = data.get('active_days')
    if active_days is None:
        active_days = inner.get('activeDays')
    makeup_cards = data.get('makeup_card_counts')
    if makeup_cards is None:
        makeup_cards = data.get('makeup_cards')
    if makeup_cards is None:
        makeup_cards = inner.get('makeupCardCounts')
    if makeup_cards is None:
        makeup_cards = inner.get('makeupCards')
    redeem_counts = data.get('redeem_counts')
    if redeem_counts is None:
        redeem_counts = inner.get('redeemCounts')
    current_reward = data.get('current_reward')
    if not isinstance(current_reward, dict):
        current_reward = data.get('user_active_reward') \
            if isinstance(data.get('user_active_reward'), dict) else None
    if not isinstance(current_reward, dict):
        raw_reward = data.get('userActiveReward') \
            if isinstance(data.get('userActiveReward'), dict) else None
        current_reward = _reward_view(raw_reward) if raw_reward else None
    elif current_reward:
        current_reward = _reward_view(current_reward)
    return {
        'stat_id': stat_id,
        'id': stat_id,
        'active_days': _int(active_days),
        'makeup_cards': _int(makeup_cards),
        'makeup_card_counts': _int(makeup_cards),
        'redeem_counts': _int(redeem_counts),
        'current_reward': current_reward,
    }


class MoBookAdapter(GatewayAdapter):
    name = 'mobook'
    label = 'MoBook（墨宝）'
    store = store.STORE
    client = client
    catalog = catalog
    C = C

    supports_checkin = True
    supports_web_login = False
    supports_cookie_import = True
    supports_key_import = True
    supports_desktop_import = True
    import_fields = ('key', 'cookie')
    realm_aware = False
    homepage = 'https://mobook.me/login'

    def __init__(self) -> None:
        super().__init__()
        self._credits: dict[str, tuple[float, dict]] = {}
        self._task_locks: dict[str, asyncio.Lock] = {}

    def _task_lock(self, account_id: str) -> asyncio.Lock:
        lock = self._task_locks.get(account_id)
        if lock is None:
            lock = self._task_locks[account_id] = asyncio.Lock()
        return lock

    def supports_tasks(self) -> bool:
        """墨宝有成长计划任务、活跃奖励兑换与补签，任务页可操作。"""
        return True

    # ── 凭据 ──────────────────────────────────────────────
    def _cookie_fields(self, account: dict) -> dict:
        cookie = self._cookie_of(account)
        return store.parse_cookie(cookie) if cookie else {
            'tk': '', 'uid': '', 'orgId': ''}

    def _org_id(self, account: dict) -> int:
        raw = account.get('orgId')
        if not str(raw or '').strip().isdigit():
            raw = self._cookie_fields(account).get('orgId')
        text = str(raw or '').strip()
        return int(text) if text.isdigit() else 0

    def _domain_id(self, account: dict) -> int:
        text = str(account.get('domainId') or '').strip()
        return int(text) if text.isdigit() else 0

    def _base_url(self, account: dict) -> str:
        raw = str(account.get('apiGatewayBaseUrl')
                  or account.get('gatewayBaseUrl') or '').strip()
        if raw:
            return raw.rstrip('/')
        env = str(account.get('environment') or '').strip().lower()
        return C.TEST_GATEWAY if env == 'test' else ''

    def _web_kwargs(self, account: dict) -> dict:
        """非默认上下文才下发给客户端，保持老账号 / 测试的调用形状不变。"""
        out: dict = {}
        org = self._org_id(account)
        if org and org != C.ORG_ID:
            out['org_id'] = org
        domain = self._domain_id(account)
        if domain and domain != C.DOMAIN_ID:
            out['domain_id'] = domain
        base = self._base_url(account)
        if base and base != C.GATEWAY:
            out['base_url'] = base
        return out

    def _app_scope(self, account: dict) -> int:
        """网页接口的 `_appId`：桌面端 110 → Win 200 / Mac 210；未登记按网页 40。

        这仅是「请求体里的 appId 字段」的历史口径；真正的鉴权作用域由
        `client._web_call` 按 user token 解码出的 appId 覆盖（桌面端 botToken
        换出的 token 是 110，网页 Cookie 是网页作用域），否则上游一律回
        `Illegal authorization`。
        """
        raw = str(account.get('appId') or '').strip()
        if raw.isdigit() and int(raw) > 0:
            return client.app_id_for_api(raw, account.get('platform') or 'win32')
        return C.APP_ID

    @staticmethod
    def _app_version(account: dict) -> str:
        return str(account.get('appVersion') or '').strip()

    def _task_kwargs(self, account: dict) -> dict:
        out = self._web_kwargs(account)
        platform = str(account.get('platform') or '').strip().lower()
        # 只有小程序 webview 的 ios / android 会带 platform / appId；桌面与
        # 网页保持服务端默认口径。
        if platform in C.TASK_PLATFORM_APP_IDS:
            out['platform'] = platform
        else:
            out['platform'] = 'web'
        version = self._app_version(account)
        if version:
            out['app_version'] = version
        return out

    def _auth(self, account: dict) -> dict:
        """客户端认的凭据：`key` 走模型网关，`tk`/`uid` 走网页接口与会话。

        网页公共 appKey 被误存进 apiKey 时不当成账号 Key（否则走网关必 401），
        鉴权形状里把 key 置空，让 client 回落到网页会话。桌面端导入的上下文
        （botToken / orgId / appId / environment / deviceId）按需附带。
        """
        tk, uid = self._tk_uid(account)
        raw_key = str(account.get('apiKey') or '').strip()
        out: dict[str, Any] = {
            'key': raw_key if C.is_account_key(raw_key) else '',
            'tk': tk, 'uid': uid,
        }
        bot = str(account.get('botToken') or '').strip()
        if bot:
            out['bot_token'] = bot
        org = self._org_id(account)
        if org and org != C.ORG_ID:
            out['org_id'] = org
        domain = self._domain_id(account)
        if domain and domain != C.DOMAIN_ID:
            out['domain_id'] = domain
        base = self._base_url(account)
        if base and base != C.GATEWAY:
            out['base_url'] = base
        chat_base = client.identity.normalize_base_url(account.get('apiKeyBaseUrl'))
        if chat_base:
            out['chat_base_url'] = chat_base
        env = str(account.get('environment') or '').strip()
        if env:
            out['environment'] = env
        for source, target in (('appId', 'app_id'),
                               ('platform', 'platform'),
                               ('deviceId', 'device_id'),
                               ('botName', 'bot_name'),
                               ('appVersion', 'app_version'),
                               ('defaultModel', 'default_model')):
            value = str(account.get(source) or '').strip()
            if value:
                out[target] = value
        return out

    def _credential(self, account: dict) -> str:
        """「能不能对话」的判据：有效 API Key、网页 Cookie 与桌面 botToken 都算。"""
        raw_key = str(account.get('apiKey') or '').strip()
        return (raw_key if C.is_account_key(raw_key) else '') \
            or self._tk_uid(account)[0] \
            or str(account.get('botToken') or '').strip()

    @staticmethod
    def _cookie_of(account: dict) -> str:
        return str(account.get('cookie') or '').strip()

    def _tk_uid(self, account: dict) -> tuple[str, str]:
        return store.parse_session(self._cookie_of(account))

    def checkin_eligible(self, account: dict) -> bool:
        if self._cookie_of(account) or account.get('botToken'):
            return True
        return account.get('has_console_token') is True

    async def _ensure_cookie(self, account: dict, *,
                             force: bool = False) -> tuple[dict, str, str]:
        """没有网页 Cookie / Cookie 里的 user token 快过期时，用桌面 botToken 换新。

        `_tk` 是有期限的 JWT（默认 14 天），桌面端 Cookie 库里的值可能已经过期；
        `botToken` 可随时匿名换新 user token，所以不能「有 tk 就直接用」。
        """
        tk, uid = self._tk_uid(account)
        expired = bool(tk) and client.token_needs_refresh(tk)
        if tk and not force and not expired:
            return account, tk, uid
        bot = str(account.get('botToken') or '').strip()
        if not bot:
            return account, tk, uid
        upstream_uid = str(account.get('userId') or uid or '').strip()
        timeout = runtime_settings.credits_timeout(self.name)
        token = await client.exchange_user_token(
            bot, upstream_uid, org_id=self._org_id(account),
            domain_id=self._domain_id(account),
            app_id=account.get('appId') or 0,
            platform=account.get('platform') or 'win32',
            proxy=self._proxy_for(account), timeout=timeout,
            force=force or expired)
        new_tk = str(token.get('token') or '').strip()
        new_uid = str(token.get('uid') or upstream_uid or '').strip()
        org = token.get('orgId') or self._org_id(account)
        cookie = store.build_cookie(
            new_tk, new_uid, org_id=org,
            existing=self._cookie_of(account))
        patch: dict[str, Any] = {
            'cookie': cookie, 'consoleState': 'ok', 'consoleError': '',
        }
        if new_uid:
            patch['userId'] = new_uid
        if org:
            patch['orgId'] = str(org)
        saved = store.patch_account(str(account.get('uid') or ''), patch)
        updated = {**account, **patch}
        if saved:
            updated = {**updated, 'uid': str(saved.get('uid') or updated.get('uid') or '')}
        return updated, new_tk, new_uid

    # ── 模型目录 ──────────────────────────────────────────
    def _public_model(self, raw: dict) -> dict:
        """在网关骨架的字段上补 MoBook 的两处差异。

        · `credit_ratio`：网页 `model-show` 的 `multiplier` 就是「每 Token 扣
          多少墨滴」，界面上按倍率展示与排序；
        · `tool_call`：网页智能体会话是一问一答，没有工具调用通道，声明成
          True 会让客户端发出它必然丢掉的 tools 参数。
        """
        out = super()._public_model(raw)
        out['credit_ratio'] = _rate(raw.get('multiplier'))
        out['tool_call'] = False
        return out

    def _models_account(self) -> dict | None:
        """拉目录用哪个账号：优先有网页 Cookie 的（目录在网页接口上）。"""
        accounts = [a for a in self.store.list_accounts()
                    if not self.store.is_disabled(a) and self._credential(a)]
        accounts.sort(key=lambda a: 0 if self._tk_uid(a)[0] else 1)
        return accounts[0] if accounts else None

    async def _live_models(self, *, refresh: bool = False) -> list[dict]:
        """目录以网页在售清单为准（带倍率），与参考实现同口径。

        模型网关的 `/v1/models` 有 62 个 id，混着已下架模型与历史别名；把它当
        目录下发正是「客户端选到 `deepseek-v3` 然后必报错」的来源。所以只有
        网页清单拿不到时才退回内置快照（由 `list_models` 处理）。
        """
        timeout = 45 if refresh else runtime_settings.catalog_timeout(self.name)
        account = self._models_account()
        if account is None:
            return []
        try:
            account, tk, uid = await self._ensure_cookie(account)
        except PlatformError:
            return []
        if not tk:
            return []
        try:
            proxy = self._proxy_for(account)
        except PlatformError:
            proxy = None
        try:
            show = await client.fetch_model_show(
                tk, uid, proxy=proxy, timeout=timeout,
                **self._web_kwargs(account))
        except PlatformError:
            return []
        return catalog.curated(
            show, provider_models=account.get('providerModels'))

    # ── 导入 ──────────────────────────────────────────────
    def import_account(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise PlatformError('账号必须是 JSON 对象', status=400,
                                code='invalid_account')
        raw = payload.get('account') if isinstance(payload.get('account'), dict) \
            else payload
        api_key = store.normalize_key(
            _pick(raw, 'apiKey', 'api_key', 'key', 'secret'))
        # 网页前端公共常量不是账号 Key：拒绝它单独作为凭据，避免存进去后
        # 对话误走模型网关 401。导出文件里带着它是历史脏数据，导入时清成空，
        # 让账号回落到可用的网页会话。
        if api_key and not C.is_account_key(api_key):
            api_key = ''
        cookie = store.normalize_cookie(
            _pick(raw, 'cookie', 'tk', 'token', 'session', 'console_token'))
        bot_token = store.normalize_key(
            _pick(raw, 'botToken', 'bot_token'))
        cookie_fields = store.parse_cookie(cookie) if cookie else {
            'tk': '', 'uid': '', 'orgId': ''}
        org_raw = _pick(raw, 'orgId', 'org_id', 'oid', '_oid') \
            or cookie_fields.get('orgId') or ''
        org_id = str(org_raw or '').strip()
        if org_id and not org_id.isdigit():
            org_id = ''
        if cookie and not cookie_fields.get('uid'):
            fallback_uid = _pick(raw, 'userId', 'uid')
            if fallback_uid and cookie_fields.get('tk'):
                cookie = store.build_cookie(
                    cookie_fields['tk'], fallback_uid, org_id=org_id,
                    existing=cookie)
                cookie_fields = store.parse_cookie(cookie)
            else:
                raise PlatformError(
                    '只给 _tk 不够：请粘贴整段 Cookie（_tk=…; _uid=…），_uid 在'
                    '同一个 Cookie 里', status=400, code='invalid_account')
        if not api_key and not cookie and not bot_token:
            raise PlatformError(
                '需要提供 MoBook API Key、网页 Cookie 或桌面端登录态',
                status=400, code='invalid_account')
        user_id = _pick(raw, 'userId', 'user_id')
        try:
            uid = store.safe_id(
                _pick(raw, 'uid')
                or self._resolve_uid(api_key, cookie, bot_token, user_id))
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account') from exc

        old = store.read_account(uid) or {}
        account = {
            **old,
            'uid': uid,
            'apiKey': api_key or str(old.get('apiKey') or ''),
            'cookie': cookie or str(old.get('cookie') or ''),
            'name': _pick(raw, 'name') or str(old.get('name') or ''),
            'nickname': _pick(raw, 'nickname', 'displayName')
            or str(old.get('nickname') or ''),
            'email': _pick(raw, 'email') or str(old.get('email') or ''),
            'proxy': _pick(raw, 'proxy', 'egress') or str(old.get('proxy') or ''),
            'source': _pick(raw, 'source') or str(old.get('source') or 'manual'),
            'lastRefreshError': '',
            'loginState': '正常',
        }
        if org_id:
            account['orgId'] = org_id
        metadata = (
            ('botToken', ('botToken', 'bot_token')),
            ('userId', ('userId', 'user_id')),
            ('domainId', ('domainId', 'domain_id')),
            ('appId', ('appId', 'app_id')),
            ('platform', ('platform', 'os')),
            ('deviceId', ('deviceId', 'device_id')),
            ('botName', ('botName', 'bot_name')),
            ('environment', ('environment', 'env')),
            ('apiGatewayBaseUrl', ('apiGatewayBaseUrl', 'gatewayBaseUrl',
                                   'baseUrl', 'base_url')),
            ('appVersion', ('appVersion', 'app_version')),
            ('defaultModel', ('defaultModel', 'default_model')),
        )
        for target, keys in metadata:
            value = _pick(raw, *keys) or str(old.get(target) or '')
            if value:
                account[target] = value
        self._credits.pop(uid, None)
        return store.public_account(store.save_account(account))

    def _resolve_uid(self, api_key: str, cookie: str,
                     bot_token: str = '', user_id: str = '') -> str:
        for account in store.list_accounts():
            existing = str(account.get('uid') or '')
            if not existing:
                continue
            if api_key and str(account.get('apiKey') or '') == api_key:
                return existing
            if cookie and str(account.get('cookie') or '') == cookie:
                return existing
            if bot_token and str(account.get('botToken') or '') == bot_token:
                return existing
        return store.derive_uid(api_key or cookie or bot_token or user_id)

    # ── 从本机客户端导入 ──────────────────────────────────
    def import_from_desktop(self, *, realm: str | None = None) -> dict:
        """一键导入本机 MoBook 桌面端已登录的 Cookie 与 API Key（只读）。

        接口返回结构与手工导入一致。客户端没装 / 没登录 / 解密失败都只是返回
        空列表，由前端提示用户先在客户端里登录，而不是把整次导入报红。
        `realm` 只为符合路由的统一签名（MoBook 是单区域平台，忽略）。
        """
        from . import desktop  # noqa: PLC0415 —— desktop 只被这条路径使用

        imported: list[dict] = []
        failed: list[dict] = []
        for entry in desktop.read_accounts():
            try:
                imported.append(self.import_account(entry))
            except PlatformError as exc:
                failed.append({'error': exc.message, 'code': exc.code})
            except ValueError as exc:
                failed.append({'error': str(exc), 'code': 'invalid_account'})
        return {
            'platform': self.name,
            'sources': desktop.storage_paths(),
            'imported': imported,
            'failed': failed,
        }

    def import_local_bundle(self, files: object) -> dict:
        """登录器「从本机导入」：解用户电脑上传的 Cookie 库 + DPAPI 主密钥 + YAML。

        与 `import_from_desktop` 的区别只在**文件从哪来**：那条路径读的是
        token-farm 所在机器，这里读的是用户电脑（经登录器上传）。登录器只做
        机器绑定的 DPAPI 解包，AES-GCM 与 Cookie / YAML 语义都在
        `desktop.read_bundle`。
        """
        from . import desktop  # noqa: PLC0415

        imported: list[dict] = []
        failed: list[dict] = []
        for entry in desktop.read_bundle(files):
            try:
                imported.append(self.import_account(entry))
            except PlatformError as exc:
                failed.append({'error': exc.message, 'code': exc.code})
            except ValueError as exc:
                failed.append({'error': str(exc), 'code': 'invalid_account'})
        return {'platform': self.name, 'imported': imported, 'failed': failed}

    @staticmethod
    def local_import_spec() -> dict:
        """manifest 里「从本机读哪些文件」的清单（客户端读、服务端解）。

        MoBook 桌面端有两份凭据：Cookie 库在 `Partitions\\ai\\Network\\Cookies`
        （Chromium DPAPI + AES-256-GCM，需 `Local State` 解主密钥），API Key 在
        明文 `.mobook-harness\\.credentials.yaml`。两份都可能有，所以清单里都列：
        Cookie 库走 `dpapi` 段（主密钥在用户机器解，AES-GCM 仍在服务端），
        YAML 原样上传。`MOBOOK_USER_DATA_DIR` 可覆盖 `%APPDATA%\\mobook`。
        """
        from . import desktop  # noqa: PLC0415

        base = '%APPDATA%/mobook'
        cookie_rel = desktop.COOKIE_REL.as_posix()
        files = [
            {'name': 'Cookies', 'path': f'{base}/{cookie_rel}',
             'env': 'MOBOOK_USER_DATA_DIR',
             'subdir': 'Partitions/ai/Network'},
            {'name': 'Cookies',
             'path': f'{base}/{desktop.LEGACY_COOKIE_REL.as_posix()}',
             'env': 'MOBOOK_USER_DATA_DIR'},
            # 只用来解 DPAPI 主密钥，不上传。
            {'name': desktop.LOCAL_STATE_NAME,
             'path': f'{base}/{desktop.LOCAL_STATE_NAME}',
             'env': 'MOBOOK_USER_DATA_DIR', 'send': False},
            # 桌面客户端运行态：userId / botToken / appId / deviceId / environment。
            {'name': desktop.METADATA_FILE,
             'path': f'~/{desktop.HARNESS_DIR}/{desktop.METADATA_FILE}',
             'env': 'MOBOOK_HARNESS_HOME'},
            {'name': desktop.METADATA_FILE,
             'path': f'~/{desktop.HARNESS_DIR}/{desktop.METADATA_FILE}',
             'env': 'DSH_HOME'},
            # 明文 YAML 里的账号 API Key（dcg-sk-…），直接上传。
            {'name': desktop.CREDENTIALS_FILE,
             'path': f'~/{desktop.HARNESS_DIR}/{desktop.CREDENTIALS_FILE}',
             'env': 'MOBOOK_HARNESS_HOME'},
            {'name': desktop.CREDENTIALS_FILE,
             'path': f'~/{desktop.HARNESS_DIR}/{desktop.CREDENTIALS_FILE}',
             'env': 'DSH_HOME'},
        ]
        return {
            'files': files,
            'dpapi': [
                {'file': desktop.LOCAL_STATE_NAME,
                 'key_path': 'os_crypt.encrypted_key', 'out': 'master-key'},
            ],
        }

    # ── 刷新 / 探活 ───────────────────────────────────────
    async def refresh_account(self, account_id: str, *,
                              force: bool = False) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        raw_key = str(account.get('apiKey') or '').strip()
        # 只认真正的账号 Key：网页 appKey 公共常量与 `_tk` 都不能拿去调模型
        # 网关（会得到假的 401）。`_credential` 把 Cookie / botToken 算作可
        # 对话凭据，但网关探活只看 Key。
        api_key = raw_key if C.is_account_key(raw_key) else ''
        tk, u = self._tk_uid(account)
        proxy = self._proxy_for(account)
        timeout = runtime_settings.credits_timeout(self.name)
        patch: dict[str, Any] = {'refreshedAt': store.iso_from_epoch(time.time())}

        # 桌面端 0.5.14：只有 botToken，或 Cookie 里的 user token 已过期 /
        # 快过期时，用 botToken 换一份新的 user token 落盘；换到后与网页
        # Cookie 同权，后续签到 / 任务 / 取 Key 都能用。
        bot = str(account.get('botToken') or '').strip()

        async def exchange_session(*, force: bool = False) -> bool:
            nonlocal account, tk, u
            if not bot:
                return False
            try:
                token = await client.exchange_user_token(
                    bot, str(account.get('userId') or u or '').strip(),
                    org_id=self._org_id(account),
                    domain_id=self._domain_id(account),
                    app_id=account.get('appId') or 0,
                    platform=account.get('platform') or 'win32',
                    proxy=proxy, timeout=timeout, force=force)
            except PlatformError as exc:
                patch['lastRefreshError'] = exc.message[:200]
                return False
            tk = str(token.get('token') or '').strip()
            u = str(token.get('uid') or account.get('userId')
                    or u or '').strip()
            org = token.get('orgId') or self._org_id(account)
            cookie = store.build_cookie(
                tk, u, org_id=org,
                existing=self._cookie_of(account))
            patch['cookie'] = cookie
            if u:
                patch['userId'] = u
            if org:
                patch['orgId'] = str(org)
            account = {**account, **patch}
            if org:
                account['orgId'] = str(org)
            if u:
                account['userId'] = u
            return bool(tk)

        if not tk or client.token_needs_refresh(tk):
            await exchange_session()

        if not api_key and not tk:
            if patch.get('lastRefreshError'):
                store.patch_account(uid, patch)
                raise PlatformError(patch['lastRefreshError'], status=401,
                                    code='login_expired')
            raise PlatformError('MoBook 账号缺少 API Key / 网页 Cookie',
                                status=401, code='login_expired')

        web_kwargs = self._web_kwargs(account)
        # 只有网页 Cookie 的账号：借它去取账号级 API Key（网页作用域 40 +
        # 桌面作用域 200/210）。取到就落盘，后续对话改用模型网关（真流式 /
        # token 用量 / 图片）；取不到就留空，回落网页会话，不算登录失效。
        key_invalid = False
        if not api_key and tk:
            key_kwargs = dict(web_kwargs)
            for source, target in (('deviceId', 'device_id'),
                                   ('botName', 'bot_name'),
                                   ('appId', 'app_id'),
                                   ('platform', 'platform')):
                value = str(account.get(source) or '').strip()
                if value:
                    key_kwargs[target] = value
            started = time.time()
            try:
                discovered = await client.fetch_api_key(
                    tk, u, proxy=proxy, timeout=timeout, **key_kwargs)
            except Exception:  # noqa: BLE001 —— 取不到 Key 不该让探活失败
                discovered = ''
            if C.is_account_key(discovered):
                api_key = discovered
                patch['apiKey'] = discovered
                config = None
                last_cfg = getattr(client, 'last_api_key_config', None)
                if callable(last_cfg):
                    try:
                        config = last_cfg(tk, u, since=started)
                    except TypeError:
                        config = last_cfg(tk, u)
                    except Exception:  # noqa: BLE001
                        config = None
                if isinstance(config, dict):
                    default_model = str(config.get('defaultModel') or '').strip()
                    if default_model:
                        patch['defaultModel'] = default_model
                    chat_base = client.identity.normalize_base_url(config.get('baseUrl'))
                    if chat_base:
                        patch['apiKeyBaseUrl'] = chat_base
                    provider_models = _compact_provider_models(
                        config.get('models'))
                    if provider_models:
                        patch['providerModels'] = provider_models
        if api_key:
            auth = {'key': api_key, **web_kwargs}
            env = str(account.get('environment') or '').strip()
            if env:
                auth['environment'] = env
            base = self._base_url(account)
            if base and base != C.GATEWAY:
                auth['base_url'] = base
            try:
                await client.fetch_models(auth, proxy=proxy, timeout=timeout)
            except PlatformError as exc:
                if exc.status == 401:
                    key_invalid = True
                    patch['loginState'] = '登录已失效'
                    patch['lastRefreshError'] = exc.message[:200]
            else:
                patch['loginState'] = '正常'
                patch['lastRefreshError'] = ''

        cookie_invalid = False
        if tk:
            user: dict | None = None
            user_error: PlatformError | None = None
            for attempt in range(2):
                try:
                    user = await client.fetch_user(tk, u, proxy=proxy,
                                                   timeout=timeout,
                                                   **web_kwargs)
                except PlatformError as exc:
                    user_error = exc
                    # Cookie 里的 user token 被服务端提前作废时，botToken
                    # 还能换一份新的：重试一次，别直接把账号标成掉登录。
                    if attempt == 0 and exc.status == 401 and bot \
                            and await exchange_session(force=True):
                        web_kwargs = self._web_kwargs(account)
                        continue
                    break
                else:
                    user_error = None
                    break
            if user_error is not None:
                cookie_invalid = user_error.status == 401
                patch['consoleState'] = 'expired' if cookie_invalid else 'error'
                patch['consoleError'] = user_error.message[:200]
                if not api_key:
                    patch['loginState'] = '登录已失效'
                    patch['lastRefreshError'] = user_error.message[:200]
            else:
                user = user or {}
                patch['consoleState'] = 'ok'
                patch['consoleError'] = ''
                nickname = str(user.get('name') or '')
                if nickname and not str(account.get('nickname') or ''):
                    patch['nickname'] = nickname
                mobile = str(user.get('mobile') or '')
                if mobile and not str(account.get('name') or ''):
                    patch['name'] = mobile
                user_id = user.get('id')
                if user_id not in (None, '') and not str(
                        account.get('userId') or ''):
                    patch['userId'] = str(user_id)

        saved = store.patch_account(uid, patch)
        if key_invalid or (cookie_invalid and not api_key):
            raise PlatformError(patch.get('lastRefreshError') or 'MoBook 凭据已失效',
                                status=401, code='login_expired')
        return store.public_account(saved)

    # ── 签到 ──────────────────────────────────────────────
    async def checkin(self, account_id: str) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        account, tk, u = await self._ensure_cookie(account)
        if not tk:
            raise PlatformError('该账号没有绑定网页 Cookie，无法签到',
                                status=400, code='no_cookie')
        timeout = runtime_settings.credits_timeout(self.name)
        proxy = self._proxy_for(account)
        web_kwargs = self._web_kwargs(account)
        activity = await client.checkin_activity(
            tk, u, proxy=proxy, timeout=timeout,
            app_id=self._app_scope(account),
            app_version=self._app_version(account), **web_kwargs)
        if activity is None:
            return {
                'ok': False, 'checked_in': False, 'already': False,
                'credits': 0, 'earned_credit': 0, 'reward': 0,
                'message': '当前没有进行中的签到活动', 'uid': uid,
                'realm': store.STORE.realm,
            }
        if activity['claimedToday']:
            message = '今日已签到'
            self._write_checkin(uid, ok=True, reward=0, message=message,
                                result='already')
            return {
                'ok': True, 'checked_in': True, 'already': True,
                'credits': 0, 'earned_credit': 0, 'reward': 0,
                'message': message, 'uid': uid, 'realm': store.STORE.realm,
            }

        try:
            claimed = await client.claim_checkin(
                tk, u, activity['activityId'], proxy=proxy, timeout=timeout,
                app_version=self._app_version(account), **web_kwargs)
        except PlatformError as exc:
            if exc.status == 401:
                store.patch_account(uid, {'loginState': '登录已失效',
                                          'consoleState': 'expired'})
            self._write_checkin(uid, ok=False, reward=0, message=exc.message)
            raise

        updated = client.parse_checkin_activity(claimed) \
            if isinstance(claimed, dict) else None
        reward = int((updated or {}).get('dailyAmount')
                     or activity.get('dailyAmount') or 0)
        message = '签到成功'
        self._write_checkin(uid, ok=True, reward=reward, message=message)
        self._credits.pop(uid, None)
        result = {
            'ok': True, 'checked_in': True, 'already': False,
            'credits': 0, 'earned_credit': reward, 'reward': reward,
            'message': message, 'uid': uid, 'realm': store.STORE.realm,
            'activity_id': activity.get('activityId'),
            'activity_name': str(activity.get('name') or ''),
        }
        if updated:
            result['continuous_days'] = _int(updated.get('claimedDays'))
            result['total_claimed'] = _int(updated.get('totalClaimed'))
        return result

    @staticmethod
    def _write_checkin(uid: str, *, ok: bool, reward: int, message: str,
                       result: str = '') -> None:
        try:
            store.patch_account(uid, {
                'checkin': {
                    'last_at': int(time.time()),
                    'last_result': result or ('ok' if ok else 'error'),
                    'reward': reward,
                    'checked_day': _today() if ok else '',
                    'message': message[:200],
                },
            })
        except (FileNotFoundError, ValueError, OSError):
            pass

    # ── 任务面板（成长任务 / 活跃奖励兑换 / 补签）──────────────
    @staticmethod
    def _task_cache(account: dict) -> dict:
        cached = account.get('taskCache')
        return dict(cached) if isinstance(cached, dict) else {}

    def _write_task_cache(self, account_id: str, **fields: Any) -> None:
        try:
            account = self._require(account_id)
            cache = self._task_cache(account)
            cache.update(fields)
            cache['syncedAt'] = int(time.time())
            store.patch_account(account_id, {'taskCache': cache})
        except (PlatformError, OSError, ValueError):
            pass

    @staticmethod
    async def _safe_read(coro) -> tuple[Any, PlatformError | None]:
        try:
            return await coro, None
        except PlatformError as exc:
            return None, exc
        except Exception as exc:  # noqa: BLE001
            return None, PlatformError(str(exc) or '墨宝任务接口读取失败',
                                        status=502, code='upstream_error')

    @staticmethod
    def _checkin_view(account: dict, activity: object) -> dict | None:
        stored = account.get('checkin') \
            if isinstance(account.get('checkin'), dict) else {}
        if isinstance(activity, dict):
            claimed = bool(activity.get('claimedToday'))
            checked_day = str(stored.get('checked_day') or '')
            earned = _int(stored.get('reward')) \
                if checked_day == _today() else 0
            daily = _int(activity.get('dailyAmount'))
            return {
                'ok': True,
                'already': claimed,
                'checked_in': claimed,
                'message': '今日已签到' if claimed else (
                    f'今日未签到（每日 +{daily} 墨滴）' if daily else '今日未签到'),
                'earned_credit': earned,
                'earned_this_run': 0,
                'earned_at': stored.get('last_at'),
                'continuous_days': _int(activity.get('claimedDays')),
                'checked_days': _int(activity.get('claimedDays')),
                'total_claimed': _int(activity.get('totalClaimed')),
                'daily_amount': daily,
                'previous_point': _int(activity.get('previousPoint')),
                'product_name': str(activity.get('productName') or ''),
                'activity_id': activity.get('activityId'),
                'activity_name': str(activity.get('name') or ''),
                'end_time': str(activity.get('endTime') or ''),
            }
        if stored:
            result = str(stored.get('last_result') or '')
            already = result == 'already'
            return {
                'ok': result in ('ok', 'already'),
                'already': already,
                'checked_in': already,
                'message': str(stored.get('message') or (
                    '今日已签到' if already else '')),
                'earned_credit': _int(stored.get('reward')),
                'earned_this_run': 0,
                'earned_at': stored.get('last_at'),
                'continuous_days': _int(stored.get('continuous_days')),
                'checked_day': str(stored.get('checked_day') or ''),
            }
        return None

    def _task_snapshot_from_views(
            self, account: dict, checkin: dict | None,
            tasks: list[dict], stat: dict | None,
            rewards: list[dict], *, synced_at: int,
            errors: list[dict], records: list[dict] | None = None,
            year_active: dict | None = None,
            today: datetime.date | None = None) -> dict:
        uid = str(account.get('uid') or '')
        stat_view = stat or {}
        active_days = stat_view.get('active_days')
        dialogued_days, makeup_days = _active_calendar(records, today) \
            if today else ([], [])
        current_date = today or datetime.date.today()
        options = _makeup_options(current_date, dialogued_days)
        active = {
            'stat': stat_view,
            'rewards': rewards,
            'active_days': active_days,
            'makeup_cards': stat_view.get('makeup_cards'),
            'redeem_counts': stat_view.get('redeem_counts'),
            'dialogued_days': dialogued_days,
            'makeup_days': makeup_days,
            'today_dialogued': current_date.day in set(dialogued_days),
            'year_active': year_active or None,
        }
        task_groups = _group_tasks(tasks)
        return {
            'uid': uid,
            'nickname': str(account.get('nickname')
                            or account.get('name') or ''),
            'realm': store.STORE.realm,
            'checkin': checkin,
            'tasks': tasks,
            'task_groups': task_groups,
            'active': active,
            'active_stat': stat_view or None,
            'active_rewards': rewards,
            'makeup_cards': stat_view.get('makeup_cards'),
            'active_records': records if isinstance(records, list) else [],
            'active_month': f'{current_date.year:04d}-{current_date.month:02d}',
            'dialogued_days': dialogued_days,
            'makeup_days': makeup_days,
            'makeup_options': options,
            'today_dialogued': current_date.day in set(dialogued_days),
            'year_active': year_active or None,
            'active_rate': (year_active or {}).get('active_rate'),
            'invite_codes': [],
            'synced_at': int(synced_at),
            'errors': errors,
        }

    async def task_status(self, account_id: str) -> dict:
        """任务面板只读快照：签到 + 成长计划任务 + 活跃奖励 + 补签卡。

        各接口独立容错；任一接口失败只记入 `errors`，不拖垮其它分段。
        不在这里做任何写操作（签到 / 领取任务奖励 / 兑换 / 补签都由
        `run_task` 显式触发）。
        """
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        account, tk, u = await self._ensure_cookie(account)
        if not tk:
            raise PlatformError('该账号没有绑定网页 Cookie，无法读取任务',
                                status=400, code='no_cookie')
        proxy = self._proxy_for(account)
        timeout = runtime_settings.credits_timeout(self.name)
        cached = self._task_cache(account)
        errors: list[dict] = []
        web_kwargs = self._web_kwargs(account)
        task_kwargs = self._task_kwargs(account)
        today_date = datetime.date.today()

        async def read(endpoint: str, coro) -> Any:
            value, err = await self._safe_read(coro)
            if err is not None:
                errors.append({'endpoint': endpoint, 'code': err.code,
                               'message': err.message})
            return value, err is None

        (activity, activity_ok), (tasks_raw, tasks_ok), \
            (stat_raw, stat_ok), (records_raw, records_ok), \
            (year_raw, year_ok) = await asyncio.gather(
                read('checkin/activity', client.checkin_activity(
                    tk, u, proxy=proxy, timeout=timeout,
                    app_id=self._app_scope(account),
                    app_version=self._app_version(account), **web_kwargs)),
                read('activity/tasks', client.fetch_tasks(
                    tk, u, proxy=proxy, timeout=timeout, **task_kwargs)),
                read('activity/active-stat', client.fetch_active_stat(
                    tk, u, proxy=proxy, timeout=timeout, **web_kwargs)),
                read('activity/active-list', client.fetch_active_records(
                    tk, u, current_month=True, proxy=proxy, timeout=timeout,
                    **web_kwargs)),
                read('activity/year-active-stat',
                     client.fetch_year_active_stat(
                         tk, u, proxy=proxy, timeout=timeout, **web_kwargs)),
            )

        rewards_raw: object = None
        rewards_ok = False
        stat_view = _stat_view(stat_raw) if stat_ok and isinstance(stat_raw, dict) \
            else None
        stat_id = stat_view.get('stat_id') if stat_view else None
        if stat_id is not None:
            rewards_raw, rewards_ok = await read(
                'activity/active-rewards',
                client.fetch_active_rewards(tk, u, stat_id, proxy=proxy,
                                            timeout=timeout, **web_kwargs))

        tasks_source: list = tasks_raw if tasks_ok and isinstance(
            tasks_raw, list) else []
        if not tasks_ok and isinstance(cached.get('tasks'), list):
            tasks_source = cached['tasks']
        tasks = [_task_view(item, index)
                 for index, item in enumerate(tasks_source)
                 if isinstance(item, dict)]

        rewards: list[dict] = []
        if rewards_ok and isinstance(rewards_raw, list):
            rewards = [_reward_view(item, index)
                       for index, item in enumerate(rewards_raw)
                       if isinstance(item, dict)]
        elif not rewards_ok and isinstance(cached.get('activeRewards'), list):
            rewards = [_reward_view(item, index)
                       for index, item in enumerate(cached['activeRewards'])
                       if isinstance(item, dict)]
        if stat_view is None and isinstance(cached.get('activeStat'), dict):
            stat_view = _stat_view(cached['activeStat'])
        active_days = _int((stat_view or {}).get('active_days'))
        for reward in rewards:
            unlock_days = _int_or_none(reward.get('unlock_days'))
            if not reward.get('reached') and unlock_days is not None:
                reward['reached'] = active_days >= unlock_days

        records: list[dict] = []
        if records_ok and isinstance(records_raw, list):
            records = [row for row in records_raw if isinstance(row, dict)]
        elif not records_ok and isinstance(cached.get('activeRecords'), list):
            records = [row for row in cached['activeRecords']
                       if isinstance(row, dict)]
        year_active: dict | None = None
        if year_ok and isinstance(year_raw, dict):
            year_active = year_raw
        elif isinstance(cached.get('yearActive'), dict):
            year_active = cached['yearActive']

        if activity_ok and isinstance(activity, dict):
            checkin = self._checkin_view(account, activity)
        else:
            cached_checkin = cached.get('checkin')
            checkin = self._checkin_view(account, None)
            if isinstance(cached_checkin, dict):
                checkin = cached_checkin

        synced_at = int(time.time())
        snapshot = self._task_snapshot_from_views(
            account, checkin, tasks, stat_view, rewards,
            synced_at=synced_at, errors=errors, records=records,
            year_active=year_active, today=today_date)

        if tasks_ok or stat_ok or records_ok or year_ok \
                or (activity_ok and isinstance(activity, dict)):
            fields: dict[str, Any] = {}
            if tasks_ok:
                fields['tasks'] = tasks
            if stat_ok and stat_view is not None:
                fields['activeStat'] = stat_view
            if rewards_ok:
                fields['activeRewards'] = rewards
            if records_ok:
                fields['activeRecords'] = records
            if year_ok and isinstance(year_active, dict):
                fields['yearActive'] = year_active
            if activity_ok and checkin is not None:
                fields['checkin'] = checkin
            if fields:
                self._write_task_cache(account_id, **fields)
        else:
            cached_ts = int(cached.get('syncedAt') or 0)
            snapshot['synced_at'] = cached_ts
        return snapshot

    async def run_task(self, account_id: str, action: str, **params: Any) -> dict:
        """任务动作：`sync` / `checkin` / `complete_task` / `redeem_reward`
        / `makeup`。"""
        name = str(action or '').strip().lower()
        async with self._task_lock(str(account_id)):
            if name == 'sync':
                snapshot = await self.task_status(account_id)
                snapshot.update({'ok': True, 'action': 'sync'})
                return snapshot
            if name == 'checkin':
                return await self._task_checkin(account_id)
            if name in ('complete_task', 'complete', 'claim_task',
                        'growth_task', 'task_complete'):
                return await self._complete_growth_tasks(
                    account_id,
                    task_id=str(params.get('task_id')
                                or params.get('activity_id')
                                or params.get('user_task_id') or ''))
            if name in ('accept_task', 'start_task'):
                return await self._complete_growth_tasks(
                    account_id,
                    task_id=str(params.get('task_id')
                                or params.get('activity_id') or ''))
            if name in ('redeem_reward', 'redeem_active_reward',
                        'claim_reward', 'active_reward', 'claim_active_reward',
                        'exchange_reward', 'exchange_active_reward',
                        'redeem_checkin_reward', 'claim_checkin_reward',
                        'checkin_reward', 'redeem_activity_reward',
                        'exchange_checkin_reward'):
                return await self._redeem_active_rewards(
                    account_id,
                    reward_id=(params.get('reward_id')
                               or params.get('user_active_reward_id')
                               or params.get('userActiveRewardId')
                               or params.get('id')),
                    stat_id=(params.get('stat_id')
                             or params.get('user_active_stat_id')
                             or params.get('active_stat_id')
                             or params.get('userActiveStatId')))
            if name in ('makeup', 'makeup_checkin', 'makeup_record',
                        'makeup_active_record'):
                return await self._task_makeup(
                    account_id,
                    params.get('date') or params.get('makeup_time')
                    or params.get('makeupTime') or params.get('makeup_date')
                    or params.get('day') or params.get('date_str'))
            if name in ('redeem', 'redeem_code'):
                reward_id = (params.get('reward_id')
                             or params.get('user_active_reward_id')
                             or params.get('userActiveRewardId'))
                if reward_id not in (None, ''):
                    return await self._redeem_active_rewards(
                        account_id, reward_id=reward_id,
                        stat_id=(params.get('stat_id')
                                 or params.get('user_active_stat_id')
                                 or params.get('userActiveStatId')))
        raise PlatformError(f'不支持的任务动作 {name!r}', status=400,
                            code='task_unsupported')

    async def _task_checkin(self, account_id: str) -> dict:
        result = await self.checkin(account_id)
        snapshot = await self.task_status(account_id)
        earned = int(result.get('earned_credit') or 0)
        checkin = dict(snapshot.get('checkin') or {})
        checkin.update({
            'ok': bool(result.get('ok')),
            'already': bool(result.get('already')),
            'checked_in': bool(result.get('ok')),
            'message': str(result.get('message') or ''),
            'earned_credit': earned,
            'earned_this_run': earned,
        })
        snapshot.update({'ok': bool(result.get('ok')), 'action': 'checkin',
                         'checkin': checkin})
        return snapshot

    async def _complete_growth_tasks(self, account_id: str,
                                     task_id: str = '') -> dict:
        account = self._require(account_id)
        account, tk, u = await self._ensure_cookie(account)
        if not tk:
            raise PlatformError('该账号没有绑定网页 Cookie，无法处理成长任务',
                                status=400, code='no_cookie')
        proxy = self._proxy_for(account)
        timeout = runtime_settings.credits_timeout(self.name)
        web_kwargs = self._web_kwargs(account)
        raw_tasks = await client.fetch_tasks(
            tk, u, proxy=proxy, timeout=timeout,
            **self._task_kwargs(account))
        tasks = [_task_view(item, index)
                 for index, item in enumerate(raw_tasks or [])
                 if isinstance(item, dict)]
        target_ref = str(task_id or '').strip()
        explicit = bool(target_ref)
        if explicit:
            target = next((task for task in tasks if target_ref in {
                str(task.get('task_id') or ''),
                str(task.get('activity_id') or ''),
                str(task.get('user_task_id') or ''),
            }), None)
            if target is None:
                raise PlatformError(f'成长任务不存在：{target_ref}',
                                    status=404, code='task_not_found')
            targets = [target]
        else:
            # 活动已结束的任务也进批次：会被判成 skipped，让用户看到
            # 「为什么这条没动」，而不是悄悄消失。
            targets = [task for task in tasks
                       if not task.get('done')
                       and (task.get('auto')
                            or task.get('manual_reason') == 'expired')]

        results: list[dict[str, Any]] = []
        new_count = already_count = skipped_count = fail_count = 0
        for task in targets:
            status = str(task.get('status') or '')
            base = {'task_id': str(task.get('task_id') or ''),
                    'title': str(task.get('title') or ''),
                    'status': status}
            for extra in ('jump_link', 'qr_code_url', 'rule_name',
                          'product_name', 'skill_name'):
                if task.get(extra):
                    base[extra] = str(task.get(extra))
            if not task.get('active', True) and status != 'claimed':
                if explicit:
                    raise PlatformError(
                        f'该任务的活动已结束：{base["title"] or base["task_id"]}',
                        status=400, code='task_expired')
                results.append({
                    **base, 'ok': False, 'skipped': True,
                    'manual_reason': 'expired',
                    'error': '该任务的活动已结束',
                })
                skipped_count += 1
                continue
            if status == 'claimed':
                results.append({**base, 'ok': True, 'already': True})
                already_count += 1
                continue
            if status == 'doing':
                results.append({
                    **base, 'ok': False, 'skipped': True,
                    'manual_reason': 'client',
                    'error': '需在墨宝客户端完成该任务',
                })
                skipped_count += 1
                continue
            if status == 'claimable':
                activity_id = task.get('activity_id')
                user_task_id = task.get('user_task_id')
                if activity_id is None or user_task_id is None:
                    if explicit:
                        raise PlatformError('任务信息缺失，无法领取墨滴',
                                            status=400, code='task_incomplete')
                    results.append({**base, 'ok': False,
                                    'error': '任务信息缺失'})
                    fail_count += 1
                    continue
                try:
                    updated = await client.claim_task_points(
                        tk, u, user_task_id, activity_id, proxy=proxy,
                        timeout=timeout, **web_kwargs)
                except PlatformError as exc:
                    if explicit:
                        raise
                    results.append({**base, 'ok': False,
                                    'error': exc.message, 'code': exc.code})
                    fail_count += 1
                    continue
                updated_view = _maybe_normalize_task(updated, 0) if updated \
                    else {}
                reward = (_int(updated_view.get('claimed_points'))
                          or _int(updated_view.get('reward_points'))
                          or _int(task.get('reward_points')))
                results.append({
                    **base, 'ok': True, 'already': False,
                    'status': 'claimed', 'reward_points': reward,
                })
                new_count += 1
                continue
            if status == 'todo':
                activity_id = task.get('activity_id')
                if activity_id is None:
                    if explicit:
                        raise PlatformError('任务信息缺失，无法领取任务',
                                            status=400, code='task_incomplete')
                    results.append({**base, 'ok': False,
                                    'error': '任务信息缺失'})
                    fail_count += 1
                    continue
                try:
                    await client.accept_task(tk, u, activity_id, proxy=proxy,
                                             timeout=timeout, **web_kwargs)
                except PlatformError as exc:
                    if explicit:
                        raise
                    results.append({**base, 'ok': False,
                                    'error': exc.message, 'code': exc.code})
                    fail_count += 1
                    continue
                results.append({
                    **base, 'ok': True, 'already': False, 'status': 'doing',
                    'message': '已领取任务，请在墨宝客户端或网页完成',
                })
                new_count += 1
                continue

        self._credits.pop(str(account.get('uid') or ''), None)
        snapshot = await self.task_status(account_id)
        snapshot.update({
            'ok': fail_count == 0,
            'action': 'complete_task',
            'results': results,
            'done_count': new_count + already_count,
            'new_count': new_count,
            'already_count': already_count,
            'skipped_count': skipped_count,
            'fail_count': fail_count,
            'task_total': len(tasks),
            'task_done': sum(1 for task in tasks if task.get('done')),
            'auto_pending': sum(1 for task in tasks
                                if task.get('auto') and not task.get('done')),
        })
        if not results:
            snapshot['message'] = '没有可自动完成的成长任务'
        if explicit and results:
            first = results[0]
            snapshot['task_id'] = str(first.get('task_id') or '')
            snapshot['already_completed'] = bool(first.get('already'))
            snapshot['desc'] = str(first.get('message')
                                   or first.get('error') or '')
        return snapshot

    async def _redeem_active_rewards(self, account_id: str, *,
                                     reward_id: object = None,
                                     stat_id: object = None) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        account, tk, u = await self._ensure_cookie(account)
        if not tk:
            raise PlatformError('该账号没有绑定网页 Cookie，无法兑换奖励',
                                status=400, code='no_cookie')
        proxy = self._proxy_for(account)
        timeout = runtime_settings.credits_timeout(self.name)
        web_kwargs = self._web_kwargs(account)
        sid: object = stat_id if stat_id not in (None, '') else None
        if sid is None:
            stat = await client.fetch_active_stat(tk, u, proxy=proxy,
                                                  timeout=timeout,
                                                  **web_kwargs)
            sid = _stat_view(stat).get('stat_id')
        if sid is None:
            raise PlatformError('墨宝没有返回活跃统计 id', status=502,
                                code='bad_upstream')

        explicit = reward_id not in (None, '')
        results: list[dict[str, Any]] = []
        redeemed_count = fail_count = 0
        if explicit:
            target_id = reward_id
            updated = await client.redeem_active_reward(
                tk, u, sid, target_id, proxy=proxy, timeout=timeout,
                **web_kwargs)
            view = _reward_view(updated) if updated else {}
            reward_num = _int(view.get('reward_id')) or _int(target_id)
            results.append({
                'ok': True,
                'reward_id': reward_num,
                'name': str(view.get('name') or ''),
                'ink_drops': _int(view.get('ink_drops')),
                'makeup_cards': _int(view.get('makeup_cards')),
            })
            redeemed_count = 1
        else:
            raw_rewards = await client.fetch_active_rewards(
                tk, u, sid, proxy=proxy, timeout=timeout, **web_kwargs)
            rewards = [_reward_view(item, index)
                       for index, item in enumerate(raw_rewards or [])
                       if isinstance(item, dict)]
            available = [item for item in rewards
                         if str(item.get('status') or '') == 'available'
                         and _int(item.get('reward_id')) > 0]
            if not available:
                raise PlatformError('当前没有可兑换的活跃奖励', status=400,
                                    code='no_active_reward')
            for item in available:
                rid = _int(item.get('reward_id'))
                try:
                    updated = await client.redeem_active_reward(
                        tk, u, sid, rid, proxy=proxy, timeout=timeout,
                        **web_kwargs)
                except PlatformError as exc:
                    results.append({
                        'ok': False, 'reward_id': rid,
                        'name': str(item.get('name') or ''),
                        'error': exc.message, 'code': exc.code,
                    })
                    fail_count += 1
                    continue
                view = _reward_view(updated) if updated else {}
                results.append({
                    'ok': True,
                    'reward_id': rid,
                    'name': str(item.get('name')
                                or view.get('name') or ''),
                    'ink_drops': (_int(view.get('ink_drops'))
                                  or _int(item.get('ink_drops'))),
                    'makeup_cards': (_int(view.get('makeup_cards'))
                                     or _int(item.get('makeup_cards'))),
                })
                redeemed_count += 1

        self._credits.pop(uid, None)
        snapshot = await self.task_status(account_id)
        total_ink = sum(_int(item.get('ink_drops')) for item in results
                        if item.get('ok'))
        total_cards = sum(_int(item.get('makeup_cards')) for item in results
                          if item.get('ok'))
        desc = f'兑换成功 +{total_ink} 墨滴'
        if total_cards:
            desc += f' · +{total_cards} 张补登卡'
        snapshot.update({
            'ok': fail_count == 0,
            'action': 'redeem_reward',
            'results': results,
            'redeemed_count': redeemed_count,
            'fail_count': fail_count,
            'desc': desc,
        })
        if explicit and results:
            snapshot['reward_id'] = _int(results[0].get('reward_id'))
        return snapshot

    async def _task_makeup(self, account_id: str,
                           date_value: object) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        account, tk, u = await self._ensure_cookie(account)
        if not tk:
            raise PlatformError('该账号没有绑定网页 Cookie，无法补签',
                                status=400, code='no_cookie')
        makeup_time = _makeup_time(date_value)
        proxy = self._proxy_for(account)
        timeout = runtime_settings.credits_timeout(self.name)
        result = await client.makeup_active_record(
            tk, u, makeup_time, proxy=proxy, timeout=timeout,
            **self._web_kwargs(account))
        self._credits.pop(uid, None)
        snapshot = await self.task_status(account_id)
        ok = result.get('makeup') is not False \
            if isinstance(result, dict) else True
        snapshot.update({
            'ok': ok,
            'action': 'makeup',
            'makeup_time': makeup_time,
            'makeup_date': makeup_time[:10],
            'result': result,
            'desc': '补签成功' if ok else '补签未成功',
        })
        return snapshot

    # ── 积分 / 额度 ───────────────────────────────────────
    async def credits(self, account_id: str) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        account, tk, u = await self._ensure_cookie(account)
        if not tk:
            raise PlatformError('该账号没有绑定网页 Cookie，无法查询墨滴',
                                status=400, code='no_cookie')
        cached = self._credits.get(uid)
        if cached and cached[0] > time.time():
            return cached[1]
        data = await client.fetch_balance(
            tk, u, proxy=self._proxy_for(account),
            timeout=runtime_settings.credits_timeout(self.name),
            **self._web_kwargs(account))
        cstate = account.get('checkin')
        checked_in = (isinstance(cstate, dict)
                      and str(cstate.get('checked_day') or '') == _today())
        out = {
            'uid': uid,
            'realm': store.STORE.realm,
            'credits': int(data['amount']),
            'remain': data['amount'],
            'limit': None,
            'used': None,
            'unit': 'credits',
            'expires': [],
            'next_expire_at': None,
            'checkin_credits': None,
            'checked_in': checked_in,
            'checkin_included': True,
            'source': 'mobook/point',
        }
        self._credits[uid] = (
            time.time() + runtime_settings.credits_ttl(self.name), out)
        return out

    async def usage(self, account_id: str) -> dict:
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        out: dict[str, Any] = {
            'uid': uid,
            'realm': store.STORE.realm,
            'session_usage': None,
            'entitlement': None,
            'errors': [],
        }
        if self._tk_uid(account)[0] or account.get('botToken'):
            try:
                snap = await self.credits(account_id)
            except PlatformError as exc:
                out['errors'].append({'endpoint': 'point',
                                      'code': exc.code,
                                      'message': exc.message})
            else:
                out['session_usage'] = {'available': snap['remain'],
                                        'at': int(time.time())}
                out['entitlement'] = {'quota_known': True,
                                     'remaining': snap['remain']}
        if out['session_usage'] is None:
            api_key = str(account.get('apiKey') or '').strip()
            if C.is_account_key(api_key):
                out['entitlement'] = {
                    'quota_known': False,
                    'api_key': store.mask(api_key),
                }
            elif self._tk_uid(account)[0]:
                out['entitlement'] = {
                    'quota_known': False,
                    'session': store.mask(self._cookie_of(account)),
                }
        return out


adapter = MoBookAdapter()
