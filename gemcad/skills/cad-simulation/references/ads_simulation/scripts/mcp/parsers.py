"""Batch solver exit diagnostics and output parsers for Keysight ADS.

Supports deterministic parsing for:
  - Touchstone S-parameter matrices (`.sNp` / `.ts`: MA, DB, RI formats,
    passivity via singular values, reciprocity, min S11 / max S21)
  - Keysight ADS datasets (`.ds`: structured ASCII / `dsdump` blocks and binary
    `HPEESOF` dataset variable/block headers)
  - Momentum / ADS CITIfiles (`.afs` / `.cti` / `.citi`: `CITIFILE A.01.00`,
    `VAR`, `DATA`, `VAR_LIST_BEGIN`, `BEGIN ... END` blocks)
  - ADS `hpeesofsim` circuit netlists (`.ckt`: controllers, MSUB/models,
    components, options, `#include` directives)
  - Generic CSV, XML, and solver log files.
"""

from __future__ import annotations

import csv
import dataclasses
import io
import math
import pathlib
import re
from typing import Any
import xml.etree.ElementTree as ET

SUPPORTED_PARSE_KINDS: tuple[str, ...] = (
    "auto",
    "generic",
    "log",
    "touchstone",
    "dataset",
    "citifile",
    "netlist",
    "csv",
    "xml",
)

_TOUCHSTONE_EXT_RE = re.compile(r"^\.s(\d+)p$", re.IGNORECASE)
_FLEXLM_DENIAL_RE = re.compile(
    r"(?i)(?:no such feature exists|cannot connect to license server"
    r"|license checkout failed|licensing error|feature .* is not available"
    r"|flexnet licensing error:\s*-\d+|unable to obtain license)"
)
_HPEESOFSIM_ERR_RE = re.compile(
    r"(?i)(?:error detected by hpeesofsim|fatal error|syntax error"
    r"|analysis .* aborted|singular matrix)"
)
_ASCII_TOKEN_RE = re.compile(rb"[A-Za-z_][A-Za-z0-9_.\[\],]{1,47}")

_FREQ_MULTIPLIERS: dict[str, float] = {
    "HZ": 1.0,
    "KHZ": 1e3,
    "MHZ": 1e6,
    "GHZ": 1e9,
    "THZ": 1e12,
}


@dataclasses.dataclass(frozen=True)
class BatchExecutionDiagnosis:
  """Structured diagnosis of an ADS batch process exit."""

  ok: bool
  category: str
  returncode: int | None
  summary: str
  hint: str | None = None

  def to_dict(self) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": self.ok,
        "category": self.category,
        "returncode": self.returncode,
        "summary": self.summary,
    }
    if self.hint:
      out["hint"] = self.hint
    return out


def _extract_missing_rc_hint(combined: str, cli_family: str) -> str:
  """Returns the most specific log-based hint when an exit code is missing."""
  if ".pytest_cache" in combined:
    return (
        "Logs mention `.pytest_cache`; ensure"
        " `PYTEST_ADDOPTS=-p no:cacheprovider` and `HPEESOF_DIR` are exported."
    )
  if "momengine" in combined.lower() and "dll" in combined.lower():
    return (
        "Logs mention Momentum DLL errors; invoke `bin\\adsMomWrapper.bat`"
        " instead of calling `MomEngine.exe` directly."
    )
  if re.search(r"(?i)hpeesof_dir.*not set|cannot find hpeesof_dir", combined):
    return (
        "Logs indicate `HPEESOF_DIR` is missing; export"
        " `HPEESOF_DIR=<install_root>` before running Python/AEL."
    )
  if _FLEXLM_DENIAL_RE.search(combined):
    return (
        "Logs indicate Keysight FlexLM license checkout failed; run"
        " `check_license` to inspect available ADS feature seats."
    )
  if "Traceback (most recent call last):" in combined:
    return (
        "Logs contain a Python traceback; inspect `stderr_tail` and verify API"
        " names with `search_ads_api`."
    )
  if re.search(r"(?i)\bael error\b|undefined function", combined):
    return (
        "Logs indicate an ADS AEL script error; verify AEL function names and"
        " semicolons with `search_ads_api`."
    )
  if _HPEESOFSIM_ERR_RE.search(combined):
    return (
        f"Logs indicate an ADS simulator ({cli_family}) error; inspect netlist"
        " syntax, MSUB definitions, and port terminations."
    )
  return (
      "Inspect `stdout_tail`, `stderr_tail`, and workdir logs to determine why"
      " the runner exited without writing `.ads_exit_code`."
  )


