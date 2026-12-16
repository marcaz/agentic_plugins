"""AEDT process and gRPC port discovery with stdlib OS fallbacks.

Uses `psutil` when installed, and falls back to `/proc` + `ss -ltnp` on Linux
or `tasklist` + `netstat -ano` on Windows so `list_aedt_sessions` never
silently returns `[]` on machines without `psutil`.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
import csv
import datetime
import importlib
import io
import os
import pathlib
import re
import subprocess
from typing import Any, TYPE_CHECKING

if not TYPE_CHECKING and "install_detect" not in globals():
  import install_detect  # pylint: disable=g-import-not-at-top
  import target as target_mod  # pylint: disable=g-import-not-at-top

_AEDT_PROCESS_NAMES = frozenset({"ansysedt.exe", "ansysedt"})
_WILDCARD_IPV4 = ".".join(("0", "0", "0", "0"))
_LOCAL_BIND_ADDRESSES = frozenset({
    "127.0.0.1",
    "::1",
    _WILDCARD_IPV4,
    "::",
    "*",
    "[::]",
    "[::1]",
})
_SS_PID_RE = re.compile(r"pid=(?P<pid>\d+)")
_SS_ADDR_RE = re.compile(r"^(?P<addr>.+):(?P<port>\d+)$")


def _default_cmd_runner(argv: Sequence[str]) -> str:
  try:
    proc = subprocess.run(
        list(argv),
        capture_output=True,
        text=True,
        timeout=5.0,
        check=False,
        stdin=subprocess.DEVNULL,
    )
  except (OSError, subprocess.SubprocessError):
    return ""
  return proc.stdout or ""


def _started_at(timestamp: Any) -> str | None:
  if not isinstance(timestamp, (int, float)) or isinstance(timestamp, bool):
    return None
  try:
    dt = datetime.datetime.fromtimestamp(timestamp, datetime.timezone.utc)
    return dt.isoformat()
  except (OSError, OverflowError, ValueError):
    return None


def _version_from_executable(executable: str | None) -> str | None:
  if not executable:
    return None
  version, _ = install_detect.infer_version_from_path(executable)
  return version or None


def _connection_address(connection: Any) -> tuple[str | None, int | None]:
  address = getattr(connection, "laddr", None)
  if not address:
    return None, None
  ip = getattr(address, "ip", None)
  port = getattr(address, "port", None)
  if ip is None and isinstance(address, tuple) and len(address) >= 2:
    ip, port = address[0], address[1]
  return (
      str(ip) if ip is not None else None,
      port if isinstance(port, int) else None,
  )


def _extract_cmdline_grpc_port(tokens: Sequence[str]) -> int | None:
  for idx, tok in enumerate(tokens):
    if tok.lower() in {"-grpcsrv", "/grpcsrv"} and idx + 1 < len(tokens):
      try:
        port = int(tokens[idx + 1])
      except ValueError:
        continue
      if 0 < port <= 65535:
        return port
  return None


def _parse_ss_listening_ports(output: str) -> dict[int, list[int]]:
  """Parses `ss -ltnp` output into `{pid: [listening_ports...]}`."""
  ports_by_pid: dict[int, list[int]] = {}
  for raw_line in output.splitlines():
    line = raw_line.strip()
    if not line or not line.upper().startswith("LISTEN"):
      continue
    parts = line.split()
    if len(parts) < 4:
      continue
    local_field = parts[3]
    if "%" in local_field:
      host_part, port_part = local_field.rsplit(":", 1)
      host_part = host_part.split("%", 1)[0]
      local_field = f"{host_part}:{port_part}"
    addr_match = _SS_ADDR_RE.match(local_field)
    if not addr_match:
      continue
    addr = addr_match.group("addr")
    if addr not in _LOCAL_BIND_ADDRESSES and not addr.startswith("127."):
      continue
    try:
      port = int(addr_match.group("port"))
    except ValueError:
      continue
    if port <= 0 or port > 65535:
      continue
    for pid_match in _SS_PID_RE.finditer(line):
      pid = int(pid_match.group("pid"))
      ports_by_pid.setdefault(pid, []).append(port)
  return ports_by_pid


def _parse_windows_tasklist(output: str) -> list[int]:
  """Parses `tasklist /FO CSV /NH` output and returns matching AEDT PIDs."""
  pids: list[int] = []
  reader = csv.reader(io.StringIO(output))
  for row in reader:
    if len(row) < 2:
      continue
    image_name = row[0].strip().lower()
    if image_name not in _AEDT_PROCESS_NAMES:
      continue
    try:
      pid = int(row[1].strip().replace(",", ""))
    except ValueError:
      continue
    if pid > 0:
      pids.append(pid)
  return sorted(set(pids))


def _parse_windows_netstat(output: str) -> dict[int, list[int]]:
  """Parses `netstat -ano` output into `{pid: [listening_ports...]}`."""
  ports_by_pid: dict[int, list[int]] = {}
  for raw_line in output.splitlines():
    parts = raw_line.split()
    if len(parts) < 5 or parts[0].upper() != "TCP":
      continue
    state = parts[3].upper()
    if state != "LISTENING":
      continue
    addr_match = _SS_ADDR_RE.match(parts[1])
    if not addr_match:
      continue
    addr = addr_match.group("addr")
    if addr not in _LOCAL_BIND_ADDRESSES and not addr.startswith("127."):
      continue
    try:
      port = int(addr_match.group("port"))
      pid = int(parts[4])
    except ValueError:
      continue
    if pid > 0 and 0 < port <= 65535:
      ports_by_pid.setdefault(pid, []).append(port)
  return ports_by_pid


class SessionDiscovery:
  """Discovers local AEDT processes and listening gRPC ports without attaching."""

  def __init__(
      self,
      *,
      process_iter: Callable[[list[str]], Iterable[Any]] | None = None,
      net_connections: Callable[[str], list[Any]] | None = None,
      worker_client: Any = None,
      proc_root: str | pathlib.Path = "/proc",
      cmd_runner: Callable[[Sequence[str]], str] = _default_cmd_runner,
      os_name: str | None = None,
      allow_psutil: bool = True,
  ) -> None:
    """Initializes the session discovery service."""
    self._process_iter = process_iter
    self._net_connections = net_connections
    self._worker_client = worker_client
    self._proc_root = pathlib.Path(proc_root)
    self._cmd_runner = cmd_runner
    self._os_name = os_name
    self._allow_psutil = allow_psutil

  def list_sessions(self) -> list[dict[str, Any]]:
    """Lists running AEDT processes and their listening TCP ports."""
    psutil_sessions = self._try_psutil_discovery()
    if psutil_sessions is not None:
      return psutil_sessions

    effective_os = os.name if self._os_name is None else self._os_name
    if effective_os == "nt":
      return self._discover_windows()
    return self._discover_linux_proc()

  def probe_session(
      self,
      *,
      pid: int | None = None,
      port: int | None = None,
      host: str = "",
      timeout: float | None = None,
  ) -> dict[str, Any]:
    """Runs an active PyAEDT ping against an explicit AEDT session target."""
    if self._worker_client is None:
      raise RuntimeError("SessionDiscovery has no worker_client configured.")
    session_target = target_mod.SessionTarget.from_values(
        pid=pid, port=port, host=host
    )
    result = self._worker_client.execute(
        session_target,
        "ping",
        {},
        timeout=timeout,
    )
    if not isinstance(result, dict):
      raise RuntimeError("AEDT ping worker returned a non-object result.")
    return result

  def _try_psutil_discovery(self) -> list[dict[str, Any]] | None:
    process_iter = self._process_iter
    net_connections = self._net_connections
    if process_iter is None and net_connections is None:
      if not self._allow_psutil:
        return None
      try:
        psutil_mod = importlib.import_module("psutil")
      except ImportError:
        return None
      process_iter = lambda attrs: psutil_mod.process_iter(
          attrs=attrs, ad_value=None
      )
      net_connections = lambda kind: psutil_mod.net_connections(kind=kind)

    assert process_iter is not None
    records: dict[int, dict[str, Any]] = {}
    attrs = ["pid", "name", "exe", "cmdline", "create_time"]
    try:
      processes = list(process_iter(attrs))
    except OSError:
      return None

    for proc in processes:
      info = getattr(proc, "info", None)
      if not isinstance(info, dict):
        continue
      pid = info.get("pid")
      name = info.get("name")
      cmdline = info.get("cmdline") or []
      exe = info.get("exe")
      if not isinstance(pid, int) or pid <= 0:
        continue
      candidates = []
      if isinstance(name, str):
        candidates.append(name.lower())
      if isinstance(exe, str):
        candidates.append(os.path.basename(exe).lower())
      if isinstance(cmdline, (list, tuple)) and cmdline:
        candidates.append(os.path.basename(str(cmdline[0])).lower())
      if not any(c in _AEDT_PROCESS_NAMES for c in candidates):
        continue
      exe_str = exe if isinstance(exe, str) else None
      if not exe_str and isinstance(cmdline, (list, tuple)) and cmdline:
        exe_str = str(cmdline[0])
      ports: list[int] = []
      if isinstance(cmdline, (list, tuple)):
        grpc_port = _extract_cmdline_grpc_port([str(x) for x in cmdline])
        if grpc_port is not None:
          ports.append(grpc_port)
      records[pid] = {
          "pid": pid,
          "version": _version_from_executable(exe_str),
          "executable": exe_str,
          "started_at": _started_at(info.get("create_time")),
          "listening_ports": ports,
      }

    if not records:
      return []

    if net_connections is not None:
      try:
        conns = net_connections("tcp")
      except Exception:  # pylint: disable=broad-exception-caught
        conns = []
      for conn in conns:
        pid = getattr(conn, "pid", None)
        if (
            pid not in records
            or str(getattr(conn, "status", "")).upper() != "LISTEN"
        ):
          continue
        ip, port = _connection_address(conn)
        if ip is None or port is None:
          continue
        if ip not in _LOCAL_BIND_ADDRESSES and not ip.startswith("127."):
          continue
        records[pid]["listening_ports"].append(port)

    for rec in records.values():
      rec["listening_ports"] = sorted(set(rec["listening_ports"]))
    return [records[pid] for pid in sorted(records)]

  def _discover_linux_proc(self) -> list[dict[str, Any]]:
    if not self._proc_root.is_dir():
      return []
    records: dict[int, dict[str, Any]] = {}
    try:
      entries = list(self._proc_root.iterdir())
    except OSError:
      return []

    for entry in entries:
      if not entry.name.isdigit():
        continue
      pid = int(entry.name)
      comm_text = ""
      try:
        comm_text = (entry / "comm").read_text(encoding="utf-8").strip()
      except OSError:
        pass
      cmdline_tokens: list[str] = []
      try:
        raw_cmd = (entry / "cmdline").read_bytes()
        cmdline_tokens = [
            tok.decode("utf-8", errors="replace")
            for tok in raw_cmd.split(b"\x00")
            if tok
        ]
      except OSError:
        pass
      exe_path: str | None = None
      try:
        exe_path = os.readlink(entry / "exe")
      except OSError:
        if cmdline_tokens:
          exe_path = cmdline_tokens[0]

      names = set()
      if comm_text:
        names.add(comm_text.lower())
      if exe_path:
        names.add(os.path.basename(exe_path).lower())
      if cmdline_tokens:
        names.add(os.path.basename(cmdline_tokens[0]).lower())
      if not (names & _AEDT_PROCESS_NAMES):
        continue

      started: str | None = None
      try:
        started = _started_at(entry.stat().st_mtime)
      except OSError:
        pass

      ports: list[int] = []
      cmd_port = _extract_cmdline_grpc_port(cmdline_tokens)
      if cmd_port is not None:
        ports.append(cmd_port)
      records[pid] = {
          "pid": pid,
          "version": _version_from_executable(exe_path),
          "executable": exe_path,
          "started_at": started,
          "listening_ports": ports,
      }

    if not records:
      return []

    ss_output = self._cmd_runner(["ss", "-ltnp"])
    ports_by_pid = _parse_ss_listening_ports(ss_output)
    for pid, ports in ports_by_pid.items():
      if pid in records:
        records[pid]["listening_ports"].extend(ports)

    for rec in records.values():
      rec["listening_ports"] = sorted(set(rec["listening_ports"]))
    return [records[pid] for pid in sorted(records)]

  def _discover_windows(self) -> list[dict[str, Any]]:
    tasklist_out = self._cmd_runner(["tasklist", "/FO", "CSV", "/NH"])
    pids = _parse_windows_tasklist(tasklist_out)
    if not pids:
      return []
    netstat_out = self._cmd_runner(["netstat", "-ano", "-p", "tcp"])
    ports_by_pid = _parse_windows_netstat(netstat_out)
    results: list[dict[str, Any]] = []
    for pid in pids:
      ports = sorted(set(ports_by_pid.get(pid, [])))
      results.append({
          "pid": pid,
          "version": None,
          "executable": "ansysedt.exe",
          "started_at": None,
          "listening_ports": ports,
      })
    return results
