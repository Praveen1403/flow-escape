"""Write a scheduled flow as an Airflow DAG.

The actions are built exactly as for Node-RED and run by the same runtime/engine.js, so run-after, scopes,
conditions and loops behave the same. See airflow_runtime.py for how the tasks share a run.
"""

import json
import re
import shutil
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from graphlib import TopologicalSorter
from pathlib import Path
from zoneinfo import ZoneInfo

from flowescape.steps import Flow, Step
from flowescape.to_nodered import _Tab, _problem, _recurrence_rest, _seconds_or_cron, _strings, _zones, convert_all, failed
from flowescape.worklist import FLOW, RUNTIME, Worklist

NOT_SCHEDULED = "no DAG: the flow does not start on a schedule"
_RUNTIME_FILES = ("step.js", "engine.js", "expressions.js", "datetime.js")
_PACKAGE = "flowescape_runtime"
_DEFAULT_START = "2026-01-01T00:00:00"
_VARIABLE = re.compile(r"variables\(\s*(?:'((?:[^']|'')*)'\s*\))?", re.I)
_WRITES = {"SetVariable", "IncrementVariable", "AppendToArrayVariable", "AppendToStringVariable"}
_TEMPLATE = '''"""Airflow DAG made by Flow Escape. See worklist.md for what still needs a person."""

import sys
from pathlib import Path

sys.path.append(str(Path(__file__).parent))  # for flowescape_runtime, last so nothing else is hidden
from flowescape_runtime import build  # noqa: E402

# To finish a connector action, replace its None with a function that takes the action's inputs and
# returns its outputs, for example: lambda inputs: {{"body": {{"value": []}}}}
# Raise an error to make the action fail. The branches that run after a failure then run.
# Converting again keeps your edited file as <name>.py.bak.
HANDLERS = {{{handlers}}}

# The flow itself, as data
FLOW = {flow}

dag = build(FLOW, HANDLERS)
'''


def schedule(recurrence: dict, zones: dict[str, str]) -> tuple[dict | None, str, str | None, list[str]]:
    """(timetable, start, end, what differs). The timetable is None if nothing safe expresses the schedule,
    so that a DAG never runs more often than the flow did."""
    def no(reason):
        return None, _DEFAULT_START + "+00:00", None, [reason]

    name = recurrence.get("timeZone")
    zone = zones.get(name) if isinstance(name, str) else None
    if name and not zone:
        return no("its time zone is not known")
    zone = zone or "Etc/UTC"
    times = {}
    for key in ("startTime", "endTime"):
        if recurrence.get(key):
            try:
                value = datetime.fromisoformat(str(recurrence[key]))
                times[key] = value if value.tzinfo else value.replace(tzinfo=ZoneInfo(zone))
            except ValueError:
                return no(f"its {key} cannot be read")
    start = times.get("startTime")
    begin = (start or datetime.fromisoformat(_DEFAULT_START).replace(tzinfo=ZoneInfo(zone))).isoformat()
    end = times["endTime"].isoformat() if "endTime" in times else None
    if end and times["endTime"] <= datetime.fromisoformat(begin):
        return no("it ends before it starts")
    unit, every = str(recurrence.get("frequency", "")).lower(), recurrence.get("interval", 1)
    times_of_day = recurrence.get("schedule") or {}
    if type(every) is not int or not 0 < every <= 10000 or not isinstance(times_of_day, dict) or "count" in recurrence:
        return no("this kind of recurrence is not supported")

    def cron(text, where, *notes):
        return {"cron": text, "zone": where}, begin, end, list(notes)

    def delta(seconds):
        return ({"seconds": seconds}, begin, end,
                ["approximated: Airflow counts the interval from when the DAG is turned on, not from the original "
                 "start time, and a clock change moves the time of day"])

    if unit in ("minute", "hour") and not times_of_day:
        # An interval is elapsed time, so it is counted in UTC
        first = (start or datetime(2026, 1, 1, tzinfo=timezone.utc)).astimezone(timezone.utc)
        notes = [] if start else ["approximated: the flow has no start time, so it counts from the full hour"]
        if unit == "minute" and 60 % every == 0:
            minutes = ",".join(map(str, range(first.minute % every, 60, every)))
            return cron(f"{minutes} * * * *", "Etc/UTC", *notes)
        if unit == "hour" and 24 % every == 0:
            hours = ",".join(map(str, range(first.hour % every, 24, every)))
            return cron(f"{first.minute} {hours} * * *", "Etc/UTC", *notes)
        return delta(every * (60 if unit == "minute" else 3600))
    if unit == "second" and not times_of_day:
        return delta(every)
    if unit not in ("day", "week", "month") or times_of_day.keys() - {"hours", "minutes", "weekDays"}:
        return no("this kind of recurrence is not supported")

    for key, limit in (("hours", 24), ("minutes", 60)):
        values = times_of_day.get(key, [0])
        if not (isinstance(values, list) and values and all(str(v).isdecimal() and int(v) < limit for v in values)):
            return no(f"its {key} cannot be read")
    local = start.astimezone(ZoneInfo(zone)) if start else None
    wanted = {**recurrence, "startTime": local.strftime("%Y-%m-%dT%H:%M") if local else ""}
    _, text = _seconds_or_cron(wanted)
    if text:
        notes = []
        if not local and "minutes" not in times_of_day:
            notes.append("approximated: the flow gives no minute, so it runs on the hour. Power Automate "
                         "takes the minute from when the flow was saved")
        return cron(text, zone, *notes)
    if unit in ("day", "week") and not times_of_day:
        return delta(int(timedelta(days=every * (7 if unit == "week" else 1)).total_seconds()))
    return no("Airflow cannot express this recurrence without running at other times")


