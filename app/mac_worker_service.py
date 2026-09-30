"""Native macOS task worker designed to run as an isolated standard user."""

from __future__ import annotations

import argparse
import json
import os
import platform
import pwd
import signal
import shlex
from .terminal_runtime import terminal_hub, spawn_pty, drain_pty, iter_pipe_output
import socketserver
import subprocess
import threading
import time
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
from uuid import uuid4


TERMINAL_WORKER_STATES = {"succeeded", "failed", "canceled"}
WORKER_API_VERSION = 2
WORKER_CAPABILITIES = ("dynamic_roots", "terminal_view")


@dataclass
class WorkerTask:
    id: str
    title: str
    prompt: str
    stdin_text: str
    command: str
    workspace: str
    env: dict[str, str]
    terminal_mode: bool = False
    log_seq: int = 0
    attempt: int = 1
    session_id: str = field(default_factory=lambda: f"mac-{uuid4().hex[:12]}")
    state: str = "running"
    exit_code: int | None = None
    pid: int | None = None
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    logs: list[dict[str, Any]] = field(default_factory=list)
    process: subprocess.Popen[str] | None = field(default=None, repr=False)
    stop_requested: bool = False

    def add_log(self, message: str) -> None:
        self.log_seq += 1
        self.logs.append({"seq": self.log_seq, "timestamp": time.time(), "message": message[:32768]})
        self.logs[:] = self.logs[-80:]

    def snapshot(self, after: int = 0) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "state": self.state,
            "exit_code": self.exit_code,
            "pid": self.pid,
            "session_id": self.session_id,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "logs": [item for item in self.logs if int(item["seq"]) > after],
            "next_cursor": self.log_seq,
        }


