"""Project snapshots and strict candidate writer. All geometry is in nanometres."""
from collections import Counter, defaultdict
import hashlib
from itertools import chain, pairwise
import json
import math
from pathlib import Path
import re
import shutil
import uuid

import pcbnew as k


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _members(source):
    source = Path(source).resolve(strict=True)
    require(source.suffix == ".kicad_pcb", "Expected a KiCad PCB")
    root = source.parent
    files = {source, source.with_suffix(".kicad_pro")}
    rules = source.with_suffix(".kicad_dru")
    if rules.exists():
        files.add(rules)
    pending = [source.with_suffix(".kicad_sch")]
    while pending:
        sheet = pending.pop().resolve(strict=True)
        require(sheet.is_relative_to(root), "External schematic hierarchy requires a self-contained project")
        if sheet in files:
            continue
        files.add(sheet)
        children = re.findall(r'\(property\s+"Sheet\s*file"\s+"([^"]+)"', sheet.read_text(encoding="utf-8"), re.I)
        for child in children:
            pending.append(sheet.parent / child.replace("${KIPRJMOD}", str(root)))
    for table in ("fp-lib-table", "sym-lib-table"):
        path = root / table
        if not path.is_file():
            continue
        files.add(path)
        # Copy project-local libraries only. Never traverse adjacent projects or backups.
        for uri in re.findall(r'\(uri\s+"([^"]+)"', path.read_text(encoding="utf-8")):
            if "$" in uri and "${KIPRJMOD}" not in uri:
                continue
            lib = (root / uri.replace("${KIPRJMOD}", str(root))).resolve()
            if not lib.is_relative_to(root) or not lib.exists():
                continue
            if lib.is_dir():
                files.update(lib.glob("*.kicad_mod"))
            else:
                files.add(lib)
    for path in sorted(files):
        require(path.resolve(strict=True).is_relative_to(root), "External project file")
        yield path, path.relative_to(root)


def fingerprint(source):
    return digest([(rel.as_posix(), hashlib.sha256(path.read_bytes()).hexdigest())
                   for path, rel in _members(source)])


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def copy_project(source, folder):
    source, folder = Path(source).resolve(strict=True), Path(folder)
    members = list(_members(source))
    folder.mkdir(parents=True, exist_ok=False)
    for path, rel in members:
        target = folder / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
    return folder / source.name


def load(path):
    board = k.LoadBoard(str(path))
    require(board is not None, f"Cannot load {path}")
    return board


def geometry_hash(board):
    def item(t):
        kind = t.GetClass()
        if kind == "PCB_VIA":
            data = [t.GetWidth(t.TopLayer()), t.GetDrillValue(), t.TopLayer(), t.BottomLayer(), t.GetViaType()]
        else:
            data = [t.GetWidth(), tuple(t.GetMid()) if kind == "PCB_ARC" else None]
        return [t.m_Uuid.AsString(), kind, t.GetNetname(), t.GetLayer(), tuple(t.GetStart()),
                tuple(t.GetEnd()), t.IsLocked(), data]
    return digest([sorted(item(t) for t in board.GetTracks()),
                   sorted([f.m_Uuid.AsString(),tuple(f.GetPosition()),f.GetOrientationDegrees(), f.GetLayer()]
                          for f in board.GetFootprints())])


def _point(pair):
    require(len(pair) == 2 and all(type(v) is int and abs(v) < 2**31 for v in pair), "Invalid nm coordinate")
    return k.VECTOR2I(*pair)


def _size(v):
    require(type(v) is int and 0 < v < 2**31, "Invalid copper dimension")
    return v


def _placement_pose(board, ref, pose, names, limits, v2):
    """Resolve an exact, unique reference and authorize everything that would move."""
    movable = limits.get("movable", [])
    require(isinstance(movable, list) and isinstance(ref, str) and ref.strip() and ref in movable,
            "Unauthorized placement")
    matches = [f for f in board.GetFootprints() if f.GetReference() == ref]
    require(len(matches) == 1, "Missing or ambiguous footprint")
    fp = matches[0]
    children = chain([fp], fp.Pads(), fp.GraphicalItems(), fp.GetFields(), fp.Points())
    require(not any(i.IsLocked() or i.GetParentGroup() for i in children)
            and not any(fp.Groups()), "Locked or grouped footprint or child")
    graphics = chain(fp.GraphicalItems(), fp.GetFields())
    require(not any(fp.Zones()) and not any(i.IsOnLayer(k.Edge_Cuts) for i in graphics),
            "Footprint contains zones or Edge.Cuts")
    nets = {p.GetNetname() for p in fp.Pads() if p.GetNetname()}
    require(not nets.intersection(limits.get("protected_nets", [])), "Protected pad")
    require(names <= nets, "Move edits an unrelated net")
    require(isinstance(pose, (list, tuple)) and len(pose) == 3, "Invalid placement pose")
    x, y, angle = pose
    position = _point((x, y))
    require(type(angle) in (float, int) and math.isfinite(angle), "Invalid orientation")
    origin = fp.GetPosition()
    dx, dy = x - origin.x, y - origin.y
    turn = math.remainder(angle - fp.GetOrientationDegrees(), 360)
    require(dx or dy or not math.isclose(turn, 0, abs_tol=1e-12), "Unchanged placement")
    if v2:
        selected = limits.get("nets")
        require(isinstance(selected, list) and nets <= set(selected), "Move requires explicit net selection")
        radius = limits.get("repair_radius_mm", 5)
        require(type(radius) in (int, float) and math.isfinite(radius) and radius > 0,
                "Invalid repair radius")
        radius = round(radius * 1_000_000)
        # Match the planner's nearest-nm comparison without a floating-point distance.
        require(dx*dx + dy*dy <= radius*radius + radius, "Move outside repair radius")
    return fp, position, math.remainder(angle, 360)


