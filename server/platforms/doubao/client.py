"""豆包上游协议层（网页 Cookie）。

边界与其它平台一致：本模块只做「协议翻译」，不含选号、冷却、会话粘性；
那些策略在 `adapter.py`。

三条链路共用同一个 base（`https://www.doubao.com`）：

  · `POST /chat/completion` —— 对话。请求体是豆包自己的「客户端消息 + option」
    结构（见 `chat.py`），响应**固定是 SSE**，没有 `stream` 开关；
  · `POST /alice/ug/campaign/landing/checkin` —— 每日签到；
  · `POST /alice/commerce/sale/subscription/quota/summary/` —— 额度汇总。

三者都要带同一组查询参数（`constants.QUERY`）与逐请求的设备参数
（`device_id` / `fp` / `tea_uuid` / `web_tab_id`）。缺了这些参数上游会按
「网页匿名会话」处理，表现为「请求成功但没有正文」。

代理口径与项目其余部分一致：`None` = 用全局代理，`''` = 强制直连
（`trust_env=False`，不读环境代理）。
"""
from __future__ import annotations

import json
import re
import uuid
from typing import Any, AsyncIterator

import httpx

from ... import config
from ..base import PlatformError
from . import constants as C
from . import store

__all__ = ['iter_events', 'open_chat', 'checkin', 'checkin_status', 'quota',
           'probe', 'parse_error', 'sse_event']

# 上游错误体里表示「登录态失效」的文案片段。豆包不返回稳定的错误码枚举，
# 只能按文案归类；认不出的一律当上游错误（不冻号、不换号）。
_LOGIN_HINTS = ('登录', '未登录', 'login', 'session', 'unauthorized', 'passport')

# alice 系接口的**业务码**（HTTP 一律 200）：`710012001` 是登录态失效。
# 2026-12-21 用假 Cookie 实测四个接口都回
# `{"code": 710012001, "msg": "登录已过期，请重新登录", "data": null}`，
# HTTP 200、`content-type: application/json`——只看 HTTP 状态会把过期账号
# 当成「额度 0 / 没有活动」，这正是旧实现的静默故障点。
_LOGIN_EXPIRED_CODES = frozenset({'710012001'})


# ── 通用 ────────────────────────────────────────────────────
def _selected_proxy(proxy: str | None) -> str:
    if proxy is None:
        return config.effective_http_proxy()
    return str(proxy).strip()


def _query(account: dict) -> dict[str, str]:
    """基础参数 + 逐请求设备参数（与参考实现 `buildURL` 同口径）。

    网页版 Cookie（`localAppId=497858`）要换成网页端的参数组合：桌面端的
    `client_platform=pc_client` / `doubao_device_platform=desktop` 会让上游把
    这份登录态当成「桌面客户端」，而它其实没有客户端设备可连。参考实现
    `buildURL` 对 497858 正是这么改的（`web_platform=browser` 并删掉
    `client_platform` / `runtime*`）。
    """
    device = store.device_of(account)
    query = dict(C.QUERY)
    if str(account.get('localAppId') or '').strip() == C.WEB_LOCAL_APP_ID:
        query['aid'] = C.WEB_LOCAL_APP_ID
        query['real_aid'] = C.WEB_LOCAL_APP_ID
        query['web_platform'] = 'browser'
        query['doubao_device_platform'] = 'web'
        for key in ('client_platform', 'runtime', 'runtime_version'):
            query.pop(key, None)
    query['device_id'] = device
    query['fp'] = 'verify_' + device
    query['tea_uuid'] = device
    web_id = str(account.get('webId') or '').strip()
    if web_id:
        query['web_id'] = web_id
    query['web_tab_id'] = str(uuid.uuid4())
    return query


def _chat_headers(cookie: str) -> dict[str, str]:
    return {
        'Content-Type': 'application/json',
        'Accept': '*/*',
        'agw-js-conv': 'str, str',
        'last-event-id': 'undefined',
        'x-flow-trace': '04-0000000000000000000000000000000-'
                        '0000000000000000-01',
        'User-Agent': C.UA,
        'Referer': C.BASE_URL + '/',
        'Cookie': cookie,
    }


