"""Task runner implementations for simulator, local subprocess, and kubectl modes."""

from __future__ import annotations

import os
import platform
import queue
import shlex
import signal
import subprocess
import threading
import time
from uuid import uuid4

from .workbench import resumable_session
from .codex_adapter.launch import build_managed_argv, managed_command, is_codex_argv, execution_context_snapshot, safe_argv
from .codex_adapter.events import normalize_event
from .platform_compat import command_argv, join_command, windows_process_argv
from .config import Settings
from .kubernetes import KubectlRunner, manifest_json, recovery_command
from .docker_runner import make_executor, MockDockerExecutor, DockerExecutor
from .mac_worker import MacWorkerClient, MacWorkerError
from .session_policy import (
    RECOVERABLE_EXIT_CODES,
    RECOVERABLE_HTTP_STATUSES,
    SessionAnomaly,
    SessionHealthPolicy,
    detect_completion_signal,
    detect_goal_resume_required,
    detect_http_status,
    detect_recoverable_error,
    detect_retry_after,
    detect_session_id,
    detect_stale_goal,
    detect_text_anomaly,
    incremental_log_lines,
)
from .terminal_runtime import terminal_hub, spawn_pty, drain_pty, iter_pipe_output, windows_terminal_available, spawn_windows_terminal, drain_windows_terminal
from .capacity_provider import DisconnectedCapacityProvider, capacity_decision
from .throughput_scheduler import ThroughputScheduler
from .models import Task, TaskNotFound, TaskStatus
from .state import TaskStore

MODEL_NAME_MAP = {
    "5.5": "gpt-5.5",
    "5.4": "gpt-5.4",
    "5.4mini": "gpt-5.4-mini",
    "gpt-5.6-luna": "gpt-5.6-luna",
    "gpt-5.6-sol": "gpt-5.6-sol",
    "gpt-5.6-terra": "gpt-5.6-terra",
    "gpt-6.1-sol": "gpt-6.1-sol",
    "gpt-6-astra": "gpt-6-astra",
    "gpt-6-sol": "gpt-6-sol",
    "gpt-6-luna": "gpt-6-luna",
}
REASONING_EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}


def pod_unschedulable(pod: dict) -> str:
    status = pod.get("status", {}) if isinstance(pod, dict) else {}
    for condition in status.get("conditions") or []:
        if condition.get("type") == "PodScheduled" and condition.get("status") == "False" and condition.get("reason") == "Unschedulable":
            return str(condition.get("message") or "pod unschedulable")
    return ""


def runtime_patch(**kwargs) -> dict:
    return {"runtime": {key: value for key, value in kwargs.items() if value is not None}}


def mapped_model(value: str | None) -> str:
    raw = str(value or "gpt-5.6-luna")
    return MODEL_NAME_MAP.get(raw, raw)


def managed_codex_command(command: str, model: str | None, reasoning_effort: str | None = None, fast_mode: bool = False, *, windows: bool = False, model_capabilities: dict | None = None) -> str:
    return managed_command(command, mapped_model(model) if model else None, reasoning_effort, fast_mode,
                           windows=windows, model_capabilities=model_capabilities)


def local_mac_codex_command(command: str) -> str:
    """The Worker uses the same permission policy as every managed backend."""
    return managed_command(command)


def orchestrator_owned(task: Task) -> bool:
    return task.metadata.get("controller_owner") == "project_orchestrator"


def legacy_auto_restart(task: Task) -> bool:
    return not orchestrator_owned(task) and bool(task.metadata.get("auto_restart", True))


def windows_command_line(command: str) -> str:
    """Normalize managed Codex arguments for cmd.exe quoting rules."""
    try:
        return join_command(command_argv(command, windows=True), windows=True)
    except ValueError:
        return command


def default_resume_command(prompt: str) -> str:
    return "/goal resume" if "/goal" in prompt.lower() else "/resume"


def is_continuous_goal_task(task: Task) -> bool:
    if orchestrator_owned(task):
        return False
    prompt = task.prompt.lower()
    resume_command = str(task.metadata.get("resume_command") or "").lower()
    imported = bool(task.metadata.get("imported_local_task") or task.metadata.get("resume_latest"))
    default_enabled = (
        "/goal" in prompt
        or resume_command.startswith("/goal")
        or (imported and bool(legacy_auto_restart(task)))
    )
    return bool(task.metadata.get("auto_continue_goal", default_enabled)) and (default_enabled or bool(task.metadata.get("goal")))


