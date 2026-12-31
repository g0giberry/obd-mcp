import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from "@modelcontextprotocol/ext-apps";
import type {
  CorrelationPayload,
  DashboardBootstrap,
  DiffPayload,
  LivePayload,
  SessionSummaryItem,
  ViewName,
} from "./types.js";
import { renderLiveView, type LiveViewState } from "./views/live.js";
import { renderCorrelationView, type CorrelationViewState } from "./views/correlation.js";
import { renderDiffView, type DiffViewState } from "./views/diff.js";

const app = new App({ name: "OBD-II Diagnostics Dashboard", version: "0.5.0" }, {});

let activeView: ViewName = "live";
let pollTimer: number | null = null;
let pollInFlight = false;
let toastTimer: number | null = null;

const liveState: LiveViewState = {
  data: null,
  autoRefresh: true,
  pollIdleSensors: false,
  selectedEventIndex: null,
  hiddenPids: new Set<string>(),
};

const corrState: CorrelationViewState = {
  data: null,
  traces: [],
  selectedSessionId: null,
  mode: "o2",
  loading: false,
  error: null,
  hiddenPids: new Set<string>(),
};

const diffState: DiffViewState = {
  sessions: [],
  vinFilter: "",
  kindFilter: "",
  beforeId: null,
  afterId: null,
  diff: null,
  loading: false,
  error: null,
};

function el<T extends HTMLElement>(id: string): T {
  return document.getElementById(id) as T;
}

function showToast(msg: string, isError = false): void {
  const toast = el<HTMLDivElement>("status-toast");
  toast.textContent = msg;
  toast.className = isError ? "status-toast error" : "status-toast";
  if (toastTimer !== null) window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => {
    toast.classList.add("hidden");
  }, 4000);
}

function updateHeader(): void {
  const dot = el<HTMLDivElement>("conn-dot");
  const subtitle = el<HTMLDivElement>("header-subtitle");
  const live = liveState.data;

  if (!live) {
    dot.className = "brand-dot";
    subtitle.textContent = "Waiting for diagnostic data…";
    return;
  }

  if (live.watch_status?.watching) {
    dot.className = "brand-dot watching";
  } else if (live.connected) {
    dot.className = "brand-dot connected";
  } else {
    dot.className = "brand-dot";
  }

  const parts: string[] = [];
  if (live.connected) {
    parts.push(live.profile?.name || `Connected (${live.status.transport ?? "adapter"})`);
    if (live.status.vin) parts.push(`VIN ${live.status.vin}`);
    if (live.status.voltage) parts.push(String(live.status.voltage));
  } else {
    parts.push("Disconnected · History viewer");
  }
  parts.push(`${diffState.sessions.length} saved session(s)`);
  subtitle.textContent = parts.join(" · ");
}

function extractStructured<T>(result: unknown): T | null {
  if (!result || typeof result !== "object") return null;
  const r = result as {
    structuredContent?: unknown;
    structured_content?: unknown;
    content?: Array<{ type?: string; text?: string }>;
  };
  if (r.structuredContent && typeof r.structuredContent === "object") {
    return r.structuredContent as T;
  }
  if (r.structured_content && typeof r.structured_content === "object") {
    return r.structured_content as T;
  }
  const textBlock = r.content?.find((c) => c.type === "text" && typeof c.text === "string");
  if (textBlock?.text) {
    try {
      const parsed = JSON.parse(textBlock.text);
      if (parsed && typeof parsed === "object") return parsed as T;
    } catch {
      return null;
    }
  }
  return null;
}

function syncTabs(): void {
  const buttons = document.querySelectorAll<HTMLButtonElement>(".tab-btn");
  buttons.forEach((btn) => {
    const view = btn.dataset.view as ViewName;
    const active = view === activeView;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-selected", String(active));
  });
  el("view-live").classList.toggle("active", activeView === "live");
  el("view-correlation").classList.toggle("active", activeView === "correlation");
  el("view-diff").classList.toggle("active", activeView === "diff");
}

function switchView(view: ViewName): void {
  activeView = view;
  syncTabs();
  renderCurrentView();
  if (view === "correlation" && !corrState.data && !corrState.loading) {
    void loadCorrelation(corrState.selectedSessionId);
  }
  schedulePolling();
}

function renderCurrentView(): void {
  if (activeView === "live") {
    renderLiveView(el("view-live"), liveState, {
      onManualRefresh: () => void pollLive(Boolean(liveState.data?.connected && !liveState.data?.watch_status?.watching)),
      onToggleAutoRefresh: (enabled) => {
        liveState.autoRefresh = enabled;
        schedulePolling();
      },
      onTogglePollIdle: (enabled) => {
        liveState.pollIdleSensors = enabled;
        schedulePolling();
      },
      onOpenCorrelation: () => {
        corrState.selectedSessionId = null;
        switchView("correlation");
        void loadCorrelation(null);
      },
    });
  } else if (activeView === "correlation") {
    renderCorrelationView(el("view-correlation"), corrState, {
      onSelectSource: (sessionId) => {
        corrState.selectedSessionId = sessionId;
        void loadCorrelation(sessionId);
      },
      onRefresh: () => void loadCorrelation(corrState.selectedSessionId),
    });
  } else {
    renderDiffView(el("view-diff"), diffState, {
      onCompare: (beforeId, afterId) => void runCompare(beforeId, afterId),
      onRefreshSessions: () => void refreshSessions(),
    });
  }
}

