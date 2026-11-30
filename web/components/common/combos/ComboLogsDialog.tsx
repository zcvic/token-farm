'use client';

/**
 * 单个组合的请求日志弹窗。
 *
 * 组合是虚拟平台，日志里有两层名字：`model` 是客户端请求的 `combo/<name>`，
 * `mapped_model` 是这次实际落到的成员。用户在组合页最常问的就是「这个组合
 * 到底把请求分给了谁、有没有一直失败」，而日志页的模型筛选是模糊匹配
 * （`combo/fast` 会连带 `combo/fast2`），也没法给出「整个时间范围」的汇总。
 * 所以这里走后端专门的等值查询，并展示成功率 / 平均耗时。列表一行给出
 * 时间、成员、密钥、账号、渠道、状态、首帧 / 首字 / 总耗时、输入输出 Token、
 * 积分与费用；点开一行还能看到 IP、请求 ID、UA 与缓存三段——这几项排查时才
 * 需要，常驻会把表格撑得没法看。
 */

import {Fragment, useCallback, useEffect, useState} from 'react';
import {ChevronRight, Download, RefreshCw, ScrollText} from 'lucide-react';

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
import {notify} from '@/lib/toast';
import type {ComboLogsResponse, RequestLog} from '@/lib/types';

/** 一次最多展示多少条。汇总由后端按整段时间算，不受这个上限影响。 */
const LOG_LIMIT = 100;

