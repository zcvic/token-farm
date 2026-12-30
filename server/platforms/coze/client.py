"""Coze 上游协议层（网页 Cookie + Claw 轮询对话）。

边界与其它平台一致：本模块只做「协议翻译」，不含选号 / 冷却 / 会话粘性；那些
策略在 `adapter.py`。

对话链路（全部 POST，凭证是整段 `.coze.cn` Cookie）：

  1. `POST /api/coze_claw/resource/select_model` `{claw_id, name}` → `code=0`。
     带 `session_id` 会报 1000001，所以必须在 `message/chat` 之前单独调。
  2. `POST /api/coze_claw/message/chat`
     `{session_id, content}` → `data.message_id`。**不能带 `device_info`**：
     本地设备不在线报 1007005，`{"deviceType":"cloud"}` 报 1000001。
  3. 轮询 `POST /api/coze_claw/message/list`
     `{session_id, size, asc_mode:false}`：`data.messages[]` 每条消息的
     `content` 是 **JSON 字符串**，真正的 `message_type` / `message_data` 都在
     里面（外层对象不保证带 `message_type`）；取 `message_type == 'reply'` 的
     `message_data.reply.content`，用 `reply_to_message_id` 匹配第 2 步的
     `message_id`。实测约 4 秒出结果，`asc_mode=false` 保证长会话也能取到最新回复。

会话用 `GET/POST /api/coze_claw/session/get_main` 取 `main_session_id`
（`session/create` 当前返回 1000003 数据库错误，不用）。同一账号并发时会共享会话，
但 reply 严格按 `message_id` 匹配，不会串行错乱；历史消息只会让上下文越来越长，
不影响正确性。

代理口径：`None` = 全局代理，`''` = 强制直连（与项目其余平台一致）。
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any

import httpx

from ... import config
from .. import openai_gateway as gw
from ..base import PlatformError
from . import catalog, constants as C

__all__ = ['chat', 'fetch_models', 'fetch_usage', 'fetch_credit_balance',
           'parse_credit_balance', 'parse_activity_reward',
           'claim_daily_reward', 'fetch_identity', 'fetch_agents',
           'probe_login', 'flatten', 'to_completion', 'to_chunks',
           'completion_text', 'message_payload', 'reply_of',
           'extract_tool_calls']


# ── 凭据 / 请求 ──────────────────────────────────────────────
def _cookie(auth: object) -> str:
    return str((auth or {}).get('cookie') or '').strip()


def _claw(auth: object) -> str:
    return str((auth or {}).get('clawId') or '').strip()


def _headers(cookie: str) -> dict[str, str]:
    """桌面端 1.1.53 的请求头（实测缺 `Agw-Js-Conv` 会 403）。"""
    return {
        'Cookie': cookie,
        'Content-Type': 'application/json',
        'Accept': 'application/json',
        'Agw-Js-Conv': 'str',
        'x-requested-with': 'XMLHttpRequest',
        'Origin': C.BASE,
        'Referer': C.BASE + '/',
        'User-Agent': C.UA,
    }


async def _post(path: str, body: dict | None, cookie: str, *,
                proxy: str | None, timeout: float,
                what: str = 'Coze') -> dict:
    url = C.BASE + path
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=gw.selected_proxy(proxy), lane='coze') as client:
            response = await client.post(
                url, headers=_headers(cookie),
                content=json.dumps(body or {}, ensure_ascii=False).encode('utf-8'))
    except httpx.HTTPError as exc:
        raise gw.network_error(what, exc) from exc
    payload = gw.json_or_none(response)
    if response.status_code >= 400:
        raise gw.response_error(response, response.text, payload)
    if not isinstance(payload, dict):
        raise PlatformError(f'{what} 返回非 JSON', status=502,
                            code='bad_upstream')
    code = payload.get('code')
    # coze 的 HTTP 常常是 200，业务错误写在 code 里。401/403 → 会话过期；
    # 1007005 = 设备不在线（本适配器不该遇到，遇到就是设备信息泄漏），
    # 1000001 = 参数错误，如实报给客户端。
    if code not in (None, 0, '0'):
        message = str(payload.get('msg') or payload.get('message')
                      or f'{what} 失败（code={code}）')
        status = 401 if str(code) in ('1007005',) else 400
        raise PlatformError(message, status=status, code='upstream_error',
                            payload=payload)
    return payload


async def _get(path: str, cookie: str, *, proxy: str | None,
               timeout: float, params: dict | None = None,
               what: str = 'Coze') -> dict:
    url = C.BASE + path
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=gw.selected_proxy(proxy), lane='coze') as client:
            response = await client.get(url, headers=_headers(cookie),
                                        params=params)
    except httpx.HTTPError as exc:
        raise gw.network_error(what, exc) from exc
    payload = gw.json_or_none(response)
    if response.status_code >= 400:
        raise gw.response_error(response, response.text, payload)
    if not isinstance(payload, dict):
        raise PlatformError(f'{what} 返回非 JSON', status=502,
                            code='bad_upstream')
    code = payload.get('code')
    if code not in (None, 0, '0'):
        raise PlatformError(
            str(payload.get('msg') or payload.get('message')
                or f'{what} 失败（code={code}）'),
            status=401 if str(code) in ('1007005',) else 400,
            code='upstream_error', payload=payload)
    return payload


# ── 账号 / 额度 ──────────────────────────────────────────────
async def probe_login(auth: object, *, proxy: str | None = None,
                      timeout: float = C.CREDITS_TIMEOUT) -> dict:
    """取账号信息（探活），失败抛 `PlatformError`。"""
    cookie = _cookie(auth)
    if not cookie:
        raise PlatformError('Coze 账号缺少 Cookie', status=401,
                            code='login_expired')
    payload = await _get(C.ACCOUNT_INFO_PATH, cookie, proxy=proxy,
                         timeout=timeout, what='Coze 账号信息')
    data = payload.get('data') if isinstance(payload.get('data'), dict) else {}
    info = data.get('app_user_info') if isinstance(
        data.get('app_user_info'), dict) else {}
    return {
        'user_id': str(data.get('user_id_str') or data.get('user_id') or ''),
        'user_unique_name': str(info.get('user_unique_name')
                                or data.get('user_unique_name') or ''),
        'name': str(data.get('name') or data.get('screen_name') or ''),
        'email': str(data.get('email') or ''),
        'avatar_url': str(data.get('avatar_url') or ''),
    }


async def fetch_identity(auth: object, *, proxy: str | None = None,
                         timeout: float = C.CREDITS_TIMEOUT) -> dict:
    """兼容其它平台 adapter 的调用名。"""
    return await probe_login(auth, proxy=proxy, timeout=timeout)


async def fetch_agents(auth: object, *, proxy: str | None = None,
                       timeout: float = C.CATALOG_TIMEOUT) -> list[dict]:
    """`agent/list` → 可取 claw_id 的 agent 清单。"""
    payload = await _post(C.AGENT_LIST_PATH, {}, _cookie(auth), proxy=proxy,
                          timeout=timeout)
    data = payload.get('data') if isinstance(payload.get('data'), dict) else {}
    agents = data.get('agents') if isinstance(data.get('agents'), list) else []
    return [a for a in agents if isinstance(a, dict)]


# ── 积分余额 ────────────────────────────────────────────────
# 桌面端 1.1.53 里「Agent 额度」和「积分」是两回事：
#   · `GET /api/coze_claw/agent/quota` → `{total, used, remaining, status}`，
#     UI 只在「运行更多 Agent」时显示，量纲是 agent 个数；
#   · `GET /api/marketplace/trade/credit/balance` → 真正的「剩余积分」，
#     参数 `account_type`（个人号 2）+ `coze_account_id`，后者就是
#     `/passport/account/info/v2/` 的 `user_id_str`。
# 响应顶层 `total_remain_normalized` / `total_balance_normalized` 是改版后的
# 新积分单位（旧积分 ÷ 25），与桌面端「剩余积分」卡片口径一致；缺失时回退
# 旧字段 `total_remain` / `total_balance`，再缺失时按 `items[]` 求和。
_CREDIT_LABELS = {
    21: '订阅积分', 25: '订阅积分', 28: '订阅积分', 29: '订阅积分',
    22: '购买积分', 26: '购买积分', 24: '活动积分', 27: '退款积分',
}


def _number(value: object) -> float | None:
    """宽松转 float；非法 / NaN / inf 一律当缺失。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float('inf'), float('-inf')):
        return None
    return number


