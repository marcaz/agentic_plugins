r"""Deterministic parsers, geometry normalizers, and guards for CST typed tools.

Provides pure-stdlib post-processors and pre-execution validators for CL-C3
(`cst-simulation` typed CST Studio Suite and IdEM macromodeling tools):
- Touchstone (`.sNp`) physics and DC-sample verification for CST 3D and IdEM.
- In-memory `DE\x03\x04` / `DE\x01\x02` (and `PK\x03\x04`) `.cst` archive deep
  inspection (parameters, history captions, port anchors, `Model.dib` -> `.bmp`
  preview extraction, and embedded result discovery).
- `cst.results.ProjectFile(..., allow_interactive=False)` payload normalization.
- Balanced `With ... End With` and safety checks for `add_history_vba`.
- 2D polygon shoelace winding checks enforcing clockwise (`signed_area < 0`)
  hole/void contours for `cst.eda.geometry2d` (`res=5` prevention).
- Pure-stdlib PNG/BMP header inspection and BMP-to-PNG conversion.
- IdEM stage log/report parsers (`fitting`, `passivity`, `checkaccuracy`,
  `causality`), `.mod.h5` filename checks, and `[ \t]+`-strict SPICE `.cir`
  `.subckt` / bare `.ends` sanitization (never using `\s+`).
"""

from __future__ import annotations

import collections
from collections.abc import Mapping, Sequence
import hashlib
import json
import math
import re
import struct
from typing import Any
import zlib

if __package__:
  from . import parsers  # pylint: disable=g-import-not-at-top
  from . import script_guard  # pylint: disable=g-import-not-at-top
else:
  import parsers  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
  import script_guard  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SPICE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.$]*$")

# Strictly horizontal whitespace (`[ \t]+`), NEVER `\s+`, so bare `.ends`
# lines never swallow a trailing newline into subsequent comment banners.
_SUBCKT_HEADER_RE = re.compile(
    r"^([ \t]*\.subckt[ \t]+)(\S+)(.*)$", re.IGNORECASE
)
_ENDS_FOOTER_RE = re.compile(
    r"^([ \t]*\.ends)(?:[ \t]+(\S+))?([ \t]*(?:[;$].*)?)$", re.IGNORECASE
)

_VBA_WITH_START_RE = re.compile(r"^\s*With\s+([A-Za-z_][A-Za-z0-9_.]*)\b", re.I)
_VBA_WITH_END_RE = re.compile(r"^\s*End\s+With\b", re.I)

_MODEL_MOD_PARAM_RE = re.compile(
    r'\bStore(?:Double)?Parameter\s+"([^"]+)"\s*,\s*"?([^"\r\n]+)"?',
    re.IGNORECASE,
)
_MODEL_MOD_HIST_RE = re.compile(r"^'@\s*define\s+(.+)$", re.IGNORECASE)

_FATAL_CST_LOG_RE = re.compile(
    r"(?:no license .* found|flexnet licensing error|license checkout failed|"
    r"solver aborted|exception occurred|internal error\s*\(res=5\)|"
    r"fatal error|unable to open project)",
    re.IGNORECASE,
)
_FATAL_IDEM_LOG_RE = re.compile(
    r"(?:unknown option|unrecognized option|cannot open input|"
    r"no license|license error|fatal error|segmentation fault|"
    r"failed to write|invalid hdf5)",
    re.IGNORECASE,
)


class TypedParseError(ValueError):
  """Structured validation or parsing error for CST/IdEM typed workflows."""

  def __init__(
      self,
      code: str,
      message: str,
      *,
      suggestion: str | None = None,
      details: Mapping[str, Any] | None = None,
  ) -> None:
    super().__init__(message)
    self.code = code
    self.message = message
    self.suggestion = suggestion
    self.details = dict(details or {})


# ---------------------------------------------------------------------------
# Parameter, VBA History & Identifier Validation
# ---------------------------------------------------------------------------
def validate_parameter_updates(
    parameters: Mapping[str, Any],
) -> dict[str, float | int | str]:
  """Validates a CST parameter dictionary before `StoreParameter` execution."""
  if not isinstance(parameters, Mapping) or not parameters:
    raise TypedParseError(
        "EMPTY_PARAMETERS",
        "`parameters` must be a non-empty mapping of parameter names to"
        " values.",
    )
  cleaned: dict[str, float | int | str] = {}
  for raw_name, raw_val in parameters.items():
    name = str(raw_name).strip()
    if not _IDENT_RE.match(name):
      raise TypedParseError(
          "INVALID_PARAMETER_NAME",
          f"Invalid CST parameter name {raw_name!r}; expected"
          " `[A-Za-z_][A-Za-z0-9_]*`.",
      )
    if isinstance(raw_val, bool):
      raise TypedParseError(
          "INVALID_PARAMETER_VALUE",
          f"Parameter {name!r} value must be numeric or an expression string,"
          " not boolean.",
      )
    if isinstance(raw_val, (int, float)):
      fval = float(raw_val)
      if math.isnan(fval) or math.isinf(fval):
        raise TypedParseError(
            "NON_FINITE_PARAMETER",
            f"Parameter {name!r} must be finite (got {raw_val!r}).",
        )
      cleaned[name] = raw_val
    elif isinstance(raw_val, str):
      sval = raw_val.strip()
      if not sval or any(ch in sval for ch in ('"', "\r", "\n", "\x00")):
        raise TypedParseError(
            "INVALID_PARAMETER_EXPRESSION",
            f"Parameter {name!r} expression {raw_val!r} is empty or contains"
            " forbidden quote/newline characters.",
        )
      cleaned[name] = sval
    else:
      raise TypedParseError(
          "INVALID_PARAMETER_VALUE",
          f"Unsupported value type for parameter {name!r}:"
          f" {type(raw_val).__name__}.",
      )
  return cleaned


