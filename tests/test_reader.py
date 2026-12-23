"""Tests for reader.py, from the sister project Flow Lineage."""

import io
import json
import unittest
import zipfile
from unittest import mock

from flowescape import reader
from flowescape.reader import ReaderError, read_solution

GUID = "1098292B-67F0-EF11-BE21-6045BD05AE4F"
FLOW = f"Workflows/log-telemetry-{GUID}.json"
SOLUTION = "<ImportExportXml><SolutionManifest><UniqueName>demo</UniqueName></SolutionManifest></ImportExportXml>"
CUSTOMIZATIONS = f"""<ImportExportXml>
 <Entities><Entity>
  <Name LocalizedName="Incident">csa_csIncident</Name>
  <EntityInfo><entity Name="csa_csIncident">
   <attributes><attribute PhysicalName="csa_Title">
     <Type>nvarchar</Type><LogicalName>csa_title</LogicalName>
     <displaynames><displayname description="Title"/></displaynames>
   </attribute></attributes>
   <EntitySetName>csa_csincidents</EntitySetName>
  </entity></EntityInfo>
 </Entity></Entities>
 <Workflows><Workflow WorkflowId="{{{GUID}}}" Name="log telemetry">
   <JsonFileName>/{FLOW}</JsonFileName></Workflow></Workflows>
 <CanvasApps><CanvasApp>
   <Name>csa_app</Name><DisplayName>My App</DisplayName>
   <DatabaseReferences>{{"default.cds":{{}}}}</DatabaseReferences>
   <DocumentUri>/CanvasApps/csa_app_DocumentUri.msapp</DocumentUri>
 </CanvasApp></CanvasApps>
</ImportExportXml>"""


def make_zip(files: dict) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def make_solution(**changes) -> bytes:
    control = {"Name": "Screen1", "Rules": [], "Children": [
        {"Name": "Button1", "Rules": [{"Property": "OnSelect", "InvariantScript": "Flow.Run()"}],
         "DynamicProperties": [{"PropertyName": "FillPortions",
                                "Rule": {"Property": "FillPortions", "InvariantScript": "1"}}]}]}
    msapp = make_zip({
        # Backslashes, as Windows-written .msapp files may have.
        "Controls\\1.json": json.dumps({"TopParent": control}),
        "References\\DataSources.json": json.dumps({"DataSources": [{"Name": "Incidents"}]}),
    })
    files = {
        "[Content_Types].xml": "<Types/>",
        "solution.xml": SOLUTION,
        "customizations.xml": CUSTOMIZATIONS,
        FLOW: "\ufeff" + json.dumps({"properties": {"definition": {"triggers": {}, "actions": {}}}}),
        "CanvasApps/csa_app_DocumentUri.msapp": msapp,
    }
    files.update(changes)
    return make_zip({k: v for k, v in files.items() if v is not None})


