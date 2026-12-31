"""腾讯 CodeBuddy 登录 / 签到协议客户端（对齐 workbuddy2api cmd/login）。

国内版与国际版共用**同一套路径**，只是 base 与 Origin/Referer/UA 随版本变；
少数接口的候选路径顺序两边相反（见 realm.billing_paths 的注释）。
本模块内所有请求都经 realm 层取端点，不再直接引用写死的域名。
"""
from __future__ import annotations

import asyncio
import calendar
from contextlib import asynccontextmanager
import json
import logging
import math
import os
import re
import tempfile
import time
import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from .. import config
from .realm import (
    CN,
    GLOBAL,
    Realm,
    attribution_headers,
    billing_base,
    billing_headers,
    billing_paths,
    chat_base,
    chat_paths,
    checkin_headers,
    decorate_auth_url,
    device_token_for,
    headers as realm_headers,
    login_platform,
    realm_of,
    resolve_realm,
    supports_checkin,
    supports_compensation,
    web_base,
)

from . import streamdecode
from .errtext import err_text
from .filelock import file_lock


logger = logging.getLogger(__name__)


class AccountExistsError(ValueError):
    """Raised when an import attempts to replace an existing account without consent."""

    def __init__(self, uid: str) -> None:
        self.uid = uid
        super().__init__('账号已存在')

# 扫码 state 缓存：state -> (登记时间, 发起时的版本)。
# 记 realm 是为了在回调时校验一致——若用户先开国内版的码、又切到国际版再轮询，
# 不校验就会把国际版的 token 写进国内版的会话流程（上游 validateRealmMatch 同此意图）。
_state_cache: dict[str, tuple[float, Realm] | tuple[float, Realm, str]] = {}

# state 的有效期（秒）。
#
# **给得宽松是刻意的**（社区反馈：手机号登录时「返回登录」出问题）：
# 腾讯那个授权页除了扫码，还支持**手机号 + 短信验证码**登录，而短信有运营商延迟、
# 用户也可能中途去翻手机 —— 全程超过 5 分钟很常见。此前这里写 300 秒，超时后前端
# 报「二维码已失效」，而用户觉得自己刚授权成功，完全对不上。
#
# 上游 workbuddy2api 对此**没有任何超时**（它的 login.sh 是手动按 y 才 poll）。
# 我们保留 TTL 只是为了不给内存留垃圾——每个条目只有几十字节，且是**人工**低频操作，
# 放宽到 15 分钟的开销可以忽略，换来的是不必让用户赶时间。
STATE_TTL = 900

# 模型目录的 v3 端点（国内版与国际版同路径，按账号切 base）。
# 它是官方客户端模型目录的第二级取数：企业端点拿不到的那几个模型只在
# /v3/config 下发——实测国际版独有的 deepseek-v4.1-flash / gpt-6-astra /
# hy4-preview-f / kimi-k2.8-preview 都从这里来（见 fetch_models 的说明）。
# 该端点有 UA 门禁：只有三段式 CLI UA（我们 _ua 的形态）能过，web UA 被 400 拒。
V3_CONFIG_PATH = '/v3/config'

# 「活动补偿」两个端点（2026-10-16 的 DeepSeek 故障补偿公告，网页入口
# https://www.workbuddy.cn/profile/plans-usage 的「领取」按钮）。
#
# **路径不带 `/v2`**，这与 daily-checkin / get-user-resource 不同 —— 那两个两种
# 前缀都通，而这两个只有非前缀形式：2026-10-16 实测
#
#     POST https://www.codebuddy.cn/billing/meter/compensation-status      → 401（存在，待鉴权）
#     POST https://www.codebuddy.cn/v2/billing/meter/compensation-status   → 404
#     POST https://www.codebuddy.cn/billing/meter/claim-compensation       → 401
#     POST https://www.codebuddy.cn/v2/billing/meter/claim-compensation    → 404
#
# 所以**不能**走 `billing_paths()`（它给国内版拼的正是 `/v2`）：那样每次都会 404，
# 而 404 的表现是「无可领补偿」，看起来跟「今天没得领」一模一样 —— 静默失效。
# 端点名与网页 bundle（assets.workbuddy.cn/web/usercenter）里的调用逐字一致。
#
# **基址用 codebuddy.cn（= desktop 客户端的 billing 基址），不是公告链接里的
# workbuddy.cn**：两条都实测存在（都是 401），但我们的账号是客户端账号，出生入死的
# 是客户端那套 Origin/UA/身份头；而该域上的领取历史有效（升级日志里出现过
# 「compensation ok (+100 credit)」）。公告页与客户端应是同一后端的不同品牌前端。
# 将来若要改基址，先确认身份头（Origin/Referer）一起改 —— 不匹配的 Origin 正是
# 风控最容易挑出来的形态。
COMPENSATION_STATUS_PATH = '/billing/meter/compensation-status'
COMPENSATION_CLAIM_PATH = '/billing/meter/claim-compensation'

# 签到活动状态（只读）：POST {}，回应 active / today_checked_in / 连登与里程碑。
# 契约来自 2026-12-16 打包的 WorkBuddy 5.13.2 `main/account.js::checkinStatus()`：
# 桌面端固定走 `/v2` 前缀；国际版沿用 daily-checkin 的「先无前缀、404 再回落 /v2」。
CHECKIN_ACTIVITY_PATH = '/billing/meter/checkin-activity-status'

# 积分资源汇总与套餐明细（WorkBuddy 5.14.2 `main/account.js` 的 billing() /
# getCurrentPlan()）。旧 `/billing/meter/get-user-resource` 已从 5.14.2 客户端移除：
# 余额改读 summary，到期批次改读 paid / free 明细。三条路径都**不带 `/v2` 前缀**
# （桌面端 DesktopAccountRepo 只覆写 billingPrefix=/v2，resourcePrefix 保持空），
# 且都带 `Accept-Language: zh`（国内版）/ `en`（国际版）。
RESOURCE_SUMMARY_PATH = '/billing/meter/get-user-resource-summary'
RESOURCE_PAID_PACKAGES_PATH = '/billing/meter/get-user-resource-paid-packages'
RESOURCE_FREE_PACKAGES_PATH = '/billing/meter/get-user-resource-free-packages'
# 汇总里没有到期时间的包按商品编号归类补查明细（与 Go resource_summary.go 同表）。
_RESOURCE_CATEGORIES: dict[str, str] = {
    'TCACA_code_002_AkiJS3ZHF5': 'paid', 'TCACA_code_009_0XmEQc2xOf': 'paid',
    'TCACA_code_023_4xbGhMrE6q': 'paid', 'TCACA_code_026_BaESVICNoi': 'paid',
    'TCACA_code_027_0FCGVA6vSa': 'paid', 'TCACA_code_038_OhvqZtiPKr': 'paid',
    'TCACA_code_007_nzdH5h4Nl0': 'free', 'TCACA_code_008_cfWoLwvjU4': 'free',
    'TCACA_code_028_NtpWi0jzXs': 'free', 'TCACA_code_029_6wCGEWquYy': 'free',
    'TCACA_code_030_BjSt89qTvr': 'free',
}
_RESOURCE_DETAIL_PAGE_SIZE = 200


def _envelope(resp: httpx.Response) -> tuple[int, Any]:
    """腾讯接口统一信封 {code, msg, data}；HTTP 4xx 也可能是业务信封。"""
    # 登录/账单的测试替身只实现 .json()；缺 status_code 时按未知处理，
# 解析失败仍回 -1（与调用方的「网络或解析异常」口径一致）。
    status = getattr(resp, 'status_code', None)
    try:
        env = resp.json()
    except Exception:
        if status is None:
            raise
        return status, None
    if isinstance(env, dict) and 'code' in env:
        # 只接收完整数字，避免 int(False) 或 int(0.5) 把无效回执当成功。
        # 非数字业务码可能包含内部信息，也不能借转换异常回显给界面。
        raw = str(env['code']).strip()
        if not re.fullmatch(r'-?[0-9]{1,10}', raw):
            return (status if status is not None and status >= 400 else -1), None
        code = int(raw)
        if code == 0 and status is not None and not 200 <= status < 300:
            return status, None
        return code, env.get('data')
    return (status if status is not None else 200), env


def _hdr(realm: Realm, token: str | None = None,
         uid: str | None = None) -> dict:
    """该版本的通用请求头（Origin/Referer/UA 随版本变）。

    uid 非空时附账号级设备指纹头（X-Machine-ID / X-Session-ID）。
    能拿到账号 uid 的调用点都应传——那是官方客户端「每账号一台固定虚拟设备」
    的形态，缺失会被按设备指纹异常关联风控。
    """
    return realm_headers(realm, token, uid)


def _billing_hdr(realm: Realm, auth: dict | str | None = None) -> dict:
    """billing 域请求头（带身份头，对齐上游 BillingHeaders）。

    billing 域（签到 / 积分 / trial / 注册）在上游一直携带 X-User-Id 等身份头，
    我们此前只发通用头——Go 侧测试明确断言 trial 必须带 X-User-Id，签到与查
    积分同理。这里统一走 realm.billing_headers。

    auth 允许传 token 字符串（兼容既有调用），此时只有 Authorization 与
    通用头，**身份头与设备指纹头都缺失**——新调用点应尽量传完整 dict。
    """
    if isinstance(auth, str):
        return realm_headers(realm, auth)
    return billing_headers(realm, auth)


def _refresh_retry_after(resp: httpx.Response) -> int:
    from email.utils import parsedate_to_datetime
    raw = resp.headers.get('retry-after', '')
    try:
        seconds = int(raw)
    except (ValueError, TypeError):
        try:
            seconds = int(parsedate_to_datetime(raw).timestamp() - time.time())
        except (ValueError, TypeError, OverflowError):
            try:
                body = resp.json()
                seconds = int(body.get('retry_after') or (body.get('retry_policy') or {}).get('retry_after') or 300)
            except (ValueError, TypeError, AttributeError):
                seconds = 300
    return max(300, min(21600, seconds))


@asynccontextmanager
async def _risk_checked_client(client, auth: dict):
    from . import accountrisk
    if await accountrisk.paused(str(auth.get('uid') or ''), auth['_risk_auth_dir']):
        raise RuntimeError('账号已保护性暂停，未向腾讯发送请求；请先检查账号预警')
    async with client as active:
        yield active


def _account_http_client(auth: dict, *, lane: str = ''):
    """账号出站客户端（按账号线路选代理）。

    `lane` 透传给 `config.http_client`，把客户端**按用途分池**（issue #161）：
    批量任务（刷积分/签到/刷新令牌）与交互操作（单号测活）各有各的连接预算，
    否则批量把池占满时，用户手点的那次测活会一直排队到 PoolTimeout。
    """
    proxy = config.account_proxy(auth)
    # lane 只在**非空**时才传：既有调用点（签到/积分/刷新…）的调用形态保持
    # `http_client(15, connect=5)` 一字不差 —— 那些路径的 mock 断言就是这么写的，
    # 多传一个空 lane 会把它们全打红，而语义上「默认车道」本来就不该有痕迹。
    extra = {'lane': lane} if lane else {}
    if proxy is None:
        client = config.http_client(config.TENCENT_TIMEOUT, connect=5, **extra)
    else:
        client = config.http_client(config.TENCENT_TIMEOUT, connect=5, proxy=proxy, **extra)
    return _risk_checked_client(client, auth) if '_risk_auth_dir' in auth else client


def _login_net_hint(proxy_name: str, exc: Exception) -> str:
    """把「扫码登录」出站的网络错误翻成可执行的中文提示（issue #194）。

    为什么这条要专门翻译：登录是唯一「用户正站在弹窗前、失败就卡死」的出站调用。
    此前 httpx 的异常直接抛到路由层，没被 `except RuntimeError` 接住 → FastAPI 兜成
    500 + 英文 `Internal Server Error`，界面上就是一句看不懂的英文，用户既不知道是
    线路问题也不知道该改哪里。报告人正是这么被卡住的：换了一条解析不了 .cn 的国家
    线路，二维码一直出不来，关掉代理才好 —— 修复前他从错误里看不出这层关系。
    """
    detail = err_text(exc)
    if proxy_name:
        return (
            f'线路「{proxy_name}」连不上腾讯登录接口：{detail}。'
            '常见原因：这条线路访问不了国内域名、需要额外认证、或已经失效 —— '
            '换一条线路，或先在弹窗里关掉它再试'
        )
    return f'连不上腾讯登录接口：{detail}。请检查这台机器的网络出口（DNS 与外网连通性）'


async def start_login(realm: Realm = CN, proxy_name: str = '') -> dict:
    """发起扫码登录。realm 决定用哪套端点与 Origin（默认国内版）。

    网络层失败统一转成 `RuntimeError`（带可执行的中文原因，见 `_login_net_hint`）：
    路由层把它转 502，界面就能显示「哪条线路连不上、该怎么办」，而不是英文 500。

    `?platform=` 与授权链接补参走 realm 层的真机口径（见 `realm.login_platform`
    与 `realm.decorate_auth_url`）：参考仓 2026-10-30 / 11-14 两次真机抓包确认
    旧的 `platform=CLI` 取错了字段层，且授权页会读 `version` / `loginSessionId`。
    """
    try:
        async with _account_http_client({'proxy': proxy_name}) as client:
            resp = await client.post(
                f'{chat_base(realm)}/v2/plugin/auth/state',
                params={'platform': login_platform(realm)},
                json={},
                headers=_hdr(realm),
            )
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(_login_net_hint(proxy_name, exc)) from exc
    code, data = _envelope(resp)
    if code != 0 or not data:
        raise RuntimeError(f'获取授权链接失败 code={code}')
    state = data.get('state') or ''
    if state:
        _state_cache[state] = (time.time(), realm, proxy_name)
    return {
        'state': state,
        'authUrl': decorate_auth_url(str(data.get('authUrl') or ''), realm),
        'realm': realm,
        'proxy': proxy_name,
    }


def is_pending(state: str) -> bool:
    return state in _state_cache


def state_realm(state: str) -> Realm | None:
    """该 state 登记时用的版本；未知返回 None。"""
    entry = _state_cache.get(state)
    return entry[1] if entry else None


def drop_state(state: str) -> None:
    _state_cache.pop(state, None)


async def poll_login(state: str, realm: Realm | None = None) -> dict:
    """轮询扫码结果。waiting / expired / ready(含 token 与账号信息)。

    realm 用于校验一致性：轮询方声明的版本必须与发起时一致，
    否则返回 realm_mismatch 而不是把另一个版本的凭证混进来。
    不传 realm 时沿用登记时的版本（兼容既有调用）。
    """
    entry = _state_cache.get(state)
    if entry is None:
        return {'status': 'invalid'}
    created, reg_realm = entry[:2]
    proxy_name = entry[2] if len(entry) > 2 else ''
    if time.time() - created > STATE_TTL:
        drop_state(state)
        return {'status': 'expired'}
    if realm is not None and realm != reg_realm:
        # 不 drop：用户可能切错了版本，切回去还能继续用这张码
        return {'status': 'realm_mismatch', 'expected': reg_realm, 'got': realm}
    realm = reg_realm

    # 出站失败同样翻成可执行的中文（与 start_login 同一口径）：中途线路挂掉时，
    # 前端轮询此前会拿到英文 500，用户看不出是线路的问题。
    try:
        async with _account_http_client({'proxy': proxy_name}) as client:
            resp = await client.get(
                f'{chat_base(realm)}/v2/plugin/auth/token',
                params={'state': state},
                headers=_hdr(realm),
            )
            code, data = _envelope(resp)
            if code != 0 or not data or not data.get('accessToken'):
                return {'status': 'waiting'}

            access_token = data['accessToken']
            refresh_token = data.get('refreshToken', '')
            expires_in = int(data.get('expiresIn', 3600) or 3600)
            domain = data.get('domain', '')

            acct_resp = await client.get(
                f'{chat_base(realm)}/v2/plugin/login/account',
                params={'state': state},
                headers=_hdr(realm, access_token),
            )
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(_login_net_hint(proxy_name, exc)) from exc
    _, acct = _envelope(acct_resp)
    acct = acct or {}
    uid = acct.get('uid')
    if not uid:
        return {'status': 'waiting'}

    # 这里**不** drop_state —— 刻意留给调用方在账号真正落盘之后再丢。
    #
    # 早先是先丢再返回，看起来更整洁，实际制造了一个很难查的故障（issue #26）：
    # 轮询拿到 ready 后，路由还要落盘（写 auths/）并记签到日志；若其中任何一步抛错
    # （宝塔/1Panel 部署下 auths 目录属主不对 → PermissionError 很常见），
    # 前端那次请求拿到 500、它的 catch 静默吞掉，下一轮再轮询时 state 已不在缓存里
    # → 返回 invalid → 界面显示「二维码已失效」。而**腾讯侧其实已经授权成功**，
    # 用户被引导去重新扫码，重扫还是一样 —— 因为真正的毛病是目录权限，
    # 报错信息却指向二维码。
    #
    # 语义上也不对：state 的有效期是「发码起 5 分钟」，不是「拿到 token 就走完一生」。
    # 留给路由 drop，超时兜底仍由上面的 TTL 分支负责（那才是它该管的范围）。
    return {
        'status': 'ready',
        'uid': str(uid),
        'nickname': acct.get('nickname', '') or '',
        'enterprise_id': acct.get('enterpriseId', '') or '',
        'access_token': access_token,
        'refresh_token': refresh_token,
        'expires_at': int(time.time()) + expires_in,
        'domain': domain,
        'realm': realm,
        'proxy': proxy_name,
    }


