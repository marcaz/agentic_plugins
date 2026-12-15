"""Exercise an unchanged routed project and recheck the exported winner independently."""
import argparse
import json
from pathlib import Path
import tempfile

from core import copy_project, fingerprint, geometry_hash, load, require
from toolkit import execute
from validation import check, metrics


def run(source, limits, out, max_opens):
    original = fingerprint(source)
    result = execute("optimize_board", source, constraints=limits, out=out)
    require(fingerprint(source) == original == result["source_hash"], "Source changed")
    result["gate"] = "failed"
    if result["status"] != "accepted":
        return result
    candidate = Path(result["candidate"])
    with tempfile.TemporaryDirectory(prefix="ki-regression-") as root:
        checked = copy_project(candidate, Path(root)/"copy")
        require(geometry_hash(load(checked)) == result["geometry_hash"], "Export geometry mismatch")
        after = metrics(checked, check(checked))
        require(after == result["after"], "Export metrics changed on recheck")
    before = result["before"]
    if (after["opens"] <= max_opens and after["opens"] < before["opens"]
            and all(after[key] <= before[key] for key in ("violations","parity"))
            and after["vias"] - before["vias"] <= limits.get("max_added_vias", 2)
            and round((after["length_mm"]-before["length_mm"])*1e6)
            <= round(limits.get("max_added_length_mm",25)*1e6)):
        result["gate"] = "passed"
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source",type=Path)
    parser.add_argument("--out",type=Path,required=True)
    parser.add_argument("--constraints",type=Path,required=True)
    parser.add_argument("--max-opens",type=int,required=True)
    args = parser.parse_args()
    verdict = run(args.source,json.loads(args.constraints.read_bytes()),args.out,args.max_opens)
    print(json.dumps(verdict, allow_nan=False))
    raise SystemExit(0 if verdict["gate"] == "passed" else 2)
