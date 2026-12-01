"""Versioned SQLite workflow store; all scheduling facts share platform.db."""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import shutil
import sqlite3
import threading
from typing import Iterator

from .models import WorkflowError, json_text

SCHEMA_VERSION = 2
JSON_FIELDS = {"depends_on_json": "depends_on", "policy_json": "policy", "model_json": "default_model_ref", "acceptance_json": "acceptance", "overrides_json": "overrides", "request_json": "request", "result_json": "result", "receipt_json": "receipt", "snapshot_json": "config_snapshot", "rule_json": "rule", "payload_json": "payload"}


def decode(row):
    if row is None:
        return None
    result = dict(row)
    for key, name in JSON_FIELDS.items():
        if key in result:
            result[name] = json.loads(result.pop(key) or "{}")
    for key in ("enabled", "finish_on_goal", "auto_continue_goal", "require_review", "process_stopped", "accepted", "next_task_next_window"):
        if key in result:
            result[key] = bool(result[key])
    return result


class WorkflowStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.migrate()

    def connect(self):
        conn = sqlite3.connect(str(self.path), timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("pragma busy_timeout=15000")
        conn.execute("pragma foreign_keys=on")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self.lock:
            conn = self.connect()
            try:
                conn.execute("begin immediate")
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.close()

    @contextmanager
    def read(self):
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    def migrate(self):
        with self.lock:
            conn = self.connect()
            try:
                conn.execute("pragma journal_mode=wal")
                conn.executescript("""
                begin immediate;
                create table if not exists workflow_schema_migrations(version integer primary key, applied_at real not null);
                create table if not exists workflow_projects (
                  id text primary key, owner text not null, name text not null,
                  execution_host_id text not null, canonical_workspace text not null,
                  mode text not null, status text not null default 'paused', enabled integer not null default 0,
                  revision integer not null default 1, policy_json text not null, model_json text not null,
                  default_review_policy text not null default 'rules', finish_on_goal integer not null default 0,
                  session_strategy text not null default 'new', controller_owner text not null default 'project_orchestrator',
                  next_run_at real not null default 0, last_dispatched_at real not null default 0,
                  stop_intent text not null default '', wait_reason text not null default '', created_at real not null, updated_at real not null,
                  unique(owner,execution_host_id,canonical_workspace));
                create table if not exists workflow_tasks (
                  id text primary key, project_id text not null references workflow_projects(id), kind text not null,
                  title text not null, objective text not null, scope text not null default '', acceptance_json text not null,
                  overrides_json text not null default '{}', review_policy text not null, position integer not null,
                  status text not null default 'ready', revision integer not null default 1,
                  current_run_id text, accepted_handoff_ref text not null default '', accepted_handoff_hash text not null default '',
                  accepted_handoff_at real, reviewed_revision integer, reviewed_run_id text,
                  normal_continuations integer not null default 0, failure_retries integer not null default 0,
                  quota_waits integer not null default 0, protocol_failures integer not null default 0,
                  no_progress_count integer not null default 0, progress_fingerprint text not null default '',
                  last_summary text not null default '', next_action text not null default '', blocker text,
                  created_at real not null, updated_at real not null);
                create index if not exists workflow_task_order on workflow_tasks(project_id,position,id);
                create unique index if not exists one_long_term_task on workflow_tasks(project_id) where kind='long_term' and status not in ('archived','canceled','shelved','skipped','done');
                create table if not exists workflow_task_revisions (
                  task_id text not null references workflow_tasks(id), revision integer not null, payload_json text not null,
                  created_at real not null, primary key(task_id,revision));
                create table if not exists project_schedules (
                  id text primary key, project_id text not null unique references workflow_projects(id), timezone text not null,
                  rule_json text not null, enabled integer not null, next_at real not null default 0,
                  revision integer not null default 1, updated_at real not null);
                create table if not exists execution_runs (
                  id text primary key, project_id text not null references workflow_projects(id), task_id text not null references workflow_tasks(id),
                  task_revision integer not null, trigger_key text not null unique, nonce text not null,
                  controller_generation integer not null, runner_ref text not null default '', session_id text not null default '',
                  snapshot_json text not null, request_json text not null, status text not null, end_reason text not null default '',
                  deadline_at real, soft_deadline_at real, stop_requested_at real, retry_at real, result_ref text not null default '',
                  result_json text not null default '{}', receipt_json text not null default '{}', result_hash text not null default '',
                  accepted integer not null default 0, process_stopped integer not null default 0,
                  last_transport_event_at real, last_work_event_at real, active_tool_started_at real, runner_heartbeat_at real,
                  last_checkpoint_at real, internal_retry_state text not null default '', phase text not null default 'queued',
                  created_at real not null, started_at real, ended_at real);
                create index if not exists workflow_run_history on execution_runs(task_id,created_at);
                create unique index if not exists one_active_project_run on execution_runs(project_id) where status in ('claimed','starting','running','draining','unknown');
                create table if not exists runner_leases (
                  workspace_key text primary key, run_id text not null unique references execution_runs(id), generation integer not null,
                  holder_id text not null, heartbeat_at real not null, expires_at real not null);
                create table if not exists dispatch_outbox (
                  id integer primary key autoincrement, run_id text not null references execution_runs(id), operation text not null,
                  idempotency_key text not null unique, state text not null default 'pending', created_at real not null,
                  dispatched_at real, acknowledged_at real, error text not null default '', unique(run_id,operation));
                create table if not exists workflow_events (
                  sequence integer primary key autoincrement, project_id text not null references workflow_projects(id),
                  task_id text, run_id text, type text not null, payload_json text not null, created_at real not null,
                  dedupe_key text unique);
                create table if not exists workflow_idempotency (
                  owner text not null, operation text not null, key text not null, request_hash text not null,
                  response_json text not null, created_at real not null, primary key(owner,operation,key));
                create table if not exists workflow_provider_state (
                  provider_key text primary key, retry_after real not null default 0, failures integer not null default 0,
                  circuit_open integer not null default 0, probe_run_id text, quota_json text not null default '[]', updated_at real not null);
                insert or ignore into workflow_schema_migrations(version,applied_at) values(1,strftime('%s','now'));
                commit;
                """)
                columns = {row[1] for row in conn.execute("pragma table_info(workflow_tasks)")}
                for name, declaration in (("finish_on_goal", "integer not null default 0"), ("depends_on_json", "text not null default '[]'")):
                    if name not in columns:
                        conn.execute(f"alter table workflow_tasks add column {name} {declaration}")
                conn.execute("insert or ignore into workflow_schema_migrations values(2,strftime('%s','now'))")
                if "auto_continue_goal" not in columns:
                    conn.execute("alter table workflow_tasks add column auto_continue_goal integer not null default 0")
                conn.execute("insert or ignore into workflow_schema_migrations values(3,strftime('%s','now'))")
            finally:
                conn.close()

    def backup(self, destination: str | Path, extra_files=()) -> dict:
        destination = Path(destination).expanduser().resolve()
        destination.mkdir(parents=True, exist_ok=False)
        snapshots = []
        for source in [self.path, *[Path(p) for p in extra_files]]:
            if not source.exists():
                continue
            target = destination / source.name
            if target.exists():
                raise WorkflowError("备份文件名冲突")
            if source.suffix == ".db":
                src = sqlite3.connect(str(source))
                dst = sqlite3.connect(str(target))
                try:
                    src.backup(dst)
                finally:
                    dst.close()
                    src.close()
            else:
                shutil.copy2(source, target)
            snapshots.append(str(target))
        return {"schema_version": SCHEMA_VERSION, "directory": str(destination), "files": snapshots, "restore_instructions": "停止新协调器并确认其进程全部停止；保留当前数据库副本后，用一致备份恢复。旧任务和计划仍按历史读取，不重放错过的触发。"}

    @staticmethod
    def event(conn, project_id, event_type, now, task_id=None, run_id=None, payload=None, dedupe_key=None):
        conn.execute("insert or ignore into workflow_events(project_id,task_id,run_id,type,payload_json,created_at,dedupe_key) values(?,?,?,?,?,?,?)", (project_id, task_id, run_id, event_type, json_text(payload or {}), now, dedupe_key))
