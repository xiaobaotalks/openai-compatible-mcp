"""Entry point: `python -m openai_compatible_mcp`.

新增辅助能力：
  *  `python -m openai_compatible_mcp --install-config`
       自动检测当前 Python 路径 / 操作系统，生成对应 MCP 客户端（Claude Desktop /
       Claude Code / Cursor）可用的配置文件，写入正确位置。
  *  `python -m openai_compatible_mcp --check`
       对本地环境做一次自检，把问题和建议打印到 stderr，便于排错。
  *  `python -m openai_compatible_mcp -v` （原 stdio MCP 服务模式，不变）
       启动时会先做一次自检并把结果写入 stderr（不污染 stdio 协议流）。
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

from . import __version__
from .client import ChatError, chat, extract_content, extract_reasoning, get_config, list_models
from .server import MCPServer, Tool

# ---------------------------------------------------------------------------
# Tool handlers
# ---------------------------------------------------------------------------
def tool_chat(arguments: dict) -> list:
    messages = arguments.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ValueError("`messages` must be a non-empty array of {role, content} objects")

    data = chat(
        messages=messages,
        model=arguments.get("model"),
        temperature=arguments.get("temperature"),
        max_tokens=arguments.get("max_tokens"),
        top_p=arguments.get("top_p"),
        stop=arguments.get("stop"),
        system=arguments.get("system"),
        include_reasoning=arguments.get("include_reasoning"),
    )
    content = extract_content(data)
    reasoning = extract_reasoning(data)
    usage = data.get("usage") or {}

    parts: list[dict] = []
    if reasoning:
        parts.append({
            "type": "text",
            "text": f"<think>\n{reasoning}\n</think>\n",
        })
    parts.append({
        "type": "text",
        "text": content,
    })
    usage_line = (
        f"\n\n---\nmodel: {data.get('model', '?')} | "
        f"prompt_tokens: {usage.get('prompt_tokens', '?')} | "
        f"completion_tokens: {usage.get('completion_tokens', '?')} | "
        f"total_tokens: {usage.get('total_tokens', '?')}"
    )
    parts.append({"type": "text", "text": usage_line})

    return {"content": parts, "isError": False}


def tool_list_models(_arguments: dict) -> list:
    info = list_models()
    body = (
        f"Default model: {info['default_model']}\n"
        f"Base URL:      {info['base_url']}\n\n"
        f"Aliases:\n" + "\n".join(f"  {k}  ->  {v}" for k, v in info["aliases"].items())
    )
    return {"content": [{"type": "text", "text": body}], "isError": False}


# ---------------------------------------------------------------------------
# Tool schemas
# ---------------------------------------------------------------------------
CHAT_SCHEMA = {
    "type": "object",
    "properties": {
        "messages": {
            "type": "array",
            "description": (
                "Conversation history. Each item is an object with `role` "
                "(`system`|`user`|`assistant`) and `content` (string)."
            ),
            "items": {
                "type": "object",
                "properties": {
                    "role": {"type": "string", "enum": ["system", "user", "assistant"]},
                    "content": {"type": "string"},
                },
                "required": ["role", "content"],
            },
        },
        "model": {
            "type": "string",
            "description": (
                "Model name or alias (e.g. `deepseek-v4-pro`, `deepseek-v4-flash`, "
                "`deepseek-r1`, `gpt-4o-mini`). Defaults to the configured default model."
            ),
        },
        "temperature": {
            "type": "number",
            "description": "Sampling temperature, 0-2. Lower = more deterministic.",
        },
        "max_tokens": {
            "type": "integer",
            "description": "Maximum tokens to generate.",
        },
        "top_p": {"type": "number", "description": "Nucleus sampling cutoff."},
        "stop": {
            "oneOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}],
            "description": "Stop sequences.",
        },
        "system": {
            "type": "string",
            "description": "System prompt, prepended to the conversation.",
        },
        "include_reasoning": {
            "type": "boolean",
            "description": (
                "If true and the model returns reasoning content (e.g. DeepSeek-R1), "
                "include it in the response wrapped in <think>...</think>."
            ),
        },
    },
    "required": ["messages"],
}

LIST_MODELS_SCHEMA = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
}


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def build_server(verbose: bool = False) -> MCPServer:
    def log(msg: str) -> None:
        if verbose:
            print(f"[openai-compatible-mcp] {msg}", file=sys.stderr, flush=True)

    server = MCPServer()
    server.set_logger(log)
    server.add_tool(Tool(
        name="chat",
        description=(
            "Send a chat completion request to a configured OpenAI-compatible API "
            "(DeepSeek by default) and return the assistant's reply. Use this whenever "
            "you need a single-shot LLM response inside a tool call."
        ),
        input_schema=CHAT_SCHEMA,
        handler=tool_chat,
    ))
    server.add_tool(Tool(
        name="list_models",
        description="List the configured default model and friendly model aliases.",
        input_schema=LIST_MODELS_SCHEMA,
        handler=tool_list_models,
    ))
    return server


# ---------------------------------------------------------------------------
# 环境自检 & 自动配置
# ---------------------------------------------------------------------------

def _python_exe() -> str:
    """返回当前解释器的真实可执行文件路径（优先 sys.executable）。"""
    exe = sys.executable
    if exe and Path(exe).is_file():
        return str(Path(exe).resolve())
    fallback = shutil.which("python") or shutil.which("python3") or "python"
    return fallback


def _selfcheck() -> dict:
    """对当前环境做一次自检，返回结构化结果（在 stderr 打印人类可读摘要）。"""
    cfg = get_config()
    exe = _python_exe()

    checks = {
        "python_path": exe,
        "python_version": platform.python_version(),
        "os": f"{platform.system()} ({platform.release()})",
        "module_loadable": False,
        "api_key_set": bool(cfg["api_key"]),
        "base_url": cfg["base_url"],
        "default_model": cfg["default_model"],
    }

    try:
        import openai_compatible_mcp  # noqa: F401
        checks["module_loadable"] = True
    except Exception:
        pass

    problems: list[str] = []
    fixes: list[str] = []

    if not checks["module_loadable"]:
        problems.append("当前 Python 解释器找不到 openai_compatible_mcp 模块")
        fixes.append(
            f"请用该解释器重新安装： "
            f"\"{exe}\" -m pip install -e <项目路径>"
        )

    if not checks["api_key_set"]:
        problems.append("未检测到 API Key 环境变量")
        fixes.append(
            "设置任意一个环境变量："
            "OPENAI_COMPATIBLE_MCP_API_KEY / DEEPSEEK_API_KEY / OPENAI_API_KEY"
        )

    checks["_problems"] = problems
    checks["_fixes"] = fixes
    return checks


def _print_selfcheck(log_fn: Callable[[str], None]) -> dict:
    info = _selfcheck()
    log_fn(f"Python: {info['python_path']} ({info['python_version']})")
    log_fn(f"OS: {info['os']}")
    log_fn(f"Base URL: {info['base_url']}  |  Default model: {info['default_model']}")
    log_fn(f"API key configured: {'YES' if info['api_key_set'] else 'NO'}")
    for p in info["_problems"]:
        log_fn(f"[问题] {p}")
    for f in info["_fixes"]:
        log_fn(f"[建议] {f}")
    return info


# -- 各客户端的配置文件路径 -----------------------------------------------

def _mcp_config_paths() -> list[tuple[str, Path]]:
    """返回 [(客户端名, 配置文件路径)] 的列表。Windows / macOS / Linux 都覆盖。"""
    system = platform.system().lower()
    home = Path.home()

    paths: list[tuple[str, Path]] = []

    if system.startswith("win") or system == "windows":
        appdata = Path(os.environ.get("APPDATA", home / "AppData" / "Roaming"))
        localappdata = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local"))
        paths += [
            ("claude_desktop", appdata / "Claude" / "claude_desktop_config.json"),
            ("claude_code",   home / ".claude" / "settings.json"),
            ("cursor",        home / ".cursor" / "mcp.json"),
        ]
    elif system == "darwin":
        paths += [
            ("claude_desktop", home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"),
            ("claude_code",   home / ".claude" / "settings.json"),
            ("cursor",        home / ".cursor" / "mcp.json"),
        ]
    else:  # Linux / others
        config = Path(os.environ.get("XDG_CONFIG_HOME", home / ".config"))
        paths += [
            ("claude_desktop", config / "Claude" / "claude_desktop_config.json"),
            ("claude_code",   home / ".claude" / "settings.json"),
            ("cursor",        home / ".cursor" / "mcp.json"),
        ]
    return paths


def _claude_code_extra_paths() -> dict[str, Path]:
    """返回 Claude Code 额外需要的文件路径（跳过登录引导的 .claude.json 等）。"""
    home = Path.home()
    return {
        "onboarding": home / ".claude.json",
        "settings": home / ".claude" / "settings.json",
    }


_CLAUDE_CODE_MODEL = "deepseek-v4-pro"
_CLAUDE_CODE_ANTHROPIC_BASE = "https://api.deepseek.com/anthropic"


def _claude_code_env(api_key: str) -> dict[str, str]:
    """Claude Code 走 DeepSeek 所需的 ANTHROPIC_* 环境变量。"""
    return {
        "ANTHROPIC_BASE_URL": _CLAUDE_CODE_ANTHROPIC_BASE,
        "ANTHROPIC_AUTH_TOKEN": api_key,
        "ANTHROPIC_API_KEY": "",
        "ANTHROPIC_MODEL": _CLAUDE_CODE_MODEL,
        "ANTHROPIC_DEFAULT_OPUS_MODEL": _CLAUDE_CODE_MODEL,
        "ANTHROPIC_DEFAULT_SONNET_MODEL": _CLAUDE_CODE_MODEL,
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": _CLAUDE_CODE_MODEL,
        "ANTHROPIC_SMALL_FAST_MODEL": _CLAUDE_CODE_MODEL,
        "CLAUDE_CODE_EFFORT_LEVEL": "max",
    }


def _merge_claude_code_settings(existing: dict, python_exe: str, api_key: str) -> dict:
    """把 DeepSeek 相关设置合并进 ~/.claude/settings.json，保留其余字段。"""
    merged = dict(existing or {})
    env = dict(merged.get("env") or {})
    env.update(_claude_code_env(api_key))
    merged["env"] = env
    merged["model"] = _CLAUDE_CODE_MODEL
    merged.setdefault("skipIntroduction", True)
    merged.setdefault("skipWelcome", True)
    return _merge_mcp_config(merged, python_exe, api_key)


def _merge_claude_code_onboarding(existing: dict, python_exe: str, api_key: str) -> dict:
    """把跳过登录引导的标记合并进 ~/.claude.json，保留其余字段。"""
    merged = dict(existing or {})
    merged["hasCompletedOnboarding"] = True
    return _merge_mcp_config(merged, python_exe, api_key)


def _write_claude_code_native_config(api_key: str, python_exe: str, dry_run: bool, log_fn: Callable[[str], None]) -> bool:
    """直接写入 Claude Code 原生配置（跳过登录 + 走 DeepSeek，不依赖环境变量）。

    1. ~/.claude.json         -> hasCompletedOnboarding + mcpServers（合并，保留原有 projects 等）
    2. ~/.claude/settings.json -> env + model + mcpServers（合并，保留 permissions / hooks 等）

    原配置会先备份；文件存在但无法解析时跳过，绝不覆盖。
    """
    paths = _claude_code_extra_paths()
    builders: dict[str, Callable[[dict], dict]] = {
        "onboarding": lambda existing: _merge_claude_code_onboarding(existing, python_exe, api_key),
        "settings": lambda existing: _merge_claude_code_settings(existing, python_exe, api_key),
    }

    any_written = False
    for name, build in builders.items():
        path = paths[name]
        existing = _read_json_object(path)
        if existing is None:
            log_fn(
                f"[claude_code/{name}] 跳过 - 无法解析 {path}；"
                f"为避免覆盖你的原配置，请先修好或移走该文件"
            )
            continue
        payload = build(existing)
        if dry_run:
            log_fn(f"[claude_code/{name}] (dry-run) 会写入: {path}")
            log_fn(json.dumps(payload, indent=2, ensure_ascii=False))
            continue
        try:
            if _write_json(path, payload, log_fn, f"claude_code/{name}"):
                any_written = True
        except PermissionError as e:
            log_fn(f"[claude_code/{name}] 权限不足 - {path}: {e}")
        except OSError as e:
            log_fn(f"[claude_code/{name}] 写入失败 - {path}: {e}")
    return any_written


def _make_mcp_entry(python_exe: str, api_key: str | None) -> dict:
    """生成一个标准 MCP 服务器定义块（可直接粘到 settings.json 的 mcpServers 里）。"""
    entry: dict[str, Any] = {
        "command": python_exe,
        "args": ["-m", "openai_compatible_mcp"],
    }
    if api_key:
        entry["env"] = {"DEEPSEEK_API_KEY": api_key}
    return entry


def _merge_mcp_config(existing: dict, python_exe: str, api_key: str | None) -> dict:
    """把 openai-compatible 服务器合并进已有的 mcpServers 配置，不破坏其他条目。"""
    merged = dict(existing or {})
    servers = dict(merged.get("mcpServers", {}) or {})
    servers["openai-compatible"] = _make_mcp_entry(python_exe, api_key)
    merged["mcpServers"] = servers
    return merged


# -- 安全的配置文件读写（合并 + 备份 + 原子写） -----------------------------

# 每个文件在本次进程里只备份一次（settings.json 可能被写两轮）
_BACKED_UP_PATHS: set[str] = set()


def _read_json_object(path: Path) -> dict[str, Any] | None:
    """读取 JSON 对象。

    文件不存在返回 {}；文件存在但无法解析返回 None —— 调用方在这种情况
    必须跳过写入，否则会不可逆地丢掉用户原配置。
    """
    if not path.is_file():
        return {}
    try:
        # utf-8-sig：容忍 Windows 工具写出的 BOM
        with path.open("r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _backup_once(path: Path, log_fn: Callable[[str], None]) -> None:
    """首次改写前保留一份 .bak-<时间戳>，便于用户回滚。"""
    key = str(path)
    if key in _BACKED_UP_PATHS or not path.is_file():
        return
    _BACKED_UP_PATHS.add(key)
    backup = path.with_name(f"{path.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
    try:
        shutil.copy2(path, backup)
        log_fn(f"[backup] 已备份原配置: {backup}")
    except OSError as e:
        log_fn(f"[backup] 备份失败(继续写入): {e}")


def _write_json(
    path: Path,
    data: dict,
    log_fn: Callable[[str], None],
    label: str,
) -> bool:
    """原子写入 JSON；内容与现有文件一致时跳过，返回是否真的写了。"""
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    try:
        if path.is_file() and path.read_text(encoding="utf-8") == text:
            log_fn(f"[{label}] 无变化，跳过: {path}")
            return False
    except OSError:
        pass
    _backup_once(path, log_fn)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)
    log_fn(f"[{label}] 已写入: {path}")
    return True


def _bg_dir() -> Path:
    return Path.home() / ".openai-compatible-mcp"


def _bg_pid_path() -> Path:
    return _bg_dir() / "proxy.pid"


def _bg_log_path() -> Path:
    return _bg_dir() / "proxy.log"


def _proxy_status() -> dict:
    """查询代理服务器状态。"""
    pid_path = _bg_pid_path()
    if not pid_path.exists():
        return {"running": False, "reason": "无 PID 文件"}
    try:
        pid = int(pid_path.read_text().strip())
    except (ValueError, OSError):
        return {"running": False, "reason": "PID 文件损坏"}

    if platform.system() == "Windows":
        result = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}"],
            capture_output=True, text=True, timeout=5,
        )
        if str(pid) in result.stdout:
            log_tail = ""
            log_path = _bg_log_path()
            if log_path.exists():
                try:
                    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                    log_tail = "\n".join(lines[-5:])
                except Exception:
                    pass
            return {"running": True, "pid": pid, "log": str(log_path), "log_tail": log_tail}
        return {"running": False, "reason": f"PID {pid} 进程不存在"}
    else:
        try:
            os.kill(pid, 0)
            return {"running": True, "pid": pid}
        except (OSError, ProcessLookupError):
            return {"running": False, "reason": f"PID {pid} 进程不存在"}


def _proxy_stop() -> bool:
    """停止后台代理。"""
    pid_path = _bg_pid_path()
    if not pid_path.exists():
        print("[openai-compatible-mcp] 无后台代理运行 (PID 文件不存在)", file=sys.stderr)
        return False
    try:
        pid = int(pid_path.read_text().strip())
    except (ValueError, OSError):
        print("[openai-compatible-mcp] PID 文件损坏,请手动删除", file=sys.stderr)
        pid_path.unlink(missing_ok=True)
        return False

    if platform.system() == "Windows":
        result = subprocess.run(
            ["taskkill", "/PID", str(pid), "/F"],
            capture_output=True, text=True, timeout=5,
        )
        if "SUCCESS" in result.stdout or result.returncode == 0:
            print(f"[openai-compatible-mcp] 已停止代理 (PID={pid})", file=sys.stderr)
            pid_path.unlink(missing_ok=True)
            return True
        print(f"[openai-compatible-mcp] 停止失败: {result.stdout} {result.stderr}", file=sys.stderr)
        return False
    else:
        try:
            os.kill(pid, 15)
            print(f"[openai-compatible-mcp] 已发送 SIGTERM 到 PID={pid}", file=sys.stderr)
            pid_path.unlink(missing_ok=True)
            return True
        except OSError as e:
            print(f"[openai-compatible-mcp] 停止失败: {e}", file=sys.stderr)
            return False


def _proxy_background_start(api_key: str | None) -> int:
    """以后台方式启动代理。"""
    pid_path = _bg_pid_path()
    status = _proxy_status()
    if status.get("running"):
        print(f"[openai-compatible-mcp] 代理已在运行 (PID={status['pid']})", file=sys.stderr)
        return 0

    _bg_dir().mkdir(parents=True, exist_ok=True)

    cmd = [sys.executable, "-m", "openai_compatible_mcp"]
    if api_key:
        cmd += ["--proxy", "--api-key", api_key]
    else:
        cmd += ["--proxy"]

    env = os.environ.copy()
    if api_key:
        env["DEEPSEEK_API_KEY"] = api_key

    creationflags = 0
    if platform.system() == "Windows":
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        DETACHED_PROCESS = 0x00000008
        creationflags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP

    log_path = _bg_log_path()
    log_fh = open(log_path, "a", encoding="utf-8")

    proc = subprocess.Popen(
        cmd,
        stdout=log_fh,
        stderr=log_fh,
        stdin=subprocess.DEVNULL,
        env=env,
        creationflags=creationflags if platform.system() == "Windows" else 0,
        close_fds=True if platform.system() != "Windows" else False,
    )

    pid_path.write_text(str(proc.pid))
    print(f"[openai-compatible-mcp] 代理已在后台启动 (PID={proc.pid})", file=sys.stderr)
    print(f"[openai-compatible-mcp] 日志文件: {log_path}", file=sys.stderr)
    print(f"[openai-compatible-mcp] 查看状态: xbcode --status", file=sys.stderr)
    print(f"[openai-compatible-mcp] 停止代理: xbcode --stop", file=sys.stderr)
    return 0


def _write_proxy_api_key(api_key: str, log_fn: Callable[[str], None]) -> bool:
    """把 DeepSeek API Key 写到 ~/.openai-compatible-mcp/proxy.json,
    供 `openai-compatible-mcp --proxy` 启动时读取。
    兼容 wizard 已经写过的字段(deepseek_api_key / base_url 等),只覆盖 key 那一项。"""
    import json
    proxy_dir = Path.home() / ".openai-compatible-mcp"
    proxy_path = proxy_dir / "proxy.json"
    try:
        proxy_dir.mkdir(parents=True, exist_ok=True)
        cfg: dict = {}
        if proxy_path.is_file():
            try:
                with proxy_path.open("r", encoding="utf-8") as f:
                    cfg = json.load(f) or {}
            except Exception as e:  # noqa: BLE001
                log_fn(f"proxy.json 解析失败(将被覆盖): {e}")
                cfg = {}
        cfg["deepseek_api_key"] = api_key
        cfg.setdefault("deepseek_api_base", "https://api.deepseek.com")
        cfg.setdefault("proxy_host", "127.0.0.1")
        cfg.setdefault("proxy_port", 7878)
        with proxy_path.open("w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
        log_fn(f"已写入 DeepSeek API Key -> {proxy_path}")
        log_fn("现在可以 `openai-compatible-mcp --proxy` 启动代理(无需再开浏览器)。")
        return True
    except Exception as e:  # noqa: BLE001
        log_fn(f"[错误] 写 proxy.json 失败: {e}")
        return False


def _install_config(target_client: str | None, api_key: str | None, dry_run: bool, log_fn: Callable[[str], None]) -> int:
    python_exe = _python_exe()

    cfg_key_from_env = get_config()["api_key"]
    effective_key = api_key or cfg_key_from_env
    if not effective_key:
        log_fn("[警告] 当前没有可用的 API Key。配置文件仍会生成，但 chat 工具暂时无法调用。")
        log_fn("       之后可在生成的配置文件里手动填入 env.DEEPSEEK_API_KEY。")

    log_fn(f"使用 Python: {python_exe}")

    # 处理各客户端的 MCP 配置（mcpServers 字段）
    targets = _mcp_config_paths()
    if target_client:
        targets = [(name, path) for name, path in targets if name == target_client]

    log_fn(f"MCP 注册到: " + ", ".join(name for name, _ in targets))

    any_written = False
    for name, path in targets:
        existing = _read_json_object(path)
        if existing is None:
            log_fn(
                f"[{name}] 跳过 - 无法解析 {path}；"
                f"为避免覆盖你的原配置，请先修好或移走该文件"
            )
            continue

        new_cfg = _merge_mcp_config(existing, python_exe, effective_key)

        if dry_run:
            log_fn(f"[{name}] (dry-run) 会写入: {path}")
            log_fn(json.dumps(new_cfg, indent=2, ensure_ascii=False))
            continue

        try:
            if _write_json(path, new_cfg, log_fn, name):
                any_written = True
        except PermissionError as e:
            log_fn(f"[{name}] 权限不足 - {path}: {e}")
        except OSError as e:
            log_fn(f"[{name}] 写入失败 - {path}: {e}")

    # 对 Claude Code 额外写入原生配置（跳过登录引导 + 走 DeepSeek 网关，不需要用户再手工建 JSON）
    if target_client is None or target_client == "claude_code":
        log_fn("")
        log_fn("→ 额外处理 Claude Code: 写入原生配置（跳过登录 + 接入 DeepSeek）")
        ok = _write_claude_code_native_config(effective_key or "", python_exe, dry_run, log_fn)
        if ok:
            any_written = True

    log_fn("")
    if dry_run:
        log_fn("dry-run 完成。去掉 --dry-run 后再次执行即可真正写入。")
    elif any_written:
        log_fn("完成！请重启你的 MCP 客户端（Claude Desktop / Claude Code / Cursor）使其加载新配置。")
        log_fn("Claude Code: 在终端输入 claude 启动，不要再点登录按钮。")
    else:
        log_fn("没有任何配置被写入，请检查上方日志。")

    # 顺便把 Key 同步到 ~/.openai-compatible-mcp/proxy.json,这样
    # `openai-compatible-mcp --proxy` 不用再开浏览器也能读。dry-run 模式不写。
    if not dry_run and effective_key:
        log_fn("")
        _write_proxy_api_key(effective_key, log_fn)
    return 0


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="openai-compatible-mcp",
        description="MCP server that bridges to OpenAI-compatible chat APIs (default: DeepSeek).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="Log diagnostics to stderr (does not interfere with the stdio MCP transport).",
    )

    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check",
        action="store_true",
        help="只做一次环境自检并输出到 stderr，不启动 MCP 服务器。",
    )
    mode.add_argument(
        "--wizard",
        action="store_true",
        help=(
            "启动图形化配置向导(浏览器自动打开 http://127.0.0.1:8989)。"
            "用于配置 Claude Code / Codex / Cursor 等客户端。"
        ),
    )
    mode.add_argument(
        "--install-config",
        action="store_true",
        help=(
            "自动检测当前 Python 路径并生成/更新 MCP 客户端的配置文件 "
            "(Claude Desktop / Claude Code / Cursor)。"
        ),
    )
    mode.add_argument(
        "--proxy",
        action="store_true",
        help=(
            "启动 Codex → DeepSeek 翻译代理(默认监听 127.0.0.1:7878)。"
            "需要额外依赖: pip install \"openai-compatible-mcp[proxy]\"。"
        ),
    )
    mode.add_argument(
        "--stop",
        action="store_true",
        help="停止后台运行的代理服务器(读取 PID 文件)。",
    )
    mode.add_argument(
        "--status",
        action="store_true",
        help="查看代理服务器运行状态(PID + 端口)。",
    )
    parser.add_argument(
        "--background", "-b",
        action="store_true",
        help="配合 --proxy 使用: 以后台方式启动代理(Windows 用 DETACHED_PROCESS)。",
    )
    parser.add_argument(
        "--client",
        choices=["claude_desktop", "claude_code", "cursor"],
        default=None,
        help="只针对某个客户端写入 / 展示配置（配合 --install-config 使用）。",
    )
    parser.add_argument(
        "--api-key",
        default=None,
        help=(
            "DeepSeek API Key。三种用法:"
            " (1) 单独传:写到 ~/.openai-compatible-mcp/proxy.json;"
            " (2) 配合 --install-config:同时写 MCP 客户端配置 + proxy.json;"
            " (3) 配合 --proxy:临时注入到环境变量(不落盘)。"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只打印将要写入的内容，不真正改文件（配合 --install-config 使用）。",
    )

    args = parser.parse_args(argv)

    def log(msg: str) -> None:
        print(f"[openai-compatible-mcp] {msg}", file=sys.stderr, flush=True)

    if args.check:
        _print_selfcheck(log)
        return 0

    if args.status:
        status = _proxy_status()
        if status.get("running"):
            print(f"[openai-compatible-mcp] 代理运行中 (PID={status['pid']})", file=sys.stderr)
            print(f"[openai-compatible-mcp] 日志: {status.get('log', '?')}", file=sys.stderr)
            if status.get("log_tail"):
                print(f"--- 最近日志 ---", file=sys.stderr)
                print(status["log_tail"], file=sys.stderr)
        else:
            print(f"[openai-compatible-mcp] 代理未运行 ({status.get('reason', '?')})", file=sys.stderr)
        return 0

    if args.stop:
        return 0 if _proxy_stop() else 1

    # 独立模式:`openai-compatible-mcp --api-key sk-xxx`(不带 --install-config
    # 也不带 --proxy),只把 key 写到 ~/.openai-compatible-mcp/proxy.json,
    # 之后任何 `openai-compatible-mcp --proxy` 都能读到。
    if args.api_key and not (args.install_config or args.proxy):
        ok = _write_proxy_api_key(args.api_key, log)
        return 0 if ok else 1

    if args.wizard:
        # 把 wizard.py 作为子进程跑,避免污染本进程的 stdio(MCP 协议流)。
        import subprocess as _sp
        wizard_py = Path(__file__).resolve().parent / "wizard.py"
        log(f"启动配置向导: {wizard_py}")
        try:
            rc = _sp.call([sys.executable, str(wizard_py)])
        except KeyboardInterrupt:
            rc = 0
        return rc

    if args.install_config:
        return _install_config(
            target_client=args.client,
            api_key=args.api_key,
            dry_run=args.dry_run,
            log_fn=log,
        )

    if args.proxy:
        if args.background:
            return _proxy_background_start(args.api_key)
        # 允许 --api-key 直接传 DeepSeek Key(免去打开浏览器向导的步骤);
        # 这里把 key 注入到 DEEPSEEK_API_KEY 环境变量,proxy_server 在
        # 启动时会优先读 env,fallback 到 ~/.openai-compatible-mcp/proxy.json。
        if args.api_key:
            os.environ["DEEPSEEK_API_KEY"] = args.api_key
            print(f"[openai-compatible-mcp] 已通过 --api-key 注入 DEEPSEEK_API_KEY", file=sys.stderr, flush=True)
        try:
            from openai_compatible_mcp import proxy_server
        except ImportError as e:
            # proxy_server 会给出"缺哪个包 / 怎么装"的提示，这里只负责友好退出
            print(f"[openai-compatible-mcp] {e}", file=sys.stderr)
            return 1
        try:
            proxy_server.main()
        except KeyboardInterrupt:
            pass
        return 0

    # 智能默认: 没传任何子命令, 并且 stdin 是 TTY, 并且没有 API key 环境变量
    # → 自动启动 wizard(避免用户在 PowerShell 傻等 MCP server 卡住)。
    has_key = bool(os.environ.get("OPENAI_COMPATIBLE_MCP_API_KEY")
                   or os.environ.get("DEEPSEEK_API_KEY")
                   or os.environ.get("OPENAI_API_KEY"))
    if sys.stdin.isatty() and not has_key and not args.verbose:
        log("未检测到 API key 环境变量,且未指定子命令。")
        log("将自动启动配置向导(127.0.0.1:8989);如要直接启动 MCP server 请设置 API key 或加 -v。")
        import subprocess as _sp
        wizard_py = Path(__file__).resolve().parent / "wizard.py"
        try:
            rc = _sp.call([sys.executable, str(wizard_py)])
        except KeyboardInterrupt:
            rc = 0
        return rc

    # 默认进入 MCP 服务器模式；启动前做一次自检到 stderr，方便排错
    _print_selfcheck(log)

    server = build_server(verbose=args.verbose)
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
