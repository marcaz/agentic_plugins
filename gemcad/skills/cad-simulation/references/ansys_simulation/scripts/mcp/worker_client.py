"""External PyAEDT / PyEDB worker process manager with decoupled Python lookup.

Spawns and reuses one persistent `pyaedt_worker.py --serve` subprocess per
explicit `SessionTarget`, plus short-lived `--oneshot` workers for headless
operations like `inspect_edb`. Resolves the worker Python interpreter
independently from the MCP stdio server Python via `install_detect`, removes the
legacy 20 ms extra-line sleep (relying on OS-level FD-1 isolation in
`pyaedt_worker.py`), and terminates only the broker subprocess on timeout so a
running AEDT session is never killed.
"""

from __future__ import annotations

import asyncio
import atexit
from collections.abc import Callable, Mapping
import dataclasses
import os
import pathlib
import queue
import subprocess
import tempfile
import threading
from typing import Any, TYPE_CHECKING, TextIO
import uuid

if not TYPE_CHECKING and "install_detect" not in globals():
  import install_detect  # pylint: disable=g-import-not-at-top
  import target as target_mod  # pylint: disable=g-import-not-at-top
  import worker_protocol  # pylint: disable=g-import-not-at-top


class WorkerClientError(RuntimeError):
  """Base error raised by `WorkerClient`."""


class WorkerTimeoutError(WorkerClientError):
  """Raised when a worker request exceeds its timeout budget."""


class WorkerProcessError(WorkerClientError):
  """Raised when the worker subprocess exits unexpectedly or cannot start."""


class WorkerProtocolOutputError(WorkerClientError):
  """Raised when the worker emits invalid protocol frames."""


class WorkerRemoteError(WorkerClientError):
  """Raised when the worker reports a structured failure response."""

  def __init__(self, code: str, message: str, detail: Any = None) -> None:
    super().__init__(f"{code}: {message}")
    self.code = code
    self.message = message
    self.detail = detail


@dataclasses.dataclass
class _Broker:
  """State for one persistent per-target `pyaedt_worker.py --serve` process."""

  process: subprocess.Popen[str]
  primary_target: target_mod.SessionTarget
  responses: queue.Queue[str | None]
  reader: threading.Thread
  log_handle: TextIO
  log_path: pathlib.Path
  lock: threading.Lock = dataclasses.field(default_factory=threading.Lock)