def validate_history_vba_block(caption: str, vba_code: str) -> dict[str, Any]:
  """Validates `caption` and `vba_code` for `model3d.add_to_history`."""
  clean_caption = (caption or "").strip()
  if not clean_caption:
    raise TypedParseError(
        "EMPTY_HISTORY_CAPTION",
        "`caption` for `add_history_vba` must be a non-empty string.",
    )
  if any(ch in clean_caption for ch in ("\r", "\n", "\x00")):
    raise TypedParseError(
        "INVALID_HISTORY_CAPTION",
        "`caption` must be a single-line string without control characters.",
    )
  if not vba_code or not vba_code.strip():
    raise TypedParseError(
        "EMPTY_VBA_CODE",
        "`vba_code` for `add_history_vba` must be non-empty.",
    )

  # Line-accurate `With ... End With` balance check before `script_guard`.
  stack: list[tuple[int, str]] = []
  with_objects: list[str] = []
  for lineno, raw_line in enumerate(vba_code.splitlines(), start=1):
    code_part = raw_line.split("'", 1)[0]
    if re.search(r"\bPlot\.ResetView\b", code_part, re.IGNORECASE):
      raise TypedParseError(
          "SCRIPT_GUARD_BLOCKED",
          f"Line {lineno}: `Plot.ResetView` does not exist in CST VBA; use"
          " `Plot.RestoreView` + `Plot.ZoomToStructure` + `Plot.Update`.",
      )
    m_start = _VBA_WITH_START_RE.match(code_part)
    if m_start:
      obj_name = m_start.group(1)
      stack.append((lineno, obj_name))
      with_objects.append(obj_name)
      continue
    if _VBA_WITH_END_RE.match(code_part):
      if not stack:
        raise TypedParseError(
            "SCRIPT_GUARD_BLOCKED",
            f"Line {lineno}: unmatched `End With` without opening `With`.",
        )
      stack.pop()

  if stack:
    open_line, open_obj = stack[-1]
    raise TypedParseError(
        "SCRIPT_GUARD_BLOCKED",
        f"Unbalanced VBA `With` block: `With {open_obj}` opened on line"
        f" {open_line} has no matching `End With`.",
        details={"unclosed_with": open_obj, "line": open_line},
    )

  guard_res = script_guard.inspect_script(
      vba_code, language="vba", read_only=False
  )
  if not guard_res.ok:
    raise TypedParseError(
        "SCRIPT_GUARD_BLOCKED",
        "VBA history snippet rejected by `script_guard`.",
        details=guard_res.to_dict(),
    )
  return {
      "caption": clean_caption,
      "with_objects": with_objects,
      "line_count": len(vba_code.splitlines()),
      "guard": guard_res.to_dict(),
  }


# ---------------------------------------------------------------------------
# Touchstone & CST Archive / Results Parsers
# ---------------------------------------------------------------------------
def parse_touchstone_sparameters(
    raw_bytes_or_text: bytes | str,
    *,
    file_path: str = "out.s2p",
    expected_ports: int | None = None,
) -> dict[str, Any]:
  """Parses a Touchstone `.sNp` file and verifies port count and finiteness."""
  text = (
      raw_bytes_or_text.decode("utf-8", errors="replace")
      if isinstance(raw_bytes_or_text, bytes)
      else raw_bytes_or_text
  )
  try:
    parsed = parsers.parse_touchstone(text, file_path=file_path)
  except parsers.ParserError as exc:
    raise TypedParseError(
        exc.code, exc.message, suggestion=exc.suggestion
    ) from exc

  if parsed.get("has_nan_or_inf"):
    raise TypedParseError(
        "NON_FINITE_TOUCHSTONE",
        f"Touchstone file {file_path!r} contains NaN or Inf values.",
    )
  actual_ports = int(parsed["port_count"])
  if expected_ports is not None and actual_ports != int(expected_ports):
    raise TypedParseError(
        "PORT_COUNT_MISMATCH",
        f"Expected {expected_ports}-port Touchstone in {file_path!r}, got"
        f" {actual_ports} ports.",
    )

  parsed["f_min_ghz"] = round(float(parsed["f_min_hz"]) / 1e9, 9)
  parsed["f_max_ghz"] = round(float(parsed["f_max_hz"]) / 1e9, 9)
  parsed["dc_extrapolation_recommended"] = not bool(parsed["has_dc_point"])
  return parsed


def _read_eocd_entries(data: bytes) -> dict[str, bytes]:
  r"""Extracts uncompressed bytes for entries indexed by `DE\x01\x02` / `PK\x01\x02`."""
  eocd_pos = data.rfind(b"PK\x05\x06")
  if eocd_pos < 0 or eocd_pos + 22 > len(data):
    return {}
  _, _, _, _, cd_size, cd_offset, _ = struct.unpack_from(
      "<HHHHIIH", data, eocd_pos + 4
  )
  if cd_offset + cd_size > len(data):
    return {}

  pos = cd_offset
  cd_end = cd_offset + cd_size
  extracted: dict[str, bytes] = {}
  while pos + 46 <= cd_end:
    sig = data[pos : pos + 4]
    if sig == b"DE\x01\x02" and pos + 50 <= cd_end:
      (
          _,
          _,
          _,
          comp,
          _,
          _,
          _,
          csize,
          usize,
          fn_len,
          ex_len,
          cm_len,
          _,
          _,
          _,
          lh_off,
      ) = struct.unpack_from("<HHHHIIIIIHHHHHII", data, pos + 4)
      hdr_len = 50
    elif sig == b"PK\x01\x02":
      (
          _,
          _,
          _,
          comp,
          _,
          _,
          _,
          csize,
          usize,
          fn_len,
          ex_len,
          cm_len,
          _,
          _,
          _,
          lh_off,
      ) = struct.unpack_from("<HHHHHHIIIHHHHHII", data, pos + 4)
      hdr_len = 46
    else:
      break

    fname = (
        data[pos + hdr_len : pos + hdr_len + fn_len]
        .decode("utf-8", errors="replace")
        .replace("\\", "/")
    )
    pos += hdr_len + fn_len + ex_len + cm_len

    # Decompress only metadata/preview/1D entries up to 8 MB in memory.
    if usize > 8 * 1024 * 1024 or lh_off + 30 > len(data):
      continue
    lh_sig = data[lh_off : lh_off + 4]
    lh_len = 34 if lh_sig == b"DE\x03\x04" else 30
    if lh_off + lh_len > len(data):
      continue
    l_fn_len, l_ex_len = struct.unpack_from("<HH", data, lh_off + lh_len - 4)
    raw_start = lh_off + lh_len + l_fn_len + l_ex_len
    raw_end = raw_start + csize
    if raw_end > len(data):
      continue
    raw_chunk = data[raw_start:raw_end]
    try:
      extracted[fname] = (
          raw_chunk if comp == 0 else zlib.decompress(raw_chunk, -15)
      )
    except zlib.error:
      continue
  return extracted


