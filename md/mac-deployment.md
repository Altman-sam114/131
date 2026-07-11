# k8s-codex macOS 部署方案

本文档面向 macOS 本机部署 k8s-codex WebUI。目标是先把管理台、安全的本地预览和本机 Codex CLI 模式跑稳；Kubernetes/kind 方案作为后续可选项，不作为默认启动路径。

## 1. 部署形态

### 1.1 推荐：Mac 本地 WebUI + simulator

用途：

- 展示和优化 WebUI。
- 配置用户、分组、Git 账号、告警、统计、审计和运维面板。
- 验证控制平面 API、统计图表、任务管理流程。

特点：

- 不依赖 Kubernetes。
- 不启动 Pods。
- 不需要真实 Codex API token。
- 适合 UI 预览、产品验收和离线演示。

### 1.2 可选：Mac 本机 local 模式

用途：

- 在 Mac 本机用 `codex exec` 跑任务。
- 不创建 Kubernetes Pods。
- 适合单机开发、调试 Codex CLI 命令、验证 API key 和 `.codex` 配置。

注意：

- 需要安装并登录 Codex CLI。
- `local` 模式会在本机 shell 中执行任务命令。只在确认命令和工作目录可信时使用。
- 多用户隔离依赖 `CODEX_WORKSPACE_ROOT` 下的目录策略，不等价于容器隔离。

### 1.3 可选：Docker Desktop + kind

用途：

- 在 Mac 上模拟 Kubernetes 单节点集群。
- 验证 runner 镜像、RBAC、Pod 模板和控制平面集群部署。

注意：

- 这会创建 Kubernetes Pods。
- 当前用户明确要求“不跑任何 pods”时，不要执行本节命令。
- Mac 上的 Docker Desktop 文件共享、网络和 hostPath 行为与 Linux 服务器不同，生产前仍需在真实 Linux 集群复核。

### 1.4 推荐原生执行：local-mac 独立用户 Worker

需要 Xcode、Simulator、Darwin 工具或其他 macOS 原生能力时，Linux 容器不能替代宿主内核。使用 `local-mac` 后，WebUI 通过 Unix socket 调度 Worker 执行任务。

**最简一条龙（推荐）：**

```bash
# 后端是 Python 标准库，不需要 pip install
brew install python
npm install -g @openai/codex   # 真实任务需要
scripts/macos_start_local_mac.sh
open http://127.0.0.1:18084

# 从根目录 list 清单批量开跑
scripts/macos_start_from_list.py --api http://127.0.0.1:18084 --limit 1 --dry-run
scripts/macos_start_from_list.py --api http://127.0.0.1:18084 --only desert
```

完整安装、独立账号、list 用法见 [local-mac.md](local-mac.md)。


## 2. 目录约定

Mac 本地脚本默认使用：

```text
项目目录:      当前 git/项目目录
数据目录:      ~/Library/Application Support/k8scodex/data
工作区目录:    ~/CodexWorkspaces/k8scodex
Codex 配置:    ~/.codex
默认地址:      http://127.0.0.1:18084
默认模式:      simulator
```

这些默认值由 `scripts/macos_run_local.sh` 设置，可以通过环境变量覆盖：

```bash
CODEX_CLUSTER_DATA_DIR="$HOME/Library/Application Support/k8scodex/data"
CODEX_WORKSPACE_ROOT="$HOME/CodexWorkspaces/k8scodex"
CODEX_CLUSTER_HOST=127.0.0.1
CODEX_CLUSTER_PORT=18084
CODEX_CLUSTER_MODE=simulator
```

## 3. 前置依赖

### 3.1 Homebrew

如果 Mac 上没有 Homebrew，先安装 Homebrew。安装后确认：

```bash
brew --version
```

### 3.2 Python

本项目后端只使用 Python 标准库，**没有 `requirements.txt`，不需要 `pip install`**。建议 Python 3.11+：

```bash
brew install python
python3 --version
python3 -c "import http.server, socket, json, pathlib; print("stdlib ok")"
```

### 3.3 Node.js

Node 只用于安装或检查 Codex CLI，不用于构建 WebUI：

