import type { DiffPayload, SessionSummaryItem } from "../types.js";

export interface DiffViewState {
  sessions: SessionSummaryItem[];
  vinFilter: string;
  kindFilter: string;
  beforeId: number | null;
  afterId: number | null;
  diff: DiffPayload | null;
  loading: boolean;
  error: string | null;
}

export interface DiffViewCallbacks {
  onCompare: (beforeId: number, afterId: number) => void;
  onRefreshSessions: () => void;
}

function formatSessionLabel(s: SessionSummaryItem): string {
  const dt = new Date(s.created_at * 1000).toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
  const base = s.label || `${s.kind} #${s.id}`;
  const vinTag = s.vin ? ` · ${s.vin.slice(-6)}` : "";
  return `#${s.id} [${s.kind}] ${base}${vinTag} (${dt})`;
}

function fmtNum(v: number | null | undefined, digits = 3): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  return v.toFixed(digits);
}

function fmtDelta(v: number | null | undefined, digits = 3): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  const sign = v > 0 ? "+" : "";
  return `${sign}${v.toFixed(digits)}`;
}

export function renderDiffView(
  root: HTMLElement,
  state: DiffViewState,
  cb: DiffViewCallbacks,
): void {
  root.innerHTML = "";

  const uniqueVins = Array.from(
    new Set(state.sessions.map((s) => s.vin).filter((v): v is string => Boolean(v))),
  ).sort();

  const filtered = state.sessions.filter((s) => {
    if (state.vinFilter && s.vin !== state.vinFilter) return false;
    if (state.kindFilter && s.kind !== state.kindFilter) return false;
    return true;
  });

  // Selector card
  const picker = document.createElement("div");
  picker.className = "card";
  const ph = document.createElement("div");
  ph.className = "card-header";
  const pt = document.createElement("h2");
  pt.className = "card-title";
  pt.textContent = "Before / After Repair Diff";
  ph.appendChild(pt);

  const refreshBtn = document.createElement("button");
  refreshBtn.type = "button";
  refreshBtn.className = "btn btn-sm";
  refreshBtn.textContent = "Refresh List";
  refreshBtn.addEventListener("click", cb.onRefreshSessions);
  ph.appendChild(refreshBtn);
  picker.appendChild(ph);

  const filters = document.createElement("div");
  filters.className = "toolbar";
  filters.style.marginBottom = "8px";

  const vinGroup = document.createElement("div");
  vinGroup.className = "control-group";
  const vinLbl = document.createElement("label");
  vinLbl.className = "control-label";
  vinLbl.textContent = "VIN Filter";
  const vinSel = document.createElement("select");
  const allVin = document.createElement("option");
  allVin.value = "";
  allVin.textContent = "All VINs";
  vinSel.appendChild(allVin);
  for (const v of uniqueVins) {
    const opt = document.createElement("option");
    opt.value = v;
    opt.textContent = v;
    if (state.vinFilter === v) opt.selected = true;
    vinSel.appendChild(opt);
  }
  vinSel.addEventListener("change", () => {
    state.vinFilter = vinSel.value;
    renderDiffView(root, state, cb);
  });
  vinGroup.appendChild(vinLbl);
  vinGroup.appendChild(vinSel);
  filters.appendChild(vinGroup);

  const kindGroup = document.createElement("div");
  kindGroup.className = "control-group";
  const kindLbl = document.createElement("label");
  kindLbl.className = "control-label";
  kindLbl.textContent = "Session Kind";
  const kindSel = document.createElement("select");
  for (const k of ["", "snapshot", "mode06", "trace"]) {
    const opt = document.createElement("option");
    opt.value = k;
    opt.textContent = k === "" ? "All kinds" : k;
    if (state.kindFilter === k) opt.selected = true;
    kindSel.appendChild(opt);
  }
  kindSel.addEventListener("change", () => {
    state.kindFilter = kindSel.value;
    renderDiffView(root, state, cb);
  });
  kindGroup.appendChild(kindLbl);
  kindGroup.appendChild(kindSel);
  filters.appendChild(kindGroup);
  picker.appendChild(filters);

  const row = document.createElement("div");
  row.className = "toolbar";

  const makeSessionSelect = (labelText: string, selected: number | null, onChange: (id: number | null) => void) => {
    const grp = document.createElement("div");
    grp.className = "control-group grow";
    const lbl = document.createElement("label");
    lbl.className = "control-label";
    lbl.textContent = labelText;
    const sel = document.createElement("select");
    const placeholder = document.createElement("option");
    placeholder.value = "";
    placeholder.textContent = filtered.length ? "Select session…" : "No matching sessions";
    sel.appendChild(placeholder);
    for (const s of filtered) {
      const opt = document.createElement("option");
      opt.value = String(s.id);
      opt.textContent = formatSessionLabel(s);
      if (selected === s.id) opt.selected = true;
      sel.appendChild(opt);
    }
    sel.addEventListener("change", () => {
      onChange(sel.value ? Number(sel.value) : null);
    });
    grp.appendChild(lbl);
    grp.appendChild(sel);
    return grp;
  };

  row.appendChild(
    makeSessionSelect("Before Session", state.beforeId, (id) => {
      state.beforeId = id;
    }),
  );
  row.appendChild(
    makeSessionSelect("After Session", state.afterId, (id) => {
      state.afterId = id;
    }),
  );

  const actionGrp = document.createElement("div");
  actionGrp.style.display = "flex";
  actionGrp.style.gap = "6px";
  actionGrp.style.alignSelf = "flex-end";

  const swapBtn = document.createElement("button");
  swapBtn.type = "button";
  swapBtn.className = "btn btn-sm";
  swapBtn.textContent = "Swap";
  swapBtn.addEventListener("click", () => {
    const tmp = state.beforeId;
    state.beforeId = state.afterId;
    state.afterId = tmp;
    if (state.beforeId !== null && state.afterId !== null) {
      cb.onCompare(state.beforeId, state.afterId);
    } else {
      renderDiffView(root, state, cb);
    }
  });
  actionGrp.appendChild(swapBtn);

  const compareBtn = document.createElement("button");
  compareBtn.type = "button";
  compareBtn.className = "btn btn-sm btn-primary";
  compareBtn.textContent = state.loading ? "Comparing…" : "Compare";
  compareBtn.disabled = state.loading;
  compareBtn.addEventListener("click", () => {
    if (state.beforeId !== null && state.afterId !== null) {
      cb.onCompare(state.beforeId, state.afterId);
    }
  });
  actionGrp.appendChild(compareBtn);

  row.appendChild(actionGrp);
  picker.appendChild(row);
  root.appendChild(picker);

  if (state.error) {
    const err = document.createElement("div");
    err.className = "banner banner-danger";
    err.textContent = state.error;
    root.appendChild(err);
  }

  const diff = state.diff;
  if (!diff) {
    const empty = document.createElement("div");
    empty.className = "card empty-state";
    empty.textContent = "Select a Before and After session above and click Compare.";
    root.appendChild(empty);
    return;
  }

  if (diff.vin_mismatch_warning) {
    const warn = document.createElement("div");
    warn.className = "banner banner-warning";
    warn.textContent = `Cross-VIN warning: comparing ${diff.before_meta.vin ?? "unknown"} against ${diff.after_meta.vin ?? "unknown"}.`;
    root.appendChild(warn);
  }

  if (diff.highlights.length > 0) {
    const hc = document.createElement("div");
    hc.className = "card";
    const hh = document.createElement("h3");
    hh.className = "card-title";
    hh.style.marginBottom = "6px";
    hh.textContent = "Key Changes";
    hc.appendChild(hh);
    const ul = document.createElement("ul");
    ul.className = "highlights-list";
    for (const h of diff.highlights) {
      const li = document.createElement("li");
      li.textContent = h;
      ul.appendChild(li);
    }
    hc.appendChild(ul);
    root.appendChild(hc);
  }

  // DTC Diff
  if (diff.dtcs.available) {
    const dc = document.createElement("div");
    dc.className = "card";
    const dh = document.createElement("div");
    dh.className = "card-header";
    const dt = document.createElement("h3");
    dt.className = "card-title";
    dt.textContent = "Trouble Codes (DTC) Diff";
    dh.appendChild(dt);

    const totals = document.createElement("div");
    totals.className = "toolbar";
    const mkBadge = (cls: string, txt: string) => {
      const sp = document.createElement("span");
      sp.className = cls;
      sp.textContent = txt;
      return sp;
    };
    totals.appendChild(mkBadge("badge badge-success", `${diff.dtcs.totals.resolved} resolved`));
    totals.appendChild(mkBadge("badge badge-danger", `${diff.dtcs.totals.new} new`));
    totals.appendChild(mkBadge("badge badge-warning", `${diff.dtcs.totals.persisting} persisting`));
    dh.appendChild(totals);
    dc.appendChild(dh);

    const groups = document.createElement("div");
    groups.className = "dtc-groups";
    for (const bucketName of ["stored", "pending", "permanent"] as const) {
      const b = diff.dtcs[bucketName];
      const box = document.createElement("div");
      box.className = "dtc-bucket";
      const bt = document.createElement("div");
      bt.className = "dtc-bucket-title";
      bt.textContent = bucketName.toUpperCase();
      box.appendChild(bt);

      if (!b.resolved.length && !b.new.length && !b.persisting.length) {
        const none = document.createElement("span");
        none.className = "card-subtitle";
        none.textContent = "None";
        box.appendChild(none);
      } else {
        for (const item of b.resolved) {
          const p = document.createElement("span");
          p.className = "dtc-pill dtc-resolved";
          p.title = item.description;
          p.textContent = `− ${item.code}`;
          box.appendChild(p);
        }
        for (const item of b.new) {
          const p = document.createElement("span");
          p.className = "dtc-pill dtc-new";
          p.title = item.description;
          p.textContent = `+ ${item.code}`;
          box.appendChild(p);
        }
        for (const item of b.persisting) {
          const p = document.createElement("span");
          p.className = "dtc-pill dtc-persisting";
          p.title = item.description;
          p.textContent = `= ${item.code}`;
          box.appendChild(p);
        }
      }
      groups.appendChild(box);
    }
    dc.appendChild(groups);
    root.appendChild(dc);
  }

  // Mode 06 Diff
  if (diff.mode06.available) {
    const mc = document.createElement("div");
    mc.className = "card";
    const mh = document.createElement("div");
    mh.className = "card-header";
    const mt = document.createElement("h3");
    mt.className = "card-title";
    mt.textContent = "Mode 06 On-Board Monitor Diff";
    mh.appendChild(mt);
    const mBadges = document.createElement("div");
    mBadges.className = "toolbar";
    const fx = document.createElement("span");
    fx.className = "badge badge-success";
    fx.textContent = `${diff.mode06.fixed_count} fixed`;
    mBadges.appendChild(fx);
    const rg = document.createElement("span");
    rg.className = "badge badge-danger";
    rg.textContent = `${diff.mode06.regressed_count} regressed`;
    mBadges.appendChild(rg);
    mh.appendChild(mBadges);
    mc.appendChild(mh);

    const sc = document.createElement("div");
    sc.className = "table-scroll";
    const tbl = document.createElement("table");
    tbl.className = "data-table";
    tbl.innerHTML =
      "<thead><tr><th>MID/TID</th><th>Monitor</th><th>Status</th>" +
      "<th class='num'>Before</th><th class='num'>After</th><th class='num'>Δ</th>" +
      "<th class='num'>Limits</th><th class='num'>Margin Δ</th></tr></thead>";
    const tbody = document.createElement("tbody");
    for (const r of diff.mode06.rows) {
      const tr = document.createElement("tr");
      const statusCls =
        r.status_change === "fixed" || r.status_change === "unchanged_pass"
          ? "badge badge-success"
          : r.status_change === "regressed" || r.status_change === "unchanged_fail"
            ? "badge badge-danger"
            : "badge badge-neutral";
      const marginCls =
        r.margin_delta === null ? "" : r.margin_delta > 0 ? "delta-pos" : r.margin_delta < 0 ? "delta-neg" : "";
      tr.innerHTML = `
        <td class="mono">${r.mid}/${r.tid}</td>
        <td>${r.mid_name || r.ecu}</td>
        <td><span class="${statusCls}">${r.status_change.replace("_", " ")}</span></td>
        <td class="num">${fmtNum(r.before_value, 4)}</td>
        <td class="num">${fmtNum(r.after_value, 4)}</td>
        <td class="num">${fmtDelta(r.delta_value, 4)}</td>
        <td class="num">${fmtNum(r.min, 3)} – ${fmtNum(r.max, 3)}</td>
        <td class="num ${marginCls}">${fmtDelta(r.margin_delta, 4)}</td>
      `;
      tbody.appendChild(tr);
    }
    tbl.appendChild(tbody);
    sc.appendChild(tbl);
    mc.appendChild(sc);
    root.appendChild(mc);
  }

  // Readiness Diff
  if (diff.readiness.available && (diff.readiness.became_complete.length || diff.readiness.became_incomplete.length || diff.readiness.mil_before !== diff.readiness.mil_after)) {
    const rc = document.createElement("div");
    rc.className = "card";
    const rt = document.createElement("h3");
    rt.className = "card-title";
    rt.style.marginBottom = "6px";
    rt.textContent = "Readiness Monitor Transitions";
    rc.appendChild(rt);
    const strip = document.createElement("div");
    strip.className = "meta-strip";
    if (diff.readiness.mil_before !== null || diff.readiness.mil_after !== null) {
      const sp = document.createElement("span");
      sp.className = "badge badge-info";
      sp.textContent = `MIL: ${diff.readiness.mil_before ? "ON" : "OFF"} → ${diff.readiness.mil_after ? "ON" : "OFF"}`;
      strip.appendChild(sp);
    }
    for (const m of diff.readiness.became_complete) {
      const sp = document.createElement("span");
      sp.className = "badge badge-success";
      sp.textContent = `Completed: ${m}`;
      strip.appendChild(sp);
    }
    for (const m of diff.readiness.became_incomplete) {
      const sp = document.createElement("span");
      sp.className = "badge badge-warning";
      sp.textContent = `Incomplete: ${m}`;
      strip.appendChild(sp);
    }
    rc.appendChild(strip);
    root.appendChild(rc);
  }

  // Sensor / Trace stats diff
  if (diff.sensors.length > 0) {
    const sc = document.createElement("div");
    sc.className = "card";
    const st = document.createElement("h3");
    st.className = "card-title";
    st.style.marginBottom = "8px";
    st.textContent = "Sensor & Trace Statistics Diff";
    sc.appendChild(st);

    const hasSwitches = diff.sensors.some(
      (r) => r.before_switches !== null || r.after_switches !== null,
    );
    const scroll = document.createElement("div");
    scroll.className = "table-scroll";
    const tbl = document.createElement("table");
    tbl.className = "data-table";
    tbl.innerHTML =
      "<thead><tr><th>PID</th><th>Unit</th>" +
      "<th class='num'>Before Mean</th><th class='num'>After Mean</th><th class='num'>Δ Mean</th>" +
      "<th class='num'>Δ Min</th><th class='num'>Δ Max</th><th class='num'>Δ Std</th>" +
      (hasSwitches ? "<th class='num'>O2 Sw Δ</th>" : "") +
      "</tr></thead>";
    const tbody = document.createElement("tbody");
    for (const r of diff.sensors) {
      const tr = document.createElement("tr");
      const digits = Math.abs(r.before_mean ?? r.after_mean ?? 0) >= 100 ? 1 : 3;
      tr.innerHTML = `
        <td class="mono">${r.pid}</td>
        <td>${r.unit}</td>
        <td class="num">${fmtNum(r.before_mean, digits)}</td>
        <td class="num">${fmtNum(r.after_mean, digits)}</td>
        <td class="num">${fmtDelta(r.delta_mean, digits)}</td>
        <td class="num">${fmtDelta(r.delta_min, digits)}</td>
        <td class="num">${fmtDelta(r.delta_max, digits)}</td>
        <td class="num">${fmtDelta(r.delta_std, digits)}</td>
        ${hasSwitches ? `<td class="num">${r.delta_switches === null ? "—" : (r.delta_switches > 0 ? `+${r.delta_switches}` : String(r.delta_switches))}</td>` : ""}
      `;
      tbody.appendChild(tr);
    }
    tbl.appendChild(tbody);
    scroll.appendChild(tbl);
    sc.appendChild(scroll);
    root.appendChild(sc);
  }
}
