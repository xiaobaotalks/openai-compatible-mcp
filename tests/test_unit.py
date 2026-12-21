"""Unit tests that don't need network access."""
from __future__ import annotations

import json
import os
import platform
import subprocess
import sys
import threading
from pathlib import Path

# Allow running from the repo root without installing
REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from openai_compatible_mcp import client, server


def test_resolve_model_uses_alias():
    assert client.resolve_model("deepseek-v4-flash") == "deepseek-v4-flash"
    assert client.resolve_model("deepseek-r1") == "deepseek-reasoner"
    assert client.resolve_model("gpt-4o-mini") == "gpt-4o-mini"
    # unknown model passes through
    assert client.resolve_model("my-custom-model") == "my-custom-model"
    # empty / None falls back to default
    assert client.resolve_model(None) in (client.DEFAULT_MODEL, client.get_config()["default_model"])
    assert client.resolve_model("") in (client.DEFAULT_MODEL, client.get_config()["default_model"])


def test_get_config_defaults():
    import os
    saved = {k: os.environ.pop(k, None) for k in (
        "OPENAI_COMPATIBLE_MCP_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY",
        "OPENAI_COMPATIBLE_MCP_BASE_URL", "DEEPSEEK_API_BASE", "OPENAI_BASE_URL",
    )}
    try:
        cfg = client.get_config()
        assert cfg["api_key"] == ""
        assert cfg["base_url"].startswith("https://")
        assert cfg["default_model"]
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v


def test_chat_missing_api_key_raises():
    import os
    saved = {k: os.environ.pop(k, None) for k in (
        "OPENAI_COMPATIBLE_MCP_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY",
    )}
    try:
        try:
            client.chat([{"role": "user", "content": "hi"}])
        except client.ChatError as e:
            assert "API key" in str(e)
        else:
            raise AssertionError("expected ChatError")
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v


def test_server_initialization_message():
    s = server.MCPServer()
    s.add_tool(server.Tool(
        name="ping",
        description="no-op",
        input_schema={"type": "object", "properties": {}},
        handler=lambda _a: {"content": [{"type": "text", "text": "pong"}], "isError": False},
    ))
    resp = s._handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert resp["result"]["serverInfo"]["name"] == "openai-compatible-mcp"
    assert "tools" in resp["result"]["capabilities"]


def test_server_tools_list():
    s = server.MCPServer()
    s.add_tool(server.Tool("a", "A", {"type": "object"}, lambda _a: {"content": []}))
    s.add_tool(server.Tool("b", "B", {"type": "object"}, lambda _a: {"content": []}))
    resp = s._handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    assert sorted(t["name"] for t in resp["result"]["tools"]) == ["a", "b"]


def test_server_call_tool_success_and_error():
    def boom(_a):
        raise RuntimeError("nope")
    s = server.MCPServer()
    s.add_tool(server.Tool("ok", "", {"type": "object"}, lambda _a: {"content": [{"type": "text", "text": "ok"}]}))
    s.add_tool(server.Tool("bad", "", {"type": "object"}, boom))
    ok = s._handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "ok", "arguments": {}}})
    assert ok["result"]["content"][0]["text"] == "ok"
    err = s._handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "bad", "arguments": {}}})
    assert err["result"]["isError"] is True
    assert "nope" in err["result"]["content"][0]["text"]


def test_server_unknown_method():
    s = server.MCPServer()
    r = s._handle({"jsonrpc": "2.0", "id": 9, "method": "wat", "params": {}})
    assert r["error"]["code"] == -32601


def test_server_notifications_return_none():
    s = server.MCPServer()
    r = s._handle({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
    assert r is None


def test_wizard_claude_code_writes_both_files(tmp_path, monkeypatch):
    """wizard must write BOTH ~/.claude.json (mcpServers + skip login)
    AND ~/.claude/settings.json (env vars / ANTHROPIC_BASE_URL).
    Earlier versions only wrote ~/.claude.json, so Claude Code still tried
    api.anthropic.com and the user got a login prompt.
    """
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "setup"))
    from server import configure_clients  # type: ignore

    result = configure_clients(
        provider="deepseek",
        api_key="sk-test",
        base_url="https://api.deepseek.com",
        model="deepseek-v4-pro",
        clients=["claude_code"],
        method="python",
    )

    import json
    claude_json = tmp_path / ".claude.json"
    settings_json = tmp_path / ".claude" / "settings.json"

    assert str(claude_json) in result["files_written"]
    assert str(settings_json) in result["files_written"]

    cj = json.loads(claude_json.read_text(encoding="utf-8"))
    assert cj["hasCompletedOnboarding"] is True
    assert cj["numStartups"] >= 1
    assert "openai-compatible" in cj.get("mcpServers", {})

    sj = json.loads(settings_json.read_text(encoding="utf-8"))
    env = sj.get("env", {})
    assert env.get("ANTHROPIC_BASE_URL") == "https://api.deepseek.com/anthropic"
    assert env.get("ANTHROPIC_AUTH_TOKEN") == "sk-test"
    assert env.get("ANTHROPIC_API_KEY") == ""
    assert env.get("ANTHROPIC_MODEL") == "deepseek-v4-pro"
    assert "openai-compatible" in sj.get("mcpServers", {})


