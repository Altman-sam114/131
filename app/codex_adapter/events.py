"""Normalize trusted execution envelopes, never infer errors from quoted output.

A CLI turn finishing is execution evidence, not business task completion. Only
the workflow result protocol and verifier can make the latter decision.
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from .launch import valid_session_id


def _number(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def _error(detail: Any) -> dict[str, Any]:
    error = dict(detail) if isinstance(detail, Mapping) else {"message": str(detail or "execution failed")}
    status = _number(error.get("http_status", error.get("status_code", error.get("status"))))
    info = error.get("codexErrorInfo", error.get("codex_error_info", {}))
    if isinstance(info, Mapping):
        status = _number(info.get("httpStatusCode", info.get("http_status_code"))) or status
        for item in info.values():
            if isinstance(item, Mapping):
                status = _number(item.get("httpStatusCode", item.get("http_status_code"))) or status
    code = str(error.get("code", error.get("error_code", "execution_error")))
    message = str(error.get("message", "execution failed"))[:32768]
    # Some exec versions expose HTTP status only in their dedicated error
    # message field. This is deliberately never applied to tool/agent output.
    if status is None:
        match = re.search(r"\b(?:HTTP(?:/\d(?:\.\d)?)?|status(?:_code)?)\s*[:= ]\s*(400|401|403|408|429|500|502|503|504)\b", message, re.I)
        status = int(match.group(1)) if match else None
    retry = _number(error.get("retry_after_seconds", error.get("retryAfterSeconds")))
    if retry is None:
        headers = error.get("headers", {})
        if isinstance(headers, Mapping):
            retry = _number(headers.get("retry-after", headers.get("Retry-After")))
    if retry is None:
        match = re.search(r"\bRetry-After\s*[:=]\s*(\d+)\b", message, re.I)
        retry = int(match.group(1)) if match else None
    return {"message": message, "error_code": code,
            "http_status": status, "retry_after_seconds": max(0, retry) if retry is not None else None}


def normalize_event(payload: str | Mapping[str, Any], *, run_id: str = "", session_id: str = "") -> dict[str, Any] | None:
    """Adapt exec JSONL and app-server notifications without parsing prose.

    Unknown versions remain diagnostic events. Tool/stdout text is never treated
    as a provider status, even when it contains 401/429/DONE or JSON examples.
    """
    if isinstance(payload, str):
        try:
            source = json.loads(payload)
        except (ValueError, TypeError):
            return {"type": "diagnostic", "run_id": run_id, "session_id": session_id,
                    "message": payload[:32768], "trusted_execution": False, "terminal": False}
    else:
        source = dict(payload)
    if not isinstance(source, Mapping):
        return None
    source_type = str(source.get("type", source.get("method", "")))
    params = source.get("params") if isinstance(source.get("params"), Mapping) else source
    thread = params.get("thread") if isinstance(params.get("thread"), Mapping) else {}
    identity = valid_session_id(params.get("thread_id", params.get("threadId", thread.get("id")))) or session_id
    base = {"run_id": run_id, "session_id": identity, "source_type": source_type,
            "trusted_execution": True, "terminal": False}
    if source_type in {"thread.started", "thread/started"}:
        return {**base, "type": "session_started"}
    if source_type in {"turn.started", "turn/started"}:
        return {**base, "type": "turn_started"}
    if source_type in {"turn.completed", "turn/completed"}:
        turn = params.get("turn") if isinstance(params.get("turn"), Mapping) else {}
        if turn.get("status") in {"failed", "interrupted"}:
            return {**base, "type": "execution_error", "terminal": True,
                    **_error(turn.get("error", {"code": str(turn["status"]), "message": str(turn["status"])}))}
        return {**base, "type": "turn_completed", "terminal": True, "task_complete": False,
                "usage": params.get("usage", {})}
    if source_type in {"error", "turn.failed", "turn/failed"}:
        detail = params.get("error", params)
        # app-server explicitly marks retryable transport errors; keep them
        # visible while allowing the CLI's own reconnect cycle to run.
        retrying = bool(params.get("willRetry", params.get("will_retry", False)))
        return {**base, "type": "execution_error", "terminal": not retrying,
                "retrying": retrying, **_error(detail)}
    if source_type in {"account/rateLimits/updated", "account.rate_limits.updated", "rate_limits.updated"}:
        limits = params.get("rateLimits", params.get("rate_limits", {}))
        return {**base, "type": "quota", "rate_limits": limits, "authoritative": True}
    if source_type in {"item.started", "item.completed", "item/started", "item/completed"}:
        item = params.get("item") if isinstance(params.get("item"), Mapping) else {}
        item_type = str(item.get("type", ""))
        if item_type in {"agent_message", "agentMessage"}:
            return {**base, "type": "assistant_message", "message": str(item.get("text", ""))[:32768], "item_id": item.get("id")}
        if item_type in {"command_execution", "commandExecution", "file_change", "fileChange", "mcp_tool_call", "mcpToolCall", "web_search", "webSearch"}:
            return {**base, "type": "tool_completed" if source_type.endswith("completed") else "tool_started",
                    "item_type": item_type, "item_id": item.get("id"), "exit_code": _number(item.get("exit_code", item.get("exitCode"))),
                    "message": str(item.get("aggregated_output", item.get("aggregatedOutput", "")))[:32768],
                    "execution_failure": False}
    return {**base, "type": "diagnostic", "trusted_execution": False,
            "message": json.dumps(source, ensure_ascii=False)[:32768]}


def process_exit_event(exit_code: int, *, run_id: str = "", session_id: str = "", children_stopped: bool = False, stop_requested: bool = False) -> dict[str, Any]:
    return {"type": "process_exited", "run_id": run_id, "session_id": session_id,
            "exit_code": int(exit_code), "children_stopped": bool(children_stopped),
            "stop_requested": bool(stop_requested), "terminal": bool(children_stopped), "task_complete": False}


class EventNormalizer:
    """Keep run identity attached to every event in one execution stream."""
    def __init__(self, run_id: str, session_id: str = "") -> None:
        self.run_id, self.session_id = run_id, session_id

    def normalize(self, payload: str | Mapping[str, Any]) -> dict[str, Any] | None:
        event = normalize_event(payload, run_id=self.run_id, session_id=self.session_id)
        if event and event["type"] == "session_started" and event.get("session_id"):
            self.session_id = event["session_id"]
        return event
