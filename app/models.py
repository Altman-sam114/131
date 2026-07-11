"""State models for the k8s Codex task management backend."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any
from uuid import uuid4


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class TaskStatus(str, Enum):
    PENDING = "pending"
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_RECOVERY = "waiting_recovery"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELED = "canceled"


TERMINAL_STATUSES = {
    TaskStatus.SUCCEEDED.value,
    TaskStatus.FAILED.value,
    TaskStatus.CANCELED.value,
}

ALLOWED_STATUS_TRANSITIONS = {
    TaskStatus.PENDING.value: {
        TaskStatus.QUEUED.value,
        TaskStatus.RUNNING.value,
        TaskStatus.CANCELED.value,
        TaskStatus.FAILED.value,
    },
    TaskStatus.QUEUED.value: {
        TaskStatus.RUNNING.value,
        TaskStatus.CANCELED.value,
        TaskStatus.FAILED.value,
    },
    TaskStatus.RUNNING.value: {
        TaskStatus.WAITING_RECOVERY.value,
        TaskStatus.SUCCEEDED.value,
        TaskStatus.FAILED.value,
        TaskStatus.CANCELED.value,
    },
    TaskStatus.WAITING_RECOVERY.value: {
        TaskStatus.RUNNING.value,
        TaskStatus.FAILED.value,
        TaskStatus.CANCELED.value,
    },
    TaskStatus.SUCCEEDED.value: set(),
    TaskStatus.FAILED.value: set(),
    TaskStatus.CANCELED.value: set(),
}


class TaskError(ValueError):
    """Base error raised by task model/state helpers."""


class TaskNotFound(TaskError):
    """Raised when a task id does not exist."""


class InvalidStatusTransition(TaskError):
    """Raised when a requested task status transition is invalid."""


def _coerce_status(status: str | TaskStatus) -> str:
    value = status.value if isinstance(status, TaskStatus) else str(status)
    if value not in ALLOWED_STATUS_TRANSITIONS:
        raise ValueError(f"unknown task status: {value}")
    return value


@dataclass(slots=True)
class TaskEvent:
    id: str = field(default_factory=lambda: str(uuid4()))
    task_id: str = ""
    timestamp: str = field(default_factory=utc_now)
    type: str = "log"
    message: str = ""
    level: str = "info"
    status: str | None = None
    session_id: str | None = None
    http_status: int | None = None
    error_code: str | None = None
    retry_after_seconds: int | None = None
    transient: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def is_rate_limited(self) -> bool:
        return self.http_status == 429

    @property
    def is_service_unavailable(self) -> bool:
        return self.http_status == 503

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "task_id": self.task_id,
            "timestamp": self.timestamp,
            "type": self.type,
            "message": self.message,
            "level": self.level,
            "status": self.status,
            "session_id": self.session_id,
            "http_status": self.http_status,
            "error_code": self.error_code,
            "retry_after_seconds": self.retry_after_seconds,
            "transient": self.transient,
            "metadata": self.metadata,
            "is_rate_limited": self.is_rate_limited,
            "is_service_unavailable": self.is_service_unavailable,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TaskEvent":
        return cls(
            id=str(data.get("id") or uuid4()),
            task_id=str(data.get("task_id") or ""),
            timestamp=str(data.get("timestamp") or utc_now()),
            type=str(data.get("type") or "log"),
            message=str(data.get("message") or ""),
            level=str(data.get("level") or "info"),
            status=data.get("status"),
            session_id=data.get("session_id"),
            http_status=data.get("http_status"),
            error_code=data.get("error_code"),
            retry_after_seconds=data.get("retry_after_seconds"),
            transient=bool(data.get("transient", False)),
            metadata=dict(data.get("metadata") or {}),
        )


@dataclass(slots=True)
class Task:
    id: str = field(default_factory=lambda: str(uuid4()))
    title: str = ""
    prompt: str = ""
    status: str = TaskStatus.PENDING.value
    session_id: str | None = None
    namespace: str | None = None
    pod_name: str | None = None
    node_name: str | None = None
    created_at: str = field(default_factory=utc_now)
    updated_at: str = field(default_factory=utc_now)
    started_at: str | None = None
    finished_at: str | None = None
    last_http_status: int | None = None
    last_error_code: str | None = None
    last_error_message: str | None = None
    retry_after_seconds: int | None = None
    rate_limited: bool = False
    service_unavailable: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)
    events: list[TaskEvent] = field(default_factory=list)

    def add_event(self, event: TaskEvent) -> TaskEvent:
        event.task_id = self.id
        if event.session_id is None:
            event.session_id = self.session_id
        self.events.append(event)
        self.updated_at = event.timestamp
        if event.http_status in {401, 408, 429, 500, 502, 503, 504}:
            self.record_error(
                http_status=event.http_status,
                error_code=event.error_code,
                message=event.message,
                retry_after_seconds=event.retry_after_seconds,
            )
        return event

    def transition_to(self, status: str | TaskStatus, message: str | None = None) -> TaskEvent:
        next_status = _coerce_status(status)
        current = _coerce_status(self.status)
        if next_status != current and next_status not in ALLOWED_STATUS_TRANSITIONS[current]:
            raise InvalidStatusTransition(f"cannot transition task {self.id} from {current} to {next_status}")

        now = utc_now()
        self.status = next_status
        self.updated_at = now
        if next_status == TaskStatus.RUNNING.value:
            if self.started_at is None:
                self.started_at = now
            self.clear_error()
        if next_status in TERMINAL_STATUSES and self.finished_at is None:
            self.finished_at = now

        return self.add_event(
            TaskEvent(
                task_id=self.id,
                timestamp=now,
                type="status",
                message=message or f"status changed to {next_status}",
                status=next_status,
                session_id=self.session_id,
            )
        )

    def record_error(
        self,
        http_status: int | None,
        error_code: str | None,
        message: str | None,
        retry_after_seconds: int | None = None,
    ) -> None:
        self.last_http_status = http_status
        self.last_error_code = error_code
        self.last_error_message = message
        self.retry_after_seconds = retry_after_seconds
        self.rate_limited = http_status == 429
        self.service_unavailable = http_status in {502, 503}
        self.updated_at = utc_now()

    def clear_error(self) -> None:
        self.last_http_status = None
        self.last_error_code = None
        self.last_error_message = None
        self.retry_after_seconds = None
        self.rate_limited = False
        self.service_unavailable = False
        self.updated_at = utc_now()

    def to_dict(self, include_events: bool = True) -> dict[str, Any]:
        data = {
            "id": self.id,
            "title": self.title,
            "prompt": self.prompt,
            "status": self.status,
            "session_id": self.session_id,
            "namespace": self.namespace,
            "pod_name": self.pod_name,
            "node_name": self.node_name,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "last_http_status": self.last_http_status,
            "last_error_code": self.last_error_code,
            "last_error_message": self.last_error_message,
            "retry_after_seconds": self.retry_after_seconds,
            "rate_limited": self.rate_limited,
            "service_unavailable": self.service_unavailable,
            "metadata": self.metadata,
        }
        if include_events:
            data["events"] = [event.to_dict() for event in self.events]
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Task":
        task = cls(
            id=str(data.get("id") or uuid4()),
            title=str(data.get("title") or ""),
            prompt=str(data.get("prompt") or ""),
            status=_coerce_status(data.get("status") or TaskStatus.PENDING.value),
            session_id=data.get("session_id"),
            namespace=data.get("namespace"),
            pod_name=data.get("pod_name"),
            node_name=data.get("node_name"),
            created_at=str(data.get("created_at") or utc_now()),
            updated_at=str(data.get("updated_at") or utc_now()),
            started_at=data.get("started_at"),
            finished_at=data.get("finished_at"),
            last_http_status=data.get("last_http_status"),
            last_error_code=data.get("last_error_code"),
            last_error_message=data.get("last_error_message"),
            retry_after_seconds=data.get("retry_after_seconds"),
            rate_limited=bool(data.get("rate_limited", False)),
            service_unavailable=bool(data.get("service_unavailable", False)),
            metadata=dict(data.get("metadata") or {}),
        )
        task.events = [TaskEvent.from_dict(item) for item in data.get("events", [])]
        return task


def create_task_model(
    title: str,
    prompt: str,
    *,
    session_id: str | None = None,
    namespace: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> Task:
    if not title.strip():
        raise ValueError("task title is required")
    if not prompt.strip():
        raise ValueError("task prompt is required")

    task = Task(
        title=title.strip(),
        prompt=prompt,
        session_id=session_id,
        namespace=namespace,
        metadata=dict(metadata or {}),
    )
    task.add_event(
        TaskEvent(
            task_id=task.id,
            type="created",
            message="task created",
            status=task.status,
            session_id=session_id,
        )
    )
    return task