def _credit_amount(item: dict) -> float | None:
    """一个积分包当前剩余量：优先新单位 normalized，再回退旧字段。"""
    value = _number(item.get('remaining_normalized'))
    if value is None:
        value = _number(item.get('remaining'))
    return value


def parse_credit_balance(data: object, *,
                         now: float | None = None) -> dict:
    """把 `credit/balance` 的 `data` 归一成适配器用的余额快照。

    返回 `total` / `used` / `remaining` / `status` / `items` / `expires`。
    `expires` 只保留「还有余额且尚未到期」的积分包，与其它平台给界面画
    倒计时的口径一致；`items` 一并保留，方便排查来源构成。
    """
    raw = data if isinstance(data, dict) else {}
    raw_items = raw.get('items') if isinstance(raw.get('items'), list) else []
    items: list[dict] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        amount = _credit_amount(item)
        total = _number(item.get('total_normalized'))
        if total is None:
            total = _number(item.get('total'))
        try:
            source = int(item.get('source') or 0)
        except (TypeError, ValueError):
            source = 0
        items.append({
            'source': source,
            'title': str(item.get('title') or item.get('show_name') or ''),
            'total': total,
            'remaining': amount,
            'started_at': _number(item.get('started_at')),
            'expired_at': _number(item.get('expired_at')),
            'status': item.get('status'),
            'display_status': item.get('display_status'),
        })

    remaining = _number(raw.get('total_remain_normalized'))
    if remaining is None:
        remaining = _number(raw.get('total_remain'))
    total = _number(raw.get('total_balance_normalized'))
    if total is None:
        total = _number(raw.get('total_balance'))
    if remaining is None:
        remaining = sum(item['remaining'] or 0.0 for item in items)
    if total is None:
        total = sum(item['total'] or 0.0 for item in items)
    remaining = max(0.0, remaining)
    total = max(0.0, total)

    moment = time.time() if now is None else now
    expires: list[dict] = []
    for item in items:
        amount = item['remaining'] or 0.0
        expire_at = item['expired_at']
        if amount <= 0 or not expire_at or expire_at <= moment:
            continue
        label = item['title'] or _CREDIT_LABELS.get(item['source'], '积分')
        expires.append({'amount': amount, 'expire_at': int(expire_at),
                        'label': label[:120]})
    expires.sort(key=lambda entry: entry['expire_at'])

    return {
        'total': total,
        'used': max(0.0, total - remaining),
        'remaining': remaining,
        'status': 'exhausted' if total > 0 and remaining <= 0 else 'normal',
        'items': items,
        'expires': expires,
    }