def diagnose_batch_execution(
    returncode: int | None,
    stdout: str,
    stderr: str,
    *,
    cli_family: str = "ads_de_python",
    timed_out: bool = False,
    status: str | None = None,
) -> BatchExecutionDiagnosis:
  """Classifies an ADS solver or bundled Python exit status and log output."""
  combined = f"{stdout}\n{stderr}"
  norm_status = status.strip().upper() if status else None
  if timed_out:
    return BatchExecutionDiagnosis(
        ok=False,
        category="TIMEOUT",
        returncode=returncode,
        summary="ADS process timed out before completion.",
        hint=(
            "Check if `aglmutil -v` or a modal dialog blocked on interactive"
            " input, or increase `timeout` for large 3D EM meshes."
        ),
    )

  if returncode is None:
    if norm_status in (None, "QUEUED", "RUNNING"):
      return BatchExecutionDiagnosis(
          ok=True,
          category="RUNNING",
          returncode=None,
          summary="Process is still running.",
      )
    if norm_status == "CANCELLED":
      return BatchExecutionDiagnosis(
          ok=False,
          category="CANCELLED",
          returncode=None,
          summary="Process was cancelled.",
      )
    if norm_status in ("COMPLETED", "SUCCEEDED"):
      return BatchExecutionDiagnosis(
          ok=True,
          category="EXIT_CODE_NOT_RECORDED",
          returncode=None,
          summary=(
              "Exit code was not recorded; check outputs to verify the run."
          ),
      )
    return BatchExecutionDiagnosis(
        ok=False,
        category="MISSING_EXIT_CODE",
        returncode=None,
        summary=(
            "Process ended without a readable exit-code record; check logs and"
            " outputs."
        ),
        hint=_extract_missing_rc_hint(combined, cli_family),
    )

  if returncode in (-1073740791, 3221226505) or ".pytest_cache" in combined:
    if returncode != 0:
      return BatchExecutionDiagnosis(
          ok=False,
          category="PYTEST_CACHE_OR_FASTFAIL_CRASH",
          returncode=returncode,
          summary=(
              "Bundled runtime exited with fast-fail / pytest cache permission"
              f" fault (rc={returncode})."
          ),
          hint=(
              "Ensure `PYTEST_ADDOPTS=-p no:cacheprovider` and `HPEESOF_DIR`"
              " are exported in the batch environment."
          ),
      )

  if returncode in (-1073741515, 3221225781) or (
      "momengine" in combined.lower() and "dll" in combined.lower()
  ):
    if returncode != 0:
      return BatchExecutionDiagnosis(
          ok=False,
          category="MOMENGINE_DIRECT_LAUNCH_ERROR",
          returncode=returncode,
          summary="Momentum failed due to missing Tiburon runtime DLL paths.",
          hint=(
              "Invoke `bin\\adsMomWrapper.bat -O -3D --dsName=<n> --dsDir=<d>"
              " proj proj` instead of calling `MomEngine.exe` directly."
          ),
      )

  if re.search(r"(?i)hpeesof_dir.*not set|cannot find hpeesof_dir", combined):
    if returncode != 0:
      return BatchExecutionDiagnosis(
          ok=False,
          category="MISSING_HPEESOF_DIR",
          returncode=returncode,
          summary=(
              "`HPEESOF_DIR` was not set before importing Keysight ADS APIs."
          ),
          hint="Export `HPEESOF_DIR=<install_root>` before running Python/AEL.",
      )

  if _FLEXLM_DENIAL_RE.search(combined) and returncode != 0:
    return BatchExecutionDiagnosis(
        ok=False,
        category="LICENSE_UNAVAILABLE",
        returncode=returncode,
        summary="Keysight FlexLM license checkout failed.",
        hint="Run `check_license` to inspect available ADS feature seats.",
    )

  if "Traceback (most recent call last):" in combined and returncode != 0:
    return BatchExecutionDiagnosis(
        ok=False,
        category="PYTHON_EXCEPTION",
        returncode=returncode,
        summary="Bundled ADS Python script raised an unhandled exception.",
        hint=(
            "Inspect `stderr_tail` and verify API names with `search_ads_api`."
        ),
    )

  if (
      re.search(r"(?i)\bael error\b|undefined function", combined)
      and returncode != 0
  ):
    return BatchExecutionDiagnosis(
        ok=False,
        category="AEL_ERROR",
        returncode=returncode,
        summary="ADS AEL interpreter reported a script error.",
        hint="Verify AEL function names and semicolons with `search_ads_api`.",
    )

  if _HPEESOFSIM_ERR_RE.search(combined) and returncode != 0:
    return BatchExecutionDiagnosis(
        ok=False,
        category="SIMULATOR_ERROR",
        returncode=returncode,
        summary=f"ADS simulator ({cli_family}) reported an analysis error.",
        hint="Inspect netlist syntax, MSUB definitions, and port terminations.",
    )

  if cli_family == "help_launcher" and returncode in (0, -1, 1, 4294967295):
    return BatchExecutionDiagnosis(
        ok=True,
        category="OK",
        returncode=0,
        summary="ADS Help launcher completed cleanly.",
    )

  if returncode == 0:
    return BatchExecutionDiagnosis(
        ok=True,
        category="OK",
        returncode=0,
        summary="ADS batch execution completed cleanly.",
    )

  return BatchExecutionDiagnosis(
      ok=False,
      category="NON_ZERO_EXIT",
      returncode=returncode,
      summary=f"ADS process ({cli_family}) exited with code {returncode}.",
      hint="Inspect `stdout_tail` and `stderr_tail` for solver diagnostics.",
  )