def _web_headers(cookie: str) -> dict[str, str]:
    return {
        'Content-Type': 'application/json',
        'Accept': 'application/json',
        'User-Agent': C.UA,
        'Referer': C.BASE_URL + '/',
        'Cookie': cookie,
    }


def _json(response: httpx.Response) -> object:
    text = response.text
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _error_text(payload: object, fallback: str) -> str:
    # `msg` 在前：豆包的真实错误信封是
    # `{"code": 710012001, "msg": "登录已过期，请重新登录", "message": "login invalid"}`，
    # `msg` 是面向用户的中文文案，`message` 是给日志看的英文标识。优先 `msg`
    # 才能把「登录已过期」原样呈现给面板，而不是一句 `login invalid`。
    if isinstance(payload, dict):
        for key in ('msg', 'message', 'desc', 'error_msg'):
            value = payload.get(key)
            if value:
                return str(value)
        error = payload.get('error')
        if isinstance(error, dict):
            for key in ('message', 'msg', 'code'):
                if error.get(key):
                    return str(error[key])
        if isinstance(error, str) and error:
            return error
    return fallback


def parse_error(payload: object) -> str:
    """上游错误体里的稳定错误码（可能没有）。"""
    if not isinstance(payload, dict):
        return ''
    for key in ('code', 'error_code', 'status_code'):
        value = payload.get(key)
        if value not in (None, '', 0, '0'):
            return str(value)
    error = payload.get('error')
    if isinstance(error, dict):
        return str(error.get('code') or error.get('type') or '').strip()
    return ''


def _retry_after(response: httpx.Response) -> int | None:
    raw = response.headers.get('retry-after')
    if not raw:
        return None
    try:
        return max(0, int(float(raw)))
    except (TypeError, ValueError):
        return None


def _looks_like_login_error(message: str) -> bool:
    text = str(message or '').lower()
    return any(hint in text for hint in _LOGIN_HINTS)


def _code_of(payload: object) -> str:
    """上游业务码（字符串化）。`code` / `error.code` 都可能出现。"""
    if not isinstance(payload, dict):
        return ''
    for key in ('code', 'error_code', 'status_code'):
        value = payload.get(key)
        if value not in (None, ''):
            return str(value)
    error = payload.get('error')
    if isinstance(error, dict):
        value = error.get('code')
        if value not in (None, ''):
            return str(value)
    return ''


def _is_login_expired(payload: object) -> bool:
    """这个错误信封是不是「登录态失效」。

    两条判定缺一不可，但任一命中即可：业务码 `710012001`（实测），或文案里
    出现登录类关键词（上游换码时的兜底）。HTTP 状态不参与——豆包把这类错误
    也塞进 200。
    """
    if _code_of(payload) in _LOGIN_EXPIRED_CODES:
        return True
    return _looks_like_login_error(_error_text(payload, ''))


def _business_error(payload: object, *, fallback_status: int = 502) -> PlatformError:
    """HTTP 200 但业务码非 0：翻成带「换不换号」语义的 `PlatformError`。

    调用方（`checkin` / `quota` / `probe` / `checkin_status`）都用它，避免每个
    接口各写一遍「200 也要看 code」。
    """
    message = _error_text(payload, f'上游业务码 {_code_of(payload)}')
    if _is_login_expired(payload):
        return PlatformError(message, status=401, code='login_expired',
                             payload=payload)
    return PlatformError(message, status=fallback_status,
                         code='upstream_error', payload=payload)


def _response_error(response: httpx.Response, text: str,
                    payload: object = None) -> PlatformError:
    """把上游错误映射成带「该不该换号 / 冻多久」语义的状态码。

    401 = Cookie 失效（冻了也不会自己好，只换号）；
    429 = 限流；
    5xx = 上游故障；
    其余 4xx = 请求问题（不换号）。
    """
    message = _error_text(payload, text[:200] or f'上游 HTTP {response.status_code}')
    status = response.status_code
    if status in (401, 403) or (status < 500 and _looks_like_login_error(message)):
        return PlatformError(message, status=401, code='login_expired',
                             payload=payload)
    if status == 429:
        return PlatformError(message, status=429, code='rate_limited',
                             retry_after=_retry_after(response), payload=payload)
    if status >= 500:
        return PlatformError(message, status=502, code='upstream_error',
                             payload=payload)
    return PlatformError(message, status=status, code='bad_request',
                         payload=payload)


