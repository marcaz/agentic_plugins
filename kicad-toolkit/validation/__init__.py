"""Verify an isolated KiCad candidate against the original project and trusted limits."""

from collections import Counter
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from uuid import UUID

import pcbnew as k

import core
import electrical


_SECTIONS = ("unconnected_items", "violations", "schematic_parity")
_BINDING = "_toolkit_binding"
_NM = 1_000_000


def _require(ok, message):
    if not ok:
        raise ValueError(message)


def _validate_report(report, path, *, full=False):
    _require(isinstance(report, dict), "Invalid DRC report")
    if full or "source" in report:
        _require(report.get("source") == path.name and report.get("coordinate_units") == "mm",
                 "Wrong DRC source or units")
        _require(report.get("$schema") == "https://schemas.kicad.org/drc.v1.json"
                 and isinstance(report.get("date"), str)
                 and isinstance(report.get("kicad_version"), str) and report["kicad_version"]
                 and isinstance(report.get("ignored_checks"), list)
                 and all(isinstance(check, dict) and isinstance(check.get("description"), str)
                         and isinstance(check.get("key"), str) for check in report["ignored_checks"])
                 and isinstance(report.get("included_severities"), list)
                 and all(isinstance(level, str) for level in report["included_severities"])
                 and sorted(report["included_severities"]) == ["error", "exclusion", "warning"],
                 "Unsupported or incomplete DRC report")
        datetime.fromisoformat(report["date"])
    for section in _SECTIONS:
        _require(isinstance(report.get(section), list), f"Missing DRC section {section}")
        for finding in report[section]:
            _require(isinstance(finding, dict)
                     and all(isinstance(finding.get(key), str) and finding[key]
                             for key in ("type", "severity", "description"))
                     and finding["severity"] in ("error", "warning", "exclusion")
                     and isinstance(finding.get("items"), list), f"Invalid finding in {section}")
            if section == "unconnected_items":
                _require(len(finding["items"]) == 2, "Incomplete airwire endpoints")
            for item in finding["items"]:
                _require(isinstance(item, dict) and isinstance(item.get("uuid"), str)
                         and isinstance(item.get("description"), str)
                         and isinstance(item.get("pos"), dict)
                         and all(type(item["pos"].get(axis)) in (int, float)
                                 and math.isfinite(item["pos"][axis]) for axis in "xy"),
                         f"Invalid DRC item in {section}")
                if full:
                    UUID(item["uuid"])


def _verify_binding(report, path):
    """Only reuse a complete check for the same project contents, even across copies."""
    _validate_report(report, Path(path), full=True)
    payload = report.copy()
    binding = payload.pop(_BINDING, None)
    _require(isinstance(binding, str), "Unbound DRC report")
    _require(binding == core.digest([core.fingerprint(path), payload]),
             "Stale project or modified DRC report")


def check(path: Path) -> dict:
    """Run on a disposable project supplied by the caller. KiCad may create a .prl."""
    path = Path(path).resolve(strict=True)
    _require(path.with_suffix(".kicad_sch").is_file(), "Missing schematic for parity check")
    snapshot = core.fingerprint(path)
    cli = os.environ.get("KICAD_CLI") or str(Path(sys.executable).with_name("kicad-cli.exe"))
    with tempfile.TemporaryDirectory() as folder:
        output = Path(folder) / "drc.json"
        result = subprocess.run(
            [cli, "pcb", "drc", "--format", "json", "--units", "mm", "--severity-all",
             "--refill-zones", "--all-track-errors", "--schematic-parity", "-o",
             str(output), str(path)], cwd=path.parent, capture_output=True, timeout=300,
            text=True, encoding="utf-8", errors="replace")
        # KiCad can return success with an empty parity section after a netlist failure.
        # KiCad's CM5 demo emits a timestamped fallback-font notice on stderr.
        errors = [line for line in result.stderr.splitlines() if line.strip()
                  and not re.search(r"Font '.+' not found; substituting '.+'\.$", line)]
        log = result.stderr + "\n" + result.stdout
        _require(result.returncode == 0 and output.is_file() and not errors
                 and not re.search(r"failed to fetch schematic|parity tests require", log, re.I),
                 f"KiCad DRC or parity failed ({result.returncode}) {log[-1200:]}")
        report = json.loads(output.read_bytes())
    _validate_report(report, path, full=True)
    _require(_BINDING not in report, "Unexpected binding in KiCad DRC output")
    _require(core.fingerprint(path) == snapshot, "Project changed during DRC")
    report[_BINDING] = core.digest([snapshot, report])
    return report


