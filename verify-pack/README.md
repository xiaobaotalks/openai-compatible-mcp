# 验证包：openai-compatible-mcp 0.2.23 改动

目录内容：

| 文件 | 用途 |
|---|---|
| `openai-compatible-mcp-0.2.23.patch` | 相对上游基线 `d88336b`（0.2.22）的全部改动，含新增文件 `.github/workflows/tests.yml` |
| `verify_changes.py` | 零第三方依赖的验证脚本（Python 3.9+，Windows/macOS/Linux） |
| `README.md` | 本说明 |

> 这个目录只是验证用的临时材料，**不要提交进仓库**（仓库根会被 Pages 整体发布）。

---

## 1. 应用 patch

在你自己克隆的仓库副本根目录执行（不要在已有改动的工作区里直接应用）：

```bash
git status                 # 确认工作区干净
git apply --check -p1 openai-compatible-mcp-0.2.23.patch   # 只检查，不落盘
git apply -p1 openai-compatible-mcp-0.2.23.patch
git status                 # 预期：16 个 M + 1 个新文件 .github/workflows/tests.yml
```

建议先开一个分支保存现场：

```bash
git checkout -b verify/0.2.23
```

- 若 `git apply --check` 报 `patch does not apply`：说明你的副本基线不是 `d88336b`。先 `git log --oneline -1` 看基线，或改用 `git apply -3 -p1 ...`（三方合并）后逐项确认。
- 若已经应用过一次，`git apply` 会报错，属正常；用 `git checkout -- .` 回滚后重新应用。
- 代码尚未提交，patch 里没有 commit 信息，验证完可以自行决定是否提交。

已验证：patch 在本仓库的 `d88336b` 干净副本上 `git apply --check` 与 `git apply` 均成功。

## 2. 运行验证脚本

把 `verify_changes.py` 放到**仓库根目录外或内的任意位置**都可以（脚本会自动向上找仓库根），推荐放在仓库根下的 `verify-pack/`：

```bash
# Windows (PowerShell)
python verify-pack\verify_changes.py

# Windows (cmd)
python verify-pack\verify_changes.py

# macOS / Linux
python3 verify-pack/verify_changes.py
```

可选参数：

```bash
python verify-pack/verify_changes.py --repo /path/to/repo   # 指定仓库根
python verify-pack/verify_changes.py --keep                # 失败时保留临时目录
python verify-pack/verify_changes.py --report out.txt      # 自定义报告路径
```

脚本只读仓库、只写系统临时目录（`HOME`/`USERPROFILE` 都被指到临时目录），不会碰你真实的 `~/.claude.json`、`~/.codex/config.toml`、`~/.openai-compatible-mcp/`。

> 注：向导那一步会短暂启动 `http://127.0.0.1:8989`，部分平台可能自动弹一个浏览器标签页，直接关掉即可。

## 3. 检查项与预期结果

| 步骤 | 检查内容 | 预期 |
|---|---|---|
| 1/8 | 包版本 0.2.23、三种 `base_url` 的 URL 拼接（无 `/v1/v1`）、协议版本表 | PASS |
| 2/8 | `pytest tests/test_unit.py`（19 个用例） | PASS；没装 pytest 则 SKIP |
| 3/8 | stdio 逐行 JSON：initialize（回显 2025-06-18）→ 通知静默 → `list_models` → `ping` → 未知工具 `-32601` | PASS |
| 4/8 | `--install-config` 合并 `~/.claude.json` + `~/.claude/settings.json`、生成 `.bak` 备份、二次运行不再改动 | PASS |
| 5/8 | 配置文件是坏 JSON 时跳过并告警、不覆盖 | PASS |
| 6/8 | 向导启动、`/api/health`、`/api/providers`、首页版本号、`/api/configure` 写文件 | PASS |
| 7/8 | 代理 `/health`、`/v1/models`、`/api/settings`、`/api/model` 热更新、`proxy.json` 保留自定义字段 | PASS；当前解释器缺 `flask`/`httpx` 则 SKIP |
| 8/8 | `tests/smoke_test.py` 真实调用（会消耗少量 token） | 有 Key 才跑；没有则 SKIP |

