import type { SeriesPoint, StallMarker } from "./types.js";

export const SERIES_COLORS = [
  "var(--series-1, #2563eb)",
  "var(--series-2, #ea580c)",
  "var(--series-3, #16a34a)",
  "var(--series-4, #9333ea)",
  "var(--series-5, #0891b2)",
  "var(--series-6, #dc2626)",
];

const SVG_NS = "http://www.w3.org/2000/svg";

function svgEl<K extends keyof SVGElementTagNameMap>(
  tag: K,
  attrs: Record<string, string | number> = {},
): SVGElementTagNameMap[K] {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) {
    el.setAttribute(k, String(v));
  }
  return el;
}

export interface GaugeConfig {
  id: string;
  label: string;
  value: number | null;
  unit: string;
  min: number;
  max: number;
  decimals?: number;
  warnLow?: number;
  warnHigh?: number;
  dangerLow?: number;
  dangerHigh?: number;
}

export function renderGaugeCard(cfg: GaugeConfig): HTMLElement {
  const card = document.createElement("div");
  card.className = "gauge-card";

  const svg = svgEl("svg", {
    viewBox: "0 0 100 62",
    class: "gauge-svg",
    "aria-label": cfg.label,
  });

  const cx = 50;
  const cy = 50;
  const r = 38;
  const startAngle = Math.PI;
  const endAngle = 0;

  const arcPoint = (angle: number) => ({
    x: cx + r * Math.cos(angle),
    y: cy - r * Math.sin(angle),
  });

  const p0 = arcPoint(startAngle);
  const p1 = arcPoint(endAngle);
  const trackD = `M ${p0.x.toFixed(2)} ${p0.y.toFixed(2)} A ${r} ${r} 0 0 1 ${p1.x.toFixed(2)} ${p1.y.toFixed(2)}`;
  svg.appendChild(
    svgEl("path", {
      d: trackD,
      fill: "none",
      stroke: "var(--border-primary, #d6dce5)",
      "stroke-width": 8,
      "stroke-linecap": "round",
    }),
  );

  let strokeColor = "var(--accent, #2563eb)";
  let ratio = 0;
  if (cfg.value !== null && Number.isFinite(cfg.value)) {
    ratio = Math.max(0, Math.min(1, (cfg.value - cfg.min) / Math.max(1e-6, cfg.max - cfg.min)));
    if (
      (cfg.dangerLow !== undefined && cfg.value <= cfg.dangerLow) ||
      (cfg.dangerHigh !== undefined && cfg.value >= cfg.dangerHigh)
    ) {
      strokeColor = "var(--text-danger, #b91c1c)";
    } else if (
      (cfg.warnLow !== undefined && cfg.value <= cfg.warnLow) ||
      (cfg.warnHigh !== undefined && cfg.value >= cfg.warnHigh)
    ) {
      strokeColor = "var(--text-warning, #b45309)";
    } else {
      strokeColor = "var(--text-success, #15803d)";
    }

    const angle = startAngle - ratio * Math.PI;
    const pv = arcPoint(angle);
    const valD = `M ${p0.x.toFixed(2)} ${p0.y.toFixed(2)} A ${r} ${r} 0 0 1 ${pv.x.toFixed(2)} ${pv.y.toFixed(2)}`;
    svg.appendChild(
      svgEl("path", {
        d: valD,
        fill: "none",
        stroke: strokeColor,
        "stroke-width": 8,
        "stroke-linecap": "round",
      }),
    );
  }

  const valDiv = document.createElement("div");
  valDiv.className = "gauge-value";
  const decimals = cfg.decimals ?? 0;
  const textNum = cfg.value !== null && Number.isFinite(cfg.value) ? cfg.value.toFixed(decimals) : "—";
  valDiv.textContent = textNum;
  if (cfg.unit) {
    const unitSpan = document.createElement("span");
    unitSpan.className = "gauge-unit";
    unitSpan.textContent = cfg.unit;
    valDiv.appendChild(unitSpan);
  }

  const labelDiv = document.createElement("div");
  labelDiv.className = "gauge-label";
  labelDiv.textContent = cfg.label;

  card.appendChild(svg);
  card.appendChild(valDiv);
  card.appendChild(labelDiv);
  return card;
}