```bash
brew install node
node --version
npm --version
```

### 3.4 Codex CLI

Codex CLI 可用于 `local` 模式或后续 runner 镜像。任选一种安装方式：

```bash
npm install -g @openai/codex
```

或：

```bash
brew install --cask codex
```

安装后确认：

```bash
codex --version
```

登录方式按你的账号策略选择：

```bash
codex login
```

如果使用 API key 或自定义 OpenAI 兼容网关，请检查：

```bash
ls -la ~/.codex
sed -n '1,160p' ~/.codex/config.toml
```

不要把 API key、GitHub PAT 或 `auth.json` 内容写进文档、任务提示词、Git remote URL、WebUI 明文 env 字段。

## 4. 一键启动本地 WebUI

simulator / local 预览：

```bash
chmod +x scripts/macos_run_local.sh
scripts/macos_run_local.sh
```

local-mac 一条龙（worker + WebUI）：

```bash
chmod +x scripts/macos_start_local_mac.sh scripts/macos_start_from_list.py
scripts/macos_start_local_mac.sh
# mock:
# scripts/macos_start_local_mac.sh --mock --port 18097
```

默认输出类似：

```text
k8s-codex macOS local profile
  mode:       simulator
  bind:       http://127.0.0.1:18084
  data:       ~/Library/Application Support/k8scodex/data
  workspace:  ~/CodexWorkspaces/k8scodex
```

浏览器打开：

```text
http://127.0.0.1:18084
```

只做环境检查，不启动服务：

```bash
scripts/macos_run_local.sh --check
```

指定端口：

```bash
scripts/macos_run_local.sh --port 18085
```

## 5. 本机 local 模式

先确认 Codex CLI 可用：

```bash
codex --version
codex login
```

再启动：

```bash
scripts/macos_run_local.sh --mode local --port 18084
```

建议保持默认命令：

```bash
codex exec --sandbox danger-full-access --skip-git-repo-check
```

如果要降低权限，可在 WebUI 设置页或环境变量里改：

```bash
CODEX_DEFAULT_COMMAND="codex exec --sandbox workspace-write --skip-git-repo-check" \
scripts/macos_run_local.sh --mode local
```

local 模式安全边界：

- 任务进程运行在当前 Mac 用户权限下。
- 不具备容器级隔离。
- 不建议把不可信任务、陌生仓库或任意 shell 命令交给 local 模式执行。
- 多用户工作区隔离主要是目录约定，不是 OS 级账号隔离。

## 6. launchd 常驻服务

如果需要开机自动启动 WebUI，可以创建 launchd plist。

创建日志目录：

```bash
mkdir -p "$HOME/Library/Logs/k8scodex"
```

创建 `~/Library/LaunchAgents/dev.k8scodex.webui.plist`：

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>dev.k8scodex.webui</string>

  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>-lc</string>
    <string>cd /ABS/PATH/TO/k8scodex &amp;&amp; scripts/macos_run_local.sh --mode simulator --port 18084</string>
  </array>

  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>

  <key>StandardOutPath</key>
  <string>/Users/YOUR_USER/Library/Logs/k8scodex/webui.out.log</string>
  <key>StandardErrorPath</key>
  <string>/Users/YOUR_USER/Library/Logs/k8scodex/webui.err.log</string>
