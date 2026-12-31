import { renderWaveformChart, SERIES_COLORS, type ChartSeries, type ReferenceLine } from "../charts.js";
import type { CorrelationPayload, O2BankMetrics, SessionSummaryItem } from "../types.js";

export type CorrelationMode = "o2" | "evap" | "custom";

export interface CorrelationViewState {
  data: CorrelationPayload | null;
  traces: SessionSummaryItem[];
  selectedSessionId: number | null; // null = live watch buffer
  mode: CorrelationMode;
  loading: boolean;
  error: string | null;
  hiddenPids: Set<string>;
}

export interface CorrelationViewCallbacks {
  onSelectSource: (sessionId: number | null) => void;
  onRefresh: () => void;
}

function assessmentBadge(assessment: string): { cls: string; text: string } {
  switch (assessment) {
    case "healthy_steady_downstream":
      return { cls: "badge badge-success", text: "Steady Downstream (Healthy)" };
    case "moderate_downstream_activity":
      return { cls: "badge badge-warning", text: "Moderate Activity" };
    case "high_downstream_mirroring":
      return { cls: "badge badge-danger", text: "High Mirroring" };
    default:
      return { cls: "badge badge-neutral", text: "Insufficient Data" };
  }
}

function renderO2BankCard(title: string, bank: O2BankMetrics): HTMLElement {
  const card = document.createElement("div");
  card.className = "kpi-card";

  const head = document.createElement("div");
  head.style.display = "flex";
  head.style.justifyContent = "space-between";
  head.style.alignItems = "center";
  head.style.gap = "6px";
  head.style.marginBottom = "6px";

  const label = document.createElement("strong");
  label.textContent = title;
  head.appendChild(label);

  const badgeInfo = assessmentBadge(bank.assessment);
  const badge = document.createElement("span");
  badge.className = badgeInfo.cls;
  badge.textContent = badgeInfo.text;
  head.appendChild(badge);
  card.appendChild(head);

  const lines: string[] = [];
  if (bank.upstream_pid && bank.upstream) {
    const sw = bank.upstream["switches_across_0_45v"];
    const amp = bank.upstream["amplitude"];
    lines.push(
      `Upstream ${bank.upstream_pid}: amp=${typeof amp === "number" ? amp.toFixed(3) : "—"}` +
        (typeof sw === "number" ? `, switches=${sw}` : ""),
    );
  }
  if (bank.downstream_pid && bank.downstream) {
    const sw = bank.downstream["switches_across_0_45v"];
    const amp = bank.downstream["amplitude"];
    lines.push(
      `Downstream ${bank.downstream_pid}: amp=${typeof amp === "number" ? amp.toFixed(3) : "—"} V` +
        (typeof sw === "number" ? `, switches=${sw}` : ""),
    );
  }
  if (bank.amplitude_ratio_s2_to_s1 !== null) {
    lines.push(`S2/S1 amplitude ratio: ${bank.amplitude_ratio_s2_to_s1.toFixed(3)}`);
  }
  if (bank.switch_ratio_s2_to_s1 !== null) {
    lines.push(`S2/S1 switch ratio: ${bank.switch_ratio_s2_to_s1.toFixed(3)}`);
  }

  for (const line of lines) {
    const row = document.createElement("div");
    row.className = "kpi-sub mono";
    row.textContent = line;
    card.appendChild(row);
  }
  return card;
}

function fmtOpt(v: number | null | undefined, suffix = "", digits = 3): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  return `${v.toFixed(digits)}${suffix}`;
}

