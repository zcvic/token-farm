"""请求日志查询。"""
from __future__ import annotations

import csv
import io
import json
import re
import time
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from .. import db, keysvc, security
from ..services import accountlog

router = APIRouter(prefix='/api/logs', tags=['logs'])

# 「未采集」筛选项的值。不能是空串：前端下拉控件（Radix Select）把空串当作「未选中」。
ACCOUNT_NONE = 'none'

# uid8 的白名单：与 stats.by_account 拆 `昵称(uid8)` 时认的字符集**与长度范围**一致。
# 注意长度是 4–16 而不是恰好 8——这是沿用解析侧的范围，所以 4–7 位或 9–16 位的值
# 也能通过校验，只是对不上任何真实标签（真实标签括号里固定是 8 位），查出来是空列表。
# 主要作用是把字符集之外的输入拦成 400，而不是当作「没有这个账号」静默返回空列表。
# 保留值 `none` 在上面单独分支处理，走不到这里。
#
# 结尾用 `\Z` 而不是 `$`：Python 的 `$` 匹配「末尾**或末尾换行符之前**」，所以
# `3a3a19b1\n` 能过 `$` 的校验、带着换行进 SQL 参数——本该 400 的输入变成静默空列表。
# 前端那份用的是 JS 正则，JS 的 `$` 没有这个行为，两端在这一点上不必对齐。
_UID8_RE = re.compile(r'^[A-Za-z0-9_-]{4,16}\Z')


def account_filter_clause(account: str | None) -> tuple[str, list[object]]:
    """把 `account` 筛选参数翻成一段 WHERE 条件；不筛时返回 `('', [])`。

    account 列通常存的是 `昵称(uid8)`，例如 `6509授(3a3a19b1)`；兼容旧格式时也可能
    是裸的 `uid8`。这里**只认括号里的 uid8 或完整的裸 uid8，不看昵称**：昵称可以
    随时改、本身也可能带括号，拿它匹配迟早对不上；uid8 是账号完整 uid 的前 8 位，
    稳定且与账号页对得上。两种形态都按大小写不敏感比较，兼容上游日志格式的大小写
    变体。

    为什么不用 `LIKE '%(' || ? || ')'`：白名单允许 `_`，而 `_` 在 LIKE 里是**单字符
    通配符**——筛 `3a3a19b_` 会把 `3a3a19b1`、`3a3a19bX` 一起捞出来，正好破坏
    「精确匹配」。加 ESCAPE 又要连带转义参数值、还得用括号把模式括住（否则 ESCAPE
    会绑定到整个 `||` 表达式上而报错）。直接取行尾等长子串做相等比较，没有通配符
    也没有转义，最省心也最不容易被后人改坏。

    做成不碰数据库的纯函数，是为了能脱离 HTTP 单独测这段 SQL——接口层只做薄包装。
    （接口层的接线另有走 HTTP 的用例，见 test_logs_account_filter 的 EndpointOverHttpTest。）

    已知限制：写入侧 `attach_request_accounts` 用 `_clean(acct, 64)` 把过长的标签从**尾部**
    截断，昵称 ≥ 55 字符时闭合括号连同 uid8 会被切掉。这类括号形态的行筛不到对应账号，
    也不算「未采集」——不是这里引入的，但这个筛选是又一个依赖行尾 `(uid8)` 完整的地方。

    `none` = 「未采集」：只含**本该有账号却没有**的行，即 COALESCE(account_expected, 1) = 1。
    被 IP 拦截、鉴权失败这类 account_expected = 0 的行本来就没有账号，不算「未采集」；
    把它们混进来会让用户以为采集坏了一大片。

    与顶部「账号回填」提示的口径关系：**只在 account_expected 这一个维度上一致**
    （提示的判据见 accountlog._has_pending_accounts，同样带 COALESCE(account_expected, 1) = 1）。
    但提示还额外要求模型名非空、且只看最近 300 秒（留 60 秒宽限）；这里不限时间窗。
    另外这里把 `account = ''` 也算作空（提示只认 `IS NULL`）——空串行同样「本该有
    账号却没有」，且回填只会写 `IS NULL` 的行，它们永远填不上，理应让用户看到。
    正常写入路径不会产生空串（写入侧空值一律落 NULL），所以这一条目前只是防御。
    综上这里是提示的**超集**：一条十分钟前仍未回填的记录这里筛得出来，提示却不会亮
    ——这是刻意的（筛选用来看全量积压，提示只管「现在是否异常」），别把两者当成等价。

    非法 uid8 抛 400（参照同函数里 key_id 的做法），而不是让它落进 SQL。
    """
    if not account or account == 'all':
        return '', []
    if account == ACCOUNT_NONE:
        return ("(l.account IS NULL OR l.account = '') "
                'AND COALESCE(l.account_expected, 1) = 1'), []
    if not _UID8_RE.match(account):
        raise HTTPException(
            status_code=400,
            detail='account 必须是账号 uid 的前 8 位（字母、数字、- _，4~16 个字符）或 none')
    # 兼容两种落库形态：完整裸 uid8，或行尾的 `(uid8)` 标签。两边都用等号而不是
    # LIKE，避免白名单允许的 `_` 被当成单字符通配符；COLLATE NOCASE 只影响 ASCII
    # uid 字符，不会把昵称里的相似子串误当成账号。
    tail = f'({account})'
    return ('(l.account = ? COLLATE NOCASE OR '
            'substr(l.account, -length(?)) = ? COLLATE NOCASE)'), [account, tail, tail]

