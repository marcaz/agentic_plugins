"""Zero-dependency Python stdlib MCP stdio server (JSON-RPC 2.0).

Gives every `em_tool_control` MCP server a Day-0 fallback when the third-party
`mcp` package (`FastMCP`) is not installed. It imports only the standard
library so a launcher answers `initialize` well under a second.

This file is shared: the same bytes live in `scripts/mcp/stdlib_mcp.py` of all
five skills (`em_tool_router`, `ansys_simulation`, `sigrity_simulation`,
`ads_simulation`, `cst_simulation`). Edit one copy, then copy it to the other
four; `em_tool_router:stdlib_mcp_parity_test` fails on any drift.

Protocol coverage:
- Methods: `initialize`, `ping`, `tools/list`, `tools/call`, `resources/list`,
  `resources/templates/list`, `prompts/list`; notifications get no reply.
- Framing: newline-delimited JSON (MCP stdio) and `Content-Length:` frames;
  each reply uses the framing of its request. Batches are supported.
- Tool results: `content[0].text` is compact JSON (no indent, no spaces after
  separators) and `structuredContent` holds the same dict. A payload with
  `ok: false` sets `isError: true`.
- Argument errors (unknown or missing arguments) and tool exceptions return
  an `isError` result with `error.code` (`INVALID_ARGUMENT` or
  `TOOL_EXECUTION_ERROR`); diagnostics go to stderr, never stdout.

Two registration styles share one `RegisteredTool`:
- Table style: build `RegisteredTool(name=, description=, fn=, annotations=
  {...}, input_schema=, output_schema=)` with `build_tool_schemas()` and pass
  `tools=[...]` to `StdlibMcpServer`.
- Imperative style: `StdlibMcpServer.add_tool(fn, name=, annotations=
  ToolAnnotations(...))`, which derives the schema with `build_input_schema()`.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
import dataclasses
import inspect
import json
import sys
import traceback
import types
from typing import Any, Union, get_args, get_origin, get_type_hints

JSONRPC_VERSION = "2.0"
DEFAULT_PROTOCOL_VERSION = "2024-11-05"
MCP_PROTOCOL_VERSION = DEFAULT_PROTOCOL_VERSION
SUPPORTED_PROTOCOL_VERSIONS = frozenset({
    DEFAULT_PROTOCOL_VERSION,
    "2025-03-26",
    "2025-06-18",
    "2025-11-25",
})

_NONE_TYPE = type(None)
_UNION_ORIGINS = (Union, getattr(types, "UnionType", Union))
_COMPACT = (",", ":")


def compact_json(payload: Any) -> str:
  """Serializes `payload` as compact UTF-8 JSON (no indent, no spaces)."""
  return json.dumps(payload, ensure_ascii=False, separators=_COMPACT)


@dataclasses.dataclass(frozen=True)
class ToolAnnotations:
  """MCP tool behavior hints surfaced in `tools/list`."""

  title: str | None = None
  readOnlyHint: bool = False  # pylint: disable=invalid-name
  destructiveHint: bool = False  # pylint: disable=invalid-name
  idempotentHint: bool = False  # pylint: disable=invalid-name
  openWorldHint: bool = False  # pylint: disable=invalid-name

  def to_dict(self) -> dict[str, Any]:
    """Serializes the hints to the MCP wire dict (`title` only when set)."""
    out: dict[str, Any] = {
        "readOnlyHint": self.readOnlyHint,
        "destructiveHint": self.destructiveHint,
        "idempotentHint": self.idempotentHint,
        "openWorldHint": self.openWorldHint,
    }
    if self.title:
      out["title"] = self.title
    return out


def annotations_to_dict(annotations: Any) -> dict[str, Any]:
  """Normalizes `ToolAnnotations`, a mapping, or None to a wire dict."""
  if annotations is None:
    return {}
  if isinstance(annotations, ToolAnnotations):
    return annotations.to_dict()
  if isinstance(annotations, Mapping):
    return {k: v for k, v in annotations.items() if v is not None}
  to_dict = getattr(annotations, "to_dict", None)
  if callable(to_dict):
    return dict(to_dict())
  return {}


@dataclasses.dataclass(frozen=True)
class RegisteredTool:
  """Metadata and callable for one MCP tool, shared by both transports.

  `fn` and `handler` are aliases: pass either one and both are set. The
  `annotations` field keeps the type the caller passed (`ToolAnnotations` or a
  plain dict) so FastMCP registration code can read it unchanged.
  """

  name: str
  description: str = ""
  fn: Any = None
  annotations: Any = None
  input_schema: Any = None
  output_schema: Any = None
  handler: Any = None

  def __post_init__(self) -> None:
    func = self.fn if self.fn is not None else self.handler
    if not callable(func):
      raise TypeError(f"RegisteredTool {self.name!r} needs a callable fn.")
    object.__setattr__(self, "fn", func)
    object.__setattr__(self, "handler", func)
    if self.input_schema is None:
      object.__setattr__(self, "input_schema", build_input_schema(func))

  def to_mcp_tool_dict(self) -> dict[str, Any]:
    """Serializes this tool in the `tools/list` wire format."""
    payload: dict[str, Any] = {
        "name": self.name,
        "description": self.description,
        "inputSchema": self.input_schema,
    }
    if self.output_schema:
      payload["outputSchema"] = self.output_schema
    ann = annotations_to_dict(self.annotations)
    if ann:
      payload["annotations"] = ann
    return payload


def _type_hints(fn: Callable[..., Any]) -> dict[str, Any]:
  try:
    return get_type_hints(fn)
  except Exception:  # pylint: disable=broad-exception-caught
    return {}


def _fastmcp_type_schema(tp: Any) -> dict[str, Any]:
  """Maps a Python annotation to the schema fragment FastMCP generates."""
  if tp is _NONE_TYPE:
    return {"type": "null"}
  if tp is str:
    return {"type": "string"}
  if tp is bool:
    return {"type": "boolean"}
  if tp is int:
    return {"type": "integer"}
  if tp is float:
    return {"type": "number"}

  origin = get_origin(tp)
  args = get_args(tp)
  if origin in _UNION_ORIGINS:
    return {"anyOf": [_fastmcp_type_schema(arg) for arg in args]}
  if origin in (list, Sequence):
    item_schema = _fastmcp_type_schema(args[0]) if args else {}
    return {"items": item_schema, "type": "array"}
  return {"additionalProperties": True, "type": "object"}


def build_tool_schemas(
    name: str, fn: Callable[..., Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
  """Builds `(inputSchema, outputSchema)` in FastMCP's (pydantic) layout."""
  sig = inspect.signature(fn)
  hints = _type_hints(fn)
  properties: dict[str, Any] = {}
  required: list[str] = []

  for param_name, param in sig.parameters.items():
    if param_name == "self":
      continue
    prop = dict(_fastmcp_type_schema(hints.get(param_name, str)))
    if param.default is not inspect.Parameter.empty:
      prop["default"] = param.default
    else:
      required.append(param_name)
    prop["title"] = param_name.replace("_", " ").title()
    properties[param_name] = prop

  input_schema: dict[str, Any] = {
      "properties": properties,
      "title": f"{name}Arguments",
      "type": "object",
  }
  if required:
    input_schema["required"] = required

  output_schema: dict[str, Any] = {
      "additionalProperties": True,
      "title": f"{name}DictOutput",
      "type": "object",
  }
  return input_schema, output_schema