def _network_error(exc: Exception) -> PlatformError:
    return PlatformError(f'连接豆包失败：{exc}', status=502,
                         code='network_error')


# ── SSE ─────────────────────────────────────────────────────
def sse_event(lines: list[str]) -> tuple[str, str]:
    """一组 SSE 行 → `(事件名, data 文本)`。

    豆包把事件名放在 `event:` 行、JSON 放在 `data:` 行；`data:` 可能出现多行
    （按 SSE 规范用换行拼接）。注释帧（`:` 开头）忽略。
    """
    event = ''
    data: list[str] = []
    for line in lines:
        if line.startswith('event:'):
            event = line[6:].strip()
        elif line.startswith('data:'):
            data.append(line[5:].strip())
    return event, '\n'.join(data)


async def iter_events(response: httpx.Response) -> AsyncIterator[tuple[str, object]]:
    """逐事件解析豆包 SSE，产出 `(事件名, payload)`。

    `payload` 是解析后的 JSON 对象；空帧 / `[DONE]` / 坏 JSON 直接跳过——
    对话正文只认 `CHUNK_DELTA` / `STREAM_CHUNK`，跳过一帧坏数据比中断整条流好。
    读流过程中的网络错误统一翻成 `PlatformError`，与 `open_chat` 的口径一致。
    """
    try:
        async for item in _parse_events(response):
            yield item
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc


async def _parse_events(response: httpx.Response) -> AsyncIterator[tuple[str, object]]:
    buffer: list[str] = []
    async for line in response.aiter_lines():
        if line == '':
            if not buffer:
                continue
            event, text = sse_event(buffer)
            buffer = []
            if not text or text == '[DONE]':
                continue
            try:
                payload = json.loads(text)
            except ValueError:
                continue
            yield event, payload
            continue
        buffer.append(line)
    if buffer:
        event, text = sse_event(buffer)
        if text and text != '[DONE]':
            try:
                payload = json.loads(text)
            except ValueError:
                payload = None
            if payload is not None:
                yield event, payload


# ── 对话 ────────────────────────────────────────────────────
async def open_chat(account: dict, body: dict, *, proxy: str | None = None,
                    idle_timeout: float = C.CHAT_IDLE_TIMEOUT,
                    connect_timeout: float = 15) -> httpx.Response:
    """发起对话，返回**未读取**的上游响应（调用方负责关闭）。

    上游正常情况下回 `text/event-stream`。Cookie 失效 / 参数错误时可能回
    HTTP 200 + JSON（错误体）——照原样解析会把一段 JSON 当 SSE，所以非 SSE
    响应在这里一次性读完并按错误归类。
    """
    cookie = str(account.get('cookie') or '')
    if not cookie:
        raise PlatformError('豆包账号缺少 Cookie', status=401,
                            code='login_expired')
    try:
        async with config.http_client(
                httpx.Timeout(idle_timeout, connect=connect_timeout),
                proxy=_selected_proxy(proxy), lane='doubao') as client:
            request = client.build_request(
                'POST', C.BASE_URL + C.CHAT_PATH,
                params=_query(account),
                headers={**_chat_headers(cookie), 'Accept': 'text/event-stream'},
                content=json.dumps(body, ensure_ascii=False).encode('utf-8'))
            response = await client.send(request, stream=True)
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc

    if response.status_code >= 400:
        text = (await response.aread()).decode('utf-8', errors='replace')
        await response.aclose()
        payload: Any = None
        try:
            payload = json.loads(text) if text else None
        except ValueError:
            payload = None
        raise _response_error(response, text, payload)

    ctype = str(response.headers.get('content-type') or '').lower()
    if 'text/event-stream' not in ctype:
        text = (await response.aread()).decode('utf-8', errors='replace')
        await response.aclose()
        try:
            payload = json.loads(text) if text else None
        except ValueError:
            payload = None
        message = _error_text(payload, text[:200] or '对话接口未返回 SSE')
        # 登录过期在 HTTP 200 + JSON 信封里（`code=710012001`），不是 401；
        # 按业务码判定，文案只做兜底。
        expired = _is_login_expired(payload)
        status = 401 if expired or _looks_like_login_error(message) else 502
        raise PlatformError(message, status=status,
                            code='login_expired' if status == 401
                            else 'bad_upstream', payload=payload)
    return response


