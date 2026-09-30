# k8s-codex

基于 Kubernetes 的 Codex 任务管理集群平台基础版本。当前实现包含：

- WebUI 一键创建/启动/停止任务。
- 一个任务一个 Codex CLI runner，支持 simulator、local、local-mac、local-win、docker、kubectl 运行模式。
- 任务提示词、Codex 启动命令、网络模式、代理、环境变量、资源限制配置。
- 任务状态、session_id、Pod/Node 绑定、事件日志、退出码、429/503 检测字段持久化到 `data/tasks.json`。
- Kubernetes Namespace/RBAC/runner Pod 模板。

## 文件结构

```text
app/                    # 标准库实现的控制平面 API、状态层、runner
web/                    # 纯 HTML/CSS/JS WebUI
k8s/                    # namespace、rbac、控制平面 Deployment/Service、runner Pod 模板
run.py                  # 服务入口
tests/                  # 验证说明和冒烟测试
```

## 启动 WebUI

### 跨平台一键启动

项目根目录的 `start_service.py` 是统一入口：macOS / Linux 双击或执行 `start_service.command` / `start_service.sh`，Windows 双击 `start_service.bat`。它会优先启动本机已登录的 Codex CLI 模式，在浏览器打开自动任务页；终端按 **Ctrl+C** 会干净地停止服务并保存调度状态。

```bash
python3 start_service.py             # macOS / Linux，直接使用 codex exec
python start_service.py               # Windows，自动使用 local-win
python3 start_service.py --mode simulator  # 不调用 CLI 的界面预览
```

本机 CLI 模式不读取或配置 OpenAI API key，直接复用当前用户的 `codex login` 会话。自动任务默认模型为 `gpt-6-astra`，可选 `gpt-6.1-sol`、`gpt-6-sol`、`gpt-6-luna`、GPT-5.6 系列以及 Max / Ultra 思考强度。

使用项目指定虚拟环境：

```bash
source .venv/bin/activate  # optional local venv
python run.py
```

默认访问：`http://127.0.0.1:8080`。如果需要从局域网或反向代理访问，可绑定到 `0.0.0.0`：

```bash
CODEX_CLUSTER_HOST=0.0.0.0 CODEX_CLUSTER_PORT=8080 python run.py
```

生产环境应放在受控网络内，或在反向代理/Ingress 前增加认证和访问控制。

macOS 本地预览和部署请看 [md/mac-deployment.md](md/mac-deployment.md)。`local-mac` 一条龙见 [md/local-mac.md](md/local-mac.md)。

后端只用 Python 标准库，**不需要 pip install**。

### 项目与会话工作台

默认任务页按项目 → 会话 → 执行轮次组织，提供提示词输入、模型选择、CLI 输出、会话移动/归档/回收站，以及目标、自动重连、预约和限时运行。

不消耗模型额度的独立预览：

```bash
python3 scripts/preview_workbench.py
```

访问 `http://127.0.0.1:18084`。预览只运行模拟器，使用独立临时数据；页面明确标记模拟模式。需要保留同一份预览数据时，可把启动日志中的 Data 路径传给 `CONSOLE_PREVIEW_DATA_DIR` 后重新启动。

实际使用本机 CLI 时运行 `python3 scripts/run_workbench.py --port 18085`，状态默认保存在 `~/.local/share/k8scodex/workbench`。点击开始任务会使用本机 Codex 配置并产生真实调用。预约、恢复和到点停止要求控制平面持续运行；关闭网页不停止后台任务。

实现、验证和服务器协议接入边界见 [工作台交付说明](reports/workbench-v5-2026-09-19.md)。

### 自动任务启动器与夜间接力

侧栏 **自动任务**（`/#automations`）提供月历 / 周历、当天时间线、计划卡片、下一次启动时间和最近 100 次执行记录。新建计划时预设提示词、已有项目文件夹、模型、思考强度，以及单次、每隔 N 小时、每天或每周的启动规则。模型建议读取本机 Codex 的模型缓存，也可以输入模型 ID；缓存不保证当前账号一定能使用该模型。每日 / 每周规则使用保存的 IANA 时区，日历按浏览器时区显示。

**三轮接力**一次保存三个独立任务，默认在下一个 01:00、06:00、11:00 启动；日期、时间、提示词均可修改，各轮还可覆盖项目、模型和思考强度。默认只执行这一轮，可选每天重复。默认每次新开 CLI 会话；普通重复计划也可选择延续该计划上一轮的有效会话。新会话不保留聊天上下文，但同一个项目目录中的文件修改会保留。

