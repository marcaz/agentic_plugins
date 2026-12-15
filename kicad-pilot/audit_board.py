"""Read-only live PCB diagnostic. Run with the Pilot virtual environment."""
import argparse
import json
from collections import Counter
import subprocess
import time

from tools import ALL_TOOLS
from tools.autoroute import KRT_ROOT, _parse_pcb_segments_and_vias, _routing_inputs
from tools.ipc_client import KICAD_CLI, connect, temp_board_snapshot
from tools.design_review import audit_decoupling, audit_power_rails
from tools.placement_audit import audit_placement
from tools.spatial_solvers import check_routing_congestion


def review():
    estimates = {}
    for fn in (audit_decoupling, audit_power_rails, audit_placement, check_routing_congestion):
        try:
            data = json.loads(fn())
            estimates[fn.__name__] = {
                key: value[:5] if isinstance(value, list) else value for key, value in data.items()
            }
        except Exception as exc:
            estimates[fn.__name__] = {"unavailable": str(exc)}
    return estimates


def audit(engineering=False, compact=False):
    start = time.perf_counter()
    _, board = connect()
    with temp_board_snapshot(board) as path:
        original = _routing_inputs(board, path)
        tracks = board.get_tracks()
        vias = board.get_vias()
        footprints = board.get_footprints()
        pads = [p for fp in footprints if fp.definition for p in fp.definition.pads]
        nets = {item.id.value: item.net.name for item in [*tracks,*vias,*pads] if item.net}
        estimates = review() if engineering else {}
        router_version = KRT_ROOT / "VERSION"
        router = {"version": router_version.read_text().strip() if router_version.exists() else None}
        try:
            segs, holes = _parse_pcb_segments_and_vias(path)
            router.update(segments=len(segs), vias=len(holes),
                          counts_match=len(segs) == len(tracks) and len(holes) == len(vias))
        except Exception as exc:
            router["error"] = str(exc)
        output = path.with_suffix(".json")
        subprocess.run([KICAD_CLI, "pcb", "drc", "--format", "json", "--refill-zones",
                        "--all-track-errors", "-o", str(output), str(path)],
                       capture_output=True, check=True, timeout=180)
        report = json.loads(output.read_bytes())
        if original != _routing_inputs(board, path):
            raise RuntimeError("Board changed during inspection. Retry with a stable board.")
    opens = report["unconnected_items"]
    by_net = Counter()
    for issue in opens:
        names = {nets[i["uuid"]] for i in issue["items"] if i.get("uuid") in nets}
        by_net[next(iter(names)) if len(names) == 1 else "(unresolved)"] += 1
    result = dict(board=board.name, tools=len(ALL_TOOLS), router=router,
                footprints=len(footprints), layers=board.get_copper_layer_count(),
                tracks=len(tracks), vias=len(vias), locked=sum(t.locked for t in [*tracks,*vias]),
                parity="not checked", seconds=round(time.perf_counter()-start, 2),
                findings=Counter(f"{v['severity']}/{v['type']}" for v in report["violations"]),
                open_count=len(opens), opens_by_net=by_net)
    if estimates:
        result["estimates_first_five_per_list"] = estimates
    if not compact:
        result["opens"] = opens
        result["dangling"] = [v for v in report["violations"] if v["type"].endswith("_dangling")]
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--review", action="store_true", help="Include placement, congestion, rail and decoupling estimates")
    parser.add_argument("--compact", action="store_true", help="Omit endpoint lists")
    args = parser.parse_args()
    print(json.dumps(audit(args.review, args.compact), indent=2))
