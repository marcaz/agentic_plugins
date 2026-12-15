"""Small JSON CLI for KiCad Python. Standard output is a single machine-readable result."""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from itertools import islice


ROOT = Path(__file__).resolve().parent
OPERATIONS = ("inspect_board", "audit_board", "diagnose_net", "plan_repair", "generate_candidates",
              "optimize_board", "compare_candidates", "validate_candidate", "apply_candidate",
              "rollback_candidate", "run_benchmark", "doctor", "analyze_blockers",
              "plan_reroute", "analyze_electrical_constraints", "profile_optimization")


def pilot_python():
    return os.environ.get("KICAD_PILOT_PYTHON") or str(ROOT.parent/"kicad-pilot"/".venv"/"Scripts"/"python.exe")


def doctor():
    import importlib.util
    import pcbnew
    cli = os.environ.get("KICAD_CLI") or str(Path(sys.executable).with_name("kicad-cli.exe"))
    version = subprocess.run([cli, "version"], capture_output=True, check=True, text=True).stdout.strip()
    pilot = Path(pilot_python())
    required = {name:bool(importlib.util.find_spec(name)) for name in ("pcbnew","numpy","shapely")}
    adapters = {}
    if pilot.exists():
        p = subprocess.run([str(pilot),"-B","-c","import json,importlib.util; print(json.dumps({x:bool(importlib.util.find_spec(x)) for x in ('mcp','kipy')}))"],
                           capture_output=True, text=True, timeout=15)
        if p.returncode == 0:
            adapters = json.loads(p.stdout)
    ready = version.startswith("10.") and pcbnew.GetBuildVersion().startswith("10.") and all(required.values())
    return dict(status="ok" if ready else "unavailable", cli=version, pcbnew=pcbnew.GetBuildVersion(),
                python=sys.executable, dependencies=required, pilot=str(pilot), adapters=adapters)


def inspect_project(op, path, limits):
    from core import copy_project, fingerprint, geometry_hash, load, require
    from optimization import proposals
    from validation import check, metrics
    source_hash = fingerprint(path)
    with tempfile.TemporaryDirectory() as d:
        base = copy_project(path, Path(d)/"inspect")
        require(fingerprint(base)==source_hash, "Inputs changed during inspection")
        b = load(base)
        result = dict(status="ok", board=path.name, source_hash=source_hash, geometry_hash=geometry_hash(b),
                      footprints=len(b.GetFootprints()), layers=list(b.GetEnabledLayers().CuStack()),
                      nets=b.GetNetCount(), tracks=len(b.GetTracks()), zones=len(b.Zones()))
        if op == "inspect_board":
            return result
        if op == "analyze_electrical_constraints":
            from electrical import analyze
            result["electrical"] = analyze(b, limits)
            return result
        data = check(base)
        result["metrics"] = metrics(base,data)
        result["findings"] = Counter(f"{f['severity']}/{f['type']}" for f in data["violations"])
        net_by_id = {i.m_Uuid.AsString():i.GetNetname() for i in b.AllConnectedItems()}
        opens = []
        for f in data["unconnected_items"]:
            net = next((net_by_id.get(i["uuid"]) for i in f["items"] if net_by_id.get(i["uuid"])), None)
            if "nets" not in limits or net in limits["nets"]:
                opens.append(dict(net=net,endpoints=f["items"]))
        result["opens_by_net"] = Counter(i["net"] or "(unresolved)" for i in opens)
        if op == "analyze_blockers":
            import routing, rerouting
            result["routing"] = routing.analyze(b, data, limits)
            result["blockers"] = rerouting.analyze(b, data, limits)
        if op == "plan_reroute":
            from rerouting import propose
            require(limits["strategy"] == "reroute", "Choose strategy reroute for local replacements")
            plans = islice(propose(b, data, limits), limits["max_candidates"])
            result.update(proposals=[dict(p, source_hash=source_hash) for p in plans], validated=False)
        if op == "diagnose_net":
            require(limits.get("nets"),"Select exact nets to diagnose")
            result["opens"] = opens
        if op in ("generate_candidates","plan_repair","diagnose_net"):
            count = limits["max_candidates"] if op == "generate_candidates" else 1
            result["proposals"] = [dict(p,source_hash=source_hash) for p in islice(proposals(b,data,limits),count)]
            result["validated"] = False
        return result


