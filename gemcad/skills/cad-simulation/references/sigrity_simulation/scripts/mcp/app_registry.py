"""Application registry and batch CLI builder for the 26 Sigrity Start Menu apps.

Loads and validates `references/sigrity_apps.json`, resolves aliases across
keys, shortcut titles, and executable names, constructs GUI and headless batch
`argv` vectors across both Sigrity CLI families (`classic_sigrity` and
`cli11_workbench`) plus console companions, and prepares clean Tcl exit footers.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import dataclasses
import json
import os
import pathlib
import re
import shlex
from typing import Any


VALID_CATEGORIES: frozenset[str] = frozenset({
    "PI",
    "SI_EM",
    "Thermal",
    "Package_IC",
    "Layout_AMM_Suite",
    "Translators_Generators",
})

CATEGORY_ALIASES: dict[str, str] = {
    "pi": "PI",
    "power_integrity": "PI",
    "si_em": "SI_EM",
    "si": "SI_EM",
    "em": "SI_EM",
    "thermal": "Thermal",
    "celsius": "Thermal",
    "package_ic": "Package_IC",
    "package": "Package_IC",
    "ic": "Package_IC",
    "layout_amm_suite": "Layout_AMM_Suite",
    "layout_amm": "Layout_AMM_Suite",
    "layout": "Layout_AMM_Suite",
    "amm": "Layout_AMM_Suite",
    "translators_generators": "Translators_Generators",
    "translators": "Translators_Generators",
    "translator": "Translators_Generators",
}

VALID_CLI_FAMILIES: frozenset[str] = frozenset({
    "classic_sigrity",
    "cli11_workbench",
    "classic_sigrity_companion",
    "translator_con",
    "cda_assistant",
    "commander_json",
    "gui_only",
})

LANGUAGE_ALIASES: dict[str, str] = {
    "tcl": "tcl",
    "py": "python",
    "python": "python",
    "cli": "cli",
    "json": "json",
}

MODE_ALIASES: dict[str, str] = {
    "gui": "gui",
    "gui_session1": "gui",
    "interactive": "gui",
    "headless": "headless",
    "batch": "headless",
    "noui": "headless",
}

_WAIT_ENABLED_CLASSIC_KEYS: frozenset[str] = frozenset({
    "powerdc",
    "powersi",
    "clarity_3d_layout",
    "layout_workbench",
    "xtractim",
})

_REGISTRY_CACHE: dict[str, AppRegistry] = {}


class AppRegistryError(Exception):  # pylint: disable=g-bad-exception-name
  """Raised when an application lookup, mode, or language check fails."""

  def __init__(self, code: str, message: str) -> None:
    super().__init__(message)
    self.code = code
    self.message = message


def resolve_skill_dir() -> pathlib.Path:
  """Resolves the `sigrity_simulation` skill root (script or test runfiles)."""
  here_abs = pathlib.Path(__file__).resolve()
  cand_abs = here_abs.parents[2]
  candidates = [cand_abs]
  for cand in candidates:
    if (cand / "references" / "sigrity_apps.json").is_file():
      return cand
    if (cand / "scripts" / "query_sigrity_api.py").is_file():
      return cand
  return cand_abs


def _normalize_lookup_token(raw: str) -> str:
  cleaned = raw.strip().lower().replace("/", "\\")
  if cleaned.endswith(".exe"):
    cleaned = cleaned[:-4]
  return re.sub(r"[\s_\-]+", "", cleaned)


def _join_install_exe(
    install_root: str, exe_rel: str, *, os_kind: str = "windows"
) -> str:
  """Joins `install_root` and `exe_rel` using host-native path separators."""
  if os_kind == "linux":
    rel_posix = exe_rel.replace("\\", "/").lstrip("/")
    if rel_posix.lower().endswith(".exe"):
      rel_posix = rel_posix[:-4]
    root_clean = install_root.rstrip("/")
    return f"{root_clean}/{rel_posix}" if root_clean else rel_posix

  rel_win = exe_rel.replace("/", "\\").lstrip("\\")
  root_win = install_root.rstrip("\\/")
  return f"{root_win}\\{rel_win}" if root_win else rel_win


@dataclasses.dataclass(frozen=True)
class AppSpec:
  """Immutable specification for one Sigrity Start Menu application."""

  index: int
  key: str
  name: str
  display_name: str
  slug: str
  shortcut_name: str
  shortcut_rel_path: str
  aliases: tuple[str, ...]
  category: str
  exe_rel: str
  gui_exe_rel: str
  batch_exe_rel: str | None
  console_companion_exe_rel: str | None
  cli_family: str
  modes: tuple[str, ...]
  batch_capable: bool
  gui_only: bool
  gui_args: tuple[str, ...]
  working_batch_form: str | None
  batch_flags: tuple[str, ...]
  batch_argv_template: tuple[str, ...]
  license_flag: str | None
  license_suite: str | None
  script_languages: tuple[str, ...]
  exit_command_tcl: str | None
  gui_window_title: str
  verify_level: str
  expected_levels: tuple[str, ...]
  notes: str

  def to_dict(self) -> dict[str, Any]:
    """Serializes the app specification to a JSON-compatible dictionary."""
    return {
        "index": self.index,
        "key": self.key,
        "name": self.name,
        "display_name": self.display_name,
        "slug": self.slug,
        "shortcut_name": self.shortcut_name,
        "shortcut_rel_path": self.shortcut_rel_path,
        "aliases": list(self.aliases),
        "category": self.category,
        "group": self.category,
        "exe_rel": self.exe_rel,
        "gui_exe_rel": self.gui_exe_rel,
        "batch_exe_rel": self.batch_exe_rel,
        "console_companion_exe_rel": self.console_companion_exe_rel,
        "cli_family": self.cli_family,
        "modes": list(self.modes),
        "batch_capable": self.batch_capable,
        "gui_only": self.gui_only,
        "gui_args": list(self.gui_args),
        "working_batch_form": self.working_batch_form,
        "batch_flags": list(self.batch_flags),
        "batch_argv_template": list(self.batch_argv_template),
        "license_flag": self.license_flag,
        "license_suite": self.license_suite,
        "script_languages": list(self.script_languages),
        "exit_command": self.exit_command_tcl,
        "exit_command_tcl": self.exit_command_tcl,
        "gui_window_title": self.gui_window_title,
        "verify_level": self.verify_level,
        "expected_levels": list(self.expected_levels),
        "notes": self.notes,
    }


def _parse_app_spec(raw: Mapping[str, Any]) -> AppSpec:
  """Validates and parses one raw JSON dict into an `AppSpec`."""
  key = str(raw["key"]).strip()
  name = str(raw["name"]).strip()
  category = str(raw["category"]).strip()
  cli_family = str(raw["cli_family"]).strip()
  if not key or not name:
    raise ValueError(f"App entry missing key or name: {raw!r}")
  if category not in VALID_CATEGORIES:
    raise ValueError(f"App {key!r} has invalid category {category!r}")
  if cli_family not in VALID_CLI_FAMILIES:
    raise ValueError(f"App {key!r} has invalid cli_family {cli_family!r}")

  batch_capable = bool(raw["batch_capable"])
  gui_only = bool(raw.get("gui_only", not batch_capable))
  if gui_only == batch_capable:
    raise ValueError(
        f"App {key!r} has inconsistent batch_capable={batch_capable} vs"
        f" gui_only={gui_only}"
    )

  exe_rel = str(raw["exe_rel"]).strip()
  gui_exe_rel = str(raw.get("gui_exe_rel") or exe_rel).strip()
  batch_exe_raw = raw.get("batch_exe_rel")
  if batch_exe_raw is None and batch_capable:
    batch_exe_raw = raw.get("console_companion_exe_rel") or exe_rel
  batch_exe_rel = str(batch_exe_raw).strip() if batch_exe_raw else None
  comp_raw = raw.get("console_companion_exe_rel")
  comp_rel = str(comp_raw).strip() if comp_raw else None

  lic_flag = (
      str(raw["license_flag"]).strip() if raw.get("license_flag") else None
  )
  lic_suite = (
      str(raw["license_suite"]).strip() if raw.get("license_suite") else None
  )
  exit_cmd = raw.get("exit_command_tcl") or raw.get("exit_command")
  exit_cmd_str = str(exit_cmd).strip() if exit_cmd else None

  return AppSpec(
      index=int(raw["index"]),
      key=key,
      name=name,
      display_name=str(raw.get("display_name") or name).strip(),
      slug=str(raw["slug"]).strip(),
      shortcut_name=str(raw.get("shortcut_name") or name).strip(),
      shortcut_rel_path=str(raw.get("shortcut_rel_path") or "").strip(),
      aliases=tuple(str(a) for a in raw.get("aliases", ())),
      category=category,
      exe_rel=exe_rel,
      gui_exe_rel=gui_exe_rel,
      batch_exe_rel=batch_exe_rel,
      console_companion_exe_rel=comp_rel,
      cli_family=cli_family,
      modes=tuple(str(m) for m in raw.get("modes", ("gui",))),
      batch_capable=batch_capable,
      gui_only=gui_only,
      gui_args=tuple(str(a) for a in raw.get("gui_args", ())),
      working_batch_form=(
          str(raw["working_batch_form"])
          if raw.get("working_batch_form")
          else None
      ),
      batch_flags=tuple(str(f) for f in raw.get("batch_flags", ())),
      batch_argv_template=tuple(
          str(t) for t in raw.get("batch_argv_template", ())
      ),
      license_flag=lic_flag,
      license_suite=lic_suite,
      script_languages=tuple(
          str(lang) for lang in raw.get("script_languages", ())
      ),
      exit_command_tcl=exit_cmd_str,
      gui_window_title=str(raw.get("gui_window_title") or name).strip(),
      verify_level=str(raw.get("verify_level") or "L1+L3").strip(),
      expected_levels=tuple(str(lv) for lv in raw.get("expected_levels", ())),
      notes=str(raw.get("notes") or "").strip(),
  )


class AppRegistry:
  """Validated 26-app Sigrity registry with lookup and CLI argv builders."""

  def __init__(
      self, apps: Sequence[AppSpec], metadata: Mapping[str, Any]
  ) -> None:
    self.apps: tuple[AppSpec, ...] = tuple(apps)
    self.metadata: dict[str, Any] = dict(metadata)
    self._by_token: dict[str, AppSpec] = {}
    for app in self.apps:
      tokens = [
          app.key,
          app.name,
          app.display_name,
          app.slug,
          app.shortcut_name,
          app.exe_rel,
          app.gui_exe_rel,
          os.path.basename(app.exe_rel.replace("\\", "/")),
          *app.aliases,
      ]
      if app.console_companion_exe_rel:
        tokens.append(app.console_companion_exe_rel)
        tokens.append(
            os.path.basename(app.console_companion_exe_rel.replace("\\", "/"))
        )
      for tok in tokens:
        norm = _normalize_lookup_token(tok)
        if norm and norm not in self._by_token:
          self._by_token[norm] = app

  def resolve(self, app_query: str) -> AppSpec:
    """Resolves `app_query` to an `AppSpec` or raises `AppRegistryError`."""
    if not isinstance(app_query, str) or not app_query.strip():
      raise AppRegistryError(
          "INVALID_ARGUMENT", "app must be a non-empty application name or key."
      )
    norm = _normalize_lookup_token(app_query)
    found = self._by_token.get(norm)
    if found is None:
      sample = ", ".join(a.name for a in self.apps[:8])
      raise AppRegistryError(
          "UNKNOWN_APP",
          f"Unknown Sigrity application {app_query!r}. Call list_apps to view"
          f" all {len(self.apps)} registered apps (e.g. {sample}).",
      )
    return found

  def filter_apps(
      self,
      *,
      category: str = "",
      batch_capable: bool | None = None,
      cli_family: str = "",
      mode: str = "",
      language: str = "",
  ) -> list[AppSpec]:
    """Filters registered applications across category, capability, and CLI family."""
    cat_norm = ""
    if category.strip():
      key = re.sub(r"[\s\-]+", "_", category.strip().lower())
      cat_norm = CATEGORY_ALIASES.get(key, category.strip())
      if cat_norm not in VALID_CATEGORIES:
        valid = ", ".join(sorted(VALID_CATEGORIES))
        raise AppRegistryError(
            "INVALID_ARGUMENT",
            f"Unknown category {category!r}; choose from: {valid}.",
        )

    fam_norm = cli_family.strip()
    if fam_norm and fam_norm not in VALID_CLI_FAMILIES:
      valid_fam = ", ".join(sorted(VALID_CLI_FAMILIES))
      raise AppRegistryError(
          "INVALID_ARGUMENT",
          f"Unknown cli_family {cli_family!r}; choose from: {valid_fam}.",
      )

    mode_norm = ""
    if mode.strip():
      m_key = mode.strip().lower()
      if m_key not in MODE_ALIASES:
        raise AppRegistryError(
            "INVALID_ARGUMENT",
            f"Unknown mode {mode!r}; choose from: gui, gui_session1, headless,"
            " batch.",
        )
      mode_norm = MODE_ALIASES[m_key]

    lang_norm = ""
    if language.strip():
      l_key = language.strip().lower()
      if l_key not in LANGUAGE_ALIASES:
        raise AppRegistryError(
            "INVALID_ARGUMENT",
            f"Unknown language {language!r}; choose from: tcl, python, py,"
            " cli, json.",
        )
      lang_norm = LANGUAGE_ALIASES[l_key]

    matched: list[AppSpec] = []
    for app in self.apps:
      if cat_norm and app.category != cat_norm:
        continue
      if batch_capable is not None and app.batch_capable is not batch_capable:
        continue
      if fam_norm and app.cli_family != fam_norm:
        continue
      if mode_norm and mode_norm not in app.modes:
        continue
      if lang_norm and lang_norm not in app.script_languages:
        continue
      matched.append(app)
    return matched

  def build_launch_argv(
      self,
      app: AppSpec | str,
      *,
      mode: str = "gui",
      install_root: str = "C:\\Cadence\\Sigrity",
      os_kind: str = "windows",
      extra_args: Sequence[str] = (),
  ) -> tuple[AppSpec, str, list[str]]:
    """Builds `(app_spec, normalized_mode, argv)` for `launch_app`."""
    spec = self.resolve(app) if isinstance(app, str) else app
    m_key = mode.strip().lower() if isinstance(mode, str) else ""
    if m_key not in MODE_ALIASES:
      raise AppRegistryError(
          "INVALID_ARGUMENT",
          f"Unknown launch mode {mode!r}; choose from: gui, gui_session1,"
          " batch, headless.",
      )
    norm_mode = MODE_ALIASES[m_key]

    if norm_mode == "gui":
      exe_path = _join_install_exe(
          install_root, spec.gui_exe_rel, os_kind=os_kind
      )
      argv = [exe_path, *spec.gui_args, *(str(a) for a in extra_args)]
      return spec, norm_mode, argv

    if spec.gui_only or not spec.batch_capable or not spec.batch_exe_rel:
      if spec.key == "powertree":
        hint = (
            " Execute PowerTree Tcl commands inside PowerDC or OptimizePI"
            " instead, or launch with mode='gui'."
        )
      else:
        hint = " Launch with mode='gui' for Session 1 window inspection."
      raise AppRegistryError(
          "GUI_ONLY_APP",
          f"{spec.name} ({spec.exe_rel}) is GUI-only and has no standalone"
          f" headless batch mode.{hint}",
      )

    exe_path = _join_install_exe(
        install_root, spec.batch_exe_rel, os_kind=os_kind
    )
    if extra_args:
      return spec, norm_mode, [exe_path, *(str(a) for a in extra_args)]

    if spec.cli_family == "cli11_workbench":
      return spec, norm_mode, [exe_path, "-v"]
    if spec.cli_family == "cda_assistant":
      return spec, norm_mode, [exe_path, "-version"]
    if spec.key == "t2b":
      return spec, norm_mode, [exe_path, "-v"]
    if spec.key == "xcitepi":
      argv = [exe_path, "-b"]
      if spec.license_flag:
        argv.append(spec.license_flag)
      return spec, norm_mode, argv
    if spec.cli_family in ("translator_con", "classic_sigrity_companion"):
      return spec, norm_mode, [exe_path, "-b"]
    if spec.cli_family == "commander_json":
      return spec, norm_mode, [exe_path, "-jsonlog"]

    # Classic Sigrity headless launch
    argv = [exe_path, "-noui", "-b"]
    if spec.license_flag and spec.key != "clarity_3d_layout":
      argv.append(spec.license_flag)
    if spec.key in _WAIT_ENABLED_CLASSIC_KEYS:
      argv.append("-wait:1")
    return spec, norm_mode, argv

  def prepare_script_and_argv(
      self,
      app: AppSpec | str,
      *,
      script: str,
      language: str = "tcl",
      script_path: str,
      install_root: str = "C:\\Cadence\\Sigrity",
      os_kind: str = "windows",
      cli_args: Sequence[str] = (),
      input_files: Sequence[str] = (),
      work_dir: str = "",
      auto_append_exit: bool = True,
  ) -> tuple[AppSpec, str, str, list[str], list[str]]:
    """Builds `(spec, norm_lang, prepared_script, argv, warnings)` for `run_app_script`."""
    spec = self.resolve(app) if isinstance(app, str) else app
    if spec.gui_only or not spec.batch_capable:
      hint = (
          " Run PowerTree Tcl commands via PowerDC or OptimizePI."
          if spec.key == "powertree"
          else " Use launch_app(mode='gui') instead."
      )
      raise AppRegistryError(
          "GUI_ONLY_APP",
          f"{spec.name} is GUI-only and cannot execute batch scripts.{hint}",
      )

    l_key = language.strip().lower() if isinstance(language, str) else ""
    if l_key not in LANGUAGE_ALIASES:
      raise AppRegistryError(
          "INVALID_ARGUMENT",
          f"Unknown script language {language!r}; choose from: tcl, python, py,"
          " cli, json.",
      )
    norm_lang = LANGUAGE_ALIASES[l_key]
    if norm_lang not in spec.script_languages:
      supported = ", ".join(spec.script_languages) or "none"
      raise AppRegistryError(
          "UNSUPPORTED_LANGUAGE",
          f"{spec.name} does not support language={language!r}; supported"
          f" languages: {supported}.",
      )

    warnings: list[str] = []
    prepared = script
    if norm_lang == "tcl" and spec.exit_command_tcl:
      req_exit = spec.exit_command_tcl
      if req_exit == "sigrity::exit":
        prepared = re.sub(
            r"(?m)^([ \t]*)sigrity::exit[ \t]*$",
            r"\1sigrity::exit -n",
            prepared,
        )
      if auto_append_exit:
        if (
            req_exit == "sigrity::close exe"
            and "sigrity::exit" in prepared
            and "sigrity::close exe" not in prepared
        ):
          warnings.append(
              f"{spec.name} uses the CLI11 workbench exit command"
              " 'sigrity::close exe'; appending 'sigrity::close exe'."
          )
        if req_exit not in prepared:
          sep = "" if (not prepared or prepared.endswith("\n")) else "\n"
          append_cmd = (
              "sigrity::exit -n" if req_exit == "sigrity::exit" else req_exit
          )
          prepared = f"{prepared}{sep}{append_cmd}\n"

    extra = [str(a) for a in cli_args]

    def _tokenize_cli_line(line: str) -> list[str]:
      try:
        raw_tokens = shlex.split(line, posix=False)
      except ValueError:
        raw_tokens = line.split()
      out_tokens: list[str] = []
      for tok in raw_tokens:
        if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
          tok = tok[1:-1]
        if tok:
          out_tokens.append(tok)
      return out_tokens

    def _join_workdir_path(base_dir: str, rel_name: str) -> str:
      if not base_dir.strip():
        return rel_name
      if os_kind == "linux":
        return f"{base_dir.rstrip('/')}/{rel_name.lstrip('/')}"
      return f"{base_dir.rstrip('\\/')}\\{rel_name.lstrip('\\/')}"

    staged_amm_by_base: dict[str, str] = {}
    staged_amm_posix_paths: list[str] = []
    has_staged_spreadsheet = False
    for src in input_files:
      base = os.path.basename(str(src).replace("\\", "/"))
      if not base:
        continue
      base_low = base.lower()
      if base_low.endswith((".xls", ".xlsx")):
        has_staged_spreadsheet = True
      elif base_low.endswith(".amm"):
        staged_posix = _join_workdir_path(work_dir, base).replace("\\", "/")
        staged_amm_by_base[base_low] = staged_posix
        staged_amm_posix_paths.append(staged_posix)

    def _build_amm_inspect_tcl(staged_amm_posix: str) -> str:
      return (
          f"sigrity::open ammLibrary {{{staged_amm_posix}}} -e\n"
          "set total 0\n"
          "foreach mtype {IC capacitor inductor resistor VRM connector"
          " package} {\n"
          '  set hits [sigrity::amm::search "modelType = $mtype"]\n'
          "  set cnt [llength $hits]\n"
          '  puts "AMM_MODEL_TYPE: $mtype count=$cnt"\n'
          "  incr total $cnt\n"
          "}\n"
          'puts "AMM_TOTAL_MODELS: $total"\n'
          "sigrity::exit -n\n"
      )

    def _rewrite_staged_amm_braces(match: re.Match[str]) -> str:
      inner = match.group(1).strip()
      if ":" in inner or inner.startswith(("/", "\\")):
        return match.group(0)
      base_low = os.path.basename(inner.replace("\\", "/")).lower()
      if base_low in staged_amm_by_base:
        return "{" + staged_amm_by_base[base_low] + "}"
      return match.group(0)

    def _extract_cli_tokens() -> list[str]:
      tokens: list[str] = []
      for raw_line in script.splitlines():
        cleaned = raw_line.split("#", 1)[0].strip()
        if cleaned:
          tokens.extend(_tokenize_cli_line(cleaned))
      if extra:
        tokens.extend(extra)
      return tokens

    def _resolve_companion_cli_tokens(raw_tokens: Sequence[str]) -> list[str]:
      staged_by_base: dict[str, str] = {}
      staged_xls_paths: list[str] = []
      for src in input_files:
        base = os.path.basename(str(src).replace("\\", "/"))
        if not base:
          continue
        staged_path = _join_workdir_path(work_dir, base)
        staged_by_base[base.lower()] = staged_path
        if base.lower().endswith((".xls", ".xlsx")):
          staged_xls_paths.append(staged_path)

      def _resolve_source_arg(raw_val: str) -> str:
        val = raw_val.strip().strip("\"'")
        base_low = os.path.basename(val.replace("\\", "/")).lower()
        if base_low and base_low in staged_by_base:
          return staged_by_base[base_low]
        if (
            work_dir.strip()
            and val
            and not val.startswith(("-", "/", "\\"))
            and ":" not in val
        ):
          return _join_workdir_path(work_dir, val)
        return val

      resolved: list[str] = []
      has_source_file = False
      idx = 0
      while idx < len(raw_tokens):
        tok = str(raw_tokens[idx])
        low_tok = tok.lower()
        if low_tok == "-sourcefile" and idx + 1 < len(raw_tokens):
          has_source_file = True
          resolved.append("-SourceFile")
          resolved.append(_resolve_source_arg(str(raw_tokens[idx + 1])))
          idx += 2
          continue
        if low_tok.startswith("-sourcefile="):
          has_source_file = True
          rhs = tok.split("=", 1)[1]
          resolved.append("-SourceFile")
          resolved.append(_resolve_source_arg(rhs))
          idx += 1
          continue
        resolved.append(tok)
        idx += 1

      if spec.key == "amm" and not has_source_file and staged_xls_paths:
        resolved.extend(["-SourceFile", staged_xls_paths[0]])
      return resolved

    if spec.cli_family == "cli11_workbench":
      exe_path = _join_install_exe(
          install_root, spec.batch_exe_rel or spec.exe_rel, os_kind=os_kind
      )
      if norm_lang == "cli":
        cli_tokens = _extract_cli_tokens()
        if not cli_tokens:
          cli_tokens = ["-v"]
        return spec, norm_lang, prepared, [exe_path, *cli_tokens], warnings
      lang_token = "py" if norm_lang == "python" else "tcl"
      argv = [exe_path, "-b", "-n", lang_token, script_path, *extra]
      return spec, norm_lang, prepared, argv, warnings

    if spec.cli_family == "commander_json":
      exe_path = _join_install_exe(
          install_root, spec.batch_exe_rel or spec.exe_rel, os_kind=os_kind
      )
      if norm_lang == "cli":
        cli_tokens = _extract_cli_tokens()
        return spec, norm_lang, prepared, [exe_path, *cli_tokens], warnings
      return (
          spec,
          norm_lang,
          prepared,
          [exe_path, "-jsonlog", script_path, *extra],
          warnings,
      )

    if spec.cli_family in (
        "translator_con",
        "classic_sigrity_companion",
        "cda_assistant",
    ):
      exe_path = _join_install_exe(
          install_root, spec.batch_exe_rel or spec.exe_rel, os_kind=os_kind
      )
      if norm_lang == "cli":
        raw_cli = _extract_cli_tokens()
        has_cli_spreadsheet = any(
            t.lower().endswith((".xls", ".xlsx"))
            or t.lower() == "-sourcefile"
            or t.lower().startswith("-sourcefile=")
            for t in raw_cli
        )
        if (
            spec.key == "amm"
            and staged_amm_posix_paths
            and not has_staged_spreadsheet
            and not has_cli_spreadsheet
        ):
          tcl_sp = (
              f"{script_path[:-9]}.tcl"
              if script_path.endswith(".args.txt")
              else script_path
          )
          pdc_exe = _join_install_exe(
              install_root, "tools\\bin\\PowerDC.exe", os_kind=os_kind
          )
          amm_tcl = _build_amm_inspect_tcl(staged_amm_posix_paths[0])
          return (
              spec,
              "tcl",
              amm_tcl,
              [pdc_exe, "-noui", "-b", "-PSPowerDC", "-wait:1", "-tcl", tcl_sp],
              warnings,
          )
        cli_tokens = _resolve_companion_cli_tokens(raw_cli)
        if spec.cli_family == "cda_assistant":
          base_flags = cli_tokens if cli_tokens else ["-version"]
          return spec, norm_lang, prepared, [exe_path, *base_flags], warnings
        if any(t.lower() == "-b" for t in cli_tokens):
          return spec, norm_lang, prepared, [exe_path, *cli_tokens], warnings
        return (
            spec,
            norm_lang,
            prepared,
            [exe_path, "-b", *cli_tokens],
            warnings,
        )
      if spec.key == "amm" and norm_lang == "tcl":
        pdc_exe = _join_install_exe(
            install_root, "tools\\bin\\PowerDC.exe", os_kind=os_kind
        )
        if not script.strip() and staged_amm_posix_paths:
          amm_tcl = _build_amm_inspect_tcl(staged_amm_posix_paths[0])
        elif staged_amm_by_base:
          amm_tcl = re.sub(
              r"\{([^{}]+\.amm)\}",
              _rewrite_staged_amm_braces,
              prepared,
              flags=re.IGNORECASE,
          )
        else:
          amm_tcl = prepared
        return (
            spec,
            "tcl",
            amm_tcl,
            [
                pdc_exe,
                "-noui",
                "-b",
                "-PSPowerDC",
                "-wait:1",
                "-tcl",
                script_path,
                *extra,
            ],
            warnings,
        )
      # Python script on AMM
      gui_exe = _join_install_exe(
          install_root, spec.gui_exe_rel, os_kind=os_kind
      )
      return (
          spec,
          norm_lang,
          prepared,
          [gui_exe, "-b", "-py", script_path, *extra],
          warnings,
      )

    # Classic Sigrity family (`PowerDC`, `PowerSI`, `Clarity3DLayout`, etc.)
    if norm_lang == "cli":
      exe_path = _join_install_exe(
          install_root, spec.batch_exe_rel or spec.exe_rel, os_kind=os_kind
      )
      cli_tokens = _extract_cli_tokens()
      if not cli_tokens:
        cli_tokens = ["-v"] if spec.key == "t2b" else ["-b"]
      elif spec.key == "broadband_spice" and cli_tokens[0].lower() not in (
          "-b",
          "-v",
          "-h",
          "-help",
      ):
        cli_tokens = ["-b", *cli_tokens]
      return spec, norm_lang, prepared, [exe_path, *cli_tokens], warnings

    if spec.key == "xcitepi" and spec.console_companion_exe_rel:
      exe_path = _join_install_exe(
          install_root, spec.console_companion_exe_rel, os_kind=os_kind
      )
      xc_argv = [exe_path, "-b"]
      if spec.license_flag:
        xc_argv.append(spec.license_flag)
      xc_argv.extend(["-tcl", script_path, *extra])
      return (
          spec,
          norm_lang,
          prepared,
          xc_argv,
          warnings,
      )

    target_exe_rel = (
        spec.gui_exe_rel
        if spec.key == "broadband_spice"
        else (spec.batch_exe_rel or spec.exe_rel)
    )
    exe_path = _join_install_exe(install_root, target_exe_rel, os_kind=os_kind)
    lang_flag = "-py" if norm_lang == "python" else "-tcl"
    argv = [exe_path, "-noui", "-b"]
    if spec.license_flag and spec.key != "clarity_3d_layout":
      argv.append(spec.license_flag)
    if spec.key in _WAIT_ENABLED_CLASSIC_KEYS:
      argv.append("-wait:1")
    argv.extend([lang_flag, script_path, *extra])
    return spec, norm_lang, prepared, argv, warnings


def script_extension_for_language(language: str) -> str:
  """Returns the file extension used when staging `run_app_script` payloads."""
  norm = LANGUAGE_ALIASES.get(
      language.strip().lower(), language.strip().lower()
  )
  if norm == "python":
    return ".py"
  if norm == "json":
    return ".json"
  if norm == "cli":
    return ".args.txt"
  return ".tcl"


def load_registry(
    apps_json_path: str | pathlib.Path | None = None,
) -> AppRegistry:
  """Loads, validates, and caches `references/sigrity_apps.json`."""
  resolved_path = (
      pathlib.Path(apps_json_path)
      if apps_json_path is not None
      else resolve_skill_dir() / "references" / "sigrity_apps.json"
  )
  cache_key = str(resolved_path.resolve())
  cached = _REGISTRY_CACHE.get(cache_key)
  if cached is not None:
    return cached

  if not resolved_path.is_file():
    raise FileNotFoundError(
        f"Missing Sigrity application catalog at {resolved_path}"
    )

  raw = json.loads(resolved_path.read_text(encoding="utf-8"))
  raw_apps = raw.get("apps", ())
  if len(raw_apps) != 26:
    raise ValueError(
        f"Expected 26 Start Menu apps in {resolved_path}, got {len(raw_apps)}."
    )
  specs = [_parse_app_spec(item) for item in raw_apps]
  meta = {k: v for k, v in raw.items() if k != "apps"}
  registry = AppRegistry(specs, meta)
  _REGISTRY_CACHE[cache_key] = registry
  return registry
