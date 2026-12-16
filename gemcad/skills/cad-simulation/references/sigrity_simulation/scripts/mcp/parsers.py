"""Generic batch return-code/log diagnostics and result file parsers.

Classifies Sigrity, Clarity 3D, Celsius, and translator batch return codes and
log streams (`No license available`, CLI11 legacy-syntax rejections, Tcl
`invalid command name` / `wrong # args`, Python tracebacks, missing input files,
and Windows NTSTATUS crashes), and provides clean baseline parsers for
`parse_result` across logs, Touchstone `.sNp`, PowerDC CSVs, `.spd` headers,
and safe XML summaries.
"""

from __future__ import annotations

from collections.abc import Callable
import csv
import io
import os
import re
from typing import Any
import xml.etree.ElementTree as ET

VALID_PARSE_KINDS: frozenset[str] = frozenset({
    "auto",
    "generic",
    "log",
    "touchstone",
    "pdc_rm_csv",
    "pdc_sink_csv",
    "spd_sections",
    "xml",
})

_NO_LICENSE_RE = re.compile(
    r"(?:No\s+license\s+available|"
    r"Fetch\s+License\b[^\n]*(?:fail|error|unavailable|denied|cannot|unable)|"
    r"Unable\s+to\s+check\s*out\s+license|"
    r"Failed\s+to\s+check\s*out\s+license|"
    r"Cannot\s+check\s*out\s+license|"
    r"FlexNet\s+Licensing\s+(?:checkout\s+)?error|"
    r"FLEXnet\s+ERROR\b|LMF-\d+|License\s+call\s+failed|"
    r"license\s+required\s+to\s+run\b[^\n]*(?:could\s+not\s+be\s+found|not\s+available)|"
    r"LICENSE\s+ERROR\b)",
    re.IGNORECASE,
)

_LEGACY_CLI_RE = re.compile(
    r"(?:You\s+are\s+using\s+the\s+legacy\s+command\s+line\s+syntax|"
    r"legacy\s+command\s+line\s+syntax|"
    r"The\s+following\s+argument\s+was\s+not\s+expected:\s*-(?:noui|tcl|py)\b)",
    re.IGNORECASE,
)

_TCL_INVALID_CMD_RE = re.compile(r'invalid\s+command\s+name\s+"([^"]+)"')
_TCL_ERROR_RE = re.compile(
    r"(?:invalid\s+command\s+name\s+\"[^\"]+\"|wrong\s+#\s+args:\s+should\s+be|"
    r"can't\s+read\s+\"[^\"]+\":\s+no\s+such\s+variable|"
    r"unmatched\s+open\s+brace\s+in\s+list|missing\s+close-brace|"
    r"syntax\s+error\s+in\s+expression)",
    re.IGNORECASE,
)

_PY_TRACEBACK_RE = re.compile(
    r"(?:Traceback\s+\(most\s+recent\s+call\s+last\):|"
    r"\b(?:SyntaxError|NameError|AttributeError|ImportError|ModuleNotFoundError):)"
)

_MISSING_FILE_RE = re.compile(
    r"(?:Cannot\s+open\s+(?:file|document)|Failed\s+to\s+open\s+(?:file|document)|"
    r"couldn't\s+read\s+file|File\s+does\s+not\s+exist|"
    r"No\s+such\s+file\s+or\s+directory)",
    re.IGNORECASE,
)

_CRASH_RE = re.compile(
    r"(?:0xC0000409|0xC0000005|STATUS_STACK_BUFFER_OVERRUN|"
    r"STATUS_ACCESS_VIOLATION|Segmentation\s+fault)",
    re.IGNORECASE,
)

_CRASH_RETURN_CODES: frozenset[int] = frozenset({
    -1073740791,
    3221226505,
    -1073741819,
    3221225477,
})

_BATCH_INPUT_ERROR_RE = re.compile(
    r"(?:Input\s+file\s+is\s+empty|\[ERROR\]|"
    r"(?:Amm\s+library\s+)?export\s+failed)",
    re.IGNORECASE,
)

_BENIGN_LOG_NOISE_RE = re.compile(
    r"CFileVersion/Bind/GetFileVersionInfoSize\b",
    re.IGNORECASE,
)

_EXIT_ZERO_FAILURE_MARKERS: tuple[str, ...] = (
    "simulation failed",
    "error: engine fail",
    "error : load wave port error.",
    "failed to distribute",
    "lost the datasvc_local, shutting down!",
)