def _atomic_write_json(target: Path, payload: dict) -> None:
    """把 payload 以**原子替换**方式写到 target（临时文件 + os.replace）。

    为什么必须原子（不能直接 write_text）：上游 2026-09-18 起新增了 auths 目录
    热加载——每 5 秒轮询目录指纹（文件名 + mtime + 大小），一有变化就重新全量
    加载。而 `write_text` 是「先截断再写」，中间存在**长度为 0 的窗口**；轮询若
    正好落在那里，读到空文件 → `Parse` 失败 → 该账号被判定为「已删除」而从池里
    剔除，随后才被写回。表现是账号偶发地短时间掉线，且日志里看不出原因（大概率
    碰不上，但轮询是永久的，迟早会碰上）。

    上游自己也依赖这个前提：其 watch.go 注释写明「半写入的临时文件
    （login.sh 用 tempfile + os.replace 原子替换）不会造成误判」—— 我们的写入
    路径必须符合同一个约定。

    临时文件名以 `.` 开头且不以 `.json` 结尾：既不会被上游的 `workbuddy*.json`
    glob 收到，也不会被它的目录指纹计入（指纹只统计 `.json`）。

    **名字必须唯一**（mkstemp 的随机后缀），不能用固定的 `.workbuddy-x.json.tmp`：
    同一账号被并发写入时（批量扫码、或用户连点重试），两次写会共用同一个临时
    文件——先完成者 `os.replace` 成功后该临时文件已不存在，后完成者的 replace
    失败并触发清理，把对方刚写好的内容一并删掉。实测 4 个并发线程全部报错、
    且原账号文件消失。唯一名让每次写各自独立。

    权限**必须显式放宽**：mkstemp 在 Linux 上固定创建 0600，而这里写入的文件是
    给**上游**读的 —— 宿主部署下本面板以 root 写、上游容器以 uid 10001 读，
    0600 会让上游读不到该账号（表现为账号加进去了但池里没有）。原来的
    `write_text` 走 umask（典型 0644），这里要保持同样的可读性。

    为什么不照抄上游 SaveAtomic 的 0o600：上游是「同一个进程既写又读」，
    0600 自洽；我们是跨 uid 写读，前提不同。
    """
    original = target.stat() if target.exists() else None
    fd, tmp_name = tempfile.mkstemp(prefix=f'.{target.name}.', suffix='.tmp',
                                    dir=str(target.parent))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            fh.write(json.dumps(payload, ensure_ascii=False, indent=1))
            fh.flush()
            os.fsync(fh.fileno())
        if original is not None and hasattr(os, 'chown'):
            # 属主先对齐：跨 uid 部署（面板以 root 写、上游以 uid 10001 读）时上游
            # 正是靠属主读文件的，这一步失败必须让调用方知道，不能静默写出一个
            # 上游读不到的账号文件（表现为「账号加进去了但池里没有」）。
            os.chown(tmp_name, original.st_uid, -1)
            try:
                # 属组只影响附加的组可读性。非 root 只能把文件改到自己所属的组，
                # 而账号文件的属组常常是上游容器内的 gid（典型 10001）——面板在
                # 宿主机上属于 workbuddy 组，这一行必然 EPERM。2026-10-26 实测：
                # 目录属主、权限都正常（mkstemp 与写入都成功），只有这句失败，
                # 用户看到「账号已授权成功，但写入账号文件失败：Operation not
                # permitted」并被引去检查一个没问题的目录。属主已经对齐，属组失败
                # 不影响上游读取（0600 同 uid 即可读），忽略。
                os.chown(tmp_name, -1, original.st_gid)
            except PermissionError:
                pass
        os.chmod(tmp_name, (original.st_mode & 0o777) if original is not None else 0o644)
        os.replace(tmp_name, target)
    except Exception:
        # 失败时清掉临时文件，避免在 auths 目录里留垃圾（它不会被加载，但会让人困惑）
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


# 区分「秒」与「毫秒」时间戳的分界（1e11）。作为秒已是公元 5138 年（真实凭证
# 不可能），作为毫秒是 1973 年（毫秒制当前值 ~1.8e12 远在其上），两侧都不会误判。
_EXPIRES_AT_MILLIS_THRESHOLD = 100_000_000_000


def _expires_at_millis(raw: object) -> bool:
    """账号文件里的 `expiresAt` 是不是**毫秒**制（官方 CLI / 桌面端口径）。

    官方 CodeBuddy CLI 的凭据文件写 `expiresAt: 1795254516410`（毫秒），插件
    OAuth 与面板落盘的是秒。不归一的话「剩余时间」会算出五万多年、续期永远
    不触发，最终在某个不设防的夜里静默掉线。
    """
    try:
        value = int(raw or 0)
    except (TypeError, ValueError):
        return False
    return value > _EXPIRES_AT_MILLIS_THRESHOLD


def _normalise_expires_at(raw: object) -> int:
    """把 `expiresAt` 归一到 epoch **秒**；非法/缺失返回 0（= 未知，不是已过期）。

    `true` 之类布尔脏值、超出 Python 时间可表示范围的数字都按未知处理：
    前者会被 `int()` 变成 1（1970 年，误判为已过期），后者在任何展示/比较里
    都会溢出。
    """
    if isinstance(raw, bool):
        return 0
    try:
        value = int(raw or 0)
    except (TypeError, ValueError, OverflowError):
        return 0
    if value <= 0:
        return 0
    if value > _EXPIRES_AT_MILLIS_THRESHOLD:
        value //= 1000
    return value if value <= 253402300799 else 0  # 9999-12-31 23:59:59 UTC


def _write_back_expires_at(raw: object, millis: bool) -> int:
    """落盘用的 `expiresAt`：先归一到秒，再按 `millis` 换回毫秒。

    两个方向的代价不对称，所以先归一是必须的：
      · 秒制文件写进毫秒 → 到期时间变公元 58800 年，永不刷新；
      · 毫秒制文件写进秒 → 缩到 1970 年代，桌面端立刻判定过期。
    调用方递进来的可能是任意一种（刷新响应、导入解析结果），所以不能假设是秒。
    """
    seconds = _normalise_expires_at(raw)
    if seconds <= 0:
        return 0
    return seconds * 1000 if millis else seconds


def same_credentials(raw: dict, expected: dict) -> bool:
    """核对发起刷新时的账号和凭证。分组可读取扁平或嵌套账号文件。"""
    if not isinstance(raw, dict):
        return False
    account = raw.get('account') if isinstance(raw.get('account'), dict) else {}
    auth = raw.get('auth') if isinstance(raw.get('auth'), dict) else {}
    uid = account.get('uid') or raw.get('uid')
    access = auth.get('accessToken') or raw.get('accessToken') or raw.get('access_token')
    refresh = auth.get('refreshToken') or raw.get('refreshToken') or raw.get('refresh_token')
    return all(str(value or '').strip() == str(expected.get(key) or '').strip() for key, value in (
        ('uid', uid), ('access_token', access), ('refresh_token', refresh),
    ))


def update_auth_tokens(filename: str, fields: dict,
                       auth_dir: Path | None = None, *, expected: dict | None = None) -> None:
    """就地更新账号文件里的 token 字段，**其余原样保留**（issue #40）。

    与 `write_auth_file` 的分工：那个是「新建/重登」，按登录响应重建整份文件；
    这个是「续期」，只动 `auth` 下几个键。**必须保留未知键**——账号文件里还有
    `device_token` 等上游写入的字段，重建式写入会把它们冲掉（device_token 是
    设备风控凭据，丢了会静默降级风控形态）。

    只接受 `auth.*` 与顶层 `device_token` 之外的键由调用方负责，这里只做：
      · 合并 `fields` 里的 accessToken / refreshToken / expiresAt / domain 到 auth；
      · 原子替换写回。

    文件不存在时抛 FileNotFoundError；解析失败时抛 ValueError（宁可不写，
    也不要把一份坏内容覆盖到用户仅存的凭证上）。
    """
    target = _safe_auth_path(filename, auth_dir)
    # 读—改—写必须串行（见 filelock.py）：否则续期与其它写者会互相覆盖。
    with file_lock(target):
        if target.is_symlink():
            raise ValueError('账号文件不能是符号链接')
        try:
            raw = json.loads(target.read_text(encoding='utf-8'))
        except FileNotFoundError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f'账号文件无法解析，已放弃写入：{err_text(exc)}') from exc
        if not isinstance(raw, dict):
            raise ValueError('账号文件格式异常，已放弃写入')
        # 刷新在锁外进行；写回前复核凭证未被重登/续期换掉，避免旧结果覆盖新登录。
        if expected is not None and not same_credentials(raw, expected):
            raise ValueError('刷新期间账号凭证已变更，已保留新凭证')

        auth = raw.get('auth')
        if not isinstance(auth, dict):
            auth = {}
            raw['auth'] = auth
        # 来源文件是毫秒制的（官方 CLI / 桌面端凭据），写回也必须是毫秒 —— 否则
        # 刷一次 token 就把它的到期时间缩到 1970 年代，桌面端随即判定过期。
        millis = _expires_at_millis(auth.get('expiresAt'))
        if 'access_token' in fields:
            auth['accessToken'] = fields['access_token']
        if 'refresh_token' in fields:
            auth['refreshToken'] = fields['refresh_token']
        if 'expires_at' in fields:
            auth['expiresAt'] = _write_back_expires_at(fields['expires_at'], millis)
        if 'domain' in fields:
            auth['domain'] = fields['domain']
        # realm 若缺失则补上（与 write_auth_file 同口径，用 resolve_realm 不含逃生门）
        if not auth.get('realm'):
            auth['realm'] = resolve_realm(raw.get('realm'),
                                          str(auth.get('domain') or ''))

        _atomic_write_json(target, raw)


def _safe_auth_path(filename: str, auth_dir: Path | None = None) -> Path:
    """把文件名解析为 auths 目录下的真实路径（与 wb2api._safe_file 同口径）。

    auth_dir 非空时按该**分组**的账号目录解析（多分组 / 账号池）；缺省仍读
    config.AUTH_DIR。
    """
    if ('/' in filename or '\\' in filename or '..' in filename
            or '\x00' in filename):
        raise ValueError('非法的文件名')
    base = filename[:-len('.disabled')] if filename.endswith('.disabled') else filename
    if not re.fullmatch(r'workbuddy[A-Za-z0-9_.-]*\.json', base):
        raise ValueError('非法的文件名')
    return (auth_dir or config.AUTH_DIR) / filename


def find_auth_file_for_uid(uid: str, auth_dir: Path | None = None) -> Path | None:
    """按 **uid** 找出该账号已经存在的凭证文件（任意合规文件名），找不到返回 None。

    为什么不能只认「`workbuddy-<uid>.json` 这一个名字」：上游是按 **uid** 建池的
    （`SyncToDir` 里 `seen[a.UID]`，同 uid 后读到的覆盖先读到的），而面板是按
    **文件**列的。两者只有在「一个 uid 恰好一个文件」时才等价。

    当目录里已经有该 uid 的另一份文件（旧版本命名、手工放进来的
    `workbuddy_new.json` 之类），`write_auth_file` 若仍按规范名新建一份，就会
    出现**同 uid 两份文件**：

      · 面板多出一行幽灵账号（其中一行带着旧凭证，永远显示旧的失败状态）；
      · 上游按文件名排序后只认其中一份 —— 新写的那份若排在前面，就会被后面的
        旧文件覆盖，于是「重登成功了，凭证却还是旧的」，账号继续 401、继续被
        系统禁用，**在重登队列里怎么都清不掉**。

    这正是「同一账号在『添加账户』与『重登』两条路上表现不一致」的来源：结果
    取决于目录里那份文件叫什么名字。写入前先按 uid 找文件，把两条路收敛成一条。

    `.json.disabled`（面板的「临时停用」标记）也参与匹配，但**排在后面**：
    在线文件优先；只有在没有在线文件时才认改名后的那份 —— 否则「重登一个被面板
    停用的账号」会在旁边新建一份在线副本，等于绕过用户自己的停用意图。
    """
    uid = str(uid or '').strip()
    if not uid:
        return None
    base = auth_dir or config.AUTH_DIR
    if not base.is_dir():
        return None
    candidates = (sorted(base.glob('workbuddy*.json'))
                  + sorted(base.glob('workbuddy*.json.disabled')))
    for path in candidates:
        try:
            raw = json.loads(path.read_text(encoding='utf-8'))
        except Exception:  # noqa: BLE001 —— 坏文件不参与匹配，交给上层按规范名写
            continue
        acct = (raw.get('account') if isinstance(raw, dict) else None) or {}
        if isinstance(acct, dict) and str(acct.get('uid') or '') == uid:
            return path
    return None


def write_auth_file(account: dict, auth_dir: Path | None = None,
                    *, allow_overwrite: bool = True) -> tuple[str, bool]:
    """严格按 workbuddy2api 的嵌套结构落盘，返回 (文件名, 是否覆盖)。

    realm 写在 `auth` 对象内（与 domain 同级）——上游就是从这里读的。
    落盘用的是 resolve_realm（**不含逃生门**）：否则一旦 global.enabled=false，
    新登的国际版账号会被永久写成 cn（上游 BackfillRealm 注释专门警告过这点）。

    device_token 是顶层键（与上游 auth 解析位置一致）。**重新登录不能把它冲掉**：
    它是设备风控凭据，用户手动写入后若因换 token 重登而丢失，会静默降级风控
    形态——所以这里读旧文件保留，而不是当作字段缺失。
    """
    uid = str(account['uid'])
    # uid 会被拼进文件名，写入 auths 目录，所以必须先校验字符集。
    #
    # 它来自腾讯 `/v2/plugin/login/account` 的响应（`acct.get('uid')`），
    # 是**外部输入**：真实 uid 是 uuid（`9b212d8c-f5f7-...`），但没有校验时
    # `../x` 这类值会让路径拐出 auths 目录（`workbuddy-` 前缀只挡住了大部分形态，
    # 分隔符仍能生效）。同目录下 `wb2api._safe_file` 早已对**读**路径做了同样的
    # 白名单，这里把**写**路径补齐，两边口径一致。
    if not re.fullmatch(r'[0-9A-Za-z_-]{1,80}', uid):
        raise ValueError(f'账号 uid 形态异常，已拒绝写入（{uid[:40]!r}）')
    base = auth_dir or config.AUTH_DIR
    base.mkdir(parents=True, exist_ok=True)
    # 先找「这个 uid 已经有的那份文件」：重登/重新导入要**就地改写**，不能在旁边
    # 再建一份规范名的新文件（同 uid 两份文件会让上游读哪份变成文件名排序的
    # 运气问题，见 find_auth_file_for_uid 的说明）。
    target = find_auth_file_for_uid(uid, base) or (base / f'workbuddy-{uid}.json')
    disabled_target = base / f'{target.name}.disabled'
    if not target.exists() and disabled_target.exists():
        target = disabled_target
    existed = target.exists()
    if existed and not allow_overwrite:
        raise AccountExistsError(uid)
    domain = account.get('domain', '')
    resolved = resolve_realm(account.get('realm'), domain)

    # 读旧值 → 合并 → 原子写，整体串行：重登/导入不能把别人刚写的字段盖掉。
    with file_lock(target):
        # 保留旧的 device_token（若有）。读失败不影响主流程。
        old_device_token = ''
        old_proxy = ''
        old_weight = None
        old_millis = False
        old_skip_tasks = False
        if existed:
            try:
                old = json.loads(target.read_text(encoding='utf-8'))
                if isinstance(old, dict):
                    old_device_token = str(old.get('device_token') or '')
                    old_proxy = str(old.get('proxy') or '')
                    old_weight = old.get('weight')
                    old_skip_tasks = old.get('skip_tasks') is True
                    old_auth = old.get('auth')
                    # 重登 / 覆盖导入是「按响应重建整份文件」，但**单位**要跟着
                    # 原文件走：官方 CLI / 桌面端的凭据是毫秒制，按秒写回去
                    # 会把它的到期时间缩到 1970 年代，桌面端随即判定过期。
                    old_millis = _expires_at_millis(
                        (old_auth or {}).get('expiresAt') if isinstance(old_auth, dict)
                        else old.get('expiresAt'))
            except Exception:  # noqa: BLE001
                old_device_token = ''

        payload = {
            'account': {
                'uid': uid,
                'enterpriseId': account.get('enterprise_id', ''),
                'nickname': account.get('nickname', ''),
            },
            'auth': {
                'accessToken': account['access_token'],
                'refreshToken': account.get('refresh_token', ''),
                # 单位跟随原文件（见上面 old_millis）：毫秒来源写回仍是毫秒。
                # 先归一再换算 —— 调用方若哪天直接递毫秒进来（refresh 响应换单位），
                # 无条件乘 1000 会写出一个六位数年份。
                'expiresAt': _write_back_expires_at(account['expires_at'], old_millis),
                'domain': domain,
                'realm': resolved,
            },
        }
        if old_device_token:
            payload['device_token'] = old_device_token

        # 空串同样回退到旧值（`or old_proxy`，而不是只对「键缺失」生效的默认值）：
        # 登录流（account 里通常没有这个键）与**导入流**（`_uploaded_account` 恒带上
        # `'proxy': ''`）两条路都要「文件没提就不动」。否则覆盖导入一份没写 proxy 的
        # 文件会把已绑定的线路**静默清掉**——出口无声改变正是这个功能最忌讳的事
        # （与上面 device_token「读旧文件保留」的语义对齐）。
        proxy_name = str(account.get('proxy') or old_proxy or '').strip()
        if proxy_name:
            payload['proxy'] = proxy_name

        # 手写权重同 device_token / proxy：文件没提就沿用旧值。
        # 重新登录/覆盖导入是「按响应重建整份文件」，不读旧值就会把
        # 用户设的权重静默清零（#187 的同一条坑）。
        weight = account.get('weight', old_weight)
        if (isinstance(weight, (int, float)) and not isinstance(weight, bool)
                and weight > 0):
            payload['weight'] = weight

        # 账号级「不参与定时任务」（issue #437）：与 weight 同一套「文件没提就沿用
        # 旧值」的语义。重登 / 覆盖导入是按响应重建整份文件，不保留它就会把用户
        # 的「只转发、不跑任务」静默清掉，企业账号随即又开始白打 400/10001。
        skip_tasks = account.get('skip_tasks', old_skip_tasks)
        if skip_tasks is True:
            payload['skip_tasks'] = True

        # 原子替换的完整理由见 `_atomic_write_json`（热加载读到空文件会误判账号被删）
        _atomic_write_json(target, payload)
    return target.name, existed