def _pair_to_complex(a: float, b: float, fmt: str) -> complex:
  fmt_u = fmt.upper()
  if fmt_u == "RI":
    return complex(a, b)
  angle_rad = math.radians(b)
  if fmt_u == "DB":
    mag = 10.0 ** (a / 20.0)
  else:  # MA
    mag = a
  return complex(mag * math.cos(angle_rad), mag * math.sin(angle_rad))


def _max_singular_value_nxn(mat: list[list[complex]]) -> float:
  """Computes the spectral norm `sigma_max(S)` for small N-port matrices."""
  n = len(mat)
  if n == 0:
    return 0.0
  if n == 1:
    return abs(mat[0][0])
  if n == 2:
    # Exact closed-form eigenvalues of S^H * S for 2x2 matrices.
    s00, s01 = mat[0][0], mat[0][1]
    s10, s11 = mat[1][0], mat[1][1]
    h00 = (s00.conjugate() * s00 + s10.conjugate() * s10).real
    h11 = (s01.conjugate() * s01 + s11.conjugate() * s11).real
    h01 = s00.conjugate() * s01 + s10.conjugate() * s11
    trace = h00 + h11
    det = h00 * h11 - (h01.real * h01.real + h01.imag * h01.imag)
    disc = max(0.0, trace * trace - 4.0 * det)
    lam_max = max(0.0, 0.5 * (trace + math.sqrt(disc)))
    return math.sqrt(lam_max)

  # Power iteration on S^H * S for N >= 3.
  vec = [complex(1.0 / math.sqrt(n), 0.0) for _ in range(n)]
  sigma = 0.0
  for _ in range(30):
    # u = S * vec
    u = [sum(mat[r][c] * vec[c] for c in range(n)) for r in range(n)]
    # w = S^H * u
    w = [sum(mat[r][c].conjugate() * u[r] for r in range(n)) for c in range(n)]
    norm_w = math.sqrt(sum((x.real * x.real + x.imag * x.imag) for x in w))
    if norm_w <= 1e-30:
      return 0.0
    vec = [x / norm_w for x in w]
    u_final = [sum(mat[r][c] * vec[c] for c in range(n)) for r in range(n)]
    sigma = math.sqrt(sum((x.real * x.real + x.imag * x.imag) for x in u_final))
  return sigma


