"""Docker-based container executor for local mode with mock fallback."""

from __future__ import annotations

import os
import platform
import re
import subprocess
import threading
import time
from typing import Any
from uuid import uuid4

from .config import Settings
from .models import Task
from .kubernetes import recovery_command
from .workbench import execution_prompt, resumable_session

DOCKER_TIMEOUT_SECONDS = 30
MOCK_STREAM_INTERVAL = 0.15


def current_platform() -> str:
    return platform.system().lower() if platform.system() else "unknown"


def docker_binary() -> str:
    env_docker = os.environ.get("CODEX_DOCKER_BINARY")
    if env_docker:
        return env_docker
    return "docker"


def docker_available() -> bool:
    try:
        completed = subprocess.run([docker_binary(), "version", "--format", "{{.Server.Version}}"], text=True, capture_output=True, check=False, timeout=10)
        return completed.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return False


def safe_container_name(value: str) -> str:
    cleaned = re.sub(r"[^a-z0-9-]+", "-", value.lower()).strip("-")
    return cleaned[:56] or "task"


def task_command(task: Task, settings: Settings) -> str:
    return str(task.metadata.get("command") or settings.default_command)


def task_workspace(task: Task) -> dict[str, Any]:
    workspace = task.metadata.get("workspace") or {}
    return workspace if isinstance(workspace, dict) else {}


def task_network(task: Task) -> dict[str, Any]:
    network = task.metadata.get("network") or {}
    return network if isinstance(network, dict) else {}


def task_codex_config(task: Task) -> dict[str, Any]:
    codex_config = task.metadata.get("codex_config") or {}
    return codex_config if isinstance(codex_config, dict) else {}


def task_git_account(task: Task) -> dict[str, Any]:
    account = task.metadata.get("git_account") or {}
    return account if isinstance(account, dict) else {}


def _parse_memory(value: str) -> int:
    raw = str(value or "1Gi").strip()
    match = re.match(r"^(\d+(?:\.\d+)?)\s*([KMGTPE]?i?B?|B?)$", raw, re.I)
    if not match:
        return 1024 * 1024 * 1024
    number = float(match.group(1))
    unit = match.group(2).upper().replace("B", "")
    multipliers = {"": 1, "K": 1000, "M": 1000 * 1000, "G": 1000 * 1000 * 1000, "T": 1000 ** 4, "KI": 1024, "MI": 1024 ** 2, "GI": 1024 ** 3, "TI": 1024 ** 4}
    return int(number * multipliers.get(unit, 1))


def _parse_cpu(value: str) -> float:
    raw = str(value or "1").strip()
    if raw.endswith("m"):
        return max(0.1, float(raw[:-1]) / 1000.0)
    try:
        return max(0.1, float(raw))
    except ValueError:
        return 1.0



def build_run_script(task: Task, settings: Settings, resume_mode: bool = False) -> str:
    """Build the shell script that runs inside the container."""
    command = task_command(task, settings)
    github_bootstrap = (
        'git config --global --add safe.directory /workspace || true; '
        'if [ -n "${GITHUB_TOKEN:-}" ]; then '
        'git config --global url."https://x-access-token:${GITHUB_TOKEN}@github.com/".insteadOf "https://github.com/" || true; fi; '
    )
    prepare_codex_home = (
        'if [ -n "${CODEX_CONFIG_SOURCE_DIR:-}" ]; then '
        'mkdir -p "$CODEX_HOME"; '
        'for item in config.toml auth.json; do '
        'if [ -e "$CODEX_CONFIG_SOURCE_DIR/$item" ]; then '
        'cp -a "$CODEX_CONFIG_SOURCE_DIR/$item" "$CODEX_HOME/$item"; fi; done; '
        'chmod -R u+rwX "$CODEX_HOME" 2>/dev/null || true; fi; '
    )
    if resume_mode:
        resume_command = str(task.metadata.get("resume_command") or "/resume")
        resume_cli = recovery_command(command, resumable_session(task) or None)
        return f'{github_bootstrap}{prepare_codex_home}cd "$CODEX_WORKDIR" && printf \'%s\\n\' "{resume_command}" | {resume_cli}'
    return f'{github_bootstrap}{prepare_codex_home}cd "$CODEX_WORKDIR" && printf \'%s\\n\' "$CODEX_PROMPT" | {command}'


