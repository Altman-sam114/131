"""Read-only Codex model discovery, isolated by the effective execution context.

Discovery uses read-only app-server methods and a custom provider's model list.
No inference, entitlement probe, thread or turn is created here. Worker callers
must supply an execution-side discoverer; their context is never run locally.
"""

from __future__ import annotations

from copy import deepcopy
from contextlib import contextmanager
from dataclasses import dataclass, field, fields, is_dataclass
import getpass
import hashlib
import json
import os
from pathlib import Path
import queue
import socket
import shutil
import sqlite3
import subprocess
import threading
import time
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from ..platform_compat import windows_process_argv

try:
    import tomllib
except ImportError:  # Python 3.10 can still use explicit config_paths.
    tomllib = None


MAX_RPC_LINE = 4 * 1024 * 1024
MAX_CATALOG_BYTES = 8 * 1024 * 1024
MAX_MODELS = 10000
MAX_PAGES = 100


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _provider_models(context: CatalogContext, provider: Mapping) -> list[dict]:
    """Read an OpenAI-compatible catalog from the configured gateway origin."""
    base = urlsplit(provider['base_url'])
    if base.scheme not in {'http', 'https'} or not base.hostname or base.username is not None:
        raise ValueError('Invalid provider URL')
    url = urlunsplit(base._replace(path=base.path.rstrip('/') + '/models', fragment=''))
    headers = dict(provider.get('http_headers') or {})
    headers.update({name: context.env[key] for name, key in (provider.get('env_http_headers') or {}).items()
                    if key in context.env})
    headers['Accept'] = 'application/json'
    env_key = provider.get('env_key')
    token = context.env.get(env_key) if env_key else provider.get('experimental_bearer_token')
    if not token and not env_key and provider.get('requires_openai_auth'):
        # CC Switch can stash a provider API key here. ChatGPT OAuth stays with Codex.
        try:
            with (Path(context.codex_home) / 'auth.json').open('rb') as stream:
                auth = json.loads(stream.read(MAX_RPC_LINE))
            if isinstance(auth, dict) and not auth.get('tokens') and auth.get('auth_mode') in {None, 'apikey'}:
                token = auth.get('OPENAI_API_KEY')
        except (OSError, ValueError):
            pass
    if token:
        headers['Authorization'] = 'Bearer ' + token
    with build_opener(_NoRedirect()).open(Request(url, headers=headers), timeout=3) as response:
        raw = response.read(MAX_CATALOG_BYTES + 1)
    if len(raw) > MAX_CATALOG_BYTES:
        raise ValueError('Provider catalog too large')
    payload = json.loads(raw)
    rows = payload.get('data') if isinstance(payload, dict) else None
    if not isinstance(rows, list) or len(rows) > MAX_MODELS:
        raise ValueError('Invalid provider catalog')
    models = {}
    for row in rows:
        model_id = row.get('id') if isinstance(row, dict) else None
        if not isinstance(model_id, str) or not model_id.strip() or len(model_id) > 2048:
            continue
        label = row.get('display_name') or row.get('name')
        models[model_id] = {'id': model_id, 'model': model_id,
                            'displayName': label if isinstance(label, str) else model_id,
                            'catalogSource': 'provider'}
    if not models:
        raise ValueError('Empty provider catalog')
    return list(models.values())


def _effective_catalog(context: CatalogContext, models: list[dict], config: Mapping) -> dict:
    result = {'models': models, 'source': 'model/list', 'semantics': 'codex_picker'}
    model_id = config.get('model')
    provider_id = config.get('model_provider')
    provider = (config.get('model_providers') or {}).get(provider_id) or {}
    if isinstance(model_id, str) and model_id.strip():
        if not any(model_id in (row.get('id'), row.get('model')) for row in models):
            models = [*models, {'id': model_id, 'model': model_id, 'displayName': model_id,
                                'catalogSource': 'codex_config'}]
        models = [{**row, 'isDefault': model_id in (row.get('id'), row.get('model'))} for row in models]
        result['models'] = models
    if (provider_id not in {None, 'openai'} and provider.get('base_url')
            and not (config.get('model_catalog_json') or provider.get('model_catalog_url'))):
        try:
            routes = _provider_models(context, provider)
        except (OSError, ValueError, TypeError, AttributeError):
            result['warning'] = 'provider_catalog_unavailable'
        else:
            native = {row.get('model', row.get('id')): row for row in models}
            merged = [{**native.get(row['model'], row), 'hidden': False, 'catalogSource': 'provider',
                       'isDefault': row['model'] == model_id} for row in routes]
            if model_id in native and all(row['model'] != model_id for row in merged):
                merged.insert(0, {**native[model_id], 'hidden': False, 'catalogSource': 'codex_config'})
            result.update(models=merged, source='provider/models', semantics='provider_catalog')
    return result


