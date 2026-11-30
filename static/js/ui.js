/* ==========================================================================
   HostPilot — UI layer
   Pure presentation. It never touches a tool's logic: every control keeps its
   id / data-* hooks and the native <select> stays in the DOM (hidden), so
   app.js and wp_rebuild.js read and write values exactly as before.

   1. sidebar collapse        5. custom dropdowns (replace native <select>)
   2. breadcrumb + view icons 6. Ctrl+K quick jump
   3. nav group labels        7. ripple, cursor spotlight, count-up, theme fade
   4. one-line tooltips
   ========================================================================== */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const qs = (s, r = document) => r.querySelector(s);
  const qsa = (s, r = document) => Array.from(r.querySelectorAll(s));
  const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const store = {
    get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch (e) { /* private mode */ } },
  };
  // the page is drawn through CSS `zoom` (see --ui-zoom): geometry read from the browser is in
  // screen px, but px we write into style must be in zoomed px, so divide by this
  const Z = () => parseFloat(getComputedStyle(document.documentElement).zoom) || 1;
  const esc = (s) => String(s == null ? "" : s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const decode = (s) => { const t = document.createElement("textarea"); t.innerHTML = s; return t.value; };

  /* ----------------------------- 1. sidebar ----------------------------- */
  const sidebar = $("sidebar");
  const collapseBtn = $("sideCollapse");
  // each user of this browser keeps their own open / folded menu
  const SIDE_KEY = "suite_side_" + ((document.querySelector('meta[name="suite-user"]') || {}).content || "");
  function setCollapsed(on) {
    sidebar.classList.toggle("collapsed", on);
    document.body.classList.toggle("side-collapsed", on);
    if (collapseBtn) collapseBtn.setAttribute("aria-expanded", String(!on));
    store.set(SIDE_KEY, on ? "1" : "0");
  }
  if (sidebar && collapseBtn) {
    collapseBtn.addEventListener("click", () => setCollapsed(!sidebar.classList.contains("collapsed")));
    if (store.get(SIDE_KEY) === "1") setCollapsed(true);
    // the WordPress sub-menu needs the labels, so open the rail first
    const wp = $("wp-parent");
    if (wp) wp.addEventListener("click", () => { if (sidebar.classList.contains("collapsed")) setCollapsed(false); });
  }

  /* ------------------ 3. nav group labels follow access ------------------ */
  const nav = $("nav");
  function syncNavLabels() {
    if (!nav) return;
    let label = null, any = false;
    const flush = () => { if (label) label.hidden = !any; };
    Array.from(nav.children).forEach((k) => {
      if (k.classList.contains("nav-label")) { flush(); label = k; any = false; }
      else if (!k.hidden) any = true;
    });
    flush();
  }
  if (nav) {
    new MutationObserver(syncNavLabels).observe(nav, { subtree: true, attributes: true, attributeFilter: ["hidden"] });
    syncNavLabels();
    // staggered entrance
    qsa(".nav > *", nav).forEach((el, i) => el.style.setProperty("--i", i));
  }

  /* ------------------ 2. breadcrumb + icon on every view ------------------ */
  const crumbGrp = $("crumbGrp"), crumbTitle = $("crumbTitle");
  function navFor(viewName) {
    if (viewName === "wp") return qs(".nav-sub-btn.active") || $("wp-parent");
    return qs(`.nav-btn[data-view="${viewName}"]`);
  }
  let lastCrumb = "";
  function syncCrumb() {
    const v = qs(".view.active");
    if (!v || !crumbTitle) return;
    const name = v.id.replace(/^view-/, "");
    const h = qs("h1", v);
    const src = navFor(name);
    const grp = src ? (src.closest("[data-group]") || src).dataset.group || "" : "";
    const title = h ? h.textContent.trim() : "";
    const key = grp + "|" + title;
    if (key === lastCrumb) return;
    lastCrumb = key;
    crumbGrp.textContent = grp;
    crumbTitle.textContent = title;
    crumbTitle.classList.remove("swap"); void crumbTitle.offsetWidth; crumbTitle.classList.add("swap");
    document.title = title ? title + " — HostPilot" : "HostPilot";
  }
  const viewObs = new MutationObserver(syncCrumb);
  qsa(".view").forEach((v) => {
    viewObs.observe(v, { attributes: true, attributeFilter: ["class"] });
    // tool icon beside the title; the text is wrapped so the layout can flex
    const head = qs(".view-head", v);
    const left = head && head.firstElementChild;
    if (!left || left.classList.contains("vh-wrap")) return;
    const name = v.id.replace(/^view-/, "");
    const srcBtn = name === "wp" ? $("wp-parent") : qs(`.nav-btn[data-view="${name}"]`);
    const svg = srcBtn && qs("svg", srcBtn);
    if (!svg) return;
    const ico = document.createElement("span");
    ico.className = "vh-ico";
    ico.setAttribute("aria-hidden", "true");
    ico.appendChild(svg.cloneNode(true));
    const text = document.createElement("div");
    text.className = "vh-text";
    while (left.firstChild) text.appendChild(left.firstChild);
    left.classList.add("vh-wrap");
    left.append(ico, text);
  });
  document.addEventListener("click", (e) => { if (e.target.closest(".nav-btn, .nav-sub-btn")) setTimeout(syncCrumb, 0); });
  syncCrumb();
  // the first view is chosen after /api/me answers
  const firstPaint = setInterval(() => { syncCrumb(); }, 400);
  setTimeout(() => clearInterval(firstPaint), 6000);

  /* --------------------------- 4. one-line tips --------------------------- */
  const TIPS = [
    ["[data-import]", "Load a .txt / .csv list from your computer"],
    ["[data-paste]", "Paste the list from your clipboard"],
    ["[data-clear]", "Empty this list"],
    ["[data-clearcon]", "Clear the console log"],
    ["[data-summary]", "Full report of the latest run"],
    ["[data-export]", "Download these results as CSV"],
    ["[data-clear-results]", "Remove these results from the table"],
    ["[data-stop]", "Stop the running job"],
    ["[data-act='ssl-fetch-whm']", "Pull every domain from the working WHM servers"],
    ["[data-act='ssl-start']", "Create 15-year Origin certificates and install them in cPanel"],
    ["[data-act='dns-tpl-add']", "Add a record to the DNS template"],
    ["[data-act='dns-tpl-del']", "Remove the selected template record"],
    ["[data-act='dns-tpl-reset']", "Restore the default DNS template"],
    ["[data-act='cf-start']", "Add the domains to Cloudflare and apply the SSL settings"],
    ["[data-act='cf-fetch-zones']", "List every zone in the chosen Cloudflare account"],
    ["[data-act='cf-load-selected']", "Move the ticked zones into the queue"],
    ["[data-act='cf-load-all']", "Move every listed zone into the queue"],
    ["[data-act='cf-delete-selected']", "Delete the ticked zones from Cloudflare"],
    ["[data-act='db-start']", "Create the cPanel accounts and MySQL databases"],
    ["[data-sb-gen]", "Generate a strong random password"],
    ["[data-sb-show]", "Show or hide the password"],
    ["[data-act='sb-start']", "Build the sites: account, WordPress, Cloudflare and security"],
    ["[data-act='mig-fetch-whm']", "Pull the domains from the working WHM servers"],
    ["[data-act='mig-start']", "Point every A record to the new server IP"],
    ["[data-act='pur-fetch-zones']", "Load all zones of the chosen account"],
    ["[data-act='pur-fetch-whm']", "Pull the domains from the working WHM servers"],
    ["[data-act='pur-start']", "Purge the Cloudflare cache of every queued domain"],
    ["[data-act='dm-inspect']", "Find the domain in every Cloudflare account"],
    ["[data-act='dm-refresh']", "Reload this domain's zone, records and certificates"],
    ["[data-act='dm-delete-zone']", "Remove this zone from Cloudflare"],
    ["[data-act='dm-add-rec']", "Add a DNS record"],
    ["[data-act='dm-edit-rec']", "Edit the selected DNS record"],
    ["[data-act='dm-del-rec']", "Delete the selected DNS record"],
    ["[data-act='dm-revoke-cert']", "Revoke the selected Origin certificate"],
    ["[data-act='cf-acc-add']", "Connect another Cloudflare account"],
    ["[data-act='whm-srv-add']", "Connect another WHM server"],
    ["[data-act='storage-refresh']", "Re-read the saved output folders"],
    ["[data-act='storage-clear']", "Delete all saved output files"],
    ["[data-act='wp-scan']", "List the WordPress users of every site"],
    ["[data-act='wp-select-role']", "Tick every user with this role"],
    ["[data-act='wp-select-ids']", "Tick the users with these IDs"],
    ["[data-act='wp-apply']", "Apply the change to the ticked users"],
    ["[data-act='rd-scan']", "Check each site's HTTP to HTTPS redirect"],
    ["[data-act='rd-bulk-on']", "Switch the redirect on for the ticked sites"],
    ["[data-act='rd-bulk-off']", "Switch the redirect off for the ticked sites"],
    ["[data-act='sus-scan']", "List the cPanel accounts on the working server"],
    ["[data-act='sus-bulk-suspend']", "Suspend the ticked accounts"],
    ["[data-act='sus-bulk-unsuspend']", "Unsuspend the ticked accounts"],
    ["[data-act$='select-all'], [data-act='wpm-sel-all'], [data-wpr='sel-all']", "Tick everything shown"],
    ["[data-act$='select-none'], [data-act='wpm-sel-none'], [data-wpr='sel-none']", "Untick everything"],
    ["[data-act='xfer-fetch-src']", "List the accounts on the source server"],
    ["[data-act='xfer-toggle-conn']", "Check that both servers can talk to each other"],
    ["[data-act='xfer-start']", "Move the accounts from source to destination"],
    ["[data-act='wpm-fetch-sites']", "List the WordPress sites on the old server"],
    ["[data-act='wpm-toggle-manual']", "Type or paste the domains yourself"],
    ["[data-act='wpm-inspect']", "Look at the listed sites before running"],
    ["[data-act='wpm-toggle-conn']", "Open the link between the two servers"],
    ["[data-act='wpm-health']", "Show free disk and load on both servers"],
    ["[data-act='wpm-start']", "Clean, move and secure every selected site"],
    ["[data-act='wpm-jobs-refresh'], [data-wpr='jobs-refresh']", "Reload the saved reports"],
    ["[data-act='wpm-jobs-delete'], [data-wpr='jobs-delete']", "Delete the ticked reports"],
    ["[data-wpr='fetch']", "List the WordPress sites on this server"],
    ["[data-wpr='manual'], [data-wpr='manual-use']", "Type or paste the domains yourself"],
    ["[data-wpr='health']", "Show free disk and load on the server"],
    ["[data-wpr='start']", "Back up, rebuild and verify every selected site"],
    ["[data-wpr='jobs-purge']", "Remove leftover scratch files of the ticked runs"],
    ["[data-wpr='backups-delete']", "Delete the ticked full backups"],
    ["[data-act$='refresh']", "Reload the list"],
    ["[data-act$='clearfilter']", "Clear the filters"],
    ["[data-act$='apply']", "Apply the filter"],
    ["[data-act='logs-clear']", "Permanently delete every log entry"],
    ["[data-act='pw-history']", "See past password changes"],
    ["[data-act='user-add']", "Create a new login"],
    ["[data-act='profile']", "My profile · change my password"],
    ["#logoutBtn", "Sign out"],
  ];
  function applyTips() {
    TIPS.forEach(([sel, tip]) => qsa(sel).forEach((el) => {
      if (!el.dataset.tip && !el.getAttribute("title")) el.dataset.tip = tip;
    }));
    // navigation: the tool's own description (first sentence)
    qsa(".nav-btn[data-view]").forEach((b) => {
      const v = $("view-" + b.dataset.view);
      const p = v && qs(".view-head p", v);
      if (p && !b.dataset.tip) b.dataset.tip = firstSentence(p.textContent);
      b.dataset.label = (qs("span", b) || b).textContent.trim();
    });
    qsa(".nav-parent").forEach((b) => { b.dataset.tip = "Password, username, display name, email or delete — for many users at once"; b.dataset.label = "WordPress Manage"; });
  }
  function firstSentence(t) {
    t = t.replace(/\s+/g, " ").trim();
    const m = t.match(/^.*?[.!?](\s|$)/);
    const s = (m ? m[0] : t).trim();
    return s.length > 120 ? s.slice(0, 117).trim() + "…" : s;
  }
  applyTips();

  const tipEl = document.createElement("div");
  tipEl.className = "tip"; tipEl.setAttribute("role", "tooltip"); tipEl.hidden = true;
  document.body.appendChild(tipEl);
  let tipTimer = 0, tipTarget = null;
  function hideTip() { clearTimeout(tipTimer); tipTarget = null; tipEl.classList.remove("show"); tipEl.hidden = true; }
  function showTip(el) {
    const text = el.dataset.tip;
    if (!text) return;
    const rail = el.matches(".nav-btn, .nav-parent") && sidebar && sidebar.classList.contains("collapsed");
    tipEl.innerHTML = rail && el.dataset.label ? `<b>${esc(el.dataset.label)}</b><span>${esc(text)}</span>` : esc(text);
    tipEl.hidden = false;
    const r = el.getBoundingClientRect(), t = tipEl.getBoundingClientRect();
    let left, top, side = "top";
    if (rail) { left = r.right + 12; top = r.top + r.height / 2 - t.height / 2; side = "right"; }
    else {
      left = r.left + r.width / 2 - t.width / 2;
      top = r.top - t.height - 10;
      if (top < 8) { top = r.bottom + 10; side = "bottom"; }
    }
    left = Math.max(8, Math.min(left, innerWidth - t.width - 8));
    top = Math.max(8, Math.min(top, innerHeight - t.height - 8));
    const z = Z();
    tipEl.style.left = left / z + "px"; tipEl.style.top = top / z + "px";
    tipEl.dataset.side = side;
    requestAnimationFrame(() => tipEl.classList.add("show"));
  }
  function tipFrom(target) {
    const el = target.closest && target.closest("[data-tip], [title]");
    if (!el) return null;
    // a native title would double up with ours: take it over
    const t = el.getAttribute("title");
    if (t && !el.dataset.tip) { el.dataset.tip = t; el.removeAttribute("title"); if (!el.textContent.trim() && !el.getAttribute("aria-label")) el.setAttribute("aria-label", t); }
    return el.dataset.tip ? el : null;
  }
  document.addEventListener("mouseover", (e) => {
    const el = tipFrom(e.target);
    if (el === tipTarget) return;
    hideTip();
    if (!el || el.disabled && !el.matches(".btn")) return;
    tipTarget = el;
    tipTimer = setTimeout(() => showTip(el), el.matches(".nav-btn, .nav-parent") ? 650 : 380);
  });
  document.addEventListener("mouseout", (e) => { if (tipTarget && !tipTarget.contains(e.relatedTarget)) hideTip(); });
  document.addEventListener("focusin", (e) => { const el = tipFrom(e.target); if (el && e.target.matches(":focus-visible")) { hideTip(); tipTarget = el; showTip(el); } });
  document.addEventListener("focusout", hideTip);
  document.addEventListener("mousedown", hideTip, true);
  document.addEventListener("scroll", hideTip, true);

  /* -------------------------- 5. custom dropdowns -------------------------- */
  const CARET = '<svg class="dd-caret" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="m6 9 6 6 6-6"/></svg>';
  const CHECK = '<svg class="dd-check" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"><path d="m5 12.5 4.5 4.5L19 7.5"/></svg>';
  const valueDesc = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value");
  const indexDesc = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "selectedIndex");
  let openDd = null;

  function enhanceSelect(sel) {
    if (sel._dd || sel.multiple || !sel.classList.contains("select")) return;
    const wrap = document.createElement("div");
    wrap.className = "dd" + (sel.classList.contains("sm") ? " sm" : "");
    const btn = document.createElement("button");
    btn.type = "button"; btn.className = "dd-btn";
    btn.setAttribute("aria-haspopup", "listbox"); btn.setAttribute("aria-expanded", "false");
    btn.innerHTML = `<span class="dd-label"></span>${CARET}`;
    const label = btn.firstChild;
    const ttl = sel.getAttribute("title");
    if (ttl) { btn.dataset.tip = ttl; sel.removeAttribute("title"); }
    sel.parentNode.insertBefore(wrap, sel);
    wrap.append(btn, sel);
    sel.classList.add("dd-native");
    sel.tabIndex = -1; sel.setAttribute("aria-hidden", "true");

    const dd = { sel, wrap, btn, label };
    sel._dd = dd;
    const sync = () => {
      const o = sel.options[sel.selectedIndex];
      label.textContent = o ? o.text : "";
      label.classList.toggle("ph", !o || !o.text);
      btn.disabled = sel.disabled;
      wrap.hidden = sel.hidden;
      wrap.classList.toggle("is-disabled", sel.disabled);
      if (openDd === dd) renderList(dd);
    };
    dd.sync = sync;
    // programmatic .value= / .selectedIndex= must refresh the label too
    Object.defineProperty(sel, "value", { get() { return valueDesc.get.call(sel); }, set(v) { valueDesc.set.call(sel, v); sync(); }, configurable: true });
    Object.defineProperty(sel, "selectedIndex", { get() { return indexDesc.get.call(sel); }, set(v) { indexDesc.set.call(sel, v); sync(); }, configurable: true });
    new MutationObserver(sync).observe(sel, { childList: true, subtree: true, attributes: true, attributeFilter: ["disabled", "hidden", "selected"], characterData: true });
    sel.addEventListener("change", sync);
    sync();

    btn.addEventListener("click", () => (openDd === dd ? closeDd() : open(dd)));
    btn.addEventListener("keydown", (e) => {
      if (["ArrowDown", "ArrowUp", "Enter", " "].includes(e.key) && openDd !== dd) { e.preventDefault(); open(dd); }
    });
  }

  let panel = null, hl = -1, typed = "", typedAt = 0;
  function renderList(dd) {
    const list = panel.querySelector(".dd-list");
    const q = (panel.querySelector(".dd-search") || {}).value || "";
    const needle = q.trim().toLowerCase();
    const cur = dd.sel.selectedIndex;
    const rows = [];
    Array.from(dd.sel.options).forEach((o, i) => {
      if (needle && !o.text.toLowerCase().includes(needle)) return;
      rows.push(`<div class="dd-opt${i === cur ? " sel" : ""}${o.disabled ? " dis" : ""}" role="option" data-i="${i}" aria-selected="${i === cur}">${CHECK}<span>${esc(o.text)}</span></div>`);
    });
    list.innerHTML = rows.join("") || '<div class="dd-empty">Nothing matches</div>';
    const opts = qsa(".dd-opt:not(.dis)", list);
    hl = Math.max(0, opts.findIndex((o) => o.classList.contains("sel")));
    markHl(false);
  }
  function markHl(scroll = true) {
    const opts = qsa(".dd-opt", panel);
    opts.forEach((o) => o.classList.remove("hl"));
    const enabled = opts.filter((o) => !o.classList.contains("dis"));
    const o = enabled[hl];
    if (o) { o.classList.add("hl"); if (scroll) o.scrollIntoView({ block: "nearest" }); }
  }
  function place(dd) {
    const z = Z();
    const b = dd.btn.getBoundingClientRect();
    const r = { left: b.left / z, top: b.top / z, bottom: b.bottom / z, width: b.width / z };   // everything below in zoomed px
    const vw = innerWidth / z, vh = innerHeight / z;
    const w = Math.max(r.width, 190);
    const spaceBelow = vh - r.bottom - 12, spaceAbove = r.top - 12;
    const natural = Math.min(panel.scrollHeight, 340);
    const up = spaceBelow < Math.min(natural, 220) && spaceAbove > spaceBelow;
    const maxH = Math.max(140, Math.min(340, up ? spaceAbove : spaceBelow));
    panel.style.maxHeight = maxH + "px";
    panel.style.width = w + "px";
    panel.style.left = Math.max(8, Math.min(r.left, vw - w - 8)) + "px";
    panel.dataset.up = up ? "1" : "0";
    panel.style.top = up ? "auto" : r.bottom + 8 + "px";
    panel.style.bottom = up ? vh - r.top + 8 + "px" : "auto";
  }
  function open(dd) {
    if (dd.sel.disabled) return;
    closeDd();
    openDd = dd;
    panel = document.createElement("div");
    panel.className = "dd-panel";
    panel.setAttribute("role", "listbox");
    const many = dd.sel.options.length > 8;
    panel.innerHTML = (many ? '<div class="dd-searchrow"><input class="dd-search" type="text" placeholder="Search…" autocomplete="off" spellcheck="false"></div>' : "") + '<div class="dd-list"></div>';
    document.body.appendChild(panel);
    renderList(dd);
    place(dd);
    dd.btn.setAttribute("aria-expanded", "true");
    dd.wrap.classList.add("open");
    requestAnimationFrame(() => panel && panel.classList.add("show"));
    const s = panel.querySelector(".dd-search");
    if (s) { setTimeout(() => s.focus({ preventScroll: true }), 30); s.addEventListener("input", () => renderList(dd)); }
    markHl();
    panel.addEventListener("pointerdown", (e) => e.preventDefault());           // keep focus where it is
    panel.addEventListener("click", (e) => {
      const o = e.target.closest(".dd-opt:not(.dis)");
      if (o) choose(dd, +o.dataset.i);
    });
    panel.addEventListener("pointermove", (e) => {
      const o = e.target.closest(".dd-opt:not(.dis)");
      if (!o) return;
      const enabled = qsa(".dd-opt:not(.dis)", panel);
      hl = enabled.indexOf(o); markHl(false);
    });
  }
  function closeDd(refocus) {
    if (!openDd) return;
    const dd = openDd, p = panel;
    openDd = null; panel = null;
    dd.btn.setAttribute("aria-expanded", "false");
    dd.wrap.classList.remove("open");
    if (refocus) dd.btn.focus({ preventScroll: true });
    if (p) { p.classList.remove("show"); setTimeout(() => p.remove(), 160); }
  }
  function choose(dd, i) {
    const changed = dd.sel.selectedIndex !== i;
    indexDesc.set.call(dd.sel, i);
    dd.sync();
    closeDd(true);
    if (changed) {
      dd.sel.dispatchEvent(new Event("input", { bubbles: true }));
      dd.sel.dispatchEvent(new Event("change", { bubbles: true }));
    }
  }
  document.addEventListener("pointerdown", (e) => {
    if (!openDd) return;
    if (panel && panel.contains(e.target)) return;
    if (openDd.wrap.contains(e.target)) return;
    closeDd();
  }, true);
  window.addEventListener("resize", () => closeDd());
  window.addEventListener("scroll", (e) => { if (openDd && !(panel && panel.contains(e.target))) closeDd(); }, true);
  document.addEventListener("keydown", (e) => {
    if (!openDd) return;
    const enabled = qsa(".dd-opt:not(.dis)", panel);
    if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); closeDd(true); }
    else if (e.key === "ArrowDown") { e.preventDefault(); hl = Math.min(enabled.length - 1, hl + 1); markHl(); }
    else if (e.key === "ArrowUp") { e.preventDefault(); hl = Math.max(0, hl - 1); markHl(); }
    else if (e.key === "Home") { e.preventDefault(); hl = 0; markHl(); }
    else if (e.key === "End") { e.preventDefault(); hl = enabled.length - 1; markHl(); }
    else if (e.key === "Enter" || (e.key === " " && !panel.querySelector(".dd-search"))) {
      e.preventDefault();
      const o = enabled[hl]; if (o) choose(openDd, +o.dataset.i);
    } else if (e.key === "Tab") closeDd();
    else if (e.key.length === 1 && !panel.querySelector(".dd-search")) {       // type-ahead
      const now = Date.now(); typed = now - typedAt > 700 ? e.key.toLowerCase() : typed + e.key.toLowerCase(); typedAt = now;
      const i = enabled.findIndex((o) => o.textContent.trim().toLowerCase().startsWith(typed));
      if (i >= 0) { hl = i; markHl(); }
    }
  }, true);

  qsa("select.select").forEach(enhanceSelect);
  new MutationObserver((recs) => {
    recs.forEach((r) => r.addedNodes.forEach((n) => {
      if (n.nodeType !== 1) return;
      if (n.matches && n.matches("select.select")) enhanceSelect(n);
      else if (n.querySelectorAll) qsa("select.select", n).forEach(enhanceSelect);
    }));
  }).observe(document.body, { childList: true, subtree: true });

  /* ---------------------------- 6. Ctrl+K jump ---------------------------- */
  const cmdk = $("cmdk"), cmdkInput = $("cmdkInput"), cmdkList = $("cmdkList");
  let cmdItems = [], cmdSel = 0;
  function cmdBuild() {
    const items = [];
    qsa(".nav-btn[data-view], .nav-sub-btn").forEach((b) => {
      if (b.hidden || b.closest("[hidden]:not(.nav-sub)")) return;
      const sub = b.classList.contains("nav-sub-btn");
      const view = sub ? "wp" : b.dataset.view;
      const v = $("view-" + view);
      const p = v && qs(".view-head p", v);
      const grp = (b.closest("[data-group]") || b).dataset.group || "";
      const svg = qs("svg", b) || qs("svg", $("wp-parent"));
      items.push({
        el: b,
        title: sub ? "WordPress Manage · " + b.textContent.trim() : (qs("span", b) || b).textContent.trim(),
        grp: decode(grp),
        desc: sub ? "" : (p ? firstSentence(p.textContent) : ""),
        icon: svg ? svg.outerHTML : "",
      });
    });
    return items;
  }
  function cmdRender() {
    const q = cmdkInput.value.trim().toLowerCase();
    const shown = cmdItems.filter((it) => !q || (it.title + " " + it.grp + " " + it.desc).toLowerCase().includes(q));
    cmdSel = Math.min(cmdSel, Math.max(0, shown.length - 1));
    cmdkList.innerHTML = shown.length
      ? shown.map((it, i) => `<div class="cmdk-item${i === cmdSel ? " sel" : ""}" role="option" data-i="${i}"><span class="ci-ico">${it.icon}</span><span class="ci-text"><b>${esc(it.title)}</b><small>${esc(it.desc || it.grp)}</small></span><span class="ci-grp">${esc(it.grp)}</span></div>`).join("")
      : '<div class="cmdk-empty">No tool matches that</div>';
    cmdkList._shown = shown;
    const s = qs(".cmdk-item.sel", cmdkList); if (s) s.scrollIntoView({ block: "nearest" });
  }
  function cmdOpen() {
    closeDd(); hideTip();
    cmdItems = cmdBuild(); cmdSel = 0; cmdkInput.value = "";
    cmdk.hidden = false; cmdRender();
    requestAnimationFrame(() => { cmdk.classList.add("show"); cmdkInput.focus(); });
  }
  function cmdClose() { cmdk.classList.remove("show"); setTimeout(() => { cmdk.hidden = true; }, 160); }
  function cmdGo(i) {
    const it = (cmdkList._shown || [])[i];
    if (!it) return;
    cmdClose();
    it.el.click();
  }
  if (cmdk) {
    $("cmdkBtn").addEventListener("click", cmdOpen);
    cmdkInput.addEventListener("input", () => { cmdSel = 0; cmdRender(); });
    cmdkList.addEventListener("click", (e) => { const o = e.target.closest(".cmdk-item"); if (o) cmdGo(+o.dataset.i); });
    cmdkList.addEventListener("pointermove", (e) => { const o = e.target.closest(".cmdk-item"); if (o && +o.dataset.i !== cmdSel) { cmdSel = +o.dataset.i; qsa(".cmdk-item", cmdkList).forEach((x, i) => x.classList.toggle("sel", i === cmdSel)); } });
    cmdk.addEventListener("pointerdown", (e) => { if (e.target === cmdk) cmdClose(); });
    document.addEventListener("keydown", (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); cmdk.hidden ? cmdOpen() : cmdClose(); return; }
      if (cmdk.hidden) return;
      const n = (cmdkList._shown || []).length;
      if (e.key === "Escape") { e.preventDefault(); cmdClose(); }
      else if (e.key === "ArrowDown") { e.preventDefault(); cmdSel = Math.min(n - 1, cmdSel + 1); cmdRender(); }
      else if (e.key === "ArrowUp") { e.preventDefault(); cmdSel = Math.max(0, cmdSel - 1); cmdRender(); }
      else if (e.key === "Enter") { e.preventDefault(); cmdGo(cmdSel); }
    }, true);
  }

  /* --------------------- 7. motion: ripple, glow, count-up --------------------- */
  document.addEventListener("pointerdown", (e) => {
    if (reduced) return;
    const b = e.target.closest(".btn, .seg-btn, .nav-btn, .nav-sub-btn, .tb-btn, .dd-btn");
    if (!b || b.disabled) return;
    const z = Z();
    const r = b.getBoundingClientRect();
    const d = Math.max(r.width, r.height) * 2 / z;
    const s = document.createElement("span");
    s.className = "ripple";
    s.style.cssText = `width:${d}px;height:${d}px;left:${(e.clientX - r.left) / z - d / 2}px;top:${(e.clientY - r.top) / z - d / 2}px`;
    b.appendChild(s);
    setTimeout(() => s.remove(), 650);
  });

  // a soft light that follows the cursor across glass
  let glowRaf = 0, glowEv = null;
  const GLOW_MAX_AREA = 420 * 320;
  document.addEventListener("pointermove", (e) => {
    if (reduced || e.pointerType === "touch") return;
    glowEv = e;
    if (glowRaf) return;
    glowRaf = requestAnimationFrame(() => {
      glowRaf = 0;
      const el = glowEv.target.closest && glowEv.target.closest(".card, .stat, .wpr-site, .sum-chip, .setup .col > .subcard");
      if (!el) return;
      const r = el.getBoundingClientRect();
      // every move repaints the rim and the blur behind the element: only on small surfaces (stat tiles, chips,
      // small cards). Big cards (tables, the terminal) stutter while the mouse moves over them.
      if (r.width * r.height > GLOW_MAX_AREA) return;
      const z = Z();
      el.style.setProperty("--mx", (glowEv.clientX - r.left) / z + "px");
      el.style.setProperty("--my", (glowEv.clientY - r.top) / z + "px");
    });
  }, { passive: true });

  // numbers in the stat tiles roll up to their new value
  const statObs = new MutationObserver((recs) => {
    const seen = new Set();
    recs.forEach((r) => { const el = (r.target.nodeType === 3 ? r.target.parentElement : r.target).closest(".stat-v"); if (el) seen.add(el); });
    seen.forEach(statChanged);
  });
  function statChanged(el) {
    const txt = el.textContent;
    if (txt === el._expect) return;                       // our own tween frame
    const to = /^\d+$/.test(txt) ? parseInt(txt, 10) : null;
    const shown = /^\d+$/.test(el._expect) ? parseInt(el._expect, 10) : null;
    const from = shown != null ? shown : el._cur;
    cancelAnimationFrame(el._raf);
    el._cur = to;
    if (to === null || from == null || from === to) { el._expect = txt; return; }
    el.classList.remove("bump"); void el.offsetWidth; el.classList.add("bump");
    if (reduced || document.hidden) { el._expect = txt; return; }
    const t0 = performance.now(), dur = Math.min(900, 380 + Math.abs(to - from) * 8);
    const step = (now) => {
      const k = Math.min(1, (now - t0) / dur), e = 1 - Math.pow(1 - k, 3);
      const v = k >= 1 ? to : Math.round(from + (to - from) * e);
      el._expect = String(v); el.textContent = el._expect;
      if (k < 1) el._raf = requestAnimationFrame(step);
    };
    el._expect = String(from); el._raf = requestAnimationFrame(step);
  }
  qsa(".stat-v").forEach((el) => {
    el._cur = /^\d+$/.test(el.textContent) ? parseInt(el.textContent, 10) : null;
    el._expect = el.textContent;
    statObs.observe(el, { childList: true, characterData: true, subtree: true });
  });

  // theme change fades instead of snapping
  const themeBtn = $("themeToggle");
  if (themeBtn) themeBtn.addEventListener("click", () => {
    const root = document.documentElement;
    root.classList.add("theme-fade");
    setTimeout(() => root.classList.remove("theme-fade"), 700);
  });

  /* ------------- 8. tool pages: output tabs + jump to results on Start ------------- */
  const bootAt = Date.now();
  qsa(".outputs").forEach((out) => {
    const cards = Array.from(out.children).filter((c) => c.dataset.tab);
    if (!cards.length) return;
    const bar = document.createElement("div");
    bar.className = "out-tabs";
    bar.setAttribute("role", "tablist");
    const btns = cards.map((c, i) => {
      const b = document.createElement("button");
      b.type = "button"; b.className = "out-tab"; b.setAttribute("role", "tab");
      b.innerHTML = `<span>${esc(c.dataset.tab)}</span><i class="out-dot" hidden></i>`;
      b.addEventListener("click", () => show(i));
      bar.appendChild(b);
      return b;
    });
    out.insertBefore(bar, out.firstChild);
    out._tab = 0;
    function show(i) {
      out._tab = i;
      cards.forEach((c, j) => c.classList.toggle("tab-off", j !== i));
      btns.forEach((b, j) => { b.classList.toggle("on", j === i); b.setAttribute("aria-selected", String(j === i)); });
      qs(".out-dot", btns[i]).hidden = true;
      const con = qs(".console", cards[i]);            // it could not scroll while it was hidden
      if (con) con.scrollTop = con.scrollHeight;
    }
    show(0);
    // a dot on a tab that changes while another one is open
    cards.forEach((c, j) => new MutationObserver(() => {
      if (out._tab !== j && Date.now() - bootAt > 3000) qs(".out-dot", btns[j]).hidden = false;
    }).observe(c, { childList: true, subtree: true, characterData: true }));
  });
  // Abort turns on when a run begins: bring the results into view
  qsa(".runbar [data-stop]").forEach((stop) => new MutationObserver(() => {
    if (stop.disabled) return;
    const out = stop.closest(".view").querySelector(".outputs");
    if (out && out.getBoundingClientRect().top > innerHeight * 0.6) out.scrollIntoView({ behavior: reduced ? "auto" : "smooth", block: "start" });
  }).observe(stop, { attributes: true, attributeFilter: ["disabled"] }));

  /* ------------- 9. toast close button, action docks that follow a toolbar ------------- */
  const toasts = $("toasts");
  const X_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><path d="M6 6l12 12M18 6 6 18"/></svg>';
  function addToastX(t) {
    if (Array.from(t.children).some((c) => c.classList.contains("toast-x"))) return;
    const b = document.createElement("button");
    b.type = "button"; b.className = "toast-x"; b.setAttribute("aria-label", "Close notification"); b.innerHTML = X_ICON;
    b.addEventListener("click", (e) => { e.stopPropagation(); t.remove(); });       // gone at once
    t.appendChild(b);
  }
  if (toasts) {
    // app.js rewrites a progress toast's content when it finishes, so the button is put back every time
    new MutationObserver(() => qsa(".toast", toasts).forEach(addToastX)).observe(toasts, { childList: true, subtree: true });
  }
  qsa("[data-follows]").forEach((dock) => {
    const src = $(dock.dataset.follows);
    if (!src) return;
    const sync = () => { dock.hidden = src.hidden; };
    new MutationObserver(sync).observe(src, { attributes: true, attributeFilter: ["hidden"] });
    sync();
  });
})();
