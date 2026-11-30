"use strict";

// One whole-task estimate, weighted by observed operation costs. A measurement
// of a transfer or scan is never presented as the whole task's percentage.
function workProgressView(progress, status) {
  const p = progress || {}, running = status === "running";
  const pct = Number(p.pct);
  const measured = running && p.mode === "measured" && p.pct !== null && Number.isFinite(pct);
  const estimated = running && p.mode === "estimated" && p.scope === "run" && p.pct !== null && Number.isFinite(pct);
  const complete = !running && status === "finished";
  const amount = (n, unit) => {
    if (unit === "bytes") {
      const units = ["B", "KiB", "MiB", "GiB", "TiB"];
      let i = 0, value = Math.max(0, Number(n) || 0);
      while (value >= 1024 && i < units.length - 1) { value /= 1024; i++; }
      return value.toLocaleString(undefined, { maximumFractionDigits: 1 }) + " " + units[i];
    }
    return Number(n || 0).toLocaleString() + " " + unit;
  };
  let detail = p.current || (running ? "Processing…" : "Run ended.");
  if (estimated && p.basis === "initial") detail += " · Initial estimate";
  if (running && p.unit && p.done !== null && p.done !== undefined) {
    detail += " · " + amount(p.done, p.unit);
    if (p.total !== null && p.total !== undefined) detail += " / " + amount(p.total, p.unit);
  }
  return {
    busy: running && !measured && !estimated,
    value: status === "ready" ? 0 : complete ? 100 : estimated ? Math.max(0, Math.min(99.9, Math.floor(pct * 10) / 10)) : measured ? Math.max(0, Math.min(100, pct)) : null,
    text: status === "ready" ? "" : complete ? "100%" : estimated ? Math.min(99.9, Math.floor(pct * 10) / 10).toLocaleString(undefined, { maximumFractionDigits: 1 }) + "% · Estimated overall" : measured ? Math.max(0, Math.min(100, pct)).toLocaleString(undefined, { maximumFractionDigits: 1 }) + "% of current work" : running ? "Processing…" : status === "failed" ? "Failed" : status === "stopped" ? "Stopped" : "Run ended",
    detail,
  };
}

function renderWorkProgress(barId, pctId, statusId, progress, status) {
  const view = workProgressView(progress, status), bar = document.getElementById(barId);
  if (!bar) return;
  bar.dataset.workStatus = status;
  const track = bar.parentElement;
  track.classList.toggle("busy", view.busy);
  bar.style.width = view.busy ? "" : (view.value || 0) + "%";
  track.setAttribute("role", "progressbar");
  track.setAttribute("aria-label", "Work progress");
  track.setAttribute("aria-valuemin", "0");
  track.setAttribute("aria-valuemax", "100");
  track.setAttribute("aria-valuetext", view.text + ": " + view.detail);
  if (view.value === null) track.removeAttribute("aria-valuenow");
  else track.setAttribute("aria-valuenow", String(view.value));
  track.setAttribute("aria-busy", String(status === "running"));
  const pct = pctId && document.getElementById(pctId);
  if (pct) pct.textContent = view.text;
  const label = statusId && document.getElementById(statusId);
  if (label) { label.textContent = view.detail; label.title = view.detail; }
  if (pct) pct.title = progress && progress.mode === "estimated" ?
    (progress.basis === "initial" ? "Initial estimate; operation timings are still being learned." :
      "Estimated from observed operation costs. Remote delays can change the estimate.") : view.text;
}