</dict>
</plist>
```

把 `/ABS/PATH/TO/k8scodex` 和 `/Users/YOUR_USER` 替换成真实路径。

加载：

```bash
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/dev.k8scodex.webui.plist"
launchctl enable "gui/$(id -u)/dev.k8scodex.webui"
launchctl kickstart -k "gui/$(id -u)/dev.k8scodex.webui"
```

查看：

```bash
launchctl print "gui/$(id -u)/dev.k8scodex.webui"
tail -f "$HOME/Library/Logs/k8scodex/webui.out.log"
tail -f "$HOME/Library/Logs/k8scodex/webui.err.log"
```

停止并卸载：

```bash
launchctl bootout "gui/$(id -u)" "$HOME/Library/LaunchAgents/dev.k8scodex.webui.plist"
```

## 7. Docker Desktop + kind 可选方案

仅当你明确要验证 Kubernetes 部署时使用。

安装：

```bash
brew install kind kubectl
```

创建集群：

```bash
kind create cluster --name k8s-codex
kubectl cluster-info --context kind-k8s-codex
```

构建镜像：

```bash
docker build -f Dockerfile.runner -t k8s-codex-runner:latest .
docker build -t k8s-codex-control-plane:latest .
kind load docker-image k8s-codex-runner:latest --name k8s-codex
kind load docker-image k8s-codex-control-plane:latest --name k8s-codex
```

部署控制平面：

```bash
kubectl apply -f k8s/namespace.yaml
kubectl apply -f k8s/rbac.yaml
kubectl apply -f k8s/control-plane.yaml
kubectl -n codex-tasks port-forward svc/codex-control-plane 18084:8080
```

清理：

```bash
kind delete cluster --name k8s-codex
```

## 8. 验证清单

本地 WebUI：

```bash
curl -fsS http://127.0.0.1:18084/api/health | python3 -m json.tool
curl -fsS http://127.0.0.1:18084/api/config | python3 -m json.tool
curl -fsS 'http://127.0.0.1:18084/api/stats?window=5m' | python3 -m json.tool
```

预期：

```json
{
  "ok": true,
  "mode": "simulator"
}
```

本地 smoke：

```bash
python3 -m py_compile app/server.py app/runner.py app/kubernetes.py tests/smoke.py
python3 tests/smoke.py
```

如果使用项目外虚拟环境，也可以指定：

```bash
/path/to/python tests/smoke.py
```

## 9. Git 和多账号配置

建议：

- GitHub CLI 账号由 Mac 用户自己登录：`gh auth login`
- SSH key 放在 `~/.ssh`
- WebUI 里的 Git 账号只保存 `secret_ref` 或配置引用，不保存明文 token。
- 管理员可登记多个 Git 账号，普通用户只使用自己授权范围内的连接。

检查：

```bash
gh auth status
ssh -T git@github.com
```

## 10. 常见问题

### 端口被占用

```bash
lsof -nP -iTCP:18084 -sTCP:LISTEN
scripts/macos_run_local.sh --port 18085
```

### Codex CLI 找不到

```bash
which codex
npm list -g @openai/codex --depth=0
```

修复：

```bash
npm install -g @openai/codex
```

### API 探测失败

先确认 `.codex`：

```bash
ls -la ~/.codex
sed -n '1,160p' ~/.codex/config.toml
```

再从 WebUI 设置页点“立即检测”，或调用：

```bash
curl -fsS http://127.0.0.1:18084/api/auth-probe \
  -H 'Content-Type: application/json' \
  -d '{"model":"5.5"}' | python3 -m json.tool
```

### 本地工作区权限问题

```bash
mkdir -p "$HOME/CodexWorkspaces/k8scodex"
chmod 700 "$HOME/CodexWorkspaces/k8scodex"
```

### launchd 启动失败

```bash
plutil -lint "$HOME/Library/LaunchAgents/dev.k8scodex.webui.plist"
launchctl print "gui/$(id -u)/dev.k8scodex.webui"
tail -100 "$HOME/Library/Logs/k8scodex/webui.err.log"
```

## 11. 生产化建议

Mac 本机适合预览、演示和小规模本地开发。企业级生产建议仍部署到受控 Linux/Kubernetes 环境：

- 使用 HTTPS 反向代理。
- 增加 SSO 或统一认证入口。
- API key、GitHub PAT、SSH key 全部走 Secret 管理。
- 控制平面和 runner 权限分离。
- 普通用户按 owner/group 隔离任务和工作区。
- 审计日志、任务日志、告警事件定期归档。
- 对 `/api/auth-probe`、任务启动、删除、Git 连接删除等危险操作保留审计记录。

## 12. 参考来源

- Codex manual: `/tmp/openai-docs-cache/codex-manual.md`
- Codex CLI command reference: manual section `CLI command reference`
- Codex CLI availability and setup: manual section `Codex CLI`
