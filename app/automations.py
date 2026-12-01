"""Durable recurring launcher, using the existing task execution pipeline."""
from __future__ import annotations

import json
import math
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from .workbench import has_goal_command

ACTIVE = {'pending', 'queued', 'running', 'waiting_recovery'}
DEFAULT_INTERVAL_RUNS = 3


def number(value, label, minimum=0, maximum=4102444800):
    try:
        result = float(value)
    except (ValueError, TypeError, OverflowError):
        raise ValueError(f'{label}必须是有效数字') from None
    if not math.isfinite(result) or not minimum <= result <= maximum:
        raise ValueError(f'{label}超出允许范围')
    return result


def normalize(data, current=None):
    if not isinstance(data, dict):
        raise ValueError('任务配置必须是对象')
    merged = {**(current or {}), **data}
    merged.setdefault('model', 'gpt-5.6-luna')
    result = {}
    for key, label, limit in [('title', '任务名称', 120), ('prompt', '任务指令', 50000), ('project_dir', '项目目录', 4096), ('model', '模型', 120)]:
        value = str(merged.get(key) or '').strip()
        if not value or len(value) > limit:
            raise ValueError(f'请填写{label}（最多 {limit} 字符）')
        result[key] = value
    if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._:/-]*', result['model']):
        raise ValueError('模型名称格式无效')
    result['reasoning_effort'] = merged.get('reasoning_effort', 'high')
    if result['reasoning_effort'] not in {'', 'none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra'}:
        raise ValueError('请选择支持的思考强度')
    for key, default in [('enabled', True), ('avoid_overlap', True), ('auto_continue_goal', True)]:
        result[key] = merged.get(key, default)
        if not isinstance(result[key], bool):
            raise ValueError(f'{key}必须为布尔值')
    result['auto_continue_goal'] |= has_goal_command(result['prompt'])
    result['session_mode'] = merged.get('session_mode', 'new')
    if result['session_mode'] not in {'new', 'continue'}:
        raise ValueError('会话模式无效')
    result['missed_policy'] = merged.get('missed_policy', 'latest')
    if result['missed_policy'] not in {'latest', 'skip'}:
        raise ValueError('漏执行策略无效')
    result['kind'] = merged.get('kind', 'interval')
    if result['kind'] not in {'once', 'interval', 'daily', 'weekly'}:
        raise ValueError('重复规则无效')
    result['timezone'] = str(merged.get('timezone') or 'Asia/Taipei')
    try:
        ZoneInfo(result['timezone'])
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError('时区无效或系统缺少时区数据库，请安装 tzdata') from None
    result['start_at'] = number(merged.get('start_at'), '开始时间', 1)
    result['end_at'] = number(merged.get('end_at') or 0, '结束时间')
    if result['end_at'] and result['end_at'] <= result['start_at']:
        raise ValueError('结束时间必须晚于首次启动时间')
    result['interval_hours'] = number(merged.get('interval_hours', 5), '间隔小时', 1 / 60, 8760)
    result['max_runs'] = 0
    if result['kind'] == 'interval':
        count = data.get('max_runs', merged.get('max_runs') or DEFAULT_INTERVAL_RUNS)
        if isinstance(count, bool):
            raise ValueError('执行次数必须是整数')
        count = number(count, '执行次数', 1, 1000)
        if not count.is_integer():
            raise ValueError('执行次数必须是整数')
        result['max_runs'] = int(count)
    result['run_for_seconds'] = number(merged.get('run_for_seconds', 0), '运行时长', 0, 604800)
    days = merged.get('weekdays', [0, 1, 2, 3, 4])
    if not isinstance(days, list) or any(type(d) is not int or not 0 <= d <= 6 for d in days):
        raise ValueError('每周日期无效')
    result['weekdays'] = sorted(set(days))
    if result['kind'] == 'weekly' and not result['weekdays']:
        raise ValueError('至少选择一个星期日期')
    return result


