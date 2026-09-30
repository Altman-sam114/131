"""SQLite-backed platform metadata store."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from uuid import uuid4
from typing import Any


class PlatformDatabase:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                create table if not exists workspace_projects (
                    owner text not null, path text not null, name text not null,
                    primary key(owner, path)
                );
                create table if not exists prompt_templates (
                    id text primary key, owner text not null, title text not null,
                    content text not null, project text not null, model text not null,
                    effort text not null, favorite integer not null default 0,
                    archived integer not null default 0, updated_at real not null
                );
                create table if not exists platform_users (
                    name text primary key,
                    role text not null,
                    group_name text not null,
                    created_at real not null,
                    updated_at real not null
                );
                create table if not exists git_accounts (
                    id text primary key,
                    owner text not null,
                    provider text not null,
                    label text not null,
                    username text not null,
                    auth_type text not null,
                    secret_ref text not null,
                    repo_scope text not null,
                    status text not null,
                    created_at real not null,
                    updated_at real not null
                );
                create table if not exists platform_groups (
                    name text primary key,
                    description text not null,
                    workspace_root text not null,
                    max_concurrent_tasks integer not null,
                    created_at real not null,
                    updated_at real not null
                );
                create table if not exists alert_rules (
                    id text primary key,
                    name text not null,
                    metric text not null,
                    operator text not null,
                    threshold real not null,
                    severity text not null,
                    enabled integer not null,
                    created_at real not null,
                    updated_at real not null
                );
                create table if not exists alert_events (
                    id text primary key,
                    fingerprint text not null unique,
                    rule_id text not null,
                    severity text not null,
                    status text not null,
                    message text not null,
                    first_seen real not null,
                    last_seen real not null,
                    acknowledged_by text not null,
                    acknowledged_at real not null,
                    resolved_at real not null,
                    metadata text not null
                );
                create table if not exists platform_audit (
                    id text primary key,
                    ts real not null,
                    actor text not null,
                    action text not null,
                    target_type text not null,
                    target_id text not null,
                    message text not null,
                    metadata text not null
                );
                """
            )

    def list_projects(self, owner):
        with self._connect() as conn:
            return [dict(row) for row in conn.execute('select path, name from workspace_projects where owner=? order by name', (owner,))]

    def save_project(self, owner, path, name):
        with self._connect() as conn:
            conn.execute('insert into workspace_projects(owner,path,name) values(?,?,?) on conflict(owner,path) do update set name=excluded.name', (owner,path,name))
        return {'path': path, 'name': name}

    def list_prompts(self, owner: str) -> list[dict]:
        with self._connect() as conn:
            return [dict(row) for row in conn.execute(
                "select * from prompt_templates where owner=? and archived=0 order by favorite desc, updated_at desc", (owner,))]

    def save_prompt(self, owner: str, data: dict, prompt_id: str = "") -> dict:
        title, content = str(data.get("title") or "").strip(), str(data.get("content") or "").strip()
        if not title or not content or len(title) > 200 or len(content) > 100000:
            raise ValueError("提示词标题与内容必填，标题最多 200 字，内容最多 100000 字")
        prompt_id = prompt_id or str(uuid4())
        values = (title, content, str(data.get("project") or "")[:2048], str(data.get("model") or "")[:200],
                  str(data.get("effort") or "high")[:20], int(bool(data.get("favorite"))), time.time(), prompt_id, owner)
        with self._connect() as conn:
            found = conn.execute("select owner from prompt_templates where id=?", (prompt_id,)).fetchone()
            if found and found["owner"] != owner:
                raise ValueError("无权修改此提示词")
            if found:
                conn.execute("update prompt_templates set title=?,content=?,project=?,model=?,effort=?,favorite=?,updated_at=? where id=? and owner=?", values)
            else:
                conn.execute("insert into prompt_templates(title,content,project,model,effort,favorite,updated_at,id,owner) values(?,?,?,?,?,?,?,?,?)", values)
            return dict(conn.execute("select * from prompt_templates where id=?", (prompt_id,)).fetchone())

    def archive_prompt(self, owner: str, prompt_id: str) -> bool:
        with self._connect() as conn:
            return bool(conn.execute("update prompt_templates set archived=1 where id=? and owner=?", (prompt_id, owner)).rowcount)

    def seed_users(self, users: list[dict[str, Any]]) -> None:
        if self.list_users():
            return
        self.replace_users(users)

    def list_users(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("select name, role, group_name from platform_users order by name").fetchall()
        return [{"name": row["name"], "role": row["role"], "group": row["group_name"]} for row in rows]


    def seed_groups(self, groups: list[dict[str, Any]]) -> None:
        if self.list_groups():
            return
        self.replace_groups(groups)

    def list_groups(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("select * from platform_groups order by name").fetchall()
        return [self._group_row(row) for row in rows]

    def replace_groups(self, groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
        now = time.time()
        cleaned = []
        seen = set()
        for item in groups:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name or name in seen:
                continue
            cleaned.append(
                {
                    "name": name,
                    "description": str(item.get("description") or ""),
                    "workspace_root": str(item.get("workspace_root") or ""),
                    "max_concurrent_tasks": max(1, int(item.get("max_concurrent_tasks") or 4)),
                }
            )
            seen.add(name)
        if not cleaned:
            cleaned = [{"name": "default", "description": "Default developer group", "workspace_root": "", "max_concurrent_tasks": 4}]
        with self._connect() as conn:
            conn.execute("delete from platform_groups")
            conn.executemany(
                "insert into platform_groups(name, description, workspace_root, max_concurrent_tasks, created_at, updated_at) values (?, ?, ?, ?, ?, ?)",
                [(group["name"], group["description"], group["workspace_root"], group["max_concurrent_tasks"], now, now) for group in cleaned],
            )
        return self.list_groups()

    def seed_alert_rules(self, rules: list[dict[str, Any]]) -> None:
        if self.list_alert_rules():
            return
        for rule in rules:
            self.upsert_alert_rule(rule)

    def list_alert_rules(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("select * from alert_rules order by severity, name").fetchall()
        return [self._alert_rule_row(row) for row in rows]

    def upsert_alert_rule(self, payload: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        rule_id = str(payload.get("id") or uuid4())
        operator = str(payload.get("operator") or ">").strip()
        if operator not in {">", ">=", "<", "<=", "=="}:
            operator = ">"
        severity = str(payload.get("severity") or "warning").lower()
        if severity not in {"info", "warning", "critical"}:
            severity = "warning"
        row = {
            "id": rule_id,
            "name": str(payload.get("name") or payload.get("metric") or "alert-rule"),
            "metric": str(payload.get("metric") or "tasks.rate_limited"),
            "operator": operator,
            "threshold": float(payload.get("threshold") if payload.get("threshold") is not None else 0),
            "severity": severity,
            "enabled": 1 if bool(payload.get("enabled", True)) else 0,
        }
        with self._connect() as conn:
            conn.execute(
                """
                insert into alert_rules(id, name, metric, operator, threshold, severity, enabled, created_at, updated_at)
                values (:id, :name, :metric, :operator, :threshold, :severity, :enabled, :created_at, :updated_at)
                on conflict(id) do update set
                    name=excluded.name,
                    metric=excluded.metric,
                    operator=excluded.operator,
                    threshold=excluded.threshold,
                    severity=excluded.severity,
                    enabled=excluded.enabled,
                    updated_at=excluded.updated_at
                """,
                {**row, "created_at": now, "updated_at": now},
            )
        return self.get_alert_rule(rule_id) or row

    def get_alert_rule(self, rule_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("select * from alert_rules where id = ?", (rule_id,)).fetchone()
        return self._alert_rule_row(row) if row else None

    def delete_alert_rule(self, rule_id: str) -> dict[str, Any] | None:
        rule = self.get_alert_rule(rule_id)
        if not rule:
            return None
        with self._connect() as conn:
            conn.execute("delete from alert_rules where id = ?", (rule_id,))
        return rule

    def replace_users(self, users: list[dict[str, Any]]) -> list[dict[str, Any]]:
        now = time.time()
        cleaned = []
        seen = set()
        for item in users:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name or name in seen:
                continue
            role = str(item.get("role") or "user").lower()
            if role not in {"admin", "user"}:
                role = "user"
            group = str(item.get("group") or "default")
            cleaned.append({"name": name, "role": role, "group": group})
            seen.add(name)
        if not any(user["role"] == "admin" for user in cleaned):
            cleaned.insert(0, {"name": "admin", "role": "admin", "group": "platform"})
        with self._connect() as conn:
            conn.execute("delete from platform_users")
            conn.executemany(
                "insert into platform_users(name, role, group_name, created_at, updated_at) values (?, ?, ?, ?, ?)",
                [(user["name"], user["role"], user["group"], now, now) for user in cleaned],
            )
        return self.list_users()

    def list_git_accounts(self, owner: str | None = None, *, include_all: bool = False) -> list[dict[str, Any]]:
        query = "select * from git_accounts"
        params: tuple[Any, ...] = ()
        if owner and not include_all:
            query += " where owner = ?"
            params = (owner,)
        query += " order by updated_at desc"
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._git_row(row) for row in rows]

    def upsert_git_account(self, payload: dict[str, Any], actor: dict[str, Any]) -> dict[str, Any]:
        owner = str(payload.get("owner") or actor.get("name") or "admin")
        if actor.get("role") != "admin":
            owner = str(actor.get("name") or owner)
        account_id = str(payload.get("id") or uuid4())
        now = time.time()
        row = {
            "id": account_id,
            "owner": owner,
            "provider": str(payload.get("provider") or "github"),
            "label": str(payload.get("label") or payload.get("username") or "git-account"),
            "username": str(payload.get("username") or ""),
            "auth_type": str(payload.get("auth_type") or "secret_ref"),
            "secret_ref": str(payload.get("secret_ref") or payload.get("ssh_secret_ref") or ""),
            "repo_scope": str(payload.get("repo_scope") or "all"),
            "status": "configured" if str(payload.get("secret_ref") or payload.get("ssh_secret_ref") or "") else "missing_secret",
        }
        with self._connect() as conn:
            conn.execute(
                """
                insert into git_accounts(id, owner, provider, label, username, auth_type, secret_ref, repo_scope, status, created_at, updated_at)
                values (:id, :owner, :provider, :label, :username, :auth_type, :secret_ref, :repo_scope, :status, :created_at, :updated_at)
                on conflict(id) do update set
                    owner=excluded.owner,
                    provider=excluded.provider,
                    label=excluded.label,
                    username=excluded.username,
                    auth_type=excluded.auth_type,
                    secret_ref=excluded.secret_ref,
                    repo_scope=excluded.repo_scope,
                    status=excluded.status,
                    updated_at=excluded.updated_at
                """,
                {**row, "created_at": now, "updated_at": now},
            )
        return self.get_git_account(account_id) or row

    def get_git_account(self, account_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("select * from git_accounts where id = ?", (account_id,)).fetchone()
        return self._git_row(row) if row else None

    def delete_git_account(self, account_id: str) -> dict[str, Any] | None:
        account = self.get_git_account(account_id)
        if not account:
            return None
        with self._connect() as conn:
            conn.execute("delete from git_accounts where id = ?", (account_id,))
        return account


    def upsert_alert_event(self, alert: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        fingerprint = str(alert.get("fingerprint") or f"{alert.get('id')}:{alert.get('metric')}")
        existing = self.get_alert_event_by_fingerprint(fingerprint)
        if existing and existing.get("status") in {"acknowledged", "active"}:
            with self._connect() as conn:
                conn.execute(
                    "update alert_events set severity = ?, message = ?, last_seen = ?, metadata = ? where fingerprint = ?",
                    (
                        str(alert.get("severity") or existing["severity"]),
                        str(alert.get("message") or existing["message"]),
                        now,
                        json.dumps(alert.get("metadata") or {}, ensure_ascii=False, sort_keys=True),
                        fingerprint,
                    ),
                )
            return self.get_alert_event_by_fingerprint(fingerprint) or existing
        row = {
            "id": str(uuid4()),
            "fingerprint": fingerprint,
            "rule_id": str(alert.get("id") or alert.get("rule_id") or ""),
            "severity": str(alert.get("severity") or "warning"),
            "status": "active",
            "message": str(alert.get("message") or "alert"),
            "first_seen": now,
            "last_seen": now,
            "acknowledged_by": "",
            "acknowledged_at": 0.0,
            "resolved_at": 0.0,
            "metadata": json.dumps(alert.get("metadata") or {}, ensure_ascii=False, sort_keys=True),
        }
        with self._connect() as conn:
            conn.execute(
                "insert into alert_events(id, fingerprint, rule_id, severity, status, message, first_seen, last_seen, acknowledged_by, acknowledged_at, resolved_at, metadata) values (:id, :fingerprint, :rule_id, :severity, :status, :message, :first_seen, :last_seen, :acknowledged_by, :acknowledged_at, :resolved_at, :metadata)",
                row,
            )
        return self._alert_event_row(row)

    def get_alert_event_by_fingerprint(self, fingerprint: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("select * from alert_events where fingerprint = ?", (fingerprint,)).fetchone()
        return self._alert_event_row(row) if row else None

    def get_alert_event(self, event_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("select * from alert_events where id = ?", (event_id,)).fetchone()
        return self._alert_event_row(row) if row else None

    def list_alert_events(self, *, include_resolved: bool = False, limit: int = 200) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 500))
        query = "select * from alert_events"
        params: tuple[Any, ...] = ()
        if not include_resolved:
            query += " where status != 'resolved'"
        query += " order by last_seen desc limit ?"
        params = (*params, limit)
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._alert_event_row(row) for row in rows]

    def acknowledge_alert_event(self, event_id: str, actor: str) -> dict[str, Any] | None:
        now = time.time()
        with self._connect() as conn:
            conn.execute("update alert_events set status = 'acknowledged', acknowledged_by = ?, acknowledged_at = ? where id = ?", (actor, now, event_id))
        return self.get_alert_event(event_id)

    def resolve_missing_alerts(self, active_fingerprints: set[str]) -> None:
        now = time.time()
        with self._connect() as conn:
            rows = conn.execute("select fingerprint from alert_events where status != 'resolved'").fetchall()
            for row in rows:
                if row["fingerprint"] not in active_fingerprints:
                    conn.execute("update alert_events set status = 'resolved', resolved_at = ? where fingerprint = ?", (now, row["fingerprint"]))

    def add_audit(self, actor: str, action: str, target_type: str, target_id: str, message: str, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
        row = {
            "id": str(uuid4()),
            "ts": time.time(),
            "actor": actor,
            "action": action,
            "target_type": target_type,
            "target_id": target_id,
            "message": message,
            "metadata": json.dumps(metadata or {}, ensure_ascii=False, sort_keys=True),
        }
        with self._connect() as conn:
            conn.execute(
                "insert into platform_audit(id, ts, actor, action, target_type, target_id, message, metadata) values (:id, :ts, :actor, :action, :target_type, :target_id, :message, :metadata)",
                row,
            )
        return self._audit_row(row)

    def list_audit(
        self,
        limit: int = 200,
        actor: str | None = None,
        action: str | None = None,
        target_type: str | None = None,
        target_id: str | None = None,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 500))
        clauses = []
        params: list[Any] = []
        query = "select * from platform_audit"
        if actor:
            clauses.append("actor = ?")
            params.append(actor)
        if action:
            clauses.append("action = ?")
            params.append(action)
        if target_type:
            clauses.append("target_type = ?")
            params.append(target_type)
        if target_id:
            clauses.append("target_id = ?")
            params.append(target_id)
        if clauses:
            query += " where " + " and ".join(clauses)
        query += " order by ts desc limit ?"
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(query, tuple(params)).fetchall()
        return [self._audit_row(row) for row in rows]

    def summary(self) -> dict[str, Any]:
        with self._connect() as conn:
            users = conn.execute("select count(*) from platform_users").fetchone()[0]
            git_accounts = conn.execute("select count(*) from git_accounts").fetchone()[0]
            groups = conn.execute("select count(*) from platform_groups").fetchone()[0]
            alert_rules = conn.execute("select count(*) from alert_rules").fetchone()[0]
            active_alerts = conn.execute("select count(*) from alert_events where status != 'resolved'").fetchone()[0]
            audit = conn.execute("select count(*) from platform_audit").fetchone()[0]
        return {"path": str(self.path), "users": users, "groups": groups, "git_accounts": git_accounts, "alert_rules": alert_rules, "active_alerts": active_alerts, "audit_records": audit}

    def health(self) -> dict[str, Any]:
        exists = self.path.exists()
        size_bytes = self.path.stat().st_size if exists else 0
        with self._connect() as conn:
            integrity = conn.execute("pragma integrity_check").fetchone()[0]
            journal_mode = conn.execute("pragma journal_mode").fetchone()[0]
            page_count = conn.execute("pragma page_count").fetchone()[0]
            page_size = conn.execute("pragma page_size").fetchone()[0]
            tables = {
                "platform_users": conn.execute("select count(*) from platform_users").fetchone()[0],
                "git_accounts": conn.execute("select count(*) from git_accounts").fetchone()[0],
                "platform_groups": conn.execute("select count(*) from platform_groups").fetchone()[0],
                "alert_rules": conn.execute("select count(*) from alert_rules").fetchone()[0],
                "alert_events": conn.execute("select count(*) from alert_events").fetchone()[0],
                "platform_audit": conn.execute("select count(*) from platform_audit").fetchone()[0],
            }
        return {
            "path": str(self.path),
            "exists": exists,
            "size_bytes": size_bytes,
            "integrity": str(integrity),
            "ok": str(integrity).lower() == "ok",
            "journal_mode": str(journal_mode),
            "page_count": int(page_count),
            "page_size": int(page_size),
            "tables": tables,
        }

    @staticmethod
    def _alert_event_row(row) -> dict[str, Any]:
        metadata = row["metadata"]
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except json.JSONDecodeError:
                metadata = {"raw": metadata}
        return {
            "id": row["id"],
            "fingerprint": row["fingerprint"],
            "rule_id": row["rule_id"],
            "severity": row["severity"],
            "status": row["status"],
            "message": row["message"],
            "first_seen": row["first_seen"],
            "last_seen": row["last_seen"],
            "acknowledged_by": row["acknowledged_by"],
            "acknowledged_at": row["acknowledged_at"],
            "resolved_at": row["resolved_at"],
            "metadata": metadata or {},
        }

    @staticmethod
    def _group_row(row) -> dict[str, Any]:
        return {
            "name": row["name"],
            "description": row["description"],
            "workspace_root": row["workspace_root"],
            "max_concurrent_tasks": row["max_concurrent_tasks"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _alert_rule_row(row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "name": row["name"],
            "metric": row["metric"],
            "operator": row["operator"],
            "threshold": row["threshold"],
            "severity": row["severity"],
            "enabled": bool(row["enabled"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _git_row(row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "owner": row["owner"],
            "provider": row["provider"],
            "label": row["label"],
            "username": row["username"],
            "auth_type": row["auth_type"],
            "secret_ref": row["secret_ref"],
            "repo_scope": row["repo_scope"],
            "status": row["status"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _audit_row(row) -> dict[str, Any]:
        metadata = row["metadata"]
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except json.JSONDecodeError:
                metadata = {"raw": metadata}
        return {
            "id": row["id"],
            "timestamp": row["ts"],
            "actor": row["actor"],
            "action": row["action"],
            "target_type": row["target_type"],
            "target_id": row["target_id"],
            "message": row["message"],
            "metadata": metadata or {},
        }