# 组合日志导出一次最多给多少行。导出没有分页，上限是**响应体与内存**的护栏：
# 7 天的高频组合可能有几十万行，一次全塞进内存既拖慢面板也拖慢浏览器。
# 超出时只给最近的一段，并用响应头如实告知（前端提示「缩小时间范围」）。
COMBO_EXPORT_MAX_ROWS = 20_000

# 导出列：顺序固定，表头中文（服务端文案不翻译，与界面其它导出同一口径）。
# 「生成耗时 / 输出速率」按统计页同一公式算（latency − first_token），排查
# 「组合为什么比直连慢」时不用再自己拿计算器算一遍。
_COMBO_EXPORT_HEADER = [
    '时间', '实际成员', '版本', '状态', '流式',
    '输入tokens', '输出tokens', '总tokens',
    '缓存命中tokens', '缓存未命中tokens',
    '首字延迟ms', '总耗时ms', '生成耗时ms', '输出速率tok/s',
    '积分', '费用(元)', '密钥', '账号', 'IP', '请求ID', '错误',
]


def _combo_model(name: object) -> str:
    """组合入口名（`combo/<name>`）：查询与导出文件名共用同一份拼法。"""
    return f'combo/{str(name or "").strip()}'


def _combo_where(
    name: object,
    days: int | None,
    member: str | None = None,
    status: str | None = None,
    key_id: str | None = None,
) -> tuple[str, list[object]]:
    """组合日志的 WHERE 子句（入口名等值 + 可选时间范围 / 成员 / 状态 / 密钥）。

    日志页的 `model` 筛选用的是 LIKE（`combo/fast` 会连带 `combo/fast2`），
    而组合卡片要看的永远是「这一个组合」，所以这里必须是等值查询。抽成函数
    是为了 JSON 列表与 CSV 导出不会各写一份、慢慢漂移。

    成员筛选同样是**等值**：`mapped_model` 是这次实际落到的 `platform/model`，
    模糊匹配会把 `trae/x` 与 `trae/x2` 混在一起，用户按成员排查就没了意义。
    成员全失败的行 `mapped_model` 会回填成组合入口名本身，不属于任何成员，
    所以不会被成员筛选带出来——要看这类请求用「状态 = 失败」。
    """
    where = ['l.model = ?']
    args: list[object] = [_combo_model(name)]
    if days:
        # 与日志页同一口径：钳到 [1, 3650]，0 / 空 = 不限时间。
        d = min(3650, max(1, int(days)))
        where.append('l.ts >= ?')
        args.append(int(time.time()) - d * 86400)
    m = str(member or '').strip()
    if m and m != 'all':
        where.append('l.mapped_model = ?')
        args.append(m[:200])
    if status == 'ok':
        where.append('l.status >= 200 AND l.status < 300')
    elif status == 'error':
        where.append('(l.status < 200 OR l.status >= 300)')
    if key_id and str(key_id) != 'all':
        # 与日志页同一处理：非数字会 int() 抛错 → 500，这里显式拦成 400。
        try:
            kid = int(key_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail='key_id 必须是数字或 all') from None
        where.append('l.key_id = ?')
        args.append(kid)
    return 'WHERE ' + ' AND '.join(where), args


