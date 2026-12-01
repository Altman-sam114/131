"""Conversation grouping and task control policy, independent of CLI transport."""
import re
import math
from .platform_compat import project_identity, project_label

ACTIVE = {'pending', 'queued', 'running', 'waiting_recovery'}
GOAL_COMMAND = re.compile(r'^[ \t]*/goal(?=\s|$)', re.I | re.M)


def has_goal_command(prompt):
    return bool(GOAL_COMMAND.search(prompt))


def execution_prompt(task):
    if has_goal_command(task.prompt) or task.metadata.get("auto_continue_goal") is False:
        return task.prompt
    goal = str(task.metadata.get("goal") or "").strip()
    if not goal:
        return f"/goal {task.prompt}" if task.metadata.get("auto_continue_goal") and task.prompt.strip() else task.prompt
    operation = '/goal edit' if task.metadata.get('continued_from_session_id') else '/goal'
    return f"{operation} {goal}\n\n本轮要求：\n{task.prompt}"


def conversation_key(task):
    return task.get('metadata', {}).get('conversation_id') or task['id']


def resumable_session(task):
    from .codex_adapter.launch import valid_session_id
    runtime = task.metadata.get('runtime') or {}
    value = valid_session_id(runtime.get('cli_session_id') or task.session_id)
    # Runner-local placeholders are not CLI session identities. Existing real
    # session IDs remain opaque, including values from non-UUID CLI versions.
    return '' if re.fullmatch(r'(?:local|sim|mac|win|docker)-[0-9a-f]{12}', value) else value


def control_policy(data, current=None):
    result = dict(current or {})
    for key in ('auto_restart', 'auto_continue_goal'):
        if key in data:
            if not isinstance(data[key], bool):
                raise ValueError(f'{key} must be a boolean')
            result[key] = data[key]
    if 'goal' in data:
        result['goal'] = str(data['goal'] or '').strip()[:20000]
    for key, default, maximum in [('recover_delay_seconds', 30, 86400), ('max_restart_attempts', 3, 1000)]:
        if key in data:
            value = int(data[key])
            if not 0 <= value <= maximum:
                raise ValueError(f'{key} must be between 0 and {maximum}')
            result[key] = value
    for key in ('start_at', 'stop_at', 'run_for_seconds'):
        if key in data:
            value = float(data[key] or 0)
            if not math.isfinite(value) or value < 0 or (key == 'run_for_seconds' and value > 31536000):
                raise ValueError(f'{key} is invalid')
            result[key] = value
    if result.get('start_at') and result.get('stop_at') and result['stop_at'] <= result['start_at']:
        raise ValueError('停止时间必须晚于开始时间')
    return result


def build_workbench(tasks, registered, scope='active'):
    projects = {project_identity(p['path']): {**p, 'path': project_identity(p['path']), 'conversations': []} for p in registered}
    conversations = {}
    for task in sorted(tasks, key=lambda t: (t['created_at'], t['id'])):
        key = conversation_key(task)
        group = conversations.setdefault(key, {'id': key, 'title': task['title'], 'turns': 0})
        group.update(task=task, turns=group['turns']+1)
    for group in conversations.values():
        task = group['task']
        metadata = task.get('metadata', {})
        deleted, archived = bool(metadata.get('deleted_at')), bool(metadata.get('archived'))
        if scope == 'deleted' and not deleted or scope == 'archived' and (deleted or not archived) or scope == 'active' and (deleted or archived):
            continue
        path = task.get('metadata', {}).get('conversation_project') or (task.get('metadata', {}).get('workspace') or {}).get('project_dir', '')
        project = projects.setdefault(project_identity(path), {'path': project_identity(path), 'name': project_label(path) if path else '未归类', 'conversations': []})
        project['conversations'].append(group)
    for project in projects.values():
        project['conversations'].sort(key=lambda g:(bool(g['task'].get('metadata', {}).get('pinned')), g['task']['updated_at']), reverse=True)
        project['running'] = sum(g['task']['status'] in {'running','queued'} for g in project['conversations'])
    return sorted(projects.values(), key=lambda p: (not bool(p.get('running')), p['name'].lower()))
