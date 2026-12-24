"""「OpenAI 兼容网关 + 账号文件」类平台的可复用骨架。

BAILU / MoBook / Meoo / Tabbit / AStudio 虽然来源不同，但落到本仓库后的
**策略层**是同一套：账号选择（权重 SWRR + LRU + 会话粘性）、单账号并发闸门、
按状态码冷却 / 换号、模型目录缓存、流式（原始字节透传）/ 非流式两条出口。

这些策略和上游是哪个平台无关，重复写五遍只会让同一处并发 / 冷却 bug 修五遍。
把共同部分放这里，平台适配器只声明差异：

  · `store`      账号文件存储（`keystore.AccountStore` 实例）；
  · `client`     平台 HTTP 客户端，需提供 `chat(auth, payload, ...)` 与
                 `open_chat(auth, payload, ...)`（返回带 `aiter_bytes` / `aclose`
                 的响应对象），以及 `fetch_models(auth, ...)`；
  · `catalog`    内置模型兜底；
  · `C`          常量模块（`DEFAULT_MODEL` 等）。

`_auth(account)` 返回「客户端需要的凭据字典」，例如 `{'key': 'sk-...'}`。这样
签名 / Cookie / Bearer 的差异都留在各自的 `client.py`，不影响这一层。
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any, AsyncIterator, Callable

from .. import config, db
from ..services.session_affinity import SessionAffinity, affinity_key
from . import settings as runtime_settings
from .base import ChatContext, PlatformAdapter, PlatformChat, PlatformError
from .creditcooling import (is_quota_failure, is_quota_message,
                            quota_cooling_reason)
from .limiter import AccountLimiter

SETTING_MODELS = 'platforms.{name}.models'
SETTING_MODELS_ATTEMPT = 'platforms.{name}.models_attempt'

# 额度耗尽（402）/ 余额不足的默认冷却时长。
QUOTA_COOLDOWN_SECONDS = 600


# ── 小工具 ──────────────────────────────────────────────────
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
    return min(WEIGHT_MAX, max(WEIGHT_MIN, value))


WEIGHT_MIN = 0.1
WEIGHT_MAX = 100.0


def _noop() -> None:
    pass


def _lease_releaser(limiter: AccountLimiter, lease) -> Callable[[], None]:
    released = False

    def release() -> None:
        nonlocal released
        if released:
            return
        released = True
        limiter.release(lease)

    return release


def _error_message(error: object) -> str:
    if isinstance(error, dict):
        for key in ('message', 'msg', 'desc'):
            value = error.get(key)
            if value:
                return str(value)
        return '上游返回错误'
    return str(error or '上游返回错误')


def _scan_sse(pending: bytes, usage: dict) -> tuple[bytes, bool, str]:
    """扫描 SSE 字节片段：填 `usage`、判断是否见到正文、抓流内错误。只读。"""
    saw_content = False
    error = ''
    while b'\n' in pending:
        line, pending = pending.split(b'\n', 1)
        text = line.strip()
        if not text.startswith(b'data:'):
            continue
        payload = text[5:].strip()
        if not payload or payload == b'[DONE]':
            continue
        try:
            obj = json.loads(payload.decode('utf-8', 'replace'))
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        data = obj.get('usage')
        if isinstance(data, dict):
            usage.update(data)
        if obj.get('error'):
            error = _error_message(obj.get('error'))
        choices = obj.get('choices')
        if isinstance(choices, list):
            for choice in choices:
                if not isinstance(choice, dict):
                    continue
                delta = choice.get('delta')
                if not isinstance(delta, dict):
                    delta = choice.get('message') if isinstance(
                        choice.get('message'), dict) else {}
                if delta.get('content') or delta.get('reasoning_content'):
                    saw_content = True
    return pending, saw_content, error


class GatewayAdapter(PlatformAdapter):
    """OpenAI 兼容网关类平台的策略骨架。子类声明 `store` / `client` /
    `catalog` / `C` 并实现账号层面的差异。"""

    store: Any = None
    client: Any = None
    catalog: Any = None
    C: Any = None
    # 余额 / 额度单位：`credits`（积分 / 墨滴）或 `usd`。
    unit: str = 'credits'
    # 402 冷却时长（秒）；余额类平台可覆盖。
    quota_cooldown: int = QUOTA_COOLDOWN_SECONDS

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}
        self._last_used: dict[str, float] = {}
        self._credits: dict[str, tuple[float, dict]] = {}
        self._limiter = AccountLimiter(self.name)
        self._swrr: dict[str, float] = {}
        self._affinity = SessionAffinity()
        self._model_meta: dict[str, dict] = {}

    # ── 子类钩子 ──────────────────────────────────────────
    def _auth(self, account: dict) -> dict:
        """账号 → 客户端认的凭据字典。"""
        raise NotImplementedError

    def _credential(self, account: dict) -> str:
        """用于判断「能不能对话」的主凭据（默认取 store 第一个字段）。"""
        for field in getattr(self.store, 'key_fields', ()):
            value = str(account.get(field) or '').strip()
            if value:
                return value
        return ''

    def _models_auth(self) -> dict | None:
        """拉目录时用哪份凭据：默认第一把能对话的账号。"""
        for account in self.store.list_accounts():
            if self.store.is_disabled(account):
                continue
            if self._credential(account):
                try:
                    return self._auth(account)
                except PlatformError:
                    continue
        return None

    def _public_model(self, raw: dict) -> dict:
        model_id = str(raw.get('id') or '')
        modalities = raw.get('modalities')
        if not isinstance(modalities, list) or not modalities:
            modalities = ['text']
        out = {
            'id': self.public_model_id(model_id, self.store.realm),
            'object': 'model',
            'created': 0,
            'owned_by': self.name,
            'name': str(raw.get('name') or model_id),
            'platform': self.name,
            'realm': self.store.realm,
            'context_window': int(_num(raw.get('context_length')
                                       or raw.get('context_window')) or 0),
            'max_tokens': int(_num(raw.get('max_tokens')) or 0),
            'supports_reasoning': bool(raw.get('reasoning')),
            'modalities': {'input': [str(x) for x in modalities]},
            'model_name': model_id,
            'tool_call': bool(raw.get('tool_call', True)),
            'attachment': 'image' in modalities,
            'credit_ratio': None,
        }
        # 思考声明（G-P1-17）：目录里的 `thinking`（档位表 / 开关能力）原样
        # 透出，网关据此声明 `can_disable_thinking` 与档位；没有就不写。
        thinking = raw.get('thinking')
        if isinstance(thinking, dict) and thinking:
            out['thinking'] = thinking
        return out

    # ── 账号 ──────────────────────────────────────────────
    def list_accounts(self) -> list[dict]:
        return [self.store.public_account(a) for a in self.store.list_accounts()]

    def export_accounts(self) -> list[dict]:
        return self.store.list_accounts()

    def delete_account(self, account_id: str) -> bool:
        self._credits.pop(str(account_id or ''), None)
        return self.store.delete_account(account_id)

    def _require(self, account_id: object) -> dict:
        account = self.store.read_account(account_id)
        if not account:
            raise PlatformError('账号不存在', status=404, code='account_not_found')
        return account

    def _proxy_for(self, account: dict) -> str | None:
        try:
            return config.resolve_account_proxy(account)
        except ValueError as exc:
            raise PlatformError(str(exc), status=503,
                                code='proxy_invalid') from exc

    # ── 账号调度参数 ──────────────────────────────────────
    def set_account_options(self, account_id: str, *, weight=None) -> dict:
        if weight is None:
            raise PlatformError('没有要修改的项', status=400,
                                code='nothing_to_update')
        try:
            return self.store.set_weight(account_id, weight)
        except FileNotFoundError as exc:
            raise PlatformError('账号不存在', status=404,
                                code='account_not_found') from exc
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_weight') from exc

    def set_account_disabled(self, account_id: str, disabled: bool,
                             reason: str = '') -> dict:
        try:
            return self.store.set_disabled(account_id, bool(disabled), reason)
        except FileNotFoundError as exc:
            raise PlatformError('账号不存在', status=404,
                                code='account_not_found') from exc
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account_state') from exc

    def set_account_checkin_only(self, account_id: str, enabled: bool) -> dict:
        try:
            return self.store.set_checkin_only(account_id, bool(enabled))
        except FileNotFoundError as exc:
            raise PlatformError('账号不存在', status=404,
                                code='account_not_found') from exc
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account_state') from exc

    def set_account_cooling(self, account_id: str, until: float,
                            reason: str = '') -> dict:
        try:
            return self.store.set_cooling(account_id, until, reason)
        except FileNotFoundError as exc:
            raise PlatformError('账号不存在', status=404,
                                code='account_not_found') from exc
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_cooling') from exc

    def clear_account_cooling(self, account_id: str) -> dict:
        try:
            return self.store.clear_cooling(account_id)
        except FileNotFoundError as exc:
            raise PlatformError('账号不存在', status=404,
                                code='account_not_found') from exc
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_cooling') from exc

    def set_account_proxy(self, account_id: str, proxy: str) -> dict:
        try:
            return self.store.set_proxy(account_id, proxy)
        except FileNotFoundError as exc:
            raise PlatformError('账号不存在', status=404,
                                code='account_not_found') from exc
        except ValueError as exc:
            raise PlatformError(str(exc), status=400,
                                code='invalid_account_state') from exc

    def invalidate_limit(self) -> None:
        self._limiter.invalidate()

    # ── 模型目录 ──────────────────────────────────────────
    def _cached_models(self, *, allow_stale: bool = False) -> list[dict] | None:
        try:
            cached = db.get_setting(SETTING_MODELS.format(name=self.name), None)
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(cached, dict):
            return None
        if not allow_stale and float(cached.get('fetched_at') or 0) \
                + runtime_settings.catalog_ttl(self.name) < time.time():
            return None
        models = self.catalog.normalize(cached.get('models'))
        return models or None

    def _save_models(self, models: list[dict]) -> None:
        try:
            db.set_setting(SETTING_MODELS.format(name=self.name),
                           {'fetched_at': int(time.time()), 'models': models})
        except Exception:  # noqa: BLE001
            pass

    def _implicit_live_allowed(self) -> bool:
        try:
            last = float(db.get_setting(
                SETTING_MODELS_ATTEMPT.format(name=self.name), 0) or 0)
        except Exception:  # noqa: BLE001
            return False
        return time.time() - last > runtime_settings.catalog_retry_ttl(self.name)

    def _note_implicit_attempt(self) -> None:
        try:
            db.set_setting(SETTING_MODELS_ATTEMPT.format(name=self.name),
                           int(time.time()))
        except Exception:  # noqa: BLE001
            pass

    async def list_models(self, *, refresh: bool = False) -> list[dict]:
        models = None if refresh else self._cached_models()
        if models is None and (refresh or self._implicit_live_allowed()):
            live = await self._live_models(refresh=refresh)
            self._note_implicit_attempt()
            if live:
                models = self.catalog.normalize(live)
                self._save_models(models)
            else:
                models = self._cached_models(allow_stale=True)
        if not models:
            models = self.catalog.default_models()
        self._model_meta = {str(m.get('id') or '').strip().lower(): m
                            for m in models if m.get('id')}
        return [self._public_model(m) for m in models if m.get('id')]

    async def _live_models(self, *, refresh: bool = False) -> list[dict]:
        timeout = 45 if refresh else runtime_settings.catalog_timeout(self.name)
        auth = self._models_auth()
        if auth is None:
            return []
        proxy = None
        for account in self.store.list_accounts():
            if self.store.is_disabled(account):
                continue
            try:
                proxy = self._proxy_for(account)
            except PlatformError:
                proxy = None
            break
        try:
            return await self.client.fetch_models(auth, proxy=proxy,
                                                  timeout=timeout)
        except PlatformError:
            return []

    def cached_model_ids(self) -> set[str] | None:
        models = self._cached_models() or self.catalog.default_models()
        if not models:
            return None
        return {self.public_model_id(str(m.get('id') or ''), self.store.realm)
                for m in models if m.get('id')}

    def upstream_model(self, model: str) -> str:
        text = str(model or '').strip()
        default = getattr(self.C, 'DEFAULT_MODEL', '') if self.C else ''
        return text or default

    # ── 选号 / 冷却 ───────────────────────────────────────
    def _candidates(self, affinity: str | None = None) -> list[dict]:
        accounts = [a for a in self.store.list_accounts()
                    if str(a.get('uid') or '').strip()
                    and self._credential(a)
                    and not self.store.is_disabled(a)
                    and not self.store.is_checkin_only(a)
                    and not self.store.is_cooling(a)]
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
        if exc.code in ('network_error',):
            return False
        quota = is_quota_failure(exc)
        if quota:
            seconds = self.quota_cooldown
        elif exc.status == 429:
            seconds = runtime_settings.cooldown_429(self.name) or 60
        elif exc.status >= 500:
            seconds = runtime_settings.cooldown_5xx(self.name)
        else:
            return False
        if seconds <= 0 or not uid:
            return False
        reason = f'chat {exc.status}'
        if quota:
            reason = quota_cooling_reason(reason)
        try:
            self.store.set_cooling(uid, time.time() + seconds, reason)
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

        candidates = self._candidates(affinity)
        if not candidates:
            raise PlatformError(f'没有可用的 {self.label} 账号',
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
                        f'{self.label} 账号并发已满（单账号上限 '
                        f'{self._limiter.limit()}）', status=429,
                        code='account_busy')
                    continue
                release = _lease_releaser(self._limiter, lease)
                result = await self._chat_once(
                    account, model, body, wrapper_model,
                    proxy=proxy, runtime=runtime)
            except PlatformError as exc:
                release()
                last_error = exc
                if affinity and (exc.status in (401, 403, 429)
                                 or exc.status >= 500):
                    self._affinity.unbind(affinity)
                if exc.status == 401:
                    self._mark_expired(uid, exc.message)
                    continue
                if self._cool_down(uid, exc):
                    continue
                if exc.status == 403:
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
        raise last_error or PlatformError(f'{self.label} 账号均不可用',
                                          status=503, code='no_account')

    def _mark_expired(self, uid: str, message: str = '') -> None:
        try:
            self.store.patch_account(uid, {
                'loginState': '登录已失效',
                'lastRefreshError': str(message or '')[:200],
            })
        except (FileNotFoundError, ValueError, OSError):
            pass

    async def _chat_once(self, account: dict, model: str, body: dict,
                         wrapper_model: str, *, proxy: str | None,
                         runtime: dict) -> PlatformChat:
        auth = self._auth(account)
        uid = str(account.get('uid') or '')
        payload = self.chat_body(model, body)
        if not payload.get('stream'):
            data = await self.client.chat(auth, payload, proxy=proxy,
                                          timeout=runtime['request_timeout'])
            usage = data.get('usage') if isinstance(data.get('usage'), dict) else {}
            return PlatformChat(payload=data, usage=usage, model=wrapper_model,
                                account_hint=uid, realm=self.store.realm)

        started = time.monotonic()
        response = await self.client.open_chat(
            auth, payload, proxy=proxy, idle_timeout=runtime['idle_timeout'])
        usage: dict = {}
        chat = PlatformChat(usage=usage, model=wrapper_model,
                            account_hint=uid, realm=self.store.realm)
        closed = False

        async def _close() -> None:
            nonlocal closed
            if closed:
                return
            closed = True
            try:
                await response.aclose()
            except Exception:  # noqa: BLE001
                pass

        async def relay() -> AsyncIterator[bytes]:
            pending = b''
            state = {'error': ''}
            try:
                async for chunk in response.aiter_bytes():
                    if not chunk:
                        continue
                    yield chunk
                    pending, saw_content, error = _scan_sse(pending + chunk, usage)
                    if error:
                        state['error'] = error
                    if saw_content and chat.first_token_ms is None:
                        chat.first_token_ms = int(
                            (time.monotonic() - started) * 1000)
            finally:
                if state['error']:
                    chat.error = state['error']
                    # HTTP 200 流里的错误帧（例如 MoBook 1003 额度不足）：
                    # 流已开始、组合无法再换成员，但至少把命中账号上额度冷却，
                    # 下一单不再选中它。
                    if is_quota_message(state['error']):
                        self._cool_down(uid, PlatformError(
                            state['error'], status=402,
                            code='credits_exhausted'))
                await _close()

        chat.raw_stream = relay()
        return chat
