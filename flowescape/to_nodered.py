"""Write a flow as a Node-RED tab: one Function node per action, wired in run-after order.

The nodes hold the action's own definition and call runtime/engine.js, which decides whether
an action runs, is skipped, or ends the run. Containers have a closing node that waits for the
last actions inside.
"""

import hashlib
import json
import re
import shutil
import subprocess
from collections import defaultdict
from collections.abc import Callable, Iterable
from copy import deepcopy
from datetime import datetime
from functools import cache
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from zoneinfo import ZoneInfo

from flowescape.redact import Redactor, default_texts
from flowescape.steps import CHILD_FLOW_TYPE, Flow, Level, Step, kind
from flowescape.worklist import FLOW, RUNTIME, ScanError, Worklist, scan

ROW = 80
_LOOP_NOTE = {
    True: "ran several items at the same time, here they run one by one in order",
    False: "items run one by one in order. If the original ran them in parallel, order and timing differ",
}
_HTTP_AUTH = {"None", "Raw", "Basic", "ActiveDirectoryOAuth"}
_CHECKED_WORDS = {"type", "properties", "required", "items", "enum"}  # what checkSchema in engine.js reads
_SCHEMA_WORDS = _CHECKED_WORDS | {"title", "description", "$schema", "default", "examples"}
MAX_EXACT = 2**53 - 1  # JavaScript rounds whole numbers above this
_RETRY_TYPES = {"default", "none", "fixed", "exponential"}
# What we read from an action, apart from what every action has. Any other setting goes on the worklist.
_USED_SETTINGS = {
    "If": {"expression"}, "Switch": {"expression", "cases"}, "Response": {"kind"},
    "Foreach": {"foreach", "runtimeConfiguration.concurrency.repetitions", "operationOptions Sequential"},
    "Http": {"limit.timeout", "operationOptions DisableAsyncPattern"},
}
_USED_INPUTS = {
    "Http": {"method", "uri", "headers", "queries", "body", "authentication", "retryPolicy"},
    "Response": {"statusCode", "headers", "body", "schema"}, "ParseJson": {"content", "schema"},
    "Query": {"from", "where"}, "Select": {"from", "select"}, "Wait": {"interval", "until"},
    "Terminate": {"runStatus", "runError"}, "InitializeVariable": {"variables"},
    **dict.fromkeys(("SetVariable", "IncrementVariable", "AppendToArrayVariable", "AppendToStringVariable"), {"name", "value"}),
}
_HIDDEN = "its inputs or outputs were hidden from the run history. Here the debug panel, logs or Airflow's database can show them"
# Not applied, but the action still gives the same result.
_HARMLESS = {
    "trackedProperties": "tracked properties are left out",
    "runtimeConfiguration.secureData.properties": _HIDDEN,
    "runtimeConfiguration.contentTransfer.transferMode": "large content was sent in parts, here it is sent whole",
    "operationOptions Asynchronous": "the caller got a 202 answer at once and asked again later, here it waits for the answer",
    "operationOptions SuppressWorkflowHeaders": None,  # we never send those headers
}
_NESTED = {"runtimeConfiguration", "concurrency", "staticResult", "secureData", "paginationPolicy", "contentTransfer", "limit"}
_USED_TRIGGER = {"type", "kind", "inputs", "splitOn", "conditions", "metadata", "description",
                 "operationOptions IncludeAuthorizationHeadersInOutputs", "operationOptions SuppressWorkflowHeadersOnResponse"}
_OVERLAP = "the original limited how many runs could be active or waiting. Here runs can overlap without a limit"
_LISTED_TRIGGER = {  # setting -> (is it to do, why)
    "runtimeConfiguration.concurrency.runs": (True, _OVERLAP), "operationOptions SingleInstance": (True, _OVERLAP),
    "runtimeConfiguration.concurrency.maximumWaitingRuns": (True, _OVERLAP),
    "runtimeConfiguration.secureData.properties": (False, _HIDDEN),
}
_USED_RECURRENCE = {"frequency", "interval", "startTime", "endTime", "timeZone", "schedule", "count"}
_RESPONDING = "Response"


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, child in value.items():
            if "@" in key:
                yield key
            yield from _strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _strings(child)


def _schema_words(schema) -> set[str]:
    if not isinstance(schema, dict):
        return set()
    words = set(schema) | _schema_words(schema.get("items"))
    if isinstance(schema.get("items"), list):
        words.add("items as a list")
    properties = schema.get("properties")
    for child in properties.values() if isinstance(properties, dict) else ():
        words |= _schema_words(child)
    return words


