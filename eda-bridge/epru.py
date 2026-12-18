"""Read-only parser for EasyEDA Pro project backups (.epru inside the hourly backup .zip).

Format (observed, EasyEDA Pro 3.2.209): one record per line,
    {"type":T,"ticket":N,"id":ID,...}||{body json}|
A DOCHEAD record starts each document (FOOTPRINT, SYMBOL, DEVICE, SCH_PAGE, PCB, ...).
An empty body means the record carries no data (e.g. a pad with no net).
PCB coordinates are mil, same frame as the extension API.
"""
import json
import math
import os
import zipfile
from glob import glob

BACKUP_ROOT = os.path.join(os.path.expanduser("~"), "Documents", "EasyEDA-Pro", "online-projects-backup")


def newest_backup(project=None):
    pattern = os.path.join(BACKUP_ROOT, project or "*", "*.zip")
    files = glob(pattern)
    if not files:
        raise FileNotFoundError(f"no backups match {pattern}")
    return max(files, key=os.path.getmtime)


def read_text(zip_path):
    with zipfile.ZipFile(zip_path) as z:
        projects = [n for n in z.namelist() if n.lower().endswith(".epru")]
        if len(projects) != 1:
            raise ValueError("expected one .epru file in backup")
        name = projects[0]
        return z.read(name).decode("utf-8")


def parse_docs(text):
    """Return list of docs: {"type","uuid","records":[(head, body_or_None)]}."""
    docs, cur = [], None
    for line in text.split("\n"):
        if "||" not in line:
            continue
        h, b = line.split("||", 1)
        if b.endswith("|"):
            b = b[:-1]
        head = json.loads(h)
        body = json.loads(b) if b.strip() else None
        if head.get("type") == "DOCHEAD":
            cur = {"type": body.get("docType"), "uuid": body.get("uuid"), "records": []}
            docs.append(cur)
        elif cur is not None:
            cur["records"].append((head, body))
    return docs


def _footprint_pads(doc):
    pads = {}
    for head, body in doc["records"]:
        if head["type"] == "PAD" and body:
            pads[head["id"]] = body
    return pads


def _place(px, py, comp):
    """Footprint-local point -> board point. Bottom-side parts are flipped in Y, then rotated
    (checked against API pad positions for all 465 pads of FC_RP2350B_FLASH)."""
    if comp.get("layerId") == 2:
        py = -py
    a = math.radians(comp.get("angle") or 0)
    x = px * math.cos(a) - py * math.sin(a)
    y = px * math.sin(a) + py * math.cos(a)
    return comp["x"] + x, comp["y"] + y


def _pad_size(pad):
    d = pad.get("defaultPad") or {}
    w, h = d.get("width") or 0, d.get("height") or 0
    if not w and d.get("path"):
        w = h = 20
    return w, h


def load_pcb(text, pcb_uuid=None, source_time=None):
    """Extract the PCB board model: copper items, pads, nets."""
    docs = parse_docs(text)
    boards = [d for d in docs if d["type"] == "PCB" and (pcb_uuid is None or d["uuid"] == pcb_uuid)]
    if len(boards) != 1 or not boards[0]["uuid"]:
        raise ValueError("Expected one PCB. Supply a unique PCB UUID.")
    pcb = boards[0]
    footprints = {d["uuid"]: _footprint_pads(d) for d in docs if d["type"] == "FOOTPRINT"}

    comps, attrs = {}, {}
    model = {"lines": [], "arcs": [], "vias": [], "teardrops": [], "pours": [], "pads": [], "nets": []}
    model["source"] = {"kind": "historical", "pcb": pcb["uuid"], "timestamp": source_time}
    pad_net = {}
    for head, body in pcb["records"]:
        t = head["type"]
        if t == "COMPONENT" and body:
            comps[head["id"]] = body
        elif t == "ATTR" and body and body.get("parentId"):
            attrs.setdefault(body["parentId"], {})[body.get("key")] = body.get("value")
        elif t == "PAD_NET":
            _, cid, num, fpid = json.loads(head["id"])
            pad_net[(cid, fpid)] = (num, (body or {}).get("padNet") or "")
        elif t == "NET" and body is not None:
            model["nets"].append(json.loads(head["id"])[1])
        elif t == "LINE" and body:
            model["lines"].append({"id": head["id"], "net": body.get("netName") or "", "layer": body["layerId"],
                                   "x1": body["startX"], "y1": body["startY"], "x2": body["endX"], "y2": body["endY"],
                                   "width": body.get("width") or 0})
        elif t == "ARC" and body:
            model["arcs"].append({"id": head["id"], "net": body.get("netName") or "", "layer": body.get("layerId"),
                                  "x1": body.get("startX"), "y1": body.get("startY"),
                                  "x2": body.get("endX"), "y2": body.get("endY"), "width": body.get("width") or 0})
        elif t == "VIA" and body:
            model["vias"].append({"id": head["id"], "net": body.get("netName") or "", "x": body["centerX"],
                                  "y": body["centerY"], "diameter": body.get("viaDiameter") or 0})
        elif t == "TEARDROP" and body:
            model["teardrops"].append({"id": head["id"], "net": body.get("netName") or "",
                                       "layer": body.get("layerId"), "path": body.get("path"), "refs": body.get("refs") or []})
        elif t == "POUR" and body:
            model["pours"].append({"id": head["id"], "net": body.get("netName") or "", "layer": body.get("layerId"),
                                   "name": body.get("name")})
        elif t == "PAD" and body:  # free pads on the board
            w, h = _pad_size(body)
            model["pads"].append({"id": head["id"], "des": None, "num": body.get("num"), "net": body.get("netName") or "",
                                  "x": body["centerX"], "y": body["centerY"], "w": w, "h": h,
                                  "angle": body.get("padAngle") or 0, "layer": body.get("layerId")})

    for (cid, fpid), (num, net) in pad_net.items():
        comp = comps.get(cid)
        if comp is None:
            continue
        a = attrs.get(cid, {})
        fp = footprints.get(a.get("Footprint"), {})
        pad = fp.get(fpid)
        if pad is None:
            continue
        x, y = _place(pad["centerX"], pad["centerY"], comp)
        w, h = _pad_size(pad)
        layer = pad.get("layerId")
        if comp.get("layerId") == 2 and layer == 1:
            layer = 2
        pa = pad.get("padAngle") or 0
        if comp.get("layerId") == 2:
            pa = -pa
        model["pads"].append({"component_id": cid, "id": fpid, "des": a.get("Designator"), "num": num, "net": net, "x": x, "y": y,
                              "w": w, "h": h, "angle": pa + (comp.get("angle") or 0), "layer": layer})
    return model
