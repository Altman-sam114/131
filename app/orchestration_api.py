"""Small v2 HTTP glue; business state lives in orchestration.service."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import time
from pathlib import Path

from .codex_adapter.catalog import CatalogError, CatalogService, build_catalog_context, simulator_catalog
from .codex_adapter.launch import _policy_config, _tuning_config
from .platform_compat import command_argv
from .orchestration.service import ProjectOrchestrator
from .orchestration.models import WorkflowError
from .orchestration_runner import TaskManagerRunner


def backup_legacy(control):
    """SQLite backup includes WAL; never remove or rewrite the legacy sources."""
    control.store.flush()
    base = control.settings.settings_file.parent
    target = base / 'backups' / ('workflow-' + time.strftime('%Y%m%dT%H%M%S', time.gmtime()) + '-' + str(time.time_ns()))
    target.mkdir(parents=True, exist_ok=False)
    manifest = {'created_at': time.time(), 'files': [], 'sqlite_method': 'sqlite3.Connection.backup'}
    for name in ('platform.db', 'automations.db'):
        source = base / name
        if source.exists():
            with sqlite3.connect(source) as src, sqlite3.connect(target / name) as dst:
                src.backup(dst)
            manifest['files'].append(name)
    for source in (control.settings.tasks_file, control.settings.settings_file):
        if source.exists():
            shutil.copy2(source, target / source.name)
            manifest['files'].append(source.name)
    (target / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    return {'path': str(target), **manifest}


def _directory(control, owner, workspace):
    from .server import group_policy, resolve_local_folder, resolve_workspace, user_context
    ctx = user_context({'X-Codex-User': owner}, control.ui_settings)
    if ctx['is_admin']:
        roots = set(control.local_folder_grants)
        roots.add(control.settings.workspace_root)
        return str(resolve_local_folder(control.settings, str(workspace), roots)[1])
    result = resolve_workspace(control.settings,
                               {'workspace': {'project_dir': str(workspace), 'auto_create': False}, 'user': ctx},
                               control.ui_settings, ctx, group_policy(control, ctx['group']))
    return result['control_dir']


def initialize(control):
    base = control.settings.settings_file.parent
    db = base / 'platform.db'
    from .orchestration.store import SCHEMA_VERSION
    with sqlite3.connect(db) as conn:
        existing = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='workflow_schema_migrations'").fetchone()
        version = conn.execute("select coalesce(max(version),0) from workflow_schema_migrations").fetchone()[0] if existing else 0
    control.workflow_backup = backup_legacy(control) if version < SCHEMA_VERSION else None
    control.catalog = CatalogService(cache_path=db, ttl_seconds=60,
                                     discoverer=lambda context: discover_catalog(control, context))
    control.workflow = ProjectOrchestrator(db, runner=None if control.settings.mode == 'simulator' else TaskManagerRunner(control),
                                          max_concurrent=control.manager._throughput_sched.max_concurrent,
                                          legacy_active=lambda: legacy_active(control),
                                          owner_limit=lambda owner: owner_capacity(control, owner),
                                          prepare_context=lambda request: prepare_context(control, request),
                                          directory_validator=lambda owner, path: _directory(control, owner, path))
    control._catalog_contexts = {}
    control.manager._workspace_admission = lambda task: workspace_admission(control, task)


def discover_catalog(control, context):
    from .codex_adapter.catalog import AppServerCatalogClient, DiscoveryError
    if control.settings.mode == 'simulator':
        return simulator_catalog(context)
    if control.settings.mode == 'local-mac':
        data = control.manager._mac_worker.models({'cwd':context.cwd, 'binary':context.binary,
            'codex_home':context.codex_home, 'profile':context.profile, 'overrides':list(context.overrides),
            'env':dict(control.settings.extra_env), 'force':True})
        if not data.get('available') or data.get('freshness') != 'fresh':
            raise DiscoveryError('worker_catalog_unavailable', '执行 Worker 暂不能提供当前配置的模型目录；请检查或更新 Worker')
        return {'models':data['models'], 'source':'worker/'+data['source'], 'execution_context':data['context'],
                'semantics':data.get('semantics'), 'warning':data.get('warning')}
    return AppServerCatalogClient().discover(context)


def catalog_context(control, owner, project=None):
    project = project or {}
    ref = project.get('default_model_ref') or {}
    if isinstance(ref, str):
        ref = {'model_id': ref}
    command = control.ui_settings.get('default_command') or control.settings.default_command
    try:
        words = command_argv(command, windows=control.settings.mode == 'local-win')
        binary = words[0] if words else 'codex'
    except ValueError:
        binary = 'codex'
        words = [binary]
    profile = ref.get('profile')
    overrides = []
    args = iter(words[1:])
    for word in args:
        value = None
        if word in {'-p', '--profile', '-c', '--config'}:
            value = next(args, None)
        elif word.startswith(('--profile=', '--config=')):
            word, value = word.split('=', 1)
        elif word.startswith('-c') and not word.startswith('--'):
            word, value = '-c', word[2:]
        if value and word in {'-p', '--profile'} and not profile:
            profile = value
        if value and word in {'-c', '--config'} and not (_policy_config(value) or _tuning_config(value)):
            overrides.append(value)
    home = (control.ui_settings.get('external_codex_path') if control.ui_settings.get('use_external_codex_config') else None)
    home = home or control.settings.extra_env.get('CODEX_HOME') or os.environ.get('CODEX_HOME') or str(Path.home() / '.codex')
    execution_target = 'local' if control.settings.mode in {'simulator', 'local', 'local-win'} and not (
        control.settings.mode == 'local' and control.settings.docker_mode_enabled) else 'worker'
    context = build_catalog_context(binary=binary, codex_home=home,
                                    cwd=project.get('canonical_workspace') or str(control.settings.workspace_root),
                                    host_id=project.get('execution_host_id') or control.settings.mode,
                                    profile=profile, overrides=overrides, auth_identity=owner, env=control.settings.extra_env,
                                    execution_target=execution_target)
    if profile and execution_target == 'local':
        from dataclasses import replace
        discovery = [context.binary, '--profile', profile, 'app-server', '--listen', 'stdio://']
        for override in overrides:
            discovery.extend(['-c', override])
        context = replace(context, discovery_argv=tuple(discovery))
    if execution_target == 'worker' and not (control.settings.extra_env.get('CODEX_HOME') or control.ui_settings.get('use_external_codex_config')):
        from dataclasses import replace
        context = replace(context, codex_home='')
    ident = getattr(context, 'context_id', None) or context.cache_key()
    if callable(ident):
        ident = ident()
    ident = str(ident or 'current')
    control._catalog_contexts[(owner, ident)] = context
    return context


def catalog_snapshot(control, owner, project=None, force=False):
    return control.catalog.get(catalog_context(control, owner, project), force=force)


def legacy_active(control):
    result = []
    for item in control.store.project_tasks():
        meta = item.get('metadata') or {}
        if meta.get('controller_owner') == 'project_orchestrator' or item['status'] not in {'running', 'queued', 'waiting_recovery'}:
            continue
        folder = (meta.get('workspace') or {}).get('control_dir') or (meta.get('workspace') or {}).get('project_dir')
        result.append({'workspace': str(Path(folder).resolve()) if folder else '', 'owner': (meta.get('user') or {}).get('name', 'admin')})
    return result


def workspace_admission(control, task):
    from .orchestration.results import sha256
    folder = task.metadata.get('workspace') or {}
    folder = folder.get('control_dir') or folder.get('project_dir')
    if not folder or task.metadata.get('controller_owner') == 'project_orchestrator':
        return
    # Registration alone reserves ownership; legacy history remains readable.
    with control.workflow.store.read() as conn:
        row = conn.execute("select 1 from workflow_projects where canonical_workspace=? and controller_owner='project_orchestrator'", (str(Path(folder).resolve()),)).fetchone()
    if row:
        raise WorkflowError('该目录由项目工作流管理，请从项目工作台启动', 409, 'controller_ownership')


def owner_capacity(control, owner):
    from .server import group_policy
    user = next((u for u in control.platform_db.list_users() if u['name'] == owner), None)
    if not user:
        return 1
    if user.get('role') == 'admin':
        return control.manager._throughput_sched.max_concurrent
    return int(group_policy(control, user.get('group', 'default')).get('max_concurrent_tasks') or 1)


def prepare_context(control, request):
    project = {**request['project'], 'default_model_ref': request['config_snapshot']}
    context = catalog_context(control, request['owner'], project)
    ref = request['config_snapshot']
    try:
        selected = control.catalog.resolve(context, ref.get('model_id'), effort=ref.get('effort'), allow_manual=bool(ref.get('manual')), force=context.execution_target != 'local')
    except CatalogError as error:
        raise WorkflowError(str(error), 409, error.code) from None
    discovered = control.catalog.get(context)
    execution = discovered.get('execution_context') or context.public()
    return {**ref, **execution, 'model_id': selected['id'], 'model': selected['model'],
            'model_capabilities': selected.get('capabilities') or {}, 'verified': selected.get('verified', False),
            'catalog_source': selected.get('source'), 'effort': selected.get('effort'),
            'execution_context_id': context.cache_key(), 'permission_policy': 'yolo', 'resolved': True}


def handle(control, ctx, method, path, query, body=None, idempotency_key=''):
    """Return an API payload, or raise WorkflowError with an HTTP status."""
    owner = ctx['name']
    body = body or {}
    service = control.workflow
    parts = path.strip('/').split('/')[2:]
    if not isinstance(body, dict):
        raise WorkflowError('请求必须是 JSON 对象', 400, 'invalid_request')
    expected = body.get('expected_revision')
    key = str(idempotency_key or body.get('idempotency_key') or '')
    if parts == ['options'] and method == 'GET':
        models = catalog_snapshot(control, owner)
        return {'catalog': models, 'execution_context_id': models.get('context_id') or 'current',
                'mode': control.settings.mode, 'simulator': control.settings.mode == 'simulator',
                'timezone': 'Asia/Taipei', 'backup': control.workflow_backup,
                'legacy_url': '#tasks', 'ignore_suggestion': '.codex-orchestrator/tasks/'}
    if parts == ['projects']:
        if method == 'GET':
            return {'projects': service.list_projects(owner, details=False)}
        if method == 'POST':
            payload = dict(body)
            payload['canonical_workspace'] = _directory(control, owner, body.get('canonical_workspace') or body.get('project_dir') or body.get('workspace') or body.get('path') or '')
            if payload.get('execution_host_id', control.settings.mode) != control.settings.mode:
                raise WorkflowError('此控制器只能启动当前执行主机的项目', 400, 'unsupported_execution_host')
            payload['execution_host_id'] = control.settings.mode
            return {'project': service.create_project(owner, payload, idempotency_key=key)}
    if len(parts) >= 2 and parts[0] == 'projects':
        project_id = parts[1]
        offset = int((query.get('offset') or ['0'])[0]) if method == 'GET' else 0
        project = service.get_project(owner, project_id, offset=offset, limit=200 if method == 'GET' and len(parts)==2 else None)
        if len(parts) == 2:
            if method == 'GET':
                return {'project': project, 'tasks': project['tasks']}
            if method == 'PATCH':
                return {'project': service.update_project(owner, project_id, body, expected_revision=expected, idempotency_key=key)}
        if len(parts) == 3 and parts[2] == 'actions' and method == 'POST':
            action = str(body.get('action') or '')
            return {'project': service.project_action(owner, project_id, body, expected_revision=expected, idempotency_key=key)}
        if len(parts) == 3 and parts[2] == 'tasks':
            if method == 'GET':
                tasks = service.list_tasks(owner, project_id)
                offset = max(0, int((query.get('offset') or ['0'])[0]))
                limit = max(1, min(500, int((query.get('limit') or ['200'])[0])))
                return {'tasks': tasks[offset:offset+limit], 'total': len(tasks), 'offset': offset,
                        'next_offset': offset+limit if offset+limit < len(tasks) else None}
            if method == 'POST':
                return {'task': service.create_task(owner, project_id, body, expected_revision=expected, idempotency_key=key)}
        if len(parts) == 3 and parts[2] == 'queue' and method == 'POST':
            return {'project': service.reorder_queue(owner, project_id, body.get('task_ids') or [], expected_revision=expected, idempotency_key=key)}
        if len(parts) == 3 and parts[2] == 'schedule':
            if method == 'GET':
                schedule = service.get_schedule(owner, project_id)
                after = (query.get('after') or [None])[0]
                before = (query.get('before') or [None])[0]
                if after is not None and before is not None and schedule['revision']:
                    from .orchestration.policy import allowed_window
                    from .orchestration.models import finite_number
                    cursor, end = finite_number(after), finite_number(before)
                    if not 0 < end-cursor <= 370*86400:
                        raise WorkflowError('窗口预览范围须在 370 天内')
                    windows = []
                    while len(windows) < 2000:
                        at, deadline = allowed_window({**schedule['rule'], 'missed_policy':'latest'}, cursor)
                        if at is None or at >= end:
                            break
                        windows.append({'start_at':at,'deadline_at':deadline})
                        if deadline is None:
                            break
                        cursor = deadline
                    return {'schedule':schedule, 'windows':windows, 'truncated':len(windows)==2000}
                return {'schedule': schedule}
            if method in {'PATCH', 'POST'}:
                return {'schedule': service.set_schedule(owner, project_id, body, expected_revision=expected, idempotency_key=key)}
    if len(parts) >= 2 and parts[0] == 'tasks':
        task_id = parts[1]
        if len(parts) == 2 and method == 'PATCH':
            return {'task': (service.task_action if body.get('action') else service.update_task)(owner, task_id, body, expected_revision=expected, idempotency_key=key)}
        if len(parts) == 3 and parts[2] == 'review' and method == 'POST':
            return {'task': service.review_task(owner, task_id, body, expected_revision=expected, idempotency_key=key)}
        if len(parts) == 3 and parts[2] == 'runs' and method == 'GET':
            return {'runs': service.list_runs(owner, task_id)}
        if len(parts) == 3 and parts[2] == 'artifacts' and method == 'GET':
            return service.read_artifact(owner, task_id, (query.get('run_id') or [''])[0],
                                         (query.get('ref') or ['handoff'])[0])
    if len(parts) >= 3 and parts[0] == 'execution-contexts' and parts[2] == 'models':
        project_id = (query.get('project_id') or [body.get('project_id') or ''])[0]
        project = service.get_project(owner, project_id) if project_id else None
        context = catalog_context(control, owner, project)
        if parts[1] not in {'current', 'default'}:
            cached = control._catalog_contexts.get((owner, parts[1]))
            if cached is None:
                raise WorkflowError('执行上下文不存在', 404, 'context_not_found')
            context = cached
        if method == 'GET' and len(parts) == 3:
            return control.catalog.get(context)
        if method == 'POST' and len(parts) == 4 and parts[3] == 'refresh':
            return control.catalog.refresh(context)
    if parts == ['events'] and method == 'GET':
        return service.events(owner, cursor=int((query.get('cursor') or ['0'])[0]),
                              limit=min(500, int((query.get('limit') or ['200'])[0])))
    if parts == ['migration', 'preview'] and method in {'GET', 'POST'}:
        tasks = [t for t in control.store.project_tasks() if (t.get('metadata', {}).get('user') or {}).get('name', 'admin') == owner and t.get('metadata', {}).get('controller_owner') not in {'project_orchestrator', 'legacy_history'}]
        preview = service.migration_preview(owner, legacy_tasks=tasks, legacy_automations=control.automations.list(owner))
        return {'preview': preview, 'projects': control.platform_db.list_projects(owner),
                'legacy_tasks': tasks, 'automations': control.automations.list(owner)}
    if parts == ['migration', 'apply'] and method == 'POST':
        return apply_migration(control, ctx, body, key)
    raise WorkflowError('v2 接口不存在', 404, 'not_found')


def apply_migration(control, ctx, body, key):
    owner = ctx['name']
    selections = body.get('items') or []
    if not selections or len(selections) > 200:
        raise WorkflowError('请选择 1–200 项明确迁移映射', 400, 'invalid_mapping')
    # Serialize ownership transfer with legacy admission and workflow dispatch.
    with control.workflow.tick_lock, control.manager._admission_lock:
        return _apply_migration(control, ctx, body, key)


def _apply_migration(control, ctx, body, key):
    owner = ctx['name']
    selections = body.get('items') or []
    # Resolve all sources and validate stop confirmation before changing ownership.
    prepared = []
    for selection in selections:
        if not isinstance(selection, dict) or bool(selection.get('legacy_task_id')) == bool(selection.get('automation_id')):
            raise WorkflowError('每条映射必须指定一个旧任务或旧计划', 400, 'invalid_mapping')
        from .orchestration.results import normalize_acceptance
        normalize_acceptance(selection.get('acceptance'))
        source = control.store.get_task(selection['legacy_task_id']) if selection.get('legacy_task_id') else None
        plan = control.automations.get(owner, selection['automation_id']) if selection.get('automation_id') else None
        if source and (source.metadata.get('user') or {}).get('name', 'admin') != owner:
            raise WorkflowError('旧记录属于其他用户', 403, 'forbidden')
        if source and source.status in {'running', 'queued', 'waiting_recovery', 'pending'}:
            raise WorkflowError('先停止旧执行并确认进程退出，再迁移该记录', 409, 'legacy_active')
        folder = selection.get('canonical_workspace') or (plan or {}).get('project_dir') or ((source.metadata.get('workspace') or {}).get('project_dir') if source else '')
        folder = _directory(control, owner, folder)
        if any(item['workspace'] == folder for item in legacy_active(control)):
            raise WorkflowError('该目录仍有旧控制器执行，先停止再迁移', 409, 'legacy_active')
        prepared.append((selection, source, plan, folder))
    backup = backup_legacy(control)
    projects = []
    for selection, source, plan, folder in prepared:
        project = next((p for p in control.workflow.list_projects(owner) if p['canonical_workspace'] == folder), None)
        if not project:
            project = control.workflow.create_project(owner, {'name': selection.get('name') or Path(folder).name,
                'canonical_workspace': folder, 'mode': selection.get('mode') or 'queue',
                'execution_host_id': control.settings.mode}, idempotency_key='migration-project:'+folder)
        objective = selection.get('objective') or (plan or {}).get('prompt') or (source.prompt if source else '')
        if objective:
            control.workflow.create_task(owner, project['id'], {'title': selection.get('title') or (plan or {}).get('title') or (source.title if source else '迁入任务'),
                'objective': objective, 'acceptance': selection.get('acceptance') or [{'id': 'review', 'description': '人工确认迁入任务的结果'}],
                'review_policy': 'manual'}, idempotency_key='migration-task:'+(source.id if source else plan['id']))
        if plan and selection.get('migrate_schedule', True):
            current_schedule = control.workflow.get_schedule(owner, project['id'])
            if current_schedule['revision'] == 0:
                interval = plan['interval_hours'] * 3600
                duration = plan.get('run_for_seconds') or (min(interval, 3600) if plan['kind'] == 'interval' else 3600)
                control.workflow.set_schedule(owner, project['id'], {'enabled': plan['enabled'], 'timezone': plan['timezone'],
                    'rule': {'kind': plan['kind'], 'anchor_at': plan['start_at'], 'end_at': plan.get('end_at', 0),
                             'interval_seconds': interval, 'window_duration': min(duration, interval) if plan['kind']=='interval' else min(duration,86400),
                             'weekdays': plan['weekdays'], 'missed_policy': plan['missed_policy']}}, idempotency_key='migration-schedule:'+plan['id'])
                control.workflow.update_project(owner, project['id'], {'policy': {'mode':'windowed'}})
        if plan:
            control.automations.save(owner, {'enabled': False}, plan['id'])
            control._cancel_unstarted_automation(plan['id'])
        if source:
            control.store.patch_task(source.id, metadata={'workflow_migrated_to': project['id'], 'controller_owner': 'legacy_history'})
        projects.append(control.workflow.get_project(owner, project['id']))
    return {'projects': projects, 'backup': backup, 'message': '映射已迁入暂停项目；旧历史保留，关联旧计划已暂停。'}