def _combo_members(name: object, days: int | None) -> list[str]:
    """这个组合在时间范围内实际落过的成员（按调用次数从多到少）。

    只用于筛选下拉。它**不加成员 / 状态 / 密钥筛选**：否则选完「失败」之后，
    下拉里只剩失败过的成员，用户没法直接切回别的成员看。成员全失败的行
    `mapped_model` 是组合名本身，不是成员，这里排除。
    """
    clause, args = _combo_where(name, days)
    rows = db.query(
        f'SELECT l.mapped_model AS member, COUNT(*) AS calls '
        f'FROM request_logs l {clause} '
        f'AND l.mapped_model IS NOT NULL AND l.mapped_model <> ? '
        f'GROUP BY l.mapped_model ORDER BY calls DESC, member ASC',
        (*args, _combo_model(name)),
    )
    return [r['member'] for r in rows]


def _csv_cell(value: object) -> object:
    """挡住 CSV 公式注入（Excel / WPS 会把 `= + - @` 开头的单元格当公式执行）。

    日志里的模型名与错误文案都来自上游响应，属于不可信输入：一条
    `=HYPERLINK("http://…")` 的错误信息就能在用户打开表格时变成可点击的
    外链。数字列不受影响（都是 int / float，不是字符串）。
    """
    if not isinstance(value, str):
        return value
    if value[:1] in ('=', '+', '-', '@'):
        return "'" + value
    return value


def _combo_export_filename(name: object) -> str:
    """下载文件名：只保留 ASCII 安全字符，顺带挡住响应头注入。

    组合名本身的合法字符集是 `[a-z0-9._-]`，但路由参数来自 URL，不能假设
    调用方一定按规矩传——引号 / 换行进 `Content-Disposition` 就是响应头注入。
    """
    safe = re.sub(r'[^A-Za-z0-9._-]+', '-', str(name or '').strip())[:64]
    return f"combo-{safe.strip('-') or 'logs'}-logs-{time.strftime('%Y%m%d-%H%M')}.csv"


@router.get('/account-backfill')
def account_backfill(user: dict = Depends(security.require_admin)) -> dict:
    """账号列的来源自诊断（issue #232）。

    请求日志的「账号」是从**上游运行日志**回填的，面板转发时并不知道用了哪个号。
    这一列空的时候有四种完全不同的原因（模式配错 / 日志路径错 / 上游改了行格式 /
    时间对不上），靠猜只能来回要现场信息。这里把事实直接给出来。
    """
    return accountlog.status()


