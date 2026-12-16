"""Structured output parsers for Cadence Sigrity, Clarity 3D, Celsius, PSpice, and Extracta."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import csv
import io
import json
import math
import os
import re
import sys
from typing import Any
import xml.etree.ElementTree as ET

_USED_PACKAGE_IMPORTS = False
try:
  import parsers as core_parsers  # type: ignore[no-redef]  # pylint: disable=g-import-not-at-top
except ImportError:
  if not _USED_PACKAGE_IMPORTS:
    raise

_XXE_RE = re.compile(r"<!\s*(DOCTYPE|ENTITY)\b", re.IGNORECASE)
_TOUCHSTONE_EXT_RE = re.compile(r"\.s(\d+)p$", re.IGNORECASE)
_ORPSIM_ERR_RE = re.compile(r"ERROR\((ORPSIM-\d+)\)\s*:\s*(.+)")
_COMMANDER_DONE_RE = re.compile(
    r"Successfully\s+Completed\s+(\d+)\s+of\s+(\d+)\s+Commands",
    re.IGNORECASE,
)
_DELTA_S_ROW_RE = re.compile(
    r"^\|\s*(\d+)\s*\|.*?\|\s*([0-9.]+e[+-]?\d+)\s*\|",
    re.MULTILINE | re.IGNORECASE,
)
_TEMP_VALUE_RE = re.compile(
    r"(?:Max(?:imum)?|Peak)\s+Temperature\s*[:=]\s*([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)",
    re.IGNORECASE,
)
_THD_RE = re.compile(
    r"TOTAL\s+HARMONIC\s+DISTORTION\s*=\s*([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\s*PERCENT",
    re.IGNORECASE,
)
_DC_COMP_RE = re.compile(
    r"DC\s+COMPONENT\s*=\s*([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)",
    re.IGNORECASE,
)
_FOUR_VAR_RE = re.compile(
    r"FOURIER\s+COMPONENTS\s+OF\s+TRANSIENT\s+RESPONSE\s+(\S+)",
    re.IGNORECASE,
)
_FOUR_ROW_RE = re.compile(
    r"^\s*(\d+)\s+"
    r"([-+]?\d+(?:\.\d+)?[eE][-+]?\d+)\s+"
    r"([-+]?\d+(?:\.\d+)?[eE][-+]?\d+)\s+"
    r"([-+]?\d+(?:\.\d+)?[eE][-+]?\d+)\s+"
    r"([-+]?\d+(?:\.\d+)?[eE][-+]?\d+)\s+"
    r"([-+]?\d+(?:\.\d+)?[eE][-+]?\d+)",
    re.MULTILINE,
)


def _error_payload(code: str, message: str, **extra: Any) -> dict[str, Any]:
  out: dict[str, Any] = {
      "ok": False,
      "error": {"code": code, "message": message},
  }
  out.update(extra)
  return out


def _read_source(
    path_or_text: str, *, is_text: bool = False
) -> tuple[str | None, str | None, dict[str, Any] | None]:
  if is_text:
    return path_or_text, "<inline>", None
  if not path_or_text or not os.path.isfile(path_or_text):
    return (
        None,
        path_or_text,
        _error_payload(
            "FILE_NOT_FOUND",
            f"Result file does not exist: {path_or_text!r}",
            path=path_or_text,
        ),
    )
  with open(path_or_text, "r", encoding="utf-8", errors="replace") as fh:
    return fh.read(), path_or_text, None


def _safe_parse_xml(
    xml_text: str, source_label: str
) -> tuple[ET.Element | None, dict[str, Any] | None]:
  if _XXE_RE.search(xml_text):
    return None, _error_payload(
        "UNSAFE_XML_DTD",
        f"Refusing XML with DOCTYPE/ENTITY declarations in {source_label}.",
        path=source_label,
    )
  try:
    return ET.fromstring(xml_text), None
  except ET.ParseError as exc:
    return None, _error_payload(
        "MALFORMED_XML",
        f"Failed to parse XML from {source_label}: {exc}",
        path=source_label,
    )


def _safe_float(raw: str | None) -> float | None:
  if raw is None:
    return None
  stripped = raw.strip()
  if not stripped or stripped in ("----", "NA", "N/A"):
    return None
  try:
    val = float(stripped)
  except ValueError:
    return None
  if math.isnan(val) or math.isinf(val):
    return None
  return val


def parse_powerdc_simulation_result_xml(
    path_or_text: str, *, is_text: bool = False
) -> dict[str, Any]:
  """Parses PowerDC `SimulationResult.xml` (`RESISTResults`, `VRMResults`, `SINKResults`)."""
  text, label, err = _read_source(path_or_text, is_text=is_text)
  if err is not None or text is None:
    return err or _error_payload("EMPTY_INPUT", "Empty XML input.")
  root, xml_err = _safe_parse_xml(text, label or "<xml>")
  if xml_err is not None or root is None:
    return xml_err or _error_payload("MALFORMED_XML", "Invalid XML root.")
  if root.tag != "PowerDCSimulationResult":
    return _error_payload(
        "UNEXPECTED_XML_ROOT",
        f"Expected <PowerDCSimulationResult>, got <{root.tag}>.",
        path=label,
    )

  resistances: list[dict[str, Any]] = []
  resist_parent = root.find("RESISTResults")
  if resist_parent is not None:
    for item in resist_parent.findall("RESISTANCE"):
      name = (item.attrib.get("Name") or "").strip()
      rv_elem = item.find("ResistValue")
      if rv_elem is None:
        # PowerDC echoes CSV header row ("Item Name") without a <ResistValue>.
        continue
      ohm = _safe_float(rv_elem.attrib.get("Value"))
      if ohm is None:
        continue
      pins: list[dict[str, Any]] = []
      for pin_el in item.findall("Pin"):
        maps = [
            {
                "circuit": m.attrib.get("CircuitName", ""),
                "pin": m.attrib.get("CircuitPinName", ""),
            }
            for m in pin_el.findall("Map")
        ]
        pins.append({
            "role": pin_el.attrib.get("Name", ""),
            "net": pin_el.attrib.get("NetName", ""),
            "maps": maps,
        })
      resistances.append({
          "name": name,
          "model": item.attrib.get("Model", ""),
          "pin1_name": rv_elem.attrib.get("Pin1Name", ""),
          "pin1_net": rv_elem.attrib.get("Pin1Net", ""),
          "pin2_name": rv_elem.attrib.get("Pin2Name", ""),
          "pin2_net": rv_elem.attrib.get("Pin2Net", ""),
          "resist_value_ohm": ohm,
          "resist_value_mohm": ohm * 1000.0,
          "pass_or_fail": rv_elem.attrib.get("PassOrFail", ""),
          "pins": pins,
      })

  vrms: list[dict[str, Any]] = []
  vrm_parent = root.find("VRMResults")
  if vrm_parent is not None:
    for vrm_el in list(vrm_parent):
      vrms.append({
          "tag": vrm_el.tag,
          "name": vrm_el.attrib.get("Name", ""),
          "voltage_v": _safe_float(
              vrm_el.attrib.get("Voltage") or vrm_el.attrib.get("OutputVoltage")
          ),
          "current_a": _safe_float(vrm_el.attrib.get("Current")),
          "pass_or_fail": vrm_el.attrib.get("PassOrFail", ""),
      })

  sinks: list[dict[str, Any]] = []
  sink_parent = root.find("SINKResults")
  sink_pass = (
      sink_parent.attrib.get("PassOrFail", "")
      if sink_parent is not None
      else ""
  )
  if sink_parent is not None:
    for sink_el in list(sink_parent):
      sinks.append({
          "tag": sink_el.tag,
          "name": sink_el.attrib.get("Name", ""),
          "nominal_voltage_v": _safe_float(
              sink_el.attrib.get("NominalVoltage")
              or sink_el.attrib.get("Voltage")
          ),
          "actual_voltage_v": _safe_float(
              sink_el.attrib.get("ActualVoltage")
              or sink_el.attrib.get("PositivePinAverageVoltage")
          ),
          "voltage_drop_v": _safe_float(sink_el.attrib.get("VoltageDrop")),
          "current_a": _safe_float(sink_el.attrib.get("Current")),
          "pass_or_fail": sink_el.attrib.get("PassOrFail", ""),
      })

  ohm_vals = [r["resist_value_ohm"] for r in resistances]
  return {
      "ok": True,
      "kind": "powerdc_simulation_result_xml",
      "path": label,
      "pass_or_fail": root.attrib.get("PassOrFail", ""),
      "contents": root.attrib.get("Contents", ""),
      "workspace_file": os.path.basename(
          root.attrib.get("PathOfWorkspaceFile", "")
      ),
      "measurement_count": len(resistances),
      "resistances": resistances,
      "min_resistance_ohm": min(ohm_vals) if ohm_vals else None,
      "max_resistance_ohm": max(ohm_vals) if ohm_vals else None,
      "vrm_count": len(vrms),
      "vrms": vrms,
      "sink_pass_or_fail": sink_pass,
      "sink_count": len(sinks),
      "sinks": sinks,
  }


def parse_powerdc_resis_csv(
    path_or_text: str, *, is_text: bool = False
) -> dict[str, Any]:
  """Parses PowerDC `CSVFolder/Resis.csv` resistance measurement table."""
  text, label, err = _read_source(path_or_text, is_text=is_text)
  if err is not None or text is None:
    return err or _error_payload("EMPTY_INPUT", "Empty CSV input.")
  reader = csv.reader(io.StringIO(text))
  rows = [[c.strip() for c in r] for r in reader if any(c.strip() for c in r)]
  if not rows:
    return _error_payload("EMPTY_CSV", f"No rows found in {label}.", path=label)
  headers = rows[0]
  measurements: list[dict[str, Any]] = []
  for r in rows[1:]:
    rec = {headers[i]: r[i] for i in range(min(len(headers), len(r)))}
    ohm = _safe_float(rec.get("Value(Ohm)") or rec.get("Resistance(Ohm)"))
    mohm = _safe_float(rec.get("Resistance(mOhm)") or rec.get("Value(mOhm)"))
    if ohm is None and mohm is not None:
      ohm = mohm / 1000.0
    elif mohm is None and ohm is not None:
      mohm = ohm * 1000.0
    measurements.append({
        "name": rec.get("Name") or rec.get("Block1") or "",
        "model": rec.get("Model", ""),
        "pin1_name": rec.get("Pin1Name") or rec.get("Block1") or "",
        "pin1_net": rec.get("Pin1Net", ""),
        "pin2_name": rec.get("Pin2Name") or rec.get("Block2") or "",
        "pin2_net": rec.get("Pin2Net", ""),
        "resist_value_ohm": ohm,
        "resist_value_mohm": mohm,
        "raw": rec,
    })
  ohm_vals = [
      m["resist_value_ohm"]
      for m in measurements
      if m["resist_value_ohm"] is not None
  ]
  return {
      "ok": True,
      "kind": "powerdc_resis_csv",
      "path": label,
      "headers": headers,
      "measurement_count": len(measurements),
      "measurements": measurements,
      "min_resistance_ohm": min(ohm_vals) if ohm_vals else None,
      "max_resistance_ohm": max(ohm_vals) if ohm_vals else None,
  }


def parse_powerdc_irdrop_csv(
    sink_csv_path: str | None = None,
    sinkpin_csv_path: str | None = None,
    *,
    sink_csv_text: str | None = None,
    sinkpin_csv_text: str | None = None,
    source_voltage_v: float | None = None,
    sink_current_a: float | None = None,
) -> dict[str, Any]:
  """Parses PowerDC IR-drop `Sink.csv` and/or `SinkPin.csv` outputs."""
  if (
      not sink_csv_path
      and not sinkpin_csv_path
      and sink_csv_text is None
      and sinkpin_csv_text is None
  ):
    return _error_payload(
        "MISSING_SINK_CSV",
        "Provide at least one of sink_csv_path or sinkpin_csv_path.",
    )

  sink_rows: list[dict[str, Any]] = []
  pin_rows: list[dict[str, Any]] = []

  if sink_csv_text is not None or sink_csv_path:
    text, label, err = _read_source(
        sink_csv_text if sink_csv_text is not None else (sink_csv_path or ""),
        is_text=sink_csv_text is not None,
    )
    if err is not None or text is None:
      return err or _error_payload("EMPTY_INPUT", "Empty Sink.csv")
    raw_rows = [
        [c.strip() for c in r]
        for r in csv.reader(io.StringIO(text))
        if any(c.strip() for c in r)
    ]
    if not raw_rows:
      return _error_payload("EMPTY_CSV", f"Empty Sink.csv at {label}.")
    hdr = raw_rows[0]
    for r in raw_rows[1:]:
      rec = {hdr[i]: r[i] for i in range(min(len(hdr), len(r)))}
      nom_v = _safe_float(
          rec.get("NominalVoltage(V)") or rec.get("NominalVoltage")
      )
      if nom_v is None and source_voltage_v is not None:
        nom_v = source_voltage_v
      act_v = _safe_float(
          rec.get("ActualVoltage(V)")
          or rec.get("PositivePinAverageVoltage(V)")
          or rec.get("AverageVoltage(V)")
          or rec.get("ActualVoltage")
      )
      drop_v = _safe_float(rec.get("VoltageDrop(V)"))
      drop_mv = _safe_float(rec.get("VoltageDrop(mV)"))
      if drop_v is None and drop_mv is not None:
        drop_v = drop_mv / 1000.0
      elif drop_v is None and nom_v is not None and act_v is not None:
        drop_v = nom_v - act_v
      curr_a = _safe_float(
          rec.get("Current(A)")
          or rec.get("ActualCurrent(A)")
          or rec.get("SinkCurrent(A)")
          or rec.get("TotalCurrent(A)")
          or rec.get("NominalCurrent(A)")
      )
      if curr_a is None and sink_current_a is not None:
        curr_a = sink_current_a
      eff_ohm = (
          drop_v / curr_a
          if (drop_v is not None and curr_a is not None and curr_a > 0.0)
          else None
      )
      sink_rows.append({
          "sink_name": (
              rec.get("SinkName") or rec.get("Sink") or rec.get("Name") or ""
          ),
          "nominal_voltage_v": nom_v,
          "actual_voltage_v": act_v,
          "voltage_drop_v": drop_v,
          "voltage_drop_mv": drop_v * 1000.0 if drop_v is not None else drop_mv,
          "current_a": curr_a,
          "effective_path_ohm": eff_ohm,
          "pass_or_fail": rec.get("PassFail") or rec.get("Pass/Fail") or "",
          "raw": rec,
      })

  if sinkpin_csv_text is not None or sinkpin_csv_path:
    text, label, err = _read_source(
        sinkpin_csv_text
        if sinkpin_csv_text is not None
        else (sinkpin_csv_path or ""),
        is_text=sinkpin_csv_text is not None,
    )
    if err is not None or text is None:
      return err or _error_payload("EMPTY_INPUT", "Empty SinkPin.csv")
    raw_rows = [
        [c.strip() for c in r]
        for r in csv.reader(io.StringIO(text))
        if any(c.strip() for c in r)
    ]
    if not raw_rows:
      return _error_payload("EMPTY_CSV", f"Empty SinkPin.csv at {label}.")
    hdr = raw_rows[0]
    for r in raw_rows[1:]:
      rec = {hdr[i]: r[i] for i in range(min(len(hdr), len(r)))}
      drop_v = _safe_float(rec.get("VoltageDrop(V)"))
      drop_mv = _safe_float(rec.get("VoltageDrop(mV)"))
      if drop_v is None and drop_mv is not None:
        drop_v = drop_mv / 1000.0
      curr_a = _safe_float(rec.get("PinCurrent(A)") or rec.get("Current(A)"))
      act_v = _safe_float(
          rec.get("Voltage(V)")
          or rec.get("ActualVoltage(V)")
          or rec.get("PinVoltage(V)")
          or rec.get("VoltageToReferenceNode(V)")
      )
      if drop_v is None and source_voltage_v is not None and act_v is not None:
        drop_v = source_voltage_v - act_v
      elif (
          act_v is None and source_voltage_v is not None and drop_v is not None
      ):
        act_v = source_voltage_v - drop_v
      eff_ohm = (
          drop_v / curr_a
          if (drop_v is not None and curr_a is not None and curr_a > 0.0)
          else None
      )
      pin_rows.append({
          "pin": rec.get("Pin") or rec.get("PinName") or "",
          "sink_name": rec.get("Sink") or rec.get("SinkName") or "",
          "actual_voltage_v": act_v,
          "voltage_drop_v": drop_v,
          "current_a": curr_a,
          "effective_path_ohm": eff_ohm,
          "raw": rec,
      })

  drops = [
      s["voltage_drop_v"] for s in sink_rows if s["voltage_drop_v"] is not None
  ] + [p["voltage_drop_v"] for p in pin_rows if p["voltage_drop_v"] is not None]
  actuals = [
      s["actual_voltage_v"]
      for s in sink_rows
      if s["actual_voltage_v"] is not None
  ] + [
      p["actual_voltage_v"]
      for p in pin_rows
      if p["actual_voltage_v"] is not None
  ]
  pin_ohms = [
      p["effective_path_ohm"]
      for p in pin_rows
      if p["effective_path_ohm"] is not None
  ]
  sink_ohms = [
      s["effective_path_ohm"]
      for s in sink_rows
      if s["effective_path_ohm"] is not None
  ]
  primary_ohm = (
      pin_ohms[0] if pin_ohms else (sink_ohms[0] if sink_ohms else None)
  )

  return {
      "ok": True,
      "kind": "powerdc_irdrop_csv",
      "sink_csv_path": sink_csv_path,
      "sinkpin_csv_path": sinkpin_csv_path,
      "sink_count": len(sink_rows),
      "sinks": sink_rows,
      "sink_pin_count": len(pin_rows),
      "sink_pins": pin_rows,
      "max_voltage_drop_v": max(drops) if drops else None,
      "min_actual_voltage_v": min(actuals) if actuals else None,
      "primary_effective_path_ohm": primary_ohm,
  }


def _extract_2d_matrix(seg_elem: ET.Element | None) -> list[list[float]] | None:
  if seg_elem is None:
    return None
  rows = int(seg_elem.attrib.get("Rows", "0") or 0)
  cols = int(seg_elem.attrib.get("Cols", "0") or 0)
  if rows <= 0 or cols <= 0:
    return None
  mat = [[0.0 for _ in range(cols)] for _ in range(rows)]
  for ele in seg_elem.findall("Ele"):
    ri = int(ele.attrib.get("Ri", "-1"))
    ci = int(ele.attrib.get("Ci", "-1"))
    val = _safe_float(ele.attrib.get("Val"))
    if 0 <= ri < rows and 0 <= ci < cols and val is not None:
      mat[ri][ci] = val
  return mat


def parse_tracecheck_xml(
    path_or_text: str, *, is_text: bool = False
) -> dict[str, Any]:
  """Parses PowerSI `TraceCKResult_*.xml` (`<SegL>`, `<SegC>`, single-ended & diff Z)."""
  text, label, err = _read_source(path_or_text, is_text=is_text)
  if err is not None or text is None:
    return err or _error_payload("EMPTY_INPUT", "Empty XML input.")
  root, xml_err = _safe_parse_xml(text, label or "<xml>")
  if xml_err is not None or root is None:
    return xml_err or _error_payload("MALFORMED_XML", "Invalid XML root.")
  if root.tag != "NetTrcLCCouplingMap":
    return _error_payload(
        "UNEXPECTED_XML_ROOT",
        f"Expected <NetTrcLCCouplingMap>, got <{root.tag}>.",
        path=label,
    )

  nets: list[dict[str, Any]] = []
  seg_l_count = 0
  seg_c_count = 0
  z0_se_values: list[float] = []
  zdiff_values: list[float] = []

  for net_el in root.findall("Net"):
    net_name = (net_el.attrib.get("Name") or "").strip()
    discontinuities = int(net_el.attrib.get("DisContinuities", "0") or 0)
    traces: list[dict[str, Any]] = []
    for tr_el in net_el.findall("Trace"):
      tr_name = (tr_el.attrib.get("Name") or "").strip()
      se_seg = tr_el.find("SESeg")
      diff_seg = tr_el.find("DiffSeg")
      se_imp_seg = tr_el.find("SEImpSeg")

      for container in (se_seg, diff_seg):
        if container is not None:
          if container.find("SegL") is not None:
            seg_l_count += 1
          if container.find("SegC") is not None:
            seg_c_count += 1

      active_seg = diff_seg if diff_seg is not None else se_seg
      seg_l = (
          _extract_2d_matrix(active_seg.find("SegL"))
          if active_seg is not None
          else None
      )
      seg_c = (
          _extract_2d_matrix(active_seg.find("SegC"))
          if active_seg is not None
          else None
      )

      z0_se_ohm: float | None = None
      if se_imp_seg is not None:
        l11 = _safe_float(se_imp_seg.attrib.get("L11"))
        c11 = _safe_float(se_imp_seg.attrib.get("C11"))
        if l11 is not None and c11 is not None and l11 > 0.0 and c11 > 0.0:
          z0_se_ohm = round(math.sqrt(l11 / c11), 4)
          z0_se_values.append(z0_se_ohm)
      elif seg_l and seg_c and seg_l[0][0] > 0.0 and seg_c[0][0] > 0.0:
        z0_se_ohm = round(math.sqrt(seg_l[0][0] / seg_c[0][0]), 4)
        z0_se_values.append(z0_se_ohm)

      z0_odd_ohm: float | None = None
      zdiff_ohm: float | None = None
      z0_even_ohm: float | None = None
      zcomm_ohm: float | None = None
      coupled_trace = ""
      if active_seg is not None:
        peer = active_seg.find("Seg")
        if peer is not None:
          coupled_trace = peer.attrib.get("Name", "")

      if (
          seg_l is not None
          and seg_c is not None
          and len(seg_l) >= 2
          and len(seg_l[0]) >= 2
          and len(seg_c) >= 2
          and len(seg_c[0]) >= 2
      ):
        l_self = seg_l[0][0]
        l_mut = abs(seg_l[0][1])
        c_self = seg_c[0][0]
        c_mut = abs(seg_c[0][1])  # Maxwell off-diagonal C12 is -Cm
        l_odd = l_self - l_mut
        c_odd = c_self + c_mut
        l_even = l_self + l_mut
        c_even = c_self - c_mut
        if l_odd > 0.0 and c_odd > 0.0:
          z0_odd_ohm = round(math.sqrt(l_odd / c_odd), 4)
          zdiff_ohm = round(2.0 * z0_odd_ohm, 4)
          zdiff_values.append(zdiff_ohm)
        if l_even > 0.0 and c_even > 0.0:
          z0_even_ohm = round(math.sqrt(l_even / c_even), 4)
          zcomm_ohm = round(0.5 * z0_even_ohm, 4)

      length_m = _safe_float(
          active_seg.attrib.get("Length")
          if active_seg is not None
          else (
              se_imp_seg.attrib.get("Length")
              if se_imp_seg is not None
              else None
          )
      )
      traces.append({
          "trace_name": tr_name,
          "length_m": length_m,
          "coupled_trace": coupled_trace,
          "seg_l_h_per_m": seg_l,
          "seg_c_f_per_m": seg_c,
          "z0_se_ohm": z0_se_ohm,
          "z0_odd_ohm": z0_odd_ohm,
          "zdiff_ohm": zdiff_ohm,
          "z0_even_ohm": z0_even_ohm,
          "zcomm_ohm": zcomm_ohm,
      })

    nets.append({
        "net_name": net_name,
        "discontinuities": discontinuities,
        "traces": traces,
    })

  return {
      "ok": True,
      "kind": "powersi_traceck_xml",
      "path": label,
      "net_count": len(nets),
      "seg_l_count": seg_l_count,
      "seg_c_count": seg_c_count,
      "nets": nets,
      "typ_z0_se_ohm": z0_se_values[0] if z0_se_values else None,
      "typ_zdiff_ohm": zdiff_values[0] if zdiff_values else None,
  }


def _read_csv_dict_rows(
    path_or_text: str, *, is_text: bool = False
) -> list[dict[str, str]]:
  if is_text:
    raw_text = path_or_text
  else:
    with open(path_or_text, "r", encoding="utf-8", errors="replace") as fh:
      raw_text = fh.read()
  rows = [
      [c.strip() for c in r]
      for r in csv.reader(io.StringIO(raw_text))
      if any(c.strip() for c in r)
  ]
  if len(rows) < 2:
    return []
  hdr = rows[0]
  return [
      {hdr[i]: r[i] for i in range(min(len(hdr), len(r)))} for r in rows[1:]
  ]


def parse_tracecheck_summary_csvs(
    imp_sum_path: str | None = None,
    diff_imp_sum_path: str | None = None,
    cpl_sum_path: str | None = None,
    *,
    imp_sum_text: str | None = None,
    diff_imp_sum_text: str | None = None,
    cpl_sum_text: str | None = None,
) -> dict[str, Any]:
  """Parses PowerSI `*_ImpSum_*.csv`, `*_DiffImpSum_*.csv`, and `*_CplSum_*.csv`."""
  single_ended: list[dict[str, Any]] = []
  differential: list[dict[str, Any]] = []
  coupling: list[dict[str, Any]] = []

  imp_rows: list[dict[str, str]] = []
  if imp_sum_text is not None:
    imp_rows = _read_csv_dict_rows(imp_sum_text, is_text=True)
  elif imp_sum_path and os.path.isfile(imp_sum_path):
    imp_rows = _read_csv_dict_rows(imp_sum_path)
  for rec in imp_rows:
    single_ended.append({
        "net_name": rec.get("Net Name") or rec.get("Net name") or "",
        "typ_z0_ohm": _safe_float(rec.get("Typ Impedance (ohm)")),
        "max_z0_ohm": _safe_float(rec.get("Max Impedance (ohm)")),
        "min_z0_ohm": _safe_float(rec.get("Min Impedance (ohm)")),
        "length_mm": _safe_float(rec.get("Trace Total Length(mm)")),
        "delay_ns": _safe_float(rec.get("Trace Delay(ns)")),
        "r_mohm": _safe_float(rec.get("R (mOhm)")),
        "l_nh": _safe_float(rec.get("L (nH)")),
        "c_pf": _safe_float(rec.get("C (pF)")),
    })

  diff_rows: list[dict[str, str]] = []
  if diff_imp_sum_text is not None:
    diff_rows = _read_csv_dict_rows(diff_imp_sum_text, is_text=True)
  elif diff_imp_sum_path and os.path.isfile(diff_imp_sum_path):
    diff_rows = _read_csv_dict_rows(diff_imp_sum_path)
  for rec in diff_rows:
    differential.append({
        "pair_name": rec.get("Net name") or rec.get("Net Name") or "",
        "typ_zdiff_ohm": _safe_float(rec.get("Typ Diff Impedance (Ohm)")),
        "max_zdiff_ohm": _safe_float(rec.get("Max Diff Impedance (Ohm)")),
        "min_zdiff_ohm": _safe_float(rec.get("Min Diff Impedance (Ohm)")),
        "mismatch_length_mm": _safe_float(rec.get("Mismatch Length(mm)")),
        "mismatch_delay_ps": _safe_float(rec.get("Mismatch delay(ps)")),
    })

  cpl_rows: list[dict[str, str]] = []
  if cpl_sum_text is not None:
    cpl_rows = _read_csv_dict_rows(cpl_sum_text, is_text=True)
  elif cpl_sum_path and os.path.isfile(cpl_sum_path):
    cpl_rows = _read_csv_dict_rows(cpl_sum_path)
  for rec in cpl_rows:
    coupling.append({
        "net_name": rec.get("Net name") or rec.get("Net Name") or "",
        "max_aggressor": (
            None
            if rec.get("Max coupling aggressor net name") in (None, "----")
            else rec.get("Max coupling aggressor net name")
        ),
        "max_coupling_pct": _safe_float(rec.get("Max coupling coef (%)")),
        "total_coupling_index_mm_pct": _safe_float(
            rec.get("Total coupling index (mm-%)")
        ),
    })

  return {
      "ok": True,
      "kind": "powersi_traceck_csv_summary",
      "single_ended": single_ended,
      "differential": differential,
      "coupling": coupling,
  }


def classify_touchstone_filename(path: str) -> str:
  """Classifies PowerSI / Clarity Touchstone output variant by filename."""
  stem, _ = os.path.splitext(os.path.basename(path))
  lower = stem.lower()
  if lower.endswith("_dcfitted_customized"):
    return "dcfitted_customized"
  if lower.endswith("_dcfitted"):
    return "dcfitted_legacy"
  if lower.endswith("_dc"):
    return "dc_raw"
  if lower.endswith("_s"):
    return "swept_raw"
  if lower.endswith("_fit"):
    return "clarity_fit"
  return "generic"


def parse_touchstone_dcfitted(
    path: str,
    *,
    is_text: bool = False,
    source_name: str = "",
    require_dc: bool = True,
    require_dcfitted_customized_name: bool = False,
) -> dict[str, Any]:
  """Parses a Touchstone `.sNp` file and validates the `0 Hz` DC point contract."""
  text, label, err = _read_source(path, is_text=is_text)
  if err is not None or text is None:
    return err or _error_payload("EMPTY_INPUT", "Empty Touchstone input.")
  eff_path = source_name or (label if not is_text else "inline.s2p") or ""
  base_info = core_parsers.parse_touchstone_text(text, path=eff_path)
  if not base_info.get("ok"):
    return dict(base_info)

  variant = classify_touchstone_filename(eff_path)
  warnings: list[str] = []
  sanitized_comments = [
      c
      for c in base_info.get("comments", [])
      if "computer host name" not in c.lower()
  ]

  has_dc = bool(base_info.get("has_dc_point"))
  if variant in ("dcfitted_legacy", "dc_raw") or (
      variant == "swept_raw" and not has_dc
  ):
    warnings.append(
        f"Touchstone file {os.path.basename(eff_path)!r} uses PowerSI variant "
        f"{variant!r} without a 0 Hz DC point; prefer "
        "'*_DCfitted_Customized.sNp' or a 0 Hz sweep for DC-accurate broadband"
        " extraction."
    )

  if require_dcfitted_customized_name and variant != "dcfitted_customized":
    return _error_payload(
        "TOUCHSTONE_WRONG_VARIANT",
        (
            "Expected '*_DCfitted_Customized.sNp', got "
            f"{os.path.basename(eff_path)!r} (variant={variant!r})."
        ),
        path=eff_path,
        variant=variant,
        warnings=warnings,
    )

  f_start = base_info.get("freq_start_hz")
  if require_dc and not has_dc:
    return _error_payload(
        "TOUCHSTONE_MISSING_DC_POINT",
        (
            f"Touchstone file {os.path.basename(eff_path)!r} starts at"
            f" f0={f_start} Hz instead of 0.0 Hz. Configure f_start_hz=0.0 in"
            " '.SimulationParameters' or read '*_DCfitted_Customized.sNp'."
        ),
        path=eff_path,
        variant=variant,
        freq_start_hz=f_start,
        has_dc_point=False,
        warnings=warnings,
    )

  out = dict(base_info)
  out["variant"] = variant
  out["comments"] = sanitized_comments
  out["warnings"] = warnings
  return out


def select_powersi_touchstone_file(
    candidate_paths: Sequence[str], *, require_dc: bool = True
) -> tuple[str | None, list[str]]:
  """Selects `*_DCfitted_Customized.sNp` first, else non-`_dc` Touchstone output."""
  snp_files = [
      p
      for p in candidate_paths
      if _TOUCHSTONE_EXT_RE.search(os.path.basename(p))
  ]
  warnings: list[str] = []
  if not snp_files:
    return None, warnings
  customized = [
      p
      for p in snp_files
      if classify_touchstone_filename(p) == "dcfitted_customized"
  ]
  if customized:
    return sorted(customized)[-1], warnings
  non_dc_raw = [
      p
      for p in snp_files
      if classify_touchstone_filename(p) not in ("dc_raw", "dcfitted_legacy")
  ]
  if require_dc and len(snp_files) > 1:
    warnings.append(
        "No '*_DCfitted_Customized.sNp' file found among Touchstone outputs; "
        "inspecting primary .sNp artifact for 0 Hz DC point."
    )
  if non_dc_raw:
    return sorted(non_dc_raw)[-1], warnings
  return sorted(snp_files)[-1], warnings


def parse_clarity_runlog(
    path_or_text: str,
    *,
    is_text: bool = False,
    config_path: str | None = None,
    config_text: str | None = None,
    table_summary_path: str | None = None,
    table_summary_text: str | None = None,
) -> dict[str, Any]:
  """Parses Clarity 3D Workbench / Celsius3D `.tcl.runlog`, `.config`, and summary."""
  text, label, err = _read_source(path_or_text, is_text=is_text)
  if err is not None or text is None:
    return err or _error_payload("EMPTY_INPUT", "Empty runlog.")

  commands = re.findall(r"sigrity::[A-Za-z0-9_:]+", text)
  replay_succeeded = "tcl replay succeeded" in text.lower()
  has_resource_cfg = "dynamicclarity3dresource" in text.lower()
  error_lines = [
      ln.strip()
      for ln in text.splitlines()
      if re.search(r"\b(?:ERROR|FAIL|Asset failed|E\d{4}:)\b", ln)
  ]

  resource_config: dict[str, Any] | None = None
  raw_cfg = config_text
  if raw_cfg is None and config_path and os.path.isfile(config_path):
    try:
      with open(config_path, "r", encoding="utf-8", errors="replace") as fh:
        raw_cfg = fh.read()
    except OSError:
      raw_cfg = None
  if raw_cfg is not None:
    try:
      cfg_data = json.loads(raw_cfg)
      if isinstance(cfg_data, Mapping):
        resources = cfg_data.get("resources")
        first_res = (
            resources[0]
            if isinstance(resources, list)
            and resources
            and isinstance(resources[0], Mapping)
            else {}
        )
        resource_config = {
            "parallel_count": cfg_data.get("parallel_count"),
            "cpus": first_res.get("cpus"),
            "memory": first_res.get("memory"),
        }
    except ValueError:
      resource_config = None

  adaptive_passes: list[dict[str, Any]] = []
  raw_ts = table_summary_text
  if (
      raw_ts is None
      and table_summary_path
      and os.path.isfile(table_summary_path)
  ):
    try:
      with open(
          table_summary_path, "r", encoding="utf-8", errors="replace"
      ) as fh:
        raw_ts = fh.read()
    except OSError:
      raw_ts = None
  if raw_ts is not None:
    for pass_idx, delta_s in _DELTA_S_ROW_RE.findall(raw_ts):
      val = _safe_float(delta_s)
      if val is not None:
        adaptive_passes.append({"pass": int(pass_idx), "delta_s": val})

  return {
      "ok": not error_lines,
      "kind": "clarity_runlog",
      "path": label,
      "replay_succeeded": replay_succeeded,
      "has_dynamic_resource_setup": has_resource_cfg,
      "command_count": len(commands),
      "commands": commands,
      "errors": error_lines,
      "resource_config": resource_config,
      "adaptive_passes": adaptive_passes,
  }


def parse_celsius_or_commander_log(
    path_or_text: str, *, is_text: bool = False
) -> dict[str, Any]:
  """Parses Celsius EC `Commander.exe` log or Celsius3D/CFD `.tcl.runlog`."""
  text, label, err = _read_source(path_or_text, is_text=is_text)
  if err is not None or text is None:
    return err or _error_payload("EMPTY_INPUT", "Empty thermal log.")

  m_cmd = _COMMANDER_DONE_RE.search(text)
  if m_cmd is not None or "> commander" in text.lower():
    completed = int(m_cmd.group(1)) if m_cmd else 0
    total = int(m_cmd.group(2)) if m_cmd else 0
    failures = [
        ln.strip()
        for ln in text.splitlines()
        if re.search(r"\b(?:error|fatal|exception)\b", ln, re.IGNORECASE)
    ]
    warnings = [
        ln.strip()
        for ln in text.splitlines()
        if "failed to add command" in ln.lower()
    ]
    return {
        "ok": not failures,
        "kind": "celsius_commander_log",
        "path": label,
        "engine": "Commander",
        "completed_commands": completed,
        "total_commands": total,
        "warnings": warnings,
        "errors": failures,
    }

  base = parse_clarity_runlog(text, is_text=True)
  temps = [
      float(v)
      for v in _TEMP_VALUE_RE.findall(text)
      if _safe_float(v) is not None
  ]
  return {
      "ok": bool(base.get("ok")),
      "kind": "celsius_tcl_log",
      "path": label,
      "engine": "Celsius3D",
      "replay_succeeded": base.get("replay_succeeded", False),
      "command_count": base.get("command_count", 0),
      "max_temperature_c": max(temps) if temps else None,
      "errors": base.get("errors", []),
  }


def parse_pspice_out(
    path_or_text: str, *, is_text: bool = False
) -> dict[str, Any]:
  """Parses PSpice `.out` listing (`JOB CONCLUDED`, `ORPSIM` errors, `.PRINT`, `.FOUR`)."""
  text, label, err = _read_source(path_or_text, is_text=is_text)
  if err is not None or text is None:
    return err or _error_payload("EMPTY_INPUT", "Empty PSpice .out file.")

  orpsim_errors = [
      {"code": code, "message": msg.strip()}
      for code, msg in _ORPSIM_ERR_RE.findall(text)
  ]
  job_concluded = "JOB CONCLUDED" in text.upper()

  fourier_blocks: list[dict[str, Any]] = []
  parts = re.split(
      r"(?=FOURIER\s+COMPONENTS\s+OF\s+TRANSIENT\s+RESPONSE)",
      text,
      flags=re.IGNORECASE,
  )
  for blk in parts[1:]:
    m_var = _FOUR_VAR_RE.search(blk)
    m_dc = _DC_COMP_RE.search(blk)
    m_thd = _THD_RE.search(blk)
    harmonics = [
        {
            "harmonic_no": int(hno),
            "frequency_hz": float(freq),
            "fourier_component": float(fcomp),
            "normalized_component": float(ncomp),
            "phase_deg": float(ph),
            "normalized_phase_deg": float(nph),
        }
        for hno, freq, fcomp, ncomp, ph, nph in _FOUR_ROW_RE.findall(blk)
    ]
    fourier_blocks.append({
        "variable": m_var.group(1) if m_var else "",
        "dc_component": float(m_dc.group(1)) if m_dc else None,
        "thd_percent": float(m_thd.group(1)) if m_thd else None,
        "harmonic_count": len(harmonics),
        "harmonics": harmonics,
    })

  print_tables: list[dict[str, Any]] = []
  lines = text.splitlines()
  idx = 0
  while idx < len(lines):
    stripped = lines[idx].strip()
    if re.match(r"^(?:FREQ|TIME|V_\S+|I_\S+)\s+\S+", stripped):
      cols = stripped.split()
      data_rows: list[list[float]] = []
      idx += 1
      while idx < len(lines):
        row_str = lines[idx].strip()
        if not row_str:
          idx += 1
          if data_rows:
            break
          continue
        toks = row_str.split()
        vals = [_safe_float(t) for t in toks]
        if len(toks) == len(cols) and all(v is not None for v in vals):
          data_rows.append([float(v) for v in vals if v is not None])
          idx += 1
        else:
          break
      if data_rows:
        print_tables.append({
            "columns": cols,
            "row_count": len(data_rows),
            "first_row": data_rows[0],
            "last_row": data_rows[-1],
        })
      continue
    idx += 1

  ok = job_concluded and not orpsim_errors
  if not ok:
    code = (
        orpsim_errors[0]["code"] if orpsim_errors else "PSPICE_JOB_INCOMPLETE"
    )
    msg = (
        orpsim_errors[0]["message"]
        if orpsim_errors
        else "PSpice output is missing 'JOB CONCLUDED'."
    )
    return _error_payload(
        code,
        msg,
        path=label,
        job_concluded=job_concluded,
        orpsim_errors=orpsim_errors,
        print_table_count=len(print_tables),
        fourier_count=len(fourier_blocks),
    )

  return {
      "ok": True,
      "kind": "pspice_out",
      "path": label,
      "job_concluded": job_concluded,
      "orpsim_errors": orpsim_errors,
      "print_table_count": len(print_tables),
      "print_tables": print_tables,
      "fourier_count": len(fourier_blocks),
      "fourier": fourier_blocks,
  }


def parse_extracta_ascii(
    path_or_text: str,
    *,
    is_text: bool = False,
    expected_fields: Sequence[str] | None = None,
) -> dict[str, Any]:
  """Parses Allegro `extracta` ASCII dump (`A!/J!/S!` or `-q -s -k` space-delimited)."""
  text, label, err = _read_source(path_or_text, is_text=is_text)
  if err is not None or text is None:
    return err or _error_payload("EMPTY_INPUT", "Empty extracta dump.")

  for raw_line in text.splitlines():
    stripped = raw_line.strip()
    if re.search(
        r"^(?:Failed to open the drawing|ERROR\b.*drawing|Cannot open)",
        stripped,
        re.IGNORECASE,
    ):
      return _error_payload("EXTRACTA_OPEN_FAILED", stripped, path=label)

  has_bang_records = any(
      ln.strip().startswith(("A!", "J!", "S!")) for ln in text.splitlines()
  )
  tables: list[dict[str, Any]] = []

  if has_bang_records:
    current_fields: list[str] = []
    current_rows: list[dict[str, str]] = []
    summary_rows: list[list[str]] = []

    for raw_line in text.splitlines():
      line = raw_line.strip()
      if not line:
        continue
      if line.startswith("A!"):
        if current_fields and (current_rows or summary_rows):
          tables.append({
              "fields": current_fields,
              "row_count": len(current_rows),
              "rows": current_rows,
              "summary": summary_rows,
          })
          current_rows = []
          summary_rows = []
        parts = line[2:].split("!")
        if parts and parts[-1] == "":
          parts = parts[:-1]
        current_fields = [p.strip() for p in parts]
      elif line.startswith("J!"):
        parts = line[2:].split("!")
        if parts and parts[-1] == "":
          parts = parts[:-1]
        summary_rows.append([p.strip() for p in parts])
      elif line.startswith("S!"):
        parts = line[2:].split("!")
        if parts and parts[-1] == "":
          parts = parts[:-1]
        if current_fields:
          rec = {
              current_fields[i]: parts[i].strip()
              for i in range(min(len(current_fields), len(parts)))
          }
        else:
          rec = {f"col_{i}": p.strip() for i, p in enumerate(parts)}
        current_rows.append(rec)

    if current_fields or current_rows or summary_rows:
      tables.append({
          "fields": current_fields,
          "row_count": len(current_rows),
          "rows": current_rows,
          "summary": summary_rows,
      })
  else:
    # `-q -s -k` quiet space-delimited mode: no `A!/J!/S!` record prefixes,
    # single `' '` separator per field (empty middle field -> two consecutive spaces).
    field_list = [
        str(f).strip() for f in expected_fields or () if str(f).strip()
    ]
    quiet_rows: list[dict[str, str]] = []
    max_cols = len(field_list)
    for raw_line in text.splitlines():
      clean_ln = raw_line.rstrip("\r\n")
      if not clean_ln.strip():
        continue
      if field_list:
        space_parts = clean_ln.split(" ")
        if len(space_parts) == len(field_list):
          parts = [p.strip() for p in space_parts]
        elif "\t" in clean_ln:
          parts = [p.strip() for p in clean_ln.split("\t")]
        else:
          ws_parts = clean_ln.split()
          if 2 <= len(ws_parts) < len(field_list):
            pad = [""] * (len(field_list) - len(ws_parts))
            parts = [ws_parts[0], *pad, *ws_parts[1:]]
          else:
            parts = ws_parts
        rec = {
            field_list[i]: parts[i] if i < len(parts) else ""
            for i in range(len(field_list))
        }
      else:
        parts = [p.strip() for p in clean_ln.split(" ")]
        max_cols = max(max_cols, len(parts))
        rec = {f"col_{i}": p for i, p in enumerate(parts)}
      quiet_rows.append(rec)

    if quiet_rows:
      eff_fields = (
          field_list if field_list else [f"col_{i}" for i in range(max_cols)]
      )
      tables.append({
          "fields": eff_fields,
          "row_count": len(quiet_rows),
          "rows": quiet_rows,
          "summary": [],
      })

  total_rows = sum(t["row_count"] for t in tables)
  return {
      "ok": True,
      "kind": "extracta_ascii",
      "path": label,
      "table_count": len(tables),
      "total_rows": total_rows,
      "tables": tables,
  }


_BBS_TARGET_ERR_RE = re.compile(
    r"target\s+fitting\s+error\s*=\s*([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)",
    re.IGNORECASE,
)
_BBS_ITER_ERR_RE = re.compile(
    r"Iteration\s+step\s*=\s*(\d+)\s*,\s*Max\s+fitting\s+error\s*=\s*"
    r"([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)",
    re.IGNORECASE,
)
_BBS_SAVED_CKT_RE = re.compile(
    r"saved\s+circuit\s+file\s+is\s*:\s*(.+)", re.IGNORECASE
)
_BBS_SAVED_SNP_RE = re.compile(
    r"saved\s+s-parameter\s+file\s+is\s*:\s*(.+)", re.IGNORECASE
)
_BBS_COMPLETED_RE = re.compile(
    r"Completed\s*\(\s*Used\s+CPU\s+Number:\s*(\d+)\s*,\s*"
    r"Extraction\s+Mode:\s*([^,)]+),\s*Simulation\s+Time:\s*"
    r"([-+]?\d+(?:\.\d+)?)\s*Sec",
    re.IGNORECASE,
)
_BBS_ERR_ORDER_ROW_RE = re.compile(
    r"^\s*\[\s*(\d+)\s*,\s*(\d+)\s*\]\s+"
    r"([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)\s+(\d+)\s*$",
    re.MULTILINE,
)


def parse_bbs_fit_log(
    path_or_text: str,
    *,
    is_text: bool = False,
    error_order_path: str | None = None,
    error_order_text: str | None = None,
) -> dict[str, Any]:
  """Parses Broadband SPICE (`BbsCon.exe`) `.log` and `Error_Order.txt` fit metrics."""
  text, label, err = _read_source(path_or_text, is_text=is_text)
  if err is not None or text is None:
    return err or _error_payload("EMPTY_INPUT", "Empty Broadband SPICE log.")

  m_target = _BBS_TARGET_ERR_RE.search(text)
  target_err = _safe_float(m_target.group(1)) if m_target else None

  iters = _BBS_ITER_ERR_RE.findall(text)
  iteration_count = int(iters[-1][0]) if iters else 0
  max_fit_err = _safe_float(iters[-1][1]) if iters else None

  tol_satisfied = "fitting tolerance is satisfied" in text.lower()
  low_txt = text.lower()
  is_passive = (
      "model is passive" in low_txt or "passivity is enforced" in low_txt
  ) and "not passive" not in low_txt

  m_ckt = _BBS_SAVED_CKT_RE.search(text)
  saved_ckt = (
      os.path.basename(m_ckt.group(1).strip().replace("\\", "/"))
      if m_ckt
      else ""
  )
  m_snp = _BBS_SAVED_SNP_RE.search(text)
  saved_snp = (
      os.path.basename(m_snp.group(1).strip().replace("\\", "/"))
      if m_snp
      else ""
  )

  m_comp = _BBS_COMPLETED_RE.search(text)
  cpu_count = int(m_comp.group(1)) if m_comp else None
  extraction_mode = m_comp.group(2).strip() if m_comp else ""
  sim_time_s = _safe_float(m_comp.group(3)) if m_comp else None

  eo_raw = error_order_text
  if eo_raw is None and error_order_path and os.path.isfile(error_order_path):
    try:
      with open(
          error_order_path, "r", encoding="utf-8", errors="replace"
      ) as fh:
        eo_raw = fh.read()
    except OSError:
      eo_raw = None

  port_pairs: list[dict[str, Any]] = []
  if eo_raw:
    for p_i, p_j, rms_str, order_str in _BBS_ERR_ORDER_ROW_RE.findall(eo_raw):
      rms_val = _safe_float(rms_str)
      if rms_val is not None:
        port_pairs.append({
            "row": int(p_i),
            "col": int(p_j),
            "rms_error": rms_val,
            "pole_order": int(order_str),
        })

  rms_vals = [p["rms_error"] for p in port_pairs]
  orders = [p["pole_order"] for p in port_pairs]
  ok = bool(tol_satisfied or m_comp is not None or port_pairs)
  if not ok:
    return _error_payload(
        "BBS_FIT_INCOMPLETE",
        "Broadband SPICE log did not report a completed fit.",
        path=label,
    )

  return {
      "ok": True,
      "kind": "broadband_spice_fit_log",
      "path": label,
      "target_fitting_error": target_err,
      "max_fitting_error": max_fit_err,
      "iteration_steps": iteration_count,
      "tolerance_satisfied": tol_satisfied,
      "is_passive": is_passive,
      "extraction_mode": extraction_mode,
      "cpu_count": cpu_count,
      "simulation_time_s": sim_time_s,
      "saved_circuit_file": saved_ckt,
      "saved_sparam_file": saved_snp,
      "port_pair_count": len(port_pairs),
      "port_pair_errors": port_pairs,
      "max_port_rms_error": max(rms_vals) if rms_vals else None,
      "max_pole_order": max(orders) if orders else None,
  }


_LICENSE_WAIT_LOG_RE = re.compile(
    r"Attempt\s+\d+\s+of\s+finding\s+an\s+available\s+license",
    re.IGNORECASE,
)
_SILENT_SOLVER_ERROR_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "LICENSE_UNAVAILABLE",
        re.compile(
            r"license\s+required\s+to\s+run\b.*\bis\s+not\s+available|"
            r"Failed\s+to\s+check\s*out\s+.*license|"
            r"No\s+license\s+available",
            re.IGNORECASE,
        ),
    ),
    (
        "SOLVER_TCL_UNSUPPORTED",
        re.compile(
            r"\b(?:isn't|is\s+not)\s+supported\b|Unsupported\s+parameter\s*:",
            re.IGNORECASE,
        ),
    ),
    (
        "SOLVER_TCL_INVALID_COMMAND",
        re.compile(r"\binvalid\s+command\s+name\b", re.IGNORECASE),
    ),
    (
        "SOLVER_TCL_SYNTAX_ERROR",
        re.compile(r"\bwrong\s+#\s+args:", re.IGNORECASE),
    ),
    (
        "PROJECT_OPEN_FAILED",
        re.compile(
            r"Failed\s+to\s+open\s+the\s+drawing|"
            r"Cannot\s+open\s+drawing|"
            r"Incomplete\s+SPD\s+file",
            re.IGNORECASE,
        ),
    ),
    (
        "MISSING_CLARITY_RESOURCE_CONFIG",
        re.compile(
            r"Clarity\s+3D\s+setup\s+configuration\s+file\b.*could\s+not\s+be\s+found",
            re.IGNORECASE,
        ),
    ),
    (
        "SOLVER_INCOMPLETE_SETUP",
        re.compile(
            r"Starting\s+component\s+is\s+empty|"
            r"Failed\s+to\s+run\s+the\s+simulation",
            re.IGNORECASE,
        ),
    ),
)


def diagnose_workdir_solver_logs(
    log_entries: Sequence[tuple[str, str]], *, timed_out: bool = False
) -> dict[str, Any] | None:
  """Detects silent `rc=0` Tcl/solver failures and `-wait:1` license queues in logs."""
  if timed_out:
    for fname, content in log_entries:
      for raw_ln in (content or "").splitlines():
        if "--Run Python Command:" in raw_ln or "--Run Tcl Command:" in raw_ln:
          continue
        if _LICENSE_WAIT_LOG_RE.search(raw_ln):
          return {
              "code": "LICENSE_WAIT",
              "message": (
                  "Solver timed out while queued waiting for an available "
                  f"license seat ({raw_ln.strip()})."
              ),
              "log_file": os.path.basename(fname),
          }

  for fname, content in log_entries:
    for raw_ln in (content or "").splitlines():
      if "--Run Python Command:" in raw_ln or "--Run Tcl Command:" in raw_ln:
        continue
      stripped = raw_ln.strip()
      if not stripped:
        continue
      for err_code, pat in _SILENT_SOLVER_ERROR_PATTERNS:
        if pat.search(stripped):
          return {
              "code": err_code,
              "message": (
                  f"Solver log {os.path.basename(fname)!r} reported error: "
                  f"{stripped}"
              ),
              "log_file": os.path.basename(fname),
          }
  return None
