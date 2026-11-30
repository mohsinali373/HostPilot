"use strict";
/* WP Rebuild & Clean - the page of the same-server rebuild tool.
   Loads after app.js and uses its helpers ($, api, toast, startJob, confirmDialog, ...). */

state.wprSites = [];
state.wprSelected = new Set();
state.wprFilter = "ALL";
state.wprSearch = "";
state.wprMeta = null;            // steps + phases, asked of the server so the page never lists them twice
state.wprOpen = new Set();       // site cards that are expanded
state.wprJobs = [];
state.wprBackups = [];
state.wprJobSel = new Set();
state.wprBackupSel = new Set();

/* ---------------------------- steps and phases ---------------------------- */
async function wprLoadMeta() {
  if (state.wprMeta) return state.wprMeta;
  const r = await api("/api/wprebuild/meta");
  if (r && r.ok) {
    const idx = {};
    r.steps.forEach((s, i) => { idx[s.key] = i; });
    const phaseOf = {};
    r.phases.forEach((p, i) => p.steps.forEach(k => { phaseOf[k] = i; }));
    state.wprMeta = { steps: r.steps, phases: r.phases, idx, phaseOf };
  }
  return state.wprMeta;
}

/* ---------------------------- server and sites ---------------------------- */
function wprPopulateServers() {
  const srvs = scopedServers();
  const sel = $("wpr-server");
  if (!sel) return;
  const keep = sel.value;
  sel.innerHTML = `<option value="">Server…</option>` + srvs.map(s => `<option value="${esc(s.id)}">${esc(s.name || s.host)}</option>`).join("");
  if (keep) sel.value = keep;
}

function wprFiltered() {
  const q = (state.wprSearch || "").trim().toLowerCase();
  return (state.wprSites || []).filter(s => {
    if (state.wprFilter === "ACTIVE" && s.suspended) return false;
    if (state.wprFilter === "SUSPENDED" && !s.suspended) return false;
    if (q && !((s.domain || "").toLowerCase().includes(q) || (s.user || "").toLowerCase().includes(q))) return false;
    return true;
  });
}

function wprRenderSites() {
  const sites = state.wprSites || [];
  const susp = sites.filter(s => s.suspended).length;
  $("wpr-cnt-all").textContent = sites.length;
  $("wpr-cnt-active").textContent = sites.length - susp;
  $("wpr-cnt-susp").textContent = susp;
  $("wpr-whm-info").textContent = sites.length
    ? `${sites.length} site(s) found · ${sites.length - susp} active · ${susp} suspended` : "No sites fetched yet.";
  const tb = $("wpr-sites-table").querySelector("tbody");
  const list = wprFiltered();
  if (!list.length) {
    tb.innerHTML = `<tr><td colspan="4" class="muted" style="text-align:center; padding:12px;">${sites.length ? "No matching sites for this filter." : "Pick the server and click Fetch."}</td></tr>`;
  } else {
    tb.innerHTML = list.map(s => `<tr>
      <td class="chk"><input type="checkbox" class="wpr-site-chk" data-dom="${esc(s.domain)}" ${state.wprSelected.has(s.domain) ? "checked" : ""}></td>
      <td><b>${esc(s.domain)}</b>${s.wp_version ? ` <span class="muted" style="font-size:11px;">(v${esc(s.wp_version)})</span>` : ""}</td>
      <td class="muted">${esc(s.user || "-")}</td>
      <td>${s.suspended ? `<span class="pill FAILED" style="font-size:11px; padding:2px 6px;">Suspended</span>` : `<span class="pill SUCCESS" style="font-size:11px; padding:2px 6px;">Active</span>`}</td></tr>`).join("");
    tb.querySelectorAll(".wpr-site-chk").forEach(c => c.onchange = () => {
      if (c.checked) state.wprSelected.add(c.dataset.dom); else state.wprSelected.delete(c.dataset.dom);
      wprSyncSelection();
    });
  }
  $("wpr-picker-all").checked = list.length > 0 && list.every(s => state.wprSelected.has(s.domain));
  wprSyncSelection();
}

function wprSyncSelection() {
  $("wpr-sel-count").textContent = `${state.wprSelected.size} selected`;
  if (!$("wpr-manual-wrap").hidden) $("wpr-domains").value = Array.from(state.wprSelected).join("\n");
}

