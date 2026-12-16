r"""Deterministic CST Studio Suite result parsers and batch diagnostics (`parsers.py`).

Parses simulation and macromodel artifacts produced by CST Studio Suite and
IdEM:
- `touchstone` (`.s1p`..`.s99p`, `.ts`): v1/v2 Touchstone option line, N-port
  frequency grid, DC point check, passivity check (`sigma_max <= 1 + tol`),
  reciprocity delta, and worst-case return/insertion loss in dB.
- `cst_archive` (`.cst`): CST's custom 34-byte `DE\x03\x04` local header
  binary archive (plus 30-byte `PK\x03\x04` / `DE\x03\x04` fallback), embedded
  entry inventory (`Model/3D/Model.mod`, `Model/3D/Model.dib`, parameters),
  SHA-256, and raw DIB-to-BMP preview conversion.
- `spice_subckt` (`.cir`, `.sp`, `.ckt`): SPICE `.subckt ... .ends` blocks,
  port lists, RLCG/controlled-source counts, and `[ \t]+`-safe bare `.ends`
  inspection/sanitization (never using `\s+`, which swallows trailing
  newlines).
- `idem_log` (`.log`, `.out`): IdEM rational fitting, passivity, causality, and
  accuracy metrics (`selected_order`, `rms_error`, `max_deviation`,
  `passivity_ok`, `causality_ok`).
- `ascii_1d`, `solver_log`, `csv`, and `xml` outputs.
"""

from __future__ import annotations

from collections.abc import Sequence
import csv
import hashlib
import io
import math
import pathlib
import re
import struct
from typing import Any
import xml.etree.ElementTree as ET
import zlib

SUPPORTED_RESULT_KINDS = frozenset({
    "auto",
    "touchstone",
    "cst_archive",
    "spice_subckt",
    "idem_log",
    "ascii_1d",
    "solver_log",
    "csv",
    "xml",
})

_TOUCHSTONE_EXT_RE = re.compile(r"^\.s(\d+)p$", re.IGNORECASE)

# Strictly horizontal whitespace (`[ \t]+`), NEVER `\s+`, so a bare `.ends`
# line never consumes the following newline!
_BARE_ENDS_LINE_RE = re.compile(
    r"^([ \t]*\.ends)(?:[ \t]+(\S+))?[ \t]*$",
    re.IGNORECASE,
)


class ParserError(ValueError):
  """Structured result-parsing error."""

  def __init__(
      self, code: str, message: str, *, suggestion: str | None = None
  ) -> None:
    super().__init__(message)
    self.code = code
    self.message = message
    self.suggestion = suggestion


def infer_result_kind(file_path: str, head_bytes: bytes = b"") -> str:
  """Infers a `parse_result` `kind` from file extension or magic bytes."""
  p = pathlib.PurePath(file_path.replace("\\", "/"))
  ext = p.suffix.lower()
  name_low = p.name.lower()

  if head_bytes[:4] in (b"DE\x03\x04", b"PK\x03\x04") and ext == ".cst":
    return "cst_archive"
  if ext == ".cst":
    return "cst_archive"
  if _TOUCHSTONE_EXT_RE.match(ext) or ext == ".ts":
    return "touchstone"
  if ext in (".cir", ".sp", ".ckt", ".sub", ".inc"):
    return "spice_subckt"
  if ext == ".csv":
    return "csv"
  if ext == ".xml":
    return "xml"
  if "idem" in name_low and ext in (".log", ".txt", ".out"):
    return "idem_log"

  head_txt = head_bytes[:1024].decode("utf-8", errors="ignore")
  if re.search(r"^\s*\.subckt\b", head_txt, re.IGNORECASE | re.MULTILINE):
    return "spice_subckt"
  if "idem" in head_txt.lower() or "passivity status" in head_txt.lower():
    return "idem_log"
  if re.search(
      r"^\s*#\s*(?:hz|khz|mhz|ghz|thz)\b",
      head_txt,
      re.IGNORECASE | re.MULTILINE,
  ):
    return "touchstone"
  if ext in (".txt", ".dat", ".sig"):
    return "ascii_1d"
  return "solver_log"


