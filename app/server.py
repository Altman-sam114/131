"""HTTP API and static WebUI server."""

from __future__ import annotations

import json
import hashlib
import ipaddress
import logging
import mimetypes
import os
import platform
from .workbench import build_workbench, conversation_key, control_policy, has_goal_command, resumable_session
from .terminal_runtime import windows_terminal_available
import getpass
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import tomllib
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .platform_compat import attach_windows_shutdown_job, join_command, project_identity, project_label
from .config import Settings, load_settings
from .database import PlatformDatabase
from .codex_history import CodexHistory
from .storage import StorageManager
from .automations import AutomationStore, normalize as normalize_automation, number as automation_number, next_occurrence, ACTIVE as AUTOMATION_ACTIVE
from .kubernetes import recovery_command
from .mac_worker import MacWorkerError
from .models import TaskNotFound
from .runner import TaskManager, local_mac_codex_command, mapped_model, windows_command_line
from .state import TaskStore
from .orchestration_api import initialize as initialize_workflow, handle as workflow_api, catalog_context, catalog_snapshot
from .orchestration.models import WorkflowError

ROOT = Path(__file__).resolve().parent.parent
WEB_ROOT = ROOT / "web"
SETTINGS_LOCK = threading.RLock()

DEFAULT_UI_SETTINGS = {
    "statistics_enabled": True,
    "audit_enabled": True,
    "use_external_codex_config": False,
    "external_codex_path": "",
    "codex_mount_path": "/root/.codex",
    "default_command": "",
    "default_model": "gpt-5.6-luna",
    "default_reasoning_effort": "high",
    "default_fast_mode": False,
    "default_project_root": "",
    "auto_create_project_dir": True,
    "api_key_monitor_enabled": True,
    "api_probe_interval": "5m",
    "api_probe_model": "gpt-5.6-luna",
    "local_mac_execution_mode": "normal",
    "auto_recover_enabled": True,
    "recovery_beast_mode": False,
    "recover_delay_seconds": 60,
    "recovery_max_window": 16,
    "recovery_confirm_seconds": 20,
    "recovery_backoff_seconds": 60,
    "session_stall_timeout_seconds": 300,
    "local_docker_mode": True,
    "throughput_scheduler_enabled": True,
    "throughput_max_concurrent": 8,
    "throughput_min_concurrent": 1,
    "throughput_beast_mode": False,
    "throughput_probe_interval": 5,
    "local_keep_one_running": True,
    "stats_window": "5m",
    "users_enabled": True,
    "current_user": "admin",
    "current_role": "admin",
    "user_workspace_root": "",
    "users": [
        {"name": "admin", "role": "admin", "group": "platform"},
        {"name": "developer", "role": "user", "group": "default"},
    ],
}

DEFAULT_GROUPS = [
    {"name": "platform", "description": "Platform administrators", "workspace_root": "", "max_concurrent_tasks": 16},
    {"name": "default", "description": "Default developer group", "workspace_root": "", "max_concurrent_tasks": 4},
]
DEFAULT_ALERT_RULES = [
    {"name": "Rate limit tasks", "metric": "tasks.rate_limited", "operator": ">", "threshold": 0, "severity": "critical", "enabled": True},
    {"name": "Waiting recovery backlog", "metric": "tasks.waiting_recovery", "operator": ">", "threshold": 0, "severity": "warning", "enabled": True},
    {"name": "Low root disk free", "metric": "disk.root.free_ratio", "operator": "<", "threshold": 0.15, "severity": "warning", "enabled": True},
]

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
RECOVERABLE_HTTP_STATUSES = {401, 408, 429, 500, 502, 503, 504}
GROUP_BLOCKING_TASK_STATUSES = {"pending", "queued", "running", "waiting_recovery"}
CONTROL_CODEX_HOME = Path(os.environ.get("CODEX_CONTROL_CODEX_HOME", "/root/.codex"))
LEGACY_DEFAULT_COMMANDS = {"", "codex --disable plugin_sharing", "codex exec --sandbox workspace-write --skip-git-repo-check"}
QUIET_RESUME_BOOTSTRAP_RE = re.compile(r"^/goal\s+resume$|^warning:\s*heads up:\s*long threads and multiple compactions", re.I)


def ui_interval_from_seconds(seconds: int | float) -> str:
    minutes = max(1, round(float(seconds or 300) / 60))
    if minutes in {1, 5, 15, 30}:
        return f"{minutes}m"
    return "5m"


