import { Chart, LineController, LinearScale, LineElement, PointElement, Filler, Tooltip } from "chart.js";
import type { AdminHealthSnapshot, AdminHealthCheck } from "./api";
import { formatTime } from "./date-time";

Chart.register(LineController, LinearScale, LineElement, PointElement, Filler, Tooltip);

type Sample = { ts: number; cpu: number | null; memory: number };
type Metrics = { history: Sample[]; latest: null | Sample & {
  cores: number; memory_total: number; memory_used: number; rss: number;
  disk_total: number | null; disk_used: number | null; uptime: number;
} };

function usageChart(canvas: HTMLCanvasElement, color: string) {
  return new Chart(canvas, {
    type: "line",
    data: { datasets: [{
      data: [] as { x:number; y:number }[], borderColor: color, backgroundColor: color + "20",
      borderWidth: 2, fill: true, pointRadius: 0, pointHoverRadius: 4, tension: .22,
    }] },
    options: {
      responsive: true, maintainAspectRatio: false, animation: false,
      interaction: { intersect: false, mode: "nearest", axis: "x" },
      scales: {
        x: { type: "linear", grid: { display: false }, ticks: {
          maxTicksLimit: 4, maxRotation: 0, callback: value => formatTime(Number(value)),
        } },
        y: { min: 0, max: 100, grid: { color: "#ffffff0d" },
          ticks: { stepSize: 50, callback: value => value + "%" } },
      },
      plugins: { legend: { display: false }, tooltip: { displayColors: false, callbacks: {
        title: items => formatTime(items[0].parsed.x), label: item => item.parsed.y + "%",
      } } },
    },
  });
}

const size = (n: number) => n >= 2 ** 30 ? (n / 2 ** 30).toFixed(1) + " GiB" : Math.round(n / 2 ** 20) + " MiB";
const label = (value: string) => value[0].toUpperCase() + value.slice(1);

export function mountHealth() {
  const root = document.querySelector<HTMLElement>(".health-dashboard");
  if (!root || root.dataset.mounted) return;
  root.dataset.mounted = "true";
  attachDashboard(root);
}