$("wpr-filter").addEventListener("input", (e) => { state.wprSearch = e.target.value; wprRenderSites(); });
document.querySelectorAll("#wpr-filter-seg .seg-btn").forEach(b => b.addEventListener("click", () => {
  document.querySelectorAll("#wpr-filter-seg .seg-btn").forEach(x => x.classList.remove("active"));
  b.classList.add("active");
  state.wprFilter = b.dataset.wprFilter || "ALL";
  wprRenderSites();
}));
$("wpr-picker-all").addEventListener("change", (e) => {
  wprFiltered().forEach(s => { if (e.target.checked) state.wprSelected.add(s.domain); else state.wprSelected.delete(s.domain); });
  wprRenderSites();
});

/* ---------------------------- the WordPress zip ---------------------------- */
async function wprLoadPackages(selectName) {
  const sel = $("wpr-wp-zip");
  const r = await api("/api/wprebuild/wp_packages");
  if (!r || !r.ok) return;
  const items = r.items || [];
  sel.innerHTML = items.length
    ? items.map(i => `<option value="${esc(i.name)}">${esc(i.name)} (${esc(i.size_h)})</option>`).join("")
    : `<option value="">No package uploaded yet</option>`;
  if (selectName && items.some(i => i.name === selectName)) sel.value = selectName;
  const have = items.length > 0;
  $("wpr-drop").hidden = have;
  $("wpr-pkg-row").hidden = !have;
  $("wpr-wp-hint").textContent = have
    ? `Ready: ${sel.value} — its wp-config.php becomes each site's new config. Only this tool sees it; it is deleted when the run that uses it ends.`
    : "Drop your WordPress zip (with a fresh wp-config.php).";
}

function wprUpload(file) {
  if (!file) return;
  if (!/\.zip$/i.test(file.name)) { toast("Wrong file", "Please choose a .zip file.", "warn"); return; }
  const bar = $("wpr-dz-bar"), fill = $("wpr-dz-fill");
  bar.hidden = false; fill.style.width = "0%";
  const fd = new FormData(); fd.append("file", file);
  const xhr = new XMLHttpRequest();
  xhr.open("POST", "/api/wprebuild/upload_wp");
  if (typeof PAGE_USER !== "undefined" && PAGE_USER) xhr.setRequestHeader("X-Suite-User", PAGE_USER);
  xhr.upload.onprogress = (e) => { if (e.lengthComputable) fill.style.width = Math.round(e.loaded / e.total * 100) + "%"; };
  xhr.onload = async () => {
    bar.hidden = true;
    let d = {}; try { d = JSON.parse(xhr.responseText); } catch (e) { /* not json */ }
    if (!d.ok) { toast("Upload failed", d.error || `HTTP ${xhr.status}`, "err"); return; }
    await wprLoadPackages(d.name);
    toast("Package ready", `${d.name} (${d.size_h}) uploaded.`, "ok");
  };
  xhr.onerror = () => { bar.hidden = true; toast("Upload failed", "The connection dropped.", "err"); };
  xhr.send(fd);
}
$("wpr-drop").addEventListener("click", () => $("wpr-file").click());
$("wpr-browse-btn").addEventListener("click", (e) => { e.stopPropagation(); $("wpr-file").click(); });
$("wpr-file").addEventListener("change", (e) => wprUpload(e.target.files[0]));
["dragenter", "dragover"].forEach(ev => $("wpr-drop").addEventListener(ev, (e) => { e.preventDefault(); e.stopPropagation(); $("wpr-drop").classList.add("over"); }));
["dragleave", "drop"].forEach(ev => $("wpr-drop").addEventListener(ev, (e) => { e.preventDefault(); e.stopPropagation(); $("wpr-drop").classList.remove("over"); }));
$("wpr-drop").addEventListener("drop", (e) => { const f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0]; if (f) wprUpload(f); });

/* ---------------------------- the live board ---------------------------- */
function wprShowHealth(lines) {
  if (!lines || !lines.length) return;
  const ts = new Date().toLocaleTimeString("en-GB");
  appendLogs("wpr-console", [{ ts, level: "INFO", msg: "---- Server check before starting (read-only) ----" }]
    .concat(lines.map(l => ({ ts, level: l.level, msg: l.msg }))));
}

function wprCardState(r, meta) {
  // -> { idx: current step index, kind: "wait" | "run" | "done" | "fail" | "restored" | "stopped" }
  // the restore row has its own key, so the step that failed travels beside it
  const idx = meta.idx[r.key] != null ? meta.idx[r.key]
    : (r.failed_key && meta.idx[r.failed_key] != null ? meta.idx[r.failed_key] : -1);
  if (r.status === "SUCCESS" && r.key === "cleanup") return { idx: meta.steps.length, kind: "done" };
  if (r.status === "RESTORED") return { idx, kind: "restored" };
  if (r.status === "FAILED") return { idx, kind: "fail" };
  if (r.status === "STOPPED") return { idx, kind: "stopped" };
  if (r.status === "QUEUED") return { idx: -1, kind: "wait" };
  return { idx, kind: "run" };
}