def ui_model_alias(model: str) -> str:
    normalized = str(model or "").strip()
    for alias, full_name in MODEL_NAME_MAP.items():
        if normalized in {alias, full_name}:
            return alias
    return normalized or "gpt-5.6-luna"


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class ControlPlane:
    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or load_settings()
        self.store = TaskStore(self.settings.tasks_file)
        self.manager = TaskManager(self.settings, self.store)
        self.ui_settings = load_ui_settings(self.settings)
        self.manager._throughput_sched.set_max_concurrent(int(self.ui_settings["throughput_max_concurrent"]))
        self.local_folder_grants: set[Path] = set()
        self.mac_worker_upgrade_required = False
        self.manager._session_policy.stall_timeout_seconds = max(1.0, float(self.ui_settings.get("session_stall_timeout_seconds") or 300))
        if self.settings.mode == "local-win":
            self.manager._throughput_sched.set_beast_mode(True)
        self.platform_db = PlatformDatabase(self.settings.settings_file.parent / "platform.db")
        self.codex_history = CodexHistory(self.platform_db, os.environ.get("CODEX_HISTORY_HOME", str(Path.home() / ".codex")))
        self.storage = StorageManager()
        self._automation_retry_at = {}
        self._automation_tick_at = 0.0
        initialize_workflow(self)
        self.automations = AutomationStore(self.settings.settings_file.parent / 'automations.db')
        self._interrupt_automations('automation_service_restarted')
        self.automations.hold_existing()
        self.manager.start_existing_watchers()
        self.platform_db.seed_users(self.ui_settings.get("users") if isinstance(self.ui_settings.get("users"), list) else DEFAULT_UI_SETTINGS["users"])
        self.platform_db.seed_groups(DEFAULT_GROUPS)
        self.platform_db.seed_alert_rules(DEFAULT_ALERT_RULES)
        self.ui_settings["users"] = self.platform_db.list_users()
        self.auth_probe_status = codex_auth_status(self, run_probe=False)
        self._stats_samples: list[dict] = []
        self._last_stats_sample_at = 0.0
        self.recovery_scheduler = {
            "enabled": True,
            "state": "idle",
            "cwnd": 1.0,
            "ssthresh": 4.0,
            "max_window": int(self.ui_settings.get("recovery_max_window") or 16),
            "last_batch_size": 0,
            "pending_confirmation": False,
            "last_batch_task_ids": [],
            "last_batch_at": 0.0,
            "last_error_seen_at": self._latest_recoverable_signal_at(),
            "last_probe_at": 0.0,
            "last_probe_ok": bool(self.auth_probe_status.get("ok")),
            "pause_until": 0.0,
            "started_total": 0,
            "last_reason": "",
            "last_congestion_at": 0.0,
        }
        if self.settings.mode == "local-win":
            beast_window = float(self.recovery_scheduler["max_window"])
            self.recovery_scheduler.update({
                "state": "beast_ready",
                "cwnd": beast_window,
                "ssthresh": beast_window,
                "last_probe_ok": True,
                "last_reason": "local_win_beast",
            })
        self._scheduler_stop = threading.Event()
        self._next_api_probe_at = 0.0
        self._throughput_stop = threading.Event()
        self._start_throughput_scheduler()
        self._start_recovery_scheduler()
        self._schedule_thread = threading.Thread(target=self._schedule_loop, daemon=True)
        self._schedule_thread.start()

    def close(self):
        self._scheduler_stop.set()
        self._throughput_stop.set()
        self.manager._session_health_stop.set()
        self._schedule_thread.join()
        try:
            self._interrupt_automations('automation_service_stopped')
            self.store.flush()
        finally:
            self.workflow.close()

    def _interrupt_automations(self, reason):
        with self.automations.lock, self.manager._admission_lock:
            for task in self.store.project_tasks():
                if task['status'] in AUTOMATION_ACTIVE and task['metadata'].get('automation_id'):
                    self.automations.interrupt(task, time.time())
                    self.manager.stop_task(task['id'], reason=reason)

    def _schedule_loop(self):
        while not self._scheduler_stop.wait(1):
            try:
                self._schedule_tick()
            except Exception as exc:
                # Test/temporary workspaces can disappear during teardown. Do
                # not keep logging a SQLite open error after their data root is
                # gone; a normal service keeps the scheduler alive for retries.
                if self._scheduler_stop.is_set() or (not self.automations.path.parent.exists() and type(exc).__name__ == "OperationalError"):
                    break
                logging.exception("Schedule tick failed")

    def _schedule_tick(self, now=None):
        now = time.time() if now is None else now
        self.workflow.tick(now)
        for item in self.store.project_tasks():
            if item.get('metadata', {}).get('controller_owner') in {'project_orchestrator', 'legacy_history'}:
                continue
            if item['status'] not in {'pending','queued','running','waiting_recovery'}:
                continue
            metadata = item.get('metadata') or {}
            deadlines = [float(v) for v in (metadata.get('stop_at'), (metadata.get('runtime') or {}).get('deadline_at')) if v]
            if deadlines and now >= min(deadlines):
                self.manager.stop_task(item['id'], reason='schedule_deadline')
            elif item['status'] == 'pending' and metadata.get('launch_mode') == 'scheduled' and float(metadata.get('start_at') or 0) <= now:
                try:
                    owner = metadata.get('user') or {}
                    with self.manager._admission_lock:
                        if owner.get('role') != 'admin':
                            maximum = int(group_policy(self,owner.get('group','default')).get('max_concurrent_tasks') or 1)
                            running = sum(t['status'] in {'running','queued'} and task_owner(t) == owner.get('name') for t in self.store.project_tasks())
                            if running >= maximum:
                                raise ValueError('等待用户并发额度')
                        self.manager.start_task(item['id'])
                except (ValueError, ApiError) as exc:
                    # Capacity may be temporarily exhausted; retry on the next tick.
                    if (metadata.get('runtime') or {}).get('schedule_wait') != str(exc):
                        self.store.patch_task(item['id'], metadata={'runtime': {'schedule_wait': str(exc)}})
        self.automations.tick(self._dispatch_automation, now)
        self._automation_tick_at = time.time()

    def _cancel_unstarted_automation(self, ident):
        with self.manager._admission_lock:
            for task in self.store.project_tasks():
                if task['status'] == 'pending' and task.get('metadata', {}).get('automation_id') == ident:
                    self.manager.stop_task(task['id'], reason='automation_edited')

    def _cancel_automations(self, owner, ids=None):
        with self.automations.lock, self.manager._admission_lock:
            selected = {plan['id'] for plan in self.automations.list(owner)}
            if ids is not None:
                selected.intersection_update(ids)
            stopped = 0
            for task in self.store.project_tasks():
                if task['status'] in AUTOMATION_ACTIVE and task['metadata'].get('automation_id') in selected:
                    result = self.manager.stop_task(task['id'], reason='automation_canceled')
                    stopped += result.status == 'canceled'
            return {'canceled': len(self.automations.cancel(owner, selected)), 'stopped': stopped}

    def _automation_roots(self):
        roots = set(self.local_folder_grants)
        if self.settings.mode in {'simulator', 'local-win'}:
            roots.add(self.settings.workspace_root)
        return roots

    def _automation_workspace(self, spec):
        if self.settings.mode not in {'local', 'local-mac', 'local-win', 'simulator'} or (self.settings.mode == 'local' and self.settings.docker_mode_enabled):
            raise ValueError('自动任务启动器需要本机 CLI 模式，或模拟预览模式')
        _, folder = resolve_local_folder(self.settings, spec['project_dir'], self._automation_roots())
        return {'project_dir': str(folder), 'control_dir': str(folder), 'exists': True, 'auto_create': False}

    def _dispatch_automation(self, spec, run):
        now = time.time()
        if self._automation_retry_at.get(run['id'], 0) > now:
            return
        with self.manager._admission_lock:
            tasks = self.store.project_tasks()
            existing = next((t for t in tasks if t.get('metadata', {}).get('automation_run_id') == run['id']), None)
            if existing and existing['status'] != 'pending':
                self.automations.finish(run['id'], 'submitted', existing['id'], run.get('message', ''))
                self._automation_retry_at.pop(run['id'], None)
                return
            try:
                owner = next((u for u in self.platform_db.list_users() if u['name'] == spec['owner']), None)
                if not owner or owner.get('role') != 'admin':
                    raise ValueError('计划所有者已不存在或不再具有管理员权限')
                workspace = self._automation_workspace(spec)
                if run['trigger'] == 'schedule' and spec.get('end_at') and now > spec['end_at']:
                    if existing:
                        self.manager.stop_task(existing['id'], reason='automation_end')
                    self.automations.finish(run['id'], 'skipped', existing['id'] if existing else None, '计划已到结束时间')
                    self._automation_retry_at.pop(run['id'], None)
                    return
                expires = run['trigger'] == 'schedule' and next_occurrence(spec, max(run['created_at'], run['scheduled_at']))
                if expires and now >= expires:
                    if existing:
                        self.manager.stop_task(existing['id'], reason='automation_overlap')
                    self.automations.finish(run['id'], 'skipped', existing['id'] if existing else None, '已到下一轮，跳过这一轮')
                    self._automation_retry_at.pop(run['id'], None)
                    return
                conflict = next((t for t in tasks if t['status'] in {'running', 'queued', 'waiting_recovery'}
                    and (not existing or t['id'] != existing['id'])
                    and (t.get('metadata', {}).get('automation_id') == spec['id']
                         or project_identity((t.get('metadata', {}).get('workspace') or {}).get('project_dir', '')) == project_identity(spec['project_dir']))), None)
                if conflict and (spec['avoid_overlap'] or spec['session_mode'] == 'continue'):
                    message = '等待同项目或同计划的任务结束'
                    if run.get('message') != message:
                        self.automations.finish(run['id'], 'claimed', existing['id'] if existing else run.get('task_id'), message)
                    self._automation_retry_at[run['id']] = now + 3
                    return
                capacity = self.manager.capacity_status()
                if capacity['available'] <= 0:
                    self.automations.finish(run['id'], 'claimed', existing['id'] if existing else run.get('task_id'), capacity['reason'])
                    self._automation_retry_at[run['id']] = now + 15
                    return
                if existing:
                    task = self.store.get_task(existing['id'])
                else:
                    context = catalog_context(self, owner['name'], {'canonical_workspace': workspace['control_dir']})
                    argv = [context.binary, 'exec', '--skip-git-repo-check']
                    if context.profile:
                        argv.extend(['--profile', context.profile])
                    for override in context.overrides:
                        argv.extend(['-c', override])
                    argv.append('-')
                    capabilities = {}
                    if spec.get('reasoning_effort'):
                        model = mapped_model(spec['model'])
                        catalog = self.catalog.get(context)
                        capabilities = next((row for row in catalog['models'] if model in (row['model'], row['id'])), {})
                    data = {**spec, 'workspace': workspace, 'user': owner, 'managed': True,
                        'command': join_command(argv, windows=self.settings.mode == 'local-win'),
                        'model_capabilities': capabilities,
                        'auto_restart': spec['auto_continue_goal'], 'workbench': True,
                        'launch_mode': 'draft', 'start_at': 0,
                        'automation_id': spec['id'], 'automation_run_id': run['id']}
                    if context.codex_home and self.settings.mode in {'local', 'local-win', 'local-mac'}:
                        data['network'] = {'env': {'CODEX_HOME': context.codex_home}}
                    if self.ui_settings.get('use_external_codex_config'):
                        data['codex_config'] = {'enabled': True, 'source_path': self.ui_settings.get('external_codex_path'),
                            'mount_path': self.ui_settings.get('codex_mount_path') or '/root/.codex'}
                    source_id = run.get('task_id') if run['trigger'] == 'recovery' else None
                    previous = []
                    if spec['session_mode'] == 'continue' and not source_id:
                        previous = sorted([t for t in tasks if t.get('metadata', {}).get('automation_id') == spec['id']
                            and t['status'] not in AUTOMATION_ACTIVE
                            and not t.get('metadata', {}).get('deleted_at')
                            and not t.get('metadata', {}).get('archived')
                            and project_identity((t.get('metadata', {}).get('workspace') or {}).get('project_dir', '')) == project_identity(spec['project_dir'])],
                            key=lambda t: (t['created_at'], t['id']), reverse=True)
                    source = next((t for t in tasks if t['id'] == source_id), None) if source_id else (previous[0] if previous else None)
                    if source:
                        session = resumable_session(self.store.get_task(source['id']))
                        if session:
                            data.update(command=recovery_command(data['command'], session, windows=self.settings.mode == 'local-win'),
                                conversation_id=conversation_key(source), continued_from_task_id=source['id'], continued_from_session_id=session)
                            if run['trigger'] == 'recovery':
                                data['prompt'] = spec['prompt'] + '\n\n服务关闭前这项任务被中断。请核对项目现状并继续完成原任务。'
                    task = self.manager.create_task_record(data)
                self.store.patch_task(task.id, metadata={'launch_mode': 'now'})
                self.manager.start_task(task.id)
                message = '已确认续跑' if run['trigger'] == 'recovery' else ('补跑一次' if now - run['scheduled_at'] > 300 else '')
                self.automations.finish(run['id'], 'submitted', task.id, message)
                self._automation_retry_at.pop(run['id'], None)
            except Exception as exc:
                # Keep the persisted task association even if startup failed. Never create a duplicate.
                record = next((t for t in self.store.project_tasks() if t.get('metadata', {}).get('automation_run_id') == run['id']), None)
                if record and record['status'] == 'pending':
                    self.manager.stop_task(record['id'], reason='automation_start_failed')
                self.automations.finish(run['id'], 'failed', record['id'] if record else None, str(exc))
                self._automation_retry_at.pop(run['id'], None)
                logging.exception('Automation dispatch failed: %s', spec['id'])

    def set_scheduler_mode(self, requested: str) -> str:
        mode = "beast" if str(requested).lower() == "beast" else "normal"
        if self.settings.mode == "local-win":
            mode = "beast"
        enabled = mode == "beast"
        self.ui_settings["local_mac_execution_mode"] = mode
        self.ui_settings["recovery_beast_mode"] = enabled
        self.ui_settings["throughput_beast_mode"] = enabled
        self.ui_settings = save_ui_settings(self.settings, self.ui_settings)
        self.manager._throughput_sched.set_beast_mode(enabled)
        max_window = float(self.recovery_scheduler.get("max_window") or 16)
        self.recovery_scheduler.update({
            "cwnd": max_window if enabled else 1.0,
            "ssthresh": max_window if enabled else min(4.0, max_window),
            "pause_until": 0.0,
            "pending_confirmation": False,
            "last_batch_task_ids": [],
            "state": "beast_ready" if enabled else "normal_ready",
            "last_reason": f"scheduler_mode_{mode}",
        })
        return mode

    def mac_worker_status(self) -> dict:
        status = dict(self.manager.mac_worker_status())
        if self.settings.mode != "local-mac":
            return status
        api_version = status.get("api_version")
        try:
            known_legacy = api_version is not None and int(api_version) < 2
        except (TypeError, ValueError):
            known_legacy = True
        status["upgrade_required"] = bool(self.mac_worker_upgrade_required or known_legacy)
        return status

    def upgrade_mac_worker(self) -> dict:
        if platform.system().lower() != "darwin":
            raise ApiError(HTTPStatus.CONFLICT, "Mac Worker upgrade requires macOS")
        installer = ROOT / "scripts" / "macos_install_worker.sh"
        if not installer.is_file():
            raise ApiError(HTTPStatus.NOT_FOUND, f"Mac Worker installer not found: {installer}")
        worker = self.mac_worker_status()
        worker_user = str(worker.get("worker_user") or "k8scodex-runner").strip()
        controller_user = os.environ.get("SUDO_USER") or os.environ.get("USER") or getpass.getuser()
        roots = local_folder_roots(self.settings)
        import_root = roots[0] if roots else Path.home() / "Desktop"
        command = " ".join(shlex.quote(value) for value in (str(installer), worker_user, controller_user, str(import_root)))
        apple_script = f"do shell script {json.dumps(command)} with administrator privileges"
        try:
            result = subprocess.run(["osascript", "-e", apple_script], capture_output=True, text=True, timeout=180)
        except subprocess.TimeoutExpired as exc:
            raise ApiError(HTTPStatus.GATEWAY_TIMEOUT, "Mac Worker upgrade timed out") from exc
        if result.returncode != 0:
            message = (result.stderr or result.stdout or "").strip()
            if "cancel" in message.lower() or "取消" in message:
                raise ApiError(HTTPStatus.CONFLICT, "Mac Worker upgrade canceled")
            raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, message or "Mac Worker upgrade failed")
        deadline = time.time() + 15
        while time.time() < deadline:
            self.mac_worker_upgrade_required = False
            status = self.mac_worker_status()
            if status.get("ok") and status.get("supports_dynamic_roots"):
                return {"worker": status, "updated": True}
            time.sleep(0.25)
        self.mac_worker_upgrade_required = True
        raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "Mac Worker was installed but did not become ready; check /Users/Shared/k8scodex/worker.err.log")

    def _start_throughput_scheduler(self) -> None:
        thread = threading.Thread(target=self._throughput_loop, daemon=True)
        thread.start()

    def _throughput_loop(self) -> None:
        while not self._throughput_stop.wait(max(1.0, float(self.ui_settings.get("throughput_probe_interval") or 5))):
            try:
                self._throughput_tick()
            except Exception:
                logging.exception("Throughput scheduler tick failed")

    def _throughput_tick(self) -> None:
        """Auto-scale local container and native worker tasks."""
        mode = getattr(self.settings, "mode", "")
        if mode not in {"local", "docker", "local-mac", "local-win"}:
            return
        if mode not in {"local-mac", "local-win"} and not self.ui_settings.get("local_docker_mode", True):
            return
        if not self.ui_settings.get("throughput_scheduler_enabled", True):
            return
        sched = self.manager._throughput_sched
        beast = self.settings.mode == "local-win" or bool(self.ui_settings.get("throughput_beast_mode", False))
        sched.set_beast_mode(beast)
        sched.set_max_concurrent(int(self.ui_settings.get("throughput_max_concurrent") or 8))
        sched.set_min_concurrent(int(self.ui_settings.get("throughput_min_concurrent") or 1))
        # gather running and waiting tasks
        tasks = self.store.list_tasks(limit=500)
        running = [t for t in tasks if t.get("status") in {"queued", "running"}]
        tasks = [t for t in tasks if t.get("metadata", {}).get("controller_owner") not in {"project_orchestrator", "legacy_history"}
                 and not t.get("metadata", {}).get("automation_id")]
        scalable_statuses = {"pending"} if mode in {"local-mac", "local-win"} else {"pending", "waiting_recovery"}
        running_count = len(running)
        # record throughput sample
        task_tokens = []
        for t in running:
            meta = t.get("metadata") if isinstance(t.get("metadata"), dict) else {}
            runtime = meta.get("runtime") if isinstance(meta.get("runtime"), dict) else {}
            task_tokens.append({"task_id": t.get("id"), "tokens": runtime.get("tokens", 0), "status": "running"})
        sched.record_sample(task_tokens)
        # Beast mode fills available capacity, but still respects its ceiling.
        if beast:
            slots = max(0, sched.max_concurrent - running_count)
            for t in tasks:
                if slots <= 0:
                    break
                if t.get("status") in scalable_statuses:
                    try:
                        self.manager.start_task(t["id"])
                        slots -= 1
                    except Exception:
                        pass
            sched.state = "beast_pushing"
            return
        if not sched.should_start_more(running_count) and time.time() < sched.pause_until:
            return
        # ensure at least one task always running
        if self.ui_settings.get("local_keep_one_running", True) and running_count == 0:
            for t in tasks:
                if t.get("status") in scalable_statuses:
                    try:
                        self.manager.start_task(t["id"])
                        sched.on_success()
                        return
                    except Exception:
                        continue
        # adaptive: decide add or pause
        action = sched.adapt_to_throughput()
        if action == "add" and running_count < sched.desired_concurrency:
            for t in tasks:
                if t.get("status") in scalable_statuses:
                    try:
                        self.manager.start_task(t["id"])
                        sched.on_success()
                        break
                    except Exception:
                        continue
        elif action == "pause":
            excess = sched.should_pause_some(running_count)
            if excess > 0:
                # pause the newest running tasks (send to waiting_recovery)
                for t in sorted([r for r in tasks if r.get('status') in {'queued', 'running'}], key=lambda x: x.get("updated_at", ""), reverse=True)[:excess]:
                    try:
                        self.manager.stop_task(t["id"], reason="throughput_pause")
                    except Exception:
                        pass

    def throughput_status(self) -> dict:
        """Return throughput scheduler status for WebUI display."""
        sched = self.manager._throughput_sched
        summary = sched.summary()
        summary["local_docker_mode"] = self.ui_settings.get("local_docker_mode", True)
        summary["throughput_scheduler_enabled"] = self.ui_settings.get("throughput_scheduler_enabled", True)
        summary["local_keep_one_running"] = self.ui_settings.get("local_keep_one_running", True)
        return summary

    def _start_recovery_scheduler(self) -> None:
        thread = threading.Thread(target=self._recovery_loop, daemon=True)
        thread.start()

    def _recovery_loop(self) -> None:
        while not self._scheduler_stop.wait(5):
            try:
                self._recovery_tick()
            except Exception as exc:
                scheduler = self.recovery_scheduler
                scheduler["state"] = "scheduler_error"
                scheduler["last_reason"] = f"{type(exc).__name__}: {exc}"
                scheduler["last_error_seen_at"] = time.time()
                scheduler["pending_confirmation"] = False
                scheduler["last_batch_task_ids"] = []
                backoff_seconds = self.ui_settings.get("recovery_backoff_seconds")
                backoff_seconds = int(60 if backoff_seconds in (None, "") else backoff_seconds)
                scheduler["pause_until"] = time.time() + min(60, max(0, backoff_seconds))

    def _recovery_tick(self) -> None:
        scheduler = self.recovery_scheduler
        scheduler["max_window"] = int(self.ui_settings.get("recovery_max_window") or 16)
        if not self.ui_settings.get("auto_recover_enabled", True):
            capacity = self.manager.capacity_status()['available']
            self._recover_waiting_project_window(capacity, set(), goal_turn_only=True)
            scheduler["state"] = "disabled"
            return
        now = time.time()
        beast_mode = self.settings.mode == "local-win" or bool(self.ui_settings.get("recovery_beast_mode"))
        mock_mac_worker = self.settings.mode == "local-mac" and bool(self.manager.mac_worker_status().get("mock"))
        if beast_mode:
            scheduler["pause_until"] = 0.0
            scheduler["last_probe_ok"] = True
        interval = parse_probe_interval_seconds(str(self.ui_settings.get("api_probe_interval") or "5m"))
        if beast_mode or mock_mac_worker or not self.ui_settings.get("api_key_monitor_enabled", True):
            scheduler["last_probe_ok"] = True
        elif now >= self._next_api_probe_at:
            self._next_api_probe_at = now + interval
            scheduler["last_probe_at"] = now
            self.auth_probe_status = codex_auth_status(self, run_probe=True, model=str(self.ui_settings.get("api_probe_model") or "gpt-5.6-luna"))
            scheduler["last_probe_ok"] = bool(self.auth_probe_status.get("ok"))
        waiting = [t for t in self.store.list_tasks(status="waiting_recovery", limit=500) if t.get("metadata", {}).get("controller_owner") not in {"project_orchestrator", "legacy_history"}]
        latest_signal = self._latest_recoverable_signal()
        latest_error_at = float(latest_signal.get("at") or 0)
        force_probe = False
        if latest_error_at > float(scheduler.get("last_error_seen_at") or 0):
            reason = str(latest_signal.get("reason") or "recoverable_error")
            self._recovery_backoff(reason, latest_error_at)
            force_probe = True
        if force_probe and self.ui_settings.get("api_key_monitor_enabled", True) and not mock_mac_worker:
            scheduler["last_probe_at"] = now
            self.auth_probe_status = codex_auth_status(self, run_probe=True, model=str(self.ui_settings.get("api_probe_model") or "gpt-5.6-luna"))
            scheduler["last_probe_ok"] = bool(self.auth_probe_status.get("ok"))
        if now < float(scheduler.get("pause_until") or 0):
            scheduler["state"] = "backoff"
            return
        if self.ui_settings.get("api_key_monitor_enabled", True) and not mock_mac_worker and not scheduler.get("last_probe_ok"):
            scheduler["state"] = "no_api"
            return
        if scheduler.get("pending_confirmation"):
            failed, fail_reason = self._recovery_batch_failed()
            if failed:
                if beast_mode and not self._is_congestion_reason(fail_reason):
                    scheduler["pending_confirmation"] = False
                    scheduler["last_batch_task_ids"] = []
                    scheduler["last_reason"] = fail_reason
                else:
                    self._recovery_backoff(fail_reason, now)
                    return
            confirm_seconds = int(self.ui_settings.get("recovery_confirm_seconds") or 20)
            if not beast_mode and now - float(scheduler.get("last_batch_at") or 0) < confirm_seconds and not self._recovery_batch_resolved_without_wait():
                scheduler["state"] = "confirming"
                return
            confirmed, reason = self._recovery_batch_confirmed()
            if not confirmed:
                if beast_mode and not self._is_congestion_reason(reason):
                    scheduler["pending_confirmation"] = False
                    scheduler["last_batch_task_ids"] = []
                    scheduler["last_reason"] = reason
                else:
                    self._recovery_backoff(reason, now)
                    return
            else:
                self._recovery_increase(now)
            scheduler["pending_confirmation"] = False
        if not waiting:
            scheduler["state"] = "beast_idle" if beast_mode else "idle" if scheduler.get("last_probe_ok") else "no_api"
            return
        self._recover_one_window(now)

    def _recover_one_window(self, now: float | None = None) -> list:
        now = time.time() if now is None else now
        scheduler = self.recovery_scheduler
        if self.ui_settings.get("recovery_beast_mode"):
            batch_limit = max(1, int(scheduler.get("max_window") or 16))
            scheduler["cwnd"] = float(batch_limit)
        else:
            batch_limit = max(1, min(int(scheduler.get("cwnd") or 1), int(scheduler.get("max_window") or 16)))
        active = self._active_recovery_tasks()
        active_projects = {key for task in active if (key := self._project_key(str(task.get("title") or "")))}
        available = max(0, batch_limit - len(active))
        if available <= 0:
            if active:
                scheduler["state"] = "confirming"
                scheduler["last_batch_size"] = len(active)
                scheduler["last_batch_task_ids"] = [task["id"] for task in active]
                scheduler["pending_confirmation"] = True
                scheduler["last_batch_at"] = now
            else:
                scheduler["state"] = "capacity_full"
            return []
        recovered = self._recover_waiting_project_window(available, active_projects)
        if recovered:
            scheduler["state"] = "probing_capacity"
            scheduler["last_batch_size"] = len(recovered)
            scheduler["last_batch_task_ids"] = [task.id for task in recovered]
            scheduler["pending_confirmation"] = True
            scheduler["last_batch_at"] = now
            scheduler["started_total"] = int(scheduler.get("started_total") or 0) + len(recovered)
        else:
            waiting = self.store.list_tasks(status="waiting_recovery", limit=1)
            scheduler["state"] = "waiting_due" if waiting else ("idle" if scheduler.get("last_probe_ok") else "no_api")
        return recovered

    @staticmethod
    def _project_key(title: str) -> str | None:
        match = re.match(r"^(项目\d+)-", title)
        return match.group(1) if match else None

    def _active_recovery_tasks(self) -> list[dict]:
        active = []
        for task in self.store.list_tasks(limit=500):
            if task.get("status") not in {"pending", "queued", "running"}:
                continue
            metadata = task.get("metadata") if isinstance(task.get("metadata"), dict) else {}
            if not bool(metadata.get("auto_restart", True)):
                continue
            runtime = metadata.get("runtime") if isinstance(metadata.get("runtime"), dict) else {}
            title = str(task.get("title") or "")
            if self._project_key(title) or int(runtime.get("restart_count") or 0) > 0 or runtime.get("recovery_restarting"):
                active.append(task)
        return active

    def _running_recovery_tasks(self) -> list[dict]:
        running = []
        for task in self.store.list_tasks(status="running", limit=500):
            metadata = task.get("metadata") if isinstance(task.get("metadata"), dict) else {}
            if not bool(metadata.get("auto_restart", True)):
                continue
            title = str(task.get("title") or "")
            if title.startswith("项目"):
                running.append(task)
        return running

    def _recover_waiting_project_window(self, available: int, active_projects: set[str], *, goal_turn_only: bool = False) -> list:
        recovered = []
        seen_projects = set(active_projects)
        limit = self.settings.max_restart_attempts
        ignore_delay = bool(self.ui_settings.get("recovery_beast_mode"))
        now = time.time()
        for item in self.store.list_tasks(status="waiting_recovery", limit=500):
            if len(recovered) >= max(0, available):
                break
            project = self._project_key(str(item.get("title") or ""))
            if project and project in seen_projects:
                continue
            metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
            if not bool(metadata.get("auto_restart", True)):
                continue
            runtime = metadata.get("runtime") if isinstance(metadata.get("runtime"), dict) else {}
            if goal_turn_only and not (runtime.get("goal_continuation_pending") and metadata.get("auto_continue_goal")):
                continue
            task_limit = int(metadata.get("max_restart_attempts", limit))
            if not runtime.get("goal_continuation_pending") and task_limit > 0 and int(runtime.get("error_retry_count", runtime.get("restart_count", 0)) or 0) >= task_limit:
                self.store.patch_task(item["id"], metadata={"runtime": {"waiting_recovery":False,"recovery_exhausted":True,"finished_at":now}})
                self.store.transition_task(item["id"], "failed", message="recoverable error retry limit reached")
                continue
            if (not ignore_delay or metadata.get("workbench")) and float(runtime.get("next_retry_at") or 0) > now:
                continue
            try:
                recovered.append(self.manager.start_task(str(item["id"])))
            except Exception:
                continue
            if project:
                seen_projects.add(project)
        return recovered

    def _recovery_batch_resolved_without_wait(self) -> bool:
        scheduler = self.recovery_scheduler
        batch_at = float(scheduler.get("last_batch_at") or 0)
        task_ids = scheduler.get("last_batch_task_ids")
        if not isinstance(task_ids, list) or not task_ids:
            return False
        resolved = False
        for task_id in task_ids:
            try:
                task = self.store.get_task(str(task_id))
            except TaskNotFound:
                return False
            runtime = task.metadata.get("runtime") if isinstance(task.metadata.get("runtime"), dict) else {}
            if task.status == "canceled" and runtime.get("cancel_reason") == "stale_goal":
                resolved = True
                continue
            if task.status == "waiting_recovery" and float(runtime.get("last_goal_turn_completed_at") or 0) > batch_at:
                resolved = True
                continue
            return False
        return resolved

    def _recovery_batch_failed(self) -> tuple[bool, str]:
        scheduler = self.recovery_scheduler
        batch_at = float(scheduler.get("last_batch_at") or 0)
        task_ids = scheduler.get("last_batch_task_ids")
        if not isinstance(task_ids, list) or not task_ids:
            return False, "no_batch_tasks"
        for task_id in task_ids:
            try:
                task = self.store.get_task(str(task_id))
            except TaskNotFound:
                return True, "batch_task_missing"
            runtime = task.metadata.get("runtime") if isinstance(task.metadata.get("runtime"), dict) else {}
            if task.status == "canceled" and runtime.get("cancel_reason") == "stale_goal":
                continue
            if self._quiet_resume_expired(runtime):
                return True, "batch_quiet_resume"
            if float(runtime.get("last_recoverable_at") or 0) > batch_at:
                return True, self._recoverable_reason(task, "batch_recoverable_error")
            if task.status == "waiting_recovery" and float(runtime.get("last_goal_turn_completed_at") or 0) > batch_at:
                continue
            if task.status in {"waiting_recovery", "failed", "canceled"}:
                return True, f"batch_task_{task.status}"
        return False, "batch_still_pending"

    def _recovery_batch_confirmed(self) -> tuple[bool, str]:
        scheduler = self.recovery_scheduler
        batch_at = float(scheduler.get("last_batch_at") or 0)
        task_ids = scheduler.get("last_batch_task_ids")
        if not isinstance(task_ids, list) or not task_ids:
            return True, "no_batch_tasks"
        for task_id in task_ids:
            try:
                task = self.store.get_task(str(task_id))
            except TaskNotFound:
                return False, "batch_task_missing"
            runtime = task.metadata.get("runtime") if isinstance(task.metadata.get("runtime"), dict) else {}
            if task.status == "canceled" and runtime.get("cancel_reason") == "stale_goal":
                continue
            if self._quiet_resume_expired(runtime):
                return False, "batch_quiet_resume"
            if float(runtime.get("last_recoverable_at") or 0) > batch_at:
                return False, self._recoverable_reason(task, "batch_recoverable_error")
            if task.status == "waiting_recovery" and float(runtime.get("last_goal_turn_completed_at") or 0) > batch_at:
                continue
            if task.status in {"waiting_recovery", "failed", "canceled"}:
                return False, f"batch_task_{task.status}"
            if task.status != "running":
                return False, f"batch_task_not_running_{task.status}"
            if getattr(self.settings, "mode", "") == "kubectl":
                heartbeat_at = float(runtime.get("last_heartbeat") or 0)
                pod_phase = str(runtime.get("pod_phase") or "")
                if heartbeat_at <= batch_at or pod_phase != "Running":
                    return False, "batch_not_running_confirmed"
        return True, "batch_confirmed"

    def _quiet_resume_expired(self, runtime: dict) -> bool:
        if not is_quiet_resume_bootstrap_output(str(runtime.get("last_cli_output") or "")):
            return False
        if int(runtime.get("restart_count") or 0) <= 0:
            return False
        last_output_at = float(runtime.get("last_cli_output_at") or runtime.get("restarted_at") or runtime.get("started_at") or 0)
        if last_output_at <= 0:
            return False
        confirm_seconds = int(self.ui_settings.get("recovery_confirm_seconds") or 20)
        return time.time() - last_output_at >= confirm_seconds

    def _task_runtime(self, task_id: str) -> dict:
        task = self.store.get_task(task_id)
        runtime = task.metadata.get("runtime") if isinstance(task.metadata.get("runtime"), dict) else {}
        return runtime if isinstance(runtime, dict) else {}

    def _latest_recoverable_signal_at(self) -> float:
        return float(self._latest_recoverable_signal().get("at") or 0)

    def _latest_recoverable_signal(self) -> dict:
        latest = 0.0
        reason = ""
        for item in self.store.list_tasks(limit=500):
            runtime = self._task_runtime(item["id"])
            signal_at = float(runtime.get("last_recoverable_at") or 0)
            if signal_at > latest:
                latest = signal_at
                try:
                    task = self.store.get_task(item["id"])
                except TaskNotFound:
                    reason = "recoverable_error"
                else:
                    reason = self._recoverable_reason(task, "recoverable_error")
        return {"at": latest, "reason": reason}

    @staticmethod
    def _recoverable_reason(task, fallback: str) -> str:
        runtime = task.metadata.get("runtime") if isinstance(task.metadata.get("runtime"), dict) else {}
        status = runtime.get("last_recoverable_http_status") or task.last_http_status
        code = str(runtime.get("last_recoverable_error_code") or task.last_error_code or "").strip()
        if status:
            return f"{fallback}_http_{status}"
        if code:
            return f"{fallback}_{code}"
        return fallback

    @staticmethod
    def _is_congestion_reason(reason: str) -> bool:
        lowered = reason.lower()
        return any(marker in lowered for marker in ("429", "rate", "quota", "capacity", "overload", "reconnect", "disconnect", "connection", "timeout", "timedout", "too_many"))

    def _recovery_backoff(self, reason: str, signal_at: float) -> None:
        scheduler = self.recovery_scheduler
        cwnd = float(scheduler.get("cwnd") or 1)
        if self._is_congestion_reason(reason):
            scheduler["ssthresh"] = max(1.0, cwnd * 0.5)
            scheduler["cwnd"] = 1.0
            scheduler["last_congestion_at"] = signal_at
        else:
            scheduler["ssthresh"] = max(1.0, cwnd * 0.7)
            scheduler["cwnd"] = max(1.0, cwnd * 0.5)
        scheduler["last_error_seen_at"] = signal_at
        scheduler["pending_confirmation"] = False
        scheduler["last_batch_task_ids"] = []
        scheduler["last_reason"] = reason
        backoff_seconds = self.ui_settings.get("recovery_backoff_seconds")
        backoff_seconds = int(60 if backoff_seconds in (None, "") else backoff_seconds)
        scheduler["pause_until"] = time.time() + max(0, backoff_seconds)
        scheduler["state"] = "backoff"

    def _recovery_increase(self, now: float) -> None:
        scheduler = self.recovery_scheduler
        cwnd = float(scheduler.get("cwnd") or 1)
        max_window = float(scheduler.get("max_window") or 16)
        if cwnd < float(scheduler.get("ssthresh") or 4):
            next_cwnd = min(max_window, max(1.0, cwnd * 2.0))
        else:
            next_cwnd = min(max_window, cwnd + 1.0)
        scheduler["cwnd"] = next_cwnd
        scheduler["last_reason"] = "batch_confirmed"
        scheduler["last_increase_at"] = now