每轮默认不限时，任务完成或 CLI 因额度 / 错误退出后结束；可选 20 分钟等最长运行时长。平台不会为这些计划立即重试、自动恢复或自动重复已经完成的任务。**5 小时是用户设置的启动间隔，并不检测、重置或保证 Plus 额度恢复，也不保证单个任务耗尽可用额度。** 日历与执行记录不伪造额度读数。

本机运行（复用本机 Codex CLI 登录）：

```bash
python3 scripts/run_workbench.py --port 18085
# macOS：服务运行期间防止空闲睡眠，适合夜间调度
python3 scripts/run_workbench.py --port 18085 --keep-awake
```

打开 `http://127.0.0.1:18085/#automations`。关闭网页不会停止调度；电脑和服务必须保持运行。防空闲睡眠不等于开机唤醒，关机、主动睡眠或合盖仍可能中断调度。该功能不会自动安装后台登录服务。Windows 的每日 / 每周时区支持需要 `requirements-windows.txt` 中的 `tzdata`。

- 计划与触发记录保存到工作台数据目录的 `automations.db`，CLI 执行复用现有任务 / 会话工作台，可查看日志、停止和追踪结果。仅本机回环地址上的管理员可管理自动计划，文件夹沿用本机目录白名单。
- 同项目未结束时默认跳过下一轮；关闭此选项允许独立新会话并发，继续同一会话时仍避免重叠。并发容量不足先等待，重复计划超过下一轮时间的等待执行会取消。
- 服务晚于计划超过 5 分钟视为漏执行：可选择恢复后合并补跑一次，或跳过。不会补跑所有历史触发。暂停后重新启用仅安排未来时间；已结束的单次任务需修改时间或手动运行。
- 暂停 / 归档停止后续触发，保留记录，不停止已启动的 CLI。需要中断时，在执行记录中打开会话并点击停止。
- 每个自动触发先持久化唯一记录，再创建带触发标识的任务；重启时关联已有任务，避免重复创建。与现有任务仓库一样，一个数据目录应只运行一个控制平面实例。
- 新接口：`GET/POST /api/automations`、`PATCH/DELETE /api/automations/{id}`、`POST /api/automations/{id}/run`、`POST /api/automations/batch`、`POST /api/automations/preview`、`GET /api/automations/options`、`GET /api/automations/folders`。

启动器、模型菜单和自动任务编辑器已通过 Python/JavaScript 语法检查；回归测试及一次 `gpt-5.6-luna` low 的短 CLI 健康检查已完成。

```bash
# simulator 预览
chmod +x scripts/macos_run_local.sh
scripts/macos_run_local.sh --check
scripts/macos_run_local.sh --mode simulator --port 18084

# local-mac 一条龙（worker + WebUI）
chmod +x scripts/macos_start_local_mac.sh scripts/macos_start_from_list.py
scripts/macos_start_local_mac.sh
open http://127.0.0.1:18084

# 从根目录 list 开跑
scripts/macos_start_from_list.py --api http://127.0.0.1:18084 --only desert
```

常用环境变量：

```bash
CODEX_CLUSTER_MODE=simulator          # simulator | local | local-mac | local-win | docker | kubectl
CODEX_CLUSTER_HOST=127.0.0.1
CODEX_CLUSTER_PORT=8080
CODEX_CLUSTER_NAMESPACE=codex-tasks
CODEX_CLUSTER_PUBLIC_URL=""
CODEX_RUNNER_IMAGE=k8s-codex-runner:latest
CODEX_DEFAULT_COMMAND="codex exec --sandbox danger-full-access --skip-git-repo-check"
CODEX_RUNNER_ENV="NO_PROXY=.svc,.cluster.local"
CODEX_RUNNER_HOST_NETWORK=false
CODEX_NODE_SELECTOR="pool=codex"
CODEX_NODE_PROVISION_MODE=disabled      # disabled | autoscaler | command
CODEX_NODE_PROVISION_COMMAND=""         # command 模式下执行，支持 {task_id}/{namespace}/{cpu_limit}
CODEX_TRAFFIC_MONITOR_ENABLED=true
CODEX_API_PROBE_INTERVAL_SECONDS=300
CODEX_API_PROBE_MODEL=gpt-5.5
CODEX_AUTO_RESTART_ENABLED=true
CODEX_DOCKER_MODE_ENABLED=false         # local Docker 吞吐调度入口，k8s 默认关闭
CODEX_THROUGHPUT_SCHEDULER=true
CODEX_THROUGHPUT_MAX_CONCURRENT=8
CODEX_THROUGHPUT_MIN_CONCURRENT=1
CODEX_THROUGHPUT_BEAST_MODE=false
CODEX_THROUGHPUT_PROBE_INTERVAL=5
CODEX_LOCAL_KEEP_ONE_RUNNING=true
CODEX_MAC_WORKER_SOCKET=/Users/Shared/k8scodex/worker.sock
CODEX_MAC_WORKER_TOKEN_FILE=/Users/Shared/k8scodex/worker.token
CODEX_MAC_WORKER_POLL_INTERVAL=0.25
CODEX_SESSION_STALL_TIMEOUT_SECONDS=300
CODEX_SESSION_HEALTH_INTERVAL_SECONDS=5
```

