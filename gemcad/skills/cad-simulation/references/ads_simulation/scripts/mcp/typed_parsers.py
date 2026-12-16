"""Deterministic binary/ASCII dataset, CITIfile, Touchstone, and log parsers.

Provides pure-stdlib parsers and passivity/causality/silent-failure diagnostics
for the typed Keysight ADS MCP workflow tools (`CL-A3`):
  - Binary `EEsof dataset` (`.ds`), `dsdump` ASCII dumps, and `DATASET/IVAR`
    structured ASCII datasets
  - Momentum CITIfiles (`.afs` / `.cti`) and mesh/matrix statistics (`.stm` /
    `.sta`)
  - Touchstone v1/v2 S-parameter files (`.sNp` / `.ts`) with singular-value
    passivity, reciprocity, DC/Nyquist coverage, and insertion/return-loss
    audits
  - Two-port S-parameter transmission-line parameter extraction (`Z0`,
    `E_eff`, electrical length, attenuation, group/phase delay)
  - Silent `rc=0` solver failure detection across `stdout`, `stderr`,
    `logFile.txt`, and expected output artifacts.
"""

from __future__ import annotations

import cmath
from collections.abc import Mapping, Sequence
import dataclasses
import math
import pathlib
import re
import struct
from typing import Any

if __package__:
  from . import parsers
else:
  import parsers  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top

_C_LIGHT_M_PER_S = 299_792_458.0

_TOUCHSTONE_EXT_RE = re.compile(r"^\.s(\d+)p$", re.IGNORECASE)
_SPARAM_NAME_RE = re.compile(
    r"^(?:[A-Za-z0-9_]+\.)?(?:S|S_50)\s*[\[\(]\s*(\d+)\s*,\s*(\d+)\s*[\]\)]$",
    re.IGNORECASE,
)
_SPARAM_COMPACT_RE = re.compile(r"^S(\d)(\d)$", re.IGNORECASE)
_PORTZ_NAME_RE = re.compile(
    r"^(?:[A-Za-z0-9_]+\.)?(?:PortZ|Z0|PORTZ)\s*[\[\(]\s*(\d+)\s*[\]\)]$",
    re.IGNORECASE,
)

_BINARY_SECTOR_BYTES = 0x200
_RECORD_24B_STRUCT = struct.Struct("<ddQ")


def _is_valid_24b_tag(tag: int) -> bool:
  """Returns True for valid 24-byte `EEsof dataset` record tags."""
  return (tag & 0x7FFFF0FFFFFFFFFF) == 0x0000000100000000


def _is_complex_24b_tag(tag: int) -> bool:
  """Returns True when a 24-byte record tag marks a complex phasor."""
  return _is_valid_24b_tag(tag) and (tag & 0x0000FF0000000000) != 0


_HPVAR_BLOCK_RE = re.compile(rb"HPvar_([A-Za-z0-9_.$]+)\x00")
_BIN_SYM_DECL_RE = re.compile(
    rb"([A-Za-z_][A-Za-z0-9_.\[\],()]{0,63})\x00flags\x00"
    rb"([A-Za-z0-9_-]+)\s+type=([A-Za-z0-9_-]+)\s+indep=(yes|no)"
)
_MOM_FILLED_SYMS_RE = re.compile(
    rb"HPvar_([A-Za-z0-9_.$]+)\x00status\x00filled\x00"
    rb"((?:[A-Za-z_][A-Za-z0-9_.\[\],()]{0,63}\x00)+)"
)

_SILENT_LICENSE_MODAL_RE = re.compile(
    r"(?i)(?:keysight\s+license\s+warning|license\s+warning\s+dialog)"
)
_SILENT_LICENSE_DENIAL_RE = re.compile(
    r"(?i)(?:no\s+such\s+feature\s+exists|cannot\s+connect\s+to\s+license"
    r"|license\s+checkout\s+failed|unable\s+to\s+obtain\s+license"
    r"|flexnet\s+licensing\s+error:\s*-\d+|feature\s+\S+\s+is\s+not\s+available"
    r"|all\s+licenses\s+are\s+in\s+use)"
)
_SILENT_SOLVER_ERR_RE = re.compile(
    r"(?i)(?:error\s+detected\s+by\s+hpeesofsim|fatal\s+error\b"
    r"|syntax\s+error\b|analysis\s+\S*\s*aborted|simulation\s+aborted"
    r"|singular\s+matrix|segmentation\s+fault|access\s+violation"
    r"|momengine.*error|adsmomwrapper.*failed|failed\s+to\s+open\s+project)"
)

_FREQ_MULTIPLIERS: dict[str, float] = {
    "HZ": 1.0,
    "KHZ": 1e3,
    "MHZ": 1e6,
    "GHZ": 1e9,
    "THZ": 1e12,
}


class TypedParseError(ValueError):
  """Structured parser or audit validation error."""

  def __init__(self, code: str, message: str) -> None:
    super().__init__(message)
    self.code = code
    self.message = message

  def to_dict(self) -> dict[str, str]:
    return {"code": self.code, "message": self.message}


@dataclasses.dataclass(frozen=True)
class TouchstoneSamples:
  """Parsed Touchstone header metadata and complex N-port matrix samples."""

  file_path: str
  port_count: int
  frequency_unit: str
  parameter_type: str
  data_format: str
  reference_z0_ohm: float
  frequencies_hz: tuple[float, ...]
  matrices: tuple[tuple[tuple[complex, ...], ...], ...]
  comments: tuple[str, ...]
  nan_or_inf_count: int


def _db20(val: complex) -> float:
  return 20.0 * math.log10(max(abs(val), 1e-16))


def _pair_to_complex(a: float, b: float, fmt: str) -> complex:
  fmt_u = fmt.upper()
  if fmt_u == "RI":
    return complex(a, b)
  ang = math.radians(b)
  mag = 10.0 ** (a / 20.0) if fmt_u == "DB" else a
  return complex(mag * math.cos(ang), mag * math.sin(ang))


def _canonical_sparam_ij(name: str) -> tuple[int, int] | None:
  cleaned = name.strip()
  m = _SPARAM_NAME_RE.match(cleaned)
  if m:
    return int(m.group(1)), int(m.group(2))
  m2 = _SPARAM_COMPACT_RE.match(cleaned)
  if m2:
    return int(m2.group(1)), int(m2.group(2))
  return None


def _parse_complex_token(tok: str) -> complex | None:
  s = tok.strip()
  if not s:
    return None
  if s.startswith("(") and s.endswith(")") and "," in s:
    left, right = s[1:-1].split(",", 1)
    try:
      return complex(float(left.strip()), float(right.strip()))
    except ValueError:
      return None
  if "," in s:
    left, right = s.split(",", 1)
    try:
      return complex(float(left.strip()), float(right.strip()))
    except ValueError:
      return None
  try:
    return complex(float(s), 0.0)
  except ValueError:
    return None


