"""Client, server, extension and plugin versions come from one release value."""
import json
import re
import unittest
from pathlib import Path

import server
import version

ROOT = Path(__file__).resolve().parent.parent


class Versions(unittest.TestCase):
    def test_versions_match(self):
        plugin = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        manifest = json.loads((ROOT / "extension" / "extension.json").read_text(encoding="utf-8"))
        source = (ROOT / "extension" / "dist" / "index.js").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r'const VERSION = "([^"]+)"', source), [version.VERSION])
        self.assertEqual(plugin["version"], version.VERSION)
        self.assertEqual(manifest["version"], version.VERSION)
        self.assertEqual(server.Bridge().status()["server"], version.VERSION)
        self.assertEqual(version.PROTOCOL, 2)
        # Python modules import the release value instead of repeating it.
        for path in ROOT.glob("*.py"):
            if path.name != "version.py":
                self.assertNotRegex(path.read_text(encoding="utf-8"), r'"1\.0\.0-rc\.\d+"', path.name)

    def test_extension_uuid_unchanged(self):
        manifest = json.loads((ROOT / "extension" / "extension.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["uuid"], "fcedabridge000000000000000000001")