def execute(op, source=None, constraints=None, plans=None, out=None, confirm=False, receipt=None):
    if op == "doctor":
        return doctor()
    if op == "run_benchmark":
        if (constraints or {}).get("mode") == "blocked":
            from benchmarks.blocked import run
            if set(constraints) != {"mode"}:
                raise ValueError("Blocked suite uses fixed fixture constraints")
            return run()
        from benchmarks import run
        return run(constraints or {})
    from core import require
    from optimization import optimize,settings
    require(source, "Specify a board path")
    path = Path(source).resolve(strict=True)
    limits = settings({} if constraints is None else constraints)
    if op in ("profile_optimization","optimize_board"):
        from contextlib import nullcontext
        from geometry import copper_search
        if op == "profile_optimization":
            require(not out and plans is None, "Profiling uses generated candidates without export")
        # A placement change invalidates pad and drawing obstacles on every layer.
        with nullcontext() if limits["movable"] else copper_search():
            return optimize(path, limits, out)
    if op in ("inspect_board","audit_board","diagnose_net","plan_repair","generate_candidates",
              "analyze_blockers","plan_reroute","analyze_electrical_constraints"):
        return inspect_project(op,path,limits)
    if op in ("validate_candidate","compare_candidates","apply_candidate"):
        require(isinstance(plans,list) and plans and all(p.get("source_hash") for p in plans),
                "Provide fingerprinted candidate plans")
        require(len(plans) <= limits["max_candidates"], "Too many plans for the configured trial limit")
        if op != "compare_candidates":
            require(len(plans)==1, "Specify one plan")
    if op in ("apply_candidate","rollback_candidate"):
        require(confirm is True, "Live changes require explicit confirmation")
        if op == "rollback_candidate":
            require(receipt, "Provide the rollback receipt")
        request = dict(source=str(path),limits=limits,confirm=True)
        if op == "rollback_candidate":
            request["rollback"] = receipt
        else:
            from optimization import review_hash
            require(plans[0].get("version",1) == 1 and "changes" not in plans[0],
                    "Multi-net plans are offline only")
            require(plans[0].get("review_hash") == review_hash(plans[0], limits),
                    "Validate and review the exact candidate with the same constraints first")
            request["plan"] = plans[0]
        proc = subprocess.run([pilot_python(),"-B",str(ROOT/"live.py")],input=json.dumps(request).encode(),capture_output=True)
        require(proc.returncode==0,proc.stderr.decode(errors="replace")[-1400:])
        return json.loads(proc.stdout)
    require(op in ("validate_candidate","compare_candidates"), "Unknown operation")
    return optimize(path,limits,out,plans)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=OPERATIONS)
    parser.add_argument("source",nargs="?")
    parser.add_argument("--json",action="store_true",help="Read keyword arguments as JSON from stdin")
    parser.add_argument("--constraints", type=Path)
    parser.add_argument("--plans", type=Path)
    parser.add_argument("--out")
    parser.add_argument("--confirm", action="store_true")
    parser.add_argument("--receipt")
    args = parser.parse_args()
    try:
        if args.json:
            kw = json.load(sys.stdin.buffer)
        else:
            kw = dict(source=args.source,out=args.out,confirm=args.confirm,receipt=args.receipt)
            if args.constraints:
                kw["constraints"] = json.loads(args.constraints.read_bytes())
            if args.plans:
                data = json.loads(args.plans.read_bytes())
                if isinstance(data,dict):
                    data = data.get("proposals") or [data.get("plan",data)]
                kw["plans"] = data
        result = execute(args.operation,**kw)
        print(json.dumps(result,ensure_ascii=True,allow_nan=False))
        return 2 if result.get("status") in ("rejected","failed","unavailable") else 0
    except Exception as exc:
        print(json.dumps(dict(status="error",error=str(exc),kind=type(exc).__name__)))
        return 1


if __name__ == "__main__":
    sys.exit(main())
