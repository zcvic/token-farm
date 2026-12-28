'use client';

import {useCallback, useEffect, useMemo, useState} from 'react';
import {
  ArrowUpRight,
  CalendarCheck,
  Check,
  CircleAlert,
  Coins,
  Copy,
  Dices,
  Gift,
  ListChecks,
  Loader2,
  RefreshCw,
  Ticket,
  Trophy,
  UserPlus,
  X,
} from 'lucide-react';

import {Badge} from '@/components/ui/badge';
import {Button} from '@/components/ui/button';
import {Input} from '@/components/ui/input';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {SkeletonBar} from '@/components/common/states/SkeletonBar';
import {errText, platformApi} from '@/lib/api';
import {useAuth} from '@/lib/auth-context';
import {useT} from '@/lib/i18n/provider';
import {copyText, fmtDateTime} from '@/lib/format';
import {notify} from '@/lib/toast';
import {cn} from '@/lib/utils';
import type {
  PlatformAccount,
  PlatformActiveReward,
  PlatformInviteCode,
  PlatformTaskItem,
  PlatformTaskResult,
  PlatformTaskStatus,
} from '@/lib/types';

/**
 * 平台「任务」页（Loomy：签到 / 绑定邀请码 / 兑换兑换码；
 * DuMate：签到 / 成长任务 / 抽奖 / 邀请码；
 * 灵犀：签到 / 任务中心 / 邀请码 / 兑换权益）。
 *
 * 为什么单独一页而不是塞进账号表格：这些事都是**按账号、低频、带输入**
 * 的动作（邀请码是一次性的，绑错无法解绑），和「看账号状态」不是一个
 * 心智模型；塞进表格只会让每行多出三个按钮和两个输入框。
 *
 * 账号选择放在这里而不是从外部传入：任务页要按账号切换，账号页的分页 /
 * 搜索 / 状态筛选对它没有意义，传进来反而要处理「当前页没有这个账号」。
 */
