"""openai-compatible-mcp setup wizard (repo entry point).

The wizard implementation lives in exactly one place:
`src/openai_compatible_mcp/wizard.py`. This file used to be a full copy of it
and silently drifted out of sync (different config-merge logic, missing
proxy.json write), so it is now only a thin launcher.

Usage (unchanged):
    python setup/server.py            # from a repo checkout
    python -m openai_compatible_mcp --wizard   # installed package
"""
from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent.parent / "src"
if _SRC.is_dir() and str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

try:
    from openai_compatible_mcp import wizard as _wizard
except ImportError as exc:  # pragma: no cover - env problem, not logic
    raise SystemExit(
        "找不到 openai_compatible_mcp 包。请在仓库根目录执行 `pip install -e .`，"
        "或直接运行 `python -m openai_compatible_mcp --wizard`。\n"
        f"(import error: {exc})"
    )

# 兼容历史上 `from server import configure_clients / PROVIDERS / main` 的调用方
PROVIDERS = _wizard.PROVIDERS
configure_clients = _wizard.configure_clients
detect_env = _wizard.detect_env
install_package = _wizard.install_package
install_autostart = _wizard.install_autostart
start_proxy_in_window = _wizard.start_proxy_in_window
start_claude_in_window = _wizard.start_claude_in_window
main = _wizard.main


if __name__ == "__main__":
    raise SystemExit(main())
