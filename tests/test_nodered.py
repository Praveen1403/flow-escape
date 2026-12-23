import io
import json
import os
import queue
import re
import signal
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from flowescape.cli import main
from flowescape.steps import Flow, load, to_flow
from flowescape.to_nodered import _seconds_or_cron, convert, slugs, write
from flowescape.worklist import render
from tests import ALL_SAMPLES, NO_SAMPLES, ROOT, SAMPLES
from tests.nodered import RED, NodeRed

OK, BAD, SKIP, LATE = ["Succeeded"], ["Failed"], ["Skipped"], ["TimedOut"]
FAILS = "@div(1, 0)"


def act(type_, inputs=None, after=None, **keys):
    return {"type": type_, "runAfter": after or {}, **({} if inputs is None else {"inputs": inputs}), **keys}


def variable(name, type_, **value):
    return act("InitializeVariable", {"variables": [{"name": name, "type": type_, **value}]})


def log(text, after=None):
    return act("AppendToArrayVariable", {"name": "Log", "value": text}, after)


def reply(body, after):
    return act("Response", {"statusCode": 200, "body": body}, after, kind="Http")


def flow(name, actions, parameters=None, **trigger) -> Flow:
    trigger = trigger or {"type": "Request", "kind": "Http", "inputs": {"method": "POST"}}
    return to_flow(name, f"{name}.json", {"triggers": {"start": trigger}, "parameters": parameters or {},
                                          "actions": actions}, {})


class LocalServer(BaseHTTPRequestHandler):
    """Stands in for the outside world."""
    seen = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        self.seen.append((self.path, dict(self.headers), body))
        tries = sum(path == self.path for path, *_ in self.seen)
        if self.path == "/slow":
            time.sleep(3)
        status = 500 if self.path == "/flaky" and tries < 3 else 404 if self.path == "/missing" else 200
        data = json.dumps({"path": self.path, "tries": tries}).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the timeout test hangs up

    do_GET = do_POST

    def log_message(self, *_):
        pass