async def fetch_credit_balance(auth: object, *, coze_account_id: str = '',
                               account_type: int = C.ACCOUNT_TYPE_PERSONAL,
                               enterprise_id: str = '',
                               proxy: str | None = None,
                               timeout: float = C.CREDITS_TIMEOUT) -> dict:
    """`GET /api/marketplace/trade/credit/balance` → 真实积分余额。

    `coze_account_id` 缺省时回退 `auth['userId']`，再缺就用
    `/passport/account/info/v2/` 的 `user_id_str` 现查一次；返回值额外带
    `account_id`，适配器可顺手把它登记到账号上，避免每次都多一次探活。
    """
    cookie = _cookie(auth)
    if not cookie:
        raise PlatformError('Coze 账号缺少 Cookie', status=401,
                            code='login_expired')
    account_id = str(coze_account_id
                     or (auth or {}).get('userId') or '').strip()
    if not account_id:
        info = await probe_login(auth, proxy=proxy, timeout=timeout)
        account_id = str(info.get('user_id') or '').strip()
    if not account_id:
        raise PlatformError('Coze 账号信息里没有用户 ID，无法查询积分',
                            status=502, code='bad_upstream')
    params = {
        'account_type': int(account_type or C.ACCOUNT_TYPE_PERSONAL),
        'coze_account_id': account_id,
    }
    if enterprise_id:
        params['enterprise_id'] = enterprise_id
    payload = await _get(C.CREDIT_BALANCE_PATH, cookie, proxy=proxy,
                         timeout=timeout, params=params,
                         what='Coze 积分余额')
    data = payload.get('data') if isinstance(payload.get('data'), dict) else {}
    out = parse_credit_balance(data)
    out['account_id'] = account_id
    return out