def test_wizard_codex_uses_local_proxy_url(tmp_path, monkeypatch):
    """Codex 必须走本地代理 http://127.0.0.1:7878,
    v0.2.21:provider_key 改为 'openai_compatible'(避开 codex 内置冲突),
    不再写 [mcp_servers.*] 段(代理已独立运行),用 api_key 直接嵌入。
    """
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr("platform.system", lambda: "Linux")

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "setup"))
    from server import configure_clients  # type: ignore

    result = configure_clients(
        provider="deepseek",
        api_key='sk-"weird"',
        base_url="https://api.deepseek.com",
        model="deepseek-v4-pro",
        clients=["codex"],
        method="python",
        codex_base_url="http://127.0.0.1:7878",
    )

    toml = (tmp_path / ".codex" / "config.toml").read_text(encoding="utf-8")

    # Codex 顶层字段
    assert 'model = "deepseek-v4-pro"' in toml
    assert 'model_provider = "openai_compatible"' in toml

    # Codex 原生 [model_providers.*]
    assert "[model_providers.openai_compatible]" in toml
    assert "base_url" in toml and "127.0.0.1:7878" in toml
    assert "127.0.0.1:7878/v1" in toml  # 自动补 /v1
    assert 'api_key = "sk-\\"weird\\""' in toml  # 嵌 key,带转义

    # v0.2.21:不再写 [mcp_servers.*] 段(代理独立运行)
    assert "[mcp_servers.openai_compatible]" not in toml
    assert "OPENAI_COMPATIBLE_MCP" not in toml

    # 包含引号转义
    assert 'sk-\\"weird\\"' in toml


# ---------------------------------------------------------------------------
# stdio transport (MCP spec: newline-delimited JSON)
# ---------------------------------------------------------------------------

def _spawn_stdio_server():
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO / "src")
    env["PYTHONUNBUFFERED"] = "1"
    return subprocess.Popen(
        [sys.executable, "-m", "openai_compatible_mcp"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
        cwd=str(REPO),
    )


def _readline(proc: subprocess.Popen, timeout: float = 20.0) -> bytes:
    """readline with a timeout so a transport bug fails instead of hanging."""
    box: dict[str, bytes] = {}
    reader = threading.Thread(target=lambda: box.update(line=proc.stdout.readline()), daemon=True)
    reader.start()
    reader.join(timeout)
    assert not reader.is_alive(), "server did not answer within the timeout"
    return box["line"]


def test_stdio_transport_is_newline_delimited():
    """MCP 规范要求 stdin/stdout 逐行 JSON；旧版 Content-Length 分帧客户端连不上。"""
    proc = _spawn_stdio_server()
    try:
        init_msg = {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "0"},
            },
        }
        proc.stdin.write(json.dumps(init_msg).encode("utf-8") + b"\n")
        proc.stdin.flush()

        raw = _readline(proc)
        assert raw.endswith(b"\n"), "response must be newline-terminated"
        body = raw.strip()
        assert b"\n" not in body, "a message must not contain embedded newlines"
        resp = json.loads(body)
        assert resp["id"] == 1
        assert resp["result"]["protocolVersion"] == "2025-06-18"

        # 通知不应产生任何响应
        proc.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        proc.stdin.write(b'{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}\n')
        proc.stdin.flush()
        tools = json.loads(_readline(proc).strip())
        assert tools["id"] == 2
        assert sorted(t["name"] for t in tools["result"]["tools"]) == ["chat", "list_models"]
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_stdio_transport_still_accepts_legacy_content_length_framing():
    """<=0.2.22 的客户端用 Content-Length 分帧；仍要能连上（只读兼容）。"""
    proc = _spawn_stdio_server()
    try:
        payload = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}).encode("utf-8")
        proc.stdin.write(
            f"Content-Length: {len(payload)}\r\n\r\n".encode("ascii") + payload
        )
        proc.stdin.flush()
        assert json.loads(_readline(proc).strip())["id"] == 7
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_server_negotiates_protocol_version():
    s = server.MCPServer()
    supported = server.SUPPORTED_PROTOCOL_VERSIONS
    for version in supported:
        resp = s._handle({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": version},
        })
        assert resp["result"]["protocolVersion"] == version

    # 客户端要求不支持的版本 -> 回落到最新支持版本
    resp = s._handle({
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "1999-01-01"},
    })
    assert resp["result"]["protocolVersion"] == supported[-1]


