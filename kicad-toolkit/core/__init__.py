"""Project snapshots and strict candidate writer. All geometry is in nanometres."""
import hashlib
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


def apply(board, plan, limits):
    """Modify an isolated in-memory board. Caller discards it on any failure."""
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
    for ref, (x, y, angle) in plan.get("moves", {}).items():
        require(ref in limits.get("movable", []), "Unauthorized placement")
        fp = board.FindFootprintByReference(ref)
        require(fp and not fp.IsLocked() and not fp.GetParentGroup(), "Protected footprint")
        require(math.isfinite(angle), "Invalid orientation")
        require(not any(p.GetNetname() in limits.get("protected_nets", []) for p in fp.Pads()), "Protected pad")
        fp.SetOrientationDegrees(angle)
        fp.SetPosition(_point((x, y)))


def stage(path, plan, limits):
    board = load(path)
    apply(board, plan, limits)
    expected = geometry_hash(board)
    require(k.SaveBoard(str(path), board, True), "Candidate write failed")
    require(geometry_hash(load(path)) == expected, "Saved board differs from intended geometry")
    return expected
