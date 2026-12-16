"""Shared OpenCASCADE binary `.brep` cache and adaptive tight-bbox helpers.

Eliminates redundant ASCII STEP re-parsing across `model_db`, `step_checker`,
and `visual_diff` by caching parsed `TopoDS_Shape` compounds and XCAF solid
names in a bounded, atomically written binary `.brep` cache keyed by
`(realpath, size, mtime_ns)`.

Also provides an adaptive `BRepBndLib.AddOptimal_s` bounding-box helper that
uses exact analytical bounds for standard solids (<= 200 faces) and switches to
coarse-triangulated `AddOptimal_s(..., True, False)` for high-face-count curved
NURBS solids (> 200 faces) so bounds remain tight without analytical extrema
CPU blowups.
"""

from __future__ import annotations

import hashlib
import os

import script_loader

SHARED_BREP_CACHE_SUBDIR = os.path.join("gemcad", "step_check_brep")
DENSE_NURBS_FACE_THRESHOLD = 200
DEFAULT_BREP_CACHE_MAX_ENTRIES = 64
DEFAULT_BREP_CACHE_MAX_BYTES = 512 * 1024 * 1024
DEFAULT_DENSE_BBOX_DEFLECTION_MM = 0.25


def default_brep_cache_dir() -> str:
  """Returns the shared `.brep` cache directory (overridable via env var)."""
  override = str(os.environ.get("GEMCAD_BREP_CACHE_DIR") or "").strip()
  if override:
    return os.path.abspath(os.path.expanduser(override))
  return os.path.join(os.path.expanduser("~/.cache"), SHARED_BREP_CACHE_SUBDIR)


def compute_step_cache_key(step_path: str) -> str:
  """Computes a stable 24-hex cache key from `(realpath, size, mtime_ns)`."""
  resolved = os.path.realpath(step_path)
  st_info = os.stat(resolved)
  raw = f"{resolved}|{st_info.st_size}|{st_info.st_mtime_ns}".encode("utf-8")
  return hashlib.sha256(raw).hexdigest()[:24]


def evict_brep_cache(
    cache_dir: str,
    *,
    max_entries: int = DEFAULT_BREP_CACHE_MAX_ENTRIES,
    max_bytes: int = DEFAULT_BREP_CACHE_MAX_BYTES,
) -> int:
  """Evicts oldest `.brep`/`.json` cache pairs beyond count or byte limits."""
  if not cache_dir or not os.path.isdir(cache_dir):
    return 0
  entries: list[tuple[float, int, str]] = []
  try:
    names = os.listdir(cache_dir)
  except OSError:
    return 0
  for fname in names:
    if not fname.endswith(".brep"):
      continue
    stem = fname[:-5]
    brep_p = os.path.join(cache_dir, fname)
    meta_p = os.path.join(cache_dir, f"{stem}.json")
    try:
      st_b = os.stat(brep_p)
      sz = int(st_b.st_size)
      if os.path.isfile(meta_p):
        sz += int(os.stat(meta_p).st_size)
      entries.append((float(st_b.st_mtime), sz, stem))
    except OSError:
      continue
  entries.sort(key=lambda item: item[0])
  total_bytes = sum(item[1] for item in entries)
  evicted = 0
  while entries and (
      len(entries) > max(1, int(max_entries))
      or total_bytes > max(1024, int(max_bytes))
  ):
    _, sz, stem = entries.pop(0)
    total_bytes -= sz
    for ext in (".brep", ".json"):
      try:
        os.remove(os.path.join(cache_dir, f"{stem}{ext}"))
      except OSError:
        pass
    evicted += 1
  return evicted


# Self-contained OpenCASCADE Python snippet executed inside OCP venv subprocesses
# by `model_db.py`, `step_checker.py`, and `cad_checks/visual_diff.py`.
# Loaded from standalone `occt_cache_runtime.py` so formatting and linting
# apply directly to the runtime source.
OCCT_CACHE_AND_BBOX_HELPERS_SRC: str = script_loader.load_script_source(
    "occt_cache_runtime.py",
    subdir="cad_checks",
    anchor_file=__file__,
)
