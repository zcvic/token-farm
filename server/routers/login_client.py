"""本地登录器的管理面接口（契约与边界见 server/loginclient.py）。

前缀刻意不从 `/api/platforms` 下走：这些接口的鉴权是**设备令牌**而不是管理面
会话，放在一起容易让人误以为「有会话就能调」。三组接口：

  · 配对（面板发起码 / 客户端换令牌）——只有配对码需要会话；
  · 设备管理（列出 / 停用 / 删除）——只接受**会话管理员**，与 tokens.py 同一
    原则：能吊销凭据的入口不对凭据自己开放；
  · 登录与导入（客户端）——只接受设备令牌，作用域就是这三件事。

`/login/*` 与 `/accounts/import` 是对既有平台适配器的薄转发：真正的状态机、
轮换、落盘仍在 `server/platforms/*`，这里只做鉴权与形状转换。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request

from .. import loginclient, security
from ..iputil import client_ip
from ..platforms import PlatformError, get as get_platform
from ..platforms import dual_login

logger = logging.getLogger('workbuddy.loginclient')

router = APIRouter(prefix='/api/login-client', tags=['login-client'])


# ── 鉴权 ────────────────────────────────────────────────────
def _bearer(request: Request) -> str:
    raw = str(request.headers.get('authorization') or '')
    if raw.lower().startswith('bearer '):
        return raw[7:].strip()
    return ''


def require_client(request: Request) -> dict[str, Any]:
    """只接受设备令牌（`wbc_`）。会话 Cookie 在这里**不算**身份。

    这条边界是有意的：登录器的能力面比会话小得多，混用会让「客户端能做什么」
    变成「当前登录的人是谁」的隐函数，审计里也分不清动作是谁发的。
    """
    token = _bearer(request)
    if not token:
        raise HTTPException(status_code=401,
                            detail='缺少登录器令牌（Authorization: Bearer wbc_…）')
    device = loginclient.authenticate(token, client_ip(request))
    if device is None:
        raise HTTPException(status_code=401, detail='登录器令牌无效、已停用或已过期')
    request.state.login_client_id = device['client_id']
    return device


def _adapter(name: str):
    adapter = get_platform(name)
    if adapter is None:
        raise HTTPException(status_code=404, detail=f'未知平台 {name!r}')
    if not (getattr(adapter, 'ui_visible', True)
            or getattr(adapter, 'login_client_visible', False)):
        raise HTTPException(status_code=400, detail=f'{adapter.label} 不是可登录平台')
    return adapter


def _fail(exc: PlatformError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=exc.message)


def _body(value: dict | None) -> dict:
    return value if isinstance(value, dict) else {}


# ── 配对 ────────────────────────────────────────────────────
@router.post('/pairing')
def create_pairing(user: dict = Depends(security.require_session_account_adder)) -> dict:
    """在面板里生成一次性配对码（10 分钟有效，单次使用）。"""
    try:
        out = loginclient.issue_code(user)
    except loginclient.PairError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc
    security.audit(user, 'login_client_pairing_code', '', '')
    return out


@router.post('/pair')
def pair(request: Request, body: dict = Body(...)) -> dict:
    """客户端拿配对码（或账号密码）换设备令牌。明文令牌只在响应里出现一次。"""
    ip = client_ip(request)
    if loginclient.pair_limited(ip):
        raise HTTPException(status_code=429,
                            detail='配对失败次数过多，请 10 分钟后再试')
    # 与 /api/login 同一条全局限速：配对多了一种猜密码的入口，就不该多一套口径。
    limited, retry_after = security.login_rate_limited()
    if limited:
        raise HTTPException(status_code=429, detail='尝试过于频繁，请稍后再试',
                            headers={'Retry-After': str(retry_after)})
    payload = _body(body)
    name = str(payload.get('name') or '').strip()[:64]
    code = str(payload.get('code') or '').strip()
    try:
        if code:
            out = loginclient.pair_with_code(code, name=name, ip=ip)
        else:
            username = str(payload.get('username') or '').strip()[:64]
            password = str(payload.get('password') or '')
            if not username or not password:
                raise HTTPException(status_code=400,
                                    detail='需要配对码，或用户名 + 密码')
            out = loginclient.pair_with_password(
                username, password, name=name, ip=ip)
    except loginclient.PairError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc
    return {'server': 'ok', **out}


@router.get('/devices')
def list_devices(user: dict = Depends(security.require_session_admin)) -> list[dict]:
    """列出已配对的登录器。**不含明文与哈希。**"""
    return loginclient.list_clients()


@router.patch('/devices/{client_id}')
def update_device(client_id: int, body: dict = Body(...),
                  user: dict = Depends(security.require_session_admin)) -> dict:
    enabled = bool(_body(body).get('enabled', True))
    if not loginclient.set_enabled(client_id, enabled):
        raise HTTPException(status_code=404, detail='没有这个登录器')
    security.audit(user, 'login_client_update', str(client_id),
                   'enabled' if enabled else 'disabled')
    return {'id': client_id, 'enabled': enabled}


@router.delete('/devices/{client_id}')
def delete_device(client_id: int,
                  user: dict = Depends(security.require_session_admin)) -> dict:
    if not loginclient.delete(client_id):
        raise HTTPException(status_code=404, detail='没有这个登录器')
    security.audit(user, 'login_client_delete', str(client_id), '')
    return {'id': client_id, 'deleted': True}


# ── manifest ────────────────────────────────────────────────
@router.get('/manifest')
def get_manifest(device: dict = Depends(require_client)) -> dict:
    """客户端唯一的协议知识来源（端口 / 回调形状 / 能力标记）。"""
    return loginclient.manifest()


# ── 网页登录（薄转发）────────────────────────────────────────
@router.post('/login/start')
async def login_start(body: dict = Body(...), device: dict = Depends(require_client)) -> dict:
    """发起一次网页登录。

    对回环回调的平台，`callback_url` 是**服务端自己收不到**的那个地址；
    客户端照它的端口在本机监听，把浏览器送来的原始回调再 POST 回来。

    `callback_port` 只给「端口由客户端决定」的平台用（manifest 里
    `callback.mode == "client_chooses"`，当前是 DevEco）：客户端先在本机占好
    端口再发起登录，服务端把它写进授权页，回调直接落到用户电脑上——不必经
    面板中继改写华为页面。没给这个字段时照旧由服务端绑端口 / 走中继。
    """
    payload = _body(body)
    name = str(payload.get('platform') or '').strip()
    adapter = _adapter(name)
    starter = getattr(adapter, 'login_start', None)
    if starter is None:
        raise HTTPException(status_code=400,
                            detail=f'{adapter.label} 不支持网页登录')
    realm = str(payload.get('realm') or 'cn').strip().lower()
    mode = str(payload.get('mode') or 'qr').strip().lower()
    try:
        import inspect  # noqa: PLC0415 —— 只在需要判断签名时用
        params = inspect.signature(starter).parameters
        extra: dict[str, Any] = {}
        if 'callback_port' in params:
            port = payload.get('callback_port')
            if port not in (None, '', 0):
                extra['callback_port'] = port
        if 'auto' in params:
            # `auto=True` 会让适配器去读**服务端这台机器**上的浏览器
            # （Discovery 的 `browser.read_tokens`）。登录器场景下浏览器在
            # 用户自己电脑上，服务端读不到——那条后台线程只会白轮询到超时，
            # 还让人以为「服务端已经接手了」。所以这里显式关掉，凭据一律
            # 由客户端粘回来。
            out = starter(realm=realm, mode=mode, auto=False, **extra)
        elif 'mode' in params:
            out = starter(realm=realm, mode=mode, **extra)
        else:
            out = starter(realm=realm, **extra)
    except PlatformError as exc:
        raise _fail(exc) from exc
    except ValueError as exc:
        # 适配器按 `ValueError` 报「端口不合法」时也要给 400，而不是 500。
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    security.audit(device, 'login_client_start', name, f'{realm}/{mode}')
    return {'platform': name, **out}


@router.get('/login/poll')
def login_poll(platform: str = Query(...), login_id: str = Query(...),
               device: dict = Depends(require_client)) -> dict:
    adapter = _adapter(platform)
    poller = getattr(adapter, 'login_poll', None)
    if poller is None:
        raise HTTPException(status_code=400,
                            detail=f'{adapter.label} 不支持网页登录')
    try:
        return {'platform': platform, **poller(login_id)}
    except PlatformError as exc:
        raise _fail(exc) from exc


@router.post('/login/{login_id}/callback')
async def login_callback(login_id: str, body: dict = Body(...),
                         device: dict = Depends(require_client)) -> dict:
    payload = _body(body)
    name = str(payload.get('platform') or '').strip()
    adapter = _adapter(name)
    submitter = getattr(adapter, 'login_submit_callback', None)
    if submitter is None:
        raise HTTPException(status_code=400,
                            detail=f'{adapter.label} 不支持网页登录回调')
    callback = str(payload.get('url') or '').strip()
    if not callback:
        raise HTTPException(status_code=400, detail='缺少回调地址')
    # 少数平台的回调是表单 POST（DevEco）。登录器把请求体一并带回来：
    # 地址里没有 query 时，把表单体当成 query 交给适配器解析——它们的
    # `parse_callback_url` 只认一套参数名，这样一条路径就能覆盖两种形状。
    form = str(payload.get('body') or '').strip()
    if form and '?' not in callback and '=' in form:
        callback = callback + '?' + form
    # Tabbit / Discovery / 豆包这条「回调」其实是**整段网页 Cookie**（16 KB 上限，
    # 见 platforms/tabbit/login.py 的 `_MAX_PASTE_LEN`）。8 KB 会在浏览器
    # Cookie 多几个域时就误报「回调地址过长」，所以对齐适配器的上限。
    if len(callback) > 16 * 1024:
        raise HTTPException(status_code=400, detail='回调内容过长')
    try:
        out = await asyncio.to_thread(submitter, login_id, callback)
    except PlatformError as exc:
        raise _fail(exc) from exc
    security.audit(device, 'login_client_callback', name, login_id)
    return {'platform': name, **out}


@router.post('/login/{login_id}/send-code')
async def login_send_code(login_id: str, body: dict = Body(...),
                          device: dict = Depends(require_client)) -> dict:
    payload = _body(body)
    name = str(payload.get('platform') or '').strip()
    adapter = _adapter(name)
    sender = getattr(adapter, 'login_send_code', None)
    if sender is None:
        raise HTTPException(status_code=400,
                            detail=f'{adapter.label} 不支持短信验证码登录')
    phone = str(payload.get('phone') or '').strip()
    try:
        out = await asyncio.to_thread(sender, login_id, phone)
    except PlatformError as exc:
        raise _fail(exc) from exc
    # 发码在上游会产生**真实短信**（费钱、会被风控计数）：必须留痕。
    # 号码本身不写进审计（那是凭据级信息），只记平台与会话。
    security.audit(device, 'login_client_send_code', name, login_id)
    return {'platform': name, **out}


@router.post('/login/{login_id}/code')
async def login_submit_code(login_id: str, body: dict = Body(...),
                            device: dict = Depends(require_client)) -> dict:
    payload = _body(body)
    name = str(payload.get('platform') or '').strip()
    adapter = _adapter(name)
    submitter = getattr(adapter, 'login_submit_code', None)
    if submitter is None:
        raise HTTPException(status_code=400,
                            detail=f'{adapter.label} 不支持短信验证码登录')
    code = str(payload.get('code') or '').strip()
    try:
        out = await asyncio.to_thread(submitter, login_id, code)
    except PlatformError as exc:
        raise _fail(exc) from exc
    security.audit(device, 'login_client_submit_code', name, login_id)
    return {'platform': name, **out}


@router.delete('/login/{login_id}')
def login_cancel(login_id: str, platform: str = Query(...),
                 device: dict = Depends(require_client)) -> dict:
    adapter = _adapter(platform)
    canceller = getattr(adapter, 'login_cancel', None)
    if canceller is None:
        raise HTTPException(status_code=400,
                            detail=f'{adapter.label} 不支持网页登录')
    cancelled = bool(canceller(login_id))
    security.audit(device, 'login_client_cancel', platform, login_id)
    return {'platform': platform, 'cancelled': cancelled}


# ── 双平台串行登录（一次验证码登录两个平台）──────────────────
@router.post('/dual-login/start')
async def dual_login_start(body: dict = Body(...),
                           device: dict = Depends(require_client)) -> dict:
    """发起双平台串行登录：入口决定先后顺序（果办→码道 / 码道→果办）。"""
    payload = _body(body)
    entry = str(payload.get('platform') or payload.get('entry') or '').strip().lower()
    realm = str(payload.get('realm') or 'cn').strip().lower()
    mode = str(payload.get('mode') or 'qr').strip().lower()
    try:
        out = await asyncio.to_thread(dual_login.start, entry, realm, mode)
    except PlatformError as exc:
        raise _fail(exc) from exc
    security.audit(device, 'login_client_dual_start', entry,
                   str(out.get('dual_id') or ''))
    return out


@router.get('/dual-login/poll')
async def dual_login_poll(dual_id: str = Query(...),
                          device: dict = Depends(require_client)) -> dict:
    try:
        return await asyncio.to_thread(dual_login.poll, dual_id)
    except PlatformError as exc:
        raise _fail(exc) from exc


@router.post('/dual-login/{dual_id}/callback')
async def dual_login_callback(dual_id: str, body: dict = Body(...),
                              device: dict = Depends(require_client)) -> dict:
    payload = _body(body)
    platform = str(payload.get('platform') or '').strip().lower()
    login_id = str(payload.get('login_id') or '').strip()
    callback = str(payload.get('url') or '').strip()
    form = str(payload.get('body') or '').strip()
    try:
        out = await asyncio.to_thread(
            dual_login.submit_callback, dual_id, platform, login_id,
            callback, form)
    except PlatformError as exc:
        raise _fail(exc) from exc
    security.audit(device, 'login_client_dual_callback', platform, dual_id)
    return out


@router.delete('/dual-login/{dual_id}')
async def dual_login_cancel(dual_id: str,
                            device: dict = Depends(require_client)) -> dict:
    try:
        out = await asyncio.to_thread(dual_login.cancel, dual_id)
    except PlatformError as exc:
        raise _fail(exc) from exc
    security.audit(device, 'login_client_dual_cancel', '', dual_id)
    return out


# ── 导入账号 ────────────────────────────────────────────────
@router.post('/accounts/import')
async def import_account(body: dict = Body(...),
                         device: dict = Depends(require_client)) -> dict:
    """把客户端采集到的凭据导入号池。

    与面板的 `/api/platforms/{name}/accounts/import` 走同一个
    `adapter.import_account`，只是鉴权换成设备令牌。**不做批量**：登录器一次
    只处理一台设备上的一次登录，批量导入仍然该回面板。

    形状与面板那条**保持一致**：凭据既可以放在 `account` 里，也可以直接摊在
    顶层（面板那边是后者）。两套形状各写一份适配，客户端就得挑一个记着，
    挑错了只会得到「没读到凭据」。
    """
    payload = _body(body)
    name = str(payload.get('platform') or '').strip()
    adapter = _adapter(name)
    account = payload.get('account')
    if not isinstance(account, dict):
        account = {k: v for k, v in payload.items() if k != 'platform'}
    if not account:
        raise HTTPException(status_code=400, detail='缺少 account 对象')
    try:
        imported = await asyncio.to_thread(adapter.import_account, account)
    except PlatformError as exc:
        raise _fail(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    security.audit(device, 'login_client_import', name,
                   str(imported.get('uid') or '') if isinstance(imported, dict) else '')
    return {'platform': name, 'imported': imported}


def _local_accounts(result: object) -> tuple[list[dict], list[dict]]:
    """`import_local_bundle` 的两种返回形状 → `(账号列表, 失败列表)`。

    单账号（DevEco）直接返回脱敏账号；多账号（一台机器上可能同时登录了
    双区 / 多个用户 / 多个 profile）返回 `{imported: [...], failed: [...]}`，
    与 `import_from_desktop` 同形。列表形式也接受，省得每个适配器再包一层。
    """
    if isinstance(result, list):
        return [item for item in result if isinstance(item, dict)], []
    if not isinstance(result, dict):
        return [], []
    if isinstance(result.get('imported'), list):
        return ([item for item in result['imported'] if isinstance(item, dict)],
                [item for item in (result.get('failed') or ())
                 if isinstance(item, dict)])
    return [result], []


@router.post('/accounts/import-local')
async def import_local(body: dict = Body(...),
                       device: dict = Depends(require_client)) -> dict:
    """把客户端从**用户本机**读到的凭据文件交上来导入。

    与 `/accounts/import` 分开是因为形状完全不同：这里传的是「文件名的
    base64 内容」，解密与字段提取都在适配器里（`import_local_bundle`）。
    客户端因此不需要理解任何加密格式——manifest 的 `local_import` 只告诉它
    「读哪几个文件」。

    响应里的 `imported` 永远是**一个**脱敏账号（客户端只显示它的名字），
    `imported_count` / `failed_count` 给出这次一共导入了几个——Trae 双区、
    Loomy 多个用户、DuMate 历史 profile 都可能在一次上传里带出多个账号。
    """
    payload = _body(body)
    name = str(payload.get('platform') or '').strip()
    adapter = _adapter(name)
    importer = getattr(adapter, 'import_local_bundle', None)
    if importer is None:
        raise HTTPException(status_code=400,
                            detail=f'{adapter.label} 不支持从本机文件导入')
    files = payload.get('files')
    try:
        result = await asyncio.to_thread(importer, files)
    except PlatformError as exc:
        raise _fail(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    imported, failed = _local_accounts(result)
    if not imported:
        detail = '没有找到可导入的账号'
        if failed:
            detail = str(failed[0].get('error') or detail)
        raise HTTPException(status_code=400, detail=detail)
    security.audit(device, 'login_client_import_local', name,
                   str(imported[0].get('uid') or ''))
    return {'platform': name, 'imported': imported[0],
            'imported_count': len(imported),
            'failed_count': len(failed)}