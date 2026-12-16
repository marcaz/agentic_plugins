"""Explicit session target validation for local and remote AEDT gRPC sessions.

Every live AEDT tool requires an explicit target (`pid`, local `port`, or
remote `host` + `port`). Implicit attachment to an arbitrary running session is
rejected by design.
"""

from __future__ import annotations

from collections.abc import Mapping
import dataclasses
import re
from typing import Any

_LOCAL_HOSTS = frozenset({"", "127.0.0.1", "localhost", "::1"})
_HOST_RE = re.compile(r"^[A-Za-z0-9_.:\-\[\]]{1,255}$")


class TargetValidationError(ValueError):
  """Raised when an AEDT session target specification is missing or invalid."""


def normalize_host(host: str | None) -> str:
  """Normalizes an optional host string, defaulting loopback aliases."""
  if host is None:
    return "127.0.0.1"
  if not isinstance(host, str):
    raise TargetValidationError("AEDT target host must be a string.")
  cleaned = host.strip()
  if not cleaned or cleaned.lower() == "localhost" or cleaned == "::1":
    return "127.0.0.1"
  if not _HOST_RE.match(cleaned):
    raise TargetValidationError(
        f"Invalid AEDT target host: {host!r}. Expected a hostname or IP."
    )
  return cleaned


def is_loopback_host(host: str | None) -> bool:
  """Returns whether `host` refers to the local loopback interface."""
  if host is None:
    return True
  cleaned = host.strip().lower()
  return cleaned in _LOCAL_HOSTS or cleaned.startswith("127.")


@dataclasses.dataclass(frozen=True)
class SessionTarget:
  """Identifies a single explicit AEDT process ID or gRPC endpoint."""

  kind: str
  value: int
  host: str = "127.0.0.1"

  def __post_init__(self) -> None:
    if self.kind not in {"pid", "port"}:
      raise TargetValidationError(
          f"Unsupported AEDT target kind: {self.kind!r}; expected 'pid' or"
          " 'port'."
      )
    if type(self.value) is not int:  # pylint: disable=unidiomatic-typecheck
      raise TargetValidationError("AEDT target value must be an integer.")
    if self.value <= 0:
      raise TargetValidationError("AEDT target value must be positive.")
    if self.kind == "port" and self.value > 65535:
      raise TargetValidationError("AEDT target port must be at most 65535.")
    normalized = normalize_host(self.host)
    if self.kind == "pid" and not is_loopback_host(self.host):
      raise TargetValidationError(
          "PID target is only valid for local sessions; use host and port for"
          " remote gRPC endpoints."
      )
    object.__setattr__(self, "host", normalized)

  @property
  def is_local(self) -> bool:
    """Returns whether the target addresses a loopback interface."""
    return is_loopback_host(self.host)

  @property
  def key(self) -> str:
    """Returns a stable broker dictionary key for this target."""
    if self.kind == "pid":
      return f"pid:{self.value}"
    if self.is_local:
      return f"port:{self.value}"
    return f"port:{self.host}:{self.value}"

  def to_dict(self) -> dict[str, Any]:
    """Serializes the target to a JSON-compatible dictionary."""
    payload: dict[str, Any] = {"kind": self.kind, "value": self.value}
    if self.kind == "port":
      payload["host"] = self.host
    return payload

  @classmethod
  def from_mapping(cls, payload: Mapping[str, Any]) -> SessionTarget:
    """Deserializes a `SessionTarget` from a protocol mapping."""
    allowed = {"kind", "value", "host"}
    unknown = set(payload) - allowed
    missing = {"kind", "value"} - set(payload)
    if unknown:
      names = ", ".join(sorted(map(str, unknown)))
      raise TargetValidationError(f"Target contains unknown fields: {names}.")
    if missing:
      names = ", ".join(sorted(missing))
      raise TargetValidationError(f"Target is missing fields: {names}.")
    kind = payload["kind"]
    if not isinstance(kind, str):
      raise TargetValidationError("Target kind must be a string.")
    host = payload.get("host", "127.0.0.1")
    return cls(kind=kind, value=payload["value"], host=host)

  @classmethod
  def from_values(
      cls,
      pid: int | None = None,
      port: int | None = None,
      host: str = "",
  ) -> SessionTarget:
    """Constructs a validated target from explicit tool arguments.

    Args:
      pid: Local AEDT process ID, or None when targeting by port.
      port: Local or remote gRPC TCP port, or None when targeting by PID.
      host: Optional gRPC host (defaults to loopback `127.0.0.1`).

    Returns:
      Validated `SessionTarget` instance.

    Raises:
      TargetValidationError: If neither or both `pid` and `port` are provided,
        or if any value fails validation.
    """
    if isinstance(pid, bool) or isinstance(port, bool):
      raise TargetValidationError("AEDT pid and port must be integers.")
    if (pid is None) == (port is None):
      raise TargetValidationError(
          "Exactly one explicit AEDT pid or gRPC port is required; call"
          " list_aedt_sessions or launch_aedt first."
      )
    if pid is not None:
      return cls(kind="pid", value=pid, host=host)
    assert port is not None
    return cls(kind="port", value=port, host=host)


AedtTarget = SessionTarget
