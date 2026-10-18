"""Runner protocol and deterministic simulator. No executable is discovered here."""
from __future__ import annotations

from collections import deque
import json
from pathlib import Path
from typing import Protocol

from .models import json_text
from .results import atomic_write


class RunnerAdapter(Protocol):
    def launch(self, request: dict) -> dict: ...
    def inspect(self, run: dict) -> dict: ...
    def stop(self, run: dict, force: bool = False) -> dict: ...


class SimulatorRunner:
    """Persistent fake receipts let service restart tests reconcile safely.

    Scripts may contain outcome/exit_code/failure_kind/retry_after/quota_resets,
    ticks (number of active inspections), stopped=False, or a result_patch.
    """
    def __init__(self, scripts=None):
        self.scripts = deque(scripts or [])
        self.launches = []
        self.stops = []

    def _path(self, request):
        return Path(request["receipt_path"]).with_name("simulator-receipt.json")

    def launch(self, request):
        path = self._path(request)
        if path.exists():
            return json.loads(path.read_text())
        script = self.scripts.popleft() if self.scripts else {"outcome": "incomplete", "ticks": 1}
        receipt = {"runner_ref": "simulator:" + request["run_id"], "session_id": request.get("session_id") or "simulated-session-" + request["run_id"], "status": "running", "stopped": False, "ticks": script.get("ticks", 1), "script": script, "run_id": request["run_id"]}
        atomic_write(request["workspace"], path.relative_to(request["workspace"]), json_text(receipt))
        self.launches.append(request.copy())
        return receipt

    def inspect(self, run):
        request = run["request"]
        path = self._path(request)
        if not path.exists():
            return {"status": "not_started", "stopped": True, "never_started": True}
        receipt = json.loads(path.read_text())
        if receipt["stopped"]:
            return receipt
        if receipt["ticks"] > 0:
            receipt["ticks"] -= 1
            atomic_write(request["workspace"], path.relative_to(request["workspace"]), json_text(receipt))
            return {**receipt, "phase": "working"}
        script = receipt["script"]
        if script.get("stopped") is False:
            return {**receipt, "phase": script.get("phase", "working")}
        outcome = script.get("outcome", "incomplete")
        handoff_relative = Path(request["handoff_path"]).relative_to(request["workspace"]).as_posix()
        result = {"schema_version": 1, "project_id": request["project_id"], "task_id": request["task_id"], "task_revision": request["task_revision"], "run_id": request["run_id"], "run_nonce": request["run_nonce"], "outcome": outcome, "summary": script.get("summary", "模拟执行已保存检查点"), "handoff_path": handoff_relative, "next_action": script.get("next_action", "继续当前任务" if outcome == "incomplete" else ""), "checks": [{"criterion_id": c["id"], "claimed_status": "passed", "evidence": "simulator fixture"} for c in request["acceptance"]], "blocker": script.get("blocker", "模拟需要补充信息" if outcome == "blocked" else None)}
        result.update(script.get("result_patch", {}))
        atomic_write(request["workspace"], handoff_relative, script.get("handoff", "# 模拟交接\n\n已保存模拟工作；后续按当前目标继续。\n"))
        if not script.get("missing_result"):
            atomic_write(request["workspace"], Path(request["result_path"]).relative_to(request["workspace"]), json_text(result))
        receipt.update({"status": "ended", "stopped": True, "exit_code": script.get("exit_code", 0), "failure_kind": script.get("failure_kind", ""), "retry_after": script.get("retry_after"), "http_status": script.get("http_status"), "quota_resets": script.get("quota_resets", [])})
        if not script.get("missing_result"):
            receipt["result"] = result
        atomic_write(request["workspace"], path.relative_to(request["workspace"]), json_text(receipt))
        return receipt

    def stop(self, run, force=False):
        request = run["request"]
        self.stops.append((run["id"], force))
        path = self._path(request)
        receipt = json.loads(path.read_text()) if path.exists() else {}
        if receipt.get("script", {}).get("refuse_stop"):
            return {"status": "unknown", "stopped": False}
        receipt.update({"runner_ref": run.get("runner_ref", ""), "status": "interrupted", "stopped": True, "exit_code": -15 if not force else -9})
        atomic_write(request["workspace"], path.relative_to(request["workspace"]), json_text(receipt))
        return receipt