def _log_item(r) -> dict:
    """把一行 `request_logs` 映射成接口的 item 形状。

    日志页与组合卡片共用：两边要展示的字段一致，分成两份映射迟早会漂移
    （例如新加一列只改了一边）。
    """
    return {
        'id': r['id'],
        'ts': r['ts'],
        'key_id': r['key_id'],
        'key_name': r['key_name'],
        'ip': r['ip'],
        'model': r['model'],
        'mapped_model': r['mapped_model'],
        'status': r['status'],
        'realm': r['realm'] or 'cn',
        # 平台归属（'' = WorkBuddy）。日志页按当前平台过滤后，这里仍如实
        # 返回，便于排查「为什么这条不在我选的平台里」。
        'platform': r['platform'] or '',
        'prompt_tokens': r['prompt_tokens'],
        'completion_tokens': r['completion_tokens'],
        'latency_ms': r['latency_ms'],
        # 首字延迟：NULL 表示未采集（非流式请求或旧记录）
        'first_token_ms': r['first_token_ms'],
        # 首帧延迟：上游第一个带负载的 `data:` 帧到达时刻（issue #493）。
        # 与首字不同口径（不区分 role/推理/正文），所以单独给读端一列；
        # 同样是 NULL = 未采集（非流式、纯保活+[DONE] 的空流、旧记录）。
        'first_frame_ms': (r['first_frame_ms']
                           if 'first_frame_ms' in r.keys() else None),
        # 提示词缓存三段（issue #69）：NULL = 上游没给这三个字段（老上游），
        # 与「给了 0」不同 —— 界面据此显示「—」而不是 0%。
        'cache_hit_tokens': r['cache_hit_tokens'],
        'cache_miss_tokens': r['cache_miss_tokens'],
        'cache_write_tokens': r['cache_write_tokens'],
        'ua': r['ua'],
        'error': r['error'],
        'stream': bool(r['stream']),
        'credit': r['credit'],
        # 本次实际用了哪个上游账号（issue #69）。NULL = 尚未回填 ——
        # 账号是采集上游日志后按时间对回来的，比请求本身晚几秒，
        # 所以刚打完的请求这一列可能是空的（界面显示「—」，刷新即可）。
        'account': r['account'],
        # 旧记录为 NULL，沿用未采集筛选的口径。明确未选号的行不会自动回填。
        'account_expected': r['account_expected'] != 0,
        # 思考强度（reasoning_effort）：客户端显式传的档位；NULL=没传/旧记录。
        'effort': r['effort'],
        # 客户端渠道（issue #233）：UA 归类；NULL=该列上线前的旧记录。
        'channel': r['channel'],
        # 响应头 `X-Request-Id` 的值（同步自 workbuddy2api-panel）。
        # NULL = 该功能上线前的记录，或后台任务产生的日志。
        'request_id': r['request_id'] if 'request_id' in r.keys() else None,
        # 按 DeepSeek 官方价估算的费用（元，issue #380）。
        # NULL = 这个模型没收录价目（glm / kimi / minimax …）或该行在功能上线前
        # 写入 —— 界面显示「—」。绝不能兜成 0：那会被读成「这次调用免费」。
        'cost': r['cost'],
        # 组合选路现场（JSON，见 `platforms/combo/adapter.py::_route_snapshot`）。
        # NULL / 解析失败 → None：非组合请求、历史记录，或手工塞坏的值——
        # 展示字段坏掉不能把整页日志带崩。
        'combo_route': _route_item(r),
    }


def _route_item(r) -> dict | None:
    """`request_logs.combo_route` → 结构化 dict；缺失 / 坏 JSON 返回 None。"""
    if 'combo_route' not in r.keys():
        return None
    raw = r['combo_route']
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