class CatalogError(ValueError):
    """Safe diagnostics: never interpolate stderr, config or credentials."""

    def __init__(self, code: str, message: str, *, rpc_code: int | None = None):
        super().__init__(message)
        self.code = code
        self.rpc_code = rpc_code

    def diagnostic(self) -> dict:
        result = {"code": self.code, "message": str(self)}
        if self.rpc_code is not None:
            result["rpc_code"] = self.rpc_code
        return result


class DiscoveryError(CatalogError):
    pass


class SelectedModelUnavailable(CatalogError):
    pass


def _digest(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _file_fingerprint(path: Path) -> dict:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(128 * 1024), b""):
                digest.update(chunk)
        return {"path": str(path.resolve()), "sha256": digest.hexdigest()}
    except OSError:
        return {"path": str(path.absolute()), "unavailable": True}


def _binary_fingerprint(binary: str) -> dict:
    path = Path(binary)
    try:
        value = path.stat()
        return {"path": str(path.resolve()), "size": value.st_size,
                "mtime_ns": value.st_mtime_ns, "inode": value.st_ino}
    except OSError:
        return {"path": str(path), "unavailable": True}


def _stop_process(process):
    if process is None:
        return
    try:
        if process.stdin is not None:
            process.stdin.close()
    except (OSError, ValueError):
        pass
    try:
        process.wait(timeout=0.4)
    except subprocess.TimeoutExpired:
        try:
            process.terminate()
        except OSError:
            pass
        try:
            process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
            except OSError:
                pass
            process.wait(timeout=1)
    finally:
        for stream in (process.stdout, process.stderr):
            try:
                if stream is not None:
                    stream.close()
            except (OSError, ValueError):
                pass


def _catalog_references(path: Path) -> list[Path]:
    if tomllib is None:
        return []
    try:
        if path.stat().st_size > MAX_RPC_LINE:
            return []
        value = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return []
    found: list[Path] = []

    def visit(obj):
        if not isinstance(obj, dict):
            return
        for key, val in obj.items():
            if key == "model_catalog_json" and isinstance(val, str):
                candidate = Path(val).expanduser()
                found.append(candidate if candidate.is_absolute() else path.parent / candidate)
            elif isinstance(val, dict):
                visit(val)

    visit(value)
    return found