_FREQ_MULTIPLIERS: dict[str, float] = {
    "hz": 1.0,
    "khz": 1e3,
    "mhz": 1e6,
    "ghz": 1e9,
    "thz": 1e12,
}

_SNP_EXT_RE = re.compile(r"\.s(\d+)p$", re.IGNORECASE)
_SPD_SECTION_RE = re.compile(r"^\.([A-Za-z][A-Za-z0-9_]*)\b")


def diagnose_batch_execution(
    rc: int | None,
    *,
    stdout: str = "",
    stderr: str = "",
    log_text: str = "",
    timed_out: bool = False,
    status: str | None = None,
) -> dict[str, Any]:
  """Diagnoses a Sigrity batch process exit code and combined output streams."""
  combined = "\n".join(p for p in (stdout, stderr, log_text) if p).strip()
  norm_status = status.strip().upper() if status else None
  lines = combined.splitlines() if combined else []
  log_lines: list[str] = []
  error_lines: list[str] = []
  warning_lines: list[str] = []
  failure_marker = ""
  failure_line = ""
  for raw_line in lines:
    stripped = raw_line.strip()
    if not stripped or _BENIGN_LOG_NOISE_RE.search(stripped) is not None:
      continue
    log_lines.append(stripped)
    low = stripped.lower()
    line_marker = ""
    if "--run tcl command:" not in low and "--run python command:" not in low:
      line_marker = next(
          (m for m in _EXIT_ZERO_FAILURE_MARKERS if m in low), ""
      )
    if line_marker and not failure_marker:
      failure_marker = line_marker
      failure_line = stripped
    if (
        line_marker
        or low.startswith(("error:", "fatal:", "[error]"))
        or "[error]" in low
        or "[fatal]" in low
        or "input file is empty" in low
        or "export failed" in low
        or _NO_LICENSE_RE.search(stripped) is not None
        or "invalid command name" in low
        or "wrong # args:" in low
        or "legacy command line syntax" in low
        or _MISSING_FILE_RE.search(stripped) is not None
    ):
      if len(error_lines) < 50:
        error_lines.append(stripped)
    elif (
        low.startswith(("warning:", "warn:", "[warning]"))
        or "[warning]" in low
        or "[warn]" in low
    ):
      if len(warning_lines) < 25:
        warning_lines.append(stripped)
  log_lines = log_lines[-50:]

  if timed_out:
    return {
        "run_ok": False,
        "rc": rc,
        "diagnosis_code": "TIMEOUT",
        "diagnosis_message": (
            "Batch execution exceeded timeout. Verify the Tcl script ends with"
            " 'sigrity::exit' (Classic Sigrity), 'sigrity::close exe' (CLI11"
            " workbenches), or 'xpi_exit' (XcitePI) so the solver exits"
            " cleanly."
        ),
        "errors": error_lines,
        "warnings": warning_lines,
        "log_lines": log_lines,
        "line_count": len(lines),
    }

  if rc is None:
    if norm_status in (None, "QUEUED", "RUNNING"):
      return {
          "run_ok": True,
          "rc": None,
          "diagnosis_code": "RUNNING",
          "diagnosis_message": "Process is still running.",
          "errors": error_lines,
          "warnings": warning_lines,
          "log_lines": log_lines,
          "line_count": len(lines),
      }
    if norm_status in ("CANCELLED", "CLOSED"):
      return {
          "run_ok": False,
          "rc": None,
          "diagnosis_code": norm_status,
          "diagnosis_message": (
              "Process was cancelled."
              if norm_status == "CANCELLED"
              else "Process was closed."
          ),
          "errors": error_lines,
          "warnings": warning_lines,
          "log_lines": log_lines,
          "line_count": len(lines),
      }
    if norm_status in ("COMPLETED", "SUCCEEDED"):
      return {
          "run_ok": True,
          "rc": None,
          "diagnosis_code": "EXIT_CODE_NOT_RECORDED",
          "diagnosis_message": (
              "Exit code was not recorded; check outputs to verify the run."
          ),
          "errors": error_lines,
          "warnings": list(warning_lines),
          "log_lines": log_lines,
          "line_count": len(lines),
      }
    detail = ""
    extra_fields: dict[str, Any] = {}
    if _NO_LICENSE_RE.search(combined):
      extra_fields["license_status"] = "LICENSE_UNAVAILABLE"
      detail = " Log indicates FlexLM license checkout failed."
    elif _LEGACY_CLI_RE.search(combined):
      detail = " Log indicates legacy CLI syntax was rejected."
    elif _CRASH_RE.search(combined):
      detail = " Log indicates solver process crashed."
    elif _TCL_ERROR_RE.search(combined):
      detail = " Log indicates a Tcl script error."
    elif _PY_TRACEBACK_RE.search(combined):
      detail = " Log indicates a Python traceback."
    elif failure_marker:
      detail = (
          f" Solver log reported failure ({failure_marker!r}): {failure_line}"
      )
    return {
        "run_ok": False,
        "rc": None,
        "diagnosis_code": "MISSING_EXIT_CODE",
        **extra_fields,
        "diagnosis_message": (
            "Process ended without a readable exit-code record; check logs and"
            f" outputs.{detail}"
        ),
        "errors": error_lines,
        "warnings": warning_lines,
        "log_lines": log_lines,
        "line_count": len(lines),
    }

  if _NO_LICENSE_RE.search(combined):
    return {
        "run_ok": False,
        "rc": rc,
        "diagnosis_code": "LICENSE_UNAVAILABLE",
        "license_status": "LICENSE_UNAVAILABLE",
        "diagnosis_message": (
            "Sigrity FlexLM license checkout failed ('No license available' /"
            " license checkout error). Call check_license first, pass"
            " '-wait:1' only for licensed suites when seats are busy (omitting"
            " it on unlicensed suites avoids a 1-hour queue hang), and never"
            " pass '-PSPowerSI_II' to Clarity3DLayout.exe."
        ),
        "errors": error_lines,
        "warnings": warning_lines,
        "log_lines": log_lines,
        "line_count": len(lines),
    }

  if _LEGACY_CLI_RE.search(combined):
    return {
        "run_ok": False,
        "rc": rc,
        "diagnosis_code": "LEGACY_CLI_SYNTAX",
        "diagnosis_message": (
            "CLI11 workbench rejected legacy '-noui -b -tcl' flags. Invoke"
            " '-b -n tcl <script.tcl>' (or '-b -n py <script.py>') and exit"
            " with 'sigrity::close exe'."
        ),
        "errors": error_lines,
        "warnings": warning_lines,
        "log_lines": log_lines,
        "line_count": len(lines),
    }

  if rc in _CRASH_RETURN_CODES or _CRASH_RE.search(combined):
    return {
        "run_ok": False,
        "rc": rc,
        "diagnosis_code": "PROCESS_CRASH",
        "diagnosis_message": (
            f"Solver process crashed (rc={rc}). Note that standalone"
            " PowerTree.exe crashes in '-noui -b' mode (0xC0000409); execute"
            " PowerTree Tcl via PowerDC or OptimizePI instead."
        ),
        "errors": error_lines,
        "warnings": warning_lines,
        "log_lines": log_lines,
        "line_count": len(lines),
    }

  m_inv = _TCL_INVALID_CMD_RE.search(combined)
  if m_inv or _TCL_ERROR_RE.search(combined):
    bad_cmd = m_inv.group(1) if m_inv else ""
    extra_hint = ""
    if "switch" in bad_cmd or "switch workflow" in combined:
      extra_hint = (
          " Use 'sigrity::update workflow -product {...} -workflowkey {...}'"
          " rather than 'switch workflow' in batch Tcl."
      )
    return {
        "run_ok": False,
        "rc": rc,
        "diagnosis_code": "TCL_SCRIPT_ERROR",
        "diagnosis_message": (
            f"Tcl batch script error{f' on {bad_cmd!r}' if bad_cmd else ''}."
            " Call search_sigrity_api to verify exact live-verified Tcl"
            f" command syntax.{extra_hint}"
        ),
        "errors": error_lines,
        "warnings": warning_lines,
        "log_lines": log_lines,
        "line_count": len(lines),
    }

  if _PY_TRACEBACK_RE.search(combined):
    return {
        "run_ok": False,
        "rc": rc,
        "diagnosis_code": "PYTHON_SCRIPT_ERROR",
        "diagnosis_message": (
            "Python batch script raised an unhandled exception; inspect the"
            " error lines and verify AMM/Sigrity Python API signatures."
        ),
        "errors": error_lines,
        "warnings": warning_lines,
        "log_lines": log_lines,
        "line_count": len(lines),
    }

  if rc != 0 and _BATCH_INPUT_ERROR_RE.search(combined):
    detail = f" ({error_lines[0]})" if error_lines else ""
    return {
        "run_ok": False,
        "rc": rc,
        "diagnosis_code": "BATCH_INPUT_ERROR",
        "diagnosis_message": (
            f"Batch input validation or export failed{detail}. Inspect"
            " log_lines and companion logs (for AMM AmLibGen.exe, supply"
            " '-SourceFile <sheet.xls>' with input_files and verify required"
            " workbook tabs in AMLibGen.log)."
        ),
        "errors": error_lines,
        "warnings": warning_lines,
        "log_lines": log_lines,
        "line_count": len(lines),
    }

  if rc != 0 and _MISSING_FILE_RE.search(combined):
    return {
        "run_ok": False,
        "rc": rc,
        "diagnosis_code": "MISSING_INPUT_FILE",
        "diagnosis_message": (
            "Batch execution could not open a referenced input file. Stage"
            " input files via input_files or verify the path inside the job"
            " workdir."
        ),
        "errors": error_lines,
        "warnings": warning_lines,
        "log_lines": log_lines,
        "line_count": len(lines),
    }

  if rc != 0:
    return {
        "run_ok": False,
        "rc": rc,
        "diagnosis_code": "NONZERO_EXIT",
        "diagnosis_message": (
            f"Process exited with non-zero return code rc={rc}; inspect errors"
            " and solver log output."
        ),
        "errors": error_lines,
        "warnings": warning_lines,
        "log_lines": log_lines,
        "line_count": len(lines),
    }

  if failure_marker:
    return {
        "run_ok": False,
        "rc": 0,
        "diagnosis_code": "SOLVER_LOG_FAILURE",
        "diagnosis_message": (
            "Process exited with rc=0, but solver log reported failure"
            f" ({failure_marker!r}): {failure_line}"
        ),
        "errors": error_lines,
        "warnings": list(warning_lines),
        "log_lines": log_lines,
        "line_count": len(lines),
    }

  ok_warnings = list(warning_lines)
  if error_lines:
    ok_warnings.append(
        "Process exited with rc=0, but log output contained error line(s):"
        f" {error_lines[0]}"
    )
  return {
      "run_ok": True,
      "rc": 0,
      "diagnosis_code": "OK",
      "diagnosis_message": "Batch process completed cleanly (rc=0).",
      "errors": error_lines,
      "warnings": ok_warnings,
      "log_lines": log_lines,
      "line_count": len(lines),
  }


