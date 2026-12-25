'use client';

/**
 * 单把密钥的调用日志弹窗。
 *
 * 密钥页每一行都有「查看调用日志」：那里要回答的是「这把钥匙最近被谁、
 * 用什么模型、调成了什么样」。日志页虽然能按密钥筛选，但要从密钥页跳过去、
 * 再在下拉里重新找到这把钥匙，排查时来回切页面很费劲；而且日志页跟着
 * 顶部的版本 / 平台筛选走，看一把具体密钥时那些上下文反而会挡路。
 *
 * 所以这里直接按 key_id 查 `/api/logs`，并显式**不带** realm / platform：
 * 一把密钥可能同时调 WorkBuddy 与平台模型，用户点的是「这把钥匙的全部调用」，
 * 不该被当前页面的平台下拉悄悄过滤掉。筛选（时间 / 状态）与翻页都在弹窗里，
 * 关掉就回到列表，不会改动密钥页本身的筛选。
 */

import {Fragment, useCallback, useEffect, useRef, useState} from 'react';
import {
  ChevronLeft,
  ChevronRight,
  RefreshCw,
  RotateCcw,
  ScrollText,
} from 'lucide-react';

import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/animate-ui/radix/dialog';
import {EmptyState} from '@/components/common/layout/EmptyState';
import {LoadError} from '@/components/common/states/LoadError';
import {SkeletonBar} from '@/components/common/states/SkeletonBar';
import {Badge} from '@/components/ui/badge';
import {Button} from '@/components/ui/button';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import {errText, logApi} from '@/lib/api';
import {
  cacheHitPct,
  fmtCredit,
  fmtDateTimeMarked,
  fmtLatency,
  fmtMoney,
  fmtNumber,
} from '@/lib/format';
import {useT} from '@/lib/i18n/provider';
import type {ApiKey, Page, RequestLog} from '@/lib/types';

/** 每页条数。总条数与页码由后端按筛选结果算，不受这个值影响。 */
const PAGE_SIZE = 20;

/** 默认时间范围（天）。「重置筛选」要把天数改回这个值。 */
const DEFAULT_DAYS = '7';

