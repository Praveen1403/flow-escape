# From the sister project Flow Lineage (flowlineage/reader.py, copied 2026-12-22). Fix bugs in both places.
"""Read a Power Platform solution zip into apps, flows and tables.

Standard library only and no lineage logic: Flow Escape copies this file.
The export is untrusted, so everything is read in memory and nothing is unpacked to disk.

Assumed solution zip layout (not the unpacked-source layout of `pac solution unpack`):
    solution.xml
    customizations.xml        entities, app and flow metadata
    Workflows/<name>-<GUID>.json
    environmentvariabledefinitions/<schema name>/environmentvariabledefinition.xml
                                              and environmentvariablevalues.json
    CanvasApps/<name>_DocumentUri.msapp      a zip:
        References/DataSources.json
        Controls/<n>.json, Components/<n>.json    formulas (InvariantScript)

Component instances repeat their definition under Template.ComponentDefinitionInfo. Those
copies are not read, so each component formula is listed once, from Components/<n>.json.
"""

import io
import json
import re
import zipfile
import zlib
from xml.etree import ElementTree

MAX_ZIP_BYTES = 100 * 1024 * 1024
MAX_UNPACKED_BYTES = 200 * 1024 * 1024
MAX_JSON_BYTES = 32 * 1024 * 1024  # one file; the largest seen in a real export is 6.4 MB
MAX_VALUES = 5_000_000  # whole export; parsed values take far more memory than bytes. Real exports seen: 0.2 million
MAX_PATH_CHARS = 2_000  # one control path; the longest seen is 214
MAX_ENTRIES = 10_000
MAX_APPS = 50

_GUID_SUFFIX = re.compile(r"-[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$", re.I)
# Parts of a solution zip that carry nothing we list, so they are skipped quietly.
_IGNORED_PARTS = re.compile(
    r"\[content_types\]\.xml|canvasapps/.*(_backgroundimageuri|_identity\.json)"
    r"|(webresources|environmentvariabledefinitions|formulas)/.*|.*\.(png|jpe?g|gif|svg|ico)",
    re.I,
)
_COPILOT_PARTS = re.compile(r"(bots|botcomponents)/.*|assets/botcomponent_[^/]*\.xml", re.I)
_KNOWN_SECTIONS = {
    "Entities", "Roles", "Workflows", "FieldSecurityProfiles", "Templates", "EntityMaps",
    "EntityRelationships", "OrganizationSettings", "optionsets", "CustomControls",
    "EntityDataProviders", "CanvasApps", "connectionreferences", "Languages", "AppModules",
    "AppModuleSiteMaps", "WebResources", "Dashboards",
}
_ZIP_ERRORS = (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, NotImplementedError, ValueError, OSError)  # OSError: bad bz2 data


class ReaderError(Exception):
    """The export cannot be read safely."""


class _Zip:
    """A zip whose reads all draw on one shared budget: [unpacked bytes left, parsed values left]."""

    def __init__(self, data: bytes, label: str, budget: list[int]):
        self.label = label
        self.budget = budget
        try:
            self.zip = zipfile.ZipFile(io.BytesIO(data))
        except _ZIP_ERRORS as error:
            raise ReaderError(f"{label}: not a readable zip file ({error})") from None
        infos = self.zip.infolist()
        if len(infos) > MAX_ENTRIES:
            raise ReaderError(f"{label}: more than {MAX_ENTRIES} entries")
        # .msapp files written on Windows may use backslashes in entry names.
        self.entries = {i.filename.replace("\\", "/"): i for i in infos if not i.is_dir()}

    def find(self, name: str) -> str | None:
        return next((n for n in self.entries if n.lower() == name.lower()), None)

    def read(self, name: str) -> bytes:
        chunks = []
        try:
            with self.zip.open(self.entries[name]) as stream:
                while chunk := stream.read(64 * 1024):
                    self.budget[0] -= len(chunk)
                    if self.budget[0] < 0:
                        raise ReaderError(f"unpacked size is over the {MAX_UNPACKED_BYTES} byte limit")
                    chunks.append(chunk)
        except _ZIP_ERRORS as error:
            raise ReaderError(f"{self.label}: damaged entry {name} ({error})") from None
        return b"".join(chunks)

    def read_for_parsing(self, name: str) -> bytes:
        """Refuse a file before parsing it would take too much memory."""
        data = self.read(name)
        if name.lower().endswith(".json") and len(data) > MAX_JSON_BYTES:
            raise ReaderError(f"{self.label}: {name} is {len(data)} bytes, over the {MAX_JSON_BYTES} byte limit for "
                              "one JSON file. If you trust this export, raise MAX_JSON_BYTES in reader.py")
        self.budget[1] -= sum(data.count(mark) for mark in (b"[", b"{", b",", b"<"))
        if self.budget[1] < 0:
            raise ReaderError(f"{self.label}: {name} takes the export over the limit of {MAX_VALUES} values, which "
                              "could use up the memory. Export fewer apps and flows per solution or, "
                              "if you trust this export, raise MAX_VALUES in reader.py")
        return data


