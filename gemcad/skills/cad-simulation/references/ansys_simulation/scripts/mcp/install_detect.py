"""AEDT installation, bundled CPython, and Python environment discovery.

Auto-detects installed Ansys Electronics Desktop (AEDT) releases across Linux,
macOS, and Windows from `AEDT_INSTALL_DIR`, `ANSYSEM_ROOT<ver>` (and client /
student / `AWP_ROOT<ver>` variants), and standard installation roots including
both `<root>/v<ver>/AnsysEM` and `<root>/v<ver>/v<ver>/AnsysEM` directory
layouts. Also resolves the decoupled worker Python interpreter and builds the
read-only environment report used by `describe_environment` and
`setup_ansys_mcp.py --check`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import dataclasses
import importlib
import importlib.util
import os
import pathlib
import platform
import re
import shutil
import subprocess
import sys
from typing import Any

ENV_AEDT_INSTALL_DIR = "AEDT_INSTALL_DIR"
ENV_ANSYS_SIM_PYTHON = "ANSYS_SIM_PYTHON"
ENV_ANSYS_SIM_VENV = "ANSYS_SIM_VENV"
ENV_ANSYS_SIM_LINUX_COMPAT = "ANSYS_SIM_LINUX_COMPAT"
ENV_LICENSE_FILE = "ANSYSLMD_LICENSE_FILE"
DEFAULT_VENV_REL = ".ansys-simulation-mcp/venv"

_ENV_ROOT_RE = re.compile(
    r"^(?P<prefix>ANSYSEM_ROOT|ANSYSEM_PY_CLIENT_ROOT|ANSYSEMSV_ROOT|AWP_ROOT)"
    r"(?P<code>\d{3})$"
)
_VDIR_RE = re.compile(r"^v(?P<code>\d{3})$", re.IGNORECASE)
_PATH_VCODE_RE = re.compile(r"[\\/]v(?P<code>\d{3})[\\/]", re.IGNORECASE)
_DOT_VER_RE = re.compile(r"^(?:20)?(?P<yy>\d{2})\.(?P<rel>\d)$")
_R_VER_RE = re.compile(
    r"^(?:20)?(?P<yy>\d{2})\s*[rR](?P<rel>\d)$", re.IGNORECASE
)
_CODE_VER_RE = re.compile(r"^v?(?P<yy>\d{2})(?P<rel>\d)$", re.IGNORECASE)
_CPYTHON_VER_RE = re.compile(r"^(?P<maj>\d+)[._](?P<min>\d+)$")


class AedtDetectError(RuntimeError):
  """Raised when an AEDT installation or executable cannot be resolved."""


@dataclasses.dataclass(frozen=True)
class AedtInstallation:
  """Represents one detected AEDT installation on disk."""

  version: str
  version_code: str
  install_dir: pathlib.Path
  executable: pathlib.Path
  source: str
  bundled_python: pathlib.Path | None = None
  is_student: bool = False
  is_client_only: bool = False

  @property
  def sort_key(self) -> tuple[int, int, int, int]:
    """Returns a tuple sorting full newest releases ahead of student/client."""
    tier = 2
    if self.is_client_only:
      tier = 1
    elif self.is_student:
      tier = 0
    year, release = version_sort_tuple(self.version)
    source_rank = 1 if self.source.startswith("env:") else 0
    return (tier, year, release, source_rank)

  def to_dict(self) -> dict[str, Any]:
    """Serializes installation metadata to a JSON-compatible dict."""
    return {
        "version": self.version,
        "version_code": self.version_code,
        "install_dir": str(self.install_dir),
        "executable": str(self.executable),
        "source": self.source,
        "bundled_python": (
            str(self.bundled_python) if self.bundled_python else None
        ),
        "is_student": self.is_student,
        "is_client_only": self.is_client_only,
    }


def code_to_version(code: str) -> str:
  """Converts a 3-digit AEDT code (e.g. '252') to dotted form ('2025.2')."""
  cleaned = code.strip().lstrip("vV")
  if len(cleaned) != 3 or not cleaned.isdigit():
    raise ValueError(f"Invalid 3-digit AEDT version code: {code!r}")
  return f"20{cleaned[:2]}.{int(cleaned[2])}"


def normalize_version_string(raw: str) -> tuple[str, str]:
  """Normalizes user version strings ('2025.2', 'v252', '2025 R2') to (ver, code)."""
  text = raw.strip()
  for pattern in (_DOT_VER_RE, _R_VER_RE, _CODE_VER_RE):
    match = pattern.match(text)
    if match:
      yy = match.group("yy")
      rel = match.group("rel")
      code = f"{yy}{rel}"
      return f"20{yy}.{int(rel)}", code
  raise AedtDetectError(
      f"Invalid AEDT version specifier: {raw!r}. Use 'YYYY.R' or 'vYYR'."
  )


def version_sort_tuple(version: str) -> tuple[int, int]:
  """Returns `(year, release)` for sorting normalized AEDT version strings."""
  try:
    normalized, _ = normalize_version_string(version)
    year_s, rel_s = normalized.split(".", 1)
    return int(year_s), int(rel_s)
  except (AedtDetectError, ValueError):
    return (0, 0)


def infer_version_from_path(path: str | pathlib.Path) -> tuple[str, str]:
  """Infers `(version, code)` from `/v<XYZ>/` segments in `path`, or ('','')."""
  text = os.fspath(path)
  matches = list(_PATH_VCODE_RE.finditer(text))
  if not matches:
    tail = pathlib.Path(text).name
    v_match = _VDIR_RE.match(tail)
    if not v_match:
      return "", ""
    code = v_match.group("code")
    return code_to_version(code), code
  code = matches[-1].group("code")
  return code_to_version(code), code


def _executable_names(os_name: str | None = None) -> tuple[str, ...]:
  effective_os = os.name if os_name is None else os_name
  if effective_os == "nt":
    return ("ansysedt.exe", "ansysedt")
  return ("ansysedt", "ansysedt.exe")


def _find_executable_in_dir(
    candidate: pathlib.Path,
    *,
    os_name: str | None = None,
) -> tuple[pathlib.Path, pathlib.Path] | None:
  """Returns `(install_dir, executable)` if `ansysedt` exists under `candidate`."""
  names = _executable_names(os_name)
  if candidate.is_file() and candidate.name.lower() in {
      n.lower() for n in names
  }:
    return candidate.parent, candidate

  if not candidate.is_dir():
    return None

  subdirs = (
      candidate,
      candidate / "Linux64",
      candidate / "Win64",
      candidate / "AnsysEM",
      candidate / "AnsysEM" / "Linux64",
      candidate / "AnsysEM" / "Win64",
  )
  for folder in subdirs:
    for exe_name in names:
      exe_path = folder / exe_name
      if exe_path.is_file():
        install_root = (
            folder.parent if folder.name in {"Linux64", "Win64"} else folder
        )
        return install_root, exe_path
  return None


def find_bundled_python(
    install_dir: str | pathlib.Path,
    *,
    os_name: str | None = None,
) -> pathlib.Path | None:
  """Locates the CPython interpreter bundled inside an AEDT installation.

  Args:
    install_dir: Path to `AnsysEM` (or parent `v<XYZ>` directory).
    os_name: Optional OS name override (`'posix'` or `'nt'`) for testing.

  Returns:
    Path to the bundled Python executable, or None if not found.
  """
  base = pathlib.Path(install_dir)
  effective_os = os.name if os_name is None else os_name
  roots_to_check = [base, base.parent]
  candidates: list[tuple[tuple[int, int], pathlib.Path]] = []

  for root in roots_to_check:
    cpython_root = root / "commonfiles" / "CPython"
    if not cpython_root.is_dir():
      continue
    try:
      ver_dirs = list(cpython_root.iterdir())
    except OSError:
      continue
    for ver_dir in ver_dirs:
      if not ver_dir.is_dir():
        continue
      ver_match = _CPYTHON_VER_RE.match(ver_dir.name)
      ver_tuple = (
          (int(ver_match.group("maj")), int(ver_match.group("min")))
          if ver_match
          else (0, 0)
      )
      if effective_os == "nt":
        rel_bins = (
            pathlib.Path("winx64") / "Release" / "python" / "python.exe",
            pathlib.Path("linx64") / "Release" / "python" / "bin" / "python3",
        )
      else:
        rel_bins = (
            pathlib.Path("linx64") / "Release" / "python" / "bin" / "python3",
            pathlib.Path("linx64") / "Release" / "python" / "bin" / "python",
            pathlib.Path("winx64") / "Release" / "python" / "python.exe",
        )
      for rel_bin in rel_bins:
        py_bin = ver_dir / rel_bin
        if py_bin.is_file():
          candidates.append((ver_tuple, py_bin))
          break

  if not candidates:
    return None
  candidates.sort(key=lambda item: item[0], reverse=True)
  return candidates[0][1]


def default_search_roots(
    *,
    env: Mapping[str, str] | None = None,
    os_name: str | None = None,
    home_dir: pathlib.Path | None = None,
) -> list[pathlib.Path]:
  """Returns standard OS-specific root directories to scan for AEDT installs."""
  source_env = os.environ if env is None else env
  effective_os = os.name if os_name is None else os_name
  home = home_dir if home_dir is not None else pathlib.Path.home()

  roots: list[pathlib.Path] = []
  if effective_os == "nt":
    prog_files = source_env.get("PROGRAMFILES", r"C:\Program Files")
    roots.extend([
        pathlib.Path(prog_files) / "AnsysEM",
        pathlib.Path(prog_files) / "ANSYS Inc",
        pathlib.Path(r"C:\Program Files\AnsysEM"),
        pathlib.Path(r"C:\Program Files\ANSYS Inc"),
        pathlib.Path(r"D:\Program Files\AnsysEM"),
        pathlib.Path(r"D:\ANSYS Inc"),
        home / "AnsysEM",
        home / "ansys_inc",
    ])
  else:
    roots.extend([
        pathlib.Path("/opt/AnsysEM"),
        pathlib.Path("/opt/ansys_inc"),
        pathlib.Path("/usr/ansys_inc"),
        home / "ansys_inc",
        home / "AnsysEM",
    ])

  deduped: list[pathlib.Path] = []
  seen: set[str] = set()
  for item in roots:
    key = os.fspath(item)
    if key not in seen:
      seen.add(key)
      deduped.append(item)
  return deduped


def _scan_root_directory(
    root: pathlib.Path,
    *,
    os_name: str | None = None,
) -> list[tuple[str, str, pathlib.Path, pathlib.Path]]:
  """Scans `<root>/v<XYZ>/AnsysEM` and `<root>/v<XYZ>/v<XYZ>/AnsysEM` trees."""
  found: list[tuple[str, str, pathlib.Path, pathlib.Path]] = []
  if not root.is_dir():
    return found

  direct = _find_executable_in_dir(root, os_name=os_name)
  if direct is not None:
    ver, code = infer_version_from_path(direct[0])
    found.append((ver, code, direct[0], direct[1]))

  try:
    children = sorted(root.iterdir())
  except OSError:
    return found

  for child in children:
    v_match = _VDIR_RE.match(child.name)
    if not v_match or not child.is_dir():
      continue
    code = v_match.group("code")
    ver = code_to_version(code)
    nested_candidates = (
        child / "AnsysEM",
        child / child.name / "AnsysEM",
        child / child.name.lower() / "AnsysEM",
        child,
        child / child.name,
    )
    for cand in nested_candidates:
      hit = _find_executable_in_dir(cand, os_name=os_name)
      if hit is not None:
        found.append((ver, code, hit[0], hit[1]))
        break
  return found


def discover_aedt_installations(
    *,
    env: Mapping[str, str] | None = None,
    search_roots: Sequence[str | pathlib.Path] | None = None,
    os_name: str | None = None,
    home_dir: pathlib.Path | None = None,
) -> list[AedtInstallation]:
  """Discovers all AEDT installations from environment variables and disk roots.

  Args:
    env: Optional environment mapping (defaults to `os.environ`).
    search_roots: Optional explicit filesystem roots to scan.
    os_name: Optional OS override (`'posix'` or `'nt'`) for unit testing.
    home_dir: Optional user home path override for unit testing.

  Returns:
    Detected `AedtInstallation` entries ordered from highest priority / newest
    release to oldest.
  """
  source_env = os.environ if env is None else env
  installations: list[AedtInstallation] = []
  seen_execs: set[str] = set()

  def add_candidate(
      raw_path: pathlib.Path,
      source: str,
      hint_ver: str = "",
      hint_code: str = "",
      is_student: bool = False,
      is_client_only: bool = False,
  ) -> None:
    hit = _find_executable_in_dir(raw_path, os_name=os_name)
    if hit is None:
      return
    install_dir, exe_path = hit
    exe_key = os.path.normcase(os.path.abspath(exe_path))
    if exe_key in seen_execs:
      return
    seen_execs.add(exe_key)
    inferred_ver, inferred_code = infer_version_from_path(install_dir)
    version = hint_ver or inferred_ver or "unknown"
    code = hint_code or inferred_code
    bundled = find_bundled_python(install_dir, os_name=os_name)
    installations.append(
        AedtInstallation(
            version=version,
            version_code=code,
            install_dir=pathlib.Path(os.path.abspath(install_dir)),
            executable=pathlib.Path(os.path.abspath(exe_path)),
            source=source,
            bundled_python=bundled,
            is_student=is_student,
            is_client_only=is_client_only,
        )
    )

  explicit_env_dir = source_env.get(ENV_AEDT_INSTALL_DIR, "").strip()
  if explicit_env_dir:
    add_candidate(pathlib.Path(explicit_env_dir), f"env:{ENV_AEDT_INSTALL_DIR}")

  for env_key in sorted(source_env.keys(), reverse=True):
    match = _ENV_ROOT_RE.match(env_key)
    if not match:
      continue
    env_val = source_env.get(env_key, "").strip()
    if not env_val:
      continue
    prefix = match.group("prefix")
    code = match.group("code")
    ver = code_to_version(code)
    base_path = pathlib.Path(env_val)
    if prefix == "AWP_ROOT":
      base_path = base_path / "AnsysEM"
    add_candidate(
        base_path,
        source=f"env:{env_key}",
        hint_ver=ver,
        hint_code=code,
        is_student=(prefix == "ANSYSEMSV_ROOT"),
        is_client_only=(prefix == "ANSYSEM_PY_CLIENT_ROOT"),
    )

  roots = (
      [pathlib.Path(r) for r in search_roots]
      if search_roots is not None
      else default_search_roots(
          env=source_env, os_name=os_name, home_dir=home_dir
      )
  )
  for root in roots:
    for ver, code, inst_dir, _ in _scan_root_directory(root, os_name=os_name):
      add_candidate(
          inst_dir,
          source=f"scan:{root}",
          hint_ver=ver,
          hint_code=code,
      )

  installations.sort(key=lambda item: item.sort_key, reverse=True)
  return installations


def resolve_aedt_install(
    *,
    version: str = "",
    install_dir: str | pathlib.Path | None = None,
    env: Mapping[str, str] | None = None,
    search_roots: Sequence[str | pathlib.Path] | None = None,
    os_name: str | None = None,
) -> AedtInstallation:
  """Resolves one AEDT installation from overrides or auto-detected installs.

  Args:
    version: Optional requested AEDT version (e.g. '2025.2' or '').
    install_dir: Optional explicit installation path or executable path.
    env: Optional environment dictionary override.
    search_roots: Optional filesystem roots override for testing.
    os_name: Optional OS override ('posix' or 'nt') for testing.

  Returns:
    Matching `AedtInstallation` (newest installed release when `version` is
    omitted).

  Raises:
    AedtDetectError: If no matching AEDT installation can be found.
  """
  requested_ver = ""
  requested_code = ""
  if version and version.strip():
    requested_ver, requested_code = normalize_version_string(version)

  if install_dir and str(install_dir).strip():
    raw = pathlib.Path(str(install_dir).strip())
    hit = _find_executable_in_dir(raw, os_name=os_name)
    if hit is None:
      raise AedtDetectError(
          f"Cannot find ansysedt executable under install_dir={str(raw)!r}."
      )
    resolved_dir, exe_path = hit
    inf_ver, inf_code = infer_version_from_path(resolved_dir)
    final_ver = requested_ver or inf_ver or "unknown"
    final_code = requested_code or inf_code
    return AedtInstallation(
        version=final_ver,
        version_code=final_code,
        install_dir=pathlib.Path(os.path.abspath(resolved_dir)),
        executable=pathlib.Path(os.path.abspath(exe_path)),
        source="arg:install_dir",
        bundled_python=find_bundled_python(resolved_dir, os_name=os_name),
    )

  discovered = discover_aedt_installations(
      env=env, search_roots=search_roots, os_name=os_name
  )
  if not discovered:
    raise AedtDetectError(
        "No AEDT installation detected. Set AEDT_INSTALL_DIR or"
        " ANSYSEM_ROOT<ver> to your AnsysEM directory."
    )

  if not requested_ver:
    return discovered[0]

  for inst in discovered:
    if inst.version == requested_ver or (
        requested_code and inst.version_code == requested_code
    ):
      return inst

  available = ", ".join(inst.version for inst in discovered)
  raise AedtDetectError(
      f"Requested AEDT version {requested_ver} was not found. Detected"
      f" installations: {available}."
  )


def default_setup_venv_dir(
    *,
    env: Mapping[str, str] | None = None,
    home_dir: pathlib.Path | None = None,
) -> pathlib.Path:
  """Returns the standard user venv path managed by `setup_ansys_mcp.py`."""
  source_env = os.environ if env is None else env
  override = source_env.get(ENV_ANSYS_SIM_VENV, "").strip()
  if override:
    return pathlib.Path(os.path.expanduser(override))
  base_home = home_dir if home_dir is not None else pathlib.Path.home()
  return base_home / DEFAULT_VENV_REL


def venv_python_path(
    venv_dir: str | pathlib.Path,
    *,
    os_name: str | None = None,
) -> pathlib.Path:
  """Returns the Python binary path inside `venv_dir` for the target OS."""
  root = pathlib.Path(venv_dir)
  effective_os = os.name if os_name is None else os_name
  if effective_os == "nt":
    return root / "Scripts" / "python.exe"
  for name in ("python3", "python"):
    candidate = root / "bin" / name
    if candidate.is_file():
      return candidate
  return root / "bin" / "python3"


def current_python_has_module(module_name: str) -> bool:
  """Checks whether the current interpreter can locate `module_name`."""
  try:
    return importlib.util.find_spec(module_name) is not None
  except (ImportError, ValueError):
    return False


def current_python_has_fastmcp() -> bool:
  """Checks whether `mcp.server.fastmcp.FastMCP` imports cleanly in this process."""
  try:
    fastmcp_mod = importlib.import_module("mcp.server.fastmcp")
  except (ImportError, ValueError):
    return False
  return getattr(fastmcp_mod, "FastMCP", None) is not None


def external_python_has_module(
    python_bin: str | pathlib.Path,
    module_name: str,
    *,
    timeout_s: float = 5.0,
) -> bool:
  """Probes whether `python_bin` has `module_name` without importing heavy C extensions."""
  py_str = os.fspath(python_bin)
  if sys.executable and os.path.abspath(py_str) == os.path.abspath(
      sys.executable
  ):
    return current_python_has_module(module_name)

  probe_code = (
      "import importlib.util, sys\n"
      f"spec = importlib.util.find_spec({module_name!r})\n"
      "sys.exit(0 if spec is not None else 1)\n"
  )
  clean_env = dict(os.environ)
  clean_env["PYTHONDONTWRITEBYTECODE"] = "1"
  try:
    proc = subprocess.run(
        [py_str, "-B", "-I", "-"],
        input=probe_code,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
        env=clean_env,
    )
    if proc.returncode == 0:
      return True
    proc_site = subprocess.run(
        [py_str, "-B", "-"],
        input=probe_code,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
        env=clean_env,
    )
    return proc_site.returncode == 0
  except (OSError, subprocess.SubprocessError):
    return False


def resolve_worker_python(
    *,
    required_module: str = "ansys.aedt.core",
    env: Mapping[str, str] | None = None,
    search_roots: Sequence[str | pathlib.Path] | None = None,
    os_name: str | None = None,
    home_dir: pathlib.Path | None = None,
    module_checker: Callable[[pathlib.Path, str], bool] | None = None,
) -> tuple[pathlib.Path, str]:
  """Resolves the worker Python interpreter separately from the MCP server Python.

  Resolution priority:
    1. `ANSYS_SIM_PYTHON` environment variable.
    2. Standard `setup_ansys_mcp.py` user venv (when `required_module` exists).
    3. Any `python3` / `python` on `PATH` (or `sys.executable`) with
       `required_module`.
    4. Bundled CPython inside the newest detected AEDT installation.
    5. Fallback to setup venv Python, `sys.executable`, or `python3` so error
       reporting stays structured.

  Args:
    required_module: Module required by the worker ('ansys.aedt.core' or
      'pyedb').
    env: Optional environment mapping override.
    search_roots: Optional AEDT scan roots override.
    os_name: Optional OS override ('posix' or 'nt').
    home_dir: Optional home directory override.
    module_checker: Optional `(python_path, module_name) -> bool` override for
      hermetic unit tests.

  Returns:
    Tuple `(python_executable_path, resolution_source)`.
  """
  source_env = os.environ if env is None else env
  check_mod = module_checker or (lambda p, m: external_python_has_module(p, m))

  explicit_py = source_env.get(ENV_ANSYS_SIM_PYTHON, "").strip()
  if explicit_py:
    return (
        pathlib.Path(os.path.expanduser(explicit_py)),
        f"env:{ENV_ANSYS_SIM_PYTHON}",
    )

  setup_venv = default_setup_venv_dir(env=source_env, home_dir=home_dir)
  setup_py = venv_python_path(setup_venv, os_name=os_name)
  if setup_py.is_file() and check_mod(setup_py, required_module):
    return setup_py, "setup_venv"

  path_candidates: list[pathlib.Path] = []
  if sys.executable:
    sys_py = pathlib.Path(sys.executable)
    if sys_py.is_file():
      path_candidates.append(sys_py)

  path_env = source_env.get("PATH", os.defpath)
  for bin_name in ("python3", "python"):
    found = shutil.which(bin_name, path=path_env)
    if found:
      cand = pathlib.Path(found)
      if cand.is_file():
        path_candidates.append(cand)

  seen_bins: set[str] = set()
  for cand in path_candidates:
    norm = os.path.normcase(os.path.abspath(cand))
    if norm in seen_bins:
      continue
    seen_bins.add(norm)
    if check_mod(cand, required_module):
      return cand, "path_python"

  installations = discover_aedt_installations(
      env=source_env,
      search_roots=search_roots,
      os_name=os_name,
      home_dir=home_dir,
  )
  for inst in installations:
    if inst.bundled_python and inst.bundled_python.is_file():
      return inst.bundled_python, f"aedt_bundled:{inst.version}"

  if setup_py.is_file():
    return setup_py, "setup_venv_unverified"
  if path_candidates:
    return path_candidates[0], "fallback_python"
  return pathlib.Path("python3"), "fallback_default"


def build_setup_command(
    setup_script_path: str | pathlib.Path | None = None,
    *,
    with_pyaedt: bool = False,
    register_mcp: bool = False,
) -> str:
  """Builds the exact `setup_ansys_mcp.py` CLI command for users or agents."""
  script = (
      pathlib.Path(setup_script_path)
      if setup_script_path is not None
      else pathlib.Path(__file__).resolve().with_name("setup_ansys_mcp.py")
  )
  py_cmd = "python" if os.name == "nt" else "python3"
  parts = [py_cmd, f'"{script}"', "--install"]
  if with_pyaedt:
    parts.append("--with-pyaedt")
  if register_mcp:
    parts.append("--register-mcp")
  return " ".join(parts)


def collect_environment_report(
    *,
    env: Mapping[str, str] | None = None,
    search_roots: Sequence[str | pathlib.Path] | None = None,
    os_name: str | None = None,
    home_dir: pathlib.Path | None = None,
    module_checker: Callable[[pathlib.Path, str], bool] | None = None,
    setup_script_path: str | pathlib.Path | None = None,
) -> dict[str, Any]:
  """Builds a structured environment diagnostic report without secrets."""
  source_env = os.environ if env is None else env
  check_mod = module_checker or (lambda p, m: external_python_has_module(p, m))

  installs = discover_aedt_installations(
      env=source_env,
      search_roots=search_roots,
      os_name=os_name,
      home_dir=home_dir,
  )
  worker_py, worker_source = resolve_worker_python(
      required_module="ansys.aedt.core",
      env=source_env,
      search_roots=search_roots,
      os_name=os_name,
      home_dir=home_dir,
      module_checker=check_mod,
  )

  server_has_mcp = current_python_has_module("mcp")
  server_has_fastmcp = current_python_has_fastmcp()
  server_has_psutil = current_python_has_module("psutil")
  worker_exists = worker_py.is_file()
  worker_has_pyaedt = worker_exists and check_mod(worker_py, "ansys.aedt.core")
  worker_has_pyedb = worker_exists and check_mod(worker_py, "pyedb")
  worker_has_psutil = worker_exists and check_mod(worker_py, "psutil")

  missing_packages: list[str] = []
  if not server_has_mcp:
    missing_packages.append("mcp")
  if not worker_has_pyaedt:
    missing_packages.append("pyaedt")
  if not worker_has_pyedb:
    missing_packages.append("pyedb")
  if not (server_has_psutil or worker_has_psutil):
    missing_packages.append("psutil")

  needs_pyaedt = (not worker_has_pyaedt) or (not worker_has_pyedb)
  setup_cmd = build_setup_command(
      setup_script_path=setup_script_path,
      with_pyaedt=needs_pyaedt,
      register_mcp=False,
  )
  license_configured = bool(source_env.get(ENV_LICENSE_FILE, "").strip())
  linux_compat_enabled = source_env.get(
      ENV_ANSYS_SIM_LINUX_COMPAT, ""
  ).strip().lower() in {"1", "true", "yes"}

  report: dict[str, Any] = {
      "ok": True,
      "os": {
          "system": platform.system().lower(),
          "os_name": os.name if os_name is None else os_name,
          "machine": platform.machine(),
          "python_version": platform.python_version(),
      },
      "server": {
          "python_executable": sys.executable or None,
          "transport_mode": (
              "fastmcp" if server_has_fastmcp else "stdlib_jsonrpc"
          ),
          "packages": {
              "mcp": server_has_mcp,
              "psutil": server_has_psutil,
          },
      },
      "worker": {
          "python_executable": str(worker_py),
          "source": worker_source,
          "exists": worker_exists,
          "packages": {
              "pyaedt": worker_has_pyaedt,
              "pyedb": worker_has_pyedb,
              "psutil": worker_has_psutil,
          },
      },
      "aedt_installations": [inst.to_dict() for inst in installs],
      "default_aedt_version": installs[0].version if installs else None,
      "license_configured": license_configured,
      "linux_compat_env_enabled": linux_compat_enabled,
      "missing_packages": missing_packages,
      "setup_command": setup_cmd,
      "standalone_register_command": build_setup_command(
          setup_script_path=setup_script_path,
          with_pyaedt=needs_pyaedt,
          register_mcp=True,
      ),
  }
  if not installs:
    report["remote_connection_hint"] = (
        "No local AEDT installation was detected on this host. Install AEDT"
        " locally (HFSS, Icepak, SIwave, Q3D) and set AEDT_INSTALL_DIR or"
        " ANSYSEM_ROOT<ver>, or if connecting to an active AEDT gRPC listener"
        " on another machine, install PyAEDT via `setup_command` and connect"
        " with `check_aedt_connection(host=<aedt_host>, port=<grpc_port>)`."
    )
  return report