def _checked_schema(schema):
    """Only what checkSchema in engine.js reads. The rest can hold example values."""
    if not isinstance(schema, dict):
        return schema
    kept = {k: v for k, v in schema.items() if k in _CHECKED_WORDS}
    if isinstance(kept.get("properties"), dict):
        kept["properties"] = {name: _checked_schema(child) for name, child in kept["properties"].items()}
    if "items" in kept:
        kept["items"] = _checked_schema(kept["items"])
    return kept


def _too_large(value) -> bool:
    if isinstance(value, dict):
        return any(map(_too_large, value.values()))
    if isinstance(value, list):
        return any(map(_too_large, value))
    return type(value) is int and abs(value) > MAX_EXACT


def _options(settings: dict, prefix: str = "") -> list[str]:
    """The settings by name: "limit.timeout", "operationOptions Sequential" and so on."""
    found = []
    for key, value in settings.items():
        if key in _NESTED and isinstance(value, dict):
            if key != "staticResult" or value.get("staticResultOptions") != "Disabled":
                found += _options(value, f"{prefix}{key}.")
        elif key == "operationOptions" and isinstance(value, str):
            found += [f"{key} {option.strip()}" for option in value.split(",") if option.strip()]
        else:
            found.append(prefix + key)
    return found


def _js(value) -> str:
    text = json.dumps(value, indent=2)
    # A plain "__proto__" key in JavaScript source would set the prototype instead of a property.
    return re.sub(r'(?m)^(\s*)"__proto__":', r'\1["__proto__"]:', text)


def _problem(flow: Flow) -> str | None:
    """Why the flow cannot be wired at all, if so. Power Automate itself refuses to save these."""
    if flow.problem:
        return flow.problem
    siblings = defaultdict(dict)
    names = set()
    for step in flow.steps:
        if step.name in names:
            return "two actions have the same name"
        names.add(step.name)
        siblings[step.path][step.name] = step
    for group in siblings.values():
        for step in group.values():
            if not isinstance(step.run_after, dict) or not set(step.run_after) <= set(group):
                return "an action runs after one that is not beside it"
            if not all(isinstance(v, list) and all(isinstance(s, str) for s in v) for v in step.run_after.values()):
                return "a run-after setting is not a list of statuses"
        try:
            TopologicalSorter({s.name: s.run_after for s in group.values()}).prepare()
        except CycleError:
            return "actions run after each other in a circle"
    return None


def _placeholder_reason(step: Step, connect: str) -> str | None:
    """Why this action cannot be converted, or None if it can."""
    group = kind(step)
    if group == "connector":
        return f"connector {step.connector} needs its own login. {connect}{_left_out(step)}"
    if group == "child flow":
        return "calls another flow. Convert that flow too, then call it here" + _left_out(step)
    if group == "unknown":
        return f"action type {step.type} is not supported"
    inputs = step.inputs if isinstance(step.inputs, dict) else {}
    if step.type == "Http" and inputs.get("authentication"):
        auth = inputs["authentication"]
        type_ = auth.get("type") if isinstance(auth, dict) else None
        if type_ not in _HTTP_AUTH or (type_ == "ActiveDirectoryOAuth" and "secret" not in auth):
            return "this kind of Http sign-in is not supported"
    if any(option.startswith("runtimeConfiguration.staticResult.") for option in _options(step.settings)):
        return "gives a fixed test result (static result) instead of doing its work. Turn that off in the original, " \
               "or decide what it must do here"
    used = _USED_SETTINGS.get(step.type, set()) | _HARMLESS.keys()
    unknown = [o for o in _options(step.settings) if o not in used and not o.startswith("limit.")]
    if step.type in _USED_INPUTS:
        unknown += [f"inputs.{key}" for key in inputs if key not in _USED_INPUTS[step.type]]
    if unknown:
        return f"has settings that are not supported: {', '.join(unknown)}"
    if step.type == "Http" and isinstance(retry := inputs.get("retryPolicy"), dict):
        type_ = str(retry.get("type", "default"))
        if "@" not in type_ and type_.lower() not in _RETRY_TYPES:
            return "its retry policy is not supported"
    if _too_large([step.inputs, step.settings]):
        return "holds a whole number above 9007199254740991, which JavaScript would round. Write it as text"
    return None