export interface ChartSeries {
  id: string;
  label: string;
  unit: string;
  color: string;
  points: SeriesPoint[];
  axis?: "left" | "right";
  visible?: boolean;
}

export interface ReferenceLine {
  y: number;
  label: string;
  axis?: "left" | "right";
  color?: string;
}

export interface WaveformChartConfig {
  series: ChartSeries[];
  referenceLines?: ReferenceLine[];
  stallMarkers?: StallMarker[];
  height?: number;
  leftUnit?: string;
  rightUnit?: string;
  onToggleSeries?: (id: string) => void;
  showLegend?: boolean;
}

function niceBounds(values: number[], fallbackMin = 0, fallbackMax = 1): [number, number] {
  if (!values.length) return [fallbackMin, fallbackMax];
  let lo = Math.min(...values);
  let hi = Math.max(...values);
  if (!Number.isFinite(lo) || !Number.isFinite(hi)) return [fallbackMin, fallbackMax];
  if (Math.abs(hi - lo) < 1e-6) {
    const pad = Math.max(0.5, Math.abs(lo) * 0.15);
    return [lo - pad, hi + pad];
  }
  const pad = (hi - lo) * 0.08;
  return [lo - pad, hi + pad];
}

function formatAxisTick(v: number): string {
  const abs = Math.abs(v);
  if (abs >= 100) return v.toFixed(0);
  if (abs >= 10) return v.toFixed(1);
  return v.toFixed(2);
}