## 运行模式

### simulator

默认模式，不依赖真实 Codex CLI 或 Kubernetes。创建任务后会模拟 CLI 启动、session_id、网络探测、流量计数和完成状态。提示词包含 `429` 或 `503` 时会模拟对应 HTTP 错误并把任务标记为 `waiting_recovery`。

### local

本机用 shell 执行 WebUI 中配置的 Codex 启动命令。系统会读取 stdout/stderr：

- 从 `session_id=...` 或 `conversation_id=...` 追踪会话。
- 从日志中识别 `429`、`502`、`503`、断连和超时并记录为可恢复错误。
- 根据进程退出码标记任务 succeeded/failed。

### local-mac

macOS 原生隔离模式。WebUI 不直接创建任务进程，而是通过带 token 鉴权的 Unix socket 调度运行在独立标准账号下的 Worker。任务仍可使用 macOS 内核、Xcode 和本机工具，同时与 WebUI 登录账号的文件权限分离。

- 保留 local 的日志、session、停止、错误检测、自动恢复和连续 goal 状态链路。
- 受管 Codex 命令默认使用 `--sandbox workspace-write`，外层再由独立 macOS 用户限制权限。
- Worker 通过 stdin 向 Codex 传入 prompt，不要求把 prompt 拼进 shell 命令。
- WebUI 的 `/api/config`、`/api/health` 和 `GET /api/mac-worker` 会返回 Worker 健康状态。
- mock Worker 可验证完整调度链路，不读取真实 Codex API key。

安装、mock 验证和权限边界见 [md/local-mac.md](md/local-mac.md)。

### local-win

Windows 原生进程模式，不使用 Docker/WSL，也不添加隔离。任务使用当前 Windows 用户权限和 `danger-full-access`。吞吐、异常恢复固定使用 Beast 模式；异常退出会重新打开 CLI，Codex 任务恢复时使用最近 session。

启动和权限说明见 [md/windows-deployment.md](md/windows-deployment.md)。

### kubectl

真实集群模式。服务会基于任务生成 Pod manifest，并通过 `kubectl apply -f -` 创建 runner Pod：

```bash
kubectl apply -f k8s/namespace.yaml
kubectl apply -f k8s/rbac.yaml
CODEX_CLUSTER_MODE=kubectl python run.py
```

WebUI 创建任务后，一个任务对应一个 Pod。控制平面轮询 Pod 状态和日志，检测 phase、退出码、session_id、429/502/503 和断连；Pod Running 时会通过 `kubectl exec` 读取 `/proc/net/dev`，把 rx/tx 字节数写回任务运行态。

### 节点调度和预置

基础版提供两层节点能力：

- `CODEX_NODE_SELECTOR` 和 WebUI 的“节点选择器”会写入 Pod `spec.nodeSelector`，让集群调度到指定节点池。
- `CODEX_NODE_PROVISION_MODE=autoscaler` 时记录任务交给集群自动扩容；`command` 时会在提交 Pod 前执行 `CODEX_NODE_PROVISION_COMMAND` 或任务级命令，用于调用 kind、云厂商 CLI 或内部扩容脚本。命令支持 `{task_id}`、`{namespace}`、`{pod_name}`、`{cpu_limit}`、`{memory_limit}` 占位符。

示例：

```bash
CODEX_NODE_PROVISION_MODE=command \
CODEX_NODE_PROVISION_COMMAND='echo provision {task_id} for {namespace}' \
CODEX_CLUSTER_MODE=kubectl python run.py
```