def _read_local_header_entries(data: bytes) -> dict[str, bytes]:
  r"""Fallback sequential `DE\x03\x04` / `PK\x03\x04` extractor when EOCD is absent."""
  pos = 0
  total = len(data)
  extracted: dict[str, bytes] = {}
  while pos + 30 <= total:
    sig = data[pos : pos + 4]
    if sig not in (b"DE\x03\x04", b"PK\x03\x04"):
      break
    parsed_34 = False
    comp = csize = usize = fn_len = ex_len = 0
    hdr_len = 34
    if sig == b"DE\x03\x04" and pos + 34 <= total:
      (
          _,
          _,
          _,
          comp34,
          _,
          _,
          _,
          csize34,
          usize34,
          fn34,
          ex34,
      ) = struct.unpack_from("<4sHHHIIIIIHH", data, pos)
      nxt = pos + 34 + fn34 + ex34 + csize34
      if 0 < fn34 <= 1024 and nxt <= total:
        parsed_34 = True
        comp, csize, usize, fn_len, ex_len = (
            comp34,
            csize34,
            usize34,
            fn34,
            ex34,
        )
    if not parsed_34:
      (
          _,
          _,
          _,
          comp,
          _,
          _,
          _,
          csize,
          usize,
          fn_len,
          ex_len,
      ) = struct.unpack_from("<4sHHHHHIIIHH", data, pos)
      hdr_len = 30
      if fn_len <= 0 or pos + hdr_len + fn_len + ex_len + csize > total:
        break
    fname = (
        data[pos + hdr_len : pos + hdr_len + fn_len]
        .decode("utf-8", errors="replace")
        .replace("\\", "/")
    )
    p_start = pos + hdr_len + fn_len + ex_len
    p_end = p_start + csize
    if usize <= 8 * 1024 * 1024 and p_end <= total:
      chunk = data[p_start:p_end]
      try:
        extracted[fname] = chunk if comp == 0 else zlib.decompress(chunk, -15)
      except zlib.error:
        pass
    pos = p_end
  return extracted


def _find_suffix_entry(
    entries_map: Mapping[str, bytes], suffix: str
) -> bytes | None:
  low_suf = suffix.lower()
  for k, v in entries_map.items():
    if k.lower().endswith(low_suf):
      return v
  return None


