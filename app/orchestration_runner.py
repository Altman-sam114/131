"""TaskManager bridge for the durable project controller.

Only this adapter dispatches workflow runs. A terminal task status alone is not
proof that a process tree stopped; ambiguous identities deliberately keep leases.
"""
from __future__ import annotations

import json
from datetime import datetime
import os
import shlex
import signal
import subprocess
import threading
import time
from pathlib import Path

from .codex_adapter.events import normalize_event
from .codex_adapter.launch import build_managed_argv, resume_argv
from .platform_compat import command_argv, join_command
from .models import TaskNotFound


def _atomic_json(path, value):
    target = Path(path)
    temporary = target.with_suffix(target.suffix + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
    temporary.replace(target)


def _birth(pid):
    if not pid:
        return ''
    try:
        if Path('/proc').exists():
            return Path(f'/proc/{int(pid)}/stat').read_text().rsplit(')', 1)[1].split()[19]
        return subprocess.run(['ps', '-o', 'lstart=', '-p', str(int(pid))], capture_output=True,
                              text=True, timeout=3, check=False).stdout.strip()
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return ''


class TaskManagerRunner:
    def __init__(self, control):
        self.control = control
        self.manager = control.manager
        self._lock = threading.RLock()
        self._event_cursors = {}

    def _task(self, run):
        ref = run.get('runner_ref')
        if isinstance(ref, dict):
            ref = ref.get('task_id') or ref.get('id')
        if ref:
            try:
                return self.control.store.get_task(ref)
            except TaskNotFound:
                pass
        run_id = run.get('run_id') or run.get('id')
        item = next((t for t in self.control.store.project_tasks()
                     if t.get('metadata', {}).get('orchestration_run_id') == run_id), None)
        return self.control.store.get_task(item['id']) if item else None

    def launch(self, request):
        with self._lock, self.manager._admission_lock:
            task = self._task(request)
            if task is None:
                ctx = request.get('config_snapshot') or {}
                command = self.control.ui_settings.get('default_command') or self.control.settings.default_command
                if ctx.get('resolved'):
                    from .orchestration_api import catalog_context
                    effective = catalog_context(self.control, request['owner'], {**request['project'], 'default_model_ref': ctx})
                    if effective.cache_key() != ctx.get('execution_context_id'):
                        raise ValueError('执行配置已改变，须先重新读取模型目录')
                    command = command_argv(command, windows=self.control.settings.mode == 'local-win')
                    command[0] = ctx.get('binary') or effective.binary
                    if effective.profile and not any(arg in {'-p', '--profile'} for arg in command):
                        command[1:1] = ['--profile', effective.profile]
                # Launch policy canonicalizes all approval/sandbox overrides.
                argv = build_managed_argv(command, model=request.get('model') or ctx.get('model_id'),
                                          reasoning_effort=request.get('effort') or ctx.get('effort'),
                                          model_capabilities=ctx.get('model_capabilities'))
                # The output paths are controller-owned; the agent cannot select them.
                if argv and argv[-1] == '-':
                    argv.pop()
                argv += ['--output-schema', request['output_schema_path'],
                         '--output-last-message', request['result_path']]
                if request.get('session_strategy') == 'resume' and request.get('session_id'):
                    argv = resume_argv(argv, request['session_id'])
                    # resume_argv canonicalizes tuning; restore only advertised effort.
                    argv = build_managed_argv(argv, model=request.get('model'), reasoning_effort=request.get('effort'), model_capabilities=ctx.get('model_capabilities'))
                if not argv or argv[-1] != '-':
                    argv.append('-')
                owner = next((u for u in self.control.platform_db.list_users() if u['name'] == request['owner']), None)
                if not owner:
                    raise ValueError('项目所有者已不存在')
                if not owner.get('role') == 'admin':
                    from .server import group_policy, task_owner
                    maximum = int(group_policy(self.control, owner.get('group', 'default')).get('max_concurrent_tasks') or 1)
                    count = sum(t['status'] in {'running', 'queued'} and task_owner(t) == owner['name']
                                for t in self.control.store.project_tasks())
                    if count >= maximum:
                        raise ValueError('等待用户并发额度')
                if self.manager.capacity_status()['available'] <= 0:
                    raise ValueError('等待运行容量')
                data = dict(title=request.get('task', {}).get('title') or request['task_id'],
                            prompt=request['prompt'], command=join_command(argv, windows=self.control.settings.mode == 'local-win'), managed=False,
                            managed_argv=argv, workbench=True, auto_restart=False, auto_continue_goal=False,
                            model=request.get('model') or ctx.get('model_id') or '',
                            reasoning_effort=request.get('effort') or '',
                            workspace={'project_dir': request['workspace'], 'control_dir': request['workspace']},
                            user=owner, controller_owner='project_orchestrator',
                            orchestration_run_id=request['run_id'], orchestration_project_id=request['project_id'],
                            orchestration_task_id=request['task_id'], orchestration_generation=request['controller_generation'],
                            execution_context=ctx, model_capabilities=ctx.get('model_capabilities') or {},
                            launch_mode='now')
                home = ctx.get('codex_home')
                if home:
                    data['network'] = {'env': {'CODEX_HOME': home}}
                task = self.manager.create_task_record(data)
                self.control.store.flush()
            if task.status == 'pending':
                task = self.manager.start_task(task.id)
            process = self.manager._processes.get(task.id)
            request_path = Path(request['request_path'])
            receipt = {'run_id': request['run_id'], 'task_id': task.id,
                       'pid': process.pid if process else None,
                       'birth': _birth(process.pid) if process else '',
                       'mode': self.control.settings.mode, 'accepted_at': time.time()}
            _atomic_json(request_path.parent / 'launch-receipt.json', receipt)
            return {'runner_ref': task.id, 'session_id': (task.metadata.get('runtime') or {}).get('cli_session_id') or '', 'status': 'starting', 'receipt': receipt}

    def _stopped(self, task, request):
        mode = self.control.settings.mode
        if mode == 'local-mac':
            try:
                snapshot = self.manager._mac_worker.inspect(task.id)
                return snapshot.get('process_stopped') is True
            except Exception:
                return False
        process = self.manager._processes.get(task.id)
        if process:
            if process.poll() is None:
                return False
            if os.name != 'nt':
                try:
                    os.killpg(process.pid, 0)
                    return False
                except ProcessLookupError:
                    return True
                except PermissionError:
                    return False
            return True
        receipt_path = Path(request['request_path']).parent / 'launch-receipt.json'
        try:
            receipt = json.loads(receipt_path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            # A persisted pending record has never acquired execution identity.
            return task.status == 'pending'
        pid = receipt.get('pid')
        if not pid:
            return False
        born = _birth(pid)
        if born:
            return False  # Includes PID reuse: uncertain descendants require reconciliation.
        if os.name != 'nt':
            try:
                os.killpg(int(pid), 0)
                return False
            except ProcessLookupError:
                return True
            except (PermissionError, OSError):
                return False
        return False

    def inspect(self, run):
        with self._lock:
            request = run.get('request') or run
            task = self._task(run)
            if task is None:
                # Safe retry is possible only before a launch was acknowledged.
                launch_path = Path(request['request_path']).parent / 'launch-receipt.json'
                return {'status': 'unknown', 'stopped': False} if launch_path.exists() else {'status': 'not_started', 'stopped': True, 'never_started': True}
            runtime = task.metadata.get('runtime') or {}
            stopped = self._stopped(task, request)
            normalized = []
            errors = []
            for event in task.events:
                item = event.to_dict() if hasattr(event, 'to_dict') else event
                data = normalize_event(item.get('message', ''), run_id=request['run_id'], session_id=task.session_id or '')
                if data:
                    data['id'] = item.get('id')
                    try:
                        data['observed_at'] = datetime.fromisoformat(item['timestamp'].replace('Z', '+00:00')).timestamp()
                    except (KeyError, ValueError):
                        pass
                    normalized.append(data)
                    if data.get('type') == 'execution_error' and data.get('terminal'):
                        errors.append(data)
            status = 'ended' if stopped else 'running'
            response = {'status': status, 'stopped': stopped,
                        'exit_code': runtime.get('exit_code'), 'session_id': runtime.get('cli_session_id') or '',
                        'events': normalized, 'runner_ref': task.id}
            if stopped and response['exit_code'] is None:
                process = self.manager._processes.get(task.id)
                response['exit_code'] = process.returncode if process else (0 if task.status == 'succeeded' else 1)
            quotas = []
            for event in normalized:
                if event.get('type') != 'quota':
                    continue
                limits = event.get('rate_limits') or {}
                for name, bucket in limits.items():
                    if isinstance(bucket, dict) and ('usedPercent' in bucket or 'used_percent' in bucket):
                        used = bucket.get('usedPercent', bucket.get('used_percent', 0))
                        if isinstance(used, (int, float)):
                            quotas.append({'name':name, 'blocked':used >= 100, 'resets_at':bucket.get('resetsAt', bucket.get('resets_at')), 'source':'cli_event', 'observed_at':event.get('observed_at')})
            if quotas:
                response['quota_resets'] = quotas
            if task.status == 'canceled':
                response['failure_kind'] = 'user_stop'
            if errors:
                # Only structured transport failures participate in classification.
                error = errors[-1]
                code = error.get('http_status')
                response['http_status'] = code
                response['failure_kind'] = ('resume_unavailable' if error.get('error_code') in {'thread_not_found', 'session_not_found', 'invalid_thread_id', 'resume_unavailable'} and request.get('session_strategy') == 'resume'
                                            else 'needs_auth' if code in {401, 403}
                                            else 'needs_configuration' if error.get('error_code') in {'model_not_found', 'invalid_model', 'invalid_config', 'unsupported_parameter'}
                                            else 'quota' if code == 429 else 'network_failure')
                response['error'] = error
                if error.get('retry_after_seconds') is not None:
                    # Preserve the error observation time: polling must not push reset forward.
                    observed = self._event_cursors.setdefault((task.id, error.get('id') or json.dumps(error, sort_keys=True)), error.get('observed_at') or time.time())
                    response['retry_after'] = observed + error['retry_after_seconds']
            return response

    def stop(self, run, force=False):
        task = self._task(run)
        if task:
            self.manager.stop_task(task.id, reason=run.get('end_reason') or 'project_stop')
            if force:
                process = self.manager._processes.get(task.id)
                if process and process.poll() is None and os.name != 'nt':
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
        return self.inspect(run)
