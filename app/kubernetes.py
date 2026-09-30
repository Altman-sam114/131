"""Kubernetes manifest generation and kubectl integration."""

from __future__ import annotations

import json
import ntpath
import re
import shlex
from .platform_compat import command_argv, join_command
import subprocess
from typing import Any

from .config import Settings
from .models import Task

KUBECTL_TIMEOUT_SECONDS = 30


def safe_name(value: str) -> str:
    cleaned = re.sub(r"[^a-z0-9-]+", "-", value.lower()).strip("-")
    return cleaned[:48] or "task"


def task_command(task: Task, settings: Settings) -> str:
    return str(task.metadata.get("command") or settings.default_command)


def task_network(task: Task) -> dict[str, Any]:
    network = task.metadata.get("network") or {}
    return network if isinstance(network, dict) else {}


def task_node(task: Task) -> dict[str, Any]:
    node = task.metadata.get("node") or {}
    return node if isinstance(node, dict) else {}


def task_codex_config(task: Task) -> dict[str, Any]:
    codex_config = task.metadata.get("codex_config") or {}
    return codex_config if isinstance(codex_config, dict) else {}


def task_workspace(task: Task) -> dict[str, Any]:
    workspace = task.metadata.get("workspace") or {}
    return workspace if isinstance(workspace, dict) else {}


def task_git_account(task: Task) -> dict[str, Any]:
    account = task.metadata.get("git_account") or {}
    return account if isinstance(account, dict) else {}


def parse_k8s_secret_ref(value: str, default_key: str = "token") -> tuple[str, str] | None:
    raw = str(value or "").strip()
    for prefix in ("k8s-secret:", "k8s:"):
        if raw.startswith(prefix):
            payload = raw[len(prefix):]
            if "/" in payload:
                name, key = payload.split("/", 1)
            elif ":" in payload:
                name, key = payload.split(":", 1)
            else:
                name, key = payload, default_key
            name = name.strip()
            key = key.strip() or default_key
            if name:
                return name, key
    return None


def git_token_env_names(account: dict[str, Any]) -> list[str]:
    provider = str(account.get("provider") or "github").lower()
    if provider == "github":
        return ["GITHUB_TOKEN", "GH_TOKEN"]
    if provider == "gitlab":
        return ["GITLAB_TOKEN"]
    if provider == "gitea":
        return ["GITEA_TOKEN"]
    return ["GIT_TOKEN"]


def git_uses_ssh_secret(account: dict[str, Any]) -> bool:
    provider = str(account.get("provider") or "").lower()
    auth_type = str(account.get("auth_type") or "").lower()
    return provider == "ssh" or auth_type in {"ssh_secret_ref", "ssh", "ssh_key"}


def add_secret_env(container: dict[str, Any], env_name: str, secret_name: str, key: str) -> None:
    env = container.setdefault("env", [])
    env[:] = [item for item in env if item.get("name") != env_name]
    env.append({"name": env_name, "valueFrom": {"secretKeyRef": {"name": secret_name, "key": key}}})


def recovery_command(command: str, session_id: str | None = None, *, windows: bool = False) -> str:
    stripped = command.strip()
    try:
        argv = command_argv(stripped, windows=windows)
    except ValueError:
        return stripped
    if len(argv) < 2 or argv[1] != "exec" or (ntpath.basename(argv[0]).lower() if windows else argv[0]) not in ({"codex", "codex.exe", "codex.cmd", "codex.ps1"} if windows else {"codex"}):
        return stripped

    resume = [
        argv[0],
        "exec",
        "resume",
        "--dangerously-bypass-approvals-and-sandbox",
        "--skip-git-repo-check",
    ]
    args = argv[2:]
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--json":
            resume.append(arg)
        if arg in {"-m", "--model"} and index + 1 < len(args):
            resume.extend(["--model", args[index + 1]])
            index += 2
            continue
        if arg.startswith("--model="):
            resume.extend(["--model", arg.split("=", 1)[1]])
        elif arg in {"-c", "--config"} and index + 1 < len(args):
            resume.extend(["--config", args[index + 1]])
            index += 2
            continue
        elif arg.startswith("--config="):
            resume.extend(["--config", arg.split("=", 1)[1]])
        index += 1

    if session_id:
        resume.extend([session_id, "-"])
    else:
        resume.extend(["--last", "-"])
    return join_command(resume, windows=windows)