def sanitize_spice_bare_ends(
    cir_text: str, default_subckt_name: str = ""
) -> tuple[str, int]:
  r"""Appends `<subckt_name>` to bare `.ends` lines using `[ \t]+` (never `\s+`).

  Args:
    cir_text: Raw SPICE `.cir` subcircuit text.
    default_subckt_name: Fallback subcircuit name if no `.subckt` header
      precedes.

  Returns:
    Tuple `(sanitized_text, num_bare_ends_fixed)`.
  """
  current_subckt = default_subckt_name.strip()
  subckt_re = re.compile(r"^[ \t]*\.subckt[ \t]+(\S+)", re.IGNORECASE)
  out_lines: list[str] = []
  fixed = 0

  for raw_line in cir_text.splitlines(keepends=True):
    # Preserve exact line ending (`\r\n` or `\n`).
    if raw_line.endswith("\r\n"):
      body, eol = raw_line[:-2], "\r\n"
    elif raw_line.endswith("\n"):
      body, eol = raw_line[:-1], "\n"
    else:
      body, eol = raw_line, ""

    m_sub = subckt_re.match(body)
    if m_sub:
      current_subckt = m_sub.group(1)
      out_lines.append(raw_line)
      continue

    m_ends = _BARE_ENDS_LINE_RE.match(body)
    if m_ends and not m_ends.group(2) and current_subckt:
      out_lines.append(f"{m_ends.group(1)} {current_subckt}{eol}")
      fixed += 1
    else:
      out_lines.append(raw_line)

  return "".join(out_lines), fixed


def _to_complex(v1: float, v2: float, fmt: str) -> complex:
  if fmt == "RI":
    return complex(v1, v2)
  if fmt == "DB":
    mag = 10.0 ** (v1 / 20.0)
    rad = math.radians(v2)
    return complex(mag * math.cos(rad), mag * math.sin(rad))
  rad = math.radians(v2)
  return complex(v1 * math.cos(rad), v1 * math.sin(rad))


def _max_singular_value(mat: Sequence[Sequence[complex]], n: int) -> float:
  """Computes `sigma_max(S)` for an `n x n` complex matrix in pure stdlib."""
  if n == 1:
    return abs(mat[0][0])
  if n == 2:
    # Exact analytic eigenvalues of H = S^H S for 2x2:
    # tr(H) = sum |s_ij|^2, det(H) = |det(S)|^2.
    a, b = mat[0][0], mat[0][1]
    c, d = mat[1][0], mat[1][1]
    tr = (abs(a) ** 2) + (abs(b) ** 2) + (abs(c) ** 2) + (abs(d) ** 2)
    det_s = a * d - b * c
    det_h = abs(det_s) ** 2
    disc = max(0.0, tr * tr - 4.0 * det_h)
    lam_max = 0.5 * (tr + math.sqrt(disc))
    return math.sqrt(max(0.0, lam_max))

  # Power iteration on S^H S for n >= 3 (deterministic all-ones seed + basis).
  best = 0.0
  seeds: list[list[complex]] = [[complex(1.0 / math.sqrt(n), 0.0)] * n]
  for k in range(min(n, 4)):
    e = [0j] * n
    e[k] = 1.0 + 0j
    seeds.append(e)

  for vec in seeds:
    v = list(vec)
    for _ in range(28):
      # u = S * v
      u = [sum(mat[r][c] * v[c] for c in range(n)) for r in range(n)]
      u_norm = math.sqrt(sum(abs(x) ** 2 for x in u))
      if u_norm <= 1e-30:
        break
      # w = S^H * u
      w = [
          sum(mat[r][c].conjugate() * u[r] for r in range(n)) for c in range(n)
      ]
      w_norm = math.sqrt(sum(abs(x) ** 2 for x in w))
      if w_norm <= 1e-30:
        best = max(best, u_norm)
        break
      v = [x / w_norm for x in w]
      best = max(best, u_norm)
  return best


