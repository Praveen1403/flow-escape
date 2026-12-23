"""What still needs a person after a conversion. Holds names and reasons, never values."""

import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

RUNTIME = Path(__file__).parent.parent / "runtime"
FLOW = None  # an item about the whole flow, not one action


@dataclass
class Item:
    action: str | None
    todo: bool  # True: it will not work until a person acts. False: it works, but check it
    reason: str


@dataclass
class Worklist:
    flow_name: str
    file: str
    actions: int
    output: str | None = None  # file name, None if the flow could not be converted
    items: list[Item] = field(default_factory=list)
    failed: bool = False  # it could not be read or converted at all

    def add(self, action: str | None, todo: bool, reason: str) -> None:
        item = Item(action, todo, reason)
        if item not in self.items:
            self.items.append(item)

    @property
    def unfinished(self) -> set[str]:
        return {i.action for i in self.items if i.todo and i.action is not None}


class ScanError(Exception):
    """Node.js could not read the expressions."""


def scan(texts: list[str]) -> dict[str, dict]:
    """What runtime/scan.js says about each text: unsupported functions, risky div() and so on."""
    node = shutil.which("node")
    if not node:
        raise ScanError("Node.js 22 is needed to convert a flow, and it was not found")
    unique = list(dict.fromkeys(texts))
    done = subprocess.run([node, str(RUNTIME / "scan.js")], input=json.dumps(unique).encode(),
                          capture_output=True, timeout=120)
    if done.returncode:
        raise ValueError("runtime/scan.js failed")  # about this flow only. Its output could quote the flow
    return dict(zip(unique, json.loads(done.stdout)))


def _markdown(text: str) -> str:
    """Names come from an untrusted file, so they must not add markup or lines."""
    text = "".join(c if c.isprintable() else " " for c in text)
    return re.sub(r"([\\`*_\[\]<>|#&!])", r"\\\1", text)


def render(worklists: list[Worklist], warnings: list[str] = ()) -> str:
    total = sum(w.actions for w in worklists)
    unfinished = sum(len(w.unfinished) for w in worklists)
    lines = ["# Worklist", "",
             f"{len(worklists)} flows, {total} actions: {total - unfinished} converted, {unfinished} need work.", "",
             "**To do** items need a person. An action that has one stops the flow until it is finished. "
             "**Check** items run, but can differ from Power Automate.", ""]
    if warnings:
        lines += ["## Not read", "", "Parts of the export that were skipped or incomplete. A flow listed here was not converted.", ""]
        lines += [f"- [ ] {_markdown(warning)}" for warning in warnings]
        lines.append("")
    for work in worklists:
        lines += [f"## {_markdown(work.flow_name)}", "",
                  f"From {_markdown(work.file)}, " + (f"converted to {_markdown(work.output)}." if work.output
                                                      else "**not converted**."),
                  f"{work.actions} actions, {len(work.unfinished)} need work.", ""]
        for title, todo in (("To do", True), ("Check", False)):
            chosen = [i for i in work.items if i.todo == todo]
            if chosen:
                lines += [f"### {title}", ""]
                lines += [f"- [ ] {'Whole flow' if i.action is FLOW else '**' + _markdown(i.action) + '**'}: "
                          f"{_markdown(i.reason)}" for i in chosen]
                lines.append("")
    return "\n".join(lines)
