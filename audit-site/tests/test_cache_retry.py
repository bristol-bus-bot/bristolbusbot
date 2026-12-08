from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path


APP_JS = Path(__file__).resolve().parents[1] / "app.js"


def _run_node_check(script_body: str) -> None:
    node = shutil.which("node")
    assert node is not None, "node executable is required to test audit-site/app.js"
    harness = f"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const makeEl = () => ({{
  style: {{}},
  classList: {{ toggle() {{}}, contains() {{ return false; }} }},
  setAttribute() {{}},
  addEventListener() {{}},
  querySelectorAll() {{ return []; }},
  textContent: "",
  innerHTML: "",
  hidden: false,
  value: "",
}});
const elements = new Map();
const getEl = (id) => {{
  if (!elements.has(id)) elements.set(id, makeEl());
  return elements.get(id);
}};

const context = {{
  console,
  Math,
  Number,
  String,
  Object,
  Array,
  Map,
  Set,
  Promise,
  Error,
  URL,
  URLSearchParams,
  ResizeObserver: class {{ observe() {{}} }},
  document: {{
    getElementById: getEl,
    addEventListener() {{}},
  }},
  window: {{
    matchMedia: () => ({{ matches: false }}),
  }},
  location: {{ search: "", pathname: "/", hash: "" }},
  history: {{ replaceState() {{}} }},
  fetch: async () => ({{ ok: false, status: 404, json: async () => ({{}}) }}),
}};
vm.createContext(context);
const source = fs.readFileSync({json.dumps(str(APP_JS))}, "utf8");
vm.runInContext(source, context, {{ filename: "audit-site/app.js" }});

(async () => {{
{script_body}
}})().catch((err) => {{
  console.error(err);
  process.exit(1);
}});
"""
    result = subprocess.run(
        [node, "-e", harness],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"Node check failed (rc={result.returncode}):\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr}"
    )


def test_lazy_loaders_retry_after_failure_and_cache_success():
    _run_node_check("""
vm.runInContext(`
  state.data = {
    hourly: { files: { FBRI: "hourly/FBRI.json" } },
    segments: { files: { FBRI: "segments/FBRI.json" } },
  };
  state.hourly = {};
  state.segments = {};
  state.places = null;
`, context);

const sequences = {
  "hourly/FBRI.json": [
    () => Promise.reject(new Error("network down")),
    () => Promise.resolve({ ok: false, status: 503, json: async () => ({}) }),
    () => Promise.resolve({ ok: true, status: 200, json: async () => ({ kind: "hourly", ok: true }) }),
  ],
  "segments/FBRI.json": [
    () => Promise.resolve({ ok: false, status: 500, json: async () => ({}) }),
    () => Promise.reject(new Error("reset")),
    () => Promise.resolve({ ok: true, status: 200, json: async () => ({ kind: "segments", ok: true }) }),
  ],
  "places.json": [
    () => Promise.resolve({ ok: false, status: 502, json: async () => ({}) }),
    () => Promise.reject(new Error("timeout")),
    () => Promise.resolve({ ok: true, status: 200, json: async () => ({ kind: "places", ok: true }) }),
  ],
};
const counts = { "hourly/FBRI.json": 0, "segments/FBRI.json": 0, "places.json": 0 };

context.fetch = (url) => {
  counts[url] = (counts[url] || 0) + 1;
  const step = sequences[url].shift();
  assert.ok(step, `unexpected extra fetch for ${url}`);
  return step();
};

// Hourly: reject -> 503 -> concurrent success -> cached reuse
assert.equal(await context.loadHourly("FBRI"), null);
assert.equal(vm.runInContext("state.hourly.FBRI", context), undefined);
assert.equal(await context.loadHourly("FBRI"), null);
assert.equal(vm.runInContext("state.hourly.FBRI", context), undefined);

const [h1, h2] = await Promise.all([context.loadHourly("FBRI"), context.loadHourly("FBRI")]);
assert.deepEqual(h1, { kind: "hourly", ok: true });
assert.deepEqual(h2, { kind: "hourly", ok: true });
assert.equal(counts["hourly/FBRI.json"], 3);
assert.deepEqual(await context.loadHourly("FBRI"), { kind: "hourly", ok: true });
assert.equal(counts["hourly/FBRI.json"], 3);

// Segments: 500 -> reject -> concurrent success -> cached reuse
assert.equal(await context.loadSegments("FBRI"), null);
assert.equal(vm.runInContext("state.segments.FBRI", context), undefined);
assert.equal(await context.loadSegments("FBRI"), null);
assert.equal(vm.runInContext("state.segments.FBRI", context), undefined);

const [s1, s2] = await Promise.all([context.loadSegments("FBRI"), context.loadSegments("FBRI")]);
assert.deepEqual(s1, { kind: "segments", ok: true });
assert.deepEqual(s2, { kind: "segments", ok: true });
assert.equal(counts["segments/FBRI.json"], 3);
assert.deepEqual(await context.loadSegments("FBRI"), { kind: "segments", ok: true });
assert.equal(counts["segments/FBRI.json"], 3);

// Places: 502 -> reject -> concurrent success -> cached reuse
assert.equal(await context.loadPlaces(), null);
assert.equal(vm.runInContext("state.places", context), null);
assert.equal(await context.loadPlaces(), null);
assert.equal(vm.runInContext("state.places", context), null);

const [p1, p2] = await Promise.all([context.loadPlaces(), context.loadPlaces()]);
assert.deepEqual(p1, { kind: "places", ok: true });
assert.deepEqual(p2, { kind: "places", ok: true });
assert.equal(counts["places.json"], 3);
assert.deepEqual(await context.loadPlaces(), { kind: "places", ok: true });
assert.equal(counts["places.json"], 3);
""")


def test_failed_in_flight_promise_only_clears_matching_cache_entry():
    _run_node_check("""
vm.runInContext(`
  state.data = {
    hourly: { files: { FBRI: "hourly/FBRI.json" } },
    segments: { files: { FBRI: "segments/FBRI.json" } },
  };
  state.hourly = {};
  state.segments = {};
  state.places = null;
`, context);

let rejectHourly;
let fetchCount = 0;
context.fetch = () => {
  fetchCount += 1;
  return new Promise((_resolve, reject) => {
    rejectHourly = reject;
  });
};

const first = context.loadHourly("FBRI");
const second = context.loadHourly("FBRI");
assert.equal(first, second);
assert.equal(fetchCount, 1);

// Simulate cache replacement while the failed promise is still in flight.
const replacement = Promise.resolve({ replaced: true });
context.replacement = replacement;
vm.runInContext('state.hourly.FBRI = replacement', context);

rejectHourly(new Error("late failure"));
assert.equal(await first, null);
assert.equal(vm.runInContext("state.hourly.FBRI", context), replacement);
""")
