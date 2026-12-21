"""Minimal MCP stdio server (JSON-RPC 2.0, newline-delimited messages).

Implements just enough of the Model Context Protocol spec to expose tools to
MCP clients (Claude Desktop, Cursor, Claude Code, etc.).

Transport per the MCP spec: one JSON-RPC message per line on stdin/stdout,
messages MUST NOT contain embedded newlines. The legacy Content-Length framing
used by <=0.2.22 is still accepted on input so old clients keep working.

No third-party dependencies - uses only the Python standard library.
"""
from __future__ import annotations

import json
import sys
from typing import Any, Callable

from . import __version__ as SERVER_VERSION

SERVER_NAME = "openai-compatible-mcp"

# Protocol revisions this server can speak (handshake-based ones).
# Clients ask for a version in `initialize`; we echo it when supported.
SUPPORTED_PROTOCOL_VERSIONS = (
    "2024-11-05",
    "2025-03-26",
    "2025-06-18",
    "2025-11-25",
)
PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[-1]


# ---------------------------------------------------------------------------
# stdio transport (newline-delimited JSON)
# ---------------------------------------------------------------------------
def _send(payload: dict) -> None:
    """Write one JSON-RPC message as a single line on stdout."""
    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    sys.stdout.buffer.write(line + b"\n")
    sys.stdout.buffer.flush()


def _read() -> dict | None:
    """Read one JSON-RPC message from stdin (None on EOF)."""
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            return _read_content_length_framed(stripped)
        return json.loads(stripped.decode("utf-8"))


def _read_content_length_framed(first_line: bytes) -> dict | None:
    """Backwards compatibility: read a Content-Length framed message."""
    headers: dict[str, str] = {}
    line = first_line
    while True:
        if b":" in line:
            k, v = line.split(b":", 1)
            headers[k.decode("ascii", "replace").strip().lower()] = v.decode(
                "ascii", "replace"
            ).strip()
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        if not line.strip():
            break
    try:
        length = int(headers.get("content-length", "0"))
    except ValueError:
        return None
    if length <= 0:
        return None
    body = b""
    while len(body) < length:
        chunk = sys.stdin.buffer.read(length - len(body))
        if not chunk:
            return None
        body += chunk
    return json.loads(body.decode("utf-8"))


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------
class Tool:
    def __init__(self, name: str, description: str, input_schema: dict, handler: Callable[[dict], list]):
        self.name = name
        self.description = description
        self.input_schema = input_schema
        self.handler = handler

    def to_spec(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
        }


class MCPServer:
    def __init__(self, name: str = SERVER_NAME, version: str = SERVER_VERSION):
        self.name = name
        self.version = version
        self._tools: dict[str, Tool] = {}
        self._log: Callable[[str], None] = lambda msg: None

    def set_logger(self, fn: Callable[[str], None]) -> None:
        self._log = fn

    def add_tool(self, tool: Tool) -> None:
        self._tools[tool.name] = tool

    # -- request handling ----------------------------------------------------
    def _handle(self, msg: dict) -> dict | None:
        method = msg.get("method")
        msg_id = msg.get("id")
        params = msg.get("params") or {}

        # Client -> server responses / unknown shapes: nothing to answer.
        if not method:
            return None

        # JSON-RPC notifications never get a response, not even an error.
        if "id" not in msg or method.startswith("notifications/"):
            self._log(f"notification: {method}")
            return None

        if method == "initialize":
            requested = params.get("protocolVersion")
            version = (
                requested
                if requested in SUPPORTED_PROTOCOL_VERSIONS
                else PROTOCOL_VERSION
            )
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "protocolVersion": version,
                    "serverInfo": {"name": self.name, "version": self.version},
                    "capabilities": {"tools": {}},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {"tools": [t.to_spec() for t in self._tools.values()]},
            }

        if method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments") or {}
            tool = self._tools.get(name)
            if tool is None:
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {name}"},
                }
            try:
                result = tool.handler(arguments)
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": result,
                }
            except Exception as e:
                self._log(f"tool {name} error: {e}")
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "isError": True,
                        "content": [{"type": "text", "text": f"Error: {e}"}],
                    },
                }

        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32601, "message": f"Method not implemented: {method}"},
        }

    def run(self) -> None:
        """Block, reading JSON-RPC messages from stdin until EOF."""
        self._log(f"{self.name} v{self.version} listening on stdio")
        self._log(
            "提示: "
            "如果在 Claude Desktop / Claude Code / Cursor 中 '未连接服务器', "
            "请先执行 `python -m openai_compatible_mcp --install-config` "
            "自动生成配置文件，然后重启客户端。"
        )
        while True:
            try:
                msg = _read()
            except (json.JSONDecodeError, ValueError) as e:
                self._log(f"malformed request: {e}")
                continue
            if msg is None:
                break
            response = self._handle(msg)
            if response is not None:
                _send(response)
        self._log("connection closed")