def parse_touchstone(
    text: str, *, file_path: str = "out.s2p"
) -> dict[str, Any]:
  """Parses a Touchstone v1/v2 file and computes passivity/reciprocity metrics."""
  ext = pathlib.PurePath(file_path.replace("\\", "/")).suffix.lower()
  m_ext = _TOUCHSTONE_EXT_RE.match(ext)
  n_ports = int(m_ext.group(1)) if m_ext else 0

  unit_mult = {
      "hz": 1.0,
      "khz": 1e3,
      "mhz": 1e6,
      "ghz": 1e9,
      "thz": 1e12,
  }
  freq_unit = "ghz"
  param_type = "S"
  data_fmt = "MA"
  z0 = 50.0
  nums: list[float] = []
  has_nan_or_inf = False

  for raw_line in text.splitlines():
    line = raw_line.split("!", 1)[0].strip()
    if not line:
      continue
    if line.startswith("["):
      low_kw = line.lower()
      if low_kw.startswith("[number of ports]"):
        parts = line.split(":", 1)
        if len(parts) == 2 and parts[1].strip().isdigit():
          n_ports = int(parts[1].strip())
      elif low_kw.startswith("[end]"):
        break
      continue
    if line.startswith("#"):
      toks = line[1:].strip().split()
      idx = 0
      while idx < len(toks):
        tu = toks[idx].upper()
        if tu.lower() in unit_mult:
          freq_unit = tu.lower()
        elif tu in ("S", "Y", "Z", "G", "H"):
          param_type = tu
        elif tu in ("MA", "DB", "RI"):
          data_fmt = tu
        elif tu == "R" and idx + 1 < len(toks):
          try:
            z0 = float(toks[idx + 1])
          except ValueError:
            pass
          idx += 1
        idx += 1
      continue

    for tok in line.split():
      try:
        val = float(tok)
      except ValueError:
        continue
      if math.isnan(val) or math.isinf(val):
        has_nan_or_inf = True
      nums.append(val)

  if n_ports <= 0:
    n_ports = 2
  stride = 1 + 2 * n_ports * n_ports
  if len(nums) < stride:
    raise ParserError(
        "INVALID_TOUCHSTONE",
        f"Touchstone file {file_path!r} contains fewer numeric values"
        f" ({len(nums)}) than required for 1 frequency point of {n_ports}"
        f" port(s) ({stride}).",
    )

  n_points = len(nums) // stride
  scale = unit_mult.get(freq_unit, 1e9)
  freqs_hz: list[float] = []
  max_sigma = 0.0
  max_recip_delta = 0.0
  worst_rl_db = -999.0
  worst_il_db = 999.0

  for pt in range(n_points):
    base = pt * stride
    f_hz = nums[base] * scale
    freqs_hz.append(f_hz)
    vals = nums[base + 1 : base + stride]
    cvals = [
        _to_complex(vals[2 * k], vals[2 * k + 1], data_fmt)
        for k in range(n_ports * n_ports)
    ]
    mat: list[list[complex]] = []
    if n_ports == 2:
      # Touchstone 2-port order is S11, S21, S12, S22!
      mat = [[cvals[0], cvals[2]], [cvals[1], cvals[3]]]
    else:
      for r in range(n_ports):
        mat.append(cvals[r * n_ports : (r + 1) * n_ports])

    if param_type == "S":
      sigma = _max_singular_value(mat, n_ports)
      max_sigma = max(max_sigma, sigma)
      for i in range(n_ports):
        mag_ii = max(abs(mat[i][i]), 1e-15)
        worst_rl_db = max(worst_rl_db, 20.0 * math.log10(mag_ii))
        for j in range(i + 1, n_ports):
          max_recip_delta = max(max_recip_delta, abs(mat[i][j] - mat[j][i]))
          mag_ji = max(abs(mat[j][i]), 1e-15)
          worst_il_db = min(worst_il_db, 20.0 * math.log10(mag_ji))

  passivity_tol = 1e-3
  is_passive = (max_sigma <= 1.0 + passivity_tol) and not has_nan_or_inf
  return {
      "kind": "touchstone",
      "file_path": file_path,
      "port_count": n_ports,
      "point_count": n_points,
      "parameter": param_type,
      "format": data_fmt,
      "freq_unit": freq_unit.upper(),
      "z0_ohms": z0,
      "f_min_hz": min(freqs_hz),
      "f_max_hz": max(freqs_hz),
      "has_dc_point": any(abs(f) <= 1e-9 for f in freqs_hz),
      "max_singular_value": round(max_sigma, 6),
      "passivity_margin": round(1.0 - max_sigma, 6),
      "passivity_ok": is_passive,
      "is_passive": is_passive,
      "reciprocity_max_delta": round(max_recip_delta, 8),
      "is_reciprocal": max_recip_delta <= 1e-2,
      "worst_return_loss_db": (
          round(worst_rl_db, 3) if worst_rl_db > -900.0 else None
      ),
      "worst_insertion_loss_db": (
          round(worst_il_db, 3) if worst_il_db < 900.0 else None
      ),
      "has_nan_or_inf": has_nan_or_inf,
  }