function wprSegments(cs, meta) {
  let at = 0, bars = "", names = "";
  meta.phases.forEach((p, i) => {
    const from = at, to = at + p.steps.length;
    at = to;
    let c = "";
    if (cs.kind === "done" || cs.idx >= to) c = "d";
    else if (cs.idx >= from && cs.kind !== "wait") c = cs.kind === "fail" ? "f" : cs.kind === "restored" ? "r" : cs.kind === "stopped" ? "" : "c";
    const pnr = p.name === "Reset" ? " pnr" : "";
    bars += `<i class="${c}${pnr}" style="--w:${p.steps.length}"></i>`;
    names += `<span class="${pnr.trim()}" style="--w:${p.steps.length}">${esc(p.name)}</span>`;
  });
  return `<div class="wpr-seg">${bars}</div><div class="wpr-names">${names}</div>`;
}

function wprStepList(cs, meta) {
  return `<div class="wpr-steps">` + meta.steps.map((s, i) => {
    let cl = "", ic = "·";
    if (cs.kind === "done" || i < cs.idx) { cl = "d"; ic = "✓"; }
    else if (i === cs.idx) {
      cl = cs.kind === "fail" ? "f" : cs.kind === "restored" ? "r" : "c";
      ic = cs.kind === "fail" ? "!" : cs.kind === "restored" ? "↺" : "●";
    }
    return `<div class="wpr-st ${cl}"><span class="ic">${ic}</span>${esc(s.label)}</div>`;
  }).join("") + `</div>`;
}

function renderWpr(rows) {
  const meta = state.wprMeta;
  const board = $("wpr-board");
  if (!rows.length) {
    board.innerHTML = `<div class="wpr-empty">No run yet. Pick sites, then press Start.</div>`;
  } else if (meta) {
    board.innerHTML = rows.map(r => {
      const cs = wprCardState(r, meta);
      const open = state.wprOpen.has(r.domain) ? " is-open" : "";
      const label = cs.kind === "done" ? "Done" : r.status === "QUEUED" ? "Waiting" : r.status;
      return `<div class="wpr-site${open}" data-dom="${esc(r.domain)}">
        <div class="wpr-head"><b>${esc(r.domain || "")}</b>
          <span><span class="muted">${esc(r.user || "")}</span> ${pill(r.status === "SUCCESS" ? "SUCCESS" : r.status)}</span></div>
        <div class="wpr-now">${esc(cs.kind === "done" ? (r.detail || "Rebuilt and verified") : (r.step || ""))}${cs.kind !== "done" && r.detail ? " · " + esc(r.detail) : ""}${r.hint ? ` <em>Fix: ${esc(r.hint)}</em>` : ""}</div>
        ${wprSegments(cs, meta)}
        ${wprStepList(cs, meta)}
        <div class="row-gap mt-xs" style="justify-content:flex-end"><button class="btn btn-xs btn-blue" data-wpr-report="${esc(r.domain)}" type="button">Report</button></div>
      </div>`;
    }).join("");
    board.querySelectorAll(".wpr-site").forEach(card => card.addEventListener("click", (e) => {
      if (e.target.closest("[data-wpr-report]")) return;
      const d = card.dataset.dom;
      if (state.wprOpen.has(d)) state.wprOpen.delete(d); else state.wprOpen.add(d);
      card.classList.toggle("is-open");
    }));
  }
  // the console's site filter follows the sites of this run
  const sel = $("wpr-con-filter");
  if (sel) {
    const names = [...new Set(rows.map(r => r.domain).filter(Boolean))];
    const have = [...sel.options].slice(1).map(o => o.value);
    if (names.join("|") !== have.join("|")) {
      const cur = sel.value;
      sel.innerHTML = `<option value="">All sites</option>` + names.map(n => `<option value="${esc(n)}">${esc(n)}</option>`).join("");
      sel.value = names.includes(cur) ? cur : "";
    }
  }
  $("wpr-total").textContent = rows.length;
  $("wpr-succ").textContent = rows.filter(r => r.status === "SUCCESS" && r.key === "cleanup").length;
  $("wpr-fail").textContent = rows.filter(r => ["FAILED", "STOPPED", "RESTORED"].includes(r.status)).length;
  $("wpr-queued").textContent = rows.filter(r => r.status === "RUNNING").length;
}

const uiWpr = {
  bar: "wpr-bar", pct: "wpr-pct", status: "wpr-status", console: "wpr-console", render: renderWpr,
  onDone: () => { wprLoadJobs(); wprLoadPackages(); }
};

