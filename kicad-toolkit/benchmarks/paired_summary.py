"""Compare repeated paired-routing trials without pooling failed or degraded runs."""

import json
import math
import sys
from collections import Counter
from pathlib import Path
from statistics import median


def summarize(rows):
    if len(rows) != 5:
        raise ValueError("Five measured results required")
    counts = Counter(row["status"] for row in rows)
    out = {"counts": counts}
    for key in ("route", "total"):
        times = [r.get(key) for r in rows]
        if all(type(t) in (float, int) and math.isfinite(t) and t > 0 for t in times):
            out[key] = {"median": median(times), "min": min(times), "max": max(times)}
    hashes = {r.get("hash") for r in rows}
    if len(hashes) == 1 and None not in hashes and len(counts) == 1 and "failed" not in counts:
        out["comparable"] = (hashes.pop(), rows[0]["status"])
    return out


def compare(series):
    summaries = []
    for rows in series:
        current = summarize(rows)
        if summaries and current.get("comparable"):
            for name, old in (("baseline", summaries[0]), ("previous", summaries[-1])):
                if old.get("comparable") != current["comparable"]:
                    continue
                changes = {}
                for key in ("route", "total"):
                    if key in old and key in current:
                        a, b = old[key], current[key]
                        changes[key] = {
                            "time_saved_pct": round(100 * (1 - b["median"] / a["median"]), 2),
                            "ranges_overlap": max(a["min"], b["min"]) <= min(a["max"], b["max"]),
                        }
                current[name] = changes
        summaries.append(current)
    return summaries


if __name__ == "__main__":
    groups = [
        [json.loads((Path(folder) / str(i) / "result.json").read_text()) for i in range(1, 6)]
        for folder in sys.argv[1:]
    ]
    print(json.dumps(compare(groups), indent=2))