def _measure(board, report):
    copper = electrical.measure(board)
    totals = copper.values()
    tracks = sum(row["tracks"] for row in totals)
    vias = sum(row["vias"] for row in totals)
    length = sum(row["length_nm"] for row in totals)
    return dict(opens=len(report["unconnected_items"]), violations=len(report["violations"]),
                parity=len(report["schematic_parity"]), tracks=tracks, vias=vias,
                length_mm=length / _NM), length, copper


def metrics(path: Path, report: dict) -> dict:
    _verify_binding(report, path)
    return _measure(core.load(path), report)[0]


def _uuid(item):
    return item.m_Uuid.AsString()


def _repeated_pads(board):
    # Some KiCad libraries reuse a UUID for several physical parts of one pad.
    return {uid for uid, count in Counter(map(_uuid, board.GetPads())).items() if count > 1}


def _identity(item, repeated):
    uid = _uuid(item)
    return (uid, tuple(item.GetPosition())) if uid in repeated else uid


def _findings(board, report, section):
    """Airwires are recomputed by KiCad, so their endpoints aren't stable identities."""
    nets = {}
    if section == "unconnected_items" and report[section]:
        nets = {_uuid(t): t.GetNetname() for t in board.AllConnectedItems()}
        for uid in _repeated_pads(board):
            nets.pop(uid, None)
    counts = Counter()
    for f in report[section]:
        kind = (f["type"], f["severity"], f["description"], f.get("excluded", False))
        names = {nets.get(i["uuid"]) for i in f["items"]}
        if len(names) == 1 and next(iter(names)):
            counts[kind, names.pop()] += 1
            continue
        # Moving a footprint doesn't create another schematic mismatch or library warning.
        stable = section == "schematic_parity" or f["type"].startswith("lib_footprint")
        items = tuple(sorted((i["uuid"], i["description"],
                              () if stable and i["uuid"] else (i["pos"]["x"], i["pos"]["y"]))
                             for i in f["items"]))
        counts[kind, items] += 1
    return counts


def _components(board):
    """Map persistent copper and pad UUIDs to physical islands after zone refill."""
    if len(board.Zones()):
        _require(k.ZONE_FILLER(board).Fill(board.Zones()), "Zone refill failed")
    _require(board.BuildConnectivity(), "Connectivity build failed")
    data = board.GetConnectivity()
    groups = {}
    repeated = _repeated_pads(board)
    # A single zone UUID can represent many unconnected islands. Never union by zone ID.
    for item in [*board.GetPads(), *board.GetTracks()]:
        uid, net = _identity(item, repeated), item.GetNetname()
        if not net or uid in groups:
            continue
        groups[uid] = uid
        for other in data.GetConnectedItems(item):
            if other.GetClass() in ("PAD", "PCB_VIA", "PCB_TRACK", "PCB_ARC") and other.GetNetname() == net:
                groups[_identity(other, repeated)] = uid
    return groups


def _preserved(old, new):
    # Each old component may merge with others but must not split, even when the
    # total number of opens on that same net decreased.
    mapped = {}
    for uid in old.keys() & new.keys():
        if mapped.setdefault(old[uid], new[uid]) != new[uid]:
            return False
    return True


