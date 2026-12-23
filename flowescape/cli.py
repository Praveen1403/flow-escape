import argparse
import re
import sys
from collections import Counter
from pathlib import Path

from flowescape.reader import ReaderError
from flowescape.steps import Flow, kind, load
from flowescape import to_airflow, to_nodered
from flowescape.to_nodered import set_aside
from flowescape.worklist import ScanError, render


# Warnings about a flow that is missing from the result
_LOST_FLOW = re.compile(r"cloud flow, skipped|flow skipped|flow file .* missing|workflow .* has no file")


def _safe(text: str) -> str:
    """Names come from an untrusted file, so keep them from driving the terminal."""
    return "".join(c if c.isprintable() else "?" for c in text)


def inventory(flows: list[Flow]) -> None:
    """Print names, types and counts only: inputs and parameters can hold secrets."""
    for flow in flows:
        print(f"{len(flow.steps):>4}  {_safe(flow.name)}")
    steps = [step for flow in flows for step in flow.steps]
    print(f"\nFlows: {len(flows)}\nActions: {len(steps)}")
    for group in ("builtin", "connector", "child flow", "unknown"):
        types = Counter(step.type for step in steps if kind(step) == group)
        label = "built-in" if group == "builtin" else group
        print(f"\n{label}: {types.total()} actions, {len(types)} types")
        for type_, count in types.most_common():
            print(f"  {count:>4}  {_safe(type_)}")
    print("\nConnectors used:")
    for name, count in Counter(s.connector for s in steps if s.connector).most_common():
        print(f"  {count:>4}  {_safe(name)}")


def convert(flows: list[Flow], folder: Path, target: str, warnings: list[str], tidy: bool) -> bool:
    """tidy: the folder holds this conversion only. Returns whether every flow could be read and converted."""
    worklists = {"nodered": to_nodered, "airflow": to_airflow}[target].write(flows, folder)
    path = folder / "worklist.md"
    if path.exists() and "- [x]" in path.read_text(encoding="utf-8").lower():
        set_aside(path)  # somebody has been ticking it off
    path.write_text(render(worklists, warnings), encoding="utf-8")
    made = {w.output for w in worklists}
    old = [p for p in folder.glob("*.json" if target == "nodered" else "flow_*.py") if p.name not in made] if tidy else []
    for path in old:
        set_aside(path)
    actions, unfinished = sum(w.actions for w in worklists), sum(len(w.unfinished) for w in worklists)
    print(f"Flows converted: {sum(w.output is not None for w in worklists)} of {len(flows)}\n"
          f"Actions: {actions}, converted {actions - unfinished}, on the worklist {unfinished}\n"
          f"Written to {folder}, read worklist.md first")
    if old:
        print(f"Renamed {len(old)} files of earlier conversions to .bak")
    failed = sum(w.failed for w in worklists)
    if failed:
        print(f"Could not convert {failed} flows, see worklist.md")
    skipped = [w for w in worklists if any(i.reason.startswith(to_airflow.NOT_SCHEDULED) for i in w.items)]
    if skipped:
        print(f"No DAG for {len(skipped)} flows that do not start on a schedule: convert those with --to nodered")
    return not failed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="flowescape")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("inventory", help="count flows and actions").add_argument(
        "source", help="exported solution .zip, or a folder of flow JSON files")
    convert_ = commands.add_parser("convert", help="write converted flows and a worklist")
    convert_.add_argument("source", help="exported solution .zip, or a folder of flow JSON files")
    convert_.add_argument("--to", required=True, choices=["nodered", "airflow"])
    convert_.add_argument("--out", type=Path, help="output folder (default: converted/<target>)")
    args = parser.parse_args(argv)
    try:
        flows, warnings = load(args.source)
        complete = not any(_LOST_FLOW.search(w) for w in warnings)
        if args.command == "inventory":
            inventory([f for f in flows if not f.problem])
        else:
            complete &= convert(flows, args.out or Path("converted") / args.to, args.to, warnings, tidy=args.out is None)
    except (ReaderError, ScanError, OSError) as error:
        print(f"error: {_safe(str(error))}", file=sys.stderr)
        return 1
    for warning in warnings:
        print(f"warning: {_safe(warning)}", file=sys.stderr)
    return 0 if complete else 1