@unittest.skipUnless(RED.exists(), "run npm ci --ignore-scripts first")
class Running(unittest.TestCase):
    """Converted flows in a real Node-RED. Expected results are worked out from Microsoft's rules, by hand."""

    @classmethod
    def setUpClass(cls):
        cls.red = cls.enterClassContext(NodeRed())
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), LocalServer)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(cls.server.shutdown)
        cls.url = f"http://127.0.0.1:{cls.server.server_port}"

    def load(self, source: Flow, credentials=None, edit=lambda nodes: None) -> list[dict]:
        nodes, self.work = convert(source, source.name)
        edit(nodes)
        if credentials:
            nodes[0]["credentials"] = credentials
        errors = [line for line in self.red.deploy(nodes) if "[error]" in line or "missing types" in line]
        self.assertEqual(errors, [])
        return nodes

    def call(self, source: Flow, body=None, **options):
        """(http status, http body, run report)"""
        self.load(source, **options)
        status, answer = self.red.request("POST", f"/start/{source.name}", body or {})
        return status, answer, self.red.runs.get(timeout=30)

    def test_run_after_and_joins(self):
        status, answer, run = self.call(flow("joins", {
            "Boom": act("Compose", FAILS),
            "After_ok": act("Compose", "x", {"Boom": OK}),
            "After_skip": act("Compose", "ran", {"After_ok": SKIP}),
            "After_fail": act("Compose", "ran", {"Boom": BAD}),
            "Join_one_wrong": act("Compose", "x", {"After_fail": OK, "After_ok": OK}),
            "Join_all_right": act("Compose", "joined", {"After_fail": OK, "After_ok": SKIP, "Join_one_wrong": SKIP}),
            "Reply": reply("@outputs('Join_all_right')", {"Join_all_right": OK}),
        }))
        self.assertEqual((status, answer), (200, "joined"))
        self.assertEqual(run["actions"], {
            "Boom": "Failed", "After_ok": "Skipped", "After_skip": "Succeeded", "After_fail": "Succeeded",
            "Join_one_wrong": "Skipped", "Join_all_right": "Succeeded", "Reply": "Succeeded"})
        self.assertEqual(run["status"], "Succeeded")  # every branch ended well

    def test_skipped_end_counts_as_the_failure_before_it(self):
        _, _, run = self.call(flow("unhandled", {
            "Boom": act("Compose", FAILS), "Next": act("Compose", "x", {"Boom": OK}), "Last": act("Compose", "x", {"Next": OK})}))
        self.assertEqual((run["actions"]["Last"], run["status"]), ("Skipped", "Failed"))

    def test_timed_out(self):
        _, _, run = self.call(flow("timeout", {
            "Slow": act("Http", {"method": "GET", "uri": f"{self.url}/slow"}, limit={"timeout": "PT1S"}),
            "On_timeout": act("Compose", "x", {"Slow": LATE}), "On_failure": act("Compose", "x", {"Slow": BAD})}))
        self.assertEqual(run["actions"], {"Slow": "TimedOut", "On_timeout": "Succeeded", "On_failure": "Skipped"})
        self.assertEqual(run["status"], "Failed")  # On_failure was skipped, so its branch counts as Slow

    def test_scope_status_and_result(self):
        status, answer, run = self.call(flow("scopes", {
            "Try": act("Scope", actions={
                "Fine": act("Compose", "x"),
                "Boom": act("Compose", FAILS, {"Fine": OK}),
                "Never": act("Compose", "x", {"Boom": OK}),
                "Nested": act("Scope", after={"Boom": BAD}, actions={"Deep": act("Compose", FAILS)}),
            }),
            "Failures": act("Query", {"from": "@result('Try')", "where": "@equals(item()['status'], 'Failed')"}, {"Try": BAD}),
            "Names": act("Select", {"from": "@body('Failures')", "select": "@item()['name']"}, {"Failures": OK}),
            "Handled": act("Scope", after={"Names": OK}, actions={
                "Bad": act("Compose", FAILS), "Catch": act("Compose", "x", {"Bad": BAD})}),
            "Not_needed": act("Scope", after={"Handled": BAD}, actions={
                "If_inside": act("If", expression="@true", actions={"Inner": act("Compose", "x")})}),
            "Empty": act("Scope", after={"Not_needed": SKIP}, actions={}),
            "Reply": reply("@body('Names')", {"Empty": OK}),
        }))
        self.assertEqual((status, answer), (200, ["Boom", "Nested"]))  # top level only, so not Deep
        self.assertEqual({n: run["actions"][n] for n in ("Try", "Never", "Handled", "Not_needed", "If_inside", "Inner", "Empty")}, {
            "Try": "Failed", "Never": "Skipped", "Handled": "Succeeded", "Not_needed": "Skipped",
            "If_inside": "Skipped", "Inner": "Skipped", "Empty": "Succeeded"})
        self.assertEqual(run["status"], "Succeeded")

    def test_nested_loops_and_conditions(self):
        inner = act("If", expression={"and": [{"equals": ["@items('Inner')", "b"]}, {"not": {"equals": ["@items('Outer')", 1]}}]},
                    actions={"Deep_if": act("If", expression={"or": [{"greater": ["@items('Outer')", 2]}, {"contains": ["@item()", "z"]}]},
                                            actions={"Deep_yes": log("@concat('yes', items('Outer'), item())")},
                                            **{"else": {"actions": {"Deep_no": log("@concat('no', items('Outer'), item())")}}})},
                    **{"else": {"actions": {}}})
        status, answer, run = self.call(flow("loops", {
            "Init": variable("Log", "Array"),
            "Outer": act("Foreach", after={"Init": OK}, foreach="@createArray(1, 2, 3)", actions={
                "Before": log("@{items('Outer')}"),
                "Inner": act("Foreach", after={"Before": OK}, foreach="@createArray('a', 'b')", actions={"Check": inner}),
                "After": log("end @{item()}", {"Inner": OK}),
            }),
            "None": act("Foreach", after={"Outer": OK}, foreach="@json('[]')", actions={"Not_run": log("never")}),
            "No_actions": act("Foreach", after={"None": OK}, foreach="@createArray(1, 2)", actions={}),
            "Reply": reply("@variables('Log')", {"No_actions": OK}),
        }))
        self.assertEqual((status, answer), (200, ["1", "end 1", "2", "no2b", "end 2", "3", "yes3b", "end 3"]))
        self.assertEqual((run["status"], run["actions"]["None"], run["actions"]["Not_run"]), ("Succeeded", "Succeeded", "Skipped"))

    def test_loop_goes_on_after_a_failed_item(self):
        _, answer, run = self.call(flow("loopfail", {
            "Init": variable("Log", "Array"),
            "Loop": act("Foreach", after={"Init": OK}, foreach="@createArray(1, 0, 2)", actions={
                "Divide": act("Compose", "@div(4, item())"), "Keep": log("@outputs('Divide')", {"Divide": OK})}),
            # https://learn.microsoft.com/azure/logic-apps/expression-functions-reference#result: one entry for each action
            "Statuses": act("Select", {"from": "@result('Loop')", "select": {"name": "@item()['name']", "status": [
                f"@item()['outputs'][{n}]['status']" for n in range(3)]}}, {"Loop": BAD}),
            "Reply": reply({"log": "@variables('Log')", "statuses": "@body('Statuses')"}, {"Statuses": OK}),
        }))
        self.assertEqual(answer, {"log": [4, 2], "statuses": [
            {"name": "Divide", "status": ["Succeeded", "Failed", "Succeeded"]}, {"name": "Keep", "status": ["Succeeded", "Skipped", "Succeeded"]}]})
        self.assertEqual(run["actions"]["Loop"], "Failed")

    def test_runs_do_not_share_state(self):
        self.load(flow("parallel", {
            "Init": variable("Log", "Array"),
            "Loop": act("Foreach", after={"Init": OK}, foreach="@triggerBody()['items']", actions={
                "Pause": act("Wait", {"interval": {"count": 1, "unit": "Second"}}), "Add": log("@item()", {"Pause": OK})}),
            "Reply": reply("@variables('Log')", {"Loop": OK}),
        }))
        bodies = [{"items": [f"{n}-{i}" for i in range(2)]} for n in range(8)]
        with ThreadPoolExecutor(8) as pool:
            answers = list(pool.map(lambda b: self.red.request("POST", "/start/parallel", b)[1], bodies))
        self.assertEqual(answers, [b["items"] for b in bodies])
        for _ in bodies:
            self.assertEqual(self.red.runs.get(timeout=5)["status"], "Succeeded")

    def test_terminate_ends_every_branch(self):
        status, _, run = self.call(flow("terminate", {
            "Pause": act("Wait", {"interval": {"count": 1, "unit": "Second"}}),
            "Late": act("Compose", "x", {"Pause": OK}),
            "Scope": act("Scope", actions={"Stop": act("Terminate", {"runStatus": "Failed", "runError": {"code": "9", "message": "enough"}}),
                                           "Next": act("Compose", "x", {"Stop": OK})}),
            "Reply": reply("x", {"Scope": OK}),
        }))
        self.assertEqual((status, run["status"], run["error"]), (502, "Failed", "9: enough"))
        self.assertNotIn("Late", run["actions"])
        self.assertNotIn("Next", run["actions"])
        time.sleep(1.2)
        self.assertTrue(self.red.runs.empty())

    def test_placeholder_stops_the_run_and_can_be_finished(self):
        source = flow("placeholder", {
            "Get_items": act("OpenApiConnection", {"host": {"apiId": "/x/shared_sharepointonline"}, "parameters": {"top": "@add(1, 1)"},
                                                   "authentication": "@parameters('$authentication')"}),
            "Hide_it": act("Compose", "x", {"Get_items": BAD}),
            "Reply": reply("@body('Get_items')", {"Get_items": OK}),
        })
        status, _, run = self.call(source)
        self.assertEqual((status, run["status"], run["actions"]), (502, "Failed", {}))
        self.assertIn("shared_sharepointonline", run["error"])

        def finish(code):
            def edit(nodes):
                node = next(n for n in nodes if n.get("name") == "TODO Get_items")
                node["func"] = node["func"].replace("const handler = null;", f"const handler = {code};")
            return edit
        status, answer, run = self.call(source, edit=finish("async (inputs) => ({ body: inputs })"))
        self.assertEqual((status, answer, run["status"]), (200, {"parameters": {"top": 2}}, "Succeeded"))
        _, _, run = self.call(source, edit=finish("async () => { throw new Error('no access'); }"))
        self.assertEqual(run["actions"], {"Get_items": "Failed", "Hide_it": "Succeeded", "Reply": "Skipped"})

    def test_unsupported_parts_cannot_be_caught(self):
        _, _, run = self.call(flow("unsupported", {
            "Xml": act("Compose", "@xml('<a/>')"), "Catch": act("Compose", "x", {"Xml": BAD}),
        }))
        self.assertEqual((run["status"], run["actions"]), ("Failed", {}))
        self.assertIn("xml", run["error"])
        _, _, run = self.call(flow("until", {"Loop": act("Until", actions={"Inside": act("Compose", "x")})}))
        self.assertIn("Until", run["error"])

    def test_switch_and_if_failures(self):
        source = flow("switch", {
            "Init": variable("Log", "Array"),
            "Pick": act("Switch", after={"Init": OK}, expression="@triggerBody()['v']", cases={
                "One": {"case": 1, "actions": {"A": log("one")}}, "Nothing": {"case": "n", "actions": {}}},
                default={"actions": {"D": log("default")}}),
            "Broken": act("If", after={"Pick": OK}, expression="@triggerBody()['missing']", actions={"Y": log("y")},
                          **{"else": {"actions": {"N": log("n")}}}),
            "Reply": reply("@variables('Log')", {"Broken": BAD}),
        })
        self.load(source)
        answers = [self.red.request("POST", "/start/switch", {"v": v})[1] for v in (1, "1", "n")]
        self.assertEqual(answers, [["one"], ["default"], []])
        for _ in answers:
            self.assertEqual(self.red.runs.get(timeout=5)["actions"]["N"], "Skipped")

    def test_data_actions(self):
        schema = {"type": "object", "required": ["n"], "properties": {"n": {"type": "integer"}}}
        status, answer, run = self.call(flow("data", {
            "Count": variable("Count", "Integer", value=1), "Text": variable("Text", "String"),
            "Up": act("IncrementVariable", {"name": "Count", "value": "@add(1, 1)"}, {"Count": OK}),
            "Say": act("AppendToStringVariable", {"name": "Text", "value": "n=@{variables('Count')}"}, {"Text": OK, "Up": OK}),
            "Wrong_type": act("SetVariable", {"name": "Count", "value": "three"}, {"Say": OK}),
            "Good": act("ParseJson", {"content": "@string(json('{\"n\": 5}'))", "schema": schema}, {"Wrong_type": BAD}),
            "Bad": act("ParseJson", {"content": {"n": "5"}, "schema": schema}, {"Good": OK}),
            "Rows": act("Select", {"from": "@createArray(1, 2)", "select": {"id": "@item()", "@{concat('k', item())}": True}}, {"Bad": BAD}),
            "Big": act("Query", {"from": "@body('Rows')", "where": "@greater(item()?['id'], 1)"}, {"Rows": OK}),
            "Reply": reply({"text": "@variables('Text')", "n": "@body('Good')?['n']", "big": "@body('Big')"}, {"Big": OK}),
            "Again": reply("second", {"Reply": OK}),
        }))
        self.assertEqual((status, answer), (200, {"text": "n=3", "n": 5, "big": [{"id": 2, "k2": True}]}))
        self.assertEqual((run["actions"]["Again"], run["status"]), ("Failed", "Failed"))  # documented: a second response conflicts

    def test_http_settings_and_secrets(self):
        secret = "made-up-Secret-9f8e7d6c"
        source = flow("http", {
            "Flaky": act("Http", {"method": "POST", "uri": f"{self.url}/flaky", "queries": {}, "body": {"a": "@add(1, 1)"},
                                  "headers": {"X-Api-Key": secret, "X-Site": "@parameters('Site')"},
                                  "retryPolicy": {"type": "fixed", "interval": "PT0.1S", "count": 2}}),
            "Token": act("Http", {"method": "GET", "uri": f"{self.url}/token", "authentication": {
                "type": "ActiveDirectoryOAuth", "tenant": "t", "audience": "a", "clientId": "me", "secret": "@parameters('Key')"}}, {"Flaky": OK}),
            "Missing": act("Http", {"method": "GET", "uri": f"{self.url}/missing"}, {"Token": OK}),
            "Leak": act("Compose", "@int(parameters('Key'))", {"Missing": BAD}),
            "Outside": act("Http", {"method": "GET", "uri": "https://contoso.example/", "retryPolicy": {"type": "none"}}, {"Leak": BAD}),
            "Reply": reply({"tries": "@body('Flaky')['tries']", "code": "@outputs('Missing')['statusCode']",
                            "type": "@outputs('Missing')['headers']['Content-Type']"}, {"Outside": BAD}),
        }, {"Key": {"type": "String", "defaultValue": secret + "-2"}, "Site": {"type": "String", "defaultValue": "site-default"}})
        values = {"FLOW_secret_1": "filled-in-1", "FLOW_Key": "filled-in-2", "FLOW_Site": "filled-in-3"}

        def fill(nodes):
            for entry in nodes[0]["env"]:
                entry["value"] = values[entry["name"]] if entry["type"] == "str" else ""
        status, answer, _ = self.call(source, credentials={k: v for k, v in values.items() if k != "FLOW_Site"}, edit=fill)
        self.assertEqual((status, answer), (200, {"tries": 3, "code": 404, "type": "application/json"}))
        sent = {path: (headers, body) for path, headers, body in LocalServer.seen}
        headers = {k.lower(): v for k, v in sent["/flaky"][0].items()}
        self.assertEqual((headers["x-api-key"], headers["x-site"], sent["/flaky"][1]), ("filled-in-1", "filled-in-3", '{"a":2}'))
        self.assertEqual({k.lower(): v for k, v in sent["/token"][0].items()}["authorization"], "Bearer fake-token-for-me")
        self.assertNotIn("filled-in-2", json.dumps(self.red.request("GET", "/flows")[1]) + "\n".join(self.red.log))
        # An empty setting must fail, not run with an empty value.
        _, _, run = self.call(flow("unset", {"Use": act("Compose", "@parameters('Site')")}, {"Site": {"type": "String", "defaultValue": "x"}}))
        self.assertEqual(run["status"], "Failed")

    def test_split_on_and_conditions(self):
        source = flow("split", {"Item": act("Compose", "@triggerBody()['s']"), "Reply": reply("x", {"Item": OK})},
                      type="Request", kind="Http", splitOn="@triggerBody()?['value']",
                      conditions=[{"expression": "@equals(triggerBody()?['s'], 'go')"}])
        self.load(source)
        self.assertEqual(self.red.request("POST", "/start/split", {"value": [{"s": "go"}, {"s": "no"}, {"s": "go"}]})[0], 202)
        self.assertEqual([self.red.runs.get(timeout=5)["status"] for _ in range(2)], ["Succeeded"] * 2)
        self.assertTrue(self.red.runs.empty())

    def test_unusual_names(self):
        name = "it's */ `odd` ${x} \" \n __proto__"
        _, answer, run = self.call(flow("names", {
            "__proto__": act("Compose", {"__proto__": 1}), name: act("Compose", "@outputs('__proto__')", {"__proto__": OK}),
            "constructor": act("Compose", "x", {name: OK}),
            "Reply": reply("@outputs('it''s */ `odd` ${x} \" \n __proto__')", {"constructor": OK})}))
        self.assertEqual((json.dumps(answer), run["status"]), ('{"__proto__": 1}', "Succeeded"))

    @unittest.skipUnless(ALL_SAMPLES, NO_SAMPLES)
    def test_all_samples_load_and_start(self):
        flows, _ = load(SAMPLES)
        with tempfile.TemporaryDirectory() as folder:
            write(flows, Path(folder))
            tabs = [json.loads(p.read_text()) for p in sorted(Path(folder).glob("*.json"))]
        self.assertEqual(len(tabs), 46)
        known = {t for group in self.red.request("GET", "/nodes")[1] for t in group["types"]} | {"tab"}
        nodes = [n for tab in tabs for n in tab]
        self.assertEqual({n["type"] for n in nodes} - known, set())
        self.assertEqual(len({n["id"] for n in nodes}), len(nodes))
        lines = self.red.deploy(nodes)
        self.assertEqual([line for line in lines if re.search(r"\[(error|warn)\]|missing types", line)], [])
        loaded = self.red.request("GET", "/flows")[1]["flows"]
        self.assertEqual({n["id"] for n in loaded}, {n["id"] for n in nodes})
        self.assertEqual(sum(n["type"] == "tab" for n in loaded), 46)
        # Start each one with an empty body. It must end, or say why it did not start, and never hang.
        ends = Counter()
        for tab in tabs:
            entry = next(n for n in tab if n["type"] in ("inject", "http in"))
            if entry["type"] == "inject":
                self.red.inject(entry["id"], {})
            else:
                self.red.request(entry["method"].upper(), entry["url"], None if entry["method"] == "get" else {})
            try:
                ends[self.red.runs.get(timeout=45)["status"]] += 1
            except queue.Empty:
                self.fail(f"{tab[0]['label']} did not end\n" + "\n".join(self.red.log[-20:]))
        print(f"\n46 sample flows started with an empty body: {dict(ends)}")