def dib_to_bmp_bytes(dib_data: bytes) -> bytes:
  """Converts a raw CST `Model.dib` stream into a standard `.bmp` file."""
  if dib_data.startswith(b"BM"):
    return dib_data
  if len(dib_data) < 40:
    raise ParserError(
        "INVALID_DIB_DATA",
        f"Model.dib payload too short ({len(dib_data)} bytes).",
    )
  header_size, _, _, _, bpp, _ = struct.unpack_from("<IiiHHI", dib_data, 0)
  clr_used = struct.unpack_from("<I", dib_data, 32)[0]
  palette_entries = (
      clr_used if clr_used > 0 else ((1 << bpp) if bpp <= 8 else 0)
  )
  pixel_offset = 14 + header_size + 4 * palette_entries
  file_size = 14 + len(dib_data)
  bmp_file_header = struct.pack("<2sIHHI", b"BM", file_size, 0, 0, pixel_offset)
  return bmp_file_header + dib_data


def parse_cst_archive(
    data: bytes,
    *,
    file_path: str = "project.cst",
    extract_dib: bool = False,
) -> dict[str, Any]:
  r"""Parses a CST `.cst` archive (`DE\x03\x04` 34B LH or `PK\x03\x04` 30B LH)."""
  if not data:
    raise ParserError(
        "EMPTY_CST_ARCHIVE",
        f"CST archive {file_path!r} is empty (0 bytes).",
    )
  sha256_hex = hashlib.sha256(data).hexdigest()
  magic = data[:4]
  if magic not in (b"DE\x03\x04", b"PK\x03\x04"):
    raise ParserError(
        "INVALID_CST_ARCHIVE_MAGIC",
        f"File {file_path!r} does not start with CST `DE\\x03\\x04` or ZIP"
        f" `PK\\x03\\x04` signature (got {magic!r}).",
    )

  entries: list[dict[str, Any]] = []
  dib_bmp_bytes: bytes | None = None
  pos = 0
  total_len = len(data)

  while pos + 30 <= total_len:
    sig = data[pos : pos + 4]
    if sig in (b"DE\x01\x02", b"PK\x01\x02", b"PK\x05\x06", b"DE\x05\x06"):
      break
    if sig not in (b"DE\x03\x04", b"PK\x03\x04"):
      break

    parsed_34 = False
    comp = 0
    csize = 0
    usize = 0
    fn_len = 0
    extra_len = 0
    hdr_len = 34

    if sig == b"DE\x03\x04" and pos + 34 <= total_len:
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
          fn_len34,
          extra_len34,
      ) = struct.unpack_from("<4sHHHIIIIIHH", data, pos)
      next_pos_34 = pos + 34 + fn_len34 + extra_len34 + csize34
      if (
          0 < fn_len34 <= 1024
          and next_pos_34 <= total_len
          and (
              next_pos_34 == total_len
              or data[next_pos_34 : next_pos_34 + 4]
              in (
                  b"DE\x03\x04",
                  b"DE\x01\x02",
                  b"PK\x01\x02",
                  b"PK\x05\x06",
                  b"DE\x05\x06",
              )
          )
      ):
        parsed_34 = True
        comp, csize, usize, fn_len, extra_len = (
            comp34,
            csize34,
            usize34,
            fn_len34,
            extra_len34,
        )
        hdr_len = 34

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
          extra_len,
      ) = struct.unpack_from("<4sHHHHHIIIHH", data, pos)
      hdr_len = 30
      if fn_len <= 0 or pos + hdr_len + fn_len + extra_len + csize > total_len:
        break

    name_start = pos + hdr_len
    name_end = name_start + fn_len
    raw_name = data[name_start:name_end].decode("utf-8", errors="replace")
    norm_name = raw_name.replace("\\", "/")
    payload_start = name_end + extra_len
    payload_end = payload_start + csize
    raw_payload = data[payload_start:payload_end]

    entries.append({
        "name": norm_name,
        "compression": comp,
        "compressed_size": csize,
        "uncompressed_size": usize,
    })

    if (
        extract_dib
        and norm_name.lower().endswith("model.dib")
        and dib_bmp_bytes is None
    ):
      if comp == 8 and csize > 0:
        raw_dib = zlib.decompress(raw_payload, -15)
      else:
        raw_dib = raw_payload
      if len(raw_dib) >= 40:
        dib_bmp_bytes = dib_to_bmp_bytes(raw_dib)

    pos = payload_end

  entry_names = [e["name"] for e in entries]
  out: dict[str, Any] = {
      "kind": "cst_archive",
      "file_path": file_path,
      "magic": "DE\\x03\\x04" if magic == b"DE\x03\x04" else "PK\\x03\\x04",
      "size_bytes": total_len,
      "sha256": sha256_hex,
      "entry_count": len(entries),
      "entries": entries[:200],
      "has_model_mod": any(
          n.lower().endswith("model.mod") for n in entry_names
      ),
      "has_model_dib": any(
          n.lower().endswith("model.dib") for n in entry_names
      ),
      "has_results": any(n.lower().startswith("result/") for n in entry_names),
  }
  if extract_dib:
    out["dib_bmp_bytes"] = dib_bmp_bytes
  return out


