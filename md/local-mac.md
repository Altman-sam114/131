# local-mac 快速上手

`local-mac` 是 macOS 原生执行模式：WebUI 只做调度，任务命令由本机 Worker 执行。适合 Xcode、Simulator、Darwin 工具和本机 Codex CLI。

## 0. 最简一条龙

项目后端只用 Python 标准库，**不需要 `pip install -r requirements.txt`**。

```bash
# 1) 依赖：Python 3.11+、Codex CLI（真实跑任务时）
brew install python
npm install -g @openai/codex   # 或 brew install --cask codex
codex --version
codex login                    # 或配置 ~/.codex 指向 cc-switch / OpenAI 兼容网关

# 2) 一条龙启动 worker + WebUI
chmod +x scripts/macos_start_local_mac.sh scripts/macos_start_from_list.py
scripts/macos_start_local_mac.sh

# 3) 打开 WebUI
open http://127.0.0.1:18084
```

默认运行目录：

```text
/private/tmp/k8scodex-local-mac/
  worker.sock
  worker.token
  workspaces/
  data/
  logs/
```

停止：

```bash
scripts/macos_start_local_mac.sh --stop
```

Mock（不读真实 API key）：

```bash
scripts/macos_start_local_mac.sh --mock --port 18097
```

## 接管桌面已有任务

管理员可在任务管理页选择“接管本地任务”，从桌面白名单中选择已有项目目录。控制器会在该目录运行 `codex exec resume --last -` 并向 stdin 发送 `/resume`，因此恢复的是该目录下最新的 Codex 会话。

默认白名单是控制器账号的 `~/Desktop`。可用冒号分隔多个根目录：

```bash
CODEX_LOCAL_FOLDER_ROOTS="$HOME/Desktop:/Users/Shared/Projects" scripts/macos_run_local.sh
```

local-mac Worker 必须同时把目录配置为 `--allowed-root`，并且 Worker 标准账号必须拥有实际读写权限。重新执行安装器时第三个参数可指定导入根目录：

```bash
sudo scripts/macos_install_worker.sh k8scodex-runner "$USER" "$HOME/Desktop"
```

如果 WebUI 显示“Mac Worker 版本过旧”，进入“设置”页面，在 Mac Worker 状态卡片点击“升级并重启 Worker”。系统会要求输入 macOS 管理员密码，随后重新安装并启动 Worker；也可以在终端执行上面的安装命令。升级完成后，选择 Finder 中桌面以外的目录会按本次会话临时授权，不会放宽普通任务的工作区边界。

该白名单不会放宽普通任务原有的用户和分组 workspace 隔离。

## 1. requirements 怎么装

### 控制面 / Worker

| 组件 | 安装方式 | 说明 |
| --- | --- | --- |
| Python 3.11+ | `brew install python` | 后端只用标准库，**没有 pip requirements** |
| Codex CLI | `npm install -g @openai/codex` 或 `brew install --cask codex` | 真实任务需要 |
| git | Xcode CLT / Homebrew | 从 `list` 拉仓库时需要 |
| openssl | macOS 自带 | 生成 worker token |

验证：

```bash
python3 --version          # >= 3.11
python3 -c 'import http.server, socket, json, pathlib; print("stdlib ok")'
codex --version
scripts/macos_start_local_mac.sh --check
```

不要执行：

```bash
pip install -r requirements.txt   # 仓库没有这个文件
```

如果你想用虚拟环境也可以，但不是必须：

```bash
python3 -m venv .venv
source .venv/bin/activate
# 仍然不需要 pip install 项目依赖
PYTHON_BIN="$PWD/.venv/bin/python" scripts/macos_start_local_mac.sh
```

### API Key / cc-switch

真实任务读取当前用户 `~/.codex`（或 WebUI 设置里的外部 `.codex` 路径）：

```bash
ls -la ~/.codex
sed -n '1,120p' ~/.codex/config.toml
```

WebUI 设置页可开“API 自动检测”。也可用：

```bash
curl -fsS http://127.0.0.1:18084/api/auth-probe \
  -H 'Content-Type: application/json' \
  -d '{"model":"gpt-5.6-luna"}' | python3 -m json.tool
```

## 2. 用 `list` 清单自己开跑

根目录 [`list`](../list) 格式：

```text
项目1-desert-https://github.com/Altman-sam114/1145
提示词：/goal ...

项目2-ai3k-https://github.com/Altman-sam114/121
提示词：/goal ...
```

### 推荐：一条命令从 list 创建任务

先启动 local-mac，再：

