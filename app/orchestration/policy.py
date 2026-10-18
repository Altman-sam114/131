"""Deterministic time eligibility and failure classification, with no provider IO."""
from __future__ import annotations

from datetime import datetime, timedelta
import math
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .models import WorkflowError, finite_number


def normalize_policy(data=None):
    if data is None:
        data = {}
    if isinstance(data, str):
        data = {"mode": data}
    if not isinstance(data, dict):
        raise WorkflowError("运行策略必须是对象")
    result = dict(data)
    for alias, canonical in {"continuation_delay_seconds": "continuation_delay", "failure_cooldown_seconds": "failure_cooldown", "window_duration_seconds": "window_duration", "duration_seconds": "window_duration"}.items():
        if alias in result:
            result[canonical] = result.pop(alias)
    mode = result.get("mode", result.get("kind", "continuous"))
    if mode not in {"continuous", "windowed", "resilient"}:
        raise WorkflowError("运行策略无效")
    result["mode"] = mode
    for key, default, minimum in [("continuation_delay", 10, 0), ("failure_cooldown", 3600, 0), ("protocol_retry_delay", 10, 0), ("protocol_failure_limit", 3, 1), ("no_progress_limit", 3, 1), ("drain_grace_seconds", 30, 0), ("lease_seconds", 60, 5), ("max_run_seconds", 0, 0), ("operator_not_before", 0, 0), ("jitter_seconds", 0, 0), ("startup_timeout", 120, 1), ("quiet_after", 300, 1), ("inactivity_timeout", 1200, 1), ("tool_timeout", 3600, 1)]:
        result[key] = finite_number(result.get(key), default, minimum)
    if mode == "resilient" and not 300 <= result["failure_cooldown"] <= 10800:
        raise WorkflowError("故障冷却必须在 5 到 180 分钟之间")
    if mode == "windowed":
        result["interval_seconds"] = finite_number(result.get("interval_seconds", result.get("interval_hours", 5) * 3600), 18000, 1)
        result["window_duration"] = finite_number(result.get("window_duration", result.get("run_for_seconds", 3600)), 3600, 1)
        result["anchor_at"] = finite_number(result.get("anchor_at", result.get("start_at", 0)))
        if result["window_duration"] > result["interval_seconds"]:
            raise WorkflowError("每次工作窗口不能超过启动间隔")
    return result


def normalize_schedule(data=None):
    data = dict(data or {})
    rule = dict(data.get("rule") or data)
    for alias in ("window_duration_seconds", "duration_seconds"):
        if alias in rule:
            rule["window_duration"] = rule.pop(alias)
    kind = rule.get("kind", "interval")
    if kind not in {"interval", "once", "daily", "weekly", "always"}:
        raise WorkflowError("工作窗口规则无效")
    timezone = str(data.get("timezone", rule.get("timezone", "Asia/Taipei")))
    try:
        ZoneInfo(timezone)
    except (ValueError, ZoneInfoNotFoundError):
        raise WorkflowError("IANA 时区无效") from None
    rule["kind"] = kind
    rule["timezone"] = timezone
    rule["anchor_at"] = finite_number(rule.get("anchor_at", rule.get("start_at", 0)))
    rule["window_duration"] = finite_number(rule.get("window_duration", rule.get("run_for_seconds", 3600)), 3600, 1)
    rule["interval_seconds"] = finite_number(rule.get("interval_seconds", float(rule.get("interval_hours", 5)) * 3600), 18000, 1)
    rule["end_at"] = finite_number(rule.get("end_at"))
    rule["missed_policy"] = rule.get("missed_policy", "latest")
    rule["missed_grace_seconds"] = finite_number(rule.get("missed_grace_seconds"), 300)
    if rule["missed_policy"] not in {"latest", "skip"}:
        raise WorkflowError("漏执行策略无效")
    if rule["end_at"] and rule["end_at"] <= rule["anchor_at"]:
        raise WorkflowError("结束时间必须晚于首次窗口")
    if kind == "interval" and rule["window_duration"] > rule["interval_seconds"]:
        raise WorkflowError("工作窗口不能重叠")
    if kind in {"daily", "weekly"} and rule["window_duration"] > 86400:
        raise WorkflowError("每日工作窗口不能超过一天")
    days = rule.get("weekdays", list(range(7)))
    if not isinstance(days, list) or any(type(d) is not int or d not in range(7) for d in days) or (kind == "weekly" and not days):
        raise WorkflowError("每周日期无效")
    rule["weekdays"] = sorted(set(days))
    return {"timezone": timezone, "enabled": bool(data.get("enabled", True)), "rule": rule}


