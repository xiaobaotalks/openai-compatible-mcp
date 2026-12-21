#!/usr/bin/env python3
"""openai-compatible-mcp 0.2.23 改动验证脚本。

只使用 Python 标准库（3.9+），Windows / macOS / Linux 均可直接运行。
从仓库根目录执行：

    python verify-pack/verify_changes.py

输出的每一项都是 PASS / FAIL / SKIP，并在结尾给出汇总与建议。
同时会在脚本同目录写入 verify-report.txt（完整输出，便于回传）。

选项:
    --repo PATH      指定仓库根（默认自动向上查找 pyproject.toml + src/）
    --keep           保留临时目录（排查失败时用）
    --report PATH    自定义报告路径
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.request
from pathlib import Path

MIN_PY = (3, 9)
EXPECTED_VERSION = "0.2.23"
PROTOCOL = "2025-06-18"


# ---------------------------------------------------------------------------
# 输出 / 报告
# ---------------------------------------------------------------------------
class Reporter:
    def __init__(self) -> None:
        self.results: list[tuple[str, str, str]] = []
        self.lines: list[str] = []

    def line(self, text: str = "") -> None:
        print(text, flush=True)
        self.lines.append(text)

    def detail(self, text: str) -> None:
        for raw in str(text).splitlines():
            self.line("        " + raw)

    def record(self, status: str, name: str, detail: str = "") -> None:
        self.results.append((status, name, detail))
        self.line("[%s] %s" % (status, name))
        if detail:
            self.detail(detail)

    def passed(self, name: str, detail: str = "") -> None:
        self.record("PASS", name, detail)

    def failed(self, name: str, detail: str = "") -> None:
        self.record("FAIL", name, detail)

    def skipped(self, name: str, detail: str = "") -> None:
        self.record("SKIP", name, detail)

    def summary(self) -> int:
        p = sum(1 for s, _, _ in self.results if s == "PASS")
        f = sum(1 for s, _, _ in self.results if s == "FAIL")
        k = sum(1 for s, _, _ in self.results if s == "SKIP")
        self.line("")
        self.line("=" * 72)
        self.line("汇总: PASS=%d  FAIL=%d  SKIP=%d  共 %d 项" % (p, f, k, len(self.results)))
        for status, name, _ in self.results:
            self.line("  %-4s  %s" % (status, name))
        if f:
            self.line("")
            self.line("结论: 存在 FAIL，请把 verify-report.txt 回传。")
        else:
            self.line("")
            self.line("结论: 没有 FAIL。SKIP 项表示本机缺少依赖或 API Key，属预期。")
        self.line("=" * 72)
        return 1 if f else 0


REPORT = Reporter()


def mask_secrets(text: str, secrets: list[str]) -> str:
    out = str(text)
    for s in secrets:
        if s and len(s) >= 6:
            out = out.replace(s, s[:4] + "***")
    return out


# ---------------------------------------------------------------------------
# 子进程 / HTTP 小工具
# ---------------------------------------------------------------------------
def child_env(repo: Path, home: Path | None = None) -> dict:
    env = os.environ.copy()
    src = str(repo / "src")
    old = env.get("PYTHONPATH")
    env["PYTHONPATH"] = src + (os.pathsep + old if old else "")
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    # 避免向导自动弹浏览器时把终端搞乱（POSIX 生效；Windows 可能仍会弹一次）
    env.setdefault("BROWSER", "echo")
    if home is not None:
        env["HOME"] = str(home)
        env["USERPROFILE"] = str(home)          # Windows 的 Path.home()
        env["XDG_CONFIG_HOME"] = str(home / ".config")
        env["APPDATA"] = str(home / "AppData" / "Roaming")
        env["LOCALAPPDATA"] = str(home / "AppData" / "Local")
    return env


def run(
    cmd: list,
    cwd: Path,
    env: dict,
    timeout: float = 120.0,
) -> tuple:
    """返回 (returncode, stdout, stderr)，文本模式。"""
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except FileNotFoundError as e:
        return 127, "", str(e)
    except subprocess.TimeoutExpired:
        return 124, "", "timeout after %ss" % timeout


def spawn(cmd: list, cwd: Path, env: dict) -> subprocess.Popen:
    """以管道方式启动（用于 stdio 会话，需要读写管道）。"""
    kwargs = dict(
        cwd=str(cwd),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    if sys.platform == "win32":
        # 避免给每个子进程弹一个控制台窗口
        kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
    else:
        # 单独进程组，便于连同向导拉起的子进程一起结束
        kwargs["start_new_session"] = True
    return subprocess.Popen(cmd, **kwargs)


def spawn_daemon(cmd: list, cwd: Path, env: dict, log_path: Path) -> tuple:
    """启动常驻进程：stdout/stderr 写日志文件。

    关键点：不能给这类进程接管道 —— 它们可能再 fork 子进程继承管道，
    父进程退出后管道不关闭，读取会永久阻塞。日志文件没有这个问题。
    """
    log_fh = open(log_path, "w", encoding="utf-8", errors="replace")
    kwargs = dict(
        cwd=str(cwd),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=log_fh,
        stderr=subprocess.STDOUT,
    )
    if sys.platform == "win32":
        kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)
    return proc, log_fh


def _kill_tree(proc: subprocess.Popen) -> None:
    """结束进程及其子进程（向导会再拉起 wizard.py）。"""
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True, timeout=15,
            )
        except Exception:
            pass
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
    try:
        proc.wait(timeout=8)
    except subprocess.TimeoutExpired:
        try:
            if sys.platform != "win32":
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            else:
                proc.kill()
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def stop_proc(proc: subprocess.Popen | None, log_path: Path | None = None) -> str:
    """结束子进程，返回诊断信息（管道 stderr 或日志文件尾部）。"""
    if proc is None:
        return ""
    if log_path is not None:
        _kill_tree(proc)
        try:
            return log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
    # stdio 场景：没有子进程，可以安全读管道
    try:
        if proc.stdin and not proc.stdin.closed:
            proc.stdin.close()
    except Exception:
        pass
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
    try:
        return proc.stderr.read() if proc.stderr else ""
    except Exception:
        return ""


def read_line(proc: subprocess.Popen, timeout: float = 20.0) -> str:
    """带超时的 readline；超时抛 RuntimeError，避免脚本卡死。"""
    box: dict = {}
    worker = threading.Thread(
        target=lambda: box.update(line=proc.stdout.readline()), daemon=True
    )
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise RuntimeError("等待服务器输出超时（%.0fs）" % timeout)
    return box.get("line", "")


def http_json(url: str, payload: dict | None = None, timeout: float = 3.0) -> dict:
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def http_text(url: str, timeout: float = 3.0) -> tuple:
    req = urllib.request.Request(url, headers={"Accept": "text/html"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read().decode("utf-8", errors="replace")


def wait_http(port: int, path: str, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            http_json("http://127.0.0.1:%d%s" % (port, path), timeout=1.5)
            return True
        except Exception:
            time.sleep(0.4)
    return False


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def tail(text: str, limit: int = 25) -> str:
    lines = [ln for ln in str(text).strip().splitlines() if ln.strip()]
    return "\n".join(lines[-limit:])


def find_repo(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).resolve()
    start = Path(__file__).resolve().parent
    for cand in [start] + list(start.parents):
        if (cand / "pyproject.toml").is_file() and (
            cand / "src" / "openai_compatible_mcp" / "server.py"
        ).is_file():
            return cand
    raise SystemExit("找不到仓库根（需要 pyproject.toml 与 src/openai_compatible_mcp/）。"
                     "请用 --repo 指定。")


# ---------------------------------------------------------------------------
# 检查 1：包版本 / URL 拼接 / 协议版本常量
# ---------------------------------------------------------------------------
def check_package(repo: Path) -> None:
    name = "包导入与关键 API（版本、URL 拼接、协议版本表）"
    code = r"""
