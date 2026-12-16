"""Generalized AEDT gRPC process launcher with auto-detected versions.

Resolves the newest (or user-requested) installed AEDT release via
`install_detect`, supports headless `-ng` (`non_graphical=True`) and opt-in
Linux compatibility environment variables (`linux_compat=True` or
`ANSYS_SIM_LINUX_COMPAT=1`), and polls TCP/UDS + PyAEDT `ping` readiness.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import os
import pathlib
import socket
import subprocess
import time
from typing import Any, TYPE_CHECKING

if not TYPE_CHECKING and "install_detect" not in globals():
  import install_detect  # pylint: disable=g-import-not-at-top
  import license_preflight  # pylint: disable=g-import-not-at-top
  import target as target_mod  # pylint: disable=g-import-not-at-top


ANSYS_LICENSE_ENV_VARS: tuple[str, ...] = (
    "ANSYSLMD_LICENSE_FILE",
    "LM_LICENSE_FILE",
)
ANSYS_DEFAULT_LICENSE_PORT: int = 1055


class AedtLaunchError(RuntimeError):
  """Raised when launching or probing a new AEDT gRPC process fails."""


class AedtLicenseUnreachableError(AedtLaunchError):
  """Raised when all configured Ansys FlexLM servers are TCP-unreachable."""

  def __init__(
      self,
      message: str,
      *,
      details: dict[str, Any] | None = None,
      remediation: str = "",
      checked_endpoints: tuple[str, ...] = (),
  ) -> None:
    super().__init__(message)
    self.code = license_preflight.ERROR_CODE_LICENSE_UNREACHABLE
    self.details = details or {}
    self.remediation = remediation
    self.checked_endpoints = checked_endpoints


_LINUX_LIBX11_CANDIDATES = (
    "/usr/lib/x86_64-linux-gnu/libX11.so.6",
    "/lib/x86_64-linux-gnu/libX11.so.6",
    "/usr/lib64/libX11.so.6",
    "/lib64/libX11.so.6",
)

_NON_TRANSIENT_PING_CODES = frozenset({
    "invalid_command",
    "invalid_request",
    "missing_dependency",
})

_NON_TRANSIENT_PING_SUBSTRINGS = (
    "cannot import name",
    "exec format error",
    "failed to launch pyaedt worker",
    "failed to start worker python",
    "importerror",
    "modulenotfounderror",
    "no module named",
    "no such file or directory",
    "not a valid win32 application",
    "permission denied",
)


def _is_non_transient_ping_error(exc: BaseException) -> bool:
  """Returns True when `exc` is a permanent worker Python / import error."""
  if isinstance(
      exc,
      (
          ImportError,
          FileNotFoundError,
          PermissionError,
          install_detect.AedtDetectError,
      ),
  ):
    return True
  cause = getattr(exc, "__cause__", None)
  if isinstance(
      cause,
      (
          ImportError,
          FileNotFoundError,
          PermissionError,
          install_detect.AedtDetectError,
      ),
  ):
    return True
  code = str(getattr(exc, "code", "")).strip().lower()
  if code in _NON_TRANSIENT_PING_CODES:
    return True
  lowered = str(exc).lower()
  return any(token in lowered for token in _NON_TRANSIENT_PING_SUBSTRINGS)


def _uds_socket_path(
    port: int, *, home_dir: pathlib.Path | None = None
) -> pathlib.Path:
  """Returns the AEDT 2025.2+/2026.1+ Linux UDS gRPC socket path for `port`."""
  base = home_dir if home_dir is not None else pathlib.Path.home()
  return base / ".conn" / f"AnsysEMUDS-{port}.sock"


def _uds_is_open(port: int, *, home_dir: pathlib.Path | None = None) -> bool:
  """Returns True when an AEDT Unix domain socket listener accepts `port`."""
  af_unix = getattr(socket, "AF_UNIX", None)
  if af_unix is None:
    return False
  sock_path = _uds_socket_path(port, home_dir=home_dir)
  try:
    if not sock_path.exists():
      return False
    with socket.socket(af_unix, socket.SOCK_STREAM) as sock:
      sock.settimeout(0.25)
      sock.connect(str(sock_path))
      return True
  except OSError:
    return False


def _choose_free_port() -> int:
  for _ in range(16):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
      sock.bind(("127.0.0.1", 0))
      candidate = int(sock.getsockname()[1])
    if not _uds_is_open(candidate):
      return candidate
  with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
    sock.bind(("127.0.0.1", 0))
    return int(sock.getsockname()[1])


def _port_is_free(port: int, *, home_dir: pathlib.Path | None = None) -> bool:
  if _uds_is_open(port, home_dir=home_dir):
    return False
  try:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
      sock.bind(("127.0.0.1", port))
    return True
  except OSError:
    return False


def _port_is_open(port: int, *, home_dir: pathlib.Path | None = None) -> bool:
  try:
    with socket.create_connection(("127.0.0.1", port), timeout=0.25):
      return True
  except OSError:
    pass
  return _uds_is_open(port, home_dir=home_dir)


def build_launch_environment(
    installation: install_detect.AedtInstallation,
    *,
    linux_compat: bool = False,
    base_env: Mapping[str, str] | None = None,
    os_name: str | None = None,
    libx11_candidates: tuple[str, ...] = _LINUX_LIBX11_CANDIDATES,
) -> tuple[dict[str, str], bool]:
  """Builds the subprocess environment for launching `ansysedt`.

  Args:
    installation: Resolved `AedtInstallation` metadata.
    linux_compat: Explicit request to enable Linux compatibility shims.
    base_env: Optional base environment override (defaults to `os.environ`).
    os_name: Optional OS name override (`'posix'` or `'nt'`) for testing.
    libx11_candidates: Candidate paths to probe for `libX11.so.6` when
      `linux_compat` is active.

  Returns:
    Tuple `(child_env, compat_applied)` indicating the constructed environment
    dictionary and whether Linux compatibility variables were enabled.
  """
  source = os.environ if base_env is None else base_env
  env = dict(source)
  env["PYTHONDONTWRITEBYTECODE"] = "1"

  if installation.version_code:
    env.setdefault(
        f"ANSYSEM_ROOT{installation.version_code}",
        str(installation.install_dir),
    )

  effective_os = os.name if os_name is None else os_name
  env_opt_in = env.get(
      install_detect.ENV_ANSYS_SIM_LINUX_COMPAT, ""
  ).strip().lower() in {"1", "true", "yes"}
  compat_enabled = effective_os != "nt" and (bool(linux_compat) or env_opt_in)
  if compat_enabled:
    env.setdefault("ANS_IGNOREOS", "1")
    env.setdefault("ANS_NODEPCHECK", "1")
    existing_preload = env.get("LD_PRELOAD", "").strip()
    if "libX11.so" not in existing_preload:
      for candidate in libx11_candidates:
        if os.path.isfile(candidate):
          env["LD_PRELOAD"] = (
              f"{candidate}:{existing_preload}"
              if existing_preload
              else candidate
          )
          break

  return env, compat_enabled


class AedtLauncher:
  """Launches an AEDT gRPC listener and verifies PyAEDT connectivity."""

  def __init__(
      self,
      *,
      worker_client: Any,
      process_factory: Callable[..., Any] = subprocess.Popen,
      choose_free_port: Callable[[], int] = _choose_free_port,
      port_is_free: Callable[[int], bool] = _port_is_free,
      port_is_open: Callable[[int], bool] = _port_is_open,
      install_resolver: Callable[
          ..., install_detect.AedtInstallation
      ] = install_detect.resolve_aedt_install,
      monotonic: Callable[[], float] = time.monotonic,
      sleep: Callable[[float], None] = time.sleep,
      env: Mapping[str, str] | None = None,
      os_name: str | None = None,
      license_probe_fn: Callable[[str, int, float], bool] | None = None,
      force_license_preflight: bool = False,
  ) -> None:
    """Initializes the launcher with injectable OS and worker hooks."""
    self._worker_client = worker_client
    self._process_factory = process_factory
    self._choose_free_port = choose_free_port
    self._port_is_free = port_is_free
    self._port_is_open = port_is_open
    self._install_resolver = install_resolver
    self._monotonic = monotonic
    self._sleep = sleep
    self._env = env
    self._os_name = os_name
    self._license_probe_fn = license_probe_fn
    self._force_license_preflight = force_license_preflight

  def launch(
      self,
      *,
      version: str = "",
      install_dir: str | pathlib.Path | None = None,
      non_graphical: bool = False,
      linux_compat: bool = False,
      port: int = 0,
      timeout: float | None = None,
  ) -> dict[str, Any]:
    """Launches a local AEDT session in gRPC server mode.

    Args:
      version: Optional AEDT version (e.g. `'2025.2'`); auto-detects the newest
        installed release when empty.
      install_dir: Optional explicit `AnsysEM` installation directory override.
      non_graphical: Whether to pass `-ng` for headless execution.
      linux_compat: Whether to opt in to `ANS_IGNOREOS`, `ANS_NODEPCHECK`, and
        `LD_PRELOAD` compatibility shims on Linux.
      port: Explicit local TCP port, or `0` to pick an unused ephemeral port.
      timeout: Readiness timeout in seconds (defaults to 120s).

    Returns:
      Dictionary with `pid`, `port`, `host`, `version`, `install_dir`,
      `non_graphical`, `linux_compat`, and `connection_mode`.

    Raises:
      AedtLaunchError: If arguments are invalid, no AEDT installation is found,
        or the launched session fails readiness before `timeout`.
    """
    if type(port) is not int or port < 0 or port > 65535:  # pylint: disable=unidiomatic-typecheck
      raise AedtLaunchError(f"Invalid gRPC port: {port!r}.")
    if not isinstance(non_graphical, bool):
      raise AedtLaunchError("non_graphical must be a boolean.")
    if not isinstance(linux_compat, bool):
      raise AedtLaunchError("linux_compat must be a boolean.")

    source_env = os.environ if self._env is None else self._env
    raw_timeout = (
        timeout
        if timeout is not None
        else source_env.get("AEDT_LAUNCH_TIMEOUT", "120")
    )
    if isinstance(raw_timeout, bool):
      raise AedtLaunchError("Launch timeout must be a positive number.")
    try:
      effective_timeout = float(raw_timeout)
    except (TypeError, ValueError) as exc:
      raise AedtLaunchError(
          "Launch timeout must be a positive number."
      ) from exc
    if effective_timeout <= 0:
      raise AedtLaunchError("Launch timeout must be positive.")

    try:
      installation = self._install_resolver(
          version=version,
          install_dir=install_dir,
          env=self._env,
          os_name=self._os_name,
      )
    except install_detect.AedtDetectError as exc:
      raise AedtLaunchError(str(exc)) from exc

    selected_port = self._choose_free_port() if port == 0 else port
    if not self._port_is_free(selected_port):
      raise AedtLaunchError(f"gRPC port {selected_port} is already in use.")

    command = [str(installation.executable)]
    if non_graphical:
      command.append("-ng")
    command.extend(["-grpcsrv", str(selected_port)])

    child_env, compat_applied = build_launch_environment(
        installation,
        linux_compat=linux_compat,
        base_env=self._env,
        os_name=self._os_name,
    )

    popen_kwargs: dict[str, Any] = {
        "cwd": str(installation.executable.parent),
        "env": child_env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    effective_os = os.name if self._os_name is None else self._os_name
    preflight = license_preflight.check_license_preflight(
        suite="ansys_aedt",
        env_vars=ANSYS_LICENSE_ENV_VARS,
        default_port=ANSYS_DEFAULT_LICENSE_PORT,
        env=child_env,
        is_windows=(effective_os == "nt"),
        force=self._force_license_preflight,
        probe_fn=self._license_probe_fn,
    )
    if not preflight.ok:
      raise AedtLicenseUnreachableError(
          preflight.error_message,
          details=preflight.to_error_details(),
          remediation=preflight.remediation,
          checked_endpoints=preflight.checked_endpoints,
      )

    if effective_os != "nt":
      popen_kwargs["start_new_session"] = True
    elif hasattr(subprocess, "CREATE_NO_WINDOW") and non_graphical:
      popen_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

    process = self._process_factory(command, **popen_kwargs)

    deadline = self._monotonic() + effective_timeout
    session_target = target_mod.SessionTarget("port", selected_port)
    last_ping_error = ""
    while self._monotonic() < deadline:
      returncode = process.poll()
      if returncode is not None:
        raise AedtLaunchError(
            f"AEDT exited with code {returncode} before gRPC port"
            f" {selected_port} became ready."
        )
      if self._port_is_open(selected_port):
        try:
          ping_timeout = min(10.0, max(0.5, deadline - self._monotonic()))
          info = self._worker_client.execute(
              session_target,
              "ping",
              {"version": installation.version},
              timeout=ping_timeout,
          )
          if isinstance(info, dict):
            reported_ver = str(info.get("aedt_version") or installation.version)
            reported_pid = info.get("pid")
            aedt_pid = (
                reported_pid
                if type(reported_pid) is int and reported_pid > 0  # pylint: disable=unidiomatic-typecheck
                else int(process.pid)
            )
            return {
                "pid": aedt_pid,
                "port": selected_port,
                "host": "127.0.0.1",
                "version": reported_ver,
                "install_dir": str(installation.install_dir),
                "executable": str(installation.executable),
                "non_graphical": non_graphical,
                "linux_compat": compat_applied,
                "connection_mode": "grpc",
            }
        except Exception as exc:  # pylint: disable=broad-exception-caught
          if _is_non_transient_ping_error(exc):
            try:
              self._worker_client.release(session_target, timeout=2.0)
            except Exception:  # pylint: disable=broad-exception-caught
              pass
            raise AedtLaunchError(
                "AEDT readiness probe failed with non-transient worker"
                f" configuration error on port {selected_port}: {exc}"
            ) from exc
          last_ping_error = str(exc)
      self._sleep(0.25)

    try:
      self._worker_client.release(session_target, timeout=2.0)
    except Exception:  # pylint: disable=broad-exception-caught
      pass
    suffix = (
        f" (last probe error: {last_ping_error})" if last_ping_error else ""
    )
    raise AedtLaunchError(
        f"Timed out after {effective_timeout:g}s waiting for AEDT gRPC port"
        f" {selected_port}; AEDT PID {process.pid} was left running for"
        f" inspection{suffix}."
    )