@dataclass(frozen=True)
class CatalogContext:
    """Private process configuration; only :meth:`public` is UI-safe.

    ``discovery_argv`` and ``debug_models_argv`` are supplied only after the
    execution adapter has established the selected binary's capabilities.  A
    profile is not guessed into an older app-server command line.
    """

    binary: str = "codex"
    cli_version: str = "unknown"
    host_id: str = "local"
    os_user: str = ""
    codex_home: str = ""
    cwd: str = ""
    profile: str | None = None
    overrides: tuple[str, ...] = field(default_factory=tuple, repr=False)
    env: Mapping[str, str] = field(default_factory=dict, repr=False)
    config_paths: tuple[str, ...] = field(default_factory=tuple, repr=False)
    auth_identity: str = field(default="", repr=False)
    route_identity: str = field(default="", repr=False)
    execution_target: str = "local"
    discovery_argv: tuple[str, ...] | None = field(default=None, repr=False)
    debug_models_argv: tuple[str, ...] | None = field(default=None, repr=False)
    context_id: str | None = None
    adapter_fingerprint: str = field(default="", repr=False)

    def cache_key(self) -> str:
        local = self.execution_target == "local"
        paths = {Path(item).expanduser() for item in self.config_paths} if local else set()
        home = Path(self.codex_home).expanduser()
        if local:
            paths.update((home / "config.toml", home / "auth.json"))
        cwd = Path(self.cwd).expanduser()
        # Project-local settings in any parent can change the effective route.
        for parent in (cwd, *cwd.parents) if local else ():
            paths.add(parent / ".codex" / "config.toml")
        for path in tuple(paths):
            if path.suffix == ".toml":
                paths.update(_catalog_references(path))
        if tomllib is not None:
            for override in self.overrides:
                try:
                    value = tomllib.loads(override).get("model_catalog_json")
                    if isinstance(value, str):
                        catalog = Path(value).expanduser()
                        paths.add(catalog if catalog.is_absolute() else cwd / catalog)
                except ValueError:
                    pass
        # A worker's paths belong to that worker. Its adapter supplies its
        # config/auth revision; do not inspect similarly named local files.
        return _digest({
            "schema": 1, "host": self.host_id, "user": self.os_user,
            "binary": self.binary, "binary_identity": _binary_fingerprint(self.binary) if local else None,
            "version": self.cli_version, "home": self.codex_home, "cwd": self.cwd,
            "profile": self.profile, "overrides": self.overrides,
            "config": [_file_fingerprint(path) for path in sorted(paths, key=str)] if local else None,
            "environment": dict(self.env), "auth": self.auth_identity,
            "route": self.route_identity, "target": self.execution_target,
            "discovery_argv": self.discovery_argv, "debug_argv": self.debug_models_argv,
            "adapter_fingerprint": self.adapter_fingerprint,
        })

    def public(self, key: str | None = None) -> dict:
        key = key or self.cache_key()
        # Overrides, env, routes and even their raw identity values stay private.
        return {"id": self.context_id or key, "context_id": self.context_id or key,
                "fingerprint": key, "host_id": self.host_id, "os_user": self.os_user,
                "binary": self.binary, "cli_version": self.cli_version,
                "codex_home": self.codex_home, "cwd": self.cwd,
                "profile": self.profile, "execution_target": self.execution_target}


def build_catalog_context(binary: str = "codex", *, cli_version: str = "unknown",
                          host_id: str | None = None, os_user: str | None = None,
                          codex_home: str | Path | None = None, cwd: str | Path | None = None,
                          profile: str | None = None, overrides: Sequence[str] = (),
                          env: Mapping[str, str] | None = None,
                          config_paths: Sequence[str | Path] = (), auth_identity: str = "",
                          route_identity: str = "", execution_target: str = "local",
                          discovery_argv: Sequence[str] | None = None,
                          debug_models_argv: Sequence[str] | None = None,
                          context_id: str | None = None, inherit_env: bool = True,
                          adapter_fingerprint: str = "") -> CatalogContext:
    process_env = dict(os.environ) if inherit_env else {}
    process_env.update({str(k): str(v) for k, v in (env or {}).items()})
    home = str(Path(codex_home or process_env.get("CODEX_HOME") or Path.home() / ".codex").expanduser())
    process_env["CODEX_HOME"] = home
    resolved_binary = (shutil.which(str(binary), path=process_env.get("PATH")) or str(binary)) if execution_target == "local" else str(binary)
    return CatalogContext(binary=resolved_binary, cli_version=str(cli_version),
                          host_id=str(host_id or socket.gethostname()),
                          os_user=str(os_user or getpass.getuser()), codex_home=home,
                          cwd=str(Path(cwd or Path.cwd()).expanduser()), profile=profile,
                          overrides=tuple(str(item) for item in overrides), env=process_env,
                          config_paths=tuple(str(item) for item in config_paths),
                          auth_identity=auth_identity, route_identity=route_identity,
                          execution_target=execution_target,
                          discovery_argv=tuple(str(item) for item in discovery_argv) if discovery_argv else None,
                          debug_models_argv=tuple(str(item) for item in debug_models_argv) if debug_models_argv else None,
                          context_id=context_id, adapter_fingerprint=adapter_fingerprint)


def _as_context(context: CatalogContext | Mapping | Any) -> CatalogContext:
    if isinstance(context, CatalogContext):
        return context
    if isinstance(context, Mapping):
        source = dict(context)
    elif is_dataclass(context):
        source = {item.name: getattr(context, item.name) for item in fields(context)}
    else:
        source = vars(context)
    # Accept the execution adapter's context without persisting its raw env.
    aliases = {"binary_path": "binary", "environment": "env", "config_overrides": "overrides",
               "version": "cli_version", "fingerprint": "adapter_fingerprint"}
    for old, new in aliases.items():
        if old in source and new not in source:
            source[new] = source[old]
    keys = {item.name for item in fields(CatalogContext)}
    values = {key: value for key, value in source.items() if key in keys}
    # A runtime env supplied by an adapter is already complete.
    values["inherit_env"] = "env" not in values
    return build_catalog_context(**values)