def _json_type_schema(tp: Any) -> dict[str, Any]:
  """Maps a Python annotation to a compact JSON Schema fragment."""
  if tp is Any or tp is inspect.Parameter.empty:
    return {}
  if tp is str:
    return {"type": "string"}
  if tp is bool:
    return {"type": "boolean"}
  if tp is int:
    return {"type": "integer"}
  if tp is float:
    return {"type": "number"}
  if tp is _NONE_TYPE:
    return {"type": "null"}

  origin = get_origin(tp)
  args = get_args(tp)
  if origin in _UNION_ORIGINS:
    non_none = [a for a in args if a is not _NONE_TYPE]
    if len(non_none) == 1 and len(non_none) < len(args):
      inner = _json_type_schema(non_none[0])
      if isinstance(inner.get("type"), str):
        return {**inner, "type": [inner["type"], "null"]}
      return {"anyOf": [inner, {"type": "null"}]}
    return {"anyOf": [_json_type_schema(a) for a in args]}
  if origin in (list, tuple):
    item_schema = _json_type_schema(args[0]) if args else {}
    return {"type": "array", "items": item_schema}
  if origin in (dict, Mapping):
    schema: dict[str, Any] = {"type": "object"}
    val_schema = _json_type_schema(args[1]) if len(args) == 2 else {}
    if val_schema:
      schema["additionalProperties"] = val_schema
    return schema
  return {"type": "string"}


