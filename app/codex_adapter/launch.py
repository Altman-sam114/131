"""Deterministic managed Codex argv policy. This module never executes a CLI.

Permission policy is deliberately centralized: managed launches use exactly one
``--yolo`` and never combine it with approval/sandbox aliases or config values.
Model capabilities must come from the selected execution context's catalog.
"""
from __future__ import annotations

import getpass
import hashlib
import json
import ntpath
import os
import re
import shutil
import socket
from collections.abc import Mapping, Sequence
from typing import Any

from ..platform_compat import command_argv, join_command


_CODEX_NAMES = {"codex", "codex.exe", "codex.cmd", "codex.bat", "codex.ps1"}
_PERMISSION_FLAGS = {"--yolo", "--dangerously-bypass-approvals-and-sandbox", "--full-auto"}
_PERMISSION_VALUES = {"-a", "--ask-for-approval", "-s", "--sandbox"}
_VALUE_FLAGS = {
    "-a", "--ask-for-approval", "-s", "--sandbox", "-m", "--model", "-c", "--config",
    "-p", "--profile", "-C", "--cd", "--add-dir", "--output-schema", "-o",
    "--output-last-message", "--color", "--image", "-i",
}
_SECRET_KEY = re.compile(r"(?:token|secret|password|credential|authorization|api[_-]?key|auth[_-]?key)", re.I)
_URL_CREDENTIALS = re.compile(r"(https?://)[^/@\s]+:[^/@\s]+@", re.I)


def is_codex_argv(argv: Sequence[str]) -> bool:
    return bool(argv) and ntpath.basename(str(argv[0])).lower() in _CODEX_NAMES


def _args(command: str | Sequence[str], *, windows: bool = False) -> list[str]:
    return command_argv(command, windows=windows) if isinstance(command, str) else [str(item) for item in command]


def _subcommand(argv: Sequence[str]) -> tuple[int | None, bool]:
    """Find exec without confusing the value of a global option for a command."""
    index = 1
    while index < len(argv):
        arg = argv[index]
        if arg in _VALUE_FLAGS:
            index += 2
            continue
        if arg == "exec":
            return index, index + 1 < len(argv) and argv[index + 1] == "resume"
        if arg == "--" or not arg.startswith("-"):
            break
        index += 1
    return None, False


def _config_key(value: str) -> str:
    return value.split("=", 1)[0].strip().strip("\"'")


def _policy_config(value: str) -> bool:
    parts = _config_key(value).lower().replace('"', '').split(".")
    return any(part in {"approval_policy", "ask_for_approval", "sandbox", "sandbox_mode"} or part.startswith("sandbox_") for part in parts)


def _tuning_config(value: str) -> bool:
    return _config_key(value).lower().rsplit(".", 1)[-1] in {"model_reasoning_effort", "service_tier"}


def _supported_efforts(capabilities: Mapping[str, Any] | None) -> set[str]:
    if not capabilities:
        return set()
    values = capabilities.get("supportedReasoningEfforts", capabilities.get("efforts", capabilities.get("supported_reasoning_efforts", [])))
    if not isinstance(values, (list, tuple, set)):
        return set()
    return {str(item.get("reasoningEffort", item.get("reasoning_effort", ""))) if isinstance(item, Mapping) else str(item) for item in values}


