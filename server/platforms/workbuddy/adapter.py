"""WorkBuddy 作为「模型组合」成员的适配器。

## 它为什么存在

组合的成员必须是"平台适配器"（`combo.adapter` 只认 `registry.get(name)`）。
而 WorkBuddy 在网关里从来不是适配器：它走的是 `_chat` 里的直连反代分支，账号
选择、冷却、粘性会话、账号权重全在随包的 `workbuddy2api` 进程里。于是"能不能
把 WorkBuddy 当成员"就变成"能不能给它补一个适配器"。

能，但**不能**让这个适配器自己猜上游：那样会绕开密钥的分组绑定（一个绑了 A 组
的密钥，请求跑到全池，隔离静默失效）。所以它复用网关已经解析好的请求上下文
（`ChatContext`：key / ip / ua / 原始路径），并且**复用同一条传输实现**
（`services/wbforward`）——与直连 WorkBuddy 的字节级行为保持一致。

## 三条"故意不做"

  · `ui_visible = False`：没有自己的账号页。账号仍由上游池管理。
  · `routable = False`：模型名前缀不生效。否则会凭空多出一个
    `workbuddy/<model>` 入口，与直连语义重复，且绕开上面那条上下文。
  · **不记账、不鉴权**：记账由网关 `_platform_chat` 做一次（用成员真名），
    鉴权（密钥 / IP / 版本 / 白名单 / 限流）由 `_authorize` 做一次。成员调用
    若把这两步再走一遍，就会"一次请求两条日志、配额双倍消耗"。
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from pathlib import Path

from ... import db, upstreamsvc
from ...services import credits as creditsvc
from ...services import modelcatalog, reload, tencent, wbforward
from ...services.realm import resolve_realm
from ..base import (ChatContext, PlatformAdapter, PlatformChat, PlatformError)

logger = logging.getLogger('workbuddy.platform.workbuddy')

# 兼容上游的两条对话路径（v1 / v2）：成员请求沿用客户端打的那一条。
_DEFAULT_PATH = '/v1/chat/completions'


# ── 登录会话的事件循环 ──────────────────────────────────────
#
# 登录器的 `login/start` 是 async 路由（适配器被同步调用时就在 uvicorn 的
# 循环里），而 `login/poll` / `accounts/import` 是同步路由（FastAPI 丢线程池，
# 没有运行中的循环）。轮询 / 导入成功后要「让上游收录新账号」，那一步
# （`reload.request_reload_or_restart`）必须在有循环的线程里调度——所以把
# start 时看到的循环按 state 记下来，poll 成功时回投过去。
_state_loops: dict[str, object] = {}
_main_loop: object | None = None


def _capture_loop() -> object | None:
    """记下当前线程的运行中循环（没有就返回 None）。"""
    global _main_loop
    try:
        _main_loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    return _main_loop


def _run_sync(coro):
    """在同步调用里跑协程（当前线程可能已有事件循环）。

    与 accio / doubao 的同名辅助同口径：`login/start` 由 async 路由**直接**
    调用（当前线程里有正在跑的事件循环），`asyncio.run` 会报错；回环 / 线程池
    里则没有循环。两种都要能用，所以有循环时换到工作线程。
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    box: dict[str, object] = {}

    def runner() -> None:
        try:
            box['value'] = asyncio.run(coro)
        except BaseException as exc:  # noqa: BLE001 —— 原样回抛给调用方
            box['error'] = exc

    thread = threading.Thread(target=runner, name='workbuddy-login', daemon=True)
    thread.start()
    thread.join()
    if 'error' in box:
        raise box['error']
    return box.get('value')


def _request_reload(uid: str, loop: object | None = None) -> None:
    """让上游加载新落盘的账号（best effort）。

    回投到 `login/start` 记下的循环；拿不到循环时直接调用
    （`request_reload_or_restart` 会返回 False）——新版上游会在约 5 秒内自己
    热加载 auths 目录，账号不会因此丢失，只是收录慢一点。
    """
    uid = str(uid or '').strip()
    if not uid:
        return
    candidates = (loop, _main_loop)
    for candidate in candidates:
        if candidate is None:
            continue
        if getattr(candidate, 'is_closed', lambda: True)():
            continue
        try:
            candidate.call_soon_threadsafe(reload.request_reload_or_restart, uid)
            return
        except RuntimeError:
            continue
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    reload.request_reload_or_restart(uid)