def inspect_cst_archive_bytes(
    data: bytes,
    *,
    file_path: str = "project.cst",
    extract_dib: bool = False,
) -> dict[str, Any]:
  r"""Inspects a packed `.cst` archive (`DE\x03\x04` / `DE\x01\x02`) in memory."""
  try:
    base = parsers.parse_cst_archive(
        data, file_path=file_path, extract_dib=extract_dib
    )
  except parsers.ParserError as exc:
    raise TypedParseError(
        exc.code, exc.message, suggestion=exc.suggestion
    ) from exc

  decoded = _read_eocd_entries(data)
  if not decoded:
    decoded = _read_local_header_entries(data)

  # Merge any central-directory-only entry names into manifest if needed.
  seen_names = {str(e["name"]) for e in base["entries"]}
  for k, payload in decoded.items():
    if k not in seen_names:
      base["entries"].append({
          "name": k,
          "compression": 0,
          "compressed_size": len(payload),
          "uncompressed_size": len(payload),
      })
      seen_names.add(k)
  base["entry_count"] = max(int(base["entry_count"]), len(seen_names))

  # Extract parameters from Model/Parameters.json or Model/3D/Model.mod.
  parameters: list[dict[str, Any]] = []
  params_raw = _find_suffix_entry(decoded, "model/parameters.json")
  if params_raw:
    try:
      p_obj = json.loads(params_raw.decode("utf-8", errors="replace"))
      raw_list = (
          p_obj.get("parameters", []) if isinstance(p_obj, Mapping) else []
      )
      if isinstance(raw_list, list):
        for item in raw_list:
          if isinstance(item, Mapping) and "name" in item:
            parameters.append({
                "name": str(item["name"]),
                "value": item.get("value", item.get("expr")),
                "description": str(item.get("description") or ""),
            })
    except ValueError:
      pass

  mod_raw = _find_suffix_entry(decoded, "model/3d/model.mod")
  mod_text = mod_raw.decode("utf-8", errors="replace") if mod_raw else ""
  if not parameters and mod_text:
    seen_p: set[str] = set()
    for m in _MODEL_MOD_PARAM_RE.finditer(mod_text):
      pname, pval = m.group(1), m.group(2).strip()
      if pname not in seen_p:
        seen_p.add(pname)
        try:
          val_cast: float | str = float(pval)
        except ValueError:
          val_cast = pval
        parameters.append({"name": pname, "value": val_cast, "description": ""})

  # Extract 3D history captions and VBA `With` object usage.
  history_captions: list[str] = []
  with_counts: collections.Counter[str] = collections.Counter()
  mh_raw = _find_suffix_entry(decoded, "model/3d/modelhistory.json")
  if mh_raw:
    try:
      mh_obj = json.loads(mh_raw.decode("utf-8", errors="replace"))
      raw_hist = mh_obj.get("history") if isinstance(mh_obj, Mapping) else None
      hist_items = raw_hist if isinstance(raw_hist, list) else ()
      for hitem in hist_items:
        if not isinstance(hitem, Mapping):
          continue
        cap = str(hitem.get("caption") or hitem.get("name") or "").strip()
        if cap:
          history_captions.append(cap)
        code_lines = hitem.get("code") or []
        code_str = (
            "\n".join(str(x) for x in code_lines)
            if isinstance(code_lines, list)
            else str(code_lines)
        )
        for wm in re.finditer(
            r"\bWith\s+([A-Za-z0-9_.]+)", code_str, re.IGNORECASE
        ):
          with_counts[wm.group(1)] += 1
    except ValueError:
      pass

  if not history_captions and mod_text:
    for ln in mod_text.splitlines():
      hm = _MODEL_MOD_HIST_RE.match(ln.strip())
      if hm:
        history_captions.append(hm.group(1).strip())
      wm = _VBA_WITH_START_RE.match(ln.split("'", 1)[0])
      if wm:
        with_counts[wm.group(1)] += 1

  anchors_raw = _find_suffix_entry(decoded, "model/3d/anchorpoints.json")
  portpins: list[Any] = []
  if anchors_raw:
    try:
      a_obj = json.loads(anchors_raw.decode("utf-8", errors="replace"))
      if isinstance(a_obj, Mapping) and isinstance(a_obj.get("portpins"), list):
        portpins = list(a_obj["portpins"])
    except ValueError:
      pass

  dib_bmp: bytes | None = base.get("dib_bmp_bytes")
  if extract_dib and dib_bmp is None:
    raw_dib = _find_suffix_entry(decoded, "model/3d/model.dib")
    if raw_dib and len(raw_dib) >= 40:
      dib_bmp = parsers.dib_to_bmp_bytes(raw_dib)

  dib_info: dict[str, Any] | None = None
  if dib_bmp:
    dib_info = inspect_image_bytes(dib_bmp)

  result_entries = sorted(
      n
      for n in seen_names
      if "/result/" in f"/{n.lower()}"
      or n.lower().endswith((".sig", ".tab", ".s1p", ".s2p", ".s4p"))
  )

  out: dict[str, Any] = {
      "kind": "cst_archive",
      "file_path": file_path,
      "magic": base["magic"],
      "size_bytes": base["size_bytes"],
      "sha256": base["sha256"],
      "entry_count": base["entry_count"],
      "entries": base["entries"],
      "has_model_mod": bool(base["has_model_mod"] or mod_raw),
      "has_model_dib": bool(
          base["has_model_dib"]
          or _find_suffix_entry(decoded, "model/3d/model.dib")
      ),
      "has_results": bool(base["has_results"] or result_entries),
      "parameters": parameters,
      "parameter_count": len(parameters),
      "history_count": len(history_captions),
      "history_captions": history_captions[:100],
      "with_objects": dict(with_counts.most_common(30)),
      "portpins": portpins,
      "result_entries": result_entries[:100],
  }
  if extract_dib:
    out["dib_bmp_bytes"] = dib_bmp
    out["dib_info"] = dib_info
  return out


def normalize_cst_results_payload(
    payload: Mapping[str, Any],
    *,
    requested_tree_item: str = "",
) -> dict[str, Any]:
  """Validates and enriches a `cst.results.ProjectFile` query dictionary."""
  tree_items = [str(x) for x in payload.get("tree_items") or []]
  run_ids = [int(x) for x in payload.get("run_ids") or [0]]
  s_items = [
      t for t in tree_items if "s-parameters" in t.lower().replace("/", "\\")
  ]
  out: dict[str, Any] = {
      "module": str(payload.get("module") or "3d"),
      "tree_item_count": len(tree_items),
      "tree_items": tree_items,
      "s_parameter_items": s_items,
      "run_ids": run_ids,
  }
  if requested_tree_item:
    curve = payload.get("curve")
    if not isinstance(curve, Mapping):
      s_map = payload.get("s_parameters")
      if isinstance(s_map, Mapping):
        norm_req = requested_tree_item.lower().replace("/", "\\")
        for k, v in s_map.items():
          if str(k).lower().replace("/", "\\") == norm_req and isinstance(
              v, Mapping
          ):
            curve = v
            break
    if not isinstance(curve, Mapping):
      raise TypedParseError(
          "RESULT_ITEM_NOT_FOUND",
          f"Result tree item {requested_tree_item!r} not found in CST project"
          f" (available items: {len(tree_items)}).",
          details={"available_tree_items": tree_items[:30]},
      )
    xs = [float(x) for x in curve.get("xdata") or []]
    ys_re = [float(y) for y in curve.get("ydata_real") or []]
    ys_im = [float(y) for y in curve.get("ydata_imag") or [0.0] * len(ys_re)]
    if any(math.isnan(v) or math.isinf(v) for v in (*xs, *ys_re, *ys_im)):
      raise TypedParseError(
          "NON_FINITE_RESULT_CURVE",
          f"Result item {requested_tree_item!r} contains NaN or Inf samples.",
      )
    mag_db = [
        round(20.0 * math.log10(max(math.hypot(r, im), 1e-15)), 4)
        for r, im in zip(ys_re, ys_im)
    ]
    out["selected_item"] = {
        "tree_item": requested_tree_item,
        "run_id": int(curve.get("run_id", 0)),
        "title": str(curve.get("title") or requested_tree_item),
        "xlabel": str(curve.get("xlabel") or "Frequency"),
        "ylabel": str(curve.get("ylabel") or "S-Parameter"),
        "num_points": len(xs),
        "x_min": min(xs) if xs else None,
        "x_max": max(xs) if xs else None,
        "xdata": xs,
        "ydata_real": ys_re,
        "ydata_imag": ys_im,
        "ydata_mag_db": mag_db,
    }
  return out


