"""Internal capacity boundary. Wire formats belong in a future provider adapter.

Units are CLI processes, never upstream requests. No remote protocol or credentials
are assumed. Read-only snapshots cannot provide cross-controller reservations.
"""
from dataclasses import dataclass, asdict
from typing import Protocol
import math
import threading
import time


@dataclass(frozen=True)
class CapacitySnapshot:
    revision: int
    observed_at: float
    expires_at: float
    available: int
    reason: str = "服务器容量快照"
    unit: str = "cli_process"


class CapacityProvider(Protocol):
    def snapshot(self) -> CapacitySnapshot | None: ...


class DisconnectedCapacityProvider:
    def snapshot(self) -> None:
        return None


class MemoryCapacityProvider:
    """For adapter contract tests and explicitly configured simulation only."""
    def __init__(self):
        self._value = None
        self._lock = threading.Lock()

    def publish(self, value: CapacitySnapshot) -> bool:
        if (value.unit != "cli_process" or type(value.available) is not int or value.available < 0
                or type(value.revision) is not int or value.revision < 0
                or not math.isfinite(value.observed_at) or not math.isfinite(value.expires_at)
                or value.observed_at > time.time() or value.expires_at <= time.time()
                or value.expires_at <= value.observed_at):
            raise ValueError("invalid or expired capacity snapshot")
        with self._lock:
            if self._value and value.revision <= self._value.revision:
                return False
            self._value = value
            return True

    def snapshot(self):
        with self._lock:
            return self._value


def capacity_decision(provider, *, active: int, maximum: int) -> dict:
    snapshot = provider.snapshot()
    connected = not isinstance(provider, DisconnectedCapacityProvider)
    fresh = snapshot is not None and snapshot.expires_at > time.time()
    available = max(0, maximum - active)
    reason = "本机并发上限内可启动；服务器接口待接入"
    if connected:
        available = min(available, snapshot.available) if fresh else 0
        reason = snapshot.reason if fresh else "容量数据过期或尚未收到，暂停新增执行"
    if active >= maximum:
        reason = "达到本机 CLI 并发硬上限，等待槽位释放"
    return {"provider": "external" if connected else "disconnected", "fresh": fresh,
            "unit": "cli_process", "active": active, "maximum": maximum,
            "available": available, "reason": reason, "strict_remote_limit": False,
            "snapshot": asdict(snapshot) if snapshot else None}