补充依赖（可选，装了才能覆盖第 2、7 步）：

```bash
python -m pip install -e ".[dev,proxy]"     # pytest + flask + httpx
```

只验证真实 API 调用（第 8 步）时：

```powershell
# PowerShell
$env:DEEPSEEK_API_KEY="sk-..."
python verify-pack\verify_changes.py
```

```bash
# bash / zsh
DEEPSEEK_API_KEY=sk-... python3 verify-pack/verify_changes.py
```

用非 DeepSeek 的 Key 时，同时设置 `OPENAI_COMPATIBLE_MCP_BASE_URL` 与 `OPENAI_COMPATIBLE_MCP_DEFAULT_MODEL`，否则请求会打到默认的 DeepSeek 端点。

退出码：`0` = 没有 FAIL；`1` = 有 FAIL；`2` = Python 版本过低。

## 4. 需要回传的内容

1. **`verify-report.txt`**（脚本同目录，完整输出；默认路径 `verify-pack/verify-report.txt`）。
2. 结尾的「汇总」块：`PASS/FAIL/SKIP` 计数 + 每项状态。
3. 若有 FAIL：对应那一段的完整文本（含 `--- 服务器 stderr ---` / `--- 向导日志 ---` / `--- 代理日志 ---`）。
4. 环境信息：`python -V`、操作系统版本、`git log --oneline -1`。

密钥无需回传：脚本在展示 smoke 测试输出时会自动把 Key 打成 `sk-x***`。

## 5. 失败时怎么判断

| 现象 | 判断 | 处理 |
|---|---|---|
| 1/8 版本不是 0.2.23 | patch 没应用完整，或跑到了别处安装的旧版 | `git status` 确认 17 个文件变更；确认没有用全局已安装的旧包（脚本用 `--repo` 指向的源码） |
| 1/8 URL_MISMATCH | patch 应用不完整 | 重新应用，检查 `client.py` 是否含 `chat_completions_url` |
| 2/8 FAIL 且报 assertion | 真实回归，请回传 | 附完整 pytest 输出；`--keep` 保留现场 |
| 2/8 SKIP | 只是没装 pytest | `python -m pip install pytest` 后重跑 |
| 3/8 超时 / 收到 `Content-Length` | stdio 传输未更新到逐行 JSON | 确认 `server.py` 版本；若仍报错请回传 |
| 3/8 「notification 之后收到了意外响应」 | 通知被错误回复（旧行为） | 同上，确认 patch 生效 |
| 4/8 「权限/字段被破坏」 | 合并逻辑回归，属高优先级问题 | 回传该段 + 你的 `settings.json` 脱敏内容 |
| 4/8 「没有生成 .bak」 | 备份未生效 | 检查目录是否可写（只读目录会被跳过并提示） |
| 5/8 「损坏文件被改写」 | 严重回归，请立即回传 | 脚本已保留临时目录时用 `--keep` 复现 |
| 6/8 端口未就绪 | 8989~8999 被占用，或向导起不来 | 先关掉占用进程；看报告里「向导日志」的 traceback |
| 6/8 「首页版本号不是 v0.2.23」 | 两份向导页面未同步 | `setup/index.html` 与 `src/.../wizard_index.html` 必须一致 |
| 7/8 SKIP | 缺代理依赖 | `python -m pip install -e ".[proxy]"` 后重跑（预期不再是运行时自动安装） |
| 7/8 热更新未生效 | `map_model` 仍读旧常量 | 回传该段日志 |
| 7/8 「丢了用户自定义字段」 | `_persist_config` 回归 | 回传临时目录里的 `proxy.json` |
| 8/8 FAIL 且含 `401` | Key 无效或无权限 | 换 Key 重试，不算代码问题 |
| 8/8 FAIL 且含 `connection error` | 网络/代理不可达 | 检查代理设置与出网策略 |
| 8/8 FAIL 且含 `No module named` | 子进程没用仓库源码 | 确认在仓库根运行，或显式加 `--repo` |

## 6. 验证完成后

- 回滚改动：`git checkout -- . && git clean -fd .github/workflows` （或直接删掉验证用的分支/副本）。
- 删除本目录：验证包只是临时材料，不要留在仓库里一起提交。