def next_occurrence(spec, after):
    """Strictly after the cursor; skip DST gaps, use first fall-fold occurrence."""
    anchor, kind = spec['start_at'], spec['kind']
    if kind == 'once':
        value = anchor if anchor > after else None
    elif kind == 'interval':
        period = spec['interval_hours'] * 3600
        index = max(0, math.floor((after - anchor) / period) + 1)
        # Compare the generated timestamp as well, since fractional-hour
        # intervals can round back to the cursor.
        if anchor + index * period <= after:
            index += 1
        value = anchor + index * period if index < spec['max_runs'] else None
    else:
        tz = ZoneInfo(spec['timezone'])
        start = datetime.fromtimestamp(anchor, tz)
        day = max(start.date(), datetime.fromtimestamp(after, tz).date())
        value = None
        for offset in range(370):
            date = day + timedelta(days=offset)
            if kind == 'weekly' and date.weekday() not in spec['weekdays']:
                continue
            wall = datetime.combine(date, start.time().replace(tzinfo=None))
            candidate = wall.replace(tzinfo=tz, fold=0).timestamp()
            if datetime.fromtimestamp(candidate, tz).replace(tzinfo=None) != wall:
                continue
            if candidate >= anchor and candidate > after:
                value = candidate
                break
    return None if value is not None and spec.get('end_at') and value > spec['end_at'] else value