def _summarize_sparam_series(
    freqs_hz: Sequence[float],
    sparam_map: Mapping[tuple[int, int], Sequence[complex]],
) -> dict[str, Any]:
  """Computes passivity, reciprocity, and dB bounds from S-parameter curves."""
  if not sparam_map:
    return {}
  max_port = max(max(i, j) for i, j in sparam_map.keys())
  n_pts = min(len(v) for v in sparam_map.values())
  if freqs_hz:
    n_pts = min(n_pts, len(freqs_hz))
  if n_pts <= 0 or max_port <= 0:
    return {}

  s11_vals = sparam_map.get((1, 1), ())
  s21_vals = sparam_map.get((2, 1), ())
  s11_db = [_db20(v) for v in s11_vals[:n_pts]]
  s21_db = [_db20(v) for v in s21_vals[:n_pts]]

  max_sv = 0.0
  violations = 0
  reciprocity_delta = 0.0
  full_grid = all(
      (r, c) in sparam_map
      for r in range(1, max_port + 1)
      for c in range(1, max_port + 1)
  )
  if full_grid:
    for idx in range(n_pts):
      mat = [
          [sparam_map[(r, c)][idx] for c in range(1, max_port + 1)]
          for r in range(1, max_port + 1)
      ]
      sv = parsers._max_singular_value_nxn(mat)  # pylint: disable=protected-access
      if sv > max_sv:
        max_sv = sv
      if sv > 1.0001:
        violations += 1
      for r in range(max_port):
        for c in range(r + 1, max_port):
          d = abs(mat[r][c] - mat[c][r])
          if d > reciprocity_delta:
            reciprocity_delta = d
  else:
    for seq in sparam_map.values():
      for val in seq[:n_pts]:
        mag = abs(val)
        if mag > max_sv:
          max_sv = mag
        if mag > 1.0001:
          violations += 1

  out: dict[str, Any] = {
      "port_count": max_port,
      "max_singular_value": round(max_sv, 6),
      "passivity_violation_count": violations,
      "passivity_ok": violations == 0,
      "reciprocity_max_delta": round(reciprocity_delta, 8),
  }
  if s11_db:
    out["s11_min_db"] = round(min(s11_db), 6)
    out["s11_max_db"] = round(max(s11_db), 6)
  if s21_db:
    out["s21_min_db"] = round(min(s21_db), 6)
    out["s21_max_db"] = round(max(s21_db), 6)
  return out


# ---------------------------------------------------------------------------
# 1. ADS Dataset (`.ds`) Parser: Binary `EEsof dataset` + `dsdump` + ASCII
# ---------------------------------------------------------------------------
def _scan_eesof_24b_runs(
    raw_bytes: bytes,
) -> list[list[tuple[float, float, int]]]:
  """Scans 512-byte sectors for contiguous 24-byte `(re, im, tag)` tables."""
  runs: list[list[tuple[float, float, int]]] = []
  n_len = len(raw_bytes)
  visited_end = 0
  for sec_off in range(0, n_len - 24 + 1, _BINARY_SECTOR_BYTES):
    if sec_off < visited_end:
      continue
    re0, im0, tag0 = _RECORD_24B_STRUCT.unpack_from(raw_bytes, sec_off)
    if not _is_valid_24b_tag(tag0):
      continue
    if not (math.isfinite(re0) and math.isfinite(im0)):
      continue
    if abs(re0) > 1e30 or abs(im0) > 1e30:
      continue

    cur: list[tuple[float, float, int]] = []
    pos = sec_off
    while pos + 24 <= n_len:
      r_v, i_v, t_v = _RECORD_24B_STRUCT.unpack_from(raw_bytes, pos)
      if not _is_valid_24b_tag(t_v):
        break
      if not (math.isfinite(r_v) and math.isfinite(i_v)):
        break
      if abs(r_v) > 1e30 or abs(i_v) > 1e30:
        break
      cur.append((r_v, i_v, t_v))
      pos += 24
    if cur:
      runs.append(cur)
      visited_end = pos
  return runs


