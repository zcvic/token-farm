"""Runable 平台适配器。

与 Discovery / Kilo 同构：本文件只负责**策略**，协议在 `client.py` / `chat.py`。

  · 选号（权重 SWRR + LRU + 会话粘性）与单账号并发闸门；
  · 手工粘贴会话 token（没有网页登录、没有 refresh token）；
  · 模型目录（上游没有列表接口，只有内置的三个免费 Claude 模型）；
  · 流式 / 非流式两条出口的最后一步。

Runable 是**单区域**平台（`realm_aware=False`），账号与模型统一 `realm='cn'`。

凭证是 runable.com 的网页会话 token：`refresh_account` **不联网**（上游没有
可用的非计费校验接口），401 会在下一次对话时被识别并写进账号状态。真实剩余
积分只能看 runable.com 网页，`usage()` 因此只返回「上游不提供」的说明。
"""
from __future__ import annotations

import logging
import time
from typing import AsyncIterator, Callable

from ...services.session_affinity import SessionAffinity, affinity_key
from .. import settings as runtime_settings
from ..base import ChatContext, PlatformAdapter, PlatformChat, PlatformError
from ..creditcooling import is_quota_failure, quota_cooling_reason
from ..limiter import AccountLimiter
from . import catalog, chat as chatmod, client, constants as C, store

logger = logging.getLogger('workbuddy.platforms.runable')


# ── 小工具 ──────────────────────────────────────────────────
def _pick(raw: dict, *keys: str) -> str:
    for key in keys:
        value = raw.get(key)
        if value not in (None, ''):
            return str(value).strip()
    return ''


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