def _session_view(login_id: str, status: str, message: str,
                  account: dict | None = None) -> dict:
    """登录会话视图（客户端只认 `status` / `message` / `account` / `qr`）。"""
    return {
        'login_id': str(login_id or ''),
        'status': status,
        'message': message,
        # 授权页自己带二维码：客户端见到空 qr + 非空 url 会直接打开浏览器。
        'qr': '',
        'url': '',
        'account': account,
    }


def _uploaded_account(raw: object) -> dict:
    """把粘贴进来的账号 JSON 归一成 `write_auth_file` 的入参。

    与面板 `routers/accounts._uploaded_account` 同口径（那一份服务面板的导入 /
    导出包）。登录器「贴账号 JSON」的嵌套（`{account:{...}, auth:{...}}`）与
    扁平形状都走这里，避免两处口径分叉。`auth` / `account` / 顶层按该顺序取
    值，空串视为缺失。
    """
    if not isinstance(raw, dict):
        raise ValueError('账号条目必须是对象')
    account = raw.get('account') if isinstance(raw.get('account'), dict) else raw
    auth = raw.get('auth') if isinstance(raw.get('auth'), dict) else raw

    def value(*keys: str) -> object:
        for source in (auth, account, raw):
            for key in keys:
                if source.get(key) not in (None, ''):
                    return source[key]
        return ''

    uid = str(value('uid', 'user_id')).strip()
    access_token = str(value('accessToken', 'access_token')).strip()
    if not uid:
        raise ValueError('缺少 uid')
    if not access_token:
        raise ValueError('缺少 accessToken')

    absolute_expiry = value('expiresAt', 'expires_at')
    duration_expiry = value('expiresIn', 'expires_in')
    try:
        if absolute_expiry not in (None, ''):
            absolute_seconds = int(absolute_expiry)
        else:
            absolute_seconds = None
        if absolute_seconds is None and duration_expiry in (None, ''):
            # 没有到期时间不等于已过期：0 = 未知，交给续期 / 探活去判。
            expires_at = 0
        elif absolute_seconds is None:
            # expiresIn 是**时长**（秒），expiresAt 是 epoch。
            expires_at = int(time.time()) + int(duration_expiry)
        else:
            # 官方 CLI / 桌面端的凭据是毫秒；导入是它们进系统的入口，先归一。
            expires_at = tencent._normalise_expires_at(absolute_seconds)
    except (TypeError, ValueError) as exc:
        raise ValueError('expiresAt 必须是数字') from exc
    if (absolute_seconds is not None and absolute_seconds < 0) or expires_at < 0:
        raise ValueError('expiresAt 必须是非负数字')

    result = {
        'uid': uid,
        'access_token': access_token,
        'refresh_token': str(value('refreshToken', 'refresh_token') or ''),
        'expires_at': expires_at,
        'domain': str(value('domain') or ''),
        'realm': str(value('realm') or ''),
        'enterprise_id': str(value('enterpriseId', 'enterprise_id') or ''),
        'nickname': str(value('nickname', 'name') or ''),
        'device_token': str(raw.get('device_token') or ''),
        'proxy': str(value('proxy') or ''),
    }
    # 账号级「不参与定时任务」：有键才透传；缺省交给 write_auth_file 沿用旧值。
    if 'skip_tasks' in raw:
        result['skip_tasks'] = raw.get('skip_tasks') is True
    return result


def _retry_after(headers: dict[str, str]) -> int | None:
    """上游 429 的 `Retry-After` → 秒数；取不到 / 非法返回 None。

    组合的成员冷却优先采用这个值。不带的话，上游要求「10 分钟后再来」会被
    组合按默认 30 秒处理，冷却一过又去撞同一个限流账号。
    """
    raw = headers.get('Retry-After') or headers.get('retry-after') or ''
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


