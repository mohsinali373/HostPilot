"use strict";
// Server Terminal (view #view-terminal, tool id "terminal"). Works in both designs: only shared helpers from
// app.js (api, esc, toast, canUse, openModal, closeModal) are used. The screen is xterm.js (static/vendor/xterm);
// output arrives by a long poll (/api/term/<id>/read), key presses are sent in small batches (/api/term/<id>/write).
// Text size and keyboard shortcuts are this user's own settings, saved on the server (/api/term/prefs).
(() => {
  const root = document.getElementById("view-terminal");
  if (!root || typeof window.Terminal !== "function") return;
  const el = id => document.getElementById(id);
  const RETRY_MS = 2000, FONT_MIN = 10, FONT_MAX = 24;
  // a design may tint the terminal by setting window.SUITE_TERM_THEME before this file loads (HostPilot does)
  const THEME = Object.assign({
    background: "#0d1020", foreground: "#e6e8ff", cursor: "#a78bfa", cursorAccent: "#0d1020", selectionBackground: "#5b4bd166",
    black: "#1b1f36", red: "#ff6b81", green: "#5ee6a0", yellow: "#ffd479", blue: "#7aa2ff", magenta: "#c792ea", cyan: "#6be3ff", white: "#d8dcff",
    brightBlack: "#5a6185", brightRed: "#ff8fa0", brightGreen: "#86f2bd", brightYellow: "#ffe3a3", brightBlue: "#a5c0ff", brightMagenta: "#dcb6ff", brightCyan: "#9ff0ff", brightWhite: "#ffffff",
  }, window.SUITE_TERM_THEME || {});
  let servers = [], ready = false, activeId = "";
  let prefs = { font_size: 14, shortcuts: {} }, actions = [];
  const tabs = new Map();            // session id -> {id, serverId, server, host, term, fit, box, since, closed, queue, sending}

  // Every /api/term call carries this page's unlock key. 423 "locked" (key missing, expired or from before a
  // restart) brings the lock screen back. The key lives only in this page: a reload locks the terminal.
  // The unlock key is kept in this browser (localStorage) so a reload does not lock the terminal; the server
  // forgets it on Lock, on an app restart and after 10 minutes without typing.
  const KEY_STORE = () => "term_key_" + (typeof PAGE_USER !== "undefined" ? PAGE_USER : "");
  let termKey = "", lockMode = "", locked = true, unlockWaiters = [];
  try { termKey = localStorage.getItem(KEY_STORE()) || ""; } catch (e) { /* private mode */ }
  const saveKey = k => { termKey = k; try { k ? localStorage.setItem(KEY_STORE(), k) : localStorage.removeItem(KEY_STORE()); } catch (e) { /* private mode */ } };
  const whenUnlocked = () => locked ? new Promise(res => unlockWaiters.push(res)) : Promise.resolve();
  async function tapi(url, body) {
    const opt = { method: body ? "POST" : "GET", headers: { "Content-Type": "application/json", "X-Term-Key": termKey }, cache: "no-store" };
    if (typeof PAGE_USER !== "undefined" && PAGE_USER) opt.headers["X-Suite-User"] = PAGE_USER;
    if (body) opt.body = JSON.stringify(body);
    let r;
    try { r = await fetch(url, opt); } catch (e) { return null; }
    let d = {};
    try { d = await r.json(); } catch (e) { /* not JSON */ }
    if (r.status === 401 && d && d.auth === false) window.location.href = "/login" + (d.switched ? "?switched=1" : "");
    if (r.status === 423 && d && d.locked && !locked) showLock();
    return d;
  }
  const status = (text, kind) => { const s = el("term-status"); s.textContent = text; s.dataset.kind = kind || ""; };
  const current = () => tabs.get(activeId) || null;
  const where = t => (t.server.includes(t.host) ? t.server : `${t.server} (${t.host})`);

  // ---- keyboard shortcuts --------------------------------------------------------------------------------
  // A key press as text, the same way the settings store it: "Ctrl+Shift+C", "Alt+ArrowLeft", "F2".
  function comboOf(e) {
    let key = e.key;
    if (["Control", "Shift", "Alt", "Meta"].includes(key)) return "";
    if (/^Key[A-Z]$/.test(e.code)) key = e.code.slice(3);
    else if (/^Digit[0-9]$/.test(e.code)) key = e.code.slice(5);
    else if (key === " ") key = "Space";
    else if (key.length === 1) key = key.toUpperCase();
    return [e.ctrlKey && "Ctrl", e.altKey && "Alt", e.shiftKey && "Shift", e.metaKey && "Meta", key].filter(Boolean).join("+");
  }
  const keyLabel = combo => combo ? combo.replace(/Arrow(Up|Down|Left|Right)/, (m, d) => ({ Up: "↑", Down: "↓", Left: "←", Right: "→" }[d])) : "off";
  function actionFor(e) {
    const combo = comboOf(e);
    if (!combo) return "";
    return Object.keys(prefs.shortcuts).find(a => prefs.shortcuts[a] === combo) || "";
  }
  function run(action) {
    const t = current();
    switch (action) {
      case "copy": if (t) copy(t); break;
      case "paste": if (t) paste(t); break;
      case "duplicate": if (t) openTerminal(t.serverId); else openTerminal(); break;
      case "close_tab": if (t) closeTab(t.id, true); break;
      case "next_tab": case "prev_tab": {
        const ids = [...tabs.keys()]; if (ids.length < 2) break;
        const i = ids.indexOf(activeId), step = action === "next_tab" ? 1 : -1;
        select(ids[(i + step + ids.length) % ids.length]); break;
      }
      case "font_up": setFont(1); break;
      case "font_down": setFont(-1); break;
      case "clear": if (t) t.term.clear(); break;
      case "full_screen": el("term-full").click(); break;
      default: return false;
    }
    return true;
  }
  function renderHints() {
    const s = prefs.shortcuts, chip = (k, label) => `<span class="term-hint"><kbd>${esc(keyLabel(k))}</kbd>${esc(label)}</span>`;
    el("term-hints").innerHTML = [
      chip(s.copy, "copy the selected text"), chip(s.paste, "paste"),
      `<span class="term-hint"><kbd>Right click</kbd>copy the selection, or paste when nothing is selected</span>`,
      chip(s.duplicate, "new terminal on the same server"),
      `<button class="term-hint-more" type="button" id="term-keys-more">All shortcuts…</button>`,
    ].join("");
    el("term-keys-more").onclick = openShortcuts;
  }

  function openShortcuts() {
    const draft = Object.assign({}, prefs.shortcuts);
    let recording = "";
    const rows = () => actions.map(a => `<tr${recording === a.id ? ' class="rec"' : ""}><td>${esc(a.label)}</td>
        <td><kbd class="term-kbd">${recording === a.id ? "Press the new keys…" : esc(keyLabel(draft[a.id]))}</kbd></td>
        <td class="term-key-btns"><button class="btn btn-xs" type="button" data-rec="${a.id}">${recording === a.id ? "Cancel" : "Change"}</button>
          <button class="btn btn-xs" type="button" data-def="${a.id}" title="Back to ${esc(keyLabel(a.default))}">Default</button>
          <button class="btn btn-xs" type="button" data-off="${a.id}">Off</button></td></tr>`).join("");
    openModal(`<div class="modal-h"><h2>Keyboard shortcuts</h2><p>Saved with your account. Keys need Ctrl, Alt or Meta, or use F1–F12.</p></div>
      <div class="modal-b term-keys">
        <p class="term-keys-err" id="term-keys-err" hidden></p>
        <table class="term-keys-table"><tbody id="term-keys-body">${rows()}</tbody></table>
      </div>
      <div class="modal-f"><button class="btn" type="button" data-x="reset">All to default</button><button class="btn" type="button" data-x="close">Cancel</button><button class="btn btn-blue" type="button" data-x="save">Save</button></div>`);
    el("modal-box").classList.add("lg", "term-keys-modal");
    const box = el("modal-box"), body = el("term-keys-body"), err = el("term-keys-err");
    const redraw = () => { body.innerHTML = rows(); };
    const onKey = e => {
      if (!recording) return;
      e.preventDefault(); e.stopPropagation();
      if (e.key === "Escape") { recording = ""; redraw(); return; }
      const combo = comboOf(e);
      if (!combo) return;
      if (!/^(Ctrl|Alt|Meta)\+/.test(combo) && !/^F([1-9]|1[0-2])$/.test(combo)) { err.hidden = false; err.textContent = `${combo} cannot be used: add Ctrl, Alt or Meta (or use F1–F12).`; return; }
      const other = actions.find(a => a.id !== recording && draft[a.id] === combo);
      if (other) { err.hidden = false; err.textContent = `${combo} is already "${other.label}". Change that one first.`; return; }
      err.hidden = true; draft[recording] = combo; recording = ""; redraw();
    };
    document.addEventListener("keydown", onKey, true);
    const close = () => { document.removeEventListener("keydown", onKey, true); closeModal(); };
    body.addEventListener("click", e => {
      const b = e.target.closest("button"); if (!b) return;
      err.hidden = true;
      if (b.dataset.rec) recording = recording === b.dataset.rec ? "" : b.dataset.rec;
      if (b.dataset.def) draft[b.dataset.def] = actions.find(a => a.id === b.dataset.def).default;
      if (b.dataset.off) draft[b.dataset.off] = "";
      redraw();
    });
    box.querySelector('[data-x="reset"]').onclick = () => { actions.forEach(a => { draft[a.id] = a.default; }); recording = ""; redraw(); };
    box.querySelector('[data-x="close"]').onclick = close;
    box.querySelector('[data-x="save"]').onclick = async () => {
      const r = await tapi("/api/term/prefs", { font_size: prefs.font_size, shortcuts: draft });
      if (!r || !r.ok) { err.hidden = false; err.textContent = (r && r.error) || "The shortcuts could not be saved."; return; }
      prefs = r.prefs; renderHints(); close();
      toast("Shortcuts saved", "They now work in every browser you sign in to.", "ok");
    };
  }

  // ---- settings ------------------------------------------------------------------------------------------
  async function loadPrefs() {
    const r = await tapi("/api/term/prefs");
    if (r && r.ok) { prefs = r.prefs; actions = r.actions || []; }
    tabs.forEach(t => { t.term.options.fontSize = prefs.font_size; });
    renderHints();
  }
  let fontTimer = 0;
  function setFont(d) {
    prefs.font_size = Math.min(FONT_MAX, Math.max(FONT_MIN, prefs.font_size + d));
    tabs.forEach(t => { t.term.options.fontSize = prefs.font_size; });
    refit(current());
    clearTimeout(fontTimer);         // saved once the user stops pressing
    fontTimer = setTimeout(() => tapi("/api/term/prefs", { font_size: prefs.font_size, shortcuts: prefs.shortcuts }), 700);
  }

  // ---- servers -------------------------------------------------------------------------------------------
  async function loadServers() {
    const r = await tapi("/api/term/servers");
    const sel = el("term-server");
    if (!r || !r.ok) { sel.innerHTML = '<option value="">Servers could not be loaded</option>'; return; }
    servers = r.servers || [];
    const prev = sel.value;
    sel.innerHTML = servers.length ? servers.map(s => `<option value="${esc(s.id)}">${esc(s.name)}</option>`).join("")
      : '<option value="">No active server with SSH</option>';
    sel.value = servers.some(s => String(s.id) === prev) ? prev : servers[0] ? String(servers[0].id) : "";
    const hidden = r.hidden || [], why = el("term-why");
    why.hidden = !hidden.length;
    why.textContent = hidden.length ? "Not listed: " + hidden.map(h => `${h.name} (${h.why})`).join(" · ") : "";
    el("term-open").disabled = !sel.value;
  }

  // ---- tabs ----------------------------------------------------------------------------------------------
  const DUP = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2"/></svg>';
  function renderTabs() {
    const count = {};
    el("term-tabs").innerHTML = [...tabs.values()].map(t => {
      count[t.serverId] = (count[t.serverId] || 0) + 1;
      const n = [...tabs.values()].filter(x => x.serverId === t.serverId).length > 1 ? ` #${count[t.serverId]}` : "";
      return `<div class="term-tab${t.id === activeId ? " active" : ""}${t.closed ? " closed" : ""}" role="tab" aria-selected="${t.id === activeId}">
        <button type="button" class="term-tab-btn" data-term-tab="${esc(t.id)}"><i class="term-dot" aria-hidden="true"></i>${esc(t.server)}${n}</button>
        <button type="button" class="term-tab-icon" data-term-dup="${esc(t.id)}" aria-label="Duplicate: new terminal on ${esc(t.server)}" title="Duplicate: new terminal on the same server">${DUP}</button>
        <button type="button" class="term-tab-icon term-tab-x" data-term-x="${esc(t.id)}" aria-label="Close ${esc(t.server)}" title="Close">×</button></div>`;
    }).join("");
    el("term-empty").hidden = tabs.size > 0;
    el("term-close").disabled = !current() || current().closed;
  }
  function select(id) {
    activeId = id;
    tabs.forEach(t => { t.box.hidden = t.id !== id; });
    renderTabs();
    const t = current();
    if (!t) { status("Not connected."); return; }
    status(t.closed ? `Closed: ${t.reason || ""}` : `Connected to ${where(t)}. Commands and output are saved in the Activity Logs.`, t.closed ? "warn" : "ok");
    requestAnimationFrame(() => { refit(t); t.term.focus(); });
  }
  function makeScreen() {
    const box = document.createElement("div");
    box.className = "term-screen";
    el("term-stage").appendChild(box);
    const term = new window.Terminal({
      fontFamily: '"JetBrains Mono", "Cascadia Mono", Consolas, ui-monospace, monospace', fontSize: prefs.font_size, lineHeight: 1.15,
      cursorBlink: true, scrollback: 5000, theme: THEME, rightClickSelectsWord: false,
    });
    const fit = new window.FitAddon.FitAddon();
    term.loadAddon(fit);
    term.open(box);
    return { box, term, fit };
  }
  function attach(session, screen) {
    const t = Object.assign(screen, { id: session.id, serverId: session.server_id, server: session.server, host: session.host,
      since: 0, closed: false, queue: "", flushTimer: 0, seq: session.seq || 0, cols: 0, rows: 0 });
    tabs.set(t.id, t);
    t.term.onData(d => send(t, d));
    t.term.attachCustomKeyEventHandler(e => {
      if (e.type !== "keydown") return true;
      const a = actionFor(e);
      if (!a) return true;
      e.preventDefault();
      run(a);
      return false;
    });
    t.box.addEventListener("contextmenu", e => { e.preventDefault(); clipboardAction(t); });
    select(t.id);
    poll(t);
    return t;
  }

  // ---- talking to the server -----------------------------------------------------------------------------
  async function poll(t) {
    while (!t.closed && tabs.has(t.id)) {
      let r;
      try { r = await tapi(`/api/term/${encodeURIComponent(t.id)}/read?since=${t.since}&wait=20`); } catch (e) { r = null; }
      if (!tabs.has(t.id)) return;
      if (r && r.locked) { await whenUnlocked(); continue; }          // locked: the shell keeps running, read on after unlock
      if (!r || !r.ok) {
        if (r && r.gone) return ended(t, "This terminal is no longer open on the server.");
        await new Promise(res => setTimeout(res, RETRY_MS));      // network blip: the shell keeps running, try again
        continue;
      }
      apply(t, r);
      if (r.closed) return ended(t, r.reason);
    }
  }
  function ended(t, reason) {
    t.closed = true; t.reason = reason || "Closed.";
    t.term.write(`\r\n\x1b[38;5;214m[${t.reason}]\x1b[0m\r\n`);
    renderTabs();
    if (t.id === activeId) status(`Closed: ${t.reason}`, "warn");
  }
  // Screen text from any reply (long poll or key press reply) is written once: replies carry their start offset
  // and only the part after what is already shown is used.
  function apply(t, r) {
    if (typeof r.next !== "number" || r.next <= t.since || r.start > t.since) return;
    const part = (r.data || "").slice(t.since - r.start);
    if (part) t.term.write(part);
    t.since = r.next;
  }
  // Key presses go out at once, without waiting for the previous reply; the sequence number keeps their order on
  // the server. Each reply already brings the echo back, so typing shows after one round trip.
  function send(t, data) {
    if (t.closed || locked) return;
    t.queue += data;
    if (!t.flushTimer) t.flushTimer = setTimeout(() => flush(t), 0);
  }
  function flush(t) {
    t.flushTimer = 0;
    const data = t.queue; t.queue = "";
    if (data && !t.closed) post(t, data, t.seq++, 0);
  }
  async function post(t, data, seq, tries) {
    let r = null;
    try { r = await tapi(`/api/term/${encodeURIComponent(t.id)}/write`, { data, seq, since: t.since }); } catch (e) { r = null; }
    if (!r || (!r.ok && !r.error)) {                                   // network blip: send the same keys again
      if (tries < 3 && !t.closed) setTimeout(() => post(t, data, seq, tries + 1), 400);
      else toast("Not sent", "The key presses could not be sent.", "err");
      return;
    }
    if (!r.ok) { if (r.gone) ended(t, "This terminal is no longer open on the server."); else toast("Not sent", r.error, "err"); return; }
    apply(t, r);
  }
  function refit(t) {
    if (!t || t.box.hidden || !t.box.clientWidth) return;
    try { t.fit.fit(); } catch (e) { return; }
    if (t.closed || (t.term.cols === t.cols && t.term.rows === t.rows)) return;
    t.cols = t.term.cols; t.rows = t.term.rows;
    tapi(`/api/term/${encodeURIComponent(t.id)}/resize`, { cols: t.cols, rows: t.rows });
  }

  // ---- copy / paste --------------------------------------------------------------------------------------
  async function paste(t) {
    try { const text = await navigator.clipboard.readText(); if (text) send(t, text); }
    catch (e) { toast("Paste blocked", "The browser did not allow reading the clipboard. Use Ctrl+V instead.", "warn"); }
  }
  async function copy(t) {
    const sel = t.term.getSelection();
    if (!sel) { toast("Nothing selected", "Select text with the mouse first, then copy.", "warn"); return false; }
    try { await navigator.clipboard.writeText(sel); toast("Copied", sel.length + " character(s) copied.", "ok"); } catch (e) { toast("Copy blocked", "The browser did not allow writing to the clipboard.", "warn"); }
    return true;
  }
  async function clipboardAction(t) { if (t.term.hasSelection()) copy(t); else paste(t); }

  // ---- buttons -------------------------------------------------------------------------------------------
  async function openTerminal(serverId) {
    const sid = serverId || el("term-server").value;
    if (!sid) return;
    const btn = el("term-open");
    btn.disabled = true; btn.textContent = "Connecting…";
    status("Connecting over SSH…");
    const screen = makeScreen();
    tabs.forEach(t => { t.box.hidden = true; });
    try { screen.fit.fit(); } catch (e) { /* size known after the first frame */ }
    const r = await tapi("/api/term/open", { server_id: sid, cols: screen.term.cols, rows: screen.term.rows });
    btn.disabled = false; btn.textContent = "Open terminal";
    if (!r || !r.ok) {
      screen.term.dispose(); screen.box.remove();
      select(activeId);
      toast("Terminal not opened", (r && r.error) || "The server did not answer.", "err");
      status((r && r.error) || "Not connected.", "err");
      return;
    }
    const t = attach(r.session, screen);
    t.cols = screen.term.cols; t.rows = screen.term.rows;
  }
  async function closeTab(id, ask) {
    const t = tabs.get(id); if (!t) return;
    if (!t.closed) {
      if (ask && !window.confirm(`Close this terminal on ${t.server}? A command still running in it is stopped.`)) return;
      await tapi(`/api/term/${encodeURIComponent(id)}/close`, {});
    }
    t.closed = true;
    tabs.delete(id);
    t.term.dispose(); t.box.remove();
    select([...tabs.keys()].pop() || "");
  }
  el("term-open").addEventListener("click", () => openTerminal());
  el("term-close").addEventListener("click", () => { if (activeId) closeTab(activeId, true); });
  el("term-keys").addEventListener("click", openShortcuts);
  el("term-tabs").addEventListener("click", e => {
    const x = e.target.closest("[data-term-x]");
    if (x) return closeTab(x.dataset.termX, true);
    const d = e.target.closest("[data-term-dup]");
    if (d) { const t = tabs.get(d.dataset.termDup); return openTerminal(t && t.serverId); }
    const b = e.target.closest("[data-term-tab]");
    if (b) select(b.dataset.termTab);
  });
  el("term-font-up").addEventListener("click", () => setFont(1));
  el("term-font-down").addEventListener("click", () => setFont(-1));
  el("term-full").addEventListener("click", () => {
    const card = root.querySelector(".term-card"), on = !card.classList.contains("term-full");
    card.classList.toggle("term-full", on);
    el("term-full").textContent = on ? "Exit full screen" : "Full screen";
    requestAnimationFrame(() => refit(current()));
  });
  // shortcuts also work when the terminal itself is not focused (but this page is open and no dialog is)
  document.addEventListener("keydown", e => {
    if (!root.classList.contains("active") || !el("modal").hidden || e.defaultPrevented) return;
    if (e.target.closest && e.target.closest(".term-screen")) return;          // xterm handled it
    const a = actionFor(e);
    if (a && run(a)) e.preventDefault();
  });
  new ResizeObserver(() => refit(current())).observe(el("term-stage"));

  // ---- start ---------------------------------------------------------------------------------------------
  async function initialize() {
    if (ready || !canUse("terminal")) return;
    ready = true;
    await loadPrefs();
    const st = termKey ? await tapi("/api/term/lock") : null;      // a key from before the reload may still be valid
    if (st && st.ok && st.unlocked) afterUnlock(); else showLock(st);
  }
  async function afterUnlock() {
    locked = false;
    el("term-lock").hidden = true;
    unlockWaiters.splice(0).forEach(res => res());
    await loadServers();
    const r = await tapi("/api/term/sessions");          // this user's terminals still open: attach the ones not shown
    (r && r.ok ? r.sessions : []).forEach(s => { if (!tabs.has(s.id)) attach(s, makeScreen()); });
    if (current()) select(activeId); else status("Unlocked. Choose a server and press Open terminal.", "ok");
  }

  // ---- lock screen -----------------------------------------------------------------------------------------
  // The terminals stay where they are, blurred behind the lock, and cannot be used until the password is given.
  // modes: "unlock", "setup" (an admin without a terminal password sets their first one), "wait" (a user without
  // one: an admin sets it in Users & Access), "forgot" (admin: new terminal password with the login password).
  async function showLock(known) {
    locked = true;
    saveKey("");
    tabs.forEach(t => t.term.blur());
    el("term-lock").hidden = false;
    status("Locked.", "warn");
    const st = known && known.ok ? known : await tapi("/api/term/lock");
    lockMode = !st || !st.ok ? "wait" : st.own || st.default ? "unlock" : st.admin ? "setup" : "wait";
    lockForm(st);
  }
  function lockForm(st) {
    const err = el("term-lock-err"); err.hidden = true;
    const text = {
      unlock: "Enter your terminal password. Your terminals keep running behind this lock.",
      setup: "You have no terminal password yet. Set yours now (8+ characters).",
      wait: !st || !st.ok ? "The lock state could not be read. Reload the page." : "You have no terminal password yet. Ask an admin to set it in Users & Access.",
      forgot: "Enter your login password (the one you sign in to this software with) and a new terminal password.",
    }[lockMode];
    el("term-lock-title").textContent = { setup: "Set your terminal password", forgot: "New terminal password" }[lockMode] || "Terminal locked";
    el("term-lock-text").textContent = text;
    el("term-lock-pass").hidden = lockMode === "wait";
    el("term-lock-pass2").hidden = !["setup", "forgot"].includes(lockMode);
    el("term-lock-go").hidden = lockMode === "wait";
    el("term-lock-go").textContent = { setup: "Set password and unlock", forgot: "Save and unlock" }[lockMode] || "Unlock";
    el("term-lock-pass").placeholder = { setup: "New terminal password", forgot: "Login password" }[lockMode] || "Terminal password";
    el("term-lock-pass2").placeholder = lockMode === "forgot" ? "New terminal password (8+ characters)" : "Repeat the password";
    el("term-lock-forgot").hidden = !(lockMode === "unlock" && st && st.admin);
    el("term-lock-pass").value = el("term-lock-pass2").value = "";
    if (st && st.locked_until) { err.hidden = false; err.textContent = "Too many wrong passwords. Try again later."; }
    if (lockMode !== "wait") setTimeout(() => el("term-lock-pass").focus(), 50);
  }
  el("term-lock-forgot").addEventListener("click", () => { lockMode = "forgot"; lockForm({ ok: true, admin: true }); });
  el("term-lock-form").addEventListener("submit", async e => {
    e.preventDefault();
    const err = el("term-lock-err"), pass = el("term-lock-pass").value, pass2 = el("term-lock-pass2").value, go = el("term-lock-go");
    const fail = m => { err.hidden = false; err.textContent = m; el("term-lock-pass").focus(); };
    err.hidden = true;
    go.disabled = true;
    let r;
    if (lockMode === "forgot") {
      r = await tapi("/api/term/password/forgot", { login_password: pass, new: pass2 });
    } else {
      if (lockMode === "setup") {
        if (pass !== pass2) { go.disabled = false; return fail("The two passwords are not the same."); }
        const s1 = await tapi("/api/term/password/set", { username: typeof PAGE_USER !== "undefined" ? PAGE_USER : "", password: pass });
        if (!s1 || !s1.ok) { go.disabled = false; return fail((s1 && s1.error) || "The password could not be saved."); }
      }
      r = await tapi("/api/term/unlock", { password: pass });
    }
    go.disabled = false;
    el("term-lock-pass").value = el("term-lock-pass2").value = "";
    if (!r || !r.ok) return fail((r && r.error) || "The terminal could not be unlocked.");
    saveKey(r.key);
    afterUnlock();
  });
  el("term-relock").addEventListener("click", async () => { await tapi("/api/term/relock", {}); showLock(); });
  const navBtn = document.querySelector('.nav-btn[data-view="terminal"]');
  if (navBtn) navBtn.addEventListener("click", () => { if (!ready) initialize(); else if (termKey) loadServers(); requestAnimationFrame(() => refit(current())); });
  window.addEventListener("suite:ready", () => { if (root.classList.contains("active")) initialize(); });
  if (typeof ME !== "undefined" && ME && root.classList.contains("active")) initialize();
})();
