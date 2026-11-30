/* ==========================================================================
   HostPilot  — sounds + premium touches. Pure presentation:
   it never changes a tool's logic (app.js / ui.js do the work, this reacts).

   2. sounds           a click for buttons, a soft "tock" for menus, tabs and
                       dropdown options, a two-note switch for toggles,
                       checkboxes and the theme. Web Audio, no files. On / off in
                       the top bar, remembered per user (localStorage hp_sound_<user>)
   3. top bar          turns to glass once the page scrolls
   4. command dock     the bolt pulses while a run is going, glows when it ends
   5. Start button     leans a little towards the pointer
   6. step cards       tilt a little in 3D under the pointer
   ========================================================================== */
(() => {
  "use strict";

  const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const finePointer = window.matchMedia("(pointer: fine)").matches;
  const user = (document.querySelector('meta[name="suite-user"]') || {}).content || "";
  const SOUND_KEY = "hp_sound_" + user;
  const store = {
    get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch (e) { /* private mode: not remembered */ } },
  };

  /* ------------------------------- 2. sounds ------------------------------- */
  const MASTER_VOLUME = 0.7;
  const MIN_GAP_MS = 35;               // two sounds closer than this are one sound (label + input clicks)
  let ctx = null, master = null, noise = null, lastAt = 0;
  let soundOn = store.get(SOUND_KEY) !== "0";

  function audio() {
    if (ctx) return ctx;
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) return null;
    ctx = new AC();
    master = ctx.createGain();
    master.gain.value = MASTER_VOLUME;
    master.connect(ctx.destination);
    // 60 ms of white noise, reused for the "paper" texture of the clicks
    noise = ctx.createBuffer(1, Math.floor(ctx.sampleRate * 0.06), ctx.sampleRate);
    const d = noise.getChannelData(0);
    for (let i = 0; i < d.length; i++) d[i] = Math.random() * 2 - 1;
    return ctx;
  }
  function tone(freqFrom, freqTo, at, dur, peak, type) {
    const o = ctx.createOscillator(), g = ctx.createGain();
    o.type = type || "sine";
    o.frequency.setValueAtTime(freqFrom, at);
    o.frequency.exponentialRampToValueAtTime(freqTo, at + dur);
    g.gain.setValueAtTime(0.0001, at);
    g.gain.exponentialRampToValueAtTime(peak, at + 0.006);
    g.gain.exponentialRampToValueAtTime(0.0001, at + dur);
    o.connect(g).connect(master);
    o.start(at); o.stop(at + dur + 0.02);
  }
  function grain(at, dur, peak, cutoff) {
    const s = ctx.createBufferSource(), f = ctx.createBiquadFilter(), g = ctx.createGain();
    s.buffer = noise;
    f.type = "bandpass"; f.frequency.value = cutoff; f.Q.value = 0.8;
    g.gain.setValueAtTime(peak, at);
    g.gain.exponentialRampToValueAtTime(0.0001, at + dur);
    s.connect(f).connect(g).connect(master);
    s.start(at); s.stop(at + dur + 0.01);
  }
  const SOUNDS = {
    // a crisp key click
    click(t) { tone(1500, 700, t, 0.05, 0.22, "triangle"); grain(t, 0.03, 0.16, 3200); },
    // a round wooden "tock": menu items, tabs, dropdown options
    tock(t) { tone(720, 420, t, 0.075, 0.28, "sine"); tone(1440, 900, t, 0.03, 0.06, "triangle"); grain(t, 0.02, 0.1, 1800); },
    // two quick notes going up: something switched on
    on(t) { tone(560, 600, t, 0.08, 0.2, "sine"); tone(840, 880, t + 0.06, 0.1, 0.18, "sine"); grain(t, 0.02, 0.08, 2600); },
    // two notes going down: switched off
    off(t) { tone(840, 800, t, 0.08, 0.18, "sine"); tone(560, 520, t + 0.06, 0.1, 0.17, "sine"); grain(t, 0.02, 0.08, 2600); },
  };
  function play(name, force) {
    if ((!soundOn && !force) || !audio()) return;
    const now = performance.now();
    if (now - lastAt < MIN_GAP_MS) return;
    lastAt = now;
    if (ctx.state === "suspended") ctx.resume();
    try { SOUNDS[name](ctx.currentTime + 0.005); } catch (e) { /* audio device busy: stay silent */ }
  }

  const TOCK_SEL = ".nav-btn, .nav-sub-btn, .seg-btn, .out-tab, .dd-opt, .scope-opt, .cmdk-item, .radio-inline, .sum-chip.clickable, .wpr-site, .dd-btn, .scope-btn, .side-collapse";
  const CLICK_SEL = "button, .btn, a.btn, .dropzone, .tb-search";

  // checkboxes, radios and toggle switches: the switch sound, up when on, down when off
  document.addEventListener("change", (e) => {
    const t = e.target;
    if (!t || t.tagName !== "INPUT" || (t.type !== "checkbox" && t.type !== "radio")) return;
    play(t.checked ? "on" : "off");
  }, true);
  document.addEventListener("click", (e) => {
    const t = e.target;
    if (!t || !t.closest) return;
    if (t.closest("#hpSound, #themeToggle")) return;                // they play their own
    if (t.tagName === "INPUT" || t.closest("label:has(input[type=checkbox], input[type=radio])")) return;   // "change" plays
    if (t.closest(TOCK_SEL)) { play("tock"); return; }
    const btn = t.closest(CLICK_SEL);
    if (btn && !btn.disabled) play("click");
  }, true);
  // keyboard choice in a dropdown (Enter) has no click
  document.addEventListener("keydown", (e) => { if (e.key === "Enter" && document.querySelector(".dd.open")) play("tock"); }, true);

  const soundBtn = document.getElementById("hpSound");
  function showSound() {
    if (!soundBtn) return;
    soundBtn.setAttribute("aria-pressed", String(soundOn));
    soundBtn.setAttribute("data-tip", soundOn ? "Sound is on — click to mute" : "Sound is off — click to turn on");
  }
  if (soundBtn) {
    showSound();
    soundBtn.addEventListener("click", () => {
      soundOn = !soundOn;
      store.set(SOUND_KEY, soundOn ? "1" : "0");
      play(soundOn ? "on" : "off", true);
      showSound();
    });
  }
  const themeBtn = document.getElementById("themeToggle");
  if (themeBtn) themeBtn.addEventListener("click", () => {
    // app.js has just flipped data-theme: going dark sounds "off", going light "on"
    setTimeout(() => play(document.documentElement.getAttribute("data-theme") === "dark" ? "off" : "on"), 0);
  });

  /* ------------------------------ 3. top bar ------------------------------ */
  const topbar = document.querySelector(".topbar");
  if (topbar) {
    let raf = 0;
    const sync = () => { raf = 0; topbar.classList.toggle("scrolled", window.scrollY > 8); };
    window.addEventListener("scroll", () => { if (!raf) raf = requestAnimationFrame(sync); }, { passive: true });
    sync();
  }

  /* --------------------------- 4. command dock --------------------------- */
  const DONE_GLOW_MS = 2200;
  document.querySelectorAll(".runbar [data-stop]").forEach((stop) => {
    const bar = stop.closest(".runbar");
    let wasRunning = !stop.disabled;
    const sync = () => {
      const running = !stop.disabled;
      bar.classList.toggle("running", running);
      if (wasRunning && !running) {                    // a run just ended
        bar.classList.remove("done"); void bar.offsetWidth; bar.classList.add("done");
        setTimeout(() => bar.classList.remove("done"), DONE_GLOW_MS);
      }
      wasRunning = running;
    };
    new MutationObserver(sync).observe(stop, { attributes: true, attributeFilter: ["disabled"] });
    sync();
  });

  if (reduced || !finePointer) return;

  /* ------------------------ 5. Start leans to the pointer ------------------------ */
  const PULL_PX = 5;
  document.addEventListener("pointermove", (e) => {
    const b = e.target.closest && e.target.closest(".btn-start");
    if (!b || b.disabled) return;
    const r = b.getBoundingClientRect();
    const x = ((e.clientX - r.left) / r.width - 0.5) * 2;       // -1 .. 1
    const y = ((e.clientY - r.top) / r.height - 0.5) * 2;
    b.style.transform = `translate(${(x * PULL_PX).toFixed(1)}px, ${(y * PULL_PX * 0.6 - 2).toFixed(1)}px)`;
  }, { passive: true });
  document.addEventListener("pointerout", (e) => {
    const b = e.target.closest && e.target.closest(".btn-start");
    if (b && !b.contains(e.relatedTarget)) b.style.transform = "";
  });

  /* ------------------------ 6. step cards tilt in 3D ------------------------ */
  const TILT_DEG = 2.4;
  const TILT_SEL = ".setup .col > .subcard, .wpr-site";
  let tiltEl = null, tiltRaf = 0, tiltEv = null;
  function untilt(el) { if (el) { el.style.transform = ""; el.classList.remove("tilting"); } }
  document.addEventListener("pointermove", (e) => {
    tiltEv = e;
    if (tiltRaf) return;
    tiltRaf = requestAnimationFrame(() => {
      tiltRaf = 0;
      const el = tiltEv.target.closest && tiltEv.target.closest(TILT_SEL);
      if (el !== tiltEl) { untilt(tiltEl); tiltEl = el; }
      if (!el) return;
      if (el.querySelector(".dd.open")) { untilt(el); return; }  // keep a card still while its dropdown is open
      const r = el.getBoundingClientRect();
      const x = (tiltEv.clientX - r.left) / r.width - 0.5;
      const y = (tiltEv.clientY - r.top) / r.height - 0.5;
      el.classList.add("tilting");
      el.style.transform = `perspective(1100px) rotateX(${(-y * TILT_DEG).toFixed(2)}deg) rotateY(${(x * TILT_DEG).toFixed(2)}deg) translateY(-3px)`;
    });
  }, { passive: true });
  document.addEventListener("pointerleave", () => { untilt(tiltEl); tiltEl = null; });
})();