/* ---------------------------- reports, purge, backups ---------------------------- */
async function wprLoadJobs() {
  const r = await api("/api/wprebuild/jobs");
  if (!r || !r.ok) return;
  state.wprJobs = r.jobs || [];
  state.wprBackups = r.backups || [];
  state.wprJobSel = new Set([...state.wprJobSel].filter(k => wprSiteList().some(s => s.key === k)));
  state.wprBackupSel = new Set([...state.wprBackupSel].filter(k => state.wprBackups.some(b => wprBackupKey(b) === k)));
  wprRenderJobs();
  wprRenderBackups();
}

function wprSiteList() {
  const out = [];
  (state.wprJobs || []).forEach(j => (j.sites || []).forEach(s => out.push(Object.assign({}, s, {
    job: j.job, started: (j.started || "").replace("T", " ").slice(0, 16), running: j.running, key: j.job + "|" + s.domain }))));
  return out;
}

function wprRenderJobs() {
  const tb = $("wpr-jobs-table").querySelector("tbody");
  const sites = wprSiteList();
  tb.innerHTML = sites.length ? sites.map(s => `<tr>
    <td class="chk"><input type="checkbox" class="wprj" data-k="${esc(s.key)}" ${state.wprJobSel.has(s.key) ? "checked" : ""}></td>
    <td><b>${esc(s.domain)}</b> ${s.ok ? `<span class="pill SUCCESS">done</span>` : s.restored ? `<span class="pill RESTORED">restored</span>` : s.rollback_failed ? `<span class="pill FAILED">restore failed</span>` : `<span class="pill FAILED">${esc(s.failed_step || "failed")}</span>`}${s.running ? ` <span class="pill RUNNING">running</span>` : ""}</td>
    <td class="muted">${esc(s.steps_done)}/${esc(s.steps_total)}</td>
    <td>${s.scratch_count ? `<span class="jl-warn"><b>${esc(s.scratch_h)}</b> · ${esc(s.scratch_count)} item(s)</span>`
        : s.cleanup_mode === "auto" ? `<span class="jl-ok">✓ removed</span>` : `<span class="jl-ok">✓ nothing left</span>`}</td>
    <td>${s.backup_count ? `<span class="jl-plain"><b>${esc(s.backup_h)}</b> · kept</span>` : `<span class="jl-none">none</span>`}</td>
    <td class="muted">${esc(s.started)}</td>
    <td><div class="row-gap">
      <button class="btn btn-xs btn-blue" data-wpr-report="${esc(s.domain)}" data-job="${esc(s.job)}" type="button">View Report</button>
      ${s.scratch_count ? `<button class="btn btn-xs danger-text" data-wpr-purge="${esc(s.domain)}" data-job="${esc(s.job)}" type="button">Purge</button>` : `<span class="jl-none">nothing to purge</span>`}
    </div></td></tr>`).join("") : emptyRow(7, "No runs stored yet.");
  tb.querySelectorAll(".wprj").forEach(cb => cb.onchange = () => {
    if (cb.checked) state.wprJobSel.add(cb.dataset.k); else state.wprJobSel.delete(cb.dataset.k);
    wprJobHint();
  });
  tb.querySelectorAll("[data-wpr-report]").forEach(b => { if (b.dataset.job) b.onclick = () => wprOpenReport(b.dataset.job, b.dataset.wprReport); });
  tb.querySelectorAll("[data-wpr-purge]").forEach(b => b.onclick = () => wprPurge(b.dataset.job, [b.dataset.wprPurge]));
  wprJobHint();
}

function wprJobHint() {
  const hint = $("wpr-job-hint"), n = state.wprJobSel.size;
  hint.hidden = !n;
  hint.textContent = n ? `${n} site(s) ticked — "Purge Scratch" clears their scratch, "Delete Reports" purges first and then removes the reports. Full backups are never touched here.` : "";
}
$("wpr-jobs-all").addEventListener("change", (e) => {
  wprSiteList().forEach(s => { if (e.target.checked) state.wprJobSel.add(s.key); else state.wprJobSel.delete(s.key); });
  wprRenderJobs();
});