def parse_spice_subckt(
    text: str, *, file_path: str = "model.cir"
) -> dict[str, Any]:
  """Parses a SPICE / IdEM `.cir` macromodel netlist."""
  if not text.strip():
    raise ParserError(
        "EMPTY_SPICE_NETLIST",
        f"SPICE netlist {file_path!r} is empty.",
    )
  subckt_re = re.compile(r"^[ \t]*\.subckt[ \t]+(\S+)(.*)$", re.IGNORECASE)
  subcircuits: list[dict[str, Any]] = []
  elem_counts: dict[str, int] = {
      "R": 0,
      "L": 0,
      "C": 0,
      "G": 0,
      "E": 0,
      "F": 0,
      "H": 0,
      "B": 0,
      "X": 0,
  }
  bare_ends_count = 0
  named_ends_count = 0
  has_nan_or_inf = False

  lines = text.splitlines()
  for raw in lines:
    stripped = raw.strip()
    if not stripped or stripped.startswith("*"):
      continue
    if re.search(
        r"\b(?:nan|inf|-inf|1\.#ind|1\.#inf)\b", stripped, re.IGNORECASE
    ):
      has_nan_or_inf = True
    m_sub = subckt_re.match(raw)
    if m_sub:
      sname = m_sub.group(1)
      rest = m_sub.group(2).split("$", 1)[0]
      ports = [
          p
          for p in rest.split()
          if "=" not in p and not p.lower().startswith("params:")
      ]
      subcircuits.append({
          "name": sname,
          "ports": ports,
          "port_count": len(ports),
      })
      continue

    m_ends = _BARE_ENDS_LINE_RE.match(raw)
    if m_ends:
      if m_ends.group(2):
        named_ends_count += 1
      else:
        bare_ends_count += 1
      continue

    if not stripped.startswith(".") and not stripped.startswith("+"):
      lead = stripped[0].upper()
      if lead in elem_counts:
        elem_counts[lead] += 1

  return {
      "kind": "spice_subckt",
      "file_path": file_path,
      "line_count": len(lines),
      "subcircuit_count": len(subcircuits),
      "subcircuits": subcircuits,
      "element_counts": elem_counts,
      "total_elements": sum(elem_counts.values()),
      "has_bare_ends": bare_ends_count > 0,
      "bare_ends_count": bare_ends_count,
      "named_ends_count": named_ends_count,
      "has_nan_or_inf": has_nan_or_inf,
  }