async def fetch_usage(auth: object, *, proxy: str | None = None,
                      timeout: float = C.CREDITS_TIMEOUT) -> dict:
    """真实积分余额（保留旧函数名兼容适配器调用）。"""
    return await fetch_credit_balance(auth, proxy=proxy, timeout=timeout)


# ── 每日登录积分 ────────────────────────────────────────────
# 桌面端 1.1.54（TRAE 轻量版）里「每日登录积分」走 marketplace incentive：
#   POST /api/marketplace/incentive/activity/reward
#        {"activity_types":[1,2],"source":"web_new"}
# 查询与领取是**同一个端点**——打开奖励弹窗 / 点「立即领取」时前端只调它。
# `data.activity_points[]` 给奖励面额（point_num_normalized / point_num /
# point_num_origin），`data.activity_grant_infos[]` 给发放状态：
#   activity_type=2 的 `granted_today` 是「今天是否已领」（前端的已领判据），
#   `granted_this_time` 是「**本次调用**是否真的发放」。
# 所以 HTTP 200 / code=0 不等于已到账：只有 granted_today 为真才叫成功，
# 只有 granted_this_time 为真才算本次到账（earned_credit）。


def _flag(value: object) -> bool:
    return isinstance(value, bool) and value


def _activity_type(value: object) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def parse_activity_reward(data: object) -> dict:
    """把 `activity/reward` 的 `data` 归一成每日登录积分发放状态。"""
    raw = data if isinstance(data, dict) else {}
    points: dict[int, float] = {}
    chunks = raw.get('activity_points')
    chunks = chunks if isinstance(chunks, list) else []
    for item in chunks:
        if not isinstance(item, dict):
            continue
        kind = _activity_type(item.get('activity_type'))
        if kind is None:
            continue
        amount = _number(item.get('point_num_normalized'))
        if amount is None:
            amount = _number(item.get('point_num'))
        if amount is None:
            amount = _number(item.get('point_num_origin'))
        points[kind] = points.get(kind, 0.0) + max(0.0, amount or 0.0)

    grants: dict[int, dict] = {}
    infos = raw.get('activity_grant_infos')
    infos = infos if isinstance(infos, list) else []
    for item in infos:
        if not isinstance(item, dict):
            continue
        kind = _activity_type(item.get('activity_type'))
        if kind is not None:
            grants[kind] = item

    fresh = [kind for kind, info in grants.items()
             if _flag(info.get('granted_this_time'))]
    daily = grants.get(C.ACTIVITY_DAILY_LOGIN) or {}
    granted_today = _flag(daily.get('granted_today'))
    granted_this_time = _flag(daily.get('granted_this_time'))
    earned = 0
    for kind in fresh:
        earned += int(round(points.get(kind) or 0.0))
    return {
        'daily_reward': int(round(points.get(C.ACTIVITY_DAILY_LOGIN) or 0.0)),
        'granted_today': granted_today,
        'granted_this_time': granted_this_time,
        'fresh_types': fresh,
        'earned_credit': earned if (granted_this_time or fresh) else 0,
    }