export function KeyLogsDialog({
  apiKey,
  open,
  onOpenChange,
}: {
  /** 要查看的密钥；null = 没有选中（弹窗保持关闭即可） */
  apiKey: ApiKey | null;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const t = useT();
  const [days, setDays] = useState(DEFAULT_DAYS);
  const [status, setStatus] = useState('all');
  const [page, setPage] = useState(1);
  const [data, setData] = useState<Page<RequestLog> | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  const keyId = apiKey?.id ?? null;

  // 换一把密钥就把筛选与页码复位：天数 / 状态 / 页码都是「上一次查看」的，
  // 带过去只会让新密钥打开时先显示一张空表，甚至落到不存在的第 N 页。
  // 用渲染期纠正（与 ComboLogsDialog 同一写法），避免先按旧条件打一次请求。
  const lastKey = useRef<number | null>(null);
  if (lastKey.current !== keyId) {
    lastKey.current = keyId;
    if (days !== DEFAULT_DAYS) setDays(DEFAULT_DAYS);
    if (status !== 'all') setStatus('all');
    if (page !== 1) setPage(1);
  }

  // 每次打开都从最新一页看起：上次可能已经翻到第 5 页，期间日志被清理过的话，
  // 再打开会是一张空白表格 + 「第 5 / 1 页」这种自相矛盾的页码。
  const wasOpen = useRef(open);
  if (wasOpen.current !== open) {
    wasOpen.current = open;
    if (open && page !== 1) setPage(1);
  }

  const load = useCallback(async () => {
    if (!open || keyId == null) return;
    setLoading(true);
    setError('');
    // 先清空再取：改时间范围 / 状态时，表格标题已经变了，旧的记录却还在，
    // 用户会把上次筛选的结果当成这次的结果。
    setData(null);
    try {
      const out = await logApi.list({
        page,
        size: PAGE_SIZE,
        key_id: String(keyId),
        days: Number(days) || undefined,
        status: status === 'all' ? undefined : status,
      });
      setData(out);
    } catch (e) {
      // 读失败就清空：对着上一次的旧数据看「这批调用」比空着更误导。
      setData(null);
      setError(errText(e));
    } finally {
      setLoading(false);
    }
  }, [open, keyId, page, days, status]);

  useEffect(() => {
    if (!open) return;
    void load();
  }, [open, load]);

  /** 有没有筛选项不是默认值（决定「重置」按钮能不能点，以及空状态的措辞）。 */
  const isFiltered = days !== DEFAULT_DAYS || status !== 'all';

  function resetFilters() {
    setDays(DEFAULT_DAYS);
    setStatus('all');
    setPage(1);
  }

  const items = data?.items ?? [];
  const total = data?.total ?? 0;
  const pages = Math.max(1, Math.ceil(total / PAGE_SIZE));

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      {/* 11 列 + 展开行：给视口留出足够宽度，窄屏内部横向滚动。 */}
      <DialogContent className="max-w-[1320px]">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <ScrollText className="h-4 w-4 text-muted-foreground" />
            {t('keys.logsTitle')}
          </DialogTitle>
          <DialogDescription>
            {t('keys.logsDesc', {name: apiKey?.name ?? ''})}
          </DialogDescription>
        </DialogHeader>

        <DialogBody className="max-h-[min(820px,calc(100dvh-9rem))]">
          <div className="space-y-3 px-6 pb-4">
            <div className="flex flex-wrap items-end gap-2">
              <Select value={days} onValueChange={(v) => { setDays(v); setPage(1); }}>
                <SelectTrigger
                  size="sm"
                  className="w-[130px] bg-background"
                  aria-label={t('logs.filterRange')}
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="1">{t('logs.last24h')}</SelectItem>
                  <SelectItem value="7">{t('stats.last7')}</SelectItem>
                  <SelectItem value="30">{t('stats.last30')}</SelectItem>
                  <SelectItem value="90">{t('stats.last90')}</SelectItem>
                </SelectContent>
              </Select>
              <Select value={status} onValueChange={(v) => { setStatus(v); setPage(1); }}>
                <SelectTrigger
                  size="sm"
                  className="w-[130px] bg-background"
                  aria-label={t('accounts.colStatus')}
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="all">{t('common.all')}</SelectItem>
                  <SelectItem value="ok">{t('common.success')}</SelectItem>
                  <SelectItem value="error">{t('common.failure')}</SelectItem>
                </SelectContent>
              </Select>
              <Button
                variant="ghost"
                size="sm"
                className="rounded-full"
                disabled={!isFiltered}
                onClick={resetFilters}
              >
                <RotateCcw />
                {t('logs.reset')}
              </Button>
              <div className="ml-auto flex items-end gap-2">
                <Button
                  variant="outline"
                  size="sm"
                  className="rounded-full"
                  disabled={loading}
                  onClick={() => void load()}
                >
                  <RefreshCw className={loading ? 'animate-spin' : undefined} />
                  {t('common.refresh')}
                </Button>
              </div>
            </div>

            {loading && (
              <div className="space-y-2">
                <SkeletonBar className="h-9 w-full rounded-xl" />
                <SkeletonBar className="h-9 w-full rounded-xl" />
                <SkeletonBar className="h-9 w-full rounded-xl" />
              </div>
            )}

            {!loading && error && (
              <LoadError variant="inline" message={error} onRetry={load} />
            )}

            {!loading && !error && data && (
              <div className="overflow-x-auto rounded-[14px] border border-border/60">
                <Table>
                  <TableHeader>
                    <TableRow className="hover:bg-transparent">
                      <TableHead className="pl-3 text-[11px] text-muted-foreground">
                        {t('logs.colTime')}
                      </TableHead>
                      <TableHead className="text-[11px] text-muted-foreground">
                        {t('nav.models')}
                      </TableHead>
                      <TableHead className="text-[11px] text-muted-foreground">
                        {t('logs.colAccount')}
                      </TableHead>
                      <TableHead className="text-[11px] text-muted-foreground">
                        {t('logs.colChannel')}
                      </TableHead>
                      <TableHead className="text-[11px] text-muted-foreground">
                        {t('logs.filterIp')}
                      </TableHead>
                      <TableHead className="text-[11px] text-muted-foreground">
                        {t('accounts.colStatus')}
                      </TableHead>
                      <TableHead className="whitespace-nowrap text-[11px] text-muted-foreground">
                        {t('logs.colFirstToken')}
                      </TableHead>
                      <TableHead className="whitespace-nowrap text-[11px] text-muted-foreground">
                        {t('logs.colLatency')}
                      </TableHead>
                      <TableHead className="whitespace-nowrap text-[11px] text-muted-foreground">
                        Token
                      </TableHead>
                      <TableHead className="whitespace-nowrap text-[11px] text-muted-foreground">
                        {t('logs.colCost')}
                      </TableHead>
                      <TableHead className="whitespace-nowrap pr-3 text-[11px] text-muted-foreground">
                        {t('metric.paid')}
                      </TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {items.map((log) => (
                      <Row key={log.id} log={log} />
                    ))}
                  </TableBody>
                </Table>
                {!items.length && (
                  <EmptyState
                    icon={ScrollText}
                    title={isFiltered
                      ? t('keys.logsEmptyFiltered')
                      : t('keys.logsEmpty')}
                    className="flex flex-col items-center justify-center px-4 py-10 text-center"
                  />
                )}
              </div>
            )}

            {!loading && !error && data && total > 0 && (
              <div className="flex items-center justify-between gap-2">
                <div className="text-[11px] text-muted-foreground">
                  {t('logs.pageInfo', {
                    total: fmtNumber(total), page, pages,
                  })}
                </div>
                <div className="flex gap-1">
                  <Button
                    variant="outline"
                    size="icon"
                    className="h-7 w-7 rounded-md"
                    aria-label={t('common.previousPage')}
                    disabled={page <= 1 || loading}
                    onClick={() => setPage((p) => Math.max(1, p - 1))}
                  >
                    <ChevronLeft className="h-3.5 w-3.5" />
                  </Button>
                  <Button
                    variant="outline"
                    size="icon"
                    className="h-7 w-7 rounded-md"
                    aria-label={t('common.nextPage')}
                    disabled={page >= pages || loading}
                    onClick={() => setPage((p) => Math.min(pages, p + 1))}
                  >
                    <ChevronRight className="h-3.5 w-3.5" />
                  </Button>
                </div>
              </div>
            )}
          </div>
        </DialogBody>
      </DialogContent>
    </Dialog>
  );
}

