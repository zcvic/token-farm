"""MoBook 上游协议层（API Key 对话 + 网页 Cookie 签名接口）。

边界与其它平台一致：本模块只做「协议翻译」，不含选号、冷却、会话粘性；那些
策略在 `adapter.py`。

两条链路：

  · **模型网关**（`model-gateway.shuwenda.com/v1`，API Key）：OpenAI 兼容对话 +
    模型目录；
  · **网页接口**（`api-gateway.shuwenda.com`，Cookie `_tk`）：签名请求，读墨滴
    余额与签到。
"""
from __future__ import annotations

import hashlib
import json
import time
from typing import Any
from urllib.parse import urlencode

import httpx

from ... import config
from .. import openai_gateway as gw
from ..base import PlatformError
from . import constants as C

__all__ = ['sign_of', 'chat', 'open_chat', 'fetch_models', 'fetch_balance',
           'checkin_activity', 'claim_checkin', 'fetch_user']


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


# ── 模型网关（OpenAI 兼容）─────────────────────────────────
def _auth_key(auth: object) -> str:
    return str((auth or {}).get('key') or '').strip()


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


async def chat(auth: object, payload: dict, *, proxy: str | None = None,
               timeout: float = C.CHAT_TIMEOUT) -> dict:
    key = _auth_key(auth)
    if not key:
        raise PlatformError('MoBook 账号缺少 API Key', status=401,
                            code='login_expired')
    return await gw.chat_json(C.MODEL_GATEWAY + C.CHAT_PATH,
                              headers=_gw_headers(key), body=payload,
                              proxy=proxy, timeout=timeout, lane='mobook',
                              label='MoBook')


async def open_chat(auth: object, payload: dict, *, proxy: str | None = None,
                    idle_timeout: float = C.CHAT_IDLE_TIMEOUT) -> httpx.Response:
    key = _auth_key(auth)
    if not key:
        raise PlatformError('MoBook 账号缺少 API Key', status=401,
                            code='login_expired')
    headers = {**_gw_headers(key), 'Accept': 'text/event-stream'}
    return await gw.open_stream(C.MODEL_GATEWAY + C.CHAT_PATH, headers=headers,
                                body=payload, proxy=proxy,
                                idle_timeout=idle_timeout, lane='mobook',
                                label='MoBook')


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


# ── 网页接口（签名）────────────────────────────────────────
def _web_error(payload: object, status: int, text: str) -> PlatformError:
    message = gw.error_text(payload, text[:200] or f'HTTP {status}')
    code = payload.get('code') if isinstance(payload, dict) else None
    if status in (401, 403) or code in (401, '401') \
            or any(k in message for k in ('未登录', '登录已过期',
                                          'Illegal authorization')):
        return PlatformError(message or '墨宝登录态已失效，请重新粘贴 Cookie',
                             status=401, code='login_expired', payload=payload)
    return PlatformError(message, status=400, code='web_error', payload=payload)


async def _web_call(path: str, *, tk: str, uid: str, data: dict | None = None,
                    method: str = 'POST', proxy: str | None = None,
                    timeout: float = C.WEB_TIMEOUT) -> object:
    tk = str(tk or '').strip()
    if not tk:
        raise PlatformError('缺少墨宝 Cookie（_tk）', status=401,
                            code='login_expired')
    meta = {'_orgId': C.ORG_ID, '_domainId': C.DOMAIN_ID, '_appId': C.APP_ID,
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
        'platform': 'web',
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
        raise PlatformError('墨宝接口返回的不是 JSON', status=502,
                            code='bad_upstream')
    code = payload.get('code') if isinstance(payload, dict) else None
    success = isinstance(payload, dict) and payload.get('success') is True
    if response.status_code == 401 or code in (401, '401') \
            or any(k in str(payload.get('message') or '')
                   for k in ('未登录', '登录已过期', 'Illegal authorization')):
        raise _web_error(payload, response.status_code, text)
    if code not in (0, '0', None) and not success:
        raise _web_error(payload, response.status_code, text)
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