def _parse_touchstone(text: str, file_path: str) -> dict[str, Any]:
  ext = pathlib.Path(file_path).suffix
  ext_m = _TOUCHSTONE_EXT_RE.match(ext)
  inferred_ports = int(ext_m.group(1)) if ext_m else 0

  freq_unit = "GHZ"
  param_type = "S"
  data_fmt = "MA"
  ref_z0 = 50.0
  option_seen = False
  numeric_tokens: list[float] = []
  comments: list[str] = []

  for raw_line in text.splitlines():
    stripped = raw_line.strip()
    if not stripped:
      continue
    if stripped.startswith("!"):
      if len(comments) < 5:
        comments.append(stripped[1:].strip())
      continue
    code_part = stripped.split("!", 1)[0].strip()
    if not code_part:
      continue
    if code_part.startswith("#"):
      option_seen = True
      parts = code_part[1:].upper().split()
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
    if code_part.startswith("["):
      # Touchstone v2 metadata lines ignored in v1/v2 hybrid scan.
      continue
    for tok in code_part.split():
      numeric_tokens.append(float(tok))

  if not option_seen and not numeric_tokens:
    raise ValueError("Invalid or empty Touchstone file.")

  if inferred_ports <= 0:
    # Infer port count from total tokens if single row or divisible by (1 + 2*N^2).
    for cand_n in range(1, 17):
      stride = 1 + 2 * cand_n * cand_n
      if numeric_tokens and len(numeric_tokens) % stride == 0:
        inferred_ports = cand_n
        break
    if inferred_ports <= 0:
      inferred_ports = 2

  stride = 1 + 2 * inferred_ports * inferred_ports
  if not numeric_tokens or len(numeric_tokens) < stride:
    raise ValueError(
        f"Insufficient Touchstone numeric values ({len(numeric_tokens)}) for"
        f" {inferred_ports}-port matrix."
    )

  point_count = len(numeric_tokens) // stride
  mult = _FREQ_MULTIPLIERS.get(freq_unit, 1e9)
  freqs_hz: list[float] = []
  s11_db_vals: list[float] = []
  s21_db_vals: list[float] = []
  max_sv = 0.0
  passivity_violations = 0
  reciprocity_max_delta = 0.0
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

    mat: list[list[complex]] = [
        [0j for _ in range(inferred_ports)] for _ in range(inferred_ports)
    ]
    if inferred_ports == 2:
      # 2-port Touchstone ordering is S11, S21, S12, S22!
      mat[0][0] = pairs[0]
      mat[1][0] = pairs[1]
      mat[0][1] = pairs[2]
      mat[1][1] = pairs[3]
    else:
      for r in range(inferred_ports):
        for c in range(inferred_ports):
          mat[r][c] = pairs[r * inferred_ports + c]

    mag11 = max(abs(mat[0][0]), 1e-15)
    s11_db_vals.append(20.0 * math.log10(mag11))
    if inferred_ports >= 2:
      mag21 = max(abs(mat[1][0]), 1e-15)
      s21_db_vals.append(20.0 * math.log10(mag21))

    sv = _max_singular_value_nxn(mat)
    if sv > max_sv:
      max_sv = sv
    if param_type == "S" and sv > 1.0001:
      passivity_violations += 1

    for r in range(inferred_ports):
      for c in range(r + 1, inferred_ports):
        delta = abs(mat[r][c] - mat[c][r])
        if delta > reciprocity_max_delta:
          reciprocity_max_delta = delta

  return {
      "kind": "touchstone",
      "file_path": file_path,
      "port_count": inferred_ports,
      "frequency_unit": freq_unit,
      "parameter_type": param_type,
      "format": data_fmt,
      "reference_impedance_ohms": ref_z0,
      "point_count": point_count,
      "freq_min_hz": min(freqs_hz),
      "freq_max_hz": max(freqs_hz),
      "s11_min_db": round(min(s11_db_vals), 6),
      "s11_max_db": round(max(s11_db_vals), 6),
      "s21_max_db": round(max(s21_db_vals), 6) if s21_db_vals else None,
      "s21_min_db": round(min(s21_db_vals), 6) if s21_db_vals else None,
      "max_singular_value": round(max_sv, 6),
      "passivity_violation_count": passivity_violations,
      "passivity_ok": passivity_violations == 0,
      "reciprocity_max_delta": round(reciprocity_max_delta, 8),
      "nan_or_inf_count": nan_or_inf_count,
      "comments": comments,
  }