function wprBackupKey(b) { return [b.server_id, b.tar, b.sql].join("|"); }
function wprRenderBackups() {
  const tb = $("wpr-backups-table").querySelector("tbody");
  const list = state.wprBackups || [];
  tb.innerHTML = list.length ? list.map(b => `<tr>
    <td class="chk"><input type="checkbox" class="wprb" data-k="${esc(wprBackupKey(b))}" ${state.wprBackupSel.has(wprBackupKey(b)) ? "checked" : ""}></td>
    <td><b>${esc(b.domain)}</b></td>
    <td class="mono" style="font-size:11.5px">${esc((b.tar || "").split("/").pop())}<br>${esc((b.sql || "").split("/").pop())}</td>
    <td>${esc(human(b.bytes || 0))}</td><td class="muted">${esc(b.at || "")}</td><td class="muted">${esc(b.server || "")}</td></tr>`).join("")
    : emptyRow(6, "No full backups are being kept.");
  tb.querySelectorAll(".wprb").forEach(cb => cb.onchange = () => {
    if (cb.checked) state.wprBackupSel.add(cb.dataset.k); else state.wprBackupSel.delete(cb.dataset.k);
  });
}
$("wpr-backups-all").addEventListener("change", (e) => {
  (state.wprBackups || []).forEach(b => { if (e.target.checked) state.wprBackupSel.add(wprBackupKey(b)); else state.wprBackupSel.delete(wprBackupKey(b)); });
  wprRenderBackups();
});

async function wprPurge(job, domains) {
  const who = domains && domains.length ? domains.join(", ") : "every site of this run";
  confirmDialog("Purge scratch",
    `Delete the scratch this run left on the server for ${who}? That is the moved-aside old files, the working copy, the cleaned SQL and the scan scratch. The full backup is not touched, and the scan reports are kept in the tool.`,
    async () => {
      const pt = progressToast("Purging…", who);
      const r = await api("/api/wprebuild/purge", { job, domains });
      if (!r.ok) { pt.settle("err", "Purge failed", r.error); return; }
      pt.settle((r.items || []).length ? "ok" : "warn", "Purge finished", r.summary);
      if (r.errors && r.errors.length) toast("Some items stayed", r.errors.slice(0, 3).join("; "), "warn");
      await wprLoadJobs();
    }, true);
}

async function wprOpenReport(job, domain) {
  const r = await api("/api/wprebuild/report", { job, domain });
  if (!r || !r.ok) { toast("Report", (r && r.error) || "No report for this site.", "warn"); return; }
  const mark = (s) => s === "SUCCESS" ? "✓" : s === "FAILED" ? "✗" : s === "WARN" ? "!" : "·";
  const rb = r.rollback && r.rollback.detail ? `<div class="wpr-fold ${r.rollback.ok ? "warn" : "bad"}"><b>${r.rollback.ok ? "Restored from the backup" : "Restore failed"}</b><br>${esc(r.rollback.detail)}</div>` : "";
  const left = (r.leftovers || []).map(i => `<div>${i.group === "backup" ? "🔒 backup" : "scratch"} · <span class="mono">${esc(i.path)}</span> — ${esc(i.size_h)} <span class="muted">(${esc(i.what)})</span></div>`).join("");
  const upd = (r.updates && (r.updates.done.length || r.updates.undone.length))
    ? `<div class="wpr-fold"><b>Updates</b><br>${r.updates.done.length ? "Updated: " + esc(r.updates.done.join(", ")) : ""}${r.updates.undone.length ? `<br>Undone because they broke the site: ${esc(r.updates.undone.join(", "))}` : ""}</div>` : "";
  openModal(`<div class="sum-h"><h2>${esc(domain)} — Rebuild report</h2><div class="gen">${r.ok_site ? "Rebuilt and verified" : "Not completed"}${r.new_db && r.new_db.name ? ` · new database ${esc(r.new_db.name)}` : ""}</div></div>
    <div class="sum-body">
      ${rb}
      <div class="wpr-modal-steps">${r.steps.map(s => `<div class="row"><span>${mark(s.status)}</span><span>${esc(s.label)}</span><span class="muted">${s.seconds ? esc(s.seconds) + "s" : ""}</span>${s.detail ? `<small>${esc(s.detail)}</small>` : ""}</div>`).join("")}</div>
      ${upd}
      <div class="wpr-fold"><b>Still on the server</b>${left || "<br>Nothing."}</div>
      ${r.scan_reports.length ? `<div class="wpr-fold"><b>Scan reports kept in the tool</b><br>${esc(r.scan_reports.join(", "))}</div>` : ""}
    </div>
    <div class="modal-f"><button class="btn" data-x="close">Close</button></div>`);
  $("modal-box").classList.add("lg");
  $("modal-box").querySelector('[data-x="close"]').onclick = closeModal;
}