def _extract_binary_ds_symbols_and_runs(
    raw_bytes: bytes,
) -> tuple[
    list[str],
    list[str],
    list[str],
    str,
    list[str],
    list[float],
    list[tuple[float, float, int]],
]:
  """Extracts symbol metadata and primary `(freqs, dep_records)` from binary `.ds`."""
  blocks: list[str] = []
  block_positions: list[tuple[int, str]] = []
  for m in _HPVAR_BLOCK_RE.finditer(raw_bytes):
    bname = m.group(1).decode("ascii", errors="ignore")
    if bname == "top_0":
      continue
    if bname not in blocks:
      blocks.append(bname)
    block_positions.append((m.start(), bname))

  ivar_names: list[str] = []
  dvar_names: list[str] = []
  block_vars: dict[str, dict[str, list[str]]] = {
      b: {"indep": [], "dep": []} for b in blocks
  }

  for m in _BIN_SYM_DECL_RE.finditer(raw_bytes):
    vname = m.group(1).decode("ascii", errors="ignore")
    is_indep = m.group(4) == b"yes"
    pos = m.start()
    owner_block = blocks[0] if blocks else "default"
    for b_pos, b_name in block_positions:
      if b_pos <= pos:
        owner_block = b_name
      else:
        break
    block_vars.setdefault(owner_block, {"indep": [], "dep": []})
    if is_indep:
      if vname not in ivar_names:
        ivar_names.append(vname)
      block_vars[owner_block]["indep"].append(vname)
    else:
      if vname not in dvar_names:
        dvar_names.append(vname)
      block_vars[owner_block]["dep"].append(vname)

  # Momentum `.ds` stores `HPvar_<block>\0status\0filled\0freq\0S[1,1]\0...`
  for m in _MOM_FILLED_SYMS_RE.finditer(raw_bytes):
    bname = m.group(1).decode("ascii", errors="ignore")
    if bname not in blocks:
      blocks.append(bname)
    block_vars.setdefault(bname, {"indep": [], "dep": []})
    raw_list = [
        tok.decode("ascii", errors="ignore")
        for tok in m.group(2).split(b"\x00")
        if tok
    ]
    for idx_tok, tok in enumerate(raw_list):
      if idx_tok == 0 or tok.lower() in ("freq", "time", "temp", "vdc"):
        if tok not in ivar_names:
          ivar_names.append(tok)
        if tok not in block_vars[bname]["indep"]:
          block_vars[bname]["indep"].append(tok)
      else:
        if tok not in dvar_names:
          dvar_names.append(tok)
        if tok not in block_vars[bname]["dep"]:
          block_vars[bname]["dep"].append(tok)

  primary_indep_name = ivar_names[0] if ivar_names else "freq"
  primary_dep_names: list[str] = []
  for bname in blocks:
    b_indep = block_vars.get(bname, {}).get("indep", [])
    b_dep = block_vars.get(bname, {}).get("dep", [])
    if (
        b_indep
        and b_dep
        and any(_canonical_sparam_ij(vn) is not None for vn in b_dep)
    ):
      primary_indep_name = b_indep[0]
      primary_dep_names = list(b_dep)
      break
  if not primary_dep_names:
    for bname in blocks:
      b_indep = block_vars.get(bname, {}).get("indep", [])
      b_dep = block_vars.get(bname, {}).get("dep", [])
      if b_indep and b_dep:
        primary_indep_name = b_indep[0]
        primary_dep_names = list(b_dep)
        break

  runs = _scan_eesof_24b_runs(raw_bytes)
  freqs_hz: list[float] = []
  dep_records: list[tuple[float, float, int]] = []

  # 1. Contiguous `(indep_run, dep_run)` pair (standard `hpeesofsim` & small `.ds`).
  for idx, run in enumerate(runs):
    if not all(
        t == 0x0000000100000000 and abs(im) <= 1e-30 for _, im, t in run
    ):
      continue
    vals = [r for r, _, _ in run]
    if len(vals) >= 2 and any(
        vals[k] > vals[k + 1] for k in range(len(vals) - 1)
    ):
      continue
    if idx + 1 < len(runs):
      next_run = runs[idx + 1]
      m_pts = len(vals)
      if m_pts > 0 and len(next_run) >= m_pts and len(next_run) % m_pts == 0:
        k_cols = len(next_run) // m_pts
        has_complex = any(
            _is_complex_24b_tag(t) or abs(im) > 1e-30 for _, im, t in next_run
        )
        if (
            not freqs_hz
            or has_complex
            or (primary_dep_names and k_cols == len(primary_dep_names))
        ):
          freqs_hz = vals
          dep_records = next_run
          if has_complex and (
              not primary_dep_names or k_cols == len(primary_dep_names)
          ):
            break

  # 2. Paged Momentum `.ds` (`thru_mom_a.ds`): `freq` run may follow paged dep runs.
  if not freqs_hz and runs:
    indep_candidates: list[tuple[int, list[float]]] = []
    for idx, run in enumerate(runs):
      if all(
          t == 0x0000000100000000 and abs(im) <= 1e-30 and r >= 0.0
          for r, im, t in run
      ):
        vals = [r for r, _, _ in run]
        if (
            vals
            and max(vals) >= 1e3
            and all(vals[k] < vals[k + 1] for k in range(len(vals) - 1))
        ):
          indep_candidates.append((idx, vals))
    if indep_candidates:
      best_idx, best_freqs = max(
          indep_candidates, key=lambda item: len(item[1])
      )
      freqs_hz = best_freqs
      m_pts = len(freqs_hz)
      k_expected = len(primary_dep_names)
      other_records: list[tuple[float, float, int]] = []
      for idx, run in enumerate(runs):
        if idx != best_idx:
          other_records.extend(run)
      if k_expected > 0 and len(other_records) >= m_pts * k_expected:
        dep_records = other_records[: m_pts * k_expected]

  return (
      blocks,
      ivar_names,
      dvar_names,
      primary_indep_name,
      primary_dep_names,
      freqs_hz,
      dep_records,
  )


def _parse_binary_eesof_dataset(
    raw_bytes: bytes, file_path: str
) -> dict[str, Any]:
  """Decodes native Keysight binary `EEsof dataset` blocks and 24-byte arrays."""
  (
      blocks,
      ivar_names,
      dvar_names,
      primary_indep_name,
      primary_dep_names,
      freqs_hz,
      dep_records,
  ) = _extract_binary_ds_symbols_and_runs(raw_bytes)

  sparam_series: dict[tuple[int, int], list[complex]] = {}
  s50_series: dict[tuple[int, int], list[complex]] = {}
  dvar_samples: dict[str, list[Any]] = {}
  ivar_samples: dict[str, list[float]] = {}
  port_z0_ohm: float | None = None

  if freqs_hz:
    ivar_samples[primary_indep_name] = [round(v, 6) for v in freqs_hz[:12]]
    m_pts = len(freqs_hz)
    if (
        dep_records
        and len(dep_records) >= m_pts
        and len(dep_records) % m_pts == 0
    ):
      k_cols = len(dep_records) // m_pts
      col_names = (
          primary_dep_names
          if len(primary_dep_names) == k_cols
          else [
              dvar_names[c] if c < len(dvar_names) else f"col_{c}"
              for c in range(k_cols)
          ]
      )
      for col_idx, cname in enumerate(col_names):
        col_records = [
            dep_records[pt * k_cols + col_idx] for pt in range(m_pts)
        ]
        ij = _canonical_sparam_ij(cname)
        if ij is not None:
          c_list = [complex(r, im) for r, im, _ in col_records]
          if cname.upper().startswith("S_50"):
            s50_series[ij] = c_list
          else:
            sparam_series[ij] = c_list
          dvar_samples[cname] = [
              [round(c.real, 8), round(c.imag, 8)] for c in c_list[:8]
          ]
        else:
          if (
              _PORTZ_NAME_RE.match(cname)
              and col_records
              and port_z0_ohm is None
              and col_records[0][0] > 0
          ):
            port_z0_ohm = round(col_records[0][0], 6)
          if any(
              _is_complex_24b_tag(t) or abs(im) > 0.0
              for _, im, t in col_records
          ):
            dvar_samples[cname] = [
                [round(r, 8), round(im, 8)] for r, im, _ in col_records[:8]
            ]
          else:
            dvar_samples[cname] = [round(r, 8) for r, _, _ in col_records[:8]]

  # Fallback header scan if non-standard binary `.ds` lacked `flags` records.
  if not ivar_names and not dvar_names:
    fallback = parsers.parse_result_payload(
        raw_bytes, file_path=file_path, kind="dataset"
    )
    ivar_names = list(fallback.get("independent_vars") or [])
    dvar_names = list(fallback.get("dependent_vars") or [])

  point_count = len(freqs_hz)
  chosen_sp = s50_series if s50_series else sparam_series
  sp_summary = _summarize_sparam_series(freqs_hz, chosen_sp)
  norm_stem = (
      pathlib.Path(file_path.replace("\\", "/")).stem
      if file_path
      else "dataset"
  )
  out: dict[str, Any] = {
      "kind": "dataset",
      "format": "eesof_binary",
      "file_path": file_path,
      "dataset_name": norm_stem,
      "is_binary": True,
      "byte_size": len(raw_bytes),
      "blocks": blocks,
      "independent_vars": ivar_names,
      "dependent_vars": dvar_names,
      "point_count": point_count,
      "freq_min_hz": min(freqs_hz) if freqs_hz else None,
      "freq_max_hz": max(freqs_hz) if freqs_hz else None,
      "reference_impedance_ohms": port_z0_ohm or 50.0,
      "ivar_samples": ivar_samples,
      "dvar_samples": dvar_samples,
  }
  out.update(sp_summary)
  return out


