"""The Airflow target: what is written, and what real Airflow does with it."""

import ast
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flowescape.cli import main
from flowescape.redact import default_texts
from flowescape.steps import load, to_flow
from flowescape.to_airflow import _order, convert, schedule, write
from flowescape.to_nodered import _zones, slugs
from tests import ALL_SAMPLES, NO_SAMPLES, ROOT, SAMPLES
from tests.test_nodered import BAD, FAILS, LATE, OK, SKIP, act, log, variable

EXPECTED = Path(__file__).parent / "expected" / "airflow"
AIRFLOW = importlib.util.find_spec("airflow") is not None
DAILY = {"type": "Recurrence", "recurrence": {"frequency": "Day", "interval": 1, "startTime": "2026-01-01T07:00:00Z"}}
EVIL = "x'\"\"\"\\\n)__import__('os').system('touch {mark}')#{{{{ 1/0 }}}} }}"


def flow(name, actions, parameters=None, trigger=DAILY, trigger_name="start"):
    return to_flow(name, f"{name}.json",
                   {"triggers": {trigger_name: trigger}, "parameters": parameters or {}, "actions": actions}, {})


def data(text: str) -> dict:
    """The FLOW literal of a DAG file."""
    return json.loads(next(n.value.value for n in ast.parse(text).body
                           if isinstance(n, ast.Assign) and n.targets[0].id == "FLOW"))


