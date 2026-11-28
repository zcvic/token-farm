'use client';

import {useCallback, useMemo, useState} from 'react';
import {
  CalendarCheck,
  KeyRound,
  Loader2,
  RefreshCw,
  Trash2,
} from 'lucide-react';

import {ConfirmDialog} from '@/components/common/layout/ConfirmDialog';
import {LoadError} from '@/components/common/states/LoadError';
import {SkeletonBar} from '@/components/common/states/SkeletonBar';
import {RefreshPlanCard} from '@/components/common/accounts/RefreshPlanCard';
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
import {accountApi, errText, platformApi} from '@/lib/api';
import {useAsyncAll} from '@/lib/use-async-data';
import {useAuth} from '@/lib/auth-context';
import {useHeartbeat} from '@/lib/use-heartbeat';
import {useRealm} from '@/lib/realm-context';
import {useT} from '@/lib/i18n/provider';
import {checkinResultText, taskLogResultText} from '@/lib/tasklog-text';
import {fmtDateTimeMarked, fmtNumber} from '@/lib/format';
import {notify} from '@/lib/toast';
import type {
  CheckinLog,
  CheckinLogPage,
  PlatformAccount,
  PlatformInfo,
  TaskLog,
  TaskLogResponse,
} from '@/lib/types';
import {PlatformTasksPanel} from './PlatformTasksPanel';

/** 单次拉取上限：与 WorkBuddy 任务页同一口径，避免记录越积越多拖慢页面 */
const CHECKIN_LIMIT = 200;
const TASK_LIMIT = 200;
const RANGES = [
  {value: '1', key: 'logs.last24h'},
  {value: '7', key: 'stats.last7'},
  {value: '30', key: 'stats.last30'},
  {value: '90', key: 'stats.last90'},
];

const SOURCE_LABEL_KEYS: Record<string, string> = {
  manual: 'tasks.sourceManual',
  'manual-batch': 'tasks.sourceManualBatch',
  add: 'tasks.sourceAdd',
  auto: 'tasks.sourceAuto',
  'platform-manual': 'platforms.tasks.sourcePlatformManual',
  'platform-batch': 'platforms.tasks.sourcePlatformBatch',
};

const KIND_LABEL_KEYS: Record<string, string> = {
  keepalive: 'tasks.kindKeepalive',
  checkin: 'tasks.kindCheckin',
  credit: 'tasks.kindCredit',
  taskrun: 'tasks.kindTaskrun',
};

const LEVEL_TONE: Record<string, string> = {
  credit: 'text-emerald-600 dark:text-emerald-400',
  ok: 'text-muted-foreground',
  info: 'text-muted-foreground',
  warn: 'text-amber-600 dark:text-amber-400',
  error: 'text-red-600 dark:text-red-400',
};

/** 取数完成前的稳定空值（写进 useMemo 依赖时不能每次新建） */
const EMPTY_CHECKIN_LOGS: CheckinLog[] = [];
const EMPTY_TASK_LOGS: TaskLog[] = [];
const EMPTY_KINDS: Record<string, string> = {};
const EMPTY_CHECKIN_PAGE: CheckinLogPage = {
  items: EMPTY_CHECKIN_LOGS, total: 0, local_total: 0, auto_total: 0,
};
const EMPTY_TASK_PAGE: TaskLogResponse = {
  logs: EMPTY_TASK_LOGS,
  total: 0,
  stats: {by_kind: {}, total: 0, total_credits: 0},
  kinds: EMPTY_KINDS,
  collector: {},
};

/**
 * 平台账号页的「任务」视图。
 *
 * 与 WorkBuddy 的 `/tasks` 对齐：签到记录、令牌续期记录、令牌刷新计划；
 * 平台专属动作（邀请码 / 兑换码 / 成长任务）由 `PlatformTasksPanel` 承担。
 *
 * 功能区按**能力位**显示，不按平台名硬编码：
 *   · `supports_checkin`        → 签到记录
 *   · `supports_token_refresh`  → 令牌续期记录 + 立即刷新 + 刷新计划
 *   · `supports_tasks`          → 平台专属任务面板
 * 三者都没有的平台只显示一句「没有需要维护的任务」，不铺空表格凑数。
 */