async def claim_daily_reward(auth: object, *, proxy: str | None = None,
                            timeout: float = C.CREDITS_TIMEOUT) -> dict:
    """查询并领取每日登录积分（上游按自然日幂等）。

    返回 `ok` / `checked_in` / `already` / `earned_credit` / `reward` /
    `message` / `raw`。今天已领（`granted_today`）但本次没发
    （`granted_this_time` 假）按「今日已领取」记 0 收入；两者都为假说明
    这次并没有到账，如实报失败。
    """
    cookie = _cookie(auth)
    if not cookie:
        raise PlatformError('Coze 账号缺少 Cookie', status=401,
                            code='login_expired')
    payload = await _post(
        C.ACTIVITY_REWARD_PATH,
        {'activity_types': [C.ACTIVITY_NEW_USER, C.ACTIVITY_DAILY_LOGIN],
         'source': C.ACTIVITY_SOURCE},
        cookie, proxy=proxy, timeout=timeout, what='Coze 每日登录积分')
    data = payload.get('data') if isinstance(payload.get('data'), dict) else {}
    out = parse_activity_reward(data)
    reward = int(out.get('daily_reward') or 0)
    daily_granted = bool(out.get('granted_today'))
    daily_fresh = bool(out.get('granted_this_time'))
    earned = int(out.get('earned_credit') or 0)
    if daily_fresh:
        ok, already = True, False
        message = (f'每日登录积分到账 {reward} 积分'
                   if earned in (0, reward)
                   else f'每日登录积分到账 {reward} 积分（含其他活动共 {earned}）')
    elif daily_granted:
        ok, already = True, True
        earned = 0
        message = ('今日已领取每日登录积分'
                   + (f'（{reward} 积分）' if reward else ''))
    else:
        ok, already = False, False
        earned = 0
        message = '上游未发放今日登录积分（granted_today 为假）'
    return {
        'ok': ok,
        'checked_in': daily_granted or daily_fresh,
        'already': already,
        'earned_credit': earned,
        'reward': reward,
        'message': message,
        'raw': payload,
    }


async def fetch_models(auth: object, *, proxy: str | None = None,
                       timeout: float = C.CATALOG_TIMEOUT) -> list[dict]:
    """目录：`resource/get_model_list` → `data.models[]`。"""
    cookie = _cookie(auth)
    if not cookie:
        raise PlatformError('Coze 账号缺少 Cookie', status=401,
                            code='login_expired')
    claw = _claw(auth) or C.DEFAULT_CLAW_ID
    payload = await _post(C.GET_MODEL_LIST_PATH, {'claw_id': claw}, cookie,
                          proxy=proxy, timeout=timeout)
    return catalog.from_model_list(payload)


# ── 对话 ────────────────────────────────────────────────────
def text_content(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get('text'), str):
                parts.append(item['text'])
        return '\n'.join(parts)
    return ''