# ── 刷新单飞与跨进程兜底 ──────────────────────────────────────
#
# WorkBuddy 的 refreshToken 是**一次性轮换**的：同账号并发 refresh 会把同一枚
# RT 重复送上游，第二条必撞 12153（offline session）→ 整条 RT 链作废、账号
# 恒 401 只能人工重登。面板有两个刷新入口（单账号按钮 / 续期巡检与「立即执行
# 一次」），它们可能同时打到同一账号；这里按 uid 把刷新合并成一次，等待者复用
# 同一个结果。无 uid 的临时 auth 退化为按对象 id 去重。
_REFRESH_INFLIGHT: dict[str, asyncio.Future] = {}


def _refresh_key(auth: dict) -> str:
    uid = str(auth.get('uid') or '').strip()
    return uid or f'@{id(auth)}'


def _refresh_session_dead(status: int, text: str) -> bool:
    """401 且带 12153 / Offline user session 才算「会话已死」这种终态。"""
    if status != 401:
        return False
    return '12153' in text or 'offline user session' in text.lower()


def _response_body_text(resp: object) -> str:
    try:
        return str(getattr(resp, 'text', '') or '')
    except Exception:  # noqa: BLE001 —— 假响应可能没有 text
        return ''


def _adopt_newer_tokens_from_disk(auth: dict) -> dict | None:
    """磁盘上的 RT 已被别的进程换新时，采纳它并返回新的 auth 副本。

    覆盖跨进程竞态：Go 网关（单飞只在自己的进程内有效）或另一个面板实例可能
    先一步轮换了 RT。此时我们手上的 RT 已作废，回读账号文件能拿到新的；读不到 /
    解析失败 / RT 没变一律返回 None（保持内存态，不误伤）。
    """
    uid = str(auth.get('uid') or '').strip()
    raw_dir = str(auth.get('_risk_auth_dir') or '').strip()
    if not uid or not raw_dir:
        return None
    path = find_auth_file_for_uid(uid, Path(raw_dir))
    if path is None:
        return None
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(raw, dict):
        return None
    disk_auth = raw.get('auth') if isinstance(raw.get('auth'), dict) else {}
    disk_rt = str(disk_auth.get('refreshToken') or '').strip()
    if not disk_rt or disk_rt == str(auth.get('refresh_token') or '').strip():
        return None
    adopted = dict(auth)
    adopted['refresh_token'] = disk_rt
    if disk_auth.get('accessToken'):
        adopted['access_token'] = str(disk_auth['accessToken'])
    return adopted


async def refresh_token(auth: dict) -> tuple[bool, str, dict]:
    """刷新入口：同账号单飞；401+12153 时回读磁盘采纳新 RT 重试一次。

    返回值与 `_refresh_token_request` 一致，只是多两层保护：
      · 同 uid 的并发刷新只发一次请求，其余等待并复用结果（单飞）；
      · 失败是「会话已死」时，可能只是另一进程已轮换 RT —— 回读账号文件采纳
        磁盘值再试一次，仍失败才如实报错。
    """
    key = _refresh_key(auth)
    loop = asyncio.get_running_loop()
    inflight = _REFRESH_INFLIGHT.get(key)
    if inflight is not None and not inflight.done():
        return await asyncio.shield(inflight)
    fut = loop.create_future()
    _REFRESH_INFLIGHT[key] = fut
    try:
        out = await _refresh_token_once(auth)
    except BaseException as exc:  # noqa: BLE001 —— 异常也传给等待者
        if not fut.done():
            fut.set_exception(exc)
            fut.exception()  # 标记已取回：没有等待者时不留 asyncio 警告
        raise
    else:
        if not fut.done():
            fut.set_result(out)
        return out
    finally:
        _REFRESH_INFLIGHT.pop(key, None)


async def _refresh_token_once(auth: dict) -> tuple[bool, str, dict]:
    ok, message, fields, session_dead, _verdict = await _refresh_token_request(auth)
    if ok or not session_dead:
        return ok, message, fields
    adopted = _adopt_newer_tokens_from_disk(auth)
    if adopted is None:
        return ok, message, fields
    ok, message, fields, _dead, _verdict2 = await _refresh_token_request(adopted)
    return ok, message, fields


# 覆盖导入前的凭据验活三态（M-P1-1）。字符串而非枚举：路由层与测试都直接比对。
VERIFY_ALIVE = 'alive'
VERIFY_DEAD = 'dead'
VERIFY_INCONCLUSIVE = 'inconclusive'


async def verify_session_by_refresh(account: dict) -> tuple[str, str, dict]:
    """用刷新接口对待导入的新凭据做三态验活，返回 ``(state, message, fields)``。

    三态口径（与参考仓 VerifySessionByRefresh 对齐）：
      · alive        —— 刷新成功（拿到新 accessToken），fields 含轮换后的新 token；
      · dead         —— 上游明确拒绝（4xx，如 401 / 403 / 12153），凭据已失效；
      · inconclusive —— 无法判定（网络异常 / 5xx / 429 / 响应不可解析 / 没给 refreshToken）。
    只有 alive 才允许覆盖；dead 与 inconclusive 都保留原凭据。

    为什么**不**直接调用 ``refresh_token()``：
      · 那个入口按 uid 单飞，若同一账号正被续期巡检刷新，等待者会拿到旧凭据的
        刷新结果，无法证明**这份待导入的新凭据**还活着；
      · 它在 12153 时会回读磁盘采纳别人的 RT 重试，等于拿池里现有凭据冒充新凭据验活。
    这里只对传入的这份凭据发一次刷新请求，结果如实归类。

    不挂 ``_risk_auth_dir``：这是管理员显式覆盖前的独立探活，不该被现有账号的
    风控暂停状态短路，也不该在探活时触发账号预警的暂停/解除副作用。
    """
    auth = {
        'access_token': str(account.get('access_token') or ''),
        'refresh_token': str(account.get('refresh_token') or ''),
        'uid': str(account.get('uid') or ''),
        'enterprise_id': str(account.get('enterprise_id') or ''),
        'domain': str(account.get('domain') or ''),
        'realm': account.get('realm') or None,
        'device_token': str(account.get('device_token') or ''),
        'proxy': str(account.get('proxy') or ''),
    }
    _ok, message, fields, _session_dead, verdict = await _refresh_token_request(auth)
    return verdict, message, fields


def _refresh_rejection(status: int, envelope: dict, text: str) -> str:
    """明确的凭证拒绝码；空串表示不能断定（网络/限流/服务端故障）。

    只按已知码判断，绝不回显响应正文或令牌。
    """
    if status not in (200, 400, 401):
        return ''
    code = str(envelope.get('code') or '').strip()
    if code == '12153':
        return '12153'
    if envelope.get('error') == 'invalid_grant':
        return 'invalid_grant'
    if _refresh_session_dead(status, text):
        return '登录态失效'
    return ''


async def _refresh_token_request(auth: dict) -> tuple[bool, str, dict, bool, str]:
    """用 refreshToken 换新的 accessToken（issue #40）。

    返回 `(是否成功, 说明, 新字段, 是否会话已死, 三态判定)`；成功时 `新字段` 含
    `access_token` / `refresh_token` / `expires_at`（后两者可能缺省 = 上游没返回、
    保持旧值）。第四个值只给单飞层判断「回读磁盘重试一次」用，第五个值是
    `verify_session_by_refresh` 的三态结论（alive / dead / inconclusive）。

    ## 为什么管理端要自己实现这一步

    上游 workbuddy2api **有**刷新能力（`internal/upstream/client.go` 的
    `RefreshToken`），但它**没有任何对外接口**——其路由表里只有
    `/v1/chat/completions`、`/v1/models`、`/status`、`/v1/stats` 与三个
    `/admin/accounts/...`（后者还默认关闭）。刷新只发生在三个**内部**时机：

      · 保活排程（`schedule.keepalive_hours`，默认每天 22 点一次）；
      · 每次 chat 选号后、token 距到期不足 `RefreshSkew`（默认 10 分钟）时；
      · 签到前 token 临近过期时。

    所以「点了刷新按钮却没续期」不是偶然而是**必然**：面板此前那个按钮只是
    触发一次上游重载（`reload.restart_now()`），而重载既不续期、也不改变任何
    token。用户报的 issue #40 正是这个——他期待「刷新」能做它字面承诺的事。

    ## 协议

    `POST {chat_base}/v2/plugin/auth/token/refresh`，refreshToken 走
    **`X-Refresh-Token` 头**（不是 body），响应 `{accessToken, refreshToken,
    expiresIn, domain}`。与上游 `RefreshHeaders` 对齐：
    `X-Auth-Refresh-Source: plugin` 是官方客户端的刷新渠道标识，缺了可能被风控
    当异常来源（上游 D3 实测）。
    """
    refresh = auth.get('refresh_token')
    refresh = refresh.strip() if isinstance(refresh, str) else ''
    if '_risk_auth_dir' in auth:
        from . import accountrisk
        if await accountrisk.paused(str(auth.get('uid') or ''), auth['_risk_auth_dir']):
            return (False, '账号已保护性暂停，未发送刷新请求；请先检查账号预警；限时暂停到期自动允许重试，需人工复核时使用预警中的解除暂停', {}, False, VERIFY_INCONCLUSIVE)
    if not refresh:
        return False, '该账号没有 refreshToken（只能重新扫码或登录）', {}, False, VERIFY_INCONCLUSIVE

    realm = realm_of(auth)
    uid = str(auth.get('uid') or '')
    enterprise_id = str(auth.get('enterprise_id') or '')
    # 刷新带的是旧 accessToken（上游同样用刷新前的值构造头）
    headers = _hdr(realm, str(auth.get('access_token') or ''), uid)
    headers['X-Refresh-Token'] = refresh
    headers['X-Auth-Refresh-Source'] = 'plugin'
    if enterprise_id:
        headers['X-Enterprise-Id'] = enterprise_id
    if uid:
        headers['X-User-Id'] = uid
    _dt = device_token_for(auth)
    if _dt:
        headers['X-Device-Token'] = _dt

    url = f'{chat_base(realm)}/v2/plugin/auth/token/refresh'
    try:
        async with _account_http_client(auth) as client:
            # 保护性暂停检查也可能等待网络。等待期间若已换号、重登或续期，
            # 不再把旧凭证发出去。响应回来后写入时还要在文件锁内复核一次。
            if '_refresh_file' in auth:
                from . import wb2api
                try:
                    current = wb2api.read_account_file(*auth['_refresh_file'])
                except (ValueError, OSError):
                    return (False, '无法确认当前账号凭证，未发送刷新请求', {}, False, VERIFY_INCONCLUSIVE)
                if not same_credentials(current, auth):
                    return (False, '账号凭证已变更，请刷新列表后再试', {}, False, VERIFY_INCONCLUSIVE)
            resp = await client.post(url, headers=headers)
    except (httpx.LocalProtocolError, UnicodeEncodeError):
        # httpx 的请求头编码错误可能带完整的 header value。
        return False, '刷新请求头格式异常，请检查账号文件', {}, False, VERIFY_INCONCLUSIVE
    except Exception as exc:  # noqa: BLE001
        return False, f'刷新异常: {err_text(exc)}', {}, False, VERIFY_INCONCLUSIVE

    if resp.status_code >= 400:
        if resp.status_code == 429:
            paused = False
            if '_risk_auth_dir' in auth:
                from . import accountrisk
                paused = await accountrisk.pause_refresh(str(auth.get('uid') or ''), auth['_risk_auth_dir'], retry_after=_refresh_retry_after(resp))
            return False, ('令牌刷新接口限流（HTTP 429），不是凭证失效；'
                           + ('已保护性暂停该账号，请查看账号预警' if paused else '请查看账号预警，暂停状态尚未确认')), {}, False, VERIFY_INCONCLUSIVE
        # 12153 / session dead 的典型表现：refreshToken 也失效了，只能重新登录。
        # 说清楚「该重新扫码」比让用户反复点刷新有用，但不回显响应正文。
        # 三态：4xx 且非 429 是上游明确拒绝（dead）；408 是超时语义、5xx 是服务端
        # 故障，都拿不到明确判词，归 inconclusive 保守保留原凭据。
        status_code = resp.status_code
        text = _response_body_text(resp)
        try:
            parsed = resp.json()
            envelope = parsed if isinstance(parsed, dict) else {}
        except Exception:  # noqa: BLE001
            envelope = {}
        rejected = _refresh_rejection(status_code, envelope, text)
        if 400 <= status_code < 500 and status_code not in (408, 429):
            verdict = VERIFY_DEAD
        else:
            verdict = VERIFY_INCONCLUSIVE
        if rejected:
            message = f'刷新凭证已被拒绝（HTTP {status_code}，{rejected}），请重新扫码或登录'
        elif status_code == 401:
            message = '刷新请求被拒绝（HTTP 401），请检查账号状态；持续失败时请重新扫码或登录'
        else:
            message = f'刷新失败（HTTP {status_code}），请检查上游服务和网络后再试'
        fields = {'session_rejected': True} if rejected else {}
        return False, message, fields, _refresh_session_dead(status_code, text), verdict

    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        return False, '刷新响应不是 JSON', {}, False, VERIFY_INCONCLUSIVE

    # 错误信息会进入任务记录和界面，只使用已知码，不能回显响应正文或令牌。
    envelope = data if isinstance(data, dict) else {}
    rejected = _refresh_rejection(resp.status_code, envelope, _response_body_text(resp))
    if rejected:
        return (False, f'刷新凭证已被拒绝（HTTP {resp.status_code}，{rejected}），请重新扫码或登录',
                {'session_rejected': True}, True, VERIFY_DEAD)
    code = str(envelope.get('code', '')).strip()
    if code not in ('', '0', '200'):
        return False, '刷新接口返回业务错误，未更改本地凭证', {}, False, VERIFY_DEAD

    # 上游可能把结果包在 data 里（与登录接口同风格），两种形态都认
    body = (data.get('data') if isinstance(data, dict)
            and isinstance(data.get('data'), dict) else data)
    if not isinstance(body, dict):
        return False, '刷新响应格式异常', {}, False, VERIFY_INCONCLUSIVE
    # 只接受可打印 ASCII：字符串化 dict / 带换行的值会写坏请求头与账号文件。
    new_access = body.get('accessToken')
    if not isinstance(new_access, str) or not re.fullmatch(r'[!-~]+', new_access):
        # 上游正常应答（JSON 对象）却拒绝发放新 accessToken：按明确拒绝处理。
        return False, '刷新响应缺少有效的 accessToken，请检查上游响应后再决定是否重新扫码', {}, False, VERIFY_DEAD

    out: dict = {'access_token': new_access}
    new_refresh = body.get('refreshToken')
    if new_refresh not in (None, ''):
        if not isinstance(new_refresh, str) or not re.fullmatch(r'[!-~]+', new_refresh):
            return False, '刷新响应中的 refreshToken 格式异常，未更改本地凭证', {}, False, VERIFY_INCONCLUSIVE
        out['refresh_token'] = new_refresh
    # expiresIn 缺省时**保留旧到期时间**（与上游 preserveExpiry 同口径）：
    # 拿不到就不要乱写，否则会把有效期改成错的值、让面板显示误导信息。
    expires_in = body.get('expiresIn')
    if isinstance(expires_in, str) and re.fullmatch(r'[0-9]{1,9}', expires_in):
        expires_in = int(expires_in)
    if isinstance(expires_in, bool):
        expires_in = None
    if isinstance(expires_in, (int, float)) and 0 < expires_in < 10 * 365 * 86400:
        out['expires_at'] = int(time.time() + expires_in)
    if isinstance(body.get('domain'), str) and body['domain']:
        out['domain'] = body['domain']

    if '_risk_auth_dir' in auth:
        from . import accountrisk
        try:
            await accountrisk.note_refresh_success(uid, auth['_risk_auth_dir'])
        except Exception as exc:  # noqa: BLE001 —— 预警状态更新失败不能丢掉已轮换的凭证
            logger.warning('更新预警状态失败 uid=%s（凭证仍会写回）: %s',
                           uid[:8], type(exc).__name__)
    when = out.get('expires_at')
    if when:
        left = max(0, when - int(time.time()))
        return True, f'刷新成功，新令牌有效期 {left // 86400} 天', out, False, VERIFY_ALIVE
    return True, '刷新成功（上游未返回有效期，沿用原值）', out, False, VERIFY_ALIVE


# 10001 的两层语义（issue #256）：上游既用它表示「今天已签到」（幂等成功），
# 也用它表示「签到失败，请稍后重试」（瞬时限流）。只按业务码判断会把失败记成成功，
# 所以这里再看 msg 文案区分。英文文案来自上游 i18n 版本。
_ALREADY_CHECKIN_MARKERS = ('已签到', '已经签到', 'already checked in',
                            'already signed in', 'already checkin')