## 部署控制平面到 Kubernetes

构建并推送镜像后，把 `k8s/control-plane.yaml` 中的 `k8s-codex-control-plane:latest` 替换成你的镜像地址：

```bash
docker build -t k8s-codex-control-plane:latest .
docker build -f Dockerfile.runner -t k8s-codex-runner:latest .
kubectl apply -f k8s/namespace.yaml
kubectl apply -f k8s/rbac.yaml
kubectl apply -f k8s/control-plane.yaml
kubectl -n codex-tasks port-forward svc/codex-control-plane 8080:8080
```

控制平面 Pod 使用 `codex-runner` ServiceAccount 创建/删除任务 Pod、读取日志，并通过 `pods/exec` 读取 runner 容器的 `/proc/net/dev` 作为基础流量监控。

Codex CLI 安装命令如下。宿主机开发时任选其一；Kubernetes runner 推荐使用 `Dockerfile.runner` 构建镜像：

```bash
brew install --cask codex
npm install -g @openai/codex
docker build -f Dockerfile.runner -t k8s-codex-runner:latest .
```

如果使用 kind/minikube，需要把本地镜像加载进集群：

```bash
kind load docker-image k8s-codex-control-plane:latest
kind load docker-image k8s-codex-runner:latest
```

本机单节点开发集群可以直接运行 hostPath 版本；它会挂载当前项目目录、宿主机 `/usr/bin/kubectl` 和 `/home/YOUR_USER/.codex`：

```bash
kubectl apply -f k8s/namespace.yaml
kubectl apply -f k8s/rbac.yaml
kubectl apply -f k8s/control-plane-hostpath.yaml
kubectl -n codex-tasks port-forward svc/codex-control-plane-dev 18084:8080
```

该开发清单默认用 `k8s-codex-runner:latest` 作为 runner image。runner Pod 会把任务目录挂载到 `/workspace`，把宿主 `.codex` 以只读方式挂到 `/codex-config-source`，并把每个任务的运行时 Codex home 放到 `/workspace/.codex-runtime`。启动时只从宿主 `.codex` 种子复制 `config.toml` 和 `auth.json`，Codex 的 session/state 写在任务目录里，Pod 被删除后仍可用 `/goal resume` 或 `/resume` 恢复。启动命令默认使用 `codex exec --sandbox danger-full-access --skip-git-repo-check`，推理强度为 high。runner Pod 自身只挂载当前任务目录和只读 `.codex` 种子，因此把 Codex 沙箱设为 `danger-full-access` 可以避免 Kubernetes 容器里 bubblewrap 权限不足导致工具命令不可用。`codex exec` 是非交互模式，不会请求人工批准；如果改成交互 `codex`，系统会追加 `--ask-for-approval never`。

runner 镜像包含 `git`、`gh`、`openssh-client`。本机开发清单会把 `/home/YOUR_USER/.ssh` 只读挂到 runner 的 `/root/.ssh`，用于 GitHub SSH 拉取；如果宿主机已完成 `gh auth login`，可以额外设置 `CODEX_RUNNER_GH_CONFIG_HOST_PATH=/home/YOUR_USER/.config/gh` 挂载 GitHub CLI 配置。GitHub PAT 应放进 Kubernetes Secret，并通过 `CODEX_RUNNER_GITHUB_TOKEN_SECRET` 注入为 `GITHUB_TOKEN/GH_TOKEN`，不要把 token 写入 README、任务提示词、任务 env 明文字段或 git remote URL。runner Pod 会关闭 service account token 自动挂载，避免任务容器读取控制面 Kubernetes 权限。

`k8s/control-plane-hostpath.yaml` 会启用 `hostNetwork`，并设置 `CODEX_RUNNER_HOST_NETWORK=true`，用于本机开发时继承宿主机到 ccswitch 或自定义 OpenAI 兼容网关的路由。该开发 Deployment 使用 `Recreate` 策略，容器内监听 `18080` 并由 Service 暴露为 `8080`，避免重启时新旧控制面或宿主机已有服务争用端口。普通集群部署默认关闭 runner hostNetwork，需要时再通过环境变量打开。

## Kubernetes manifests

