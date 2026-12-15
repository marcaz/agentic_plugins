"""Opt-in live application of verified additive repairs. Run with the Pilot venv."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid

HERE = Path(__file__).resolve().parent
RECEIPTS = HERE / "artifacts" / "live"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def verify(request):
    """KiCad Python worker. Neither kipy nor the user's project is used for writes."""
    from core import copy_project, fingerprint, load, stage
    from optimization import review_hash
    from validation import check, validate, _canonical
    source = Path(request["source"])
    plan = request["plan"]
    limits = request["limits"]
    require(plan.get("review_hash") == review_hash(plan, limits), "Candidate or constraints changed after review")
    require(fingerprint(source) == plan["source_hash"], "Stale source or project rules")
    with tempfile.TemporaryDirectory() as d:
        before = copy_project(source, Path(d)/"before")
        require(fingerprint(before) == plan["source_hash"], "Source changed during copy")
        before.write_bytes(request["before"].encode())
        board = load(before)
        saved = load(source)
        ids = {t.m_Uuid.AsString().encode() for t in saved.GetTracks()}
        require(_canonical(saved, Path(d)/"saved.kicad_pcb", ids)
                == _canonical(board, Path(d)/"editor.kicad_pcb", ids),
                "Unsaved board differs from reviewed source")
        actual = copy_project(before, Path(d)/"after")
        if "after" in request:
            actual.write_bytes(request["after"].encode())
        else:
            stage(actual, plan, limits)
        baseline = request.get("baseline") or check(before)
        # IPC and file serializations may differ in order. Only rebind after the
        # disk fingerprint, review digest and full canonical comparison above.
        replay = dict(plan, source_hash=fingerprint(before))
        verdict = validate(before, actual, baseline, check(actual), replay, limits)
        require(verdict["accepted"], str(verdict["reasons"]))
        require(fingerprint(source) == plan["source_hash"], "Source changed during check")
        return {"baseline":baseline, "summary": verdict,
                "layers":{str(l):board.GetStandardLayerName(l) for l in board.GetEnabledLayers().CuStack()}}


def worker(request):
    python = os.environ.get("KICAD_PYTHON", r"C:\Program Files\KiCad\10.0\bin\python.exe")
    proc = subprocess.run([python, "-B", str(Path(__file__).resolve()), "--verify"],
                          input=json.dumps(request).encode(), capture_output=True, timeout=680)
    if proc.returncode:
        raise ValueError(proc.stderr.decode(errors="replace")[-1400:])
    return json.loads(proc.stdout)


def connection(source):
    from kipy.kicad import KiCad
    client = KiCad(timeout_ms=10000)
    v = client.get_version()
    require(v.major == 10 and (v.minor,v.patch) >= (0,7), "Atomic live commit requires KiCad 10.0.7+")
    b = client.get_board()
    project = (Path(b.get_project().path) / b.name).resolve()
    require(project == source and source.is_file(), "Open PCB does not match the authorized absolute path")
    return b


def remove(b, ids, before, after):
    require(sha(b.get_as_string()) == after, "Concurrent edit. Rollback refused")
    actual = [t for t in [*b.get_tracks(),*b.get_vias()] if t.id.value in ids]
    require(len(actual) == len(ids) and all(not t.locked for t in actual), "Rollback objects changed")
    commit = b.begin_commit()
    try:
        b.remove_items(actual)
        b.push_commit(commit, "Toolkit: roll back reviewed repair")
    except Exception:
        b.drop_commit(commit)
        raise
    require(sha(b.get_as_string()) == before, "Rollback could not restore the original snapshot")


def rollback(source, receipt):
    uid = str(uuid.UUID(receipt))
    path = RECEIPTS / (uid+".json")
    entry = json.loads(path.read_bytes())
    require(entry["source"] == str(source), "Receipt belongs to another PCB")
    remove(connection(source),entry["ids"],entry["before"],entry["after"])
    return {"status":"rolled_back","receipt":uid,"verified":True}


def apply_candidate(source, plan, limits):
    require(plan.get("version", 1) == 1 and "changes" not in plan
            and plan.get("source_hash") and plan.get("add") and not plan.get("edits") and not plan.get("moves"),
            "Live application requires a fingerprinted additive route. Use copies for other edits")
    from kipy.board_types import Track, Via, ViaType
    from kipy.geometry import Vector2
    b = connection(source)
    raw = b.get_as_string()
    request = dict(source=str(source), before=raw, plan=plan, limits=limits)
    preflight = worker(request)
    nets = {n.name:n for n in b.get_nets()}
    net = nets[plan["net"]]
    create = []
    for line in plan["add"]:
        layer = b.get_layer_by_name(preflight["layers"][str(line["layer"])])
        for a,c in zip(line["points"],line["points"][1:]):
            track = Track()
            track.net, track.layer, track.width = net, layer, line["width"]
            track.start, track.end = Vector2.from_xy(*a),Vector2.from_xy(*c)
            create.append(track)
    for spec in plan.get("vias", []):
        via = Via()
        via.type,via.net = ViaType.VT_THROUGH,net
        via.position = Vector2.from_xy(*spec["at"])
        via.diameter,via.drill_diameter = spec["diameter"],spec["drill"]
        create.append(via)
    receipt = str(uuid.uuid4())
    RECEIPTS.mkdir(parents=True,exist_ok=True)
    require(b.get_as_string() == raw, "Board changed during review")
    journal = RECEIPTS/(receipt+".json")
    commit = b.begin_commit()
    try:
        created = b.create_items(create)
        ids = [t.id.value for t in created]
        require(len(set(ids)) == len(create) and all(ids), "Incomplete IPC result")
        entry = dict(ids=ids,source=str(source),before=sha(raw),after=None)
        with journal.open("x", encoding="utf-8") as handle:
            json.dump(entry, handle)
        b.push_commit(commit, "Toolkit: reviewed additive repair")
    except Exception:
        b.drop_commit(commit)
        raise
    try:
        changed = b.get_as_string()
    except Exception as exc:
        raise RuntimeError(f"IPC commit sent. Cannot verify live state. Inspect journal {receipt}") from exc
    entry["after"] = sha(changed)
    try:
        updated = journal.with_suffix(".tmp")
        updated.write_text(json.dumps(entry),encoding="utf-8")
        updated.replace(journal)
        post = worker(dict(request,after=changed,baseline=preflight["baseline"]))
        require(sha(b.get_as_string()) == entry["after"], "Concurrent edit during live verification")
    except Exception:
        try:
            remove(b,ids,entry["before"],entry["after"])
        except Exception as exc:
            raise RuntimeError(f"Live rollback unverified. Inspect journal {receipt}") from exc
        raise
    return dict(status="applied", receipt=receipt, verified=True, **post["summary"])


if __name__ == "__main__":
    data = json.load(sys.stdin)
    if "--verify" in sys.argv:
        print(json.dumps(verify(data)))
    else:
        require(data.get("confirm") is True,"Live changes require explicit confirmation")
        source = Path(data["source"]).resolve(strict=True)
        if data.get("rollback"):
            result = rollback(source,data["rollback"])
        else:
            result = apply_candidate(source,data["plan"],data["limits"])
        print(json.dumps(result))