export function PlatformTaskPage({
  platform,
  label,
  info,
  accounts,
  onAccountsChanged,
}: {
  platform: string;
  label: string;
  info: PlatformInfo | null;
  accounts: PlatformAccount[];
  /** 立即刷新令牌后回调账号列表，让到期时间 / 状态跟着更新 */
  onAccountsChanged?: () => void;
}) {
  const t = useT();
  const {isAdmin} = useAuth();
  const {realm} = useRealm();

  const supportsCheckin = !!info?.supports_checkin;
  const supportsTokenRefresh = !!info?.supports_token_refresh;
  const supportsTasks = !!info?.supports_tasks;
  const hasAnyFeature = supportsCheckin || supportsTokenRefresh || supportsTasks;

  const [checkinDays, setCheckinDays] = useState('7');
  const [renewalDays, setRenewalDays] = useState('7');
  const [refreshing, setRefreshing] = useState(false);
  /** 手机端两张记录卡二选一，桌面端并排（与 WorkBuddy 任务页同一取舍） */
  const [mobileTab, setMobileTab] = useState<'checkin' | 'renewal'>('checkin');

  const data = useAsyncAll({
    checkin: () =>
      supportsCheckin
        ? accountApi.checkinLogs(CHECKIN_LIMIT, 0, undefined, Number(checkinDays),
                                 realm, platform)
        : Promise.resolve(EMPTY_CHECKIN_PAGE),
    tasks: () =>
      supportsTokenRefresh
        ? accountApi.taskLogs(TASK_LIMIT, 0, undefined, undefined,
                              Number(renewalDays), realm, platform)
        : Promise.resolve(EMPTY_TASK_PAGE),
  }, [platform, realm, supportsCheckin, supportsTokenRefresh],
     [checkinDays, renewalDays]);

  useHeartbeat(data.reload, 30000);

  const checkinLogs = data.values.checkin?.items ?? EMPTY_CHECKIN_LOGS;
  const checkinTotal = data.values.checkin?.total ?? 0;
  const checkinFailed = 'checkin' in data.errors;

  const taskLogs = data.values.tasks?.logs ?? EMPTY_TASK_LOGS;
  const taskTotal = data.values.tasks?.total ?? 0;
  const kindLabels = data.values.tasks?.kinds ?? EMPTY_KINDS;
  const tasksFailed = 'tasks' in data.errors;

  /** uid → 昵称：平台任务记录只带 uid，账号列用账号页同一份数据补全 */
  const nicknameOf = useMemo(() => {
    const map = new Map<string, string>();
    for (const account of accounts) {
      map.set(account.uid, account.nickname || account.uid);
    }
    return (uid: string) => map.get(uid) || uid || '—';
  }, [accounts]);

  function accountLabel(uid?: string) {
    return nicknameOf(String(uid || ''));
  }

  function sourceLabel(source: string) {
    const key = SOURCE_LABEL_KEYS[source];
    return key ? t(key) : source;
  }

  function kindLabel(kind: string, fallback?: string) {
    const key = KIND_LABEL_KEYS[kind];
    return key ? t(key) : (fallback ?? kind);
  }

  const refreshAll = useCallback(async () => {
    if (!isAdmin || refreshing) return;
    setRefreshing(true);
    try {
      const r = await platformApi.refreshAll(platform, true);
      const detail = t('platforms.tasks.renewalDone', {
        ok: r.renewed, failed: r.failed, skipped: r.skipped,
      });
      if (r.failed > 0) notify.warn(t('platforms.tasks.renewalPartial'), detail);
      else notify.ok(t('platforms.tasks.renewalFinished'), detail);
      await data.reload();
      onAccountsChanged?.();
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setRefreshing(false);
    }
  }, [data, isAdmin, onAccountsChanged, platform, refreshing, t]);

  if (!hasAnyFeature) {
    return (
      <section className="rounded-[20px] bg-muted px-4 py-10 text-center">
        <KeyRound className="mx-auto h-5 w-5 text-muted-foreground" />
        <p className="mt-2 text-xs font-medium">
          {t('platforms.tasks.noneAvailable')}
        </p>
        <p className="mt-1 text-[11px] leading-5 text-muted-foreground">
          {t('platforms.tasks.noneAvailableDesc')}
        </p>
      </section>
    );
  }

  const bothRecords = supportsCheckin && supportsTokenRefresh;

  const checkinCard = supportsCheckin ? (
    <section
      className={
        'flex h-[360px] flex-col overflow-hidden rounded-[20px] bg-muted md:h-[470px] '
        + (bothRecords && mobileTab !== 'checkin' ? 'hidden ' : '')
        + 'md:flex'
      }
    >
      <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 px-3.5 py-3">
        <div className="flex min-w-0 items-center gap-2 text-xs font-medium">
          <CalendarCheck className="h-3.5 w-3.5 shrink-0" />
          <span className="shrink-0">{t('platforms.checkinHistoryTitle')}</span>
          <span className="hidden truncate text-[11px] font-normal text-muted-foreground sm:inline">
            · {label}
          </span>
          {checkinTotal > 0 && (
            <Badge variant="secondary" className="rounded-md px-1.5 text-[10px] tabular-nums">
              {checkinTotal}
            </Badge>
          )}
        </div>
        <div className="flex items-center gap-1.5">
          <Select value={checkinDays} onValueChange={setCheckinDays}>
            <SelectTrigger className="h-7 w-[116px] rounded-full text-[11px]"
                           aria-label={t('platforms.checkinHistoryTitle')}>
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {RANGES.map((r) => (
                <SelectItem key={r.value} value={r.value} className="text-xs">
                  {t(r.key)}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          {isAdmin && checkinTotal > 0 && (
            <ConfirmDialog
              title={t('platforms.tasks.clearCheckinTitle')}
              description={t('platforms.tasks.clearCheckinDesc')}
              confirmText={t('common.clear')}
              destructive
              onConfirm={async () => {
                await accountApi.clearCheckinLogs(platform);
                notify.ok(t('logs.cleared'));
                await data.reload();
              }}
              trigger={
                <Button variant="ghost" size="sm" className="h-7 rounded-full text-red-500">
                  <Trash2 className="h-3.5 w-3.5" />
                  {t('common.clear')}
                </Button>
              }
            />
          )}
        </div>
      </div>

      <div className="scroll-slim min-h-0 flex-1 overflow-auto">
        {data.isInitialLoading ? (
          <div className="space-y-2 px-3.5 py-3">
            <SkeletonBar className="h-4 w-40" />
            <SkeletonBar className="h-4 w-64" />
            <SkeletonBar className="h-4 w-52" />
          </div>
        ) : (
          <>
            {checkinFailed && (
              <div className="px-3.5 pt-3">
                <LoadError message={t('tasks.checkinLoadFailed')} onRetry={data.reload} />
              </div>
            )}
            {checkinLogs.length ? (
              <Table className="[&_td]:py-1 [&_th]:h-8">
                <TableHeader>
                  <TableRow className="border-b border-border/60 hover:bg-transparent">
                    <TableHead className="pl-3.5 text-[11px] text-muted-foreground">
                      {t('logs.colTime')}
                    </TableHead>
                    <TableHead className="text-[11px] text-muted-foreground">
                      {t('tasks.colAccount')}
                    </TableHead>
                    <TableHead className="text-[11px] text-muted-foreground">
                      {t('tasks.colSource')}
                    </TableHead>
                    <TableHead className="pr-3.5 text-[11px] text-muted-foreground">
                      {t('tasks.colResult')}
                    </TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {checkinLogs.map((log) => (
                    <TableRow key={log.id} className="border-b border-border/40">
                      <TableCell className="pl-3.5 text-xs tabular-nums text-muted-foreground">
                        {fmtDateTimeMarked(log.ts)}
                      </TableCell>
                      <TableCell className="max-w-[150px] truncate text-xs"
                                 title={accountLabel(log.uid)}>
                        {accountLabel(log.uid)}
                      </TableCell>
                      <TableCell className="text-xs text-muted-foreground">
                        {sourceLabel(log.source)}
                      </TableCell>
                      <TableCell className="pr-3.5">
                        <span
                          className={
                            'text-[11px] font-medium '
                            + (log.success
                              ? 'text-emerald-600 dark:text-emerald-400'
                              : 'text-red-600 dark:text-red-400')
                          }
                          title={log.message}
                        >
                          {checkinResultText(log)}
                          {typeof log.credits === 'number' && log.credits > 0 && (
                            <span className="ml-1 text-emerald-600 dark:text-emerald-400">
                              +{log.credits}
                            </span>
                          )}
                        </span>
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            ) : checkinFailed ? null : (
              <div className="px-3.5 py-10 text-center text-xs text-muted-foreground">
                {t('platforms.checkinHistoryEmpty')}
              </div>
            )}
          </>
        )}
      </div>

      <ListFooter total={checkinTotal} shown={checkinLogs.length}
                  totalUnknown={checkinFailed && !checkinLogs.length} />
    </section>
  ) : null;

  const renewalCard = supportsTokenRefresh ? (
    <section
      className={
        'flex h-[360px] flex-col overflow-hidden rounded-[20px] bg-muted md:h-[470px] '
        + (bothRecords && mobileTab !== 'renewal' ? 'hidden ' : '')
        + 'md:flex'
      }
    >
      <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 px-3.5 py-3">
        <div className="flex min-w-0 items-center gap-2 text-xs font-medium">
          <KeyRound className="h-3.5 w-3.5 shrink-0" />
          <span className="shrink-0">{t('platforms.tasks.renewalTitle')}</span>
          <span className="hidden truncate text-[11px] font-normal text-muted-foreground sm:inline">
            {t('platforms.tasks.renewalSubtitle')}
          </span>
          {taskTotal > 0 && (
            <Badge variant="secondary" className="rounded-md px-1.5 text-[10px] tabular-nums">
              {taskTotal}
            </Badge>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          <Select value={renewalDays} onValueChange={setRenewalDays}>
            <SelectTrigger className="h-7 w-[116px] rounded-full text-[11px]"
                           aria-label={t('platforms.tasks.renewalTitle')}>
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {RANGES.map((r) => (
                <SelectItem key={r.value} value={r.value} className="text-xs">
                  {t(r.key)}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          {isAdmin && (
            <Button
              variant="outline"
              size="sm"
              className="h-7 rounded-full text-[11px]"
              disabled={refreshing}
              title={t('platforms.tasks.renewalRunHint')}
              onClick={() => void refreshAll()}
            >
              {refreshing
                ? <Loader2 className="h-3.5 w-3.5 animate-spin" />
                : <RefreshCw className="h-3.5 w-3.5" />}
              {t('platforms.tasks.renewalRun')}
            </Button>
          )}
          {isAdmin && taskTotal > 0 && (
            <ConfirmDialog
              title={t('platforms.tasks.clearRenewalTitle')}
              description={t('platforms.tasks.clearRenewalDesc')}
              confirmText={t('common.clear')}
              destructive
              onConfirm={async () => {
                await accountApi.clearTaskLogs(platform);
                notify.ok(t('logs.cleared'));
                await data.reload();
              }}
              trigger={
                <Button variant="ghost" size="sm" className="h-7 rounded-full text-red-500">
                  <Trash2 className="h-3.5 w-3.5" />
                  {t('common.clear')}
                </Button>
              }
            />
          )}
        </div>
      </div>

      <div className="scroll-slim min-h-0 flex-1 overflow-auto">
        {data.isInitialLoading ? (
          <div className="space-y-2 px-3.5 py-3">
            <SkeletonBar className="h-4 w-40" />
            <SkeletonBar className="h-4 w-64" />
            <SkeletonBar className="h-4 w-52" />
          </div>
        ) : (
          <>
            {tasksFailed && (
              <div className="px-3.5 pt-3">
                <LoadError message={t('tasks.taskLogLoadFailed')} onRetry={data.reload} />
              </div>
            )}
            {taskLogs.length ? (
              <Table className="[&_td]:py-1 [&_th]:h-8">
                <TableHeader>
                  <TableRow className="border-b border-border/60 hover:bg-transparent">
                    <TableHead className="pl-3.5 text-[11px] text-muted-foreground">
                      {t('logs.colTime')}
                    </TableHead>
                    <TableHead className="text-[11px] text-muted-foreground">
                      {t('tasks.colAccount')}
                    </TableHead>
                    <TableHead className="text-[11px] text-muted-foreground">
                      {t('tasks.colKind')}
                    </TableHead>
                    <TableHead className="pr-3.5 text-[11px] text-muted-foreground">
                      {t('tasks.colResult')}
                    </TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {taskLogs.map((log) => (
                    <TableRow key={log.id} className="border-b border-border/40">
                      <TableCell className="pl-3.5 text-xs tabular-nums text-muted-foreground">
                        {fmtDateTimeMarked(log.ts)}
                      </TableCell>
                      <TableCell className="max-w-[150px] truncate text-xs"
                                 title={accountLabel(log.uid)}>
                        {accountLabel(log.uid)}
                      </TableCell>
                      <TableCell className="text-xs">
                        {kindLabel(log.kind, kindLabels[log.kind])}
                      </TableCell>
                      <TableCell
                        className={'pr-3.5 max-w-[420px] truncate text-[11px] '
                          + (LEVEL_TONE[log.level] || '')}
                        title={log.message}
                      >
                        {taskLogResultText(log)}
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            ) : tasksFailed ? null : (
              <div className="px-3.5 py-10 text-center text-xs leading-5 text-muted-foreground">
                {t('platforms.tasks.renewalEmpty')}
                <br />
                {t('platforms.tasks.renewalEmptyHint')}
              </div>
            )}
          </>
        )}
      </div>

      <ListFooter total={taskTotal} shown={taskLogs.length}
                  totalUnknown={tasksFailed && !taskLogs.length} />
    </section>
  ) : null;

  return (
    <div className="flex flex-col gap-4">
      {supportsTasks && (
        <PlatformTasksPanel platform={platform} label={label} accounts={accounts} />
      )}

      {isAdmin && supportsTokenRefresh && (
        <RefreshPlanCard tokenOnly onRan={() => void data.reload()} />
      )}

      {bothRecords && (
        <div className="flex gap-1 rounded-full bg-muted p-1 md:hidden">
          {([
            ['checkin', t('platforms.checkinHistoryTitle')],
            ['renewal', t('platforms.tasks.renewalTitle')],
          ] as const).map(([id, text]) => (
            <button
              key={id}
              type="button"
              onClick={() => setMobileTab(id)}
              className={
                'flex-1 rounded-full px-3 py-1.5 text-xs transition-colors '
                + (mobileTab === id
                  ? 'bg-background font-medium text-foreground shadow-sm'
                  : 'text-muted-foreground')
              }
            >
              {text}
            </button>
          ))}
        </div>
      )}

      <div className={bothRecords ? 'grid grid-cols-1 gap-4 lg:grid-cols-2' : ''}>
        {checkinCard}
        {renewalCard}
      </div>

      {supportsTokenRefresh && (
        <p className="px-1 text-[11px] leading-5 text-muted-foreground">
          {t('platforms.tasks.renewalHint')}
        </p>
      )}
    </div>
  );
}

/** 列表底部：总数与截断说明（与 WorkBuddy 任务页同一口径） */
function ListFooter({
  total, shown, totalUnknown = false,
}: {
  total: number;
  shown: number;
  totalUnknown?: boolean;
}) {
  const t = useT();
  if (totalUnknown) return null;
  return (
    <div className="flex shrink-0 flex-wrap items-center gap-x-2 border-t border-border/40 px-3.5 py-2 text-[11px] text-muted-foreground">
      <span className="tabular-nums">{t('tasks.footerTotal', {n: fmtNumber(total)})}</span>
      {total > shown && (
        <span className="text-amber-600 dark:text-amber-400">
          {t('tasks.footerTruncated', {n: fmtNumber(shown)})}
        </span>
      )}
    </div>
  );
}