export function ComboLogsDialog({
  name,
  open,
  onOpenChange,
}: {
  name: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const t = useT();
  const [days, setDays] = useState('7');
  const [data, setData] = useState<ComboLogsResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [error, setError] = useState('');

  const load = useCallback(async () => {
    if (!name) return;
    setLoading(true);
    setError('');
    // 先清空再取：否则切换到另一个组合、或改时间范围时，标题已经是新的，
    // 汇总却还是上一次的，短暂显示一组不属于当前组合的数字。
    setData(null);
    try {
      setData(await logApi.comboLogs(name, {days: Number(days) || 7, limit: LOG_LIMIT}));
    } catch (e) {
      // 读失败就清空：对着上一次的旧数据看「成功率」比空着更误导。
      setData(null);
      setError(errText(e));
    } finally {
      setLoading(false);
    }
  }, [name, days]);

  useEffect(() => {
    if (!open) return;
    void load();
  }, [open, load]);

  /**
   * 导出当前时间范围的**全部**记录（不受列表 100 条限制）。
   *
   * 后端有行数上限，超出时只给最近的一段并用响应头说明；这里必须把
   * 「没导全」如实说出来，否则用户会拿一份不完整的数据做统计。
   */
  const exportLogs = useCallback(async () => {
    if (!name || exporting) return;
    setExporting(true);
    try {
      const out = await logApi.comboLogsExport(name, {days: Number(days) || 7});
      const url = URL.createObjectURL(out.blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = out.filename;
      link.click();
      URL.revokeObjectURL(url);
      if (out.truncated) {
        notify.info(t('combos.logExportTruncated', {
          rows: fmtNumber(out.rows), total: fmtNumber(out.total),
        }));
      } else {
        notify.ok(t('combos.logExportDone', {rows: fmtNumber(out.rows)}));
      }
    } catch (e) {
      notify.err(t('combos.logExportFail'), errText(e));
    } finally {
      setExporting(false);
    }
  }, [name, days, exporting, t]);

  const comboId = `combo/${name}`;
  const items = data?.items ?? [];
  const summary = data?.summary;

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-[1180px]" showCloseButton>
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <ScrollText className="h-4 w-4 text-muted-foreground" />
            {t('combos.logTitle', {name})}
          </DialogTitle>
          <DialogDescription>
            {t('combos.logDesc', {name})}
          </DialogDescription>
        </DialogHeader>

        <DialogBody className="max-h-[min(680px,calc(100dvh-12rem))]">
          <div className="space-y-3 px-6 pb-4">
            <div className="flex flex-wrap items-end justify-between gap-2">
              <div className="flex items-end gap-2">
                <Select value={days} onValueChange={setDays}>
                  <SelectTrigger
                    size="sm"
                    className="w-[150px] bg-background"
                    aria-label={t('logs.filterRange')}
                  >
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="1">{t('logs.last24h')}</SelectItem>
                    <SelectItem value="7">{t('stats.last7')}</SelectItem>
                    <SelectItem value="30">{t('stats.last30')}</SelectItem>
                  </SelectContent>
                </Select>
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
                <Button
                  variant="outline"
                  size="sm"
                  className="rounded-full"
                  disabled={loading || exporting || !summary || summary.total <= 0}
                  onClick={() => void exportLogs()}
                >
                  <Download className={exporting ? 'animate-pulse' : undefined} />
                  {t('combos.logExport')}
                </Button>
              </div>
              {summary && (
                <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-muted-foreground">
                  <Stat label={t('combos.logRequests')} value={fmtNumber(summary.total)} />
                  <Stat
                    label={t('combos.logSuccessRate')}
                    value={summary.success_rate == null
                      ? '—'
                      : `${Math.round(summary.success_rate * 100)}%`}
                    tone={summary.success_rate != null && summary.success_rate < 0.9
                      ? 'warn'
                      : 'ok'}
                  />
                  <Stat
                    label={t('combos.logAvgLatency')}
                    value={summary.avg_latency_ms == null
                      ? '—'
                      : fmtLatency(summary.avg_latency_ms)}
                  />
                  <Stat label={t('combos.logTokens')} value={fmtNumber(summary.total_tokens)} />
                  <Stat label={t('metric.paid')} value={fmtCredit(summary.total_credit)} />
                </div>
              )}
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
                        {t('combos.logColTime')}
                      </TableHead>
                      <TableHead className="text-[11px] text-muted-foreground">
                        {t('combos.logColMember')}
                      </TableHead>
                      {/* 密钥 / 账号：组合把多个平台的账号混在一个入口后面，
                          排查「谁在用、实际落在哪个号」比单独看模型重要得多。 */}
                      <TableHead className="text-[11px] text-muted-foreground">
                        {t('logs.filterKey')}
                      </TableHead>
                      <TableHead className="text-[11px] text-muted-foreground">
                        {t('logs.colAccount')}
                      </TableHead>
                      <TableHead className="text-[11px] text-muted-foreground">
                        {t('logs.colChannel')}
                      </TableHead>
                      <TableHead className="text-[11px] text-muted-foreground">
                        {t('combos.logColStatus')}
                      </TableHead>
                      {/* 首帧 / 首字分开：组合变慢时先判断是「建连排队」还是
                          「上游迟迟不出正文」，只看总耗时分不出来。 */}
                      <TableHead className="text-[11px] text-muted-foreground">
                        {t('logs.colFirstFrame')}
                      </TableHead>
                      <TableHead className="text-[11px] text-muted-foreground">
                        {t('logs.colFirstToken')}
                      </TableHead>
                      <TableHead className="text-[11px] text-muted-foreground">
                        {t('combos.logColLatency')}
                      </TableHead>
                      <TableHead className="whitespace-nowrap text-[11px] text-muted-foreground">
                        {t('combos.logColTokensInOut')}
                      </TableHead>
                      <TableHead className="whitespace-nowrap text-[11px] text-muted-foreground">
                        {t('metric.paid')}
                      </TableHead>
                      <TableHead className="whitespace-nowrap text-[11px] text-muted-foreground">
                        {t('logs.colCost')}
                      </TableHead>
                      <TableHead className="pr-3 text-[11px] text-muted-foreground">
                        {t('combos.logColError')}
                      </TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {items.map((log) => (
                      <Row key={log.id} log={log} comboId={comboId} />
                    ))}
                  </TableBody>
                </Table>
                {!items.length && (
                  <EmptyState
                    icon={ScrollText}
                    title={t('combos.logEmpty')}
                    className="flex flex-col items-center justify-center px-4 py-10 text-center"
                  />
                )}
              </div>
            )}

            {!loading && !error && data && data.total > items.length && (
              <p className="text-[11px] text-muted-foreground">
                {t('combos.logTruncated', {shown: fmtNumber(items.length), total: fmtNumber(data.total)})}
              </p>
            )}
          </div>
        </DialogBody>
      </DialogContent>
    </Dialog>
  );
}

function Stat({
  label,
  value,
  tone,
}: {
  label: string;
  value: string;
  tone?: 'ok' | 'warn';
}) {
  return (
    <span className="inline-flex items-baseline gap-1">
      <span>{label}</span>
      <span
        className={
          'font-mono text-xs tabular-nums ' +
          (tone === 'warn'
            ? 'text-amber-600 dark:text-amber-400'
            : tone === 'ok'
              ? 'text-emerald-600 dark:text-emerald-400'
              : 'text-foreground')
        }
      >
        {value}
      </span>
    </span>
  );
}