def flatten(messages: object, tools: object = None) -> str:
    """把 OpenAI `messages` 压成一段文本（Coze 只收单条 `content`）。

    一条 user 消息走快路径（原文发送）；多轮保留角色标记；系统提示在最前；
    `tools` 以紧凑 JSON 附在末尾——Coze 没有原生 function calling，客户端拿到
    的 tool_calls 由 `to_completion` 从模型输出的 JSON 里解析。
    """
    if not isinstance(messages, list) or not messages:
        raise ValueError('messages 必须是非空数组')
    rows: list[str] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get('role') or 'user')
        text = text_content(message.get('content'))
        if role == 'tool':
            text = f'[tool result]\n{text}'
        elif role == 'assistant' and message.get('tool_calls'):
            calls: list[str] = []
            for call in message.get('tool_calls') or []:
                if isinstance(call, dict):
                    fn = call.get('function') if isinstance(
                        call.get('function'), dict) else {}
                    calls.append(f"{fn.get('name') or ''}({fn.get('arguments') or ''})")
            text = (text + '\n' if text else '') + \
                '[assistant called tools: ' + '; '.join(calls) + ']'
        if text.strip():
            rows.append(f'[{role}]\n{text}' if len(messages) > 1 or role != 'user'
                        else text)
    if tools:
        try:
            brief = json.dumps(tools, ensure_ascii=False)
        except (TypeError, ValueError):
            brief = '[]'
        rows.append('[system]\nTools available. If a tool is needed, reply with ONLY a JSON object {"tool_calls":[{"id":"call_x","type":"function","function":{"name":"...","arguments":"<JSON string>"}}]}. Tools: ' + brief)
    if not rows:
        raise ValueError('没有可发送的文本内容')
    return '\n\n'.join(rows)


async def _session_id(cookie: str, claw: str, *, proxy: str | None,
                      timeout: float) -> str:
    payload = await _post(C.GET_MAIN_SESSION_PATH, {'claw_id': claw}, cookie,
                          proxy=proxy, timeout=timeout)
    data = payload.get('data') if isinstance(payload.get('data'), dict) else {}
    session = data.get('session') if isinstance(data.get('session'), dict) else {}
    sid = str(session.get('id') or '').strip()
    if not sid:
        raise PlatformError('Coze 没有可用的主会话（session/get_main 未返回 id）',
                            status=502, code='bad_upstream', payload=payload)
    return sid


def message_payload(message: object) -> dict:
    """把 `message/list` 的一条消息归一成 `{message_type, message_data, ...}`。

    1.1.55 里外层消息对象**不保证**带 `message_type`：真正的类型与数据都在
    `content` 这段 JSON 字符串里（前端也是 `JSON.parse(content)` 后再取
    `message_type` / `message_data`）。这里两处都看，外层字段只作兜底。
    """
    if not isinstance(message, dict):
        return {}
    content: object = message.get('content')
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError:
            content = None
    parsed = dict(content) if isinstance(content, dict) else {}
    if not parsed.get('message_type') and message.get('message_type'):
        parsed['message_type'] = message.get('message_type')
    if not isinstance(parsed.get('message_data'), dict):
        candidate = message.get('message_data')
        if isinstance(candidate, dict):
            parsed['message_data'] = candidate
    return parsed


def reply_of(message: object) -> dict | None:
    """一条消息若是 reply，返回它的 `message_data.reply` 对象，否则 None。"""
    parsed = message_payload(message)
    if str(parsed.get('message_type') or '') != 'reply':
        return None
    data = parsed.get('message_data')
    reply = data.get('reply') if isinstance(data, dict) else None
    return reply if isinstance(reply, dict) else None


