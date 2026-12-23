"""What the converter writes and lists, on made-up flows. Needs Node.js, but no samples, Node-RED or Airflow."""

import ast
import io
import json
import os
import re
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from flowescape import to_airflow, to_nodered
from flowescape.cli import _safe, main
from flowescape.redact import Redactor
from flowescape.steps import to_flow
from flowescape.to_nodered import _inject_schedule, convert
from flowescape.worklist import Worklist, render


def act(type_, inputs=None, after=None, **keys):
    return {"type": type_, "runAfter": after or {}, **({} if inputs is None else {"inputs": inputs}), **keys}


def flow(actions, parameters=None, trigger=None, name="f"):
    trigger = trigger or {"type": "Request", "kind": "Http", "inputs": {}}
    return to_flow(name, f"{name}.json", {"triggers": {"start": trigger}, "parameters": parameters or {}, "actions": actions}, {})


def spec(nodes, name):
    """The definition written for one action."""
    code = next(n["func"] for n in nodes if n.get("func", "").startswith(f'const action = {{\n  "name": {json.dumps(name)}'))
    return json.loads(code.removeprefix("const action = ").split(";\n")[0])


def listed(work, action, todo):
    return " | ".join(i.reason for i in work.items if i.action == action and i.todo == todo)


def run(*arguments):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main([str(a) for a in arguments])
    return code, out.getvalue() + err.getvalue()


DAILY = {"type": "Recurrence", "recurrence": {"frequency": "Day", "interval": 1, "startTime": "2026-01-01T07:00:00Z"}}
ENV = {"Env": {"type": "String", "defaultValue": "Production"}}


class Defaults(unittest.TestCase):
    """A text that equals a parameter default must not turn into that parameter."""

    def test_a_condition_never_compares_a_parameter_with_itself(self):
        nodes, work = convert(flow({
            "Text": act("If", expression="@equals(parameters('Env'),'Production')", actions={}),
            "Rule": act("If", expression={"equals": ["@parameters('Env')", "Production"]}, actions={}),
        }, ENV), "f")
        self.assertEqual(spec(nodes, "Text")["expression"], "@equals(parameters('Env'),parameters('value_1'))")
        self.assertEqual(spec(nodes, "Rule")["expression"], {"equals": ["@parameters('Env')", "@parameters('value_1')"]})
        self.assertNotIn("Production", json.dumps(nodes) + render([work]))
        todo = listed(work, None, True)
        self.assertIn("fill in setting FLOW_value_1: the original text held the default of parameter Env", todo)
        self.assertIn("Replaced in Text > expression; Rule > expression > equals", todo)
        self.assertIn('"emptyAllowed": false', next(n["func"] for n in nodes if n.get("name") == "Start"))

    def test_names_keep_working(self):
        schema = {"type": "object", "properties": {"Status1": {"type": "integer", "title": "Production"}}}
        nodes, work = convert(flow({
            "Init": act("InitializeVariable", {"variables": [{"name": "Production", "type": "String"}]}),
            "Object": act("Compose", {"Production": 1, "read": "@body('X')?['Production']", "v": "@variables('Production')"}),
            "Pick": act("Switch", expression="@parameters('Env')", cases={"Production": {"case": "Production", "actions": {"In": act("Compose", 1)}}}),
            "Parse": act("ParseJson", {"content": "{}", "schema": schema}),
            "Hidden": act("ParseJson", {"content": "{}", "schema": {"type": "object", "properties": {"Production": {"type": "integer"}}}}),
        }, {**ENV, "Type": {"type": "String", "defaultValue": "Integer"}}), "f")
        self.assertEqual(spec(nodes, "Object")["inputs"], {"@parameters('value_1')": 1, "read": "@body('X')?[parameters('value_1')]",
                                                           "v": "@variables(parameters('value_1'))"})
        self.assertEqual(spec(nodes, "Init")["inputs"]["variables"], [{"name": "@parameters('value_1')", "type": "String"}])
        pick = spec(nodes, "Pick")
        self.assertEqual((pick["cases"], pick["branches"]), ({"Production": "@parameters('value_1')"}, ["case Production", "default"]))
        self.assertEqual(spec(nodes, "Parse")["inputs"]["schema"], {"type": "object", "properties": {"Status1": {"type": "integer"}}})
        self.assertIn("schema holds a parameter value", listed(work, "Hidden", True))
        self.assertNotIn("Parse", work.unfinished)
        self.assertIn("Names are written as they are", listed(work, None, False))  # the case

    def test_other_ways_to_write_a_default(self):
        site = "https://contoso.example/Sites/HR 1"
        for text in ("https%3A%2F%2Fcontoso.example%2FSites%2FHR%201", "HTTPS://Contoso.example/sites/hr 1",
                     "aHR0cHM6Ly9jb250b3NvLmV4YW1wbGUvU2l0ZXMvSFIgMQ==", "https%3A%2F%2Fcontoso.example%2FSites%2FHR+1"):
            nodes, _ = convert(flow({"A": act("Compose", f"go {text} now")}, {"Site": {"type": "String", "defaultValue": site}}), "f")
            self.assertNotIn(text.rstrip("="), json.dumps(nodes), text)
        nodes, _ = convert(flow({"A": act("Compose", "in production today")}, ENV), "f")
        self.assertEqual(spec(nodes, "A")["inputs"], "in production today")

    def test_a_default_in_a_name_is_mentioned(self):
        for source in (flow({"A": act("Compose", 1)}, ENV, name="Production run"), flow({"To Production": act("Compose", 1)}, ENV)):
            self.assertIn("Names are written as they are", listed(convert(source, "f")[1], None, False))
        self.assertNotIn("Names are", listed(convert(flow({"A": act("Compose", 1)}, ENV), "f")[1], None, False))