class WorkerRegistry:
    def __init__(self, *, mock: bool = False, allowed_roots: list[Path] | None = None) -> None:
        self.mock = mock
        self.allowed_roots = [path.expanduser().resolve() for path in (allowed_roots or [])]
        self.tasks: dict[str, WorkerTask] = {}
        self.attempts: dict[str, int] = {}
        self.lock = threading.RLock()

    def _workspace(self, value: str) -> str:
        if not value:
            raise ValueError("workspace is required")
        path = Path(value).expanduser().resolve()
        if self.allowed_roots and not any(root in [path, *path.parents] for root in self.allowed_roots):
            raise ValueError("workspace is outside worker allowed roots")
        if not path.exists() or not path.is_dir():
            raise ValueError(f"workspace does not exist: {path}")
        return str(path)

    def allow_root(self, value: str) -> Path:
        path = Path(str(value or "")).expanduser().resolve()
        if not path.exists() or not path.is_dir():
            raise ValueError(f"allowed root does not exist: {path}")
        with self.lock:
            if path not in self.allowed_roots:
                self.allowed_roots.append(path)
        return path

    def start(self, payload: dict[str, Any]) -> WorkerTask:
        task_id = str(payload.get("id") or "").strip()
        if not task_id:
            raise ValueError("task id is required")
        with self.lock:
            existing = self.tasks.get(task_id)
            if existing and existing.state not in TERMINAL_WORKER_STATES:
                return existing
            task = WorkerTask(
                id=task_id,
                title=str(payload.get("title") or task_id),
                prompt=str(payload.get("prompt") or ""),
                stdin_text=str(payload.get("stdin") if payload.get("stdin") is not None else payload.get("prompt") or ""),
                command=str(payload.get("command") or "").strip(),
                workspace=self._workspace(str(payload.get("workspace") or "")),
                env={str(key): str(value) for key, value in (payload.get("env") or {}).items()},
                terminal_mode=bool(payload.get("terminal_mode")),
                attempt=self.attempts.get(task_id, 0) + 1,
            )
            self.attempts[task_id] = task.attempt
            if not task.command and not self.mock:
                raise ValueError("command is required")
            self.tasks[task_id] = task
        target = self._run_mock if self.mock else self._run_process
        threading.Thread(target=target, args=(task,), daemon=True).start()
        return task

    def inspect(self, task_id: str, after: int = 0) -> dict[str, Any]:
        with self.lock:
            task = self.tasks.get(task_id)
            if not task:
                raise KeyError(task_id)
            return task.snapshot(after=after)

    def stop(self, task_id: str) -> WorkerTask:
        with self.lock:
            task = self.tasks.get(task_id)
            if not task:
                raise KeyError(task_id)
            task.stop_requested = True
            process = task.process
        if task.terminal_mode and task.pid and task.state == "running":
            try:
                os.killpg(task.pid, signal.SIGTERM)
                def force_stop():
                    if task.state == "running":
                        try:
                            os.killpg(task.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                timer = threading.Timer(3, force_stop)
                timer.daemon = True
                timer.start()
            except ProcessLookupError:
                pass
        if process and process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        return task

    def _finish(self, task: WorkerTask, exit_code: int) -> None:
        with self.lock:
            task.exit_code = exit_code
            task.finished_at = time.time()
            task.state = "canceled" if task.stop_requested else "succeeded" if exit_code == 0 else "failed"

    def _run_process(self, task: WorkerTask) -> None:
        env = os.environ.copy()
        env.update(task.env)
        env["CODEX_PROMPT"] = task.prompt
        env["CODEX_WORKDIR"] = task.workspace
        env["CODEX_TASK_ID"] = task.id
        try:
            if task.terminal_mode:
                pid, master = spawn_pty(task.command + " -- " + shlex.quote(task.prompt), cwd=task.workspace, env=env)
                task.pid = pid
                terminal_hub.begin(task.id, kind="pty", pid=pid)
                if task.stop_requested:
                    os.killpg(pid, signal.SIGTERM)
                code = drain_pty(pid, master, lambda chunk: terminal_hub.append(task.id, chunk))
                terminal_hub.finish(task.id)
                self._finish(task, code)
                return
            process = subprocess.Popen(
                ["/bin/zsh", "-lc", task.command],
                text=True,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=env,
                cwd=task.workspace,
                start_new_session=True,
            )
            with self.lock:
                task.process = process
                task.pid = process.pid
                stop_requested = task.stop_requested
            task.add_log(f"local-mac worker started pid={process.pid}")
            if stop_requested:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            if process.stdin:
                threading.Thread(target=self._write_stdin, args=(process, task.stdin_text), daemon=True).start()
            if process.stdout:
                for line in iter_pipe_output(process.stdout, task.id, process.pid):
                    task.add_log(line.rstrip())
            self._finish(task, process.wait())
        except Exception as exc:
            task.add_log(f"local-mac worker launch failed: {type(exc).__name__}: {exc}")
            self._finish(task, 126)

    @staticmethod
    def _write_stdin(process: subprocess.Popen[str], value: str) -> None:
        if not process.stdin:
            return
        try:
            process.stdin.write(value)
            if value and not value.endswith("\n"):
                process.stdin.write("\n")
            process.stdin.close()
        except (BrokenPipeError, OSError):
            pass

    def _run_mock(self, task: WorkerTask) -> None:
        task.pid = os.getpid()
        lines = [
            "codex cli boot",
            f"session_id={task.session_id}",
            "network probe ok",
            "stream opened",
            "task running",
        ]
        for line in lines:
            if task.stop_requested:
                self._finish(task, 143)
                return
            task.add_log(line)
            time.sleep(0.05)
        lowered = task.prompt.lower()
        if "429" in lowered and task.attempt == 1:
            task.add_log("codex returned HTTP 429 Retry-After: 1")
            self._finish(task, 1)
        elif "503" in lowered and task.attempt == 1:
            task.add_log("codex returned HTTP 503")
            self._finish(task, 1)
        elif "fail" in lowered or "error" in lowered:
            task.add_log("codex cli exited with code 1")
            self._finish(task, 1)
        else:
            task.add_log("mock goal turn ended" if "/goal" in lowered else "mock task completed")
            self._finish(task, 0)


class UnixThreadingHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, socket_path: str, registry: WorkerRegistry, token: str) -> None:
        self.registry = registry
        self.token = token
        super().__init__(socket_path, WorkerRequestHandler)