def _parse_dsdump_ascii(text: str, file_path: str) -> dict[str, Any]:
  """Parses ASCII `dsdump` output (`* Vectorset name: ...`)."""
  blocks: list[str] = []
  ivar_names: list[str] = []
  dvar_names: list[str] = []
  freqs_hz: list[float] = []
  for raw_ln in text.splitlines():
    ln = raw_ln.strip()
    if not ln:
      continue
    if ln.startswith("* Vectorset name:"):
      bname = ln.split(":", 1)[1].strip()
      if bname and bname != "top_0" and bname not in blocks:
        blocks.append(bname)
    elif ln.lower().startswith("independent ") and ":" in ln:
      vname = ln.split(":", 1)[1].strip().split()[0]
      if vname and vname not in ivar_names:
        ivar_names.append(vname)
    elif ln.lower().startswith("dependent ") and ":" in ln:
      vname = ln.split(":", 1)[1].strip().split()[0]
      if vname and vname not in dvar_names:
        dvar_names.append(vname)
    elif re.match(r"^\d+\s+[-+]?\d", ln):
      parts = ln.split()
      if len(parts) >= 2:
        try:
          val = float(parts[1])
          if val >= 0.0:
            freqs_hz.append(val)
        except ValueError:
          pass
  return {
      "kind": "dataset",
      "format": "dsdump_ascii",
      "file_path": file_path,
      "dataset_name": (
          pathlib.Path(file_path.replace("\\", "/")).stem
          if file_path
          else "dataset"
      ),
      "is_binary": False,
      "byte_size": len(text.encode("utf-8")),
      "blocks": blocks,
      "independent_vars": ivar_names,
      "dependent_vars": dvar_names,
      "point_count": len(freqs_hz),
      "freq_min_hz": min(freqs_hz) if freqs_hz else None,
      "freq_max_hz": max(freqs_hz) if freqs_hz else None,
  }


def parse_ads_dataset(raw_bytes: bytes, file_path: str = "") -> dict[str, Any]:
  """Parses a binary `EEsof dataset`, `dsdump` text, or ASCII `.ds` file."""
  if not raw_bytes:
    raise TypedParseError("EMPTY_DATASET", "ADS dataset file is empty.")

  is_binary = raw_bytes.startswith(b"EEsof dataset") or (
      raw_bytes[:512].count(0) > 0
  )
  if is_binary:
    return _parse_binary_eesof_dataset(raw_bytes, file_path)

  text = raw_bytes.decode("utf-8", errors="replace")
  if "* Vectorset name:" in text:
    return _parse_dsdump_ascii(text, file_path)

  base = parsers.parse_result_payload(
      raw_bytes, file_path=file_path or "dataset.ds", kind="dataset"
  )
  # Extract numeric frequency span and complex S-parameters from ASCII `.ds`.
  ivars_raw: dict[str, list[str]] = {}
  dvars_raw: dict[str, list[str]] = {}
  for raw_ln in text.splitlines():
    ln = raw_ln.strip()
    if not ln or ln.startswith("#") or ln.startswith("!"):
      continue
    parts = ln.split()
    head = parts[0].upper()
    if head == "IVAR" and len(parts) >= 2:
      ivars_raw[parts[1]] = parts[2:]
    elif head == "DVAR" and len(parts) >= 2:
      dvars_raw[parts[1]] = parts[2:]

  if not base.get("independent_vars") and not base.get("dependent_vars"):
    raise TypedParseError(
        "INVALID_DATASET",
        f"Unrecognized or empty ASCII dataset in {file_path!r}.",
    )

  freqs_hz: list[float] = []
  for iv_name, toks in ivars_raw.items():
    if iv_name.lower() in ("freq", "frequency", "f") or not freqs_hz:
      parsed_f: list[float] = []
      for t in toks:
        try:
          parsed_f.append(float(t))
        except ValueError:
          pass
      if parsed_f:
        freqs_hz = parsed_f
        if iv_name.lower() in ("freq", "frequency", "f"):
          break

  sparam_series: dict[tuple[int, int], list[complex]] = {}
  for dv_name, toks in dvars_raw.items():
    ij = _canonical_sparam_ij(dv_name)
    if ij is None:
      continue
    c_vals = [
        c for c in (_parse_complex_token(t) for t in toks) if c is not None
    ]
    if c_vals:
      sparam_series[ij] = c_vals

  out = dict(base)
  out["format"] = "structured_ascii"
  out["freq_min_hz"] = min(freqs_hz) if freqs_hz else None
  out["freq_max_hz"] = max(freqs_hz) if freqs_hz else None
  out.update(_summarize_sparam_series(freqs_hz, sparam_series))
  return out


def extract_sparam_from_dataset_bytes(
    raw_bytes: bytes,
) -> tuple[list[float], dict[tuple[int, int], list[complex]], float]:
  """Returns `(freqs_hz, {(i,j): [complex, ...]}, z0_ohm)` from `.ds` bytes."""
  if not raw_bytes:
    return [], {}, 50.0
  is_binary = raw_bytes.startswith(b"EEsof dataset") or (
      raw_bytes[:512].count(0) > 0
  )
  if is_binary:
    (
        _,
        _,
        dvar_names,
        _,
        primary_dep_names,
        freqs,
        dep_records,
    ) = _extract_binary_ds_symbols_and_runs(raw_bytes)
    if not freqs or not dep_records:
      return [], {}, 50.0
    m_pts = len(freqs)
    if len(dep_records) < m_pts or len(dep_records) % m_pts != 0:
      return freqs, {}, 50.0
    k_cols = len(dep_records) // m_pts
    col_names = (
        primary_dep_names
        if len(primary_dep_names) == k_cols
        else [
            dvar_names[c] if c < len(dvar_names) else f"col_{c}"
            for c in range(k_cols)
        ]
    )
    s50: dict[tuple[int, int], list[complex]] = {}
    sp: dict[tuple[int, int], list[complex]] = {}
    z0 = 50.0
    for c_idx, cname in enumerate(col_names):
      recs = [dep_records[pt * k_cols + c_idx] for pt in range(m_pts)]
      ij = _canonical_sparam_ij(cname)
      if ij is not None:
        c_list = [complex(r, im) for r, im, _ in recs]
        if cname.upper().startswith("S_50"):
          s50[ij] = c_list
        else:
          sp[ij] = c_list
      elif _PORTZ_NAME_RE.match(cname) and recs and recs[0][0] > 0:
        z0 = recs[0][0]
    return freqs, (s50 if s50 else sp), z0

  text = raw_bytes.decode("utf-8", errors="replace")
  freqs_ascii: list[float] = []
  sp_ascii: dict[tuple[int, int], list[complex]] = {}
  for raw_ln in text.splitlines():
    parts = raw_ln.strip().split()
    if len(parts) < 2:
      continue
    if parts[0].upper() == "IVAR" and parts[1].lower() in (
        "freq",
        "frequency",
        "f",
    ):
      for t in parts[2:]:
        try:
          freqs_ascii.append(float(t))
        except ValueError:
          pass
    elif parts[0].upper() == "DVAR":
      ij = _canonical_sparam_ij(parts[1])
      if ij is not None:
        sp_ascii[ij] = [
            c
            for c in (_parse_complex_token(t) for t in parts[2:])
            if c is not None
        ]
  return freqs_ascii, sp_ascii, 50.0


