"""豆包（www.doubao.com）平台适配器。

与 Loomy / DuMate / Discovery 同构：本文件只负责**策略**，协议在 `client.py`
与 `chat.py`。

  · 选号（权重 SWRR + LRU + 会话粘性）与单账号并发闸门；
  · Cookie 探活（借额度接口，见 `client.probe`）；
  · 模型目录（**内置快照**：豆包没有公开的模型列表接口）；
  · 流式（OpenAI chunk）/ 非流式两条出口的最后一步。

豆包是**单区域**平台（`realm_aware=False`），账号与模型统一 `realm='cn'`。

## 与参考实现的取舍

参考实现（`yyydsz/doubao2api`）维护「会话 id 复用」：`SSE_ACK` 里的
`conversation_id` 会被记下来，下一轮带回去让上游接着同一段对话。这里同样
复用（`conversations.ConversationCache`），但比参考实现多了两道保护：

  · 会话按「账号 + 会话键」绑定：换号时绝不带旧 id，改为新建会话并重发
    压平后的历史（上游会话属于创建它的账号）；
  · 续写前校验历史指纹：只有客户端重发的「最后一条 user 之前」与上一轮结束
    时记录的一致才复用。客户端编辑 / 删除历史、或碰巧同首条 user 的另一段
    对话会指纹对不上，此时丢弃旧会话、按新会话重发完整历史，避免串上下文。

复用时会话里只发**最后一条 user 的文本**（不再压平历史），所以不会出现
「客户端重发全文 + 上游已有历史」的上下文翻倍。上游会话过期 / 被删后带旧 id
可能失败：502 时自动去掉旧 id、用压平历史 + 紧凑预算重试一次；任何流内错误
也不会把半截会话留给下一轮（`take()` 取出即删除，成功后才回写）。

可通过平台设置 `conversation_reuse` 关闭（关闭即回到每轮新建会话的旧行为）。

## 上游不返回 usage

豆包 SSE 里没有 token 计数。`chat.StreamTranslator` 按「字符 ÷ 1.7」估算，
统计页上的数字是**估算值**，不是上游账单。这一点在 `constants.CHARS_PER_TOKEN`
与模块注释里都写明，避免有人拿它对账。
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import Any, AsyncIterator, Callable

from ...services import credits as creditsvc
from ...services.session_affinity import SessionAffinity, affinity_key
from .. import settings as runtime_settings
from ..base import ChatContext, PlatformAdapter, PlatformChat, PlatformError
from ..creditcooling import is_quota_failure, quota_cooling_reason
from ..limiter import AccountLimiter
from . import catalog, chat as chatproto, client, constants as C, store
from .conversations import ConversationCache

logger = logging.getLogger('workbuddy.platforms.doubao')

# 额度耗尽 / Cookie 失效的冷却口径：
#   · 401 是 Cookie 失效，冻了也不会自己好——只换号，不冷却；
#   · 402 没有对应上游码，豆包用 429 + 文案表达「额度用完」，这里沿用
#     Discovery 的口径冻 1 小时：额度不会在几十秒内回来。
QUOTA_COOLDOWN_SECONDS = 3600


# ── 小工具 ──────────────────────────────────────────────────
def _pick(raw: dict, *keys: str) -> str:
    for key in keys:
        value = raw.get(key)
        if value not in (None, ''):
            return str(value).strip()
    return ''


def _run_sync(coro):
    """在同步函数里跑一个协程（本机导入由路由放进工作线程调用）。"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    box: dict[str, Any] = {}

    def runner() -> None:
        try:
            box['value'] = asyncio.run(coro)
        except BaseException as exc:  # noqa: BLE001 —— 原样带回调用方
            box['error'] = exc

    thread = threading.Thread(target=runner, name='doubao-import', daemon=True)
    thread.start()
    thread.join()
    if 'error' in box:
        raise box['error']
    return box.get('value')


def _verify_local_entry(entry: dict) -> tuple[dict | None, str]:
    """联网确认一份本机 Cookie 候选，并回填资料 / 真实会话归属。

    新版客户端会在多个 profile 里留下不同时期的登录态（`Default` 的旧会话
    可能早已失效，有效的是 `aha/users/.../profile_explorer`）。离线只能按
    「有没有 sessionid」筛选，挑不出哪份还能用；这里用 Passport 资料接口
    确认，失效候选直接丢弃，有效候选顺手带上 `app_id` / 昵称 / 邮箱。

    上游暂时不可达（`unknown`）时保留候选，避免断网时把本机凭据误杀。
    """
    cookie = str(entry.get('cookie') or '')
    if not cookie:
        return None, '缺少 Cookie'
    account = {'cookie': cookie,
               'localAppId': entry.get('localAppId') or C.DEFAULT_LOCAL_APP_ID}
    try:
        info = _run_sync(client.account_info(account, timeout=C.QUOTA_TIMEOUT))
    except Exception:  # noqa: BLE001 —— 校验失败退回探活 / 保留
        info = {'state': 'unknown', 'message': ''}
    state = str(info.get('state') or '')
    if state == 'ok':
        out = dict(entry)
        detected = str(info.get('app_id') or '').strip()
        if detected:
            out['localAppId'] = detected
        nickname = str(info.get('name') or '').strip()
        if nickname:
            out['nickname'] = nickname
        email = str(info.get('email') or '').strip()
        if email:
            out['email'] = email
        out['_passport_uid'] = str(info.get('uid') or '').strip()
        return out, ''
    if state == 'invalid':
        return None, str(info.get('message') or 'Cookie 已失效')
    try:
        probe = _run_sync(client.probe(account, timeout=C.QUOTA_TIMEOUT))
    except Exception:  # noqa: BLE001
        probe = {'state': 'unknown', 'message': ''}
    probe_state = str(probe.get('state') or '')
    if probe_state == 'invalid':
        return None, str(probe.get('message') or 'Cookie 已失效')
    return dict(entry), ''