# ── 签到 ────────────────────────────────────────────────────
_ALREADY_HINTS = ('已签到', 'already', 'idempotent')
# 上游「系统错误」：活动其实存在，但这一次领奖没有被放行。2026-11 起多个账号
# 实测都是这个码（官方活动页点按钮也一样），**不能**当成「没有活动」。
_UPSTREAM_SYSTEM_ERROR_CODE = 710010702
# 「没有投放这个活动组」才是真的没有活动（文案 `campaign not found`）。
_NO_CAMPAIGN_CODE = 2
_SIGNIN_TASK = 'daily_signin'


async def checkin_status(account: dict, *, proxy: str | None = None,
                         timeout: float = C.CHECKIN_TIMEOUT) -> dict:
    """只读签到状态：`/alice/ug/campaign/v3/detail/` 里的 `daily_signin` 任务。

    返回 `{known, available, checked_in_today, continuous_days, reward_amount,
    total_days, message}`。`known=False` 表示没查到（网络 / 上游结构变化），
    调用方不能把未知当成「没有活动」。
    """
    out: dict[str, Any] = {
        'known': False, 'available': False, 'checked_in_today': None,
        'continuous_days': None, 'reward_amount': None, 'reward_type': None,
        'total_days': None, 'message': '', 'login_expired': False,
    }
    cookie = str(account.get('cookie') or '')
    if not cookie:
        out['message'] = '缺少 Cookie'
        return out
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=_selected_proxy(proxy), lane='doubao') as client:
            response = await client.post(
                C.BASE_URL + C.CHECKIN_DETAIL_PATH, params=_query(account),
                headers=_web_headers(cookie),
                content=json.dumps(
                    {'campaign_group_code': C.CHECKIN_SCENE}).encode('utf-8'))
    except httpx.HTTPError as exc:
        out['message'] = f'连接失败：{exc}'
        return out

    payload = _json(response)
    if response.status_code >= 400 or not isinstance(payload, dict):
        out['message'] = _error_text(payload, f'HTTP {response.status_code}')
        return out
    code = payload.get('code')
    if code not in (None, '', 0, '0'):
        # 登录过期（`710012001`）与「没有投放这个活动组」必须分开：前者是账号
        # 问题，后者是账号本来就没这个任务。`known=False` 让调用方知道「没查到」，
        # 不要把未知当成「没有活动」。
        out['message'] = _error_text(payload, f'上游 code={code}')
        out['login_expired'] = _is_login_expired(payload)
        return out

    data = payload.get('data') if isinstance(payload.get('data'), dict) else {}
    task: dict | None = None
    for item in data.get('tasks') or []:
        if not isinstance(item, dict):
            continue
        if (str(item.get('campaign_code') or '') == _SIGNIN_TASK
                or str(item.get('task_kind') or '') == _SIGNIN_TASK
                or isinstance(item.get('daily_checkin'), dict)):
            task = item
            break
    if task is None:
        out['known'] = True
        out['message'] = '当前账号没有每日签到活动'
        return out

    detail = task.get('daily_checkin') \
        if isinstance(task.get('daily_checkin'), dict) else {}
    reward = detail.get('reward') if isinstance(detail.get('reward'), dict) else {}
    out.update({
        'known': True,
        # `task_status` 是**活动本身**的状态，不是「今天签没签」：真实数据里
        # 未投放的任务是 0（`c2b_guide`）、可参与的是 1（`daily_signin`）、
        # 已完成待领奖的是 2（`select_work_fields`）。只有 0 才算没有活动，
        # 今天签没签只看 `checked_in_today`。
        'available': task.get('task_status') not in (0, '0'),
        'checked_in_today': bool(detail.get('checked_in_today')),
        'continuous_days': _int_or_none(detail.get('continuous_days')),
        'reward_amount': _int_or_none(reward.get('reward_amount')),
        # 奖励单位。真实 `daily_signin` 的 reward 是
        # `{reward_amount: 400, reward_type: "quota_grant"}` —— 400 **额度**，
        # 不是 400 积分；消息里按类型写单位，别把额度说成积分。
        'reward_type': str(reward.get('reward_type') or '').strip() or None,
        'total_days': _int_or_none(detail.get('total_days')),
    })
    return out