def _parse_dataset(raw_bytes: bytes, file_path: str) -> dict[str, Any]:
  if not raw_bytes:
    raise ValueError("Dataset file is empty.")

  # Detect binary vs structured ASCII dataset representation.
  null_count = raw_bytes[:512].count(0)
  is_binary = null_count > 0
  if not is_binary:
    text = raw_bytes.decode("utf-8", errors="replace")
    dataset_name = pathlib.Path(file_path).stem
    ivars: dict[str, list[str]] = {}
    dvars: dict[str, list[str]] = {}
    blocks: list[str] = []
    for raw_line in text.splitlines():
      line = raw_line.strip()
      if not line or line.startswith("#") or line.startswith("!"):
        continue
      parts = line.split()
      head = parts[0].upper()
      if head == "DATASET" and len(parts) >= 2:
        dataset_name = parts[1]
      elif head == "BLOCK" and len(parts) >= 2:
        blocks.append(parts[1])
      elif head == "IVAR" and len(parts) >= 2:
        ivars[parts[1]] = parts[2:]
      elif head == "DVAR" and len(parts) >= 2:
        dvars[parts[1]] = parts[2:]
    point_count = max((len(v) for v in ivars.values()), default=0)
    if point_count == 0 and dvars:
      point_count = max(len(v) for v in dvars.values())
    return {
        "kind": "dataset",
        "file_path": file_path,
        "dataset_name": dataset_name,
        "is_binary": False,
        "byte_size": len(raw_bytes),
        "blocks": blocks,
        "independent_vars": list(ivars.keys()),
        "dependent_vars": list(dvars.keys()),
        "point_count": point_count,
        "ivar_samples": {k: v[:8] for k, v in ivars.items()},
        "dvar_samples": {k: v[:8] for k, v in dvars.items()},
    }

  tokens_seen: list[str] = []
  seen_set: set[str] = set()
  for m in _ASCII_TOKEN_RE.finditer(raw_bytes):
    tok = m.group(0).decode("ascii", errors="ignore")
    if tok not in seen_set:
      seen_set.add(tok)
      tokens_seen.append(tok)
    if len(tokens_seen) >= 60:
      break

  ivars_found = [
      t for t in tokens_seen if t.lower() in ("freq", "time", "temp", "vdc")
  ]
  dvars_found = [
      t
      for t in tokens_seen
      if re.match(r"^(?:S\[\d+,\d+\]|S\d+|Z\[\d+,\d+\]|Y\[\d+,\d+\])", t)
  ]
  return {
      "kind": "dataset",
      "file_path": file_path,
      "dataset_name": pathlib.Path(file_path).stem,
      "is_binary": True,
      "byte_size": len(raw_bytes),
      "independent_vars": ivars_found,
      "dependent_vars": dvars_found,
      "discovered_symbols": tokens_seen[:30],
  }