def parse_batch_run(
    rc: int | None,
    *,
    stdout: str = "",
    stderr: str = "",
    log_text: str = "",
    timed_out: bool = False,
    status: str | None = None,
) -> dict[str, Any]:
  """Alias for `diagnose_batch_execution`."""
  return diagnose_batch_execution(
      rc,
      stdout=stdout,
      stderr=stderr,
      log_text=log_text,
      timed_out=timed_out,
      status=status,
  )


def _infer_kind_from_path(path: str) -> str:
  """Infers the structured result parser kind from a filename extension."""
  low = path.strip().lower()
  if _SNP_EXT_RE.search(low) or low.endswith(".ts"):
    return "touchstone"
  if low.endswith(".spd"):
    return "spd_sections"
  if low.endswith(".xml"):
    return "xml"
  if low.endswith(".csv"):
    if "sink" in low or "vrm" in low or "irdrop" in low:
      return "pdc_sink_csv"
    return "pdc_rm_csv"
  return "generic"


def parse_touchstone_text(text: str, *, path: str = "") -> dict[str, Any]:
  """Extracts port count, frequency sweep bounds, and DC presence from `.sNp`."""
  m_ext = _SNP_EXT_RE.search(path)
  num_ports = int(m_ext.group(1)) if m_ext else 0
  freq_mult = 1e9
  param_type = "S"
  data_format = "RI"
  z0_ohm = 50.0
  comments: list[str] = []
  numeric_tokens: list[float] = []

  for raw in text.splitlines():
    line = raw.strip()
    if not line:
      continue
    if line.startswith("!"):
      if len(comments) < 20:
        comments.append(line[1:].strip())
      continue
    if line.startswith("#"):
      parts = line[1:].split()
      idx = 0
      while idx < len(parts):
        tok = parts[idx]
        low = tok.lower()
        if low in _FREQ_MULTIPLIERS:
          freq_mult = _FREQ_MULTIPLIERS[low]
        elif tok.upper() in ("S", "Y", "Z", "G", "H"):
          param_type = tok.upper()
        elif tok.upper() in ("MA", "DB", "RI"):
          data_format = tok.upper()
        elif tok.upper() == "R" and idx + 1 < len(parts):
          try:
            z0_ohm = float(parts[idx + 1])
            idx += 1
          except ValueError:
            pass
        idx += 1
      continue
    if line.startswith("["):
      if line.lower().startswith("[number of ports]"):
        rhs = line.split("]", 1)[-1].strip()
        try:
          num_ports = int(rhs)
        except ValueError:
          pass
      continue
    data_part = line.split("!", 1)[0]
    for tok in data_part.split():
      try:
        numeric_tokens.append(float(tok))
      except ValueError:
        pass

  if num_ports <= 0:
    num_ports = 2 if len(numeric_tokens) >= 9 else 1

  stride = 1 + 2 * num_ports * num_ports
  freqs_hz: list[float] = []
  if stride > 1 and len(numeric_tokens) >= stride:
    for pos in range(0, len(numeric_tokens) - stride + 1, stride):
      freqs_hz.append(numeric_tokens[pos] * freq_mult)

  has_dc = any(abs(f) <= 1e-9 for f in freqs_hz)
  return {
      "ok": True,
      "kind": "touchstone",
      "path": path,
      "num_ports": num_ports,
      "parameter": param_type,
      "format": data_format,
      "z0_ohm": z0_ohm,
      "num_points": len(freqs_hz),
      "freq_start_hz": min(freqs_hz) if freqs_hz else None,
      "freq_stop_hz": max(freqs_hz) if freqs_hz else None,
      "has_dc_point": has_dc,
      "comments": comments,
  }