class TaskManager:
    def __init__(self, settings: Settings, store: TaskStore) -> None:
        self.settings = settings
        self.store = store
        self._kubectl = KubectlRunner(settings)
        self._docker_exec = make_executor(settings, force_mock=settings.docker_mock)
        mac_worker_token = settings.mac_worker_token
        if not mac_worker_token and settings.mac_worker_token_file and settings.mac_worker_token_file.exists():
            mac_worker_token = settings.mac_worker_token_file.read_text(encoding="utf-8").strip()
        self._mac_worker = MacWorkerClient(settings.mac_worker_socket, token=mac_worker_token)
        self._session_policy = SessionHealthPolicy(settings.session_stall_timeout_seconds)
        self._session_health_stop = threading.Event()
        self._throughput_sched = ThroughputScheduler(
            max_concurrent=settings.throughput_max_concurrent,
            min_concurrent=settings.throughput_min_concurrent,
            beast_mode=settings.throughput_beast_mode,
        )
        self._docker_watchers: dict[str, threading.Event] = {}
        self._stops: dict[str, threading.Event] = {}
        self._pty_pids: dict[str, int] = {}
        self._windows_terminals = {}
        self._processes: dict[str, subprocess.Popen[str]] = {}
        self._lock = threading.RLock()
        self._admission_lock = threading.RLock()
        self.capacity_provider = DisconnectedCapacityProvider()
        threading.Thread(target=self._session_health_loop, daemon=True).start()

    def configure_pending_execution(self, task_id: str, data: dict) -> Task:
        """Persist composer tuning and rebuild the command before admission."""
        with self._admission_lock:
            task = self.store.get_task(task_id)
            if task.status != 'pending':
                raise ValueError('任务已启动，模型与推理强度请用于下一轮')
            model = str(data.get('model') or task.metadata.get('model') or 'gpt-5.6-luna')
            effort = str(data.get('reasoning_effort') or task.metadata.get('reasoning_effort') or '')
            if len(effort) > 120 or any(ord(char) < 32 for char in effort):
                raise ValueError('不支持的推理强度')
            metadata = {'model': model, 'model_name': mapped_model(model), 'reasoning_effort': effort}
            if task.metadata.get('managed', True):
                metadata['command'] = managed_codex_command(
                    str(task.metadata.get('command') or self.settings.default_command),
                    model, effort, bool(task.metadata.get('fast_mode')), windows=self.settings.mode == 'local-win',
                    model_capabilities=task.metadata.get('model_capabilities'))
                updated_argv = command_argv(metadata['command'], windows=self.settings.mode == 'local-win')
                if is_codex_argv(updated_argv):
                    metadata['managed_argv'] = updated_argv
            return self.store.patch_task(task_id, metadata=metadata)

    def create_task_record(self, data: dict) -> Task:
        title = str(data.get("title") or data.get("name") or "untitled")
        prompt = str(data.get("prompt") or "")
        model = str(data.get("model") or ("" if data.get("controller_owner") == "project_orchestrator" else "gpt-5.6-luna"))
        reasoning_effort = str(data.get("reasoning_effort") or "")
        if len(reasoning_effort) > 120 or any(ord(char) < 32 for char in reasoning_effort):
            raise ValueError('不支持的推理强度')
        fast_mode = bool(data.get("fast_mode", False))
        managed = bool(data.get("managed", True))
        command = str(data.get("command") or self.settings.default_command)
        terminal_mode = bool(data.get("terminal_mode", False))
        if terminal_mode and self.settings.mode not in {"local", "local-mac", "local-win", "simulator"}:
            raise ValueError("PTY execution requires a native runner")
        if terminal_mode and self.settings.mode == "local-win" and not windows_terminal_available():
            raise ValueError("Windows ConPTY requires Windows 10/11 and pywinpty; install requirements-windows.txt or choose standard execution")
        if terminal_mode and self.settings.mode == "local" and self.settings.docker_mode_enabled:
            raise ValueError("PTY execution requires native local mode, not Docker")
        if managed:
            command = managed_codex_command(command, model, reasoning_effort, fast_mode, windows=self.settings.mode == "local-win", model_capabilities=data.get("model_capabilities"))
            if self.settings.mode == "local-win":
                command = windows_command_line(command)
        network = data.get("network") or {}
        if not isinstance(network, dict):
            network = {}
        node = data.get("node") or {}
        if not isinstance(node, dict):
            node = {}
        metadata = {
            "controller_owner": str(data.get("controller_owner") or "legacy"),
            "orchestration_run_id": str(data.get("orchestration_run_id") or ""),
            "orchestration_project_id": str(data.get("orchestration_project_id") or ""),
            "orchestration_task_id": str(data.get("orchestration_task_id") or ""),
            "orchestration_generation": int(data.get("orchestration_generation") or 0),
            "model_capabilities": data.get("model_capabilities") if isinstance(data.get("model_capabilities"), dict) else {},
            "automation_id": str(data.get("automation_id") or ""),
            "automation_run_id": str(data.get("automation_run_id") or ""),
            "workbench": bool(data.get("workbench", False)),
            "start_at": float(data.get("start_at") or 0),
            "stop_at": float(data.get("stop_at") or 0),
            "run_for_seconds": float(data.get("run_for_seconds") or 0),
            "launch_mode": str(data.get("launch_mode") or "now"),
            "conversation_id": str(data.get("conversation_id") or uuid4().hex),
            "goal": str(data.get("goal") or ""),
            "auto_continue_goal": bool(data.get("auto_continue_goal", "/goal" in prompt.lower())),
            "max_restart_attempts": int(data.get("max_restart_attempts", self.settings.max_restart_attempts)),
            "command": command,
            "terminal_mode": terminal_mode,
            "network": network,
            "node": node,
            "codex_config": data.get("codex_config") if isinstance(data.get("codex_config"), dict) else {},
            "workspace": data.get("workspace") if isinstance(data.get("workspace"), dict) else {},
            "model": model,
            "model_name": mapped_model(model),
            "reasoning_effort": reasoning_effort,
            "fast_mode": fast_mode,
            "managed": managed,
            "auto_restart": False if terminal_mode else bool(data.get("auto_restart", self.settings.auto_restart_enabled)),
            "recover_delay_seconds": int(60 if data.get("recover_delay_seconds") in (None, "") else data.get("recover_delay_seconds")),
            "resume_command": str(data.get("resume_command") or ("/goal resume" if data.get("goal") else default_resume_command(prompt))),
            "cpu_limit": str(data.get("cpu_limit") or "1000m"),
            "memory_limit": str(data.get("memory_limit") or "1Gi"),
            "continued_from_task_id": str(data.get("continued_from_task_id") or ""),
            "continued_from_session_id": str(data.get("continued_from_session_id") or ""),
            "imported_local_task": bool(data.get("imported_local_task", False)),
            "resume_latest": bool(data.get("resume_latest", False)),
            "local_session_mode": str(data.get("local_session_mode") or ""),
            "local_source_path": str(data.get("local_source_path") or ""),
            "runtime": {"traffic_rx_bytes": 0, "traffic_tx_bytes": 0, "restart_count": 0, "last_cli_output": ""},
        }
        if metadata["controller_owner"] == "project_orchestrator":
            metadata.update(auto_restart=False, auto_continue_goal=False)
        # Persist the actual policy and context atomically with the launch record.
        supplied_argv = data.get("managed_argv")
        argv = [str(item) for item in supplied_argv] if isinstance(supplied_argv, list) and supplied_argv else command_argv(command, windows=self.settings.mode == "local-win")
        if isinstance(supplied_argv, list) and supplied_argv or managed and is_codex_argv(argv):
            metadata["managed_argv"] = argv
        supplied_context = data.get("execution_context") if isinstance(data.get("execution_context"), dict) else {}
        context_env = {**os.environ, **self.settings.extra_env, **{str(k): str(v) for k, v in (network.get("env") or {}).items()}}
        metadata["execution_context"] = execution_context_snapshot(
            argv, cwd=str(metadata["workspace"].get("project_dir") or ""), env=context_env,
            host_id=str(supplied_context.get("host_id") or self.settings.mode),
            os_user=str(supplied_context.get("os_user") or ""),
            cli_version=str(supplied_context.get("cli_version") or "unknown"),
            profile=str(supplied_context.get("profile") or ""))
        if isinstance(data.get("user"), dict):
            metadata["user"] = data["user"]
        if isinstance(data.get("git_account"), dict):
            metadata["git_account"] = data["git_account"]
        return self.store.create_task(title, prompt, namespace=self.settings.namespace, metadata=metadata)

    def create_and_start(self, data: dict) -> Task:
        task = self.create_task_record(data)
        return self.start_task(task.id)

    def capacity_status(self) -> dict:
        return capacity_decision(self.capacity_provider, active=self.store.execution_count(),
                                 maximum=self._throughput_sched.max_concurrent)

    def start_task(self, task_id: str) -> Task:
        # All manual, recovery and throughput starts share this process-local gate.
        with self._admission_lock:
            task = self.store.get_task(task_id)
            if task.status in {"running", "queued", "succeeded", "failed", "canceled"}:
                return task
            if task.metadata.get("archived") or task.metadata.get("deleted_at"):
                raise ValueError("请先恢复会话，再启动")
            now = time.time()
            deadlines = [float(v) for v in (task.metadata.get('stop_at'), (task.metadata.get('runtime') or {}).get('deadline_at')) if v]
            deadline = min(deadlines) if deadlines else 0
            if deadline and now >= float(deadline):
                return self._stop_admitted_task(task_id, reason='schedule_deadline')
            if float(task.metadata.get('start_at') or 0) > now or task.metadata.get('launch_mode') == 'draft':
                return task
            decision = self.capacity_status()
            if decision["available"] <= 0:
                raise ValueError(decision["reason"])
            return self._start_admitted_task(task_id)

    def _start_admitted_task(self, task_id: str) -> Task:
        task = self.store.get_task(task_id)
        guard = getattr(self, '_workspace_admission', None)
        if guard:
            guard(task)
        if task.status == TaskStatus.RUNNING.value:
            return task
        if task.status == TaskStatus.WAITING_RECOVERY.value:
            runtime = task.metadata.get("runtime") if isinstance(task.metadata.get("runtime"), dict) else {}
            restart_count = int(runtime.get("restart_count") or 0) + 1
            continuing = bool(runtime.get("goal_continuation_pending"))
            error_retries = int(runtime.get("error_retry_count", runtime.get("restart_count", 0)) or 0) + (0 if continuing else 1)
            self.store.patch_task(
                task.id,
                metadata=runtime_patch(
                    restart_count=restart_count,
                    error_retry_count=error_retries,
                    goal_continuation_pending=False,
                    waiting_recovery=False,
                    recovery_restarting=True,
                    restarted_at=time.time(),
                ),
            )
            self.store.add_log_event(task.id, "继续推进目标" if continuing else f"异常后重连，第 {error_retries} 次", event_type="recovery")
            task = self.store.get_task(task_id)
        if task.status in {TaskStatus.SUCCEEDED.value, TaskStatus.FAILED.value, TaskStatus.CANCELED.value}:
            self.store.add_log_event(task_id, "terminal task cannot be restarted; create a new task", level="warning", event_type="warning")
            return task
        runtime = task.metadata.get("runtime") if isinstance(task.metadata.get("runtime"), dict) else {}
        if not runtime.get("input_logged"):
            self.store.add_log_event(task.id, task.prompt, event_type="input", metadata={"stream": "stdin"})
            self.store.patch_task(task.id, metadata=runtime_patch(input_logged=True))
            task = self.store.get_task(task_id)
        if task.metadata.get("terminal_mode") and self.settings.mode == "local":
            return self._start_terminal(task)
        if self.settings.mode == "kubectl":
            return self._start_kubectl(task)
        if self.settings.mode == "local":
            if self.settings.docker_mode_enabled:
                return self._start_docker(task)
            return self._start_local(task)
        if self.settings.mode == "docker":
            return self._start_docker(task)
        if self.settings.mode == "local-mac":
            return self._start_local_mac(task)
        if self.settings.mode == "local-win":
            return self._start_local_win(task)
        return self._start_simulator(task)

    def stop_task(self, task_id: str, *, reason: str = "operator") -> Task:
        with self._admission_lock:
            return self._stop_admitted_task(task_id, reason=reason)

    def _stop_admitted_task(self, task_id: str, *, reason: str = "operator") -> Task:
        terminal = self._windows_terminals.get(task_id)
        if terminal and terminal.isalive():
            subprocess.run(["taskkill", "/PID", str(terminal.pid), "/T", "/F"], capture_output=True, check=False)
        pid = self._pty_pids.get(task_id)
        if pid:
            try:
                os.killpg(pid, signal.SIGTERM)
                def force_stop():
                    if self._pty_pids.get(task_id) == pid:
                        try:
                            os.killpg(pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                timer = threading.Timer(3, force_stop)
                timer.daemon = True
                timer.start()
            except ProcessLookupError:
                pass
        # stop docker container if running
        try:
            container_name = self.store.get_task(task_id).metadata.get("container_name") or ""
            if container_name and self._docker_exec:
                self._docker_exec.stop(task_id)
        except Exception:
            pass
        task = self.store.get_task(task_id)
        stop = self._stops.get(task_id)
        if stop:
            stop.set()
        process = self._processes.get(task_id)
        if process and process.poll() is None:
            self._terminate_native_process(process)
        if self.settings.mode == "local-mac":
            try:
                self._mac_worker.stop(task_id)
            except MacWorkerError as exc:
                self.store.add_log_event(task_id, str(exc), level="warning", event_type="warning")
        if self.settings.mode == "kubectl" and task.pod_name:
            try:
                message = self._kubectl.delete_task(task.pod_name)
                self.store.add_log_event(task_id, message or "pod delete requested", event_type="k8s")
            except Exception as exc:
                self.store.add_log_event(task_id, str(exc), level="error", event_type="error")
        if task.status not in {TaskStatus.SUCCEEDED.value, TaskStatus.FAILED.value, TaskStatus.CANCELED.value}:
            self.store.patch_task(task_id, metadata=runtime_patch(cancel_reason=reason))
            return self.store.transition_task(task_id, TaskStatus.CANCELED.value, message=f"task stopped: {reason}")
        return task

    def manifest_for(self, task_id: str) -> str:
        return manifest_json(self.store.get_task(task_id), self.settings)

    def start_existing_watchers(self) -> None:
        if self.settings.mode == "local-win":
            for item in self.store.list_tasks(status=TaskStatus.RUNNING.value):
                task = self.store.get_task(item["id"])
                if orchestrator_owned(task):
                    continue
                if task.metadata.get("terminal_mode"):
                    self.store.transition_task(task.id, "failed", message="control plane restarted; terminal capture disconnected")
                elif legacy_auto_restart(task):
                    self._mark_waiting_recovery(task.id, "local-win control plane restarted; reopening CLI", error_code="control_plane_restarted")
            return
        if self.settings.mode == "local-mac":
            for item in self.store.list_tasks(status=TaskStatus.RUNNING.value):
                if orchestrator_owned(self.store.get_task(item["id"])):
                    continue
                self._new_stop(item["id"])
                self._thread(self._watch_local_mac, item["id"])
            return
        if self.settings.mode != "kubectl":
            return
        for item in self.store.list_tasks(status=TaskStatus.RUNNING.value):
            task = self.store.get_task(item["id"])
            if task.pod_name and not orchestrator_owned(task):
                self._thread(self._watch_kubectl, task.id)

    def _new_stop(self, task_id: str) -> threading.Event:
        with self._lock:
            stop = threading.Event()
            self._stops[task_id] = stop
            return stop

    def _thread(self, target, task_id: str) -> None:
        thread = threading.Thread(target=target, args=(task_id,), daemon=True)
        thread.start()

    def _transition_running(self, task: Task, session_id: str, pod_name: str, node_name: str) -> Task:
        started_at = time.time()
        runtime = task.metadata.get('runtime') or {}
        if task.metadata.get('run_for_seconds') and not runtime.get('deadline_at'):
            self.store.patch_task(task.id, metadata=runtime_patch(deadline_at=started_at+float(task.metadata['run_for_seconds']), first_started_at=started_at))
        self.store.patch_task(
            task.id,
            session_id=session_id,
            namespace=self.settings.namespace,
            pod_name=pod_name,
            node_name=node_name,
            metadata=runtime_patch(started_at=started_at, last_heartbeat=started_at, last_progress_at=started_at, waiting_recovery=False, recovery_restarting=False, unresolved_execution_error=False),
        )
        return self.store.transition_task(task.id, TaskStatus.RUNNING.value, message="runner started")

    def _session_health_loop(self) -> None:
        interval = max(1.0, self.settings.session_health_interval_seconds)
        while not self._session_health_stop.wait(interval):
            try:
                self._session_health_tick()
            except Exception:
                pass

    def _session_health_tick(self, *, now: float | None = None) -> list[str]:
        if self.settings.mode == "simulator":
            return []
        current = time.time() if now is None else now
        recovered: list[str] = []
        for item in self.store.list_tasks(status=TaskStatus.RUNNING.value, limit=500):
            task = self.store.get_task(item["id"])
            if not bool(legacy_auto_restart(task)):
                continue
            runtime = task.metadata.get("runtime") if isinstance(task.metadata.get("runtime"), dict) else {}
            anomaly = self._session_policy.stalled(runtime, now=current)
            if not anomaly:
                continue
            with self._lock:
                latest = self.store.get_task(task.id)
                if latest.status != TaskStatus.RUNNING.value:
                    continue
                stop = self._stops.get(task.id)
                if stop:
                    stop.set()
                self._mark_waiting_recovery(task.id, anomaly.reason, error_code=anomaly.code)
                self._terminate_task_runtime(latest)
                recovered.append(task.id)
        return recovered

    def _terminate_native_process(self, process: subprocess.Popen[str]) -> None:
        if process.poll() is not None:
            return
        if platform.system().lower() == "windows":
            result = subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True,
                                    check=False, timeout=10)
            if result.returncode and process.poll() is None:
                process.kill()
            process.wait(timeout=5)
            return
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            process.send_signal(signal.SIGTERM)
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=3)

    def _terminate_task_runtime(self, task: Task) -> None:
        if self.settings.mode == "local-mac":
            try:
                self._mac_worker.stop(task.id)
            except MacWorkerError:
                pass
            return
        if self.settings.mode in {"docker", "local"} and task.metadata.get("container_name"):
            try:
                self._docker_exec.stop(task.id)
            except Exception:
                pass
            return
        if self.settings.mode == "kubectl" and task.pod_name:
            try:
                self._kubectl.delete_task(task.pod_name)
            except Exception:
                pass
            return
        process = self._processes.get(task.id)
        if process:
            self._terminate_native_process(process)

    def _mark_waiting_recovery(
        self,
        task_id: str,
        message: str,
        *,
        http_status: int | None = None,
        retry_after_seconds: int | None = None,
        error_code: str | None = None,
    ) -> Task:
        with self._admission_lock:
            task = self.store.get_task(task_id)
            if orchestrator_owned(task) or task.status in {"canceled","failed","succeeded"}:
                return task
            runtime = task.metadata.get("runtime") if isinstance(task.metadata.get("runtime"), dict) else {}
            restart_count = int(runtime.get("error_retry_count", runtime.get("restart_count", 0)) or 0)
            recover_delay = task.metadata.get("recover_delay_seconds")
            delay = retry_after_seconds if retry_after_seconds is not None else int(60 if recover_delay in (None, "") else recover_delay)
            next_retry_at = time.time() + max(0, int(delay))
            self.store.add_log_event(
                task_id,
                message,
                level="error",
                event_type="recovery",
                http_status=http_status,
                error_code=error_code or (str(http_status) if http_status else "recoverable_error"),
                retry_after_seconds=retry_after_seconds,
                transient=True,
            )
            recovery_runtime = runtime_patch(
                waiting_recovery=True,
                recovery_restarting=False,
                retry_reason=message,
                goal_continuation_pending=False,
                next_retry_at=next_retry_at,
                last_recoverable_at=time.time(),
                last_recoverable_http_status=http_status,
                last_recoverable_error_code=error_code or (str(http_status) if http_status else "recoverable_error"),
            )
            if error_code == "pod_missing":
                recovery_runtime["runtime"]["pod_phase"] = "Missing"
            self.store.patch_task(
                task_id,
                metadata=recovery_runtime,
                last_http_status=http_status,
                last_error_code=error_code or (str(http_status) if http_status else "recoverable_error"),
                last_error_message=message,
                retry_after_seconds=retry_after_seconds,
            )
            retry_limit = int(task.metadata.get("max_restart_attempts", self.settings.max_restart_attempts))
            if retry_limit > 0 and restart_count >= retry_limit:
                self.store.patch_task(task_id, metadata=runtime_patch(waiting_recovery=False, recovery_exhausted=True, finished_at=time.time()))
                return self.store.transition_task(task_id, TaskStatus.FAILED.value, message="recoverable error retry limit reached")
            if task.status != TaskStatus.WAITING_RECOVERY.value:
                return self.store.transition_task(task_id, TaskStatus.WAITING_RECOVERY.value, message=message)
            return self.store.get_task(task_id)

    def _mark_goal_continuation(self, task_id: str, message: str, *, exit_code: int | None = None) -> Task:
        with self._admission_lock:
            task = self.store.get_task(task_id)
            if orchestrator_owned(task) or task.status in {"canceled","failed","succeeded"}:
                return task
            runtime = task.metadata.get("runtime") if isinstance(task.metadata.get("runtime"), dict) else {}
            continuation_count = int(runtime.get("continuation_count") or 0) + 1
            self.store.add_log_event(task_id, message, event_type="recovery", session_id=task.session_id)
            self.store.patch_task(
                task_id,
                metadata=runtime_patch(
                    exit_code=exit_code,
                    completion_detected=False,
                    waiting_recovery=True,
                    recovery_restarting=False,
                    retry_reason=message,
                    next_retry_at=time.time() + 1,
                    last_goal_turn_completed_at=time.time(),
                    goal_continuation_pending=True,
                    continuation_count=continuation_count,
                ),
            )
            if task.status != TaskStatus.WAITING_RECOVERY.value:
                return self.store.transition_task(task_id, TaskStatus.WAITING_RECOVERY.value, message=message)
            return self.store.get_task(task_id)

    def _mark_goal_resume_required(self, task_id: str, message: str) -> Task:
        with self._admission_lock:
            task = self.store.get_task(task_id)
            if orchestrator_owned(task) or task.status in {"canceled","failed","succeeded"}:
                return task
            self.store.add_log_event(
                task_id,
                "goal paused or blocked; scheduling /goal resume",
                level="warning",
                event_type="recovery",
                error_code="goal_resume_required",
                session_id=task.session_id,
            )
            self.store.patch_task(
                task_id,
                metadata={
                    "resume_command": "/goal resume",
                    "auto_continue_goal": True,
                    **runtime_patch(
                        waiting_recovery=True,
                        recovery_restarting=False,
                        retry_reason=message,
                        next_retry_at=time.time(),
                        goal_resume_required_at=time.time(),
                    ),
                },
                last_error_code="goal_resume_required",
                last_error_message=message,
            )
            if task.status != TaskStatus.WAITING_RECOVERY.value:
                return self.store.transition_task(task_id, TaskStatus.WAITING_RECOVERY.value, message="goal paused or blocked; resume queued")
            return self.store.get_task(task_id)

    def _mark_stale_goal(self, task_id: str, message: str) -> Task:
        with self._admission_lock:
            task = self.store.get_task(task_id)
            if task.status in {'canceled','failed','succeeded'}:
                return task
            self.store.patch_task(
                task_id,
                metadata=runtime_patch(
                    cancel_reason="stale_goal",
                    stale_goal_at=time.time(),
                    waiting_recovery=False,
                    recovery_restarting=False,
                    finished_at=time.time(),
                ),
                last_error_code="stale_goal",
                last_error_message=message,
            )
            return self.store.transition_task(task_id, TaskStatus.CANCELED.value, message="stale goal; create fresh task")

    def recover_waiting_tasks(self, *, max_attempts: int | None = None, batch_limit: int | None = None, ignore_delay: bool = False) -> list[Task]:
        now = time.time()
        recovered: list[Task] = []
        limit = max_attempts or self.settings.max_restart_attempts
        for item in self.store.list_tasks(status=TaskStatus.WAITING_RECOVERY.value, limit=500):
            if batch_limit is not None and len(recovered) >= max(0, batch_limit):
                break
            task = self.store.get_task(item["id"])
            runtime = task.metadata.get("runtime") if isinstance(task.metadata.get("runtime"), dict) else {}
            if not bool(legacy_auto_restart(task)):
                continue
            task_limit = int(task.metadata.get("max_restart_attempts", limit))
            if not runtime.get("goal_continuation_pending") and task_limit > 0 and int(runtime.get("error_retry_count", runtime.get("restart_count", 0)) or 0) >= task_limit:
                self.store.patch_task(task.id, metadata=runtime_patch(waiting_recovery=False, recovery_exhausted=True, finished_at=now))
                recovered.append(self.store.transition_task(task.id, TaskStatus.FAILED.value, message="recoverable error retry limit reached"))
                continue
            if (not ignore_delay or task.metadata.get("workbench")) and float(runtime.get("next_retry_at") or 0) > now:
                continue
            recovered.append(self.start_task(task.id))
        return recovered

    def _start_simulator(self, task: Task) -> Task:
        terminal_hub.begin(task.id, kind="simulator")
        session_id = f"sim-{uuid4().hex[:12]}"
        pod_name = f"sim-pod-{task.id[:8]}"
        self._new_stop(task.id)
        started = self._transition_running(task, session_id, pod_name, "simulator-node")
        self.store.add_log_event(task.id, f"simulator started: {task.metadata.get('command')}", event_type="started", session_id=session_id)
        self._thread(self._run_simulator, task.id)
        return started

    def _run_simulator(self, task_id: str) -> None:
        stop = self._stops[task_id]
        try:
            task = self.store.get_task(task_id)
        except TaskNotFound:
            return
        prompt = task.prompt.lower()
        forced_status = 429 if "429" in prompt else 503 if "503" in prompt else None
        for index, line in enumerate(["codex cli boot", f"session_id={task.session_id}", "network probe ok", "stream opened", "task running"], start=1):
            if stop.wait(float(os.environ.get("CODEX_SIMULATOR_STEP_SECONDS", "0.25"))):
                return
            try:
                terminal_hub.append(task_id, line + "\r\n")
                self.store.add_log_event(task_id, line, session_id=task.session_id)
                self.store.patch_task(task_id, metadata=runtime_patch(traffic_rx_bytes=index * 2048, traffic_tx_bytes=index * 1024, last_heartbeat=time.time(), last_cli_output=line, last_cli_output_at=time.time()))
            except TaskNotFound:
                return
        try:
            if forced_status:
                message = f"codex returned http {forced_status}"
                self.store.patch_task(task_id, metadata=runtime_patch(exit_code=1))
                if legacy_auto_restart(task):
                    self._mark_waiting_recovery(task_id, message, http_status=forced_status, retry_after_seconds=detect_retry_after(message), error_code=str(forced_status))
                else:
                    self.store.add_log_event(task_id, message, level="error", event_type="error", http_status=forced_status, session_id=task.session_id)
                    self.store.patch_task(task_id, metadata=runtime_patch(exit_code=1, finished_at=time.time()), last_http_status=forced_status, last_error_code=str(forced_status), last_error_message=message)
                    self.store.transition_task(task_id, TaskStatus.FAILED.value, message=message)
                return
            if "fail" in prompt or "error" in prompt:
                message = "codex cli exited with code 1"
                self.store.add_log_event(task_id, message, level="error", event_type="error", session_id=task.session_id)
                self.store.patch_task(task_id, metadata=runtime_patch(exit_code=1, finished_at=time.time()), last_error_code="exit_1", last_error_message=message)
                self.store.transition_task(task_id, TaskStatus.FAILED.value, message=message)
                return
            if is_continuous_goal_task(self.store.get_task(task_id)):
                self._mark_goal_continuation(task_id, "simulated goal turn completed; scheduling /goal resume", exit_code=0)
                return
            import json
            self.store.add_log_event(task_id, json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'模拟执行已完成。\n\n已接收你的提示词并走完任务生命周期。你可以继续发送下一步要求，或测试归档、移动和时间安排。此预览未调用真实 Codex。'}}, ensure_ascii=False))
            terminal_hub.append(task_id, '\r\n模拟执行已完成。此预览未调用真实 Codex。\r\n')
            self.store.patch_task(task_id, metadata=runtime_patch(exit_code=0, finished_at=time.time(), last_heartbeat=time.time()))
            self.store.transition_task(task_id, TaskStatus.SUCCEEDED.value, message="simulated task completed")
        except TaskNotFound:
            return
        finally:
            terminal_hub.finish(task_id)

    def _start_terminal(self, task: Task) -> Task:
        workspace = task.metadata.get("workspace") or {}
        command = str(task.metadata.get("command") or "codex --no-alt-screen")
        command += " -- " + shlex.quote(task.prompt)
        env = {**os.environ, **self._local_task_env(task), "CODEX_PROMPT": task.prompt}
        pid, master = spawn_pty(command, cwd=workspace.get("project_dir") or None, env=env)
        self._pty_pids[task.id] = pid
        self._new_stop(task.id)
        terminal_hub.begin(task.id, kind="pty", pid=pid)
        started = self._transition_running(task, "", f"pty-{pid}", "localhost")
        self.store.patch_task(task.id, metadata={"runtime": {"terminal_kind": "pty", "worker_pid": pid}})
        def collect():
            try:
                code = drain_pty(pid, master, lambda chunk: terminal_hub.append(task.id, chunk))
                with self._admission_lock:
                    if self.store.get_task(task.id).status not in {"canceled", "failed", "succeeded"}:
                        self.store.patch_task(task.id, metadata={"runtime": {"exit_code": code}})
                        self.store.transition_task(task.id, "succeeded" if code == 0 else "failed", message=f"terminal process exited: {code}")
            finally:
                terminal_hub.finish(task.id)
                self._pty_pids.pop(task.id, None)
        threading.Thread(target=collect, daemon=True).start()
        return started

    @staticmethod
    def execution_prompt(task: Task) -> str:
        goal = str(task.metadata.get("goal") or "").strip()
        if not goal or task.prompt.lstrip().startswith('/goal'):
            return task.prompt
        operation = '/goal edit' if task.metadata.get('continued_from_session_id') else '/goal'
        return f"{operation} {goal}\n\n本轮要求：\n{task.prompt}"

    @staticmethod
    def recovery_prompt(task: Task, *, windows: bool = False) -> str:
        if not resumable_session(task) and is_codex_argv(command_argv(str(task.metadata.get("command") or ""), windows=windows)):
            reason = str((task.metadata.get('runtime') or {}).get('retry_reason') or '')
            return TaskManager.execution_prompt(task) + (f"\n\n上一轮执行未能续接；请核对工作区现场后继续。原因：{reason}" if reason else '')
        goal = str(task.metadata.get('goal') or '').strip()
        if goal:
            return f"/goal edit {goal}\n\n/goal resume"
        return str(task.metadata.get('resume_command') or default_resume_command(task.prompt))

    def _start_local(self, task: Task) -> Task:
        session_id = f"local-{uuid4().hex[:12]}"
        env = os.environ.copy()
        env.update(self._local_task_env(task))
        env["CODEX_PROMPT"] = task.prompt
        workspace = task.metadata.get("workspace") if isinstance(task.metadata.get("workspace"), dict) else {}
        cwd = str(workspace.get("project_dir") or "") if workspace else None
        if cwd and os.path.isdir(cwd):
            env["CODEX_WORKDIR"] = cwd
        runtime = task.metadata.get("runtime") if isinstance(task.metadata.get("runtime"), dict) else {}
        restarting = int(runtime.get("restart_count") or 0) > 0
        command = str(task.metadata.get("command") or self.settings.default_command)
        stdin_text = self.execution_prompt(task)
        if restarting:
            command = recovery_command(command, resumable_session(task) or None)
            stdin_text = self.recovery_prompt(task)
        argv = command_argv(command) if restarting else (task.metadata.get("managed_argv") or command_argv(command))
        managed = bool(task.metadata.get("managed_argv")) or bool(task.metadata.get("managed", True)) and is_codex_argv(argv)
        self._save_execution_context(task, argv, cwd=cwd or "", env=env)
        process = subprocess.Popen(
            argv if managed else command,
            shell=not managed,
            text=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            cwd=cwd if cwd and os.path.isdir(cwd) else None,
            start_new_session=platform.system().lower() != "windows",
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if platform.system().lower() == "windows" else 0,
        )
        self._processes[task.id] = process
        self._new_stop(task.id)
        started = self._transition_running(task, session_id, f"local-{task.id[:8]}", "localhost")
        self.store.add_log_event(task.id, f"local cli started pid={process.pid}: {join_command(safe_argv(argv))}", event_type="started", session_id=session_id)
        threading.Thread(target=self._write_process_stdin, args=(process, stdin_text), daemon=True).start()
        self._thread(self._watch_local, task.id)
        return started

    def _start_windows_terminal(self, task: Task) -> Task:
        workspace = task.metadata.get("workspace") or {}
        argv = windows_process_argv(str(task.metadata.get("command") or "codex --no-alt-screen"))
        argv.extend(["--", task.prompt])
        env = {**os.environ, **self._local_task_env(task), "CODEX_PROMPT": task.prompt,
               "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", "TERM": "xterm-256color"}
        process = spawn_windows_terminal(argv, cwd=workspace.get("project_dir") or None, env=env)
        self._windows_terminals[task.id] = process
        self._new_stop(task.id)
        terminal_hub.begin(task.id, kind="conpty", pid=process.pid)
        started = self._transition_running(task, "", f"conpty-{process.pid}", "windows-local")
        self.store.patch_task(task.id, metadata={"runtime": {"terminal_kind": "conpty", "worker_pid": process.pid}})
        def collect():
            try:
                code = drain_windows_terminal(process, lambda chunk: terminal_hub.append(task.id, chunk))
            except Exception as exc:
                code = 1
                self.store.add_log_event(task.id, f"ConPTY read failed: {exc}", level="error")
            finally:
                terminal_hub.finish(task.id)
                self._windows_terminals.pop(task.id, None)
            with self._admission_lock:
                if self.store.get_task(task.id).status not in {"canceled", "failed", "succeeded"}:
                    self.store.patch_task(task.id, metadata={"runtime": {"exit_code": code}})
                    self.store.transition_task(task.id, "succeeded" if code == 0 else "failed", message=f"terminal process exited: {code}")
        threading.Thread(target=collect, daemon=True).start()
        return started

    def _start_local_win(self, task: Task) -> Task:
        if task.metadata.get("terminal_mode"):
            return self._start_windows_terminal(task)
        import codecs
        codecs.lookup(os.environ.get("CODEX_WINDOWS_OUTPUT_ENCODING", "utf-8"))
        session_id = f"win-{uuid4().hex[:12]}"
        env = os.environ.copy()
        env.update(self._local_task_env(task))
        env["CODEX_PROMPT"] = task.prompt
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        workspace = task.metadata.get("workspace") if isinstance(task.metadata.get("workspace"), dict) else {}
        cwd = str(workspace.get("project_dir") or "") if workspace else None
        runtime = task.metadata.get("runtime") if isinstance(task.metadata.get("runtime"), dict) else {}
        restarting = int(runtime.get("restart_count") or 0) > 0
        command = str(task.metadata.get("command") or self.settings.default_command)
        stdin_text = self.execution_prompt(task)
        if restarting:
            resumed_command = recovery_command(command, resumable_session(task) or None, windows=True)
            command = windows_command_line(resumed_command) if resumed_command != command else command
            stdin_text = self.recovery_prompt(task, windows=True)
        self._save_execution_context(task, command_argv(command, windows=True), cwd=cwd or "", env=env)
        process = subprocess.Popen(
            windows_process_argv(command, env=env),
            shell=False,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            cwd=cwd if cwd and os.path.isdir(cwd) else None,
            start_new_session=platform.system().lower() != "windows",
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if platform.system().lower() == "windows" else 0,
        )
        self._processes[task.id] = process
        self._new_stop(task.id)
        started = self._transition_running(task, session_id, f"win-{task.id[:8]}", os.environ.get("COMPUTERNAME", "windows-local"))
        self.store.patch_task(task.id, metadata={"runtime": {"backend": "local-win", "worker_pid": process.pid, "resume_mode": restarting}})
        self.store.add_log_event(task.id, f"local-win cli started pid={process.pid}: {join_command(safe_argv(command_argv(command, windows=True)), windows=True)}", event_type="started", session_id=session_id)
        threading.Thread(target=self._write_process_stdin, args=(process, stdin_text), daemon=True).start()
        self._thread(self._watch_local_win, task.id)
        return started

    @staticmethod
    def _write_process_stdin(process: subprocess.Popen[str], value: str) -> None:
        if not process.stdin:
            return
        try:
            process.stdin.write(value)
            if value and not value.endswith("\n"):
                process.stdin.write("\n")
            process.stdin.close()
        except (BrokenPipeError, OSError):
            pass

    def _watch_local_win(self, task_id: str) -> None:
        process = self._processes[task_id]
        output: queue.Queue[str | OSError | None] = queue.Queue()

        def read_output() -> None:
            try:
                if process.stdout:
                    encoding = os.environ.get("CODEX_WINDOWS_OUTPUT_ENCODING", "utf-8")
                    for line in iter_pipe_output(process.stdout, task_id, process.pid, encoding=encoding):
                        output.put(line.rstrip())
            except OSError as exc:
                output.put(exc)
            finally:
                output.put(None)

        threading.Thread(target=read_output, daemon=True).start()
        last_error = ""
        http_status = None
        recoverable_reason = None
        stale_goal = False
        completion_detected = False
        stream_ended = False
        exit_seen_at = None
        stop = self._stops[task_id]
        while not stream_ended:
            if stop.is_set():
                return
            try:
                text = output.get(timeout=max(0.05, min(1.0, self.settings.session_health_interval_seconds)))
            except queue.Empty:
                if process.poll() is not None:
                    # The process may have exited just before its last output
                    # reaches the queue. Allow time to drain the pipe.
                    exit_seen_at = exit_seen_at or time.monotonic()
                    stream_ended = time.monotonic() - exit_seen_at > 2
                continue
            if text is None:
                stream_ended = True
                continue
            if isinstance(text, OSError):
                self.store.add_log_event(task_id, f"CLI output pipe: {text}", level="warning", event_type="warning")
                continue
            task = self.store.get_task(task_id)
            self._add_cli_output(task, text)
            anomaly = self._cli_anomaly(task, text)
            stale_goal = stale_goal or detect_stale_goal(text)
            completion_detected = completion_detected or detect_completion_signal(text)
            goal_resume_required = detect_goal_resume_required(text) and not completion_detected
            detected_session = self._cli_session_id(task, text)
            patch = runtime_patch(last_heartbeat=time.time(), last_progress_at=time.time(), last_cli_output=text, last_cli_output_at=time.time())
            kwargs = {"metadata": patch}
            if detected_session:
                kwargs["session_id"] = detected_session
            self.store.patch_task(task_id, **kwargs)
            if goal_resume_required and legacy_auto_restart(task):
                stop.set()
                self._mark_goal_resume_required(task_id, text)
                self._terminate_native_process(process)
                return
            if stale_goal and not completion_detected and is_continuous_goal_task(task):
                stop.set()
                self._mark_stale_goal(task_id, text or "stale goal; create fresh task")
                self._terminate_native_process(process)
                return
            if anomaly:
                http_status = anomaly.http_status or http_status
                recoverable_reason = anomaly.code
                last_error = text
                self.store.add_log_event(task_id, text, level="error", event_type="error", http_status=anomaly.http_status, error_code=anomaly.code, retry_after_seconds=anomaly.retry_after_seconds, session_id=task.session_id)
                if legacy_auto_restart(task):
                    stop.set()
                    self._mark_waiting_recovery(task_id, anomaly.reason, http_status=anomaly.http_status, retry_after_seconds=anomaly.retry_after_seconds, error_code=anomaly.code)
                    self._terminate_native_process(process)
                    return

        exit_code = process.wait()
        with self._admission_lock:
            task = self.store.get_task(task_id)
            if task.status in {TaskStatus.WAITING_RECOVERY.value, TaskStatus.CANCELED.value}:
                return
            if legacy_auto_restart(task) and is_continuous_goal_task(task) and stale_goal and not completion_detected:
                self.store.patch_task(task_id, metadata=runtime_patch(exit_code=exit_code))
                self._mark_stale_goal(task_id, last_error or "stale goal; creating fresh task")
                return
            if exit_code != 0 and legacy_auto_restart(task):
                reason = recoverable_reason or f"native_exit_{exit_code}"
                self.store.patch_task(task_id, metadata=runtime_patch(exit_code=exit_code))
                self._mark_waiting_recovery(task_id, last_error or f"local-win cli exited with code {exit_code}", http_status=http_status, error_code=reason)
                return
            if exit_code == 0 and is_continuous_goal_task(task) and not completion_detected:
                self._mark_goal_continuation(task_id, "local-win goal turn completed; scheduling resume", exit_code=0)
                return
            final = self._execution_final(task, exit_code)
            runtime_error = (task.metadata.get('runtime') or {}).get('execution_error') or {}
            self.store.patch_task(task_id, metadata=runtime_patch(exit_code=exit_code, finished_at=time.time(), completion_detected=(final == TaskStatus.SUCCEEDED.value)), last_http_status=http_status, last_error_code=recoverable_reason, last_error_message=last_error or runtime_error.get('message'))
            self.store.transition_task(task_id, final, message=f"local-win cli exited with code {exit_code}")

    def _save_execution_context(self, task: Task, argv: list[str], *, cwd: str = "", env: dict | None = None) -> dict:
        prior = task.metadata.get("execution_context") or {}
        context = execution_context_snapshot(argv, cwd=cwd, env=env, host_id=str(prior.get("host_id") or self.settings.mode),
                                             os_user=str(prior.get("os_user") or ""), cli_version=str(prior.get("cli_version") or "unknown"))
        self.store.patch_task(task.id, metadata={"execution_context": context})
        return context

    def _add_cli_output(self, task: Task, text: str) -> None:
        normalized = normalize_event(text, run_id=str(task.metadata.get("orchestration_run_id") or task.id), session_id=task.session_id or "")
        self.store.add_log_event(task.id, text, session_id=task.session_id,
                                 metadata={"execution_event": normalized} if normalized else {})
        if normalized and normalized.get("type") == "execution_error" and normalized.get("terminal"):
            self.store.patch_task(task.id, metadata=runtime_patch(execution_error=normalized, unresolved_execution_error=True))
        if normalized and normalized.get("type") == "session_started" and normalized.get("session_id"):
            self.store.patch_task(task.id, session_id=normalized["session_id"], metadata=runtime_patch(cli_session_id=normalized["session_id"]))

    @staticmethod
    def _execution_final(task: Task, exit_code: int) -> str:
        unresolved = (task.metadata.get("runtime") or {}).get("unresolved_execution_error")
        return TaskStatus.SUCCEEDED.value if exit_code == 0 and not unresolved else TaskStatus.FAILED.value

    @staticmethod
    def _cli_anomaly(task: Task, text: str) -> SessionAnomaly | None:
        if not orchestrator_owned(task):
            return detect_text_anomaly(text)
        event = normalize_event(text)
        if event and event.get("type") == "execution_error" and event.get("terminal"):
            return SessionAnomaly(str(event.get("error_code") or "execution_error"), str(event.get("message") or "execution failed"),
                                  event.get("http_status"), event.get("retry_after_seconds"))
        return None

    @classmethod
    def _cli_http_status(cls, task: Task, text: str) -> int | None:
        if not orchestrator_owned(task):
            return detect_http_status(text)
        error = cls._cli_anomaly(task, text)
        return error.http_status if error else None

    @classmethod
    def _cli_recoverable(cls, task: Task, text: str):
        if not orchestrator_owned(task):
            return detect_recoverable_error(text)
        error = cls._cli_anomaly(task, text)
        return (error.http_status, error.code) if error else None

    @staticmethod
    def _cli_session_id(task: Task, text: str) -> str | None:
        if not orchestrator_owned(task):
            return detect_session_id(text)
        event = normalize_event(text)
        return event.get("session_id") if event and event.get("type") == "session_started" else None

    def _local_task_env(self, task: Task) -> dict[str, str]:
        env = dict(self.settings.extra_env)
        network = task.metadata.get("network") or {}
        custom_env = network.get("env") if isinstance(network, dict) else {}
        if isinstance(custom_env, dict):
            env.update({str(k): str(v) for k, v in custom_env.items()})
        if isinstance(network, dict) and network.get("proxy"):
            env["HTTP_PROXY"] = str(network["proxy"])
            env["HTTPS_PROXY"] = str(network["proxy"])
        git_account = task.metadata.get("git_account") if isinstance(task.metadata.get("git_account"), dict) else {}
        if git_account:
            env["CODEX_GIT_ACCOUNT_ID"] = str(git_account.get("id") or "")
            env["CODEX_GIT_PROVIDER"] = str(git_account.get("provider") or "")
            env["CODEX_GIT_REPO_SCOPE"] = str(git_account.get("repo_scope") or "")
            secret_ref = str(git_account.get("secret_ref") or "").strip()
            env_name = secret_ref[4:] if secret_ref.startswith("env:") else secret_ref if ":" not in secret_ref and "/" not in secret_ref else ""
            token_value = os.environ.get(env_name, "") if env_name else ""
            provider = str(git_account.get("provider") or "github").lower()
            if token_value and provider == "github":
                env["GITHUB_TOKEN"] = token_value
                env["GH_TOKEN"] = token_value
            elif token_value and provider == "gitlab":
                env["GITLAB_TOKEN"] = token_value
            elif token_value:
                env["GIT_TOKEN"] = token_value
        return env

    def mac_worker_status(self) -> dict:
        try:
            status = self._mac_worker.health()
            status["socket"] = str(self.settings.mac_worker_socket)
            capabilities = {str(item) for item in status.get("capabilities") or []}
            try:
                api_version = int(status.get("api_version") or 0)
            except (TypeError, ValueError):
                api_version = 0
            status["supports_dynamic_roots"] = "dynamic_roots" in capabilities or api_version >= 2
            return status
        except MacWorkerError as exc:
            return {"ok": False, "socket": str(self.settings.mac_worker_socket), "error": str(exc)}

    def _start_local_mac(self, task: Task) -> Task:
        if task.metadata.get("terminal_mode") and "terminal_view" not in self.mac_worker_status().get("capabilities", []):
            raise ValueError("原生 Mac Worker 尚未支持终端查看；请更新并重启 worker 后再启动 PTY 任务")
        workspace = task.metadata.get("workspace") if isinstance(task.metadata.get("workspace"), dict) else {}
        project_dir = str(workspace.get("project_dir") or "")
        runtime = task.metadata.get("runtime") if isinstance(task.metadata.get("runtime"), dict) else {}
        restarting = int(runtime.get("restart_count") or 0) > 0
        command = str(task.metadata.get("command") or self.settings.default_command)
        payload = {
            "id": task.id,
            "title": task.title,
            "prompt": task.prompt,
            "command": recovery_command(command, resumable_session(task) or None) if restarting else command,
            "managed": bool(task.metadata.get("managed", True)),
            "argv": task.metadata.get("managed_argv") if not restarting else None,
            "model_capabilities": task.metadata.get("model_capabilities") or {},
            "reasoning_effort": task.metadata.get("reasoning_effort"),
            "fast_mode": bool(task.metadata.get("fast_mode")),
            "terminal_mode": bool(task.metadata.get("terminal_mode")),
            "stdin": self.recovery_prompt(task) if restarting else self.execution_prompt(task),
            "workspace": project_dir,
            "env": self._local_task_env(task),
        }
        try:
            worker_task = self._mac_worker.start(payload)
        except MacWorkerError as exc:
            message = str(exc)
            self.store.add_log_event(task.id, message, level="error", event_type="error")
            self.store.patch_task(task.id, metadata=runtime_patch(finished_at=time.time()), last_error_code="mac_worker_start_failed", last_error_message=message)
            return self.store.transition_task(task.id, TaskStatus.FAILED.value, message=message)
        session_id = str(worker_task.get("session_id") or f"mac-{uuid4().hex[:12]}")
        worker_user = str(self.mac_worker_status().get("worker_user") or "mac-worker")
        self._new_stop(task.id)
        started = self._transition_running(task, session_id, f"mac-{task.id[:8]}", worker_user)
        self.store.patch_task(task.id, metadata={"runtime": {"backend": "local-mac", "worker_pid": worker_task.get("pid")}})
        self.store.add_log_event(task.id, f"local-mac worker accepted task via {self.settings.mac_worker_socket}", event_type="started", session_id=session_id)
        self._thread(self._watch_local_mac, task.id)
        return started

    def _watch_local_mac(self, task_id: str) -> None:
        if self.store.get_task(task_id).metadata.get("terminal_mode"):
            while not self._stops[task_id].wait(1):
                try:
                    snapshot = self._mac_worker.inspect(task_id)
                    status = snapshot.get("state")
                    if status in {"succeeded", "failed", "canceled"}:
                        current = self.store.get_task(task_id)
                        if current.status == "running":
                            self.store.transition_task(task_id, status, message=f"PTY process exited: {snapshot.get('exit_code')}")
                        return
                except MacWorkerError as exc:
                    self.store.add_log_event(task_id, str(exc), event_type="error", level="error")
                    return
            return
        cursor = 0
        last_error = ""
        http_status = None
        recoverable_reason = None
        stale_goal = False
        goal_resume_required = False
        completion_detected = False
        worker_state = "running"
        exit_code = None
        while not self._stops.get(task_id, threading.Event()).is_set():
            try:
                snapshot = self._mac_worker.inspect(task_id, after=cursor)
            except MacWorkerError as exc:
                task = self.store.get_task(task_id)
                if task.status in {TaskStatus.CANCELED.value, TaskStatus.SUCCEEDED.value, TaskStatus.FAILED.value}:
                    return
                self._mark_waiting_recovery(task_id, str(exc), error_code="mac_worker_unavailable")
                return
            if snapshot.get("execution_context"):
                self.store.patch_task(task_id, metadata={"execution_context": snapshot["execution_context"]})
            for item in snapshot.get("logs") or []:
                text = str(item.get("message") or "")
                cursor = max(cursor, int(item.get("seq") or 0))
                task = self.store.get_task(task_id)
                self._add_cli_output(task, text)
                status = self._cli_http_status(task, text)
                recoverable = self._cli_recoverable(task, text)
                stale_goal = stale_goal or detect_stale_goal(text)
                completion_detected = completion_detected or detect_completion_signal(text)
                goal_resume_required = goal_resume_required or (detect_goal_resume_required(text) and not completion_detected)
                detected_session = self._cli_session_id(task, text)
                patch = runtime_patch(last_heartbeat=time.time(), last_progress_at=time.time(), last_cli_output=text, last_cli_output_at=time.time(), worker_pid=snapshot.get("pid"))
                kwargs = {"metadata": patch}
                if detected_session:
                    kwargs["session_id"] = detected_session
                self.store.patch_task(task_id, **kwargs)
                if status:
                    http_status = status
                    last_error = text
                    self.store.add_log_event(task_id, text, level="error", event_type="error", http_status=status, retry_after_seconds=detect_retry_after(text), session_id=task.session_id)
                if recoverable:
                    http_status = recoverable[0] or http_status
                    recoverable_reason = recoverable[1]
                    last_error = text
            task = self.store.get_task(task_id)
            if goal_resume_required and legacy_auto_restart(task):
                self._stops[task_id].set()
                self._mark_goal_resume_required(task_id, last_error or "goal paused or blocked")
                try:
                    self._mac_worker.stop(task_id)
                except MacWorkerError:
                    pass
                return
            if stale_goal and not completion_detected and legacy_auto_restart(task) and is_continuous_goal_task(task):
                self._stops[task_id].set()
                self._mark_stale_goal(task_id, last_error or "stale goal; creating fresh task")
                try:
                    self._mac_worker.stop(task_id)
                except MacWorkerError:
                    pass
                return
            if recoverable_reason and legacy_auto_restart(task):
                self._stops[task_id].set()
                self._mark_waiting_recovery(task_id, last_error or f"local-mac recoverable error: {recoverable_reason}", http_status=http_status, retry_after_seconds=detect_retry_after(last_error), error_code=str(http_status or recoverable_reason))
                try:
                    self._mac_worker.stop(task_id)
                except MacWorkerError:
                    pass
                return
            worker_state = str(snapshot.get("state") or "running")
            exit_code = snapshot.get("exit_code")
            if worker_state != "running":
                break
            time.sleep(max(0.05, self.settings.mac_worker_poll_interval))

        with self._admission_lock:
            task = self.store.get_task(task_id)
            if task.status in {TaskStatus.WAITING_RECOVERY.value, TaskStatus.CANCELED.value, TaskStatus.SUCCEEDED.value, TaskStatus.FAILED.value}:
                return
            numeric_exit = int(exit_code) if isinstance(exit_code, int) else 1
            if legacy_auto_restart(task) and is_continuous_goal_task(task) and stale_goal and not completion_detected:
                self.store.patch_task(task_id, metadata=runtime_patch(exit_code=numeric_exit))
                self._mark_stale_goal(task_id, last_error or "stale goal; creating fresh task")
                return
            if legacy_auto_restart(task) and (http_status in RECOVERABLE_HTTP_STATUSES or recoverable_reason):
                self.store.patch_task(task_id, metadata=runtime_patch(exit_code=numeric_exit))
                self._mark_waiting_recovery(task_id, last_error or f"local-mac recoverable error: {recoverable_reason}", http_status=http_status, retry_after_seconds=detect_retry_after(last_error), error_code=str(http_status or recoverable_reason))
                return
            if numeric_exit == 0 and is_continuous_goal_task(task) and not completion_detected:
                self._mark_goal_continuation(task_id, "local-mac goal turn completed; scheduling /goal resume", exit_code=0)
                return
            final = self._execution_final(task, numeric_exit)
            self.store.patch_task(task_id, metadata=runtime_patch(exit_code=numeric_exit, finished_at=time.time(), completion_detected=(final == TaskStatus.SUCCEEDED.value)), last_http_status=http_status, last_error_code=recoverable_reason or (str(http_status) if http_status else None), last_error_message=last_error or None)
            self.store.transition_task(task_id, final, message=f"local-mac worker exited with code {numeric_exit}")

    def _watch_local(self, task_id: str) -> None:
        process = self._processes[task_id]
        task = self.store.get_task(task_id)
        last_error = ""
        http_status = None
        recoverable_reason = None
        stale_goal = False
        completion_detected = False
        if process.stdout:
            for line in iter_pipe_output(process.stdout, task_id, process.pid, encoding=os.environ.get("CODEX_WINDOWS_OUTPUT_ENCODING", "utf-8") if self.settings.mode == "local-win" else "utf-8"):
                text = line.rstrip()
                task = self.store.get_task(task_id)
                if task.status in {"canceled", "failed", "succeeded"}:
                    return
                self._add_cli_output(task, text)
                status = self._cli_http_status(task, text)
                recoverable = self._cli_recoverable(task, text)
                stale_goal = stale_goal or detect_stale_goal(text)
                completion_detected = completion_detected or detect_completion_signal(text)
                goal_resume_required = detect_goal_resume_required(text) and not completion_detected
                session_id = self._cli_session_id(task, text)
                patch = runtime_patch(last_heartbeat=time.time(), last_progress_at=time.time())
                if status:
                    http_status = status
                    last_error = text
                    self.store.add_log_event(task_id, text, level="error", event_type="error", http_status=status, retry_after_seconds=detect_retry_after(text), session_id=task.session_id)
                if recoverable:
                    http_status = recoverable[0] or http_status
                    recoverable_reason = recoverable[1]
                    last_error = text
                kwargs = {"metadata": patch}
                patch["runtime"]["last_cli_output"] = text
                patch["runtime"]["last_cli_output_at"] = time.time()
                if session_id:
                    kwargs["session_id"] = session_id
                self.store.patch_task(task_id, **kwargs)
                if goal_resume_required and legacy_auto_restart(task):
                    self._mark_goal_resume_required(task_id, text)
                    self._terminate_native_process(process)
                    return
                if stale_goal and not completion_detected and legacy_auto_restart(task) and is_continuous_goal_task(task):
                    self._mark_stale_goal(task_id, last_error or text)
                    self._terminate_native_process(process)
                    return
                if recoverable and legacy_auto_restart(task):
                    self._mark_waiting_recovery(task_id, last_error or f"local cli recoverable error: {recoverable_reason}", http_status=http_status, retry_after_seconds=detect_retry_after(last_error), error_code=str(http_status or recoverable_reason))
                    self._terminate_native_process(process)
                    return
        exit_code = process.wait()
        with self._admission_lock:
            task = self.store.get_task(task_id)
            if task.status in {TaskStatus.WAITING_RECOVERY.value, TaskStatus.CANCELED.value}:
                return
            if legacy_auto_restart(task) and is_continuous_goal_task(task) and stale_goal and not completion_detected:
                self.store.patch_task(task_id, metadata=runtime_patch(exit_code=exit_code))
                self._mark_stale_goal(task_id, last_error or "stale goal; creating fresh task")
                return
            if legacy_auto_restart(task) and (http_status in RECOVERABLE_HTTP_STATUSES or recoverable_reason):
                self.store.patch_task(task_id, metadata=runtime_patch(exit_code=exit_code))
                self._mark_waiting_recovery(task_id, last_error or f"local cli recoverable error: {recoverable_reason}", http_status=http_status, retry_after_seconds=detect_retry_after(last_error), error_code=str(http_status or recoverable_reason))
                return
            if exit_code == 0 and is_continuous_goal_task(task) and not completion_detected:
                self._mark_goal_continuation(task_id, "local goal turn completed; scheduling /goal resume", exit_code=exit_code)
                return
            final = self._execution_final(task, exit_code) if http_status not in RECOVERABLE_HTTP_STATUSES else TaskStatus.FAILED.value
            self.store.patch_task(task_id, metadata=runtime_patch(exit_code=exit_code, finished_at=time.time(), completion_detected=(final == TaskStatus.SUCCEEDED.value)), last_http_status=http_status, last_error_code=recoverable_reason or (str(http_status) if http_status else None), last_error_message=last_error or None)
            self.store.transition_task(task_id, final, message=f"local cli exited with code {exit_code}")



    def _start_docker(self, task: Task) -> Task:
        """Start a Docker container for the task (local mode with container isolation)."""
        session_id = f"docker-{task.id[:12]}"
        self._new_stop(task.id)
        resume_mode = False
        runtime = task.metadata.get("runtime") if isinstance(task.metadata.get("runtime"), dict) else {}
        if int(runtime.get("restart_count") or 0) > 0:
            resume_mode = True
        try:
            container_name = self._docker_exec.start(task, resume_mode=resume_mode)
        except Exception as exc:
            message = str(exc)
            self.store.add_log_event(task.id, message, level="error", event_type="error", session_id=session_id)
            recoverable = detect_recoverable_error(message)
            if legacy_auto_restart(task) and recoverable:
                return self._mark_waiting_recovery(task.id, f"docker start error: {message}", error_code=str(recoverable[0] or recoverable[1]))
            self.store.patch_task(task.id, metadata=runtime_patch(finished_at=time.time()), last_error_code="docker_start_failed", last_error_message=message)
            return self.store.transition_task(task.id, TaskStatus.FAILED.value, message=message)
        self.store.patch_task(task.id, session_id=session_id, metadata={"container_name": container_name})
        self._throughput_sched.started_total += 1
        started = self._transition_running(task, session_id, container_name, "localhost")
        self.store.add_log_event(task.id, f"docker container started: {container_name}", event_type="started", session_id=session_id)
        self._thread(self._watch_docker, task.id)
        return started

    def _watch_docker(self, task_id: str) -> None:
        """Watch a Docker container: poll status, collect logs, detect errors, track tokens."""
        stop = self._stops.get(task_id)
        if stop is None:
            return
        previous_log_lines: list[str] = []
        while not stop.wait(self.settings.poll_interval_seconds):
            try:
                task = self.store.get_task(task_id)
            except TaskNotFound:
                return
            container_name = task.metadata.get("container_name") or ""
            if not container_name:
                return
            # inspect container status
            try:
                info = self._docker_exec.inspect(container_name)
            except Exception as exc:
                self.store.add_log_event(task_id, f"docker inspect failed: {exc}", level="warning", event_type="error")
                info = {"status": "error"}
            # check if container exited
            status = str(info.get("status") or "unknown")
            exit_code = info.get("exit_code")
            if status in {"exited", "dead"} or info.get("missing"):
                self._handle_docker_exit(task_id, exit_code, container_name)
                return
            # collect logs
            try:
                logs = self._docker_exec.logs(container_name, tail=100)
            except Exception:
                logs = ""
            log_lines = logs.splitlines()
            new_lines = incremental_log_lines(previous_log_lines, log_lines)
            previous_log_lines = log_lines
            if new_lines:
                http_status = None
                anomaly_found: SessionAnomaly | None = None
                goal_resume_line = ""
                for line in new_lines:
                    text = line.rstrip()
                    self._add_cli_output(task, text)
                    detected = detect_http_status(text)
                    if detected:
                        http_status = detected
                    anomaly = self._cli_anomaly(task, text)
                    if detect_goal_resume_required(text) and not detect_completion_signal(text):
                        goal_resume_line = text
                    if anomaly:
                        anomaly_found = anomaly
                        self.store.add_log_event(task_id, text, level="error", event_type="error", http_status=anomaly.http_status, error_code=anomaly.code, retry_after_seconds=anomaly.retry_after_seconds, session_id=task.session_id)
                self.store.patch_task(task_id, metadata=runtime_patch(last_progress_at=time.time(), last_cli_output=new_lines[-1], last_cli_output_at=time.time()))
                if goal_resume_line and legacy_auto_restart(task):
                    stop.set()
                    self._mark_goal_resume_required(task_id, goal_resume_line)
                    self._docker_exec.stop(task_id)
                    return
                if anomaly_found:
                    self._throughput_sched.on_congestion(anomaly_found.code)
                    self.store.patch_task(task_id, metadata=runtime_patch(exit_code=1))
                    stop.set()
                    self._mark_waiting_recovery(task_id, anomaly_found.reason, http_status=anomaly_found.http_status, retry_after_seconds=anomaly_found.retry_after_seconds, error_code=anomaly_found.code)
                    self._docker_exec.stop(task_id)
                    return
            # track tokens for throughput
            tokens = self._docker_exec.token_count(task_id) if hasattr(self._docker_exec, "token_count") else 0
            runtime_patch_dict = runtime_patch(last_heartbeat=time.time(), container_status=status, tokens=tokens)
            runtime = task.metadata.get("runtime") if isinstance(task.metadata.get("runtime"), dict) else {}
            previous_tokens = int(runtime.get("tokens") or 0)
            if tokens != previous_tokens or status != str(runtime.get("container_status") or ""):
                runtime_patch_dict["runtime"]["last_progress_at"] = time.time()
            self.store.patch_task(task_id, metadata=runtime_patch_dict)
            # Aggregate sampling belongs to the control-plane scheduler.
            # on success (non-recoverable steady state), signal throughput
            if tokens > previous_tokens:
                self._throughput_sched.on_success()

    def _handle_docker_exit(self, task_id: str, exit_code, container_name: str) -> None:
        """Handle a Docker container that has exited."""
        try:
            task = self.store.get_task(task_id)
        except TaskNotFound:
            return
        exit_code = int(exit_code) if exit_code is not None and str(exit_code).lstrip("-").isdigit() else 1
        # collect final logs
        try:
            final_logs = self._docker_exec.logs(container_name, tail=50)
        except Exception:
            final_logs = ""
        http_status = detect_http_status(final_logs)
        recoverable = detect_recoverable_error(final_logs)
        stale_goal = detect_stale_goal(final_logs)
        completion_detected = detect_completion_signal(final_logs)
        goal_resume_required = detect_goal_resume_required(final_logs) and not completion_detected
        if legacy_auto_restart(task):
            if goal_resume_required:
                self.store.patch_task(task_id, metadata=runtime_patch(exit_code=exit_code))
                self._mark_goal_resume_required(task_id, "docker goal paused or blocked")
                return
            if is_continuous_goal_task(task) and stale_goal and not completion_detected:
                self.store.patch_task(task_id, metadata=runtime_patch(exit_code=exit_code))
                self._mark_stale_goal(task_id, "docker stale goal; creating fresh task")
                return
            if http_status in RECOVERABLE_HTTP_STATUSES or recoverable:
                self._throughput_sched.on_congestion(str(http_status or (recoverable[1] if recoverable else "exit")))
                self.store.patch_task(task_id, metadata=runtime_patch(exit_code=exit_code))
                self._mark_waiting_recovery(task_id, f"docker recoverable: {recoverable[1] if recoverable else http_status}", http_status=http_status, error_code=str(http_status or (recoverable[1] if recoverable else "docker_exit")))
                return
        if exit_code == 0 and is_continuous_goal_task(task) and not completion_detected:
            self._mark_goal_continuation(task_id, "docker goal turn completed; scheduling resume", exit_code=exit_code)
            return
        final = self._execution_final(task, exit_code) if http_status not in RECOVERABLE_HTTP_STATUSES else TaskStatus.FAILED.value
        self.store.patch_task(task_id, metadata=runtime_patch(exit_code=exit_code, finished_at=time.time(), completion_detected=(final == TaskStatus.SUCCEEDED.value)), last_http_status=http_status, last_error_code=str(http_status) if http_status else None)
        self.store.transition_task(task_id, final, message=f"docker exited code {exit_code}")

    def _provision_node_if_requested(self, task: Task, trigger: str = "start") -> None:
        node = task.metadata.get("node") or {}
        if not isinstance(node, dict):
            node = {}
        node_runtime = task.metadata.get("node_runtime") or {}
        if not isinstance(node_runtime, dict):
            node_runtime = {}
        triggers = set(node_runtime.get("triggers") or [])
        if trigger in triggers:
            return
        mode = str(node.get("provision_mode") or self.settings.node_provision_mode or "disabled")
        command = str(node.get("provision_command") or self.settings.node_provision_command or "")
        if mode in {"", "disabled", "none"}:
            if trigger == "unschedulable":
                self.store.add_log_event(task.id, "pod is unschedulable but node provisioning is disabled", level="warning", event_type="node")
                triggers.add(trigger)
                self.store.patch_task(task.id, metadata={"node_runtime": {"mode": mode, "status": "disabled", "triggers": sorted(triggers)}})
            return
        triggers.add(trigger)
        if mode == "autoscaler" and not command:
            self.store.add_log_event(task.id, f"node provisioning delegated to cluster autoscaler ({trigger})", event_type="node")
            self.store.patch_task(task.id, metadata={"node_runtime": {"mode": mode, "status": "delegated", "triggers": sorted(triggers), "last_trigger": trigger}})
            return
        if not command:
            self.store.add_log_event(task.id, f"node provision mode {mode} has no command; continuing with scheduler", level="warning", event_type="node")
            self.store.patch_task(task.id, metadata={"node_runtime": {"mode": mode, "status": "no_command", "triggers": sorted(triggers), "last_trigger": trigger}})
            return
        values = {
            "task_id": task.id,
            "namespace": self.settings.namespace,
            "pod_name": task.pod_name or f"codex-{task.id[:8]}",
            "title": task.title,
            "cpu_limit": str(task.metadata.get("cpu_limit") or "1000m"),
            "memory_limit": str(task.metadata.get("memory_limit") or "1Gi"),
        }
        rendered = command.format(**values)
        self.store.add_log_event(task.id, f"node provision command started ({trigger}): {rendered}", event_type="node")
        completed = subprocess.run(rendered, shell=True, text=True, capture_output=True, check=False)
        output = (completed.stdout or completed.stderr or "").strip()
        self.store.patch_task(task.id, metadata={"node_runtime": {"mode": mode, "status": "ok" if completed.returncode == 0 else "failed", "exit_code": completed.returncode, "output": output[-2000:], "triggers": sorted(triggers), "last_trigger": trigger}})
        if completed.returncode != 0:
            raise RuntimeError(output or f"node provision command failed with code {completed.returncode}")
        self.store.add_log_event(task.id, output or "node provision command completed", event_type="node")

    def _start_kubectl(self, task: Task) -> Task:
        session_id = f"k8s-{task.id[:12]}"
        self.store.patch_task(task.id, session_id=session_id)
        task = self.store.get_task(task.id)
        try:
            self._provision_node_if_requested(task)
            task = self.store.get_task(task.id)
            runtime = task.metadata.get("runtime") if isinstance(task.metadata.get("runtime"), dict) else {}
            if runtime.get("recovery_restarting") and task.pod_name:
                try:
                    self._kubectl.delete_task(task.pod_name)
                except Exception as exc:
                    self.store.add_log_event(task.id, str(exc), level="warning", event_type="k8s", session_id=session_id)
            pod_name, message = self._kubectl.apply_task(task)
        except Exception as exc:
            message = str(exc)
            self.store.add_log_event(task.id, message, level="error", event_type="error", session_id=session_id)
            recoverable = detect_recoverable_error(message)
            if legacy_auto_restart(task) and recoverable:
                current = self.store.get_task(task.id)
                if current.status in {TaskStatus.PENDING.value, TaskStatus.QUEUED.value}:
                    self.store.transition_task(task.id, TaskStatus.RUNNING.value, message="kubernetes start attempted")
                return self._mark_waiting_recovery(
                    task.id,
                    f"kubernetes start recoverable error: {message}",
                    http_status=recoverable[0],
                    retry_after_seconds=detect_retry_after(message),
                    error_code=str(recoverable[0] or recoverable[1] or "k8s_start_recoverable"),
                )
            self.store.patch_task(task.id, metadata=runtime_patch(finished_at=time.time()), last_error_code="k8s_start_failed", last_error_message=message)
            return self.store.transition_task(task.id, TaskStatus.FAILED.value, message=message)
        self._new_stop(task.id)
        self.store.update_k8s_binding(task.id, namespace=self.settings.namespace, pod_name=pod_name)
        submitted_at = time.time()
        self.store.patch_task(task.id, metadata=runtime_patch(started_at=submitted_at, last_heartbeat=submitted_at, last_progress_at=submitted_at))
        started = self.store.transition_task(task.id, TaskStatus.RUNNING.value, message="kubernetes pod submitted")
        self.store.add_log_event(task.id, message, event_type="k8s", session_id=session_id)
        self._thread(self._watch_kubectl, task.id)
        return started

    def _watch_kubectl(self, task_id: str) -> None:
        stop = self._stops.get(task_id) or self._new_stop(task_id)
        while not stop.wait(self.settings.poll_interval_seconds):
            task = self.store.get_task(task_id)
            try:
                pod = self._kubectl.inspect_task(task.pod_name or "")
            except Exception as exc:
                message = f"kubectl inspect failed: {exc}"
                if legacy_auto_restart(task):
                    self._mark_waiting_recovery(task_id, message, error_code="kubectl_inspect_failed")
                else:
                    self.store.add_log_event(task_id, message, level="error", event_type="error")
                    self.store.patch_task(task_id, metadata=runtime_patch(finished_at=time.time()), last_error_code="kubectl_inspect_failed", last_error_message=message)
                    self.store.transition_task(task_id, TaskStatus.FAILED.value, message=message)
                return
            if pod.get("missing"):
                message = str(pod.get("error") or "pod missing")
                if legacy_auto_restart(task):
                    self._mark_waiting_recovery(task_id, message, error_code="pod_missing")
                else:
                    self.store.add_log_event(task_id, message, level="error", event_type="error")
                    self.store.patch_task(task_id, metadata=runtime_patch(finished_at=time.time()), last_error_code="pod_missing", last_error_message=message)
                    self.store.transition_task(task_id, TaskStatus.FAILED.value, message=message)
                return
            status = pod.get("status", {}) if isinstance(pod, dict) else {}
            phase = str(status.get("phase") or "Unknown")
            unschedulable_message = pod_unschedulable(pod)
            if phase == "Pending" and unschedulable_message:
                task_after = self.store.get_task(task_id)
                node_runtime = task_after.metadata.get("node_runtime") or {}
                triggers = set(node_runtime.get("triggers") or []) if isinstance(node_runtime, dict) else set()
                if "unschedulable" not in triggers:
                    self.store.add_log_event(task_id, unschedulable_message, level="warning", event_type="node")
                try:
                    self._provision_node_if_requested(task_after, trigger="unschedulable")
                except Exception as exc:
                    message = str(exc)
                    self.store.add_log_event(task_id, message, level="error", event_type="error")
                    self.store.patch_task(task_id, metadata=runtime_patch(finished_at=time.time()), last_error_code="node_provision_failed", last_error_message=message)
                    self.store.transition_task(task_id, TaskStatus.FAILED.value, message=message)
                    return
            node_name = str(pod.get("spec", {}).get("nodeName") or status.get("hostIP") or "")
            try:
                logs = self._kubectl.logs(task.pod_name or "")
            except Exception as exc:
                message = f"kubectl logs failed: {exc}"
                if legacy_auto_restart(task):
                    self._mark_waiting_recovery(task_id, message, error_code="kubectl_logs_failed")
                else:
                    self.store.add_log_event(task_id, message, level="error", event_type="error")
                    self.store.patch_task(task_id, metadata=runtime_patch(finished_at=time.time()), last_error_code="kubectl_logs_failed", last_error_message=message)
                    self.store.transition_task(task_id, TaskStatus.FAILED.value, message=message)
                return
            http_status = detect_http_status(logs)
            recoverable = detect_recoverable_error(logs)
            session_id = detect_session_id(logs)
            completion_detected = detect_completion_signal(logs)
            goal_resume_required = detect_goal_resume_required(logs) and not completion_detected
            runtime_values = {"last_heartbeat": time.time(), "pod_phase": phase}
            latest_cli_output = next((line.strip() for line in reversed(logs.splitlines()) if line.strip()), "")
            runtime = task.metadata.get("runtime") if isinstance(task.metadata.get("runtime"), dict) else {}
            if latest_cli_output and latest_cli_output != runtime.get("last_cli_output"):
                self.store.add_log_event(task_id, latest_cli_output, event_type="log", session_id=task.session_id)
                runtime_values["last_cli_output"] = latest_cli_output
                runtime_values["last_cli_output_at"] = time.time()
                runtime_values["last_progress_at"] = time.time()
            elif phase != str(runtime.get("pod_phase") or ""):
                runtime_values["last_progress_at"] = time.time()
            if self.settings.traffic_monitor_enabled and phase == "Running":
                try:
                    traffic = self._kubectl.read_pod_traffic(task.pod_name or "")
                except Exception as exc:
                    traffic = None
                    self.store.add_log_event(task_id, f"traffic probe failed: {exc}", level="warning", event_type="k8s")
                if traffic:
                    runtime_values["traffic_rx_bytes"], runtime_values["traffic_tx_bytes"] = traffic
            metadata = runtime_patch(**runtime_values)
            patch_kwargs = {"metadata": metadata, "node_name": node_name}
            if session_id:
                patch_kwargs["session_id"] = session_id
            if http_status:
                patch_kwargs.update({"last_http_status": http_status, "last_error_code": str(http_status), "last_error_message": f"detected http {http_status}", "retry_after_seconds": detect_retry_after(logs)})
                previous_status = task.last_http_status
                if previous_status != http_status:
                    self.store.add_log_event(task_id, f"detected Codex/API HTTP {http_status}", level="error", event_type="error", http_status=http_status, retry_after_seconds=detect_retry_after(logs), session_id=task.session_id)
            self.store.patch_task(task_id, **patch_kwargs)
            if is_continuous_goal_task(task) and completion_detected:
                try:
                    self._kubectl.delete_task(task.pod_name or "")
                    self.store.add_log_event(task_id, "completed goal pod deleted", event_type="k8s")
                except Exception as exc:
                    self.store.add_log_event(task_id, str(exc), level="warning", event_type="k8s")
                self.store.patch_task(task_id, metadata=runtime_patch(exit_code=0, finished_at=time.time(), completion_detected=True, waiting_recovery=False))
                self.store.transition_task(task_id, TaskStatus.SUCCEEDED.value, message="goal explicitly completed")
                return
            if legacy_auto_restart(task) and goal_resume_required:
                try:
                    self._kubectl.delete_task(task.pod_name or "")
                except Exception as exc:
                    self.store.add_log_event(task_id, str(exc), level="warning", event_type="k8s")
                self._mark_goal_resume_required(task_id, latest_cli_output or "goal paused or blocked")
                return
            if legacy_auto_restart(task) and is_continuous_goal_task(task) and detect_stale_goal(logs) and not completion_detected:
                try:
                    self._kubectl.delete_task(task.pod_name or "")
                    self.store.add_log_event(task_id, "stale goal pod deleted", event_type="k8s")
                except Exception as exc:
                    self.store.add_log_event(task_id, str(exc), level="warning", event_type="k8s")
                self._mark_stale_goal(task_id, latest_cli_output or "stale goal; creating fresh task")
                return
            if phase == "Running" and legacy_auto_restart(task) and (http_status in RECOVERABLE_HTTP_STATUSES or recoverable):
                try:
                    self._kubectl.delete_task(task.pod_name or "")
                except Exception as exc:
                    self.store.add_log_event(task_id, str(exc), level="warning", event_type="k8s")
                recoverable_reason = recoverable[1] if recoverable else f"http {http_status}"
                reason = f"pod running recoverable signal; {recoverable_reason}"
                self._mark_waiting_recovery(task_id, reason, http_status=http_status, retry_after_seconds=detect_retry_after(logs), error_code=str(http_status or recoverable_reason or "recoverable_error"))
                return
            if phase in {"Succeeded", "Failed"}:
                exit_code = None
                container_statuses = status.get("containerStatuses") or []
                if container_statuses:
                    terminated = (container_statuses[0].get("state") or {}).get("terminated") or {}
                    exit_code = terminated.get("exitCode")
                recoverable_exit = exit_code in RECOVERABLE_EXIT_CODES
                if legacy_auto_restart(task) and (http_status in RECOVERABLE_HTTP_STATUSES or recoverable or recoverable_exit):
                    try:
                        self._kubectl.delete_task(task.pod_name or "")
                    except Exception as exc:
                        self.store.add_log_event(task_id, str(exc), level="warning", event_type="k8s")
                    recoverable_reason = recoverable[1] if recoverable else f"exit_{exit_code}" if recoverable_exit else f"http {http_status}"
                    reason = f"pod phase={phase} exit={exit_code}; {recoverable_reason}"
                    self.store.patch_task(task_id, metadata=runtime_patch(exit_code=exit_code))
                    self._mark_waiting_recovery(task_id, reason, http_status=http_status, retry_after_seconds=detect_retry_after(logs), error_code=str(http_status or recoverable_reason or "recoverable_error"))
                    return
                if phase == "Succeeded" and exit_code == 0 and is_continuous_goal_task(task) and not completion_detected:
                    try:
                        self._kubectl.delete_task(task.pod_name or "")
                        self.store.add_log_event(task_id, "completed goal turn pod deleted", event_type="k8s")
                    except Exception as exc:
                        self.store.add_log_event(task_id, str(exc), level="warning", event_type="k8s")
                    self._mark_goal_continuation(task_id, "goal turn completed; scheduling /goal resume", exit_code=exit_code)
                    return
                final = TaskStatus.FAILED.value if phase == "Failed" or http_status in RECOVERABLE_HTTP_STATUSES else TaskStatus.SUCCEEDED.value
                self.store.patch_task(task_id, metadata=runtime_patch(exit_code=exit_code, finished_at=time.time(), completion_detected=(final == TaskStatus.SUCCEEDED.value)))
                if final == TaskStatus.SUCCEEDED.value:
                    try:
                        self._kubectl.delete_task(task.pod_name or "")
                        self.store.add_log_event(task_id, "completed pod deleted", event_type="k8s")
                    except Exception as exc:
                        self.store.add_log_event(task_id, str(exc), level="warning", event_type="k8s")
                self.store.transition_task(task_id, final, message=f"pod phase={phase} exit={exit_code}")
                return
