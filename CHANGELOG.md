# Changelog

All notable changes to `openai-compatible-mcp` are documented here. Versions
follow [Semantic Versioning](https://semver.org/).

## [0.2.23] - 2026-12-19

### Fixed (MCP stdio transport)
- **Newline-delimited framing**: `server.py` spoke LSP-style
  `Content-Length` framing, but the MCP spec requires one JSON-RPC message per
  line on stdin/stdout. Spec-compliant clients (Claude Desktop, Cursor, Claude
  Code, Codex) could not complete `initialize` against the old transport. The
  server now writes one message per line and still *accepts* legacy
  `Content-Length` frames on input for backwards compatibility.
- **Notifications are never answered**: every notification other than
  `notifications/initialized` (e.g. `notifications/cancelled`) used to get an
  error response with `id: null`, which is invalid JSON-RPC. Notifications and
  client→server responses are now silent.
- **Protocol version negotiation**: `initialize` echoes the client's requested
  version when supported (`2024-11-05` … `2025-11-25`) and otherwise falls back
  to the newest supported version, instead of always returning `2024-11-05`.
- **Server version** is read from the package (`__version__`) instead of a
  stale hard-coded `0.2.0`.

### Fixed (`--install-config` data loss)
- `~/.claude.json` and `~/.claude/settings.json` are now **merged** instead of
  overwritten wholesale. Previously `_write_claude_code_native_config` replaced
  both files with a minimal dict, irreversibly dropping `permissions`, `hooks`,
  `projects`, other `mcpServers` entries and any unrelated settings.
- Files are backed up once per run to `*.bak-<timestamp>` before the first
  rewrite, writes are atomic (temp file + `replace`), and unchanged files are
  skipped.
- Config files that exist but cannot be parsed are **skipped** with a warning
  instead of being replaced by defaults.

### Fixed (proxy)
- **No `pip install` at import time**: `proxy_server` used to run
  `pip install flask httpx` as an import side effect. It now raises a clear
  `ImportError` with install instructions, and `--proxy` exits with status 1.
  The dependencies are declared as the `[proxy]` extra in `pyproject.toml`.
- **No duplicated `/v1`**: `base_url`s that already end in `/v1` (OpenAI, Groq,
  OpenRouter, LM Studio, …) produced `/v1/v1/chat/completions`. Both the MCP
  client and the proxy now build the URL with `chat_completions_url()`.
- `map_model()` / `/v1/models` now read the live `_CFG_STATE`, so changing the
  model map via the web UI actually takes effect (previously the stale
  module-level `MODEL_MAP` / `DEFAULT_MODEL` were used).
- `_persist_config()` merges into the existing `proxy.json` instead of dropping
  hand-written keys such as `proxy_host`, `verbose` or `upstream_timeout`
  (writes are atomic now).
- Streaming upstream client is closed properly; removed a dead
  `Accept: "application/json" if False else "*/*"` expression.

### Fixed (wizard)
- **Single source of truth**: `setup/server.py` was a full copy of
  `wizard.py` and had already drifted (different `_merge_codex_config`
  ordering, missing `proxy.json` write). It is now a thin launcher that
  imports `openai_compatible_mcp.wizard`, so the two can no longer diverge.
  A regression test keeps `setup/index.html` and
  `src/openai_compatible_mcp/wizard_index.html` byte-identical.
- **Auto-start entries** pointed at `WIZARD_DIR/server.py`, a file that does
  not exist in the package. All three platforms now launch
  `python -m openai_compatible_mcp --wizard`.
- **API key no longer leaks into the process list**: the wizard's connection
  test embedded the key in a `python -c "..."` command line; it is now passed
  through the child process environment.

### Docs
- Documented the `[proxy]` extra, corrected the "zero dependency" claim (core
  only), the dual-mode description and the outdated project-structure /
  provider-name notes in `setup/README.md`.

### Tests
- `tests/test_unit.py`: new regression tests for newline framing, legacy
  framing compatibility, protocol negotiation, notification silence, URL
  building, `--install-config` merge/backup/skip behaviour, wizard asset sync
  and the setup launcher.
- `tests/smoke_test.py` now speaks newline-delimited JSON instead of copying
  the server's (previously wrong) framing.

## [0.2.22] - 2026-07-31

### Added
- **`xbcode` CLI alias**: Added `xbcode` as an alternative command name
  (same entry point as `openai-compatible-mcp`). Both commands are available
  after `pip install`.
- **Background proxy mode**: New `--proxy --background` flag starts the proxy
  as a detached background process on Windows (DETACHED_PROCESS). Includes:
  - `--status`: Check if the background proxy is running (PID + recent log tail)
  - `--stop`: Stop a running background proxy via `taskkill /F`
  - PID file at `~/.openai-compatible-mcp/proxy.pid`
  - Log file at `~/.openai-compatible-mcp/proxy.log`

### Fixed (proxy_server)
- **Hot-reload of API key / base URL**: `_upstream_headers()` and
  `_proxy_request()` now read `_CFG_STATE` via `_key()` / `_base()` accessors
  instead of stale module-level constants. Changes made via the web UI
  (`/api/key`, `/api/base-url`) now take effect immediately without a
  proxy restart.
- **Removed duplicate `_CONFIG_DIR` / `_CONFIG_PATH` definitions**: These
  were declared twice at module level, causing confusion.
- **Removed `globals()` mutations**: API handlers no longer write to
  `globals()["DEEPSEEK_API_KEY"]` / `globals()["DEEPSEEK_API_BASE"]`.
  All state is managed through `_CFG_STATE`.
- **Configurable proxy host/port**: `PROXY_HOST` / `PROXY_PORT` were hardcoded
  module-level constants. They are now part of `_CFG_STATE` and can be
  configured via `proxy.json`.
- **Graceful shutdown**: Added `signal.SIGINT` / `signal.SIGTERM` handlers
  for clean proxy teardown (PID cleanup, log flush).

### Fixed (tests)
- Updated `test_wizard_codex_uses_local_proxy_url` to match the v0.2.21
  implementation: provider key is `openai_compatible` (not
  `openai_compatible_mcp`), and no `[mcp_servers.*]` section is written.

## [0.2.21] - 2026-06-17

### Fixed (Codex config rewrite)
- **Provider rename**: `openai_compatible_mcp` → `openai_compatible`. Codex
  CLI 0.140+ reserves the `openai` prefix for built-in providers, so any
  custom provider whose name starts with `openai` triggers the error
  *"model_providers contains reserved built-in provider IDs: `openai`"*.
- **Stop writing `[mcp_servers.X]` by default**: When the wizard is used with
  Codex CLI (or any client that can talk to a running HTTP endpoint directly),
  launching a second `openai-compatible-mcp` sub-process via MCP causes a
  30-second `startup_timeout_sec` stall. Direct API mode (Codex → local proxy
  at `127.0.0.1:7878/v1`) avoids this entirely. The wizard still writes
  `[mcp_servers.X]` for Claude Desktop / Cursor / Claude Code (stdio MCP).
- **Use `api_key = "sk-..."` directly** instead of `experimental_bearer_token`.
  Codex 0.140+ still accepts both, but the latter is deprecated.

### Fixed (config cleanup)
- **Fixed model-line deduplication bug**: prior versions used `re.subn(...)`
  to *replace* all `model = "..."` lines with the new value — but if the file
  already had two `model =` lines, this turned them into two identical
  *new* lines, leaving duplicates. v0.2.21 first **strips all** `model =` /
  `model_provider =` lines, then **inserts exactly one** of each.
- **New `_strip_any_section(text, regex)` helper**: removes every section
  matching a regex, including all child sub-sections. Used to clear *any*
  `[model_providers.X]` and `[mcp_servers.X]` blocks regardless of name, so
  a re-Apply of the wizard never leaves duplicate sections behind.

## [0.2.20] - 2026-06-17

### Fixed
- `from . import __version__` raised `ImportError: attempted relative import
  with no known parent package` when the wizard was launched as a top-level
  script (e.g. `python wizard.py` in dev repos, or some IDE run-configs).
  Now the version import tries `.` first, then absolute, then hard-coded
  fallback — never NameError.

## [0.2.19] - 2026-06-17

### Fixed
- Wizard crashed immediately on startup with
  `NameError: name 're' is not defined` because v0.2.18's
  `_strip_invisible_chars` used a module-level `re` but `import re` was still
  inside the function it replaced. Now `import re` is at module top.
- **Port fallback**: if 8989 is busy (e.g. old wizard didn't shut down), the
  new wizard tries 8990..8998 and opens the browser to the chosen port.

## [0.2.18] - 2026-06-17

### Fixed
- **Real root cause of `Error loading config.toml: line 2:1: invalid
  unquoted key`**: a single ZWNBSP (U+FEFF) embedded as a regular character
  on line 2 of the user's `~/.codex/config.toml`. v0.2.16/17 only stripped a
  UTF-8 BOM at byte 0 of the file, not invisible characters in the middle of
  the text. v0.2.18 strips **all** of: C0/C1 control chars, soft hyphen,
  ZWSP/ZWNJ/ZWJ, LRM/RLM, LSEP/PSEP/NNBJ, math invisibles, ZWNBSP, specials,
  language tags.

## [0.2.17] - 2026-06-17

### Fixed
- **Three-layer BOM defense**: strip on read, strip on merge, strip on write.
  Any one of them missing would let a UTF-8 BOM slip through and break
  TOML parsing in Codex.
- **Written-by marker**: the wizard now prefixes every written config with
  `# written by openai-compatible-mcp vX.Y.Z (utf-8, no BOM)` so a user can
  open the file and immediately see which wizard version produced it.
- **Version number injected into wizard HTML title**, so opening
  <http://127.0.0.1:8989> shows e.g. `openai-compatible-mcp v0.2.17 · ...`
  in the browser tab — a sanity check that you're not running an old
  cached wizard.

## [0.2.16] - 2026-06-16

### Fixed
- Wizard no longer fails with `invalid unquoted key` when the existing
  `~/.codex/config.toml` starts with a UTF-8 BOM. PowerShell's
  `Set-Content -Encoding UTF8` adds a BOM, and the wizard was passing it
  through to `_atomic_write_text`, which the Codex TOML parser rejected.

## [0.2.15] - 2026-06-16

### Fixed
- Wizard's `_strip_toml_section` was removing only the main `[mcp_servers.X]`
  block, leaving child sections like `[mcp_servers.X.env]` orphaned. On the
  next re-Apply these would be re-added *on top of* the existing ones,
  producing `duplicate key "OPENAI_COMPATIBLE_MCP_API_KEY"` errors. The
  stripper now also removes every `[mcp_servers.X.*]` child.

## [0.2.14] - 2026-06-15

### Fixed
- Codex 0.140+ deprecates `wire_api = "chat"` and silently falls back to
  a non-streaming mode that loses tool calls. Wizard now writes
  `wire_api = "responses"` (which our local proxy `D:\AItext\codex\proxy`
  already supports via its `/v1/responses` route).

## [0.2.13] - 2026-06-14

### Added
- Initial Codex CLI support. Wizard now writes `~/.codex/config.toml`
  (in addition to Claude Desktop / Cursor) and **merges** with any existing
  sections rather than overwriting the file.

## [0.2.12] and earlier

Pre-Codex wizard releases. The wizard configured Claude Desktop and Cursor
only. See git history for details.