export function renderCorrelationView(
  root: HTMLElement,
  state: CorrelationViewState,
  cb: CorrelationViewCallbacks,
): void {
  root.innerHTML = "";

  const card = document.createElement("div");
  card.className = "card";

  const header = document.createElement("div");
  header.className = "card-header";
  const titleWrap = document.createElement("div");
  const title = document.createElement("h2");
  title.className = "card-title";
  title.textContent = "Correlation Plots";
  titleWrap.appendChild(title);
  const sub = document.createElement("div");
  sub.className = "card-subtitle";
  sub.textContent = "Overlay O2/catalyst switching or EVAP purge vs vapor pressure & fuel trims.";
  titleWrap.appendChild(sub);
  header.appendChild(titleWrap);

  const controls = document.createElement("div");
  controls.className = "toolbar";

  const select = document.createElement("select");
  select.setAttribute("aria-label", "Trace source");
  const liveOpt = document.createElement("option");
  liveOpt.value = "live";
  liveOpt.textContent = "Live Watch Buffer";
  if (state.selectedSessionId === null) liveOpt.selected = true;
  select.appendChild(liveOpt);

  for (const tr of state.traces) {
    const opt = document.createElement("option");
    opt.value = String(tr.id);
    const label = tr.label || `Trace #${tr.id}`;
    const count = tr.preview.sample_count ? ` (${tr.preview.sample_count} pts)` : "";
    opt.textContent = `#${tr.id} · ${label}${count}`;
    if (state.selectedSessionId === tr.id) opt.selected = true;
    select.appendChild(opt);
  }
  select.addEventListener("change", () => {
    const val = select.value;
    cb.onSelectSource(val === "live" ? null : Number(val));
  });
  controls.appendChild(select);

  const subTabs = document.createElement("div");
  subTabs.className = "sub-tabs";
  const modes: Array<{ key: CorrelationMode; label: string }> = [
    { key: "o2", label: "O2 / Catalyst" },
    { key: "evap", label: "EVAP & Trims" },
    { key: "custom", label: "Custom" },
  ];
  for (const m of modes) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = state.mode === m.key ? "sub-tab active" : "sub-tab";
    btn.textContent = m.label;
    btn.addEventListener("click", () => {
      state.mode = m.key;
      renderCorrelationView(root, state, cb);
    });
    subTabs.appendChild(btn);
  }
  controls.appendChild(subTabs);

  const refreshBtn = document.createElement("button");
  refreshBtn.type = "button";
  refreshBtn.className = "btn btn-sm";
  refreshBtn.textContent = state.loading ? "Loading…" : "Reload";
  refreshBtn.disabled = state.loading;
  refreshBtn.addEventListener("click", cb.onRefresh);
  controls.appendChild(refreshBtn);

  header.appendChild(controls);
  card.appendChild(header);

  if (state.error) {
    const err = document.createElement("div");
    err.className = "banner banner-danger";
    err.textContent = state.error;
    card.appendChild(err);
  }

  const data = state.data;
  if (!data || data.sample_count === 0) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    const t = document.createElement("div");
    t.className = "empty-title";
    t.textContent = state.loading ? "Loading correlation data…" : "No trace samples selected";
    empty.appendChild(t);
    const p = document.createElement("div");
    p.textContent = "Record a trace with obd_record_trace, start a rolling watch, or pick a saved trace above.";
    empty.appendChild(p);
    card.appendChild(empty);
    root.appendChild(card);
    return;
  }

  // Meta strip
  const meta = document.createElement("div");
  meta.className = "meta-strip";
  const countBadge = document.createElement("span");
  countBadge.className = "badge badge-neutral";
  countBadge.textContent = data.downsampled
    ? `${data.returned_sample_count} / ${data.sample_count} samples (extrema-preserving)`
    : `${data.sample_count} samples`;
  meta.appendChild(countBadge);
  if (data.stall_markers.length > 0) {
    const sb = document.createElement("span");
    sb.className = "badge badge-warning";
    sb.textContent = `${data.stall_markers.length} stall marker(s)`;
    meta.appendChild(sb);
  }
  card.appendChild(meta);

  if (state.mode === "o2") {
    const o2 = data.o2_catalyst;
    if (o2.available) {
      const bankGrid = document.createElement("div");
      bankGrid.className = "two-col";
      bankGrid.style.marginBottom = "10px";
      if (o2.banks["bank1"]) {
        bankGrid.appendChild(renderO2BankCard("Bank 1", o2.banks["bank1"]));
      }
      if (o2.banks["bank2"]) {
        bankGrid.appendChild(renderO2BankCard("Bank 2", o2.banks["bank2"]));
      }
      card.appendChild(bankGrid);

      const o2Series: ChartSeries[] = [];
      const refLines: ReferenceLine[] = [];
      let hasWideband = false;
      const pushPid = (pid: string, color: string, axis: "left" | "right" = "left") => {
        const s = data.series[pid];
        if (!s || !s.points.length) return;
        o2Series.push({
          id: pid,
          label: pid,
          unit: s.unit,
          color,
          points: s.points,
          axis,
          visible: !state.hiddenPids.has(pid),
        });
      };

      pushPid("O2_B1S1", SERIES_COLORS[0], "left");
      pushPid("O2_B1S2", SERIES_COLORS[1], "left");
      pushPid("O2_B2S1", SERIES_COLORS[2], "left");
      pushPid("O2_B2S2", SERIES_COLORS[3], "left");

      for (const wb of ["AF_B1S1", "AF_B2S1", "AF_B1S1_CURRENT", "AF_B2S1_CURRENT"]) {
        if (data.series[wb]?.points.length) {
          hasWideband = true;
          pushPid(wb, wb.includes("B1") ? SERIES_COLORS[4] : SERIES_COLORS[5], "right");
        }
      }

      if (o2Series.some((s) => s.axis === "left")) {
        refLines.push({
          y: o2.threshold_v,
          label: `${o2.threshold_v}V threshold`,
          axis: "left",
          color: "var(--text-warning)",
        });
      }
      if (hasWideband) {
        refLines.push({
          y: 1.0,
          label: "λ = 1.0",
          axis: "right",
          color: "var(--text-info)",
        });
      }

      const chartBox = document.createElement("div");
      renderWaveformChart(chartBox, {
        series: o2Series,
        referenceLines: refLines,
        stallMarkers: data.stall_markers,
        height: 250,
        onToggleSeries: (pid) => {
          if (state.hiddenPids.has(pid)) state.hiddenPids.delete(pid);
          else state.hiddenPids.add(pid);
          renderCorrelationView(root, state, cb);
        },
      });
      card.appendChild(chartBox);
    } else {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent = "This trace does not contain O2 or wideband A/F channels.";
      card.appendChild(empty);
    }
  } else if (state.mode === "evap") {
    const ev = data.evap_fuel_trim;
    if (ev.available) {
      const kpis = document.createElement("div");
      kpis.className = "kpi-grid";
      const items = [
        {
          label: "STFT B1 Δ (Purge On − Off)",
          value: fmtOpt(ev.stft_b1_purge_delta_pct, "%", 2),
          sub: `On: ${fmtOpt(ev.stft_b1_purge_active_mean_pct, "%", 2)} · Off: ${fmtOpt(ev.stft_b1_purge_closed_mean_pct, "%", 2)}`,
        },
        {
          label: "EVAP VP Slope (All)",
          value: fmtOpt(ev.evap_vp_slope_per_s, "/s", 4),
          sub: `Δ ${fmtOpt(ev.evap_vp_delta, "", 2)} (${fmtOpt(ev.evap_vp_min, "", 2)} → ${fmtOpt(ev.evap_vp_max, "", 2)})`,
        },
        {
          label: "EVAP VP Slope (Purge Off)",
          value: fmtOpt(ev.evap_vp_closed_purge_slope_per_s, "/s", 4),
          sub: `${ev.evap_vp_closed_purge_samples ?? 0} contiguous pts`,
        },
        {
          label: "Pearson r (Purge vs STFT B1)",
          value: fmtOpt(ev.purge_stft_b1_r, "", 3),
          sub: `Purge vs VP r: ${fmtOpt(ev.purge_evap_vp_r, "", 3)}`,
        },
      ];
      for (const item of items) {
        const k = document.createElement("div");
        k.className = "kpi-card";
        const l = document.createElement("div");
        l.className = "kpi-label";
        l.textContent = item.label;
        const v = document.createElement("div");
        v.className = "kpi-value";
        v.textContent = item.value;
        const s = document.createElement("div");
        s.className = "kpi-sub";
        s.textContent = item.sub;
        k.appendChild(l);
        k.appendChild(v);
        k.appendChild(s);
        kpis.appendChild(k);
      }
      card.appendChild(kpis);

      const evSeries: ChartSeries[] = [];
      const add = (pid: string, color: string, axis: "left" | "right") => {
        const s = data.series[pid];
        if (!s || !s.points.length) return;
        evSeries.push({
          id: pid,
          label: pid,
          unit: s.unit,
          color,
          points: s.points,
          axis,
          visible: !state.hiddenPids.has(pid),
        });
      };
      add("EVAP_PURGE", SERIES_COLORS[0], "left");
      add("STFT_B1", SERIES_COLORS[1], "left");
      add("STFT_B2", SERIES_COLORS[3], "left");
      add("EVAP_VAPOR_PRESSURE", SERIES_COLORS[2], "right");
      add("RPM", SERIES_COLORS[5], "right");

      const chartBox = document.createElement("div");
      renderWaveformChart(chartBox, {
        series: evSeries,
        referenceLines: [
          { y: 0, label: "0%", axis: "left", color: "var(--text-tertiary)" },
          { y: 0, label: "0 Pa/kPa", axis: "right", color: "var(--text-tertiary)" },
        ],
        stallMarkers: data.stall_markers,
        height: 250,
        onToggleSeries: (pid) => {
          if (state.hiddenPids.has(pid)) state.hiddenPids.delete(pid);
          else state.hiddenPids.add(pid);
          renderCorrelationView(root, state, cb);
        },
      });
      card.appendChild(chartBox);
    } else {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent = "This trace does not contain EVAP_PURGE or EVAP_VAPOR_PRESSURE channels.";
      card.appendChild(empty);
    }
  } else {
    const pids = Object.keys(data.series).sort();
    const customSeries: ChartSeries[] = pids.map((pid, idx) => ({
      id: pid,
      label: pid,
      unit: data.series[pid].unit,
      color: SERIES_COLORS[idx % SERIES_COLORS.length],
      points: data.series[pid].points,
      axis: pid === "RPM" ? "right" : "left",
      visible: !state.hiddenPids.has(pid),
    }));
    const chartBox = document.createElement("div");
    renderWaveformChart(chartBox, {
      series: customSeries,
      stallMarkers: data.stall_markers,
      height: 250,
      onToggleSeries: (pid) => {
        if (state.hiddenPids.has(pid)) state.hiddenPids.delete(pid);
        else state.hiddenPids.add(pid);
        renderCorrelationView(root, state, cb);
      },
    });
    card.appendChild(chartBox);
  }

  root.appendChild(card);
}
