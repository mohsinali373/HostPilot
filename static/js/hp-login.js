/* ==========================================================================
   HostPilot — sign-in page: intro, show / hide password, Caps Lock hint,
   the sign-in request itself (same API as the other designs: POST /api/login).
   After a good sign-in it opens the dashboard (/).
   ========================================================================== */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const INTRO_MS = 2600;                  // how long the intro holds before it opens
  const OPEN_MS = 900;                    // the curtain lift

  /* ------------------------------- intro ------------------------------- */
  const root = document.documentElement;
  const intro = $("intro");
  // the name rises letter by letter
  const name = $("introName");
  if (name) {
    const text = name.textContent;
    name.textContent = "";
    Array.from(text).forEach((ch, i) => {
      const s = document.createElement("span");
      s.textContent = ch === " " ? " " : ch;
      s.style.setProperty("--i", i);
      name.appendChild(s);
    });
  }
  let introDone = root.classList.contains("no-intro");
  if (introDone) root.classList.add("show-page");
  function finishIntro() {
    if (introDone) return;
    introDone = true;
    try { sessionStorage.setItem("hp_intro_seen", "1"); } catch (e) { /* private mode: plays again next time */ }
    root.classList.add("intro-out", "show-page");
    setTimeout(() => { root.classList.add("no-intro"); const u = $("username"); if (u) u.focus(); }, OPEN_MS);
  }
  if (!introDone && intro) {
    const timer = setTimeout(finishIntro, INTRO_MS);
    const skip = () => { clearTimeout(timer); finishIntro(); };
    $("introSkip").addEventListener("click", skip);
    intro.addEventListener("click", skip);
    document.addEventListener("keydown", skip, { once: true });
  }

  /* ------------------------- password helpers ------------------------- */
  const pw = $("password"), peek = $("peek"), caps = $("caps");
  peek.addEventListener("click", () => {
    const show = pw.type === "password";
    pw.type = show ? "text" : "password";
    peek.setAttribute("aria-pressed", String(show));
    peek.setAttribute("aria-label", show ? "Hide password" : "Show password");
    pw.focus();
  });
  const capsCheck = (e) => { if (e.getModifierState) caps.hidden = !e.getModifierState("CapsLock"); };
  pw.addEventListener("keydown", capsCheck);
  pw.addEventListener("keyup", capsCheck);
  pw.addEventListener("blur", () => { caps.hidden = true; });

  /* ------------------------- Pilo, the pilot fox ------------------------- */
  const fox = $("fox"), user = $("username");
  const SAD_MS = 2200, LOOK_PX = 5, BLINK_MIN_MS = 2600, BLINK_SPREAD_MS = 2600;
  const look = (x, y) => { if (!fox) return; fox.style.setProperty("--px", x.toFixed(1)); fox.style.setProperty("--py", y.toFixed(1)); };
  const lookAtCaret = () => look(-LOOK_PX + 2 * LOOK_PX * Math.min(user.value.length / 24, 1), 4);
  const setCover = () => {
    if (!fox) return;
    const onPw = document.activeElement === pw;
    fox.classList.toggle("cover", onPw);
    fox.classList.toggle("peek", onPw && pw.type === "text");
  };
  if (fox) {
    user.addEventListener("focus", lookAtCaret);
    user.addEventListener("input", lookAtCaret);
    [user, pw].forEach((el) => { el.addEventListener("focus", setCover); el.addEventListener("blur", () => { setTimeout(setCover, 0); look(0, 0); }); });
    peek.addEventListener("click", () => setTimeout(setCover, 0));
    // eyes follow the pointer while no field is being typed in
    document.addEventListener("pointermove", (e) => {
      if (document.activeElement === user || document.activeElement === pw) return;
      const r = fox.getBoundingClientRect();
      const dx = e.clientX - (r.left + r.width / 2), dy = e.clientY - (r.top + r.height * 0.52);
      const d = Math.hypot(dx, dy) || 1;
      look((dx / d) * LOOK_PX, (dy / d) * LOOK_PX * 0.8);
    }, { passive: true });
    const blink = () => {
      if (!fox.classList.contains("cover") && !fox.classList.contains("happy")) {
        fox.classList.add("blink"); setTimeout(() => fox.classList.remove("blink"), 150);
      }
      setTimeout(blink, BLINK_MIN_MS + Math.random() * BLINK_SPREAD_MS);
    };
    setTimeout(blink, BLINK_MIN_MS);
    if (document.activeElement === user) lookAtCaret();
  }
  let sadTimer = 0;
  function foxSad() {
    if (!fox) return;
    fox.classList.remove("sad"); void fox.offsetWidth; fox.classList.add("sad");
    clearTimeout(sadTimer); sadTimer = setTimeout(() => fox.classList.remove("sad"), SAD_MS);
  }
  function foxHappy() { if (fox) { fox.classList.remove("sad", "cover", "peek"); fox.classList.add("happy"); } }

  /* ------------------------------ sign in ------------------------------ */
  const form = $("loginForm"), err = $("err"), btn = $("submitBtn"), btnText = $("btnText"), card = $("card");
  function showError(msg) {
    err.textContent = msg;
    err.hidden = false;
    card.classList.remove("shake"); void card.offsetWidth; card.classList.add("shake");
    foxSad();
  }
  if (new URLSearchParams(location.search).get("switched")) {
    err.textContent = "You were signed out because another account signed in on this browser.";
    err.hidden = false;
  }
  form.addEventListener("input", () => { err.hidden = true; });

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const username = $("username").value.trim();
    if (!username) { showError("Enter your username."); $("username").focus(); return; }
    if (!pw.value) { showError("Enter your password."); pw.focus(); return; }
    err.hidden = true;
    btn.disabled = true;
    btn.classList.add("busy");
    btnText.textContent = "Signing in…";
    try {
      const r = await fetch("/api/login", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username, password: pw.value }),
      });
      const d = await r.json();
      if (d.ok) {
        try { localStorage.setItem("suite_auth_ping", String(Date.now())); } catch (z) { /* other tabs just won't wake */ }
        btn.classList.remove("busy");
        btn.classList.add("done");
        btnText.textContent = "Opening your dashboard";
        foxHappy();
        setTimeout(() => card.classList.add("leaving"), 700);
        setTimeout(() => { window.location.href = "/"; }, 1500);
        return;
      }
      showError(d.error || "Sign-in failed. Check your username and password.");
    } catch (x) {
      showError("Couldn't reach the server. Check your connection and try again.");
    }
    btn.disabled = false;
    btn.classList.remove("busy");
    btnText.textContent = "Sign in";
  });
})();