class WorkBuddyMemberAdapter(PlatformAdapter):
    name = 'workbuddy'
    label = 'WorkBuddy'
    supports_checkin = False
    # 只在组合编辑页出现（见 `combo_member`），不进平台下拉。
    ui_visible = False
    combo_member = True
    routable = False
    # 账号权重由上游池按 `auth.weight` 调度：成员权重只决定组合内选到它的概率。
    pool_weight = True

    # ── 本地登录器能力 ─────────────────────────────────────
    # 面板里没有账号页（`ui_visible=False`），但本地登录器要能发起扫码登录 /
    # 粘贴导入账号 / 从本机桌面端登录文件导入（账号仍落在上游 workbuddy2api
    # 的 auths 目录里）。
    login_client_visible = True
    supports_web_login = True
    # 登录器据此显示「导入凭据」：粘一整份账号 JSON（uid + accessToken + …）。
    supports_key_import = True
    homepage = 'https://www.codebuddy.cn'
    homepage_intl = 'https://www.workbuddy.ai'

    def record_name(self, bare_model: str) -> str:
        """记账用**裸模型名**（`glm-5.2` / `global:gpt-5.6-sol`）。

        WorkBuddy 在上游侧的模型名就是裸名，没有 `workbuddy/` 前缀。加上前缀会让
        `_record` 的 `platform` 列与 `realm` 判定都错位：前者会去找一个不存在的
        平台（落在空串上是对的），后者会按「非 global: 就是 cn」把国际版成员记成
        国内版——统计里那一栏从此是错的，而且很难看出来。
        """
        return str(bare_model or '').strip()

    # ── 账号：由上游池管理，不在本端 ──────────────────────
    def _pool_only(self) -> PlatformError:
        return PlatformError(
            'WorkBuddy 的账号在它自己的账号池里（上游 workbuddy2api），'
            '请到 WorkBuddy 模式下的「账号」页管理',
            status=400, code='workbuddy_pool')

    def list_accounts(self) -> list[dict]:
        return []

    # ── 本地登录器：扫码登录 / 粘贴导入 ────────────────────
    #
    # 面板侧的 WorkBuddy 登录走 `routers/accounts.py` 的 `/auth/start`（直连
    # `tencent`，带签到 / trial / 地区注册等副作用）。登录器只做**最小闭环**：
    # 打开授权页 → 轮询 state → 把拿到的 token 落进上游 auths 目录 → 触发热
    # 加载。签到 / trial 由上游自己的定时任务负责，登录器不重复做。

    def login_start(self, *, realm: str | None = None,
                    mode: str | None = None) -> dict:
        """发起扫码登录，返回 `{login_id, url, qr, expires_in, realm}`。

        `mode` 只是路由统一签名的一部分：WorkBuddy 只有「打开授权页扫码 / 手机
        号」这一种，传什么都按它处理。`qr` 留空——授权页自己带二维码，客户端
        见到空 `qr` + 非空 `url` 会直接打开默认浏览器（`ApplyStarted`）。
        """
        region = 'global' if str(realm or '').strip().lower() == 'global' else 'cn'
        loop = _capture_loop()
        try:
            started = _run_sync(tencent.start_login(region))
        except RuntimeError as exc:
            # tencent 把网络层失败翻成了可执行的中文提示；统一成 PlatformError，
            # 路由才会回 502（而不是 500 的英文 Internal Server Error）。
            raise PlatformError(str(exc), status=502, code='login_network') from exc
        state = str(started.get('state') or '')
        if not state:
            raise PlatformError('没有拿到 WorkBuddy 授权会话，请重试',
                                status=502, code='login_failed')
        if loop is not None:
            # 惰性清理：被放弃的会话（用户关掉客户端，再没人来 poll）不会自己
            # 出队。tencent 那边同样按 state 留到被 poll / 超时，所以这里用它的
            # 登记表当权威——它不认识的 state 我们也不必再记循环。
            for stale in [s for s in _state_loops if not tencent.is_pending(s)]:
                _state_loops.pop(stale, None)
            _state_loops[state] = loop
        return {
            'login_id': state,
            'status': 'pending',
            'message': '请用 WorkBuddy 手机客户端扫码，或在授权页完成登录',
            'qr': '',
            'url': str(started.get('authUrl') or ''),
            'realm': str(started.get('realm') or region),
            'expires_in': int(tencent.STATE_TTL),
            'account': None,
        }

    def login_poll(self, login_id: str) -> dict:
        state = str(login_id or '').strip()
        if not state:
            return _session_view('', 'expired', '二维码已失效，请重新开始')
        try:
            result = _run_sync(tencent.poll_login(state))
        except RuntimeError as exc:
            raise PlatformError(str(exc), status=502, code='login_network') from exc
        status = str(result.get('status') or '')
        if status == 'ready':
            return self._finish_login(state, result)
        if status == 'waiting':
            return _session_view(state, 'pending', '等待扫码授权…')
        if status == 'realm_mismatch':
            return _session_view(
                state, 'error', '登录版本与发起时不一致，请重新开始')
        # expired / invalid / 其它：state 不存在（进程重启 / 已用过 / 超时）。
        _state_loops.pop(state, None)
        if status == 'expired':
            return _session_view(state, 'expired', '二维码已失效，请重新开始')
        return _session_view(state, 'expired', '登录会话不存在或已过期，请重新开始')

    def login_cancel(self, login_id: str) -> bool:
        state = str(login_id or '').strip()
        if not state:
            return False
        _state_loops.pop(state, None)
        existed = tencent.is_pending(state)
        tencent.drop_state(state)
        return existed

    def _finish_login(self, state: str, result: dict) -> dict:
        """把 ready 的 token 落盘、记账、触发热加载。写盘失败**不丢** state。

        不丢 state 的理由与面板 `_save_and_finish` 一致（issue #26）：落盘失败
        多半是目录权限，用户修好后重试同一张码应当能成功，而不是被引导去重新
        扫码——腾讯侧其实已经授权成功了。
        """
        uid = str(result.get('uid') or '').strip()
        if not uid:
            raise PlatformError('登录成功但没有拿到账号标识，请重试',
                                status=502, code='login_no_uid')
        account = {
            'uid': uid,
            'access_token': str(result.get('access_token') or ''),
            'refresh_token': str(result.get('refresh_token') or ''),
            'expires_at': int(result.get('expires_at') or 0),
            'domain': str(result.get('domain') or ''),
            'realm': str(result.get('realm') or 'cn'),
            'enterprise_id': str(result.get('enterprise_id') or ''),
            'nickname': str(result.get('nickname') or ''),
            'proxy': str(result.get('proxy') or ''),
        }
        auth_dir = Path(upstreamsvc.default_upstream()['auth_dir'])
        try:
            filename, existed = tencent.write_auth_file(account, auth_dir)
        except OSError as exc:
            raise PlatformError(
                f'账号已授权成功，但写入账号文件失败：{exc}',
                status=500, code='login_write_failed') from exc
        except ValueError as exc:
            raise PlatformError(
                f'账号已授权成功，但返回的账号标识形态异常，已拒绝写入：{exc}',
                status=500, code='login_write_failed') from exc

        if not existed:
            try:
                db.record_account_added(uid, auth_dir)
            except Exception:  # noqa: BLE001 —— 记账失败不影响登录成功
                logger.debug('record_account_added failed for %s', uid, exc_info=True)
        try:
            creditsvc.clear_session_dead(uid)
        except Exception:  # noqa: BLE001
            logger.debug('clear_session_dead failed for %s', uid, exc_info=True)

        loop = _state_loops.pop(state, None)
        tencent.drop_state(state)
        _request_reload(uid, loop)
        return _session_view(
            state, 'success', '登录成功',
            account={
                'platform': self.name,
                'uid': uid,
                'label': account['nickname'] or uid,
                'nickname': account['nickname'],
                'realm': resolve_realm(account['realm'], account['domain']),
                'enterprise_id': account['enterprise_id'],
                'file': filename,
                'updated': existed,
            })

    def import_account(self, payload: dict) -> dict:
        """粘贴账号 JSON 导入（嵌套 `{account, auth}` 或扁平形状都认）。

        落盘格式与扫码登录完全一致（`tencent.write_auth_file`），导入的号能被
        上游池直接加载。字段归一化沿用面板 `accounts._uploaded_account` 的口径
        （毫秒 expiresAt、expiresIn 时长、缺 uid / accessToken 报错）。返回脱敏
        账号（只含 uid / label 等，不含明文 token）。
        """
        account = _uploaded_account(payload)
        auth_dir = Path(upstreamsvc.default_upstream()['auth_dir'])
        try:
            filename, existed = tencent.write_auth_file(account, auth_dir)
        except OSError as exc:
            raise PlatformError(f'写入账号文件失败：{exc}', status=500,
                                code='login_write_failed') from exc
        except ValueError as exc:
            raise PlatformError(f'账号标识或凭据形态异常：{exc}', status=400,
                                code='invalid_account') from exc

        if not existed:
            try:
                db.record_account_added(account['uid'], auth_dir)
            except Exception:  # noqa: BLE001
                logger.debug('record_account_added failed for %s',
                             account['uid'], exc_info=True)
        try:
            creditsvc.clear_session_dead(account['uid'])
        except Exception:  # noqa: BLE001
            logger.debug('clear_session_dead failed for %s',
                         account['uid'], exc_info=True)
        _request_reload(account['uid'])
        return {
            'platform': self.name,
            'uid': account['uid'],
            'label': account['nickname'] or account['uid'],
            'nickname': account['nickname'],
            'realm': resolve_realm(account['realm'], account['domain']),
            'enterprise_id': account['enterprise_id'],
            'file': filename,
            'updated': existed,
        }

    # ── 从本机导入（桌面端登录文件）────────────────────────
    @staticmethod
    def local_import_spec() -> dict:
        """登录器「从本机导入」清单：读桌面端登录文件 + 跑官方客户端取字段密钥。

        客户端装在用户电脑上，服务端读不到那些文件；登录器按这里的路径把
        `workbuddy-desktop*.info` 原样读成 base64，并按 `exe_key` 在本机运行
        已安装的 WorkBuddy 客户端（Electron 的 node 模式）把密钥载荷发上来。
        真正的解密、挑新文件与落盘都在 `desktop` / `import_local_bundle` 里。
        """
        from . import desktop  # noqa: PLC0415 —— 只有本机导入路径用得到
        return desktop.local_import_spec()

    def import_local_bundle(self, files: object) -> dict:
        """登录器「从本机导入」：解析桌面端 `workbuddy-desktop*.info`。

        桌面端把 token 存成 `$wbEncrypted` 字段信封，字段密钥由官方客户端
        二进制提供（登录器只负责把它发上来）。这里解出当前登录账号后走
        `import_account` 落盘到上游 `auths/`，与扫码登录同一条闭环。
        """
        from . import desktop  # noqa: PLC0415

        accounts, failed = desktop.read_bundle(files)
        imported: list[dict] = []
        for account in accounts:
            try:
                imported.append(self.import_account(account))
            except (PlatformError, ValueError) as exc:
                failed.append({
                    'uid': str(account.get('uid') or ''),
                    'error': getattr(exc, 'message', str(exc)),
                })
        return {'platform': self.name, 'imported': imported, 'failed': failed}

    def delete_account(self, account_id: str) -> bool:
        raise self._pool_only()

    async def refresh_account(self, account_id: str, *, force: bool = False) -> dict:
        raise self._pool_only()

    async def checkin(self, account_id: str) -> dict:
        raise self._pool_only()

    async def usage(self, account_id: str) -> dict:
        raise self._pool_only()

    async def credits(self, account_id: str) -> dict:
        raise self._pool_only()

    def set_account_options(self, account_id: str, *, weight=None) -> dict:
        raise self._pool_only()

    # ── 模型：给组合编辑页挑成员用 ────────────────────────
    async def list_models(self, *, refresh: bool = False) -> list[dict]:
        """WorkBuddy 的模型清单，**按版本限定**。

        为什么成员模型要带 `global:` 前缀：上游按模型名前缀选账号池
        （`db.realm_of_model`）。国际版的裸名（`gpt-5.6-sol`）如果原样发给上游，
        会被当成国内版模型去查，结果是 11102「模型不存在」——而不是报"版本不对"，
        排查时几乎看不出来。所以这里把国际版条目补成 `global:<name>`。

        清单来自 `modelcatalog`（5 分钟缓存、含腾讯接口的显示名）。缓存为空时它
        会去拉一次，与 Trae 的 `list_models` 同样是"打开编辑页时取一份"。
        """
        out: list[dict] = []
        seen: set[str] = set()
        # 两个版本的目录互不依赖，并发拉取：WorkBuddy 的缓存为空时每个版本
        # 都要去问腾讯接口，串行等于把两边等待时间相加，打开组合编辑页会明显变慢。
        realms = ('cn', 'global')
        payloads = await asyncio.gather(
            *(modelcatalog.catalog(realm, force=refresh) for realm in realms),
            return_exceptions=True,
        )
        for realm, payload in zip(realms, payloads):
            if isinstance(payload, BaseException) or not isinstance(payload, dict):
                continue  # 单版本取不到不影响另一版本
            for item in payload.get('models') or []:
                bare = str(item.get('id') or '').strip()
                if not bare:
                    continue
                name = bare if realm == 'cn' or bare.lower().startswith('global:') \
                    else f'global:{bare}'
                if name in seen:
                    continue
                seen.add(name)
                out.append({
                    # `id` 只是这份清单里的唯一键；**不能**当成可调用模型名
                    # （`routable=False`，`workbuddy/` 前缀不参与路由）。
                    'id': f'{self.model_prefix}{name}',
                    'object': 'model',
                    'created': 0,
                    'owned_by': self.name,
                    'name': str(item.get('name') or bare),
                    'platform': self.name,
                    'realm': realm,
                    'model_name': name,
                    'context_window': int(item.get('context_length') or 0),
                    'max_tokens': int(item.get('max_output_tokens') or 0),
                    'supports_reasoning': bool(item.get('supports_reasoning')),
                    'modalities': {'input': ['text']},
                })
        return out

    # ── 网关 ────────────────────────────────────────────────
    async def chat(self, model: str, body: dict,
                   ctx: ChatContext | None = None) -> PlatformChat:
        """按**调用方的**密钥与来源反代一次 WorkBuddy 请求。

        `model` 是成员里写的模型名（`glm-5.2` / `global:gpt-5.6-sol`），已经由
        组合适配器剥掉平台名。它会覆盖 body 里的 `model`——那里是外层的组合名
        （`combo/fast`），上游不认识。

        上游 4xx/5xx **不在这里抛异常**：直连路径本来就是原样透传错误体，成员
        调用要保持同一种形状（状态码 / `gateway_hint` / `Retry-After` 都不能
        在适配器里被重新拼掉）。组合层会把 `status >= 400` 当成成员失败并切换
        （见 `combo/adapter._outcome_failure`）——这不是「错误当成功」，而是
        「错误按原样交给组合判定」。
        """
        if ctx is None:
            # 只该由组合调用；直接调用没有 key/ip，无法确定分组与粘性会话。
            raise PlatformError(
                'WorkBuddy 只能作为「模型组合」的成员被调用（缺少请求上下文）',
                status=400, code='workbuddy_member_only')
        if not str(model or '').strip():
            raise PlatformError('组合成员没有指定 WorkBuddy 模型', status=400,
                                code='invalid_request')

        # 按**这把密钥**解析上游：绑定分组优先，未绑定才走默认。
        # 不在这里回落到默认上游——那会让分组隔离静默失效（见 upstreamsvc）。
        try:
            upstream = upstreamsvc.resolve_for_key(ctx.key)
        except upstreamsvc.UpstreamUnavailable as exc:
            raise PlatformError(str(exc), status=503, code='upstream_unavailable') from exc

        payload = self.chat_body(model, body)
        stream = bool(payload.get('stream'))
        try:
            outcome = await wbforward.forward(
                upstream=upstream,
                upstream_path=ctx.upstream_path or _DEFAULT_PATH,
                body=payload,
                stream=stream,
            )
        except Exception as exc:  # noqa: BLE001
            # 文案与直连路径同源（`upstream_hint` 说明这一跳打的是谁、会不会走代理），
            # 否则同一次故障在两条路径上给出两种说法。
            raise PlatformError(
                f'上游不可用: {exc}{wbforward.upstream_hint(upstream)}',
                status=502, code='upstream_unavailable') from exc

        chat = PlatformChat(
            status=outcome.status,
            payload=outcome.payload,
            content_type=outcome.content_type,
            usage=outcome.usage,
            model=str(model).strip(),
            error=outcome.error_text,
            retry_after=_retry_after(outcome.headers),
        )
        if outcome.stream is None:
            return chat

        async def relay():
            """原样透传上游字节，并在收尾时把遥测交回给 `chat`。

            `first_token_ms` 只在上面的转发层里才知道（它扫的是上游帧），而网关
            记账发生在**流结束之后**——所以这里用一层 wrapper 把结束时刻的值同步
            到 `chat` 上，而不是在构造时就拍一个 None 下去（那会让首字延迟永远为空）。
            """
            try:
                async for chunk in outcome.stream:
                    yield chunk
            finally:
                chat.first_token_ms = outcome.first_token_ms
                chat.error = outcome.error_text

        chat.raw_stream = relay()
        return chat


adapter = WorkBuddyMemberAdapter()