class Writing(unittest.TestCase):
    @unittest.skipUnless(ALL_SAMPLES, NO_SAMPLES)
    def test_no_sample_action_is_lost_and_no_default_leaks(self):
        flows, _ = load(SAMPLES)
        with tempfile.TemporaryDirectory() as folder:
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(main(["convert", str(SAMPLES), "--to", "airflow", "--out", folder]), 0)
            written = {p.name: p.read_text() for p in Path(folder).iterdir() if p.is_file()}
        self.assertIn("do not start on a schedule", out.getvalue())
        self.assertEqual(sum(name.endswith(".py") for name in written), 4)
        found = 0
        for source, slug in zip(flows, slugs(flows)):
            text, work = convert(source, slug)
            self.assertEqual(text is None, f"flow_{slug}.py" not in written)
            names = [] if text is None else [
                (spec["name"], spec["type"]) for task in data(written[f"flow_{slug}.py"])["tasks"]
                for call, spec, _ in task["nodes"].values() if call == "run"]
            for step in source.steps:
                if text is None:
                    self.assertIn(step.name, work.unfinished)
                else:
                    self.assertEqual(names.count((step.name, step.type)), 1, step.name)
                found += 1
        self.assertEqual(found, 510)
        everything = "\n".join([*written.values(), out.getvalue(), err.getvalue()])
        for source in flows:
            for spec in source.parameters.values():
                default = spec.get("defaultValue")
                if isinstance(default, str) and len(default) > 1:
                    # FLOW is JSON inside a Python literal, so a default could be there escaped twice
                    once = json.dumps(default)[1:-1]
                    self.assertFalse(any(t in everything for t in (default, once, repr(once)[1:-1])),
                                     f"a default leaked from {source.file}")

    def test_schedules(self):
        zones = _zones()

        def when(**recurrence):
            timetable, _, _, notes = schedule(recurrence, zones)
            return timetable, bool(notes)

        def cron(text, zone="Etc/UTC"):
            return {"cron": text, "zone": zone}

        self.assertEqual(when(frequency="Day", interval=1, timeZone="Central Standard Time", schedule={"hours": ["7"]}),
                         (cron("0 7 * * *", "America/Chicago"), True))  # no minute given
        self.assertEqual(when(frequency="Day", interval=1, timeZone="W. Central Africa Standard Time",
                              startTime="2024-03-21T07:00:00Z"), (cron("0 8 * * *", "Africa/Lagos"), False))
        self.assertEqual(when(frequency="Week", interval=1, startTime="2024-03-23T02:30:00Z",  # Friday evening there
                              timeZone="Central Standard Time"), (cron("30 21 * * 5", "America/Chicago"), False))
        self.assertEqual(when(frequency="Month", interval=1, startTime="2024-03-05T06:00:00Z"), (cron("0 6 5 * *"), False))
        self.assertEqual(when(frequency="Minute", interval=15, startTime="2024-01-01T00:05:00Z"), (cron("5,20,35,50 * * * *"), False))
        self.assertEqual(when(frequency="Hour", interval=6, startTime="2024-01-01T07:10:00Z"), (cron("10 1,7,13,19 * * *"), False))
        self.assertEqual(when(frequency="Minute", interval=7), ({"seconds": 420}, True))
        self.assertEqual(when(frequency="Day", interval=3), ({"seconds": 259200}, True))
        for never in ({"frequency": "Month", "interval": 2}, {"frequency": "Week", "interval": 2, "schedule": {"weekDays": ["Monday"]}},
                      {"frequency": "Month", "interval": 1, "startTime": "2024-01-31T06:00:00Z"},
                      {"frequency": "Day", "interval": 1, "timeZone": "Mars Time"},
                      {"frequency": "Day", "interval": 1, "startTime": "soon"},
                      {"frequency": "Day", "interval": 1, "schedule": {"hours": [24]}},
                      {"frequency": "Day", "interval": 1, "schedule": {"hours": []}}):
            self.assertEqual(when(**never), (None, True), never)

    def test_converting_again_keeps_edits(self):
        source = flow("f", {"Get": act("OpenApiConnection", {})})
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, ".airflowignore").write_text("mine\n")
            write([source], Path(folder))
            path = Path(folder, "flow_f.py")
            edited = path.read_text().replace("'Get': None,", "'Get': my_function,")
            path.write_text(edited)
            write([source], Path(folder))
            write([source], Path(folder))
            self.assertEqual(path.with_suffix(".py.bak").read_text(), edited)
            self.assertEqual(Path(folder, ".airflowignore").read_text(), "mine\nflowescape_runtime\n")

    def test_not_scheduled(self):
        text, work = convert(flow("f", {"A": act("Compose", "x")}, trigger={"type": "Request", "kind": "Button"}), "f")
        self.assertIsNone(text)
        self.assertIn("does not start on a schedule", work.items[0].reason)
        self.assertEqual(work.unfinished, {"A"})

    def test_side_by_side_writes_are_ordered(self):
        order, after, before = _order(flow("f", {
            "Init": variable("Log", "Array"), "A": log("a", {"Init": OK}), "B": log("b", {"Init": OK}),
            "C": act("Compose", "x", {"Init": OK}),
        }))
        self.assertEqual((after["B"], after["C"]), (["Init", "A"], ["Init"]))

    def test_terminate_beside_a_branch_is_listed(self):
        _, work = convert(flow("f", {"Stop": act("Terminate", {"runStatus": "Succeeded"}), "Other": act("Compose", "x")}), "f")
        self.assertEqual(work.unfinished, {"Stop"})