def _parse_citifile(text: str, file_path: str) -> dict[str, Any]:
  lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
  if not lines or not any(
      ln.upper().startswith("CITIFILE") for ln in lines[:10]
  ):
    raise ValueError("File does not contain a valid CITIFILE header.")

  version = ""
  pkg_name = ""
  ivars: list[dict[str, Any]] = []
  data_decls: list[dict[str, str]] = []
  var_values: list[float] = []
  data_blocks: list[list[str]] = []

  in_var_list = False
  in_data_block = False
  current_block: list[str] = []

  for ln in lines:
    if ln.startswith("!"):
      continue
    up = ln.upper()
    if up.startswith("CITIFILE"):
      parts = ln.split(maxsplit=1)
      version = parts[1].strip() if len(parts) > 1 else "A.01.00"
    elif up.startswith("NAME"):
      parts = ln.split(maxsplit=1)
      pkg_name = parts[1].strip() if len(parts) > 1 else ""
    elif up.startswith("VAR "):
      parts = ln.split()
      if len(parts) >= 4:
        try:
          cnt = int(parts[3])
        except ValueError:
          cnt = 0
        ivars.append({"name": parts[1], "format": parts[2], "count": cnt})
      elif len(parts) >= 2:
        ivars.append({"name": parts[1], "format": "MAG", "count": 0})
    elif up.startswith("DATA "):
      parts = ln.split()
      if len(parts) >= 3:
        data_decls.append({"name": parts[1], "format": parts[2]})
      elif len(parts) == 2:
        data_decls.append({"name": parts[1], "format": "RI"})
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

  point_count = len(var_values)
  if point_count == 0 and ivars:
    point_count = int(ivars[0].get("count", 0))
  if point_count == 0 and data_blocks:
    point_count = len(data_blocks[0])

  return {
      "kind": "citifile",
      "file_path": file_path,
      "version": version,
      "package_name": pkg_name,
      "independent_vars": ivars,
      "data_declarations": data_decls,
      "data_names": [d["name"] for d in data_decls],
      "point_count": point_count,
      "block_count": len(data_blocks),
      "var_min": min(var_values) if var_values else None,
      "var_max": max(var_values) if var_values else None,
  }


def _parse_netlist(text: str, file_path: str) -> dict[str, Any]:
  controllers: list[dict[str, str]] = []
  models: list[dict[str, str]] = []
  components: list[dict[str, str]] = []
  options: list[str] = []
  includes: list[str] = []
  subcircuits: list[str] = []

  controller_types = {
      "s_param",
      "ac",
      "dc",
      "tran",
      "hb",
      "env",
      "lssp",
      "pnoise",
      "optim",
      "yield",
      "param_sweep",
  }

  for raw_line in text.splitlines():
    code = raw_line.split(";", 1)[0].strip()
    if not code:
      continue
    if code.lower().startswith("#include"):
      parts = code.split(maxsplit=1)
      if len(parts) > 1:
        includes.append(parts[1].strip().strip("\"'"))
      continue
    low = code.lower()
    if low.startswith("model "):
      parts = code.split()
      if len(parts) >= 3:
        models.append({"name": parts[1], "type": parts[2]})
      continue
    if low.startswith("define "):
      parts = code.split()
      if len(parts) >= 2:
        subcircuits.append(parts[1].split("(", 1)[0])
      continue
    if ":" in code.split()[0]:
      head = code.split()[0]
      comp_type, inst_name = head.split(":", 1)
      if comp_type.lower() == "options":
        options.append(inst_name)
      elif comp_type.lower() in controller_types:
        controllers.append({"type": comp_type, "instance": inst_name})
      else:
        components.append({"type": comp_type, "instance": inst_name})

  if (
      not controllers
      and not models
      and not components
      and not options
      and not includes
      and not subcircuits
  ):
    if not text.strip():
      raise ValueError("Netlist file is empty.")

  return {
      "kind": "netlist",
      "file_path": file_path,
      "controllers": controllers,
      "controller_count": len(controllers),
      "models": models,
      "components": components,
      "component_count": len(components),
      "options": options,
      "includes": includes,
      "subcircuits": subcircuits,
  }