export function renderWaveformChart(container: HTMLElement, cfg: WaveformChartConfig): void {
  container.innerHTML = "";
  const visibleSeries = cfg.series.filter((s) => s.visible !== false && s.points.length > 0);

  if (cfg.showLegend !== false && cfg.series.length > 0) {
    const chipRow = document.createElement("div");
    chipRow.className = "chip-row";
    for (const s of cfg.series) {
      const chip = document.createElement("button");
      chip.type = "button";
      const isVisible = s.visible !== false;
      chip.className = isVisible ? "chip active" : "chip";
      const dot = document.createElement("span");
      dot.className = "chip-dot";
      dot.style.background = isVisible ? s.color : "var(--border-primary)";
      chip.appendChild(dot);
      const axisTag = s.axis === "right" ? " (R)" : "";
      const txt = document.createTextNode(`${s.label}${s.unit ? ` [${s.unit}]` : ""}${axisTag}`);
      chip.appendChild(txt);
      if (cfg.onToggleSeries) {
        chip.addEventListener("click", () => cfg.onToggleSeries?.(s.id));
      }
      chipRow.appendChild(chip);
    }
    container.appendChild(chipRow);
  }

  if (!visibleSeries.length) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent = "No sample data available for the selected channels.";
    container.appendChild(empty);
    return;
  }

  const leftSeries = visibleSeries.filter((s) => s.axis !== "right");
  const rightSeries = visibleSeries.filter((s) => s.axis === "right");
  const hasRight = rightSeries.length > 0;

  const width = 760;
  const height = cfg.height ?? 230;
  const padL = 52;
  const padR = hasRight ? 54 : 18;
  const padT = 14;
  const padB = 26;
  const plotW = width - padL - padR;
  const plotH = height - padT - padB;

  const allTs: number[] = [];
  const leftVals: number[] = [];
  const rightVals: number[] = [];
  for (const s of leftSeries) {
    for (const p of s.points) {
      allTs.push(p.t);
      leftVals.push(p.v);
    }
  }
  for (const s of rightSeries) {
    for (const p of s.points) {
      allTs.push(p.t);
      rightVals.push(p.v);
    }
  }
  for (const ref of cfg.referenceLines ?? []) {
    if (ref.axis === "right") {
      if (hasRight) rightVals.push(ref.y);
    } else if (leftSeries.length > 0) {
      leftVals.push(ref.y);
    }
  }

  const tMin = Math.min(...allTs);
  let tMax = Math.max(...allTs);
  if (tMax - tMin < 1e-6) tMax = tMin + 1;

  const [lMin, lMax] = niceBounds(leftVals);
  const [rMin, rMax] = niceBounds(rightVals);

  const xOf = (t: number) => padL + ((t - tMin) / (tMax - tMin)) * plotW;
  const yLeft = (v: number) => padT + plotH - ((v - lMin) / Math.max(1e-6, lMax - lMin)) * plotH;
  const yRight = (v: number) => padT + plotH - ((v - rMin) / Math.max(1e-6, rMax - rMin)) * plotH;

  const wrap = document.createElement("div");
  wrap.className = "chart-wrap";

  const svg = svgEl("svg", {
    viewBox: `0 0 ${width} ${height}`,
    class: "chart-svg",
    style: `height:${height}px`,
  });

  // Grid lines & Y axis labels
  const gridSteps = 4;
  for (let i = 0; i <= gridSteps; i++) {
    const frac = i / gridSteps;
    const y = padT + plotH - frac * plotH;
    svg.appendChild(
      svgEl("line", {
        x1: padL,
        y1: y,
        x2: padL + plotW,
        y2: y,
        stroke: "var(--border-secondary, #e5e9f0)",
        "stroke-width": 1,
      }),
    );

    if (leftSeries.length > 0) {
      const lv = lMin + frac * (lMax - lMin);
      const lt = svgEl("text", {
        x: padL - 6,
        y: y + 3.5,
        "text-anchor": "end",
        "font-size": 10,
        fill: "var(--text-tertiary, #6b7280)",
      });
      lt.textContent = formatAxisTick(lv);
      svg.appendChild(lt);
    }

    if (hasRight) {
      const rv = rMin + frac * (rMax - rMin);
      const rt = svgEl("text", {
        x: padL + plotW + 6,
        y: y + 3.5,
        "text-anchor": "start",
        "font-size": 10,
        fill: "var(--text-tertiary, #6b7280)",
      });
      rt.textContent = formatAxisTick(rv);
      svg.appendChild(rt);
    }
  }

  // X axis labels
  for (let i = 0; i <= 5; i++) {
    const frac = i / 5;
    const tv = tMin + frac * (tMax - tMin);
    const x = xOf(tv);
    const xt = svgEl("text", {
      x,
      y: height - 6,
      "text-anchor": i === 0 ? "start" : i === 5 ? "end" : "middle",
      "font-size": 10,
      fill: "var(--text-tertiary, #6b7280)",
    });
    xt.textContent = `${tv.toFixed(tv >= 100 ? 0 : 1)}s`;
    svg.appendChild(xt);
  }

  // Auto-stall freeze bands & markers
  for (const m of cfg.stallMarkers ?? []) {
    const xPre = Math.max(padL, Math.min(padL + plotW, xOf(m.pre_stall_start_t)));
    const xDrop = Math.max(padL, Math.min(padL + plotW, xOf(m.stall_drop_t)));
    const xPost = Math.max(padL, Math.min(padL + plotW, xOf(m.post_stall_end_t)));

    if (xDrop > xPre) {
      svg.appendChild(
        svgEl("rect", {
          x: xPre,
          y: padT,
          width: xDrop - xPre,
          height: plotH,
          fill: "var(--text-warning, #b45309)",
          opacity: 0.11,
        }),
      );
    }
    if (xPost > xDrop) {
      svg.appendChild(
        svgEl("rect", {
          x: xDrop,
          y: padT,
          width: xPost - xDrop,
          height: plotH,
          fill: "var(--text-danger, #b91c1c)",
          opacity: 0.1,
        }),
      );
    }
    svg.appendChild(
      svgEl("line", {
        x1: xDrop,
        y1: padT,
        x2: xDrop,
        y2: padT + plotH,
        stroke: "var(--text-danger, #b91c1c)",
        "stroke-width": 1.6,
        "stroke-dasharray": "4,3",
      }),
    );
    const lbl = svgEl("text", {
      x: Math.min(padL + plotW - 36, Math.max(padL + 2, xDrop + 3)),
      y: padT + 11,
      "font-size": 9.5,
      "font-weight": 700,
      fill: "var(--text-danger, #b91c1c)",
    });
    lbl.textContent = "STALL";
    svg.appendChild(lbl);
  }

  // Reference lines (e.g., 0.45V O2 threshold)
  for (const ref of cfg.referenceLines ?? []) {
    const useRight = ref.axis === "right";
    if (useRight && !hasRight) continue;
    if (!useRight && !leftSeries.length) continue;
    const ry = useRight ? yRight(ref.y) : yLeft(ref.y);
    if (ry < padT - 2 || ry > padT + plotH + 2) continue;
    svg.appendChild(
      svgEl("line", {
        x1: padL,
        y1: ry,
        x2: padL + plotW,
        y2: ry,
        stroke: ref.color ?? "var(--text-tertiary, #6b7280)",
        "stroke-width": 1.1,
        "stroke-dasharray": "5,4",
      }),
    );
    const rt = svgEl("text", {
      x: useRight ? padL + plotW - 4 : padL + 4,
      y: ry - 3,
      "text-anchor": useRight ? "end" : "start",
      "font-size": 9.5,
      fill: ref.color ?? "var(--text-secondary, #4b5563)",
    });
    rt.textContent = ref.label;
    svg.appendChild(rt);
  }

  // Plot polylines
  for (const s of visibleSeries) {
    const yFn = s.axis === "right" ? yRight : yLeft;
    const coords = s.points.map((p) => `${xOf(p.t).toFixed(1)},${yFn(p.v).toFixed(1)}`).join(" ");
    svg.appendChild(
      svgEl("polyline", {
        fill: "none",
        stroke: s.color,
        "stroke-width": 1.9,
        "stroke-linejoin": "round",
        "stroke-linecap": "round",
        points: coords,
      }),
    );
  }

  // Interactive crosshair & tooltip
  const crosshair = svgEl("line", {
    x1: padL,
    y1: padT,
    x2: padL,
    y2: padT + plotH,
    stroke: "var(--text-secondary, #4b5563)",
    "stroke-width": 1,
    "stroke-dasharray": "3,3",
    visibility: "hidden",
  });
  svg.appendChild(crosshair);

  const tooltip = document.createElement("div");
  tooltip.className = "chart-tooltip hidden";

  const overlay = svgEl("rect", {
    x: padL,
    y: padT,
    width: plotW,
    height: plotH,
    fill: "transparent",
    style: "cursor:crosshair",
  });

  overlay.addEventListener("pointermove", (ev: PointerEvent) => {
    const rect = svg.getBoundingClientRect();
    const relX = ((ev.clientX - rect.left) / Math.max(1, rect.width)) * width;
    const clampedX = Math.max(padL, Math.min(padL + plotW, relX));
    const targetT = tMin + ((clampedX - padL) / plotW) * (tMax - tMin);

    crosshair.setAttribute("x1", clampedX.toFixed(1));
    crosshair.setAttribute("x2", clampedX.toFixed(1));
    crosshair.setAttribute("visibility", "visible");

    tooltip.innerHTML = "";
    const head = document.createElement("div");
    head.style.fontWeight = "700";
    head.style.marginBottom = "3px";
    head.textContent = `t = ${targetT.toFixed(2)}s`;
    tooltip.appendChild(head);

    for (const s of visibleSeries) {
      let best = s.points[0];
      let bestDist = Math.abs(best.t - targetT);
      for (let i = 1; i < s.points.length; i++) {
        const d = Math.abs(s.points[i].t - targetT);
        if (d < bestDist) {
          bestDist = d;
          best = s.points[i];
        }
      }
      const row = document.createElement("div");
      row.className = "tooltip-row";
      const nameSpan = document.createElement("span");
      nameSpan.style.color = s.color;
      nameSpan.textContent = s.label;
      const valSpan = document.createElement("span");
      valSpan.textContent = `${best.v.toFixed(Math.abs(best.v) >= 100 ? 0 : 2)}${s.unit ? ` ${s.unit}` : ""}`;
      row.appendChild(nameSpan);
      row.appendChild(valSpan);
      tooltip.appendChild(row);
    }

    tooltip.classList.remove("hidden");
    const tipLeft = ev.clientX - rect.left + 14;
    const wrapW = wrap.clientWidth;
    if (tipLeft + 150 > wrapW) {
      tooltip.style.left = `${Math.max(6, ev.clientX - rect.left - 154)}px`;
    } else {
      tooltip.style.left = `${tipLeft}px`;
    }
    tooltip.style.top = "10px";
  });

  overlay.addEventListener("pointerleave", () => {
    crosshair.setAttribute("visibility", "hidden");
    tooltip.classList.add("hidden");
  });

  svg.appendChild(overlay);
  wrap.appendChild(svg);
  wrap.appendChild(tooltip);
  container.appendChild(wrap);
}