/* ---------------------------- starting a run ---------------------------- */
function wprPayload(domains) {
  const keep = ($("wpr-keep-dirs").value || "elementor");
  return {
    server_id: $("wpr-server").value, domains, wp_zip: $("wpr-wp-zip").value,
    workers: $("wpr-parallel") ? parseInt($("wpr-parallel").value, 10) || 3 : 3,
    maintenance: $("wpr-maint").checked, auto_rollback: $("wpr-rollback").checked,
    free_updates: $("wpr-updates").checked, apply_security: $("wpr-security").checked,
    remove_threats: $("wpr-threats").checked, deactivate_plugins: $("wpr-deactivate").checked,
    auto_cleanup: $("wpr-auto-cleanup").checked, uploads_keep_dirs: keep,
    prune_images: $("wpr-prune-images") ? $("wpr-prune-images").checked : true,
    drop_foreign_tables: $("wpr-foreign-tables").checked, drop_unknown_tables: $("wpr-unknown-tables").checked,
  };
}

function wprLaunch(domains, btn) {
  const payload = wprPayload(domains);
  uiWpr.startBtn = btn; uiWpr.stopBtn = document.querySelector('[data-stop="wp_rebuild"]');
  state.rows.wp_rebuild = []; state.results.wp_rebuild = [];
  state.wprOpen.clear();
  renderWpr([]);
  startJob("wp_rebuild", "/api/wprebuild/start", payload, uiWpr);
}

/* Once, before the run: sites whose database holds tables WordPress does not own. */
function wprForeignDialog(foreign, onChoice) {
  const rows = foreign.map(f => `<div class="wpr-fold warn"><b>${esc(f.domain)}</b> · database ${esc(f.db)} · ${f.foreign.length} table(s) that are not WordPress's<br>
    <span class="mono" style="font-size:11.5px">${esc(f.foreign.slice(0, 8).join(", "))}${f.foreign.length > 8 ? " …" : ""}</span></div>`).join("");
  openModal(`<div class="modal-h"><h2>Tables that do not belong to WordPress</h2>
    <p>The rebuild drops the whole database. The full backup holds these tables, but the new database will not. Decide once for all of them.</p></div>
    <div class="sum-body" style="max-height:320px;overflow-y:auto">${rows}</div>
    <div class="modal-f" style="flex-wrap:wrap;gap:8px"><button class="btn" data-x="cancel">Cancel</button>
      <button class="btn" data-x="skip">Skip these ${foreign.length} site(s)</button>
      <button class="btn btn-abort" data-x="go">Continue with all</button></div>`);
  $("modal-box").classList.add("lg");
  const b = $("modal-box");
  b.querySelector('[data-x="cancel"]').onclick = closeModal;
  b.querySelector('[data-x="skip"]').onclick = () => { closeModal(); onChoice("skip"); };
  b.querySelector('[data-x="go"]').onclick = () => { closeModal(); onChoice("go"); };
}

/* Only when "drop tables the tool could not identify" is ticked: what exactly would go. */
function wprUnknownDialog(sites, onChoice) {
  const rows = sites.map(s => {
    const total = s.unknown.reduce((a, t) => a + (t.rows || 0), 0);
    const list = s.unknown.slice(0, 10).map(t => `${esc(t.table)}${t.rows == null ? "" : ` (${t.rows} rows)`}`).join(", ");
    return `<div class="wpr-fold warn"><b>${esc(s.domain)}</b> · ${s.unknown.length} unrecognised table(s) · ${total} row(s)<br>
      <span class="mono" style="font-size:11.5px">${list}${s.unknown.length > 10 ? " …" : ""}</span></div>`;
  }).join("");
  openModal(`<div class="modal-h"><h2>Unrecognised tables will be dropped</h2>
    <p>The tool cannot tell which plugin owns these tables. They can hold real data, such as leads or form entries. The new database will not have them; only the full backup (.sql) keeps them.</p></div>
    <div class="sum-body" style="max-height:320px;overflow-y:auto">${rows}</div>
    <div class="modal-f" style="flex-wrap:wrap;gap:8px"><button class="btn" data-x="cancel">Cancel</button>
      <button class="btn btn-blue" data-x="keep">Keep these tables instead</button>
      <button class="btn btn-abort" data-x="drop">Drop them anyway</button></div>`);
  $("modal-box").classList.add("lg");
  const b = $("modal-box");
  b.querySelector('[data-x="cancel"]').onclick = closeModal;
  b.querySelector('[data-x="keep"]').onclick = () => { closeModal(); onChoice("keep"); };
  b.querySelector('[data-x="drop"]').onclick = () => { closeModal(); onChoice("drop"); };
}