def _parse_csv(text: str, file_path: str) -> dict[str, Any]:
  reader = csv.reader(io.StringIO(text))
  rows = [r for r in reader if any(cell.strip() for cell in r)]
  if not rows:
    return {
        "kind": "csv",
        "file_path": file_path,
        "headers": [],
        "row_count": 0,
    }
  headers = rows[0]
  data_rows = rows[1:]
  return {
      "kind": "csv",
      "file_path": file_path,
      "headers": headers,
      "row_count": len(data_rows),
      "sample_rows": data_rows[:5],
  }


def _parse_xml(text: str, file_path: str) -> dict[str, Any]:
  root = ET.fromstring(text)
  children = [child.tag for child in list(root)[:25]]
  return {
      "kind": "xml",
      "file_path": file_path,
      "root_tag": root.tag,
      "root_attrib": dict(root.attrib),
      "child_tags": children,
      "child_count": len(list(root)),
  }


def _parse_generic_log(text: str, file_path: str, kind: str) -> dict[str, Any]:
  lines = text.splitlines()
  warnings = [ln.strip() for ln in lines if re.search(r"(?i)\bwarning\b", ln)]
  errors = [
      ln.strip() for ln in lines if re.search(r"(?i)\b(?:error|fatal)\b", ln)
  ]
  return {
      "kind": kind,
      "file_path": file_path,
      "line_count": len(lines),
      "warning_count": len(warnings),
      "error_count": len(errors),
      "warnings_sample": warnings[:10],
      "errors_sample": errors[:10],
      "tail": lines[-20:],
  }


def detect_result_kind(file_path: str, raw_bytes: bytes) -> str:
  """Infers result parser `kind` from file extension or header signature."""
  suffix = pathlib.Path(file_path).suffix.lower()
  if _TOUCHSTONE_EXT_RE.match(suffix) or suffix == ".ts":
    return "touchstone"
  if suffix == ".ds":
    return "dataset"
  if suffix in (".afs", ".cti", ".citi"):
    return "citifile"
  if suffix in (".ckt", ".net", ".scs", ".cir"):
    return "netlist"
  if suffix == ".csv":
    return "csv"
  if suffix == ".xml":
    return "xml"
  head_txt = raw_bytes[:256].decode("utf-8", errors="ignore").lstrip().upper()
  if head_txt.startswith("CITIFILE"):
    return "citifile"
  if head_txt.startswith("DATASET "):
    return "dataset"
  return "log"


def parse_result_payload(
    raw_bytes: bytes,
    *,
    file_path: str,
    kind: str = "auto",
) -> dict[str, Any]:
  """Parses `raw_bytes` according to `kind` and returns a structured dict."""
  norm_kind = (kind or "auto").strip().lower()
  if norm_kind not in SUPPORTED_PARSE_KINDS:
    raise ValueError(
        f"Unsupported result kind {kind!r}; expected one of"
        f" {list(SUPPORTED_PARSE_KINDS)}."
    )
  resolved_kind = (
      detect_result_kind(file_path, raw_bytes)
      if norm_kind == "auto"
      else norm_kind
  )
  if resolved_kind == "dataset":
    return _parse_dataset(raw_bytes, file_path)

  text = raw_bytes.decode("utf-8", errors="replace")
  if resolved_kind == "touchstone":
    return _parse_touchstone(text, file_path)
  if resolved_kind == "citifile":
    return _parse_citifile(text, file_path)
  if resolved_kind == "netlist":
    return _parse_netlist(text, file_path)
  if resolved_kind == "csv":
    return _parse_csv(text, file_path)
  if resolved_kind == "xml":
    return _parse_xml(text, file_path)
  return _parse_generic_log(text, file_path, resolved_kind)