function buildContextSummaryText(): string {
  if (activeView === "live") {
    const live = liveState.data;
    if (!live?.connected) return "OBD-II Dashboard (Live View): Disconnected.";
    const gaugePairs = Object.entries(live.gauges)
      .slice(0, 8)
      .map(([k, v]) => `${k}=${v.value}${v.unit}`)
      .join(", ");
    return `OBD-II Live Telemetry (${live.profile?.name ?? live.status.transport ?? "adapter"}): ${gaugePairs || "no readings"}. Watching=${Boolean(live.watch_status?.watching)}, stall_events=${live.stall_markers.length}.`;
  }
  if (activeView === "correlation") {
    const c = corrState.data;
    if (!c) return "OBD-II Correlation View: No trace loaded.";
    const src = c.source?.type === "session" ? `Trace #${c.source.session_id}` : "Live Watch Buffer";
    const o2b1 = c.o2_catalyst.banks["bank1"]?.assessment;
    const stftDelta = c.evap_fuel_trim.stft_b1_purge_delta_pct;
    return `OBD-II Correlation (${src}, ${c.sample_count} samples): O2_B1=${o2b1 ?? "n/a"}, EVAP STFT B1 delta=${stftDelta ?? "n/a"}%, stall_markers=${c.stall_markers.length}.`;
  }
  const d = diffState.diff;
  if (!d) return "OBD-II Repair Diff View: No comparison loaded.";
  return `OBD-II Repair Diff (#${d.before_meta.id} → #${d.after_meta.id}): ${d.highlights.join(" | ")}`;
}

async function pollLive(forceSensorPoll = false): Promise<void> {
  if (pollInFlight) return;
  pollInFlight = true;
  try {
    const watching = Boolean(liveState.data?.watch_status?.watching);
    const shouldPollSensors = forceSensorPoll || (!watching && liveState.pollIdleSensors);
    const res = await app.callServerTool({
      name: "obd_ui_poll_live",
      arguments: {
        poll_sensors: shouldPollSensors,
        include_watch: true,
      },
    });
    const payload = extractStructured<LivePayload>(res);
    if (payload) {
      liveState.data = payload;
      updateHeader();
      if (activeView === "live") {
        renderCurrentView();
      }
    }
  } catch (err) {
    showToast(`Live poll failed: ${err instanceof Error ? err.message : String(err)}`, true);
  } finally {
    pollInFlight = false;
  }
}

async function loadCorrelation(sessionId: number | null): Promise<void> {
  corrState.loading = true;
  corrState.error = null;
  if (activeView === "correlation") renderCurrentView();
  try {
    const args: Record<string, unknown> = { preset: "auto" };
    if (sessionId !== null) args["session_id"] = sessionId;
    const res = await app.callServerTool({
      name: "obd_ui_get_correlation",
      arguments: args,
    });
    const payload = extractStructured<CorrelationPayload>(res);
    if (payload) {
      if (payload.found === false && payload.error) {
        corrState.error = payload.error;
        corrState.data = null;
      } else {
        corrState.data = payload;
        if (payload.recommended_plot === "evap_fuel_trim") {
          corrState.mode = "evap";
        } else if (payload.recommended_plot === "o2_catalyst") {
          corrState.mode = "o2";
        } else {
          corrState.mode = "custom";
        }
      }
    }
  } catch (err) {
    corrState.error = err instanceof Error ? err.message : String(err);
  } finally {
    corrState.loading = false;
    if (activeView === "correlation") renderCurrentView();
  }
}

async function refreshSessions(): Promise<void> {
  try {
    const res = await app.callServerTool({
      name: "obd_ui_list_sessions",
      arguments: { limit: 100 },
    });
    const payload = extractStructured<{ sessions: SessionSummaryItem[] }>(res);
    if (payload?.sessions) {
      diffState.sessions = payload.sessions;
      corrState.traces = payload.sessions.filter((s) => s.kind === "trace");
      updateHeader();
      renderCurrentView();
    }
  } catch (err) {
    showToast(`Failed to refresh sessions: ${err instanceof Error ? err.message : String(err)}`, true);
  }
}

async function runCompare(beforeId: number, afterId: number): Promise<void> {
  diffState.loading = true;
  diffState.error = null;
  if (activeView === "diff") renderCurrentView();
  try {
    const res = await app.callServerTool({
      name: "obd_compare_sessions",
      arguments: {
        before_session_id: beforeId,
        after_session_id: afterId,
      },
    });
    const payload = extractStructured<DiffPayload>(res);
    if (payload) {
      if (payload.found === false && payload.error) {
        diffState.error = payload.error;
        diffState.diff = null;
      } else {
        diffState.diff = payload;
      }
    }
  } catch (err) {
    diffState.error = err instanceof Error ? err.message : String(err);
  } finally {
    diffState.loading = false;
    if (activeView === "diff") renderCurrentView();
  }
}

