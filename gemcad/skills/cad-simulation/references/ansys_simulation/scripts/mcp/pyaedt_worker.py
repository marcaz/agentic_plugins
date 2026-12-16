"""External PyAEDT / PyEDB worker process with OS-level FD-1 isolation.

At startup in CLI mode, duplicates file descriptor 1 to a private protocol
stream and redirects FD 1 (`os.dup2(2, 1)`) and `sys.stdout` to `stderr` so
native C/C++, Mono, gRPC, and PyAEDT/PyEDB banners can never corrupt the
newline-delimited JSON protocol pipe.
"""

from __future__ import annotations

from collections.abc import Callable
import os
import pathlib
import sys
from typing import Any, TYPE_CHECKING, TextIO

os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
sys.dont_write_bytecode = True


def _sanitize_standalone_sys_path() -> None:
  """Removes CWD / repo-root entries that could shadow stdlib modules."""
  script_dir = str(pathlib.Path(__file__).resolve().parent)
  cleaned: list[str] = []
  for entry in sys.path:
    if not entry:
      continue
    cleaned.append(entry)
  if script_dir not in cleaned:
    cleaned.insert(0, script_dir)
  sys.path[:] = cleaned


if __name__ == "__main__":
  _sanitize_standalone_sys_path()

if not TYPE_CHECKING and "close_watcher" not in globals():
  import close_watcher  # pylint: disable=g-import-not-at-top
  import pyaedt_backend  # pylint: disable=g-import-not-at-top
  import worker_protocol  # pylint: disable=g-import-not-at-top


def isolate_protocol_stdout() -> TextIO:
  """Saves original FD 1 for JSON frames and redirects FD 1 -> FD 2 (stderr)."""
  sys.stdout.flush()
  sys.stderr.flush()
  protocol_fd = os.dup(1)
  os.dup2(2, 1)
  sys.stdout = sys.stderr
  return os.fdopen(
      protocol_fd, "w", encoding="utf-8", errors="replace", buffering=1
  )


def run_request_line(
    payload: str,
    *,
    backend_factory: Callable[[], Any] = pyaedt_backend.PyAedtBackend,
) -> tuple[worker_protocol.WorkerResponse, int]:
  """Parses and executes one JSON request line against `backend_factory()`."""
  request_id = "unknown"
  try:
    request = worker_protocol.WorkerRequest.from_json(payload.strip())
    request_id = request.request_id
  except worker_protocol.WorkerProtocolError as exc:
    return (
        worker_protocol.WorkerResponse.failure(
            request_id, "invalid_request", str(exc)
        ),
        2,
    )

  try:
    backend = backend_factory()
    result = backend.execute(request.target, request.command, request.arguments)
    return worker_protocol.WorkerResponse.success(request.request_id, result), 0
  except pyaedt_backend.BackendCommandError as exc:
    msg = str(exc)
    code = (
        "guard_blocked"
        if msg.startswith("GUARD_BLOCKED:")
        else "invalid_command"
    )
    return (
        worker_protocol.WorkerResponse.failure(request.request_id, code, msg),
        1,
    )
  except ImportError as exc:
    return (
        worker_protocol.WorkerResponse.failure(
            request.request_id,
            "missing_dependency",
            f"{type(exc).__name__}: {exc}",
        ),
        1,
    )
  except Exception as exc:  # pylint: disable=broad-exception-caught
    return (
        worker_protocol.WorkerResponse.failure(
            request.request_id, "backend_error", str(exc)
        ),
        1,
    )


def handle_close_intent(
    backend: Any,
    reason: str,
    *,
    exit_fn: Callable[[int], Any] = os._exit,
) -> None:
  """Closes AEDT cleanly when the local user closes the Desktop window."""
  sys.stderr.write(f"AEDT local close intent detected: {reason}\n")
  try:
    backend.close_for_user_request()
  finally:
    sys.stderr.flush()
    exit_fn(0)


def run_stream(
    input_stream: Any,
    output_stream: Any,
    *,
    backend_factory: Callable[[], Any] = pyaedt_backend.PyAedtBackend,
) -> int:
  """Runs the persistent `--serve` request loop over `input_stream`."""
  backend = backend_factory()
  watcher = close_watcher.AedtCloseWatcher(
      session_pid=lambda: getattr(backend, "session_pid", None),
      is_local_target=lambda: bool(getattr(backend, "is_local_session", False)),
      on_close_intent=lambda reason: handle_close_intent(backend, reason),
  )
  watcher.start()
  released = False
  try:
    for payload in input_stream:
      if not payload.strip():
        continue
      try:
        request = worker_protocol.WorkerRequest.from_json(payload.strip())
      except worker_protocol.WorkerProtocolError as exc:
        response = worker_protocol.WorkerResponse.failure(
            "unknown", "invalid_request", str(exc)
        )
      else:
        if request.command == "release_connection":
          try:
            released = bool(backend.release())
            response = worker_protocol.WorkerResponse.success(
                request.request_id,
                {"released": released},
            )
          except Exception as exc:  # pylint: disable=broad-exception-caught
            response = worker_protocol.WorkerResponse.failure(
                request.request_id,
                "backend_error",
                str(exc),
            )
          output_stream.write(response.to_json() + "\n")
          output_stream.flush()
          return 0

        response, _ = run_request_line(
            payload,
            backend_factory=lambda: backend,
        )

      output_stream.write(response.to_json() + "\n")
      output_stream.flush()
    return 0
  finally:
    watcher.stop()
    if not released:
      try:
        backend.release()
      except Exception as exc:  # pylint: disable=broad-exception-caught
        sys.stderr.write(f"AEDT broker release failed: {exc}\n")


def run_oneshot(
    input_stream: Any,
    output_stream: Any,
    *,
    backend_factory: Callable[[], Any] = pyaedt_backend.PyAedtBackend,
) -> int:
  """Executes a single JSON request from `input_stream` and writes one frame."""
  payload = input_stream.read()
  response, exit_code = run_request_line(
      payload, backend_factory=backend_factory
  )
  output_stream.write(response.to_json() + "\n")
  output_stream.flush()
  return exit_code


def exit_without_pyaedt_cleanup(
    exit_code: int,
    *,
    exit_fn: Callable[[int], Any] = os._exit,
) -> None:
  """Exits without triggering PyAEDT's process-exit close hooks."""
  sys.stdout.flush()
  sys.stderr.flush()
  exit_fn(exit_code)


def main(argv: list[str] | None = None) -> int:
  """CLI entrypoint isolating FD 1 before loading or calling PyAEDT/PyEDB."""
  args = list(sys.argv[1:] if argv is None else argv)
  protocol_out = isolate_protocol_stdout()
  try:
    if "--serve" in args:
      return run_stream(sys.stdin, protocol_out)
    return run_oneshot(sys.stdin, protocol_out)
  finally:
    try:
      protocol_out.flush()
      protocol_out.close()
    except OSError:
      pass


if __name__ == "__main__":
  _code = main()
  if "--serve" in sys.argv[1:] or "--oneshot" in sys.argv[1:]:
    raise SystemExit(_code)
  exit_without_pyaedt_cleanup(_code)