@router.get('')
def list_logs(
    page: int = 1,
    size: int = 20,
    key_id: str | None = None,
    model: str | None = None,
    status: str | None = None,
    ip: str | None = None,
    request_id: str | None = None,
    days: int | None = None,
    # issue #531：显式时间窗的查询名是 `from` / `to`（`from` 是 Python 关键字）。
    # 用 Annotated 形式而不是 `= Query(...)` 默认值：后者在测试直接调用本函数时
    # 会把 Query 对象当参数值传进来（`int(Query)` 直接 500）。
    from_ts: Annotated[int | None, Query(alias='from')] = None,
    to_ts: Annotated[int | None, Query(alias='to')] = None,
    realm: str | None = None,
    platform: str | None = None,
    account: str | None = None,
    user: dict = Depends(security.current_user),
) -> dict:
    # 分页参数钳制（审计 2026-10-18）：`page` 无上限时，超大整数会在 SQLite
    # 绑定期溢出抛 500；`size` 无上限则可以一次拉走整张表（内存与响应体都不受控）。
    page = max(1, min(int(page), 100_000))
    size = max(1, min(int(size), 500))
    where: list[str] = []
    args: list[object] = []

    # 版本过滤（cn / global）。历史记录该列为 NULL —— 按 cn 归类，
    # 与 db.realm_of_model 的口径一致（无前缀即国内版）。
    if realm in ('cn', 'global'):
        if realm == 'cn':
            where.append('(l.realm = ? OR l.realm IS NULL)')
        else:
            where.append('l.realm = ?')
        args.append(realm)

    # 平台过滤：'workbuddy' 表示本家流量（历史行 platform 为 NULL），
    # 其他值按平台名精确匹配；缺省或 'all' 不过滤。
    p = str(platform or '').strip().lower()
    if p and p != 'all':
        if p == 'workbuddy':
            where.append("(l.platform IS NULL OR l.platform = '')")
        else:
            where.append('l.platform = ?')
            args.append(p)

    if days:
        # 钳到 [1, 3650]：超大值会在 SQLite 绑定时溢出（曾 500），
        # 负值则会把过滤条件变成「未来之后」，语义上无意义
        d = min(3650, max(1, int(days)))
        where.append('l.ts >= ?')
        args.append(int(time.time()) - d * 86400)
    # 显式时间窗（issue #531，epoch 秒，闭区间）：与 days 可叠加，最终取交集。
    if from_ts is not None:
        where.append('l.ts >= ?')
        args.append(int(from_ts))
    if to_ts is not None:
        where.append('l.ts <= ?')
        args.append(int(to_ts))
    if key_id and key_id not in ('all', ''):
        # 非数字会 int() 抛错 → 500。这里显式拦成 400，避免用非法输入探测
        try:
            kid = int(key_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail='key_id 必须是数字或 all') from None
        where.append('l.key_id = ?')
        args.append(kid)
    if model:
        where.append('(l.model LIKE ? OR l.mapped_model LIKE ?)')
        args.extend([f'%{model}%', f'%{model}%'])
    if ip:
        where.append('l.ip LIKE ?')
        args.append(f'%{ip}%')
    if request_id:
        # 等值查询：请求 ID 是用户从响应头复制来的完整值，模糊匹配只会
        # 把「同一前缀的其他请求」也带出来，反而干扰定位。
        rid = str(request_id).strip()
        if rid:
            where.append('l.request_id = ?')
            args.append(rid[:128])
    if status == 'ok':
        where.append('l.status >= 200 AND l.status < 300')
    elif status == 'error':
        where.append('(l.status < 200 OR l.status >= 300)')
    # 按账号筛选（uid8 或 none）。校验与 SQL 都在 account_filter_clause 里，
    # 这里只负责把条件接进查询——那是个纯函数，测试不经过 HTTP 就能覆盖到。
    account_sql, account_args = account_filter_clause(account)
    if account_sql:
        where.append(account_sql)
        args.extend(account_args)

    clause = ('WHERE ' + ' AND '.join(where)) if where else ''
    total = db.query_one(f'SELECT COUNT(*) AS c FROM request_logs l {clause}', args)['c']

    page = max(1, page)
    size = min(200, max(1, size))
    rows = db.query(
        f'SELECT l.*, k.name AS key_name FROM request_logs l '
        f'LEFT JOIN api_keys k ON k.id = l.key_id {clause} '
        f'ORDER BY l.id DESC LIMIT ? OFFSET ?',
        (*args, size, (page - 1) * size),
    )
    return {'total': total, 'items': [_log_item(r) for r in rows]}


