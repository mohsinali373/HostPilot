"use strict";
const $ = (id) => document.getElementById(id);
const state = {
  config: { cf_accounts: [], whm_servers: [], whm_config: {}, settings: {} },
  dnsTemplate: [],
  cfZones: [],
  cfZoneSel: new Set(),
  dm: null,
  results: {},
  rows: {},
  jobs: {},
  xferConnected: false,
};

// The account this page was opened for (written into the page by the server). Sent with every request so the
// server can tell when another tab has signed a different account in on this browser.
const PAGE_USER = (document.querySelector('meta[name="suite-user"]') || {}).content || "";

async function api(url, body, method) {
  // never answer a GET from the browser cache: the reports table kept showing
  // the state from before a purge until the page was reloaded
  const opt = { method: method || (body ? "POST" : "GET"), headers: { "Content-Type": "application/json" }, cache: "no-store" };
  if (PAGE_USER) opt.headers["X-Suite-User"] = PAGE_USER;
  if (body) opt.body = JSON.stringify(body);
  const r = await fetch(url, opt);
  let data = {};
  try { data = await r.json(); } catch (e) {}
  if (r.status === 401 && data && data.auth === false && !location.pathname.startsWith("/login")) {
    window.location.href = "/login" + (data.switched ? "?switched=1" : "");
  }
  return data;
}

function toast(title, msg, kind) {
  const t = document.createElement("div");
  t.className = "toast " + (kind || "");
  t.innerHTML = `<div class="t-title">${esc(title)}</div>${msg ? `<div class="t-msg">${esc(msg)}</div>` : ""}`;
  $("toasts").appendChild(t);
  setTimeout(() => { t.style.opacity = "0"; setTimeout(() => t.remove(), 300); }, kind === "err" ? 6500 : 4000);
}
function progressToast(title, msg) {
  const t = document.createElement("div");
  t.className = "toast";
  t.innerHTML = `<div class="t-title"><span class="spinner"></span><span class="pt-title">${esc(title)}</span> <span class="pt-timer">0.0s</span></div>${msg ? `<div class="t-msg">${esc(msg)}</div>` : ""}`;
  $("toasts").appendChild(t);
  const start = Date.now();
  const timer = setInterval(() => {
    const el = t.querySelector(".pt-timer");
    if (el) el.textContent = ((Date.now() - start) / 1000).toFixed(1) + "s";
  }, 100);
  return {
    settle(kind, newTitle, newMsg) {
      clearInterval(timer);
      const secs = ((Date.now() - start) / 1000).toFixed(1);
      t.className = "toast " + (kind || "");
      t.innerHTML = `<div class="t-title">${esc(newTitle)} <span class="muted">(${secs}s)</span></div>${newMsg ? `<div class="t-msg">${esc(newMsg)}</div>` : ""}`;
      setTimeout(() => { t.style.opacity = "0"; setTimeout(() => t.remove(), 300); }, (kind === "err" || kind === "warn") ? 8500 : 4500);
    },
    // dismiss without leaving a message behind (a modal is taking over)
    close() {
      clearInterval(timer);
      t.style.opacity = "0";
      setTimeout(() => t.remove(), 300);
    }
  };
}

/* Byte size for the eye - same output as wp_clean_engine.human() on the server. */
function human(bytes) {
  let n = Number(bytes);
  if (!isFinite(n) || n <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  for (let i = 0; i < units.length; i++) {
    if (n < 1024 || i === units.length - 1) {
      return i === 0 ? `${Math.round(n)} B` : `${n.toFixed(1)} ${units[i]}`;
    }
    n /= 1024;
  }
}
function esc(s) { return String(s == null ? "" : s).replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c])); }

function openModal(html) { $("modal-box").className = "modal"; $("modal-box").innerHTML = html; $("modal").hidden = false; }
function closeModal() { $("modal").hidden = true; $("modal-box").innerHTML = ""; }
$("modal").addEventListener("click", (e) => { if (e.target.id === "modal") closeModal(); });

function confirmDialog(title, message, onYes, danger) {
  openModal(`
    <div class="modal-h"><h2>${esc(title)}</h2><p>${esc(message)}</p></div>
    <div class="modal-f">
      <button class="btn" data-x="cancel">Cancel</button>
      <button class="btn ${danger ? "btn-abort" : "btn-blue"}" data-x="ok">Confirm</button>
    </div>`);
  $("modal-box").querySelector('[data-x="cancel"]').onclick = closeModal;
  $("modal-box").querySelector('[data-x="ok"]').onclick = () => { closeModal(); onYes(); };
}

// The page the user is on is remembered (per account, in this browser), so a reload comes back to the same tool.
const VIEW_KEY = () => "suite_view_" + ((typeof ME !== "undefined" && ME && ME.username) || "");
const WPOP_KEY = () => "suite_wpop_" + ((typeof ME !== "undefined" && ME && ME.username) || "");
function rememberView(view, wpOp) {
  try { localStorage.setItem(VIEW_KEY(), view); if (wpOp) localStorage.setItem(WPOP_KEY(), wpOp); } catch (e) { /* private mode: the first tool opens after a reload */ }
}
function recallView() { try { return localStorage.getItem(VIEW_KEY()) || ""; } catch (e) { return ""; } }

// The side menu and the page come back scrolled to where they were too (per account, in this browser; the page
// position is kept per tool). Saving starts only after the restore, so the first paint at the top never wins.
const SCROLL_KEY = () => "suite_scroll_" + ((typeof ME !== "undefined" && ME && ME.username) || "");
function readScroll() { try { return JSON.parse(localStorage.getItem(SCROLL_KEY()) || "{}") || {}; } catch (e) { return {}; } }
function saveScroll() {
  const s = readScroll(), nav = document.querySelector(".sidebar .nav"), view = document.querySelector(".view.active");
  if (nav) s.nav = nav.scrollTop;
  if (view) { s.page = s.page || {}; s.page[view.id] = Math.round(window.scrollY); }
  try { localStorage.setItem(SCROLL_KEY(), JSON.stringify(s)); } catch (e) { /* private mode: it opens at the top */ }
}
let scrollSaveTimer = 0, scrollRestored = false;
function queueSaveScroll() { clearTimeout(scrollSaveTimer); scrollSaveTimer = setTimeout(saveScroll, 200); }
function restoreScroll() {
  if (scrollRestored) return;
  scrollRestored = true;
  const s = readScroll(), nav = document.querySelector(".sidebar .nav");
  if (nav) {
    if (typeof s.nav === "number") nav.scrollTop = s.nav;
    else { const a = nav.querySelector(".nav-btn.active, .nav-sub-btn.active"); if (a) a.scrollIntoView({ block: "nearest" }); }
  }
  const view = document.querySelector(".view.active");
  const y = view && s.page ? s.page[view.id] : 0;
  let moved = false;
  const stop = () => { moved = true; };
  ["wheel", "touchstart", "keydown", "mousedown"].forEach(ev => window.addEventListener(ev, stop, { once: true, passive: true }));
  if (y > 0) {
    // the tool's tables fill in a moment later, so try again while the page is still too short to reach y
    let tries = 0;
    const go = () => { if (moved) return; window.scrollTo(0, y); if (Math.abs(window.scrollY - y) > 2 && ++tries < 12) setTimeout(go, 250); };
    go();
  }
  if (nav) nav.addEventListener("scroll", queueSaveScroll, { passive: true });
  window.addEventListener("scroll", queueSaveScroll, { passive: true });
  window.addEventListener("pagehide", saveScroll);
}
function switchView(view) {
  document.querySelectorAll(".view").forEach(v => v.classList.remove("active"));
  const el = $("view-" + view);
  if (el) { el.classList.add("active"); rememberView(view); }
}
function setActiveNav(view, wpOp) {
  document.querySelectorAll(".nav-btn").forEach(b => b.classList.remove("active"));
  document.querySelectorAll(".nav-sub-btn").forEach(b => b.classList.remove("active"));
  if (view === "wp") {
    const grp = document.querySelector('.nav-group[data-tool="wp"]');
    if (grp) { grp.classList.add("open"); const s = $("wp-sub"); if (s) s.hidden = false; }
    const sub = document.querySelector(`.nav-sub-btn[data-wp-op="${wpOp || "password"}"]`);
    if (sub) sub.classList.add("active");
  } else {
    const nb = document.querySelector(`.nav-btn[data-view="${view}"]`);
    if (nb) nb.classList.add("active");
  }
}
document.querySelectorAll(".nav-btn[data-view]").forEach(btn => {
  btn.addEventListener("click", () => {
    switchView(btn.dataset.view);
    setActiveNav(btn.dataset.view);
    if (btn.dataset.view === "wp_migrate") { wpmPopulateServers(); wpmLoadWpPackages(); wpmLoadJobs(); }
    if (btn.dataset.view === "users") { loadUsers(); loadLogs(); }
    if (btn.dataset.view === "mylogs") loadMyLogs();
    if (btn.dataset.view === "whm") loadStorage();
  });
});

const wpParent = $("wp-parent");
if (wpParent) wpParent.addEventListener("click", () => {
  const grp = document.querySelector('.nav-group[data-tool="wp"]');
  const open = grp.classList.toggle("open");
  $("wp-sub").hidden = !open;
});

document.querySelectorAll(".nav-sub-btn").forEach(btn => {
  btn.addEventListener("click", () => {
    switchView("wp"); setActiveNav("wp", btn.dataset.wpOp); wpSetOp(btn.dataset.wpOp); rememberView("wp", btn.dataset.wpOp);
  });
});

const _sidebar = document.querySelector(".sidebar");
const _navBackdrop = $("navBackdrop");
function toggleNav(open) {
  const willOpen = open === undefined ? !_sidebar.classList.contains("open") : open;
  _sidebar.classList.toggle("open", willOpen);
  if (_navBackdrop) _navBackdrop.classList.toggle("show", willOpen);
}
if ($("navToggle")) $("navToggle").addEventListener("click", () => toggleNav());
if (_navBackdrop) _navBackdrop.addEventListener("click", () => toggleNav(false));
document.querySelectorAll('.nav-btn[data-view], .nav-sub-btn').forEach(b => b.addEventListener("click", () => toggleNav(false)));

// the theme is each user's own: kept with the account on the server, and per account in this browser
const THEME_KEY = () => "suite_theme_" + PAGE_USER;
function applyTheme(t) {
  document.documentElement.setAttribute("data-theme", t === "Dark" ? "dark" : "light");
  try { localStorage.setItem(THEME_KEY(), t); } catch (e) { /* private mode */ }
}
$("themeToggle").addEventListener("click", () => {
  const cur = document.documentElement.getAttribute("data-theme") === "dark" ? "Light" : "Dark";
  applyTheme(cur);
  api("/api/settings", { theme: cur });
});

// One account per browser: when another tab signs in (a different account) or out, this tab is signed out too.
// The other tab pings through localStorage; coming back to this tab checks as well. A stale answer is a 401,
// which api() turns into a redirect to the login screen.
function sessionGuard() { if (PAGE_USER) api("/api/me"); }
window.addEventListener("storage", (e) => { if (e.key === "suite_auth_ping") sessionGuard(); });
document.addEventListener("visibilitychange", () => { if (!document.hidden) sessionGuard(); });

let ME = null;
async function loadMe() {
  const r = await api("/api/me");
  if (!r || !r.ok) { window.location.href = "/login" + (r && r.switched ? "?switched=1" : ""); return null; }
  ME = r.user; ME.all_tools = r.all_tools || []; ME.tool_labels = r.tool_labels || {}; ME.prefs = r.prefs || {};
  $("userName").textContent = ME.username;
  $("userRole").textContent = ME.role === "admin" ? "Administrator" : "User";
  $("userAvatar").textContent = (ME.username[0] || "U");
  applyAccess();
  return ME;
}
function canUse(tool) { return ME && (ME.role === "admin" || (ME.tools || []).includes(tool)); }
function applyAccess() {
  const admin = ME.role === "admin";
  ["ssl", "cf_setup", "whm_db", "site_builder", "migrator", "purge", "dns_manager", "redirect", "suspend", "transfer", "wp_migrate", "wp_rebuild", "updates"].forEach(t => {
    const nb = document.querySelector(`.nav-btn[data-view="${t}"]`);
    if (nb) nb.hidden = !canUse(t);
  });
  const wpGrp = document.querySelector('.nav-group[data-tool="wp"]');
  if (wpGrp) wpGrp.hidden = !canUse("wp");
  ["cf", "whm", "licences", "terminal"].forEach(v => { const nb = document.querySelector(`.nav-btn[data-view="${v}"]`); if (nb) nb.hidden = !canUse(v); });
  document.querySelectorAll('.nav-btn[data-admin="1"]').forEach(b => b.hidden = !admin);
  document.querySelectorAll('.nav-btn[data-user="1"]').forEach(b => b.hidden = admin);
  const storageCard = $("whm-storage-card"); if (storageCard) storageCard.hidden = !admin;

  const order = ["ssl", "cf_setup", "whm_db", "site_builder", "migrator", "purge", "dns_manager", "redirect", "suspend", "transfer", "wp_migrate", "wp_rebuild", "updates", "wp", "mylogs", "cf", "whm", "licences", "terminal", "users"];
  const allowed = order.filter(v => {
    if (v === "wp") return canUse("wp");
    if (v === "mylogs") return !admin;
    if (v === "users") return admin;
    return canUse(v);
  });
  const saved = recallView();
  const first = allowed.includes(saved) ? saved : allowed[0];      // after a reload: the page the user was on, if they may still use it
  document.querySelectorAll(".view").forEach(v => v.classList.remove("active"));
  if (first === "wp") { let op = "password"; try { op = localStorage.getItem(WPOP_KEY()) || op; } catch (e) { /* ignore */ } switchView("wp"); setActiveNav("wp", op); wpSetOp(op); }
  else if (first) {
    switchView(first); setActiveNav(first);
    // what a click on that menu entry loads
    if (first === "wp_migrate") { wpmPopulateServers(); wpmLoadWpPackages(); wpmLoadJobs(); }
    if (first === "users") { loadUsers(); loadLogs(); }
    if (first === "mylogs") loadMyLogs();
    if (first === "whm") loadStorage();
  }
  restoreScroll();
}
$("logoutBtn").addEventListener("click", async () => {
  if (typeof wipeSummaries === "function") wipeSummaries();     // the next user of this browser must not see them
  const lo = await api("/api/logout", {});
  try { localStorage.setItem("suite_auth_ping", String(Date.now())); } catch (e) { /* private mode */ }
  window.location.href = "/login" + (lo && lo.switched ? "?switched=1" : "");
});

async function loadConfig() {
  const c = await api("/api/config");
  state.config = c;
  populateServerScope(c);
  $("db-linked").textContent = "Linked WHM Server: " + (c.scope_label || c.active_host || "Not Configured");
  $("ssl-cf").textContent = (c.cf_accounts || []).length;

  if (!$("cf-ip").value && c.active_host && c.active_host !== "Not Set") $("cf-ip").value = c.active_host;
  populateAccountDropdowns();
  sbPopulate(c);
  populateTransferServers();
  wpmPopulateServers();
  if (typeof wprPopulateServers === "function") wprPopulateServers();
  ["sus-server", "wp-server"].forEach(fillScanServerPicker);
  renderCfAccountsTable();
  renderWhmTable();
}
function resetXferConnBtn() {
  state.xferConnected = false;
  const btn = $("xfer-conn-btn");
  if (btn) {
    btn.textContent = "Test Server Connection";
    btn.className = "btn btn-ghost btn-block mt-sm";
  }
  if ($("xfer-test-info")) $("xfer-test-info").textContent = "";
}
/* The servers ticked under Working Servers - the only ones a tool may pick from. */
function scopedServers() {
  const c = state.config || {};
  const on = new Set(c.active_ids || []);
  return (c.whm_servers || []).filter(s => on.has(s.id));
}
/* Account Suspend / WordPress Manage: scan one Working Server or all of them. */
function fillScanServerPicker(id) {
  const sel = $(id); if (!sel) return;
  const keep = sel.value;
  sel.innerHTML = '<option value="">All servers</option>' + scopedServers().map(s => `<option value="${esc(s.id)}">${esc(s.name || s.host)}</option>`).join("");
  sel.value = [...sel.options].some(o => o.value === keep) ? keep : "";
}
/* After a scan: filter by server, plus "Duplicates" when a site is on more than one server. */
function fillResultServerFilter(id, rows) {
  const sel = $(id); if (!sel) return;
  const keep = sel.value;
  const names = [...new Set(rows.map(r => r.server).filter(Boolean))].sort();
  const dups = new Set(rows.filter(r => r.dup).map(r => r.domain)).size;
  sel.innerHTML = '<option value="">All servers</option>' + names.map(n => `<option value="${esc(n)}">${esc(n)}</option>`).join("")
    + (dups ? `<option value="__dup">Duplicates (${dups})</option>` : "");
  sel.value = [...sel.options].some(o => o.value === keep) ? keep : "";
}
function serverFilterMatch(id, r) {
  const v = ($(id) || {}).value || "";
  return !v || (v === "__dup" ? !!r.dup : r.server === v);
}
/* Site name; when the site is on several servers the copy Cloudflare points to gets a dot and "Live". */
function siteCell(r) {
  const live = r.dup && r.live;
  return `<td title="${esc(r.domain)}"><span class="site-name">${live ? '<i class="live-dot" aria-hidden="true"></i>' : ""}${esc(r.domain)}${live ? '<span class="live-chip">Live</span>' : ""}</span></td>`;
}
function populateTransferServers() {
  const srvs = scopedServers();
  const src = $("xfer-src-server");
  const dest = $("xfer-dest-server");
  if (!src || !dest) return;
  const prevSrc = src.value;
  const prevDest = dest.value;
  const opts = srvs.map(s => `<option value="${esc(s.id)}">${esc(s.name || s.host)} (${esc(s.host)})</option>`).join("");
  src.innerHTML = opts;
  dest.innerHTML = opts;
  if (prevSrc && srvs.some(s => s.id === prevSrc)) src.value = prevSrc;
  if (prevDest && srvs.some(s => s.id === prevDest)) dest.value = prevDest;
  else if (srvs.length > 1) dest.selectedIndex = 1;
  if (!src._initConnReset) {
    src._initConnReset = true;
    src.addEventListener("change", resetXferConnBtn);
    dest.addEventListener("change", resetXferConnBtn);
  }
}
function populateServerScope(c) {
  const list = $("scopeList");
  if (!list) return;
  const servers = c.servers || [];
  const activeSet = new Set(c.active_ids || []);
  list.innerHTML = servers.map(s => `<label class="scope-opt"><input type="checkbox" class="scope-cb" value="${esc(s.id)}" ${activeSet.has(s.id) ? "checked" : ""}><span title="${esc(s.host || "")}">${esc(s.name || s.host)}</span></label>`).join("");
  if ($("scopeAll")) $("scopeAll").checked = servers.length > 0 && activeSet.size >= servers.length;
  if ($("scopeBtnText")) $("scopeBtnText").textContent = c.scope_label || "—";
}
async function applyServerScope() {
  const ids = [...document.querySelectorAll(".scope-cb:checked")].map(c => c.value);
  const r = await api("/api/server_scope", { ids });
  if (!r.ok) { toast("Failed", r.error || "Could not update active servers.", "err"); await loadConfig(); return; }
  await loadConfig();
  if (!ids.length) toast("No server selected", "Every tool is paused until you tick a server.", "warn");
  else toast("Active servers updated", state.config.scope_label || "", "ok");
}
(function initScopeDD() {
  const dd = $("scopeDD"), btn = $("scopeBtn"), panel = $("scopePanel"), allCb = $("scopeAll");
  if (!dd) return;
  btn.addEventListener("click", (e) => { e.stopPropagation(); const open = dd.classList.toggle("open"); panel.hidden = !open; });
  document.addEventListener("click", (e) => { if (!dd.contains(e.target)) { dd.classList.remove("open"); panel.hidden = true; } });
  panel.addEventListener("click", (e) => e.stopPropagation());
  allCb.addEventListener("change", () => { document.querySelectorAll(".scope-cb").forEach(c => c.checked = allCb.checked); applyServerScope(); });
  panel.addEventListener("change", (e) => { if (e.target.classList.contains("scope-cb")) applyServerScope(); });
})();

function populateAccountDropdowns() {
  const names = (state.config.cf_accounts || []).map(a => a.name);
  ["cf-account", "pur-account"].forEach(id => {
    const sel = $(id); const prev = sel.value;
    sel.innerHTML = names.map(n => `<option>${esc(n)}</option>`).join("");
    if (names.includes(prev)) sel.value = prev;
  });
}

function countLines(txt, allowHashStrip) {
  return txt.split("\n").map(l => l.trim()).filter(l => l && !l.startsWith("#")).length;
}
const counters = [
  ["ssl-domains", "ssl-qcount", "ssl-total", "ssl-queued"],
  ["cf-domains", "cf-qcount", "cf-total", "cf-queued"],
  ["db-domains", "db-qcount", "db-total", "db-queued"],
  ["mig-domains", "mig-qcount", "mig-total", "mig-queued"],
  ["pur-domains", "pur-qcount", "pur-total", "pur-queued"],
  ["xfer-accounts", "xfer-qcount", "xfer-total", "xfer-queued"],
  ["wpm-domains", "", "wpm-total"],
];
counters.forEach(([ta, qc, tot, qtot]) => {
  const upd = () => {
    const n = countLines($(ta).value);
    // not every tool has all four elements - a missing one must not kill the loop
    if (qc && $(qc)) $(qc).textContent = n + " domain" + (n === 1 ? "" : "s");
    if (tot && $(tot)) $(tot).textContent = n;
    if (qtot && $(qtot)) $(qtot).textContent = n;
  };
  $(ta).addEventListener("input", upd);
});
function refreshAllCounters() {
  counters.forEach(([ta, qc, tot, qtot]) => {
    const n = countLines($(ta).value);
    // not every tool has all four elements - a missing one must not kill the loop
    if (qc && $(qc)) $(qc).textContent = n + " domain" + (n === 1 ? "" : "s");
    if (tot && $(tot)) $(tot).textContent = n;
    if (qtot && $(qtot)) $(qtot).textContent = n;
  });
}

const WHM_FETCH_UI = {
  ssl: { filter: "ssl-whm-filter", ta: "ssl-domains", info: "ssl-whm-info" },
  migrator: { filter: "mig-whm-filter", ta: "mig-domains", info: "mig-whm-info" },
  purge: { filter: "pur-whm-filter", ta: "pur-domains", info: "pur-whm-info" },
};
state.whmDomains = { ssl: [], migrator: [], purge: [] };
function populateWhmDomains(key) {
  const ui = WHM_FETCH_UI[key];
  if (!ui) return;
  const items = state.whmDomains[key] || [];
  if (!items.length) return;
  const f = $(ui.filter) ? $(ui.filter).value : "ALL";
  const shown = items.filter(it => f === "ACTIVE" ? !it.suspended : f === "SUSPENDED" ? it.suspended : true);
  const el = $(ui.ta);
  el.value = shown.map(it => it.domain).join("\n");
  el.dispatchEvent(new Event("input"));
  if ($(ui.info)) {
    const susp = items.filter(it => it.suspended).length;
    $(ui.info).textContent = `${shown.length} loaded · ${items.length - susp} active · ${susp} suspended`;
  }
}
Object.entries(WHM_FETCH_UI).forEach(([key, ui]) => {
  const sel = $(ui.filter);
  if (sel) sel.addEventListener("change", () => populateWhmDomains(key));
});

document.addEventListener("click", async (e) => {
  const imp = e.target.closest("[data-import]");
  if (imp) { importFile(imp.dataset.import); return; }
  const pst = e.target.closest("[data-paste]");
  if (pst) { try { const t = await navigator.clipboard.readText(); const el = $(pst.dataset.paste); el.value += t; el.dispatchEvent(new Event("input")); } catch (x) { toast("Clipboard blocked", "Paste manually with Ctrl+V.", "warn"); } return; }
  const clr = e.target.closest("[data-clear]");
  if (clr) {
    const el = $(clr.dataset.clear); el.value = ""; el.dispatchEvent(new Event("input"));
    // the transfer queue is rebuilt from the fetched list, so drop that too
    if (clr.dataset.clear === "xfer-accounts" && typeof xferApplyFilter === "function") {
      state.xferAccounts = []; state.xferSrcName = "";
      if ($("xfer-filter")) $("xfer-filter").value = "";
      state.xferSearch = "";
      xferApplyFilter();
    }
    return;
  }
  const cc = e.target.closest("[data-clearcon]");
  if (cc) { $(cc.dataset.clearcon + "-console").innerHTML = ""; return; }
  const clrRes = e.target.closest("[data-clear-results]");
  if (clrRes) {
    const t = clrRes.dataset.clearResults;
    clearSummary(t);
    state.rows[t] = [];
    state.results[t] = [];
    if (t === "wp_migrate") {
      renderWpm([]);
    }
    if (t === "transfer") {
      renderTransfer([]);
      if ($("xfer-total")) $("xfer-total").textContent = "0";
      if ($("xfer-succ")) $("xfer-succ").textContent = "0";
      if ($("xfer-fail")) $("xfer-fail").textContent = "0";
      if ($("xfer-queued")) $("xfer-queued").textContent = "0";
    }
    toast("Cleared", "Results cleared.", "ok");
    return;
  }
});
function importFile(targetId) {
  const inp = document.createElement("input");
  inp.type = "file"; inp.accept = ".txt,text/plain,*/*";
  inp.onchange = () => {
    const f = inp.files[0]; if (!f) return;
    const rd = new FileReader();
    rd.onload = () => { const el = $(targetId); el.value = rd.result; el.dispatchEvent(new Event("input")); };
    rd.readAsText(f);
  };
  inp.click();
}

function appendLogs(consoleId, logs) {
  if (!logs || !logs.length) return;
  const box = $(consoleId);
  const frag = document.createDocumentFragment();
  const only = box.dataset.filter || "";
  logs.forEach(l => {
    const div = document.createElement("div");
    div.className = "l-" + l.level;
    div.innerHTML = `<span class="ts">[${l.ts}]</span> [${l.level}] ${esc(l.msg)}`;
    // lines of a bulk run start with the site in brackets; run-wide lines have none
    const m = /^\[([^\]\s]+\.[^\]\s]+)\]/.exec(l.msg || "");
    if (m) div.dataset.site = m[1].toLowerCase();
    if (only && div.dataset.site && div.dataset.site !== only) div.hidden = true;
    frag.appendChild(div);
  });
  box.appendChild(frag);
  box.scrollTop = box.scrollHeight;
}
/* Show one site's lines (plus the run-wide ones) in a console; "" shows everything. */
function filterConsole(consoleId, site) {
  const box = $(consoleId);
  if (!box) return;
  box.dataset.filter = (site || "").toLowerCase();
  box.querySelectorAll("div").forEach(d => { d.hidden = !!(box.dataset.filter && d.dataset.site && d.dataset.site !== box.dataset.filter); });
  box.scrollTop = box.scrollHeight;
}
function pill(status) { return `<span class="pill ${esc(status)}">${esc(status)}</span>`; }
function emptyRow(cols, msg) { return `<tr class="empty-row"><td colspan="${cols}">${esc(msg || "No results yet.")}</td></tr>`; }

/* ---- a run goes on on the server when the page reloads: the page joins it again ------------
   The running job of each tool is kept in this browser (for this account; wiped at logout). After a
   reload the page asks the server for that job from its first line, so the console, the progress, the
   rows and - if it ended meanwhile - the summary all come back. */
const JOB_STORE = "ssp.job:" + PAGE_USER + ":";          // per account: another user of this browser never sees it
function rememberJob(tool, rec) {
  try { localStorage.setItem(JOB_STORE + tool, JSON.stringify(Object.assign({ user: PAGE_USER, at: Date.now() }, rec))); } catch (e) { /* storage full or blocked */ }
}
function forgetJob(tool) { try { localStorage.removeItem(JOB_STORE + tool); } catch (e) { /* nothing kept */ } }
function rememberedJob(tool) {
  try {
    const r = JSON.parse(localStorage.getItem(JOB_STORE + tool) || "null");
    return r && r.id && r.user === PAGE_USER && Date.now() - (r.at || 0) < 3 * 86400000 ? r : null;
  } catch (e) { return null; }
}

/* ---- the form of a running tool comes back with its run --------------------------------------
   When a run starts, the tool's fields (lists, text, ticks, dropdowns, the picked sites) are kept on the server
   with that run; passwords, tokens and keys never are. After a reload - or in another tab of the same account -
   the page asks which runs are still going and fills those tools in again. A tool with no run going starts
   empty, as before. */
const FORM_SKIP = /pass|token|secret|priv|(^|-)key(-|$)/i;
function snapshotForm(tool) {
  const v = $("view-" + tool);
  if (!v) return null;
  const fields = {};
  v.querySelectorAll("input[id], textarea[id], select[id]").forEach(el => {
    if (["file", "password", "button", "submit"].includes(el.type) || FORM_SKIP.test(el.id)) return;
    fields[el.id] = (el.type === "checkbox" || el.type === "radio") ? { c: el.checked } : { v: el.value };
  });
  const picked = tool === "wp_migrate" ? state.wpmSelectedDomains : tool === "wp_rebuild" ? state.wprSelected : null;
  return { fields, sites: picked && picked.size ? Array.from(picked) : [] };
}
function keepRunForm(tool, jobId) {
  const form = snapshotForm(tool);
  if (form) api(`/api/job/${jobId}/form`, { form }).catch(() => { /* the run goes on; only the form is not kept */ });
}
function restoreRunForm(tool, form, tries) {
  const v = $("view-" + tool);
  if (!v || !form || !form.fields) return;
  tries = tries || 0;
  const waiting = {};                                   // dropdowns whose options are not loaded yet
  const els = Object.keys(form.fields).map(id => [$(id), form.fields[id]]).filter(([el]) => el && v.contains(el));
  els.sort((a, b) => (a[0].tagName === "SELECT" ? 0 : 1) - (b[0].tagName === "SELECT" ? 0 : 1));   // dropdowns first
  els.forEach(([el, f]) => {
    if ("c" in f) {
      if (el.checked !== f.c) { el.checked = f.c; el.dispatchEvent(new Event("change", { bubbles: true })); }
    } else if (el.value !== f.v) {
      if (el.tagName === "SELECT" && !Array.from(el.options).some(o => o.value === f.v)) { waiting[el.id] = f; return; }
      el.value = f.v;
      el.dispatchEvent(new Event(el.tagName === "SELECT" ? "change" : "input", { bubbles: true }));
    }
  });
  if (!tries && form.sites && form.sites.length) {      // the sites ticked in the list come back as a typed list
    const ta = $(tool === "wp_migrate" ? "wpm-domains" : "wpr-domains");
    if (ta) {
      ta.value = form.sites.join("\n");
      const box = ta.closest("[hidden]"); if (box) box.hidden = false;
      ta.dispatchEvent(new Event("input", { bubbles: true }));
    }
    if (tool === "wp_migrate") state.wpmSelectedDomains = new Set(form.sites);
    if (tool === "wp_rebuild" && typeof wprRenderSites === "function") {
      state.wprSelected = new Set(form.sites);
      state.wprSites = form.sites.map(d => ({ domain: d, user: "", suspended: false }));
      wprRenderSites();
    }
  }
  if (Object.keys(waiting).length && tries < 8) setTimeout(() => restoreRunForm(tool, { fields: waiting }, tries + 1), 700);
}

