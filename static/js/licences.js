"use strict";
// License Manager (view #view-licences, tool id "licences"). Works in both designs: only shared helpers from
// app.js (api, esc, toast, openModal, closeModal, confirmDialog, switchView, setActiveNav, canUse) are used.
(() => {
  const root = document.getElementById("view-licences");
  if (!root) return;
  const el = id => document.getElementById(id);
  const money = v => v == null ? "—" : (v < 0 ? "-$" : "$") + Math.abs(+v).toFixed(2);
  const day = v => v ? new Date(v + "T12:00:00+05:00").toLocaleDateString("en-GB", {timeZone: "Asia/Karachi", day: "2-digit", month: "short", year: "numeric"}) : "—";
  const when = ts => ts ? new Date(ts * 1000).toLocaleString("en-GB", {timeZone: "Asia/Karachi"}) + " PKT" : "never";
  const STATUS = {active: "Active", expiring: "Expiring soon", expired: "Expired", cancelled: "Ended", missing: "Not in panel", unknown: "No expiry date"};
  const IMG = "/static/img/products/";
  const periodText = m => m === 1 ? "1 month" : m + " months";
  const PAGE_KEY = () => "lm_page_" + (typeof PAGE_USER !== "undefined" ? PAGE_USER : "");
  let D = null, page = "overview", buyKind = "single", ready = false, busy = false;
  let selected = new Set();

  // Product logos (webp from the reseller panel). names: array of image names.
  const logos = (names, cls) => (names || []).filter(Boolean).map(n => `<img class="lm-logo ${cls || ""}" src="${IMG}${esc(n)}.webp" alt="" loading="lazy" decoding="async">`).join("");
  const imagesOfKey = key => { const c = D && D.catalog.find(p => p.key === key); return c && c.image ? [c.image] : []; };

  async function call(url, body) {
    const r = await api(url, body);
    if (!r.ok) throw new Error(r.error || "The request failed.");
    return r;
  }
  function fail(title, e) { toast(title, e.message || String(e), "err"); }
  function rowStatus(r) { return r.cancel_at_end && !r.cancelled_on ? "cancelling" : r.status; }
  function statusText(r) { return r.cancel_at_end && !r.cancelled_on ? "Cancelled · runs to end" : STATUS[r.status] || r.status; }

  // ---- select with product images ------------------------------------------------------------------
  // The native <select> stays (hidden) for its value and change events; options carry data-img="a,b".
  // These selects do not carry the "select" class, so Aurora's own dropdown (ui.js) never wraps them too.
  const CARET = '<svg class="lm-isel-caret" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg>';
  const anyListOpen = () => !!document.querySelector(".lm-isel.open");
  function closeLists(except) { document.querySelectorAll(".lm-isel.open").forEach(b => { if (b !== except) { b.classList.remove("open"); b.firstElementChild.setAttribute("aria-expanded", "false"); } }); }
  function enhance(select) {
    let box = select.nextElementSibling;
    if (!box || !box.classList.contains("lm-isel")) {
      box = document.createElement("div");
      box.className = "lm-isel";
      box.innerHTML = `<button type="button" class="lm-isel-btn" aria-haspopup="listbox" aria-expanded="false"><span class="lm-isel-val"></span>${CARET}</button><ul class="lm-isel-list" role="listbox"></ul>`;
      select.after(box);
      select.classList.add("lm-isel-native");
      select.tabIndex = -1;
      select.setAttribute("aria-hidden", "true");
      const btn = box.firstElementChild, list = box.lastElementChild;
      const label = select.closest("label");
      if (label) btn.setAttribute("aria-label", label.firstChild.textContent.trim());
      const close = () => { box.classList.remove("open"); btn.setAttribute("aria-expanded", "false"); };
      btn.addEventListener("click", () => {
        const open = !box.classList.contains("open");
        closeLists(box);
        box.classList.toggle("open", open); btn.setAttribute("aria-expanded", String(open));
        if (open) (list.querySelector('[aria-selected="true"]') || list.firstElementChild)?.focus({preventScroll: true});
      });
      list.addEventListener("click", e => { const li = e.target.closest("li"); if (!li) return; select.value = li.dataset.value; select.dispatchEvent(new Event("change", {bubbles: true})); close(); paint(select); btn.focus(); });
      list.addEventListener("keydown", e => {
        const items = [...list.children], i = items.indexOf(document.activeElement);
        if (e.key === "ArrowDown") { e.preventDefault(); (items[i + 1] || items[0]).focus(); }
        else if (e.key === "ArrowUp") { e.preventDefault(); (items[i - 1] || items[items.length - 1]).focus(); }
        else if (e.key === "Enter" || e.key === " ") { e.preventDefault(); document.activeElement.click(); }
        else if (e.key === "Escape") { close(); btn.focus(); }
      });
      document.addEventListener("click", e => { if (!box.contains(e.target)) close(); });
      select.addEventListener("change", () => paint(select));
      new MutationObserver(() => paint(select)).observe(select, {childList: true});
    }
    paint(select);
  }
  function optionHtml(o) {
    const imgs = (o.dataset.img || "").split(",").filter(Boolean);
    return `${imgs.length ? `<span class="lm-isel-logos">${logos(imgs)}</span>` : ""}<span class="lm-isel-text">${esc(o.textContent)}</span>`;
  }
  function paint(select) {
    const box = select.nextElementSibling;
    if (!box || !box.classList.contains("lm-isel")) return;
    const opt = select.options[select.selectedIndex];
    box.querySelector(".lm-isel-val").innerHTML = opt ? optionHtml(opt) : "";
    box.lastElementChild.innerHTML = [...select.options].map(o => `<li role="option" tabindex="-1" data-value="${esc(o.value)}" aria-selected="${o.selected}">${optionHtml(o)}</li>`).join("");
  }

  // ---- pages -------------------------------------------------------------------------------------
  function show(name) {
    if (!root.querySelector(`[data-lm-pane="${name}"]`)) name = "overview";
    page = name;
    try { localStorage.setItem(PAGE_KEY(), name); } catch (e) { /* private mode: Overview opens after a reload */ }
    root.querySelectorAll("[data-lm-page]").forEach(b => { const on = b.dataset.lmPage === name; b.classList.toggle("active", on); b.setAttribute("aria-selected", on); });
    root.querySelectorAll("[data-lm-pane]").forEach(p => { p.hidden = p.dataset.lmPane !== name; });
    if (!D) return;
    if (name === "overview") loadSpend();
    if (name === "billing") loadBilling();
    if (name === "history") loadHistory();
    if (name === "buy") reloadBundles();
    if (name === "settings") loadStatus();
  }
  el("lm-pages").addEventListener("click", e => { const b = e.target.closest("[data-lm-page]"); if (b) show(b.dataset.lmPage); });

  // ---- load + render -------------------------------------------------------------------------------
  // Shared tool: when someone else orders, renews or changes a licence, everyone with the page open is told.
  let lastEventId = null;
  function noticeOthers(ev) {
    if (!ev) return;
    if (lastEventId !== null && ev.id > lastEventId && ev.actor !== D.user && ev.actor !== "automatic")
      toast(`${ev.actor}: ${ev.kind}`, [ev.label, ev.ip].filter(Boolean).join(" · "), "ok");
    lastEventId = Math.max(lastEventId || 0, ev.id);
  }

  // Redraw only what changed: the page polls every few seconds, and rebuilding unchanged lists would
  // close dropdowns and stop animations. Times (last read) alone only refresh the small status texts.
  const seen = {};
  const changed = (key, value) => { const j = JSON.stringify(value); if (seen[key] === j) return false; seen[key] = j; return true; };
  // seen_at / updated_at change on every sync (every second); they are not shown, so they must not trigger a redraw.
  const stable = d => Object.assign({}, d, {balance: {value: d.balance.value}, last_sync: d.last_sync && {ok: d.last_sync.ok, count: d.last_sync.count, error: d.last_sync.error},
    licences: d.licences.map(r => Object.assign({}, r, {seen_at: 0, updated_at: 0}))});
  async function refresh(quiet) {
    if (busy || !ready) return;
    busy = true;
    try {
      D = await call("/api/lm/state" + (quiet ? "?live=1" : ""));
      noticeOthers(D.last_event);
      if (changed("all", stable(D))) {
        render();
        if (page === "billing") loadBilling();
        if (page === "history") loadHistory();
        if (page === "settings") loadStatus();
        if (page === "overview") loadSpend();
      } else {
        renderOverview(); buySummary();
        if (page === "billing") renderBalance();
      }
    } catch (e) { if (!quiet) fail("Could not load License Manager", e); }
    finally { busy = false; }
  }

  function render() {
    const admin = D.admin, can = D.can_act, s = D.settings;
    root.querySelectorAll("[data-lm-admin]").forEach(n => { n.hidden = !admin; });
    root.querySelectorAll("[data-lm-act]").forEach(n => { n.hidden = !can; });
    ["lm-token-form", "lm-auto-form"].forEach(id => { el(id).hidden = !admin; });
    ["lm-sync", "lm-add", "lm-status-card"].forEach(id => { el(id).hidden = !can; });
    if (!can && page === "buy") show("overview");
    const msgs = [];
    if (!s.has_token) msgs.push(admin ? "No reseller token yet. Add it in Settings to read your licences and balance from the panel." : "The admin has not connected the reseller account yet.");
    else if (D.last_sync && !D.last_sync.ok) msgs.push("The last sync with the reseller account failed: " + (D.last_sync.error || "unknown error") + ". It is retried automatically.");
    const mode = el("lm-mode");
    mode.hidden = !msgs.length;
    mode.dataset.state = "warn";
    mode.innerHTML = msgs.map(m => `<p>${esc(m)}</p>`).join("");
    renderOverview(); renderTable(); renderSettings(); fillHistoryFilter();
    if (changed("buy", [D.catalog, D.bundles, D.can_act])) { renderBuy(); renderPriceList(); } else buySummary();
    if (changed("cmd", D.commands)) renderCommands();
  }

  function renderOverview() {
    const st = D.stats, b = D.balance;
    el("lm-st-balance").textContent = b.value == null ? "—" : money(b.value);
    el("lm-st-active").textContent = st.active;
    el("lm-st-expiring").textContent = st.expiring;
    el("lm-st-expired").textContent = st.expired;
    el("lm-st-auto").textContent = st.auto;
    el("lm-st-monthly").textContent = money(st.monthly);
    const needs = [];
    for (const r of D.licences) {
      if (r.pending) needs.push([r, "danger", "Last order got no answer. Check the panel, then press Clear warning."]);
      else if (r.included_with) continue;     // free cPanel add-on: follows its cPanel licence
      else if (r.status === "expired") needs.push([r, "danger", `Expired ${day(r.expires_on)}`]);
      else if (r.status === "expiring" && !r.auto_renew_on && !r.cancel_at_end) needs.push([r, "warn", `Expires ${day(r.expires_on)} · auto-renew is off`]);
      else if (r.status === "missing") needs.push([r, "warn", "No longer in the panel list"]);
      else if (!r.expiry_confirmed && r.expires_on) needs.push([r, "info", `Expiry ${day(r.expires_on)} not confirmed by the panel yet`]);
    }
    if (b.value != null && D.settings.low_balance != null && b.value < D.settings.low_balance) needs.unshift([null, "warn", `Balance ${money(b.value)} is below your warning level`]);
    if (b.value != null && D.stats.due_30 > b.value) needs.unshift([null, "danger", `Renewals due in 30 days (${money(D.stats.due_30)}) are more than the balance (${money(b.value)})`]);
    el("lm-attention").innerHTML = needs.length ? needs.map(([r, kind, text]) => `<div class="lm-item" data-kind="${kind}">
        <b>${r ? logos(r.images, "lm-logo-sm") + esc(r.label) : "Balance"}</b>${r ? `<span>${esc(r.ip)}${r.server_name ? " · " + esc(r.server_name) : ""}</span>` : ""}<small>${esc(text)}</small></div>`).join("")
      : '<p class="muted">Nothing needs attention.</p>';
    const ls = D.last_sync, tok = D.token_ok, s = D.settings;
    const facts = [
      ["Reseller token", s.has_token ? (tok ? "Connected · tested " + when(tok.at) : "Saved") : "Not added"],
      ["Reseller level", D.level || "—"],
      ["Last sync", ls ? (ls.ok ? `${when(ls.at)} · ${ls.count} licence(s)` : `Failed ${when(ls.at)}`) : "Not yet"],
      ["Sync", "Live · every second from the reseller account"],
      ["Automatic renewals", s.auto_renew ? `On · ${s.renew_days} day(s) before expiry` : "Off"],
      ["Spent this month", money(D.month_spend) + (s.monthly_limit != null ? " of " + money(s.monthly_limit) + " limit" : "")],
    ];
    el("lm-facts").innerHTML = facts.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("");
  }

  function filtered() {
    const q = el("lm-q").value.toLowerCase().trim().split(/\s+/).filter(Boolean);
    const prod = el("lm-f-product").value, stt = el("lm-f-status").value, auto = el("lm-f-auto").value;
    return D.licences.filter(r => {
      if (prod && (r.bundle ? "bundle:" + r.bundle : r.product) !== prod) return false;
      if (stt && rowStatus(r) !== stt) return false;
      if (auto && (auto === "on") !== !!r.auto_renew_on) return false;
      const hay = [r.label, r.product_label, r.product, r.bundle, r.ip, r.server_name, r.note, r.expires_on, day(r.expires_on), statusText(r)].join(" ").toLowerCase();
      return q.every(t => hay.includes(t));
    });
  }

  function setOptions(id, items, first) {
    const box = el(id), old = box.value;
    box.innerHTML = `<option value="">${esc(first)}</option>` + items.map(([v, t, imgs]) => `<option value="${esc(v)}" data-img="${esc((imgs || []).join(","))}">${esc(t)}</option>`).join("");
    if ([...box.options].some(o => o.value === old)) box.value = old;
  }

  function renderTable() {
    const prodOpts = new Map();
    D.licences.forEach(r => prodOpts.set(r.bundle ? "bundle:" + r.bundle : r.product, [r.bundle ? r.bundle + " (bundle)" : r.product_label, r.images]));
    setOptions("lm-f-product", [...prodOpts].map(([k, [t, i]]) => [k, t, i]), "All products");
    const rows = filtered(), admin = D.can_act;
    const ids = new Set(rows.map(r => String(r.id)));
    selected = new Set([...selected].filter(i => ids.has(i)));
    el("lm-select-all").checked = rows.length > 0 && rows.every(r => selected.has(String(r.id)));
    el("lm-export-selected").disabled = !selected.size;
    el("lm-export-selected").textContent = selected.size ? `Export selected (${selected.size})` : "Export selected";
    el("lm-count").textContent = `${rows.length} of ${D.licences.length} licence(s) shown`;
    el("lm-table").querySelector("tbody").innerHTML = rows.length ? rows.map(r => {
      const ended = !!r.cancelled_on;
      const free = !!r.included_with;
      const toggle = free ? '<span class="muted">With cPanel</span>' : admin && !ended && !r.cancel_at_end
        ? `<label class="lm-switch"><input type="checkbox" data-lm-auto="${r.id}" ${r.auto_renew ? "checked" : ""} aria-label="Auto-renew ${esc(r.label)} on ${esc(r.ip)}"><span></span></label>`
        : `<span class="muted">${r.auto_renew_on ? "On" : "Off"}</span>`;
      const acts = [];
      if (admin && !ended && !free) {
        acts.unshift(`<button class="btn btn-xs btn-blue" data-lm-renew="${r.id}" type="button" ${r.pending ? "disabled" : ""}>Renew now</button>`);
        acts.push(r.cancel_at_end ? `<button class="btn btn-xs" data-lm-undo="${r.id}" type="button">Undo cancel</button>`
          : `<button class="btn btn-xs btn-abort" data-lm-cancel="${r.id}" type="button">Cancel</button>`);
        if (!r.bundle) acts.push(`<button class="btn btn-xs" data-lm-ip="${r.id}" type="button">Change IP</button>`);
        if (r.pending) acts.push(`<button class="btn btn-xs" data-lm-clear="${r.id}" type="button">Clear warning</button>`);
      }
      if (admin && (r.source !== "panel" || r.missing || ended)) acts.push(`<button class="btn btn-xs" data-lm-del="${r.id}" type="button">Remove</button>`);
      const left = r.remaining_days == null ? "" : r.remaining_days < 0 ? `${-r.remaining_days} days ago` : `${r.remaining_days} days left`;
      return `<tr>
        <td><input type="checkbox" data-lm-sel="${r.id}" ${selected.has(String(r.id)) ? "checked" : ""} aria-label="Select ${esc(r.label)} on ${esc(r.ip)}"></td>
        <td><div class="lm-prod">${logos(r.images)}<div><b>${esc(r.label)}</b>${r.bundle ? `<small>${esc(r.product_label)}</small>` : ""}${r.note ? `<small>${esc(r.note)}</small>` : ""}</div></div></td>
        <td><b class="lm-mono">${esc(r.ip)}</b><small>${esc(r.server_name || "Not one of your WHM servers")}</small></td>
        <td><span class="lm-status" data-state="${esc(rowStatus(r))}">${esc(statusText(r))}</span>${r.pending ? '<small class="lm-warn-text">No answer to last order</small>' : ""}</td>
        <td>${esc(day(r.expires_on))}<small>${esc(left)}${r.expires_on && !r.expiry_confirmed ? " · expected, not confirmed" : ""}</small>${r.auto_renew_on ? `<small>Auto-renews ${esc(day(r.auto_renew_on))}</small>` : ""}</td>
        <td>${free ? `<b>Free</b><small>${esc(r.included_label)}</small>` : money(r.price)}</td>
        <td>${toggle}</td>
        <td><div class="lm-actions">${acts.join("") || `<span class="muted">${free ? "Renews with cPanel" : "—"}</span>`}</div></td></tr>`;
    }).join("") : `<tr><td colspan="8">${D.licences.length ? "No licences match. Clear the filters." : "No licences yet. " + (D.admin ? "Add your token in Settings; licences are then read from the panel automatically." : "Ask the admin to connect the reseller account.")}</td></tr>`;
  }

  // ---- licence actions -----------------------------------------------------------------------------
  const byId = id => D.licences.find(r => String(r.id) === String(id));
  async function act(id, action, body, done) {
    try {
      const r = await call(`/api/lm/licence/${id}/${action}`, body || {});
      toast(done, r.message || "", "ok");
    } catch (e) { fail("Not done", e); }
    await refresh();
  }

  function confirmMoney(title, lines, imgs, onYes) {
    openModal(`<div class="modal-h"><h2>${esc(title)}</h2>${imgs && imgs.length ? `<div class="lm-modal-logos">${logos(imgs)}</div>` : ""}</div>
      <div class="lm-confirm">${lines.map(([k, v]) => `<div><span>${esc(k)}</span><b>${esc(v)}</b></div>`).join("")}</div>
      <p class="lm-confirm-note">This is a real order and is paid from your reseller balance.</p>
      <div class="modal-f"><button class="btn" data-x="no" type="button">Cancel</button><button class="btn btn-blue" data-x="yes" type="button">Confirm</button></div>`);
    const box = el("modal-box");
    box.querySelector('[data-x="no"]').onclick = closeModal;
    box.querySelector('[data-x="yes"]').onclick = e => { e.target.disabled = true; closeModal(); onYes(); };
  }

  function askRenew(r) {
    const opts = (D.periods || [1]).map(x => `<option value="${x}">${periodText(x)}</option>`).join("");
    openModal(`<div class="modal-h"><h2>Renew now</h2>${r.images && r.images.length ? `<div class="lm-modal-logos">${logos(r.images)}</div>` : ""}</div>
      <div class="lm-confirm"><div><span>Licence</span><b>${esc(r.label)}</b></div><div><span>IP</span><b>${esc(r.ip)}</b></div>
        <div><span>Current expiry</span><b>${esc(day(r.expires_on))}</b></div>
        <label class="lm-confirm-row"><span>Period</span><select class="input select" id="lm-renew-months">${opts}</select></label>
        <div><span>Price</span><b id="lm-renew-price"></b></div><div><span>Balance now</span><b>${D.balance.value == null ? "unknown" : money(D.balance.value)}</b></div></div>
      <p class="lm-confirm-note">This is a real order and is paid from your reseller balance.</p>
      <div class="modal-f"><button class="btn" data-x="no" type="button">Cancel</button><button class="btn btn-blue" data-x="yes" type="button">Confirm</button></div>`);
    const box = el("modal-box"), sel = el("lm-renew-months");
    const upd = () => { el("lm-renew-price").textContent = r.price == null ? "unknown" : money(Math.round(r.price * +sel.value * 100) / 100); };
    sel.addEventListener("change", upd); upd();
    box.querySelector('[data-x="no"]').onclick = closeModal;
    box.querySelector('[data-x="yes"]').onclick = e => { e.target.disabled = true; const months = +sel.value; closeModal(); act(r.id, "renew", {months}, "Licence renewed for " + periodText(months)); };
  }

  function askInput(title, label, attrs, onYes, help) {
    openModal(`<div class="modal-h"><h2>${esc(title)}</h2>${help ? `<p>${esc(help)}</p>` : ""}</div>
      <form id="lm-ask" class="lm-ask"><label>${esc(label)}${attrs}</label><p class="lm-modal-error" id="lm-ask-err" role="alert"></p>
      <div class="modal-f"><button class="btn" type="button" id="lm-ask-no">Cancel</button><button class="btn btn-blue" type="submit">Continue</button></div></form>`);
    el("lm-ask-no").onclick = closeModal;
    el("lm-ask").onsubmit = e => { e.preventDefault(); const v = el("lm-ask").querySelector("input,select").value; try { onYes(v); } catch (err) { el("lm-ask-err").textContent = err.message; } };
    const first = el("lm-ask").querySelector("input,select"); if (first) first.focus();
  }

  function copyButtons(scope) {
    scope.querySelectorAll("[data-copy]").forEach(b => b.onclick = async () => {
      try { await navigator.clipboard.writeText(b.dataset.copy); b.textContent = "Copied"; setTimeout(() => { b.textContent = "Copy"; }, 1500); }
      catch (e) { toast("Copy failed", "Select the command and copy it by hand.", "err"); }
    });
  }

  function editLicence(r) {
    const prods = D.catalog.map(p => `<option value="${esc(p.key)}" data-img="${esc(p.image)}">${esc(p.label)}</option>`).join("");
    openModal(`<div class="modal-h"><h2>${r ? "Edit licence" : "Add a licence by hand"}</h2><p>${r ? esc(r.label + " · " + r.ip) : "Only for a licence the panel list does not show. Licences in the panel are added automatically."}</p></div>
      <form id="lm-edit" class="lm-edit-grid">
        ${r ? "" : `<label class="lm-wide">Product<select class="input" name="product" id="lm-edit-product" required>${prods}</select></label>
        <label>Server IP<input class="input" name="ip" required inputmode="decimal"></label>
        <label>Bundle name (if it is part of a bundle)<input class="input" name="bundle" placeholder="ABC-DEFG-12345"></label>`}
        <label>Expiry date (from the panel)<input class="input" name="expires_on" type="date" value="${esc(r ? r.expires_on || "" : "")}" required></label>
        <label class="lm-wide">Note<input class="input" name="note" maxlength="300" value="${esc(r ? r.note : "")}"></label>
        <p class="lm-modal-error lm-wide" id="lm-edit-err" role="alert"></p>
        <div class="modal-f lm-wide"><button class="btn" type="button" id="lm-edit-no">Cancel</button><button class="btn btn-blue" type="submit">Save</button></div></form>`);
    if (!r) enhance(el("lm-edit-product"));
    el("lm-edit-no").onclick = closeModal;
    el("lm-edit").onsubmit = async e => {
      e.preventDefault();
      const body = Object.fromEntries(new FormData(e.target));
      try { await call(r ? `/api/lm/licence/${r.id}` : "/api/lm/licence", body); closeModal(); toast("Saved", "", "ok"); refresh(); }
      catch (err) { el("lm-edit-err").textContent = err.message; }
    };
  }

  el("lm-table").addEventListener("change", e => {
    const t = e.target;
    if (t.dataset.lmSel) { t.checked ? selected.add(t.dataset.lmSel) : selected.delete(t.dataset.lmSel); renderTable(); }
    if (t.dataset.lmAuto) act(byId(t.dataset.lmAuto).id, "autorenew", {on: t.checked}, t.checked ? "Auto-renew on" : "Auto-renew off");
  });
  el("lm-table").addEventListener("click", e => {
    const b = e.target.closest("button"); if (!b) return;
    const d = b.dataset, r = byId(d.lmRenew || d.lmCancel || d.lmUndo || d.lmIp || d.lmDel || d.lmClear);
    if (!r) return;
    if (d.lmRenew) askRenew(r);
    else if (d.lmCancel) confirmDialog("Cancel this licence?", `${r.label} on ${r.ip} keeps working until ${day(r.expires_on)} and then ends. It will not be renewed. Nothing is sent to the provider, so you can undo this before that date.`, () => act(r.id, "cancel", {}, "Cancelled"), true);
    else if (d.lmUndo) act(r.id, "cancel", {undo: true}, "Cancellation undone");
    else if (d.lmIp) askInput("Change licence IP", "New IP address", '<input class="input" inputmode="decimal" required>', v => {
      closeModal(); confirmMoney("Change IP", [["Licence", r.label], ["From", r.ip], ["To", v.trim()]], r.images, () => act(r.id, "ip", {new_ip: v.trim()}, "IP changed"));
    }, "The provider may limit how often an IP can be changed.");
    else if (d.lmClear) confirmDialog("Clear the warning?", "Only do this after you checked the panel. The next automatic sync reads the real expiry.", () => act(r.id, "clear", {}, "Warning cleared"));
    else if (d.lmDel) confirmDialog("Remove from the tool?", `${r.label} on ${r.ip} is removed from this list. Its history and invoices stay. Nothing is sent to the provider.`, async () => {
      try { await call(`/api/lm/licence/${r.id}/delete`, {}); toast("Removed", "", "ok"); } catch (err) { fail("Not removed", err); } refresh();
    }, true);
  });
  el("lm-select-all").onchange = e => { selected = e.target.checked ? new Set(filtered().map(r => String(r.id))) : new Set(); renderTable(); };
  ["lm-f-product", "lm-f-status", "lm-f-auto"].forEach(id => el(id).addEventListener("change", renderTable));
  el("lm-q").addEventListener("input", renderTable);
  el("lm-reset").onclick = () => { ["lm-q", "lm-f-product", "lm-f-status", "lm-f-auto"].forEach(id => { el(id).value = ""; }); paint(el("lm-f-product")); renderTable(); };
  el("lm-add").onclick = () => editLicence(null);

  async function download(url, name) {
    try {
      const r = await fetch(url, {headers: {"X-Suite-User": PAGE_USER}, cache: "no-store"});
      if (!r.ok) { let m = "Download failed."; try { m = (await r.json()).error || m; } catch (e) { /* not JSON */ } throw new Error(m); }
      const a = document.createElement("a"), href = URL.createObjectURL(await r.blob());
      a.href = href; a.download = name; a.click(); setTimeout(() => URL.revokeObjectURL(href), 1500);
    } catch (e) { fail("Download failed", e); }
  }
  el("lm-export").onclick = () => download("/api/lm/export?what=licences&ids=" + filtered().map(r => r.id).join(","), "licences.csv");
  el("lm-export-selected").onclick = () => download("/api/lm/export?what=licences&ids=" + [...selected].join(","), "licences-selected.csv");

  // ---- sync ------------------------------------------------------------------------------------------
  el("lm-sync").onclick = async () => {
    el("lm-sync").disabled = true;
    try {
      const r = await call("/api/lm/sync", {});
      toast("Synced", `${r.count} licence(s) in the panel · ${r.new.length} new · ${r.changed} expiry date(s) updated.`, "ok");
    } catch (e) { fail("Sync failed", e); }
    el("lm-sync").disabled = false;
    refresh();
  };
  el("lm-refresh").onclick = () => refresh();

  // ---- buy -------------------------------------------------------------------------------------------
  const bundleText = b => `${b.name} · ${(b.product_labels || []).join(" + ") || "products not listed"} · ${money(b.monthly)}/month`;
  function renderBuy() {
    const p = el("lm-buy-product").value, b = el("lm-buy-bundle").value, m = el("lm-buy-months").value || "1";
    el("lm-buy-months").innerHTML = (D.periods || [1]).map(x => `<option value="${x}">${periodText(x)}</option>`).join("");
    el("lm-buy-months").value = [...el("lm-buy-months").options].some(o => o.value === m) ? m : "1";
    el("lm-buy-product").innerHTML = D.catalog.map(c => `<option value="${esc(c.key)}" data-img="${esc(c.image)}">${esc(c.label)} · ${money(c.price)}/month</option>`).join("");
    el("lm-buy-bundle").innerHTML = D.bundles.length ? D.bundles.map(x => `<option value="${esc(x.name)}" data-img="${esc((x.images || []).join(","))}">${esc(bundleText(x))}</option>`).join("")
      : '<option value="">No bundles in your reseller panel</option>';
    if (p) el("lm-buy-product").value = p;
    if (b && D.bundles.some(x => x.name === b)) el("lm-buy-bundle").value = b;
    enhance(el("lm-buy-product")); enhance(el("lm-buy-bundle"));
    renderPrices(); renderBundles(); buySummary();
  }
  async function reloadBundles() {
    if (!D || !D.can_act || !D.settings.has_token) return;
    try { const r = await call("/api/lm/bundles", {}); D.bundles = r.bundles; renderBuy(); renderPriceList(); }
    catch (e) { /* the last known list stays; the error shows on the next sync */ }
  }
  function renderPrices() {
    const q = el("lm-price-q").value.toLowerCase().trim();
    el("lm-price-table").querySelector("tbody").innerHTML = D.catalog.filter(p => !q || p.label.toLowerCase().includes(q) || p.key.includes(q))
      .map(p => `<tr><td><div class="lm-prod">${logos([p.image])}<span>${esc(p.label)}</span></div></td><td>${money(p.price)}</td><td>${D.can_act ? `<button class="btn btn-xs" type="button" data-lm-pick="${esc(p.key)}">Choose</button>` : ""}</td></tr>`).join("");
  }
  function renderBundles() {
    el("lm-bundle-table").querySelector("tbody").innerHTML = D.bundles.length ? D.bundles.map(b => `<tr>
        <td><span class="lm-bundle-logos">${logos(b.images)}</span></td>
        <td><b class="lm-mono lm-bundle-no">${esc(b.name)}</b><ul class="lm-bundle-items">${(b.product_labels || []).map(t => `<li>${esc(t)}</li>`).join("") || "<li>—</li>"}</ul></td><td class="lm-nowrap"><b>${money(b.monthly)}</b></td>
        <td>${D.can_act ? `<button class="btn btn-xs" type="button" data-lm-pick-bundle="${esc(b.name)}">Choose</button>` : ""}</td></tr>`).join("")
      : '<tr><td colspan="4">No bundles. Create one in the reseller panel; it appears here by itself.</td></tr>';
  }
  function buyChoice() {
    const months = +el("lm-buy-months").value || 1;
    const withPeriod = c => c && Object.assign(c, {months, monthly: c.price, price: c.price == null ? null : Math.round(c.price * months * 100) / 100, body: Object.assign(c.body, {months})});
    if (buyKind === "bundle") { const b = D.bundles.find(x => x.name === el("lm-buy-bundle").value); return withPeriod(b ? {name: b.name, sub: (b.product_labels || []).join(" + "), price: b.monthly, images: b.images, body: {bundle: b.name}} : null); }
    const p = D.catalog.find(x => x.key === el("lm-buy-product").value);
    return withPeriod(p ? {name: p.label, sub: "", price: p.price, images: [p.image], body: {product: p.key}} : null);
  }
  function buySummary() {
    const c = buyChoice(), bal = D.balance.value;
    el("lm-buy-summary").innerHTML = c ? `<div class="lm-summary-head">${logos(c.images)}</div>
      <div><span>${esc(c.name)}${c.sub ? `<small>${esc(c.sub)}</small>` : ""}</span><b>${money(c.monthly)} / month</b></div>
      <div><span>Period</span><b>${periodText(c.months)}</b></div>
      <div><span>Total</span><b>${money(c.price)}</b></div>
      <div><span>Reseller balance</span><b class="${bal != null && bal < (c.price || 0) ? "lm-warn-text" : ""}">${bal == null ? "unknown" : money(bal)}</b></div>` : '<span class="muted">Choose a product.</span>';
  }
  el("lm-buy-kind").addEventListener("click", e => {
    const b = e.target.closest("[data-lm-kind]"); if (!b) return;
    buyKind = b.dataset.lmKind;
    el("lm-buy-kind").querySelectorAll(".seg-btn").forEach(x => x.classList.toggle("active", x === b));
    el("lm-buy-product-wrap").hidden = buyKind !== "single"; el("lm-buy-bundle-wrap").hidden = buyKind !== "bundle";
    buySummary();
  });
  ["lm-buy-product", "lm-buy-bundle", "lm-buy-months"].forEach(id => el(id).addEventListener("change", buySummary));
  el("lm-price-q").addEventListener("input", renderPrices);
  el("lm-price-table").addEventListener("click", e => {
    const b = e.target.closest("[data-lm-pick]"); if (!b) return;
    el("lm-buy-kind").querySelector('[data-lm-kind="single"]').click(); el("lm-buy-product").value = b.dataset.lmPick; paint(el("lm-buy-product")); buySummary(); el("lm-buy-ip").focus();
  });
  el("lm-bundle-table").addEventListener("click", e => {
    const b = e.target.closest("[data-lm-pick-bundle]"); if (!b) return;
    el("lm-buy-kind").querySelector('[data-lm-kind="bundle"]').click(); el("lm-buy-bundle").value = b.dataset.lmPickBundle; paint(el("lm-buy-bundle")); buySummary();
    el("lm-buy-form").scrollIntoView({behavior: "smooth", block: "start"}); el("lm-buy-ip").focus({preventScroll: true});
  });
  el("lm-buy-form").onsubmit = e => {
    e.preventDefault();
    const c = buyChoice(), ip = el("lm-buy-ip").value.trim();
    if (!c) return toast("Choose a product", "", "err");
    if (!/^\d{1,3}(\.\d{1,3}){3}$/.test(ip)) return toast("Check the IP", "Enter the server's IPv4 address.", "err");
    const bal = D.balance.value;
    confirmMoney("Order a licence", [["Product", c.name + (c.sub ? " (" + c.sub + ")" : "")], ["Server IP", ip], ["Period", periodText(c.months)], ["Price", money(c.price)],
      ["Balance after", bal == null ? "unknown" : money(bal - (c.price || 0))], ["Auto-renew", el("lm-buy-auto").checked ? "On" : "Off"]], c.images, async () => {
      try {
        const r = await call("/api/lm/buy", Object.assign({ip, auto_renew: el("lm-buy-auto").checked}, c.body));
        toast("Licence ordered", r.message || "Install it on the server next (Commands).", "ok");
        el("lm-buy-ip").value = ""; show("licences");
      } catch (err) { fail(err.message.includes("No answer") ? "No answer - check the panel" : "Order failed", err); }
      refresh();
    });
  };

  // ---- price list tab ---------------------------------------------------------------------------------
  function renderPriceList() {
    const q = el("lm-pl-q").value.toLowerCase().trim();
    const tag = D.can_act ? "button" : "article";
    const card = (imgs, title, sub, price, pick) => `<${tag} class="lm-card${D.can_act ? " lm-card-pick" : ""}" ${D.can_act ? `type="button" ${pick} aria-label="Order ${esc(title)}"` : ""}><span class="lm-card-logos">${logos(imgs)}</span><b>${esc(title)}</b>${sub ? `<small>${esc(sub)}</small>` : ""}<span class="lm-card-price">${money(price)}<em>/month</em></span></${tag}>`;
    el("lm-pl-products").innerHTML = D.catalog.filter(p => !q || p.label.toLowerCase().includes(q)).map(p => card([p.image], p.label, "", p.price, `data-lm-go-product="${esc(p.key)}"`)).join("") || '<p class="muted">No product matches.</p>';
    el("lm-pl-bundles").innerHTML = D.bundles.length ? D.bundles.map(b => card(b.images, b.name, (b.product_labels || []).join(" + "), b.monthly, `data-lm-go-bundle="${esc(b.name)}"`)).join("")
      : '<p class="muted">No bundles in your reseller panel.</p>';
    el("lm-pl-bundle-note").textContent = "From your reseller panel, kept up to date automatically.";
  }
  el("lm-pl-q").addEventListener("input", renderPriceList);
  // Price List: a click opens Buy Licence with that product (or bundle) already chosen.
  function goBuy(kind, value) {
    show("buy");
    el("lm-buy-kind").querySelector(`[data-lm-kind="${kind}"]`).click();
    const sel = el(kind === "bundle" ? "lm-buy-bundle" : "lm-buy-product");
    sel.value = value; paint(sel); buySummary();
    window.scrollTo({top: 0, behavior: "smooth"});
    el("lm-buy-ip").focus({preventScroll: true});
  }
  ["lm-pl-products", "lm-pl-bundles"].forEach(id => el(id).addEventListener("click", e => {
    const c = e.target.closest("[data-lm-go-product],[data-lm-go-bundle]"); if (!c) return;
    c.dataset.lmGoBundle ? goBuy("bundle", c.dataset.lmGoBundle) : goBuy("single", c.dataset.lmGoProduct);
  }));

  // ---- commands tab ------------------------------------------------------------------------------------
  let cmdOpen = new Set();
  // Outline terminal icon in the same white chip as the product logos, for lists without a product (e.g. Before you start).
  const CMD_ICON = '<span class="lm-logo lm-logo-icon" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="16" rx="3"/><path d="m7 9 3 3-3 3"/><path d="M12.5 15H17"/></svg></span>';
  function renderCommands() {
    const q = el("lm-cmd-q").value.toLowerCase().trim();
    const groups = D.commands.filter(g => !q || g.title.toLowerCase().includes(q) || (g.remove && ("remove " + g.remove).toLowerCase().includes(q)) || g.commands.some(c => (c.label + " " + c.command).toLowerCase().includes(q)));
    const per = Math.ceil(groups.length / 2) || 1;
    const cols = [groups.slice(0, per), groups.slice(per)];
    el("lm-cmd-cols").innerHTML = cols.map(col => `<div class="lm-cmd-col">${col.map(g => `<details class="lm-cmd-group" data-title="${esc(g.title)}" ${cmdOpen.has(g.title) || q ? "open" : ""}>
      <summary><span class="lm-cmd-logo">${g.images && g.images.length ? logos(g.images) : CMD_ICON}</span><span class="lm-cmd-title">${esc(g.title)}</span><em>${g.commands.length}</em><svg class="lm-cmd-caret" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg></summary>
      <div class="lm-cmd-body">${g.note ? `<p class="muted">${esc(g.note)}</p>` : ""}
      ${g.commands.map(c => `<div class="lm-cmd-row"><span>${esc(c.label)}</span><code>${esc(c.command)}</code><button class="btn btn-xs" type="button" data-copy="${esc(c.command)}">Copy</button></div>`).join("")}
      ${g.remove ? `<div class="lm-cmd-row lm-cmd-remove"><span>Remove only this licence</span><p>${esc(g.remove)}</p></div>` : ""}</div>
    </details>`).join("")}</div>`).join("");
    copyButtons(el("lm-cmd-cols"));
  }
  el("lm-cmd-cols").addEventListener("toggle", e => { const d = e.target; if (d.dataset && d.dataset.title) { d.open ? cmdOpen.add(d.dataset.title) : cmdOpen.delete(d.dataset.title); } }, true);
  // Smooth open / close (the browser's own <details> toggle has no animation).
  const reduceMotion = () => window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  el("lm-cmd-cols").addEventListener("click", e => {
    const sum = e.target.closest("summary"); if (!sum) return;
    const d = sum.parentElement, body = d.querySelector(".lm-cmd-body");
    if (!body || reduceMotion() || !body.animate) return;
    e.preventDefault();
    if (d._anim) { d._anim.cancel(); d._anim = null; }
    const opts = {duration: 280, easing: "cubic-bezier(.22,.8,.24,1)"};
    if (d.open && !d.classList.contains("lm-closing")) {
      d.classList.add("lm-closing");
      d._anim = body.animate([{height: body.offsetHeight + "px", opacity: 1}, {height: "0px", opacity: 0}], opts);
      d._anim.onfinish = () => { d.open = false; d.classList.remove("lm-closing"); d._anim = null; };
    } else {
      d.classList.remove("lm-closing"); d.open = true;
      d._anim = body.animate([{height: "0px", opacity: 0}, {height: body.offsetHeight + "px", opacity: 1}], opts);
      d._anim.onfinish = () => { d._anim = null; };
    }
  });
  el("lm-cmd-q").addEventListener("input", renderCommands);
  el("lm-cmd-open").onclick = () => { D.commands.forEach(g => cmdOpen.add(g.title)); renderCommands(); };
  el("lm-cmd-close").onclick = () => { cmdOpen = new Set(); renderCommands(); };

  // ---- monthly spend (Overview) -----------------------------------------------------------------------
  const MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"];
  async function loadSpend() {
    const sel = el("lm-spend-year");
    try {
      const r = await call("/api/lm/spend" + (sel.value ? "?year=" + encodeURIComponent(sel.value) : ""));
      const keep = String(r.year);
      sel.innerHTML = r.years.map(y => `<option value="${y}">${y}</option>`).join("");
      sel.value = keep;
      el("lm-spend-table").querySelector("tbody").innerHTML = r.months.slice().reverse()
        .map(m => `<tr class="lm-spend-row" data-lm-month="${m.month}" data-year="${r.year}" tabindex="0"><td>${MONTHS[m.month - 1]}</td><td>${money(m.opening)}</td><td>${m.deposit ? "+" + money(m.deposit) : money(0)}</td><td>${money(m.spend)}</td><td>${money(m.closing)}</td></tr>`).join("");
      el("lm-spend-deposit").textContent = r.deposit ? "+" + money(r.deposit) : money(0);
      el("lm-spend-total").textContent = money(r.spend);
    } catch (e) { fail("Monthly spend unavailable", e); }
  }
  el("lm-spend-year").addEventListener("change", loadSpend);

  async function openMonth(year, month) {
    let m;
    try { m = await call(`/api/lm/spend/month?year=${encodeURIComponent(year)}&month=${encodeURIComponent(month)}`); }
    catch (e) { return fail("Month unavailable", e); }
    const line = (k, v, cls) => `<div class="lm-line ${cls || ""}"><span>${esc(k)}</span><b>${esc(v)}</b></div>`;
    const days = m.days.map(d => `<div class="lm-day"><h4>${esc(day(d.date))}</h4>${d.items.map(t =>
        `<div class="lm-txn ${t.kind}"><span>${esc(t.time)}</span><div>${esc(t.label)}${t.sub ? `<small>${esc(t.sub)}</small>` : ""}</div><b>${t.kind === "deposit" ? "+" : "-"}${esc(money(t.amount))}</b>${t.pdf ? `<button class="btn btn-xs lm-txn-pdf" type="button" data-lm-pdf="${esc(t.pdf)}" data-name="${esc(t.number)}" aria-label="Download invoice ${esc(t.number)} as PDF">PDF</button>` : '<span class="lm-txn-nopdf"></span>'}</div>`).join("")}</div>`).join("");
    openModal(`<div class="modal-h"><h2>${esc(MONTHS[m.month - 1] + " " + m.year)}</h2></div>
      <div class="lm-month">
        ${line("Balance at month start", money(m.opening))}
        ${days || '<p class="muted">No recharges or payments this month.</p>'}
        ${line("Recharged", "+" + money(m.deposit), "lm-sum")}
        ${line("Spent", "-" + money(m.spend))}
        ${line(m.current ? "Balance now" : "Balance at month end", money(m.closing), "lm-sum")}
      </div>
      <div class="modal-f"><button class="btn" data-x="close" type="button">Close</button></div>`);
    el("modal-box").querySelector('[data-x="close"]').onclick = closeModal;
    el("modal-box").querySelector(".lm-month").addEventListener("click", e => { const b = e.target.closest("[data-lm-pdf]"); if (b) download(b.dataset.lmPdf, b.dataset.name + ".pdf"); });
  }
  const spendBody = el("lm-spend-table").querySelector("tbody");
  spendBody.addEventListener("click", e => { const tr = e.target.closest("[data-lm-month]"); if (tr) openMonth(tr.dataset.year, tr.dataset.lmMonth); });
  spendBody.addEventListener("keydown", e => { const tr = e.target.closest("[data-lm-month]"); if (tr && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); openMonth(tr.dataset.year, tr.dataset.lmMonth); } });

  // ---- balance + invoices ------------------------------------------------------------------------------
  function dateArgs(prefix) {
    const p = new URLSearchParams();
    for (const [k, id] of [["q", prefix + "-q"], ["from", prefix + "-from"], ["to", prefix + "-to"]]) if (el(id) && el(id).value) p.set(k, el(id).value);
    return p;
  }
  function renderBalance() {
    const b = D.balance;
    el("lm-balance").textContent = b.value == null ? "Waiting for the first sync" : money(b.value);
    el("lm-balance-note").textContent = b.value == null ? "" : "Reseller account balance, read " + when(b.set_at) + (D.level ? " · level " + D.level : "");
  }
  async function loadBilling() {
    if (!D) return;
    renderBalance();
    try {
      const p = dateArgs("lm-inv"); if (el("lm-inv-kind").value) p.set("kind", el("lm-inv-kind").value);
      const inv = await call("/api/lm/invoices?" + p);
      el("lm-inv-table").querySelector("tbody").innerHTML = inv.rows.length ? inv.rows.map(r => `<tr><td class="lm-mono">${esc(r.number)}</td><td>${esc(r.when)}</td><td>${esc(r.kind_label)}${r.reference === "Made in the reseller panel" ? "<small>in the panel</small>" : ""}</td><td><div class="lm-prod">${logos(r.images)}<div>${esc(r.description)}<small>${esc(r.ip)}${r.product_text ? " · " + esc(r.product_text) : ""}</small></div></div></td><td>${r.period_from ? esc(day(r.period_from) + " → " + day(r.period_to)) : r.period_to ? "until " + esc(day(r.period_to)) : "—"}</td><td class="lm-amt ${r.kind === "recharge" ? "plus" : "minus"}">${r.amount ? (r.kind === "recharge" ? "+" : "-") : ""}${money(Math.abs(r.amount))}</td><td><button class="btn btn-xs" type="button" data-lm-pdf="${esc(r.pdf)}" data-name="${esc(r.number)}">PDF</button></td></tr>`).join("")
        : '<tr><td colspan="7">No invoices yet. Orders and renewals (made here or in the panel) appear here.</td></tr>';
      const sum = k => inv.rows.reduce((t, r) => t + ((r.kind === "recharge") === k ? r.amount : 0), 0);
      el("lm-inv-count").textContent = `${inv.rows.length} invoice(s) · spent -${money(sum(false))} · recharged +${money(sum(true))}`;
    } catch (e) { fail("Could not load invoices", e); }
  }
  ["lm-inv-from", "lm-inv-to", "lm-inv-kind"].forEach(id => el(id).addEventListener("change", loadBilling));
  el("lm-inv-q").addEventListener("input", () => { clearTimeout(el("lm-inv-q")._t); el("lm-inv-q")._t = setTimeout(loadBilling, 300); });
  el("lm-inv-reset").onclick = () => { ["lm-inv-q", "lm-inv-from", "lm-inv-to", "lm-inv-kind"].forEach(id => { el(id).value = ""; }); loadBilling(); };
  el("lm-inv-table").addEventListener("click", e => { const b = e.target.closest("[data-lm-pdf]"); if (b) download(b.dataset.lmPdf, b.dataset.name + ".pdf"); });
  el("lm-inv-export").onclick = () => { const p = dateArgs("lm-inv"); p.set("what", "invoices"); if (el("lm-inv-kind").value) p.set("kind", el("lm-inv-kind").value); download("/api/lm/export?" + p, "invoices.csv"); };

  // ---- history ---------------------------------------------------------------------------------------
  function fillHistoryFilter() { setOptions("lm-hist-licence", D.licences.map(r => [String(r.id), `${r.label} · ${r.ip}`, r.images]), "All licences"); enhance(el("lm-hist-licence")); }
  async function loadHistory() {
    const p = dateArgs("lm-hist"); if (el("lm-hist-licence").value) p.set("licence", el("lm-hist-licence").value);
    try {
      const h = await call("/api/lm/history?" + p);
      const imgOf = e => { const r = D.licences.find(x => x.ip === e.ip && (x.bundle ? x.bundle === e.bundle : x.product === e.product)); return r ? r.images : imagesOfKey(e.product); };
      el("lm-hist-table").querySelector("tbody").innerHTML = h.rows.length ? h.rows.map(e => `<tr><td>${esc(e.when)}</td><td><div class="lm-prod">${logos(imgOf(e), "lm-logo-sm")}<div>${esc(e.label || "—")}<small>${esc(e.ip || "")}</small></div></div></td><td>${esc(e.kind)}</td><td>${esc(e.detail)}</td><td>${e.amount == null ? "" : money(e.amount)}</td><td>${esc(e.actor)}</td><td class="lm-trash-col">${D.admin ? `<button class="lm-trash" type="button" data-lm-hdel="${e.id}" aria-label="Delete this history row" title="Delete this row">${TRASH}</button>` : ""}</td></tr>`).join("")
        : '<tr><td colspan="7">No history matches.</td></tr>';
    } catch (e) { fail("History unavailable", e); }
  }
  const TRASH = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 6h18"/><path d="M8 6V4h8v2"/><path d="M19 6l-1 14H6L5 6"/><path d="M10 11v6M14 11v6"/></svg>';
  el("lm-hist-table").addEventListener("click", async e => {
    const b = e.target.closest("[data-lm-hdel]"); if (!b) return;
    b.disabled = true;
    const row = b.closest("tr");
    try {
      await call("/api/lm/history/delete", {id: +b.dataset.lmHdel});
      row.classList.add("lm-row-out");
      setTimeout(() => { row.remove(); if (!el("lm-hist-table").querySelector("tbody tr")) loadHistory(); }, 220);
    } catch (err) { b.disabled = false; fail("Not deleted", err); }
  });
  el("lm-hist-clear").onclick = () => confirmDialog("Clear all history?", "Every history row is deleted for good. Licences, invoices and the balance are not touched.", async () => {
    try { const r = await call("/api/lm/history/clear", {}); toast("History cleared", `${r.removed} row(s) deleted.`, "ok"); } catch (err) { fail("Not cleared", err); }
    loadHistory();
  }, true);
  ["lm-hist-licence", "lm-hist-from", "lm-hist-to"].forEach(id => el(id).addEventListener("change", loadHistory));
  el("lm-hist-q").addEventListener("input", () => { clearTimeout(el("lm-hist-q")._t); el("lm-hist-q")._t = setTimeout(loadHistory, 300); });
  el("lm-hist-reset").onclick = () => { ["lm-hist-licence", "lm-hist-q", "lm-hist-from", "lm-hist-to"].forEach(id => { el(id).value = ""; }); paint(el("lm-hist-licence")); loadHistory(); };
  el("lm-hist-export").onclick = () => { const p = dateArgs("lm-hist"); p.set("what", "history"); if (el("lm-hist-licence").value) p.set("licence", el("lm-hist-licence").value); download("/api/lm/export?" + p, "licence-history.csv"); };

  // ---- account status (Settings) ----------------------------------------------------------------------
  let statusAt = 0;
  async function loadStatus(force) {
    if (!D || !D.can_act || !D.settings.has_token || (!force && Date.now() - statusAt < 60000)) return;
    statusAt = Date.now();
    el("lm-status-check").disabled = true;
    try {
      const r = await call("/api/lm/account_status");
      const src = k => r[k + "_source"] ? " (" + r[k + "_source"] + ")" : "";
      const rows = [["Status", r.status || r.status_error || "—"], ["Balance", r.balance != null ? money(r.balance) + src("balance") : (r.balance_error || "—")],
        ["Level", r.level ? r.level + src("level") : (r.level_error || "—")], ["Checked", when(r.checked_at)]];
      el("lm-status").innerHTML = rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd class="lm-pre">${esc(v)}</dd>`).join("");
    } catch (e) { el("lm-status").innerHTML = `<dt>Status</dt><dd class="lm-warn-text">${esc(e.message)}</dd>`; }
    el("lm-status-check").disabled = false;
  }
  el("lm-status-check").onclick = () => loadStatus(true);

  // ---- settings --------------------------------------------------------------------------------------
  let settingsDirty = false, relayChecked = false;
  function renderSettings() {
    const s = D.settings, p = D.prefs;
    if (!settingsDirty) { el("lm-p-days").value = p.reminder_days; el("lm-p-seconds").value = p.toast_seconds; el("lm-p-on").checked = p.notifications; }
    if (!D.admin) return;
    el("lm-token-state").textContent = s.has_token ? (D.token_ok ? "A token is saved and was accepted " + when(D.token_ok.at) + "." : "A token is saved.") : "No token saved yet.";
    el("lm-token-clear").hidden = !s.has_token; el("lm-test").disabled = !s.has_token;
    if (!settingsDirty) {
      el("lm-s-auto").checked = s.auto_renew; el("lm-s-days").value = s.renew_days;
      el("lm-s-limit").value = s.monthly_limit; el("lm-s-low").value = s.low_balance; el("lm-s-business").value = s.business || "";
      el("lm-s-emails").value = (s.alert_emails || []).join(", ");
    }
    if (!relayChecked) {      // once per page load, not on every redraw
      relayChecked = true;
      api("/api/uc/mail_relay").then(r => { el("lm-s-relay").textContent = r && r.relay && r.relay.configured ? "Emails go out through the relay saved in Update Center." : "No email relay is saved (Update Center > Email relay). Alerts are shown here only."; }).catch(() => { relayChecked = false; });
    }
  }
  ["lm-auto-form", "lm-prefs-form"].forEach(id => el(id).addEventListener("input", () => { settingsDirty = true; }));
  async function saveSettings(body, okText) {
    try { const r = await call("/api/lm/settings", body); D.settings = r.settings; settingsDirty = false; toast(okText, "", "ok"); } catch (e) { fail("Not saved", e); }
    refresh();
  }
  el("lm-token-form").onsubmit = e => {
    e.preventDefault();
    const t = el("lm-token").value.trim(); if (!t) return toast("Paste the token first", "", "err");
    el("lm-token").value = "";
    saveSettings({token: t}, "Token saved");
  };
  el("lm-token-clear").onclick = () => confirmDialog("Remove the token?", "The tool can no longer read or renew licences until you add it again. Licences, history and invoices are kept.", () => saveSettings({clear_token: true}, "Token removed"), true);
  el("lm-test").onclick = async () => {
    el("lm-test").disabled = true;
    try { const r = await call("/api/lm/test", {}); toast("Connection works", `The provider accepted the token. ${r.bundles.length} bundle(s) read.`, "ok"); } catch (e) { fail("Connection failed", e); }
    el("lm-test").disabled = false; refresh();
  };
  el("lm-auto-form").onsubmit = e => {
    e.preventDefault();
    const body = {auto_renew: el("lm-s-auto").checked, renew_days: +el("lm-s-days").value,
      monthly_limit: +el("lm-s-limit").value, low_balance: +el("lm-s-low").value, business: el("lm-s-business").value, alert_emails: el("lm-s-emails").value};
    const go = () => saveSettings(body, "Automation saved");
    if (!D.settings.auto_renew && body.auto_renew) confirmDialog("Turn automatic renewals on?", "Licences with auto-renew on are renewed and paid from your reseller balance without asking, within the monthly limit.", go);
    else go();
  };
  el("lm-prefs-form").onsubmit = async e => {
    e.preventDefault();
    try {
      const r = await call("/api/lm/prefs", {reminder_days: +el("lm-p-days").value, toast_seconds: +el("lm-p-seconds").value, notifications: el("lm-p-on").checked});
      D.prefs = r.prefs; settingsDirty = false; toast("Reminders saved", "", "ok"); dismissed.clear(); noticeKey = ""; checkReminders(); refresh();
    } catch (err) { fail("Not saved", err); }
  };

  // ---- expiry reminders (popup after login and while signed in) ----------------------------------------
  const dismissed = new Set();
  let notice = null, noticeKey = "", noticeTimer = 0;
  const rKey = r => r.id + ":" + r.expires_on + ":" + r.status;
  async function checkReminders() {
    if (!ready) return;
    try {
      const r = await api("/api/lm/reminders"); if (!r.ok) return;
      const rows = r.rows.filter(x => !dismissed.has(rKey(x)));
      const key = rows.map(rKey).join("|") + ":" + r.prefs.toast_seconds;
      if (key === noticeKey) return;
      if (notice) notice.remove(); clearTimeout(noticeTimer); notice = null; noticeKey = key;
      if (!rows.length) return;
      notice = document.createElement("div"); notice.className = "toast lm-notice"; notice.setAttribute("role", "status");
      notice.innerHTML = `<button class="btn btn-xs lm-close" type="button" aria-label="Close licence reminder">×</button><div class="t-title">${rows.length} licence reminder${rows.length === 1 ? "" : "s"}</div>`
        + rows.map(x => `<div class="lm-notice-item">${logos(x.images, "lm-logo-sm")}<b>${esc(x.label)}</b> · ${esc(x.ip)}<div>${x.status === "expired" ? "Expired" : "Expires"} ${esc(day(x.expires_on))}${x.auto_renew_on ? " · auto-renew on" : ""}</div><button class="btn btn-xs" data-lm-snooze="${x.id}" type="button">Snooze 24 hours</button></div>`).join("")
        + '<button class="btn btn-sm" data-lm-open type="button">Open License Manager</button>';
      el("toasts").appendChild(notice);
      const close = () => { rows.forEach(x => dismissed.add(rKey(x))); if (notice) notice.remove(); notice = null; };
      notice.querySelector(".lm-close").onclick = close;
      notice.querySelector("[data-lm-open]").onclick = () => { switchView("licences"); setActiveNav("licences"); show("licences"); refresh(); };
      notice.querySelectorAll("[data-lm-snooze]").forEach(b => b.onclick = async () => {
        const res = await api("/api/lm/snooze", {id: +b.dataset.lmSnooze});
        if (res.ok) { noticeKey = ""; checkReminders(); } else toast("Could not snooze", res.error, "err");
      });
      if (r.prefs.toast_seconds > 0) noticeTimer = setTimeout(close, r.prefs.toast_seconds * 1000);
    } catch (e) { /* a failed reminder poll must not disturb other tools */ }
  }

  // ---- start -----------------------------------------------------------------------------------------
  enhance(el("lm-f-product"));
  try { const saved = localStorage.getItem(PAGE_KEY()); if (saved) show(saved); } catch (e) { /* private mode */ }
  const navBtn = document.querySelector('.nav-btn[data-view="licences"]');
  if (navBtn) navBtn.addEventListener("click", () => refresh());
  function initialize() { if (ready) return; ready = canUse("licences"); if (ready) { checkReminders(); refresh(); } }
  window.addEventListener("suite:ready", initialize);
  if (typeof ME !== "undefined" && ME) initialize();
  document.addEventListener("visibilitychange", () => { if (!document.hidden) checkReminders(); });
  // Live data while the page is open: the page asks every LIVE_POLL_MS; the server reads the reseller account
  // every second on its own (rc_licences.LIVE_SYNC_SECONDS). No toast for these quiet
  // refreshes; only the Sync button reports. Never redraws under an open dialog, image list or half-filled form.
  const LIVE_POLL_MS = 1000, REMINDER_POLL_MS = 60000;
  setInterval(() => {
    if (!ready || !root.classList.contains("active") || document.hidden) return;
    if (el("modal").hidden && !settingsDirty && !anyListOpen()) refresh(true);
  }, LIVE_POLL_MS);
  setInterval(() => { if (ready) checkReminders(); }, REMINDER_POLL_MS);
})();