```bash
# 预览将要创建的任务，不真正提交
scripts/macos_start_from_list.py --api http://127.0.0.1:18084 --dry-run --limit 1

# 只跑一个项目（按 id 或 name）
scripts/macos_start_from_list.py --api http://127.0.0.1:18084 --only 项目1
scripts/macos_start_from_list.py --api http://127.0.0.1:18084 --only desert

# 批量前 3 个
scripts/macos_start_from_list.py --api http://127.0.0.1:18084 --limit 3 \
  --model gpt-5.6-luna --reasoning-effort low --fast-mode

# 已有本地目录、不想 git clone
scripts/macos_start_from_list.py --api http://127.0.0.1:18084 --no-clone \
  --workspace-root /Users/Shared/k8scodex/workspaces
```

脚本会：

1. 解析 `list`
2. 在 workspace 下 `git clone` 缺失仓库（可用 `--no-clone` 跳过）
3. `POST /api/tasks`，标题形如 `项目1-desert-list-HHMMSS`
4. 默认立即启动；`/goal` 提示词会走持续 goal / resume 链路

查看结果：

```bash
curl -fsS 'http://127.0.0.1:18084/api/tasks?limit=20' | python3 -m json.tool
```

WebUI 监控台也能看状态和日志。任务完成后可在终端视图继续输入新提示词。

### WebUI 手工创建

1. 打开 `http://127.0.0.1:18084`
2. 新建任务
3. 标题：`项目1-desert-manual`
4. 提示词：粘贴 `list` 里对应“提示词：”内容
5. 工作目录：选到 workspace 下已有项目目录，例如 `.../workspaces/desert`
6. 模型可选 `gpt-5.6-luna` / `gpt-5.6-sol` / `gpt-5.6-terra`
7. 推理强度 `low|medium|high|xhigh`，可开 Fast
8. 创建并启动

### 注意：`recovery_watchdog.py` 不是 Mac 默认路径

[`scripts/recovery_watchdog.py`](../scripts/recovery_watchdog.py) 会读 `list` 并补创建缺失 `/goal` 任务，但它默认面向 **Kubernetes port-forward + `/app/codex/...` 工作区**。local-mac 请用：

```bash
scripts/macos_start_from_list.py
```

而不是直接拿 k8s watchdog 当 Mac 一键入口。

## 3. 架构

```text
WebUI / REST API
  -> TaskManager(local-mac)
  -> token-authenticated Unix socket
  -> macOS Worker
  -> Codex CLI / xcodebuild / simctl / shell process group
```

WebUI 设置：

- API 自动检测开关
- Mac 调度：普通模式 / Beast 模式
- 模型、推理强度、Fast 服务层会写入 CLI 命令，恢复和续写时保留

监控台：

- 日志每秒刷新，区分输入/输出
- 已完成任务显示“已完成”
- 明确完成的 `/goal` 不再进入异常恢复
- 终端可基于原 session 继续输入

## 4. 独立账号安装（可选，更安全）

开发机可直接用当前用户 + 一条龙脚本。若要 OS 用户隔离：

1. 系统设置创建标准用户 `k8scodex-runner`
2. 安装：

```bash
sudo PYTHON_BIN=/opt/homebrew/bin/python3 \
  scripts/macos_install_worker.sh k8scodex-runner "$USER"
```

3. 注销再登录，让当前用户加入 `k8scodex` 组
4. 在 Worker 账号登录 Codex：

```bash
sudo -H -u k8scodex-runner codex --version
sudo -H -u k8scodex-runner codex login
```

5. 控制面仍用：

```bash
CODEX_MAC_WORKER_SOCKET=/Users/Shared/k8scodex/worker.sock \
CODEX_MAC_WORKER_TOKEN_FILE=/Users/Shared/k8scodex/worker.token \
CODEX_WORKSPACE_ROOT=/Users/Shared/k8scodex/workspaces \
scripts/macos_run_local.sh --mode local-mac --port 18084
```

## 5. 手动分步启动（调试）

Worker：

```bash
scripts/macos_run_worker.sh
# 或 mock
scripts/macos_run_worker.sh --mock
```

控制面：

```bash
CODEX_WORKSPACE_ROOT=/Users/Shared/k8scodex/workspaces \
scripts/macos_run_local.sh --mode local-mac --port 18084
```

## 6. 权限边界

- Worker 只接受 allowed-root 下的 workspace
- 受管 Codex 命令默认 `workspace-write`
- socket `0660` / token `0640`（独立账号安装时由 `k8scodex` 组控制）
- 停止任务会 kill 整个进程组
- 独立账号不等于 macOS VM；不可信代码请上 VM

## 7. 测试

```bash
# 环境检查
scripts/macos_start_local_mac.sh --check

# 定向 smoke（不调用真实 API）
python3 -c 'from tests.smoke import test_local_mac_worker_and_webui_chain, test_local_mac_native_worker_process_without_api; test_local_mac_worker_and_webui_chain(); test_local_mac_native_worker_process_without_api()'

# list 解析预览
scripts/macos_start_from_list.py --dry-run --limit 1
```

Mock 恢复链路：提示词含 `429` / `503` 会进入 `waiting_recovery`；含 `/goal` 会走持续 goal。