class AutomationStore:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self._held = set()
        self._recovery_id = uuid4().hex
        with self.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS automations (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, spec TEXT NOT NULL,
                    next_at REAL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
                    archived INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS automation_runs (
                    id TEXT PRIMARY KEY, automation_id TEXT NOT NULL,
                    scheduled_at REAL NOT NULL, created_at REAL NOT NULL,
                    trigger TEXT NOT NULL, state TEXT NOT NULL, task_id TEXT,
                    message TEXT NOT NULL DEFAULT '');
                CREATE UNIQUE INDEX IF NOT EXISTS automation_occurrence
                    ON automation_runs(automation_id, scheduled_at) WHERE trigger = 'schedule';
                CREATE INDEX IF NOT EXISTS automation_runs_recent
                    ON automation_runs(automation_id, created_at DESC);
            ''')
            for row in db.execute('SELECT id,spec,next_at FROM automations WHERE archived=0').fetchall():
                spec = json.loads(row['spec'])
                if spec['kind'] == 'interval' and not spec.get('max_runs'):
                    spec['max_runs'] = DEFAULT_INTERVAL_RUNS
                    if row['next_at'] is not None:
                        spec['start_at'] = row['next_at']
                    db.execute('UPDATE automations SET spec=? WHERE id=?', (json.dumps(spec, ensure_ascii=False), row['id']))

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def unpack(row):
        spec = json.loads(row['spec'])
        spec.setdefault('auto_continue_goal', has_goal_command(spec['prompt']))
        return {'max_runs': 0, **spec, **{k: row[k] for k in ('id', 'owner', 'next_at', 'created_at', 'updated_at', 'archived')}}

    def get(self, owner, ident):
        with self.connect() as db:
            row = db.execute('SELECT * FROM automations WHERE owner=? AND id=? AND archived=0', (owner, ident)).fetchone()
        if not row:
            raise ValueError('自动任务不存在或已经归档')
        return self.unpack(row)

    def list(self, owner):
        with self.connect() as db:
            return [self.unpack(r) for r in db.execute('SELECT * FROM automations WHERE owner=? AND archived=0 ORDER BY created_at DESC', (owner,))]

    def save(self, owner, data, ident=None, *, expected_updated_at=None):
        now = time.time()
        with self.lock, self.connect() as db:
            current = self.get(owner, ident) if ident else None
            if current and expected_updated_at is not None and number(expected_updated_at, '计划版本') != current['updated_at']:
                raise ValueError('此计划已在其他窗口修改，请关闭编辑器并刷新后重试')
            spec = normalize(data, current)
            timing = ('kind', 'start_at', 'end_at', 'interval_hours', 'max_runs', 'weekdays', 'timezone')
            changed = not current or any(spec[k] != current[k] for k in timing)
            if changed and spec['kind'] == 'once' and spec['start_at'] <= now:
                raise ValueError('单次任务请选择未来时间')
            if changed:
                next_at = next_occurrence(spec, max(now, spec['start_at'] - 1))
            elif spec['enabled'] and not current['enabled']:
                next_at = next_occurrence(spec, now)
            else:
                next_at = current['next_at']
            if spec['enabled'] and next_at is None and (changed or not current['enabled']):
                raise ValueError('此规则没有未来执行时间，请调整开始或结束时间')
            ident = ident or uuid4().hex
            db.execute('''INSERT INTO automations(id,owner,spec,next_at,created_at,updated_at)
                VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET spec=excluded.spec,
                next_at=excluded.next_at,updated_at=excluded.updated_at''',
                (ident, owner, json.dumps(spec, ensure_ascii=False), next_at, current['created_at'] if current else now, now))
            if current:
                db.execute("UPDATE automation_runs SET state='skipped',message='计划已修改或暂停' WHERE automation_id=? AND state='claimed'", (ident,))
            if not spec['enabled']:
                db.commit()
                self._held.discard(ident)
        return self.get(owner, ident)

    def cancel(self, owner, ids=None):
        with self.lock, self.connect() as db:
            owned = {row['id'] for row in db.execute('SELECT id FROM automations WHERE owner=? AND archived=0', (owner,))}
            selected = owned if ids is None else owned.intersection(ids)
            db.executemany('UPDATE automations SET archived=1,next_at=NULL,updated_at=? WHERE id=?',
                           [(time.time(), ident) for ident in selected])
            db.executemany("UPDATE automation_runs SET state='canceled',message='计划已取消' WHERE automation_id=? AND state='claimed'",
                           [(ident,) for ident in selected])
            db.commit()
            self._held.difference_update(selected)
        return selected

    def interrupt(self, task, now):
        """Keep a separate attempt so prior output remains in the run history."""
        metadata = task['metadata']
        with self.lock, self.connect() as db:
            run = db.execute('''SELECT r.*,a.archived FROM automation_runs r JOIN automations a ON a.id=r.automation_id
                WHERE r.id=?''', (metadata.get('automation_run_id'),)).fetchone()
            if not run or run['state'] not in {'claimed', 'submitted'}:
                return
            db.execute("UPDATE automation_runs SET state='submitted',task_id=? WHERE id=?", (task['id'], run['id']))
            if not run['archived']:
                db.execute('INSERT OR IGNORE INTO automation_runs VALUES(?,?,?,?,?,?,?,?)',
                           ('recovery-' + task['id'], run['automation_id'], run['scheduled_at'], now,
                            'recovery', 'claimed', task['id'], '上次运行中断，等待续跑'))

    def hold_existing(self):
        with self.lock, self.connect() as db:
            claimed = {r['automation_id'] for r in db.execute("SELECT DISTINCT automation_id FROM automation_runs WHERE state='claimed'")}
            self._held = {s['id'] for s in map(self.unpack, db.execute('SELECT * FROM automations WHERE archived=0'))
                          if (s['enabled'] and s['next_at'] is not None) or s['id'] in claimed}

    def recovery(self, owner):
        with self.lock, self.connect() as db:
            waiting = {r['automation_id']: r for r in db.execute('''SELECT automation_id, MIN(scheduled_at) AS at,
                COUNT(*) AS count, MAX(trigger='recovery') AS interrupted FROM automation_runs
                WHERE state='claimed' GROUP BY automation_id''')}
            plans = []
            for spec in map(self.unpack, db.execute('SELECT * FROM automations WHERE owner=? AND archived=0 ORDER BY next_at', (owner,))):
                if spec['id'] not in self._held:
                    continue
                run = waiting.get(spec['id'])
                summary = {key: spec[key] for key in ('id', 'title', 'project_dir', 'next_at', 'end_at', 'missed_policy')}
                plans.append({**summary, 'waiting_at': run['at'] if run else None,
                              'waiting_runs': run['count'] if run else 0, 'interrupted': bool(run and run['interrupted'])})
            return {'id': self._recovery_id, 'plans': plans}

    def confirm_recovery(self, owner, recovery_id, decision, cancel):
        with self.lock:
            if recovery_id != self._recovery_id:
                raise ValueError('服务已重新启动，请刷新后确认')
            ids = {plan['id'] for plan in self.recovery(owner)['plans']}
            if decision == 'cancel':
                return cancel(owner, ids)
            if decision != 'continue':
                raise ValueError('请选择继续或取消计划')
            self._held.difference_update(ids)
            return {'continued': len(ids)}

    def create_batch(self, owner, items):
        now = time.time()
        prepared = []
        for item in items:
            spec = normalize(item)
            at = next_occurrence(spec, now)
            if at is None:
                raise ValueError('接力任务没有未来执行时间')
            prepared.append((uuid4().hex, spec, at))
        with self.lock, self.connect() as db:
            db.executemany('INSERT INTO automations(id,owner,spec,next_at,created_at,updated_at) VALUES(?,?,?,?,?,?)',
                [(ident, owner, json.dumps(spec, ensure_ascii=False), at, now, now) for ident, spec, at in prepared])
        return [self.get(owner, ident) for ident, _, _ in prepared]

    def runs(self, owner, limit=100):
        with self.connect() as db:
            return [dict(r) for r in db.execute('''SELECT r.*, a.spec FROM automation_runs r JOIN automations a
                ON a.id=r.automation_id WHERE a.owner=? ORDER BY r.created_at DESC LIMIT ?''', (owner, limit))]

    def finish(self, ident, state, task_id=None, message=''):
        with self.connect() as db:
            db.execute('UPDATE automation_runs SET state=?,task_id=?,message=? WHERE id=?', (state, task_id, message[:2000], ident))

    def manual(self, owner, ident, dispatch):
        with self.lock:
            spec = self.get(owner, ident)
            if ident in self._held:
                raise ValueError('请先确认是否继续上次的计划')
            run = {'id': uuid4().hex, 'automation_id': ident, 'scheduled_at': time.time(), 'created_at': time.time(), 'trigger': 'manual', 'state': 'claimed'}
            with self.connect() as db:
                db.execute('INSERT INTO automation_runs VALUES(?,?,?,?,?,?,?,?)',
                    (run['id'], ident, run['scheduled_at'], time.time(), 'manual', 'claimed', None, ''))
            dispatch(spec, run)
            return run

    def tick(self, dispatch, now=None):
        now = time.time() if now is None else now
        with self.lock:
            with self.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                due = db.execute('SELECT * FROM automations WHERE archived=0 AND next_at<=?', (now,)).fetchall()
                for row in due:
                    spec = self.unpack(row)
                    if not spec['enabled'] or spec['id'] in self._held:
                        continue
                    when = row['next_at']
                    future = next_occurrence(spec, now)
                    missed = now - when > 300
                    state = 'skipped' if missed and spec['missed_policy'] == 'skip' else 'claimed'
                    message = '已跳过错过的时段' if state == 'skipped' else ('补跑一次' if missed else '')
                    if spec.get('end_at') and now > spec['end_at']:
                        state, message = 'skipped', '计划已到结束时间'
                    db.execute('INSERT OR IGNORE INTO automation_runs VALUES(?,?,?,?,?,?,?,?)',
                        (uuid4().hex, spec['id'], when, now, 'schedule', state, None, message))
                    db.execute('UPDATE automations SET next_at=? WHERE id=?', (future, spec['id']))
                claimed = db.execute("SELECT r.*,a.owner FROM automation_runs r JOIN automations a ON a.id=r.automation_id WHERE r.state='claimed' AND a.archived=0 ORDER BY r.scheduled_at,r.created_at").fetchall()
            for row in claimed:
                if row['automation_id'] in self._held:
                    continue
                spec = self.get(row['owner'], row['automation_id'])
                if not spec['enabled'] and row['trigger'] == 'schedule':
                    self.finish(row['id'], 'skipped', message='计划已暂停')
                    continue
                dispatch(spec, dict(row))

    def calendar(self, owner, start, end):
        if end <= start or end - start > 93 * 86400:
            raise ValueError('日历查询范围必须为 1–93 天')
        events = []
        with self.lock:
            specs = [spec for spec in self.list(owner) if spec['id'] not in self._held]
        for spec in specs:
            if not spec['enabled'] or not spec['next_at']:
                continue
            at = next_occurrence(spec, max(start - .001, spec['next_at'] - .001))
            count = 0
            while at is not None and at < end and count < 2000 and len(events) < 10000:
                events.append({'automation_id': spec['id'], 'at': at, 'title': spec['title']})
                at = next_occurrence(spec, at + .001)
                count += 1
        return events
