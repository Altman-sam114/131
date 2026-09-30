#!/usr/bin/env python3
"""Batch import/resume Desktop codex projects under local-mac beast mode."""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = os.environ.get("CODEX_API", "http://127.0.0.1:18084")
ROOT = Path("/Users/a114514/Desktop/codex")
PROJECTS = [
    "ai-deploy",
    "aiclaw",
    "clock",
    "desert",
    "easytech",
    "image ai",
    "md",
    "rome",
    "Rustwar",
    "aitrans",
]
MODEL = "grok-4.5"
REASONING = "high"
FAST = False

# Resume prompt forces latest goal continuation + cloud-only policy.
RESUME_HINT = (
    "/goal resume\n\n"
    "重要约束（必须遵守）：\n"
    "1) 全部测试与构建走云端 GitHub/CI，禁止本地 Xcode / Simulator / 本机真机构建测试。\n"
    "2) 若需要验证，使用 GitHub Actions / 云端 runner / 远程 CI，不要 xcodebuild 本地。\n"
    "3) 任何删除操作必须极度谨慎，默认不要删除用户数据或仓库历史。\n"
    "4) 继续推进已有 goal，不要重开无关目标。\n"
)

HEADERS = {
    "Content-Type": "application/json",
    "X-Codex-User": "admin",
    "X-Codex-Role": "admin",
    "X-Codex-Group": "platform",
}


def api(path: str, method: str = "GET", data: dict | None = None, timeout: float = 60):
    body = None if data is None else json.dumps(data).encode()
    req = urllib.request.Request(BASE + path, data=body, headers=HEADERS, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise RuntimeError(f"{method} {path} -> HTTP {exc.code}: {detail}") from exc


def wait_health(timeout: float = 60) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            h = api("/api/health")
            if h.get("ok"):
                print("health ok", h.get("mode"))
                return
        except Exception as exc:
            print("waiting health", exc)
        time.sleep(1)
    raise SystemExit("control plane health timeout")


def ensure_beast() -> None:
    mode = api("/api/scheduler-mode", "POST", {"mode": "beast"})
    print("scheduler", mode.get("mode"), mode.get("recovery_scheduler", {}).get("state"))


def grant_and_import(path: Path) -> dict:
    # Dynamic grant via choose is Finder-only; for scripted imports we rely on
    # CODEX_LOCAL_FOLDER_ROOTS including Desktop/codex and worker allowed roots.
    payload = {
        "project_dir": str(path),
        "session_mode": "latest",
        "title": f"{path.name}-resume-goal",
        "model": MODEL,
        "reasoning_effort": REASONING,
        "fast_mode": FAST,
        "prompt": RESUME_HINT,  # ignored for latest except some paths; continue uses resume
    }
    # Some builds ignore prompt on latest; after import we also POST continue with /goal resume.
    result = api("/api/tasks/import-local", "POST", payload)
    task = result["task"]
    tid = task["id"]
    print("imported", path.name, tid[:8], task.get("status"), (task.get("metadata") or {}).get("command", "")[:120])
    # Force explicit goal resume input on top of resume --last if task already terminal or waiting.
    try:
        cont = api(f"/api/tasks/{tid}/continue", "POST", {"prompt": RESUME_HINT})
        print("continued", path.name, cont.get("task", {}).get("id", "")[:8], cont.get("task", {}).get("status"))
        return cont.get("task") or task
    except Exception as exc:
        # If continue not available because still running, just keep original.
        print("continue skipped/fail", path.name, exc)
        # If pending/canceled, try start
        if task.get("status") in {"pending", "canceled", "failed", "succeeded"}:
            try:
                started = api(f"/api/tasks/{tid}/start", "POST", {"reason": "batch resume"})
                print("started", path.name, started.get("task", {}).get("status"))
                return started.get("task") or task
            except Exception as exc2:
                print("start fail", path.name, exc2)
        return task


def main() -> None:
    wait_health()
    worker = api("/api/mac-worker")["worker"]
    print("worker", {k: worker.get(k) for k in ("ok", "active_tasks", "allowed_roots", "api_version")})
    ensure_beast()
    missing = []
    results = []
    for name in PROJECTS:
        path = ROOT / name
        if not path.is_dir():
            missing.append(name)
            print("MISSING", path)
            continue
        try:
            task = grant_and_import(path.resolve())
            results.append((name, task.get("id"), task.get("status")))
        except Exception as exc:
            print("IMPORT FAIL", name, exc)
            results.append((name, None, f"error:{exc}"))
        time.sleep(0.5)
    print("--- summary ---")
    for row in results:
        print(row)
    if missing:
        print("missing projects", missing)
        sys.exit(2)
    # list running
    tasks = api("/api/tasks?limit=200")["tasks"]
    active = [t for t in tasks if t.get("status") in {"running", "waiting_recovery", "pending", "queued"}]
    print("active", len(active))
    for t in active:
        print(t.get("title"), t.get("status"), ((t.get("metadata") or {}).get("workspace") or {}).get("project_dir"))


if __name__ == "__main__":
    main()
