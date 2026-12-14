import { request } from './client';

export interface DailyRefreshReport {
  day: string;
  timezone: string;
  coverage: 'complete' | 'partial' | 'unavailable';
  coverage_basis: string;
  busy_minutes: number | null;
  refresh_busy_minutes?: number | null;
  bookkeeping_busy_minutes?: number | null;
  work_overlap_minutes?: number;
  bookkeeping_attempts?: number;
  failed_bookkeeping_attempts?: number;
  incomplete_bookkeeping_attempts?: number;
  clock_uncertain_bookkeeping_attempts?: number;
  measurement_error_bookkeeping_attempts?: number;
  cpu_minutes: number | null;
  cpu_scope: string;
  cpu_overlap?: boolean;
  observation_intervals: Array<{ start: string; end: string }>;
  attempts: number;
  failed_attempts: number;
  incomplete_attempts: number;
  clock_uncertain_attempts: number;
  journal_error: boolean;
  service_coverage?: 'complete' | 'partial' | 'unavailable';
  service_observed_minutes?: number | null;
  service_missing_minutes?: number;
  service_unelapsed_minutes?: number;
  service_observation_intervals?: Array<{ start: string; end: string }>;
  service_missing_intervals?: Array<{ start: string; end: string }>;
  measurement_error_intervals?: number;
  measurement_error_attempts?: number;
  snapshot_consistent?: boolean;
  snapshot_reason?: string | null;
  pending_sources?: number | null;
  latest_attempt_finished_at?: string | null;
  release_id?: string | null;
}

export function readDailyRefresh(token: string): Promise<DailyRefreshReport> {
  return request<DailyRefreshReport>('/api/refresh/daily', {
    headers: { Authorization: `Bearer ${token}` },
  });
}