def cleaned(value, **options):
    redactor = Redactor(flow({}))
    return json.dumps(redactor.clean(value, "A", **options)), redactor


class Secrets(unittest.TestCase):
    def test_each_pattern(self):
        for text, secret in {
            "x eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2ln": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2ln",
            "x eyJaaaaaaaaaaaa.bbbbbbbb.c": "eyJaaaaaaaaaaaa.bbbbbbbb.c",
            "Authorization: Bearer abcdefghij": "abcdefghij", "basic dXNlcjpwYXNz": "dXNlcjpwYXNz",
            '{"password": "a \\"b"}': 'a \\"b', "{'pwd':'x1'}": "x1", '{"dbPwd":"x1"}': '"x1"',
            '{\\"password\\":\\"p,w\\"}': "p,w", '[{"Key":"apiKey","Value":"v 1"}]': "v 1",
            "Server=s;Pwd=p@ss;": "p@ss", "password=abc": "abc", "pass=q(1)": "q(1)", "AccountKey=abcd1234==": "abcd1234",
            "Password: p@ssw0rd": "p@ssw0rd", "token: abc1": "abc1", "sasKey=abc1": "abc1",
            "https://x.example/f?code=abcdefgh12": "abcdefgh12", "Cookie: a=b; c=d": "a=b; c=d",
            "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----": "abc",
            "id AKIAABCDEFGHIJKLMNOP": "AKIAABCDEFGHIJKLMNOP", "ghp_" + "a1" * 12: "a1a1", "github_pat_" + "a1" * 12: "a1a1",
            "xoxb-1234567890-a": "1234567890", "sk-" + "a" * 16: "aaaa", "AIza" + "a" * 32: "aaaa",
            "https://hooks.slack.com/services/T0/B0/x": "T0/B0/x", "ftp://user:p@ss@host.example/": "p@ss",
            "<config><Password>x y</Password></config>": "x y", "a1B2c3D4e5F6g7H8i9J0k1L2m3": "a1B2c3D4e5F6g7H8i9J0k1L2m3",
        }.items():
            shown, redactor = cleaned(text)
            self.assertNotIn(json.dumps(secret)[1:-1].strip('\\"'), shown, text)
            self.assertIn("parameters('secret_1')", shown, text)
            self.assertNotIn(secret, repr(redactor))

    def test_names_that_give_a_secret_away(self):
        for name in ("password", "Passwd", "pass", "passphrase", "dbPwd", "db_pwd", "dbPass", "sasKey", "Cookie", "Set-Cookie", "clientSecret",
                     "x-api-key", "Authorization", "accessToken", "sig", "ConnectionString"):
            self.assertEqual(cleaned({name: "q1"})[0], json.dumps({name: "@parameters('secret_1')"}), name)
        for value in ({"password": {"value": "q1", "list": ["q1"]}}, {"Key": "apiKey", "Value": "q1"}, {"NAME": "apiKey", "VALUE": "q1"},
                      {"type": "Raw", "value": "q1"}, {"secret": "Bearer q1"}):
            self.assertNotIn("q1", cleaned(value)[0], value)
        shown, redactor = cleaned({"password": 1234})
        self.assertEqual((shown, redactor.settings["secret_1"].type), (json.dumps({"password": "@parameters('secret_1')"}), "int"))

    def test_expressions(self):
        for text in ("@base64('user:hunter2')", "@concat('Basic ', base64(concat('user', ':', 'hunter2')))",
                     "@equals(triggerBody()?['password'], 'hunter2')", "@equals('hunter2', triggerBody()?['password'])",
                     "@equals(toLower(variables('apiKey')), 'hunter2')", "@json('{\"password\": \"hunter2\"}')"):
            shown, _ = cleaned(text)
            self.assertNotIn("hunter2", shown, text)
        self.assertNotIn("hunter2", cleaned({"equals": ["@triggerBody()?['password']", "hunter2"]})[0])
        self.assertNotIn("hunter2", cleaned({"password": "@if(true, 'hunter2', '')"})[0])

    def test_ordinary_text_stays(self):
        for value in ("Forgot your password? Reset the token: see below.", "https://contoso.example/a/b?key=Title&sort=asc", "bypass=true compass: north",
                      "Passport: required", "@equals(triggerBody()?['name'], 'hunter2')", "@base64('just some text')", "a==b token == 1", "10:30 basic plan",
                      {"type": "string", "pattern": "x"}, {"properties": {"password": {"type": "string"}}}, {"password": ""}, {"password": "@{variables('p')}"},
                      {"tokenType": "Bearer", "passengers": "2", "maxTokens": 100}, "<b>bold</b> user@contoso.example"):
            self.assertEqual(cleaned(value)[0], json.dumps(value))

    def test_a_secret_is_hidden_before_the_place_that_gives_it_away(self):
        nodes, _ = convert(flow({"First": act("Compose", "try hunter2hunter2"), "Then": act("Compose", {"password": "hunter2hunter2"})}), "f")
        self.assertNotIn("hunter2", json.dumps(nodes))

    def test_long_text_takes_no_quadratic_time(self):
        size = 300_000
        texts = [part * (size // len(part)) for part in (
            "eyJabcdefgh", "eyJ", "password", "password:", 'password"', "password=", '"password":"', "Basic ", "<a", "<password>", "a:b@", "://a:",
            "a1B2", "-----BEGIN ", "@{", " ", "\\", 'pass\\"', '"key":"', "cookie:")]
        texts += [f"@concat({part * (size // len(part))})" for part in ("'", "''", "base64(", "['password'],", "x,", "'a',")]
        texts.append(" ".join(f"password=value{n}x" for n in range(size // 30)))
        for text in texts:
            started = time.monotonic()
            cleaned(text)
            self.assertLess(time.monotonic() - started, 6, text[:20])


class Listed(unittest.TestCase):
    """Whatever is not applied is on the worklist. To do stops the run, Check does not."""

    def note(self, action, todo, convert_one=convert):
        _, work = convert_one(flow({"A": action}, trigger=DAILY), "f")
        self.assertEqual("A" in work.unfinished, todo, listed(work, "A", True))
        return listed(work, "A", todo)

    def test_action_settings(self):
        web = {"method": "GET", "uri": "https://contoso.example"}
        for target in (convert, to_airflow.convert):
            def config(**keys):
                return act("Http", web, runtimeConfiguration=keys)
            self.assertIn("static result", self.note(config(staticResult={"name": "S", "staticResultOptions": "Enabled"}), True, target))
            self.assertNotIn("static", self.note(config(staticResult={"name": "S", "staticResultOptions": "Disabled"}), False, target))
            self.assertIn("hidden from the run history", self.note(config(secureData={"properties": ["inputs"]}), False, target))
            self.assertIn("runtimeConfiguration.paginationPolicy.minimumItemCount", self.note(config(paginationPolicy={"minimumItemCount": 9}), True, target))
            self.assertIn("sent in parts", self.note(config(contentTransfer={"transferMode": "Chunked"}), False, target))
            self.assertIn("brandNew", self.note(act("Compose", "x", brandNew=1), True, target))
            self.assertIn("operationOptions Odd", self.note(act("Http", web, operationOptions="DisableAsyncPattern, Odd"), True, target))
            self.assertIn("inputs.cookie", self.note(act("Http", {**web, "cookie": "x"}), True, target))
            self.assertIn("A 202 answer", self.note(act("Http", web), False, target))
            self.assertNotIn("202", self.note(act("Http", web, operationOptions="DisableAsyncPattern"), False, target))
            self.assertIn("202 answer at once", self.note(act("Response", {"statusCode": 200}, operationOptions="Asynchronous"), False, target))
            self.assertIn("retry policy", self.note(act("Http", {**web, "retryPolicy": {"type": "odd"}}), True, target))
            self.assertIn("sign-in", self.note(act("Http", {**web, "authentication": {"type": "ManagedServiceIdentity"}}), True, target))
            self.assertIn("tracked properties", self.note(act("Compose", 1, trackedProperties={"a": 1}), False, target))
            self.assertIn("limit", self.note(act("Scope", actions={}, limit={"timeout": "PT1M"}), False, target))
            self.assertIn("schema rules are not checked: maxLength, pattern", self.note(act("ParseJson", {
                "content": "x", "schema": {"type": "string", "pattern": "a", "maxLength": 1, "title": "t"}}), False, target))
            self.assertIn("would round", self.note(act("Compose", {"id": [9007199254740993]}), True, target))
            connector = act("OpenApiConnection", {"retryPolicy": {"type": "none"}, "host": {"apiId": "/x/shared_a"}}, limit={"timeout": "PT1M"},
                            runtimeConfiguration={"paginationPolicy": {"minimumItemCount": 5}, "contentTransfer": {"transferMode": "Chunked"}})
            self.assertIn("not applied: retryPolicy, limit.timeout, runtimeConfiguration.paginationPolicy.minimumItemCount, "
                          "runtimeConfiguration.contentTransfer.transferMode", self.note(connector, True, target))
            self.assertIn("another flow", self.note(act("Workflow", {}), True, target))
            for unsupported in ("Until", "Join", "Table", "DecrementVariable"):
                self.assertIn(f"action type {unsupported}", self.note(act(unsupported, {}), True, target))

    def test_notes_that_only_ask_for_a_check(self):
        self.assertIn("lost when Node-RED restarts", self.note(act("Wait", {"interval": {"count": 1, "unit": "Day"}}), False))
        self.assertIn("worker slot", self.note(act("Wait", {"interval": {"count": 1, "unit": "Day"}}), False, to_airflow.convert))
        self.assertIn("decimals", self.note(act("Compose", "@div(variables('a'), 2)"), False))
        self.assertIn("workflow()", self.note(act("Compose", "@workflow().name"), False))
        self.assertIn("reads headers", self.note(act("Compose", "@triggerOutputs()['headers']['X-A']"), False))
        for loop, text in (({}, "If the original ran them in parallel"), ({"runtimeConfiguration": {"concurrency": {"repetitions": 5}}}, "at the same time"),
                           ({"operationOptions": "Sequential"}, "one by one")):
            self.assertIn(text, self.note(act("Foreach", foreach="@createArray(1)", actions={}, **loop), False))
        _, work = convert(flow({"My loop": act("Foreach", foreach="@createArray(1)", actions={}), "R": act("Compose", "@result( 'My loop' )"),
                                "S": act("Compose", "@result('Other')")}), "f")
        self.assertIn("result() of a loop", listed(work, "R", False))
        self.assertEqual(listed(work, "S", False), "")

    def test_trigger_settings(self):
        request = {"type": "Request", "kind": "Http", "inputs": {"schema": {}}}
        for trigger, todo, stops in (
            ({**request, "runtimeConfiguration": {"concurrency": {"runs": 1}}}, "runs can overlap", False),
            ({**request, "operationOptions": "SingleInstance"}, "runs can overlap", False),
            ({**request, "runtimeConfiguration": {"concurrency": {"maximumWaitingRuns": 5}}}, "waiting", False),
            ({**request, "operationOptions": "EnableSchemaValidation"}, "EnableSchemaValidation", True),
            ({**request, "inputs": {"relativePath": "/a/{b}"}}, "inputs.relativePath", True),
            ({**request, "splitOnConfiguration": {"correlation": {}}}, "splitOnConfiguration", True),
            ({**DAILY, "operationOptions": "SingleInstance"}, "runs can overlap", False),
            ({**DAILY, "brandNew": 1}, "brandNew", True),
            ({**request, "conditions": [{"expression": {"equals": ["@1", 9007199254740993]}}]}, "would round", True),
        ):
            for target in (convert, to_airflow.convert) if trigger["type"] == "Recurrence" else (convert,):
                made, work = target(flow({"A": act("Compose", "x")}, trigger=trigger), "f")
                self.assertIn(todo, listed(work, None, True), trigger)
                start = spec(made, "start") if target is convert else dag_data(made)["trigger"]
                self.assertEqual("todo" in start, stops, trigger)
        _, work = convert(flow({}, trigger={**request, "runtimeConfiguration": {"secureData": {"properties": ["inputs"]}}}), "f")
        self.assertIn("hidden from the run history", listed(work, None, False))
        _, work = convert(flow({}, trigger={"type": "OpenApiConnection", "recurrence": {"frequency": "Minute"}, "inputs": {}}), "f")
        self.assertIn("not supported: recurrence", listed(work, None, True))
        _, work = convert(flow({}), "f")
        self.assertIn("httpNodeAuth", listed(work, None, True))

    def test_dag_with_other_triggers(self):
        source = flow({"A": act("Compose", "x")}, trigger={**DAILY, "splitOn": "@triggerBody()"})
        source.triggers["other"] = {"type": "Request"}
        _, work = to_airflow.convert(source, "f")
        self.assertIn("trigger other is left out", listed(work, None, True))
        self.assertIn("splits its data", listed(work, None, True))

    def test_inject_schedules(self):
        day = {"frequency": "Day", "interval": 1}

        def notes(recurrence):
            repeat, cron, found = _inject_schedule(recurrence)
            return repeat or cron, " | ".join(t for todo, t in found if todo), " | ".join(t for todo, t in found if not todo)

        when, todo, check = notes({**day, "schedule": {"hours": ["7"]}, "timeZone": "Central Standard Time", "endTime": "2026-02-01T00:00:00Z", "count": 3})
        self.assertEqual(when, "0 7 * * *")
        for text in ("The original used Central Standard Time", "end time", "number of runs"):
            self.assertIn(text, todo)
        self.assertIn("gives no minute", check)
        # A start time with a zone of its own is moved to the zone of the flow, one without is in it already.
        when, todo, check = notes({**day, "startTime": "2026-01-01T07:00:00Z", "timeZone": "Central Standard Time"})
        self.assertEqual((when, "used Central Standard Time" in todo), ("0 1 * * *", True))
        self.assertIn("start time", check)
        self.assertNotIn("no minute", check)
        self.assertEqual(notes({**day, "startTime": "2026-01-01T07:30:00", "timeZone": "Central Standard Time"})[0], "30 7 * * *")
        when, todo, _ = notes({**day, "startTime": "2026-01-01T07:00:00+02:00"})
        self.assertEqual((when, "used UTC" in todo), ("0 5 * * *", True))
        self.assertEqual(notes({"frequency": "Week", "interval": 1, "startTime": "2026-01-02T07:00:00Z"})[0], "0 7 * * 5")  # a Friday
        when, todo, check = notes({"frequency": "Minute", "interval": 5})
        self.assertEqual((when, todo), ("300", ""))
        self.assertIn("counts from when Node-RED starts", check)
        for odd in ({**day, "timeZone": "Mars Time", "schedule": {"hours": [7]}}, {**day, "startTime": "soon"}, {"frequency": "Month", "interval": 2}):
            self.assertEqual(notes(odd)[0], "", odd)
            self.assertIn("does not fit", notes(odd)[1])
        self.assertIn("brandNew", notes({**day, "brandNew": 1, "schedule": {"hours": [7]}})[1])

    def test_dag_schedules(self):
        zones = to_nodered._zones()
        timetable, start, end, notes = to_airflow.schedule({"frequency": "Day", "interval": 1, "startTime": "2026-01-01T07:00:00Z", "endTime": "2026-02-01T00:00:00Z"}, zones)
        self.assertEqual((start, end, notes), ("2026-01-01T07:00:00+00:00", "2026-02-01T00:00:00+00:00", []))
        self.assertEqual(to_airflow.schedule({"frequency": "Day", "interval": 1, "startTime": "2026-01-01T07:00:00Z", "endTime": "2025-02-01T00:00:00Z"}, zones)[0], None)
        for recurrence in ({"frequency": "Minute", "interval": 7}, {"frequency": "Hour", "interval": 6}, {"frequency": "Day", "interval": 1, "schedule": {"hours": [7]}}):
            self.assertIn("approximated", " ".join(to_airflow.schedule(recurrence, zones)[3]), recurrence)
        text, work = to_airflow.convert(flow({}, trigger={"type": "Recurrence", "recurrence": {
            "frequency": "Minute", "interval": 7, "endTime": "2026-02-01T00:00:00Z", "brandNew": 1}}), "f")
        self.assertEqual(dag_data(text)["end"], "2026-02-01T00:00:00+00:00")
        self.assertIn("approximated", listed(work, None, False))
        self.assertIn("created paused", listed(work, None, False))
        self.assertIn("brandNew", listed(work, None, True))
        self.assertIsNone(to_airflow.schedule({"frequency": "Day", "interval": 1, "count": 3}, zones)[0])

    def test_dag_checks_trigger_conditions_in_one_task(self):
        text, _ = to_airflow.convert(flow({"A": act("Compose", 1), "B": act("Compose", 2), "C": act("Compose", 3, {"A": ["Succeeded"]})},
                                          trigger={**DAILY, "conditions": [{"expression": "@true"}]}), "f")
        tasks = {t["id"]: (t["after"], t["ancestors"][:1]) for t in dag_data(text)["tasks"]}
        self.assertEqual(tasks, {"start_of_flow": ([], []), "A": (["start_of_flow"], ["start_of_flow"]), "B": (["start_of_flow"], ["start_of_flow"]),
                                 "C": (["A"], ["start_of_flow"]), "end_of_flow": (["B", "C"], ["start_of_flow"])})
        self.assertNotIn("start_of_flow", to_airflow.convert(flow({}, trigger=DAILY), "f")[0])


def dag_data(text):
    return json.loads(next(n.value.value for n in ast.parse(text).body if isinstance(n, ast.Assign) and n.targets[0].id == "FLOW"))


class Files(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

    def put(self, name, actions, **definition):
        path = self.folder / "in" / f"{name}.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"properties": {"definition": {"triggers": {"start": DAILY}, "actions": actions, **definition}}}))

    def test_one_bad_flow_does_not_stop_the_others(self):
        self.put("good", {"A": act("Compose", "x")})
        self.put("number", {"L": act("Foreach", foreach="@createArray(1)", actions={}, runtimeConfiguration={"concurrency": 5})})
        self.put("actions", {"A": "not an action"})
        self.put("parameters", {}, parameters=["x"])
        self.put("odd", {"A": act("Switch", expression="@1", cases={"One": {"case": 1, "actions": {}}}), "B": act("OpenApiConnection", {"host": {"apiId": "/a"}})})
        self.put("crash", {"A": act("Compose", "x")}, triggers={"start": {"type": "Recurrence", "recurrence": {"schedule": {"hours": 5}, "frequency": "Day"}}})
        (self.folder / "in" / "broken.json").write_text('{"properties": ')
        for target in ("nodered", "airflow"):
            out = self.folder / target
            code, said = run("convert", self.folder / "in", "--to", target, "--out", out)
            self.assertEqual(code, 1, said)
            text = (out / "worklist.md").read_text()
            for name in ("good", "number", "odd"):
                self.assertTrue(list(out.glob(f"*{name}.*")), name)
            for name in ("actions", "parameters", "broken"):
                self.assertFalse(list(out.glob(f"*{name}.*")), name)
                self.assertRegex(text, rf"{name}.json: .*skipped")
            for name in ("actions", "parameters"):
                self.assertRegex(text, rf"## {name}\n\n.*not converted.*\n(.*\n)+?.*flow not converted: malformed")
        self.assertEqual(run("inventory", self.folder / "in")[0], 1)

    def test_an_unexpected_error_is_listed(self):
        def explode(flow, slug, defaults):
            raise KeyError("made-up-secret")
        [work] = to_nodered.convert_all([flow({"A": act("Compose", 1)})], self.folder, explode)
        self.assertEqual((work.output, work.failed, work.unfinished), (None, True, {"A"}))
        self.assertIn("KeyError", work.items[0].reason)
        self.assertNotIn("made-up-secret", work.items[0].reason)

    def test_a_complete_conversion_returns_zero(self):
        self.put("good", {"A": act("Compose", "x")})
        self.assertEqual(run("convert", self.folder / "in", "--to", "nodered", "--out", self.folder / "out")[0], 0)

    def test_edits_and_older_output_are_kept_aside(self):
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.folder)
        for target, pattern in (("nodered", "one.json"), ("airflow", "flow_one.py")):
            self.put("one", {"A": act("Compose", "x")})
            run("convert", "in", "--to", target)
            out = Path("converted", target)
            for edit in ("first edit", "second edit", "first edit"):  # the last one is kept already
                (out / pattern).write_text(edit)
                run("convert", "in", "--to", target)
            self.assertEqual([p.read_text() for p in sorted(out.glob("*.bak*"))], ["first edit", "second edit"])
            (out / "worklist.md").write_text("- [x] done")
            (out / pattern).write_text("third edit")
            Path("in/one.json").rename("in/two.json")
            code, said = run("convert", "in", "--to", target)
            self.assertIn("Renamed 1 files", said)
            self.assertFalse((out / pattern).exists())
            self.assertIn("third edit", [p.read_text() for p in out.glob("*.bak*")])
            self.assertEqual((out / "worklist.md.bak").read_text(), "- [x] done")
            # A folder that somebody chose can hold other things
            mine = Path("mine", target)
            mine.mkdir(parents=True)
            (mine / pattern).write_text("other")
            run("convert", "in", "--to", target, "--out", mine)
            self.assertEqual((mine / pattern).read_text(), "other")
            Path("in/two.json").unlink()

    def test_names_cannot_drive_markdown_or_the_terminal(self):
        name = "a\x1b[31m\r\n# b\u202e <i> [x](y) | `c` *d* _e_ ! & \\"
        source = flow({name: act("OpenApiConnection", {})}, name=name)
        text = render([convert(source, "f")[1]], [f"{name}: skipped"])
        self.assertFalse([c for c in text if c != "\n" and not c.isprintable()])
        self.assertNotRegex(text, r"(?m)^# b")
        for mark in "<>[]|`*_!&#":
            self.assertNotRegex(text.split("## Not read")[1].split("\n## ")[0].split("- [ ] ")[1], rf"(?<!\\){re.escape(mark)}", mark)
        self.assertEqual(_safe("a\x1b[31m\r\nb\u202ec"), "a?[31m??b?c")
        self.put("x", {name: act("Compose", 1), "B": act("\x1b[2J", {})})
        self.assertNotIn("\x1b", run("inventory", self.folder / "in")[1])

    def test_to_do_and_check_are_apart(self):
        work = Worklist("f", "f.json", 2, "f.json")
        work.add("A", True, "finish me")
        work.add("B", False, "look at me")
        text = render([work])
        todo, check = text.split("### To do")[1].split("### Check")
        self.assertIn("finish me", todo)
        self.assertIn("look at me", check)
        self.assertNotIn("look at me", todo)
        self.assertIn("1 converted, 1 need work", text)


if __name__ == "__main__":
    unittest.main()
