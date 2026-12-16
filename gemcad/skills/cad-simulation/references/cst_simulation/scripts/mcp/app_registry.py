"""CST Studio Suite application registry (`app_registry.py`).

Loads `cst_simulation/references/cst_apps.json`, resolves Start Menu shortcut
names, slugs (`01_cst_studio_suite` .. `14_dc_solver_server_admin`), binary
aliases, and headless companion executables (`idemmp_*.exe`, `lmutil.exe`,
`bundled_python`), enforces `admin_detect_only` (`L1` metadata-only guard on
Update Manager and Distributed Computing service administration tools) and
permanent uninstaller exclusion, and builds verified launch/script command
vectors.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import dataclasses
import json
import ntpath
import os
import pathlib
import re
from typing import Any

VALID_CATEGORIES = frozenset({
    "GUI",
    "Tools",
    "License",
    "Documentation",
    "Admin",
})

_TRAILING_RELEASE_RE = re.compile(r"\s+\d{4}(?:\.\d+)?$")


def _norm(text: str) -> str:
  cleaned = _TRAILING_RELEASE_RE.sub("", text.strip())
  cleaned = cleaned.replace("/", "\\")
  return re.sub(r"\s+", " ", cleaned).lower()


class Error(ValueError):
  """Structured application lookup or launch-mode validation error."""

  def __init__(
      self, code: str, message: str, *, suggestion: str | None = None
  ) -> None:
    super().__init__(message)
    self.code = code
    self.message = message
    self.suggestion = suggestion


AppRegistryError = Error


@dataclasses.dataclass(frozen=True)
class AppSpec:
  """Normalized metadata for a single CST Studio Suite application or binary."""

  index: int
  key: str
  name: str
  slug: str
  shortcut_name: str | None
  shortcut_rel_path: str | None
  aliases: tuple[str, ...]
  category: str
  exe_rel: str
  child_exe_rel: str | None
  batch_exe_rel: str | None
  launch_args: tuple[str, ...]
  batch_probe_args: tuple[str, ...]
  modes: tuple[str, ...]
  batch_capable: bool
  admin_detect_only: bool
  expected_levels: tuple[str, ...]
  script_languages: tuple[str, ...]
  cwd_rel: str | None
  extra_env: Mapping[str, str]
  acceptable_returncodes: tuple[int, ...]
  expected_screen_state: str
  description: str
  notes: str = ""
  is_companion: bool = False

  @property
  def gui_only(self) -> bool:
    return not self.batch_capable and not self.admin_detect_only

  def resolve_exe_path(
      self, install_root: str, *, for_batch: bool = False
  ) -> str:
    """Joins `exe_rel` (or `batch_exe_rel`) onto `install_root`."""
    rel = (
        self.batch_exe_rel
        if (for_batch and self.batch_exe_rel)
        else self.exe_rel
    )
    root_clean = install_root.rstrip("\\/")
    joined = f"{root_clean}\\{rel.lstrip('\\/')}"
    return ntpath.normpath(joined)

  def resolve_cwd(self, install_root: str, fallback_cwd: str = "") -> str:
    """Returns the required working directory for this application."""
    if self.cwd_rel:
      root_clean = install_root.rstrip("\\/")
      return ntpath.normpath(f"{root_clean}\\{self.cwd_rel.lstrip('\\/')}")
    return fallback_cwd

  def to_public_dict(self, install_root: str | None = None) -> dict[str, Any]:
    """Serializes app metadata for `list_apps` responses."""
    out: dict[str, Any] = {
        "index": self.index,
        "key": self.key,
        "name": self.name,
        "slug": self.slug,
        "shortcut_name": self.shortcut_name,
        "shortcut_rel_path": self.shortcut_rel_path,
        "category": self.category,
        "aliases": list(self.aliases),
        "exe_rel": self.exe_rel,
        "child_exe_rel": self.child_exe_rel,
        "batch_exe_rel": self.batch_exe_rel,
        "launch_args": list(self.launch_args),
        "modes": list(self.modes),
        "batch_capable": self.batch_capable,
        "gui_only": self.gui_only,
        "admin_detect_only": self.admin_detect_only,
        "expected_levels": list(self.expected_levels),
        "script_languages": list(self.script_languages),
        "cwd_rel": self.cwd_rel,
        "extra_env": dict(self.extra_env),
        "acceptable_returncodes": list(self.acceptable_returncodes),
        "expected_screen_state": self.expected_screen_state,
        "description": self.description,
        "notes": self.notes,
    }
    if install_root:
      out["resolved_exe"] = self.resolve_exe_path(install_root)
      if self.batch_exe_rel:
        out["resolved_batch_exe"] = self.resolve_exe_path(
            install_root, for_batch=True
        )
    return out


def default_apps_json_path() -> pathlib.Path:
  """Locates `references/cst_apps.json` relative to `scripts/mcp/`."""
  here = pathlib.Path(os.path.abspath(__file__)).parent
  candidate = here.parent.parent / "references" / "cst_apps.json"
  if candidate.is_file():
    return candidate
  return candidate


class AppRegistry:
  """In-memory catalog of CST Studio Suite Start Menu apps and companions."""

  def __init__(self, apps_json_path: pathlib.Path | None = None) -> None:
    path = apps_json_path or default_apps_json_path()
    raw = json.loads(path.read_text(encoding="utf-8"))
    self.schema_version: str = str(raw.get("schema_version", "1.0.0"))
    self.platform_support: dict[str, Any] = dict(
        raw.get("platform_support", {})
    )

    self._excluded_aliases: dict[str, str] = {}
    for item in raw.get("excluded_apps", []):
      reason = str(item.get("reason", "Excluded destructive application."))
      self._excluded_aliases[_norm(str(item["name"]))] = reason
      for alias in item.get("aliases", []):
        self._excluded_aliases[_norm(str(alias))] = reason

    self._apps: list[AppSpec] = []
    self._companions: list[AppSpec] = []
    self._by_alias: dict[str, AppSpec] = {}

    for entry in raw.get("apps", []):
      spec = AppSpec(
          index=int(entry["index"]),
          key=str(entry["key"]),
          name=str(entry["name"]),
          slug=str(entry["slug"]),
          shortcut_name=entry.get("shortcut_name"),
          shortcut_rel_path=entry.get("shortcut_rel_path"),
          aliases=tuple(str(a) for a in entry.get("aliases", ())),
          category=str(entry["category"]),
          exe_rel=str(entry["exe_rel"]),
          child_exe_rel=entry.get("child_exe_rel"),
          batch_exe_rel=entry.get("batch_exe_rel"),
          launch_args=tuple(str(a) for a in entry.get("launch_args", ())),
          batch_probe_args=tuple(
              str(a) for a in entry.get("batch_probe_args", ())
          ),
          modes=tuple(str(m) for m in entry.get("modes", ())),
          batch_capable=bool(entry["batch_capable"]),
          admin_detect_only=bool(entry["admin_detect_only"]),
          expected_levels=tuple(
              str(lv) for lv in entry.get("expected_levels", ())
          ),
          script_languages=tuple(
              str(s) for s in entry.get("script_languages", ())
          ),
          cwd_rel=entry.get("cwd_rel"),
          extra_env=dict(entry.get("extra_env") or {}),
          acceptable_returncodes=tuple(
              int(rc) for rc in entry.get("acceptable_returncodes", (0,))
          ),
          expected_screen_state=str(
              entry.get("expected_screen_state", "main_window")
          ),
          description=str(entry["description"]),
          notes=str(entry.get("notes", "")),
          is_companion=False,
      )
      self._apps.append(spec)
      for token in (
          spec.key,
          spec.name,
          spec.slug,
          spec.shortcut_name or "",
          spec.shortcut_rel_path or "",
          *spec.aliases,
      ):
        if token:
          norm_tok = _norm(token)
          if norm_tok not in self._by_alias:
            self._by_alias[norm_tok] = spec

    for idx_offset, comp in enumerate(
        raw.get("companion_binaries", []), start=101
    ):
      comp_spec = AppSpec(
          index=idx_offset,
          key=str(comp["key"]),
          name=str(comp["name"]),
          slug=f"{idx_offset}_{comp['key']}",
          shortcut_name=None,
          shortcut_rel_path=None,
          aliases=tuple(str(a) for a in comp.get("aliases", ())),
          category="Tools",
          exe_rel=str(comp["exe_rel"]),
          child_exe_rel=None,
          batch_exe_rel=str(comp["exe_rel"]),
          launch_args=(),
          batch_probe_args=tuple(str(a) for a in comp.get("probe_args", ())),
          modes=("headless",),
          batch_capable=True,
          admin_detect_only=False,
          expected_levels=("L1", "L2"),
          script_languages=("cli", "python")
          if comp["key"] == "bundled_python"
          else ("cli",),
          cwd_rel=None,
          extra_env={},
          acceptable_returncodes=tuple(
              int(rc) for rc in comp.get("acceptable_returncodes", (0,))
          ),
          expected_screen_state="headless_only",
          description=str(comp["description"]),
          notes="",
          is_companion=True,
      )
      self._companions.append(comp_spec)
      for token in (
          comp_spec.key,
          comp_spec.name,
          comp_spec.exe_rel,
          *comp_spec.aliases,
      ):
        if token:
          norm_tok = _norm(token)
          if norm_tok not in self._by_alias or norm_tok.endswith(".exe"):
            self._by_alias[norm_tok] = comp_spec

  def list_apps(
      self,
      *,
      category: str | None = None,
      batch_only: bool | None = None,
      include_companions: bool = False,
  ) -> list[AppSpec]:
    """Returns canonical CST Start Menu apps matching optional filters."""
    cat_norm: str | None = None
    if category is not None and category.strip():
      by_lower = {c.lower(): c for c in VALID_CATEGORIES}
      cat_norm = by_lower.get(category.strip().lower())
      if cat_norm is None:
        raise AppRegistryError(
            "INVALID_CATEGORY",
            f"Unknown category {category!r}; valid categories:"
            f" {sorted(VALID_CATEGORIES)}.",
        )

    pool = list(self._apps)
    if include_companions:
      pool.extend(self._companions)

    results: list[AppSpec] = []
    for app in pool:
      if cat_norm is not None and app.category != cat_norm:
        continue
      if batch_only is not None and app.batch_capable is not batch_only:
        continue
      results.append(app)
    return results

  def resolve(self, identifier: str) -> AppSpec:
    """Resolves a Start Menu name, slug, key, or companion binary alias."""
    if not identifier or not identifier.strip():
      raise AppRegistryError(
          "EMPTY_APP_NAME", "Parameter `app` must not be empty."
      )
    key = _norm(identifier)
    if key in self._excluded_aliases or key.startswith("uninstall"):
      reason = self._excluded_aliases.get(
          key,
          "Uninstaller binaries are permanently excluded from MCP execution.",
      )
      raise AppRegistryError(
          "EXCLUDED_DESTRUCTIVE_APP",
          f"Refusing to access {identifier!r}: {reason}",
      )
    spec = self._by_alias.get(key)
    if spec is None:
      known = [a.name for a in self._apps]
      raise AppRegistryError(
          "UNKNOWN_APP",
          f"Unknown CST application {identifier!r}.",
          suggestion=f"Call `list_apps` to inspect supported apps: {known}",
      )
    return spec

  def resolve_bundled_python(
      self,
      install_root: str,
      *,
      path_exists: Callable[[str], bool] | None = None,
  ) -> str:
    r"""Returns bundled CST Python (`Python\python.exe` on 2026+, else Opera)."""
    root = install_root.rstrip("\\/")
    rel = str(
        self.platform_support.get(
            "bundled_python_rel", r"Opera\code\bin\python.exe"
        )
    )
    cst2026_win = ntpath.normpath(f"{root}\\Python\\python.exe")
    if path_exists is not None:
      if path_exists(cst2026_win):
        return cst2026_win
    elif (pathlib.Path(root) / "Python" / "python.exe").is_file() or (
        os.path.isfile(cst2026_win)
    ):
      return cst2026_win
    return ntpath.normpath(f"{root}\\{rel.lstrip('\\/')}")

  def build_launch_command(
      self,
      spec: AppSpec,
      install_root: str,
      *,
      mode: str = "headless",
      extra_args: Sequence[str] = (),
      batch_probe_macro_path: str | None = None,
      path_exists: Callable[[str], bool] | None = None,
  ) -> list[str]:
    """Constructs the OS-safe `argv` vector for `launch_app`."""
    if spec.admin_detect_only:
      raise AppRegistryError(
          "ADMIN_DETECT_ONLY",
          f"{spec.name!r} ({spec.slug}) is marked `admin_detect_only` (L1"
          " metadata detection only) and must never be launched.",
          suggestion=(
              "Use `list_apps(category='Admin')` or `describe_environment` to"
              " inspect administrative binary presence without launching it."
          ),
      )

    norm_mode = mode.strip().lower()
    if norm_mode not in ("headless", "batch", "gui", "gui_session1"):
      raise AppRegistryError(
          "INVALID_LAUNCH_MODE",
          f"Unsupported mode {mode!r}; expected 'headless', 'batch', 'gui', or"
          " 'gui_session1'.",
      )

    if norm_mode in ("headless", "batch"):
      if not spec.batch_capable:
        raise AppRegistryError(
            "GUI_ONLY_APP",
            f"{spec.name!r} is GUI-only (`batch_capable=false`) and does not"
            " support headless/batch execution.",
            suggestion="Launch with `mode='gui_session1'` instead.",
        )

      if spec.key == "cst_online_help":
        py_exe = self.resolve_bundled_python(
            install_root, path_exists=path_exists
        )
        htm_path = spec.resolve_exe_path(install_root)
        return [
            py_exe,
            "-B",
            "-c",
            (
                "import os, sys; p = sys.argv[1]; ok = os.path.isfile(p) and"
                " os.path.getsize(p) > 0; print({'help_htm': p, 'exists': ok});"
                " sys.exit(0 if ok else 1)"
            ),
            htm_path,
        ]

      exe = spec.resolve_exe_path(install_root, for_batch=True)
      if extra_args:
        return [exe, *extra_args]

      if exe.lower().endswith("cst design environment_amd64.exe"):
        cmd = [exe, "--hide", *spec.launch_args]
        if batch_probe_macro_path:
          cmd.extend(["-m", batch_probe_macro_path])
        return cmd

      if spec.batch_probe_args:
        return [exe, *spec.batch_probe_args]
      return [exe]

    # GUI (`gui` or `gui_session1`):
    if spec.is_companion:
      raise AppRegistryError(
          "HEADLESS_ONLY_COMPANION",
          f"{spec.name!r} is a headless CLI companion binary; use"
          " `mode='batch'`.",
      )
    exe = spec.resolve_exe_path(install_root, for_batch=False)
    if spec.key == "cst_online_help":
      file_url = "file:///" + exe.replace("\\", "/")
      return ["cmd.exe", "/c", "start", "", file_url]
    return [exe, *spec.launch_args, *extra_args]

  def build_script_command(
      self,
      spec: AppSpec,
      install_root: str,
      script_path: str,
      *,
      language: str,
      extra_args: Sequence[str] = (),
      project_path: str | None = None,
      path_exists: Callable[[str], bool] | None = None,
  ) -> list[str]:
    """Constructs the `argv` vector for `run_app_script`."""
    if spec.admin_detect_only:
      raise AppRegistryError(
          "ADMIN_DETECT_ONLY",
          f"{spec.name!r} ({spec.slug}) is marked `admin_detect_only` and"
          " refuses script execution.",
      )

    lang = language.strip().lower()
    if lang in ("bas", "mcs", "saxbasic"):
      lang = "vba"
    elif lang in ("netlist", "cir"):
      lang = "spice"

    if lang == "python":
      py_exe = self.resolve_bundled_python(
          install_root, path_exists=path_exists
      )
      return [py_exe, "-B", script_path, *extra_args]

    if lang == "vba":
      if not spec.batch_capable:
        raise AppRegistryError(
            "UNSUPPORTED_APP_LANGUAGE",
            f"{spec.name!r} does not support headless VBA batch macros.",
        )
      de_exe = ntpath.normpath(
          f"{install_root.rstrip('\\/')}\\AMD64\\CST DESIGN"
          " ENVIRONMENT_AMD64.exe"
      )
      cmd = [de_exe, "--hide", *spec.launch_args, "-m", script_path]
      if project_path:
        cmd.append(project_path)
      cmd.extend(extra_args)
      return cmd

    if lang == "spice":
      py_exe = self.resolve_bundled_python(
          install_root, path_exists=path_exists
      )
      return [
          py_exe,
          "-B",
          "-c",
          (
              "import os, sys; p = sys.argv[1]; txt = open(p, 'r',"
              " encoding='utf-8', errors='replace').read(); print({'cir': p,"
              " 'bytes': len(txt)}); sys.exit(0 if '.subckt' in txt.lower()"
              " or len(txt.strip()) > 0 else 1)"
          ),
          script_path,
          *extra_args,
      ]

    if lang == "cli":
      exe = spec.resolve_exe_path(install_root, for_batch=True)
      return [exe, *extra_args]

    raise AppRegistryError(
        "UNSUPPORTED_LANGUAGE",
        f"Unsupported script language {language!r}; expected 'python', 'vba',"
        " 'spice', or 'cli'.",
    )