def load_ui_settings(settings: Settings) -> dict:
    payload = dict(DEFAULT_UI_SETTINGS)
    default_command = local_mac_codex_command(settings.default_command) if settings.mode == "local-mac" else windows_command_line(settings.default_command) if settings.mode == "local-win" else settings.default_command
    payload["default_command"] = default_command
    payload["default_project_root"] = str(settings.workspace_root)
    payload["api_probe_interval"] = ui_interval_from_seconds(settings.api_probe_interval_seconds)
    payload["api_probe_model"] = ui_model_alias(settings.api_probe_model)
    payload["auto_recover_enabled"] = settings.auto_restart_enabled
    payload["local_docker_mode"] = settings.docker_mode_enabled
    payload["throughput_scheduler_enabled"] = settings.throughput_scheduler_enabled
    payload["throughput_max_concurrent"] = settings.throughput_max_concurrent
    payload["throughput_min_concurrent"] = settings.throughput_min_concurrent
    payload["throughput_beast_mode"] = settings.throughput_beast_mode
    payload["throughput_probe_interval"] = settings.throughput_probe_interval
    payload["local_keep_one_running"] = settings.local_always_keep_one_running
    payload["session_stall_timeout_seconds"] = settings.session_stall_timeout_seconds
    if settings.settings_file.exists():
        try:
            loaded = json.loads(settings.settings_file.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                payload.update(loaded)
                if str(loaded.get("default_command") or "") in LEGACY_DEFAULT_COMMANDS:
                    payload["default_command"] = default_command
        except json.JSONDecodeError:
            pass
    if settings.mode == "local-mac":
        payload["default_command"] = local_mac_codex_command(str(payload.get("default_command") or default_command))
        mac_mode = str(payload.get("local_mac_execution_mode") or "normal")
        payload["recovery_beast_mode"] = mac_mode == "beast"
        payload["throughput_beast_mode"] = mac_mode == "beast"
    if settings.mode == "local-win":
        payload["default_command"] = windows_command_line(str(payload.get("default_command") or default_command))
        payload["recovery_beast_mode"] = True
        payload["throughput_beast_mode"] = True
        payload["auto_recover_enabled"] = True
        payload["throughput_scheduler_enabled"] = True
    return payload


def save_ui_settings(settings: Settings, payload: dict) -> dict:
    # A partial update must not reset unrelated preferences. Serialize the
    # read/merge/replace transaction so concurrent requests cannot lose fields.
    with SETTINGS_LOCK:
        return _save_ui_settings(settings, payload)


def _save_ui_settings(settings: Settings, payload: dict) -> dict:
    merged = load_ui_settings(settings)
    for key in DEFAULT_UI_SETTINGS:
        if key in payload:
            merged[key] = payload[key]
    if settings.mode == "local-mac":
        merged["default_command"] = local_mac_codex_command(str(merged.get("default_command") or settings.default_command))
        mac_mode = str(merged.get("local_mac_execution_mode") or "normal")
        merged["local_mac_execution_mode"] = "beast" if mac_mode == "beast" else "normal"
        merged["recovery_beast_mode"] = merged["local_mac_execution_mode"] == "beast"
        merged["throughput_beast_mode"] = merged["local_mac_execution_mode"] == "beast"
    if settings.mode == "local-win":
        merged["default_command"] = windows_command_line(str(merged.get("default_command") or settings.default_command))
        merged["recovery_beast_mode"] = True
        merged["throughput_beast_mode"] = True
        merged["auto_recover_enabled"] = True
        merged["throughput_scheduler_enabled"] = True
    for key, minimum in (("throughput_max_concurrent", 1), ("throughput_min_concurrent", 1),
                         ("throughput_probe_interval", 1), ("recovery_max_window", 1),
                         ("recover_delay_seconds", 0), ("recovery_confirm_seconds", 1),
                         ("recovery_backoff_seconds", 0), ("session_stall_timeout_seconds", 1)):
        value = merged[key]
        try:
            number = int(value)
        except (ValueError, TypeError, OverflowError):
            raise ValueError(f"{key} must be an integer >= {minimum}") from None
        if isinstance(value, bool) or number < minimum or (isinstance(value, float) and value != number):
            raise ValueError(f"{key} must be an integer >= {minimum}")
        merged[key] = number
    if merged["throughput_min_concurrent"] > merged["throughput_max_concurrent"]:
        raise ValueError("throughput_min_concurrent must not exceed throughput_max_concurrent")
    settings.settings_file.parent.mkdir(parents=True, exist_ok=True)
    fd, filename = tempfile.mkstemp(prefix=".settings.", suffix=".json", dir=settings.settings_file.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(merged, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(filename, settings.settings_file)
    finally:
        Path(filename).unlink(missing_ok=True)
    return merged


def discover_external_codex_path() -> str:
    candidates = [
        Path.cwd().parent / ".codex",
        Path.home() / ".codex",
        ROOT.parent / ".codex",
    ]
    for candidate in candidates:
        if candidate.exists() and candidate.is_dir():
            return str(candidate.resolve())
    return str((Path.home() / ".codex").resolve())



def user_slug(value: str) -> str:
    cleaned = "".join(ch.lower() if ch.isalnum() else "-" for ch in str(value or "user")).strip("-")
    return cleaned[:48] or "user"

def user_context(headers, ui_settings: dict) -> dict:
    name = str(headers.get("X-Codex-User") or ui_settings.get("current_user") or "admin").strip() or "admin"
    if ui_settings.get("users_enabled") is False:
        group = str(headers.get("X-Codex-Group") or "platform")
        return {"name": name, "role": "admin", "group": group, "is_admin": True, "slug": user_slug(name), "users_enabled": False}
    users = ui_settings.get("users") if isinstance(ui_settings.get("users"), list) else []
    known = next((item for item in users if isinstance(item, dict) and str(item.get("name") or "") == name), None)
    role = str((known or {}).get("role") or "user").strip().lower()
    if role not in {"admin", "user"}:
        role = "user"
    group = str((known or {}).get("group") or "default")
    return {"name": name, "role": role, "group": group, "is_admin": role == "admin", "slug": user_slug(name), "users_enabled": True}

def task_owner(task_or_dict) -> str:
    metadata = task_or_dict.metadata if hasattr(task_or_dict, "metadata") else task_or_dict.get("metadata")
    user = metadata.get("user") if isinstance(metadata, dict) and isinstance(metadata.get("user"), dict) else {}
    return str(user.get("name") or "admin")

def task_group(task_or_dict) -> str:
    metadata = task_or_dict.metadata if hasattr(task_or_dict, "metadata") else task_or_dict.get("metadata")
    user = metadata.get("user") if isinstance(metadata, dict) and isinstance(metadata.get("user"), dict) else {}
    return str(user.get("group") or "default")

def can_access_task(task_or_dict, ctx: dict) -> bool:
    return bool(ctx.get("is_admin")) or task_owner(task_or_dict) == str(ctx.get("name") or "")

def require_task_access(task_or_dict, ctx: dict) -> None:
    if not can_access_task(task_or_dict, ctx):
        raise ApiError(HTTPStatus.FORBIDDEN, "task is owned by another user")


def group_policy(control: ControlPlane, group_name: str) -> dict:
    groups = control.platform_db.list_groups()
    group = next((item for item in groups if item.get("name") == group_name), None)
    if group:
        return group
    return {"name": group_name or "default", "max_concurrent_tasks": 4}


def owner_active_task_count(control: ControlPlane, owner_name: str) -> int:
    active_statuses = {"queued", "running"}
    count = 0
    for item in control.store.list_tasks(limit=500):
        if item.get("status") not in active_statuses:
            continue
        if task_owner(item) == owner_name:
            count += 1
    return count

def desired_group_names(groups: list[dict]) -> set[str]:
    names: list[str] = []
    seen: set[str] = set()
    for item in groups:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name or name in seen:
            continue
        names.append(name)
        seen.add(name)
    return set(names or ["default"])

def require_group_replacement_safe(control: ControlPlane, groups: list[dict]) -> None:
    current_names = {str(group.get("name") or "") for group in control.platform_db.list_groups()}
    removed = {name for name in current_names - desired_group_names(groups) if name}
    if not removed:
        return
    member_counts: dict[str, int] = {name: 0 for name in removed}
    for user in control.platform_db.list_users():
        group = str(user.get("group") or "default")
        if group in member_counts:
            member_counts[group] += 1
    task_counts: dict[str, int] = {name: 0 for name in removed}
    for task in control.store.list_tasks(limit=500):
        if str(task.get("status") or "") not in GROUP_BLOCKING_TASK_STATUSES:
            continue
        group = task_group(task)
        if group in task_counts:
            task_counts[group] += 1
    blocked = [
        f"{name}(members={member_counts.get(name, 0)}, active_tasks={task_counts.get(name, 0)})"
        for name in sorted(removed)
        if member_counts.get(name, 0) or task_counts.get(name, 0)
    ]
    if blocked:
        raise ApiError(HTTPStatus.CONFLICT, "cannot remove groups still referenced by members or active tasks: " + ", ".join(blocked))


def require_group_capacity(control: ControlPlane, owner: dict, ctx: dict, *, action: str) -> None:
    if ctx.get("is_admin"):
        return
    owner_name = str(owner.get("name") or ctx.get("name") or "")
    group_name = str(owner.get("group") or ctx.get("group") or "default")
    policy = group_policy(control, group_name)
    limit = max(1, int(policy.get("max_concurrent_tasks") or 1))
    active = owner_active_task_count(control, owner_name)
    if active >= limit:
        raise ApiError(
            HTTPStatus.CONFLICT,
            f"group concurrent task limit reached for {group_name}: {active}/{limit} active tasks",
        )

def user_payload(ctx: dict) -> dict:
    return {"name": ctx["name"], "role": ctx["role"], "group": ctx["group"]}

def task_owner_from_payload(data: dict, ctx: dict) -> dict:
    raw = data.get("user") if isinstance(data.get("user"), dict) else {}
    if ctx.get("is_admin"):
        name = str(raw.get("name") or data.get("owner") or ctx.get("name") or "admin")
        role = str(raw.get("role") or ("admin" if name == ctx.get("name") and ctx.get("is_admin") else "user"))
        group = str(raw.get("group") or ctx.get("group") or "default")
        return {"name": name, "role": role if role in {"admin", "user"} else "user", "group": group}
    return user_payload(ctx)

def safe_slug(value: str) -> str:
    cleaned = "".join(ch.lower() if ch.isalnum() else "-" for ch in value).strip("-")
    return cleaned[:64] or "task"


def resolve_workspace(settings: Settings, data: dict, ui_settings: dict, ctx: dict | None = None, group: dict | None = None) -> dict:
    workspace = data.get("workspace") if isinstance(data.get("workspace"), dict) else {}
    base_root = Path(str(ui_settings.get("default_project_root") or settings.workspace_root)).expanduser().resolve()
    base_host_root = Path(settings.workspace_host_root).expanduser().resolve() if settings.workspace_host_root else base_root
    root = base_root
    host_root = base_host_root
    group_root_value = str((group or {}).get("workspace_root") or "").strip()
    if group_root_value:
        group_candidate = Path(group_root_value).expanduser()
        root = group_candidate.resolve() if group_candidate.is_absolute() else (base_root / group_candidate).resolve()
        if base_root in [root, *root.parents]:
            host_root = (base_host_root / root.relative_to(base_root)).resolve()
        else:
            host_root = root
    owner = data.get("user") if isinstance(data.get("user"), dict) else {}
    isolate = bool(ctx and not ctx.get("is_admin")) or (owner.get("name") and owner.get("name") != "admin")
    if isolate:
        user_base = root if group_root_value else Path(str(ui_settings.get("user_workspace_root") or root / "users")).expanduser().resolve()
        user_root = user_base / user_slug(str(owner.get("name") or (ctx or {}).get("name") or "user"))
        relative_root = user_root.relative_to(root) if root in [user_root, *user_root.parents] else Path(user_slug(str(owner.get("name") or "user")))
        root = user_root
        host_root = (host_root / relative_root).resolve()
    requested = str(workspace.get("project_dir") or "").strip()
    auto_create = bool(workspace.get("auto_create", ui_settings.get("auto_create_project_dir", True)))
    if requested:
        candidate = Path(requested).expanduser()
        path = candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()
    else:
        path = (root / safe_slug(str(data.get("title") or data.get("name") or "task"))).resolve()
    if root not in [path, *path.parents]:
        raise ApiError(HTTPStatus.BAD_REQUEST, f"workspace must be under {root}")
    existed = path.exists()
    if not existed and auto_create:
        path.mkdir(parents=True, exist_ok=True)
    if not path.exists() or not path.is_dir():
        raise ApiError(HTTPStatus.BAD_REQUEST, f"workspace directory does not exist: {path}")
    relative = path.relative_to(root)
    host_path = (host_root / relative).resolve()
    return {
        "project_dir": str(host_path),
        "control_dir": str(path),
        "root": str(root),
        "host_root": str(host_root),
        "auto_create": auto_create,
        "created": not existed and path.exists(),
        "exists": path.exists(),
        "mount_path": "/workspace",
    }


def workspace_browse_root(settings: Settings, ui_settings: dict, ctx: dict, owner: dict, group: dict | None = None) -> Path:
    base_root = Path(str(ui_settings.get("default_project_root") or settings.workspace_root)).expanduser().resolve()
    root = base_root
    group_root_value = str((group or {}).get("workspace_root") or "").strip()
    if group_root_value:
        group_candidate = Path(group_root_value).expanduser()
        root = group_candidate.resolve() if group_candidate.is_absolute() else (base_root / group_candidate).resolve()
    isolate = bool(ctx and not ctx.get("is_admin")) or (owner.get("name") and owner.get("name") != "admin")
    if isolate:
        user_base = root if group_root_value else Path(str(ui_settings.get("user_workspace_root") or root / "users")).expanduser().resolve()
        root = (user_base / user_slug(str(owner.get("name") or ctx.get("name") or "user"))).resolve()
    return root


def list_workspace_dirs(settings: Settings, ui_settings: dict, requested: str = "", ctx: dict | None = None, owner: dict | None = None, group: dict | None = None) -> dict:
    ctx = ctx or {"name": "admin", "role": "admin", "group": "platform", "is_admin": True}
    owner = owner or user_payload(ctx)
    root = workspace_browse_root(settings, ui_settings, ctx, owner, group=group)
    requested = str(requested or "").strip()
    if requested:
        candidate = Path(requested).expanduser()
        path = candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()
    else:
        path = root
    if root not in [path, *path.parents]:
        raise ApiError(HTTPStatus.BAD_REQUEST, f"workspace browse path must be under {root}")
    if not path.exists() or not path.is_dir():
        path = root
    dirs = []
    try:
        children = sorted((child for child in path.iterdir() if child.is_dir()), key=lambda item: item.name.lower())
    except OSError:
        children = []
    for child in children[:200]:
        dirs.append({"name": child.name, "path": str(child), "relative": str(child.relative_to(root))})
    parent = str(path.parent) if path != root and root in [path.parent, *path.parent.parents] else ""
    return {
        "root": str(root),
        "current": str(path),
        "relative": "" if path == root else str(path.relative_to(root)),
        "parent": parent,
        "dirs": dirs,
        "owner": owner,
        "group": group or {},
    }


def local_folder_roots(settings: Settings) -> list[Path]:
    roots: list[Path] = []
    for raw in settings.local_folder_roots:
        path = Path(raw).expanduser().resolve()
        if path.exists() and path.is_dir() and path not in roots:
            roots.append(path)
    return roots


def resolve_local_folder(settings: Settings, requested: str, granted_roots: set[Path] | None = None) -> tuple[Path, Path]:
    roots = local_folder_roots(settings)
    for granted in granted_roots or set():
        path = granted.expanduser().resolve()
        if path.exists() and path.is_dir() and path not in roots:
            roots.append(path)
    if not roots:
        raise ApiError(HTTPStatus.CONFLICT, "no local folder roots are available")
    value = str(requested or "").strip()
    path = Path(value).expanduser().resolve() if value else roots[0]
    root = next((item for item in roots if item in [path, *path.parents]), None)
    if root is None:
        raise ApiError(HTTPStatus.BAD_REQUEST, "local folder must be under an allowed local root")
    if not path.exists() or not path.is_dir():
        raise ApiError(HTTPStatus.BAD_REQUEST, f"local folder does not exist: {path}")
    return root, path


def list_local_folders(settings: Settings, requested: str = "", granted_roots: set[Path] | None = None) -> dict:
    root, path = resolve_local_folder(settings, requested, granted_roots)
    try:
        children = sorted((child for child in path.iterdir() if child.is_dir()), key=lambda item: item.name.lower())
    except OSError as exc:
        raise ApiError(HTTPStatus.FORBIDDEN, f"cannot read local folder: {exc}") from exc
    return {
        "root": str(root),
        "roots": [str(item) for item in [*local_folder_roots(settings), *(granted_roots or set())]],
        "current": str(path),
        "parent": str(path.parent) if path != root and root in [path.parent, *path.parent.parents] else "",
        "dirs": [{"name": child.name, "path": str(child)} for child in children[:200]],
        "local_import": True,
    }


def choose_macos_folder() -> Path | list[Path]:
    if platform.system().lower() != "darwin":
        raise ApiError(HTTPStatus.CONFLICT, "native Finder selection requires macOS")
    script = """
set selectedFolders to choose folder with prompt "选择要导入的 Codex 项目（可按住 Shift 或 Command 多选）" with multiple selections allowed
set output to ""
repeat with selectedFolder in selectedFolders
    set output to output & POSIX path of selectedFolder & linefeed
end repeat
return output
""".strip()
    result = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=300)
    if result.returncode != 0:
        message = (result.stderr or result.stdout or "").strip()
        if "canceled" in message.lower() or "取消" in message:
            raise ApiError(HTTPStatus.CONFLICT, "folder selection canceled")
        raise ApiError(HTTPStatus.INTERNAL_SERVER_ERROR, message or "Finder folder selection failed")
    paths = [Path(value).expanduser().resolve() for value in result.stdout.splitlines() if value.strip()]
    if not paths:
        raise ApiError(HTTPStatus.CONFLICT, "folder selection canceled")
    for path in paths:
        if not path.exists() or not path.is_dir():
            raise ApiError(HTTPStatus.BAD_REQUEST, f"selected folder does not exist: {path}")
    return paths


def parse_probe_interval_seconds(value: str) -> int:
    mapping = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "half_hour": 1800}
    return mapping.get(value, 300)


def is_quiet_resume_bootstrap_output(value: str) -> bool:
    return bool(QUIET_RESUME_BOOTSTRAP_RE.search(str(value or "").strip()))


def effective_codex_path(configured_path: Path) -> Path:
    if configured_path.exists():
        return configured_path
    if CONTROL_CODEX_HOME.exists():
        return CONTROL_CODEX_HOME
    return configured_path


def load_codex_api_config(codex_path: Path, model: str) -> dict:
    config_file = codex_path / "config.toml"
    auth_file = codex_path / "auth.json"
    payload = {
        "base_url": os.environ.get("OPENAI_BASE_URL", "https://api.openai.com"),
        "provider": "openai",
        "model": MODEL_NAME_MAP.get(str(model), str(model)),
        "api_key": os.environ.get("OPENAI_API_KEY", ""),
    }
    if config_file.exists():
        try:
            config = tomllib.loads(config_file.read_text(encoding="utf-8-sig"))
            payload["provider"] = str(config.get("model_provider") or payload["provider"])
            providers = config.get("model_providers") if isinstance(config.get("model_providers"), dict) else {}
            provider_config = providers.get(payload["provider"]) if isinstance(providers.get(payload["provider"]), dict) else {}
            payload["base_url"] = str(provider_config.get("base_url") or config.get("base_url") or payload["base_url"])
        except (tomllib.TOMLDecodeError, OSError) as exc:
            payload["config_error"] = str(exc)
    if auth_file.exists():
        try:
            auth = json.loads(auth_file.read_text(encoding="utf-8-sig"))
            if isinstance(auth, dict):
                payload["api_key"] = str(auth.get("OPENAI_API_KEY") or auth.get("api_key") or payload["api_key"])
        except (json.JSONDecodeError, OSError) as exc:
            payload["auth_error"] = str(exc)
    return payload


def run_curl_api_probe(codex_path: Path, model: str) -> dict:
    api = load_codex_api_config(codex_path, model)
    result = {
        "probe_method": "curl",
        "provider": api.get("provider"),
        "base_url": str(api.get("base_url") or ""),
        "model_name": api.get("model"),
        "curl_available": False,
        "http_status": None,
        "duration_seconds": None,
        "ok": False,
        "last_error": None,
    }
    if api.get("config_error"):
        result["last_error"] = f"config parse failed: {api['config_error']}"
        return result
    if api.get("auth_error"):
        result["last_error"] = f"auth parse failed: {api['auth_error']}"
        return result
    if not api.get("api_key"):
        result["last_error"] = "OPENAI_API_KEY not found in .codex/auth.json or environment"
        return result
    if not shutil.which("curl"):
        result["last_error"] = "curl command not found"
        return result
    result["curl_available"] = True
    base_url = str(api["base_url"]).rstrip("/")
    url = f"{base_url}/responses" if base_url.endswith("/v1") else f"{base_url}/v1/responses"
    body = json.dumps(
        {
            "model": api["model"],
            "input": "hi",
            "instructions": "Reply with a short health check response.",
            "max_output_tokens": 32,
        },
        ensure_ascii=False,
    )
    config_fd, config_name = tempfile.mkstemp(prefix="codex-curl.", suffix=".conf")
    try:
        with os.fdopen(config_fd, "w", encoding="utf-8") as handle:
            handle.write(f'header = "Authorization: Bearer {api["api_key"]}"\n')
        completed = subprocess.run(
            [
                "curl",
                "--config",
                config_name,
                "-sS",
                "--max-time",
                "45",
                "-X",
                "POST",
                url,
                "-H",
                "Content-Type: application/json",
                "--write-out",
                "\n%{http_code} %{time_total}",
                "--data-binary",
                "@-",
            ],
            input=body,
            text=True,
            capture_output=True,
            timeout=50,
            check=False,
        )
    except subprocess.TimeoutExpired:
        result["last_error"] = "curl api probe timed out"
        return result
    finally:
        try:
            os.unlink(config_name)
        except FileNotFoundError:
            pass
    output = completed.stdout or ""
    response_body, _, writeout = output.rpartition("\n")
    parts = writeout.strip().split()
    if len(parts) >= 2 and parts[0].isdigit():
        result["http_status"] = int(parts[0])
        try:
            result["duration_seconds"] = float(parts[1])
        except ValueError:
            pass
    if completed.returncode != 0:
        result["last_error"] = (completed.stderr or response_body or "curl probe failed")[-800:]
        return result
    try:
        parsed = json.loads(response_body) if response_body.strip() else {}
    except json.JSONDecodeError:
        parsed = {}
    error = parsed.get("error") if isinstance(parsed, dict) else None
    result["ok"] = 200 <= int(result["http_status"] or 0) < 300 and not error
    if not result["ok"]:
        if isinstance(error, dict):
            result["last_error"] = str(error.get("message") or error)[-800:]
        else:
            result["last_error"] = response_body[-800:] or f"http {result['http_status']}"
    return result


def codex_auth_status(control: ControlPlane | None = None, run_probe: bool = False, model: str | None = None) -> dict:
    settings = control.ui_settings if control else {}
    mode = control.settings.mode if control else "local"
    external_configured = bool(str(settings.get("external_codex_path") or "").strip())
    codex_path = Path(str(settings.get("external_codex_path") or discover_external_codex_path())).expanduser()
    probe_path = effective_codex_path(codex_path)
    ccswitch_candidates = [Path.home() / ".ccswitch", Path.home() / ".config" / "ccswitch"]
    ccswitch_configured = any(path.exists() for path in ccswitch_candidates)
    hostpath_configured = external_configured and mode == "kubectl" and codex_path.is_absolute()
    configured = probe_path.exists() or ccswitch_configured or hostpath_configured
    config_file = probe_path / "config.toml"
    auth_files = [probe_path / "auth.json", probe_path / "credentials.json"]
    source = "external .codex" if codex_path.exists() else "external .codex hostPath" if hostpath_configured else "ccswitch" if ccswitch_configured else "missing"
    result = {
        "configured": configured,
        "source": source,
        "path": str(codex_path) if codex_path.exists() else "",
        "probe_path": str(probe_path) if probe_path.exists() else "",
        "masked": f"{source} configured" if configured else "",
        "config_file": config_file.exists() or hostpath_configured,
        "auth_file": any(path.exists() for path in auth_files),
        "ccswitch_configured": ccswitch_configured,
        "last_check_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "ok": configured and (config_file.exists() or ccswitch_configured or hostpath_configured),
        "last_error": None,
        "model": model or settings.get("api_probe_model") or "gpt-5.6-luna",
    }
    if run_probe:
        probe = run_curl_api_probe(probe_path, str(result["model"]))
        result.update(probe)
    return result



def sync_users_setting(control: ControlPlane) -> None:
    control.ui_settings["users"] = control.platform_db.list_users()
    save_ui_settings(control.settings, control.ui_settings)


def require_git_account_access(account: dict | None, ctx: dict) -> dict:
    if not account:
        raise ApiError(HTTPStatus.NOT_FOUND, "git account not found")
    if not ctx.get("is_admin") and account.get("owner") != ctx.get("name"):
        raise ApiError(HTTPStatus.FORBIDDEN, "git account is owned by another user")
    return account


def task_git_account_metadata(account: dict) -> dict:
    return {
        "id": account["id"],
        "owner": account["owner"],
        "provider": account["provider"],
        "label": account["label"],
        "username": account.get("username") or "",
        "auth_type": account.get("auth_type") or "secret_ref",
        "secret_ref": account.get("secret_ref") or "",
        "repo_scope": account.get("repo_scope") or "all",
        "status": account.get("status") or "unknown",
    }


def resolve_task_git_account(control: ControlPlane, data: dict, ctx: dict) -> dict | None:
    raw = data.get("git_account_id")
    if raw is None and isinstance(data.get("git_account"), dict):
        raw = data["git_account"].get("id")
    account_id = str(raw or "").strip()
    if not account_id:
        return None
    account = require_git_account_access(control.platform_db.get_git_account(account_id), ctx)
    return task_git_account_metadata(account)


def metric_value(path: str, metrics: dict, ops: dict) -> float:
    source = {"tasks": ops.get("tasks") or {}, "disk": metrics.get("disk") or {}, "database": ops.get("database") or {}}
    current = source
    for part in path.split("."):
        if isinstance(current, dict):
            current = current.get(part)
        else:
            return 0.0
    try:
        return float(current or 0)
    except (TypeError, ValueError):
        return 0.0


def compare_metric(value: float, operator: str, threshold: float) -> bool:
    if operator == ">":
        return value > threshold
    if operator == ">=":
        return value >= threshold
    if operator == "<":
        return value < threshold
    if operator == "<=":
        return value <= threshold
    if operator == "==":
        return value == threshold
    return False


def evaluate_alerts(control: ControlPlane, ctx: dict | None = None) -> list[dict]:
    metrics = collect_metrics(control, ctx)
    ops = {
        "tasks": {
            "total": metrics["total_tasks"],
            "running": metrics["running"],
            "waiting_recovery": metrics["waiting_recovery"],
            "failed": metrics["failed"],
            "rate_limited": metrics["rate_limited"],
            "service_unavailable": metrics["service_unavailable"],
        },
        "disk": metrics.get("disk") or {},
        "database": control.platform_db.summary(),
    }
    alerts = []
    for rule in control.platform_db.list_alert_rules():
        if not rule.get("enabled"):
            continue
        value = metric_value(str(rule.get("metric") or ""), metrics, ops)
        threshold = float(rule.get("threshold") or 0)
        operator = str(rule.get("operator") or ">")
        if compare_metric(value, operator, threshold):
            alerts.append({
                "id": rule["id"],
                "fingerprint": f"{rule['id']}:{rule['metric']}",
                "name": rule["name"],
                "metric": rule["metric"],
                "value": value,
                "operator": operator,
                "threshold": threshold,
                "severity": rule["severity"],
                "message": f"{rule['name']}: {rule['metric']} {value:g} {operator} {threshold:g}",
                "metadata": {"value": value, "operator": operator, "threshold": threshold},
            })
    return alerts

def refresh_alert_events(control: ControlPlane, ctx: dict | None = None) -> list[dict]:
    alerts = evaluate_alerts(control, ctx)
    active_fingerprints = {str(alert.get("fingerprint")) for alert in alerts}
    events = []
    for alert in alerts:
        events.append(control.platform_db.upsert_alert_event(alert))
    control.platform_db.resolve_missing_alerts(active_fingerprints)
    return events


def collect_group_capacity(control: ControlPlane, ctx: dict | None = None) -> list[dict]:
    users = control.platform_db.list_users()
    if ctx and not ctx.get("is_admin"):
        users = [user for user in users if user.get("name") == ctx.get("name")]
        if not users:
            users = [{"name": ctx.get("name"), "role": ctx.get("role"), "group": ctx.get("group")}]
    rows = []
    for user in users:
        owner = str(user.get("name") or "")
        group_name = str(user.get("group") or "default")
        policy = group_policy(control, group_name)
        limit = max(1, int(policy.get("max_concurrent_tasks") or 1))
        active = owner_active_task_count(control, owner)
        rows.append(
            {
                "user": owner,
                "role": user.get("role") or "user",
                "group": group_name,
                "active": active,
                "limit": limit,
                "remaining": max(0, limit - active),
            }
        )
    return rows


def validate_git_account(account: dict) -> dict:
    checks = []
    def add(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": ok, "detail": detail})
    add("provider", str(account.get("provider") or "") in {"github", "gitlab", "gitea", "ssh"}, "provider is recognized")
    add("username", bool(str(account.get("username") or "").strip()), "username is set")
    add("secret_ref", bool(str(account.get("secret_ref") or "").strip()), "secret reference is set")
    add("repo_scope", bool(str(account.get("repo_scope") or "").strip()), "repository scope is set")
    ok = all(item["ok"] for item in checks)
    return {"ok": ok, "status": "validated" if ok else "needs_attention", "checks": checks, "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}


def timestamp_seconds(value) -> float:
    if value in (None, ""):
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value)
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def collect_task_speed(tasks: list) -> dict:
    now = time.time()
    completed_durations = []
    running_durations = []
    completed_recent = 0
    failed_recent = 0
    for task in tasks:
        runtime = task.metadata.get("runtime") if isinstance(task.metadata.get("runtime"), dict) else {}
        started = timestamp_seconds(task.started_at) or timestamp_seconds(runtime.get("started_at"))
        finished = timestamp_seconds(task.finished_at) or timestamp_seconds(runtime.get("finished_at"))
        if task.status == "running" and started:
            running_durations.append(max(0.0, now - started))
        if task.status in {"succeeded", "failed", "canceled"} and started and finished and finished >= started:
            completed_durations.append(finished - started)
            if finished >= now - 300:
                completed_recent += 1
                if task.status == "failed":
                    failed_recent += 1
    avg_duration = sum(completed_durations) / len(completed_durations) if completed_durations else 0.0
    avg_running = sum(running_durations) / len(running_durations) if running_durations else 0.0
    return {
        "completed_recent_5m": completed_recent,
        "failed_recent_5m": failed_recent,
        "completion_rate_per_min": round(completed_recent / 5, 3),
        "failure_rate_per_min": round(failed_recent / 5, 3),
        "avg_completed_duration_seconds": round(avg_duration, 3),
        "avg_running_duration_seconds": round(avg_running, 3),
        "max_running_duration_seconds": round(max(running_durations) if running_durations else 0.0, 3),
        "completed_sample_size": len(completed_durations),
        "running_sample_size": len(running_durations),
    }


def collect_ops(control: ControlPlane, ctx: dict | None = None) -> dict:
    metrics = collect_metrics(control, ctx)
    db_summary = control.platform_db.summary()
    db_health = control.platform_db.health()
    alert_events = refresh_alert_events(control, ctx)
    return {
        "mode": control.settings.mode,
        "namespace": control.settings.namespace,
        "database": db_summary,
        "database_health": db_health,
        "scheduler": control.recovery_scheduler,
        "auth_probe": control.auth_probe_status,
        "groups": control.platform_db.list_groups(),
        "alert_rules": control.platform_db.list_alert_rules(),
        "alerts": alert_events,
        "group_capacity": collect_group_capacity(control, ctx),
        "tasks": {
            "total": metrics["total_tasks"],
            "running": metrics["running"],
            "waiting_recovery": metrics["waiting_recovery"],
            "failed": metrics["failed"],
            "rate_limited": metrics["rate_limited"],
        },
        "disk": metrics.get("disk") or {},
    }

def collect_metrics(control: ControlPlane, ctx: dict | None = None) -> dict:
    status_counts: dict[str, int] = {}
    total_rx = 0
    total_tx = 0
    rate_limited = 0
    service_unavailable = 0
    active_sessions = 0
    tasks = []
    for item in control.store.list_tasks(limit=500):
        task = control.store.get_task(item["id"])
        if ctx and not can_access_task(task, ctx):
            continue
        tasks.append(task)
        status_counts[task.status] = status_counts.get(task.status, 0) + 1
        runtime = task.metadata.get("runtime") or {}
        if isinstance(runtime, dict):
            total_rx += int(runtime.get("traffic_rx_bytes") or 0)
            total_tx += int(runtime.get("traffic_tx_bytes") or 0)
        if task.rate_limited or task.last_http_status == 429:
            rate_limited += 1
        if task.service_unavailable or task.last_http_status == 503:
            service_unavailable += 1
        if task.session_id and task.status == "running":
            active_sessions += 1
    metrics = {
        "total_tasks": len(tasks),
        "status_counts": status_counts,
        "running": status_counts.get("running", 0),
        "failed": status_counts.get("failed", 0),
        "rate_limited": rate_limited,
        "service_unavailable": service_unavailable,
        "active_sessions": active_sessions,
        "traffic_rx_bytes": total_rx,
        "traffic_tx_bytes": total_tx,
        "waiting_recovery": status_counts.get("waiting_recovery", 0),
        "auth_probe": control.auth_probe_status,
        "recovery_scheduler": control.recovery_scheduler,
        "mode": control.settings.mode,
        "namespace": control.settings.namespace,
        "disk": collect_disk_metrics(control),
        "disk_io": collect_disk_io_metrics(control),
        "task_speed": collect_task_speed(tasks),
    }
    if ctx is None or ctx.get("is_admin"):
        record_stats_sample(control, metrics)
    return metrics


def record_stats_sample(control: ControlPlane, metrics: dict) -> None:
    now = time.time()
    if now - float(getattr(control, "_last_stats_sample_at", 0.0) or 0.0) < 1.0:
        return
    disk_io = metrics.get("disk_io") or {}
    task_speed = metrics.get("task_speed") or {}
    sample = {
        "ts": now,
        "traffic_rx_bytes": int(metrics.get("traffic_rx_bytes") or 0),
        "traffic_tx_bytes": int(metrics.get("traffic_tx_bytes") or 0),
        "disk_read_bytes": int(disk_io.get("read_bytes") or 0),
        "disk_write_bytes": int(disk_io.get("write_bytes") or 0),
        "status_counts": dict(metrics.get("status_counts") or {}),
        "running": int(metrics.get("running") or 0),
        "waiting_recovery": int(metrics.get("waiting_recovery") or 0),
        "completion_rate_per_min": float(task_speed.get("completion_rate_per_min") or 0),
        "avg_running_duration_seconds": float(task_speed.get("avg_running_duration_seconds") or 0),
    }
    samples = list(getattr(control, "_stats_samples", []) or [])
    samples.append(sample)
    cutoff = now - 7200
    control._stats_samples = [item for item in samples if float(item.get("ts") or 0) >= cutoff][-720:]
    control._last_stats_sample_at = now


def parse_proc_diskstats(text: str) -> dict:
    devices = []
    total_read = 0
    total_write = 0
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 14:
            continue
        name = fields[2]
        if name.startswith(("loop", "ram", "fd")):
            continue
        try:
            sectors_read = int(fields[5])
            sectors_written = int(fields[9])
        except ValueError:
            continue
        read_bytes = sectors_read * 512
        write_bytes = sectors_written * 512
        if read_bytes == 0 and write_bytes == 0:
            continue
        total_read += read_bytes
        total_write += write_bytes
        devices.append({"name": name, "read_bytes": read_bytes, "write_bytes": write_bytes})
    devices.sort(key=lambda item: item["write_bytes"], reverse=True)
    return {"read_bytes": total_read, "write_bytes": total_write, "devices": devices[:12]}


def collect_disk_io_metrics(control: ControlPlane) -> dict:
    path = Path("/proc/diskstats")
    if not path.exists():
        return {"read_bytes": 0, "write_bytes": 0, "read_bytes_per_sec": 0, "write_bytes_per_sec": 0, "devices": [], "error": "diskstats unavailable"}
    try:
        parsed = parse_proc_diskstats(path.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        return {"read_bytes": 0, "write_bytes": 0, "read_bytes_per_sec": 0, "write_bytes_per_sec": 0, "devices": [], "error": str(exc)}
    now = time.time()
    previous = getattr(control, "_disk_io_sample", None)
    read_rate = 0
    write_rate = 0
    if isinstance(previous, dict):
        elapsed = max(0.001, now - float(previous.get("ts") or now))
        read_rate = max(0, int((parsed["read_bytes"] - int(previous.get("read_bytes") or 0)) / elapsed))
        write_rate = max(0, int((parsed["write_bytes"] - int(previous.get("write_bytes") or 0)) / elapsed))
    control._disk_io_sample = {"ts": now, "read_bytes": parsed["read_bytes"], "write_bytes": parsed["write_bytes"]}
    return {**parsed, "read_bytes_per_sec": read_rate, "write_bytes_per_sec": write_rate}


def collect_disk_metrics(control: ControlPlane) -> dict:
    paths = {
        "data": control.settings.data_dir,
        "workspace": control.settings.workspace_host_root or control.settings.workspace_root,
        "root": Path(control.settings.data_dir.resolve().anchor),
    }
    result = {}
    for name, path in paths.items():
        try:
            usage = shutil.disk_usage(path)
            stat = os.statvfs(path) if hasattr(os, "statvfs") else None
            result[name] = {
                "path": str(path),
                "total_bytes": usage.total,
                "used_bytes": usage.used,
                "free_bytes": usage.free,
                "free_ratio": round(usage.free / usage.total, 4) if usage.total else 0.0,
                "inode_free": stat.f_favail if stat else None,
                "inode_total": stat.f_files if stat else None,
            }
        except OSError as exc:
            result[name] = {"path": str(path), "error": str(exc)}
    return result


def parse_window_seconds(value: str) -> int:
    mapping = {"1m": 60, "5m": 300, "30m": 1800, "1h": 3600}
    return mapping.get(value, 300)


def collect_stats(control: ControlPlane, window: str, ctx: dict | None = None) -> dict:
    seconds = parse_window_seconds(window)
    metrics = collect_metrics(control, ctx)
    enabled = bool(control.ui_settings.get("statistics_enabled"))
    if not enabled:
        return {
            "enabled": False,
            "window": window,
            "window_seconds": seconds,
            "summary": metrics,
            "series": [],
        }
    now = int(time.time())
    samples = [
        item for item in (getattr(control, "_stats_samples", []) or [])
        if float(item.get("ts") or 0) >= now - seconds
    ]
    series = []
    for previous, current in zip(samples, samples[1:]):
        elapsed = max(0.001, float(current.get("ts") or 0) - float(previous.get("ts") or 0))
        rx_delta = max(0, int(current.get("traffic_rx_bytes") or 0) - int(previous.get("traffic_rx_bytes") or 0))
        tx_delta = max(0, int(current.get("traffic_tx_bytes") or 0) - int(previous.get("traffic_tx_bytes") or 0))
        disk_read_delta = max(0, int(current.get("disk_read_bytes") or 0) - int(previous.get("disk_read_bytes") or 0))
        disk_write_delta = max(0, int(current.get("disk_write_bytes") or 0) - int(previous.get("disk_write_bytes") or 0))
        current_counts = current.get("status_counts") if isinstance(current.get("status_counts"), dict) else {}
        previous_counts = previous.get("status_counts") if isinstance(previous.get("status_counts"), dict) else {}
        succeeded_delta = max(0, int(current_counts.get("succeeded") or 0) - int(previous_counts.get("succeeded") or 0))
        failed_delta = max(0, int(current_counts.get("failed") or 0) - int(previous_counts.get("failed") or 0))
        series.append(
            {
                "ts": int(float(current.get("ts") or now)),
                "sample_interval_seconds": round(elapsed, 3),
                "traffic_rx_bytes": rx_delta,
                "traffic_tx_bytes": tx_delta,
                "traffic_rx_bytes_per_sec": int(rx_delta / elapsed),
                "traffic_tx_bytes_per_sec": int(tx_delta / elapsed),
                "ssd_read_bytes": disk_read_delta,
                "ssd_write_bytes": disk_write_delta,
                "ssd_read_bytes_per_sec": int(disk_read_delta / elapsed),
                "ssd_write_bytes_per_sec": int(disk_write_delta / elapsed),
                "throughput_bytes_per_sec": int((rx_delta + tx_delta) / elapsed),
                "nodes_succeeded": succeeded_delta,
                "nodes_failed": failed_delta,
                "running": int(current.get("running") or 0),
                "waiting_recovery": int(current.get("waiting_recovery") or 0),
                "task_completion_rate_per_min": round(((succeeded_delta + failed_delta) / elapsed) * 60, 3),
                "avg_running_duration_seconds": round(float(current.get("avg_running_duration_seconds") or 0), 3),
            }
        )
    data_quality = "sampled" if series else "insufficient_history"
    if not series:
        disk_io = metrics.get("disk_io") or {}
        series.append(
            {
                "ts": now,
                "sample_interval_seconds": 0,
                "traffic_rx_bytes": 0,
                "traffic_tx_bytes": 0,
                "traffic_rx_bytes_per_sec": 0,
                "traffic_tx_bytes_per_sec": 0,
                "ssd_read_bytes": 0,
                "ssd_write_bytes": 0,
                "ssd_read_bytes_per_sec": int(disk_io.get("read_bytes_per_sec") or 0),
                "ssd_write_bytes_per_sec": int(disk_io.get("write_bytes_per_sec") or 0),
                "throughput_bytes_per_sec": 0,
                "nodes_succeeded": 0,
                "nodes_failed": 0,
                "running": metrics["running"],
                "waiting_recovery": metrics["waiting_recovery"],
                "task_completion_rate_per_min": 0,
                "avg_running_duration_seconds": float((metrics.get("task_speed") or {}).get("avg_running_duration_seconds") or 0),
            }
        )
    metrics["stats_samples"] = len(samples)
    metrics["data_quality"] = data_quality
    return {
        "enabled": True,
        "window": window,
        "window_seconds": seconds,
        "data_quality": data_quality,
        "summary": metrics,
        "series": series,
    }


def collect_audit(control: ControlPlane, limit: int = 200, ctx: dict | None = None) -> dict:
    if not bool(control.ui_settings.get("audit_enabled")):
        return {"enabled": False, "packets": []}
    packets = []
    for item in control.store.list_tasks(limit=500):
        task = control.store.get_task(item["id"])
        if ctx and not can_access_task(task, ctx):
            continue
        for event in task.events:
            packets.append(
                {
                    "task_id": task.id,
                    "task_title": task.title,
                    "session_id": event.session_id or task.session_id,
                    "timestamp": event.timestamp,
                    "type": event.type,
                    "level": event.level,
                    "message": event.message,
                    "http_status": event.http_status,
                    "metadata": event.metadata,
                }
            )
    packets.sort(key=lambda item: item["timestamp"], reverse=True)
    return {
        "enabled": True,
        "packets": packets[:limit],
    }


def make_handler(control: ControlPlane):
    class Handler(BaseHTTPRequestHandler):
        server_version = "CodexTaskCluster/0.1"

        def do_GET(self) -> None:
            self._handle("GET")

        def do_POST(self) -> None:
            self._handle("POST")

        def do_PATCH(self) -> None:
            self._handle("PATCH")

        def do_DELETE(self) -> None:
            self._handle("DELETE")

        def log_message(self, fmt: str, *args) -> None:
            return

        def _handle(self, method: str) -> None:
            try:
                parsed = urlparse(self.path)
                if parsed.path.startswith("/api/"):
                    self._json(self._api(method, parsed.path, parse_qs(parsed.query)))
                else:
                    self._static(parsed.path)
            except TaskNotFound as exc:
                self._json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
            except ApiError as exc:
                self._json({"error": exc.message}, exc.status)
            except WorkflowError as exc:
                self._json({"error": str(exc), "code": exc.code}, exc.status)
            except ValueError as exc:
                self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            except Exception as exc:
                self._json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)

        def _read_json(self) -> dict:
            length = int(self.headers.get("Content-Length") or "0")
            if not length:
                return {}
            return json.loads(self.rfile.read(length).decode("utf-8") or "{}")

        def _api(self, method: str, path: str, query: dict[str, list[str]]) -> dict:
            parts = [part for part in path.split("/") if part]
            ctx = user_context(self.headers, control.ui_settings)
            history_access = bool(ctx['is_admin'] and ipaddress.ip_address(self.client_address[0]).is_loopback)
            if path.startswith('/api/v2/'):
                return workflow_api(control, ctx, method, path, query, self._read_json() if method != 'GET' else {}, self.headers.get('Idempotency-Key') or '')
            if path == '/api/automations' or path.startswith('/api/automations/'):
                if not history_access:
                    raise ApiError(HTTPStatus.FORBIDDEN, '自动任务仅允许本机管理员管理')
                if path == '/api/automations/folders' and method == 'GET':
                    return list_local_folders(control.settings, (query.get('path') or [''])[0], control._automation_roots())
                if path == '/api/automations/recovery':
                    if method == 'GET':
                        return control.automations.recovery(ctx['name'])
                    if method == 'POST':
                        data = self._read_json()
                        return control.automations.confirm_recovery(ctx['name'], data.get('id'), data.get('decision'), control._cancel_automations)
                if path == '/api/automations' and method == 'DELETE':
                    return control._cancel_automations(ctx['name'])
                if path == '/api/automations/options' and method == 'GET':
                    registered = control.platform_db.list_projects(ctx['name']) + control.codex_history.status().get('projects', [])
                    projects = {p['path']: {'path': p['path'], 'name': p['name']} for p in registered if p.get('path')}
                    for task in control.store.project_tasks():
                        folder = (task.get('metadata', {}).get('workspace') or {}).get('project_dir')
                        if folder:
                            projects.setdefault(folder, {'path': folder, 'name': project_label(folder)})
                    catalog = catalog_snapshot(control, ctx['name']) if (query.get('include_models') or ['1'])[0] != '0' else None
                    models = catalog['models'] if catalog else []
                    return {'projects': list(projects.values()), 'models': models, 'catalog': catalog,
                        'default_model': control.ui_settings.get('default_model', ''),
                        'default_effort': control.ui_settings.get('default_reasoning_effort', '')}
                if path == '/api/automations/preview' and method == 'POST':
                    spec = normalize_automation(self._read_json())
                    at, upcoming = time.time(), []
                    for _ in range(6):
                        at = next_occurrence(spec, at)
                        if at is None:
                            break
                        upcoming.append(at)
                    return {'upcoming': upcoming}
                if path == '/api/automations' and method == 'GET':
                    tasks = {t['id']: t for t in control.store.project_tasks()}
                    runs = control.automations.runs(ctx['name'])
                    for run in runs:
                        run['title'] = json.loads(run.pop('spec'))['title']
                        task = tasks.get(run.get('task_id'))
                        run['status'] = task['status'] if task and run['state'] == 'submitted' else run['state']
                        run['session_id'] = task.get('session_id') if task and run['state'] != 'claimed' else None
                        runtime = task['metadata'].get('runtime') or {} if task else {}
                        reason = runtime.get('cancel_reason')
                        if run['status'] == 'canceled' and reason in {'automation_service_stopped', 'automation_service_restarted'}:
                            run['status'], run['message'] = 'interrupted', '服务停止时任务中断'
                        elif run['status'] == 'canceled' and reason == 'schedule_deadline':
                            run['message'] = '已达到设定的最长运行时间'
                        elif run['status'] == 'failed':
                            exit_code = runtime.get('exit_code')
                            run['message'] = str(task.get('last_error_message') or task.get('last_error_code') or run['message']
                                                 or (f'CLI 退出码 {exit_code}' if exit_code is not None else 'CLI 执行失败，请查看会话'))[:2000]
                    start = automation_number((query.get('start') or [time.time()])[0], '日历开始')
                    end = automation_number((query.get('end') or [start + 42 * 86400])[0], '日历结束')
                    return {'automations': control.automations.list(ctx['name']), 'runs': runs,
                        'events': control.automations.calendar(ctx['name'], start, end),
                        'recovery': control.automations.recovery(ctx['name']),
                        'scheduler': {'last_tick_at': control._automation_tick_at, 'mode': control.settings.mode, 'server_time': time.time()}}
                if path == '/api/automations/batch' and method == 'POST':
                    items = self._read_json().get('items')
                    if not isinstance(items, list) or not 1 <= len(items) <= 12:
                        raise ValueError('一次可创建 1–12 个接力任务')
                    prepared = []
                    for item in items:
                        spec = normalize_automation(item)
                        spec['project_dir'] = control._automation_workspace(spec)['project_dir']
                        prepared.append(spec)
                    return {'automations': control.automations.create_batch(ctx['name'], prepared)}
                if path == '/api/automations' and method == 'POST':
                    spec = normalize_automation(self._read_json())
                    spec['project_dir'] = control._automation_workspace(spec)['project_dir']
                    return {'automation': control.automations.save(ctx['name'], spec)}
                if len(parts) == 3:
                    if method == 'PATCH':
                        with control.automations.lock:
                            current = control.automations.get(ctx['name'], parts[2])
                            changes = self._read_json()
                            spec = normalize_automation(changes, current)
                            spec['project_dir'] = control._automation_workspace(spec)['project_dir']
                            result = control.automations.save(ctx['name'], spec, parts[2], expected_updated_at=changes.get('expected_updated_at'))
                            control._cancel_unstarted_automation(parts[2])
                            return {'automation': result}
                    if method == 'DELETE':
                        control.automations.get(ctx['name'], parts[2])
                        return {'archived': True, **control._cancel_automations(ctx['name'], {parts[2]})}
                if len(parts) == 4 and parts[3] == 'run' and method == 'POST':
                    return {'run': control.automations.manual(ctx['name'], parts[2], control._dispatch_automation)}
                raise ApiError(HTTPStatus.NOT_FOUND, '未知自动任务接口')
            if path == "/api/health":
                payload = {"ok": True, "mode": control.settings.mode, "namespace": control.settings.namespace}
                if control.settings.mode == "local-mac":
                    payload["mac_worker"] = control.mac_worker_status()
                return payload
            if path == "/api/workbench" and method == "GET":
                tasks = [task for task in control.store.project_tasks() if can_access_task(task, ctx)]
                registered = control.platform_db.list_projects(ctx['name'])
                history = control.codex_history.status() if history_access else {}
                if history_access:
                    tasks += control.codex_history.tasks(ctx['name'])
                    registered = history.get('projects', []) + registered
                payload = {"projects": build_workbench(tasks, registered, (query.get('scope') or ['active'])[0]), "history": history, "history_access": history_access}
                revision = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:20]
                if (query.get('revision') or [''])[0] == revision:
                    return {'unchanged': True, 'revision': revision}
                return {**payload, 'revision': revision}
            if path.startswith('/api/codex-history'):
                if not history_access:
                    raise ApiError(HTTPStatus.FORBIDDEN, '本机历史仅允许通过回环地址访问的管理员读取')
                if path == '/api/codex-history/sync' and method == 'POST':
                    return control.codex_history.sync()
                if path == '/api/codex-history/status' and method == 'GET':
                    return control.codex_history.status()
                if len(parts) == 4 and parts[3] == 'page' and method == 'GET':
                    return control.codex_history.page(ctx['name'], parts[2], (query.get('cursor') or [''])[0])
                if len(parts) == 4 and parts[3] == 'organize' and method == 'PATCH':
                    return {'task': control.codex_history.organize(ctx['name'], parts[2], self._read_json())}
                raise ApiError(HTTPStatus.NOT_FOUND, '未知历史接口')
            if path.startswith('/api/storage'):
                if not history_access:
                    raise ApiError(HTTPStatus.FORBIDDEN, '本机存储仅允许通过回环地址访问的管理员管理')
                registered = control.platform_db.list_projects(ctx['name']) + control.codex_history.status().get('projects', [])
                paths = {str(Path(p['path']).expanduser().resolve()): p['name'] for p in registered if p.get('path')}
                for task in control.store.project_tasks():
                    folder = (task.get('metadata', {}).get('workspace') or {}).get('project_dir')
                    if folder:
                        paths[str(Path(folder).expanduser().resolve())] = project_label(folder)
                protected = {str(control.codex_history.home): 'Codex App 历史与配置', str(control.settings.data_dir.resolve()): '工作台数据'}
                if path == '/api/storage' and method == 'GET':
                    return {'locations': [{'path': p, 'name': n, 'protected': p in protected} for p, n in {**paths, **protected}.items()]}
                if path == '/api/storage/scan' and method == 'POST':
                    folder = str(Path(str(self._read_json().get('path') or '')).expanduser().resolve())
                    if folder not in paths and folder not in protected:
                        raise ValueError('只能扫描已登记的项目或数据目录')
                    cleanup = folder in paths and not any(Path(folder).is_relative_to(p) or Path(p).is_relative_to(folder) for p in protected)
                    return control.storage.scan(folder, allow_cleanup=cleanup)
                if path == '/api/storage/trash' and method == 'POST':
                    data = self._read_json()
                    with control.manager._admission_lock:
                        active_paths = [(t.get('metadata', {}).get('workspace') or {}).get('project_dir') for t in control.store.project_tasks() if t['status'] in {'running', 'queued', 'pending', 'waiting_recovery'}]
                        return control.storage.trash(str(data.get('plan_id') or ''), data.get('paths'), active_paths=[p for p in active_paths if p])
                raise ApiError(HTTPStatus.NOT_FOUND, '未知存储接口')
            if path == "/api/projects" and method == "POST":
                data = self._read_json()
                requested = str(data.get("path") or "").strip()
                if not requested:
                    raise ValueError("请输入项目目录")
                create = bool(data.get('create', False))
                if ctx.get("is_admin") and control.settings.mode in {"local", "local-mac", "local-win"}:
                    if create and not Path(requested).expanduser().exists():
                        candidate = Path(requested).expanduser().resolve()
                        resolve_local_folder(control.settings, str(candidate.parent), control.local_folder_grants)
                        candidate.mkdir(exist_ok=True)

                    _, folder = resolve_local_folder(control.settings, requested, control.local_folder_grants)
                    path_value = str(folder)
                else:
                    workspace = resolve_workspace(control.settings, {"workspace": {"project_dir": requested, "auto_create": create}}, control.ui_settings, ctx, group=group_policy(control, ctx.get('group', 'default')))
                    path_value = workspace['project_dir']
                return {"project": control.platform_db.save_project(ctx['name'], path_value, project_label(path_value))}
            if path == "/api/projects" and method == "GET":
                projects = {}
                for task in control.store.project_tasks():
                    if not can_access_task(task, ctx):
                        continue
                    workspace = task.get("metadata", {}).get("workspace") or {}
                    key = str(workspace.get("project_dir") or "")
                    project = projects.setdefault(project_identity(key), {"path": key, "name": project_label(key) if key else "未归类项目", "total": 0, "running": 0, "updated_at": ""})
                    project["total"] += 1
                    project["running"] += task["status"] in {"running", "queued"}
                    project["updated_at"] = max(project["updated_at"], task["updated_at"])
                return {"projects": sorted(projects.values(), key=lambda item: item["updated_at"], reverse=True)}
            if path == "/api/project-sessions" and method == "GET":
                project = (query.get("project") or [""])[0]
                offset = max(0, int((query.get("offset") or ["0"])[0]))
                tasks = [task for task in control.store.project_tasks() if can_access_task(task, ctx)
                         and project_identity(str((task.get("metadata", {}).get("workspace") or {}).get("project_dir") or "")) == project_identity(project)]
                search = (query.get("q") or [""])[0].casefold()
                if search:
                    tasks = [task for task in tasks if search in (task["title"] + " " + task["prompt"]).casefold()]
                tasks.sort(key=lambda task: task["updated_at"], reverse=True)
                return {"tasks": tasks[offset:offset+50], "total": len(tasks), "offset": offset}
            if path == "/api/prompts" and method == "GET":
                return {"prompts": control.platform_db.list_prompts(ctx["name"])}
            if path == "/api/prompts" and method == "POST":
                return {"prompt": control.platform_db.save_prompt(ctx["name"], self._read_json())}
            if len(parts) == 3 and parts[:2] == ["api", "prompts"]:
                if method == "PATCH":
                    return {"prompt": control.platform_db.save_prompt(ctx["name"], self._read_json(), parts[2])}
                if method == "DELETE":
                    return {"archived": control.platform_db.archive_prompt(ctx["name"], parts[2])}
            if path == "/api/capacity" and method == "GET":
                return control.manager.capacity_status()
            if path == "/api/config":
                return {
                    "windows_terminal_available": windows_terminal_available(),
                    "mode": control.settings.mode,
                    "host": control.settings.host,
                    "port": control.settings.port,
                    "public_url": control.settings.public_url,
                    "namespace": control.settings.namespace,
                    "runner_image": control.settings.runner_image,
                    "default_command": control.ui_settings.get("default_command") or control.settings.default_command,
                    "workspace_root": str(control.settings.workspace_root),
                    "workspace_host_root": str(control.settings.workspace_host_root) if control.settings.workspace_host_root else "",
                    "model_name_map": MODEL_NAME_MAP,
                    "service_account": control.settings.service_account,
                    "node_selector": control.settings.node_selector,
                    "node_provision_mode": control.settings.node_provision_mode,
                    "node_provision_command": control.settings.node_provision_command,
                    "traffic_monitor_enabled": control.settings.traffic_monitor_enabled,
                    "session_stall_timeout_seconds": control.settings.session_stall_timeout_seconds,
                    "ui_settings": control.ui_settings,
                    "recovery_scheduler": control.recovery_scheduler,
                    "mac_worker": control.mac_worker_status() if control.settings.mode == "local-mac" else None,
                    "local_task_import_enabled": control.settings.mode in {"local-mac", "local-win"} or (control.settings.mode == "local" and not control.settings.docker_mode_enabled),
                    "local_folder_roots": [str(item) for item in local_folder_roots(control.settings)] if ctx.get("is_admin") else [],
                    "user": ctx,
                }
            if path == "/api/mac-worker" and method == "GET":
                return {"worker": control.mac_worker_status()}
            if path == "/api/mac-worker/upgrade" and method == "POST":
                if not ctx.get("is_admin"):
                    raise ApiError(HTTPStatus.FORBIDDEN, "only admins can upgrade the mac worker")
                if control.settings.mode != "local-mac":
                    raise ApiError(HTTPStatus.CONFLICT, "Mac Worker upgrade requires local-mac mode")
                return control.upgrade_mac_worker()
            if path == "/api/settings" and method == "GET":
                return {"settings": control.ui_settings}
            if path == "/api/settings" and method == "POST":
                if not ctx.get("is_admin"):
                    raise ApiError(HTTPStatus.FORBIDDEN, "only admins can change platform settings")
                control.ui_settings = save_ui_settings(control.settings, self._read_json())
                control.manager._throughput_sched.set_max_concurrent(int(control.ui_settings["throughput_max_concurrent"]))
                control.manager._session_policy.stall_timeout_seconds = max(1.0, float(control.ui_settings.get("session_stall_timeout_seconds") or 300))
                control.manager._throughput_sched.set_beast_mode(bool(control.ui_settings.get("throughput_beast_mode")))
                return {"settings": control.ui_settings}
            if path == "/api/users" and method == "GET":
                control.ui_settings["users"] = control.platform_db.list_users()
                return {"users": control.ui_settings["users"], "current": ctx}
            if path == "/api/users" and method == "POST":
                if not ctx.get("is_admin"):
                    raise ApiError(HTTPStatus.FORBIDDEN, "only admins can manage users")
                data = self._read_json()
                users = data.get("users") if isinstance(data.get("users"), list) else []
                updated_users = control.platform_db.replace_users(users)
                control.platform_db.add_audit(ctx["name"], "users.replace", "users", "all", "updated platform users", {"count": len(updated_users)})
                sync_users_setting(control)
                return {"users": updated_users, "current": ctx}
            if path == "/api/git-accounts" and method == "GET":
                accounts = control.platform_db.list_git_accounts(ctx["name"], include_all=bool(ctx.get("is_admin")))
                return {"accounts": accounts}
            if path == "/api/git-accounts" and method == "POST":
                data = self._read_json()
                account = control.platform_db.upsert_git_account(data, ctx)
                control.platform_db.add_audit(ctx["name"], "git_account.upsert", "git_account", account["id"], "configured git account", {"owner": account["owner"], "provider": account["provider"], "status": account["status"]})
                return {"account": account}
            if len(parts) == 4 and parts[1] == "git-accounts" and parts[3] == "test" and method == "POST":
                account_id = parts[2]
                account = require_git_account_access(control.platform_db.get_git_account(account_id), ctx)
                result = validate_git_account(account)
                control.platform_db.add_audit(ctx["name"], "git_account.test", "git_account", account_id, "tested git account configuration", {"ok": result["ok"], "status": result["status"]})
                return {"account": account, "result": result}
            if len(parts) == 3 and parts[1] == "git-accounts" and method == "DELETE":
                account_id = parts[2]
                account = require_git_account_access(control.platform_db.get_git_account(account_id), ctx)
                deleted = control.platform_db.delete_git_account(account_id)
                control.platform_db.add_audit(ctx["name"], "git_account.delete", "git_account", account_id, "deleted git account", {"owner": account["owner"], "provider": account["provider"]})
                return {"deleted": True, "account": deleted}
            if path == "/api/platform-audit" and method == "GET":
                limit = int((query.get("limit") or ["200"])[0])
                actor = (query.get("actor") or [None])[0]
                if not ctx.get("is_admin"):
                    actor = ctx["name"]
                return {
                    "records": control.platform_db.list_audit(
                        limit=limit,
                        actor=actor,
                        action=(query.get("action") or [None])[0],
                        target_type=(query.get("target_type") or [None])[0],
                        target_id=(query.get("target_id") or [None])[0],
                    )
                }
            if path == "/api/database/health" and method == "GET":
                if not ctx.get("is_admin"):
                    raise ApiError(HTTPStatus.FORBIDDEN, "only admins can inspect database health")
                return {"database": control.platform_db.health()}
            if path == "/api/ops" and method == "GET":
                return collect_ops(control, ctx)
            if path == "/api/groups" and method == "GET":
                return {"groups": control.platform_db.list_groups()}
            if path == "/api/groups" and method == "POST":
                if not ctx.get("is_admin"):
                    raise ApiError(HTTPStatus.FORBIDDEN, "only admins can manage groups")
                data = self._read_json()
                groups = data.get("groups") if isinstance(data.get("groups"), list) else []
                require_group_replacement_safe(control, groups)
                updated = control.platform_db.replace_groups(groups)
                control.platform_db.add_audit(ctx["name"], "groups.replace", "groups", "all", "updated platform groups", {"count": len(updated)})
                return {"groups": updated}
            if path == "/api/alert-rules" and method == "GET":
                return {"rules": control.platform_db.list_alert_rules()}
            if path == "/api/alert-rules" and method == "POST":
                if not ctx.get("is_admin"):
                    raise ApiError(HTTPStatus.FORBIDDEN, "only admins can manage alert rules")
                rule = control.platform_db.upsert_alert_rule(self._read_json())
                control.platform_db.add_audit(ctx["name"], "alert_rule.upsert", "alert_rule", rule["id"], "updated alert rule", {"metric": rule["metric"], "severity": rule["severity"]})
                return {"rule": rule}
            if len(parts) == 3 and parts[1] == "alert-rules" and method == "DELETE":
                if not ctx.get("is_admin"):
                    raise ApiError(HTTPStatus.FORBIDDEN, "only admins can manage alert rules")
                rule_id = parts[2]
                deleted = control.platform_db.delete_alert_rule(rule_id)
                if not deleted:
                    raise ApiError(HTTPStatus.NOT_FOUND, "alert rule not found")
                control.platform_db.add_audit(ctx["name"], "alert_rule.delete", "alert_rule", rule_id, "deleted alert rule", {"metric": deleted["metric"]})
                return {"deleted": True, "rule": deleted}
            if path == "/api/alerts" and method == "GET":
                include_resolved = (query.get("include_resolved") or ["false"])[0].lower() in {"1", "true", "yes"}
                refresh_alert_events(control, ctx)
                return {"alerts": control.platform_db.list_alert_events(include_resolved=include_resolved), "rules": control.platform_db.list_alert_rules()}
            if len(parts) == 4 and parts[1] == "alerts" and parts[3] == "ack" and method == "POST":
                event_id = parts[2]
                event = control.platform_db.acknowledge_alert_event(event_id, ctx["name"])
                if not event:
                    raise ApiError(HTTPStatus.NOT_FOUND, "alert not found")
                control.platform_db.add_audit(ctx["name"], "alert.ack", "alert", event_id, "acknowledged alert", {"severity": event["severity"]})
                return {"alert": event}
            if path == "/api/auth-status" and method == "GET":
                control.auth_probe_status = codex_auth_status(control, run_probe=False)
                return {"auth": control.auth_probe_status}
            if path == "/api/validate-model" and method == "POST":
                body = self._read_json()
                model = str(body.get("model") or "").strip()
                if not model:
                    return {"ok": False, "error": "model name is empty"}
                # Check if model name is valid format (non-empty, reasonable chars)
                import re as _re
                if not _re.match(r"^[a-zA-Z0-9][a-zA-Z0-9._-]+$", model):
                    return {"ok": False, "error": f"invalid model name format: {model}"}
                return {"ok": True, "model": model, "note": "model name accepted; connection will be validated at task runtime"}
            if path == "/api/auth-probe" and method == "POST":
                data = self._read_json()
                model = str(data.get("model") or control.ui_settings.get("api_probe_model") or "gpt-5.6-luna")
                control.auth_probe_status = codex_auth_status(control, run_probe=True, model=model)
                control.recovery_scheduler["last_probe_at"] = time.time()
                control.recovery_scheduler["last_probe_ok"] = bool(control.auth_probe_status.get("ok"))
                return {"auth": control.auth_probe_status}
            if path == "/api/settings/import-codex" and method == "POST":
                if not ctx.get("is_admin"):
                    raise ApiError(HTTPStatus.FORBIDDEN, "only admins can import platform Codex config")
                data = self._read_json()
                source = str(data.get("source_path") or discover_external_codex_path())
                source_path = Path(source).expanduser()
                hostpath_allowed = control.settings.mode == "kubectl" and source_path.is_absolute()
                if not hostpath_allowed and (not source_path.exists() or not source_path.is_dir()):
                    raise ApiError(HTTPStatus.BAD_REQUEST, f".codex path not found: {source_path}")
                next_settings = dict(control.ui_settings)
                next_settings.update(
                    {
                        "use_external_codex_config": True,
                        "external_codex_path": str(source_path.resolve()),
                        "codex_mount_path": str(data.get("mount_path") or next_settings.get("codex_mount_path") or "/root/.codex"),
                    }
                )
                control.ui_settings = save_ui_settings(control.settings, next_settings)
                return {"settings": control.ui_settings}
            if path == "/api/workspaces" and method == "GET":
                requested = (query.get("path") or [""])[0]
                owner_name = (query.get("owner") or [ctx["name"]])[0]
                if not ctx.get("is_admin"):
                    owner_name = ctx["name"]
                user = next((item for item in control.platform_db.list_users() if item.get("name") == owner_name), None)
                owner = user or {"name": owner_name, "role": "user", "group": (query.get("group") or [ctx.get("group") or "default"])[0]}
                group = group_policy(control, str(owner.get("group") or ctx.get("group") or "default"))
                return list_workspace_dirs(control.settings, control.ui_settings, requested, ctx=ctx, owner=owner, group=group)
            if path == "/api/local-folders" and method == "GET":
                if not ctx.get("is_admin"):
                    raise ApiError(HTTPStatus.FORBIDDEN, "only admins can browse local folders")
                native_local = control.settings.mode in {"local-mac", "local-win"} or (control.settings.mode == "local" and not control.settings.docker_mode_enabled)
                if not native_local:
                    raise ApiError(HTTPStatus.CONFLICT, "local task import requires a native local runner")
                return list_local_folders(control.settings, (query.get("path") or [""])[0], control.local_folder_grants)
            if path == "/api/local-folders/choose" and method == "POST":
                if not ctx.get("is_admin"):
                    raise ApiError(HTTPStatus.FORBIDDEN, "only admins can choose local folders")
                if control.settings.mode != "local-mac":
                    raise ApiError(HTTPStatus.CONFLICT, "native Finder selection requires local-mac mode")
                selected = choose_macos_folder()
                folders = selected if isinstance(selected, list) else [selected]
                worker = control.mac_worker_status()
                if not worker.get("ok"):
                    raise ApiError(HTTPStatus.CONFLICT, str(worker.get("error") or "mac worker is unavailable"))
                worker_roots = [Path(str(item)).expanduser().resolve() for item in worker.get("allowed_roots") or []]
                for folder in folders:
                    if not any(root in [folder, *folder.parents] for root in worker_roots):
                        try:
                            worker = control.manager._mac_worker.allow_root(folder)
                        except MacWorkerError as exc:
                            message = str(exc)
                            if "not found" in message.lower():
                                control.mac_worker_upgrade_required = True
                                message = "Mac Worker 版本过旧，所选目录超出当前授权范围；请更新并重启 Worker 后重试"
                            raise ApiError(HTTPStatus.CONFLICT, message) from exc
                        worker_roots = [Path(str(item)).expanduser().resolve() for item in worker.get("allowed_roots") or []]
                    control.local_folder_grants.add(folder)
                paths = [str(folder) for folder in folders]
                return {"path": paths[0], "paths": paths, "worker": worker, "granted": True}
            if path == "/api/metrics":
                return collect_metrics(control, ctx)
            if path == "/api/recovery-scheduler":
                return {"scheduler": control.recovery_scheduler, "auth": control.auth_probe_status}
            if path == "/api/throughput":
                return control.throughput_status()
            if path == "/api/scheduler-mode" and method == "GET":
                return {
                    "mode": "beast" if control.ui_settings.get("throughput_beast_mode") else "normal",
                    "locked": control.settings.mode == "local-win",
                    "recovery_scheduler": control.recovery_scheduler,
                    "throughput": control.throughput_status(),
                }
            if path == "/api/scheduler-mode" and method == "POST":
                if not ctx.get("is_admin"):
                    raise ApiError(HTTPStatus.FORBIDDEN, "only admins can change scheduler mode")
                mode = control.set_scheduler_mode(str(self._read_json().get("mode") or "normal"))
                return {
                    "mode": mode,
                    "locked": control.settings.mode == "local-win",
                    "recovery_scheduler": control.recovery_scheduler,
                    "throughput": control.throughput_status(),
                }
            if path == "/api/throughput/beast" and method == "POST":
                if not ctx.get("is_admin"):
                    raise ApiError(HTTPStatus.FORBIDDEN, "only admins can change throughput settings")
                body = self._read_json()
                control.ui_settings = save_ui_settings(control.settings, {"throughput_beast_mode": bool(body.get("enabled"))})
                control.manager._throughput_sched.set_beast_mode(bool(body.get("enabled")))
                return control.throughput_status()
            if path == "/api/throughput/config" and method == "POST":
                if not ctx.get("is_admin"):
                    raise ApiError(HTTPStatus.FORBIDDEN, "only admins can change throughput settings")
                body = self._read_json()
                changes = {key: body[key] for key in (
                    "throughput_max_concurrent", "throughput_min_concurrent", "throughput_probe_interval",
                    "throughput_scheduler_enabled", "local_docker_mode", "local_keep_one_running",
                ) if key in body}
                control.ui_settings = save_ui_settings(control.settings, changes)
                control.manager._throughput_sched.set_max_concurrent(control.ui_settings["throughput_max_concurrent"])
                control.manager._throughput_sched.set_min_concurrent(control.ui_settings["throughput_min_concurrent"])
                return control.throughput_status()
            if path == "/api/audit":
                limit = int((query.get("limit") or ["200"])[0])
                return collect_audit(control, limit=limit, ctx=ctx)
            if path == "/api/stats":
                window = (query.get("window") or [str(control.ui_settings.get("stats_window") or "5m")])[0]
                return collect_stats(control, window, ctx=ctx)
            if path == "/api/tasks" and method == "GET":
                status = (query.get("status") or [None])[0]
                limit = int((query.get("limit") or ["100"])[0])
                tasks = [task for task in control.store.list_tasks(status=status, limit=limit) if can_access_task(task, ctx)]
                return {"tasks": tasks}
            if path == "/api/tasks/import-local" and method == "POST":
                if not ctx.get("is_admin"):
                    raise ApiError(HTTPStatus.FORBIDDEN, "only admins can import local Codex tasks")
                native_local = control.settings.mode in {"local-mac", "local-win"} or (control.settings.mode == "local" and not control.settings.docker_mode_enabled)
                if not native_local:
                    raise ApiError(HTTPStatus.CONFLICT, "local task import requires a native local runner")
                body = self._read_json()
                goal_enabled = control_policy({'auto_continue_goal': body.get('auto_continue_goal', True)})['auto_continue_goal']
                root, folder = resolve_local_folder(control.settings, str(body.get("project_dir") or ""), control.local_folder_grants)
                session_mode = "new" if str(body.get("session_mode") or "latest").lower() == "new" else "latest"
                # latest imports resume the continuous goal loop; plain /resume exits after one turn
                # when the local session already finished a turn and does not auto-continue.
                if session_mode == "new":
                    prompt = str(body.get("prompt") or "").strip()
                else:
                    resume_prompt = "/goal resume" if goal_enabled else "/resume"
                    prompt = str(body.get("prompt") or "").strip() or resume_prompt
                if session_mode == "new" and not prompt:
                    raise ApiError(HTTPStatus.BAD_REQUEST, "prompt is required when creating a new local session")
                if control.settings.mode == "local-mac":
                    worker = control.mac_worker_status()
                    if not worker.get("ok"):
                        raise ApiError(HTTPStatus.CONFLICT, str(worker.get("error") or "mac worker is unavailable"))
                    worker_roots = [Path(str(item)).expanduser().resolve() for item in worker.get("allowed_roots") or []]
                    if not any(item in [folder, *folder.parents] for item in worker_roots):
                        raise ApiError(HTTPStatus.CONFLICT, "selected folder is not allowed by the mac worker")
                command_source = str(control.ui_settings.get("default_command") or control.settings.default_command)
                command = command_source
                if session_mode == "latest":
                    from .codex_adapter.launch import valid_session_id
                    identity = valid_session_id(body.get("session_id"))
                    if not identity:
                        candidates = [t for t in control.store.project_tasks() if can_access_task(t, ctx)
                                      and Path(str((t.get("metadata", {}).get("workspace") or {}).get("project_dir") or ".")).resolve() == folder
                                      and valid_session_id((t.get("metadata", {}).get("runtime") or {}).get("cli_session_id"))]
                        if candidates:
                            latest = max(candidates, key=lambda t: (t["updated_at"], t["id"]))
                            identity = latest["metadata"]["runtime"]["cli_session_id"]
                    if not identity:
                        raise ApiError(HTTPStatus.CONFLICT, "此目录没有已保存的精确会话 ID，请提供 session_id 或选择新会话")
                    command = recovery_command(command_source, identity, windows=control.settings.mode == "local-win")
                task_owner_payload = user_payload(ctx)
                require_group_capacity(control, task_owner_payload, ctx, action="import_local")
                recover_delay = control.ui_settings.get("recover_delay_seconds")
                task_data = {
                    "title": str(body.get("title") or folder.name or "local-codex-task"),
                    "prompt": prompt,
                    "command": command,
                    "model": str(body.get("model") or control.ui_settings.get("default_model") or "gpt-5.6-luna"),
                    "reasoning_effort": str(body.get("reasoning_effort") or control.ui_settings.get("default_reasoning_effort") or "high"),
                    "fast_mode": bool(body.get("fast_mode", control.ui_settings.get("default_fast_mode", False))),
                    "managed": True,
                    "auto_restart": bool(control.ui_settings.get("auto_recover_enabled", True)),
                    "recover_delay_seconds": int(60 if recover_delay in (None, "") else recover_delay),
                    "resume_command": body.get("resume_command"),
                    "auto_continue_goal": goal_enabled,
                    "workspace": {
                        "project_dir": str(folder),
                        "control_dir": str(folder),
                        "root": str(root),
                        "host_root": str(root),
                        "auto_create": False,
                        "created": False,
                        "exists": True,
                        "mount_path": "/workspace",
                    },
                    "user": task_owner_payload,
                    "imported_local_task": True,
                    "resume_latest": session_mode == "latest",
                    "local_session_mode": session_mode,
                    "local_source_path": str(folder),
                }
                task = control.manager.create_and_start(task_data)
                action = "resumed latest local Codex session" if session_mode == "latest" else "created local Codex session"
                control.platform_db.add_audit(ctx["name"], "task.import_local", "task", task.id, action, {"project_dir": str(folder), "session_mode": session_mode})
                return {"task": task.to_dict(), "resume_latest": session_mode == "latest", "session_mode": session_mode}
            if path == "/api/tasks" and method == "POST":
                data = self._read_json()
                data.pop("conversation_id", None)
                data.update(control_policy({key: data[key] for key in ("goal", "auto_continue_goal", "auto_restart", "max_restart_attempts", "recover_delay_seconds", "start_at", "stop_at", "run_for_seconds") if key in data}))
                data["model"] = str(data.get("model") or control.ui_settings.get("default_model") or "gpt-5.6-luna")
                data["reasoning_effort"] = str(data.get("reasoning_effort") or control.ui_settings.get("default_reasoning_effort") or "high")
                data["fast_mode"] = bool(data.get("fast_mode", control.ui_settings.get("default_fast_mode", False)))
                data["managed"] = bool(data.get("managed", True))
                data.setdefault("auto_continue_goal", data["managed"] and data.get("auto_restart") is not False)
                data["auto_restart"] = bool(data.get("auto_restart", control.ui_settings.get("auto_recover_enabled", True)))
                data["user"] = task_owner_from_payload(data, ctx)
                recover_delay = control.ui_settings.get("recover_delay_seconds")
                data["recover_delay_seconds"] = int(data.get("recover_delay_seconds", 60 if recover_delay in (None, "") else recover_delay))
                owner_group = group_policy(control, str(data["user"].get("group") or ctx.get("group") or "default"))
                requested = str((data.get("workspace") or {}).get("project_dir") or "")
                native = control.settings.mode in {"local-mac", "local-win"} or (control.settings.mode == "local" and not control.settings.docker_mode_enabled)
                registered = {project_identity(p['path']) for p in control.platform_db.list_projects(ctx['name'])}
                if native and ctx.get("is_admin") and project_identity(requested) in registered:
                    _, folder = resolve_local_folder(control.settings, requested, control.local_folder_grants)
                    data['workspace'] = {'project_dir': str(folder), 'control_dir': str(folder), 'exists': True, 'auto_create': False}
                else:
                    data["workspace"] = resolve_workspace(control.settings, data, control.ui_settings, ctx, group=owner_group)
                git_account = resolve_task_git_account(control, data, ctx)
                if git_account:
                    data["git_account"] = git_account
                if control.ui_settings.get("default_command") and not data.get("command"):
                    data["command"] = control.ui_settings["default_command"]
                if control.ui_settings.get("use_external_codex_config"):
                    data["codex_config"] = {
                        "enabled": True,
                        "source_path": control.ui_settings.get("external_codex_path"),
                        "mount_path": control.ui_settings.get("codex_mount_path") or "/root/.codex",
                    }
                if float(data.get("start_at") or 0) > time.time():
                    data["launch_mode"] = "scheduled"
                    data["start_immediately"] = False
                if data.get("start_immediately") is False:
                    task = control.manager.create_task_record(data)
                    control.platform_db.add_audit(ctx["name"], "task.create", "task", task.id, "created task without starting", {"owner": data["user"].get("name")})
                    return {"task": task.to_dict()}
                require_group_capacity(control, data["user"], ctx, action="create_start")
                task = control.manager.create_and_start(data)
                control.platform_db.add_audit(ctx["name"], "task.create_start", "task", task.id, "created and started task", {"owner": data["user"].get("name")})
                return {"task": task.to_dict()}
            if len(parts) >= 3 and parts[1] == "tasks":
                task_id = parts[2]
                if len(parts) == 3 and method == "GET":
                    task = control.store.get_task(task_id)
                    require_task_access(task, ctx)
                    return {"task": task.to_dict(include_events=True)}
                if len(parts) == 3 and method == "PATCH":
                    task = control.store.get_task(task_id)
                    require_task_access(task, ctx)
                    data = self._read_json()
                    metadata = {}
                    for key in ("command", "network", "node", "codex_config", "workspace", "model", "model_name", "reasoning_effort", "fast_mode", "managed", "auto_restart", "recover_delay_seconds", "resume_command", "cpu_limit", "memory_limit"):
                        if key in data:
                            metadata[key] = data[key]
                    if 'prompt' in data and has_goal_command(str(data['prompt'])) and not task.metadata.get('terminal_mode'):
                        metadata.update(auto_continue_goal=True, auto_restart=True, resume_command='/goal resume')
                    if "git_account_id" in data or "git_account" in data:
                        git_account = resolve_task_git_account(control, data, ctx)
                        metadata["git_account"] = git_account
                    if "user" in data and ctx.get("is_admin") and isinstance(data.get("user"), dict):
                        metadata["user"] = task_owner_from_payload(data, ctx)
                    updated = control.store.update_task_fields(
                        task_id,
                        title=str(data["title"]) if "title" in data else None,
                        prompt=str(data["prompt"]) if "prompt" in data else None,
                        metadata=metadata,
                        message="task edited by operator",
                    )
                    control.platform_db.add_audit(ctx["name"], "task.patch", "task", task_id, "edited task", {"fields": sorted(data.keys())})
                    return {"task": updated.to_dict(include_events=True)}
                if len(parts) == 3 and method == "DELETE":
                    task = control.store.get_task(task_id)
                    require_task_access(task, ctx)
                    if task.pod_name:
                        try:
                            control.manager.stop_task(task_id)
                        except Exception:
                            pass
                    deleted = control.store.delete_task(task_id)
                    control.platform_db.add_audit(ctx["name"], "task.delete", "task", task_id, "deleted task", {"title": deleted.title})
                    return {"deleted": True, "task": deleted.to_dict(include_events=False)}
                if len(parts) == 4 and parts[3] == "terminal" and method == "GET":
                    task = control.store.get_task(task_id)
                    require_task_access(task, ctx)
                    cursor = int((query.get("cursor") or ["0"])[0])
                    epoch = (query.get("epoch") or [""])[0]
                    if control.settings.mode == "local-mac":
                        result = control.manager._mac_worker.terminal(task_id, cursor, epoch)
                    else:
                        from .terminal_runtime import terminal_hub
                        result = terminal_hub.read(task_id, cursor, epoch)
                    return {**result, "status": task.status, "title": task.title}
                if len(parts) == 4 and parts[3] == "stream" and method == "GET":
                    require_task_access(control.store.get_task(task_id), ctx)
                    return control.store.read_stream(task_id, (query.get("cursor") or [""])[0])
                if len(parts) == 4 and parts[3] == "logs" and method == "GET":
                    task = control.store.get_task(task_id)
                    require_task_access(task, ctx)
                    return {"events": [event.to_dict() for event in task.events]}
                if len(parts) == 4 and parts[3] == 'organize' and method in {'PATCH','DELETE'}:
                    with control.manager._admission_lock:
                        source = control.store.get_task(task_id)
                        require_task_access(source, ctx)
                        key = conversation_key(source.to_dict())
                        group = [t for t in control.store.project_tasks() if conversation_key(t) == key and can_access_task(t, ctx)]
                        data = self._read_json()
                        if any(t['status'] in {'running','queued','waiting_recovery','pending'} for t in group):
                            raise ApiError(HTTPStatus.CONFLICT, '请先停止任务或取消预约，再整理会话')
                        metadata = {}
                        if method == 'DELETE':
                            metadata['deleted_at'] = time.time()
                        if data.get('restore'):
                            metadata.update(deleted_at=0, archived=False)
                        if 'archived' in data:
                            metadata['archived'] = bool(data['archived'])
                        if 'project' in data:
                            target = project_identity(str(data['project']))
                            registered = {project_identity(p['path']) for p in control.platform_db.list_projects(ctx['name'])}
                            if target not in registered:
                                raise ValueError('请先添加目标项目文件夹')
                            # Revalidate filesystem location, never move project files.
                            if ctx.get('is_admin') and control.settings.mode in {'local','local-mac','local-win'}:
                                resolve_local_folder(control.settings, target, control.local_folder_grants)
                            else:
                                resolve_workspace(control.settings, {'workspace': {'project_dir':target,'auto_create':False}}, control.ui_settings, ctx, group=group_policy(control,ctx.get('group','default')))
                            metadata['conversation_project'] = target
                        title = str(data['title']).strip()[:200] if 'title' in data else None
                        if title == '':
                            raise ValueError('会话名称不能为空')
                        for turn in group:
                            control.store.update_task_fields(turn['id'], title=title, metadata=metadata, message='conversation organized')
                        control.platform_db.add_audit(ctx['name'],'conversation.organize','task',task_id,'updated conversation',{'fields':list(data),'deleted':method=='DELETE'})
                        return {'ok':True, 'task':control.store.get_task(task_id).to_dict()}
                if len(parts) == 4 and parts[3] == 'prompt' and method == 'PATCH':
                    with control.manager._admission_lock:
                        task = control.store.get_task(task_id)
                        require_task_access(task,ctx)
                        if task.status != 'pending':
                            raise ApiError(HTTPStatus.CONFLICT, '已执行的提示词保留为记录；请复用到输入框后继续会话')
                        data=self._read_json()
                        prompt=str(data.get('prompt') or '').strip()
                        if not prompt: raise ValueError('提示词不能为空')
                        metadata = {}
                        if has_goal_command(prompt) and not task.metadata.get('terminal_mode'):
                            metadata.update(auto_continue_goal=True, auto_restart=True, resume_command='/goal resume')
                        updated=control.store.update_task_fields(task_id,prompt=prompt,metadata=metadata,message='pending prompt edited')
                        return {'task':updated.to_dict()}
                if len(parts) == 4 and parts[3] == "control" and method == "PATCH":
                    with control.manager._admission_lock:
                        task = control.store.get_task(task_id)
                        require_task_access(task, ctx)
                        data = self._read_json()
                        policy = control_policy(data, {key: task.metadata.get(key) for key in ('goal','auto_restart','auto_continue_goal','recover_delay_seconds','max_restart_attempts','start_at','stop_at','run_for_seconds') if key in task.metadata})
                        if task.metadata.get('terminal_mode') and (policy.get('auto_restart') or policy.get('auto_continue_goal')):
                            raise ValueError('交互终端请手动重建；自动管控适用于标准 CLI 会话')
                        if policy.get('auto_continue_goal'):
                            policy.update(auto_restart=True, resume_command='/goal resume')
                        elif 'auto_continue_goal' in data or 'goal' in data:
                            policy['resume_command'] = '/resume'
                        if task.status == 'pending':
                            policy['launch_mode'] = 'scheduled' if policy.get('start_at') else task.metadata.get('launch_mode', 'now')
                        if task.status in {'running','waiting_recovery'} and 'run_for_seconds' in policy:
                            first = (task.metadata.get('runtime') or {}).get('first_started_at') or (task.metadata.get('runtime') or {}).get('started_at') or time.time()
                            policy['runtime'] = {'deadline_at': first+policy['run_for_seconds'] if policy['run_for_seconds'] else 0, 'first_started_at': first}
                        if 'model' in data or 'reasoning_effort' in data:
                            control.manager.configure_pending_execution(task_id, data)
                        updated = control.store.patch_task(task_id, metadata=policy)
                        control.platform_db.add_audit(ctx['name'], 'task.control', 'task', task_id, 'updated goal and recovery policy')
                        return {'task': updated.to_dict()}
                if len(parts) == 4 and parts[3] == "conversation" and method == "GET":
                    task = control.store.get_task(task_id)
                    require_task_access(task, ctx)
                    key = conversation_key(task.to_dict())
                    turns = sorted([t for t in control.store.project_tasks() if can_access_task(t, ctx) and conversation_key(t) == key], key=lambda t: (t['created_at'], t['id']))
                    return {'turns': turns, 'can_resume': bool(resumable_session(task))}
                if len(parts) == 4 and parts[3] == "continue" and method == "POST":
                    with control.manager._admission_lock:
                        source = control.store.get_task(task_id)
                        require_task_access(source, ctx)
                        data = self._read_json()
                        prompt = str(data.get("prompt") or "").strip()
                        if not prompt:
                            raise ApiError(HTTPStatus.BAD_REQUEST, "prompt is required")
                        if source.metadata.get("archived") or source.metadata.get("deleted_at"):
                            raise ApiError(HTTPStatus.CONFLICT, "请先恢复会话，再继续")
                        key = conversation_key(source.to_dict())
                        turns = [t for t in control.store.project_tasks() if conversation_key(t) == key]
                        if any(t['status'] in {'running','queued','waiting_recovery','pending'} for t in turns):
                            raise ApiError(HTTPStatus.CONFLICT, "请先停止当前执行或等待本轮结束")
                        latest = max(turns, key=lambda t:(t['created_at'],t['id']))
                        if latest['id'] != source.id:
                            raise ApiError(HTTPStatus.CONFLICT, "会话已有更新，请刷新后继续")
                        source_owner = source.metadata.get("user") if isinstance(source.metadata.get("user"), dict) else user_payload(ctx)
                        require_group_capacity(control, source_owner, ctx, action="continue")
                        follow_up = {
                            "title": str(data.get("title") or source.title),
                            "prompt": prompt,
                            "command": recovery_command(str(source.metadata.get("command") or control.settings.default_command), resumable_session(source), windows=control.settings.mode == "local-win") if resumable_session(source) else control.settings.default_command,
                            "conversation_id": key,
                            "goal": source.metadata.get('goal', ''),
                            "auto_continue_goal": source.metadata.get('auto_continue_goal', False),
                            "max_restart_attempts": source.metadata.get('max_restart_attempts', 3),
                            "run_for_seconds": source.metadata.get("run_for_seconds", 0),
                            "model": str(data.get("model") or source.metadata.get("model") or control.ui_settings.get("default_model") or "gpt-5.6-luna"),
                            "reasoning_effort": str(data.get("reasoning_effort") or source.metadata.get("reasoning_effort") or control.ui_settings.get("default_reasoning_effort") or "high"),
                            "fast_mode": bool(source.metadata.get("fast_mode", control.ui_settings.get("default_fast_mode", False))),
                            "managed": True,
                            "auto_restart": bool(source.metadata.get("auto_restart", True)),
                            "recover_delay_seconds": source.metadata.get("recover_delay_seconds", 60),
                            "resume_command": source.metadata.get("resume_command", "/resume") if not source.metadata.get('auto_continue_goal') else None,
                            "workspace": dict(source.metadata.get("workspace") or {}),
                            "network": dict(source.metadata.get("network") or {}),
                            "node": dict(source.metadata.get("node") or {}),
                            "codex_config": dict(source.metadata.get("codex_config") or {}),
                            "git_account": dict(source.metadata.get("git_account") or {}),
                            "user": dict(source_owner),
                            "cpu_limit": source.metadata.get("cpu_limit") or "1000m",
                            "memory_limit": source.metadata.get("memory_limit") or "1Gi",
                            "continued_from_task_id": source.id,
                            "continued_from_session_id": source.session_id,
                        }
                        if source.metadata.get('conversation_project'):
                            target=source.metadata['conversation_project']
                            if ctx.get('is_admin') and control.settings.mode in {'local','local-mac','local-win'}:
                                resolve_local_folder(control.settings, target, control.local_folder_grants)
                            else:
                                resolve_workspace(control.settings, {'workspace': {'project_dir':target,'auto_create':False}}, control.ui_settings, ctx, group=group_policy(control,ctx.get('group','default')))
                            follow_up['workspace']={**follow_up['workspace'], 'project_dir':target, 'control_dir':target}
                        follow_up['workbench'] = bool(source.metadata.get('workbench'))
                        policy = control_policy({key:data[key] for key in ('start_at','stop_at','run_for_seconds','auto_continue_goal') if key in data})
                        follow_up.update(policy)
                        if policy.get('start_at', 0) > time.time():
                            follow_up['launch_mode'] = 'scheduled'
                            continued = control.manager.create_task_record(follow_up)
                        else:
                            continued = control.manager.create_and_start(follow_up)
                        control.platform_db.add_audit(ctx["name"], "task.continue", "task", continued.id, "continued task session", {"source_task_id": source.id})
                        return {"task": continued.to_dict(), "source_task_id": source.id}
                if len(parts) == 4 and parts[3] == "audit" and method == "GET":
                    task = control.store.get_task(task_id)
                    require_task_access(task, ctx)
                    audit_enabled = bool(control.ui_settings.get("audit_enabled"))
                    return {
                        "enabled": audit_enabled,
                        "task": task.to_dict(include_events=False),
                        "packets": [event.to_dict() for event in task.events] if audit_enabled else [],
                        "platform_records": control.platform_db.list_audit(limit=200, target_type="task", target_id=task_id),
                    }
                if len(parts) == 4 and parts[3] == "start" and method == "POST":
                    with control.manager._admission_lock:
                        task = control.store.get_task(task_id)
                        require_task_access(task, ctx)
                        data = self._read_json()
                        if 'model' in data or 'reasoning_effort' in data:
                            task = control.manager.configure_pending_execution(task_id, data)
                        require_group_capacity(control, task.metadata.get("user") if isinstance(task.metadata.get("user"), dict) else user_payload(ctx), ctx, action="start")
                        control.store.patch_task(task_id, metadata={"launch_mode": "now", "start_at": 0})
                        started = control.manager.start_task(task_id)
                        control.platform_db.add_audit(ctx["name"], "task.start", "task", task_id, "started task", {"owner": task_owner(started), "status": started.status})
                        return {"task": started.to_dict()}
                if len(parts) == 4 and parts[3] == "resume" and method == "POST":
                    task = control.store.get_task(task_id)
                    require_task_access(task, ctx)
                    require_group_capacity(control, task.metadata.get("user") if isinstance(task.metadata.get("user"), dict) else user_payload(ctx), ctx, action="resume")
                    resumed = control.manager.start_task(task_id)
                    control.platform_db.add_audit(ctx["name"], "task.resume", "task", task_id, "resumed task", {"owner": task_owner(resumed), "status": resumed.status})
                    return {"task": resumed.to_dict()}
                if len(parts) == 4 and parts[3] == "stop" and method == "POST":
                    task = control.store.get_task(task_id)
                    require_task_access(task, ctx)
                    data = self._read_json()
                    reason = str(data.get("reason") or "operator")
                    stopped = control.manager.stop_task(task_id, reason=reason)
                    control.platform_db.add_audit(ctx["name"], "task.stop", "task", task_id, "stopped task", {"reason": reason})
                    return {"task": stopped.to_dict()}
                if len(parts) == 4 and parts[3] == "manifest" and method == "GET":
                    task = control.store.get_task(task_id)
                    require_task_access(task, ctx)
                    return {"manifest": control.manager.manifest_for(task_id)}
            raise ApiError(HTTPStatus.NOT_FOUND, "api route not found")

        def _json(self, payload: dict, status: int = HTTPStatus.OK) -> None:
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self.send_response(int(status))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _static(self, path: str) -> None:
            if path in {"", "/"}:
                path = "/index.html"
            candidate = (WEB_ROOT / path.lstrip("/")).resolve()
            if not candidate.is_relative_to(WEB_ROOT.resolve()) or not candidate.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            body = candidate.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", mimetypes.guess_type(str(candidate))[0] or "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return Handler


def create_server(settings: Settings | None = None) -> ThreadingHTTPServer:
    control = ControlPlane(settings)
    try:
        server = ThreadingHTTPServer((control.settings.host, control.settings.port), make_handler(control))
    except OSError:
        control.close()
        raise
    server.control = control  # type: ignore[attr-defined]
    return server


def serve(server: ThreadingHTTPServer) -> None:
    if os.name == 'nt' and server.control.settings.mode == 'local-win':
        try:
            attach_windows_shutdown_job()
        except OSError:
            logging.exception('无法绑定 Windows 进程组，强制关闭服务时子进程可能存活')
    stopped = False

    def stop_service(_signum, _frame):
        nonlocal stopped
        if not stopped:
            stopped = True
            raise KeyboardInterrupt

    for name in ('SIGINT', 'SIGTERM', 'SIGHUP', 'SIGBREAK'):
        signum = getattr(signal, name, None)
        if signum is not None:
            signal.signal(signum, stop_service)
    host, port = server.server_address
    print(f"Codex task cluster WebUI: http://{host}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stopped = True
        server.server_close()
        server.control.close()


def main() -> None:
    serve(create_server())


if __name__ == "__main__":
    main()