@unittest.skipUnless(RED.exists(), "run npm ci --ignore-scripts first")
class MakeNodered(unittest.TestCase):
    """make nodered runs one chosen flow, never everything that was converted."""

    def test_loads_only_the_chosen_flow(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder, "out")
            write([flow("one", {"A": act("Compose", "x")}), flow("two", {"A": act("Compose", "x")})], out)
            command = ["make", "-s", "nodered", f"CONVERTED={out}", f"RED_DIR={folder}/red"]
            for choice in ([], ["FLOW=o"], ["FLOW=missing"]):  # none, two matches, no match
                refused = subprocess.run(command + choice, cwd=ROOT, capture_output=True, text=True, timeout=30)
                self.assertNotEqual(refused.returncode, 0, choice)
                self.assertIn("Load one flow", refused.stdout)
            self.assertFalse(Path(folder, "red").exists())
            process = subprocess.Popen(command + ["FLOW=tw"], cwd=ROOT, env={**os.environ, "PORT": str(port)},
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
            watchdog = threading.Timer(60, os.killpg, (process.pid, signal.SIGKILL))
            watchdog.start()
            try:
                self.assertTrue(any("Started flows" in line for line in process.stdout), "Node-RED did not start")
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/flows", timeout=30) as answer:
                    self.assertEqual([n["label"] for n in json.load(answer) if n["type"] == "tab"], ["two"])
            finally:
                watchdog.cancel()
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=20)
                process.stdout.close()


