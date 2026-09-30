# local-win Windows 原生模式

`local-win` 直接在当前 Windows 用户下运行 Codex CLI，不使用 Docker、WSL 或 Linux 内核，也不提供额外隔离。任务拥有当前 Windows 用户本来具备的文件、网络和程序访问权限。

任务管理页的“接管本地任务”默认浏览当前用户桌面。选择已有 Codex 项目后，会在该目录运行 `codex exec resume --last -`。通过 `CODEX_LOCAL_FOLDER_ROOTS` 可配置允许接管的目录根列表；Windows 使用系统路径分隔符分隔多个根目录。

## 启动

在 PowerShell 中执行：

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\scripts\windows_run_local.ps1 -Check
.\scripts\windows_run_local.ps1 -Mode local-win -Port 18084
```

然后打开 `http://127.0.0.1:18084`。

默认目录：

```text
数据:   %LOCALAPPDATA%\k8scodex\data
工作区: %USERPROFILE%\CodexWorkspaces\k8scodex
```

## 行为

- 强制关闭 local Docker。
- Codex 默认使用 `danger-full-access`，不附加文件隔离。
- 吞吐和恢复调度强制使用 Beast 模式。
- 任务异常后立即进入 `waiting_recovery`，恢复时优先执行 `codex exec resume --last -`。
- 控制面重启后，遗留的 running 任务会进入恢复队列并重新打开 CLI。
- Windows 停止任务时使用 `taskkill /T /F` 结束完整进程树。
- 五分钟没有输出、token、容器状态、Pod phase 等实际进展时，统一判定为 `session_stalled`。

## 共享会话异常策略

所有执行模式都使用 `app/session_policy.py`，包括 local、local-win、local-mac、Docker 和 Kubernetes。当前覆盖：

- 401/408/429/500/502/503/504。
- rate limit、quota、上游过载和暂时不可用。
- 模型 capacity 不足、已满、无可用 worker 或模型暂时不可用。
- session/conversation/thread 过期、丢失、关闭或 resume 失败。
- reconnect、disconnect、stream 中断、网络/TLS/DNS/timeout。
- context window 耗尽、流协议错误和 CLI runtime 崩溃信号。
- 默认 300 秒无实际进展。

可以通过 WebUI 的“设置 -> 恢复调度 -> 无进展异常秒数”调整，或在启动前设置：

```powershell
$env:CODEX_SESSION_STALL_TIMEOUT_SECONDS = "300"
$env:CODEX_SESSION_HEALTH_INTERVAL_SECONDS = "5"
```

## 安全提示

此模式按要求不做隔离。任务可以删除或修改当前用户有权访问的文件。需要降低风险时应使用独立 Windows 用户、Windows Sandbox/VM，或把项目放在可恢复的 Git/备份目录中。

## 2026-09-19 兼容适配与终端

推荐 Windows 10 1809+ / Windows 11、Python 3.11+、Node.js 与 Codex CLI。启动脚本现在检查 Python 版本，并实际导入服务器模块；不依赖 Unix 的 `pwd` 或 `statvfs`。

```powershell
# 标准执行无需新增 Python 依赖；需要原生终端时安装可选依赖
.\scripts\windows_run_local.ps1 -InstallTerminal -Check
.\scripts\windows_run_local.ps1 -Mode local-win -Port 18084
# Windows 专项契约测试；安装依赖后会额外执行真实 ConPTY 测试
python -m unittest discover -s tests -p test_windows_compat.py -v
```

网页新建任务的运行方式会检测 ConPTY 依赖。安装 `requirements-windows.txt` 中的 `pywinpty==3.0.5` 后可选 Windows ConPTY；未安装时使用标准执行，仍能在终端页查看实时输出。终端固定为 120×32，只读，多窗口共享有界缓冲；关闭网页不会停止任务。原生终端任务不自动恢复；控制面重启后标记采集断开，需手动检查遗留进程再新建。

命令按 Windows argv 规则处理，路径和参数用双引号；不默认经过 `cmd.exe`。npm 安装的 `codex.cmd` 会解析到 Node.js 与 `codex.js`，保留 `%`、`!`、`&` 等字面参数。需要 shell 管道、变量展开或脚本时，显式填写 `cmd.exe /c ...` 或 `powershell.exe -NoProfile -File "C:\脚本目录\任务.ps1"`，再遵循对应 shell 的转义规则。命令中的单引号不是 Windows argv 引号。

Windows 项目路径支持盘符与 UNC 显示，按规范化路径聚合项目。UNC 的实际读写仍取决于运行账户和共享权限。配置与任务 JSON 支持 UTF-8 BOM；默认 CLI 输入输出 UTF-8，旧程序输出 GBK 可在启动前设置：

```powershell
$env:CODEX_WINDOWS_OUTPUT_ENCODING = "cp936"
```

该变量仅控制标准执行的输出解码，不改变输入编码；ConPTY 接口使用 Unicode。增量解码保留跨分片中文、ANSI 颜色与 CRLF。

当前验证环境为 macOS：已通过跨平台参数、路径、编码、npm shim、终端适配契约测试和项目 smoke。ConPTY 实机测试在 macOS 自动跳过；PowerShell 脚本尚未在 Windows 执行。后续 Windows 验收应覆盖：中文/空格/UNC 工作目录、CLI 登录与恢复、ConPTY 刷屏及退出、多窗口/断线重连、停止任务后进程树清理、重启后状态、Python 与 Node 的实际 PATH。

接口依据：[pywinpty 3.0.5](https://pypi.org/project/pywinpty/3.0.5/)、[对应版本源代码](https://github.com/andfoy/pywinpty/tree/3.0.5)。
