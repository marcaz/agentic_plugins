"""Fast parallel TCP FlexLM license preflight with positive TTL cache.

Provides a pure-stdlib `<1.5s` TCP reachability gate before slow `lmutil
lmstat` calls (20-35s) or cold batch solver launches. All five
`em_tool_control` skills ship byte-identical copies of this module so each MCP
server stays self-contained; `em_tool_router:license_preflight_test` enforces
byte-for-byte parity.

Key invariants:
- Pure Python standard library only; zero hardcoded hostnames, IPs, or
  organization-specific license endpoints.
- Parallel TCP probing with early return on the first reachable server and a
  hard wall-clock deadline cap (`<= 1.5s`) that bounds hung DNS lookups.
- Thread-safe positive TTL cache (`60s` default) to avoid redundant probes on
  warm calls; unreachable results are not negatively cached so reconnecting VPN
  recovers immediately.
- Strict fail-open when no remote `port@host` endpoint is configured, when a
  nodelocked `.lic` file is used, or when explicitly skipped.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import dataclasses
import os
import pathlib
import re
import socket
import threading
import time
from typing import Any

DEFAULT_TIMEOUT_S: float = 1.5
DEFAULT_POSITIVE_CACHE_TTL_S: float = 60.0
DEFAULT_FLEXLM_PORT: int = 27000
ERROR_CODE_LICENSE_UNREACHABLE: str = "license_unreachable"

SKIP_ENV_VARS: tuple[str, ...] = (
    "EM_TOOL_SKIP_LICENSE_PREFLIGHT",
    "GEMCAD_SKIP_LICENSE_PREFLIGHT",
)
FORCE_ENV_VARS: tuple[str, ...] = ("EM_TOOL_FORCE_LICENSE_PREFLIGHT",)

_TRUTHY_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_MAX_PROBE_THREADS: int = 16
_FLEXLM_SERVER_LINE_RE = re.compile(
    r"^\s*SERVER\s+(\S+)\s+\S+(?:\s+(\d+))?", re.IGNORECASE
)
_PORT_AT_HOST_RE = re.compile(r"^(\d*)@([^\s@/\\]+)$")
_HOST_PORT_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]{1,253}):(\d{1,5})$")

_CACHE_LOCK = threading.Lock()
_POSITIVE_CACHE: dict[tuple[str, int], float] = {}


def redact_endpoint(endpoint: str) -> str:
  """Redacts the host/IP portion of a `host:port` string, preserving port."""
  cleaned = endpoint.strip()
  if not cleaned:
    return "<redacted-host>"
  if ":" in cleaned:
    _, port_part = cleaned.rsplit(":", 1)
    if port_part.isdigit():
      return f"<redacted-host>:{port_part}"
  return "<redacted-host>"


def redact_endpoints(endpoints: Sequence[str]) -> tuple[str, ...]:
  """Redacts all `host:port` entries in `endpoints`."""
  return tuple(redact_endpoint(ep) for ep in endpoints if ep and ep.strip())


def should_skip_preflight(
    *,
    env: Mapping[str, str] | None = None,
    force: bool = False,
    has_custom_probe: bool = False,
) -> str:
  """Returns a non-empty skip reason when TCP preflight should fail open."""
  source_env = os.environ if env is None else env
  if _is_truthy_env(source_env, SKIP_ENV_VARS):
    return "skip_env"
  if (
      source_env.get("TEST_TMPDIR")
      and not force
      and not has_custom_probe
      and not _is_truthy_env(source_env, FORCE_ENV_VARS)
  ):
    return "test_tmpdir"
  return ""


@dataclasses.dataclass(frozen=True)
class ParsedLicenseSpec:
  """Parsed license server endpoints and nodelocked status.

  Attributes:
    endpoints: Ordered, deduplicated `(host, port)` remote TCP server tuples.
    is_nodelocked: True when a readable local `.lic`/`.dat` file declares
      license directives with zero `SERVER` host lines.
    raw_tokens: Individual non-empty specification tokens inspected.
  """

  endpoints: tuple[tuple[str, int], ...]
  is_nodelocked: bool
  raw_tokens: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True)
class TcpProbeOutcome:
  """Outcome of a bounded parallel TCP reachability probe.

  Attributes:
    reachable: True if at least one endpoint accepted a TCP connection (or was
      served from the positive TTL cache).
    reachable_endpoint: First reachable `(host, port)` tuple, or `None` when no
      endpoint was reachable.
    checked_endpoints: Formatted `host:port` strings for all probed endpoints.
    elapsed_s: Wall-clock duration of the probe in seconds.
    cache_hit: True when satisfied from the positive TTL cache without opening a
      socket.
  """

  reachable: bool
  reachable_endpoint: tuple[str, int] | None
  checked_endpoints: tuple[str, ...]
  elapsed_s: float
  cache_hit: bool = False


@dataclasses.dataclass(frozen=True)
class LicensePreflightResult:
  """Result of running the fast FlexLM TCP preflight gate.

  Attributes:
    ok: True when preflight passed or failed open safely; False only when all
      configured remote endpoints were unreachable within `timeout_s`.
    suite: Canonical suite identifier (e.g. `'sigrity'`, `'ads'`, `'cst'`,
      `'ansys_aedt'`).
    error_code: `'license_unreachable'` when `ok` is False, else `''`.
    checked_endpoints: Formatted `host:port` strings that were checked.
    reachable_endpoint: First reachable `host:port` string when `ok` is True and
      a probe succeeded, or `None`.
    elapsed_s: Wall-clock duration of the preflight check in seconds.
    cache_hit: True when satisfied from the positive TTL cache.
    skipped_reason: Non-empty reason when preflight failed open without probing
      (`'skip_env'`, `'test_tmpdir'`, `'nodelocked_license'`, `'unconfigured'`,
      `'fake_host'`, or `'remote_unchecked'`).
    error_message: Human-readable error message when `ok` is False, else `''`.
    remediation: Actionable remediation text when `ok` is False, else `''`.
  """

  ok: bool
  suite: str
  error_code: str = ""
  checked_endpoints: tuple[str, ...] = ()
  reachable_endpoint: str | None = None
  elapsed_s: float = 0.0
  cache_hit: bool = False
  skipped_reason: str = ""
  error_message: str = ""
  remediation: str = ""

  def to_error_details(self) -> dict[str, Any]:
    """Returns structured error metadata for `license_unreachable` responses."""
    return {
        "error_code": self.error_code or ERROR_CODE_LICENSE_UNREACHABLE,
        "suite": self.suite,
        "license_endpoints_checked": list(
            redact_endpoints(self.checked_endpoints)
        ),
        "elapsed_s": round(self.elapsed_s, 3),
        "remediation": self.remediation,
    }

  def to_error_payload(self) -> dict[str, Any]:
    """Returns a full structured `ok: False` error envelope."""
    code = self.error_code or ERROR_CODE_LICENSE_UNREACHABLE
    checked = list(redact_endpoints(self.checked_endpoints))
    return {
        "ok": False,
        "error_code": code,
        "suite": self.suite,
        "license_endpoints_checked": checked,
        "elapsed_s": round(self.elapsed_s, 3),
        "message": self.error_message,
        "remediation": self.remediation,
        "error": {
            "code": code,
            "message": self.error_message,
            "license_endpoints_checked": checked,
            "remediation": self.remediation,
        },
    }


def _is_truthy_env(env: Mapping[str, str], names: Sequence[str]) -> bool:
  """Returns True if any variable in `names` is set to a truthy string."""
  for name in names:
    if env.get(name, "").strip().lower() in _TRUTHY_VALUES:
      return True
  return False


def clear_cache() -> None:
  """Clears the module-level positive TCP reachability cache."""
  with _CACHE_LOCK:
    _POSITIVE_CACHE.clear()


def record_cache_hit(
    host: str,
    port: int,
    *,
    ttl_s: float = DEFAULT_POSITIVE_CACHE_TTL_S,
    now_fn: Callable[[], float] | None = None,
) -> None:
  """Records a positive reachability cache entry for `(host, port)`."""
  if ttl_s <= 0 or not host.strip():
    return
  clock = time.monotonic if now_fn is None else now_fn
  key = (host.strip().lower(), int(port))
  with _CACHE_LOCK:
    _POSITIVE_CACHE[key] = clock() + float(ttl_s)


def _lookup_cached_reachable(
    endpoints: Sequence[tuple[str, int]],
    *,
    now: float,
) -> tuple[str, int] | None:
  """Returns the first endpoint with an unexpired positive cache entry."""
  with _CACHE_LOCK:
    for host, port in endpoints:
      expiry = _POSITIVE_CACHE.get((host.lower(), int(port)))
      if expiry is not None and now < expiry:
        return (host, int(port))
  return None


def _valid_port(port: int) -> bool:
  return 1 <= port <= 65535


def parse_license_file_servers(
    path: pathlib.Path,
    *,
    default_port: int = DEFAULT_FLEXLM_PORT,
) -> tuple[tuple[tuple[str, int], ...], bool]:
  """Parses FlexLM `SERVER` directives from a `.lic` or `.dat` file.

  Args:
    path: Path to an existing local FlexLM license file.
    default_port: Fallback port when a `SERVER` line omits the port column.

  Returns:
    Tuple `(endpoints, is_nodelocked)`. `is_nodelocked` is True when the file
    is readable and non-empty (has license directives) but declares no `SERVER`
    hosts.
  """
  try:
    text = path.read_text(encoding="utf-8", errors="replace")
  except OSError:
    return (), False

  endpoints: list[tuple[str, int]] = []
  seen: set[tuple[str, int]] = set()
  has_directive = False

  for raw_line in text.splitlines():
    line = raw_line.strip()
    if not line or line.startswith("#"):
      continue
    has_directive = True
    match = _FLEXLM_SERVER_LINE_RE.match(line)
    if match:
      host = match.group(1).strip()
      if host.lower() == "this_host":
        host = "127.0.0.1"
      port = int(match.group(2)) if match.group(2) else default_port
      key = (host.lower(), port)
      if host and _valid_port(port) and key not in seen:
        seen.add(key)
        endpoints.append((host, port))
      continue
    hp_match = _HOST_PORT_RE.match(line)
    if hp_match:
      host = hp_match.group(1).strip()
      port = int(hp_match.group(2))
      key = (host.lower(), port)
      if host and _valid_port(port) and key not in seen:
        seen.add(key)
        endpoints.append((host, port))

  if endpoints:
    return tuple(endpoints), False
  return (), has_directive


def _split_raw_license_tokens(raw_value: str, *, is_windows: bool) -> list[str]:
  """Splits a raw license env value into tokens while preserving drive/port."""
  if not raw_value or not raw_value.strip():
    return []
  sep_re = r"[;,]" if is_windows else r"[;,]|:(?!\d{1,5}[\"']?\s*(?:$|[,;:]))"
  tokens: list[str] = []
  for part in re.split(sep_re, raw_value):
    cleaned = part.strip().strip('"').strip("'")
    if cleaned:
      tokens.append(cleaned)
  return tokens


def parse_license_spec(
    raw_value: str,
    *,
    default_port: int = DEFAULT_FLEXLM_PORT,
    is_windows: bool | None = None,
) -> ParsedLicenseSpec:
  r"""Parses FlexLM `port@host`, `@host`, and `.lic` tokens into TCP endpoints.

  Args:
    raw_value: Raw value from a `*_LICENSE_FILE` environment variable or config.
    default_port: Default TCP port when a spec omits the port number.
    is_windows: Whether to apply Windows separator rules (`;`/`,` only so drive
      letters like `C:\...` stay intact). Defaults to `os.name == 'nt'`.

  Returns:
    `ParsedLicenseSpec` containing deduplicated `(host, port)` endpoints and
    whether a nodelocked `.lic` file was detected.
  """
  win_mode = (os.name == "nt") if is_windows is None else bool(is_windows)
  tokens = _split_raw_license_tokens(raw_value, is_windows=win_mode)
  endpoints: list[tuple[str, int]] = []
  seen: set[tuple[str, int]] = set()
  saw_nodelocked = False

  def _add_endpoint(host: str, port: int) -> None:
    clean_host = host.strip()
    if not clean_host or not _valid_port(port):
      return
    key = (clean_host.lower(), int(port))
    if key not in seen:
      seen.add(key)
      endpoints.append((clean_host, int(port)))

  for token in tokens:
    at_match = _PORT_AT_HOST_RE.match(token)
    if at_match:
      port_str = at_match.group(1).strip()
      host_str = at_match.group(2).strip()
      if not port_str:
        _add_endpoint(host_str, default_port)
      elif port_str.isdigit():
        _add_endpoint(host_str, int(port_str))
      continue

    hp_match = _HOST_PORT_RE.match(token)
    if hp_match:
      _add_endpoint(hp_match.group(1), int(hp_match.group(2)))
      continue

    cand_path = pathlib.Path(os.path.expanduser(token))
    if cand_path.is_file():
      file_eps, nodelocked = parse_license_file_servers(
          cand_path, default_port=default_port
      )
      for host, port in file_eps:
        _add_endpoint(host, port)
      if nodelocked:
        saw_nodelocked = True

  return ParsedLicenseSpec(
      endpoints=tuple(endpoints),
      is_nodelocked=saw_nodelocked,
      raw_tokens=tuple(tokens),
  )


def discover_endpoints_from_env(
    env_vars: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    raw_spec: str = "",
    extra_specs: Sequence[str] = (),
    default_port: int = DEFAULT_FLEXLM_PORT,
    is_windows: bool | None = None,
) -> ParsedLicenseSpec:
  """Discovers FlexLM TCP endpoints from `raw_spec` or `env_vars` and extras.

  When `raw_spec` is non-empty, only `raw_spec` is parsed so that secondary
  environment variables cannot mask an unreachable primary license server.

  Args:
    env_vars: Ordered environment variable names to inspect when `raw_spec` is
      empty.
    env: Optional environment mapping (defaults to `os.environ`).
    raw_spec: Optional explicit license spec string; overrides `env_vars` and
      `extra_specs` when non-empty.
    extra_specs: Optional fallback license spec strings (e.g. registry values).
    default_port: Default TCP port when a spec omits a port.
    is_windows: Optional Windows separator override.

  Returns:
    Aggregated `ParsedLicenseSpec` across the active specs.
  """
  source_env = os.environ if env is None else env
  specs_to_parse: list[str] = []
  if raw_spec and raw_spec.strip():
    specs_to_parse.append(raw_spec.strip())
  else:
    for var_name in env_vars:
      val = source_env.get(var_name, "").strip()
      if val:
        specs_to_parse.append(val)
        break
    if not specs_to_parse:
      for extra in extra_specs:
        if extra and extra.strip():
          specs_to_parse.append(extra.strip())

  endpoints: list[tuple[str, int]] = []
  seen: set[tuple[str, int]] = set()
  raw_tokens: list[str] = []
  saw_nodelocked = False

  for spec_str in specs_to_parse:
    parsed = parse_license_spec(
        spec_str, default_port=default_port, is_windows=is_windows
    )
    raw_tokens.extend(parsed.raw_tokens)
    if parsed.is_nodelocked:
      saw_nodelocked = True
    for host, port in parsed.endpoints:
      key = (host.lower(), port)
      if key not in seen:
        seen.add(key)
        endpoints.append((host, port))

  return ParsedLicenseSpec(
      endpoints=tuple(endpoints),
      is_nodelocked=saw_nodelocked,
      raw_tokens=tuple(raw_tokens),
  )


def _default_tcp_probe(host: str, port: int, timeout_s: float) -> bool:
  """Returns True when a TCP connection to `(host, port)` succeeds."""
  try:
    with socket.create_connection((host, int(port)), timeout=timeout_s):
      return True
  except OSError:
    return False


def probe_tcp_endpoints(
    endpoints: Sequence[tuple[str, int]],
    *,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    positive_cache_ttl_s: float = DEFAULT_POSITIVE_CACHE_TTL_S,
    force_refresh: bool = False,
    probe_fn: Callable[[str, int, float], bool] | None = None,
    now_fn: Callable[[], float] | None = None,
) -> TcpProbeOutcome:
  """Probes `(host, port)` endpoints in parallel with `<1.5s` wall-clock cap.

  Returns immediately as soon as any single endpoint connects, or when all
  endpoints fail, or when the wall-clock `timeout_s` deadline expires (whichever
  comes first). Uses daemon threads so hung OS DNS lookups cannot block the
  caller beyond `timeout_s`.

  Args:
    endpoints: Sequence of `(host, port)` tuples to test.
    timeout_s: Maximum total wall-clock budget in seconds (default `1.5`).
    positive_cache_ttl_s: Positive TTL cache duration in seconds (default `60`).
    force_refresh: When True, bypasses the positive TTL cache.
    probe_fn: Optional custom `(host, port, timeout_s) -> bool` probe callable.
    now_fn: Optional monotonic clock callable for deterministic tests.

  Returns:
    `TcpProbeOutcome` describing reachability, checked endpoints, and timing.
  """
  deduped: list[tuple[str, int]] = []
  seen: set[tuple[str, int]] = set()
  for host, port in endpoints:
    clean = host.strip()
    if not clean or not _valid_port(int(port)):
      continue
    key = (clean.lower(), int(port))
    if key not in seen:
      seen.add(key)
      deduped.append((clean, int(port)))

  checked = tuple(f"{h}:{p}" for h, p in deduped)
  if not deduped:
    return TcpProbeOutcome(
        reachable=True,
        reachable_endpoint=None,
        checked_endpoints=(),
        elapsed_s=0.0,
        cache_hit=False,
    )

  clock = time.monotonic if now_fn is None else now_fn
  t0 = clock()
  if not force_refresh and positive_cache_ttl_s > 0:
    cached = _lookup_cached_reachable(deduped, now=t0)
    if cached is not None:
      return TcpProbeOutcome(
          reachable=True,
          reachable_endpoint=cached,
          checked_endpoints=checked,
          elapsed_s=max(0.0, clock() - t0),
          cache_hit=True,
      )

  effective_timeout = max(0.05, float(timeout_s))
  runner = _default_tcp_probe if probe_fn is None else probe_fn
  worker_count = min(len(deduped), _MAX_PROBE_THREADS)
  wall_deadline = time.monotonic() + effective_timeout

  lock = threading.Lock()
  done_event = threading.Event()
  reachable_hits: list[tuple[str, int]] = []
  attempted: list[tuple[str, int]] = []
  next_idx = [0]
  active_workers = [worker_count]

  def _worker() -> None:
    try:
      while True:
        with lock:
          if done_event.is_set() or next_idx[0] >= len(deduped):
            return
          rem_s = wall_deadline - time.monotonic()
          if rem_s <= 0.0:
            return
          target_host, target_port = deduped[next_idx[0]]
          next_idx[0] += 1
          attempted.append((target_host, target_port))
        is_up = False
        try:
          is_up = bool(runner(target_host, target_port, max(0.05, rem_s)))
        except Exception:  # pylint: disable=broad-exception-caught
          is_up = False
        if is_up:
          with lock:
            if not reachable_hits:
              reachable_hits.append((target_host, target_port))
            done_event.set()
          return
    finally:
      with lock:
        active_workers[0] -= 1
        if active_workers[0] <= 0:
          done_event.set()

  for _ in range(worker_count):
    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()

  done_event.wait(timeout=effective_timeout)
  elapsed = max(0.0, clock() - t0)

  with lock:
    winner = reachable_hits[0] if reachable_hits else None
    checked_actual = tuple(f"{h}:{p}" for h, p in attempted) or checked

  if winner is not None:
    if positive_cache_ttl_s > 0:
      record_cache_hit(
          winner[0],
          winner[1],
          ttl_s=positive_cache_ttl_s,
          now_fn=clock,
      )
    return TcpProbeOutcome(
        reachable=True,
        reachable_endpoint=winner,
        checked_endpoints=checked_actual,
        elapsed_s=elapsed,
        cache_hit=False,
    )

  return TcpProbeOutcome(
      reachable=False,
      reachable_endpoint=None,
      checked_endpoints=checked_actual,
      elapsed_s=elapsed,
      cache_hit=False,
  )


def build_remediation(suite: str, env_vars: Sequence[str]) -> str:
  """Builds a concise, vendor-neutral remediation string for `suite`."""
  vars_hint = ", ".join(env_vars) if env_vars else "LM_LICENSE_FILE"
  return (
      f"Verify network or VPN connectivity to the configured {suite} FlexLM"
      " license server(s) and confirm the license daemon is listening on the"
      f" configured TCP port(s), or update {vars_hint}."
  )


def check_license_preflight(
    *,
    suite: str,
    env_vars: Sequence[str] = (),
    raw_spec: str = "",
    extra_specs: Sequence[str] = (),
    default_port: int = DEFAULT_FLEXLM_PORT,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    positive_cache_ttl_s: float = DEFAULT_POSITIVE_CACHE_TTL_S,
    env: Mapping[str, str] | None = None,
    is_windows: bool | None = None,
    force: bool = False,
    force_refresh: bool = False,
    probe_fn: Callable[[str, int, float], bool] | None = None,
    now_fn: Callable[[], float] | None = None,
) -> LicensePreflightResult:
  """Runs the fail-fast `<1.5s` FlexLM TCP preflight gate for `suite`.

  Strictly fails open (`ok=True`) when:
  - `EM_TOOL_SKIP_LICENSE_PREFLIGHT` or `GEMCAD_SKIP_LICENSE_PREFLIGHT` is set,
  - `TEST_TMPDIR` is set without `force=True`, `probe_fn`, or
    `EM_TOOL_FORCE_LICENSE_PREFLIGHT=1` (preserves hermetic unit tests),
  - a nodelocked `.lic` file is configured, or
  - no remote `port@host` server endpoints are configured.

  Args:
    suite: Canonical suite name (e.g. `'sigrity'`, `'ads'`, `'cst'`,
      `'ansys_aedt'`).
    env_vars: Ordered license environment variable names to inspect.
    raw_spec: Optional explicit license spec string.
    extra_specs: Optional fallback license spec strings (e.g. registry values).
    default_port: Default TCP port when a spec omits the port number.
    timeout_s: Total wall-clock TCP probe budget in seconds (default `1.5`).
    positive_cache_ttl_s: Positive TTL cache duration in seconds (default `60`).
    env: Optional environment mapping (defaults to `os.environ`).
    is_windows: Optional Windows path/separator override.
    force: When True, runs even if `TEST_TMPDIR` is set.
    force_refresh: When True, bypasses the positive TTL cache.
    probe_fn: Optional custom TCP probe hook for deterministic testing.
    now_fn: Optional monotonic clock hook for deterministic testing.

  Returns:
    `LicensePreflightResult` with `ok=False` and
    `error_code='license_unreachable'` only when all discovered remote TCP
    endpoints fail within `timeout_s`.
  """
  source_env = os.environ if env is None else env
  skip_reason = should_skip_preflight(
      env=source_env, force=force, has_custom_probe=(probe_fn is not None)
  )
  if skip_reason:
    return LicensePreflightResult(
        ok=True, suite=suite, skipped_reason=skip_reason
    )

  parsed = discover_endpoints_from_env(
      env_vars,
      env=source_env,
      raw_spec=raw_spec,
      extra_specs=extra_specs,
      default_port=default_port,
      is_windows=is_windows,
  )
  if parsed.is_nodelocked:
    return LicensePreflightResult(
        ok=True,
        suite=suite,
        skipped_reason="nodelocked_license",
    )
  if not parsed.endpoints:
    return LicensePreflightResult(
        ok=True,
        suite=suite,
        skipped_reason="unconfigured",
    )

  outcome = probe_tcp_endpoints(
      parsed.endpoints,
      timeout_s=timeout_s,
      positive_cache_ttl_s=positive_cache_ttl_s,
      force_refresh=force_refresh,
      probe_fn=probe_fn,
      now_fn=now_fn,
  )
  redacted_checked = redact_endpoints(outcome.checked_endpoints)
  if outcome.reachable:
    hit_str = None
    if outcome.reachable_endpoint is not None:
      hit_str = redact_endpoint(
          f"{outcome.reachable_endpoint[0]}:{outcome.reachable_endpoint[1]}"
      )
    return LicensePreflightResult(
        ok=True,
        suite=suite,
        checked_endpoints=redacted_checked,
        reachable_endpoint=hit_str,
        elapsed_s=outcome.elapsed_s,
        cache_hit=outcome.cache_hit,
    )

  checked_str = ", ".join(redacted_checked)
  remediation = build_remediation(suite, env_vars)
  error_msg = (
      f"FlexLM license server(s) for {suite} ({checked_str}) were unreachable"
      f" via TCP within {timeout_s:.1f}s; aborting before slow lmstat or"
      " solver launch."
  )
  return LicensePreflightResult(
      ok=False,
      suite=suite,
      error_code=ERROR_CODE_LICENSE_UNREACHABLE,
      checked_endpoints=redacted_checked,
      reachable_endpoint=None,
      elapsed_s=outcome.elapsed_s,
      cache_hit=False,
      error_message=error_msg,
      remediation=remediation,
  )