def _string_map(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {str(key): str(raw) for key, raw in value.items() if str(key).strip()}


def build_pod_manifest(task: Task, settings: Settings) -> dict[str, Any]:
    network = task_network(task)
    node = task_node(task)
    codex_config = task_codex_config(task)
    workspace = task_workspace(task)
    git_account = task_git_account(task)
    git_ssh_secret = parse_k8s_secret_ref(str(git_account.get("secret_ref") or ""), default_key="ssh-privatekey") if git_account and git_uses_ssh_secret(git_account) else None
    workspace_mount = str(workspace.get("mount_path") or "/workspace")
    env_map: dict[str, str] = {
        "CODEX_TASK_ID": task.id,
        "CODEX_TASK_TITLE": task.title,
        "CODEX_PROMPT": task.prompt,
        "CODEX_WORKDIR": workspace_mount,
        "CODEX_NETWORK_MODE": str(network.get("mode") or "cluster"),
        **settings.extra_env,
    }
    runtime = task.metadata.get("runtime") if isinstance(task.metadata.get("runtime"), dict) else {}
    if int(runtime.get("restart_count") or 0) > 0:
        env_map["CODEX_RECOVERY_RESTART"] = "1"
        env_map["CODEX_RECOVERY_RESUME_COMMAND"] = str(task.metadata.get("resume_command") or "/resume")
    env_map.update(_string_map(network.get("env") or {}))
    if git_account:
        env_map["CODEX_GIT_ACCOUNT_ID"] = str(git_account.get("id") or "")
        env_map["CODEX_GIT_PROVIDER"] = str(git_account.get("provider") or "")
        env_map["CODEX_GIT_USERNAME"] = str(git_account.get("username") or "")
        env_map["CODEX_GIT_REPO_SCOPE"] = str(git_account.get("repo_scope") or "")
        env_map["CODEX_GIT_AUTH_TYPE"] = str(git_account.get("auth_type") or "")
    if git_ssh_secret:
        env_map["GIT_SSH_COMMAND"] = "ssh -i /root/.ssh/id_rsa -o IdentitiesOnly=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null"
    proxy = str(network.get("proxy") or "")
    if proxy:
        env_map["HTTP_PROXY"] = proxy
        env_map["HTTPS_PROXY"] = proxy
    if codex_config.get("enabled"):
        env_map["CODEX_HOME"] = f"{workspace_mount}/.codex-runtime" if workspace.get("project_dir") else str(codex_config.get("mount_path") or "/root/.codex")
        if codex_config.get("source_path"):
            env_map["CODEX_CONFIG_SOURCE_DIR"] = "/codex-config-source"

    pod_name = task.pod_name or f"codex-{safe_name(task.title)}-{task.id[:8]}"
    command = task_command(task, settings)
    resume_command = recovery_command(command)
    github_bootstrap = 'git config --global --add safe.directory /workspace || true; if [ -n "${GITHUB_TOKEN:-}" ]; then git config --global url."https://x-access-token:${GITHUB_TOKEN}@github.com/".insteadOf "https://github.com/" || true; fi; if ! command -v gh >/dev/null 2>&1 || ! command -v ssh >/dev/null 2>&1; then apt-get update >/dev/null 2>&1 && apt-get install -y --no-install-recommends gh openssh-client >/dev/null 2>&1 || true; fi; '
    prepare_codex_home = 'if [ -n "${CODEX_CONFIG_SOURCE_DIR:-}" ]; then mkdir -p "$CODEX_HOME"; for item in config.toml auth.json; do if [ -e "$CODEX_CONFIG_SOURCE_DIR/$item" ]; then cp -a "$CODEX_CONFIG_SOURCE_DIR/$item" "$CODEX_HOME/$item"; fi; done; chmod -R u+rwX "$CODEX_HOME" 2>/dev/null || true; fi; '
    run_script = f'{github_bootstrap}{prepare_codex_home}cd "$CODEX_WORKDIR" && if [ "${{CODEX_RECOVERY_RESTART:-0}}" = "1" ]; then printf \'%s\\n\' "$CODEX_RECOVERY_RESUME_COMMAND" | {resume_command}; else printf \'%s\\n\' "$CODEX_PROMPT" | {command}; fi'
    if not workspace.get("project_dir"):
        run_script = f'{github_bootstrap}{prepare_codex_home}printf \'%s\\n\' "$CODEX_PROMPT" | {command}'
    node_selector = {**settings.node_selector, **_string_map(node.get("selector") or {})}
    pod_spec: dict[str, Any] = {
        "restartPolicy": "Never",
        "serviceAccountName": settings.service_account,
        "automountServiceAccountToken": False,
        "containers": [
            {
                "name": "codex-cli",
                "image": settings.runner_image,
                "imagePullPolicy": "IfNotPresent",
                "command": ["/bin/sh", "-lc"],
                "args": [run_script],
                "workingDir": workspace_mount if workspace.get("project_dir") else "/",
                "env": [{"name": key, "value": value} for key, value in sorted(env_map.items())],
                "resources": {
                    "requests": {"cpu": "100m", "memory": "128Mi"},
                    "limits": {
                        "cpu": str(task.metadata.get("cpu_limit") or "1000m"),
                        "memory": str(task.metadata.get("memory_limit") or "1Gi"),
                    },
                },
            }
        ],
    }
    container = pod_spec["containers"][0]
    git_secret = parse_k8s_secret_ref(str(git_account.get("secret_ref") or "")) if git_account and not git_uses_ssh_secret(git_account) else None
    if git_secret and str(git_account.get("auth_type") or "secret_ref") in {"secret_ref", "token", "oauth_ref"}:
        secret_name, secret_key = git_secret
        for env_name in git_token_env_names(git_account):
            add_secret_env(container, env_name, secret_name, secret_key)
    elif settings.runner_github_token_secret and not git_ssh_secret:
        add_secret_env(container, "GITHUB_TOKEN", settings.runner_github_token_secret, "token")
        add_secret_env(container, "GH_TOKEN", settings.runner_github_token_secret, "token")
    if settings.runner_host_network:
        pod_spec["hostNetwork"] = True
        pod_spec["dnsPolicy"] = "ClusterFirstWithHostNet"
    if node_selector:
        pod_spec["nodeSelector"] = node_selector
    if workspace.get("project_dir"):
        pod_spec["containers"][0].setdefault("volumeMounts", []).append(
            {"name": "task-workspace", "mountPath": workspace_mount}
        )
        pod_spec.setdefault("volumes", []).append(
            {
                "name": "task-workspace",
                "hostPath": {
                    "path": str(workspace["project_dir"]),
                    "type": "Directory",
                },
            }
        )
    if codex_config.get("enabled") and codex_config.get("source_path"):
        mount_path = str(codex_config.get("mount_path") or "/root/.codex")
        pod_spec["containers"][0].setdefault("volumeMounts", []).append(
            {"name": "codex-config", "mountPath": "/codex-config-source", "readOnly": True}
        )
        pod_spec.setdefault("volumes", []).append(
            {
                "name": "codex-config",
                "hostPath": {
                    "path": str(codex_config["source_path"]),
                    "type": "Directory",
                },
            }
        )
        if not workspace.get("project_dir"):
            pod_spec["containers"][0].setdefault("volumeMounts", []).append(
                {"name": "codex-home", "mountPath": mount_path}
            )
            pod_spec.setdefault("volumes", []).append({"name": "codex-home", "emptyDir": {}})
    if git_ssh_secret:
        secret_name, secret_key = git_ssh_secret
        pod_spec["containers"][0].setdefault("volumeMounts", []).append(
            {"name": "git-ssh-secret", "mountPath": "/root/.ssh", "readOnly": True}
        )
        pod_spec.setdefault("volumes", []).append(
            {
                "name": "git-ssh-secret",
                "secret": {
                    "secretName": secret_name,
                    "items": [{"key": secret_key, "path": "id_rsa"}],
                    "defaultMode": 0o600,
                },
            }
        )
    elif settings.runner_ssh_host_path:
        pod_spec["containers"][0].setdefault("volumeMounts", []).append(
            {"name": "github-ssh", "mountPath": "/root/.ssh", "readOnly": True}
        )
        pod_spec.setdefault("volumes", []).append(
            {
                "name": "github-ssh",
                "hostPath": {
                    "path": str(settings.runner_ssh_host_path),
                    "type": "Directory",
                },
            }
        )
    if settings.runner_gh_config_host_path:
        pod_spec["containers"][0].setdefault("volumeMounts", []).append(
            {"name": "github-gh-config", "mountPath": "/root/.config/gh", "readOnly": True}
        )
        pod_spec.setdefault("volumes", []).append(
            {
                "name": "github-gh-config",
                "hostPath": {
                    "path": str(settings.runner_gh_config_host_path),
                    "type": "Directory",
                },
            }
        )

    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": pod_name,
            "namespace": settings.namespace,
            "labels": {
                "app.kubernetes.io/name": "k8s-codex",
                "app.kubernetes.io/component": "codex-runner",
                "codex.openai.com/task-id": task.id,
            },
            "annotations": {
                "codex.openai.com/session-id": task.session_id or "",
                "codex.openai.com/start-command": command,
                "codex.openai.com/node-provision-mode": str(node.get("provision_mode") or settings.node_provision_mode),
            },
        },
        "spec": pod_spec,
    }