def _canonical(board, path, original):
    """Use KiCad itself to normalize legacy file formats and compare entire objects."""
    _require(k.SaveBoard(str(path), board, True), "Cannot serialize board for comparison")
    # KiCad serializes top-level items in varying order. Only new route UUIDs are free.
    blocks = re.split(rb"(?m)(?=^\t\()", path.read_bytes().strip()[:-1])
    for index, block in enumerate(blocks):
        if block.startswith((b"\t(segment", b"\t(via")):
            uid = re.search(rb'\(uuid "([^"]+)"\)', block)
            if uid and uid[1] not in original:
                blocks[index] = block.replace(uid[0], b"(uuid new)")
    return Counter(blocks)


def _sidecars(path):
    """Compare every non-board fingerprint input, even on renamed test copies."""
    path = path.resolve(strict=True)
    roots = {path.with_suffix(ext) for ext in (".kicad_pro", ".kicad_dru", ".kicad_sch")}
    return {("root", file.suffix) if file in roots else ("member", rel.as_posix()): file
            for file, rel in core._members(path) if file != path}


def _geometry(before_path, after_path, old, new, plan, limits):
    left, right = _sidecars(before_path), _sidecars(after_path)
    _require(left.keys() == right.keys(), "Changed project rules, libraries or schematic hierarchy")
    for key in left:
        _require(left[key].read_bytes() == right[key].read_bytes(),
                 f"Changed project rules, library or schematic {key[1]}")

    def pads(board):
        repeated = _repeated_pads(board)
        return Counter((_identity(p, repeated), p.GetNumber(), p.GetNetname()) for p in board.GetPads())

    _require(pads(old) == pads(new), "Pad identities or nets changed")
    for board in (old, new):
        repeated = _repeated_pads(board)
        ids = [_uuid(t) for t in (*board.GetTracks(), *board.GetFootprints())]
        _require(not repeated.intersection(ids), "Ambiguous copper UUID")
        ids.extend(_identity(p, repeated) for p in board.GetPads())
        _require(len(set(ids)) == len(ids), "Duplicate board identity")
    changes = plan["changes"] if plan.get("version") == 2 else [plan]
    affected = {change["net"] for change in changes}
    if plan.get("version") == 2 and plan.get("moves") and len(affected) > 1:
        _require(affected <= set(limits.get("nets", [])), "Move requires explicit net selection")
    for ref in plan.get("moves", {}):
        matches = [f for f in old.GetFootprints() if f.GetReference() == ref]
        _require(len(matches) == 1 and not any(p.IsLocked() for p in matches[0].Pads()),
                 f"Unknown, ambiguous or locked placement {ref}")
        affected.update(p.GetNetname() for p in matches[0].Pads())
    edits = {}
    for change in changes:
        for uid in change.get("edits", {}):
            _require(uid not in edits, f"Repeated copper edit {uid}")
            edits[uid] = change["net"]
    for t in old.GetTracks():
        uid = _uuid(t)
        if uid in edits:
            owner = edits.pop(uid)
            _require(not t.IsLocked() and not t.GetParentGroup() and t.GetNetname() == owner,
                     f"Locked, grouped or out-of-scope copper {uid}")
    _require(not edits, "Unknown copper edit")
    # Replay only the authorized plan on a private copy. Compare all serialized
    # objects, including setup, locks, zones, pad geometry, drawings and layer stack.
    expected = core.load(before_path)
    core.apply(expected, plan, limits)
    original = {_uuid(t).encode() for t in old.GetTracks()}
    with tempfile.TemporaryDirectory() as folder:
        _require(_canonical(expected, Path(folder) / "expected.kicad_pcb", original)
                 == _canonical(new, Path(folder) / "actual.kicad_pcb", original),
                 "Geometry, locks or board rules differ from authorized plan")
    return affected