def parse_idem_log(text: str, *, file_path: str = "idem.log") -> dict[str, Any]:
  """Parses IdEM fitting, passivity, causality, and accuracy logs."""
  if not text.strip():
    raise ParserError(
        "EMPTY_IDEM_LOG",
        f"IdEM log {file_path!r} is empty.",
    )
  order_m = re.search(
      r"(?:selected\s+order|final\s+order|model\s+order|order)\s*[:=]\s*(\d+)",
      text,
      re.IGNORECASE,
  )
  rms_m = re.search(
      r"(?:rms\s*(?:error|deviation)?)\s*[:=]\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)",
      text,
      re.IGNORECASE,
  )
  max_dev_m = re.search(
      r"(?:max(?:imum)?\s*(?:error|deviation))\s*[:=]\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)",
      text,
      re.IGNORECASE,
  )

  low = text.lower()
  if (
      "non-passive" in low
      or "not passive" in low
      or "passivity violation" in low
  ):
    passivity_ok: bool | None = False
  elif "passive" in low:
    passivity_ok = True
  else:
    passivity_ok = None

  if "non-causal" in low or "not causal" in low or "causality violation" in low:
    causality_ok: bool | None = False
  elif "causal" in low:
    causality_ok = True
  else:
    causality_ok = None

  warnings = [
      ln.strip() for ln in text.splitlines() if "warning" in ln.lower()
  ][:20]
  errors = [
      ln.strip()
      for ln in text.splitlines()
      if re.search(r"\b(?:fatal|failed|exception)\b", ln, re.IGNORECASE)
  ][:20]

  return {
      "kind": "idem_log",
      "file_path": file_path,
      "line_count": len(text.splitlines()),
      "selected_order": int(order_m.group(1)) if order_m else None,
      "rms_error": float(rms_m.group(1)) if rms_m else None,
      "max_deviation": float(max_dev_m.group(1)) if max_dev_m else None,
      "passivity_ok": passivity_ok,
      "causality_ok": causality_ok,
      "warnings": warnings,
      "errors": errors,
  }


def parse_ascii_1d(
    text: str, *, file_path: str = "curve.txt"
) -> dict[str, Any]:
  """Parses CST 1D ASCII table exports (`#` / `%` headers + numeric columns)."""
  headers: list[str] = []
  rows: list[list[float]] = []
  for raw in text.splitlines():
    s = raw.strip()
    if not s:
      continue
    if s.startswith(("#", "%", '"')):
      headers.append(s.lstrip("#% ").strip())
      continue
    parts = s.split()
    try:
      vals = [float(x) for x in parts]
    except ValueError:
      continue
    if vals:
      rows.append(vals)
  if not rows:
    raise ParserError(
        "EMPTY_ASCII_1D",
        f"No numeric 1D curve rows found in {file_path!r}.",
    )
  xs = [r[0] for r in rows]
  ys = [r[1] for r in rows if len(r) >= 2]
  return {
      "kind": "ascii_1d",
      "file_path": file_path,
      "headers": headers[:10],
      "point_count": len(rows),
      "column_count": max(len(r) for r in rows),
      "x_min": min(xs),
      "x_max": max(xs),
      "y_min": min(ys) if ys else None,
      "y_max": max(ys) if ys else None,
  }


def parse_solver_log(
    text: str, *, file_path: str = "solver.log"
) -> dict[str, Any]:
  """Extracts mesh counts, solver timing, and diagnostics from CST solver logs."""
  if not text.strip():
    raise ParserError("EMPTY_SOLVER_LOG", f"Solver log {file_path!r} is empty.")
  mesh_m = re.search(r"mesh\s+cells\s*[:=]?\s*([\d,]+)", text, re.IGNORECASE)
  time_m = re.search(
      r"total\s+solver\s+time\s*[:=]?\s*([\d.]+)\s*s", text, re.IGNORECASE
  )
  warnings = [
      ln.strip() for ln in text.splitlines() if "warning" in ln.lower()
  ][:25]
  errors = [
      ln.strip()
      for ln in text.splitlines()
      if re.search(r"\berror\b", ln, re.IGNORECASE)
      and "rms error" not in ln.lower()
  ][:25]
  return {
      "kind": "solver_log",
      "file_path": file_path,
      "line_count": len(text.splitlines()),
      "mesh_cells": int(mesh_m.group(1).replace(",", "")) if mesh_m else None,
      "solver_time_sec": float(time_m.group(1)) if time_m else None,
      "steady_state_reached": "steady state" in text.lower(),
      "warnings": warnings,
      "errors": errors,
  }


def parse_csv_payload(
    text: str, *, file_path: str = "table.csv"
) -> dict[str, Any]:
  reader = list(csv.reader(io.StringIO(text)))
  non_empty = [r for r in reader if any(cell.strip() for cell in r)]
  if not non_empty:
    raise ParserError("EMPTY_CSV", f"CSV file {file_path!r} is empty.")
  return {
      "kind": "csv",
      "file_path": file_path,
      "columns": non_empty[0],
      "row_count": max(0, len(non_empty) - 1),
      "sample_rows": non_empty[1:6],
  }