/** 一行调用记录；点开显示 IP / 请求 ID / UA / 缓存 / 错误这些排查时才需要的字段。 */
function Row({log}: {log: RequestLog}) {
  const t = useT();
  const [open, setOpen] = useState(false);
  const tokens = log.prompt_tokens + log.completion_tokens;
  const ok = log.status >= 200 && log.status < 300;

  return (
    <Fragment>
      <TableRow
        className="cursor-pointer border-b border-border/40"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
      >
        <TableCell className="whitespace-nowrap pl-3 text-xs text-muted-foreground">
          <span className="inline-flex items-center gap-1">
            <ChevronRight
              className={'h-3 w-3 shrink-0 transition-transform ' + (open ? 'rotate-90' : '')}
            />
            {fmtDateTimeMarked(log.ts)}
          </span>
        </TableCell>
        <TableCell className="max-w-[200px] text-xs">
          <span className="line-clamp-1 break-all" title={log.model || undefined}>
            {log.model || <span className="text-muted-foreground/50">—</span>}
          </span>
        </TableCell>
        <TableCell className="max-w-[160px] text-xs">
          <AccountCell account={log.account} />
        </TableCell>
        <TableCell
          className="font-mono text-[11px] text-muted-foreground"
          title={log.channel ? `User-Agent: ${log.ua || ''}` : undefined}
        >
          {log.channel || '—'}
        </TableCell>
        <TableCell className="whitespace-nowrap font-mono text-[11px] text-muted-foreground">
          {log.ip || '—'}
        </TableCell>
        <TableCell>
          {ok ? (
            <Badge variant="secondary" className="rounded-full text-emerald-600 dark:text-emerald-400">
              {log.status}
            </Badge>
          ) : log.status >= 400 && log.status < 500 ? (
            <Badge variant="secondary" className="rounded-full bg-amber-500/12 text-amber-600 dark:text-amber-400">
              {log.status || 'ERR'}
            </Badge>
          ) : (
            <Badge variant="destructive" className="rounded-full">{log.status || 'ERR'}</Badge>
          )}
        </TableCell>
        <TableCell
          className={
            'whitespace-nowrap text-xs tabular-nums ' +
            (log.first_token_ms != null && log.first_token_ms >= 3000
              ? 'font-medium text-amber-600 dark:text-amber-400'
              : 'text-muted-foreground')
          }
        >
          {log.first_token_ms != null ? (
            fmtLatency(log.first_token_ms)
          ) : (
            <span className="text-muted-foreground/50">—</span>
          )}
        </TableCell>
        <TableCell className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">
          {fmtLatency(log.latency_ms)}
        </TableCell>
        <TableCell className="whitespace-nowrap text-xs tabular-nums">
          <div className="flex flex-col gap-0.5">
            <span>
              {tokens > 0 ? (
                <span
                  title={t('combos.logTokenSplitTitle', {
                    prompt: fmtNumber(log.prompt_tokens),
                    completion: fmtNumber(log.completion_tokens),
                  })}
                >
                  {fmtNumber(log.prompt_tokens)}
                  <span className="mx-0.5 text-muted-foreground/50">/</span>
                  {fmtNumber(log.completion_tokens)}
                </span>
              ) : (
                <span className="text-muted-foreground/60">—</span>
              )}
              {log.stream && (
                <span className="ml-1 text-[10px] text-muted-foreground">
                  {t('logs.streamShort')}
                </span>
              )}
            </span>
            {typeof log.cache_hit_tokens === 'number' && (
              <span
                className={
                  'text-[10px] ' +
                  (log.cache_hit_tokens > 0
                    ? 'text-emerald-600 dark:text-emerald-400'
                    : 'text-amber-600 dark:text-amber-400')
                }
                title={t('logs.cacheTitle', {
                  hit: fmtNumber(log.cache_hit_tokens),
                  miss: fmtNumber(log.cache_miss_tokens ?? 0),
                })}
              >
                {log.cache_hit_tokens > 0
                  ? t('logs.cacheShort', {
                      pct: cacheHitPct(log.cache_hit_tokens, log.cache_miss_tokens),
                    })
                  : t('logs.cacheMissShort')}
              </span>
            )}
          </div>
        </TableCell>
        <TableCell className="whitespace-nowrap text-xs tabular-nums">
          {log.cost != null ? (
            fmtMoney(log.cost)
          ) : (
            <span className="text-muted-foreground/60">—</span>
          )}
        </TableCell>
        <TableCell className="whitespace-nowrap pr-3 text-xs tabular-nums">
          {typeof log.credit === 'number' ? (
            <span className={log.credit > 0 ? 'text-amber-600 dark:text-amber-400' : ''}>
              {fmtCredit(log.credit)}
            </span>
          ) : (
            <span className="text-muted-foreground/60" title={t('logs.noCreditTitle')}>—</span>
          )}
        </TableCell>
      </TableRow>
      {open && (
        <TableRow className="border-b border-border/40 bg-muted/30 hover:bg-muted/30">
          <TableCell colSpan={11} className="px-3 py-2">
            <div className="grid gap-x-6 gap-y-1 text-[11px] md:grid-cols-2 xl:grid-cols-3">
              <Detail label={t('logs.rowIp')} value={log.ip || '—'} mono />
              <Detail label={t('logs.rowRequestId')} value={log.request_id || '—'} mono />
              <Detail label="User-Agent" value={log.ua || '—'} mono />
              {/* 映射模型：组合 / 别名解析后实际落到的模型，可能和上方「模型」列不同 */}
              <Detail label={t('logs.rowMappedModel')} value={log.mapped_model || '—'} mono />
              <Detail label={t('logs.colEffort')} value={log.effort || '—'} mono />
              <Detail
                label={t('logs.rowFirstFrame')}
                value={log.first_frame_ms != null
                  ? fmtLatency(log.first_frame_ms)
                  : t('logs.notCollected')}
              />
              <Detail
                label={t('logs.rowStream')}
                value={log.stream ? t('common.yes') : t('common.no')}
              />
              <Detail
                label={t('logs.rowCacheHit')}
                value={log.cache_hit_tokens != null
                  ? fmtNumber(log.cache_hit_tokens)
                  : t('logs.notCollected')}
              />
              <Detail
                label={t('logs.rowCacheMiss')}
                value={log.cache_miss_tokens != null
                  ? fmtNumber(log.cache_miss_tokens)
                  : t('logs.notCollected')}
              />
              <Detail
                label={t('logs.rowCacheWrite')}
                value={log.cache_write_tokens != null
                  ? fmtNumber(log.cache_write_tokens)
                  : t('logs.notCollected')}
              />
              {log.error ? (
                <Detail label={t('logs.rowError')} value={log.error} mono />
              ) : null}
            </div>
          </TableCell>
        </TableRow>
      )}
    </Fragment>
  );
}

/** 展开行里的一对「标签 + 值」；值用等宽字体并允许换行（UA / 请求 ID 都很长）。 */
function Detail({label, value, mono}: {label: string; value: string; mono?: boolean}) {
  return (
    <span className="inline-flex min-w-0 items-baseline gap-1.5">
      <span className="shrink-0 text-muted-foreground">{label}</span>
      <span className={'min-w-0 break-all text-foreground' + (mono ? ' font-mono' : '')}>
        {value}
      </span>
    </span>
  );
}

/**
 * 账号列（issue #69）：上游日志里的形状是 `昵称(uid8)`。
 *
 * 与日志页 / 组合日志同一拆法：昵称给人看，uid 用于和账号页 / 上游日志对齐
 * （重名的账号靠它区分）。对不上这个形状时原样显示，不丢信息。
 */
function AccountCell({account}: {account: string | null}) {
  if (!account) {
    return <span className="text-muted-foreground/50">—</span>;
  }
  const m = account.match(/^(.*?)\(([^()]*)\)$/);
  return (
    <>
      <span>{m ? m[1] : account}</span>
      {m && m[2] && (
        <span className="ml-1 font-mono text-[11px] text-muted-foreground">{m[2]}</span>
      )}
    </>
  );
}