# 签到失败硬词（小写比较）：命中时**压过**上面的 already 判定。上游用过
# 「签到失败，已签到天数不足 7 天」这类同一句里既有「失败」又有「已签到」的文案，
# 只按 already 判会把当天实际未签到的账号记成幂等成功。
_CHECKIN_FAILURE_MARKERS = ('失败', 'fail', 'not started', '未开始', '不支持')


def is_already_checkin_message(code: int, message: str = '') -> bool:
    """报告 (code, message) 是否表示「今天已签到」。

    空消息保持旧行为（按已签到处理）：上游省略 msg 时不能把幂等成功误记成失败。
    文案同时含失败硬词时不算已签到（失败优先于 already）。
    """
    if code != 10001:
        return False
    msg = (message or '').strip().lower()
    if not msg:
        return True
    if any(m in msg for m in _CHECKIN_FAILURE_MARKERS):
        return False
    return any(m in msg for m in _ALREADY_CHECKIN_MARKERS)


async def checkin(access_token: str | dict, realm: Realm = CN) -> tuple[int, str]:
    """每日签到。10001 = 今日已签到，属正常幂等。

    CN 与 global 都支持（2026-12-16 国际版官方桌面端抓包确认）：
    `POST https://www.workbuddy.ai/v2/billing/meter/daily-checkin`，请求体 `{}`，
    成功返回 HTTP 200 + `code=0`。国际版请求头走 `checkin_headers` 的桌面端形态；
    国内版保持原 billing 头与 `/v2` 路径不变。

    access_token 可传字符串（只有 Authorization）或完整 auth dict
    （额外带上 X-User-Id 等身份头——上游 billing 域一直这么做，见 BillingHeaders）。

    返回码：0 成功 / 10001 今日已签到 / -2 该版本不支持 / -3 上游瞬时拒绝
    （10001「签到失败，请稍后重试」或 code=0 却带失败文案，均可退避重试）/
    -1 网络或解析异常。
    """
    code, message, _ = await checkin_response(access_token, realm)
    return code, message


async def checkin_response(access_token: str | dict,
                           realm: Realm = CN) -> tuple[int, str, dict]:
    """同 `checkin()`，但把 5.13.2 的签到明细一并带回。

    明细是 `daily-checkin` 成功回执里的平铺字段（`credit` / `daily_credit` /
    `bonus_credit` / `cumulative_days` / `is_streak_day` / `credit_delayed`）。
    客户端用 `credit_delayed` 区分「积分稍后到账」与「没发积分」；面板同步显示
    时不能让延迟到账看起来像失败或 0 积分。
    """
    if not supports_checkin(realm):
        return -2, '该账号不支持签到，已跳过', {}
    try:
        async with _account_http_client(access_token if isinstance(access_token, dict) else {}) as client:
            resp = await client.post(
                f'{billing_base(realm)}{billing_paths(realm, "daily-checkin")[0]}',
                json={},
                headers=checkin_headers(realm, access_token),
            )
        env: dict = {}
        try:
            raw_env = resp.json()
            if isinstance(raw_env, dict):
                env = raw_env
        except Exception:  # noqa: BLE001
            env = {}
        code, data = _envelope(resp)
        # daily-checkin 的成功回执有**平铺**形态（没有 {code,msg,data} 信封，
        # 见 Go checkin_receipt.go 的实测记录）。`_envelope` 对这种形态会回落成
        # HTTP 200，这里按「2xx 且没有 code 字段」归一为成功，避免把真签到记成
        # `签到返回 code=200`。带 code 的信封仍以业务码为准。
        if 'code' not in env and getattr(resp, 'status_code', 200) < 400:
            code = 0
        msg = str(env.get('msg') or '')
        if code == 0:
            # HTTP 200 + code=0 也可能带失败文案（上游实测有这种形态）。
            # 命中失败硬词时按「上游瞬时拒绝」返回 -3，否则会记成签到成功。
            if any(m in msg.strip().lower() for m in _CHECKIN_FAILURE_MARKERS):
                return -3, msg or '签到失败，请稍后重试', {}
            source = data if isinstance(data, dict) else env
            detail: dict = {}
            for key in ('credit', 'daily_credit', 'bonus_credit', 'streak_days',
                        'cumulative_days', 'is_streak_day', 'credit_delayed',
                        'tomorrow_credit'):
                if key in source:
                    detail[key] = source[key]
            return 0, '签到成功', detail
        if code == 10001:
            if is_already_checkin_message(code, msg):
                return 10001, '今日已签到', {}
            # 同一个 10001 的瞬时拒绝语义（issue #256 实测批量签到偶发）：
            # 用 -3 与「已签到」区分，调用方才不会把失败记成成功。
            return -3, msg or '签到失败，请稍后重试', {}
        return code, f'签到返回 code={code}', {}
    except Exception as exc:  # noqa: BLE001
        return -1, f'签到异常: {err_text(exc)}', {}


def _checkin_activity_paths(realm: Realm) -> list[str]:
    """签到状态候选路径：国内版单 `/v2`；国际版先无前缀、404 再回落（同 Go）。"""
    if realm == GLOBAL:
        return [CHECKIN_ACTIVITY_PATH, f'/v2{CHECKIN_ACTIVITY_PATH}']
    return [f'/v2{CHECKIN_ACTIVITY_PATH}']