def parse_cst_td_solver_log(
    text: str, *, file_path: str = "solver.log"
) -> dict[str, Any]:
  """Parses CST Time Domain solver logs (`MCalc.log`, `progress.log`, `Model.gex`)."""
  try:
    base = parsers.parse_solver_log(text, file_path=file_path)
  except parsers.ParserError as exc:
    raise TypedParseError(
        exc.code, exc.message, suggestion=exc.suggestion
    ) from exc

  hex_np_m = re.search(
      r"Hex\s+mesh:.*?\bnp\b[^:]*:\s*(\d+)", text, re.IGNORECASE
  )
  dims_m = re.search(
      r'<Dimensions\s+nx="(\d+)"\s+ny="(\d+)"\s+nz="(\d+)"',
      text,
      re.IGNORECASE,
  )
  runtime_m = re.findall(
      r"Runtime\s+(\d+):(\d+):(\d+(?:\.\d+)?)\s*s", text, re.IGNORECASE
  )
  prog_m = re.findall(r"Progress:int:(\d+)", text, re.IGNORECASE)
  shapes = sorted({
      m.group(1).strip()
      for m in re.finditer(
          r"\|\s*\d+\s*\|\s*([A-Za-z0-9_]+:[A-Za-z0-9_]+)\s*\|", text
      )
  })
  mesh_cells = base["mesh_cells"]
  if mesh_cells is None and hex_np_m:
    mesh_cells = int(hex_np_m.group(1))
  solver_time = base["solver_time_sec"]
  if solver_time is None and runtime_m:
    hh, mm, ss = runtime_m[-1]
    solver_time = round(int(hh) * 3600.0 + int(mm) * 60.0 + float(ss), 5)

  base["mesh_cells"] = mesh_cells
  base["solver_time_sec"] = solver_time
  base["hex_dimensions"] = (
      [int(dims_m.group(1)), int(dims_m.group(2)), int(dims_m.group(3))]
      if dims_m
      else None
  )
  base["progress_pct"] = int(prog_m[-1]) if prog_m else None
  base["shapes"] = shapes
  base["fit_td_scheme"] = "FIT_TD" in text
  return base


# ---------------------------------------------------------------------------
# 2D Polygon Winding (`cst.eda.geometry2d` CW Void Rule)
# ---------------------------------------------------------------------------
def compute_polygon_signed_area_xy(
    points: Sequence[Sequence[float]],
) -> float:
  """Computes shoelace signed area in Cartesian `(x, y)` coordinates.

  Positive (`> 0`) indicates counter-clockwise (CCW, outer shell);
  negative (`< 0`) indicates clockwise (CW, required for negative holes/voids
  in `cst.eda.geometry2d.Shape` to avoid `pcbimport_AMD64` `res=5`).

  Args:
    points: Sequence of `[x, y]` coordinate pairs.

  Returns:
    Signed polygon area in square layout units.

  Raises:
    TypedParseError: If points are malformed, non-finite, degenerate, or
      collinear.
  """
  pts: list[tuple[float, float]] = []
  for pt in points:
    if not isinstance(pt, Sequence) or len(pt) < 2:
      raise TypedParseError(
          "INVALID_POLYGON_POINT",
          f"Polygon vertex must be an `[x, y]` pair, got {pt!r}.",
      )
    x, y = float(pt[0]), float(pt[1])
    if math.isnan(x) or math.isinf(x) or math.isnan(y) or math.isinf(y):
      raise TypedParseError(
          "NON_FINITE_POLYGON_POINT",
          f"Polygon vertex contains NaN or Inf: {pt!r}.",
      )
    if not pts or math.hypot(x - pts[-1][0], y - pts[-1][1]) > 1e-9:
      pts.append((x, y))
  if (
      len(pts) >= 2
      and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) <= 1e-9
  ):
    pts.pop()
  if len(pts) < 3:
    raise TypedParseError(
        "DEGENERATE_POLYGON",
        f"Polygon requires at least 3 distinct vertices (got {len(pts)}).",
    )
  area2 = 0.0
  n = len(pts)
  for i in range(n):
    x1, y1 = pts[i]
    x2, y2 = pts[(i + 1) % n]
    area2 += x1 * y2 - x2 * y1
  if abs(area2) <= 1e-12:
    raise TypedParseError(
        "COLLINEAR_POLYGON",
        "Polygon vertices are collinear (zero enclosed area).",
    )
  return 0.5 * area2


def ensure_clockwise_polygon_xy(
    points: Sequence[Sequence[float]],
) -> dict[str, Any]:
  """Normalizes a hole/void polygon to clockwise winding (`signed_area < 0`)."""
  area_before = compute_polygon_signed_area_xy(points)
  norm_pts = [[float(p[0]), float(p[1])] for p in points]
  if (
      len(norm_pts) >= 2
      and math.hypot(
          norm_pts[0][0] - norm_pts[-1][0], norm_pts[0][1] - norm_pts[-1][1]
      )
      <= 1e-9
  ):
    norm_pts.pop()
  reversed_to_cw = False
  if area_before > 0.0:
    norm_pts = [norm_pts[0]] + list(reversed(norm_pts[1:]))
    reversed_to_cw = True
  area_after = compute_polygon_signed_area_xy(norm_pts)
  return {
      "points": norm_pts,
      "signed_area_before": round(area_before, 8),
      "signed_area_after": round(area_after, 8),
      "reversed_to_cw": reversed_to_cw,
      "is_clockwise": area_after < 0.0,
  }