def _num(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _account_weight(account: dict) -> float:
    value = _num(account.get('weight'))
    if value is None or value <= 0:
        return 1.0
    return min(store.WEIGHT_MAX, max(store.WEIGHT_MIN, value))


def _noop() -> None:
    """未占位时的空释放动作。"""


def _lease_releaser(limiter: AccountLimiter, lease) -> Callable[[], None]:
    released = False

    def release() -> None:
        nonlocal released
        if released:
            return
        released = True
        limiter.release(lease)

    return release


def _prompt_chars(body: dict) -> int:
    """请求体里最终发给上游的提示文本长度（用于估算 prompt tokens）。"""
    try:
        blocks = body['messages'][0]['content_block']
        text = blocks[0]['content']['text_block']['text']
    except (KeyError, IndexError, TypeError):
        return 0
    return len(text) if isinstance(text, str) else 0


def _request_tools(body: dict) -> list[dict]:
    """客户端声明的 tools（兼容旧式 functions / Responses / Anthropic 平铺形态）。"""
    if not isinstance(body, dict):
        return []
    raw = body.get('tools')
    if not isinstance(raw, list) or not raw:
        raw = body.get('functions')
    return [item for item in raw if isinstance(item, dict)] \
        if isinstance(raw, list) else []


def _request_max_tokens(body: dict) -> int:
    """取客户端声明的输出预算（OpenAI 新旧字段 / Responses 字段）。"""
    if not isinstance(body, dict):
        return 0
    for key in ('max_tokens', 'max_completion_tokens', 'max_output_tokens'):
        value = _num(body.get(key))
        if value is not None and value > 0:
            return int(value)
    return 0


class DoubaoAdapter(PlatformAdapter):
    name = 'doubao'
    label = '豆包（Doubao）'
    # 每日签到（`POST /alice/ug/campaign/landing/checkin`）。
    supports_checkin = True
    # 网页登录：打开 www.doubao.com 登录 → 粘贴 / 由登录器读整段 Cookie。
    # 没有扫码 / 短信（字节 Passport 要三层签名），但也不是「只能自己抓包」：
    # 见 `platforms/doubao/login.py` 的说明。
    supports_web_login = True
    # 凭证就是已登录 www.doubao.com 的整段网页 Cookie，面板允许直接粘贴。
    supports_cookie_import = True
    # 从本机桌面客户端（DoubaoWork）只读导入 Cookie：见 `desktop.py`。
    supports_desktop_import = True
    # 单区域平台。
    realm_aware = False
    homepage = 'https://www.doubao.com'

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}
        self._last_used: dict[str, float] = {}
        # uid -> (过期时刻, 探活结果)：探活结果只缓存在内存，落盘的是摘要。
        self._probes: dict[str, tuple[float, dict]] = {}
        # uid -> (过期时刻, credits 结果)
        self._credits: dict[str, tuple[float, dict]] = {}
        self._limiter = AccountLimiter(self.name)
        self._swrr: dict[str, float] = {}
        self._affinity = SessionAffinity()
        self._conversations = ConversationCache()
        self._model_meta: dict[str, dict] = {}

    # ── 内部工具 ──────────────────────────────────────────
    def _require(self, account_id: object) -> dict:
        account = store.read_account(account_id)
        if not account:
            raise PlatformError('账号不存在', status=404, code='account_not_found')
        return account

    def _proxy_for(self, account: dict) -> str | None:
        from ... import config  # noqa: PLC0415 —— 与其它平台同一取法
        try:
            return config.resolve_account_proxy(account)
        except ValueError as exc:
            raise PlatformError(str(exc), status=503,
                                code='proxy_invalid') from exc

    @staticmethod
    def _cookie_of(account: dict) -> str:
        return str(account.get('cookie') or '').strip()

    # ── 账号 ──────────────────────────────────────────────
    def list_accounts(self) -> list[dict]:
        return [store.public_account(a) for a in store.list_accounts()]

    def export_accounts(self) -> list[dict]:
        """导出含明文 Cookie 的账号，仅供管理员导出接口调用。"""
        return store.list_accounts()

    def import_account(self, payload: dict) -> dict:
        """导入账号：粘贴网页 Cookie（可选设备字段）。

        接受 `{account: {...}}` 与扁平对象两种形状；`cookie` / `cookies` /
        `token` 都按 Cookie 处理。导入阶段**不联网**，探活在 `refresh_account`
        或第一次对话时发生——这也是「手工粘贴一份过期 Cookie」不该报错的原因。

        `source` 决定没传 `localAppId` 时的默认会话类型：

          · `web` —— 网页登录 / 浏览器读到的 Cookie，一定是网页会话
            （`aid=497858`，不能自动签到）。`platforms/doubao/login.py` 走这条，
            并且**优先**用 Passport 探到的真实 `app_id`；
          · 其它（`manual` / `desktop` / 未传）—— 按桌面会话，与老账号文件一致。

        注意「导入」与「识别」是两件事：`source` 只描述**这份 Cookie 从哪来**，
        真正的会话归属由 `app_id`（Passport 的 `data.app_id`）回答。两者冲突时
        以 `app_id` 为准（`login.py` 会把探到的值原样传进来）。
        """
        if not isinstance(payload, dict):
            raise PlatformError('账号必须是 JSON 对象', status=400,
                                code='invalid_account')
        raw = payload.get('account') if isinstance(payload.get('account'), dict) \
            else payload

        cookie = store.normalize_cookie(
            _pick(raw, 'cookie', 'cookies', 'token', 'session'))
        if not cookie:
            raise PlatformError('需要提供豆包网页 Cookie', status=400,
                                code='invalid_account')
        if not store.has_login(cookie):
            raise PlatformError(
                'Cookie 里没有登录态字段（需要 sessionid / sid_tt / session_tt '
                '之一），请从已登录的 www.doubao.com 复制完整 Cookie',
                status=400, code='invalid_account')

        try:
            uid = store.derive_uid(cookie, _pick(raw, 'uid'))
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account') from exc

        old = store.read_account(uid) or {}
        source = _pick(raw, 'source') or str(old.get('source') or 'manual')
        app_id = _pick(raw, 'localAppId', 'local_app_id', 'appId') \
            or str(old.get('localAppId') or '')
        if not app_id:
            app_id = C.WEB_LOCAL_APP_ID if source == store.WEB \
                else C.DEFAULT_LOCAL_APP_ID
        account = {
            **old,
            'uid': uid,
            'cookie': cookie,
            'deviceId': _pick(raw, 'deviceId', 'device_id', 'device')
            or str(old.get('deviceId') or ''),
            'webId': _pick(raw, 'webId', 'web_id')
            or str(old.get('webId') or ''),
            'localAppId': app_id,
            'name': _pick(raw, 'name') or str(old.get('name') or ''),
            'nickname': _pick(raw, 'nickname', 'displayName')
            or str(old.get('nickname') or ''),
            'email': _pick(raw, 'email') or str(old.get('email') or ''),
            'proxy': _pick(raw, 'proxy', 'egress') or str(old.get('proxy') or ''),
            'source': source,
            'lastRefreshError': '',
            'loginState': '正常',
        }
        self._probes.pop(uid, None)
        self._credits.pop(uid, None)
        return store.public_account(store.save_account(account))

    def delete_account(self, account_id: str) -> bool:
        uid = str(account_id or '')
        self._probes.pop(uid, None)
        self._credits.pop(uid, None)
        return store.delete_account(account_id)

    # ── 从本机客户端导入 ──────────────────────────────────
    def import_from_desktop(self, *, realm: str | None = None) -> dict:
        """从本机豆包桌面客户端（DoubaoWork）只读导入已登录的 Cookie。

        接口返回结构与手工导入一致。客户端没装 / 没登录 / 解密失败都只是
        返回空列表，由前端提示用户先在客户端里登录，而不是把整次导入报红。

        客户端**运行时独占** `Cookies` 库，这时读不到——`message` 会明确说
        「请先退出客户端」，与「没有登录」区分开（两者该做的动作不同）。

        桌面会话按 `localAppId=1044603` 落库（能自动签到）；真正的会话归属
        仍以 Passport 的 `app_id` 为准，`refresh_account` 会再核一次。
        """
        from . import desktop  # noqa: PLC0415 —— 只在此处加载 Windows 相关依赖

        entries, error = desktop.read_accounts()
        imported: list[dict] = []
        failed: list[dict] = []
        for entry in entries:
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
            # 读不了（锁住 / 权限）与「没有登录态」是两件事，面板文案不同。
            'message': error,
        }

    def import_local_bundle(self, files: object) -> dict:
        """登录器「从本机导入」：解用户电脑上传的 Cookie 库与 DPAPI 主密钥。

        与 `import_from_desktop` 的区别只在**文件从哪来**：那条路径读的是
        token-farm 所在机器，这里读的是用户电脑（经登录器上传）。登录器只做
        机器绑定的 DPAPI 解包，AES-GCM 与 Cookie 语义都在 `desktop.read_bundle`。

        上传的 `Cookies` 可能来自多个 profile（`Default` / `Profile *` /
        `aha/users/.../profile_*`），其中混有早已失效的旧会话。这里逐个联网
        确认，只导入有效候选；同一 Passport 用户出现在多个 profile 时保留
        Cookie 字段更全的一份。
        """
        from . import desktop  # noqa: PLC0415 —— 只在此处加载 Windows 相关依赖

        imported: list[dict] = []
        failed: list[dict] = []
        verified: dict[str, dict] = {}
        order: list[str] = []
        for entry in desktop.read_bundle(files):
            checked, error = _verify_local_entry(entry)
            if checked is None:
                failed.append({'error': error, 'code': 'login_expired'})
                continue
            passport_uid = str(checked.pop('_passport_uid', '') or '')
            key = passport_uid or str(checked.get('cookie') or '')
            previous = verified.get(key)
            if previous is None:
                verified[key] = checked
                order.append(key)
            elif len(str(checked.get('cookie') or '')) \
                    > len(str(previous.get('cookie') or '')):
                verified[key] = checked
        for key in order:
            try:
                imported.append(self.import_account(verified[key]))
            except PlatformError as exc:
                failed.append({'error': exc.message, 'code': exc.code})
            except ValueError as exc:
                failed.append({'error': str(exc), 'code': 'invalid_account'})
        return {'platform': self.name, 'imported': imported, 'failed': failed}

    @staticmethod
    def local_import_spec() -> dict:
        """manifest 里「从本机读哪些文件」的清单（客户端读、服务端解）。

        豆包桌面端（DoubaoWork）的 Cookie 库是 Chromium 的 DPAPI + AES-256-GCM：
        DPAPI 只能在用户那台机器上解，所以清单里除了 `Cookies` 还带上
        `Local State`，并要求登录器把里面的 `os_crypt.encrypted_key` 用 DPAPI
        解开后以 `master-key` 发上来（`dpapi` 段）。`Local State` 本身不必
        上传（`send: False`），AES-GCM 解密仍在服务端。
        `DOUBAO_USER_DATA_DIR` 是官方的用户目录覆盖。
        """
        from . import desktop  # noqa: PLC0415

        base = '%LOCALAPPDATA%/DoubaoWork/User Data'
        cookie_rel = desktop.COOKIE_REL.as_posix()
        legacy_rel = desktop.LEGACY_COOKIE_REL.as_posix()
        return {
            'files': [
                # 新版 Chromium（豆包 2.41.19 是 147）：Cookies 在 Network/ 下。
                {'name': 'Cookies', 'path': f'{base}/Default/{cookie_rel}',
                 'env': 'DOUBAO_USER_DATA_DIR', 'subdir': 'Default/Network'},
                {'name': 'Cookies', 'path': f'{base}/Profile */{cookie_rel}',
                 'env': 'DOUBAO_USER_DATA_DIR', 'subdir': 'Profile */Network'},
                # 2.42.x 内嵌浏览器（AI Explorer / 侧边栏）的 profile：
                # `aha/users/<hash>/profile_*`，当前真实登录态常只在这里。
                {'name': 'Cookies',
                 'path': f'{base}/aha/users/*/profile_*/{cookie_rel}',
                 'env': 'DOUBAO_USER_DATA_DIR',
                 'subdir': 'aha/users/*/profile_*/Network'},
                # Chrome 96 之前的旧布局，仍在少数客户端里出现。
                {'name': 'Cookies', 'path': f'{base}/Default/{legacy_rel}',
                 'env': 'DOUBAO_USER_DATA_DIR', 'subdir': 'Default'},
                {'name': 'Cookies', 'path': f'{base}/Profile */{legacy_rel}',
                 'env': 'DOUBAO_USER_DATA_DIR', 'subdir': 'Profile *'},
                {'name': 'Cookies',
                 'path': f'{base}/aha/users/*/profile_*/{legacy_rel}',
                 'env': 'DOUBAO_USER_DATA_DIR',
                 'subdir': 'aha/users/*/profile_*'},
                # 只用来解 DPAPI 主密钥，不上传。
                {'name': desktop.LOCAL_STATE_NAME,
                 'path': f'{base}/{desktop.LOCAL_STATE_NAME}',
                 'env': 'DOUBAO_USER_DATA_DIR', 'send': False},
            ],
            'dpapi': [
                {'file': desktop.LOCAL_STATE_NAME,
                 'key_path': 'os_crypt.encrypted_key', 'out': 'master-key'},
            ],
        }

    async def refresh_account(self, account_id: str, *,
                              force: bool = False) -> dict:
        """Cookie 探活（不是续期）：豆包没有 refresh token。

        探活之后还会做一次 Passport 资料查询（`client.account_info`）：那份回包
        带着 `app_id`——**会话自己的**应用 id——所以顺手把「网页会话被当成桌面
        会话」的老账号纠正过来（网页会话不能自动签到，查询参数也不一样），
        并把昵称 / 邮箱补上。资料查询失败只影响资料与归属判断，不影响探活结论。
        """
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        if not self._cookie_of(account):
            raise PlatformError('豆包账号缺少 Cookie', status=401,
                                code='login_expired')
        out = await client.probe(
            account, proxy=self._proxy_for(account),
            timeout=runtime_settings.credits_timeout(self.name))
        state = str(out.get('state') or 'unknown')
        patch: dict[str, Any] = {
            'refreshedAt': store.iso_from_epoch(time.time()),
        }
        if state == 'invalid':
            patch['loginState'] = '登录已失效'
            patch['lastRefreshError'] = str(out.get('message') or 'Cookie 无效')[:200]
        elif state == 'ok':
            patch['loginState'] = '正常'
            patch['lastRefreshError'] = ''
            patch.update(await self._profile_patch(account))
        else:
            patch['lastRefreshError'] = str(out.get('message') or '')[:200]
        saved = store.patch_account(uid, patch)
        self._probes[uid] = (time.time() + runtime_settings.credits_ttl(self.name),
                             out)
        if state == 'invalid':
            raise PlatformError(str(out.get('message') or 'Cookie 无效'),
                                status=401, code='login_expired')
        return store.public_account(saved)

    async def _profile_patch(self, account: dict) -> dict:
        """用 Passport 资料补昵称 / 邮箱，并纠正会话归属（只返回要写的字段）。"""
        try:
            info = await client.account_info(
                account, proxy=self._proxy_for(account),
                timeout=runtime_settings.credits_timeout(self.name))
        except Exception:  # noqa: BLE001 —— 资料是锦上添花，不能把刷新打挂
            logger.debug('doubao account_info failed', exc_info=True)
            return {}
        if str(info.get('state') or '') != 'ok':
            return {}
        patch: dict[str, Any] = {}
        nickname = str(info.get('name') or '').strip()
        if nickname:
            patch['nickname'] = nickname
        email = str(info.get('email') or '').strip()
        if email:
            patch['email'] = email
        # 归一后比较：桌面端的两个历史 aid 之间不该来回改号，但「网页 ↔ 桌面」
        # 判错一次就会让签到/参数一直用错上下文，必须纠正。
        detected = str(info.get('app_id') or '').strip()
        current = str(account.get('localAppId') or '').strip()
        if detected and not current:
            patch['localAppId'] = detected
        elif detected and store.session_kind(detected) \
                != store.session_kind(current):
            patch['localAppId'] = detected
        return patch

    # ── 网页登录 ──────────────────────────────────────────
    def login_start(self, *, realm: str | None = None,
                    mode: str | None = None) -> dict:
        """打开豆包登录页，由用户粘贴 Cookie 或登录器从浏览器读出来提交。"""
        from . import login as loginmod  # noqa: PLC0415 —— login 反向依赖 adapter
        return loginmod.start(realm, mode or '')

    def login_poll(self, login_id: str) -> dict:
        from . import login as loginmod  # noqa: PLC0415
        return loginmod.poll(login_id)

    def login_cancel(self, login_id: str) -> bool:
        from . import login as loginmod  # noqa: PLC0415
        return loginmod.cancel(login_id)

    def login_submit_callback(self, login_id: str, callback: str) -> dict:
        """把整段 Cookie 交给登录模块：校验、识别会话归属、回填资料并落盘。"""
        from . import login as loginmod  # noqa: PLC0415
        return loginmod.submit_callback(login_id, callback)

    # ── 任务 ──────────────────────────────────────────────
    def checkin_eligible(self, account: dict) -> bool:
        """网页版 Cookie（`localAppId=497858`）不参与自动签到。

        参考实现实测：网页登录态调签到接口会返回 `710010702`，而且有概率把当天
        的额度吞掉（活动按客户端版本放行，网页上下文不在放行名单里）。批量签到
        用这个钩子跳过这类账号，而不是每天记一条注定失败的流水。

        两种键都要认：内部账号文件用 `localAppId`，对外结构（批量签到拿到的
        是 `list_accounts()` 的公开条目）用 `local_app_id`。判定本身在
        `store.checkin_allowed`：只有**确认**是网页会话才拦，`app_id` 未知的
        老账号照常签到（否则会凭空停掉一批本来能签的桌面号）。
        """
        app_id = str(account.get('localAppId')
                     or account.get('local_app_id') or '').strip()
        return store.checkin_allowed(app_id)

    async def checkin(self, account_id: str) -> dict:
        """每日签到。上游按自然日幂等，重复调用不会多发。"""
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        if not self.checkin_eligible(account):
            # 返回结构化结果而不是抛错：这不是「失败」，是「这类账号本来就不能
            # 接口签到」。抛错会让面板弹一个红色错误，批量路径还会记一条假失败。
            message = ('网页版 Cookie 不支持接口签到（上游会返回 710010702，'
                       '甚至吞掉当天额度），请在豆包客户端手动签到；'
                       '对话与额度查询正常')
            try:
                store.patch_account(uid, {'checkin': {
                    'last_at': int(time.time()),
                    'last_result': 'no_campaign',
                    'continuous_days': None,
                    'reward': '',
                }})
            except (FileNotFoundError, ValueError, OSError):
                pass
            return {
                'ok': False, 'checked_in': False, 'already': False,
                'credits': 0, 'earned_credit': 0, 'message': message,
                'uid': uid, 'realm': store.REALM, 'reward': '',
                'continuous_days': None, 'upstream_code': None,
                'status': None,
            }
        out = await client.checkin(
            account, proxy=self._proxy_for(account),
            timeout=runtime_settings.credits_timeout(self.name))
        ok = bool(out.get('ok'))
        already = bool(out.get('already'))
        reward = int(out.get('reward_amount') or 0)
        # 奖励单位是 `quota_grant`（额度）还是积分，决定能不能记进「积分收入」。
        # 真实 `daily_signin` 发的是 400 **额度**（`reward_type=quota_grant`），
        # 把它记成 400 积分会让跨平台收入统计虚增；额度变化由 `usage()` 单独展示。
        reward_kind = str(out.get('reward_type') or '').lower()
        is_quota = reward_kind in ('quota_grant', 'quota', 'quota_grant_credit')
        message = str(out.get('message') or '')
        # 记账口径：上游系统错误（710010702）与「没有活动」要分开，别都写成
        # error——前者是「活动在、这次没放行」，后者是账号本来就没这个任务。
        result_code = str(out.get('code') or '')
        if already:
            last_result = 'already'
        elif ok:
            last_result = 'ok'
        elif result_code in ('upstream_error', 'no_campaign'):
            last_result = result_code
        else:
            last_result = 'error'

        # `710010702` 还有一种解释：这份 Cookie 其实是**网页会话**（活动按客户端
        # 版本放行）。手工粘贴的 Cookie 导入时没法联网验证归属，就会落到桌面默认
        # 值上，于是每天再失败一次、还可能第一次就吞掉当天额度。这里用 Passport
        # 的 `app_id` 确认一次，确认是网页会话就改判：写回 `localAppId`，之后的
        # `checkin_eligible` 直接跳过它。
        extra: dict[str, Any] = {}
        if last_result == 'upstream_error' and store.checkin_allowed(
                account.get('localAppId')):
            profile = await self._profile_patch(account)
            if store.session_kind(profile.get('localAppId')) == store.WEB:
                extra = profile
                last_result = 'no_campaign'
                message = ('这份 Cookie 是网页会话（app_id='
                           f'{profile.get("localAppId")}），上游不放行接口签到；'
                           '请在豆包客户端手动签到，对话与额度查询正常')

        try:
            store.patch_account(uid, {
                **extra,
                'checkin': {
                    'last_at': int(time.time()),
                    'last_result': last_result,
                    'continuous_days': out.get('days'),
                    'reward': out.get('reward'),
                },
                'loginState': '正常' if ok or already else str(
                    account.get('loginState') or ''),
            })
        except (FileNotFoundError, ValueError, OSError):
            pass

        return {
            'ok': ok,
            'checked_in': ok,
            'already': already,
            'credits': 0,
            # 收入用上游给的奖励数额：没有余额差值可算，`reward_amount` 就是
            # 这次实际到账（幂等命中时是 0）。但只有积分类奖励计入；额度类
            # 奖励（`quota_grant`）进的是额度账户，不是积分账户。
            'earned_credit': 0 if (already or is_quota) else reward,
            'message': message or ('今日已签到' if already else
                                   ('签到成功' if ok else '签到失败')),
            'uid': uid,
            'realm': store.REALM,
            'reward': out.get('reward') or '',
            'continuous_days': out.get('days'),
            # 上游拒绝时带回的只读面板状态（今日是否已签 / 连签 / 待领额度），
            # 排查时不用再去抓一次包。
            'upstream_code': out.get('upstream_code'),
            'status': out.get('status') or None,
        }

    async def usage(self, account_id: str) -> dict:
        """额度 / 用量快照（额度汇总接口）。"""
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        out: dict[str, Any] = {
            'uid': uid,
            'realm': store.REALM,
            'session_usage': None,
            'entitlement': None,
            'errors': [],
        }
        try:
            data = await client.quota(
                account, proxy=self._proxy_for(account),
                timeout=runtime_settings.credits_timeout(self.name))
        except PlatformError as exc:
            out['errors'].append({'endpoint': 'quota', 'code': exc.code,
                                  'message': exc.message})
            return out
        out['session_usage'] = {
            'total': data['total'],
            'used': data['used'],
            'remaining': data['remaining'],
            'percent': data['percent'],
            'groups': data['groups'],
            'at': int(time.time()),
        }
        out['entitlement'] = {
            'quota_known': True,
            'total': data['total'],
            'used': data['used'],
            'remaining': data['remaining'],
            'percent': data['percent'],
        }
        return out

    async def credits(self, account_id: str) -> dict:
        """额度余额快照（默认 60 秒缓存，`platforms.doubao.credits_ttl`）。"""
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        cached = self._credits.get(uid)
        if cached and cached[0] > time.time():
            return cached[1]

        data = await client.quota(
            account, proxy=self._proxy_for(account),
            timeout=runtime_settings.credits_timeout(self.name))
        # 到期明细：每个额度窗口的 end_time 就是一个到期时刻。0 / 过去的时间
        # 不放进 `expires`——那是「已到期」而不是「将到期」，排不进倒计时。
        now = time.time()
        expiries: list[dict] = []
        for group in data.get('groups') or []:
            end = int(group.get('end_time') or 0)
            amount = float(group.get('total') or 0) - float(group.get('used') or 0)
            if end <= now or amount <= 0:
                continue
            expiries.append({'amount': round(amount, 2), 'expire_at': end,
                             'label': str(group.get('name') or '额度')[:120]})
        expiries.sort(key=lambda item: item['expire_at'])
        out = {
            'uid': uid,
            'realm': store.REALM,
            'credits': data['remaining'],
            'remain': data['remaining'],
            'limit': data['total'],
            'used': data['used'],
            'unit': 'credits',
            'expires': expiries,
            'next_expire_at': expiries[0]['expire_at'] if expiries else None,
            'source': 'quota/summary',
        }
        self._credits[uid] = (time.time()
                              + runtime_settings.credits_ttl(self.name), out)
        try:
            store.patch_account(uid, {'quota': {
                'state': 'ok', 'at': int(time.time()), 'message': '',
                'total': data['total'], 'used': data['used'],
                'remaining': data['remaining'],
            }})
        except (FileNotFoundError, ValueError, OSError):
            pass
        return out

    # ── 模型目录 ──────────────────────────────────────────
    def _cached_models(self) -> list[dict]:
        """内置目录（豆包没有在线目录接口，见 `catalog` 模块注释）。"""
        return catalog.default_models()

    async def list_models(self, *, refresh: bool = False) -> list[dict]:
        models = self._cached_models()
        self._model_meta = {str(m.get('id') or '').strip().lower(): m
                            for m in models if m.get('id')}
        return [self._public_model(m) for m in models if m.get('id')]

    def _public_model(self, raw: dict) -> dict:
        model_id = str(raw.get('id') or '')
        ratio = _num(raw.get('ratio'))
        if ratio is None:
            ratio = _num(raw.get('credit_ratio'))
        efforts = [str(item) for item in raw.get('reasoning_efforts') or []
                   if str(item or '').strip()]
        default_effort = str(raw.get('reasoning_default_effort') or '')
        return {
            'id': self.public_model_id(model_id, store.REALM),
            'object': 'model',
            'created': 0,
            'owned_by': self.name,
            'name': str(raw.get('name') or model_id),
            'platform': self.name,
            'realm': store.REALM,
            'context_window': int(_num(raw.get('context_length')) or 0),
            'max_tokens': int(_num(raw.get('max_tokens')) or 0),
            'supports_reasoning': bool(raw.get('reasoning')),
            # 思考档位：豆包只认数字（3~8），但档位随模型不同。对外列出来，
            # 客户端才不会把 `high` 当成「上游没有档位」而静默丢掉。
            # `reasoning_supported_efforts` 是网关补齐 `supported_reasoning_levels`
            # 时读的字段（见 routers/gateway.py 的 `_listing_compat_models`）。
            'reasoning_efforts': efforts,
            'reasoning_supported_efforts': efforts,
            'reasoning_default_effort': default_effort,
            # 聊天测试台读的是 `efforts`（routers/playground.py）；与上面同源，
            # 只是沿用界面统一的字段名。档位值保持上游原生的数字字符串。
            'efforts': efforts,
            'modalities': {'input': ['text']},
            'model_name': model_id,
            # 豆包只吃文本：附件 / 图片本轮不支持，界面据此隐藏上传入口。
            # 工具调用走提示词模拟（客户端 tools → JSON → OpenAI tool_calls）。
            'tool_call': True,
            'attachment': False,
            # 积分消耗倍率：0 = 明确免费，None = 未知（界面显示 `—`）。
            'credit_ratio': ratio,
        }

    def cached_model_ids(self) -> set[str] | None:
        """内置目录的对外模型 id（`doubao/...`），只读不联网。"""
        models = self._cached_models()
        if not models:
            return None
        return {self.public_model_id(str(m.get('id') or ''), store.REALM)
                for m in models if m.get('id')}

    def upstream_model(self, model: str) -> str:
        """成员名 → 上游 `model_item_key`（空名补默认模型）。"""
        return C.upstream_model_key(model)

    # ── 账号调度参数 ──────────────────────────────────────
    def set_account_options(self, account_id: str, *, weight=None) -> dict:
        if weight is None:
            raise PlatformError('没有要修改的项', status=400,
                                code='nothing_to_update')
        try:
            return store.set_weight(account_id, weight)
        except FileNotFoundError as exc:
            raise PlatformError('账号不存在', status=404,
                                code='account_not_found') from exc
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_weight') from exc

    def set_account_disabled(self, account_id: str, disabled: bool,
                             reason: str = '') -> dict:
        try:
            return store.set_disabled(account_id, bool(disabled), reason)
        except FileNotFoundError as exc:
            raise PlatformError('账号不存在', status=404,
                                code='account_not_found') from exc
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account_state') from exc

    def set_account_checkin_only(self, account_id: str, enabled: bool) -> dict:
        """只把账号从推理选号池里摘出去，签到照常。"""
        try:
            return store.set_checkin_only(account_id, bool(enabled))
        except FileNotFoundError as exc:
            raise PlatformError('账号不存在', status=404,
                                code='account_not_found') from exc
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account_state') from exc

    def set_account_cooling(self, account_id: str, until: float,
                            reason: str = '') -> dict:
        try:
            return store.set_cooling(account_id, until, reason)
        except FileNotFoundError as exc:
            raise PlatformError('账号不存在', status=404,
                                code='account_not_found') from exc
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_cooling') from exc

    def clear_account_cooling(self, account_id: str) -> dict:
        try:
            return store.clear_cooling(account_id)
        except FileNotFoundError as exc:
            raise PlatformError('账号不存在', status=404,
                                code='account_not_found') from exc
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_cooling') from exc

    def set_account_proxy(self, account_id: str, proxy: str) -> dict:
        """给账号绑定出口线路（空串 = 跟随号池，`__direct__` = 强制直连）。"""
        try:
            return store.set_proxy(account_id, proxy)
        except FileNotFoundError as exc:
            raise PlatformError('账号不存在', status=404,
                                code='account_not_found') from exc
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account_state') from exc

    def invalidate_limit(self) -> None:
        self._limiter.invalidate()

    # ── 选号 ──────────────────────────────────────────────
    def _candidates(self, affinity: str | None = None) -> list[dict]:
        accounts = [a for a in store.list_accounts()
                    if str(a.get('uid') or '').strip()
                    and self._cookie_of(a)
                    and not store.is_disabled(a)
                    and not store.is_checkin_only(a)
                    and not store.is_cooling(a)]
        if not accounts:
            return []

        def uid_of(account: dict) -> str:
            return str(account.get('uid') or '')

        accounts.sort(key=lambda a: self._last_used.get(uid_of(a), 0.0))

        if affinity:
            bound_uid = self._affinity.get(affinity)
            if bound_uid:
                bound = next((a for a in accounts if uid_of(a) == bound_uid), None)
                if bound is not None:
                    rest = [a for a in accounts if a is not bound]
                    rest.sort(key=lambda a: (-_account_weight(a),
                                             self._last_used.get(uid_of(a), 0.0)))
                    return [bound, *rest]
                self._affinity.unbind(affinity)

        total = sum(_account_weight(a) for a in accounts)
        first = max(accounts, key=lambda a: (
            self._swrr.get(uid_of(a), 0.0) + _account_weight(a)))
        first_uid = uid_of(first)
        self._swrr[first_uid] = (self._swrr.get(first_uid, 0.0)
                                 + _account_weight(first) - total)
        rest = [a for a in accounts if a is not first]
        rest.sort(key=lambda a: (-_account_weight(a),
                                 self._last_used.get(uid_of(a), 0.0)))
        if affinity:
            self._affinity.bind(affinity, first_uid)
        return [first, *rest]

    def _cool_down(self, uid: str, exc: PlatformError) -> bool:
        """按设置把出错的账号冻结一段时间；返回 True = 应换下一个账号。"""
        quota = is_quota_failure(exc)
        if quota:
            seconds = QUOTA_COOLDOWN_SECONDS
        elif exc.status == 429:
            seconds = runtime_settings.cooldown_429(self.name) or 60
        elif exc.status >= 500:
            seconds = runtime_settings.cooldown_5xx(self.name)
        else:
            return False
        if seconds <= 0 or not uid:
            return False
        reason = quota_cooling_reason(f'chat {exc.status}') if quota \
            else f'chat {exc.status}'
        try:
            store.set_cooling(uid, time.time() + seconds, reason)
        except (FileNotFoundError, ValueError, OSError):
            return False
        return True

    # ── 对话 ──────────────────────────────────────────────
    async def chat(self, model: str, body: dict,
                   ctx: ChatContext | None = None) -> PlatformChat:
        return await self._chat_accounts(model, body)

    async def _chat_accounts(self, model: str, body: dict) -> PlatformChat:
        wrapper_model = f'{self.model_prefix}{model}'
        runtime = runtime_settings.load(self.name)
        affinity = affinity_key(body) if runtime['session_affinity'] else ''
        if affinity:
            self._affinity.set_ttl(runtime['session_affinity_ttl'])
        # 复用上游会话必须有稳定的会话键：关掉会话亲和时没有稳定的账号维度，
        # 不去猜账号，按旧行为每轮新建。带 tools 的请求不复用：复用只发最后一条
        # user，会丢掉工具调用与工具结果的历史；每轮按新会话重发压平历史。
        has_tools = bool(chatproto.tool_names(_request_tools(body)))
        reuse_key = (affinity if runtime['conversation_reuse'] and not has_tools
                     else '')
        digests = chatproto.history_digest(
            body.get('messages') if isinstance(body, dict) else None) \
            if reuse_key else ''

        entry = C.model_entry(model)
        effort = body.get('reasoning_effort') if isinstance(body, dict) else None

        candidates = self._candidates(affinity)
        if not candidates:
            raise PlatformError('没有可用的豆包账号（请先导入网页 Cookie）',
                                status=503, code='no_account')

        last_error: PlatformError | None = None
        for account in candidates[:runtime['max_accounts_try']]:
            uid = str(account.get('uid') or '')
            lease = None
            release: Callable[[], None] = _noop
            try:
                proxy = self._proxy_for(account)
                lease = await self._limiter.acquire(uid)
                if lease is False:
                    lease = None
                    last_error = PlatformError(
                        f'豆包账号并发已满（单账号上限 '
                        f'{self._limiter.limit()}）', status=429,
                        code='account_busy')
                    continue
                release = _lease_releaser(self._limiter, lease)
                conversation = ''
                if reuse_key:
                    state = self._conversations.take(reuse_key, uid)
                    if state is not None and state.fingerprint == digests:
                        conversation = state.conversation_id
                result = await self._chat_once(
                    account, model, body, wrapper_model, entry,
                    proxy=proxy, runtime=runtime, effort=effort,
                    conversation=conversation, reuse_key=reuse_key)
            except PlatformError as exc:
                release()
                last_error = exc
                if affinity and (exc.status in (401, 403, 429)
                                 or exc.status >= 500):
                    self._affinity.unbind(affinity)
                # 401 是 Cookie 失效：冻了也不会自己好，只换号不冷却。
                if exc.status != 401 and self._cool_down(uid, exc):
                    continue
                if exc.status in (401, 403):
                    continue
                raise
            except BaseException:
                release()
                raise

            self._last_used[uid] = time.time()
            if affinity:
                self._affinity.bind(affinity, uid)
            if result.stream is None and result.raw_stream is None:
                release()
                return result
            inner = result.closer

            async def closer(inner=inner, release=release) -> None:
                try:
                    if inner is not None:
                        await inner()
                finally:
                    release()

            result.closer = closer
            return result

        if affinity:
            self._affinity.unbind(affinity)
        raise last_error or PlatformError('豆包账号均不可用', status=503,
                                          code='no_account')

    async def _chat_once(self, account: dict, model: str, body: dict,
                         wrapper_model: str, entry: dict, *, proxy: str | None,
                         runtime: dict, effort: object,
                         conversation: str = '',
                         reuse_key: str = '') -> PlatformChat:
        uid = str(account.get('uid') or '')
        if not self._cookie_of(account):
            raise PlatformError('豆包账号缺少 Cookie', status=401,
                                code='login_expired')

        messages = body.get('messages') if isinstance(body, dict) else None
        model_key = self.upstream_model(model)
        tools = _request_tools(body)
        names = chatproto.tool_names(tools)
        tool_choice = chatproto.parse_tool_choice(
            body.get('tool_choice') if isinstance(body, dict) else None)
        has_tools = bool(names) and tool_choice != 'none'
        max_tokens = _request_max_tokens(body if isinstance(body, dict) else {})

        def build(conv_id: str, max_history: int | None = None) -> dict:
            try:
                return chatproto.build_body(
                    messages, model_key, entry, account=account,
                    effort=effort, conversation_id=conv_id,
                    max_history_chars=max_history, tools=tools,
                    tool_choice=tool_choice)
            except ValueError as exc:
                raise PlatformError(str(exc), status=400,
                                    code='bad_request') from exc

        payload = build(conversation)
        try:
            response = await client.open_chat(
                account, payload, proxy=proxy,
                idle_timeout=runtime['idle_timeout'])
        except PlatformError as exc:
            # 502 有两种常见原因：首轮历史过长（OpenResty 直接拒），或旧会话
            # id 已过期 / 被删。前者用更紧的预算重试；后者必须去掉会话 id、
            # 按新会话重发压平历史。两种都只重试一次。
            if exc.status == 502 and (conversation or _prompt_chars(payload)
                                      > C.COMPACT_RETRY_HISTORY_CHARS):
                payload = build('', C.COMPACT_RETRY_HISTORY_CHARS)
                conversation = ''
                response = await client.open_chat(
                    account, payload, proxy=proxy,
                    idle_timeout=runtime['idle_timeout'])
            else:
                raise

        def remember(translator: chatproto.StreamTranslator) -> None:
            """成功产出一段非空正文后，把上游会话记进缓存供下一轮复用。"""
            if not reuse_key or not translator.conversation_id:
                return
            if translator.tool_calls or not translator.text.strip():
                return
            self._conversations.bind(
                reuse_key, translator.conversation_id, uid,
                chatproto.next_history_digest(messages, translator.text))

        translator = chatproto.StreamTranslator(
            wrapper_model, {}, prompt_chars=_prompt_chars(payload),
            tool_names=names if has_tools else (), buffer_tools=has_tools,
            max_tokens=max_tokens)

        closed = False

        async def _close() -> None:
            nonlocal closed
            if closed:
                return
            closed = True
            try:
                await response.aclose()
            except Exception:  # noqa: BLE001 —— 收尾失败不该影响记账
                pass

        # ── 非流式：把整条 SSE 读完再聚合 ──
        if not (isinstance(body, dict) and body.get('stream')):
            try:
                async for event, data in client.iter_events(response):
                    translator.feed(event, data)
            except chatproto.StreamError as exc:
                raise PlatformError(exc.message,
                                    status=429 if exc.code == 'rate_limited' else 502,
                                    code=exc.code) from exc
            finally:
                await _close()
            completion = translator.completion()
            message = completion['choices'][0]['message']
            if (not str(message.get('content') or '').strip()
                    and not message.get('tool_calls')):
                raise PlatformError('豆包没有返回内容', status=502,
                                    code='empty_response')
            remember(translator)
            usage = completion.get('usage') if isinstance(
                completion.get('usage'), dict) else {}
            return PlatformChat(payload=completion, usage=usage,
                                model=wrapper_model, account_hint=uid,
                                realm=store.REALM)

        # ── 流式：事件 → OpenAI chunk ──
        chat = PlatformChat(usage=translator.usage, model=wrapper_model,
                            account_hint=uid, realm=store.REALM)

        async def relay() -> AsyncIterator[dict]:
            finished = False
            failure: PlatformError | None = None
            try:
                for chunk in translator.start():
                    yield chunk
                async for event, data in client.iter_events(response):
                    for chunk in translator.feed(event, data):
                        yield chunk
                finished = True
            except chatproto.StreamError as exc:
                chat.error = exc.message
                failure = PlatformError(
                    exc.message,
                    status=429 if exc.code == 'rate_limited' else 502,
                    code=exc.code)
            except PlatformError as exc:
                chat.error = exc.message
                failure = exc
            finally:
                await _close()
            # 错误在收尾之后**继续抛**：`platforms/sse.openai_sse` 会把它翻成
            # 一帧 error 并让网关记 502。只设 `chat.error` 不抛，客户端会看到
            # 一条正常结束的空流，日志里也还是 200。
            if failure is not None:
                raise failure
            if not finished:
                return
            translator.finalize()
            remember(translator)
            # 空产出也要让客户端看到「没有内容」，而不是一个只有
            # finish_reason 的流（与参考实现同一兜底）。工具调用轮不算空。
            if not translator.has_content:
                yield translator.text_chunk('(空响应)')
            for chunk in translator.finish():
                yield chunk

        chat.stream = relay()
        return chat


adapter = DoubaoAdapter()
