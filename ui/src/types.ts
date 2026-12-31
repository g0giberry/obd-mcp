export type ViewName = "live" | "correlation" | "diff";

export interface GaugeReading {
  value: number;
  unit: string;
  description: string;
}

export interface WatchSample {
  t: number;
  values: Record<string, unknown>;
}

export interface StallMarker {
  stall_drop_t: number;
  pre_stall_start_t: number;
  post_stall_end_t: number;
  pre_stall_mean_rpm: number | null;
  min_rpm: number | null;
  min_voltage_v: number | null;
}

export interface AutoCapturedEvent {
  index: number;
  trigger: string;
  duration_seconds?: number | null;
  sample_count: number;
  stall_detected_wall_time?: number | null;
  session_id?: number | null;
  stall_markers?: StallMarker[];
  samples?: WatchSample[];
  stats?: Record<string, Record<string, unknown>>;
}

export interface WatchBuffer {
  duration_seconds: number;
  interval_ms: number;
  sample_count: number;
  returned_sample_count: number;
  downsampled: boolean;
  stats: Record<string, Record<string, unknown>>;
  samples: WatchSample[];
  watching: boolean;
}

export interface LivePayload {
  connected: boolean;
  timestamp: number;
  status: {
    connected?: boolean;
    transport?: string | null;
    vin?: string | null;
    protocol?: string | null;
    voltage?: string | null;
    adapter_id?: string | null;
    [key: string]: unknown;
  };
  profile?: {
    id?: string;
    name?: string;
    match_confidence?: string;
    [key: string]: unknown;
  } | null;
  watch_status: {
    watching?: boolean;
    pids?: string[];
    window_seconds?: number;
    interval_ms?: number;
    buffered_samples?: number;
    buffered_span_seconds?: number;
    total_samples?: number;
    auto_captured_event_count?: number;
    last_error?: string | null;
    [key: string]: unknown;
  };
  gauges: Record<string, GaugeReading>;
  watch_buffer: WatchBuffer | null;
  stall_markers: StallMarker[];
  auto_captured_events: AutoCapturedEvent[];
  error?: string | null;
}

export interface SessionSummaryItem {
  id: number;
  kind: "snapshot" | "trace" | "mode06" | string;
  label: string | null;
  vin: string | null;
  transport: string | null;
  created_at: number;
  preview: {
    stored_dtcs?: string[] | null;
    pending_dtcs?: string[] | null;
    has_mode06?: boolean;
    sensor_count?: number;
    vehicle?: string | null;
    pids?: string[] | null;
    sample_count?: number | null;
    duration_seconds?: number | null;
    trigger?: string | null;
    test_count?: number;
    failed_count?: number;
    failed_tests?: string[];
  };
}

export interface SeriesPoint {
  t: number;
  v: number;
}

export interface CorrelationSeries {
  unit: string;
  points: SeriesPoint[];
  stats: Record<string, unknown>;
}

export interface O2BankMetrics {
  upstream_pid: string | null;
  downstream_pid: string | null;
  wideband: boolean;
  upstream: Record<string, unknown> | null;
  downstream: Record<string, unknown> | null;
  downstream_amplitude_v: number | null;
  amplitude_ratio_s2_to_s1: number | null;
  switch_ratio_s2_to_s1: number | null;
  assessment: string;
}

