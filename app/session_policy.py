"""Shared Codex session anomaly and progress policy for every runner backend."""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any


RECOVERABLE_HTTP_STATUSES = {401, 408, 429, 500, 502, 503, 504}
RECOVERABLE_EXIT_CODES = {125, 126, 127, 130, 137, 143}

ERROR_STATUS_RE = re.compile(
    r"(?:http(?:/[\d.]+)?(?:_status)?|status|code|error|response(?:\s+status)?|request failed(?:\s+with)?)"
    r"\s*[:= ]*\s*(401|408|429|500|502|503|504)\b",
    re.I,
)
RETRY_AFTER_RE = re.compile(r"retry-after\s*[:= ]\s*(\d+)", re.I)
SESSION_RE = re.compile(r"(?:session[_ -]?id|conversation[_ -]?id|thread[_ -]?id)\s*[:=]\s*([A-Za-z0-9_.:-]+)", re.I)

AUTH_RE = re.compile(
    r"unauthorized|missing bearer|authentication in header|invalid[_ -]?api[_ -]?key|"
    r"incorrect api key|api key (?:is )?invalid|no auth credentials|authentication required|token expired",
    re.I,
)
RATE_LIMIT_RE = re.compile(
    r"too many requests|rate[_ -]?limit(?:ed| exceeded)?|insufficient[_ -]?quota|quota exceeded",
    re.I,
)
CAPACITY_RE = re.compile(
    r"(?:model|server|service|provider|deployment)?\s*(?:is\s*)?(?:temporarily\s*)?(?:at|over|reached|has reached|out of)\s+capacity|"
    r"(?:no|insufficient|limited|unavailable)\s+(?:model\s+)?capacity|capacity\s+(?:constraint|constraints|limit|limits|exhausted|unavailable)|"
    r"model[_ -]?capacity|model\s+(?:is\s+)?(?:temporarily\s+)?unavailable|no available model workers?|"
    r"模型.*(?:容量不足|容量已满|无可用容量|暂时不可用|当前不可用)|(?:容量不足|容量已满).*模型",
    re.I,
)
NETWORK_RE = re.compile(
    r"disconnect(?:ed)?|reconnect(?:ing|ed)?|connection reset|connection aborted|connection refused|"
    r"socket hang up|broken pipe|remote end closed|network error|timed? ?out|timeout|econnreset|"
    r"etimedout|eai_again|enetunreach|dns lookup failed|tls handshake failed|connection closed",
    re.I,
)
# Local Xcode/Simulator tooling can emit "connection refused" while a healthy Codex session is still working.
LOCAL_TOOL_NOISE_RE = re.compile(
    r"coresimulator|simctl|simdiskimaged|simservicecontext|simdiskimagemanager|"
    r"xcrun:\s*error|xcode-select:\s*error|iphonesimulator|developer directory|"
    r"unable to locate device set|simulator services will no longer be available|"
    r"unable to discover any simulator runtimes",
    re.I,
)
UPSTREAM_RE = re.compile(
    r"service unavailable|bad gateway|gateway timeout|internal server error|server error|"
    r"upstream (?:unavailable|timeout|timed out)|overloaded|temporarily unavailable|"
    r"apiconnectionerror|apitimeouterror|ratelimiterror|serviceunavailableerror",
    re.I,
)
SESSION_FAILURE_RE = re.compile(
    r"session (?:expired|invalid|not found|closed|terminated|unavailable)|"
    r"conversation (?:expired|invalid|not found|closed)|thread (?:expired|invalid|not found|closed)|"
    r"failed to (?:load|open|resume|continue) (?:session|conversation|thread)|"
    r"(?:session|conversation|thread) resume failed|thread/resume failed|no rollout found|"
    r"agent with id [a-z0-9-]+ not found|turn\.failed|outputtextdelta without active item|"
    r"stream (?:closed|terminated|interrupted|protocol error)|response stream (?:ended|failed)|"
    r"context_length_exceeded|maximum context length|context window (?:is )?(?:full|exceeded)|"
    r"thread panicked|fatal runtime error|segmentation fault",
    re.I,
)
STALE_GOAL_RE = re.compile(
    r"没有\s*(?:active\s*)?goal\s*可恢复|没有可恢复的\s*(?:active\s*)?goal|没有可恢复的活动\s*goal|没有活动的?\s*`?/?goal`?\s*可恢复|没有正在进行的\s*goal|"
    r"no active goal|no rollout found|thread/resume failed|agent with id [a-z0-9-]+ not found|"
    r"goal\s+已(?:经)?是\s*`?complete`?|goal\s+已(?:经)?(?:标记)?完成|goal\s+is\s+(?:already\s+)?(?:\*\*)?complete(?:\*\*)?|目标已(?:经)?(?:标记)?完成|不能继续\s*resume|继续同一方向，可以发|"
    r"请新建(?:一个)?目标|给我下一项任务|下一项任务|继续处理哪一项|"
    r"(?:^|\n)\s*`/goal\s+",
    re.I,
)
GOAL_RESUME_REQUIRED_RE = re.compile(
    r"\bgoal\b.{0,40}\b(?:is\s+)?(?:paused|blocked)\b|"
    r"\b(?:paused|blocked)\s+goal\b|"
    r"(?:status|state)\s*[:=]\s*(?:paused|blocked).{0,40}\bgoal\b|"
    r"/goal[^\n]{0,80}\b(?:paused|blocked)\b|"
    r"目标(?:已|被|现在|当前)?(?:暂停|阻塞|卡住)|(?:暂停|阻塞)的?目标",
    re.I,
)
COMPLETION_PATTERNS = (
    re.compile(r"\b(?:task|goal|work)\s+(?:is\s+)?(?:now\s+)?(?:already\s+)?(?:\*\*)?(?:complete|completed|finished|done)(?:\*\*)?\b", re.I),
    re.compile(r"\b(?:task|goal|work)\s+is\s+already\s+(?:\*\*)?(?:complete|completed|finished|done)(?:\*\*)?", re.I),
    re.compile(r"\balready\s+(?:\*\*)?(?:complete|completed|finished|done)(?:\*\*)?\b", re.I),
    re.compile(r"\b(?:completed|finished)\s+(?:the\s+)?(?:task|goal|work)\b", re.I),
    re.compile(r"(?:任务|目标|工作)(?:已经|已|现已)?(?:完成|结束)"),
    re.compile(r"(?:已经|已)(?:成功)?完成(?:任务|目标|全部工作)?"),
    re.compile(r"目标已完成|复检通过|goal\s+already\s+(?:\*\*)?complete", re.I),
)


