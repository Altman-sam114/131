#!/usr/bin/env python3
"""Create local-mac tasks from the repository root `list` file.

The root `list` format is:

  项目N-name-https://github.com/...
  提示词：...

For local-mac this helper:
  1) parses the list
  2) clones missing repos into the workspace root
  3) POSTs /api/tasks for each selected project

No third-party packages are required.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LIST = ROOT / "list"
HEADER_RE = re.compile(r"^(项目\d+)-(.+)-(https://\S+)\s*$")


def parse_list(path: Path) -> list[dict[str, str]]:
    text = path.read_text(encoding="utf-8", errors="replace")
    items: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        match = HEADER_RE.match(line)
        if match:
            current = {
                "id": match.group(1),
                "name": match.group(2),
                "url": match.group(3),
            }
            continue
        if current and line.startswith("提示词："):
            current["prompt"] = line.removeprefix("提示词：").strip()
            items.append(current)
            current = None
    return items


def http_json(api: str, path: str, method: str = "GET", payload: dict | None = None, timeout: int = 60) -> dict:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        api.rstrip("/") + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            body = response.read().decode("utf-8")
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise SystemExit(f"HTTP {exc.code} {method} {path}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise SystemExit(f"cannot reach API {api}: {exc}") from exc


def ensure_repo(workspace: Path, name: str, url: str, clone: bool) -> Path:
    target = workspace / name
    if target.exists():
        return target
    if not clone:
        target.mkdir(parents=True, exist_ok=True)
        return target
    workspace.mkdir(parents=True, exist_ok=True)
    print(f"cloning {url} -> {target}")
    completed = subprocess.run(
        ["git", "clone", "--depth", "1", url, str(target)],
        cwd=str(workspace),
        text=True,
        capture_output=True,
    )
    if completed.returncode != 0:
        raise SystemExit(
            f"git clone failed for {name}:\n{completed.stdout}\n{completed.stderr}"
        )
    return target


def select_items(items: list[dict[str, str]], only: list[str], limit: int | None) -> list[dict[str, str]]:
    selected = items
    if only:
        wanted = set(only)
        selected = [item for item in items if item["id"] in wanted or item["name"] in wanted]
        missing = wanted - {item["id"] for item in selected} - {item["name"] for item in selected}
        if missing:
            raise SystemExit(f"projects not found in list: {', '.join(sorted(missing))}")
    if limit is not None:
        selected = selected[: max(0, limit)]
    return selected


def main() -> int:
    parser = argparse.ArgumentParser(description="Create tasks from repository list file for local-mac.")
    parser.add_argument("--api", default="http://127.0.0.1:18084", help="control plane base URL")
    parser.add_argument("--list", dest="list_path", default=str(DEFAULT_LIST), help="path to list file")
    parser.add_argument("--workspace-root", default="", help="override workspace root; default from /api/config")
    parser.add_argument("--model", default="", help="model override, e.g. gpt-5.6-luna")
    parser.add_argument("--reasoning-effort", default="low", help="low|medium|high|xhigh")
    parser.add_argument("--fast-mode", action="store_true", help="enable Fast service tier")
    parser.add_argument("--only", action="append", default=[], help="project id or name; repeatable")
    parser.add_argument("--limit", type=int, default=None, help="create at most N projects")
    parser.add_argument("--dry-run", action="store_true", help="print payloads only")
    parser.add_argument("--no-start", action="store_true", help="create tasks without starting")
    parser.add_argument("--no-clone", action="store_true", help="do not git clone missing repos")
    parser.add_argument("--no-auto-restart", action="store_false", dest="auto_restart")
    parser.set_defaults(auto_restart=True)
    args = parser.parse_args()

    list_path = Path(args.list_path).expanduser().resolve()
    if not list_path.is_file():
        raise SystemExit(f"list file not found: {list_path}")

    items = parse_list(list_path)
    if not items:
        raise SystemExit(f"no projects parsed from {list_path}")
    selected = select_items(items, args.only, args.limit)
    if not selected:
        raise SystemExit("no projects selected")

    config = {} if args.dry_run else http_json(args.api, "/api/config")
    workspace_root = Path(
        args.workspace_root
        or config.get("workspace_root")
        or config.get("workspace_host_root")
        or (ROOT / "codex")
    ).expanduser().resolve()

    print(f"list: {list_path}")
    print(f"api: {args.api}")
    print(f"workspace: {workspace_root}")
    print(f"projects: {len(selected)}")

    created = 0
    for item in selected:
        project_dir = ensure_repo(workspace_root, item["name"], item["url"], clone=not args.no_clone)
        stamp = time.strftime("%H%M%S")
        payload = {
            "title": f"{item['id']}-{item['name']}-list-{stamp}",
            "prompt": item["prompt"],
            "start_immediately": not args.no_start,
            "managed": True,
            "auto_restart": bool(args.auto_restart),
            "resume_command": "/goal resume",
            "reasoning_effort": args.reasoning_effort,
            "fast_mode": bool(args.fast_mode),
            "workspace": {
                "project_dir": str(project_dir),
                "auto_create": False,
            },
        }
        if args.model:
            payload["model"] = args.model
        if args.dry_run:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            continue
        result = http_json(args.api, "/api/tasks", "POST", payload, timeout=90)
        task = result.get("task") or {}
        print(
            f"created {task.get('title') or payload['title']} "
            f"id={task.get('id')} status={task.get('status')} cwd={project_dir}"
        )
        created += 1

    if args.dry_run:
        print(f"dry-run complete for {len(selected)} project(s)")
    else:
        print(f"created {created} task(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