async function startJob(tool, startUrl, payload, ui) {
  const res = await api(startUrl, payload);
  if (!res.ok) { toast("Cannot start", res.error || "Failed to start job.", "err"); return; }
  state.jobs[tool] = res.job_id;
  rememberJob(tool, { id: res.job_id });
  keepRunForm(tool, res.job_id);
  ui.startBtn.disabled = true; ui.stopBtn.disabled = false;
  renderWorkProgress(ui.bar, ui.pct, ui.status, { current: "Preparing work…" }, "running");
  pollJob(tool, res.job_id, ui, 0);
}
/* A poll answers null when the network or the proxy failed, so one blip never
   ends the loop: the run goes on on the server whether or not this page can
   see it. Only "that run is not known" (the app restarted) ends it. */
async function apiPoll(url) {
  try {
    const d = await api(url);
    if (d && d.skipped && d.skipped.length) {
      const m = /\/api\/job\/([^/?]+)/.exec(url);
      if (m) showBusyDomains(m[1], d.skipped);
    }
    return d && typeof d === "object" && "ok" in d ? d : null;
  } catch (e) { return null; }
}

/* A domain another user is working on is skipped by the run; this popup says which one, who is on it and in which
   tool. It is cumulative per run: later skips are added to the same popup. Look comes from the shared .modal. */
const busyShown = {};
function showBusyDomains(jobId, list) {
  if (busyShown[jobId] === list.length) return;
  const box = $("modal-box");
  if (!$("modal").hidden && !box.querySelector(".busy-pop")) {      // another dialog is open: do not replace it
    setTimeout(() => showBusyDomains(jobId, list), 1500);
    return;
  }
  busyShown[jobId] = list.length;
  const n = list.length;
  const items = list.map(b => `
    <div class="busy-item">
      <div class="busy-dom">${esc(b.domain)}<span class="busy-tag">Skipped</span></div>
      <div class="busy-who">${esc(b.reason || `${b.affected_domain || b.domain}: ${b.user} is already working on it (${b.tool}).`)}</div>
    </div>`).join("");
  openModal(`
    <div class="busy-pop">
      <div class="modal-h"><h2>${n === 1 ? "Site skipped" : n + " sites skipped"}</h2>
        <p>${n === 1 ? "Another user is" : "Other users are"} already working on ${n === 1 ? "this site" : "these sites"}, so ${n === 1 ? "it was" : "they were"} left out of this run. Run ${n === 1 ? "it" : "them"} again once the other work has finished.</p></div>
      <div class="modal-b busy-list">${items}</div>
      <div class="modal-f"><button class="btn btn-blue" data-x="ok">OK</button></div>
    </div>`);
  box.querySelector('[data-x="ok"]').onclick = closeModal;
}
function pollLost(statusId, fails, retry) {
  const el = $(statusId);
  if (el) el.textContent = `Connection lost - retrying (${fails})... the run keeps going on the server.`;
  if (fails === 1) toast("Connection lost", "Retrying. The run keeps going on the server.", "warn");
  setTimeout(retry, Math.min(10000, 1500 + fails * 1000));
}
const POLL_GIVE_UP = 360;      // about an hour of failed polls in a row

async function pollJob(tool, jobId, ui, cursor, fails, opts) {
  if (state.jobs[tool] !== jobId) return;
  fails = fails || 0; opts = opts || {};
  let d = await apiPoll(`/api/job/${jobId}?since=${cursor}`);
  if (d === null) {
    fails++;
    if (fails <= POLL_GIVE_UP) { pollLost(ui.status, fails, () => pollJob(tool, jobId, ui, cursor, fails, opts)); return; }
    d = { ok: false, error: "Lost the connection for too long." };
  }
  if (!d.ok && opts.rejoin) {
    // the app was restarted since: that run is gone from memory - show the last kept summary instead
    forgetJob(tool); state.jobs[tool] = null;
    if (ui.startBtn) ui.startBtn.disabled = false; if (ui.stopBtn) ui.stopBtn.disabled = true;
    restoreSummary(tool);
    if ($(ui.status) && !$(ui.status).textContent.trim().length) $(ui.status).textContent = "Ready.";
    return;
  }
  if (!d.ok) {
    forgetJob(tool);
    ui.startBtn.disabled = false; if (ui.stopBtn) ui.stopBtn.disabled = true;
    $(ui.status).textContent = (d.error || "The run is not known to the server any more") +
      " - check the servers and the reports; it may still be running.";
    toast("Lost the run", d.error || "The server does not know this run any more.", "err");
    state.jobs[tool] = null;
    return;
  }
  if (fails) toast("Connection back", "The live view is up to date again.", "ok");
  if (opts.rejoin && opts.wasDone === undefined) opts.wasDone = d.status !== "running";
  appendLogs(ui.console, d.logs);
  cursor = d.log_cursor;
  renderWorkProgress(ui.bar, ui.pct, ui.status, d.progress, d.status);
  if (tool === "transfer") {
    const existing = state.rows[tool] || [];
    const incoming = d.rows || [];
    const merged = [...existing];
    for (const inc of incoming) {
      const idx = merged.findIndex(r => (inc.user && r.user === inc.user) || (inc.domain && r.domain === inc.domain));
      if (idx >= 0) {
        merged[idx] = Object.assign({}, merged[idx], inc);
      } else {
        merged.push(Object.assign({}, inc));
      }
    }
    merged.forEach((r, idx) => { r.num = idx + 1; });
    state.rows[tool] = merged;
    state.results[tool] = merged;
    ui.render(merged);
  } else {
    state.rows[tool] = d.rows;
    state.results[tool] = d.results;
    ui.render(d.rows);
  }
  if (d.status === "running") { setTimeout(() => pollJob(tool, jobId, ui, cursor, 0, opts), 700); return; }

  forgetJob(tool);
  if (ui.startBtn) ui.startBtn.disabled = false; if (ui.stopBtn) ui.stopBtn.disabled = true;
  renderWorkProgress(ui.bar, ui.pct, ui.status, d.progress, d.status);
  $(ui.status).textContent = d.summary || "Finished.";
  if (tool === "transfer") {
    ui.render(state.rows[tool] || []);
  } else {
    ui.render(d.rows);
  }
  if (ui.onDone) ui.onDone(d);
  state.jobs[tool] = null;
  toast("Run complete", d.summary || "", "ok");
  saveSummary(tool, d.summary || "Finished.");
  if (opts.rejoin && opts.wasDone) return;           // it had already ended before the reload: no popup, just the table back
  if ((d.results || []).length || (d.rows || []).length) {
    // only over its own tool: a finished run must not pop up on top of another tool
    if (toolIsVisible(tool)) showSummary(tool);
    else toast(TOOL_META[tool] || tool, "Its summary is kept - open that tool to see it.", "ok");
  }
}
async function stopJob(tool) {
  const id = state.jobs[tool]; if (!id) return;
  await api(`/api/job/${id}/stop`, {});
  toast("Abort requested", "Will stop after the current item completes.", "warn");
}
document.querySelectorAll("[data-stop]").forEach(b => b.addEventListener("click", () => stopJob(b.dataset.stop)));

function countStatus(rows, key, want, invert) {
  return rows.filter(r => invert ? r[key] !== want : r[key] === want).length;
}

function isQueuedStatus(st) {
  return ["QUEUED", "PENDING", "IN_PROGRESS", "RUNNING", "TRANSFERRING", "PACKAGING", "RESTORING"].includes(String(st || "").toUpperCase());
}
function isFailStatus(st) {
  const s = String(st || "").toUpperCase();
  return !["SUCCESS", "QUEUED", "PENDING", "IN_PROGRESS", "RUNNING", "TRANSFERRING", "PACKAGING", "RESTORING", "SKIPPED"].includes(s);
}

function renderSsl(rows) {
  const tb = $("ssl-table").querySelector("tbody");
  tb.innerHTML = rows.length ? rows.map(r => `<tr>
    <td>${r.num}</td><td title="${esc(r.domain)}">${esc(r.domain)}</td><td>${pill(r.status)}</td>
    <td title="${esc(r.detail)}">${esc(r.detail)}</td><td title="${esc(r.diag)}">${esc(r.diag)}</td><td>${esc(r.user)}</td></tr>`).join("") : emptyRow(6);
  $("ssl-succ").textContent = countStatus(rows, "status", "SUCCESS");
  $("ssl-fail").textContent = rows.filter(r => isFailStatus(r.status)).length;
  if ($("ssl-queued")) $("ssl-queued").textContent = rows.filter(r => isQueuedStatus(r.status)).length;
}
const uiSsl = { startBtn: null, stopBtn: null, bar: "ssl-bar", pct: "ssl-pct", status: "ssl-status", console: "ssl-console", render: renderSsl };

function renderCf(rows) {
  const tb = $("cf-table").querySelector("tbody");
  tb.innerHTML = rows.length ? rows.map(r => `<tr>
    <td>${r.num}</td><td title="${esc(r.domain)}">${esc(r.domain)}</td><td>${esc(r.ip)}</td>
    <td>${pill(r.status)}</td><td>${esc(r.ns1)}</td><td>${esc(r.ns2)}</td></tr>`).join("") : emptyRow(6);
  $("cf-succ").textContent = countStatus(rows, "status", "SUCCESS");
  $("cf-fail").textContent = rows.filter(r => isFailStatus(r.status)).length;
  if ($("cf-queued")) $("cf-queued").textContent = rows.filter(r => isQueuedStatus(r.status)).length;
}
const uiCf = { bar: "cf-bar", pct: "cf-pct", status: "cf-status", console: "cf-console", render: renderCf };

function renderDb(rows) {
  const tb = $("db-table").querySelector("tbody");
  tb.innerHTML = rows.length ? rows.map(r => `<tr>
    <td>${r.num}</td><td title="${esc(r.domain)}">${esc(r.domain)}</td><td>${esc(r.user)}</td>
    <td class="mono">${esc(r.cpass)}</td><td class="mono">${esc(r.dbname)}</td><td class="mono">${esc(r.dbpass)}</td>
    <td>${pill(r.status)}</td></tr>`).join("") : emptyRow(7);
  $("db-succ").textContent = countStatus(rows, "status", "SUCCESS");
  $("db-fail").textContent = rows.filter(r => isFailStatus(r.status)).length;
  if ($("db-queued")) $("db-queued").textContent = rows.filter(r => isQueuedStatus(r.status)).length;
}
const uiDb = { bar: "db-bar", pct: "db-pct", status: "db-status", console: "db-console", render: renderDb };

/* ---------------------------- WP Site Builder ---------------------------- */
let sbMode = "new";
// each mode keeps its own answer to the two questions
const sbAsk = { new: { cf: false, sec: true }, sub: { cf: true, sec: true } };
const SB_DESC = {
  new: "Creates the cPanel account on the chosen server and installs WordPress through WP Toolkit (database included). Cloudflare and security are asked below.",
  sub: "Finds the domain on the chosen server, adds the subdomains, creates a database for each, unpacks WordPress and fills wp-config.php. Cloudflare DNS and WP Toolkit scan & security are asked below.",
};
function sbSetMode(mode) {
  sbMode = mode;
  document.querySelectorAll("[data-sb-mode]").forEach(b => b.classList.toggle("active", b.dataset.sbMode === mode));
  document.querySelectorAll("[data-sb-only]").forEach(el => { el.hidden = el.dataset.sbOnly !== mode; });
  $("sb-mode-desc").textContent = SB_DESC[mode];
  $("sb-server-title").textContent = "Server";
  $("sb-cf-title").textContent = mode === "new" ? "Add the domain to Cloudflare as well?" : "Add a Cloudflare DNS record?";
  $("sb-cf-yes").textContent = mode === "new" ? "Yes — add to Cloudflare" : "Yes — add A record";
  $("sb-cf-no").textContent = mode === "new" ? "No — WHM only" : "No — skip DNS";
  $("sb-sec-title").textContent = mode === "new" ? "Apply WP Toolkit security?" : "Run WP Toolkit scan & security?";
  $("sb-sec-note").textContent = mode === "new"
    ? "WP Toolkit's installer already adds the site to WP Toolkit, so no separate scan is needed. Yes applies every security measure and checks they all show green."
    : "Yes scans the subdomain into WP Toolkit, applies every security measure and checks they all show green.";
  sbSetCloudflare(sbAsk[mode].cf);
  sbSetSecurity(sbAsk[mode].sec);
}
function sbSetCloudflare(on) {
  sbAsk[sbMode].cf = on;
  document.querySelectorAll("[data-sb-cf]").forEach(b => b.classList.toggle("active", (b.dataset.sbCf === "yes") === on));
  $("sb-cf-acc-row").hidden = !(on && sbMode === "new");
  $("sb-cf-sub-note").hidden = !(on && sbMode === "sub");
}
function sbSetSecurity(on) {
  sbAsk[sbMode].sec = on;
  document.querySelectorAll("[data-sb-sec]").forEach(b => b.classList.toggle("active", (b.dataset.sbSec === "yes") === on));
}
function sbPopulate(c) {
  const active = (c.servers || []).filter(s => (c.active_ids || []).includes(s.id));
  const sel = $("sb-server"); const prev = sel.value;
  sel.innerHTML = active.map(s => `<option value="${esc(s.id)}">${esc(s.name || s.host)}</option>`).join("");
  if (prev && active.some(s => s.id === prev)) sel.value = prev;
  const cf = $("sb-cf-account"); const prevCf = cf.value;
  const names = (c.cf_accounts || []).map(a => a.name);
  cf.innerHTML = names.map(n => `<option>${esc(n)}</option>`).join("");
  if (names.includes(prevCf)) cf.value = prevCf;
}
function sbGeneratePassword(len) {
  const lower = "abcdefghjkmnpqrstuvwxyz", upper = "ABCDEFGHJKLMNPQRSTUVWXYZ", digit = "23456789", sym = "!#%*+-_=";
  const all = lower + upper + digit + sym;
  const pick = (set) => set[crypto.getRandomValues(new Uint32Array(1))[0] % set.length];
  const out = [pick(lower), pick(upper), pick(digit), pick(sym)];
  while (out.length < (len || 16)) out.push(pick(all));
  for (let i = out.length - 1; i > 0; i--) { const j = crypto.getRandomValues(new Uint32Array(1))[0] % (i + 1); [out[i], out[j]] = [out[j], out[i]]; }
  return out.join("");
}
document.querySelectorAll("[data-sb-mode]").forEach(b => b.addEventListener("click", () => sbSetMode(b.dataset.sbMode)));
document.querySelectorAll("[data-sb-cf]").forEach(b => b.addEventListener("click", () => sbSetCloudflare(b.dataset.sbCf === "yes")));
document.querySelectorAll("[data-sb-sec]").forEach(b => b.addEventListener("click", () => sbSetSecurity(b.dataset.sbSec === "yes")));
document.querySelectorAll("[data-sb-gen]").forEach(b => b.addEventListener("click", () => {
  const inp = $(b.dataset.sbGen); inp.value = sbGeneratePassword(16); inp.type = "text";
  const show = document.querySelector(`[data-sb-show="${b.dataset.sbGen}"]`); if (show) show.textContent = "Hide";
}));
document.querySelectorAll("[data-sb-show]").forEach(b => b.addEventListener("click", () => {
  const inp = $(b.dataset.sbShow); const hidden = inp.type === "password";
  inp.type = hidden ? "text" : "password"; b.textContent = hidden ? "Hide" : "Show";
}));
sbSetMode("new");

function sbCopyBtn(value) { return `<button type="button" class="btn btn-xs" data-sb-copy="${esc(value)}">Copy</button>`; }
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-sb-copy]"); if (!b) return;
  navigator.clipboard.writeText(b.dataset.sbCopy).then(() => toast("Copied", "", "ok"), () => toast("Copy failed", "Select and copy it by hand.", "warn"));
});
function sbSecurityCell(r) {
  if (!r.security) return "-";
  const [g, t] = String(r.security).split("/");
  return `<span class="pill ${g === t ? "SUCCESS" : "FAILED"}">${esc(r.security)}</span>`;
}
function renderSb(rows) {
  const tb = $("sb-table").querySelector("tbody");
  tb.innerHTML = rows.length ? rows.map(r => `<tr>
    <td>${r.num}</td><td title="${esc(r.domain)}">${esc(r.domain)}</td><td>${esc(r.server || "-")}</td>
    <td>${esc(r.cpanel_user || "-")}</td><td>${esc(r.step || "-")}</td><td>${esc(r.cf || "-")}</td>
    <td>${sbSecurityCell(r)}</td><td>${pill(r.status)}</td></tr>`).join("") : emptyRow(8);
  $("sb-total").textContent = rows.length;
  $("sb-succ").textContent = countStatus(rows, "status", "SUCCESS");
  $("sb-fail").textContent = rows.filter(r => isFailStatus(r.status) && r.status !== "-").length;
  $("sb-queued").textContent = rows.filter(r => isQueuedStatus(r.status)).length;
  $("sb-ready").innerHTML = rows.filter(r => r.status === "SUCCESS" || r.status === "FAILED").map(sbReadyCard).join("");
}
function sbReadyCard(r) {
  const ok = r.status === "SUCCESS";
  const lines = [];
  if (r.url) {
    lines.push(`<b>URL:</b> <a href="${esc(r.login_url || r.url)}" target="_blank" rel="noopener">${esc(r.login_url || r.url)}</a> ${sbCopyBtn(r.login_url || r.url)}`);
    lines.push(`<b>Site username:</b> <span class="mono">${esc(r.site_user)}</span> ${sbCopyBtn(r.site_user)} &nbsp; <b>Site password:</b> <span class="mono">${esc(r.site_pass)}</span> ${sbCopyBtn(r.site_pass)}`);
  }
  if (r.cpanel_pass) lines.push(`<b>cPanel:</b> <span class="mono">${esc(r.cpanel_user)} / ${esc(r.cpanel_pass)}</span> ${sbCopyBtn(r.cpanel_pass)} &nbsp; <a href="${esc(r.cpanel_url)}" target="_blank" rel="noopener">${esc(r.cpanel_url)}</a>`);
  if (r.db_name) lines.push(`<b>Database:</b> <span class="mono">${esc(r.db_name)}</span> &nbsp; <b>User:</b> <span class="mono">${esc(r.db_user)}</span> &nbsp; <b>Pass:</b> <span class="mono">${esc(r.db_pass)}</span> ${sbCopyBtn(r.db_pass)}`);
  if (r.ns1) lines.push(`<b>Cloudflare nameservers:</b> <span class="mono">${esc(r.ns1)} , ${esc(r.ns2)}</span>`);
  if (r.cf && r.cf !== "SKIPPED") lines.push(`<b>Cloudflare:</b> ${esc(r.cf)}${r.cf_account ? " — " + esc(r.cf_account) : ""}`);
  if (r.security) lines.push(`<b>WP Toolkit security:</b> ${esc(r.security)} green${r.wpt_id ? " (installation #" + esc(r.wpt_id) + ")" : ""}`);
  if (!ok) lines.push(`<b>Stopped at:</b> ${esc(r.step || "-")} — ${esc(r.error_reason || "-")}`);
  return `<div class="sum-item ${ok ? "ok" : "danger"}"><div class="si-head">${esc(r.domain)} ${pill(r.status)}</div>${lines.map(l => `<div class="si-line">${l}</div>`).join("")}</div>`;
}
const uiSb = { bar: "sb-bar", pct: "sb-pct", status: "sb-status", console: "sb-console", render: renderSb };
function sbPayload() {
  const p = {
    mode: sbMode, email: $("sb-email").value.trim(),
    site_user: $("sb-site-user").value.trim(), site_pass: $("sb-site-pass").value,
    protocol: $("sb-protocol").value, server_id: $("sb-server").value,
    cloudflare: sbAsk[sbMode].cf, secure: sbAsk[sbMode].sec,
  };
  if (sbMode === "new") Object.assign(p, {
    domains: sbDomainList(),
    cpanel_pass: $("sb-cpass").value, plan: $("sb-plan").value, cf_account: $("sb-cf-account").value,
    dns_template: state.dnsTemplate.length ? currentDnsTemplate() : null,
  });
  else Object.assign(p, { domain: $("sb-domain").value.trim(), subdomains: $("sb-subs").value });
  return p;
}
function sbDomainList() {
  const seen = new Set();
  return $("sb-domains").value.split("\n").filter(l => !l.trim().startsWith("#"))
    .flatMap(l => l.split(/[\s,]+/)).map(x => x.trim().toLowerCase())
    .filter(x => x && !seen.has(x) && seen.add(x));
}

function renderMig(rows) {
  const tb = $("mig-table").querySelector("tbody");
  tb.innerHTML = rows.length ? rows.map(r => `<tr>
    <td>${r.num}</td><td title="${esc(r.domain)}">${esc(r.domain)}</td><td title="${esc(r.record)}">${esc(r.record)}</td>
    <td>${esc(r.old_ip)}</td><td>${esc(r.new_ip)}</td><td title="${esc(r.cf_account)}">${esc(r.cf_account)}</td>
    <td title="${esc(r.note || "")}">${pill(r.status)}${r.note && isFailStatus(r.status) ? `<div class="muted" style="font-size:11px;margin-top:2px;">${esc(r.note)}</div>` : ""}</td></tr>`).join("") : emptyRow(7);
  $("mig-succ").textContent = rows.filter(r => r.status === "SUCCESS").length;
  const sites = new Set(rows.filter(r => isFailStatus(r.status)).map(r => r.domain));
  $("mig-fail").textContent = sites.size;
  if ($("mig-queued")) $("mig-queued").textContent = rows.filter(r => isQueuedStatus(r.status)).length;
}
const uiMig = { bar: "mig-bar", pct: "mig-pct", status: "mig-status", console: "mig-console", render: renderMig };

function renderPur(rows) {
  const tb = $("pur-table").querySelector("tbody");
  tb.innerHTML = rows.length ? rows.map(r => `<tr>
    <td>${r.num}</td><td title="${esc(r.domain)}">${esc(r.domain)}</td><td class="mono">${esc(r.zone_id)}</td>
    <td title="${esc(r.cf_account)}">${esc(r.cf_account)}</td><td>${pill(r.status)}</td><td title="${esc(r.message)}">${esc(r.message)}</td></tr>`).join("") : emptyRow(6);
  $("pur-succ").textContent = countStatus(rows, "status", "SUCCESS");
  $("pur-fail").textContent = rows.filter(r => isFailStatus(r.status)).length;
  if ($("pur-queued")) $("pur-queued").textContent = rows.filter(r => isQueuedStatus(r.status)).length;
}
const uiPur = { bar: "pur-bar", pct: "pur-pct", status: "pur-status", console: "pur-console", render: renderPur };

function renderTransfer(rows) {
  const tb = $("xfer-table").querySelector("tbody");
  tb.innerHTML = rows.length ? rows.map((r, i) => `<tr>
    <td>${r.num || (i + 1)}</td>
    <td title="${esc(r.domain)}">${esc(r.domain || "-")}</td>
    <td>${esc(r.user || "-")}</td>
    <td>${esc(r.source_ip || "-")}</td>
    <td>${esc(r.dest_ip || "-")}</td>
    <td><span class="tool-badge">${esc(r.mode || "-")}</span></td>
    <td>${pill(r.status)}</td>
    <td title="${esc(r.details)}">${esc(r.details || "-")}</td>
  </tr>`).join("") : emptyRow(8);
  $("xfer-total").textContent = rows.length;
  $("xfer-succ").textContent = countStatus(rows, "status", "SUCCESS");
  $("xfer-fail").textContent = rows.filter(r => isFailStatus(r.status)).length;
  if ($("xfer-queued")) $("xfer-queued").textContent = rows.filter(r => isQueuedStatus(r.status)).length;
}
const uiXfer = { bar: "xfer-bar", pct: "xfer-pct", status: "xfer-status", console: "xfer-console", render: renderTransfer };

let xferMode = "custom";
document.querySelectorAll("#xfer-mode-seg .seg-btn").forEach(b => b.addEventListener("click", () => {
  xferMode = b.dataset.xferMode;
  document.querySelectorAll("#xfer-mode-seg .seg-btn").forEach(x => x.classList.toggle("active", x.dataset.xferMode === xferMode));
  const desc = $("xfer-mode-desc");
  if (desc) {
    desc.textContent = (xferMode === "live")
      ? "Live Transfer: Automatic reverse proxy on source server with zero downtime."
      : "Custom Transfer (Fastest & Direct): Direct high-speed WHM migration, source account untouched without proxy.";
  }
}));
if ($("xfer-auth-type")) {
  $("xfer-auth-type").addEventListener("change", (e) => {
    const pw = e.target.value === "password";
    if ($("xfer-auth-pw-wrap")) $("xfer-auth-pw-wrap").hidden = !pw;
  });
}

/* --- Source accounts: All / Active / Suspended filter + domain search box --- */
state.xferAccounts = [];
state.xferSrcName = "";
state.xferFilter = "ALL";
state.xferSearch = "";

function xferGetFilteredAccounts() {
  const items = state.xferAccounts || [];
  const f = state.xferFilter || "ALL";
  const q = (state.xferSearch || "").trim().toLowerCase();
  return items.filter(a => {
    if (f === "ACTIVE" && a.suspended) return false;
    if (f === "SUSPENDED" && !a.suspended) return false;
    if (q) {
      const dom = (a.domain || "").toLowerCase();
      const usr = (a.user || "").toLowerCase();
      if (!dom.includes(q) && !usr.includes(q)) return false;
    }
    return true;
  });
}

function xferApplyFilter() {
  const items = state.xferAccounts || [];
  const susp = items.filter(a => a.suspended).length;
  if ($("xfer-cnt-all")) $("xfer-cnt-all").textContent = items.length;
  if ($("xfer-cnt-active")) $("xfer-cnt-active").textContent = items.length - susp;
  if ($("xfer-cnt-susp")) $("xfer-cnt-susp").textContent = susp;
  if (!items.length) {
    if ($("xfer-src-info")) $("xfer-src-info").textContent = "No accounts fetched yet.";
    return;
  }
  const shown = xferGetFilteredAccounts();
  const el = $("xfer-accounts");
  if (el) {
    el.value = shown.map(a => a.domain || a.user).join("\n");
    el.dispatchEvent(new Event("input"));
  }
  if ($("xfer-src-info")) {
    $("xfer-src-info").textContent =
      `${shown.length} of ${items.length} shown · ${items.length - susp} active · ${susp} suspended`
      + (state.xferSrcName ? ` · ${state.xferSrcName}` : "");
  }
}

document.querySelectorAll("#xfer-filter-seg .seg-btn").forEach(btn => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("#xfer-filter-seg .seg-btn").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    state.xferFilter = btn.dataset.xferFilter || "ALL";
    xferApplyFilter();
  });
});

if ($("xfer-filter")) {
  $("xfer-filter").addEventListener("input", (e) => {
    state.xferSearch = e.target.value;
    xferApplyFilter();
  });
}

let wpOp = "password";
state.wpUsers = [];
let wpBusy = false;

function wpSetOp(op) {
  wpOp = op;
  document.querySelectorAll("#wp-op-seg .seg-btn").forEach(b => b.classList.toggle("active", b.dataset.wpOp === op));
  const labels = { password: "New Password", username: "New Username", display: "New Display Name / Nickname", email: "New Email", delete: "Delete Users" };
  const phs = { password: "Enter new password", username: "e.g. sara.k", display: "e.g. Sara", email: "new@email.com" };
  const titles = { password: "Password Change", username: "Username Rename", display: "Display / Nickname", email: "Administrator Email", delete: "Delete Users" };
  const isDelete = op === "delete";
  if ($("wp-value-label")) $("wp-value-label").textContent = isDelete ? "No value needed" : labels[op];
  if ($("wp-value")) { $("wp-value").placeholder = isDelete ? "Selected users will be permanently deleted" : phs[op]; $("wp-value").disabled = isDelete; }
  const applyBtn = document.querySelector('[data-act="wp-apply"]');
  if (applyBtn) { applyBtn.textContent = isDelete ? "Delete Selected" : "Apply to Selected"; applyBtn.classList.toggle("btn-abort", isDelete); applyBtn.classList.toggle("btn-start", !isDelete); }
  const t = $("wp-title"); if (t) t.textContent = "WordPress — " + (titles[op] || "Management");
}
document.querySelectorAll("#wp-op-seg .seg-btn").forEach(b => b.addEventListener("click", () => { wpSetOp(b.dataset.wpOp); setActiveNav("wp", b.dataset.wpOp); }));
document.querySelectorAll('input[name="wp-target"]').forEach(r => r.addEventListener("change", () => {
  $("wp-sites").hidden = document.querySelector('input[name="wp-target"]:checked').value !== "LIST";
}));
$("wp-search").addEventListener("input", renderWpUsers);
$("wp-f-server").addEventListener("change", renderWpUsers);
$("wp-check-all").addEventListener("change", (e) => {
  filteredWpUsers().forEach(u => u.checked = e.target.checked);
  renderWpUsers();
});

