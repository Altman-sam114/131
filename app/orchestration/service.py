"""The only authority for project dispatch, result acceptance, and queue advance.

No runner call is made inside a SQLite transaction. Leases are released only
after a positive process-tree stopped receipt; expiration is diagnostic only.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
import time

from .models import ACTIVE_RUN_STATES, CONTROLLER, TERMINAL_TASK_STATES, WorkflowError, check_revision, checked_text, finite_number, json_text, normalize_mode, normalize_review, uid
from .policy import classify_failure, next_eligible, normalize_policy, normalize_schedule
from .prompts import materialize_request, render_prompt
from .results import MAX_HANDOFF_BYTES, MAX_RESULT_BYTES, atomic_write, normalize_acceptance, read_bounded, safe_path, sha256, validate_result, verify_acceptance
from .runner import SimulatorRunner
from .store import WorkflowStore, decode
from ..workbench import has_goal_command


class ProjectOrchestrator:
    def __init__(self, db_path, runner=None, *, max_concurrent=4, owner_limit=None, clock=None, directory_validator=None, prepare_context=None, legacy_active=None, acquire_lock=True):
        self.store = WorkflowStore(db_path)
        self.runner = runner if runner is not None else SimulatorRunner()
        self.max_concurrent = max(1, int(max_concurrent))
        self.owner_limit = owner_limit
        self.clock = clock or time.time
        self.legacy_active = legacy_active or (lambda: [])
        self.prepare_context = prepare_context
        self.directory_validator = directory_validator
        self.holder_id = uid("controller")
        self.tick_lock = threading.RLock()
        self._closed = False
        self._lock_stream = None
        if acquire_lock:
            self._acquire_lock()

    def _acquire_lock(self):
        path = self.store.path.with_name(self.store.path.name + ".workflow-controller.lock")
        stream = path.open("a+b")
        try:
            if os.name == "nt":
                import msvcrt
                stream.seek(0)
                if not stream.read(1):
                    stream.write(b"0")
                    stream.flush()
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, ImportError):
            stream.close()
            raise WorkflowError("同一数据目录已有项目协调器运行", 409, "controller_locked") from None
        self._lock_stream = stream

    def close(self):
        with self.tick_lock:
            if self._lock_stream is not None:
                if os.name == "nt":
                    import msvcrt
                    self._lock_stream.seek(0)
                    msvcrt.locking(self._lock_stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self._lock_stream.fileno(), fcntl.LOCK_UN)
                self._lock_stream.close()
                self._lock_stream = None
            self._closed = True

    def _project(self, conn, owner, project_id):
        project = decode(conn.execute("select * from workflow_projects where id=?", (project_id,)).fetchone())
        if not project:
            raise WorkflowError("项目不存在", 404, "not_found")
        if project["owner"] != owner:
            raise WorkflowError("无权访问此项目", 403, "forbidden")
        return project

    def _task(self, conn, owner, task_id):
        task = decode(conn.execute("select * from workflow_tasks where id=?", (task_id,)).fetchone())
        if not task:
            raise WorkflowError("任务不存在", 404, "not_found")
        project = self._project(conn, owner, task["project_id"])
        return task, project

    def _schedule(self, conn, project_id):
        return decode(conn.execute("select * from project_schedules where project_id=?", (project_id,)).fetchone())

    def _idempotent(self, conn, owner, operation, key, payload):
        if not key:
            return None
        checked_text(key, "幂等键", 200, required=True)
        row = conn.execute("select * from workflow_idempotency where owner=? and operation=? and key=?", (owner, operation, key)).fetchone()
        if row:
            if row["request_hash"] != sha256(json_text(payload).encode()):
                raise WorkflowError("相同幂等键不能对应不同请求", 409, "idempotency_conflict")
            return json.loads(row["response_json"])
        return None

    def _remember(self, conn, owner, operation, key, payload, response, now):
        if key:
            conn.execute("insert into workflow_idempotency values(?,?,?,?,?,?)", (owner, operation, key, sha256(json_text(payload).encode()), json_text(response), now))
        return response

    def _workspace(self, owner, value):
        value = checked_text(value, "项目目录", 4096, required=True)
        if self.directory_validator:
            value = self.directory_validator(owner, value)
        path = Path(value).expanduser().resolve(strict=True)
        if not path.is_dir():
            raise WorkflowError("项目目录不存在")
        return str(path)

    @staticmethod
    def _model_ref(value):
        if isinstance(value, str):
            value = {"model_id": value}
        if value is None:
            return {}
        if not isinstance(value, dict):
            raise WorkflowError("模型引用必须是对象")
        # Whitelist metadata: neither browser nor immutable snapshots receive credentials.
        allowed = {"model_id", "id", "effort", "reasoning_effort", "provider_key", "provider", "execution_context_id", "context_id", "profile", "cli_version", "config_fingerprint", "capabilities", "catalog_source", "verified", "service_tier", "manual"}
        result = {key: value[key] for key in value if key in allowed}
        if "id" in result and "model_id" not in result:
            result["model_id"] = result.pop("id")
        if "reasoning_effort" in result and "effort" not in result:
            result["effort"] = result.pop("reasoning_effort")
        if len(json_text(result)) > 32000:
            raise WorkflowError("模型元数据过大")
        return result

    def create_project(self, owner, payload, idempotency_key=""):
        if not isinstance(payload, dict):
            raise WorkflowError("项目配置必须是对象")
        now = self.clock()
        with self.store.transaction() as conn:
            previous = self._idempotent(conn, owner, "create_project", idempotency_key, payload)
            if previous is not None:
                return previous
            workspace = self._workspace(owner, payload.get("canonical_workspace", payload.get("workspace", payload.get("project_dir", payload.get("path", "")))))
            host = checked_text(str(payload.get("execution_host_id", "local")), "执行主机", 200, required=True)
            name = checked_text(str(payload.get("name", Path(workspace).name)), "项目名", 200, required=True)
            mode = normalize_mode(payload.get("mode", "queue"))
            policy = normalize_policy(payload.get("policy", payload.get("run_policy")))
            review = normalize_review(payload.get("default_review_policy", payload.get("review_policy", "rules")))
            model = self._model_ref(payload.get("default_model_ref", payload.get("model_ref", payload.get("model"))))
            if payload.get("session_strategy", "new") not in {"new", "resume"}:
                raise WorkflowError("会话策略无效")
            project_id = uid("prj")
            try:
                conn.execute("insert into workflow_projects(id,owner,name,execution_host_id,canonical_workspace,mode,policy_json,model_json,default_review_policy,finish_on_goal,session_strategy,created_at,updated_at) values(?,?,?,?,?,?,?,?,?,?,?,?,?)", (project_id, owner, name, host, workspace, mode, json_text(policy), json_text(model), review, int(bool(payload.get("finish_on_goal", False))), payload.get("session_strategy", "new"), now, now))
            except sqlite3.IntegrityError:
                raise WorkflowError("此用户在该主机的项目目录已登记", 409, "duplicate_workspace") from None
            project = self._project(conn, owner, project_id)
            if payload.get("objective"):
                self._create_task(conn, project, {"title": payload.get("task_title", name), "objective": payload["objective"], "scope": payload.get("scope", ""), "acceptance": payload.get("acceptance", []), "review_policy": payload.get("review_policy", review), "auto_continue_goal": payload.get("auto_continue_goal", True)}, now)
            self.store.event(conn, project_id, "project.created", now)
            return self._remember(conn, owner, "create_project", idempotency_key, payload, self._project_view(conn, project_id), now)

    def _project_view(self, conn, project_id, details=True, offset=0, limit=None):
        project = decode(conn.execute("select * from workflow_projects where id=?", (project_id,)).fetchone())
        project["review_policy"] = project["default_review_policy"]
        project["workspace"] = project["canonical_workspace"]
        project["path"] = project["canonical_workspace"]
        project["next_at"] = project["next_run_at"] or None
        counts = {r[0]:r[1] for r in conn.execute("select status,count(*) from workflow_tasks where project_id=? group by status", (project_id,))}
        project["task_total"] = sum(counts.values())
        offset = min(max(0, int(offset)), max(0, ((project["task_total"]-1)//200)*200))
        query = "select * from workflow_tasks where project_id=? order by position,id"
        params = (project_id,)
        if not details:
            query += " limit 0"
        elif limit is not None:
            query += " limit ? offset ?"
            params = (project_id, min(500,max(1,int(limit))), offset)
        project["tasks"] = [decode(row) for row in conn.execute(query, params)]
        executed = {r[0] for r in conn.execute("select distinct task_id from execution_runs where project_id=?", (project_id,))} if details else set()
        project["movable_task_ids"] = [r[0] for r in conn.execute("select id from workflow_tasks where project_id=? and status in ('ready','draft') order by position,id", (project_id,)) if r[0] not in executed] if details else []
        project["tasks_offset"] = offset
        for task in project["tasks"]:
            task["model_ref"] = task["overrides"]
            task["movable"] = task["status"] in {"ready", "draft"} and task["id"] not in executed
        project["task_counts"] = counts
        project["current_task"] = decode(conn.execute("select * from workflow_tasks where project_id=? and status not in ('done','canceled','skipped','shelved','archived') order by position,id limit 1", (project_id,)).fetchone())
        project["active_run"] = decode(conn.execute("select * from execution_runs where project_id=? and status in ('claimed','starting','running','draining','unknown')", (project_id,)).fetchone())
        if project["active_run"]:
            project["active_run"] = {k: v for k, v in project["active_run"].items() if k not in {"request", "config_snapshot", "result", "receipt"}}
        project["schedule"] = self._schedule(conn, project_id)
        project["next_action"] = project["current_task"]["next_action"] if project["current_task"] else "队列全部完成" if project["task_total"] else "添加目标或任务"
        if not details:
            project.pop("tasks")
        return project

    def list_projects(self, owner, details=True):
        with self.store.read() as conn:
            ids = [row[0] for row in conn.execute("select id from workflow_projects where owner=? order by updated_at desc,id", (owner,))]
            return [self._project_view(conn, item, details=details) for item in ids]

    def get_project(self, owner, project_id, offset=0, limit=None):
        with self.store.read() as conn:
            self._project(conn, owner, project_id)
            return self._project_view(conn, project_id, offset=offset, limit=limit)

    def update_project(self, owner, project_id, payload, expected_revision=None, idempotency_key=""):
        now = self.clock()
        with self.store.transaction() as conn:
            previous = self._idempotent(conn, owner, "update_project:" + project_id, idempotency_key, payload)
            if previous is not None:
                return previous
            project = self._project(conn, owner, project_id)
            check_revision(project, expected_revision if expected_revision is not None else payload.get("expected_revision"))
            name = checked_text(payload.get("name", project["name"]), "项目名", 200, required=True)
            mode = normalize_mode(payload.get("mode", project["mode"]))
            policy = normalize_policy({**project["policy"], **(payload.get("policy") or {})})
            model = self._model_ref(payload.get("default_model_ref", payload.get("model_ref", payload.get("model", project["default_model_ref"]))))
            review = normalize_review(payload.get("default_review_policy", payload.get("review_policy", project["default_review_policy"])))
            session = payload.get("session_strategy", project["session_strategy"])
            if session not in {"new", "resume"}:
                raise WorkflowError("会话策略无效")
            if mode != project["mode"]:
                active = conn.execute("select id from execution_runs where project_id=? and status in ('claimed','starting','running','draining','unknown')", (project_id,)).fetchone()
                if mode == "long_term":
                    available = [r[0] for r in conn.execute("select id from workflow_tasks where project_id=? and status not in ('canceled','skipped','shelved','archived')", (project_id,))]
                    keep = payload.get("keep_task_id", payload.get("retained_task_id"))
                    if (len(available) > 1 and not keep) or (keep and keep not in available):
                        raise WorkflowError("切换长期目标前请选择此项目内保留的任务")
                if active:
                    policy["pending_mode"] = mode
                    policy["pending_keep_task_id"] = payload.get("keep_task_id", payload.get("retained_task_id"))
                    mode = project["mode"]
                    self._request_stop(conn, project, "mode_switch", now, pause=False)
                else:
                    self._switch_mode(conn, project, mode, payload.get("keep_task_id", payload.get("retained_task_id")), now)
            conn.execute("update workflow_projects set name=?,mode=?,policy_json=?,model_json=?,default_review_policy=?,finish_on_goal=?,session_strategy=?,revision=revision+1,updated_at=? where id=?", (name, mode, json_text(policy), json_text(model), review, int(bool(payload.get("finish_on_goal", project["finish_on_goal"]))), session, now, project_id))
            if "objective" in payload:
                current = conn.execute("select id from workflow_tasks where project_id=? and status not in ('archived','canceled','shelved','skipped') order by position limit 1", (project_id,)).fetchone()
                if current:
                    self._edit_task(conn, decode(conn.execute("select * from workflow_tasks where id=?", (current[0],)).fetchone()), payload, now)
                else:
                    self._create_task(conn, self._project(conn, owner, project_id), {"title": name, **payload}, now)
            self.store.event(conn, project_id, "project.updated", now, payload={"revision": project["revision"] + 1})
            return self._remember(conn, owner, "update_project:" + project_id, idempotency_key, payload, self._project_view(conn, project_id), now)

    def _switch_mode(self, conn, project, mode, keep_task_id, now):
        if mode == "long_term":
            tasks = conn.execute("select id from workflow_tasks where project_id=? and status not in ('canceled','skipped','shelved','archived') order by position", (project["id"],)).fetchall()
            if len(tasks) > 1 and not keep_task_id:
                raise WorkflowError("切换长期目标前请选择保留的任务")
            keep = keep_task_id or (tasks[0][0] if tasks else None)
            if keep and keep not in {row[0] for row in tasks}:
                raise WorkflowError("保留任务不属于此项目")
            conn.execute("update workflow_tasks set status='shelved',kind='queue',updated_at=? where project_id=? and id!=? and status not in ('canceled','skipped','archived')", (now, project["id"], keep or ""))
            if keep:
                conn.execute("update workflow_tasks set kind='long_term',status=case when status='done' then 'waiting_direction' else status end,updated_at=? where id=?", (now, keep))
        else:
            conn.execute("update workflow_tasks set kind='queue',updated_at=? where project_id=?", (now, project["id"]))
        self.store.event(conn, project["id"], "project.mode_changed", now, payload={"mode": mode, "keep_task_id": keep_task_id})

    def _snapshot_revision(self, conn, task, now):
        keys = ("id", "project_id", "kind", "title", "objective", "scope", "acceptance", "overrides", "review_policy", "revision", "finish_on_goal", "auto_continue_goal", "depends_on")
        snapshot = {key: task[key] for key in keys}
        conn.execute("insert into workflow_task_revisions(task_id,revision,payload_json,created_at) values(?,?,?,?)", (task["id"], task["revision"], json_text(snapshot), now))

    def _create_task(self, conn, project, payload, now):
        title = checked_text(payload.get("title", ""), "任务标题", 240, required=True)
        objective = checked_text(payload.get("objective", payload.get("goal", "")), "任务目标", 100000, required=True)
        scope = checked_text(payload.get("scope", ""), "任务范围", 20000)
        acceptance = normalize_acceptance(payload.get("acceptance", payload.get("criteria")))
        if not acceptance:
            raise WorkflowError("请填写任务验收标准")
        review = normalize_review(payload.get("review_policy", project["default_review_policy"]))
        if review == "rules" and any(c["kind"] == "manual" for c in acceptance):
            raise WorkflowError("规则验收需要预设 command、artifact 或 json 核验；文字标准请选择人工验收或明确选择自报完成")
        overrides = self._model_ref(payload.get("overrides", payload.get("model_ref", payload.get("model"))))
        task_id = uid("task")
        position = conn.execute("select coalesce(max(position),0)+1024 from workflow_tasks where project_id=?", (project["id"],)).fetchone()[0]
        try:
            conn.execute("insert into workflow_tasks(id,project_id,kind,title,objective,scope,acceptance_json,overrides_json,review_policy,position,created_at,updated_at) values(?,?,?,?,?,?,?,?,?,?,?,?)", (task_id, project["id"], project["mode"], title, objective, scope, json_text(acceptance), json_text(overrides), review, position, now, now))
        except sqlite3.IntegrityError:
            raise WorkflowError("长期项目只能有一个未归档的持续任务", 409, "long_term_task_exists") from None
        goal_enabled = bool(payload.get("auto_continue_goal", True)) or has_goal_command(objective)
        conn.execute("update workflow_tasks set finish_on_goal=?,auto_continue_goal=? where id=?", (int(bool(payload.get("finish_on_goal", project["finish_on_goal"]))), int(goal_enabled), task_id))
        task = decode(conn.execute("select * from workflow_tasks where id=?", (task_id,)).fetchone())
        self._snapshot_revision(conn, task, now)
        if payload.get("insert_after_current"):
            current = conn.execute("select id,position from workflow_tasks where project_id=? and id!=? and status not in ('done','canceled','skipped','shelved','archived') order by position limit 1", (project["id"], task_id)).fetchone()
            if current:
                conn.execute("update workflow_tasks set position=position+1024 where project_id=? and position>? and id!=?", (project["id"], current["position"], task_id))
                conn.execute("update workflow_tasks set position=? where id=?", (current["position"] + 1024, task_id))
        conn.execute("update workflow_projects set revision=revision+1,status=case when enabled=1 then 'ready' else status end,updated_at=? where id=?", (now, project["id"]))
        self.store.event(conn, project["id"], "task.created", now, task_id, payload={"revision": 1})
        return decode(conn.execute("select * from workflow_tasks where id=?", (task_id,)).fetchone())

    def create_task(self, owner, project_id, payload, expected_revision=None, idempotency_key=""):
        now = self.clock()
        with self.store.transaction() as conn:
            previous = self._idempotent(conn, owner, "create_task:" + project_id, idempotency_key, payload)
            if previous is not None:
                return previous
            project = self._project(conn, owner, project_id)
            check_revision(project, expected_revision if expected_revision is not None else payload.get("expected_revision"))
            result = self._create_task(conn, project, payload, now)
            return self._remember(conn, owner, "create_task:" + project_id, idempotency_key, payload, result, now)

    def list_tasks(self, owner, project_id):
        with self.store.read() as conn:
            self._project(conn, owner, project_id)
            return [decode(row) for row in conn.execute("select * from workflow_tasks where project_id=? order by position,id", (project_id,))]

    def get_task(self, owner, task_id):
        with self.store.read() as conn:
            task, _ = self._task(conn, owner, task_id)
            return task

    def _edit_task(self, conn, task, payload, now):
        title = checked_text(payload.get("title", task["title"]), "任务标题", 240, required=True)
        objective = checked_text(payload.get("objective", task["objective"]), "任务目标", 100000, required=True)
        scope = checked_text(payload.get("scope", task["scope"]), "任务范围", 20000)
        acceptance = normalize_acceptance(payload.get("acceptance", task["acceptance"]))
        if not acceptance:
            raise WorkflowError("请填写验收标准")
        overrides = self._model_ref(payload.get("overrides", payload.get("model_ref", task["overrides"])))
        review = normalize_review(payload.get("review_policy", task["review_policy"]))
        if review == "rules" and any(c["kind"] == "manual" for c in acceptance):
            raise WorkflowError("规则验收需要独立核验规则；文字标准请选择人工验收或自报完成")
        active = conn.execute("select id from execution_runs where task_id=? and status in ('claimed','starting','running','draining','unknown')", (task["id"],)).fetchone()
        status = "active" if active else "ready"
        conn.execute("update workflow_tasks set title=?,objective=?,scope=?,acceptance_json=?,overrides_json=?,review_policy=?,revision=revision+1,status=?,reviewed_revision=null,reviewed_run_id=null,protocol_failures=0,no_progress_count=0,updated_at=? where id=?", (title, objective, scope, json_text(acceptance), json_text(overrides), review, status, now, task["id"]))
        goal_enabled = bool(payload.get("auto_continue_goal", task["auto_continue_goal"])) or has_goal_command(objective)
        conn.execute("update workflow_tasks set finish_on_goal=?,auto_continue_goal=? where id=?", (int(bool(payload.get("finish_on_goal", task["finish_on_goal"]))), int(goal_enabled), task["id"]))
        self._snapshot_revision(conn, decode(conn.execute("select * from workflow_tasks where id=?", (task["id"],)).fetchone()), now)
        conn.execute("update workflow_projects set revision=revision+1,status=case when enabled=1 then 'ready' else status end,updated_at=? where id=?", (now, task["project_id"]))
        self.store.event(conn, task["project_id"], "task.revised", now, task["id"], payload={"revision": task["revision"] + 1, "applies": "next_run" if active else "now"})
        return decode(conn.execute("select * from workflow_tasks where id=?", (task["id"],)).fetchone())

    def update_task(self, owner, task_id, payload, expected_revision=None, idempotency_key=""):
        now = self.clock()
        with self.store.transaction() as conn:
            previous = self._idempotent(conn, owner, "update_task:" + task_id, idempotency_key, payload)
            if previous is not None:
                return previous
            task, project = self._task(conn, owner, task_id)
            check_revision(task, expected_revision if expected_revision is not None else payload.get("expected_revision"))
            result = self._edit_task(conn, task, payload, now)
            if payload.get("apply_after_drain"):
                self._request_stop(conn, project, "revision_changed", now, pause=False)
            return self._remember(conn, owner, "update_task:" + task_id, idempotency_key, payload, result, now)

    def task_action(self, owner, task_id, payload, expected_revision=None, idempotency_key=""):
        now = self.clock()
        with self.store.transaction() as conn:
            previous = self._idempotent(conn, owner, "task_action:" + task_id, idempotency_key, payload)
            if previous is not None:
                return previous
            task, project = self._task(conn, owner, task_id)
            check_revision(task, expected_revision if expected_revision is not None else payload.get("expected_revision"))
            action = payload.get("action")
            if action not in {"retry", "skip", "cancel"}:
                raise WorkflowError("任务操作无效")
            active = conn.execute("select 1 from execution_runs where task_id=? and process_stopped=0", (task_id,)).fetchone()
            if action == "retry":
                if active or task["status"] in TERMINAL_TASK_STATES or task["status"] == "waiting_review":
                    raise WorkflowError("当前任务不能重新执行", 409, "task_action_conflict")
                conn.execute("update workflow_tasks set status='ready',blocker=null,protocol_failures=0,no_progress_count=0 where id=?", (task_id,))
            else:
                if active:
                    self._request_stop(conn, project, "task_" + action, now, pause=False)
                conn.execute("update workflow_tasks set status=? where id=?", ("skipped" if action == "skip" else "canceled", task_id))
            conn.execute("update workflow_tasks set revision=revision+1,updated_at=? where id=?", (now, task_id))
            changed = decode(conn.execute("select * from workflow_tasks where id=?", (task_id,)).fetchone())
            self._snapshot_revision(conn, changed, now)
            conn.execute("update workflow_projects set revision=revision+1,updated_at=? where id=?", (now, project["id"]))
            self.store.event(conn, project["id"], "task.action", now, task_id, payload={"action": action})
            return self._remember(conn, owner, "task_action:" + task_id, idempotency_key, payload, changed, now)

    def reorder_queue(self, owner, project_id, task_ids, expected_revision=None, idempotency_key=""):
        if isinstance(task_ids, dict):
            expected_revision = task_ids.get("expected_revision", expected_revision)
            task_ids = task_ids.get("task_ids", task_ids.get("order"))
        if not isinstance(task_ids, list) or len(set(task_ids)) != len(task_ids):
            raise WorkflowError("队列排序必须包含不重复的任务 ID")
        with self.store.transaction() as conn:
            payload = {"task_ids": task_ids, "expected_revision": expected_revision}
            previous = self._idempotent(conn, owner, "reorder:" + project_id, idempotency_key, payload)
            if previous is not None:
                return previous
            project = self._project(conn, owner, project_id)
            check_revision(project, expected_revision)
            movable = [row[0] for row in conn.execute("select t.id from workflow_tasks t where project_id=? and status in ('ready','draft') and not exists(select 1 from execution_runs r where r.task_id=t.id) order by position", (project_id,))]
            if set(task_ids) != set(movable):
                raise WorkflowError("只能重排尚未执行的任务，且必须包含全部待执行任务", 409, "queue_conflict")
            positions = [row[0] for row in conn.execute("select position from workflow_tasks where id in (select t.id from workflow_tasks t where project_id=? and status in ('ready','draft') and not exists(select 1 from execution_runs r where r.task_id=t.id)) order by position", (project_id,))]
            for task_id, position in zip(task_ids, positions):
                conn.execute("update workflow_tasks set position=?,updated_at=? where id=?", (position, self.clock(), task_id))
            conn.execute("update workflow_projects set revision=revision+1,updated_at=? where id=?", (self.clock(), project_id))
            self.store.event(conn, project_id, "queue.reordered", self.clock(), payload={"task_ids": task_ids})
            return self._remember(conn, owner, "reorder:" + project_id, idempotency_key, payload, self._project_view(conn, project_id), self.clock())

    def _request_stop(self, conn, project, reason, now, pause=True):
        project_id = project["id"]
        conn.execute("update workflow_projects set enabled=case when ? then 0 else enabled end,stop_intent=?,status='draining',wait_reason=?,updated_at=? where id=?", (int(pause), reason, reason, now, project_id))
        for run in conn.execute("select id,status,runner_ref from execution_runs where project_id=? and status in ('claimed','starting','running','draining','unknown')", (project_id,)).fetchall():
            pending = conn.execute("select state from dispatch_outbox where run_id=? and operation='launch'", (run["id"],)).fetchone()
            if run["status"] == "claimed" and pending and pending["state"] == "pending":
                # No dispatch intent has been consumed: it is safe to cancel without a process call.
                conn.execute("update dispatch_outbox set state='canceled' where run_id=? and operation='launch'", (run["id"],))
                conn.execute("update execution_runs set status='interrupted',end_reason=?,process_stopped=1,ended_at=? where id=?", (reason, now, run["id"]))
                conn.execute("delete from runner_leases where run_id=?", (run["id"],))
                conn.execute("update workflow_tasks set current_run_id=null,status=case when ? then 'paused' else 'ready' end where current_run_id=?", (int(pause), run["id"]))
            else:
                conn.execute("update execution_runs set status='draining',end_reason=?,stop_requested_at=coalesce(stop_requested_at,?) where id=?", (reason, now, run["id"]))
                conn.execute("insert or ignore into dispatch_outbox(run_id,operation,idempotency_key,created_at) values(?,'stop',?,?)", (run["id"], run["id"] + ":stop", now))
        self.store.event(conn, project_id, "project.stop_requested", now, payload={"reason": reason})

    def project_action(self, owner, project_id, action, expected_revision=None, idempotency_key=""):
        payload = action if isinstance(action, dict) else {"action": action}
        action = payload.get("action", "")
        now = self.clock()
        with self.store.transaction() as conn:
            previous = self._idempotent(conn, owner, "action:" + project_id, idempotency_key, payload)
            if previous is not None:
                return previous
            project = self._project(conn, owner, project_id)
            check_revision(project, expected_revision if expected_revision is not None else payload.get("expected_revision"))
            if action in {"start", "resume", "retry"}:
                if project["stop_intent"] and conn.execute("select 1 from execution_runs where project_id=? and process_stopped=0 and status in ('draining','unknown')", (project_id,)).fetchone():
                    raise WorkflowError("旧执行尚未确认停止，不能启动新执行", 409, "stop_unconfirmed")
                conn.execute("update workflow_projects set enabled=1,status='ready',stop_intent='',wait_reason='',next_run_at=case when ? then next_run_at else 0 end where id=?", (int(action == "resume"), project_id))
                conn.execute("update workflow_tasks set status='ready',blocker=null where project_id=? and status in ('paused','blocked','needs_auth','needs_configuration','needs_attention')", (project_id,))
            elif action in {"pause", "stop", "drain", "interrupt"}:
                self._request_stop(conn, project, "user_" + action, now, pause=True)
            elif action in {"finish", "finish_goal"}:
                self._request_stop(conn, project, "user_finish", now, pause=True)
                conn.execute("update workflow_tasks set status='done',updated_at=? where project_id=? and status not in ('canceled','skipped','shelved','archived')", (now, project_id))
            elif action in {"skip", "cancel", "unblock"}:
                task_id = payload.get("task_id")
                task = conn.execute("select * from workflow_tasks where project_id=? and " + ("id=?" if task_id else "status not in ('done','canceled','skipped','shelved','archived')") + " order by position limit 1", (project_id, task_id) if task_id else (project_id,)).fetchone()
                if not task:
                    raise WorkflowError("无当前任务")
                task = decode(task)
                if action == "unblock":
                    conn.execute("update workflow_tasks set status='ready',blocker=null where id=?", (task["id"],))
                else:
                    self._request_stop(conn, project, "task_" + action, now, pause=False)
                    conn.execute("update workflow_tasks set status=?,updated_at=? where id=?", ("skipped" if action == "skip" else "canceled", now, task["id"]))
            else:
                raise WorkflowError("不支持的项目操作")
            conn.execute("update workflow_projects set revision=revision+1,updated_at=? where id=?", (now, project_id))
            self.store.event(conn, project_id, "project.action", now, payload={"action": action})
            return self._remember(conn, owner, "action:" + project_id, idempotency_key, payload, self._project_view(conn, project_id), now)

    def review_task(self, owner, task_id, payload, expected_revision=None, idempotency_key=""):
        now = self.clock()
        with self.store.transaction() as conn:
            previous = self._idempotent(conn, owner, "review:" + task_id, idempotency_key, payload)
            if previous is not None:
                return previous
            task, project = self._task(conn, owner, task_id)
            check_revision(task, expected_revision if expected_revision is not None else payload.get("task_revision", payload.get("expected_revision")))
            if task["status"] != "waiting_review":
                raise WorkflowError("该任务没有等待人工验收的当前结果", 409, "review_conflict")
            run_id = payload.get("run_id", task["current_run_id"])
            run = decode(conn.execute("select * from execution_runs where id=? and task_id=?", (run_id, task_id)).fetchone())
            if not run or run["task_revision"] != task["revision"] or not run["accepted"] or run["result"].get("outcome") != "complete" or not run["process_stopped"]:
                raise WorkflowError("验收结果已过时或不属于此任务版本", 409, "stale_review")
            action = payload.get("action", payload.get("decision", "approve" if payload.get("approved") else "reject"))
            if action in {"approve", "pass"}:
                conn.execute("update workflow_tasks set reviewed_revision=?,reviewed_run_id=? where id=?", (task["revision"], run_id, task_id))
                self._complete_task(conn, project, task, run, now, "manual")
            elif action in {"reject", "changes", "request_changes", "changes_requested"}:
                reason = checked_text(payload.get("reason", payload.get("feedback", "请根据人工验收修改")), "验收反馈", 10000, required=True)
                conn.execute("update workflow_tasks set status='ready',next_action=?,current_run_id=null,updated_at=? where id=?", (reason, now, task_id))
                conn.execute("update workflow_projects set status=case when enabled=1 then 'ready' else 'paused' end,next_run_at=0,wait_reason='' where id=?", (project["id"],))
            elif action == "skip":
                conn.execute("update workflow_tasks set status='skipped',updated_at=? where id=?", (now, task_id))
            else:
                raise WorkflowError("验收动作无效")
            self.store.event(conn, project["id"], "task.reviewed", now, task_id, run_id, {"action": action, "task_revision": task["revision"]})
            self._claim_available(conn, now)
            return self._remember(conn, owner, "review:" + task_id, idempotency_key, payload, decode(conn.execute("select * from workflow_tasks where id=?", (task_id,)).fetchone()), now)

    def list_runs(self, owner, task_id, limit=100, before=None):
        with self.store.read() as conn:
            self._task(conn, owner, task_id)
            query = "select * from execution_runs where task_id=?" + (" and created_at<?" if before is not None else "") + " order by created_at desc,rowid desc limit ?"
            params = (task_id, before, min(500, max(1, int(limit)))) if before is not None else (task_id, min(500, max(1, int(limit))))
            return [decode(row) for row in conn.execute(query, params)]

    def get_schedule(self, owner, project_id):
        with self.store.read() as conn:
            self._project(conn, owner, project_id)
            return self._schedule(conn, project_id) or {"project_id": project_id, "enabled": False, "revision": 0, "timezone": "Asia/Taipei", "rule": {}}

    def set_schedule(self, owner, project_id, payload, expected_revision=None, idempotency_key=""):
        normalized = normalize_schedule(payload)
        now = self.clock()
        with self.store.transaction() as conn:
            project = self._project(conn, owner, project_id)
            previous = self._idempotent(conn, owner, "schedule:" + project_id, idempotency_key, payload)
            if previous is not None:
                return previous
            current = self._schedule(conn, project_id)
            check_revision(current or {"revision": 0}, expected_revision if expected_revision is not None else payload.get("expected_revision"))
            conn.execute("insert into project_schedules(id,project_id,timezone,rule_json,enabled,revision,updated_at) values(?,?,?,?,?,1,?) on conflict(project_id) do update set timezone=excluded.timezone,rule_json=excluded.rule_json,enabled=excluded.enabled,revision=project_schedules.revision+1,updated_at=excluded.updated_at", (uid("schedule"), project_id, normalized["timezone"], json_text(normalized["rule"]), int(normalized["enabled"]), now))
            eligible, _, reason = next_eligible(project, self._schedule(conn, project_id), now)
            conn.execute("update project_schedules set next_at=? where project_id=?", (eligible or 0, project_id))
            self.store.event(conn, project_id, "schedule.updated", now, payload={"next_at": eligible, "reason": reason})
            result = self._schedule(conn, project_id)
            result["preview"] = self._schedule_preview(project, result, now)
            return self._remember(conn, owner, "schedule:" + project_id, idempotency_key, payload, result, now)

    update_schedule = set_schedule

    def _schedule_preview(self, project, schedule, now):
        values, cursor = [], now
        from .policy import allowed_window
        for _ in range(5):
            candidate, deadline = allowed_window(schedule["rule"], cursor)
            if candidate is None:
                break
            values.append({"start_at": candidate, "deadline_at": deadline})
            if deadline is None:
                break
            cursor = deadline
        return values

    def events(self, owner, cursor=0, limit=200):
        with self.store.read() as conn:
            rows = conn.execute("select e.* from workflow_events e join workflow_projects p on p.id=e.project_id where p.owner=? and e.sequence>? order by e.sequence limit ?", (owner, max(0, int(cursor)), min(500, max(1, int(limit)))))
            events = [decode(row) for row in rows]
            return {"events": events, "cursor": events[-1]["sequence"] if events else int(cursor)}

    def read_artifact(self, owner, task_id, run_id=None, reference="handoff", ref=None):
        reference = ref if ref is not None else reference
        with self.store.read() as conn:
            task, project = self._task(conn, owner, task_id)
            run = decode(conn.execute("select * from execution_runs where id=? and task_id=?", (run_id, task_id)).fetchone()) if run_id else None
            if run_id and not run:
                raise WorkflowError("运行不存在", 404, "not_found")
            refs = {}
            if task["accepted_handoff_ref"]:
                refs["handoff"] = task["accepted_handoff_ref"]
                refs[task["accepted_handoff_ref"]] = task["accepted_handoff_ref"]
            if run:
                for name, key in (("handoff", "handoff_path"), ("result", "result_path"), ("receipt", "receipt_path")):
                    relative = Path(run["request"][key]).relative_to(project["canonical_workspace"]).as_posix()
                    refs[name] = relative
                    refs[relative] = relative
            if reference not in refs:
                raise WorkflowError("只可读取此任务已登记的交接与结果引用", 403, "unregistered_artifact")
            path = safe_path(project["canonical_workspace"], refs[reference], exists=True)
            content = read_bounded(path, MAX_HANDOFF_BYTES).decode("utf-8")
            actual_hash = sha256(content.encode())
            if refs[reference] == task["accepted_handoff_ref"] and actual_hash != task["accepted_handoff_hash"]:
                raise WorkflowError("已接受交接的文件摘要已改变", 409, "artifact_changed")
            return {"reference": refs[reference], "content": content, "sha256": actual_hash, "task_id": task_id, "run_id": run_id, "content_type": "application/json" if reference in {"result", "receipt"} else "text/markdown"}

    get_artifact = read_artifact

    def _provider_key(self, project, task=None):
        model = {**project["default_model_ref"], **((task or {}).get("overrides") or {})}
        # Keep unrelated execution contexts out of one cooldown pool.
        return str(model.get("provider_key") or (str(model.get("execution_context_id", project["execution_host_id"])) + ":" + str(model.get("profile", "default")) + ":" + str(model.get("provider", "default"))))

    def _provider(self, conn, key):
        row = conn.execute("select * from workflow_provider_state where provider_key=?", (key,)).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["quota"] = json.loads(result.pop("quota_json"))
        return result

    def _claim_available(self, conn, now):
        active_count = conn.execute("select count(*) from execution_runs where status in ('claimed','starting','running','draining','unknown')").fetchone()[0]
        projects = [decode(row) for row in conn.execute("select * from workflow_projects where enabled=1 and controller_owner=? order by last_dispatched_at,created_at,id", (CONTROLLER,))]
        claimed = []
        legacy = self.legacy_active()
        for project in projects:
            project_id = project["id"]
            if project["stop_intent"]:
                continue
            if conn.execute("select 1 from execution_runs where project_id=? and status in ('claimed','starting','running','draining','unknown')", (project_id,)).fetchone():
                continue
            task = decode(conn.execute("select * from workflow_tasks where project_id=? and status not in ('done','canceled','skipped','shelved','archived') order by position,id limit 1", (project_id,)).fetchone())
            if task is None:
                conn.execute("update workflow_projects set status='done',wait_reason='queue_complete',next_run_at=0 where id=?", (project_id,))
                continue
            if task["status"] not in {"ready", "active", "verifying"}:
                conn.execute("update workflow_projects set status=?,wait_reason=?,next_run_at=0 where id=?", (task["status"], task["status"], project_id))
                continue
            if any(t.get("workspace") == project["canonical_workspace"] for t in legacy):
                conn.execute("update workflow_projects set status='waiting_capacity',wait_reason='legacy_workspace_busy' where id=?", (project_id,))
                continue
            provider_key = self._provider_key(project, task)
            provider = self._provider(conn, provider_key)
            eligible, deadline, reason = next_eligible(project, self._schedule(conn, project_id), now, provider)
            if eligible is None or eligible > now:
                conn.execute("update workflow_projects set status=?,wait_reason=?,next_run_at=? where id=?", ("waiting_window" if reason == "waiting_window" else "waiting_retry", reason, eligible or 0, project_id))
                continue
            workspace_key = sha256((project["execution_host_id"] + "\0" + project["canonical_workspace"]).encode())
            if conn.execute("select 1 from runner_leases where workspace_key=?", (workspace_key,)).fetchone():
                conn.execute("update workflow_projects set status='waiting_capacity',wait_reason='workspace_busy' where id=?", (project_id,))
                continue
            if provider and provider["circuit_open"] and provider["probe_run_id"]:
                conn.execute("update workflow_projects set status='waiting_retry',wait_reason='provider_probe' where id=?", (project_id,))
                continue
            limit = self.owner_limit(project["owner"]) if callable(self.owner_limit) else self.owner_limit
            owner_active = conn.execute("select count(*) from execution_runs r join workflow_projects p on p.id=r.project_id where p.owner=? and r.status in ('claimed','starting','running','draining','unknown')", (project["owner"],)).fetchone()[0]
            if active_count + len(legacy) >= self.max_concurrent or (limit is not None and owner_active + sum(t.get("owner") == project["owner"] for t in legacy) >= max(1, int(limit))):
                conn.execute("update workflow_projects set status='waiting_capacity',wait_reason='capacity' where id=?", (project_id,))
                continue
            run_id, nonce = uid("run"), uid("nonce")
            generation = conn.execute("select coalesce(max(controller_generation),0)+1 from execution_runs where project_id=?", (project_id,)).fetchone()[0]
            snapshot = {**project["default_model_ref"], **task["overrides"], "permission_policy": "yolo", "provider_key": provider_key}
            base = Path(project["canonical_workspace"]) / ".codex-orchestrator/tasks" / task["id"] / "runs" / run_id
            soft = max(now, deadline - project["policy"]["drain_grace_seconds"]) if deadline is not None else None
            session_id = ""
            if project["session_strategy"] == "resume":
                invalid = {json.loads(row[0]).get("session_id") for row in conn.execute("select request_json from execution_runs where task_id=? and end_reason='resume_unavailable'", (task["id"],))}
                previous = next((row for row in conn.execute("select session_id,snapshot_json from execution_runs where task_id=? and session_id!='' and end_reason!='resume_unavailable' order by created_at desc,rowid desc", (task["id"],)) if row["session_id"] not in invalid), None)
                if previous and all(json.loads(previous["snapshot_json"]).get(k) == v for k, v in snapshot.items()):
                    session_id = previous["session_id"]
            request = {"run_id": run_id, "run_nonce": nonce, "project_id": project_id, "task_id": task["id"], "task_revision": task["revision"], "controller_generation": generation, "controller_owner": CONTROLLER, "owner": project["owner"], "workspace": project["canonical_workspace"], "project_dir": project["canonical_workspace"], "execution_host_id": project["execution_host_id"], "drain_grace_seconds": project["policy"]["drain_grace_seconds"], "config_snapshot": snapshot, "model": snapshot.get("model_id", ""), "effort": snapshot.get("effort", ""), "session_id": session_id, "session_strategy": "resume" if session_id else "new", "deadline_at": deadline, "soft_deadline_at": soft, "request_path": str(base / "request.json"), "result_path": str(base / "agent-result.json"), "handoff_path": str(base / "handoff.md"), "receipt_path": str(base / "runner-receipt.json"), "events_path": str(base / "events.jsonl"), "output_schema_path": str(base / "output-schema.json"), "acceptance": task["acceptance"], "task": task, "project": {key: project[key] for key in ("id", "name", "mode", "owner", "canonical_workspace")}}
            try:
                request["prompt"] = render_prompt(project, task, request)
            except (WorkflowError, OSError) as exc:
                conn.execute("update workflow_tasks set status='needs_attention',blocker=? where id=?", (str(exc), task["id"]))
                conn.execute("update workflow_projects set status='needs_attention',wait_reason='handoff_changed' where id=?", (project_id,))
                continue
            conn.execute("insert into execution_runs(id,project_id,task_id,task_revision,trigger_key,nonce,controller_generation,snapshot_json,request_json,status,deadline_at,soft_deadline_at,created_at) values(?,?,?,?,?,?,?,?,?,'claimed',?,?,?)", (run_id, project_id, task["id"], task["revision"], run_id, nonce, generation, json_text(snapshot), json_text(request), deadline, soft, now))
            conn.execute("insert into runner_leases values(?,?,?,?,?,?)", (workspace_key, run_id, generation, self.holder_id, now, now + project["policy"]["lease_seconds"]))
            conn.execute("insert into dispatch_outbox(run_id,operation,idempotency_key,created_at) values(?,'launch',?,?)", (run_id, run_id + ":launch", now))
            conn.execute("update workflow_tasks set status='active',current_run_id=?,updated_at=? where id=?", (run_id, now, task["id"]))
            conn.execute("update workflow_projects set status='starting',wait_reason='',last_dispatched_at=?,next_run_at=0 where id=?", (now, project_id))
            if provider and provider["circuit_open"]:
                conn.execute("update workflow_provider_state set probe_run_id=? where provider_key=?", (run_id, provider_key))
            self.store.event(conn, project_id, "run.claimed", now, task["id"], run_id, {"task_revision": task["revision"], "generation": generation}, run_id + ":claimed")
            active_count += 1
            claimed.append(run_id)
        return claimed

    def _dispatch(self, now):
        with self.store.read() as conn:
            ids = [row[0] for row in conn.execute("select id from dispatch_outbox where state in ('pending','dispatching') order by id")]
        for outbox_id in ids:
            with self.store.transaction() as conn:
                outbox = conn.execute("select * from dispatch_outbox where id=?", (outbox_id,)).fetchone()
                if not outbox or outbox["state"] not in {"pending", "dispatching"}:
                    continue
                run = decode(conn.execute("select * from execution_runs where id=?", (outbox["run_id"],)).fetchone())
                if outbox["operation"] == "launch":
                    project = decode(conn.execute("select * from workflow_projects where id=?", (run["project_id"],)).fetchone())
                    if not project["enabled"] or project["stop_intent"] or run["status"] not in {"claimed", "starting", "unknown"}:
                        conn.execute("update dispatch_outbox set state='canceled' where id=?", (outbox_id,))
                        continue
                    was_dispatching = outbox["state"] == "dispatching"
                    conn.execute("update execution_runs set status='starting',phase='starting' where id=?", (run["id"],))
                else:
                    was_dispatching = False
                conn.execute("update dispatch_outbox set state='dispatching',dispatched_at=coalesce(dispatched_at,?) where id=?", (now, outbox_id))
            try:
                if outbox["operation"] == "launch":
                    existing = self.runner.inspect(run) if was_dispatching else None
                    if existing and existing.get("status") == "unknown":
                        self._mark_unknown(run, now, "启动回执待确认")
                        continue
                    known_started = existing and not existing.get("never_started")
                    if self.prepare_context and not run["config_snapshot"].get("resolved") and not known_started:
                        try:
                            snapshot = self.prepare_context(run["request"])
                        except Exception as error:
                            self._settle(run["id"], {"stopped": True, "exit_code": 1, "failure_kind": "needs_configuration", "status": "not_started"}, now)
                            with self.store.transaction() as conn:
                                conn.execute("update workflow_tasks set blocker=? where id=?", (str(error)[:1000], run["task_id"]))
                            continue
                        request = dict(run["request"])
                        if request.get("session_id"):
                            with self.store.read() as conn:
                                old = conn.execute("select snapshot_json from execution_runs where task_id=? and session_id=? order by created_at desc,rowid desc limit 1", (run["task_id"], request["session_id"])).fetchone()
                            old = json.loads(old[0]) if old else {}
                            if any(old.get(k) != snapshot.get(k) for k in ("execution_context_id", "model", "effort")):
                                request.update(session_id="", session_strategy="new")
                        request = {**request, "config_snapshot": snapshot, "model": snapshot.get("model", snapshot.get("model_id", "")), "effort": snapshot.get("effort") or ""}
                        with self.store.transaction() as conn:
                            conn.execute("update execution_runs set snapshot_json=?,request_json=? where id=?", (json_text(snapshot), json_text(request), run["id"]))
                        run["request"], run["config_snapshot"] = request, snapshot
                    if known_started:
                        receipt = existing
                    else:
                        materialize_request(run["request"])
                        receipt = self.runner.launch(run["request"])
                else:
                    force = run["end_reason"] in {"user_stop", "user_interrupt"} or bool(run["stop_requested_at"] is not None and now >= run["stop_requested_at"] + run["request"].get("drain_grace_seconds", 30))
                    receipt = self.runner.stop(run, force=force)
                if not isinstance(receipt, dict):
                    raise ValueError("runner 回执必须是对象")
                with self.store.transaction() as conn:
                    current = decode(conn.execute("select * from execution_runs where id=?", (run["id"],)).fetchone())
                    if current["controller_generation"] != run["controller_generation"]:
                        continue
                    conn.execute("update dispatch_outbox set state=?,acknowledged_at=?,error='' where id=?", ("acknowledged" if outbox["operation"] == "launch" or receipt.get("stopped") else "pending", now, outbox_id))
                    if outbox["operation"] == "launch":
                        conn.execute("update execution_runs set runner_ref=?,session_id=?,status=case when status='draining' then status else 'running' end,phase=?,started_at=coalesce(started_at,?),runner_heartbeat_at=? where id=?", (str(receipt.get("runner_ref", current["runner_ref"])), str(receipt.get("session_id", current["session_id"])), receipt.get("phase", "connected" if receipt.get("session_id") else "starting"), now, now, run["id"]))
                        self.store.event(conn, run["project_id"], "run.launched", now, run["task_id"], run["id"], {"runner_ref": receipt.get("runner_ref", "")}, run["id"] + ":launched")
                if receipt.get("stopped"):
                    self._settle(run["id"], receipt, now)
            except Exception as exc:
                # Ambiguous launch failures are never blindly retried. Inspection must
                # prove never_started or return a known persistent execution identity.
                with self.store.transaction() as conn:
                    conn.execute("update dispatch_outbox set error=? where id=?", (str(exc)[:2000], outbox_id))
                self._mark_unknown(run, now, "runner 调用待对账: " + str(exc)[:500])

    def _mark_unknown(self, run, now, message):
        with self.store.transaction() as conn:
            conn.execute("update execution_runs set status='unknown',phase='execution_unknown' where id=? and process_stopped=0", (run["id"],))
            conn.execute("update workflow_projects set status='execution_unknown',wait_reason=? where id=?", (message, run["project_id"]))

    def _record_activity(self, run, receipt, now):
        written = []
        with self.store.transaction() as conn:
            current = conn.execute("select process_stopped from execution_runs where id=?", (run["id"],)).fetchone()
            if not current or current[0]:
                return
            phase = receipt.get("phase", "")
            if phase not in {"starting", "connected", "working", "quiet_suspect", "checking", "draining"}:
                phase = run["phase"]
            conn.execute("update execution_runs set runner_heartbeat_at=?,phase=?,session_id=case when ?!='' then ? else session_id end where id=? and process_stopped=0", (now, phase, str(receipt.get("session_id", "")), str(receipt.get("session_id", "")), run["id"]))
            conn.execute("update runner_leases set heartbeat_at=?,expires_at=?,holder_id=? where run_id=?", (now, now + 60, self.holder_id, run["id"]))
            for index, event in enumerate(receipt.get("events", [])[-100:]):
                if event.get("run_id", run["id"]) != run["id"] or event.get("generation", run["controller_generation"]) != run["controller_generation"]:
                    continue
                dedupe = run["id"] + ":event:" + str(event.get("id", event.get("sequence", sha256(json_text(event).encode()))))
                if conn.execute("select 1 from workflow_events where dedupe_key=?", (dedupe,)).fetchone():
                    continue
                kind = event.get("type", event.get("kind", ""))
                if kind:
                    observed = min(now, finite_number(event.get("observed_at"), now))
                    written.append({"observed_at": observed, **event})
                    self.store.event(conn, run["project_id"], "runner." + kind, now, run["task_id"], run["id"], event, run["id"] + ":event:" + str(event.get("id", event.get("sequence", sha256(json_text(event).encode())))))
                    conn.execute("update execution_runs set last_transport_event_at=? where id=?", (observed, run["id"]))
                    if kind in {"work", "working", "item.started", "item.updated", "item.completed", "work_started", "work_activity", "assistant_message", "tool_started", "tool_completed"} or event.get("work_activity"):
                        conn.execute("update execution_runs set last_work_event_at=?,phase='working' where id=?", (observed, run["id"]))
                    if kind == "session_started":
                        conn.execute("update execution_runs set phase='connected' where id=?", (run["id"],))
                    if kind == "tool_started":
                        conn.execute("update execution_runs set active_tool_started_at=? where id=?", (observed, run["id"]))
                    if kind == "tool_completed":
                        conn.execute("update execution_runs set active_tool_started_at=null where id=?", (run["id"],))
                    if kind == "execution_error" and event.get("retrying"):
                        conn.execute("update execution_runs set internal_retry_state='reconnecting' where id=?", (run["id"],))
                    elif kind in {"assistant_message", "tool_started", "tool_completed", "turn_started"}:
                        conn.execute("update execution_runs set internal_retry_state='' where id=?", (run["id"],))
                    if kind in {"internal_retry", "reconnecting"}:
                        conn.execute("update execution_runs set internal_retry_state=? where id=?", (kind, run["id"]))
            if run["status"] != "draining":
                phase = conn.execute("select phase from execution_runs where id=?", (run["id"],)).fetchone()[0]
                conn.execute("update workflow_projects set status=?,wait_reason='' where id=?", (phase or "starting", run["project_id"]))
        if written:
            try:
                request = run["request"]
                relative = Path(request["events_path"]).relative_to(request["workspace"])
                target = safe_path(request["workspace"], relative)
                existing = read_bounded(target, 512 * 1024) if target.exists() else b""
                lines = (existing + b"".join((json_text(e)+"\n").encode() for e in written)).splitlines(keepends=True)
                size = 0
                tail = []
                for line in reversed(lines):
                    if size + len(line) > 512 * 1024:
                        break
                    tail.append(line); size += len(line)
                atomic_write(request["workspace"], relative, b"".join(reversed(tail)))
            except (WorkflowError, OSError):
                pass

    def _poll(self, now):
        with self.store.read() as conn:
            runs = [decode(row) for row in conn.execute("select * from execution_runs where status in ('starting','running','draining','unknown') order by created_at")]
        for run in runs:
            try:
                receipt = self.runner.inspect(run)
            except Exception as exc:
                self._mark_unknown(run, now, "执行状态待确认: " + str(exc)[:500])
                continue
            if receipt.get("stopped") and not receipt.get("never_started"):
                self._record_activity(run, receipt, now)
                self._settle(run["id"], receipt, now)
            elif receipt.get("never_started"):
                with self.store.transaction() as conn:
                    project = decode(conn.execute("select * from workflow_projects where id=?", (run["project_id"],)).fetchone())
                    if project["stop_intent"] or not project["enabled"]:
                        stop_receipt = {"stopped": True, "exit_code": -15, "failure_kind": "user_stop", "never_started": True}
                    else:
                        conn.execute("update execution_runs set status='claimed' where id=?", (run["id"],))
                        conn.execute("update dispatch_outbox set state='pending' where run_id=? and operation='launch'", (run["id"],))
                        stop_receipt = None
                if stop_receipt:
                    self._settle(run["id"], stop_receipt, now)
            elif receipt.get("status") == "unknown":
                self._mark_unknown(run, now, "执行状态待确认；目录租约保留")
            else:
                self._record_activity(run, receipt, now)
                with self.store.read() as conn:
                    live = decode(conn.execute("select * from execution_runs where id=?", (run["id"],)).fetchone())
                    project = decode(conn.execute("select * from workflow_projects where id=?", (run["project_id"],)).fetchone())
                policy = project["policy"]
                last = live["last_work_event_at"] or live["started_at"] or live["created_at"]
                tool = live["active_tool_started_at"]
                timeout = ("startup_timeout" if live["phase"] == "starting" and now - last >= policy["startup_timeout"]
                           else "tool_timeout" if tool and now - tool >= policy["tool_timeout"]
                           else "inactivity_timeout" if not tool and not live["internal_retry_state"] and now - last >= policy["inactivity_timeout"] else "")
                deadline = run["soft_deadline_at"] is not None and now >= run["soft_deadline_at"]
                if not timeout and not tool and now - last >= policy["quiet_after"] and run["status"] != "draining":
                    with self.store.transaction() as conn:
                        conn.execute("update execution_runs set phase='quiet_suspect' where id=?", (run["id"],))
                if (deadline or timeout) and run["status"] != "draining":
                    with self.store.transaction() as conn:
                        conn.execute("update execution_runs set status='draining',phase='draining',end_reason=?,stop_requested_at=? where id=?", ("window_deadline" if deadline else timeout, now, run["id"]))
                        conn.execute("insert or ignore into dispatch_outbox(run_id,operation,idempotency_key,created_at) values(?,'stop',?,?)", (run["id"], run["id"] + ":stop", now))
                        conn.execute("update workflow_projects set status='draining',wait_reason='window_deadline' where id=?", (run["project_id"],))

    def _complete_task(self, conn, project, task, run, now, method):
        result = run["result"]
        if task["kind"] == "long_term" and not (task.get("finish_on_goal") or project["finish_on_goal"]):
            next_action = result.get("next_action", "").strip()
            status = "ready" if next_action else "waiting_direction"
            conn.execute("update workflow_tasks set status=?,current_run_id=null,updated_at=? where id=?", (status, now, task["id"]))
            conn.execute("update workflow_projects set status=?,wait_reason=?,next_run_at=? where id=?", (status, "" if next_action else "waiting_direction", now + project["policy"]["continuation_delay"] if next_action else 0, project["id"]))
            event_type = "task.milestone"
        else:
            conn.execute("update workflow_tasks set status='done',updated_at=? where id=?", (now, task["id"]))
            next_at = 0
            if project["policy"].get("next_task_next_window") and run.get("deadline_at"):
                next_at = run["deadline_at"]
            conn.execute("update workflow_projects set status='ready',wait_reason='',next_run_at=? where id=?", (next_at, project["id"]))
            event_type = "task.completed"
        self.store.event(conn, project["id"], event_type, now, task["id"], run["id"], {"revision": task["revision"], "acceptance_method": method}, run["id"] + ":completed")

    def _provider_failure(self, conn, project, task, run, receipt, category, now):
        key = self._provider_key(project, task)
        current = self._provider(conn, key) or {"failures": 0, "retry_after": 0, "quota": []}
        cooldown = project["policy"]["failure_cooldown"]
        retry_at = now + cooldown + project["policy"].get("jitter_seconds", 0) * (int(run["id"][-8:], 16) / 0xffffffff)
        # retry_after and quota resets are absolute timestamps, never shortened.
        if receipt.get("retry_after") is not None:
            retry_at = max(retry_at, finite_number(receipt["retry_after"]))
        quotas = receipt.get("quota_resets") or receipt.get("quota") or []
        normalized = []
        for bucket in quotas:
            if isinstance(bucket, (float, int)):
                bucket = {"blocked": True, "resets_at": float(bucket)}
            if isinstance(bucket, dict):
                normalized.append(bucket)
                reset = bucket.get("resets_at", bucket.get("resetsAt"))
                if bucket.get("blocked", True) and reset is not None:
                    retry_at = max(retry_at, finite_number(reset))
        if category == "quota" and not normalized and receipt.get("retry_after") is None:
            # Unknown quota remains explicitly unknown and follows configured schedule.
            normalized = []
        failures = current["failures"] + 1
        circuit_open = int(failures >= 3)
        conn.execute("insert into workflow_provider_state(provider_key,retry_after,failures,circuit_open,probe_run_id,quota_json,updated_at) values(?,?,?,?,null,?,?) on conflict(provider_key) do update set retry_after=max(workflow_provider_state.retry_after,excluded.retry_after),failures=excluded.failures,circuit_open=excluded.circuit_open,probe_run_id=null,quota_json=excluded.quota_json,updated_at=excluded.updated_at", (key, retry_at, failures, circuit_open, json_text(normalized or current["quota"]), now))
        return retry_at

    def _settle(self, run_id, receipt, now):
        if not receipt.get("stopped"):
            return False
        if receipt.get("run_id", run_id) != run_id:
            return False
        with self.store.read() as conn:
            run = decode(conn.execute("select * from execution_runs where id=?", (run_id,)).fetchone())
            if not run or run["process_stopped"] or receipt.get("controller_generation", run["controller_generation"]) != run["controller_generation"]:
                return False
            task = decode(conn.execute("select * from workflow_tasks where id=?", (run["task_id"],)).fetchone())
            project = decode(conn.execute("select * from workflow_projects where id=?", (run["project_id"],)).fetchone())
            revision_row = conn.execute("select payload_json from workflow_task_revisions where task_id=? and revision=?", (task["id"], run["task_revision"])).fetchone()
            revision_task = json.loads(revision_row[0])
        validated, validation_error, verification = None, None, None
        stopped_by_request = bool(run["end_reason"] or project["stop_intent"])
        normal = receipt.get("exit_code") == 0 and not receipt.get("failure_kind") and not stopped_by_request
        if normal:
            try:
                validated = validate_result(run, revision_task, project["canonical_workspace"], receipt.get("result"))
                if validated["result"]["outcome"] == "complete" and revision_task["review_policy"] == "rules":
                    verification = verify_acceptance(revision_task, project["canonical_workspace"])
            except (WorkflowError, OSError, ValueError, TypeError) as exc:
                validation_error = str(exc)
        safe_receipt = {key: receipt.get(key) for key in ("exit_code", "status", "stopped", "failure_kind", "http_status", "retry_after", "quota_resets", "session_id") if key in receipt}
        safe_receipt.update({"validation": {"passed": validated is not None, "error": validation_error}, "verification": verification, "run_id": run_id, "task_revision": run["task_revision"], "settled_at": now})
        accepted_copy = None
        with self.store.transaction() as conn:
            current = decode(conn.execute("select * from execution_runs where id=?", (run_id,)).fetchone())
            if current["process_stopped"] or current["controller_generation"] != run["controller_generation"]:
                return False
            task = decode(conn.execute("select * from workflow_tasks where id=?", (run["task_id"],)).fetchone())
            project = decode(conn.execute("select * from workflow_projects where id=?", (run["project_id"],)).fetchone())
            # A pause/revision can arrive while independent verification runs.
            stale = task["revision"] != run["task_revision"] or task["current_run_id"] != run_id
            stop_reason = current["end_reason"] or project["stop_intent"]
            end_reason = stop_reason or ("normal_incomplete" if normal else classify_failure(receipt))
            final_status = "ended" if normal else "interrupted" if stop_reason else "failed"
            if stale:
                end_reason = "stale_revision"
            elif normal and validated is None:
                end_reason = "handoff_invalid"
            elif normal and validated is not None:
                outcome = validated["result"]["outcome"]
                end_reason = "normal_" + outcome
                if outcome == "complete" and verification and not verification["passed"]:
                    end_reason = "acceptance_failed"
            if receipt.get("failure_kind") == "resume_unavailable":
                end_reason = "resume_unavailable"
            safe_receipt.update(end_reason=end_reason, accepted=bool(validated and not stale and not stop_reason), runner_ref=current["runner_ref"])
            if validated:
                safe_receipt.update(result_hash=validated["result_hash"], handoff_ref=validated["handoff_ref"], handoff_hash=validated["handoff_hash"])
            conn.execute("update execution_runs set status=?,phase='stopped',end_reason=?,process_stopped=1,ended_at=?,receipt_json=?,session_id=case when ?!='' then ? else session_id end where id=?", (final_status, end_reason, now, json_text(safe_receipt), str(receipt.get("session_id", "")), str(receipt.get("session_id", "")), run_id))
            conn.execute("delete from runner_leases where run_id=? and generation=?", (run_id, run["controller_generation"]))
            conn.execute("update workflow_provider_state set probe_run_id=null where probe_run_id=?", (run_id,))
            conn.execute("update dispatch_outbox set state=case when operation='launch' then 'acknowledged' else 'acknowledged' end,acknowledged_at=? where run_id=? and state!='canceled'", (now, run_id))
            if validated is not None:
                conn.execute("update execution_runs set result_json=?,result_hash=?,result_ref=?,accepted=? where id=?", (json_text(validated["result"]), validated["result_hash"], Path(run["request"]["result_path"]).relative_to(project["canonical_workspace"]).as_posix(), int(not stale and not stop_reason), run_id))
            if stale:
                if task["status"] not in TERMINAL_TASK_STATES:
                    conn.execute("update workflow_tasks set status='ready',current_run_id=null where id=?", (task["id"],))
                conn.execute("update workflow_projects set next_run_at=0,stop_intent=case when enabled=1 and stop_intent in ('task_skip','task_cancel','revision_changed') then '' else stop_intent end where id=?", (project["id"],))
            elif stop_reason or receipt.get("failure_kind") == "user_stop":
                if task["status"] not in TERMINAL_TASK_STATES:
                    status = "paused" if not project["enabled"] or receipt.get("failure_kind") == "user_stop" else "ready"
                    conn.execute("update workflow_tasks set status=?,current_run_id=null where id=?", (status, task["id"]))
                if receipt.get("failure_kind") == "user_stop" and not stop_reason:
                    conn.execute("update workflow_projects set enabled=0,stop_intent='user_stop',status='paused',wait_reason='user_stop' where id=?", (project["id"],))
                elif stop_reason == "window_deadline":
                    conn.execute("update workflow_projects set status='waiting_window',next_run_at=? where id=?", (max(now, run["deadline_at"] or now), project["id"]))
                elif stop_reason in {"startup_timeout", "tool_timeout", "inactivity_timeout"}:
                    retry_at = self._provider_failure(conn, project, task, run, receipt, "network_failure", now)
                    conn.execute("update workflow_tasks set failure_retries=failure_retries+1 where id=?", (task["id"],))
                    conn.execute("update workflow_projects set stop_intent='',status='waiting_retry',wait_reason=?,next_run_at=? where id=?", (stop_reason, retry_at, project["id"]))
                elif project["enabled"]:
                    conn.execute("update workflow_projects set stop_intent='',status='ready' where id=?", (project["id"],))
                else:
                    conn.execute("update workflow_projects set status=?,wait_reason=? where id=?", ("done" if stop_reason == "user_finish" else "paused", stop_reason, project["id"]))
            elif receipt.get("failure_kind") == "resume_unavailable" and run["request"].get("session_strategy") == "resume":
                conn.execute("update execution_runs set end_reason='resume_unavailable' where id=?", (run_id,))
                conn.execute("update workflow_tasks set status='ready',current_run_id=null,normal_continuations=normal_continuations+1,next_action='原会话不可用，读取交接并开启新会话' where id=?", (task["id"],))
                conn.execute("update workflow_projects set status='ready',wait_reason='resume_unavailable',next_run_at=? where id=?", (now+project["policy"]["continuation_delay"], project["id"]))
            elif not normal:
                category = classify_failure(receipt)
                if category in {"needs_auth", "needs_configuration", "blocked"}:
                    conn.execute("update workflow_tasks set status=?,blocker=?,current_run_id=null where id=?", (category, category, task["id"]))
                    conn.execute("update workflow_projects set status=?,wait_reason=? where id=?", (category, category, project["id"]))
                else:
                    retry_at = self._provider_failure(conn, project, task, run, receipt, category, now)
                    conn.execute("update workflow_tasks set status='ready',current_run_id=null,failure_retries=failure_retries+?,quota_waits=quota_waits+?,last_summary=? where id=?", (int(category != "quota"), int(category == "quota"), category, task["id"]))
                    conn.execute("update workflow_projects set status='waiting_retry',wait_reason=?,next_run_at=? where id=?", ("quota_unknown" if category == "quota" and not receipt.get("quota_resets") and receipt.get("retry_after") is None else category, retry_at, project["id"]))
                    conn.execute("update execution_runs set retry_at=? where id=?", (retry_at, run_id))
            elif validated is None:
                failures = task["protocol_failures"] + 1
                status = "needs_attention" if failures >= project["policy"]["protocol_failure_limit"] else "ready"
                conn.execute("update workflow_tasks set status=?,protocol_failures=?,current_run_id=null,last_summary=? where id=?", (status, failures, validation_error or "交接无效", task["id"]))
                conn.execute("update workflow_projects set status=?,wait_reason='handoff_invalid',next_run_at=? where id=?", (status if status != "ready" else "waiting_retry", now + project["policy"]["protocol_retry_delay"], project["id"]))
            else:
                result = validated["result"]
                fingerprint = sha256(json_text({"summary": result["summary"], "next_action": result["next_action"], "handoff_hash": validated["handoff_hash"], "checks": result["checks"]}).encode())
                no_progress = task["no_progress_count"] + 1 if fingerprint == task["progress_fingerprint"] else 0
                conn.execute("update workflow_tasks set accepted_handoff_ref=?,accepted_handoff_hash=?,accepted_handoff_at=?,last_summary=?,next_action=?,blocker=?,protocol_failures=0,progress_fingerprint=?,no_progress_count=?,updated_at=? where id=?", (validated["handoff_ref"], validated["handoff_hash"], now, result["summary"], result["next_action"], result["blocker"], fingerprint, no_progress, now, task["id"]))
                conn.execute("update execution_runs set last_checkpoint_at=? where id=?", (now, run_id))
                accepted_copy = (project["canonical_workspace"], Path(".codex-orchestrator/tasks") / task["id"] / "handoff.md", validated["handoff_bytes"])
                provider_key = self._provider_key(project, task)
                conn.execute("update workflow_provider_state set failures=0,circuit_open=0,probe_run_id=null,retry_after=0,quota_json='[]',updated_at=? where provider_key=?", (now, provider_key))
                if result["outcome"] == "blocked":
                    conn.execute("update workflow_tasks set status='blocked',current_run_id=null where id=?", (task["id"],))
                    conn.execute("update workflow_projects set status='blocked',wait_reason='blocked' where id=?", (project["id"],))
                elif result["outcome"] == "complete":
                    run["result"] = result
                    if task["review_policy"] == "manual":
                        conn.execute("update workflow_tasks set status='waiting_review' where id=?", (task["id"],))
                        conn.execute("update workflow_projects set status='waiting_review',wait_reason='waiting_review' where id=?", (project["id"],))
                    elif task["review_policy"] == "self_report" or (verification and verification["passed"]):
                        self._complete_task(conn, project, task, run, now, task["review_policy"])
                    else:
                        conn.execute("update workflow_tasks set status='ready',current_run_id=null,normal_continuations=normal_continuations+1,next_action='修复未通过的验收规则' where id=?", (task["id"],))
                        conn.execute("update workflow_projects set status='waiting_retry',wait_reason='acceptance_failed',next_run_at=? where id=?", (now + project["policy"]["continuation_delay"], project["id"]))
                        if no_progress >= project["policy"]["no_progress_limit"]:
                            conn.execute("update workflow_tasks set status='needs_attention' where id=?", (task["id"],))
                else:
                    status = "needs_attention" if no_progress >= project["policy"]["no_progress_limit"] else "ready"
                    conn.execute("update workflow_tasks set status=?,current_run_id=null,normal_continuations=normal_continuations+1 where id=?", (status, task["id"]))
                    conn.execute("update workflow_projects set status=?,wait_reason=?,next_run_at=? where id=?", (status if status != "ready" else "waiting_retry", "no_progress" if status != "ready" else "normal_continuation", now + project["policy"]["continuation_delay"], project["id"]))
            # Deferred mode changes apply only after positive stopped confirmation.
            pending_mode = project["policy"].get("pending_mode")
            if pending_mode:
                self._switch_mode(conn, project, pending_mode, project["policy"].get("pending_keep_task_id"), now)
                policy = {k: v for k, v in project["policy"].items() if not k.startswith("pending_")}
                conn.execute("update workflow_projects set mode=?,policy_json=?,stop_intent='' where id=?", (pending_mode, json_text(policy), project["id"]))
            self.store.event(conn, project["id"], "run.settled", now, task["id"], run_id, {"end_reason": end_reason, "accepted": bool(validated and not stale and not stop_reason), "validation_error": validation_error, "verification": verification}, run_id + ":settled")
            # Completion and the successor outbox are committed together.
            self._claim_available(conn, now)
        try:
            atomic_write(project["canonical_workspace"], Path(run["request"]["receipt_path"]).relative_to(project["canonical_workspace"]), json_text(safe_receipt))
            if accepted_copy:
                atomic_write(*accepted_copy)
        except (WorkflowError, OSError):
            # DB contains the authoritative accepted immutable reference; tick repairs
            # convenience copies from it after a crash or interrupted filesystem write.
            pass
        return True

    def reconcile_handoffs(self):
        with self.store.read() as conn:
            tasks = [dict(row) for row in conn.execute("select t.*,p.canonical_workspace from workflow_tasks t join workflow_projects p on p.id=t.project_id where accepted_handoff_ref!=''")]
        repaired = 0
        for task in tasks:
            try:
                source = safe_path(task["canonical_workspace"], task["accepted_handoff_ref"], exists=True)
                data = read_bounded(source, MAX_HANDOFF_BYTES)
                if sha256(data) != task["accepted_handoff_hash"]:
                    continue
                relative = Path(".codex-orchestrator/tasks") / task["id"] / "handoff.md"
                target = safe_path(task["canonical_workspace"], relative)
                if not target.exists() or sha256(read_bounded(target, MAX_HANDOFF_BYTES)) != task["accepted_handoff_hash"]:
                    atomic_write(task["canonical_workspace"], relative, data)
                    repaired += 1
            except (OSError, WorkflowError):
                continue
        with self.store.read() as conn:
            runs = [decode(row) for row in conn.execute("select * from execution_runs where process_stopped=1 and receipt_json!='{}' order by ended_at desc limit 200")]
        for run in runs:
            try:
                request = run["request"]
                relative = Path(request["receipt_path"]).relative_to(request["workspace"])
                path = safe_path(request["workspace"], relative)
                expected = json_text(run["receipt"]).encode()
                if not path.exists() or read_bounded(path, MAX_HANDOFF_BYTES) != expected:
                    atomic_write(request["workspace"], relative, expected)
            except (OSError, WorkflowError):
                continue
        return repaired

    def _finalize_drains(self, conn, now):
        rows = [decode(r) for r in conn.execute("select * from workflow_projects where stop_intent!='' and not exists(select 1 from execution_runs r where r.project_id=workflow_projects.id and r.process_stopped=0)")]
        for project in rows:
            policy = project["policy"]
            if policy.get("pending_mode"):
                self._switch_mode(conn, project, policy["pending_mode"], policy.get("pending_keep_task_id"), now)
                mode = policy["pending_mode"]
                policy = {k:v for k,v in policy.items() if not k.startswith("pending_")}
                conn.execute("update workflow_projects set mode=?,policy_json=?,stop_intent='',status=case when enabled=1 then 'ready' else 'paused' end where id=?", (mode, json_text(policy), project["id"]))
            elif project["enabled"] and project["stop_intent"] in {"task_skip", "task_cancel", "revision_changed"}:
                conn.execute("update workflow_projects set stop_intent='',status='ready' where id=?", (project["id"],))

    def tick(self, now=None):
        if self._closed:
            return {"closed": True}
        now = finite_number(self.clock() if now is None else now)
        with self.tick_lock:
            self._poll(now)
            with self.store.transaction() as conn:
                self._finalize_drains(conn, now)
                claimed = self._claim_available(conn, now)
                # Pauses with no current process can finish immediately and persist.
                conn.execute("update workflow_projects set status=case when stop_intent='user_finish' then 'done' else 'paused' end where enabled=0 and stop_intent!='' and not exists(select 1 from execution_runs r where r.project_id=workflow_projects.id and r.status in ('claimed','starting','running','draining','unknown'))")
            self._dispatch(now)
            self.reconcile_handoffs()
            return {"claimed": claimed, "at": now}

    def migration_preview(self, owner, legacy_tasks=None, legacy_automations=None):
        legacy_tasks = legacy_tasks or []
        legacy_automations = legacy_automations or []
        if isinstance(legacy_tasks, dict):
            legacy_tasks = list(legacy_tasks.values())
        if isinstance(legacy_automations, dict):
            legacy_automations = list(legacy_automations.values())
        mapped = []
        for kind, items in (("execution_history", legacy_tasks), ("legacy_automation", legacy_automations)):
            for item in items:
                if not isinstance(item, dict) or item.get("owner", owner) != owner:
                    continue
                mapped.append({"legacy_id": item.get("id", ""), "source": kind, "workspace": item.get("project_dir", item.get("workspace", "")), "title": item.get("title", item.get("name", "")), "objective": item.get("prompt", ""), "historical_status": item.get("status", ""), "new_task_status": "ready", "acceptance_required": True, "requires_confirmation": True, "active": item.get("status") in {"running", "queued", "starting", "pending"}, "controller_switch": "drain_and_confirm_stopped_before_enable", "merge": False})
        return {"dry_run": True, "schema_version": 1, "items": mapped, "warnings": ["旧 succeeded 仅为历史执行状态，不视为新业务任务已验收", "同目录历史不会自动合并；需明确选择长期接力或独立任务", "迁移前使用 SQLite backup API 备份；旧控制器停止后才启用项目协调器"], "rollback": "暂停新协调器并确认全部进程停止，保留新表只读，再恢复 legacy；不重放错过时间点"}

    def backup(self, destination, extra_files=()):
        return self.store.backup(destination, extra_files)