@router.get('/combo/{name}')
def combo_logs(
    name: str,
    days: int = 7,
    page: int = 1,
    limit: int = 50,
    member: str | None = None,
    status: str | None = None,
    key_id: str | None = None,
    user: dict = Depends(security.current_user),
) -> dict:
    """某个组合的请求日志（按 `combo/<name>` **精确匹配**）。

    日志页的 `model` 筛选用的是 LIKE（会连带 `combo/foo2`），而组合卡片要看的
    是「这一个组合实际把请求发给了谁」，所以这里用等值查询。

    汇总（成功率 / 平均耗时 / token）按**筛选后的整个时间范围**算，不是只算返回
    的那一屏：只算前 N 条的话，刷新或换个数就会变，用户没法用它判断这个组合稳不稳。
    筛选条件与列表一致，否则「状态 = 失败」时右边还写着 90% 成功率，两边对不上。
    平均耗时只取成功请求——429 / 上游 5xx 往往几毫秒就返回，混进去会把均值
    拉低，看起来比实际更快。

    分页与日志页同一口径：`page` 从 1 开始，`limit` 是每页条数；两者都要钳制，
    否则超大整数会在 SQLite 绑定期溢出抛 500，`limit` 无上限还能一次拉走整张表。
    """
    combination = _combo_model(name)
    page = max(1, min(int(page), 100_000))
    limit = max(1, min(int(limit), 200))
    clause, args = _combo_where(name, days, member, status, key_id)

    stats = db.query_one(
        f'SELECT COUNT(*) AS total, '
        f'COALESCE(SUM(CASE WHEN l.status >= 200 AND l.status < 300 '
        f'THEN 1 ELSE 0 END), 0) AS success, '
        f'COALESCE(SUM(CASE WHEN l.status >= 200 AND l.status < 300 '
        f'THEN l.latency_ms ELSE 0 END), 0) AS ok_latency, '
        f'COALESCE(SUM(l.prompt_tokens + l.completion_tokens), 0) AS tokens, '
        f'COALESCE(SUM(l.credit), 0) AS credit '
        f'FROM request_logs l {clause}',
        args,
    )
    total = int(stats['total'] or 0)
    success = int(stats['success'] or 0)
    rows = db.query(
        f'SELECT l.*, k.name AS key_name FROM request_logs l '
        f'LEFT JOIN api_keys k ON k.id = l.key_id {clause} '
        f'ORDER BY l.id DESC LIMIT ? OFFSET ?',
        (*args, limit, (page - 1) * limit),
    )
    return {
        'model': combination,
        'total': total,
        'page': page,
        'items': [_log_item(r) for r in rows],
        # 成员下拉的选项：按这个组合的时间范围给，不受其它筛选项影响。
        'members': _combo_members(name, days),
        'summary': {
            'total': total,
            'success': success,
            'failed': total - success,
            'success_rate': (success / total) if total else None,
            'avg_latency_ms': round(int(stats['ok_latency'] or 0) / success)
                              if success else None,
            'total_tokens': int(stats['tokens'] or 0),
            'total_credit': stats['credit'] or 0,
        },
    }