def _left_out(step: Step) -> str:
    """The settings that a hand-written replacement of this action has to take over."""
    retry = ["retryPolicy"] if isinstance(step.inputs, dict) and "retryPolicy" in step.inputs else []
    found = retry + _options(step.settings)
    return f". These settings are not applied: {', '.join(found)}" if found else ""


def _checks(step: Step, wait_note: str) -> list[str]:
    """What runs, but may differ from Power Automate."""
    notes = []
    settings = step.settings
    if step.type == "Foreach":
        found = settings.get("runtimeConfiguration")
        for key in ("concurrency", "repetitions"):
            found = found.get(key) if isinstance(found, dict) else None
        notes.append(_LOOP_NOTE[found not in (None, 1)])
    if step.type == "Http":
        notes.append("calls a real address when the flow runs"
                     + ("" if "operationOptions DisableAsyncPattern" in _options(settings) else
                        ". A 202 answer is not followed up, Power Automate would keep asking until the work is done"))
    if step.type == "Wait":
        notes.append(wait_note)
    if step.type == "ParseJson" and isinstance(step.inputs, dict):
        extra = sorted(_schema_words(step.inputs.get("schema")) - _SCHEMA_WORDS)
        if extra:
            notes.append(f"these schema rules are not checked: {', '.join(extra)}")
    if settings.get("limit") and step.type != "Http":
        notes.append("its limit setting is not applied")
    notes += [note for option, note in _HARMLESS.items() if note and option in _options(settings)]
    return notes


@cache
def _zones() -> dict[str, str]:
    """Windows zone names, from the table runtime/datetime.js already has."""
    done = subprocess.run([shutil.which("node") or "node", "-p",
                           "JSON.stringify(require(process.argv[1]).ZONES)", str(RUNTIME / "datetime.js")],
                          capture_output=True, timeout=60)
    if done.returncode:
        raise ScanError("Node.js 22 is needed to read the time zones")
    return json.loads(done.stdout)


def _inject_schedule(recurrence: dict) -> tuple[str, str, list[tuple[bool, str]]]:
    """(repeat in seconds, crontab) for an Inject node, and (is it to do, what differs)."""
    name = recurrence.get("timeZone")
    zone = (_zones().get(name) if isinstance(name, str) else None) if name else "Etc/UTC"
    notes, local = [], None
    try:
        if recurrence.get("startTime") and zone:
            start = datetime.fromisoformat(str(recurrence["startTime"]))
            local = start.astimezone(ZoneInfo(zone)) if start.tzinfo else start  # without an offset it is in that zone
    except ValueError:
        zone = None
    schedule = recurrence.get("schedule") or {}
    repeat = cron = ""
    if zone and isinstance(schedule, dict):
        repeat, cron = _seconds_or_cron({**recurrence, "startTime": local.strftime("%Y-%m-%dT%H:%M") if local else ""})
    if not (repeat or cron):
        notes.append((True, "its schedule does not fit an Inject node, set it by hand"))
    elif cron:
        notes.append((True, f"the schedule {cron} uses the time zone of the computer that runs Node-RED. "
                            f"The original used {name or 'UTC'}"))
        if not local and "minutes" not in schedule:
            notes.append((False, "approximated: the flow gives no minute, so it runs on the hour. Power Automate "
                                 "takes the minute from when the flow was saved"))
    else:
        notes.append((False, "approximated: the interval counts from when Node-RED starts, not from the original start time"))
    if recurrence.get("startTime"):
        notes.append((False, "it had a start time. Here it runs from when it is deployed, also before that time"))
    if recurrence.get("endTime"):
        notes.append((True, "it stopped at an end time. An Inject node goes on, so turn it off by hand"))
    if "count" in recurrence:
        notes.append((True, "it stopped after a number of runs. An Inject node goes on, so turn it off by hand"))
    return repeat, cron, notes + _recurrence_rest(recurrence)


def _recurrence_rest(recurrence: dict) -> list[tuple[bool, str]]:
    rest = [key for key in recurrence if key not in _USED_RECURRENCE]
    return [(True, f"has recurrence settings that are not applied: {', '.join(rest)}")] if rest else []


