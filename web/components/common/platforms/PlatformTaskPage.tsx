'use client';

import {useCallback, useMemo, useState} from 'react';
import {
  CalendarCheck,
  Coins,
  Filter,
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
  const [autoDays, setAutoDays] = useState('7');
  const [autoKind, setAutoKind] = useState<string>('all');
  const [refreshing, setRefreshing] = useState(false);
  /** 手机端按可用记录卡分段切换，桌面端并排（与 WorkBuddy 任务页同一取舍） */
  const [mobileTab, setMobileTab] =
    useState<'checkin' | 'renewal' | 'auto'>('checkin');

  const data = useAsyncAll({
    checkin: () =>
      supportsCheckin
        ? accountApi.checkinLogs(CHECKIN_LIMIT, 0, undefined, Number(checkinDays),
                                 realm, platform)
        : Promise.resolve(EMPTY_CHECKIN_PAGE),
    renewal: () =>
      supportsTokenRefresh
        ? accountApi.taskLogs(TASK_LIMIT, 0, 'keepalive', undefined,
                              Number(renewalDays), realm, platform)
        : Promise.resolve(EMPTY_TASK_PAGE),
  }, [platform, realm, supportsCheckin, supportsTokenRefresh],
     [checkinDays, renewalDays]);

  /**
   * 「自动任务与积分记录」单独一个 hook。
   *
   * 复用上面那一组的话，改签到 / 续期的时间范围会把这条也重取一次；反过来，
   * 切任务类型更频繁，会连签到记录一起重取。两块记录互不相干，拆开更稳。
   */
  const auto = useAsyncAll({
    auto: () =>
      hasAnyFeature
        ? accountApi.taskLogs(TASK_LIMIT, 0,
                              autoKind === 'all' ? undefined : autoKind,
                              undefined, Number(autoDays), realm, platform)
        : Promise.resolve(EMPTY_TASK_PAGE),
  }, [platform, realm, hasAnyFeature], [autoDays, autoKind]);

  // 两块记录都会随任务执行而变化，停留期间心跳刷新，避免一直看旧记录。
  useHeartbeat(data.reload, 30000);
  useHeartbeat(auto.reload, 30000);

  const checkinLogs = data.values.checkin?.items ?? EMPTY_CHECKIN_LOGS;
  const checkinTotal = data.values.checkin?.total ?? 0;
  const checkinFailed = 'checkin' in data.errors;

  const renewalLogs = data.values.renewal?.logs ?? EMPTY_TASK_LOGS;
  const renewalTotal = data.values.renewal?.total ?? 0;
  const renewalKindLabels = data.values.renewal?.kinds ?? EMPTY_KINDS;
  const renewalFailed = 'renewal' in data.errors;

  const autoLogs = auto.values.auto?.logs ?? EMPTY_TASK_LOGS;
  const autoTotal = auto.values.auto?.total ?? 0;
  const autoStats: TaskLogResponse['stats'] | null =
    auto.values.auto?.stats ?? null;
  const autoKindLabels = auto.values.auto?.kinds ?? EMPTY_KINDS;
  const autoFailed = 'auto' in auto.errors;

  /**
   * 筛选栏只列出**这个平台实际出现过**的类型。
   *
   * WorkBuddy 任务页会把全部已知类型都列出来（含 0），因为那些类型都会在
   * 同一套上游任务里出现；平台页只有签到 / 保活等少数几类，把「猫猫旅行」
   * 「活跃上报」也铺出来只会让人误以为这里有这些任务。
   */
  const autoKindEntries = Object.entries(autoKindLabels).filter(
    ([id]) => (autoStats?.by_kind?.[id]?.count ?? 0) > 0,
  );

  /**
   * 概览数字跟着筛选走（与 WorkBuddy 任务页同一口径）。
   * 只有 kind 筛选会改变列表；时间范围已经由服务端算进 stats。
   */
  const activeAutoKind =
    autoKind !== 'all' ? autoStats?.by_kind?.[autoKind] : undefined;
  const autoShownCount =
    autoKind === 'all' ? (autoStats?.total ?? 0) : (activeAutoKind?.count ?? 0);
  /**
   * 「积分」只统计真正的收益。
   *
   * 平台续期行用 `credits=1` 当成功标记（见 renew._record），不是积分收入；
   * 把它加进「累计积分」会让每续期一次都凭空多 1 分。签到行带的是适配器
   * 算出的**实际到账差额**，任务行的 credits 也才是真实收益。
   */
  const autoShownCredits =
    autoKind === 'all'
      ? Object.entries(autoStats?.by_kind ?? {}).reduce(
          (sum, [kind, slot]) => kind === 'keepalive' ? sum : sum + slot.credits,
          0,
        )
      : autoKind === 'keepalive' ? 0 : (activeAutoKind?.credits ?? 0);
  /** 区间内是否有任何记录——决定筛选栏是否渲染（不能按筛选结果判断） */
  const hasAnyAuto = (autoStats?.total ?? 0) > 0;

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
      // 续期会同时写进「令牌续期记录」和「自动任务与积分记录」，两块都要刷新。
      await Promise.all([data.reload(), auto.reload()]);
      onAccountsChanged?.();
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setRefreshing(false);
    }
  }, [auto, data, isAdmin, onAccountsChanged, platform, refreshing, t]);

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

  /**
   * 手机端的分段。按实际能力位生成，而不是固定「签到 / 续期」两段：
   * 只有签到能力的平台不该看到一个点不进去的空「续期」；而自动任务记录
   * 是本次补齐的主内容，任何有任务能力的平台都要能切到它。
   */
  type MobileTab = 'checkin' | 'renewal' | 'auto';
  const mobileSections: {id: MobileTab; label: string}[] = [];
  if (supportsCheckin) {
    mobileSections.push({id: 'checkin', label: t('platforms.checkinHistoryTitle')});
  }
  if (supportsTokenRefresh) {
    mobileSections.push({id: 'renewal', label: t('platforms.tasks.renewalTitle')});
  }
  if (hasAnyFeature) {
    mobileSections.push({id: 'auto', label: t('platforms.tasks.autoLogTab')});
  }
  const multiMobile = mobileSections.length > 1;
  const activeMobile =
    mobileSections.some(({id}) => id === mobileTab)
      ? mobileTab
      : (mobileSections[0]?.id ?? 'auto');

  const checkinCard = supportsCheckin ? (
    <section
      className={
        'flex h-[360px] flex-col overflow-hidden rounded-[20px] bg-muted md:h-[470px] '
        + (multiMobile && activeMobile !== 'checkin' ? 'hidden ' : '')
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
        + (multiMobile && activeMobile !== 'renewal' ? 'hidden ' : '')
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
          {renewalTotal > 0 && (
            <Badge variant="secondary" className="rounded-md px-1.5 text-[10px] tabular-nums">
              {renewalTotal}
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
            {renewalFailed && (
              <div className="px-3.5 pt-3">
                <LoadError message={t('tasks.taskLogLoadFailed')} onRetry={data.reload} />
              </div>
            )}
            {renewalLogs.length ? (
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
                  {renewalLogs.map((log) => (
                    <TableRow key={log.id} className="border-b border-border/40">
                      <TableCell className="pl-3.5 text-xs tabular-nums text-muted-foreground">
                        {fmtDateTimeMarked(log.ts)}
                      </TableCell>
                      <TableCell className="max-w-[150px] truncate text-xs"
                                 title={accountLabel(log.uid)}>
                        {accountLabel(log.uid)}
                      </TableCell>
                      <TableCell className="text-xs">
                        {kindLabel(log.kind, renewalKindLabels[log.kind])}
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
            ) : renewalFailed ? null : (
              <div className="px-3.5 py-10 text-center text-xs leading-5 text-muted-foreground">
                {t('platforms.tasks.renewalEmpty')}
                <br />
                {t('platforms.tasks.renewalEmptyHint')}
              </div>
            )}
          </>
        )}
      </div>

      <ListFooter total={renewalTotal} shown={renewalLogs.length}
                  totalUnknown={renewalFailed && !renewalLogs.length} />
    </section>
  ) : null;

  const autoCard = hasAnyFeature ? (
    <section
      className={
        'flex h-[calc(100dvh-200px)] min-h-[320px] flex-col overflow-hidden '
        + 'rounded-[20px] bg-muted '
        + (multiMobile && activeMobile !== 'auto' ? 'hidden ' : '')
        + 'md:h-[560px] md:flex'
      }
    >
      <div className="flex shrink-0 flex-wrap items-center justify-between gap-2 px-3.5 py-3">
        <div className="flex min-w-0 items-center gap-2 text-xs font-medium">
          <Coins className="h-3.5 w-3.5 shrink-0" />
          <span className="shrink-0">{t('tasks.taskLogTitle')}</span>
          <span className="hidden truncate text-[11px] font-normal text-muted-foreground sm:inline">
            {t('platforms.tasks.autoLogSubtitle')} · {label}
          </span>
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          <Select value={autoDays} onValueChange={setAutoDays}>
            <SelectTrigger className="h-7 w-[116px] rounded-full text-[11px]"
                           aria-label={t('tasks.taskLogTitle')}>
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
          {autoShownCount > 0 && (
            <Badge variant="secondary"
                   className="hidden shrink-0 rounded-full tabular-nums sm:inline-flex">
              {t('tasks.shownCount', {n: fmtNumber(autoShownCount)})}
              {autoShownCredits > 0 && (
                <span className="ml-1 text-emerald-600 dark:text-emerald-400">
                  {t('tasks.creditsTotal', {n: fmtNumber(autoShownCredits)})}
                </span>
              )}
            </Badge>
          )}
          {isAdmin && hasAnyAuto && (
            <ConfirmDialog
              title={t('platforms.tasks.clearAutoTitle')}
              description={t('platforms.tasks.clearAutoDesc')}
              confirmText={t('common.clear')}
              destructive
              onConfirm={async () => {
                // 空串是 WorkBuddy 的有效作用域，平台页必须显式带平台名，
                // 否则会把其它平台的记录一起删掉。
                await accountApi.clearTaskLogs(platform);
                notify.ok(t('logs.cleared'));
                await Promise.all([data.reload(), auto.reload()]);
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

      {/* 筛选栏的渲染条件是「区间内有任何记录」而不是「当前筛选有记录」：
          否则点到一个空类型后筛选栏会连同列表一起消失，用户切不回「全部」。 */}
      {hasAnyAuto && (
        <div className="flex shrink-0 flex-wrap items-center gap-1.5 px-3.5 pb-3">
          <Filter className="h-3 w-3 text-muted-foreground" />
          {[
            {id: 'all', label: t('common.all')},
            ...autoKindEntries.map(([id, text]) => ({id, label: kindLabel(id, text)})),
          ].map((item) => {
            const active = autoKind === item.id;
            const n =
              item.id === 'all'
                ? autoStats?.total
                : autoStats?.by_kind?.[item.id]?.count;
            const isEmpty = item.id !== 'all' && !n;
            return (
              <button
                key={item.id}
                type="button"
                onClick={() => setAutoKind(item.id)}
                title={isEmpty ? t('tasks.filterEmptyTitle', {label: item.label}) : undefined}
                className={
                  'rounded-full px-2.5 py-1 text-[11px] transition-colors '
                  + (active
                    ? 'bg-foreground text-background'
                    : isEmpty
                      ? 'bg-background/40 text-muted-foreground/50 hover:text-muted-foreground'
                      : 'bg-background/60 text-muted-foreground hover:text-foreground')
                }
              >
                {item.label}
                {n !== undefined && <span className="ml-1 tabular-nums">{n}</span>}
              </button>
            );
          })}
        </div>
      )}

      {/* 没取到 ≠ 没有记录：先挂常驻提示，而不是落进断言「这里没有记录」的空态。 */}
      {autoFailed && (
        <div className="px-3.5 pb-3">
          <LoadError message={t('tasks.taskLogLoadFailed')} onRetry={auto.reload} />
        </div>
      )}

      {autoLogs.length ? (
        <div className="scroll-slim min-h-0 flex-1 overflow-auto pb-4">
          {/* 手机端：卡片式；桌面：表格（与 WorkBuddy 任务页同一结构） */}
          <div className="space-y-1.5 px-3.5 md:hidden">
            {autoLogs.map((log) => (
              <div key={log.id} className="rounded-xl bg-background/60 px-3 py-2">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-xs font-medium">
                    {kindLabel(log.kind, autoKindLabels[log.kind])}
                  </span>
                  <span className="text-xs font-semibold tabular-nums">
                    {log.kind !== 'keepalive' && log.credits > 0 ? (
                      <span className="text-emerald-600 dark:text-emerald-400">
                        +{log.credits}
                      </span>
                    ) : (
                      <span className="text-muted-foreground">—</span>
                    )}
                  </span>
                </div>
                <div
                  className={'mt-1 break-words text-[11px] leading-4 '
                    + (LEVEL_TONE[log.level] || 'text-muted-foreground')}
                  title={log.message}
                >
                  {taskLogResultText(log)}
                </div>
                <div className="mt-1 flex items-center justify-between gap-2 text-[11px] text-muted-foreground">
                  <span className="truncate" title={log.uid}>
                    {accountLabel(log.uid)}
                  </span>
                  <span className="shrink-0 tabular-nums">{fmtDateTimeMarked(log.ts)}</span>
                </div>
              </div>
            ))}
          </div>

          <div className="hidden md:block">
            <Table>
              <TableHeader>
                <TableRow className="border-b border-border/60 hover:bg-transparent">
                  <TableHead className="pl-3.5 text-[11px] text-muted-foreground">
                    {t('logs.colTime')}
                  </TableHead>
                  <TableHead className="text-[11px] text-muted-foreground">
                    {t('tasks.colKind')}
                  </TableHead>
                  <TableHead className="text-[11px] text-muted-foreground">
                    {t('tasks.colAccount')}
                  </TableHead>
                  <TableHead className="text-[11px] text-muted-foreground">
                    {t('tasks.colResult')}
                  </TableHead>
                  <TableHead className="pr-3.5 text-right text-[11px] text-muted-foreground">
                    {t('tasks.colCredits')}
                  </TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {autoLogs.map((log) => (
                  <TableRow key={log.id} className="border-b border-border/40">
                    <TableCell className="pl-3.5 text-xs tabular-nums text-muted-foreground">
                      {fmtDateTimeMarked(log.ts)}
                    </TableCell>
                    <TableCell className="text-xs">
                      {kindLabel(log.kind, autoKindLabels[log.kind])}
                    </TableCell>
                    <TableCell className="max-w-[180px] truncate text-xs"
                               title={log.uid}>
                      {accountLabel(log.uid)}
                    </TableCell>
                    <TableCell
                      className={'max-w-[520px] truncate text-xs '
                        + (LEVEL_TONE[log.level] || '')}
                      title={log.message}
                    >
                      {taskLogResultText(log)}
                    </TableCell>
                    <TableCell className="pr-3.5 text-right text-xs font-medium tabular-nums">
                      {log.kind !== 'keepalive' && log.credits > 0 ? (
                        <span className="text-emerald-600 dark:text-emerald-400">
                          +{log.credits}
                        </span>
                      ) : (
                        <span className="text-muted-foreground">—</span>
                      )}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        </div>
      ) : autoFailed ? null : hasAnyAuto ? (
        <div className="px-3.5 py-10 text-center text-xs leading-5 text-muted-foreground">
          <Filter className="mx-auto mb-2 h-4 w-4" />
          {t('tasks.filterNoRecords', {
            label: kindLabel(autoKind, autoKindLabels[autoKind]),
          })}
          <br />
          {t('tasks.filterHint')}
        </div>
      ) : (
        <div className="px-3.5 py-10 text-center text-xs leading-5 text-muted-foreground">
          <Coins className="mx-auto mb-2 h-4 w-4" />
          {t('platforms.tasks.autoLogEmpty')}
          <br />
          {t('platforms.tasks.autoLogEmptyHint')}
        </div>
      )}

      <ListFooter
        total={autoKind === 'all'
          ? (autoStats?.total ?? autoTotal)
          : (activeAutoKind?.count ?? autoTotal)}
        shown={autoLogs.length}
        totalUnknown={autoFailed && !autoLogs.length}
      />
    </section>
  ) : null;

  return (
    <div className="flex flex-col gap-4">
      {supportsTasks && (
        <PlatformTasksPanel platform={platform} label={label} accounts={accounts} />
      )}

      {isAdmin && supportsTokenRefresh && (
        <RefreshPlanCard
          tokenOnly
          onRan={() => void Promise.all([data.reload(), auto.reload()])}
        />
      )}

      {multiMobile && (
        <div className="flex gap-1 rounded-full bg-muted p-1 md:hidden">
          {mobileSections.map(({id, label: text}) => (
            <button
              key={id}
              type="button"
              onClick={() => setMobileTab(id)}
              className={
                'flex-1 rounded-full px-3 py-1.5 text-xs transition-colors '
                + (activeMobile === id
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

      {autoCard}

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