def _primary_metric(board, report, copper, net, objective):
    """A blocker may be displaced only to improve the authorized primary net."""
    if objective in ("length", "vias", "tracks"):
        key = "length_nm" if objective == "length" else objective
        return copper.get(net, {}).get(key, 0)
    if objective == "opens":
        return sum(count for (_, name), count in _findings(
            board, report, "unconnected_items").items() if name == net)
    ids = {_uuid(t) for t in board.AllConnectedItems() if t.GetNetname() == net}
    ids.difference_update(_repeated_pads(board))
    return sum(any(i["uuid"] in ids for i in v["items"]) for v in report["violations"])


def _primary_geometry(board, net):
    return Counter((t.GetClass(), t.GetLayer(), tuple(sorted((tuple(t.GetStart()),tuple(t.GetEnd())))),
                    t.GetWidth(t.TopLayer()) if t.GetClass() == "PCB_VIA" else t.GetWidth())
                   for t in board.GetTracks() if t.GetNetname() == net)


def validate(before_path: Path, after_path: Path, before: dict, after: dict,
             plan: dict, constraints: dict) -> dict:
    """Accept only a strict objective improvement without regressions or scope changes."""
    reasons = []
    result = dict(accepted=False, reasons=reasons, before={}, after={})
    try:
        before_path, after_path = Path(before_path), Path(after_path)
        _verify_binding(before, before_path)
        _verify_binding(after, after_path)
        if "source_hash" in plan:
            _require(plan["source_hash"] == core.fingerprint(before_path), "Stale project in plan")
        old, new = core.load(before_path), core.load(after_path)
        a, old_nm, baseline = _measure(old, before)
        b, new_nm, current = _measure(new, after)
        result.update(before=a, after=b)
        objective = plan["objective"]
        _require(objective in ("opens", "tracks", "length", "vias", "violations"), "Unknown objective")
        _require(constraints.get("objective") in (None, objective), "Objective outside selection")
        improvement = old_nm - new_nm if objective == "length" else a[objective] - b[objective]
        if improvement <= 0:
            reasons.append(f"No improvement in {objective}")
        if plan.get("version") == 2 and not plan.get("moves"):
            primary = plan["net"]
            if (_primary_geometry(old, primary) == _primary_geometry(new, primary)
                    or _primary_metric(old, before, baseline, primary, objective)
                    <= _primary_metric(new, after, current, primary, objective)):
                reasons.append("Primary net must change and independently improve")
        for field in ("ignored_checks", "included_severities", "coordinate_units", "kicad_version"):
            if before.get(field) != after.get(field):
                reasons.append(f"Changed DRC settings {field}")
        for section in _SECTIONS:
            added = _findings(new, after, section) - _findings(old, before, section)
            if added:
                reasons.append(f"New {section} ({sum(added.values())}) including {next(iter(added))[0][0]}")
        if "max_added_length_mm" in constraints:
            budget = constraints["max_added_length_mm"]
            _require(type(budget) in (float, int) and math.isfinite(budget) and budget >= 0,
                     "Invalid length budget")
            if new_nm - old_nm > round(budget * _NM):
                reasons.append("Exceeded added length budget")
        if "max_added_vias" in constraints:
            cap = constraints["max_added_vias"]
            _require(type(cap) is int and cap >= 0, "Invalid via budget")
            if b["vias"] - a["vias"] > cap:
                reasons.append("Exceeded added via budget")
        affected = _geometry(before_path, after_path, old, new, plan, constraints)
        reasons.extend(electrical.violations(new, constraints, affected, baseline, current))
        if not _preserved(_components(old), _components(new)):
            reasons.append("Previously connected items disconnected")
        _verify_binding(before, before_path)
        _verify_binding(after, after_path)
    except (ValueError, KeyError, TypeError, AttributeError, OSError, RuntimeError, OverflowError,
            IndexError) as exc:
        reasons.append(f"Validation failed ({exc})")
    result["accepted"] = not reasons
    return result