@dataclass(frozen=True, slots=True)
class SessionAnomaly:
    code: str
    reason: str
    http_status: int | None = None
    retry_after_seconds: int | None = None


def cli_policy_text(text: str, *, errors=False) -> str:
    """Separate structured CLI errors from agent/tool content and optional plugins."""
    if re.search(r'\bWARN\s+codex_core_plugins::(?:manager|manifest):', text):
        return ''
    try:
        payload = json.loads(text)
    except (ValueError, TypeError):
        return text
    if not isinstance(payload, dict) or 'type' not in payload:
        return text
    if payload['type'] in {'error', 'turn.failed'}:
        return json.dumps(payload, ensure_ascii=False)
    if not errors:
        item = payload.get('item')
        if isinstance(item, dict) and item.get('type') == 'agent_message':
            return str(item.get('text') or '')
    return ''


def detect_http_status(text: str) -> int | None:
    text = cli_policy_text(text, errors=True)
    match = ERROR_STATUS_RE.search(text)
    if match:
        return int(match.group(1))
    if AUTH_RE.search(text):
        return 401
    if "request timeout" in text.lower():
        return 408
    if RATE_LIMIT_RE.search(text):
        return 429
    lowered = text.lower()
    if "internal server error" in lowered:
        return 500
    if "bad gateway" in lowered:
        return 502
    if "service unavailable" in lowered or "upstream unavailable" in lowered:
        return 503
    if "gateway timeout" in lowered or "upstream timeout" in lowered:
        return 504
    return None


