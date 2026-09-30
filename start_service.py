#!/usr/bin/env python3
"""Cross-platform one-click launcher for the Codex Fleet service.

Run this file directly on macOS, Windows, or Linux. The child process inherits
Ctrl+C, and shutdown is handled cleanly so the scheduler flushes its state.
"""
from __future__ import annotations

import argparse
import os
import shutil
import signal
import subprocess
import sys
import webbrowser
from pathlib import Path


ROOT = Path(__file__).resolve().parent


def python_command() -> str:
    configured = os.environ.get("PYTHON_BIN")
    if configured and shutil.which(configured):
        return configured
    return sys.executable or ("python" if os.name == "nt" else "python3")


def main() -> int:
    parser = argparse.ArgumentParser(description="启动 Codex Fleet 外部服务")
    default_mode = "local-win" if os.name == "nt" else "local"
    parser.add_argument("--mode", default=os.environ.get("CODEX_CLUSTER_MODE", default_mode), choices=("simulator", "local", "local-mac", "local-win"))
    parser.add_argument("--host", default=os.environ.get("CODEX_CLUSTER_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("CODEX_CLUSTER_PORT", "18084")))
    parser.add_argument("--no-browser", action="store_true", help="只启动服务，不自动打开浏览器")
    args = parser.parse_args()

    if args.mode == "local" and os.name == "nt":
        args.mode = "local-win"
    if args.mode == "local-mac" and sys.platform != "darwin":
        parser.error("local-mac 只能在 macOS 使用")
    if args.mode == "local-win" and os.name != "nt":
        parser.error("local-win 只能在 Windows 使用")

    env = os.environ.copy()
    env.update({
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "CODEX_CLUSTER_MODE": args.mode,
        "CODEX_CLUSTER_HOST": args.host,
        "CODEX_CLUSTER_PORT": str(args.port),
        "CODEX_CLUSTER_DATA_DIR": env.get("CODEX_CLUSTER_DATA_DIR", str(ROOT / "data")),
        "CODEX_WORKSPACE_ROOT": env.get("CODEX_WORKSPACE_ROOT", str(ROOT)),
        "CODEX_API_PROBE_MODEL": env.get("CODEX_API_PROBE_MODEL", "gpt-5.6-luna"),
    })
    if args.mode == "local-win":
        env.setdefault("CODEX_DOCKER_MODE_ENABLED", "false")
        env.setdefault("CODEX_THROUGHPUT_BEAST_MODE", "true")
    elif args.mode in {"local", "local-mac"}:
        env.setdefault("CODEX_DOCKER_MODE_ENABLED", "false")

    command = [python_command(), str(ROOT / "run.py")]
    print(f"Codex Fleet: http://{args.host}:{args.port}", flush=True)
    print("按 Ctrl+C 停止服务。", flush=True)
    popen_kwargs = {"cwd": ROOT, "env": env}
    if os.name == "nt":
        # Keep Ctrl+C in this launcher and forward it once to the child group.
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        # Otherwise the terminal sends SIGINT to both processes and the child
        # can receive it twice while it is flushing scheduler state.
        popen_kwargs["start_new_session"] = True
    child = subprocess.Popen(command, **popen_kwargs)

    def stop(_signum, _frame):
        if child.poll() is None:
            if os.name != "nt":
                try:
                    os.killpg(child.pid, signal.SIGINT)
                except ProcessLookupError:
                    pass
            else:
                child.send_signal(signal.SIGINT)

    signal.signal(signal.SIGINT, stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, stop)
    if not args.no_browser:
        webbrowser.open(f"http://{args.host}:{args.port}/#automations")
    try:
        return child.wait()
    except KeyboardInterrupt:
        stop(signal.SIGINT, None)
        return child.wait()


if __name__ == "__main__":
    raise SystemExit(main())