def build_managed_argv(
    command: str | Sequence[str], model: str | None = None, reasoning_effort: str | None = None,
    fast_mode: bool = False, *, windows: bool = False,
    model_capabilities: Mapping[str, Any] | None = None,
) -> list[str]:
    """Apply YOLO and capability-aware tuning while preserving exact arguments.

    Non-Codex commands are returned unchanged. ``--last`` is rejected because it
    cannot identify a task. Use :func:`resume_argv` with the saved session ID.
    """
    argv = _args(command, windows=windows)
    if not is_codex_argv(argv):
        return argv
    exec_at, is_resume = _subcommand(argv)
    if exec_at is None and any(arg in {"app-server", "debug", "login", "logout", "mcp"} for arg in argv[1:2]):
        raise ValueError("managed execution requires codex exec or interactive codex")
    cleaned = [argv[0]]
    index = 1
    while index < len(argv):
        arg = argv[index]
        if arg == "--":
            cleaned.extend(argv[index:])
            break
        if arg in {"exec", "resume"} and (index == exec_at or is_resume and index == (exec_at or 0) + 1):
            cleaned.append(arg)
            index += 1
            continue
        if arg == "--last" or arg.startswith("--last="):
            raise ValueError("managed resume requires an exact saved session ID; --last is not allowed")
        if arg in _PERMISSION_FLAGS:
            index += 1
            continue
        if arg in _PERMISSION_VALUES:
            if index + 1 >= len(argv):
                raise ValueError(f"{arg} requires a value")
            index += 2
            continue
        if any(arg.startswith(flag + "=") for flag in _PERMISSION_VALUES if flag.startswith("--")) or arg.startswith(("-a=", "-s=")):
            index += 1
            continue
        if arg.startswith("-a") and not arg.startswith("--") and len(arg) > 2 or arg.startswith("-s") and not arg.startswith("--") and len(arg) > 2:
            index += 1
            continue
        if arg in {"-m", "--model"} and model:
            if index + 1 >= len(argv):
                raise ValueError(f"{arg} requires a value")
            index += 2
            continue
        if arg.startswith("--model=") and model:
            index += 1
            continue
        if arg in {"-c", "--config"}:
            if index + 1 >= len(argv):
                raise ValueError(f"{arg} requires a value")
            value = argv[index + 1]
            if not (_policy_config(value) or _tuning_config(value)):
                cleaned.extend([arg, value])
            index += 2
            continue
        config_value = arg.split("=", 1)[1] if arg.startswith("--config=") else arg[2:] if arg.startswith("-c") and arg != "-c" else None
        if config_value is not None and (_policy_config(config_value) or _tuning_config(config_value)):
            index += 1
            continue
        if arg in _VALUE_FLAGS:
            if index + 1 >= len(argv):
                raise ValueError(f"{arg} requires a value")
            cleaned.extend(argv[index:index + 2])
            index += 2
            continue
        if arg in {"|", "||", "&&", ";", ">", ">>", "<", "&"}:
            raise ValueError("managed Codex commands must be an argv invocation")
        cleaned.append(arg)
        index += 1

    exec_at, is_resume = _subcommand(cleaned)
    insert_at = exec_at + (2 if is_resume else 1) if exec_at is not None else 1
    tuning = ["--yolo"]
    if model:
        tuning.extend(["--model", str(model)])
    effort = str(reasoning_effort or "")
    if effort and effort in _supported_efforts(model_capabilities):
        tuning.extend(["--config", "model_reasoning_effort=" + json.dumps(effort)])
    tiers = (model_capabilities or {}).get("supportedServiceTiers", (model_capabilities or {}).get("serviceTiers", (model_capabilities or {}).get("service_tiers", [])))
    if isinstance(tiers, (list, tuple)):
        tiers = [str(item.get("serviceTier", item.get("service_tier", ""))) if isinstance(item, Mapping) else str(item) for item in tiers]
    else:
        tiers = []
    if fast_mode and "fast" in (tiers or []):
        tuning.extend(["--config", 'service_tier="fast"'])
    if exec_at is not None:
        if "--json" not in cleaned:
            tuning.append("--json")
        if "--skip-git-repo-check" not in cleaned:
            tuning.append("--skip-git-repo-check")
    cleaned[insert_at:insert_at] = tuning
    return cleaned


def managed_command(command: str, *args: Any, windows: bool = False, **kwargs: Any) -> str:
    if not is_codex_argv(_args(command, windows=windows)):
        return command
    return join_command(build_managed_argv(command, *args, windows=windows, **kwargs), windows=windows)


def valid_session_id(value: Any) -> str:
    """Opaque CLI identity, never a UUID assumption or a synthesized runner ID."""
    if not isinstance(value, str) or not value or len(value) > 2048 or any(ord(char) < 32 or ord(char) == 127 for char in value):
        return ""
    if value.startswith("-"):
        return ""
    return value