def _efforts(model: Mapping) -> list[str]:
    values = model.get("supportedReasoningEfforts")
    if not isinstance(values, list):
        return []
    result = []
    for item in values:
        value = item.get("reasoningEffort", item.get("effort")) if isinstance(item, dict) else item
        if isinstance(value, str) and value and value not in result:
            result.append(value)
    return result


def normalize_model(model: Mapping, *, source: str = "model/list") -> dict:
    if not isinstance(model, Mapping):
        raise DiscoveryError("invalid_catalog", "Codex returned an invalid model catalog.")
    result = deepcopy(dict(model))
    if source == "debug models":
        slug = result.get("slug") or result.get("id") or result.get("model")
        result.setdefault("id", slug)
        result.setdefault("model", slug)
        result.setdefault("displayName", result.get("display_name") or slug)
        result.setdefault("hidden", result.get("visibility") in {"hide", "hidden"})
        if "supportedReasoningEfforts" not in result and isinstance(result.get("supported_reasoning_levels"), list):
            result["supportedReasoningEfforts"] = [
                {"reasoningEffort": item["effort"], **{k: v for k, v in item.items() if k != "effort"}}
                for item in result["supported_reasoning_levels"] if isinstance(item, dict) and isinstance(item.get("effort"), str)]
        if "defaultReasoningEffort" not in result and "default_reasoning_level" in result:
            result["defaultReasoningEffort"] = result["default_reasoning_level"]
        if "inputModalities" not in result and "input_modalities" in result:
            result["inputModalities"] = result["input_modalities"]
        if "isDefault" not in result and "is_default" in result:
            result["isDefault"] = result["is_default"]
        result["catalogSemantics"] = "raw_debug_catalog"
    model_id = result.get("id")
    if not isinstance(model_id, str) or not model_id or len(model_id) > 2048:
        raise DiscoveryError("invalid_catalog", "Codex returned an invalid model identifier.")
    if "model" not in result:
        result["model"] = model_id
    if not isinstance(result["model"], str) or not result["model"]:
        raise DiscoveryError("invalid_catalog", "Codex returned an invalid inference model identifier.")
    result["name"] = result.get("displayName") or result.get("name") or model_id
    result["efforts"] = _efforts(result)
    return result