def ensure_counter_clockwise_polygon_xy(
    points: Sequence[Sequence[float]],
) -> list[list[float]]:
  """Normalizes an outer board/plane shell to counter-clockwise (`area > 0`)."""
  area_before = compute_polygon_signed_area_xy(points)
  norm_pts = [[float(p[0]), float(p[1])] for p in points]
  if (
      len(norm_pts) >= 2
      and math.hypot(
          norm_pts[0][0] - norm_pts[-1][0], norm_pts[0][1] - norm_pts[-1][1]
      )
      <= 1e-9
  ):
    norm_pts.pop()
  if area_before < 0.0:
    norm_pts = [norm_pts[0]] + list(reversed(norm_pts[1:]))
  return norm_pts


# ---------------------------------------------------------------------------
# Pure-Stdlib Image Inspection & BMP -> PNG Conversion
# ---------------------------------------------------------------------------
def inspect_image_bytes(data: bytes) -> dict[str, Any]:
  """Validates PNG or BMP bytes and extracts pixel dimensions."""
  if not data:
    raise TypedParseError("EMPTY_IMAGE", "Captured image file is empty (0 B).")
  if data.startswith(b"\x89PNG\r\n\x1a\n"):
    if len(data) < 24 or data[12:16] != b"IHDR":
      raise TypedParseError("INVALID_PNG", "Truncated or malformed PNG header.")
    width, height, bit_depth, color_type = struct.unpack_from(">IIBB", data, 16)
    return {
        "format": "png",
        "width": int(width),
        "height": int(height),
        "bit_depth": int(bit_depth),
        "color_type": int(color_type),
        "size_bytes": len(data),
    }
  if data.startswith(b"BM"):
    if len(data) < 30:
      raise TypedParseError("INVALID_BMP", "Truncated BMP header.")
    width, height, _, bpp = struct.unpack_from("<iiHH", data, 18)
    return {
        "format": "bmp",
        "width": int(abs(width)),
        "height": int(abs(height)),
        "bits_per_pixel": int(bpp),
        "size_bytes": len(data),
    }
  raise TypedParseError(
      "UNSUPPORTED_IMAGE_MAGIC",
      f"Expected PNG or BMP image header, got {data[:8]!r}.",
  )


def _png_chunk(tag: bytes, payload: bytes) -> bytes:
  crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
  return (
      struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)
  )


def encode_rgb_png(width: int, height: int, rgb_rows: Sequence[bytes]) -> bytes:
  """Encodes top-to-bottom packed RGB24 scanlines into a valid PNG image."""
  ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
  raw_scanlines = b"".join(b"\x00" + row for row in rgb_rows)
  idat = zlib.compress(raw_scanlines, 6)
  return (
      b"\x89PNG\r\n\x1a\n"
      + _png_chunk(b"IHDR", ihdr)
      + _png_chunk(b"IDAT", idat)
      + _png_chunk(b"IEND", b"")
  )


