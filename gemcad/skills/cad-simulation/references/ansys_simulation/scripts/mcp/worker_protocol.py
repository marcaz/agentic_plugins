"""JSON-line wire protocol between the MCP server and the PyAEDT worker."""

from __future__ import annotations

from collections.abc import Mapping
import dataclasses
import json
import math
from typing import Any, TYPE_CHECKING
import uuid

if not TYPE_CHECKING and "target_mod" not in globals():
  import target as target_mod  # pylint: disable=g-import-not-at-top


class WorkerProtocolError(ValueError):
  """Raised when a worker request or response violates the wire schema."""


_REQUEST_FIELDS = {
    "request_id",
    "command",
    "target",
    "arguments",
    "timeout_seconds",
}
_RESPONSE_FIELDS = {"request_id", "ok", "result", "error"}
_ERROR_REQUIRED_FIELDS = {"code", "message"}
_ERROR_OPTIONAL_FIELDS = {"detail"}


def _require_exact_fields(
    payload: Mapping[str, Any], expected: set[str], name: str
) -> None:
  fields = set(payload)
  unknown = fields - expected
  missing = expected - fields
  if unknown:
    names = ", ".join(sorted(map(str, unknown)))
    raise WorkerProtocolError(f"{name} contains unknown fields: {names}")
  if missing:
    names = ", ".join(sorted(missing))
    raise WorkerProtocolError(f"{name} is missing fields: {names}")


def _require_non_empty_string(value: Any, name: str) -> str:
  if not isinstance(value, str) or not value:
    raise WorkerProtocolError(f"{name} must be a non-empty string")
  return value


def _validate_json_compatible(value: Any, name: str) -> None:
  try:
    json.dumps(value, ensure_ascii=False, allow_nan=False)
  except (TypeError, ValueError) as exc:
    raise WorkerProtocolError(f"{name} is not JSON-compatible: {exc}") from exc

  def _walk(item: Any, path: str) -> None:
    if item is None or type(item) in {bool, int, str}:  # pylint: disable=unidiomatic-typecheck
      return
    if type(item) is float:  # pylint: disable=unidiomatic-typecheck
      if not math.isfinite(item):
        raise WorkerProtocolError(
            f"{name} is not JSON-compatible: {path} must be finite"
        )
      return
    if isinstance(item, list):
      for idx, child in enumerate(item):
        _walk(child, f"{path}[{idx}]")
      return
    if isinstance(item, dict):
      for key, child in item.items():
        if not isinstance(key, str):
          raise WorkerProtocolError(
              f"{name} is not JSON-compatible: object keys must be strings"
          )
        _walk(child, f"{path}.{key}")
      return
    raise WorkerProtocolError(
        f"{name} is not JSON-compatible: unsupported {type(item).__name__} at"
        f" {path}"
    )

  _walk(value, name)


def _normalize_target(
    raw_target: Any,
) -> target_mod.SessionTarget | None:
  if raw_target is None:
    return None
  if isinstance(raw_target, target_mod.SessionTarget):
    return raw_target
  if not isinstance(raw_target, Mapping):
    raise WorkerProtocolError("target must be null or an object")
  try:
    return target_mod.SessionTarget.from_mapping(raw_target)
  except target_mod.TargetValidationError as exc:
    raise WorkerProtocolError(f"invalid target: {exc}") from exc


def _reject_constant(token: str, name: str) -> None:
  raise WorkerProtocolError(f"invalid {name} JSON: {token} is not permitted")


def _parse_json(payload: Any, name: str) -> dict[str, Any]:
  if not isinstance(payload, str):
    raise WorkerProtocolError(f"{name} JSON must be a string")
  try:
    parsed = json.loads(
        payload, parse_constant=lambda tok: _reject_constant(tok, name)
    )
  except (json.JSONDecodeError, TypeError, ValueError) as exc:
    if isinstance(exc, WorkerProtocolError):
      raise
    raise WorkerProtocolError(f"invalid {name} JSON: {exc}") from exc
  if not isinstance(parsed, dict):
    raise WorkerProtocolError(f"{name} JSON must contain an object")
  return parsed


def _to_json(payload: dict[str, Any], name: str) -> str:
  try:
    return json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )
  except (TypeError, ValueError) as exc:
    raise WorkerProtocolError(f"{name} is not JSON-compatible: {exc}") from exc