def _activity_int(value: object) -> int:
    try:
        return max(0, int(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def _normalise_checkin_activity(data: dict) -> dict:
    """把 `checkin-activity-status` 的 data 归一成面板用的稳定形状。

    只搬运客户端真正读取的字段；`checkin_dates` / `week_progress` 这类按日期
    铺开的数组不收（面板用里程碑 + 汇总值展示，逐日网格留给官方客户端）。
    缺失字段一律按「未知」处理，不编造 0 以外的判定。
    """
    milestones: list[dict] = []
    for item in data.get('milestones') or []:
        if not isinstance(item, dict):
            continue
        kind = str(item.get('type') or 'cumulative').strip().lower()
        milestones.append({
            'days': _activity_int(item.get('days')),
            'type': 'streak' if kind == 'streak' else 'cumulative',
            'credit': _activity_int(item.get('credit')),
            'claimed': item.get('claimed') is True,
        })
    milestones.sort(key=lambda m: (m['days'], m['type']))

    tier_info: dict | None = None
    raw_tier = data.get('tier_info')
    if isinstance(raw_tier, dict):
        cur = raw_tier.get('current') if isinstance(raw_tier.get('current'), dict) else {}
        upgrades: list[dict] = []
        for item in raw_tier.get('upgrades') or []:
            if not isinstance(item, dict):
                continue
            upgrades.append({
                'daily_credit': _activity_int(item.get('daily_credit')),
                'max_credits': _activity_int(item.get('max_credits')),
                'max_credits_diff': _activity_int(item.get('max_credits_diff')),
            })
        tier_info = {
            'current': {
                'daily_credit': _activity_int(cur.get('daily_credit')),
                'max_credits': _activity_int(cur.get('max_credits')),
            },
            'upgrades': upgrades,
        }

    return {
        'active': data.get('active') is True,
        # `active` 缺省与明确的 false 不是一回事：缺字段时不能据此跳过签到。
        'active_known': isinstance(data.get('active'), bool),
        'today_checked_in': data.get('today_checked_in') is True,
        'streak_days': _activity_int(data.get('streak_days')),
        'cumulative_days': _activity_int(data.get('cumulative_days')),
        'daily_credit': _activity_int(data.get('daily_credit')),
        'today_credit': _activity_int(data.get('today_credit')),
        'bonus_credit': _activity_int(data.get('bonus_credit')),
        'tomorrow_credit': _activity_int(data.get('tomorrow_credit')),
        'is_streak_day': data.get('is_streak_day') is True,
        'next_streak_day': _activity_int(data.get('next_streak_day')),
        'streak_bonus_days': _activity_int(data.get('streak_bonus_days')),
        'streak_bonus_credit': _activity_int(data.get('streak_bonus_credit')),
        'total_credits': _activity_int(data.get('total_credits')),
        'start_time': str(data.get('start_time') or ''),
        'end_time': str(data.get('end_time') or ''),
        'theme_name': str(data.get('theme_name') or ''),
        'season': str(data.get('season') or ''),
        'activity_name': str(data.get('activity_name') or ''),
        'claim_button_text': str(data.get('claim_button_text') or ''),
        'milestones': milestones,
        'tier_info': tier_info,
    }


async def fetch_checkin_activity(access_token: str | dict,
                                 realm: Realm = CN) -> tuple[bool, dict, str]:
    """查签到活动状态（只读）。返回 `(ok, activity, message)`。

    这是「今天到底签没签」的权威口径：本端签到记录只记我们自己发起的签到，
    用户在官方客户端 / 手机签过时看不到。单号签到前先读一次，可以避免把一次
    幂等拒绝记成失败、也避免多做一次写调用。

    失败**不抛异常**：签到本身仍要按原逻辑继续（fail-open），调用方拿到
    `(False, {}, 原因)` 自行决定是否展示。
    """
    if not supports_checkin(realm):
        return False, {}, '该账号不支持签到'
    auth = access_token if isinstance(access_token, dict) else {}
    try:
        async with _account_http_client(auth) as client:
            last_message = ''
            for path in _checkin_activity_paths(realm):
                resp = await client.post(
                    f'{billing_base(realm)}{path}',
                    json={},
                    headers=checkin_headers(realm, access_token),
                )
                if resp.status_code == 404:
                    last_message = '签到活动状态接口不存在'
                    continue
                code, data = _envelope(resp)
                if code != 0:
                    return False, {}, f'签到活动状态返回 code={code}'
                if not isinstance(data, dict):
                    return False, {}, '签到活动状态缺少 data'
                return True, _normalise_checkin_activity(data), ''
            return False, {}, last_message or '签到活动状态查询失败'
    except Exception as exc:  # noqa: BLE001
        return False, {}, f'签到活动状态查询异常: {err_text(exc)}'


async def compensation_status(access_token: str | dict,
                              realm: Realm = CN) -> tuple[bool, dict, str]:
    """查询「活动补偿」当前状态（有没有得领、领过没）。

    页面口径（`/profile/plans-usage` 的「领取」模块，2026-10 补偿公告）读的字段：
    `claimed` / `claimed_at` / `claimed_text` / `button_text` / `credit_num` / `title`。
    返回 `(ok, data, message)`；`ok=False` 时 message 是原因（网络/业务错误）。

    **只在官方网页上才有的可领状态**：这个端点比「直接领」多一次请求，但它能回答
    「有得领吗」，而领取接口在没得领时只回业务错误——用户看到「无可领」无法区分
    「已经领过了」和「活动还没给我」。
    """
    try:
        async with _account_http_client(access_token if isinstance(access_token, dict) else {}) as client:
            resp = await client.post(
                f'{billing_base(realm)}{COMPENSATION_STATUS_PATH}',
                json={},
                headers=_billing_hdr(realm, access_token),
            )
        code, data = _envelope(resp)
        if code != 0:
            return False, {}, f'查询返回 code={code}'
        if not isinstance(data, dict):
            return False, {}, '查询返回结构无法识别'
        return True, data, '已查询'
    except Exception as exc:  # noqa: BLE001
        return False, {}, f'查询异常: {err_text(exc)}'


async def claim_compensation(access_token: str | dict,
                             realm: Realm = CN) -> tuple[str, int, str]:
    """领取「活动补偿」（有则领，领过/没有则跳过）。

    返回 `(status, credit, message)`，status 只有四种取值 —— **分开「无可领」与
    「失败」是刻意的**：上游对「没有可领的补偿」和「已经领过了」都回业务错误，
    而这两种都不是故障。混成一个 ok=False，界面会把「今天本来就没得领」报成
    「N 个账号失败」，用户于是反复重试一个永远不会成功的动作。

      · `claimed` —— 本次到账（credit 是积分，回执缺字段记 0）
      · `nothing` —— 业务错误：没有可领的补偿 / 已经领过
      · `failed`  —— 网络或协议层失败（可重试）
      · `skipped` —— 国际版没有这个活动，未发请求
    """
    if not supports_compensation(realm):
        # 公告只面向国内版（原话「面向 WorkBuddy 国内版全量用户」）；国际版连这个
        # 模块都没有，打过去只会白吃一次 4xx。注意不能再用 supports_checkin：
        # 国际版签到已放开，补偿仍然只属于国内版。
        return 'skipped', 0, '国际版无此活动，已跳过'
    try:
        async with _account_http_client(access_token if isinstance(access_token, dict) else {}) as client:
            resp = await client.post(
                f'{billing_base(realm)}{COMPENSATION_CLAIM_PATH}',
                json={},
                headers=_billing_hdr(realm, access_token),
            )
        code, data = _envelope(resp)
        if code == 0:
            credit = 0
            if isinstance(data, dict):
                raw = data.get('credit')
                if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                    credit = int(raw)
            return 'claimed', credit, ('已领取 +%d 积分' % credit) if credit else '已领取（回执未给积分数）'
        # 业务错误：**不是**故障（HTTP 多半还是 200，只是信封里的 code != 0）
        return 'nothing', 0, f'无可领补偿（code={code}）'
    except Exception as exc:  # noqa: BLE001
        return 'failed', 0, f'领取异常: {err_text(exc)}'


def compensation_already_claimed(data: object) -> bool:
    """补偿状态回执是否表示「已经领过」。

    字段按网页 bundle 的口径解析，且**宽容**：三个字段任一能证明领过就算领过
    （`claimed` 布尔 / `claimed_at` 时间 / `claimed_text` 文案）。字段全缺时返回
    False —— 那表示我们认不出这个结构，此时应继续尝试领取，而不是当成「已领」
    把机会放过（认不出 ≠ 领过了）。
    """
    if not isinstance(data, dict):
        return False
    if data.get('claimed') is True:
        return True
    for key in ('claimed_at', 'claimed_text'):
        value = data.get(key)
        if value not in (None, '', 0):
            return True
    return False


def _unique_object(pairs: list[tuple[str, Any]]) -> dict:
    # 账单回执里重复的 code/uid 不能后者覆盖前者，大小写别名也算重复。
    out = {str(key).lower(): value for key, value in pairs}
    if len(out) != len(pairs):
        raise ValueError
    return out


def _credit_401_code(body: dict, headers) -> int:
    """仅无认证挑战和业务拒绝的外层 401 可按明确的账单限流处理。

    2026-12-29 #440：账单外壳可能是 401 + 业务码 429/6020（限流/排队），
    直接当成登录失效会让健康账号被标「需重登」。带 WWW-Authenticate 的
    401 仍是明确拒绝；内部 401 也保持认证语义。
    """
    if isinstance(headers, Mapping) and any(
            str(k).lower() == 'www-authenticate' and str(v).strip() for k, v in headers.items()):
        return 401
    error = body.get('error')
    if isinstance(error, str) and error.strip().casefold() in ('401', 'invalid_token', 'auth_rejected', 'unauthorized'):
        return 401
    rates = set()
    for node in (body, error, body.get('data'), body.get('exterror'),
                 error.get('data') if isinstance(error, dict) else None):
        if not isinstance(node, dict):
            continue
        for key in ('code', 'errcode', 'error_code'):
            value = str(node.get(key, '')).strip()
            if value in ('429', '6020'):
                rates.add(int(value))
            elif value not in ('', '0', '200', '400') and not (node is body and key == 'code' and value == '401'):
                return 401
    return min(rates, default=401)


def _credit_envelope(resp: httpx.Response) -> tuple[int | None, Any]:
    # 与 _response_auth_signal 接受的状态保持一致：跳转、路由错误和请求超时
    # 的正文即使带着旧 401 或 12153，也不能累计登录失败。
    status = getattr(resp, 'status_code', 200)
    if status not in (200, 400, 401, 403):
        # 保留 HTTP 状态作为失败码，调用方据此区分限流/服务端故障；
        # 但不读正文，避免旧 401/12153 被当成登录失效的证据。
        return status, None
    raw = getattr(resp, 'content', None)
    headers = getattr(resp, 'headers', None)
    # 缓存或超大的账单不能确认登录失败，也不能作为余额恢复证据。
    if ((isinstance(raw, bytes) and len(raw) > 1 << 20)
            or (isinstance(headers, Mapping) and headers.get('Age') not in (None, '0'))):
        return None, None
    code, data = _envelope(resp)
    # 旧账单既不能触发重登，也不能清除已确认的告警，只保留明确的限流码。
    if ((status != 200 or code not in (0, 200))
            and isinstance(raw, bytes) and raw.removeprefix(b'\xef\xbb\xbf').lstrip().startswith(b'{')):
        try:
            body = json.loads(raw, object_pairs_hook=_unique_object)
        except (ValueError, RecursionError):
            return None, None
        if status == 401:
            return _credit_401_code(body, headers), None
    return (401, None) if status == 401 else (code, data)


async def fetch_credits(auth: dict) -> tuple[bool, int | float | None, str, list[dict]]:
    """查询账号**实时**积分余额与各套餐到期时间。

    为什么必须由管理端自己查：workbuddy2api 只在它的定时任务
    （签到 / 保活时刻）刷新 credits，之后 /status 里一直是旧值；
    手动签到也不会触发它刷新。因此要拿到当前余额只能直接调腾讯接口。

    口径与上游保持一致：优先取套餐的 CycleCapacityRemain，
    无 Cycle 字段时退回 CapacityRemain（见 upstream.packageRemainUsed）。

    端点按 WorkBuddy 5.14.2 客户端对齐：余额读资源汇总
    `/billing/meter/get-user-resource-summary`（无 `/v2` 前缀），到期批次按需补查
    paid / free 明细；旧的 `/billing/meter/get-user-resource` 已从客户端移除，
    但服务端仍可能回旧 Accounts 信封，两种形状都接住。

    返回 (ok, credits, message, expiries)。

    expiries 是 [{'at': epoch 秒, 'amount': 额度}]，按到期时间升序，**只含仍有
    余额的套餐**（余额为 0 的套餐到期与否不影响任何决策）。上游只用它算一个
    「快过期总额」的数字、不下发到期时刻，所以倒计时只能我们自己在这里取。
    """
    access_token = str(auth.get('access_token') or '')
    if not access_token:
        return False, None, '该账号无有效 accessToken', []
    realm = realm_of(auth)

    enterprise_id = str(auth.get('enterprise_id') or '').strip()
    try:
        # 头走 billing 域（带 X-User-Id / X-Enterprise-Id / X-Tenant-Id 身份头，
        # 对齐上游 BillingHeaders）。企业与个人两条路共用同一份头。
        hdr = _billing_hdr(realm, auth)

        # ── 企业账号：额度不在个人「资源包」体系内 ──────────────
        # 个人端点对企业账号恒返回空 Accounts（我校的
        # _extract_resource_accounts 解析不出来 → "响应结构无法识别" → 显示 0）。
        # 企业额度必须走专用端点 get-enterprise-user-usage。
        #
        # 口径差异（与个人接口**相反**，极易搞错）：
        #   个人：CapacityRemain 就是「剩余」
        #   企业：credit 是**本周期已用**，limitNum 是**分配给该账号的额度**
        #        → remain = limitNum - credit
        #   limitNum == -1 表示不限量
        if enterprise_id:
            return await _fetch_enterprise_credits(realm, auth, hdr)

        # 个人余额：WorkBuddy 5.14.2 起客户端改走资源汇总（无 /v2 前缀），
        # 旧 get-user-resource 已从客户端移除。新路径仍可能回旧 Accounts 信封，
        # 两条形状都接住；明细（paid / free packages）只用来补到期批次，不参与
        # 余额合计——明细失败时仍保留汇总余额。
        base = billing_base(realm)
        async with _account_http_client(auth) as client:
            resp = await client.post(
                f'{base}{RESOURCE_SUMMARY_PATH}', json={},
                headers=_resource_headers(realm, auth))
            code, data = _credit_envelope(resp)
            if code not in (0, 200) or not data:
                return False, None, f'查询失败 code={code}', []

            packages = _extract_resource_packages(data)
            accounts = _extract_resource_accounts(data)
            if packages is None and accounts is None:
                return False, None, '响应结构无法识别', []

            if packages is None:
                total, expiries = _aggregate_legacy_accounts(accounts or [])
                return True, _round_credits(total), '查询成功', expiries

            total, expiries, missing = _aggregate_resource_packages(
                packages, str(auth.get('uid') or ''))
            if missing:
                detail_hdr = _resource_headers(realm, auth)
                for kind in ('paid', 'free'):
                    codes = sorted(c for c, cat in _RESOURCE_CATEGORIES.items()
                                   if cat == kind and c in missing)
                    if not codes:
                        continue
                    try:
                        rows = await _fetch_resource_package_rows(
                            client, base, realm, auth, kind, codes, detail_hdr)
                    except Exception:  # noqa: BLE001 —— 明细失败只丢到期批次
                        logger.debug('资源明细查询失败 kind=%s', kind, exc_info=True)
                        continue
                    for code in codes:
                        batch_total = 0.0
                        batches: list[dict] = []
                        for row in rows:
                            if not isinstance(row, dict):
                                continue
                            if not _owned_by(row, str(auth.get('uid') or '')):
                                continue
                            row_code = str(_ci_get(row, 'PackageCode') or '').strip()
                            if row_code != code:
                                continue
                            try:
                                remain = _summary_package_remain(row)
                            except ValueError:
                                continue
                            if remain is None:
                                continue
                            batch_total += remain
                            if remain <= 0:
                                continue
                            at = _resource_expiry(row, _single_period(row))
                            if at is not None:
                                batches.append({'at': at,
                                                'amount': _round_credits(remain),
                                                'created': _package_created(row)})
                        # 明细合计与汇总一致才采信批次，避免把别的包算进到期桶。
                        if _close(batch_total, missing[code]):
                            expiries.extend(batches)
            expiries.sort(key=lambda e: e['at'])
            return True, _round_credits(total), '查询成功', expiries
    except Exception as exc:  # noqa: BLE001
        return False, None, f'查询异常: {err_text(exc)}', []



PROFILE_PATH = '/console/account'


async def fetch_account_profile(auth: dict) -> str:
    """拉取账号最新昵称（GET {web_base}/console/account）。

    上游改名后，本地凭证文件里的 `account.nickname` 不会自己更新——以前只能等
    用户重新扫码登录。这里给面板**手动刷新**路径补一条只读查询，把显示名追平。

    ## 隐私边界（重要）

    这个响应里带手机号（`phoneNumber`）等个人敏感字段。本函数**只解析 uid 与
    nickname**：其余字段连变量都不落，不写日志、不回显、不透传给调用方。
    uid 只做一致性核对——响应 uid 与凭证不符时报错（防串号，宁可不同步）。

    失败（网络 / 业务码 / uid 不一致）一律抛异常，由调用方静默跳过：资料同步
    是「顺手更新显示名」，不该影响余额刷新结果。

    ## 响应形态

    实测两种都出现过：信封 `{code:0,msg:…,data:{uid,nickname}}`，以及**顶层平铺**
    的 `{uid,nickname}`（后者没有 code 字段，只看 data 会得到空对象）。这里统一
    归一到同一个 dict 再读字段。

    空昵称按**失败**返回：调用方拿到空串什么也做不了（`set_account_nickname` 对
    空串直接判未变化），整批都拿不到昵称时会表现为「什么都没发生」，宁可计成失败。
    """
    token = str(auth.get('access_token') or '')
    if not token:
        raise RuntimeError('无有效 accessToken')
    realm = realm_of(auth)
    base = web_base(realm)
    headers = _hdr(realm, token, str(auth.get('uid') or '') or None)
    # 与官方 Web 页面同形态（上游 FetchAccountProfile 同口径）：Bearer + web 平台头。
    # 其余风控头保留（本面板直连腾讯的请求都带），但 Web 接口不是 JSON POST，
    # Content-Type 去掉更贴近真实页面。
    headers.pop('Content-Type', None)
    headers['Accept'] = 'application/json, text/plain, */*'
    headers['x-client-platform'] = 'web'
    headers['Origin'] = base
    headers['Referer'] = f'{base}/profile/account-settings'

    async with _account_http_client(auth) as client:
        resp = await client.get(f'{base}{PROFILE_PATH}', headers=headers)
    try:
        env = resp.json()
    except Exception:  # noqa: BLE001
        env = None
    if not isinstance(env, dict):
        # 只报状态：body 里可能有手机号。
        raise RuntimeError(f'账号资料接口失败（HTTP {resp.status_code}，响应不是对象）')
    code = 0
    body = env
    if 'code' in env:
        try:
            code = int(env.get('code') or 0)
        except (TypeError, ValueError):
            code = -1
        data = env.get('data')
        if isinstance(data, dict):
            body = data
        # 信封里没有 data 时回落到顶层平铺（参考仓 d78131ba 的判形态口径）。
    if resp.status_code != 200 or code != 0:
        # 只报状态/业务码：body 里可能有手机号。
        raise RuntimeError(f'账号资料接口失败（HTTP {resp.status_code}, code={code}）')
    got_uid = str(body.get('uid') or '')
    want_uid = str(auth.get('uid') or '')
    if got_uid and want_uid and got_uid != want_uid:
        raise RuntimeError('账号资料 uid 与凭证不一致，已丢弃（防串号）')
    nickname = str(body.get('nickname') or '').strip()
    if not nickname:
        raise RuntimeError('账号资料里没有昵称')
    return nickname


def _enterprise_cycle_expiry(data: dict) -> int | None:
    """解析企业额度的周期结束时间（cycleEndTime，UTC+8 墙钟字符串）。

    上游格式 "2026-11-13 23:59:59"，与个人套餐 CycleEndTime 同口径。
    解析失败返回 None —— 调用方据此跳过 expiries，不让倒计时显示错时间。
    """
    raw = str(data.get('cycleEndTime') or '').strip()
    if not raw:
        return None
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S'):
        try:
            st = time.strptime(raw, fmt)
        except (ValueError, OverflowError):
            continue
        # 上游给的是 UTC+8 墙钟。calendar.timegm 按 UTC 解释 st，
        # 减 8 小时即得到该墙钟对应的真实 epoch。
        return int(calendar.timegm(st) - 8 * 3600)
    return None


async def _fetch_enterprise_credits(
    realm: Realm, auth: dict, hdr: dict
) -> tuple[bool, int | float | None, str, list[dict]]:
    """企业账号额度查询（get-enterprise-user-usage）。

    返回与 fetch_credits 同结构：(ok, credits, message, expiries)。
    口径：上游 credit 是**已用**、limitNum 是**配额**，
    故 remain = limitNum - credit（与个人接口语义相反）。
    """
    path = '/v2/billing/meter/get-enterprise-user-usage'
    try:
        async with _account_http_client(auth) as client:
            resp = await client.post(
                f'{billing_base(realm)}{path}', json={}, headers=hdr
            )
        code, data = _credit_envelope(resp)
        if code != 0 or not isinstance(data, dict):
            return False, None, f'企业额度查询失败 code={code}', []

        raw_limit = data.get('limitNum')
        limit = float(raw_limit) if raw_limit is not None else 0.0
        if limit < 0:
            return True, None, '企业额度不限量', []

        used = float(data.get('credit') or 0.0)
        remain = max(0.0, limit - used)
        credits = _round_credits(remain)

        expiries: list[dict] = []
        at = _enterprise_cycle_expiry(data)
        if at is not None and remain > 0:
            expiries.append({'at': at, 'amount': credits})
        return True, credits, '查询成功（企业额度）', expiries
    except Exception as exc:  # noqa: BLE001
        return False, None, f'企业额度查询异常: {err_text(exc)}', []


async def fetch_models(auth: dict) -> tuple[bool, list | str]:
    """拉取该账号可用的 CLI 模型（含显示名、上下文、最大输出、推理档位）。

    为什么要管理端自己拉、而不是用上游的 /v1/models：上游把腾讯返回的
    `name`（显示名）和 `reasoning.supportedEfforts`（推理档位）**丢掉了**，
    只暴露 id / context_length / max_output_tokens。要做「模型中心」这类
    带显示名与能力的展示，只能照上游约定直连腾讯接口（同一路径、同一信封）。

    **模型目录是两级取数**（照官方客户端，上游 2026-09-15 commit 0adc345 修的同
    一件事）：企业端点（国内 `/console/...`、国际 `/v2/...` → `/console/...`）**加上**
    `/v3/config`。只探测企业端点会丢掉 `/v3/config` 独有的模型——实测国际版少了
    `deepseek-v4.1-flash`、`gpt-6-astra`、`hy4-preview-f`、`kimi-k2.8-preview`
    四个（用户报的「国际版没有 DeepSeek」即此）。两路**并发**，任一路失败降级用
    另一路（都失败才算失败）。

    两域口径各自保留（上游两域各走各的解析）：
      - 国内版（上游 FetchModels）：企业端点按 agents 的 `cli` 列表过滤；
      - 国际版（上游 parseGlobalModelNames）：企业端点取 `data.models` **全量**，
        不看 agents——国际版模型目录不由国内版的 `cli` 白名单定义；
      - `/v3/config` 两域都是**全量**（它没有 agents），但要过非对话过滤。
      - `disabled` 的条目不收录，跳过无 id 的条目。

    合并口径与上游一致：`/v3/config` 条目为主（同 id 时字段以它为准），企业端点
    只补它没有的模型；输出顺序稳定（v3 在前、企业端点补充项在后）。

    返回 (ok, models 或错误信息)。不含任何凭据。
    """
    access_token = str(auth.get('access_token') or '')
    if not access_token:
        return False, '该账号无有效 accessToken'
    realm = realm_of(auth)
    uid = str(auth.get('uid') or '')
    enterprise_paths = (
        ['/v2/enterprises/personal/models', '/console/enterprises/personal/models']
        if realm == GLOBAL
        else ['/console/enterprises/personal/models']
    )

    async def _probe(paths: list[str]) -> tuple[object | None, str]:
        """按候选路径顺序取第一个成功响应，返回 (data, 错误说明)。"""
        last_code = -1
        try:
            async with _account_http_client(auth) as client:
                for path in paths:
                    resp = await client.get(
                        f'{chat_base(realm)}{path}',
                        headers=_hdr(realm, access_token, uid),
                    )
                    code, body = _envelope(resp)
                    last_code = code
                    if code == 0 and isinstance(body, (dict, list)):
                        return body, ''
            return None, f'code={last_code}'
        except Exception as exc:  # noqa: BLE001
            return None, f'异常: {err_text(exc)}'

    # 两路并发：串行会把模型中心的等待时间翻倍，而两路互不依赖。
    ent_res, v3_res = await asyncio.gather(
        _probe(enterprise_paths),
        _probe([V3_CONFIG_PATH]),
    )
    ent_data, ent_err = ent_res
    v3_data, v3_err = v3_res
    if ent_data is None and v3_data is None:
        return False, f'模型接口返回 {ent_err}（/v3/config 亦失败：{v3_err}）'

    # 各自解析成「id → 条目」再合并。解析函数与 order 分离，是为了让合并
    # 能按「主路原序在前、补缺项在后」输出，而不是依赖字典的插入序。
    ent_items, ent_order = _parse_model_payload(ent_data, realm)
    v3_items, v3_order = _parse_model_payload(v3_data, realm)
    if not ent_items and not v3_items:
        return False, '模型接口未返回任何可用模型'

    merged: dict[str, dict] = {}
    order: list[str] = []
    for items, ids in ((v3_items, v3_order), (ent_items, ent_order)):
        for mid in ids:
            if mid in merged:
                continue
            merged[mid] = items[mid]
            order.append(mid)
    for mid, item in merged.items():
        item.update(_image_capability(ent_items.get(mid), v3_items.get(mid)))
    out = [merged[i] for i in order]
    if not out:
        return False, '模型接口未返回任何可用模型'
    return True, out


def _image_capability(enterprise: dict | None, config_v3: dict | None) -> dict:
    """Platform image-input declarations, not native model multimodality.

    Contradictory official declarations are unknown, never silently overridden.
    Missing/malformed values remain unknown rather than becoming False or True.
    """
    sources = {}
    for label, item in (('enterprise_models', enterprise), ('v3_config', config_v3)):
        if item is not None:
            value = item.get('supports_images')
            sources[label] = value if type(value) is bool else None
    known = {v for v in sources.values() if type(v) is bool}
    conflict = len(known) > 1
    return {
        'supports_images': next(iter(known)) if len(known) == 1 else None,
        'image_input_conflict': conflict,
        'image_input_sources': sources,
    }


def _parse_model_payload(data: object, realm: Realm) -> tuple[dict[str, dict], list[str]]:
    """把一路响应解析成「id → 条目」与输出顺序。

    容忍两种形态：对象列表（常规）与字符串数组（窄表，只有模型名）。
    国内版的企业端点按 agents 的 `cli` 列表过滤；国际版与 /v3 全量。
    """
    # 窄表形态：data 直接是模型名字符串数组（上游 parseGlobalModelNames 兼容）。
    if isinstance(data, list):
        items: dict[str, dict] = {}
        order: list[str] = []
        for raw in data:
            mid = str(raw).strip()
            if mid and mid not in items:
                items[mid] = {'id': mid}
                order.append(mid)
        return items, order

    if not isinstance(data, dict):
        return {}, []

    raw_models = data.get('models') if isinstance(data.get('models'), list) else []
    agents = data.get('agents') if isinstance(data.get('agents'), list) else []

    # 国内版才用 agents 的 `cli` 白名单；国际版取全量。窄表的 v3 响应没有 agents，
    # 自然走全量。
    cli_ids: list[str] = []
    if realm != GLOBAL:
        for ag in agents:
            if isinstance(ag, dict) and ag.get('name') == 'cli':
                ids = ag.get('models')
                if isinstance(ids, list):
                    cli_ids = [str(x) for x in ids if x]
                break

    info: dict[str, dict] = {}
    for m in raw_models:
        if not isinstance(m, dict) or not m.get('id'):
            continue
        reasoning = m.get('reasoning') if isinstance(m.get('reasoning'), dict) else {}
        efforts = reasoning.get('supportedEfforts')
        mid = str(m['id'])
        tags = m.get('tags') if isinstance(m.get('tags'), list) else []
        info[mid] = {
            'id': mid,
            'name': str(m.get('name') or '').strip(),
            'context_length': _as_int(m.get('maxInputTokens')),
            'max_output_tokens': _as_int(m.get('maxOutputTokens')),
            'disabled': bool(m.get('disabled')),
            'efforts': [str(x) for x in efforts if x] if isinstance(efforts, list) else [],
            # 推理默认档位（上游 2026-09-14 起解析并用于 thinking 决策）。
            # 空 = 上游未声明，此时上游会回退到自己的硬编码默认。
            'default_effort': str(reasoning.get('defaultEffort') or '').strip(),
            # 官方平台图片输入声明；不代表模型原生多模态能力。
            'supports_images': m.get('supportsImages') if type(m.get('supportsImages')) is bool else None,
            # ── 以下为上游 2026-09-15 补齐的模型目录字段（我们直连腾讯，本就能取到）──
            # 说明：字段名照上游 dynModelEntry 的 JSON 标签（descriptionZh / credits /
            # tags / vendor …），那是它从同一接口解析出来的实测结果，不是猜的。
            'description': str(m.get('descriptionZh') or '').strip(),
            # 积分倍率原文（如 "x0.05"）：同一个 prompt 在不同模型上的扣费倍率，
            # 用户据此挑更省的模型。仅展示，不参与选号（与上游口径一致）。
            'credits': str(m.get('credits') or '').strip(),
            'vendor': str(m.get('vendor') or '').strip(),
            'tags': [str(t) for t in tags if t],
            'is_default': bool(m.get('isDefault')),
            'supports_reasoning': bool(m.get('supportsReasoning')),
            'supports_tool_call': bool(m.get('supportsToolCall')),
            'only_reasoning': bool(m.get('onlyReasoning')),
            # 推理摘要模式（如 "auto"）；与 supportedEfforts 不同源
            'reasoning_summary': str(reasoning.get('summary') or '').strip(),
            # 非对话过滤（nes- / 输出≤256 / text-to-image）：**国内版全域**适用
            # （上游在 CN 的 console 与 v3 两路都做）。国际版不做——那套规则源自
            # 国内版 harness，套到国际版会重犯「用国内版口径裁剪国际版」的错误。
            '_non_chat': realm != GLOBAL and _non_chat_model(
                mid, _as_int(m.get('maxOutputTokens')), tags),
        }

    # 国内版：cli 列表为空时退回全部未禁用模型（上游此时直接报错，但管理端只是
    # 展示，给个可用列表比整页空白更有用，来源会在 UI 上如实标注）。
    # 国际版与 /v3：未取 cli_ids（空）→ 天然走全量。
    ids = cli_ids or list(info.keys())
    items = {}
    order = []
    for i in ids:
        item = info.get(i)
        if not item or item['disabled']:
            continue
        # 内部标记一律去掉（无论是否命中过滤）——否则它会随 API 响应漏到前端
        if item.pop('_non_chat', False):
            continue
        items[i] = item
        order.append(i)
    return items, order


# 非对话模型的 tag 白名单（剔除）。除上游已有的 `text-to-image`，这里补上
# **视频 / 音频**这类「产出不是文本」的模型（issue #461）。
#
# 为什么必须剔：模型中心是给人**挑模型**的地方，而本网关只转发 chat 协议。
# 列出 `kling-video-v3` 这种视频模型，用户选它 → 调用必然失败，且失败信息
# 讲的是「模型不支持」，用户很难判断是网关的问题还是模型本身不能这么用。
# 这与 `text-to-image` 是同一类问题，只是当初只想到图片。
_NON_CHAT_TAGS = frozenset({
    'text-to-image',
    'text-to-video',
    'image-to-video',
    'image-to-image',
    'text-to-speech',
    'text-to-audio',
    'video-generation',
    'audio-generation',
    # 保留字，防上游将来用更宽的名字
    'video',
    'audio',
})

# id 里出现这些**完整片段**即视为非对话模型。
#
# 刻意收得紧一点：只要裸的 `video` 会把「视频理解」这类**多模态对话**模型也剔掉
# （它们能读视频、但产出仍是文本，是能用的）。所以只认「生成类」的组合形态。
_NON_CHAT_ID_MARKERS = (
    '-video-',          # kling-video-v3 / minimax-video-h3 这类
    'video-gen',
    '-tts', 'tts-',
    'text-to-image', 'image-to-video', 'image-to-image',
    '-audio-gen', 'audio-gen-',
)
# 以这些**结尾**的也剔：`hunyuan-video` 这种没有后缀版本号，上面那组片段匹配不到。
# 单独一组而不是塞进上面，是因为「结尾」比「片段」更强——`xxx-video` 一定是视频
# 模型，而 `video-xxx` 可能是视频理解。
_NON_CHAT_ID_SUFFIXES = ('-video', '-tts', '-audio')


# 明确是**多模态对话**的 id 片段：能读图/视频/音频，但产出仍是文本，是可用的。
# 先于 `_NON_CHAT_ID_MARKERS` 判定 —— 否则 `xxx-video-understanding` 这种会被
# 视频规则误伤。宁可漏剔一个，也别剔掉用户能用的模型。
_CHAT_MULTIMODAL_MARKERS = ('understanding', '-vl', 'vl-', 'vision', 'multimodal', 'omni')


def _non_chat_model(mid: str, max_output_tokens: int, tags: list) -> bool:
    """是否非对话模型（应从可选列表里剔除）。

    镜像上游 nonChatModel（2026-09-14 新增，来源 harness buddy.ts:547-555），
    并在其上补了视频/音频（issue #461）：
      * id 前缀 `nes-` / `completion-` / `codewise-`：嵌入 / 补全 / 代码专用，
        选了会报 `code=11102`；
      * `maxOutputTokens <= 256`：输出上限过小，属 tiny 非对话模型；
      * tags 命中 `_NON_CHAT_TAGS`（图片 / 视频 / 音频生成）；
      * id 里带生成类片段（视频模型的命名没有统一前缀，见上）。

    为什么要跟：模型中心是给用户**挑模型**的地方，列出选不了的东西
    等于制造一次必然失败的尝试。

    ⚠️ 只在国内版生效（调用方按 `realm != GLOBAL` 判定）：那套规则源自国内版
    harness，套到国际版会重犯「用国内版口径裁剪国际版」的错误。
    """
    low = (mid or '').strip().lower()
    if low.startswith(('nes-', 'completion-', 'codewise-')):
        return True
    if 0 < max_output_tokens <= 256:
        return True
    if any(str(t).strip().lower() in _NON_CHAT_TAGS for t in tags):
        return True
    # 多模态**对话**优先放行：它们读视频/图片但产出文本，剔掉就是误伤
    if any(marker in low for marker in _CHAT_MULTIMODAL_MARKERS):
        return False
    if any(low.endswith(suffix) for suffix in _NON_CHAT_ID_SUFFIXES):
        return True
    return any(marker in low for marker in _NON_CHAT_ID_MARKERS)


def _as_int(v: object) -> int:
    try:
        return int(v)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def _extract_resource_accounts(data: object) -> list | None:
    """不同层级的信封包装，尽量把套餐数组取出来。"""
    cur = data
    for _ in range(4):
        if isinstance(cur, dict):
            for key in ('Accounts', 'accounts'):
                if key in cur and isinstance(cur[key], list):
                    return cur[key]
            # 逐层下钻：Response / Data / data 等
            for key in ('Response', 'Data', 'data', 'response'):
                if isinstance(cur.get(key), (dict, list)):
                    cur = cur[key]
                    break
            else:
                return None
        elif isinstance(cur, list):
            return cur
        else:
            return None
    return None


def _extract_resource_packages(data: object) -> list | None:
    """从资源汇总响应里取 Packages 数组（兼容大小写与外层信封）。"""
    cur = data
    for _ in range(4):
        if isinstance(cur, dict):
            for key in ('Packages', 'packages'):
                if key in cur:
                    value = cur[key]
                    return value if isinstance(value, list) else None
            for key in ('Response', 'Data', 'data', 'response'):
                if isinstance(cur.get(key), (dict, list)):
                    cur = cur[key]
                    break
            else:
                return None
        elif isinstance(cur, list):
            return cur
        else:
            return None
    return None


def _flex_number(value: object) -> float | None:
    """解析数值或数字字符串（5.14.2 账单的 *Precise 字段是字符串小数）。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        out = float(value)
        return out if math.isfinite(out) else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            out = float(text)
        except ValueError:
            return None
        return out if math.isfinite(out) else None
    return None


def _ci_get(item: dict, *keys: str) -> object:
    """按大小写不敏感取字段（5.14.2 的 free 明细会下发小写字段名）。"""
    for key in keys:
        if key in item and item[key] is not None:
            return item[key]
    lowered = {str(k).lower(): v for k, v in item.items()}
    for key in keys:
        value = lowered.get(key.lower())
        if value is not None:
            return value
    return None


def _first_flex(item: dict, *keys: str) -> float | None:
    for key in keys:
        if key in item and item[key] is not None:
            value = _flex_number(item[key])
            if value is not None:
                return value
    lowered = {str(k).lower(): v for k, v in item.items()}
    for key in keys:
        value = lowered.get(key.lower())
        if value is not None:
            parsed = _flex_number(value)
            if parsed is not None:
                return parsed
    return None


def _single_period(item: dict) -> dict:
    """取 `SlicePeriodUsageDetails` 的唯一周期（多个 / 非对象按缺失处理）。"""
    raw = _ci_get(item, 'SlicePeriodUsageDetails')
    if raw is None:
        return {}
    if not isinstance(raw, list) or len(raw) != 1:
        return {}
    if not isinstance(raw[0], dict):
        raise ValueError('SlicePeriodUsageDetails 周期不是对象')
    return raw[0]


def _resource_unit_kind(item: dict, period: dict) -> str:
    """`credit` / `point` / `unknown`：外层与周期里的单位字段合起来判。"""
    units: list[str] = []
    for source in (item, period):
        if not isinstance(source, dict):
            continue
        for key in ('CapacityUnit', 'OriginUnit'):
            value = _ci_get(source, key)
            if value is not None:
                if not isinstance(value, str):
                    return 'unknown'
                units.append(value.strip().lower())
    if any(u not in ('', 'credit', 'credits', 'point', 'points') for u in units):
        return 'unknown'
    has_credit = any(u in ('credit', 'credits') for u in units)
    has_point = any(u in ('point', 'points') for u in units)
    if has_credit and has_point:
        return 'unknown'
    if has_point:
        return 'point'
    return 'credit'


def _close(left: float, right: float) -> bool:
    """两个金额是否相等（定点小数的浮点误差容忍，按量级放宽）。"""
    scale = max(1.0, abs(left), abs(right))
    return abs(left - right) <= 1e-6 * scale


def _summary_package_remain(item: dict) -> float | None:
    """单个资源包的剩余积分（5.14.2 汇总 / 明细共用）；资源点包返回 None。

    口径与上游 Go `resourceItems` 对齐：优先 Cycle 三字段（*Precise → 汇总口径的
    CycleTotal/CycleRemain/CycleUsed），缺失时回退 Capacity / SlicePeriodCapacity。
    `CycleFrozenCapacity` 是「冻结额度」：当已用量还没把冻结部分算进去时，可用
    余额要减掉冻结额（上游 `availableCycleCredits`）。
    """
    period = _single_period(item)
    unit = _resource_unit_kind(item, period)
    if unit == 'point':
        return None
    if unit != 'credit':
        raise ValueError('套餐额度单位无法识别')
    merged = dict(item)
    lowered_merged = {str(k).lower() for k in merged}
    for key, value in period.items():
        if key not in merged or merged[key] is None:
            merged[key] = value
        low = str(key).lower()
        if low not in lowered_merged:
            merged[low] = value

    remain = _first_flex(merged, 'CycleCapacityRemainPrecise', 'CycleRemainCapacity',
                         'CycleCapacityRemain')
    size = _first_flex(merged, 'CycleCapacitySizePrecise', 'CycleTotalCapacity',
                       'CycleCapacitySize')
    used = _first_flex(merged, 'CycleCapacityUsedPrecise', 'CycleUsedCapacity',
                       'CycleCapacityUsed')
    if remain is None and not (size and size > 0) and not (used and used > 0):
        for prefix in ('Capacity', 'SlicePeriodCapacity'):
            remain = _first_flex(merged, f'{prefix}RemainPrecise', f'{prefix}Remain')
            size = _first_flex(merged, f'{prefix}SizePrecise', f'{prefix}Size')
            used = _first_flex(merged, f'{prefix}UsedPrecise', f'{prefix}Used')
            if remain is not None or (size and size > 0) or (used and used > 0):
                break
    if remain is None:
        raise ValueError('套餐缺少剩余额度')
    remain = max(0.0, remain)
    if size is not None and size > 0:
        if used is None:
            used = size - remain
        if used > size:
            raise ValueError('套餐已用额度超过总量')
        available = size - used
        if remain > available and not _close(remain, available):
            raise ValueError('套餐剩余额度与已用额度对不上')
        if remain > available:
            remain = available
        frozen = _first_flex(merged, 'CycleFrozenCapacity') or 0.0
        if frozen > 0:
            # 冻结额还没被计入已用时，从可用余额里扣掉（上游 availableCycleCredits）。
            if _close(available - remain, frozen):
                pass
            elif _close(available, remain) and frozen <= remain:
                remain -= frozen
            else:
                raise ValueError('套餐冻结额度无法核对')
    return remain


def _resource_expiry_value(raw: object) -> int | None:
    """到期时间 → epoch 秒。支持秒 / 毫秒数字、数字串、ISO 与 UTC+8 墙钟串。"""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float)):
        number = float(raw)
        if not math.isfinite(number) or number <= 0:
            return None
        seconds = number / 1000.0 if number >= 1e12 else number
        return int(seconds) if 0 < seconds < 253402214400 else None
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if re.fullmatch(r'[0-9]{1,16}', text):
        number = int(text)
        if number <= 0:
            return None
        seconds = number / 1000.0 if number >= 1e12 else float(number)
        return int(seconds) if 0 < seconds < 253402214400 else None
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}', text):
        try:
            naive = datetime.strptime(text, '%Y-%m-%d')
        except ValueError:
            return None
        return int(naive.replace(tzinfo=_PACKAGE_END_TZ).timestamp())
    iso = text[:-1] + '+00:00' if text.endswith(('Z', 'z')) else text
    try:
        parsed = datetime.fromisoformat(iso)
    except ValueError:
        parsed = None
    if parsed is not None:
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=_PACKAGE_END_TZ)
        return int(parsed.timestamp())
    try:
        naive = datetime.strptime(text, _PACKAGE_END_LAYOUT)
    except ValueError:
        return None
    return int(naive.replace(tzinfo=_PACKAGE_END_TZ).timestamp())


def _resource_expiry(item: dict, period: dict) -> int | None:
    """按 5.14.2 客户端顺序取到期时刻：DeductionEndTime → ExpiredTime → CycleEndTime。"""
    for key in ('DeductionEndTime', 'ExpiredTime', 'CycleEndTime'):
        for source in (item, period):
            if isinstance(source, dict):
                raw = _ci_get(source, key)
                if raw is not None:
                    at = _resource_expiry_value(raw)
                    if at is not None:
                        return at
    return None


def _resource_headers(realm: Realm, auth: dict) -> dict:
    """资源包接口请求头：billing 头 + `Accept-Language: zh|en`（5.14.2 客户端口径）。"""
    hdr = _billing_hdr(realm, auth)
    hdr['Accept-Language'] = 'en' if realm == GLOBAL else 'zh'
    return hdr


def _free_slice_period(now: float | None = None) -> tuple[str, str]:
    """免费包明细的当日窗口（本地时间，同客户端 buildSlicePeriodRange）。"""
    local = time.localtime(now if now is not None else time.time())
    return (time.strftime('%Y-%m-%d 00:00:00', local),
            time.strftime('%Y-%m-%d 23:59:59', local))


async def _fetch_resource_package_rows(client, base: str, realm: Realm, auth: dict,
                                       kind: str, codes: list[str], hdr: dict) -> list:
    """补查 paid / free 套餐明细（只用于到期批次，不参与余额合计）。"""
    path = (RESOURCE_PAID_PACKAGES_PATH if kind == 'paid'
            else RESOURCE_FREE_PACKAGES_PATH)
    body: dict = {
        'PageNumber': 1,
        'PageSize': _RESOURCE_DETAIL_PAGE_SIZE,
        'Status': [0, 3],
        'PackageCodes': codes,
    }
    if kind == 'paid':
        body['NeedRenewInfo'] = True
    else:
        start, end = _free_slice_period()
        body['SlicePeriodStartTime'] = start
        body['SlicePeriodEndTime'] = end
    resp = await client.post(f'{base}{path}', json=body, headers=hdr)
    code, data = _credit_envelope(resp)
    if code != 0 or not data:
        raise ValueError(f'资源明细查询失败 code={code}')
    accounts = _extract_resource_accounts(data)
    if accounts is None:
        raise ValueError('资源明细结构无法识别')
    return accounts


def _aggregate_legacy_accounts(accounts: list) -> tuple[float, list[dict]]:
    """旧 Accounts 形态的聚合（5.14.2 的 summary 路径仍可能返回旧信封）。"""
    total = 0.0
    expiries: list[dict] = []
    for item in accounts:
        if not isinstance(item, dict):
            continue
        if not _is_credit_package(item):
            continue
        remain = max(0.0, _package_remain(item))
        total += remain
        at = _package_expiry(item) if remain > 0 else None
        if at is not None:
            expiries.append({'at': at, 'amount': _round_credits(remain),
                             'created': _package_created(item)})
    expiries.sort(key=lambda e: e['at'])
    return total, expiries


def _owned_by(item: dict, uid: str) -> bool:
    """资源包是否属于本账号（上游 `ownedBy` 同口径）。

    账单里带归属字段时必须与本次凭据一致：不对上就说明这份账单不是这个账号的，
    拿它算余额会串号。字段缺失时按「无法判定 → 放行」处理（真实响应不一定回显）。
    """
    if not uid:
        return True
    for key in ('uid', 'userId', 'userid', 'user_id'):
        value = _ci_get(item, key)
        if value is None:
            continue
        return isinstance(value, str) and value.strip() == uid
    return True


def _aggregate_resource_packages(packages: list,
                                 uid: str = '') -> tuple[float, list[dict], dict[str, float]]:
    """新 Packages 形态：余额只从汇总取，缺失到期时间的包记入待补查表。"""
    total = 0.0
    expiries: list[dict] = []
    missing: dict[str, float] = {}
    seen: set[str] = set()
    for item in packages:
        if not isinstance(item, dict):
            raise ValueError('资源包不是对象')
        code = str(_ci_get(item, 'PackageCode') or '').strip()
        if not code:
            raise ValueError('资源包缺少 PackageCode')
        if not _owned_by(item, uid):
            raise ValueError('资源包归属与当前账号不一致')
        key = code.lower()
        if key in seen:
            raise ValueError('资源包编号重复')
        seen.add(key)
        remain = _summary_package_remain(item)
        if remain is None:
            continue
        total += remain
        if remain <= 0:
            continue
        period = _single_period(item)
        at = _resource_expiry(item, period)
        if at is not None:
            expiries.append({'at': at, 'amount': _round_credits(remain),
                             'created': _package_created(item)})
        elif code in _RESOURCE_CATEGORIES:
            missing[code] = missing.get(code, 0.0) + remain
    return total, expiries, missing


def _num(item: dict, key: str) -> float:
    """取数值字段，非数值（含 null / 布尔 / 字符串）一律按 0。"""
    v = item.get(key)
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return 0.0
    return float(v)


def _round_credits(v: float) -> int | float:
    """积分的对外形态：整数去掉小数尾（1000.0 → 1000），否则保留两位。"""
    return int(v) if float(v).is_integer() else round(float(v), 2)


def _is_credit_package(item: dict) -> bool:
    """该套餐是否是对话积分（CapacityUnit=credits / credit）。

    腾讯账单里混着「资源点包」：CapacityUnit/OriginUnit 是 `point`，属于云服务
    资源点，不是对话积分（issue #534：15000 资源点包被算进余额，17100 vs 实际
    2100）。只认 credits；2026-12-16 起国际版 Bonus Pack 用**单数** credit
    （#534 后续），两种都收。字段缺失/为空按 credits 兼容旧响应与测试夹具。
    """
    unit = (item.get('CapacityUnit') or item.get('capacityUnit')
            or item.get('OriginUnit') or item.get('originUnit'))
    if not isinstance(unit, str) or not unit.strip():
        return True
    return unit.strip().lower() in ('credits', 'credit')


def _package_remain(item: dict) -> float:
    """单个套餐的剩余额度，口径与上游 packageRemainUsed 逐条对齐。

    两段：有周期额度（CycleCapacitySize>0）时只看 Cycle 三字段，且把 remain 钳进
    [0, size]、再用 used 反修正一次；没有周期额度时回退 Capacity 三字段。

    钳位不是洁癖：腾讯偶发 `CycleCapacityRemain > CycleCapacitySize` 的脏数据，
    只钳负值会**高估**余额（上游为此把双份逻辑合并到了这一个函数）。
    """
    size = _num(item, 'CycleCapacitySize')
    if size > 0:
        remain = min(max(_num(item, 'CycleCapacityRemain'), 0.0), size)
        used = size - remain
        cycle_used = _num(item, 'CycleCapacityUsed')
        if cycle_used > used:
            used = cycle_used
            if size >= used:
                remain = size - used
        return remain
    return _num(item, 'CapacityRemain')


# 套餐到期时刻：布局与时区都取上游同款（packageEndLayout / softRateResetLoc）。
# 腾讯给的是 **UTC+8 墙钟**，与容器时区无关——必须显式带 +08:00 解析；若按本机
# 时区解析（mktime / fromtimestamp），西半球或 UTC 容器上算出的到期时刻会整体
# 偏移数小时，倒计时跟着错。上游用 time.ParseInLocation(layout, s, UTC+8)，
# 这里等价。
_PACKAGE_END_LAYOUT = '%Y-%m-%d %H:%M:%S'
_PACKAGE_END_TZ = timezone(timedelta(hours=8))


def _package_created(item: dict) -> int:
    """套餐到账时刻（epoch 秒）。上游 CreateTime 是毫秒时间戳。

    缺失/非法/非正数返回 0，调用方据此回退「采集时刻」——不能拿 0 当 1970 年。
    """
    raw = _ci_get(item, 'CreateTime')
    if raw is None:
        return 0
    try:
        ms = int(raw)
    except (TypeError, ValueError):
        return 0
    return ms // 1000 if ms > 0 else 0


def _package_expiry(item: dict) -> int | None:
    """套餐到期时刻（epoch 秒，绝对时刻）。字段缺失/空/解析失败 → None。

    解析失败返回 None 而不是抛错：到期时间是锦上添花的展示字段，不能因为它
    让整次积分查询失败（上游对解析失败也是保守忽略）。
    """
    raw = item.get('CycleEndTime')
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        naive = datetime.strptime(raw.strip(), _PACKAGE_END_LAYOUT)
    except ValueError:
        return None
    return int(naive.replace(tzinfo=_PACKAGE_END_TZ).timestamp())


_PROBE_MAX_BYTES = 1 << 20
# 读到首个输出后再短暂补读，捕捉紧随其后的限流/拒绝帧（#617）。
_PROBE_TAIL_SECONDS = 0.25


def _probe_event_error(event: dict) -> str | None:
    """一个 SSE 事件是否构成明确失败；正常 choices 和角色预告不参与判断。"""
    error = event.get('error')
    if error:
        if isinstance(error, dict):
            message = str(error.get('message') or error.get('msg') or '')
            try:
                nested = json.loads(message)
            except ValueError:
                nested = None
            if isinstance(nested, dict):
                error = nested
            return _explain_code(error.get('code', 500),
                                 str(error.get('msg') or error.get('message') or ''))
        return str(error)
    if event.get('code') not in (None, 0, 200):
        return _explain_code(event['code'], str(event.get('msg') or ''))
    return None


async def probe_account(auth: dict, model: str = 'glm-5.2') -> tuple[bool, str]:
    """以最小**流式**对话请求探测账号可用性。

    必须用流式：上游强制要求 stream=true，非流式会返回
    code=11101「Non-stream chat request is currently not supported」
    （见 workbuddy2api payload.go 中强制 obj["stream"]=true 的处理）。
    因此这里发起流式请求，读到首个数据块即判定可用，随即断开。

    请求头复刻上游 ChatHeaders：缺失字段用 X-No-* 约定。
    国内版带 X-Enterprise-Id / X-Domain（有值则带、否则 X-No-*）；
    国际版按上游 injectGlobalChatHeaders 固定 `X-No-Enterprise-Id: 1` +
    `X-Domain: www.workbuddy.ai`，且 chat 路径以 /console 优先、404 回落 /v2。
    """
    import time as _time

    access_token = str(auth.get('access_token') or '')
    if not access_token:
        return False, '该账号无有效 accessToken'

    realm = realm_of(auth)
    uid = str(auth.get('uid') or '')
    enterprise_id = str(auth.get('enterprise_id') or '')
    domain = str(auth.get('domain') or '')
    # 账号自带的 domain 若已是完整 URL，说明部署方指定了 base，优先采用
    base = domain if domain.startswith('http') else chat_base(realm)

    headers = _hdr(realm, access_token, uid)
    # chat 是流式路径：Accept 覆盖为流式形态（对齐上游 D6 —— 非流式默认收紧为
    # application/json，只有 chat 才声明 text/event-stream）
    headers['Accept'] = 'application/json, text/event-stream'
    headers['X-User-Id' if uid else 'X-No-User-Id'] = uid or '1'
    if realm == GLOBAL:
        # 镜像上游：国际版声明「个人账号无企业 ID」并断言国际域
        headers['X-No-Enterprise-Id'] = '1'
        headers['X-Domain'] = 'www.workbuddy.ai'
    else:
        headers['X-Enterprise-Id' if enterprise_id else 'X-No-Enterprise-Id'] = enterprise_id or '1'
        headers['X-Domain' if domain else 'X-No-Department-Info'] = domain or '1'
    headers['X-Product'] = 'SaaS'
    # 用量归属头：默认伪造官方桌面端指纹（X-Agent-Purpose + X-IDE-* 四头），
    # 与上游 2026-09-14 起的 injectAttribution 默认值一致——此前只有
    # X-Product=SaaS，在官网用量归因里是显眼的「网关特征」。
    headers.update(attribution_headers(realm))
    # 设备风控头：上游 chat 域同样注入（ChatHeaders → injectDeviceToken）。
    # 三级回退 auth 每号 > config 全局 > 文件；取不到就不发（与上游一致）。
    _dt = device_token_for(auth)
    if _dt:
        headers['X-Device-Token'] = _dt
    # 会话头族（issue #193）：上游 2026-10-16 起对**部分账号**灰度启用渠道校验，
    # 缺 X-Conversation-ID 即判 11-128「conversation id missing」—— 被灰度到的账号在
    # 探测里必红（真实对话走网关，同一族头由上游补）。这里补齐官方客户端那几支。
    #
    # **同族里各 ID 的等值关系是有语义的**（对齐上游 `injectConversationHeaders`）：
    #   · X-Conversation-ID        会话级，多轮稳定（探测只有一轮，随机即可）
    #   · X-Conversation-Request-ID 轮级聚合主键，后台按它把一次发送聚成一条
    #   · X-Request-ID == X-Conversation-Message-ID  消息级，两者**必须同值**——
    #     不同值会让一次发送被后台记成两次请求
    #   · X-Root-Request-ID == X-Conversation-Request-ID  根追踪就是轮级键
    #   · B3 链路族：TraceId 取轮级键（32 hex 合法），SpanId 取消息键前 16 位
    # 早先这里发了五个互不相关的 uuid，形态和官方客户端不一致（缺 X-Request-ID
    # 与 B3 三头、Root 也不等于轮级键），是显眼的「非官方客户端」特征。
    conv_id = uuid.uuid4().hex
    turn_id = uuid.uuid4().hex
    msg_id = uuid.uuid4().hex
    headers.update({
        'X-Conversation-ID': conv_id,
        'X-Conversation-Request-ID': turn_id,
        'X-Conversation-Message-ID': msg_id,
        'X-Request-ID': msg_id,
        'X-Root-Request-ID': turn_id,
        'X-Trace-ID': turn_id,
        'X-B3-TraceId': turn_id,
        'X-B3-SpanId': msg_id[:16],
        'X-B3-Sampled': '1',
    })

    payload = {
        'model': model,
        # **首条必须是 system**：上游要求 messages[0].role == 'system'，否则返回
        # 11-128「first message is not system prompt」。
        #
        # 为什么以前不报错：过去 prompt.mode 缺省是 custom，上游会用自有提示词
        # 在头部插一条 system；改用缺省 passthrough（2026-09-14 起）后不再插入，
        # 客户端原样透传 —— 我们这条只带 user 的探测就被拒了。
        # 探测请求是我们自己造的（不是真实客户端），所以这里显式补上。
        'messages': [
            {'role': 'system', 'content': 'You are a helpful assistant.'},
            {'role': 'user', 'content': 'ping'},
        ],
        'max_tokens': 1,
        'stream': True,
    }

    started = _time.time()
    # 路径候选：/v2 优先、/console 兜底（见 realm.chat_paths 的注释）。这里逐个尝试，
    # 触发回落的条件是**渠道校验**或 404/405：2026-10-17 上游给 /v2 加了渠道强校验，
    # 被校验到的请求回「没通过渠道校验」，而官方客户端走的 /console 正常放行 ——
    # 用户报告里的「连通性测试被拦、换 /console 就正常」正是这条。
    try:
        paths = chat_paths(realm)
        # lane='probe'：测活是**用户正在等**的那一次请求，给它独立连接池，
        # 不被并发的批量任务（刷积分/签到）挤到 pool 超时（issue #161）。
        async with _account_http_client(auth, lane='probe') as client:
            for idx, path in enumerate(paths):
                async with client.stream(
                    'POST', f'{base}{path}', json=payload, headers=headers,
                ) as resp:
                    if resp.status_code >= 400:
                        raw = (await resp.aread()).decode('utf-8', errors='replace')
                        code, msg = _parse_error_body(raw, resp.status_code)
                        channel_check = _is_channel_check(code, raw)
                        if channel_check and idx < len(paths) - 1:
                            continue  # 换下一条路径再试，别当成账号问题
                        if channel_check:
                            # 两条都被拦：说清「不是账号问题」，否则用户会以为号坏了去重扫。
                            return False, ('这次调用被上游的渠道校验拦下了（已试过 ' +
                                           '/'.join(paths) + '）—— 账号本身没问题；'
                                           '请先升级到最新版本，仍不行就把这句反馈给维护者')
                        return False, _explain_code(code, msg)
                    # SSE 心跳、角色预告和 error 帧都不代表模型可用。
                    # 只在实际输出或正常完成时成功；读到首个输出后短暂补读，
                    # 防止紧跟其后的限流/拒绝帧被「首字成功」掩盖（#617）。
                    events = streamdecode.SSEEvents(_PROBE_MAX_BYTES)
                    stream = resp.aiter_bytes()
                    buffer = b''
                    result, result_at = '', 0.0
                    try:
                        while True:
                            # 出现输出后只等一个很短的尾窗；没有输出则受整体 30s 限制。
                            waited = 30.0 if not result else max(
                                0.0, result_at + _PROBE_TAIL_SECONDS - _time.monotonic())
                            try:
                                chunk = await asyncio.wait_for(anext(stream), timeout=waited)
                            except StopAsyncIteration:
                                break
                            except TimeoutError:
                                if not result:
                                    return False, '探测超时，未返回有效模型输出'
                                break
                            buffer += chunk
                            if len(buffer) > _PROBE_MAX_BYTES:
                                return False, '探测响应格式异常'
                            offset = 0
                            while (end := buffer.find(b'\n', offset)) >= 0:
                                parsed = events.line(
                                    buffer[offset:end].decode('utf-8', errors='replace'))
                                offset = end + 1
                                if events.overflow:
                                    return False, '探测响应格式异常'
                                if not parsed:
                                    if events.done:
                                        break
                                    continue
                                event, _ = parsed
                                failure = _probe_event_error(event)
                                if failure is not None:
                                    return False, failure
                                if not result:
                                    for choice in event.get('choices') or []:
                                        delta = choice.get('delta') or choice.get('message') or {}
                                        if any(delta.get(k) for k in ('content', 'reasoning_content', 'tool_calls')) or \
                                                choice.get('finish_reason') in ('stop', 'length', 'tool_calls'):
                                            elapsed = int((_time.time() - started) * 1000)
                                            result = f'连通正常（{model}，{elapsed}ms）'
                                            result_at = _time.monotonic()
                                            break
                            buffer = buffer[offset:]
                            if events.done:
                                break
                            if result and _time.monotonic() - result_at >= _PROBE_TAIL_SECONDS:
                                return True, result
                    finally:
                        aclose = getattr(stream, 'aclose', None)
                        if aclose is not None:
                            await aclose()
                    if result:
                        return True, result
                    return False, '上游未返回有效模型输出'
        return False, '所有候选路径均不可用'
    except Exception as exc:  # noqa: BLE001
        return False, f'请求异常: {err_text(exc)}'



_PROBE_CODE_RE = re.compile(r'code=([0-9][0-9-]*)')
# 额度不足文案（与上游 ErrHardCredit 的关键词同口径，大小写不敏感）
_PROBE_CREDIT_HINTS = ('积分不足', '额度不足', '余额不足', '积分耗尽', '积分用完',
                       'insufficient credit', 'no credit', 'quota exceeded')


def classify_probe_result(ok: bool, message: str) -> tuple[str, str | None]:
    """把 `probe_account` 的 (ok, message) 映射成结构化状态（issue #270）。

    状态：ok / rate / credit / auth / no_model / error。

    为什么从 message 里回读业务码而不是另起一套请求实现：`probe_account`
    已经是**唯一**的探测请求构造点（渠道校验、路径回落、请求头都在那里），
    再复制一份必然漂移。`_explain_code` 的输出格式固定含 `code=X`，回读稳。
    """
    if ok:
        return 'ok', None
    m = _PROBE_CODE_RE.search(message or '')
    code = m.group(1) if m else None
    text = (message or '').lower()
    if code in ('11102', '14401', '11158'):
        # 11102/14401：模型 id 上游不存在（换号无用）；11158：该账号类型无权限
        # （换到有权限的号可能成功，但对该号而言同样只是「用不了这个模型」）。
        # 三种都不是账号故障，探测结果不该计入错误。
        return 'no_model', code
    if code in ('12153', '401'):
        return 'auth', code
    if code in ('6004', '429'):
        return 'rate', code
    if code in ('402', '14018'):
        return 'credit', code
    if any(h in message for h in _PROBE_CREDIT_HINTS) or 'credit' in text:
        return 'credit', code
    return 'error', code


async def probe_model(auth: dict, model: str) -> dict:
    """账号 × 模型探测（issue #270）：在 `probe_account` 之上补结构化分类。

    返回 `{status, code, message, latency_ms}`。`status='no_model'` 表示
    「该账号没有这个模型」——账号本身没问题，不计入错误。
    """
    started = time.time()
    ok, message = await probe_account(auth, model)
    status, code = classify_probe_result(ok, message)
    return {
        'status': status,
        'code': code,
        'message': message,
        'latency_ms': int((time.time() - started) * 1000),
    }


def _is_channel_check(code: object, raw: str) -> bool:
    """判上游的「渠道校验」拒绝（与上游 `IsChannelCheck` 同一口径）。

    指纹**两条同时成立**：业务码（实测体里是带横线的写法，报告方另见无横线写法，
    两种都认）**且**文案里出现渠道校验的措辞。只认码不行 —— 同一个码还承载
    「内容审核拦截」，那种要按内容问题处理（不换路径）。
    码的字面量用拼接构造：它极易手抄成 1138/1128，而判据写错不会有人发现。
    """
    text = str(code or '')
    if '11-128' not in text and '11128' not in text:
        return False
    low = raw.lower()
    return ('渠道校验' in raw or 'channel verification' in low or 'official client' in low)

def _walk_error_envelope(root: object) -> tuple[object | None, str]:
    """广度优先在整棵 JSON 里找业务码与可读文案，返回 (code|None, msg)。

    上游的判据是「**任意嵌套层**出现 code」（Go 侧 `hasBusinessCode` 是深度
    遍历整棵 JSON），而不是只读顶层。这里用 BFS 而不是 DFS：越浅的 code 越可能
    是真正的业务码，DFS 会先钻进 `data.list[0].code` 这类无关字段。

    文案与码分开找：即使没有业务码，嵌套的 `message`（`{"error":{"message":…}}`）
    也是唯一可读的成因，丢掉它等于把「积分不足」变成「上游返回 code=400」。
    """
    queue: list[tuple[object, str]] = [(root, '')]
    first_msg = ''
    while queue:
        node, inherited = queue.pop(0)
        if isinstance(node, dict):
            msg = str(node.get('msg') or node.get('message') or inherited or '')
            if msg and not first_msg:
                first_msg = msg
            if 'code' in node:
                code = node.get('code')
                if code is not None and str(code).strip() != '':
                    return code, msg or first_msg
            for key, child in node.items():
                if key != 'code':
                    queue.append((child, msg))
        elif isinstance(node, list):
            for child in node:
                queue.append((child, inherited))
    return None, first_msg


def _parse_error_body(raw: str, status: int) -> tuple[int | str, str]:
    """错误响应可能是 {code,msg} 信封、纯文本，或把信封套在 `error` / `data` 里。

    为什么不能只读顶层：实测上游会把业务码塞进 `error.data.code`（
    `{"error":{"data":{"code":14018}}}`）。旧实现只读顶层 `code`，于是这种
    响应被报成 `code=400`——探测结果落 `error` 而不是 `credit`，界面上只说
    「上游返回 code=400」，真正的成因（14018 积分耗尽）被吞掉。
    """
    try:
        env = json.loads(raw)
    except Exception:  # noqa: BLE001
        return status, raw.strip()[:200]
    code, msg = _walk_error_envelope(env)
    if code is not None:
        return code, msg
    # 没有业务码：沿用 HTTP 状态码，文案尽量用嵌套 message（见函数注释）。
    if msg:
        return status, msg
    # 非 dict（数组 / 标量）且无文案：保留原文，便于排查。
    return status, ('' if isinstance(env, dict) else raw.strip()[:200])


# 已知业务码 -> 可读说明（来源：workbuddy2api 源码与实测）
#
# 注意键**必须带引号**：`11-128` 不加引号会被 Python 当成算术表达式
# （11 - 128 = -117），于是这个提示永远匹配不上，而且真正收到 "11-128" 时
# int() 还会抛异常被静默吞掉。上游这个错误码是不带引号的形态，必须按字符串存。
_CODE_HINTS: dict[int | str, str] = {
    0: '成功',
    10001: '今日已签到',
    11101: '上游不接受非流式请求（协议问题，非账号问题）',
    # 14018：上游 2026-09-20 起把它明确归为「积分耗尽」（只认这个结构化业务码，
    # 不靠文案猜——429 上「额度不足」的措辞跨计费与限流两界）。本端跟着翻译：
    # 连通性测试打到欠费号时，用户要知道是没积分了，而不是「账号坏了」。
    14018: '账号积分耗尽（等签到恢复或换账号）',
    '11-128': '首条消息必须是 system（网关提示词未注入时客户端需自带）',
    12153: '会话已失效，需重新登录',
}


def _explain_code(code: int | str, msg: str = '') -> str:
    """把上游错误码翻译成人能看懂的一句话。

    码可能是数字（int/json number）也可能是带横线的字符串（"11-128"），
    所以查找要**先按原值、再按 int**，并对 int() 失败做好兜底。
    """
    key: int | str = code
    if key not in _CODE_HINTS:
        try:
            key = int(code)
        except (TypeError, ValueError):
            key = code  # 保持原样（如 "11-128"），按字符串查
    hint = _CODE_HINTS.get(key)
    parts = [f'上游返回 code={code}']
    if msg:
        parts.append(msg)
    if hint:
        parts.append(f'（{hint}）')
    return ' '.join(parts)


# ── 国际版：地区注册激活与 trial ────────────────────────────
# 国际版新号必须先完成「提交地区 → overseas/user/register 激活 → 领取 trial」，
# 否则聊天会报 429 code=14017（The trial version is not yet activated），
# 查积分会报 409 code=19025（cloud account business limit）。
# 端口与流程对齐上游 scripts/global_region.py（从其反编译结果整理）：
#   GET  /auth/realms/copilot/overseas/user/register?userId=<uid>  查状态 / 触发激活
#   POST /billing/area/get-user-area-info                          自动检测地区
#   POST /console/login/account                                    提交地区
#   POST /billing/ide/trial                                        领一次性 trial
# 注意：自动检测只放行 INTERNATIONAL_REGIONS 白名单内的地区码，绝不伪造国家。
INTERNATIONAL_REGIONS: tuple[tuple[str, str], ...] = (
    # (IOS2 代码, 地区中文名) —— 国际版官网给出的可选短名单
    ('HK', '中国香港'),
    ('MO', '中国澳门'),
    ('SG', '新加坡'),
    ('TH', '泰国'),
    ('PH', '菲律宾'),
    ('MY', '马来西亚'),
    ('ID', '印度尼西亚'),
)

_NEEDS_REGION_MSG = '尚未完成地区注册'


async def registration_status(auth: dict) -> tuple[bool, str]:
    """查该国际版账号是否已完成地区注册（同时也是提交地区后的激活端点）。

    返回 (ok, 说明)。ok=True 表示**已完成**（无需再注册）。
    国内版无此步骤，直接返回已完成。
    """
    realm = realm_of(auth)
    if realm != GLOBAL:
        return True, '国内版无需地区注册'
    uid = str(auth.get('uid') or '')
    token = str(auth.get('access_token') or '')
    if not uid or not token:
        return False, '缺少 uid 或 accessToken，无法查询注册状态'
    url = f'{billing_base(realm)}/auth/realms/copilot/overseas/user/register'
    try:
        # 上游参照实现（scripts/global_region.py activate_region）明确带 X-User-Id，
        # 这里走 billing 域头（含身份头），保持一致
        async with _account_http_client(auth) as client:
            resp = await client.get(url, params={'userId': uid}, headers=_billing_hdr(realm, auth))
        code, data = _envelope(resp)
        if code == 200 or code == 0:
            return True, '地区注册已完成'
        raw_msg = ''
        try:
            env = resp.json()
            if isinstance(env, dict):
                raw_msg = str(env.get('msg') or env.get('message') or '')
        except Exception:  # noqa: BLE001
            raw_msg = ''
        # code=500 或 msg/data 含 "region required" 均表示尚未完成地区注册
        if code == 500 or 'region required' in f'{raw_msg} {data or ""}'.lower():
            return False, _NEEDS_REGION_MSG
        return False, f'注册状态未知 code={code}'
    except Exception as exc:  # noqa: BLE001
        return False, f'查询注册状态异常: {err_text(exc)}'


async def detect_region(auth: dict) -> tuple[bool, str, str]:
    """自动检测国际版账号当前归属地区（对齐上游 scripts/global_region.py）。

    返回 `(ok, ios2, 说明)`。只放行 `INTERNATIONAL_REGIONS` 白名单内的地区码；
    上游返回名单外国家或空值时返回 `ok=False`，不替用户伪造地区。
    """
    realm = realm_of(auth)
    if realm != GLOBAL:
        return False, '', '国内版无需检测地区'
    token = str(auth.get('access_token') or '')
    if not token:
        return False, '', '缺少 accessToken'
    try:
        async with _account_http_client(auth) as client:
            resp = await client.post(
                f'{billing_base(realm)}/billing/area/get-user-area-info',
                json={'action': 'getUserAreaInfo'},
                headers=_billing_hdr(realm, auth),
            )
        code, data = _envelope(resp)
        if code != 0 or data is None:
            return False, '', f'检测地区失败 code={code}'
        inner = json.loads(data) if isinstance(data, str) else data
        if not isinstance(inner, dict):
            return False, '', '检测地区响应格式异常'
        inner_code = inner.get('code')
        if inner_code not in (None, 0):
            return False, '', f'检测地区失败 code={inner_code}'
        area = inner.get('data') if isinstance(inner.get('data'), dict) else inner
        ios2 = str((area or {}).get('IOS2') or '').strip().upper()
        if not ios2:
            return False, '', '未检测到账号所属地区'
        valid = {c for c, _ in INTERNATIONAL_REGIONS}
        if ios2 not in valid:
            return False, ios2, (
                f'检测到的地区 {ios2!r} 不在国际版支持名单内'
                f'（可选：{"、".join(sorted(valid))}）'
            )
        return True, ios2, f'检测到地区 {ios2}'
    except Exception as exc:  # noqa: BLE001
        return False, '', f'检测地区异常: {err_text(exc)}'


async def submit_region(auth: dict, region_code: str) -> tuple[bool, str]:
    """提交国际版账号的地区。

    region_code 取 INTERNATIONAL_REGIONS 里的代码（如 'HK'）。
    提交成功后建议再调 registration_status 复核（上游脚本也是这么做的）。

    请求体形状**照上游参照实现 scripts/global_region.py**（其注释标注「实测」）：

        {"attributes": {"countryCode": [Code],        ← 数字地区码（如 810000）
                        "countryFullName": [EnName],  ← 英文全名（如 China Hong Kong）
                        "countryName": [IOS2]}}       ← 短码（如 HK）

    三个字段**取值各不相同**，此前我们错把三者都填成 IOS2，且少了 attributes
    外层——上游是按这三个字段落库的，填错会把地区归属写歪。
    这里按 IOS2 先查回真实条目，取不到就退回只用 IOS2（不至于提交非法值）。
    """
    realm = realm_of(auth)
    if realm != GLOBAL:
        return False, '国内版无需地区注册'
    code_upper = (region_code or '').strip().upper()
    valid = {c for c, _ in INTERNATIONAL_REGIONS}
    if code_upper not in valid:
        return False, f'不支持的地区代码 {region_code!r}（可选：{"、".join(sorted(valid))}）'
    token = str(auth.get('access_token') or '')
    if not token:
        return False, '缺少 accessToken'

    ios2, en_name, numeric = await _region_fields(code_upper, auth)

    attrs = {
        'countryCode': [numeric],
        'countryFullName': [en_name],
        'countryName': [ios2],
    }
    body = {'attributes': attrs}
    try:
        async with _account_http_client(auth) as client:
            resp = await client.post(
                f'{billing_base(realm)}/console/login/account',
                json=body,
                headers=_billing_hdr(realm, auth),
            )
        code, data = _envelope(resp)
        if code == 0 or code == 200:
            return True, f'地区已提交（{code_upper}）'
        return False, f'提交地区失败 code={code}'
    except Exception as exc:  # noqa: BLE001
        return False, f'提交地区异常: {err_text(exc)}'


async def _region_fields(ios2: str, auth: dict | None = None) -> tuple[str, str, str]:
    """按 IOS2 短码查该地区的 (IOS2, EnName, Code)。

    地区列表来自上游接口 `/billing/area/get-country-code`（响应 data 是内嵌
    JSON 字符串）。查不到时退回 (IOS2, IOS2, IOS2)——提交非法值会被上游拒绝，
    好过替用户瞎猜一个。
    """
    fallback = (ios2, ios2, ios2)
    try:
        async with _account_http_client(auth or {}) as client:
            resp = await client.post(
                f'{billing_base(GLOBAL)}/billing/area/get-country-code',
                json={'filterForbidden': 1},
                headers=_hdr(GLOBAL),
            )
        code, data = _envelope(resp)
        if code != 0 or data is None:
            return fallback
        # 响应 data 可能是内嵌 JSON 字符串（上游脚本明确处理了这一层）
        inner = json.loads(data) if isinstance(data, str) else data
        if not isinstance(inner, dict):
            return fallback
        lst = ((inner.get('data') or {}).get('list')
               if isinstance(inner.get('data'), dict) else None) or []
        for item in lst:
            if isinstance(item, dict) and str(item.get('IOS2') or '').upper() == ios2:
                return (
                    str(item.get('IOS2') or ios2),
                    str(item.get('EnName') or ios2),
                    str(item.get('Code') or ios2),
                )
    except Exception:  # noqa: BLE001
        pass
    return fallback


async def claim_trial(auth: dict) -> tuple[bool, str]:
    """领取国际版的一次性 trial 加油包。

    14051 = 已领过，按幂等处理（算成功）。
    """
    realm = realm_of(auth)
    if realm != GLOBAL:
        return False, '国内版无 trial 加油包'
    token = str(auth.get('access_token') or '')
    if not token:
        return False, '缺少 accessToken'
    try:
        async with _account_http_client(auth) as client:
            resp = await client.post(
                f'{billing_base(realm)}/billing/ide/trial',
                json={},
                headers=_billing_hdr(realm, auth),
            )
        code, data = _envelope(resp)
        if code == 0:
            return True, 'trial 已领取'
        raw_msg = ''
        try:
            env = resp.json()
            if isinstance(env, dict):
                raw_msg = str(env.get('msg') or env.get('message') or '')
        except Exception:  # noqa: BLE001
            raw_msg = ''
        if code == 14051 or '14051' in f'{raw_msg} {data or ""}':
            return True, 'trial 此前已领取（幂等）'
        return False, f'领取 trial 失败 code={code}'
    except Exception as exc:  # noqa: BLE001
        return False, f'领取 trial 异常: {err_text(exc)}'


async def init_global_account(
    auth: dict,
    region: str | None = None,
    *,
    auto_detect: bool = True,
) -> dict:
    """国际版账号一站式初始化：地区提交 → overseas/user/register 激活 → 领取 trial。

    为什么必须把三步串成一个原子流程：
      1. `submit_region` 只写用户属性，`GET /overseas/user/register` 才会真正激活
         海外账号并开通计费主体；此前登录流在提交地区后直接调 `claim_trial`，漏掉了
         二次 `registration_status`，导致新号仍报 14017 / 19025。
      2. 用户未手动选地区时，若 `registration_status` 返回未注册且 `auto_detect=True`，
         先调 `detect_region` 取回账号所属地区（仅放行白名单），再完成提交、激活与 trial。
         检测失败或地区不在白名单时安全中止，不伪造国家。
      3. 国内版直接无操作返回，不发任何出站请求。
    """
    if realm_of(auth) != GLOBAL:
        return {
            'ok': True,
            'registered': True,
            'trial_claimed': False,
            'region': '',
            'region_source': '',
            'activated': False,
            'message': '国内版无需国际版初始化',
        }

    reg = str(region or '').strip().upper()
    if reg:
        ok_sub, sub_msg = await submit_region(auth, reg)
        if not ok_sub:
            return {
                'ok': False, 'registered': False, 'trial_claimed': False,
                'region': reg, 'region_source': 'explicit', 'activated': False,
                'message': sub_msg,
            }
        # 提交地区后必须再调 overseas/user/register 才真正完成激活
        ok_reg, reg_msg = await registration_status(auth)
        if not ok_reg:
            return {
                'ok': False, 'registered': False, 'trial_claimed': False,
                'region': reg, 'region_source': 'explicit', 'activated': False,
                'message': f'{sub_msg}，但注册激活未完成：{reg_msg}',
            }
        ok_trial, trial_msg = await claim_trial(auth)
        return {
            'ok': ok_trial, 'registered': True, 'trial_claimed': ok_trial,
            'region': reg, 'region_source': 'explicit', 'activated': True,
            'message': f'{sub_msg}；{trial_msg}',
        }

    done, status_msg = await registration_status(auth)
    if done:
        ok_trial, trial_msg = await claim_trial(auth)
        return {
            'ok': ok_trial, 'registered': True, 'trial_claimed': ok_trial,
            'region': '', 'region_source': 'existing', 'activated': False,
            'message': trial_msg if ok_trial else f'地区注册已完成；{trial_msg}',
        }

    # 非「未注册」错误（如网络异常、401、未知状态码）：不盲目提交地区。
    if status_msg != _NEEDS_REGION_MSG:
        return {
            'ok': False, 'registered': False, 'trial_claimed': False,
            'region': '', 'region_source': '', 'activated': False,
            'message': status_msg,
        }

    if not auto_detect:
        return {
            'ok': False, 'registered': False, 'trial_claimed': False,
            'region': '', 'region_source': '', 'activated': False,
            'message': '尚未完成地区注册，请在弹窗中选择地区后重试（否则聊天会报 14017）',
        }

    ok_det, detected, det_msg = await detect_region(auth)
    if not ok_det:
        return {
            'ok': False, 'registered': False, 'trial_claimed': False,
            'region': detected, 'region_source': '', 'activated': False,
            'message': f'尚未完成地区注册，自动检测地区失败：{det_msg}；请手动选择地区后重试（否则聊天会报 14017）',
        }

    ok_sub, sub_msg = await submit_region(auth, detected)
    if not ok_sub:
        return {
            'ok': False, 'registered': False, 'trial_claimed': False,
            'region': detected, 'region_source': 'detected', 'activated': False,
            'message': sub_msg,
        }

    ok_reg, reg_msg = await registration_status(auth)
    if not ok_reg:
        return {
            'ok': False, 'registered': False, 'trial_claimed': False,
            'region': detected, 'region_source': 'detected', 'activated': False,
            'message': f'{sub_msg}，但注册激活未完成：{reg_msg}',
        }

    ok_trial, trial_msg = await claim_trial(auth)
    return {
        'ok': ok_trial, 'registered': True, 'trial_claimed': ok_trial,
        'region': detected, 'region_source': 'detected', 'activated': True,
        'message': f'已自动检测地区（{detected}）并完成激活；{trial_msg}',
    }
