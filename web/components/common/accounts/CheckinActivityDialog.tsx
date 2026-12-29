'use client';

import {useCallback, useEffect, useState} from 'react';
import {CalendarCheck, Loader2, RefreshCw} from 'lucide-react';
import {accountApi, errText} from '@/lib/api';
import {useT} from '@/lib/i18n/provider';
import type {Account, CheckinActivity} from '@/lib/types';
import {Badge} from '@/components/ui/badge';
import {Button} from '@/components/ui/button';
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/animate-ui/radix/dialog';

/**
 * 签到活动详情（WorkBuddy 5.13.2 `checkin-activity-status`）。
 *
 * 为什么单独一个弹窗：账号列表里的「今日已签到」只来自本端记录，用户在官方
 * 客户端 / 手机签过时列表看不到；而活动状态里的 `today_checked_in` 是上游权威
 * 事实。这里按需实时查询，同时展示 5.13.2 新增的连登礼包（milestones）、每日
 * 档位（tier_info）与赛季主题——列表行放不下这些，也不该为每个账号预取。
 *
 * 只读：领取由上游在签到时自动完成，弹窗不提供写操作。
 */
export function CheckinActivityDialog({
  account,
  open,
  onOpenChange,
  upstreamId,
}: {
  account: Account | null;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  upstreamId?: number | null;
}) {
  const t = useT();
  const [activity, setActivity] = useState<CheckinActivity | null>(null);
  const [message, setMessage] = useState('');
  const [loading, setLoading] = useState(false);

  const load = useCallback(async () => {
    if (!account) return;
    setLoading(true);
    setMessage('');
    try {
      const r = await accountApi.checkinActivity(account.file, upstreamId);
      setActivity(r.activity);
      if (!r.ok) setMessage(r.message || t('accounts.checkinActivityFailed'));
    } catch (e) {
      setActivity(null);
      setMessage(errText(e));
    } finally {
      setLoading(false);
    }
  }, [account, upstreamId, t]);

  useEffect(() => {
    if (open) {
      setActivity(null);
      void load();
    }
    // account.file 变化要重新取：弹窗可能在不同账号间复用。
  }, [open, account?.file, load]);

  const progress = (type: 'streak' | 'cumulative') =>
    type === 'streak' ? activity?.streak_days ?? 0 : activity?.cumulative_days ?? 0;
  const active = activity?.active === true;
  const checked = activity?.today_checked_in === true;

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-[560px]" showCloseButton>
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <CalendarCheck className="h-4 w-4 text-primary" />
            {activity?.activity_name || t('accounts.checkinActivityTitle')}
          </DialogTitle>
          <DialogDescription>
            {account?.nickname || account?.uid || ''}
            {activity?.season ? ` · ${activity.season}` : ''}
          </DialogDescription>
        </DialogHeader>

        <DialogBody className="max-h-[min(680px,calc(100dvh-12rem))]">
          <div className="space-y-4 px-6 pb-2">
            {loading && !activity ? (
              <div className="flex items-center justify-center gap-2 py-10 text-sm text-muted-foreground">
                <Loader2 className="h-4 w-4 animate-spin" />
                {t('accounts.checkinActivityLoading')}
              </div>
            ) : !activity ? (
              <div className="rounded-lg border border-border px-3 py-6 text-center text-sm text-muted-foreground">
                {message || t('accounts.checkinActivityEmpty')}
              </div>
            ) : (
              <>
                <div className="flex flex-wrap items-center gap-2">
                  <Badge variant={active ? 'default' : 'secondary'}>
                    {active ? t('accounts.checkinActivityActive') : t('accounts.checkinActivityInactive')}
                  </Badge>
                  <Badge variant={checked ? 'default' : 'outline'} className={checked ? 'bg-emerald-600' : ''}>
                    {checked ? t('accounts.checkinActivityTodayDone') : t('accounts.checkinActivityTodayPending')}
                  </Badge>
                  {activity.theme_name && <Badge variant="outline">{activity.theme_name}</Badge>}
                  {activity.is_streak_day && (
                    <Badge variant="outline">{t('accounts.checkinActivityStreakDay')}</Badge>
                  )}
                </div>

                {(activity.start_time || activity.end_time) && (
                  <div className="text-xs text-muted-foreground">
                    {t('accounts.checkinActivityPeriod', {
                      start: activity.start_time || '—',
                      end: activity.end_time || '—',
                    })}
                  </div>
                )}

                <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
                  <Stat label={t('accounts.checkinActivityStreak')} value={activity.streak_days} suffix={t('accounts.checkinActivityDays')} />
                  <Stat label={t('accounts.checkinActivityCumulative')} value={activity.cumulative_days} suffix={t('accounts.checkinActivityDays')} />
                  <Stat label={t('accounts.checkinActivityDailyCredit')} value={activity.daily_credit} />
                  <Stat label={t('accounts.checkinActivityTodayCredit')} value={activity.today_credit} />
                </div>

                <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
                  <Stat label={t('accounts.checkinActivityBonusCredit')} value={activity.bonus_credit} />
                  <Stat label={t('accounts.checkinActivityTotalCredit')} value={activity.total_credits} />
                  <Stat label={t('accounts.checkinActivityTomorrowCredit')} value={activity.tomorrow_credit} />
                </div>

                {(activity.next_streak_day > 0 || activity.streak_bonus_credit > 0) && (
                  <div className="rounded-lg border border-border bg-muted/30 px-3 py-2 text-xs text-muted-foreground">
                    {activity.next_streak_day > 0 && (
                      <div>{t('accounts.checkinActivityNextStreak', {n: activity.next_streak_day})}</div>
                    )}
                    {activity.streak_bonus_credit > 0 && (
                      <div>
                        {t('accounts.checkinActivityStreakBonus', {
                          n: activity.streak_bonus_days,
                          c: activity.streak_bonus_credit,
                        })}
                      </div>
                    )}
                  </div>
                )}

                {activity.tier_info && (
                  <section className="space-y-2">
                    <h4 className="text-xs font-medium text-foreground">{t('accounts.checkinActivityTier')}</h4>
                    <div className="rounded-lg border border-border px-3 py-2 text-xs">
                      <div className="font-medium">
                        {t('accounts.checkinActivityTierCurrent', {
                          daily: activity.tier_info.current.daily_credit,
                          max: activity.tier_info.current.max_credits,
                        })}
                      </div>
                      {activity.tier_info.upgrades.map((u, i) => (
                        <div key={i} className="mt-1 text-muted-foreground">
                          {t('accounts.checkinActivityTierUpgrade', {
                            daily: u.daily_credit,
                            max: u.max_credits,
                            diff: u.max_credits_diff ?? 0,
                          })}
                        </div>
                      ))}
                    </div>
                  </section>
                )}

                <section className="space-y-2">
                  <h4 className="text-xs font-medium text-foreground">{t('accounts.checkinActivityMilestones')}</h4>
                  {activity.milestones.length === 0 ? (
                    <div className="text-xs text-muted-foreground">{t('accounts.checkinActivityNoMilestones')}</div>
                  ) : (
                    <ul className="space-y-1.5">
                      {activity.milestones.map((m, i) => {
                        const reached = m.claimed || progress(m.type) >= m.days;
                        const left = Math.max(0, m.days - progress(m.type));
                        return (
                          <li
                            key={`${m.type}-${m.days}-${i}`}
                            className="flex items-center justify-between gap-3 rounded-lg border border-border px-3 py-2 text-xs"
                          >
                            <div className="min-w-0">
                              <div className="truncate font-medium">
                                {t('accounts.checkinActivityMilestoneItem', {
                                  days: m.days,
                                  type: m.type === 'streak'
                                    ? t('accounts.checkinActivityMilestoneStreak')
                                    : t('accounts.checkinActivityMilestoneCumulative'),
                                })}
                              </div>
                              <div className="text-muted-foreground">
                                {t('accounts.checkinActivityMilestoneCredit', {c: m.credit})}
                                {!reached && left > 0
                                  ? ` · ${t('accounts.checkinActivityMilestoneLeft', {n: left})}`
                                  : ''}
                              </div>
                            </div>
                            <Badge variant={reached ? 'default' : 'outline'} className={reached ? 'bg-emerald-600' : ''}>
                              {reached
                                ? t('accounts.checkinActivityMilestoneClaimed')
                                : t('accounts.checkinActivityMilestonePending')}
                            </Badge>
                          </li>
                        );
                      })}
                    </ul>
                  )}
                </section>

                {message && (
                  <div className="text-xs text-amber-600 dark:text-amber-400">{message}</div>
                )}
              </>
            )}
          </div>
        </DialogBody>

        <DialogFooter>
          <Button variant="outline" className="rounded-full" onClick={() => onOpenChange(false)}>
            {t('common.close')}
          </Button>
          <Button className="rounded-full" onClick={() => void load()} disabled={loading}>
            {loading ? <Loader2 className="h-4 w-4 animate-spin" /> : <RefreshCw className="h-4 w-4" />}
            {t('accounts.checkinActivityRefresh')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function Stat({label, value, suffix}: {label: string; value: number; suffix?: string}) {
  return (
    <div className="rounded-lg border border-border px-3 py-2">
      <div className="text-[11px] text-muted-foreground">{label}</div>
      <div className="text-sm font-semibold tabular-nums">
        {value}
        {suffix ? <span className="ml-1 text-[11px] font-normal text-muted-foreground">{suffix}</span> : null}
      </div>
    </div>
  );
}