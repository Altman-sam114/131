"""Small, transport independent workflow contracts."""
from __future__ import annotations

import json
import math
import time
from typing import Any
from uuid import uuid4

CONTROLLER = "project_orchestrator"
ACTIVE_RUN_STATES = ("claimed", "starting", "running", "draining", "unknown")
TERMINAL_TASK_STATES = ("done", "canceled", "skipped", "shelved", "archived")
PROJECT_MODES = ("long_term", "queue")
POLICY_MODES = ("continuous", "windowed", "resilient")
REVIEW_POLICIES = ("rules", "manual", "self_report")


class WorkflowError(ValueError):
    def __init__(self, message: str, status: int = 400, code: str = "invalid_request"):
        super().__init__(message)
        self.status = status
        self.status_code = status
        self.code = code


def uid(prefix: str) -> str:
    return prefix + "_" + uuid4().hex


def json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def finite_number(value: Any, default: float = 0, minimum: float = 0) -> float:
    if value is None:
        return default
    if isinstance(value, bool):
        raise WorkflowError("时间和限制必须是有限数字")
    try:
        result = float(value)
    except (TypeError, ValueError):
        raise WorkflowError("时间和限制必须是有限数字") from None
    if not math.isfinite(result) or result < minimum:
        raise WorkflowError("时间和限制必须是有限数字且不小于 " + str(minimum))
    return result


def checked_text(value: Any, label: str, limit: int, *, required: bool = False) -> str:
    if not isinstance(value, str):
        raise WorkflowError(label + "必须是文本")
    value = value.strip()
    if len(value) > limit or (required and not value) or "\x00" in value:
        raise WorkflowError(label + "为空或超出长度限制")
    return value


def normalize_mode(value: str) -> str:
    value = {"continuous": "long_term", "longterm": "long_term", "unsupervised": "long_term", "semi_supervised": "queue"}.get(value, value)
    if value not in PROJECT_MODES:
        raise WorkflowError("项目类型必须为 long_term 或 queue")
    return value


def normalize_review(value: str) -> str:
    value = {"rule": "rules", "human": "manual", "self_reported": "self_report"}.get(value, value)
    if value not in REVIEW_POLICIES:
        raise WorkflowError("验收方式必须为 rules、manual 或 self_report")
    return value


def check_revision(row: dict, expected: Any) -> None:
    if expected is not None:
        if isinstance(expected, bool) or str(expected) != str(row["revision"]):
            raise WorkflowError("内容已更新，请刷新后重试", 409, "revision_conflict")
