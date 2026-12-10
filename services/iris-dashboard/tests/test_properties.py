"""Properties of the dashboard page script: its element helper builds what it is given.

Run: python3 -I services/iris-dashboard/tests/test_properties.py (prop.py explains the seed).
The helper `el` is cut out of the page script and run under node against a stub DOM, one node
process for all generated cases. Skipped when node is not installed.
"""

import importlib.util
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
from prop import forall

spec = importlib.util.spec_from_file_location(
    "iris_dash_page", HERE.parent / "iris_dash_page.py"
)
page = importlib.util.module_from_spec(spec)
spec.loader.exec_module(page)

HARNESS = r"""
const fs = require('fs');
class Node {
  constructor(tag) { this.tag = tag; this.kids = []; this.attrs = {}; }
  appendChild(c) { if (!(c instanceof Node)) throw new TypeError('appendChild of a non-node'); this.kids.push(c); return c; }
  setAttribute(k, v) { this.attrs[k] = v; }
  addEventListener() {}
}
class Text extends Node { constructor(t) { super('#text'); this.t = t; } }
const document = { createElement: (t) => new Node(t), createTextNode: (s) => new Text(s) };
const el = new Function('document', fs.readFileSync(process.argv[2], 'utf8') + '; return el;')(document);
function build(item) {
  const [kind, value] = item;
  if (kind === 's' || kind === 'n') return value;
  if (kind === 'null') return null;
  if (kind === 'undef') return undefined;
  if (kind === 'false') return false;
  if (kind === 'el') { const n = new Node('x'); n.id = value; return n; }
  return value.map(build);
}
const out = JSON.parse(fs.readFileSync(process.argv[3], 'utf8')).map((children) => {
  try {
    const node = el('div', {}, ...children.map(build));
    return { kids: node.kids.map((k) => (k instanceof Text ? { t: k.t } : { e: k.id })) };
  } catch (err) {
    return { error: String(err) };
  }
});
console.log(JSON.stringify(out));
"""


def element_source():
    """The text of `function el(...) { ... }` in the page script."""
    start = page.SCRIPT.index("function el(tag, props) {")
    return page.SCRIPT[start : page.SCRIPT.index("function $(id)", start)]


def gen_item(rng, depth=0):
    kind = rng.choice(("s", "s", "n", "null", "undef", "false", "el", "list", "list"))
    if kind == "list" and depth >= 3:
        kind = "s"
    if kind == "s":
        return ["s", rng.choice(("", "a", "unit.service", "<b>x</b>", "é中"))]
    if kind == "n":
        return ["n", rng.choice((0, 1, -3, 42, 1.5))]
    if kind == "el":
        return ["el", rng.randrange(1000)]
    if kind == "list":
        size = rng.randrange(0, 4)
        kids = [gen_item(rng, depth + 1) for _ in range(size)]  # nosafe: SAFE105
        return ["list", kids]
    return [kind, None]


def gen_children(rng):
    return [gen_item(rng) for _ in range(rng.randrange(0, 5))]


def flatten(item):
    kind, value = item
    if kind == "s":
        return [{"t": value}]
    if kind == "n":
        return [{"t": str(value)}]
    if kind == "el":
        return [{"e": value}]
    if kind == "list":
        return [kid for sub in value for kid in flatten(sub)]  # nosafe: SAFE105
    return []


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class ElementHelperTest(unittest.TestCase):
    def test_el_appends_every_child_flattened_in_order_and_skips_null_undefined_false(
        self,
    ):
        """For every nesting of arrays, strings, numbers, nulls and elements: kids are the flat list."""
        cases = []
        forall(gen_children, cases.append, cases=150)
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "harness.js").write_text(HARNESS)
            (root / "el.js").write_text(element_source())
            (root / "cases.json").write_text(json.dumps(cases))
            done = subprocess.run(
                [
                    "node",
                    str(root / "harness.js"),
                    str(root / "el.js"),
                    str(root / "cases.json"),
                ],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        self.assertEqual(done.returncode, 0, done.stderr)
        for index, (children, got) in enumerate(zip(cases, json.loads(done.stdout))):
            want = [kid for item in children for kid in flatten(item)]
            self.assertEqual(got, {"kids": want}, f"case {index} input={children!r}")


if __name__ == "__main__":
    unittest.main()
