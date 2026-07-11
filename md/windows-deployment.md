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
