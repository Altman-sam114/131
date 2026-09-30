"""Persistent task state repository backed by data/tasks.json."""

from __future__ import annotations

import json
import copy
import logging
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from .config import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE, TASKS_FILE
from .models import Task, TaskEvent, TaskNotFound, create_task_model


MAX_TASK_EVENTS = 80
LOG_FLUSH_INTERVAL_SECONDS = 2.0


class TaskStore:
    def __init__(self, path: str | Path = TASKS_FILE) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._tasks: dict[str, Task] | None = None
        self._dirty = False
        self._last_flush_at = 0.0
        self._flush_timer: threading.Timer | None = None

    def create_task(
        self,
        title: str,
        prompt: str,
        *,
        session_id: str | None = None,
        namespace: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> Task:
        with self._lock:
            tasks = self._load_tasks()
            task = create_task_model(
                title=title,
                prompt=prompt,
                session_id=session_id,
                namespace=namespace,
                metadata=metadata,
            )
            tasks[task.id] = task
            self._save_tasks(tasks, force=True)
            return task

    def list_tasks(
        self,
        *,
        status: str | None = None,
        session_id: str | None = None,
        limit: int = DEFAULT_PAGE_SIZE,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(limit, MAX_PAGE_SIZE))
        offset = max(0, offset)
        with self._lock:
            tasks = sorted(self._load_tasks().values(), key=lambda item: item.created_at, reverse=True)
            if status is not None:
                tasks = [task for task in tasks if task.status == status]
            if session_id is not None:
                tasks = [task for task in tasks if task.session_id == session_id]
            return [copy.deepcopy(task.to_dict(include_events=False)) for task in tasks[offset : offset + limit]]

    def get_task(self, task_id: str) -> Task:
        with self._lock:
            tasks = self._load_tasks()
            try:
                return tasks[task_id]
            except KeyError as exc:
                raise TaskNotFound(f"task not found: {task_id}") from exc

    def get_task_detail(self, task_id: str) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self.get_task(task_id).to_dict(include_events=True))

    def project_tasks(self) -> list[dict]:
        with self._lock:
            return [copy.deepcopy(task.to_dict(include_events=False)) for task in self._load_tasks().values()]

    def execution_count(self) -> int:
        """Count all tasks, without the UI pagination limit."""
        with self._lock:
            return sum(task.status in {"running", "queued"} for task in self._load_tasks().values())

    def read_stream(self, task_id: str, cursor: str = "") -> dict:
        from .event_stream import present_event
        with self._lock:
            task = self.get_task(task_id)
            events = [copy.deepcopy(event.to_dict()) for event in task.events]
            ids = [event["id"] for event in events]
            gap = bool(cursor and cursor not in ids)
            selected = events[ids.index(cursor) + 1:] if cursor in ids else events
            return {"task": copy.deepcopy(task.to_dict(include_events=False)),
                    "events": [present_event(event) for event in selected],
                    "cursor": ids[-1] if ids else "", "gap": gap,
                    "retention": {"mode": "bounded_tail", "max_events": MAX_TASK_EVENTS,
                                  "max_bytes": 262144, "complete_history": False}}

    def delete_task(self, task_id: str) -> Task:
        with self._lock:
            tasks = self._load_tasks()
            task = self._require_task(tasks, task_id)
            del tasks[task_id]
            self._save_tasks(tasks, force=True)
            return task


    def update_task_fields(
        self,
        task_id: str,
        *,
        title: str | None = None,
        prompt: str | None = None,
        metadata: dict[str, Any] | None = None,
        message: str = "task edited",
    ) -> Task:
        with self._lock:
            tasks = self._load_tasks()
            task = self._require_task(tasks, task_id)
            if title is not None:
                task.title = title
            if prompt is not None:
                task.prompt = prompt
            if metadata:
                for key, value in metadata.items():
                    if isinstance(value, dict) and isinstance(task.metadata.get(key), dict):
                        task.metadata[key].update(value)
                    else:
                        task.metadata[key] = value
            task.add_event(TaskEvent(task_id=task.id, type="audit", message=message, metadata={"edited": True}))
            self._save_tasks(tasks, force=True)
            return task

    def add_log_event(
        self,
        task_id: str,
        message: str,
        *,
        level: str = "info",
        event_type: str = "log",
        session_id: str | None = None,
        http_status: int | None = None,
        error_code: str | None = None,
        retry_after_seconds: int | None = None,
        transient: bool | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> TaskEvent:
        with self._lock:
            tasks = self._load_tasks()
            task = self._require_task(tasks, task_id)
            event = TaskEvent(
                task_id=task.id,
                type=event_type,
                message=message,
                level=level,
                session_id=session_id or task.session_id,
                http_status=http_status,
                error_code=error_code,
                retry_after_seconds=retry_after_seconds,
                transient=(http_status in {401, 408, 429, 500, 502, 503, 504}) if transient is None else transient,
                metadata=dict(metadata or {}),
            )
            task.add_event(event)
            self._trim_task_events(task)
            # High-volume CLI logs are throttled to avoid rewriting tasks.json on every line.
            force = event_type != "log" or level in {"error", "warning"}
            self._save_tasks(tasks, force=force)
            return event

    def transition_task(self, task_id: str, status: str, *, message: str | None = None) -> Task:
        with self._lock:
            tasks = self._load_tasks()
            task = self._require_task(tasks, task_id)
            task.transition_to(status, message=message)
            self._save_tasks(tasks, force=True)
            return task

    def attach_session(self, task_id: str, session_id: str) -> Task:
        with self._lock:
            tasks = self._load_tasks()
            task = self._require_task(tasks, task_id)
            task.session_id = session_id
            task.add_event(
                TaskEvent(
                    task_id=task.id,
                    type="session",
                    message="session attached",
                    session_id=session_id,
                )
            )
            self._save_tasks(tasks, force=True)
            return task

    def update_k8s_binding(
        self,
        task_id: str,
        *,
        namespace: str | None = None,
        pod_name: str | None = None,
        node_name: str | None = None,
    ) -> Task:
        with self._lock:
            tasks = self._load_tasks()
            task = self._require_task(tasks, task_id)
            if namespace is not None:
                task.namespace = namespace
            if pod_name is not None:
                task.pod_name = pod_name
            if node_name is not None:
                task.node_name = node_name
            task.add_event(TaskEvent(task_id=task.id, type="k8s", message="k8s binding updated"))
            self._save_tasks(tasks, force=True)
            return task

    def patch_task(
        self,
        task_id: str,
        *,
        metadata: dict[str, Any] | None = None,
        session_id: str | None = None,
        namespace: str | None = None,
        pod_name: str | None = None,
        node_name: str | None = None,
        last_http_status: int | None = None,
        last_error_code: str | None = None,
        last_error_message: str | None = None,
        retry_after_seconds: int | None = None,
    ) -> Task:
        with self._lock:
            tasks = self._load_tasks()
            task = self._require_task(tasks, task_id)
            if metadata:
                for key, value in metadata.items():
                    if isinstance(value, dict) and isinstance(task.metadata.get(key), dict):
                        task.metadata[key].update(value)
                    else:
                        task.metadata[key] = value
            if session_id is not None:
                task.session_id = session_id
            if namespace is not None:
                task.namespace = namespace
            if pod_name is not None:
                task.pod_name = pod_name
            if node_name is not None:
                task.node_name = node_name
            if any(value is not None for value in (last_http_status, last_error_code, last_error_message, retry_after_seconds)):
                task.record_error(last_http_status, last_error_code, last_error_message, retry_after_seconds=retry_after_seconds)
                force = True
            else:
                from .models import utc_now

                task.updated_at = utc_now()
                # runtime heartbeats/progress patches can be coalesced
                force = False
            self._save_tasks(tasks, force=force)
            return task

    def _load_tasks(self) -> dict[str, Task]:
        if self._tasks is not None:
            return self._tasks
        if not self.path.exists():
            self._tasks = {}
            return self._tasks
        with self.path.open("r", encoding="utf-8-sig") as handle:
            payload = json.load(handle)
        items = payload.get("tasks", []) if isinstance(payload, dict) else payload
        self._tasks = {task.id: task for task in (Task.from_dict(item) for item in items)}
        return self._tasks

    def _save_tasks(self, tasks: dict[str, Task], *, force: bool = True) -> None:
        self._tasks = tasks
        self._dirty = True
        now = time.monotonic()
        if not force and (now - self._last_flush_at) < LOG_FLUSH_INTERVAL_SECONDS:
            if self._flush_timer is None:
                self._flush_timer = threading.Timer(LOG_FLUSH_INTERVAL_SECONDS - (now - self._last_flush_at), self._scheduled_flush)
                self._flush_timer.daemon = True
                self._flush_timer.start()
            return
        if self._flush_timer is not None:
            self._flush_timer.cancel()
            self._flush_timer = None
        self._flush_tasks(tasks)
        self._dirty = False
        self._last_flush_at = now

    def _scheduled_flush(self) -> None:
        try:
            self.flush()
        except OSError:
            logging.exception("Could not persist buffered task updates")

    def flush(self) -> None:
        with self._lock:
            if self._flush_timer is not None:
                self._flush_timer.cancel()
                self._flush_timer = None
            if self._tasks is None or not self._dirty:
                return
            self._flush_tasks(self._tasks)
            self._dirty = False
            self._last_flush_at = time.monotonic()

    def _flush_tasks(self, tasks: dict[str, Task]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for task in tasks.values():
            self._trim_task_events(task)
            runtime = task.metadata.get("runtime") if isinstance(task.metadata.get("runtime"), dict) else None
            if runtime and isinstance(runtime.get("last_cli_output"), str) and len(runtime["last_cli_output"]) > 500:
                runtime["last_cli_output"] = runtime["last_cli_output"][-500:]
        payload = {
            "version": 1,
            "tasks": [task.to_dict(include_events=True) for task in tasks.values()],
        }
        fd, tmp_name = tempfile.mkstemp(prefix=".tasks.", suffix=".json", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
                handle.write("\n")
            os.replace(tmp_name, self.path)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)

    @staticmethod
    def _require_task(tasks: dict[str, Task], task_id: str) -> Task:
        try:
            return tasks[task_id]
        except KeyError as exc:
            raise TaskNotFound(f"task not found: {task_id}") from exc

    @staticmethod
    def _trim_task_events(task: Task) -> None:
        events = getattr(task, "events", None)
        if not isinstance(events, list):
            return
        # Bound raw log bytes as well as event count; never touch CLI session files.
        used = 0
        kept = []
        for event in reversed(events[-MAX_TASK_EVENTS:]):
            encoded = event.message.encode("utf-8")
            if len(encoded) > 32768:
                event.message = encoded[:32768].decode("utf-8", errors="ignore") + "\n[输出超出单条上限，已截断]"
                event.metadata["truncated"] = True
            size = len(json.dumps(event.to_dict(), ensure_ascii=False).encode("utf-8"))
            if used + size > 262144:
                break
            kept.append(event)
            used += size
        task.events = list(reversed(kept))


default_store = TaskStore()


def create_task(
    title: str,
    prompt: str,
    *,
    session_id: str | None = None,
    namespace: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return default_store.create_task(
        title,
        prompt,
        session_id=session_id,
        namespace=namespace,
        metadata=metadata,
    ).to_dict()


def list_tasks(
    *,
    status: str | None = None,
    session_id: str | None = None,
    limit: int = DEFAULT_PAGE_SIZE,
    offset: int = 0,
) -> list[dict[str, Any]]:
    return default_store.list_tasks(status=status, session_id=session_id, limit=limit, offset=offset)


def get_task(task_id: str) -> dict[str, Any]:
    return default_store.get_task_detail(task_id)


def delete_task(task_id: str) -> dict[str, Any]:
    return default_store.delete_task(task_id).to_dict()


def add_log_event(task_id: str, message: str, **kwargs: Any) -> dict[str, Any]:
    return default_store.add_log_event(task_id, message, **kwargs).to_dict()


def transition_task(task_id: str, status: str, *, message: str | None = None) -> dict[str, Any]:
    return default_store.transition_task(task_id, status, message=message).to_dict()


def attach_session(task_id: str, session_id: str) -> dict[str, Any]:
    return default_store.attach_session(task_id, session_id).to_dict()


def update_k8s_binding(task_id: str, **kwargs: Any) -> dict[str, Any]:
    return default_store.update_k8s_binding(task_id, **kwargs).to_dict()



def patch_task(task_id: str, **kwargs: Any) -> dict[str, Any]:
    return default_store.patch_task(task_id, **kwargs).to_dict()