@unittest.skipUnless(AIRFLOW, "run make airflow first")
class InAirflow(unittest.TestCase):
    """Real Airflow 3.4.1. Expected results are worked out from Microsoft's rules, by hand."""

    def setUp(self):
        (ROOT / ".airflow").mkdir(exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=ROOT / ".airflow", prefix="test-")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.dags = self.home / "dags"
        self.dags.mkdir()
        self.env = {**os.environ, "AIRFLOW_HOME": str(self.home), "AIRFLOW__CORE__DAGS_FOLDER": str(self.dags),
                    "AIRFLOW__CORE__LOAD_EXAMPLES": "False"}

    def airflow(self, dag_ids=(), variables=None) -> tuple[dict, str]:
        """(report, log) of tests/airflow_run.py."""
        if not (self.home / "airflow.db").exists():
            subprocess.run([sys.executable, "-m", "airflow", "db", "migrate"], env=self.env, check=True,
                           capture_output=True, timeout=300)
        values = self.home / "variables.json"
        values.write_text(json.dumps(variables or {}))
        done = subprocess.run([sys.executable, str(Path(__file__).with_name("airflow_run.py")), str(self.dags),
                               json.dumps(list(dag_ids)), str(values)], env=self.env, capture_output=True,
                              text=True, timeout=600)
        out = done.stdout + done.stderr
        line = next((l for l in done.stdout.splitlines() if l.startswith("REPORT ")), None)
        self.assertIsNotNone(line, out[-4000:])
        return json.loads(line[7:]), out

    def fake(self, name: str, handlers: dict[str, str]) -> None:
        """Plug Python source into HANDLERS, as a person would."""
        path = self.dags / name
        text = path.read_text()
        for action, code in handlers.items():
            self.assertIn(f"{action!r}: None,", text)
            text = text.replace(f"{action!r}: None,", f"{action!r}: {code},")
        path.write_text(text)

    def put(self, *flows) -> None:
        write(list(flows), self.dags)

    @unittest.skipUnless(ALL_SAMPLES, NO_SAMPLES)
    def test_the_scheduled_samples_load_and_one_runs(self):
        flows, _ = load(SAMPLES)
        write(flows, self.dags)
        spec = (EXPECTED / "gym-subscription-reminder.json").read_text()
        for days in (3, 7):
            date = datetime.now(timezone.utc) + timedelta(days=days)
            spec = spec.replace(f"{{today+{days}}}", f"{date:%Y-%m-%d}")
        spec = json.loads(spec)
        slug = next(s for f, s in zip(flows, slugs(flows)) if f.file == spec["flow"])
        report, _ = self.airflow()
        self.assertEqual(report["errors"], {})
        self.assertEqual(len(report["dags"]), 4)
        for dag in report["dags"].values():
            self.assertEqual((dag["catchup"], dag["paused"]), (False, True))
        self.assertEqual(sorted((d["timetable"], d["zone"]) for d in report["dags"].values()), [
            ("0 6 * * 1", "Etc/UTC"), ("0 7 * * *", "America/Chicago"),
            ("0 8 * * *", "Africa/Lagos"), ("0 8 * * 2", "America/Chicago")])
        original = (self.dags / f"flow_{slug}.py").read_text()
        calls = self.home / "calls.jsonl"
        record = f"(open({str(calls)!r}, 'a').write(json.dumps([{{name!r}}, inputs['parameters']]) + '\\n'), {{reply}})[1]"
        for label, want in spec["runs"].items():
            with self.subTest(label):
                calls.write_text("")
                (self.dags / f"flow_{slug}.py").write_text("import json\n" + original)
                seven = "{'body': {'value': %r}}" % spec["members"]["7"]
                handlers = {
                    "Get_items_3_days": "{'body': {'value': %r}}" % spec["members"]["3"], "Get_items_7_days": seven,
                    "Send_an_email_(V2)": "{'body': None}", "Send_an_email_(V2)_1": "{'body': None}"}
                code = {name: "lambda inputs: " + record.format(name=name, reply=reply) for name, reply in handlers.items()}
                if "fails" in label:
                    code["Get_items_7_days"] = "lambda inputs: 1 / 0"
                self.fake(f"flow_{slug}.py", code)
                report, _ = self.airflow([slug], {f"{slug}.{k}": v for k, v in spec["variables"].items()})
                got = report["runs"][slug]
                self.assertEqual((got["state"], got["tasks"]), (want["dag_state"], want["tasks"]))
                seen = [json.loads(line) for line in calls.read_text().splitlines()]
                if "queries" in want:
                    self.assertEqual(sorted((i for n, i in seen if n.startswith("Get_")), key=lambda i: i["$filter"]),
                                     want["queries"])
                for action, key in (("Send_an_email_(V2)", "to_3_days"), ("Send_an_email_(V2)_1", "to_7_days")):
                    self.assertEqual([i["emailMessage/To"].split("@")[0] for n, i in seen if n == action], want[key])

    def test_run_after_scopes_loops_and_failures(self):
        call = {"host": {"apiId": "/x/shared_teams"}, "parameters": {"text": "@parameters('Key')"}}
        branch = act("If", expression={"equals": ["@mod(item(), 2)", 0]}, actions={"Even": log("even @{item()}")},
                     **{"else": {"actions": {"Odd": log("odd @{item()}")}}})
        self.put(
            flow("rules", {
                "Init": variable("Log", "Array"),
                "Try": act("Scope", after={"Init": OK}, actions={"Boom": act("Compose", FAILS)}),
                "Catch": log("caught", {"Try": BAD}),
                "Never": act("Compose", "x", {"Try": OK}),
                "Join": log("joined", {"Never": SKIP, "Catch": OK}),
                "P1": log("p1", {"Join": OK}), "P2": log("p2", {"Join": OK}),
                "Loop": act("Foreach", after={"P1": OK, "P2": OK}, foreach="@createArray(1, 2)", actions={"Branch": branch}),
                "Call": act("OpenApiConnection", call, {"Loop": OK}),
                "On_timeout": log("late", {"Call": LATE}),
                "On_failure": log("failed", {"Call": BAD}),
                "Show": act("Compose", ["@variables('Log')", "{{ 1 + 1 }}"], {"On_timeout": OK, "On_failure": SKIP}),
            }, {"Key": {"type": "SecureString", "defaultValue": "made-up-default"}}),
            flow("stops", {
                "Get": act("OpenApiConnection", {"host": {"apiId": "/x/shared_rss"}}),
                "Catch": act("Compose", "x", {"Get": BAD}),
            }),
            flow("ends", {
                "Outer": act("Scope", actions={"Check": act("If", expression="@true", actions={
                    "Stop": act("Terminate", {"runStatus": "Failed", "runError": {"code": "9", "message": "enough"}})})}),
                "Next": act("Compose", "x", {"Outer": OK}),
                "Handler": act("Compose", "x", {"Outer": BAD}),
            }),
            flow("unhandled", {"Boom": act("Compose", FAILS), "Next": act("Compose", "x", {"Boom": OK})}),
        )
        self.fake("flow_rules.py", {"Call": "lambda inputs: print('handler says', __import__('airflow.sdk._shared.secrets_masker', fromlist=['x']).redact(inputs['parameters']['text'])) or (_ for _ in ()).throw(TimeoutError(inputs['parameters']['text']))"})
        report, out = self.airflow(["rules", "stops", "ends", "unhandled"], {"rules.FLOW_Key": "filled-in-secret"})
        runs = report["runs"]

        self.assertEqual(runs["rules"]["state"], "success")
        self.assertEqual(runs["rules"]["outputs"]["Show"],
                         [["caught", "joined", "p1", "p2", "odd 1", "even 2", "late"], "{{ 1 + 1 }}"])
        self.assertEqual({n: runs["rules"]["actions"][n] for n in ("Try", "Never", "Call", "On_timeout", "On_failure")},
                         {"Try": "Failed", "Never": "Skipped", "Call": "TimedOut", "On_timeout": "Succeeded", "On_failure": "Skipped"})
        self.assertEqual([runs["rules"]["tasks"][n] for n in ("Try", "Never", "Call", "On_failure", "end_of_flow")],
                         ["failed", "skipped", "failed", "skipped", "success"])
        self.assertIn("handler says ***", out)  # as a real worker logs it; dag.test() prints without masking
        self.assertNotIn("filled-in-secret", out)

        self.assertEqual((runs["stops"]["state"], runs["stops"]["tasks"], runs["stops"]["actions"]),
                         ("failed", {"Get": "failed", "Catch": "skipped", "end_of_flow": "failed"}, {}))
        self.assertIn("shared_rss needs its own login", out)

        self.assertEqual((runs["ends"]["state"], runs["ends"]["tasks"]),
                         ("failed", {"Outer": "success", "Next": "skipped", "Handler": "skipped", "end_of_flow": "failed"}))
        self.assertIn("Terminate ended the flow as Failed: 9: enough", out)

        self.assertEqual((runs["unhandled"]["state"], runs["unhandled"]["tasks"]),
                         ("failed", {"Boom": "failed", "Next": "skipped", "end_of_flow": "failed"}))

    def test_trigger_conditions_are_checked_once(self):
        self.airflow()  # sets up the database first, which takes a while
        until = datetime.now(timezone.utc) + timedelta(seconds=40)
        before = {**DAILY, "conditions": [{"expression": f"@less(utcNow(), '{until:%Y-%m-%dT%H:%M:%SZ}')"}]}
        self.put(
            flow("once", {"Slow": act("OpenApiConnection", {}), "Next": act("Compose", "@equals(parameters('Empty'), '')", {"Slow": OK})},
                 {"Empty": {"type": "String", "defaultValue": ""}}, trigger=before),
            flow("never", {"A": act("Compose", "x"), "B": act("Compose", "x")},
                 trigger={"type": "Recurrence", "recurrence": {**DAILY["recurrence"], "endTime": "2099-02-01T00:00:00Z"}, "conditions": [{"expression": "@false"}]}),
        )
        self.fake("flow_once.py", {"Slow": f"lambda inputs: __import__('time').sleep(max(0, {until.timestamp()} + 1 - __import__('time').time()))"})
        report = self.airflow(["once", "never"])[0]
        runs, never = report["runs"], report["dags"]["never"]
        self.assertEqual((never["catchup"], never["end"]), (False, "2099-02-01 00:00:00+00:00"))
        self.assertEqual((runs["once"]["state"], runs["once"]["actions"]), ("success", {"Slow": "Succeeded", "Next": "Succeeded"}))
        self.assertIs(runs["once"]["outputs"]["Next"], True)  # a setting without a value that may be empty is ''
        self.assertEqual((runs["never"]["actions"], set(runs["never"]["tasks"].values())), ({}, {"skipped"}))

    def test_hostile_names_and_values_stay_data(self):
        mark = self.home / "injected"
        evil = EVIL.format(mark=mark)
        trigger = {"type": "Recurrence", "recurrence": {"frequency": "Day", "interval": 1, "startTime": evil, "timeZone": evil}}
        source = flow("hostile", {
            evil: act("Compose", evil),
            "end_of_flow": act("Compose", {"__classname__": evil, evil: "{{ 1/0 }}"}, {evil: OK}),
            "Call " + evil: act("OpenApiConnection", {"host": {"apiId": "/x/" + evil}}, {"end_of_flow": OK}),
        }, {evil: {"type": "String", "defaultValue": "d"}}, trigger, evil)
        source.name = evil
        text, work = convert(source, "hostile")
        # Apart from the data and the handler names, the file is the same as for a harmless flow.
        def shape(code):
            tree = ast.parse(code)
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant):
                    node.value = 0
            return ast.dump(tree)
        harmless, _ = convert(flow("f", {"Call": act("OpenApiConnection", {})}), "f")
        self.assertEqual(shape(text), shape(harmless))
        write([], self.dags)  # the runtime folder
        (self.dags / "flow_hostile.py").write_text(text)
        report, _ = self.airflow(["hostile"])
        self.assertEqual(report["errors"], {})
        self.assertEqual(len(report["dags"]["hostile"]["tasks"]), 4)
        outputs = report["runs"]["hostile"]["outputs"]
        self.assertEqual(outputs[evil], evil.replace("@@", "@"))
        self.assertEqual(outputs["end_of_flow"], {"__classname__": evil, evil: "{{ 1/0 }}"})
        self.assertFalse(mark.exists())


if __name__ == "__main__":
    unittest.main()