def build_env_list(task: Task, settings: Settings) -> list[str]:
    """Build the list of -e KEY=VALUE Docker env arguments."""
    workspace = task_workspace(task)
    network = task_network(task)
    workspace_mount = str(workspace.get("mount_path") or "/workspace")
    env_map: dict[str, str] = {
        "CODEX_TASK_ID": task.id,
        "CODEX_TASK_TITLE": task.title,
        "CODEX_PROMPT": execution_prompt(task),
        "CODEX_WORKDIR": workspace_mount,
        "CODEX_NETWORK_MODE": str(network.get("mode") or "bridge"),
    }
    env_map.update(settings.extra_env)
    env_map["CODEX_HOME"] = f"{workspace_mount}/.codex-runtime"
    env_map["CODEX_CONFIG_SOURCE_DIR"] = "/codex-config-source"
    runtime = task.metadata.get("runtime") if isinstance(task.metadata.get("runtime"), dict) else {}
    if int(runtime.get("restart_count") or 0) > 0:
        env_map["CODEX_RECOVERY_RESTART"] = "1"
        env_map["CODEX_RECOVERY_RESUME_COMMAND"] = str(task.metadata.get("resume_command") or "/resume")
    env_map.update({str(k): str(v) for k, v in (network.get("env") or {}).items()})
    git_account = task_git_account(task)
    if git_account:
        env_map["CODEX_GIT_PROVIDER"] = str(git_account.get("provider") or "github")
    proxy = str(network.get("proxy") or "")
    if proxy:
        env_map["HTTP_PROXY"] = proxy
        env_map["HTTPS_PROXY"] = proxy
    return [f"{key}={value}" for key, value in sorted(env_map.items())]


def build_docker_args(task: Task, settings: Settings, container_name: str) -> list[str]:
    """Build the full docker run argument list for a task."""
    workspace = task_workspace(task)
    codex_config = task_codex_config(task)
    workspace_mount = str(workspace.get("mount_path") or "/workspace")
    cpu_limit = str(task.metadata.get("cpu_limit") or "1000m")
    memory_limit = str(task.metadata.get("memory_limit") or "1Gi")
    cpu_cores = _parse_cpu(cpu_limit)
    memory_bytes = _parse_memory(memory_limit)
    net_mode = "host" if str(task_network(task).get("mode") or "") == "host" else "bridge"
    args: list[str] = [
        "run", "--name", container_name, "-d", "--rm", "--init",
        "--cpus", f"{cpu_cores:g}", "--memory", str(memory_bytes),
        "--memory-swap", str(memory_bytes), "--pids-limit", "512",
        "--network", net_mode,
    ]
    project_dir = str(workspace.get("project_dir") or "")
    if project_dir:
        args.extend(["-v", f"{project_dir}:{workspace_mount}"])
    source_path = str(codex_config.get("source_path") or "")
    if source_path:
        config_mount = str(codex_config.get("mount_path") or "/codex-config-source")
        args.extend(["-v", f"{source_path}:{config_mount}:ro"])
    for env_pair in build_env_list(task, settings):
        args.extend(["-e", env_pair])
    args.append(settings.runner_image)
    args.extend(["/bin/sh", "-lc", build_run_script(task, settings)])
    return args