def build_input_schema(fn: Callable[..., Any]) -> dict[str, Any]:
  """Builds a strict `inputSchema` object from `fn`'s signature and hints."""
  sig = inspect.signature(fn)
  hints = _type_hints(fn)
  properties: dict[str, Any] = {}
  required: list[str] = []

  for param_name, param in sig.parameters.items():
    if param_name in ("self", "cls"):
      continue
    if param.kind in (
        inspect.Parameter.VAR_POSITIONAL,
        inspect.Parameter.VAR_KEYWORD,
    ):
      continue
    prop = _json_type_schema(hints.get(param_name, param.annotation))
    if param.default is inspect.Parameter.empty:
      required.append(param_name)
    else:
      prop = dict(prop)
      prop["default"] = param.default
    properties[param_name] = prop

  schema: dict[str, Any] = {
      "type": "object",
      "properties": properties,
      "additionalProperties": False,
  }
  if required:
    schema["required"] = required
  return schema


def _argument_error(
    fn: Callable[..., Any], arguments: Mapping[str, Any]
) -> str:
  """Returns a message for unknown or missing arguments, or "" if they bind."""
  try:
    sig = inspect.signature(fn)
  except (TypeError, ValueError):
    return ""
  params = sig.parameters.values()
  if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params):
    unknown: list[str] = []
  else:
    accepted = {
        p.name
        for p in params
        if p.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        )
    }
    unknown = sorted(k for k in arguments if k not in accepted)
  missing = [
      p.name
      for p in params
      if p.default is inspect.Parameter.empty
      and p.kind in (
          inspect.Parameter.POSITIONAL_OR_KEYWORD,
          inspect.Parameter.KEYWORD_ONLY,
      )
      and p.name not in arguments
  ]
  problems = []
  if unknown:
    problems.append(f"unknown argument(s) {unknown}")
  if missing:
    problems.append(f"missing required argument(s) {missing}")
  return "; ".join(problems)


def _error_payload(code: str, message: str) -> dict[str, Any]:
  return {
      "ok": False,
      "error": {"code": code, "message": message},
      "error_code": code,
      "message": message,
  }


def tool_result(payload: Any) -> dict[str, Any]:
  """Wraps a tool return value as an MCP `tools/call` result."""
  if isinstance(payload, str):
    text = payload
  else:
    text = compact_json(payload)
  result: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
  if isinstance(payload, Mapping):
    structured = dict(payload)
    result["structuredContent"] = structured
    ok_val = structured.get("ok")
    result["isError"] = isinstance(ok_val, bool) and not ok_val
  else:
    result["isError"] = False
  return result