def _placement_additions(change, starts, targets):
    """Follow new leads by exact (position, layer), crossing only at proposed vias."""
    links = defaultdict(list)
    layers = defaultdict(set)
    for line in change.get("add", []):
        layer = line["layer"]
        for a, b in pairwise(line["points"]):
            u, v = tuple(a), tuple(b)
            links[u, layer].append((v, layer))
            links[v, layer].append((u, layer))
            layers[u].add(layer)
            layers[v].add(layer)
    for via in change.get("vias", []):
        point = tuple(via["at"])
        require(len(layers[point]) == 2, "Unrelated placement via")
        first, second = layers.pop(point)
        links[point, first].append((point, second))
        links[point, second].append((point, first))
    # Each path must start at an authorized anchor and finish on stationary copper.
    # Consuming the edges also rejects disjoint islands, loops and branches.
    for start in starts:
        if len(links.get(start, ())) != 1:
            continue
        previous, node = None, start
        while node in links:
            neighbors = links.pop(node)
            if previous is not None:
                neighbors.remove(previous)
            if not neighbors:
                break
            require(len(neighbors) == 1, "Branched placement lead")
            previous, node = node, neighbors[0]
        require(node in targets, "Placement lead misses stationary copper")
    require(not links, "Unrelated placement copper")


def _apply_placement(board, moves, changes, limits, *, v2):
    """Authorize the original footprint and its leads before changing any copper."""
    names = {change["net"] for change in changes}
    poses = [_placement_pose(board, ref, pose, names, limits, v2) for ref, pose in moves.items()]
    stack = list(board.GetEnabledLayers().CuStack())
    tracks = {t.m_Uuid.AsString(): t for t in board.GetTracks()}
    counts = Counter(i.m_Uuid.AsString() for i in chain(board.GetPads(), board.GetTracks()))
    moved = set()
    pads = defaultdict(set)
    for fp, position, angle in poses:
        # KiCad computes the actual rotated positions, including offset back-side pads.
        trial = k.FOOTPRINT(fp)
        trial.SetOrientationDegrees(angle)
        trial.SetPosition(position)
        destinations = {p.m_Uuid.AsString(): tuple(p.GetPosition()) for p in trial.Pads()}
        for pad in fp.Pads():
            uid = pad.m_Uuid.AsString()
            require(counts[uid] == 1, "Ambiguous placement pad")
            moved.add(uid)
            for layer in stack:
                if pad.IsOnLayer(layer):
                    pads[pad.GetNetname()].add((tuple(pad.GetPosition()), destinations[uid], layer))

    for change in changes:
        net = change["net"]
        edits = change.get("edits", {})
        require(isinstance(edits, dict), "Invalid placement edits")
        for uid, points in edits.items():
            item = tracks.get(uid)
            require(counts[uid] == 1 and item is not None and item.GetClass() == "PCB_TRACK"
                    and item.GetNetname() == net and isinstance(points, list) and len(points) >= 2,
                    "Invalid placement lead edit")
            require(not item.IsLocked() and not item.GetParentGroup(), "Protected copper")
            a, b = tuple(item.GetStart()), tuple(item.GetEnd())
            ends = {tuple(points[0]), tuple(points[-1])}
            require(any(layer == item.GetLayer() and old in (a, b)
                        and ends == {new, b if old == a else a}
                        for old, new, layer in pads[net]), "Unrelated placement lead edit")
        if change.get("add") or change.get("vias"):
            starts = {(new, layer) for _, new, layer in pads[net]}
            targets = set()
            for item in chain(board.GetPads(), tracks.values()):
                uid = item.m_Uuid.AsString()
                if item.GetNetname() != net or uid in moved or uid in edits or counts[uid] != 1:
                    continue
                ends = ((item.GetStart(), item.GetEnd()) if item.GetClass() in ("PCB_TRACK", "PCB_ARC")
                        else (item.GetPosition(),))
                targets.update((tuple(p), layer) for layer in stack if item.IsOnLayer(layer)
                               for p in ends)
            # V1 also permits a gap between existing anchors of its one selected net.
            # Walk moved pads first so the stationary end cannot consume their path.
            _placement_additions(change, starts if v2 else chain(starts, targets), targets)

    for change in changes:
        _apply_net(board, change, limits)
    for fp, position, angle in poses:
        fp.SetOrientationDegrees(angle)
        fp.SetPosition(position)