async def checkin(account: dict, *, proxy: str | None = None,
                  timeout: float = C.CHECKIN_TIMEOUT) -> dict:
    """每日签到。返回 `{ok, already, code, message, reward, days, status?}`。

    判定顺序与参考实现一致：幂等命中 → 已签到；`checked_in` → 成功；
    文案含「已签到」→ 已签到；`campaign not found` → 当前无活动；
    `710010702` → 上游系统错误，回查活动面板后区分「其实已签上 / 仍然没签上」。
    """
    cookie = str(account.get('cookie') or '')
    if not cookie:
        raise PlatformError('豆包账号缺少 Cookie', status=401,
                            code='login_expired')
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=_selected_proxy(proxy), lane='doubao') as client:
            response = await client.post(
                C.BASE_URL + C.CHECKIN_PATH, params=_query(account),
                headers=_web_headers(cookie),
                content=json.dumps({'scene': C.CHECKIN_SCENE}).encode('utf-8'))
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc

    text = response.text
    payload = _json(response)
    if response.status_code >= 400:
        raise _response_error(response, text, payload)

    body = payload if isinstance(payload, dict) else {}
    data = body.get('data') if isinstance(body.get('data'), dict) else {}
    try:
        code = int(body.get('code') or 0)
    except (TypeError, ValueError):
        code = 0
    message = str(body.get('msg') or body.get('message') or '')
    # 登录过期也是 HTTP 200（`code=710012001`）。这里必须抛 401：适配器据此
    # 记「登录已失效」并换号，而不是往签到流水里写一条普通 error。
    if _is_login_expired(body):
        raise _business_error(body)
    already = bool(data.get('idempotent')) or any(
        hint in message.lower() for hint in _ALREADY_HINTS)
    checked = bool(data.get('checked_in')) or code == 0 and not already
    if code == _NO_CAMPAIGN_CODE or 'campaign not found' in message.lower():
        return {'ok': False, 'already': False, 'code': 'no_campaign',
                'message': '当前账号没有每日签到活动',
                'reward': '', 'reward_amount': 0, 'days': None}
    if code == _UPSTREAM_SYSTEM_ERROR_CODE:
        # 活动存在、上游这次没放行：先回查面板再下结论（写请求可能已经生效，
        # 只是回执是错误）。回查不到时如实说明「上游错误」，不要编成「无活动」。
        status = await checkin_status(account, proxy=proxy, timeout=timeout)
        # 回查发现登录态已经失效：写接口的 710010702 只是表象，真正该做的是
        # 换号 / 重新登录。这里必须抛 401，而不是让调用方看到「上游系统错误」
        # 然后当成可重试的抖动。
        if status.get('login_expired'):
            raise PlatformError(
                str(status.get('message') or '登录已过期，请重新登录'),
                status=401, code='login_expired')
        if status.get('checked_in_today'):
            return {'ok': True, 'already': True, 'code': 0,
                    'message': '今日已签到', 'reward': '', 'reward_amount': 0,
                    'days': status.get('continuous_days'), 'status': status}
        if status.get('known') and not status.get('available'):
            return {'ok': False, 'already': False, 'code': 'no_campaign',
                    'message': '当前账号没有每日签到活动',
                    'reward': '', 'reward_amount': 0, 'days': None,
                    'status': status}
        hint = ('；活动仍在、今日尚未签到，请稍后重试'
                if status.get('known') else '，请稍后重试')
        return {'ok': False, 'already': False, 'code': 'upstream_error',
                'upstream_code': code,
                'message': f'上游拒绝本次签到（{code} 系统错误）{hint}',
                'reward': '', 'reward_amount': 0,
                'days': status.get('continuous_days'), 'status': status}
    if code != 0:
        return {'ok': False, 'already': False, 'code': code,
                'message': message or f'上游返回 code={code}',
                'reward': '', 'reward_amount': 0, 'days': None}
    if already:
        return {'ok': True, 'already': True, 'code': 0,
                'message': message or '今日已签到', 'reward': '',
                'reward_amount': 0,
                'days': _int_or_none(data.get('continuous_days'))}
    if not checked:
        return {'ok': False, 'already': False, 'code': 0,
                'message': message or '签到结果未知', 'reward': '',
                'reward_amount': 0, 'days': None}
    reward = _int_or_none(data.get('reward_amount')) or 0
    # 写接口的回执里 `reward_type` 不一定有（幂等命中时连 `reward_amount` 都没有）；
    # 缺省时按积分写，与旧行为一致，拿到了类型就按类型写单位。
    return {
        'ok': True, 'already': False, 'code': 0,
        'message': message or '签到成功',
        'reward': _reward_text(reward, data.get('reward_type')),
        'reward_amount': reward,
        'reward_type': str(data.get('reward_type') or '') or None,
        'days': _int_or_none(data.get('continuous_days')),
    }


