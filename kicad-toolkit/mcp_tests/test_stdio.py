"""MCP SDK integration tests for the shipped Windows client configurations."""

import asyncio
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import tomllib
import unittest

from mcp import ClientSession, StdioServerParameters, stdio_client
from adapters.config import render


ROOT = Path(__file__).resolve().parents[1]
ADAPTERS = ROOT / "adapters"
NET = "/caf\u00e9[1]"
ANALYSIS_TOOLS = {
    "analyze_blockers", "plan_reroute", "analyze_electrical_constraints", "profile_optimization",
}
TOOLS = {
    "inspect_board", "audit_board", "diagnose_net", "plan_repair", "generate_candidates",
    "optimize_board", "compare_candidates", "validate_candidate", "apply_candidate",
    "rollback_candidate", "run_benchmark", "doctor",
} | ANALYSIS_TOOLS


def _wire(result):
    """Use wire aliases shared by MCP SDK v1 and v2."""
    return result.model_dump(by_alias=True)


class StdioExamples(unittest.IsolatedAsyncioTestCase):
    async def test_codex_toml(self):
        config = tomllib.loads(render("codex"))
        await self.exercise(config["mcp_servers"]["kicad-toolkit"], workflow=True)

    async def test_claude_code_json(self):
        config = json.loads(render("claude"))
        await self.exercise(config["mcpServers"]["kicad-toolkit"], workflow=False)

    async def call(self, session, name, arguments=None, *, failed=False):
        result = _wire(await session.call_tool(name, arguments))
        self.assertEqual(result["isError"], failed, result)
        payload = result["structuredContent"]
        self.assertIsInstance(payload, dict, result)
        self.assertEqual(json.loads(result["content"][0]["text"]), payload)
        return payload

    async def exercise(self, config, *, workflow):
        self.assertTrue(Path(config["command"]).samefile(sys.executable))
        self.assertTrue(Path(config["args"][-1]).samefile(ADAPTERS / "mcp_server.py"))
        python = Path(config["env"]["KICAD_PYTHON"])
        with TemporaryDirectory(prefix="toolkit-mcp-") as directory:
            root = Path(directory)
            source_dir = root / "source board"
            source_dir.mkdir()
            source = source_dir / "example.kicad_pcb"
            generated = await asyncio.to_thread(
                subprocess.run,
                [str(python), "-B", str(Path(__file__).with_name("make_project.py")), str(source)],
                capture_output=True,
                cwd=root,
            )
            self.assertEqual(generated.returncode, 0, generated.stderr.decode(errors="replace"))
            original = self.project_files(source_dir)
            params = StdioServerParameters(**config, cwd=root)
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    initialized = _wire(await session.initialize())
                    self.assertEqual(initialized["serverInfo"]["name"], "kicad-toolkit")
                    tools = {tool.name: _wire(tool) for tool in (await session.list_tools()).tools}
                    self.assertEqual(set(tools), TOOLS)
                    for name in ("apply_candidate", "rollback_candidate"):
                        self.assertFalse(tools[name]["annotations"]["readOnlyHint"])
                        self.assertEqual(tools[name]["inputSchema"]["properties"]["confirm"]["type"], "boolean")
                    for name in ANALYSIS_TOOLS:
                        self.assertTrue(tools[name]["annotations"]["readOnlyHint"])
                        schema = tools[name]["inputSchema"]
                        self.assertEqual(set(schema["properties"]), {"source", "constraints"})
                        self.assertEqual(schema["required"], ["source"])
                    self.assertIn('"mode":"blocked"',
                                  tools["run_benchmark"]["inputSchema"]["properties"]["constraints"]["description"])
                    doctor = await self.call(session, "doctor")
                    self.assertEqual(doctor["status"], "ok", doctor)
                    self.assertTrue(Path(doctor["python"]).samefile(python), doctor)
                    inspected = await self.call(session, "inspect_board", {"source": str(source)})
                    self.assertEqual(inspected["board"], source.name)
                    self.assertGreater(inspected["tracks"], 0)
                    await self.check_analysis(session, source, inspected)
                    await self.check_live_guards(session, source)
                    if workflow:
                        await self.check_candidate_workflow(session, source, inspected, root)
            self.assertEqual(self.project_files(source_dir), original)

    @staticmethod
    def project_files(directory):
        return {file.relative_to(directory): file.read_bytes()
                for file in directory.rglob("*") if file.is_file()}

    async def check_analysis(self, session, source, inspected):
        request = {"source": str(source), "constraints": {
            "nets": [NET], "objective": "tracks", "max_candidates": 1, "workers": 1,
        }}
        blockers = await self.call(session, "analyze_blockers", request)
        self.assertEqual(blockers["source_hash"], inspected["source_hash"])
        self.assertEqual(blockers["blockers"]["blockers"], [])
        self.assertEqual(blockers["routing"]["max_expansions"], 100_000)

        # Omitting strategy here exercises the MCP reroute default on both clients.
        reroutes = await self.call(session, "plan_reroute", {
            **request, "constraints": {**request["constraints"], "repair_radius_mm": 7},
        })
        self.assertFalse(reroutes["validated"])
        self.assertEqual(len(reroutes["proposals"]), 1, reroutes)
        plan, = reroutes["proposals"]
        self.assertEqual(plan["source_hash"], inspected["source_hash"])
        self.assertEqual(plan["version"], 2)
        self.assertEqual([change["net"] for change in plan["changes"]], [NET])

        budget = {"max_added_length_mm": 0, "max_added_vias": 0}
        electrical = await self.call(session, "analyze_electrical_constraints", {
            **request, "constraints": {**request["constraints"], "per_net": {NET: budget}},
        })
        report = electrical["electrical"]
        self.assertEqual(report["per_net"][NET]["length_nm"], 12_000_000)
        self.assertEqual(report["per_net"][NET]["limits"], budget)
        self.assertEqual(report["unknown_nets"], [])

        profiled = await self.call(session, "profile_optimization", request)
        self.assertEqual(profiled["status"], "accepted", profiled)
        self.assertEqual(profiled["source_hash"], inspected["source_hash"])
        self.assertEqual(profiled["profile"]["workers"], 1)
        self.assertGreaterEqual(profiled["profile"]["drc_runs"], 2)
        self.assertGreater(profiled["profile"]["total_seconds"], 0)

        # The CLI must dispatch blocked mode before rejecting unsupported overrides.
        invalid = await self.call(session, "run_benchmark", {
            "constraints": {"mode": "blocked", "repeats": 2},
        }, failed=True)
        self.assertIn("fixed fixture constraints", invalid["error"])

    async def check_live_guards(self, session, source):
        for name, argument in (
            ("apply_candidate", {"plans": []}),
            ("rollback_candidate", {"receipt": "no-live-receipt"}),
        ):
            request = {"source": str(source), **argument}
            result = await self.call(session, name, request, failed=True)
            self.assertIn("explicit confirmation", result["error"])
            for value in (False, "true", 1):
                # The SDK may reject invalid JSON types before reaching the adapter.
                reply = _wire(await session.call_tool(name, {**request, "confirm": value}))
                self.assertTrue(reply["isError"], reply)
                if reply["structuredContent"] is not None:
                    self.assertIn("explicit confirmation", reply["structuredContent"]["error"])
                else:
                    self.assertIn("confirm", reply["content"][0]["text"])

    async def check_candidate_workflow(self, session, source, inspected, root):
        request = {
            "source": str(source),
            "constraints": {"objective": "tracks", "max_candidates": 3, "nets": [NET]},
        }
        audit = await self.call(session, "audit_board", request)
        for metric in ("opens", "parity", "violations"):
            self.assertIn(metric, audit["metrics"])
        planned = await self.call(session, "plan_repair", request)
        generated = await self.call(session, "generate_candidates", request)
        self.assertTrue(generated["proposals"])
        self.assertFalse(generated["validated"])
        self.assertEqual(planned["proposals"], generated["proposals"][:1])
        first = generated["proposals"][0]
        self.assertEqual(first["net"], NET)
        self.assertEqual(first["source_hash"], inspected["source_hash"])

        diagnostic = await self.call(session, "diagnose_net", {
            **request, "constraints": {**request["constraints"], "nets": [first["net"]]},
        })
        self.assertTrue(all(finding["net"] == first["net"] for finding in diagnostic["opens"]))

        compared = await self.call(session, "compare_candidates", {
            **request, "plans": generated["proposals"],
        })
        self.assertEqual(compared["status"], "accepted", compared)
        validated = await self.call(session, "validate_candidate", {
            **request, "plans": [compared["plan"]], "out": str(root / "reviewed copy"),
        })
        self.assertEqual(validated["status"], "accepted", validated)
        self.assertTrue(Path(validated["candidate"]).is_file())
        optimized = await self.call(session, "optimize_board", request)
        self.assertEqual(optimized["status"], "accepted", optimized)
        self.assertEqual(optimized["after"], compared["after"])

        stale = await self.call(session, "validate_candidate", {
            **request, "plans": [{**compared["plan"], "source_hash": "0" * 64}],
        }, failed=True)
        self.assertEqual(stale["status"], "rejected")
        self.assertIn("Stale", str(stale["trials"]))
        benchmark = await self.call(session, "run_benchmark", {"constraints": {
            "fixture": str(source), "demos_dir": str(root / "no-demos"), "repeats": 2,
        }})
        fixture = next(entry for entry in benchmark["fixtures"] if entry["name"] == "private")
        self.assertEqual(fixture["status"], "passed", fixture)
        case, = fixture["cases"]
        self.assertTrue(case["deterministic"], case)
        self.assertTrue(all(run["geometry_restored"] for run in case["runs"]), case)


if __name__ == "__main__":
    unittest.main()