def _parse_csv_rows(text: str) -> tuple[list[str], list[dict[str, str]]]:
  """Parses non-comment CSV rows into trimmed headers and row dicts."""
  cleaned_lines = [
      ln
      for ln in text.splitlines()
      if ln.strip() and not ln.lstrip().startswith("#")
  ]
  if not cleaned_lines:
    return [], []
  reader = csv.reader(io.StringIO("\n".join(cleaned_lines)))
  all_rows = [row for row in reader if any(cell.strip() for cell in row)]
  if not all_rows:
    return [], []
  headers = [h.strip() for h in all_rows[0]]
  records: list[dict[str, str]] = []
  for r in all_rows[1:]:
    rec: dict[str, str] = {}
    for idx, col in enumerate(headers):
      key = col or f"col_{idx}"
      rec[key] = r[idx].strip() if idx < len(r) else ""
    records.append(rec)
  return headers, records


def parse_pdc_rm_csv_text(text: str, *, path: str = "") -> dict[str, Any]:
  """Parses PowerDC Resistance Measurement CSV rows and resistance summary."""
  headers, records = _parse_csv_rows(text)
  resistances_ohm: list[float] = []
  for rec in records:
    for col_name, val_str in rec.items():
      low_col = col_name.lower()
      if "res" in low_col or "ohm" in low_col or "dcr" in low_col:
        m_num = re.search(r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?", val_str)
        if m_num:
          val = float(m_num.group(0))
          if "mohm" in low_col or "mohm" in val_str.lower():
            val *= 1e-3
          resistances_ohm.append(val)
          break

  return {
      "ok": True,
      "kind": "pdc_rm_csv",
      "path": path,
      "headers": headers,
      "row_count": len(records),
      "rows": records[:100],
      "min_resistance_ohm": min(resistances_ohm) if resistances_ohm else None,
      "max_resistance_ohm": max(resistances_ohm) if resistances_ohm else None,
  }


def parse_pdc_sink_csv_text(text: str, *, path: str = "") -> dict[str, Any]:
  """Parses PowerDC Sink / VRM IR-drop CSV rows and voltage summary."""
  headers, records = _parse_csv_rows(text)
  voltages_v: list[float] = []
  for rec in records:
    for col_name, val_str in rec.items():
      low_col = col_name.lower()
      if "volt" in low_col or low_col in ("v", "actual_v", "sink_v"):
        m_num = re.search(r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?", val_str)
        if m_num:
          voltages_v.append(float(m_num.group(0)))
          break

  return {
      "ok": True,
      "kind": "pdc_sink_csv",
      "path": path,
      "headers": headers,
      "row_count": len(records),
      "rows": records[:100],
      "min_voltage_v": min(voltages_v) if voltages_v else None,
      "max_voltage_v": max(voltages_v) if voltages_v else None,
  }


def parse_spd_sections_text(text: str, *, path: str = "") -> dict[str, Any]:
  """Extracts `.spd` section blocks, layer count, and net names."""
  section_counts: dict[str, int] = {}
  ordered_sections: list[str] = []
  for raw in text.splitlines():
    stripped = raw.strip()
    if not stripped.startswith("."):
      continue
    m = _SPD_SECTION_RE.match(stripped)
    if not m:
      continue
    sec = m.group(1)
    if sec.lower().startswith("end"):
      continue
    section_counts[sec] = section_counts.get(sec, 0) + 1
    if sec not in ordered_sections:
      ordered_sections.append(sec)

  return {
      "ok": True,
      "kind": "spd_sections",
      "path": path,
      "section_count": len(ordered_sections),
      "sections": ordered_sections,
      "counts": section_counts,
      "line_count": len(text.splitlines()),
  }


def parse_xml_result_text(text: str, *, path: str = "") -> dict[str, Any]:
  """Safely summarizes Sigrity XML reports (`SimulationResult.xml`, etc.)."""
  upper_head = text[:4096].upper()
  if "<!DOCTYPE" in upper_head or "<!ENTITY" in upper_head:
    return {
        "ok": False,
        "error": {
            "code": "UNSAFE_XML",
            "message": "XML DTD/ENTITY declarations are rejected for safety.",
        },
    }
  try:
    root = ET.fromstring(text)
  except ET.ParseError as exc:
    return {
        "ok": False,
        "error": {
            "code": "PARSE_ERROR",
            "message": f"Invalid XML result file: {exc}",
        },
    }
  child_tags: dict[str, int] = {}
  for elem in root.iter():
    if elem is root:
      continue
    child_tags[elem.tag] = child_tags.get(elem.tag, 0) + 1
  return {
      "ok": True,
      "kind": "xml",
      "path": path,
      "root_tag": root.tag,
      "attributes": dict(root.attrib),
      "element_counts": child_tags,
  }


def parse_result_payload(
    *,
    path: str = "",
    kind: str = "generic",
    job_id: str = "",
    log_text: str = "",
    rc: int | None = 0,
    status: str | None = None,
    text_loader: Callable[[str], str] | None = None,
) -> dict[str, Any]:
  """Dispatches `parse_result` across generic logs and structured solver files."""
  kind_norm = (kind or "generic").strip().lower()
  if kind_norm not in VALID_PARSE_KINDS:
    valid_list = ", ".join(sorted(VALID_PARSE_KINDS))
    return {
        "ok": False,
        "error": {
            "code": "INVALID_ARGUMENT",
            "message": (
                f"Unknown result kind {kind!r}; choose from: {valid_list}."
            ),
        },
    }

  effective_kind = (
      _infer_kind_from_path(path) if kind_norm == "auto" else kind_norm
  )
  loaded_text = log_text
  if path.strip():
    try:
      if text_loader is not None:
        loaded_text = text_loader(path)
      elif os.path.isfile(path):
        with open(path, "r", encoding="utf-8", errors="replace") as fp:
          loaded_text = fp.read()
      elif not log_text:
        return {
            "ok": False,
            "error": {
                "code": "FILE_NOT_FOUND",
                "message": f"Result file not found: {path}",
            },
        }
    except OSError as exc:
      if not log_text:
        return {
            "ok": False,
            "error": {
                "code": "FILE_READ_ERROR",
                "message": f"Cannot read result file {path}: {exc}",
            },
        }

  if effective_kind in ("generic", "log"):
    diag = parse_batch_run(rc, log_text=loaded_text, status=status)
    return {
        "ok": True,
        "kind": "generic",
        "path": path,
        "job_id": job_id,
        **diag,
    }
  if effective_kind == "touchstone":
    res = parse_touchstone_text(loaded_text, path=path)
    if job_id:
      res["job_id"] = job_id
    return res
  if effective_kind == "pdc_rm_csv":
    res = parse_pdc_rm_csv_text(loaded_text, path=path)
    if job_id:
      res["job_id"] = job_id
    return res
  if effective_kind == "pdc_sink_csv":
    res = parse_pdc_sink_csv_text(loaded_text, path=path)
    if job_id:
      res["job_id"] = job_id
    return res
  if effective_kind == "spd_sections":
    res = parse_spd_sections_text(loaded_text, path=path)
    if job_id:
      res["job_id"] = job_id
    return res
  res = parse_xml_result_text(loaded_text, path=path)
  if job_id and res.get("ok"):
    res["job_id"] = job_id
  return res