class WorkerClient:
  """Manages persistent session brokers and headless one-shot workers."""

  def __init__(
      self,
      *,
      worker_script: str | pathlib.Path | None = None,
      python_executable: str | pathlib.Path | None = None,
      python_resolver: Callable[..., tuple[pathlib.Path, str]] | None = None,
      log_dir: str | pathlib.Path | None = None,
      default_timeout: float | None = None,
      env: Mapping[str, str] | None = None,
  ) -> None:
    """Initializes the worker client."""
    self.worker_script = pathlib.Path(
        worker_script
        or pathlib.Path(__file__).resolve().with_name("pyaedt_worker.py")
    )
    self._explicit_python = (
        pathlib.Path(python_executable)
        if python_executable is not None
        else None
    )
    self._python_resolver = (
        python_resolver or install_detect.resolve_worker_python
    )
    self._base_env = env
    source_env = os.environ if env is None else env
    configured_log_dir = log_dir or source_env.get("AEDT_LOG_DIR")
    self.log_dir = pathlib.Path(
        configured_log_dir
        or pathlib.Path(tempfile.gettempdir()) / "ansys-simulation-mcp"
    )
    self.default_timeout = float(
        default_timeout
        if default_timeout is not None
        else source_env.get("AEDT_WORKER_TIMEOUT", "60")
    )
    self._cached_pythons: dict[str, pathlib.Path] = {}
    self._brokers: dict[str, _Broker] = {}
    self._brokers_guard = threading.RLock()
    self._locks: dict[str, asyncio.Lock] = {}
    self._locks_guard = threading.Lock()
    self._closed = False
    atexit.register(self.close_all)

  def resolve_python(
      self, required_module: str = "ansys.aedt.core"
  ) -> pathlib.Path:
    """Resolves and caches the worker Python interpreter for `required_module`."""
    if self._explicit_python is not None:
      return self._explicit_python
    with self._brokers_guard:
      cached = self._cached_pythons.get(required_module)
      if cached is not None:
        return cached
      resolved, _ = self._python_resolver(
          required_module=required_module,
          env=self._base_env,
      )
      self._cached_pythons[required_module] = resolved
      return resolved

  def execute(
      self,
      target: target_mod.SessionTarget,
      command: str,
      arguments: dict[str, Any] | None = None,
      *,
      timeout: float | None = None,
  ) -> Any:
    """Sends `command` to the persistent broker bound to `target`."""
    effective_timeout = self.default_timeout if timeout is None else timeout
    request = worker_protocol.WorkerRequest.create(
        command,
        target,
        arguments or {},
        effective_timeout,
    )
    broker = self._broker_for(target)
    with broker.lock:
      return self._exchange(broker, request, effective_timeout)

  def execute_headless(
      self,
      command: str,
      arguments: dict[str, Any] | None = None,
      *,
      timeout: float | None = None,
      required_module: str = "pyedb",
  ) -> Any:
    """Runs a targetless headless command (`inspect_edb`) in a one-shot worker."""
    effective_timeout = self.default_timeout if timeout is None else timeout
    request = worker_protocol.WorkerRequest.create(
        command,
        None,
        arguments or {},
        effective_timeout,
    )
    python_bin = self.resolve_python(required_module=required_module)
    self.log_dir.mkdir(parents=True, exist_ok=True)
    log_path = self.log_dir / f"headless-{command}-{uuid.uuid4()}.log"

    with log_path.open("a", encoding="utf-8") as log_handle:
      try:
        proc = subprocess.Popen(
            [str(python_bin), "-B", str(self.worker_script), "--oneshot"],
            cwd=str(self.worker_script.parent),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=log_handle,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self._worker_environment(),
            creationflags=self._creation_flags(),
        )
      except OSError as exc:
        raise WorkerProcessError(
            f"Failed to start worker Python {str(python_bin)!r}: {exc}"
        ) from exc

      try:
        stdout_text, _ = proc.communicate(
            input=request.to_json() + "\n",
            timeout=effective_timeout,
        )
      except subprocess.TimeoutExpired as exc:
        proc.kill()
        proc.communicate()
        raise WorkerTimeoutError(
            f"Headless worker command '{command}' timed out after"
            f" {effective_timeout:g}s."
        ) from exc

    lines = [
        ln.strip() for ln in (stdout_text or "").splitlines() if ln.strip()
    ]
    if not lines:
      raise WorkerProcessError(
          f"Headless worker '{command}' exited with code {proc.returncode} and"
          f" no response; log: {log_path}"
      )
    if len(lines) != 1:
      raise WorkerProtocolOutputError(
          f"Headless worker '{command}' emitted {len(lines)} stdout lines"
          f" instead of 1; log: {log_path}"
      )

    try:
      response = worker_protocol.WorkerResponse.from_json(lines[0])
    except worker_protocol.WorkerProtocolError as exc:
      raise WorkerProtocolOutputError(
          f"Invalid headless worker response: {exc}"
      ) from exc
    if response.request_id != request.request_id:
      raise WorkerProtocolOutputError(
          "Headless worker response request_id mismatch."
      )
    if not response.ok:
      error = response.error or {}
      raise WorkerRemoteError(
          str(error.get("code", "worker_error")),
          str(error.get("message", "Headless worker failed.")),
          error.get("detail"),
      )
    return response.result

  def release(
      self,
      target: target_mod.SessionTarget,
      *,
      timeout: float | None = None,
  ) -> dict[str, Any]:
    """Releases the broker for `target` without closing AEDT or projects."""
    effective_timeout = self.default_timeout if timeout is None else timeout
    with self._brokers_guard:
      broker = self._brokers.get(target.key)
    if broker is None:
      return {
          "target": target.to_dict(),
          "released": False,
      }

    request = worker_protocol.WorkerRequest.create(
        "release_connection",
        target,
        {},
        effective_timeout,
    )
    try:
      with broker.lock:
        result = self._exchange(broker, request, effective_timeout)
      if not isinstance(result, dict):
        raise WorkerProtocolOutputError(
            "AEDT broker release returned a non-object result."
        )
      return {
          "target": target.to_dict(),
          **result,
      }
    finally:
      self._stop_broker(broker, graceful_timeout=2.0)

  async def execute_async(
      self,
      target: target_mod.SessionTarget,
      command: str,
      arguments: dict[str, Any] | None = None,
      *,
      timeout: float | None = None,
  ) -> Any:
    """Async wrapper around `execute` serialized per target."""
    lock = self._target_lock(target.key)
    async with lock:
      return await asyncio.to_thread(
          self.execute,
          target,
          command,
          arguments,
          timeout=timeout,
      )

  async def execute_headless_async(
      self,
      command: str,
      arguments: dict[str, Any] | None = None,
      *,
      timeout: float | None = None,
      required_module: str = "pyedb",
  ) -> Any:
    """Async wrapper around `execute_headless`."""
    return await asyncio.to_thread(
        self.execute_headless,
        command,
        arguments,
        timeout=timeout,
        required_module=required_module,
    )

  async def release_async(
      self,
      target: target_mod.SessionTarget,
      *,
      timeout: float | None = None,
  ) -> dict[str, Any]:
    """Async wrapper around `release` serialized per target."""
    lock = self._target_lock(target.key)
    async with lock:
      return await asyncio.to_thread(self.release, target, timeout=timeout)

  def close_all(self) -> None:
    """Releases all active brokers on MCP server shutdown without killing AEDT."""
    with self._brokers_guard:
      brokers = list(
          {id(item): item for item in self._brokers.values()}.values()
      )
    for broker in brokers:
      try:
        self.release(
            broker.primary_target,
            timeout=min(self.default_timeout, 5.0),
        )
      except Exception:  # pylint: disable=broad-exception-caught
        self._stop_broker(broker, graceful_timeout=0.5)
    self._closed = True

  def _broker_for(self, target: target_mod.SessionTarget) -> _Broker:
    with self._brokers_guard:
      broker = self._brokers.get(target.key)
      if broker is not None and broker.process.poll() is None:
        return broker
      if broker is not None:
        self._discard_broker(broker)
      broker = self._start_broker(target)
      self._brokers[target.key] = broker
      self._closed = False
      return broker

  def _start_broker(self, target: target_mod.SessionTarget) -> _Broker:
    python_bin = self.resolve_python(required_module="ansys.aedt.core")
    self.log_dir.mkdir(parents=True, exist_ok=True)
    safe_target = (
        target.key.replace(":", "-")
        .replace("/", "_")
        .replace("[", "")
        .replace("]", "")
    )
    log_path = self.log_dir / f"broker-{safe_target}-{uuid.uuid4()}.log"
    log_handle = log_path.open("a", encoding="utf-8")
    try:
      process = subprocess.Popen(
          [str(python_bin), "-B", str(self.worker_script), "--serve"],
          cwd=str(self.worker_script.parent),
          stdin=subprocess.PIPE,
          stdout=subprocess.PIPE,
          stderr=log_handle,
          text=True,
          encoding="utf-8",
          errors="replace",
          env=self._worker_environment(),
          creationflags=self._creation_flags(),
      )
    except OSError as exc:
      log_handle.close()
      raise WorkerProcessError(
          f"Failed to launch PyAEDT worker using {str(python_bin)!r}: {exc}"
      ) from exc

    responses: queue.Queue[str | None] = queue.Queue()

    def read_responses() -> None:
      assert process.stdout is not None
      try:
        for line in process.stdout:
          responses.put(line)
      finally:
        responses.put(None)

    reader = threading.Thread(
        target=read_responses,
        name=f"aedt-broker-reader-{process.pid}",
        daemon=True,
    )
    reader.start()
    return _Broker(process, target, responses, reader, log_handle, log_path)

  def _exchange(
      self,
      broker: _Broker,
      request: worker_protocol.WorkerRequest,
      timeout: float,
  ) -> Any:
    target_label = (
        request.target.key if request.target is not None else "headless"
    )
    process = broker.process
    if process.poll() is not None or process.stdin is None:
      self._discard_broker(broker)
      raise WorkerProcessError(
          f"AEDT broker exited before request for {target_label}; log:"
          f" {broker.log_path}"
      )
    try:
      process.stdin.write(request.to_json() + "\n")
      process.stdin.flush()
    except (BrokenPipeError, OSError) as exc:
      self._stop_broker(broker, graceful_timeout=0)
      raise WorkerProcessError(
          f"AEDT broker pipe closed for {target_label}; log: {broker.log_path}"
      ) from exc

    try:
      line = broker.responses.get(timeout=timeout)
    except queue.Empty as exc:
      self._stop_broker(broker, graceful_timeout=0.5)
      raise WorkerTimeoutError(
          f"AEDT broker timed out after {timeout:g}s for {target_label}"
          " (broker terminated; AEDT session left untouched)."
      ) from exc

    if line is None:
      try:
        process.wait(timeout=0.5)
      except subprocess.TimeoutExpired:
        self._stop_broker(broker, graceful_timeout=0)
      returncode = process.returncode
      self._discard_broker(broker)
      raise WorkerProcessError(
          f"AEDT broker exited with code {returncode}; log: {broker.log_path}"
      )

    extra_lines: list[str] = []
    saw_eof = False
    while True:
      try:
        queued = broker.responses.get_nowait()
      except queue.Empty:
        break
      if queued is None:
        saw_eof = True
      elif queued.strip():
        extra_lines.append(queued)
    if saw_eof:
      broker.responses.put(None)
    if extra_lines:
      self._stop_broker(broker, graceful_timeout=0.5)
      raise WorkerProtocolOutputError(
          "AEDT broker emitted unexpected extra stdout lines."
      )

    try:
      response = worker_protocol.WorkerResponse.from_json(line.strip())
    except worker_protocol.WorkerProtocolError as exc:
      self._stop_broker(broker, graceful_timeout=0.5)
      raise WorkerProtocolOutputError(
          f"Invalid AEDT broker response: {exc}"
      ) from exc
    if response.request_id != request.request_id:
      self._stop_broker(broker, graceful_timeout=0.5)
      raise WorkerProtocolOutputError(
          "AEDT broker response request_id does not match."
      )
    if not response.ok:
      error = response.error or {}
      raise WorkerRemoteError(
          str(error.get("code", "worker_error")),
          str(error.get("message", "AEDT broker failed.")),
          error.get("detail"),
      )

    if request.target is not None and request.target.is_local:
      self._register_local_aliases(broker, response.result)
    return response.result

  def _register_local_aliases(self, broker: _Broker, result: Any) -> None:
    if not isinstance(result, dict):
      return
    aliases: list[str] = []
    pid = result.get("pid")
    port = result.get("port")
    if type(pid) is int and pid > 0:  # pylint: disable=unidiomatic-typecheck
      aliases.append(f"pid:{pid}")
    if type(port) is int and 0 < port <= 65535:  # pylint: disable=unidiomatic-typecheck
      aliases.append(f"port:{port}")
    with self._brokers_guard:
      for key in aliases:
        existing = self._brokers.get(key)
        if existing is None or existing.process.poll() is not None:
          self._brokers[key] = broker

  def _stop_broker(self, broker: _Broker, *, graceful_timeout: float) -> None:
    process = broker.process
    if process.poll() is None and graceful_timeout > 0:
      try:
        process.wait(timeout=graceful_timeout)
      except subprocess.TimeoutExpired:
        pass
    if process.poll() is None:
      process.terminate()
      try:
        process.wait(timeout=2.0)
      except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
    self._discard_broker(broker)

  def _discard_broker(self, broker: _Broker) -> None:
    with self._brokers_guard:
      for key, value in list(self._brokers.items()):
        if value is broker:
          del self._brokers[key]
    if broker.process.stdin is not None:
      try:
        broker.process.stdin.close()
      except OSError:
        pass
    if broker.process.poll() is not None:
      if broker.process.stdout is not None:
        try:
          broker.process.stdout.close()
        except OSError:
          pass
      if not broker.log_handle.closed:
        broker.log_handle.close()

  def _target_lock(self, key: str) -> asyncio.Lock:
    with self._locks_guard:
      lock = self._locks.get(key)
      if lock is None:
        lock = asyncio.Lock()
        self._locks[key] = lock
      return lock

  def _worker_environment(self) -> dict[str, str]:
    source = os.environ if self._base_env is None else self._base_env
    environment = dict(source)
    environment.pop("PYTHONINSPECT", None)
    environment.pop("PYTHONSTARTUP", None)
    environment["PYTHONUTF8"] = "1"
    environment["PYTHONDONTWRITEBYTECODE"] = "1"

    has_ansysem_root = any(
        key.startswith("ANSYSEM_ROOT") and val.strip()
        for key, val in environment.items()
    )
    if not has_ansysem_root:
      installs = install_detect.discover_aedt_installations(env=environment)
      for inst in installs:
        if inst.version_code:
          environment.setdefault(
              f"ANSYSEM_ROOT{inst.version_code}",
              str(inst.install_dir),
          )
    return environment

  @staticmethod
  def _creation_flags() -> int:
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
      return subprocess.CREATE_NO_WINDOW
    return 0