# ---------------------------------------------------------------------------
# 2. Momentum CITIfile (`.afs` / `.cti`) & Statistics (`.stm` / `.sta`)
# ---------------------------------------------------------------------------
def parse_citifile_afs(
    raw_bytes_or_text: bytes | str, file_path: str = ""
) -> dict[str, Any]:
  """Parses a Momentum CITIfile (`.afs` / `.cti`) with S-parameter metrics."""
  text = (
      raw_bytes_or_text.decode("utf-8", errors="replace")
      if isinstance(raw_bytes_or_text, bytes)
      else raw_bytes_or_text
  )
  lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
  if not lines or not any(
      ln.upper().startswith("CITIFILE") for ln in lines[:12]
  ):
    raise TypedParseError(
        "INVALID_CITIFILE",
        f"File {file_path!r} does not start with a valid CITIFILE header.",
    )

  version = "A.01.00"
  pkg_name = ""
  nbr_ports_const = 0
  ivars: list[dict[str, Any]] = []
  data_decls: list[dict[str, str]] = []
  var_values: list[float] = []
  data_blocks: list[list[str]] = []

  in_var_list = False
  in_data_block = False
  current_block: list[str] = []

  for ln in lines:
    if ln.startswith("!") or ln.startswith("#"):
      continue
    up = ln.upper()
    if up.startswith("CITIFILE"):
      parts = ln.split(maxsplit=1)
      version = parts[1].strip() if len(parts) > 1 else "A.01.00"
    elif up.startswith("NAME"):
      parts = ln.split(maxsplit=1)
      pkg_name = parts[1].strip() if len(parts) > 1 else ""
    elif up.startswith("CONSTANT "):
      parts = ln.split()
      if len(parts) >= 3 and parts[1].upper() == "NBR_OF_PORTS":
        try:
          nbr_ports_const = int(parts[2])
        except ValueError:
          pass
    elif up.startswith("VAR "):
      parts = ln.split()
      cnt = 0
      if len(parts) >= 4:
        try:
          cnt = int(parts[3])
        except ValueError:
          cnt = 0
      ivars.append({
          "name": parts[1] if len(parts) > 1 else "freq",
          "format": parts[2] if len(parts) > 2 else "MAG",
          "count": cnt,
      })
    elif up.startswith("DATA "):
      parts = ln.split()
      if len(parts) >= 2:
        data_decls.append({
            "name": parts[1],
            "format": parts[2] if len(parts) >= 3 else "RI",
        })
    elif up == "VAR_LIST_BEGIN":
      in_var_list = True
    elif up == "VAR_LIST_END":
      in_var_list = False
    elif up == "BEGIN":
      in_data_block = True
      current_block = []
    elif up == "END":
      if in_data_block:
        data_blocks.append(current_block)
      in_data_block = False
    elif in_var_list:
      try:
        var_values.append(float(ln.split()[0]))
      except ValueError:
        pass
    elif in_data_block:
      current_block.append(ln)

  # Decode S_50[i,j] (preferred 50-ohm normalized) or S[i,j] blocks.
  s50_map: dict[tuple[int, int], list[complex]] = {}
  s_raw_map: dict[tuple[int, int], list[complex]] = {}
  nan_or_inf_count = 0

  for decl, blk in zip(data_decls, data_blocks):
    dname = decl["name"]
    dfmt = decl["format"].upper()
    ij = _canonical_sparam_ij(dname)
    if ij is None:
      continue
    c_vals: list[complex] = []
    for row in blk:
      toks = [t.strip() for t in row.replace(",", " ").split() if t.strip()]
      if len(toks) < 2:
        continue
      try:
        a = float(toks[0])
        b = float(toks[1])
      except ValueError:
        continue
      if not (math.isfinite(a) and math.isfinite(b)):
        nan_or_inf_count += 1
      c_vals.append(_pair_to_complex(a, b, dfmt))
    if dname.upper().startswith("S_50"):
      s50_map[ij] = c_vals
    elif dname.upper().startswith("S[") or dname.upper().startswith("S("):
      s_raw_map[ij] = c_vals

  chosen_sp = s50_map if s50_map else s_raw_map
  point_count = len(var_values)
  if point_count == 0 and data_blocks:
    point_count = len(data_blocks[0])
  if point_count == 0 and ivars:
    point_count = int(ivars[0].get("count", 0))

  sp_summary = _summarize_sparam_series(var_values, chosen_sp)
  port_count = int(sp_summary.get("port_count") or nbr_ports_const or 0)

  out: dict[str, Any] = {
      "kind": "citifile",
      "format": "citifile_afs",
      "file_path": file_path,
      "version": version,
      "package_name": pkg_name,
      "port_count": port_count,
      "independent_vars": [iv["name"] for iv in ivars],
      "dependent_vars": [d["name"] for d in data_decls],
      "data_names": [d["name"] for d in data_decls],
      "point_count": point_count,
      "block_count": len(data_blocks),
      "freq_min_hz": min(var_values) if var_values else None,
      "freq_max_hz": max(var_values) if var_values else None,
      "var_min": min(var_values) if var_values else None,
      "var_max": max(var_values) if var_values else None,
      "nan_or_inf_count": nan_or_inf_count,
  }
  out.update(sp_summary)
  return out