- `k8s/namespace.yaml`：`codex-tasks` 命名空间。
- `k8s/rbac.yaml`：`codex-runner` ServiceAccount 和 Pod/log/exec 相关 Role/RoleBinding。
- `k8s/control-plane.yaml`：WebUI/API 控制平面 Deployment、Service 和 PVC。
- `k8s/control-plane-hostpath.yaml`：本机单节点开发集群用的 hostPath 控制平面部署。
- `k8s/runner-template.yaml`：单任务单 Pod 的静态参考模板。

静态验证：

```bash
kubectl apply --dry-run=client -f k8s/namespace.yaml
kubectl apply --dry-run=client -f k8s/rbac.yaml
kubectl apply --dry-run=client -f k8s/control-plane.yaml
kubectl apply --dry-run=client -f k8s/runner-template.yaml
```

## API

- `GET /api/health`
- `GET /api/config`：返回 mode、host、port、public_url、node/traffic 和运行模式配置
- `GET /api/settings` / `POST /api/settings`：读取或保存 WebUI 平台设置
- `POST /api/settings/import-codex`：把外部 `.codex` 路径写入平台默认设置
- `GET /api/metrics`：返回任务数、状态计数、429/502/503 数量、活跃 session、总 rx/tx 流量和恢复调度窗口
- `GET /api/stats`：返回统计中心窗口数据、吞吐/网络/磁盘/任务时长样本
- `GET /api/throughput`：查看本地 Docker 吞吐调度状态
- `POST /api/throughput/beast` / `POST /api/throughput/config`：切换 Beast 模式或更新吞吐调度配置
- `GET /api/auth-status`：查看 `.codex`/ccswitch 配置状态
- `POST /api/auth-probe`：使用 `curl` 调用 `.codex` 默认 provider 的 `/v1/responses` 做真实通话检测
- `POST /api/validate-model`：校验模型名称格式
- `GET /api/workspaces`：列出 workspace 根目录下可选择的已有目录
- `GET /api/recovery-scheduler`：查看恢复调度器 `cwnd`、`ssthresh`、backoff 和 API probe 状态
- `GET /api/users` / `POST /api/users`：读取或保存用户列表
- `GET /api/groups` / `POST /api/groups`：读取或保存分组并发与 workspace 策略
- `GET /api/git-accounts` / `POST /api/git-accounts`：读取或新增 Git 账号引用
- `POST /api/git-accounts/{id}/test` / `DELETE /api/git-accounts/{id}`：测试或删除 Git 账号引用
- `GET /api/alert-rules` / `POST /api/alert-rules`：读取或新增告警规则
- `DELETE /api/alert-rules/{id}`：删除告警规则
- `GET /api/alerts`：读取当前告警事件
- `POST /api/alerts/{id}/ack`：确认告警事件；指标恢复后系统会自动置为 resolved
- `GET /api/ops`：读取数据库健康、平台审计、分组容量和调度状态
- `GET /api/database/health`：读取 SQLite 健康和表统计
- `GET /api/audit` / `GET /api/platform-audit`：读取任务事件包或平台审计记录
- `GET /api/tasks` / `POST /api/tasks`
- `GET /api/tasks/{id}` / `PATCH /api/tasks/{id}` / `DELETE /api/tasks/{id}`
- `GET /api/tasks/{id}/logs` / `GET /api/tasks/{id}/audit`
- `GET /api/local-folders` / `POST /api/tasks/import-local`：从本机白名单目录接管该目录最新的 Codex 会话
- `POST /api/tasks/{id}/start` / `POST /api/tasks/{id}/resume` / `POST /api/tasks/{id}/stop`
- `GET /api/tasks/{id}/manifest`

创建任务示例：

```bash
curl -s http://127.0.0.1:8080/api/tasks \
  -H 'Content-Type: application/json' \
  -d '{"title":"demo","prompt":"hello","command":"codex exec --sandbox danger-full-access --skip-git-repo-check","model":"5.5","network":{"mode":"cluster","env":{"NO_PROXY":".svc"}}}'
```

## 监测和恢复验证

API key 监测使用 `.codex/config.toml` 的 provider/base_url 和 `.codex/auth.json` 的 `OPENAI_API_KEY`，通过 `curl` 调 `/v1/responses` 做真实通话检测。模型短名映射为 `5.5 -> gpt-5.5`、`5.4 -> gpt-5.4`、`5.4mini -> gpt-5.4-mini`。WebUI 可选择 1 分钟、5 分钟、15 分钟、30 分钟探测间隔。

手动探测：