export function PlatformTasksPanel({
  platform,
  label,
  accounts,
}: {
  platform: string;
  label: string;
  accounts: PlatformAccount[];
}) {
  const t = useT();
  const {isAdmin} = useAuth();
  /** DuMate 的任务体系与 Loomy 完全不同（成长任务 / 抽奖 / 邀请），分段渲染。 */
  const isDumate = platform === 'dumate';
  /** 灵犀同样是「签到 + 任务 + 邀请」结构，但没有抽奖，另有兑换码。 */
  const isLingxi = platform === 'lingxi';
  /**
   * AutoClaw 只有「签到卡 + 邀请码绑定 + 兑换码」三块，**没有**成长任务。
   * 它的「我的邀请码」也读不到：上游只给一条带本人凭证的「打开我的邀请页」
   * 入口，所以邀请分段单独画。
   */
  const isAutoclaw = platform === 'autoclaw';
  /** MoBook：成长任务 + 活跃奖励兑换 + 补签（补登卡）。 */
  const isMobook = platform === 'mobook';
  const structured = isDumate || isLingxi || isAutoclaw || isMobook;

  /** 有凭据的账号才能跑任务；冻结账号也允许（用户可能就是想签完再解冻）。 */
  const candidates = useMemo(
    () => accounts.filter((a) => a.has_token),
    [accounts],
  );

  const [uid, setUid] = useState('');
  // 账号列表变化（新增 / 删除 / 切平台）后，选中的号可能已经不在了。
  useEffect(() => {
    if (candidates.some((a) => a.uid === uid)) return;
    setUid(candidates[0]?.uid ?? '');
  }, [candidates, uid]);

  const [status, setStatus] = useState<PlatformTaskStatus | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  /** 正在执行的动作名（checkin / bind_invite / redeem），空 = 空闲。 */
  const [busy, setBusy] = useState('');
  const [invite, setInvite] = useState('');
  const [redeem, setRedeem] = useState('');
  const [makeupDate, setMakeupDate] = useState('');
  const [copied, setCopied] = useState('');
  /** DuMate 抽奖：最近一次结果 + 实物奖收货信息。 */
  const [drawResult, setDrawResult] = useState<PlatformTaskResult | null>(null);
  const [contact, setContact] = useState('');
  /** DuMate 一键完成的逐项结果：toast 会消失，面板里留一份可回看。 */
  const [lastRun, setLastRun] = useState<PlatformTaskResult | null>(null);

  const load = useCallback(async (target: string) => {
    if (!target) {
      setStatus(null);
      setError('');
      return;
    }
    setLoading(true);
    setError('');
    try {
      const {task} = await platformApi.taskStatus(platform, target);
      setStatus(task);
    } catch (e) {
      // 状态取不到不是致命错误：下面仍可以显式签到 / 绑定，只是看不到现状。
      setStatus(null);
      setError(errText(e));
    } finally {
      setLoading(false);
    }
  }, [platform]);

  useEffect(() => {
    setInvite('');
    setRedeem('');
    setMakeupDate('');
    setDrawResult(null);
    setContact('');
    setLastRun(null);
    void load(uid);
  }, [uid, load]);

  const activation = status?.activation;
  const activated = activation?.activated === true;

  async function runAction(
    action:
      | 'checkin'
      | 'bind_invite'
      | 'redeem'
      | 'complete_task'
      | 'draw'
      | 'claim_prize'
      | 'redeem_reward'
      | 'makeup',
    body?: {
      invite_code?: string;
      code?: string;
      task_id?: string;
      draw_record_id?: string;
      contact?: string;
      reward_id?: number | string;
      stat_id?: number | string;
      date?: string;
      makeup_time?: string;
    },
    /** 按钮粒度：同一动作可能按任务逐条触发，用 `key` 区分转圈的是哪一个。 */
    key?: string,
  ) {
    if (!uid || busy) return;
    setBusy(key || action);
    const pending = notify.info(t('common.loading'));
    try {
      const {task} = await platformApi.runTask(platform, uid, action, body);
      notify.dismiss(pending);
      if (action === 'bind_invite') {
        notify.ok(t('platforms.tasks.bindDone'), task.desc || undefined);
        setInvite('');
      } else if (action === 'redeem') {
        notify.ok(t('platforms.tasks.redeemDone'), task.desc || undefined);
        setRedeem('');
      } else if (action === 'complete_task') {
        // Loomy 是「按任务逐条领取」：返回 `task_id`，没有批量统计字段。
        if (task.task_id) {
          const label = t(`platforms.tasks.onboardingTask_${task.task_id}`);
          if (task.already_completed) {
            notify.info(t('platforms.tasks.onboardingAlready'));
          } else {
            notify.ok(
              t('platforms.tasks.onboardingClaimed', {task: label}),
              task.desc || undefined,
            );
          }
        } else {
          // `new_count` 只算本次真正点亮的；`done_count` 还包含「此前已完成」
          // 和 410121（次数已发放），拿它报「完成 N 项」会把旧账算进这一轮。
          const done = task.new_count ?? task.done_count ?? 0;
          const failed = task.fail_count ?? 0;
          const skipped = task.skipped_count ?? 0;
          setLastRun(task);
          if (failed > 0) {
            notify.warn(
              t('platforms.tasks.growthResult', {done, failed}),
              task.results?.find((r) => !r.ok && !r.skipped)?.error
                || task.message
                || undefined,
            );
          } else if (done === 0 && skipped > 0) {
            notify.info(t('platforms.tasks.growthNoAuto'), task.message || undefined);
          } else {
            notify.ok(
              t('platforms.tasks.growthResult', {done, failed: 0}),
              skipped > 0
                ? t('platforms.tasks.growthSkippedCount', {n: skipped})
                : task.message || undefined,
            );
          }
        }
      } else if (action === 'draw') {
        setDrawResult(task);
        if (typeof task.remaining_draws === 'number') {
          // 抽完立刻把剩余次数用返回值更新，不等下一次整页刷新。
          setStatus((prev) => (prev
            ? {...prev, draw: {...(prev.draw || {}), remaining_draws: task.remaining_draws}}
            : prev));
        }
        if (task.prize_name) {
          notify.ok(
            t('platforms.tasks.drawPrize', {name: task.prize_name}),
          );
        } else {
          notify.info(t('platforms.tasks.drawNoPrize'));
        }
      } else if (action === 'claim_prize') {
        notify.ok(t('platforms.tasks.drawClaimDone'));
        setDrawResult(null);
        setContact('');
      } else if (action === 'redeem_reward') {
        notify.ok(t('platforms.tasks.redeemRewardDone'), task.desc || undefined);
      } else if (action === 'makeup') {
        if (task.ok === false) {
          notify.warn(t('platforms.tasks.makeupFail'), task.desc || undefined);
        } else {
          notify.ok(t('platforms.tasks.makeupDone'), task.desc || undefined);
          setMakeupDate('');
        }
      } else {
        // 「本次到账」优先（DuMate 重复点击时为 0，不会把上次的奖励再说一遍）；
        // Loomy 没有该字段，退回 earned_credit。
        const earned =
          task.checkin?.earned_this_run ?? task.checkin?.earned_credit ?? 0;
        if (task.checkin?.already) {
          notify.info(
            t('platforms.tasks.checkinAlready'),
            earned > 0 ? t('platforms.checkinEarned', {n: earned}) : undefined,
          );
        } else {
          notify.ok(
            t('platforms.tasks.checkinDone'),
            earned > 0
              ? t('platforms.checkinEarned', {n: earned})
              : task.checkin?.message || undefined,
          );
        }
      }
      // DuMate / 灵犀的写接口只回动作结果（不含整页快照），统一重读一次；
      // Loomy / AutoClaw 的签到 / 绑定 / 兑换返回里带着最新状态，直接合并省
      // 一次往返；Loomy 的 complete_task 是例外，下面单独重读。
      if (structured && !isAutoclaw) {
        // 完成任务的返回里已经带了刷新后的任务列表：先落屏，再后台重读
        // 抽奖/邀请（完成任务会奖励抽奖次数，那一半不在这个响应里）。
        if (action === 'complete_task') {
          setStatus((prev) => ({
            ...(prev || {uid, realm: 'cn', synced_at: task.synced_at ?? 0}),
            uid,
            tasks: task.tasks ?? prev?.tasks,
            task_groups: task.task_groups ?? prev?.task_groups,
            synced_at: task.synced_at ?? prev?.synced_at ?? 0,
          } as PlatformTaskStatus));
        }
        void load(uid);
      } else if (task.uid) {
        setStatus((prev) => ({...(prev || {uid}), ...task} as PlatformTaskStatus));
        // Loomy 领取新手任务只回动作结果（不含刷新后的任务清单），重读一次
        // 让面板显示真实状态；其余动作（签到 / 绑定 / 兑换）返回里已带最新快照。
        if (action === 'complete_task') void load(uid);
      } else {
        void load(uid);
      }
    } catch (e) {
      notify.dismiss(pending);
      notify.err(errText(e));
      // 绑定失败（已绑 / 邀请码无效）时刷新一次，让界面回到真实状态。
      void load(uid);
    } finally {
      setBusy('');
    }
  }

  async function copyCode(code: string) {
    if (!code) return;
    const ok = await copyText(code);
    if (ok) {
      setCopied(code);
      window.setTimeout(() => setCopied((v) => (v === code ? '' : v)), 1500);
      notify.ok(t('platforms.tasks.copied'));
    } else {
      notify.warn(t('platforms.tasks.copyFailed'));
    }
  }

  if (!candidates.length) {
    return (
      <section className="rounded-[20px] bg-muted p-8 text-center">
        <Gift className="mx-auto h-6 w-6 text-muted-foreground" />
        <p className="mt-2 text-xs font-medium">{t('platforms.tasks.noAccounts')}</p>
        <p className="mt-1 text-[11px] text-muted-foreground">
          {t('platforms.tasks.noAccountsDesc')}
        </p>
      </section>
    );
  }

  const checkin = status?.checkin;
  const codes: PlatformInviteCode[] = status?.invite_codes ?? [];
  const onboarding = status?.onboarding ?? null;
  // ── DuMate 任务面板的数据切片 ──────────────────────────
  const allTasks: PlatformTaskItem[] = status?.tasks ?? [];
  // 上游正常会给分组；万一只回了扁平任务，也别把整段显示成"暂无任务"。
  const taskGroups = (status?.task_groups ?? []).filter(
    (group) => (group.tasks?.length ?? 0) > 0,
  );
  if (!taskGroups.length && allTasks.length) {
    taskGroups.push({group_code: '', group_name: '', tasks: allTasks});
  }
  const taskTotal = allTasks.length;
  const taskDone = allTasks.filter((item) => item.done).length;
  const autoPendingCount = allTasks.filter(
    (item) => item.auto && !item.done,
  ).length;
  const autoPending = autoPendingCount > 0;
  const inviteInfo = status?.invite;
  /** AutoClaw：上游只给「打开我的邀请页」入口，没有可读的「我的邀请码」。 */
  const inviteEntry = status?.invite_entry;
  const draw = status?.draw;
  const activeRewards: PlatformActiveReward[] =
    status?.active_rewards ?? status?.active?.rewards ?? [];
  const activeStat = status?.active_stat ?? status?.active?.stat ?? null;
  const activeDays = activeStat?.active_days ?? status?.active?.active_days;
  const makeupCards = status?.makeup_cards ?? status?.active?.makeup_cards
    ?? activeStat?.makeup_cards ?? activeStat?.makeup_card_counts;
  const activeStatId = activeStat?.stat_id ?? activeStat?.id ?? null;
  const makeupOptions = status?.makeup_options ?? [];
  const dialoguedDays = status?.dialogued_days ?? [];
  const noMakeupCard = typeof makeupCards === 'number' && makeupCards <= 0;
  const endpointErrors = status?.errors ?? [];

  return (
    <div className="flex flex-col gap-4">
      {/* 账号选择 + 刷新 */}
      <section className="flex flex-wrap items-center justify-between gap-2 rounded-[20px] bg-muted px-3.5 py-3">
        <div className="flex min-w-0 items-center gap-2">
          <Gift className="h-4 w-4 shrink-0 text-muted-foreground" />
          <h2 className="shrink-0 text-xs font-medium">
            {t('platforms.tasks.title')}
          </h2>
          <span className="truncate text-[11px] text-muted-foreground">· {label}</span>
        </div>
        <div className="flex items-center gap-1.5">
          <Select value={uid} onValueChange={setUid}>
            <SelectTrigger
              className="h-8 w-[190px] rounded-full text-[11px]"
              aria-label={t('platforms.tasks.selectAccount')}
            >
              <SelectValue placeholder={t('platforms.tasks.selectAccount')} />
            </SelectTrigger>
            <SelectContent>
              {candidates.map((a) => (
                <SelectItem key={a.uid} value={a.uid} className="text-xs">
                  {a.nickname || a.uid}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          <Button
            variant="ghost"
            size="sm"
            className="h-8 rounded-full px-2 text-[11px]"
            title={t('common.refresh')}
            disabled={loading}
            onClick={() => void load(uid)}
          >
            {loading
              ? <Loader2 className="h-3.5 w-3.5 animate-spin" />
              : <RefreshCw className="h-3.5 w-3.5" />}
          </Button>
        </div>
      </section>

      {loading && !status ? (
        <section className="space-y-2 rounded-[20px] bg-muted px-3.5 py-4">
          <SkeletonBar className="h-4 w-40" />
          <SkeletonBar className="h-4 w-64" />
          <SkeletonBar className="h-4 w-52" />
        </section>
      ) : null}

      {error ? (
        <section className="flex items-start gap-2 rounded-[20px] bg-amber-500/10 px-3.5 py-3 text-[11px] leading-5 text-amber-700 ring-1 ring-amber-500/20 dark:text-amber-400">
          <CircleAlert className="mt-0.5 h-3.5 w-3.5 shrink-0" />
          <span className="break-all">{error}</span>
        </section>
      ) : null}

      {endpointErrors.length ? (
        <section className="space-y-1 rounded-[20px] bg-amber-500/10 px-3.5 py-2.5 text-[10px] leading-4 text-amber-700 ring-1 ring-amber-500/20 dark:text-amber-400">
          {endpointErrors.map((item) => (
            <p key={`${item.endpoint}-${item.code || item.message}`} className="break-all">
              {item.endpoint}: {item.message}
            </p>
          ))}
        </section>
      ) : null}

      {!structured ? (
        <>
      {/* ── 邀请码绑定 ─────────────────────────────────── */}
      <section className="overflow-hidden rounded-[20px] bg-muted">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/60 px-3.5 py-3">
          <div className="flex items-center gap-2 text-[11px] text-muted-foreground">
            <UserPlus className="h-3.5 w-3.5" />
            <h3 className="text-xs font-medium text-foreground">
              {t('platforms.tasks.activationTitle')}
            </h3>
            {activation && !activation.error && (
              <Badge
                variant="secondary"
                className={cn(
                  'rounded-md px-1.5 text-[10px]',
                  activated
                    ? 'text-emerald-700 dark:text-emerald-400'
                    : 'text-muted-foreground',
                )}
              >
                {activated
                  ? t('platforms.tasks.activationBound')
                  : t('platforms.tasks.activationUnbound')}
              </Badge>
            )}
          </div>
          {activated && activation?.applied_invitation_code ? (
            <span className="font-mono text-[11px] text-muted-foreground">
              {t('platforms.tasks.activationCode')}：
              {activation.applied_invitation_code}
            </span>
          ) : null}
        </div>
        <div className="space-y-2 px-3.5 py-3">
          <form
            className="flex flex-wrap items-center gap-1.5"
            onSubmit={(e) => {
              e.preventDefault();
              if (!isAdmin || activated) return;
              void runAction('bind_invite', {invite_code: invite.trim()});
            }}
          >
            <Input
              value={invite}
              onChange={(e) => setInvite(e.target.value)}
              placeholder={t('platforms.tasks.invitePlaceholder')}
              className="h-8 min-w-[180px] flex-1 rounded-xl text-xs"
              disabled={!isAdmin || activated || busy !== ''}
              autoComplete="off"
              spellCheck={false}
            />
            <Button
              type="submit"
              size="sm"
              className="h-8 shrink-0 rounded-full px-3 text-[11px]"
              disabled={!isAdmin || activated || busy !== '' || !invite.trim()}
            >
              {busy === 'bind_invite' ? <Loader2 className="animate-spin" /> : null}
              {activated ? t('platforms.tasks.activationBound') : t('platforms.tasks.bind')}
            </Button>
          </form>
          <p className="text-[11px] leading-5 text-muted-foreground">
            {activated
              ? t('platforms.tasks.activationBoundHint')
              : isAdmin
                ? t('platforms.tasks.activationHint')
                : t('platforms.tasks.adminOnly')}
          </p>
        </div>
      </section>

      {/* ── 签到 ───────────────────────────────────────── */}
      <section className="overflow-hidden rounded-[20px] bg-muted">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/60 px-3.5 py-3">
          <div className="flex items-center gap-2 text-[11px] text-muted-foreground">
            <CalendarCheck className="h-3.5 w-3.5" />
            <h3 className="text-xs font-medium text-foreground">
              {t('platforms.tasks.checkinTitle')}
            </h3>
            {status?.synced_at ? (
              <span className="text-[10px]">
                {t('platforms.tasks.syncedAt', {
                  when: fmtDateTime(status.synced_at * 1000),
                })}
              </span>
            ) : (
              <span className="text-[10px]">{t('platforms.tasks.neverSynced')}</span>
            )}
          </div>
          <Button
            size="sm"
            variant="outline"
            className="h-8 rounded-full px-3 text-[11px]"
            disabled={!isAdmin || busy !== ''}
            title={isAdmin ? t('platforms.tasks.checkinDesc') : t('platforms.tasks.adminOnly')}
            onClick={() => void runAction('checkin')}
          >
            {busy === 'checkin'
              ? <Loader2 className="animate-spin" />
              : <CalendarCheck />}
            {t('platforms.tasks.checkinRun')}
          </Button>
        </div>
        <div className="px-3.5 py-3">
          {checkin ? (
            <div className="grid grid-cols-2 gap-x-3 gap-y-1 text-[11px] sm:grid-cols-4">
              <Metric label={t('platforms.tasks.balance')} value={checkin.balance} />
              <Metric label={t('platforms.tasks.permanent')} value={checkin.permanent} />
              <Metric
                label={t('platforms.tasks.daily')}
                value={
                  checkin.daily == null
                    ? null
                    : `${checkin.daily}${checkin.daily_quota == null ? '' : ` / ${checkin.daily_quota}`}`
                }
              />
              <Metric
                label={t('platforms.tasks.lastResult')}
                value={
                  checkin.already
                    ? t('platforms.tasks.checkinAlready')
                    : checkin.message || (checkin.ok
                      ? t('platforms.tasks.checkinDone')
                      : t('platforms.checkinFailed'))
                }
              />
            </div>
          ) : (
            <p className="text-[11px] text-muted-foreground">
              {t('platforms.tasks.checkinDesc')}
            </p>
          )}
        </div>
      </section>

      {/* ── 我的邀请码 ─────────────────────────────────── */}
      <section className="overflow-hidden rounded-[20px] bg-muted">
        <div className="flex items-center gap-2 border-b border-border/60 px-3.5 py-3 text-[11px] text-muted-foreground">
          <Ticket className="h-3.5 w-3.5" />
          <h3 className="text-xs font-medium text-foreground">
            {t('platforms.tasks.codesTitle')}
          </h3>
          {codes.length > 0 && (
            <Badge variant="secondary" className="rounded-md px-1.5 text-[10px] tabular-nums">
              {codes.length}
            </Badge>
          )}
        </div>
        {status?.invite_error ? (
          <div className="px-3.5 py-6 text-center text-[11px] text-muted-foreground">
            {status.invite_error.error || t('platforms.tasks.codesEmpty')}
          </div>
        ) : codes.length ? (
          <div className="divide-y divide-border/40">
            {codes.map((item, i) => {
              const code = String(item.inviteCode || '');
              const used = item.usedCount;
              const max = item.maxUses;
              return (
                <div
                  key={`${code}-${i}`}
                  className="flex flex-wrap items-center justify-between gap-2 px-3.5 py-2"
                >
                  <div className="flex min-w-0 items-center gap-2">
                    <span className="font-mono text-xs font-medium">{code || '—'}</span>
                    <Button
                      variant="ghost"
                      size="sm"
                      className="h-6 rounded-full px-1.5 text-[10px]"
                      disabled={!code}
                      title={t('platforms.tasks.copyCode')}
                      onClick={() => void copyCode(code)}
                    >
                      {copied === code
                        ? <Check className="h-3 w-3 text-emerald-600" />
                        : <Copy className="h-3 w-3" />}
                    </Button>
                  </div>
                  <div className="flex shrink-0 items-center gap-2 text-[11px] text-muted-foreground">
                    {typeof used === 'number' || typeof max === 'number' ? (
                      <span className="tabular-nums">
                        {t('platforms.tasks.codeUsed', {
                          used: used ?? 0,
                          max: max ?? 0,
                        })}
                      </span>
                    ) : null}
                    {item.status ? (
                      <Badge
                        variant="secondary"
                        className={cn(
                          'rounded-md text-[10px]',
                          item.status === 'active'
                            ? 'text-emerald-700 dark:text-emerald-400'
                            : 'text-muted-foreground',
                        )}
                      >
                        {item.status === 'active'
                          ? t('platforms.tasks.codeStatusActive')
                          : item.status}
                      </Badge>
                    ) : null}
                  </div>
                </div>
              );
            })}
          </div>
        ) : (
          <div className="px-3.5 py-6 text-center text-[11px] text-muted-foreground">
            {t('platforms.tasks.codesEmpty')}
          </div>
        )}
      </section>

      {/* ── 兑换码 ─────────────────────────────────────── */}
      <section className="overflow-hidden rounded-[20px] bg-muted">
        <div className="flex items-center gap-2 border-b border-border/60 px-3.5 py-3 text-[11px] text-muted-foreground">
          <Coins className="h-3.5 w-3.5" />
          <h3 className="text-xs font-medium text-foreground">
            {t('platforms.tasks.redeemTitle')}
          </h3>
        </div>
        <div className="space-y-2 px-3.5 py-3">
          <form
            className="flex flex-wrap items-center gap-1.5"
            onSubmit={(e) => {
              e.preventDefault();
              if (!isAdmin) return;
              void runAction('redeem', {code: redeem.trim()});
            }}
          >
            <Input
              value={redeem}
              onChange={(e) => setRedeem(e.target.value)}
              placeholder={t('platforms.tasks.redeemPlaceholder')}
              className="h-8 min-w-[180px] flex-1 rounded-xl text-xs"
              disabled={!isAdmin || busy !== ''}
              autoComplete="off"
              spellCheck={false}
            />
            <Button
              type="submit"
              size="sm"
              className="h-8 shrink-0 rounded-full px-3 text-[11px]"
              disabled={!isAdmin || busy !== '' || !redeem.trim()}
            >
              {busy === 'redeem' ? <Loader2 className="animate-spin" /> : null}
              {t('platforms.tasks.redeem')}
            </Button>
          </form>
          <p className="text-[11px] leading-5 text-muted-foreground">
            {isAdmin ? t('platforms.tasks.redeemDesc') : t('platforms.tasks.adminOnly')}
          </p>
        </div>
      </section>

      {/* ── 新手任务 ───────────────────────────────────── */}
      <section className="overflow-hidden rounded-[20px] bg-muted">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/60 px-3.5 py-3">
          <div className="flex items-center gap-2 text-[11px] text-muted-foreground">
            <ListChecks className="h-3.5 w-3.5" />
            <h3 className="text-xs font-medium text-foreground">
              {t('platforms.tasks.onboardingTitle')}
            </h3>
            {onboarding && !onboarding.error && onboarding.tasks.length > 0 && (
              <span className="text-[10px] tabular-nums">
                {t('platforms.tasks.onboardingProgress', {
                  earned: onboarding.earned ?? 0,
                  total: onboarding.total ?? 0,
                })}
              </span>
            )}
          </div>
        </div>
        {onboarding?.error ? (
          <div className="px-3.5 py-6 text-center text-[11px] text-muted-foreground">
            {onboarding.error}
          </div>
        ) : !onboarding || onboarding.tasks.length === 0 ? (
          <div className="px-3.5 py-6 text-center text-[11px] text-muted-foreground">
            {t('platforms.tasks.onboardingEmpty')}
          </div>
        ) : (
          <div className="divide-y divide-border/40">
            {onboarding.tasks.map((task) => {
              const label = t(`platforms.tasks.onboardingTask_${task.key}`);
              const done = task.done;
              return (
                <div
                  key={task.key}
                  className="flex flex-wrap items-center justify-between gap-2 px-3.5 py-2"
                >
                  <div className="flex min-w-0 items-center gap-2">
                    {done ? (
                      <Check className="h-3.5 w-3.5 shrink-0 text-emerald-600" />
                    ) : (
                      <Trophy className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
                    )}
                    <span
                      className={cn(
                        'truncate text-xs',
                        done && 'text-muted-foreground line-through',
                      )}
                    >
                      {label}
                    </span>
                    <Badge
                      variant="secondary"
                      className="rounded-md px-1.5 text-[10px] tabular-nums"
                    >
                      +{task.reward}
                    </Badge>
                  </div>
                  <div className="flex shrink-0 items-center gap-2">
                    {done ? (
                      <span className="text-[11px] text-emerald-700 dark:text-emerald-400">
                        {t('platforms.tasks.onboardingDone')}
                      </span>
                    ) : task.server_verified ? (
                      // 需 loomy-core 证据的任务：这里给不了，也不做腾讯验证码。
                      <span className="text-[10px] text-muted-foreground">
                        {t('platforms.tasks.onboardingNeedClient')}
                      </span>
                    ) : (
                      <Button
                        size="sm"
                        variant="outline"
                        className="h-7 rounded-full px-2.5 text-[11px]"
                        disabled={!isAdmin || busy !== ''}
                        title={
                          isAdmin
                            ? t('platforms.tasks.onboardingClaimDesc')
                            : t('platforms.tasks.adminOnly')
                        }
                        onClick={() =>
                          void runAction(
                            'complete_task',
                            {task_id: task.key},
                            `complete_task:${task.key}`,
                          )
                        }
                      >
                        {busy === `complete_task:${task.key}` ? (
                          <Loader2 className="h-3 w-3 animate-spin" />
                        ) : null}
                        {t('platforms.tasks.onboardingClaim')}
                      </Button>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </section>
        </>
      ) : (
        <>
          {/* ── 每日签到 ─────────────────────────────────── */}
          <section className="overflow-hidden rounded-[20px] bg-muted">
            <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/60 px-3.5 py-3">
              <div className="flex items-center gap-2 text-[11px] text-muted-foreground">
                <CalendarCheck className="h-3.5 w-3.5" />
                <h3 className="text-xs font-medium text-foreground">
                  {t('platforms.tasks.checkinTitle')}
                </h3>
                {status?.synced_at ? (
                  <span className="text-[10px]">
                    {t('platforms.tasks.syncedAt', {
                      when: fmtDateTime(status.synced_at * 1000),
                    })}
                  </span>
                ) : (
                  <span className="text-[10px]">{t('platforms.tasks.neverSynced')}</span>
                )}
              </div>
              <Button
                size="sm"
                variant="outline"
                className="h-8 rounded-full px-3 text-[11px]"
                disabled={!isAdmin || busy !== ''}
                title={isAdmin ? t('platforms.tasks.checkinDesc') : t('platforms.tasks.adminOnly')}
                onClick={() => void runAction('checkin')}
              >
                {busy === 'checkin'
                  ? <Loader2 className="animate-spin" />
                  : <CalendarCheck />}
                {t('platforms.tasks.checkinRun')}
              </Button>
            </div>
            <div className="space-y-2 px-3.5 py-3">
              {checkin ? (
                <>
                  {isLingxi || isAutoclaw || isMobook ? (
                    <div className="grid grid-cols-2 gap-x-3 gap-y-1 text-[11px] sm:grid-cols-3">
                      <Metric
                        label={t('platforms.tasks.checkinStreak')}
                        value={checkin.continuous_days}
                        hint={
                          isAutoclaw && checkin.target_days
                            ? t('platforms.tasks.checkinTarget', {
                                n: checkin.target_days,
                              })
                            : undefined
                        }
                      />
                      <Metric
                        label={t('platforms.tasks.checkinEarnedLabel')}
                        value={
                          typeof checkin.earned_credit === 'number' && checkin.earned_credit > 0
                            ? `+${checkin.earned_credit}`
                            : 0
                        }
                        hint={checkin.earned_at
                          ? fmtDateTime(checkin.earned_at * 1000)
                          : undefined}
                      />
                      <Metric
                        label={t('platforms.tasks.lastResult')}
                        value={
                          checkin.already
                            ? t('platforms.tasks.checkinAlready')
                            : checkin.message || (checkin.ok
                              ? t('platforms.tasks.checkinDone')
                              : t('platforms.checkinFailed'))
                        }
                      />
                    </div>
                  ) : (
                    <div className="grid grid-cols-2 gap-x-3 gap-y-1 text-[11px] sm:grid-cols-4">
                      <Metric label={t('platforms.tasks.balance')} value={checkin.balance} />
                      {/* 每天 500 分是服务端 00:00 自动发的，所以「已签到」时
                          也可能有到账额；这里展示的是最近一次真正到账的那笔。 */}
                      <Metric
                        label={t('platforms.tasks.checkinEarnedLabel')}
                        value={
                          typeof checkin.earned_credit === 'number' && checkin.earned_credit > 0
                            ? `+${checkin.earned_credit}`
                            : 0
                        }
                        hint={checkin.earned_at
                          ? fmtDateTime(checkin.earned_at * 1000)
                          : undefined}
                      />
                      <Metric
                        label={t('platforms.tasks.checkinMonthPoints')}
                        value={checkin.month_points}
                      />
                      <Metric
                        label={t('platforms.tasks.checkinTotalTimes')}
                        value={checkin.total_times}
                      />
                    </div>
                  )}
                  <p className="text-[11px] text-muted-foreground">
                    {checkin.already
                      ? t('platforms.tasks.checkinAlready')
                      : checkin.message || (checkin.ok
                        ? t('platforms.tasks.checkinDone')
                        : t('platforms.checkinFailed'))}
                  </p>
                </>
              ) : (
                <p className="text-[11px] text-muted-foreground">
                  {t('platforms.tasks.checkinDesc')}
                </p>
              )}
            </div>
          </section>

          {/* ── 活跃奖励兑换 / 补签（仅 MoBook）────────────────── */}
          {isMobook ? (
            <section className="overflow-hidden rounded-[20px] bg-muted">
              <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/60 px-3.5 py-3">
                <div className="flex items-center gap-2 text-[11px] text-muted-foreground">
                  <Trophy className="h-3.5 w-3.5" />
                  <h3 className="text-xs font-medium text-foreground">
                    {t('platforms.tasks.activeRewardsTitle')}
                  </h3>
                </div>
                <div className="flex flex-wrap items-center gap-3 text-[10px] text-muted-foreground">
                  <span className="tabular-nums">
                    {t('platforms.tasks.activeDays', {n: activeDays ?? 0})}
                  </span>
                  <span className="tabular-nums">
                    {t('platforms.tasks.activeMonthDialogued', {n: dialoguedDays.length})}
                  </span>
                  <span className="tabular-nums">
                    {t('platforms.tasks.makeupCards', {n: makeupCards ?? 0})}
                  </span>
                </div>
              </div>
              <div className="divide-y divide-border/40">
                {activeRewards.length ? activeRewards.map((reward, index) => {
                  const rewardId = Number(reward.reward_id
                    ?? reward.user_active_reward_id ?? 0);
                  const available = reward.available === true
                    || reward.status === 'available';
                  const redeemed = reward.status === 'redeemed'
                    || reward.status === 'used';
                  const key = `redeem_reward:${rewardId || index}`;
                  return (
                    <div
                      key={key}
                      className="flex flex-wrap items-center justify-between gap-2 px-3.5 py-2"
                    >
                      <div className="min-w-0 flex-1">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="truncate text-xs font-medium">
                            {reward.name || reward.reward_name || `#${rewardId}`}
                          </span>
                          <Badge
                            variant="secondary"
                            className={cn(
                              'rounded-md px-1.5 text-[10px]',
                              available && 'text-emerald-700 dark:text-emerald-400',
                            )}
                          >
                            {available
                              ? t('platforms.tasks.rewardAvailable')
                              : redeemed
                                ? t('platforms.tasks.rewardRedeemed')
                                : t('platforms.tasks.rewardLocked')}
                          </Badge>
                        </div>
                        <div className="mt-0.5 flex flex-wrap items-center gap-2 text-[10px] text-muted-foreground">
                          {Number(reward.ink_drops ?? 0) > 0 ? (
                            <span className="tabular-nums text-emerald-700 dark:text-emerald-400">
                              +{reward.ink_drops} {t('platforms.tasks.inkDrops')}
                            </span>
                          ) : null}
                          {Number(reward.makeup_cards ?? 0) > 0 ? (
                            <span className="tabular-nums">
                              +{reward.makeup_cards} {t('platforms.tasks.makeupCardUnit')}
                            </span>
                          ) : null}
                          {!available && !redeemed && Number(reward.unlock_days ?? 0) > 0 ? (
                            <span className="tabular-nums">
                              {t('platforms.tasks.rewardUnlockHint', {
                                n: Number(reward.unlock_days),
                              })}
                            </span>
                          ) : null}
                        </div>
                      </div>
                      <Button
                        size="sm"
                        variant="outline"
                        className="h-7 rounded-full px-2.5 text-[10px]"
                        disabled={!isAdmin || busy !== '' || !available || rewardId <= 0}
                        onClick={() => void runAction(
                          'redeem_reward',
                          {
                            reward_id: rewardId,
                            ...(activeStatId != null
                              ? {stat_id: activeStatId}
                              : {}),
                          },
                          key,
                        )}
                      >
                        {busy === key ? <Loader2 className="h-3 w-3 animate-spin" /> : null}
                        {t('platforms.tasks.redeemReward')}
                      </Button>
                    </div>
                  );
                }) : (
                  <p className="px-3.5 py-4 text-center text-[11px] text-muted-foreground">
                    {t('platforms.tasks.activeRewardsEmpty')}
                  </p>
                )}
              </div>
              <div className="border-t border-border/40 px-3.5 py-3">
                <form
                  className="flex flex-wrap items-center gap-1.5"
                  onSubmit={(e) => {
                    e.preventDefault();
                    if (!isAdmin || !makeupDate.trim()) return;
                    void runAction('makeup', {date: makeupDate.trim()});
                  }}
                >
                  {makeupOptions.length > 0 ? (
                    <Select value={makeupDate} onValueChange={setMakeupDate}>
                      <SelectTrigger
                        className="h-8 min-w-[160px] flex-1 rounded-xl text-xs"
                        aria-label={t('platforms.tasks.makeupPlaceholder')}
                        disabled={!isAdmin || busy !== '' || noMakeupCard}
                      >
                        <SelectValue placeholder={t('platforms.tasks.makeupPlaceholder')} />
                      </SelectTrigger>
                      <SelectContent>
                        {makeupOptions.map((day) => (
                          <SelectItem key={day} value={day} className="text-xs">
                            {day}
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                  ) : (
                    <Input
                      type="date"
                      value={makeupDate}
                      onChange={(e) => setMakeupDate(e.target.value)}
                      className="h-8 min-w-[160px] flex-1 rounded-xl text-xs"
                      disabled={!isAdmin || busy !== '' || noMakeupCard}
                      aria-label={t('platforms.tasks.makeupPlaceholder')}
                    />
                  )}
                  <Button
                    type="submit"
                    size="sm"
                    className="h-8 shrink-0 rounded-full px-3 text-[11px]"
                    disabled={!isAdmin || busy !== '' || !makeupDate.trim() || noMakeupCard}
                  >
                    {busy === 'makeup' ? <Loader2 className="h-3 w-3 animate-spin" /> : null}
                    {t('platforms.tasks.makeupRun')}
                  </Button>
                </form>
                <p className="mt-1 text-[11px] leading-5 text-muted-foreground">
                  {isAdmin ? t('platforms.tasks.makeupHint') : t('platforms.tasks.adminOnly')}
                </p>
              </div>
            </section>
          ) : null}

          {/* ── 成长任务（AutoClaw 没有成长任务体系）────────── */}
          {isAutoclaw ? null : (
          <section className="overflow-hidden rounded-[20px] bg-muted">
            <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/60 px-3.5 py-3">
              <div className="flex items-center gap-2 text-[11px] text-muted-foreground">
                <ListChecks className="h-3.5 w-3.5" />
                <h3 className="text-xs font-medium text-foreground">
                  {isLingxi
                    ? t('platforms.tasks.lingxiTasksTitle')
                    : t('platforms.tasks.growthTitle')}
                </h3>
                {taskTotal > 0 ? (
                  <Badge
                    variant="secondary"
                    className="rounded-md px-1.5 text-[10px] tabular-nums"
                  >
                    {t('platforms.tasks.growthProgress', {
                      done: taskDone,
                      total: taskTotal,
                    })}
                  </Badge>
                ) : null}
              </div>
              {/* 灵犀的任务必须逐条领取（上游没有批量接口），不显示「自动完成」。 */}
              {!isLingxi ? (
                <Button
                  size="sm"
                  variant="outline"
                  className="h-8 rounded-full px-3 text-[11px]"
                  disabled={!isAdmin || busy !== '' || !autoPending}
                  title={
                    isAdmin
                      ? isMobook
                        ? t('platforms.tasks.growthRunAutoHintMobook')
                        : t('platforms.tasks.growthRunAutoHint')
                      : t('platforms.tasks.adminOnly')
                  }
                  onClick={() => void runAction('complete_task')}
                >
                  {busy === 'complete_task'
                    ? <Loader2 className="animate-spin" />
                    : <ListChecks />}
                  {t('platforms.tasks.growthRunAuto')}
                  {autoPendingCount > 0 ? ` · ${autoPendingCount}` : ''}
                </Button>
              ) : null}
            </div>
            {lastRun ? (
              <div className="border-b border-border/40 bg-background/40 px-3.5 py-2">
                <div className="flex items-center justify-between gap-2">
                  <p className="text-[10px] font-medium text-muted-foreground">
                    {t('platforms.tasks.growthRunResultTitle')}
                  </p>
                  <button
                    type="button"
                    className="rounded-full p-0.5 text-muted-foreground hover:text-foreground"
                    title={t('common.close')}
                    onClick={() => setLastRun(null)}
                  >
                    <X className="h-3 w-3" />
                  </button>
                </div>
                <ul className="mt-1 space-y-1">
                  {(lastRun.results ?? []).map((item) => {
                    const reason = item.manual_reason || 'client';
                    const manual = reason === 'invite'
                      ? t('platforms.tasks.growthNeedInvite')
                      : reason === 'subscription'
                        ? t('platforms.tasks.growthNeedSubscription')
                        : t('platforms.tasks.growthNeedClient');
                    return (
                      <li
                        key={item.task_id}
                        className="flex flex-wrap items-center justify-between gap-x-2 gap-y-0.5 text-[11px]"
                      >
                        <span className="min-w-0 truncate">
                          {item.title || item.task_id}
                        </span>
                        <span
                          className={cn(
                            'shrink-0 text-[10px]',
                            item.ok && !item.already
                              ? 'text-emerald-700 dark:text-emerald-400'
                              : item.ok
                                ? 'text-muted-foreground'
                                : item.skipped
                                  ? 'text-muted-foreground'
                                  : 'text-amber-700 dark:text-amber-400',
                          )}
                        >
                          {item.ok
                            ? item.already
                              ? t('platforms.tasks.growthAlreadyResult')
                              : t('platforms.tasks.growthSuccess')
                            : item.skipped
                              ? manual
                              : item.error || t('platforms.tasks.growthFailedResult')}
                        </span>
                      </li>
                    );
                  })}
                </ul>
                <p className="mt-1 text-[10px] text-muted-foreground">
                  {lastRun.results && lastRun.results.length > 0
                    ? t('platforms.tasks.growthResult', {
                        done: lastRun.new_count ?? lastRun.done_count ?? 0,
                        failed: lastRun.fail_count ?? 0,
                      })
                    : lastRun.message || t('platforms.tasks.growthNoAuto')}
                  {lastRun.results && lastRun.skipped_count
                    ? ` · ${t('platforms.tasks.growthSkippedCount', {
                        n: lastRun.skipped_count,
                      })}`
                    : ''}
                </p>
              </div>
            ) : null}
            {taskGroups.length ? (
              <div className="divide-y divide-border/40">
                {taskGroups.map((group) => (
                  <div key={group.group_code || group.group_name || 'group'}>
                    {group.group_name ? (
                      <p className="bg-background/40 px-3.5 py-1.5 text-[10px] font-medium text-muted-foreground">
                        {group.group_name}
                      </p>
                    ) : null}
                    {group.tasks.map((task) => {
                      const key = `complete_task:${task.task_id}`;
                      const running = busy === key;
                      const repeat = Math.max(1, task.repeat_count ?? 1);
                      const rewardPoints = task.reward_points ?? 0;
                      const rewardDraws = task.reward_count ?? 0;
                      const link = /^https?:\/\//i.test(task.jump_link || '')
                        ? task.jump_link
                        : '';
                      // MoBook 两种可点动作语义不同：`accept` 是领取任务（之后
                      // 要去客户端完成），`claim` 是领取已完成任务的墨滴。
                      const accept = isMobook && task.action === 'accept';
                      const claim = isMobook && task.action === 'claim';
                      const actionLabel = accept
                        ? t('platforms.tasks.growthAcceptTask')
                        : claim
                          ? t('platforms.tasks.growthClaimInk')
                          : isLingxi
                            ? t('platforms.tasks.claimNow')
                            : t('platforms.tasks.growthComplete');
                      const actionHint = accept
                        ? t('platforms.tasks.growthAcceptHint')
                        : claim
                          ? t('platforms.tasks.growthClaimHint')
                          : isLingxi
                            ? t('platforms.tasks.claimNowHint')
                            : t('platforms.tasks.growthQueryHint');
                      return (
                        <div
                          key={`${group.group_code || ''}-${task.task_id}`}
                          className="flex flex-wrap items-center justify-between gap-2 px-3.5 py-2"
                        >
                          <div className="min-w-0 flex-1">
                            <div className="flex flex-wrap items-center gap-1.5">
                              <span className="truncate text-xs font-medium">
                                {task.title || task.task_id}
                              </span>
                              {(task.task_type || task.rule_name) ? (
                                <Badge
                                  variant="secondary"
                                  className="rounded-md px-1 text-[9px] font-normal text-muted-foreground"
                                >
                                  {task.task_type || task.rule_name}
                                </Badge>
                              ) : null}
                              {task.done ? (
                                <Badge
                                  variant="secondary"
                                  className="rounded-md px-1.5 text-[10px] text-emerald-700 dark:text-emerald-400"
                                >
                                  {t('platforms.tasks.growthDone')}
                                </Badge>
                              ) : null}
                            </div>
                            {task.sub_title ? (
                              <p className="mt-0.5 truncate text-[10px] text-muted-foreground">
                                {task.sub_title}
                              </p>
                            ) : null}
                            {task.auto && task.query ? (
                              /* 展示要发送的原文：完成判定依赖这条消息与任务
                                 query 匹配，提前让人看到「会发什么」 */
                              <p
                                className="mt-0.5 line-clamp-2 break-all text-[10px] leading-4 text-muted-foreground/80"
                                title={task.query}
                              >
                                <span className="text-muted-foreground">
                                  {t('platforms.tasks.growthQueryPrefix')}：
                                </span>
                                {task.query}
                              </p>
                            ) : null}
                            <div className="mt-0.5 flex flex-wrap items-center gap-2 text-[10px] text-muted-foreground">
                              {rewardPoints > 0 ? (
                                <span className="tabular-nums text-emerald-700 dark:text-emerald-400">
                                  {t('platforms.tasks.growthReward', {n: rewardPoints})}
                                </span>
                              ) : null}
                              {rewardDraws > 0 ? (
                                <span className="tabular-nums">
                                  {t('platforms.tasks.growthRewardDraws', {n: rewardDraws})}
                                </span>
                              ) : null}
                              {repeat > 1 ? (
                                <span className="tabular-nums">
                                  {t('platforms.tasks.growthProgress', {
                                    done: task.completed_count ?? 0,
                                    total: repeat,
                                  })}
                                </span>
                              ) : null}
                              {task.error ? (
                                <span className="break-all text-amber-700 dark:text-amber-400">
                                  {task.error}
                                </span>
                              ) : null}
                            </div>
                          </div>
                          <div className="flex shrink-0 items-center gap-1.5">
                            {task.done ? (
                              <Check className="h-4 w-4 text-emerald-600" />
                            ) : task.auto ? (
                              <>
                                {isMobook && link ? (
                                  <a
                                    href={link}
                                    target="_blank"
                                    rel="noreferrer"
                                    className="text-muted-foreground hover:text-foreground"
                                    title={t('platforms.tasks.growthOpen')}
                                  >
                                    <ArrowUpRight className="h-3.5 w-3.5" />
                                  </a>
                                ) : null}
                                <Button
                                  size="sm"
                                  variant="outline"
                                  className="h-7 rounded-full px-2.5 text-[10px]"
                                  disabled={!isAdmin || busy !== ''}
                                  title={actionHint}
                                  onClick={() =>
                                    void runAction(
                                      'complete_task',
                                      {task_id: task.task_id},
                                      key,
                                    )
                                  }
                                >
                                  {running
                                    ? <Loader2 className="animate-spin" />
                                    : <Check />}
                                  {actionLabel}
                                </Button>
                              </>
                            ) : (
                              <>
                                <span className="text-[10px] text-muted-foreground">
                                  {task.manual_reason === 'invite'
                                    ? t('platforms.tasks.growthNeedInvite')
                                    : task.manual_reason === 'subscription'
                                      ? t('platforms.tasks.growthNeedSubscription')
                                      : task.manual_reason === 'expired'
                                        ? t('platforms.tasks.growthNeedExpired')
                                        : t('platforms.tasks.growthNeedClient')}
                                </span>
                                {link ? (
                                  <a
                                    href={link}
                                    target="_blank"
                                    rel="noreferrer"
                                    className="text-muted-foreground hover:text-foreground"
                                    title={t('platforms.tasks.growthOpen')}
                                  >
                                    <ArrowUpRight className="h-3.5 w-3.5" />
                                  </a>
                                ) : null}
                              </>
                            )}
                          </div>
                        </div>
                      );
                    })}
                  </div>
                ))}
              </div>
            ) : (
              <div className="px-3.5 py-6 text-center text-[11px] text-muted-foreground">
                {loading ? <Loader2 className="mx-auto h-3.5 w-3.5 animate-spin" /> : null}
                {t('platforms.tasks.growthEmpty')}
              </div>
            )}
          </section>
          )}

          {/* ── 邀请码 ───────────────────────────────────── */}
          {!isMobook ? (
          <section className="overflow-hidden rounded-[20px] bg-muted">
            <div className="flex items-center gap-2 border-b border-border/60 px-3.5 py-3 text-[11px] text-muted-foreground">
              <UserPlus className="h-3.5 w-3.5" />
              <h3 className="text-xs font-medium text-foreground">
                {t('platforms.tasks.inviteTitle')}
              </h3>
            </div>
            <div className="space-y-2 px-3.5 py-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                {isAutoclaw ? (
                  <div className="flex min-w-0 flex-1 items-center gap-2">
                    <span className="shrink-0 text-[11px] text-muted-foreground">
                      {t('platforms.tasks.inviteLink')}：
                    </span>
                    <span className="min-w-0 truncate font-mono text-[11px]">
                      {inviteEntry?.url || '—'}
                    </span>
                    <Button
                      variant="ghost"
                      size="sm"
                      className="h-6 shrink-0 rounded-full px-1.5 text-[10px]"
                      disabled={!inviteEntry?.url}
                      title={t('platforms.tasks.copyLink')}
                      onClick={() => void copyCode(inviteEntry?.url || '')}
                    >
                      {copied === inviteEntry?.url
                        ? <Check className="h-3 w-3 text-emerald-600" />
                        : <Copy className="h-3 w-3" />}
                    </Button>
                    <Button
                      variant="ghost"
                      size="sm"
                      className="h-6 shrink-0 rounded-full px-1.5 text-[10px]"
                      disabled={!inviteEntry?.url}
                      title={t('platforms.tasks.inviteOpen')}
                      onClick={() => {
                        if (!inviteEntry?.url) return;
                        window.open(inviteEntry.url, '_blank', 'noopener');
                      }}
                    >
                      <ArrowUpRight className="h-3 w-3" />
                    </Button>
                  </div>
                ) : (
                  <div className="flex min-w-0 items-center gap-2">
                    <span className="text-[11px] text-muted-foreground">
                      {t('platforms.tasks.inviteMine')}：
                    </span>
                    <span className="font-mono text-xs font-medium">
                      {inviteInfo?.invitation_code || '—'}
                    </span>
                    <Button
                      variant="ghost"
                      size="sm"
                      className="h-6 rounded-full px-1.5 text-[10px]"
                      disabled={!inviteInfo?.invitation_code}
                      title={t('platforms.tasks.copyCode')}
                      onClick={() => void copyCode(inviteInfo?.invitation_code || '')}
                    >
                      {copied === inviteInfo?.invitation_code
                        ? <Check className="h-3 w-3 text-emerald-600" />
                        : <Copy className="h-3 w-3" />}
                    </Button>
                  </div>
                )}
                {isAutoclaw ? (
                  activation?.activity ? (
                    <div className="flex items-center gap-3 text-[11px] text-muted-foreground">
                      {typeof activation.activity.inviter_reward === 'number' &&
                      activation.activity.inviter_reward > 0 ? (
                        <span className="tabular-nums">
                          {t('platforms.tasks.inviteReward', {
                            n: activation.activity.inviter_reward,
                          })}
                        </span>
                      ) : null}
                      {typeof activation.activity.inviter_limit === 'number' &&
                      activation.activity.inviter_limit > 0 ? (
                        <span className="tabular-nums">
                          {t('platforms.tasks.inviteLimit', {
                            n: activation.activity.inviter_limit,
                          })}
                        </span>
                      ) : null}
                    </div>
                  ) : null
                ) : (
                  <div className="flex items-center gap-3 text-[11px] text-muted-foreground">
                    <span className="tabular-nums">
                      {t('platforms.tasks.inviteCount', {
                        n: inviteInfo?.invited_count ?? 0,
                      })}
                    </span>
                    <span className="tabular-nums">
                      {t('platforms.tasks.invitePoints', {
                        n: inviteInfo?.total_points ?? 0,
                      })}
                    </span>
                  </div>
                )}
              </div>
              {isAutoclaw && inviteEntry?.text ? (
                <p className="break-all text-[10px] text-muted-foreground">
                  {inviteEntry.text}
                </p>
              ) : null}
              {isAutoclaw && inviteEntry?.url ? (
                <p className="text-[10px] leading-4 text-muted-foreground">
                  {t('platforms.tasks.inviteSelfHint')}
                </p>
              ) : null}
              {!isAutoclaw && inviteInfo?.invite_message ? (
                <p className="break-all text-[10px] text-muted-foreground">
                  {inviteInfo.invite_message}
                </p>
              ) : null}
              {isAutoclaw && activation && !activation.has_activity ? (
                <p className="text-[11px] text-amber-700 dark:text-amber-400">
                  {activation.error || t('platforms.tasks.inviteNoActivity')}
                </p>
              ) : null}
              <form
                className="flex flex-wrap items-center gap-1.5 pt-1"
                onSubmit={(e) => {
                  e.preventDefault();
                  if (!isAdmin || !invite.trim()) return;
                  void runAction('bind_invite', {invite_code: invite.trim()});
                }}
              >
                <Input
                  value={invite}
                  onChange={(e) => setInvite(e.target.value)}
                  placeholder={isLingxi || isAutoclaw
                    ? t('platforms.tasks.invitePlaceholderLingxi')
                    : t('platforms.tasks.inviteRedeemPlaceholder')}
                  className="h-8 min-w-[180px] flex-1 rounded-xl text-xs"
                  disabled={!isAdmin || busy !== ''}
                  autoComplete="off"
                  spellCheck={false}
                />
                <Button
                  type="submit"
                  size="sm"
                  className="h-8 shrink-0 rounded-full px-3 text-[11px]"
                  disabled={!isAdmin || busy !== '' || !invite.trim()}
                >
                  {busy === 'bind_invite'
                    ? <Loader2 className="animate-spin" />
                    : null}
                  {t('platforms.tasks.inviteRedeem')}
                </Button>
              </form>
              <p className="text-[11px] leading-5 text-muted-foreground">
                {isAdmin
                  ? isLingxi || isAutoclaw
                    ? t('platforms.tasks.inviteRedeemHintLingxi')
                    : t('platforms.tasks.inviteRedeemHint')
                  : t('platforms.tasks.adminOnly')}
              </p>
            </div>
          </section>
          ) : null}

          {/* ── 兑换码（灵犀「兑换权益」/ AutoClaw `autoglm-codes/redeem`）── */}
          {isLingxi || isAutoclaw ? (
            <section className="overflow-hidden rounded-[20px] bg-muted">
              <div className="flex items-center gap-2 border-b border-border/60 px-3.5 py-3 text-[11px] text-muted-foreground">
                <Coins className="h-3.5 w-3.5" />
                <h3 className="text-xs font-medium text-foreground">
                  {t('platforms.tasks.redeemTitle')}
                </h3>
              </div>
              <div className="space-y-2 px-3.5 py-3">
                <form
                  className="flex flex-wrap items-center gap-1.5"
                  onSubmit={(e) => {
                    e.preventDefault();
                    if (!isAdmin) return;
                    void runAction('redeem', {code: redeem.trim()});
                  }}
                >
                  <Input
                    value={redeem}
                    onChange={(e) => setRedeem(e.target.value)}
                    placeholder={t('platforms.tasks.redeemPlaceholder')}
                    className="h-8 min-w-[180px] flex-1 rounded-xl text-xs"
                    disabled={!isAdmin || busy !== ''}
                    autoComplete="off"
                    spellCheck={false}
                  />
                  <Button
                    type="submit"
                    size="sm"
                    className="h-8 shrink-0 rounded-full px-3 text-[11px]"
                    disabled={!isAdmin || busy !== '' || !redeem.trim()}
                  >
                    {busy === 'redeem' ? <Loader2 className="animate-spin" /> : null}
                    {t('platforms.tasks.redeem')}
                  </Button>
                </form>
                <p className="text-[11px] leading-5 text-muted-foreground">
                  {isAdmin ? t('platforms.tasks.redeemDesc') : t('platforms.tasks.adminOnly')}
                </p>
              </div>
            </section>
          ) : null}

          {/* ── 抽奖（仅 DuMate）──────────────────────────── */}
          {isDumate ? (
          <section className="overflow-hidden rounded-[20px] bg-muted">
            <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/60 px-3.5 py-3">
              <div className="flex items-center gap-2 text-[11px] text-muted-foreground">
                <Dices className="h-3.5 w-3.5" />
                <h3 className="text-xs font-medium text-foreground">
                  {t('platforms.tasks.drawTitle')}
                </h3>
                <Badge
                  variant="secondary"
                  className="rounded-md px-1.5 text-[10px] tabular-nums"
                >
                  {t('platforms.tasks.drawRemaining', {
                    n: draw?.remaining_draws ?? '—',
                  })}
                </Badge>
              </div>
              <Button
                size="sm"
                variant="outline"
                className="h-8 rounded-full px-3 text-[11px]"
                disabled={
                  !isAdmin
                  || busy !== ''
                  || (typeof draw?.remaining_draws === 'number'
                    && draw.remaining_draws <= 0)
                }
                onClick={() => void runAction('draw')}
              >
                {busy === 'draw'
                  ? <Loader2 className="animate-spin" />
                  : <Dices />}
                {t('platforms.tasks.drawRun')}
              </Button>
            </div>
            <div className="space-y-2 px-3.5 py-3">
              <p className="text-[11px] leading-5 text-muted-foreground">
                {t('platforms.tasks.drawAutoHint')}
              </p>
              {drawResult ? (
                <div className="rounded-xl bg-background/60 px-3 py-2">
                  <div className="flex items-center gap-1.5 text-xs">
                    <Trophy className="h-3.5 w-3.5 text-amber-600" />
                    <span className="font-medium">
                      {drawResult.prize_name
                        ? t('platforms.tasks.drawPrize', {
                            name: drawResult.prize_name,
                          })
                        : t('platforms.tasks.drawNoPrize')}
                    </span>
                  </div>
                  {drawResult.needs_claim ? (
                    <form
                      className="mt-1.5 flex flex-wrap items-center gap-1.5"
                      onSubmit={(e) => {
                        e.preventDefault();
                        if (!isAdmin || !drawResult.draw_record_id) return;
                        void runAction('claim_prize', {
                          draw_record_id: drawResult.draw_record_id,
                          contact: contact.trim(),
                        });
                      }}
                    >
                      <Input
                        value={contact}
                        onChange={(e) => setContact(e.target.value)}
                        placeholder={t('platforms.tasks.drawClaimPlaceholder')}
                        className="h-7 min-w-[160px] flex-1 rounded-lg text-[11px]"
                        disabled={!isAdmin || busy !== ''}
                        autoComplete="off"
                      />
                      <Button
                        type="submit"
                        size="sm"
                        className="h-7 rounded-full px-2.5 text-[10px]"
                        disabled={!isAdmin || busy !== ''}
                      >
                        {busy === 'claim_prize'
                          ? <Loader2 className="animate-spin" />
                          : <Trophy />}
                        {t('platforms.tasks.drawClaim')}
                      </Button>
                    </form>
                  ) : null}
                  {drawResult.needs_claim ? (
                    <p className="mt-1 text-[10px] leading-4 text-muted-foreground">
                      {t('platforms.tasks.drawPhysicalHint')}
                    </p>
                  ) : null}
                </div>
              ) : null}
              {draw && draw.my_prizes && draw.my_prizes.length > 0 ? (
                <div className="border-t border-border/40 pt-2">
                  <p className="text-[10px] font-medium text-muted-foreground">
                    {t('platforms.tasks.drawMyPrizes')}
                  </p>
                  <ul className="mt-1 space-y-0.5">
                    {draw.my_prizes.slice(0, 5).map((prize, index) => (
                      <li
                        key={index}
                        className="flex items-center justify-between gap-2 text-[11px]"
                      >
                        <span className="truncate">
                          {String(prize.prize_name ?? prize.name ?? '—')}
                        </span>
                        <span className="shrink-0 text-[10px] text-muted-foreground">
                          {String(prize.draw_time ?? prize.created_at ?? '')}
                        </span>
                      </li>
                    ))}
                  </ul>
                </div>
              ) : null}
              {!drawResult && (!draw || !draw.my_prizes || draw.my_prizes.length === 0) ? (
                <p className="text-[11px] text-muted-foreground">
                  {t('platforms.tasks.drawDesc')}
                </p>
              ) : null}
            </div>
          </section>
          ) : null}
        </>
      )}
    </div>
  );
}

/** 一格指标：值缺失时显示「—」而不是 0（0 会被读成「真的没有了」）。 */
function Metric({
  label,
  value,
  hint,
}: {
  label: string;
  value: string | number | null | undefined;
  /** 可选副标题（例如到账时刻），用于解释这个数字是哪一次的。 */
  hint?: string;
}) {
  return (
    <div className="flex flex-col gap-0.5">
      <span className="text-muted-foreground">{label}</span>
      <span className="tabular-nums text-foreground">
        {value === null || value === undefined || value === '' ? '—' : value}
      </span>
      {hint ? <span className="text-[10px] text-muted-foreground">{hint}</span> : null}
    </div>
  );
}
