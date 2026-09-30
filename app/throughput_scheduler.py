"""Throughput-optimized task scheduler for local Docker mode.

Uses a TCP-style AIMD (Additive Increase / Multiplicative Decrease)
congestion control algorithm to maximize aggregate token throughput
while avoiding 429 concurrency-limit errors. Tracks per-task and
aggregate token output rates, automatically scales the number of
concurrent tasks up when throughput has headroom and down when it
starts declining or errors occur.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable


class ThroughputScheduler:
    """AIMD congestion-control scheduler for maximizing token throughput."""

    def __init__(self, max_concurrent: int = 8, min_concurrent: int = 1, beast_mode: bool = False) -> None:
        self._lock = threading.RLock()
        self.cwnd: float = 1.0
        self.ssthresh: float = 4.0
        self.max_concurrent: int = max(1, max_concurrent)
        self.min_concurrent: int = min(self.max_concurrent, max(1, min_concurrent))
        self.beast_mode: bool = beast_mode
        self.state: str = "idle"
        self.last_reason: str = ""
        self.started_total: int = 0
        self.last_congestion_at: float = 0.0
        self.pause_until: float = 0.0
        # throughput tracking
        self._samples: list[dict[str, Any]] = []
        self._task_tokens: dict[str, int] = {}
        self._sample_clock: float | None = None
        self._max_samples: int = 120
        self._prev_throughput: float = 0.0
        self._last_increase_at: float = 0.0
        self._last_sample_at: float = 0.0
        self.peak_throughput: float = 0.0
        self.current_throughput: float = 0.0

    @property
    def desired_concurrency(self) -> int:
        """Current target number of concurrent tasks (beast mode = max)."""
        with self._lock:
            if self.beast_mode:
                return self.max_concurrent
            return max(self.min_concurrent, min(self.max_concurrent, int(round(self.cwnd))))

    def record_sample(self, running_tasks: list[dict[str, Any]]) -> dict[str, Any]:
        """Record a throughput sample from currently running tasks.

        Each task dict should contain: task_id, tokens (cumulative), status.
        Returns a summary dict with aggregate throughput info.
        """
        now = time.time()
        sample_clock = time.monotonic()
        counters = {str(t["task_id"]): max(0, int(t.get("tokens") or 0)) for t in running_tasks}
        total_tokens = sum(int(t.get("tokens") or 0) for t in running_tasks)
        running_count = sum(1 for t in running_tasks if t.get("status") == "running")
        sample = {"ts": now, "total_tokens": total_tokens, "running": running_count}
        with self._lock:
            # compute throughput delta since last sample
            if self._samples:
                elapsed = max(0.001, sample_clock - self._sample_clock)
                # Compare the same tasks only: joins, exits and counter resets
                # must not appear as changes in upstream throughput.
                token_delta = sum(max(0, value - self._task_tokens[task_id])
                                  for task_id, value in counters.items() if task_id in self._task_tokens)
                throughput = token_delta / elapsed
                sample["throughput_tokens_per_sec"] = throughput
                self.current_throughput = throughput
                if throughput > self.peak_throughput:
                    self.peak_throughput = throughput
            else:
                sample["throughput_tokens_per_sec"] = 0.0
            self._task_tokens = counters
            self._sample_clock = sample_clock
            self._samples.append(sample)
            if len(self._samples) > self._max_samples:
                del self._samples[: len(self._samples) - self._max_samples]
            self._last_sample_at = now
            return self._summary_unlocked()

    def _summary_unlocked(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "cwnd": round(self.cwnd, 2),
            "ssthresh": round(self.ssthresh, 2),
            "desired_concurrency": self.desired_concurrency,
            "max_concurrent": self.max_concurrent,
            "min_concurrent": self.min_concurrent,
            "beast_mode": self.beast_mode,
            "current_throughput": round(self.current_throughput, 1),
            "peak_throughput": round(self.peak_throughput, 1),
            "started_total": self.started_total,
            "last_reason": self.last_reason,
            "pause_until": self.pause_until,
            "sample_count": len(self._samples),
        }

    def on_congestion(self, reason: str = "429") -> None:
        """Multiplicative decrease: cut window on congestion (429, errors)."""
        now = time.time()
        with self._lock:
            if self.beast_mode:
                # beast mode ignores congestion, keeps pushing
                self.state = "beast_pushing"
                self.last_reason = f"beast_mode:{reason}"
                return
            self.ssthresh = max(self.min_concurrent, self.cwnd * 0.5)
            self.cwnd = max(float(self.min_concurrent), 1.0)
            self.last_congestion_at = now
            self.last_reason = reason
            self.pause_until = now + 30  # backoff 30s on 429
            self.state = "congestion_backoff"

    def on_success(self) -> None:
        """Additive increase: grow window when tasks succeed."""
        now = time.time()
        with self._lock:
            if self.beast_mode:
                self.cwnd = float(self.max_concurrent)
                self.state = "beast_pushing"
                return
            # dont increase during pause
            if now < self.pause_until:
                self.state = "backoff"
                return
            # slow start phase: double until ssthresh
            if self.cwnd < self.ssthresh:
                self.cwnd = min(float(self.max_concurrent), self.cwnd + 1.0)
            else:
                # congestion avoidance: linear increase
                self.cwnd = min(float(self.max_concurrent), self.cwnd + 0.5)
            self._last_increase_at = now
            self.state = "probing"

    def adapt_to_throughput(self) -> str:
        """Decide whether to add or pause based on throughput trend.

        Returns: "add", "pause", or "hold".
        """
        now = time.time()
        with self._lock:
            if self.beast_mode:
                return "add"
            if now < self.pause_until:
                return "hold"
            if len(self._samples) < 4:
                return "add"  # need more data; start tasks
            # compare recent throughput to previous
            recent = self._samples[-3:]
            prev = self._samples[-6:-3] if len(self._samples) >= 6 else self._samples[:-3]
            recent_avg = sum(s.get("throughput_tokens_per_sec", 0) for s in recent) / max(1, len(recent))
            prev_avg = sum(s.get("throughput_tokens_per_sec", 0) for s in prev) / max(1, len(prev)) if prev else 0
            current_cwnd = int(round(self.cwnd))
            # throughput rising or stable with headroom -> add
            if recent_avg >= prev_avg * 0.9 and current_cwnd < self.max_concurrent:
                self.state = "scaling_up"
                return "add"
            # throughput declining -> pause adding
            if recent_avg < prev_avg * 0.7 and current_cwnd > self.min_concurrent:
                # multiplicative decrease on declining throughput
                self.cwnd = max(float(self.min_concurrent), self.cwnd * 0.75)
                self.ssthresh = max(float(self.min_concurrent), self.cwnd)
                self.state = "scaling_down"
                self.last_reason = "throughput_declining"
                return "pause"
            self.state = "steady"
            return "hold"

    def should_start_more(self, current_running: int) -> bool:
        """Whether the scheduler wants more tasks started right now."""
        now = time.time()
        with self._lock:
            if self.beast_mode:
                return current_running < self.max_concurrent
            if now < self.pause_until:
                return False
            return current_running < self.desired_concurrency

    def should_pause_some(self, current_running: int) -> int:
        """How many running tasks should be paused (0 if none)."""
        with self._lock:
            if self.beast_mode:
                return 0
            desired = self.desired_concurrency
            excess = current_running - desired
            return max(0, excess)

    def summary(self) -> dict[str, Any]:
        with self._lock:
            return self._summary_unlocked()

    def set_beast_mode(self, enabled: bool) -> None:
        with self._lock:
            if self.beast_mode == enabled:
                return
            self.beast_mode = enabled
            if enabled:
                self.cwnd = float(self.max_concurrent)
                self.ssthresh = float(self.max_concurrent)
                self.pause_until = 0.0
                self.state = "beast_pushing"
            else:
                self.cwnd = 1.0
                self.ssthresh = 4.0
                self.state = "idle"

    def set_max_concurrent(self, value: int) -> None:
        with self._lock:
            self.max_concurrent = max(1, value)
            self.min_concurrent = min(self.min_concurrent, self.max_concurrent)
            self.cwnd = max(float(self.min_concurrent), min(self.cwnd, float(self.max_concurrent)))
            if self.beast_mode:
                self.cwnd = float(self.max_concurrent)

    def set_min_concurrent(self, value: int) -> None:
        with self._lock:
            self.min_concurrent = min(self.max_concurrent, max(1, value))
            self.cwnd = max(float(self.min_concurrent), self.cwnd)

    def reset(self) -> None:
        with self._lock:
            self.cwnd = 1.0
            self.ssthresh = 4.0
            self.pause_until = 0.0
            self.peak_throughput = 0.0
            self.current_throughput = 0.0
            self._samples.clear()
            self._task_tokens.clear()
            self._sample_clock = None
            self.state = "idle"
            self.last_reason = ""
            self.started_total = 0
