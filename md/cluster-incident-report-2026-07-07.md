# k8s-codex 集群 429 / 重连 / Pod 重建问题汇报

时间：2026-07-07

## 当前状态

- 服务已按要求停止。
- `codex-control-plane-dev` deployment 当前为 `0/0`。
- `recovery_watchdog.py` 未运行。
- 本地 `kubectl port-forward -n codex-tasks svc/codex-control-plane-dev 18084:8080` 未运行。
- `codex-tasks` namespace 中仅剩 `codex-config-sync` 的 `Completed` 历史 pod。
- 项目 runner pod 已删除。
- 数据和项目目录未删除。

## 结论

本次主要问题不是节点资源不足，也不是镜像或 Kubernetes 调度失败。主因是调度恢复逻辑在短时间内把并发推高，并且按“任务记录”而不是按“项目槽位”恢复，导致同一项目多个历史 waiting 任务也被拉起，API 上游返回并发限制，随后触发 `Reconnecting...`、watchdog 回收 pod、调度器继续重建的循环。

429 的性质更接近“并发流限制”：

```text
Concurrency limit exceeded for user, please retry later
```

不是磁盘、内存、PID、镜像拉取、调度器资源不足导致。

## 证据

### 1. 节点健康

`kubectl describe node dev-node` 显示：

- `Ready=True`
- `MemoryPressure=False`
- `DiskPressure=False`
- `PIDPressure=False`
- `NetworkUnavailable=False`
- Node 事件为空

磁盘也正常：

- `/` 可用约 `84G`
- inode 使用约 `6%`

### 2. Kubernetes 事件不是节点故障

`kubectl get events -n codex-tasks --sort-by=.lastTimestamp` 中主要是：

- `Scheduled`
- `Pulled`
- `Created`
- `Started`
- `Killing`

未看到关键节点故障信号：

- 无 `Evicted`
- 无 `OOMKilled`
- 无 `ImagePullBackOff`
- 无 `FailedMount`
- 无 `FailedScheduling`

控制面曾有一次 readiness/liveness 探针超时，被 kubelet 重启，原因是启动慢导致 `connection refused`，不是节点资源压力。

### 3. 日志显示并发推高后开始重连/回收

`data/recovery_watchdog.log` 里关键节点：

- `01:54` 左右：`running=10`
- `02:02` 左右：`running=14`
- `02:06` 左右：`running=21`
- 同时出现大量：
  - `recoverable signal in logs; recycling pod ...`
  - `quiet resume timeout; recycling pod ...`
  - `api_ok=False`
  - `api probe failed once`

这说明系统从低并发恢复转成了较高并发冲刺，随后上游流式连接开始失败，watchdog 将失败视为可恢复错误并回收 pod。

### 4. 低并发下 API 恢复正常

当手动把运行流压低后，`/api/auth-probe` 恢复：

```json
{
  "ok": true,
  "http_status": 200
}
```

之后试到 2 个并发，probe 仍为 200。这说明 API key 本身可用，节点也能正常运行任务。问题出现在并发扩张和重建策略上。

## 触发链路

1. 多个项目存在历史 `waiting_recovery` / `resumecli` / `watchdog` 任务记录。
2. 恢复调度按任务记录恢复，而不是按项目去重。
3. 同一项目可被拉起多个 pod。
4. beast mode / 手动全量恢复将并发推到 10、14、21 甚至更高。
5. 上游返回 `429 Concurrency limit exceeded for user`。
6. Codex CLI 输出 `ERROR: Reconnecting... 1/5`。
7. watchdog 看到 reconnect / recoverable signal，删除 pod。
8. 调度器或 watchdog 继续创建/恢复任务。
9. 形成“高并发 -> 429 -> 重连 -> 删除 -> 重建 -> 更高抖动”的循环。

## 已做处理

- 停止 `recovery_watchdog.py`。
- 关闭自动恢复。
- 删除项目 runner pod。
- 缩容控制面到 0。
- 保留数据目录、任务记录、项目目录。
- 修改过部分代码，方向包括：
  - stale goal 识别补充。
  - `recover_delay_seconds=0` / `recovery_backoff_seconds=0` 不再被 `or 60` 错误覆盖。
  - 恢复窗口按项目去重，避免同一项目多条 waiting 记录一起拉起。
  - smoke 增加了延迟恢复和项目去重相关测试。

## 仍需修复

恢复前建议继续完成这些修复，不要直接开全量：

1. watchdog 不应默认强行写入 beast 参数。
2. 恢复调度必须以“项目”为并发单位，而不是历史任务记录。
3. watchdog 看到 `Reconnecting...` 时不应立即删 pod；应先等 API probe 和短窗口确认。
4. 遇到 `429 Concurrency limit exceeded` 应全局降窗并暂停新增，而不是继续补齐任务。
5. `beast mode` 需要明确开关，并且仍应有硬上限，例如 2、3、4 逐步提升，不能直接 17/50。
6. 控制面启动较慢时 liveness probe 容易过早杀进程，建议调大 initialDelay/timeout，避免重启造成误判。

## 建议恢复步骤

不要一次性恢复 17 个项目。建议按下面流程：

1. 启动 control-plane，但先保持 `auto_recover_enabled=false`。
2. 开 port-forward。
3. probe API，确认 200。
4. 手动启动 1 个项目，观察 1-2 分钟。
5. probe 仍为 200，再加到 2 个项目。
6. 2 个稳定后再尝试 3 个。
7. 一旦出现 429 或连续 reconnect，立即降回上一个稳定并发。
8. 自动恢复开启前，确认代码已按项目去重并限制窗口。

当前已知稳定点：1-2 个并发时 API probe 为 200。更高并发需要重新小步测试。

## 简短回答：是不是 429？

是，429 是本次重连风暴的直接触发因素之一，但不是“额度总量不够”的证据。更准确地说，是调度器/手动恢复把并发流打太高，上游返回并发限制；随后 watchdog 的重建策略放大了问题。