function wpKey(u) { return u.domain + "|" + u.id + "|" + (u.server_id || ""); }
function filteredWpUsers() {
  const q = ($("wp-search").value || "").trim().toLowerCase();
  const base = state.wpUsers.filter(u => serverFilterMatch("wp-f-server", u));
  if (!q) return base;
  return base.filter(u => (u.domain + " " + u.login + " " + u.display + " " + u.email + " " + u.id + " " + (u.server || "")).toLowerCase().includes(q));
}
function updateWpSelCount() {
  const n = state.wpUsers.filter(u => u.checked).length;
  $("wp-sel-count").textContent = `${n} selected`;
}
function renderWpUsers() {
  const users = filteredWpUsers();
  const tb = $("wp-table").querySelector("tbody");
  tb.innerHTML = users.length ? users.map(u => `<tr>
    <td class="chk"><input type="checkbox" class="wp-chk" data-key="${esc(wpKey(u))}" ${u.checked ? "checked" : ""}></td>
    ${siteCell(u)}<td>${esc(u.server || "-")}</td><td>${esc(u.id)}</td><td>${esc(u.login)}</td>
    <td>${esc(u.display)}</td><td title="${esc(u.email)}">${esc(u.email)}</td>
    <td>${(u.roles || []).map(r => `<span class="tool-badge">${esc(r)}</span>`).join(" ")}</td>
    <td>${u.status && u.status !== "-" ? pill(u.status) : '<span class="muted">—</span>'}</td></tr>`).join("")
    : emptyRow(9, state.wpUsers.length ? "No users match the search." : "No users yet — click Scan Users.");
  tb.querySelectorAll(".wp-chk").forEach(cb => cb.onchange = () => {
    const u = state.wpUsers.find(x => wpKey(x) === cb.dataset.key);
    if (u) u.checked = cb.checked;
    updateWpSelCount();
  });
  updateWpSelCount();
}
function populateWpRoles() {
  const roles = new Set();
  state.wpUsers.forEach(u => (u.roles || []).forEach(r => roles.add(r)));
  $("wp-role").innerHTML = '<option value="">All roles</option>' + [...roles].sort().map(r => `<option>${esc(r)}</option>`).join("");
}
function wpSetBusy(b, text) {
  wpBusy = b;
  document.querySelectorAll('[data-act="wp-scan"],[data-act="wp-apply"]').forEach(x => x.disabled = b);
  if (text) $("wp-status").textContent = text;
}
function wpMerge(rows) {
  const byKey = {};
  state.wpUsers.forEach(u => { byKey[wpKey(u)] = u; });
  (rows || []).forEach(r => {
    const k = r.domain + "|" + r.id + "|" + (r.server_id || "");
    if (byKey[k]) Object.assign(byKey[k], { login: r.login, display: r.display, email: r.email, roles: r.roles, cpanel_user: r.cpanel_user, server: r.server, server_id: r.server_id, dup: !!r.dup, live: !!r.live });
    else { const o = { domain: r.domain, cpanel_user: r.cpanel_user, id: r.id, login: r.login, display: r.display, email: r.email, roles: r.roles, server: r.server || "", server_id: r.server_id || "", dup: !!r.dup, live: !!r.live, checked: false, status: "-", detail: "" }; state.wpUsers.push(o); byKey[k] = o; }
  });
  fillResultServerFilter("wp-f-server", state.wpUsers);
  state.wpUsers.sort((a, b) => (a.domain === b.domain ? (Number(a.id) - Number(b.id)) : a.domain.localeCompare(b.domain)));
}
async function wpScan() {
  if (wpBusy) return;
  const mode = document.querySelector('input[name="wp-target"]:checked').value;
  let sites = null;
  if (mode === "LIST") {
    sites = pasteLines("wp-sites");
    if (!sites.length) { toast("Paste sites", "Paste at least one site (one per line).", "warn"); return; }
  }
  state.wpUsers = [];
  $("wp-filter").hidden = true; $("wp-action").hidden = true;
  wpSetBusy(true, "Scanning sites for WordPress users…"); $("wp-bar").style.width = "0%";
  const r = await api("/api/wp/scan", Object.assign(mode === "LIST" ? { sites } : {}, { server_id: $("wp-server").value || "" }));
  if (!r.ok) { toast("Scan failed", r.error, "err"); wpSetBusy(false, r.error); return; }
  pollWp(r.job_id, "scan", 0);
}
function wpApply() {
  if (wpBusy) return;
  const selected = state.wpUsers.filter(u => u.checked);
  if (!selected.length) { toast("Select users", "Pick at least one user (by role, IDs, or checkboxes).", "warn"); return; }
  const isDelete = wpOp === "delete";
  const value = isDelete ? "" : $("wp-value").value.trim();
  if (!isDelete && !value) { toast("Value required", "Enter the new value.", "warn"); return; }
  const byKey = {};
  selected.forEach(u => {
    const k = u.domain + "|" + (u.server_id || "");
    (byKey[k] = byKey[k] || { domain: u.domain, server_id: u.server_id, ids: [] }).ids.push(u.id);
  });
  const targets = Object.values(byKey);
  const labels = { password: "password", username: "username", display: "display name", email: "email" };
  const msg = isDelete
    ? `Permanently DELETE ${selected.length} WordPress user(s) across ${targets.length} site(s)? They are removed from the database and this cannot be undone.`
    : `Change ${labels[wpOp]} for ${selected.length} user(s) across ${targets.length} site(s)? This modifies the live site(s).`;
  confirmDialog(isDelete ? "Delete WordPress users" : "Apply WordPress change", msg, async () => {
    wpSetBusy(true, isDelete ? "Deleting users…" : "Applying changes…"); $("wp-bar").style.width = "0%";
    const r = await api("/api/wp/apply", { op: wpOp, value, targets });
    if (!r.ok) { toast("Failed", r.error, "err"); wpSetBusy(false, r.error); return; }
    pollWp(r.job_id, "apply", 0, { op: wpOp });
  }, isDelete);
}
async function pollWp(jobId, kind, cursor, opts) {
  opts = opts || {};
  if (!cursor && !opts.rejoin && !opts._kept) {           // kept so a reload can join it again (an apply needs the list it works on)
    rememberJob("wp", { id: jobId, kind, opts: { op: opts.op }, list: kind === "apply" ? state.wpUsers.slice(0, 5000) : null });
    keepRunForm("wp", jobId);
    opts._kept = true;
  }
  const d = await apiPoll(`/api/job/${jobId}?since=${cursor}`);
  if (d === null) { opts._fails = (opts._fails || 0) + 1; pollLost("wp-status", opts._fails, () => pollWp(jobId, kind, cursor, opts)); return; }
  opts._fails = 0;
  if (!d.ok) { forgetJob("wp"); wpSetBusy(false, opts.rejoin ? "Ready." : undefined); return; }
  if (opts.rejoin && opts.wasDone === undefined) opts.wasDone = d.status !== "running";
  appendLogs("wp-console", d.logs); cursor = d.log_cursor;
  renderWorkProgress("wp-bar", "wp-pct", "wp-status", d.progress, d.status);
  const running = d.status === "running";
  if (kind === "scan") {
    wpMerge(d.rows);
    const has = state.wpUsers.length > 0;
    $("wp-filter").hidden = !has; $("wp-action").hidden = !has;
    const accounts = new Set(state.wpUsers.map(u => (u.server_id || "") + "|" + u.cpanel_user)).size;
    $("wp-results-title").textContent = `WordPress Users (${state.wpUsers.length}) · ${accounts} account(s)`;
    populateWpRoles(); renderWpUsers();
    if (!running) $("wp-status").textContent = d.summary || "Scan complete.";
  } else {
    (d.results || []).forEach(res => {
      const row = state.wpUsers.find(u => u.domain === res.domain && String(u.id) === String(res.id) && (!res.server_id || u.server_id === res.server_id));
      if (row && res.status && res.status !== "-") { row.status = res.status; row.detail = res.detail; }
    });
    renderWpUsers();
    if (!running) $("wp-status").textContent = d.summary || "Done.";
  }
  if (running) { setTimeout(() => pollWp(jobId, kind, cursor, opts), 700); return; }
  // kept after it ended: the list it made comes back after a reload (until the next scan / apply, or Clear Summary)
  renderWorkProgress("wp-bar", "wp-pct", "wp-status", d.progress, d.status);
  const quiet = opts.rejoin && opts.wasDone;
  if (kind === "scan") {
    if (!state.wpUsers.length && !quiet) toast("No users", "No WordPress users found on the target.", "warn");
  } else {
    state.results.wp = d.results || []; state.rows.wp = state.wpUsers;
    if (!quiet) toast("Applied", d.summary || "", "ok");
    saveSummary("wp", d.summary || "Done.");
    if (toolIsVisible("wp") && !opts.rejoin) showSummary("wp");
    if (opts.op === "delete") {
      const gone = new Set((d.results || []).filter(r => r.status === "SUCCESS").map(r => r.domain + "|" + r.id + "|" + (r.server_id || "")));
      state.wpUsers = state.wpUsers.filter(u => !gone.has(u.domain + "|" + u.id + "|" + (u.server_id || "")));
      const accounts = new Set(state.wpUsers.map(u => (u.server_id || "") + "|" + u.cpanel_user)).size;
      $("wp-results-title").textContent = `WordPress Users (${state.wpUsers.length}) · ${accounts} account(s)`;
      renderWpUsers();
    }
  }
  wpSetBusy(false);
}

state.redirectSites = [];
let rdBusy = false;
document.querySelectorAll('input[name="rd-target"]').forEach(r => r.addEventListener("change", () => {
  $("rd-sites").hidden = document.querySelector('input[name="rd-target"]:checked').value !== "LIST";
}));
$("rd-search").addEventListener("input", renderRdSites);
$("rd-filter").addEventListener("change", renderRdSites);
$("rd-check-all").addEventListener("change", (e) => { filteredRdSites().forEach(s => s.checked = e.target.checked); renderRdSites(); });

function rdKey(s) { return s.domain + "||" + (s.server_id || ""); }
function filteredRdSites() {
  const q = ($("rd-search").value || "").trim().toLowerCase();
  const f = $("rd-filter").value;
  return state.redirectSites.filter(s => {
    if (f && s.state !== f) return false;
    if (q && !((s.domain + " " + s.user + " " + (s.server || "")).toLowerCase().includes(q))) return false;
    return true;
  });
}
function updateRdSelCount() { $("rd-sel-count").textContent = state.redirectSites.filter(s => s.checked).length + " selected"; }
function rdStatePill(st) {
  if (st === "ON") return '<span class="pill SUCCESS">ON</span>';
  if (st === "OFF") return '<span class="pill QUEUED">OFF</span>';
  return '<span class="pill WARN">UNKNOWN</span>';
}
function renderRdSites() {
  const sites = filteredRdSites();
  const tb = $("rd-table").querySelector("tbody");
  tb.innerHTML = sites.length ? sites.map(s => `<tr>
    <td class="chk"><input type="checkbox" class="rd-chk" data-key="${esc(rdKey(s))}" ${s.checked ? "checked" : ""}></td>
    <td title="${esc(s.domain)}">${esc(s.domain)}</td><td>${esc(s.server || "-")}</td><td>${esc(s.user)}</td>
    <td>${s.state === "UNKNOWN" ? rdStatePill(s.state) :
      `<label class="switch"><input type="checkbox" class="rd-toggle" data-key="${esc(rdKey(s))}" ${s.state === "ON" ? "checked" : ""}><span class="track"></span></label>`}</td>
    <td>${s.status && s.status !== "-" ? pill(s.status) : '<span class="muted">—</span>'}</td></tr>`).join("")
    : emptyRow(6, state.redirectSites.length ? "No sites match the filter." : "No sites yet — click Scan Sites.");
  tb.querySelectorAll(".rd-chk").forEach(cb => cb.onchange = () => {
    const s = state.redirectSites.find(x => rdKey(x) === cb.dataset.key); if (s) s.checked = cb.checked; updateRdSelCount();
  });
  tb.querySelectorAll(".rd-toggle").forEach(cb => cb.onchange = () => {
    const s = state.redirectSites.find(x => rdKey(x) === cb.dataset.key);
    if (s) rdApply(cb.checked, [{ domain: s.domain, user: s.user, server_id: s.server_id }], { silent: true, onFail: () => { cb.checked = !cb.checked; } });
  });
  updateRdSelCount();
}
function rdSetBusy(b, text) {
  rdBusy = b;
  document.querySelectorAll('[data-act="rd-scan"],[data-act="rd-bulk-on"],[data-act="rd-bulk-off"]').forEach(x => x.disabled = b);
  if (text) $("rd-status").textContent = text;
}
function pasteLines(id) {
  return ($(id).value || "").split("\n").map(x => x.trim()).filter(x => x && !x.startsWith("#"));
}
function rdMerge(rows) {
  const byKey = {};
  state.redirectSites.forEach(s => { byKey[rdKey(s)] = s; });
  (rows || []).forEach(r => {
    const k = r.domain + "||" + (r.server_id || "");
    if (byKey[k]) Object.assign(byKey[k], { user: r.user, state: r.state, server: r.server, server_id: r.server_id });
    else { const o = { domain: r.domain, user: r.user, state: r.state, server: r.server || "", server_id: r.server_id || "", checked: false, status: "-" }; state.redirectSites.push(o); byKey[k] = o; }
  });
  state.redirectSites.sort((a, b) => a.domain === b.domain ? String(a.server).localeCompare(String(b.server)) : a.domain.localeCompare(b.domain));
}
async function rdScan() {
  if (rdBusy) return;
  const mode = document.querySelector('input[name="rd-target"]:checked').value;
  let sites = null;
  if (mode === "LIST") {
    sites = pasteLines("rd-sites");
    if (!sites.length) { toast("Paste sites", "Paste at least one site (one per line).", "warn"); return; }
  }
  state.redirectSites = [];
  $("rd-controls").hidden = true;
  rdSetBusy(true, "Scanning redirect state…"); $("rd-bar").style.width = "0%";
  const r = await api("/api/redirect/scan", mode === "LIST" ? { sites } : {});
  if (!r.ok) { toast("Scan failed", r.error, "err"); rdSetBusy(false, r.error); return; }
  pollRd(r.job_id, "scan", 0, {});
}
function rdBulk(on) {
  const sel = state.redirectSites.filter(s => s.checked);
  if (!sel.length) { toast("Select sites", "Pick at least one site (checkbox).", "warn"); return; }
  confirmDialog(`Turn redirect ${on ? "ON" : "OFF"}`, `Turn HTTPS redirect ${on ? "ON" : "OFF"} for ${sel.length} site(s)?`, () => {
    rdApply(on, sel.map(s => ({ domain: s.domain, user: s.user, server_id: s.server_id })), { silent: false });
  });
}
async function rdApply(on, targets, opts) {
  opts = opts || {};
  if (rdBusy) {
    // nothing was sent, so a toggle the user just flipped must go back to what the server really has
    if (opts.onFail) opts.onFail();
    toast("Please wait", "The previous change is still running - try again when it finishes.", "warn");
    return;
  }
  rdSetBusy(true, `Turning redirect ${on ? "ON" : "OFF"}…`); $("rd-bar").style.width = "0%";
  const r = await api("/api/redirect/apply", { state: on, targets });
  if (!r.ok) { toast("Failed", r.error, "err"); rdSetBusy(false, r.error); if (opts.onFail) opts.onFail(); return; }
  pollRd(r.job_id, "apply", 0, { on, silent: opts.silent, onFail: opts.onFail });
}
async function pollRd(jobId, kind, cursor, opts) {
  opts = opts || {};
  if (!cursor && !opts.rejoin && !opts._kept) {           // kept so a reload can join it again (an apply needs the list it works on)
    rememberJob("redirect", { id: jobId, kind, opts: { on: opts.on, silent: opts.silent }, list: kind === "apply" ? state.redirectSites.slice(0, 5000) : null });
    keepRunForm("redirect", jobId);
    opts._kept = true;
  }
  const d = await apiPoll(`/api/job/${jobId}?since=${cursor}`);
  if (d === null) { opts._fails = (opts._fails || 0) + 1; pollLost("rd-status", opts._fails, () => pollRd(jobId, kind, cursor, opts)); return; }
  opts._fails = 0;
  if (!d.ok) { forgetJob("redirect"); rdSetBusy(false, opts.rejoin ? "Ready." : undefined); return; }
  if (opts.rejoin && opts.wasDone === undefined) opts.wasDone = d.status !== "running";
  appendLogs("rd-console", d.logs); cursor = d.log_cursor;
  renderWorkProgress("rd-bar", "rd-pct", "rd-status", d.progress, d.status);
  const running = d.status === "running";
  if (kind === "scan") {
    rdMerge(d.rows);
    $("rd-controls").hidden = state.redirectSites.length === 0;
    $("rd-results-title").textContent = `Sites (${state.redirectSites.length})`;
    state.rows.redirect = state.redirectSites;
    renderRdSites();
    if (!running) $("rd-status").textContent = d.summary || "Scan complete.";
  } else {
    (d.results || []).forEach(res => {
      const s = state.redirectSites.find(x => x.domain === res.domain && (!res.server_id || x.server_id === res.server_id));
      if (s && res.status && res.status !== "-") { s.status = res.status; if (res.status === "SUCCESS") s.state = res.state; else opts._anyFail = true; }
    });
    renderRdSites();
    if (!running) $("rd-status").textContent = d.summary || "Done.";
  }
  if (running) { setTimeout(() => pollRd(jobId, kind, cursor, opts), 700); return; }
  // kept after it ended: the list it made comes back after a reload (until the next scan / apply, or Clear Summary)
  renderWorkProgress("rd-bar", "rd-pct", "rd-status", d.progress, d.status);
  const quiet = opts.rejoin && opts.wasDone;
  if (kind === "scan") {
    if (!state.redirectSites.length && !quiet) toast("No sites", "No sites matched on the active server.", "warn");
  } else {
    state.results.redirect = d.results || []; state.rows.redirect = state.redirectSites;
    const anyFail = !!opts._anyFail;
    if (anyFail && opts.onFail) opts.onFail();
    if (quiet) { /* ended before the reload: the table is back, nothing to announce */ }
    else if (!opts.silent) {
      toast("Applied", d.summary || "", anyFail ? "warn" : "ok");
      saveSummary("redirect", d.summary || "Done.");
      if (toolIsVisible("redirect") && !opts.rejoin) showSummary("redirect");
    }
    else toast("Redirect updated", d.summary || "", anyFail ? "warn" : "ok");
  }
  rdSetBusy(false);
}

state.suspendAccounts = [];
let susBusy = false;
document.querySelectorAll('input[name="sus-target"]').forEach(r => r.addEventListener("change", () => {
  $("sus-sites").hidden = document.querySelector('input[name="sus-target"]:checked').value !== "LIST";
}));
$("sus-search").addEventListener("input", renderSusAccounts);
$("sus-filter").addEventListener("change", renderSusAccounts);
$("sus-f-server").addEventListener("change", renderSusAccounts);
$("sus-check-all").addEventListener("change", (e) => { filteredSusAccounts().forEach(s => s.checked = e.target.checked); renderSusAccounts(); });

function susKey(s) { return s.user + "||" + (s.server_id || ""); }
function filteredSusAccounts() {
  const q = ($("sus-search").value || "").trim().toLowerCase();
  const f = $("sus-filter").value;
  return state.suspendAccounts.filter(s => {
    if (f && s.state !== f) return false;
    if (!serverFilterMatch("sus-f-server", s)) return false;
    if (q && !((s.domain + " " + s.user + " " + (s.server || "")).toLowerCase().includes(q))) return false;
    return true;
  });
}
function updateSusSelCount() { $("sus-sel-count").textContent = state.suspendAccounts.filter(s => s.checked).length + " selected"; }
function susStatePill(st) {
  if (st === "ACTIVE") return '<span class="pill SUCCESS">ACTIVE</span>';
  if (st === "SUSPENDED") return '<span class="pill FAILED">SUSPENDED</span>';
  return '<span class="pill WARN">' + esc(st) + '</span>';
}
function renderSusAccounts() {
  const rows = filteredSusAccounts();
  const tb = $("sus-table").querySelector("tbody");
  tb.innerHTML = rows.length ? rows.map(s => `<tr>
    <td class="chk"><input type="checkbox" class="sus-chk" data-key="${esc(susKey(s))}" ${s.checked ? "checked" : ""}></td>
    ${siteCell(s)}<td>${esc(s.server || "-")}</td><td>${esc(s.user)}</td>
    <td>${susStatePill(s.state)}</td>
    <td>${s.status && s.status !== "-" ? pill(s.status) : '<span class="muted">—</span>'}</td>
    <td>${s.state === "TERMINATED" ? '<span class="muted">—</span>' : `<button class="btn btn-xs danger-text sus-term" data-key="${esc(susKey(s))}" ${susBusy ? "disabled" : ""} title="Delete this account for good">Terminate</button>`}</td></tr>`).join("")
    : emptyRow(7, state.suspendAccounts.length ? "No accounts match the filter." : "No accounts yet — click Scan Accounts.");
  tb.querySelectorAll(".sus-term").forEach(b => b.onclick = () => { const s = state.suspendAccounts.find(x => susKey(x) === b.dataset.key); if (s) susTerminate(s); });
  tb.querySelectorAll(".sus-chk").forEach(cb => cb.onchange = () => {
    const s = state.suspendAccounts.find(x => susKey(x) === cb.dataset.key); if (s) s.checked = cb.checked; updateSusSelCount();
  });
  updateSusSelCount();
}
function susSetBusy(b, text) {
  susBusy = b;
  document.querySelectorAll('[data-act="sus-scan"],[data-act="sus-bulk-suspend"],[data-act="sus-bulk-unsuspend"],[data-act="sus-bulk-terminate"],.sus-term').forEach(x => x.disabled = b);
  if (text) $("sus-status").textContent = text;
}
function susMerge(rows) {
  const byKey = {};
  state.suspendAccounts.forEach(s => { byKey[susKey(s)] = s; });
  (rows || []).forEach(r => {
    const k = r.user + "||" + (r.server_id || "");
    if (byKey[k]) Object.assign(byKey[k], { domain: r.domain, state: r.state, server: r.server, server_id: r.server_id, dup: !!r.dup, live: !!r.live });
    else { const o = { domain: r.domain, user: r.user, state: r.state, server: r.server || "", server_id: r.server_id || "", dup: !!r.dup, live: !!r.live, checked: false, status: "-" }; state.suspendAccounts.push(o); byKey[k] = o; }
  });
  fillResultServerFilter("sus-f-server", state.suspendAccounts);
  state.suspendAccounts.sort((a, b) => a.domain === b.domain ? String(a.server).localeCompare(String(b.server)) : a.domain.localeCompare(b.domain));
}
async function susScan() {
  if (susBusy) return;
  const mode = document.querySelector('input[name="sus-target"]:checked').value;
  let sites = null;
  if (mode === "LIST") {
    sites = pasteLines("sus-sites");
    if (!sites.length) { toast("Paste accounts", "Paste at least one domain or cPanel user.", "warn"); return; }
  }
  state.suspendAccounts = [];
  $("sus-controls").hidden = true;
  susSetBusy(true, "Scanning cPanel accounts…"); $("sus-bar").style.width = "0%";
  const r = await api("/api/suspend/scan", Object.assign(mode === "LIST" ? { sites } : {}, { server_id: $("sus-server").value || "" }));
  if (!r.ok) { toast("Scan failed", r.error, "err"); susSetBusy(false, r.error); return; }
  pollSus(r.job_id, "scan", 0, {});
}
// Terminate = delete the cPanel account for good.  Nothing happens until the domain is typed.
function susTerminate(s) {
  if (susBusy) return;
  openModal(`<div class="modal-h"><h2>Terminate account</h2><p>This permanently deletes <b>${esc(s.domain)}</b> (cPanel user <b>${esc(s.user)}</b>) on ${esc(s.server || "this server")}: its files, databases, email accounts and DNS zone. <b>It cannot be undone.</b></p></div>
    <div style="padding: 4px 22px 8px"><p class="muted" style="margin: 0 0 8px">Type <b>${esc(s.domain)}</b> to confirm:</p><input id="sus-term-input" class="input" autocomplete="off" spellcheck="false" placeholder="${esc(s.domain)}" style="width: 100%"></div>
    <div class="modal-f"><button class="btn" data-x="cancel" type="button">Cancel</button><button class="btn btn-abort" data-x="ok" type="button" disabled>Terminate</button></div>`);
  const box = $("modal-box"), inp = $("sus-term-input"), ok = box.querySelector('[data-x="ok"]');
  const match = () => inp.value.trim().toLowerCase() === s.domain.toLowerCase();
  inp.oninput = () => { ok.disabled = !match(); };
  inp.onkeydown = (e) => { if (e.key === "Enter" && match()) ok.click(); };
  box.querySelector('[data-x="cancel"]').onclick = closeModal;
  ok.onclick = () => { if (!match()) return; closeModal(); susTerminateRun([s], s.domain); };
  inp.focus();
}
function susBulkTerminate() {
  if (susBusy) return;
  const sel = state.suspendAccounts.filter(s => s.checked && s.state !== "TERMINATED");
  if (!sel.length) { toast("Select accounts", "Pick at least one account (checkbox).", "warn"); return; }
  if (sel.length === 1) { susTerminate(sel[0]); return; }
  const names = sel.slice(0, 8).map(s => esc(s.domain)).join(", ") + (sel.length > 8 ? " and " + (sel.length - 8) + " more" : "");
  openModal(`<div class="modal-h"><h2>Terminate ${sel.length} accounts</h2><p>This permanently deletes <b>${sel.length} cPanel accounts</b> (${names}) with their files, databases, email accounts and DNS zones. <b>It cannot be undone.</b></p></div>
    <div style="padding: 4px 22px 8px"><p class="muted" style="margin: 0 0 8px">Type <b>TERMINATE</b> to confirm:</p><input id="sus-term-input" class="input" autocomplete="off" spellcheck="false" placeholder="TERMINATE" style="width: 100%"></div>
    <div class="modal-f"><button class="btn" data-x="cancel" type="button">Cancel</button><button class="btn btn-abort" data-x="ok" type="button" disabled>Terminate ${sel.length} accounts</button></div>`);
  const box = $("modal-box"), inp = $("sus-term-input"), ok = box.querySelector('[data-x="ok"]');
  const match = () => inp.value.trim() === "TERMINATE";
  inp.oninput = () => { ok.disabled = !match(); };
  inp.onkeydown = (e) => { if (e.key === "Enter" && match()) ok.click(); };
  box.querySelector('[data-x="cancel"]').onclick = closeModal;
  ok.onclick = () => { if (!match()) return; closeModal(); susTerminateRun(sel, "TERMINATE"); };
  inp.focus();
}
async function susTerminateRun(list, confirmText) {
  if (susBusy) return;
  susSetBusy(true, "Terminating " + (list.length === 1 ? list[0].domain : list.length + " accounts") + "…"); $("sus-bar").style.width = "0%";
  const r = await api("/api/suspend/terminate", { targets: list.map(s => ({ domain: s.domain, user: s.user, server_id: s.server_id })), confirm: confirmText });
  if (!r.ok) { toast("Not terminated", r.error, "err"); susSetBusy(false, r.error); return; }
  pollSus(r.job_id, "apply", 0, {});
}
function susBulk(suspend) {
  const sel = state.suspendAccounts.filter(s => s.checked && s.state !== "TERMINATED");
  if (!sel.length) { toast("Select accounts", "Pick at least one account (checkbox).", "warn"); return; }
  const reason = ($("sus-reason").value || "").trim();
  const title = suspend ? "Suspend accounts" : "Unsuspend accounts";
  const msg = suspend
    ? `Suspend ${sel.length} cPanel account(s)? Each site goes offline until it is unsuspended.`
    : `Unsuspend ${sel.length} cPanel account(s)? Each site is brought back online.`;
  confirmDialog(title, msg, () => {
    susApply(suspend, sel.map(s => ({ domain: s.domain, user: s.user, server_id: s.server_id })), reason);
  }, suspend);
}
async function susApply(suspend, targets, reason) {
  if (susBusy) return;
  susSetBusy(true, suspend ? "Suspending accounts…" : "Unsuspending accounts…"); $("sus-bar").style.width = "0%";
  const r = await api("/api/suspend/apply", { suspend, targets, reason });
  if (!r.ok) { toast("Failed", r.error, "err"); susSetBusy(false, r.error); return; }
  pollSus(r.job_id, "apply", 0, { suspend });
}
async function pollSus(jobId, kind, cursor, opts) {
  opts = opts || {};
  if (!cursor && !opts.rejoin && !opts._kept) {           // kept so a reload can join it again (an apply needs the list it works on)
    rememberJob("suspend", { id: jobId, kind, opts: { suspend: opts.suspend }, list: kind === "apply" ? state.suspendAccounts.slice(0, 5000) : null });
    keepRunForm("suspend", jobId);
    opts._kept = true;
  }
  const d = await apiPoll(`/api/job/${jobId}?since=${cursor}`);
  if (d === null) { opts._fails = (opts._fails || 0) + 1; pollLost("sus-status", opts._fails, () => pollSus(jobId, kind, cursor, opts)); return; }
  opts._fails = 0;
  if (!d.ok) { forgetJob("suspend"); susSetBusy(false, opts.rejoin ? "Ready." : undefined); return; }
  if (opts.rejoin && opts.wasDone === undefined) opts.wasDone = d.status !== "running";
  appendLogs("sus-console", d.logs); cursor = d.log_cursor;
  renderWorkProgress("sus-bar", "sus-pct", "sus-status", d.progress, d.status);
  const running = d.status === "running";
  if (kind === "scan") {
    susMerge(d.rows);
    $("sus-controls").hidden = state.suspendAccounts.length === 0;
    $("sus-results-title").textContent = `Accounts (${state.suspendAccounts.length})`;
    state.rows.suspend = state.suspendAccounts;
    renderSusAccounts();
    if (!running) $("sus-status").textContent = d.summary || "Scan complete.";
  } else {
    (d.results || []).forEach(res => {
      const s = state.suspendAccounts.find(x => x.user === res.user && (!res.server_id || x.server_id === res.server_id));
      if (s && res.status && res.status !== "-") { s.status = res.status; if (res.status === "SUCCESS") s.state = res.state; else opts._anyFail = true; }
    });
    renderSusAccounts();
    if (!running) $("sus-status").textContent = d.summary || "Done.";
  }
  if (running) { setTimeout(() => pollSus(jobId, kind, cursor, opts), 700); return; }
  // kept after it ended: the list it made comes back after a reload (until the next scan / apply, or Clear Summary)
  renderWorkProgress("sus-bar", "sus-pct", "sus-status", d.progress, d.status);
  const quiet = opts.rejoin && opts.wasDone;
  if (kind === "scan") {
    if (!state.suspendAccounts.length && !quiet) toast("No accounts", "No cPanel accounts matched on the active server.", "warn");
  } else {
    state.results.suspend = d.results || []; state.rows.suspend = state.suspendAccounts;
    if (!quiet) toast("Applied", d.summary || "", opts._anyFail ? "warn" : "ok");
    saveSummary("suspend", d.summary || "Done.");
    if (toolIsVisible("suspend") && !opts.rejoin) showSummary("suspend");
  }
  susSetBusy(false);
}


