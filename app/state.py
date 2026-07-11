"""Persistent task state repository backed by data/tasks.json."""

from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any

from .config import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE, TASKS_FILE
from .models import Task, TaskEvent, TaskNotFound, create_task_model


class TaskStore:
    def __init__(self, path: str | Path = TASKS_FILE) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()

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
            self._save_tasks(tasks)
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
            return [task.to_dict(include_events=False) for task in tasks[offset : offset + limit]]

    def get_task(self, task_id: str) -> Task:
        with self._lock:
            tasks = self._load_tasks()
            try:
                return tasks[task_id]
            except KeyError as exc:
                raise TaskNotFound(f"task not found: {task_id}") from exc

    def get_task_detail(self, task_id: str) -> dict[str, Any]:
        return self.get_task(task_id).to_dict(include_events=True)

    def delete_task(self, task_id: str) -> Task:
        with self._lock:
            tasks = self._load_tasks()
            task = self._require_task(tasks, task_id)
            del tasks[task_id]
            self._save_tasks(tasks)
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
            self._save_tasks(tasks)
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
            self._save_tasks(tasks)
            return event

    def transition_task(self, task_id: str, status: str, *, message: str | None = None) -> Task:
        with self._lock:
            tasks = self._load_tasks()
            task = self._require_task(tasks, task_id)
            task.transition_to(status, message=message)
            self._save_tasks(tasks)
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
            self._save_tasks(tasks)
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
            self._save_tasks(tasks)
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
            else:
                from .models import utc_now

                task.updated_at = utc_now()
            self._save_tasks(tasks)
            return task

    def _load_tasks(self) -> dict[str, Task]:
        if not self.path.exists():
            return {}
        with self.path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        items = payload.get("tasks", []) if isinstance(payload, dict) else payload
        return {task.id: task for task in (Task.from_dict(item) for item in items)}

    def _save_tasks(self, tasks: dict[str, Task]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "tasks": [task.to_dict(include_events=True) for task in tasks.values()],
        }
        fd, tmp_name = tempfile.mkstemp(prefix=".tasks.", suffix=".json", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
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