def allowed_window(rule, after):
    """Return (first allowed instant >= after, hard deadline), anchored in UTC.

    Daily/weekly rules skip nonexistent DST wall times and choose the first fold.
    Missed windows are coalesced, never replayed in a loop.
    """
    kind = rule.get("kind", "interval")
    anchor = float(rule.get("anchor_at", 0))
    duration = float(rule.get("window_duration", 3600))
    if kind == "always":
        return after, None
    if kind == "once":
        starts = [anchor]
    elif kind == "interval":
        interval = float(rule.get("interval_seconds", 18000))
        index = max(0, math.floor((after - anchor) / interval))
        start = anchor + index * interval
        if after >= start + duration:
            start += interval
        starts = [start]
    else:
        tz = ZoneInfo(rule.get("timezone", "Asia/Taipei"))
        original = datetime.fromtimestamp(anchor, tz)
        day = max(original.date(), datetime.fromtimestamp(after - duration, tz).date())
        starts = []
        for offset in range(370):
            date = day + timedelta(days=offset)
            if kind == "weekly" and date.weekday() not in rule.get("weekdays", range(7)):
                continue
            wall = datetime.combine(date, original.time().replace(tzinfo=None))
            start = wall.replace(tzinfo=tz, fold=0).timestamp()
            if datetime.fromtimestamp(start, tz).replace(tzinfo=None) != wall:
                continue
            if start >= anchor and start + duration > after:
                starts.append(start)
                break
    for start in starts:
        if rule.get("missed_policy") == "skip" and after > start + rule.get("missed_grace_seconds", 0):
            if kind == "once":
                continue
            if kind == "interval":
                start += float(rule.get("interval_seconds", 18000))
            elif kind in {"daily", "weekly"}:
                return allowed_window({**rule, "missed_policy": "latest"}, start + duration)
        end = start + duration
        if end <= after:
            continue
        candidate = max(after, start)
        overall_end = float(rule.get("end_at", 0))
        if overall_end:
            end = min(end, overall_end)
        if candidate < end:
            return candidate, end
    return None, None


def next_eligible(project, schedule, now, provider=None):
    policy = project["policy"]
    eligible = max(now, float(project.get("next_run_at", 0)), float(policy.get("operator_not_before", 0)))
    reason = "ready"
    if provider:
        eligible = max(eligible, float(provider.get("retry_after", 0)))
        for bucket in provider.get("quota", []):
            if bucket.get("blocked"):
                reset = bucket.get("resets_at", bucket.get("resetsAt"))
                if reset is None:
                    reason = "quota_unknown"
                    continue  # Unknown reset: honor saved cooldown/window, then probe once.
                eligible = max(eligible, finite_number(reset))
        if eligible > now and reason != "quota_unknown":
            reason = "provider_cooldown"
    deadline = None
    use_policy_window = policy["mode"] == "windowed" and schedule is None
    if policy["mode"] == "windowed" and schedule and not schedule["enabled"]:
        return None, None, "schedule_paused"
    if use_policy_window:
        eligible, deadline = allowed_window({"kind": "interval", **policy}, eligible)
        if eligible is None:
            return None, None, "schedule_ended"
        if eligible > now:
            reason = "waiting_window"
    if schedule and schedule["enabled"]:
        rule = schedule["rule"]
        # Skipping a missed opening must not skip normal continuations in the
        # window this project has already entered.
        _, window_end = allowed_window({**rule, "missed_policy":"latest"}, eligible)
        entered = project.get("last_dispatched_at", 0)
        if window_end and window_end-rule.get("window_duration",3600) <= entered < window_end:
            rule = {**rule, "missed_policy":"latest"}
        eligible, scheduled_end = allowed_window(rule, eligible)
        if eligible is None:
            return None, None, "schedule_ended"
        deadline = min(d for d in [deadline, scheduled_end] if d is not None) if deadline or scheduled_end else None
        # When two calendars intersect, recompute until they share an instant.
        if use_policy_window:
            for _ in range(400):
                candidate, policy_end = allowed_window({"kind": "interval", **policy}, eligible)
                if candidate is None:
                    return None, None, "schedule_ended"
                candidate2, schedule_end = allowed_window(schedule["rule"], candidate)
                if candidate2 is None:
                    return None, None, "schedule_ended"
                if candidate2 < policy_end:
                    eligible, deadline = candidate2, min(policy_end, schedule_end) if schedule_end else policy_end
                    break
                eligible = candidate2
            else:
                return None, None, "no_overlapping_window"
        if eligible > now:
            reason = "waiting_window"
    if policy.get("max_run_seconds") and eligible is not None:
        run_end = eligible + policy["max_run_seconds"]
        deadline = min(deadline, run_end) if deadline is not None else run_end
    return eligible, deadline, reason


def classify_failure(receipt):
    """Only structured metadata participates. Never scan logs for 429/DONE."""
    kind = receipt.get("failure_kind", "")
    code = receipt.get("http_status")
    if kind in {"auth", "needs_auth"} or code in {401, 403}:
        return "needs_auth"
    if kind in {"configuration", "model", "needs_configuration", "unsupported_parameter"}:
        return "needs_configuration"
    if kind in {"quota", "rate_limit"} or code == 429:
        return "quota"
    if kind in {"network", "transport", "connection", "stream", "lost", "temporary", "network_failure"} or code in {502, 503, 504}:
        return "network_failure"
    if kind in {"blocked", "user_input"}:
        return "blocked"
    return "execution_failure"