async function wprStart(btn) {
  const sid = $("wpr-server").value;
  let domains = Array.from(state.wprSelected);
  if (!domains.length && !$("wpr-manual-wrap").hidden) {
    domains = $("wpr-domains").value.split("\n").map(x => x.trim()).filter(x => x && !x.startsWith("#"));
  }
  if (!sid) { toast("Server required", "Pick the server first.", "warn"); return; }
  if (!domains.length) { toast("Add the websites", "Select at least one site.", "warn"); return; }
  if (!$("wpr-wp-zip").value) { toast("WordPress package", "Drop your WordPress zip in the box first.", "warn"); return; }

  btn.disabled = true;
  const pt = progressToast("Checking the sites…", "Reading each database (read-only)…");
  const [health, scan] = await Promise.all([
    api("/api/wprebuild/health", { server_id: sid }),
    api("/api/wprebuild/inspect", { server_id: sid, domains }),
  ]);
  btn.disabled = false;
  if (health && health.ok) wprShowHealth(health.health);
  if (health && health.blocked) { pt.settle("err", "Cannot start", "The server's disk is too full. See the console."); return; }
  if (!scan || !scan.ok) { pt.settle("err", "Check failed", (scan && scan.error) || "Could not read the sites."); return; }
  pt.settle("ok", "Sites checked", `${scan.sites.length} site(s) read`);

  const bad = (scan.unreadable || []).map(x => x.domain);
  if (bad.length) toast("Not WordPress or unreadable", `${bad.join(", ")} will be skipped.`, "warn");
  domains = domains.filter(d => !bad.includes(d));
  if (!domains.length) return;

  const foreign = scan.foreign || [];
  const go = (list) => confirmDialog("Start rebuild",
    `Rebuild and clean ${list.length} site(s) on this server? Each gets a full backup first, and the old site is restored from it if the rebuild fails after the point of no return.`,
    () => wprLaunch(list, btn));
  const afterForeign = () => {
    if (!foreign.length) { go(domains); return; }
    wprForeignDialog(foreign, (choice) => {
      if (choice === "skip") {
        const skip = new Set(foreign.map(f => f.domain));
        const rest = domains.filter(d => !skip.has(d));
        if (!rest.length) { toast("Nothing left", "Every selected site was skipped.", "warn"); return; }
        go(rest);
      } else go(domains);
    });
  };
  const unknown = (scan.unknown || []).filter(s => domains.includes(s.domain));
  if ($("wpr-unknown-tables").checked && unknown.length) {
    wprUnknownDialog(unknown, (choice) => {
      if (choice === "keep") { $("wpr-unknown-tables").checked = false; toast("Tables kept", "Unrecognised tables will stay in the new database.", "info"); }
      afterForeign();
    });
  } else afterForeign();
}