/* ===================== WordPress Migration & Cleanup ===================== */
state.wpmSites = [];
state.wpmSelectedDomains = new Set();
state.wpmFilter = "ALL";
state.wpmSearch = "";
state.wpmJobs = [];
state.wpmJobSel = new Set();

function wpmPopulateServers() {
  const srvs = scopedServers();
  const src = $("wpm-src-server");
  const dest = $("wpm-dest-server");
  if (!src || !dest) return;
  const opts = srvs.map(s => `<option value="${esc(s.id)}">${esc(s.name || s.host)}</option>`).join("");
  const keepSrc = src.value, keepDest = dest.value;
  src.innerHTML = `<option value="">Old (source) server…</option>` + opts;
  dest.innerHTML = `<option value="">New (destination) server…</option>` + opts;
  if (keepSrc) src.value = keepSrc;
  if (keepDest) dest.value = keepDest;
  if (!src.dataset.connWired) {
    src.dataset.connWired = "1";
    dest.dataset.connWired = "1";
    src.addEventListener("change", wpmRefreshConnStatus);
    dest.addEventListener("change", wpmRefreshConnStatus);
  }
  wpmRefreshConnStatus();
}

/* ---- standing server-to-server session (Connect / Disconnect) ---------- */
state.wpmConnected = false;

function wpmSetConnUI(connected, info) {
  state.wpmConnected = !!connected;
  const btn = $("wpm-conn-btn");
  if (btn) {
    btn.textContent = connected ? "Disconnect Servers" : "Connect Servers (Test Connection)";
    btn.className = connected ? "btn btn-abort btn-block mt-sm" : "btn btn-ghost btn-block mt-sm";
  }
  const el = $("wpm-conn-info");
  if (!el) return;
  if (connected) {
    el.innerHTML = '<span class="pill SUCCESS" style="font-size:11px;">Connected (Session Active)</span>'
      + (info ? ` <span class="muted">${esc(info)}</span>` : "");
  } else {
    el.textContent = info || "Not connected — the migration needs this link open.";
  }
}

/* Load and disk of both servers, straight into the Execution Console, so the
   decision to start is made with the numbers in front of you. */
function wpmShowHealth(lines) {
  if (!lines || !lines.length) return;
  const ts = new Date().toLocaleTimeString("en-GB");
  appendLogs("wpm-console", [{ ts, level: "INFO", msg: "---- Server check before starting (read-only) ----" }]
    .concat(lines.map(l => ({ ts, level: l.level, msg: l.msg }))));
}

async function wpmRefreshConnStatus() {
  const srcId = $("wpm-src-server") ? $("wpm-src-server").value : "";
  const destId = $("wpm-dest-server") ? $("wpm-dest-server").value : "";
  if (!srcId || !destId || srcId === destId) { wpmSetConnUI(false); return; }
  const r = await api("/api/wpmig/connection_status", { src_server_id: srcId, dest_server_id: destId });
  wpmSetConnUI(r && r.connected, r && r.connected ? `${r.source} → ${r.destination}` : "");
}

function wpmUpdateCounts() {
  const sites = state.wpmSites || [];
  const suspCount = sites.filter(s => s.suspended).length;
  const actCount = sites.length - suspCount;
  if ($("wpm-cnt-all")) $("wpm-cnt-all").textContent = sites.length;
  if ($("wpm-cnt-active")) $("wpm-cnt-active").textContent = actCount;
  if ($("wpm-cnt-susp")) $("wpm-cnt-susp").textContent = suspCount;
  if ($("wpm-whm-info")) {
    $("wpm-whm-info").textContent = sites.length
      ? `${sites.length} site(s) found · ${actCount} active · ${suspCount} suspended`
      : "No sites fetched yet.";
  }
}

function wpmGetFilteredSites() {
  const sites = state.wpmSites || [];
  const f = state.wpmFilter || "ALL";
  const q = (state.wpmSearch || "").trim().toLowerCase();
  return sites.filter(s => {
    if (f === "ACTIVE" && s.suspended) return false;
    if (f === "SUSPENDED" && !s.suspended) return false;
    if (q) {
      const matchDom = (s.domain || "").toLowerCase().includes(q);
      const matchUser = (s.user || "").toLowerCase().includes(q);
      if (!matchDom && !matchUser) return false;
    }
    return true;
  });
}

function renderWpmSitesList() {
  const tb = $("wpm-sites-table") ? $("wpm-sites-table").querySelector("tbody") : null;
  if (!tb) return;
  wpmUpdateCounts();
  const filtered = wpmGetFilteredSites();
  if (!filtered.length) {
    tb.innerHTML = `<tr><td colspan="4" class="muted" style="text-align:center; padding:12px;">${state.wpmSites.length ? "No matching sites found for this filter." : "Select source server and click Fetch."}</td></tr>`;
    wpmSyncDomainsFromSelection();
    return;
  }

  tb.innerHTML = filtered.map(s => {
    const isChecked = state.wpmSelectedDomains.has(s.domain);
    const badge = s.suspended
      ? `<span class="pill FAILED" style="font-size:11px; padding:2px 6px;">Suspended</span>`
      : `<span class="pill SUCCESS" style="font-size:11px; padding:2px 6px;">Active</span>`;
    return `<tr>
      <td class="chk"><input type="checkbox" class="wpm-site-chk" data-dom="${esc(s.domain)}" ${isChecked ? "checked" : ""}></td>
      <td><b>${esc(s.domain)}</b>${s.wp_version ? ` <span class="muted" style="font-size:11px;">(v${esc(s.wp_version)})</span>` : ""}</td>
      <td class="muted">${esc(s.user || "-")}</td>
      <td>${badge}</td>
    </tr>`;
  }).join("");

  tb.querySelectorAll(".wpm-site-chk").forEach(chk => {
    chk.onchange = () => {
      const dom = chk.dataset.dom;
      if (chk.checked) state.wpmSelectedDomains.add(dom);
      else state.wpmSelectedDomains.delete(dom);
      wpmSyncDomainsFromSelection();
    };
  });

  const pickerAll = $("wpm-picker-all");
  if (pickerAll) {
    pickerAll.checked = filtered.length > 0 && filtered.every(s => state.wpmSelectedDomains.has(s.domain));
  }
  wpmSyncDomainsFromSelection();
}

function wpmSyncDomainsFromSelection() {
  const count = state.wpmSelectedDomains.size;
  if ($("wpm-sel-count")) $("wpm-sel-count").textContent = `${count} selected`;
  const el = $("wpm-domains");
  if (el) {
    el.value = Array.from(state.wpmSelectedDomains).join("\n");
  }
}

function populateWpmDomains() {
  state.wpmSelectedDomains.clear();
  (state.wpmSites || []).forEach(s => {
    if (!s.suspended) state.wpmSelectedDomains.add(s.domain);
  });
  if (state.wpmSelectedDomains.size === 0) {
    (state.wpmSites || []).forEach(s => state.wpmSelectedDomains.add(s.domain));
  }
  renderWpmSitesList();
}

function renderWpm(rows) {
  const tb = $("wpm-table").querySelector("tbody");
  tb.innerHTML = rows.length ? rows.map(r => `<tr>
    <td>${esc(r.num)}</td>
    <td><b>${esc(r.domain || "")}</b></td>
    <td class="muted">${esc(r.new_user || r.user || "")}</td>
    <td>${esc(r.step || "")}</td>
    <td>${wpmStatusCell(r)}</td>
    <td>${esc(r.detail || "")}${r.hint ? `<div class="muted">Fix: ${esc(r.hint)}</div>` : ""}</td>
    <td class="mono">${r.seconds != null ? esc(r.seconds) + "s" : ""}</td>
    <td><button class="btn btn-xs btn-blue" data-wpm-view-site="${esc(r.domain || "")}">Report</button></td></tr>`).join("") : emptyRow(8);
  $("wpm-total").textContent = rows.length;
  $("wpm-succ").textContent = rows.filter(r => r.status === "SUCCESS" && r.key === "cleanup").length;
  $("wpm-fail").textContent = rows.filter(r => ["FAILED", "STOPPED"].includes(r.status)).length;
  $("wpm-queued").textContent = rows.filter(r => r.status === "RUNNING").length;

  tb.querySelectorAll("[data-wpm-view-site]").forEach(btn => {
    btn.onclick = () => {
      const dom = btn.dataset.wpmViewSite;
      wpmOpenSiteReportModal(dom);
    };
  });
  tb.querySelectorAll("[data-wpm-queue-sel]").forEach(sel => {
    sel.onchange = () => wpmQueueAction(sel.value, sel.dataset.dom, sel);
  });
}

/* The status itself is the control: while a site is still waiting, clicking it
   opens the choices. A site that is already migrating cannot be interrupted,
   so its status stays a plain pill. */
function wpmStatusCell(r) {
  const dom = esc(r.domain || "");
  if (r.status === "QUEUED") {
    return `<select class="status-sel QUEUED" data-wpm-queue-sel data-dom="${dom}" title="Click to hold this site back">
      <option value="">Queued</option>
      <option value="pause">Pause — let the next site go first</option>
    </select>`;
  }
  if (r.status === "PAUSED") {
    return `<select class="status-sel PAUSED" data-wpm-queue-sel data-dom="${dom}" title="Click to put it back in the queue">
      <option value="">Paused</option>
      <option value="resume">Resume — put back in the queue</option>
    </select>`;
  }
  return pill(r.status);
}

async function wpmQueueAction(action, domain, sel) {
  if (!action) return;
  const jobId = state.jobs.wp_migrate;
  if (!jobId) { toast("No run", "Nothing is migrating right now.", "warn"); sel.value = ""; return; }
  sel.disabled = true;
  const r = await api("/api/wpmig/queue", { job_id: jobId, action, domain });
  sel.disabled = false;
  sel.value = "";
  if (!r.ok) { toast(action === "pause" ? "Cannot pause" : "Cannot resume", r.error, "warn"); return; }
  toast(action === "pause" ? "Paused" : "Resumed", r.message, "ok");
}
const uiWpm = {
  bar: "wpm-bar", pct: "wpm-pct", status: "wpm-status", console: "wpm-console", render: renderWpm,
  // the package is wiped when a run ends, so the picker has to be re-read
  onDone: () => { wpmLoadJobs(); wpmLoadWpPackages(); }
};

/* ---------- WordPress package: drag & drop / pick from this computer ------ */
async function wpmLoadWpPackages(selectName) {
  const sel = $("wpm-wp-zip");
  if (!sel) return;
  const r = await api("/api/wpmig/wp_packages");
  if (!r.ok) return;
  const items = r.items || [];
  sel.innerHTML = items.length
    ? items.map(i => `<option value="${esc(i.name)}">${esc(i.name)} (${esc(i.size_h)})</option>`).join("")
    : `<option value="">No package uploaded yet</option>`;
  if (selectName && items.some(i => i.name === selectName)) sel.value = selectName;

  // the drop area is only useful while there is nothing to use - once a
  // package is in, it gets out of the way and comes back on Remove
  const have = items.length > 0;
  if ($("wpm-drop")) $("wpm-drop").hidden = have;
  if ($("wpm-pkg-row")) $("wpm-pkg-row").hidden = !have;

  const hint = $("wpm-wp-hint");
  if (hint) {
    hint.textContent = have
      ? `Ready: ${sel.value} — its wp-config.php becomes the new site's config. Only this tool sees it; it is deleted when the run that uses it ends.`
      : "Drop your WordPress zip (with a fresh wp-config.php). It is not kept after a successful run — upload it again next time.";
  }
}

function wpmUploadPackage(file) {
  if (!file) return;
  if (!/\.zip$/i.test(file.name)) { toast("Wrong file", "Please choose a .zip file.", "warn"); return; }
  const bar = $("wpm-dz-bar"), fill = $("wpm-dz-fill");
  if (bar) { bar.hidden = false; fill.style.width = "0%"; }
  const fd = new FormData();
  fd.append("file", file);
  const xhr = new XMLHttpRequest();
  xhr.open("POST", "/api/wpmig/upload_wp");
  if (PAGE_USER) xhr.setRequestHeader("X-Suite-User", PAGE_USER);
  xhr.upload.onprogress = (e) => {
    if (e.lengthComputable && fill) fill.style.width = Math.round(e.loaded / e.total * 100) + "%";
  };
  xhr.onload = async () => {
    if (bar) bar.hidden = true;
    let d = {};
    try { d = JSON.parse(xhr.responseText); } catch (e) {}
    if (!d.ok) { toast("Upload failed", d.error || `HTTP ${xhr.status}`, "err"); return; }
    await wpmLoadWpPackages(d.name);
    toast("Package ready", `${d.name} (${d.size_h}) uploaded.` + (d.warning ? " " + d.warning : ""),
      d.warning ? "warn" : "ok");
  };
  xhr.onerror = () => { if (bar) bar.hidden = true; toast("Upload failed", "The connection dropped.", "err"); };
  xhr.send(fd);
}

const wpmDrop = $("wpm-drop");
if (wpmDrop) {
  wpmDrop.addEventListener("click", () => $("wpm-file").click());
  if ($("wpm-browse-btn")) {
    $("wpm-browse-btn").addEventListener("click", (e) => {
      e.stopPropagation();
      $("wpm-file").click();
    });
  }
  if ($("wpm-file")) $("wpm-file").addEventListener("change", (e) => wpmUploadPackage(e.target.files[0]));
  ["dragenter", "dragover"].forEach(ev => wpmDrop.addEventListener(ev, (e) => {
    e.preventDefault(); e.stopPropagation(); wpmDrop.classList.add("over");
  }));
  ["dragleave", "drop"].forEach(ev => wpmDrop.addEventListener(ev, (e) => {
    e.preventDefault(); e.stopPropagation(); wpmDrop.classList.remove("over");
  }));
  wpmDrop.addEventListener("drop", (e) => {
    e.preventDefault(); e.stopPropagation();
    const f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
    if (f) wpmUploadPackage(f);
  });
}

function wpmGeneratePassword() {
  const chars = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789!@#$%^&*";
  let pw = "";
  for (let i = 0; i < 16; i++) {
    pw += chars.charAt(Math.floor(Math.random() * chars.length));
  }
  const inp = $("wpm-cp-pass");
  if (inp) {
    inp.value = pw;
    inp.type = "text";
    if ($("wpm-pw-toggle")) $("wpm-pw-toggle").textContent = "Hide";
    toast("Password Generated", "Strong password set for all cPanel accounts.", "ok");
  }
}

function wpmTogglePassword() {
  const inp = $("wpm-cp-pass");
  const btn = $("wpm-pw-toggle");
  if (!inp || !btn) return;
  if (inp.type === "password") {
    inp.type = "text";
    btn.textContent = "Hide";
  } else {
    inp.type = "password";
    btn.textContent = "Show";
  }
}

if ($("wpm-pw-gen")) $("wpm-pw-gen").addEventListener("click", wpmGeneratePassword);
if ($("wpm-pw-toggle")) $("wpm-pw-toggle").addEventListener("click", wpmTogglePassword);

/* ---------------------------- cleanup reports & junk purge ---------------------------- */
async function wpmLoadJobs() {
  const r = await api("/api/wpmig/jobs");
  if (!r.ok) return;
  state.wpmJobs = r.jobs || [];
  state.wpmJobSel = new Set([...state.wpmJobSel].filter(j => state.wpmJobs.some(x => x.job === j)));
  wpmRenderJobs();
}

/* One flat row per site. No run grouping, no nesting - every site carries its
   own report and its own purge, and the tick boxes select sites. */
function wpmSiteList() {
  const out = [];
  (state.wpmJobs || []).forEach(j => {
    const when = (j.started || "").replace("T", " ").slice(0, 16);
    (j.site_rows || [{ domain: j.domain, ok: !j.failed_step, steps_done: j.steps_done,
                       failed_step: j.failed_step, leftover_count: 0, leftover_h: "0 B",
                       leftover_state: "unknown", can_purge: true }]).forEach(s => {
      out.push(Object.assign({}, s, { job: j.job, started: when, steps_total: j.steps_total,
                                      key: j.job + "|" + s.domain }));
    });
  });
  return out;
}

function wpmRenderJobs() {
  const tb = $("wpm-jobs-table").querySelector("tbody");
  const sites = wpmSiteList();
  state.wpmJobSel = new Set([...state.wpmJobSel].filter(k => sites.some(s => s.key === k)));

  tb.innerHTML = sites.length ? sites.map(s => `<tr>
    <td class="chk"><input type="checkbox" class="wpmj" data-k="${esc(s.key)}" ${state.wpmJobSel.has(s.key) ? "checked" : ""}></td>
    <td><b>${esc(s.domain)}</b>
      ${s.ok ? `<span class="pill SUCCESS">done</span>`
             : `<span class="pill FAILED">${esc(s.failed_step || "failed")}</span>`}</td>
    <td class="muted">${esc(s.steps_done)}${s.steps_total ? "/" + esc(s.steps_total) : ""}</td>
    <td${s.checked_at ? ` title="checked ${esc(s.checked_at)}"` : ""}>${wpmLeftoverLabel(s)}</td>
    <td class="muted" title="${esc(s.job)}">${esc(s.started)}</td>
    <td>
      <div class="row-gap">
        <button class="btn btn-xs btn-blue" data-wpm-site-report="${esc(s.domain)}" data-job="${esc(s.job)}">View Report</button>
        ${s.can_purge
          ? `<button class="btn btn-xs danger-text" data-wpm-site-purge="${esc(s.domain)}" data-job="${esc(s.job)}" title="Delete this site's junk from both servers">Purge Junk</button>`
          : `<span class="jl-none" title="The servers came back empty for this site - there is nothing left to delete">nothing to purge</span>`}
      </div>
    </td>
  </tr>`).join("") : emptyRow(6, "No runs stored yet.");

  tb.querySelectorAll(".wpmj").forEach(cb => cb.onchange = () => {
    if (cb.checked) state.wpmJobSel.add(cb.dataset.k); else state.wpmJobSel.delete(cb.dataset.k);
    wpmJobHint();
  });
  tb.querySelectorAll("[data-wpm-site-report]").forEach(btn => {
    btn.onclick = () => wpmOpenSiteFilesModal(btn.dataset.job, btn.dataset.wpmSiteReport);
  });
  tb.querySelectorAll("[data-wpm-site-purge]").forEach(btn => {
    btn.onclick = () => wpmPurgeSiteJunk(btn.dataset.job, [btn.dataset.wpmSitePurge]);
  });
  wpmJobHint();
}

function wpmJobHint() {
  const hint = $("wpm-job-hint");
  if (!hint) return;
  const n = state.wpmJobSel.size;
  hint.hidden = !n;
  hint.textContent = n
    ? `${n} site(s) ticked — "Purge Junk Files" clears them, "Delete Reports" removes the stored reports.`
    : "";
}

/* What the "Junk left" cell says.

   Only two of these come from the servers themselves - "clean" and "present",
   written the moment the tool looked, which is when a report was opened or a
   purge was run. The rest are what the run believed when it ended, because a
   site that failed never reached the cleanup step and a cleanup that ran
   cannot promise the files really went. */
function wpmLeftoverLabel(s) {
  switch (s.leftover_state) {
    case "clean":
      return `<span class="jl-ok">✓ nothing left on the servers</span>`;
    case "present":
      return `<span class="jl-warn"><b>${esc(s.leftover_h)}</b> · `
           + `${esc(s.leftover_count)} item(s) still there</span>`;
    case "kept":
      return `<span class="jl-warn"><b>${esc(s.leftover_h)}</b> · `
           + `${esc(s.leftover_count)} item(s) kept</span>`;
    case "removed":
      return `<span class="jl-plain">cleaned by the run</span>`;
    case "unknown":
      return `<span class="jl-warn">not checked — open the report</span>`;
    default:
      return `<span class="jl-none">nothing was made</span>`;
  }
}

function wpmFileLink(ctx, it) {
  return `/api/wpmig/fetch?job=${encodeURIComponent(ctx.job)}`
    + `&domain=${encodeURIComponent(ctx.domain)}&side=${encodeURIComponent(it.side)}`
    + `&kind=${encodeURIComponent(it.kind)}&path=${encodeURIComponent(it.path)}`;
}

function wpmFileRows(ctx, items) {
  if (!items.length) {
    return `<tr><td colspan="5" class="wpm-files-empty">This folder is empty.</td></tr>`;
  }
  return items.map(it => `<tr>
    <td class="wpm-ic">${it.kind === "folder" ? "\u{1F4C1}" : "\u{1F4C4}"}</td>
    <td>
      ${it.kind === "folder"
        ? `<a href="#" class="wpm-fname" data-wpm-open="${esc(it.path)}" data-side="${esc(it.side)}">${esc(it.name)}</a>`
        : `<span class="wpm-fname">${esc(it.name)}</span>`}
      ${it.what ? `<span class="wpm-fwhat">${esc(it.what)}</span>` : ""}
      <span class="wpm-fpath mono" title="${esc(it.path)}">${esc(it.path)}</span>
    </td>
    <td class="wpm-fwhere">${esc(it.server)}</td>
    <td class="wpm-fsize">${esc(it.size_h)}</td>
    <td class="wpm-fact">
      ${it.kind === "folder" ? `<button class="btn btn-xs" data-wpm-open="${esc(it.path)}" data-side="${esc(it.side)}">Open</button>` : ""}
      <a class="btn btn-xs btn-blue" href="${wpmFileLink(ctx, it)}">Download</a></td>
  </tr>`).join("");
}

function wpmWireFileRows(ctx) {
  $("modal-box").querySelectorAll("[data-wpm-open]").forEach(el => {
    el.onclick = (e) => {
      e.preventDefault();
      wpmBrowseFolder(ctx, el.dataset.wpmOpen, el.dataset.side);
    };
  });
}

async function wpmBrowseFolder(ctx, path, side) {
  const body = $("wpm-files-body");
  if (body) body.innerHTML = `<div class="muted" style="padding:14px;">Reading ${esc(path)} …</div>`;
  const r = await api("/api/wpmig/browse", { job: ctx.job, domain: ctx.domain, path, side });
  if (!r.ok) { toast("Cannot open", r.error, "warn"); wpmShowFileList(ctx); return; }
  const up = r.parent
    ? `<button class="btn btn-xs" data-wpm-open="${esc(r.parent)}" data-side="${esc(side)}">⬆ Up</button>`
    : `<button class="btn btn-xs" id="wpm-files-root">⬆ Back to the list</button>`;
  if (body) body.innerHTML = `
    <div class="wpm-crumb">
      ${up}<span class="mono">${esc(r.path)}</span>
      <span class="muted" style="margin-left:auto;">${esc(r.total_h)}</span>
    </div>
    <div class="wpm-files-wrap">${wpmFileTable(ctx, r.items)}</div>`;
  wpmWireFileRows(ctx);
  const root = $("wpm-files-root");
  if (root) root.onclick = () => wpmShowFileList(ctx);
}

/* The top level of the popup: whatever the run made, under the note that
   explains none of it is the live site. Coming back up from a folder lands
   here again, so the note is part of it rather than printed once. */
function wpmShowFileList(ctx) {
  const body = $("wpm-files-body");
  if (!body) return;
  body.innerHTML = (ctx.intro || "") + (ctx.items.length
    ? `<div class="wpm-files-wrap">${wpmFileTable(ctx, ctx.items)}</div>` : "");
  wpmWireFileRows(ctx);
}

function wpmFileTable(ctx, items) {
  return `<table class="wpm-files">
    <thead><tr><th style="width:26px;"></th><th>What it is</th><th>Where</th>
      <th style="text-align:right;">Size</th><th style="width:1%;"></th></tr></thead>
    <tbody>${wpmFileRows(ctx, items)}</tbody></table>`;
}

/* One site's leftovers on the servers: open a folder to look inside, download
   any single one, or let the tool walk through all of them. */
async function wpmOpenSiteFilesModal(jobId, domain) {
  const pt = progressToast("Reading the servers…", domain);
  const r = await api("/api/wpmig/site_files", { job: jobId, domain });
  if (!r.ok) { pt.settle("err", "Could not read", r.error); return; }
  pt.close();

  const ctx = { job: jobId, domain, items: r.items || [] };
  const n = ctx.items.length;
  const partial = !!(r.errors && r.errors.length);
  const mode = r.cleanup_mode === "auto" ? "Ran" : r.cleanup_mode === "manual" ? "Off" : "Never ran";
  const modeWhy = r.cleanup_mode === "auto"
    ? "Auto cleanup ran at the end of the migration and removed the run's own scratch."
    : r.cleanup_mode === "manual"
      ? "Auto cleanup was off, so the run kept everything it made for a manual check."
      : "The run stopped before the cleanup step, so anything it made is still where it left it.";

  openModal(`<div class="sum-h">
      <h2 class="wpm-rep-title">${esc(domain)}
        ${r.site_ok ? `<span class="pill SUCCESS">migrated</span>`
                    : `<span class="pill FAILED">did not finish</span>`}</h2>
      <div class="gen">What this run left behind on the old and the new server ·
        run <span class="mono">${esc(jobId)}</span></div>
    </div>
    <div class="sum-chips">
      <div class="sum-chip ${n ? "warn" : "ok"}">
        <span class="k">Still on the servers</span><span class="v">${n}</span></div>
      <div class="sum-chip ${n ? "accent" : ""}">
        <span class="k">Taking up</span><span class="v">${esc(r.total_h)}</span></div>
      <div class="sum-chip sm ${r.cleanup_mode === "auto" ? "ok" : "warn"}">
        <span class="k">Auto cleanup</span><span class="v">${esc(mode)}</span></div>
    </div>
    <div class="sum-hint">${esc(modeWhy)}</div>
    <div class="sum-body" id="wpm-files-body"></div>
    <div class="modal-f wpm-rep-f">
      <span class="muted" id="wpm-dl-note">${n
        ? "Click a folder to look inside. Download one at a time, or take the lot."
        : "Nothing to download — both servers are empty for this site."}</span>
      <div class="row-gap">
        ${n ? `<button class="btn btn-purple" id="wpm-dl-all">Download all (${esc(r.total_h)})</button>
               <button class="btn danger-text" id="wpm-rep-purge">Purge Junk</button>` : ""}
        <button class="btn" data-x="close">Close</button>
      </div>
    </div>`);
  $("modal-box").classList.add("lg");
  $("modal-box").querySelector('[data-x="close"]').onclick = closeModal;

  ctx.intro = (partial
    ? `<div class="sum-item warn">
         <div class="si-head">Could not read everything</div>
         <div class="si-line">${esc(r.errors.join("; "))} — the list below may be short of a few items.</div>
       </div>`
    : "")
    + (n
      ? `<div class="sum-item ok">
           <div class="si-head">None of this is the live site</div>
           <div class="si-line">Everything listed was produced by this run — the backup it took,
             the copy it unpacked <i>from that backup</i> and cleaned, and the files it moved out.
             The live site stays at <span class="mono">/home/&lt;user&gt;/public_html</span> on the
             old server and was never touched.</div>
         </div>`
      : `<div class="sum-item ok">
           <div class="si-head">Nothing left on the servers</div>
           <div class="si-line">Neither the old nor the new server still holds anything this run
             made for <b>${esc(domain)}</b>${partial
               ? ", as far as the tool could reach."
               : ". There is nothing left to purge."}</div>
         </div>`);
  wpmShowFileList(ctx);

  const purge = $("wpm-rep-purge");
  if (purge) {
    purge.onclick = () => { closeModal(); wpmPurgeSiteJunk(jobId, [domain]); };
  }

  const all = $("wpm-dl-all");
  if (all) {
    all.onclick = async () => {
      all.disabled = true;
      const note = $("wpm-dl-note");
      for (let i = 0; i < ctx.items.length; i++) {
        if (note) note.textContent = `Starting ${i + 1} of ${ctx.items.length}: ${ctx.items[i].name}`;
        // a hidden frame per file, so the downloads carry on after the popup closes
        const f = document.createElement("iframe");
        f.style.display = "none";
        f.src = wpmFileLink(ctx, ctx.items[i]);
        document.body.appendChild(f);
        setTimeout(() => f.remove(), 180000);
        await new Promise(res => setTimeout(res, 1200));
      }
      if (note) note.textContent = `All ${ctx.items.length} download(s) started — they carry on in the background.`;
      all.disabled = false;
    };
  }
  // the table learns from this look, so the row can drop its purge button
  wpmLoadJobs();
}

