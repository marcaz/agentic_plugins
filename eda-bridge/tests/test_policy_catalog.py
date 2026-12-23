"""The extension catalog: new reads are reads; guarded writes and navigation are blocked everywhere."""
import json
from pathlib import Path
import unittest

import eda_client as cli
import policy
import server

NEW_PATHS = [
    "dmt_Pcb.getAllPcbsInfo", "dmt_Board.getAllBoardsInfo", "dmt_Schematic.getAllSchematicsInfo",
    "dmt_Schematic.getAllSchematicPagesInfo", "dmt_Project.getCurrentProjectInfo",
    "dmt_EditorControl.getSplitScreenTree", "sch_PrimitiveText.get", "sch_PrimitiveText.getAll",
    "lib_Footprint.get", "lib_Footprint.getDocumentSource", "lib_LibrariesList.getProjectLibraryUuid",
    "lib_LibrariesList.getSystemLibraryUuid", "lib_LibrariesList.getPersonalLibraryUuid"]
NEW_OPS = ["board_inventory", "pcb_scoped_read", "pcb_netlist", "sheet_state"]
GUARDED = ["sch_PrimitiveText.modify", "sch_PrimitivePin.modify", "sch_PrimitiveWire.create",
           "sch_PrimitiveWire.modify", "sch_PrimitiveWire.delete", "sch_PrimitiveComponent.modify"]


def blocked_by_server(req):
    reply = server.Bridge().rpc(req, 1)  # refused before any socket is needed
    return reply["ok"] is False and reply["error"].startswith("blocked ")


class Catalog(unittest.TestCase):
    def test_new_reads_are_read(self):
        for path in NEW_PATHS:
            self.assertEqual(policy.path_kind(path), "read", path)
            self.assertEqual(policy.classify({"op": "call", "path": path, "args": []}), "read", path)
        for op in NEW_OPS:
            self.assertEqual(policy.classify({"op": op, "params": {"project": "p", "pcb": "b"}}), "read", op)
        self.assertEqual(policy.classify({"op": "pcb_scoped_read", "params": {
            "include": [{"$call": "sch_PrimitiveWire.delete", "args": ["w"]}]}}), "guarded")

    def test_guarded_paths_blocked_everywhere(self):
        self.assertEqual(sorted(policy.POLICY["guarded"]), sorted(GUARDED))
        for path in GUARDED:
            self.assertNotIn(path, policy.POLICY["paths"])
            self.assertEqual(policy.path_kind(path), "guarded", path)
            for req in ({"op": "call", "path": path, "args": []},
                        {"op": "call", "path": "sch_PrimitiveWire.get", "args": [{"$call": path, "args": []}]},
                        {"op": "invoke", "params": {"get": "sch_PrimitiveWire.get", "id": "w", "method": path.split(".")[1]}},
                        {"op": path}):
                self.assertNotEqual(policy.classify(req), "read", req)
                self.assertTrue(blocked_by_server(req), req)
            with self.assertRaises(SystemExit):  # client refuses before any HTTP request
                cli.rpc("call", path=path, args=[])

    def test_activate_document_is_lifecycle_and_blocked(self):
        nav = policy.POLICY["scopedNavigation"]
        self.assertEqual(nav, ["dmt_EditorControl.openDocument", "dmt_EditorControl.activateDocument",
                               "dmt_EditorControl.waitForDocumentReady"])
        self.assertIn("activateDocument", policy.POLICY["lifecycle"])
        self.assertEqual(policy.path_kind("dmt_EditorControl.activateDocument"), "lifecycle")
        self.assertEqual(policy.path_kind("dmt_EditorControl.openDocument"), "lifecycle")
        self.assertEqual(policy.path_kind("dmt_EditorControl.waitForDocumentReady"), "unknown")
        for path in nav:
            self.assertNotIn(path, policy.POLICY["paths"])
            req = {"op": "call", "path": path, "args": ["tab"]}
            self.assertNotEqual(policy.classify(req), "read")
            self.assertTrue(blocked_by_server(req), path)
            with self.assertRaises(SystemExit):
                cli.rpc("call", path=path, args=["tab"])

    def test_catalog_is_strict_json(self):
        source = (Path(policy.__file__).parent / "extension/dist/index.js").read_text(encoding="utf-8")
        text = source.split("const POLICY = ", 1)[1]

        def no_duplicates(pairs):
            keys = [k for k, _ in pairs]
            self.assertEqual(len(keys), len(set(keys)), keys)
            return dict(pairs)

        catalog, end = json.JSONDecoder(strict=True, object_pairs_hook=no_duplicates).raw_decode(text)
        self.assertEqual(text[end], ";")
        self.assertEqual(catalog, policy.POLICY)
        for key, value in catalog.items():
            if isinstance(value, list):
                self.assertEqual(len(value), len(set(value)), key)
                self.assertTrue(all(isinstance(v, str) for v in value), key)
        self.assertEqual(set(catalog["read"]) >= set(NEW_OPS), True)
        self.assertFalse(set(catalog["guarded"]) & set(catalog["paths"]))


if __name__ == "__main__":
    unittest.main()