class AppServerCatalogClient:
    """Small stdio RPC client with bounded output and deterministic shutdown."""

    def __init__(self, *, timeout_seconds: float = 15, page_size: int = 100):
        self.timeout_seconds = max(0.05, float(timeout_seconds))
        self.page_size = max(1, min(1000, int(page_size)))

    def discover(self, context: CatalogContext | Mapping) -> dict:
        context = _as_context(context)
        if context.execution_target != "local":
            raise DiscoveryError("execution_side_discovery_required", "Read model metadata on the selected execution host.")
        if context.profile and not context.discovery_argv:
            raise DiscoveryError("profile_discovery_unconfigured", "This CLI profile needs a verified discovery command.")
        argv = list(context.discovery_argv or (context.binary, "app-server", "--listen", "stdio://"))
        if not context.discovery_argv:
            for override in context.overrides:
                argv.extend(("-c", override))
        try:
            discovered = self._app_server(context, argv)
            config = discovered.pop('_config', None)
            if isinstance(config, dict):
                discovered.update(_effective_catalog(context, discovered['models'], config))
            return discovered
        except DiscoveryError as exc:
            # Only a missing protocol/command allows a raw-catalog downgrade.
            # Authentication, transport and invalid metadata errors stay errors.
            if context.debug_models_argv and exc.code in {"unsupported_protocol", "unsupported_app_server"}:
                return self._debug_models(context)
            raise

    def _app_server(self, context: CatalogContext, argv: list[str]) -> dict:
        process = None
        messages: queue.Queue = queue.Queue(maxsize=256)
        stderr_seen: list[bool] = []

        def read_stdout():
            received = 0
            try:
                while True:
                    line = process.stdout.readline(MAX_RPC_LINE + 1)
                    if not line:
                        break
                    if len(line) > MAX_RPC_LINE:
                        messages.put(DiscoveryError("output_limit", "Codex discovery output exceeded its size limit."), timeout=1)
                        return
                    received += len(line)
                    if received > MAX_CATALOG_BYTES:
                        messages.put(DiscoveryError("output_limit", "Codex discovery output exceeded its size limit."), timeout=1)
                        return
                    try:
                        value = json.loads(line)
                    except (ValueError, TypeError):
                        messages.put(DiscoveryError("invalid_rpc", "Codex discovery returned invalid JSON-RPC."), timeout=1)
                        return
                    messages.put(value, timeout=1)
            except (OSError, ValueError, queue.Full):
                pass
            finally:
                try:
                    messages.put(None, timeout=1)
                except queue.Full:
                    pass

        def drain_stderr():
            try:
                while process.stderr.read(8192):
                    # Never expose stderr: auth helpers can print credentials.
                    if not stderr_seen:
                        stderr_seen.append(True)
            except (OSError, ValueError):
                pass

        try:
            if os.name == 'nt':
                argv = windows_process_argv(argv, env=context.env)
            process = subprocess.Popen(argv, cwd=context.cwd, env=dict(context.env), stdin=subprocess.PIPE,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                       encoding="utf-8", errors="replace", bufsize=1)
            threading.Thread(target=read_stdout, daemon=True).start()
            threading.Thread(target=drain_stderr, daemon=True).start()

            def send(value):
                process.stdin.write(json.dumps(value, separators=(",", ":")) + "\n")
                process.stdin.flush()

            def request(request_id, method, params):
                send({"id": request_id, "method": method, "params": params})
                deadline = time.monotonic() + self.timeout_seconds
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise DiscoveryError("discovery_timeout", "Codex model discovery timed out.")
                    try:
                        value = messages.get(timeout=remaining)
                    except queue.Empty:
                        raise DiscoveryError("discovery_timeout", "Codex model discovery timed out.") from None
                    if isinstance(value, DiscoveryError):
                        raise value
                    if value is None:
                        code = "unsupported_app_server" if method == "initialize" and process.poll() not in {None, 0} else "discovery_exited"
                        raise DiscoveryError(code, "Codex discovery exited before returning model metadata.")
                    if not isinstance(value, dict):
                        raise DiscoveryError("invalid_rpc", "Codex discovery returned invalid JSON-RPC.")
                    if value.get("id") != request_id:
                        # Notifications are metadata only; never service requests
                        # that could trigger tools or a session lifecycle.
                        if "method" in value and "id" in value:
                            raise DiscoveryError("unexpected_rpc_request", "Codex discovery requested an unsupported operation.")
                        continue
                    if "error" in value:
                        error = value["error"]
                        rpc_code = error.get("code") if isinstance(error, dict) else None
                        rpc_code = rpc_code if isinstance(rpc_code, int) else None
                        code = "unsupported_protocol" if rpc_code == -32601 else "discovery_rpc_error"
                        raise DiscoveryError(code, "Codex rejected the read-only model metadata request.", rpc_code=rpc_code)
                    if "result" not in value:
                        raise DiscoveryError("invalid_rpc", "Codex discovery returned an incomplete JSON-RPC response.")
                    return value["result"]

            initialize = request(1, "initialize", {"clientInfo": {"name": "k8scodex", "title": "k8scodex", "version": "2.0"}})
            if not isinstance(initialize, dict):
                raise DiscoveryError("invalid_rpc", "Codex discovery initialization was invalid.")
            send({"method": "initialized", "params": {}})
            models, cursor, seen_cursors = [], None, set()
            for page in range(MAX_PAGES):
                params = {"limit": self.page_size, "includeHidden": True}
                if cursor is not None:
                    params["cursor"] = cursor
                response = request(page + 2, "model/list", params)
                if not isinstance(response, dict) or not isinstance(response.get("data"), list):
                    raise DiscoveryError("invalid_catalog", "Codex returned an invalid model page.")
                models.extend(response["data"])
                if len(models) > MAX_MODELS:
                    raise DiscoveryError("catalog_limit", "Codex model catalog exceeded its size limit.")
                cursor = response.get("nextCursor")
                if cursor is None or cursor == "":
                    result = {"models": models, "source": "model/list", "semantics": "codex_picker",
                              "cli_version": context.cli_version}
                    # The CLI owns profile, override and trust resolution. Use its
                    # effective configuration when there is a configuration to resolve.
                    if context.overrides or context.profile or (Path(context.codex_home) / "config.toml").is_file():
                        try:
                            config = request(MAX_PAGES + 2, "config/read", {"includeLayers": False})
                            if isinstance(config, dict):
                                result["_config"] = config.get("config")
                        except DiscoveryError:
                            pass  # Older CLIs can still provide their picker list.
                    return result
                if not isinstance(cursor, str) or cursor in seen_cursors:
                    raise DiscoveryError("invalid_pagination", "Codex returned a repeated or invalid catalog cursor.")
                seen_cursors.add(cursor)
            raise DiscoveryError("catalog_limit", "Codex model discovery exceeded its page limit.")
        except CatalogError:
            raise
        except (OSError, ValueError, subprocess.SubprocessError):
            raise DiscoveryError("discovery_start_failed", "Unable to read model metadata from the selected Codex CLI.") from None
        finally:
            _stop_process(process)

    def _debug_models(self, context: CatalogContext) -> dict:
        # Caller supplies only an established, non-bundled debug command. Never
        # manufacture flags or query a generic models_cache.json.
        if any(arg == "--bundled" or arg.startswith("--bundled=") for arg in context.debug_models_argv):
            raise DiscoveryError("bundled_fallback_forbidden", "Bundled models cannot represent the selected route.")
        process = None
        output: queue.Queue = queue.Queue(maxsize=1)
        try:
            argv = list(context.debug_models_argv)
            if os.name == 'nt':
                argv = windows_process_argv(argv, env=context.env)
            process = subprocess.Popen(argv, cwd=context.cwd, env=dict(context.env),
                                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

            def read_output():
                try:
                    output.put(process.stdout.read(MAX_CATALOG_BYTES + 1))
                except (OSError, ValueError):
                    output.put(b"")

            threading.Thread(target=read_output, daemon=True).start()
            try:
                raw = output.get(timeout=self.timeout_seconds)
            except queue.Empty:
                raise DiscoveryError("discovery_timeout", "Codex debug model discovery timed out.") from None
            if len(raw) > MAX_CATALOG_BYTES:
                raise DiscoveryError("output_limit", "Codex debug catalog exceeded its size limit.")
            process.wait(timeout=self.timeout_seconds)
            if process.returncode:
                raise DiscoveryError("debug_discovery_failed", "The selected CLI's debug model discovery failed.")
        except (OSError, subprocess.SubprocessError):
            raise DiscoveryError("debug_discovery_failed", "The selected CLI's debug model discovery failed.") from None
        finally:
            _stop_process(process)
        try:
            value = json.loads(raw)
        except (ValueError, UnicodeError):
            raise DiscoveryError("invalid_catalog", "Codex debug returned invalid model metadata.") from None
        models = value if isinstance(value, list) else value.get("models") if isinstance(value, dict) else None
        if not isinstance(models, list):
            raise DiscoveryError("invalid_catalog", "Codex debug returned invalid model metadata.")
        return {"models": models, "source": "debug models", "semantics": "raw_debug_catalog",
                "warning": "Raw debug catalog; visibility and capabilities may differ from the native picker."}


class CatalogService:
    """Per-context verified snapshots with TTL, explicit stale and no model swap."""

    def __init__(self, cache_path: str | Path | None = None, *, ttl_seconds: float = 300,
                 discoverer: Callable[[CatalogContext], dict] | None = None,
                 clock: Callable[[], float] = time.time):
        self.cache_path = Path(cache_path) if cache_path is not None else None
        self.ttl_seconds = max(0, float(ttl_seconds))
        self.discoverer = discoverer or AppServerCatalogClient().discover
        self.clock = clock
        self._snapshots: dict[str, dict] = {}
        self._lock = threading.RLock()
        if self.cache_path is not None:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            with self._db() as connection:
                connection.execute("""CREATE TABLE IF NOT EXISTS model_catalog_snapshots (
                    context_key TEXT PRIMARY KEY, cli_version TEXT NOT NULL,
                    source TEXT NOT NULL, models_json TEXT NOT NULL,
                    observed_at REAL NOT NULL, freshness_status TEXT NOT NULL)""")

    @contextmanager
    def _db(self):
        connection = sqlite3.connect(str(self.cache_path), timeout=10)
        try:
            connection.execute("PRAGMA busy_timeout=10000")
            with connection:
                yield connection
        finally:
            connection.close()

    def _load(self, key: str) -> dict | None:
        if key in self._snapshots:
            return deepcopy(self._snapshots[key])
        if self.cache_path is None:
            return None
        with self._db() as connection:
            row = connection.execute("SELECT cli_version,source,models_json,observed_at,freshness_status FROM model_catalog_snapshots WHERE context_key=?", (key,)).fetchone()
        if row:
            try:
                snapshot = json.loads(row[2])
                if not isinstance(snapshot, dict) or not isinstance(snapshot.get("models"), list):
                    return None
                snapshot.update(cli_version=row[0], source=row[1], observed_at=row[3])
                snapshot["_stale"] = row[4] != "fresh"
                self._snapshots[key] = snapshot
                return deepcopy(snapshot)
            except (ValueError, TypeError):
                pass
        return None

    def _save(self, key: str, snapshot: dict):
        self._snapshots[key] = deepcopy(snapshot)
        if self.cache_path is not None:
            with self._db() as connection:
                connection.execute("""INSERT INTO model_catalog_snapshots
                    (context_key,cli_version,source,models_json,observed_at,freshness_status)
                    VALUES (?,?,?,?,?,'fresh') ON CONFLICT(context_key) DO UPDATE SET
                    cli_version=excluded.cli_version,source=excluded.source,
                    models_json=excluded.models_json,observed_at=excluded.observed_at,freshness_status='fresh'""",
                                   (key, snapshot["cli_version"], snapshot["source"],
                                    json.dumps(snapshot, ensure_ascii=False), snapshot["observed_at"]))

    def _mark_stale(self, key: str):
        if key in self._snapshots:
            self._snapshots[key]["_stale"] = True
        if self.cache_path is not None:
            try:
                with self._db() as connection:
                    connection.execute("UPDATE model_catalog_snapshots SET freshness_status='stale' WHERE context_key=?", (key,))
            except sqlite3.Error:
                pass  # The in-memory/response status remains conservative.

    def _payload(self, context: CatalogContext, key: str, snapshot: dict | None, *,
                 status: str, include_hidden: bool, error: dict | None = None) -> dict:
        source_models = snapshot["models"] if snapshot else []
        models = deepcopy(source_models if include_hidden else [item for item in source_models if not item.get("hidden", False)])
        result = {"context_id": context.context_id or key, "context_key": key,
                  "context": context.public(key), "models": models,
                  "source": snapshot["source"] if snapshot else "unavailable",
                  "semantics": snapshot.get("semantics", "codex_picker") if snapshot else None,
                  "observed_at": snapshot["observed_at"] if snapshot else None,
                  "freshness": status, "freshness_status": status,
                  "stale": status == "stale", "available": snapshot is not None,
                  "cli_version": context.cli_version, "error": error,
                  "default_model": next((item["id"] for item in models if item.get("isDefault")), None)}
        if snapshot and snapshot.get("execution_context"):
            result["execution_context"] = deepcopy(snapshot["execution_context"])
        if snapshot and snapshot.get("warning"):
            result["warning"] = snapshot["warning"]
        return result

    def get(self, context: CatalogContext | Mapping | Any, *, force: bool = False,
            include_hidden: bool = False) -> dict:
        context = _as_context(context)
        key = context.cache_key()
        with self._lock:
            cached = self._load(key)
            now = self.clock()
            if cached is not None and not cached.get("_stale") and not force and 0 <= now - cached["observed_at"] < self.ttl_seconds:
                return self._payload(context, key, cached, status="fresh", include_hidden=include_hidden)
            try:
                discovered = self.discoverer(context)
                if isinstance(discovered, list):
                    discovered = {"models": discovered, "source": "execution_side_discovery"}
                if not isinstance(discovered, dict) or not isinstance(discovered.get("models"), list):
                    raise DiscoveryError("invalid_catalog", "The execution host returned invalid model metadata.")
                if len(discovered["models"]) > MAX_MODELS:
                    raise DiscoveryError("catalog_limit", "Codex model catalog exceeded its size limit.")
                source = str(discovered.get("source") or "execution_side_discovery")
                models = [normalize_model(item, source=source) for item in discovered["models"]]
                if len(json.dumps(models, ensure_ascii=False).encode("utf-8")) > MAX_CATALOG_BYTES:
                    raise DiscoveryError("catalog_limit", "Codex model catalog exceeded its size limit.")
                if len({item["id"] for item in models}) != len(models):
                    raise DiscoveryError("duplicate_model", "Codex returned duplicate identifiers in one execution context.")
                snapshot = {"models": models, "source": source,
                            "semantics": discovered.get("semantics") or ("raw_debug_catalog" if source == "debug models" else "codex_picker"),
                            "cli_version": context.cli_version, "observed_at": self.clock()}
                if isinstance(discovered.get("execution_context"), dict):
                    snapshot["execution_context"] = {k:v for k,v in discovered["execution_context"].items() if k in {"binary","codex_home","os_user","host_id","cwd","profile","cli_version","fingerprint","execution_target"}}
                if discovered.get("warning"):
                    # Warnings are platform strings, never raw stderr/errors.
                    if discovered["warning"] == "provider_catalog_unavailable":
                        snapshot["warning"] = "provider_catalog_unavailable"
                    else:
                        snapshot["warning"] = ("Raw debug catalog; visibility and capabilities may differ from the native picker."
                                               if source == "debug models" else "Execution-side model discovery supplied a compatibility warning.")
                if context.cache_key() != key:
                    raise DiscoveryError("context_changed", "Execution configuration changed during discovery; refresh this context again.")
                self._save(key, snapshot)
                return self._payload(context, key, snapshot, status="fresh", include_hidden=include_hidden)
            except Exception as exc:
                error = exc.diagnostic() if isinstance(exc, CatalogError) else {
                    "code": "discovery_failed", "message": "Unable to refresh model metadata for this execution context."}
                if isinstance(exc, CatalogError) and exc.code == "context_changed":
                    return self._payload(context, context.cache_key(), None, status="unavailable",
                                         include_hidden=include_hidden, error=error)
                if cached:
                    self._mark_stale(key)
                return self._payload(context, key, cached, status="stale" if cached else "unavailable",
                                     include_hidden=include_hidden, error=error)

    def refresh(self, context: CatalogContext | Mapping | Any, *, include_hidden: bool = False) -> dict:
        return self.get(context, force=True, include_hidden=include_hidden)

    def resolve(self, context: CatalogContext | Mapping | Any, model_id: str | None,
                effort: str | None = None, *, allow_manual: bool = False,
                force: bool = False) -> dict:
        catalog = self.get(context, force=force, include_hidden=True)
        selected = model_id or catalog["default_model"]
        model = next((item for item in catalog["models"] if item["id"] == selected), None)
        if model is None:
            if allow_manual and isinstance(selected, str) and selected.strip():
                return {"id": selected, "model": selected, "name": selected, "effort": None,
                        "capabilities": {}, "verified": False, "source": "manual_unverified",
                        "context_id": catalog["context_id"], "warning": "Model ID was entered manually and has not been discovered."}
            raise SelectedModelUnavailable("selected_model_unavailable", "The selected model is absent from this execution context; choose a model or explicitly enter an unverified ID.")
        if effort is not None and effort not in model["efforts"]:
            raise CatalogError("unsupported_effort", "The selected model does not advertise this reasoning effort.")
        return {"id": model["id"], "model": model["model"], "name": model["name"],
                "effort": effort, "capabilities": deepcopy(model),
                "verified": True, "source": catalog["source"],
                "context_id": catalog["context_id"], "freshness": catalog["freshness"]}


def simulator_catalog(context: CatalogContext | Mapping | Any = None) -> dict:
    """Offline-only fixture discovery; intentionally does not inspect a CLI."""
    return {"source": "simulator_fixture", "semantics": "fixture",
            "models": [
                {"id": "simulator", "model": "simulator", "displayName": "Simulator (offline)",
                 "description": "Deterministic simulator; no model or inference request.",
                 "isDefault": True, "hidden": False, "supportedReasoningEfforts": [],
                 "inputModalities": ["text"]},
                {"id": "fixture/claude", "model": "route/claude-fixture", "displayName": "Claude route fixture",
                 "isDefault": False, "hidden": False, "supportedReasoningEfforts": [],
                 "inputModalities": ["text", "image"]},
                {"id": "fixture/gemini", "model": "route/gemini-fixture", "displayName": "Gemini route fixture",
                 "isDefault": False, "hidden": False,
                 "supportedReasoningEfforts": [{"reasoningEffort": "low", "description": "Fixture capability"}],
                 "defaultReasoningEffort": "low", "inputModalities": ["text"]},
            ]}