async function wpmOpenJobReportModal(jobId) {
  const pt = progressToast("Loading Report…", jobId);
  const r = await api("/api/wpmig/report", { job: jobId });
  if (!r.ok) { pt.settle("err", "Report Error", r.error || "Could not read report."); return; }
  pt.close();
  const d = r.data || {};
  const results = d.results || [];

  let bodyHtml = `<div class="sum-h">
    <h2>Cleanup Report: ${esc(jobId)}</h2>
    <div class="gen">Source: <b>${esc(d.source || "-")}</b> &rarr; Destination: <b>${esc(d.destination || "-")}</b> · Started: ${esc((d.started || "").replace("T", " "))}</div>
  </div>`;

  if (!results.length) {
    bodyHtml += `<div class="p-sm muted" style="padding:16px;">No detailed site results recorded for this run.</div>`;
  } else {
    bodyHtml += `<div class="sum-body" style="max-height: 480px; overflow-y: auto;">`;
    results.forEach(res => {
      const dom = res.domain || "-";
      const rep = res.report || {};
      const cl = rep.clean || {};
      const sql = rep.sql || {};
      const freed = cl.bytes_freed ? human(cl.bytes_freed) : "0 B";
      const entries = cl.entries_removed || 0;
      const malware = cl.malware || [];
      const droppedTables = (sql.dropped || []);
      const removedFiles = (cl.removed_sample || []);
      const leftovers = res.leftovers || [];
      const scanReports = res.scan_reports || [];

      bodyHtml += `<div class="sum-item ${res.ok ? "ok" : "fail"}" style="margin-bottom: 12px;">
        <div class="si-head" style="display:flex; justify-content:space-between; align-items:center;">
          <span><b>${esc(dom)}</b> — ${res.ok ? "Cleaned &amp; Migrated" : "Failed / Incomplete"}</span>
          <button class="btn btn-xs danger-text" data-wpm-purge-site-junk="${esc(dom)}" data-job="${esc(jobId)}">Purge Site Junk</button>
        </div>
        ${leftovers.length ? `<div style="margin-top:8px; padding:8px; border:1px solid var(--warn,#f2c66b); border-radius:5px;">
          <div style="font-weight:600; font-size:12.5px; color:var(--warn,#c98a16);">
            Auto cleanup was off — ${leftovers.length} file(s)/folder(s) still on the servers for ${esc(dom)}
          </div>
          <div class="mono" style="font-size:11px; margin-top:5px;">
            ${leftovers.map(l => `<div>• <b>${esc(l.size_h)}</b> &nbsp;${esc(l.path)}
              <span class="muted">[${esc(l.server)}] ${esc(l.what || "")}</span></div>`).join("")}
          </div>
        </div>` : ""}
        ${scanReports.length ? `<div style="margin-top:6px; font-size:12px;">
          <b>Scan reports kept in the tool:</b> ${scanReports.map(p => `<span class="mono">${esc(p.split(/[\\\\/]/).pop())}</span>`).join(", ")}
        </div>` : ""}
        <div style="font-size:12.5px; margin-top:6px;">
          <div><b>Space Freed:</b> ${esc(freed)} (${entries} file/dir entries removed)</div>
          ${cl.bytes_before ? `<div><b>wp-content size:</b> ${human(cl.bytes_before)} &rarr; ${human(cl.bytes_after)}</div>` : ""}
          ${droppedTables.length ? `<div><b>Dropped DB Tables (${droppedTables.length}):</b> <span class="mono">${esc(droppedTables.join(", "))}</span></div>` : ""}
          ${malware.length ? `<div style="color:var(--danger, #ef4444);"><b>Security Findings (${malware.length}):</b> ${esc(malware.map(m => m.path + " (" + (m.severity || "review") + ")").join(", "))}</div>` : ""}
          ${removedFiles.length ? `<details style="margin-top:6px;"><summary style="cursor:pointer; color:var(--brand); font-weight:600;">View Sample Cleaned Junk Files (${removedFiles.length})</summary>
            <div class="mono" style="font-size:11px; max-height:140px; overflow-y:auto; background:var(--surface-2); padding:6px; border-radius:4px; margin-top:4px;">
              ${removedFiles.map(f => `<div>• ${esc(f.path)} <span class="muted">(${esc(f.reason || "junk")}, ${esc(f.size_h || "")})</span></div>`).join("")}
            </div>
          </details>` : ""}
        </div>
      </div>`;
    });
    bodyHtml += `</div>`;
  }

  bodyHtml += `<div class="modal-f" style="display:flex; justify-content:space-between; align-items:center;">
    <button class="btn btn-purple" id="wpm-modal-purge-all" data-job="${esc(jobId)}">Purge All Junk for this Run</button>
    <button class="btn" data-x="close">Close</button>
  </div>`;

  openModal(bodyHtml);
  $("modal-box").classList.add("lg");
  $("modal-box").querySelector('[data-x="close"]').onclick = closeModal;

  $("modal-box").querySelectorAll("[data-wpm-purge-site-junk]").forEach(btn => {
    btn.onclick = () => {
      const sdom = btn.dataset.wpmPurgeSiteJunk;
      const jid = btn.dataset.job;
      wpmPurgeSiteJunk(jid, [sdom]);
    };
  });

  const purgeAllBtn = $("modal-box").querySelector("#wpm-modal-purge-all");
  if (purgeAllBtn) {
    purgeAllBtn.onclick = () => {
      wpmPurgeSiteJunk(purgeAllBtn.dataset.job, []);
    };
  }
}

async function wpmPurgeSiteJunk(jobId, domains) {
  const who = domains && domains.length ? domains.join(", ") : "every site of this run";
  confirmDialog("Purge junk files",
    `Delete everything this run left on the servers for ${who}? `
    + "That is the backup, the unpacked copy, the moved-out files and the packaged zip. "
    + "The scan reports are saved into the tool first, and the live site is never touched.",
    async () => {
      const pt = progressToast("Purging…", who);
      const r = await api("/api/wpmig/clean_junk", { job: jobId, domains });
      if (!r.ok) { pt.settle("err", "Purge failed", r.error); return; }
      pt.settle(r.freed_bytes ? "ok" : "warn", "Purge finished", r.summary);
      if (r.errors && r.errors.length) toast("Some items stayed", r.errors.join("; "), "warn");
      await wpmLoadJobs();
    }, true);
}


function wpmOpenSiteReportModal(domain) {
  const res = (state.results.wp_migrate || []).find(r => r.domain === domain)
    || (state.rows.wp_migrate || []).find(r => r.domain === domain);
  if (!res) { toast("Report", "No report data found for this site yet.", "warn"); return; }

  const rep = res.report || {};
  const cl = rep.clean || {};
  const sql = rep.sql || {};
  const freed = cl.bytes_freed ? human(cl.bytes_freed) : "0 B";
  const entries = cl.entries_removed || 0;
  const malware = cl.malware || [];
  const droppedTables = (sql.dropped || []);
  const removedFiles = (cl.removed_sample || []);

  openModal(`
    <div class="sum-h"><h2>${esc(domain)} — Cleanup &amp; Migration Details</h2><div class="gen">Status: <b>${esc(res.status || (res.ok ? "SUCCESS" : "DONE"))}</b></div></div>
    <div class="sum-body" style="max-height: 440px; overflow-y: auto;">
      <div class="sum-item ok">
        <div class="si-head">Storage &amp; Cleanup Breakdown</div>
        <div class="si-line"><b>Space freed:</b> ${esc(freed)}</div>
        <div class="si-line"><b>Entries purged:</b> ${esc(entries)} file(s)/folder(s)</div>
        ${cl.bytes_before ? `<div class="si-line"><b>Size reduction:</b> ${human(cl.bytes_before)} &rarr; ${human(cl.bytes_after)}</div>` : ""}
      </div>
      ${droppedTables.length ? `<div class="sum-item warn">
        <div class="si-head">Database Tables Dropped (${droppedTables.length})</div>
        <div class="mono" style="font-size:12px;">${esc(droppedTables.join(", "))}</div>
      </div>` : ""}
      ${malware.length ? `<div class="sum-item fail">
        <div class="si-head">Malware &amp; Security Findings (${malware.length})</div>
        ${malware.map(m => `<div class="si-line">• <b>${esc(m.path)}:</b> ${esc((m.hits || []).join("; ") || m.severity)}</div>`).join("")}
      </div>` : ""}
      ${removedFiles.length ? `<div class="sum-item ok">
        <div class="si-head">Removed Junk Files Sample (${removedFiles.length})</div>
        <div class="mono" style="font-size:11px; max-height:140px; overflow-y:auto; background:var(--surface-2); padding:6px; border-radius:4px;">
          ${removedFiles.map(f => `<div>• ${esc(f.path)} <span class="muted">(${esc(f.reason || "junk")}, ${esc(f.size_h || "")})</span></div>`).join("")}
        </div>
      </div>` : ""}
    </div>
    <div class="modal-f"><button class="btn" data-x="close">Close</button></div>
  `);
  $("modal-box").classList.add("lg");
  $("modal-box").querySelector('[data-x="close"]').onclick = closeModal;
}

function wpmPayload() {
  const doms = state.wpmSelectedDomains.size > 0
    ? Array.from(state.wpmSelectedDomains).join("\n")
    : $("wpm-domains").value;
  return {
    domains: doms,
    src_server_id: $("wpm-src-server").value,
    dest_server_id: $("wpm-dest-server").value,
    wp_zip: $("wpm-wp-zip").value,
    workers: $("wpm-parallel") ? parseInt($("wpm-parallel").value, 10) || 3 : 3,
    plan: $("wpm-plan").value.trim() || "default",
    cpanel_email: $("wpm-cp-email").value.trim(),
    cpanel_pass: $("wpm-cp-pass").value,
    overwrite_dest: $("wpm-overwrite").checked,
    create_account: $("wpm-create-acct").checked,
    uploads_keep_dirs: $("wpm-keep-dirs") ? $("wpm-keep-dirs").value : "elementor",
    drop_foreign_tables: $("wpm-foreign-tables") ? $("wpm-foreign-tables").checked : true,
    drop_unknown_tables: $("wpm-unknown-tables") ? $("wpm-unknown-tables").checked : false,
    deactivate_plugins: $("wpm-deactivate") ? $("wpm-deactivate").checked : true,
    // the decisions that change what a run does
    register_toolkit: $("wpm-toolkit") ? $("wpm-toolkit").checked : true,
    apply_security: $("wpm-apply-security") ? $("wpm-apply-security").checked : true,
    remove_threats: $("wpm-remove-threats") ? $("wpm-remove-threats").checked : true,
    auto_cleanup: $("wpm-auto-cleanup") ? $("wpm-auto-cleanup").checked : true,
    prune_images: $("wpm-prune-images") ? $("wpm-prune-images").checked : true,
  };
}

function wpmInspectModal(info) {
  const sizes = info.sizes || {};
  const row = (k, v) => `<div class="si-line"><b>${esc(k)}:</b> ${v}</div>`;
  const list = (arr, max) => esc((arr || []).slice(0, max).join(", ") + ((arr || []).length > max ? ` … +${arr.length - max}` : "")) || "-";
  openModal(`
    <div class="sum-h"><h2>${esc(info.domain)} — Site Inspection</h2><div class="gen">Read-only check of the old server</div></div>
    <div class="sum-body">
      <div class="sum-item ok"><div class="si-head">cPanel &amp; files</div>
        ${row("cPanel user", esc(info.user))}
        ${row("Document root", `<span class="mono">${esc(info.docroot)}</span>`)}
        ${row("Sizes", esc((sizes.docroot || {}).h || "-") + " total · wp-content " + esc((sizes["wp-content"] || {}).h || "-") +
    " · uploads " + esc((sizes["wp-content/uploads"] || {}).h || "-") + " · plugins " + esc((sizes["wp-content/plugins"] || {}).h || "-"))}
        ${row("wp-content", list(info.wp_content, 14))}
        ${row("Plugins (" + (info.plugins || []).length + ")", list(info.plugins, 12))}
        ${row("Themes (" + (info.themes || []).length + ")", list(info.themes, 12))}
        ${row("Active theme", esc(info.active_stylesheet || "-"))}
      </div>
      <div class="sum-item warn"><div class="si-head">Database</div>
        ${row("Database", esc(info.db_name || "-"))}
        ${row("Tables / size", esc(info.db_tables || "?") + " tables · " + esc(info.db_mb || "?") + " MB")}
        ${row("DB_HOST / charset / prefix", esc((info.config || {}).DB_HOST || "-") + " · " +
      esc((info.config || {}).DB_CHARSET || "-") + " · " + esc((info.config || {}).table_prefix || "-"))}
        ${row("Site URL", esc(info.siteurl || "-"))}
      </div>
    </div>
    <div class="modal-f"><button class="btn" data-x="close">Close</button></div>`);
  $("modal-box").classList.add("lg");
  $("modal-box").querySelector('[data-x="close"]').onclick = closeModal;
}

// Filter Segments (All / Active / Suspended)
document.querySelectorAll("#wpm-filter-seg .seg-btn").forEach(btn => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("#wpm-filter-seg .seg-btn").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    state.wpmFilter = btn.dataset.wpmFilter || "ALL";
    renderWpmSitesList();
  });
});

if ($("wpm-filter")) {
  $("wpm-filter").addEventListener("input", (e) => {
    state.wpmSearch = e.target.value;
    renderWpmSitesList();
  });
}

if ($("wpm-picker-all")) {
  $("wpm-picker-all").addEventListener("change", (e) => {
    const checked = e.target.checked;
    const filtered = wpmGetFilteredSites();
    filtered.forEach(s => {
      if (checked) state.wpmSelectedDomains.add(s.domain);
      else state.wpmSelectedDomains.delete(s.domain);
    });
    renderWpmSitesList();
  });
}

if ($("wpm-jobs-all")) $("wpm-jobs-all").addEventListener("change", (e) => {
  wpmSiteList().forEach(s => { if (e.target.checked) state.wpmJobSel.add(s.key); else state.wpmJobSel.delete(s.key); });
  wpmRenderJobs();
});

const USER_ICONS = {
  tools: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12.2 2h-.4a2 2 0 0 0-2 2l-.1.6a1 1 0 0 1-1.5.9l-.5-.3a2 2 0 0 0-2.7.7l-.2.4a2 2 0 0 0 .7 2.7l.5.3a1 1 0 0 1 0 1.8l-.5.3a2 2 0 0 0-.7 2.7l.2.4a2 2 0 0 0 2.7.7l.5-.3a1 1 0 0 1 1.5.9l.1.6a2 2 0 0 0 2 2h.4a2 2 0 0 0 2-2l.1-.6a1 1 0 0 1 1.5-.9l.5.3a2 2 0 0 0 2.7-.7l.2-.4a2 2 0 0 0-.7-2.7l-.5-.3a1 1 0 0 1 0-1.8l.5-.3a2 2 0 0 0 .7-2.7l-.2-.4a2 2 0 0 0-2.7-.7l-.5.3a1 1 0 0 1-1.5-.9l-.1-.6a2 2 0 0 0-2-2z"/><circle cx="12" cy="12" r="3"/></svg>',
  edit: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z"/></svg>',
  del: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2M6 6l1 14a2 2 0 0 0 2 2h6a2 2 0 0 0 2-2l1-14"/></svg>',
};
async function loadUsers() {
  const r = await api("/api/users");
  if (!r.ok) { toast("Access denied", r.error || "Admins only.", "err"); return; }
  state.userList = r.users; state.allTools = r.all_tools; state.toolLabels = r.tool_labels;
  const tb = $("users-table").querySelector("tbody");
  tb.innerHTML = r.users.length ? r.users.map(u => {
    const badges = u.tools.length
      ? u.tools.map(t => `<span class="tool-badge">${esc(r.tool_labels[t] || t)}</span>`).join("")
      : '<span class="muted">No tools assigned</span>';
    const toggle = `<label class="switch"><input type="checkbox" class="user-toggle" data-u="${esc(u.username)}" ${u.enabled ? "checked" : ""}><span class="track"></span></label>`;
    const actions = `<div class="actions">
      <button class="icon-btn" data-act="user-edit" data-u="${esc(u.username)}" title="Edit username / password">${USER_ICONS.edit}</button>
      <button class="icon-btn" data-act="user-tools" data-u="${esc(u.username)}" title="Edit tool access">${USER_ICONS.tools}</button>
      <button class="icon-btn danger" data-act="user-del" data-u="${esc(u.username)}" title="Delete user">${USER_ICONS.del}</button>
    </div>`;
    return `<tr><td><b>${esc(u.username)}</b></td><td>${pill(u.role.toUpperCase())}</td><td>${toggle}</td><td><div class="tool-badges">${badges}</div></td><td>${actions}</td></tr>`;
  }).join("") : emptyRow(5, "No users yet — click Add User.");
  tb.querySelectorAll(".user-toggle").forEach(cb => cb.onchange = async () => {
    const r2 = await api(`/api/users/${encodeURIComponent(cb.dataset.u)}/enabled`, { enabled: cb.checked });
    if (!r2.ok) { toast("Failed", r2.error, "err"); cb.checked = !cb.checked; return; }
    toast(cb.checked ? "Enabled" : "Disabled", `${cb.dataset.u} ${cb.checked ? "can now log in." : "blocked & logged out."}`, cb.checked ? "ok" : "warn");
  });
}

const LOG_TOOL_LABELS = {
  ssl: "Bulk SSL Manager", cf_setup: "Cloudflare Domain Setup", whm_db: "WHM Database Creator",
  site_builder: "WP Site Builder",
  migrator: "Cloudflare IP Replacer", purge: "Cloudflare Cache Purger", dns_manager: "DNS & Zone Manager",
  wp: "WordPress Manage", redirect: "HTTPS Redirect Manager", suspend: "Account Suspend / Unsuspend",
  transfer: "WHM Transfer Tool", wp_migrate: "WP Migration & Cleanup",
  cf: "Cloudflare Accounts", whm: "WHM Server Settings", licences: "License Manager", terminal: "Server Terminal",
  auth: "Login / Logout", settings: "Settings", wp_rebuild: "WP Rebuild & Clean", updates: "Update Center", users: "User Management", profile: "My Profile", storage: "Output Storage", logs: "Activity Logs",
};
const logToolName = (t) => LOG_TOOL_LABELS[t] || t;

// Update Center log lines end with "[ref uc:<schedule id>]" (the popup opens the run summary); Server Terminal
// lines end with "[ref term:<session id>]" (the popup shows every command of that session with its output)
const LOG_REF = /\s*\[ref (uc|term):([A-Za-z0-9_-]+)\]\s*$/;
const logParts = (l) => { const d = String(l.detail || ""), m = d.match(LOG_REF); return { text: d.replace(LOG_REF, ""), kind: m ? m[1] : "", ref: m ? m[2] : "" }; };
const LOG_ROWS = { all: [], mine: [] };
function logRowAttrs(scope, i) { return `class="log-row" data-log="${scope}:${i}" title="Click for the full entry"`; }
function openLogEntry(scope, i) {
  const l = (LOG_ROWS[scope] || [])[i]; if (!l) return;
  const p = logParts(l), dt = new Date(l.ts * 1000).toLocaleString();
  const rows = [["Time", dt], ...(scope === "all" ? [["User", l.username], ["Role", l.role]] : []), ["Tool", logToolName(l.tool)], ["Action", l.action]];
  openModal(`<div class="modal-h"><h2>${esc(l.action)}</h2><p>${esc(logToolName(l.tool))} · ${esc(dt)}</p></div>
    <div class="modal-b" id="log-pop"><table class="log-pop-table"><tbody>${rows.map(r => `<tr><th>${esc(r[0])}</th><td>${esc(r[1])}</td></tr>`).join("")}</tbody></table>
      <h4>Details</h4><div class="log-pop-detail">${p.text ? esc(p.text) : '<span class="muted">No further detail was recorded.</span>'}</div>
      ${p.kind === "uc" ? '<h4>Run summary</h4><div id="log-pop-runs"><span class="muted">Loading...</span></div>' : ""}
      ${p.kind === "term" ? '<h4>Terminal session</h4><div id="log-pop-term"><span class="muted">Loading...</span></div>' : ""}</div>
    <div class="modal-f"><button class="btn" data-x="close">Close</button></div>`);
  $("modal-box").querySelector('[data-x="close"]').onclick = closeModal;
  if (p.kind === "term") return showTermSession(p.ref);
  if (p.kind !== "uc") return;
  api("/api/uc/runs?schedule=" + encodeURIComponent(p.ref)).then(r => {
    const box = $("log-pop-runs"); if (!box) return;
    if (!r || !r.ok) { box.innerHTML = '<span class="muted">The run summary is not available to you (Update Center access is needed).</span>'; return; }
    const runs = r.runs || [];
    box.innerHTML = runs.length ? runs.map(x => `<div class="log-pop-run"><span>${esc(x.started ? new Date(x.started * 1000).toLocaleString() : "-")} · ${esc(String(x.status || "").replace(/_/g, " "))}</span>
        <button class="btn btn-xs btn-blue" data-ucact="summary" data-id="${esc(x.id)}" type="button">Summary</button></div>`).join("")
      : '<span class="muted">No finished run yet. A run shows up here after the server has finished it and Update Center has been refreshed.</span>';
  });
}
// Server Terminal log entry: the whole session, every command with its exit code and output. The command of
// the clicked line is opened and scrolled to; the others stay folded.
async function showTermSession(ref) {
  const [sid, cid] = String(ref).split("-");
  const r = await api("/api/term/log/" + encodeURIComponent(sid));
  const box = $("log-pop-term"); if (!box) return;
  if (!r || !r.ok) { box.innerHTML = `<span class="muted">${esc((r && r.error) || "The terminal session could not be loaded.")}</span>`; return; }
  const s = r.session, cmds = r.commands || [];
  const at = ts => ts ? new Date(ts * 1000).toLocaleString() : "-";
  const wanted = cid ? cmds.find(c => String(c.id) === cid) : null;
  box.innerHTML = `<div class="term-log-meta"><span><b>${esc(s.server_name)}</b> (${esc(s.host)})</span><span>${esc(s.username)}</span>
      <span>${esc(at(s.opened_at))} → ${esc(s.closed_at ? at(s.closed_at) : "still open")}</span><span>${cmds.length} command(s)</span></div>
    ${s.close_reason ? `<p class="muted">${esc(s.close_reason)}</p>` : ""}
    ${cmds.length ? cmds.map(c => `<details class="term-log-cmd${c.exit_code ? " fail" : ""}" data-term-cmd="${c.id}"${wanted && wanted.id === c.id ? " open" : ""}>
      <summary><code>${esc(c.command)}</code><span class="term-log-exit">exit ${esc(c.exit_code)}</span><span class="muted">${esc(at(c.at))}</span></summary>
      <pre class="term-log-out">${c.output ? esc(c.output) : '<span class="muted">(no output)</span>'}</pre>${c.truncated ? '<p class="muted">Long output: the middle part was not kept.</p>' : ""}</details>`).join("")
      : '<span class="muted">No command was run in this session.</span>'}`;
  const open = box.querySelector("details[open]"); if (open) open.scrollIntoView({ block: "nearest" });
}
document.addEventListener("click", (e) => {
  const tr = e.target.closest && e.target.closest("tr[data-log]"); if (!tr) return;
  const [scope, i] = tr.dataset.log.split(":"); openLogEntry(scope, +i);
});

async function loadLogs() {
  const params = new URLSearchParams();
  if ($("log-tool").value) params.set("tool", $("log-tool").value);
  if ($("log-user").value) params.set("user", $("log-user").value);
  const toEpoch = (v) => v ? Math.floor(new Date(v).getTime() / 1000) : "";
  if ($("log-date").value) {

    const day = $("log-date").value;
    params.set("from", Math.floor(new Date(day + "T00:00:00").getTime() / 1000));
    params.set("to", Math.floor(new Date(day + "T23:59:59").getTime() / 1000));
  } else {
    if ($("log-from").value) params.set("from", toEpoch($("log-from").value));
    if ($("log-to").value) params.set("to", toEpoch($("log-to").value));
  }
  const r = await api("/api/logs?" + params.toString());
  if (!r.ok) { toast("Access denied", r.error || "Admins only.", "err"); return; }

  const tSel = $("log-tool"), uSel = $("log-user");
  const tPrev = tSel.value, uPrev = uSel.value;
  tSel.innerHTML = '<option value="">All tools</option>' + (r.tools || []).map(t => `<option value="${esc(t)}">${esc(logToolName(t))}</option>`).join("");
  uSel.innerHTML = '<option value="">All users</option>' + (r.users || []).map(u => `<option>${esc(u)}</option>`).join("");
  tSel.value = tPrev; uSel.value = uPrev;
  const tb = $("logs-table").querySelector("tbody");
  LOG_ROWS.all = r.logs || [];
  tb.innerHTML = (r.logs || []).length ? r.logs.map((l, i) => {
    const dt = new Date(l.ts * 1000).toLocaleString(), d = logParts(l).text;
    return `<tr ${logRowAttrs("all", i)}><td class="mono">${esc(dt)}</td><td><b>${esc(l.username)}</b></td><td>${esc(l.role)}</td>
      <td>${esc(logToolName(l.tool))}</td><td>${esc(l.action)}</td><td class="log-detail" title="${esc(d)}">${esc(d)}</td></tr>`;
  }).join("") : emptyRow(6, "No log entries for this filter.");
}

async function loadMyLogs() {
  const params = new URLSearchParams();
  if ($("mylog-tool").value) params.set("tool", $("mylog-tool").value);
  const toEpoch = (v) => v ? Math.floor(new Date(v).getTime() / 1000) : "";
  if ($("mylog-date").value) {
    const day = $("mylog-date").value;
    params.set("from", Math.floor(new Date(day + "T00:00:00").getTime() / 1000));
    params.set("to", Math.floor(new Date(day + "T23:59:59").getTime() / 1000));
  } else {
    if ($("mylog-from").value) params.set("from", toEpoch($("mylog-from").value));
    if ($("mylog-to").value) params.set("to", toEpoch($("mylog-to").value));
  }
  const r = await api("/api/my/logs?" + params.toString());
  if (!r.ok) { toast("Error", r.error || "Could not load your logs.", "err"); return; }
  const tSel = $("mylog-tool"); const tPrev = tSel.value;
  tSel.innerHTML = '<option value="">All tools</option>' + (r.tools || []).map(t => `<option value="${esc(t)}">${esc((r.tool_labels || {})[t] || t)}</option>`).join("");
  tSel.value = tPrev;
  const tb = $("mylogs-table").querySelector("tbody");
  LOG_ROWS.mine = r.logs || [];
  tb.innerHTML = (r.logs || []).length ? r.logs.map((l, i) => {
    const dt = new Date(l.ts * 1000).toLocaleString(), d = logParts(l).text;
    return `<tr ${logRowAttrs("mine", i)}><td class="mono">${esc(dt)}</td><td>${esc(logToolName(l.tool))}</td><td>${esc(l.action)}</td><td class="log-detail" title="${esc(d)}">${esc(d)}</td></tr>`;
  }).join("") : emptyRow(4, "No activity recorded yet for this filter.");
}

function fmtSize(b) {
  if (b < 1024) return b + " B";
  if (b < 1048576) return (b / 1024).toFixed(1) + " KB";
  return (b / 1048576).toFixed(1) + " MB";
}
async function loadStorage() {
  const r = await api("/api/storage");
  if (!r.ok) { return; }
  $("storage-path").textContent = "Saved automatically in: " + r.root;
  const tb = $("storage-table").querySelector("tbody");
  tb.innerHTML = r.items.length ? r.items.map(it => `<tr>
    <td title="${esc(it.name)}"><b>${esc(it.name)}</b></td>
    <td>${it.type === "dir" ? "Folder" : "File"}</td>
    <td>${it.count}</td><td>${esc(fmtSize(it.size))}</td>
    <td><button class="icon-btn danger" data-act="storage-del" data-name="${esc(it.name)}" title="Delete">${USER_ICONS.del}</button></td></tr>`).join("")
    : emptyRow(5, "Output folder is empty.");
}