class _NoDoctype(ElementTree.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise ReaderError("XML with a DOCTYPE is refused")


def _xml(zip_: _Zip, name: str) -> ElementTree.Element:
    parser = ElementTree.XMLParser(target=_NoDoctype())
    try:
        parser.feed(zip_.read_for_parsing(name))
        return parser.close()
    except (ElementTree.ParseError, LookupError, ValueError) as error:
        raise ReaderError(f"{zip_.label}: {name} is not valid XML ({error})") from None


def _json_object(data: bytes | str) -> dict:
    value = json.loads(data)
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return value


def _label(element: ElementTree.Element, path: str, default: str) -> str:
    found = element.find(path)
    return (found.get("description") if found is not None else None) or default


def _tables(root: ElementTree.Element, warnings: list[str]) -> list[dict]:
    tables = []
    for position, entity in enumerate(root.findall("Entities/Entity"), 1):
        name = (entity.findtext("Name") or "").strip()
        if not name:
            warnings.append(f"customizations.xml: Entity #{position} has no Name, skipped")
            continue
        info = entity.find("EntityInfo/entity")
        info = info if info is not None else ElementTree.Element("entity")
        columns = []
        for attribute in info.findall("attributes/attribute"):
            column = (attribute.findtext("LogicalName") or attribute.findtext("Name") or
                      attribute.get("PhysicalName", "")).lower()
            columns.append({
                "name": column,
                "display_name": _label(attribute, "displaynames/displayname", column),
                "type": attribute.findtext("Type", ""),
            })
        shown = entity.find("Name").get("LocalizedName") or name
        tables.append({
            "name": name.lower(),
            "display_name": _label(info, "LocalizedNames/LocalizedName", shown),
            "entity_set_name": info.findtext("EntitySetName", ""),
            "file": "customizations.xml",
            "columns": columns,
        })
    return tables


def _flows(zip_: _Zip, root: ElementTree.Element, warnings: list[str]) -> list[dict]:
    declared = {}  # lower-case JSON path -> <Workflow>
    for workflow in root.findall("Workflows/Workflow"):
        path = (workflow.findtext("JsonFileName") or "").lstrip("/").lower()
        if path:
            declared[path] = workflow
        elif not workflow.findtext("XamlFileName"):
            warnings.append(f"customizations.xml: workflow {workflow.get('Name')!r} has no file, skipped")

    flows = []
    for name in sorted(zip_.entries):
        if not (name.lower().startswith("workflows/") and name.lower().endswith(".json")):
            continue
        meta = declared.pop(name.lower(), None)
        stem = name.rsplit("/", 1)[-1][:-5]
        try:
            properties = _json_object(zip_.read_for_parsing(name))["properties"]
            definition = properties["definition"]
            if not isinstance(definition, dict) or "triggers" not in definition:
                raise ValueError("no flow definition with triggers")
            references = properties.get("connectionReferences") or {}
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as error:
            warnings.append(f"{name}: not a readable cloud flow, skipped ({error!r:.200})")
            continue
        guid = _GUID_SUFFIX.search(stem)
        fallback = _GUID_SUFFIX.sub("", stem)
        flows.append({
            "id": (meta.get("WorkflowId", "") if meta is not None else
                   guid.group(0)[1:] if guid else "").strip("{}").lower(),
            "name": (meta.get("Name") if meta is not None else None) or fallback,
            "file": name,
            "definition": definition,
            "connection_references": references,
        })
    for path in declared:
        warnings.append(f"customizations.xml: flow file {path} is listed but missing")
    return flows


def _environment_variables(zip_: _Zip, warnings: list[str]) -> list[dict]:
    variables = []
    for name in sorted(zip_.entries):
        if not re.fullmatch(r"environmentvariabledefinitions/[^/]+/environmentvariabledefinition\.xml", name, re.I):
            continue
        root = _xml(zip_, name)
        value = root.findtext("defaultvalue")
        values = zip_.find(name.rsplit("/", 1)[0] + "/environmentvariablevalues.json")
        if values:
            try:
                value = _json_object(zip_.read_for_parsing(values))["environmentvariablevalues"]["environmentvariablevalue"]["value"]
            except (ValueError, KeyError, TypeError, RecursionError) as error:
                warnings.append(f"{values}: unreadable value, skipped ({type(error).__name__})")
        display = root.find("displayname")
        schema_name = root.get("schemaname", "")
        variables.append({
            "name": schema_name,
            "display_name": (display.get("default") if display is not None else None) or schema_name,
            "file": name,
            "type": root.findtext("type", ""),
            "parameter_key": root.findtext("parameterkey", ""),
            "parent": root.findtext("parentdefinitionid/schemaname", ""),
            "value": value,
        })
    return variables


def _formulas(part: dict, file: str) -> list[dict]:
    """Walk one control tree. A stack, so a deeply nested file cannot overflow Python's."""
    formulas = []
    stack = [(part["TopParent"], "")]
    while stack:
        control, parent = stack.pop()
        path = f"{parent}/{control['Name']}" if parent else control["Name"]
        if len(path) > MAX_PATH_CHARS:  # every formula and link repeats its path
            raise ValueError(f"control path {path!r:.80} is over the {MAX_PATH_CHARS} character limit")
        # DynamicProperties hold the formulas a parent layout adds to its child.
        dynamic = [d["Rule"] for d in control.get("DynamicProperties") or [] if d.get("Rule")]
        for rule in (control.get("Rules") or []) + dynamic:
            if not all(isinstance(text, str) for text in (path, rule["Property"], rule["InvariantScript"])):
                raise ValueError(f"control {path!r:.80} has a rule that is not text")
            formulas.append({"file": file, "control": path, "property": rule["Property"],
                             "formula": rule["InvariantScript"]})
        stack.extend((child, path) for child in reversed(control.get("Children") or []))
    return formulas


def _app_meta(root: ElementTree.Element, warnings: list[str]) -> dict[str, dict]:
    """Lower-case .msapp path -> what customizations.xml says about that app."""
    apps = {}
    for element in root.findall("CanvasApps/CanvasApp"):
        name = element.findtext("Name", "")
        meta = {"name": name, "display_name": element.findtext("DisplayName") or name}
        for key, tag in (("connection_references", "ConnectionReferences"),
                         ("database_references", "DatabaseReferences")):
            try:
                meta[key] = _json_object(element.findtext(tag) or "{}")
            except (ValueError, RecursionError) as error:
                warnings.append(f"customizations.xml: {tag} of app {name!r} is unreadable ({error})")
                meta[key] = {}
        path = element.findtext("DocumentUri") or f"CanvasApps/{name}_DocumentUri.msapp"
        apps[path.lstrip("/").lower()] = meta
    return apps


def _app(msapp: _Zip, meta: dict, warnings: list[str]) -> dict:
    data_sources, formulas = [], []
    found_controls = False
    for name in sorted(msapp.entries):
        lower = name.lower()
        is_controls = lower.startswith(("controls/", "components/")) and lower.endswith(".json")
        if not (is_controls or lower == "references/datasources.json"):
            continue
        try:
            part = _json_object(msapp.read_for_parsing(name))
            if is_controls:
                formulas += _formulas(part, name)
                found_controls = True
            else:
                data_sources = [s for s in part["DataSources"] if isinstance(s["Name"], str)]
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as error:
            warnings.append(f"{msapp.label}: {name} is unreadable, skipped ({error!r:.200})")
    if not found_controls:
        warnings.append(f"{msapp.label}: no readable Controls/*.json, so no formulas")
    if not msapp.find("References/DataSources.json"):
        warnings.append(f"{msapp.label}: no References/DataSources.json, so no data sources")
    return {**meta, "data_sources": data_sources, "formulas": formulas}


def _apps(zip_: _Zip, root: ElementTree.Element, warnings: list[str]) -> list[dict]:
    metas = _app_meta(root, warnings)
    paths = sorted(n for n in zip_.entries if n.lower().endswith(".msapp"))
    if len(paths) > MAX_APPS:
        raise ReaderError(f"more than {MAX_APPS} apps in one solution")
    apps = []
    for path in paths:
        meta = metas.pop(path.lower(), None)
        if meta is None:
            warnings.append(f"{path}: not described in customizations.xml")
            name = path.rsplit("/", 1)[-1][:-6].removesuffix("_DocumentUri")
            meta = {"name": name, "display_name": name,
                    "connection_references": {}, "database_references": {}}
        try:
            msapp = _Zip(zip_.read(path), path, zip_.budget)
            apps.append({**_app(msapp, meta, warnings), "file": path})
        except ReaderError as error:
            if min(zip_.budget) < 0:
                raise
            raise ReaderError(f"app {path}: {error}") from None
    for path, meta in metas.items():
        warnings.append(f"customizations.xml: app {meta['name']!r} is listed but {path} is missing")
    return apps


def read_solution(source) -> dict:
    """Read a solution zip, given as a path or as bytes.

    Returns {"name": str, "apps": [...], "flows": [...], "tables": [...],
             "environment_variables": [...], "warnings": [str]}:
      app:   name, display_name, file, data_sources (dicts, each with "Name"),
             formulas [{file, control, property, formula}],
             connection_references, database_references
      flow:  id, name, file, definition, connection_references
      table: name (logical), display_name, entity_set_name, file,
             columns [{name, display_name, type}]
      environment variable: name (schema name), display_name, file, type (a number, as text),
             parameter_key ("dataset" is a SharePoint site, "table" a list), parent (schema name),
             value (current value, else the default, else None)

    The raw dicts and the variable values can hold connection details and secrets, so never print them.
    Raises ReaderError for a damaged or unsafe file, OSError if the path cannot be opened.
    """
    if isinstance(source, bytes):
        data = source
    else:
        with open(source, "rb") as file:
            data = file.read(MAX_ZIP_BYTES + 1)
    if len(data) > MAX_ZIP_BYTES:
        raise ReaderError(f"zip file is over the {MAX_ZIP_BYTES} byte limit")

    zip_ = _Zip(data, "solution zip", [MAX_UNPACKED_BYTES, MAX_VALUES])
    manifest, customizations = zip_.find("solution.xml"), zip_.find("customizations.xml")
    if not (manifest and customizations):
        raise ReaderError("not an exported solution: solution.xml and customizations.xml "
                          "must be at the top of the zip")
    name = _xml(zip_, manifest).findtext("SolutionManifest/UniqueName", "")
    root = _xml(zip_, customizations)

    warnings = []
    for section in root:
        if section.tag not in _KNOWN_SECTIONS and len(section):
            warnings.append(f"customizations.xml: unknown section <{section.tag}>, skipped")
    copilot = [part for part in zip_.entries if _COPILOT_PARTS.fullmatch(part)]
    if copilot:
        warnings.append(f"Copilot agent: {len(copilot)} files are not supported, skipped "
                        "(any flow the agent calls is not linked to it)")
    for part in sorted(set(zip_.entries) - set(copilot)):
        lower = part.lower()
        if lower.startswith("workflows/") and lower.endswith(".xaml"):
            warnings.append(f"{part}: classic workflow, not supported, skipped")
        elif not (part in (manifest, customizations) or _IGNORED_PARTS.fullmatch(part)
                  or (lower.startswith("workflows/") and lower.endswith(".json"))
                  or (lower.startswith("canvasapps/") and lower.endswith(".msapp"))):
            warnings.append(f"{part}: unknown part, skipped")

    return {
        "name": name,
        "apps": _apps(zip_, root, warnings),
        "flows": _flows(zip_, root, warnings),
        "tables": _tables(root, warnings),
        "environment_variables": _environment_variables(zip_, warnings),
        "warnings": warnings,
    }