def parse_xml_payload(
    text: str, *, file_path: str = "data.xml"
) -> dict[str, Any]:
  try:
    root = ET.fromstring(text)
  except ET.ParseError as exc:
    raise ParserError(
        "INVALID_XML", f"Malformed XML in {file_path!r}: {exc}"
    ) from exc
  return {
      "kind": "xml",
      "file_path": file_path,
      "root_tag": root.tag,
      "child_count": len(list(root)),
      "child_tags": [c.tag for c in list(root)[:25]],
  }


def parse_result_payload(
    raw_bytes: bytes,
    *,
    file_path: str,
    kind: str = "auto",
) -> dict[str, Any]:
  """Dispatches `raw_bytes` to the requested or inferred CST result parser."""
  req_kind = (kind or "auto").strip().lower()
  if req_kind not in SUPPORTED_RESULT_KINDS:
    raise ParserError(
        "UNSUPPORTED_RESULT_KIND",
        f"Unsupported result kind {kind!r}; expected one of"
        f" {sorted(SUPPORTED_RESULT_KINDS)}.",
    )
  resolved_kind = (
      infer_result_kind(file_path, raw_bytes[:2048])
      if req_kind == "auto"
      else req_kind
  )
  if resolved_kind == "cst_archive":
    return parse_cst_archive(raw_bytes, file_path=file_path)

  text = raw_bytes.decode("utf-8", errors="replace")
  if resolved_kind == "touchstone":
    return parse_touchstone(text, file_path=file_path)
  if resolved_kind == "spice_subckt":
    return parse_spice_subckt(text, file_path=file_path)
  if resolved_kind == "idem_log":
    return parse_idem_log(text, file_path=file_path)
  if resolved_kind == "ascii_1d":
    return parse_ascii_1d(text, file_path=file_path)
  if resolved_kind == "csv":
    return parse_csv_payload(text, file_path=file_path)
  if resolved_kind == "xml":
    return parse_xml_payload(text, file_path=file_path)
  return parse_solver_log(text, file_path=file_path)


def diagnose_batch_execution(
    returncode: int | None,
    stdout: str,
    stderr: str,
    *,
    acceptable_returncodes: Sequence[int] = (0,),
    has_artifacts: bool = False,
    status: str | None = None,
) -> dict[str, Any]:
  """Classifies batch stdout/stderr and exit codes into actionable hints."""
  combined = f"{stdout}\n{stderr}".lower()
  allowed = set(acceptable_returncodes or (0,))
  norm_status = status.strip().upper() if status else None

  if returncode is None and norm_status in (None, "QUEUED", "RUNNING"):
    return {
        "state": "running",
        "ok": True,
        "summary": "Process is still running.",
        "hints": [],
    }

  hints: list[str] = []
  if "res=5" in combined or "pcbimport" in combined:
    hints.append(
        "PCB import error res=5 indicates reversed cutout winding: ensure outer"
        " contours are counter-clockwise and inner holes are clockwise."
    )
  if "no license" in combined or "flexnet licensing error" in combined:
    hints.append(
        "License checkout failed; run `check_license` to verify FlexNet seat"
        " availability."
    )
  if "--hide" in combined and "timeout" in combined:
    hints.append(
        "Never pass '--hide' to Python `DesignEnvironment.new()`; use"
        " `de.set_quiet_mode(True)` instead."
    )

  if returncode is None:
    is_ok = norm_status in ("COMPLETED", "SUCCEEDED")
    if norm_status == "CANCELLED":
      state, summary = "cancelled", "Process was cancelled."
    elif is_ok:
      state = "completed"
      summary = "Exit code was not recorded; check outputs to verify the run."
    else:
      state = "failed"
      summary = (
          "Process ended without a readable exit-code record; check logs and"
          " outputs."
      )
  elif returncode == 1 and 1 in allowed:
    is_ok, state = True, "completed"
    summary = (
        "IdEM CLI exited with code 1 (normal IdEM completion convention)"
        + (" with output artifacts verified." if has_artifacts else ".")
    )
  elif returncode in allowed:
    is_ok, state = True, "completed"
    summary = f"Completed cleanly (returncode={returncode})."
  else:
    is_ok, state = False, "failed"
    summary = f"Process failed with returncode={returncode}."

  return {
      "state": state,
      "ok": is_ok,
      "returncode": returncode,
      "acceptable_returncodes": sorted(allowed),
      "has_artifacts": has_artifacts,
      "summary": summary,
      "hints": hints,
  }
