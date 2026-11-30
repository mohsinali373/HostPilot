/* Update Center page. Loaded after app.js (uses its $, api, esc, toast, openModal, closeModal, confirmDialog, PAGE_USER). */
(function () {
  "use strict";
  if (!document.getElementById("view-updates")) return;

  const recurToggle = (cls, on, id) => `<span class="uc-recur"><label class="switch"><input type="checkbox" class="${cls}"${id ? ` id="${id}"` : ""} ${on ? "checked" : ""}><span class="track"></span></label><span>Recurring</span></span>`;
  const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
  const UC = { servers: [], schedules: [], uploads: { plugin: [], theme: [] }, rows: {}, now: 0, poll: null, loaded: false, status: null, due: {}, lastRun: {}, busy: false };
  const q = (s, r) => (r || document).querySelector(s);
  const qa = (s, r) => Array.from((r || document).querySelectorAll(s));

  /* ----------------------------------------------------------------------------- console */
  // Every line stays (per account, in this browser) until Clear is pressed - a reload shows them again.
  // The lines of a run come from the server's own run log, so they show what happens on every site and server step.
  const CON_KEY = "uc_con_" + (typeof PAGE_USER !== "undefined" ? PAGE_USER : "");
  const CON = { lines: [], off: {} };
  try { const v = JSON.parse(localStorage.getItem(CON_KEY) || "null"); if (v) { CON.lines = v.lines || []; CON.off = v.off || {}; } } catch (e) { /* nothing kept */ }
  function conSave() { try { localStorage.setItem(CON_KEY, JSON.stringify({ lines: CON.lines.slice(-1500), off: CON.off })); } catch (e) { /* storage full or blocked */ } }
  function conShow(entries) { if (entries.length && typeof appendLogs === "function" && document.getElementById("uc-console")) appendLogs("uc-console", entries); }
  function conPush(entries) { if (!entries.length) return; CON.lines = CON.lines.concat(entries).slice(-1500); conSave(); conShow(entries); }
  function ucLog(msg, level) { conPush([{ ts: new Date().toLocaleTimeString(), level: level || "INFO", msg }]); }
  conShow(CON.lines);
  document.addEventListener("click", (e) => {            // app.js empties the box; the kept lines go too (where reading stopped stays)
    if (e.target.closest && e.target.closest('[data-clearcon="uc"]')) { CON.lines = []; conSave(); }
  });

  /* ----------------------------------------------------------------------------- time helpers */
  function timezones() {
    let list = [];
    try { list = Intl.supportedValuesOf("timeZone"); } catch (e) { /* older browser */ }
    if (!list.length) list = ["Asia/Karachi", "Asia/Dubai", "UTC", "Europe/London", "Europe/Paris", "America/New_York", "America/Chicago", "America/Los_Angeles", "Asia/Kolkata", "Asia/Riyadh", "Asia/Singapore", "Australia/Sydney"];
    list = list.filter(z => z !== "Asia/Karachi");
    return ["Asia/Karachi"].concat(list);
  }
  const TZSET = new Set(timezones());
  let TZ_LIST = null;
  function tzOptions(sel) {          // a real dropdown: every timezone, Asia/Karachi first
    if (!TZ_LIST) TZ_LIST = Array.from(TZSET);
    return TZ_LIST.map(z => `<option value="${z}"${z === sel ? " selected" : ""}>${z.replace(/_/g, " ")}</option>`).join("");
  }
  function fillTz() { const dl = document.getElementById("uc-tzlist"); if (dl && !dl.dataset.filled) { dl.innerHTML = Array.from(TZSET).map(z => `<option value="${z}">`).join(""); dl.dataset.filled = "1"; } }
  function offsetMin(ms, tz) {                       // minutes that tz is ahead of UTC at that instant
    const p = {};
    new Intl.DateTimeFormat("en-US", { timeZone: tz, hourCycle: "h23", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit" })
      .formatToParts(new Date(ms)).forEach(x => { p[x.type] = x.value; });
    return (Date.UTC(+p.year, +p.month - 1, +p.day, +p.hour, +p.minute, +p.second) - ms) / 60000;
  }
  function wallToUtc(dateStr, timeStr, tz) {         // "2026-10-25","02:00","Asia/Karachi" -> epoch ms (daylight saving safe)
    if (!/^\d{4}-\d{2}-\d{2}$/.test(dateStr || "") || !/^\d{2}:\d{2}(:\d{2})?$/.test(timeStr || "")) return null;
    try {
      const [y, m, d] = dateStr.split("-").map(Number), [hh, mm, ss = 0] = timeStr.split(":").map(Number);
      const guess = Date.UTC(y, m - 1, d, hh, mm, ss);
      // a wall time can happen twice (clocks go back) - take the first one, like the server does
      const cands = [-86400000, 0, 86400000].map(k => guess - offsetMin(guess + k, tz) * 60000);
      const valid = cands.filter(c => c + offsetMin(c, tz) * 60000 === guess);
      return valid.length ? Math.min.apply(null, valid) : cands[1];
    } catch (e) { return null; }
  }
  function fmt(ms, tz, sec) {
    try { return new Intl.DateTimeFormat("en-GB", Object.assign({ timeZone: tz, day: "2-digit", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit", hour12: false }, sec ? { second: "2-digit" } : {})).format(new Date(ms)); }
    catch (e) { return new Date(ms).toISOString(); }
  }
  function tomorrow() { const d = new Date(Date.now() + 86400000); return d.toISOString().slice(0, 10); }
  function addMinutes(dateStr, timeStr, plus) {     // naive wall-clock arithmetic
    const [y, m, d] = dateStr.split("-").map(Number), [hh, mm] = timeStr.split(":").map(Number);
    const t = new Date(Date.UTC(y, m - 1, d, hh, mm + plus));
    return { date: t.toISOString().slice(0, 10), time: t.toISOString().slice(11, 16) };
  }

  /* ----------------------------------------------------------------------------- pills */
  const PILL = { AVAILABLE: "WARN", OUTDATED: "WARN", REBOOTED: "SUCCESS", UPDATED: "SUCCESS", ALREADY_UP_TO_DATE: "UNCHANGED", SKIPPED: "SKIPPED", FAILED: "FAILED", DONE: "SUCCESS", COMPLETED: "SUCCESS",
    COMPLETED_WITH_ISSUES: "WARN", MISSED: "WARN", SKIPPED_CONFLICT: "WARN", CANCELLED: "SKIPPED", PENDING: "PENDING", RUNNING: "RUNNING", DRY_RUN: "UNCHANGED", CUSTOM: "SKIPPED", INSTALLED: "SUCCESS", UPLOADED: "SUCCESS", ACTIVATED: "SUCCESS", DEACTIVATED: "WARN", UNINSTALLED: "WARN", ALREADY_INSTALLED: "UNCHANGED", ALREADY_ACTIVE: "UNCHANGED", ALREADY_INACTIVE: "UNCHANGED" };
  const LABEL = { AVAILABLE: "UPDATE AVAILABLE", OUTDATED: "OUTDATED (PRO)", REBOOTED: "SERVER REBOOTED", REBOOT_FAILED: "LITESPEED CHECK FAILED", ALREADY_UP_TO_DATE: "ALREADY UP TO DATE", SKIPPED_CONFLICT: "SKIPPED (task running)", COMPLETED_WITH_ISSUES: "DONE WITH ISSUES", DRY_RUN: "CHECK ONLY", CUSTOM: "SKIPPED (CUSTOM)", INSTALLED: "INSTALLED", UPLOADED: "UPLOADED & INSTALLED", ACTIVATED: "ACTIVATED", DEACTIVATED: "DEACTIVATED", UNINSTALLED: "UNINSTALLED", ALREADY_INSTALLED: "ALREADY INSTALLED", ALREADY_ACTIVE: "ALREADY ACTIVE", ALREADY_INACTIVE: "ALREADY INACTIVE" };
  const pillUC = (st, pro) => `<span class="pill ${esc(PILL[st] || "QUEUED")}">${esc((LABEL[st] || st || "-") + (pro ? " (PRO)" : ""))}</span>`;

  /* ----------------------------------------------------------------------------- server rows */
  function usable() { return UC.servers.filter(s => s.ssh_ok && s.ticked); }
  function rowOf(id) {
    if (!UC.rows[id]) UC.rows[id] = { on: false, kind: "once", date: tomorrow(), days: [0], time: "02:00", tz: "Asia/Karachi", recurring: false };
    return UC.rows[id];
  }
  function renderServers() {
    const tb = q("#uc-server-table tbody");
    const list = usable();
    const hidden = UC.servers.filter(s => !(s.ssh_ok && s.ticked));
    q("#uc-server-note").textContent = list.length
      ? "Tick the servers, then set the time for each." +
        (hidden.length ? " Not listed (not ticked, or no SSH key): " + hidden.map(s => s.name).join(", ") + "." : "")
      : "No usable server. Tick one under Working Servers and add its SSH key in WHM Server Settings.";
    fillTz();
    tb.innerHTML = list.length ? list.map(s => {
      const r = rowOf(s.id);
      return `<tr data-sid="${esc(s.id)}">
        <td class="chk"><input type="checkbox" class="uc-on" ${r.on ? "checked" : ""}></td>
        <td>${esc(s.name)}</td>
        <td data-label="When"><select class="select uc-kind"><option value="once" ${r.kind === "once" ? "selected" : ""}>One time</option><option value="weekly" ${r.kind === "weekly" ? "selected" : ""}>Weekdays</option></select></td>
        <td class="uc-days-td" data-label="${r.kind === "once" ? "Date" : "Days"}">${r.kind === "once"
          ? `<input type="date" class="input uc-date" value="${esc(r.date)}">`
          : `<div class="uc-days">${DAYS.map((n, i) => `<label><input type="checkbox" class="uc-day" data-d="${i}" ${r.days.includes(i) ? "checked" : ""}>${n}</label>`).join("")}${recurToggle("uc-recur", r.recurring)}</div>`}</td>
        <td data-label="Time"><input type="time" class="input uc-time" step="${r.kind === "once" ? 1 : 60}" value="${esc(r.kind === "once" ? r.time : r.time.slice(0, 5))}"></td>
        <td data-label="Timezone"><select class="select uc-tz">${tzOptions(r.tz)}</select><div class="uc-when" id="uc-when-${esc(s.id)}"></div></td></tr>`;
    }).join("") : '<tr class="empty-row"><td colspan="7">No usable server.</td></tr>';
    list.forEach(s => whenHint(s.id));
  }
  function whenHint(id) {
    const el = document.getElementById("uc-when-" + id), r = rowOf(id);
    if (!el) return;
    if (r.kind === "weekly") { el.textContent = r.days.length ? r.days.map(i => DAYS[i]).join(", ") + " " + r.time + " " + r.tz : "pick a day"; return; }
    const t = wallToUtc(r.date, r.time, r.tz);
    el.textContent = t == null ? "-" : fmt(t, r.tz, true) + " (" + r.tz + ")  |  " + new Date(t).toISOString().slice(0, 19).replace("T", " ") + " UTC";
  }
  document.addEventListener("change", (e) => {
    const tr = e.target.closest && e.target.closest("#uc-server-table tr[data-sid]");
    if (!tr) return;
    const r = rowOf(tr.dataset.sid), t = e.target;
    if (t.classList.contains("uc-on")) r.on = t.checked;
    else if (t.classList.contains("uc-kind")) { r.kind = t.value; renderServers(); return; }
    else if (t.classList.contains("uc-date")) r.date = t.value;
    else if (t.classList.contains("uc-time")) r.time = t.value;
    else if (t.classList.contains("uc-tz")) { if (TZSET.has(t.value)) r.tz = t.value; else t.value = r.tz; }
    else if (t.classList.contains("uc-recur")) r.recurring = t.checked;
    else if (t.classList.contains("uc-day")) { const d = +t.dataset.d; r.days = t.checked ? Array.from(new Set(r.days.concat(d))).sort() : r.days.filter(x => x !== d); }
    whenHint(tr.dataset.sid);
  });
  function ticked() { return usable().filter(s => rowOf(s.id).on); }
  q("#uc-same").addEventListener("click", () => {
    const t = ticked(); if (t.length < 2) { toast("Same time", "Tick at least two servers; the first one's time is copied to the others.", "warn"); return; }
    const src = rowOf(t[0].id); t.slice(1).forEach(s => Object.assign(rowOf(s.id), { kind: src.kind, date: src.date, days: src.days.slice(), time: src.time, tz: src.tz, recurring: src.recurring }));
    renderServers();
  });
  q("#uc-stagger").addEventListener("click", () => {
    const t = ticked(), gap = Math.max(5, parseInt(q("#uc-stagger-min").value, 10) || 30);
    if (t.length < 2) { toast("Stagger", "Tick at least two servers; each one starts the given minutes after the previous.", "warn"); return; }
    const src = rowOf(t[0].id); let cur = { date: src.date, time: src.time };
    t.slice(1).forEach(s => { cur = addMinutes(cur.date, cur.time, gap); Object.assign(rowOf(s.id), { kind: src.kind, days: src.days.slice(), tz: src.tz, date: cur.date, time: cur.time, recurring: src.recurring }); });
    renderServers();
  });

  /* ----------------------------------------------------------------------------- options */
  function options() {
    const srv = q("#uc-o-server").checked;
    return { wp_plugins: q("#uc-o-plugins").checked, wp_themes: q("#uc-o-themes").checked, wp_core: q("#uc-o-core").checked, wc_db: q("#uc-o-wc").checked,
      srv_os: srv && q("#uc-s-os").checked, srv_cpanel: srv && q("#uc-s-cpanel").checked, srv_ea: srv && q("#uc-s-ea").checked,
      srv_plugins: srv && q("#uc-s-plugins").checked, srv_other: srv && q("#uc-s-other").checked,
      reboot_after: q("#uc-o-reboot").checked, reboot_only: q("#uc-o-rebootonly").checked,
      auto_cleanup: q("#uc-o-cleanup").checked, parallel: parseInt(q("#uc-parallel").value, 10) || 3, emails: q("#uc-emails").value.trim() };
  }
  const SRV_BOXES = ["#uc-s-os", "#uc-s-cpanel", "#uc-s-ea", "#uc-s-plugins"];       // "Other software" stays out of Select all
  const WP_BOXES = ["#uc-o-plugins", "#uc-o-themes", "#uc-o-core", "#uc-o-wc"];
  q("#uc-o-server").addEventListener("change", (e) => {
    q("#uc-server-opts").hidden = !e.target.checked;
    if (!e.target.checked) SRV_BOXES.concat(["#uc-s-other"]).forEach(x => { q(x).checked = false; });
  });
  q("#uc-o-all").addEventListener("change", (e) => {
    const on = e.target.checked;
    WP_BOXES.forEach(x => { q(x).checked = on; });
    q("#uc-o-server").checked = on; q("#uc-server-opts").hidden = !on; SRV_BOXES.forEach(x => { q(x).checked = on; });
    if (!on) q("#uc-s-other").checked = false;
    q("#uc-o-reboot").checked = on;                     // the reboot after the updates belongs to "everything"
    if (on) q("#uc-o-rebootonly").checked = false;      // "only reboot" means no updates: it cannot go with them
  });
  qa(".uc-opt").forEach(c => c.addEventListener("change", () => { q("#uc-o-all").checked = WP_BOXES.concat(SRV_BOXES).every(x => q(x).checked) && q("#uc-o-reboot").checked; }));
  q("#uc-o-rebootonly").addEventListener("change", (e) => { if (e.target.checked) toast("Direct reboot", "Only a graceful reboot and a LiteSpeed restart will run. Nothing else is updated.", "warn"); });
  q("#uc-o-reboot").addEventListener("change", () => { if (!q("#uc-o-reboot").checked) q("#uc-o-all").checked = false; });
  function needOption() {
    const o = options();
    if (!(o.wp_plugins || o.wp_themes || o.wp_core || o.wc_db || o.srv_os || o.srv_cpanel || o.srv_ea || o.srv_plugins || o.srv_other || o.reboot_only)) {
      toast("Nothing ticked", q("#uc-o-server").checked ? "Tick at least one server item, or one of the others." : "Tick at least one thing to update.", "warn"); return false; }
    return true;
  }

  const zipIds = () => UC.uploads.plugin.concat(UC.uploads.theme).filter(f => !(f.blocked && !f.allowed)).map(f => f.id);

  /* ----------------------------------------------------------------------------- zip boxes */
  function renderUploads() {
    ["plugin", "theme"].forEach(kind => {
      q("#uc-list-" + kind).innerHTML = UC.uploads[kind].map(f => `<div class="uc-file ${f.blocked && !f.allowed ? "flagged" : ""}" data-id="${esc(f.id)}">
        <div class="nm"><b>${esc(f.name)}</b> <span class="muted">${esc(f.slug)} ${esc(f.version)} · ${(f.size / 1048576).toFixed(1)} MB</span>
        ${f.hits && f.hits.length ? `<br><span class="muted">Malware scan flagged: ${esc(f.hits.slice(0, 3).map(h => h.file.split("/").pop() + " (" + h.rule + ")").join(", "))}${f.allowed ? " - allowed by you" : ""}</span>` : ""}</div>
        <div class="row-gap">${f.blocked && !f.allowed ? `<button class="btn btn-xs" data-uc-allow="${esc(f.id)}" type="button">Allow anyway</button>` : ""}<button class="btn btn-xs danger-text" data-uc-drop="${esc(f.id)}" type="button">Remove</button></div></div>`).join("");
    });
  }
  /* Sending a zip: shows the real upload percentage (on the page bar and inside the Install dialog), then "checking"
     while the tool reads the zip and scans it for malware.  Returns the server's answer, or null when it failed. */
  function upShow(pct, text, busy) {
    if (!OP.busy) barSet(pct, text, busy);
    const w = document.getElementById("uc-ins-up");
    if (w) {
      w.style.display = text ? "" : "none";
      const t = document.getElementById("uc-ins-upt"), f = document.getElementById("uc-ins-upf");
      if (t) t.textContent = text || "";
      if (f) { f.parentElement.classList.toggle("busy", !!busy); f.style.width = busy ? "" : pct + "%"; }
    }
  }
  function postZips(list, keep) {
    const fd = new FormData(); list.forEach(f => fd.append("file", f)); if (keep) fd.append("keep", "1");
    const total = list.reduce((n, f) => n + f.size, 0), name = list.length === 1 ? list[0].name : list.length + " zip files";
    const mb = (n) => (n / 1048576).toFixed(1);
    return new Promise((resolve) => {
      const x = new XMLHttpRequest();
      x.open("POST", "/api/uc/upload");
      if (typeof PAGE_USER !== "undefined" && PAGE_USER) x.setRequestHeader("X-Suite-User", PAGE_USER);
      const t0 = Date.now();
      upShow(0, `Uploading ${name} ...`, true); ucLog(`Uploading ${name} (${mb(total)} MB) ...`);
      x.upload.onprogress = (e) => {
        if (!e.lengthComputable) return;
        const pct = Math.min(100, Math.round(e.loaded * 100 / e.total));
        upShow(pct, `Uploading ${name}: ${pct}% (${mb(e.loaded)} of ${mb(e.total)} MB)`, false);
      };
      x.upload.onload = () => upShow(100, `Uploaded ${name}. Checking the zip and scanning it for malware ...`, true);
      const fail = (why) => { upShow(0, "", false); barSet(0, "Upload failed."); toast("Upload failed", why, "err"); ucLog("Upload failed: " + why, "ERROR"); resolve(null); };
      x.onerror = () => fail("could not reach the tool");
      x.ontimeout = () => fail("the upload timed out");
      x.onload = () => {
        let r; try { r = JSON.parse(x.responseText); } catch (e) { return fail(x.status === 401 ? "please sign in again" : "the tool gave an unexpected answer (" + x.status + ")"); }
        upShow(0, "", false); if (!OP.busy) barSet(0, "Zip saved. Took " + Math.max(1, Math.round((Date.now() - t0) / 1000)) + " s.");
        ucLog("Zip check finished.");
        resolve(r);
      };
      x.send(fd);
    });
  }
  async function upload(kind, files) {
    const list = Array.from(files || []).filter(f => /\.zip$/i.test(f.name));
    if (!list.length) { toast("Zip files only", "Choose .zip files.", "warn"); return; }
    const r = await postZips(list, false); if (!r) return;
    (r.errors || []).forEach(m => toast("Not accepted", m, "err"));
    for (const f of (r.files || [])) {
      if (f.type !== kind) {
        toast("Wrong box", `${f.file} is a ${f.type} zip - put it in the ${f.type === "plugin" ? "Plugin" : "Theme"} zips box.`, "warn");
        await api("/api/uc/upload/" + f.id, null, "DELETE"); continue;
      }
      UC.uploads[kind].push(f);
    }
    renderUploads();
  }
  qa("[data-uc-pick]").forEach(b => b.addEventListener("click", (e) => { e.stopPropagation(); q("#uc-file-" + b.dataset.ucPick).click(); }));
  ["plugin", "theme"].forEach(k => q("#uc-drop-" + k).addEventListener("click", () => q("#uc-file-" + k).click()));
  ["plugin", "theme"].forEach(kind => {
    const box = q("#uc-drop-" + kind), inp = q("#uc-file-" + kind);
    inp.addEventListener("change", () => { upload(kind, inp.files); inp.value = ""; });
    ["dragenter", "dragover"].forEach(ev => box.addEventListener(ev, (e) => { e.preventDefault(); box.classList.add("over"); }));
    ["dragleave", "drop"].forEach(ev => box.addEventListener(ev, (e) => { e.preventDefault(); box.classList.remove("over"); }));
    box.addEventListener("drop", (e) => upload(kind, e.dataTransfer.files));
  });
  document.addEventListener("click", async (e) => {
    const a = e.target.closest && e.target.closest("[data-uc-allow]"), d = e.target.closest && e.target.closest("[data-uc-drop]");
    if (a) { const r = await api(`/api/uc/upload/${a.dataset.ucAllow}/allow`, {}); if (r.ok) { UC.uploads.plugin.concat(UC.uploads.theme).forEach(f => { if (f.id === a.dataset.ucAllow) f.allowed = true; }); renderUploads(); } else toast("Failed", r.error, "err"); }
    if (d) { await api(`/api/uc/upload/${d.dataset.ucDrop}`, null, "DELETE"); ["plugin", "theme"].forEach(k => { UC.uploads[k] = UC.uploads[k].filter(f => f.id !== d.dataset.ucDrop); }); renderUploads(); }
  });

  /* ----------------------------------------------------------------------------- actions: check / update now / schedule */
  function reportResults(r, what) {
    (r.results || []).forEach(x => {
      const s = UC.servers.find(v => v.id === x.server_id), nm = s ? s.name : "Server";
      if (!x.ok) { toast(nm + " - not started", x.error, "err"); ucLog(nm + ": not started - " + x.error, "ERROR"); }
      else ucLog(nm + ": " + what.toLowerCase() + ".", "SUCCESS");
    });
    const ok = (r.results || []).filter(x => x.ok).length;
    if (ok) toast(what, ok + " server(s).", "ok");
    if (r.overview) { UC.schedules = r.overview.schedules; UC.now = r.overview.now; }
    return ok;
  }
  // the new run must be in the list BEFORE the bar looks for what is working, else the bar says "Ready" while the server works
  async function afterStart() { UC.uploads = { plugin: [], theme: [] }; renderUploads(); await refresh(false); showList(); startPolling(); showProgress(); }

  /* Starting something (check / update now / schedule) takes a while: SSH, copying files.  While the request works the page
     asks the server for its steps (/api/uc/op), so the console and the bar show what is going on instead of looking stuck. */
  const OP = { id: "", next: 0, timer: null, busy: false, pulling: false, t0: 0 };
  const ACTION_BTNS = ["#uc-check", "#uc-now", "#uc-create"];
  function barSet(pct, text, busy) {              // busy = the length is not known yet: the bar slides instead of filling
    const bar = q("#uc-bar"); if (!bar) return;
    renderWorkProgress("uc-bar", "uc-pct", text ? "uc-status" : null,
      { mode: busy ? "indeterminate" : "measured", pct, current: text, scope: "current work" },
      !text && pct === 0 && !busy ? "ready" : busy || pct < 100 ? "running" : "finished");
    spBar(pct, text, busy);
  }
  async function opPull() {
    if (!OP.id || OP.pulling) return;
    OP.pulling = true;
    try {
      const r = await api("/api/uc/op/" + OP.id + "?from=" + OP.next);
      if (!r || !r.ok || !OP.id) return;
      OP.next = r.next;
      conPush((r.lines || []).map(l => ({ ts: new Date(l.t * 1000).toLocaleTimeString(), level: l.level || "INFO", msg: l.msg })));
      const p = r.progress || { current: r.lines && r.lines.length ? r.lines[r.lines.length - 1].msg : "Processing…" };
      renderWorkProgress("uc-bar", "uc-pct", "uc-status", p, "running");
      spBar(p.pct || 0, p.current, !["measured", "estimated"].includes(p.mode));
    } finally { OP.pulling = false; }
  }
  async function runOp(label, path, body) {
    OP.id = Math.random().toString(36).slice(2, 10) + Date.now().toString(36); OP.next = 0; OP.busy = true; OP.t0 = Date.now();
    ACTION_BTNS.forEach(sel => { const b = q(sel); if (b) b.disabled = true; });
    ucLog(label);
    barSet(0, label, true);
    OP.timer = setInterval(() => { opPull().catch(() => {}); }, 1000);
    let r;
    try { r = await api(path, Object.assign({ op_id: OP.id }, body)); }
    catch (e) { r = { ok: false, results: [], error: "could not reach the tool (" + e + ")" }; }
    clearInterval(OP.timer); OP.timer = null;
    while (OP.pulling) await new Promise(res => setTimeout(res, 50));
    await opPull().catch(() => {});                  // the last lines
    OP.id = ""; OP.busy = false;
    ACTION_BTNS.forEach(sel => { const b = q(sel); if (b) b.disabled = false; });
    ucLog("Request finished after " + Math.round((Date.now() - OP.t0) / 100) / 10 + " s.");
    if (r && r.error && !(r.results || []).length) { toast("Not started", r.error, "err"); ucLog("Not started - " + r.error, "ERROR"); }
    return r || { results: [] };
  }
  q("#uc-check").addEventListener("click", async () => {
    const t = ticked(); if (!t.length) { toast("Pick a server", "Tick at least one server in the table.", "warn"); return; } if (!needOption()) return;
    if (options().reboot_only) { toast("Nothing to check", "A direct reboot has nothing to look at. Use Update Now or Create Schedule.", "warn"); return; }
    const r = await runOp("Checking what is available on " + t.map(s => s.name).join(", ") + " ...", "/api/uc/instant",
      { server_ids: t.map(s => s.id), options: Object.assign(options(), { reboot_after: false }), dry: true });
    if (reportResults(r, "Checking")) { await refresh(false); showList(); startPolling(); showProgress(); }
  });
  q("#uc-now").addEventListener("click", () => {
    const t = ticked(); if (!t.length) { toast("Pick a server", "Tick at least one server in the table.", "warn"); return; } if (!needOption()) return;
    const o = options();
    const what = o.reboot_only ? "" : [o.wp_plugins && "plugins", o.wp_themes && "themes", o.wp_core && "core", o.wc_db && "WooCommerce DB", o.srv_os && "server OS",
      o.srv_cpanel && "cPanel", o.srv_ea && "EasyApache", o.srv_plugins && "server plugins", o.srv_other && "other software"].filter(Boolean).join(", ");
    const names = t.map(s => s.name).join(", ");
    const warn = (o.reboot_only || o.reboot_after) ? " The server will REBOOT (about a minute after the run) and every site on it is down for a moment." : "";
    const srvAll = (o.srv_os || o.srv_cpanel || o.srv_ea || o.srv_plugins || o.srv_other) ? " Server updates always apply to the whole server." : "";
    confirmDialog(o.reboot_only ? "Reboot now" : "Update now",
      (o.reboot_only ? `Reboot ${names} right now?` : `Update ${what} right now on ${scopeText(t)}?`) + (zipIds().length ? ` ${zipIds().length} pro zip(s) will be used.` : "") + srvAll + " This changes live servers." + warn, async () => {
      const r = await runOp((o.reboot_only ? "Rebooting " : "Starting the update on ") + names + " ...", "/api/uc/instant",
        { server_ids: t.map(s => s.id), options: o, dry: false, zip_ids: zipIds(), site_domains: siteDomains(t) });
      if (reportResults(r, "Update started")) { ucLog("Update on " + scopeText(t) + "."); afterStart(); }
    });
  });
  q("#uc-create").addEventListener("click", async () => {
    const t = ticked(); if (!t.length) { toast("Pick a server", "Tick at least one server in the table.", "warn"); return; } if (!needOption()) return;
    for (const s of t) { const r = rowOf(s.id); if (!r.time) { toast("Time missing", s.name + ": set a time.", "warn"); return; } if (r.kind === "once" && !r.date) { toast("Date missing", s.name + ": set a date.", "warn"); return; } if (r.kind === "weekly" && !r.days.length) { toast("Day missing", s.name + ": pick at least one day.", "warn"); return; } }
    const items = t.map(s => { const r = rowOf(s.id); return { server_id: s.id, kind: r.kind, tz: r.tz, local_date: r.kind === "once" ? r.date : "", local_time: r.kind === "once" ? r.time : r.time.slice(0, 5), weekdays: r.kind === "weekly" ? r.days : [], recurring: r.kind === "weekly" ? !!r.recurring : true, domains: domainsFor(s.id) || undefined }; });
    const r = await runOp("Creating the schedule on " + t.map(s => s.name).join(", ") + " ...", "/api/uc/schedule", { items, options: options(), zip_ids: zipIds() });
    if (reportResults(r, "Schedule created")) { ucLog("Schedule for " + scopeText(t) + "."); afterStart(); }
  });
  q("#uc-test-email").addEventListener("click", async () => {
    const t = ticked(), to = q("#uc-emails").value.trim(), info = q("#uc-email-info");
    if (!t.length && !RELAY.configured) { info.textContent = "Tick a server first - the email is sent from it."; return; } if (!to) { info.textContent = "Enter an email address."; return; }
    info.textContent = "Sending...";
    const r = await api("/api/uc/test_email", { server_id: t.length && !RELAY.configured ? t[0].id : "", to });
    info.textContent = r.ok ? (RELAY.configured ? "Sent to " + to + " through the email relay. Check the inbox (and spam)." : "Handed to the mail server of " + t[0].name + ". If it does not arrive, that server cannot send mail out - save an email relay.") : (r.error || r.result || "Not sent.");
  });

  /* ----------------------------------------------------------------------------- email relay (admin) */
  const RELAY = { configured: false };
  function relayShow(d) {
    RELAY.configured = !!(d && d.configured);
    q("#uc-email-info").textContent = RELAY.configured ? "The tool emails the result as soon as the run ends." : "The server sends the email when the run ends.";
    const box = q("#uc-relay");
    if (!box || !d || !("host" in d)) return;
    q("#uc-relay-state").textContent = RELAY.configured ? "- on" : "- off";
    q("#uc-relay-host").value = d.host || ""; q("#uc-relay-port").value = d.port || 587; q("#uc-relay-user").value = d.username || "";
    q("#uc-relay-from").value = d.from_email || ""; q("#uc-relay-name").value = d.from_name || ""; q("#uc-relay-pass").value = "";
    q("#uc-relay-pass").placeholder = d.has_password ? "Key saved (hidden) - type a new one only to change it" : "";
  }
  async function relayLoad() {
    const r = await api("/api/uc/mail_relay");
    if (!r.ok) return;
    if (r.is_admin && q("#uc-relay")) q("#uc-relay").hidden = false;
    relayShow(r.relay);
  }
  async function relaySave(clear) {
    const info = q("#uc-relay-info");
    info.textContent = "Saving...";
    const body = clear ? { clear: true } : { host: q("#uc-relay-host").value.trim(), port: q("#uc-relay-port").value, username: q("#uc-relay-user").value.trim(),
      password: q("#uc-relay-pass").value, from_email: q("#uc-relay-from").value.trim(), from_name: q("#uc-relay-name").value.trim() };
    const r = await api("/api/uc/mail_relay", body);
    info.textContent = r.ok ? (clear ? "Removed." : "Saved. The key is stored encrypted, so the box empties for safety. Use Send test to check it.") : (r.error || "Not saved.");
    if (r.ok) relayShow(r.relay);
  }
  if (q("#uc-relay-save")) {
    q("#uc-relay-save").addEventListener("click", () => relaySave(false));
    q("#uc-relay-clear").addEventListener("click", () => relaySave(true));
  }
  relayLoad();

  /* ----------------------------------------------------------------------------- schedules table */
  function whenText(s) {
    if (s.kind === "instant") return "now";
    if (s.kind === "weekly") return ((s.options || {}).recurring === false ? "" : "Every ") + (String(s.weekdays || "").split(",").filter(x => x !== "").map(i => DAYS[+i]).join(", ") || "-") + " " + s.local_time + " " + s.tz;
    return (s.local_date || "-") + " " + s.local_time + " " + s.tz;
  }
  function whatText(s) {
    const o = s.options || {};
    if (o.reboot_only) return "Reboot only (graceful, LiteSpeed restart)";
    if (o.ops) return o.ops.action.charAt(0).toUpperCase() + o.ops.action.slice(1) + " " + o.ops.kind + ((o.ops.items || []).length > 1 ? "s" : "") + ": " + (o.ops.items || []).join(", ") + " on " + (o.ops.sites || 0) + " site(s)";
    const w =[o.wp_plugins && "plugins", o.wp_themes && "themes", o.wp_core && "core", o.wc_db && "WooCommerce DB",
      o.srv_os && "server OS", o.srv_cpanel && "cPanel", o.srv_ea && "EasyApache", o.srv_plugins && "server plugins", o.srv_other && "other software"].filter(Boolean).join(", ");
    return (o.dry_run ? "CHECK ONLY: " : "") + w + (o.reboot_after ? " + reboot after" : "");
  }
  const skipped = (id) => { try { return localStorage.getItem("uc_skip_reboot_" + id) === "1"; } catch (e) { return false; } };
  function renderSched() {
    const tb = q("#uc-sched-table tbody");
    const rows = UC.schedules;
    tb.innerHTML = rows.length ? rows.map(s => {
      const st = s.status, a = [];
      const zips = s.zips || [];
      if (["PENDING", "MISSED", "SKIPPED_CONFLICT"].includes(st) && s.kind !== "instant") a.push(`<button class="btn btn-xs" data-ucact="resched" data-id="${esc(s.id)}">Reschedule</button>`);
      if (["PENDING", "MISSED", "SKIPPED_CONFLICT"].includes(st)) a.push(`<button class="btn btn-xs" data-ucact="runnow" data-id="${esc(s.id)}">Run now</button>`);
      if (s.last_run_id) a.push(`<button class="btn btn-xs" data-ucact="logs" data-id="${esc(s.id)}">View Logs</button>`);
      if (zips.length) a.push(`<button class="btn btn-xs" data-ucact="trash" data-id="${esc(s.id)}">Trash zips</button>`);
      const o0 = s.options || {}, srvDone = o0.srv_os || o0.srv_cpanel || o0.srv_ea || o0.srv_plugins || o0.srv_other;
      if (s.kind === "instant" && st === "DONE" && srvDone && !o0.dry_run && !o0.reboot_after && !o0.reboot_only && !skipped(s.id)) {
        a.push(`<button class="btn btn-xs btn-purple" data-ucact="reboot" data-id="${esc(s.id)}">Reboot Server &amp; LiteSpeed</button>`,
               `<button class="btn btn-xs" data-ucact="skipreboot" data-id="${esc(s.id)}">Skip</button>`);
      }
      if (st === "PENDING" && s.kind !== "instant") a.push(`<button class="btn btn-xs" data-ucact="cancel" data-id="${esc(s.id)}">Cancel</button>`);
      if (st !== "RUNNING") a.push(`<button class="btn btn-xs danger-text" data-ucact="delete" data-id="${esc(s.id)}">Delete</button>`);
      const note = st === "SKIPPED_CONFLICT" ? '<div class="muted">Skipped because another task was already running on this server.</div>' : (st === "MISSED" ? '<div class="muted">The server was not ready at the scheduled time.</div>' : "");
      const nxt = s.kind !== "instant" && s.next_run && st === "PENDING" ? `<div class="muted">next: ${esc(fmt(s.next_run * 1000, s.tz))} (${esc(s.tz)})</div>` : "";
      const zipTxt = zips.length ? zips.map(z => `${esc(z.slug)} ${esc(z.version)}${z.used ? " (used)" : ""}`).join("<br>") + (st === "PENDING" ? '<div class="muted">used by the next run</div>' : (st === "SKIPPED_CONFLICT" || st === "MISSED" ? '<div class="muted">kept for the next run</div>' : "")) : "-";
      return `<tr><td>${esc(s.server_name)}${s.batch_id ? ' <span class="muted">(batch)</span>' : ""}${UC.isAdmin ? `<div class="muted">${esc(s.owner)}</div>` : ""}</td>
        <td>${esc(whenText(s))}${nxt}</td><td>${esc(whatText(s))}</td><td>${zipTxt}</td>
        <td>${pillUC(st)}${note}${s.reboot_status ? `<div class="muted">Reboot: ${pillUC(s.reboot_status)}</div>` : ""}</td><td><div class="uc-acts">${a.join("")}</div></td></tr>`;
    }).join("") : '<tr class="empty-row"><td colspan="6">No schedules or runs yet.</td></tr>';
    q("#uc-refresh-info").textContent = UC.now ? "updated " + new Date(UC.now * 1000).toLocaleTimeString() : "";
    const n = (f) => rows.filter(f).length;
    q("#uc-st-total").textContent = rows.length;
    q("#uc-st-pend").textContent = n(x => x.status === "PENDING");
    q("#uc-st-run").textContent = n(x => x.status === "RUNNING");
    q("#uc-st-issue").textContent = n(x => ["MISSED", "SKIPPED_CONFLICT"].includes(x.status) || (x.last_summary && x.last_summary.FAILED > 0));
    if (!OP.busy && !activeRows().length) { barSet(0, ""); spIdle(); qPump(); q("#uc-status").textContent = rows.length ? "Ready. " + n(x => x.status === "PENDING") + " schedule(s) waiting." : "Ready. Pick what to update, the servers and the time."; }
  }
  // working now: started from here, or a schedule whose time has come (cron runs it on the server)
  const activeRows = () => {
    const now = Date.now() / 1000;
    return UC.schedules.filter(s => s.status === "RUNNING" ||
      (s.status === "PENDING" && s.next_run && s.next_run <= now && now - s.next_run < 2 * 3600 && !((s.last_finished || 0) >= s.next_run)));
  };
  const hasWaitingSchedules = () => UC.schedules.some(s => s.status === "PENDING" && s.next_run > Date.now() / 1000);
  async function pullLog(s, final) {
    const o = CON.off[s.id] || { run: "", offset: 0 };
    const r = await api(`/api/uc/log/${encodeURIComponent(s.id)}?offset=${o.offset}&run=${encodeURIComponent(o.run)}`);
    if (!r || !r.ok) return false;
    if (!final && s.status !== "RUNNING" && s.last_run_id === s.id + "-" + r.run) { return false; }
    CON.off[s.id] = { run: r.run, offset: r.offset };   // last week's finished run, not this one
    const name = String(s.server_name || "").split(" (")[0];
    conPush((r.lines || []).map(line => {
      const m = /^\S+ (\S+) \[(\w+)\] (.*)$/.exec(line);
      if (!m) return { ts: "", level: "INFO", msg: line };
      const msg = m[3].startsWith("[server] ") ? name + ": " + m[3].slice(9) : (m[3].startsWith("[") ? m[3] : name + ": " + m[3]);
      return { ts: m[1], level: m[2], msg };
    }));
    if (!(r.lines || []).length) conSave();
    return (r.lines || []).length > 0;
  }
  q("#uc-load-logs").addEventListener("click", async (event) => {
    const button = event.currentTarget;
    button.disabled = true;
    try {
      const result = await refresh(true);
      if (!result || !result.ok) return;
      const finished = UC.schedules.filter(s => s.last_run_id && s.status !== "RUNNING");
      finished.sort((a, b) => (a.last_finished || 0) - (b.last_finished || 0));
      for (const schedule of finished) {
        while (await pullLog(schedule, true)) {
          // The server returns the log in bounded chunks.
        }
      }
    } finally {
      button.disabled = false;
    }
  });
  async function showProgress() {
    const run = activeRows(); if (!run.length || OP.busy) return;
    const activities = [], estimates = [];
    // Every run participates; poll at most five servers concurrently.
    for (let i = 0; i < run.length; i += 5) {
      const group = run.slice(i, i + 5);
      const values = await Promise.all(group.map(s => api("/api/uc/progress/" + s.id).catch(() => null)));
      values.forEach((r, j) => {
        const p = r && r.ok && r.progress;
        if (p && (p.last || p.phase)) activities.push((group[j].server_name || "Server") + ": " + (p.last || p.phase));
        if (p && p.overall && p.overall.mode === "estimated") estimates.push(p.overall);
      });
    }
    if (OP.busy || !activeRows().length) return;
    const total = estimates.reduce((n, p) => n + (p.estimated_total_work || 0), 0);
    const done = estimates.reduce((n, p) => n + (p.estimated_done_work || 0), 0);
    const current = activities.join(" · ") || "Waiting for the server to respond…";
    // Weight all servers by their estimated work cost; never average server
    // percentages or turn completed site counts into a run percentage.
    const progress = estimates.length === run.length && total > 0 ? {
      mode: "estimated", scope: "run", pct: Math.min(99.9, Math.floor(done / total * 1000) / 10), current,
      basis: estimates.every(p => p.basis === "history") ? "history" : "initial"
    } : { current };
    renderWorkProgress("uc-bar", "uc-pct", "uc-status", progress, "running");
    spBar(progress.pct || 0, current, progress.mode !== "estimated");
  }
  let summaryGeneration = 0;
  async function refresh(pull) {
    const generation = summaryGeneration;
    const r = pull ? await api("/api/uc/refresh", {}) : await api("/api/uc/overview");
    if (generation !== summaryGeneration) return r;
    if (!r || !r.ok) { toast("Could not refresh", (r && r.error) || "", "err"); return r; }
    const before = UC.status; UC.status = {};
    r.schedules.forEach(s => { UC.status[s.id] = s.status; });
    UC.servers = r.servers; UC.schedules = r.schedules; UC.now = r.now; UC.isAdmin = r.is_admin;
    if (!pull || !UC.loaded) renderServers();
    if (!UC.loaded && !CON.lines.length) ucLog("Ready. Starts, progress and results show up here.");
    UC.loaded = true;
    renderSched();
    renderAvail();
    for (const s of r.schedules) {   // a run that was working a moment ago and is not any more
      const resultKey = s.last_run_id + "|" + (s.reboot_status || "");
      if (before && (before[s.id] === "RUNNING" || UC.due[s.id]) && s.status !== "RUNNING" && s.last_run_id && resultKey !== UC.lastRun[s.id]) {
        await pullLog(s, true);        // its last lines first
        const t = s.last_summary || {}, bad = (t.FAILED || 0) > 0;
        if (s.reboot_status || ["REBOOTED", "REBOOT_FAILED"].includes(s.last_status)) {
          const failed = (s.reboot_status || s.last_status) === "REBOOT_FAILED";
          ucLog(s.server_name + (failed ? ": server returned, but LiteSpeed restart could not be verified." : ": post-reboot checks complete."), failed ? "WARN" : "SUCCESS");
        }
        else if (s.last_status === "DRY_RUN") ucLog(s.server_name + ": check finished - " + ((t.AVAILABLE || 0) + (t.OUTDATED || 0)) + " updates available on " + (t.sites_with_updates || 0) + " site(s). See the Available updates tab.", "SUCCESS");
        else if (s.last_status === "SKIPPED_CONFLICT") ucLog(s.server_name + ": not run - another task was already running on the server.", "WARN");
        else ucLog(s.server_name + ": finished - " + (t.UPDATED || 0) + " updated, " + (t.SKIPPED || 0) + " skipped, " + (t.FAILED || 0) + " failed. Press Summary for details.", bad ? "WARN" : "SUCCESS");
      }
    }
    UC.due = {}; UC.lastRun = {};
    r.schedules.forEach(s => { UC.lastRun[s.id] = s.last_run_id + "|" + (s.reboot_status || ""); });
    activeRows().forEach(s => { UC.due[s.id] = true; });
    (r.errors || []).forEach(m => { toast("Refresh problem", m, "warn"); ucLog("Refresh problem: " + m, "WARN"); });
    if (activeRows().length || hasWaitingSchedules()) startPolling();
    return r;
  }
  function startPolling() {             // every 5 s: new console lines; every 10 s: results and progress
    if (UC.poll) return;
    let tick = 0;
    UC.poll = setInterval(async () => {
      if (UC.busy) return;
      if (!document.getElementById("view-updates").classList.contains("active") || (!activeRows().length && !hasWaitingSchedules())) { clearInterval(UC.poll); UC.poll = null; return; }
      if (!activeRows().length) return;
      UC.busy = true;
      try {
        await Promise.allSettled(activeRows().slice(0, 5).map(s => pullLog(s)));
        if (++tick % 2 === 0 || QU.items.length) await refresh(true);
        await showProgress();
      } finally { UC.busy = false; }
    }, 5000);
  }
  q("#uc-refresh").addEventListener("click", async () => { q("#uc-refresh").disabled = true; await refresh(true); q("#uc-refresh").disabled = false; startPolling(); });

  /* ----------------------------------------------------------------------------- row actions + popups */
  const RUNS = {};
  async function getRun(id) {
    if (!RUNS[id]) { const r = await api("/api/uc/run/" + encodeURIComponent(id)); if (r && r.ok) RUNS[id] = r.run; }
    return RUNS[id];
  }
  const SUMF = [["all", "Total", "accent"], ["UPDATED", "Updated", "ok"], ["INSTALLED", "Installed", "ok"], ["UPLOADED", "Uploaded & installed", "ok"], ["ACTIVATED", "Activated", "ok"], ["DEACTIVATED", "Deactivated", "warn"], ["UNINSTALLED", "Uninstalled", "warn"], ["AVAILABLE", "Update available", "warn"], ["ALREADY_UP_TO_DATE", "Up to date", "accent"],
    ["CUSTOM", "Custom (skipped)", "accent"], ["SKIPPED", "Skipped", "warn"], ["FAILED", "Failed", "danger"]];
  function opState(i) {               // what a bulk operation did (new runs carry the action; older ones are read from the detail)
    const d = i.detail || "", a = i.action || (/^installed/.test(d) ? "install" : /^activated/.test(d) ? "activate" : /^deactivated/.test(d) ? "deactivate" : /^files deleted/.test(d) ? "uninstall"
      : /^already installed/.test(d) ? "install" : /^already active/.test(d) ? "activate" : /^already inactive/.test(d) ? "deactivate" : "");
    if (!a) return "";
    if (i.status === "UPDATED") return a === "install" ? (i.source === "zip" ? "UPLOADED" : "INSTALLED") : ({ activate: "ACTIVATED", deactivate: "DEACTIVATED", uninstall: "UNINSTALLED" })[a];
    if (i.status === "ALREADY_UP_TO_DATE") return ({ install: "ALREADY_INSTALLED", activate: "ALREADY_ACTIVE", deactivate: "ALREADY_INACTIVE" })[a] || "";
    return "";
  }
  function sumRows(run) {             // every item of every site and of the server, one row each
    const res = run.result || {}, out = [], when = res.finished ? new Date(res.finished * 1000).toLocaleString() : "";
    (res.sites || []).forEach(x => {
      const site = x.domain === "(server)" ? "Server" : x.domain;
      if (x.note) out.push({ run: run.id, server: run.server_name, when, site, type: "site", item: "-", ver: "", st: x.suspended ? "SKIPPED" : (x.items && x.items.length ? "FAILED" : "SKIPPED"), detail: x.note });
      (x.items || []).forEach(i => out.push({ run: run.id, server: run.server_name, when, site, type: i.type,
        item: i.type === "core" ? "WordPress" : (["plugin", "theme"].includes(i.type) ? i.slug : (i.name || i.slug)),
        ver: (i.from || "") + (i.to ? " → " + i.to : ""), pro: !opState(i) && !!(i.pro || i.source === "vendor updater" || i.source === "zip"), st: opState(i) || ((i.available || i.outdated) ? "AVAILABLE" : (i.status === "SKIPPED" && i.source === "custom" ? "CUSTOM" : i.status)),
        detail: (i.detail || "").replace("update available (dry run): ", "").replace(" (dry run)", "") + (i.rolled_back ? " (rolled back)" : "") }));
    });
    return out;
  }
  async function openSummary(runIds, title) {
    const runs = [];
    for (const id of runIds) { const r = await getRun(id); if (r) runs.push(r); }
    const rows = [].concat(...runs.map(sumRows)), multi = runs.length > 1;
    if (!rows.length) {
      openModal(`<div class="sum-h"><h2>Update Center — Execution Summary</h2></div><div class="sum-body"><div class="sum-empty">Nothing to show: no update, install or other change has run yet (a check only looks, so it is not listed here), or the list was cleared.</div></div>
        <div class="modal-f"><button class="btn" data-x="close">Close</button></div>`);
      document.getElementById("modal-box").classList.add("lg");
      document.querySelector('#modal-box [data-x="close"]').onclick = closeModal; return;
    }
    const isSrv = (x) => x.site === "Server";
    const hasWp = rows.some(x => !isSrv(x)), hasSrv = rows.some(isSrv);
    let side = hasWp ? "wp" : "server";
    const sideRows = () => rows.filter(x => (side === "server") === isSrv(x));
    const cnt = (f) => f === "all" ? sideRows().length : sideRows().filter(x => x.st === f).length;
    const chips = () => SUMF.filter(f => f[0] === "all" || cnt(f[0])).map(f => `<div class="sum-chip clickable ${f[2]}" data-filter="${f[0]}"><span class="k">${f[1]}</span><span class="v">${cnt(f[0])}</span></div>`).join("");
    const nSites = new Set(rows.filter(x => !isSrv(x)).map(x => x.site)).size;
    const one = runs.length === 1 ? runs[0].result || {} : null, sv = (one && one.server) || {};
    const srvLine = sv.cpanel ? `cPanel ${esc(sv.cpanel.installed)}${sv.cpanel.target ? " (target " + esc(sv.cpanel.target) + ")" : ""} · LiteSpeed ${esc((sv.litespeed || {}).installed || "-")} · ${sv.reboot_needed ? "<b>reboot needed</b>" : "no reboot needed"}` : "";
    openModal(`<div class="sum-h"><h2>Update Center — Execution Summary</h2>
        <div class="gen">${esc(title)} · ${nSites} site(s)${rows.some(x => x.site === "Server") ? " + server" : ""}${one ? " · " + esc(LABEL[one.status] || one.status || "") : ""} · Generated ${esc(new Date().toLocaleString())}</div></div>
      <div class="sum-chips" id="ucSumChips">${chips()}</div>
      <div class="sum-hint">Click a box to filter.${srvLine ? " Server: " + srvLine : ""}</div>
      <div class="uc-sum-tools"><input id="ucSumQ" class="input sm-input" placeholder="Search site, item or detail..."><span class="muted" id="ucSumN"></span>
        <div class="uc-sum-side" title="Show the WordPress updates of the sites, or the updates of the server itself">
          <span class="uc-side-l" data-side="wp">WordPress</span>
          <label class="switch"><input type="checkbox" id="ucSumSide"${side === "server" ? " checked" : ""}${hasWp && hasSrv ? "" : " disabled"}><span class="track"></span></label>
          <span class="uc-side-l" data-side="server">Server${rows.some(x => isSrv(x) && x.st === "FAILED") ? " (" + rows.filter(x => isSrv(x) && x.st === "FAILED").length + " failed)" : ""}</span></div></div>
      <div class="sum-body" id="uc-run-modal"><div class="table-wrap"><table class="uc-sum-table"><thead id="ucSumHead"></thead><tbody id="ucSumBody"></tbody></table></div></div>
      <div class="modal-f"><button class="btn" data-x="close">Close</button><button class="btn btn-blue" data-x="export">Export CSV</button></div>`);
    document.getElementById("modal-box").classList.add("lg");
    let f = "all", list = rows;
    const TCOLS = [["php", "Site PHP"], ["plugin", "Plugins"], ["theme", "Themes"], ["core", "Core"], ["elementor_db", "Elementor DB"], ["wc_db", "WooCommerce DB"]];
    const line = (x) => `<div class="uc-sum-line" title="${esc(x.detail)}"><b>${esc(x.item)}</b>${x.ver ? " " + esc(x.ver) : ""} ${pillUC(x.st, x.pro)}${x.st === "FAILED" && x.detail ? `<div class="muted">${esc(x.detail)}</div>` : ""}</div>`;
    const draw = () => {
      const t = (document.getElementById("ucSumQ").value || "").trim().toLowerCase();
      const keep = (x) => f === "all" || x.st === f;
      const groups = new Map();                       // one row per site of a run
      sideRows().forEach(x => { const k = x.run + "|" + x.site; if (!groups.has(k)) groups.set(k, { server: x.server, when: x.when, site: x.site, items: [] }); groups.get(k).items.push(x); });
      const types = TCOLS.filter(c => sideRows().some(x => x.type === c[0]));
      const out = []; list = [];
      groups.forEach(g => {
        let its = g.items.filter(keep);
        if (t && !g.site.toLowerCase().includes(t)) its = its.filter(x => (x.item + " " + x.detail + " " + x.type).toLowerCase().includes(t));
        if (!its.length) return;
        list = list.concat(its);
        const sw = multi ? `<td>${esc(String(g.server).split(" (")[0])}<div class="muted">${esc(g.when)}</div></td>` : "";
        if (side === "server") { out.push(`<tr>${sw}<td><b>Server</b></td><td class="c-server">${its.map(line).join("")}</td></tr>`); return; }
        const notes = its.filter(x => x.type === "site").map(x => `<div class="muted">${pillUC(x.st)} ${esc(x.detail)}</div>`).join("");
        const cells = types.map(([ty]) => {
          const mine = its.filter(x => x.type === ty);
          const shown = mine;
          return `<td class="c-${ty}">${shown.map(line).join("")}${!mine.length ? '<span class="muted">-</span>' : ""}</td>`;
        }).join("");
        out.push(`<tr>${sw}<td><b>${esc(g.site)}</b>${notes}</td>${cells}</tr>`);
      });
      document.getElementById("ucSumHead").innerHTML = `<tr>${multi ? "<th>Server / when</th>" : ""}<th>Site</th>${side === "server" ? '<th class="c-server">Server updates</th>' : types.map(c => `<th class="c-${c[0]}">${c[1]}</th>`).join("")}</tr>`;
      document.getElementById("ucSumBody").innerHTML = out.length ? out.slice(0, 1500).join("") : `<tr class="empty-row"><td colspan="7">Nothing matches.</td></tr>`;
      document.getElementById("ucSumN").textContent = (side === "server" ? out.length + " run(s)" : out.length + " site(s)") + " · " + list.length + " item(s)" + (out.length > 1500 ? " (first 1500 shown; Export CSV has all)" : "");
      qa(".uc-side-l").forEach(l => l.classList.toggle("on", l.dataset.side === side));
      qa("#ucSumChips .sum-chip").forEach(c => c.classList.toggle("active", c.dataset.filter === f));
    };
    const wireChips = () => qa("#ucSumChips .sum-chip").forEach(c => { c.onclick = () => { f = c.dataset.filter; draw(); }; });
    wireChips();
    document.getElementById("ucSumSide").addEventListener("change", (e) => {
      side = e.target.checked ? "server" : "wp";
      if (f !== "all" && !cnt(f)) f = "all";          // that box does not exist on this side
      document.getElementById("ucSumChips").innerHTML = chips(); wireChips(); draw();
    });
    document.getElementById("ucSumQ").addEventListener("input", draw);
    draw();
    document.querySelector('#modal-box [data-x="close"]').onclick = closeModal;
    document.querySelector('#modal-box [data-x="export"]').onclick = () => {
      if (typeof downloadCsv !== "function") return;
      downloadCsv("update_center_summary_" + new Date().toISOString().slice(0, 16).replace(/[:T]/g, "-") + ".csv",
        ["server", "when", "site", "type", "item", "version", "status", "detail"],
        list.map(x => ({ server: x.server, when: x.when, site: x.site, type: x.type, item: x.item, version: x.ver, status: (LABEL[x.st] || x.st) + (x.pro ? " (PRO)" : ""), detail: x.detail })));
    };
  }
  q("#uc-sum-view").addEventListener("click", () => {
    // only runs that did something (updates, installs, activations ...); a check only looks, so it is not listed here
    const ids = UC.schedules.filter(x => x.last_run_id && !x.summary_hidden && x.status !== "RUNNING" && x.last_status !== "DRY_RUN").map(x => x.last_run_id);
    openSummary(ids, ids.length + " run(s) that changed something (checks are not listed)");
  });
  q("#uc-sum-clear").addEventListener("click", () => {
    confirmDialog("Clear Summary", "Remove the finished results from this list (the summary and the Available updates list go with them)? Pending, running, missed or skipped schedules stay. Activity Logs keep their record.", async () => {
      const r = await api("/api/uc/clear", {});
      if (!r || !r.ok) { toast("Not cleared", (r && r.error) || "", "err"); return; }
      summaryGeneration++;
      UC.schedules = r.overview.schedules; Object.keys(CR.pick).forEach(k => delete CR.pick[k]); savePicks();
      renderSched(); renderAvail(); toast("Cleared", r.cleared + " finished result(s) cleared.", "ok"); ucLog("Summary and results cleared (" + r.cleared + ").");
    });
  });
  const MZ = { items: [] };                       // zips picked inside the Reschedule popup (uploaded now, attached when Save is pressed)
  const mzIds = () => MZ.items.filter(f => !(f.blocked && !f.allowed)).map(f => f.id);
  function drawMz() {
    const el = q("#uc-m-files"); if (!el) return;
    el.innerHTML = MZ.items.map(f => `<div class="uc-file ${f.blocked && !f.allowed ? "flagged" : ""}">
      <div class="nm"><b>${esc(f.name)}</b> <span class="muted">${esc(f.type)} · ${esc(f.slug)} ${esc(f.version)} · ${(f.size / 1048576).toFixed(1)} MB</span>
      ${f.hits && f.hits.length ? `<br><span class="muted">Malware scan flagged: ${esc(f.hits.slice(0, 3).map(h => h.file.split("/").pop() + " (" + h.rule + ")").join(", "))}${f.allowed ? " - allowed by you" : ""}</span>` : ""}</div>
      <div class="row-gap">${f.blocked && !f.allowed ? `<button class="btn btn-xs" data-mz-allow="${esc(f.id)}" type="button">Allow anyway</button>` : ""}<button class="btn btn-xs danger-text" data-mz-drop="${esc(f.id)}" type="button">Remove</button></div></div>`).join("");
  }
  async function mzUpload(files) {
    const list = Array.from(files || []).filter(f => /\.zip$/i.test(f.name));
    if (!list.length) { toast("Zip files only", "Choose .zip files.", "warn"); return; }
    const r = await postZips(list, false); if (!r) return;
    (r.errors || []).forEach(m => toast("Not accepted", m, "err"));
    for (const f of (r.files || [])) {
      MZ.items.push(f);
      const box = q('.uc-m-opt[data-k="' + (f.type === "theme" ? "wp_themes" : "wp_plugins") + '"]');       // a zip is only used when its kind is ticked
      if (box) box.checked = true;
    }
    drawMz();
  }
  function mzDropAll() { MZ.items.forEach(f => api("/api/uc/upload/" + f.id, null, "DELETE")); MZ.items = []; }
  function reschedModal(s) {
    MZ.items = [];
    const weekly = s.kind === "weekly", days = String(s.weekdays || "").split(",").filter(x => x !== "").map(Number), o = s.options || {};
    const OPTS = [["wp_plugins", "Plugins"], ["wp_themes", "Themes"], ["wp_core", "WordPress core"], ["wc_db", "WooCommerce database"], ["srv_os", "Server OS"], ["srv_cpanel", "cPanel"],
      ["srv_ea", "EasyApache"], ["srv_plugins", "Server plugins"], ["srv_other", "Other software"], ["reboot_after", "Reboot after the updates"]];
    openModal(`<div class="modal-h"><h2>Reschedule - ${esc(s.server_name)}</h2></div><div class="modal-b uc-m">
      <div class="uc-m-grid">
        <div class="field"><label>When</label><select id="uc-m-kind" class="select"><option value="once" ${!weekly ? "selected" : ""}>One time</option><option value="weekly" ${weekly ? "selected" : ""}>Weekdays</option></select></div>
        <div class="field" id="uc-m-date-w"><label>Date</label><input id="uc-m-date" type="date" class="input" value="${esc(s.local_date || tomorrow())}"></div>
        <div class="field"><label>Time</label><input id="uc-m-time" type="time" class="input" value="${esc(String(s.local_time).slice(0, 5))}"></div>
        <div class="field"><label>Timezone</label><select id="uc-m-tz" class="select">${tzOptions(s.tz)}</select></div>
        <div class="field full" id="uc-m-days-w"><label>Days</label><div class="uc-days">${DAYS.map((n, i) => `<label><input type="checkbox" class="uc-m-day" data-d="${i}" ${days.includes(i) ? "checked" : ""}>${n}</label>`).join("")}${recurToggle("uc-m-recur-i", weekly && o.recurring !== false, "uc-m-recur")}</div></div>
      </div>
      <div class="field"><label>What to update</label><div class="uc-m-opts">${OPTS.map(([k, t]) => `<label class="check"><input type="checkbox" class="uc-m-opt" data-k="${k}" ${o[k] ? "checked" : ""}><span>${t}</span></label>`).join("")}</div></div>
      <div class="field"><label>Pro plugin / theme zips <span class="muted">(optional)</span></label>
        <div class="dropzone uc-m-drop" id="uc-m-drop"><input type="file" id="uc-m-file" accept=".zip" multiple hidden />
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M12 16V4m0 0L8 8m4-4 4 4"/><path d="M4 16v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2"/></svg>
          <span class="dz-title">Zips</span><span class="dz-sub">drop here, or</span>
          <button type="button" class="btn btn-xs btn-blue mt-xs" id="uc-m-pick">Choose from computer</button></div>
        <div class="uc-files" id="uc-m-files"></div></div>
      <p class="muted">${zipIds().length ? zipIds().length + " zip(s) from the Run tab are added too. " : ""}A recurring schedule uses its pro zips on the next run only. It cannot be changed in the last 5 minutes before it starts.</p>
      </div><div class="modal-f"><button class="btn" data-x="cancel">Cancel</button><button class="btn btn-blue" data-x="ok">Save</button></div>`);
    const sync = () => { const w = q("#uc-m-kind").value === "weekly"; q("#uc-m-date-w").hidden = w; q("#uc-m-days-w").hidden = !w; };
    q("#uc-m-kind").onchange = sync; sync();
    const dz = q("#uc-m-drop"), fi = q("#uc-m-file");
    q("#uc-m-pick").onclick = (e) => { e.stopPropagation(); fi.click(); };
    dz.onclick = () => fi.click();
    fi.onchange = () => { mzUpload(fi.files); fi.value = ""; };
    ["dragenter", "dragover"].forEach(ev => dz.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.add("over"); }));
    ["dragleave", "drop"].forEach(ev => dz.addEventListener(ev, (e) => { e.preventDefault(); dz.classList.remove("over"); }));
    dz.addEventListener("drop", (e) => mzUpload(e.dataTransfer.files));
    q("#uc-m-files").onclick = async (e) => {
      const a = e.target.closest("[data-mz-allow]"), d = e.target.closest("[data-mz-drop]");
      if (a) { const r = await api(`/api/uc/upload/${a.dataset.mzAllow}/allow`, {}); if (r && r.ok) { MZ.items.forEach(f => { if (f.id === a.dataset.mzAllow) f.allowed = true; }); drawMz(); } else toast("Failed", (r && r.error) || "", "err"); }
      if (d) { await api(`/api/uc/upload/${d.dataset.mzDrop}`, null, "DELETE"); MZ.items = MZ.items.filter(f => f.id !== d.dataset.mzDrop); drawMz(); }
    };
    q('#modal-box [data-x="cancel"]').onclick = () => { mzDropAll(); closeModal(); };
    q('#modal-box [data-x="ok"]').onclick = async () => {
      if (!TZSET.has(q("#uc-m-tz").value)) { toast("Timezone", "Pick a known timezone, for example Asia/Karachi.", "warn"); return; }
      const flags = {}; qa(".uc-m-opt").forEach(c => { flags[c.dataset.k] = c.checked; });
      const kind = q("#uc-m-kind").value, body = { kind, tz: q("#uc-m-tz").value, local_time: q("#uc-m-time").value, add_zip_ids: zipIds().concat(mzIds()), options: Object.assign({}, o, flags) };
      if (kind === "once") body.local_date = q("#uc-m-date").value;
      else { body.weekdays = qa(".uc-m-day").filter(c => c.checked).map(c => +c.dataset.d); body.recurring = q("#uc-m-recur").checked; }
      const r = await api(`/api/uc/schedule/${s.id}/reschedule`, body);
      if (!r.ok) { toast("Not changed", r.error, "err"); return; }
      MZ.items = []; closeModal(); toast("Rescheduled", "The server has the new time.", "ok");
      if (zipIds().length) { UC.uploads = { plugin: [], theme: [] }; renderUploads(); }
      UC.schedules = r.overview.schedules; renderSched();
    };
  }
  document.addEventListener("click", async (e) => {
    const b = e.target.closest && e.target.closest("[data-ucact]"); if (!b) return;
    const id = b.dataset.id, s = UC.schedules.find(x => x.id === id), act = b.dataset.ucact;
    const done = (r, msg) => { if (!r.ok) { toast("Failed", r.error, "err"); return; } toast(msg, "", "ok"); UC.schedules = r.overview.schedules; renderSched(); };
    if (act === "summary") { const run = await getRun(id); if (run) openSummary([id], String(run.server_name || "").split(" (")[0] + (run.result && run.result.finished ? " · " + new Date(run.result.finished * 1000).toLocaleString() : "")); else toast("Not found", "This run is not there any more.", "err"); }
    else if (act === "logs" && s) {
      b.disabled = true;
      try {
        const r = await api(`/api/uc/log/${encodeURIComponent(s.id)}`);
        if (!r || !r.ok) { toast("Could not load logs", r && r.error || "", "err"); return; }
        openModal(`<div class="sum-h"><h2>Saved console log</h2><div class="gen">${esc(s.server_name)}</div></div><div class="sum-body"><pre style="white-space:pre-wrap">${esc((r.lines || []).join("\n") || "No saved log lines found.")}</pre></div><div class="modal-f"><button class="btn" data-x="close">Close</button></div>`);
        q('#modal-box [data-x="close"]').onclick = closeModal;
      } finally { b.disabled = false; }
    }
    else if (act === "resched" && s) reschedModal(s);
    else if (act === "runnow") confirmDialog("Run now", `Start this on ${s.server_name} right now?`, async () => { done(await api(`/api/uc/schedule/${id}/run_now`, {}), "Started"); startPolling(); });
    else if (act === "cancel") confirmDialog("Cancel schedule", "The server will not run it. You can still delete it later.", async () => done(await api(`/api/uc/schedule/${id}/cancel`, {}), "Cancelled"));
    else if (act === "skipreboot") { try { localStorage.setItem("uc_skip_reboot_" + id, "1"); } catch (e) { /* private mode */ } renderSched(); }
    else if (act === "reboot") confirmDialog("Reboot Server & LiteSpeed", `Reboot ${s.server_name} gracefully in about a minute and restart LiteSpeed? Every site on it is down for a moment.`, async () => done(await api(`/api/uc/schedule/${id}/reboot`, {}), "Reboot requested"), true);
    else if (act === "trash") confirmDialog("Trash pro zips", "Delete the zip files this schedule holds on the server?", async () => done(await api(`/api/uc/schedule/${id}/trash_zips`, {}), "Zips deleted"), true);
    else if (act === "delete") confirmDialog("Delete schedule", "Removes it from the server together with its zips. The run history stays in Summary only while the schedule exists.", async () => done(await api(`/api/uc/schedule/${id}`, null, "DELETE"), "Deleted"), true);
  });

  /* ----------------------------------------------------------------------------- available updates (what a check found) */
  // kept in this browser (per account) until "Clear list" or a newer check: which server, the picked sites, a cleared result
  const LSK = (k) => "uc_cr_" + (typeof PAGE_USER !== "undefined" ? PAGE_USER : "") + "_" + k;
  const LS = {
    get(k, d) { try { const v = localStorage.getItem(LSK(k)); return v ? JSON.parse(v) : d; } catch (e) { return d; } },
    set(k, v) { try { localStorage.setItem(LSK(k), JSON.stringify(v)); } catch (e) { /* private mode: only for this visit */ } } };
  const CR = { patches: {}, server: LS.get("server", ""), type: "", upd: "ALL", text: "", runs: {}, pick: {}, rows: [], hidden: LS.get("hidden", {}) };
  Object.entries(LS.get("picks", {})).forEach(([k, v]) => { if (Array.isArray(v)) CR.pick[k] = new Set(v); });
  function savePicks() { const o = {}; Object.keys(CR.pick).forEach(k => { if (CR.pick[k].size) o[k] = Array.from(CR.pick[k]); }); LS.set("picks", o); }
  const TYPES = [["plugin", "wp_plugins"], ["theme", "wp_themes"], ["core", "wp_core"], ["wc_db", "wc_db"]];
  const TYPE_LABEL = { plugin: "Plugins", theme: "Themes", core: "Core", wc_db: "WooCommerce DB" };
  function latestChecks() {            // the newest finished check of each server
    const by = {};
    UC.schedules.filter(s => s.kind === "instant" && s.options && s.options.dry_run && !s.options.ops && s.last_run_id && s.last_status === "DRY_RUN")
      .forEach(s => { const c = by[s.server_id]; if (!c || (s.last_finished || 0) > (c.last_finished || 0)) by[s.server_id] = s; });
    Object.keys(by).forEach(id => { if (CR.hidden[id] && CR.hidden[id] === by[id].last_run_id) delete by[id]; });   // cleared until a newer check
    return by;
  }
  const picks = (sid) => CR.pick[sid] || (CR.pick[sid] = new Set());
  function domainsFor(sid) { const p = CR.pick[sid]; return p && p.size ? Array.from(p) : null; }
  function siteDomains(t) { const o = {}; t.forEach(s => { const d = domainsFor(s.id); if (d) o[s.id] = d; }); return o; }
  function scopeText(t) {
    return t.map(s => { const d = domainsFor(s.id); return s.name + " (" + (d ? (d.length <= 3 ? d.join(", ") : d.length + " picked sites") : "ALL sites") + ")"; }).join(", ");
  }
  async function renderAvail() {
    const by = latestChecks(), ids = Object.keys(by), sel = q("#uc-cr-server");
    if (!sel) return;
    if (!ids.length) {
      sel.innerHTML = '<option value="">No check yet</option>'; q("#uc-cr-info").textContent = ""; q("#uc-cr-srvbox").hidden = true;
      q("#uc-cr-table tbody").innerHTML = '<tr class="empty-row"><td colspan="7">No check yet.</td></tr>';
      q("#uc-cr-note").textContent = 'Tick a server and what to look for, then press "Check What Is Available". The sites show up here.';
      q("#uc-cr-count").textContent = "0 selected"; ["#uc-cr-n-with", "#uc-cr-n-without"].forEach(x => { q(x).textContent = "0"; });
      q("#uc-cr-type-g").hidden = true; q("#uc-cr-tools").hidden = true; q("#uc-cr-items-wrap").hidden = true; q("#uc-cr-sites-wrap").hidden = false; q(".uc-cr-pickbar").hidden = false;
      return;
    }
    if (!CR.server || !by[CR.server]) CR.server = ids[0];
    sel.innerHTML = ids.map(id => `<option value="${esc(id)}"${id === CR.server ? " selected" : ""}>${esc(by[id].server_name)}</option>`).join("");
    const s = by[CR.server];
    let run = CR.runs[s.last_run_id];
    if (!run) {
      const r = await api("/api/uc/run/" + s.last_run_id);
      if (!r || !r.ok) { q("#uc-cr-note").textContent = "Could not read the check result: " + ((r && r.error) || "no answer"); return; }
      run = CR.runs[s.last_run_id] = r.run;
    }
    await loadPatches(s);
    drawAvail(s, run);
  }
  // Installs / activations / deactivations / uninstalls made AFTER the check are laid over it, so the list tells the truth
  // without a new check (a new check replaces all of it with what the sites really say).
  async function loadPatches(s) {
    const mine = UC.schedules.filter(x => x.server_id === s.server_id && x.kind === "instant" && x.options && x.options.ops && x.last_run_id && x.status === "DONE" && (x.last_finished || 0) > (s.last_finished || 0))
      .sort((a, b) => (a.last_finished || 0) - (b.last_finished || 0)), out = [];
    for (const x of mine) {
      let r = CR.runs[x.last_run_id];
      if (!r) { const a = await api("/api/uc/run/" + x.last_run_id); if (a && a.ok) r = CR.runs[x.last_run_id] = a.run; }
      if (r) out.push({ ops: x.options.ops, result: r.result || {} });
    }
    CR.patches[s.last_run_id] = out;
  }
  function patchedSites(sites, patches) {
    if (!patches.length) return sites || [];
    const out = JSON.parse(JSON.stringify(sites || []));
    patches.forEach(pt => (pt.result.sites || []).forEach(ps => {
      const site = out.find(x => x.domain === ps.domain); if (!site) return;
      site.items = site.items || [];
      (ps.items || []).forEach(i => {
        if (i.status !== "UPDATED" && i.status !== "ALREADY_UP_TO_DATE") return;
        const kind = i.type || pt.ops.kind, act = pt.ops.action, cur = site.items.find(y => y.type === kind && y.slug === i.slug);
        if (act === "install" && i.status === "UPDATED") {
          if (cur) site.items.splice(site.items.indexOf(cur), 1);
          site.items.push({ type: kind, slug: i.slug, name: i.slug, title: i.title || i.slug, from: i.to || "", to: "", status: "ALREADY_UP_TO_DATE", source: "", detail: "", active: i.active !== undefined ? i.active : /activated/.test(i.detail || "") });
        } else if (act === "uninstall" && i.status === "UPDATED" && cur) site.items.splice(site.items.indexOf(cur), 1);
        else if (act === "activate" && cur) { if (kind === "theme") site.items.forEach(y => { if (y.type === "theme") y.active = false; }); cur.active = true; }
        else if (act === "deactivate" && cur) cur.active = false;
      });
    }));
    return out;
  }
  function drawAvail(s, run) {
    const res = run.result || {}, o = s.options || {}, shown = TYPES.filter(t => o[t[1]]).map(t => t[0]);
    const patches = CR.patches[s.last_run_id] || [];
    q("#uc-cr-info").textContent = "checked " + (res.finished ? new Date(res.finished * 1000).toLocaleString() : "-") + (patches.length ? " · plus " + patches.length + " change(s) made since (run a new check to confirm)" : "");
    qa("#uc-cr-table [data-uc-col]").forEach(th => { th.hidden = !shown.includes(th.dataset.ucCol); });
    const srv = (res.sites || []).find(x => x.domain === "(server)"), box = q("#uc-cr-srvbox");
    box.hidden = !srv;
    box.innerHTML = srv ? '<b>Server updates</b>' + srv.items.map(i => `<div class="uc-cr-srv"><span>${esc(i.name || i.type)}</span><span title="${esc((i.from || "") + (i.to ? " → " + i.to : "") + "  " + (i.detail || ""))}">${i.available
      ? `<b>${esc(i.from || "")}${i.to ? " → " + esc(i.to) : ""}</b> <span class="muted">${esc((i.detail || "").replace("update available (dry run): ", "").slice(0, 160))}</span>`
      : `<span class="muted">${esc(i.status === "ALREADY_UP_TO_DATE" ? "up to date" : (i.detail || i.status))}</span>`}</span></div>`).join("") : "";
    CR.rows = patchedSites(res.sites, patches).filter(x => x.domain !== "(server)").map(x => Object.assign({}, x, {
      state: x.suspended || /suspended/i.test(x.note || "") ? "SUSPENDED" : (x.note ? "BROKEN" : "ACTIVE"),
      upd: (x.items || []).filter(i => (i.available || i.outdated) && shown.includes(i.type)) }));
    spSync();                                       // an open site popup follows the new state
    const kinds = ["plugin", "theme", "core"].filter(k => shown.includes(k));        // the filter follows what the check looked at
    if (CR.type && !kinds.includes(CR.type)) CR.type = "";
    const view = CR.type;
    q("#uc-cr-type-g").hidden = !kinds.length;
    qa("[data-uc-cr-type]").forEach(b => { b.hidden = !kinds.includes(b.dataset.ucCrType); b.classList.toggle("active", b.dataset.ucCrType === view); });
    q("#uc-cr-sites-wrap").hidden = !!view; q("#uc-cr-items-wrap").hidden = !view;
    q("#uc-cr-tools").hidden = !(view === "plugin" || view === "theme");
    q(".uc-cr-pickbar").hidden = !!view;               // the site buttons only belong to the Sites list
    if (view) { drawItems(view); return; }
    IT.view = "";
    const p = picks(CR.server), rows = CR.rows;
    const ok = (x) => {
      if (CR.upd === "WITH" && !x.upd.length) return false;
      if (CR.upd === "WITHOUT" && x.upd.length) return false;
      const t = CR.text.trim().toLowerCase();
      return !t || x.domain.toLowerCase().includes(t) || (x.user || "").toLowerCase().includes(t) || x.upd.some(i => i.slug.toLowerCase().includes(t));
    };
    q("#uc-cr-n-with").textContent = rows.filter(x => x.upd.length).length; q("#uc-cr-n-without").textContent = rows.filter(x => !x.upd.length).length;
    const cell = (x, type) => {
      if (x.state !== "ACTIVE") return '<span class="muted">-</span>';
      const a = x.upd.filter(i => i.type === type), prem = (x.items || []).filter(i => i.type === type && i.source === "premium" && i.status === "SKIPPED"), cust = (x.items || []).filter(i => i.type === type && i.source === "custom");
      const lines = a.map(i => type === "wc_db" ? "<div><b>needs update</b></div>"
        : `<div class="uc-cr-line" title="${esc(i.detail || "")}"><b>${esc(type === "core" ? "WordPress" : i.slug)}</b> ${esc(i.from || "")} → ${esc(i.to || "")} ${pillUC("AVAILABLE", isPro(i))}</div>`).join("");
      if (CR.upd === "WITH") return a.length ? a.map(i => type === "wc_db" ? "<div><b>needs update</b></div>"
        : `<div class="uc-cr-line" title="${esc(i.detail || "")}"><b>${esc(type === "core" ? "WordPress" : i.slug)}</b> ${esc(i.from || "")} → ${esc(i.to || "")} ${pillUC("AVAILABLE", isPro(i))}</div>`).join("") : '<span class="muted">-</span>';
      const nm = (l) => l.slice(0, 4).map(i => i.slug).join(", ") + (l.length > 4 ? " +" + (l.length - 4) : "");
      const pr = (cust.length ? `<div class="muted" title="${esc(cust.map(i => i.slug + " " + i.from).join("\n"))}">custom, skipped: ${esc(nm(cust))}</div>` : "");
      if (!lines && type === "wc_db" && (x.items || []).some(i => i.type === "wc_db" && i.status === "SKIPPED")) return '<span class="muted">no WooCommerce</span>';
      return (lines || '<span class="muted">up to date</span>') + pr;
    };
    const list = rows.filter(ok);
    q("#uc-cr-table tbody").innerHTML = list.length ? list.map(x => `<tr${x.upd.length ? ' class="uc-cr-has"' : ""}>
      <td class="chk"><input type="checkbox" class="uc-cr-chk" data-d="${esc(x.domain)}" ${p.has(x.domain) ? "checked" : ""} ${x.state !== "ACTIVE" ? "disabled" : ""}></td>
      <td class="uc-cr-site" data-d="${esc(x.domain)}" title="Click to see its plugins and themes"><b>${esc(x.domain)}</b><div class="muted">${esc(x.user || "")}</div></td>
      <td data-label="Account">${x.state === "SUSPENDED" ? '<span class="pill SKIPPED">Suspended</span>' : (x.state === "BROKEN" ? `<span class="pill FAILED" title="${esc(x.note)}">Not working</span><div class="muted">${esc((x.note || "").slice(0, 90))}</div>` : '<span class="pill SUCCESS">Active</span>')}</td>
      ${shown.map(t => `<td data-label="${TYPE_LABEL[t]}">${cell(x, t)}</td>`).join("")}</tr>`).join("")
      : '<tr class="empty-row"><td colspan="7">No site matches the filter.</td></tr>';
    pickInfo();
  }
  function pickInfo() {
    const p = picks(CR.server), srvName = (UC.servers.find(v => v.id === CR.server) || {}).name || "";
    q("#uc-cr-count").textContent = p.size + " selected";
    const shownActive = qa("#uc-cr-table .uc-cr-chk").filter(c => !c.disabled);
    q("#uc-cr-all").checked = shownActive.length > 0 && shownActive.every(c => c.checked);
    q("#uc-cr-note").textContent = p.size
      ? `${p.size} site(s) picked on ${srvName}. "Update Now" and "Create Schedule" will work only on these sites of ${srvName}.`
      : `Nothing picked: "Update Now" and "Create Schedule" work on every site of the ticked servers. Tick sites here to limit them.`;
  }
  function redraw() { const s = latestChecks()[CR.server]; if (s && CR.runs[s.last_run_id]) drawAvail(s, CR.runs[s.last_run_id]); }
  q("#uc-cr-refresh").addEventListener("click", async () => {
    const b = q("#uc-cr-refresh"); b.disabled = true;
    try { const r = await refresh(true); if (r && r.ok) toast("Refreshed", "The newest results were loaded from the servers.", "ok"); } finally { b.disabled = false; }
  });
  q("#uc-cr-server").addEventListener("change", (e) => { CR.server = e.target.value; LS.set("server", CR.server); renderAvail(); });
  q("#uc-cr-clear").addEventListener("click", () => {
    const s = latestChecks()[CR.server]; if (!s) return;
    CR.hidden[CR.server] = s.last_run_id; LS.set("hidden", CR.hidden);
    delete CR.pick[CR.server]; savePicks();
    toast("List cleared", "The next check fills it again. The result stays under Schedules & results.", "ok");
    ucLog(s.server_name + ": Available updates list cleared.");
    CR.server = ""; renderAvail();
  });
  qa("[data-uc-cr-upd]").forEach(b => b.addEventListener("click", () => { CR.upd = b.dataset.ucCrUpd; qa("[data-uc-cr-upd]").forEach(x => x.classList.toggle("active", x === b)); redraw(); }));
  q("#uc-cr-q").addEventListener("input", (e) => { CR.text = e.target.value; redraw(); });
  qa("[data-uc-cr]").forEach(b => b.addEventListener("click", () => {
    const p = picks(CR.server);
    if (b.dataset.ucCr === "none") p.clear();
    else (CR.type === "core" ? IT.domains : qa("#uc-cr-table .uc-cr-chk").filter(c => !c.disabled).map(c => c.dataset.d)).forEach(d => p.add(d));
    savePicks(); redraw();
  }));
  document.addEventListener("change", (e) => {
    const c = e.target;
    if (c.classList && c.classList.contains("uc-cr-chk")) { c.checked ? picks(CR.server).add(c.dataset.d) : picks(CR.server).delete(c.dataset.d); savePicks(); pickInfo(); }
    else if (c.id === "uc-cr-all") { qa("#uc-cr-table .uc-cr-chk").filter(x => !x.disabled).forEach(x => { c.checked ? picks(CR.server).add(x.dataset.d) : picks(CR.server).delete(x.dataset.d); }); savePicks(); redraw(); }
  });

  /* ----------------------------------------------------------------------------- plugin / theme / core lists (like WP Toolkit) */
  // One row per plugin or theme VERSION (or per WordPress version) with the sites it is installed at, built from the items of the
  // last check.  Plugin / theme rows carry the bulk buttons; core rows only pick sites for "Update Now" / "Create Schedule".
  const IT = { rows: [], list: [], sel: new Set(), view: "", domains: [] };
  const VERB = { install: "Install", activate: "Activate", deactivate: "Deactivate", uninstall: "Uninstall", update: "Update" };
  const isPro = (i) => !!(i.pro || i.source === "vendor updater" || i.source === "zip");
  const rowState = (r) => r.to ? "AVAILABLE" : (r.custom ? "CUSTOM" : "ALREADY_UP_TO_DATE");
  const siteMark = (kind, s) => kind === "plugin" ? (s.active === false ? ' <span class="uc-it-mark off">(inactive)</span>' : "") : (kind === "theme" ? (s.active === true ? ' <span class="uc-it-mark on">(active)</span>' : "") : "");
  function buildRows(kind) {
    const map = new Map();
    CR.rows.filter(x => x.state === "ACTIVE").forEach(x => (x.items || []).forEach(i => {
      if (i.type !== kind || !i.slug || i.slug === "*") return;
      const ver = i.from || (kind === "core" ? x.wp : "") || "", key = kind + "|" + i.slug + "|" + ver;
      let r = map.get(key);
      if (!r) { r = { key, slug: i.slug, title: kind === "core" ? "WordPress" : (i.title || i.slug), version: ver, pro: false, to: "", detail: "", custom: false, sites: [] }; map.set(key, r); }
      if (isPro(i)) r.pro = true;
      if ((i.available || i.outdated) && i.to) { r.to = i.to; r.detail = i.detail || ""; }
      if (i.status === "SKIPPED" && i.source === "custom") r.custom = true;
      if (!r.sites.some(s => s.domain === x.domain)) r.sites.push({ domain: x.domain, active: i.active });
    }));
    return Array.from(map.values()).sort((a, b) => a.title.toLowerCase().localeCompare(b.title.toLowerCase()) || a.version.localeCompare(b.version, undefined, { numeric: true }));
  }
  function drawItems(view) {
    IT.view = view; IT.rows = buildRows(view);
    const t = CR.text.trim().toLowerCase();
    IT.list = IT.rows.filter(r => {
      if (CR.upd === "WITH" && !r.to) return false;
      if (CR.upd === "WITHOUT" && r.to) return false;
      return !t || r.title.toLowerCase().includes(t) || r.slug.toLowerCase().includes(t) || r.sites.some(s => s.domain.toLowerCase().includes(t));
    });
    IT.domains = Array.from(new Set([].concat(...IT.list.map(r => r.sites.map(s => s.domain)))));
    const keys = new Set(IT.rows.map(r => r.key)); Array.from(IT.sel).forEach(k => { if (!keys.has(k)) IT.sel.delete(k); });
    q("#uc-cr-n-with").textContent = IT.rows.filter(r => r.to).length; q("#uc-cr-n-without").textContent = IT.rows.filter(r => !r.to).length;
    q("#uc-items-h-name").textContent = view === "core" ? "WordPress version" : "Name";
    q("#uc-items-h-act").hidden = view !== "theme";
    q("#uc-tool-upload").textContent = view === "theme" ? "Upload Theme" : "Upload Plugin";
    qa('[data-uc-tool="activate"], [data-uc-tool="deactivate"]').forEach(b => { b.hidden = view === "theme"; });   // a theme has its own Activate link per row
    const p = picks(CR.server), checked = (r) => view === "core" ? r.sites.every(s => p.has(s.domain)) : IT.sel.has(r.key);
    q("#uc-cr-items tbody").innerHTML = IT.list.length ? IT.list.map(r => `<tr>
      <td class="chk"><input type="checkbox" class="uc-it-chk" data-k="${esc(r.key)}" ${checked(r) ? "checked" : ""}></td>
      <td><div class="uc-it-name"><b>${esc(r.title)}</b> ${esc(r.version)}</div>
        ${view === "core" ? "" : `<div class="muted">${esc(r.slug)}</div>`}
        <div class="uc-it-pill">${pillUC(rowState(r), r.pro)}</div>
        ${r.to ? `<div class="uc-it-warn" title="${esc(r.detail)}">&#9888; A new version is available. ${view === "core" ? `<b>${esc(r.to)}</b>` : `<a href="#" data-uc-upone="${esc(r.key)}">[Update to version ${esc(r.to)}]</a>`}${r.pro ? ' <span class="muted">(pro)</span>' : ""}</div>` : ""}</td>
      <td class="uc-it-sites" data-label="Installed at">${r.sites.map(s => `<a href="https://${esc(s.domain)}/" target="_blank" rel="noopener">${esc(s.domain)}</a>${siteMark(view, s)}`).join(", ")}</td>
      ${view === "theme" ? `<td class="uc-it-act"><a href="#" data-uc-actone="${esc(r.key)}">Activate</a></td>` : ""}</tr>`).join("")
      : `<tr class="empty-row"><td colspan="${view === "theme" ? 4 : 3}">Nothing matches the filter.</td></tr>`;
    itemInfo();
  }
  function itemInfo() {
    const p = picks(CR.server);
    if (IT.view === "core") {
      q("#uc-items-all").checked = IT.list.length > 0 && IT.list.every(r => r.sites.every(s => p.has(s.domain)));
      pickInfo();
    } else {
      q("#uc-items-all").checked = IT.list.length > 0 && IT.list.every(r => IT.sel.has(r.key));
      q("#uc-tool-count").textContent = IT.sel.size + " selected";
      qa("[data-uc-tool]").forEach(b => { if (!["install", "upload"].includes(b.dataset.ucTool)) b.disabled = !IT.sel.size; });
    }
  }
  document.addEventListener("change", (e) => {
    const c = e.target;
    if (c.classList && c.classList.contains("uc-it-chk")) {
      const r = IT.list.find(x => x.key === c.dataset.k); if (!r) return;
      if (IT.view === "core") { r.sites.forEach(s => { c.checked ? picks(CR.server).add(s.domain) : picks(CR.server).delete(s.domain); }); savePicks(); }
      else c.checked ? IT.sel.add(r.key) : IT.sel.delete(r.key);
      itemInfo();
    } else if (c.id === "uc-items-all") {
      IT.list.forEach(r => {
        if (IT.view === "core") r.sites.forEach(s => { c.checked ? picks(CR.server).add(s.domain) : picks(CR.server).delete(s.domain); });
        else c.checked ? IT.sel.add(r.key) : IT.sel.delete(r.key);
      });
      if (IT.view === "core") savePicks();
      redraw();
    }
  });
  qa("[data-uc-cr-type]").forEach(b => b.addEventListener("click", () => { CR.type = CR.type === b.dataset.ucCrType ? "" : b.dataset.ucCrType; IT.sel.clear(); redraw(); }));

  /* what the buttons do */
  const rowByKey = (k) => IT.rows.find(r => r.key === k);
  const targetsOf = (rows) => { const m = new Map(); rows.forEach(r => { const set = m.get(r.slug) || new Set(); r.sites.forEach(s => set.add(s.domain)); m.set(r.slug, set); }); return Array.from(m, ([slug, set]) => ({ slug, sites: Array.from(set) })); };
  /* One task at a time runs on a server, but you can keep clicking: every action from the lists and the site popup is put in a queue
     and starts by itself when the one before it has finished.  (The queue lives in this page: do not close it while things wait.) */
  const QU = { items: [], pumping: false };
  const qKeys = () => new Set([].concat(...QU.items.map(x => x.keys)));
  function enqueue(label, keys, fn) {
    return new Promise((resolve) => {
      QU.items.push({ label, keys: keys || [], fn, resolve });
      if (spBusy() || QU.pumping || QU.items.length > 1) {
        const n = QU.items.length;
        toast("Queued", `${label}: starts when the running task has finished (${n} waiting).`, "ok"); ucLog("Queued: " + label + " (" + n + " waiting)");
        spDraw();
      }
      qPump();
    });
  }
  async function qPump() {
    if (QU.pumping || !QU.items.length || spBusy()) return;
    QU.pumping = true;
    const it = QU.items.shift();
    spDraw();
    try { await it.fn(); } catch (e) { ucLog("Could not start " + it.label + ": " + e, "ERROR"); toast("Not started", String(e), "err"); }
    QU.pumping = false;
    it.resolve();
    if (!spBusy()) { spSync(); qPump(); }       // it did not start, or it was over at once: the next one may go
  }
  function bulk(action, kind, tg, extra, keys) {
    const doms = new Set([].concat(...tg.map(t => t.sites)));
    return enqueue(VERB[action] + " " + tg.map(t => t.slug).slice(0, 3).join(", ") + (tg.length > 3 ? " +" + (tg.length - 3) : "") + " on " + doms.size + " site(s)", keys, () => bulkNow(action, kind, tg, extra));
  }
  async function bulkNow(action, kind, tg, extra) {
    const doms = Array.from(new Set([].concat(...tg.map(t => t.sites)))), o = options();
    const r = await runOp(VERB[action] + " " + kind + "s on " + doms.length + " site(s) ...", "/api/uc/ops", {
      server_id: CR.server, domains: doms, zip_ids: (extra && extra.zipIds) || [],
      ops: { action, kind, items: tg.map(t => ({ slug: t.slug, source: t.source || "wporg", sites: t.sites })) },
      options: { activate: !!(extra && extra.activate), parallel: o.parallel, emails: o.emails, auto_cleanup: o.auto_cleanup } });
    if (r && r.ok) {
      UC.schedules = r.overview.schedules; UC.now = r.overview.now;
      ucLog(VERB[action] + " " + kind + "s: started on the server. Run a new check afterwards to refresh this list.", "SUCCESS");
      toast("Started", "The server is working on it. You can close this page.", "ok"); afterStart();
    }
  }
  function confirmBulk(action, kind, rows) {
    const tg = targetsOf(rows), n = new Set([].concat(...tg.map(t => t.sites))).size, names = tg.map(t => t.slug).join(", ");
    const more = action === "uninstall" ? " This deletes the files from every one of those sites (the data in the database stays). A copy is kept until each site has been checked."
      : (action === "activate" && kind === "theme" ? " Each of those sites switches to this theme." : "");
    confirmDialog(VERB[action] + " " + kind + (tg.length > 1 ? "s" : ""), `${VERB[action]} ${names} on ${n} site(s)?${more}`, () => bulk(action, kind, tg), action === "uninstall" || (action === "activate" && kind === "theme"));
  }
  function updateRows(rows, kind) {
    const up = rows.filter(r => r.to);
    if (!up.length) { toast("Nothing to update", "None of the chosen " + kind + "s has an update.", "warn"); return; }
    const slugs = Array.from(new Set(up.map(r => r.slug))), doms = Array.from(new Set([].concat(...up.map(r => r.sites.map(s => s.domain)))));
    confirmDialog("Update " + kind + "s", `Update ${slugs.join(", ")} on ${doms.length} site(s) now? Nothing else on those sites is touched. This changes live sites.`, () => startUpdate(kind, slugs, doms));
  }
  function startUpdate(kind, slugs, doms, keys) {
    return enqueue("Update " + slugs.slice(0, 3).join(", ") + (slugs.length > 3 ? " +" + (slugs.length - 3) : "") + " on " + doms.length + " site(s)", keys, () => startUpdateNow(kind, slugs, doms));
  }
  async function startUpdateNow(kind, slugs, doms) {
    const o = options();
    const r = await runOp("Updating " + slugs.join(", ") + " ...", "/api/uc/instant", { server_ids: [CR.server], dry: false, zip_ids: [], site_domains: { [CR.server]: doms },
      options: { wp_plugins: kind === "plugin", wp_themes: kind === "theme", only: { [kind]: slugs }, auto_cleanup: o.auto_cleanup, parallel: o.parallel, emails: o.emails } });
    if (reportResults(r, "Update started")) { ucLog("Update on " + doms.length + " site(s). Run a new check afterwards to refresh this list."); afterStart(); }
  }
  function toolAction(name) {
    const kind = IT.view, rows = IT.rows.filter(r => IT.sel.has(r.key));
    if (name === "install") { INS.items = []; return openInstall(kind); }
    if (name === "upload") return q("#uc-tool-file").click();
    if (!rows.length) { toast("Select first", "Tick at least one " + kind + " in the list.", "warn"); return; }
    if (name === "update") return updateRows(rows, kind);
    confirmBulk(name, kind, rows);
  }
  document.addEventListener("click", (e) => {
    const t = e.target.closest && e.target.closest("[data-uc-tool]");
    if (t) { toolAction(t.dataset.ucTool); return; }
    const one = e.target.closest && e.target.closest("[data-uc-upone]");
    if (one) { e.preventDefault(); const r = rowByKey(one.dataset.ucUpone); if (r) updateRows([r], IT.view); return; }
    const act = e.target.closest && e.target.closest("[data-uc-actone]");
    if (act) { e.preventDefault(); const r = rowByKey(act.dataset.ucActone); if (r) confirmBulk("activate", IT.view, [r]); }
  });

  /* Install / Upload: search wordpress.org or take a zip, choose the sites, install */
  const INS = { kind: "plugin", items: [], sel: new Set(), sites: [] };
  const byId = (id) => document.getElementById(id);
  function drawInsChosen() {
    byId("uc-ins-chosen").innerHTML = INS.items.length ? INS.items.map((i, n) => `<span class="pill UNCHANGED" title="${esc(i.source === "zip" ? "from your zip " + (i.version || "") : "from wordpress.org")}">${esc(i.name || i.slug)} <b>${esc(i.slug)}</b>${i.source === "zip" ? " (zip)" : ""}${i.flagged ? ` <a href="#" data-ins-allow="${n}">Allow anyway</a>` : ""} <a href="#" data-ins-rm="${n}">remove</a></span>`).join(" ") : '<span class="muted">Nothing chosen yet.</span>';
  }
  function drawInsSites() {
    const t = (byId("uc-ins-sq").value || "").trim().toLowerCase(), list = INS.sites.filter(d => !t || d.includes(t));
    byId("uc-ins-sites").innerHTML = list.length ? list.map(d => `<label class="check"><input type="checkbox" data-ins-site="${esc(d)}" ${INS.sel.has(d) ? "checked" : ""}><span>${esc(d)}</span></label>`).join("") : '<span class="muted">No site.</span>';
    byId("uc-ins-n").textContent = INS.sel.size + " of " + INS.sites.length + " selected";
  }
  /* The zips kept in the tool: they stay after an install (like in WP Toolkit) until you press Remove, so the same zip can go to more sites later. */
  INS.lib = [];
  function drawInsLib() {
    const el = byId("uc-ins-lib"); if (!el) return;
    const lib = INS.lib.filter(f => f.type === INS.kind);
    el.innerHTML = lib.length ? `<b class="muted">Your uploaded ${INS.kind} zips</b>` + lib.map(f => {
      const chosen = INS.items.some(i => i.zid === f.id), flagged = f.blocked && !f.allowed;
      return `<div class="ws-res"><div><b>${esc(f.name || f.slug)}</b> <span class="muted">${esc(f.slug)} ${esc(f.version)} · ${((f.size || 0) / 1048576).toFixed(1)} MB</span>${flagged ? '<div class="muted">Malware scan flagged this zip.</div>' : ""}</div>
        <div class="row-gap"><button class="btn btn-xs btn-blue" data-lib-add="${esc(f.id)}" type="button" ${chosen ? "disabled" : ""}>${chosen ? "Chosen" : "Install"}</button><button class="btn btn-xs danger-text" data-lib-rm="${esc(f.id)}" type="button">Remove</button></div></div>`;
    }).join("") : "";
  }
  async function loadInsLib() {
    const r = await api("/api/uc/uploads?kind=" + INS.kind);
    if (r && r.ok) { INS.lib = r.files || []; drawInsLib(); }
  }
  function insFromZip(f) {
    if (INS.items.some(i => i.zid === f.id)) return;
    INS.items.push({ slug: f.slug, name: f.name, source: "zip", version: f.version, zid: f.id, flagged: !!(f.blocked && !f.allowed) });
  }
  function openInstall(kind) {
    INS.kind = kind;
    INS.sites = CR.rows.filter(x => x.state === "ACTIVE").map(x => x.domain).sort();
    INS.sel = new Set(Array.from(picks(CR.server)).filter(d => INS.sites.includes(d)));
    const isTheme = kind === "theme";
    openModal(`<div class="modal-h"><h2>Install ${kind}</h2><p>Search the wordpress.org ${kind} directory or upload a ${kind} zip, choose the sites, then install. The server does the work.</p></div>
      <div class="uc-ins">
        <div class="uc-ins-box"><b>1. What to install</b>
          <div class="row-gap wrap"><input id="uc-ins-q" class="input sm-input" placeholder="${isTheme ? "search themes on wordpress.org, e.g. astra, kadence" : "search plugins on wordpress.org, e.g. yoast, litespeed"}" style="flex:1; min-width:170px"><button class="btn btn-sm btn-purple" id="uc-ins-search" type="button">Search ${kind}s</button><button class="btn btn-sm" id="uc-ins-zip" type="button">Upload ${kind} zip</button></div>
          <div class="uc-ins-up" id="uc-ins-up" style="display:none"><span class="muted" id="uc-ins-upt"></span><div class="bar"><div class="bar-fill" id="uc-ins-upf"></div></div></div>
          <div class="uc-ins-list" id="uc-ins-results"></div>
          <div class="uc-ins-lib" id="uc-ins-lib"></div>
          <div class="uc-ins-chosen" id="uc-ins-chosen"></div></div>
        <div class="uc-ins-box"><b>2. Sites</b> <span class="muted" id="uc-ins-n"></span>
          <div class="row-gap wrap"><input id="uc-ins-sq" class="input sm-input" placeholder="filter sites" style="flex:1; min-width:150px"><button class="btn btn-xs" id="uc-ins-sall" type="button">Select shown</button><button class="btn btn-xs" id="uc-ins-snone" type="button">Clear</button></div>
          <div class="uc-ins-sites" id="uc-ins-sites"></div></div>
        <label class="check"><input type="checkbox" id="uc-ins-activate"><span><b>Activate after installing</b></span></label>
      </div>
      <div class="modal-f"><button class="btn" data-x="cancel" type="button">Cancel</button><button class="btn btn-blue" id="uc-ins-go" type="button">Install</button></div>`);
    byId("modal-box").classList.add("lg");
    drawInsChosen(); drawInsSites(); drawInsLib(); loadInsLib();
    byId("modal-box").querySelector('[data-x="cancel"]').onclick = () => { INS.items = []; closeModal(); };
    byId("uc-ins-lib").onclick = (e) => {
      const add = e.target.closest("[data-lib-add]"), rm = e.target.closest("[data-lib-rm]");
      if (add) { const f = INS.lib.find(x => x.id === add.dataset.libAdd); if (f) { insFromZip(f); drawInsChosen(); drawInsLib(); } }
      if (rm) {
        const f = INS.lib.find(x => x.id === rm.dataset.libRm); if (!f) return;
        api("/api/uc/upload/" + f.id, null, "DELETE").then(r => {
          if (r && r.ok === false) { toast("Failed", r.error || "", "err"); return; }
          INS.lib = INS.lib.filter(x => x.id !== f.id); INS.items = INS.items.filter(i => i.zid !== f.id); drawInsLib(); drawInsChosen();
          const n = (r && r.servers_cleaned) || 0;
          toast("Zip removed", f.file + (n ? " - also deleted from " + n + " server run(s)." : "."), "ok");
          ((r && r.notes) || []).forEach(m => { toast("Not removed everywhere", m, "warn"); ucLog(m, "WARN"); });
          if (n) refresh(false);          // the Pro zips column and the Trash button of those runs
        });
      }
    };
    byId("uc-ins-zip").onclick = () => q("#uc-tool-file").click();
    byId("uc-ins-q").onkeydown = (e) => { if (e.key === "Enter") byId("uc-ins-search").click(); };
    byId("uc-ins-search").onclick = async () => {
      const t = byId("uc-ins-q").value.trim(); if (t.length < 2) { toast("Search", "Type at least two letters.", "warn"); return; }
      byId("uc-ins-results").innerHTML = '<span class="muted">Searching...</span>';
      const r = await api(`/api/uc/wporg/search?kind=${INS.kind}&q=${encodeURIComponent(t)}`);
      if (!r || !r.ok) { byId("uc-ins-results").innerHTML = `<span class="muted">${esc((r && r.error) || "No answer.")}</span>`; return; }
      byId("uc-ins-results").innerHTML = r.results.length ? r.results.map(x => `<div class="ws-res"><div><b>${esc(x.name)}</b> <span class="muted">${esc(x.slug)} ${esc(x.version)} · ${(x.installs || 0).toLocaleString()}+ installs</span><div class="muted">${esc(x.short)}</div></div>
        <button class="btn btn-xs btn-blue" data-ins-add="${esc(x.slug)}" data-ins-name="${esc(x.name)}" type="button">Add</button></div>`).join("") : '<span class="muted">Nothing found.</span>';
    };
    byId("uc-ins-results").onclick = (e) => {
      const b = e.target.closest("[data-ins-add]"); if (!b) return;
      if (INS.items.some(i => i.slug === b.dataset.insAdd)) { toast("Already chosen", b.dataset.insAdd, "warn"); return; }
      INS.items.push({ slug: b.dataset.insAdd, name: b.dataset.insName, source: "wporg" }); drawInsChosen();
    };
    byId("uc-ins-chosen").onclick = (e) => {
      const rm = e.target.closest("[data-ins-rm]"), al = e.target.closest("[data-ins-allow]");
      if (rm) { e.preventDefault(); INS.items.splice(+rm.dataset.insRm, 1); drawInsChosen(); drawInsLib(); }      // only un-chooses it; the zip stays in "Your uploaded zips"
      if (al) { e.preventDefault(); const it = INS.items[+al.dataset.insAllow]; if (it) api(`/api/uc/upload/${it.zid}/allow`, {}).then(r => { if (r && r.ok) { it.flagged = false; INS.lib.forEach(f => { if (f.id === it.zid) f.allowed = true; }); drawInsChosen(); drawInsLib(); } else toast("Failed", (r && r.error) || "", "err"); }); }
    };
    byId("uc-ins-sq").oninput = drawInsSites;
    byId("uc-ins-sites").onchange = (e) => { const c = e.target; if (c.dataset.insSite) { c.checked ? INS.sel.add(c.dataset.insSite) : INS.sel.delete(c.dataset.insSite); byId("uc-ins-n").textContent = INS.sel.size + " of " + INS.sites.length + " selected"; } };
    byId("uc-ins-sall").onclick = () => { const t = (byId("uc-ins-sq").value || "").trim().toLowerCase(); INS.sites.filter(d => !t || d.includes(t)).forEach(d => INS.sel.add(d)); drawInsSites(); };
    byId("uc-ins-snone").onclick = () => { INS.sel.clear(); drawInsSites(); };
    byId("uc-ins-go").onclick = () => {
      if (!INS.items.length) { toast("Nothing chosen", "Search wordpress.org or upload a zip first.", "warn"); return; }
      if (!INS.sel.size) { toast("Pick sites", "Tick at least one site.", "warn"); return; }
      if (INS.items.some(i => i.flagged)) { toast("Flagged zip", 'Remove the flagged zip or press "Allow anyway" on it.', "warn"); return; }
      const sites = Array.from(INS.sel), zipIds = INS.items.filter(i => i.source === "zip").map(i => i.zid), act = byId("uc-ins-activate").checked;
      const tg = INS.items.map(i => ({ slug: i.slug, source: i.source, sites }));
      INS.items = []; closeModal(); bulk("install", INS.kind, tg, { zipIds, activate: act });
    };
  }
  async function uploadZips(files) {
    const kind = IT.view, list = files.filter(f => /\.zip$/i.test(f.name));
    if (!list.length) { toast("Zip files only", "Choose .zip files.", "warn"); return; }
    const r = await postZips(list, true); if (!r) return;
    (r.errors || []).forEach(m => toast("Not accepted", m, "err"));
    for (const f of (r.files || [])) {
      if (f.type !== kind) { toast("Wrong type", `${f.file} is a ${f.type} zip, but this list is for ${kind}s.`, "warn"); await api("/api/uc/upload/" + f.id, null, "DELETE"); continue; }
      if (f.blocked) toast("Malware scan", `${f.file} was flagged (${(f.hits[0] || {}).rule}). It will not be used unless you press "Allow anyway" on it.`, "warn");
      INS.lib = INS.lib.filter(x => x.id !== f.id).concat([f]);
      INS.items.push({ slug: f.slug, name: f.name, source: "zip", version: f.version, zid: f.id, flagged: !!f.blocked });
    }
    if (byId("uc-ins-chosen")) { drawInsChosen(); drawInsLib(); } else openInstall(kind);       // "Upload Plugin" opens the dialog with the zip already chosen
  }
  q("#uc-tool-file").addEventListener("change", (e) => { const files = Array.from(e.target.files || []); e.target.value = ""; if (files.length) uploadZips(files); });

  /* ----------------------------------------------------------------------------- one site's plugins and themes
     Click a site in the Sites list: a popup with a Plugins and a Themes tab, built from what the last check found (plus the changes
     made since).  Every action (update, upload a zip, activate / deactivate) goes through the same server runs as the lists above, and
     the popup has its own progress bar that follows the page bar. */
  const SP = { domain: "", kind: "plugin", text: "", armed: "", working: false, upFor: null, armTimer: null };
  const WORK = new Map();                          // 'domain|kind|slug' -> what is being done to it (still in the queue or running)
  const wkey = (kind, slug, d) => (d || SP.domain) + "|" + kind + "|" + slug;
  const spEl = (id) => document.getElementById(id);
  const spRow = () => CR.rows.find(x => x.domain === SP.domain);
  const spItems = (kind) => { const seen = new Set(), x = spRow(); return ((x && x.items) || []).filter(i => i.type === kind && i.slug && i.slug !== "*" && !seen.has(i.slug) && seen.add(i.slug)); };
  const spHasUpd = (i) => !!((i.available || i.outdated) && i.to);
  const spBusy = () => OP.busy || activeRows().length > 0;
  function spBar(pct, text, busy) {                // the page bar calls this too, so the popup shows the same progress
    const w = spEl("uc-sp-prog"); if (!w) return;
    if (text) { SP.working = true; w.hidden = false; spEl("uc-sp-t").textContent = text; }
    const f = spEl("uc-sp-f"); f.parentElement.classList.toggle("busy", !!busy); f.style.width = busy ? "" : pct + "%";
  }
  function spIdle() {                              // nothing is working any more
    const w = spEl("uc-sp-prog"); if (!w) return;
    if (SP.working) { SP.working = false; spEl("uc-sp-t").textContent = "Finished. The list below shows the new state."; const f = spEl("uc-sp-f"); f.parentElement.classList.remove("busy"); f.style.width = "100%"; }
  }
  function spArm(key, fn) {                        // first click asks again on the button itself (a popup cannot open another popup)
    if (SP.armed === key) { SP.armed = ""; clearTimeout(SP.armTimer); fn(); return; }
    SP.armed = key; spDraw(); clearTimeout(SP.armTimer); SP.armTimer = setTimeout(() => { SP.armed = ""; spDraw(); }, 4000);
  }
  function spSync() { if (!spBusy()) { const w = qKeys(); Array.from(WORK.keys()).forEach(k => { if (!w.has(k)) WORK.delete(k); }); } spDraw(); }       // nothing is working any more: the rows are no longer marked
  function spDraw() {
    const list = spEl("uc-sp-list"); if (!list) return;
    const kind = SP.kind, t = SP.text.trim().toLowerCase();
    ["plugin", "theme"].forEach(k => {
      const all = spItems(k), up = all.filter(spHasUpd).length, b = document.querySelector(`[data-sp-tab="${k}"]`);
      if (b) { b.classList.toggle("active", k === kind); b.innerHTML = (k === "plugin" ? "Plugins" : "Themes") + ` <span class="muted">${all.length}${up ? " · " + up + " update" + (up > 1 ? "s" : "") : ""}</span>`; }
    });
    qa("[data-sp-all]").forEach(b => { b.hidden = kind !== "plugin"; const a = b.dataset.spAll; b.textContent = SP.armed === "all|" + a ? "Click again to confirm" : (a === "activate" ? "Activate all" : "Deactivate all"); b.classList.toggle("btn-abort", SP.armed === "all|" + a); });
    const items = spItems(kind).filter(i => !t || (i.title || i.slug).toLowerCase().includes(t) || i.slug.toLowerCase().includes(t))
      .sort((a, b) => (spHasUpd(b) - spHasUpd(a)) || (a.title || a.slug).toLowerCase().localeCompare((b.title || b.slug).toLowerCase()));
    list.innerHTML = items.length ? items.map(i => {
      const key = kind + "|" + i.slug, upd = spHasUpd(i), pro = isPro(i), doing = WORK.get(wkey(kind, i.slug)), working = !!doing, waiting = working && qKeys().has(wkey(kind, i.slug));
      const custom = i.source === "custom" && i.status === "SKIPPED", st = upd ? "AVAILABLE" : (custom ? "CUSTOM" : "ALREADY_UP_TO_DATE");
      const on = kind === "theme" ? i.active === true : i.active !== false;
      const shownOn = doing === "on" ? true : (doing === "off" ? false : on);          // while it works the switch already shows where it is going
      const W0 = { on: "Activating...", off: "Deactivating...", upd: "Updating...", zip: "Installing zip...", del: "Deleting..." }, WORD = new Proxy(W0, { get: (o, m) => waiting ? "Waiting in queue..." : o[m] });
      const ctl = kind === "plugin" ? `<span class="uc-sp-state ${shownOn ? "on" : "off"}">${working ? WORD[doing] : (on ? "Active" : "Inactive")}</span><label class="switch"><input type="checkbox" data-sp-tg="${esc(key)}" ${shownOn ? "checked" : ""} ${working ? "disabled" : ""}><span class="track"></span></label>`
        : (on ? `<span class="pill SUCCESS">${working ? WORD[doing] : "Active"}</span>` : `<button class="btn btn-xs ${SP.armed === "act|" + key ? "btn-abort" : ""}" data-sp-act="${esc(key)}" type="button" ${working ? "disabled" : ""}>${working ? WORD[doing] : (SP.armed === "act|" + key ? "Click again to confirm" : "Activate")}</button>`);
      const lock = kind === "theme" && on, armedDel = SP.armed === "del|" + key;
      const del = `<button class="btn btn-xs uc-sp-trash ${armedDel ? "btn-abort" : ""}" data-sp-del="${esc(key)}" type="button" ${working || lock ? "disabled" : ""} title="${lock ? "This is the active theme - activate another one first" : (kind === "plugin" ? "Deactivate and delete this plugin from the site" : "Delete this theme from the site")}" aria-label="Delete">${armedDel ? "Delete?" : '<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18M8 6V4h8v2M6 6l1 14h10l1-14M10 11v6M14 11v6"/></svg>'}</button>`;
      return `<div class="uc-sp-row"><div class="uc-sp-nm"><div><b>${esc(i.title || i.slug)}</b> <span class="muted">${esc(i.from || "")}</span> ${pillUC(st, pro)}</div><div class="muted">${esc(i.slug)}</div>
        ${upd ? `<div class="uc-it-warn" title="${esc(i.detail || "")}">&#9888; New version <b>${esc(i.to)}</b> available${pro ? " (pro)" : ""}
          <button class="btn btn-xs btn-blue" data-sp-upd="${esc(key)}" type="button" ${working ? "disabled" : ""}>${SP.armed === "upd|" + key ? "Click again to confirm" : "Update"}</button>
          <button class="btn btn-xs" data-sp-up="${esc(key)}" type="button" ${working ? "disabled" : ""}>Upload zip</button></div>` : ""}</div>
        <div class="uc-sp-ctl${working ? " busy" : ""}">${ctl}</div><div class="uc-sp-del">${del}</div></div>`;
    }).join("") : '<div class="muted uc-sp-none">Nothing found.</div>';
  }
  // every action marks its rows and goes into the queue; the rows stay marked (dimmed) until the server has finished them
  function spGo(marks, label, runner) {
    const keys = marks.map(m => wkey(m[0], m[1]));
    marks.forEach(m => WORK.set(wkey(m[0], m[1]), m[2])); spDraw();
    return runner(keys).then(() => spSync());
  }
  const spToggle = (kind, slug, on) => spGo([[kind, slug, on ? "on" : "off"]], "", (keys) => bulk(on ? "activate" : "deactivate", kind, [{ slug, sites: [SP.domain] }], null, keys));
  const spUpdate = (kind, slug) => spGo([[kind, slug, "upd"]], "", (keys) => startUpdate(kind, [slug], [SP.domain], keys));
  const spDelete = (kind, slug) => spGo([[kind, slug, "del"]], "", (keys) => bulk("uninstall", kind, [{ slug, sites: [SP.domain] }], null, keys));
  async function spAll(action) {
    const items = spItems("plugin").filter(i => action === "activate" ? i.active === false : i.active !== false);
    if (!items.length) { toast("Nothing to do", "Every plugin on this site is already " + (action === "activate" ? "active." : "inactive."), "warn"); return; }
    await spGo(items.map(i => ["plugin", i.slug, action === "activate" ? "on" : "off"]), "", (keys) => bulk(action, "plugin", items.map(i => ({ slug: i.slug, sites: [SP.domain] })), null, keys));
  }
  async function spUpload(file) {
    const t = SP.upFor; SP.upFor = null;
    if (!t || !file) return;
    if (!/\.zip$/i.test(file.name)) { toast("Zip files only", "Choose a .zip file.", "warn"); return; }
    const r = await postZips([file], false); if (!r) return;
    (r.errors || []).forEach(m => toast("Not accepted", m, "err"));
    const f = (r.files || [])[0]; if (!f) return;
    const bad = f.type !== t.kind ? `${f.file} is a ${f.type} zip, but this is a ${t.kind}.`
      : (f.slug !== t.slug ? `${f.file} is "${f.slug}", not "${t.slug}".` : (f.blocked && !f.allowed ? `${f.file} was flagged by the malware scan.` : ""));
    if (bad) { toast("Zip not used", bad, "warn"); await api("/api/uc/upload/" + f.id, null, "DELETE"); return; }
    await spGo([[t.kind, t.slug, "zip"]], "", (keys) => bulk("install", t.kind, [{ slug: t.slug, source: "zip", sites: [SP.domain] }], { zipIds: [f.id] }, keys));
  }
  function openSite(domain) {
    const x = CR.rows.find(r => r.domain === domain); if (!x) return;
    if (x.state !== "ACTIVE") { toast("No list", domain + (x.state === "SUSPENDED" ? " is suspended." : " is not working."), "warn"); return; }
    SP.domain = domain; SP.kind = "plugin"; SP.text = ""; SP.armed = ""; SP.working = false;
    const srv = (UC.servers.find(v => v.id === CR.server) || {}).name || "";
    openModal(`<div class="modal-h"><h2>${esc(domain)}</h2><p>${esc(x.user || "")}${srv ? " · " + esc(srv) : ""} · as found by the last check, plus the changes made since.</p></div>
      <div class="uc-sp">
        <div class="uc-sp-tabs"><button class="btn btn-sm" data-sp-tab="plugin" type="button">Plugins</button><button class="btn btn-sm" data-sp-tab="theme" type="button">Themes</button></div>
        <div class="uc-sp-top"><input class="input sm-input" id="uc-sp-q" placeholder="search plugins or themes" style="flex:1; min-width:150px">
          <button class="btn btn-sm" data-sp-all="activate" type="button">Activate all</button><button class="btn btn-sm" data-sp-all="deactivate" type="button">Deactivate all</button></div>
        <div class="uc-ins-up" id="uc-sp-prog" hidden><span class="muted" id="uc-sp-t"></span><div class="bar"><div class="bar-fill" id="uc-sp-f"></div></div></div>
        <div class="uc-sp-list" id="uc-sp-list"></div>
        <input type="file" id="uc-sp-file" accept=".zip" hidden>
      </div>
      <div class="modal-f"><button class="btn" data-x="cancel" type="button">Close</button></div>`);
    const box = spEl("modal-box"); box.classList.add("lg");
    box.querySelector('[data-x="cancel"]').onclick = closeModal;
    const root = box.querySelector(".uc-sp");
    root.addEventListener("click", (e) => {
      const g = (a) => { const el = e.target.closest("[" + a + "]"); return el ? el.getAttribute(a) : null; };
      const tab = g("data-sp-tab"), upd = g("data-sp-upd"), up = g("data-sp-up"), act = g("data-sp-act"), all = g("data-sp-all"), del = g("data-sp-del");
      if (tab) { SP.kind = tab; SP.armed = ""; spDraw(); }
      else if (upd) { const [k, s] = upd.split("|"); spArm("upd|" + upd, () => spUpdate(k, s)); }
      else if (up) { const [k, s] = up.split("|"); SP.upFor = { kind: k, slug: s }; spEl("uc-sp-file").click(); }
      else if (act) { const [k, s] = act.split("|"); spArm("act|" + act, () => spToggle(k, s, true)); }
      else if (all) spArm("all|" + all, () => spAll(all));
      else if (del) { const [k, s] = del.split("|"); spArm("del|" + del, () => spDelete(k, s)); }
    });
    root.addEventListener("change", (e) => {
      const c = e.target;
      if (c.dataset && c.dataset.spTg) { const [k, s] = c.dataset.spTg.split("|"); spToggle(k, s, c.checked); }
      else if (c.id === "uc-sp-file") { const f = c.files && c.files[0]; c.value = ""; spUpload(f); }
    });
    spEl("uc-sp-q").addEventListener("input", (e) => { SP.text = e.target.value; spDraw(); });
    spDraw();
    if (spBusy()) { spBar(0, "A task is running on this server ...", true); }
  }
  /* Activate / Deactivate every plugin on the sites ticked in the Sites list */
  function pluginsOfPicked(action) {
    const p = picks(CR.server), map = new Map();
    CR.rows.filter(x => x.state === "ACTIVE" && p.has(x.domain)).forEach(x => (x.items || []).forEach(i => {
      if (i.type !== "plugin" || !i.slug || i.slug === "*") return;
      if (action === "activate" ? i.active !== false : i.active === false) return;     // only the ones that are not already in that state
      (map.get(i.slug) || map.set(i.slug, new Set()).get(i.slug)).add(x.domain);
    }));
    return Array.from(map, ([slug, set]) => ({ slug, sites: Array.from(set) }));
  }
  function bulkPlugins(action) {
    const p = picks(CR.server);
    if (!p.size) { toast("Pick sites first", "Tick the sites in the list first. This button works only on the ticked sites.", "warn"); return; }
    const tg = pluginsOfPicked(action), doms = new Set([].concat(...tg.map(t => t.sites)));
    if (!tg.length) { toast("Nothing to do", "Every plugin on the ticked sites is already " + (action === "activate" ? "active." : "inactive."), "warn"); return; }
    const n = tg.reduce((c, t) => c + t.sites.length, 0);
    confirmDialog(VERB[action] + " plugins", `${VERB[action]} ${n} plugin(s) on ${doms.size} ticked site(s) (${p.size} ticked)? ` +
      (action === "deactivate" ? "Every active plugin on those sites is switched off, so the sites may look broken until you activate them again. " : "Every inactive plugin on those sites is switched on, also the ones that were off on purpose. ") +
      "This changes live sites.", () => bulk(action, "plugin", tg), action === "deactivate");
  }
  document.addEventListener("click", (e) => {
    const b = e.target.closest && e.target.closest("[data-uc-bulkpl]");
    if (b) bulkPlugins(b.dataset.ucBulkpl);
  });
  document.addEventListener("click", (e) => {
    const c = e.target.closest && e.target.closest("td.uc-cr-site");
    if (c && !e.target.closest("a, input, button")) openSite(c.dataset.d);
  });

  /* ----------------------------------------------------------------------------- tabs / start */
  function showList() { const el = document.getElementById("uc-out"); if (el && el.scrollIntoView) el.scrollIntoView({ behavior: "smooth", block: "start" }); }
  // load the data only when the page is really opened (a user without the permission never opens it, so no 403 toast)
  const view = document.getElementById("view-updates");
  let wasActive = false;
  let opening = null;
  function loadUpdateCenter() {
    if (opening) return;
    opening = (async () => {
      await refresh(false);
      if (view.classList.contains("active")) await refresh(true);
    })().finally(() => { opening = null; });
  }
  new MutationObserver(() => {
    const on = view.classList.contains("active");
    if (on && !wasActive) loadUpdateCenter();
    wasActive = on;
  }).observe(view, { attributes: true, attributeFilter: ["class"] });
  wasActive = view.classList.contains("active");
  if (wasActive) loadUpdateCenter();
})();