def test_server_never_answers_notifications():
    s = server.MCPServer()
    # 未知通知也必须是静默的（回错误会破坏 JSON-RPC 通知语义）
    assert s._handle({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {}}) is None
    # 客户端发来的响应（没有 method）同样不该被回应
    assert s._handle({"jsonrpc": "2.0", "id": 3, "result": {}}) is None


# ---------------------------------------------------------------------------
# URL building
# ---------------------------------------------------------------------------

def test_chat_completions_url_avoids_duplicate_v1():
    assert client.chat_completions_url("https://api.deepseek.com") == (
        "https://api.deepseek.com/v1/chat/completions"
    )
    assert client.chat_completions_url("https://api.openai.com/v1") == (
        "https://api.openai.com/v1/chat/completions"
    )
    assert client.chat_completions_url("http://127.0.0.1:1234/v1/") == (
        "http://127.0.0.1:1234/v1/chat/completions"
    )
    assert client.chat_completions_url("https://x.example/v1/chat/completions") == (
        "https://x.example/v1/chat/completions"
    )


# ---------------------------------------------------------------------------
# --install-config must never destroy existing user config
# ---------------------------------------------------------------------------

def _isolate_home(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    for name in ("OPENAI_COMPATIBLE_MCP_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)


def test_install_config_preserves_existing_claude_config(tmp_path, monkeypatch):
    """~/.claude.json 与 ~/.claude/settings.json 必须合并，而不是整份覆盖。"""
    _isolate_home(tmp_path, monkeypatch)

    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({
        "permissions": {"allow": ["Bash(ls:*)"]},
        "env": {"MY_OWN_VAR": "keep-me"},
        "hooks": {"Stop": []},
    }), encoding="utf-8")

    onboarding = tmp_path / ".claude.json"
    onboarding.write_text(json.dumps({
        "projects": {"/tmp/proj": {"history": ["x"]}},
        "mcpServers": {"other-server": {"command": "other"}},
    }), encoding="utf-8")

    from openai_compatible_mcp import __main__ as cli
    rc = cli._install_config(
        target_client="claude_code",
        api_key="sk-test",
        dry_run=False,
        log_fn=lambda _m: None,
    )
    assert rc == 0

    new_settings = json.loads(settings.read_text(encoding="utf-8"))
    assert new_settings["permissions"] == {"allow": ["Bash(ls:*)"]}
    assert new_settings["hooks"] == {"Stop": []}
    assert new_settings["env"]["MY_OWN_VAR"] == "keep-me"
    assert new_settings["env"]["ANTHROPIC_AUTH_TOKEN"] == "sk-test"
    assert new_settings["env"]["ANTHROPIC_BASE_URL"] == "https://api.deepseek.com/anthropic"
    assert new_settings["mcpServers"] and "openai-compatible" in new_settings["mcpServers"]

    new_onboarding = json.loads(onboarding.read_text(encoding="utf-8"))
    assert new_onboarding["projects"] == {"/tmp/proj": {"history": ["x"]}}
    assert new_onboarding["hasCompletedOnboarding"] is True
    assert new_onboarding["mcpServers"]["other-server"] == {"command": "other"}

    # 原文件留了可回滚的备份
    assert list((tmp_path / ".claude").glob("settings.json.bak-*"))


def test_install_config_skips_unparsable_config(tmp_path, monkeypatch):
    """配置文件存在但解析不了时，必须跳过而不是用默认值覆盖。"""
    _isolate_home(tmp_path, monkeypatch)

    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text("{ this is not json", encoding="utf-8")

    from openai_compatible_mcp import __main__ as cli
    rc = cli._install_config(
        target_client="claude_code",
        api_key="sk-test",
        dry_run=False,
        log_fn=lambda _m: None,
    )
    assert rc == 0
    assert settings.read_text(encoding="utf-8") == "{ this is not json"


# ---------------------------------------------------------------------------
# Wizard duplication guard
# ---------------------------------------------------------------------------

def test_wizard_assets_are_in_sync():
    """setup/index.html 与打包用的 wizard_index.html 必须保持一致。"""
    a = REPO / "setup" / "index.html"
    b = REPO / "src" / "openai_compatible_mcp" / "wizard_index.html"
    assert a.read_bytes() == b.read_bytes(), (
        "两份向导页面已分叉：请同步 setup/index.html 与 "
        "src/openai_compatible_mcp/wizard_index.html"
    )


def test_setup_server_is_thin_launcher():
    """setup/server.py 只是启动器；逻辑只能存在于 wizard.py 一份。"""
    text = (REPO / "setup" / "server.py").read_text(encoding="utf-8")
    assert "def configure_clients" not in text
    assert "openai_compatible_mcp import wizard" in text


if __name__ == "__main__":
    test_resolve_model_uses_alias()
    test_get_config_defaults()
    test_chat_missing_api_key_raises()
    test_server_initialization_message()
    test_server_tools_list()
    test_server_call_tool_success_and_error()
    test_server_unknown_method()
    test_server_notifications_return_none()
    print("All unit tests passed.")