function profileModal() {
  const me = (ME && ME.username) || "";
  const isAdmin = !!(ME && ME.role === "admin");
  const nameField = isAdmin
    ? `<div class="field"><label>Username</label><input id="p-name" class="input" value="${esc(me)}"></div><hr class="modal-sep">`
    : "";
  const intro = isAdmin ? "Change your username and/or password." : "Change your password.";
  openModal(`
    <div class="modal-h"><h2>My Profile</h2><p>Signed in as <b>${esc(me)}</b>. ${intro}</p></div>
    <div class="modal-b">
      ${nameField}
      <div class="field"><label>Current Password <span class="muted">(only to change password)</span></label><input id="p-cur" type="password" class="input" placeholder="Current password"></div>
      <div class="field"><label>New Password</label><input id="p-new" type="password" class="input" placeholder="Leave blank to keep"></div>
      <div class="field"><label>Confirm New Password</label><input id="p-new2" type="password" class="input" placeholder="Repeat new password"></div>
    </div>
    <div class="modal-f"><button class="btn" data-x="cancel">Cancel</button><button class="btn btn-blue" data-x="ok">Save Changes</button></div>`);
  $("modal-box").querySelector('[data-x="cancel"]').onclick = closeModal;
  $("modal-box").querySelector('[data-x="ok"]').onclick = async () => {
    const newName = (isAdmin && $("p-name")) ? $("p-name").value.trim() : me;
    const newPass = $("p-new").value;
    let changed = [];
    if (isAdmin && newName && newName !== me) {
      const r = await api("/api/profile/username", { username: newName });
      if (!r.ok) { toast("Rename failed", r.error, "err"); return; }
      ME.username = newName; $("userName").textContent = newName; $("userAvatar").textContent = newName[0] || "U";
      changed.push("username");
    }
    if (newPass) {
      if (newPass !== $("p-new2").value) { toast("Mismatch", "New passwords do not match.", "err"); return; }
      const r = await api("/api/profile/password", { current: $("p-cur").value, new: newPass });
      if (!r.ok) { toast("Password failed", r.error, "err"); return; }
      changed.push("password");
    }
    const termPass = $("u-termpass").value;
    if (termPass) {
      const r = await api("/api/term/password/set", { username: target, password: termPass });
      if (!r.ok) { toast("Terminal password failed", r.error, "err"); return; }
      changed.push("terminal password");
    }
    if (!changed.length) { toast("No changes", "Nothing to update.", "warn"); return; }
    closeModal(); toast("Profile updated", `Updated ${changed.join(" & ")}.`, "ok");
  };
}
function toolCheckboxes(selected) {
  const all = (state.allTools || []).length && (state.allTools || []).every(t => (selected || []).includes(t));
  return `<label class="check"><input type="checkbox" class="utool-all" ${all ? "checked" : ""}><span><b>Select all tools</b></span></label>
    <div class="chk-grid">${(state.allTools || []).map(t =>
    `<label class="check"><input type="checkbox" class="utool" value="${t}" ${(selected || []).includes(t) ? "checked" : ""}><span>${esc((state.toolLabels || {})[t] || t)}</span></label>`).join("")}</div>`;
}
document.addEventListener("change", (e) => {
  if (e.target.classList.contains("utool-all")) {
    document.querySelectorAll(".utool").forEach(c => { c.checked = e.target.checked; });
  } else if (e.target.classList.contains("utool")) {
    const all = document.querySelector(".utool-all");
    if (all) all.checked = [...document.querySelectorAll(".utool")].every(c => c.checked);
  }
});
async function pwHistoryModal() {
  const r = await api("/api/password_history");
  if (!r.ok) { toast("Error", r.error || "Could not load history.", "err"); return; }
  const rows = r.history || [];
  const body = rows.length ? rows.map(h => {
    const dt = new Date(h.changed_at * 1000).toLocaleString();
    return `<tr><td class="mono">${esc(dt)}</td><td><b>${esc(h.username)}</b></td><td>${esc(h.changed_by || "-")}</td><td>${esc(h.method || "-")}</td></tr>`;
  }).join("") : emptyRow(4, "No password changes recorded yet.");
  openModal(`
    <div class="modal-h"><h2>Password History</h2><p>Every password change — who, when and how. Old passwords are never stored in readable form.</p></div>
    <div class="modal-b"><div class="table-wrap tall"><table><thead><tr><th>When</th><th>User</th><th>Changed By</th><th>Method</th></tr></thead><tbody>${body}</tbody></table></div></div>
    <div class="modal-f"><button class="btn" data-x="close">Close</button></div>`);
  $("modal-box").classList.add("lg");
  $("modal-box").querySelector('[data-x="close"]').onclick = closeModal;
}
function userAddModal() {
  openModal(`
    <div class="modal-h"><h2>Create User</h2><p>The user logs in with this username &amp; password.</p></div>
    <div class="modal-b">
      <div class="field"><label>Username</label><input id="u-name" class="input" placeholder="e.g. sara.k"></div>
      <div class="field"><label>Password</label><input id="u-pass" class="input" placeholder="Set a password"></div>
      <div class="field"><label>Allowed Tools</label>${toolCheckboxes([])}</div>
    </div>
    <div class="modal-f"><button class="btn" data-x="cancel">Cancel</button><button class="btn btn-blue" data-x="ok">Create User</button></div>`);
  $("modal-box").querySelector('[data-x="cancel"]').onclick = closeModal;
  $("modal-box").querySelector('[data-x="ok"]').onclick = async () => {
    const tools = [...document.querySelectorAll(".utool:checked")].map(c => c.value);
    const body = { username: $("u-name").value.trim(), password: $("u-pass").value, role: "user", tools };
    const r = await api("/api/users", body);
    if (!r.ok) { toast("Cannot create", r.error, "err"); return; }
    closeModal(); loadUsers(); toast("User created", "Share the username & password with them.", "ok");
  };
}
function userToolsModal(username) {
  const u = (state.userList || []).find(x => x.username === username); if (!u) return;
  openModal(`
    <div class="modal-h"><h2>Tool Access — ${esc(username)}</h2><p>Select which tools this user can open.</p></div>
    <div class="modal-b"><div class="field">${toolCheckboxes(u.tools)}</div></div>
    <div class="modal-f"><button class="btn" data-x="cancel">Cancel</button><button class="btn btn-blue" data-x="ok">Save Access</button></div>`);
  $("modal-box").querySelector('[data-x="cancel"]').onclick = closeModal;
  $("modal-box").querySelector('[data-x="ok"]').onclick = async () => {
    const tools = [...document.querySelectorAll(".utool:checked")].map(c => c.value);
    const r = await api(`/api/users/${encodeURIComponent(username)}/tools`, { tools }, "PUT");
    if (!r.ok) { toast("Failed", r.error, "err"); return; }
    closeModal(); loadUsers(); toast("Access updated", "", "ok");
  };
}
function userEditModal(username) {
  openModal(`
    <div class="modal-h"><h2>Edit User — ${esc(username)}</h2><p>Change the username and/or set a new password (no current password needed).</p></div>
    <div class="modal-b">
      <div class="field"><label>Username</label><input id="u-newname" class="input" value="${esc(username)}"></div>
      <div class="field"><label>New Password <span class="muted">(leave blank to keep current)</span></label><input id="u-newpass" type="password" class="input" placeholder="New password (optional)"></div>
      <div class="field"><label>Terminal Password <span class="muted">(Server Terminal lock; leave blank to keep current)</span></label><input id="u-termpass" type="password" class="input" autocomplete="new-password" placeholder="New terminal password (optional, 8+ characters)"></div>
    </div>
    <div class="modal-f"><button class="btn" data-x="cancel">Cancel</button><button class="btn btn-blue" data-x="ok">Save Changes</button></div>`);
  $("modal-box").querySelector('[data-x="cancel"]').onclick = closeModal;
  $("modal-box").querySelector('[data-x="ok"]').onclick = async () => {
    const newName = $("u-newname").value.trim();
    const newPass = $("u-newpass").value;
    let target = username, changed = [];
    if (newName && newName !== username) {
      const r = await api(`/api/users/${encodeURIComponent(username)}/username`, { username: newName }, "PUT");
      if (!r.ok) { toast("Rename failed", r.error, "err"); return; }
      target = newName; changed.push("username");
    }
    if (newPass) {
      const r = await api(`/api/users/${encodeURIComponent(target)}/password`, { password: newPass });
      if (!r.ok) { toast("Password failed", r.error, "err"); return; }
      changed.push("password");
    }
    const termPass = $("u-termpass").value;
    if (termPass) {
      const r = await api("/api/term/password/set", { username: target, password: termPass });
      if (!r.ok) { toast("Terminal password failed", r.error, "err"); return; }
      changed.push("terminal password");
    }
    if (!changed.length) { toast("No changes", "Nothing to update.", "warn"); return; }
    closeModal(); loadUsers(); toast("User updated", `Updated ${changed.join(" & ")} for ${target}.`, "ok");
  };
}

const DNS_DEFAULT = [
  ["A", "@", "{IP}", "Proxied: Yes", "-"],
  ["A", "mail", "{IP}", "DNS Only: No", "-"],
  ["CNAME", "www", "{domain}", "Proxied: Yes", "-"],
  ["MX", "@", "mail.{domain}", "DNS Only: No", "1"],
];
function resetDnsTemplate() { state.dnsTemplate = DNS_DEFAULT.map(r => r.slice()); renderDnsTemplate(); }
function renderDnsTemplate() {
  const tb = $("dns-tpl-table").querySelector("tbody");
  tb.innerHTML = state.dnsTemplate.map((r, i) => `<tr data-i="${i}"><td>${esc(r[0])}</td><td>${esc(r[1])}</td><td>${esc(r[2])}</td><td>${esc(r[3])}</td><td>${esc(r[4])}</td></tr>`).join("");
  tb.querySelectorAll("tr").forEach(tr => tr.onclick = () => { tb.querySelectorAll("tr").forEach(x => x.classList.remove("selected")); tr.classList.add("selected"); });
}
function currentDnsTemplate() {
  return state.dnsTemplate.map(r => {
    let prio = 1; const pv = String(r[4]); if (pv !== "-") { const n = parseInt(pv, 10); if (!isNaN(n)) prio = n; }
    return { type: String(r[0]).toUpperCase(), name: String(r[1]), content: String(r[2]), proxied: String(r[3]).includes("Yes"), priority: prio };
  });
}
function dnsTemplateAddModal() {
  openModal(`
    <div class="modal-h"><h2>Add DNS Record Template</h2></div>
    <div class="modal-b">
      <div class="field"><label>Record Type</label><select id="m-type" class="select"><option>A</option><option>AAAA</option><option>CNAME</option><option>MX</option><option>TXT</option><option>SPF</option><option>NS</option></select></div>
      <div class="field"><label>Name / Host (@ for root)</label><input id="m-name" class="input" value="@"></div>
      <div class="field"><label>Target / Value ({IP} or {domain} supported)</label><input id="m-content" class="input" value="{IP}"></div>
      <label class="check"><input type="checkbox" id="m-proxy" checked><span>Proxied through Cloudflare</span></label>
      <div class="field"><label>Priority (MX only)</label><input id="m-prio" class="input" value="10"></div>
    </div>
    <div class="modal-f"><button class="btn" data-x="cancel">Cancel</button><button class="btn btn-blue" data-x="ok">Add Record</button></div>`);
  const typeSel = $("m-type"), proxy = $("m-proxy"), prio = $("m-prio");
  typeSel.onchange = () => {
    const v = typeSel.value; const proxable = ["A", "AAAA", "CNAME"].includes(v);
    proxy.disabled = !proxable; if (!proxable) proxy.checked = false;
    prio.disabled = v !== "MX";
  };
  typeSel.onchange();
  $("modal-box").querySelector('[data-x="cancel"]').onclick = closeModal;
  $("modal-box").querySelector('[data-x="ok"]').onclick = () => {
    const t = typeSel.value.toUpperCase(), n = $("m-name").value.trim(), c = $("m-content").value.trim();
    if (!n || !c) { toast("Missing", "Name and Value cannot be empty.", "err"); return; }
    const p = (proxy.checked && ["A", "AAAA", "CNAME"].includes(t)) ? "Proxied: Yes" : "DNS Only: No";
    const pr = t === "MX" ? (prio.value.trim() || "-") : "-";
    state.dnsTemplate.push([t, n, c, p, pr]); renderDnsTemplate(); closeModal();
  };
}
function dnsTemplateDelete() {
  const sel = $("dns-tpl-table").querySelector("tr.selected");
  if (!sel) { toast("Select record", "Select a template row to delete.", "warn"); return; }
  state.dnsTemplate.splice(parseInt(sel.dataset.i, 10), 1); renderDnsTemplate();
}

function renderCfZones() {
  const flt = $("cf-zone-filter").value.toLowerCase();
  const tb = $("cf-zones-table").querySelector("tbody");
  const shown = state.cfZones.filter(z => {
    const st = (z.status || "unknown").toLowerCase();
    if (flt === "all statuses") return true;
    if (flt === "other") return !["active", "pending", "moved"].includes(st);
    return st === flt;
  });
  tb.innerHTML = shown.length ? shown.map((z, i) => `<tr>
    <td class="chk"><input type="checkbox" class="cfz" data-name="${esc(z.name)}" ${state.cfZoneSel.has(z.name) ? "checked" : ""}></td>
    <td>${i + 1}</td><td title="${esc(z.name)}">${esc(z.name)}</td><td>${pill(String(z.status).toUpperCase())}</td></tr>`).join("") : emptyRow(4, "No domains. Click 'Fetch Domains from CF'.");
  tb.querySelectorAll(".cfz").forEach(cb => cb.onchange = () => {
    if (cb.checked) state.cfZoneSel.add(cb.dataset.name); else state.cfZoneSel.delete(cb.dataset.name);
    updateCfZoneInfo();
  });
  updateCfZoneInfo();
}
function updateCfZoneInfo() {
  const shown = $("cf-zones-table").querySelectorAll("tbody .cfz").length;
  $("cf-zone-info").textContent = `Showing ${shown} domain(s) | ${state.cfZoneSel.size} selected`;
}
$("cf-zone-filter").addEventListener("change", renderCfZones);
$("cf-zone-all").addEventListener("change", (e) => {
  const boxes = $("cf-zones-table").querySelectorAll("tbody .cfz");
  boxes.forEach(cb => { cb.checked = e.target.checked; if (e.target.checked) state.cfZoneSel.add(cb.dataset.name); else state.cfZoneSel.delete(cb.dataset.name); });
  updateCfZoneInfo();
});
function loadZonesToQueue(all) {
  const names = all ? Array.from($("cf-zones-table").querySelectorAll("tbody .cfz")).map(c => c.dataset.name)
                    : Array.from(state.cfZoneSel);
  const picked = all ? names : (names.length ? names : Array.from($("cf-zones-table").querySelectorAll("tbody .cfz")).map(c => c.dataset.name));
  if (!picked.length) { toast("No domains", "Nothing to load.", "warn"); return; }
  const el = $("cf-domains");
  const existing = el.value.split("\n").map(l => l.trim()).filter(l => l && !l.startsWith("#"));
  picked.forEach(d => { if (!existing.includes(d)) existing.push(d); });
  el.value = existing.join("\n") + "\n"; el.dispatchEvent(new Event("input"));
  toast("Loaded", `Loaded ${picked.length} domain(s) into the setup queue.`, "ok");
}

function mask(t) { return (t && t.length > 10) ? t.slice(0, 6) + "..." + t.slice(-4) : (t || "-"); }
function renderCfAccountsTable() {
  const tb = $("cfacc-table").querySelector("tbody");
  const accs = state.config.cf_accounts || [];
  tb.innerHTML = accs.length ? accs.map((a, i) => `<tr>
    <td>${i + 1}</td><td>${esc(a.name)}</td><td>${esc(a.email || "-")}</td>
    <td class="mono">${esc(mask(a.token))}</td><td class="mono">${esc(mask(a.key))}</td>
    <td class="actions">
      <button class="icon-btn" data-act="cf-acc-edit" data-i="${i}" title="Edit"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z"/></svg></button>
      <button class="icon-btn danger" data-act="cf-acc-del" data-i="${i}" title="Delete"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2M6 6l1 14a2 2 0 0 0 2 2h6a2 2 0 0 0 2-2l1-14"/></svg></button>
    </td></tr>`).join("") : emptyRow(6, "No Cloudflare accounts configured.");
}
function cfAccountModal(idx) {
  const a = idx != null ? state.config.cf_accounts[idx] : { name: "", email: "", token: "", key: "" };
  openModal(`
    <div class="modal-h"><h2>${idx != null ? "Edit" : "New"} Cloudflare Account</h2></div>
    <div class="modal-b">
      <div class="field"><label>Account Label / Name</label><input id="a-name" class="input" value="${esc(a.name)}" placeholder="e.g. Cloudflare 05"></div>
      <div class="field"><label>Email Address</label><input id="a-email" class="input" value="${esc(a.email)}" placeholder="name@domain.com"></div>
      <div class="field"><label>API Token (Bearer)</label><input id="a-token" class="input" value="${esc(a.token)}" placeholder="cfut_..."></div>
      <div class="field"><label>Global API Key (optional)</label><input id="a-key" class="input" value="${esc(a.key)}" placeholder="cfk_..."></div>
    </div>
    <div class="modal-f"><button class="btn" data-x="cancel">Cancel</button><button class="btn btn-blue" data-x="ok">Save</button></div>`);
  $("modal-box").querySelector('[data-x="cancel"]').onclick = closeModal;
  const okBtn = $("modal-box").querySelector('[data-x="ok"]');
  okBtn.onclick = async () => {
    if (okBtn.disabled) return;                       // a second click while saving would add the account twice
    const body = { name: $("a-name").value.trim(), email: $("a-email").value.trim(), token: $("a-token").value.trim(), key: $("a-key").value.trim() };
    if (idx != null) body.expect = a.name;           // the server refuses if another account now sits at this position
    okBtn.disabled = true; okBtn.textContent = "Saving...";
    let r;
    try {
      r = idx != null ? await api(`/api/cf_accounts/${idx}`, body, "PUT") : await api("/api/cf_accounts", body, "POST");
    } finally { okBtn.disabled = false; okBtn.textContent = "Save"; }
    if (r.stale) { closeModal(); await loadConfig(); toast("List changed", r.error, "warn"); return; }
    if (!r.ok) { toast("Validation error", r.error, "err"); return; }
    closeModal(); await loadConfig(); toast("Saved", "Cloudflare account saved.", "ok");
  };
}

function renderWhmTable() {
  const tb = $("whm-table").querySelector("tbody");
  const srv = state.config.whm_servers || [];
  tb.innerHTML = srv.length ? srv.map((s, i) => `<tr>
    <td>${s.active ? pill("ACTIVE") : '<span class="pill QUEUED">—</span>'}</td>
    <td>${esc(s.name)}</td><td>${esc(s.host)}</td><td>${esc(s.port)}</td><td class="mono">${esc(mask(s.token))}</td>
    <td class="actions">
      <button class="icon-btn" data-act="whm-srv-activate" data-i="${i}" title="Set Active"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="m12 3 2.6 5.3 5.9.9-4.3 4.1 1 5.8L12 16.9 6.8 19l1-5.8L3.5 9.2l5.9-.9z"/></svg></button>
      <button class="icon-btn" data-act="whm-srv-test" data-i="${i}" title="Test Connection"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M22 12h-4l-3 9L9 3l-3 9H2"/></svg></button>
      <button class="icon-btn" data-act="whm-srv-edit" data-i="${i}" title="Edit"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z"/></svg></button>
      <button class="icon-btn danger" data-act="whm-srv-del" data-i="${i}" title="Delete"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2M6 6l1 14a2 2 0 0 0 2 2h6a2 2 0 0 0 2-2l1-14"/></svg></button>
    </td></tr>`).join("") : emptyRow(6, "No WHM servers configured.");
}
function whmServerModal(idx) {
  const s = idx != null ? state.config.whm_servers[idx] : { name: "", host: "", port: 2087, token: "", active: true, ssh_enabled: false, ssh_port: 22, ssh_key_name: "", ssh_pub_key: "", ssh_priv_key: "", ssh_passphrase: "" };
  openModal(`
    <div class="modal-h"><h2>${idx != null ? "Edit" : "New"} WHM Server</h2></div>
    <div class="modal-b">
      <div class="field"><label>Server Name / Label</label><input id="s-name" class="input" value="${esc(s.name)}" placeholder="e.g. Server 02"></div>
      <div class="field"><label>Server Host (IP or FQDN)</label><input id="s-host" class="input" value="${esc(s.host)}" placeholder="e.g. 203.0.113.10"></div>
      <div class="field"><label>WHM Port</label><input id="s-port" class="input" value="${esc(s.port || 2087)}"></div>
      <div class="field"><label>WHM API Token</label><input id="s-token" class="input" value="${esc(s.token)}" placeholder="e.g. 9F2KQ7...  (WHM » API Tokens)"></div>
      <label class="check"><input type="checkbox" id="s-active" ${s.active ? "checked" : ""}><span>Set as Active Server</span></label>
      <div style="display:flex;align-items:center;justify-content:space-between;margin-top:14px;padding:6px 0;">
        <span style="font-weight:600;font-size:13px;">Enable SSH Key Authentication</span>
        <label class="switch">
          <input type="checkbox" id="s-ssh-enable" ${s.ssh_enabled ? "checked" : ""}>
          <span class="track"></span>
        </label>
      </div>
      <div id="s-ssh-box" class="subcard mt-sm" ${s.ssh_enabled ? "" : "hidden"}>
        <div class="field"><label>SSH Key Name</label><input id="s-ssh-key-name" class="input sm-input" value="${esc(s.ssh_key_name || "")}" placeholder="e.g. id_rsa or Main-73"></div>
        <div class="field"><label>SSH Port</label><input id="s-ssh-port" class="input sm-input" value="${esc(s.ssh_port || 22)}"></div>
        <div class="field"><label>SSH Public Key</label><textarea id="s-ssh-pub" class="paste-box mono" placeholder="ssh-rsa AAAAB3...">${esc(s.ssh_pub_key || "")}</textarea></div>
        <div class="field"><label>SSH Private Key</label><textarea id="s-ssh-priv" class="paste-box mono" placeholder="-----BEGIN OPENSSH PRIVATE KEY-----...">${esc(s.ssh_priv_key || "")}</textarea></div>
        <div class="field"><label>SSH Key Password (Passphrase - Optional)</label><input type="password" id="s-ssh-pass" class="input sm-input" placeholder="SSH Key Password (leave blank if none)" value="${esc(s.ssh_passphrase || "")}"></div>
      </div>
    </div>
    <div class="modal-f"><button class="btn" data-x="cancel">Cancel</button><button class="btn btn-blue" data-x="ok">Save</button></div>`);
  $("modal-box").querySelector('[data-x="cancel"]').onclick = closeModal;
  const sshToggle = $("s-ssh-enable");
  if (sshToggle) {
    sshToggle.onchange = () => { $("s-ssh-box").hidden = !sshToggle.checked; };
  }
  const okBtn = $("modal-box").querySelector('[data-x="ok"]');
  okBtn.onclick = async () => {
    if (okBtn.disabled) return;                       // a second click while saving would add the server twice
    const body = {
      name: $("s-name").value.trim(),
      host: $("s-host").value.trim(),
      port: $("s-port").value.trim(),
      token: $("s-token").value.trim(),
      active: $("s-active").checked,
      ssh_enabled: $("s-ssh-enable").checked,
      ssh_key_name: $("s-ssh-key-name").value.trim(),
      ssh_port: parseInt($("s-ssh-port").value || 22, 10),
      ssh_pub_key: $("s-ssh-pub").value.trim(),
      ssh_priv_key: $("s-ssh-priv").value.trim(),
      ssh_passphrase: $("s-ssh-pass").value
    };
    if (idx != null && s.id) body.expect = s.id;     // the server refuses if another server now sits at this position
    const label = okBtn.textContent;
    okBtn.disabled = true; okBtn.textContent = "Saving...";
    let r;
    try {
      r = idx != null ? await api(`/api/whm_servers/${idx}`, body, "PUT") : await api("/api/whm_servers", body, "POST");
    } finally { okBtn.disabled = false; okBtn.textContent = label; }
    if (r.stale) { closeModal(); await loadConfig(); toast("List changed", r.error, "warn"); return; }
    if (!r.ok) { toast("Validation error", r.error, "err"); return; }
    closeModal(); await loadConfig(); toast("Saved", "WHM server saved.", "ok");
  };
}

async function dmInspect() {
  const dom = $("dm-domain").value.trim();
  if (!dom) { toast("Empty domain", "Enter a domain to inspect.", "warn"); return; }
  $("dm-status").textContent = "Searching across all Cloudflare accounts...";
  const r = await api("/api/dns/inspect", { domain: dom });
  if (!r.ok) { $("dm-status").textContent = "Not found."; toast("Not found", r.error, "err"); return; }
  state.dm = { account_name: r.account_name, zone_id: r.zone_id, selRec: null, selCert: null };
  $("dm-info").hidden = false;
  $("dm-title").textContent = r.domain;
  const st = String(r.status).toUpperCase();
  $("dm-badge").textContent = st; $("dm-badge").className = "badge pill " + st;
  $("dm-account").textContent = r.account_name;
  $("dm-zone").textContent = r.zone_id;
  $("dm-ns").textContent = (r.name_servers || []).join(", ") || "None";
  $("dm-other").textContent = r.other_accounts;
  $("dm-status").textContent = `Found on [${r.account_name}].`;
  ["dm-add-rec", "dm-refresh", "dm-delete-zone"].forEach(a => setActBtn(a, false));
  await dmRefresh();
}
async function dmRefresh() {
  if (!state.dm) return;

  $("dm-dns-table").querySelector("tbody").innerHTML = `<tr class="empty-row loading"><td colspan="6"><span class="spinner"></span> Loading DNS records…</td></tr>`;
  $("dm-cert-table").querySelector("tbody").innerHTML = `<tr class="empty-row loading"><td colspan="3"><span class="spinner"></span> Loading certificates…</td></tr>`;
  ["dm-edit-rec", "dm-del-rec", "dm-revoke-cert"].forEach(a => setActBtn(a, true));
  const r = await api("/api/dns/records", { account_name: state.dm.account_name, zone_id: state.dm.zone_id });
  if (!state.dm) return;
  state.dm.records = r.records || []; state.dm.certs = r.certs || [];
  state.dm.selRec = null; state.dm.selCert = null;
  renderDmRecords(); renderDmCerts();
}
function renderDmRecords() {
  const tb = $("dm-dns-table").querySelector("tbody");
  const recs = state.dm.records;
  tb.innerHTML = recs.length ? recs.map(r => `<tr data-id="${esc(r.id)}">
    <td>${esc(r.type)}</td><td title="${esc(r.name)}">${esc(r.name)}</td><td title="${esc(r.content)}">${esc(r.content)}</td>
    <td>${r.proxied ? "Yes" : "No"}</td><td>${esc(r.ttl)}</td><td>${esc(r.priority)}</td></tr>`).join("") : emptyRow(6, "No DNS records.");
  tb.querySelectorAll("tr[data-id]").forEach(tr => tr.onclick = () => {
    tb.querySelectorAll("tr").forEach(x => x.classList.remove("selected")); tr.classList.add("selected");
    state.dm.selRec = tr.dataset.id;
  });
  setActBtn("dm-edit-rec", !recs.length); setActBtn("dm-del-rec", !recs.length);
}
function renderDmCerts() {
  const tb = $("dm-cert-table").querySelector("tbody");
  const certs = state.dm.certs;
  tb.innerHTML = certs.length ? certs.map(c => `<tr data-id="${esc(c.id)}">
    <td title="${esc((c.hostnames || []).join(', '))}">${esc((c.hostnames || []).join(", "))}</td>
    <td>${esc((c.expires_on || "").slice(0, 10))}</td><td>${pill((c.status || "Active").toUpperCase())}</td></tr>`).join("") : emptyRow(3, "No Origin CA certificates.");
  tb.querySelectorAll("tr[data-id]").forEach(tr => tr.onclick = () => {
    tb.querySelectorAll("tr").forEach(x => x.classList.remove("selected")); tr.classList.add("selected");
    state.dm.selCert = tr.dataset.id;
  });
  setActBtn("dm-revoke-cert", !certs.length);
}
function setActBtn(act, disabled) { const b = document.querySelector(`[data-act="${act}"]`); if (b) b.disabled = disabled; }

function dmRecordModal(edit) {
  let rec = { type: "A", name: "@", content: "", proxied: true, priority: "1" };
  if (edit) {
    if (!state.dm.selRec) { toast("Select record", "Select a DNS record first.", "warn"); return; }
    rec = state.dm.records.find(r => r.id === state.dm.selRec);
    if (!rec) return;
  }
  const typeField = edit
    ? `<div class="field"><label>Record Type</label><input class="input" value="${esc(rec.type)}" disabled></div>`
    : `<div class="field"><label>Record Type</label><select id="d-type" class="select">${["A", "CNAME", "MX", "TXT", "AAAA"].map(t => `<option ${t === rec.type ? "selected" : ""}>${t}</option>`).join("")}</select></div>`;
  openModal(`
    <div class="modal-h"><h2>${edit ? "Edit" : "Add"} DNS Record</h2><p>${esc($("dm-title").textContent)}</p></div>
    <div class="modal-b">
      ${typeField}
      <div class="field"><label>Name (@ for root)</label><input id="d-name" class="input" value="${esc(rec.name)}"></div>
      <div class="field"><label>Target / Content</label><input id="d-content" class="input" value="${esc(rec.content)}"></div>
      <label class="check"><input type="checkbox" id="d-proxy" ${rec.proxied ? "checked" : ""}><span>Proxy through Cloudflare (CDN / WAF)</span></label>
      <div class="field"><label>Priority (MX only)</label><input id="d-prio" class="input" value="${esc(rec.priority === '-' ? '1' : rec.priority)}"></div>
    </div>
    <div class="modal-f"><button class="btn" data-x="cancel">Cancel</button><button class="btn btn-blue" data-x="ok">${edit ? "Save Changes" : "Create Record"}</button></div>`);
  $("modal-box").querySelector('[data-x="cancel"]').onclick = closeModal;
  $("modal-box").querySelector('[data-x="ok"]').onclick = async () => {
    const rtype = edit ? rec.type : $("d-type").value;
    const rname = $("d-name").value.trim(), rcontent = $("d-content").value.trim();
    if (!rname || !rcontent) { toast("Validation", "Record Name and Content are required.", "err"); return; }
    const proxied = ["A", "AAAA", "CNAME"].includes(rtype) ? $("d-proxy").checked : false;
    const body = { account_name: state.dm.account_name, zone_id: state.dm.zone_id,
      record: { type: rtype, name: rname, content: rcontent, proxied, priority: $("d-prio").value.trim() || "1", ttl: 1 } };
    let r;
    if (edit) { body.record_id = state.dm.selRec; r = await api("/api/dns/record/update", body); }
    else r = await api("/api/dns/record/create", body);
    if (!r.ok) { toast("Failed", r.error, "err"); return; }
    closeModal(); toast(edit ? "Updated" : "Created", "DNS record saved.", "ok"); dmRefresh();
  };
}