class DockerExecutor:
    """Manages Docker container lifecycle for local-mode tasks."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._docker = docker_binary()
        self._containers: dict[str, str] = {}
        self._lock = threading.RLock()

    @property
    def available(self) -> bool:
        return docker_available()

    def start(self, task: Task, resume_mode: bool = False) -> str:
        container_name = task.metadata.get("container_name") or f"codex-{safe_container_name(task.title)}-{task.id[:8]}"
        args = build_docker_args(task, self.settings, container_name)
        if resume_mode:
            script = build_run_script(task, self.settings, resume_mode=True)
            args[-1] = script
        completed = subprocess.run(
            [self._docker] + args,
            text=True, capture_output=True, check=False, timeout=DOCKER_TIMEOUT_SECONDS,
        )
        if completed.returncode != 0:
            raise RuntimeError(completed.stderr.strip() or completed.stdout.strip() or "docker run failed")
        container_id = completed.stdout.strip()
        with self._lock:
            self._containers[task.id] = container_name
        return container_name

    def stop(self, task_id: str) -> str:
        with self._lock:
            container_name = self._containers.pop(task_id, "")
        if not container_name:
            return ""
        subprocess.run(
            [self._docker, "stop", "-t", "5", container_name],
            text=True, capture_output=True, check=False, timeout=DOCKER_TIMEOUT_SECONDS,
        )
        return container_name

    def logs(self, container_name: str, tail: int = 200) -> str:
        if not container_name:
            return ""
        completed = subprocess.run(
            [self._docker, "logs", "--tail", str(tail), container_name],
            text=True, capture_output=True, check=False, timeout=DOCKER_TIMEOUT_SECONDS,
        )
        return (completed.stdout or "") + (completed.stderr or "")

    def inspect(self, container_name: str) -> dict[str, Any]:
        if not container_name:
            return {"missing": True, "error": "no container name"}
        fmt = "{{.State.Status}}|{{.State.ExitCode}}|{{.State.Pid}}|{{.State.StartedAt}}|{{.State.FinishedAt}}"
        completed = subprocess.run(
            [self._docker, "inspect", "--format", fmt, container_name],
            text=True, capture_output=True, check=False, timeout=DOCKER_TIMEOUT_SECONDS,
        )
        if completed.returncode != 0:
            err = completed.stderr.strip()
            if "No such" in err or "not found" in err.lower():
                return {"missing": True, "error": err}
            return {"error": err}
        parts = completed.stdout.strip().split("|")
        status = parts[0] if len(parts) > 0 else "unknown"
        exit_code = int(parts[1]) if len(parts) > 1 and parts[1].lstrip("-").isdigit() else None
        pid = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        return {"status": status, "exit_code": exit_code, "pid": pid, "started_at": parts[3] if len(parts) > 3 else "", "finished_at": parts[4] if len(parts) > 4 else "", "missing": False}

    def stats(self, container_name: str) -> dict[str, Any]:
        if not container_name:
            return {}
        fmt = "{{.CPUPerc}}|{{.MemUsage}}|{{.NetIO}}|{{.BlockIO}}"
        completed = subprocess.run(
            [self._docker, "stats", "--no-stream", "--format", fmt, container_name],
            text=True, capture_output=True, check=False, timeout=DOCKER_TIMEOUT_SECONDS,
        )
        if completed.returncode != 0:
            return {}
        parts = completed.stdout.strip().split("|")
        cpu_perc = parts[0].rstrip("%").strip() if len(parts) > 0 else "0"
        mem_usage = parts[1] if len(parts) > 1 else "0B / 0B"
        net_io = parts[2] if len(parts) > 2 else "0B / 0B"
        return {"cpu_percent": float(cpu_perc) if cpu_perc.replace(".", "").isdigit() else 0.0, "mem_usage": mem_usage, "net_io": net_io}

    def container_name_for(self, task_id: str) -> str:
        with self._lock:
            return self._containers.get(task_id, "")

    def token_count(self, task_id: str) -> int:
        return 0


MOCK_TOKEN_PATTERNS = [
    "session_id=mock-{rand}",
    "thinking...",
    "analyzing the problem",
    "token stream: {tokens} output tokens so far",
    "writing implementation",
    "token stream: {tokens} output tokens so far",
    "running validation",
    "token stream: {tokens} output tokens so far",
    "completing task",
]


class MockDockerExecutor:
    """Simulates a Docker container without needing Docker or an API key."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._containers: dict[str, str] = {}
        self._stop_events: dict[str, threading.Event] = {}
        self._log_buffers: dict[str, list[str]] = {}
        self._states: dict[str, dict[str, Any]] = {}
        self._lock = threading.RLock()

    @property
    def available(self) -> bool:
        return True

    def _rand(self) -> str:
        return uuid4().hex[:12]

    def start(self, task: Task, resume_mode: bool = False) -> str:
        container_name = f"mock-{safe_container_name(task.title)}-{task.id[:8]}"
        with self._lock:
            self._containers[task.id] = container_name
            self._log_buffers[task.id] = []
            self._states[task.id] = {
                "status": "running", "exit_code": None, "pid": 0,
                "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "finished_at": "", "missing": False, "_tokens": 0,
                "_force_429": "429" in task.prompt.lower(),
                "_force_fail": "fail" in task.prompt.lower(),
                "_resume_mode": resume_mode,
            }
            self._stop_events[task.id] = threading.Event()
            thread = threading.Thread(target=self._mock_stream, args=(task,), daemon=True)
            thread.start()
        return container_name

    def _mock_stream(self, task: Task) -> None:
        stop = self._stop_events.get(task.id)
        if stop is None:
            return
        state = self._states.get(task.id, {})
        for pattern in MOCK_TOKEN_PATTERNS:
            if stop.wait(MOCK_STREAM_INTERVAL):
                self._set_state(task.id, status="exited", exit_code=0, finished_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
                return
            line = pattern.format(rand=self._rand(), tokens=state.get("_tokens", 0))
            self._append_log(task.id, line)
            if "token stream:" in line:
                increment = int(50 + (hash(line) % 150))
                state["_tokens"] = state.get("_tokens", 0) + increment
        tick = 0
        while not stop.wait(MOCK_STREAM_INTERVAL):
            tick += 1
            state = self._states.get(task.id, {})
            if state.get("_force_429") and tick > 30:
                self._append_log(task.id, "ERROR: HTTP 429 Concurrency limit exceeded for user")
                self._append_log(task.id, "Reconnecting... 1/5")
                self._set_state(task.id, status="exited", exit_code=1, finished_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
                return
            if state.get("_force_fail") and tick > 20:
                self._append_log(task.id, "ERROR: codex cli exited with code 1")
                self._set_state(task.id, status="exited", exit_code=1, finished_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
                return
            increment = int(80 + (tick * 7 % 120))
            state["_tokens"] = state.get("_tokens", 0) + increment
            tokens_now = state.get("_tokens", 0)
            line = f"token stream: {tokens_now} output tokens so far"
            self._append_log(task.id, line)

    def _append_log(self, task_id: str, line: str) -> None:
        with self._lock:
            buf = self._log_buffers.setdefault(task_id, [])
            buf.append(line)
            if len(buf) > 500:
                del buf[: len(buf) - 500]

    def _set_state(self, task_id: str, **kwargs: Any) -> None:
        with self._lock:
            state = self._states.setdefault(task_id, {})
            state.update(kwargs)

    def stop(self, task_id: str) -> str:
        with self._lock:
            container_name = self._containers.get(task_id, "")
            event = self._stop_events.get(task_id)
        if event:
            event.set()
        if container_name:
            self._set_state(task_id, status="exited", exit_code=0, finished_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        return container_name

    def logs(self, container_name: str, tail: int = 200) -> str:
        with self._lock:
            for task_id, cname in self._containers.items():
                if cname == container_name:
                    buf = self._log_buffers.get(task_id, [])
                    return "\n".join(buf[-tail:])
        return ""

    def inspect(self, container_name: str) -> dict[str, Any]:
        with self._lock:
            for task_id, cname in self._containers.items():
                if cname == container_name:
                    state = dict(self._states.get(task_id, {}))
                    for key in ("_tokens", "_force_429", "_force_fail", "_resume_mode"):
                        state.pop(key, None)
                    return state
        return {"missing": True, "error": "no such container"}

    def stats(self, container_name: str) -> dict[str, Any]:
        with self._lock:
            for task_id, cname in self._containers.items():
                if cname == container_name:
                    state = self._states.get(task_id, {})
                    tokens = int(state.get("_tokens", 0))
                    return {"cpu_percent": round(1.0 + (tokens % 30) / 10.0, 1), "mem_usage": f"{200 + tokens // 10}Mi", "net_io": f"{tokens * 8}B / {tokens * 4}B", "tokens": tokens}
        return {}

    def container_name_for(self, task_id: str) -> str:
        with self._lock:
            return self._containers.get(task_id, "")

    def token_count(self, task_id: str) -> int:
        with self._lock:
            return int(self._states.get(task_id, {}).get("_tokens", 0))


def make_executor(settings: Settings, force_mock: bool = False) -> DockerExecutor | MockDockerExecutor:
    """Factory: returns MockDockerExecutor for testing or when Docker is unavailable."""
    use_mock = force_mock or os.environ.get("CODEX_DOCKER_MOCK", "").lower() in {"1", "true", "yes"} or not docker_available()
    if use_mock:
        return MockDockerExecutor(settings)
    return DockerExecutor(settings)
