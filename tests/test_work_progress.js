"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const ctx = vm.createContext({ console });
vm.runInContext(fs.readFileSync(require("path").join(__dirname, "..", "static", "js", "work_progress.js"), "utf8"), ctx);

test("site counts and legacy step estimates never become work percentages", () => {
  for (const p of [{ cur: 1, total: 100, pct: 1 }, { cur: 1, total: 1, pct: 100 }, {}]) {
    const v = ctx.workProgressView(p, "running");
    assert.equal(v.busy, true);
    assert.equal(v.value, null);
    assert.equal(v.text, "Processing…");
  }
});
test("real measurements name their scope and quantities", () => {
  const v = ctx.workProgressView({ mode: "measured", pct: 37.5, done: 1536, total: 4096,
    unit: "bytes", current: "Uploading" }, "running");
  assert.equal(v.value, 37.5);
  assert.equal(v.text, "37.5% of current work");
  assert.match(v.detail, /1.5 KiB \/ 4 KiB/);
});
test("unknown and invalid measurement, failed and stopped outcomes", () => {
  for (const p of [{ mode: "indeterminate", pct: null }, { mode: "measured", pct: NaN }]) {
    assert.equal(ctx.workProgressView(p, "running").value, null);
  }
  for (const s of ["failed", "stopped", "unknown"]) {
    assert.equal(ctx.workProgressView({ pct: 100 }, s).value, null);
  }
  assert.equal(ctx.workProgressView({}, "finished").value, 100);
});
test("DOM renderer clears animation and ARIA percentage when state changes", () => {
  const attrs = {}, classes = new Set();
  const track = { classList: { toggle: (key, on) => on ? classes.add(key) : classes.delete(key) },
    setAttribute: (k, v) => attrs[k] = v, removeAttribute: k => delete attrs[k] };
  const bar = { parentElement: track, style: {}, dataset: {} }, pct = {}, label = {};
  ctx.document = { getElementById: id => ({ bar, pct, label })[id] };
  ctx.renderWorkProgress("bar", "pct", "label", { current: "Working" }, "running");
  assert.equal(classes.has("busy"), true);
  assert.equal(attrs["aria-valuenow"], undefined);
  assert.equal(attrs["aria-busy"], "true");
  ctx.renderWorkProgress("bar", "pct", "label", { mode: "measured", pct: 20 }, "running");
  assert.equal(classes.has("busy"), false);
  assert.equal(attrs["aria-valuenow"], "20");
  assert.equal(bar.style.width, "20%");
  ctx.renderWorkProgress("bar", "pct", "label", {}, "failed");
  assert.equal(attrs["aria-valuenow"], undefined);
  assert.equal(pct.textContent, "Failed");
  assert.equal(attrs["aria-busy"], "false");
});

test("overall estimates stay numeric for opaque work and never reset to a scan percentage", () => {
  const v = ctx.workProgressView({ mode: "estimated", scope: "run", pct: 24.7,
    basis: "initial", current: "Installing certificate" }, "running");
  assert.equal(v.busy, false);
  assert.equal(v.value, 24.7);
  assert.equal(v.text, "24.7% · Estimated overall");
  assert.match(v.detail, /Initial estimate/);
  assert.doesNotMatch(v.text, /current work|Processing/);
  const end = ctx.workProgressView({ mode: "estimated", scope: "run", pct: 100 }, "running");
  assert.equal(end.value, 99.9);
  assert.equal(ctx.workProgressView({}, "finished").value, 100);
});
