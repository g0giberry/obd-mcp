import { renderGaugeCard, renderWaveformChart, SERIES_COLORS, type ChartSeries } from "../charts.js";
import type { AutoCapturedEvent, LivePayload, SeriesPoint, WatchSample } from "../types.js";

const GAUGE_SPECS: Array<{
  pid: string;
  label: string;
  min: number;
  max: number;
  decimals?: number;
  warnLow?: number;
  warnHigh?: number;
  dangerLow?: number;
  dangerHigh?: number;
}> = [
  { pid: "RPM", label: "RPM", min: 0, max: 6500, decimals: 0, warnHigh: 5000, dangerHigh: 6000 },
  { pid: "COOLANT_TEMP", label: "Coolant", min: -20, max: 120, decimals: 0, warnHigh: 102, dangerHigh: 110 },
  { pid: "MODULE_VOLTAGE", label: "Voltage", min: 9, max: 16, decimals: 2, warnLow: 12.2, dangerLow: 11.6, warnHigh: 14.9, dangerHigh: 15.3 },
  { pid: "SPEED", label: "Speed", min: 0, max: 160, decimals: 0 },
  { pid: "STFT_B1", label: "STFT B1", min: -25, max: 25, decimals: 1, warnLow: -12, warnHigh: 12, dangerLow: -20, dangerHigh: 20 },
  { pid: "LTFT_B1", label: "LTFT B1", min: -25, max: 25, decimals: 1, warnLow: -12, warnHigh: 12, dangerLow: -20, dangerHigh: 20 },
  { pid: "STFT_B2", label: "STFT B2", min: -25, max: 25, decimals: 1, warnLow: -12, warnHigh: 12, dangerLow: -20, dangerHigh: 20 },
  { pid: "LTFT_B2", label: "LTFT B2", min: -25, max: 25, decimals: 1, warnLow: -12, warnHigh: 12, dangerLow: -20, dangerHigh: 20 },
  { pid: "EVAP_VAPOR_PRESSURE", label: "EVAP VP", min: -10, max: 10, decimals: 2 },
  { pid: "EVAP_PURGE", label: "EVAP Purge", min: 0, max: 100, decimals: 1 },
  { pid: "ENGINE_LOAD", label: "Load", min: 0, max: 100, decimals: 1 },
  { pid: "TIMING_ADVANCE", label: "Timing", min: -20, max: 50, decimals: 1 },
];

export interface LiveViewState {
  data: LivePayload | null;
  autoRefresh: boolean;
  pollIdleSensors: boolean;
  selectedEventIndex: number | null; // null = live buffer
  hiddenPids: Set<string>;
}

export interface LiveViewCallbacks {
  onManualRefresh: () => void;
  onToggleAutoRefresh: (enabled: boolean) => void;
  onTogglePollIdle: (enabled: boolean) => void;
  onOpenCorrelation: () => void;
}

function extractNum(raw: unknown): number | null {
  if (typeof raw === "number" && Number.isFinite(raw)) return raw;
  if (raw && typeof raw === "object") {
    const obj = raw as Record<string, unknown>;
    for (const key of ["lambda", "voltage_v", "current_ma", "c", "kmh", "km", "value"]) {
      const v = obj[key];
      if (typeof v === "number" && Number.isFinite(v)) return v;
    }
  }
  return null;
}

function buildSeriesFromSamples(samples: WatchSample[], hiddenPids: Set<string>): ChartSeries[] {
  const pidMap = new Map<string, SeriesPoint[]>();
  for (const s of samples) {
    const t = Number(s.t ?? 0);
    for (const [pid, raw] of Object.entries(s.values ?? {})) {
      const num = extractNum(raw);
      if (num === null) continue;
      let arr = pidMap.get(pid);
      if (!arr) {
        arr = [];
        pidMap.set(pid, arr);
      }
      arr.push({ t, v: Number(num.toFixed(4)) });
    }
  }

  const orderedPids = Array.from(pidMap.keys()).sort();
  return orderedPids.map((pid, idx) => ({
    id: pid,
    label: pid,
    unit: "",
    color: SERIES_COLORS[idx % SERIES_COLORS.length],
    points: pidMap.get(pid) ?? [],
    axis: pid === "RPM" ? "right" : "left",
    visible: !hiddenPids.has(pid),
  }));
}

