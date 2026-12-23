"""Sample flows run in a real Node-RED with fake connector replies, compared with tests/expected/.

The expected files were worked out from Microsoft's documentation before the flows were run.
"""

import json
import re
import threading
import time
import unittest
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path

from flowescape.redact import default_texts
from flowescape.steps import load
from flowescape.to_nodered import convert, slugs
from tests import ALL_SAMPLES, NO_SAMPLES, SAMPLES
from tests.nodered import RED, NodeRed
from tests.test_nodered import LocalServer

EXPECTED = Path(__file__).parent / "expected"
GUID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
# A fake connector: one reply, or one for each value of the input named in "by".
HANDLER = """const handler = async (inputs) => {
  const fake = %s;
  const reply = fake.by ? fake.cases[fake.by.split('.').reduce((value, key) => value[key], inputs)] : fake;
  if (!reply) throw new Error('no fake reply for these inputs');
  if (reply.fail) throw new Error(reply.fail);
  return reply.outputs;
};"""


def mismatches(want, got, path="") -> list[str]:
    """Where got differs from want. "<any>", "<guid>" and {"<json>": value} stand for text that varies."""
    if want == "<any>":
        return []
    if want == "<guid>":
        return [] if isinstance(got, str) and GUID.fullmatch(got) else [f"{path}: {got!r} is not a GUID"]
    if isinstance(want, dict) and set(want) == {"<json>"}:
        try:
            return mismatches(want["<json>"], json.loads(got), path)
        except (TypeError, ValueError):
            return [f"{path}: {got!r} is not JSON text"]
    if isinstance(want, dict) and isinstance(got, dict) and set(want) == set(got):
        return [m for key in want for m in mismatches(want[key], got[key], f"{path}/{key}")]
    if isinstance(want, list) and isinstance(got, list) and len(want) == len(got):
        return [m for i, pair in enumerate(zip(want, got)) for m in mismatches(*pair, f"{path}/{i}")]
    same = want == got and isinstance(want, bool) == isinstance(got, bool)
    return [] if same else [f"{path}: expected {want!r} but got {got!r}"]


def compare(expected: dict, got: dict) -> list[str]:
    """Only what the expected file names is checked. Action statuses must be complete."""
    found = mismatches(expected["status"], got["status"], "status")
    found += mismatches(expected["actions"], got["actions"], "actions")
    if "error_contains" in expected and expected["error_contains"] not in (got["error"] or ""):
        found.append(f"error: {got['error']!r}")
    for key in ("http", "body"):
        if key in expected:
            found += mismatches(expected[key], got.get(key), key)
    if got["seconds"] < expected.get("min_seconds", 0):
        found.append(f"seconds: {got['seconds']}")
    for name, statuses in expected.get("trace", {}).items():
        found += mismatches(statuses, [r["status"] for r in got["trace"] if r["name"] == name], f"trace/{name}")
    last = {r["name"]: r for r in got["trace"]}
    for key in ("inputs", "outputs"):
        for name, value in expected.get(key, {}).items():
            found += mismatches(value, last.get(name, {}).get(key), f"{key}/{name}")
    return found


@unittest.skipUnless(RED.exists() and ALL_SAMPLES, f"needs npm ci, and {NO_SAMPLES}")
class Behaviour(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.red = cls.enterClassContext(NodeRed())
        server = ThreadingHTTPServer(("127.0.0.1", 0), LocalServer)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        cls.addClassCleanup(server.server_close)
        cls.addClassCleanup(server.shutdown)
        cls.url = f"http://127.0.0.1:{server.server_port}"
        cls.flows, _ = load(SAMPLES)

    def read(self, path: Path) -> dict:
        now = datetime.now(timezone.utc)
        text = path.read_text(encoding="utf-8").replace("{server}", self.url)
        return json.loads(text.replace("{now}", now.strftime("%Y-%m-%dT%H:%M:%SZ")).replace("{today}", f"{now:%Y-%m-%d}"))

    def deploy(self, spec: dict) -> dict:
        """Load the converted flow with its fake connectors. Returns its trigger node."""
        flow, slug = next((f, s) for f, s in zip(self.flows, slugs(self.flows)) if f.file == spec["flow"])
        nodes, _ = convert(flow, slug, [t for f in self.flows for t in default_texts(f)])
        for name, fake in spec.get("replies", {}).items():
            node = next(n for n in nodes if n.get("name") == f"TODO {name}")
            self.assertIn("const handler = null;", node["func"])
            node["func"] = node["func"].replace("const handler = null;", HANDLER % json.dumps(fake))
        if spec.get("wire_trigger"):
            start = next(n for n in nodes if n.get("name") == "TODO Start")
            start["func"], count = re.subn(r'\n  "todo": .*', "", start["func"])
            self.assertEqual(count, 1)
        # Made-up values for every setting.
        nodes[0]["credentials"] = {e["name"]: "made-up-value" for e in nodes[0]["env"] if e["type"] == "cred"}
        for entry in nodes[0]["env"]:
            entry["value"] = "made-up-value" if entry["type"] == "str" else ""
        errors = [line for line in self.red.deploy(nodes) if "[error]" in line or "missing types" in line]
        self.assertEqual(errors, [])
        return next(n for n in nodes if n["type"] in ("inject", "http in"))

    def run_flow(self, entry: dict, body) -> dict:
        started, reply = time.monotonic(), {}
        if entry["type"] == "inject":
            self.red.inject(entry["id"], body)
        else:
            method = entry["method"].upper()
            reply["http"], reply["body"] = self.red.request(method, entry["url"], None if method == "GET" else body)
        report = self.red.runs.get(timeout=90)
        return {**report, **reply, "seconds": time.monotonic() - started}

    def test_flows_match_the_expected_results(self):
        files = sorted(EXPECTED.glob("*.json"))
        self.assertEqual(len(files), 10)
        for path in files:
            spec = self.read(path)
            with self.subTest(path.name):
                entry = self.deploy(spec)
                for number, run in enumerate(spec["runs"]):
                    got = self.run_flow(entry, run["input"])
                    self.assertEqual(compare(run["expected"], got), [], f"{path.name}, run {number}")

    def test_a_wrong_expectation_is_reported(self):
        spec = self.read(EXPECTED / "07-extract-number.json")
        run = spec["runs"][0]
        got = self.run_flow(self.deploy(spec), run["input"])
        planted = json.loads(json.dumps(run["expected"]))
        planted["outputs"]["Respond_to_a_Power_App_or_flow"]["body"]["output"] = "346"
        planted["actions"]["Compose"] = "Failed"
        self.assertEqual(len(compare(planted, got)), 2)


if __name__ == "__main__":
    unittest.main()