def _seconds_or_cron(recurrence: dict) -> tuple[str, str]:
    """(repeat in seconds, crontab) for an Inject node. ("", "") if it cannot be expressed."""
    unit, every = str(recurrence.get("frequency", "")).lower(), recurrence.get("interval", 1)
    schedule = recurrence.get("schedule") or {}
    seconds = {"second": 1, "minute": 60, "hour": 3600, "day": 86400, "week": 604800}.get(unit)
    start = re.match(r"\d{4}-\d\d-(\d\d)T(\d\d):(\d\d)", str(recurrence.get("startTime", "")))
    day, hour, minute = (int(g) for g in start.groups()) if start else (None, None, None)
    if not isinstance(every, int) or every < 1 or schedule.keys() - {"hours", "minutes", "weekDays"}:
        return "", ""
    if unit in ("second", "minute", "hour") and not schedule:
        return (str(every * seconds), "") if every * seconds < 2147483 else ("", "")
    hours = schedule.get("hours", [hour] if hour is not None else None)
    minutes = schedule.get("minutes", [minute if minute is not None else 0])
    if every != 1 or unit not in ("day", "week", "month") or hours is None:
        return "", ""
    days, week_days = "*", "*"
    names = ["sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday"]
    try:
        if schedule.get("weekDays"):
            week_days = ",".join(str(names.index(d.lower())) for d in schedule["weekDays"])
        elif unit == "week":  # the weekday it started on
            if not start:
                return "", ""
            week_days = str(datetime.strptime(start[0][:10], "%Y-%m-%d").isoweekday() % 7)
        if unit == "month":
            if day is None or day > 28:
                return "", ""
            days = str(day)
        times = [",".join(str(int(n)) for n in part) for part in (minutes, hours)]
    except (ValueError, TypeError, AttributeError):
        return "", ""
    return "", f"{times[0]} {times[1]} {days} * {week_days}"


def _width(label: str) -> int:
    """Roughly how wide the editor draws a node, plus room for the wires."""
    return max(120, 9 * len(label) + 60) + 60


