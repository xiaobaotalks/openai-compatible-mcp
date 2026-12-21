"""End-to-end smoke test for the MCP server.

Boots the server as a subprocess, speaks JSON-RPC over its stdio, and calls
each tool. Requires DEEPSEEK_API_KEY (or another provider key) in the env.

Framing follows the MCP stdio spec: one JSON-RPC message per line. (Older
versions of this test reused the server's own Content-Length framing, which
is why the off-spec transport went unnoticed for so long.)
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SRC = REPO / "src"


def frame(payload: dict) -> bytes:
    """MCP stdio: newline-delimited JSON, no embedded newlines."""
    return json.dumps(payload, ensure_ascii=False).encode("utf-8") + b"\n"


def read_frame(stream) -> dict:
    line = stream.readline()
    if not line:
        raise EOFError("server closed the connection")
    return json.loads(line.decode("utf-8"))


def call(proc: subprocess.Popen, msg_id: int, method: str, params: dict | None = None) -> dict:
    payload = {"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params or {}}
    proc.stdin.write(frame(payload))
    proc.stdin.flush()
    return read_frame(proc.stdout)


def main() -> int:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(SRC)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.Popen(
        [sys.executable, "-m", "openai_compatible_mcp", "-v"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )

    try:
        # 1) initialize
        init = call(proc, 1, "initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "smoke-test", "version": "0"},
        })
        print("[init]", json.dumps(init, ensure_ascii=False, indent=2))
        assert init.get("result", {}).get("serverInfo", {}).get("name") == "openai-compatible-mcp"

        # 2) notifications/initialized (no response expected)
        proc.stdin.write(frame({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        proc.stdin.flush()

        # 3) tools/list
        tools = call(proc, 2, "tools/list")
        names = sorted(t["name"] for t in tools["result"]["tools"])
        print("[tools/list]", names)
        assert names == ["chat", "list_models"]

        # 4) list_models tool
        lm = call(proc, 3, "tools/call", {"name": "list_models", "arguments": {}})
        text = lm["result"]["content"][0]["text"]
        print("[list_models]\n" + text)
        assert "deepseek-v4-pro" in text

        # 5) chat tool
        chat_resp = call(proc, 4, "tools/call", {
            "name": "chat",
            "arguments": {
                "messages": [{"role": "user", "content": "用一句话介绍你自己"}],
                "model": "deepseek-v4-flash",
                "temperature": 0.5,
                "max_tokens": 100,
            },
        })
        if chat_resp.get("result", {}).get("isError"):
            print("[chat FAILED]", chat_resp)
            return 1
        content = chat_resp["result"]["content"]
        print("\n[chat reply]")
        for part in content:
            print(part["text"])
        joined = "".join(p["text"] for p in content)
        assert joined.strip(), "empty response"

        print("\nALL TESTS PASSED")
        return 0
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        stderr = proc.stderr.read().decode("utf-8", errors="ignore")
        if stderr.strip():
            print("\n--- server stderr ---")
            print(stderr)


if __name__ == "__main__":
    sys.exit(main())