function downloadCsv(name, headers, rows) {
  const esc2 = v => `"${String(v == null ? "" : v).replace(/"/g, '""')}"`;
  const csv = [headers.join(",")].concat(rows.map(r => headers.map(h => esc2(r[h])).join(","))).join("\r\n");
  const blob = new Blob([csv], { type: "text/csv" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a"); a.href = url; a.download = name; a.click();
  URL.revokeObjectURL(url);
}
function exportTool(tool) {
  const res = state.results[tool] || [];
  const rows = state.rows[tool] || [];
  if (!res.length && !rows.length) { toast("No data", "No results recorded in this session.", "warn"); return; }
  const ts = new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-");
  if (tool === "ssl") downloadCsv(`ssl_report_${ts}.csv`, ["domain", "status", "cpanel_user", "cf_account", "installed_hosts", "failed_stage", "error_reason"], res.map(r => ({ ...r, installed_hosts: (r.installed_hosts || []).join("; ") })));
  else if (tool === "cf_setup") downloadCsv(`cf_setup_${ts}.csv`, ["domain", "ip", "status", "ns1", "ns2", "error_reason"], res);
  else if (tool === "whm_db") downloadCsv(`whm_db_credentials_${ts}.csv`, ["domain", "cpanel_user", "cpanel_pass", "cpanel_email", "db_name", "db_user", "db_pass", "status", "error_reason"], res);
  else if (tool === "site_builder") downloadCsv(`site_builder_${ts}.csv`, ["domain", "status", "url", "login_url", "site_user", "site_pass", "server", "cpanel_user", "cpanel_pass", "db_name", "db_user", "db_pass", "cf", "cf_account", "ns1", "ns2", "security", "step", "error_reason"], rows);
  else if (tool === "migrator") downloadCsv(`ip_migration_${ts}.csv`, ["domain", "record", "old_ip", "new_ip", "cf_account", "status"], rows);
  else if (tool === "purge") downloadCsv(`purge_report_${ts}.csv`, ["domain", "zone_id", "cf_account", "status", "message"], res);
  else if (tool === "wp") downloadCsv(`wp_users_${ts}.csv`,
    ["domain", "server", "id", "login", "display", "email", "roles", "status"],
    (state.wpUsers || []).map(u => ({ ...u, roles: (u.roles || []).join("; ") })));
  else if (tool === "redirect") downloadCsv(`https_redirect_${ts}.csv`,
    ["domain", "server", "user", "state", "status"], (state.redirectSites || []));
  else if (tool === "suspend") downloadCsv(`account_suspension_${ts}.csv`,
    ["domain", "server", "user", "state", "status"], (state.suspendAccounts || []));
  else if (tool === "transfer") downloadCsv(`transfer_report_${ts}.csv`,
    ["domain", "user", "source_ip", "dest_ip", "mode", "status", "details"], (state.rows.transfer || []));
  else if (tool === "wp_migrate") downloadCsv(`wp_migration_${ts}.csv`,
    ["num", "domain", "new_user", "step", "status", "detail", "seconds"], (state.rows.wp_migrate || []));
  else if (tool === "wp_rebuild") downloadCsv(`wp_rebuild_${ts}.csv`,
    ["num", "domain", "user", "step", "status", "detail", "seconds"], (state.rows.wp_rebuild || []));
  toast("Exported", "CSV downloaded.", "ok");
}
document.querySelectorAll("[data-export]").forEach(b => b.addEventListener("click", () => exportTool(b.dataset.export)));

const TOOL_META = {
  ssl: "Bulk SSL Manager", cf_setup: "Cloudflare Domain Setup", whm_db: "WHM Database Creator",
  site_builder: "WP Site Builder",
  migrator: "Cloudflare IP Replacer", purge: "Cloudflare Cache Purger", wp: "WordPress Manage",
  redirect: "HTTPS Redirect Manager", suspend: "Account Suspend / Unsuspend", transfer: "WHM Transfer Tool",
  wp_migrate: "WordPress Migration & Cleanup", wp_rebuild: "WP Rebuild & Clean"
};
function sumChip(k, v, cls) { return `<div class="sum-chip ${cls || ""}"><span class="k">${esc(k)}</span><span class="v">${esc(v)}</span></div>`; }
function sumItem(cls, headHtml, lines) {
  return `<div class="sum-item ${cls || ""}"><div class="si-head">${headHtml}</div>${lines.map(l => `<div class="si-line${l.mono ? " mono" : ""}">${l.html}</div>`).join("")}</div>`;
}
function sumSection(cls, title, itemsHtml) { return `<div><div class="sum-sec-title ${cls || ""}">${esc(title)}</div>${itemsHtml}</div>`; }

function buildSummaryItems(tool) {
  const res = (state.results[tool] && state.results[tool].length) ? state.results[tool] : (state.rows[tool] || []);
  const items = [];
  const push = (cls, html) => items.push({ cls, html });

  res.forEach((r, i) => {
    if (tool === "suspend" && (!r.status || r.status === "-")) return;      // a scanned account that nothing was done to is not a result (it used to count as failed)
    const ok = r.status === "SUCCESS";
    const isQueued = isQueuedStatus(r.status);

    if (tool === "ssl") {
      if (ok) {
        push("success", sumItem("ok", `${i + 1}. ${esc(r.domain)} ${pill("SUCCESS")}`, [
          { html: `<b>cPanel User:</b> ${esc(r.cpanel_user || r.user || "-")} &nbsp;·&nbsp; <b>CF Account:</b> ${esc(r.cf_account || "-")}` },
          { html: `<b>Installed Hosts:</b> ${esc((r.installed_hosts || []).join(", ") || "-")}` }]));
      } else if (isQueued) {
        push("queued", sumItem("warn", `${i + 1}. ${esc(r.domain)} ${pill(r.status)}`, [
          { html: `<b>Status:</b> ${esc(r.status)} &nbsp;·&nbsp; <b>Detail:</b> ${esc(r.detail || "Waiting in queue...")}` }]));
      } else {
        push("fail", sumItem("danger", `${i + 1}. ${esc(r.domain)} ${pill("FAILED")}`, [
          { html: `<b>Failed Stage:</b> ${esc(r.failed_stage || "Unknown")}` },
          { html: `<b>Reason:</b> ${esc(r.error_reason || r.diag || "-")}` },
          { html: `<b>Suggested Fix:</b> ${esc(r.suggestion || "-")}` }]));
      }
    }
    else if (tool === "cf_setup") {
      if (ok) {
        push("success", sumItem("ok", `${i + 1}. ${esc(r.domain)} <span class="muted">(IP: ${esc(r.ip)})</span> ${pill(r.status)}`, [
          { html: `<b>Zone ID:</b> ${esc(r.zone_id || "-")}`, mono: true },
          { html: `<b>Nameservers:</b> ${esc(r.ns1 || "")} , ${esc(r.ns2 || "")}` }]));
      } else if (isQueued) {
        push("queued", sumItem("warn", `${i + 1}. ${esc(r.domain)} <span class="muted">(IP: ${esc(r.ip || "-")})</span> ${pill(r.status)}`, [
          { html: `<b>Status:</b> ${esc(r.status)} &nbsp;·&nbsp; <b>Detail:</b> In Queue` }]));
      } else {
        push("fail", sumItem("danger", `${i + 1}. ${esc(r.domain)} <span class="muted">(IP: ${esc(r.ip)})</span> ${pill(r.status)}`, [
          { html: `<b>Reason:</b> ${esc(r.error_reason || "-")}` }]));
      }
    }
    else if (tool === "whm_db") {
      if (ok) {
        push("success", sumItem("ok", `${i + 1}. ${esc(r.domain)} ${pill(r.status)}`, [
          { html: `<b>cPanel:</b> ${esc(r.cpanel_user || r.user)} / ${esc(r.cpanel_pass || r.cpass)}`, mono: true },
          { html: `<b>MySQL DB:</b> ${esc(r.db_name || r.dbname)} &nbsp; <b>User:</b> ${esc(r.db_user || r.user)} &nbsp; <b>Pass:</b> ${esc(r.db_pass || r.dbpass)}`, mono: true }]));
      } else if (isQueued) {
        push("queued", sumItem("warn", `${i + 1}. ${esc(r.domain)} ${pill(r.status)}`, [
          { html: `<b>Status:</b> ${esc(r.status)} &nbsp;·&nbsp; <b>Detail:</b> In Queue` }]));
      } else {
        push("fail", sumItem("warn", `${i + 1}. ${esc(r.domain)} ${pill(r.status)}`, [
          { html: `<b>Reason:</b> ${esc(r.error_reason || "-")}` }]));
      }
    }
    else if (tool === "site_builder") {
      if (isQueued) {
        push("queued", sumItem("warn", `${i + 1}. ${esc(r.domain)} ${pill(r.status)}`, [
          { html: `<b>Step:</b> ${esc(r.step || "-")}` }]));
      } else {
        push(ok ? "success" : "fail", sbReadyCard(r));
      }
    }
    else if (tool === "migrator") {
      if (ok) {
        const recs = r.records || [];
        const lines = [{ html: `<b>CF Account:</b> ${esc(r.cf_account || "-")}` }];
        if (recs.length) recs.forEach(rec => lines.push({ html: `&nbsp;&nbsp;• ${esc(rec.record)}: ${esc(rec.old_ip)} → ${esc(rec.new_ip)} (${esc(rec.status)})`, mono: true }));
        else lines.push({ html: `<b>Note:</b> ${esc(r.reason || "No records")}` });
        push("success", sumItem("ok", `${i + 1}. ${esc(r.domain)} ${pill(r.status)}`, lines));
      } else if (isQueued) {
        push("queued", sumItem("warn", `${i + 1}. ${esc(r.domain)} ${pill(r.status)}`, [
          { html: `<b>Status:</b> ${esc(r.status)} &nbsp;·&nbsp; <b>Detail:</b> In Queue` }]));
      } else {
        const cls = r.status === "FAILED" ? "danger" : "warn";
        const recs = r.records || [];
        const lines = [{ html: `<b>CF Account:</b> ${esc(r.cf_account || "-")}` }];
        if (recs.length) recs.forEach(rec => lines.push({ html: `&nbsp;&nbsp;• ${esc(rec.record)}: ${esc(rec.old_ip)} → ${esc(rec.new_ip)} (${esc(rec.status)})`, mono: true }));
        else lines.push({ html: `<b>Note:</b> ${esc(r.reason || "-")}` });
        push("fail", sumItem(cls, `${i + 1}. ${esc(r.domain)} ${pill(r.status)}`, lines));
      }
    }
    else if (tool === "purge") {
      if (ok) {
        push("success", sumItem("ok", `${i + 1}. ${esc(r.domain)} ${pill(r.status)}`, [
          { html: `<b>Zone ID:</b> ${esc(r.zone_id || "-")} &nbsp;·&nbsp; <b>CF Account:</b> ${esc(r.cf_account || "-")}` },
          { html: `<b>Result:</b> ${esc(r.message || "-")}` }]));
      } else if (isQueued) {
        push("queued", sumItem("warn", `${i + 1}. ${esc(r.domain)} ${pill(r.status)}`, [
          { html: `<b>Status:</b> ${esc(r.status)} &nbsp;·&nbsp; <b>Detail:</b> In Queue` }]));
      } else {
        push("fail", sumItem("danger", `${i + 1}. ${esc(r.domain)} ${pill(r.status)}`, [
          { html: `<b>Zone ID:</b> ${esc(r.zone_id || "-")} &nbsp;·&nbsp; <b>CF Account:</b> ${esc(r.cf_account || "-")}` },
          { html: `<b>Result:</b> ${esc(r.message || "-")}` }]));
      }
    }
    else if (tool === "wp") {
      if (ok) push("success", sumItem("ok", `${i + 1}. ${esc(r.domain)} <span class="muted">(ID ${esc(r.id)})</span> ${pill(r.status)}`, [{ html: `<b>Detail:</b> ${esc(r.detail || "-")}` }]));
      else if (isQueued) push("queued", sumItem("warn", `${i + 1}. ${esc(r.domain)} ${pill(r.status)}`, [{ html: `<b>Detail:</b> ${esc(r.detail || "In Queue")}` }]));
      else push("fail", sumItem(r.status === "SKIPPED" ? "warn" : "danger", `${i + 1}. ${esc(r.domain)} <span class="muted">(ID ${esc(r.id)})</span> ${pill(r.status)}`, [{ html: `<b>Detail:</b> ${esc(r.detail || "-")}` }]));
    }
    else if (tool === "redirect") {
      if (ok) push("success", sumItem("ok", `${i + 1}. ${esc(r.domain)} ${pill(r.status)}`, [
        { html: `<b>cPanel User:</b> ${esc(r.user || "-")} &nbsp;·&nbsp; <b>Redirect:</b> ${esc(r.state || "-")}` },
        { html: `<b>Detail:</b> ${esc(r.detail || "-")}` }]));
      else if (isQueued) push("queued", sumItem("warn", `${i + 1}. ${esc(r.domain)} ${pill(r.status)}`, [{ html: `<b>Detail:</b> ${esc(r.detail || "In Queue")}` }]));
      else push("fail", sumItem("danger", `${i + 1}. ${esc(r.domain)} ${pill(r.status)}`, [
        { html: `<b>cPanel User:</b> ${esc(r.user || "-")} &nbsp;·&nbsp; <b>Redirect:</b> ${esc(r.state || "-")}` },
        { html: `<b>Detail:</b> ${esc(r.detail || "-")}` }]));
    }
    else if (tool === "suspend") {
      if (ok) push("success", sumItem("ok", `${i + 1}. ${esc(r.domain)} ${pill(r.status)}`, [
        { html: `<b>cPanel User:</b> ${esc(r.user || "-")} &nbsp;·&nbsp; <b>State:</b> ${esc(r.state || "-")}` },
        { html: `<b>Detail:</b> ${esc(r.detail || "-")}` }]));
      else if (isQueued) push("queued", sumItem("warn", `${i + 1}. ${esc(r.domain)} ${pill(r.status)}`, [{ html: `<b>Detail:</b> ${esc(r.detail || "In Queue")}` }]));
      else push("fail", sumItem("danger", `${i + 1}. ${esc(r.domain)} ${pill(r.status)}`, [
        { html: `<b>cPanel User:</b> ${esc(r.user || "-")} &nbsp;·&nbsp; <b>State:</b> ${esc(r.state || "-")}` },
        { html: `<b>Detail:</b> ${esc(r.detail || "-")}` }]));
    }
    else if (tool === "wp_migrate") {
      const head = `${i + 1}. ${esc(r.domain || "")} ${pill(r.status)}`;
      const lines = [
        { html: `<b>Step:</b> ${esc(r.step || "-")}${r.seconds != null ? " &nbsp;·&nbsp; <b>Took:</b> " + esc(r.seconds) + "s" : ""}` },
        { html: `<b>New account:</b> ${esc(r.new_user || "-")}` },
        { html: `<b>Detail:</b> ${esc(r.detail || "-")}` }];
      if (r.hint) lines.push({ html: `<b>How to fix:</b> ${esc(r.hint)}` });
      if (ok) push("success", sumItem("ok", head, lines));
      else if (r.status === "RUNNING") push("queued", sumItem("warn", head, lines));
      else push("fail", sumItem("danger", head, lines));
    }
    else if (tool === "wp_rebuild") {
      const head = `${i + 1}. ${esc(r.domain || "")} ${pill(r.status)}`;
      const lines = [
        { html: `<b>Step:</b> ${esc(r.step || "-")}${r.seconds != null ? " &nbsp;·&nbsp; <b>Took:</b> " + esc(r.seconds) + "s" : ""}` },
        { html: `<b>cPanel account:</b> ${esc(r.user || "-")}` },
        { html: `<b>Detail:</b> ${esc(r.detail || "-")}` }];
      if (r.hint) lines.push({ html: `<b>How to fix:</b> ${esc(r.hint)}` });
      if (ok) push("success", sumItem("ok", head, lines));
      else if (r.status === "RUNNING") push("queued", sumItem("warn", head, lines));
      else if (r.status === "RESTORED") push("fail", sumItem("warn", head, lines));
      else push("fail", sumItem("danger", head, lines));
    }
    else if (tool === "transfer") {
      const srcDisk = esc(r.src_disk || "-");
      const destDisk = esc(r.dest_disk || "-");
      const verifiedBadge = `<span class="pill SUCCESS" style="font-size:10px;padding:2px 8px;">Verified Active</span>`;
      if (ok) {
        push("success", sumItem("ok", `${i + 1}. ${esc(r.domain || r.user)} ${pill(r.status)}`, [
          { html: `<b>Account / User:</b> ${esc(r.user)} &nbsp;·&nbsp; <b>Mode:</b> ${esc(r.mode)}` },
          { html: `<b>Source Server:</b> ${esc(r.source_ip)} &nbsp;(Total Size: <b>${srcDisk}</b>)` },
          { html: `<b>Destination Server:</b> ${esc(r.dest_ip)} &nbsp;(Restored Size: <b>${destDisk}</b> &nbsp;·&nbsp; ${verifiedBadge})` },
          { html: `<b>Verification:</b> All files, databases, mail accounts, and SSL certificates confirmed on destination server.` },
          { html: `<b>Details:</b> ${esc(r.details || "-")}` }]));
      } else if (isQueued) {
        push("queued", sumItem("warn", `${i + 1}. ${esc(r.domain || r.user)} ${pill(r.status)}`, [
          { html: `<b>Account / User:</b> ${esc(r.user)} &nbsp;·&nbsp; <b>Source:</b> ${esc(r.source_ip)} &nbsp;·&nbsp; <b>Destination:</b> ${esc(r.dest_ip)} &nbsp;·&nbsp; <b>Mode:</b> ${esc(r.mode)}` },
          { html: `<b>Source Size:</b> <b>${srcDisk}</b> &nbsp;·&nbsp; <b>Status:</b> In Queue / Processing...` }]));
      } else {
        push("fail", sumItem("danger", `${i + 1}. ${esc(r.domain || r.user)} ${pill(r.status)}`, [
          { html: `<b>Account / User:</b> ${esc(r.user)} &nbsp;·&nbsp; <b>Source:</b> ${esc(r.source_ip)} &nbsp;·&nbsp; <b>Destination:</b> ${esc(r.dest_ip)} &nbsp;·&nbsp; <b>Mode:</b> ${esc(r.mode)}` },
          { html: `<b>Details:</b> ${esc(r.details || "-")}` }]));
      }
    }
  });
  return items;
}

function showSummary(tool) {
  const items = buildSummaryItems(tool);
  if (!items.length) {
    openModal(`
      <div class="sum-h"><h2>${esc(TOOL_META[tool])} — Execution Summary</h2></div>
      <div class="sum-body"><div class="sum-empty">No ${esc(TOOL_META[tool])} run has been recorded in this session yet. Run the tool to see a full summary here.</div></div>
      <div class="modal-f"><button class="btn" data-x="close">Close</button></div>`);
    $("modal-box").classList.add("lg");
    $("modal-box").querySelector('[data-x="close"]').onclick = closeModal;
    return;
  }
  const total = items.length;
  const succ = items.filter(x => x.cls === "success").length;
  const queued = items.filter(x => x.cls === "queued").length;
  const fail = items.filter(x => x.cls === "fail").length;

  openModal(`
    <div class="sum-h"><h2>${esc(TOOL_META[tool])} — Execution Summary</h2><div class="gen">Generated: ${esc(new Date().toLocaleString())}</div></div>
    <div class="sum-chips" id="sumChips">
      <div class="sum-chip clickable accent" data-filter="all"><span class="k">Total</span><span class="v">${total}</span></div>
      <div class="sum-chip clickable warn" data-filter="queued"><span class="k">In Queue</span><span class="v">${queued}</span></div>
      <div class="sum-chip clickable ok" data-filter="success"><span class="k">Success</span><span class="v">${succ}</span></div>
      <div class="sum-chip clickable danger" data-filter="fail"><span class="k">Failed</span><span class="v">${fail}</span></div>
    </div>
    <div class="sum-hint">Click Total / In Queue / Success / Failed to filter.</div>
    <div class="sum-body" id="sumBody"></div>
    <div class="modal-f"><button class="btn" data-x="close">Close</button><button class="btn btn-blue" data-x="export">Export CSV</button></div>`);
  $("modal-box").classList.add("lg");

  const body = $("sumBody");
  function applyFilter(f) {
    const list = f === "all" ? items : items.filter(x => x.cls === f);
    const label = f === "success" ? "successful" : (f === "queued" ? "queued / in-progress" : (f === "fail" ? "failed" : ""));
    body.innerHTML = list.length ? list.map(x => x.html).join("")
      : `<div class="sum-empty">No ${label} items.</div>`;
    document.querySelectorAll("#sumChips .sum-chip").forEach(c => c.classList.toggle("active", c.dataset.filter === f));
  }
  document.querySelectorAll("#sumChips .sum-chip").forEach(c => c.onclick = () => applyFilter(c.dataset.filter));
  applyFilter("all");

  $("modal-box").querySelector('[data-x="close"]').onclick = closeModal;
  const ex = $("modal-box").querySelector('[data-x="export"]');
  if (ex) ex.onclick = () => exportTool(tool);
}
document.querySelectorAll("[data-summary]").forEach(b => b.addEventListener("click", () => showSummary(b.dataset.summary)));

/* ---- the last run's summary stays until it is cleared ---------------------
   One record per tool, so a tool only ever shows its own summary. It survives
   a reload and is replaced only by the next run of the same tool, or by the
   Clear button next to View Summary. */
const SUMMARY_STORE = "ssp.summary:" + PAGE_USER + ":";
function summaryUi() {
  return {
    ssl: uiSsl, cf_setup: uiCf, whm_db: uiDb, site_builder: uiSb, migrator: uiMig,
    purge: uiPur, transfer: uiXfer, wp_migrate: uiWpm,
    // defined by wp_rebuild.js, which loads after this file
    ...(typeof uiWpr !== "undefined" ? { wp_rebuild: uiWpr } : {}),
    wp: { status: "wp-status", bar: "wp-bar" },
    redirect: { status: "rd-status", bar: "rd-bar" },
    suspend: { status: "sus-status", bar: "sus-bar" },
  };
}
function toolIsVisible(tool) {
  const v = $("view-" + tool);
  return !!(v && v.classList.contains("active"));
}
// WHM Database Creator and WP Site Builder rows carry generated cPanel and
// database passwords; those must never be written into browser storage
const SUMMARY_SECRET = /pass|secret|token/i;
function summarySafe(list) {
  return (list || []).slice(0, 500).map(r => {
    if (!r || typeof r !== "object") return r;
    const o = {};
    Object.keys(r).forEach(k => { o[k] = SUMMARY_SECRET.test(k) ? "(not kept - use Export CSV)" : r[k]; });
    return o;
  });
}
function saveSummary(tool, text) {
  try {
    const ui = summaryUi()[tool], bar = ui && ui.bar && $(ui.bar);
    localStorage.setItem(SUMMARY_STORE + tool, JSON.stringify({
      text: text || "", at: Date.now(),
      status: bar && bar.dataset.workStatus || "unknown",
      rows: summarySafe(state.rows[tool]),
      results: summarySafe(state.results[tool]),
    }));
  } catch (e) { /* storage full or blocked: the summary just will not survive a reload */ }
}
function wipeSummaries() {
  try {
    Object.keys(localStorage).filter(k => k.startsWith(SUMMARY_STORE) || k.startsWith(JOB_STORE)).forEach(k => localStorage.removeItem(k));
  } catch (e) { /* nothing stored */ }
}
function restoreSummary(tool) {
  const ui = summaryUi()[tool];
  if (!ui || state.jobs[tool]) return;               // a live run owns the screen
  let s = null;
  try { s = JSON.parse(localStorage.getItem(SUMMARY_STORE + tool) || "null"); } catch (e) { s = null; }
  if (!s) return;
  state.rows[tool] = s.rows || [];
  state.results[tool] = s.results || [];
  if (typeof ui.render === "function") ui.render(state.rows[tool]);
  if (ui.status && $(ui.status) && s.text) $(ui.status).textContent = s.text;
  renderWorkProgress(ui.bar, ui.pct, ui.status, { current: s.text }, s.status || "unknown");
}
function clearSummary(tool) {
  try { localStorage.removeItem(SUMMARY_STORE + tool); } catch (e) { /* nothing stored */ }
  if (!state.jobs[tool]) forgetJob(tool);              // a run still going stays joined
  state.rows[tool] = [];
  state.results[tool] = [];
  const lists = { wp: ["wpUsers", renderWpUsers, "wp-results-title", "WordPress Users"], redirect: ["redirectSites", renderRdSites, "rd-results-title", "Sites"],
    suspend: ["suspendAccounts", renderSusAccounts, "sus-results-title", "Accounts"] };
  if (lists[tool] && !(tool === "wp" ? wpBusy : tool === "redirect" ? rdBusy : susBusy)) {
    const [k, render, title, label] = lists[tool];
    state[k] = []; render(); if ($(title)) $(title).textContent = label;
    ({ wp: ["wp-filter", "wp-action"], redirect: ["rd-controls"], suspend: ["sus-controls"] }[tool]).forEach(id => { if ($(id)) $(id).hidden = true; });
  }
  const ui = summaryUi()[tool];
  if (!ui) return;
  if (typeof ui.render === "function") ui.render([]);
  if (ui.status && $(ui.status)) $(ui.status).textContent = "Ready.";
  if (ui.bar && $(ui.bar)) { $(ui.bar).parentElement.classList.remove("busy"); $(ui.bar).style.width = "0%"; }
  if (ui.pct && $(ui.pct)) $(ui.pct).textContent = "";
}
// a Clear button beside every View Summary (the two tools that already have a
// Clear Results button clear the summary through it)
document.querySelectorAll("[data-summary]").forEach(b => {
  const row = b.parentElement;
  if (!row || row.querySelector("[data-clear-summary]") || row.querySelector("[data-clear-results]")) return;
  const c = document.createElement("button");
  c.className = "btn btn-sm";
  c.dataset.clearSummary = b.dataset.summary;
  c.textContent = "Clear Summary";
  row.appendChild(c);
});
document.addEventListener("click", (e) => {
  const c = e.target.closest("[data-clear-summary]");
  if (!c) return;
  clearSummary(c.dataset.clearSummary);
  toast("Cleared", "Summary cleared.", "ok");
});
// a tool this user cannot open has no table to draw into; one bad restore must
// never stop the rest of the page from loading
Object.keys(summaryUi()).forEach(t => { try { restoreSummary(t); } catch (e) { /* skip this tool */ } });

/* After every script is in (WP Rebuild's lives in its own file): join each tool's run that was going on. */
const REJOIN_START = { ssl: '[data-act="ssl-start"]', cf_setup: '[data-act="cf-start"]', whm_db: '[data-act="db-start"]', site_builder: '[data-act="sb-start"]',
  migrator: '[data-act="mig-start"]', purge: '[data-act="pur-start"]', transfer: '[data-act="xfer-start"]', wp_migrate: '[data-act="wpm-start"]', wp_rebuild: '[data-wpr="start"]' };
async function rejoinJobs() {
  const uis = summaryUi();
  // the server's list of this account's runs still going: it works after the browser storage was wiped, in a
  // private window or in another tab, and it carries the form each run started with
  const r = await apiPoll("/api/my/running_jobs");
  const live = (r && r.ok && r.jobs) || {};
  const recFor = (tool, fromLive) => {
    let rec = rememberedJob(tool);
    const lv = live[tool];
    if (lv && (!rec || rec.id !== lv.id)) { rec = fromLive(lv); rememberJob(tool, rec); }
    if (lv && lv.form) { try { restoreRunForm(tool, lv.form); } catch (e) { /* the run is joined all the same */ } }
    return rec;
  };
  Object.keys(REJOIN_START).forEach(tool => {
    try {
      const ui = uis[tool];
      if (!ui) return;
      const rec = recFor(tool, lv => ({ id: lv.id }));
      if (!rec) return;
      ui.startBtn = document.querySelector(REJOIN_START[tool]); ui.stopBtn = document.querySelector(`[data-stop="${tool}"]`);
      if (!ui.startBtn || !$(ui.bar)) { forgetJob(tool); return; }        // this account cannot open that tool
      state.jobs[tool] = rec.id; state.rows[tool] = []; state.results[tool] = [];
      ui.startBtn.disabled = true; if (ui.stopBtn) ui.stopBtn.disabled = false;
      if ($(ui.console)) $(ui.console).innerHTML = "";                     // the whole log comes again from its first line
      $(ui.status).textContent = "Joining the run that was going on before the reload...";
      pollJob(tool, rec.id, ui, 0, 0, { rejoin: true });
    } catch (e) { /* one tool must not stop the others */ }
  });
  const own = { wp: [pollWp, wpSetBusy, "wpUsers", renderWpUsers, "wp-console"], redirect: [pollRd, rdSetBusy, "redirectSites", renderRdSites, "rd-console"],
    suspend: [pollSus, susSetBusy, "suspendAccounts", renderSusAccounts, "sus-console"] };
  Object.keys(own).forEach(tool => {
    try {
      const [poll, busy, list, render, con] = own[tool];
      if (!$(con)) return;
      const rec = recFor(tool, lv => ({ id: lv.id, kind: lv.kind, opts: {} }));
      if (!rec) return;
      if (rec.kind === "apply" && Array.isArray(rec.list)) {        // the list the change worked on, with its controls
        state[list] = rec.list;
        const n = rec.list.length;
        if (tool === "wp") {
          $("wp-filter").hidden = !n; $("wp-action").hidden = !n; populateWpRoles();
          $("wp-results-title").textContent = `WordPress Users (${n}) · ${new Set(rec.list.map(u => (u.server_id || "") + "|" + u.cpanel_user)).size} account(s)`;
        } else if (tool === "redirect") { $("rd-controls").hidden = !n; $("rd-results-title").textContent = `Sites (${n})`; }
        else { $("sus-controls").hidden = !n; $("sus-results-title").textContent = `Accounts (${n})`; }
        render();
      }
      $(con).innerHTML = "";
      busy(true, "Joining the run that was going on before the reload...");
      poll(rec.id, rec.kind, 0, Object.assign({}, rec.opts || {}, { rejoin: true }));
    } catch (e) { /* skip this tool */ }
  });
}
window.addEventListener("load", rejoinJobs);

document.addEventListener("click", async (e) => {
  const t = e.target.closest("[data-act]"); if (!t) return;
  const act = t.dataset.act; const i = t.dataset.i != null ? parseInt(t.dataset.i, 10) : null;

  switch (act) {

    case "ssl-fetch-whm": {
      $("ssl-status").textContent = "Connecting to WHM server...";
      const r = await api("/api/ssl/fetch_whm_domains", {});
      if (!r.ok) { toast("WHM error", r.error, "err"); $("ssl-status").textContent = "WHM fetch failed."; break; }
      state.whmDomains.ssl = r.items || (r.domains || []).map(d => ({ domain: d, suspended: false }));
      populateWhmDomains("ssl");
      const susp = state.whmDomains.ssl.filter(x => x.suspended).length;
      $("ssl-status").textContent = `Loaded ${state.whmDomains.ssl.length} account(s) from WHM (${susp} suspended).`;
      toast("Domains fetched", `Loaded ${state.whmDomains.ssl.length} domain(s) from ${r.host}. Use the filter for All / Active / Suspended.`, "ok"); break;
    }
    case "ssl-start":
      uiSsl.startBtn = t; uiSsl.stopBtn = document.querySelector('[data-stop="ssl"]');
      startJob("ssl", "/api/ssl/start", { domains: $("ssl-domains").value, delete_old_cf_certs: $("ssl-delcf").checked, clean_cpanel: $("ssl-cleancp").checked }, uiSsl);
      break;

    case "dns-tpl-add": dnsTemplateAddModal(); break;
    case "dns-tpl-del": dnsTemplateDelete(); break;
    case "dns-tpl-reset": resetDnsTemplate(); toast("Reset", "DNS template reset to defaults.", "ok"); break;
    case "cf-fetch-zones": {
      const acc = $("cf-account").value;
      t.disabled = true; t.textContent = "Fetching...";
      const r = await api("/api/cf_setup/fetch_zones", { account_name: acc });
      t.disabled = false; t.textContent = "Fetch Domains from CF";
      if (!r.ok) { toast("Fetch failed", r.error, "err"); break; }
      state.cfZones = r.zones; state.cfZoneSel.clear(); renderCfZones();
      toast("Fetched", `Loaded ${r.zones.length} zone(s).`, "ok"); break;
    }
    case "cf-load-selected": loadZonesToQueue(false); break;
    case "cf-load-all": loadZonesToQueue(true); break;
    case "cf-delete-selected": {
      const doms = Array.from(state.cfZoneSel);
      if (!doms.length) { toast("Select", "Select at least one domain to delete.", "warn"); break; }
      confirmDialog("Delete Cloudflare Zones", `Permanently delete ${doms.length} domain(s) from Cloudflare account "${$("cf-account").value}"? This cannot be undone.`, async () => {
        const r = await api("/api/cf_setup/delete_zones", { account_name: $("cf-account").value, domains: doms });
        if (!r.ok) { toast("Delete failed", r.error, "err"); return; }
        state.cfZones = state.cfZones.filter(z => !doms.includes(z.name)); state.cfZoneSel.clear(); renderCfZones();
        toast("Deletion complete", `Deleted ${r.deleted} of ${r.total} zone(s).`, "ok");
      }, true); break;
    }
    case "cf-start":
      uiCf.startBtn = t; uiCf.stopBtn = document.querySelector('[data-stop="cf_setup"]');
      startJob("cf_setup", "/api/cf_setup/start", { account_name: $("cf-account").value, default_ip: $("cf-ip").value, domains: $("cf-domains").value, dns_template: currentDnsTemplate() }, uiCf);
      break;

    case "sb-start": {
      const p = sbPayload();
      if (p.mode === "new" && !p.domains.length) { toast("Domain required", "Enter at least one domain, one per line.", "warn"); break; }
      if (p.mode === "sub" && !p.domain) { toast("Domain required", "Enter the domain name.", "warn"); break; }
      if (!p.email) { toast("Email required", "Enter the email address.", "warn"); break; }
      if (p.mode === "sub" && !p.subdomains.trim()) { toast("Subdomains required", "Enter at least one subdomain name.", "warn"); break; }
      if (!p.site_user) { toast("Site username required", "Enter the WordPress site username.", "warn"); break; }
      const go = () => {
        uiSb.startBtn = t; uiSb.stopBtn = document.querySelector('[data-stop="site_builder"]');
        $("sb-console").innerHTML = ""; $("sb-ready").innerHTML = "";
        startJob("site_builder", "/api/site_builder/start", p, uiSb);
      };
      const srv = $("sb-server").selectedOptions[0];
      const srvName = srv ? srv.textContent : "the server";
      const sec = ` · WP Toolkit ${p.mode === "sub" ? "scan & " : ""}security: ${p.secure ? "yes" : "no"}`;
      if (p.mode === "new") {
        const n = p.domains.length;
        const what = n === 1 ? p.domains[0] : `${n} domains (${p.domains.slice(0, 3).join(", ")}${n > 3 ? ", …" : ""})`;
        confirmDialog(n === 1 ? "Create the site" : `Create ${n} sites`,
          `Create a cPanel account ${n === 1 ? "" : "each "}for ${what} on ${srvName}` +
          (p.cloudflare ? ` and add ${n === 1 ? "it" : "them"} to Cloudflare (${p.cf_account})` : " (Cloudflare: no)") + sec +
          (!p.cpanel_pass || !p.site_pass ? " · blank passwords get a random one per site (see the results / CSV)" : "") + "?", go);
      } else {
        confirmDialog("Create the subdomains",
          `Add the subdomain(s) to ${p.domain} on ${srvName} · Cloudflare DNS: ${p.cloudflare ? "yes" : "no"}${sec}?`, go);
      }
      break;
    }
    case "db-start":
      uiDb.startBtn = t; uiDb.stopBtn = document.querySelector('[data-stop="whm_db"]');
      startJob("whm_db", "/api/whm_db/start", { domains: $("db-domains").value, cpass: $("db-cpass").value, email_tmpl: $("db-email").value, plan: $("db-plan").value }, uiDb);
      break;

    case "mig-fetch-whm": {
      const r = await api("/api/migrator/fetch_whm_domains", {});
      if (!r.ok) { toast("WHM error", r.error, "err"); break; }
      state.whmDomains.migrator = r.items || (r.domains || []).map(d => ({ domain: d, suspended: false }));
      populateWhmDomains("migrator");
      toast("Imported", `Loaded ${state.whmDomains.migrator.length} domain(s) from ${r.host}. Use the filter for All / Active / Suspended.`, "ok"); break;
    }
    case "mig-start":
      uiMig.startBtn = t; uiMig.stopBtn = document.querySelector('[data-stop="migrator"]');
      startJob("migrator", "/api/migrator/start", { new_ip: $("mig-ip").value, old_ip: $("mig-old-ip").value, domains: $("mig-domains").value }, uiMig);
      break;

    case "pur-fetch-zones": {
      const r = await api("/api/purge/fetch_zones", { account_name: $("pur-account").value });
      if (!r.ok) { toast("Fetch error", r.error, "err"); break; }
      $("pur-domains").value = r.domains.join("\n"); $("pur-domains").dispatchEvent(new Event("input"));
      toast("Zones loaded", `Loaded ${r.domains.length} domain(s).`, "ok"); break;
    }
    case "pur-fetch-whm": {
      const r = await api("/api/purge/fetch_whm_domains", {});
      if (!r.ok) { toast("WHM error", r.error, "err"); break; }
      state.whmDomains.purge = r.items || (r.domains || []).map(d => ({ domain: d, suspended: false }));
      populateWhmDomains("purge");
      toast("Imported", `Loaded ${state.whmDomains.purge.length} domain(s) from ${r.host}. Use the WHM filter for All / Active / Suspended.`, "ok"); break;
    }
    case "pur-start":
      uiPur.startBtn = t; uiPur.stopBtn = document.querySelector('[data-stop="purge"]');
      startJob("purge", "/api/purge/start", { domains: $("pur-domains").value, deep_clean: $("pur-deep").checked }, uiPur);
      break;


    case "wpm-fetch-sites": {
      const sid = $("wpm-src-server").value;
      if (!sid) { toast("Server required", "Pick the old (source) server first.", "warn"); break; }
      t.disabled = true;
      const pt = progressToast("Scanning the server…", "Listing every WordPress installation…");
      const r = await api("/api/wpmig/sites", { server_id: sid });
      t.disabled = false;
      if (!r.ok) { pt.settle("err", "Scan failed", r.error); break; }
      state.wpmSites = r.sites || [];
      populateWpmDomains();
      const susp = state.wpmSites.filter(x => x.suspended).length;
      pt.settle("ok", "Sites loaded",
        `${state.wpmSites.length} WordPress site(s) on ${r.server} · ${susp} suspended`);
      break;
    }
    case "wpm-toggle-conn": {
      const srcId = $("wpm-src-server").value;
      const destId = $("wpm-dest-server").value;
      if (!srcId || !destId) { toast("Servers required", "Pick the old and the new server first.", "warn"); break; }
      if (srcId === destId) { toast("Same server", "Old and new server cannot be the same.", "warn"); break; }
      const btn = $("wpm-conn-btn") || t;
      btn.disabled = true;
      if (state.wpmConnected) {
        const pt = progressToast("Disconnecting…", "Removing the temporary key from both servers…");
        const r = await api("/api/wpmig/disconnect", { src_server_id: srcId, dest_server_id: destId });
        btn.disabled = false;
        wpmSetConnUI(false, "Disconnected — nothing can move between the servers now.");
        pt.settle(r.ok ? "ok" : "err", r.ok ? "Disconnected" : "Failed",
          r.message || r.error || "Connection closed.");
      } else {
        const pt = progressToast("Connecting servers…", "Placing the one-time key on both servers…");
        const r = await api("/api/wpmig/connect", { src_server_id: srcId, dest_server_id: destId });
        btn.disabled = false;
        if (r.ok) {
          await wpmRefreshConnStatus();
          pt.settle("ok", "Connected", r.message || "Server-to-server session is live.");
          wpmShowHealth(r.health);
        } else {
          wpmSetConnUI(false, r.error || "Connection failed.");
          pt.settle("err", "Connection failed", r.error || "Could not open the link.");
        }
      }
      break;
    }
    case "wpm-health": {
      const srcId = $("wpm-src-server").value;
      const destId = $("wpm-dest-server").value;
      if (!srcId || !destId) { toast("Servers required", "Pick the old and the new server first.", "warn"); break; }
      if (srcId === destId) { toast("Same server", "Old and new server cannot be the same.", "warn"); break; }
      t.disabled = true;
      const pt = progressToast("Checking servers…", "Reading load and disk (read-only)…");
      const r = await api("/api/wpmig/health", { src_server_id: srcId, dest_server_id: destId });
      t.disabled = false;
      if (!r.ok) { pt.settle("err", "Check failed", r.error || "Could not read the servers."); break; }
      pt.settle("ok", "Servers checked", "The report is in the Execution Console.");
      wpmShowHealth(r.health);
      break;
    }
    case "wpm-inspect": {
      const sid = $("wpm-src-server").value;
      const dom = ($("wpm-domains").value || "").split("\n").map(x => x.trim()).filter(Boolean)[0];
      if (!sid || !dom) { toast("Add a website", "Fetch or type at least one domain first.", "warn"); break; }
      t.disabled = true;
      const pt = progressToast("Inspecting…", `Reading ${dom} (read-only)…`);
      const r = await api("/api/wpmig/inspect", { server_id: sid, domain: dom });
      t.disabled = false;
      if (!r.ok) { pt.settle("err", "Inspection failed", r.error); break; }
      pt.settle("ok", "Inspection complete", dom);
      wpmInspectModal(r.info || {});
      break;
    }
    case "wpm-zip-delete": {
      const name = $("wpm-wp-zip").value;
      if (!name) { toast("Nothing to remove", "No package uploaded.", "warn"); break; }
      confirmDialog("Remove package", `Delete "${name}" from the tool?`, async () => {
        const r = await api("/api/wpmig/delete_wp", { name });
        if (!r.ok) { toast("Failed", r.error, "err"); return; }
        await wpmLoadWpPackages();
        toast("Removed", `${name} deleted.`, "ok");
      }, true);
      break;
    }
    case "wpm-start": {
      const payload = wpmPayload();
      const list = String(payload.domains || "").split("\n").map(x => x.trim()).filter(x => x && !x.startsWith("#"));
      if (!list.length) { toast("Add the websites", "The queue box is empty.", "warn"); break; }
      if (!payload.src_server_id) { toast("Source required", "Pick the old server.", "warn"); break; }
      if (!payload.dest_server_id) { toast("Destination required", "Pick the new server.", "warn"); break; }
      if (payload.src_server_id === payload.dest_server_id) { toast("Same server", "Old and new server cannot be the same.", "warn"); break; }
      await wpmRefreshConnStatus();
      if (!state.wpmConnected) {
        toast("Servers not connected", "Press 'Connect Servers (Test Connection)' first — the copy runs over that link.", "warn");
        break;
      }
      if (!payload.wp_zip) {
        await wpmLoadWpPackages();
        payload.wp_zip = $("wpm-wp-zip").value;
        if (!payload.wp_zip) { toast("WordPress package", "Drop your WordPress zip in the box above first.", "warn"); break; }
      }
      confirmDialog("Start migration",
        `Migrate and clean ${list.length} site(s) to the new server? ` +
        `Your sites on the old server are not changed or deleted; a temporary backup file is created there for the copy.`, () => {
          uiWpm.startBtn = t; uiWpm.stopBtn = document.querySelector('[data-stop="wp_migrate"]');
          state.rows.wp_migrate = []; state.results.wp_migrate = [];
          renderWpm([]);
          startJob("wp_migrate", "/api/wpmig/start", payload, uiWpm);
        });
      break;
    }
    case "wpm-sel-all": {
      const filtered = wpmGetFilteredSites();
      filtered.forEach(s => state.wpmSelectedDomains.add(s.domain));
      renderWpmSitesList();
      break;
    }
    case "wpm-sel-none": {
      const filtered = wpmGetFilteredSites();
      filtered.forEach(s => state.wpmSelectedDomains.delete(s.domain));
      renderWpmSitesList();
      break;
    }
    case "wpm-toggle-manual": {
      const el = $("wpm-manual-wrap");
      if (el) el.hidden = !el.hidden;
      break;
    }
    case "wpm-jobs-refresh":
      await Promise.all([wpmLoadJobs(), wpmLoadWpPackages()]);
      toast("Refreshed", "Reports reloaded.", "ok");
      break;
    case "wpm-jobs-purge-junk": {
      // a site the servers came back empty for has nothing to delete, so it is
      // dropped here the same way its row loses the button
      const all = wpmSiteList().filter(s => state.wpmJobSel.has(s.key));
      const skipped = all.filter(s => !s.can_purge).length;
      const picked = all.filter(s => s.can_purge).map(s => ({ job: s.job, domain: s.domain }));
      if (!picked.length) {
        toast(skipped ? "Nothing to purge" : "Nothing ticked",
          skipped ? "Every ticked site is already clean on both servers."
                  : "Tick the sites you want to purge.", "warn");
        break;
      }
      if (skipped) toast("Skipping clean sites", `${skipped} ticked site(s) have nothing left to delete.`, "ok");
      confirmDialog("Purge junk files",
        `Delete everything left on the servers for ${picked.length} site(s)? `
        + "The scan reports are saved into the tool first, and the live sites are never touched.",
        async () => {
          const pt = progressToast("Purging…", `${picked.length} site(s)`);
          let freed = 0, items = 0, problems = [];
          // one call per run, so sites of the same run share a connection
          const byJob = {};
          picked.forEach(p => (byJob[p.job] = byJob[p.job] || []).push(p.domain));
          for (const job of Object.keys(byJob)) {
            const r = await api("/api/wpmig/clean_junk", { job, domains: byJob[job] });
            if (!r.ok) { problems.push(r.error); continue; }
            freed += r.freed_bytes || 0;
            items += (r.items || []).length;
            if (r.errors) problems = problems.concat(r.errors);
          }
          pt.settle(items ? "ok" : "warn", "Purge finished",
            `${items} item(s) removed, ${human(freed)} freed`);
          if (problems.length) toast("Some items stayed", problems.slice(0, 3).join("; "), "warn");
          await wpmLoadJobs();
        }, true);
      break;
    }
    case "wpm-jobs-delete": {
      const jobs = [...new Set(Array.from(state.wpmJobSel)
        .map(k => k.slice(0, k.indexOf("|"))))];
      if (!jobs.length) { toast("Nothing ticked", "Tick the sites whose report you want to delete.", "warn"); break; }
      // the report is kept per run, so ticking one site deletes the whole run
      const inRuns = (state.wpmJobs || []).filter(j => jobs.includes(j.job))
        .reduce((n, j) => n + ((j.site_rows || []).length || 1), 0);
      const finishDelete = async (r) => {
        if (!r.ok) { toast("Delete failed", r.error, "err"); await wpmLoadJobs(); return; }
        state.wpmJobSel.clear();
        if ($("wpm-jobs-all")) $("wpm-jobs-all").checked = false;
        await wpmLoadJobs();
        toast("Deleted", `${(r.removed || []).length} report(s) removed.`, "ok");
      };
      confirmDialog("Delete reports",
        `Delete the stored report of ${jobs.length} run(s) - that is ALL ${inRuns} site(s) in ${jobs.length > 1 ? "them" : "it"}, `
        + "not only the ticked ones? This only removes what the tool keeps - the migrated sites "
        + "and the servers are not touched.",
        async () => {
          const r = await api("/api/wpmig/delete_job", { jobs });
          if (r.needs_confirm) {
            // files are still on the servers, and the tool can only purge them while the report exists
            confirmDialog("Files are still on the servers",
              `${r.error} Purge them first, or delete the reports anyway?`,
              async () => finishDelete(await api("/api/wpmig/delete_job", { jobs, force: true })), true);
            return;
          }
          await finishDelete(r);
        }, true);
      break;
    }
    case "xfer-fetch-src": {
      const srcId = $("xfer-src-server").value;
      if (!srcId) { toast("Source required", "Please select a source server.", "warn"); break; }
      t.disabled = true;
      const pt = progressToast("Fetching Accounts…", "Contacting source WHM server…");
      const r = await api("/api/transfer/fetch_accounts", { server_id: srcId });
      t.disabled = false;
      if (!r.ok) { pt.settle("err", "Fetch failed", r.error); break; }
      state.xferAccounts = r.accounts || [];
      state.xferSrcName = r.server || "";
      xferApplyFilter();
      const xsusp = state.xferAccounts.filter(a => a.suspended).length;
      pt.settle("ok", "Accounts Loaded",
        `${r.total} accounts from ${r.server} · ${state.xferAccounts.length - xsusp} active · ${xsusp} suspended`);
      break;
    }
    case "xfer-toggle-conn":
    case "xfer-test-conn": {
      const srcId = $("xfer-src-server").value;
      const destId = $("xfer-dest-server").value;
      if (!srcId || !destId) { toast("Servers required", "Select both Source and Destination servers.", "warn"); break; }
      if (srcId === destId) { toast("Same server", "Source and Destination cannot be the same server.", "warn"); break; }
      const btn = $("xfer-conn-btn") || t;
      if (state.xferConnected) {
        btn.disabled = true;
        const pt = progressToast("Disconnecting…", "Closing transfer session and removing keys…");
        const r = await api("/api/transfer/cancel_connection", {
          source_server_id: srcId,
          dest_server_id: destId,
          auth_type: $("xfer-auth-type").value
        });
        btn.disabled = false;
        state.xferConnected = false;
        btn.textContent = "Test Server Connection";
        btn.className = "btn btn-ghost btn-block mt-sm";
        $("xfer-test-info").textContent = "Connection disconnected.";
        pt.settle("ok", "Disconnected", r.message || "Connection closed.");
      } else {
        btn.disabled = true;
        const pt = progressToast("Connecting Servers…", "Establishing secure transfer session…");
        const r = await api("/api/transfer/test_connection", {
          source_server_id: srcId,
          dest_server_id: destId,
          auth_type: $("xfer-auth-type").value,
          password: $("xfer-root-pw").value,
          ssh_port: $("xfer-ssh-port").value
        });
        btn.disabled = false;
        if (r.ok) {
          state.xferConnected = true;
          btn.textContent = "Cancel Connection";
          btn.className = "btn btn-abort btn-block mt-sm";
          $("xfer-test-info").innerHTML = '<span class="pill SUCCESS" style="font-size:11px;">Connected (Session Active)</span>';
          pt.settle("ok", "Connected", "Transfer session active. All transfers will start instantly.");
        } else {
          state.xferConnected = false;
          btn.textContent = "Test Server Connection";
          btn.className = "btn btn-ghost btn-block mt-sm";
          $("xfer-test-info").textContent = r.error || "Connection test failed.";
          pt.settle("err", "Connection Failed", r.error || "Connection test failed.");
        }
      }
      break;
    }
    case "xfer-start": {
      const srcId = $("xfer-src-server").value;
      const destId = $("xfer-dest-server").value;
      if (!srcId || !destId) { toast("Servers required", "Select Source and Destination servers.", "warn"); break; }
      if (srcId === destId) { toast("Same server", "Source and Destination cannot be the same server.", "warn"); break; }
      const lines = ($("xfer-accounts").value || "").split("\n").map(l => l.trim()).filter(l => l && !l.startsWith("#"));
      if (!lines.length) { toast("No accounts", "Please paste or fetch accounts to transfer.", "warn"); break; }
      uiXfer.startBtn = t; uiXfer.stopBtn = document.querySelector('[data-stop="transfer"]');
      startJob("transfer", "/api/transfer/start", {
        source_server_id: srcId,
        dest_server_id: destId,
        accounts: lines,
        mode: xferMode,
        auth_type: $("xfer-auth-type").value,
        password: $("xfer-root-pw").value,
        ssh_port: $("xfer-ssh-port").value,
        overwrite: $("xfer-overwrite").checked,
        cf_sync: $("xfer-cfsync").checked
      }, uiXfer);
      break;
    }

    case "dm-inspect": dmInspect(); break;
    case "dm-refresh": dmRefresh(); break;
    case "dm-add-rec": dmRecordModal(false); break;
    case "dm-edit-rec": dmRecordModal(true); break;
    case "dm-del-rec": {
      if (!state.dm.selRec) { toast("Select record", "Select a DNS record to delete.", "warn"); break; }
      const rec = state.dm.records.find(r => r.id === state.dm.selRec);
      confirmDialog("Delete DNS Record", `Delete ${rec.type} record "${rec.name}" -> ${rec.content}?`, async () => {
        const r = await api("/api/dns/record/delete", { account_name: state.dm.account_name, zone_id: state.dm.zone_id, record_id: state.dm.selRec, record_name: `${rec.type} ${rec.name} -> ${rec.content}` });
        if (!r.ok) { toast("Delete failed", r.error, "err"); return; }
        toast("Deleted", "DNS record deleted.", "ok"); dmRefresh();
      }, true); break;
    }
    case "dm-revoke-cert": {
      if (!state.dm.selCert) { toast("Select certificate", "Select a certificate to revoke.", "warn"); break; }
      confirmDialog("Revoke Origin Certificate", "Permanently revoke this Cloudflare Origin CA certificate? The server will need a new certificate to stay encrypted.", async () => {
        const r = await api("/api/dns/cert/revoke", { account_name: state.dm.account_name, cert_id: state.dm.selCert });
        if (!r.ok) { toast("Revoke failed", r.error, "err"); return; }
        toast("Revoked", "Certificate revoked.", "ok"); dmRefresh();
      }, true); break;
    }
    case "dm-delete-zone": {
      confirmDialog("Delete Cloudflare Zone", `Permanently delete zone "${$("dm-title").textContent}" from Cloudflare? This removes all DNS records and cannot be undone.`, async () => {
        const r = await api("/api/dns/zone/delete", { account_name: state.dm.account_name, zone_id: state.dm.zone_id, domain: $("dm-title").textContent });
        if (!r.ok) { toast("Delete failed", r.error, "err"); return; }
        toast("Zone deleted", "Cloudflare zone deleted.", "ok");
        $("dm-info").hidden = true; state.dm = null;
      }, true); break;
    }

    case "cf-acc-add": cfAccountModal(null); break;
    case "cf-acc-edit": cfAccountModal(i); break;
    case "cf-acc-del":
      confirmDialog("Delete Account", `Delete Cloudflare account "${state.config.cf_accounts[i].name}"?`, async () => {
        const r = await api(`/api/cf_accounts/${i}?expect=${encodeURIComponent(state.config.cf_accounts[i].name || "")}`, null, "DELETE");
        if (r.stale) { await loadConfig(); toast("List changed", r.error, "warn"); return; }
        if (!r.ok) { toast("Delete failed", r.error, "err"); return; }
        await loadConfig(); toast("Deleted", "Account removed.", "ok");
      }, true); break;

    case "whm-srv-add": whmServerModal(null); break;
    case "whm-srv-edit": whmServerModal(i); break;
    case "whm-srv-activate": {
      const r = await api(`/api/whm_servers/${i}/activate`, { expect: state.config.whm_servers[i].id || "" });
      if (r.stale) { await loadConfig(); toast("List changed", r.error, "warn"); break; }
      if (!r.ok) { toast("Failed", r.error, "err"); break; }
      await loadConfig(); if (r.host) $("cf-ip").value = r.host;
      toast("Active server updated", `${r.name} (${r.host}) is now your active server in every tool (other users keep their own).`, "ok"); break;
    }
    case "whm-srv-test": {
      const s = state.config.whm_servers[i];
      t.disabled = true; t.classList.add("loading");
      const pt = progressToast("Checking connection…", `Contacting ${s.name} (${s.host}:${s.port})`);
      const r = await api("/api/whm/test", { host: s.host, port: s.port, token: s.token, id: s.id });
      t.disabled = false; t.classList.remove("loading");
      if (r.ok) {
        const ssh = r.ssh, line = ssh ? ` · SSH: ${ssh.message}` : "";
        if (ssh && ssh.enabled && !ssh.ok) pt.settle("warn", "WHM connected, SSH failed", `${s.name} (${s.host}) · cPanel ${r.version}${line}`);
        else pt.settle("ok", ssh && ssh.ok ? "WHM and SSH connected" : "WHM connected", `${s.name} (${s.host}) · cPanel ${r.version}${line}`);
      }
      else pt.settle("err", "Connection failed", r.error);
      break;
    }
    case "whm-srv-del":
      confirmDialog("Delete WHM Server", `Delete server "${state.config.whm_servers[i].name}" (${state.config.whm_servers[i].host})?`, async () => {
        const r = await api(`/api/whm_servers/${i}?expect=${encodeURIComponent(state.config.whm_servers[i].id || "")}`, null, "DELETE");
        if (r.stale) { await loadConfig(); toast("List changed", r.error, "warn"); return; }
        if (!r.ok) { toast("Cannot delete", r.error, "err"); return; }
        await loadConfig(); toast("Deleted", "Server removed.", "ok");
      }, true); break;

    case "storage-refresh": loadStorage(); break;
    case "storage-del":
      confirmDialog("Delete Item", `Delete "${t.dataset.name}" from output storage permanently?`, async () => {
        const r = await api("/api/storage/delete", { name: t.dataset.name });
        if (!r.ok) { toast("Failed", r.error, "err"); return; }
        loadStorage(); toast("Deleted", `"${t.dataset.name}" removed.`, "ok");
      }, true); break;
    case "storage-clear":
      confirmDialog("Clean All Output", "Permanently delete EVERYTHING in the output storage folder? This cannot be undone.", async () => {
        const r = await api("/api/storage/clear", {});
        if (!r.ok) { toast("Failed", r.error, "err"); return; }
        loadStorage(); toast("Cleaned", "Output storage emptied.", "ok");
      }, true); break;

    case "wp-scan": wpScan(); break;
    case "wp-apply": wpApply(); break;
    case "wp-select-all": state.wpUsers.forEach(u => { if (filteredWpUsers().includes(u)) u.checked = true; }); renderWpUsers(); break;
    case "wp-select-none": state.wpUsers.forEach(u => u.checked = false); renderWpUsers(); break;
    case "wp-select-role": {
      const role = $("wp-role").value;
      if (!role) { toast("Pick a role", "Choose a role first.", "warn"); break; }
      let n = 0;
      state.wpUsers.forEach(u => { if ((u.roles || []).includes(role)) { u.checked = true; n++; } });
      renderWpUsers(); toast("Selected", `${n} user(s) with role "${role}" selected.`, "ok"); break;
    }
    case "wp-select-ids": {
      const ids = ($("wp-manual-ids").value || "").split(/[\s,]+/).map(x => x.trim()).filter(Boolean);
      if (!ids.length) { toast("Enter IDs", "Type user IDs, e.g. 1, 5, 12.", "warn"); break; }
      let n = 0;
      state.wpUsers.forEach(u => { if (ids.includes(String(u.id))) { u.checked = true; n++; } });
      renderWpUsers(); toast("Selected", `${n} user(s) matched those IDs.`, n ? "ok" : "warn"); break;
    }

    case "rd-scan": rdScan(); break;
    case "rd-bulk-on": rdBulk(true); break;
    case "rd-bulk-off": rdBulk(false); break;
    case "rd-select-all": filteredRdSites().forEach(s => s.checked = true); renderRdSites(); break;
    case "rd-select-none": state.redirectSites.forEach(s => s.checked = false); renderRdSites(); break;

    case "sus-scan": susScan(); break;
    case "sus-bulk-suspend": susBulk(true); break;
    case "sus-bulk-unsuspend": susBulk(false); break;
    case "sus-bulk-terminate": susBulkTerminate(); break;
    case "sus-select-all": filteredSusAccounts().forEach(s => s.checked = true); renderSusAccounts(); break;
    case "sus-select-none": state.suspendAccounts.forEach(s => s.checked = false); renderSusAccounts(); break;

    case "profile": profileModal(); break;

    case "user-add": userAddModal(); break;
    case "pw-history": pwHistoryModal(); break;
    case "user-tools": userToolsModal(t.dataset.u); break;
    case "user-edit": userEditModal(t.dataset.u); break;
    case "user-del":
      confirmDialog("Delete User", `Delete login account "${t.dataset.u}"?`, async () => {
        const r = await api(`/api/users/${encodeURIComponent(t.dataset.u)}`, null, "DELETE");
        if (!r.ok) { toast("Cannot delete", r.error, "err"); return; }
        loadUsers(); toast("Deleted", "User removed.", "ok");
      }, true); break;

    case "logs-refresh": loadLogs(); break;
    case "logs-apply": loadLogs(); break;
    case "logs-clearfilter":
      $("log-tool").value = ""; $("log-user").value = ""; $("log-date").value = ""; $("log-from").value = ""; $("log-to").value = "";
      loadLogs(); break;
    case "logs-clear":
      confirmDialog("Clear Activity Logs", "Permanently delete ALL activity log entries? This cannot be undone.", async () => {
        const r = await api("/api/logs", null, "DELETE");
        if (!r.ok) { toast("Failed", r.error, "err"); return; }
        loadLogs(); toast("Logs cleared", "All activity logs deleted.", "ok");
      }, true); break;

    case "mylogs-refresh": loadMyLogs(); break;
    case "mylogs-apply": loadMyLogs(); break;
    case "mylogs-clearfilter":
      $("mylog-tool").value = ""; $("mylog-date").value = ""; $("mylog-from").value = ""; $("mylog-to").value = "";
      loadMyLogs(); break;
  }
});

(async function init() {
  let savedTheme = null;
  try { savedTheme = localStorage.getItem(THEME_KEY()); } catch (e) { /* private mode */ }
  applyTheme(savedTheme || "Light");
  resetDnsTemplate();
  wpSetOp("password");
  ["ssl-table:6", "cf-table:6", "db-table:7", "mig-table:7", "pur-table:6", "wp-table:9", "rd-table:6", "sus-table:7", "xfer-table:8", "wpm-table:8", "wpm-jobs-table:6", "mylogs-table:4", "users-table:5", "logs-table:6", "storage-table:5"].forEach(x => {
    const [id, c] = x.split(":"); $(id).querySelector("tbody").innerHTML = emptyRow(+c);
  });
  const me = await loadMe();
  if (!me) return;
  window.dispatchEvent(new Event("suite:ready"));
  await loadConfig();
  if (ME.prefs && ME.prefs.theme && ME.prefs.theme !== savedTheme) applyTheme(ME.prefs.theme);   // set in another browser
  refreshAllCounters();
  if (canUse("wp_migrate")) { wpmLoadWpPackages(); wpmLoadJobs(); }
  setInterval(() => { api("/api/me"); }, 45000);
})();