class Converting(unittest.TestCase):
    @unittest.skipUnless(ALL_SAMPLES, NO_SAMPLES)
    def test_no_sample_action_is_lost_and_no_default_leaks(self):
        flows, _ = load(SAMPLES)
        with tempfile.TemporaryDirectory() as folder:
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(main(["convert", str(SAMPLES), "--to", "nodered", "--out", folder]), 0)
            written = {p.name: p.read_text() for p in Path(folder).iterdir()}
        found = converted = 0
        for source, slug in zip(flows, slugs(flows)):
            nodes = json.loads(written[f"{slug}.json"])
            calls = Counter(m for n in nodes for m in re.findall(r'^const action = \{\n  "name": (".*"),\n  "type": (".*"),\n  "in"', n.get("func", "")))
            _, work = convert(source, slug)
            for step in source.steps:
                self.assertEqual(calls[(json.dumps(step.name), json.dumps(step.type))], 1, step.name)
                found += 1
                converted += step.name not in work.unfinished
        self.assertEqual((found, converted), (510, 368))
        # No message below may quote a default: they can be real secrets.
        everything = "\n".join([*written.values(), out.getvalue(), err.getvalue()])
        for source in flows:
            for spec in source.parameters.values():
                default = spec.get("defaultValue")
                if isinstance(default, str) and len(default) > 1:
                    self.assertFalse(default in everything or json.dumps(default)[1:-1] in everything, f"a default leaked from {source.file}")

    def test_secrets_and_defaults_become_settings(self):
        token = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl"
        hidden = ["hunter2hunter2", "Zm9vYmFyMTIz", token, "default-site-url", "inside-an-object", "abc123def456", "p4ss-in-text", "s3cr3tval", "q8W2e9R4t7"]
        source = flow("f", {
            "Call": act("Http", {"uri": "https://x.example/a?sig=abc123def456&n=1", "headers": {
                "Authorization": "Bearer Zm9vYmFyMTIz", "X-Password": "hunter2hunter2"}, "body": "@{utcNow()} default-site-url/a"}),
            "Text": act("Compose", f"@concat('{token}', outputs('Call'), json('{{\"password\": \"p4ss-in-text\"}}'))"),
            "Init": variable("apiKey", "String", value="s3cr3tval"),
            "Compose_client_secret": act("Compose", "q8W2e9R4t7"),
            "Plain": act("Compose", "https://contoso.example/sites/Marketing/Lists/Travel%20Requests2024/AllItems.aspx"),
        }, {"Site": {"type": "String", "defaultValue": "default-site-url"},
            "Object": {"type": "Object", "defaultValue": {"a": ["inside-an-object"]}}},
            type="OpenApiConnection", inputs={"parameters": {"site": "default-site-url", "o": "inside-an-object"}})
        nodes, work = convert(source, "f")
        written = json.dumps(nodes) + render([work])
        for value in hidden:
            self.assertNotIn(value, written)
        self.assertIn("Travel%20Requests2024", written)
        self.assertRegex(written, r"@\{utcNow\(\)\} @\{parameters\('value_\d'\)\}/a")
        self.assertIn("?sig=@{parameters('secret_", written)
        self.assertIn("outputs('Call')", written)
        env = {e["name"]: e for e in nodes[0]["env"]}
        self.assertEqual({e["value"] for e in env.values()}, {""})
        self.assertEqual((env["FLOW_Site"]["type"], env["FLOW_secret_1"]["type"]), ("str", "cred"))
        for key in env:
            self.assertIn(key.replace("_", "\\_"), render([work]))

    def test_worklist_notes(self):
        _, work = convert(flow("f", {
            "Loop": act("Foreach", foreach="@triggerBody()", runtimeConfiguration={"concurrency": {"repetitions": 20}}, actions={}),
            "Div": act("Compose", "@div(outputs('A'), 2)"), "Div_ok": act("Compose", "@div(float(outputs('A')), length('ab'))"),
            "Path": act("Compose", "@xpath(xml('<a/>'), 'b')"),
            "Child": act("Workflow", {}),
        }), "f")
        notes = {(i.action, i.todo): i.reason for i in work.items}
        self.assertIn("at the same time", notes["Loop", False])
        self.assertIn("decimals", notes["Div", False])
        self.assertNotIn(("Div_ok", False), notes)
        self.assertIn("xml, xpath", notes["Path", True])
        self.assertEqual(work.unfinished, {"Path", "Child"})

    def test_damaged_flows_are_listed(self):
        for actions in ({"A": act("Compose", "x", {"Gone": OK})}, {"A": act("Compose", "x", {"B": OK}), "B": act("Compose", "x", {"A": OK})},
                        {"S": act("Scope", actions={"A": act("Compose", "x")}), "A": act("Compose", "x")}):
            source = flow("f", actions)
            nodes, work = convert(source, "f")
            self.assertIsNone(nodes)
            self.assertEqual(work.unfinished, {s.name for s in source.steps})

    def test_names_and_schedules(self):
        def named(file):
            return Flow("same", file, [], {}, {}, {})
        self.assertEqual(slugs([named("a/b c.json"), named("a/B-c.json"), named("../..")]), ["a-b-c", "a-B-c-2", "flow"])
        self.assertEqual(_seconds_or_cron({"frequency": "Minute", "interval": 5}), ("300", ""))
        self.assertEqual(_seconds_or_cron({"frequency": "Week", "interval": 1, "schedule": {
            "weekDays": ["Tuesday"], "hours": ["8"], "minutes": [0]}}), ("", "0 8 * * 2"))
        self.assertEqual(_seconds_or_cron({"frequency": "Day", "interval": 1, "startTime": "2024-03-21T07:00:00Z"}), ("", "0 7 * * *"))
        self.assertEqual(_seconds_or_cron({"frequency": "Month", "interval": 2}), ("", ""))


if __name__ == "__main__":
    unittest.main()
