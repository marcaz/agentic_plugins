"""Application registry and CLI command builder for Keysight ADS.

Loads `references/ads_apps.json` (5 Start Menu applications excluding Uninstall,
plus 4 companion solver and runtime executables), resolves user-supplied aliases
(keys, display names, slugs, shortcuts, or relative executable names), and
constructs verified headless/GUI command vectors without hardcoding release
years or install paths.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import dataclasses
import json
import ntpath
import os
import pathlib
import posixpath
import re
from typing import Any

ALL_CATEGORIES: tuple[str, ...] = (
    "GUI",
    "Documentation",
    "License",
    "Tools",
    "Solver",
    "Runtime",
)

VALID_SCRIPT_LANGUAGES: frozenset[str] = frozenset({
    "python",
    "ael",
    "netlist",
    "cli",
})

_YEAR_SUFFIX_RE = re.compile(
    r"[\s_-]+20\d{2}(?:[._\s-]*[A-Za-z0-9]+)?$", re.IGNORECASE
)


def _normalize_token(value: str) -> str:
  cleaned = value.strip().lower().replace("/", "\\")
  return re.sub(r"\s+", " ", cleaned)


def _alnum_token(value: str) -> str:
  return re.sub(r"[^a-z0-9]+", "", value.lower())


def join_install_exe(
    install_root: str, exe_rel: str, *, os_family: str = "windows"
) -> str:
  """Joins `install_root` and `exe_rel`, normalizing parent `..` segments."""
  root = install_root.strip()
  is_win = os_family == "windows" or ("\\" in root or ":" in root[:3])
  if is_win:
    root_clean = root.rstrip("\\/")
    rel_clean = exe_rel.replace("/", "\\").lstrip("\\")
    if not root_clean:
      return ntpath.normpath(rel_clean)
    return ntpath.normpath(f"{root_clean}\\{rel_clean}")
  root_posix = root.rstrip("/")
  rel_posix = exe_rel.replace("\\", "/").lstrip("/")
  if not root_posix:
    return posixpath.normpath(rel_posix)
  return posixpath.normpath(f"{root_posix}/{rel_posix}")


class AppRegistryError(ValueError):
  """Structured application resolution or mode validation error."""

  def __init__(
      self,
      code: str,
      message: str,
      *,
      suggestions: Sequence[str] = (),
  ) -> None:
    super().__init__(message)
    self.code = code
    self.message = message
    self.suggestions = list(suggestions)

  def to_dict(self) -> dict[str, Any]:
    payload: dict[str, Any] = {"code": self.code, "message": self.message}
    if self.suggestions:
      payload["suggestions"] = self.suggestions
    return payload


@dataclasses.dataclass(frozen=True)
class AppSpec:
  """Metadata for one registered Keysight ADS application or batch solver."""

  index: int
  key: str
  name: str
  display_name: str
  slug: str
  shortcut_name: str | None
  shortcut_rel_path: str | None
  aliases: tuple[str, ...]
  category: str
  group: str
  exe_rel: str
  linux_exe_rel: str | None
  gui_exe_rel: str | None
  batch_exe_rel: str | None
  linux_batch_exe_rel: str | None
  console_companion_exe_rel: str | None
  spawned_child_exe_rel: str | None
  cli_family: str
  modes: tuple[str, ...]
  batch_capable: bool
  gui_only: bool
  gui_args: tuple[str, ...]
  working_batch_form: str | None
  batch_flags: tuple[str, ...]
  headless_probe_flags: tuple[str, ...]
  batch_argv_template: tuple[str, ...] | None
  license_flag: str | None
  license_suite: str | None
  script_languages: tuple[str, ...]
  exit_command: str | None
  gui_window_title: str | None
  verify_level: str
  expected_levels: tuple[str, ...]

  @classmethod
  def from_dict(cls, raw: Mapping[str, Any]) -> AppSpec:
    """Constructs an `AppSpec` from a JSON dictionary entry."""
    tmpl = raw.get("batch_argv_template")
    return cls(
        index=int(raw["index"]),
        key=str(raw["key"]),
        name=str(raw["name"]),
        display_name=str(raw.get("display_name") or raw["name"]),
        slug=str(raw["slug"]),
        shortcut_name=(
            str(raw["shortcut_name"])
            if raw.get("shortcut_name") is not None
            else None
        ),
        shortcut_rel_path=(
            str(raw["shortcut_rel_path"])
            if raw.get("shortcut_rel_path") is not None
            else None
        ),
        aliases=tuple(str(a) for a in raw.get("aliases", ())),
        category=str(raw["category"]),
        group=str(raw.get("group") or raw["category"]),
        exe_rel=str(raw["exe_rel"]),
        linux_exe_rel=(
            str(raw["linux_exe_rel"]) if raw.get("linux_exe_rel") else None
        ),
        gui_exe_rel=(
            str(raw["gui_exe_rel"])
            if raw.get("gui_exe_rel") is not None
            else None
        ),
        batch_exe_rel=(
            str(raw["batch_exe_rel"]) if raw.get("batch_exe_rel") else None
        ),
        linux_batch_exe_rel=(
            str(raw["linux_batch_exe_rel"])
            if raw.get("linux_batch_exe_rel")
            else None
        ),
        console_companion_exe_rel=(
            str(raw["console_companion_exe_rel"])
            if raw.get("console_companion_exe_rel")
            else None
        ),
        spawned_child_exe_rel=(
            str(raw["spawned_child_exe_rel"])
            if raw.get("spawned_child_exe_rel")
            else None
        ),
        cli_family=str(raw["cli_family"]),
        modes=tuple(str(m) for m in raw.get("modes", ())),
        batch_capable=bool(raw["batch_capable"]),
        gui_only=bool(raw["gui_only"]),
        gui_args=tuple(str(a) for a in raw.get("gui_args", ())),
        working_batch_form=(
            str(raw["working_batch_form"])
            if raw.get("working_batch_form")
            else None
        ),
        batch_flags=tuple(str(f) for f in raw.get("batch_flags", ())),
        headless_probe_flags=tuple(
            str(f)
            for f in raw.get("headless_probe_flags", raw.get("batch_flags", ()))
        ),
        batch_argv_template=(
            tuple(str(x) for x in tmpl) if isinstance(tmpl, list) else None
        ),
        license_flag=(
            str(raw["license_flag"]) if raw.get("license_flag") else None
        ),
        license_suite=(
            str(raw["license_suite"]) if raw.get("license_suite") else None
        ),
        script_languages=tuple(
            str(lang) for lang in raw.get("script_languages", ())
        ),
        exit_command=(
            str(raw["exit_command"]) if raw.get("exit_command") else None
        ),
        gui_window_title=(
            str(raw["gui_window_title"])
            if raw.get("gui_window_title")
            else None
        ),
        verify_level=str(raw.get("verify_level") or "L1"),
        expected_levels=tuple(str(l) for l in raw.get("expected_levels", ())),
    )

  def resolve_exe_for_os(
      self, install_root: str, *, mode: str = "gui", os_family: str = "windows"
  ) -> str | None:
    """Returns the resolved executable path for `mode` and `os_family`."""
    if mode == "headless":
      rel = (
          self.linux_batch_exe_rel or self.batch_exe_rel
          if os_family == "linux"
          else self.batch_exe_rel
      )
    else:
      rel = (
          self.linux_exe_rel or self.gui_exe_rel or self.exe_rel
          if os_family == "linux"
          else (self.gui_exe_rel or self.exe_rel)
      )
    if not rel:
      return None
    if not install_root:
      return rel.replace("\\", "/") if os_family == "linux" else rel
    return join_install_exe(install_root, rel, os_family=os_family)

  def to_summary_dict(
      self,
      install_root: str | None = None,
      installed_map: Mapping[str, bool] | None = None,
      *,
      os_family: str = "windows",
  ) -> dict[str, Any]:
    """Serializes app metadata for `list_apps` responses."""
    primary_rel = (
        self.linux_exe_rel or self.exe_rel
        if os_family == "linux"
        else self.exe_rel
    )
    batch_rel = (
        self.linux_batch_exe_rel or self.batch_exe_rel
        if os_family == "linux"
        else self.batch_exe_rel
    )
    gui_exe = (
        join_install_exe(install_root, primary_rel, os_family=os_family)
        if install_root
        else primary_rel
    )
    batch_exe = (
        join_install_exe(install_root, batch_rel, os_family=os_family)
        if (install_root and batch_rel)
        else batch_rel
    )
    installed: bool | None = None
    if installed_map is not None:
      installed = bool(installed_map.get(self.key, False))
    return {
        "index": self.index,
        "key": self.key,
        "name": self.name,
        "display_name": self.display_name,
        "slug": self.slug,
        "shortcut_name": self.shortcut_name,
        "category": self.category,
        "group": self.group,
        "cli_family": self.cli_family,
        "modes": list(self.modes),
        "batch_capable": self.batch_capable,
        "gui_only": self.gui_only,
        "exe_rel": self.exe_rel,
        "batch_exe_rel": self.batch_exe_rel,
        "spawned_child_exe_rel": self.spawned_child_exe_rel,
        "gui_exe": gui_exe,
        "batch_exe": batch_exe,
        "working_batch_form": self.working_batch_form,
        "license_suite": self.license_suite,
        "script_languages": list(self.script_languages),
        "gui_window_title": self.gui_window_title,
        "expected_levels": list(self.expected_levels),
        "installed": installed,
    }


def default_apps_json_path() -> pathlib.Path:
  """Returns the default path to `references/ads_apps.json`."""
  candidate = (
      pathlib.Path(os.path.abspath(__file__)).parents[2]
      / "references"
      / "ads_apps.json"
  )
  if candidate.is_file():
    return candidate
  return candidate


class AppRegistry:
  """In-memory index over Keysight ADS Start Menu and solver applications."""

  def __init__(self, json_path: pathlib.Path | None = None) -> None:
    self._json_path = json_path or default_apps_json_path()
    raw_doc = json.loads(self._json_path.read_text(encoding="utf-8"))
    self.schema_version: str = str(raw_doc.get("schema_version", "1.0"))
    self.apps: tuple[AppSpec, ...] = tuple(
        AppSpec.from_dict(entry) for entry in raw_doc["apps"]
    )
    self._by_key: dict[str, AppSpec] = {a.key: a for a in self.apps}
    self._alias_map: dict[str, AppSpec] = {}
    self._alnum_map: dict[str, AppSpec] = {}
    # Pass 1: primary identifiers and explicit aliases (never shadowed by shared batch_exe_rel).
    for app in self.apps:
      primary_candidates = [
          app.key,
          app.name,
          app.display_name,
          app.slug,
          app.exe_rel,
      ]
      if app.shortcut_name:
        primary_candidates.append(app.shortcut_name)
      if app.linux_exe_rel:
        primary_candidates.append(app.linux_exe_rel)
      primary_candidates.extend(app.aliases)
      self._register_candidates(app, primary_candidates)

    # Pass 2: secondary companion/child executables only when unclaimed.
    for app in self.apps:
      secondary_candidates: list[str] = []
      if app.batch_exe_rel:
        secondary_candidates.append(app.batch_exe_rel)
      if app.spawned_child_exe_rel:
        secondary_candidates.append(app.spawned_child_exe_rel)
      self._register_candidates(app, secondary_candidates)

  def _register_candidates(
      self, app: AppSpec, candidates: Sequence[str]
  ) -> None:
    for cand in candidates:
      if not cand:
        continue
      norm = _normalize_token(cand)
      self._alias_map.setdefault(norm, app)
      base = norm.rsplit("\\", 1)[-1]
      self._alias_map.setdefault(base, app)
      for ext in (".exe", ".bat", ".sh"):
        if base.endswith(ext):
          self._alias_map.setdefault(base[: -len(ext)], app)
      alnum = _alnum_token(cand)
      if alnum:
        self._alnum_map.setdefault(alnum, app)

  def list_apps(
      self,
      *,
      category: str | None = None,
      batch_only: bool = False,
  ) -> list[AppSpec]:
    """Filters registered apps by `category` and/or `batch_only`."""
    cat_norm: str | None = None
    if category and category.strip():
      raw_cat = category.strip().lower()
      matched_cat = next(
          (c for c in ALL_CATEGORIES if c.lower() == raw_cat), None
      )
      if matched_cat is None:
        raise AppRegistryError(
            code="INVALID_CATEGORY",
            message=(
                f"Unknown category {category!r}. Valid categories:"
                f" {', '.join(ALL_CATEGORIES)}."
            ),
            suggestions=ALL_CATEGORIES,
        )
      cat_norm = matched_cat

    results: list[AppSpec] = []
    for app in self.apps:
      if cat_norm and app.category != cat_norm:
        continue
      if batch_only and not app.batch_capable:
        continue
      results.append(app)
    return results

  def resolve(self, app_query: str) -> AppSpec:
    """Resolves `app_query` by key, Start Menu name, slug, or exe alias."""
    if not app_query or not app_query.strip():
      raise AppRegistryError(
          code="INVALID_APP_NAME",
          message="Application name must be non-empty.",
      )
    raw = app_query.strip()
    if "uninstall" in raw.lower():
      raise AppRegistryError(
          code="EXCLUDED_DESTRUCTIVE_APP",
          message=(
              "Uninstall shortcuts are permanently excluded from MCP execution."
          ),
      )

    for candidate in (raw, _YEAR_SUFFIX_RE.sub("", raw).strip()):
      if not candidate:
        continue
      norm = _normalize_token(candidate)
      if norm in self._alias_map:
        return self._alias_map[norm]
      alnum = _alnum_token(candidate)
      if alnum in self._alnum_map:
        return self._alnum_map[alnum]

    alnum_q = _alnum_token(raw)
    suggestions = [
        a.name
        for a in self.apps
        if alnum_q
        and (alnum_q in _alnum_token(a.name) or _alnum_token(a.key) in alnum_q)
    ][:5]
    if not suggestions:
      suggestions = [a.name for a in self.apps[:5]]
    raise AppRegistryError(
        code="UNKNOWN_APP",
        message=(
            f"Unknown Keysight ADS application {app_query!r}. Call"
            " `list_apps` to inspect all registered applications and solvers."
        ),
        suggestions=suggestions,
    )

  def bundled_python_exe(
      self, install_root: str, *, os_family: str = "windows"
  ) -> str:
    """Returns the resolved path to ADS bundled Python on `os_family`."""
    rel = (
        "tools/python/bin/python3"
        if os_family == "linux"
        else "tools\\python\\python.exe"
    )
    return join_install_exe(install_root, rel, os_family=os_family)

  def build_launch_command(
      self,
      spec: AppSpec,
      install_root: str,
      *,
      mode: str = "headless",
      extra_args: Sequence[str] = (),
      os_family: str = "windows",
  ) -> list[str]:
    """Builds the verified command vector for `launch_app`."""
    raw_mode = mode.strip().lower()
    if raw_mode in ("headless", "batch"):
      mode_norm = "headless"
    elif raw_mode in ("gui", "gui_session1"):
      mode_norm = "gui"
    else:
      raise AppRegistryError(
          code="INVALID_MODE",
          message=(
              f"Unsupported launch mode {mode!r}; expected 'headless',"
              " 'batch', 'gui', or 'gui_session1'."
          ),
      )

    if mode_norm == "gui":
      if spec.gui_exe_rel is None and "gui" not in spec.modes:
        raise AppRegistryError(
            code="HEADLESS_ONLY_APP",
            message=(
                f"{spec.name!r} is a command-line batch solver/runtime without"
                " a standalone desktop GUI. Use `mode='headless'` or"
                " `run_app_script`."
            ),
        )
      exe_path = spec.resolve_exe_for_os(
          install_root, mode="gui", os_family=os_family
      )
      assert exe_path is not None
      expanded_gui_args = [
          arg.replace("{install_root}", install_root.rstrip("\\/"))
          for arg in spec.gui_args
      ]
      return [exe_path, *expanded_gui_args, *extra_args]

    if spec.gui_only or not spec.batch_capable or not spec.batch_exe_rel:
      raise AppRegistryError(
          code="GUI_ONLY_APP",
          message=(
              f"{spec.name!r} ({spec.exe_rel}) is a GUI-only desktop utility"
              " that ignores headless batch flags. Launch it with"
              " `launch_app(..., mode='gui')` and inspect via"
              " `capture_app_window`."
          ),
      )

    exe_path = spec.resolve_exe_for_os(
        install_root, mode="headless", os_family=os_family
    )
    assert exe_path is not None
    if extra_args:
      return [exe_path, *extra_args]
    return [exe_path, *spec.headless_probe_flags]

  def build_script_command(
      self,
      spec: AppSpec,
      install_root: str,
      script_path: str,
      *,
      language: str = "python",
      ael_runner_path: str | None = None,
      extra_args: Sequence[str] = (),
      os_family: str = "windows",
  ) -> list[str]:
    """Builds the verified headless command vector for `run_app_script`."""
    if spec.gui_only or not spec.batch_capable or not spec.batch_exe_rel:
      raise AppRegistryError(
          code="GUI_ONLY_APP",
          message=(
              f"{spec.name!r} ({spec.exe_rel}) is GUI-only and does not execute"
              " headless scripts. Use `launch_app(..., mode='gui')` or use"
              " `recommend_control_path` to pick a batch solver."
          ),
      )

    lang = language.strip().lower()
    if lang == "py":
      lang = "python"
    elif lang in ("ckt", "spice"):
      lang = "netlist"
    if lang not in VALID_SCRIPT_LANGUAGES:
      raise AppRegistryError(
          code="INVALID_SCRIPT_LANGUAGE",
          message=(
              f"Unsupported script language {language!r}; expected one of"
              f" {sorted(VALID_SCRIPT_LANGUAGES)}."
          ),
      )
    if lang not in spec.script_languages:
      raise AppRegistryError(
          code="UNSUPPORTED_SCRIPT_LANGUAGE",
          message=(
              f"{spec.name!r} supports script languages"
              f" {list(spec.script_languages)}, not {lang!r}."
          ),
      )

    if lang == "ael":
      py_exe = self.bundled_python_exe(install_root, os_family=os_family)
      if ael_runner_path:
        return [py_exe, ael_runner_path, script_path, *extra_args]
      return [py_exe, script_path, *extra_args]

    batch_exe = spec.resolve_exe_for_os(
        install_root, mode="headless", os_family=os_family
    )
    assert batch_exe is not None

    if lang == "cli":
      if extra_args:
        return [batch_exe, *extra_args]
      return [batch_exe, *spec.headless_probe_flags]

    # python or netlist: hpeesofsim omits '-r' so '.ds' dataset output is saved.
    return [batch_exe, script_path, *extra_args]
