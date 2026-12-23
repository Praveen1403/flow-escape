import io
import json
import tempfile
import unittest
import zipfile
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from flowescape.cli import main
from flowescape.steps import Level, kind, load, to_flow
from tests import ALL_SAMPLES, NO_SAMPLES, SAMPLES

SECRET = "made-up-secret-value"


def act(type_, **keys):
    return {"type": type_, **keys}


DEFINITION = {
    "triggers": {},
    "parameters": {"key": {"defaultValue": SECRET}},
    "actions": {
        "Outer": act("Scope", actions={
            "Check": act("If", expression={}, actions={"Yes": act("Compose", inputs=SECRET)},
                         **{"else": {"actions": {"No": act("Compose")}}}),
            "Pick": act("Switch", cases={"Case_A": {"case": "a", "actions": {"A": act("Compose")}}},
                        default={"actions": {"D": act("Workflow")}}),
        }),
        "Again": act("Until", runAfter={"Outer": ["Failed"]}, actions={
            "Send": act("ApiConnection", inputs={"host": {"connection": {
                "name": "@parameters('$connections')['shared_rss_1']['connectionId']"}}}),
        }),
        "Post": act("OpenApiConnection", inputs={"host": {"apiId": "/x/apis/shared_teams"}}),
    },
}


class Steps(unittest.TestCase):
    def test_paths_kinds_and_connectors(self):
        flow = to_flow("f", "f.json", DEFINITION, {"shared_rss_1": {"api": {"name": "shared_rss"}}})
        steps = {s.name: s for s in flow.steps}
        self.assertEqual(len(steps), 10)
        scope = Level("Outer", "scope")
        self.assertEqual(steps["Yes"].path, (scope, Level("Check", "yes")))
        self.assertEqual(steps["No"].path, (scope, Level("Check", "no")))
        self.assertEqual(steps["A"].path, (scope, Level("Pick", "case", "Case_A")))
        self.assertEqual(steps["D"].path, (scope, Level("Pick", "default")))
        self.assertEqual(steps["Send"].path, (Level("Again", "until"),))
        self.assertEqual(steps["Pick"].settings["cases"], {"Case_A": "a"})
        self.assertEqual(steps["Again"].run_after, {"Outer": ["Failed"]})
        self.assertEqual(steps["Send"].connector, "shared_rss")
        self.assertEqual(steps["Post"].connector, "shared_teams")
        self.assertEqual(kind(steps["Again"]), "unknown")
        self.assertEqual(kind(steps["D"]), "child flow")
        self.assertNotIn(SECRET, repr(flow))

    def test_zip_and_folder_inventory_hide_values_and_show_unknowns(self):
        document = json.dumps({"properties": {"definition": DEFINITION}})
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, "flow.json").write_text(document)
            Path(folder, "junk.json").write_text(SECRET)
            archive = Path(folder, "s.zip")
            with zipfile.ZipFile(archive, "w") as z:
                z.writestr("solution.xml", "<ImportExportXml/>")
                z.writestr("customizations.xml", "<ImportExportXml/>")
                z.writestr("Workflows/flow.json", document)
            for source in (folder, str(archive)):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    self.assertEqual(main(["inventory", source]), 1 if source == folder else 0)  # junk.json was skipped
                self.assertIn("Actions: 10", out.getvalue())
                self.assertIn("unknown: 1 actions", out.getvalue())
                self.assertNotIn(SECRET, out.getvalue() + err.getvalue())
                if source == folder:
                    self.assertIn("junk.json", err.getvalue())

    @unittest.skipUnless(ALL_SAMPLES, NO_SAMPLES)
    def test_sample_counts_match_plan(self):
        flows, warnings = load(SAMPLES)
        steps = [s for f in flows for s in f.steps]
        self.assertEqual((len(flows), len(steps), warnings), (46, 510, []))
        self.assertEqual(Counter(kind(s) for s in steps),
                         {"builtin": 380, "connector": 128, "child flow": 2})
        self.assertEqual(len({s.type for s in steps if kind(s) == "builtin"}), 17)


if __name__ == "__main__":
    unittest.main()