function schedulePolling(): void {
  if (pollTimer !== null) {
    window.clearInterval(pollTimer);
    pollTimer = null;
  }
  if (!liveState.autoRefresh || activeView !== "live" || document.hidden) return;
  const watching = Boolean(liveState.data?.watch_status?.watching);
  if (!watching && !liveState.pollIdleSensors) return;

  const intervalMs = watching ? 1000 : 2000;
  pollTimer = window.setInterval(() => {
    if (!document.hidden && activeView === "live") {
      void pollLive(false);
    }
  }, intervalMs);
}

function applyBootstrap(boot: DashboardBootstrap): void {
  liveState.data = boot.live;
  diffState.sessions = boot.recent_sessions ?? [];
  corrState.traces = diffState.sessions.filter((s) => s.kind === "trace");

  if (boot.selected_trace_session_id !== null && boot.selected_trace_session_id !== undefined) {
    corrState.selectedSessionId = boot.selected_trace_session_id;
  }
  if (boot.initial_correlation) {
    corrState.data = boot.initial_correlation;
    corrState.mode =
      boot.initial_correlation.recommended_plot === "evap_fuel_trim"
        ? "evap"
        : boot.initial_correlation.recommended_plot === "o2_catalyst"
          ? "o2"
          : "custom";
  }

  if (boot.selected_before_session_id !== null && boot.selected_before_session_id !== undefined) {
    diffState.beforeId = boot.selected_before_session_id;
  }
  if (boot.selected_after_session_id !== null && boot.selected_after_session_id !== undefined) {
    diffState.afterId = boot.selected_after_session_id;
  }
  if (boot.initial_diff) {
    diffState.diff = boot.initial_diff;
  }

  activeView = boot.initial_view ?? "live";
  updateHeader();
  syncTabs();
  renderCurrentView();
  schedulePolling();
}

function wireStaticControls(): void {
  document.querySelectorAll<HTMLButtonElement>(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      switchView(btn.dataset.view as ViewName);
    });
  });

  document.addEventListener("visibilitychange", () => {
    schedulePolling();
  });

  el<HTMLButtonElement>("btn-attach-context").addEventListener("click", async () => {
    try {
      const summary = buildContextSummaryText();
      await app.updateModelContext({
        content: [
          {
            type: "text",
            text: summary,
            _meta: {
              "com.google.antigravity/ui": {
                label: "OBD-II Diagnostics Context",
                description: `Snapshot from ${activeView} view`,
              },
            },
          },
        ],
      });
      showToast("Attached current view summary to your next message.");
    } catch (err) {
      showToast(`Could not attach context: ${err instanceof Error ? err.message : String(err)}`, true);
    }
  });

  el<HTMLButtonElement>("btn-ask-assistant").addEventListener("click", async () => {
    try {
      const summary = buildContextSummaryText();
      await app.sendMessage({
        role: "user",
        content: [
          {
            type: "text",
            text: `Analyze this OBD-II diagnostic view and suggest the next read-only check:\n${summary}`,
          },
        ],
      });
    } catch (err) {
      showToast(`Could not send message: ${err instanceof Error ? err.message : String(err)}`, true);
    }
  });
}

function syncCapabilities(): void {
  const caps = app.getHostCapabilities();
  const canMsg = Boolean(caps?.message);
  const canCtx = Boolean(caps?.updateModelContext);
  el("btn-ask-assistant").classList.toggle("hidden", !canMsg);
  el("btn-attach-context").classList.toggle("hidden", !canCtx);
}

function applyThemeContext(ctx: { theme?: string; styles?: { variables?: Parameters<typeof applyHostStyleVariables>[0] } } | undefined): void {
  if (!ctx) return;
  if (ctx.theme === "light" || ctx.theme === "dark") {
    applyDocumentTheme(ctx.theme);
  }
  if (ctx.styles?.variables) {
    applyHostStyleVariables(ctx.styles.variables);
  }
}

async function init(): Promise<void> {
  wireStaticControls();

  // Register ALL handlers BEFORE app.connect() so no initial notification is missed.
  app.ontoolinput = () => {
    el<HTMLDivElement>("header-subtitle").textContent = "Loading diagnostic snapshot…";
  };
  app.ontoolresult = (result) => {
    const boot = extractStructured<DashboardBootstrap>(result);
    if (boot) {
      applyBootstrap(boot);
    }
  };
  app.ontoolcancelled = () => {
    showToast("Tool call was cancelled.", true);
  };
  app.onhostcontextchanged = (ctx) => {
    applyThemeContext(ctx);
  };

  await app.connect();
  applyThemeContext(app.getHostContext());
  syncCapabilities();
}

void init();