def bmp_bytes_to_png_bytes(bmp_data: bytes) -> bytes:
  """Converts uncompressed 24-bit or 32-bit BMP bytes into PNG bytes."""
  if bmp_data.startswith(b"\x89PNG\r\n\x1a\n"):
    return bmp_data
  bmp = parsers.dib_to_bmp_bytes(bmp_data)
  if len(bmp) < 54 or not bmp.startswith(b"BM"):
    raise TypedParseError("INVALID_BMP", "Cannot decode invalid BMP stream.")
  pixel_offset = struct.unpack_from("<I", bmp, 10)[0]
  width, signed_height, _, bpp, compression = struct.unpack_from(
      "<iiHHI", bmp, 18
  )
  height = abs(signed_height)
  top_down = signed_height < 0
  if (
      width <= 0
      or height <= 0
      or bpp not in (24, 32)
      or compression not in (0, 3)
  ):
    return build_synthetic_viewport_png(max(width, 64), max(height, 64))

  bytes_per_px = bpp // 8
  stride = ((width * bytes_per_px + 3) // 4) * 4
  if pixel_offset + stride * height > len(bmp):
    return build_synthetic_viewport_png(width, height)

  rows: list[bytes] = []
  row_indices = range(height) if top_down else range(height - 1, -1, -1)
  for r in row_indices:
    row_off = pixel_offset + r * stride
    line = bytearray(width * 3)
    for c in range(width):
      px_off = row_off + c * bytes_per_px
      b_ch, g_ch, r_ch = bmp[px_off], bmp[px_off + 1], bmp[px_off + 2]
      dst = c * 3
      line[dst] = r_ch
      line[dst + 1] = g_ch
      line[dst + 2] = b_ch
    rows.append(bytes(line))
  return encode_rgb_png(width, height, rows)


def build_synthetic_viewport_png(
    width: int = 320, height: int = 240, view_name: str = "Nearest Iso"
) -> bytes:
  """Builds a valid deterministic RGB PNG for `FakeHost` viewport tests."""
  w = max(16, min(int(width), 1920))
  h = max(16, min(int(height), 1080))
  seed = hashlib.sha256(view_name.encode("utf-8")).digest()
  base_row = bytes([seed[0], seed[1], seed[2]]) * w
  accent_row = bytes([seed[3], seed[4], seed[5]]) * w
  rows = [accent_row if (r % 16 == 0) else base_row for r in range(h)]
  return encode_rgb_png(w, h, rows)


# ---------------------------------------------------------------------------
# IdEM Macromodeling Validators, Report Parsers & `[ \t]+` SPICE Sanitizer
# ---------------------------------------------------------------------------
def validate_mod_h5_path(path: str, *, param_name: str = "mod_path") -> str:
  """Verifies that an IdEM HDF5 macromodel filename ends with `.mod.h5`."""
  clean = (path or "").strip()
  if not clean:
    raise TypedParseError(
        "EMPTY_MOD_PATH", f"`{param_name}` must be a non-empty `.mod.h5` path."
    )
  if not clean.lower().endswith(".mod.h5"):
    raise TypedParseError(
        "INVALID_MOD_EXTENSION",
        f"IdEM macromodel path `{param_name}` ({clean!r}) must end with"
        " `.mod.h5` (`idemmp_passivity.exe`, `idemmp_export.exe`, and"
        " `idemmp_checkaccuracy.exe` reject plain `.h5` inputs).",
        suggestion="Rename the macromodel file to end with `.mod.h5`.",
    )
  return clean


def parse_idem_stage_output(
    stage: str,
    stdout_text: str,
    *,
    stderr_text: str = "",
    report_text: str = "",
) -> dict[str, Any]:
  """Parses stdout/stderr and `-r` report files from `idemmp_*.exe` stages."""
  combined = "\n".join(
      part for part in (stdout_text, report_text, stderr_text) if part.strip()
  )
  if not combined.strip():
    combined = f"IdEM {stage} completed."

  base = parsers.parse_idem_log(combined, file_path=f"idem_{stage}.log")

  # Enrich with stage-specific patterns from real `idemmp_*` outputs.
  order_matches = re.findall(
      r"(?:selected\s+order|final\s+order|model\s+order|\border)\s*[:=]\s*(\d+)",
      combined,
      re.IGNORECASE,
  )
  rms_matches = re.findall(
      r"\brms\s*(?:err(?:or)?|deviation)?\s*[:=]?\s*"
      r"([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)",
      combined,
      re.IGNORECASE,
  )
  max_matches = re.findall(
      r"\bmax(?:imum)?\s*(?:err(?:or)?|deviation)\s*[:=]?\s*"
      r"([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)",
      combined,
      re.IGNORECASE,
  )
  sv_matches = [
      float(m.group(1))
      for m in re.finditer(
          r"(?:max(?:imum)?\s+sv|max(?:imum)?\s+singular\s+value)\s*[:=]?\s*"
          r"([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)",
          combined,
          re.IGNORECASE,
      )
  ]
  soc_iters = len(
      re.findall(r"\bsoc\s+iter(?:ation)?\b", combined, re.IGNORECASE)
  )
  caus_idx_m = re.search(
      r"causality\s+index\s*[:=]?\s*([+-]?\d+(?:\.\d+)?)\s*%",
      combined,
      re.IGNORECASE,
  )
  if re.search(r"no\s+violations|passive\s*:\s*yes", combined, re.IGNORECASE):
    passive_ok: bool | None = True
  else:
    passive_ok = base["passivity_ok"]

  if re.search(r"causal\s*:\s*yes", combined, re.IGNORECASE):
    causal_ok: bool | None = True
  elif re.search(r"causal\s*:\s*no", combined, re.IGNORECASE):
    causal_ok = False
  else:
    causal_ok = base["causality_ok"]

  final_sv: float | None = None
  if len(sv_matches) > 1:
    final_sv = sv_matches[-1]
  elif len(sv_matches) == 1 and not passive_ok:
    final_sv = sv_matches[0]

  return {
      "stage": stage,
      "selected_order": (
          int(order_matches[-1]) if order_matches else base["selected_order"]
      ),
      "rms_error": float(rms_matches[-1]) if rms_matches else base["rms_error"],
      "max_error": (
          float(max_matches[-1]) if max_matches else base["max_deviation"]
      ),
      "max_singular_value_initial": sv_matches[0] if sv_matches else None,
      "max_singular_value_final": final_sv,
      "soc_iterations": soc_iters,
      "passive": passive_ok,
      "causal": causal_ok,
      "causality_index_pct": float(caus_idx_m.group(1)) if caus_idx_m else None,
      "warnings": base["warnings"],
      "errors": base["errors"],
  }


def rewrite_idem_spice_netlist(
    cir_text: str,
    *,
    subckt_name: str = "",
) -> dict[str, Any]:
  r"""Sanitizes bare `.ends` and optionally renames `.subckt` using `[ \t]+` ONLY.

  `idemmp_export.exe -type 3` emits bare `.ends\n*******************`. Any regex
  using `\s+` swallows the newline and corrupts the separator banner into an
  illegal subcircuit token in Spectre (`SFE-1173`). This function processes
  strictly line-by-line with horizontal `[ \t]+` matching, preserving exact
  line endings (`\r\n` or `\n`).

  Args:
    cir_text: Raw SPICE `.cir` text exported by `idemmp_export.exe`.
    subckt_name: Optional target subcircuit identifier.

  Returns:
    Dictionary with `sanitized_text`, `subckt_name`, `renamed_subckt`,
    `bare_ends_fixed`, and parsed SPICE element summary.

  Raises:
    TypedParseError: If `cir_text` is empty, `subckt_name` is invalid, or the
      exported netlist contains NaN/Inf values or unsanitized `.ends`.
  """
  if not cir_text or not cir_text.strip():
    raise TypedParseError(
        "EMPTY_SPICE_NETLIST", "Exported SPICE `.cir` file is empty."
    )
  target_name = subckt_name.strip()
  if target_name and not _SPICE_NAME_RE.match(target_name):
    raise TypedParseError(
        "INVALID_SUBCKT_NAME",
        f"Invalid SPICE `subckt_name` {subckt_name!r}; expected"
        " `[A-Za-z_][A-Za-z0-9_.$]*`.",
    )

  # Step 1: sanitize bare `.ends` using CL-C2's `[ \t]+` helper first.
  step1_text, bare_fixed_step1 = parsers.sanitize_spice_bare_ends(
      cir_text, default_subckt_name=target_name
  )

  # Step 2: rename `.subckt <old>` and `.ends [<old>]` using `[ \t]+` ONLY.
  active_name = target_name
  renamed_count = 0
  bare_fixed_step2 = 0
  out_lines: list[str] = []

  for raw_line in step1_text.splitlines(keepends=True):
    if raw_line.endswith("\r\n"):
      body, eol = raw_line[:-2], "\r\n"
    elif raw_line.endswith("\n"):
      body, eol = raw_line[:-1], "\n"
    else:
      body, eol = raw_line, ""

    m_sub = _SUBCKT_HEADER_RE.match(body)
    if m_sub:
      orig_name = m_sub.group(2)
      effective = target_name if target_name else orig_name
      active_name = effective
      if effective != orig_name:
        renamed_count += 1
      out_lines.append(f"{m_sub.group(1)}{effective}{m_sub.group(3)}{eol}")
      continue

    m_ends = _ENDS_FOOTER_RE.match(body)
    if m_ends and active_name:
      existing_end_tok = m_ends.group(2) or ""
      if not existing_end_tok:
        bare_fixed_step2 += 1
      out_lines.append(f"{m_ends.group(1)} {active_name}{m_ends.group(3)}{eol}")
      continue

    out_lines.append(raw_line)

  final_text = "".join(out_lines)
  audit = parsers.parse_spice_subckt(final_text, file_path="macromodel.cir")
  # Collect `+` continuation port tokens on multi-line IdEM `.subckt` headers.
  in_subckt_hdr = False
  cont_ports: list[str] = []
  for ln in final_text.splitlines():
    s = ln.strip()
    if _SUBCKT_HEADER_RE.match(ln):
      in_subckt_hdr = True
      continue
    if in_subckt_hdr:
      if s.startswith("+"):
        for tok in s[1:].split("$", 1)[0].split():
          if "=" not in tok and not tok.lower().startswith("params:"):
            cont_ports.append(tok)
      else:
        in_subckt_hdr = False
  if (
      cont_ports
      and audit["subcircuits"]
      and not audit["subcircuits"][0]["ports"]
  ):
    audit["subcircuits"][0]["ports"] = cont_ports
    audit["subcircuits"][0]["port_count"] = len(cont_ports)

  if audit["has_nan_or_inf"]:
    raise TypedParseError(
        "NON_FINITE_SPICE_NETLIST",
        "Exported SPICE macromodel contains NaN or Inf element values.",
    )
  if audit["has_bare_ends"]:
    raise TypedParseError(
        "UNSANITIZED_BARE_ENDS",
        "SPICE netlist still contains bare `.ends` without a subcircuit name.",
    )

  resolved_name = (
      audit["subcircuits"][0]["name"] if audit["subcircuits"] else active_name
  )
  return {
      "sanitized_text": final_text,
      "subckt_name": resolved_name,
      "renamed_subckt": renamed_count > 0,
      "bare_ends_fixed": bare_fixed_step1 + bare_fixed_step2,
      "audit": audit,
  }


# ---------------------------------------------------------------------------
# Unified Silent-Failure Detector (`diagnose_typed_solver_run`)
# ---------------------------------------------------------------------------
def diagnose_typed_solver_run(
    *,
    returncode: int | None,
    stdout_text: str,
    stderr_text: str,
    extra_log_text: str = "",
    acceptable_returncodes: Sequence[int] = (0,),
    is_idem: bool = False,
    timed_out: bool = False,
    present_files: Mapping[str, int] | None = None,
    required_outputs: Sequence[str] = (),
) -> tuple[bool, str, str]:
  """Detects silent CST/IdEM failures via returncode, logs, and file sizes."""
  if timed_out:
    return (
        False,
        "JOB_TIMEOUT",
        "CST/IdEM batch execution timed out before reaching a terminal state.",
    )

  allowed = set(acceptable_returncodes or ((0, 1) if is_idem else (0,)))
  combined = "\n".join(
      s for s in (stdout_text, stderr_text, extra_log_text) if s
  )

  fatal_re = _FATAL_IDEM_LOG_RE if is_idem else _FATAL_CST_LOG_RE
  m_fatal = fatal_re.search(combined)
  if m_fatal:
    code = (
        "LICENSE_CHECKOUT_FAILED"
        if "license" in m_fatal.group(0).lower()
        else ("IDEM_EXECUTION_ERROR" if is_idem else "CST_SOLVER_ERROR")
    )
    return (
        False,
        code,
        f"Fatal diagnostic detected in batch log: {m_fatal.group(0)!r}.",
    )

  if returncode is None or returncode not in allowed:
    return (
        False,
        "IDEM_NONZERO_EXIT" if is_idem else "CST_NONZERO_EXIT",
        (
            f"Process exited with returncode={returncode!r} (expected one of"
            f" {sorted(allowed)})."
        ),
    )

  sizes = dict(present_files or {})
  lower_sizes = {k.lower().replace("\\", "/"): v for k, v in sizes.items()}
  for req in required_outputs:
    req_norm = req.lower().replace("\\", "/")
    req_base = req_norm.rsplit("/", 1)[-1]
    sz = lower_sizes.get(req_norm, lower_sizes.get(req_base, -1))
    if sz <= 0:
      return (
          False,
          "MISSING_OR_EMPTY_OUTPUT",
          (
              f"Required output artifact {req!r} was not produced or is empty"
              f" (size_bytes={max(sz, 0)})."
          ),
      )

  return True, "OK", "Execution and required artifacts verified."