class RunableAdapter(PlatformAdapter):
    name = 'runable'
    label = 'Runable'
    # 上游没有签到。
    supports_checkin = False
    # 凭证是网页会话 token，没有可自动化的登录流程。
    supports_web_login = False
    # 凭证是**一段裸凭据**（会话 token / `Bearer …` / 整段 Cookie）：面板「手工
    # 导入」允许直接粘贴，按 `{key}` 提交（`import_account` 把 `key` 当 token）。
    supports_key_import = True
    # 单区域平台。
    realm_aware = False
    homepage = 'https://runable.com'

    def __init__(self) -> None:
        self._last_used: dict[str, float] = {}
        self._limiter = AccountLimiter(self.name)
        self._swrr: dict[str, float] = {}
        self._affinity = SessionAffinity()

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
    def _token_of(account: dict) -> str:
        return str(account.get('token') or '').strip()

    @staticmethod
    def _canonical_model(model: object) -> str:
        canonical = C.canonical_model(model)
        if canonical not in C.FREE_MODEL_IDS:
            allowed = ' / '.join(sorted(C.FREE_MODEL_IDS))
            raise PlatformError(
                f'Runable 只支持免费模型：{allowed}（收到 {canonical or "空"}）',
                status=400, code='model_not_supported')
        return canonical

    @staticmethod
    def _note_login_state(account: dict, *, ok: bool, message: str = '') -> None:
        """只在状态变化时写盘：401 标记失效，成功时清掉失效标记。"""
        uid = str(account.get('uid') or '')
        if not uid:
            return
        current = str(account.get('loginState') or '')
        if ok and current in ('', '正常'):
            return
        if not ok and current == '登录已失效' \
                and str(account.get('lastRefreshError') or '') == message[:200]:
            return
        try:
            store.patch_account(uid, {
                'loginState': '正常' if ok else '登录已失效',
                'lastRefreshError': '' if ok else message[:200],
            })
        except (FileNotFoundError, ValueError, OSError):
            pass

    # ── 账号 ──────────────────────────────────────────────
    def list_accounts(self) -> list[dict]:
        return [store.public_account(a) for a in store.list_accounts()]

    def export_accounts(self) -> list[dict]:
        """导出含明文凭据的账号，仅供管理员导出接口调用。"""
        return store.list_accounts()

    def import_account(self, payload: dict) -> dict:
        """导入账号：粘贴 runable.com 的网页会话 token。

        接受 `{account: {...}}` 与扁平对象两种形状；`token` / `access_token` /
        `session_token` / `apiKey` / `key` / `cookie` 都按 token 处理。导入阶段
        **不联网**，会话是否仍有效由第一次对话判定（401 → 标记失效）。

        粘贴内容可以是裸 token、`Bearer …`、`authorization: …`，也可以是整段
        Cookie（`__Secure-better-auth.session_token=…`）——后两种在
        `store.split_tokens` 里清洗成一条，不会因为分号 / 空格被当成多个号。

        一次只收一个 token：本项目的账号粒度是一条账号一个凭据；多号请分多次
        导入，避免把多行粘贴当成一串 token 存进去。
        """
        if not isinstance(payload, dict):
            raise PlatformError('账号必须是 JSON 对象', status=400,
                                code='invalid_account')
        raw = payload.get('account') if isinstance(payload.get('account'), dict) \
            else payload

        tokens = store.split_tokens(_pick(
            raw, 'token', 'access_token', 'accessToken',
            'session_token', 'sessionToken', 'apiKey', 'api_key',
            'key', 'secret', 'authorization', 'cookie', 'session'))
        if not tokens:
            raise PlatformError(
                '需要提供 Runable 会话 token：登录 runable.com 后从发往 '
                'api.runable.com 的请求里复制 `Authorization: Bearer …`，'
                '或粘贴整段 Cookie', status=400, code='invalid_account')
        if len(tokens) > 1:
            raise PlatformError(
                f'一次只能导入一个 token（识别到 {len(tokens)} 段）；'
                '多个账号请分多次导入', status=400, code='invalid_account')
        token = tokens[0]

        try:
            uid = _pick(raw, 'uid') or store.derive_uid(token)
            uid = store.safe_id(uid)
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account') from exc

        old = store.read_account(uid) or {}
        expires = store.epoch_from_iso(
            _pick(raw, 'expiresAt', 'expiredAt', 'expires_at'))
        if not expires:
            days = _num(raw.get('valid_days') or raw.get('validDays'))
            if days and days > 0:
                expires = time.time() + days * 86400
        if not expires and str(old.get('token') or '') == token:
            expires = store.epoch_from_iso(old.get('expiredAt'))

        account = {
            **old,
            'uid': uid,
            'token': token,
            'expiredAt': store.iso_from_epoch(expires) if expires else '',
            'name': _pick(raw, 'name') or str(old.get('name') or ''),
            'nickname': _pick(raw, 'nickname', 'displayName')
            or str(old.get('nickname') or ''),
            'email': _pick(raw, 'email') or str(old.get('email') or ''),
            'proxy': _pick(raw, 'proxy', 'egress') or str(old.get('proxy') or ''),
            'proxy_session': _pick(raw, 'proxy_session', 'proxySession')
            or str(old.get('proxy_session') or ''),
            'source': _pick(raw, 'source') or str(old.get('source') or 'manual'),
            'lastRefreshError': '',
            'loginState': '正常',
        }
        return store.public_account(store.save_account(account))

    def delete_account(self, account_id: str) -> bool:
        return store.delete_account(account_id)

    async def refresh_account(self, account_id: str, *,
                              force: bool = False) -> dict:
        """**不做网络续期**：Runable 没有 refresh token，也没有非计费校验接口。

        上游的会话 token 只能通过重新登录获得；唯一能确认它是否还有效的办法是
        真的发一次对话（401 = 失效），而刷新按钮不该偷偷消耗额度。所以这里只
        重写一次 `refreshedAt` 时间戳，并在账号缺少 token 时明确报错。
        """
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        if not self._token_of(account):
            raise PlatformError('Runable 账号缺少会话 token', status=401,
                                code='login_expired')
        saved = store.patch_account(uid, {
            'refreshedAt': store.iso_from_epoch(time.time()),
        })
        return store.public_account(saved)

    # ── 任务 ──────────────────────────────────────────────
    async def checkin(self, account_id: str) -> dict:
        raise PlatformError('Runable 没有签到', status=400,
                            code='checkin_unsupported')

    async def usage(self, account_id: str) -> dict:
        """额度快照：上游没有公开的额度 / 用量接口，不联网、不编数字。"""
        account = self._require(account_id)
        uid = str(account.get('uid') or '')
        return {
            'uid': uid,
            'realm': store.REALM,
            'session_usage': {
                'state': 'unknown',
                'message': 'Runable 没有公开的额度查询接口，剩余积分请查看 '
                           'runable.com 网页右上角',
                'at': int(time.time()),
            },
            'entitlement': {
                'quota_known': False,
                'credits_api': False,
                'token': store.mask_token(self._token_of(account)),
            },
            'errors': [],
        }

    # ── 模型目录 ──────────────────────────────────────────
    def _public_model(self, raw: dict) -> dict:
        model_id = str(raw.get('id') or '')
        return {
            'id': self.public_model_id(model_id, store.REALM),
            'object': 'model',
            'created': 0,
            'owned_by': self.name,
            'name': str(raw.get('name') or model_id),
            'platform': self.name,
            'realm': store.REALM,
            'context_window': C.CONTEXT_WINDOW,
            'max_tokens': C.MAX_OUTPUT_TOKENS,
            'supports_reasoning': True,
            'modalities': {'input': ['text']},
            'model_name': model_id,
            # 工具调用是提示词约定 + JSON 解析模拟的（见 chat.py）。
            'tool_call': True,
            'attachment': False,
            'credit_ratio': None,
        }

    async def list_models(self, *, refresh: bool = False) -> list[dict]:
        """上游没有模型目录接口，永远返回内置的三个免费模型。

        目录是静态的，没有缓存可刷新；`refresh` 参数只是为了满足统一契约。
        """
        return [self._public_model(m) for m in catalog.default_models()
                if m.get('id')]

    def cached_model_ids(self) -> set[str] | None:
        """内置目录是静态的，永远可判定；不需要联网。"""
        return {self.public_model_id(str(m.get('id') or ''), store.REALM)
                for m in catalog.default_models() if m.get('id')}

    def upstream_model(self, model: str) -> str:
        """成员名 → 上游 `modelId`；非免费模型在这里直接判错。"""
        return self._canonical_model(model)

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
        """只把账号从推理选号池里摘出去；Runable 没有签到，保留同一个位。"""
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
                    and self._token_of(a)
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
        """按状态码冻结账号；返回 True = 已写冷却（调用方继续换号）。"""
        quota = is_quota_failure(exc)
        seconds = {
            401: C.SESSION_COOLDOWN_SECONDS,
            402: C.QUOTA_COOLDOWN_SECONDS,
            403: C.DENIED_COOLDOWN_SECONDS,
            429: C.RATE_COOLDOWN_SECONDS,
        }.get(exc.status)
        if quota:
            seconds = C.QUOTA_COOLDOWN_SECONDS
        # 链路失败与 5xx 不是账号的健康信号：换号仍可能走另一条代理 / 换到
        # 另一个后端，冻号只会让好号在冷却里白等。
        if not seconds or not uid:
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
        canonical = self._canonical_model(model)
        wrapper_model = f'{self.model_prefix}{canonical}'
        runtime = runtime_settings.load(self.name)
        affinity = affinity_key(body) if runtime['session_affinity'] else ''
        if affinity:
            self._affinity.set_ttl(runtime['session_affinity_ttl'])

        messages = body.get('messages')
        if not isinstance(messages, list) or not messages:
            raise PlatformError('messages 必须是非空数组', status=400,
                                code='invalid_request')
        tools = body.get('tools') or body.get('functions') or None
        try:
            prompt = chatmod.build_prompt(messages, tools)
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_request') from exc
        stream = bool(body.get('stream'))

        candidates = self._candidates(affinity)
        if not candidates:
            raise PlatformError('没有可用的 Runable 账号（请先导入会话 token）',
                                status=503, code='no_account')

        last_error: PlatformError | None = None
        queue = list(candidates[:runtime['max_accounts_try']])
        while queue:
            account = queue.pop(0)
            uid = str(account.get('uid') or '')
            release: Callable[[], None] = _noop
            try:
                proxy = self._proxy_for(account)
                lease = await self._limiter.acquire(uid)
                if lease is False:
                    lease = None
                    last_error = PlatformError(
                        f'Runable 账号并发已满（单账号上限 '
                        f'{self._limiter.limit()}）', status=429,
                        code='account_busy')
                    continue
                release = _lease_releaser(self._limiter, lease)
                result = await self._chat_once(
                    account, canonical, prompt, bool(tools),
                    wrapper_model, proxy=proxy, runtime=runtime,
                    stream=stream)
            except PlatformError as exc:
                release()
                last_error = exc
                if affinity and (exc.status in (401, 403, 429)
                                 or exc.status >= 500):
                    self._affinity.unbind(affinity)
                if exc.status == 401:
                    self._note_login_state(account, ok=False,
                                           message=exc.message)
                # 会话过期 / 额度耗尽 / 被拒 / 限流：冻号并换下一个。
                if exc.status in (401, 402, 403, 429):
                    self._cool_down(uid, exc)
                    continue
                # 链路失败 / 上游 5xx：换号，但不把错误算到账号头上。
                if exc.status >= 500 or exc.code in (
                        'network_error', 'upstream_error', 'bad_upstream'):
                    continue
                # 400 / 404 / 模型不支持：客户端问题，换号也没用。
                raise
            except BaseException:
                release()
                raise

            self._last_used[uid] = time.time()
            if affinity:
                self._affinity.bind(affinity, uid)
            if str(account.get('loginState') or '') not in ('', '正常'):
                self._note_login_state(account, ok=True)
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
        raise last_error or PlatformError('Runable 账号均不可用', status=503,
                                          code='no_account')

    async def _chat_once(self, account: dict, model: str, prompt: str,
                         has_tools: bool, wrapper_model: str, *,
                         proxy: str | None, runtime: dict,
                         stream: bool) -> PlatformChat:
        uid = str(account.get('uid') or '')
        token = self._token_of(account)
        if not token:
            raise PlatformError('Runable 账号缺少会话 token', status=401,
                                code='login_expired')

        payload = chatmod.build_request(model, prompt)
        prompt_chars = len(prompt)

        if not stream:
            response = await client.open_chat(
                token, payload, proxy=proxy,
                idle_timeout=float(runtime['request_timeout']))
            events: list[dict] = []
            try:
                async for event in client.iter_events(response):
                    events.append(event)
            finally:
                try:
                    await response.aclose()
                except Exception:  # noqa: BLE001 —— 收尾失败不该影响记账
                    pass
            data = chatmod.aggregate(events, wrapper_model,
                                     prompt_chars=prompt_chars,
                                     buffer_tools=has_tools)
            return PlatformChat(payload=data,
                                usage=dict(data.get('usage') or {}),
                                model=wrapper_model, account_hint=uid,
                                realm=store.REALM)

        response = await client.open_chat(
            token, payload, proxy=proxy,
            idle_timeout=float(runtime['idle_timeout']))

        usage: dict = {}
        translator = chatmod.StreamTranslator(
            wrapper_model, prompt_chars=prompt_chars, buffer_tools=has_tools)
        result = PlatformChat(usage=usage, model=wrapper_model,
                              account_hint=uid, realm=store.REALM)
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

        async def relay() -> AsyncIterator[dict]:
            try:
                for chunk in translator.start():
                    yield chunk
                async for event in client.iter_events(response):
                    for chunk in translator.feed(event):
                        yield chunk
                for chunk in translator.finish():
                    yield chunk
                usage.update(translator.usage_dict())
            finally:
                await _close()

        result.stream = relay()
        # 即使网关还没开始迭代就收尾（客户端提前断开 / 上层报错），也要保证
        # 上游连接被关闭：`relay` 的 finally 与这里都调 `_close`，靠幂等收口。
        result.closer = _close
        return result


adapter = RunableAdapter()