function Row({log, comboId}: {log: RequestLog; comboId: string}) {
  const t = useT();
  const [open, setOpen] = useState(false);
  // 成员全失败时 `mapped_model` 仍是组合名本身——那不是「实际成员」。
  const member = log.mapped_model && log.mapped_model !== comboId
    ? log.mapped_model
    : '';
  const realm = log.realm === 'cn' || log.realm === 'global' ? log.realm : '';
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
        <TableCell className="text-xs">
          <span className="inline-flex flex-wrap items-center gap-1">
            <span className="font-mono">{member || '—'}</span>
            {member && realm ? (
              <span className="rounded-full border border-border/70 px-1.5 py-0.5 text-[10px] text-muted-foreground">
                {t(`realm.${realm}`)}
              </span>
            ) : null}
          </span>
        </TableCell>
        {/* 本次用的密钥：组合被多个客户端共用时，先分清「谁在打」再谈优化。 */}
        <TableCell className="max-w-[140px] text-xs">
          <span className="line-clamp-1 break-all" title={log.key_name || undefined}>
            {log.key_name || <span className="text-muted-foreground/50">—</span>}
          </span>
        </TableCell>
        <TableCell className="max-w-[160px] text-xs">
          <AccountCell account={log.account} />
        </TableCell>
        {/* 客户端渠道：按 UA 归类，用来定位「哪类客户端在把账号打进 429」。 */}
        <TableCell
          className="font-mono text-[11px] text-muted-foreground"
          title={log.channel ? `User-Agent: ${log.ua || ''}` : undefined}
        >
          {log.channel || '—'}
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
        {/* 首帧：上游第一个带负载的 data 帧；判断「建连 / 排队」快慢看这一列。 */}
        <TableCell className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">
          {log.first_frame_ms != null ? (
            fmtLatency(log.first_frame_ms)
          ) : (
            <span className="text-muted-foreground/50">—</span>
          )}
        </TableCell>
        {/* 首字：上游多久开始回话；超过 3s 标黄，与日志页同一阈值。 */}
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
        {/* Token 拆成输入 / 输出：组合里同一个入口可能落到上下文完全不同的成员，
            只看合计会以为「花了同样多的 token」，实际输入输出比例差别很大。 */}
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
            {/* 提示词缓存按账号存：组合换成员就会换缓存前缀，这一行与「账号」
                列对着看才能解释「为什么换了成员之后命中率掉了」。 */}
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
                  ? t('logs.cacheShort', {pct: cacheHitPct(log.cache_hit_tokens, log.cache_miss_tokens)})
                  : t('logs.cacheMissShort')}
              </span>
            )}
          </div>
        </TableCell>
        <TableCell className="whitespace-nowrap text-xs tabular-nums">
          {typeof log.credit === 'number' ? (
            <span className={log.credit > 0 ? 'text-amber-600 dark:text-amber-400' : ''}>
              {fmtCredit(log.credit)}
            </span>
          ) : (
            <span className="text-muted-foreground/60" title={t('logs.noCreditTitle')}>—</span>
          )}
        </TableCell>
        {/* 费用：null = 该模型没收录价目，显示「—」而不是 ¥0。 */}
        <TableCell className="whitespace-nowrap text-xs tabular-nums">
          {log.cost != null ? (
            fmtMoney(log.cost)
          ) : (
            <span className="text-muted-foreground/60">—</span>
          )}
        </TableCell>
        <TableCell className="max-w-[260px] pr-3 text-xs text-muted-foreground">
          {log.error ? (
            <span className="line-clamp-2 break-all" title={log.error}>{log.error}</span>
          ) : (
            <span className="text-muted-foreground/50">—</span>
          )}
        </TableCell>
      </TableRow>
      {open && (
        <TableRow className="border-b border-border/40 bg-muted/30 hover:bg-muted/30">
          <TableCell colSpan={13} className="px-3 py-2">
            <div className="grid gap-x-6 gap-y-1 text-[11px] md:grid-cols-2 xl:grid-cols-3">
              <Detail label={t('logs.rowIp')} value={log.ip || '—'} mono />
              <Detail label={t('logs.rowRequestId')} value={log.request_id || '—'} mono />
              <Detail label="User-Agent" value={log.ua || '—'} mono />
              <Detail label={t('logs.colEffort')} value={log.effort || '—'} mono />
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
 * 与日志页同一拆法：昵称给人看，uid 用于和账号页 / 上游日志对齐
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