def apply(board, plan, limits):
    """Modify an isolated in-memory board. Caller discards it on any failure."""
    version = plan.get("version", 1)
    require(type(version) is int and version in (1, 2), "Unknown plan version")
    moves = plan.get("moves", {})
    require(isinstance(moves, dict), "Invalid placement moves")
    if version == 1:
        require("changes" not in plan, "Multi-net changes require version 2")
        if moves:
            return _apply_placement(board, moves, [plan], limits, v2=False)
        return _apply_net(board, plan, limits)
    require(not {"edits", "add", "vias"}.intersection(plan), "Ambiguous v2 copper")
    changes = plan.get("changes")
    require(isinstance(changes, list) and changes and all(
        isinstance(c, dict) and isinstance(c.get("net"), str)
        and not c.keys() - {"net", "edits", "add", "vias"} for c in changes), "Invalid v2 changes")
    names = [c["net"] for c in changes]
    require(len(set(names)) == len(names) and names[0] == plan["net"], "Invalid primary or repeated net")
    require("nets" not in limits or names[0] in limits["nets"], "Net outside selection")
    require(not set(names).intersection(limits.get("protected_nets", [])), "Protected net")
    if moves:
        require(len(moves) == 1, "Only one footprint may move in a local repair")
        return _apply_placement(board, moves, changes, limits, v2=True)
    require(limits.get("strategy") == "reroute", "Rerouting requires explicit strategy")
    require(set(names[1:]) <= set(limits.get("reroute_nets", [])), "Unauthorized blocker net")
    from rerouting import check_scope
    check_scope(board, plan, limits)
    allowed = dict(limits, nets=names)
    for change in changes:
        _apply_net(board, change, allowed)


def _apply_net(board, plan, limits):
    net = plan["net"]
    require(isinstance(net, str) and net and net not in limits.get("protected_nets", []), "Protected or empty net")
    require("nets" not in limits or net in limits["nets"], "Net outside selection")
    netinfo = board.FindNet(net)
    require(netinfo is not None and netinfo.GetNetname() == net, "Unknown net")
    layers = set(board.GetEnabledLayers().CuStack())
    layers.intersection_update(limits.get("layers", layers))
    items = {t.m_Uuid.AsString(): t for t in board.GetTracks()}
    identifier = digest([net, plan.get("edits", {}), plan.get("add", []), plan.get("vias", [])])
    serial = 0

    def insert(t):
        nonlocal serial
        uid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"kicad-repair/{identifier}/{serial}"))
        require(uid not in items, "Duplicate generated item")
        serial += 1
        t.SetUuidDirect(k.KIID(uid))
        t.SetNet(netinfo)
        board.Add(t)

    def draw(points, layer, width, original=None):
        require(layer in layers and len(points) >= 2, "Invalid layer or empty polyline")
        for index, (a, b) in enumerate(zip(points, points[1:])):
            require(tuple(a) != tuple(b), "Zero-length copper")
            t = original if index == 0 and original is not None else k.PCB_TRACK(board)
            t.SetStart(_point(a))
            t.SetEnd(_point(b))
            t.SetLayer(layer)
            t.SetWidth(_size(width))
            if t is not original:
                insert(t)

    for uid, points in sorted(plan.get("edits", {}).items()):
        t = items[uid]
        require(not t.IsLocked() and not t.GetParentGroup() and t.GetNetname() == net, "Protected copper")
        if t.GetClass() == "PCB_VIA":
            require(points == [] and t.GetViaType() == k.VIATYPE_THROUGH, "Unsupported via edit")
            require({t.TopLayer(),t.BottomLayer()} <= layers, "Via outside layer scope")
        else:
            require(t.GetClass() == "PCB_TRACK" and t.GetLayer() in layers, "Unsupported track edit")
        if points == []:
            board.Delete(t)
        else:
            draw(points, t.GetLayer(), t.GetWidth(), t)
    for line in plan.get("add", []):
        draw(line["points"], line["layer"], line["width"])
    for spec in plan.get("vias", []):
        require({k.F_Cu, k.B_Cu} <= layers, "Through via outside layer scope")
        t = k.PCB_VIA(board)
        t.SetPosition(_point(spec["at"]))
        t.SetLayerPair(k.F_Cu, k.B_Cu)
        require(spec["diameter"] > spec["drill"], "Invalid annular ring")
        t.SetWidth(_size(spec["diameter"]))
        t.SetDrill(_size(spec["drill"]))
        insert(t)


def stage(path, plan, limits):
    board = load(path)
    apply(board, plan, limits)
    expected = geometry_hash(board)
    require(k.SaveBoard(str(path), board, True), "Candidate write failed")
    require(geometry_hash(load(path)) == expected, "Saved board differs from intended geometry")
    return expected
