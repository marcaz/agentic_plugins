"""Standalone real-OCCT / Build123d regression harness for GemCAD cad_checks.

Run with an OpenCASCADE / Build123d Python runtime (e.g.
`~/.gemini/gemcad_cad_venv/bin/python real_occt_smoke.py`) to exercise real
STEP B-Rep parsing, DFM ray-casting, sheet-metal bend/gauge checks, `model_db`
snapshot diffing, 3D B-Rep visual diffing, and fastener audits with zero mocks.
"""

from __future__ import annotations

import json
import math
import os
import pathlib
import struct
import sys
import tempfile
import traceback
from typing import Any, Callable


def _bootstrap_imports() -> None:
  cad_checks_dir = pathlib.Path(__file__).resolve().parent
  gemcad_dir = cad_checks_dir.parent
  if str(gemcad_dir) not in sys.path:
    sys.path.insert(0, str(gemcad_dir))
  os.environ.setdefault("GEMCAD_OPENSOURCE_PYTHON", sys.executable)


def _export_step(b3d: Any, shape: Any, path: str) -> str:
  b3d.export_step(shape, path)
  return path


def _tessellate_b3d(
    shape: Any, name: str, defl: float = 0.05
) -> dict[str, Any]:
  verts, tris = shape.tessellate(defl)
  return {
      "name": name,
      "vertices": [(float(v.X), float(v.Y), float(v.Z)) for v in verts],
      "triangles": [(int(t[0]), int(t[1]), int(t[2])) for t in tris],
  }


