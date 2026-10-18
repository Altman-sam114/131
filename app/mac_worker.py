"""Client for the native macOS worker running under a separate user."""

from __future__ import annotations

import http.client
import json
import socket
from pathlib import Path
from typing import Any
from urllib.parse import quote


class MacWorkerError(RuntimeError):
    """Raised when the local macOS worker cannot serve a request."""


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float = 10) -> None:
        super().__init__("localhost", timeout=timeout)
        self.socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self.socket_path)
        self.sock = sock


class MacWorkerClient:
    def __init__(self, socket_path: str | Path, token: str = "", timeout: float = 10) -> None:
        self.socket_path = str(socket_path)
        self.token = token
        self.timeout = timeout

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Accept": "application/json"}
        if body is not None:
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(body))
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        connection = UnixHTTPConnection(self.socket_path, timeout=self.timeout)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            raw = response.read()
        except (OSError, http.client.HTTPException) as exc:
            raise MacWorkerError(f"mac worker unavailable at {self.socket_path}: {exc}") from exc
        finally:
            connection.close()
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise MacWorkerError("mac worker returned invalid JSON") from exc
        if response.status >= 400:
            raise MacWorkerError(str(data.get("error") or f"mac worker HTTP {response.status}"))
        return data

    def health(self) -> dict[str, Any]:
        return self._request("GET", "/v1/health")

    def start(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/v1/tasks", payload)

    def models(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "/v1/models", payload)

    def allow_root(self, path: str | Path) -> dict[str, Any]:
        return self._request("POST", "/v1/roots", {"path": str(path)})

    def inspect(self, task_id: str, after: int = 0) -> dict[str, Any]:
        return self._request("GET", f"/v1/tasks/{quote(task_id, safe='')}?after={max(0, after)}")

    def terminal(self, task_id: str, cursor=0, epoch="") -> dict:
        return self._request("GET", f"/v1/tasks/{quote(task_id, safe='')}/terminal?cursor={max(0, cursor)}&epoch={quote(epoch, safe='')}")

    def stop(self, task_id: str) -> dict[str, Any]:
        return self._request("POST", f"/v1/tasks/{quote(task_id, safe='')}/stop", {})