function attachDashboard(root: HTMLElement) {
  const controller = new AbortController();
  const { signal } = controller;
  const set = (selector: string, value: string) => { root.querySelector(selector)!.textContent = value; };
  const refresh = root.querySelector<HTMLButtonElement>("#health-refresh")!;
  const charts = Array.from(root.querySelectorAll("canvas"), (node, i) => usageChart(node, i ? "#5eead4" : "#7dbaff"));
  let timer: ReturnType<typeof setTimeout>;
  const plots = root.querySelector(".charts")!;
  let running = false;

  async function poll() {
    if (running || signal.aborted) return;
    running = true;
    try {
      const response = await fetch("/api/proxy/admin/metrics", { signal, cache: "no-store" });
      if (!response.ok) throw Error();
      const { latest: m, history }: Metrics = await response.json();
      if (!m || Date.now() - m.ts > 20000) throw Error();
      set("#live-status", "Live · Last 5 minutes");
      set("#cpu", m.cpu == null ? "—" : m.cpu + "%");
      set("#memory", m.memory + "%");
      set("#cpu-caption", m.cores + " logical CPUs");
      set("#memory-caption", size(m.memory_used) + " of " + size(m.memory_total));
      set("#volume", m.disk_total && m.disk_used != null ? size(m.disk_used) + " of " + size(m.disk_total) : "Unavailable");
      set("#rss", size(m.rss));
      const minutes = Math.floor(m.uptime / 60);
      set("#uptime", minutes < 1 ? "< 1 min" : Math.floor(minutes / 60) + "h " + minutes % 60 + "m");
      charts.forEach((chart, i) => {
        const series = chart.data.datasets[0];
        series.data = history.flatMap(p => {
          const y = i ? p.memory : p.cpu;
          return y == null ? [] : [{ x: p.ts, y }];
        });
        series.pointRadius = series.data.length < 2 ? 3 : 0;
        chart.options.scales!.x!.min = m.ts - 300000;
        chart.options.scales!.x!.max = m.ts;
        chart.update();
      });
      plots.classList.add("ready");
    } catch {
      if (!signal.aborted) set("#live-status", "Live updates unavailable · Retrying…");
    } finally {
      running = false;
      if (!signal.aborted && !document.hidden) timer = setTimeout(poll, 5000);
    }
  }

  const template = root.querySelector<HTMLTemplateElement>("#check-template")!;
  function render(checks: AdminHealthCheck[], pending: boolean) {
    const rows = checks.map(check => {
      const row = template.content.firstElementChild!.cloneNode(true) as HTMLElement;
      row.classList.add("is-" + check.status);
      const icon = check.status === "healthy" ? 0 : check.status === "critical" ? 2 : 1;
      row.querySelectorAll(".health-check-title > .ui-icon").forEach((svg, i) => { if (i !== icon) svg.remove(); });
      row.querySelector("strong")!.textContent = check.name.replaceAll("_", " ");
      row.querySelector(".health-check-title div span")!.textContent = check.summary;
      row.querySelector(".health-check-status")!.textContent = label(check.status);
      return row;
    });
    root.querySelector("#health-check-list")!.replaceChildren(...rows);
    set("#check-count", checks.length + " checks");
    const status = checks.some(c => c.status === "critical") ? "critical"
      : checks.some(c => c.status !== "healthy") ? "degraded" : pending ? "pending" : "healthy";
    root.querySelector(".health-state")!.className = "health-state is-" + status;
    set("#health-status-label", status === "pending" ? "Checking data health…" : label(status));
    set("#health-status-summary", pending ? "Catalog scan in progress" :
      status === "healthy" ? "All checks passed." : "One or more checks need attention.");
    const detail = (name: string, value: string, description = "") => {
      set("#detail-" + name + " strong", value);
      set("#detail-" + name + " small", description);
    };
    for (const { name, details: d = {}, status } of checks) {
      if (name === "database") detail(name, d.latency_ms == null ? "—" : d.latency_ms + " ms");
      if (name === "disk") detail(name, typeof d.used_ratio === "number" ? Math.round(d.used_ratio * 100) + "%" : "—");
      if (name === "sync_jobs") detail("sync", d.active == null ? "—" : d.active + " active",
        d.failed_last_24h == null ? "" : d.failed_last_24h + " failed in 24h");
      if (name === "data_health") detail("data", d.warning_findings == null ? "Unavailable" : d.warning_findings + " warnings",
        d.tracked_titles == null ? "" : d.tracked_titles + " tracked titles");
      if (name === "migrations") detail(name, status === "healthy" ? "Current" : label(status),
        Array.isArray(d.current) ? d.current.join(", ") : "");
      if (name === "runtime") detail(name, status === "healthy" ? "Operating" : label(status), "RAM budget and listeners");
    }
  }

  async function load(force: boolean) {
    refresh.disabled = true;
    set("#health-last-checked", "Checking…");
    try {
      const res = await fetch("/api/proxy/admin/health/quick", { signal });
      if (!res.ok) throw Error();
      const report: AdminHealthSnapshot = await res.json();
      render(report.checks, true);
      set("#health-last-checked", "Checked " + formatTime(report.checked_at));
      set("#detail-data strong", "Scanning…");
      set("#detail-data small", "");
      let next = force ? "?refresh=true" : "";
      while (!signal.aborted) {
        const data = await fetch("/api/proxy/admin/health/data" + next, { signal });
        next = "";
        if (data.status === 202) continue;
        if (!data.ok) throw Error();
        render([...report.checks, await data.json()], false);
        break;
      }
    } catch {
      if (!signal.aborted) {
        set("#health-last-checked", "Update failed");
        set("#health-status-label", "Report incomplete");
        set("#health-status-summary", "Refresh to retry.");
        root.querySelector(".health-state")!.className = "health-state is-degraded";
        set("#detail-data strong", "—");
      }
    } finally { refresh.disabled = false; }
  }

  refresh.addEventListener("click", () => load(true), { signal });
  document.addEventListener("visibilitychange", () => { clearTimeout(timer); if (!document.hidden) void poll(); }, { signal });
  document.addEventListener("astro:before-swap", () => {
    controller.abort();
    clearTimeout(timer);
    charts.forEach(chart => chart.destroy());
    delete root.dataset.mounted;
  }, { once: true });
  void poll();
  void load(false);
}
