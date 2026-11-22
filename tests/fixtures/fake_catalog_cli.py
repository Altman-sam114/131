"""Deterministic app-server/debug fixture; never imports a provider or network API."""

import json
import os
from pathlib import Path
import sys
import time


fixture = json.loads(Path(os.environ["FAKE_CATALOG_FIXTURE"]).read_text(encoding="utf-8"))
capture = Path(os.environ["FAKE_CATALOG_CAPTURE"])


def record(value):
    with capture.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(value) + "\n")


def send(value):
    print(json.dumps(value), flush=True)


record({"event": "process", "argv": sys.argv[1:], "cwd": os.getcwd(),
        "codex_home": os.environ.get("CODEX_HOME"), "route": os.environ.get("FAKE_ROUTE"), "pid": os.getpid()})
if "debug" in sys.argv:
    print(json.dumps(fixture.get("debug_models", {"models": []})))
    sys.exit(fixture.get("debug_exit", 0))

initialized = False
for line in sys.stdin:
    request = json.loads(line)
    record({"event": "rpc", **request})
    method, request_id = request.get("method"), request.get("id")
    if method not in {"initialize", "initialized", "model/list", "config/read"}:
        raise RuntimeError("Only read-only catalog RPCs are allowed in this fixture")
    if method == "initialize":
        if fixture.get("mode") == "timeout":
            time.sleep(30)
        if fixture.get("mode") == "exit_init":
            sys.exit(2)
        if fixture.get("mode") == "invalid_json":
            print("secret-from-malformed-stdout", flush=True)
            continue
        if fixture.get("stderr"):
            print(fixture["stderr"], file=sys.stderr, flush=True)
        send({"id": request_id, "result": {"userAgent": "fake-catalog-cli/1"}})
    elif method == "initialized":
        initialized = True
    elif method == "config/read":
        send({"id": request_id, "result": {"config": fixture.get("config", {})}})
    elif method == "model/list":
        if not initialized:
            raise RuntimeError("model/list was sent before initialized")
        if fixture.get("mode") == "unsupported":
            send({"id": request_id, "error": {"code": -32601, "message": "Unsupported metadata method"}})
        elif fixture.get("mode") == "rpc_error":
            send({"id": request_id, "error": {"code": 401, "message": "secret-from-rpc-error"}})
        elif fixture.get("mode") == "server_request":
            send({"id": 900, "method": "thread/start", "params": {}})
        else:
            page_index = int(request["params"].get("cursor", "0"))
            pages = fixture.get("pages", [[]])
            next_cursor = str(page_index + 1) if page_index + 1 < len(pages) else None
            if fixture.get("mode") == "repeated_cursor":
                next_cursor = "0"
            send({"method": "fixture/notification", "params": {"metadataOnly": True}})
            send({"id": request_id, "result": {"data": pages[page_index], "nextCursor": next_cursor}})