def _variable_use(steps: list[Step]) -> tuple[set, set]:
    """(read, written) variable names; "*" stands for any."""
    reads, writes = set(), set()
    for step in steps:
        inputs = step.inputs if isinstance(step.inputs, dict) else {}
        if step.type == "InitializeVariable":
            declared = inputs.get("variables")
            names = [v.get("name") if isinstance(v, dict) else None for v in declared] if isinstance(declared, list) else [None]
        else:
            names = [inputs.get("name")] if step.type in _WRITES else []
        writes |= {n if isinstance(n, str) and "@" not in n else "*" for n in names}
        for text in _strings([step.inputs, step.settings]):
            reads |= {found.replace("''", "'") if found else "*" for found in _VARIABLE.findall(text)}
    return reads, writes


def _meet(a: set, b: set) -> bool:
    return bool(a and b and ("*" in a or "*" in b or a & b))


def _order(flow: Flow) -> tuple[list[str], dict, dict]:
    """Top-level names in run order, what each waits for directly, and all that runs before each.

    Branches that run side by side get an extra wait where one changes a variable the other uses,
    so a task always sees the value and no append is lost.
    """
    top = {s.name: s for s in flow.steps if not s.path}
    order = list(TopologicalSorter({n: s.run_after for n, s in top.items()}).static_order())
    use = {name: _variable_use([s for s in flow.steps if (s.path[0].container if s.path else s.name) == name])
           for name in order}
    after, before = {}, {}
    for position, name in enumerate(order):
        after[name] = list(top[name].run_after)
        before[name] = set(after[name]).union(*(before[p] for p in after[name]))
        reads, writes = use[name]
        for earlier in reversed(order[:position]):
            if earlier not in before[name] and (_meet(use[earlier][1], reads | writes) or _meet(writes, use[earlier][0])):
                after[name].append(earlier)
                before[name] |= {earlier} | before[earlier]
    return order, after, before