import sys
from openai_compatible_mcp import __version__
from openai_compatible_mcp.client import chat_completions_url
from openai_compatible_mcp.server import SUPPORTED_PROTOCOL_VERSIONS

cases = {
    "https://api.deepseek.com": "https://api.deepseek.com/v1/chat/completions",
    "https://api.openai.com/v1": "https://api.openai.com/v1/chat/completions",
    "http://127.0.0.1:1234/v1/": "http://127.0.0.1:1234/v1/chat/completions",
}
bad = {k: chat_completions_url(k) for k, v in cases.items() if chat_completions_url(k) != v}
print("VERSION=" + __version__)
print("PROTOCOLS=" + ",".join(SUPPORTED_PROTOCOL_VERSIONS))
if bad:
    print("URL_MISMATCH=" + repr(bad))
    sys.exit(3)
if "2025-06-18" not in SUPPORTED_PROTOCOL_VERSIONS:
    print("MISSING_PROTOCOL=2025-06-18")
    sys.exit(4)
"""
    rc, out, err = run([sys.executable, "-c", code], repo, child_env(repo), 60)
    if rc != 0:
        REPORT.failed(name, "导入/断言失败（说明 patch 未完整应用或 PYTHONPATH 异常）\n"
                             + tail(out + "\n" + err))
        return
    version = ""
    for line in out.splitlines():
        if line.startswith("VERSION="):
            version = line.split("=", 1)[1].strip()
    if version != EXPECTED_VERSION:
        REPORT.failed(name, "包版本为 %r，预期 %r —— 确认 patch 已应用、且没有被旧版覆盖"
                      % (version, EXPECTED_VERSION))
        return
    REPORT.passed(name, "版本=%s；三种 base_url 拼接均正确（无 /v1/v1）；协议版本表含 %s"
                  % (version, PROTOCOL))


# ---------------------------------------------------------------------------
# 检查 2：pytest
# ---------------------------------------------------------------------------
def check_pytest(repo: Path) -> None:
    name = "pytest 全量单元测试"
    rc, out, err = run(
        [sys.executable, "-m", "pytest", "tests/test_unit.py", "-q"],
        repo, child_env(repo), 300,
    )
    combined = out + "\n" + err
    if "No module named pytest" in combined or "No module named 'pytest'" in combined:
        REPORT.skipped(name, "本机未安装 pytest。安装后重跑：\n"
                             "  %s -m pip install pytest   （或 %s -m pip install -e \".[dev]\"）"
                      % (sys.executable, sys.executable))
        return
    if rc == 0:
        last = [ln for ln in combined.splitlines() if "passed" in ln]
        REPORT.passed(name, last[-1] if last else "pytest 返回 0")
        return
    REPORT.failed(name, "pytest 返回码 %s\n%s" % (rc, tail(combined, 40)))


# ---------------------------------------------------------------------------
# 检查 3：MCP stdio 逐行 JSON 会话
# ---------------------------------------------------------------------------
def check_stdio(repo: Path) -> None:
    name = "MCP stdio 会话（逐行 JSON：initialize → 通知 → list_models → ping → 未知工具）"
    proc = None
    try:
        proc = spawn([sys.executable, "-m", "openai_compatible_mcp"], repo, child_env(repo))

        def send(obj: dict) -> None:
            proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
            proc.stdin.flush()

        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": PROTOCOL,
            "capabilities": {},
            "clientInfo": {"name": "verify-pack", "version": "1"},
        }})
        raw1 = read_line(proc)
        if not raw1:
            raise RuntimeError("initialize 无任何输出（服务器提前退出？）")
        if not raw1.endswith("\n"):
            raise RuntimeError("响应不是以换行结尾，分帧不符合 MCP 规范")
        if "Content-Length" in raw1:
            raise RuntimeError("响应里仍出现 Content-Length，说明跑的仍是旧代码")
        init = json.loads(raw1)
        result = init.get("result") or {}
        if result.get("protocolVersion") != PROTOCOL:
            raise RuntimeError("协议版本未回显：%r" % result.get("protocolVersion"))
        server_info = result.get("serverInfo") or {}
        if "tools" not in (result.get("capabilities") or {}):
            raise RuntimeError("capabilities 里没有 tools")

        # 通知不应产生任何响应：紧接着发 list_models，下一条输出必须是它的响应
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
              "params": {"name": "list_models", "arguments": {}}})
        raw2 = read_line(proc)
        msg2 = json.loads(raw2)
        if msg2.get("id") != 2:
            raise RuntimeError("notification 之后收到了意外响应（id=%r），通知被错误回复"
                               % msg2.get("id"))
        text = "".join(part.get("text", "") for part in msg2["result"]["content"])
        if "deepseek-v4-pro" not in text:
            raise RuntimeError("list_models 输出里没有默认模型 deepseek-v4-pro")

        send({"jsonrpc": "2.0", "id": 3, "method": "ping"})
        msg3 = json.loads(read_line(proc))
        if msg3.get("result") != {}:
            raise RuntimeError("ping 返回异常: %r" % msg3)

        send({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
              "params": {"name": "no-such-tool", "arguments": {}}})
        msg4 = json.loads(read_line(proc))
        if (msg4.get("error") or {}).get("code") != -32601:
            raise RuntimeError("未知工具未返回 -32601: %r" % msg4)

        REPORT.passed(
            name,
            "serverInfo=%s v%s；协议=%s；通知静默；未知工具 = -32601"
            % (server_info.get("name"), server_info.get("version"),
               result.get("protocolVersion")),
        )
    except Exception as e:  # noqa: BLE001
        err = stop_proc(proc)
        proc = None
        REPORT.failed(name, "%s\n--- 服务器 stderr ---\n%s" % (e, tail(err, 20)))
    finally:
        stop_proc(proc)


# ---------------------------------------------------------------------------
# 检查 4：--install-config 合并 / 备份 / 幂等
# ---------------------------------------------------------------------------
def check_install_config_merge(repo: Path, workdir: Path) -> None:
    name = "--install-config 合并现有配置 + 备份 + 二次运行幂等"
    home = workdir / "home-merge"
    claude_dir = home / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    settings = claude_dir / "settings.json"
    onboarding = home / ".claude.json"
    settings.write_text(json.dumps({
        "permissions": {"allow": ["Bash(ls:*)"]},
        "env": {"KEEP_ME": "1"},
        "hooks": {"Stop": []},
    }, indent=2), encoding="utf-8")
    onboarding.write_text(json.dumps({
        "projects": {"/tmp/proj": {"history": ["x"]}},
        "mcpServers": {"other-server": {"command": "other"}},
    }, indent=2), encoding="utf-8")

    cmd = [sys.executable, "-m", "openai_compatible_mcp", "--install-config",
           "--client", "claude_code", "--api-key", "sk-verify-placeholder"]
    rc, out, err = run(cmd, repo, child_env(repo, home), 120)
    combined = out + "\n" + err
    if rc != 0:
        REPORT.failed(name, "退出码 %s\n%s" % (rc, tail(combined)))
        return

    try:
        new_settings = json.loads(settings.read_text(encoding="utf-8"))
        new_onboarding = json.loads(onboarding.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        REPORT.failed(name, "写出的 JSON 无法解析: %s" % e)
        return

    problems = []
    if new_settings.get("permissions") != {"allow": ["Bash(ls:*)"]}:
        problems.append("settings.json 的 permissions 被破坏")
    if new_settings.get("hooks") != {"Stop": []}:
        problems.append("settings.json 的 hooks 被破坏")
    if (new_settings.get("env") or {}).get("KEEP_ME") != "1":
        problems.append("settings.json 原有的 env.KEEP_ME 丢失")
    if (new_settings.get("env") or {}).get("ANTHROPIC_AUTH_TOKEN") != "sk-verify-placeholder":
        problems.append("settings.json 未写入 ANTHROPIC_AUTH_TOKEN")
    servers = new_settings.get("mcpServers") or {}
    if "openai-compatible" not in servers:
        problems.append("settings.json 缺少 openai-compatible 服务器")
    if new_onboarding.get("projects") != {"/tmp/proj": {"history": ["x"]}}:
        problems.append("~/.claude.json 的 projects 被破坏")
    if (new_onboarding.get("mcpServers") or {}).get("other-server") != {"command": "other"}:
        problems.append("~/.claude.json 原有 mcpServers 条目丢失")
    if new_onboarding.get("hasCompletedOnboarding") is not True:
        problems.append("~/.claude.json 未写入 hasCompletedOnboarding")

    backups = sorted(claude_dir.glob("settings.json.bak-*"))
    if not backups:
        problems.append("没有生成 settings.json.bak-* 备份")

    # 二次运行：应无变化（不再新增备份）
    rc2, out2, err2 = run(cmd, repo, child_env(repo, home), 120)
    backups_after = sorted(claude_dir.glob("settings.json.bak-*"))
    if rc2 != 0:
        problems.append("二次运行退出码 %s" % rc2)
    if len(backups_after) != len(backups):
        problems.append("二次运行又新建了备份（说明写入不幂等）")

    if problems:
        REPORT.failed(name, "\n".join(problems) + "\n--- 日志 ---\n"
                      + tail(combined + "\n" + out2 + "\n" + err2))
        return

    REPORT.passed(
        name,
        "permissions/hooks/env 保留；mcpServers 合并；hasCompletedOnboarding 写入；"
        "备份=%s；二次运行未再改动" % backups[0].name,
    )


# ---------------------------------------------------------------------------
# 检查 5：坏 JSON 不覆盖
# ---------------------------------------------------------------------------
def check_install_config_bad_json(repo: Path, workdir: Path) -> None:
    name = "--install-config 遇到损坏 JSON 时跳过（不覆盖）"
    home = workdir / "home-badjson"
    claude_dir = home / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    settings = claude_dir / "settings.json"
    original = "{ this is not valid json"
    settings.write_text(original, encoding="utf-8")

    cmd = [sys.executable, "-m", "openai_compatible_mcp", "--install-config",
           "--client", "claude_code", "--api-key", "sk-verify-placeholder"]
    rc, out, err = run(cmd, repo, child_env(repo, home), 120)
    combined = out + "\n" + err
    if rc != 0:
        REPORT.failed(name, "退出码 %s（预期仍为 0，只是跳过该文件）\n%s"
                      % (rc, tail(combined)))
        return
    now = settings.read_text(encoding="utf-8")
    if now != original:
        REPORT.failed(name, "损坏的 settings.json 被改写了！\n当前内容:\n%s" % tail(now, 10))
        return
    if "跳过" not in combined:
        REPORT.failed(name, "没有在日志中看到跳过的提示\n%s" % tail(combined))
        return
    REPORT.passed(name, "文件保持原样，日志包含跳过提示")


# ---------------------------------------------------------------------------
# 检查 6：向导启动与关键端点
# ---------------------------------------------------------------------------
def check_wizard(repo: Path, workdir: Path) -> None:
    name = "配置向导：启动 + /api/health + /api/providers + 页面 + /api/configure"
    home = workdir / "home-wizard"
    home.mkdir(parents=True, exist_ok=True)
    log_path = workdir / "wizard.log"
    proc = None
    log_fh = None
    try:
        proc, log_fh = spawn_daemon(
            [sys.executable, "-m", "openai_compatible_mcp", "--wizard"],
            repo, child_env(repo, home), log_path,
        )
        port = 0
        deadline = time.time() + 25
        while time.time() < deadline:
            for candidate in range(8989, 9000):
                try:
                    http_json("http://127.0.0.1:%d/api/health" % candidate, timeout=1.0)
                    port = candidate
                    break
                except Exception:
                    continue
            if port:
                break
            time.sleep(0.5)
        if not port:
            raise RuntimeError("25 秒内未能在 8989~8999 上发现向导服务")
        base = "http://127.0.0.1:%d" % port

        providers = http_json(base + "/api/providers")
        if "deepseek" not in providers:
            raise RuntimeError("/api/providers 没有 deepseek")

        status, html = http_text(base + "/")
        if status != 200 or "openai-compatible-mcp" not in html:
            raise RuntimeError("首页异常：status=%s，缺少标题" % status)
        if ("v" + EXPECTED_VERSION) not in html:
            raise RuntimeError("首页版本号不是 v%s（说明向导页面未同步或未更新版本）"
                               % EXPECTED_VERSION)

        cfg = http_json(base + "/api/configure", {
            "provider": "deepseek",
            "api_key": "sk-verify-placeholder",
            "base_url": "https://api.deepseek.com",
            "model": "deepseek-v4-pro",
            "clients": ["cursor"],
            "method": "python",
        }, timeout=60)
        if not cfg.get("ok"):
            raise RuntimeError("/api/configure 返回 ok=false: %r" % cfg)
        written = cfg.get("files_written") or []
        if not written:
            raise RuntimeError("/api/configure 没有写出任何文件")
        missing = [p for p in written if not Path(p).is_file()]
        if missing:
            raise RuntimeError("声明写出但文件不存在: %r" % missing)

        REPORT.passed(
            name,
            "端口=%d；providers 含 deepseek；首页 v%s；configure 写出 %d 个文件"
            % (port, EXPECTED_VERSION, len(written)),
        )
    except Exception as e:  # noqa: BLE001
        REPORT.failed(name, "%s\n--- 向导日志 ---\n%s" % (e, tail(stop_proc(proc, log_path), 25)))
        proc = None
    finally:
        stop_proc(proc, log_path if log_path.exists() else None)
        if log_fh is not None:
            try:
                log_fh.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# 检查 7：代理（需要 [proxy] extra）
# ---------------------------------------------------------------------------
def check_proxy(repo: Path, workdir: Path) -> None:
    name = "翻译代理：/health + /v1/models + /api/settings + 模型热更新 + 配置保留"
    rc, out, err = run([sys.executable, "-c", "import flask, httpx"], repo,
                       child_env(repo), 60)
    if rc != 0:
        REPORT.skipped(
            name,
            "当前解释器没有 flask/httpx，代理无法启动。安装后重跑该步：\n"
            "  %s -m pip install -e \".[proxy]\"\n"
            "（若只想验证 MCP 部分，可忽略此项）" % sys.executable,
        )
        return

    home = workdir / "home-proxy"
    cfg_dir = home / ".openai-compatible-mcp"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    port = free_port()
    proxy_json = cfg_dir / "proxy.json"
    proxy_json.write_text(json.dumps({
        "deepseek_api_key": "sk-verify-placeholder",
        "deepseek_api_base": "https://api.deepseek.com/v1",
        "proxy_port": port,
        "verbose": True,
        "custom_keep": {"keep": 1},
    }, indent=2), encoding="utf-8")

    env = child_env(repo, home)
    env["PROXY_PORT"] = str(port)
    env["DEEPSEEK_API_BASE"] = "https://api.deepseek.com/v1"

    log_path = workdir / "proxy.log"
    proc = None
    log_fh = None
    try:
        proc, log_fh = spawn_daemon(
            [sys.executable, "-m", "openai_compatible_mcp", "--proxy"], repo, env, log_path
        )
        if not wait_http(port, "/health", 25):
            raise RuntimeError("25 秒内 /health 未就绪")
        base = "http://127.0.0.1:%d" % port

        health = http_json(base + "/health")
        if health.get("status") != "ok":
            raise RuntimeError("/health 异常: %r" % health)

        models = http_json(base + "/v1/models")
        ids = [m.get("id") for m in models.get("data", [])]
        if "deepseek-v4-pro" not in ids:
            raise RuntimeError("/v1/models 缺少 deepseek-v4-pro: %r" % ids)

        settings = http_json(base + "/api/settings")
        if not str(settings.get("deepseek_api_base", "")).rstrip("/").endswith("/v1"):
            raise RuntimeError("上游 base_url 未按配置读取: %r"
                               % settings.get("deepseek_api_base"))

        before = settings.get("default_model")
        http_json(base + "/api/model", {"model": "deepseek-v4-pro"})
        after = http_json(base + "/api/settings").get("default_model")
        if after != "deepseek-v4-pro":
            raise RuntimeError("模型热更新未生效：%r → %r" % (before, after))

        http_json(base + "/api/key", {"api_key": "sk-verify-placeholder-2"})
        saved = json.loads(proxy_json.read_text(encoding="utf-8"))
        if saved.get("deepseek_api_key") != "sk-verify-placeholder-2":
            raise RuntimeError("新的 key 没有落盘")
        if saved.get("custom_keep") != {"keep": 1} or saved.get("verbose") is not True:
            raise RuntimeError("写回 proxy.json 时丢了用户自定义字段: %r"
                               % {"custom_keep": saved.get("custom_keep"),
                                  "verbose": saved.get("verbose")})

        REPORT.passed(
            name,
            "端口=%d；/health ok；/v1/models 含 deepseek-v4-pro；"
            "default_model %r → deepseek-v4-pro；proxy.json 自定义字段保留"
            % (port, before),
        )
    except Exception as e:  # noqa: BLE001
        REPORT.failed(name, "%s\n--- 代理日志 ---\n%s"
                      % (e, tail(stop_proc(proc, log_path), 30)))
        proc = None
    finally:
        stop_proc(proc, log_path if log_path.exists() else None)
        if log_fh is not None:
            try:
                log_fh.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# 检查 8：真实 API 冒烟（有 Key 才跑）
# ---------------------------------------------------------------------------
def check_smoke(repo: Path) -> None:
    name = "真实 API 冒烟（tests/smoke_test.py，会消耗少量 token）"
    key_names = ("DEEPSEEK_API_KEY", "OPENAI_API_KEY", "OPENAI_COMPATIBLE_MCP_API_KEY")
    present = [k for k in key_names if os.environ.get(k)]
    if not present:
        REPORT.skipped(
            name,
            "未检测到 DEEPSEEK_API_KEY / OPENAI_API_KEY / OPENAI_COMPATIBLE_MCP_API_KEY。\n"
            "有 Key 时（PowerShell）:\n"
            "  $env:DEEPSEEK_API_KEY=\"sk-...\"; python verify-pack/verify_changes.py\n"
            "（bash/zsh）:\n"
            "  DEEPSEEK_API_KEY=sk-... python verify-pack/verify_changes.py",
        )
        return

    secrets = [os.environ.get(k, "") for k in key_names]
    rc, out, err = run([sys.executable, "tests/smoke_test.py"], repo,
                       child_env(repo), 240)
    combined = mask_secrets(out + "\n" + err, secrets)
    if rc == 0 and "ALL TESTS PASSED" in combined:
        report = [ln for ln in combined.splitlines() if ln.startswith("[tools/list]")]
        REPORT.passed(name, "使用 %s；%s" % (
            ", ".join(present), report[-1] if report else "冒烟通过"))
        return
    REPORT.failed(name, "退出码 %s\n%s" % (rc, tail(combined, 40)))


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(description="openai-compatible-mcp 0.2.23 改动验证")
    parser.add_argument("--repo", default=None, help="仓库根目录（默认自动查找）")
    parser.add_argument("--keep", action="store_true", help="保留临时目录")
    parser.add_argument("--report", default=None, help="报告输出路径")
    args = parser.parse_args(argv)

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
    except Exception:
        pass

    if sys.version_info < MIN_PY:
        REPORT.line("需要 Python %d.%d+，当前 %s"
                    % (MIN_PY[0], MIN_PY[1], platform_version()))
        return 2

    repo = find_repo(args.repo)
    report_path = Path(args.report) if args.report else (
        Path(__file__).resolve().parent / "verify-report.txt"
    )

    REPORT.line("openai-compatible-mcp 验证脚本")
    REPORT.line("Python : %s (%s)" % (sys.version.split()[0], sys.platform))
    REPORT.line("仓库   : %s" % repo)
    REPORT.line("开始   : %s" % time.strftime("%Y-%m-%d %H:%M:%S"))
    REPORT.line("")

    workdir = Path(tempfile.mkdtemp(prefix="ocmcp-verify-"))
    REPORT.line("临时目录: %s" % workdir)
    REPORT.line("")

    steps = [
        ("1/8 包导入与 API", lambda: check_package(repo)),
        ("2/8 pytest", lambda: check_pytest(repo)),
        ("3/8 MCP stdio", lambda: check_stdio(repo)),
        ("4/8 install-config 合并", lambda: check_install_config_merge(repo, workdir)),
        ("5/8 install-config 坏文件", lambda: check_install_config_bad_json(repo, workdir)),
        ("6/8 向导", lambda: check_wizard(repo, workdir)),
        ("7/8 代理", lambda: check_proxy(repo, workdir)),
        ("8/8 真实 API 冒烟", lambda: check_smoke(repo)),
    ]
    for label, fn in steps:
        REPORT.line("--- %s ---" % label)
        try:
            fn()
        except KeyboardInterrupt:
            raise
        except Exception:  # noqa: BLE001
            REPORT.failed(label, "脚本内部异常（请回传该段）:\n" + traceback.format_exc())
        REPORT.line("")

    code = REPORT.summary()

    if args.keep:
        REPORT.line("临时目录已保留: %s" % workdir)
    else:
        shutil.rmtree(workdir, ignore_errors=True)

    try:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text("\n".join(REPORT.lines) + "\n", encoding="utf-8")
        REPORT.line("完整输出已写入: %s" % report_path)
    except OSError as e:
        REPORT.line("警告: 写报告失败: %s" % e)

    return code


def platform_version() -> str:
    return "%d.%d.%d" % sys.version_info[:3]


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n已中断")
        sys.exit(130)