class ReaderTest(unittest.TestCase):
    def test_reads_apps_flows_tables(self):
        solution = read_solution(make_solution())
        self.assertEqual(solution["warnings"], [])
        self.assertEqual(solution["name"], "demo")
        [app], [flow], [table] = solution["apps"], solution["flows"], solution["tables"]
        self.assertEqual((app["name"], app["display_name"]), ("csa_app", "My App"))
        self.assertEqual(app["data_sources"], [{"Name": "Incidents"}])
        self.assertEqual(app["database_references"], {"default.cds": {}})
        self.assertEqual({f["control"] for f in app["formulas"]}, {"Screen1/Button1"})
        self.assertEqual([(f["property"], f["formula"]) for f in app["formulas"]],
                         [("OnSelect", "Flow.Run()"), ("FillPortions", "1")])
        self.assertEqual((flow["name"], flow["id"]), ("log telemetry", GUID.lower()))
        self.assertEqual((table["name"], table["entity_set_name"]), ("csa_csincident", "csa_csincidents"))
        self.assertEqual(table["columns"], [{"name": "csa_title", "display_name": "Title", "type": "nvarchar"}])

    def test_damaged_zips(self):
        good = make_solution()
        broken = bytearray(make_zip({"solution.xml": SOLUTION, "customizations.xml": CUSTOMIZATIONS}))
        broken[50] ^= 0xFF  # inside the first entry's compressed data
        for data in (b"", b"not a zip", good[:len(good) // 2], bytes(broken)):
            with self.subTest(size=len(data)), self.assertRaises(ReaderError):
                read_solution(data)

    def test_damaged_app_and_not_a_solution(self):
        with self.assertRaisesRegex(ReaderError, "msapp"):
            read_solution(make_solution(**{"CanvasApps/csa_app_DocumentUri.msapp": b"junk"}))
        with self.assertRaisesRegex(ReaderError, "not an exported solution"):
            read_solution(make_zip({"Other/Solution.xml": SOLUTION}))

    def test_size_limit_counts_real_bytes_across_nested_zips(self):
        msapp = make_zip({"Controls/1.json": " " * 100_000})
        data = make_solution(**{"CanvasApps/csa_app_DocumentUri.msapp": msapp})
        with mock.patch.object(reader, "MAX_UNPACKED_BYTES", 50_000):
            with self.assertRaisesRegex(ReaderError, "unpacked size"):
                read_solution(data)

    def test_count_limits(self):
        for limit in ("MAX_APPS", "MAX_ENTRIES", "MAX_ZIP_BYTES"):
            with self.subTest(limit), mock.patch.object(reader, limit, 0):
                with self.assertRaises(ReaderError):
                    read_solution(make_solution())

    def test_doctype_refused(self):
        bomb = '<!DOCTYPE a [<!ENTITY x "boom">]><a>&x;</a>'
        for name in ("solution.xml", "customizations.xml"):
            for content in (bomb, bomb.encode("utf-16")):
                with self.subTest(name), self.assertRaisesRegex(ReaderError, "DOCTYPE"):
                    read_solution(make_solution(**{name: content}))

    def test_unknown_and_unreadable_parts_warn(self):
        solution = read_solution(make_solution(**{
            "Mystery/thing.bin": "x",
            "Workflows/old.xaml": "<x/>",
            FLOW: "{\n  oops",
        }))
        text = "\n".join(solution["warnings"])
        self.assertIn("Mystery/thing.bin: unknown part", text)
        self.assertIn("classic workflow", text)
        self.assertRegex(text, r"log-telemetry.*line 2 column 3")
        self.assertEqual(solution["flows"], [])

    def test_copilot_parts_give_one_warning(self):
        [warning] = read_solution(make_solution(**{
            "bots/x/bot.xml": "<bot/>", "botcomponents/y/data": "",
            "Assets/botcomponent_workflowset.xml": "<x/>"}))["warnings"]
        self.assertIn("3 files", warning)

    def test_missing_files_warn(self):
        solution = read_solution(make_solution(**{FLOW: None, "CanvasApps/csa_app_DocumentUri.msapp": None}))
        self.assertEqual(len(solution["warnings"]), 2, solution["warnings"])


class ReaderLimitTest(unittest.TestCase):
    def test_limits_before_parsing(self):
        for limit, size in (("MAX_JSON_BYTES", 10), ("MAX_VALUES", 20)):
            with self.subTest(limit), mock.patch.object(reader, limit, size):
                with self.assertRaisesRegex(ReaderError, f"raise {limit} in reader.py"):
                    read_solution(make_solution())

    def test_values_are_counted_over_the_whole_export(self):
        junk = {f"Workflows/{i}.json": "[" + "[]," * 400 + "1]" for i in range(3)}
        with mock.patch.object(reader, "MAX_VALUES", 1000):
            read_solution(make_solution(**{"Workflows/0.json": junk["Workflows/0.json"]}))
            with self.assertRaisesRegex(ReaderError, "MAX_VALUES"):
                read_solution(make_solution(**junk))

    def test_long_control_paths_are_skipped_with_a_warning(self):
        control = {"Name": "end"}
        for _ in range(30):
            control = {"Name": "n" * 100, "Children": [control]}
        msapp = make_zip({"Controls/1.json": json.dumps({"TopParent": control}),
                          "References/DataSources.json": '{"DataSources": []}'})
        found = read_solution(make_solution(**{"CanvasApps/csa_app_DocumentUri.msapp": msapp}))
        self.assertIn("character limit", "".join(found["warnings"]))


if __name__ == "__main__":
    unittest.main()
