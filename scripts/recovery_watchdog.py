from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.session_policy import detect_stale_goal, detect_text_anomaly

API = "http://127.0.0.1:18084"
NAMESPACE = "codex-tasks"
SERVICE = "svc/codex-control-plane-dev"
LOG_DIR = ROOT / "data"
ACTIVE = {"pending", "queued", "running", "waiting_recovery"}
API_FAILURES = 0
RECOVERABLE_SIGNAL_COUNTS: dict[str, int] = {}
RECOVERABLE_SIGNAL_THRESHOLD = 2
QUIET_RESUME_TIMEOUT_SECONDS = 300
QUIET_RESUME_STALE_AFTER_RESTARTS = 3
QUIET_RESUME_BOOTSTRAP_RE = re.compile(r"^/goal\s+resume$|^warning:\s*heads up:\s*long threads and multiple compactions", re.I)


def log(message: str) -> None:
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    line = f"{timestamp} {message}"
    print(line, flush=True)
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with (LOG_DIR / "recovery_watchdog.log").open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass


def http_json(path: str, method: str = "GET", payload: dict | None = None, timeout: int = 15) -> dict:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = Request(API + path, data=data, method=method, headers={"Content-Type": "application/json"})
    with urlopen(req, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def fresh_api_ok() -> bool:
    try:
        probe = http_json("/api/auth-probe", "POST", {"model": "gpt-5.6-luna"}, timeout=50)
    except Exception:
        return False
    return bool((probe.get("auth") or {}).get("ok"))


def record_api_probe(api_ok: bool) -> int:
    global API_FAILURES
    previous_failures = API_FAILURES
    API_FAILURES = 0 if api_ok else API_FAILURES + 1
    if api_ok and previous_failures:
        log(f"api probe recovered after {previous_failures} failed heartbeat(s)")
    return API_FAILURES


def ensure_port_forward() -> None:
    try:
        http_json("/api/config", timeout=3)
        return
    except Exception:
        pass
    log("port-forward unavailable; starting kubectl port-forward")
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    port_forward_log = (LOG_DIR / "watchdog-port-forward.log").open("ab")
    subprocess.Popen(
        ["kubectl", "port-forward", "-n", NAMESPACE, SERVICE, "18084:8080"],
        stdout=port_forward_log,
        stderr=port_forward_log,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    time.sleep(3)


def safe_post_settings() -> None:
    payload = {
        "use_external_codex_config": True,
        "external_codex_path": "/home/YOUR_USER/.codex",
        "codex_mount_path": "/root/.codex",
        "auto_recover_enabled": True,
        "recovery_beast_mode": False,
        "recovery_max_window": 4,
        "recovery_confirm_seconds": 20,
        "recovery_backoff_seconds": 90,
        "recover_delay_seconds": 90,
        "api_probe_interval": "1m",
        "default_command": "codex exec --sandbox danger-full-access --skip-git-repo-check",
        "default_model": "gpt-5.6-luna",
    }
    http_json("/api/settings", "POST", payload, timeout=10)


def delete_pod(name: str) -> None:
    if not name:
        return
    log(f"deleting pod {name}")
    subprocess.run(
        ["kubectl", "delete", "pod", name, "-n", NAMESPACE, "--grace-period=0", "--force", "--wait=false"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=20,
    )


def pod_logs(name: str) -> str:
    if not name:
        return ""
    completed = subprocess.run(
        ["kubectl", "logs", name, "-n", NAMESPACE, "--tail=120"],
        text=True,
        capture_output=True,
        timeout=20,
    )
    return (completed.stdout or "") + "\n" + (completed.stderr or "")


def has_recoverable_signal(text: str) -> bool:
    return detect_text_anomaly(text) is not None


def has_stale_goal_signal(text: str) -> bool:
    return detect_stale_goal(text)


def is_stale_goal_task(task: dict) -> bool:
    runtime = (task.get("metadata") or {}).get("runtime") or {}
    text = " ".join(
        str(value or "")
        for value in (
            runtime.get("last_cli_output"),
            task.get("last_error_message"),
            task.get("last_error_code"),
        )
    )
    return detect_stale_goal(text)


def project_key(title: str) -> str | None:
    match = re.match(r"^(项目\d+)-", title)
    return match.group(1) if match else None


def is_quiet_resume_task(task: dict, now: float | None = None) -> bool:
    runtime = (task.get("metadata") or {}).get("runtime") or {}
    if not QUIET_RESUME_BOOTSTRAP_RE.search(str(runtime.get("last_cli_output") or "").strip()):
        return False
    if int(runtime.get("restart_count") or 0) <= 0:
        return False
    now = time.time() if now is None else now
    last_output_at = float(runtime.get("last_cli_output_at") or 0)
    if last_output_at <= 0:
        last_output_at = float(runtime.get("restarted_at") or runtime.get("started_at") or 0)
    if last_output_at <= 0:
        return False
    return now - last_output_at >= QUIET_RESUME_TIMEOUT_SECONDS


def quiet_resume_restart_count(task: dict) -> int:
    runtime = (task.get("metadata") or {}).get("runtime") or {}
    return int(runtime.get("restart_count") or 0)


def is_exhausted_quiet_resume_task(task: dict) -> bool:
    runtime = (task.get("metadata") or {}).get("runtime") or {}
    if not QUIET_RESUME_BOOTSTRAP_RE.search(str(runtime.get("last_cli_output") or "").strip()):
        return False
    return quiet_resume_restart_count(task) >= QUIET_RESUME_STALE_AFTER_RESTARTS


def stop_task(task_id: str, title: str) -> None:
    try:
        http_json(f"/api/tasks/{task_id}/stop", "POST", {"reason": "stale_goal"}, timeout=20)
        log(f"stopped stale goal task {title}")
    except Exception as exc:
        log(f"failed to stop stale goal task {title}: {type(exc).__name__}: {exc}")


def project_prompts() -> dict[str, tuple[str, str]]:
    text = (ROOT / "list").read_text(encoding="utf-8", errors="replace")
    result: dict[str, tuple[str, str]] = {}
    current: tuple[str, str] | None = None
    for raw in text.splitlines():
        line = raw.strip()
        match = re.match(r"^(项目\d+)-(.+)-https://", line)
        if match:
            current = (match.group(1), match.group(2))
            continue
        if current and line.startswith("提示词："):
            result[current[0]] = (current[1], line.removeprefix("提示词：").strip())
            current = None
    return result


def task_workspace(task: dict) -> str:
    workspace = (task.get("metadata") or {}).get("workspace") or {}
    return str(workspace.get("control_dir") or workspace.get("project_dir") or "")


def continuous_create_budget(tasks: list[dict], scheduler: dict) -> int:
    cwnd = int(float(scheduler.get("cwnd") or 1))
    max_window = int(float(scheduler.get("max_window") or cwnd or 1))
    target = max(1, min(cwnd, max_window))
    active_projects = {
        key
        for task in tasks
        if str(task.get("status")) in ACTIVE
        if (key := project_key(str(task.get("title") or "")))
        and not is_stale_goal_task(task)
        and not is_exhausted_quiet_resume_task(task)
    }
    return max(0, target - len(active_projects))


def create_missing_continuous_tasks(tasks: list[dict], scheduler: dict) -> None:
    prompts = project_prompts()
    create_budget = continuous_create_budget(tasks, scheduler)
    if create_budget <= 0:
        return
    created = 0
    for project_id, (name, prompt) in prompts.items():
        if created >= create_budget:
            break
        prefix = f"{project_id}-"
        for task in tasks:
            if str(task.get("title") or "").startswith(prefix) and str(task.get("status")) in ACTIVE and (is_stale_goal_task(task) or is_exhausted_quiet_resume_task(task)):
                stop_task(str(task.get("id") or ""), str(task.get("title") or ""))
        active = [
            task
            for task in tasks
            if str(task.get("title") or "").startswith(prefix) and str(task.get("status")) in ACTIVE
            and not is_stale_goal_task(task)
            and not is_exhausted_quiet_resume_task(task)
        ]
        if active:
            continue
        payload = {
            "title": f"{project_id}-{name}-watchdog-{time.strftime('%H%M%S')}",
            "prompt": prompt,
            "model": "gpt-5.6-luna",
            "managed": True,
            "auto_restart": True,
            "workspace": {"project_dir": f"/app/codex/{name}", "auto_create": False},
            "network": {},
            "node": {},
            "cpu_limit": "1000m",
            "memory_limit": "1Gi",
            "resume_command": "/goal resume",
            "codex_config": {"enabled": True, "source_path": "/home/YOUR_USER/.codex", "mount_path": "/root/.codex"},
        }
        try:
            http_json("/api/tasks", "POST", payload, timeout=30)
            log(f"created continuous task {payload['title']}")
            created += 1
        except Exception:
            log(f"failed to create continuous task {payload['title']}")
            pass


def reconcile_once() -> None:
    global API_FAILURES
    ensure_port_forward()
    safe_post_settings()
    scheduler = http_json("/api/recovery-scheduler", timeout=15)
    auth = scheduler.get("auth") or {}
    tasks = http_json("/api/tasks?limit=500", timeout=15).get("tasks", [])
    api_ok = bool(auth.get("ok"))
    if not api_ok:
        api_ok = fresh_api_ok()
    api_failures = record_api_probe(api_ok)
    log(
        "heartbeat "
        f"api_ok={api_ok} "
        f"api_failures={api_failures} "
        f"scheduler={scheduler.get('scheduler', {}).get('state')} "
        f"running={sum(1 for task in tasks if task.get('status') == 'running')} "
        f"waiting={sum(1 for task in tasks if task.get('status') == 'waiting_recovery')}"
    )

    for task in tasks:
        title = str(task.get("title") or "")
        if not title.startswith("项目") or task.get("status") != "running":
            continue
        pod_name = str(task.get("pod_name") or "")
        if not pod_name:
            continue
        if is_quiet_resume_task(task):
            if quiet_resume_restart_count(task) >= QUIET_RESUME_STALE_AFTER_RESTARTS:
                log(f"quiet resume exhausted; replacing stale task {title}")
                stop_task(str(task.get("id") or ""), title)
                continue
            log(f"quiet resume timeout; recycling pod {pod_name} for {title}")
            delete_pod(pod_name)
            continue
        if not api_ok:
            log(f"api probe failed {API_FAILURES} time(s); keeping running pod {pod_name} for {title}")
            continue
        logs = pod_logs(pod_name)
        if has_stale_goal_signal(logs):
            log(f"stale goal signal in logs; stopping pod {pod_name} for {title}")
            stop_task(str(task.get("id") or ""), title)
            continue
        if has_recoverable_signal(logs):
            signal_key = f"{task.get('id')}:{pod_name}"
            RECOVERABLE_SIGNAL_COUNTS[signal_key] = RECOVERABLE_SIGNAL_COUNTS.get(signal_key, 0) + 1
            if RECOVERABLE_SIGNAL_COUNTS[signal_key] < RECOVERABLE_SIGNAL_THRESHOLD:
                log(f"recoverable signal seen once; keeping pod {pod_name} for {title}")
                continue
            log(f"recoverable signal in logs; recycling pod {pod_name} for {title}")
            delete_pod(pod_name)
            RECOVERABLE_SIGNAL_COUNTS.pop(signal_key, None)
            continue
        RECOVERABLE_SIGNAL_COUNTS.pop(f"{task.get('id')}:{pod_name}", None)

    if api_ok:
        create_missing_continuous_tasks(tasks, scheduler.get("scheduler") or {})


def main() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    while True:
        try:
            reconcile_once()
        except (HTTPError, URLError, TimeoutError, subprocess.SubprocessError, OSError, json.JSONDecodeError):
            log("watchdog transient error; ensuring port-forward and retrying")
            ensure_port_forward()
        except Exception as exc:
            log(f"watchdog unexpected error: {type(exc).__name__}: {exc}")
        time.sleep(60)


if __name__ == "__main__":
    main()
