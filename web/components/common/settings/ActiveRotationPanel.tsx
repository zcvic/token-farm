'use client';

import {useEffect, useState} from 'react';
import {Button} from '@/components/ui/button';
import {Switch} from '@/components/ui/switch';

type RotationPlan = {
  enabled: boolean;
  interval_days: number;
  threshold: number;
  retry_minutes: number;
};

const DEFAULT: RotationPlan = {enabled: false, interval_days: 2, threshold: 100, retry_minutes: 15};
const DAYS = [1, 2, 3, 5, 7];

/** 活跃账号周期轮换设置（对应 issue #612 的周期性整批轮换与补位）。 */
export function ActiveRotationPanel() {
  const [plan, setPlan] = useState<RotationPlan>(DEFAULT);
  const [loaded, setLoaded] = useState(false);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState('');

  useEffect(() => {
    let cancelled = false;
    fetch('/api/settings/active-rotation')
      .then(r => r.json())
      .then((d: RotationPlan) => {
        if (!cancelled && d && typeof d.enabled === 'boolean') {
          setPlan({...DEFAULT, ...d});
          setLoaded(true);
        }
      })
      .catch(() => { if (!cancelled) setLoaded(true); });
    return () => { cancelled = true; };
  }, []);

  async function save(next: RotationPlan) {
    setBusy(true);
    setMsg('');
    try {
      const r = await fetch('/api/settings/active-rotation', {
        method: 'PUT',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(next),
      });
      const d = await r.json();
      if (!r.ok) throw new Error(d?.detail || '保存失败');
      setPlan(d);
      setMsg('已保存');
    } catch (e) {
      setMsg(e instanceof Error ? e.message : '保存失败');
    } finally {
      setBusy(false);
    }
  }

  async function runNow() {
    setBusy(true);
    setMsg('');
    try {
      const r = await fetch('/api/settings/active-rotation/run', {method: 'POST'});
      const d = await r.json();
      if (!r.ok) throw new Error(d?.detail || '执行失败');
      setMsg(`已巡检，替换 ${d?.replaced ?? 0} 个账号`);
    } catch (e) {
      setMsg(e instanceof Error ? e.message : '执行失败');
    } finally {
      setBusy(false);
    }
  }

  if (!loaded) return null;
  return (
    <section className="space-y-3 rounded-[20px] bg-muted p-4">
      <div className="flex items-start justify-between gap-3">
        <div className="space-y-1">
          <h2 className="text-sm font-semibold">活跃账号周期轮换</h2>
          <p className="text-xs leading-5 text-muted-foreground">
            在「固定接单人数」之上按周期整批替换接单账号，并在系统禁用、需重登或 6004 模型限流时换号补位。
            需同时开启上游「账号管理接口」与「固定接单人数」（或「单账号接单」），默认关闭。
          </p>
        </div>
        <label className="flex items-center gap-2 text-xs">
          <Switch checked={plan.enabled}
                  disabled={busy}
                  aria-label='活跃账号周期轮换'
                  onCheckedChange={v => { const next = {...plan, enabled: v}; setPlan(next); void save(next); }} />
          {plan.enabled ? '已开启' : '已关闭'}
        </label>      </div>
      <div className="flex flex-wrap items-center gap-3 text-xs">
        <label className="flex items-center gap-2">
          轮换周期
          <select className="rounded-md border bg-background px-2 py-1"
                  value={plan.interval_days} disabled={busy}
                  onChange={e => setPlan({...plan, interval_days: Number(e.target.value)})}>
            {DAYS.map(d => <option key={d} value={d}>每 {d} 天</option>)}
          </select>
        </label>
        <label className="flex items-center gap-2">
          候选积分下限
          <input type="number" min={0} max={1000000}
                 className="w-24 rounded-md border bg-background px-2 py-1"
                 value={plan.threshold}
                 onChange={e => setPlan({...plan, threshold: Number(e.target.value) || 0})} />
        </label>
        <label className="flex items-center gap-2">
          补位重试（分钟）
          <input type="number" min={1} max={1440}
                 className="w-20 rounded-md border bg-background px-2 py-1"
                 value={plan.retry_minutes}
                 onChange={e => setPlan({...plan, retry_minutes: Number(e.target.value) || 15})} />
        </label>
        <Button size="sm" variant="secondary" disabled={busy} onClick={() => void save(plan)}>保存设置</Button>
        <Button size="sm" variant="outline" disabled={busy} onClick={() => void runNow()}>立即巡检</Button>
      </div>
      {msg && <p className="text-xs text-muted-foreground">{msg}</p>}
      <p className="text-[11px] leading-4 text-muted-foreground">
        候选优先从未参与调度的账号按添加时间从早到晚挑选，其次按上次参与时间从旧到新；
        替换遵循「先停旧号、再启新号」，候选不足时部分替换并等待下一次巡检补位。签到与保活不受影响。
      </p>
    </section>
  );
}