def detect_retry_after(text: str) -> int | None:
    match = RETRY_AFTER_RE.search(text)
    return int(match.group(1)) if match else None


def detect_session_id(text: str) -> str | None:
    try:
        payload = json.loads(text)
        if isinstance(payload, dict) and payload.get('type') == 'thread.started':
            return payload.get('thread_id')
    except (ValueError, TypeError):
        pass
    match = SESSION_RE.search(text)
    return match.group(1) if match else None


def detect_completion_signal(text: str) -> bool:
    """Recognize explicit completion text without treating a quiet turn as success."""
    value = cli_policy_text(str(text or "")).strip()
    return bool(value) and any(pattern.search(value) for pattern in COMPLETION_PATTERNS)


def detect_stale_goal(text: str) -> bool:
    return bool(STALE_GOAL_RE.search(cli_policy_text(text)))


def detect_goal_resume_required(text: str) -> bool:
    """Recognize an existing goal that Codex reports as paused or blocked."""
    return bool(GOAL_RESUME_REQUIRED_RE.search(cli_policy_text(str(text or ""))))


def detect_text_anomaly(text: str) -> SessionAnomaly | None:
    value = cli_policy_text(str(text or ""), errors=True)
    if not value or LOCAL_TOOL_NOISE_RE.search(value):
        return None
    status = detect_http_status(value)
    if status in RECOVERABLE_HTTP_STATUSES:
        return SessionAnomaly(f"http_{status}", f"recoverable HTTP {status}", status, detect_retry_after(value))
    if CAPACITY_RE.search(value):
        return SessionAnomaly("model_capacity_unavailable", "model capacity temporarily unavailable", retry_after_seconds=detect_retry_after(value))
    if SESSION_FAILURE_RE.search(value):
        return SessionAnomaly("session_unavailable", "Codex session unavailable", retry_after_seconds=detect_retry_after(value))
    if NETWORK_RE.search(value):
        match = NETWORK_RE.search(value)
        marker = (match.group(0) if match else "network_error").lower().replace(" ", "_").replace("-", "_")
        return SessionAnomaly(marker, "Codex session connection interrupted", retry_after_seconds=detect_retry_after(value))
    if UPSTREAM_RE.search(value):
        return SessionAnomaly("upstream_unavailable", "Codex upstream temporarily unavailable", retry_after_seconds=detect_retry_after(value))
    return None


def detect_recoverable_error(text: str) -> tuple[int | None, str] | None:
    anomaly = detect_text_anomaly(text)
    return (anomaly.http_status, anomaly.code) if anomaly else None


class SessionHealthPolicy:
    def __init__(self, stall_timeout_seconds: float = 300) -> None:
        self.stall_timeout_seconds = max(1.0, float(stall_timeout_seconds))

    @staticmethod
    def progress_at(runtime: dict[str, Any]) -> float:
        return float(
            runtime.get("last_progress_at")
            or runtime.get("last_cli_output_at")
            or runtime.get("restarted_at")
            or runtime.get("started_at")
            or 0
        )

    def stalled(self, runtime: dict[str, Any], *, now: float | None = None) -> SessionAnomaly | None:
        progress_at = self.progress_at(runtime)
        if progress_at <= 0:
            return None
        current = time.time() if now is None else now
        silent_for = current - progress_at
        if silent_for < self.stall_timeout_seconds:
            return None
        seconds = int(silent_for)
        return SessionAnomaly("session_stalled", f"no task progress for {seconds}s")


def incremental_log_lines(previous: list[str], current: list[str]) -> list[str]:
    """Return new lines when a fixed-size log tail rolls forward."""
    if not previous:
        return current
    max_overlap = min(len(previous), len(current))
    for overlap in range(max_overlap, 0, -1):
        if previous[-overlap:] == current[:overlap]:
            return current[overlap:]
    return current