/* ---------------------------- click handling ---------------------------- */
document.addEventListener("click", async (e) => {
  const t = e.target.closest("[data-wpr]");
  if (t) {
    const act = t.dataset.wpr;
    if (act === "fetch") {
      const sid = $("wpr-server").value;
      if (!sid) { toast("Server required", "Pick the server first.", "warn"); return; }
      t.disabled = true;
      const pt = progressToast("Scanning the server…", "Listing every WordPress installation…");
      const r = await api("/api/wprebuild/sites", { server_id: sid });
      t.disabled = false;
      if (!r.ok) { pt.settle("err", "Scan failed", r.error); return; }
      state.wprSites = r.sites || [];
      state.wprSelected = new Set(state.wprSites.filter(s => !s.suspended).map(s => s.domain));
      wprRenderSites();
      pt.settle("ok", "Sites loaded", `${state.wprSites.length} WordPress site(s) on ${r.server}`);
    } else if (act === "sel-all") { wprFiltered().forEach(s => state.wprSelected.add(s.domain)); wprRenderSites(); }
    else if (act === "sel-none") { wprFiltered().forEach(s => state.wprSelected.delete(s.domain)); wprRenderSites(); }
    else if (act === "manual") { $("wpr-manual-wrap").hidden = !$("wpr-manual-wrap").hidden; }
    else if (act === "manual-use") {
      const list = $("wpr-domains").value.split("\n").map(x => x.trim().toLowerCase()).filter(x => x && !x.startsWith("#"));
      state.wprSelected = new Set(list);
      state.wprSites = list.map(d => ({ domain: d, user: "", suspended: false }));
      wprRenderSites();
    } else if (act === "zip-delete") {
      const name = $("wpr-wp-zip").value;
      if (!name) { toast("Nothing to remove", "No package uploaded.", "warn"); return; }
      confirmDialog("Remove package", `Remove ${name} from the tool?`, async () => {
        const r = await api("/api/wprebuild/delete_wp", { name });
        if (!r.ok) { toast("Failed", r.error, "err"); return; }
        await wprLoadPackages();
      }, true);
    } else if (act === "start") { wprStart(t); }
    else if (act === "jobs-refresh") {
      await Promise.all([wprLoadJobs(), wprLoadPackages()]);
      toast("Refreshed", "Reports reloaded.", "ok");
    } else if (act === "jobs-purge") {
      const picked = wprSiteList().filter(s => state.wprJobSel.has(s.key) && s.scratch_count);
      if (!picked.length) { toast("Nothing to purge", "Tick sites that still have scratch left.", "warn"); return; }
      const byJob = {};
      picked.forEach(s => (byJob[s.job] = byJob[s.job] || []).push(s.domain));
      confirmDialog("Purge scratch", `Delete the scratch of ${picked.length} site(s)? Full backups are not touched.`, async () => {
        const pt = progressToast("Purging…", `${picked.length} site(s)`);
        let items = 0, problems = [];
        for (const job of Object.keys(byJob)) {
          const r = await api("/api/wprebuild/purge", { job, domains: byJob[job] });
          if (!r.ok) { problems.push(r.error); continue; }
          items += (r.items || []).length;
          problems = problems.concat(r.errors || []);
        }
        pt.settle(items ? "ok" : "warn", "Purge finished", `${items} item(s) removed`);
        if (problems.length) toast("Some items stayed", problems.slice(0, 3).join("; "), "warn");
        await wprLoadJobs();
      }, true);
    } else if (act === "jobs-delete") {
      const jobs = [...new Set(Array.from(state.wprJobSel).map(k => k.slice(0, k.indexOf("|"))))];
      if (!jobs.length) { toast("Nothing ticked", "Tick the sites whose run you want to delete.", "warn"); return; }
      const inRuns = (state.wprJobs || []).filter(j => jobs.includes(j.job)).reduce((n, j) => n + (j.sites || []).length, 0);
      confirmDialog("Delete reports",
        `Delete the stored report of ${jobs.length} run(s) — ALL ${inRuns} site(s) in ${jobs.length > 1 ? "them" : "it"}, not only the ticked ones? The scratch is purged first, and the reports stay if that fails. Full backups stay on the server and stay listed under Protected backups.`,
        async () => {
          const pt = progressToast("Purging, then deleting…", `${jobs.length} run(s)`);
          const r = await api("/api/wprebuild/delete_job", { jobs });
          if (!r.ok) { pt.settle("err", "Reports kept", r.error); await wprLoadJobs(); return; }
          state.wprJobSel.clear();
          pt.settle("ok", "Deleted", `${(r.removed || []).length} report(s) removed after the purge.`);
          await wprLoadJobs();
        }, true);
    } else if (act === "backups-delete") {
      const picked = (state.wprBackups || []).filter(b => state.wprBackupSel.has(wprBackupKey(b)));
      if (!picked.length) { toast("Nothing ticked", "Tick the backups you want to delete.", "warn"); return; }
      confirmDialog("Delete full backups",
        `Permanently delete the full backup (tar.gz and .sql) of ${picked.map(b => b.domain).join(", ")} from the server? After this the old site can no longer be restored from them.`,
        async () => {
          const pt = progressToast("Deleting backups…", `${picked.length} backup(s)`);
          const r = await api("/api/wprebuild/delete_backups", { items: picked.map(b => ({ server_id: b.server_id, tar: b.tar, sql: b.sql })) });
          if (!r.ok) { pt.settle("err", "Failed", r.error); return; }
          pt.settle((r.removed || []).length ? "ok" : "warn", "Backups deleted", `${(r.removed || []).length} removed`);
          if (r.errors && r.errors.length) toast("Some stayed", r.errors.slice(0, 3).join("; "), "warn");
          state.wprBackupSel.clear();
          await wprLoadJobs();
        }, true);
    }
    return;
  }
  const rep = e.target.closest("[data-wpr-report]");
  if (rep && !rep.dataset.job && $("view-wp_rebuild").classList.contains("active")) {
    // a card on the live board: its run is the newest one
    const job = (state.wprJobs[0] || {}).job;
    if (job) wprOpenReport(job, rep.dataset.wprReport);
    else toast("Report", "The report appears once the site has finished.", "warn");
  }
});

document.querySelectorAll('.nav-btn[data-view="wp_rebuild"]').forEach(btn => btn.addEventListener("click", async () => {
  wprPopulateServers();
  await wprLoadMeta();
  wprLoadPackages();
  wprLoadJobs();
}));
wprPopulateServers();
wprLoadMeta().then(() => restoreSummary("wp_rebuild"));