def parse_momentum_stats(
    *, stm_text: str = "", sta_text: str = ""
) -> dict[str, Any]:
  """Extracts Momentum mesh cell counts (`.stm`) and MoM matrix stats (`.sta`)."""
  stats: dict[str, Any] = {}
  combined_mesh = f"{stm_text}\n{sta_text}"
  rect_hits = [
      int(v)
      for v in re.findall(r"(?i)Rectangular\s+cells\s*:\s*(\d+)", combined_mesh)
  ]
  tri_hits = [
      int(v)
      for v in re.findall(r"(?i)Triangular\s+cells\s*:\s*(\d+)", combined_mesh)
  ]
  via_hits = [
      int(v) for v in re.findall(r"(?i)Via\s+cells\s*:\s*(\d+)", combined_mesh)
  ]
  edge_hits = [
      int(v)
      for v in re.findall(r"(?i)Edge\s+currents\s*:\s*(\d+)", combined_mesh)
  ]

  if rect_hits:
    stats["rectangular_cells"] = max(rect_hits)
  if tri_hits:
    stats["triangular_cells"] = max(tri_hits)
  if via_hits:
    stats["via_cells"] = max(via_hits)
  if edge_hits:
    stats["edge_currents"] = max(edge_hits)
  if any(
      k in stats for k in ("rectangular_cells", "triangular_cells", "via_cells")
  ):
    stats["total_cells"] = (
        int(stats.get("rectangular_cells", 0))
        + int(stats.get("triangular_cells", 0))
        + int(stats.get("via_cells", 0))
    )

  if sta_text:
    m_mat = re.search(r"(?i)Matrix\s+size\s*:\s*(\d+)", sta_text)
    m_red = re.search(
        r"(?i)(?:Reduced\s+matrix\s+size\s*:\s*(\d+)|Matrix\s+size\s*:\s*\d+\s*\(\s*reduced\s*:\s*(\d+)\s*\))",
        sta_text,
    )
    freq_matches = re.findall(
        r"(?i)SIMULATION\s+FREQUENCY\s*=\s*([0-9.eE+-]+)\s*([A-Za-z]+)",
        sta_text,
    )
    if m_mat:
      stats["matrix_size"] = int(m_mat.group(1))
    if m_red:
      stats["reduced_matrix_size"] = int(m_red.group(1) or m_red.group(2))
    if freq_matches:
      stats["simulated_frequency_count"] = len(freq_matches)
  return stats


# ---------------------------------------------------------------------------
# 3. Touchstone v1/v2 Parser & Passivity / Causality / Bandwidth Auditor
# ---------------------------------------------------------------------------
def parse_touchstone_samples(
    raw_bytes: bytes, file_path: str = ""
) -> TouchstoneSamples:
  """Parses Touchstone v1/v2 bytes into complex `N x N` matrices vs frequency."""
  if not raw_bytes:
    raise TypedParseError("EMPTY_TOUCHSTONE", "Touchstone file is empty.")

  text = raw_bytes.decode("utf-8", errors="replace")
  ext = pathlib.Path(file_path).suffix if file_path else ""
  ext_m = _TOUCHSTONE_EXT_RE.match(ext)
  inferred_ports = int(ext_m.group(1)) if ext_m else 0

  freq_unit = "GHZ"
  param_type = "S"
  data_fmt = "MA"
  ref_z0 = 50.0
  option_seen = False
  v2_seen = False
  in_network_data = False
  numeric_tokens: list[float] = []
  comments: list[str] = []

  for raw_line in text.splitlines():
    stripped = raw_line.strip()
    if not stripped:
      continue
    if stripped.startswith("!"):
      if len(comments) < 8:
        comments.append(stripped[1:].strip())
      continue
    code = stripped.split("!", 1)[0].strip()
    if not code:
      continue

    if code.startswith("#"):
      option_seen = True
      parts = code[1:].upper().split()
      idx = 0
      while idx < len(parts):
        tok = parts[idx]
        if tok in _FREQ_MULTIPLIERS:
          freq_unit = tok
        elif tok in ("S", "Y", "Z", "G", "H"):
          param_type = tok
        elif tok in ("MA", "DB", "RI"):
          data_fmt = tok
        elif tok == "R" and idx + 1 < len(parts):
          try:
            ref_z0 = float(parts[idx + 1])
          except ValueError:
            pass
          idx += 1
        idx += 1
      continue

    if code.startswith("["):
      v2_seen = True
      low = code.lower()
      if low.startswith("[number of ports]"):
        rhs = code.split("]", 1)[1].strip()
        if rhs:
          try:
            inferred_ports = int(rhs.split()[0])
          except ValueError:
            pass
        in_network_data = False
      elif low.startswith("[reference]"):
        rhs = code.split("]", 1)[1].strip()
        if rhs:
          try:
            ref_z0 = float(rhs.split()[0])
          except ValueError:
            pass
        in_network_data = False
      elif low.startswith("[network data]"):
        in_network_data = True
      elif low.startswith("[end]"):
        in_network_data = False
      else:
        in_network_data = False
      continue

    if v2_seen and not in_network_data and not option_seen:
      continue

    for tok in code.split():
      try:
        numeric_tokens.append(float(tok))
      except ValueError as exc:
        if not v2_seen or in_network_data:
          raise TypedParseError(
              "INVALID_TOUCHSTONE_NUMBER",
              f"Invalid numeric token {tok!r} in Touchstone file"
              f" {file_path!r}.",
          ) from exc

  if not option_seen and not numeric_tokens:
    raise TypedParseError(
        "INVALID_TOUCHSTONE",
        f"File {file_path!r} is not a valid Touchstone S-parameter file.",
    )

  if inferred_ports <= 0:
    for cand_n in range(1, 33):
      stride_cand = 1 + 2 * cand_n * cand_n
      if numeric_tokens and len(numeric_tokens) % stride_cand == 0:
        inferred_ports = cand_n
        break
    if inferred_ports <= 0:
      inferred_ports = 2

  stride = 1 + 2 * inferred_ports * inferred_ports
  if not numeric_tokens or len(numeric_tokens) < stride:
    raise TypedParseError(
        "TRUNCATED_TOUCHSTONE",
        f"Touchstone {file_path!r} has {len(numeric_tokens)} numeric values,"
        f" fewer than one {inferred_ports}-port frequency row ({stride}).",
    )

  point_count = len(numeric_tokens) // stride
  mult = _FREQ_MULTIPLIERS.get(freq_unit, 1e9)
  freqs_hz: list[float] = []
  matrices: list[tuple[tuple[complex, ...], ...]] = []
  nan_or_inf_count = 0

  for pt in range(point_count):
    base = pt * stride
    raw_f = numeric_tokens[base]
    if not math.isfinite(raw_f):
      nan_or_inf_count += 1
    freqs_hz.append(raw_f * mult)

    pairs: list[complex] = []
    for k in range(inferred_ports * inferred_ports):
      a = numeric_tokens[base + 1 + 2 * k]
      b = numeric_tokens[base + 1 + 2 * k + 1]
      if not (math.isfinite(a) and math.isfinite(b)):
        nan_or_inf_count += 1
      pairs.append(_pair_to_complex(a, b, data_fmt))

    if inferred_ports == 2:
      # Standard Touchstone 2-port order: N11, N21, N12, N22.
      mat_rows = (
          (pairs[0], pairs[2]),
          (pairs[1], pairs[3]),
      )
    else:
      mat_rows = tuple(
          tuple(pairs[r * inferred_ports + c] for c in range(inferred_ports))
          for r in range(inferred_ports)
      )
    matrices.append(mat_rows)

  return TouchstoneSamples(
      file_path=file_path,
      port_count=inferred_ports,
      frequency_unit=freq_unit,
      parameter_type=param_type,
      data_format=data_fmt,
      reference_z0_ohm=ref_z0,
      frequencies_hz=tuple(freqs_hz),
      matrices=tuple(matrices),
      comments=tuple(comments),
      nan_or_inf_count=nan_or_inf_count,
  )