# ── 额度 ────────────────────────────────────────────────────
_NUM_CLEAN = re.compile(r'[,\s¥$￥]')


def _num(value: object) -> float | None:
    """兼容 JSON 数字与带千分位 / 货币符号的字符串。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = _NUM_CLEAN.sub('', str(value))
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _int_or_none(value: object) -> int | None:
    number = _num(value)
    return int(number) if number is not None else None


# 奖励类型 → 中文单位。真实 `daily_signin` 的 reward_type 是 `quota_grant`
# （额度），把 400 说成「400 积分」会让用户以为积分收支多了一笔。
_REWARD_UNITS = {
    'quota_grant': '额度', 'quota': '额度', 'quota_grant_credit': '额度',
    'credit': '积分', 'credits': '积分', 'points': '积分', 'integral': '积分',
}


def _reward_text(amount: object, kind: object = '') -> str:
    """`reward_amount` + `reward_type` → 给人看的「N 额度 / N 积分」。"""
    value = _int_or_none(amount) or 0
    if not value:
        return ''
    unit = _REWARD_UNITS.get(str(kind or '').strip().lower(), '积分')
    return f'{value} {unit}'


def _epoch_seconds(value: object) -> int:
    """把时间戳归一成**秒**。

    豆包额度窗口的 `end_time` 是毫秒时间戳（参考实现按 `/1000` 转日期），
    而平台内部约定 `expire_at` 一律用秒。直接拿毫秒当秒用会让倒计时显示成
    「两千万天后到期」，所以这里按量级判断：秒级时间戳要到公元 33658 年才会
    到 1e12，不会误判。
    """
    stamp = _int_or_none(value)
    if stamp is None or stamp <= 0:
        return 0
    return int(stamp // 1000) if stamp >= 1_000_000_000_000 else stamp


def _collect_quota(node: object, out: dict) -> None:
    """递归找所有 `window_limits[]`，累加总额 / 已用（与参考实现同口径）。"""
    if isinstance(node, dict):
        limits = node.get('window_limits')
        if isinstance(limits, list):
            group_name = str(node.get('feature_group_name') or '')
            for item in limits:
                if not isinstance(item, dict):
                    continue
                total = _num(item.get('total_amount')) or 0.0
                used = _num(item.get('used_amount')) or 0.0
                if total <= 0 and used <= 0:
                    continue
                out['total'] += total
                out['used'] += used
                out['groups'].append({
                    'name': group_name,
                    'total': total,
                    'used': used,
                    'percent': _num(item.get('used_percent')) or 0.0,
                    'end_time': _epoch_seconds(item.get('end_time')),
                })
        for child in node.values():
            _collect_quota(child, out)
    elif isinstance(node, list):
        for child in node:
            _collect_quota(child, out)


async def quota(account: dict, *, proxy: str | None = None,
                timeout: float = C.QUOTA_TIMEOUT) -> dict:
    """额度汇总：返回 `{total, used, remaining, percent, groups}`。"""
    cookie = str(account.get('cookie') or '')
    if not cookie:
        raise PlatformError('豆包账号缺少 Cookie', status=401,
                            code='login_expired')
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=_selected_proxy(proxy), lane='doubao') as client:
            response = await client.post(
                C.BASE_URL + C.QUOTA_PATH, params=_query(account),
                headers=_web_headers(cookie), content=b'{}')
    except httpx.HTTPError as exc:
        raise _network_error(exc) from exc

    text = response.text
    payload = _json(response)
    if response.status_code >= 400:
        raise _response_error(response, text, payload)
    body = payload if isinstance(payload, dict) else {}
    # HTTP 200 也可能是错误信封（`code=710012001` 登录过期）。只看状态码会把
    # 过期账号记成「额度 0」，比报错更糟——用户以为号还在、只是用完了。
    if _code_of(body) not in ('', '0'):
        raise _business_error(body)
    data = body.get('data') if isinstance(body.get('data'), dict) else body
    out: dict[str, Any] = {'total': 0.0, 'used': 0.0, 'groups': []}
    _collect_quota(data, out)
    total = round(out['total'], 4)
    used = round(out['used'], 4)
    remaining = max(0.0, total - used)
    return {
        'total': total,
        'used': used,
        'remaining': round(remaining, 4),
        'percent': round(used / total * 100, 1) if total > 0 else 0.0,
        'groups': out['groups'],
    }


async def probe(account: dict, *, proxy: str | None = None,
                timeout: float = C.QUOTA_TIMEOUT) -> dict:
    """Cookie 探活：返回 `{state, message}`，`state` ∈ `ok` / `invalid` / `unknown`。

    走 `/samantha/user/setting/get`：`data.is_login` 就是「这个 Cookie 还认不认」
    的直接答案。2026-12-21 实测，真实桌面 Cookie 返回 `is_login: true`、伪造
    Cookie 返回 `is_login: false`，两种都是 HTTP 200 + `code=0`——所以只能读
    `is_login`，不能看状态码。旧实现借额度接口，对过期 Cookie 恰好会回
    `code=710012001` 才碰巧能发现；账号「有登录态、只是没套餐」时容易把
    「没数据」与「没登录」混起来。

    仍然保留额度接口那套判定作为兜底：上游换接口 / 换 schema（`is_login`
    缺失）时按业务码与文案归类，不把未知当 `ok`。

    **不抛异常**——探活是「看一眼」，不该把账号页打挂；真正要报错的路径是
    `open_chat`。
    """
    cookie = str(account.get('cookie') or '')
    if not cookie:
        return {'state': 'invalid', 'message': '缺少 Cookie'}
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=_selected_proxy(proxy), lane='doubao') as client:
            response = await client.post(
                C.BASE_URL + C.SETTING_PATH, params=_query(account),
                headers=_web_headers(cookie), content=b'{}')
    except httpx.HTTPError as exc:
        return {'state': 'unknown', 'message': f'连接失败：{exc}'}

    payload = _json(response)
    if response.status_code in (401, 403):
        return {'state': 'invalid',
                'message': _error_text(payload, f'HTTP {response.status_code}')}
    if response.status_code >= 500:
        return {'state': 'unknown',
                'message': _error_text(payload, f'HTTP {response.status_code}')}
    body = payload if isinstance(payload, dict) else {}
    data = body.get('data') if isinstance(body.get('data'), dict) else {}
    # 首选：上游自己给的登录态。`false` 是明确的「Cookie 不再有效」，不能当未知。
    login = data.get('is_login')
    if isinstance(login, bool):
        if login:
            return {'state': 'ok', 'message': ''}
        return {'state': 'invalid',
                'message': _error_text(payload, '登录已失效（上游 is_login=false）')}
    message = _error_text(payload, '')
    if _is_login_expired(payload):
        return {'state': 'invalid',
                'message': message or '登录已过期，请重新登录'}
    if response.status_code >= 400:
        return {'state': 'unknown',
                'message': message or f'HTTP {response.status_code}'}
    code = _code_of(payload)
    if code not in ('', '0'):
        # 非登录类业务错误（上游抖动 / 参数变化）：不能当 ok，也不该判失效。
        return {'state': 'unknown',
                'message': message or f'上游业务码 {code}'}
    if data:
        # 有 data 却没有 `is_login`：上游结构变了。有数据说明这台账号接口
        # 是通的，但不能凭「没报错」断言登录态。
        return {'state': 'unknown',
                'message': '上游未返回 is_login，登录态未知'}
    return {'state': 'ok', 'message': ''}


def _account_info_params(account: dict) -> dict[str, str]:
    """Passport 账号资料接口的查询参数。

    `aid` 一律用网页 SDK 的 497858：这个接口属于网页账号体系（客户端
    `entry-cli-router/main.js` 也是这么调的）。它**不决定**返回的 `app_id`——
    那份会话属于哪个应用由 Cookie 自己决定，实测桌面 Cookie 传 497858 仍然
    回 `app_id=1044603`，所以这里不需要按账号切参数。
    """
    return {
        'account_sdk_source': C.ACCOUNT_SDK_SOURCE,
        'sdk_version': C.ACCOUNT_SDK_VERSION,
        'device_platform': 'web',
        'aid': C.WEB_LOCAL_APP_ID,
        'device_id': store.device_of(account),
    }


async def account_info(account: dict, *, proxy: str | None = None,
                       timeout: float = C.QUOTA_TIMEOUT) -> dict:
    """Passport 账号资料：`{state, message, app_id, name, email, mobile, ...}`。

    两个用途合在一次请求里完成：

      · **判会话归属**：`data.app_id` 是 497858（网页）还是 1044603 / 582478
        （桌面）。这决定要不要按网页端下发查询参数、能不能自动签到；
      · **回填资料**：`name` / `screen_name` / `avatar_url`，账号列表不必只显示
        `db_<hash>`。

    失效形状（HTTP 200）：`{"message":"error","data":{"error_code":13,
    "name":"account_info_error","description":"会话过期，请重新登录"}}`。
    `error_code` != 0 一律按 `invalid`，`description` 原样回给界面。

    **不抛异常**，与 `probe` 同口径：登录流程要靠 `invalid` 拒绝坏 Cookie，
    刷新要靠 `unknown` 保留原状态，都不该变成异常。
    """
    cookie = str(account.get('cookie') or '')
    if not cookie:
        return {'state': 'invalid', 'message': '缺少 Cookie'}
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=_selected_proxy(proxy), lane='doubao') as client:
            response = await client.get(
                C.ACCOUNT_INFO_URL, params=_account_info_params(account),
                headers=_web_headers(cookie))
    except httpx.HTTPError as exc:
        return {'state': 'unknown', 'message': f'连接失败：{exc}'}

    payload = _json(response)
    body = payload if isinstance(payload, dict) else {}
    data = body.get('data') if isinstance(body.get('data'), dict) else {}
    if response.status_code in (401, 403):
        return {'state': 'invalid',
                'message': _error_text(payload, f'HTTP {response.status_code}')}
    if response.status_code >= 500:
        return {'state': 'unknown',
                'message': _error_text(payload, f'HTTP {response.status_code}')}
    # `error_code` 是这里唯一可靠的判定位：`message` 只有 success / error，
    # 而 HTTP 状态码两种情况都是 200。
    error_code = data.get('error_code')
    try:
        failed = int(error_code or 0) != 0
    except (TypeError, ValueError):
        failed = bool(error_code)
    if failed:
        return {'state': 'invalid',
                'message': str(data.get('description')
                               or body.get('message') or '会话过期，请重新登录')}
    if not data:
        return {'state': 'unknown', 'message': '上游未返回账号资料'}
    return {
        'state': 'ok',
        'message': '',
        'app_id': str(data.get('app_id') or '').strip(),
        'uid': str(data.get('user_id_str') or data.get('user_id') or '').strip(),
        'name': str(data.get('screen_name') or data.get('name') or '').strip(),
        'email': str(data.get('email') or '').strip(),
        'mobile': str(data.get('mobile') or '').strip(),
        'avatar_url': str(data.get('avatar_url') or '').strip(),
    }
