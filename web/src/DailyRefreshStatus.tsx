import { useEffect, useState } from 'react';
import { readDailyRefresh, type DailyRefreshReport } from './api/refresh';
import type { Language } from './i18n';

export function DailyRefreshStatusView({ language, report, loading = false, unavailable = false, onRefresh }: {
  language: Language; report: DailyRefreshReport | null; loading?: boolean; unavailable?: boolean; onRefresh?: () => void;
}) {
  const zh = language === 'zh';
  const unknown = zh ? '尚无测量' : 'Unavailable';
  const minutes = (value: number | null | undefined) =>
    typeof value === 'number' && Number.isFinite(value) ? value.toFixed(3) : unknown;
  return <article className="card" data-refresh-metrics="true">
    <div className="toolbar"><h2>{zh ? '每日自动整理耗时' : 'Daily automatic work'}</h2>{onRefresh && <button type="button" onClick={onRefresh} disabled={loading}>{zh ? '刷新测量' : 'Refresh measurements'}</button>}</div>
    <p>{report ? `${report.day} · ${report.timezone}` : zh ? 'Asia/Shanghai 自然日' : 'Calendar day · Asia/Shanghai'}</p>
    {loading && <p role="status">{zh ? '正在读取测量…' : 'Loading measurements…'}</p>}
    {(unavailable || !report) && !loading && <p role="status">{zh ? '测量不可用；解锁本机访问后查看。' : 'Measurements unavailable. Unlock local access to view them.'}</p>}
    <div className="kv"><span>{zh ? '忙碌分钟' : 'Busy minutes'}</span><strong>{minutes(report?.busy_minutes)}</strong></div>
    {report?.bookkeeping_attempts !== undefined && <>
      <div className="kv"><span>{zh ? '整理忙碌分钟' : 'Refresh busy minutes'}</span><strong>{minutes(report.refresh_busy_minutes)}</strong></div>
      <div className="kv"><span>{zh ? '观测维护忙碌分钟' : 'Observation maintenance minutes'}</span><strong>{minutes(report.bookkeeping_busy_minutes)}</strong></div>
      <p className="small-copy">{zh ? '总忙碌时间合并重叠区间，包含观测维护、排除等待；不包含最终计量记录写入的尾部开销。' : 'Total busy time merges overlapping intervals, includes observation maintenance and excludes waiting. The final measurement-record write tail is excluded.'}</p>
    </>}
    <div className="kv"><span>{zh ? 'CPU 分钟' : 'CPU minutes'}</span><strong>{minutes(report?.cpu_minutes)}</strong></div>
    {report?.cpu_overlap && <p role="status">{zh ? '同一进程的工作区间重叠，CPU 无法可靠分配，因此保持未测量。' : 'Overlapping attempts in the same process prevent reliable CPU allocation; CPU minutes remain unavailable.'}</p>}
    <div className="kv"><span>{zh ? '观测覆盖' : 'Coverage'}</span><strong>{report?.coverage === 'complete' ? (zh ? '整日已观测' : 'Full day observed') : report?.coverage === 'partial' ? (zh ? '部分' : 'Partial') : unknown}</strong></div>
    {report?.service_coverage && <>
      <div className="kv"><span>{zh ? '服务已观测分钟' : 'Service observed minutes'}</span><strong>{minutes(report.service_observed_minutes)}</strong></div>
      <div className="kv"><span>{zh ? '服务缺测分钟' : 'Missing service minutes'}</span><strong>{minutes(report.service_missing_minutes)}</strong></div>
      <div className="kv"><span>{zh ? '尚未经过分钟' : 'Unelapsed minutes'}</span><strong>{minutes(report.service_unelapsed_minutes)}</strong></div>
    </>}
    <p className="small-copy">{zh ? 'CPU 仅覆盖刷新主进程，不含任何工作子进程；CPU 与忙碌时间分开报告。' : 'CPU covers the refresh process only and excludes all worker CPU. CPU and busy time are reported separately.'}</p>
    <p className="small-copy">{report?.coverage === 'complete'
      ? (zh ? '所选过去自然日已完整观测；空闲不计入忙碌分钟。' : 'The selected past calendar day was fully observed; idle time is excluded from busy minutes.')
      : (zh ? '仅统计已观测的服务区间；缺测和当天剩余时间不能当作已运行，不能外推完整一天。' : 'Only observed service intervals are counted; gaps and the rest of today do not represent a complete day.')}</p>
    <div className="kv"><span>{zh ? '待处理来源' : 'Pending sources'}</span><strong>{report?.pending_sources ?? unknown}</strong></div>
    <div className="kv"><span>{zh ? '最近完成测量' : 'Last completed attempt'}</span><strong>{report?.latest_attempt_finished_at || unknown}</strong></div>
    {report?.release_id && <p className="path-text">{zh ? '测量关联版本：' : 'Measured release: '}{report.release_id}</p>}
    {report && <p>{zh ? '尝试 / 失败 / 未完整测量 / 时钟异常：' : 'Attempts / failures / incomplete / clock uncertainty: '}{report.attempts} / {report.failed_attempts} / {report.incomplete_attempts} / {report.clock_uncertain_attempts}</p>}
    {report?.bookkeeping_attempts !== undefined && <p>{zh ? '观测维护次数 / 失败 / 未完整测量 / 时钟异常：' : 'Observation maintenance / failures / incomplete / clock uncertainty: '}{report.bookkeeping_attempts} / {report.failed_bookkeeping_attempts ?? 0} / {report.incomplete_bookkeeping_attempts ?? 0} / {report.clock_uncertain_bookkeeping_attempts ?? 0}</p>}
    {report?.journal_error && <p role="alert">{zh ? '部分测量记录无法校验，统计不完整。' : 'Some measurement records could not be verified; totals are incomplete.'}</p>}
    {!!(report?.measurement_error_intervals || report?.measurement_error_attempts || report?.measurement_error_bookkeeping_attempts || report?.incomplete_bookkeeping_attempts) && <p role="alert">{zh ? '部分工作计量未保存，统计不完整。' : 'Some work measurements were not saved; totals are incomplete.'}</p>}
    {report?.snapshot_consistent === false && <p role="status">{zh ? '记录在读取期间发生变化，请刷新测量后再确认统计。' : 'Records changed while reading. Refresh measurements before confirming the totals.'}</p>}
    <details><summary>{zh ? '实际观测工作区间' : 'Observed work intervals'}</summary>
      {report?.observation_intervals?.length ? <ul>{report.observation_intervals.map((interval, index) => <li key={`${interval.start}-${index}`}>{interval.start} → {interval.end}</li>)}</ul> : <p>{unknown}</p>}
    </details>
    {!!report?.service_observation_intervals?.length && <details><summary>{zh ? '服务观测区间' : 'Service observation intervals'}</summary>
      <ul>{report.service_observation_intervals.map((interval, index) => <li key={`${interval.start}-${index}`}>{interval.start} → {interval.end}</li>)}</ul>
    </details>}
  </article>;
}

export default function DailyRefreshStatus({ language, token, runtimeIdentity }: {
  language: Language; token?: string; runtimeIdentity?: string;
}) {
  const [report, setReport] = useState<DailyRefreshReport | null>(null);
  const [loading, setLoading] = useState(false);
  const [failed, setFailed] = useState(false);
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    let cancelled = false;
    setReport(null); setFailed(false);
    if (!token || !runtimeIdentity) { setLoading(false); return; }
    setLoading(true);
    readDailyRefresh(token).then(value => {
      if (!cancelled) setReport(value);
    }).catch(() => { if (!cancelled) setFailed(true); })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, [token, runtimeIdentity, revision]);
  return <DailyRefreshStatusView language={language} report={report} loading={loading} unavailable={failed} onRefresh={token && runtimeIdentity ? () => setRevision(value => value + 1) : undefined} />;
}