export interface CorrelationPayload {
  found?: boolean;
  error?: string;
  source?: {
    type?: string;
    session_id?: number;
    label?: string | null;
    vin?: string | null;
    duration_seconds?: number | null;
    watching?: boolean;
  };
  sample_count: number;
  returned_sample_count: number;
  downsampled: boolean;
  recommended_plot: "o2_catalyst" | "evap_fuel_trim" | "generic";
  series: Record<string, CorrelationSeries>;
  o2_catalyst: {
    available: boolean;
    threshold_v: number;
    banks: Record<string, O2BankMetrics>;
    bank_delta_amplitude_v: number | null;
  };
  evap_fuel_trim: {
    available: boolean;
    channels: string[];
    purge_active_threshold_pct?: number;
    stft_b1_purge_active_mean_pct?: number | null;
    stft_b1_purge_closed_mean_pct?: number | null;
    stft_b1_purge_delta_pct?: number | null;
    stft_b2_purge_active_mean_pct?: number | null;
    stft_b2_purge_closed_mean_pct?: number | null;
    stft_b2_purge_delta_pct?: number | null;
    evap_vp_min?: number | null;
    evap_vp_max?: number | null;
    evap_vp_delta?: number | null;
    evap_vp_slope_per_s?: number | null;
    evap_vp_closed_purge_slope_per_s?: number | null;
    evap_vp_closed_purge_samples?: number;
    purge_stft_b1_r?: number | null;
    purge_evap_vp_r?: number | null;
  };
  stall_markers: StallMarker[];
  auto_captured_events: Array<{
    index: number;
    trigger: string;
    duration_seconds?: number | null;
    sample_count: number;
    session_id?: number | null;
  }>;
}

export interface DtcDiffItem {
  code: string;
  description: string;
}

export interface Mode06DiffRow {
  ecu: string;
  mid: string;
  mid_name: string;
  tid: string;
  uasid: string;
  unit: string;
  min: number | null;
  max: number | null;
  before_value: number | null;
  after_value: number | null;
  delta_value: number | null;
  before_passed: boolean | null;
  after_passed: boolean | null;
  status_change: "fixed" | "regressed" | "unchanged_pass" | "unchanged_fail" | "added" | "removed";
  before_margin: number | null;
  after_margin: number | null;
  margin_delta: number | null;
}

export interface SensorDiffRow {
  pid: string;
  unit: string;
  before_mean: number | null;
  after_mean: number | null;
  delta_mean: number | null;
  pct_change_mean: number | null;
  before_min: number | null;
  after_min: number | null;
  delta_min: number | null;
  before_max: number | null;
  after_max: number | null;
  delta_max: number | null;
  before_std: number | null;
  after_std: number | null;
  delta_std: number | null;
  before_switches: number | null;
  after_switches: number | null;
  delta_switches: number | null;
  before_amplitude_v: number | null;
  after_amplitude_v: number | null;
  delta_amplitude_v: number | null;
}

export interface DiffPayload {
  found?: boolean;
  error?: string;
  before_meta: {
    id: number;
    kind: string;
    label: string | null;
    vin: string | null;
    created_at: number;
    vehicle?: string | null;
  };
  after_meta: {
    id: number;
    kind: string;
    label: string | null;
    vin: string | null;
    created_at: number;
    vehicle?: string | null;
  };
  same_vin: boolean | null;
  vin_mismatch_warning: boolean;
  dtcs: {
    available: boolean;
    totals: { resolved: number; new: number; persisting: number };
    stored: { resolved: DtcDiffItem[]; new: DtcDiffItem[]; persisting: DtcDiffItem[] };
    pending: { resolved: DtcDiffItem[]; new: DtcDiffItem[]; persisting: DtcDiffItem[] };
    permanent: { resolved: DtcDiffItem[]; new: DtcDiffItem[]; persisting: DtcDiffItem[] };
  };
  mode06: {
    available: boolean;
    fixed_count: number;
    regressed_count: number;
    rows: Mode06DiffRow[];
  };
  sensors: SensorDiffRow[];
  readiness: {
    available: boolean;
    mil_before: boolean | null;
    mil_after: boolean | null;
    became_complete: string[];
    became_incomplete: string[];
  };
  highlights: string[];
}

export interface DashboardBootstrap {
  initial_view: ViewName;
  live: LivePayload;
  recent_sessions: SessionSummaryItem[];
  initial_correlation: CorrelationPayload | null;
  initial_diff: DiffPayload | null;
  selected_trace_session_id: number | null;
  selected_before_session_id: number | null;
  selected_after_session_id: number | null;
}
