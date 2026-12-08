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


def test_finite_number_treats_null_undefined_and_blank_strings_as_fallback():
    _run_node_check("""
const fn = context.finiteNumber;
assert.equal(fn(null, 87), 87);
assert.equal(fn(undefined, 87), 87);
assert.equal(fn("", 87), 87);
assert.equal(fn("   ", 87), 87);
assert.equal(fn("\\t\\n", 87), 87);
assert.equal(fn(NaN, 87), 87);
assert.equal(fn(Infinity, 87), 87);
assert.equal(fn(-Infinity, 87), 87);
assert.equal(fn("not-a-number", 87), 87);

assert.equal(fn(0, 87), 0);
assert.equal(fn("0", 87), 0);
assert.equal(fn(65.5, 87), 65.5);
assert.equal(fn("65.5", 87), 65.5);
assert.equal(fn(" 87 ", 95), 87);

assert.equal(fn(null), 0);
assert.equal(fn(undefined), 0);
assert.equal(fn(""), 0);
assert.equal(fn("   "), 0);
""")


def test_load_never_coerces_null_or_blank_targets_to_zero():
    _run_node_check("""
const payloads = [
  { current_target_pct: null, last_published_target_pct: null, target_pct: 95, operators: [] },
  { current_target_pct: null, last_published_target_pct: null, target_pct: null, operators: [] },
  { current_target_pct: "", last_published_target_pct: 87, target_pct: 95, operators: [] },
];
for (const payload of payloads) {
  context.fetch = async (name) => {
    if (name === "audit_summary.json") {
      return { ok: true, status: 200, json: async () => payload };
    }
    return { ok: false, status: 404, json: async () => ({}) };
  };
  await context.load();
  assert.equal(
    vm.runInContext("state.target", context),
    95,
    `Expected fallback target 95 for payload ${JSON.stringify(payload)}`
  );
}
""")
