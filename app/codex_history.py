"""Read-only Codex App catalog adapter. Source files never enter TaskStore.

Only this module knows the version-dependent local SQLite/rollout schema.
The catalog and organization overlays belong to the workbench, not Codex App.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from .models import TaskNotFound

WINDOW = 256 * 1024
TEXT_LIMIT = 24000


def iso(value):
    try:
        return datetime.fromtimestamp(float(value or 0), timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        return datetime.fromtimestamp(0, timezone.utc).isoformat()


def visible_event(record, offset):
    """Use response_item only to avoid item_completed/event_msg duplicates."""
    if not isinstance(record, dict) or record.get('type') != 'response_item':
        return None
    p = record.get('payload') or {}
    kind = p.get('type')
    role, value = '', ''
    if kind == 'message' and p.get('role') in {'user', 'assistant'}:
        role = p['role']
        value = '\n'.join(str(c.get('text') or '') for c in p.get('content', [])
                          if isinstance(c, dict) and c.get('type') in {'input_text', 'output_text', 'text'})
    elif kind in {'function_call', 'custom_tool_call'}:
        role = 'tool'
        value = str(p.get('name') or '工具') + '\n' + str(p.get('arguments') or p.get('input') or '')
    elif kind in {'function_call_output', 'custom_tool_call_output'}:
        role = 'output'
        value = p.get('output') or ''
        if not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False)
    if role == 'user' and (value.startswith('<environment_context>') or value.startswith('# AGENTS.md instructions') and '<environment_context>' in value):
        role = 'context'
    if not role or not value:
        return None
    return {'id': str(offset), 'kind': role, 'text': value[:TEXT_LIMIT],
            'truncated': len(value) > TEXT_LIMIT, 'timestamp': record.get('timestamp', '')}


class CodexHistory:
    def __init__(self, database, home):
        self.db = database
        self.home = Path(home).expanduser().resolve()
        self.source = str(self.home)
        self.lock = threading.RLock()
        with self.db._connect() as c:
            c.executescript('''
                create table if not exists codex_history (
                    source text, id text, record text not null, primary key(source,id));
                create table if not exists codex_history_overlay (
                    source text, owner text, id text, data text not null, primary key(source,owner,id));
                create table if not exists codex_history_sync (
                    source text primary key, data text not null);
            ''')

    def _global(self):
        path = self.home / '.codex-global-state.json'
        if not path.is_file():
            return {}
        if path.stat().st_size > 16 * 1024 * 1024:
            raise ValueError('Codex 项目状态文件过大，暂不读取')
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}

    def status(self):
        with self.db._connect() as c:
            row = c.execute('select data from codex_history_sync where source=?', (self.source,)).fetchone()
        return {**(json.loads(row[0]) if row else {}), 'home': self.source, 'available': self.home.is_dir()}

    def sync(self):
        with self.lock:
            state = self._global()
            projects, aliases, records, errors, skipped = {}, {}, {}, [], 0
            labels = state.get('electron-workspace-root-labels') or {}
            for path in state.get('electron-saved-workspace-roots') or []:
                projects[str(path)] = {'path': str(path), 'name': labels.get(path) or Path(path).name}
            for pid, p in (state.get('local-projects') or {}).items():
                paths = p.get('rootPaths') or []
                if paths:
                    aliases[pid] = paths[0]
                    for path in paths:
                        projects[path] = {'path': path, 'name': p.get('name') or Path(path).name}
            candidates = sorted((self.home / 'sqlite').glob('*.db')) + sorted(self.home.glob('state_*.sqlite'), reverse=True)
            supported = 0
            for path in candidates:
                try:
                    if not path.resolve().is_relative_to(self.home):
                        continue
                    with sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=2) as c:
                        c.row_factory = sqlite3.Row
                        c.execute('pragma query_only=on')
                        tables = {r[0] for r in c.execute("select name from sqlite_master where type='table'")}
                        if 'threads' not in tables:
                            continue
                        columns = {r[1] for r in c.execute('pragma table_info(threads)')}
                        if not {'id', 'cwd', 'rollout_path'}.issubset(columns):
                            continue
                        supported += 1
                        if {'projects', 'project_roots'}.issubset(tables):
                            for r in c.execute('select p.id,p.name,r.path from projects p join project_roots r on r.project_id=p.id order by r.position desc'):
                                aliases[r['id']] = r['path']
                                projects[r['path']] = {'path': r['path'], 'name': r['name']}
                        wanted = columns & {'id', 'cwd', 'rollout_path', 'title', 'name', 'source', 'created_at', 'updated_at', 'created_at_ms', 'updated_at_ms', 'archived', 'is_pinned', 'project_id', 'model', 'model_provider', 'reasoning_effort', 'tokens_used', 'first_user_message', 'preview'}
                        for row in c.execute('select ' + ','.join(sorted(wanted)) + ' from threads'):
                            r = dict(row)
                            if 'subagent' in str(r.get('source', '')).lower():
                                skipped += 1
                                continue
                            if r['id'] in records:
                                continue
                            assignment = (state.get('thread-project-assignments') or {}).get(r['id'], {})
                            project = aliases.get(r.get('project_id')) or aliases.get(assignment.get('projectId')) or r.get('cwd') or ''
                            if r['id'] in (state.get('projectless-thread-ids') or []):
                                project = ''
                            if project and project not in projects:
                                projects[project] = {'path': project, 'name': labels.get(project) or Path(project).name}
                            records[r['id']] = {
                                'id': r['id'], 'title': r.get('name') or r.get('title') or '未命名会话',
                                'prompt': str(r.get('first_user_message') or r.get('preview') or '')[:4000],
                                'project': project, 'cwd': r['cwd'], 'rollout_path': r['rollout_path'],
                                'created_at': iso(r.get('created_at_ms', 0) / 1000 if r.get('created_at_ms') else r.get('created_at')),
                                'updated_at': iso(r.get('updated_at_ms', 0) / 1000 if r.get('updated_at_ms') else r.get('updated_at')),
                                'archived': bool(r.get('archived')), 'pinned': bool(r.get('is_pinned') or r['id'] in (state.get('pinned-thread-ids') or [])),
                                'model': r.get('model') or '', 'provider': r.get('model_provider') or '',
                                'effort': r.get('reasoning_effort') or '', 'tokens': r.get('tokens_used') or 0,
                                'source_kind': r.get('source') or 'unknown',
                            }
                except (sqlite3.Error, OSError) as exc:
                    errors.append(f'{path.name}: {type(exc).__name__}')
            if not supported:
                raise ValueError('未找到兼容的 Codex threads 数据库；请检查 CODEX_HISTORY_HOME，原索引已保留')
            # A partial scan must never wipe previously synchronized records.
            result = {'synced_at': time.time(), 'threads': len(records), 'projects': list(projects.values()),
                      'skipped_subagents': skipped, 'remote_projects': len(state.get('remote-projects') or []),
                      'warnings': errors, 'databases': supported}
            with self.db._connect() as c:
                c.executemany('insert into codex_history values(?,?,?) on conflict(source,id) do update set record=excluded.record',
                              [(self.source, rid, json.dumps(record, ensure_ascii=False)) for rid, record in records.items()])
                c.execute('insert into codex_history_sync values(?,?) on conflict(source) do update set data=excluded.data',
                          (self.source, json.dumps(result, ensure_ascii=False)))
            return self.status()

    def _records(self, owner, rid=None):
        with self.db._connect() as c:
            sql = 'select h.record,o.data from codex_history h left join codex_history_overlay o on h.source=o.source and h.id=o.id and o.owner=? where h.source=?'
            args = [owner, self.source]
            if rid:
                sql += ' and h.id=?'
                args.append(rid.removeprefix('codex:'))
            rows = c.execute(sql, args).fetchall()
        return [{**json.loads(row[0]), **(json.loads(row[1]) if row[1] else {})} for row in rows]

    def record(self, owner, rid):
        rows = self._records(owner, rid)
        if not rows:
            raise TaskNotFound('未找到已同步的 Codex 会话')
        return rows[0]

    def tasks(self, owner):
        return [self.task(r) for r in self._records(owner)]

    @staticmethod
    def task(r):
        return {'id': 'codex:' + r['id'], 'session_id': r['id'], 'title': r['title'], 'prompt': r['prompt'][:500],
                'created_at': r['created_at'], 'updated_at': r['updated_at'], 'status': 'history',
                'metadata': {'external_history': True, 'conversation_id': 'codex:' + r['id'],
                             'conversation_project': r['project'], 'archived': r['archived'], 'deleted_at': r.get('deleted_at'),
                             'pinned': r['pinned'], 'model': r['model'], 'reasoning_effort': r['effort'],
                             'history': {k: r[k] for k in ('provider', 'tokens', 'source_kind', 'cwd')}}}

    def organize(self, owner, rid, data):
        rid = self.record(owner, rid)['id']
        allowed = {}
        for key in ('title', 'project'):
            if key in data:
                value = str(data[key]).strip()
                if key == 'title' and not value:
                    raise ValueError('会话名称不能为空')
                allowed[key] = value[:2048 if key == 'project' else 200]
        for key in ('pinned', 'archived'):
            if key in data:
                if not isinstance(data[key], bool):
                    raise ValueError(f'{key} 必须为布尔值')
                allowed[key] = data[key]
        if data.get('delete'):
            allowed['deleted_at'] = time.time()
        if data.get('restore'):
            allowed.update(deleted_at=None, archived=False)
        with self.lock, self.db._connect() as c:
            row = c.execute('select data from codex_history_overlay where source=? and owner=? and id=?', (self.source, owner, rid)).fetchone()
            merged = {**(json.loads(row[0]) if row else {}), **allowed}
            c.execute('insert into codex_history_overlay values(?,?,?,?) on conflict(source,owner,id) do update set data=excluded.data',
                      (self.source, owner, rid, json.dumps(merged, ensure_ascii=False)))
        return self.task(self.record(owner, rid))

    def _path(self, record):
        p = Path(record['rollout_path'] or '')
        p = (p if p.is_absolute() else self.home / p).resolve()
        if not any(p.is_relative_to(self.home / folder) for folder in ('sessions', 'archived_sessions')) or p.suffix != '.jsonl':
            raise ValueError('会话日志不在允许的 Codex 历史目录内')
        if not p.is_file():
            raise ValueError('原会话日志已移动或不在本机，请重新同步')
        return p

    def page(self, owner, rid, cursor=''):
        record = self.record(owner, rid)
        path = self._path(record)
        stat = path.stat()
        identity = f'{stat.st_dev}-{stat.st_ino}'
        end = stat.st_size
        if cursor:
            try:
                file_id, offset, initial_size = cursor.split(':')
                end = int(offset)
                if file_id != identity or stat.st_size < int(initial_size) or end < 0 or end > stat.st_size:
                    raise ValueError()
            except ValueError:
                raise ValueError('历史文件已替换或截断，请刷新会话') from None
        events, scanned, skipped = [], 0, 0
        with path.open('rb') as f:
            while end and len(events) < 40 and scanned < WINDOW * 8:
                start = max(0, end - WINDOW)
                f.seek(start)
                chunk = f.read(end - start)
                scanned += len(chunk)
                if start:
                    # Boundary byte belongs to the preceding page if it is a newline.
                    f.seek(start - 1)
                    if f.read(1) != b'\n':
                        first = chunk.find(b'\n')
                        if first < 0:
                            skipped += 1
                            end = start
                            continue
                        start += first + 1
                        chunk = chunk[first + 1:]
                offset, items = start, []
                for line in chunk.splitlines(keepends=True):
                    if line.endswith(b'\n'):
                        try:
                            event = visible_event(json.loads(line), offset)
                            if event:
                                items.append((offset, event))
                        except (ValueError, TypeError, AttributeError):
                            skipped += 1
                    else:
                        skipped += 1
                    offset += len(line)
                available = 40 - len(events)
                chosen = items[-available:]
                events = [event for _, event in chosen] + events
                end = chosen[0][0] if len(items) > available else start
                if not chunk:
                    end = max(0, end - WINDOW)
                    skipped += 1
        return {'task': self.task(record), 'events': events, 'older_cursor': f'{identity}:{end}:{stat.st_size}' if end else '',
                'has_more': bool(end), 'scanned_bytes': scanned, 'file_bytes': stat.st_size,
                'notice': '过大的单行、损坏记录或尚未写完的记录已跳过。' if skipped else ''}