async def _reply(cookie: str, sid: str, message_id: str, *, proxy: str | None,
                 timeout: float) -> str:
    """轮询 `message/list`，按 `reply_to_message_id` 找本次回复。

    请求带 `asc_mode=false`（倒序，最新在前）并多取几条：桌面端也是这么取最新
    消息的，否则长会话里新回复会落在第一页之外，永远轮询不到。
    """
    deadline = time.monotonic() + max(1.0, timeout)
    attempt = 0
    while time.monotonic() < deadline:
        payload = await _post(
            C.MESSAGE_LIST_PATH,
            {'session_id': sid, 'size': C.MESSAGE_LIST_PAGE_SIZE, 'asc_mode': False},
            cookie, proxy=proxy, timeout=min(C.REQUEST_TIMEOUT, 30.0))
        data = payload.get('data') if isinstance(payload.get('data'), dict) else {}
        messages = data.get('messages') if isinstance(data.get('messages'), list) else []
        for message in messages:
            reply = reply_of(message)
            if reply is None:
                continue
            if message_id and str(reply.get('reply_to_message_id') or '') != message_id:
                continue
            text = reply.get('content')
            if isinstance(text, str) and text.strip():
                return text
        attempt += 1
        # 指数退避从 1s 逐步到 3s，实测回复约 4 秒。
        await asyncio.sleep(min(3.0, C.REPLY_POLL_INTERVAL * (1 + attempt // 4)))
    raise PlatformError('等待 Coze 回复超时', status=504, code='reply_timeout')


async def chat(auth: object, payload: dict, *, proxy: str | None = None,
               timeout: float = C.CHAT_TIMEOUT) -> dict:
    """非流式：跑完整链路，返回 OpenAI Chat Completion。"""
    cookie = _cookie(auth)
    if not cookie:
        raise PlatformError('Coze 账号缺少 Cookie', status=401,
                            code='login_expired')
    claw = _claw(auth) or C.DEFAULT_CLAW_ID
    model = str(payload.get('model') or C.DEFAULT_MODEL).strip() or C.DEFAULT_MODEL
    messages = payload.get('messages')
    prompt = flatten(messages, payload.get('tools'))
    started = time.monotonic()
    sid = await _session_id(cookie, claw, proxy=proxy, timeout=timeout)
    # 选模型是全局设置（不带 session_id）；每次都选，保证与本次 model 一致。
    await _post(C.SELECT_MODEL_PATH, {'claw_id': claw, 'name': model}, cookie,
                proxy=proxy, timeout=min(C.REQUEST_TIMEOUT, timeout))
    sent = await _post(C.CHAT_PATH, {'session_id': sid, 'content': prompt},
                       cookie, proxy=proxy, timeout=min(C.REQUEST_TIMEOUT, timeout))
    data = sent.get('data') if isinstance(sent.get('data'), dict) else {}
    message_id = str(data.get('message_id') or '').strip()
    if not message_id:
        raise PlatformError('Coze message/chat 没返回 message_id', status=502,
                            code='bad_upstream', payload=sent)
    remaining = max(1.0, timeout - (time.monotonic() - started))
    text = await _reply(cookie, sid, message_id, proxy=proxy, timeout=remaining)
    return to_completion(prompt, text, model)


def completion_text(data: object) -> str:
    """从 `chat()` 的完成结果里取出用于伪流式切分的文本。

    普通回答取 `message.content`；工具调用（`message.tool_calls`）还原成
    `{"tool_calls": [...]}`，交给 `to_chunks` 重新切出工具帧。
    """
    if not isinstance(data, dict):
        return ''
    choices = data.get('choices')
    if not isinstance(choices, list) or not choices:
        return ''
    first = choices[0] if isinstance(choices[0], dict) else {}
    message = first.get('message') if isinstance(first.get('message'), dict) else {}
    content = message.get('content')
    if isinstance(content, str):
        return content
    calls = message.get('tool_calls')
    if isinstance(calls, list) and calls:
        return json.dumps({'tool_calls': calls}, ensure_ascii=False)
    return ''


# ── OpenAI 翻译 ──────────────────────────────────────────────
# 与豆包 / Runable 同一口径：按字符估算 token，不是真实计费。
_CHARS_PER_TOKEN = 1.7


def _tokens(text: str) -> int:
    return int(len(text or '') / _CHARS_PER_TOKEN)


def extract_tool_calls(text: str) -> list[dict] | None:
    """从模型输出里解析工具调用（Coze 没有原生 function calling）。

    适配器把 `tools` 压进提示，并要求模型「只回一个 `{"tool_calls":[...]}`」。
    这里只在**整段回复恰好是这样一个 JSON 对象**时才认（普通回答即使包含
    `{` 也不会被误判），返回 OpenAI `message.tool_calls[]` 形状。
    """
    raw = (text or '').strip()
    if not raw.startswith('{') or not raw.endswith('}'):
        return None
    try:
        obj = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(obj, dict):
        return None
    calls = obj.get('tool_calls')
    if not isinstance(calls, list) or not calls:
        return None
    out: list[dict] = []
    for call in calls:
        if not isinstance(call, dict):
            return None
        fn = call.get('function') if isinstance(call.get('function'), dict) else None
        if not fn or not str(fn.get('name') or '').strip():
            return None
        args = fn.get('arguments')
        if isinstance(args, (dict, list)):
            args = json.dumps(args, ensure_ascii=False)
        elif args is None:
            args = ''
        elif not isinstance(args, str):
            args = str(args)
        out.append({
            'id': str(call.get('id') or f'call_{uuid.uuid4().hex[:24]}'),
            'type': 'function',
            'function': {'name': str(fn.get('name')).strip(), 'arguments': args},
        })
    return out


def to_completion(prompt: str, text: str, model: str) -> dict:
    pt = _tokens(prompt)
    ct = _tokens(text)
    calls = extract_tool_calls(text)
    if calls:
        message: dict = {'role': 'assistant', 'content': None, 'tool_calls': calls}
        finish = 'tool_calls'
    else:
        message = {'role': 'assistant', 'content': text}
        finish = 'stop'
    return {
        'id': f'chatcmpl-{uuid.uuid4().hex[:24]}',
        'object': 'chat.completion',
        'created': int(time.time()),
        'model': model,
        'choices': [{
            'index': 0,
            'message': message,
            'finish_reason': finish,
        }],
        'usage': {'prompt_tokens': pt, 'completion_tokens': ct,
                  'total_tokens': pt + ct},
    }


def to_chunks(text: str, model: str) -> list[dict]:
    """把整段回复切成 OpenAI chunk（伪流式，不做逐字上游流）。

    Coze 上游只给轮询后的整段回复；网关的 SSE 出口需要 chunk 序列，这里按
    约 24 字一段切分并逐帧吐出。usage 单独放最后一帧（choices 为空）。
    整段回复若是工具调用 JSON，则改为吐一帧 `tool_calls` 增量并以
    `finish_reason="tool_calls"` 收尾。
    """
    chat_id = f'chatcmpl-{uuid.uuid4().hex[:24]}'
    created = int(time.time())

    def chunk(delta: dict, finish: str | None = None,
              *, usage: dict | None = None) -> dict:
        out: dict[str, Any] = {
            'id': chat_id,
            'object': 'chat.completion.chunk',
            'created': created,
            'model': model,
            'choices': [] if usage is not None else [{
                'index': 0, 'delta': delta, 'finish_reason': finish}],
        }
        if usage is not None:
            out['usage'] = usage
        return out

    tokens = _tokens(text)
    usage_frame = chunk({}, usage={
        'prompt_tokens': 0,
        'completion_tokens': tokens,
        'total_tokens': tokens,
    })

    calls = extract_tool_calls(text)
    if calls:
        deltas = []
        for index, call in enumerate(calls):
            deltas.append({
                'index': index,
                'id': call['id'],
                'type': 'function',
                'function': call['function'],
            })
        return [
            chunk({'role': 'assistant', 'content': ''}),
            chunk({'tool_calls': deltas}),
            chunk({}, 'tool_calls'),
            usage_frame,
        ]

    chunks = [chunk({'role': 'assistant', 'content': ''})]
    step = 24
    for start in range(0, len(text), step):
        chunks.append(chunk({'content': text[start:start + step]}))
    chunks.append(chunk({}, 'stop'))
    chunks.append(usage_frame)
    return chunks