def parse_proc_net_dev(text: str) -> tuple[int, int]:
    rx_total = 0
    tx_total = 0
    for line in text.splitlines():
        if ":" not in line:
            continue
        iface, payload = line.split(":", 1)
        if iface.strip() == "lo":
            continue
        fields = payload.split()
        if len(fields) >= 16:
            rx_total += int(fields[0])
            tx_total += int(fields[8])
    return rx_total, tx_total


class KubectlRunner:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def apply_task(self, task: Task) -> tuple[str, str]:
        manifest = build_pod_manifest(task, self.settings)
        completed = subprocess.run(
            [self.settings.kubectl, "apply", "-f", "-"],
            input=json.dumps(manifest),
            text=True,
            capture_output=True,
            check=False,
            timeout=KUBECTL_TIMEOUT_SECONDS,
        )
        if completed.returncode != 0:
            raise RuntimeError(completed.stderr.strip() or completed.stdout.strip() or "kubectl apply failed")
        return manifest["metadata"]["name"], completed.stdout.strip()

    def delete_task(self, pod_name: str) -> str:
        if not pod_name:
            return ""
        completed = subprocess.run(
            [
                self.settings.kubectl,
                "delete",
                "pod",
                pod_name,
                "-n",
                self.settings.namespace,
                "--ignore-not-found",
                "--grace-period=0",
                "--force",
                "--wait=false",
            ],
            text=True,
            capture_output=True,
            check=False,
            timeout=KUBECTL_TIMEOUT_SECONDS,
        )
        if completed.returncode != 0:
            raise RuntimeError(completed.stderr.strip() or completed.stdout.strip() or "kubectl delete failed")
        return completed.stdout.strip()

    def inspect_task(self, pod_name: str) -> dict[str, Any]:
        if not pod_name:
            return {}
        completed = subprocess.run(
            [self.settings.kubectl, "get", "pod", pod_name, "-n", self.settings.namespace, "-o", "json"],
            text=True,
            capture_output=True,
            check=False,
            timeout=KUBECTL_TIMEOUT_SECONDS,
        )
        if completed.returncode != 0:
            return {"missing": True, "error": completed.stderr.strip() or completed.stdout.strip()}
        return json.loads(completed.stdout)

    def logs(self, pod_name: str, tail: int = 100) -> str:
        if not pod_name:
            return ""
        completed = subprocess.run(
            [self.settings.kubectl, "logs", pod_name, "-n", self.settings.namespace, "--tail", str(tail)],
            text=True,
            capture_output=True,
            check=False,
            timeout=KUBECTL_TIMEOUT_SECONDS,
        )
        return completed.stdout if completed.returncode == 0 else completed.stderr

    def exec_task(self, pod_name: str, command: str) -> tuple[int, str]:
        if not pod_name:
            return 1, "pod name is empty"
        completed = subprocess.run(
            [self.settings.kubectl, "exec", pod_name, "-n", self.settings.namespace, "-c", "codex-cli", "--", "sh", "-lc", command],
            text=True,
            capture_output=True,
            check=False,
            timeout=KUBECTL_TIMEOUT_SECONDS,
        )
        output = completed.stdout if completed.returncode == 0 else completed.stderr or completed.stdout
        return completed.returncode, output

    def read_pod_traffic(self, pod_name: str) -> tuple[int, int] | None:
        code, output = self.exec_task(pod_name, "cat /proc/net/dev")
        if code != 0:
            return None
        return parse_proc_net_dev(output)


def manifest_json(task: Task, settings: Settings) -> str:
    return json.dumps(build_pod_manifest(task, settings), ensure_ascii=False, indent=2)
