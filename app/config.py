"""Configuration for the task state backend and control plane."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("CODEX_CLUSTER_DATA_DIR", PROJECT_ROOT / "data"))
TASKS_FILE = Path(os.environ.get("CODEX_CLUSTER_TASKS_FILE", DATA_DIR / "tasks.json"))
SETTINGS_FILE = Path(os.environ.get("CODEX_CLUSTER_SETTINGS_FILE", DATA_DIR / "settings.json"))

DEFAULT_PAGE_SIZE = int(os.environ.get("CODEX_CLUSTER_DEFAULT_PAGE_SIZE", "100"))
MAX_PAGE_SIZE = int(os.environ.get("CODEX_CLUSTER_MAX_PAGE_SIZE", "500"))


def _split_env(value: str) -> dict[str, str]:
    return parse_kv(value)


def parse_kv(value: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for raw_item in value.replace("\n", ",").split(","):
        item = raw_item.strip()
        if not item or "=" not in item:
            continue
        key, raw = item.split("=", 1)
        if key.strip():
            result[key.strip()] = raw.strip()
    return result


def parse_bool(value: str, default: bool = False) -> bool:
    if value == "":
        return default
    return value.lower() in {"1", "true", "yes", "on"}


def parse_paths(value: str) -> list[Path]:
    return [Path(item).expanduser() for item in str(value or "").split(os.pathsep) if item.strip()]


@dataclass(slots=True)
class Settings:
    host: str = field(default_factory=lambda: os.environ.get("CODEX_CLUSTER_HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: int(os.environ.get("CODEX_CLUSTER_PORT", "8080")))
    mode: str = field(default_factory=lambda: os.environ.get("CODEX_CLUSTER_MODE", "simulator"))
    namespace: str = field(default_factory=lambda: os.environ.get("CODEX_CLUSTER_NAMESPACE", "codex-tasks"))
    service_account: str = field(default_factory=lambda: os.environ.get("CODEX_CLUSTER_SERVICE_ACCOUNT", "codex-runner"))
    runner_image: str = field(default_factory=lambda: os.environ.get("CODEX_RUNNER_IMAGE", "ghcr.io/openai/codex:latest"))
    default_command: str = field(default_factory=lambda: os.environ.get("CODEX_DEFAULT_COMMAND", "codex exec --sandbox danger-full-access --skip-git-repo-check"))
    kubectl: str = field(default_factory=lambda: os.environ.get("KUBECTL", "kubectl"))
    poll_interval_seconds: float = field(default_factory=lambda: float(os.environ.get("CODEX_CLUSTER_POLL_INTERVAL", "2")))
    extra_env: dict[str, str] = field(default_factory=lambda: _split_env(os.environ.get("CODEX_RUNNER_ENV", "")))
    runner_host_network: bool = field(default_factory=lambda: parse_bool(os.environ.get("CODEX_RUNNER_HOST_NETWORK", "false"), False))
    runner_ssh_host_path: Path | None = field(default_factory=lambda: Path(os.environ["CODEX_RUNNER_SSH_HOST_PATH"]) if os.environ.get("CODEX_RUNNER_SSH_HOST_PATH") else None)
    runner_gh_config_host_path: Path | None = field(default_factory=lambda: Path(os.environ["CODEX_RUNNER_GH_CONFIG_HOST_PATH"]) if os.environ.get("CODEX_RUNNER_GH_CONFIG_HOST_PATH") else None)
    runner_github_token_secret: str = field(default_factory=lambda: os.environ.get("CODEX_RUNNER_GITHUB_TOKEN_SECRET", ""))
    node_selector: dict[str, str] = field(default_factory=lambda: parse_kv(os.environ.get("CODEX_NODE_SELECTOR", "")))
    node_provision_mode: str = field(default_factory=lambda: os.environ.get("CODEX_NODE_PROVISION_MODE", "disabled"))
    node_provision_command: str = field(default_factory=lambda: os.environ.get("CODEX_NODE_PROVISION_COMMAND", ""))
    traffic_monitor_enabled: bool = field(default_factory=lambda: parse_bool(os.environ.get("CODEX_TRAFFIC_MONITOR_ENABLED", "true"), True))
    public_url: str = field(default_factory=lambda: os.environ.get("CODEX_CLUSTER_PUBLIC_URL", ""))
    workspace_root: Path = field(default_factory=lambda: Path(os.environ.get("CODEX_WORKSPACE_ROOT", PROJECT_ROOT / "codex")))
    workspace_host_root: Path | None = field(default_factory=lambda: Path(os.environ["CODEX_WORKSPACE_HOST_ROOT"]) if os.environ.get("CODEX_WORKSPACE_HOST_ROOT") else None)
    local_folder_roots: list[Path] = field(default_factory=lambda: parse_paths(os.environ.get("CODEX_LOCAL_FOLDER_ROOTS", str(Path.home() / "Desktop"))))
    api_probe_interval_seconds: int = field(default_factory=lambda: int(os.environ.get("CODEX_API_PROBE_INTERVAL_SECONDS", "300")))
    api_probe_model: str = field(default_factory=lambda: os.environ.get("CODEX_API_PROBE_MODEL", "gpt-5.6-luna"))
    auto_restart_enabled: bool = field(default_factory=lambda: parse_bool(os.environ.get("CODEX_AUTO_RESTART_ENABLED", "true"), True))
    max_restart_attempts: int = field(default_factory=lambda: int(os.environ.get("CODEX_MAX_RESTART_ATTEMPTS", "0")))
    docker_mode_enabled: bool = field(default_factory=lambda: parse_bool(os.environ.get("CODEX_DOCKER_MODE_ENABLED", "true"), True))
    docker_mock: bool = field(default_factory=lambda: parse_bool(os.environ.get("CODEX_DOCKER_MOCK", "false"), False))
    throughput_scheduler_enabled: bool = field(default_factory=lambda: parse_bool(os.environ.get("CODEX_THROUGHPUT_SCHEDULER", "true"), True))
    throughput_max_concurrent: int = field(default_factory=lambda: int(os.environ.get("CODEX_THROUGHPUT_MAX_CONCURRENT", "8")))
    throughput_min_concurrent: int = field(default_factory=lambda: int(os.environ.get("CODEX_THROUGHPUT_MIN_CONCURRENT", "1")))
    throughput_beast_mode: bool = field(default_factory=lambda: parse_bool(os.environ.get("CODEX_THROUGHPUT_BEAST_MODE", "false"), False))
    throughput_probe_interval: float = field(default_factory=lambda: float(os.environ.get("CODEX_THROUGHPUT_PROBE_INTERVAL", "5")))
    local_always_keep_one_running: bool = field(default_factory=lambda: parse_bool(os.environ.get("CODEX_LOCAL_KEEP_ONE_RUNNING", "true"), True))
    mac_worker_socket: Path = field(default_factory=lambda: Path(os.environ.get("CODEX_MAC_WORKER_SOCKET", "/Users/Shared/k8scodex/worker.sock")))
    mac_worker_token: str = field(default_factory=lambda: os.environ.get("CODEX_MAC_WORKER_TOKEN", ""))
    mac_worker_token_file: Path | None = field(default_factory=lambda: Path(os.environ["CODEX_MAC_WORKER_TOKEN_FILE"]) if os.environ.get("CODEX_MAC_WORKER_TOKEN_FILE") else None)
    mac_worker_poll_interval: float = field(default_factory=lambda: float(os.environ.get("CODEX_MAC_WORKER_POLL_INTERVAL", "0.25")))
    session_stall_timeout_seconds: float = field(default_factory=lambda: float(os.environ.get("CODEX_SESSION_STALL_TIMEOUT_SECONDS", "300")))
    session_health_interval_seconds: float = field(default_factory=lambda: float(os.environ.get("CODEX_SESSION_HEALTH_INTERVAL_SECONDS", "5")))

    @property
    def data_dir(self) -> Path:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        return DATA_DIR

    @property
    def tasks_file(self) -> Path:
        return TASKS_FILE

    @property
    def settings_file(self) -> Path:
        return SETTINGS_FILE


def load_settings() -> Settings:
    settings = Settings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    return settings
