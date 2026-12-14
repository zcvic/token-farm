"""MoBook 上游协议层（网页签名接口 + 两条对话链路）。

边界与其它平台一致：本模块只做「协议翻译」，不含选号、冷却、会话粘性；那些
策略在 `adapter.py`。

三条链路：

  · **模型网关**（`model-gateway.shuwenda.com/v1`，账号级 API Key）：OpenAI
    兼容对话 + 模型目录；
  · **网页智能体会话**（`api-gateway.shuwenda.com`，Cookie `_tk`）：建会话 →
    发一条 → 轮询回复 → 删会话。没有 API Key 的账号走这条；
  · **网页签名接口**（同一网关，Cookie `_tk`）：墨滴余额、签到、在售模型与
    倍率、bot 列表。

`chat` / `open_chat` 按 `auth` 里有没有 `key` 自动选前两条，适配器不用分支。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
from typing import Any, AsyncIterator
from urllib.parse import urlencode

import httpx

from ... import config
from .. import openai_gateway as gw
from ..base import PlatformError
from . import constants as C

__all__ = ['sign_of', 'chat', 'open_chat', 'fetch_models', 'fetch_balance',
           'checkin_activity', 'claim_checkin', 'fetch_user', 'fetch_model_show',
           'fetch_bots', 'fetch_api_key', 'ensure_bot', 'assistant_text',
           'harness_question', 'prompt_from_messages', 'agent_chat']


# ── 签名 ────────────────────────────────────────────────────
def _md5(text: str) -> str:
    return hashlib.md5(text.encode('utf-8')).hexdigest().upper()


def sign_of(data: dict, timestamp: int, path: str, *,
            secret: str = C.APP_SECRET, version: str = C.VERSION) -> str:
    """`MD5(按 key 排序的 key+value 串 + secret)`；对象值用 JSON 序列化。"""
    merged = {'timestamp': timestamp, 'path': path, 'version': version}
    merged.update(data or {})
    parts = []
    for key in sorted(merged):
        value = merged[key]
        if value is None:
            continue
        text = json.dumps(value, ensure_ascii=False, separators=(',', ':')) \
            if isinstance(value, (dict, list)) else str(value)
        parts.append(f'{key}{text}')
    return _md5(''.join(parts) + secret)


# ── 凭据 ────────────────────────────────────────────────────
def _auth_key(auth: object) -> str:
    """账号级 API Key；网页 appKey 公共常量不算（避免误走模型网关 401）。"""
    key = str((auth or {}).get('key') or '').strip()  # type: ignore[union-attr]
    return key if C.is_account_key(key) else ''


def _tk_uid(auth: object) -> tuple[str, str]:
    data = auth if isinstance(auth, dict) else {}
    return str(data.get('tk') or '').strip(), str(data.get('uid') or '').strip()


# ── 模型网关（OpenAI 兼容）─────────────────────────────────
def _gw_headers(api_key: str) -> dict[str, str]:
    return {
        'Authorization': f'Bearer {api_key}',
        'Accept': 'application/json',
        'Content-Type': 'application/json',
        'User-Agent': C.UA,
    }


def _parse_models(payload: object) -> list[dict]:
    rows = payload.get('data') if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, (dict, str))]


async def fetch_models(auth: object, *, proxy: str | None = None,
                       timeout: float = C.MODELS_TIMEOUT) -> list[dict]:
    key = _auth_key(auth)
    if not key:
        raise PlatformError('MoBook 账号缺少 API Key', status=401,
                            code='login_expired')
    payload = await gw.get_json(C.MODEL_GATEWAY + C.MODELS_PATH,
                                headers=_gw_headers(key), proxy=proxy,
                                timeout=timeout, lane='mobook', label='MoBook')
    return _parse_models(payload)


async def chat(auth: object, payload: dict, *, proxy: str | None = None,
               timeout: float = C.CHAT_TIMEOUT) -> dict:
    """非流式对话：有 API Key 走模型网关，否则走网页智能体会话。"""
    key = _auth_key(auth)
    if key:
        return await gw.chat_json(C.MODEL_GATEWAY + C.CHAT_PATH,
                                  headers=_gw_headers(key), body=payload,
                                  proxy=proxy, timeout=timeout, lane='mobook',
                                  label='MoBook')
    return await agent_chat(auth, payload, proxy=proxy, timeout=timeout)


async def open_chat(auth: object, payload: dict, *, proxy: str | None = None,
                    idle_timeout: float = C.CHAT_IDLE_TIMEOUT
                    ) -> object:
    """流式对话：模型网关原样透传，网页会话按轮询增量合成 SSE。"""
    key = _auth_key(auth)
    if key:
        headers = {**_gw_headers(key), 'Accept': 'text/event-stream'}
        return await gw.open_stream(C.MODEL_GATEWAY + C.CHAT_PATH,
                                    headers=headers, body=payload,
                                    proxy=proxy, idle_timeout=idle_timeout,
                                    lane='mobook', label='MoBook')
    # 先把会话建起来：凭据 / 模型错误在这一步就以真实状态码抛出去，而不是
    # 变成流里的错误帧。
    budget = _agent_budget(idle_timeout)
    ctx = await _open_session(auth, payload, proxy=proxy, timeout=budget)
    return _AgentStream(ctx, proxy=proxy, timeout=budget)


# ── 网页接口（签名）────────────────────────────────────────
def _web_error(payload: object, status: int, text: str, *,
               secrets: tuple[object, ...] = ()) -> PlatformError:
    message = gw.body_said(gw.error_text(payload, ''), secrets=secrets) \
        or gw.body_said(text, secrets=secrets) or f'HTTP {status}'
    code = payload.get('code') if isinstance(payload, dict) else None
    if status in (401, 403) or code in (401, '401') \
            or any(k in message for k in ('未登录', '登录已过期',
                                          'Illegal authorization')):
        return PlatformError(message or '墨宝登录态已失效，请重新粘贴 Cookie',
                             status=401, code='login_expired', payload=payload)
    return PlatformError(message, status=400, code='web_error', payload=payload)


async def _web_call(path: str, *, tk: str, uid: str, data: dict | None = None,
                    method: str = 'POST', proxy: str | None = None,
                    timeout: float = C.WEB_TIMEOUT,
                    app_id: int | None = None,
                    platform: str | None = None) -> object:
    tk = str(tk or '').strip()
    if not tk:
        raise PlatformError('缺少墨宝 Cookie（_tk）', status=401,
                            code='login_expired')
    scope_app = C.APP_ID if app_id is None else int(app_id)
    meta = {'_orgId': C.ORG_ID, '_domainId': C.DOMAIN_ID, '_appId': scope_app,
            '_userId': int(uid) if str(uid or '').isdigit() else 0}
    body = {**meta, **(data or {})}
    timestamp = int(time.time() * 1000)
    sign = sign_of(body, timestamp, path)
    query_src = body if method == 'GET' else meta
    query = urlencode({k: (json.dumps(v, ensure_ascii=False)
                           if isinstance(v, (dict, list)) else str(v))
                       for k, v in query_src.items()})
    headers = {
        'content-type': 'application/json',
        'authorization': tk,
        'appkey': C.APP_KEY,
        'sign': sign,
        'timestamp': str(timestamp),
        'version': C.VERSION,
        'locale': 'zh-CN',
        'platform': platform or 'web',
        'source_system': 'dcg-agent-web',
        'app_version': C.VERSION,
        'user_id': str(meta['_userId']),
        'org_id': str(meta['_orgId']),
        'User-Agent': C.UA,
    }
    url = f'{C.GATEWAY}{path}?{query}'
    try:
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=gw.selected_proxy(proxy), lane='mobook') as client:
            if method == 'GET':
                response = await client.get(url, headers=headers)
            else:
                response = await client.post(
                    url, headers=headers,
                    content=json.dumps(body, ensure_ascii=False).encode('utf-8'))
    except httpx.HTTPError as exc:
        raise gw.network_error('墨宝网页接口', exc) from exc
    text = response.text
    if not text.strip():
        if response.status_code == 401:
            raise PlatformError('墨宝登录态已失效', status=401,
                                code='login_expired')
        return None
    payload = gw.json_or_none(response)
    if payload is None:
        said = gw.body_said(text, secrets=(tk,))
        raise PlatformError('墨宝接口返回的不是 JSON'
                            + (f'：{said}' if said else ''),
                            status=502, code='bad_upstream')
    code = payload.get('code') if isinstance(payload, dict) else None
    success = isinstance(payload, dict) and payload.get('success') is True
    if response.status_code == 401 or code in (401, '401') \
            or any(k in str(payload.get('message') or '')
                   for k in ('未登录', '登录已过期', 'Illegal authorization')):
        raise _web_error(payload, response.status_code, text, secrets=(tk,))
    if code not in (0, '0', None) and not success:
        raise _web_error(payload, response.status_code, text, secrets=(tk,))
    return payload.get('data') if isinstance(payload, dict) else None


async def fetch_user(tk: str, uid: str, *, proxy: str | None = None,
                     timeout: float = C.WEB_TIMEOUT) -> dict:
    data = await _web_call(C.USER_PATH, tk=tk, uid=uid, proxy=proxy,
                           timeout=timeout)
    return data if isinstance(data, dict) else {}


async def fetch_balance(tk: str, uid: str, *, proxy: str | None = None,
                        timeout: float = C.WEB_TIMEOUT) -> dict:
    data = await _web_call(C.POINT_PATH, tk=tk, uid=uid,
                           data={'accountType': '10', 'userId': int(uid)
                                 if str(uid).isdigit() else 0},
                           proxy=proxy, timeout=timeout)
    data = data if isinstance(data, dict) else {}
    amount = data.get('pointAmount')
    try:
        amount = int(amount)
    except (TypeError, ValueError):
        raise PlatformError('墨宝没有返回墨滴余额', status=502,
                            code='bad_upstream')
    return {'amount': amount, 'accountId': data.get('id') or 0}


async def checkin_activity(tk: str, uid: str, *, proxy: str | None = None,
                           timeout: float = C.WEB_TIMEOUT) -> dict | None:
    data = await _web_call(C.CHECKIN_ACTIVITY_PATH, tk=tk, uid=uid,
                           data={'userId': int(uid) if str(uid).isdigit() else 0,
                                 'appId': C.APP_ID, '_appId': C.APP_ID},
                           proxy=proxy, timeout=timeout)
    data = data if isinstance(data, dict) else {}
    activity = data.get('activity')
    if not isinstance(activity, dict) or activity.get('activityId') is None:
        return None
    stat = data.get('checkinStat') if isinstance(data.get('checkinStat'),
                                                 dict) else {}
    benefit = data.get('activityRule') if isinstance(data.get('activityRule'),
                                                     dict) else {}
    daily = benefit.get('benefit') or benefit.get('activityBenefit') or {}
    daily_amount = 0
    try:
        daily_amount = int((daily or {}).get('point') or 0)
    except (TypeError, ValueError):
        daily_amount = 0
    return {
        'activityId': int(activity.get('activityId')),
        'name': str(activity.get('activityName') or ''),
        'claimedToday': int(stat.get('checkinStatus') or 0) == 1,
        'claimedDays': int(stat.get('checkinDays') or 0),
        'totalClaimed': int(stat.get('totalPoints') or 0),
        'dailyAmount': daily_amount,
    }


async def claim_checkin(tk: str, uid: str, activity_id: int, *,
                        proxy: str | None = None,
                        timeout: float = C.WEB_TIMEOUT) -> object:
    return await _web_call(C.CHECKIN_CLAIM_PATH, tk=tk, uid=uid,
                           data={'userId': int(uid) if str(uid).isdigit() else 0,
                                 'activityId': int(activity_id)},
                           proxy=proxy, timeout=timeout)


# ── 在售模型与倍率 ─────────────────────────────────────────
async def fetch_model_show(tk: str, uid: str, *, agent_id: int = C.DEFAULT_AGENT_ID,
                           proxy: str | None = None,
                           timeout: float = C.MODELS_TIMEOUT) -> list[dict]:
    """网页模型选择器那份清单：`modelCode` / `name` / `multiplier` / `isDefault`。

    这是**在售**的目录（含倍率），与模型网关 `/v1/models` 的 62 个 id 不同：
    后者混着历史别名与已下架模型，直接当目录用会让客户端选到不能用的名字。
    """
    data = await _web_call(C.MODEL_SHOW_PATH, tk=tk, uid=uid,
                           data={'agentId': int(agent_id)}, method='GET',
                           proxy=proxy, timeout=timeout)
    rows = data if isinstance(data, list) else []
    out: list[dict] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        model_id = str(row.get('modelCode') or '').strip()
        if not model_id:
            continue
        out.append({
            'id': model_id,
            'name': str(row.get('name') or '').strip(),
            'multiplier': _num(row.get('multiplier')),
            'default': row.get('isDefault') is True,
        })
    return out


def _num(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


# ── bot（网页会话用）───────────────────────────────────────
# 一次对话要问两次 bot（建会话、删会话），外加若干辅助调用；按 (uid, tk)
# 缓存 60 秒足够覆盖一次对话，又不会让刚登记的客户端迟迟用不上。
_BOT_CACHE: dict[tuple[str, str], tuple[float, dict]] = {}
_BOT_TTL = 60.0


def _bot_rows(data: object) -> list[dict]:
    rows = data if isinstance(data, list) else (
        data.get('data') if isinstance(data, dict) else None)
    out: list[dict] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or not row.get('id'):
            continue
        try:
            bot_id = int(row['id'])
        except (TypeError, ValueError):
            continue
        out.append({'id': bot_id, 'token': str(row.get('token') or ''),
                    'name': str(row.get('name') or '')})
    return out


async def fetch_bots(tk: str, uid: str, *, proxy: str | None = None,
                     timeout: float = C.WEB_TIMEOUT) -> list[dict]:
    data = await _web_call(C.BOT_LIST_PATH, tk=tk, uid=uid,
                           data={'userId': int(uid) if str(uid).isdigit() else 0},
                           proxy=proxy, timeout=timeout)
    return _bot_rows(data)


def _pick_api_key(providers: object) -> str:
    """从 getApiKeyConfigDetail 的 openClawProviders 里挖出账号 Key。

    实测/客户端确认的形状：

       · 单个 provider 对象：`{apiKey, baseUrl, api, models, …}`（桌面端
         `llmConfig.openClawProviders` 就是这样，见 D:\\Program Files\\mobook
         v0.5.11 主进程 ZF 校验函数）；
       · provider 列表：`[{apiKey, …}, …]`；
       · 内层再包一层 key：`providers.deepseek.apiKey`。

    只接受真正的账号 Key：网页 appKey / appSecret 公共常量不是账号凭据，
    拿去模型网关只会 401（`dcg-…` 才是账号级 Key）。
    """
    candidates: list[object] = []
    if isinstance(providers, dict):
        candidates.append(providers)
        for value in providers.values():
            if isinstance(value, dict):
                candidates.append(value)
    elif isinstance(providers, list):
        candidates.extend(providers)
    for row in candidates:
        if not isinstance(row, dict):
            continue
        for field in ('apiKey', 'api_key', 'key', 'token'):
            value = row.get(field)
            if not isinstance(value, str):
                continue
            text = value.strip()
            if C.is_account_key(text):
                return text
    return ''


async def fetch_api_key(tk: str, uid: str, *, proxy: str | None = None,
                        timeout: float = C.WEB_TIMEOUT) -> str:
    """用网页 Cookie 尝试取账号级 API Key（优先网页作用域、再桌面作用域）。

    网页作用域（_appId 40）常返回 `openClawProviders: null`，桌面作用域
    （_appId 200 / platform:desktop）才有 Key；两者都可能没有——这时返回空串，
    账号回落网页会话，不报错（不是登录失效）。不伪造 / 新建设备去骗 Key。
    """
    if not tk:
        return ''
    for app_id, platform in ((C.APP_ID, 'web'),
                             (C.DESKTOP_APP_ID, 'desktop')):
        try:
            data = await _web_call(
                C.API_KEY_CONFIG_PATH, tk=tk, uid=uid,
                proxy=proxy, timeout=timeout,
                app_id=app_id, platform=platform)
        except PlatformError:
            continue
        if not isinstance(data, dict):
            continue
        key = _pick_api_key(data.get('openClawProviders'))
        if key:
            return key
    return ''


async def ensure_bot(tk: str, uid: str, *, proxy: str | None = None,
                     timeout: float = C.WEB_TIMEOUT) -> dict | None:
    key = (str(uid or ''), str(tk or ''))
    hit = _BOT_CACHE.get(key)
    if hit and time.time() - hit[0] < _BOT_TTL:
        return hit[1]
    bots = await fetch_bots(tk, uid, proxy=proxy, timeout=timeout)
    if not bots:
        _BOT_CACHE.pop(key, None)
        return None
    bot = bots[0]
    _BOT_CACHE[key] = (time.time(), bot)
    return bot


# ── 网页智能体会话（没有 API Key 时的对话通道）──────────────
def prompt_from_messages(messages: object) -> str:
    """OpenAI `messages` → 一段给智能体的文本（一问一答，无 tools / 多模态）。"""
    parts: list[str] = []
    for message in messages if isinstance(messages, list) else []:
        if not isinstance(message, dict):
            continue
        role = str(message.get('role') or 'user')
        content = _content_text(message.get('content'))
        if not content.strip():
            continue
        if role == 'system':
            parts.append('（系统设定）' + content.strip())
        elif role == 'assistant':
            parts.append('（助手先说过的）' + content.strip())
        elif role == 'tool':
            continue
        else:
            parts.append(content.strip())
    # 与参考实现同口径：只有一段时原样发，别给单条 user 消息套说明前缀。
    return parts[0] if len(parts) == 1 else '\n\n'.join(parts)


def _content_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ''
    out: list[str] = []
    for part in content:
        if isinstance(part, str):
            out.append(part)
        elif isinstance(part, dict) and isinstance(part.get('text'), str):
            out.append(part['text'])
    return '\n'.join(x for x in out if x)


def assistant_text(rows: object) -> tuple[str, bool]:
    """一条回答的正文与收尾标记。

    墨宝把一次回答拆成多段回复（`retry_index` / `message_id` 递增），正文取
    **最后一条有字**的段；真正的收尾是额外多出的一条 `state == 'final'`。
    """
    replies = [m for m in (rows if isinstance(rows, list) else [])
               if isinstance(m, dict) and int(m.get('message_type') or 0) == 2]
    replies.sort(key=lambda m: int(m.get('message_id') or 0))
    text = ''
    final = False
    for row in replies:
        content = row.get('message_content')
        if isinstance(content, str):
            try:
                parsed = json.loads(content)
            except ValueError:
                parsed = None
        elif isinstance(content, dict):
            parsed = content
        else:
            parsed = None
        piece = str((parsed or {}).get('text') or '')
        if piece.strip():
            text = piece
        if str(row.get('state') or '') == 'final':
            final = True
    return text, final


# 网页智能体是 AI_CLAW 的「会做事的助手」：遇到含糊的请求，它不会直接作答，
# 而是调用 harness 内置工具 `ask_user_question` 反问用户（选项 / 澄清）。
# 这类调用只出现在 `thought_chain` 里，`message_content.text` 始终为空，也**不会**
# 再补一条正文或 `state=='final'`——会话就停在那里等用户在网页上点选项。
# 对纯 API 客户端来说，这等同于「一直转圈 / 空响应」：既拿不到正文，也等不到
# 收尾。参考实现同样只读 text + final，因此也会挂住（线上实测：输入「1」必现）。
_QUESTION_TOOLS = ('ask_user_question', 'ask_human_question')
_QUESTION_OPEN_STATES = ('start_stream', 'streaming', 'pending', '')


def _chain_of(row: dict) -> list[dict]:
    chain = row.get('thought_chain')
    if isinstance(chain, str):
        try:
            chain = json.loads(chain) if chain.strip() else []
        except ValueError:
            chain = []
    return [item for item in chain if isinstance(item, dict)] \
        if isinstance(chain, list) else []


def harness_question(rows: object) -> str:
    """把智能体的「反问用户」还原成一段可读文本；没有反问返回空串。

    判据刻意收窄，避免把正常回答误判成反问：

      · 只认 `thought_chain` 里 `title` 为 `ask_user_question` 的工具调用；
      · 正文（`message_content.text`）必须仍为空——模型真给了正文时，反问只是
        中间步骤，正文才是要下发的答案；
      · 优先取 `start_stream`（问题已成型、还在等用户）的行；`complete` 表示
        用户已在网页上答过，这时正文会补上，不再还原成反问。

    返回的是给客户端看的提问文本（`question` + 选项），调用方据此结束本轮。
    """
    best = ''
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or int(row.get('message_type') or 0) != 2:
            continue
        content = row.get('message_content')
        if isinstance(content, str):
            try:
                content = json.loads(content)
            except ValueError:
                content = None
        piece = str((content or {}).get('text') or '') \
            if isinstance(content, dict) else ''
        if piece.strip():
            continue
        for item in _chain_of(row):
            if str(item.get('title') or '') not in _QUESTION_TOOLS:
                continue
            if str(item.get('status') or '') not in _QUESTION_OPEN_STATES:
                continue
            payload = item.get('content')
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload) if payload.strip() else {}
                except ValueError:
                    payload = {'question': payload}
            if not isinstance(payload, dict):
                continue
            question = str(payload.get('question')
                           or payload.get('description') or '').strip()
            labels: list[str] = []
            for option in payload.get('options') or []:
                if isinstance(option, dict):
                    label = str(option.get('label') or '').strip()
                    if label:
                        labels.append(label)
            if not question and not labels:
                continue
            if labels:
                question = (question + '\n' if question else '') \
                    + '可选项：' + ' / '.join(labels)
            best = question
    return best


def _unavailable(text: str) -> bool:
    return any(marker in text for marker in C.UNAVAILABLE_MARKERS)


def _agent_budget(timeout: float) -> float:
    """网页会话的整体预算。

    轮询式通道没有「流空闲」的概念，调用方给的超时（非流式是
    `request_timeout`、流式是 `idle_timeout`）当**下限**用：至少给
    `AGENT_TIMEOUT` 秒，因为一次回答要先排队、再分段落库，短超时会把正常
    回答误判成超时；显式配置得更长时按配置走。
    """
    value = _num(timeout) or 0.0
    return min(max(value, C.AGENT_TIMEOUT), C.CHAT_TIMEOUT)


def _common_prefix_len(a: str, b: str) -> int:
    limit = min(len(a), len(b))
    index = 0
    while index < limit and a[index] == b[index]:
        index += 1
    return index


async def _open_session(auth: object, payload: dict, *, proxy: str | None,
                        timeout: float) -> dict:
    """建会话 + 发出这一条消息，返回轮询需要的上下文。"""
    tk, uid = _tk_uid(auth)
    if not tk:
        raise PlatformError('MoBook 账号缺少网页 Cookie', status=401,
                            code='login_expired')
    model = str(payload.get('model') or C.DEFAULT_MODEL)
    prompt = prompt_from_messages(payload.get('messages'))
    if not prompt.strip():
        raise PlatformError('MoBook 请求里没有可发送的文本', status=400,
                            code='invalid_request')
    agent_id = int(payload.get('agent_id') or C.DEFAULT_AGENT_ID)
    bot = await ensure_bot(tk, uid, proxy=proxy, timeout=timeout)
    data = await _web_call(
        C.SESSION_NEW_PATH, tk=tk, uid=uid,
        data={'agent_id': agent_id, 'model': model,
              **({'bot_id': bot['id']} if bot else {})},
        proxy=proxy, timeout=timeout)
    try:
        session_id = int((data or {}).get('session_id') or 0)
    except (TypeError, ValueError):
        session_id = 0
    if session_id <= 0:
        raise PlatformError('墨宝没有创建出会话', status=502,
                            code='bad_upstream')
    body = {
        'session_id': session_id,
        'options': {'thinking': 0, 'networking': 1},
        'message': {'text': prompt, 'human_input_text': prompt,
                    'files': [], 'review_revision_scope': [], 'corpus': []},
        'attachments': [],
        'model': model,
        'agent_id': agent_id,
        'agent_clone_code': '',
        'agent_code': 'AI_CLAW',
        **({'bot_id': bot['id']} if bot else {}),
        **({'bot_token': bot['token']} if bot else {}),
    }
    await _web_call(C.SESSION_SEND_PATH, tk=tk, uid=uid, data=body,
                    proxy=proxy, timeout=timeout)
    return {'tk': tk, 'uid': uid, 'model': model, 'agent_id': agent_id,
            'session_id': session_id, 'bot': bot}


async def _delete_session(ctx: dict, *, proxy: str | None) -> None:
    bot = ctx.get('bot') or {}
    try:
        await _web_call(C.SESSION_DELETE_PATH, tk=ctx['tk'], uid=ctx['uid'],
                        data={'session_id': ctx['session_id'],
                              **({'bot_token': bot['token']}
                                 if bot.get('token') else {})},
                        proxy=proxy, timeout=8)
    except Exception:  # noqa: BLE001 —— 清理失败不该盖住真正的错误
        pass


async def _poll_deltas(ctx: dict, *, proxy: str | None,
                       timeout: float) -> AsyncIterator[str]:
    """轮询回复，按「正文变长」产出增量；结束时删会话。

    `timeout` 是整体预算（见 `_agent_budget`），与单次请求的
    `C.WEB_TIMEOUT` 分开：轮询一次只等 20 秒，但整体可以等好几分钟。
    """
    emitted = ''
    started = time.monotonic()
    final_at = 0.0
    asked_at = 0.0
    bot = ctx.get('bot') or {}
    try:
        while True:
            if time.monotonic() - started > timeout:
                raise PlatformError(
                    '墨宝这次回答超时了（%ds）' % round(timeout),
                    status=502, code='upstream_timeout')
            await asyncio.sleep(C.AGENT_POLL_INTERVAL)
            rows = await _web_call(
                C.SESSION_MESSAGES_PATH, tk=ctx['tk'], uid=ctx['uid'],
                data={'last_message_id': 0, 'limit': 20,
                      'session_id': ctx['session_id'],
                      'agent_id': ctx['agent_id'],
                      **({'bot_id': bot['id']} if bot.get('id') else {})},
                proxy=proxy, timeout=C.WEB_TIMEOUT)
            text, final = assistant_text(rows)
            if _unavailable(text):
                raise PlatformError(text, status=502,
                                    code='model_unavailable')
            if text != emitted:
                common = _common_prefix_len(emitted, text)
                if len(text) > common:
                    yield text[common:]
                emitted = text
            # final 行先到、正文还没落库时再等一会儿，避免把空回答当成结果。
            if final and not final_at:
                final_at = time.monotonic()
            if final_at and (emitted
                             or time.monotonic() - final_at > C.AGENT_FINAL_GRACE):
                if not emitted:
                    raise PlatformError('墨宝这次没有返回内容', status=502,
                                        code='empty_upstream')
                return
            # 智能体反问用户（ask_user_question）时通常不给正文，也不收尾：
            # 把问题当成本轮回答下发并结束，否则客户端只会一直等或拿到空回复。
            # 正文先到又接着反问（少见）时，等一个 grace 再连正文一起收尾。
            question = harness_question(rows)
            if question:
                if not asked_at:
                    asked_at = time.monotonic()
                if time.monotonic() - asked_at >= C.AGENT_ASK_GRACE:
                    yield question
                    return
            else:
                asked_at = 0.0
    finally:
        await _delete_session(ctx, proxy=proxy)


async def agent_chat(auth: object, payload: dict, *, proxy: str | None = None,
                     timeout: float = C.CHAT_TIMEOUT) -> dict:
    """网页智能体的非流式对话，形状与 OpenAI `chat.completion` 一致。"""
    budget = _agent_budget(timeout)
    ctx = await _open_session(auth, payload, proxy=proxy, timeout=budget)
    parts: list[str] = []
    async for delta in _poll_deltas(ctx, proxy=proxy, timeout=budget):
        parts.append(delta)
    return {
        'id': f'chatcmpl-mobook-{int(time.time() * 1000):x}',
        'object': 'chat.completion',
        'created': int(time.time()),
        'model': ctx['model'],
        'choices': [{
            'index': 0,
            'message': {'role': 'assistant', 'content': ''.join(parts)},
            'finish_reason': 'stop',
        }],
        'usage': {},
    }


# ── OpenAI chunk 帧 ────────────────────────────────────────
def _chunk(model: str, delta: dict, *, chunk_id: str,
           finish: str | None = None) -> bytes:
    chunk: dict[str, Any] = {
        'id': chunk_id,
        'object': 'chat.completion.chunk',
        'created': int(time.time()),
        'model': model,
        'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}],
    }
    return f'data: {json.dumps(chunk, ensure_ascii=False)}\n\n'.encode('utf-8')


def _error_frame(message: str) -> bytes:
    payload = {'error': {'message': message, 'type': 'mobook_error',
                         'code': 'upstream_error'}}
    return f'data: {json.dumps(payload, ensure_ascii=False)}\n\n'.encode('utf-8')


_DONE = b'data: [DONE]\n\n'


class _AgentStream:
    """把网页智能体的轮询增量翻译成 OpenAI chunk 字节流。"""

    def __init__(self, ctx: dict, *, proxy: str | None, timeout: float) -> None:
        self._ctx = ctx
        self._proxy = proxy
        self._timeout = timeout
        self._model = ctx.get('model') or ''
        self._chunk_id = f'chatcmpl-mobook-{int(time.time() * 1000):x}'
        self._closed = False
        self._poll: AsyncIterator[str] | None = None

    async def aiter_bytes(self) -> AsyncIterator[bytes]:
        try:
            yield _chunk(self._model, {'role': 'assistant', 'content': ''},
                         chunk_id=self._chunk_id)
            self._poll = _poll_deltas(self._ctx, proxy=self._proxy,
                                      timeout=self._timeout)
            async for delta in self._poll:
                if self._closed:
                    return
                yield _chunk(self._model, {'content': delta},
                             chunk_id=self._chunk_id)
            yield _chunk(self._model, {}, chunk_id=self._chunk_id,
                         finish='stop')
            yield _DONE
        except PlatformError as exc:
            yield _error_frame(exc.message)
            yield _DONE
        except Exception as exc:  # noqa: BLE001 —— 流已开始，只能以事件报错
            yield _error_frame(str(exc) or '墨宝流中断')
            yield _DONE

    async def aclose(self) -> None:
        # 客户端提前断开时，网关会调这里。必须显式关掉轮询生成器：它自己的
        # finally 才负责删会话；只等 GC 收的话时机不定，会留下一堆没删的会话。
        self._closed = True
        poll = self._poll
        self._poll = None
        if poll is not None:
            try:
                await poll.aclose()  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001
                pass
