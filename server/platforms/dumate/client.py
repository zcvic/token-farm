"""DuMate 上游协议层（网页 cookie + Bearer token）。

边界与其它平台一致：本模块只做「协议翻译」，不含选号、冷却、会话粘性；
那些策略在 `adapter.py`。

两条链路：

  · **网页接口**（`www.dumate.cn` / `console.bce.baidu.com`）—— cookie 鉴权，
    负责换 token、用户信息、签到、积分；
  · **模型网关**（`dumate-svc.baidu.com/gateway/apis/v1`）—— Bearer token 鉴权，
    标准 OpenAI Chat Completions，流式响应原样透传。

代理口径与项目其余部分一致：`adapter` 先用 `config.resolve_account_proxy`
把账号线路解析成 URL，本模块只接受「已解析」的地址：`None` = 用全局代理，
`''` = 强制直连（`trust_env=False`，不读环境代理）。
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.parse
import uuid
from typing import Any

import httpx

from ... import config
from ..base import PlatformError
from . import constants as C, store

__all__ = [
    'fetch_token', 'fetch_user_info', 'login_bonus_info', 'claim_login_bonus',
    'quota_overview', 'usage_records', 'tasks', 'complete_task',
    'draw_status', 'draw', 'claim_prize', 'invitation_code', 'invited_count',
    'redeem_invitation_code', 'activity_status', 'activity_modules',
    'points_activity_status', 'points_activity_grant',
    'activity_page_status', 'rate_limit_check', 'chat', 'open_chat',
]


# ── 调试抓包（可选）──────────────────────────────────────────
# 设置 `WB_DUMATE_DUMP_DIR=<目录>` 后，把**模型网关**的请求 / 响应落盘，便于和
# 官方桌面客户端（`%APPDATA%\qianfan-desktop-app\log\desktop-main\Main.log` 里的
# `dumate gateway request` / `[OPENCODE PROXY]` 行）逐字段对照。
#
# 与 `WB_RACCOON_DUMP_DIR` / `WB_CODEARTS_DUMP_DIR` 同一套开关思路，默认关闭。
# 与它们不同的是这里**会写请求头**：排障限流的重点就是「出网头跟官方差在哪」，
# 不写头等于没抓。因此凭据类头一律脱敏（只记 `<redacted len=N>`）：
# `Authorization` / `Cookie` / `csrftoken` / `X-Dumate-Inapp-Key` 等。设备号与
# 账号 id 原样保留——它们是「官方 vs 转发」对照时最需要核对的字段，本身也不是
# 可直接复用的凭据。
DUMP_MAX_BYTES = 4 * 1024 * 1024
# 这些头整体不落盘，只记录「存在 + 长度」。
_DUMP_SECRET_HEADERS = frozenset({
    'authorization', 'cookie', 'set-cookie', 'csrftoken',
    'x-dumate-inapp-key', 'x-appbuilder-authorization', 'acs-token',
})


def _dump_dir() -> str:
    root = str(os.environ.get('WB_DUMATE_DUMP_DIR') or '').strip()
    if not root:
        return ''
    try:
        os.makedirs(root, exist_ok=True)
    except OSError:
        return ''
    return root


def _dump_path(kind: str, suffix: str) -> str:
    root = _dump_dir()
    if not root:
        return ''
    stamp = time.strftime('%Y%m%dT%H%M%S')
    return os.path.join(root, f'{kind}-{stamp}-{uuid.uuid4().hex[:6]}.{suffix}')


def _redact_headers(headers: dict[str, str | bytes]) -> dict[str, str]:
    """请求头脱敏：敏感项只留「存在 + 长度」，其余原样。

    值可能是 `bytes`（会话标题按 UTF-8 原样发，见 `_gateway_headers`）：落盘时
    解码成文本，方便和官方 `Gateway.log` 逐项对照。
    """
    out: dict[str, str] = {}
    for key, value in headers.items():
        if isinstance(value, bytes):
            text = value.decode('utf-8', errors='replace')
        else:
            text = str(value)
        if key.lower() in _DUMP_SECRET_HEADERS:
            out[key] = f'<redacted len={len(text)}>'
        else:
            out[key] = text
    return out


def _dump_json(kind: str, payload: object) -> None:
    path = _dump_path(kind, 'json')
    if not path:
        return
    try:
        with open(path, 'w', encoding='utf-8', newline='\n') as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
    except (OSError, TypeError, ValueError):
        pass


def _dump_text(kind: str, text: str, suffix: str = 'txt') -> None:
    path = _dump_path(kind, suffix)
    if not path:
        return
    try:
        with open(path, 'w', encoding='utf-8', newline='\n') as fh:
            fh.write(text[:DUMP_MAX_BYTES])
    except OSError:
        pass


def _dump_request(method: str, url: str, headers: dict[str, str | bytes],
                  body: object) -> None:
    _dump_json('request', {
        'method': method,
        'url': url,
        'headers': _redact_headers(headers),
        'body': body,
    })


def _dump_response(status: int, text: str) -> None:
    try:
        payload = json.loads(text) if text else None
    except ValueError:
        payload = None
    if payload is not None:
        _dump_json('response', {'status': status, 'body': payload})
    else:
        _dump_json('response', {'status': status, 'body': text[:DUMP_MAX_BYTES]})


# ── 通用 ────────────────────────────────────────────────────
def _selected_proxy(proxy: str | None) -> str:
    if proxy is None:
        return config.effective_http_proxy()
    return str(proxy).strip()


def _web_csrf_token(cookie: str) -> str:
    """从 Cookie 里取官方控制台请求头 `csrftoken`（`bce-user-info` 同值）。

    官方桌面端 `bceConsoleRequest` 发 `/api/dumate/*` 时会把 Cookie 里的
    `csrftoken` 提到请求头。`console.bce.baidu.com` 对写接口会校验它：
    缺了直接回 `success:false` 登录凭证过期；`dumate.baidu.com` 虽然
    不校验它，但成长计划写动作（任务完成 / 抽奖）在那边容易被判
    `antibot_risk_blocked`、返回只有 `notice` 没有 `draw_record_id` 的结果。
    """
    try:
        jar = store.parse_cookie(cookie)
    except Exception:  # noqa: BLE001 —— Cookie 畸形时退回不带该头
        return ''
    for key in ('bce-user-info', 'csrftoken', 'csrfToken'):
        value = str(jar.get(key) or '').strip()
        if value:
            return value
    return ''


def _web_headers(cookie: str, base: str = C.WEB_BASE, *,
                 headers: dict[str, str] | None = None,
                 device_id: str = '') -> dict[str, str]:
    # 官方桌面端 `bceConsoleRequest` 在网页请求上带 XHR / 版本 / 渠道 / 客户端
    # 类型指纹（`console-client.js`）。签到接口要求 `desktop` + `dumate-version`，
    # 只发 `web` 会被拒为「当前版本无法参加此活动」（业务码 410105）。
    merged = {
        'Cookie': cookie,
        'Accept': 'application/json, text/plain, */*',
        'Content-Type': 'application/json',
        'Accept-Language': 'zh-CN,zh;q=0.9',
        'X-Requested-With': 'XMLHttpRequest',
        'X-Dumate-Client-Type': C.CLIENT_TYPE,
        'dumate-version': C.APP_VERSION,
        'X-Dumate-Channel': C.CLIENT_CHANNEL,
        # 官方 console-client 的 Referer 是 origin + '/'；旧网页入口用 /app。
        'Referer': (base.rstrip('/') + '/'
                    if base.rstrip('/') == C.CONSOLE_BASE.rstrip('/')
                    else base + '/app'),
        'Origin': base,
        'User-Agent': C.UA,
    }
    csrf = _web_csrf_token(cookie)
    if csrf:
        merged['csrftoken'] = csrf
    device = str(device_id or '').strip()
    if device:
        merged['X-Dumate-Device-Id'] = device
    if headers:
        merged.update({str(key): str(value) for key, value in headers.items()})
    return merged


def _device_kwarg(device_id: str = '') -> dict[str, str]:
    """只在有设备号时才把 `device_id` 传进 `_web_json`（兼容旧单测的假实现）。"""
    value = str(device_id or '').strip()
    return {'device_id': value} if value else {}


def _risk_context(cookie: str = '', device_id: str = '') -> dict:
    """复刻桌面端渲染器 1.0.105 的 `riskContext`（网页写接口的客户端环境块）。

    官方 `riskContext` 构造器在桌面端返回：
    `{app:"universe", js_env:"h5", jt, z, oz, ver:<app 版本>,
    ua:<Electron UA>, c:<设备号里的 64 位 hex>, baiduid:<Cookie BAIDUID>}`。
    其中 `jt` / `z` / `oz` 来自百度 Banti 风控脚本，纯 HTTP 环境拿不到，按官方
    构造器失败时的兜底发空串；其余字段都可从账号 / 客户端常量稳定拼出。
    `c` 只在设备号形如 `<数字>|<darwin|windows|linux>.<64hex>` 时附带（官方正则
    同口径），`baiduid` 只在 Cookie 里存在且不超过 256 字符时附带。
    """
    context: dict[str, Any] = {
        'app': C.RISK_APP,
        'js_env': C.RISK_JS_ENV,
        'jt': '',
        'z': '',
        'oz': '',
        'ver': C.APP_VERSION,
        'ua': C.UA,
    }
    device = str(device_id or '').strip()
    match = re.match(
        r'^\d+\|(?:darwin|windows|linux)\.([a-f0-9]{64})$', device, re.I)
    if match:
        context['c'] = match.group(1)
    try:
        jar = store.parse_cookie(cookie)
    except Exception:  # noqa: BLE001 —— Cookie 畸形时省略 baiduid
        jar = {}
    baiduid = str(jar.get('BAIDUID') or '').strip()
    if baiduid:
        try:
            baiduid = urllib.parse.unquote(baiduid)
        except Exception:  # noqa: BLE001
            pass
        if len(baiduid) <= 256:
            context['baiduid'] = baiduid
    return context


def _traceparent() -> str:
    """生成一个 W3C `traceparent`（00-<32hex>-<16hex>-01）。

    官方链路里 opencode 会带这个头，本地代理再把它 relay 到网关（`Gateway.log`
    的 `otel trace relay forward succeeded` 就是这一步）。带上它，网关侧的链路
    采样与频控统计会把本请求算成一次「正常客户端调用」，而不是无 trace 的脚本。
    """
    trace_id = uuid.uuid4().hex          # 32 hex
    span_id = uuid.uuid4().hex[:16]      # 16 hex
    return f'00-{trace_id}-{span_id}-01'


def _baggage(account: str, request_id: str, session_id: str,
             device_id: str) -> str:
    """W3C `Baggage`：官方客户端出网时的用户 / 会话身份。

    形如 `dumate.uid=<账号>,dumate.request_id=<uuid>,dumate.session_id=<ses>,
    user.id=<账号>,dumate.device_id=<设备号>`（`Gateway.log` 的 `To remote-llm`
    行原样如此）。网关用它把一次调用归到「哪个用户、哪条会话」——正是
    `user_rate_limit_exceeded`（用户级限流）的计数键，所以字段齐全比格式好看
    更重要。值的字符集是 `[A-Za-z0-9._|~-]`，不需要再做转义。
    """
    items: list[str] = []
    if account:
        items.append(f'dumate.uid={account}')
    if request_id:
        items.append(f'dumate.request_id={request_id}')
    if session_id:
        items.append(f'dumate.session_id={session_id}')
    if account:
        items.append(f'user.id={account}')
    if device_id:
        items.append(f'dumate.device_id={device_id}')
    return ','.join(items)


def _gateway_headers(token: str, *, account_id: str = '',
                    device_id: str = '', request_id: str = '',
                    session_id: str = '',
                    title: str = '') -> dict[str, str | bytes]:
    """模型网关请求头。

    这套头照着官方客户端**出网日志**（`Gateway.log` 的 `To remote-llm` 行）
    逐项对齐，不再靠「猜哪些头可能有用」：

      · `Baggage`：`dumate.uid` / `dumate.request_id` / `dumate.session_id` /
        `user.id` / `dumate.device_id`（见 `_baggage`）；
      · `User-Agent`：末尾必须带 `DumateApp/<版本>.<构建>`，缺了会被当成脚本；
      · `X-Dumate-Session-Title`：会话标题（首条用户消息，见 adapter）。
      · 身份头：`X-Dumate-Prd-Source` + `X-Dumate-Device-Id` 是桌面客户端真实
        出网必需的一组头：BG-*（QianfanPersonalQuota 新模型）缺任意一个都会 400
        `required headers invalid: bad request`；旧模型带上也不影响。账号身份
        （`bceAccountId`）有就发真值，没有退回 `global`。

    入站那一段（opencode → 本机代理）还会带 `X-Requested-With` /
    `X-Dumate-Client-Type` / `dumate-version` / `X-Dumate-Channel`，出网日志里
    并没有它们：网关不依赖，保留只是因为「多一个已知头不会更糟」，删掉换不来
    任何好处。
    """
    account = str(account_id or '').strip()
    rid = str(request_id or '').strip() or uuid.uuid4().hex
    sid = str(session_id or '').strip()
    device = str(device_id or '').strip()
    headers = {
        'Authorization': f'Bearer {token}',
        # 官方出网就是 `Accept: */*`（流式与否由体的 `stream` 决定）。
        'Accept': '*/*',
        'Content-Type': 'application/json',
        'X-Requested-With': 'XMLHttpRequest',
        'X-Dumate-Client-Type': C.CLIENT_TYPE,
        'X-Dumate-Account-Id': account or C.ACCOUNT_ID,
        'X-Dumate-Prd-Source': C.PRD_SOURCE,
        'dumate-version': C.APP_VERSION,
        'X-Dumate-Channel': C.CLIENT_CHANNEL,
        'User-Agent': C.CHAT_UA,
        'X-Dumate-Request-Id': rid,
        'X-Bce-Request-Id': rid,
        'Traceparent': _traceparent(),
    }
    if account:
        headers['X-Appbuilder-Dumate-Account-Id'] = account
    if device:
        headers['X-Dumate-Device-Id'] = device
    if sid:
        headers['X-Dumate-Session-Id'] = sid
    baggage = _baggage(account, rid, sid, device)
    if baggage:
        headers['Baggage'] = baggage
    text = ' '.join(str(title or '').split())[:C.SESSION_TITLE_MAX]
    if text:
        # 标题是中文（「你好」）——httpx 对 str 头按 ASCII 编码，直接塞中文会
        # `UnicodeEncodeError`；官方客户端发的是原样 UTF-8 字节，这里同样给
        # bytes，网关侧看到的与官方完全一致。
        headers['X-Dumate-Session-Title'] = text.encode('utf-8')
    return headers


def _gateway_body(body: dict, account_id: str) -> dict:
    """对话体补 `extra_parameters`（官方客户端固定字段）。

    `dumate-main-server` 在转发前由 `handler.injectExtraParameters` 注入这一块：

        {"request_source": "qianfan-desk", "user_domain_id": "<bceAccountId>"}

    网关据此判定「来源是官方桌面端、用户是谁」。缺了它，请求仍能跑，但配额 /
    频控按匿名口径统计，`user_rate_limit_exceeded` 会比官方客户端来得早得多。

    调用方自己带了 `extra_parameters` 时**只补缺**：不覆盖已有键，也不丢它们。
    `user_domain_id` 只在知道真实账号时才加——`global` 是本地占位值，发上去
    只会让网关认成一个不存在的用户。
    """
    payload = dict(body)
    current = payload.get('extra_parameters')
    extra = dict(current) if isinstance(current, dict) else {}
    extra.setdefault('request_source', C.REQUEST_SOURCE)
    account = str(account_id or '').strip()
    if account and account != C.ACCOUNT_ID:
        extra.setdefault('user_domain_id', account)
    payload['extra_parameters'] = extra
    # 官方后端在 `stream:true` 时补 `stream_options.include_usage=true`
    # （`handler.extractAndOverrideLLMRequest`）：上游才会在最后一个 chunk
    # 带 `usage`，记账不丢。调用方显式给了值就不覆盖。
    if payload.get('stream'):
        options = payload.get('stream_options')
        merged = dict(options) if isinstance(options, dict) else {}
        merged.setdefault('include_usage', True)
        payload['stream_options'] = merged
    return payload


def pick_result(payload: object) -> object:
    """上游把结果包在 `result` / `data` / 顶层三种位置，按顺序取。"""
    if not isinstance(payload, dict):
        return payload
    for key in ('result', 'data'):
        if key in payload:
            return payload[key]
    return payload


def _message_text(value: object) -> str:
    """上游 message 偶尔是 `{global: "登录凭证已过期…"}` 这种多语言对象。"""
    if isinstance(value, dict):
        for key in ('global', 'zh', 'zh-CN', 'cn', 'message', 'msg'):
            nested = value.get(key)
            if nested not in (None, ''):
                return str(nested)
        return ''
    return str(value) if value not in (None, '') else ''


def _expired(payload: object, status: int) -> bool:
    if status == 401:
        return True
    if not isinstance(payload, dict):
        return False
    try:
        code = int(payload.get('code'))
    except (TypeError, ValueError):
        code = 0
    if code in C.EXPIRED_CODES:
        return True
    # console.bce.baidu.com 的会话失效：HTTP 200 + success:false +
    # message:{global:"登录凭证已过期，请重新登录"}（没有 code）。
    message = _message_text(payload.get('message'))
    return bool(payload.get('success') is False and message
                and '登录' in message
                and ('过期' in message or '失效' in message))


def _error_text(payload: object, fallback: str) -> str:
    if isinstance(payload, dict):
        for key in ('message', 'msg', 'error_message', 'desc'):
            value = payload.get(key)
            if value:
                text = _message_text(value)
                if text:
                    return text
        error = payload.get('error')
        if isinstance(error, dict) and error.get('message'):
            return _message_text(error.get('message')) or str(error['message'])
        if isinstance(error, str):
            return error
    return fallback


def _biz_failed(payload: object) -> bool:
    """HTTP 200 不代表成功：网页接口用 `code != 0` / `success === false`。

    与参考实现同口径：显式 `success:true` 时即便 `code` 不是 0 也算成功——
    百度不同网关的 code 约定不完全一致，不能把「非 0」一律当失败。
    """
    if not isinstance(payload, dict):
        return False
    if payload.get('success') is False:
        return True
    raw = payload.get('code')
    if raw is None or raw == '':
        return False
    try:
        code = int(raw)
    except (TypeError, ValueError):
        return False
    return code != 0 and payload.get('success') is not True


def _raise_web(payload: object, status: int, what: str) -> None:
    if _expired(payload, status):
        raise PlatformError(
            _error_text(payload, 'DuMate 登录态已失效，请重新登录（扫码或粘贴 Cookie）'),
            status=401, code='login_expired', payload=payload)
    if status >= 500:
        raise PlatformError(
            f'{what} 上游 HTTP {status}', status=502, code='upstream_error',
            payload=payload)
    if status >= 400:
        raise PlatformError(
            _error_text(payload, f'{what} 上游 HTTP {status}'), status=status,
            code='web_request_failed', payload=payload)
    if _biz_failed(payload):
        raise PlatformError(
            _error_text(payload, f'{what} 业务失败'), status=502,
            code='web_biz_failed', payload=payload)


_PRODUCTION_WEB_BASES = frozenset({'https://www.dumate.cn', 'https://dumate.cn'})


def _web_bases(cookie: str = '') -> list[str]:
    """网页接口域名候选。

    官方桌面端（`console-client.js`）的 `/api/dumate/*` 全部打
    `console.bce.baidu.com`，并带 Cookie 派生出的 `csrftoken`；有这套凭证时
    优先走官方控制台，避免 `dumate.baidu.com` 把成长计划写动作判成
    `antibot_risk_blocked`。没有 `bce-user-info` / csrftoken 的旧 Cookie 仍走
    原路径（www.dumate.cn → dumate.baidu.com 容灾）。
    """
    if _web_csrf_token(cookie):
        console = C.CONSOLE_BASE.rstrip('/')
        bases = [console]
        fallback = C.WEB_BASE_FALLBACK.rstrip('/')
        if fallback and fallback not in bases:
            bases.append(fallback)
        return bases
    base = C.WEB_BASE.rstrip('/')
    bases = [base]
    if base in _PRODUCTION_WEB_BASES and C.WEB_BASE_FALLBACK not in bases:
        bases.append(C.WEB_BASE_FALLBACK)
    return bases


def _bare_forbidden(payload: object, status: int) -> bool:
    """网关层裸 403：只有 `{"error":"forbidden"}`，没有业务 code / message。"""
    return (status == 403 and isinstance(payload, dict)
            and payload.get('error') == 'forbidden'
            and payload.get('code') is None
            and not payload.get('message') and not payload.get('msg'))


async def _web_json(method: str, path: str, cookie: str, *,
                    proxy: str | None = None,
                    timeout: float = C.API_TIMEOUT,
                    body: dict | None = None,
                    headers: dict[str, str] | None = None,
                    device_id: str = '') -> dict:
    """网页接口的一次 JSON 调用。

    生产主域遇网关层裸 403（growth-plan 的 tasks / draw/status 实测）时换
    dumate.baidu.com 重试一次；业务 403 / 401 / 5xx / 网络错误都不换域。换域后
    Referer / Origin 跟随实际候选域，POST 保留 body 与额外请求头。
    """
    bases = _web_bases(cookie)
    for index, base in enumerate(bases):
        async with config.http_client(
                httpx.Timeout(timeout, connect=10),
                proxy=_selected_proxy(proxy), lane='dumate') as client:
            response = await client.request(
                method, base + path,
                headers=_web_headers(cookie, base, headers=headers,
                                      device_id=device_id),
                json=body if body is not None else None)
        text = response.text
        try:
            payload = json.loads(text) if text else {}
        except ValueError as exc:
            raise PlatformError(
                f'{path} 返回非 JSON（HTTP {response.status_code}）',
                status=502, code='bad_upstream',
                payload=text[:300]) from exc
        # GET 200 空 body 不能当成功（issue #26）：2026-12-11 起
        # www.dumate.cn 的 quota_overview 回 content-length:0，同 cookie 换
        # dumate.baidu.com 有完整 JSON。判成功会让下游把「查不到」显示成余额 0。
        # 只对 GET 生效：POST 有副作用（签到/抽奖/任务），空 body 保持原语义、
        # 不换域重放；204 属合法无内容，也不在此列。
        empty_get = (method == 'GET' and response.status_code == 200
                     and not text.strip())
        if index < len(bases) - 1 and (
                _bare_forbidden(payload, response.status_code) or empty_get):
            continue
        if empty_get:
            raise PlatformError(
                f'{path} 上游返回空响应（HTTP {response.status_code}）',
                status=502, code='empty_upstream_response',
                payload=text[:300])
        _raise_web(payload, response.status_code, path)
        return payload if isinstance(payload, dict) else {}
    return {}


# ── token ───────────────────────────────────────────────────
async def fetch_token(cookie: str, *, proxy: str | None = None,
                      timeout: float = C.TOKEN_TIMEOUT,
                      device_id: str = '') -> dict:
    """用网页 cookie 换模型网关 token。

    候选域只在「这一域本身不通」时切换：网络错误 / 5xx / 2xx 非 JSON。
    401/403 是凭证问题，换域不会变好，还会把同一份 cookie 多报给一个域。
    """
    cookie = str(cookie or '').strip()
    if not cookie:
        raise PlatformError('DuMate Cookie 为空', status=401,
                            code='login_expired')

    last: tuple[int, object, str] | None = None
    for host in C.WEB_HOSTS:
        try:
            async with config.http_client(
                    httpx.Timeout(timeout, connect=8),
                    proxy=_selected_proxy(proxy), lane='dumate') as client:
                response = await client.get(
                    host + C.TOKEN_PATH,
                    headers=_web_headers(cookie, host, device_id=device_id))
        except httpx.HTTPError as exc:
            last = (0, None, str(exc))
            continue

        text = response.text
        payload: object
        try:
            payload = json.loads(text) if text else {}
        except ValueError:
            payload = None

        if response.status_code == 200 and isinstance(payload, dict):
            result = pick_result(payload)
            token = str((result or {}).get('token') or '') \
                if isinstance(result, dict) else ''
            if token:
                return {
                    'token': token,
                    'expired_at': str((result or {}).get('expired_at')
                                      or (result or {}).get('expiredAt') or ''),
                }
            # 200 但不是预期形状：登录态失效 / 被跳登录页。
            if _expired(payload, response.status_code):
                raise PlatformError(
                    _error_text(payload, 'DuMate 登录态已失效，请重新登录（扫码或粘贴 Cookie）'),
                    status=401, code='login_expired', payload=payload)
            last = (response.status_code, payload, 'token 字段缺失')
            continue

        last = (response.status_code, payload, text[:200])
        # 凭证 / 请求问题：不换域。
        if response.status_code not in (0, 500, 502, 503, 504):
            break

    status, payload, detail = last or (0, None, '')
    if _expired(payload, status):
        raise PlatformError(
            _error_text(payload, 'DuMate 登录态已失效，请重新登录（扫码或粘贴 Cookie）'),
            status=401, code='login_expired', payload=payload)
    raise PlatformError(
        f'换取 DuMate token 失败：{_error_text(payload, detail or "网络错误")}',
        status=502, code='token_failed', payload=payload)


# ── 账号信息 / 签到 / 积分 ──────────────────────────────────
async def fetch_user_info(cookie: str, *, proxy: str | None = None,
                          timeout: float = C.API_TIMEOUT,
                          device_id: str = '') -> dict:
    payload = await _web_json('GET', C.USER_INFO_PATH, cookie,
                              proxy=proxy, timeout=timeout,
                              **_device_kwarg(device_id))
    result = pick_result(payload)
    data = result if isinstance(result, dict) else {}
    # `bceAccountId` 是网关真正认的用户维度：官方桌面端出网时
    # `X-Dumate-Account-Id` / `X-Appbuilder-Dumate-Account-Id` / `Baggage`
    # 全用它，后台的 `user_domain_id` 也取自同一个值。网页 `/user/info`
    # 直接回这个字段（真机实测），导入 / 探活时落盘，避免退化成 `global`。
    return {
        'uid': str(data.get('uid') or data.get('userId') or ''),
        'nickname': str(data.get('nickname') or data.get('displayName')
                        or data.get('name') or ''),
        'bce_account_id': str(data.get('bceAccountId')
                              or data.get('bce_account_id') or ''),
        'user_id': str(data.get('userId') or data.get('user_id') or ''),
        'passport_id': str(data.get('passportId')
                           or data.get('passport_id') or ''),
        'raw': data,
    }


async def login_bonus_info(cookie: str, *, proxy: str | None = None,
                           timeout: float = C.API_TIMEOUT,
                           device_id: str = '') -> dict:
    payload = await _web_json('GET', C.LOGIN_BONUS_INFO_PATH, cookie,
                              proxy=proxy, timeout=timeout,
                              **_device_kwarg(device_id))
    result = pick_result(payload)
    data = result if isinstance(result, dict) else {}
    return {
        'has_issued': bool(data.get('hasIssued', data.get('has_issued'))),
        'total_times': data.get('totalTimes', data.get('total_times')),
        'total_points': data.get('totalPoints', data.get('total_points')),
        'sign_in_days': data.get('signInDays', data.get('sign_in_days')) or [],
        'month_points': data.get('monthPoints', data.get('month_points')),
        'raw': data,
    }


async def claim_login_bonus(cookie: str, *, proxy: str | None = None,
                            timeout: float = C.API_TIMEOUT,
                            device_id: str = '') -> dict:
    # 1.0.105 起登录奖励写接口带 `riskContext`（官方 `claimLoginBonus` 同口径）。
    body = {'riskContext': _risk_context(cookie, device_id)}
    payload = await _web_json('POST', C.LOGIN_BONUS_PATH, cookie,
                              proxy=proxy, timeout=timeout, body=body,
                              **_device_kwarg(device_id))
    return {'result': pick_result(payload), 'raw': payload}


def _activity_list(data: object) -> list[dict]:
    """归一 `points/activity/status` 的 `activityList[]`。"""
    if not isinstance(data, dict):
        return []
    raw = data.get('activityList')
    if not isinstance(raw, list):
        raw = data.get('activity_list')
    out: list[dict] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        activity_id = str(item.get('activityId')
                          or item.get('activity_id') or '').strip()
        if not activity_id:
            continue
        out.append({
            'activity_id': activity_id,
            'activity_status': str(item.get('activityStatus')
                                   or item.get('activity_status') or ''),
            'granted': item.get('granted') is True,
            'version': item.get('version'),
            'raw': item,
        })
    return out


def _activity_variant(activities: list[dict]) -> tuple[str, dict]:
    """按 1.0.105 前端 `resolveVariant` 口径判旧 / 新 / 已领 / 无资格。

    取第一条 `activityStatus == 'available'` 的活动；`granted` 为真时归为
    `granted`，否则按 activityId 认 `old` / `new`。其余 activityId 不算资格。
    """
    for item in activities:
        if item.get('activity_status') != 'available':
            continue
        if item.get('granted'):
            return 'granted', item
        aid = item.get('activity_id')
        if aid == C.POINTS_ACTIVITY_OLD_ID:
            return 'old', item
        if aid == C.POINTS_ACTIVITY_NEW_ID:
            return 'new', item
        return 'ineligible', item
    return 'ineligible', {}


async def points_activity_status(cookie: str, *, proxy: str | None = None,
                                 timeout: float = C.API_TIMEOUT,
                                 device_id: str = '') -> dict:
    """一次性积分福利活动状态：`POST /api/dumate/points/activity/status`。

    body 固定 `{activityIds:[old_n4k7p2, new_r8m3x9], activity_version:2}`。
    返回 `variant`: `old` / `new`（可领取）/ `granted`（已领）/ `ineligible`。
    """
    payload = await _web_json(
        'POST', C.POINTS_ACTIVITY_STATUS_PATH, cookie, proxy=proxy,
        timeout=timeout,
        body={'activityIds': list(C.POINTS_ACTIVITY_IDS),
              'activity_version': C.POINTS_ACTIVITY_VERSION},
        **_device_kwarg(device_id))
    data = unwrap_result(payload)
    activities = _activity_list(data)
    variant, chosen = _activity_variant(activities)
    return {
        'variant': variant,
        'available': variant in ('old', 'new'),
        'activity_id': str(chosen.get('activity_id') or ''),
        'version': chosen.get('version'),
        'activities': activities,
        'raw': data,
    }


async def points_activity_grant(cookie: str, activity_id: str = '', *,
                                proxy: str | None = None,
                                timeout: float = C.API_TIMEOUT,
                                device_id: str = '') -> dict:
    """领取一次性积分福利：`POST /api/dumate/points/activity/grant`。

    body `{activityId}`；响应 result 是 `{success, message}`（成功时 `success`
    为真）。`activity_id` 不传时先查一次状态，取可领取的 old / new 活动。
    """
    chosen = str(activity_id or '').strip()
    variant = ''
    if not chosen:
        status = await points_activity_status(
            cookie, proxy=proxy, timeout=timeout, device_id=device_id)
        variant = str(status.get('variant') or '')
        chosen = str(status.get('activity_id') or '') \
            if variant in ('old', 'new') else ''
    if not chosen:
        return {'ok': False, 'success': False, 'skipped': True,
                'variant': variant, 'activity_id': '',
                'message': '暂无可领取的积分活动', 'raw': {}}
    payload = await _web_json(
        'POST', C.POINTS_ACTIVITY_GRANT_PATH, cookie, proxy=proxy,
        timeout=timeout, body={'activityId': chosen},
        **_device_kwarg(device_id))
    data = unwrap_result(payload)
    result = pick_result(payload)
    if isinstance(result, bool):
        success = result
        message = ''
    elif isinstance(data, dict):
        success = data.get('success') is True
        message = str(data.get('message') or data.get('msg') or '')
    else:
        success = False
        message = ''
    if not message and isinstance(payload, dict):
        message = str(payload.get('message') or payload.get('msg') or '')
    if not variant:
        if chosen == C.POINTS_ACTIVITY_OLD_ID:
            variant = 'old'
        elif chosen == C.POINTS_ACTIVITY_NEW_ID:
            variant = 'new'
    return {
        'ok': success,
        'success': success,
        'skipped': False,
        'variant': variant,
        'activity_id': chosen,
        'points': C.POINTS_ACTIVITY_BONUS_POINTS if success else 0,
        'message': message,
        'raw': data,
    }


async def quota_overview(cookie: str, *, proxy: str | None = None,
                         timeout: float = C.API_TIMEOUT,
                         device_id: str = '') -> dict:
    payload = await _web_json('GET', C.QUOTA_OVERVIEW_PATH + C.QUOTA_QUERY,
                              cookie, proxy=proxy, timeout=timeout,
                              **_device_kwarg(device_id))
    result = pick_result(payload)
    data = result if isinstance(result, dict) else {}

    def num(value: object) -> float | None:
        if value in (None, ''):
            return None
        try:
            return float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None

    total = num(data.get('totalPoints'))
    used = num(data.get('usedPoints'))
    left = max(0.0, total - used) if total is not None and used is not None else None
    packages = []
    for kind, key in (('subscription', 'subscription'),
                      ('incremental', 'incremental')):
        entries = data.get(key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            package_total = num(entry.get('totalPoints'))
            package_used = num(entry.get('usedPoints'))
            packages.append({
                'kind': kind,
                'package_type': str(entry.get('packageType') or ''),
                'source': str(entry.get('source') or ''),
                'total': package_total,
                'used': package_used,
                'left': (max(0.0, package_total - package_used)
                         if package_total is not None
                         and package_used is not None else None),
                'expire_at': (int(entry.get('expireDate') or 0) * 1000
                              or None),
                'points_expire_at': (int(entry.get('pointsExpireDate') or 0)
                                     * 1000 or None),
                # 包的**发放时刻**（上游 startDate 是秒，本仓统一毫秒）。登录奖励
                # 每天 00:00 自动发放，签到动作只是「确认」；要认出今天那笔包的
                # source='login_bonus' 并用 granted_at 判重，靠的就是这个字段。
                'granted_at': (int(entry.get('startDate') or 0) * 1000
                               or None),
                'product': str(entry.get('product') or ''),
                'status': str(entry.get('status') or ''),
            })

    throttle = data.get('modelThrottleInfo')
    return {
        'total': total,
        'used': used,
        'left': left,
        'balance_known': left is not None,
        'subscribed': bool(data.get('isSubscribed')),
        'throttled': bool(isinstance(throttle, dict)
                          and throttle.get('throttled')),
        'packages': packages,
        'raw': data,
    }


async def usage_records(cookie: str, *, start_at: int | None = None,
                        end_at: int | None = None, page: int | None = None,
                        limit: int | None = None, proxy: str | None = None,
                        timeout: float = C.API_TIMEOUT,
                        device_id: str = '') -> dict:
    """积分消耗记录（`/points/records/usage`，对话扣费明细）。

    上游**必须**带 `startAt` / `endAt`，缺一个就报「参数错误:StartAt」。返回的
    `consumedPoints` 是窗口内总扣费（字符串），`list` 是逐条记录：
    `createdAt`（秒）、`pointsChange`（带负号的字符串）、`conversationName`。
    计费规则在上游，本地无法从 token 数推算，所以只如实转述。
    """
    query: list[str] = []
    if start_at:
        query.append(f'startAt={int(start_at)}')
    if end_at:
        query.append(f'endAt={int(end_at)}')
    if page:
        query.append(f'page={int(page)}')
    if limit:
        query.append(f'limit={int(limit)}')
    suffix = ('?' + '&'.join(query)) if query else ''
    payload = await _web_json('GET', C.USAGE_RECORDS_PATH + suffix, cookie,
                              proxy=proxy, timeout=timeout,
                              **_device_kwarg(device_id))
    data = unwrap_result(payload)
    rows: list[dict] = []
    for item in (data.get('list') or []):
        if not isinstance(item, dict):
            continue
        rows.append({
            'at': _optional_int(item.get('createdAt')
                                if item.get('createdAt') is not None
                                else item.get('created_at')),
            # pointsChange 是负值（扣费），保留符号：调用方按正负着色。
            'points': _optional_float(item.get('pointsChange')
                                      if item.get('pointsChange') is not None
                                      else item.get('points_change')),
            'conversation': str(item.get('conversationName')
                                or item.get('conversation_name') or ''),
            'package_id': str(item.get('packageId')
                              or item.get('package_id') or ''),
            # 上游没有文档化的记录 id；有就带上，指纹能更精确地避免把同一秒内
            # 两笔同额扣费合并成一条。没有时退回其余字段组合。
            'record_id': str(item.get('id') or item.get('recordId')
                             or item.get('record_id') or ''),
        })
    return {
        'consumed_points': _optional_float(
            data.get('consumedPoints')
            if data.get('consumedPoints') is not None
            else data.get('consumed_points')) or 0.0,
        'total_count': _int(data.get('totalCount')
                            if data.get('totalCount') is not None
                            else data.get('total_count')),
        'list': rows,
    }


# ── 成长任务 / 抽奖 / 邀请码 ────────────────────────────────
def unwrap_result(payload: object) -> dict:
    """网页接口的结果可能再套一层 `result`（bundle 的 unwrap 同口径）。"""
    data: object = pick_result(payload)
    for _ in range(3):
        if (isinstance(data, dict) and 'result' in data
                and any(key in data for key in ('code', 'success'))):
            data = data['result']
            continue
        break
    return data if isinstance(data, dict) else {}


def _int(value: object, default: int = 0) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _optional_int(value: object) -> int | None:
    if value is None or value == '':
        return None
    return _int(value)


def _optional_float(value: object) -> float | None:
    """数字字段可能是带符号的字符串（`pointsChange: "-5.58"`）；认不出返回 None。"""
    if isinstance(value, bool) or value is None or value == '':
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _id_payload(value: object) -> object:
    """把界面统一存成字符串的 id 还原成上游要的类型。

    成长任务的 `task_id`、抽奖记录的 `draw_record_id` 在上游都是 **JSON 数字**。
    本仓为了面板统一，把它们归一成 str；如果原样发回去，服务端按数字绑定会
    失败并报「参数错误:TaskID」/「参数错误:DrawRecordID」（实测字符串
    `"10204"` 会 400，数字 `10204` 正常）。纯数字串还原成 int，其它（如
    `daily_signin`）保持字符串。
    """
    if isinstance(value, bool) or isinstance(value, int):
        return value
    text = str(value if value is not None else '').strip()
    return int(text) if text.isdigit() else text


# 不能自动完成的任务，按「卡在哪一步」分类，供界面给出可操作的提示，
# 而不是一律显示「需在客户端完成」——邀请、开通会员、下载客户端是三件
# 完全不同的事，混成一句话会让人以为换个端就能做完。
_TASK_MANUAL_REASONS = {
    'INVITATION': 'invite',
    'INVITED': 'invite',
    'FIRST_PRO_AUTO_RENEW': 'subscription',
    'PRO_AUTO_RENEW': 'subscription',
    'PC_PUSH': 'client',
    'MOBILE_PUSH': 'client',
    'DOWNLOAD_MOBILE_CHAT': 'client',
    'DOWNLOAD_PC_CHAT': 'client',
    'DUAL_LOGIN': 'client',
    'COFFEE2026': 'client',
    'COFFEE_TEAM': 'client',
    'CREATE_SCHEDULED_TASK': 'client',
    'FIRST_CREATE_SCHEDULED_TASK': 'client',
    'MEDIA_SUITE_CREATION': 'client',
    'SUITE': 'client',
    'CODE_MODE': 'client',
}


def _normalize_task(task: dict, group: dict) -> dict:
    """上游任务字段 → 面板统一形状；完成口径是 completed_count >= repeat_count。"""
    repeat = max(1, _int(task.get('repeat_count'), 1))
    completed = max(0, _int(task.get('completed_count')))
    task_type = str(task.get('task_type') or '')
    auto = task_type in C.AUTO_TASK_TYPES
    return {
        'task_id': str(task.get('task_id') or ''),
        'task_type': task_type,
        'title': str(task.get('title') or ''),
        'sub_title': str(task.get('sub_title') or ''),
        'query': str(task.get('query') or ''),
        'suite_name': str(task.get('suite_name') or ''),
        'jump_link': str(task.get('jump_link') or ''),
        'reward_count': _int(task.get('reward_count')),
        'reward_points': _int(task.get('reward_points')),
        'repeat_count': repeat,
        'completed_count': completed,
        'done': completed >= repeat,
        'auto': auto,
        # 机器可读原因（invite / subscription / client），文案由前端按语言渲染。
        'manual_reason': '' if auto else _TASK_MANUAL_REASONS.get(
            task_type, 'client'),
        'display_terminal': (task.get('display_terminal')
                             if isinstance(task.get('display_terminal'), list)
                             else []),
        'group_code': str(group.get('group_code') or ''),
        'group_name': str(group.get('group_name') or ''),
        'raw': task,
    }


async def tasks(cookie: str, *, proxy: str | None = None,
                timeout: float = C.API_TIMEOUT,
                device_id: str = '') -> dict:
    """成长计划任务列表：`POST /activity/growth-plan/tasks`。

    安装版桌面端（1.0.105）已把任务列表改成 POST，body 带 `device: pc`、
    `version` 与 `riskContext`；`device=pc` 才会带 PC 侧任务（PC_PUSH /
    DUAL_LOGIN）。1.0.105 新增的 CREATE_SCHEDULED_TASK /
    MEDIA_SUITE_CREATION / SUITE / COFFEE_TEAM 等仍需在客户端完成，
    `_TASK_MANUAL_REASONS` 统一归为 `client`。
    """
    payload = await _web_json(
        'POST', C.TASKS_PATH, cookie, proxy=proxy, timeout=timeout,
        body={'device': C.TASKS_DEVICE, 'version': C.APP_VERSION,
              'riskContext': _risk_context(cookie, device_id)},
        **_device_kwarg(device_id))
    data = unwrap_result(payload)
    groups: list[dict] = []
    flat: list[dict] = []
    raw_groups = data.get('groups')
    if isinstance(raw_groups, list):
        for group in raw_groups:
            if not isinstance(group, dict):
                continue
            items = group.get('tasks')
            normalized = [
                _normalize_task(item, group)
                for item in (items if isinstance(items, list) else [])
                if isinstance(item, dict) and str(item.get('task_id') or '')
            ]
            groups.append({
                'group_code': str(group.get('group_code') or ''),
                'group_name': str(group.get('group_name') or ''),
                'tasks': normalized,
                'raw': group,
            })
            flat.extend(normalized)
    return {'groups': groups, 'tasks': flat, 'raw': data}


async def complete_task(cookie: str, task_id: str, *, proxy: str | None = None,
                        timeout: float = C.API_TIMEOUT,
                        device_id: str = '') -> dict:
    """上报任务完成：`POST /activity/growth-plan/task/complete` body `{task_id}`。

    业务失败（例如 410121「该任务次数已发放」）由 `_web_json` 抛
    `PlatformError`，调用方从 `exc.payload` 里取业务码决定是否按「已完成」处理。
    2026-12-17 社区实测：桌面端口径要带 `source: pc`（旧 `web` 已改）。

    `task_id` 必须按**数字**发送：上游按数字绑定，字符串会报
    「参数错误:TaskID」（2026-12 实测），所以这里统一过 `_id_payload`。
    """
    payload = await _web_json(
        'POST', C.TASK_COMPLETE_PATH, cookie, proxy=proxy, timeout=timeout,
        body={'task_id': _id_payload(task_id),
              'riskContext': _risk_context(cookie, device_id),
              'source': C.ACTIVITY_SOURCE_PC},
        **_device_kwarg(device_id))
    return {'result': unwrap_result(payload), 'raw': payload}


async def draw_status(cookie: str, *, proxy: str | None = None,
                      timeout: float = C.API_TIMEOUT,
                      device_id: str = '') -> dict:
    """抽奖状态：剩余次数 / 奖品池 / 我的奖品 / 中奖记录。"""
    payload = await _web_json(
        'GET', f'{C.DRAW_STATUS_PATH}?source={C.ACTIVITY_SOURCE_PC}', cookie,
        proxy=proxy, timeout=timeout, **_device_kwarg(device_id))
    data = unwrap_result(payload)
    return {
        # 缺字段 / null 与「确实是 0 次」要分开：前者不该把抽奖按钮锁死。
        'remaining_draws': _optional_int(
            data.get('remaining_draws', data.get('remainingDraws'))),
        'prizes': data.get('prizes') if isinstance(data.get('prizes'), list)
        else [],
        'my_prizes': (data.get('my_prizes')
                      if isinstance(data.get('my_prizes'), list) else []),
        'winning_records': (data.get('winning_records')
                            if isinstance(data.get('winning_records'), list)
                            else []),
        'raw': data,
    }


async def draw(cookie: str, request_id: str, *, proxy: str | None = None,
               timeout: float = C.API_TIMEOUT,
               device_id: str = '') -> dict:
    """抽一次奖：`POST /activity/growth-plan/draw`。

    幂等键（客户端用 `crypto.randomUUID()` 生成），必须每次新生成；复用同一个
    值会让第二次被上游当成重复请求。2026-12-17 社区实锤的请求形状：body 带
    `x-bce-request-id` / `request_id`（同值）与 `source: pc`，**请求头**也带
    `X-Bce-Request-Id`（旧形状缺头/用 web 会被风控拒）。
    """
    key = str(request_id or '')
    payload = await _web_json(
        'POST', C.DRAW_PATH, cookie, proxy=proxy, timeout=timeout,
        body={'x-bce-request-id': key, 'request_id': key,
              'riskContext': _risk_context(cookie, device_id),
              'source': C.ACTIVITY_SOURCE_PC},
        headers={'X-Bce-Request-Id': key},
        **_device_kwarg(device_id))
    data = unwrap_result(payload)
    record_id = str(data.get('draw_record_id')
                    or data.get('drawRecordId')
                    or data.get('record_id')
                    or data.get('recordId') or '').strip()
    # 上游风控拦截时 HTTP 仍 200 + code 0，只在 result 里塞一条 notice
    # （例如 `{"code":"antibot_risk_blocked","message":"您的账号异常…"}`），
    # 没有 draw_record_id。直接报「缺少 draw_record_id」会误导排障，按 notice
    # 的业务码与文案抛出，界面能提示申诉。
    notice = data.get('notice')
    if not isinstance(notice, dict) and isinstance(payload, dict):
        notice = payload.get('notice')
    if not record_id and isinstance(notice, dict) and (
            notice.get('code') or notice.get('message')):
        code = str(notice.get('code') or '').strip() or 'draw_notice'
        message = str(notice.get('message') or '').strip() \
            or str(data.get('message') or payload.get('message') or '').strip() \
            or '抽奖被上游拦截，奖励未发放'
        raise PlatformError(message, status=403, code=code, payload=payload)
    # 网页端把奖品字段直接放在抽奖结果顶层（`prize_name` / `prize_type` /
    # `prize_value`），不是嵌套的 `prize` 对象。
    prize: dict[str, Any] = {}
    for key_name in ('prize_name', 'prize_type', 'prize_value'):
        if data.get(key_name) not in (None, ''):
            prize[key_name] = data[key_name]
    nested = data.get('prize')
    if not prize and isinstance(nested, dict):
        prize = dict(nested)
    return {
        'draw_record_id': record_id,
        'remaining_draws': _optional_int(
            data.get('remaining_draws', data.get('remainingDraws'))),
        'prize': prize or None,
        'prize_name': str(prize.get('prize_name') or prize.get('name') or ''),
        'prize_type': str(prize.get('prize_type') or ''),
        'draw_time': str(data.get('draw_time') or ''),
        'notice': notice if isinstance(notice, dict) else None,
        'raw': data,
        'payload': payload,
    }


async def claim_prize(cookie: str, draw_record_id: str, *,
                      contact: str = '', proxy: str | None = None,
                      timeout: float = C.API_TIMEOUT,
                      device_id: str = '') -> dict:
    """领取实物奖品：`POST /activity/growth-plan/prize/claim`。

    积分 / 会员类奖品抽到即自动到账，**不要**再调这个接口；对已 SUCCESS 的
    记录调用会报「参数错误:DrawRecordID」。只有实物奖（`prize_type=PHYSICAL`）
    需要收货信息。`draw_record_id` 同样要按数字发送（见 `_id_payload`）。
    """
    body: dict[str, Any] = {'draw_record_id': _id_payload(draw_record_id)}
    if str(contact or '').strip():
        body['contact'] = str(contact).strip()
    payload = await _web_json(
        'POST', C.PRIZE_CLAIM_PATH, cookie, proxy=proxy, timeout=timeout,
        body=body, **_device_kwarg(device_id))
    return {'result': unwrap_result(payload), 'raw': payload}


async def invitation_code(cookie: str, *, proxy: str | None = None,
                          timeout: float = C.API_TIMEOUT,
                          activity_id: str = '',
                          device_id: str = '') -> dict:
    """自己名下的邀请码：`GET /invitation_code/get?activityId=`。"""
    path = C.INVITATION_CODE_GET_PATH
    if activity_id:
        path += '?activityId=' + activity_id
    payload = await _web_json('GET', path, cookie, proxy=proxy, timeout=timeout,
                              **_device_kwarg(device_id))
    data = unwrap_result(payload)
    return {
        'invitation_code': str(data.get('invitationCode') or ''),
        'type': str(data.get('type') or ''),
        'created_at': _int(data.get('createdAt')),
        'invite_message': str(data.get('inviteMessage') or ''),
        'raw': data,
    }


async def invited_count(cookie: str, *, proxy: str | None = None,
                        timeout: float = C.API_TIMEOUT,
                        activity_id: str = '',
                        device_id: str = '') -> dict:
    """邀请统计：`GET /invitation_code/invited/count?activityId=`。"""
    path = C.INVITATION_CODE_INVITED_COUNT_PATH
    if activity_id:
        path += '?activityId=' + activity_id
    payload = await _web_json('GET', path, cookie, proxy=proxy, timeout=timeout,
                              **_device_kwarg(device_id))
    data = unwrap_result(payload)
    return {
        'invited_count': _int(data.get('invitedCount')),
        'total_points': _int(data.get('totalPoints')),
        'raw': data,
    }


async def redeem_invitation_code(cookie: str, code: str, *,
                                 proxy: str | None = None,
                                 timeout: float = C.API_TIMEOUT,
                                 activity_id: str = '',
                                 device_id: str = '') -> dict:
    """填写别人的邀请码：`POST /invitation_code/redeem`。

    body 与网页 bundle 一致：`{invitationCode, timezone, source, activityId?}`。
    邀请码区分大小写，调用方只做 `strip()`，不改大小写。
    """
    body: dict[str, Any] = {
        'invitationCode': str(code or '').strip(),
        'timezone': C.INVITATION_TIMEZONE,
        'source': C.ACTIVITY_SOURCE_PC,
        'redeemActivity': C.INVITE_REDEEM_ACTIVITY,
        'riskContext': _risk_context(cookie, device_id),
    }
    if activity_id:
        body['activityId'] = activity_id
    payload = await _web_json(
        'POST', C.INVITATION_CODE_REDEEM_PATH, cookie, proxy=proxy,
        timeout=timeout, body=body, **_device_kwarg(device_id))
    data = unwrap_result(payload)
    return {
        'message': str(payload.get('message') or '')
        if isinstance(payload, dict) else '',
        'notice': data.get('notice') if isinstance(data.get('notice'), dict)
        else data,
        'raw': data,
        'payload': payload,
    }


async def activity_status(cookie: str, *, proxy: str | None = None,
                          timeout: float = C.API_TIMEOUT,
                          device_id: str = '') -> dict:
    """成长计划活动状态：`GET /api/dumate/activity/status`。

    对应安装版 `getStatus`：`?activity_id=growth_plan_2026&activity_version=2`
    → `{enabled, start_time, end_time}`（当前面板不直接展示，供排障 / 校验）。
    """
    payload = await _web_json(
        'GET', C.ACTIVITY_STATUS_PATH + C.ACTIVITY_STATUS_QUERY, cookie,
        proxy=proxy, timeout=timeout, **_device_kwarg(device_id))
    data = unwrap_result(payload)
    return {
        'enabled': data.get('enabled'),
        'start_time': data.get('start_time', data.get('startTime')),
        'end_time': data.get('end_time', data.get('endTime')),
        'raw': data,
    }


async def activity_modules(cookie: str, *, proxy: str | None = None,
                           timeout: float = C.API_TIMEOUT,
                           device_id: str = '') -> dict:
    """成长计划页面模块：`GET /api/dumate/activity/growth-plan/modules`。"""
    payload = await _web_json(
        'GET', C.ACTIVITY_MODULES_PATH, cookie, proxy=proxy, timeout=timeout,
        **_device_kwarg(device_id))
    data = unwrap_result(payload)
    modules = data.get('modules')
    return {
        'modules': modules if isinstance(modules, list) else [],
        'raw': data,
    }


async def activity_page_status(cookie: str, *, proxy: str | None = None,
                               timeout: float = C.API_TIMEOUT,
                               device_id: str = '') -> dict:
    """成长计划页面状态：`GET /api/dumate/activity/growth-plan/page/status`。"""
    payload = await _web_json(
        'GET', C.ACTIVITY_PAGE_STATUS_PATH, cookie, proxy=proxy,
        timeout=timeout, **_device_kwarg(device_id))
    data = unwrap_result(payload)
    return {
        'has_opened_page': data.get('has_opened_page',
                                     data.get('hasOpenedPage')),
        'growth_plan_enable': data.get('growth_plan_enable',
                                       data.get('growthPlanEnable')),
        'raw': data,
    }


async def rate_limit_check(cookie: str, *, enable_timer: bool = False,
                           proxy: str | None = None,
                           timeout: float = C.API_TIMEOUT,
                           device_id: str = '') -> dict:
    """只读模型限流诊断：`GET /api/dumate/user/rate_limit/check`。"""
    path = C.RATE_LIMIT_CHECK_PATH + '?clientType=desktop'
    if enable_timer:
        path += '&enableTimer=true'
    payload = await _web_json('GET', path, cookie, proxy=proxy,
                              timeout=timeout, **_device_kwarg(device_id))
    data = unwrap_result(payload)
    throttle = data.get('modelThrottleInfo')
    throttle = throttle if isinstance(throttle, dict) else {}
    return {
        'throttled': bool(throttle.get('throttled')),
        'model_throttle_info': throttle,
        'raw': data,
    }


# ── 对话 ────────────────────────────────────────────────────
def _retry_after_seconds(response: httpx.Response,
                         payload: object) -> int | None:
    """429 的等待秒数：标准 `Retry-After` 优先，其次网关 guard 的毫秒提示。

    DuMate 的模型级限流不回 `Retry-After`，只回 `guard-retry-after-ms`
    （响应头）或 `retry_after_ms`（错误体）；不读它们，调用方会把一小时的
    窗口当成「没有等待时间」立刻重试。响应头与错误体都是毫秒，换算成秒
    交给上层（`PlatformError.retry_after` / OpenAI 错误体）。
    """

    def seconds(value: object, *, millis: bool) -> int | None:
        try:
            number = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None
        if millis:
            number /= 1000.0
        if number <= 0:
            return None
        return max(1, int(round(number)))

    raw = response.headers.get('retry-after')
    value = seconds(raw, millis=False)
    if value is not None:
        return value
    value = seconds(response.headers.get('guard-retry-after-ms'), millis=True)
    if value is not None:
        return value
    if isinstance(payload, dict):
        holders = (payload, payload.get('error'))
        for holder in holders:
            if not isinstance(holder, dict):
                continue
            value = seconds(holder.get('retry_after_ms'), millis=True)
            if value is not None:
                return value
            value = seconds(holder.get('retry_after'), millis=False)
            if value is not None:
                return value
    return None


def _chat_error(response: httpx.Response, text: str) -> PlatformError:
    """把网关错误映射成带「该不该换号」语义的状态码。

    401 = token 失效（adapter 强刷一次）；402 = 积分耗尽；429 = 限流；
    5xx = 上游故障；其它 4xx 是请求本身的问题，换号也不会成功。
    """
    payload: object = None
    try:
        payload = json.loads(text) if text else None
    except ValueError:
        payload = None
    message = _error_text(payload, text[:200] or f'上游 HTTP {response.status_code}')
    status = response.status_code
    if status == 401:
        return PlatformError(message, status=401, code='token_expired',
                             payload=payload)
    if status == 402:
        return PlatformError(message, status=402, code='quota_exceeded',
                             payload=payload)
    if status == 429:
        retry_after = _retry_after_seconds(response, payload)
        return PlatformError(message, status=429, code='rate_limited',
                             retry_after=retry_after, payload=payload)
    if status >= 500:
        return PlatformError(message, status=502, code='upstream_error',
                             payload=payload)
    return PlatformError(message, status=status, code='bad_request',
                         payload=payload)


async def list_models(token: str, *, proxy: str | None = None,
                      timeout: float = C.API_TIMEOUT,
                      account_id: str = '') -> list[dict]:
    """`GET /gateway/apis/v1/models`：线上模型目录（Bearer token 鉴权）。

    这条链路**不依赖桌面客户端**：网页账号换来的 app token 就能拉，所以管理端
    刷新模型时可以先问云端，再退回桌面端 `opencode.json`。

    返回上游 `data[]` 原样条目（未过滤）；形状不对时抛 `bad_upstream`。
    401 表示 token 失效，调用方强刷一次即可。
    """
    headers = {
        'Authorization': f'Bearer {token}',
        'Accept': 'application/json',
        'X-Dumate-Client-Type': C.CLIENT_TYPE,
    }
    if account_id:
        headers['X-Dumate-Account-Id'] = account_id
        headers['X-Appbuilder-Dumate-Account-Id'] = account_id
    url = C.GATEWAY_BASE + C.MODELS_PATH
    async with config.http_client(
            httpx.Timeout(timeout, connect=10),
            proxy=_selected_proxy(proxy), lane='dumate') as client:
        response = await client.get(url, headers=headers)
    text = response.text
    if response.status_code >= 400:
        raise _chat_error(response, text)
    try:
        payload = json.loads(text) if text else {}
    except ValueError as exc:
        raise PlatformError(f'{C.MODELS_PATH} 返回非 JSON', status=502,
                            code='bad_upstream', payload=text[:300]) from exc
    items = payload.get('data') if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise PlatformError(f'{C.MODELS_PATH} 响应缺少 data 数组', status=502,
                            code='bad_upstream', payload=text[:300])
    return [item for item in items if isinstance(item, dict)]


async def chat(token: str, body: dict, *, proxy: str | None = None,
               timeout: float = C.CHAT_TIMEOUT, account_id: str = '',
               device_id: str = '', request_id: str = '',
               session_id: str = '', title: str = '') -> dict:
    """非流式对话，返回上游 JSON。"""
    headers = _gateway_headers(token, account_id=account_id,
                               device_id=device_id, request_id=request_id,
                               session_id=session_id, title=title)
    payload = _gateway_body(body, account_id)
    url = C.GATEWAY_BASE + C.CHAT_PATH
    dump = bool(_dump_dir())
    if dump:
        _dump_request('POST', url, headers, payload)
    async with config.http_client(
            httpx.Timeout(timeout, connect=10),
            proxy=_selected_proxy(proxy), lane='dumate') as client:
        response = await client.post(
            url, headers=headers,
            content=json.dumps(payload, ensure_ascii=False).encode('utf-8'))
    text = response.text
    if dump:
        _dump_response(response.status_code, text)
    if response.status_code >= 400:
        raise _chat_error(response, text)
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise PlatformError('DuMate 对话响应不是 JSON', status=502,
                            code='bad_upstream', payload=text[:300]) from exc
    if not isinstance(payload, dict):
        raise PlatformError('DuMate 对话响应形状异常', status=502,
                            code='bad_upstream', payload=payload)
    return payload


async def open_chat(token: str, body: dict, *, proxy: str | None = None,
                    idle_timeout: float = C.CHAT_IDLE_TIMEOUT,
                    connect_timeout: float = 10, account_id: str = '',
                    device_id: str = '', request_id: str = '',
                    session_id: str = '', title: str = '') -> httpx.Response:
    """流式对话：返回**未读取**的上游响应（调用方负责关闭）。

    上游正常情况下回 `text/event-stream`；登录态失效时可能回 HTTP 200 +
    JSON（不是 SSE）。照原样透传会把一段 JSON 当成 SSE 发给客户端，所以
    非 SSE 的响应在这里一次性读完并按错误归类。
    """
    headers = {**_gateway_headers(token, account_id=account_id,
                                  device_id=device_id,
                                  request_id=request_id,
                                  session_id=session_id, title=title),
               'Accept': 'text/event-stream'}
    payload = _gateway_body(body, account_id)
    url = C.GATEWAY_BASE + C.CHAT_PATH
    dump = bool(_dump_dir())
    if dump:
        _dump_request('POST', url, headers, payload)
    async with config.http_client(
            httpx.Timeout(idle_timeout, connect=connect_timeout),
            proxy=_selected_proxy(proxy), lane='dumate') as client:
        request = client.build_request(
            'POST', url, headers=headers,
            content=json.dumps(payload, ensure_ascii=False).encode('utf-8'))
        response = await client.send(request, stream=True)
        if response.status_code >= 400:
            text = (await response.aread()).decode('utf-8', errors='replace')
            await response.aclose()
            if dump:
                _dump_response(response.status_code, text)
            raise _chat_error(response, text)
        ctype = str(response.headers.get('content-type') or '').lower()
        if 'text/event-stream' not in ctype:
            text = (await response.aread()).decode('utf-8', errors='replace')
            await response.aclose()
            if dump:
                _dump_response(response.status_code, text)
            payload: object = None
            try:
                payload = json.loads(text) if text else None
            except ValueError:
                payload = None
            if _expired(payload, response.status_code):
                raise PlatformError(
                    _error_text(payload, 'DuMate 登录态已失效'),
                    status=401, code='token_expired', payload=payload)
            raise PlatformError(
                _error_text(payload, text[:200] or '对话接口未返回 SSE'),
                status=502, code='bad_upstream', payload=payload)
        return response