class StdlibMcpServer:
  """Minimal MCP stdio server built only on the Python standard library."""

  def __init__(
      self,
      name: str,
      version: str = "1.0.0",
      instructions: str = "",
      *,
      tools: Iterable[RegisteredTool] = (),
      stderr: Any = None,
  ) -> None:
    self.name = name
    self.version = version
    self.instructions = instructions
    self._stderr = stderr
    self._tools: dict[str, RegisteredTool] = {}
    for tool in tools:
      self.register(tool)

  # Registration ------------------------------------------------------------

  def register(self, tool: RegisteredTool) -> RegisteredTool:
    """Adds a prebuilt `RegisteredTool` (a later duplicate name wins)."""
    self._tools[tool.name] = tool
    return tool

  def add_tool(
      self,
      fn: Callable[..., Any],
      *,
      name: str | None = None,
      description: str | None = None,
      annotations: Any = None,
      input_schema: dict[str, Any] | None = None,
      output_schema: dict[str, Any] | None = None,
  ) -> RegisteredTool:
    """Registers `fn` as a tool, deriving the schema from its signature."""
    tool_name = name or fn.__name__
    return self.register(
        RegisteredTool(
            name=tool_name,
            description=(
                description
                if description is not None
                else (inspect.getdoc(fn) or "")
            ),
            fn=fn,
            annotations=(
                annotations if annotations is not None else ToolAnnotations()
            ),
            input_schema=(
                input_schema
                if input_schema is not None
                else build_input_schema(fn)
            ),
            output_schema=output_schema,
        )
    )

  @property
  def tools(self) -> list[RegisteredTool]:
    """Returns the registered tools in registration order."""
    return list(self._tools.values())

  def list_tools_payload(self) -> list[dict[str, Any]]:
    """Returns the serialized `tools` array for `tools/list`."""
    return [tool.to_mcp_tool_dict() for tool in self._tools.values()]

  list_tool_defs = list_tools_payload

  def log_debug(self, message: str) -> None:
    """Writes one diagnostic line to stderr (never stdout)."""
    stream = self._stderr if self._stderr is not None else sys.stderr
    stream.write(f"[{self.name}] {message}\n")
    stream.flush()

  # JSON-RPC dispatch -------------------------------------------------------

  def handle_message(self, message: Any) -> dict[str, Any] | None:
    """Processes one decoded JSON-RPC message; returns None for notifications."""
    if not isinstance(message, Mapping):
      return self._error(None, -32600, "Invalid Request: expected an object.")
    msg_id = message.get("id")
    has_id = "id" in message
    method = message.get("method")
    if not isinstance(method, str) or not method:
      if has_id:
        return self._error(msg_id, -32600, "Invalid Request: missing method.")
      return None
    if not has_id or method.startswith("notifications/"):
      return None
    params = message.get("params")
    if params is None:
      params = {}
    if not isinstance(params, Mapping):
      return self._error(msg_id, -32602, "Invalid params: expected an object.")
    try:
      return self._dispatch(msg_id, method, params)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      self.log_debug(f"Unhandled error in {method}: {traceback.format_exc()}")
      return self._error(msg_id, -32603, f"Internal error: {exc}")

  def _dispatch(
      self, msg_id: Any, method: str, params: Mapping[str, Any]
  ) -> dict[str, Any]:
    """Routes one JSON-RPC request to its MCP handler."""
    if method == "initialize":
      requested = params.get("protocolVersion")
      negotiated = (
          requested
          if isinstance(requested, str)
          and requested in SUPPORTED_PROTOCOL_VERSIONS
          else DEFAULT_PROTOCOL_VERSION
      )
      result: dict[str, Any] = {
          "protocolVersion": negotiated,
          "capabilities": {"tools": {"listChanged": False}},
          "serverInfo": {"name": self.name, "version": self.version},
      }
      if self.instructions:
        result["instructions"] = self.instructions
      return self._ok(msg_id, result)
    if method == "ping":
      return self._ok(msg_id, {})
    if method == "tools/list":
      return self._ok(msg_id, {"tools": self.list_tools_payload()})
    if method == "resources/list":
      return self._ok(msg_id, {"resources": []})
    if method == "resources/templates/list":
      return self._ok(msg_id, {"resourceTemplates": []})
    if method == "prompts/list":
      return self._ok(msg_id, {"prompts": []})
    if method == "tools/call":
      tool_name = params.get("name")
      if not isinstance(tool_name, str) or tool_name not in self._tools:
        return self._error(msg_id, -32602, f"Unknown tool: {tool_name!r}.")
      arguments = params.get("arguments")
      if arguments is None:
        arguments = {}
      if not isinstance(arguments, Mapping):
        return self._error(
            msg_id, -32602, "Tool arguments must be a JSON object."
        )
      return self._ok(
          msg_id, self.call_tool(self._tools[tool_name], dict(arguments))
      )
    return self._error(msg_id, -32601, f"Method not found: {method}")

  def call_tool(
      self, tool: RegisteredTool, arguments: dict[str, Any]
  ) -> dict[str, Any]:
    """Validates arguments, runs `tool`, and returns the MCP call result."""
    problem = _argument_error(tool.fn, arguments)
    if problem:
      return tool_result(
          _error_payload("INVALID_ARGUMENT", f"{tool.name}: {problem}.")
      )
    try:
      outcome = tool.fn(**arguments)
      if inspect.iscoroutine(outcome):
        import asyncio  # pylint: disable=g-import-not-at-top

        outcome = asyncio.run(outcome)
      return tool_result(outcome)
    except Exception as exc:  # pylint: disable=broad-exception-caught
      self.log_debug(f"Tool {tool.name} failed: {traceback.format_exc()}")
      return tool_result(_error_payload("TOOL_EXECUTION_ERROR", str(exc)))

  @staticmethod
  def _ok(msg_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": JSONRPC_VERSION, "id": msg_id, "result": result}

  @staticmethod
  def _error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": JSONRPC_VERSION,
        "id": msg_id,
        "error": {"code": code, "message": message},
    }

  # Stdio transport ---------------------------------------------------------

  def serve_stdio(self, stdin: Any = None, stdout: Any = None) -> int:
    """Serves requests from `stdin` to `stdout` until EOF; returns 0.

    Args:
      stdin: Text or binary input stream (default: `sys.stdin.buffer`).
      stdout: Text or binary output stream (default: `sys.stdout.buffer`).

    Returns:
      Process exit code (`0` on clean EOF).
    """
    in_stream = (
        stdin if stdin is not None else getattr(sys.stdin, "buffer", sys.stdin)
    )
    out_stream = (
        stdout
        if stdout is not None
        else getattr(sys.stdout, "buffer", sys.stdout)
    )
    while True:
      line = _as_text(in_stream.readline())
      if not line:
        return 0
      stripped = line.strip()
      if not stripped:
        continue
      framed = stripped.lower().startswith("content-length:")
      if framed:
        body = self._read_framed_body(in_stream, stripped)
        if body is None:
          return 0
      else:
        body = stripped
      try:
        decoded = json.loads(body)
      except ValueError as exc:
        reply: Any = self._error(None, -32700, f"Parse error: {exc}")
      else:
        if isinstance(decoded, list):
          replies = [self.handle_message(item) for item in decoded]
          reply = [r for r in replies if r is not None] or None
        else:
          reply = self.handle_message(decoded)
      if reply is not None:
        _write_reply(out_stream, reply, framed=framed)

  run_stdio = serve_stdio

  @staticmethod
  def _read_framed_body(in_stream: Any, header: str) -> str | None:
    """Reads the rest of a `Content-Length:` frame; None on EOF."""
    try:
      length = int(header.split(":", 1)[1].strip())
    except ValueError:
      length = -1
    while True:
      hdr = _as_text(in_stream.readline())
      if not hdr:
        return None
      if not hdr.strip():
        break
    if length < 0:
      return ""
    return _as_text(in_stream.read(length))


def _as_text(data: Any) -> str:
  if isinstance(data, bytes):
    return data.decode("utf-8", errors="replace")
  return data


def _write_reply(stream: Any, reply: Any, *, framed: bool) -> None:
  """Writes one reply to a text or binary stream and flushes it."""
  encoded = compact_json(reply)
  if framed:
    wire = f"Content-Length: {len(encoded.encode('utf-8'))}\r\n\r\n{encoded}"
  else:
    wire = encoded + "\n"
  try:
    stream.write(wire)
  except TypeError:
    stream.write(wire.encode("utf-8"))
  stream.flush()
