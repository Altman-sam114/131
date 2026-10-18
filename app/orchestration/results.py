"""Strict result validation and independently configured acceptance checks."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time

from .models import WorkflowError, checked_text, json_text

MAX_RESULT_BYTES = 256 * 1024
MAX_HANDOFF_BYTES = 512 * 1024
MAX_CHECK_OUTPUT = 64 * 1024
RESULT_FIELDS = {"schema_version", "project_id", "task_id", "task_revision", "run_id", "run_nonce", "outcome", "summary", "handoff_path", "next_action", "checks", "blocker"}
RESULT_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": sorted(RESULT_FIELDS),
    "properties": {
        "schema_version": {"type": "integer", "enum": [1]},
        "project_id": {"type": "string"}, "task_id": {"type": "string"}, "task_revision": {"type": "integer"},
        "run_id": {"type": "string"}, "run_nonce": {"type": "string"},
        "outcome": {"type": "string", "enum": ["incomplete", "complete", "blocked"]},
        "summary": {"type": "string"}, "handoff_path": {"type": "string"}, "next_action": {"type": "string"},
        "checks": {"type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["criterion_id", "claimed_status", "evidence"], "properties": {"criterion_id": {"type": "string"}, "claimed_status": {"type": "string", "enum": ["passed", "failed", "not_run"]}, "evidence": {"type": "string"}}}},
        "blocker": {"type": ["string", "null"]},
    },
}


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def safe_path(workspace: str | Path, relative: str | Path, *, exists=False) -> Path:
    base = Path(workspace).resolve(strict=True)
    relative = Path(relative)
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        raise WorkflowError("交接路径必须限定在本项目任务目录", 400, "unsafe_path")
    path = base
    for part in relative.parts:
        path = path / part
        if path.is_symlink():
            raise WorkflowError("工作流文件路径不能包含符号链接", 400, "unsafe_path")
    if not path.resolve().is_relative_to(base):
        raise WorkflowError("交接路径越出项目目录", 400, "unsafe_path")
    if exists and not path.is_file():
        raise WorkflowError("交接文件不存在", 400, "handoff_missing")
    return path


def read_bounded(path: Path, maximum: int) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
        with os.fdopen(fd, "rb") as stream:
            if os.fstat(stream.fileno()).st_size > maximum:
                raise WorkflowError("工作流文件过大", 400, "artifact_too_large")
            data = stream.read(maximum + 1)
    except OSError as exc:
        raise WorkflowError("无法读取工作流文件: " + str(exc), 400, "artifact_unavailable") from None
    if len(data) > maximum:
        raise WorkflowError("工作流文件过大", 400, "artifact_too_large")
    return data


def atomic_write(workspace, relative, value):
    path = safe_path(workspace, relative)
    path.parent.mkdir(parents=True, exist_ok=True)
    safe_path(workspace, relative)
    payload = value if isinstance(value, bytes) else str(value).encode("utf-8")
    fd, temp = tempfile.mkstemp(prefix=".workflow-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        safe_path(workspace, relative)
        os.replace(temp, path)
    except BaseException:
        # The harmless temporary file is retained for recovery; never remove user files.
        raise
    return path


def normalize_acceptance(value):
    if value is None:
        return []
    if isinstance(value, dict):
        value = value.get("criteria", value.get("checks", []))
    if isinstance(value, str):
        value = [{"id": "acceptance", "description": value, "kind": "manual"}]
    if not isinstance(value, list) or len(value) > 100:
        raise WorkflowError("验收标准必须是数组，最多 100 项")
    result, seen = [], set()
    for index, criterion in enumerate(value):
        if isinstance(criterion, str):
            criterion = {"id": "criterion_" + str(index + 1), "description": criterion, "kind": "manual"}
        if not isinstance(criterion, dict):
            raise WorkflowError("验收项必须是对象")
        item = dict(criterion)
        identity = checked_text(item.get("id", item.get("criterion_id", "criterion_" + str(index + 1))), "验收项 ID", 120, required=True)
        if identity in seen:
            raise WorkflowError("验收项 ID 不能重复")
        seen.add(identity)
        item["id"] = identity
        item["description"] = checked_text(str(item.get("description", item.get("title", identity))), "验收标准", 5000)
        kind = item.get("kind", item.get("type", "command" if item.get("argv") else "artifact" if item.get("path") else "manual"))
        if kind not in {"command", "artifact", "manual", "json"}:
            raise WorkflowError("不支持的验收规则")
        item["kind"] = kind
        if kind == "command":
            argv = item.get("argv")
            if not isinstance(argv, list) or not argv or len(argv) > 100 or any(not isinstance(arg, str) or "\x00" in arg or len(arg) > 8192 for arg in argv):
                raise WorkflowError("验收命令必须是预先配置的 argv 数组")
            timeout = item.get("timeout", item.get("timeout_seconds", 60))
            if type(timeout) not in {int, float} or not 0 < timeout <= 600:
                raise WorkflowError("验收超时须在 0 到 600 秒之间")
            item["timeout"] = timeout
            cwd = item.get("cwd", ".")
            if not isinstance(cwd, str) or Path(cwd).is_absolute() or ".." in Path(cwd).parts:
                raise WorkflowError("验收 cwd 必须在项目内")
            if type(item.get("expected_exit", 0)) is not int:
                raise WorkflowError("验收退出码必须为整数")
        if kind in {"artifact", "json"}:
            path = item.get("path", "")
            if not isinstance(path, str) or not path or Path(path).is_absolute() or ".." in Path(path).parts:
                raise WorkflowError("验收产物必须使用项目内相对路径")
        if kind in {"artifact", "json"}:
            maximum = item.get("max_bytes", MAX_HANDOFF_BYTES)
            if type(maximum) is not int or not 1 <= maximum <= MAX_HANDOFF_BYTES:
                raise WorkflowError("产物大小限制无效")
            if kind == "json" and not isinstance(item.get("equals", {}), dict):
                raise WorkflowError("JSON 核验 equals 必须为对象")
        result.append(item)
    return result


def _strict_json(data):
    def pairs(values):
        result = {}
        for key, value in values:
            if key in result:
                raise WorkflowError("结果包含重复字段", 400, "handoff_invalid")
            result[key] = value
        return result
    try:
        return json.loads(data, object_pairs_hook=pairs, parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise WorkflowError("结构化结果格式无效", 400, "handoff_invalid") from None


def validate_result(run, task, workspace, candidate=None):
    request = run["request"]
    result_relative = Path(request["result_path"]).relative_to(workspace)
    if candidate is None:
        candidate = _strict_json(read_bounded(safe_path(workspace, result_relative, exists=True), MAX_RESULT_BYTES))
    if not isinstance(candidate, dict) or set(candidate) != RESULT_FIELDS:
        raise WorkflowError("结果字段与契约不一致", 400, "handoff_invalid")
    if len(json_text(candidate).encode("utf-8")) > MAX_RESULT_BYTES:
        raise WorkflowError("结构化结果过大", 400, "handoff_invalid")
    for key, expected in (("schema_version", 1), ("project_id", run["project_id"]), ("task_id", run["task_id"]), ("task_revision", run["task_revision"]), ("run_id", run["id"]), ("run_nonce", run["nonce"])):
        if candidate.get(key) != expected or (key in {"schema_version", "task_revision"} and type(candidate[key]) is not int):
            raise WorkflowError("结果身份或版本不匹配: " + key, 400, "stale_result")
    if candidate["outcome"] not in {"incomplete", "complete", "blocked"}:
        raise WorkflowError("结果 outcome 无效", 400, "handoff_invalid")
    for key, limit in (("summary", 10000), ("next_action", 10000), ("handoff_path", 4096)):
        checked_text(candidate[key], key, limit, required=key in {"summary", "handoff_path"})
    blocker = candidate["blocker"]
    if blocker is not None:
        checked_text(blocker, "blocker", 10000)
    if candidate["outcome"] == "blocked" and not blocker:
        raise WorkflowError("blocked 结果必须提供原因", 400, "handoff_invalid")
    allowed_handoff = Path(request["handoff_path"]).relative_to(workspace).as_posix()
    if candidate["handoff_path"] != allowed_handoff:
        raise WorkflowError("交接不属于本轮 Run", 400, "unsafe_path")
    handoff = safe_path(workspace, candidate["handoff_path"], exists=True)
    handoff_bytes = read_bounded(handoff, MAX_HANDOFF_BYTES)
    if not handoff_bytes.strip():
        raise WorkflowError("交接文件为空", 400, "handoff_invalid")
    try:
        handoff_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raise WorkflowError("交接文件必须为 UTF-8", 400, "handoff_invalid") from None
    checks = candidate["checks"]
    if not isinstance(checks, list) or len(checks) > 100:
        raise WorkflowError("结果验收项无效", 400, "handoff_invalid")
    expected_ids = {criterion["id"] for criterion in task["acceptance"]}
    actual_ids = set()
    for check in checks:
        if not isinstance(check, dict) or set(check) != {"criterion_id", "claimed_status", "evidence"} or check["claimed_status"] not in {"passed", "failed", "not_run"}:
            raise WorkflowError("结果验收项格式无效", 400, "handoff_invalid")
        identity = check["criterion_id"]
        if not isinstance(identity, str) or identity not in expected_ids or identity in actual_ids:
            raise WorkflowError("结果验收项与任务定义不一致", 400, "handoff_invalid")
        checked_text(check["evidence"], "验收证据", 10000)
        actual_ids.add(identity)
    if actual_ids != expected_ids:
        raise WorkflowError("结果缺少预先定义的验收项", 400, "handoff_invalid")
    return {"result": candidate, "result_hash": sha256(json_text(candidate).encode()), "handoff_ref": allowed_handoff, "handoff_hash": sha256(handoff_bytes), "handoff_bytes": handoff_bytes}


def verify_acceptance(task, workspace):
    """Execute only task revision rules, never model supplied commands."""
    evidence = []
    if not task["acceptance"]:
        return {"passed": False, "checks": [], "reason": "未配置可自动验收的标准"}
    for criterion in task["acceptance"]:
        item = {"criterion_id": criterion["id"], "passed": False, "kind": criterion["kind"]}
        started = time.monotonic()
        try:
            kind = criterion["kind"]
            if kind == "command":
                cwd_value = criterion.get("cwd", ".")
                if Path(cwd_value).is_absolute() or ".." in Path(cwd_value).parts:
                    raise WorkflowError("验收 cwd 必须在项目内")
                cwd = Path(workspace) if cwd_value == "." else safe_path(workspace, cwd_value)
                with tempfile.TemporaryFile() as output:
                    proc = subprocess.Popen(criterion["argv"], cwd=cwd, stdout=output, stderr=subprocess.STDOUT, start_new_session=os.name != "nt")
                    exceeded = False
                    expires = time.monotonic() + criterion.get("timeout", 60)
                    while proc.poll() is None:
                        if output.tell() > MAX_CHECK_OUTPUT or time.monotonic() > expires:
                            exceeded = True
                            if os.name != "nt":
                                import signal
                                os.killpg(proc.pid, signal.SIGKILL)
                            else:
                                proc.kill()
                            break
                        time.sleep(.01)
                    proc.wait(timeout=5)
                    exceeded = exceeded or os.fstat(output.fileno()).st_size > MAX_CHECK_OUTPUT
                    # A verifier that leaves a background child cannot release the workspace.
                    if os.name != "nt":
                        import signal
                        try:
                            os.killpg(proc.pid, 0)
                        except ProcessLookupError:
                            pass
                        else:
                            exceeded = True
                            os.killpg(proc.pid, signal.SIGKILL)
                    output.seek(0)
                    text = output.read(MAX_CHECK_OUTPUT).decode("utf-8", "replace")
                item.update({"exit_code": proc.returncode, "output": text, "passed": proc.returncode == int(criterion.get("expected_exit", 0)) and not exceeded, "limit_exceeded": exceeded})
            elif kind in {"artifact", "json"}:
                path = safe_path(workspace, criterion["path"], exists=True)
                data = read_bounded(path, min(int(criterion.get("max_bytes", MAX_HANDOFF_BYTES)), MAX_HANDOFF_BYTES))
                item.update({"path": criterion["path"], "sha256": sha256(data), "passed": bool(data) or not criterion.get("nonempty", True)})
                if kind == "json":
                    parsed = _strict_json(data)
                    item["passed"] = item["passed"] and all(isinstance(parsed, dict) and parsed.get(k) == v for k, v in criterion.get("equals", {}).items())
            else:
                item["reason"] = "该标准需要人工验收"
        except (WorkflowError, OSError, subprocess.SubprocessError) as exc:
            item["reason"] = str(exc)
        item["duration_seconds"] = round(time.monotonic() - started, 3)
        evidence.append(item)
    return {"passed": all(item["passed"] for item in evidence), "checks": evidence}