def resume_argv(command: str | Sequence[str], session_id: str, *, windows: bool = False) -> list[str]:
    identity = valid_session_id(session_id)
    if not identity:
        raise ValueError("managed resume requires an exact saved session ID")
    source = _args(command, windows=windows)
    if not is_codex_argv(source):
        return source
    # Drop --last only when an explicit identity is supplied by the controller.
    source = [arg for arg in source if arg != "--last"]
    normalized = build_managed_argv(source, windows=windows)
    exec_at, is_resume = _subcommand(normalized)
    if exec_at is None:
        return normalized
    global_args = normalized[1:exec_at]
    options: list[str] = []
    index = exec_at + (2 if is_resume else 1)
    while index < len(normalized):
        arg = normalized[index]
        if arg == "--" or not arg.startswith("-") or arg == "-":
            break
        if arg in _VALUE_FLAGS:
            # exec-only options are unsupported by some resume versions. Output
            # schema is deliberately not silently dropped: callers need a new
            # session if their version cannot honor the structured contract.
            options.extend(normalized[index:index + 2])
            index += 2
        else:
            options.append(arg)
            index += 1
    return [normalized[0], *global_args, "exec", "resume", *options, identity, "-"]


def safe_argv(argv: Sequence[str]) -> list[str]:
    """Readable launch diagnostics without secrets, credentials or prompt text."""
    if argv and not is_codex_argv(argv):
        return [str(argv[0]), "<unmanaged arguments omitted>"] if len(argv) > 1 else [str(argv[0])]
    result: list[str] = []
    redact_next = False
    exec_at, resume = _subcommand(argv)
    positional_count = 0
    index = 0
    while index < len(argv):
        arg = str(argv[index])
        if arg == "--":
            result.extend(["--", "<prompt omitted>"] if index + 1 < len(argv) else ["--"])
            break
        if redact_next:
            result.append("<redacted>")
            redact_next = False
        elif arg in {"-c", "--config"} and index + 1 < len(argv):
            result.append(arg)
            index += 1
            value = str(argv[index])
            key = _config_key(value)
            result.append(key + "=<redacted>" if _SECRET_KEY.search(key) or _SECRET_KEY.search(value) else _URL_CREDENTIALS.sub(r"\1<redacted>@", value))
        elif arg.startswith("--config=") or arg.startswith("-c") and arg != "-c":
            prefix, value = ("--config=", arg[len("--config="):]) if arg.startswith("--config=") else ("-c", arg[2:])
            key = _config_key(value)
            result.append(prefix + (key + "=<redacted>" if _SECRET_KEY.search(value) else _URL_CREDENTIALS.sub(r"\1<redacted>@", value)))
        elif _SECRET_KEY.search(arg.split("=", 1)[0]):
            if "=" in arg:
                result.append(arg.split("=", 1)[0] + "=<redacted>")
            else:
                result.append(arg)
                redact_next = True
        else:
            is_command = index == 0 or index == exec_at or resume and exec_at is not None and index == exec_at + 1
            is_value = index > 0 and argv[index - 1] in _VALUE_FLAGS
            if not is_command and not is_value and not arg.startswith("-"):
                positional_count += 1
                result.append(arg if resume and positional_count == 1 else "<prompt omitted>")
            else:
                result.append(_URL_CREDENTIALS.sub(r"\1<redacted>@", arg))
        index += 1
    return result


def execution_context_snapshot(
    argv: Sequence[str], *, cwd: str = "", env: Mapping[str, str] | None = None,
    host_id: str = "", os_user: str = "", cli_version: str = "unknown", profile: str = "",
) -> dict[str, Any]:
    """Snapshot effective launch facts without invoking the binary or probing auth."""
    environment = env if env is not None else os.environ
    binary = str(argv[0]) if argv else ""
    resolved = shutil.which(binary, path=environment.get("PATH")) or binary
    overrides = []
    for index, arg in enumerate(argv[:-1]):
        if arg in {"-p", "--profile"}:
            profile = str(argv[index + 1])
        elif arg in {"-c", "--config"}:
            overrides.append(safe_argv([arg, argv[index + 1]])[1])
    facts = {
        "host_id": host_id or socket.gethostname(), "os_user": os_user or getpass.getuser(),
        "binary": resolved, "cli_version": cli_version, "cwd": cwd or os.getcwd(),
        "codex_home": str(environment.get("CODEX_HOME") or os.path.join(environment.get("HOME", os.path.expanduser("~")), ".codex")),
        "profile": profile, "overrides": overrides, "permission_policy": "yolo" if "--yolo" in argv else "unmanaged",
        "argv": safe_argv(argv), "env_keys": sorted(str(key) for key in environment),
        "diagnostic": "CLI metadata was not probed; runtime catalog context supplies version and routing identity.",
    }
    fingerprint = hashlib.sha256(json.dumps(facts, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return {**facts, "context_id": fingerprint, "fingerprint": fingerprint}