def run_suite() -> int:
  """Executes all real-OCCT / Build123d regression cases and returns exit code."""
  _bootstrap_imports()
  # pylint: disable=g-import-not-at-top
  import build123d as b3d  # type: ignore[import-not-found]
  from cad_checks import brep_features  # type: ignore[import-not-found]
  from cad_checks import fasteners  # type: ignore[import-not-found]
  from cad_checks import fea_trust  # type: ignore[import-not-found]
  from cad_checks import occt_cache  # type: ignore[import-not-found]
  from cad_checks import visual_diff  # type: ignore[import-not-found]
  import model_db  # type: ignore[import-not-found]
  import step_checker  # type: ignore[import-not-found]
  # pylint: enable=g-import-not-at-top

  results: list[tuple[str, bool, str]] = []

  def _check(name: str, fn: Callable[[], str]) -> None:
    try:
      msg = fn()
      results.append((name, True, msg))
      print(f"  [PASS] {name}: {msg}")
    except Exception as exc:  # pylint: disable=broad-exception-caught
      tb = traceback.format_exc().splitlines()[-3:]
      results.append((name, False, f"{exc} | {' / '.join(tb)}"))
      print(f"  [FAIL] {name}: {exc}")

  with tempfile.TemporaryDirectory(prefix="gemcad_real_occt_") as tmp:

    def t_sm_plate() -> str:
      p = _export_step(b3d, b3d.Box(30, 30, 2), os.path.join(tmp, "plate.step"))
      r = step_checker.check_step_file(
          p, checks=["dfm"], process="sheet_metal", material="5052"
      )
      assert r["passed"], r.get("findings")
      return "passed=True"

    def t_sm_cube() -> str:
      p = _export_step(b3d, b3d.Box(4, 4, 4), os.path.join(tmp, "cube.step"))
      r = step_checker.check_step_file(
          p, checks=["dfm"], process="sheet_metal", material="5052"
      )
      assert not r["passed"], r
      return f"findings={[f.get('check') for f in r.get('findings', [])]}"

    def t_sm_sharp_bend() -> str:
      align = (b3d.Align.MIN, b3d.Align.MIN, b3d.Align.MIN)
      l_brk = b3d.Box(30, 20, 2, align=align) + b3d.Box(2, 20, 20, align=align)
      p = _export_step(b3d, l_brk, os.path.join(tmp, "sharp_l.step"))
      r = step_checker.check_step_file(
          p, checks=["dfm"], process="sheet_metal", material="5052"
      )
      checks = [f.get("check") for f in r.get("findings", [])]
      assert not r["passed"] and "dfm_sheet_metal_bend_radius" in checks, checks
      return f"checks={checks}"

    def t_sm_good_bend() -> str:
      pts = [(0, 0), (30, 0), (30, 2), (2, 2), (2, 20), (0, 20)]
      with b3d.BuildPart() as bp:
        with b3d.BuildSketch(b3d.Plane.XZ):
          with b3d.BuildLine():
            b3d.Polyline(*pts, close=True)
          b3d.make_face()
        b3d.extrude(amount=20)
        inner_e = [
            e
            for e in bp.edges()
            if abs(e.center().X - 2.0) < 0.05 and abs(e.center().Z - 2.0) < 0.05
        ]
        outer_e = [
            e
            for e in bp.edges()
            if abs(e.center().X - 0.0) < 0.05 and abs(e.center().Z - 0.0) < 0.05
        ]
        b3d.fillet(inner_e, 2.5)
        b3d.fillet(outer_e, 4.5)
      p = _export_step(b3d, bp.part, os.path.join(tmp, "good_l.step"))
      r = step_checker.check_step_file(
          p, checks=["dfm"], process="sheet_metal", material="5052"
      )
      bend_errs = [
          f
          for f in r.get("findings", [])
          if f.get("check") == "dfm_sheet_metal_bend_radius"
      ]
      assert not bend_errs, bend_errs
      return f"passed={r['passed']}"

    def t_gen_max_wall_and_cnc_empty() -> str:
      p4 = _export_step(b3d, b3d.Box(20, 20, 4), os.path.join(tmp, "b4.step"))
      r4 = step_checker.check_step_file(p4, checks=["dfm"], max_wall_mm=2.0)
      assert not r4["passed"], r4
      p1 = _export_step(b3d, b3d.Box(20, 20, 1.0), os.path.join(tmp, "b1.step"))
      r1 = step_checker.check_step_file(
          p1, checks=["dfm"], process="cnc", material=""
      )
      assert not r1["passed"], r1
      return "max_wall=caught, cnc_empty_1mm=caught"

    def t_model_db_real() -> str:
      solids = []
      for i in range(21):
        c = b3d.Pos(i * 15.0, 0, 0) * b3d.Torus(4.0, 1.0)
        c.label = f"Torus_{i}"
        solids.append(c)
      p21 = _export_step(
          b3d, b3d.Compound(children=solids), os.path.join(tmp, "asm21.step")
      )
      snap21 = model_db.extract_step_to_snapshot(p21, detail_level="summary")
      assert snap21 and len(snap21["bodies"]) == 21
      b0 = snap21["bodies"][0]["bounding_box_mm"]
      dz = b0[1][2] - b0[0][2]
      assert 1.8 <= dz <= 2.2, f"Torus Z bbox inflated: {dz}"

      c30 = b3d.Cone(
          5.0,
          2.0,
          5.0 / math.tan(math.radians(30)) - 2.0 / math.tan(math.radians(30)),
      )
      c45 = b3d.Cone(5.0, 2.0, 3.0)
      s_c1 = model_db.extract_step_to_snapshot(
          _export_step(b3d, c30, os.path.join(tmp, "c30.step")),
          detail_level="faces",
      )
      s_c2 = model_db.extract_step_to_snapshot(
          _export_step(b3d, c45, os.path.join(tmp, "c45.step")),
          detail_level="faces",
      )
      id_c1, _ = brep_features.stable_id_from_face_row(
          [f for f in s_c1["faces"] if f["surf_type"] == "cone"][0]
      )
      id_c2, _ = brep_features.stable_id_from_face_row(
          [f for f in s_c2["faces"] if f["surf_type"] == "cone"][0]
      )
      assert id_c1 != id_c2, f"Coaxial cones collided: {id_c1}"

      # Tilted cylinder origin-slide invariance on real STEP.
      tilt = b3d.Rot(37, 23, 0)
      cyl_a = tilt * b3d.Cylinder(4.0, 20.0)
      cyl_b = tilt * (b3d.Pos(0, 0, 7.5) * b3d.Cylinder(4.0, 20.0))
      sc_a = model_db.extract_step_to_snapshot(
          _export_step(b3d, cyl_a, os.path.join(tmp, "tc_a.step")),
          detail_level="faces",
      )
      sc_b = model_db.extract_step_to_snapshot(
          _export_step(b3d, cyl_b, os.path.join(tmp, "tc_b.step")),
          detail_level="faces",
      )
      cid_a, _ = brep_features.stable_id_from_face_row(
          [f for f in sc_a["faces"] if f["surf_type"] == "cylinder"][0]
      )
      cid_b, _ = brep_features.stable_id_from_face_row(
          [f for f in sc_b["faces"] if f["surf_type"] == "cylinder"][0]
      )
      assert cid_a == cid_b, f"Tilted cylinder drifted: {cid_a} vs {cid_b}"

      plate = b3d.Box(30, 20, 4) - b3d.Pos(8, 0, 0) * b3d.Cylinder(2.5, 10)
      plate.label = "Plate"
      plate45 = b3d.Rot(0, 0, 45) * plate
      plate45.label = "Plate"
      plate180 = b3d.Rot(0, 0, 180) * plate
      plate180.label = "Plate"
      p_plate = os.path.join(tmp, "plate_rot.step")
      store = model_db.ModelDbStore(base_dir=os.path.join(tmp, "mdb"))
      try:
        _export_step(b3d, plate, p_plate)
        store.write_snapshot(
            "c1",
            "opensource",
            model_db.extract_step_to_snapshot(p_plate, detail_level="faces"),
        )
        store.pin_baseline("c1", adapter="opensource")
        _export_step(b3d, plate45, p_plate)
        store.write_snapshot(
            "c1",
            "opensource",
            model_db.extract_step_to_snapshot(p_plate, detail_level="faces"),
        )
        d45 = store.diff_last_revision("c1", adapter="opensource")
        assert d45["parts"][0]["state"] == "moved", d45
        _export_step(b3d, plate180, p_plate)
        store.write_snapshot(
            "c1",
            "opensource",
            model_db.extract_step_to_snapshot(p_plate, detail_level="faces"),
        )
        d180 = store.diff_last_revision("c1", adapter="opensource")
        assert d180["parts"][0]["state"] == "moved", d180
      finally:
        store.close_all()
      return f"dz={dz:.2f}mm, cones={id_c1}/{id_c2}, tilted={cid_a}, rot=moved"

    def t_visual_diff_real() -> str:
      plate = (
          b3d.Box(40, 40, 5)
          - b3d.Pos(10, 0, 0) * b3d.Cylinder(2.5, 10)
          - b3d.Pos(-10, 0, 0) * b3d.Cylinder(2.5, 10)
      )
      helper = b3d.Pos(100, 0, 0) * b3d.Box(5, 5, 5)
      pa = _export_step(
          b3d,
          b3d.Compound(children=[plate, helper]),
          os.path.join(tmp, "ra.step"),
      )
      pb = _export_step(
          b3d,
          b3d.Compound(children=[b3d.Rot(0, 0, 90) * plate, helper]),
          os.path.join(tmp, "rb.step"),
      )
      r90 = visual_diff.run_step_visual_diff(pa, pb, include_meshes=True)
      assert r90["ok"] and r90["has_diff"] and r90["added_volume_mm3"] > 150.0

      base = b3d.Box(10, 10, 10)
      boss = base + b3d.Pos(0, 0, 5.025) * b3d.Box(0.5, 0.2, 0.05)
      rm = visual_diff.run_step_visual_diff(
          _export_step(b3d, base, os.path.join(tmp, "ma.step")),
          _export_step(b3d, boss, os.path.join(tmp, "mb.step")),
          include_meshes=True,
          min_significant_volume_mm3=1e-4,
      )
      assert rm["ok"] and rm["has_diff"] and rm["added_mesh"] is not None
      assert "+0.0 mm" not in rm["diff_summary"]

      rs = visual_diff.run_step_visual_diff(
          _export_step(
              b3d, b3d.Face.make_rect(20, 20), os.path.join(tmp, "sa.step")
          ),
          _export_step(
              b3d, b3d.Face.make_rect(30, 20), os.path.join(tmp, "sb.step")
          ),
          include_meshes=True,
      )
      assert rs["ok"] and rs["has_diff"]

      housing = b3d.Box(20, 20, 10)
      brk_a = b3d.Pos(15, 0, 0) * b3d.Box(10, 10, 10)
      brk_b = brk_a + b3d.Pos(15, 0, 5.5) * b3d.Box(1, 1, 1)
      rov = visual_diff.run_step_visual_diff(
          _export_step(
              b3d,
              b3d.Compound(children=[housing, brk_a]),
              os.path.join(tmp, "oa.step"),
          ),
          _export_step(
              b3d,
              b3d.Compound(children=[housing, brk_b]),
              os.path.join(tmp, "ob.step"),
          ),
          include_meshes=False,
      )
      assert rov["ok"] and abs(rov["added_volume_mm3"] - 1.0) < 0.05
      return (
          f"rot90={r90['added_volume_mm3']:.1f},"
          f" micro={rm['added_volume_mm3']},"
          f" overlap={rov['added_volume_mm3']:.2f}"
      )

    def t_fasteners_and_fea() -> str:
      lid = b3d.Pos(0, 0, 12) * b3d.Box(40, 40, 4) - b3d.Pos(
          0, 0, 12
      ) * b3d.Cylinder(1.7, 10)
      base = b3d.Pos(0, 0, 5) * b3d.Box(40, 40, 10) - b3d.Pos(
          0, 0, 5
      ) * b3d.Cylinder(1.5, 12)
      screw = b3d.Pos(0, 0, 11) * b3d.Cylinder(1.5, 12) + b3d.Pos(
          0, 0, 15.5
      ) * b3d.Cylinder(2.7, 3)
      back = b3d.Pos(0, 0, 5) * b3d.Box(40, 40, 10)
      meshes = [
          _tessellate_b3d(lid, "lid"),
          _tessellate_b3d(base, "base"),
          _tessellate_b3d(screw, "screw_m3"),
          _tessellate_b3d(back, "backplate"),
      ]
      r_ok = fasteners.audit_fasteners_on_meshes(
          [{
              "id": "M3_1",
              "part": "screw_m3",
              "source_part": "lid",
              "target_part": "base",
              "origin_mm": [0, 0, 10],
              "axis": [0, 0, -1],
              "nominal_dia_mm": 3.0,
          }],
          meshes,
      )
      assert r_ok["passed"], r_ok
      potting = b3d.Pos(0, 0, 40) * b3d.Box(120, 120, 100)
      r_buried = fasteners.audit_fasteners_on_meshes(
          [{
              "id": "M3_buried",
              "source_part": "lid",
              "target_part": "base",
              "origin_mm": [0, 0, 10],
              "axis": [0, 0, -1],
              "nominal_dia_mm": 3.0,
          }],
          meshes + [_tessellate_b3d(potting, "potting")],
      )
      assert not r_buried["passed"]
      r_neg = fea_trust.evaluate_fea_trust(
          solver="calculix",
          peak_z_stress_mpa=1.0,
          peak_shear_xz_mpa=-15.0,
          z_allowable_mpa=10.0,
          xz_allowable_mpa=10.0,
      )
      assert r_neg["trust_status"] == "untrusted"
      return "fasteners=ok, buried=caught, fea_neg_shear=untrusted"

    def t_multi_solid_xcaf_and_contact_audit() -> str:
      base = b3d.Pos(0, 0, 5) * b3d.Box(40, 40, 10)
      base.label = "Base"
      brk_touch = b3d.Pos(0, 0, 15) * b3d.Box(20, 20, 10)
      brk_touch.label = "Bracket"
      brk_float = b3d.Pos(0, 0, 25) * b3d.Box(20, 20, 10)
      brk_float.label = "FloatingTab"
      brk_collide = b3d.Pos(0, 0, 13) * b3d.Box(20, 20, 10)
      brk_collide.label = "CollidingBracket"

      p_touch = _export_step(
          b3d,
          b3d.Compound(children=[base, brk_touch]),
          os.path.join(tmp, "asm_touch.step"),
      )
      snap = model_db.extract_step_to_snapshot(p_touch, detail_level="summary")
      assert snap is not None and len(snap["bodies"]) == 2
      names = {b["name"] for b in snap["bodies"]}
      assert {"Base", "Bracket"}.issubset(names), f"XCAF names lost: {names}"
      assert all(b.get("principal_moments") for b in snap["bodies"])

      r_touch = step_checker.check_step_file(p_touch)
      assert r_touch["passed"], r_touch.get("findings")
      assert r_touch["interference_free"] and r_touch["mechanically_connected"]

      p_collide = _export_step(
          b3d,
          b3d.Compound(children=[base, brk_collide]),
          os.path.join(tmp, "asm_collide.step"),
      )
      r_collide = step_checker.check_step_file(p_collide)
      assert not r_collide["passed"] and not r_collide["interference_free"]
      assert r_collide["failure_context"]["has_blatant_defects"]

      p_float = _export_step(
          b3d,
          b3d.Compound(children=[base, brk_float]),
          os.path.join(tmp, "asm_float.step"),
      )
      r_float = step_checker.check_step_file(p_float)
      assert not r_float["passed"] and not r_float["mechanically_connected"]

      # Declared press-fit unmet (1.0 mm air gap) must fail.
      brk_gap = b3d.Pos(0, 0, 16) * b3d.Box(20, 20, 10)
      brk_gap.label = "Pin"
      p_gap = _export_step(
          b3d,
          b3d.Compound(children=[base, brk_gap]),
          os.path.join(tmp, "asm_press_unmet.step"),
      )
      r_unmet = step_checker.check_step_file(
          p_gap,
          declared_interferences_json=json.dumps(
              [{"solid_a": 0, "solid_b": 1, "max_penetration_mm": 0.15}]
          ),
      )
      assert not r_unmet["passed"], "Unmet declared press-fit silently passed!"
      return (
          "xcaf_names=ok, touch=pass, collide=fail, float=fail,"
          " press_unmet=fail"
      )

    def t_step_to_glb_compare_manifest_packing() -> str:
      rev_a = b3d.Box(30, 30, 10)
      rev_b = (
          b3d.Box(30, 30, 10)
          - b3d.Pos(8, 0, 0) * b3d.Cylinder(3, 12)
          + b3d.Pos(-8, 0, 7) * b3d.Box(8, 8, 4)
      )
      pa = _export_step(b3d, rev_a, os.path.join(tmp, "cmp_a.step"))
      pb = _export_step(b3d, rev_b, os.path.join(tmp, "cmp_b.step"))
      diff_res = visual_diff.run_step_visual_diff(
          pa, pb, include_meshes=True, recenter=False
      )
      assert diff_res["ok"] and diff_res["has_diff"]
      blobs: dict[str, bytes] = {}

      def _put(data: bytes) -> str:
        k = f"chunk_{len(blobs)}"
        blobs[k] = data
        return k

      manifest = visual_diff.build_compare_manifest(diff_res, put_chunk=_put)
      assert (
          manifest["added_nodes"]
          and manifest["removed_nodes"]
          and manifest["unchanged_nodes"]
      )
      for key, blob in blobs.items():
        assert len(blob) >= 28, f"{key} too small"
        magic, ver, total_len = struct.unpack("<4sII", blob[:12])
        assert magic == b"glTF" and ver == 2 and total_len == len(blob), key
        jlen, jtype = struct.unpack("<I4s", blob[12:20])
        assert jtype == b"JSON"
        gltf_json = json.loads(blob[20 : 20 + jlen].decode("utf-8"))
        assert gltf_json.get("meshes") and gltf_json.get("accessors"), key
      return f"packed_glb_layers={len(blobs)}, valid_gltf2=True"

    def t_freeform_bspline_and_inverted_winding() -> str:
      # Lofted freeform solid with B-Spline faces: write_snapshot stable_id must
      # match SQLite readback with 0 spurious face diffs.
      s0 = b3d.Face.make_rect(20, 20)
      s1 = b3d.Pos(0, 0, 10) * b3d.Face(b3d.Wire.make_circle(7))
      loft = b3d.loft([s0, s1])
      loft.label = "LoftPart"
      p_loft = _export_step(b3d, loft, os.path.join(tmp, "loft.step"))
      snap1 = model_db.extract_step_to_snapshot(p_loft, detail_level="faces")
      assert snap1 is not None
      store = model_db.ModelDbStore(base_dir=os.path.join(tmp, "mdb_loft"))
      try:
        store.write_snapshot("c_loft", "opensource", snap1)
        store.pin_baseline("c_loft", adapter="opensource")
        store.write_snapshot("c_loft", "opensource", snap1)
        diff = store.diff_last_revision("c_loft", adapter="opensource")
        fdiff = diff.get("face_diff") or {}
        assert not fdiff.get("added_face_ids") and not fdiff.get(
            "removed_face_ids"
        ), fdiff
      finally:
        store.close_all()

      # Inverted-winding tessellation must fail DFM wall check with low coverage.
      from cad_checks import dfm  # type: ignore[import-not-found]

      mesh = _tessellate_b3d(b3d.Box(20, 20, 4), "inverted_box")
      inv_tris = [(a, c, b) for (a, b, c) in mesh["triangles"]]
      inv_rep = dfm.evaluate_mesh_dfm(
          mesh["vertices"], inv_tris, process="cnc", material="6061"
      )
      assert not inv_rep[
          "passed"
      ], f"Inverted-winding mesh passed DFM: {inv_rep}"
      return (
          f"bspline_faces={len(snap1['faces'])}, face_diff=0,"
          " inverted_dfm=caught"
      )

    def t_clamped_sandwich_and_m3_flange() -> str:
      lid = b3d.Pos(0, 0, 16) * b3d.Box(40, 40, 4) - b3d.Pos(
          0, 0, 16
      ) * b3d.Cylinder(1.7, 10)
      spacer = b3d.Pos(0, 0, 12) * b3d.Box(40, 40, 4) - b3d.Pos(
          0, 0, 12
      ) * b3d.Cylinder(1.7, 10)
      base = b3d.Pos(0, 0, 5) * b3d.Box(40, 40, 10) - b3d.Pos(
          0, 0, 5
      ) * b3d.Cylinder(1.5, 12)
      r_sand = fasteners.audit_fasteners_on_meshes(
          [{
              "id": "M3_sandwich",
              "source_part": "lid",
              "target_part": "base",
              "origin_mm": [0, 0, 14],
              "axis": [0, 0, -1],
              "nominal_dia_mm": 3.0,
          }],
          [
              _tessellate_b3d(lid, "lid"),
              _tessellate_b3d(spacer, "spacer"),
              _tessellate_b3d(base, "base"),
          ],
      )
      assert r_sand["passed"], r_sand

      # Valid 12 mm M3 flange must pass (15.0 mm allowance).
      flange = b3d.Pos(0, 0, 16) * b3d.Box(40, 40, 12) - b3d.Pos(
          0, 0, 16
      ) * b3d.Cylinder(1.7, 14)
      r_flange = fasteners.audit_fasteners_on_meshes(
          [{
              "id": "M3_12mm_flange",
              "source_part": "flange",
              "target_part": "base",
              "origin_mm": [0, 0, 10],
              "axis": [0, 0, -1],
              "nominal_dia_mm": 3.0,
          }],
          [_tessellate_b3d(flange, "flange"), _tessellate_b3d(base, "base")],
      )
      assert r_flange["passed"], r_flange
      return "sandwich=pass, m3_12mm_flange=pass"

    def t_shared_brep_cache_cross_tool_and_corrupt_recovery() -> str:
      cache_dir = os.path.join(tmp, "shared_brep_cache")
      os.makedirs(cache_dir, exist_ok=True)
      prev_env = os.environ.get("GEMCAD_BREP_CACHE_DIR")
      os.environ["GEMCAD_BREP_CACHE_DIR"] = cache_dir
      try:
        a = b3d.Box(30, 20, 10)
        a.label = "CacheBase"
        b = b3d.Pos(0, 0, 10) * b3d.Box(20, 15, 10)
        b.label = "CacheCap"
        assy = b3d.Compound(label="CacheAssy", children=[a, b])
        step_p = os.path.join(tmp, "cached_assy.step")
        b3d.export_step(assy, step_p)

        # 1. model_db populates the shared .brep cache on cold read.
        snap = model_db.extract_step_to_snapshot(step_p, detail_level="summary")
        assert snap is not None and len(snap["bodies"]) == 2, snap
        cache_key = occt_cache.compute_step_cache_key(step_p)
        brep_file = os.path.join(cache_dir, f"{cache_key}.brep")
        assert os.path.isfile(brep_file), os.listdir(cache_dir)

        # 2. step_checker hits the exact .brep written by model_db.
        res_hit = step_checker.check_step_file(step_p, timeout_s=30.0)
        assert res_hit["ok"] and res_hit["passed"], res_hit
        assert res_hit.get("cache_hit") is True, res_hit

        # 3. Corrupt cache recovers cleanly without failing.
        pathlib.Path(brep_file).write_bytes(b"CORRUPT_BREP_BYTES")
        res_recover = step_checker.check_step_file(step_p, timeout_s=30.0)
        assert res_recover["ok"] and res_recover["passed"], res_recover
        assert res_recover.get("cache_hit") is False, res_recover
        return "model_db->step_checker hit=True, corrupt_recovery=ok"
      finally:
        if prev_env is None:
          os.environ.pop("GEMCAD_BREP_CACHE_DIR", None)
        else:
          os.environ["GEMCAD_BREP_CACHE_DIR"] = prev_env

    def t_adaptive_dense_nurbs_bbox() -> str:
      # Build a >200-face curved perforated plate (19x11 array of holes -> >210 faces).
      plate = b3d.Box(120, 60, 4)
      holes = []
      for ix in range(-9, 10):
        for iy in range(-5, 6):
          holes.append(b3d.Pos(ix * 5.5, iy * 4.5, 0) * b3d.Cylinder(1.2, 6))
      dense = plate - b3d.Compound(children=holes)
      ns: dict[str, Any] = {"os": os}
      exec(occt_cache.OCCT_CACHE_AND_BBOX_HELPERS_SRC, ns)  # pylint: disable=exec-used
      f_cnt = ns["_occt_count_faces_bounded"](dense.wrapped, 250)
      assert f_cnt > 200, f"expected >200 faces, got {f_cnt}"
      box = ns["_occt_tight_bbox"](dense.wrapped, face_count=f_cnt)
      x0, y0, z0, x1, y1, z1 = ns["occt_box_bounds"](box)
      assert abs((x1 - x0) - 120.0) < 0.25, (x0, x1)
      assert abs((y1 - y0) - 60.0) < 0.25, (y0, y1)
      assert abs((z1 - z0) - 4.0) < 0.25, (z0, z1)
      return f"faces>{200} dims=({x1-x0:.2f},{y1-y0:.2f},{z1-z0:.2f})"

    _check("sheet_metal_30x30x2_plate", t_sm_plate)
    _check("sheet_metal_4x4x4_cube", t_sm_cube)
    _check("sheet_metal_sharp_0mm_bend", t_sm_sharp_bend)
    _check("sheet_metal_good_2.5mm_bend", t_sm_good_bend)
    _check("general_max_wall_and_cnc_empty", t_gen_max_wall_and_cnc_empty)
    _check("model_db_nurbs_cones_tilted_rot", t_model_db_real)
    _check("visual_diff_rot90_micro_shell_overlap", t_visual_diff_real)
    _check("fasteners_and_fea_trust", t_fasteners_and_fea)
    _check(
        "multi_solid_xcaf_and_contact_audit",
        t_multi_solid_xcaf_and_contact_audit,
    )
    _check(
        "step_to_glb_compare_manifest_packing",
        t_step_to_glb_compare_manifest_packing,
    )
    _check(
        "freeform_bspline_and_inverted_winding",
        t_freeform_bspline_and_inverted_winding,
    )
    _check("clamped_sandwich_and_m3_flange", t_clamped_sandwich_and_m3_flange)
    _check(
        "shared_brep_cache_cross_tool_and_corrupt_recovery",
        t_shared_brep_cache_cross_tool_and_corrupt_recovery,
    )
    _check("adaptive_dense_nurbs_bbox", t_adaptive_dense_nurbs_bbox)

  passed = sum(1 for _, ok, _ in results if ok)
  print(f"\nREAL OCCT SMOKE SUITE: {passed}/{len(results)} PASSED")
  return 0 if passed == len(results) else 1


if __name__ == "__main__":
  sys.exit(run_suite())
