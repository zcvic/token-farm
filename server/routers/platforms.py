"""多平台管理接口：账号导入 / 刷新 / 签到 / 额度 / 模型。

平台名从路径里取，只接受 `server.platforms.registry` 里已注册的名字——
**不做模糊匹配**，避免把请求导到一个不存在（或拼错）的平台上。

权限口径与账号页一致，而不是一律 `current_user`：这里的写接口动的是
**凭据**（导入 / 删除账号）和**上游行为**（刷新令牌、签到），只读令牌不该
能调。分三档：

  · 读（列表 / 额度 / 模型目录）→ `current_user`，只读令牌也看得到；
  · 操作（刷新令牌 / 签到）      → `require_admin`，与管理令牌同级；
  · 添加账号（导入 / 网页登录）  → `require_session_account_adder`（admin /
    operator）：operator 只能**新增**，重复 uid 会被拒绝，删除 / 刷新 / 签到
    仍只对管理员开放；
  · 删除账号                    → `require_session_admin`，与
    `/api/accounts/upload` 同级：写外部凭据进号池这件事只对真人开放。
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import time
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from fastapi.responses import Response

from .. import config, db, security
from ..platforms import PlatformAdapter, PlatformError, all_adapters, get as get_platform
from ..platforms import checkinpacing, limiter, platformbreaker, settings as runtime_settings
from ..platforms.creditcooling import maybe_clear_credit_cooling
from ..services import credits as creditsvc, renew

logger = logging.getLogger('workbuddy.platforms')

router = APIRouter(prefix='/api/platforms', tags=['platforms'])

# DevEco 登录中继的根路径路由（`/authrouter/`、`/console/`、`/cb/` 等）。
# 不放在 /api/platforms 前缀下，因为上游授权页里的地址是站点根路径；必须在
# main.py 的静态 SPA 兜底之前注册。
relay_router = APIRouter(tags=['platforms'])

# 积分查询并发：只读状态接口，比签到宽松一档；账号很多时也不至于把站点打满。
_CREDITS_CONCURRENCY = 4
# 跨平台模型目录里单个平台的等待上限（秒）。
# 每个适配器的目录请求本来就会走各自的缓存 / 网络超时，但此前是一个平台
# 接一个平台串行等：27 个平台里只要几个首次拉取或超时，打开页面就要干等
# 几十秒。现在并发发起，单个平台再慢也只拖累自己这一条；超过上限就先把它
# 标成错误返回（编辑页仍可手填模型名），不挡住其他平台和整个请求。
_CATALOG_PLATFORM_TIMEOUT = 12.0
# 「永久冷却」的截止时刻（2099-12-31 23:59:59 UTC）。与 Trae 存储层里的
# 常量同值；路由层不 import 平台内部模块，否则每接一个平台都要改这里。
_PERMANENT_UNTIL = 4102444799

# 签到按「平台 + 账号」串行：手动「签到」与定时「全部签到」可能同时命中同一个
# 号——两边都先读到「未签到」，再各自 claim。上游按自然日幂等，不会多发积分，
# 但两边都会看到「已签到」并各写一条带收入的记录，同一天的奖励就在积分收支里
# 记了两遍。锁只在**本进程**内有效；多副本部署仍靠上游幂等兜底（重复调用不会
# 多发，最多多一条 0 收入的「今日已签到」）。
_CHECKIN_LOCKS: dict[tuple[str, str], asyncio.Lock] = {}


def _checkin_lock(name: str, account_id: object) -> asyncio.Lock:
    """同一个平台账号的签到锁（进程内、按账号，不阻塞其它账号）。"""
    key = (str(name or '').strip().lower(), str(account_id or ''))
    lock = _CHECKIN_LOCKS.get(key)
    if lock is None:
        lock = _CHECKIN_LOCKS[key] = asyncio.Lock()
    return lock


def _adapter(name: str):
    adapter = get_platform(name)
    if adapter is None:
        raise HTTPException(status_code=404, detail=f'未知平台 {name!r}')
    return adapter


def _fail(exc: PlatformError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail=exc.message)


_UID_KEYS = ('uid', 'user_id', 'userId', 'id')


def _entry_uid(entry: object) -> str:
    """从导入条目里取出 uid（兼容扁平与 `{account: {...}}` 两种形状）。

    只用于「operator 不能覆盖已有账号」这条守卫：取不到就交给适配器去校验，
    不在路由层猜测平台字段的语义。
    """
    if not isinstance(entry, dict):
        return ''
    raw = entry.get('account') if isinstance(entry.get('account'), dict) else entry
    for key in _UID_KEYS:
        value = raw.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ''


@router.get('')
def list_platforms(user: dict = Depends(security.current_user)) -> dict:
    """平台能力清单（前端据此决定显示哪些按钮）。

    `ui_visible=False` 的适配器（组合这类虚拟平台）不出现在这里：它们没有
    账号页，露出来只会让人以为「这里要导入账号」。
    """
    out = []
    for adapter in all_adapters():
        if not getattr(adapter, 'ui_visible', True):
            continue
        item: dict[str, Any] = {
            'name': adapter.name,
            'label': adapter.label,
            'model_prefix': adapter.model_prefix,
            'supports_checkin': adapter.supports_checkin,
            # 能否查积分（Trae 读签到状态里的 credits；Qoder 读余额快照；
            # 基类默认实现是「不支持」）
            'supports_credits': type(adapter).credits is not PlatformAdapter.credits,
            # 能否从本机客户端一键导入（Trae 读 %APPDATA%\Trae CN 的登录态；
            # Qoder 读官方 App / CLI 的登录态）
            'supports_desktop_import': hasattr(adapter, 'import_from_desktop'),
            # 能否在网页里直接登录（Trae 本机回环回调 + refreshToken 兑换；
            # Qoder 设备授权轮询）
            'supports_web_login': bool(getattr(adapter, 'supports_web_login', False)),
            # 凭证是整段网页 Cookie：前端「手工导入」允许直接粘贴，按
            # `{cookie: '...'}` 提交（豆包 / DuMate / 灵犀）。旧后端没有这个
            # 字段，前端会退回自己的兼容名单。
            'supports_cookie_import': bool(
                getattr(adapter, 'supports_cookie_import', False)),
            # 能否直接把一段裸凭据（API Key / token）粘进来导入（按 `{key}` 提交）。
            'supports_key_import': bool(
                getattr(adapter, 'supports_key_import', False)),
            # 手工导入弹窗按「一段凭据一个输入框」渲染时的字段顺序（`key` /
            # `cookie` / `project_ak`）。空数组 = 仍用整段 JSON / Cookie 文本域。
            'import_fields': list(
                getattr(adapter, 'import_fields', ()) or ()),
            # 平台官网 / 登录入口：导入弹窗显示「打开官网」按钮。
            # `homepage_intl` 只对分版本平台有意义（Trae / Qoder / MiniMax）。
            'homepage': str(getattr(adapter, 'homepage', '') or ''),
            'homepage_intl': str(getattr(adapter, 'homepage_intl', '') or ''),
            # 账号是否分国内版 / 国际版（Trae / Qoder）：前端据此显示版本切换并按版本过滤
            'supports_realm': bool(getattr(adapter, 'realm_aware', False)),
            # 能否维护「积分消耗倍率」表（Trae：面板导入 / 导出 JSON）
            'supports_model_rates': hasattr(adapter, 'model_rates'),
            # 能否维护「模型目录」表（Trae：面板导入 / 导出 JSON）
            'supports_model_catalog': hasattr(adapter, 'model_catalog'),
            # 能否修改账号权重 / 设置强制冷却 / 提交网页登录回调。
            # 非池化平台（Qoder）没有这些能力：前端据此隐藏按钮，而不是让
            # 用户点下去才收到 400。
            'supports_weight': type(adapter).set_account_options
            is not PlatformAdapter.set_account_options,
            'supports_cooling': type(adapter).set_account_cooling
            is not PlatformAdapter.set_account_cooling,
            # 能否「仅签到」：摘掉推理流量但保留签到 / 任务（不消耗积分）。
            'supports_checkin_only': type(adapter).set_account_checkin_only
            is not PlatformAdapter.set_account_checkin_only,
            # 能否给单个账号绑定出口线路（国际站账号常需要境外出口）。
            # WorkBuddy 走 `/api/accounts/{file}/proxy`，不走这里。
            'supports_proxy': type(adapter).set_account_proxy
            is not PlatformAdapter.set_account_proxy,
            'supports_login_callback': hasattr(adapter, 'login_submit_callback'),
            # 能否用手机号 + 短信验证码登录（Loomy：验证码登录 / 微信补绑手机）
            'supports_login_code': hasattr(adapter, 'login_submit_code'),
            # 是否有「平台任务」面板（签到之外的邀请码 / 兑换码等）
            'supports_tasks': type(adapter).supports_tasks
            is not PlatformAdapter.supports_tasks,
            # 是否接入令牌自动续期（任务页据此显示「令牌续期」卡片与立即刷新）
            'supports_token_refresh': renew.supports_platform(adapter.name),
            # 能否导出账号（含明文凭据）。虚拟平台没有自己的账号文件，为 false。
            'supports_export': type(adapter).export_accounts
            is not PlatformAdapter.export_accounts,
            'account_count': 0,
        }
        try:
            item['account_count'] = len(adapter.list_accounts())
        except Exception as exc:  # noqa: BLE001 —— 单个平台坏掉不该拖垮整个列表
            item['error'] = str(exc)
        out.append(item)
    return {'platforms': out}


# ── 平台级熔断标记（组合选路会跳过这些平台）─────────────────
@router.get('/breakers')
def list_breakers(user: dict = Depends(security.current_user)) -> dict:
    """当前生效的平台熔断标记。组合选路会跳过这些平台，直到标记到期 / 解除。

    只读接口：给组合页 / 排障展示「这个平台为什么这几天一次都没被选过」。
    """
    now = time.time()
    items: list[dict] = []
    for key, entry in platformbreaker.snapshot().items():
        until = float(entry.get('until') or 0)
        if until <= now:
            continue
        platform, _, realm = str(key).partition('|')
        items.append({
            'platform': platform,
            'realm': realm,
            'until': int(until),
            'remaining_sec': max(0, int(until - now)),
            'reason': str(entry.get('reason') or ''),
            'detail': str(entry.get('detail') or ''),
        })
    items.sort(key=lambda it: it['until'])
    return {'breakers': items}


@router.delete('/{name}/breaker')
def clear_platform_breaker(name: str,
                           user: dict = Depends(security.require_admin)) -> dict:
    """手动解除某个平台（全部版本）的熔断标记。"""
    adapter = _adapter(name)
    cleared = platformbreaker.clear_platform(adapter.name)
    security.audit(user, 'clear_platform_breaker', name)
    return {'platform': name, 'cleared': bool(cleared)}


# ── 模型目录（跨平台一次取回）─────────────────────────────
@router.get('/model-catalog')
async def model_catalog(user: dict = Depends(security.current_user)) -> dict:
    """所有可见平台的模型清单，一次请求取回。

    为什么合并成一个接口：模型映射/组合的编辑界面要同时列出多个平台的模型，
    逐个平台发请求会让「打开页面」变成 N 次往返，而且任何一个平台慢都会让
    整页干等。这里**单个平台失败只记在该条的 `error` 里**——一个平台的令牌
    过期不该让整份清单变成空白。

    收录范围是 `ui_visible or combo_member`：组合的编辑页要能选 WorkBuddy
    （它没有平台下拉/账号页，只作为成员存在），其余页面拿到的仍是可见平台。

    各平台**并发**取目录并各自限时：串行等待会让打开组合页的时间等于所有
    平台耗时之和（首次拉取 / 网络超时叠加起来可达几十秒）。并发后总耗时只
    取决于最慢的那个平台，且超过上限的平台只在自己的条目上记 `error`。
    """
    adapters: list[Any] = [
        adapter for adapter in all_adapters()
        if getattr(adapter, 'ui_visible', True)
        or getattr(adapter, 'combo_member', False)
    ]

    async def _catalog_item(adapter: Any) -> dict:
        item: dict[str, Any] = {
            'name': adapter.name,
            'label': adapter.label,
            'models': [],
            # 池级权重：WorkBuddy 的账号权重在上游池里整池
            # 生效，成员权重与它不是一个口径，前端据此提示。
            'pool_weight': bool(getattr(adapter, 'pool_weight', False)),
            # 是否分版本（`traecn/x` / `traecom/x`）。组合编辑页
            # 据此决定要不要显示「版本」选择器：非分版本平台
            # 的模型名本身就是唯一名字，多一个下拉只会误导。
            'realm_aware': bool(getattr(adapter, 'realm_aware', False)),
        }
        try:
            models = await asyncio.wait_for(
                adapter.list_models(), timeout=_CATALOG_PLATFORM_TIMEOUT)
            # 组合成员按 `平台 + 裸模型名 + 版本` 保存：双区同名模型（MiniMax /
            # Qoder）在目录里是两条区域化 ID，组合要能分别选中，所以去重键必须
            # 带上版本；早先只按裸名去重会把国际版那条直接丢掉，用户无法指定
            # 成员走哪个版本。非分版本平台仍按裸名去重，保持原有清单不变。
            realm_aware = item['realm_aware']
            seen: set[tuple[str, str]] = set()
            unique: list[dict] = []
            for m in models:
                bare = str(m.get('model_name') or m.get('id') or '').strip()
                if not bare:
                    continue
                realm = (str(m.get('realm') or '').strip().lower()
                         if realm_aware else '')
                dedupe = (realm, bare)
                if dedupe in seen:
                    continue
                seen.add(dedupe)
                unique.append(m)
            item['models'] = unique
        except asyncio.TimeoutError:
            logger.warning('平台模型目录超时（%s，超过 %.0fs）',
                           adapter.name, _CATALOG_PLATFORM_TIMEOUT)
            item['error'] = f'获取模型目录超时（超过 {int(_CATALOG_PLATFORM_TIMEOUT)} 秒）'
        except PlatformError as exc:
            item['error'] = exc.message
        except Exception as exc:  # noqa: BLE001 —— 单个平台异常不拖垮整份清单
            logger.warning('平台模型目录异常（%s）: %s', adapter.name, exc)
            item['error'] = str(exc)
        return item

    out = await asyncio.gather(*(_catalog_item(adapter) for adapter in adapters))
    return {'platforms': list(out)}


# ── 平台设置（单账号并发上限 / 签到节奏）──────────────────
def _platform_overview(name: str, adapter) -> dict:
    """平台设置页顶部的「概况」数字（**全部本地读，不发上游请求**）。

    与 WorkBuddy 的「服务信息 / 账号池概况」对齐：账号总数、可调度、仅签到、
    冷却、停用，再加上已登记的积分合计与最近到期。为什么要放在设置页而不是
    只靠账号页：排查「为什么没有流量进来」时，第一眼看的就是这张卡——账号都
    进了冷却还是都被停用了，两个原因的处理方式完全不同。

    积分合计来自**快照**（最近一次成功查询登记的值），不是实时余额；
    `snapshot_at` 如实给出登记时刻，界面据此标注「已登记」。合计的单位由
    `credits_unit` 给出：Kilo / Trae 国际版的余额是美元，按积分画会差一个
    数量级；整批都是美元才标 `usd`，混合单位退回 `credits`。
    """
    out = {
        'accounts': 0, 'active': 0, 'checkin_only': 0,
        'disabled': 0, 'cooling': 0,
        'credits': None, 'credits_known': 0, 'credits_unit': 'credits',
        'snapshot_at': 0, 'next_expire_at': None,
        'error': None,
    }
    try:
        accounts = adapter.list_accounts()
    except Exception as exc:  # noqa: BLE001 —— 内置网关没起来时仍要能看设置
        logger.warning('平台概况读账号失败（%s）: %s', name, exc)
        out['error'] = str(exc)
        accounts = []
    for account in accounts:
        if not isinstance(account, dict):
            continue
        out['accounts'] += 1
        disabled = bool(account.get('disabled'))
        checkin_only = bool(account.get('checkin_only'))
        cooling = bool(account.get('cooling') or account.get('cooling_until'))
        if disabled:
            out['disabled'] += 1
        elif checkin_only:
            out['checkin_only'] += 1
        elif not cooling:
            # 冷却中的账号仍在池里，但这一轮调度不会选它；单列出来才能看出
            # 「有账号，但这一刻一个也选不了」。
            out['active'] += 1
        if cooling:
            out['cooling'] += 1
    try:
        snapshot = creditsvc.platform_snapshot_entries(name)
    except Exception as exc:  # noqa: BLE001 —— 快照文件坏了不该挡住账号概览
        logger.warning('平台概况读积分快照失败（%s）: %s', name, exc)
        return out
    rows = snapshot.get('accounts') or []
    total = 0.0
    known = 0
    usd = 0
    for row in rows:
        value = row.get('credits')
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            total += float(value)
            known += 1
            if row.get('unit') == 'usd':
                usd += 1
    out['credits_known'] = known
    # 合计的单位：整批都是美元才标 `usd`。混合单位（理论不该出现：同一平台
    # 的余额口径一致）时退回积分口径——把两种单位相加得到的数字本身没有意义，
    # 但至少不能让它冒充美元。
    if known and usd == known:
        out['credits_unit'] = 'usd'
    out['snapshot_at'] = int(snapshot.get('snapshot_at') or 0)
    if known:
        out['credits'] = int(total) if float(total).is_integer() else round(total, 2)
        out['next_expire_at'] = min(
            (int(r['next_expire_at']) for r in rows
             if isinstance(r.get('next_expire_at'), int) and r['next_expire_at'] > 0),
            default=None)
    return out


def _settings_payload(name: str, adapter=None) -> dict:
    return {
        'platform': name,
        'max_in_flight': limiter.load_limit(name),
        'limits': {'min': limiter.LIMIT_MIN, 'max': limiter.LIMIT_MAX},
        # 批量签到的并发与账号间隔（与上面的推理并发是两个口径）。
        **checkinpacing.load(name),
        # 单次请求的时间预算与平台专属开关（超时 / 换号 / 会话亲和 / 回写）。
        **runtime_settings.load(name),
        # 顶部「平台概况」卡：账号池状态 + 已登记积分（本地读，不发上游）。
        'overview': _platform_overview(name, adapter or get_platform(name)),
    }


@router.get('/{name}/settings')
def platform_settings(name: str,
                      user: dict = Depends(security.current_user)) -> dict:
    """平台级设置：单账号在途请求上限 + 批量签到节奏 + 单次请求预算 / 平台开关。"""
    return _settings_payload(name, _adapter(name))


@router.put('/{name}/settings')
def save_platform_settings(name: str, body: dict = Body(...),
                           user: dict = Depends(security.require_admin)) -> dict:
    """改平台设置（单账号并发 / 签到节奏 / 超时与换号 / 平台专属开关）。

    各部分可以分开提交：界面改签到节奏时不必把 `max_in_flight` 一起带上。
    保存后立刻让适配器丢掉缓存的信号量（`invalidate_limit`）：否则新上限要等
    适配器自己的缓存过期才生效，界面会显示「已保存但没变化」。

    `runtime_settings.save` 只认本平台支持的字段：例如 Qoder 没有换号 /
    会话亲和开关，提交了会明确 400，而不是静默忽略让界面以为保存成功。
    """
    adapter = _adapter(name)
    payload = body if isinstance(body, dict) else {}
    changes: list[str] = []
    try:
        if 'max_in_flight' in payload:
            value = limiter.save_limit(name, payload.get('max_in_flight'))
            changes.append(f'max_in_flight={value}')
            # 并非所有适配器都用到并发闸门（基类没有这个方法），取不到就跳过。
            getattr(adapter, 'invalidate_limit', lambda: None)()
        pace = checkinpacing.save(name, payload)
        runtime = runtime_settings.save(name, payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # 平台专属的「立即生效」钩子：Qoder 把协议兼容开关（工具残片 / thinking /
    # 结构化历史 / 图片 / Web 工具）映射成内置网关每次请求现读的环境变量。
    # 没有这个钩子的适配器直接跳过。
    apply_runtime = getattr(adapter, 'apply_runtime_settings', None)
    if callable(apply_runtime):
        try:
            apply_runtime(runtime)
        except Exception as exc:  # noqa: BLE001 —— 下发失败不该让保存报 500
            logger.warning('平台设置下发失败（%s）: %s', name, exc)
    changes.extend(f'{field}={pace[field]}' for field in (
        'checkin_concurrency', 'checkin_delay_min', 'checkin_delay_max')
        if payload.get(field) is not None)
    # 运行参数按能力表自动记账：新增字段（缓存 TTL / 冷却 / 协议开关…）不必
    # 回来补这个元组，审计日志也不会漏记。
    caps = runtime_settings.capabilities(name)
    changes.extend(f'{field}={runtime[field]}' for field in payload
                   if payload.get(field) is not None and caps.get(field))
    security.audit(user, 'update_platform_settings', name, ' '.join(changes))
    return _settings_payload(name, adapter)


# ── 账号 ────────────────────────────────────────────────
@router.get('/{name}/accounts')
async def list_accounts(name: str,
                        user: dict = Depends(security.current_user)) -> dict:
    adapter = _adapter(name)
    return {'platform': name, 'accounts': adapter.list_accounts()}


@router.get('/{name}/accounts/export')
async def export_accounts(name: str,
                          user: dict = Depends(security.require_session_admin)) -> dict:
    """导出本平台账号（**含明文凭据**），格式与导入接口一致。

    为什么单独一个接口、且只给会话管理员：账号列表刻意脱敏，但迁移需要完整
    凭据。导出的文档是 `{format, version, exportedAt, count, accounts}`，
    直接把 `accounts` 交给 `POST /accounts/import` 就能回灌。

    Qoder 的账号在内置网关里，适配器会走网关的 `/accounts/export`；其余平台
    直接读自己的账号目录。两者都只在这里被允许返回明文。
    """
    adapter = _adapter(name)
    exporter = getattr(adapter, 'export_accounts', None)
    if type(adapter).export_accounts is PlatformAdapter.export_accounts:
        raise HTTPException(status_code=400,
                            detail=f'{adapter.label} 不支持导出账号')
    # 读盘 / 调网关都是同步工作，放进线程避免堵住事件循环。
    accounts = await asyncio.to_thread(exporter)
    security.audit(user, 'export_platform_accounts', name,
                   f'count={len(accounts)}')
    return {
        'format': f'{name}-accounts',
        'version': 1,
        'exportedAt': datetime.now(timezone.utc).isoformat(),
        'count': len(accounts),
        'accounts': accounts,
    }


@router.post('/{name}/accounts/import')
async def import_accounts(
    name: str,
    payload: dict = Body(...),
    user: dict = Depends(security.require_session_account_adder),
) -> dict:
    """导入账号。接受单个对象，或 `{accounts: [...]}` 批量。

    单个失败不中断整批：返回 `imported` 与 `failed` 两段，界面上能逐条看到
    哪一个是格式问题——这比整批 400 更有用（批量导入时用户往往一次贴几十个）。
    """
    adapter = _adapter(name)
    if isinstance(payload.get('accounts'), list):
        entries = payload['accounts']
    else:
        entries = [payload]
    # operator（只读 + 添加账号）只能加新号。重复 uid 若直接交给适配器，
    # Trae / Qoder 会把它当成「更新」并覆盖已有凭据——那属于管理员操作。
    existing_uids: set[str] = set()
    if not security.is_admin(user):
        try:
            existing_uids = {str(a.get('uid') or '') for a in adapter.list_accounts()}
        except Exception:  # noqa: BLE001 —— 读列表失败不阻断导入，交给适配器报错
            logger.warning('读取既有账号列表失败，跳过重复检查 platform=%s', name)
    imported: list[dict] = []
    failed: list[dict] = []
    for entry in entries:
        uid = _entry_uid(entry)
        if uid and uid in existing_uids:
            failed.append({'error': '账号已存在，未覆盖', 'code': 'account_exists'})
            continue
        try:
            # 放到线程里：Loomy 的「手机号 + 密码」导入会在这一步同步登录上游，
            # 在 async 路由里直接跑会堵住整个事件循环（其它平台的导入是纯文件
            # 操作，放进线程也没有副作用）。
            imported.append(await asyncio.to_thread(adapter.import_account, entry))
        except PlatformError as exc:
            failed.append({'error': exc.message, 'code': exc.code})
        except ValueError as exc:
            failed.append({'error': str(exc), 'code': 'invalid_account'})
    if imported:
        # 新账号可能带着积分进来：把该平台的熔断标记与连续失败计数作废，
        # 下一个请求立刻能用上新号，而不是等标记到期。
        platformbreaker.clear_platform(name)
    return {'platform': name, 'imported': imported, 'failed': failed}


@router.post('/{name}/accounts/import-desktop')
async def import_from_desktop(name: str, realm: str | None = Query(None),
                              user: dict = Depends(security.require_session_account_adder)) -> dict:
    """从本机客户端一键导入（Trae：读 `%APPDATA%\\Trae CN` 里已登录的账号；
    Qoder：读官方桌面 App 与 CLI 的登录态，双区一起导入；Loomy：读
    `C:\\Users\\Public\\Loomy` 下各安装的会话文件；DevEco：读官方 CLI
    （`devecocli auth login`）加密保存的 jwtToken）。

    凭据只从磁盘进内存、再落到本平台的账号目录；接口返回的是**脱敏后**的
    账号结构，和手工导入完全一致。
    """
    adapter = _adapter(name)
    importer = getattr(adapter, 'import_from_desktop', None)
    if importer is None:
        raise HTTPException(status_code=400,
                            detail=f'{adapter.label} 不支持从本机客户端导入')
    # 放进线程：扫盘、解密、询问内置网关都是同步工作，别堵住事件循环。
    return await asyncio.to_thread(importer, realm=realm)


@router.post('/{name}/login/start')
async def login_start(name: str, body: dict | None = Body(None),
                      user: dict = Depends(security.require_session_account_adder)) -> dict:
    """发起「网页登录」：返回授权 URL，前端打开浏览器后轮询结果。

    Trae 走本机回环回调：回调服务由**后端**在 `127.0.0.1` 随机端口上临时起
    一个（授权页要求 `auth_callback_url` 严格是
    `http://127.0.0.1:<port>/authorize`），所以面板后端必须和浏览器在同一台
    机器上。Qoder 走设备授权轮询，只有授权 URL，不需要回调。DevEco 的授权页
    与 POST 回调都由面板中继转发（见 `platforms/deveco/relay.py`），远程部署
    时浏览器也不需要直连服务器回环端口。
    """
    adapter = _adapter(name)
    starter = getattr(adapter, 'login_start', None)
    if starter is None:
        raise HTTPException(status_code=400,
                            detail=f'{adapter.label} 不支持网页登录')
    realm = str((body or {}).get('realm') or 'cn').strip().lower()
    mode = str((body or {}).get('mode') or 'qr').strip().lower()
    try:
        # `mode` 目前只有 Loomy 用（qr / sms）。Trae / Qoder 的 start 不认识它，
        # 按签名判断再传，避免为「统一签名」去改另外两个平台。
        if 'mode' in inspect.signature(starter).parameters:
            out = starter(realm=realm, mode=mode)
        else:
            out = starter(realm=realm)
    except PlatformError as exc:
        raise _fail(exc) from exc
    security.audit(user, 'platform_login_start', name, f'{realm}/{mode}')
    return {'platform': name, **out}


@router.get('/{name}/login/poll')
def login_poll(name: str, login_id: str = Query(...),
               user: dict = Depends(security.require_session_account_adder)) -> dict:
    """查询网页登录状态：`pending` / `exchanging` / `success` / `error` / `expired`。"""
    adapter = _adapter(name)
    poller = getattr(adapter, 'login_poll', None)
    if poller is None:
        raise HTTPException(status_code=400,
                            detail=f'{adapter.label} 不支持网页登录')
    try:
        return {'platform': name, **poller(login_id)}
    except PlatformError as exc:
        raise _fail(exc) from exc


@router.post('/{name}/login/{login_id}/callback')
async def login_callback(name: str, login_id: str,
                         body: dict | None = Body(None),
                         user: dict = Depends(security.require_session_account_adder)) -> dict:
    """提交回调地址，完成一次网页登录。

    授权页只允许回调 `http://127.0.0.1:<port>/authorize`，远程部署时浏览器
    访问不到服务器上的回环地址。用户把地址栏里的完整链接粘贴回来，后端按
    同一套规则校验 `loginTraceID` 并兑换 `refreshToken`。
    """
    adapter = _adapter(name)
    submitter = getattr(adapter, 'login_submit_callback', None)
    if submitter is None:
        raise HTTPException(status_code=400,
                            detail=f'{adapter.label} 不支持网页登录')
    callback = str((body or {}).get('url') or '').strip()
    try:
        # 兑换 code 是一次同步的上游登录：放进线程，别让整页请求卡住事件循环。
        out = await asyncio.to_thread(submitter, login_id, callback)
    except PlatformError as exc:
        raise _fail(exc) from exc
    security.audit(user, 'platform_login_callback', name, login_id)
    return {'platform': name, **out}


# ── DevEco 登录中继（见 server/platforms/deveco/relay.py）──────────
@relay_router.get('/api/platforms/deveco/login/relay/{login_id}/entry')
def deveco_relay_entry(login_id: str, request: Request,
                       k: str = Query('')) -> Response:
    from ..platforms.deveco import relay as deveco_relay  # noqa: PLC0415
    return deveco_relay.entry(login_id, k, request)


@relay_router.get('/api/platforms/deveco/login/relay/{login_id}/finish')
def deveco_relay_finish(login_id: str) -> Response:
    from ..platforms.deveco import relay as deveco_relay  # noqa: PLC0415
    return deveco_relay.finish(login_id)


@relay_router.api_route('/cb/{port}/callback', methods=['GET', 'POST'])
async def deveco_relay_callback(port: int, request: Request) -> Response:
    from ..platforms.deveco import relay as deveco_relay  # noqa: PLC0415
    return await deveco_relay.callback(port, request)


async def _deveco_relay_proxy(request: Request) -> Response:
    from ..platforms.deveco import relay as deveco_relay  # noqa: PLC0415
    session = deveco_relay.session_from_request(request)
    if session is None:
        return Response('403 Forbidden: invalid relay session', status_code=403,
                        media_type='text/plain; charset=utf-8')
    return await deveco_relay._proxy_request(request, session)


def _register_relay_proxy_routes() -> None:
    from ..platforms.deveco.relay import PREFIX_ROUTES  # noqa: PLC0415
    methods = ['GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS']
    seen: set[str] = set()
    for prefix, _base in PREFIX_ROUTES:
        clean = prefix.rstrip('/')
        for path in (clean, clean + '/{tail:path}'):
            if path in seen:
                continue
            seen.add(path)
            relay_router.add_api_route(
                path, _deveco_relay_proxy, methods=methods,
                include_in_schema=False)


_register_relay_proxy_routes()


@router.post('/{name}/login/{login_id}/send-code')
async def login_send_code(name: str, login_id: str,
                          body: dict | None = Body(None),
                          user: dict = Depends(security.require_session_account_adder)) -> dict:
    """下发短信验证码（Loomy：验证码登录 / 微信未绑手机时的补绑）。

    发短信是一次同步上游调用（还可能触发平台风控限流），放进线程执行；
    同会话 60 秒内只能发一次，由登录状态机在内存里挡。
    """
    adapter = _adapter(name)
    sender = getattr(adapter, 'login_send_code', None)
    if sender is None:
        raise HTTPException(status_code=400,
                            detail=f'{adapter.label} 不支持短信验证码登录')
    phone = str((body or {}).get('phone') or '').strip()
    try:
        out = await asyncio.to_thread(sender, login_id, phone)
    except PlatformError as exc:
        raise _fail(exc) from exc
    security.audit(user, 'platform_login_send_code', name, login_id)
    return {'platform': name, **out}


@router.post('/{name}/login/{login_id}/code')
async def login_submit_code(name: str, login_id: str,
                            body: dict | None = Body(None),
                            user: dict = Depends(security.require_session_account_adder)) -> dict:
    """提交短信验证码：验证码登录，或微信 `bind=0` 时的手机号绑定。

    成功返回的会话里带刚落盘的账号；失败时验证码错误次数 +1，连续 5 次作废。
    """
    adapter = _adapter(name)
    submitter = getattr(adapter, 'login_submit_code', None)
    if submitter is None:
        raise HTTPException(status_code=400,
                            detail=f'{adapter.label} 不支持短信验证码登录')
    code = str((body or {}).get('code') or '').strip()
    try:
        out = await asyncio.to_thread(submitter, login_id, code)
    except PlatformError as exc:
        raise _fail(exc) from exc
    security.audit(user, 'platform_login_submit_code', name, login_id)
    return {'platform': name, **out}


@router.delete('/{name}/login/{login_id}')
async def login_cancel(name: str, login_id: str,
                       user: dict = Depends(security.require_session_account_adder)) -> dict:
    adapter = _adapter(name)
    canceller = getattr(adapter, 'login_cancel', None)
    if canceller is None:
        raise HTTPException(status_code=400,
                            detail=f'{adapter.label} 不支持网页登录')
    return {'platform': name, 'cancelled': bool(canceller(login_id))}


@router.patch('/{name}/accounts/{account_id}')
async def update_account_options(name: str, account_id: str, body: dict = Body(...),
                                 user: dict = Depends(security.require_admin)) -> dict:
    """修改账号级调度参数（权重 / 临时冻结 / 仅签到 / 出口线路）。

    适配器负责校验与落库；未覆盖对应能力的平台会由基类抛明确的「不支持」
    （400），交给 `_fail` 原样回给界面 —— 这里不判断「平台是否支持」，
    否则同一份能力判断要写两遍。
    """
    adapter = _adapter(name)
    payload = body if isinstance(body, dict) else {}
    weight = payload.get('weight')
    has_disabled = 'disabled' in payload
    disabled = payload.get('disabled')
    has_checkin_only = 'checkin_only' in payload
    checkin_only = payload.get('checkin_only')
    has_proxy = 'proxy' in payload
    proxy = payload.get('proxy')
    reason = str(payload.get('reason') or '')
    if (weight is None and not has_disabled and not has_checkin_only
            and not has_proxy):
        raise HTTPException(status_code=400, detail='没有要修改的项')
    if has_disabled and not isinstance(disabled, bool):
        raise HTTPException(status_code=400, detail='disabled 必须是布尔值')
    if has_checkin_only and not isinstance(checkin_only, bool):
        raise HTTPException(status_code=400, detail='checkin_only 必须是布尔值')
    if has_proxy:
        if not isinstance(proxy, str):
            raise HTTPException(status_code=400, detail='proxy 必须是线路名字符串')
        # 与 WorkBuddy 账号页同一套校验：线路必须存在且启用（空串 = 跟随号池，
        # `__direct__` = 强制直连）。在这里拦下，免得落盘一个永远解析不了的线路。
        try:
            config.account_proxy({'proxy': proxy.strip()})
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    if has_disabled and has_checkin_only and disabled and checkin_only:
        # 两种状态互斥：完全停用会连签到一起停，和「仅签到」不能同时成立。
        raise HTTPException(status_code=400,
                            detail='disabled 与 checkin_only 不能同时为 true')
    try:
        account: dict | None = None
        # 顺序：先写完全停用，再写「仅签到」——但停用为真时不再单独写后者。
        # 两者互斥，停用必须赢；反过来（先仅签到、后停用）在 Qoder 上会让
        # 「恢复启用」把刚设好的仅签到位又抹掉，等于什么都没做。
        if has_disabled:
            account = adapter.set_account_disabled(account_id, disabled, reason)
        if has_checkin_only and not (has_disabled and disabled):
            account = adapter.set_account_checkin_only(account_id, checkin_only)
        if weight is not None:
            account = adapter.set_account_options(account_id, weight=weight)
        if has_proxy:
            account = adapter.set_account_proxy(account_id, proxy.strip())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PlatformError as exc:
        raise _fail(exc) from exc
    security.audit(
        user,
        'update_account_disabled' if has_disabled and weight is None and not has_checkin_only
        else 'update_account_checkin_only' if has_checkin_only and weight is None and not has_disabled
        else 'update_account_options',
        f'{name}/{account_id}',
        ' '.join(part for part in (
            f'weight={weight}' if weight is not None else '',
            f'disabled={disabled}' if has_disabled else '',
            f'checkin_only={checkin_only}' if has_checkin_only else '',
            f'proxy={proxy}' if has_proxy else '',
        ) if part),
    )
    return {'platform': name, 'account': account}


def _cooldown_until(payload: dict) -> float:
    """把界面传来的三种写法归一成截止时刻（epoch 秒）。"""
    if payload.get('permanent') is True:
        return float(_PERMANENT_UNTIL)
    duration = payload.get('duration_seconds')
    if duration not in (None, ''):
        try:
            seconds = float(duration)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail='冷却时长必须是数字') from exc
        if not (seconds > 0) or seconds > _PERMANENT_UNTIL - time.time():
            raise HTTPException(status_code=400, detail='冷却时长不合法')
        return time.time() + seconds
    until = payload.get('until')
    if isinstance(until, (int, float)) and not isinstance(until, bool):
        return float(until)
    text = str(until or '').strip()
    if text:
        try:
            parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail='冷却截止时间格式不正确') from exc
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    raise HTTPException(status_code=400, detail='缺少冷却时长或截止时间')


@router.post('/{name}/accounts/{account_id}/cooling')
async def set_account_cooling(name: str, account_id: str,
                              body: dict = Body(...),
                              user: dict = Depends(security.require_admin)) -> dict:
    """给账号设置强制冷却（定时 / 永久），期间不会被调度。"""
    adapter = _adapter(name)
    payload = body if isinstance(body, dict) else {}
    until = _cooldown_until(payload)
    if until <= time.time():
        raise HTTPException(status_code=400, detail='冷却截止时间必须在未来')
    reason = str(payload.get('reason') or '')
    try:
        account = adapter.set_account_cooling(account_id, until, reason)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PlatformError as exc:
        raise _fail(exc) from exc
    security.audit(user, 'set_account_cooling', f'{name}/{account_id}',
                   f'until={int(until)}')
    return {'platform': name, 'account': account}


@router.delete('/{name}/accounts/{account_id}/cooling')
async def clear_account_cooling(name: str, account_id: str,
                                user: dict = Depends(security.require_admin)) -> dict:
    """立即解除强制冷却。"""
    adapter = _adapter(name)
    try:
        account = adapter.clear_account_cooling(account_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PlatformError as exc:
        raise _fail(exc) from exc
    # 手动解冷却 = 用户认为这个平台可以再试：一并解除平台级熔断。
    platformbreaker.clear_platform(name)
    security.audit(user, 'clear_account_cooling', f'{name}/{account_id}')
    return {'platform': name, 'account': account}


@router.delete('/{name}/accounts/{account_id}')
async def delete_account(name: str, account_id: str,
                         user: dict = Depends(security.require_session_admin)) -> dict:
    adapter = _adapter(name)
    try:
        removed = adapter.delete_account(account_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not removed:
        raise HTTPException(status_code=404, detail='账号不存在')
    # 快照不是审计日志：账号都删了，留着登记值只会让对账汇总虚高。
    creditsvc.forget_platform(name, account_id)
    return {'platform': name, 'deleted': account_id}


@router.post('/{name}/accounts/{account_id}/refresh')
async def refresh_account(name: str, account_id: str,
                          force: bool = Query(False),
                          user: dict = Depends(security.require_admin)) -> dict:
    adapter = _adapter(name)
    try:
        account = await adapter.refresh_account(account_id, force=force)
    except PlatformError as exc:
        raise _fail(exc) from exc
    # 续期成功说明凭据仍有效：让该平台立刻重新参与组合选路。
    platformbreaker.clear_platform(name)
    return {'platform': name, 'account': account}


@router.post('/{name}/accounts-refresh')
async def refresh_all_accounts(name: str,
                               force: bool = Query(True),
                               user: dict = Depends(security.require_admin)) -> dict:
    """把该平台的全部账号刷一遍（平台任务页的「立即刷新令牌」）。

    `force=True`：不看剩余寿命，逐个轮换——用户显式点了「立即刷新」，在
    这里再按窗口筛一遍只会让人以为按钮没反应。没有续期能力的平台返回 400，
    不做「刷了 0 个」的假动作。
    """
    stats = await renew.refresh_platform(name, force=force)
    if stats is None:
        raise HTTPException(status_code=400, detail=f'{name} 没有令牌续期能力')
    # 批量续期成功同样视为「平台恢复」，解除组合侧的熔断标记。
    platformbreaker.clear_platform(name)
    security.audit(user, 'refresh_platform_tokens', name)
    return {'platform': name, **stats}


@router.get('/{name}/accounts/{account_id}/usage')
async def account_usage(name: str, account_id: str,
                        user: dict = Depends(security.current_user)) -> dict:
    adapter = _adapter(name)
    try:
        return {'platform': name, 'usage': await adapter.usage(account_id)}
    except PlatformError as exc:
        raise _fail(exc) from exc


def _with_last_platform_credits(name: str, item: dict) -> dict:
    """查询失败时附上「上次登记」的值、时刻与到期明细，让界面能如实显示旧数据。

    只回余额会让「有效期」这一列在失败的一瞬间整块消失，用户会以为是上游
    把到期的包清零了；把登记时的 `expires` / `next_expire_at` 一起带回来，
    界面照常画倒计时，只是标注成「上次登记」。
    """
    last = creditsvc.platform_snapshot_entry(name, str(item.get('uid') or ''))
    if last:
        item['last_credits'] = last['credits']
        item['last_registered_at'] = last['registered_at']
        if last.get('unit'):
            # 美元余额（Kilo / Trae 国际版）回退旧值时也要保留单位，否则界面
            # 会把 `$12.34` 画成「12 积分」。
            item['unit'] = last['unit']
        if last.get('expires'):
            item['last_expires'] = last['expires']
        if last.get('next_expire_at'):
            item['last_next_expire_at'] = last['next_expire_at']
    return item


@router.get('/{name}/credits')
async def list_credits(name: str,
                       user: dict = Depends(security.current_user)) -> dict:
    """全部账号的积分余额（一次请求）。

    为什么要批量：余额是列表里的一列，逐个账号请求会让「打开页面」变成 N 次
    往返。单个账号失败只记进该条，不影响其他账号——某个号的令牌过期了，
    不该让整张表都显示「—」。

    成功的一条会**登记快照**（`credits_snapshot_platforms`，与 WorkBuddy 的
    快照分开存）：Trae 只有 60 秒内存缓存、Qoder 的快照在内置网关里，面板重启
    或上游查询失败后就什么都看不到。登记后失败时能回一个明确标注时间的旧值。

    只读能力，`current_user` 即可（与账号列表、用量弹窗同档）。
    """
    adapter = _adapter(name)
    accounts = adapter.list_accounts()
    semaphore = asyncio.Semaphore(_CREDITS_CONCURRENCY)

    async def run(uid: str) -> dict:
        async with semaphore:
            try:
                out = await adapter.credits(uid)
            except PlatformError as exc:
                return {'uid': uid, 'error': exc.message, 'code': exc.code}
            except Exception as exc:  # noqa: BLE001 —— 单个账号异常不该拖垮整张表
                logger.warning('平台积分查询异常（%s/%s）: %s', name, uid, exc)
                return {'uid': uid, 'error': str(exc), 'code': 'exception'}
        # 适配器可能把缓存里的同一个 dict 交出来（Trae 的 60 秒 TTL），复制一份
        # 再加字段，避免把 `registered_at` 写进缓存、下次读出旧时刻。
        item = dict(out) if isinstance(out, dict) else {}
        item.setdefault('uid', uid)
        return item

    items = list(await asyncio.gather(*(run(str(a.get('uid') or '')) for a in accounts)))
    # 一批查询只读改写快照一次：逐个登记会让这份 JSON 被读改写 N 次。
    # 传整条结果（而不只是 credits），快照才会同时留下到期明细；纯数字的旧调用
    # 仍然兼容（`record_platform_balances` 会当成没有到期信息）。
    at = creditsvc.record_platform_balances(
        name, {str(item.get('uid') or ''): item for item in items})
    for item in items:
        value = item.get('credits')
        if at is not None and isinstance(value, (int, float)) \
                and not isinstance(value, bool):
            item['registered_at'] = at
        else:
            # 抛异常，或适配器正常返回但带 error（Qoder 没有网关侧快照）：
            # 退到面板登记过的上次数值，由界面标成旧值。
            _with_last_platform_credits(name, item)
    return {'platform': name, 'credits': items}


@router.get('/{name}/credits-snapshot')
def platform_credits_snapshot(name: str,
                              include_inactive: bool = Query(False),
                              user: dict = Depends(security.current_user)) -> dict:
    """已登记的平台余额快照（只读，**不触发任何上游查询**）。

    与 `/api/accounts/credits-snapshot` 同一定位：给看板 / 对账脚本一个
    「最近一次看到的余额 + 登记时刻」。区别是账号来自该平台自己的存储，
    而 WorkBuddy 那份来自上游账号池。

    默认只返回**还能被调度**的账号（`disabled=false`）；停用账号传
    `include_inactive=true` 一并返回，每行带 `active=false`。账号已删除的
    登记值不再下发（删号路径已清理，这里兜住升级前的残留）。

    账号列表读不到时（内置网关没起来 / 凭据目录不可读）**不报 500**：照常返回
    已登记的数值，只是不带 `active` 标记，并给出 `accounts_unavailable`。这正是
    对账脚本最需要旧值的时候。
    """
    adapter = _adapter(name)
    payload = creditsvc.platform_snapshot_entries(name)
    try:
        accounts = adapter.list_accounts()
    except Exception as exc:  # noqa: BLE001 —— 见 docstring：读不到账号不该挡住旧值
        logger.warning('平台积分快照读账号列表失败（%s）: %s', name, exc)
        rows = payload['accounts']
        return {
            'platform': payload['platform'],
            'snapshot_at': payload['snapshot_at'],
            'count': len(rows),
            'total_registered': payload['count'],
            'accounts': rows,
            'accounts_unavailable': str(exc),
        }
    local = {str(a.get('uid') or ''): a for a in accounts if isinstance(a, dict)}
    rows: list[dict] = []
    for row in payload['accounts']:
        info = local.get(row['uid'])
        if info is None:
            continue
        row['known'] = True
        # 「仅签到」账号不进推理选号池，按「不参与调度」处理；传
        # include_inactive 时仍能看到它的余额。
        row['active'] = not bool(info.get('disabled')) \
            and not bool(info.get('checkin_only'))
        if row['active'] or include_inactive:
            rows.append(row)
    return {
        'platform': payload['platform'],
        'snapshot_at': max((r['registered_at'] or 0 for r in rows), default=0),
        'count': len(rows),
        'total_registered': payload['count'],
        'accounts': rows,
    }


# ── 任务 ────────────────────────────────────────────────
def _db_realm(account: dict) -> str:
    """平台账号的 realm → 签到记录 / 统计口径（`cn` / `global`）。

    平台内部用 `cn` / `intl` 或 `cn` / `global` 两套词，签到记录统一落
    `cn` / `global`，与 `usage_daily`、`request_logs` 的 realm 列同口径。
    """
    realm = str((account or {}).get('realm') or '').strip().lower()
    return 'global' if realm in ('intl', 'global') else 'cn'


def _log_platform_checkin(name: str, account: dict, result: dict,
                          source: str) -> None:
    """把平台签到结果写进统一的签到记录，供平台页与积分收支使用。

    平台签到由本端路由触发，上游不会替我们落日志——不写这一条，平台页的
    「签到记录」与看板的「积分收入」就都拿不到数据。`earned_credit` 是平台
    适配器算出的**实际到账差额**（Trae / Qoder 都给了），不是签到奖池的
    理论值，所以可以直接作为收入记账。
    """
    account = account if isinstance(account, dict) else {}
    result = result if isinstance(result, dict) else {}
    uid = str(account.get('uid') or '')
    if not uid:
        return
    ok = bool(result.get('ok'))
    credits = max(0, int(result.get('earned_credit') or 0))
    realm = _db_realm(account)
    db.add_checkin_log(
        uid,
        str(account.get('nickname') or ''),
        source,
        ok,
        # 平台结果没有统一的数字错误码；字符串码留给 message，不硬塞进 code
        result.get('code') if isinstance(result.get('code'), int) else None,
        str(result.get('message') or ''),
        kind='checkin',
        platform=name,
        realm=realm,
        credits=credits,
    )
    # 同一条签到也写进 task_logs：平台任务页的「自动任务与积分记录」读的是
    # 这张表。只写 checkin_logs 的话，平台页能看到签到记录，却看不到对应的
    # 任务类型、积分收益与按类型汇总（用户反馈的「平台任务页没有自动任务与
    # 积分记录」）。platform 列把它与 WorkBuddy 的采集行隔离开。
    #
    # 失败留一行同样重要：签到失败时「没有记录」与「签了但没成功」在界面上
    # 必须能区分。credits 只在成功时计入，失败行不虚构收益。
    now = int(time.time())
    message = str(result.get('message') or '').strip() or ('签到成功' if ok else '签到失败')
    try:
        db.add_task_logs([{
            'ts': now,
            'uid': uid,
            'kind': 'checkin',
            'level': ('credit' if ok and credits else 'ok') if ok else 'error',
            'credits': credits if ok else 0,
            'message': message,
            'platform': str(name).strip().lower(),
            'realm': realm,
            'dedup_key': f'platform-checkin:{name}:{uid}:{source}:{now}',
        }])
    except Exception as exc:  # noqa: BLE001
        logger.warning('写平台签到任务记录失败（%s/%s）: %s', name, uid, exc)


@router.post('/{name}/accounts/{account_id}/checkin')
async def checkin(name: str, account_id: str,
                  body: dict | None = Body(None),
                  user: dict = Depends(security.require_admin)) -> dict:
    """执行一次签到。

    `body.captcha_param`（可选）：小浣熊 1.3.0+ 的显式领取需要阿里云滑块，
    无头环境过不了；用户在官方客户端过完滑块后可以把 `captcha_param` 提交进来，
    服务端立刻 prepare + claim 一次。其它平台忽略该字段。
    """
    adapter = _adapter(name)
    # 直接调用（测试 / 内部）时 `body` 可能是 FastAPI 的默认 `Body` 对象，
    # 不一定是 dict；统一归一，避免 AttributeError。
    payload = body if isinstance(body, dict) else {}
    captcha = str(payload.get('captcha_param')
                  or payload.get('captchaParam') or '').strip()
    try:
        # 只为拿昵称 / 版本写签到记录；列表失败不应挡在签到前面（签到本身
        # 会给出真正的错误），记录里缺这些字段也能落库。
        account = next((a for a in adapter.list_accounts()
                        if str(a.get('uid') or '') == str(account_id or '')),
                       {'uid': str(account_id or '')})
    except Exception:  # noqa: BLE001
        # 列表读不到时至少保住 uid：`_log_platform_checkin` 见 uid 为空会直接
        # 返回，那这条签到就白签了（积分收支里也看不到）。昵称 / 版本缺失无妨。
        account = {'uid': str(account_id or '')}
    try:
        async with _checkin_lock(name, account_id):
            # 只有平台自己接受 `captcha_param` 时才透传；其它平台照常无参签到。
            accepts_captcha = 'captcha_param' in inspect.signature(
                adapter.checkin).parameters
            if captcha and accepts_captcha:
                result = await adapter.checkin(account_id,
                                               captcha_param=captcha)
            else:
                result = await adapter.checkin(account_id)
            _log_platform_checkin(name, account, result, 'platform-manual')
            # 签到确实到账后，只清除该账号的积分耗尽冷却；手动冻结 / 风控等
            # 其它冷却不动。
            maybe_clear_credit_cooling(adapter, account_id, result)
    except PlatformError as exc:
        _log_platform_checkin(name, account, {'ok': False, 'message': exc.message},
                              'platform-manual')
        raise _fail(exc) from exc
    return {'platform': name, 'result': result}


@router.post('/{name}/checkin-all')
async def checkin_all(name: str,
                      user: dict = Depends(security.require_admin)) -> dict:
    """对全部账号执行签到。

    单个账号失败只记进结果，不影响其他账号——批量任务里一个坏号让整批回滚
    是反直觉的，而且用户没法知道到底哪个号有问题。

    节奏按平台设置（`checkinpacing.py`）：并发上限默认 1，相邻两个账号的
    **开始时刻**默认间隔 8–25 秒（Trae 默认 25–30 秒，同一出口太密会被上游
    静默丢弃）。先占并发名额再等间隔，避免间隔结束后排队账号同时开跑；
    间隔为 0 时退化为「只受并发上限约束」的旧行为。
    """
    adapter = _adapter(name)
    pace = checkinpacing.load(name)
    # 临时冻结的账号不参与批量任务：这就是「冻结」与「只冷却调度」的区别，
    # 界面文案也按这个口径写给用户。
    accounts = [a for a in adapter.list_accounts() if not a.get('disabled')]
    # 平台可以声明「哪些账号根本没得签」（Discovery：纯 API Key 账号没有控制台
    # Token）。把它们记成失败会让每日任务天天报错，所以直接跳过。
    eligible = getattr(adapter, 'checkin_eligible', None)
    if callable(eligible):
        accounts = [a for a in accounts if eligible(a)]
    semaphore = asyncio.Semaphore(pace['checkin_concurrency'])
    pacer = checkinpacing.StartPacer(pace['checkin_delay_min'],
                                     pace['checkin_delay_max'])

    async def run(account: dict) -> dict:
        account_id = str(account.get('uid') or '')
        async with semaphore:
            await pacer.wait()
            # 账号锁放在并发名额之内：一个号被手动签到时，批量这一路等它签完
            # 再问状态，第二路会拿到「今日已签到」、收入记 0，不会重复入账。
            async with _checkin_lock(name, account_id):
                try:
                    result = await adapter.checkin(account_id)
                    _log_platform_checkin(name, account, result, 'platform-batch')
                    maybe_clear_credit_cooling(adapter, account_id, result)
                    return {'uid': account_id, 'ok': bool(result.get('ok')),
                            'message': result.get('message') or '', 'result': result}
                except PlatformError as exc:
                    _log_platform_checkin(
                        name, account,
                        {'ok': False, 'message': exc.message}, 'platform-batch')
                    return {'uid': account_id, 'ok': False, 'message': exc.message,
                            'code': exc.code}
                except Exception as exc:  # noqa: BLE001
                    logger.warning('平台签到异常（%s/%s）: %s', name, account_id, exc)
                    _log_platform_checkin(
                        name, account,
                        {'ok': False, 'message': str(exc)}, 'platform-batch')
                    return {'uid': account_id, 'ok': False, 'message': str(exc),
                            'code': 'exception'}

    results = await asyncio.gather(*(run(a) for a in accounts))
    return {'platform': name, 'total': len(results),
            'ok': sum(1 for r in results if r.get('ok')), 'results': results}


# ── 平台任务（邀请码 / 兑换码 / 签到状态）──────────────────
#
# 与签到同一档权限：这些动作都直接改上游账号的福利状态（绑邀请码是一次性
# 的，绑错无法解绑），所以读状态用 `current_user`、执行动作用 `require_admin`。
def _tasks_adapter(name: str):
    adapter = _adapter(name)
    if type(adapter).supports_tasks is PlatformAdapter.supports_tasks:
        raise HTTPException(status_code=400,
                            detail=f'{adapter.label} 不支持平台任务')
    return adapter


@router.get('/{name}/accounts/{account_id}/tasks')
async def task_status(name: str, account_id: str,
                      user: dict = Depends(security.current_user)) -> dict:
    """账号的任务状态：激活情况 + 上次同步的签到 / 邀请码缓存。

    只读：**不会**顺手签到（那是一次真实的写操作，打开页面不该替用户领奖）。
    """
    adapter = _tasks_adapter(name)
    try:
        return {'platform': name, 'task': await adapter.task_status(account_id)}
    except PlatformError as exc:
        raise _fail(exc) from exc


@router.post('/{name}/accounts/{account_id}/tasks/{action}')
async def run_task(name: str, account_id: str, action: str,
                   body: dict | None = Body(None),
                   user: dict = Depends(security.require_admin)) -> dict:
    """执行任务动作：`checkin` / `bind_invite` / `redeem` / `complete_task`。

    `complete_task` 是「领取某个新手任务奖励」（Loomy），body 用 `{task_id}`。
    `checkin` 与 `/checkin` 共用同一把账号锁：两路并发命中同一个号时，
    后到的一路会读到「今日已签到」、收入记 0，不会重复入账。
    """
    adapter = _tasks_adapter(name)
    body = body or {}
    action_key = str(action).strip().lower()
    try:
        if action_key in ('checkin', 'sync'):
            async with _checkin_lock(name, account_id):
                result = await adapter.run_task(account_id, action, **body)
            if isinstance(result, dict) and (
                    action_key == 'checkin'
                    or str(result.get('action') or '').strip().lower()
                    != 'sync'):
                maybe_clear_credit_cooling(adapter, account_id, result)
        else:
            result = await adapter.run_task(account_id, action, **body)
    except PlatformError as exc:
        raise _fail(exc) from exc
    security.audit(user, 'run_platform_task', name,
                   f'{account_id}:{action}')
    return {'platform': name, 'action': action, 'task': result}


# ── 模型 ────────────────────────────────────────────────
@router.get('/{name}/models')
async def list_models(name: str, refresh: bool = Query(False),
                      user: dict = Depends(security.current_user)) -> dict:
    adapter = _adapter(name)
    try:
        models = await adapter.list_models(refresh=refresh)
    except PlatformError as exc:
        raise _fail(exc) from exc
    return {'platform': name, 'models': models}


# ── 积分消耗倍率（Trae）────────────────────────────────────
def _rates_adapter(name: str):
    adapter = _adapter(name)
    if not hasattr(adapter, 'model_rates'):
        raise HTTPException(status_code=400,
                            detail=f'{adapter.label} 不支持维护积分倍率')
    return adapter


@router.get('/{name}/model-rates')
def get_model_rates(name: str,
                    user: dict = Depends(security.current_user)) -> dict:
    """当前生效的倍率表（导入 > 客户端快照 > 内置默认值）。

    只读信息，`current_user` 即可——它和模型目录是同一档。
    """
    adapter = _rates_adapter(name)
    return {'platform': name, **adapter.model_rates()}


@router.get('/{name}/model-rates/export')
def export_model_rates(name: str,
                       user: dict = Depends(security.current_user)) -> dict:
    """导出成可直接再导入的 JSON（面板「导出」按钮直接下载）。"""
    adapter = _rates_adapter(name)
    return {'platform': name, **adapter.export_model_rates()}


@router.post('/{name}/model-rates/import')
def import_model_rates(name: str, payload: dict = Body(...),
                       user: dict = Depends(security.require_admin)) -> dict:
    """导入倍率 JSON。接受 `{模型: 倍率}`、`{rates: {...}}` 或数组三种形状。

    写的是平台自己的配置文件（不是凭据），所以与「改平台设置」同档：
    `require_admin`。解析不到任何条目时 400，**不清空**已有配置——
    空表通常意味着用户选错了文件。
    """
    adapter = _rates_adapter(name)
    try:
        result = adapter.import_model_rates(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    security.audit(user, 'import_platform_model_rates', name,
                   f"imported={result.get('sources', {}).get('imported')}")
    return {'platform': name, **result}


@router.delete('/{name}/model-rates/import')
def reset_model_rates(name: str,
                      user: dict = Depends(security.require_admin)) -> dict:
    """丢弃导入的倍率表，回到底层来源（客户端快照 + 内置默认值）。"""
    adapter = _rates_adapter(name)
    try:
        result = adapter.reset_model_rates()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    security.audit(user, 'reset_platform_model_rates', name)
    return {'platform': name, **result}


# ── 模型目录（Trae）────────────────────────────────────────
# 与倍率同样三层来源，但维护的是「有哪些模型 / 上下文多长 / 走哪条通道」。
# 注意路径不要和上面的静态 `/model-catalog`（跨平台聚合）混淆：那条只有两段，
# 这里都是 `/{name}/model-catalog...` 三段。
def _catalog_adapter(name: str):
    adapter = _adapter(name)
    if not hasattr(adapter, 'model_catalog'):
        raise HTTPException(status_code=400,
                            detail=f'{adapter.label} 不支持维护模型目录')
    return adapter


@router.get('/{name}/model-catalog')
def get_model_catalog(name: str,
                      user: dict = Depends(security.current_user)) -> dict:
    """当前生效的目录来源统计（导入 > 客户端快照 > 内置默认值）。"""
    adapter = _catalog_adapter(name)
    return {'platform': name, **adapter.model_catalog()}


@router.get('/{name}/model-catalog/export')
def export_model_catalog(name: str,
                         user: dict = Depends(security.current_user)) -> dict:
    """导出成可直接再导入的 JSON（面板「导出目录」按钮直接下载）。"""
    adapter = _catalog_adapter(name)
    return {'platform': name, **adapter.export_model_catalog()}


@router.post('/{name}/model-catalog/import')
def import_model_catalog(name: str, payload: dict = Body(...),
                         user: dict = Depends(security.require_admin)) -> dict:
    """导入目录 JSON。接受 `{models: [...]}`、裸数组、id→字段 映射等形状。

    写的是平台自己的配置文件（不是凭据），所以与「改平台设置」同档：
    `require_admin`。解析不到任何条目时 400，**不清空**已有配置——
    空表通常意味着用户选错了文件。
    """
    adapter = _catalog_adapter(name)
    try:
        result = adapter.import_model_catalog(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    security.audit(user, 'import_platform_model_catalog', name,
                   f"imported={result.get('sources', {}).get('imported')}")
    return {'platform': name, **result}


@router.delete('/{name}/model-catalog/import')
def reset_model_catalog(name: str,
                        user: dict = Depends(security.require_admin)) -> dict:
    """丢弃导入的目录，回到底层来源（客户端快照 + 内置默认值）。"""
    adapter = _catalog_adapter(name)
    try:
        result = adapter.reset_model_catalog()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    security.audit(user, 'reset_platform_model_catalog', name)
    return {'platform': name, **result}