class WorkerRequestHandler(BaseHTTPRequestHandler):
    server: UnixThreadingHTTPServer

    def log_message(self, format: str, *args: object) -> None:
        return

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        if not self.server.token:
            return True
        return self.headers.get("Authorization") == f"Bearer {self.server.token}"

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length).decode("utf-8") or "{}") if length else {}

    def _dispatch(self, method: str) -> None:
        if not self._authorized():
            self._json(HTTPStatus.UNAUTHORIZED, {"error": "invalid worker token"})
            return
        parsed = urlparse(self.path)
        parts = [part for part in parsed.path.split("/") if part]
        try:
            if method == "GET" and parsed.path == "/v1/health":
                self._json(HTTPStatus.OK, {
                    "ok": True,
                    "api_version": WORKER_API_VERSION,
                    "capabilities": list(WORKER_CAPABILITIES),
                    "mock": self.server.registry.mock,
                    "platform": platform.system().lower(),
                    "worker_user": pwd.getpwuid(os.getuid()).pw_name,
                    "active_tasks": sum(1 for task in self.server.registry.tasks.values() if task.state == "running"),
                    "allowed_roots": [str(path) for path in self.server.registry.allowed_roots],
                })
                return
            if method == "POST" and parsed.path == "/v1/tasks":
                task = self.server.registry.start(self._read_json())
                self._json(HTTPStatus.ACCEPTED, task.snapshot())
                return
            if method == "POST" and parsed.path == "/v1/roots":
                root = self.server.registry.allow_root(str(self._read_json().get("path") or ""))
                self._json(HTTPStatus.OK, {
                    "ok": True,
                    "root": str(root),
                    "allowed_roots": [str(path) for path in self.server.registry.allowed_roots],
                })
                return
            if len(parts) == 4 and parts[:2] == ["v1", "tasks"] and parts[3] == "terminal" and method == "GET":
                query = parse_qs(parsed.query)
                self._json(HTTPStatus.OK, terminal_hub.read(parts[2], int((query.get("cursor") or ["0"])[0]), (query.get("epoch") or [""])[0]))
                return
            if len(parts) == 3 and parts[:2] == ["v1", "tasks"] and method == "GET":
                after = int((parse_qs(parsed.query).get("after") or ["0"])[0])
                self._json(HTTPStatus.OK, self.server.registry.inspect(parts[2], after=after))
                return
            if len(parts) == 4 and parts[:2] == ["v1", "tasks"] and parts[3] == "stop" and method == "POST":
                self._read_json()
                self._json(HTTPStatus.ACCEPTED, self.server.registry.stop(parts[2]).snapshot())
                return
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
        except KeyError:
            self._json(HTTPStatus.NOT_FOUND, {"error": "worker task not found"})
        except (ValueError, json.JSONDecodeError) as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:
            self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"{type(exc).__name__}: {exc}"})

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")


def read_token(value: str, token_file: str) -> str:
    if value:
        return value.strip()
    if token_file:
        return Path(token_file).expanduser().read_text(encoding="utf-8").strip()
    return ""


def create_worker_server(socket_path: str, registry: WorkerRegistry, token: str = "") -> UnixThreadingHTTPServer:
    path = Path(socket_path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    server = UnixThreadingHTTPServer(str(path), registry, token)
    os.chmod(path, 0o660)
    return server


def main() -> None:
    parser = argparse.ArgumentParser(description="k8s-codex native macOS worker")
    parser.add_argument("--socket", default=os.environ.get("CODEX_MAC_WORKER_SOCKET", "/Users/Shared/k8scodex/worker.sock"))
    parser.add_argument("--token", default=os.environ.get("CODEX_MAC_WORKER_TOKEN", ""))
    parser.add_argument("--token-file", default=os.environ.get("CODEX_MAC_WORKER_TOKEN_FILE", "/Users/Shared/k8scodex/worker.token"))
    parser.add_argument("--allowed-root", action="append", default=[])
    parser.add_argument("--mock", action="store_true", default=os.environ.get("CODEX_MAC_WORKER_MOCK", "").lower() in {"1", "true", "yes"})
    args = parser.parse_args()
    token = read_token(args.token, args.token_file) if args.token or Path(args.token_file).expanduser().exists() else ""
    registry = WorkerRegistry(mock=args.mock, allowed_roots=[Path(value) for value in args.allowed_root])
    server = create_worker_server(args.socket, registry, token)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        Path(args.socket).expanduser().unlink(missing_ok=True)


if __name__ == "__main__":
    main()