@dataclasses.dataclass(frozen=True)
class WorkerRequest:
  """Represents one newline-delimited JSON command sent to `pyaedt_worker`."""

  request_id: str
  command: str
  target: target_mod.SessionTarget | None
  arguments: dict[str, Any]
  timeout_seconds: int | float

  def __post_init__(self) -> None:
    _require_non_empty_string(self.request_id, "request_id")
    _require_non_empty_string(self.command, "command")
    if self.target is not None and not isinstance(
        self.target, target_mod.SessionTarget
    ):
      raise WorkerProtocolError(
          "target must be a SessionTarget instance or None"
      )
    if not isinstance(self.arguments, dict):
      raise WorkerProtocolError("arguments must be an object")
    _validate_json_compatible(self.arguments, "arguments")
    timeout_type = type(self.timeout_seconds)
    invalid = timeout_type not in {int, float}
    if timeout_type is int:
      invalid = self.timeout_seconds <= 0
    elif timeout_type is float:
      invalid = (
          not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0
      )
    if invalid:
      raise WorkerProtocolError(
          "timeout_seconds must be a finite positive number and not a boolean"
      )

  @classmethod
  def create(
      cls,
      command: str,
      target: target_mod.SessionTarget | Mapping[str, Any] | None,
      arguments: dict[str, Any],
      timeout_seconds: int | float,
  ) -> WorkerRequest:
    """Creates a validated `WorkerRequest` with a fresh UUID."""
    return cls(
        request_id=str(uuid.uuid4()),
        command=command,
        target=_normalize_target(target),
        arguments=arguments,
        timeout_seconds=timeout_seconds,
    )

  def to_dict(self) -> dict[str, Any]:
    """Serializes the request to a plain dictionary."""
    return {
        "request_id": self.request_id,
        "command": self.command,
        "target": self.target.to_dict() if self.target is not None else None,
        "arguments": self.arguments,
        "timeout_seconds": self.timeout_seconds,
    }

  def to_json(self) -> str:
    """Serializes the request to a single compact JSON line."""
    return _to_json(self.to_dict(), "worker request")

  @classmethod
  def from_dict(cls, payload: Any) -> WorkerRequest:
    """Parses and validates a `WorkerRequest` from a dictionary."""
    if not isinstance(payload, dict):
      raise WorkerProtocolError("worker request must be an object")
    _require_exact_fields(payload, _REQUEST_FIELDS, "worker request")
    return cls(
        request_id=payload["request_id"],
        command=payload["command"],
        target=_normalize_target(payload["target"]),
        arguments=payload["arguments"],
        timeout_seconds=payload["timeout_seconds"],
    )

  @classmethod
  def from_json(cls, payload: Any) -> WorkerRequest:
    """Parses and validates a `WorkerRequest` from a JSON string."""
    return cls.from_dict(_parse_json(payload, "worker request"))


@dataclasses.dataclass(frozen=True)
class WorkerResponse:
  """Represents one newline-delimited JSON response from `pyaedt_worker`."""

  request_id: str
  ok: bool
  result: Any
  error: dict[str, Any] | None

  def __post_init__(self) -> None:
    _require_non_empty_string(self.request_id, "request_id")
    if type(self.ok) is not bool:  # pylint: disable=unidiomatic-typecheck
      raise WorkerProtocolError("ok must be a boolean")
    if self.ok:
      if self.error is not None:
        raise WorkerProtocolError(
            "successful response must not contain an error"
        )
      _validate_json_compatible(self.result, "result")
      return
    if self.result is not None:
      raise WorkerProtocolError("failed response must not contain a result")
    _validate_error_dict(self.error)

  @classmethod
  def success(cls, request_id: str, result: Any) -> WorkerResponse:
    """Builds a successful `WorkerResponse`."""
    return cls(request_id=request_id, ok=True, result=result, error=None)

  @classmethod
  def failure(
      cls,
      request_id: str,
      code: str,
      message: str,
      detail: Any = None,
  ) -> WorkerResponse:
    """Builds a failed `WorkerResponse` with structured error metadata."""
    error_obj: dict[str, Any] = {"code": code, "message": message}
    if detail is not None:
      error_obj["detail"] = detail
    return cls(request_id=request_id, ok=False, result=None, error=error_obj)

  def to_dict(self) -> dict[str, Any]:
    """Serializes the response to a plain dictionary."""
    return {
        "request_id": self.request_id,
        "ok": self.ok,
        "result": self.result,
        "error": self.error,
    }

  def to_json(self) -> str:
    """Serializes the response to a single compact JSON line."""
    return _to_json(self.to_dict(), "worker response")

  @classmethod
  def from_dict(cls, payload: Any) -> WorkerResponse:
    """Parses and validates a `WorkerResponse` from a dictionary."""
    if not isinstance(payload, dict):
      raise WorkerProtocolError("worker response must be an object")
    _require_exact_fields(payload, _RESPONSE_FIELDS, "worker response")
    return cls(
        request_id=payload["request_id"],
        ok=payload["ok"],
        result=payload["result"],
        error=payload["error"],
    )

  @classmethod
  def from_json(cls, payload: Any) -> WorkerResponse:
    """Parses and validates a `WorkerResponse` from a JSON string."""
    return cls.from_dict(_parse_json(payload, "worker response"))


def _validate_error_dict(error: Any) -> None:
  if not isinstance(error, dict):
    raise WorkerProtocolError("failed response error must be an object")
  allowed = _ERROR_REQUIRED_FIELDS | _ERROR_OPTIONAL_FIELDS
  fields = set(error)
  unknown = fields - allowed
  missing = _ERROR_REQUIRED_FIELDS - fields
  if unknown:
    names = ", ".join(sorted(map(str, unknown)))
    raise WorkerProtocolError(f"error contains unknown fields: {names}")
  if missing:
    names = ", ".join(sorted(missing))
    raise WorkerProtocolError(f"error is missing fields: {names}")
  _require_non_empty_string(error["code"], "error code")
  _require_non_empty_string(error["message"], "error message")
  if "detail" in error:
    _validate_json_compatible(error["detail"], "error detail")