export function renderLiveView(
  root: HTMLElement,
  state: LiveViewState,
  cb: LiveViewCallbacks,
): void {
  root.innerHTML = "";
  const live = state.data;

  // Connection & controls bar
  const topCard = document.createElement("div");
  topCard.className = "card";
  const header = document.createElement("div");
  header.className = "card-header";

  const leftTitle = document.createElement("div");
  const h = document.createElement("h2");
  h.className = "card-title";
  h.textContent = "Live Telemetry & Rolling Watch";
  leftTitle.appendChild(h);

  const sub = document.createElement("div");
  sub.className = "card-subtitle";
  if (live?.connected) {
    const statusParts: string[] = [`Transport: ${live.status.transport ?? "connected"}`];
    if (live.status.voltage) statusParts.push(`Battery: ${live.status.voltage}`);
    if (live.status.protocol) statusParts.push(String(live.status.protocol));
    if (live.profile?.name) statusParts.push(String(live.profile.name));
    sub.textContent = statusParts.join(" · ");
  } else {
    sub.textContent = "No adapter connected — switch to Correlation Plots or Repair Diff to inspect saved SQLite sessions.";
  }
  leftTitle.appendChild(sub);

  const toolbar = document.createElement("div");
  toolbar.className = "toolbar";

  const watchBadge = document.createElement("span");
  if (live?.watch_status?.watching) {
    watchBadge.className = "badge badge-warning";
    watchBadge.textContent = `WATCH ACTIVE (${live.watch_status.buffered_samples ?? 0} pts)`;
  } else if (live?.connected) {
    watchBadge.className = "badge badge-success";
    watchBadge.textContent = "CONNECTED";
  } else {
    watchBadge.className = "badge badge-neutral";
    watchBadge.textContent = "DISCONNECTED";
  }
  toolbar.appendChild(watchBadge);

  const autoLabel = document.createElement("label");
  autoLabel.className = "toggle-label";
  const autoCheck = document.createElement("input");
  autoCheck.type = "checkbox";
  autoCheck.checked = state.autoRefresh;
  autoCheck.addEventListener("change", () => cb.onToggleAutoRefresh(autoCheck.checked));
  autoLabel.appendChild(autoCheck);
  autoLabel.appendChild(document.createTextNode("Auto-refresh"));
  toolbar.appendChild(autoLabel);

  if (live?.connected && !live?.watch_status?.watching) {
    const idleLabel = document.createElement("label");
    idleLabel.className = "toggle-label";
    const idleCheck = document.createElement("input");
    idleCheck.type = "checkbox";
    idleCheck.checked = state.pollIdleSensors;
    idleCheck.addEventListener("change", () => cb.onTogglePollIdle(idleCheck.checked));
    idleLabel.appendChild(idleCheck);
    idleLabel.appendChild(document.createTextNode("Poll sensors"));
    toolbar.appendChild(idleLabel);
  }

  const refreshBtn = document.createElement("button");
  refreshBtn.type = "button";
  refreshBtn.className = "btn btn-sm";
  refreshBtn.textContent = "Refresh";
  refreshBtn.addEventListener("click", cb.onManualRefresh);
  toolbar.appendChild(refreshBtn);

  header.appendChild(leftTitle);
  header.appendChild(toolbar);
  topCard.appendChild(header);

  if (live?.error) {
    const errBanner = document.createElement("div");
    errBanner.className = "banner banner-danger";
    errBanner.textContent = `Live poll error: ${live.error}`;
    topCard.appendChild(errBanner);
  }

  // Gauges grid
  const gauges = live?.gauges ?? {};
  const activeSpecs = GAUGE_SPECS.filter((spec) => spec.pid in gauges);
  if (activeSpecs.length > 0) {
    const grid = document.createElement("div");
    grid.className = "gauge-grid";
    for (const spec of activeSpecs) {
      const reading = gauges[spec.pid];
      grid.appendChild(
        renderGaugeCard({
          id: spec.pid,
          label: spec.label,
          value: reading?.value ?? null,
          unit: reading?.unit ?? "",
          min: spec.min,
          max: spec.max,
          decimals: spec.decimals,
          warnLow: spec.warnLow,
          warnHigh: spec.warnHigh,
          dangerLow: spec.dangerLow,
          dangerHigh: spec.dangerHigh,
        }),
      );
    }
    topCard.appendChild(grid);
  } else if (!live?.connected) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    const t = document.createElement("div");
    t.className = "empty-title";
    t.textContent = "Waiting for an OBD-II connection";
    empty.appendChild(t);
    const p = document.createElement("div");
    p.textContent = "Ask the assistant to connect (e.g. obd_connect with mock, BLE, RFCOMM, serial, or TCP) to stream live gauges and rolling watch waveforms.";
    empty.appendChild(p);
    topCard.appendChild(empty);
  } else {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent = "Connected. Click Refresh, enable Poll sensors, or start a rolling watch buffer to populate gauges.";
    topCard.appendChild(empty);
  }

  root.appendChild(topCard);

  // Rolling watch waveform card
  const watchCard = document.createElement("div");
  watchCard.className = "card";
  const wh = document.createElement("div");
  wh.className = "card-header";
  const wt = document.createElement("h3");
  wt.className = "card-title";
  wt.textContent = "Rolling Watch Waveform & Stall Events";
  wh.appendChild(wt);

  const wActions = document.createElement("div");
  wActions.className = "toolbar";
  const hasWatchSamples = (live?.watch_buffer?.samples?.length ?? 0) > 0;
  if (hasWatchSamples) {
    const corrBtn = document.createElement("button");
    corrBtn.type = "button";
    corrBtn.className = "btn btn-sm btn-secondary";
    corrBtn.textContent = "Analyze Correlation →";
    corrBtn.addEventListener("click", cb.onOpenCorrelation);
    wActions.appendChild(corrBtn);
  }
  wh.appendChild(wActions);
  watchCard.appendChild(wh);

  const events: AutoCapturedEvent[] = live?.auto_captured_events ?? [];
  if (events.length > 0) {
    const evTabs = document.createElement("div");
    evTabs.className = "event-tabs";
    const liveBtn = document.createElement("button");
    liveBtn.type = "button";
    liveBtn.className = state.selectedEventIndex === null ? "btn btn-sm btn-active" : "btn btn-sm";
    liveBtn.textContent = "Live Buffer";
    liveBtn.addEventListener("click", () => {
      state.selectedEventIndex = null;
      renderLiveView(root, state, cb);
    });
    evTabs.appendChild(liveBtn);

    events.forEach((ev, idx) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = state.selectedEventIndex === idx ? "btn btn-sm btn-active" : "btn btn-sm";
      btn.textContent = `Stall Freeze #${idx + 1} (${ev.sample_count} pts)`;
      btn.addEventListener("click", () => {
        state.selectedEventIndex = idx;
        renderLiveView(root, state, cb);
      });
      evTabs.appendChild(btn);
    });
    watchCard.appendChild(evTabs);
  }

  const activeSamples =
    state.selectedEventIndex !== null && events[state.selectedEventIndex]
      ? events[state.selectedEventIndex].samples ?? []
      : live?.watch_buffer?.samples ?? [];
  const activeMarkers =
    state.selectedEventIndex !== null && events[state.selectedEventIndex]
      ? events[state.selectedEventIndex].stall_markers ?? []
      : live?.stall_markers ?? [];

  if (activeSamples.length > 0) {
    if (activeMarkers.length > 0) {
      const markerBanner = document.createElement("div");
      markerBanner.className = "banner banner-warning";
      markerBanner.textContent =
        `${activeMarkers.length} auto-stall event(s) detected — ` +
        activeMarkers
          .map(
            (m) =>
              `drop @ ${m.stall_drop_t.toFixed(1)}s` +
              (m.pre_stall_mean_rpm !== null ? ` (pre ${m.pre_stall_mean_rpm} rpm)` : "") +
              (m.min_voltage_v !== null ? `, min ${m.min_voltage_v}V` : ""),
          )
          .join(" · ");
      watchCard.appendChild(markerBanner);
    }

    const chartBox = document.createElement("div");
    const series = buildSeriesFromSamples(activeSamples, state.hiddenPids);
    renderWaveformChart(chartBox, {
      series,
      stallMarkers: activeMarkers,
      height: 240,
      onToggleSeries: (pid) => {
        if (state.hiddenPids.has(pid)) {
          state.hiddenPids.delete(pid);
        } else {
          state.hiddenPids.add(pid);
        }
        renderLiveView(root, state, cb);
      },
    });
    watchCard.appendChild(chartBox);
  } else {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent =
      "No rolling watch samples buffered yet. Start a watch via obd_start_watch to see live waveforms and auto-stall freeze events.";
    watchCard.appendChild(empty);
  }

  root.appendChild(watchCard);
}