class _Dag(_Tab):
    CONNECT = "Write the call and put the function in HANDLERS in the DAG file"
    WAIT_NOTE = "the task keeps its worker slot while it waits"

    def _task_ids(self, names: list[str]) -> dict[str, str]:
        used, ids = {"start_of_flow", "end_of_flow"}, {}
        for name in names:
            base = slug = re.sub(r"[^A-Za-z0-9_-]", "_", name)[:200] or "action"
            number = 1
            while slug.lower() in used:
                number += 1
                slug = f"{base}_{number}"
            used.add(slug.lower())
            ids[name] = slug
        return ids

    def dag(self) -> str | None:
        """The DAG file, or None for a flow that does not start on a schedule."""
        triggers = self.prepare()
        name, trigger = next(((n, t) for n, t in triggers.items() if t.get("type") == "Recurrence"), (None, None))
        if name is None:
            return None
        order, after, before = _order(self.flow)
        by_name = {s.name: s for s in self.flow.steps}

        def top_of(step):
            return step.path[0].container if step.path else step.name

        for step in self.flow.steps:
            top = top_of(step)
            if step.type == "Terminate" and any(o != top and o not in before[top] and top not in before[o] for o in order):
                self.blocked[step.name] = ("Terminate runs beside other branches, and Airflow cannot stop those. "
                                           "Make it run after them, then convert again")
        finish = self._id("finish")
        self.block((), 0, 0, finish)
        last = self._last(()) or [""]
        self._function(finish, "End of flow", "finish", {"waitFor": last}, 0, 0, [[]])

        owner = {self._id(part, s.name): top_of(s) for s in self.flow.steps for part in ("action", "end")}
        ids = self._task_ids(order)
        tasks = [{"id": ids[n], "name": n, "label": n[:200], "after": [ids[p] for p in after[n]],
                  "ancestors": [ids[p] for p in order if p in before[n]],
                  "nodes": {key: value for key, value in self.specs.items() if owner.get(key) == n},
                  "deliver": [[self._id("action", n), p] for p in by_name[n].run_after or [""]]}
                 for n in order]
        waited = {p for n in order for p in after[n]}
        tasks.append({"id": "end_of_flow", "name": "", "label": "End of flow",
                      "after": [ids[n] for n in order if n not in waited], "ancestors": [ids[n] for n in order],
                      "nodes": {finish: self.specs[finish]}, "deliver": [[finish, n] for n in last]})

        if trigger.get("conditions"):  # checked once, or a condition on the time could change its answer halfway
            for task in tasks:
                task["ancestors"].insert(0, "start_of_flow")
                task["after"] = task["after"] or ["start_of_flow"]
            tasks.insert(0, {"id": "start_of_flow", "name": "", "label": "Start of flow", "after": [], "ancestors": [],
                             "nodes": {}, "deliver": []})

        recurrence = trigger.get("recurrence") if isinstance(trigger.get("recurrence"), dict) else {}
        timetable, start, end, notes = schedule(recurrence, _zones())
        for note in notes:
            self.work.add(FLOW, timetable is None, f"trigger {name}: {note}"
                          + (". The DAG has no schedule, set it by hand" if timetable is None else ""))
        if timetable:
            self.work.add(FLOW, False, f"trigger {name}: the DAG is created paused. Turning it on runs it once "
                                       "for the latest scheduled time that has passed")
        for todo, note in _recurrence_rest(recurrence):
            self.work.add(FLOW, todo, f"trigger {name}: {note}")
        for other in triggers:
            if other != name:
                self.work.add(FLOW, True, f"trigger {other} is left out: a DAG starts on one schedule only")
        reason = self.trigger_settings(name, trigger)
        if trigger.get("splitOn"):
            reason = f"trigger {name} splits its data into separate runs, which a DAG cannot do"
            self.work.add(FLOW, True, reason)
        unsupported = any(self.scan[t].get("unsupported") or self.scan[t].get("broken")
                          for t in _strings(trigger.get("conditions")))
        if unsupported:
            reason = f"trigger {name} has a condition that is not supported"
            self.work.add(FLOW, True, reason)
        for setting in self.redactor.settings.values():
            self.work.add(FLOW, False, f"setting {setting.key} is the Airflow Variable {self.slug}.{setting.key}. An "
                                       "action output that holds its value is kept in Airflow's database (XCom)")

        handlers = [s.name for s in self.flow.steps
                    if (found := self.specs[self._id("action", s.name)][1]).get("todo")
                    and "branches" not in found and s.name not in self.blocked]
        parallel = any(a not in before[b] and b not in before[a] for i, a in enumerate(order) for b in order[i + 1:])
        if handlers and parallel:
            self.work.add(FLOW, False, "a placeholder stops the steps after it, but branches beside it still run")
        flow = {"dag_id": self.slug, "name": self.flow.name[:200], "schedule": timetable, "start": start, "end": end,
                "trigger": self.start_spec(name, "Recurrence", reason),
                "settings": {s.key: s.secret for s in self.redactor.settings.values()}, "tasks": tasks}
        # repr() makes a Python string literal of anything, so no text from the flow can become code
        lines = "".join(f"\n    {name!r}: None," for name in handlers)
        return _TEMPLATE.format(handlers=lines + "\n" if lines else "", flow=repr(json.dumps(flow)))


def convert(flow: Flow, slug: str, defaults: Iterable[str] = ()) -> tuple[str | None, Worklist]:
    """The DAG file for a flow, None if there is none, and its worklist."""
    work = Worklist(flow.name, flow.file, len(flow.steps))
    scheduled = any(isinstance(t, dict) and t.get("type") == "Recurrence" for t in flow.triggers.values())
    problem = _problem(flow) if scheduled else None
    if problem or flow.problem:
        return None, failed(flow, problem or flow.problem)
    if not scheduled:
        reason = NOT_SCHEDULED + ". Convert it with --to nodered"
        work.add(FLOW, True, reason)
        for step in flow.steps:
            work.add(step.name, True, reason)
        return None, work
    text = _Dag(flow, slug, work, defaults).dag()
    work.output = f"flow_{slug}.py"
    return text, work


def write(flows: list[Flow], folder: Path) -> list[Worklist]:
    package = folder / _PACKAGE
    package.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(Path(__file__).with_name("airflow_runtime.py"), package / "__init__.py")
    for name in _RUNTIME_FILES:
        shutil.copyfile(RUNTIME / name, package / name)
    ignore = folder / ".airflowignore"  # may be the person's own, if --out is their DAG folder
    lines = ignore.read_text(encoding="utf-8").splitlines() if ignore.exists() else []
    if _PACKAGE not in lines:
        ignore.write_text("\n".join([*lines, _PACKAGE]) + "\n", encoding="utf-8")
    return convert_all(flows, folder, convert)
