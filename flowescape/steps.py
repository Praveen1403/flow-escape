"""A flow definition as plain steps, shared by the Node-RED and Airflow targets.

Inputs, settings and parameters can hold secrets. Never print or save them unmasked;
they are left out of repr() for that reason.
"""

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

from flowescape.reader import MAX_JSON_BYTES, MAX_VALUES, read_solution

BUILTIN_TYPES = frozenset("""Compose SetVariable InitializeVariable If Foreach Response Query Scope
    ParseJson Select Switch AppendToArrayVariable AppendToStringVariable Terminate Wait Http
    IncrementVariable""".split())
CONNECTOR_TYPES = frozenset(("OpenApiConnection", "OpenApiConnectionWebhook",
                             "ApiConnection", "ApiConnectionWebhook"))
CHILD_FLOW_TYPE = "Workflow"
# Held elsewhere on the Step, or designer-only.
_NOT_SETTINGS = {"type", "inputs", "runAfter", "actions", "else", "cases", "default",
                 "metadata", "description"}
_CONNECTION_KEY = re.compile(r"\['([^']+)'\]\['connectionId'\]")


class Level(NamedTuple):
    container: str
    branch: str  # "yes" | "no" (If), "case" | "default" (Switch), else the type: "scope", "foreach"
    case: str | None = None  # case name when branch == "case"


@dataclass
class Step:
    name: str
    type: str
    path: tuple[Level, ...]  # outermost first; () is the top level
    run_after: dict[str, list[str]]  # sibling name -> ["Succeeded", "Failed", "Skipped", "TimedOut"]
    connector: str | None  # "shared_sharepointonline"; None if not a connector action
    inputs: object = field(repr=False)  # raw, None if the action has none
    # Every other key that changes behaviour: expression, foreach, kind, runtimeConfiguration, limit ...
    # For a Switch, settings["cases"] maps case name -> the value it matches.
    settings: dict = field(repr=False)


@dataclass
class Flow:
    name: str
    file: str
    steps: list[Step]  # document order, a container before its children
    triggers: dict = field(repr=False)  # raw, from the definition
    parameters: dict = field(repr=False)  # raw; defaults can be real secrets
    connection_references: dict = field(repr=False)
    problem: str | None = None  # why the flow could not be read. It then has no steps


def kind(step: Step) -> str:
    """"builtin", "connector", "child flow" or "unknown"."""
    if step.type in BUILTIN_TYPES:
        return "builtin"
    if step.type in CONNECTOR_TYPES:
        return "connector"
    return "child flow" if step.type == CHILD_FLOW_TYPE else "unknown"


def _connector(action: dict, references: dict) -> str:
    host = (action.get("inputs") or {}).get("host") or {}
    if host.get("apiId"):
        return host["apiId"].rsplit("/", 1)[-1]
    connection = host.get("connection") or {}
    found = _CONNECTION_KEY.search(connection.get("name", ""))
    key = found.group(1) if found else host.get("connectionName")
    api = (references.get(key) or {}).get("api") or {}
    return api.get("name") or key or "(unknown connector)"


def _walk(actions: dict, path: tuple, references: dict, steps: list[Step]) -> None:
    for name, action in actions.items():
        type_ = str(action.get("type") or "(no type)")
        settings = {k: v for k, v in action.items() if k not in _NOT_SETTINGS}
        cases = action.get("cases") or {}
        if cases:
            settings["cases"] = {case: body.get("case") for case, body in cases.items()}
        steps.append(Step(
            name=name, type=type_, path=path,
            run_after=action.get("runAfter") or {},
            connector=_connector(action, references) if type_ in CONNECTOR_TYPES else None,
            inputs=action.get("inputs"), settings=settings))
        # Children are followed whatever the type, so an unknown container hides nothing.
        first = "yes" if type_ == "If" else type_.lower()
        branches = [(Level(name, first), action),
                    (Level(name, "no"), action.get("else")),
                    *((Level(name, "case", case), body) for case, body in cases.items()),
                    (Level(name, "default"), action.get("default"))]
        for level, body in branches:
            _walk((body or {}).get("actions") or {}, path + (level,), references, steps)


def to_flow(name: str, file: str, definition: dict, references: dict) -> Flow:
    """Raises ValueError if the definition is not shaped like a flow."""
    triggers, parameters = definition.get("triggers") or {}, definition.get("parameters") or {}
    if not isinstance(triggers, dict) or not isinstance(parameters, dict):
        raise ValueError("malformed triggers or parameters")
    steps = []
    try:
        _walk(definition.get("actions") or {}, (), references, steps)
    except (AttributeError, TypeError, RecursionError) as error:
        raise ValueError(f"malformed actions ({type(error).__name__})") from None
    return Flow(name, file, steps, triggers, parameters, references)


def _folder_flows(folder: Path, warnings: list[str]):
    """(name, file, definition, references) for each loose flow JSON under folder."""
    for path in sorted(folder.rglob("*.json")):
        file = path.relative_to(folder).as_posix()
        try:
            with path.open("rb") as stream:
                data = stream.read(MAX_JSON_BYTES + 1)
            if len(data) > MAX_JSON_BYTES or sum(map(data.count, (b"[", b"{", b","))) > MAX_VALUES:
                raise ValueError("too large")
            properties = json.loads(data)["properties"]
            definition = properties["definition"]
            if "triggers" not in definition:
                raise ValueError("no triggers")
            references = properties.get("connectionReferences") or {}
        except (OSError, ValueError, KeyError, TypeError, RecursionError) as error:
            warnings.append(f"{file}: not a readable cloud flow, skipped ({type(error).__name__})")
            continue
        yield path.stem, file, definition, references


def load(source) -> tuple[list[Flow], list[str]]:
    """Flows and warnings from a solution zip, or from a folder of loose flow JSON files.

    Raises ReaderError or OSError if a zip cannot be read.
    """
    if Path(source).is_dir():
        warnings = []
        found = _folder_flows(Path(source), warnings)
    else:
        solution = read_solution(source)
        warnings = solution["warnings"]
        found = ((f["name"], f["file"], f["definition"], f["connection_references"])
                 for f in solution["flows"])
    flows = []
    for name, file, definition, references in found:
        try:
            flows.append(to_flow(name, file, definition, references))
        except ValueError as error:
            warnings.append(f"{file}: flow skipped, {error}")
            flows.append(Flow(name, file, [], {}, {}, {}, problem=str(error)))
    return flows, warnings