def audit_touchstone_bytes(
    raw_bytes: bytes,
    file_path: str = "",
    *,
    nyquist_ghz: float = 0.0,
    passivity_tol: float = 1e-4,
    reciprocity_tol: float = 1e-3,
) -> dict[str, Any]:
  """Performs a comprehensive SI/RF quality audit on a Touchstone file."""
  samples = parse_touchstone_samples(raw_bytes, file_path=file_path)
  n_ports = samples.port_count
  freqs = samples.frequencies_hz
  n_pts = len(freqs)

  is_monotonic = all(freqs[i] < freqs[i + 1] for i in range(n_pts - 1))
  duplicate_freqs = sum(1 for i in range(n_pts - 1) if freqs[i] == freqs[i + 1])
  has_dc = freqs[0] == 0.0
  freq_min = min(freqs)
  freq_max = max(freqs)

  max_sv = 0.0
  worst_passivity_freq_hz: float | None = None
  passivity_violations = 0
  reciprocity_max_delta = 0.0
  s11_db_vals: list[float] = []
  s21_db_vals: list[float] = []

  for f_hz, mat_tup in zip(freqs, samples.matrices):
    mat = [list(row) for row in mat_tup]
    s11_db_vals.append(_db20(mat[0][0]))
    if n_ports >= 2:
      s21_db_vals.append(_db20(mat[1][0]))

    sv = parsers._max_singular_value_nxn(mat)  # pylint: disable=protected-access
    if sv > max_sv:
      max_sv = sv
      worst_passivity_freq_hz = f_hz
    if samples.parameter_type == "S" and sv > (1.0 + passivity_tol):
      passivity_violations += 1

    for r in range(n_ports):
      for c in range(r + 1, n_ports):
        delta = abs(mat[r][c] - mat[c][r])
        if delta > reciprocity_max_delta:
          reciprocity_max_delta = delta

  passivity_ok = passivity_violations == 0
  reciprocity_ok = reciprocity_max_delta <= reciprocity_tol
  covers_nyquist: bool | None = None
  if nyquist_ghz > 0.0:
    covers_nyquist = freq_max >= (nyquist_ghz * 1e9 * 0.999999)

  audit_warnings: list[str] = []
  if samples.nan_or_inf_count > 0:
    audit_warnings.append(
        f"Detected {samples.nan_or_inf_count} NaN/Inf values in network data."
    )
  if not is_monotonic:
    audit_warnings.append(
        "Frequency points are not strictly monotonically increasing."
    )
  if not passivity_ok:
    audit_warnings.append(
        f"Passivity violated at {passivity_violations}/{n_pts} frequencies"
        f" (max singular value={max_sv:.6f} at {worst_passivity_freq_hz} Hz);"
        " enforce passivity before transient/channel convolution."
    )
  if not reciprocity_ok:
    audit_warnings.append(
        "Non-reciprocal network response (max |Sij - Sji|="
        f"{reciprocity_max_delta:.6f} > {reciprocity_tol})."
    )
  if not has_dc and freq_min > 100e6:
    audit_warnings.append(
        f"No DC (0 Hz) sample; lowest frequency is {freq_min / 1e6:.3f} MHz,"
        " which may cause time-domain DC extrapolation artifacts."
    )
  if covers_nyquist is False:
    audit_warnings.append(
        f"Maximum frequency {freq_max / 1e9:.3f} GHz is below requested"
        f" Nyquist/harmonic target {nyquist_ghz:.3f} GHz."
    )

  if samples.nan_or_inf_count > 0 or not passivity_ok or not is_monotonic:
    grade = "FAIL"
  elif audit_warnings:
    grade = "WARN"
  else:
    grade = "PASS"

  return {
      "kind": "touchstone",
      "file_path": file_path,
      "port_count": n_ports,
      "point_count": n_pts,
      "frequency_unit": samples.frequency_unit,
      "parameter_type": samples.parameter_type,
      "format": samples.data_format,
      "reference_impedance_ohms": samples.reference_z0_ohm,
      "freq_min_hz": freq_min,
      "freq_max_hz": freq_max,
      "has_dc_point": has_dc,
      "dc_extrapolation_gap_hz": freq_min,
      "is_monotonic_freq": is_monotonic,
      "duplicate_freq_count": duplicate_freqs,
      "nyquist_ghz": nyquist_ghz if nyquist_ghz > 0 else None,
      "covers_nyquist": covers_nyquist,
      "max_singular_value": round(max_sv, 6),
      "worst_passivity_freq_hz": worst_passivity_freq_hz,
      "passivity_violation_count": passivity_violations,
      "passivity_ok": passivity_ok,
      "reciprocity_max_delta": round(reciprocity_max_delta, 8),
      "reciprocity_ok": reciprocity_ok,
      "s11_min_db": round(min(s11_db_vals), 6) if s11_db_vals else None,
      "s11_max_db": round(max(s11_db_vals), 6) if s11_db_vals else None,
      "s21_min_db": round(min(s21_db_vals), 6) if s21_db_vals else None,
      "s21_max_db": round(max(s21_db_vals), 6) if s21_db_vals else None,
      "return_loss_min_db": (
          round(-max(s11_db_vals), 6) if s11_db_vals else None
      ),
      "insertion_loss_max_db": (
          round(-min(s21_db_vals), 6) if s21_db_vals else None
      ),
      "nan_or_inf_count": samples.nan_or_inf_count,
      "quality_grade": grade,
      "audit_warnings": audit_warnings,
      "comments": list(samples.comments),
  }