```bash
curl -fsS http://127.0.0.1:18084/api/auth-probe \
  -H 'Content-Type: application/json' \
  -d '{"model":"5.5"}' | python -m json.tool
```

期望 `auth.ok=true`、`probe_method=curl`、`http_status=200`。如果上游限流或中断，调度器会把状态置为 `no_api` 或 `backoff`，并暂停恢复任务。

恢复调度使用类似拥塞窗口的策略：先恢复 `cwnd=1` 个任务，确认窗口内没有新的 429/502/503/disconnect/pod missing 后逐步增加；如果又出现可恢复错误，降低窗口并进入 backoff。查看状态：

```bash
curl -fsS http://127.0.0.1:18084/api/recovery-scheduler | python -m json.tool
```

掐断恢复验证流程：

```bash
curl -fsS http://127.0.0.1:18084/api/tasks \
  -H 'Content-Type: application/json' \
  -d '{"title":"recovery-smoke","prompt":"/goal 给我做一个小工具","model":"5.5","managed":true}'

kubectl delete pod <pod_name> -n codex-tasks --wait=false
curl -fsS http://127.0.0.1:18084/api/auth-probe \
  -H 'Content-Type: application/json' \
  -d '{"model":"5.5"}'
```

验证点：任务先从 `running` 进入 `waiting_recovery`，错误码记录为 `pod_missing`；API probe 成功后恢复调度器重新创建 Pod，`restart_count` 增加，`/goal` 任务的恢复输入为 `/goal resume`，普通任务为 `/resume`。测试完成后停止任务：

```bash
curl -fsS http://127.0.0.1:18084/api/tasks/<task_id>/stop \
  -H 'Content-Type: application/json' \
  -d '{}'
```

本机验证记录：`hi` 任务已返回 Codex CLI 回复并标记 `succeeded`，完成 Pod 自动删除；`/goal 给我复现一个ios诸神皇冠游戏` 测试任务被删除 Pod 后进入 `waiting_recovery`，API probe 返回 200 后重新调度为 `running`，`restart_count` 从 1 增到 2，随后已手动停止为 `canceled`。

## 当前边界

这是基础版本，已把任务/CLI/Pod/WebUI/错误检测、API 监测、拥塞窗口式恢复调度、workspace 挂载和完成 Pod 清理链路跑通。runner 里的 Codex 默认使用 `danger-full-access`，隔离边界放在单任务 Pod、hostPath workspace 和只读 `.codex` 种子上，避免 bubblewrap 在 Kubernetes 容器里权限不足。

### Codex App 历史同步与存储管理

工作台左下角的 **Codex App → 同步记录** 可读取本机项目、主会话、置顶及归档状态。默认来源为 `~/.codex`，可通过 `CODEX_HISTORY_HOME` 指定其他本机 Codex 目录。同步只保存轻量目录索引；打开会话后按页读取原 JSONL，不启动 Codex、不复制整份日志，也不回写 App 数据。搜索涵盖标题、项目与提示词摘要。工作台的重命名、移动、置顶、归档和回收站仅作用于自己的记录。历史消息可复用为新任务；“导出已载入”导出当前页面范围，不代表完整日志。

也可以单独同步到正式工作台的数据目录，无需启动执行服务：

```bash
python3 scripts/sync_codex_history.py
# 自定义源和目标目录
python3 scripts/sync_codex_history.py --codex-home /path/to/.codex --data-dir /path/to/workbench-data
```

工作空间导航中的独立 **存储** 页面可选择已登记项目、Codex 数据或工作台数据，查看逻辑大小、分配大小、目录占用和磁盘剩余空间。扫描按需执行，8 秒 / 20 万文件上限，超限标注部分统计。只对完整扫描中的已识别缓存提供清理预览，确认后调用系统 `trash`；支持系统回收站恢复，不提供永久删除。源历史、工作台状态、Git 跟踪文件和有工作台任务运行的项目受到保护。移入回收站通常不会立即释放磁盘空间；本工具不会清空回收站。外部程序的文件使用情况无法完整检测，整理前应关闭相关程序。

本机历史与存储接口仅向回环地址上的管理员开放。现有用户选择器不是正式网络认证；多用户远程部署需要先接入真正的认证与授权。

详细实现、普通/Beast 模式、本会话累计工作与新 agent 接手须知统一见 [分析与交接报告](reports/codexplusplus-analysis-2026-09-19.md)。智能管控默认展开，窄屏放在会话下方；存储支持直接访问 `/#storage`。