@router.get('/combo/{name}/export')
def export_combo_logs(
    name: str,
    days: int = 7,
    member: str | None = None,
    status: str | None = None,
    key_id: str | None = None,
    user: dict = Depends(security.current_user),
) -> Response:
    """把某个组合的请求日志导出成 CSV（Excel / 表格工具可直接打开）。

    与弹窗列表的区别只有两点，都是导出该有的语义：

      · **不受列表分页限制**：弹窗一次只显示一页，导出要按整个时间范围给，
        否则「导出」只是把屏幕上的几行复制出去；
      · **带上生成耗时与输出速率**：同一套公式（`latency − first_token`）与
        统计页一致，排查「组合为什么比直连慢」时可以直接按成员 / 时间透视。

    筛选条件（成员 / 状态 / 密钥）与列表完全一致：屏幕上是「某个成员的失败
    请求」，导出的也应该只有这些，否则用户会拿一份口径不同的数据去统计。

    行数仍有上限（`COMBO_EXPORT_MAX_ROWS`），超出时只给**最近**的一段，并用
    响应头 `X-Export-Truncated` / `X-Export-Rows` / `X-Export-Total` 如实告知，
    前端据此提示用户缩小时间范围——不静默截断。
    """
    combination = _combo_model(name)
    clause, args = _combo_where(name, days, member, status, key_id)
    total = int(db.query_one(
        f'SELECT COUNT(*) AS c FROM request_logs l {clause}', args)['c'])
    # 多取一行只为判断「是否被截断」，返回前再切掉。
    rows = db.query(
        f'SELECT l.*, k.name AS key_name FROM request_logs l '
        f'LEFT JOIN api_keys k ON k.id = l.key_id {clause} '
        f'ORDER BY l.id DESC LIMIT ?',
        (*args, COMBO_EXPORT_MAX_ROWS + 1),
    )
    truncated = len(rows) > COMBO_EXPORT_MAX_ROWS
    if truncated:
        rows = rows[:COMBO_EXPORT_MAX_ROWS]
    # 查的时候按 id 倒序取「最近 N 条」，导出时翻回时间正序：CSV 是拿去画表 /
    # 透视的，倒序会让最旧的一行跑在最上面。
    rows = list(reversed(rows))

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(_COMBO_EXPORT_HEADER)
    has_request_id = bool(rows) and 'request_id' in rows[0].keys()
    for r in rows:
        first = int(r['first_token_ms'] or 0)
        latency = int(r['latency_ms'] or 0)
        gen_ms = latency - first if latency > first else None
        completion = int(r['completion_tokens'] or 0)
        tps = (round(completion / (gen_ms / 1000.0), 2)
               if gen_ms and completion > 0 else '')
        # 成员全失败时 `mapped_model` 会回填成组合入口名本身——那不是「实际
        # 成员」，导出里留空，与弹窗显示「—」同一口径。
        member = (r['mapped_model'] or '')
        if member == combination:
            member = ''
        writer.writerow([
            time.strftime('%Y-%m-%d %H:%M:%S',
                          time.localtime(int(r['ts'] or 0))),
            _csv_cell(member),
            r['realm'] or 'cn',
            int(r['status'] or 0),
            '是' if r['stream'] else '否',
            int(r['prompt_tokens'] or 0),
            completion,
            int(r['prompt_tokens'] or 0) + completion,
            int(r['cache_hit_tokens'] or 0),
            int(r['cache_miss_tokens'] or 0),
            first or '',
            latency,
            gen_ms if gen_ms is not None else '',
            tps,
            r['credit'] if r['credit'] is not None else '',
            r['cost'] if r['cost'] is not None else '',
            _csv_cell(r['key_name'] or ''),
            _csv_cell(r['account'] or ''),
            r['ip'] or '',
            (r['request_id'] or '') if has_request_id else '',
            _csv_cell(r['error'] or ''),
        ])

    # 加 BOM：Excel 打开 UTF-8 CSV 才不会把中文变成乱码（与红包导出同一做法）。
    body = ('\ufeff' + buf.getvalue()).encode('utf-8')
    return Response(
        content=body,
        media_type='text/csv; charset=utf-8',
        headers={
            'Content-Disposition':
                f'attachment; filename="{_combo_export_filename(name)}"',
            'X-Export-Rows': str(len(rows)),
            'X-Export-Truncated': '1' if truncated else '0',
            'X-Export-Total': str(total),
        },
    )


@router.post('/clear')
def clear_logs(user: dict = Depends(security.require_session_admin)) -> dict:
    db.execute('DELETE FROM request_logs')
    return {'ok': True}