class _Tab:
    CONNECT = "Write the call, or wire in another node"
    WAIT_NOTE = "a run that is waiting is lost when Node-RED restarts"

    def __init__(self, flow: Flow, slug: str, work: Worklist, defaults: Iterable[str]):
        self.flow, self.slug, self.work = flow, slug, work
        self.tab = self._id("tab")
        self.nodes = []
        self.specs = {}  # id -> (engine call, its argument, wires), which to_airflow runs without Node-RED
        self.blocked = {}  # action name -> why this target cannot run it
        self.unready = {}  # action name -> why it needs a person, found while cleaning
        self.defaults = defaults
        self.children = defaultdict(list)  # path -> steps directly there
        for step in flow.steps:
            self.children[step.path].append(step)

    def _id(self, *parts: str) -> str:
        return hashlib.sha256("\0".join((self.flow.file, *parts)).encode()).hexdigest()[:16]

    def _node(self, id_: str, type_: str, name: str, x: int, y: int, wires: list, **keys) -> int:
        """Place a node with its left edge at x. Returns where the next column can start."""
        width = _width(name)
        node = {"id": id_, "type": type_, "z": self.tab, "name": name, **keys, "x": x + (width - 60) // 2, "y": y, "wires": wires}
        self.nodes.append(node)
        return x + width

    def _function(self, id_: str, name: str, call: str, spec: dict, x: int, y: int, wires: list, *,
                  handler: bool = False, info: str = "", labels: list | None = None) -> int:
        self.specs[id_] = (call, spec, wires)
        code = [f"const action = {_js(spec)};"]
        if handler:
            code += ["// To finish this action, replace null with a function that does the work and returns the outputs:",
                     "//   async (inputs) => ({ body: { value: [] } })",
                     "// Throw an error to make the action fail. The branches that run after a failure then run.",
                     "const handler = null;"]
        code.append(f"return global.get('flowescape').{call}(node, msg, action{', handler' if handler else ''}"
                    f"{', (name) => env.get(name)' if call == 'start' else ''});")
        extra = {"icon": "font-awesome/fa-exclamation-triangle"} if spec.get("todo") else {}
        return self._node(id_, "function", ("TODO " if spec.get("todo") else "") + name, x, y, wires,
                          func="\n".join(code), outputs=len(wires), timeout=0, noerr=0, initialize="", finalize="",
                          libs=[], info=info, outputLabels=labels or [], **extra)

    # ---- Actions ----

    def _branches(self, step: Step) -> list[Level]:
        """Every branch, also the empty ones: those have no steps to show that they exist."""
        fixed = {
            "If": [Level(step.name, "yes"), Level(step.name, "no")],
            "Switch": [*(Level(step.name, "case", case) for case in step.settings.get("cases", {})),
                       Level(step.name, "default")],
            "Foreach": [Level(step.name, "foreach")], "Scope": [Level(step.name, "scope")],
        }.get(step.type, [])
        inside = [path[-1] for path in self.children if path[:-1] == step.path and path and path[-1].container == step.name]
        return list(dict.fromkeys(fixed + inside))

    def _entry(self, path: tuple, otherwise: str) -> list[str]:
        """Ids of the first actions at a path, or the closing node if there are none."""
        return [self._id("action", s.name) for s in self.children[path] if not s.run_after] or [otherwise]

    def _last(self, path: tuple) -> list[str]:
        waited_for = {name for s in self.children[path] for name in s.run_after}
        return [s.name for s in self.children[path] if s.name not in waited_for]

    def block(self, path: tuple, x: int, y: int, closing: str) -> tuple[int, int]:
        """Place the actions at a path. Returns the right and bottom edge."""
        steps = {s.name: s for s in self.children[path]}
        depth = {}
        for name in TopologicalSorter({n: s.run_after for n, s in steps.items()}).static_order():
            depth[name] = max((depth[p] + 1 for p in steps[name].run_after), default=0)
        bottom = y
        for level in range(max(depth.values(), default=-1) + 1):
            right, row = x, y
            for step in (s for s in steps.values() if depth[s.name] == level):
                followers = [self._id("action", s.name) for s in steps.values() if step.name in s.run_after]
                edge, row = self.action(step, x, row, followers or [closing])
                right = max(right, edge)
            x, bottom = right, max(bottom, row)
        return x, max(bottom, y + ROW)

    def action(self, step: Step, x: int, y: int, following: list[str]) -> tuple[int, int]:
        reason = _placeholder_reason(step, self.CONNECT)
        unsupported = sorted({f for t in self._evaluated(step) for f in self.scan[t].get("unsupported", ())})
        broken = any(self.scan[t].get("broken") for t in self._evaluated(step))
        if not reason and unsupported:
            reason = f"uses expression functions that are not supported: {', '.join(unsupported)}"
        elif not reason and broken:
            reason = "has an expression that cannot be read"
        elif unsupported:
            reason += f". Its inputs also use unsupported functions: {', '.join(unsupported)}"
        reason = self.blocked.get(step.name) or reason or self.unready.get(step.name)
        if reason:
            self.work.add(step.name, True, reason)
        for note in _checks(step, self.WAIT_NOTE) if kind(step) == "builtin" else ():
            self.work.add(step.name, False, note)
        if any(self.scan[t].get("div") for t in self._evaluated(step)):
            self.work.add(step.name, False, "divides a value from a variable, action or JSON. If that is a whole "
                                            "float such as 5.0, the result loses its decimals. Wrap it in float()")
        if any(self.scan[t].get("workflow") for t in self._evaluated(step)):
            self.work.add(step.name, False, "uses workflow(), which here has only name, run and the flow's display name")
        if kind(step) == "builtin" and any("headers" in t.lower() for t in self._evaluated(step)):
            self.work.add(step.name, False, "reads headers. Upper and lower case in their names must match exactly")
        if any(f"result({_quote(loop)})" in t.replace(" ", "") for t in self._evaluated(step) for loop in self.loops):
            self.work.add(step.name, False, "reads result() of a loop. It gives one entry for each action, with its rounds in "
                                            "outputs, as in Microsoft's example. Check the paths used on it")

        inside = step.path[-1] if step.path else None
        spec = {"name": step.name, "type": step.type,
                "in": {"container": inside.container, "branch": _branch(inside)} if inside else None,
                "runAfter": step.run_after}
        if reason:
            spec["todo"] = reason
        inputs, settings = self.clean[step.name]
        spec |= {k: v for k, v in settings.items() if k not in spec and k != "branches"}
        if inputs is not None:
            spec["inputs"] = inputs
        id_ = self._id("action", step.name)
        info = reason or ""
        branches = self._branches(step)
        if not branches and step.type not in ("If", "Switch", "Foreach", "Scope"):
            edge = self._function(id_, step.name, "run", spec, x, y, [following], handler=bool(reason), info=info)
            return edge, y + ROW

        spec["branches"] = [_branch(level) for level in branches]
        closing = self._id("end", step.name)
        paths = [step.path + (level,) for level in branches]
        inner = self._function(id_, f"{step.type}: {step.name}", "run", spec, x, y,
                                       [self._entry(path, closing) for path in paths], info=info, labels=spec["branches"])
        right, bottom = inner, y
        for path in paths:
            edge, bottom = self.block(path, inner, bottom, closing)
            right = max(right, edge)
        last = [name for path in paths for name in self._last(path)]
        if any(not self.children[path] for path in paths):
            last.append(step.name)  # an empty branch reports here directly
        end = {"container": step.name, "waitFor": last}
        wires, labels = [following], ["done"]
        if step.type == "Foreach" and self.children[paths[0]]:
            end["loops"] = True
            wires.append(self._entry(paths[0], closing))
            labels.append("next item")
        edge = self._function(closing, f"end of {step.name}", "close", end, right, y, wires, labels=labels)
        return edge, bottom

    def _evaluated(self, step: Step) -> list[str]:
        """The texts Power Automate evaluates in this action. A schema is not one of them."""
        inputs = step.inputs
        if isinstance(inputs, dict) and step.type in ("ParseJson", _RESPONDING):
            inputs = {k: v for k, v in inputs.items() if k != "schema"}
        return list(_strings([inputs, step.settings]))

    # ---- Trigger ----

    def trigger(self, name: str, trigger: dict, y: int) -> int:
        type_, kind_ = str(trigger.get("type")), str(trigger.get("kind") or "")
        inputs = trigger.get("inputs") if isinstance(trigger.get("inputs"), dict) else {}
        # Kind "ApiConnection" is a button on a selected item: the connector supplies the data.
        by_request = type_ == "Request" and kind_ != "ApiConnection"
        start, texts = self._id("start", name), [t for k in ("splitOn", "conditions") for t in _strings(trigger.get(k))]
        source = {"wires": [[start]], "x": 40, "y": y}
        reason = None
        if type_ == "Recurrence":
            recurrence = trigger.get("recurrence") if isinstance(trigger.get("recurrence"), dict) else {}
            repeat, cron, notes = _inject_schedule(recurrence)
            self._inject(name, source, repeat, cron)
            for todo, note in notes:
                self.work.add(FLOW, todo, f"trigger {name}: {note}")
        elif by_request and kind_ == "Button":
            self._inject(name, source)
            asked = ", ".join((inputs.get("schema") or {}).get("properties") or {})
            if asked:
                self.work.add(FLOW, True, f"trigger {name}: type the inputs into the Inject node as JSON. It asks for: {asked}")
        elif by_request:
            method = str(inputs.get("method") or "POST").lower()
            method = method if method in ("get", "post", "put", "delete", "patch") else "post"
            # Not /flow/, which is Node-RED's own admin API.
            self._node(self._id("source", name), "http in", name, url=f"/start/{self.slug}", method=method,
                       upload=False, swaggerDoc="", **source)
            self.work.add(FLOW, True, f"trigger {name}: anyone who can reach /start/{self.slug} can start this flow. Power Automate "
                                      "protected it. Turn on httpNodeAuth in settings.js before opening it to a network")
            if kind_ != "Http":
                self.work.add(FLOW, True, f"trigger {name}: was started by {kind_ or 'a request'}. Make that caller use the new address")
        else:
            self._inject(name, source)
            reason = f"trigger {name} of type {type_}{' ' + kind_ if kind_ else ''} is not converted. Wire in a node that starts the flow " \
                     "with msg.payload as the trigger body, then delete the todo line"
            self.work.add(FLOW, True, reason)
        reason = self.trigger_settings(name, trigger) or reason
        unsupported = sorted({f for t in texts for f in self.scan[t].get("unsupported", ())})
        if unsupported or any(self.scan[t].get("broken") for t in texts):
            reason = f"trigger {name} has an expression that is not supported: {', '.join(unsupported) or 'unreadable'}"
            self.work.add(FLOW, True, reason)

        return self._function(start, "Start", "start", self.start_spec(name, type_, reason), 40 + _width(name), y,
                              [self._entry((), self._id("finish"))], info=reason or "")

    def trigger_settings(self, name: str, trigger: dict) -> str | None:
        """List the settings that are not applied. Returns why the flow must not start, if one could change its results."""
        used, converted = set(_USED_TRIGGER), trigger.get("type") in ("Request", "Recurrence") and trigger.get("kind") != "ApiConnection"
        if trigger.get("type") == "Recurrence":
            used.add("recurrence")
        unknown = []
        for option in _options({k: v for k, v in trigger.items() if v not in (None, {}, [])}):
            if option in _LISTED_TRIGGER:
                todo, why = _LISTED_TRIGGER[option]
                self.work.add(FLOW, todo, f"trigger {name}: {why}")
            elif option not in used:
                unknown.append(option)
        inputs = trigger.get("inputs") if isinstance(trigger.get("inputs"), dict) else {}
        if converted:
            unknown += [f"inputs.{key}" for key in inputs if key not in ("schema", "method", "triggerAuthenticationType")]
        reason = f"trigger {name} has settings that are not supported: {', '.join(unknown)}" if unknown else None
        if converted and _too_large(trigger.get("conditions")):
            reason = f"trigger {name} compares with a whole number above {MAX_EXACT}, which JavaScript would round"
        if reason:
            self.work.add(FLOW, True, reason + (". Decide what they must do here, then delete the todo line" if converted else ""))
        return reason if converted else None

    def start_spec(self, name: str, type_: str, reason: str | None) -> dict:
        """What engine.start needs to begin a run."""
        cleaned = self.clean_triggers[name]
        return {"name": name, "type": type_, **({"todo": reason} if reason else {}),
                "workflow": {"name": self.slug, "type": "Microsoft.Logic/workflows",
                             "tags": {"flowDisplayName": self.flow.name}},
                "hasResponse": any(s.type == _RESPONDING for s in self.flow.steps),
                "actions": [s.name for s in self.flow.steps],
                "settings": {self.redactor.shown(p): {"setting": s.key, "type": s.type, "emptyAllowed": s.empty_allowed}
                             for p, s in self.redactor.settings.items()},
                **{k: v for k, v in cleaned.items() if k in ("splitOn", "conditions")},
                **({"inputs": cleaned["inputs"]} if reason and "inputs" in cleaned else {})}

    def _inject(self, name: str, source: dict, repeat: str = "", cron: str = "") -> None:
        self._node(self._id("source", name), "inject", name, props=[{"p": "payload"}], repeat=repeat, crontab=cron,
                   once=False, onceDelay=0.1, topic="", payload="{}", payloadType="json", **source)

    # ---- The whole tab ----

    def prepare(self) -> dict[str, dict]:
        """Read the expressions, redact everything and list the settings. Returns the triggers."""
        flow = self.flow
        triggers = {n: t if isinstance(t, dict) else {} for n, t in flow.triggers.items()} or {"(no trigger)": {}}
        texts = [t for s in flow.steps for t in self._evaluated(s)]
        texts += [t for trigger in triggers.values() for t in _strings([trigger.get("splitOn"), trigger.get("conditions")])]
        self.scan = scan(texts)
        self.loops = [s.name for s in flow.steps if s.type == "Foreach"]
        # Everything that is written passes through the redactor here, before the settings are listed.
        # Twice, so that a secret is also hidden in places before the one that gives it away.
        found = ()
        for _ in range(2):
            self.redactor = Redactor(flow, self.defaults, found)
            self.clean = {s.name: self._cleaned(s) for s in flow.steps}
            self.clean_triggers = {n: self.redactor.clean({k: v for k, v in t.items() if k in ("splitOn", "conditions", "inputs")},
                                                          f"trigger {n}") for n, t in triggers.items()}
            found = self.redactor.repeated()
        for name, setting in self.redactor.settings.items():
            if setting.origin:
                what = f"the original text {setting.origin}. Replaced in {'; '.join(setting.places)}"
            else:
                what = f"replaces parameter {self.redactor.shown(name)}"
            self.work.add(FLOW, True, f"fill in setting {setting.key}: {what}"
                          + (". The original could be empty" if setting.empty_allowed else ""))
        if self.redactor.in_names():
            self.work.add(FLOW, False, "the name of the flow, a file, an action, a trigger or a case holds a parameter default. "
                                       "Names are written as they are, so check this before you share the output")
        return triggers

    def build(self) -> list[dict]:
        flow = self.flow
        triggers = self.prepare()
        left = max(self.trigger(name, trigger, ROW + number * ROW) for number, (name, trigger) in enumerate(triggers.items()))
        finish = self._id("finish")
        right, _ = self.block((), left, ROW, finish)
        edge = self._function(finish, "End of flow", "finish", {"waitFor": self._last(()) or [""]}, right, ROW, [[self._id("debug")]])
        self._node(self._id("debug"), "debug", "Run result", edge, ROW, [], active=True, tosidebar=True,
                   console=False, tostatus=False, complete="payload", targetType="msg")
        env = [{"name": s.key, "value": "", "type": "cred" if s.secret else "str"} for s in self.redactor.settings.values()]
        return [{"id": self.tab, "type": "tab", "label": flow.name, "disabled": False, "info": "", "env": env}, *self.nodes]

    def _cleaned(self, step: Step) -> tuple:
        inputs = step.inputs
        if step.type == _RESPONDING and isinstance(inputs, dict):
            inputs = {k: v for k, v in inputs.items() if k != "schema"}  # only describes the reply
        schema = None
        if step.type == "ParseJson" and isinstance(inputs, dict) and "schema" in inputs:
            schema = _checked_schema(inputs["schema"])
            inputs = {k: v for k, v in inputs.items() if k != "schema"}
            # A schema is not evaluated, so a setting cannot stand in it. Tried on a copy, to leave no unused setting.
            if deepcopy(self.redactor).clean(schema, step.name, by_name=False) != schema:
                self.unready[step.name] = "its schema holds a parameter value or what looks like a secret, so it is left out. " \
                                          "Check the content by hand"
                schema = None
        hide = self.redactor.is_sensitive(step.name) and (step.type == "Compose" or isinstance(inputs, str))
        cleaned = self.redactor.clean(inputs, step.name, hide)
        settings = self.redactor.clean({k: v for k, v in step.settings.items() if k != "cases"}, step.name)
        if "cases" in step.settings:  # their names must stay as they are in the branches
            settings["cases"] = {case: self.redactor.clean(value, f"{step.name} > {case}") for case, value in step.settings["cases"].items()}
        return ({**cleaned, "schema": schema} if schema is not None else cleaned), settings


def _quote(text: str) -> str:
    return "'" + text.replace("'", "''").replace(" ", "") + "'"


def _branch(level: Level) -> str:
    return f"case {level.case}" if level.branch == "case" else level.branch


def slugs(flows: list[Flow]) -> list[str]:
    """A file-safe name for each flow, from flow.file because names can repeat."""
    used, result = set(), []
    for flow in flows:
        base = slug = re.sub(r"[^A-Za-z0-9]+", "-", flow.file.removesuffix(".json")).strip("-")[:120] or "flow"
        number = 1
        while slug.lower() in used:
            number += 1
            slug = f"{base}-{number}"
        used.add(slug.lower())
        result.append(slug)
    return result


def convert(flow: Flow, slug: str, defaults: Iterable[str] = ()) -> tuple[list[dict] | None, Worklist]:
    """The Node-RED nodes for a flow, None if it is too damaged to wire, and its worklist.

    defaults are the parameter defaults of the other flows: one flow's setting can be plain text in another.
    """
    work = Worklist(flow.name, flow.file, len(flow.steps))
    problem = _problem(flow)
    if problem:
        return None, failed(flow, problem)
    nodes = _Tab(flow, slug, work, defaults).build()
    work.output = f"{slug}.json"
    return nodes, work


def failed(flow: Flow, problem: str) -> Worklist:
    work = Worklist(flow.name, flow.file, len(flow.steps), failed=True)
    for name in [step.name for step in flow.steps] or [FLOW]:
        work.add(name, True, f"flow not converted: {problem}")
    return work


def set_aside(path: Path) -> None:
    """Rename a file to .bak, .bak2 and so on: it may hold somebody's edits, so nothing is overwritten."""
    number, data = 1, path.read_bytes()
    while (kept := path.with_name(f"{path.name}.bak{number if number > 1 else ''}")).exists():
        if kept.read_bytes() == data:
            break  # the same content is kept already
        number += 1
    path.replace(kept)


def write_file(path: Path, text: str) -> None:
    if path.exists() and path.read_text(encoding="utf-8") != text:
        set_aside(path)
    path.write_text(text, encoding="utf-8")


def convert_all(flows: list[Flow], folder: Path, convert_one: Callable, as_text: Callable = str) -> list[Worklist]:
    """Convert and write each flow. One that goes wrong is listed, and the others go on."""
    folder.mkdir(parents=True, exist_ok=True)
    worklists = []
    defaults = [text for flow in flows for text in default_texts(flow)]
    for flow, slug in zip(flows, slugs(flows)):
        try:
            made, work = convert_one(flow, slug, defaults)
        except ScanError:
            raise
        except Exception as error:  # the message could quote the flow
            made, work = None, failed(flow, f"it has a shape that is not understood ({type(error).__name__})")
        worklists.append(work)
        if made:
            write_file(folder / work.output, as_text(made))
    return worklists


def write(flows: list[Flow], folder: Path) -> list[Worklist]:
    return convert_all(flows, folder, convert, lambda nodes: json.dumps(nodes, indent=2) + "\n")