# ---------------------------------------------------------------------------
# 4. Two-Port Transmission-Line ABCD / Nicolson-Ross-Weir Extraction
# ---------------------------------------------------------------------------
def extract_two_port_tline_metrics(
    freqs_hz: Sequence[float],
    s11_list: Sequence[complex],
    s21_list: Sequence[complex],
    *,
    target_freq_hz: float,
    length_m: float,
    z_ref: float = 50.0,
) -> dict[str, float]:
  """Extracts `(z0_ohm, e_eff, e_eff_deg, loss_db, delay_ps)` near `target_freq_hz`."""
  if not freqs_hz or not s11_list or not s21_list or length_m <= 0.0:
    return {}
  n = min(len(freqs_hz), len(s11_list), len(s21_list))
  best_idx = min(range(n), key=lambda i: abs(freqs_hz[i] - target_freq_hz))
  f_hz = freqs_hz[best_idx]
  if f_hz <= 0.0:
    return {}
  s11 = s11_list[best_idx]
  s21 = s21_list[best_idx]
  if abs(s21) <= 1e-14:
    return {}

  # Characteristic impedance from symmetric 2-port S-parameters:
  # Z0^2 = Z_ref^2 * ((1 + S11)^2 - S21^2) / ((1 - S11)^2 - S21^2)
  num = (1.0 + s11) ** 2 - (s21**2)
  den = (1.0 - s11) ** 2 - (s21**2)
  if abs(den) <= 1e-18:
    return {}
  z_char = z_ref * cmath.sqrt(num / den)
  if z_char.real < 0.0:
    z_char = -z_char

  # Propagation factor exp(-gamma * L) via ABCD cosh(gamma * L) / sinh(gamma * L)
  cosh_gl = ((1.0 - s11 * s11) + s21 * s21) / (2.0 * s21)
  sinh_term = cmath.sqrt(cosh_gl * cosh_gl - 1.0)
  exp_neg_gl = cosh_gl - sinh_term
  if abs(exp_neg_gl) > 1.0001:
    exp_neg_gl = cosh_gl + sinh_term

  alpha_l = -math.log(max(abs(exp_neg_gl), 1e-15))
  wrapped_phase = -cmath.phase(exp_neg_gl)
  while wrapped_phase < 0.0:
    wrapped_phase += 2.0 * math.pi

  # Unwrap integer 2*pi multiples using phase slope across adjacent frequency
  # samples when multiple sweep points are available.
  phase_rad = wrapped_phase
  if n >= 2:
    nbr_idx = best_idx - 1 if best_idx > 0 else best_idx + 1
    f_nbr = freqs_hz[nbr_idx]
    df = f_hz - f_nbr
    s11_n = s11_list[nbr_idx]
    s21_n = s21_list[nbr_idx]
    if abs(df) > 1.0 and abs(s21_n) > 1e-14:
      cosh_n = ((1.0 - s11_n * s11_n) + s21_n * s21_n) / (2.0 * s21_n)
      sinh_n = cmath.sqrt(cosh_n * cosh_n - 1.0)
      exp_n = cosh_n - sinh_n
      if abs(exp_n) > 1.0001:
        exp_n = cosh_n + sinh_n
      ph_n = -cmath.phase(exp_n)
      dphi = math.atan2(
          math.sin(wrapped_phase - ph_n), math.cos(wrapped_phase - ph_n)
      )
      est_total_phase = abs(dphi / df) * f_hz
      if est_total_phase > math.pi:
        turns = round((est_total_phase - wrapped_phase) / (2.0 * math.pi))
        if turns > 0:
          phase_rad = wrapped_phase + 2.0 * math.pi * turns

  beta = phase_rad / length_m
  k0 = 2.0 * math.pi * f_hz / _C_LIGHT_M_PER_S
  e_eff = (beta / k0) ** 2 if k0 > 0.0 else 1.0
  e_eff_deg = math.degrees(phase_rad)
  loss_db = 8.685889638 * max(0.0, alpha_l)
  delay_ps = (phase_rad / (2.0 * math.pi * f_hz)) * 1e12

  return {
      "sampled_freq_hz": round(f_hz, 3),
      "z0_ohm": round(abs(z_char.real), 6),
      "e_eff": round(max(1.0, e_eff), 6),
      "e_eff_deg": round(e_eff_deg, 6),
      "loss_db": round(loss_db, 6),
      "delay_ps": round(delay_ps, 6),
  }


# ---------------------------------------------------------------------------
# 5. Silent `rc=0` Solver Failure & Output Completeness Detector
# ---------------------------------------------------------------------------
def diagnose_typed_solver_run(
    *,
    returncode: int | None,
    stdout_text: str,
    stderr_text: str,
    extra_log_text: str = "",
    cli_family: str = "hpeesofsim_netlist",
    timed_out: bool = False,
    present_files: Mapping[str, int] | None = None,
    required_any_outputs: Sequence[str] = (),
    status: str | None = None,
) -> tuple[bool, str, str]:
  """Validates solver exit code, log text, and required output files.

  Catches silent `rc=0` failures where ADS or Momentum prints a FlexLM denial,
  license modal notice, or netlist/MoM fatal error and exits 0 without writing
  valid solver outputs.

  Args:
    returncode: Process return code (`0` on clean exit, or `None` when missing
      or unreadable).
    stdout_text: Captured standard output text.
    stderr_text: Captured standard error text.
    extra_log_text: Optional extra solver log (`logFile.txt` / `.sta`).
    cli_family: Registered ADS CLI family name.
    timed_out: True if job polling timed out while process stayed `RUNNING`.
    present_files: Map of `filename -> size_bytes` in the job workdir.
    required_any_outputs: At least one matching filename (or suffix wildcard
      `*.ds`) must exist with `size_bytes > 0`.
    status: Optional terminal job status (`FAILED`, `COMPLETED`, etc.) used to
      diagnose `returncode=None`.

  Returns:
    Tuple `(ok, error_code, message)`. `error_code` is `"OK"` when `ok=True`.
  """
  if timed_out:
    return (
        False,
        "SOLVER_TIMEOUT",
        f"ADS solver ({cli_family}) timed out before reaching terminal status.",
    )

  combined = "\n".join(
      part for part in (stdout_text, stderr_text, extra_log_text) if part
  )

  if _SILENT_LICENSE_MODAL_RE.search(combined):
    return (
        False,
        "LICENSE_MODAL",
        "Keysight License Warning modal blocked or interrupted headless run.",
    )

  if _SILENT_LICENSE_DENIAL_RE.search(combined):
    return (
        False,
        "LICENSE_UNAVAILABLE",
        "Keysight FlexLM license checkout failed in solver log output.",
    )

  if _SILENT_SOLVER_ERR_RE.search(combined):
    return (
        False,
        "SIMULATOR_ERROR",
        f"ADS solver ({cli_family}) reported an analysis/syntax error in log.",
    )

  if returncode is None:
    diag = parsers.diagnose_batch_execution(
        None,
        stdout_text,
        stderr_text,
        cli_family=cli_family,
        status=status or "FAILED",
    )
    if not diag.ok:
      return False, diag.category, diag.summary
  elif returncode != 0:
    diag = parsers.diagnose_batch_execution(
        returncode,
        stdout_text,
        stderr_text,
        cli_family=cli_family,
    )
    if not diag.ok:
      return False, diag.category, diag.summary

  if required_any_outputs:
    files_map = dict(present_files or {})
    matched = False
    for pattern in required_any_outputs:
      if pattern.startswith("*."):
        suffix = pattern[1:].lower()
        if any(
            fname.lower().endswith(suffix) and sz > 0
            for fname, sz in files_map.items()
        ):
          matched = True
          break
      elif files_map.get(pattern, 0) > 0:
        matched = True
        break
      else:
        # Case-insensitive basename lookup for Windows filesystems.
        pat_low = pattern.lower()
        if any(
            fname.lower() == pat_low and sz > 0
            for fname, sz in files_map.items()
        ):
          matched = True
          break
    if not matched:
      return (
          False,
          "MISSING_SOLVER_OUTPUT",
          (
              f"Solver exited with rc={returncode} without producing expected"
              f" non-empty output ({list(required_any_outputs)})."
          ),
      )

  return True, "OK", "Solver completed and produced verified output artifacts."
